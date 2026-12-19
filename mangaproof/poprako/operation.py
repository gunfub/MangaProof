# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""同步操作共用的总时限与取消信号，不依赖 Qt 或具体 HTTP 客户端。"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Event
from time import monotonic

from mangaproof.poprako.errors import PoprakoError


# 涵盖一次完整操作的全部请求、分页及退避。代理探测另设 10 秒。
OPERATION_TIMEOUT = 90.0


class OperationStopped(PoprakoError):
    """用户取消或整个操作已到时，不能再重试。"""


class Operation:
    def __init__(self, seconds: float, cancel: Event):
        self._deadline = monotonic() + seconds
        self._cancel = cancel

    def remaining(self) -> float:
        if self._cancel.is_set():
            raise OperationStopped("请求已取消")
        seconds = self._deadline - monotonic()
        if seconds <= 0:
            raise OperationStopped("操作超时")
        return seconds

    def backoff(self, seconds: float) -> None:
        self._cancel.wait(min(seconds, self.remaining()))
        self.remaining()


_current: ContextVar[Operation | None] = ContextVar("poprako_operation", default=None)


@contextmanager
def operation(*, seconds: float = OPERATION_TIMEOUT, cancel: Event | None = None) -> Iterator[Operation]:
    """外层工作线程建立操作，在不经 UI 直接调用客户端时由最外层请求建立。"""
    current = _current.get()
    if current is not None:
        current.remaining()
        yield current
        return
    current = Operation(seconds, cancel or Event())
    token = _current.set(current)
    try:
        yield current
    finally:
        _current.reset(token)


def check_operation() -> None:
    current = _current.get()
    if current is not None:
        current.remaining()
