# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""关任务和退出时的超时、重试与在途信号。"""

from __future__ import annotations

import os
import shutil
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QThread, QTimer, Qt, Signal
from PySide6.QtGui import QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox, QProgressDialog, QPushButton

from mangaproof import preload
from mangaproof.config.settings import SettingsManager
from mangaproof.ui.preloader import PreloadDriver, PreloadWorker
from mangaproof.report.generator import ReportCancelled, ReportDocTemplate, generate_report
from mangaproof.review import persistence
from mangaproof.review.numbering import plan_numbering
from mangaproof.review.state import FAILED, PASSED, UNREVIEWED, TaskState
from mangaproof.ui import main_window as mw, report_jobs, report_worker
from mangaproof.ui.dialogs import ReportDialog
from mangaproof.ui.numbering_worker import NumberingResult
from mangaproof.ui.report_worker import ReportResult
from mangaproof.ui.task_loader import TaskLoadResult

app = QApplication.instance() or QApplication([])


class ControlledWorker(QThread):
    """保留 Qt 信号，测试决定何时允许 wait 成功、何时投递 finished。"""

    progress = Signal(int, int, str)
    succeeded = Signal(object)
    failed = Signal(str)

    def __init__(self):
        super().__init__()
        self.running = False
        self.cancelled = False
        self.waits = []

    def start(self):
        self.running = True

    def isRunning(self):
        return self.running

    def request_cancel(self):
        self.cancelled = True

    def wait(self, timeout):
        self.waits.append(timeout)
        return not self.running

    def finish(self):
        self.running = False
        self.finished.emit()


def _wait_until(predicate, timeout=30):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        QTest.qWait(20)
    assert predicate(), "等待后台操作超时"


def _click_cancel(window, title):
    dialog = next(
        d for d in window.findChildren(QProgressDialog)
        if d.isVisible() and d.windowTitle() == title
    )
    next(b for b in dialog.findChildren(QPushButton) if b.text() == "取消").click()


@pytest.fixture
def window(tmp_path):
    manager = SettingsManager(tmp_path / "settings.json")
    manager.settings.report_show_options = False
    win = mw.MainWindow(manager)
    try:
        win.show()
        app.processEvents()
        yield win
    finally:
        for worker in win.findChildren(ControlledWorker):
            if worker.running:
                worker.finish()
        assert win.close()
        win.deleteLater()
        app.processEvents()


@pytest.fixture
def opened(window, tmp_path):
    psd = tmp_path / "001.psd"
    shutil.copy2(Path(__file__).parent / "data/chapter01/001.psd", psd)
    window.open_single(psd)
    _wait_until(lambda: window.viewer.document is not None)
    window.mark_fail()
    return window


def test_close_while_opening_waits_and_discards_late_result(window, tmp_path):
    worker = ControlledWorker()
    with patch.object(mw, "TaskLoadWorker", return_value=worker):
        window.open_folder(tmp_path)
    with patch.object(QMessageBox, "warning") as warning:
        assert not window.close()
        assert warning.call_count == 1 and "打开任务" in warning.call_args.args[2]
    assert worker.cancelled and worker.waits
    assert window.isVisible() and not window.action_open_folder.isEnabled()

    with patch.object(QMessageBox, "information") as info:
        worker.succeeded.emit(TaskLoadResult(kind="no_files"))
        worker.finish()
        app.processEvents()
        info.assert_not_called()
    assert window.action_open_folder.isEnabled()
    assert window.task is None and window.recent_manager.paths == []
    assert window.close()


def test_queued_signals_cannot_close_the_next_load(opened, tmp_path):
    """第一次 wait 已成功，下一次打开任务后才收到上一轮的排队信号。"""
    old, new = ControlledWorker(), ControlledWorker()
    with patch.object(mw, "TaskLoadWorker", side_effect=[old, new]):
        opened.open_folder(tmp_path)
        old.running = False
        opened.close_task()
        opened.open_folder(tmp_path)
    dialog = next(d for d in opened.findChildren(QProgressDialog) if d.isVisible())
    with patch.object(QMessageBox, "critical") as error:
        old.progress.emit(1, 3, "上一轮")
        old.failed.emit("上一轮出错")
        old.finished.emit()
        assert dialog.isVisible() and "上一轮" not in dialog.labelText()
        assert not opened.action_open_folder.isEnabled()
        error.assert_not_called()
    new.succeeded.emit(TaskLoadResult(kind="cancelled"))
    new.finish()
    assert opened.action_open_folder.isEnabled() and not dialog.isVisible()


