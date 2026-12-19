# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""从用户可见的主窗命令检查菜单、快捷键及状态同步。"""

from unittest.mock import patch

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QToolBar

from mangaproof.config.recent import RecentManager
from mangaproof.config.settings import SettingsManager
from mangaproof.psd.layer_model import LayerInfo
from mangaproof.storage import picker
from mangaproof.ui.main_window import MainWindow
from mangaproof.ui.settings_dialog import SettingsDialog
from tests.settings_ui import choose, save_settings, save_shortcuts
from tests.task_ui import StubDocument, open_stub


@pytest.fixture
def window(tmp_path):
    app = QApplication.instance() or QApplication([])
    win = MainWindow(SettingsManager(tmp_path / "settings.json"))
    try:
        win.show()
        win.activateWindow()
        app.processEvents()
        yield win
    finally:
        assert win.close()
        win.deleteLater()
        app.sendPostedEvents(win, QEvent.Type.DeferredDelete)


def test_file_menu_and_toolbar_share_actions_when_rebinding(window):
    toolbar, = window.findChildren(QToolBar)
    assert not toolbar.isMovable()
    menu = window.menuBar().actions()[0].menu()
    shared = [window.action_open_psd, window.action_open_folder, window.action_close,
              window.action_save, window.action_renumber, window.action_report]
    assert [a for a in toolbar.actions() if not a.isSeparator()][:6] == shared
    assert [a for a in menu.actions() if not a.isSeparator()] == [
        *shared[:2], window.recent_menu.menuAction(), *shared[2:], menu.actions()[-1],
    ]
    assert menu.actions()[-1].text() == "退出"
    assert all(a.isEnabled() for a in shared[:2])
    assert not any(a.isEnabled() for a in shared[2:])
    save_shortcuts(window, open_psd="F8", save_task="F9")
    save_shortcuts(window, open_psd="F7", save_task="F10")
    assert menu.actions()[0].text() == "打开 PSD (F7)"
    assert window.action_save.text() == "保存 (F10)"
    assert "F10 保存" in window.hint_label.text()
    window.activateWindow()
    QApplication.processEvents()
    with patch.object(picker, "pick_psd_file", return_value="") as choose_file:
        QTest.keyClick(window, Qt.Key.Key_F8)
        choose_file.assert_not_called()
        QTest.keyClick(window, Qt.Key.Key_F7)
        choose_file.assert_called_once()
        menu.actions()[0].trigger()
        assert choose_file.call_count == 2


def test_settings_menu_skips_first_run_intro_and_preserves_banner_on_cancel(window):
    menu = window.menuBar().actions()[2].menu()
    intros = []

    def cancel(dialog):
        intros.append(dialog.intro_label)
        return SettingsDialog.DialogCode.Rejected

    with patch.object(SettingsDialog, "exec", cancel):
        menu.actions()[0].trigger()
    assert intros == [None]
    assert window.settings_banner.isVisible()
    assert not window.settings_manager.path.exists()


def test_recent_actions_route_files_and_folders_to_their_own_commands(tmp_path):
    app = QApplication.instance() or QApplication([])
    manager = SettingsManager(tmp_path / "settings.json")
    folder = tmp_path / "卷一"
    folder.mkdir()
    file = folder / "1 & 2.psd"
    file.touch()
    recent = RecentManager(manager.recent_path)
    recent.add(folder)
    recent.add(file)
    calls = []

    class Window(MainWindow):
        def open_single(self, path):
            calls.append(("single", path))

        def open_folder(self, path):
            calls.append(("folder", path))

    win = Window(manager)
    try:
        entries = win.recent_menu.actions()
        entries[0].trigger()
        entries[1].trigger()
        assert calls == [("single", file.resolve()), ("folder", folder.resolve())]
        assert win.recent_manager.paths == recent.paths
        entries[-1].trigger()
        assert "已清除最近打开记录" in win.statusBar().currentMessage()
    finally:
        assert win.close()
        win.deleteLater()
        app.sendPostedEvents(win, QEvent.Type.DeferredDelete)


def test_compare_button_recovers_after_unavailable_background(window):
    doc = StubDocument([LayerInfo("1", "标题", (10, 20, 90, 120), True, "pixel")])
    doc.bg_error = "背景图层解码失败"
    open_stub(window, doc)
    action = window.action_compare
    assert "背景图层解码失败" in window.warmup_label.text()
    action.trigger()
    assert "无法对比" in window.statusBar().currentMessage()
    assert not action.isChecked()
    assert action.text() == "自动对比 (Space)"
    with patch.object(doc, "bg_image", return_value=(0, 0, doc.merged_np())):
        action.trigger()
        assert action.isChecked()
        assert action.text() == "停止自动对比 (Space)"
        action.trigger()
        assert not action.isChecked()


def test_compare_action_tracks_rebound_key_and_split_mode(window):
    open_stub(window, StubDocument([LayerInfo("1", "标题", (0, 0, 20, 20), True, "pixel")]))
    save_shortcuts(window, toggle_compare="F7")
    save_settings(window, lambda d: choose(d.pages["compare"].compare_form_combo, "split"))
    action = window.action_compare
    assert not action.isEnabled()
    assert action.text() == "自动对比 (F7)"
    assert "F7 对比" not in window.hint_label.text()
    action.setChecked(True)
    assert not action.isChecked()
    save_settings(window, lambda d: choose(d.pages["compare"].compare_form_combo, "flash"))
    assert action.isEnabled()
    assert "F7 对比" in window.hint_label.text()
