# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""真实 HTTPX 和 HTTP/1.1 解析器，底层字节流完全离线。"""

import asyncio
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from textwrap import dedent

import anyio
import pytest

from mangaproof.poprako.client import PoprakoClient, probe_connection
from mangaproof.poprako.operation import OperationStopped, operation


class SlowStream:
    def __init__(self, phase):
        self.phase = phase
        self.started = threading.Event()
        self.closed = threading.Event()
        self.reads = 0

    def extra(self, key, default=None):
        return default

    async def send(self, item):
        if self.phase == "write":
            self.started.set()
            await asyncio.sleep(2)

    async def receive(self, max_bytes):
        await asyncio.sleep(0.01)
        self.started.set()
        self.reads += 1
        if self.reads > 80:
            return b""
        if self.phase == "headers":
            return b"H" if self.reads == 1 else b"T"
        if self.phase == "early":
            return b"HTTP/1.1 103 Early Hints\r\n\r\n"
        if self.reads == 1:
            return b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n"
        return b" "

    async def aclose(self):
        self.closed.set()


def slow_transport(monkeypatch, phase):
    stream = SlowStream(phase)

    async def connect(**kwargs):
        if phase == "connect":
            stream.started.set()
            await asyncio.sleep(2)
        return stream

    monkeypatch.setattr(anyio, "connect_tcp", connect)
    return stream


@pytest.mark.parametrize("phase", ["connect", "write", "headers", "early", "body"])
def test_deadline_interrupts_http_even_without_complete_headers(monkeypatch, phase):
    stream = slow_transport(monkeypatch, phase)
    with PoprakoClient("http://offline.test", max_retries=0) as client:
        start = time.monotonic()
        with operation(seconds=0.12), pytest.raises(OperationStopped, match="超时"):
            client.me()
        assert time.monotonic() - start < 0.6
    assert stream.started.is_set() and stream.reads < 80
    if phase != "connect":
        assert stream.closed.is_set()


@pytest.mark.parametrize("phase", ["connect", "write", "headers", "early", "body"])
def test_interruption_while_in_transport_stops_worker(monkeypatch, phase):
    from PySide6.QtCore import QCoreApplication
    from PySide6.QtWidgets import QApplication

    from mangaproof.ui.poprako_worker import CallWorker

    app = QCoreApplication.instance() or QApplication([])
    stream = slow_transport(monkeypatch, phase)
    with PoprakoClient("http://offline.test", max_retries=0) as client:
        worker = CallWorker(client.me)
        worker.start()
        try:
            assert stream.started.wait(1)
            worker.requestInterruption()
            assert worker.wait(500)
        finally:
            assert worker.wait(3000)
            app.processEvents()
    if phase != "connect":
        assert stream.closed.is_set()


def test_probe_deadline_covers_early_hints(monkeypatch):
    from mangaproof.poprako import client

    stream = slow_transport(monkeypatch, "early")
    monkeypatch.setattr(client, "PROXY_TEST_URL", "http://offline.test/")
    ok, message, elapsed = probe_connection("", timeout=0.12)
    assert not ok and "超时" in message and elapsed < 600
    assert stream.closed.is_set() and 0 < stream.reads < 80


def test_pool_reused_between_worker_threads(monkeypatch):
    from PySide6.QtWidgets import QApplication

    from mangaproof.ui.poprako_worker import CallWorker

    app = QApplication.instance() or QApplication([])
    opens, users = [], []
    reader, peer = socket.socketpair()

    class Persistent(SlowStream):
        def extra(self, key, default=None):
            if key == anyio.abc.SocketAttribute.raw_socket:
                return reader
            return default

        async def receive(self, max_bytes):
            body = b'{"data":{"id":"ok"}}'
            return b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body

    async def connect(**kwargs):
        opens.append(Persistent("reused"))
        return opens[-1]

    monkeypatch.setattr(anyio, "connect_tcp", connect)
    with reader, peer, PoprakoClient("http://offline.test", max_retries=0) as client:
        for _ in range(2):
            worker = CallWorker(client.me)
            worker.succeeded.connect(users.append)
            worker.start()
            assert worker.wait(2000)
            app.processEvents()
        assert [user.id for user in users] == ["ok", "ok"]
        assert len(opens) == 1 and not opens[0].closed.is_set()
    assert opens[0].closed.is_set()