def test_report_uses_one_off_options_if_settings_cannot_be_written(opened, tmp_path):
    opened.settings.report_show_options = True

    def choose_jpeg(dialog):
        dialog.name_edit.setText("本次.PDF")
        combo = dialog.image_format_combo
        combo.setCurrentIndex(combo.findData("jpeg"))
        dialog.hide_clean_check.setChecked(False)
        dialog.accept()
        return dialog.result()

    with (
        patch.object(ReportDialog, "exec", choose_jpeg),
        patch.object(report_worker, "generate_report", side_effect=ReportCancelled) as generate,
        patch.object(Path, "replace", side_effect=PermissionError("read only")),
        patch.object(QMessageBox, "warning") as warning,
    ):
        opened.generate_report_dialog()
        _wait_until(opened.action_report.isEnabled)
    assert warning.call_count == 1 and "返修单" in warning.call_args.args[2]
    generate.assert_called_once()
    assert generate.call_args.args[2] == tmp_path / "本次.PDF"
    assert generate.call_args.kwargs["image_format"] == "jpeg"
    assert not generate.call_args.kwargs["hide_clean_files"]
    assert not opened.settings.report_name
    assert opened.settings.report_image_format == "png"
    assert opened.settings.report_hide_clean_files


def test_report_options_cannot_start_export_after_task_closed(opened):
    opened.settings.report_show_options = True

    def close_during_options(dialog):
        opened.close_task()
        return ReportDialog.DialogCode.Accepted

    with (
        patch.object(ReportDialog, "exec", close_during_options),
        patch.object(report_jobs, "ReportWorker") as start,
    ):
        opened.generate_report_dialog()
    start.assert_not_called()
    assert opened.task is None and not opened.action_report.isEnabled()


def test_progress_change_during_settings_warning_is_saved_before_exit(opened):
    """设置失败弹窗仍会处理排队的 Qt 事件，退出前需复核任务。"""
    task = opened.task
    rel, layer = task.current_file, task.current_layer
    progress = opened.progress_file_path()

    def show_warning(*args):
        QTimer.singleShot(0, opened.issue_panel.pass_btn.click)
        app.processEvents()

    with (
        patch.object(Path, "replace", side_effect=PermissionError("read only")),
        patch.object(QMessageBox, "warning", side_effect=show_warning),
    ):
        assert opened.close()
    assert task.status_of(rel, layer) == PASSED
    assert persistence.load_task(progress).status_of(rel, layer) == PASSED


@pytest.mark.parametrize("worker_type", ["ReportWorker", "NumberingWorker", "TaskLoadWorker"])
def test_task_close_timeout_keeps_document_until_retry(opened, worker_type, tmp_path):
    window = opened
    task, doc = window.task, window.viewer.document
    worker = ControlledWorker()
    module = mw if worker_type == "TaskLoadWorker" else report_jobs
    with patch.object(module, worker_type, return_value=worker) as make:
        if worker_type == "ReportWorker":
            window.generate_report_dialog()
            window.generate_report_dialog()
        elif worker_type == "NumberingWorker":
            window.check_issue_numbers()
            window.check_issue_numbers()
        else:
            window.open_folder(tmp_path)
        make.assert_called_once()
    with patch.object(QMessageBox, "warning") as warning:
        window.close_task()
        assert warning.call_count == 1
    assert worker.cancelled and worker.waits
    assert window.task is task and window.current_doc is doc
    assert any(d.isVisible() for d in window.findChildren(QProgressDialog))
    progress = window.progress_file_path()
    assert persistence.load_task(progress).status_of(task.current_file, task.current_layer) == FAILED

    # 首轮请求未完成，第二次关闭已能同步收回。模拟仍在主线程队列里的终止信号。
    worker.running = False
    window.close_task()
    assert window.task is None and window.viewer.document is None
    with patch.object(QMessageBox, "critical") as critical:
        worker.failed.emit("迟到的失败")
        worker.finished.emit()
        app.processEvents()
        critical.assert_not_called()
    assert not any(d.isVisible() for d in window.findChildren(QProgressDialog))
    assert window.isVisible() and not window.action_report.isEnabled()


