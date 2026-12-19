# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""安装参数、退出码和可替换的系统操作，供安装流程和启动握手共用。"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from enum import IntEnum
from pathlib import Path
from typing import Callable

from updater import privilege, rollback, state as state_mod
from updater.processes import ProcessOps
from updater.ui import NullReporter, Reporter

log = logging.getLogger("mangaproof.updater.installer")

#: 等待新版写入成功标记的上限（需求 §59：最长 60 秒）
SUCCESS_TIMEOUT = 60.0
#: 等待主程序退出的上限（§46：主程序确认安装器启动成功后主动退出）
PARENT_EXIT_TIMEOUT = 30.0
#: 轮询间隔
POLL_INTERVAL = 0.25
#: 跟踪的 pid 消失后，按**进程名**重新找到主程序的宽限期。
#: macOS 用 ``open -n -a`` 启动 .app：spawn 拿到的 pid 是 ``open`` 自己的，
#: 它必然秒退，而真正的 app 由 LaunchServices 稍后拉起（冷启动 / Gatekeeper
#: 校验可能要几秒）。一退出就判失败就是 2026-09-24 实测的误报。
RELOCATE_TIMEOUT = 20.0
#: 按进程名查询的最小间隔（``ps -A`` 不便宜，不必每个 poll 都查一次）
LOOKUP_INTERVAL = 0.5


class ExitCode(IntEnum):
    """安装器退出码（0 = 成功；其余非 0，并在 stderr/日志给出可读原因）。"""

    OK = 0
    USAGE = 2            # 参数错误（argparse 同码）
    VALIDATION = 10      # 参数/环境/权限校验失败
    BACKUP = 20          # 备份用户数据失败
    VERIFY = 30          # 更新包校验失败（§53）
    REPLACE = 40         # RENAME_OLD 失败（§54）
    EXTRACT = 50         # 解压失败或解压后主程序不存在（§52）
    RESTORE = 60         # 恢复用户数据失败（§56）
    LAUNCH = 70          # 新版无法启动（§62）
    SUCCESS_TIMEOUT = 80 # 新版提前退出 / 60 秒内没有成功标记（§59/§60）
    ROLLBACK_FAILED = 81 # 回滚本身失败（§63，最严重）
    CANCELLED = 82       # 用户在提权对话框中取消（§42）
    INTERNAL = 90        # 未预期的内部异常


class InstallerFailure(Exception):
    """安装流程中的可预期失败（携带退出码与可读原因）。"""

    def __init__(self, code: ExitCode, message: str):
        self.code = code
        super().__init__(message)


@dataclass
class InstallerOptions:
    """CLI 参数的规范化结果（全部是绝对路径，需求 §45：不得依赖 cwd）。"""

    install_dir: Path
    package: Path
    data_backup: Path
    success_marker: Path
    version: str
    token: str
    platform: str
    sha256: str = ""
    parent_pid: int = 0
    status_file: Path | None = None
    cli: bool = False
    #: 调试逃生参数（§83）：跳过"只能由主程序调用"的提示与检查（默认严格）
    allow_direct_launch: bool = False
    #: 重跑自身（提权）用的完整 argv；由 main.py 填入
    rerun_argv: tuple[str, ...] = ()

    @property
    def state_path(self) -> Path:
        """安装器状态文件路径（**全流程只用一个**）。

        主程序侧约定：状态文件叫 ``installer-state.json``，放在 ``--status-file``
        的**同目录**里。因此 :func:`resolve_state_path` 的规则是：

        - 传的是 ``…/installer-state.json`` → 用它；
        - 传的是同目录下的其它名字，但那个文件**已存在**（主程序真的在用它）→ 用它；
        - 否则 → ``<--status-file 的目录>/installer-state.json``；
        - 完全没传 ``--status-file`` → ``<--success-marker 的目录>/installer-state.json``。
        """
        return resolve_state_path(self.status_file, self.success_marker)


@dataclass
class Runtime:
    """可注入的运行时接缝（默认都是真实实现）。"""

    reporter: Reporter = field(default_factory=NullReporter)
    store: state_mod.StateStore | None = None
    ops: ProcessOps = field(default_factory=ProcessOps)
    sleep: Callable[[float], None] = time.sleep
    now: Callable[[], float] = time.monotonic
    elevate: Callable[..., int] | None = None
    is_admin: Callable[[], bool] = privilege.is_admin
    needs_elevation: Callable[[Path], bool] = privilege.needs_elevation
    remove_tree: Callable[..., bool] = rollback.remove_tree
    replace_path: Callable[..., None] = rollback.replace_path
    #: 安装器自己的日志文件（``updater/main.py`` 建的那个）。收尾时会被复制到
    #: 程序目录 ``logs/`` 再连同更新包一起删掉；None = 没有日志可留存。
    log_path: Path | None = None
    success_timeout: float = SUCCESS_TIMEOUT
    parent_timeout: float = PARENT_EXIT_TIMEOUT
    poll_interval: float = POLL_INTERVAL
    #: pid 消失后按进程名重定位主程序的宽限期（见 :data:`RELOCATE_TIMEOUT`）
    relocate_timeout: float = RELOCATE_TIMEOUT
    #: 按进程名查询的最小间隔（见 :data:`LOOKUP_INTERVAL`）
    lookup_interval: float = LOOKUP_INTERVAL
    retries: int = 5
    retry_delay: float = 0.2
    user_kwargs: dict[str, int] = field(default_factory=dict)
    allow_elevation: bool = True

    @property
    def reporter_or_default(self) -> Reporter:
        return self.reporter if self.reporter is not None else NullReporter()


def resolve_state_path(status_file: Path | str | None, success_marker: Path | str) -> Path:
    """状态文件路径解析（跨进程契约：文件名固定为 ``installer-state.json``）。

    安装器只读写这一个状态文件（不另造名字）；详见
    :attr:`InstallerOptions.state_path`。
    """
    if status_file is None:
        return Path(success_marker).parent / state_mod.STATE_FILE_NAME
    given = Path(status_file)
    if given.name == state_mod.STATE_FILE_NAME:
        return given
    if given.exists():
        # 主程序确实在用这个文件（例如它自己初始化过）→ 尊重现状，不另起炉灶
        log.warning(
            "状态文件名不是约定的 %s，但该文件已存在，按现状使用：%s",
            state_mod.STATE_FILE_NAME, given,
        )
        return given
    return given.parent / state_mod.STATE_FILE_NAME
