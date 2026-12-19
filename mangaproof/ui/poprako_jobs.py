# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""同步窗口只接收本次操作的结果。窗口退出后，请求和连接仍由主程序托管。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from threading import Event
from typing import TYPE_CHECKING

from PySide6.QtCore import QCoreApplication, QDeadlineTimer, QObject, Signal, Slot

from mangaproof.poprako.account import LoginSession

if TYPE_CHECKING:
    from mangaproof.poprako.account import PoprakoAccount
    from mangaproof.ui.poprako_worker import (
        CallWorker, ComicsLoadWorker, ProxyProbeWorker, RequestWorker, UploadWorker,
    )


def _upload_key(server: str, chapter: str) -> tuple:
    # 启动主窗口不应预先导入同步客户端。
    from mangaproof.poprako.client import upload_target

    return upload_target(server, chapter)


class PoprakoJobs(QObject):
    """同一应用内的同步会话共用上传互斥和退出时限。"""

    uploads_changed = Signal()
    upload_interrupted = Signal(str)

    @classmethod
    def for_application(cls) -> PoprakoJobs:
        app = QCoreApplication.instance()
        return app.findChild(cls) or cls(app)

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._sessions: set[PoprakoRequests] = set()
        self._uploads: dict[tuple, Event] = {}
        self.login_session = LoginSession()
        QCoreApplication.instance().aboutToQuit.connect(self.shutdown)

    def open(self, dialog: QObject, account: PoprakoAccount) -> PoprakoRequests:
        requests = PoprakoRequests(account, self)
        self._sessions.add(requests)
        dialog.destroyed.connect(requests.close)
        return requests

    def release(self, session: PoprakoRequests) -> None:
        self._sessions.discard(session)

    def uploading(self, key: tuple) -> bool:
        done = self._uploads.get(key)
        if done is not None and done.is_set():
            del self._uploads[key]
            return False
        return done is not None

    def begin_upload(self, key: tuple) -> Event | None:
        if self.uploading(key):
            return None
        done = Event()
        self._uploads[key] = done
        return done

    def end_upload(self, key: tuple) -> None:
        del self._uploads[key]
        self.uploads_changed.emit()

    def wait_for_close(self, timeout_ms: int = 250) -> bool:
        deadline = QDeadlineTimer(timeout_ms)
        for session in tuple(self._sessions):
            session.wait_for_close(deadline)
        return not self._sessions

    @Slot()
    def shutdown(self) -> None:
        """宿主可直接退出 Qt 循环，无机会再向用户请求重试。"""
        self.login_session.clear()
        for session in tuple(self._sessions):
            session.close()
        if not self.wait_for_close():
            for session in tuple(self._sessions):
                session.detach_for_shutdown()


def _release_connection(account: PoprakoAccount, upload_done: Event | None) -> None:
    account.close()
    if upload_done is not None:
        # 宿主可能重启 Qt 循环。在旧线程真正停止后才允许再次写入。
        upload_done.set()


def _probe_finished() -> None:
    # 探测任务独立持有短连接，结束时已关闭。
    pass


@dataclass(slots=True)
class _Callbacks:
    success: Callable
    failure: Callable[[str], None] | None = None
    progress: Callable[[int, int, str], None] | None = None
    partial: Callable[[str], None] | None = None
    outcome: tuple[Callable, tuple] | None = None


