# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""主设置关闭后，键盘、画布和控制台消费已提交的设置。"""

import threading
import time
from dataclasses import replace
from unittest.mock import patch

import numpy as np
import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication, QMessageBox, QProgressDialog, QPushButton, QWidget

from mangaproof import console, preload
from mangaproof.camera.zoom import fit_zoom
from mangaproof.config.issue_schemes import IssueSchemeStore
from mangaproof.config.settings import Settings, SettingsManager
from mangaproof.config.settings_runtime import SettingsChanges, activate_scheme
from mangaproof.position_modes import POSITION_FAST, POSITION_VISUAL
from mangaproof.psd.layer_model import LayerInfo
from mangaproof.storage import picker
from mangaproof.ui import task_loader
from mangaproof.ui.main_window import MainWindow
from mangaproof.ui.preloader import PreloadDriver, PreloadWorker
from mangaproof.ui.settings_dialog import SettingsDialog
from mangaproof.ui.shortcuts import ShortcutManager
from mangaproof.ui.split_view import SplitLayout
from mangaproof.utils.platform import PlatformFacts, current_platform, use_platform
from tests.settings_ui import choose, save_settings, save_shortcuts
from tests.task_ui import StubDocument, open_stub, wait_for_document


def close_widget(widget):
    assert widget.close()
    widget.deleteLater()
    QApplication.sendPostedEvents(widget, QEvent.Type.DeferredDelete)


@pytest.mark.parametrize(("auto", "form", "camera"), [
    (True, "flash", "layer"),
    (True, "split", "layer"),
    (False, "flash", "keep"),
    (False, "split", "page"),
])
def test_settings_change_decisions(auto, form, camera):
    previous = Settings(compare_form="flash", position_mode=POSITION_FAST)
    current = replace(
        previous, auto_locate=auto, compare_form=form, position_mode=POSITION_VISUAL, ui_scale=0.9,
    )
    changes = SettingsChanges.between(previous, current, startup_ui_scale=0.75)
    assert changes.camera == camera
    assert changes.entered_split == (form == "split")
    assert changes.position_mode_changed and not changes.console_changed
    assert changes.restart_scale == (0.75, 0.9)
    assert SettingsChanges.between(previous, current, startup_ui_scale=None).restart_scale is None


def test_core_conflict_warns_without_discarding_valid_issue_scheme(tmp_path):
    app = QApplication.instance() or QApplication([])
    store = IssueSchemeStore(tmp_path / "schemes")
    store.create_scheme("校对", [{"name": "复核", "key": "9"}])
    settings = Settings(issue_scheme="校对")
    settings.keybindings["auto_box"] = "R"
    host = QWidget()
    manager = ShortcutManager(host)
    warnings, actions = [], []
    manager.warning.connect(lambda message, _timeout: warnings.append(message))
    manager.issue_requested.connect(actions.append)
    manager.activated("redraw_mode").connect(lambda: actions.append("红框"))
    manager.activated("auto_box").connect(lambda: actions.append("自动框选"))
    try:
        manager.apply(settings, activate_scheme(settings, store))
        host.show()
        host.activateWindow()
        app.processEvents()
        assert settings.issue_scheme == "校对"
        assert manager.issue_keys == {"复核": "9", "其它": ""}
        assert len(warnings) == 1 and "冲突" in warnings[0]
        QTest.keyClick(host, Qt.Key.Key_R)
        assert actions == []
        assert len(warnings) == 2 and all(
            "红框模式" in msg and "自动框选" in msg for msg in warnings
        )
        QTest.keyClick(host, Qt.Key.Key_9)
        settings.keybindings["auto_box"] = "A"
        manager.apply(settings, activate_scheme(settings, store))
        QTest.keyClick(host, Qt.Key.Key_R)
        QTest.keyClick(host, Qt.Key.Key_A)
        assert actions == ["复核", "红框", "自动框选"]
        assert len(warnings) == 2
    finally:
        close_widget(host)


@pytest.fixture
def window(tmp_path):
    app = QApplication.instance() or QApplication([])
    manager = SettingsManager(tmp_path / "settings.json")
    manager.settings.position_mode = POSITION_FAST
    win = MainWindow(manager)
    try:
        win.show()
        win.activateWindow()
        app.processEvents()
        yield win
    finally:
        close_widget(win)


