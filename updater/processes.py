# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""安装器的跨平台进程启动、存活探测和名称查询。"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
from typing import Sequence

log = logging.getLogger("mangaproof.updater.processes")


def max_process_id(*, windows: bool) -> int:
    """Windows OpenProcess 接收 DWORD，Linux 和 macOS 的 pid_t 为有符号 32 位。"""
    return 0xFFFF_FFFF if windows else 0x7FFF_FFFF


def _conversion_errors() -> tuple[type[Exception], ...]:
    # ctypes 可选。处理平台调用失败时，避免再次尝试加载它。
    argument_error = getattr(sys.modules.get("ctypes"), "ArgumentError", None)
    return (OverflowError, argument_error) if argument_error else (OverflowError,)


class ProcessOps:
    """启动/探测新版进程（可注入：单测不真的起进程）。

    除了"某个 pid 还在不在"，还必须能回答"**有没有叫这个名字的进程**"：
    macOS 上新版 .app 是经 LaunchServices（``open -n -a``）拉起的，``spawn``
    拿到的 pid 属于 ``open`` 自己、与真正的 app 没有父子关系，只能按名字找回来
    （2026-09-24 实测的"更新后误报失败"根因）。
    """

    def __init__(self) -> None:
        self._procs: dict[int, subprocess.Popen] = {}
        #: 本机 ``ps`` 是否接受 ``state`` 列（只探测一次，失败就退回不带 state 的形式）
        self._ps_with_state: bool | None = None

    def spawn(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        user: int | None = None,
        group: int | None = None,
    ) -> int:
        kwargs: dict = {
            "cwd": cwd,
            "env": env,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        if os.name == "nt":  # pragma: no cover - 平台分支
            kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | getattr(subprocess, "DETACHED_PROCESS", 0)
            )
        else:
            kwargs["start_new_session"] = True
            if user is not None:
                kwargs["user"] = user
            if group is not None:
                kwargs["group"] = group
        proc = subprocess.Popen([str(a) for a in argv], **kwargs)  # noqa: S603
        self._procs[proc.pid] = proc
        return proc.pid

    def alive(self, pid: int) -> bool:
        proc = self._procs.get(pid)
        if proc is not None:
            return proc.poll() is None
        return _probe_pid(pid)

    def terminate(self, pid: int) -> None:
        if pid > max_process_id(windows=os.name == "nt"):
            log.warning("进程号超出平台范围，跳过终止：%s", pid)
            return
        proc = self._procs.get(pid)
        if proc is not None and proc.poll() is None:
            try:
                if os.name != "nt" and proc.pid == os.getpgid(proc.pid):
                    # 我们自己 start_new_session 拉起的进程：连同它的子进程一起结束
                    os.killpg(proc.pid, signal.SIGTERM)
                else:
                    proc.terminate()
            except OSError as exc:
                log.warning("终止进程 %s 失败：%s", pid, exc)
            try:  # 回收，避免留下僵尸进程（否则"进程是否还在"会一直为真）
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                # TimeoutExpired 的文本含完整启动参数（包括更新令牌）。
                log.warning("等待进程 %s 退出超时", pid)
            except OSError as exc:
                log.warning("回收进程 %s 失败：%s", pid, exc)
            return
        if pid <= 0:  # pragma: no cover
            return
        try:
            if os.name == "nt":  # pragma: no cover - 平台分支
                import ctypes

                kernel32 = ctypes.windll.kernel32
                handle = kernel32.OpenProcess(0x0001, False, pid)
                if not handle:
                    log.warning("无法打开待终止的进程 %s", pid)
                    return
                try:
                    if not kernel32.TerminateProcess(handle, 1):
                        log.warning("终止进程 %s 失败", pid)
                finally:
                    _close_win_handle(kernel32, handle)
            else:
                os.kill(pid, 15)
        except (OSError, ImportError, AttributeError, *_conversion_errors()) as exc:
            log.warning("终止进程 %s 失败：%s", pid, exc)

    # -- 按进程名查找（"启动器"型拉起 / pid 复核） ------------------------- #

    def exe_matches(self, pid: int, name: str) -> bool | None:
        """``pid`` 的可执行文件名是否等于 ``name``。

        :returns: ``True``/``False``；``None`` = **查不了**（没有 ps / 调用失败），
            调用方必须把它当成"无法确认"，不能当成"不匹配"。
        """
        if not 0 < pid <= max_process_id(windows=os.name == "nt") or not name:
            return None
        if os.name == "nt":  # pragma: no cover - 平台分支
            rows = _win_process_table()
            if rows is None:
                return None
            for row_pid, exe in rows:
                if row_pid == pid:
                    return exe == name
            return False
        rows = self._ps_table(pid=pid)
        if rows is None:
            return None
        for row_pid, _state, comm in rows:
            if row_pid == pid:
                return _basename(comm) == name
        return False

    def find_running(self, name: str, *, exclude: set[int] | None = None) -> list[int] | None:
        """正在运行的、可执行文件名等于 ``name`` 的 pid 列表（升序）。

        :returns: ``None`` = **查不了**（此时上层必须继续等，绝不能判失败——
            否则"ps 不可用"会变成又一次误报失败）；``[]`` = 确实没有。
        """
        if not name:
            return None
        skip = set(exclude or ())
        if os.name == "nt":  # pragma: no cover - 平台分支
            rows = _win_process_table()
            if rows is None:
                return None
            return sorted(pid for pid, exe in rows if exe == name and pid not in skip)
        table = self._ps_table()
        if table is None:
            return None
        found = [
            pid for pid, state, comm in table
            if pid not in skip and _basename(comm) == name and not _is_zombie(state)
        ]
        return sorted(found)

    def _ps_table(self, pid: int | None = None) -> list[tuple[int, str, str]] | None:
        """跑一次 ``ps`` 取 ``(pid, state, comm)`` 表；查不了返回 ``None``。

        ``comm`` 在 macOS 上是可执行文件全路径、在 Linux 上是进程名（截断到 15
        字符），统一取 basename 比对；带空格路径按"只切前两列"解析。
        ``state`` 用来剔除僵尸进程（僵尸还占着名字，会把等待拖到超时）。
        """
        for with_state in self._ps_forms():
            args = ["ps", "-A", "-o", "pid=,state=,comm="] if with_state else [
                "ps", "-A", "-o", "pid=,comm="
            ]
            if pid is not None:
                args[1] = "-p"
                args.insert(2, str(pid))
            try:
                proc = subprocess.run(  # noqa: S603
                    args, capture_output=True, text=True, timeout=5.0, check=False
                )
            except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
                log.debug("无法读取 ps 进程表：%s", exc)
                continue
            if proc.returncode != 0:
                continue
            if self._ps_with_state is None:
                self._ps_with_state = with_state
            return _parse_ps_table(proc.stdout, with_state=with_state)
        return None

    def _ps_forms(self) -> tuple[bool, ...]:
        if self._ps_with_state is None:
            return (True, False)
        return (self._ps_with_state,)


