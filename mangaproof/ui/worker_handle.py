# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""窗口持有的一次后台操作，以及 Qt 事件循环退出后的线程收尾。"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Callable

from PySide6.QtCore import QDeadlineTimer, QObject, QThread, Qt, Slot
from PySide6.QtWidgets import QProgressDialog, QWidget

if TYPE_CHECKING:
    from mangaproof.ui.numbering_worker import NumberingWorker
    from mangaproof.ui.report_worker import ReportWorker
    from mangaproof.ui.task_loader import TaskLoadWorker, TaskRecoveryWorker


def wait_or_detach(worker: QThread, deadline: QDeadlineTimer) -> bool:
    """外部退出已不可拒绝。超时的线程不能随窗口或 QApplication 一起析构。"""
    # 先订阅再等待，避免超时与 finished 同时发生时漏掉删除。QThread 对象本身
    # 属于创建它的 Qt 主线程，宿主恢复派发事件后即可回收已结束的线程。
    worker.finished.connect(worker.deleteLater)
    if worker.wait(deadline.remainingTime()):
        return True
    worker.setParent(worker.thread())
    logging.getLogger(__name__).warning("退出时仍在等待后台线程结束：%s", type(worker).__name__)
    return False


class WorkerHandle(QObject):
    """主线程接收进度和结果，直到 QThread.finished 或 wait 成功才释放所有权。"""

    def __init__(
        self,
        parent: QWidget,
        worker: TaskLoadWorker | TaskRecoveryWorker | ReportWorker | NumberingWorker,
        title: str,
        label: str,
        *,
        on_stopped: Callable[[], None],
        on_success: Callable,
        on_failure: Callable[[str], None],
        on_cancelled: Callable[[], None] | None = None,
        worker_confirms_cancel: bool = False,
        release_after_result: bool = False,
    ):
        super().__init__(parent)
        self.title = title
        self._worker = worker
        worker.setParent(self)
        self._on_stopped = on_stopped
        self._on_success = on_success
        self._on_failure = on_failure
        self._on_cancelled = on_cancelled
        self._release_after_result = release_after_result
        self._outcome: tuple[Callable, object] | None = None
        self._cancel_requested = False
        self._discard_result = False
        self._done = False

        self._dialog = QProgressDialog(label, "取消", 0, 1, parent)
        self._dialog.setWindowTitle(title)
        self._dialog.setWindowModality(Qt.WindowModality.WindowModal)
        self._dialog.setMinimumDuration(0)
        self._dialog.setMinimumWidth(460)
        # 到达 100% 时线程还可能在写文件。由 _finish 统一收起进度框。
        self._dialog.setAutoReset(False)
        # 写文件的操作一旦进入写入阶段，取消请求可能已来不及，须以实际结果为准。
        self._dialog.canceled.connect(
            self._request_cancel if worker_confirms_cancel else self._discard_and_cancel
        )
        worker.progress.connect(self._progress)
        worker.succeeded.connect(self._succeeded)
        worker.failed.connect(self._failed)
        worker.finished.connect(self._finish)

    def start(self) -> None:
        self._worker.start()
        self._dialog.show()

    def cancel_for_close(self) -> None:
        """关闭期间不再弹出本次操作的取消提示。"""
        self._on_cancelled = None
        self._discard_and_cancel()

    @Slot()
    def _discard_and_cancel(self) -> None:
        # 即使用户已经请求取消，关闭时仍须作废 finished 之前暂存的写入结果。
        self._discard_result = True
        self._outcome = None
        self._request_cancel()

    @Slot()
    def _request_cancel(self) -> None:
        if not self._cancel_requested and not self._done:
            self._cancel_requested = True
            self._worker.request_cancel()

    def wait_for_close(self, timeout_ms: int) -> bool:
        if self._done:
            return True
        if not self._worker.wait(timeout_ms):
            return False
        # GUI 等待期间 finished 可能还在事件队列里。
        self._finish()
        return True

    def wait_on_exit(self, deadline: QDeadlineTimer) -> bool:
        return wait_or_detach(self._worker, deadline)

    @Slot(int, int, str)
    def _progress(self, done: int, total: int, message: str) -> None:
        if self._cancel_requested or self._done:
            return
        self._dialog.setMaximum(max(total, 1))
        self._dialog.setValue(min(done, total))
        # 模态进度框的 setValue 会处理事件，可能重入关闭流程。
        if not self._cancel_requested and not self._done:
            self._dialog.setLabelText(message)

    @Slot(object)
    def _succeeded(self, result: object) -> None:
        if not self._discard_result and not self._done:
            self._outcome = self._on_success, result

    @Slot(str)
    def _failed(self, message: str) -> None:
        if not self._discard_result and not self._done:
            self._outcome = self._on_failure, message

    @Slot()
    def _finish(self) -> None:
        if self._done:
            return
        self._done = True
        self._dialog.reset()
        self._dialog.deleteLater()
        self.deleteLater()
        if self._release_after_result:
            # 编号的结果会改变待导出的内容。写回结束之前，依赖它的操作仍须等待。
            try:
                self._deliver_result()
            finally:
                self._on_stopped()
        else:
            # 恢复流程会在成功回调里启动下一次操作，先腾出当前操作的位置。
            self._on_stopped()
            self._deliver_result()

    def _deliver_result(self) -> None:
        if self._discard_result:
            if self._on_cancelled is not None:
                self._on_cancelled()
        elif self._outcome is not None:
            callback, value = self._outcome
            self._outcome = None
            callback(value)
