# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""平台专有逻辑的运行时分发（需求 §6、§38、§39、§41、§42）。

**为什么必须运行时导入**（需求 §6）：Windows 不该加载 Linux 的提权依赖，
反之亦然；Android 更不该加载桌面提权模块。因此这里只做"判断系统 → 导入对应模块"，
各平台模块内部再去导入自己需要的第三方库（本包目前只用标准库）。

统一接口（各平台模块都必须实现）::

    install_dir() -> Path           # 需求 §38：被替换的那个目录
    parent_dir() -> Path            # 需求 §38：安装目录的父目录
    needs_elevation() -> bool       # 需求 §39：父目录是否可写（实测，不用 os.access）
    launch_installer(exe, args, *, elevate) -> int   # 需求 §41/§42/§46

Android 不在本包实现安装逻辑（需求 §65：Android 不使用独立安装器），
其模块只提供"安装目录"等最小信息，其余能力显式抛错。
"""

from __future__ import annotations

from types import MappingProxyType, ModuleType

from mangaproof.update.install_permissions import probe_writable
from mangaproof.utils.platform import (
    OS_ANDROID, OS_LINUX, OS_MACOS, OS_WINDOWS, PlatformFacts, current_platform,
)


class UnsupportedPlatformError(RuntimeError):
    """当前平台不支持该更新操作（例如 Android 没有独立安装器）。"""


def _load_android() -> ModuleType:
    from . import android

    return android


def _load_windows() -> ModuleType:
    from . import windows

    return windows


def _load_macos() -> ModuleType:
    from . import macos

    return macos


def _load_linux() -> ModuleType:
    from . import linux

    return linux


# OS 标识与实现模块同名。打包使用同一份登记表，无需加载各平台实现。
_LOADERS = MappingProxyType({
    OS_ANDROID: _load_android,
    OS_WINDOWS: _load_windows,
    OS_MACOS: _load_macos,
    OS_LINUX: _load_linux,
})
PLATFORM_MODULES = tuple(_LOADERS)
PLATFORM_IMPORTS = tuple(f"{__name__}.{name}" for name in PLATFORM_MODULES)


def current(facts: PlatformFacts | None = None) -> ModuleType:
    """导入并返回当前平台的模块（唯一入口）。"""
    name = current_name(facts)
    try:
        load = _LOADERS[name]
    except KeyError as exc:
        raise UnsupportedPlatformError(f"不支持的更新平台：{name}") from exc
    return load()


def current_name(facts: PlatformFacts | None = None) -> str:
    """当前平台模块名（日志用，避免为写日志而导入模块）。"""
    return (facts or current_platform()).os_key


__all__ = [
    "current",
    "current_name",
    "probe_writable",
    "PLATFORM_IMPORTS",
    "PLATFORM_MODULES",
    "UnsupportedPlatformError",
]
