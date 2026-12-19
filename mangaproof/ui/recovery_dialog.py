# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""任务打开、重新绑定和恢复提示。

实验性恢复开关关闭时继续走旧的 QMessageBox 流程。
布局按需求固定为两排按钮：
- 上排：仅清除失败文件的进度 / 忽略差异并保留全部进度；
- 下排：重新选择 / 放弃进度，新建任务 / 取消。
"""

from __future__ import annotations

from typing import List, Optional, Sequence

from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from mangaproof.review.opening import OpenChoice, OpenProblem
from mangaproof.review.persistence import (
    FAILURE_HASH,
    FAILURE_MISSING,
    FAILURE_SIZE,
    FAILURE_UNREADABLE,
    FileFailure,
)
from mangaproof.ui.theme import COLOR_TEXT_DIM

FAILURE_KIND_LABELS = {
    FAILURE_MISSING: "缺失",
    FAILURE_UNREADABLE: "无法读取",
    FAILURE_SIZE: "大小不一致",
    FAILURE_HASH: "SHA-256 不一致",
}


_REBIND_WARNING = (
    "⚠ 重要提醒\n\n"
    "MangaProof 将尝试把当前选择的文件/文件夹重新绑定到已有监制记录。\n"
    "如果选择了错误的 PSD 或错误的文件夹，已有的通过/未通过状态、"
    "红框与批注可能对应到错误内容。\n"
    "程序会先进行文件身份验证，验证失败时不会自动恢复任务。"
)


class MismatchRecoveryDialog(QDialog):
    """列出全部失败文件与类型，供用户选择后续处理方式。"""

    ACTION_RESELECT = OpenChoice.RESELECT
    ACTION_CLEAR_FAILED = OpenChoice.CLEAR_FAILED
    ACTION_IGNORE_DIFFERENCES = OpenChoice.IGNORE_DIFFERENCES
    ACTION_ABANDON = OpenChoice.ABANDON
    ACTION_CANCEL = OpenChoice.CANCEL

    def __init__(
        self,
        reason: str,
        failures: Sequence[FileFailure],
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent)
        self.setWindowTitle("进度文件验证失败")
        self.setModal(True)
        self.setMinimumWidth(640)
        self.chosen_action = self.ACTION_CANCEL
        self._failures: List[FileFailure] = list(failures)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(12)

        heading = QLabel("进度文件与当前选择不匹配，请选择处理方式。")
        heading.setStyleSheet("font-weight: bold;")
        heading.setWordWrap(True)
        layout.addWidget(heading)

        reason_label = QLabel(f"验证失败原因：{reason}")
        reason_label.setObjectName("mismatchReason")
        reason_label.setWordWrap(True)
        layout.addWidget(reason_label)

        if self._failures:
            summary = QLabel(
                f"以下 {len(self._failures)} 个文件与任务记录不一致："
            )
            summary.setWordWrap(True)
            layout.addWidget(summary)

            self.failure_table = QTableWidget(len(self._failures), 3, self)
            self.failure_table.setHorizontalHeaderLabels(["文件", "失败类型", "说明"])
            self.failure_table.verticalHeader().setVisible(False)
            self.failure_table.setEditTriggers(
                QAbstractItemView.EditTrigger.NoEditTriggers
            )
            self.failure_table.setSelectionMode(
                QAbstractItemView.SelectionMode.NoSelection
            )
            self.failure_table.horizontalHeader().setStretchLastSection(True)
            self.failure_table.setColumnWidth(0, 220)
            self.failure_table.setColumnWidth(1, 110)
            for row, failure in enumerate(self._failures):
                self.failure_table.setItem(row, 0, QTableWidgetItem(failure.relative_path))
                kind_label = FAILURE_KIND_LABELS.get(failure.kind, failure.kind)
                self.failure_table.setItem(row, 1, QTableWidgetItem(kind_label))
                detail_item = QTableWidgetItem(failure.detail)
                detail_item.setToolTip(failure.detail)
                self.failure_table.setItem(row, 2, detail_item)
            self.failure_table.setMinimumHeight(110)
            self.failure_table.setMaximumHeight(240)
            layout.addWidget(self.failure_table)
        else:
            self.failure_table = None
            empty_label = QLabel("任务文件中没有可列出的文件记录。")
            empty_label.setStyleSheet(f"color: {COLOR_TEXT_DIM};")
            empty_label.setWordWrap(True)
            layout.addWidget(empty_label)

        # 上排：两个实验性新按钮
        new_row = QHBoxLayout()
        new_row.addStretch(1)
        self.clear_btn = QPushButton("仅清除失败文件的进度")
        self.clear_btn.setObjectName("clearFailedBtn")
        self.clear_btn.clicked.connect(
            lambda: self._choose(self.ACTION_CLEAR_FAILED)
        )
        new_row.addWidget(self.clear_btn)
        self.ignore_btn = QPushButton("忽略差异并保留全部进度")
        self.ignore_btn.setObjectName("ignoreDifferencesBtn")
        self.ignore_btn.clicked.connect(
            lambda: self._choose(self.ACTION_IGNORE_DIFFERENCES)
        )
        new_row.addWidget(self.ignore_btn)
        layout.addLayout(new_row)

        # 下排：原来的三个按钮
        old_row = QHBoxLayout()
        old_row.addStretch(1)
        self.reselect_btn = QPushButton("重新选择")
        self.reselect_btn.clicked.connect(lambda: self._choose(self.ACTION_RESELECT))
        old_row.addWidget(self.reselect_btn)
        self.abandon_btn = QPushButton("放弃进度，新建任务")
        self.abandon_btn.clicked.connect(lambda: self._choose(self.ACTION_ABANDON))
        old_row.addWidget(self.abandon_btn)
        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.clicked.connect(lambda: self._choose(self.ACTION_CANCEL))
        old_row.addWidget(self.cancel_btn)
        layout.addLayout(old_row)

        for button in (
            self.clear_btn,
            self.ignore_btn,
            self.reselect_btn,
            self.abandon_btn,
            self.cancel_btn,
        ):
            button.setAutoDefault(False)
            button.setDefault(False)

    def _choose(self, action: OpenChoice) -> None:
        self.chosen_action = action
        self.accept()

    def reject(self) -> None:  # noqa: D102（Qt 命名）
        self.chosen_action = self.ACTION_CANCEL
        super().reject()


def choose_open_action(parent: QWidget, problem: OpenProblem) -> OpenChoice:
    if problem.recoverable_task is not None:
        dialog = MismatchRecoveryDialog(problem.reason, problem.failures, parent)
        try:
            dialog.exec()
            return dialog.chosen_action
        finally:
            dialog.deleteLater()

    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Warning)
    if problem.unreadable:
        box.setWindowTitle("进度文件读取失败")
        box.setText(
            "无法读取进度文件，未恢复任何监制状态。\n\n"
            f"原因：{problem.reason or '未知错误'}"
        )
        abandon = "备份后新建任务"
    else:
        box.setWindowTitle("进度文件验证失败")
        box.setText(f"进度文件与当前选择不匹配，禁止恢复原监制状态（需求 §7.6）。\n\n{problem.reason}")
        abandon = "放弃进度，新建任务"
    reselect_btn = box.addButton("重新选择", QMessageBox.ButtonRole.ActionRole)
    abandon_btn = box.addButton(abandon, QMessageBox.ButtonRole.DestructiveRole)
    box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
    try:
        box.exec()
        clicked = box.clickedButton()
        if clicked is reselect_btn:
            return OpenChoice.RESELECT
        if clicked is abandon_btn:
            return OpenChoice.ABANDON
        return OpenChoice.CANCEL
    finally:
        box.deleteLater()


def confirm_rebind(parent: QWidget) -> bool:
    """重新选择文件/文件夹时的醒目提醒（需求 §7.8）。"""
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle("⚠ 重要提醒")
    box.setText(_REBIND_WARNING)
    box.setStandardButtons(
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel
    )
    box.button(QMessageBox.StandardButton.Yes).setText("继续绑定并恢复")
    box.button(QMessageBox.StandardButton.Cancel).setText("取消")
    try:
        return box.exec() == QMessageBox.StandardButton.Yes
    finally:
        box.deleteLater()


def warn_ignored_differences(parent: QWidget, failures: Sequence[FileFailure]) -> None:
    """忽略差异恢复成功后显示一次汇总警告。"""
    lines = [
        f"· {failure.relative_path}（"
        f"{FAILURE_KIND_LABELS.get(failure.kind, failure.kind)}）"
        for failure in failures
    ]
    if lines:
        body = (
            "本次恢复未经过身份验证，以下差异已被忽略：\n\n"
            + "\n".join(lines)
        )
    else:
        body = "本次恢复未经过身份验证，已按当前目录重建文件记录。"
    QMessageBox.warning(parent, "已忽略差异恢复任务", body)
