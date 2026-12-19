# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""标注期间，嵌套事件循环可以提交别的图层或切换任务。"""

from unittest.mock import patch

import pytest
from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from mangaproof.config.settings import SettingsManager
from mangaproof.position_modes import POSITION_FAST
from mangaproof.psd.layer_model import LayerInfo
from mangaproof.review import persistence
from mangaproof.ui.dialogs import IssueDialog
from mangaproof.ui.main_window import MainWindow
from tests.task_ui import StubDocument, open_stub


def document():
    return StubDocument([
        LayerInfo("1", "对白", (10, 20, 80, 90), True, "pixel"),
        LayerInfo("2", "空层", (0, 0, 0, 0), True, "pixel"),
    ])


@pytest.fixture
def window(tmp_path):
    app = QApplication.instance() or QApplication([])
    manager = SettingsManager(tmp_path / "settings.json")
    manager.settings.position_mode = POSITION_FAST
    win = MainWindow(manager)
    try:
        win.show()
        win.activateWindow()
        app.processEvents()
        open_stub(win, document())
        win.activateWindow()
        app.processEvents()
        yield win
    finally:
        assert win.close()
        win.deleteLater()
        app.sendPostedEvents(win, QEvent.Type.DeferredDelete)


def drag(viewer):
    QTest.mousePress(viewer, Qt.MouseButton.LeftButton, pos=QPoint(20, 20))
    QTest.mouseMove(viewer, QPoint(120, 120))
    QTest.mouseRelease(viewer, Qt.MouseButton.LeftButton, pos=QPoint(120, 120))


@pytest.mark.parametrize("operation", ["drag", "auto", "typed_auto"])
@pytest.mark.parametrize("accept", [False, True])
def test_one_shot_ends_before_dialog_even_if_layer_changes(window, operation, accept):
    viewer, panel = window.viewer, window.issue_panel
    QTest.keyClick(viewer, Qt.Key.Key_1 if operation == "typed_auto" else Qt.Key.Key_R)
    assert viewer.any_issue_mode() and panel.auto_box_btn.isEnabled()
    seen = []

    def switch_layer(dialog):
        seen.append((
            viewer.any_issue_mode(), window.action_redraw.isChecked(),
            panel.auto_box_btn.isEnabled(), panel.hint_label.text(),
        ))
        window.next_layer()
        return IssueDialog.DialogCode.Accepted if accept else IssueDialog.DialogCode.Rejected

    with patch.object(IssueDialog, "exec", switch_layer):
        if operation == "drag":
            drag(viewer)
        else:
            panel.auto_box_btn.click()

    assert seen == [(False, False, False, "")]
    assert window.position.index == 1 and not window.task.issues and not window.task.reviews
    assert not viewer.any_issue_mode() and not window.action_redraw.isChecked()
    assert not panel.auto_box_btn.isEnabled() and panel.hint_label.text() == ""


@pytest.mark.parametrize("continuous", [False, True])
@pytest.mark.parametrize("accept", [False, True])
def test_new_selection_during_dialog_keeps_its_own_mode_and_focus(window, continuous, accept):
    panel, viewer = window.issue_panel, window.viewer
    if continuous:
        panel.continuous_btn.click()
    panel.add_btn.click()

    def choose_another_type(dialog):
        QTest.keyClick(viewer, Qt.Key.Key_1)
        panel.add_btn.setFocus()
        return IssueDialog.DialogCode.Accepted if accept else IssueDialog.DialogCode.Rejected

    with patch.object(IssueDialog, "exec", choose_another_type):
        drag(viewer)

    assert len(window.task.issues) == int(accept)
    assert viewer.pending_type == "居中" and "居中" in panel.hint_label.text()
    assert not window.action_redraw.isChecked() and panel.auto_box_btn.isEnabled()
    assert window.focusWidget() is panel.add_btn


def test_reselecting_the_same_type_does_not_restore_focus_from_old_auto_box(window):
    panel, viewer = window.issue_panel, window.viewer
    panel.continuous_btn.click()
    QTest.keyClick(viewer, Qt.Key.Key_1)

    def select_again(dialog):
        window.cancel_operation()
        QTest.keyClick(viewer, Qt.Key.Key_1)
        panel.add_btn.setFocus()
        return IssueDialog.DialogCode.Accepted

    with patch.object(IssueDialog, "exec", select_again):
        window.auto_box_current_layer()
    assert len(window.task.issues) == 1
    assert viewer.pending_type == "居中" and window.focusWidget() is panel.add_btn


@pytest.mark.parametrize("compare", ["auto", "manual"])
def test_typed_drag_interrupts_compare_restarted_after_selection(window, compare):
    viewer = window.viewer
    window.settings.compare_mode = compare
    QTest.keyClick(viewer, Qt.Key.Key_1)
    assert viewer.pending_type == "居中"
    seen = []

    def observe(dialog):
        seen.append((window.action_compare.isChecked(), viewer.source, dialog.type_combo.currentData()))
        return IssueDialog.DialogCode.Rejected

    doc = window.current_doc
    with (
        patch.object(doc, "bg_image", return_value=(0, 0, doc.merged_np())),
        patch.object(IssueDialog, "exec", observe),
    ):
        QTest.keyClick(viewer, Qt.Key.Key_Space)
        if compare == "auto":
            assert window.action_compare.isChecked()
        else:
            assert viewer.source == "bg"
        drag(viewer)

    assert seen == [(False, "merged", "居中")]
    assert not window.action_compare.isChecked() and viewer.source == "merged"


