# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""进程退出收尾（平台差异集中在这里）。

为什么 Android 上要绕过正常退出流程
------------------------------------
Qt 官方文档对这条退出路径有明确说明（Qt for Android Environment Variables 页，
`QT_ANDROID_NO_EXIT_CALL` 条目，Qt 6.11）：

    In some cases, an Android app might not be able to safely clean all threads
    while calling exit() and it might crash. This is because there are C++
    threads running and destroying these without joining them terminates an
    application. These threads cannot be joined because it's not possible to
    know if they are running.

这就是本项目真机上「关闭/退出应用时闪退」的机制（**QTBUG-85449 家族**，
"Android: crash on exit"）：退出阶段要跑全局析构与 Python 解释器 finalize，
会去销毁仍在运行的 Qt/C++ 线程 → 进程被 terminate。

Qt 官方给的绕行方式正是「不调用 `exit()`，交给 Android 系统处理，代价是不跑全局
析构」；本模块与它同向：Android 上直接 `os._exit()`，**跳过 CPython 收尾与
Qt/C++ 析构**，由系统回收进程。桌面平台保持 `sys.exit()` 的原有语义
（atexit、析构、缓冲区 flush 照常）。

退出前的保存与清理
------------------
- 正常关窗由 `MainWindow.closeEvent()` 保存任务和设置，任务写入失败时拒绝关闭。
- 若宿主直接结束事件循环，`MainWindow.dispose()` 在返回宿主前尝试保存任务，
  写入失败记入日志。此时无法再要求用户重试。
- **日志不丢**：`logging_setup` 用的 `RotatingFileHandler` 每条记录即 flush，
  另有实时 stderr 代理。
- 后台线程：正常关窗可在等待超时时取消关闭。外部退出只作有限等待。

补充：`QT_ANDROID_NO_EXIT_CALL=1` 对本路径**无效**——它只作用于 Qt 自己那条收尾
（`androidjnimain.cpp`：main 返回后 `if (!qEnvironmentVariableIsSet(
"QT_ANDROID_NO_EXIT_CALL")) exit(ret);`），而我们的进程由 Python 主导退出。
它也**不必**设置：其语义是"让进程别退出"，一旦某条原生路径先返回、而这里的
`os._exit()` 没跑到，结果会从"崩溃"变成"卡死"（更糟）。故仅作文档记录。

参考：https://doc.qt.io/qt-6/android-environment-variables.html
（"Enabling or disabling workarounds" → `QT_ANDROID_NO_EXIT_CALL`）
"""

from __future__ import annotations

import os
import sys
from typing import NoReturn

from mangaproof.utils.platform import PlatformFacts, current_platform


def is_android() -> bool:
    """退出兼容策略，允许 ANDROID_ROOT。业务逻辑使用 is_android_strict。"""
    return current_platform().android_exit


def exit_app(code: int | None = 0, *, facts: PlatformFacts | None = None) -> NoReturn:
    """退出进程；Android 上跳过收尾流程（见模块 docstring）。"""
    exit_code = 0 if code is None else int(code)
    if (facts or current_platform()).android_exit:
        os._exit(exit_code)
    sys.exit(exit_code)
