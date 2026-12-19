# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""离线模拟握手及慢响应，实际经过 HTTPX、HTTP/1.1、更新线程和取消流程。"""

import asyncio
import json
import logging
from pathlib import Path
import subprocess
import sys
import threading
import time
from textwrap import dedent

import httpcore
import httpx
import pytest

from mangaproof.update import detector, http_client, sources
from mangaproof.update.downloader import DownloadCancelled, download_and_verify
from mangaproof.update.models import DownloadPlan, ReleaseInfo
from mangaproof.update.version import AppVersion

TARGET = detector.target_for("linux", "x64")
PROXY = "socks5://user:proxy-secret@proxy.invalid:1080"
URL = "https://package.invalid/signed-secret"


class Stalled(httpcore.AsyncNetworkStream):
    def __init__(self, phase):
        self.phase = phase
        self.started = threading.Event()
        self.closed = threading.Event()
        self.sent = []
        self.reads = 0

    async def stall(self):
        self.started.set()
        await asyncio.sleep(2)
        raise httpcore.ReadTimeout()

    async def start_tls(self, **kwargs):
        if self.phase == "tls":
            await self.stall()
        return self

    async def write(self, buffer, timeout=None):
        self.sent.append(buffer)
        if self.phase == "write":
            await self.stall()

    async def read(self, max_bytes, timeout=None):
        self.reads += 1
        if self.phase == "body" and self.reads == 1:
            return b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n"
        if self.phase in ("early", "body") and self.reads < 150:
            self.started.set()
            await asyncio.sleep(.01)
            return b"HTTP/1.1 103 Early Hints\r\n\r\n" if self.phase == "early" else b"x"
        await self.stall()

    async def aclose(self):
        self.closed.set()


def offline(monkeypatch, *streams):
    attempts = []

    async def connect(backend, host, port, **kwargs):
        attempts.append((host, port))
        return streams[len(attempts) - 1]

    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", connect)
    return attempts


@pytest.mark.parametrize("phase", ["read", "write"])
def test_socks_handshake_timeout_without_cancellation(monkeypatch, caplog, phase):
    caplog.set_level(logging.DEBUG)
    stream = Stalled(phase)
    attempts = offline(monkeypatch, stream)
    start = time.monotonic()
    ok, message = sources.probe_proxy(PROXY, timeout=.25)
    assert time.monotonic() - start < 1
    assert attempts == [("proxy.invalid", 1080)]
    assert stream.started.is_set() and stream.sent[0].startswith(b"\x05")
    assert stream.closed.is_set()
    assert not ok and "Timeout" in message and "proxy-secret" not in message + caplog.text


def _release():
    data = {"version_name": "v9.9.9", "url": URL}
    body = json.dumps({"code": 0, "data": data}).encode()
    return httpcore.AsyncMockStream([
        b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body,
    ])


@pytest.mark.parametrize("stage", [
    "proxy", "check", "size", "github", "manifest", "refresh", "redirect", "download",
])
def test_cancel_update_stops_real_worker(monkeypatch, caplog, tmp_path, stage):
    from PySide6.QtCore import QObject
    from PySide6.QtWidgets import QApplication

    from mangaproof.ui.update_jobs import UpdateJobs
    from mangaproof.ui.update_worker import ProxyTestWorker, UpdateCheckWorker, UpdateDownloadWorker

    app = QApplication.instance() or QApplication([])
    caplog.set_level(logging.DEBUG)
    before = []
    if stage in ("size", "github", "download", "redirect"):
        before.append(_release())
    if stage == "redirect":
        before.append(httpcore.AsyncMockStream([
            b"HTTP/1.1 302 Found\r\nLocation: https://cdn.invalid/new-secret\r\n"
            b"Content-Length: 0\r\n\r\n",
        ]))
    phase = {"check": "tls", "refresh": "early", "download": "body"}.get(stage, "read")
    stream = Stalled(phase)
    attempts = offline(monkeypatch, *before, stream)
    monkeypatch.setattr(detector, "current_target", lambda platform: TARGET)
    if stage == "proxy":
        worker = ProxyTestWorker(proxy=PROXY)
    elif stage in ("check", "size", "github"):
        worker = UpdateCheckWorker(
            branch="stable", source="github" if stage == "github" else "r2",
            proxy=PROXY, github_token="token-secret",
        )
    else:
        worker = UpdateDownloadWorker(
            branch="stable", source="r2" if stage == "manifest" else "mirrorchyan",
            release=ReleaseInfo(version=AppVersion.parse("9.9.9"), version_name="v9.9.9"),
            target=TARGET, dest_dir=tmp_path, proxy=PROXY, cdk="cdk-secret",
        )

    previous = tmp_path / detector.artifact_name("9.9.9", TARGET)
    previous.write_bytes(b"previous")
    jobs, dialog = UpdateJobs(managed_by_window=True), QObject()
    events, errors = [], []
    download = isinstance(worker, UpdateDownloadWorker)
    if download:
        worker.failed.connect(errors.append)
    jobs.start(
        dialog, worker, success=lambda *args: events.append(args), failure=events.append,
        writes_files=download,
    )
    try:
        assert stream.started.wait(2)
        if stage == "download":
            assert (tmp_path / f"{previous.name}.part").exists()
        assert jobs.cancel_and_wait(500)
    finally:
        assert jobs.cancel_and_wait(3000)
        app.processEvents()
    assert not events and not jobs.files_busy and stream.closed.is_set()
    assert len(attempts) == len(before) + 1
    if stage in ("proxy", "size", "github", "manifest"):
        assert attempts[-1] == ("proxy.invalid", 1080)
        assert stream.sent[0].startswith(b"\x05")
    if stage == "redirect":
        assert attempts[-1] == ("cdn.invalid", 443)
    if download:
        assert len(errors) == 1 and isinstance(errors[0], DownloadCancelled)
    assert list(tmp_path.iterdir()) == [previous] and previous.read_bytes() == b"previous"
    for secret in ("proxy-secret", "signed-secret", "new-secret", "cdk-secret", "token-secret"):
        assert secret not in caplog.text