def layer():
    return LayerInfo(
        id="a", name="图层", bounds=(100, 200, 500, 700), visible=True, layer_type="pixel",
    )


@pytest.mark.parametrize("key", [Qt.Key.Key_1, Qt.Key.Key_A])
def test_focused_ratio_combo_blocks_annotation_shortcuts(window, key):
    open_stub(window, StubDocument([layer()]))
    window.activateWindow()
    window.ratio_combo.setFocus()
    QApplication.processEvents()
    assert window.ratio_combo.hasFocus()
    window.statusBar().clearMessage()
    QTest.keyClick(window.ratio_combo, key)
    assert not window.viewer.any_issue_mode()
    assert "自动框选" not in window.statusBar().currentMessage()
    window.viewer.setFocus()
    QTest.keyClick(window.viewer, key)
    if key == Qt.Key.Key_1:
        assert window.viewer.pending_type == "居中"
    else:
        assert "自动框选" in window.statusBar().currentMessage()


def test_rebinding_open_keeps_one_action_and_updates_hints(window):
    with patch.object(picker, "pick_psd_file", return_value="") as pick:
        for key in ("F8", "F9"):
            save_shortcuts(window, open_psd=key)
            QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            assert not window.findChildren(SettingsDialog)
        QTest.keyClick(window, Qt.Key.Key_O, Qt.KeyboardModifier.ControlModifier)
        QTest.keyClick(window, Qt.Key.Key_F8)
        pick.assert_not_called()
        assert "F9" in window.action_open_psd.text()
        assert "F9" in window.viewer.empty_hint
        assert "F9" in window.viewer.split_empty_hint
        QTest.keyClick(window, Qt.Key.Key_F9)
        pick.assert_called_once()


def test_pending_annotation_uses_rebound_cancel_in_hint_and_on_canvas(window):
    open_stub(window, StubDocument([layer()]))
    window.activateWindow()
    QApplication.processEvents()
    QTest.keyClick(window.viewer, Qt.Key.Key_1)
    assert window.viewer.pending_type == "居中"
    save_shortcuts(window, cancel_operation="F10")
    assert "F10 取消" in window.issue_panel.hint_label.text()
    QTest.keyClick(window.viewer, Qt.Key.Key_Escape)
    assert window.viewer.pending_type == "居中"
    QTest.keyClick(window.viewer, Qt.Key.Key_F10)
    assert not window.viewer.any_issue_mode()


@pytest.mark.parametrize("auto", [True, False])
def test_split_and_visual_mode_wait_for_preload_before_using_pixels(window, auto):
    info = layer()
    window.settings.auto_locate = auto
    open_stub(window, StubDocument([info]))
    moved = []
    camera = window.viewer.camera
    window.viewer.camera_changed.connect(lambda: moved.append((camera.center_x, camera.center_y)))

    def edit(dialog):
        choose(dialog.pages["display"].position_combo, POSITION_VISUAL)
        choose(dialog.pages["compare"].compare_form_combo, "split")

    # 延迟后台像素提取，视口可以先切到半栏。自动定位关闭时直接适配整页。
    with patch.object(PreloadDriver, "submit") as submit, patch.object(info, "visual_bounds") as bounds:
        bounds.return_value = (10, 20, 60, 90)
        save_settings(window, edit)
        assert window.viewer.split_mode and not window.action_compare.isEnabled()
        bounds.assert_not_called()
        # 进度框非模态，继续改绑不应同步解析，也不应打断已请求的预热。
        save_shortcuts(window, open_psd="F9")
        bounds.assert_not_called()
        submit.assert_called_once()
        assert moved == ([] if auto else [(1000, 1500)])
        info.has_visual_bounds = lambda: True
        job = submit.call_args.args[0].job
        window.findChild(PreloadWorker).task_done.emit(job, True, None)
        QApplication.processEvents()
        assert window.viewer.layer_outline == (110, 220, 160, 290)
        assert moved == ([(135, 255)] if auto else [(1000, 1500)])


