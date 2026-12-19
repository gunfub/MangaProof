# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""监制完成、返修单选项与编号写回。这里不依赖界面和 PDF 引擎。"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path

from mangaproof.config.settings import Settings
from mangaproof.review.numbering import NumberingPlan, apply_numbering
from mangaproof.review.session import TaskSession
from mangaproof.review.state import TaskState
from mangaproof.utils.task_naming import task_display_name


@dataclass(frozen=True)
class ReportOptions:
    name: str
    image_format: str
    jpeg_quality: int
    hide_clean_files: bool

    def settings_draft(self, settings: Settings) -> Settings | None:
        """名称只用于本次。其余选项有变化才提交，写入失败仍按本次选择生成。"""
        if (
            self.image_format == settings.report_image_format
            and self.jpeg_quality == settings.report_jpeg_quality
            and self.hide_clean_files == settings.report_hide_clean_files
        ):
            return None
        return replace(
            settings, report_image_format=self.image_format,
            report_jpeg_quality=self.jpeg_quality, report_hide_clean_files=self.hide_clean_files,
        )


@dataclass(frozen=True)
class ReportRequest:
    task: TaskState
    base_dir: Path
    default_name: str
    options: ReportOptions
    incomplete: bool
    completed: bool  # 本次由完成监制触发。手动导出已完成任务时仍为 False。
    generate: bool
    show_options: bool

    @property
    def show_notice(self) -> bool:
        """选项窗口出现时，由它承担完成告知（需求 §86.3）。"""
        return self.completed and not self.show_options


class ReportController:
    """同一次完成只告知一次。导航、保存和手动生成都不改变该状态。"""

    def __init__(self, session: TaskSession) -> None:
        self._session = session
        self.reset_for_task()

    def reset_for_task(self) -> None:
        """任务绑定或释放后重置。重开已完成任务时保留已告知状态。"""
        self.discard_completion()
        self._announced = self._session.all_reviewed()

    @property
    def announced(self) -> bool:
        return self._announced

    def review_changed(self) -> None:
        self.discard_completion()
        self._announced = False

    def discard_completion(self, request: ReportRequest | None = None) -> None:
        """撤销尚未开始的生成。是否已告知单独记录，取消后不会自动再问。"""
        if request is not None and request is not self._completion:
            return
        self._completion: ReportRequest | None = None
        self._confirmed_options: ReportOptions | None = None

    def confirm_completion(self, request: ReportRequest, options: ReportOptions) -> bool:
        """选项窗口处理事件期间，新的编辑或关闭请求也能使这次确认失效。"""
        if request is not self._completion:
            return False
        self._confirmed_options = options
        return True

    def take_completion(self) -> ReportRequest | None:
        """仅在上一份返修单的线程退出后取走确认。导航和自动保存不影响有效性。"""
        request, options = self._completion, self._confirmed_options
        if request is None or options is None:
            return None
        self.discard_completion()
        if request.task is not self._session.task or not self._session.all_reviewed():
            return None
        return replace(request, options=options)

    def prepare(self, settings: Settings, *, completed: bool = False) -> ReportRequest | None:
        task, base_dir = self._session.task, self._session.base_dir
        if task is None or base_dir is None:
            return None
        if completed:
            if not self._session.all_reviewed():
                self.review_changed()
                return None
            if self._announced:
                return None
            # 弹出模态窗口前即算告知，重入及取消后都不自动再试（需求 §86.4）。
            self._announced = True
        generate = not completed or settings.generate_pdf_on_complete
        default_name = task_display_name(
            task.task_type, base_dir, task.files[0].file_name if task.files else "",
        )
        request = ReportRequest(
            task, base_dir, default_name,
            ReportOptions(
                settings.report_name or default_name, settings.report_image_format,
                settings.report_jpeg_quality, settings.report_hide_clean_files,
            ),
            incomplete=not completed and not task.is_review_complete(self._session.counts()),
            completed=completed, generate=generate,
            show_options=generate and settings.report_show_options,
        )
        if completed and generate:
            self._completion = request
        return request

    def apply_numbering(self, plan: NumberingPlan) -> None:
        """扫描只读。仅当编号或图层状态确有调整时重新允许完成告知。"""
        task = self._session.task
        if task is None:
            raise RuntimeError("没有可写回编号的任务")
        apply_numbering(task, plan, layer_ids_by_file=self._session.layer_snapshot())
        if plan.changed:
            self.review_changed()