def test_redirect_body_cannot_extend_deadline(monkeypatch):
    """即使注入的同步流一直有数据，也不能在重定向内部绕过时限。"""
    reads, lifecycle, requests = [], [], []
    monkeypatch.setattr(http_client, "monotonic", lambda: len(reads))

    class RedirectBody(httpx.SyncByteStream):
        def __iter__(self):
            for i in range(100):
                reads.append(i)
                yield b"x"

        def close(self):
            lifecycle.append("body")

    class SyncTransport(httpx.BaseTransport):
        def __enter__(self):
            lifecycle.append("enter")
            return self

        def handle_request(self, request):
            requests.append(request)
            return httpx.Response(302, headers={"Location": URL}, stream=RedirectBody())

        def close(self):
            lifecycle.append("transport")

    ok, message = sources.probe_proxy(PROXY, timeout=3, transport=SyncTransport())
    assert not ok and "Timeout" in message
    assert len(requests) == 1 and len(reads) == 3
    assert lifecycle == ["enter", "body", "transport"]


def test_download_small_chunks_checked_before_buffer_is_full(tmp_path):
    reads = []

    def chunks():
        for i in range(100):
            reads.append(i)
            yield b"x"

    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=chunks()))
    with pytest.raises(DownloadCancelled):
        download_and_verify(
            DownloadPlan(filename="pkg", url=URL), tmp_path, transport=transport,
            cancel=lambda: len(reads) >= 2,
        )
    assert len(reads) == 2 and not list(tmp_path.iterdir())


def test_active_large_download_not_limited_by_header_deadline(tmp_path, monkeypatch):
    now = 0
    monkeypatch.setattr(http_client, "monotonic", lambda: now)

    async def chunks():
        nonlocal now
        for _ in range(6):
            now += 15
            yield b"x"

    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=chunks()))
    package = download_and_verify(DownloadPlan(filename="pkg", url=URL), tmp_path, transport=transport)
    assert now == 90 and package.read_bytes() == b"x" * 6


def test_stalled_dns_does_not_delay_quit():
    program = dedent("""
        import socket
        import threading
        from PySide6.QtCore import QCoreApplication, QDeadlineTimer, QObject, QTimer
        from mangaproof.ui.update_jobs import UpdateJobs
        from mangaproof.ui.update_worker import ProxyTestWorker

        started = threading.Event()
        def lookup(*args, **kwargs):
            started.set()
            threading.Event().wait(12)
            raise OSError("offline")
        socket.getaddrinfo = lookup
        app = QCoreApplication([])
        jobs = UpdateJobs(managed_by_window=True)
        dialog, worker = QObject(), ProxyTestWorker(proxy="socks5://offline.invalid:1080")
        events = []
        jobs.start(dialog, worker, success=lambda *args: events.append(args))
        assert started.wait(2)
        app.aboutToQuit.connect(lambda: jobs.stop_on_exit(QDeadlineTimer(750)))
        QTimer.singleShot(0, app.quit)
        assert app.exec() == 0
        assert jobs.cancel_and_wait(0) and not events
    """)
    result = subprocess.run(
        [sys.executable, "-c", program], cwd=Path(__file__).resolve().parents[1],
        capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == 0, result.stderr
    assert "QThread: Destroyed" not in result.stderr
