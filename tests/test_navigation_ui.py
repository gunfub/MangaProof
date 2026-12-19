# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""导航提交、取消和首次布局。用真实预加载信号控制异步结果的到达顺序。"""

from concurrent.futures import CancelledError
from threading import Event
from unittest.mock import Mock, patch

import numpy as np
import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox, QProgressDialog, QPushButton

from mangaproof import preload
from mangaproof.camera.zoom import fit_zoom
from mangaproof.config.settings import SettingsManager
from mangaproof.position_modes import POSITION_FAST, POSITION_VISUAL
from mangaproof.psd.layer_model import LayerInfo
from mangaproof.psd.loader import NoCompositeError
from mangaproof.review import persistence
from mangaproof.ui import preloader, task_loader, viewer_widget
from mangaproof.ui.main_window import MainWindow
from mangaproof.ui.preloader import PreloadDriver, PreloadWorker
from mangaproof.ui.viewer_widget import SOURCE_BG, SOURCE_MERGED
from tests.settings_ui import choose, save_settings
from tests.task_ui import StubDocument, open_stub, resize_after_first_position, wait_for_document


class Page(StubDocument):
    def __init__(self):
        super().__init__([
            LayerInfo("1", "标题", (10, 20, 90, 120), True, "pixel"),
            LayerInfo("2", "标题", (20, 30, 100, 130), True, "pixel"),
        ])

    def bg_image(self):
        return 0, 0, self.merged_np()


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
        assert win.close()
        win.deleteLater()
        app.sendPostedEvents(win, QEvent.Type.DeferredDelete)


def progress(window):
    dialog, = (dlg for dlg in window.findChildren(QProgressDialog) if dlg.isVisible())
    assert dialog.windowTitle() == "切换 PSD"
    return dialog


def warm(info):
    info.visual_bounds(image=np.full((20, 40), 255, dtype=np.uint8))


@pytest.mark.parametrize("error", [MemoryError, CancelledError, RuntimeError])
def test_failed_flash_keeps_original_visible_and_can_be_retried(window, error):
    page = Page()
    window.settings.compare_mode = "manual"
    open_stub(window, page)
    with patch.object(page, "bg_image", side_effect=error("背景中断")) as read:
        window.toggle_compare()
        QApplication.processEvents()
        read.assert_called_once()
    assert window.viewer.source == SOURCE_MERGED
    assert "无法对比" in window.statusBar().currentMessage()
    window.toggle_compare()
    assert window.viewer.source == SOURCE_BG


def test_flash_conversion_failure_does_not_start_timer_or_retry_during_draw(window):
    window.settings.compare_mode = "auto"
    open_stub(window, Page())
    window.viewer.grab()
    with patch.object(viewer_widget, "numpy_to_qimage", side_effect=MemoryError) as convert:
        window.action_compare.trigger()
        window.viewer.grab()
        convert.assert_called_once()
        assert not window.action_compare.isChecked() and window.viewer.source == SOURCE_MERGED
        assert "无法对比" in window.statusBar().currentMessage()
    window.action_compare.trigger()
    assert window.action_compare.isChecked()
    window.toggle_compare()


def test_failed_remote_open_restores_file_row_and_keeps_active_document(window, tmp_path):
    class Document(Page):
        def __init__(self, path, **kwargs):
            super().__init__()
            self.path = path

        def try_evict(self):
            return True

        def release(self):
            pass

    for i in range(8):
        (tmp_path / f"{i}.psd").touch()
    with patch.object(task_loader, "PSDDocument", Document):
        window.open_folder(tmp_path)
        wait_for_document(window, "0.psd")
    current = window.viewer.document
    with (
        patch.object(preload, "PSDDocument", side_effect=MemoryError("重开失败")) as reopen,
        patch.object(QMessageBox, "warning") as warning,
    ):
        window.file_panel.set_current_row(7)
        warning.assert_called_once()
        reopen.assert_called_once()
    assert window.file_panel.list_widget.currentRow() == 0 and window.viewer.document is current
    assert window.position.file == window.task.current_file == "0.psd"
    with patch.object(preload, "PSDDocument", Document):
        window.file_panel.set_current_row(7)
        wait_for_document(window, "7.psd")


