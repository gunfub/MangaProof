# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""主窗口实验性恢复流程集成测试（offscreen）。"""

from __future__ import annotations

import os
import shutil
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image
from psd_tools import PSDImage

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).parent.parent))

from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QApplication, QLabel, QMessageBox, QProgressDialog, QPushButton

from mangaproof.config.settings import SettingsManager
from mangaproof.review import persistence, recovery
from mangaproof.review.state import FAILED, PASSED
from mangaproof.storage import picker
from mangaproof.ui import task_loader
from mangaproof.ui.main_window import MainWindow
from mangaproof.ui.recovery_dialog import MismatchRecoveryDialog
from mangaproof.utils import hashing

app = QApplication.instance() or QApplication([])


def _copy_psds(dst: Path) -> Path:
    """用小尺寸零图层 PSD 走完整解析，不依赖损坏文件也能打开任务。"""
    dst.mkdir(parents=True, exist_ok=True)
    for index in (1, 2):
        image = Image.new("RGBA", (32, 32), (index * 50, 80, 120, 255))
        PSDImage.frompil(image).save(dst / f"{index:03}.psd")
    return dst


def _folder_task(root: Path, name: str = "chapter"):
    folder = _copy_psds(root / name)
    files = sorted(folder.glob("*.psd"))
    task, _ = persistence.create_task_folder(folder, files)
    task.set_status("001.psd", "l1", PASSED)
    task.set_status("001.psd", "l2", FAILED)
    task.set_status("002.psd", "l1", PASSED)
    task.add_issue("001.psd", "l2", "layer-a", "其它", "", (1, 2, 3, 4))
    task.add_issue("002.psd", "l1", "layer-b", "其它", "", (5, 6, 7, 8))
    task.current_file = "002.psd"
    task.current_layer = "l1"
    task.integrations = {
        "poprako": {
            "chapter_id": "chapter-1",
            "pages": {"001.psd": "page-1", "002.psd": "page-2"},
        }
    }
    persistence.save_task(task, persistence.progress_path_for_folder(folder))
    return folder, task


def _make_mismatch(folder: Path) -> None:
    """删除抽样文件 002，并加入一个新文件 003（触发验证失败后可用于恢复）。"""
    (folder / "002.psd").unlink()
    shutil.copy2(folder / "001.psd", folder / "003.psd")


def _window(tmp_path: Path, experimental: bool) -> MainWindow:
    sm = SettingsManager(tmp_path / "settings.json")
    sm.settings.experimental_mismatch_recovery = experimental
    window = MainWindow(sm)
    window.resize(1100, 760)
    window.show()
    app.processEvents()
    return window


def _wait_until(cond, timeout_s: float = 60.0) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if cond():
            return
        app.processEvents()
        time.sleep(0.02)
    assert cond(), "等待条件超时"


def _wait_for_task(window: MainWindow) -> None:
    _wait_until(lambda: window.action_open_folder.isEnabled() and window.task is not None)


def _wait_idle(window: MainWindow) -> None:
    _wait_until(window.action_open_folder.isEnabled)
    assert not any(
        d.isVisible() and d.windowTitle() in ("打开任务", "恢复任务")
        for d in window.findChildren(QProgressDialog)
    )


def _close_window(window: MainWindow) -> None:
    with patch.object(
        QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
    ), patch.object(
        QMessageBox, "warning", return_value=QMessageBox.StandardButton.Ok
    ):
        window.close_task()
        window.close()
        window.deleteLater()
    app.processEvents()


def _answer_mismatch(label: str, calls: list):
    def answer(dialog):
        table = dialog.failure_table
        calls.append({
            "reason": dialog.findChild(QLabel, "mismatchReason").text(),
            "failures": [
                (table.item(i, 0).text(), table.item(i, 1).text())
                for i in range(table.rowCount())
            ] if table is not None else [],
        })
        return _click_button(dialog, label)

    return answer


def _click_button(dialog, label):
    next(b for b in dialog.findChildren(QPushButton) if b.text() == label).click()
    return 1