def test_fast_mode_replaces_visual_request_for_same_layer(window):
    open_stub(window, StubDocument([layer()]))
    moved = []
    window.viewer.camera_changed.connect(lambda: moved.append(window.viewer.camera.zoom))
    with patch.object(PreloadDriver, "submit") as submit:
        for mode in (POSITION_VISUAL, POSITION_FAST):
            save_settings(window, lambda d: choose(d.pages["display"].position_combo, mode))
        assert len(moved) == 1
        assert not any(d.isVisible() for d in window.findChildren(QProgressDialog))
        job = submit.call_args.args[0].job
        window.findChild(PreloadWorker).task_done.emit(job, True, None)
        QApplication.processEvents()
        assert len(moved) == 1


def test_hiding_outline_during_visual_preload_survives_cancel(window):
    info = layer()
    open_stub(window, StubDocument([info]))
    assert window.viewer.layer_outline == info.bounds
    with patch.object(PreloadDriver, "submit") as submit:
        save_settings(window, lambda d: choose(d.pages["display"].position_combo, POSITION_VISUAL))
        save_settings(window, lambda d: d.pages["display"].layer_outline_check.setChecked(False))
        assert window.viewer.layer_outline is None
        progress, = (d for d in window.findChildren(QProgressDialog) if d.isVisible())
        progress.findChild(QPushButton).click()
        assert "取消" in window.statusBar().currentMessage()
        assert window.viewer.layer_outline is None
        submit.assert_called_once()
        window.findChild(PreloadWorker).task_done.emit(submit.call_args.args[0].job, True, None)
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert window.viewer.layer_outline is None and not info.has_visual_bounds()


@pytest.mark.parametrize(("outcome", "auto"), [
    ("open", True), ("cancel", True), ("failure", True), ("cancel", False),
    ("cancel_both", True),
])
def test_visual_mode_replans_inflight_remote_page_on_worker(
    window, tmp_path, monkeypatch, outcome, auto,
):
    window.settings.auto_locate = auto
    folder = tmp_path / "chapter"
    folder.mkdir()
    for n in range(8):
        (folder / f"{n}.psd").touch()
    started, release = threading.Event(), threading.Event()
    pixel_threads = []

    def load_alpha(page):
        pixel_threads.append((page, threading.get_ident()))
        shape = (150, 350) if page == "0.psd" else (4, 6)
        return np.full(shape, 255, dtype=np.uint8)

    class Document(StubDocument):
        def __init__(self, path, **kwargs):
            super().__init__([layer()])
            self.path = path
            self.ready = path.name != "7.psd"
            self.layers[0].bounds_loader = lambda: load_alpha(path.name)

        def has_merged(self):
            return self.ready

        def prepare_merged(self):
            if not self.ready:
                started.set()
                if not release.wait(10):
                    raise TimeoutError("等待放行远页合成图")
                if outcome == "failure":
                    raise OSError("目标页合成图提取失败")
                self.ready = True

        def try_evict(self):
            return True

        def release(self):
            pass

    monkeypatch.setattr(task_loader, "PSDDocument", Document)
    monkeypatch.setattr(preload, "PSDDocument", Document)

    def edit(dialog):
        choose(dialog.pages["display"].position_combo, POSITION_VISUAL)
        choose(dialog.pages["compare"].compare_form_combo, "split")

    viewer = window.viewer
    moved = []
    with patch.object(QMessageBox, "warning") as warning, patch.object(QMessageBox, "critical") as error:
        try:
            window.open_folder(folder)
            wait_for_document(window, "0.psd")
            viewer.camera_changed.connect(lambda: moved.append(viewer.camera.zoom))
            finished = QSignalSpy(window.findChild(PreloadWorker).task_done)
            window.file_panel.set_current_row(7)
            assert started.wait(5)
            save_settings(window, edit)
            assert window.position.file == "0.psd"
            assert viewer.split_mode
            if outcome in ("cancel", "cancel_both"):
                progress, = (d for d in window.findChildren(QProgressDialog) if d.isVisible())
                progress.findChild(QPushButton).click()
            if outcome == "cancel_both":
                # 取消 B 后，A 的补定位可独立取消。旧任务回来时不得重试。
                current, = (d for d in window.findChildren(QProgressDialog) if d.isVisible())
                assert "0.psd" in current.labelText()
                current.findChild(QPushButton).click()
                assert not any(d.isVisible() for d in window.findChildren(QProgressDialog))
        finally:
            release.set()
        if outcome == "open":
            wait_for_document(window, "7.psd")
        elif outcome == "cancel_both":
            deadline = time.monotonic() + 3
            while not finished.count() and time.monotonic() < deadline:
                QTest.qWait(10)
            assert finished.count() == 1
        else:
            deadline = time.monotonic() + 3
            while viewer.layer_outline != (100, 200, 450, 350) and time.monotonic() < deadline:
                QTest.qWait(10)
        if outcome == "failure":
            warning.assert_called_once()
            assert "7.psd" in warning.call_args.args[2]
        else:
            warning.assert_not_called()
        error.assert_not_called()
    expected = "7.psd" if outcome == "open" else "0.psd"
    assert window.position.file == window.task.current_file == expected
    if outcome == "open":
        assert viewer.layer_outline == (100, 200, 106, 204)
    elif outcome == "cancel_both":
        assert moved == [] and pixel_threads == []
        assert not any(d.isVisible() for d in window.findChildren(QProgressDialog))
        return
    else:
        assert viewer.layer_outline == (100, 200, 450, 350)
        viewport = SplitLayout().fit_size(viewer.width(), viewer.height())
        target = viewer.layer_outline if auto else (0, 0, *viewer.document.size)
        ratio = window.settings.layer_display_ratio if auto else 1.0
        assert viewer.camera.zoom == pytest.approx(fit_zoom(target, viewport, ratio))
        assert (viewer.camera.center_x, viewer.camera.center_y) == (
            (275, 275) if auto else (1000, 1500)
        )
    assert len(moved) == 1
    assert [page for page, _ in pixel_threads] == [expected]
    assert pixel_threads[0][1] != threading.get_ident()
    assert not any(d.isVisible() for d in window.findChildren(QProgressDialog))


