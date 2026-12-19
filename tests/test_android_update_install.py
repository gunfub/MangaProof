# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""Android「安装更新」交给系统安装器（需求 §65，决策 A1 / B2 / C / D）。

与桌面的区别（本文件就是守这两条的）：

- **不使用独立安装器**：`prepare_invocation` / `launch` 一次都不许被调用；
- **不退出主程序**：系统安装界面会覆盖上来，安装时由系统结束本进程
  （`QDesktopServices.openUrl` 只能回报"是否成功发起"，拿不到安装结果）。

离屏显示主窗口，从「检查更新」菜单发出安装信号。替换下载对话框、系统调用、
消息框和桌面安装器，验证各平台退出行为，不联网、不启动外部进程。
"""

from __future__ import annotations

import shutil
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from PySide6.QtCore import QObject, Signal
from PySide6.QtTest import QTest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

from mangaproof.config.settings import SettingsManager  # noqa: E402
from mangaproof.review import persistence  # noqa: E402
from mangaproof.review.state import FAILED  # noqa: E402
from mangaproof.ui import main_window as mw  # noqa: E402
from mangaproof.ui.preloader import PreloadWorker
from mangaproof.update import installer  # noqa: E402
from mangaproof.update.errors import InstallerError  # noqa: E402

pytestmark = pytest.mark.usefixtures("_no_real_handoff")


@pytest.fixture(scope="module")
def qapp():
    """复用仓库既有约定：离屏 QApplication（QApplication 全局唯一）。"""
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


class _BoxStub:
    """接住所有弹窗：模态框在无头测试里会卡住，这里只记录。"""

    criticals: list[tuple[str, str]] = []
    informations: list[tuple[str, str]] = []
    warnings: list[tuple[str, str]] = []

    @classmethod
    def reset(cls) -> None:
        cls.criticals = []
        cls.informations = []
        cls.warnings = []

    @staticmethod
    def warning(parent, title, text, *args, **kwargs):
        _BoxStub.warnings.append((str(title), str(text)))

    @staticmethod
    def critical(parent, title, text, *args, **kwargs):  # noqa: ARG004
        _BoxStub.criticals.append((str(title), str(text)))

    @staticmethod
    def information(parent, title, text, *args, **kwargs):  # noqa: ARG004
        _BoxStub.informations.append((str(title), str(text)))


@pytest.fixture(autouse=True)
def _no_real_handoff(monkeypatch):
    """默认把所有"真的会碰系统"的出口换掉（需要时用例自行覆盖）。"""
    monkeypatch.setattr(mw, "QMessageBox", _BoxStub)
    _BoxStub.reset()
    yield
    _BoxStub.reset()


@pytest.fixture(autouse=True)
def opened_urls(monkeypatch):
    """捕获 `QDesktopServices.openUrl` 收到的 URL；默认返回 True（发起成功）。"""
    from PySide6.QtGui import QDesktopServices

    seen: list[str] = []
    result = {"ok": True}

    def _fake(url):
        seen.append(url.toString())
        return result["ok"]

    monkeypatch.setattr(QDesktopServices, "openUrl", staticmethod(_fake))
    return SimpleNamespace(urls=seen, result=result)


@pytest.fixture(autouse=True)
def installer_calls(monkeypatch):
    """桌面安装器入口的调用记录（安卓分支必须一次都不碰）。"""
    calls: list[str] = []

    def _prepare(**kwargs):
        calls.append("prepare_invocation")
        return SimpleNamespace(token="tok", **kwargs)

    def _launch(invocation):
        calls.append("launch")
        return 0

    monkeypatch.setattr(installer, "prepare_invocation", _prepare)
    monkeypatch.setattr(installer, "launch", _launch)
    return calls


@pytest.fixture()
def window(qapp, tmp_path):
    manager = SettingsManager(tmp_path / "settings.json")
    manager.save()
    win = mw.MainWindow(manager)
    win.show()
    qapp.processEvents()
    yield win
    win.close()
    qapp.processEvents()


def _request_install(window, payload):
    """使用真实菜单和安装信号，跳过联网检查和下载。"""
    class DownloadedDialog(QObject):
        settings_committed = Signal()
        install_requested = Signal(object)

        def __init__(self, settings, parent, **kwargs):
            super().__init__(parent)

        def exec(self):
            self.install_requested.emit(payload)

    about = next(a.menu() for a in window.menuBar().actions() if a.text() == "关于")
    update = next(a for a in about.actions() if a.text() == "检查更新…")
    with patch.object(mw, "UpdateDialog", DownloadedDialog):
        update.trigger()


def _open_and_edit(window, tmp_path):
    psd = tmp_path / "001.psd"
    shutil.copy2(ROOT / "tests/data/chapter01/001.psd", psd)
    window.open_single(psd)
    deadline = time.monotonic() + 60
    while window.viewer.document is None and time.monotonic() < deadline:
        QTest.qWait(20)
    assert window.viewer.document is not None, "打开单文件任务超时"
    window.mark_fail()
    assert window.save_label.text() == "未保存"
    return persistence.progress_path_for_single(psd)


def _as_android(monkeypatch, value: bool) -> None:
    """切平台判定：`_start_update_installer` 读的是 main_window 里的这个名字。"""
    monkeypatch.setattr(mw, "is_android_strict", lambda: value)


def _apk(tmp_path: Path) -> Path:
    package = tmp_path / "MangaProof-1.1.14.alpha-android-aarch64.apk"
    package.write_bytes(b"fake apk bytes")
    return package


# --------------------------------------------------------------------------- #
# Android 分支
# --------------------------------------------------------------------------- #


def test_android_hands_the_apk_to_the_system_installer(
    window, tmp_path, monkeypatch, opened_urls, installer_calls
):
    """把 APK 的 file:// URL 交给系统；不允许走独立安装器。"""
    _as_android(monkeypatch, True)
    package = _apk(tmp_path)

    _request_install(window, (package, "a" * 64))

    assert opened_urls.urls == [package.as_uri()], "必须把已下载的 APK 交给系统"
    assert installer_calls == [], "安卓不使用独立安装器（需求 §65）"
    assert _BoxStub.criticals == []


