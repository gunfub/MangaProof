# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""更新凭证（MirrorChyan CDK / GitHub Token）的存储与迁移。

两类凭证走**同一套**存取逻辑，界面上也保持同一套语义（改完不立即生效，
点「保存并检查更新」或「下载更新」时才落盘）：

- **CDK**：MirrorChyan 下载用（需求 §14、§15）；
- **GitHub Token**：仅 api.github.com 的资产元数据请求（2026-10-20 追加），
  用来缓解匿名「60 次/小时/IP」的限流，见 :func:`mangaproof.update.sources.github_plan`。

存储策略（两类凭证一致）：

- **桌面端**：优先系统凭据库（keyring），逻辑命名固定为
  ``service = MangaProof``、``username = mirrorchyan_cdk / github_token``；
  但**不能只判断 import 是否成功** —— 必须实测当前 backend 能否
  ``set`` / ``get`` / ``delete`` 成功（无桌面会话的 Linux、纯 SSH 环境里
  keyring 能 import 却用不了）；
- **失败回退**：写 ``settings.json`` 的 ``update.mirrorchyan_cdk`` /
  ``update.github_token`` 明文；
- **Android**：不打包 keyring（需求 §14），直接存 settings.json
  （应用私有目录，只有应用自己可读）；
- **清空或回退**：设置文件先记录每项凭据的明确选择，提交后再删旧条目。
  即使系统拒删也不再读回旧值。无此标记的历史文件仍优先使用系统凭据库。

迁移（需求 §15）：桌面端若发现 settings.json 里有明文 CDK 且 keyring 可用，
则 写入 keyring → 重新读取验证 → 删除明文。keyring 不可用时**保留明文**，
且**绝不因为 keyring 失败而禁用更新功能**。

安全（需求 §16）：凭证不进日志。本模块所有日志只输出"存到哪了"，
凭据库适配器不记录后端返回值或异常文本。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum, auto
from typing import Any

from mangaproof.utils.credential_store import CredentialStore, KeyringBackend, ReadResult, open_store

log = logging.getLogger("mangaproof.update.cdk_store")

#: keyring 的逻辑命名（需求 §14：逻辑命名必须固定）
KEYRING_SERVICE = "MangaProof"
KEYRING_USERNAME = "mirrorchyan_cdk"
KEYRING_USERNAME_GITHUB_TOKEN = "github_token"

STORED_IN_KEYRING = "keyring"
STORED_IN_SETTINGS = "settings.json"
#: 空值：两处都已清除，没存到任何地方
STORED_NOWHERE = ""

#: 探测 keyring 可用性时用的临时键（用完立即删除，不污染用户凭据）
_PROBE_USERNAME = "__mangaproof_probe__"


def keyring_available(*, backend: KeyringBackend | None = None) -> bool:
    """实测临时条目的写入、回读和删除。"""
    store = open_store(backend)
    return store is not None and store.probe(_PROBE_USERNAME, _PROBE_USERNAME)


# --- 通用存取（CDK / GitHub Token 共用） -------------------------------------

@dataclass(frozen=True, slots=True)
class _Entry:
    attr: str
    username: str
    label: str

    def load(self, settings: Any, backend: KeyringBackend | None) -> str:
        plaintext = str(getattr(settings, self.attr, "") or "")
        if getattr(settings, f"{self.attr}_from_settings", False):
            return plaintext
        store = open_store(backend)
        if store is None:
            return plaintext
        return store.read(KEYRING_SERVICE, self.username).value or plaintext

    def prepare(self, settings: Any, value: str, store: CredentialStore | None) -> str:
        """准备独立草稿。清空或回退时，先让草稿明确忽略旧条目，暂不删除。"""
        value = (value or "").strip()
        stored = bool(value) and store is not None and store.write_verified(
            KEYRING_SERVICE, self.username, value,
        )
        setattr(settings, self.attr, "" if stored else value)
        setattr(settings, f"{self.attr}_from_settings", not stored)
        if stored:
            return STORED_IN_KEYRING
        if not value:
            return STORED_NOWHERE
        log.info("%s 将在保存 settings.json 时以明文写入", self.label)
        return STORED_IN_SETTINGS

    def save(self, settings: Any, value: str, backend: KeyringBackend | None) -> str:
        """兼容直接更新内存设置的单项入口。需提交文件时使用 commit_credentials。"""
        store = open_store(backend)
        location = self.prepare(settings, value, store)
        if store is not None and location != STORED_IN_KEYRING:
            if store.remove(KEYRING_SERVICE, self.username):
                # 单项接口同步完成清理后，仍允许 credential_rollback 恢复原条目。
                setattr(settings, f"{self.attr}_from_settings", False)
        return location


_CDK = _Entry("cdk", KEYRING_USERNAME, "CDK")
_GITHUB = _Entry("github_token", KEYRING_USERNAME_GITHUB_TOKEN, "GitHub Token")


def _snapshot(store: CredentialStore) -> dict[str, ReadResult]:
    return {
        entry.username: store.read(KEYRING_SERVICE, entry.username)
        for entry in (_CDK, _GITHUB)
    }


def _restore(store: CredentialStore, before: dict[str, ReadResult]) -> bool:
    ok = True
    for key, previous in before.items():
        # 无法确认原值时不得当成空条目删除，另一项仍应尝试恢复。
        if previous.failed:
            ok = False
            continue
        current = store.read(KEYRING_SERVICE, key)
        if current.failed:
            ok = False
        elif current.value != previous.value:
            if previous.value is None:
                restored = store.remove(KEYRING_SERVICE, key)
            else:
                restored = store.write_verified(KEYRING_SERVICE, key, previous.value)
            if not restored:
                ok = False
    return ok


