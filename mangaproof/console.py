# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""控制台可见性控制。

规则（按运行方式与平台）：
- 直接运行 Python（python main.py）：始终保留控制台，设置开关不生效；
- Windows 打包产物（sys.frozen）：默认关闭控制台窗口（设置项 hide_console，
  默认 True）——FreeConsole() 直接销毁进程的控制台窗口（彻底消失，
  不是最小化隐藏）；在设置中关闭该开关后 AllocConsole() 新建控制台窗口
  并重定向 stdout/stderr，日志重新可见；
- macOS / Linux：没有独立控制台窗口概念——图形启动（--windowed）本就无
  终端输出，从终端启动时终端窗口属于终端程序，应用无权切换。
  由打包参数决定，运行时不做处理。
"""

from __future__ import annotations

import logging
import os
import sys
import threading

from mangaproof.utils.platform import PlatformFacts, current_platform, is_windows, use_platform

log = logging.getLogger("mangaproof.console")


def decide_console_hidden(
    is_frozen: bool, platform: str, hide_console_setting: bool
) -> bool:
    """纯逻辑：是否应隐藏控制台（可测试）。"""
    if not is_frozen:
        return False            # 直接运行 py 文件：始终保留控制台
    if platform != "win32":
        return False            # 非 Windows：运行时不可切换，交给构建参数
    return bool(hide_console_setting)


def _redirect_stdio_to_console() -> None:
    """把 stdout/stderr 重定向到新建的控制台窗口。"""
    try:
        con = open("CONOUT$", "w", encoding="utf-8", errors="replace", buffering=1)
        sys.stdout = con
        sys.stderr = con
    except OSError:
        log.debug("重定向标准输出到控制台失败", exc_info=True)


def _redirect_stdio_to_devnull() -> None:
    """控制台销毁后，标准输出改为写入空设备，避免写坏句柄报错。"""
    try:
        devnull = open(os.devnull, "w", encoding="utf-8")
        sys.stdout = devnull
        sys.stderr = devnull
    except OSError:
        pass


def set_console_visible(visible: bool) -> None:
    """Windows：关闭/打开本进程的控制台窗口。非 Windows no-op。

    - 关闭：FreeConsole() 彻底销毁进程的控制台窗口（直接消失，不是
      最小化隐藏）；若从 cmd/PowerShell 启动，仅解除与父终端进程的
      关联，终端窗口本身属于父进程、不会被销毁；
    - 打开：AllocConsole() 新建控制台窗口，并重定向 stdout/stderr。
    """
    if not is_windows():
        return
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        if visible:
            if not kernel32.GetConsoleWindow():
                kernel32.AllocConsole()
            _redirect_stdio_to_console()
        else:
            kernel32.FreeConsole()
            _redirect_stdio_to_devnull()
    except Exception:
        log.debug("控制台窗口切换失败", exc_info=True)


def apply_console_visibility(settings, *, facts: PlatformFacts | None = None) -> None:
    """按运行方式与设置决定控制台可见性（在设置加载后调用）。

    settings: Settings 对象（需含 hide_console 字段）。
    """
    facts = facts or current_platform()
    if not facts.frozen:
        log.info("控制台：显示（直接运行 Python，始终保留，设置开关不生效）")
        return
    if facts.sys_platform != "win32":
        # macOS / Linux 没有独立控制台窗口：图形启动（--windowed）本就没有
        # 终端输出；从终端启动时终端窗口属于终端程序，应用无权切换。
        log.info("控制台：由打包参数决定（%s 无独立控制台窗口，运行时不做处理）", facts.sys_platform)
        return
    _apply_windows_visibility(settings.hide_console, facts)


def _apply_windows_visibility(hide_console: bool, facts: PlatformFacts) -> None:
    hidden = decide_console_hidden(facts.frozen, facts.sys_platform, hide_console)
    with use_platform(facts):
        set_console_visible(not hidden)
    if hidden:
        log.info("控制台：已关闭（FreeConsole 销毁窗口，可在设置中重新打开）")
    else:
        log.info("控制台：已打开（AllocConsole）")


# 控制台和 stdout/stderr 都是进程级资源。同一时刻只允许一个后台调用，
# 系统调用阻塞期间的多次设置只保留最后一次，不让 UI 等待 AllocConsole。
_visibility_lock = threading.Lock()
_pending_visibility: tuple[bool, PlatformFacts] | None = None
_worker_running = False


def _process_visibility_changes() -> None:
    global _pending_visibility, _worker_running
    while True:
        with _visibility_lock:
            if _pending_visibility is None:
                _worker_running = False
                return
            request, _pending_visibility = _pending_visibility, None
        try:
            _apply_windows_visibility(*request)
        except (OSError, RuntimeError, ValueError):
            log.exception("切换控制台可见性失败")


def schedule_console_visibility(hide_console: bool, *, facts: PlatformFacts) -> None:
    """投递时固定本次提交的开关值和平台，空闲时启动一次消费线程。"""
    global _pending_visibility, _worker_running
    if not facts.frozen or facts.sys_platform != "win32":
        return
    with _visibility_lock:
        _pending_visibility = hide_console, facts
        if not _worker_running:
            threading.Thread(target=_process_visibility_changes, daemon=True).start()
            _worker_running = True
