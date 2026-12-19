# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""Poprako HTTP 客户端（需求 §5、§9；设计文档 §3、§6）。

**本模块不导入 Qt**：可以在 ``httpx.MockTransport`` 上离线单测，
也能被任何非 UI 路径复用。

约定（全部来自已核实的 swagger / 服务端文档）：

- 鉴权：``Authorization: Bearer <token>``；登录接口自身不带该头；
- 信封：成功 ``{code: 0, data: …}``；失败 ``{code: n}``（**没有 message 字段**），
  所以异常只带状态码与业务 code，中文文案由 :func:`mangaproof.poprako.errors.user_message`
  在展示层拼；
- 分页：``offset`` + ``limit``，本客户端固定 ``limit=100``；
- 重试：只对传输层错误（连不上 / 读超时）重试 2 次（线性退避 0.6 s / 1.2 s）。
  导入是"整体替换"语义，重试安全；4xx 一律不重试。
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Callable, Optional
from urllib.parse import quote

import httpx

from mangaproof import __version__
from mangaproof.poprako import API_BASE_URL, SITE_URL, normalize_base_url
from mangaproof.poprako.errors import (
    PoprakoAuthError,
    PoprakoError,
    PoprakoForbiddenError,
    PoprakoHTTPError,
    PoprakoNetworkError,
    PoprakoValidationError,
)
from mangaproof.poprako.models import (
    Assignment,
    AuthSession,
    Chapter,
    Comic,
    ImportResult,
    Membership,
    PageArtwork,
    RemoteIssue,
    User,
    Workset,
)
from mangaproof.poprako.operation import Operation, OperationStopped, check_operation, operation
from mangaproof.poprako.transport import HttpConnection

log = logging.getLogger("mangaproof.poprako.client")

#: 单页条数。swagger 的 ``ListLimit200`` 暗示上限 200，这里取一半留余量。
PAGE_LIMIT = 100

#: 分页安全上限：超过就说明服务端行为异常，直接失败而不是死循环。
MAX_PAGES = 20

#: 传输层错误的重试间隔（秒）：第 n 次重试等 ``RETRY_DELAY × n``（线性退避）
RETRY_DELAY = 0.6

#: 默认重试次数（只对传输层错误：连不上 / 读超时）。导入是"整体替换"语义，重试安全
DEFAULT_MAX_RETRIES = 2

#: 默认超时：(连接, 读)。连接 5 s：代理挂掉时 5 s 内就报错，不必干等 10 s；
#: 读 20 s：整章导入的响应通常远小于此。
DEFAULT_TIMEOUT = (5.0, 20.0)

#: 探针"较慢"阈值（毫秒）：超过就在文案里标出来（只影响提示，不影响判定）
SLOW_PROBE_MS = 1500

_UNSET = object()

#: 代理允许的协议（httpx 只认这三个；socks5 由 httpx[socks] 提供）
PROXY_SCHEMES = ("http", "https", "socks5")

#: 代理测试目标：**Poprako 自己的站点**（2026-10-20 需求方，不再打谷歌）。
#: 拿得到任何 HTTP 响应就算链路通（401/403/404 也算）；代理是否可用只由
#: "能否把请求送到 Poprako"决定，与能不能访问谷歌无关。
PROXY_TEST_URL = f"{SITE_URL}/"

#: 代理地址长度上限（防止把整段 JSON 粘进来）
_PROXY_MAX_LEN = 300


def _upload_path(chapter_id: str) -> str:
    return f"chapters/{quote(chapter_id, safe='')}/issues/import"


def upload_target(server: str, chapter_id: str) -> tuple[str, bytes, int | None, bytes]:
    """按实际 HTTPX 请求生成互斥键，排除代理凭据、用户信息、查询和片段。"""
    url = httpx.URL(f"{normalize_base_url(server)}/{_upload_path(chapter_id)}")
    return url.scheme, url.raw_host, url.port, url.raw_path.split(b"?", 1)[0]


