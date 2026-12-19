# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""主程序与安装器共同判读上次安装记录，区分已提交、明确未提交和证据不足。"""

from __future__ import annotations

import json
import logging
import re
import stat
from enum import Enum, auto
from pathlib import Path
from typing import Any, Mapping

log = logging.getLogger(__name__)


class InstallOutcome(Enum):
    COMMITTED = auto()
    INCOMPLETE = auto()
    UNKNOWN = auto()


def directory_id(path: Path) -> str:
    """目录内容可能已被部分清理，不能按目录时间或文件清单识别。"""
    try:
        info = path.lstat()
    except OSError:
        return ""
    if not stat.S_ISDIR(info.st_mode) or not info.st_ino:
        return ""
    if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return ""
    return f"{info.st_dev}:{info.st_ino}"


def session_file(install: Path) -> Path:
    # 与安装目录同级，跨用户、跨缓存可见。不能放进 .app 或会被部分删除的 .old。
    return install.with_name(f".{install.name}.update-session")


def read_session(install: Path) -> str:
    """只认安装器写出的随机会话号。空串表示不存在，异常或未知内容必须保留。"""
    path = session_file(install)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return ""
    if stat.S_ISREG(info.st_mode) and info.st_size < 128:
        match = re.fullmatch(rb"MangaProof ([0-9a-f]{32})\n", path.read_bytes())
        if match:
            return match[1].decode("ascii")
    raise OSError(f"安装会话文件无法识别：{path}")


def release_session(install: Path, session: str) -> None:
    """只在旧目录已消失时清理本次记录，失败可留给下次安装。"""
    if not session:
        return
    old = install.with_name(install.name + ".old")
    try:
        if not old.exists() and not old.is_symlink() and read_session(install) == session:
            session_file(install).unlink()
    except OSError as exc:
        log.info("清理安装会话文件失败：%s", exc)


def matches_replacement(
    install: Path, record: Mapping[str, object], *, allow_missing_install: bool = False,
) -> bool:
    """旧目录可能正等待回滚，新目录尚未创建。两份俱在时都需要匹配。"""
    try:
        session = read_session(install)
        if not session or session != record.get("session"):
            return False
        old_id = directory_id(install.with_name(install.name + ".old"))
        if not old_id or old_id != record.get("old_id"):
            return False
        current_id = directory_id(install)
        if allow_missing_install and not current_id:
            try:
                install.lstat()
            except FileNotFoundError:
                return True
        return bool(current_id and current_id == record.get("install_id"))
    except OSError:
        return False


def normalize_version(value: str) -> str:
    """版本号归一：去空白、去前缀 ``v``、小写（``v1.1.0.alpha`` == ``1.1.0.Alpha``）。"""
    return (value or "").strip().lstrip("vV").lower()


def read_marker(path: Path) -> dict[str, Any] | None:
    """读成功标记。

    主格式是 JSON，同时容忍 ``key=value`` 文本行，
    方便主程序在极端情况下用一行 shell 写标记。
    """
    try:
        raw = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    text = raw.strip()
    if not text:
        return {}
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            return data
    except ValueError:
        pass
    parsed: dict[str, Any] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        parsed[key.strip()] = value.strip()
    return parsed or None


def previous_install_outcome(
    previous: Mapping[str, object] | None,
    *,
    install_dir: Path,
    platform: str,
    status_file: Path,
    marker: Path,
) -> InstallOutcome:
    """校验当前已知路径与上次会话，绝不按历史文件里的路径访问磁盘。"""
    if not previous or previous.get("renamed_old") is not True:
        return InstallOutcome.UNKNOWN
    expected = {
        "install_dir": str(install_dir),
        "old_dir": str(install_dir.with_name(install_dir.name + ".old")),
        "success_marker": str(marker),
        "status_file": str(status_file),
        "platform": platform,
    }
    if any(previous.get(name) != value for name, value in expected.items()):
        return InstallOutcome.UNKNOWN
    # 路径、版本甚至可执行文件都可能相同。核对实际目录和安装位置的会话号，
    # 避免缓存切换或文件系统复用目录编号时，把历史记录套到另一轮替换上。
    if not matches_replacement(install_dir, previous):
        return InstallOutcome.UNKNOWN
    phase = previous.get("phase")
    token = previous.get("token")
    version = previous.get("version")
    if not isinstance(token, str) or not token.strip():
        return InstallOutcome.UNKNOWN
    if not isinstance(version, str) or not normalize_version(version):
        return InstallOutcome.UNKNOWN

    # 清理可能已移除标记。文件存在但内容损坏或与状态矛盾时不能当作已清理。
    try:
        mode = marker.lstat().st_mode
    except FileNotFoundError:
        marker_present = False
    except OSError:
        return InstallOutcome.UNKNOWN
    else:
        if not stat.S_ISREG(mode):
            return InstallOutcome.UNKNOWN
        data = read_marker(marker)
        if not data or data.get("token") != token:
            return InstallOutcome.UNKNOWN
        marked_version = data.get("version")
        if not isinstance(marked_version, str):
            return InstallOutcome.UNKNOWN
        if normalize_version(marked_version) != normalize_version(version):
            return InstallOutcome.UNKNOWN
        marker_present = True

    if phase in ("CLEANUP", "SUCCESS"):
        return InstallOutcome.COMMITTED
    if marker_present:
        if phase in ("LAUNCH_NEW", "WAIT_SUCCESS"):
            return InstallOutcome.COMMITTED
    elif phase in ("RENAME_OLD", "EXTRACT", "RESTORE_DATA", "ROLLBACK", "FAILED"):
        return InstallOutcome.INCOMPLETE
    # 启动后未见标记，既可能是初始化中断，也可能是清理时丢了标记。
    return InstallOutcome.UNKNOWN
