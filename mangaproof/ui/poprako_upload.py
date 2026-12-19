# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""同一份预检快照用于展示、复制、导出与确认上传。"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QFileDialog, QMessageBox, QPlainTextEdit, QProgressBar,
)

from mangaproof.poprako.sync import PoprakoSyncState
from mangaproof.poprako.upload import UploadPreview, UploadRequest, UploadResult, UploadStatus
from mangaproof.ui.poprako_page import SyncPage, action
from mangaproof.ui.theme import COLOR_TEXT_DIM, COLOR_WARN
from mangaproof.ui.widgets import ToggleSwitch
from mangaproof.utils.platform import is_android_strict

PREVIEW_LIMIT = 20_000
UPLOAD_STEPS = 2


def _cleared_pages(report: UploadPreview) -> str:
    if not report.pages_cleared:
        return "0 页"
    names = "、".join(name for name, _ in report.pages_cleared[:5])
    return f"{len(report.pages_cleared)} 页（{names}）"


class UploadPage(SyncPage):
    key = "upload"
    preserve_changed = Signal(bool)
    upload_requested = Signal()

    def __init__(
        self, nav_height: int, preserve: bool, *, base_dir: Path | None, task_name: str,
    ):
        super().__init__(nav_height)
        stem = (task_name or "mangaproof").replace("/", "_").replace("\\", "_")
        self._default = (base_dir or Path()) / f"{stem}.poprako-issues.json"
        self._report: UploadPreview | None = None
        self._target = self.add_value("目标章节")
        self._write = self.add_value("写入")
        self._clear = self.add_value("清空")
        self._keep = self.add_value("保留")
        self._preserve = ToggleSwitch()
        self._preserve.setChecked(preserve)
        self._preserve.toggled.connect(self.preserve_changed)
        self.add_row("未映射的远端页保留现有问题", self._preserve)
        self._progress = QProgressBar()
        self._progress.setRange(0, 100)
        self._progress.setValue(0)
        self.body.addWidget(self._progress)

        self._preview = QPlainTextEdit()
        self._preview.setReadOnly(True)
        self._preview.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        mono = QFont("Consolas")
        mono.setStyleHint(QFont.StyleHint.Monospace)
        mono.setPointSize(9)
        self._preview.setFont(mono)
        self.body.addWidget(self._preview, 1)

        self._copy = action("复制", self._copy_json)
        self._export = action("导出 JSON…", self._export_json)
        self._upload = action("上传", self.upload_requested.emit)
        self.add_actions(self._copy, self._export, self._upload)

    def set_available(self, state: PoprakoSyncState, busy: str | None, pending: str) -> None:
        reasons = (pending,) if pending else state.upload_blockers(busy)
        self._upload.setEnabled(not reasons)
        self._upload.setToolTip("\n".join(reasons) if reasons else "把本次结果写入该章节")
        self._preserve.setEnabled(state.user is not None and not busy)
        self._copy.setEnabled(state.preview is not None)
        self._export.setEnabled(state.preview is not None)

    def show_preview(self, state: PoprakoSyncState, *, reset_progress: bool) -> None:
        if reset_progress:
            self._progress.setFormat("%p%")
            self._progress.setRange(0, 100)
            self._progress.setValue(0)
        self._target.setText(state.chapter.label if state.chapter else "—")
        report = self._report = state.preview
        color = COLOR_WARN if report and report.pages_cleared else COLOR_TEXT_DIM
        self._clear.setStyleSheet(f"color: {color};")
        if report is None:
            self._preview.clear()
            for label in (self._write, self._clear, self._keep):
                label.setText("—")
            return
        self._write.setText(f"{report.pages_written} 页 · {report.issues_written} 条问题")
        self._clear.setText(_cleared_pages(report))
        self._keep.setText(
            f"{report.pages_preserved} 页 · {report.issues_preserved} 条旧问题"
            if report.pages_preserved else "0 页"
        )
        text = report.json_text
        if len(text) > PREVIEW_LIMIT:
            text = text[:PREVIEW_LIMIT] + "\n…（预览已截断，导出/复制为完整内容）"
        self._preview.setPlainText(text)

    def _copy_json(self) -> None:
        if self._report is not None:
            QApplication.clipboard().setText(self._report.json_text)
            self.notice.emit("已复制完整 JSON 到剪贴板", "ok")

    def _export_json(self) -> None:
        report = self._report
        if report is None:
            return
        options = QFileDialog.Option.DontUseNativeDialog if is_android_strict() else QFileDialog.Option(0)
        path, _ = QFileDialog.getSaveFileName(
            self, "导出 Poprako 导入 JSON", str(self._default), "JSON (*.json)", options=options
        )
        if not path:
            return
        try:
            Path(path).write_text(report.json_text, encoding="utf-8")
        except OSError as exc:
            self.notice.emit(f"导出失败：{exc}", "error")
            return
        self.notice.emit(f"已导出：{Path(path).name}", "ok")

    def confirm_upload(self, request: UploadRequest) -> bool:
        report = request.preview
        lines = [f"写入：{report.pages_written} 页 · {report.issues_written} 条问题"]
        if report.pages_cleared:
            lines.append(f"清空：{_cleared_pages(report)}")
        if report.pages_preserved:
            lines.append(
                f"保留：{report.pages_preserved} 页现有问题（{report.issues_preserved} 条）"
            )
        lines.append("该操作会整体替换这一章的全部问题，且不可撤销。")
        lines.append("上传时关闭窗口无法撤回已发送的请求，请在平台核对写入结果。")

        box = QMessageBox(self)
        box.setWindowTitle("确认上传")
        box.setIcon(QMessageBox.Icon.Warning)
        box.setText(f"将把本次结果写入「{request.chapter.label}」")
        box.setInformativeText("\n".join(lines))
        checkbox = QCheckBox("我确认整体替换该章问题")
        box.setCheckBox(checkbox)
        upload_button = box.addButton("上传", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        try:
            box.exec()
            if box.clickedButton() is not upload_button:
                return False
            if not checkbox.isChecked():
                self.notice.emit("请先勾选「我确认整体替换该章问题」再上传", "warn")
                return False
            return True
        finally:
            box.deleteLater()

    def start_upload(self) -> None:
        self.show_progress(0, UPLOAD_STEPS, "正在导入…")

    def show_progress(self, done: int, total: int, text: str) -> None:
        self._progress.setRange(0, max(1, total))
        self._progress.setValue(done)
        self._progress.setFormat(f"{text} %p%")

    def show_result(self, result: UploadResult) -> None:
        self._progress.setFormat("%p%")
        value, maximum, level = {
            UploadStatus.VERIFIED: (100, 100, "ok"),
            UploadStatus.MISMATCH: (100, 100, "warn"),
            UploadStatus.STALE: (0, 100, "warn"),
            UploadStatus.READBACK_FAILED: (1, UPLOAD_STEPS, "warn"),
            UploadStatus.IMPORT_FAILED: (0, 100, "error"),
        }[result.status]
        self._progress.setRange(0, maximum)
        self._progress.setValue(value)
        self.notice.emit(result.message, level)