def credential_rollback(*, backend: KeyringBackend | None = None) -> Callable[[], bool]:
    """记录凭据库原值。不能从文件回退，否则无法区分原来没有条目的情况。"""
    store = open_store(backend)
    if store is None:
        return lambda: True
    before = _snapshot(store)
    return lambda: _restore(store, before)


class CommitStatus(Enum):
    SAVED = auto()
    CLEANUP_FAILED = auto()
    SAVE_FAILED = auto()
    ROLLBACK_FAILED = auto()


def commit_credentials(
    draft: Any, cdk: str | None, github_token: str | None, persist: Callable[[], bool], *,
    backend: KeyringBackend | None = None,
) -> CommitStatus:
    """只提交编辑过的凭据。None 保留原值及来源，空字符串表示用户主动清空。

    打开窗口时可能未能读取系统凭据库，不能据此推断清空或明文回退的意图。
    只有 persist 成功后才允许清理旧条目。
    """
    store = open_store(backend) if cdk is not None or github_token is not None else None
    attempted = {}
    cleanup = []
    for entry, value in ((_CDK, cdk), (_GITHUB, github_token)):
        if value is None:
            continue
        key = entry.username
        # 无法获取回滚所需的旧值时，不能在落盘前改写这一项。
        if store is not None and value.strip():
            previous = store.read(KEYRING_SERVICE, key)
            if not previous.failed:
                attempted[key] = previous
        location = entry.prepare(draft, value, store if key in attempted else None)
        if location != STORED_IN_KEYRING:
            cleanup.append(key)

    try:
        saved = persist()
    except Exception:
        log.warning("更新设置提交异常")
        saved = False
    if not saved:
        if store is not None and not _restore(store, attempted):
            return CommitStatus.ROLLBACK_FAILED
        return CommitStatus.SAVE_FAILED

    status = CommitStatus.SAVED
    if store is not None:
        for key in cleanup:
            if not store.remove(KEYRING_SERVICE, key):
                status = CommitStatus.CLEANUP_FAILED
    return status


# --- MirrorChyan CDK ---------------------------------------------------------

def load_cdk(update_settings: Any, *, backend: KeyringBackend | None = None) -> str:
    """读取 CDK。历史配置优先使用系统凭据库。"""
    return _CDK.load(update_settings, backend)


def save_cdk(
    update_settings: Any, value: str, *, backend: KeyringBackend | None = None,
) -> str:
    """保存 CDK，返回实际落点（``keyring`` / ``settings.json``；清空时为空串）。

    桌面端写入 keyring 成功时，**清空** settings.json 里的明文；
    失败则写明文（需求 §14：不得因 keyring 失败而禁用更新功能）。
    """
    return _CDK.save(update_settings, value, backend)


def clear_cdk(update_settings: Any, *, backend: KeyringBackend | None = None) -> None:
    """清除 CDK（两处都清）。"""
    save_cdk(update_settings, "", backend=backend)


def migrate_plaintext_cdk(update_settings: Any, *, backend: KeyringBackend | None = None) -> bool:
    """需求 §15：settings.json 明文 CDK → keyring → 验证 → 删除明文。

    :returns: 是否真的完成了迁移（``False`` 表示无需迁移或 keyring 不可用）。
    """
    plaintext = str(getattr(update_settings, "cdk", "") or "").strip()
    if not plaintext:
        return False
    store = open_store(backend)
    if store is None or not store.probe(_PROBE_USERNAME, _PROBE_USERNAME):
        log.info("keyring 不可用，保留 settings.json 中的明文 CDK")
        return False
    if not getattr(update_settings, "cdk_from_settings", False):
        # 打开更新窗口会先迁移再加载。旧文件里的明文可能已过期，不能覆盖优先条目。
        current = store.read(KEYRING_SERVICE, KEYRING_USERNAME)
        if current.failed or (current.value and current.value != plaintext):
            return False
    if not store.write_verified(KEYRING_SERVICE, KEYRING_USERNAME, plaintext):
        log.warning("CDK 迁移失败，保留明文")
        return False

    update_settings.cdk = ""
    update_settings.cdk_from_settings = False
    log.info("CDK 已迁移到系统凭据库，待写入设置文件以删除明文")
    return True


# --- GitHub Token（2026-10-20 追加） -----------------------------------------

def load_github_token(update_settings: Any, *, backend: KeyringBackend | None = None) -> str:
    """读取 GitHub Token。历史配置优先使用系统凭据库。"""
    return _GITHUB.load(update_settings, backend)


def save_github_token(
    update_settings: Any, value: str, *, backend: KeyringBackend | None = None,
) -> str:
    """保存 GitHub Token，返回实际落点；传空串即两处一起清除。"""
    return _GITHUB.save(update_settings, value, backend)


def clear_github_token(update_settings: Any, *, backend: KeyringBackend | None = None) -> None:
    """清除 GitHub Token（两处都清）。"""
    save_github_token(update_settings, "", backend=backend)


__all__ = [
    "KEYRING_SERVICE",
    "KEYRING_USERNAME",
    "KEYRING_USERNAME_GITHUB_TOKEN",
    "STORED_IN_KEYRING",
    "STORED_IN_SETTINGS",
    "STORED_NOWHERE",
    "clear_cdk",
    "clear_github_token",
    "CommitStatus",
    "commit_credentials",
    "credential_rollback",
    "keyring_available",
    "load_cdk",
    "load_github_token",
    "migrate_plaintext_cdk",
    "save_cdk",
    "save_github_token",
]
