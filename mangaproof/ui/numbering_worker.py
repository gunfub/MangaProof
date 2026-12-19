# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""后台问题编号检查/重排线程（进度框 + 防 GUI 卡死）。

主线程创建独立快照，编号扫描放到 QThread 执行，
通过 progress(done, total, message) 把阶段信息推给 UI 的进度对话框
（与「打开任务」「生成返修单」同一套风格）。

方案计算结果交回主线程后一次性写回任务并保存：worker 不修改任务，
避免与界面读取（红框绘制、问题面板）并发写同一份数据。

取消：主线程调用 request_cancel()，在扫描前后及进度回调中检查请求。
此时尚未写回任务，任务数据保持不变。
"""

from __future__ import annotations

import logging
from typing import Dict, Final, List

from mangaproof.report.results import NumberingResult, ResultKind
from mangaproof.review.numbering import NumberingSnapshot, scan_numbering
from mangaproof.review.state import TaskState
from mangaproof.ui.worker_handle import TaskWorker

log = logging.getLogger("mangaproof.ui.numbering_worker")

KIND_OK: Final = ResultKind.OK.value
KIND_CANCELLED: Final = ResultKind.CANCELLED.value


class NumberingCancelled(Exception):
    """用户取消编号检查（由 progress_cb 抛出，逐级向上传播）。"""


class NumberingWorker(TaskWorker):
    """后台检查问题编号并产出重排方案。

    progress(done, total, message)：文件级进度；
    succeeded(NumberingResult)：完成（含用户取消）；
    failed(str)：致命错误。
    """

    def __init__(
        self,
        task: TaskState,
        layer_ids_by_file: Dict[str, List[str]],
        parent=None,
    ):
        super().__init__(parent)
        self._snapshot = NumberingSnapshot.capture(task, layer_ids_by_file)

    # -- 线程入口 ----------------------------------------------------------

    def run(self) -> None:
        try:
            self._check_cancelled()
            plan = scan_numbering(self._snapshot, progress_cb=self._cb)
            self._check_cancelled()
        except NumberingCancelled:
            self.succeeded.emit(NumberingResult(kind=ResultKind.CANCELLED))
            return
        except Exception as exc:
            log.exception("检查问题编号失败")
            self.failed.emit(str(exc) or type(exc).__name__)
            return
        self.succeeded.emit(NumberingResult(kind=ResultKind.OK, plan=plan))

    # -- 内部 --------------------------------------------------------------

    def _cb(self, done: int, total: int, message: str) -> None:
        """进度回调：转发进度；用户取消时抛出 NumberingCancelled 中断。"""
        self.progress.emit(done, total, message)
        self._check_cancelled()

    def _check_cancelled(self) -> None:
        if self.cancel_requested():
            raise NumberingCancelled()