def test_switch_off_keeps_old_mismatch_flow(tmp_path):
    folder, _task = _folder_task(tmp_path)
    _make_mismatch(folder)
    window = _window(tmp_path, experimental=False)
    try:
        with patch.object(
            QMessageBox, "exec", return_value=QMessageBox.StandardButton.Cancel
        ) as old_dialog, patch.object(
            MismatchRecoveryDialog, "exec", side_effect=AssertionError("不应使用新弹窗")
        ), patch.object(
            QMessageBox, "warning", return_value=QMessageBox.StandardButton.Ok
        ):
            window.open_folder(folder)
            _wait_idle(window)
        assert old_dialog.call_count == 1
        assert window.task is None
    finally:
        _close_window(window)


@pytest.mark.parametrize("prompt", ["legacy", "experimental", "corrupt", "rebind"])
def test_repeated_cancel_releases_prompt_and_failure_table(tmp_path, prompt):
    folder, task = _folder_task(tmp_path)
    progress = persistence.progress_path_for_folder(folder)
    if prompt == "rebind":
        task.source = str(tmp_path / "previous")
        persistence.save_task(task, progress)
    elif prompt == "corrupt":
        progress.write_bytes(b"{broken")
    else:
        _make_mismatch(folder)
    before = progress.read_bytes()
    window = _window(tmp_path, experimental=prompt == "experimental")
    destroyed = []

    def cancel(dialog):
        dialog.destroyed.connect(lambda: destroyed.append("dialog"))
        if isinstance(dialog, MismatchRecoveryDialog):
            dialog.failure_table.destroyed.connect(lambda: destroyed.append("table"))
        return _click_button(dialog, "取消")

    try:
        with patch.object(QMessageBox, "exec", cancel), patch.object(
            MismatchRecoveryDialog, "exec", cancel
        ):
            for count in range(1, 4):
                window.open_folder(folder)
                _wait_idle(window)
                app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                assert destroyed.count("dialog") == count
                assert destroyed.count("table") == (count if prompt == "experimental" else 0)
                assert not window.findChildren(MismatchRecoveryDialog)
                assert not window.findChildren(QMessageBox)
        assert window.task is None and not window.recent_manager.paths
        assert progress.read_bytes() == before
    finally:
        _close_window(window)


@pytest.mark.parametrize("experimental", [False, True])
def test_hash_read_error_offers_verification_prompt_and_cancel_keeps_progress(tmp_path, experimental):
    folder, _ = _folder_task(tmp_path)
    progress = persistence.progress_path_for_folder(folder)
    before = progress.read_bytes()
    window = _window(tmp_path, experimental=experimental)
    legacy, details = [], []

    def cancel(dialog):
        legacy.append((dialog.windowTitle(), dialog.text()))
        return _click_button(dialog, "取消")

    try:
        with patch.object(hashing, "file_sha256", side_effect=OSError("权限不足")), patch.object(
            QMessageBox, "exec", cancel
        ), patch.object(QMessageBox, "critical") as fatal, patch.object(
            MismatchRecoveryDialog, "exec", _answer_mismatch("取消", details)
        ):
            window.open_folder(folder)
            _wait_idle(window)
        fatal.assert_not_called()
        reason = "无法读取 001.psd：权限不足"
        if experimental:
            assert not legacy and len(details) == 1 and details[0]["reason"] == f"验证失败原因：{reason}"
            assert details[0]["failures"] == [
                ("001.psd", "无法读取"),
                ("002.psd", "无法读取"),
            ]
        else:
            assert not details and len(legacy) == 1
            assert legacy[0][0] == "进度文件验证失败" and reason in legacy[0][1]
        assert window.task is None and not window.recent_manager.paths
        assert progress.read_bytes() == before
        assert not list(folder.glob(".mangaproof.json.bak-*"))
    finally:
        _close_window(window)