class PoprakoRequests(QObject):
    """代理探测可被下一次探测取代。业务操作独占客户端直到 finished。"""

    login_expired = Signal()

    def __init__(self, account: PoprakoAccount, jobs: PoprakoJobs):
        super().__init__(jobs)
        self._account = account
        self._jobs = jobs
        self._upload: tuple | None = None
        self._upload_done: Event | None = None
        self._pending: dict[RequestWorker, _Callbacks | None] = {}
        self._active: RequestWorker | None = None
        self._probe: RequestWorker | None = None
        self._closed = False
        self._paused = False
        self._ready: list[RequestWorker] = []

    def upload_pending(self, chapter: str) -> bool:
        return self._jobs.uploading(_upload_key(self._account.draft.base_url, chapter))

    @property
    def probing(self) -> bool:
        return self._probe is not None

    def cancel_probe(self) -> None:
        if self._probe is not None:
            self._probe.requestInterruption()
            self._pending[self._probe] = None
            self._probe = None

    def probe(self, worker: ProxyProbeWorker, finished: Callable[[bool, str, int], None]) -> None:
        if self._closed:
            worker.deleteLater()
            return
        self.cancel_probe()
        self._probe = worker
        worker.finished_with.connect(self._succeeded)
        self._start(worker, _Callbacks(finished))

    def start(
        self, worker: CallWorker | ComicsLoadWorker | UploadWorker,
        success: Callable, failure: Callable[[str], None], *,
        progress: Callable[[int, int, str], None] | None = None,
        partial: Callable[[str], None] | None = None,
        upload_chapter: str = "",
    ) -> None:
        if self._closed or self._active is not None:
            worker.deleteLater()
            return
        if upload_chapter:
            key = _upload_key(self._account.draft.base_url, upload_chapter)
            self._upload_done = self._jobs.begin_upload(key)
            if self._upload_done is None:
                worker.deleteLater()
                failure("该章节仍在上传，请稍后重新加载章节信息")
                return
            self._upload = key
        self._active = worker
        worker.succeeded.connect(self._succeeded)
        worker.failed.connect(self._failed)
        if progress:
            worker.progress.connect(self._progress)
        if partial:
            worker.failed_partial.connect(self._partial)
        self._start(worker, _Callbacks(success, failure, progress, partial))

    def _start(self, worker: RequestWorker, callbacks: _Callbacks) -> None:
        worker.setParent(self)
        self._pending[worker] = callbacks
        worker.finished.connect(self._finished)
        if worker is self._active and self._upload is not None:
            self._jobs.uploads_changed.emit()
        worker.start()

    @Slot(int, int, str)
    def _progress(self, done: int, total: int, text: str) -> None:
        current = self._pending.get(self.sender())
        if current and current.progress and not current.outcome and not self._paused:
            current.progress(done, total, text)

    @Slot(object)
    @Slot(bool, str, int)
    def _succeeded(self, *args) -> None:
        current = self._pending.get(self.sender())
        if current and not current.outcome:
            current.outcome = current.success, args

    @Slot(str)
    def _failed(self, message: str) -> None:
        current = self._pending.get(self.sender())
        if current and current.failure and not current.outcome:
            current.outcome = current.failure, (message,)

    @Slot(str)
    def _partial(self, message: str) -> None:
        current = self._pending.get(self.sender())
        if current and current.partial and not current.outcome:
            current.outcome = current.partial, (message,)

    def pause(self) -> None:
        """关闭时确认框和保存失败提示会处理 Qt 事件，先搁置回调。"""
        self._paused = True

    def resume(self) -> None:
        self._paused = False
        ready, self._ready = self._ready, []
        for worker in ready:
            self._finish(worker)

    @Slot()
    def _finished(self) -> None:
        worker = self.sender()
        if self._paused:
            self._ready.append(worker)
        else:
            self._finish(worker)

    def _finish(self, worker: RequestWorker) -> None:
        # wait 成功后排队的 finished 仍可到达。
        if worker not in self._pending:
            return
        current = self._pending.pop(worker)
        worker.deleteLater()
        if self._probe is worker:
            self._probe = None
        if self._active is worker:
            self._active = None
            if self._upload is not None:
                key, self._upload = self._upload, None
                self._upload_done = None
                self._jobs.end_upload(key)
        if self._closed:
            if self._active is None:
                self._account.close()
            if not self._pending:
                self._dispose()
            return
        if current and current.outcome:
            callback, args = current.outcome
            callback(*args)
            if worker.login_expired and not self._closed:
                self.login_expired.emit()
        elif current and current.failure:
            current.failure("后台请求提前结束，请重试")

    @Slot()
    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._probe = None
        if self._active is None:
            self._account.close()
        if not self._pending:
            self._dispose()
            return
        # 丢弃进度、成功、失败和部分成功的全部回调。工作函数只捕获连接和请求参数。
        for worker in self._pending:
            self._pending[worker] = None
            worker.requestInterruption()
        if self._upload is not None:
            self._jobs.upload_interrupted.emit("上传已中断，已发送的请求可能已经写入，请在平台核对结果。")
        self.resume()

    def _dispose(self) -> None:
        self._jobs.release(self)
        self.deleteLater()

    def wait_for_close(self, deadline: QDeadlineTimer) -> None:
        if not self._closed:
            return
        for worker in tuple(self._pending):
            if worker.wait(deadline):
                self._finish(worker)

    def detach_for_shutdown(self) -> None:
        """外部注入的同步服务可能不响应取消。Qt 销毁后仍持有它直至返回。"""
        for worker in self._pending:
            worker.disconnect(self)
            worker.setParent(None)
            if worker is self._active:
                worker.detach(partial(_release_connection, self._account, self._upload_done))
            else:
                worker.detach(_probe_finished)
        self._pending.clear()
        self._active = None
        self._dispose()
