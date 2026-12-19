# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""可选系统凭据库的存取边界。条目命名、回退、迁移与提交由调用方决定。"""

from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass, field
from typing import Protocol

from mangaproof.utils.platform import is_android_strict

log = logging.getLogger(__name__)


class KeyringBackend(Protocol):
    def get_password(self, service: str, username: str, /) -> str | None: ...
    def set_password(self, service: str, username: str, value: str, /) -> None: ...
    def delete_password(self, service: str, username: str, /) -> None: ...


def desktop_keyring() -> KeyringBackend | None:
    """延迟加载桌面依赖。第三方初始化和读写异常都可能携带原始凭据。"""
    try:
        import keyring
    except Exception:
        log.info("keyring 未安装或初始化失败")
        return None
    return keyring


def open_store(backend: KeyringBackend | None = None) -> CredentialStore | None:
    """Android 不加载桌面后端。桌面默认使用系统 keyring，也可传入独立后端。"""
    if is_android_strict():
        return None
    if backend is None:
        backend = desktop_keyring()
    return CredentialStore(backend) if backend is not None else None


@dataclass(frozen=True, slots=True)
class ReadResult:
    """只有读取成功时，None 才表示条目不存在。"""

    value: str | None = field(default=None, repr=False)
    failed: bool = False


class CredentialStore:
    """后端插件的异常类型不固定。仅在调用边界捕获，日志不带异常、条目名或值。"""

    def __init__(self, backend: KeyringBackend):
        self._backend = backend

    def read(self, service: str, key: str) -> ReadResult:
        try:
            value = self._backend.get_password(service, key)
        except Exception:
            log.info("读取系统凭据库失败")
            return ReadResult(failed=True)
        if value is not None and not isinstance(value, str):
            log.warning("系统凭据库返回了无效数据")
            return ReadResult(failed=True)
        if value is not None:
            try:
                value.encode("utf-8")
            except UnicodeEncodeError:
                # 某些系统后端会返回孤立代理码，不能参与令牌绑定或写入设置。
                log.warning("系统凭据库返回了无效字符")
                return ReadResult(failed=True)
        return ReadResult(value)

    def write_verified(self, service: str, key: str, value: str) -> bool:
        try:
            self._backend.set_password(service, key, value)
        except Exception:
            log.info("写入系统凭据库失败")
            return False
        result = self.read(service, key)
        if result.failed or result.value != value:
            log.warning("系统凭据库写入后回读核验失败")
            return False
        return True

    def remove(self, service: str, key: str) -> bool:
        """部分后端删除不存在的条目也会报错，最终以回读确认为准。"""
        try:
            self._backend.delete_password(service, key)
        except Exception:
            log.debug("系统凭据库删除请求异常，将复核条目是否存在")
        result = self.read(service, key)
        if result.failed or result.value is not None:
            log.warning("无法确认系统凭据库条目已清除")
            return False
        return True

    def probe(self, service: str, key: str) -> bool:
        """探测使用调用方预留的临时条目。即使写入后抛错也要尝试清理。"""
        value = secrets.token_hex(8)
        try:
            written = self.write_verified(service, key, value)
        finally:
            removed = self.remove(service, key)
        return written and removed