@pytest.mark.parametrize("prompt", ["legacy", "experimental", "corrupt"])
@pytest.mark.parametrize("action", ["nested_open", "reselect", "close"])
def test_load_question_keeps_its_target_and_allows_explicit_reselection(tmp_path, prompt, action):
    folder, _ = _folder_task(tmp_path)
    _make_mismatch(folder)
    progress = persistence.progress_path_for_folder(folder)
    if prompt == "corrupt":
        progress.write_text("{broken", encoding="utf-8")
    before = progress.read_bytes()
    other, other_task = _folder_task(tmp_path, "other")
    window = _window(tmp_path, experimental=prompt == "experimental")
    attempts = []

    def answer(dialog):
        attempts.append(dialog.windowTitle())
        if action == "nested_open":
            # 弹窗内允许事件循环把另一次加载一直处理到结束。
            window.open_folder(other)
            _wait_until(window.action_open_folder.isEnabled)
        elif action == "close":
            window.close()
        if action == "reselect":
            label = "重新选择"
        elif prompt == "corrupt":
            label = "备份后新建任务"
        else:
            label = "放弃进度，新建任务"
        return _click_button(dialog, label)

    try:
        with patch.object(QMessageBox, "exec", answer), patch.object(
            MismatchRecoveryDialog, "exec", answer
        ), patch.object(picker, "pick_folder", return_value=str(other)) as pick:
            window.open_folder(folder)
            _wait_idle(window)
        assert len(attempts) == 1 and pick.call_count == int(action == "reselect")
        assert not list(other.glob(".mangaproof.json.bak-*"))
        if action == "nested_open":
            assert window.recent_manager.paths == [str(folder)]
            assert window.progress_file_path() == progress
            backup, = folder.glob(".mangaproof.json.bak-*")
            assert backup.read_bytes() == before
        else:
            assert progress.read_bytes() == before
            assert not list(folder.glob(".mangaproof.json.bak-*"))
            if action == "reselect":
                assert window.task.task_id == other_task.task_id
                assert window.recent_manager.paths == [str(other)]
            else:
                assert not window.isVisible() and window.task is None
                assert not window.recent_manager.paths
    finally:
        _close_window(window)


@pytest.mark.parametrize("close_during_pick", [False, True])
def test_single_reselect_keeps_picker_target_and_discards_answers_after_close(
    tmp_path, close_during_pick,
):
    folder = _copy_psds(tmp_path / "single")
    bad, target = sorted(folder.glob("*.psd"))
    progress = persistence.progress_path_for_single(bad)
    progress.write_bytes(b"{bad")
    window = _window(tmp_path, experimental=True)

    def choose(parent):
        if close_during_pick:
            window.close()
        else:
            window.open_folder(folder)
        return str(target)

    try:
        with patch.object(
            QMessageBox, "exec", lambda box: _click_button(box, "重新选择")
        ), patch.object(picker, "pick_psd_file", choose):
            window.open_single(bad)
            _wait_idle(window)
        assert progress.read_bytes() == b"{bad" and not list(folder.glob("*.bak-*"))
        if close_during_pick:
            assert not window.isVisible() and window.task is None
            assert not window.recent_manager.paths
        else:
            assert window.progress_file_path() == persistence.progress_path_for_single(target)
            assert window.recent_manager.paths == [str(target)]
        assert not persistence.progress_path_for_folder(folder).exists()
    finally:
        _close_window(window)


def test_clear_failed_flow_creates_backup_and_preserves_passing_progress(tmp_path):
    folder, old_task = _folder_task(tmp_path)
    _make_mismatch(folder)
    window = _window(tmp_path, experimental=True)
    calls = []
    try:
        with patch.object(
            MismatchRecoveryDialog, "exec", _answer_mismatch("仅清除失败文件的进度", calls)
        ), patch.object(
            QMessageBox, "warning", return_value=QMessageBox.StandardButton.Ok
        ) as warn:
            window.open_folder(folder)
            _wait_for_task(window)
        assert len(calls) == 1
        assert calls[0]["failures"] == [("002.psd", "缺失")]
        assert [r.relative_path for r in window.task.files] == [
            "001.psd", "003.psd"
        ]
        assert window.task.task_id == old_task.task_id
        assert window.task.source == str(folder.resolve())
        assert window.task.integrations == old_task.integrations
        assert window.task.reviews.get("001.psd|l1") == PASSED
        assert window.task.reviews.get("001.psd|l2") == FAILED
        assert all(not key.startswith("002.psd|") for key in window.task.reviews)
        assert [issue.file for issue in window.task.issues] == ["001.psd"]
        assert all(not key.startswith("003.psd|") for key in window.task.reviews)
        assert persistence.verify_folder_report(
            window.task, sorted(folder.glob("*.psd")), folder
        ).ok
        backups = list(folder.glob(".mangaproof.json.bak-*"))
        assert backups, "恢复前应创建副本备份"
        saved = persistence.load_task(persistence.progress_path_for_folder(folder))
        assert saved.task_id == old_task.task_id
        assert not any(
            title == "已忽略差异恢复任务" for _parent, title, *_ in warn.call_args_list
        )
    finally:
        _close_window(window)