@pytest.mark.parametrize("error", [MemoryError, CancelledError, RuntimeError])
def test_ratio_probe_failure_keeps_visible_layer_and_panel_selection_in_sync(window, error):
    page = Page()
    open_stub(window, page)
    window.settings.bg_ratio_enabled = True
    with patch.object(page, "bg_layer_id", side_effect=error("背景探测失败")) as read:
        window.next_layer()
        QApplication.processEvents()
        read.assert_called_once()
    assert window.position.index == window.layer_panel.list_widget.currentRow() == 1
    assert window.viewer.layer_outline == page.layers[1].bounds
    assert (window.viewer.camera.center_x, window.viewer.camera.center_y) == (60, 80)
    assert window.task.current_layer == "2"


def test_visual_failure_does_not_retry_in_outline_position_or_layout(window):
    page = Page()
    layer = page.layers[0]
    layer.bounds_loader = Mock(side_effect=OSError("坏 alpha"))
    layer.image_loader = Mock(side_effect=OSError("坏像素"))
    window.settings.position_mode = POSITION_VISUAL
    open_stub(window, page)
    QApplication.processEvents()
    window.recenter_current_layer()
    assert window.viewer.layer_outline is None
    assert (window.viewer.camera.center_x, window.viewer.camera.center_y) == (50, 70)
    layer.image_loader.assert_called_once()
    layer.bounds_loader.assert_called_once()


def test_switching_uncached_layer_never_reallocates_page(window):
    page = Page()
    warm(page.layers[0])
    window.settings.position_mode = POSITION_VISUAL
    open_stub(window, page)
    page.layers[1].bounds_loader = Mock(return_value=np.ones((20, 40)))
    with patch.object(preloader, "numpy_to_qimage", side_effect=MemoryError) as convert:
        window.next_layer()
        for _ in range(200):
            if not any(d.isVisible() for d in window.findChildren(QProgressDialog)):
                break
            QTest.qWait(10)
        convert.assert_not_called()
    assert window.position.index == window.layer_panel.list_widget.currentRow() == 1
    assert window.viewer.layer_outline == (20, 30, 60, 50)
    page.layers[1].bounds_loader.assert_called_once()


def test_fast_navigation_retries_worker_conversion_before_replacing_visible_page(window, tmp_path):
    first, second = Page(), Page()
    first.path, second.path = tmp_path / "1.psd", tmp_path / "2.psd"
    first.path.touch()
    second.path.touch()
    second.has_merged = Mock(return_value=False)
    second.prepare_merged = lambda: setattr(second.has_merged, "return_value", True)
    second_pixels = second.merged_np()
    second.merged_np = lambda: second_pixels
    original = preloader.numpy_to_qimage
    conversions = []

    def convert(pixels):
        if pixels is not second_pixels:
            return original(pixels)
        conversions.append(pixels.shape)
        if len(conversions) < 3:
            raise MemoryError("首帧转换失败")
        return original(pixels)

    with (
        patch.object(task_loader, "PSDDocument", side_effect=[first, second]),
        patch.object(preloader, "numpy_to_qimage", convert),
        patch.object(QMessageBox, "warning") as warning,
    ):
        window.open_folder(tmp_path)
        wait_for_document(window, "1.psd")
        for _ in range(200):
            if window.preload_label.text() == "图像预加载完成":
                break
            QTest.qWait(10)
        assert len(conversions) == 1 and second.has_merged()
        window.file_panel.set_current_row(1)
        for _ in range(200):
            if warning.called or window.position.file != "1.psd":
                break
            QTest.qWait(10)
        assert len(conversions) == 2
        warning.assert_called_once()
        assert window.viewer.document is first and window.task.current_file == "1.psd"
        assert window.file_panel.list_widget.currentRow() == 0
        window.next_psd()
        wait_for_document(window, "2.psd")
        assert len(conversions) == 3 and window.file_panel.list_widget.currentRow() == 1


