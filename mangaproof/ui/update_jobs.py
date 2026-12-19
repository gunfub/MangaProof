# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""更新对话框只订阅当前操作，主窗口持有所有尚未退出的更新任务。"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

from PySide6.QtCore import QCoreApplication, QDeadlineTimer, QObject, Slot

from mangaproof.ui.worker_handle import wait_or_detach

if TYPE_CHECKING:
    from mangaproof.ui.update_worker import (
        CacheClearWorker,
        ProxyTestWorker,
        UpdateCheckWorker,
        UpdateDownloadWorker,
    )

    Worker = CacheClearWorker | ProxyTestWorker | UpdateCheckWorker | UpdateDownloadWorker


class UpdateJobs:
    """从启动前到 finished 或 wait 成功，始终逐个持有更新线程。"""

    def __init__(self, *, managed_by_window: bool = False):
        self._jobs: set[_Job] = set()
        self._managed_by_window = managed_by_window
        self._exiting = False

    @property
    def files_busy(self) -> bool:
        return any(job.writes_files and job.worker.isRunning() for job in self._jobs)

    def start(
        self, dialog: QObject, worker: Worker, *,
        success: Callable, failure: Callable | None = None,
        progress: Callable | None = None, notice: Callable | None = None,
        writes_files: bool = False,
    ) -> None:
        if self._exiting:
            worker.deleteLater()
            return
        # 检查、清理和下载可以取代尚未返回的代理测试。
        self.cancel()
        job = _Job(
            worker, self._jobs.discard, success, failure, progress, notice, writes_files,
        )
        self._jobs.add(job)
        dialog.destroyed.connect(job.cancel)
        if not self._managed_by_window:
            # 独立对话框可能已销毁，仍在运行的操作自己接收退出通知。
            QCoreApplication.instance().aboutToQuit.connect(job.stop_on_quit)
        try:
            worker.start()
        except (RuntimeError, OSError) as exc:
            # 构造参数可含令牌，启动错误只记录类型。
            logging.getLogger(__name__).error("更新线程启动失败（%s）", type(exc).__name__)
            job.cancel()
            if not worker.isRunning():
                job.finish()
            if failure is not None:
                failure(RuntimeError("更新后台线程启动失败，请重试。"))

    def cancel(self) -> None:
        for job in tuple(self._jobs):
            job.cancel()

    def cancel_for_exit(self) -> None:
        """按钮状态变化可能先触发退出，随后才从同一调用栈进入 start。"""
        self._exiting = True
        self.cancel()

    def cancel_and_wait(self, timeout_ms: int = 250) -> bool:
        """先屏蔽所有回写，再共用一次有限等待。超时的线程继续由本对象托管。"""
        self.cancel()
        deadline = QDeadlineTimer(timeout_ms)
        for job in list(self._jobs):
            if not job.worker.isRunning() or job.worker.wait(deadline.remainingTime()):
                job.finish()
        return not self._jobs

    def stop_on_exit(self, deadline: QDeadlineTimer) -> None:
        self.cancel_for_exit()
        for job in tuple(self._jobs):
            job.wait_on_exit(deadline)


class _Job(QObject):
    """在主线程派发回调。即使结果已排队，取消或第一次终态也能使它失效。"""

    def __init__(
        self, worker: Worker, release: Callable[[_Job], None],
        success: Callable, failure: Callable | None,
        progress: Callable | None, notice: Callable | None, writes_files: bool,
    ):
        # 单独使用更新对话框时也要确保窗口销毁不会提前释放 QThread。
        super().__init__(QCoreApplication.instance())
        self.worker = worker
        self.writes_files = writes_files
        self._release = release
        self._cancelled = False
        self._success = success
        self._failure = failure
        self._progress = progress
        self._notice = notice

        worker.setParent(self)
        worker.finished.connect(self.finish)
        if hasattr(worker, "finished_with"):  # 代理与清理用同一个信号报告成功和失败。
            worker.finished_with.connect(self._succeed)
        else:
            worker.succeeded.connect(self._succeed)
            worker.failed.connect(self._fail)
        if progress is not None:
            worker.progress.connect(self._report)
        if notice is not None:
            worker.notice.connect(self._notify)

    def _detach(self) -> None:
        self._success = self._failure = self._progress = self._notice = None

    @Slot()
    def cancel(self) -> None:
        self._detach()
        if not self._cancelled and self.worker.isRunning():
            self._cancelled = True
            self.worker.request_cancel()

    @Slot()
    def stop_on_quit(self) -> None:
        self.cancel()
        self.wait_on_exit(QDeadlineTimer(0))

    def wait_on_exit(self, deadline: QDeadlineTimer) -> None:
        if self._release is None or self.worker.parent() is not self:
            return
        # 若宿主重启事件循环，超时的写入在实际 finished 前仍要阻止下一次写入。
        if wait_or_detach(self.worker, deadline):
            self.finish()

    @Slot()
    def finish(self) -> None:
        if self._release is None:  # wait 成功后，排队的 finished 仍可能到达。
            return
        self._detach()
        self._release(self)
        self._release = None
        self.deleteLater()

    @Slot(str)
    @Slot(int, object, object, str)
    def _report(self, *args) -> None:
        if self._progress is not None:
            self._progress(*args)

    @Slot(str)
    def _notify(self, text: str) -> None:
        if self._notice is not None:
            self._notice(text)

    @Slot(object)
    @Slot(bool, str)
    def _succeed(self, *args) -> None:
        callback = self._success
        self._detach()
        if callback is not None:
            callback(*args)

    @Slot(object)
    def _fail(self, error: Exception) -> None:
        callback = self._failure
        self._detach()
        if callback is not None:
            callback(error)
