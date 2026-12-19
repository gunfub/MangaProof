# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""打开任务的 Qt 交互。一次只处理一个选择，工作线程退出后才询问、重试或交接。"""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QMessageBox, QWidget

from mangaproof.config.settings import Settings
from mangaproof.preload import PreloadCoordinator
from mangaproof.psd.document import PSDDocument
from mangaproof.psd.image_cache import LayerImageCache
from mangaproof.review import persistence
from mangaproof.review.opening import (
    Handoff, LoadExit, LoadTask, OpenChoice, OpenProblem, ReadyTask, RecoverTask, TaskLoadResult,
)
from mangaproof.review.session import LoadMode, TaskSession
from mangaproof.storage import picker
from mangaproof.ui import task_loader
from mangaproof.ui.preloader import PreloadDriver
from mangaproof.ui.recovery_dialog import (
    choose_open_action, confirm_rebind, warn_ignored_differences,
)
from mangaproof.ui.worker_handle import WorkerHandle

log = logging.getLogger(__name__)


def _validate_documents(candidate: ReadyTask[PSDDocument]) -> None:
    """只核对已加载文档的身份，避免在主线程重新读取或解析 PSD。"""
    for rel, doc in candidate.docs.items():
        if not isinstance(doc, PSDDocument) or rel not in candidate.layer_ids_by_file:
            raise ValueError(f"加载结果包含无效的 PSD 文档：{rel}")
        path = Path(rel)
        if path.anchor or ".." in path.parts or doc.path != candidate.base_dir / path:
            raise ValueError(f"加载的 PSD 文档与所选路径不匹配：{rel}")