@pytest.mark.parametrize("mode", [POSITION_FAST, POSITION_VISUAL])
@pytest.mark.parametrize("failure", [None, MemoryError, CancelledError])
def test_open_waits_for_same_document_inflight_conversion(window, tmp_path, mode, failure):
    window.settings.position_mode = mode
    first, second = Page(), Page()
    first.path, second.path = tmp_path / "1.psd", tmp_path / "2.psd"
    first.path.touch()
    second.path.touch()
    warm(first.layers[0])
    second.layers[0].bounds_loader = Mock(return_value=np.ones((10, 20)))
    second.has_merged = Mock(return_value=False)
    second.prepare_merged = lambda: setattr(second.has_merged, "return_value", True)
    pixels = second.merged_np()
    second.merged_np = lambda: pixels
    started, resume = Event(), Event()
    original = preloader.numpy_to_qimage
    attempts = []

    def convert(image):
        if image is pixels:
            attempts.append(image.shape)
            if len(attempts) == 1:
                started.set()
                assert resume.wait(5)
                if failure:
                    raise failure("首次转换失败")
            elif failure is None:
                raise MemoryError("禁止重复转换")
        return original(image)

    with (
        patch.object(task_loader, "PSDDocument", side_effect=[first, second]),
        patch.object(preloader, "numpy_to_qimage", convert),
        patch.object(QMessageBox, "warning") as warning,
    ):
        try:
            window.open_folder(tmp_path)
            wait_for_document(window, "1.psd")
            assert started.wait(3)
            window.next_psd()
            progress(window).findChild(QPushButton).click()
            window.next_psd()
            assert window.viewer.document is first and progress(window).isVisible()
        finally:
            resume.set()
        for _ in range(200):
            if warning.called or window.viewer.document is second:
                break
            QTest.qWait(10)
        assert len(attempts) == 1
        if failure is not None:
            warning.assert_called_once()
            assert window.viewer.document is first
            assert window.file_panel.list_widget.currentRow() == 0
            second.layers[0].bounds_loader.assert_not_called()
            window.next_psd()
            wait_for_document(window, "2.psd")
            assert len(attempts) == 2
        else:
            warning.assert_not_called()
        assert window.viewer.document is second and window.task.current_file == "2.psd"
        if mode == POSITION_VISUAL:
            second.layers[0].bounds_loader.assert_called_once()
            assert window.viewer.layer_outline == (10, 20, 30, 30)
        else:
            second.layers[0].bounds_loader.assert_not_called()


def test_return_to_consumed_page_keeps_old_frame_if_reconversion_fails(window, tmp_path):
    pages = [Page(), Page()]
    for i, page in enumerate(pages):
        page.path = tmp_path / f"{i}.psd"
        page.path.touch()
    with patch.object(task_loader, "PSDDocument", side_effect=pages):
        window.open_folder(tmp_path)
        wait_for_document(window, "0.psd")
    window.next_psd()
    wait_for_document(window, "1.psd")
    with (
        patch.object(preloader, "numpy_to_qimage", side_effect=ValueError) as convert,
        patch.object(QMessageBox, "warning") as warning,
    ):
        window.prev_psd()
        warning.assert_called_once()
        convert.assert_called_once()
    assert window.viewer.document is pages[1] and window.position.file == "1.psd"
    assert window.file_panel.list_widget.currentRow() == 1
    window.prev_psd()
    wait_for_document(window, "0.psd")


@pytest.mark.parametrize("outcome", ["cancel", "failure"])
def test_layer_retry_after_cancel_or_failure_rejects_same_layer_result(window, outcome):
    page = Page()
    warm(page.layers[0])
    window.settings.position_mode = POSITION_VISUAL
    window.settings.compare_mode = "manual"
    open_stub(window, page)
    worker = window.findChild(PreloadWorker)
    with patch.object(PreloadDriver, "submit") as submit:
        window.layer_panel.set_current_row(1)
        old = submit.call_args.args[0].job
        assert window.save_task()
        assert persistence.load_task(window.progress_file_path()).current_layer == "1"
        if outcome == "cancel":
            progress(window).findChild(QPushButton).click()
        else:
            worker.task_done.emit(old, False, None)
        QApplication.processEvents()
        assert window.viewer.hasFocus()
        assert window.layer_panel.list_widget.currentRow() == window.position.index == 0
        assert window.viewer.layer_outline == (10, 20, 50, 40)
        window.stats_panel.layer_chip_clicked.emit(1)
        retry = submit.call_args.args[0].job
        assert old is not retry and old.layer_id == retry.layer_id == "2"
        window.toggle_compare()
        assert window.viewer.source == SOURCE_BG
        worker.task_done.emit(old, True, None)
        assert progress(window).isVisible()
        assert window.viewer.source == SOURCE_BG and window.task.current_layer == "1"
        warm(page.layers[1])
        worker.task_done.emit(retry, True, None)
    QApplication.processEvents()
    assert window.viewer.hasFocus() and window.viewer.source == SOURCE_MERGED
    assert window.position.index == window.layer_panel.list_widget.currentRow() == 1
    assert window.viewer.layer_outline == (20, 30, 60, 50)
    assert window.save_task()
    assert persistence.load_task(window.progress_file_path()).current_layer == "2"
    QTest.keyClick(window.viewer, Qt.Key.Key_Left)
    assert window.position.index == 0