def test_android_does_not_exit_the_main_window(
    qapp, window, tmp_path, monkeypatch, opened_urls, installer_calls
):
    """与桌面相反：安卓**不退出主程序**（决策 C）。

    桌面是"启动安装器 → 确认拉起 → 主程序退出"；安卓交给系统后仍然留在原处，
    由系统在安装时结束本进程。这里给事件循环一次机会，确认 close 没有被排进去。
    """
    _as_android(monkeypatch, True)
    _request_install(window, (_apk(tmp_path), "a" * 64))
    qapp.processEvents()
    assert window.isVisible(), "安卓不该主动关闭主程序"


def test_desktop_still_exits_after_launching_the_installer(
    qapp, window, tmp_path, monkeypatch, opened_urls, installer_calls
):
    """反向守护：桌面路径不许被安卓分支改坏（仍要拉起安装器并退出）。"""
    _as_android(monkeypatch, False)
    _request_install(window, (_apk(tmp_path), "a" * 64))
    qapp.processEvents()

    assert installer_calls == ["prepare_invocation", "launch"]
    assert opened_urls.urls == [], "桌面不走系统安装器"
    assert not window.isVisible(), "桌面拉起成功后必须退出主程序（需求 §46）"


def test_desktop_requires_saved_task_before_launch(
    qapp, window, tmp_path, monkeypatch, installer_calls
):
    _as_android(monkeypatch, False)
    progress = _open_and_edit(window, tmp_path)
    task = window.task
    payload = (_apk(tmp_path), "a" * 64)
    with patch.object(persistence, "save_task", side_effect=OSError("磁盘空间不足")):
        _request_install(window, payload)
        qapp.processEvents()
    assert window.isVisible() and window.task is task
    assert "launch" not in installer_calls
    assert len(_BoxStub.warnings) == 1 and "磁盘空间不足" in _BoxStub.warnings[0][1]

    observed = []

    def launch(invocation):
        saved = persistence.load_task(progress)
        observed.append((
            window.isVisible(), saved.status_of(task.current_file, task.current_layer),
            invocation.package, invocation.sha256,
        ))
        return 123

    with patch.object(installer, "launch", launch), patch.object(
        persistence, "save_task", wraps=persistence.save_task
    ) as save:
        _request_install(window, payload)
        qapp.processEvents()
        save.assert_called_once()
    assert observed == [(True, FAILED, *payload)]
    assert not window.isVisible()


