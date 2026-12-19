# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""用于同步工作线程的 HTTPX 传输和可取消等待，不依赖业务模块或 Qt。"""

from __future__ import annotations

import asyncio
import socket
import sys
from collections.abc import AsyncIterator, Callable, Coroutine
from concurrent.futures import Future
from threading import Thread
from typing import Any

import httpx


_Loop = asyncio.ProactorEventLoop if sys.platform == "win32" else asyncio.SelectorEventLoop


class HttpLoop(_Loop):
    """保留平台默认 I/O 模型，避免退出时默认执行器等待已取消的系统 DNS 查询。"""

    async def getaddrinfo(self, host, port, *, family=0, type=0, proto=0, flags=0):
        # 操作系统解析调用本身不可撤销。查询线程只持有地址参数和 Future，
        # 不持有客户端或 Qt 对象，取消时无需等待系统调用返回。
        result = Future()

        def resolve():
            if not result.set_running_or_notify_cancel():
                return
            try:
                addresses = socket.getaddrinfo(host, port, family, type, proto, flags)
            except Exception as exc:
                result.set_exception(exc)
            else:
                result.set_result(addresses)

        Thread(target=resolve, name="MangaProof-DNS", daemon=True).start()
        return await asyncio.wrap_future(result, loop=self)


class _CheckedStream(httpx.AsyncByteStream):
    """在解压器前逐块检查时限，兼容离线替身提供的同步字节流。"""

    def __init__(
        self, stream: httpx.AsyncByteStream | httpx.SyncByteStream,
        check: Callable[[], float] | None = None,
    ):
        self._check = check
        self._stream = stream

    async def __aiter__(self) -> AsyncIterator[bytes]:
        if isinstance(self._stream, httpx.AsyncByteStream):
            async for chunk in self._stream:
                if self._check is not None:
                    self._check()
                yield chunk
        else:
            for chunk in self._stream:
                if self._check is not None:
                    self._check()
                yield chunk

    async def aclose(self) -> None:
        if isinstance(self._stream, httpx.AsyncByteStream):
            await self._stream.aclose()
        else:
            self._stream.close()


class InjectedTransport(httpx.AsyncBaseTransport):
    """离线测试可以继续注入原有的同步 transport 和 MockTransport。"""

    def __init__(self, transport: httpx.BaseTransport | httpx.AsyncBaseTransport):
        self._inner = transport

    async def __aenter__(self) -> InjectedTransport:
        if isinstance(self._inner, httpx.AsyncBaseTransport):
            await self._inner.__aenter__()
        else:
            self._inner.__enter__()
        return self

    async def __aexit__(self, *args) -> None:
        if isinstance(self._inner, httpx.AsyncBaseTransport):
            await self._inner.__aexit__(*args)
        else:
            self._inner.__exit__(*args)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if isinstance(self._inner, httpx.AsyncBaseTransport):
            response = await self._inner.handle_async_request(request)
        else:
            await request.aread()
            response = self._inner.handle_request(request)
        if not isinstance(response.stream, httpx.AsyncByteStream):
            response.stream = _CheckedStream(response.stream)
        return response

    async def aclose(self) -> None:
        if isinstance(self._inner, httpx.AsyncBaseTransport):
            await self._inner.aclose()
        else:
            self._inner.close()


class RequestGuard:
    """握手、头部、正文及重定向均受同一检查函数约束，返回秒数或抛出异常。"""

    def __init__(self, remaining: Callable[[], float]):
        self.remaining = remaining
        self.pending_stream = None

    async def trace(self, event: str, info: dict) -> None:
        # HTTPX 的 trace 扩展能拿到刚建立的 TCP 流。TLS 或 SOCKS5 握手
        # 未完成时连接池还没有接管它，单独关闭 AsyncClient 不能释放这条流。
        if event.endswith(".connect_tcp.complete"):
            self.pending_stream = info["return_value"]
        elif event.endswith(".start_tls.started"):
            # 走 CONNECT 隧道时使用的是代理交出的双向流。
            self.pending_stream = info.get("stream", self.pending_stream)
        elif event.endswith((".start_tls.complete", ".send_request_headers.started")):
            self.pending_stream = None

    async def check_response(self, response: httpx.Response) -> None:
        # 在 HTTPX 读取中间 3xx 正文、解压或攒满指定块长之前检查原始字节。
        self.remaining()
        response.stream = _CheckedStream(response.stream, self.remaining)

    async def run(
        self, transfer: Callable[[], Coroutine[Any, Any, httpx.Response]],
    ) -> httpx.Response:
        # 不能只检查收到的字节块。代理握手可能没有超时参数，持续的 103
        # 也可能让 HTTP 解析器始终无法产出响应。
        self.remaining()
        task = asyncio.create_task(transfer())
        try:
            while not task.done():
                await asyncio.wait((task,), timeout=min(0.025, self.remaining()))
            self.remaining()
            return task.result()
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            if self.pending_stream is not None:
                await self.pending_stream.aclose()
