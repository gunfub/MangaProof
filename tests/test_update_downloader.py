# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""下载器单测（需求 §34/§35/§29/§30）。

全部离线（``httpx.MockTransport``）。重点覆盖：

- ``.part`` 生命周期：成功改名、失败/取消必删（§35）；
- 校验失败**绝不**留下正式文件（§53 的"破坏性操作前必须校验"）；
- 无 ``Content-Length`` 时用不确定进度（§34）；
- 代理/限速只作用于 GitHub 与 R2（§29/§30）。
"""

from __future__ import annotations

import hashlib
import logging
import sys
import time
import traceback
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

from mangaproof.update import downloader  # noqa: E402
from mangaproof.update.downloader import (  # noqa: E402
    DownloadCancelled,
    download_and_verify,
)
from mangaproof.update.errors import DownloadError  # noqa: E402
from mangaproof.update.models import DownloadPlan  # noqa: E402

BODY = b"MangaProof payload " * 8192          # 147 KB
DIGEST = hashlib.sha256(BODY).hexdigest()
FILENAME = "MangaProof-1.1.0.alpha-linux-x64.tar.gz"


def make_plan(**kw) -> DownloadPlan:
    base = dict(
        filename=FILENAME,
        url="https://download.mangaproof.priloba.com/stable/" + FILENAME,
        sha256=DIGEST,
        filesize=len(BODY),
        use_proxy=True,
        use_speed_limit=True,
        source="r2",
    )
    base.update(kw)
    return DownloadPlan(**base)


def body_transport(*, status: int = 200, body: bytes = BODY,
                   content_length: bool = True) -> httpx.MockTransport:
    headers = {"Content-Length": str(len(body))} if content_length else {}

    def handler(request: httpx.Request) -> httpx.Response:
        if status != 200:
            return httpx.Response(status, text="nope")
        # 传 content=bytes 时 httpx 会自动补上 Content-Length。
        return httpx.Response(200, stream=httpx.ByteStream(body), headers=headers)

    return httpx.MockTransport(handler)


def test_successful_download_verifies_and_renames(tmp_path: Path):
    final = download_and_verify(
        make_plan(), tmp_path, transport=body_transport()
    )
    assert final == tmp_path / FILENAME
    assert final.read_bytes() == BODY
    assert not (tmp_path / f"{FILENAME}.part").exists()


def test_progress_reports_phases_and_monotonic_bytes(tmp_path: Path):
    events: list[tuple[int, int | None, float | None, str]] = []
    download_and_verify(
        make_plan(), tmp_path,
        on_progress=lambda *a: events.append(a),
        transport=body_transport(),
    )
    assert events, "至少要报告一次进度"
    phases = [e[3] for e in events]
    assert downloader.PHASE_CONNECTING in phases
    assert downloader.PHASE_VERIFYING in phases
    downloaded = [e[0] for e in events]
    assert downloaded == sorted(downloaded), "已下载字节必须单调不减"
    assert downloaded[-1] == len(BODY)


def test_download_without_content_length(tmp_path: Path):
    """需求 §34：无 Content-Length 时仍要能下载（用不确定进度）。"""
    events = []
    final = download_and_verify(
        make_plan(filesize=None), tmp_path,
        on_progress=lambda *a: events.append(a),
        transport=body_transport(content_length=False),
    )
    assert final.read_bytes() == BODY
    totals = [total for _, total, _, phase in events if phase == downloader.PHASE_DOWNLOADING]
    assert totals and all(total is None for total in totals)


def test_checksum_mismatch_leaves_nothing_behind(tmp_path: Path):
    with pytest.raises(DownloadError):
        download_and_verify(
            make_plan(sha256="0" * 64), tmp_path, transport=body_transport()
        )
    assert not (tmp_path / FILENAME).exists()
    assert not (tmp_path / f"{FILENAME}.part").exists()


def test_size_mismatch_is_detected_before_hashing(tmp_path: Path):
    with pytest.raises(DownloadError) as exc:
        download_and_verify(
            make_plan(filesize=len(BODY) + 1), tmp_path, transport=body_transport()
        )
    assert "不完整" in str(exc.value)
    assert not (tmp_path / FILENAME).exists()


def test_missing_sha256_still_installs_but_warns(tmp_path: Path, caplog):
    """没有校验值时不阻断（R2 manifest 缺失的场景），但要留下告警日志。"""
    final = download_and_verify(
        make_plan(sha256=None), tmp_path, transport=body_transport()
    )
    assert final.exists()
    assert "跳过远端摘要校验" in caplog.text


def test_cancel_removes_part_file(tmp_path: Path):
    """中途取消：必须删掉 .part，且不产生正式文件（需求 §35）。

    用 1 MiB 负载（>CHUNK_SIZE 256 KiB）确保真的跨多块读取 ——
    否则 MockTransport 会一次给完，取消检查只落在开头/结尾，测不到"读到一半取消"。
    """
    body = b"y" * (1024 * 1024)
    part = tmp_path / f"{FILENAME}.part"
    written = []

    def progress(done, total, speed, phase):
        if done:
            written.append(done)

    with pytest.raises(DownloadCancelled):
        download_and_verify(
            make_plan(sha256=hashlib.sha256(body).hexdigest(), filesize=len(body)),
            tmp_path, on_progress=progress, cancel=lambda: bool(written),
            transport=body_transport(body=body),
        )
    assert written and 0 < written[0] < len(body)
    assert not (tmp_path / FILENAME).exists()
    assert not part.exists()


def test_cancel_before_start_does_not_write(tmp_path: Path):
    with pytest.raises(DownloadCancelled):
        download_and_verify(
            make_plan(), tmp_path, cancel=lambda: True, transport=body_transport()
        )
    assert list(tmp_path.iterdir()) == []


def test_cancel_at_verification_preserves_existing_package(tmp_path: Path):
    final = tmp_path / FILENAME
    final.write_bytes(b"old")
    phases = []
    with pytest.raises(DownloadCancelled):
        download_and_verify(
            make_plan(), tmp_path, transport=body_transport(),
            on_progress=lambda done, total, speed, phase: phases.append(phase),
            cancel=lambda: downloader.PHASE_VERIFYING in phases,
        )
    assert final.read_bytes() == b"old"
    assert not (tmp_path / f"{FILENAME}.part").exists()


def test_progress_error_removes_part_and_propagates(tmp_path: Path):
    def fail(done, total, speed, phase):
        if done:
            raise RuntimeError("进度发送中断")

    with pytest.raises(RuntimeError, match="进度发送中断"):
        download_and_verify(make_plan(), tmp_path, transport=body_transport(), on_progress=fail)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("cleanup_denied", [True, False])
def test_replace_error_survives_cleanup(tmp_path, monkeypatch, cleanup_denied):
    final = tmp_path / FILENAME
    part = tmp_path / f"{FILENAME}.part"
    final.write_bytes(b"old")
    failure = PermissionError("正式包被占用")

    def replace(path, target):
        assert path == part and target == final
        raise failure

    def denied(path, *, missing_ok):
        assert path == part and missing_ok
        raise PermissionError("临时文件被占用")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", replace)
        if cleanup_denied:
            patch.setattr(Path, "unlink", denied)
        with pytest.raises(PermissionError) as exc:
            download_and_verify(make_plan(), tmp_path, transport=body_transport())
    assert exc.value is failure
    assert final.read_bytes() == b"old"
    assert part.exists() == cleanup_denied


def test_http_error_becomes_download_error_without_partial_file(tmp_path: Path):
    with pytest.raises(DownloadError) as exc:
        download_and_verify(
            make_plan(), tmp_path, transport=body_transport(status=500)
        )
    assert "500" in str(exc.value)
    assert list(tmp_path.iterdir()) == []


def test_stale_part_file_is_replaced(tmp_path: Path):
    """上次中断留下的 .part 必须被清掉重下（第一版不做断点续传，§1/§35）。"""
    stale = tmp_path / f"{FILENAME}.part"
    stale.write_bytes(b"garbage from last run")
    final = download_and_verify(make_plan(), tmp_path, transport=body_transport())
    assert final.read_bytes() == BODY
    assert not stale.exists()


@pytest.mark.parametrize("source", ["mirrorchyan", "r2", "github"])
def test_download_ignores_env_and_only_uses_allowed_proxy(tmp_path, monkeypatch, source):
    """让 httpx 正常解析配置，若误用代理，非法协议会在发送前报错。"""
    for key in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(key, "invalid://env-proxy")
    seen = []

    def respond(request):
        seen.append(request)
        if len(seen) == 1:
            return httpx.Response(302, headers={"Location": "https://cdn.invalid/pkg"})
        return httpx.Response(200, content=BODY)

    # 指定 transport 会让 httpx 自动忽略环境代理。仅替换最底层发包操作。
    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(
        httpx.AsyncHTTPTransport, "handle_async_request", staticmethod(transport.handle_async_request),
    )
    direct = source == "mirrorchyan"
    plan = make_plan(source=source, use_proxy=not direct, use_speed_limit=not direct)
    bad_proxy = "invalid://user:secret@proxy"
    if not direct:
        with pytest.raises(DownloadError, match="代理") as exc:
            download_and_verify(plan, tmp_path, proxy=bad_proxy)
        assert "secret" not in "".join(traceback.format_exception(exc.value))
        assert not seen
    path = download_and_verify(plan, tmp_path, proxy=bad_proxy if direct else "")
    assert path.read_bytes() == BODY
    assert [str(request.url) for request in seen] == [plan.url, "https://cdn.invalid/pkg"]
    assert all(request.headers["User-Agent"] == "MangaProof" for request in seen)
    assert seen[0].extensions["timeout"] == dict(connect=15, read=30, write=30, pool=15)


@pytest.mark.parametrize("status", [200, 503, None])
def test_proxy_and_signed_url_never_reach_diagnostics(tmp_path, monkeypatch, caplog, status):
    caplog.set_level(logging.DEBUG)
    proxy = "http://login:proxy-secret@proxy.invalid:8080"
    plan = make_plan(url="https://cdn.invalid/path-secret?sig=signature-secret")

    def respond(request):
        if status is None:
            raise httpx.ReadTimeout(f"{proxy} {request.url}", request=request)
        return httpx.Response(status, content=BODY)

    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(
        httpx.AsyncHTTPTransport, "handle_async_request", staticmethod(transport.handle_async_request),
    )
    diagnostics = ""
    if status == 200:
        assert download_and_verify(plan, tmp_path, proxy=proxy).read_bytes() == BODY
    else:
        with pytest.raises(DownloadError, match="503" if status else "ReadTimeout") as exc:
            download_and_verify(plan, tmp_path, proxy=proxy)
        assert not list(tmp_path.iterdir())
        diagnostics = "".join(traceback.format_exception(exc.value))
    assert "secret" not in diagnostics + caplog.text


def test_speed_limit_actually_waits(tmp_path: Path):
    """限速生效：128 KB @ 1 MB/s 至少应花掉理论时间的若干成。"""
    body = b"x" * (128 * 1024)
    digest = hashlib.sha256(body).hexdigest()
    started = time.monotonic()
    download_and_verify(
        make_plan(sha256=digest, filesize=len(body)), tmp_path,
        speed_limit_mbps=1, transport=body_transport(body=body),
    )
    elapsed = time.monotonic() - started
    assert elapsed >= 0.05, f"限速没有生效（耗时 {elapsed:.3f}s）"


@pytest.mark.parametrize("limit", [0, None, -1, 1, 10])
@pytest.mark.parametrize("source", ["mirrorchyan", "r2", "github"])
def test_rate_is_mib_per_second_from_first_byte(tmp_path, monkeypatch, limit, source):
    """使用真实限速器，模拟握手等待和时钟前进，精确检查字节和时间单位。"""
    body = b"x" * (160 * 1024)
    now = 0.0
    waits = []

    def respond(request):
        nonlocal now
        now += 3.0
        return httpx.Response(200, content=body)

    def sleep(seconds):
        nonlocal now
        assert 0 < seconds <= 0.1 and len(waits) < 10
        waits.append(seconds)
        now += seconds

    limited = source != "mirrorchyan"
    plan = make_plan(
        source=source, use_proxy=limited, use_speed_limit=limited,
        sha256=hashlib.sha256(body).hexdigest(), filesize=len(body),
    )
    with monkeypatch.context() as clock:
        clock.setattr(time, "monotonic", lambda: now)
        clock.setattr(time, "sleep", sleep)
        path = download_and_verify(
            plan, tmp_path, speed_limit_mbps=limit, transport=httpx.MockTransport(respond),
        )
    assert path.read_bytes() == body
    if limited and limit and limit > 0:
        assert sum(waits) == pytest.approx(len(body) / (limit * 1024 * 1024))
    else:
        assert not waits


def test_cancel_during_throttle_before_first_write(tmp_path, monkeypatch):
    waits = []
    with monkeypatch.context() as clock:
        clock.setattr(time, "monotonic", lambda: sum(waits))
        clock.setattr(time, "sleep", waits.append)
        with pytest.raises(DownloadCancelled):
            download_and_verify(
                make_plan(), tmp_path, speed_limit_mbps=1, transport=body_transport(),
                cancel=lambda: bool(waits),
            )
    assert waits == [0.1]
    assert not list(tmp_path.iterdir())


def test_throttle_applies_backpressure_and_caps_credit_after_stall(tmp_path, monkeypatch):
    chunk = b"x" * (256 * 1024)
    body = chunk * 3
    reads = []
    now = 0.0

    def advance(seconds):
        nonlocal now
        now += seconds

    def chunks():
        for index in range(3):
            reads.append(now)
            if index == 1:
                advance(2.0)
            yield chunk

    plan = make_plan(filesize=len(body), sha256=hashlib.sha256(body).hexdigest())
    transport = httpx.MockTransport(lambda _: httpx.Response(200, content=chunks()))
    with monkeypatch.context() as clock:
        clock.setattr(time, "monotonic", lambda: now)
        clock.setattr(time, "sleep", advance)
        download_and_verify(plan, tmp_path, speed_limit_mbps=1, transport=transport)
    # 第一块付费后才读第二块。两秒停顿只攒下一块额度，第三块仍需等待。
    assert reads == pytest.approx([0, 0.25, 2.25])
    assert now == pytest.approx(2.5)


def test_unwritable_dest_dir_is_reported_actionably(tmp_path: Path, monkeypatch):
    """目标目录建不出来 → 给出能照着做的提示，而不是裸 errno（需求 §65）。

    Android 上这是**新引入的**失败模式：更新包写系统 Download，未授予
    「所有文件访问」时就会走这里。裸 errno 用户看不懂，也不提示该去授权。
    """
    def _deny(*_args, **_kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "mkdir", _deny)

    with pytest.raises(DownloadError) as excinfo:
        download_and_verify(make_plan(), tmp_path, transport=body_transport())

    text = str(excinfo.value)
    assert "无法写入更新包目录" in text
    assert "所有文件访问" in text, "要点明该去哪里授权"
    assert str(tmp_path) in text, "要带上具体目录，便于排查"
