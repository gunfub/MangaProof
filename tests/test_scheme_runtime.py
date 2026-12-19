# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""主窗口运行期：方案切换/待选类型/取消后刷新/启动回退。"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).parent.parent))

from PySide6.QtGui import QKeySequence
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from mangaproof.config.issue_schemes import OFFICIAL_SCHEMES
from mangaproof.config.settings import SettingsManager
from mangaproof.ui.main_window import MainWindow
from mangaproof.ui.settings_dialog import SettingsDialog

DATA_DIR = Path(__file__).parent / "data" / "chapter01"

app = QApplication.instance() or QApplication([])


def _copy_fixtures(dst: Path) -> Path:
    dst.mkdir(parents=True, exist_ok=True)
    for p in sorted(DATA_DIR.glob("*.psd")):
        shutil.copy2(p, dst / p.name)
    return dst


def _wait_for_task(window: MainWindow, timeout_s: float = 30.0) -> None:
    deadline = time.time() + timeout_s
    while (window.task is None or window.current_doc is None) and time.time() < deadline:
        app.processEvents()
        time.sleep(0.02)
    assert window.task is not None, "任务加载超时"
    assert window.current_doc is not None, "首文件异步打开超时"


def _close_window(window: MainWindow) -> None:
    try:
        window.close_task()
    except Exception:
        pass
    window.close()
    app.processEvents()


def _open_window(root: Path) -> MainWindow:
    folder = _copy_fixtures(root / "chapter01")
    window = MainWindow(SettingsManager(root / "settings.json"))
    window.resize(1200, 800)
    window.show()
    app.processEvents()
    with patch.object(
        QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
    ):
        window.open_folder(folder)
    _wait_for_task(window)
    window.activateWindow()
    app.processEvents()
    return window


def _switch_via_settings(window: MainWindow, target: str, *, accept: bool = True) -> None:
    def fake_exec(dialog):
        dialog.shortcuts.scheme_combo.setCurrentIndex(
            dialog.shortcuts.scheme_combo.findData(target)
        )
        if accept:
            dialog.accept()
        else:
            dialog.reject()
        return dialog.result()

    with patch.object(SettingsDialog, "exec", fake_exec):
        window.open_settings_dialog()


def _press_key(window: MainWindow, seq: str) -> None:
    combo = QKeySequence(seq)[0]
    QTest.keyClick(window, combo.key(), combo.keyboardModifiers())
    app.processEvents()


def test_settings_switch_rebinds_shortcuts_and_handles_pending_type(tmp_path: Path):
    root = tmp_path
    window = _open_window(root)
    try:
        window.scheme_store.create_scheme(
            "保留方案",
            [{"name": "居中", "key": "9"}, {"name": "其它", "key": ""}],
        )
        window.scheme_store.create_scheme(
            "清除方案",
            [{"name": "复核", "key": "9"}, {"name": "其它", "key": ""}],
        )
        # 默认方案：按 1 选中「居中」
        _press_key(window, "1")
        assert window.viewer.pending_type == "居中"

        # 切到「保留方案」：待选类型仍存在 → 保留；快捷键 1~6 解绑，9 绑定「居中」
        _switch_via_settings(window, "保留方案")
        assert window.settings.issue_scheme == "保留方案"
        assert window.viewer.pending_type == "居中"
        assert window.scheme_store.types_for(window.settings.issue_scheme) == [
            {"name": "居中", "key": "9"}, {"name": "其它", "key": ""},
        ]
        assert "9　居中" in window.issue_panel.add_btn.toolTip()
        _press_key(window, "Esc")
        _press_key(window, "1")
        assert window.viewer.pending_type is None
        _press_key(window, "9")
        assert window.viewer.pending_type == "居中"

        # 切到「清除方案」：待选类型不存在 → 清空并退出拖框
        _switch_via_settings(window, "清除方案")
        assert window.settings.issue_scheme == "清除方案"
        assert window.viewer.pending_type is None
        assert window.viewer.redraw_mode is False
        # 新方案的 9 绑定到「复核」
        _press_key(window, "9")
        assert window.viewer.pending_type == "复核"
    finally:
        _close_window(window)