@pytest.mark.parametrize("action", ["close", "cancel"])
def test_close_discards_numbering_result_until_thread_has_stopped(opened, action):
    window = opened
    task = window.task
    rel, layer = task.current_file, task.current_layer
    assert window.save_task()
    progress = window.progress_file_path()
    before = progress.read_bytes()
    plan = plan_numbering(task, {rel: [layer]})
    assert plan.reset
    worker = ControlledWorker()
    with patch.object(report_jobs, "NumberingWorker", return_value=worker):
        window.check_issue_numbers()
    with patch.object(QMessageBox, "information") as info, patch.object(QMessageBox, "warning"):
        worker.succeeded.emit(NumberingResult(kind="ok", plan=plan))
        if action == "close":
            assert not window.close()
        else:
            _click_cancel(window, "检查问题编号")
            assert worker.cancelled and not window.action_renumber.isEnabled()
        worker.finish()
        app.processEvents()
        info.assert_not_called()
    assert window.action_renumber.isEnabled()
    assert task.status_of(rel, layer) == FAILED
    if action == "cancel":
        assert progress.read_bytes() == before
    else:
        assert persistence.load_task(progress).status_of(rel, layer) == FAILED
    assert window.close()


@pytest.mark.parametrize("action", ["cancel", "failure"])
def test_numbering_preserves_pending_autosave(opened, action):
    """刚编辑即开始编号，取消或失败后不再操作，原编辑仍应自动落盘。"""
    rel, layer = opened.task.current_file, opened.task.current_layer
    progress = opened.progress_file_path()
    assert opened.save_label.text() == "未保存"
    worker = ControlledWorker()
    with patch.object(report_jobs, "NumberingWorker", return_value=worker):
        opened.check_issue_numbers()
    with patch.object(QMessageBox, "critical") as error:
        if action == "cancel":
            _click_cancel(opened, "检查问题编号")
            worker.succeeded.emit(NumberingResult(kind="cancelled"))
        else:
            worker.failed.emit("检查失败")
        worker.finish()
        assert error.call_count == int(action == "failure")
    _wait_until(lambda: opened.save_label.text().startswith("已保存"), timeout=5)
    assert persistence.load_task(progress).status_of(rel, layer) == FAILED


def test_numbering_write_failure_keeps_pending_save_and_retries_corrected_status(opened):
    """编号完成后立即写进度失败，之前的防抖保存仍需写回已修正的状态。"""
    task = opened.task
    rel, layer = task.current_file, task.current_layer
    progress = opened.progress_file_path()
    worker = ControlledWorker()
    with patch.object(report_jobs, "NumberingWorker", return_value=worker):
        opened.check_issue_numbers()
    plan = plan_numbering(task, {rel: [layer]})
    with (
        patch.object(persistence, "save_task", side_effect=OSError("磁盘满")),
        patch.object(QMessageBox, "information") as info,
    ):
        worker.succeeded.emit(NumberingResult(kind="ok", plan=plan))
        worker.finish()
        assert "磁盘满" in opened.save_label.text()
        assert "撤销" in info.call_args.args[2]
    _wait_until(lambda: opened.save_label.text().startswith("已保存"), timeout=5)
    assert persistence.load_task(progress).status_of(rel, layer) == UNREVIEWED


def test_cancel_while_another_report_is_writing_preserves_existing_pdf(tmp_path):
    """B 已完成写入前的进度回调，但 A 还在构建文档。取消 B 应保留原件。"""
    path_a = tmp_path / "a.pdf"
    path_b = tmp_path / "b.pdf"
    path_b.write_bytes(b"original report")
    worker_b = report_worker.ReportWorker(TaskState(), {}, path_b, tmp_path)
    results, errors = [], []
    worker_b.succeeded.connect(results.append)
    worker_b.failed.connect(errors.append)
    b_prepared = threading.Event()
    a_writing = threading.Event()
    b_queued = threading.Event()
    build = ReportDocTemplate.multiBuild

    def export_b(*args, progress_cb, **kwargs):
        def progress(done, total, message):
            if done == total - 1:
                # B 先选好字体，等 A 开始写入后才发送最后一次写入前进度。
                b_prepared.set()
                assert a_writing.wait(5)
            progress_cb(done, total, message)
            if done == total - 1:
                b_queued.set()

        return generate_report(*args, progress_cb=progress, **kwargs)

    def write(doc, story):
        if not a_writing.is_set():
            a_writing.set()
            assert b_queued.wait(5)
            worker_b.request_cancel()
        return build(doc, story)

    with (
        patch.object(report_worker, "generate_report", export_b),
        patch.object(ReportDocTemplate, "multiBuild", write),
    ):
        worker_b.start()
        try:
            assert b_prepared.wait(5)
            generate_report(TaskState(), {}, path_a, lambda _: None)
        finally:
            a_writing.set()
            assert worker_b.wait(10000)
    app.processEvents()
    assert not errors
    assert path_a.read_bytes().startswith(b"%PDF-")
    assert results == [ReportResult(kind=report_worker.KIND_CANCELLED)]
    assert path_b.read_bytes() == b"original report"


