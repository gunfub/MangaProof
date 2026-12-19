# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""通过公共进程查询接口验证不同系统的进程表。"""

import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from updater import processes
from updater.installer import ProcessOps

posix = pytest.mark.skipif(os.name == "nt", reason="POSIX 进程接口")


@posix
def test_process_ops_finds_running_process_by_name(tmp_path: Path):
    """真的跑一次 ``ps``：复制一份可执行文件、改成独特名字再拉起来，必须找得到。

    这条覆盖的是替身绕开的真实实现（``ps -A -o pid=,state=,comm=`` 的解析、
    macOS 的"全路径 comm"与 Linux 的"进程名 comm"差异、僵尸过滤）。
    """
    import shutil

    name = "mpprobe9"                       # Linux 的 comm 截断到 15 字符，别超
    exe = tmp_path / name
    shutil.copy2("/bin/sleep", exe)
    proc = subprocess.Popen([str(exe), "30"])
    ops = ProcessOps()
    try:
        found: list[int] = []
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            found = ops.find_running(name) or []
            if proc.pid in found:
                break
            time.sleep(0.05)
        assert proc.pid in found, f"没找到 {exe}：find_running={found}"
        assert ops.exe_matches(proc.pid, name) is True
        assert ops.exe_matches(proc.pid, "MangaProof") is False
        assert ops.find_running("mangaproof-no-such-process") == []
    finally:
        proc.terminate()
        proc.wait()
    # 已退出的进程（且已被回收）不能再被认成"还在运行"
    assert proc.pid not in (ops.find_running(name) or [])


@posix
def test_process_names_match_macos_and_linux_shapes(monkeypatch):
    text = (
        "    1 S /Applications/My App.app/Contents/MacOS/MangaProof\n"
        "   42 Z MangaProof\n"
        "   43 S MangaProof\n"
        "   44 S /usr/bin/open\n"
        "     \n"
    )

    def ps(args, **kwargs):
        return subprocess.CompletedProcess(args, 0, stdout=text)

    monkeypatch.setattr(subprocess, "run", ps)
    ops = ProcessOps()
    assert ops.find_running("MangaProof") == [1, 43]
    assert ops.find_running("MangaProof", exclude={1}) == [43]
    assert ops.exe_matches(1, "MangaProof") is True
    assert ops.exe_matches(44, "MangaProof") is False


@posix
def test_process_names_fall_back_when_ps_has_no_state_column(monkeypatch):
    def ps(args, **kwargs):
        if "state=" in args[-1]:
            return subprocess.CompletedProcess(args, 1)
        text = "7 /Applications/My App.app/Contents/MacOS/MangaProof\n"
        return subprocess.CompletedProcess(args, 0, stdout=text)

    monkeypatch.setattr(subprocess, "run", ps)
    assert ProcessOps().find_running("MangaProof") == [7]


@posix
def test_unreadable_process_table_is_inconclusive(monkeypatch):
    def unreadable(*args, **kwargs):
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    monkeypatch.setattr(subprocess, "run", unreadable)
    ops = ProcessOps()
    assert ops.find_running("MangaProof") is None
    assert ops.exe_matches(42, "MangaProof") is None


@posix
def test_termination_failure_identifies_process(monkeypatch, caplog):
    def denied(pid, sig):
        raise PermissionError("进程拒绝终止")

    monkeypatch.setattr(os, "kill", denied)
    ProcessOps().terminate(12345)
    assert "12345" in caplog.text and "进程拒绝终止" in caplog.text


def test_windows_handle_cleanup_preserves_process_results(monkeypatch, caplog):
    import ctypes

    closed = []

    def running(handle, code):
        ctypes.cast(code, ctypes.POINTER(ctypes.c_ulong)).contents.value = 259
        return True

    def denied(handle, code):
        raise PermissionError("进程拒绝终止")

    def close(handle):
        closed.append(handle)
        raise OSError("句柄关闭失败")

    kernel = SimpleNamespace(
        OpenProcess=lambda access, inherit, pid: pid + 1,
        GetExitCodeProcess=running, TerminateProcess=denied, CloseHandle=close,
    )
    monkeypatch.setattr(processes, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=kernel), raising=False)
    ops = ProcessOps()
    assert ops.alive(41)
    ops.terminate(42)
    assert closed == [42, 43]
    assert "进程拒绝终止" in caplog.text and "句柄关闭失败" in caplog.text


def test_windows_pid_conversion_failure_cannot_confirm_exit(monkeypatch, caplog):
    import ctypes

    queried = []

    def conversion_failed(access, inherit, pid):
        queried.append(pid)
        raise ctypes.ArgumentError("argument 3: int too long to convert")

    kernel = SimpleNamespace(OpenProcess=conversion_failed)
    monkeypatch.setattr(processes, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=kernel), raising=False)
    ops = ProcessOps()
    # 转换失败不能当作已退出；超出 DWORD 的 PID 不能截断后误操作其他进程。
    for pid in (2**32 - 1, 2**32 + 41, 2**100):
        assert ops.alive(pid)
        ops.terminate(pid)
    assert queried == [2**32 - 1, 2**32 - 1]
    assert "4294967295" in caplog.text