def test_console_worker_uses_platform_and_visibility_at_commit(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    facts = PlatformFacts("win32", "amd64", frozen=True)
    workers = []
    visible = []

    def record(value):
        visible.append((value, current_platform()))

    monkeypatch.setattr(console, "set_console_visible", record)
    with use_platform(facts):
        win = MainWindow(SettingsManager(tmp_path / "settings.json"))
        try:
            # 暂缓线程启动，模拟 UI 在系统分配时间片前又改了设置。
            with patch.object(threading.Thread, "start", lambda worker: workers.append(worker)):
                save_settings(win, lambda d: d.pages["task"].console_check.setChecked(False))
                save_shortcuts(win, open_psd="F9")
            worker, = workers
            win.settings.hide_console = True
            worker.start()
            worker.join(timeout=3)
            assert not worker.is_alive()
            assert visible == [(True, facts)]
        finally:
            close_widget(win)


def test_console_delayed_start_discards_superseded_choice(monkeypatch):
    facts = PlatformFacts("win32", "amd64", frozen=True)
    workers, visible = [], []
    monkeypatch.setattr(console, "set_console_visible", visible.append)
    with patch.object(threading.Thread, "start", lambda worker: workers.append(worker)):
        console.schedule_console_visibility(False, facts=facts)
        console.schedule_console_visibility(True, facts=facts)
    for worker in reversed(workers):
        worker.start()
        worker.join(timeout=3)
        assert not worker.is_alive()
    assert visible == [False]


def test_console_serializes_updates_and_coalesces_while_busy(monkeypatch):
    facts = PlatformFacts("win32", "amd64", frozen=True)
    started, release = threading.Event(), threading.Event()
    workers, visible = [], []
    start = threading.Thread.start

    def record(worker):
        workers.append(worker)
        start(worker)

    def apply(value):
        if not started.is_set():
            started.set()
            release.wait(5)
        visible.append(value)

    monkeypatch.setattr(console, "set_console_visible", apply)
    with patch.object(threading.Thread, "start", record):
        try:
            console.schedule_console_visibility(False, facts=facts)
            assert started.wait(3)
            for hide in (True, False, True):
                console.schedule_console_visibility(hide, facts=facts)
        finally:
            release.set()
            for worker in workers:
                worker.join(timeout=3)
                assert not worker.is_alive()
    assert visible == [True, False]
