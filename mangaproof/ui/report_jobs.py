# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""返修单与编号检查的 Qt 线程和进度框。每个操作持续持有到线程退出。"""

from __future__ import annotations

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QWidget

from mangaproof.preload import PreloadCoordinator
from mangaproof.report.controller import ReportRequest
from mangaproof.report.generator import resolve_report_path
from mangaproof.review.session import TaskSession
from mangaproof.ui.numbering_worker import KIND_OK as NUMBERING_OK, NumberingResult, NumberingWorker
from mangaproof.ui.report_worker import KIND_CANCELLED, ReportResult, ReportWorker
from mangaproof.ui.worker_handle import WorkerHandle


class ReportJobs(QObject):
    activity_changed = Signal()
    ready_for_report = Signal()
    report_finished = Signal(object)  # PDF 路径，写入前取消时为 None
    numbering_finished = Signal(object)  # NumberingPlan
    failed = Signal(str, str)

    def __init__(self, session: TaskSession, pages: PreloadCoordinator, parent: QWidget):
        super().__init__(parent)
        self._progress_parent = parent
        self._session = session
        self._pages = pages
        self._report: WorkerHandle | None = None
        self._numbering: WorkerHandle | None = None

    @property
    def reporting(self) -> bool:
        return self._report is not None

    @property
    def numbering(self) -> bool:
        return self._numbering is not None

    @property
    def busy(self) -> bool:
        """两种导出都要等旧报告退出、编号结果处理完毕，取消时隐藏进度框不算结束。"""
        return self.reporting or self.numbering

    def active(self) -> tuple[WorkerHandle, ...]:
        """供工作台统一作废结果、保存任务，再等待所有操作。"""
        return tuple(job for job in (self._report, self._numbering) if job is not None)

    def generate(self, request: ReportRequest) -> None:
        # 选项窗口和设置保存警告都会处理事件。不能把旧任务的选择用到新任务。
        if not request.generate or self.busy or self._session.task is not request.task:
            return
        options = request.options
        path = resolve_report_path(request.base_dir, options.name, request.default_name)
        docs, cache = self._pages.report_resources()
        worker = ReportWorker(
            request.task, self._session.layer_snapshot(), path,
            base_dir=request.base_dir, docs=docs, layer_cache=cache,
            image_format=options.image_format, image_quality=options.jpeg_quality,
            hide_clean_files=options.hide_clean_files,
        )
        title = "生成返修单"
        self._report = WorkerHandle(
            self._progress_parent, worker, title, "准备返修单…",
            on_stopped=self._report_stopped,
            on_success=self._report_finished,
            on_failure=lambda message: self.failed.emit(title, message),
            worker_confirms_cancel=True,
        )
        self.activity_changed.emit()
        self._report.start()

    def _report_stopped(self) -> None:
        self._report = None
        self._job_released()

    def _job_released(self) -> None:
        if not self.busy:
            self.ready_for_report.emit()
        self.activity_changed.emit()

    def _report_finished(self, result: ReportResult) -> None:
        self.report_finished.emit(None if result.kind == KIND_CANCELLED else result.path)

    def check_numbering(self) -> None:
        task = self._session.task
        if self.numbering or task is None:
            return
        # 扫描只读。取消或失败不打断先前编辑安排的防抖保存。
        worker = NumberingWorker(task, self._session.layer_snapshot())
        title = "检查问题编号"
        self._numbering = WorkerHandle(
            self._progress_parent, worker, title, "准备检查…",
            on_stopped=self._numbering_stopped,
            on_success=self._numbering_finished,
            on_failure=lambda message: self.failed.emit(title, message),
            release_after_result=True,
        )
        self.activity_changed.emit()
        self._numbering.start()

    def _numbering_stopped(self) -> None:
        self._numbering = None
        self._job_released()

    def _numbering_finished(self, result: NumberingResult) -> None:
        if result.kind == NUMBERING_OK and result.plan is not None:
            self.numbering_finished.emit(result.plan)
