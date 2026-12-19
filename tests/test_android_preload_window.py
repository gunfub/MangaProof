# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""桌面和 Android 预加载窗口。离屏验证实际解码范围与已保存的位置。

运行：QT_QPA_PLATFORM=offscreen uv run python -m pytest tests/test_android_preload_window.py -v
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(0, str(Path(__file__).parent.parent))

import mangaproof.config.settings as settings_mod
import mangaproof.utils.platform as platform_mod
from mangaproof.config.settings import (
    PRELOAD_WINDOW_OFFSETS_ANDROID,
    PRELOAD_WINDOW_OFFSETS_DESKTOP,
    SettingsManager,
)
from mangaproof.review import persistence
from mangaproof.utils.platform import is_android_strict

_ON_ANDROID = is_android_strict()


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication

    yield QApplication.instance() or QApplication([])


def _as_android(monkeypatch):
    monkeypatch.setattr(settings_mod, "is_android_strict", lambda: True)
    monkeypatch.setattr(platform_mod, "is_android_strict", lambda: True)


def _as_desktop(monkeypatch):
    monkeypatch.setattr(settings_mod, "is_android_strict", lambda: False)
    monkeypatch.setattr(platform_mod, "is_android_strict", lambda: False)


def _open_book(window, folder):
    from PIL import Image
    from psd_tools import PSDImage
    from tests.task_ui import wait_for_document

    files = [folder / f"p{i:02d}.psd" for i in range(10)]
    for path in files:
        PSDImage.frompil(Image.new("RGB", (32, 32), "white")).save(path)
    task, _ = persistence.create_task_folder(folder, files)
    task.current_file = "p04.psd"
    persistence.save_task(task, persistence.progress_path_for_folder(folder))
    window.open_folder(folder)
    wait_for_document(window, task.current_file)


@pytest.mark.skipif(_ON_ANDROID, reason="本机就是 Android，无法模拟桌面端")
@pytest.mark.parametrize(("platform", "expected"), [
    (_as_android, {"p03.psd", "p04.psd", "p05.psd"}),
    (_as_desktop, {"p02.psd", "p03.psd", "p04.psd", "p05.psd", "p06.psd", "p07.psd"}),
])
def test_prepares_only_pages_in_platform_window(qapp, monkeypatch, tmp_path, platform, expected):
    """从中间页恢复后，核对后台实际预热过的文件。"""
    import time

    from PySide6.QtTest import QTest
    from mangaproof.psd.document import PSDDocument
    from mangaproof.ui.main_window import MainWindow

    prepared = set()
    prepare = PSDDocument.prepare_bg

    def record(doc):
        prepare(doc)
        prepared.add(doc.path.name)

    window = MainWindow(SettingsManager(tmp_path / "settings.json"))
    try:
        platform(monkeypatch)
        monkeypatch.setattr(PSDDocument, "prepare_bg", record)
        _open_book(window, tmp_path)
        deadline = time.monotonic() + 10
        while window.warmup_label.text() != "图层预热完成" and time.monotonic() < deadline:
            QTest.qWait(10)
        assert window.warmup_label.text() == "图层预热完成"
        assert prepared == expected
    finally:
        monkeypatch.undo()
        assert window.close()
        window.deleteLater()
        qapp.processEvents()


def test_offset_tables_match_documented_ranges():
    """偏移表本身的形状：桌面 6 项含前 2 松弛；Android 严格 3 项。"""
    assert PRELOAD_WINDOW_OFFSETS_ANDROID == (-1, 0, 1)
    assert sorted(PRELOAD_WINDOW_OFFSETS_DESKTOP) == [-2, -1, 0, 1, 2, 3]
    assert 0 in PRELOAD_WINDOW_OFFSETS_ANDROID
    assert 0 in PRELOAD_WINDOW_OFFSETS_DESKTOP