@pytest.mark.parametrize("failure", [False, True])
def test_cancel_during_report_write_shows_actual_outcome(opened, tmp_path, failure):
    """进入不可中断的 PDF 写入后点击取消，界面仍应如实显示写入结果。"""
    output = tmp_path / "review.pdf"
    opened.settings.report_name = output.name
    writing = threading.Event()
    release = threading.Event()
    original = ReportDocTemplate.multiBuild

    def pause_write(doc, story):
        writing.set()
        release.wait(30)
        if failure:
            raise OSError("磁盘空间不足")
        return original(doc, story)

    with patch.object(ReportDocTemplate, "multiBuild", pause_write), patch.object(
        QMessageBox, "information"
    ) as info, patch.object(QMessageBox, "critical") as error:
        try:
            opened.generate_report_dialog()
            _wait_until(writing.is_set)
            _click_cancel(opened, "生成返修单")
        finally:
            release.set()
        _wait_until(opened.action_report.isEnabled)
    assert "已取消" not in opened.statusBar().currentMessage()
    if failure:
        assert not output.exists()
        info.assert_not_called()
        assert error.call_count == 1 and "磁盘空间不足" in error.call_args.args[2]
    else:
        assert output.read_bytes().startswith(b"%PDF-")
        error.assert_not_called()
        assert info.call_count == 1 and str(output) in info.call_args.args[2]


@pytest.mark.parametrize("close", [False, True])
def test_report_result_before_cancel_is_only_suppressed_on_close(opened, tmp_path, close):
    """成功信号已送达，线程尚未退出。普通取消保留结果，关闭屏蔽结果。"""
    worker = ControlledWorker()
    with patch.object(report_jobs, "ReportWorker", return_value=worker):
        opened.generate_report_dialog()
    with patch.object(QMessageBox, "information") as info:
        worker.succeeded.emit(ReportResult(kind="ok", path=tmp_path / "written.pdf"))
        _click_cancel(opened, "生成返修单")
        if close:
            worker.running = False
            assert opened.close()
        worker.finish()
        assert info.call_count == int(not close)
        assert "已取消" not in opened.statusBar().currentMessage()


@pytest.fixture
def finishing_report(window):
    """第一份返修单已进入写入。用户点取消后可以改判，但后台尚未退出。"""
    from mangaproof.psd.layer_model import LayerInfo
    from tests.task_ui import StubDocument, open_stub

    open_stub(window, StubDocument([LayerInfo("1", "对白", (0, 0, 10, 10), True, "pixel")]))
    old, new = ControlledWorker(), ControlledWorker()
    with (
        patch.object(report_jobs, "ReportWorker", side_effect=[old, new]) as make,
        patch.object(QMessageBox, "information") as info,
        patch.object(QMessageBox, "critical") as error,
    ):
        window.mark_fail()
        window.mark_pass()
        assert old.running and window.task.status_of("001.psd", "1") == FAILED
        _click_cancel(window, "生成返修单")
        assert old.cancelled and not window.action_report.isEnabled()
        assert not any(d.isVisible() for d in window.findChildren(QProgressDialog))
        window.settings.report_show_options = True
        info.reset_mock()
        yield old, new, make, info, error


@pytest.mark.parametrize("outcome", ["ok", "cancelled", "failure"])
def test_new_completion_waits_for_previous_report_exit(window, finishing_report, tmp_path, outcome):
    old, new, make, info, error = finishing_report
    notes = []

    def accept(dialog):
        notes.append(dialog.note_label.text())
        dialog.name_edit.setText("改判后.pdf")
        return ReportDialog.DialogCode.Accepted

    with patch.object(ReportDialog, "exec", accept):
        window.issue_panel.pass_btn.click()
        assert window.task.status_of("001.psd", "1") == PASSED
        assert len(notes) == 1 and "已检查完成" in notes[0]
        window.mark_pass()
        assert window.save_task()  # 单纯保存不应使等待中的报告失效。
        if outcome == "failure":
            old.failed.emit("第一份写入失败")
        else:
            old.succeeded.emit(ReportResult(kind=outcome, path=tmp_path / "第一份.pdf"))
        assert make.call_count == 1 and not new.running
        old.finish()
        app.processEvents()
        assert new.running and not window.action_report.isEnabled()
        assert make.call_count == 2 and make.call_args.args[0] is window.task
        assert make.call_args.args[2] == tmp_path / "改判后.pdf"
        assert info.call_count == int(outcome == "ok")
        assert error.call_count == int(outcome == "failure")
        new.succeeded.emit(ReportResult(kind="ok", path=tmp_path / "改判后.pdf"))
        new.finish()
        window.mark_pass()
        assert window.action_report.isEnabled()
        assert len(notes) == 1 and make.call_count == 2