def validate_proxy(text: str) -> tuple[str, str]:
    """校验代理地址，返回 ``(规范化后的值, 错误说明)``。

    空值合法（= 直连，与更新模块同一口径，2026-10-20 决策）。
    """
    value = (text or "").strip()
    if not value:
        return "", ""
    if len(value) > _PROXY_MAX_LEN:
        return "", "代理地址过长"
    if any(ch.isspace() for ch in value):
        return "", "代理地址里不能有空格"
    if "://" not in value:
        return "", "代理地址需要带协议，例如 http://127.0.0.1:7890"
    try:
        url = httpx.URL(value)
    except (httpx.InvalidURL, ValueError):
        return "", "代理地址格式不对，例如 http://127.0.0.1:7890"
    if url.scheme not in PROXY_SCHEMES:
        return "", "只支持 http / https / socks5 代理"
    if not url.host:
        return "", "代理地址缺少主机名"
    return value, ""


def mask_proxy(text: str) -> str:
    """日志用的代理遮罩：``http://user:pass@host:port`` → ``http://***@host:port``。"""
    value = (text or "").strip()
    if not value:
        return ""
    try:
        url = httpx.URL(value)
    except (httpx.InvalidURL, ValueError):
        return "[REDACTED]" if "@" in value else value
    if url.userinfo:
        port = f":{url.port}" if url.port else ""
        return f"{url.scheme}://***@{url.host}{port}"
    return value


def probe_connection(
    proxy: str,
    *,
    timeout: float = 10.0,
    transport: httpx.BaseTransport | httpx.AsyncBaseTransport | None = None,
) -> tuple[bool, str, int]:
    """用候选代理（留空 = 直连）访问 **poprako.com**，并量出往返延迟。

    **不读写任何设置**（需求：测试只做临时连接）。判定标准只有一条：
    能不能经这条链路拿到 HTTP 响应（401/403/404 也算通）——不要求 200。

    走的客户端与业务请求**同一个构造函数**（:func:`HttpConnection`）：
    同一个 UA、同样 ``trust_env=False``、同样的超时口径，"测的就是用的"。

    :returns: ``(是否连通, 说明文本, 往返毫秒)``；连不上时毫秒是"等了多久才失败"。
    """
    value, error = validate_proxy(proxy)
    if error:
        return False, error, 0

    label = "代理" if value else "直连"
    started = time.perf_counter()
    try:
        client = HttpConnection(
            (timeout, timeout),
            {"User-Agent": f"MangaProof/{__version__}"},
            transport,
            value,
        )
        try:
            with operation(seconds=timeout) as scope:
                response = client.request(
                    scope, "GET", PROXY_TEST_URL, headers_only=True, timeout=scope.remaining(),
                )
        finally:
            client.close()
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        slow = "（较慢）" if elapsed_ms >= SLOW_PROBE_MS else ""
        return True, (
            f"{label}可用（poprako.com → HTTP {response.status_code}，"
            f"{elapsed_ms} ms）{slow}"
        ), elapsed_ms
    except OperationStopped as exc:
        return False, str(exc), int((time.perf_counter() - started) * 1000)
    except httpx.HTTPError as exc:
        elapsed = time.perf_counter() - started
        return False, (
            f"{label}不可用：{type(exc).__name__}（{elapsed:.1f} s）"
        ), int(elapsed * 1000)
    except Exception as exc:  # pragma: no cover —— 代理串非法等
        elapsed = time.perf_counter() - started
        return False, f"{label}不可用：{type(exc).__name__}", int(elapsed * 1000)


#: 构造客户端的契约：``(base_url, proxy)`` 两个位置参数。
#:
#: UI 层只认这个契约（方便测试注入假客户端）；**不要**直接拿
#: :class:`PoprakoClient` 当工厂——它的第二个位置参数是 ``token``，
#: ``proxy`` 是关键字参数（曾因此让代理静默失效，见 docs/开发踩坑记录.md）。
ClientFactory = Callable[[str, str], "PoprakoClient"]


