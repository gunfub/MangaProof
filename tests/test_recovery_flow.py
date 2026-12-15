# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""主窗口实验性恢复流程集成测试（offscreen）。"""

from __future__ import annotations

import os
import shutil
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).parent.parent))

from PySide6.QtWidgets import QApplication, QMessageBox

import mangaproof.ui.main_window as mw
from mangaproof.config.settings import SettingsManager
from mangaproof.review import persistence
from mangaproof.review.state import FAILED, PASSED
from mangaproof.ui.main_window import MainWindow
from mangaproof.ui.recovery_dialog import MismatchRecoveryDialog

app = QApplication.instance() or QApplication([])


def _copy_psds(dst: Path) -> Path:
    """恢复流程测试不依赖真实 PSD 解析：使用小文件，避免加载大 PSD 的内存开销。"""
    dst.mkdir(parents=True, exist_ok=True)
    (dst / "001.psd").write_bytes(b"fake-psd-001" * 8)
    (dst / "002.psd").write_bytes(b"fake-psd-002" * 8)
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
    _wait_until(
        lambda: window._loader is None
        and window.task is not None
    )


def _wait_idle(window: MainWindow) -> None:
    _wait_until(lambda: window._loader is None and window._load_dialog is None)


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


def _fake_dialog_class(chosen_action: str, calls: list):
    class FakeDialog:
        ACTION_RESELECT = MismatchRecoveryDialog.ACTION_RESELECT
        ACTION_CLEAR_FAILED = MismatchRecoveryDialog.ACTION_CLEAR_FAILED
        ACTION_IGNORE_DIFFERENCES = MismatchRecoveryDialog.ACTION_IGNORE_DIFFERENCES
        ACTION_ABANDON = MismatchRecoveryDialog.ACTION_ABANDON
        ACTION_CANCEL = MismatchRecoveryDialog.ACTION_CANCEL

        def __init__(self, reason, failures, parent=None):
            self.reason = reason
            self.failures = list(failures)
            self.chosen_action = chosen_action
            calls.append({"reason": reason, "failures": list(failures)})

        def exec(self):
            return 1

    return FakeDialog


def test_switch_off_keeps_old_mismatch_flow(tmp_path):
    folder, _task = _folder_task(tmp_path)
    _make_mismatch(folder)
    window = _window(tmp_path, experimental=False)
    try:
        with patch.object(
            window, "_ask_discard_or_reselect", return_value=False
        ) as old_dialog, patch.object(
            mw, "MismatchRecoveryDialog", side_effect=AssertionError("不应使用新弹窗")
        ), patch.object(
            QMessageBox, "warning", return_value=QMessageBox.StandardButton.Ok
        ):
            window.open_folder(folder)
            _wait_idle(window)
        assert old_dialog.call_count == 1
        assert window.task is None
    finally:
        _close_window(window)


def test_clear_failed_flow_creates_backup_and_preserves_passing_progress(tmp_path):
    folder, old_task = _folder_task(tmp_path)
    _make_mismatch(folder)
    window = _window(tmp_path, experimental=True)
    calls = []
    try:
        with patch.object(
            mw, "MismatchRecoveryDialog", _fake_dialog_class("clear_failed", calls)
        ), patch.object(
            QMessageBox, "warning", return_value=QMessageBox.StandardButton.Ok
        ) as warn:
            window.open_folder(folder)
            _wait_for_task(window)
        assert len(calls) == 1
        assert {f.relative_path for f in calls[0]["failures"]} == {"002.psd"}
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
            mw, "MismatchRecoveryDialog", _fake_dialog_class("ignore_differences", calls)
        ), patch.object(
            window, "_strong_rebind_warning", return_value=True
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
    try:
        with patch.object(
            window, "_ask_task_file_error_action", return_value="backup_new"
        ) as ask, patch.object(
            mw, "MismatchRecoveryDialog", _fake_dialog_class("cancel", calls)
        ), patch.object(
            QMessageBox, "warning", return_value=QMessageBox.StandardButton.Ok
        ):
            window.open_folder(folder)
            _wait_for_task(window)
        assert ask.call_count == 1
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
            window, "_ask_task_file_error_action", return_value="backup_new"
        ), patch.object(
            mw, "backup_progress_file", side_effect=OSError("磁盘只读")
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
            window, "_ask_discard_or_reselect", return_value=True
        ), patch.object(
            mw, "backup_progress_file", side_effect=OSError("无权限")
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
            mw, "MismatchRecoveryDialog", _fake_dialog_class("clear_failed", calls)
        ), patch(
            "mangaproof.review.recovery.build_file_records",
            side_effect=OSError("文件被占用"),
        ), patch.object(
            QMessageBox, "warning", return_value=QMessageBox.StandardButton.Ok
        ) as warn:
            window.open_folder(folder)
            _wait_until(lambda: window._loader is None)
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