def test_multiple_rejudgments_export_only_the_latest_confirmation(window, finishing_report, tmp_path):
    old, new, make, info, _ = finishing_report
    with patch.object(ReportDialog, "exec", return_value=ReportDialog.DialogCode.Accepted) as options:
        window.issue_panel.pass_btn.click()
        options.assert_called_once()
        window.settings.report_show_options = False
        window.settings.report_name = "最终版"
        window.issue_panel.fail_btn.click()
        window.mark_pass()
        window.mark_pass()
        assert info.call_count == 1 and info.call_args.args[1] == "监制完成"
        assert make.call_count == 1
        old.succeeded.emit(ReportResult(kind="cancelled"))
        old.finish()
        app.processEvents()
        assert new.running and make.call_args.args[2] == tmp_path / "最终版.pdf"
        assert make.call_args.args[0].status_of("001.psd", "1") == FAILED
        new.succeeded.emit(ReportResult(kind="cancelled"))
        new.finish()
        window.mark_pass()
        assert info.call_count == 1 and make.call_count == 2
        options.assert_called_once()


@pytest.mark.parametrize("discard", ["reject", "edit", "close", "timeout"])
def test_superseded_completion_does_not_export(window, finishing_report, discard):
    old, new, make, info, _ = finishing_report
    decision = ReportDialog.DialogCode
    with (
        patch.object(ReportDialog, "exec", return_value=decision.Accepted) as options,
        patch.object(QMessageBox, "warning") as warning,
    ):
        window.issue_panel.pass_btn.click()
        options.assert_called_once()
        if discard in {"edit", "reject"}:
            window.issue_panel.fail_btn.click()
            if discard == "reject":
                options.return_value = decision.Rejected
                window.mark_pass()
                window.mark_pass()
                assert options.call_count == 2
        else:
            old.running = discard == "timeout"
            window.close_task()
            assert (window.task is not None) == (discard == "timeout")
            assert warning.call_count == int(discard == "timeout")
        old.succeeded.emit(ReportResult(kind="cancelled"))
        old.finish()
        app.processEvents()
        assert make.call_count == 1 and not new.running
        info.assert_not_called()


@pytest.mark.parametrize("outcome", ["reset", "renumber", "unchanged", "cancel", "failure", "close", "timeout"])
def test_confirmed_report_waits_for_numbering_result(window, finishing_report, outcome):
    """旧返修单先退出。编号即便已发成功信号，写回前也不能开始下一份。"""
    old, new, make, info, error = finishing_report
    scan = ControlledWorker()
    with (
        patch.object(report_jobs, "NumberingWorker", return_value=scan),
        patch.object(ReportDialog, "exec", return_value=ReportDialog.DialogCode.Accepted) as options,
        patch.object(QMessageBox, "warning") as warning,
    ):
        if outcome == "unchanged":
            window.issue_panel.pass_btn.click()
        else:
            window.issue_panel.reset_btn.click()
            window.mark_fail()
            if outcome == "renumber":
                issue = window.task.add_issue("001.psd", "1", "对白", "漏字", "", (0, 0, 1, 1))
                issue.issue_no = 7
            window.mark_pass()
        options.assert_called_once()
        task = window.task
        plan = plan_numbering(task, {"001.psd": ["1"]})
        assert plan.changed == (outcome != "unchanged")
        window.check_issue_numbers()
        if outcome == "failure":
            scan.failed.emit("检查失败")
        else:
            scan.succeeded.emit(NumberingResult(kind="ok", plan=plan))
        if outcome == "cancel":
            _click_cancel(window, "检查问题编号")
        old.succeeded.emit(ReportResult(kind="cancelled"))
        old.finish()
        app.processEvents()
        started_early = new.running or make.call_count != 1
        if outcome in {"close", "timeout"} and not started_early:
            scan.running = outcome == "timeout"
            window.close_task()
            assert warning.call_count == int(outcome == "timeout")
            assert (window.task is not None) == (outcome == "timeout")
        scan.finish()
        app.processEvents()
        assert not started_early
        expected = outcome in {"unchanged", "cancel", "failure"}
        assert new.running == expected
        assert make.call_count == 1 + int(expected)
        assert info.call_count == int(outcome in {"unchanged", "reset", "renumber"})
        assert error.call_count == int(outcome == "failure")
        if outcome in {"reset", "renumber"}:
            saved = persistence.load_task(window.progress_file_path())
            if outcome == "reset":
                assert saved.status_of("001.psd", "1") == task.status_of("001.psd", "1") == UNREVIEWED
            else:
                assert saved.issues[0].issue_no == issue.issue_no == 1
            window.mark_pass()
            assert options.call_count == 2 and new.running
        elif outcome != "unchanged":
            assert task.status_of("001.psd", "1") == FAILED
        if new.running:
            new.succeeded.emit(ReportResult(kind="cancelled"))
            new.finish()
            assert window.action_report.isEnabled()


