# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""一个同步窗口中的账号草稿、已验证连接和待提交凭据。"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from enum import Enum, auto
from typing import TYPE_CHECKING
from weakref import ref

from mangaproof.poprako import credentials, normalize_base_url
from mangaproof.poprako.errors import PoprakoAuthError, PoprakoError
from mangaproof.poprako.models import User
from mangaproof.poprako.operation import check_operation

if TYPE_CHECKING:
    from mangaproof.config.settings import PoprakoSettings, Settings, SettingsManager
    from mangaproof.poprako.client import ClientFactory, PoprakoClient

log = logging.getLogger(__name__)


class SaveStatus(Enum):
    SAVED = auto()
    DECLINED = auto()
    CONFLICT = auto()
    FAILED = auto()


@dataclass(frozen=True, slots=True)
class VerifiedLogin:
    user: User
    token: str = field(repr=False)


class LoginSession:
    """仅在本次应用运行期间保留临时登录，不把令牌写进设置或凭据库。"""

    def __init__(self):
        self.clear()

    def clear(self) -> None:
        self._owner: ref[Settings] | None = None
        self._server = self._user_id = self._token = ""

    def store(self, settings: Settings, token: str) -> None:
        self.clear()
        if token and not settings.poprako.keep_signed_in:
            self._owner = ref(settings)
            self._server = normalize_base_url(settings.poprako.base_url)
            self._user_id = settings.poprako.user_id
            self._token = token

    def restore(self, settings: Settings) -> str:
        current = settings.poprako
        if (
            self._owner and self._owner() is settings
            and self._server == normalize_base_url(current.base_url)
            and self._user_id == current.user_id
        ):
            return self._token
        return ""


def _needs_cleanup(settings: PoprakoSettings) -> bool:
    return not settings.keep_signed_in and (settings.token_binding != "none" or bool(settings.token))


def clear_legacy_login(manager: SettingsManager) -> bool:
    """旧版本关闭保持登录后仍会保存令牌。即使不再打开同步窗口也要停用。"""
    current = manager.settings
    if not _needs_cleanup(current.poprako):
        return True
    draft = replace(current, poprako=replace(current.poprako))
    return credentials.commit_token(draft.poprako, "", lambda: manager.save(draft))


def verify(client: PoprakoClient) -> User:
    check_operation()
    user = client.me()
    if not user.id.strip():
        raise PoprakoError("用户信息缺少账号 ID，请重新登录")
    return user


def login(client: PoprakoClient, qid: str, password: str) -> VerifiedLogin:
    """只在独立的候选连接上登录。后台验证期间，原连接继续归原账号所有。"""
    try:
        session = client.login(qid, password)
    except PoprakoAuthError:
        raise PoprakoError("登录失败：QQ 号或密码不正确") from None
    if not session.token.strip():
        raise PoprakoError("登录响应缺少令牌")
    if not session.user_id.strip():
        raise PoprakoError("登录响应缺少账号 ID，请重新登录")
    try:
        user = verify(client)
    except PoprakoAuthError:
        raise PoprakoError("登录失败：新令牌无法通过验证，请重新登录") from None
    if session.user_id != user.id:
        raise PoprakoError("登录响应与用户信息不一致，请重新登录")
    return VerifiedLogin(user, session.token)


def _close(client: PoprakoClient) -> None:
    try:
        client.close()
    except Exception as exc:
        log.warning("Poprako 连接关闭失败：%s", type(exc).__name__)
    client.token = ""