def create_client(base_url: str, proxy: str = "") -> "PoprakoClient":
    """按 :data:`ClientFactory` 契约构造客户端（代理走关键字参数）。"""
    return PoprakoClient(base_url, proxy=proxy)


class PoprakoClient:
    """Poprako API 的薄封装。一个实例 = 一个令牌 + 一个 base_url。"""

    def __init__(
        self,
        base_url: str = API_BASE_URL,
        token: str = "",
        *,
        proxy: str = "",
        timeout: tuple[float, float] = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        retry_delay: float = RETRY_DELAY,
        transport: httpx.BaseTransport | httpx.AsyncBaseTransport | None = None,
        user_agent: Optional[str] = None,
    ):
        self._base_url = normalize_base_url(base_url)
        self._token = (token or "").strip()
        proxy_value, proxy_error = validate_proxy(proxy)
        if proxy_error:
            log.warning("忽略非法的代理地址（%s）：%s", proxy_error, mask_proxy(proxy))
        self._proxy = proxy_value
        self._timeout = timeout
        self._max_retries = max(0, int(max_retries))
        self._retry_delay = max(0.0, float(retry_delay))
        headers = {
            "Accept": "application/json",
            "User-Agent": user_agent or f"MangaProof/{__version__}",
        }
        # 留空 = 直连；非空 = 只走该代理（与更新模块同一口径，用户决策 2026-10-20）
        self._http = HttpConnection(timeout, headers, transport, self._proxy)

    # -- 生命周期 ----------------------------------------------------------

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "PoprakoClient":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- 状态 --------------------------------------------------------------

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def proxy(self) -> str:
        return self._proxy

    @property
    def token(self) -> str:
        return self._token

    @token.setter
    def token(self, value: str) -> None:
        self._token = (value or "").strip()

    @property
    def has_token(self) -> bool:
        return bool(self._token)

    # -- 鉴权 --------------------------------------------------------------

    def login(self, qid: str, password: str) -> AuthSession:
        """``POST /auth/login``。成功后把令牌记在实例上，后续请求自动带。"""
        data = self._request(
            "POST",
            "auth/login",
            json_body={"qid": qid, "password": password},
            auth=False,
        )
        session = AuthSession.from_api(data)
        if not session.token:
            raise PoprakoError("登录响应缺少令牌")
        self._token = session.token
        log.info("Poprako 登录成功")
        return session

    def me(self) -> User:
        """``GET /users/me``：校验令牌并取昵称/qid。"""
        return User.from_api(self._request("GET", "users/me"))

    def logout(self) -> None:
        """``POST /auth/logout``：服务端只清 Cookie；Bearer 客户端丢弃本地令牌即可。

        这里仍发一次（失败由调用方吞掉），只为保持与网页端一致的会话语义。
        """
        self._request("POST", "auth/logout", json_body={}, auth=False)

    # -- 层级：团队 → 项目集 → 作品 → 章节 -----------------------------------

    def my_teams(self) -> list[Membership]:
        """``GET /members/me?incl=team``：当前用户所属团队（带团队名与角色）。"""
        rows = self._paged("members/me", {"incl": ["team"]})
        return [Membership.from_api(row) for row in rows]

    def worksets(self, team_id: str) -> list[Workset]:
        rows = self._paged(f"teams/{quote(team_id, safe='')}/worksets", {})
        return [Workset.from_api(row) for row in rows]

    def comics(
        self,
        workset_id: str,
        *,
        progress: Optional[Callable[[int, int], None]] = None,
    ) -> list[Comic]:
        """只列未归档作品（需求 §6.3）。

        注意这个端点的 data 是**对象**而不是数组：
        ``{comics, pinned_chapters, pinned_chapter_assignments}``
        （swagger 的 ``ListComicInfosVal``，poprako-web 也按 ``data.comics`` 解码）。

        ``progress(pages_done, rows)`` 每读完一页回调一次——作品可能有很多页，
        界面要靠它显示"第几页 / 已获取多少条"。
        """
        rows = self._paged(
            f"worksets/{quote(workset_id, safe='')}/comics",
            {"status": "active"},
            key="comics",
            progress=progress,
        )
        return [Comic.from_api(row) for row in rows if not row.get("is_archived")]

    def chapters(self, comic_id: str) -> list[Chapter]:
        rows = self._paged(f"comics/{quote(comic_id, safe='')}/chapters", {})
        return [Chapter.from_api(row) for row in rows]

    def chapter(self, chapter_id: str) -> Chapter:
        return Chapter.from_api(self._request("GET", f"chapters/{quote(chapter_id, safe='')}"))

    # -- 页面与问题 --------------------------------------------------------

    def page_artworks(self, chapter_id: str) -> list[PageArtwork]:
        data = self._request("GET", f"chapters/{quote(chapter_id, safe='')}/page-artworks")
        rows = data if isinstance(data, list) else []
        return [PageArtwork.from_api(row) for row in rows if isinstance(row, dict)]

    def issues(self, chapter_id: str) -> list[RemoteIssue]:
        """读远端现有问题。

        **只用于**「统计将被清空的规模」与「保留未映射页」两件事，
        不写入任务、不参与本地统计（需求 §9.2 的单向上传边界）。
        """
        data = self._request("GET", f"chapters/{quote(chapter_id, safe='')}/issues")
        rows = data if isinstance(data, list) else []
        return [RemoteIssue.from_api(row) for row in rows if isinstance(row, dict)]

    def chapter_assignments(self, chapter_id: str) -> list[Assignment]:
        """``GET /assignments?chapter_id=…``：该章节的全部分工（含每个人的角色位）。

        导入权限看的是**这一张表里我自己的 REVIEWER 位**，不是团队角色。
        """
        rows = self._paged("assignments", {"chapter_id": chapter_id})
        return [Assignment.from_api(row) for row in rows]

    def join_chapter(self, chapter_id: str, roles: int) -> Assignment:
        """``POST /assignments/join``：自助加入章节分工（body 是 snake_case）。

        服务端会校验角色位是否允许自助申请；不满足时抛 403
        （:class:`PoprakoForbiddenError`）。
        """
        data = self._request(
            "POST",
            "assignments/join",
            json_body={"chapter_id": chapter_id, "roles": int(roles)},
        )
        return Assignment.from_api(data)

    def import_issues(self, chapter_id: str, payload: dict[str, Any]) -> ImportResult:
        """``POST /chapters/{id}/issues/import``：整体替换该章问题。"""
        data = self._request(
            "POST",
            _upload_path(chapter_id),
            json_body=payload,
        )
        return ImportResult.from_api(data)

    # -- 内部：请求 / 分页 / 解析 -------------------------------------------

    def _url(self, path: str) -> str:
        return f"{self._base_url}/{path.lstrip('/')}"

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = _UNSET,
        params: Optional[dict[str, Any]] = None,
        auth: bool = True,
    ) -> Any:
        check_operation()
        url = self._url(path)
        headers: dict[str, str] = {}
        content: Optional[bytes] = None
        if json_body is not _UNSET:
            content = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if auth and self._token:
            headers["Authorization"] = f"Bearer {self._token}"

        with operation() as scope:
            return self._send(scope, method, path, url, content, params, headers)

    def _send(
        self, scope: Operation, method: str, path: str, url: str, content: bytes | None,
        params: dict[str, Any] | None, headers: dict[str, str],
    ) -> Any:
        attempt = 0
        started = time.monotonic()
        while True:
            remaining = scope.remaining()
            connect, read = self._timeout
            timeout = httpx.Timeout(min(read, remaining), connect=min(connect, remaining))
            try:
                response = self._http.request(
                    scope, method, url, content=content, params=params, headers=headers, timeout=timeout,
                )
                break
            except httpx.TransportError as exc:
                scope.remaining()
                if attempt < self._max_retries:
                    attempt += 1
                    log.info(
                        "Poprako %s %s 传输失败（%s），重试 %d/%d",
                        method, path, type(exc).__name__, attempt, self._max_retries,
                    )
                    if self._retry_delay:
                        # 线性退避：第 1 次等 0.6 s、第 2 次等 1.2 s
                        scope.backoff(self._retry_delay * attempt)
                    continue
                log.warning(
                    "Poprako %s %s 传输失败（%s），已重试 %d 次",
                    method, path, type(exc).__name__, self._max_retries,
                )
                # via_proxy：让错误文案能说清"这次是直连还是走代理"（见 errors.user_message）
                raise PoprakoNetworkError(via_proxy=bool(self._proxy)) from exc

        elapsed_ms = int((time.monotonic() - started) * 1000)
        log.info("Poprako %s %s → HTTP %d (%d ms)", method, path, response.status_code, elapsed_ms)
        data = self._decode(response, method, path)
        scope.remaining()
        return data

    def _decode(self, response: httpx.Response, method: str, path: str) -> Any:
        if response.status_code == 204:
            return None

        try:
            payload = response.json()
        except ValueError:
            payload = None

        code: Optional[int] = None
        if isinstance(payload, dict) and isinstance(payload.get("code"), int):
            code = payload["code"]

        if response.status_code >= 400 or (code is not None and code != 0):
            self._raise_http(response.status_code, code, method, path)

        if isinstance(payload, dict):
            return payload.get("data")
        return payload

    @staticmethod
    def _raise_http(status: int, code: Optional[int], method: str, path: str) -> None:
        # 日志只记方法/路径/状态/业务码：令牌与请求体绝不出现（需求 §12）
        log.warning("Poprako %s %s → HTTP %d（code %s）", method, path, status, code)
        if status == 401:
            raise PoprakoAuthError(status, code)
        if status == 403:
            raise PoprakoForbiddenError(status, code)
        if status == 422:
            raise PoprakoValidationError(status, code)
        message = f"HTTP {status}" + (f"（code {code}）" if code is not None else "")
        raise PoprakoHTTPError(message, status=status, code=code)

    @operation()
    def _paged(
        self,
        path: str,
        params: dict[str, Any],
        *,
        key: Optional[str] = None,
        progress: Optional[Callable[[int, int], None]] = None,
    ) -> list[dict[str, Any]]:
        """拉取全部分页。

        ``key`` 用于"列表被包在对象里"的端点（``/worksets/{id}/comics`` 返回
        ``{comics, pinned_chapters, pinned_chapter_assignments}``）；其余端点仍是
        裸数组。**形态不符时抛错**，而不是静默返回空列表——空列表和"解析失败"
        在界面上必须能区分开（否则就是"作品下拉一片空白、也不知道为什么"）。
        """
        items: list[dict[str, Any]] = []
        offset = 0
        for _ in range(MAX_PAGES):
            check_operation()
            query = dict(params)
            query["offset"] = offset
            query["limit"] = PAGE_LIMIT
            data = self._request("GET", path, params=query)
            chunk = self._list_of(data, key, path)
            items.extend(chunk)
            if progress is not None:
                progress(offset // PAGE_LIMIT + 1, len(items))
            if len(chunk) < PAGE_LIMIT:
                return items
            offset += PAGE_LIMIT
        raise PoprakoError(f"分页超过 {MAX_PAGES} 页上限，已中止")

    @staticmethod
    def _list_of(data: Any, key: Optional[str], path: str) -> list[dict[str, Any]]:
        """从响应 data 里取出列表；形态不符抛 :class:`PoprakoError`。"""
        if isinstance(data, list):
            return [row for row in data if isinstance(row, dict)]
        if key and isinstance(data, dict) and isinstance(data.get(key), list):
            return [row for row in data[key] if isinstance(row, dict)]
        if data is None:
            # {code:0, data:null} 当作空列表（服务端偶发，不明显是错误）
            return []

        detail = f"data.{key}" if key else "data"
        top = sorted(data)[:8] if isinstance(data, dict) else type(data).__name__
        log.warning("Poprako %s 返回结构不符（期望 %s 为列表）；顶层：%s", path, detail, top)
        raise PoprakoError(
            f"接口返回结构不符：{path} 的 {detail} 不是列表（顶层键：{top}）"
        )
