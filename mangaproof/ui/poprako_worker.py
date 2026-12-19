# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""Poprako 同步的后台线程（需求 §13；设计文档 §9）。

网络动作在后台线程执行，界面线程只收发结果：

- :class:`CallWorker`：跑一个无参可调用，成功把返回值原样递回主线程；
- :class:`UploadWorker`：导入 + 回读校验（两次请求），结果合成
  :class:`UploadOutcome`。

线程只发信号。PoprakoRequests 持有每次操作至线程结束，关闭后丢弃界面回调。
"""

from __future__ import annotations

import logging
from threading import Event, Lock, RLock, Thread, current_thread
from typing import Callable, Optional

from PySide6.QtCore import QCoreApplication, QDeadlineTimer, QEvent, QObject, Signal

from mangaproof.poprako.client import PoprakoClient, mask_proxy, probe_connection
from mangaproof.poprako.errors import PoprakoAuthError, PoprakoError, PoprakoNetworkError, user_message
from mangaproof.poprako.operation import OPERATION_TIMEOUT, OperationStopped, check_operation, operation
from mangaproof.poprako.title_match import rank_comics
from mangaproof.poprako.upload import UploadOutcome

log = logging.getLogger("mangaproof.ui.poprako_worker")

__all__ = [
    "RequestWorker",
    "CallWorker",
    "ComicsLoadWorker",
    "ProxyProbeWorker",
    "UploadWorker",
    "UploadOutcome",
]


class _Notification(QEvent):
    """信号统一回到对象所在的线程派发。已排队的通知在退出时可以作废。"""

    kind = QEvent.Type(QEvent.registerEventType())

    def __init__(self, name: str, args: tuple):
        super().__init__(self.kind)
        self.name = name
        self.args = args


class RequestWorker(QObject):
    """一次请求的 Qt 信号端点。线程只持有连接和参数，退出时不依赖事件循环。"""

    finished = Signal()
    timeout = OPERATION_TIMEOUT

    def __init__(self, parent=None):
        super().__init__(parent)
        self._cancel = Event()
        self._thread = Thread(target=self.run, name=f"Poprako-{type(self).__name__}", daemon=True)
        self._lock = Lock()
        self._delivery = RLock()
        self._done = False
        self._detached = False
        self._cleanup: Callable[[], None] | None = None
        self.login_expired = False

    def _report_error(self, error: PoprakoError, *, imported: bool = False) -> None:
        """保留错误分类供请求结束时处理，界面文案仍只通过原有信号传递。"""
        self.login_expired = isinstance(error, PoprakoAuthError)
        message = user_message(error)
        if imported:
            self._post("failed_partial", f"已导入，但回读校验失败：{message}")
        else:
            self._post("failed", message)

    def start(self) -> None:
        self._thread.start()

    def requestInterruption(self) -> None:  # noqa: N802
        self._cancel.set()

    def wait(self, timeout: QDeadlineTimer | int) -> bool:
        ms = timeout.remainingTime() if isinstance(timeout, QDeadlineTimer) else timeout
        if self._thread is current_thread():
            return False
        if self._thread.ident is not None:
            self._thread.join(max(0, ms) / 1000)
        return not self._thread.is_alive()

    def detach(self, cleanup: Callable[[], None]) -> None:
        """宿主退出时不再派发任何信号，工作完成后由原线程释放自己的资源。"""
        with self._delivery, self._lock:
            if self._detached:
                return
            self._detached = True
            self._cancel.set()
            if not self._done:
                self._cleanup = cleanup
                return
        cleanup()

    def _post(self, name: str, *args) -> None:
        # 界面槽可以重入 detach 或等待工作线程。入队和派发不能共用一把锁。
        background = self._thread is current_thread()
        with self._lock if background else self._delivery:
            if self._detached or (self._cancel.is_set() and name != "finished"):
                return
            if background:
                QCoreApplication.postEvent(self, _Notification(name, args))
            else:
                # 单独调用 run() 时沿用调用线程的同步派发。
                getattr(self, name).emit(*args)

    def customEvent(self, event: QEvent) -> None:  # noqa: N802
        if isinstance(event, _Notification):
            self._post(event.name, *event.args)
        else:
            super().customEvent(event)

    def run(self) -> None:
        try:
            with operation(seconds=self.timeout, cancel=self._cancel):
                self.execute()
        finally:
            with self._lock:
                self._done = True
                cleanup, self._cleanup = self._cleanup, None
            if cleanup is not None:
                cleanup()
            else:
                self._post("finished")

    def execute(self) -> None:
        raise NotImplementedError


class CallWorker(RequestWorker):
    """跑一个无参可调用，把结果或错误文案发回主线程。"""

    succeeded = Signal(object)
    failed = Signal(str)

    def __init__(self, fn: Callable[[], object], parent: Optional[object] = None):
        super().__init__(parent)
        self._fn = fn

    def execute(self) -> None:
        try:
            check_operation()
            result = self._fn()
            check_operation()
        except PoprakoError as exc:
            log.info("Poprako 操作失败：%s", type(exc).__name__)
            self._report_error(exc)
            return
        except Exception as exc:
            # 客户端异常可能带登录密码、Authorization 或代理认证信息。
            log.error("Poprako 操作出现未预期异常：%s", type(exc).__name__)
            self._post("failed", "操作失败：内部错误（已记录日志）")
            return
        self._post("succeeded", result)


class UploadWorker(RequestWorker):
    """导入问题 → 回读校验（需求 §9.4：只有校验通过才算成功）。

    ``progress(done, total, text)`` 只报两个阶段（导入 / 回读校验），界面据此把
    进度条从 0% 推到 100%；**导入成功但回读失败**要单独说清楚——数据其实已经写进
    平台了，不能让用户以为"整体没传上去"。
    """

    succeeded = Signal(object)
    failed = Signal(str)
    #: 导入已经成功、但回读校验失败（数据已在平台上，不能按"整体失败"处理）
    failed_partial = Signal(str)
    progress = Signal(int, int, str)

    def __init__(
        self,
        client: PoprakoClient,
        chapter_id: str,
        payload: dict,
        parent: Optional[object] = None,
    ):
        super().__init__(parent)
        self._client = client
        self._chapter_id = chapter_id
        self._payload = payload

    def execute(self) -> None:
        self._post("progress", 0, 2, "正在导入…")
        try:
            check_operation()
            result = self._client.import_issues(self._chapter_id, self._payload)
        except (OperationStopped, PoprakoNetworkError) as exc:
            reason = exc.connection_hint if isinstance(exc, PoprakoNetworkError) else str(exc)
            self._post("failed", f"{reason}。无法确认是否已写入，请在平台核对后再操作")
            return
        except PoprakoError as exc:
            log.info("Poprako 上传失败：%s", type(exc).__name__)
            self._report_error(exc)
            return
        except Exception as exc:
            log.error("Poprako 上传出现未预期异常：%s", type(exc).__name__)
            self._post("failed", "上传遇到内部错误，无法确认是否已写入，请在平台核对")
            return

        # 从这里开始数据**已经写进平台**：之后的失败只能叫"回读校验失败"
        self._post("progress", 1, 2, "正在回读校验…")
        try:
            check_operation()
            rows = self._client.issues(self._chapter_id)
            check_operation()
            pages = {row.page_artwork_id for row in rows}
            outcome = UploadOutcome(
                result=result, remote_page_count=len(pages), remote_issue_count=len(rows),
            )
        except PoprakoError as exc:
            log.info("Poprako 回读校验失败：%s", type(exc).__name__)
            self._report_error(exc, imported=True)
            return
        except Exception as exc:
            log.error("Poprako 回读校验出现未预期异常：%s", type(exc).__name__)
            self._post("failed_partial", "已导入，但回读校验失败：内部错误（已记录日志）")
            return

        self._post("succeeded", outcome)


class ProxyProbeWorker(RequestWorker):
    """用候选代理（留空 = 直连）访问 poprako.com，**只测不存**（需求：测试不落盘）。

    ``finished_with(是否连通, 说明文本, 往返毫秒)``：延迟由客户端量出来，
    界面据此上色（慢连接转橙），不再自己猜。
    """

    finished_with = Signal(bool, str, int)     # 是否连通, 说明文本, 毫秒
    timeout = 10.0

    def __init__(self, proxy: str, parent: Optional[object] = None):
        super().__init__(parent)
        self._proxy = proxy

    def execute(self) -> None:
        try:
            check_operation()
            ok, message, elapsed_ms = probe_connection(self._proxy)
            check_operation()
        except OperationStopped as exc:
            ok, message, elapsed_ms = False, str(exc), 0
        except Exception as exc:      # pragma: no cover —— probe_connection 已兜底
            ok, message, elapsed_ms = False, f"代理测试失败：{type(exc).__name__}", 0
        # 日志只记遮罩后的地址（代理可能带账号密码）
        log.info("Poprako 代理测试：%s（%s，%d ms）",
                 "成功" if ok else "失败", mask_proxy(self._proxy), elapsed_ms)
        self._post("finished_with", ok, message, elapsed_ms)


class ComicsLoadWorker(RequestWorker):
    """读取作品列表（分页）→ 按名称匹配打分 → 排序。

    三个阶段都通过 ``progress(done, total, text)`` 报给界面：

    - 读取：``total=0``（不确定进度），文案带"第 n 页 / 已获取 m 条"；
    - 匹配：确定进度 ``i/N``；
    - 排序：一次收尾。

    打分排在后台（作品多时也要几十毫秒到几百毫秒），主线程只画进度条。
    """

    progress = Signal(int, int, str)
    succeeded = Signal(object)      # list[RankedComic]
    failed = Signal(str)

    def __init__(self, client, workset_id: str, task_name: str, parent=None):
        super().__init__(parent)
        self._client = client
        self._workset_id = workset_id
        self._task_name = task_name

    def execute(self) -> None:
        try:
            check_operation()
            self._post("progress", 0, 0, "正在读取作品…")

            def _on_page(pages: int, rows: int) -> None:
                check_operation()
                self._post(
                    "progress",
                    0, 0, f"正在读取作品…（第 {pages} 页，已获取 {rows} 条）"
                )

            comics = self._client.comics(self._workset_id, progress=_on_page)
            check_operation()
            total = len(comics)
            if not comics:
                self._post("succeeded", [])
                return

            self._post("progress", 0, total, f"正在匹配名称…（0/{total}）")

            def _on_rank(done: int, amount: int) -> None:
                check_operation()
                self._post("progress", done, amount, f"正在匹配名称…（{done}/{amount}）")

            ranked = rank_comics(self._task_name, comics, progress=_on_rank)
            check_operation()
            self._post("progress", total, total, "正在排序…")
            self._post("succeeded", ranked)
        except PoprakoError as exc:
            log.info("Poprako 读取作品失败：%s", type(exc).__name__)
            self._report_error(exc)
        except Exception as exc:
            log.error("Poprako 读取作品出现未预期异常：%s", type(exc).__name__)
            self._post("failed", "读取作品失败：内部错误（已记录日志）")