class TaskOpener(QObject):
    starting = Signal()
    busy_changed = Signal(bool)
    cancelled = Signal()
    ready = Signal(object, object)  # ReadyTask、该候选独享的图层缓存

    def __init__(
        self, session: TaskSession, pages: PreloadCoordinator, settings: Settings, parent: QWidget,
        *, preload: Callable[[], PreloadDriver | None], save_current: Callable[[], bool],
        prepare_handoff: Callable[[ReadyTask[PSDDocument]], Handoff],
    ):
        super().__init__(parent)
        self._session = session
        self._pages = pages
        self._settings = settings
        self._parent = parent
        self._preload = preload
        self._save_current = save_current
        self._prepare_handoff = prepare_handoff
        self._active: WorkerHandle | None = None
        self._handling = False

    @property
    def active(self) -> WorkerHandle | None:
        """关闭或退出时连同报告操作一并取消、等待。"""
        return self._active

    @contextmanager
    def _hold_selection(self):
        # 选择器、进度框、询问和保存警告都会处理事件。其间不接受外部打开请求。
        previous = self._handling
        self._handling = True
        try:
            yield
        finally:
            self._handling = previous

    def open(self, mode: LoadMode, path: Path | None = None) -> None:
        owner = self._preload()
        if self._active is not None or self._handling or owner is None:
            return
        with self._hold_selection():
            self._select(owner, mode, path)

    def _select(self, owner: PreloadDriver, mode: LoadMode, path: Path | None = None) -> None:
        if path is None:
            pick = picker.pick_psd_file if mode == "single" else picker.pick_folder
            selected = pick(self._parent)
            if not selected or owner is not self._preload():
                return
            path = Path(selected)
        try:
            request = self._session.prepare_open(mode, path, save_current=self._save_current)
        except (OSError, RuntimeError) as exc:
            self._load_failed(str(exc) or type(exc).__name__)
            return
        if request is not None and owner is self._preload():
            self._start(owner, LoadTask(
                request, self._settings.recursive_scan, self._settings.experimental_mismatch_recovery,
            ))

    def _start(self, owner: PreloadDriver, command: LoadTask | RecoverTask) -> None:
        self.starting.emit()
        if owner is not self._preload():
            return
        # 同路径重开也不能命中旧文档的像素，释放旧任务时不能作废新缓存。
        cache = self._pages.new_cache()
        request = command.request
        if isinstance(command, RecoverTask):
            title, label = "恢复任务", "准备恢复…"
            worker = task_loader.TaskRecoveryWorker(
                request.mode, request.path, command.action.value, command.task,
                failures=command.failures, recursive=command.recursive, layer_cache=cache,
            )
            failure = self._recovery_failed
        else:
            title, label = "打开任务", "准备…"
            worker = task_loader.TaskLoadWorker(
                request.mode, request.path, recursive=command.recursive,
                force_fresh=command.force_fresh, layer_cache=cache,
                collect_failures=command.experimental, progress_source=request.source,
            )
            failure = self._load_failed
        job = WorkerHandle(
            self._parent, worker, title, label,
            is_current=lambda: owner is self._preload(),
            on_stopped=self._stopped,
            on_success=lambda result: self._finished(owner, command, result, cache),
            on_failure=failure, on_cancelled=self.cancelled.emit,
        )
        self._active = job
        self.busy_changed.emit(True)
        if self._active is job:
            job.start()

    def _stopped(self) -> None:
        self._active = None
        with self._hold_selection():
            self.busy_changed.emit(False)

    def _load_failed(self, message: str) -> None:
        QMessageBox.critical(self._parent, "打开失败", f"加载任务时发生错误：\n{message}")

    def _recovery_failed(self, message: str) -> None:
        QMessageBox.warning(
            self._parent, "恢复失败", f"恢复任务失败，原进度文件未改动。\n\n原因：{message}",
        )

    def _finished(
        self, owner: PreloadDriver, command: LoadTask | RecoverTask,
        result: TaskLoadResult[PSDDocument], cache: LayerImageCache,
    ) -> None:
        if owner is not self._preload():
            return
        with self._hold_selection():
            try:
                if not isinstance(result, TaskLoadResult):
                    raise ValueError("未收到任务加载结果")
                outcome = result.resolve(command)
                if isinstance(outcome, ReadyTask):
                    _validate_documents(outcome)
                    if outcome.confirm_rebind:
                        if not confirm_rebind(self._parent) or owner is not self._preload():
                            return
                        # 确认框重入期间仍可能有其他信号接收者持有候选文档。
                        _validate_documents(outcome)
            except (TypeError, ValueError) as exc:
                failure = self._recovery_failed if isinstance(command, RecoverTask) else self._load_failed
                failure(str(exc))
                return
            if outcome is LoadExit.CANCELLED:
                self.cancelled.emit()
            elif outcome is LoadExit.NO_FILES:
                QMessageBox.information(self._parent, "打开文件夹", "该文件夹中没有找到 PSD 文件。")
            elif isinstance(outcome, OpenProblem):
                self._ask(owner, outcome)
            else:
                self._handoff(owner, outcome, cache)

    def _ask(self, owner: PreloadDriver, problem: OpenProblem) -> None:
        choice = choose_open_action(self._parent, problem)
        if owner is not self._preload():  # 询问期间已关闭原任务或窗口
            return
        if choice == OpenChoice.RESELECT:
            self._select(owner, problem.load.request.mode)
            return
        retry = problem.retry(choice)
        if retry is None:
            return
        try:
            backup = persistence.backup_progress_file(retry.request.source)
        except OSError as exc:
            log.exception("备份进度文件失败：%s", retry.request.source)
            QMessageBox.warning(
                self._parent, "备份失败",
                "备份旧进度文件失败，已中止操作，原进度文件未改动。\n\n"
                f"原因：{exc}",
            )
            return
        if backup is not None:
            log.info("已备份进度文件：%s", backup)
        self._start(owner, retry)

    def _handoff(
        self, owner: PreloadDriver, candidate: ReadyTask[PSDDocument], cache: LayerImageCache,
    ) -> None:
        if owner is not self._preload():
            return
        try:
            status = self._prepare_handoff(candidate)
        except (OSError, TypeError, ValueError, RecursionError) as exc:
            if owner is not self._preload():
                return
            if self._session.task is not None:
                owner.resume()
            log.exception("恢复后的任务文件写入失败：%s", candidate.request.progress)
            QMessageBox.critical(
                self._parent, "恢复失败",
                "恢复后的任务文件写入失败，未打开任务，原进度文件保持不变。\n\n"
                f"原因：{exc}",
            )
            return
        if owner is not self._preload():
            return
        if status is Handoff.STALE:
            QMessageBox.warning(
                self._parent, "重新打开任务",
                "加载期间当前任务的进度有更新，已取消本次重开。请重新打开任务。",
            )
        elif status is Handoff.READY:
            self.ready.emit(candidate, cache)
            if candidate.file_errors:
                QMessageBox.warning(
                    self._parent, "部分 PSD 无法读取",
                    "以下文件解析失败，已跳过：\n" + "\n".join(candidate.file_errors),
                )
            if candidate.recovery == OpenChoice.IGNORE_DIFFERENCES:
                warn_ignored_differences(self._parent, candidate.ignored_failures)