def test_numbering_finishing_first_still_waits_for_pdf_exit(window, finishing_report):
    old, new, make, _, _ = finishing_report
    scan = ControlledWorker()
    with (
        patch.object(report_jobs, "NumberingWorker", return_value=scan),
        patch.object(ReportDialog, "exec", return_value=ReportDialog.DialogCode.Accepted) as options,
    ):
        window.issue_panel.pass_btn.click()
        window.check_issue_numbers()
        plan = plan_numbering(window.task, {"001.psd": ["1"]})
        assert not plan.changed
        scan.succeeded.emit(NumberingResult(kind="ok", plan=plan))
        scan.finish()
        assert not new.running and make.call_count == 1
        old.succeeded.emit(ReportResult(kind="cancelled"))
        old.finish()
        assert new.running and make.call_count == 2
        new.succeeded.emit(ReportResult(kind="cancelled"))
        new.finish()
        options.assert_called_once()


@pytest.mark.parametrize("entry", ["button", "shortcut"])
def test_manual_report_cannot_overtake_confirmed_export(window, finishing_report, entry):
    """取消编号仅收起进度框。先确认的自动导出仍须先于下一次手动导出。"""
    old, new, make, _, _ = finishing_report
    scan = ControlledWorker()
    with (
        patch.object(report_jobs, "NumberingWorker", return_value=scan),
        patch.object(ReportDialog, "exec", return_value=ReportDialog.DialogCode.Accepted) as options,
    ):
        window.issue_panel.pass_btn.click()
        options.assert_called_once()
        window.check_issue_numbers()
        _click_cancel(window, "检查问题编号")
        old.succeeded.emit(ReportResult(kind="cancelled"))
        old.finish()
        window.activateWindow()
        app.processEvents()
        assert scan.running and scan.cancelled and not new.running
        window.statusBar().clearMessage()
        if entry == "button":
            window.action_report.trigger()
        else:
            QTest.keyClick(window, Qt.Key.Key_R, Qt.KeyboardModifier.ControlModifier)
        assert make.call_count == 1 and not new.running
        assert not window.action_report.isEnabled()
        if entry == "shortcut":
            assert "编号" in window.statusBar().currentMessage()
        options.assert_called_once()
        scan.finish()
        assert new.running and make.call_count == 2
        assert not window.action_report.isEnabled()
        new.succeeded.emit(ReportResult(kind="cancelled"))
        new.finish()
        assert window.action_report.isEnabled()
        options.return_value = ReportDialog.DialogCode.Rejected
        window.action_report.trigger()
        assert options.call_count == 2


def test_manual_report_rechecks_numbering_after_options_dialog(window, finishing_report):
    old, _, make, _, _ = finishing_report
    old.succeeded.emit(ReportResult(kind="cancelled"))
    old.finish()
    scan = ControlledWorker()

    def start_scan(dialog):
        window.check_issue_numbers()
        return ReportDialog.DialogCode.Accepted

    with (
        patch.object(report_jobs, "NumberingWorker", return_value=scan),
        patch.object(ReportDialog, "exec", start_scan),
    ):
        window.generate_report_dialog()
        _click_cancel(window, "检查问题编号")
        scan.finish()
        make.assert_called_once()
        assert "编号" in window.statusBar().currentMessage()
        assert window.action_report.isEnabled()


