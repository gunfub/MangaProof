# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""进程平台事实及其两种 Android 判定。

p4a 的 CPython 可能把 Android 报成 Linux。Qt 的 currentType() 由编译期平台
决定，可补足这个差异。ANDROID_ROOT 可能由桌面开发环境继承，只用于
兼容旧版退出策略，不参与业务判定（缩放、菜单栏、更新等）。
"""

from __future__ import annotations

import logging
import os
import platform
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

log = logging.getLogger("mangaproof.utils.platform")

OS_WINDOWS = "windows"
OS_LINUX = "linux"
OS_MACOS = "macos"
OS_ANDROID = "android"


def _process_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def _android(sys_platform: str, qt_os_type: str) -> bool:
    return sys_platform == "android" or qt_os_type == "Android"


def _qt_os_type() -> str:
    try:
        from PySide6.QtCore import QOperatingSystemVersion

        return QOperatingSystemVersion.currentType().name
    except Exception:  # Qt 缺失或绑定异常时，不能仅凭环境变量启用 Android 功能
        log.debug("读取 QOperatingSystemVersion 失败", exc_info=True)
        return "unknown"


@dataclass(frozen=True, slots=True)
class PlatformFacts:
    """一次启动的只读快照。machine 保持系统报告的架构名，更新协议自行映射。"""

    sys_platform: str
    machine: str
    frozen: bool = False
    qt_os_type: str = "unknown"
    android_root: bool = False

    @classmethod
    def detect(cls) -> PlatformFacts:
        try:
            machine = (platform.machine() or "").strip().lower()
        except Exception:
            log.debug("读取 CPU 架构失败", exc_info=True)
            machine = ""
        return cls(
            sys_platform=sys.platform,
            machine=machine,
            frozen=_process_frozen(),
            qt_os_type=_qt_os_type(),
            android_root=bool(os.environ.get("ANDROID_ROOT")),
        )

    @property
    def android(self) -> bool:
        return _android(self.sys_platform, self.qt_os_type)

    @property
    def android_exit(self) -> bool:
        return self.android or self.android_root

    @property
    def os_key(self) -> str:
        if self.android:
            return OS_ANDROID
        if self.sys_platform == "win32":
            return OS_WINDOWS
        if self.sys_platform == "darwin":
            return OS_MACOS
        return OS_LINUX

    @property
    def source_run(self) -> bool:
        # p4a APK 不设 sys.frozen，同样允许下载发行包。
        return is_source_run(frozen=self.frozen, android=self.android)


_active: ContextVar[PlatformFacts | None] = ContextVar("mangaproof.platform", default=None)


@contextmanager
def use_platform(facts: PlatformFacts) -> Iterator[None]:
    """在当前调用上下文内为兼容入口提供同一快照。新线程应显式传递快照。"""
    token = _active.set(facts)
    try:
        yield
    finally:
        _active.reset(token)


def current_platform() -> PlatformFacts:
    """独立组件未经过启动入口时，按调用时的环境判定。"""
    return _active.get() or PlatformFacts.detect()


def is_frozen() -> bool:
    """路径服务也可独立使用，不需要初始化 Qt。"""
    facts = _active.get()
    return facts.frozen if facts else _process_frozen()


def is_windows() -> bool:
    """Windows 原生接口及动态库判断，无需导入 Qt。"""
    facts = _active.get()
    return facts.os_key == OS_WINDOWS if facts else sys.platform == "win32"


def qt_os_type_name() -> str:
    """Qt 判定的操作系统类型名，供日志与诊断使用。"""
    facts = _active.get()
    return facts.qt_os_type if facts else _qt_os_type()


def is_android_strict() -> bool:
    """仅依据解释器和 Qt 的平台标识判定 Android。"""
    facts = _active.get()
    # 独立调用时只读严格判定所需的两项，不访问环境或探测 CPU。
    return facts.android if facts else _android(sys.platform, _qt_os_type())


def is_source_run(*, frozen: bool | None = None, android: bool | None = None) -> bool:
    """源码运行不提供发行包下载。保留单独指定两项事实的调用方式。"""
    if frozen is None:
        frozen = is_frozen()
    if android is None:
        android = is_android_strict()
    return not frozen and not android
