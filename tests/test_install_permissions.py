# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""主程序和独立安装器只能清理本次创建的探针。"""

import os
import stat
import time
from pathlib import Path

import pytest

from mangaproof.update import platform
from mangaproof.update.install_permissions import probe_name
from updater import privilege


@pytest.fixture(params=["main", "installer", "directory"])
def write_probe(request, tmp_path, monkeypatch):
    return probe_for(request.param, tmp_path, monkeypatch)


@pytest.fixture(params=["installer", "directory"])
def installer_probe(request, tmp_path, monkeypatch):
    return probe_for(request.param, tmp_path, monkeypatch)


def probe_for(kind, tmp_path, monkeypatch):
    if kind == "main":
        assert probe_name() == "MangaProof-upgrade-test"
        return tmp_path / probe_name(), lambda: platform.probe_writable(
            tmp_path, probe_name=probe_name()
        )
    if kind == "installer":
        install = tmp_path / "custom"
        return tmp_path / "custom-upgrade-test", lambda: privilege.can_write_install_probe(install)

    # 固定时间，才能在真实文件系统上构造通用探针重名。
    def check_directory():
        with monkeypatch.context() as clock:
            clock.setattr(time, "time", lambda: 123.0)
            return privilege.can_write_directory(tmp_path)

    return tmp_path / f".mangaproof-write-probe-{os.getpid()}-23000", check_directory


def test_writable_probe_leaves_nothing_and_can_be_repeated(write_probe):
    probe, check = write_probe
    assert check() is True
    assert check() is True
    assert list(probe.parent.iterdir()) == []


@pytest.mark.parametrize("kind", ["file", "empty", "populated", "file-link", "dir-link", "dangling"])
def test_existing_entry_survives_write_probe(write_probe, kind):
    probe, check = write_probe
    target = probe.parent / "target"
    if kind == "file":
        probe.write_bytes(b"original")
    elif kind in ("empty", "populated"):
        probe.mkdir()
        if kind == "populated":
            (probe / "probe").write_bytes(b"original")
    else:
        if kind == "file-link":
            target.write_bytes(b"original")
        elif kind == "dir-link":
            target.mkdir()
            (target / "probe").write_bytes(b"original")
        try:
            probe.symlink_to(target, target_is_directory=kind == "dir-link")
        except (NotImplementedError, OSError) as exc:
            pytest.skip(f"当前环境无法创建符号链接，{exc}")

    before = probe.lstat()
    link = probe.readlink() if kind == "dangling" else None
    result = check()
    assert os.path.samestat(before, probe.lstat())
    if kind == "empty":
        assert list(probe.iterdir()) == []
    elif kind in ("file", "file-link"):
        assert probe.read_bytes() == b"original"
    elif kind in ("populated", "dir-link"):
        assert (probe / "probe").read_bytes() == b"original"
    else:
        assert probe.readlink() == link and not target.exists()
    assert result is False


def test_cleanup_denied_is_an_unsuccessful_probe(write_probe, monkeypatch):
    probe, check = write_probe
    rmdir = os.rmdir

    def deny_probe(path, *args, **kwargs):
        if Path(path) == probe:
            raise PermissionError("cannot remove probe")
        return rmdir(path, *args, **kwargs)

    monkeypatch.setattr(os, "rmdir", deny_probe)
    assert check() is False
    assert probe.is_dir() and not list(probe.iterdir())
    assert check() is False
    assert probe.is_dir()


def test_foreign_contents_added_during_probe_are_preserved(write_probe, monkeypatch):
    probe, check = write_probe
    mkdir = os.mkdir

    def add_file(path, *args, **kwargs):
        mkdir(path, *args, **kwargs)
        if Path(path) == probe:
            (probe / "probe").write_bytes(b"someone else's file")

    monkeypatch.setattr(os, "mkdir", add_file)
    result = check()
    assert (probe / "probe").read_bytes() == b"someone else's file"
    assert result is False