def first_frame_pending(window, tmp_path):
    """任务已经绑定，手动控制原始首帧的投递时间。"""
    page = Page()
    page.path = tmp_path / "first.psd"
    page.path.touch()
    page.try_evict = lambda: True
    page.has_merged = lambda: False
    worker = window.findChild(PreloadWorker)
    with (
        patch.object(task_loader, "PSDDocument", return_value=page),
        patch.object(PreloadDriver, "submit") as submit,
    ):
        window.open_single(page.path)
        for _ in range(300):
            if submit.called:
                break
            QTest.qWait(10)
        submit.assert_called_once()
        QTest.qWait(10)  # 任务已绑定，首帧仍未就绪。
        assert window.viewer.document is None and progress(window).isVisible()
        page.has_merged = lambda: True
        return page, worker, submit.call_args.args[0].job


@pytest.mark.parametrize("entry", ["task", "window"])
@pytest.mark.parametrize("failure", ["save", "timeout"])
def test_first_frame_during_rejected_close_is_delivered_after_warning(
    window, tmp_path, entry, failure,
):
    page, worker, job = first_frame_pending(window, tmp_path)
    task = window.task
    image = viewer_widget.numpy_to_qimage(page.merged_np())
    seen = []

    def warn(*args):
        worker.task_done.emit(job, True, image)
        QApplication.processEvents()
        seen.append((window.viewer.document, window.position.file))

    failure_point = (
        patch.object(persistence, "save_task", side_effect=OSError("disk full"))
        if failure == "save" else patch.object(PreloadWorker, "wait", return_value=False)
    )
    with (
        patch.object(window.viewer, "inject_qimage", wraps=window.viewer.inject_qimage) as inject,
        patch.object(QMessageBox, "warning", warn),
    ):
        with failure_point:
            if entry == "task":
                window.close_task()
            else:
                assert not window.close()
        assert seen == [(None, "")]
        QApplication.processEvents()
        assert window.viewer.document is page and window.task is task
        assert sum(call.args[2] is image for call in inject.call_args_list) == 1
    assert not any(d.isVisible() for d in window.findChildren(QProgressDialog))
    assert window.position.file == page.path.name and window.position.layer_id == "1"
    window.next_layer()
    assert window.save_task()
    assert persistence.load_task(window.progress_file_path()).current_layer == "2"


@pytest.mark.parametrize("cancel", ["before", "after", "retry_close"])
def test_deferred_first_frame_obeys_cancel_and_retry(window, tmp_path, cancel):
    page, worker, job = first_frame_pending(window, tmp_path)
    dialog = progress(window)

    def warn(*args):
        if cancel == "before":
            dialog.findChild(QPushButton).click()
        worker.task_done.emit(job, True, None)
        if cancel == "after":
            dialog.findChild(QPushButton).click()

    with (
        patch.object(persistence, "save_task", side_effect=OSError("disk full")),
        patch.object(QMessageBox, "warning", warn),
    ):
        assert not window.close()
    if cancel == "retry_close":
        assert window.close()
    else:
        assert "已取消打开" in window.statusBar().currentMessage()
    QApplication.processEvents()
    assert window.viewer.document is None and not window.position.file
    if cancel != "retry_close":
        with patch.object(preload, "PSDDocument", return_value=page):
            window.file_panel.file_activated.emit(0)
        assert window.viewer.document is page


def test_successful_close_never_presents_frame_delivered_during_save(window, tmp_path):
    page, worker, job = first_frame_pending(window, tmp_path)
    persist = persistence.save_task

    def save(task, path):
        persist(task, path)
        worker.task_done.emit(job, True, None)
        QApplication.processEvents()

    with (
        patch.object(persistence, "save_task", save),
        patch.object(window.viewer, "set_document", wraps=window.viewer.set_document) as show,
    ):
        window.close_task()
        QApplication.processEvents()
        assert not any(call.args[0] is page for call in show.call_args_list)
        assert window.task is None and window.viewer.document is None