def test_report_shortcut_during_pdf_write_skips_options_and_reports_busy(window, finishing_report):
    old, _, make, _, _ = finishing_report
    window.activateWindow()
    app.processEvents()
    window.statusBar().clearMessage()
    with patch.object(ReportDialog, "exec", return_value=ReportDialog.DialogCode.Rejected) as options:
        QTest.keyClick(window, Qt.Key.Key_R, Qt.KeyboardModifier.ControlModifier)
        options.assert_not_called()
        assert "正在生成返修单" in window.statusBar().currentMessage()
        assert not window.action_report.isEnabled()
        old.succeeded.emit(ReportResult(kind="cancelled"))
        old.finish()
        assert window.action_report.isEnabled()
        make.assert_called_once()


def test_load_result_during_save_error_cannot_replace_unsaved_task(opened, tmp_path):
    """保存错误弹窗会继续处理事件。迟到的加载结果不得覆盖旧任务。"""
    task, doc = opened.task, opened.viewer.document
    rel, layer = task.current_file, task.current_layer
    assert opened.save_task()
    progress = opened.progress_file_path()
    before = progress.read_bytes()
    recent = list(opened.recent_manager.paths)
    folder = tmp_path / "next"
    folder.mkdir()
    path = folder / "002.psd"
    shutil.copy2(tmp_path / "001.psd", path)
    next_task, _ = persistence.create_task_folder(folder, [path])
    worker = ControlledWorker()
    opened.issue_panel.pass_btn.click()
    assert task.status_of(rel, layer) == PASSED
    with patch.object(mw, "TaskLoadWorker", return_value=worker):
        opened.open_folder(folder)

    def deliver():
        worker.succeeded.emit(TaskLoadResult(kind="ok", task=next_task, base_dir=folder))
        worker.finish()

    def show_warning(*args):
        QTimer.singleShot(0, deliver)
        app.processEvents()

    with patch.object(persistence, "save_task", side_effect=OSError("磁盘空间不足")), patch.object(
        QMessageBox, "warning", side_effect=show_warning
    ) as warning:
        assert not opened.close()
        warning.assert_called_once()
    assert opened.isVisible() and opened.task is task and opened.viewer.document is doc
    assert worker.cancelled and opened.action_open_folder.isEnabled()
    assert task.status_of(rel, layer) == PASSED
    assert opened.recent_manager.paths == recent
    assert progress.read_bytes() == before
    assert not persistence.progress_path_for_folder(folder).exists()
    assert opened.close()
    assert persistence.load_task(progress).status_of(rel, layer) == PASSED


def test_preloader_timeout_keeps_task_and_resumes_queued_navigation(window, tmp_path):
    """解码尚未返回时关任务。超时后用户切页，原线程退出后应继续处理新页。"""
    folder = tmp_path / "chapter"
    folder.mkdir()
    for name in ("001.psd", "002.psd"):
        shutil.copy2(Path(__file__).parent / "data/chapter01/001.psd", folder / name)
    decoding = threading.Event()
    release = threading.Event()
    original = mw.PSDDocument.prepare_merged

    def pause_first(doc):
        if doc.path.name == "001.psd":
            decoding.set()
            release.wait(30)
        original(doc)

    with patch.object(mw.PSDDocument, "prepare_merged", pause_first):
        try:
            window.open_folder(folder)
            _wait_until(decoding.is_set)
            task = window.task
            with patch.object(PreloadWorker, "wait", return_value=False), patch.object(
                QMessageBox, "warning"
            ) as warning:
                window.close_task()
                assert "预加载" in warning.call_args.args[2]
            assert window.task is task and window.action_close.isEnabled()
            window.file_panel.list_widget.setCurrentRow(1)
        finally:
            release.set()
        _wait_until(
            lambda: window.viewer.document is not None
            and window.viewer.document.path.name == "002.psd"
        )
    assert task.current_file == "002.psd"
    window.close_task()
    assert window.task is None and window.viewer.document is None