def test_replaced_empty_directory_is_preserved(write_probe, monkeypatch):
    probe, check = write_probe
    moved = probe.with_name("moved")
    stat = os.stat

    def swap_after_inspection(path, *args, **kwargs):
        info = stat(path, *args, **kwargs)
        if path == probe and not moved.exists():
            probe.rename(moved)
            probe.mkdir()
        return info

    monkeypatch.setattr(os, "stat", swap_after_inspection)
    result = check()
    assert moved.is_dir() and probe.is_dir()
    assert result is False


def test_unverifiable_probe_is_preserved(write_probe, monkeypatch):
    probe, check = write_probe
    stat = os.stat

    def deny_probe(path, *args, **kwargs):
        if path == probe:
            raise PermissionError("cannot inspect probe")
        return stat(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", deny_probe)
        assert check() is False
    assert probe.is_dir() and not list(probe.iterdir())


def test_zero_directory_identity_is_reported_and_preserved(write_probe, monkeypatch, caplog):
    probe, check = write_probe
    real_stat = os.stat

    def missing_inode(path, *args, **kwargs):
        info = real_stat(path, *args, **kwargs)
        if path == probe:
            return os.stat_result((info.st_mode, 0, *info[2:]))
        return info

    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", missing_inode)
        assert check() is False
    assert probe.is_dir() and not list(probe.iterdir())
    assert str(probe) in caplog.text and "身份" in caplog.text


@pytest.mark.parametrize("operation", ["create", "write"])
def test_file_permission_required_only_by_installer(installer_probe, operation, monkeypatch):
    probe, check = installer_probe
    real_open = os.open

    def deny_creation(path, flags, *args, **kwargs):
        if flags & os.O_CREAT:
            raise PermissionError("file creation denied")
        return real_open(path, flags, *args, **kwargs)

    def deny_write(fd, data):
        assert data
        raise PermissionError("file writing denied")

    with monkeypatch.context() as patch:
        if operation == "create":
            patch.setattr(os, "open", deny_creation)
        else:
            patch.setattr(os, "write", deny_write)
        assert platform.probe_writable(probe.parent, probe_name=probe_name()) is True
        assert check() is False
        patch.setattr(privilege, "is_admin", lambda: False)
        assert privilege.needs_elevation(probe.parent / "MangaProof") is True
    assert list(probe.parent.iterdir()) == []


def test_existing_link_inside_new_directory_survives(installer_probe, monkeypatch):
    probe, check = installer_probe
    target = probe.parent / "target"
    target.write_bytes(b"original")
    child = probe / "probe"
    mkdir = os.mkdir

    def add_link(path, *args, **kwargs):
        mkdir(path, *args, **kwargs)
        if Path(path) == probe:
            try:
                child.symlink_to(target)
            except (NotImplementedError, OSError) as exc:
                pytest.skip(f"当前环境无法创建符号链接，{exc}")

    monkeypatch.setattr(os, "mkdir", add_link)
    assert check() is False
    assert child.is_symlink() and target.read_bytes() == b"original"


def test_replaced_file_is_preserved(installer_probe, monkeypatch):
    probe, check = installer_probe
    child = probe / "probe"
    original = probe.parent / "original"
    close = os.close

    def swap_after_write(fd):
        is_file = stat.S_ISREG(os.fstat(fd).st_mode)
        close(fd)
        if is_file and child.exists():
            child.rename(original)
            child.write_bytes(b"replacement")

    with monkeypatch.context() as patch:
        patch.setattr(os, "close", swap_after_write)
        assert check() is False
    assert original.read_bytes()
    assert child.read_bytes() == b"replacement"


@pytest.mark.parametrize("replacement", [b"y", b"x plus user data", b""])
def test_rewritten_file_with_unchanged_identity_and_times_survives(
    installer_probe, monkeypatch, replacement,
):
    probe, check = installer_probe
    child = probe / "probe"
    real_stat, fstat, close = os.stat, os.fstat, os.close

    def fixed_times(info):
        if not stat.S_ISREG(info.st_mode):
            return info
        # 模拟 Windows 创建时间不随内容变化，以及时间戳精度不足的文件系统。
        return os.stat_result(info, {"st_ctime_ns": 1, "st_mtime_ns": 1, "st_file_attributes": 0})

    def overwrite_after_close(fd):
        info = fstat(fd)
        close(fd)
        if stat.S_ISREG(info.st_mode):
            child.write_bytes(replacement)
            assert os.path.samestat(info, real_stat(child))

    with monkeypatch.context() as patch:
        patch.setattr(os, "close", overwrite_after_close)
        patch.setattr(os, "stat", lambda *a, **kw: fixed_times(real_stat(*a, **kw)))
        patch.setattr(os, "fstat", lambda fd: fixed_times(fstat(fd)))
        assert check() is False
    assert child.read_bytes() == replacement


def test_file_cleanup_denied_is_an_unsuccessful_probe(installer_probe, monkeypatch):
    probe, check = installer_probe

    def deny_unlink(*args, **kwargs):
        raise PermissionError("cannot remove file")

    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", deny_unlink)
        assert check() is False
    assert (probe / "probe").read_bytes()
    assert check() is False
    assert (probe / "probe").read_bytes()


def test_parent_link_swap_never_cleans_the_target(installer_probe, monkeypatch):
    probe, check = installer_probe
    target = probe.parent / "target"
    target.mkdir()
    (target / "probe").write_bytes(b"original")
    moved = probe.parent / "moved"
    close = os.close

    def swap_after_write(fd):
        is_file = stat.S_ISREG(os.fstat(fd).st_mode)
        close(fd)
        if is_file and not moved.exists():
            probe.rename(moved)
            try:
                probe.symlink_to(target, target_is_directory=True)
            except (NotImplementedError, OSError) as exc:
                pytest.skip(f"当前环境无法创建符号链接，{exc}")

    with monkeypatch.context() as patch:
        patch.setattr(os, "close", swap_after_write)
        assert check() is False
    assert probe.is_symlink()
    assert (target / "probe").read_bytes() == b"original"


def test_zero_file_identity_is_reported_and_preserved(installer_probe, monkeypatch, caplog):
    probe, check = installer_probe
    fstat = os.fstat

    def missing_inode(fd):
        info = fstat(fd)
        if stat.S_ISREG(info.st_mode):
            return os.stat_result((info.st_mode, 0, *info[2:]))
        return info

    with monkeypatch.context() as patch:
        patch.setattr(os, "fstat", missing_inode)
        assert check() is False
    assert (probe / "probe").is_file()
    assert str(probe) in caplog.text and "身份" in caplog.text


@pytest.mark.parametrize("system", ["linux", "win32", "darwin"])
def test_desktop_elevation_preserves_a_conflict_in_the_install_parent(tmp_path, system):
    from mangaproof.config.paths import PathContext, use_paths
    from mangaproof.utils.platform import PlatformFacts, use_platform

    app = tmp_path / "MangaProof"
    if system == "darwin":
        app = tmp_path / "MangaProof.app" / "Contents" / "MacOS"
    app.mkdir(parents=True)
    probe = tmp_path / "MangaProof-upgrade-test"
    with use_platform(PlatformFacts(system, "amd64", frozen=True)), use_paths(
        PathContext(app, app / "MangaProof")
    ):
        implementation = platform.current()
        assert implementation.parent_dir() == tmp_path
        assert implementation.needs_elevation() is False
        assert not probe.exists()
        probe.write_bytes(b"original")
        assert implementation.needs_elevation() is True
        assert probe.read_bytes() == b"original"


def test_probe_does_not_create_missing_parents_or_accept_paths(tmp_path):
    missing = tmp_path / "missing"
    assert not platform.probe_writable(missing, probe_name=probe_name())
    assert not privilege.can_write_install_probe(missing / "MangaProof")
    assert not privilege.can_write_directory(missing)
    assert not platform.probe_writable(tmp_path, probe_name="missing/probe")
    assert not platform.probe_writable(tmp_path, probe_name=str(missing))
    assert not missing.exists()