def test_desktop_warns_of_settings_failure_before_launch_and_still_exits(
    qapp, window, tmp_path, monkeypatch, installer_calls,
):
    _as_android(monkeypatch, False)
    progress = _open_and_edit(window, tmp_path)
    task = window.task
    observed = []

    def launch(invocation):
        observed.append(list(_BoxStub.warnings))
        return 123

    with patch.object(installer, "launch", launch), patch.object(
        Path, "replace", side_effect=PermissionError("read only")
    ):
        _request_install(window, (_apk(tmp_path), "a" * 64))
        qapp.processEvents()
    assert len(observed) == 1 and len(observed[0]) == 1
    assert "设置" in observed[0][0][0] and "任务保存失败" not in observed[0][0][1]
    assert persistence.load_task(progress).status_of(task.current_file, task.current_layer) == FAILED
    assert not window.isVisible()


def test_desktop_launch_failure_preserves_task_and_cancels_install(
    qapp, window, tmp_path, monkeypatch, installer_calls
):
    _as_android(monkeypatch, False)
    _open_and_edit(window, tmp_path)
    task = window.task
    with patch.object(installer, "launch", side_effect=InstallerError("授权已取消")):
        _request_install(window, (_apk(tmp_path), "a" * 64))
        qapp.processEvents()
    assert window.isVisible() and window.task is task
    assert _BoxStub.criticals == [("更新失败", "授权已取消")]
    # 安装器失败时此前已停止预加载。再打开一份未缓存的 PSD，验证可继续工作。
    another = tmp_path / "002.psd"
    shutil.copy2(tmp_path / "001.psd", another)
    window.open_single(another)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if window.viewer.document is not None and window.viewer.document.path == another:
            break
        QTest.qWait(20)
    assert window.viewer.document is not None and window.viewer.document.path == another
    assert window.close()
    assert installer_calls == ["prepare_invocation"], "普通退出不应重试失败的安装"


def test_desktop_waits_for_preloader_before_launch_and_can_retry(
    qapp, window, tmp_path, monkeypatch, installer_calls
):
    _as_android(monkeypatch, False)
    payload = (_apk(tmp_path), "a" * 64)
    with patch.object(PreloadWorker, "wait", return_value=False):
        _request_install(window, payload)
        qapp.processEvents()
    assert installer_calls == []
    assert window.isVisible()
    assert len(_BoxStub.warnings) == 1 and "预加载" in _BoxStub.warnings[0][1]
    _open_and_edit(window, tmp_path)
    _request_install(window, payload)
    qapp.processEvents()
    assert installer_calls == ["prepare_invocation", "launch"]
    assert not window.isVisible()


def test_android_missing_package_is_reported_not_opened(
    window, tmp_path, monkeypatch, opened_urls
):
    """APK 不见了：如实报错，不发 Intent（否则系统只会报一个看不懂的错）。"""
    _as_android(monkeypatch, True)
    missing = tmp_path / "not-there.apk"

    _request_install(window, (missing, ""))

    assert opened_urls.urls == []
    assert len(_BoxStub.criticals) == 1
    assert "更新包不存在" in _BoxStub.criticals[0][1]


def test_android_openurl_failure_tells_the_user_what_to_do(
    window, tmp_path, monkeypatch, opened_urls
):
    """调起失败（最常见原因：没授"安装未知应用"）必须说清怎么办。"""
    _as_android(monkeypatch, True)
    opened_urls.result["ok"] = False

    _request_install(window, (_apk(tmp_path), ""))

    assert len(opened_urls.urls) == 1
    assert len(_BoxStub.criticals) == 1
    _title, text = _BoxStub.criticals[0]
    assert "安装未知应用" in text, "要给出可操作的下一步"
    assert "文件管理器" in text, "要给出手动安装的退路"


def test_payload_may_be_a_bare_path(window, tmp_path, monkeypatch, opened_urls):
    """载荷容错：历史/异常情况下可能只传了路径（无元组）。"""
    _as_android(monkeypatch, True)
    package = _apk(tmp_path)

    _request_install(window, package)

    assert opened_urls.urls == [package.as_uri()]
