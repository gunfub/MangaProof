# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""主程序和独立安装器共用的安装目录写权限探测（需求 §39）。"""

import logging
import os
import stat
from contextlib import ExitStack
from pathlib import Path

log = logging.getLogger("mangaproof.install_permissions")


def _require_same(created: os.stat_result, current: os.stat_result) -> None:
    """拒绝不可识别、已替换或变为 Windows 重解析点的探针。"""
    if not created.st_ino or not current.st_ino:
        raise OSError("文件系统未提供探针身份（st_ino=0）")
    if (
        not os.path.samestat(created, current)
        or created.st_mode != current.st_mode
        or getattr(current, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or getattr(created, "st_birthtime_ns", None) != getattr(current, "st_birthtime_ns", None)
    ):
        raise OSError("探针身份不明或已改变")


def _remove_file(
    directory: Path, created: os.stat_result, parent_fd: int | None,
    name: str | Path, written: os.stat_result, expected: bytes,
) -> None:
    if parent_fd is None:
        _require_same(created, directory.lstat())
    current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    _require_same(written, current)
    if (
        not stat.S_ISREG(current.st_mode)
        or current.st_ctime_ns != written.st_ctime_ns
        or current.st_size != len(expected)
    ):
        raise OSError("探针文件已改变")
    # Windows 的 ctime 可能只是创建时间。同一文件被原地改写后也要保留。
    if expected:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(name, flags, dir_fd=parent_fd), "rb", buffering=0) as stream:
            _require_same(written, os.fstat(stream.fileno()))
            if stream.read(len(expected) + 1) != expected:
                raise OSError("探针文件内容已改变")
        _require_same(written, os.stat(name, dir_fd=parent_fd, follow_symlinks=False))
    os.unlink(name, dir_fd=parent_fd)


def _write_file(directory: Path, created: os.stat_result) -> None:
    """独占创建并写入一个字节。即使写入失败也只清理经句柄确认的文件。"""
    with ExitStack() as cleanup:
        parent_fd = None
        name: str | Path = directory / "probe"
        if os.name == "posix":
            # 固定目录句柄，避免后续写入和清理跟随被调换的目录链接。
            parent_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            cleanup.callback(os.close, parent_fd)
            _require_same(created, os.fstat(parent_fd))
            name = "probe"
        else:
            _require_same(created, directory.lstat())

        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(name, flags, 0o600, dir_fd=parent_fd)
        data = b"x"
        expected = b""
        try:
            if os.write(fd, data) != len(data):
                raise OSError("写入探针文件失败")
            expected = data
        finally:
            try:
                written = os.fstat(fd)
                cleanup.callback(_remove_file, directory, created, parent_fd, name, written, expected)
            finally:
                os.close(fd)


def probe_writable(directory: Path, *, probe_name: str, write_file: bool = False) -> bool:
    """实测能否在指定父目录创建并移除目录。安装器还需验证文件写入。

    同名条目可能属于用户或另一个进程。独占创建失败时绝不清理，
    成功后仅清理本次创建的文件及空目录，无法确认身份时保留现场。
    """
    if not probe_name or probe_name == ".." or Path(probe_name).name != probe_name:
        return False
    probe = Path(directory) / probe_name
    try:
        probe.mkdir(mode=0o700)
    except OSError as exc:
        log.debug("无法创建权限探针 %s，%s", probe, exc)
        return False

    try:
        created = probe.lstat()
        if not created.st_ino:
            raise OSError("文件系统未提供目录编号（st_ino=0）")
        if (
            not stat.S_ISDIR(created.st_mode)
            or getattr(created, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise OSError("探针路径不再是普通目录")
    except OSError as exc:
        log.warning("无法确认权限探针身份，保留 %s，%s", probe, exc)
        return False

    writable = True
    if write_file:
        try:
            _write_file(probe, created)
        except OSError as exc:
            log.warning("文件写入或清理探测失败 %s，%s", probe, exc)
            writable = False

    try:
        current = probe.lstat()
        _require_same(created, current)
        # 创建或删除子文件会合法地改变目录的 ctime。
        if not write_file and current.st_ctime_ns != created.st_ctime_ns:
            raise OSError("探针目录已改变")
        probe.rmdir()
    except OSError as exc:
        log.warning("无法安全移除权限探针 %s，%s", probe, exc)
        return False
    return writable
