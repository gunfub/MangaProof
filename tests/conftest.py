# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""跨测试模块共用、按需启用的夹具。"""

from pathlib import Path

import pytest


@pytest.fixture
def no_keyring(monkeypatch):
    """隔离默认凭据库，允许用例在公开存取入口传入独立的内存后端。"""
    from mangaproof.utils import credential_store

    monkeypatch.setattr(credential_store, "desktop_keyring", lambda: None)


@pytest.fixture
def isolated_update_cache(tmp_path: Path, monkeypatch) -> Path:
    """安装成功和升级缓存清理都可能递归删除目录，先验证各自的实际目标。"""
    from mangaproof_shared import platform_dirs

    root = tmp_path / "cache-root"
    root.mkdir()
    for name in ("TEMP", "TMP", "XDG_CACHE_HOME"):
        monkeypatch.setenv(name, str(root))
    assert platform_dirs.temp_root() == root
    assert platform_dirs.update_package_dir(create=False) == root / "MangaProof-update-package"
    assert platform_dirs.installer_dir(create=False) == root / "MangaProof-update-installer"
    return root


@pytest.fixture
def separate_update_caches(tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    """模拟切换平台时，两个临时根也都必须留在测试目录内。"""
    windows, xdg = tmp_path / "windows-temp", tmp_path / "xdg-cache"
    windows.mkdir()
    xdg.mkdir()
    monkeypatch.setenv("TEMP", str(windows))
    monkeypatch.setenv("TMP", str(windows))
    monkeypatch.setenv("XDG_CACHE_HOME", str(xdg))
    return windows, xdg
