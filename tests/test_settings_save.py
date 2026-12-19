# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""从主窗口操作设置，验证写入失败、重试及退出的可见结果。"""

from pathlib import Path
from unittest.mock import patch

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QMessageBox

from mangaproof.config.settings import SettingsManager
from mangaproof.ui.main_window import MainWindow
from mangaproof.ui.scheme_dialog import SchemeManagerDialog, SchemeNameDialog
from mangaproof.ui.settings_dialog import KeybindingsDialog, SettingsDialog
from mangaproof.utils.platform import PlatformFacts, use_platform
from tests.settings_ui import binding_editor


@pytest.fixture
def warnings(monkeypatch):
    messages = []
    monkeypatch.setattr(QMessageBox, "warning", lambda _, title, text: messages.append((title, text)))
    return messages


@pytest.fixture
def window(tmp_path, warnings, monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr("mangaproof.console.apply_console_visibility", lambda settings: None)
    win = MainWindow(SettingsManager(tmp_path / "settings.json"))
    try:
        win.show()
        app.processEvents()
        yield win
    finally:
        assert win.close()
        win.deleteLater()
        app.processEvents()


@pytest.mark.parametrize("retry", [False, True])
def test_first_run_failed_ok_keeps_edits_until_retry_or_cancel(window, warnings, retry):
    manager = window.settings_manager
    original = manager.settings

    def rebind(dialog):
        binding_editor(dialog, "上一个 PSD").setKeySequence(QKeySequence("F8"))
        dialog.accept()
        return dialog.result()

    def edit(dialog):
        dialog.show()
        dialog.pages["report"].report_name_edit.setText("卷一")
        ratio = dialog.pages["display"].ratio_combo
        ratio.setCurrentIndex(ratio.findData(0.4))
        form = dialog.pages["compare"].compare_form_combo
        form.setCurrentIndex(form.findData("split"))
        with patch.object(KeybindingsDialog, "exec", rebind):
            dialog.shortcuts.kb_button.click()
        ok = dialog.button_box.button(QDialogButtonBox.StandardButton.Ok)
        with patch.object(Path, "replace", side_effect=PermissionError("read only")):
            ok.click()
        assert dialog.isVisible() and dialog.pages["report"].report_name_edit.text() == "卷一"
        assert len(warnings) == 1 and "设置" in warnings[0][0]
        assert not manager.path.exists() and window.settings_banner.isVisible()
        assert original.report_name == "" and original.compare_form == "flash"
        assert original.binding("prev_psd") == "Up"
        assert window.ratio_combo.currentData() == 0.6 and not window.viewer.split_mode
        if retry:
            ok.click()
        else:
            dialog.reject()
        return dialog.result()

    with patch.object(SettingsDialog, "exec", edit):
        window.maybe_prompt_first_run_settings()
    assert window.settings is manager.settings is original
    assert window.viewer.split_mode == retry
    assert window.ratio_combo.currentData() == (0.4 if retry else 0.6)
    assert window.settings_banner.isVisible() != retry
    assert manager.path.exists() == retry
    saved = SettingsManager(manager.path).settings
    assert saved.report_name == ("卷一" if retry else "")
    assert saved.binding("prev_psd") == original.binding("prev_psd") == ("F8" if retry else "Up")


def test_quick_changes_restore_controls_on_write_failure(window):
    with patch.object(Path, "replace", side_effect=PermissionError("read only")):
        window.ratio_combo.setCurrentIndex(window.ratio_combo.findData(0.4))
        assert window.ratio_combo.currentData() == window.settings.layer_display_ratio == 0.6
        assert "设置" in window.statusBar().currentMessage()
        window.issue_panel.continuous_btn.setChecked(True)
        assert not window.issue_panel.continuous() and not window.settings.continuous_annotation
        assert "失败" in window.statusBar().currentMessage()
        assert window.settings_banner.isVisible() and not window.settings_manager.path.exists()
    window.issue_panel.continuous_btn.setChecked(True)
    assert window.issue_panel.continuous() and window.settings.continuous_annotation
    assert SettingsManager(window.settings_manager.path).settings.continuous_annotation


def _name_scheme(button, name):
    def enter_name(dialog):
        dialog.name_edit.setText(name)
        dialog.accept()
        return dialog.result()

    with patch.object(SchemeNameDialog, "exec", enter_name):
        button.click()


@pytest.mark.parametrize("new_name", ["复核", "draft"])
def test_cancel_failed_active_rename_keeps_delete_protection_and_survives_restart(
    window, warnings, new_name,
):
    store = window.scheme_store
    store.create_scheme("Draft", [{"name": "校对", "key": "9"}])
    window.settings.issue_scheme = "Draft"
    assert window.settings_manager.save()
    original = store.path_for("Draft").read_bytes()
    reopened = []

    def rename(manager):
        _name_scheme(manager.btn_rename, new_name)
        _name_scheme(manager.btn_copy, "副本")
        manager.accept()
        if manager.result() != manager.DialogCode.Accepted:
            manager.reject()
        return manager.result()

    def inspect(manager):
        reopened.append((manager.scheme_list.currentItem().text(), manager.btn_delete.isEnabled()))
        manager.reject()
        return manager.result()

    def edit(dialog):
        with (
            patch.object(SchemeManagerDialog, "exec", rename),
            patch.object(Path, "replace", side_effect=PermissionError("read only")),
        ):
            dialog.shortcuts.scheme_manage_btn.click()
        with patch.object(SchemeManagerDialog, "exec", inspect):
            dialog.shortcuts.scheme_manage_btn.click()
        dialog.reject()
        return dialog.result()

    with patch.object(SettingsDialog, "exec", edit):
        window.open_settings_dialog()
    assert len(warnings) == 1 and "设置" in warnings[0][0]
    assert reopened == [("Draft", False)]
    assert window.settings.issue_scheme == "Draft"
    assert store.path_for("Draft").read_bytes() == original
    assert not store.exists(new_name)
    assert store.path_for("副本").is_file()
    assert window.close()
    restarted = MainWindow(SettingsManager(window.settings_manager.path))
    try:
        assert restarted.settings.issue_scheme == "Draft"
        assert restarted.scheme_store.types_for("Draft")[0] == {"name": "校对", "key": "9"}
    finally:
        assert restarted.close()
        restarted.deleteLater()
        QApplication.processEvents()


def test_retry_active_rename_keeps_scheme_edits_separate_from_settings(window, warnings):
    store = window.scheme_store
    store.create_scheme("原方案", [{"name": "校对", "key": "9"}])
    window.settings.issue_scheme = "原方案"
    assert window.settings_manager.save()
    attempts = []

    def rename(manager):
        manager.show()
        manager.type_table.item(0, 0).setText("复查")
        _name_scheme(manager.btn_rename, "新方案")
        _name_scheme(manager.btn_copy, "副本")
        item, = manager.scheme_list.findItems("新方案", Qt.MatchFlag.MatchExactly)
        manager.scheme_list.setCurrentItem(item)
        with patch.object(Path, "replace", side_effect=PermissionError("read only")):
            manager.accept()
        attempts.append((
            manager.isVisible(), manager.btn_delete.isEnabled(), store.path_for("副本").is_file(),
        ))
        if manager.isVisible():
            manager.accept()
        return manager.result()

    def edit(dialog):
        dialog.pages["report"].report_name_edit.setText("未提交")
        with patch.object(SchemeManagerDialog, "exec", rename):
            dialog.shortcuts.scheme_manage_btn.click()
        assert attempts == [(True, False, True)]
        assert dialog.shortcuts.scheme_combo.currentData() == "新方案"
        assert SettingsManager(window.settings_manager.path).settings.issue_scheme == "新方案"
        dialog.reject()
        return dialog.result()

    with patch.object(SettingsDialog, "exec", edit):
        window.open_settings_dialog()
    assert len(warnings) == 1 and "设置" in warnings[0][0]
    assert window.settings.issue_scheme == "新方案"
    assert not store.path_for("原方案").exists()
    assert store.types_for("新方案")[0] == {"name": "复查", "key": "9"}
    saved = SettingsManager(window.settings_manager.path).settings
    assert window.settings.report_name == saved.report_name == ""


def test_active_rename_cleanup_failure_does_not_repeat_commit(window, warnings, monkeypatch):
    store = window.scheme_store
    store.create_scheme("原方案", [{"name": "校对", "key": "9"}])
    window.settings.issue_scheme = "原方案"
    assert window.settings_manager.save()
    old = store.path_for("原方案")
    unlink = Path.unlink

    def refuse_old(path, *args, **kwargs):
        if path == old:
            raise PermissionError("locked")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", refuse_old)
    results = []

    def rename(manager):
        _name_scheme(manager.btn_rename, "新方案")
        manager.accept()
        results.append(manager.result())
        return manager.result()

    def edit(dialog):
        with patch.object(SchemeManagerDialog, "exec", rename):
            dialog.shortcuts.scheme_manage_btn.click()
        assert dialog.shortcuts.scheme_combo.currentData() == "新方案"
        dialog.reject()
        return dialog.result()

    with patch.object(SettingsDialog, "exec", edit):
        window.open_settings_dialog()
    assert results == [SchemeManagerDialog.DialogCode.Accepted]
    assert len(warnings) == 1 and "原方案" in warnings[0][1]
    assert old.is_file() and store.path_for("新方案").is_file()
    saved = SettingsManager(window.settings_manager.path).settings
    assert window.settings.issue_scheme == saved.issue_scheme == "新方案"


@pytest.mark.parametrize("original", [
    b'{"settings_version":3, "extra": 42}',
    '{"settings_version":3, "extra": 42}'.encode("utf-8-sig"),
    b'{"settings_version":3, "extra":',
])
def test_close_protects_future_file_and_still_exits(window, warnings, original):
    path = window.settings_manager.path
    path.write_bytes(original)
    assert window.close()
    assert not window.isVisible() and path.read_bytes() == original
    assert len(warnings) == 1 and "版本" in warnings[0][1]


def test_android_failed_scale_does_not_prompt_restart(tmp_path, warnings):
    app = QApplication.instance() or QApplication([])
    path = tmp_path / "settings.json"
    original = b'{"ui_scale":0.75}'
    path.write_bytes(original)

    def edit(dialog):
        scale = dialog.pages["display"].ui_scale_combo
        scale.setCurrentIndex(scale.findData(0.9))
        dialog.accept()
        return dialog.result()

    with use_platform(PlatformFacts("android", "arm64")):
        win = MainWindow(SettingsManager(path))
        try:
            with (
                patch.object(SettingsDialog, "exec", edit),
                patch.object(Path, "replace", side_effect=PermissionError("read only")),
                patch.object(QMessageBox, "information") as info,
            ):
                win.open_settings_dialog()
            assert len(warnings) == 1
            info.assert_not_called()
            assert win.settings.ui_scale == 0.75 and path.read_bytes() == original
        finally:
            assert win.close()
            app.processEvents()
