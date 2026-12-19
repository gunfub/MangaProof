# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""在同步工作线程中复用 HTTPX 异步连接池，等待响应头时也能取消。"""

from __future__ import annotations

import asyncio
import socket
import sys
from collections.abc import AsyncIterator
from concurrent.futures import Future
from threading import Lock, Thread

import httpx

from mangaproof.poprako.operation import Operation, check_operation


_Loop = asyncio.ProactorEventLoop if sys.platform == "win32" else asyncio.SelectorEventLoop


class _HttpLoop(_Loop):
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

        Thread(target=resolve, name="Poprako-DNS", daemon=True).start()
        return await asyncio.wrap_future(result, loop=self)


class _CheckedStream(httpx.AsyncByteStream):
    """在解压器前逐块检查时限，兼容离线替身提供的同步字节流。"""

    def __init__(self, stream: httpx.AsyncByteStream | httpx.SyncByteStream):
        self._stream = stream

    async def __aiter__(self) -> AsyncIterator[bytes]:
        if isinstance(self._stream, httpx.AsyncByteStream):
            async for chunk in self._stream:
                check_operation()
                yield chunk
        else:
            for chunk in self._stream:
                check_operation()
                yield chunk

    async def aclose(self) -> None:
        if isinstance(self._stream, httpx.AsyncByteStream):
            await self._stream.aclose()
        else:
            self._stream.close()


class _InjectedTransport(httpx.AsyncBaseTransport):
    """离线测试可以继续注入原有的同步 transport 和 MockTransport。"""

    def __init__(self, transport: httpx.BaseTransport | httpx.AsyncBaseTransport):
        self._inner = transport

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


class HttpConnection:
    """一次只执行一条请求。每个客户端有自己的事件循环和连接池。"""

    def __init__(
        self, timeout: tuple[float, float], headers: dict[str, str],
        transport: httpx.BaseTransport | httpx.AsyncBaseTransport | None, proxy: str,
    ):
        self._options = dict(
            timeout=httpx.Timeout(timeout[1], connect=timeout[0]),
            headers=headers,
            transport=_InjectedTransport(transport) if transport is not None else None,
            trust_env=False,
            # httpx 对显式代理另建挂载点，优先级高于注入的离线 transport。
            proxy=(proxy or None) if transport is None else None,
        )
        self._client = httpx.AsyncClient(**self._options)
        self._lock = Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._closed = False

    def request(
        self, scope: Operation, method: str, url: str, *, headers_only: bool = False, **kwargs,
    ) -> httpx.Response:
        # 同一个客户端可能先后在不同工作线程中使用。连接和事件循环须一起复用。
        with self._lock:
            if self._closed:
                raise RuntimeError("同步连接已关闭")
            if self._loop is None:
                self._loop = _HttpLoop()
            return self._loop.run_until_complete(
                self._request(scope, method, url, headers_only, **kwargs),
            )

    async def _request(
        self, scope: Operation, method: str, url: str, headers_only: bool, **kwargs,
    ) -> httpx.Response:
        # HTTPX 的 trace 扩展能拿到刚建立的 TCP 流。TLS 或 SOCKS5 握手
        # 未完成时连接池还没有接管它，单独关闭 AsyncClient 不能释放这条流。
        pending_stream = None

        async def trace(event: str, info: dict) -> None:
            nonlocal pending_stream
            if event.endswith(".connect_tcp.complete"):
                pending_stream = info["return_value"]
            elif event.endswith(".start_tls.started"):
                # 走 CONNECT 隧道时使用的是代理交出的双向流。
                pending_stream = info.get("stream", pending_stream)
            elif event.endswith((".start_tls.complete", ".send_request_headers.started")):
                pending_stream = None

        if self._options["transport"] is None:
            kwargs["extensions"] = {"trace": trace}

        async def transfer() -> httpx.Response:
            scope.remaining()
            async with self._client.stream(method, url, **kwargs) as response:
                scope.remaining()
                if not headers_only:
                    response.stream = _CheckedStream(response.stream)
                    await response.aread()
                return response

        # 连接、发送、等待响应头及正文共用总时限。即使对端不断发送 103，
        # 也不依赖 HTTP 解析器产出响应来判断是否应中断。
        task = asyncio.create_task(transfer())
        try:
            while not task.done():
                await asyncio.wait((task,), timeout=min(0.025, scope.remaining()))
            scope.remaining()
            return task.result()
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            if pending_stream is not None:
                try:
                    await pending_stream.aclose()
                finally:
                    # SOCKS5 在握手中断后可能留下始终处于连接中的池条目。
                    await self._client.aclose()
                    self._client = httpx.AsyncClient(**self._options)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            loop = self._loop or _HttpLoop()
            try:
                loop.run_until_complete(self._client.aclose())
            finally:
                loop.close()