def _basename(comm: str) -> str:
    """``ps`` 的 comm 列 → 可执行文件名（macOS 是全路径，Linux 是进程名）。"""
    text = (comm or "").strip()
    if not text:
        return ""
    return text.replace("\\", "/").rsplit("/", 1)[-1]


def _is_zombie(state: str) -> bool:
    return (state or "").strip().upper().startswith("Z")


def _parse_ps_table(text: str, *, with_state: bool) -> list[tuple[int, str, str]]:
    """解析 ``ps -o pid=,state=,comm=`` 的输出（comm 可能带空格，只切前两列）。"""
    rows: list[tuple[int, str, str]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if with_state:
            parts = line.split(None, 2)
            if len(parts) < 3:
                continue
            pid_text, state, comm = parts
        else:
            parts = line.split(None, 1)
            if len(parts) < 2:
                continue
            pid_text, comm = parts
            state = ""
        try:
            rows.append((int(pid_text), state, comm))
        except ValueError:      # pragma: no cover - ps 不按格式输出时跳过该行
            continue
    return rows


def _close_win_handle(kernel32, handle) -> None:
    """关闭失败不能覆盖原始的查询结果或进程操作错误。"""
    try:
        if not kernel32.CloseHandle(handle):
            log.warning("关闭 Windows 进程句柄失败")
    except (OSError, AttributeError, *_conversion_errors()) as exc:
        log.warning("关闭 Windows 进程句柄失败：%s", exc)


def _win_process_table() -> list[tuple[int, str]] | None:
    """Windows：Toolhelp32 快照取 ``(pid, exe 文件名)``；失败返回 ``None``。

    与 :func:`_probe_pid` 一样是"尽力而为"：拿不到就返回 ``None``，让上层继续等，
    绝不因为查不到而误判失败。
    """
    try:  # pragma: no cover - 平台分支（本机与 CI 都不跑 Windows 单测）
        import ctypes
        from ctypes import wintypes

        TH32CS_SNAPPROCESS = 0x00000002
        MAX_PATH = 260
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t),   # ULONG_PTR
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * MAX_PATH),
            ]

        kernel32 = ctypes.windll.kernel32
        snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if snapshot == INVALID_HANDLE_VALUE:
            return None
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            if not kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
                return None
            rows: list[tuple[int, str]] = []
            while True:
                rows.append((int(entry.th32ProcessID), str(entry.szExeFile)))
                if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                    break
            return rows
        finally:
            _close_win_handle(kernel32, snapshot)
    except (OSError, ImportError, AttributeError, UnicodeError, *_conversion_errors()) as exc:
        log.debug("无法读取 Windows 进程表：%s", exc)
        return None


def _probe_pid(pid: int) -> bool:
    """进程是否还在（默认实现：POSIX 用 ``kill(pid, 0)``）。"""
    if pid <= 0:
        return False
    if pid > max_process_id(windows=os.name == "nt"):
        # 嵌入调用可能绕过 CLI 校验。无法查询的 PID 不能当成已退出。
        log.warning("进程号超出平台范围，无法确认是否退出：%s", pid)
        return True
    if os.name == "nt":  # pragma: no cover - 平台分支
        try:
            import ctypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(
                PROCESS_QUERY_LIMITED_INFORMATION, False, pid
            )
            if not handle:
                return False
            try:
                code = ctypes.c_ulong()
                ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
                return bool(ok) and code.value == 259  # STILL_ACTIVE
            finally:
                _close_win_handle(kernel32, handle)
        except _conversion_errors() as exc:
            log.warning("进程 %s 查询参数转换失败，无法确认是否退出：%s", pid, exc)
            return True
        except (OSError, ImportError, AttributeError) as exc:
            log.debug("无法查询进程 %s：%s", pid, exc)
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:  # pragma: no cover
        log.debug("无法查询进程 %s：%s", pid, exc)
        return False
    return True
