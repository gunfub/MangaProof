# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""在同步工作线程中复用 HTTPX 异步连接池，等待响应头时也能取消。"""

from __future__ import annotations

import asyncio
from threading import Lock

import httpx

from mangaproof.poprako.operation import Operation
from mangaproof.utils.http_transport import HttpLoop, InjectedTransport, RequestGuard


class HttpConnection:
    """一次只执行一条请求。每个客户端有自己的事件循环和连接池。"""

    def __init__(
        self, timeout: tuple[float, float], headers: dict[str, str],
        transport: httpx.BaseTransport | httpx.AsyncBaseTransport | None, proxy: str,
    ):
        self._options = dict(
            timeout=httpx.Timeout(timeout[1], connect=timeout[0]),
            headers=headers,
            transport=InjectedTransport(transport) if transport is not None else None,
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
                self._loop = HttpLoop()
            return self._loop.run_until_complete(
                self._request(scope, method, url, headers_only, **kwargs),
            )

    async def _request(
        self, scope: Operation, method: str, url: str, headers_only: bool, **kwargs,
    ) -> httpx.Response:
        guard = RequestGuard(scope.remaining)
        if self._options["transport"] is None:
            kwargs["extensions"] = {"trace": guard.trace}

        async def transfer() -> httpx.Response:
            async with self._client.stream(method, url, **kwargs) as response:
                if not headers_only:
                    await guard.check_response(response)
                    await response.aread()
                return response

        try:
            return await guard.run(transfer)
        finally:
            if guard.pending_stream is not None:
                # SOCKS5 在握手中断后可能留下始终处于连接中的池条目。
                await self._client.aclose()
                self._client = httpx.AsyncClient(**self._options)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            loop = self._loop or HttpLoop()
            try:
                loop.run_until_complete(self._client.aclose())
            finally:
                loop.close()
