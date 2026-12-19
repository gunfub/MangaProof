# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""Poprako 令牌存取（需求 §5.3；设计文档 §5.1）。

与自更新系统的 CDK 同一套策略（见 ``mangaproof/update/cdk_store.py``），
但**独立一份实现与独立的 keyring 用户名**——平台之间不共用凭据代码：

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
import secrets
from collections.abc import Callable
from typing import Any, Optional

from mangaproof.poprako import normalize_base_url
from mangaproof.utils.platform import is_android_strict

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


def _keyring_module() -> Optional[Any]:
    """导入 keyring；Android 上直接返回 ``None``（不打包 keyring）。"""
    if is_android_strict():
        return None
    try:
        import keyring  # noqa: PLC0415 —— 桌面专有依赖，必须延迟导入

        return keyring
    except Exception:
        log.info("keyring 不可用（未安装或导入失败），Poprako 令牌将存于 settings.json")
        return None


def keyring_available() -> bool:
    """实测 keyring **真的可用**（不能只看能不能 import）。

    做法：随机值完整走一遍 set → get → delete；任何一步失败都判不可用。
    """
    module = _keyring_module()
    if module is None:
        return False
    probe_value = secrets.token_hex(8)
    try:
        module.set_password(KEYRING_SERVICE, _PROBE_KEY, probe_value)
        if module.get_password(KEYRING_SERVICE, _PROBE_KEY) != probe_value:
            return False
        return True
    except Exception as exc:
        log.info("keyring 后端不可用，回退到 settings.json：%s", type(exc).__name__)
        return False
    finally:
        try:
            module.delete_password(KEYRING_SERVICE, _PROBE_KEY)
        except Exception:
            pass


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


def _remove(module: Any, key: str) -> bool:
    try:
        module.delete_password(KEYRING_SERVICE, key)
        return not module.get_password(KEYRING_SERVICE, key)
    except Exception as exc:
        # 多数后端删除不存在的键也会抛异常。
        try:
            if not module.get_password(KEYRING_SERVICE, key):
                return True
        except Exception:
            pass
        log.warning("未能清理 Poprako 凭据库条目：%s", type(exc).__name__)
        return False


def _store_verified(module: Any, key: str, token: str) -> bool:
    try:
        module.set_password(KEYRING_SERVICE, key, token)
        return module.get_password(KEYRING_SERVICE, key) == token
    except Exception as exc:
        log.info("写入 Poprako 凭据库失败：%s", type(exc).__name__)
        return False


def _can_clear_entry(module: Any, settings: Any, previous: str, known_token: str) -> bool:
    """旧配置和失效登录不得删除另一个服务器或新登录已经发布的正式条目。"""
    if previous == "none" or (not previous and not known_token):
        return False
    try:
        published = module.get_password(KEYRING_SERVICE, _BINDING_KEY)
        if previous:
            return previous == published
        # 无绑定的旧配置只能凭原本持有的令牌确认归属。仅凭相同服务器不足以区分账号。
        value = (module.get_password(KEYRING_SERVICE, KEYRING_USERNAME) or "").strip()
        return value == known_token and (not published or _binding(settings, known_token) == published)
    except Exception as exc:
        log.warning("无法确认 Poprako 凭据归属，保留凭据库条目：%s", type(exc).__name__)
        return False


def commit_token(
    settings: Any, token: str, persist: Callable[[], bool], *, previous_token: str = "",
) -> bool:
    """把登录信息和令牌一起提交。settings 是独立草稿，persist 原子写入该草稿。

    写配置前仅使用独立临时条目，保留旧配置仍需的正式条目。配置提交后才
    更新正式条目。若此时中断，读取端仍可按新配置的绑定找到临时条目。
    """
    module = _keyring_module()
    token = token.strip()
    previous = settings.token_binding
    known_token = previous_token or _plaintext(settings)
    binding = _binding(settings, token)
    key = _staged_key(binding)
    staged = bool(token and module is not None and _store_verified(module, key, token))
    settings.token = "" if staged else token
    settings.token_binding = binding
    saved = False
    try:
        saved = persist()
    finally:
        # 上次提交可能仍在使用同一临时条目，不能在重试失败时删掉它。
        if token and module is not None and (not saved or not staged) and binding != previous:
            _remove(module, key)
    if not saved:
        return False
    if module is not None:
        if staged:
            # 先放绑定再替换正式条目。未成功的步骤都可由绑定对应的临时条目兜底。
            if _store_verified(module, _BINDING_KEY, binding) and _store_verified(
                module, KEYRING_USERNAME, token
            ):
                _remove(module, key)
        elif (token or _can_clear_entry(module, settings, previous, known_token)) and _remove(
            module, KEYRING_USERNAME
        ):
            _remove(module, _BINDING_KEY)
        if previous and previous != "none" and previous != binding:
            _remove(module, _staged_key(previous))
    return True


def load_token(settings: Any) -> str:
    """新配置只接受绑定一致的令牌。旧文件沿用凭据库优先的读取顺序。"""
    binding = getattr(settings, "token_binding", "")
    if binding == "none":
        return ""
    plaintext = _plaintext(settings)
    if binding and plaintext:
        return plaintext if _binding(settings, plaintext) == binding else ""
    module = _keyring_module()
    if module is not None:
        keys = [KEYRING_USERNAME]
        if binding:
            keys.append(_staged_key(binding))
        for key in keys:
            try:
                value = (module.get_password(KEYRING_SERVICE, key) or "").strip()
                if not value:
                    continue
                expected = binding or module.get_password(KEYRING_SERVICE, _BINDING_KEY)
                if not expected or _binding(settings, value) == expected:
                    return value
            except Exception as exc:
                log.info("从 keyring 读取 Poprako 令牌失败：%s", type(exc).__name__)
    return "" if binding else plaintext


def save_token(settings: Any, token: str) -> str:
    """保存令牌，返回实际落点（:data:`STORE_KEYRING` / :data:`STORE_SETTINGS`）。

    空值等同清除（返回 :data:`STORE_NOWHERE`）。keyring 写成功后**清空明文**，
    保证同一个令牌不会同时存在于两处。
    """
    value = (token or "").strip()
    if hasattr(settings, "token_binding"):
        commit_token(settings, value, lambda: True)
        if not value:
            return STORE_NOWHERE
        return STORE_SETTINGS if settings.token else STORE_KEYRING
    module = _keyring_module()

    if not value:
        clear_token(settings)
        return STORE_NOWHERE

    if module is not None and _store_verified(module, KEYRING_USERNAME, value):
        _set_plaintext(settings, "")
        return STORE_KEYRING

    _set_plaintext(settings, value)
    log.info("Poprako 令牌将在保存 settings.json 时以明文写入")
    return STORE_SETTINGS


def clear_token(settings: Any) -> None:
    """清除令牌：keyring 条目与 settings.json 明文一起删。"""
    if hasattr(settings, "token_binding"):
        commit_token(settings, "", lambda: True)
        return
    module = _keyring_module()
    if module is not None:
        try:
            module.delete_password(KEYRING_SERVICE, KEYRING_USERNAME)
        except Exception:
            pass  # 本来就没有 / 后端不支持删除
    _set_plaintext(settings, "")
    log.info("已请求清除 Poprako 令牌，明文字段待写入设置文件")


def migrate_plaintext(settings: Any) -> bool:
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
        if commit_token(settings, plaintext, lambda: not settings.token):
            return True
        settings.token_binding = previous
        return False
    module = _keyring_module()
    if module is None or not _store_verified(module, KEYRING_USERNAME, plaintext):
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