@pytest.mark.parametrize("stalled_override", [False, True])
def test_quit_during_continuous_early_hints_exits_process(stalled_override):
    """在独立应用实跑 aboutToQuit 和解释器收尾。字节流永远不送最终响应头。"""

    program = dedent("""
        import asyncio
        import sys
        import threading
        import anyio
        from PySide6.QtCore import QCoreApplication, QObject, QTimer
        from mangaproof.config.settings import Settings
        from mangaproof.poprako.account import PoprakoAccount
        from mangaproof.poprako.client import create_client
        from mangaproof.ui.poprako_jobs import PoprakoJobs
        from mangaproof.ui.poprako_worker import CallWorker

        started, stopped = threading.Event(), threading.Event()

        class Endless:
            def extra(self, key, default=None):
                return default
            async def send(self, item):
                pass
            async def receive(self, max_bytes):
                started.set()
                await asyncio.sleep(.01)
                return b'HTTP/1.1 103 Early Hints\\r\\n\\r\\n'
            async def aclose(self):
                stopped.set()

        async def connect(**kwargs):
            return Endless()

        anyio.connect_tcp = connect
        settings = Settings()
        settings.poprako.base_url = "http://offline.test"
        app = QCoreApplication([])
        jobs = PoprakoJobs.for_application()
        dialog = QObject()
        account = PoprakoAccount(settings, create_client)
        requests = jobs.open(dialog, account)
        def override():
            started.set()
            threading.Event().wait(20)
        blocked = sys.argv[1] == "True"
        worker = CallWorker(override if blocked else account.client.me)
        results = []
        requests.start(worker, results.append, results.append)
        assert started.wait(1)
        QTimer.singleShot(30, app.quit)
        assert app.exec() == 0
        assert (blocked or stopped.is_set()) and not results
        assert jobs.wait_for_close(0)
        assert not [t for t in threading.enumerate()
                    if t.name.startswith("Poprako-") and (not t.daemon or not blocked)]
    """)
    result = subprocess.run(
        [sys.executable, "-c", program, str(stalled_override)], cwd=Path(__file__).resolve().parents[1],
        capture_output=True, text=True, timeout=6,
    )
    assert result.returncode == 0, result.stderr
    assert "QThread: Destroyed" not in result.stderr


def test_blocked_os_lookup_does_not_delay_process_exit():
    """系统 DNS 查询可能晚于连接取消才返回，不能让解释器继续等待。"""

    program = dedent("""
        import socket
        import time
        from mangaproof.poprako.client import PoprakoClient
        from mangaproof.poprako.operation import operation, OperationStopped

        calls = []
        def lookup(*args, **kwargs):
            calls.append(1)
            time.sleep(12)
            raise OSError("offline")
        socket.getaddrinfo = lookup
        with PoprakoClient("http://offline.test") as client:
            try:
                with operation(seconds=.15):
                    client.me()
            except OperationStopped:
                pass
            else:
                raise AssertionError("未超时")
        assert calls == [1]
    """)
    result = subprocess.run(
        [sys.executable, "-c", program], cwd=Path(__file__).resolve().parents[1],
        capture_output=True, text=True, timeout=3,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("kind", ["tls", "socks"])
@pytest.mark.parametrize("stop", ["cancel", "deadline"])
def test_cancelled_handshake_releases_connection_before_retry(monkeypatch, kind, stop):
    """离线字节流确认 TLS ClientHello 或 SOCKS5 问候，故意不回握手包。"""
    from PySide6.QtWidgets import QApplication
    from anyio.streams.tls import TLSStream
    from mangaproof.ui.poprako_worker import CallWorker

    app = QApplication.instance() or QApplication([])
    attempts = []

    class Handshake(SlowStream):
        async def send(self, item):
            self.hello = item

        async def receive(self, max_bytes=65536):
            self.started.set()
            await asyncio.sleep(2)
            raise anyio.EndOfStream()

    class Retry(SlowStream):
        async def send(self, item):
            if item:
                self.request = item

        async def receive(self, max_bytes=65536):
            if self.request.startswith(b"\x05\x01\x00") and len(self.request) == 3:
                return b"\x05\x00"
            if self.request.startswith(b"\x05\x01\x00"):
                return b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x50"
            assert self.request.startswith(b"GET /users/me ")
            body = b'{"data":{"id":"retried"}}'
            return b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body

    async def connect(**kwargs):
        attempts.append(Handshake(kind) if not attempts else Retry(kind))
        return attempts[-1]

    monkeypatch.setattr(anyio, "connect_tcp", connect)
    proxy = "socks5://127.0.0.1:1080" if kind == "socks" else ""
    server = "http://127.0.0.1" if proxy else "https://127.0.0.1"
    with PoprakoClient(server, proxy=proxy, max_retries=0) as client:
        worker = CallWorker(client.me)
        if stop == "deadline":
            worker.timeout = .2
        worker.start()
        try:
            deadline = time.monotonic() + 1
            while not attempts and time.monotonic() < deadline:
                time.sleep(.005)
            assert attempts[0].started.wait(1)
            assert attempts[0].hello.startswith(b"\x05" if proxy else b"\x16")
        finally:
            if stop == "cancel":
                worker.requestInterruption()
            assert worker.wait(1000)
            app.processEvents()
        assert attempts[0].closed.is_set()

        async def connected(stream, **kwargs):
            # 首次使用真实 TLS 握手，重试时由离线服务模拟成功的 TLS 通道。
            assert kwargs["hostname"] == "127.0.0.1"
            return stream

        if not proxy:
            monkeypatch.setattr(TLSStream, "wrap", connected)
        assert client.me().id == "retried"
        assert len(attempts) == 2
    assert all(attempt.closed.is_set() for attempt in attempts)
