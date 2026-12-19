# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""Poprako 令牌存取（需求 §5.3；设计文档 §5.1）。

与更新凭据共享系统凭据库适配器，使用独立的条目和提交策略。

- 桌面端优先系统凭据库 ``keyring``（service ``MangaProof``，username ``poprako_token``）；
- keyring 实测不可用（或 Android 不打包 keyring）→ 回退 ``settings.json`` 明文，
  并且**必须**由界面明示（需求 §5.3、§12.5）；
- 空值 = 清除：keyring 条目与明文字段一起删，避免旧值被下次读取救回来。

``settings`` 参数是**鸭子类型**：任何拥有可读写 ``token`` 属性的对象都行
（正式实现是 ``config.settings.PoprakoSettings``，测试里用轻量桩）。
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable
from typing import Any

from mangaproof.poprako import normalize_base_url
from mangaproof.utils.credential_store import CredentialStore, KeyringBackend, open_store

log = logging.getLogger("mangaproof.poprako.credentials")

#: keyring 的逻辑命名（与 CDK 相同 service，用户名各自独立）
KEYRING_SERVICE = "MangaProof"
KEYRING_USERNAME = "poprako_token"
# 恢复旧配置时也要核对正式条目所属的服务器，旧文件自身没有绑定字段。
_BINDING_KEY = "poprako_token_binding"

#: 保存落点（界面据此显示"令牌存哪"）
STORE_KEYRING = "keyring"
STORE_SETTINGS = "settings.json"
STORE_NOWHERE = ""

#: 探测 keyring 可用性用的临时键（用完立即删除，不污染用户凭据）
_PROBE_KEY = "__mangaproof_poprako_probe__"


def keyring_available(*, backend: KeyringBackend | None = None) -> bool:
    """实测临时条目的写入、回读和删除。"""
    store = open_store(backend)
    return store is not None and store.probe(KEYRING_SERVICE, _PROBE_KEY)


def _plaintext(settings: Any) -> str:
    value = getattr(settings, "token", "")
    return value.strip() if isinstance(value, str) else ""


def _set_plaintext(settings: Any, value: str) -> None:
    try:
        setattr(settings, "token", value)
    except Exception:  # pragma: no cover —— 只读桩对象
        log.warning("无法写入 Poprako 令牌明文字段（settings 只读）")


def _binding(settings: Any, token: str) -> str:
    """只让同一服务器、同一令牌的组合通过，避免使用其他登录留下的凭据。"""
    if not token:
        return "none"
    url = normalize_base_url(settings.base_url)
    return hashlib.sha256(f"{url}\0{token}".encode("utf-8")).hexdigest()


def _staged_key(binding: str) -> str:
    return f"{KEYRING_USERNAME}.{binding}"


def _can_clear_entry(
    store: CredentialStore, settings: Any, previous: str, known_token: str,
) -> bool:
    """旧配置和失效登录不得删除另一个服务器或新登录已经发布的正式条目。"""
    if previous == "none" or (not previous and not known_token):
        return False
    published = store.read(KEYRING_SERVICE, _BINDING_KEY)
    if published.failed:
        return False
    if previous:
        return previous == published.value
    # 无绑定的旧配置只能凭原本持有的令牌确认归属。仅凭相同服务器不足以区分账号。
    current = store.read(KEYRING_SERVICE, KEYRING_USERNAME)
    return (current.value or "").strip() == known_token and (
        published.value is None or _binding(settings, known_token) == published.value
    )


def commit_token(
    settings: Any, token: str, persist: Callable[[], bool], *, previous_token: str = "",
    backend: KeyringBackend | None = None,
) -> bool:
    """把登录信息和令牌一起提交。settings 是独立草稿，persist 原子写入该草稿。

    写配置前仅使用独立临时条目，保留旧配置仍需的正式条目。配置提交后才
    更新正式条目。若此时中断，读取端仍可按新配置的绑定找到临时条目。
    """
    store = open_store(backend)
    token = token.strip()
    previous = settings.token_binding
    known_token = previous_token or _plaintext(settings)
    binding = _binding(settings, token)
    key = _staged_key(binding)
    staged = bool(token) and store is not None and store.write_verified(KEYRING_SERVICE, key, token)
    settings.token = "" if staged else token
    settings.token_binding = binding
    saved = False
    try:
        saved = persist()
    finally:
        # 上次提交可能仍在使用同一临时条目，不能在重试失败时删掉它。
        if token and store is not None and (not saved or not staged) and binding != previous:
            store.remove(KEYRING_SERVICE, key)
    if not saved:
        return False
    if store is not None:
        if staged:
            # 先放绑定再替换正式条目。未成功的步骤都可由绑定对应的临时条目兜底。
            if store.write_verified(KEYRING_SERVICE, _BINDING_KEY, binding) and store.write_verified(
                KEYRING_SERVICE, KEYRING_USERNAME, token
            ):
                store.remove(KEYRING_SERVICE, key)
        elif _can_clear_entry(store, settings, previous, known_token) and store.remove(
            KEYRING_SERVICE, KEYRING_USERNAME
        ):
            store.remove(KEYRING_SERVICE, _BINDING_KEY)
        if previous and previous != "none" and previous != binding:
            store.remove(KEYRING_SERVICE, _staged_key(previous))
    return True


