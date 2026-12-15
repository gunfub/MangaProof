# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""实验性恢复详情对话框单测（offscreen）。"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).parent.parent))

from PySide6.QtCore import QPoint
from PySide6.QtWidgets import QApplication

from mangaproof.review.persistence import (
    FAILURE_HASH,
    FAILURE_MISSING,
    FAILURE_SIZE,
    FAILURE_UNREADABLE,
    FileFailure,
)
from mangaproof.ui.recovery_dialog import (
    FAILURE_KIND_LABELS,
    MismatchRecoveryDialog,
)


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def _failures():
    return [
        FileFailure("001.psd", FAILURE_MISSING, "抽样文件缺失：001.psd"),
        FileFailure("002.psd", FAILURE_SIZE, "文件大小不匹配：002.psd"),
        FileFailure("003.psd", FAILURE_HASH, "抽样文件 SHA-256 不匹配：003.psd"),
        FileFailure("004.psd", FAILURE_UNREADABLE, "无法读取 004.psd：权限不足"),
    ]


def test_dialog_lists_all_failures_and_two_button_rows(qapp):
    dlg = MismatchRecoveryDialog("抽样文件 SHA-256 不匹配：003.psd", _failures())
    dlg.show()
    qapp.processEvents()
    try:
        assert dlg.windowTitle() == "进度文件验证失败"
        assert dlg.chosen_action == MismatchRecoveryDialog.ACTION_CANCEL
        assert dlg.chosen_action == "cancel"
        assert dlg.failure_table is not None
        assert dlg.failure_table.rowCount() == 4
        assert dlg.failure_table.item(0, 0).text() == "001.psd"
        assert dlg.failure_table.item(0, 1).text() == "缺失"
        assert dlg.failure_table.item(1, 1).text() == "大小不一致"
        assert dlg.failure_table.item(2, 1).text() == "SHA-256 不一致"
        assert dlg.failure_table.item(3, 1).text() == "无法读取"
        for rel, kind in (("001.psd", FAILURE_MISSING), ("002.psd", FAILURE_SIZE),
                          ("003.psd", FAILURE_HASH), ("004.psd", FAILURE_UNREADABLE)):
            assert FAILURE_KIND_LABELS[kind]

        assert dlg.clear_btn.text() == "仅清除失败文件的进度"
        assert dlg.ignore_btn.text() == "忽略差异并保留全部进度"
        assert dlg.reselect_btn.text() == "重新选择"
        assert dlg.abandon_btn.text() == "放弃进度，新建任务"
        assert dlg.cancel_btn.text() == "取消"

        def y(button):
            return button.mapTo(dlg, QPoint(0, 0)).y()

        assert y(dlg.clear_btn) == y(dlg.ignore_btn)
        assert y(dlg.reselect_btn) == y(dlg.abandon_btn) == y(dlg.cancel_btn)
        assert y(dlg.clear_btn) < y(dlg.reselect_btn)
    finally:
        dlg.close()
        dlg.deleteLater()


@pytest.mark.parametrize(
    ("attr", "expected"),
    [
        ("clear_btn", MismatchRecoveryDialog.ACTION_CLEAR_FAILED),
        ("ignore_btn", MismatchRecoveryDialog.ACTION_IGNORE_DIFFERENCES),
        ("reselect_btn", MismatchRecoveryDialog.ACTION_RESELECT),
        ("abandon_btn", MismatchRecoveryDialog.ACTION_ABANDON),
        ("cancel_btn", MismatchRecoveryDialog.ACTION_CANCEL),
    ],
)
def test_dialog_buttons_return_actions(qapp, attr, expected):
    dlg = MismatchRecoveryDialog("原因", [])
    try:
        assert dlg.failure_table is None
        getattr(dlg, attr).click()
        assert dlg.chosen_action == expected
    finally:
        dlg.deleteLater()


def test_dialog_reject_is_cancel(qapp):
    dlg = MismatchRecoveryDialog("原因", _failures())
    try:
        dlg.chosen_action = MismatchRecoveryDialog.ACTION_CLEAR_FAILED
        dlg.reject()
        assert dlg.chosen_action == MismatchRecoveryDialog.ACTION_CANCEL
    finally:
        dlg.deleteLater()