@pytest.mark.parametrize("operation", ["comment", "edit", "rect", "typed", "auto"])
def test_late_confirmation_cannot_follow_a_layer_switch(window, operation):
    viewer, panel = window.viewer, window.issue_panel
    if operation == "edit":
        with patch.object(IssueDialog, "exec", return_value=IssueDialog.DialogCode.Accepted):
            panel.custom_btn.click()
    panel.continuous_btn.click()
    before = window.task.to_dict()

    def confirm(dialog):
        dialog.comment_edit.setPlainText("迟到的批注")
        window.next_layer()
        window.cancel_operation()
        window.save_task()
        return IssueDialog.DialogCode.Accepted

    with patch.object(IssueDialog, "exec", confirm):
        if operation == "comment":
            panel.custom_btn.click()
        elif operation == "edit":
            panel.issue_list.itemDoubleClicked.emit(panel.issue_list.item(0))
        elif operation == "auto":
            panel.add_btn.click()
            panel.auto_box_btn.click()
        elif operation == "typed":
            viewer.issue_drawn.emit("居中", 1, 2, 30, 40)
        else:
            viewer.rect_drawn.emit(1, 2, 30, 40)

    assert window.position.index == 1
    assert not viewer.any_issue_mode() and not panel.auto_box_btn.isEnabled()
    assert panel.hint_label.text() == ""
    assert window.save_label.text().startswith("已保存")
    assert window.task.to_dict()["issues"] == before["issues"]
    assert window.task.reviews == before["reviews"]
    assert persistence.load_task(window.progress_file_path()).to_dict()["issues"] == before["issues"]


@pytest.mark.parametrize("accept", [False, True])
def test_reopening_same_path_during_auto_box_does_not_rearm_or_edit(window, accept):
    old = window.task
    panel = window.issue_panel
    panel.continuous_btn.click()
    panel.add_btn.click()

    def reopen(dialog):
        window.close_task()
        open_stub(window, document())
        return IssueDialog.DialogCode.Accepted if accept else IssueDialog.DialogCode.Rejected

    with patch.object(IssueDialog, "exec", reopen):
        window.auto_box_current_layer()

    assert window.task is not old and window.task.task_id == old.task_id
    assert not window.task.issues and not window.task.reviews
    assert not window.viewer.any_issue_mode() and not window.action_redraw.isChecked()
    assert not panel.auto_box_btn.isEnabled() and panel.hint_label.text() == ""


def test_rejected_dialog_repeats_original_type_and_releases_widgets(window):
    panel, viewer = window.issue_panel, window.viewer
    panel.continuous_btn.click()
    QTest.keyClick(viewer, Qt.Key.Key_1)
    assert viewer.pending_type == "居中"
    assert window.save_task()
    with patch.object(IssueDialog, "exec", return_value=IssueDialog.DialogCode.Rejected) as dialog:
        for _ in range(3):
            panel.auto_box_btn.click()
            assert viewer.pending_type == "居中" and panel.auto_box_btn.isEnabled()
        panel.continuous_btn.click()
        panel.auto_box_btn.click()
        assert dialog.call_count == 4
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not window.findChildren(IssueDialog)
    assert not viewer.any_issue_mode() and not window.task.issues
    assert window.save_label.text().startswith("已保存")


@pytest.mark.parametrize("operation", ["toolbar", "escape", "layer"])
def test_interrupted_drag_cancels_the_unfinished_rect(window, operation):
    viewer, action = window.viewer, window.action_redraw
    action.trigger()
    assert viewer.redraw_mode and window.issue_panel.auto_box_btn.isEnabled()
    with patch.object(IssueDialog, "exec", return_value=IssueDialog.DialogCode.Accepted) as dialog:
        QTest.mousePress(viewer, Qt.MouseButton.LeftButton, pos=QPoint(20, 20))
        QTest.mouseMove(viewer, QPoint(120, 120))
        if operation == "toolbar":
            action.trigger()
        elif operation == "escape":
            QTest.keyClick(viewer, Qt.Key.Key_Escape)
        else:
            window.next_layer()
        QTest.mouseRelease(viewer, Qt.MouseButton.LeftButton, pos=QPoint(120, 120))
    dialog.assert_not_called()
    assert not window.task.issues
    assert viewer.any_issue_mode() == (operation == "layer")
    assert window.issue_panel.auto_box_btn.isEnabled() == viewer.any_issue_mode()
    assert viewer.cursor().shape() != Qt.CursorShape.CrossCursor


def test_empty_auto_box_keeps_mode_and_does_not_prompt(window):
    panel = window.issue_panel
    with patch.object(IssueDialog, "exec", return_value=IssueDialog.DialogCode.Accepted) as dialog:
        window.auto_box_current_layer()
        assert "请先进入拖框模式" in window.statusBar().currentMessage()
        panel.add_btn.setFocus()
        panel.add_btn.click()
        assert window.focusWidget() is window.viewer
        assert window.action_redraw.isChecked()
        window.next_layer()
        panel.auto_box_btn.click()
        assert "空层" in window.statusBar().currentMessage()
    dialog.assert_not_called()
    assert panel.auto_box_btn.isEnabled() and window.viewer.redraw_mode
    assert not window.task.issues and not window.task.reviews