@pytest.fixture
def pending_page(window, tmp_path):
    """第八页在预加载范围外。暂停前台打开，测试可择时投递真实线程的完成信号。"""
    from PIL import Image
    from psd_tools import PSDImage
    from psd_tools.api.layers import PixelLayer

    from mangaproof.position_modes import POSITION_FAST

    folder = tmp_path / "chapter"
    folder.mkdir()
    canvas = Image.new("RGBA", (32, 32), "white")
    page = PSDImage.frompil(canvas)
    PixelLayer.frompil(canvas, page, name="bg")
    PixelLayer.frompil(Image.new("RGBA", (8, 8), "black"), page, name="text")
    page.save(folder / "001.psd")
    for n in range(2, 9):
        shutil.copy2(folder / "001.psd", folder / f"{n:03}.psd")
    window.settings.position_mode = POSITION_FAST
    window.open_folder(folder)
    _wait_until(lambda: window.current_doc is not None)
    assert window.position.file == "001.psd"
    worker = window.findChild(PreloadWorker)
    with (
        patch.object(PreloadDriver, "submit") as submit,
        patch.object(preload, "PSDDocument", wraps=mw.PSDDocument) as parse,
        patch.object(QMessageBox, "warning") as warning,
    ):
        window.file_panel.set_current_row(7)
        submit.assert_called_once()
        job = submit.call_args.args[0].job
        assert (job.file, job.layer_id) == ("008.psd", "")
        assert window.current_doc.path.name == "001.psd"
        yield window, worker, submit, parse
        warning.assert_not_called()


def test_report_cleanup_keeps_pending_page(pending_page, tmp_path):
    """返修单清理窗口外资源时，等待打开的远页不能被释放后再解析。"""
    window, worker, submit, parse = pending_page
    report = ControlledWorker()
    with patch.object(report_jobs, "ReportWorker", return_value=report), patch.object(
        QMessageBox, "information"
    ):
        window.generate_report_dialog()
        report.succeeded.emit(ReportResult(kind="ok", path=tmp_path / "written.pdf"))
        report.finish()
    worker.task_done.emit(submit.call_args.args[0].job, True, None)
    assert window.viewer.document.path.name == "008.psd"
    paths = [call.args[0].name for call in parse.call_args_list]
    assert paths.count("008.psd") == 1


@pytest.mark.parametrize("cancel", ["ready_layer", "dialog", "original_row"])
def test_cancel_page_and_allow_same_page_retry(pending_page, cancel):
    window, worker, submit, parse = pending_page
    if cancel == "ready_layer":
        window.next_layer()
    elif cancel == "dialog":
        _click_cancel(window, "切换 PSD")
    else:
        window.file_panel.set_current_row(0)
    worker.task_done.emit(submit.call_args.args[0].job, True, None)
    expected_layer = 1 if cancel == "ready_layer" else 0
    assert window.task.current_file == "001.psd" and window.position.index == expected_layer
    assert window.file_panel.list_widget.currentRow() == 0
    assert window.layer_panel.list_widget.currentRow() == expected_layer

    window.file_panel.set_current_row(7)
    assert submit.call_count == 2
    # 取消后回到第一页的保留范围，远页应已释放，这次重试会重新创建文档。
    assert sum(call.args[0].name == "008.psd" for call in parse.call_args_list) == 2
    worker.task_done.emit(submit.call_args.args[0].job, True, None)
    assert window.viewer.document.path.name == window.task.current_file == "008.psd"


def test_file_commit_interrupts_comparison_restarted_during_open(pending_page):
    window, worker, submit, _ = pending_page
    _wait_until(lambda: window.current_doc.bg_image() is not None)
    window.toggle_compare()
    assert window.action_compare.isChecked()
    worker.task_done.emit(submit.call_args.args[0].job, True, None)
    assert window.viewer.document.path.name == "008.psd"
    assert not window.action_compare.isChecked()
    assert window.viewer.source == mw.SOURCE_MERGED


@pytest.mark.parametrize("success", [True, False])
def test_retry_rejects_late_result_for_same_file(pending_page, success):
    window, worker, submit, _ = pending_page
    _click_cancel(window, "切换 PSD")
    window.file_panel.set_current_row(7)
    assert submit.call_count == 2
    old = QImage(2, 2, QImage.Format.Format_RGBA8888)
    worker.task_done.emit(submit.call_args_list[0].args[0].job, success, old)
    assert window.position.file == window.task.current_file == "001.psd"
    assert any(d.isVisible() for d in window.findChildren(QProgressDialog))
    with patch.object(window.viewer, "inject_qimage", wraps=window.viewer.inject_qimage) as inject:
        worker.task_done.emit(submit.call_args.args[0].job, True, None)
        assert not any(call.args[2] is old for call in inject.call_args_list)
    assert window.position.file == window.task.current_file == "008.psd"