def test_superseded_deferred_layer_never_replaces_new_selection(window):
    page = Page()
    warm(page.layers[0])
    window.settings.position_mode = POSITION_VISUAL
    open_stub(window, page)
    worker = window.findChild(PreloadWorker)
    with patch.object(PreloadDriver, "submit") as submit:
        window.next_layer()
        job = submit.call_args.args[0].job

        def warn(*args):
            warm(page.layers[1])
            worker.task_done.emit(job, True, None)

        with (
            patch.object(persistence, "save_task", side_effect=OSError("disk full")),
            patch.object(QMessageBox, "warning", warn),
        ):
            window.close_task()
        assert window.position.index == 0 and progress(window).isVisible()
        window.stats_panel.layer_chip_clicked.emit(0)
        QApplication.processEvents()
        assert window.layer_panel.list_widget.currentRow() == window.position.index == 0
        assert not any(d.isVisible() for d in window.findChildren(QProgressDialog))


@pytest.mark.parametrize("switch", [False, True])
def test_shared_first_frame_during_close_obeys_latest_page(window, tmp_path, switch):
    pages = [Page(), Page(), Page()]
    for n, page in enumerate(pages):
        page.path = tmp_path / f"{n}.psd"
        page.path.touch()
    pages[1].has_merged = lambda: False
    worker = window.findChild(PreloadWorker)
    # 固定邻页首帧仍在解码，在保存告警中投递真实完成信号。
    with (
        patch.object(task_loader, "PSDDocument", side_effect=pages),
        patch.object(preload.PreloadQueue, "replace", side_effect=lambda jobs, **kw: set(jobs)),
        patch.object(PreloadDriver, "submit") as submit,
    ):
        window.open_folder(tmp_path)
        wait_for_document(window, "0.psd")
        window.next_psd()
        job = submit.call_args.args[0].wait_for
        assert job is not None and job.kind == "merged"

        def warn(*args):
            pages[1].has_merged = lambda: True
            worker.task_done.emit(job, True, viewer_widget.numpy_to_qimage(pages[1].merged_np()))

        with (
            patch.object(persistence, "save_task", side_effect=OSError("disk full")),
            patch.object(QMessageBox, "warning", warn),
        ):
            window.close_task()
        assert window.viewer.document is pages[0]
        if switch:
            window.file_panel.set_current_row(2)
        QApplication.processEvents()
        expected = 2 if switch else 1
        assert window.viewer.document is pages[expected]
        assert window.file_panel.list_widget.currentRow() == expected
        assert window.save_task()
        assert persistence.load_task(window.progress_file_path()).current_file == f"{expected}.psd"


def finish_first_frame(window, tmp_path):
    """首帧就绪后改变视口，返回时还未处理下一轮布局事件。"""
    page, worker, job = first_frame_pending(window, tmp_path)
    resize_after_first_position(window)
    worker.task_done.emit(job, True, None)
    assert window.width() == 1500
    return page


@pytest.mark.parametrize("auto", [False, True])
def test_async_first_frame_repositions_only_after_document_is_visible(window, tmp_path, auto):
    window.settings.auto_locate = auto
    page = finish_first_frame(window, tmp_path)
    QApplication.processEvents()
    viewer = window.viewer
    rect = page.layers[0].bounds if auto else (0, 0, *page.size)
    ratio = window.settings.layer_display_ratio if auto else 1.0
    assert viewer.camera.zoom == pytest.approx(fit_zoom(rect, (viewer.width(), viewer.height()), ratio))


@pytest.mark.parametrize("auto,action", [
    (False, "recenter"), (False, "pan"), (True, "pan"), (False, "zoom"), (True, "zoom"),
])
def test_manual_camera_after_first_frame_takes_priority_over_layout(window, tmp_path, auto, action):
    window.settings.auto_locate = auto
    finish_first_frame(window, tmp_path)
    viewer = window.viewer
    camera = viewer.camera
    before = camera.center_x, camera.center_y, camera.zoom
    if action == "recenter":
        window.recenter_current_layer()
        assert (camera.center_x, camera.center_y) == (50, 70)
    else:
        modifier = Qt.KeyboardModifier.ControlModifier if action == "zoom" else Qt.KeyboardModifier.NoModifier
        event = QWheelEvent(
            QPointF(60, 80), QPointF(60, 80), QPoint(), QPoint(0, 120),
            Qt.MouseButton.NoButton, modifier, Qt.ScrollPhase.ScrollUpdate, False,
        )
        QApplication.sendEvent(viewer, event)
    manual = camera.center_x, camera.center_y, camera.zoom
    assert manual != before
    QApplication.processEvents()
    assert (camera.center_x, camera.center_y, camera.zoom) == manual


