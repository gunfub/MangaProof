# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""更新后台线程（worker）的单测：GitHub Token 透传与提示行信号。

所有网络函数均用替身。线程分工的用例实际启动 QThread，其余以同步信号检查结果。

三条 2026-10-20 的约定，各有用例守着：

1. 下载线程把 ``DownloadPlan.notes`` 逐条通过 ``notice`` 信号发出
   （界面把它显示在提示行里，而不是塞进每 100ms 重写一次的状态正文）；
2. GitHub Token 从对话框 → 检查线程 → ``sources.github_plan()`` 一路透传
   （检查阶段的大小探测与下载阶段是同一个请求，token 必须一致）；
3. 大小探测失败不影响"有没有新版本"的结论，但失败原因要进 ``CheckOutcome.notice``
   （否则用户只看到"大小获取失败"，不知道是 Token 坏了还是 IP 被限流）。
"""

from __future__ import annotations

import hashlib
import sys
import threading
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

from mangaproof import __version__  # noqa: E402
from mangaproof.ui import update_worker  # noqa: E402
from mangaproof.update import detector, sources  # noqa: E402
from mangaproof.update.errors import NetworkError  # noqa: E402
from mangaproof.update.models import DownloadPlan, ReleaseInfo  # noqa: E402
from mangaproof.update.version import AppVersion  # noqa: E402

TARGET = detector.target_for("linux", "x64") if detector.target_for("linux", "x64") else None
NEW_RELEASE = ReleaseInfo(version=AppVersion.parse("9.9.9"), version_name="v9.9.9")


@pytest.fixture(scope="module")
def qapp():
    """QThread 是 QObject，构造时要求有 QApplication（离屏即可，不 exec）。"""
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


def _plan(**kw) -> DownloadPlan:
    base = dict(filename="MangaProof-x.zip", url="https://example/x.zip", source="github")
    base.update(kw)
    return DownloadPlan(**base)


# --- 下载线程：notes → notice ------------------------------------------------

@pytest.fixture
def offline_download(monkeypatch):
    """只替换 HTTP 传输，让线程真实执行写入、摘要计算和改名。"""
    body = b"downloaded"
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=body))
    monkeypatch.setattr(
        httpx.AsyncHTTPTransport, "handle_async_request", staticmethod(transport.handle_async_request),
    )
    return body


@pytest.mark.parametrize("provided", [True, False])
def test_download_hashes_before_reporting_success(
    qapp, monkeypatch, tmp_path, offline_download, provided,
):
    from mangaproof_shared import checksum

    expected = hashlib.sha256(offline_download).hexdigest()
    plan = _plan(sha256=f"sha256:{expected.upper()}" if provided else None)
    path = tmp_path / plan.filename
    monkeypatch.setattr(update_worker.sources, "build_plan", lambda **kw: plan)
    calls = []
    original = checksum.file_sha256

    def digest(package):
        calls.append((package, threading.get_ident()))
        return original(package)

    monkeypatch.setattr(checksum, "file_sha256", digest)
    worker = update_worker.UpdateDownloadWorker(
        branch="stable", source="github", release=NEW_RELEASE,
        target=TARGET, dest_dir=tmp_path,
    )
    done = []
    worker.succeeded.connect(done.append)
    worker.start()
    assert worker.wait(3000)
    qapp.processEvents()
    assert done == [path] and path.read_bytes() == offline_download
    assert worker.sha256 == expected
    assert [item[0] for item in calls] == [tmp_path / f"{path.name}.part"]
    assert calls[0][1] != threading.get_ident()


def test_cancelled_check_does_not_probe_or_deliver(qapp, monkeypatch):
    events = []
    worker = update_worker.UpdateCheckWorker(branch="stable", source="github")

    def check(**kwargs):
        worker.request_cancel()
        return NEW_RELEASE, __version__

    monkeypatch.setattr(update_worker, "check_update", check)
    monkeypatch.setattr(sources, "github_plan", lambda **kw: events.append("probe") or _plan())
    worker.succeeded.connect(events.append)
    worker.run()
    assert events == []


def test_manually_detached_worker_no_longer_updates_parent(qapp):
    from PySide6.QtWidgets import QLabel

    parent = QLabel()
    worker = update_worker.UpdateCheckWorker(branch="stable", parent=parent)
    worker.progress.connect(parent.setText)
    worker.progress.emit("before")
    worker.disown()
    worker.progress.emit("after")
    assert worker.parent() is None and parent.text() == "before"


@pytest.mark.parametrize("stop", ["missing", "cancel"])
@pytest.mark.parametrize("provided", [True, False])
def test_hash_error_or_cancellation_never_announces_success(
    qapp, monkeypatch, tmp_path, offline_download, stop, provided,
):
    from mangaproof_shared import checksum
    from mangaproof.update.downloader import DownloadCancelled

    worker = update_worker.UpdateDownloadWorker(
        branch="stable", source="github", release=NEW_RELEASE,
        target=TARGET, dest_dir=tmp_path,
    )
    done, errors = [], []
    worker.succeeded.connect(done.append)
    worker.failed.connect(errors.append)
    expected = hashlib.sha256(offline_download).hexdigest()
    plan = _plan(filename="gone.zip", sha256=expected if provided else None)
    path = tmp_path / plan.filename
    path.write_bytes(b"old")
    monkeypatch.setattr(update_worker.sources, "build_plan", lambda **kw: plan)

    def stop_during_hash(package):
        if stop == "missing":
            raise FileNotFoundError(package.name)
        worker.request_cancel()
        return expected

    monkeypatch.setattr(checksum, "file_sha256", stop_during_hash)
    worker.run()
    assert not done and not worker.sha256
    error, = errors
    if stop == "missing":
        assert "gone.zip" in str(error)
    else:
        assert isinstance(error, DownloadCancelled)
    assert path.read_bytes() == b"old"
    assert not (tmp_path / f"{path.name}.part").exists()


def test_cancellation_after_replace_keeps_the_committed_result(
    qapp, monkeypatch, tmp_path, offline_download,
):
    plan = _plan()
    path = tmp_path / plan.filename
    path.write_bytes(b"old")
    monkeypatch.setattr(update_worker.sources, "build_plan", lambda **kw: plan)
    worker = update_worker.UpdateDownloadWorker(
        branch="stable", source="github", release=NEW_RELEASE,
        target=TARGET, dest_dir=tmp_path,
    )
    replace = Path.replace

    def replace_then_cancel(part, final):
        result = replace(part, final)
        worker.request_cancel()
        return result

    done, failed = [], []
    worker.succeeded.connect(done.append)
    worker.failed.connect(failed.append)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", replace_then_cancel)
        worker.run()
    assert done == [path] and not failed
    assert path.read_bytes() == offline_download
    assert worker.sha256 == hashlib.sha256(offline_download).hexdigest()


def test_download_worker_emits_plan_notes_as_notice(
    qapp, monkeypatch, tmp_path, offline_download,
):
    plan = _plan(notes=["GitHub Token 无效，已自动改用匿名请求", "GitHub 未提供 digest"])
    monkeypatch.setattr(update_worker.sources, "build_plan", lambda **kw: plan)
    landed = tmp_path / plan.filename

    worker = update_worker.UpdateDownloadWorker(
        branch="stable", source="github", release=NEW_RELEASE,
        target=TARGET, dest_dir=tmp_path,
    )
    notices: list[str] = []
    done: list[object] = []
    worker.notice.connect(notices.append)
    worker.succeeded.connect(done.append)

    worker.run()

    assert notices == plan.notes, "提示要逐条发出，顺序与 notes 一致"
    assert done == [landed]
    assert not worker.isRunning()


def test_download_worker_passes_github_token_to_build_plan(
    qapp, monkeypatch, tmp_path, offline_download,
):
    captured: dict = {}
    plan = _plan()

    def fake_build_plan(**kw):
        captured.update(kw)
        return plan

    monkeypatch.setattr(update_worker.sources, "build_plan", fake_build_plan)

    worker = update_worker.UpdateDownloadWorker(
        branch="beta", source="github", release=NEW_RELEASE, target=TARGET,
        dest_dir=tmp_path, proxy="http://127.0.0.1:1", github_token="ghp_worker",
    )
    worker.run()

    assert captured["token"] == "ghp_worker"
    assert captured["source"] == "github"
    assert captured["proxy"] == "http://127.0.0.1:1"


def test_download_worker_emits_no_notice_when_plan_is_clean(
    qapp, monkeypatch, tmp_path, offline_download,
):
    monkeypatch.setattr(update_worker.sources, "build_plan", lambda **kw: _plan())

    worker = update_worker.UpdateDownloadWorker(
        branch="stable", source="r2", release=NEW_RELEASE, target=TARGET, dest_dir=tmp_path,
    )
    notices: list[str] = []
    worker.notice.connect(notices.append)
    worker.run()
    assert notices == []


# --- 检查线程：大小探测带 token ----------------------------------------------

def test_check_worker_probe_carries_github_token(qapp, monkeypatch):
    monkeypatch.setattr(
        update_worker, "check_update", lambda **kw: (NEW_RELEASE, __version__)
    )
    captured: dict = {}

    def fake_plan(**kw):
        captured.update(kw)
        return _plan(filesize=123456, notes=["GitHub Token 已回退匿名"])

    monkeypatch.setattr(update_worker.sources, "github_plan", fake_plan)

    worker = update_worker.UpdateCheckWorker(
        branch="stable", source="github", github_token="ghp_check",
    )
    outcomes: list[object] = []
    worker.succeeded.connect(outcomes.append)

    worker.run()

    outcome = outcomes[0]
    assert captured["token"] == "ghp_check", "检查阶段的大小探测必须带同一个 token"
    assert outcome.filesize == 123456
    assert outcome.notice == "GitHub Token 已回退匿名"


def test_check_worker_probe_without_token_is_anonymous(qapp, monkeypatch):
    monkeypatch.setattr(
        update_worker, "check_update", lambda **kw: (NEW_RELEASE, __version__)
    )
    captured: dict = {}

    def fake_plan(**kw):
        captured.update(kw)
        return _plan(filesize=1)

    monkeypatch.setattr(update_worker.sources, "github_plan", fake_plan)
    worker = update_worker.UpdateCheckWorker(branch="stable", source="github")
    worker.succeeded.connect(lambda _o: None)
    worker.run()
    assert captured["token"] == ""


def test_check_worker_probe_failure_still_reports_new_version(qapp, monkeypatch):
    """探测失败不能把"发现新版本"这个结论吞掉，但原因必须给出来。"""
    monkeypatch.setattr(
        update_worker, "check_update", lambda **kw: (NEW_RELEASE, __version__)
    )

    def boom(**kw):
        raise NetworkError("查询 GitHub Release", sources.ANON_RATE_LIMIT_HINT)

    monkeypatch.setattr(update_worker.sources, "github_plan", boom)

    worker = update_worker.UpdateCheckWorker(branch="stable", source="github")
    outcomes: list[object] = []
    worker.succeeded.connect(outcomes.append)
    worker.run()

    outcome = outcomes[0]
    assert outcome.kind == "ok"
    assert outcome.result is not None and outcome.result.has_update
    assert outcome.size_note == "大小获取失败，将在下载时显示"
    assert "GitHub Token" in outcome.notice, "原因要指向可操作的那一项"


def test_check_worker_uses_platform_from_creation_thread(qapp, monkeypatch):
    """工作线程没有 UI 的上下文，仍需使用对话框创建时的目标。"""
    from mangaproof.utils.platform import PlatformFacts, use_platform

    calls = []

    def check(**kwargs):
        calls.append(kwargs["target"].key)
        return NEW_RELEASE, __version__

    monkeypatch.setattr(update_worker, "check_update", check)
    with use_platform(PlatformFacts("linux", "aarch64", qt_os_type="Android")):
        worker = update_worker.UpdateCheckWorker(branch="stable", source="mirrorchyan")
    with use_platform(PlatformFacts("linux", "amd64")):
        worker.run()
    assert calls == ["android-aarch64"]


@pytest.mark.parametrize("system, other_system", [("win32", "linux"), ("linux", "win32")])
def test_cache_worker_clears_only_platform_confirmed_at_creation(
    qapp, separate_update_caches, system, other_system,
):
    from mangaproof.update import cache
    from mangaproof.utils.platform import PlatformFacts, use_platform

    windows, xdg = separate_update_caches
    target, other = (windows, xdg) if system == "win32" else (xdg, windows)
    for root in (target, other):
        package = root / "MangaProof-update-package"
        package.mkdir()
        (package / "file").write_bytes(b"data")
    reports = []
    with use_platform(PlatformFacts(system, "amd64")):
        confirmed = [path for _, path in cache.cache_dirs()]
        assert all(path.parent in (windows, xdg) for path in confirmed)
        worker = update_worker.CacheClearWorker()
    worker.finished_with.connect(reports.append)
    with use_platform(PlatformFacts(other_system, "amd64")):
        worker.run()

    assert reports[0].ok
    assert [item.path for item in reports[0].results] == confirmed
    assert all(path.parent == target and not any(path.iterdir()) for path in confirmed)
    assert (other / "MangaProof-update-package" / "file").read_bytes() == b"data"