class PoprakoAccount:
    """主线程独占。请求持有连接快照，结束后才能切换或关闭对应连接。"""

    def __init__(
        self, settings: Settings, factory: ClientFactory, session: LoginSession | None = None,
    ):
        self._settings = settings
        self._session = session or LoginSession()
        self._saved = replace(settings.poprako)
        self._saved_token = "" if self._saved.keep_signed_in else self._session.restore(settings)
        self.draft = replace(settings.poprako)
        self._factory = factory
        self._client_server = normalize_base_url(self.draft.base_url)
        try:
            self.client = factory(self.draft.base_url, self.draft.proxy)
        except Exception as exc:
            # 构造异常会经过主窗口的日志和错误框，不能附带原始代理串。
            raise PoprakoError(f"无法创建同步连接（{type(exc).__name__}）") from None
        self._candidate: tuple[str, PoprakoClient] | None = None
        # None 表示凭据没有改动，空字符串表示已退出登录。
        self._pending_token: str | None = None
        self._logout_pending = False
        self._keyring_ok: bool | None = None
        # 旧版本即使取消保持登录也会留下凭据。禁止复用，下次提交清理。
        self.dirty = _needs_cleanup(self.draft)
        self.saving = False
        self._closed = False

    @property
    def pending_login(self) -> bool:
        return bool(self._pending_token) or (
            self.draft.keep_signed_in and not self._saved.keep_signed_in and bool(self.client.token)
        )

    @property
    def keyring_ok(self) -> bool:
        if self._keyring_ok is None:
            self._keyring_ok = credentials.keyring_available()
        return self._keyring_ok

    def restore(self) -> bool:
        # 窗口构造与启动校验之间可能已切换账号。连接按窗口快照建立，
        # 不允许从后来更改的共享配置或临时登录获取凭据。
        if (
            self._pending_token is not None or self._saved_login_changed()
            or self._client_server != normalize_base_url(self._saved.base_url)
            or self.draft.user_id != self._saved.user_id
        ):
            return False
        token = (
            credentials.load_token(self._saved)
            if self._saved.keep_signed_in else self._saved_token
        )
        if self._saved_login_changed():
            return False
        self.client.token = self._saved_token = token
        return bool(self.client.token)

    def verified(self, user: User) -> None:
        current = self.draft
        if (current.user_id, current.qid, current.nickname) != (user.id, user.qid, user.nickname):
            current.user_id, current.qid, current.nickname = user.id, user.qid, user.nickname
            self.dirty = True

    def begin_login(self, base_url: str) -> PoprakoClient:
        if self._candidate is not None:
            raise RuntimeError("已有登录请求")
        client = self._factory(base_url, self.draft.proxy)
        if client is self.client:
            raise ValueError("登录需要独立连接")
        self._candidate = base_url, client
        return client

    def login_failed(self) -> None:
        candidate, self._candidate = self._candidate, None
        if candidate is not None:
            _close(candidate[1])

    def accept_login(self, result: VerifiedLogin) -> None:
        if self._candidate is None:
            raise RuntimeError("登录请求已结束")
        previous = self.client
        self.draft.base_url, self.client = self._candidate
        self._client_server = normalize_base_url(self.draft.base_url)
        self._candidate = None
        _close(previous)
        self.client.token = self._pending_token = result.token
        self.draft.token = ""
        self._keyring_ok = None
        self.verified(result.user)
        self.dirty = True

    def logout(self) -> None:
        self._logout_pending = True
        self.client.token = self._pending_token = self.draft.token = ""
        self.draft.user_id = self.draft.qid = self.draft.nickname = ""
        self.dirty = True

    def _saved_login_changed(self) -> bool:
        return self._saved != self._settings.poprako or (
            not self._saved.keep_signed_in
            and self._session.restore(self._settings) != self._saved_token
        )

    def expire(self) -> bool:
        """只撤销收到 401 的令牌。返回是否还需提交已保存凭据的清除。"""
        saved = self._settings.poprako
        if self._saved_login_changed():
            # 其他窗口已替换登录。本窗口不能再提交旧身份的任何变动。
            self.client.token = ""
            self._pending_token = None
            self.dirty = False
            return False
        if (
            self.client.token != self._saved_token
            or normalize_base_url(self.draft.base_url) != normalize_base_url(saved.base_url)
        ):
            # 仅撤回尚未提交的新身份。此前对原登录的退出和保存偏好仍需兑现。
            self.client.token = ""
            self._pending_token = None
            self.draft = replace(
                saved, keep_signed_in=self.draft.keep_signed_in,
                preserve_unmapped=self.draft.preserve_unmapped, rank_comics=self.draft.rank_comics,
            )
            if self._logout_pending:
                self.logout()
            else:
                self.dirty = self.draft != saved or _needs_cleanup(saved)
            return False
        if not saved.keep_signed_in:
            # 临时令牌没有落盘。即使用户随后放弃其他设置，也不能恢复失效的会话。
            self._session.clear()
            self._saved_token = ""
        self.logout()
        return True

    def rebuild(self) -> bool:
        """仅针对已提交的代理重建。保留当前服务器和令牌，失败时仍使用原连接。"""
        try:
            client = self._factory(self.draft.base_url, self.draft.proxy)
        except Exception as exc:
            log.warning("Poprako 客户端重建失败：%s", type(exc).__name__)
            return False
        previous = self.client
        client.token = previous.token
        self.client = client
        self._client_server = normalize_base_url(self.draft.base_url)
        if previous is not client:
            _close(previous)
        return True

    def save(
        self, commit: Callable[[Settings], bool] | None, confirm_plaintext: Callable[[], bool],
    ) -> SaveStatus:
        """每次尝试用新副本提交，令牌回退明文时必须再次确认。"""
        if self.saving:
            return SaveStatus.FAILED
        if self._saved_login_changed():
            return SaveStatus.CONFLICT
        draft = replace(self.draft)
        token = self._pending_token
        session_token = self._saved_token if token is None else token
        if not draft.keep_signed_in:
            # 先经原有事务停用持久凭据，提交成功后才发布内存登录。
            token = "" if _needs_cleanup(draft) else None
        elif not self._saved.keep_signed_in and token is None:
            token = session_token
        failure = SaveStatus.FAILED

        def persist() -> bool:
            nonlocal failure
            if token and draft.token:
                self._keyring_ok = False
                if not confirm_plaintext():
                    failure = SaveStatus.DECLINED
                    return False
                if self._saved_login_changed():
                    failure = SaveStatus.CONFLICT
                    return False
            if commit is None:
                self._settings.poprako = draft
                return True
            return commit(replace(self._settings, poprako=draft))

        self.saving = True
        try:
            saved = persist() if token is None else credentials.commit_token(
                draft, token, persist, previous_token=self._saved_token,
            )
            if not saved:
                return failure
        except Exception as exc:
            log.warning("同步设置提交失败：%s", type(exc).__name__)
            return SaveStatus.FAILED
        finally:
            self.saving = False
        self.draft = replace(draft)
        self._saved = replace(self._settings.poprako)
        self._saved_token = session_token
        if token is not None or self._pending_token is not None:
            self._session.store(self._settings, session_token)
        if token:
            self._keyring_ok = not draft.token
        self._pending_token = None
        self._logout_pending = False
        self.dirty = False
        return SaveStatus.SAVED

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self.login_failed()
            _close(self.client)
            self._saved_token = ""
            self._pending_token = None