def load_token(settings: Any, *, backend: KeyringBackend | None = None) -> str:
    """新配置只接受绑定一致的令牌。旧文件沿用凭据库优先的读取顺序。"""
    binding = getattr(settings, "token_binding", "")
    if binding == "none":
        return ""
    plaintext = _plaintext(settings)
    if binding and plaintext:
        return plaintext if _binding(settings, plaintext) == binding else ""
    store = open_store(backend)
    if store is not None:
        keys = [KEYRING_USERNAME]
        if binding:
            keys.append(_staged_key(binding))
        for key in keys:
            value = (store.read(KEYRING_SERVICE, key).value or "").strip()
            if not value:
                continue
            expected = binding
            if not expected:
                published = store.read(KEYRING_SERVICE, _BINDING_KEY)
                if published.failed:
                    continue  # 无法确认归属时，不能当成没有绑定的旧令牌。
                expected = published.value
            if expected is None or (
                hasattr(settings, "base_url") and _binding(settings, value) == expected
            ):
                return value
    return "" if binding else plaintext


def save_token(settings: Any, token: str, *, backend: KeyringBackend | None = None) -> str:
    """保存令牌，返回实际落点（:data:`STORE_KEYRING` / :data:`STORE_SETTINGS`）。

    空值等同清除（返回 :data:`STORE_NOWHERE`）。keyring 写成功后**清空明文**，
    保证同一个令牌不会同时存在于两处。
    """
    value = (token or "").strip()
    if hasattr(settings, "token_binding"):
        commit_token(settings, value, lambda: True, backend=backend)
        if not value:
            return STORE_NOWHERE
        return STORE_SETTINGS if settings.token else STORE_KEYRING
    if not value:
        clear_token(settings, backend=backend)
        return STORE_NOWHERE

    store = open_store(backend)
    if store is not None and store.write_verified(KEYRING_SERVICE, KEYRING_USERNAME, value):
        _set_plaintext(settings, "")
        return STORE_KEYRING

    _set_plaintext(settings, value)
    log.info("Poprako 令牌将在保存 settings.json 时以明文写入")
    return STORE_SETTINGS


def clear_token(settings: Any, *, backend: KeyringBackend | None = None) -> None:
    """清除令牌：keyring 条目与 settings.json 明文一起删。"""
    if hasattr(settings, "token_binding"):
        commit_token(settings, "", lambda: True, backend=backend)
        return
    store = open_store(backend)
    if store is not None:
        store.remove(KEYRING_SERVICE, KEYRING_USERNAME)
    _set_plaintext(settings, "")
    log.info("已请求清除 Poprako 令牌，明文字段待写入设置文件")


def migrate_plaintext(settings: Any, *, backend: KeyringBackend | None = None) -> bool:
    """发现明文且 keyring 可用时迁入 keyring 并删除明文。

    返回是否真的迁移了。**迁移失败绝不影响登录功能**：明文原样保留，
    下次仍能读到（与 CDK 的迁移策略一致）。
    """
    plaintext = _plaintext(settings)
    if not plaintext:
        return False
    if hasattr(settings, "token_binding"):
        previous = settings.token_binding
        if previous and previous != _binding(settings, plaintext):
            return False
        if commit_token(settings, plaintext, lambda: not settings.token, backend=backend):
            return True
        settings.token_binding = previous
        return False
    store = open_store(backend)
    if store is None or not store.write_verified(KEYRING_SERVICE, KEYRING_USERNAME, plaintext):
        return False
    _set_plaintext(settings, "")
    log.info("Poprako 令牌已写入系统凭据库，待保存设置以删除明文")
    return True


__all__ = [
    "KEYRING_SERVICE",
    "KEYRING_USERNAME",
    "STORE_KEYRING",
    "STORE_SETTINGS",
    "STORE_NOWHERE",
    "keyring_available",
    "commit_token",
    "load_token",
    "save_token",
    "clear_token",
    "migrate_plaintext",
]