def test_ignore_differences_flow_rebind_update_source_and_summary(tmp_path):
    folder, old_task = _folder_task(tmp_path, name="chapter_old")
    _make_mismatch(folder)
    new_folder = folder.rename(tmp_path / "chapter_new")
    window = _window(tmp_path, experimental=True)
    calls = []
    try:
        with patch.object(
            MismatchRecoveryDialog, "exec", _answer_mismatch("忽略差异并保留全部进度", calls)
        ), patch.object(
            QMessageBox, "exec", return_value=QMessageBox.StandardButton.Yes
        ) as rebind, patch.object(
            QMessageBox, "warning", return_value=QMessageBox.StandardButton.Ok
        ) as warn:
            window.open_folder(new_folder)
            _wait_for_task(window)
        assert rebind.call_count == 1
        assert [r.relative_path for r in window.task.files] == [
            "001.psd", "003.psd"
        ]
        assert window.task.task_id == old_task.task_id
        assert window.task.source == str(new_folder.resolve())
        assert window.task.reviews.get("001.psd|l1") == PASSED
        assert window.task.reviews.get("001.psd|l2") == FAILED
        assert all(not key.startswith("002.psd|") for key in window.task.reviews)
        assert all(not key.startswith("003.psd|") for key in window.task.reviews)
        assert [issue.file for issue in window.task.issues] == ["001.psd"]
        assert window.task.integrations == old_task.integrations
        assert persistence.verify_folder_report(
            window.task, sorted(new_folder.glob("*.psd")), new_folder
        ).ok
        assert list(new_folder.glob(".mangaproof.json.bak-*"))
        summary_calls = [
            call for call in warn.call_args_list
            if call.args and call.args[1] == "已忽略差异恢复任务"
        ]
        assert len(summary_calls) == 1
        assert "002.psd" in summary_calls[0].args[2]
        assert "本次恢复未经过身份验证" in summary_calls[0].args[2]
    finally:
        _close_window(window)


def test_corrupt_progress_file_offers_three_options_without_experimental(tmp_path):
    folder = _copy_psds(tmp_path / "chapter")
    progress = persistence.progress_path_for_folder(folder)
    progress.write_text("{broken", encoding="utf-8")
    window = _window(tmp_path, experimental=True)
    calls = []
    prompts = []

    def ask(box):
        prompts.append(box.windowTitle())
        return _click_button(box, "备份后新建任务")

    try:
        with patch.object(
            QMessageBox, "exec", ask
        ), patch.object(
            MismatchRecoveryDialog, "exec", _answer_mismatch("取消", calls)
        ), patch.object(
            QMessageBox, "warning", return_value=QMessageBox.StandardButton.Ok
        ):
            window.open_folder(folder)
            _wait_for_task(window)
        assert prompts == ["进度文件读取失败"]
        assert calls == [], "损坏进度文件不应出现实验性恢复选项"
        assert [r.relative_path for r in window.task.files] == [
            "001.psd", "002.psd"
        ]
        backups = list(folder.glob(".mangaproof.json.bak-*"))
        assert len(backups) == 1
        assert backups[0].read_text(encoding="utf-8") == "{broken"
        window.save_task()
        assert persistence.load_task(progress).task_id == window.task.task_id
    finally:
        _close_window(window)


def test_corrupt_progress_file_backup_failure_aborts(tmp_path):
    folder = _copy_psds(tmp_path / "chapter")
    progress = persistence.progress_path_for_folder(folder)
    progress.write_text("{broken", encoding="utf-8")
    window = _window(tmp_path, experimental=False)
    try:
        with patch.object(
            QMessageBox, "exec", lambda box: _click_button(box, "备份后新建任务")
        ), patch.object(
            persistence, "backup_progress_file", side_effect=OSError("磁盘只读")
        ), patch.object(
            QMessageBox, "warning", return_value=QMessageBox.StandardButton.Ok
        ) as warn:
            window.open_folder(folder)
            _wait_idle(window)
            app.processEvents()
        assert window.task is None
        assert progress.read_text(encoding="utf-8") == "{broken"
        assert any(
            call.args and call.args[1] == "备份失败"
            for call in warn.call_args_list
        )
    finally:
        _close_window(window)


