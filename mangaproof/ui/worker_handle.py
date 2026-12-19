# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""窗口持有的一次后台操作，以及 Qt 事件循环退出后的线程收尾。"""

from __future__ import annotations

import logging
from collections.abc import Callable
from threading import Event

from PySide6.QtCore import QDeadlineTimer, QObject, QThread, Qt, Signal, Slot
from PySide6.QtWidgets import QProgressDialog, QWidget


class TaskWorker(QThread):
    """工作台的一次性操作。允许启动前请求取消，停止点由具体操作决定。"""

    progress = Signal(int, int, str)
    succeeded = Signal(object)
    failed = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._cancel = Event()

    def request_cancel(self) -> None:
        self._cancel.set()

    def cancel_requested(self) -> bool:
        return self._cancel.is_set()


def wait_or_detach(
    worker: QThread, deadline: QDeadlineTimer, *, on_reclaimed: Callable[[], None] | None = None,
) -> bool:
    """外部退出已不可拒绝。超时的线程不能随窗口或 QApplication 一起析构。"""
    # 先订阅再等待，避免超时与 finished 同时发生时漏掉删除。QThread 对象本身
    # 属于创建它的 Qt 主线程，宿主恢复派发事件后即可回收已结束的线程。
    detached = False

    def reclaim() -> None:
        if not detached:
            return  # 同步等待已成功，原父对象负责删除。
        # 应用主线程的 Python 包装对象会保留通过 setParent 接管的子对象。
        # 完成后先解除该关联，让 worker 中的任务和文档快照也能释放。
        worker.setParent(None)
        worker.deleteLater()
        if on_reclaimed is not None:
            on_reclaimed()

    worker.finished.connect(reclaim, Qt.ConnectionType.QueuedConnection)
    if worker.wait(deadline.remainingTime()):
        return True
    detached = True
    worker.setParent(worker.thread())
    logging.getLogger(__name__).warning("退出时仍在等待后台线程结束：%s", type(worker).__name__)
    return False


class WorkerHandle(QObject):
    """主线程接收进度和结果，直到 QThread.finished 或 wait 成功才释放所有权。"""

    def __init__(
        self,
        parent: QWidget,
        worker: TaskWorker,
        title: str,
        label: str,
        *,
        is_current: Callable[[], bool],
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
        self._is_current = is_current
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
        if self._done:
            return
        if self._cancel_requested or not self._is_current():
            self._finish()
            return
        try:
            self._worker.start()
        except (RuntimeError, OSError) as exc:
            logging.getLogger(__name__).exception("%s线程启动失败", self.title)
            self._failed(f"后台线程启动失败：{exc}")
            # 启动调用抛错前可能已启动线程。此时仍须持有到 finished。
            if self._worker.isRunning():
                self._request_cancel()
            else:
                self._finish()
            return
        if not self._done:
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

    def wait_on_exit(
        self, deadline: QDeadlineTimer, *, on_reclaimed: Callable[[], None] | None = None,
    ) -> bool:
        if self._done:
            return True
        # 注册操作时禁用按钮会同步通知宿主。即使线程从未启动、wait 直接成功，
        # 也必须让返回注册现场后的 start() 失效。退出后不再保留 worker 的文档快照。
        self._done = True
        worker, self._worker = self._worker, None
        self._is_current = None
        self._on_success = self._on_failure = self._on_stopped = None
        return wait_or_detach(worker, deadline, on_reclaimed=on_reclaimed)

    @Slot(int, int, str)
    def _progress(self, done: int, total: int, message: str) -> None:
        if self._cancel_requested or self._done or self._outcome is not None:
            return
        self._dialog.setMaximum(max(total, 1))
        self._dialog.setValue(min(done, total))
        # 模态进度框的 setValue 会处理事件，可能重入关闭流程。
        if not self._cancel_requested and not self._done:
            self._dialog.setLabelText(message)

    @Slot(object)
    def _succeeded(self, result: object) -> None:
        if not self._discard_result and not self._done and self._outcome is None:
            self._outcome = self._on_success, result

    @Slot(str)
    def _failed(self, message: str) -> None:
        if not self._discard_result and not self._done and self._outcome is None:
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
        # 释放操作名额会启用按钮。同步订阅者可能已关闭窗口、切换任务或结束事件循环。
        if not self._is_current():
            self._outcome = None
            return
        if self._discard_result:
            if self._on_cancelled is not None:
                self._on_cancelled()
        elif self._outcome is not None:
            callback, value = self._outcome
            self._outcome = None
            callback(value)
        else:
            self._on_failure("后台线程提前结束，未返回操作结果。")
