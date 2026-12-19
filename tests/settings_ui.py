# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""从主窗口进入设置，操作实际控件并走正常保存流程。"""

from unittest.mock import patch

from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import QKeySequenceEdit, QMessageBox

from mangaproof.config.settings import CORE_SHORTCUT_LABELS
from mangaproof.ui.settings_dialog import KeybindingsDialog, SettingsDialog


def save_settings(window, edit) -> None:
    """只替代模态等待，保留对话框校验、写盘和主窗口热应用。"""
    def accept(dialog):
        edit(dialog)
        dialog.accept()
        assert dialog.result() == SettingsDialog.DialogCode.Accepted
        return dialog.result()

    with patch.object(SettingsDialog, "exec", accept), patch.object(QMessageBox, "warning") as warning:
        window.open_settings_dialog()
        warning.assert_not_called()


def choose(combo, value) -> None:
    index = combo.findData(value)
    assert index >= 0, value
    combo.setCurrentIndex(index)


def save_shortcuts(window, **bindings: str) -> None:
    def rebind(dialog):
        for action, key in bindings.items():
            binding_editor(dialog, CORE_SHORTCUT_LABELS[action]).setKeySequence(QKeySequence(key))
        dialog.accept()
        return dialog.result()

    with patch.object(KeybindingsDialog, "exec", rebind):
        save_settings(window, lambda dialog: dialog.shortcuts.kb_button.click())
    for action, key in bindings.items():
        assert window.settings.binding(action) == key


def binding_editor(dialog, label: str) -> QKeySequenceEdit:
    table = dialog.core_table
    row, = (i for i in range(table.rowCount()) if table.item(i, 0).text() == label)
    editor = table.cellWidget(row, 1)
    assert isinstance(editor, QKeySequenceEdit)
    return editor
