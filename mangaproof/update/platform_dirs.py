# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""主程序按启动快照选择更新目录，路径拼接和文件操作由共享包负责。"""

from pathlib import Path

from mangaproof.utils.platform import current_platform, is_windows
from mangaproof_shared import platform_dirs as shared
from mangaproof_shared.platform_dirs import (
    DATA_BACKUP_DIRNAME,
    INSTALLER_DIRNAME,
    INSTALLER_NAME,
    PACKAGE_DIRNAME,
    STATE_FILE_NAME,
    SUCCESS_MARKER_NAME,
)


def __getattr__(name: str) -> str:
    # 兼容旧的模块属性读取，避免导入时把宿主系统固定为启动平台。
    if name == "PLATFORM_KEY":
        return current_platform().os_key
    raise AttributeError(name)


def installer_filename() -> str:
    return shared.installer_filename(windows=is_windows())


def temp_root() -> Path:
    return shared.temp_root(windows=is_windows())


def update_package_dir(*, create: bool = True) -> Path:
    return shared.update_package_dir(create=create, windows=is_windows())


def installer_dir(*, create: bool = True) -> Path:
    return shared.installer_dir(create=create, windows=is_windows())


def data_backup_dir(*, create: bool = True) -> Path:
    return shared.data_backup_dir(create=create, windows=is_windows())


def success_marker_path() -> Path:
    return shared.success_marker_path(windows=is_windows())


def state_file_path() -> Path:
    return shared.state_file_path(windows=is_windows())


def cleanup_temp_dirs() -> list[str]:
    return shared.cleanup_temp_dirs(windows=is_windows())


__all__ = [
    "DATA_BACKUP_DIRNAME", "INSTALLER_DIRNAME", "INSTALLER_NAME", "PACKAGE_DIRNAME",
    "PLATFORM_KEY", "STATE_FILE_NAME", "SUCCESS_MARKER_NAME", "cleanup_temp_dirs",
    "data_backup_dir", "installer_dir", "installer_filename", "state_file_path",
    "success_marker_path", "temp_root", "update_package_dir",
]
