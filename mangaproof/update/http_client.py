# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""更新请求的代理、重定向和诊断约定。渠道自行决定是否传入代理。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import ExitStack
from contextvars import ContextVar
from time import monotonic

import httpx

from mangaproof.utils.http_transport import HttpLoop, InjectedTransport, RequestGuard

_request_active = ContextVar("update_request_active", default=False)
CheckCancel = Callable[[], None]
Transport = httpx.BaseTransport | httpx.AsyncBaseTransport


class _ProxySetupError(httpx.ProxyError):
    """只接收本模块的固定提示，不带代理地址或服务端原文。"""


def update_request(
    method: str,
    url: str,
    *,
    timeout: httpx.Timeout,
    transport: Transport | None,
    proxy: str = "",
    accept: str = "*/*",
    headers: dict[str, str] | None = None,
    check_cancel: CheckCancel | None = None,
    consume: Callable[[httpx.Response], Awaitable[None]] | None = None,
) -> httpx.Response:
    """在调用线程完成一次请求，自动重定向与握手共用时限。

    check_cancel 在需要取消时抛出业务异常。consume 仅处理最终响应，
    省略时返回完整正文，提供时由调用方流式读取。
    """
    # 代理测试 10 秒，元数据 20 秒，下载在 30 秒内拿到最终响应头。
    # 大包传输期间仍有 HTTPX 单次读取超时，不因文件大或用户限速而截断。
    deadline = monotonic() + timeout.read if timeout.read is not None else None

    def remaining() -> float:
        if check_cancel is not None:
            check_cancel()
        if deadline is None:
            return float("inf")
        seconds = deadline - monotonic()
        if seconds <= 0:
            raise httpx.ReadTimeout("更新请求超时")
        return seconds

    guard = RequestGuard(remaining)
    socks_errors: tuple[type[Exception], ...] = ()
    try:
        configured = httpx.Proxy(proxy) if proxy else None
        if configured and configured.url.scheme in ("socks5", "socks5h"):
            # RFC 1929 为用户名和密码分别保留一个长度字节。使用 HTTPX
            # 解码后实际交给 SOCKS 的字节，避免握手阶段才因长度溢出失败。
            if any(len(value) > 255 for value in configured.raw_auth or ()):
                raise _ProxySetupError("SOCKS5 代理的用户名和密码各不能超过 255 字节")
            # httpcore 会直接抛出 socksio 的协议错误。直连和 HTTP 代理无需此依赖。
            try:
                from socksio import SOCKSError
            except ImportError:
                raise _ProxySetupError("缺少 SOCKS5 代理支持") from None
            socks_errors = (SOCKSError,)
        # httpx 的显式代理会单独挂载传输，并优先于 transport 处理所有 URL。
        client = httpx.AsyncClient(
            timeout=timeout,
            headers={"User-Agent": "MangaProof", "Accept": accept},
            follow_redirects=True,
            event_hooks={"response": [guard.check_response]},
            trust_env=False,
            proxy=configured if transport is None else None,
            transport=InjectedTransport(transport) if transport is not None else None,
        )
    except (ValueError, httpx.InvalidURL):
        if not proxy:
            raise
        raise _ProxySetupError("代理地址格式不正确") from None

    async def transfer() -> httpx.Response:
        nonlocal deadline
        extensions = {"trace": guard.trace} if transport is None else None
        async with client.stream(method, url, headers=headers, extensions=extensions) as response:
            remaining()
            if consume is None:
                await response.aread()
            else:
                deadline = None
                await consume(response)
            return response

    async def request() -> httpx.Response:
        async with client:
            return await guard.run(transfer)

    # httpx 的 INFO 日志含完整 URL，httpcore 的 DEBUG 日志含重定向响应头。
    # 同步调用结束后移除自己的过滤器，不改宿主日志级别。并发时任一
    # 过滤器都只依据当前调用上下文判断，不受其他线程退出的先后顺序影响。
    def allow_other_requests(record: logging.LogRecord) -> bool:
        return not _request_active.get()

    with ExitStack() as stack:
        stack.callback(_request_active.reset, _request_active.set(True))
        for name in ("httpx", "httpcore.http11", "httpcore.http2", "httpcore.proxy",
                     "httpcore.socks", "httpcore.connection"):
            logger = logging.getLogger(name)
            logger.addFilter(allow_other_requests)
            stack.callback(logger.removeFilter, allow_other_requests)
        try:
            with asyncio.Runner(loop_factory=HttpLoop) as runner:
                return runner.run(request())
        except socks_errors:
            raise _ProxySetupError("SOCKS5 代理握手失败") from None


def failure_detail(exc: Exception) -> str:
    """保留状态码或错误类别，避免原始异常携带 URL、请求头或响应体。"""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, _ProxySetupError):
        return str(exc)
    if isinstance(exc, httpx.ProxyError):
        return "代理配置或连接失败（ProxyError）"
    return type(exc).__name__