def test_backup_failure_aborts_existing_abandon_action(tmp_path):
    folder, _task = _folder_task(tmp_path)
    _make_mismatch(folder)
    progress = persistence.progress_path_for_folder(folder)
    before = progress.read_bytes()
    window = _window(tmp_path, experimental=False)
    try:
        with patch.object(
            QMessageBox, "exec", lambda box: _click_button(box, "放弃进度，新建任务")
        ), patch.object(
            persistence, "backup_progress_file", side_effect=OSError("无权限")
        ), patch.object(
            QMessageBox, "warning", return_value=QMessageBox.StandardButton.Ok
        ) as warn:
            window.open_folder(folder)
            _wait_idle(window)
            app.processEvents()
        assert window.task is None
        assert progress.read_bytes() == before
        assert any(
            call.args and call.args[1] == "备份失败"
            for call in warn.call_args_list
        )
    finally:
        _close_window(window)


def test_recovery_read_error_aborts_without_changing_progress(tmp_path):
    folder, _task = _folder_task(tmp_path)
    _make_mismatch(folder)
    progress = persistence.progress_path_for_folder(folder)
    before = progress.read_bytes()
    window = _window(tmp_path, experimental=True)
    calls = []
    try:
        with patch.object(
            MismatchRecoveryDialog, "exec", _answer_mismatch("仅清除失败文件的进度", calls)
        ), patch.object(
            recovery, "build_file_records",
            side_effect=OSError("文件被占用"),
        ), patch.object(
            QMessageBox, "warning", return_value=QMessageBox.StandardButton.Ok
        ) as warn:
            window.open_folder(folder)
            _wait_idle(window)
            app.processEvents()
        assert window.task is None
        assert progress.read_bytes() == before
        assert any(
            call.args and call.args[1] == "恢复失败"
            for call in warn.call_args_list
        )
        assert list(folder.glob(".mangaproof.json.bak-*"))
    finally:
        _close_window(window)


@pytest.mark.parametrize("action", ["close", "cancel"])
def test_close_between_recovery_result_and_thread_exit(tmp_path, action):
    """重建已产出结果但线程还没退出。关窗和取消都应阻止写回，且只回收一次。"""
    folder, _ = _folder_task(tmp_path)
    _make_mismatch(folder)
    progress = persistence.progress_path_for_folder(folder)
    before = progress.read_bytes()
    ready = threading.Event()
    release = threading.Event()
    destroyed = []

    class PausedRecovery(task_loader.TaskRecoveryWorker):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.destroyed.connect(lambda: destroyed.append(True))

        def run(self):
            super().run()
            ready.set()
            release.wait(30)

        def request_cancel(self):
            super().request_cancel()
            release.set()

    window = _window(tmp_path, experimental=True)
    try:
        with patch.object(
            MismatchRecoveryDialog, "exec", _answer_mismatch("仅清除失败文件的进度", [])
        ), patch.object(task_loader, "TaskRecoveryWorker", PausedRecovery), patch.object(
            QMessageBox, "warning"
        ) as warning:
            window.open_folder(folder)
            _wait_until(ready.is_set)
            app.processEvents()  # 让 succeeded 有机会先于 finished 到达
            assert window.task is None and not window.action_open_folder.isEnabled()
            if action == "close":
                assert window.close()
            else:
                dialog = next(d for d in window.findChildren(QProgressDialog) if d.isVisible())
                next(b for b in dialog.findChildren(QPushButton) if b.text() == "取消").click()
                _wait_idle(window)
                assert window.isVisible() and "已取消打开" in window.statusBar().currentMessage()
            app.processEvents()
            app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            warning.assert_not_called()
        assert release.is_set() and destroyed == [True]
        assert progress.read_bytes() == before
        assert window.task is None and not window.recent_manager.paths
    finally:
        release.set()
        _close_window(window)