@pytest.mark.parametrize("outcome", ["failure", "cancel"])
def test_superseded_settings_warmup_resumes_when_layer_switch_aborts(window, outcome):
    page = Page()
    open_stub(window, page)
    worker = window.findChild(PreloadWorker)
    with patch.object(PreloadDriver, "submit") as submit:
        save_settings(window, lambda d: choose(d.pages["display"].position_combo, POSITION_VISUAL))
        original = submit.call_args.args[0].job
        window.next_layer()
        other = submit.call_args.args[0].job
        assert original.layer_id == "1" and other.layer_id == "2"
        if outcome == "failure":
            worker.task_done.emit(other, False, None)
        else:
            progress(window).findChild(QPushButton).click()
        assert submit.call_count == 3
        resumed = submit.call_args.args[0].job
        assert resumed.layer_id == original.layer_id and resumed is not original
        worker.task_done.emit(original, True, None)
        assert progress(window).isVisible()
        warm(page.layers[0])
        worker.task_done.emit(resumed, True, None)
    assert window.task.current_layer == "1" and window.position.index == 0
    assert window.viewer.layer_outline == (10, 20, 50, 40)


def test_warning_cannot_reapply_old_page_after_nested_navigation(window, tmp_path):
    first, second = Page(), Page()
    first.path, second.path = tmp_path / "1.psd", tmp_path / "2.psd"
    first.path.touch()
    second.path.touch()

    def missing():
        raise NoCompositeError("无合成图")

    shown = []

    def switch_back(*args):
        shown.append((
            window.task.current_file, window.viewer.document, window.file_panel.list_widget.currentRow(),
        ))
        window.prev_psd()
        window.ratio_combo.setFocus()

    second.merged_np = missing
    with patch.object(task_loader, "PSDDocument", side_effect=[first, second]):
        window.open_folder(tmp_path)
        wait_for_document(window, "1.psd")
    with patch.object(QMessageBox, "warning", side_effect=switch_back) as warning:
        window.next_psd()
        assert shown == [("2.psd", second, 1)]
        assert window.position.file == window.task.current_file == "1.psd"
        assert window.viewer.document is first and window.file_panel.list_widget.currentRow() == 0
        assert window.focusWidget() is window.ratio_combo
        window.next_psd()
        warning.assert_called_once()
        assert window.viewer.document is second and window.position.file == "2.psd"


def test_bad_file_aborts_pending_layer_without_losing_saved_selection(window, tmp_path):
    page, empty = Page(), StubDocument([])
    page.path, broken, empty.path = tmp_path / "1.psd", tmp_path / "2.psd", tmp_path / "3.psd"
    for path in (page.path, broken, empty.path):
        path.touch()
    warm(page.layers[0])
    window.settings.position_mode = POSITION_VISUAL
    worker = window.findChild(PreloadWorker)
    with (
        patch.object(task_loader, "PSDDocument", side_effect=[page, OSError("坏页"), empty]),
        patch.object(QMessageBox, "warning") as warning,
        patch.object(PreloadDriver, "submit") as submit,
    ):
        window.open_folder(tmp_path)
        wait_for_document(window, "1.psd")
        warning.assert_called_once()
        warning.reset_mock()
        window.layer_panel.set_current_row(1)
        job = submit.call_args.args[0].job
        window.file_panel.set_current_row(1)
        warning.assert_called_once()
        assert "2.psd" in warning.call_args.args[2]
        worker.task_done.emit(job, True, None)
        assert window.file_panel.list_widget.currentRow() == window.layer_panel.list_widget.currentRow() == 0
        assert window.viewer.document is page and window.task.current_layer == "1"
        assert not any(d.isVisible() for d in window.findChildren(QProgressDialog))
        window.next_psd()
        assert window.viewer.document is empty
        assert window.position.index == -1 and not window.task.current_layer
        assert window.viewer.layer_outline is None
        assert not window.issue_panel.pass_btn.isEnabled()