def test_settings_cancel_still_refreshes_scheme_files(tmp_path: Path):
    """Q29：主设置取消不撤销方案文件改动，但运行期按新文件刷新。"""
    root = tmp_path
    window = _open_window(root)
    try:
        window.scheme_store.create_scheme(
            "动态方案",
            [{"name": "居中", "key": "8"}, {"name": "其它", "key": ""}],
        )
        _switch_via_settings(window, "动态方案")
        assert "8　居中" in window.issue_panel.add_btn.toolTip()
        _press_key(window, "8")
        assert window.viewer.pending_type == "居中"

        def fake_exec(dialog):
            # 模拟方案管理弹窗在主设置取消前已改写当前方案文件（立即写盘）
            window.scheme_store.update_scheme(
                "动态方案",
                [{"name": "居中", "key": "9"}, {"name": "其它", "key": ""}],
            )
            dialog.reject()
            return dialog.result()

        with patch.object(SettingsDialog, "exec", fake_exec):
            window.open_settings_dialog()
        assert window.settings.issue_scheme == "动态方案"
        assert "9　居中" in window.issue_panel.add_btn.toolTip()
        assert window.viewer.pending_type == "居中", "仍存在的待选类型应保留"
        _press_key(window, "Esc")
        _press_key(window, "8")
        assert window.viewer.pending_type is None
        _press_key(window, "9")
        assert window.viewer.pending_type == "居中"
    finally:
        _close_window(window)


def test_startup_fallback_against_invalid_active_scheme(tmp_path: Path):
    root = tmp_path
    folder = _copy_fixtures(root / "chapter01")
    # 坏方案：JSON 解析失败；settings 指向它
    (root / "issue_schemes").mkdir(parents=True, exist_ok=True)
    (root / "issue_schemes" / "坏方案.json").write_text("{ broken", encoding="utf-8")
    (root / "settings.json").write_text(
        json.dumps({"issue_scheme": "坏方案"}, ensure_ascii=False), encoding="utf-8"
    )
    window = _open_window(root)
    try:
        assert window.settings.issue_scheme == "常见问题"
        assert window.scheme_store.types_for(window.settings.issue_scheme) == OFFICIAL_SCHEMES["常见问题"]
        _press_key(window, "1")
        assert window.viewer.pending_type == "居中"
        # 无效自建方案仍保留在管理列表（不删除），但不影响当前方案
        assert window.scheme_store.get("坏方案") is not None
        assert window.scheme_store.get("坏方案").usable is False
    finally:
        _close_window(window)


def test_startup_fallback_against_conflicting_active_scheme(tmp_path: Path):
    root = tmp_path
    folder = _copy_fixtures(root / "chapter01")
    store_dir = root / "issue_schemes"
    store_dir.mkdir(parents=True, exist_ok=True)
    (store_dir / "冲突方案.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "types": [
                    {"name": "居中", "key": "R"},
                    {"name": "其它", "key": ""},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (root / "settings.json").write_text(
        json.dumps({"issue_scheme": "冲突方案"}, ensure_ascii=False), encoding="utf-8"
    )
    window = _open_window(root)
    try:
        # 自定义方案与核心红框模式 R 冲突 → 回退默认官方方案（默认方案键位 1~6 可用）
        assert window.settings.issue_scheme == "常见问题"
        window.activateWindow()
        app.processEvents()
        _press_key(window, "1")
        assert window.viewer.pending_type == "居中"
    finally:
        _close_window(window)


def test_startup_restores_corrupt_official_scheme(tmp_path: Path):
    root = tmp_path
    folder = _copy_fixtures(root / "chapter01")
    store_dir = root / "issue_schemes"
    store_dir.mkdir(parents=True, exist_ok=True)
    (store_dir / "问题大类.json").write_text("{ broken", encoding="utf-8")
    window = MainWindow(SettingsManager(root / "settings.json"))
    try:
        assert window.scheme_store.get("问题大类").types == OFFICIAL_SCHEMES["问题大类"]
        assert window.scheme_store.get("常见问题").types == OFFICIAL_SCHEMES["常见问题"]
        assert (store_dir / "问题大类.json").is_file()
    finally:
        _close_window(window)
