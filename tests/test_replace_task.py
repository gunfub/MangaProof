# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""任务替换、同路径重开和中途取消（Qt 离屏）。"""

from __future__ import annotations

import os
import shutil
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image
from psd_tools import PSDImage
from psd_tools.api.layers import PixelLayer

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox, QProgressDialog, QPushButton

from mangaproof.config.recent import RecentManager
from mangaproof.config.settings import SettingsManager
from mangaproof.psd import loader
from mangaproof.review import persistence
from mangaproof.review.state import FAILED, PASSED, STATUS_ICONS, UNREVIEWED
from mangaproof.ui import task_loader
from mangaproof.ui.main_window import MainWindow
from mangaproof.ui.preloader import PreloadWorker
from mangaproof.ui.recovery_dialog import MismatchRecoveryDialog

app = QApplication.instance() or QApplication([])


def _wait_for(condition):
    deadline = time.monotonic() + 30
    while not condition() and time.monotonic() < deadline:
        QTest.qWait(20)
    assert condition(), "等待打开或自动保存超时"


@pytest.fixture
def opened(tmp_path):
    psd = tmp_path / "001.psd"
    shutil.copy2(Path(__file__).parent / "data/chapter01/001.psd", psd)
    window = MainWindow(SettingsManager(tmp_path / "settings.json"))
    try:
        window.show()
        window.open_single(psd)
        _wait_for(lambda: window.viewer.document is not None)
        assert window.save_task()
        window.mark_fail()
        assert window.save_label.text() == "未保存"
        yield window
    finally:
        assert window.close()
        window.deleteLater()
        app.processEvents()


def _recent(window):
    paths = window.recent_manager.paths
    assert RecentManager(window.recent_manager.file_path).paths == paths
    return paths


def test_replace_during_debounce_preserves_both_tasks(opened, tmp_path):
    """同一 PSD 在单文件与文件夹任务中分别标注，验证两个进度文件。"""
    old_progress = opened.progress_file_path()
    old_id = opened.task.task_id
    key = opened.task.current_file, opened.task.current_layer
    old_doc = opened.viewer.document
    opened.toggle_redraw_mode()
    assert opened.viewer.redraw_mode
    opened.open_folder(tmp_path)
    _wait_for(lambda: opened.viewer.document not in (None, old_doc))
    assert opened.task.task_id != old_id
    assert opened.task.status_of(*key) == UNREVIEWED
    assert not opened.viewer.redraw_mode
    opened.mark_pass()
    assert opened.save_task()
    single = persistence.load_task(old_progress)
    folder = persistence.load_task(persistence.progress_path_for_folder(tmp_path))
    assert single.task_id == old_id and single.status_of(*key) == FAILED
    assert folder.task_id == opened.task.task_id and folder.status_of(*key) == PASSED
    assert _recent(opened) == [str(tmp_path), str(old_doc.path)]
    # 同一路径、同一图层，旧文档的迟到解码不能填入新任务的像素缓存。
    layer = old_doc.layers[1].id
    previous = old_doc.layer_image(layer)
    current = opened.viewer.document.layer_image(layer)
    assert previous is not None and current is not None and current is not previous
    assert opened.viewer.document.layer_image(layer) is current


def test_reopen_during_debounce_reads_latest_edit(opened):
    old_doc = opened.viewer.document
    key = opened.task.current_file, opened.task.current_layer
    task_id = opened.task.task_id
    opened.recent_menu.actions()[0].trigger()
    _wait_for(lambda: opened.viewer.document not in (None, old_doc))
    assert opened.task.task_id == task_id
    assert opened.task.status_of(*key) == FAILED
    _wait_for(lambda: opened.save_label.text().startswith("已保存"))
    assert persistence.load_task(opened.progress_file_path()).status_of(*key) == FAILED
    assert _recent(opened) == [str(old_doc.path)]


def test_reopen_drops_result_if_progress_changed_after_read(opened):
    """同一路径已读盘后，旧任务的编辑和保存仍有机会在 Qt 回调中运行。"""
    old_doc = opened.viewer.document
    key = opened.task.current_file, opened.task.current_layer
    read = threading.Event()
    resume = threading.Event()

    def pause_after_read(path):
        result = persistence.load_task(path)
        read.set()
        resume.wait(30)
        return result

    with patch.object(task_loader, "load_task", pause_after_read), patch.object(
        QMessageBox, "warning"
    ) as warning:
        try:
            opened.open_single(old_doc.path)
            _wait_for(read.is_set)
            opened.issue_panel.pass_btn.click()
            assert opened.save_task()
        finally:
            resume.set()
        _wait_for(opened.action_open_psd.isEnabled)
        assert warning.call_count == 1 and "进度有更新" in warning.call_args.args[2]
    assert opened.viewer.document is old_doc and opened.task.status_of(*key) == PASSED
    assert persistence.load_task(opened.progress_file_path()).status_of(*key) == PASSED


@pytest.mark.parametrize("reopening", [False, True])
def test_save_error_blocks_replacement_and_allows_retry(opened, tmp_path, reopening):
    old_doc = opened.viewer.document
    old_task = opened.task
    progress = opened.progress_file_path()
    before = progress.read_bytes()
    load = opened.open_single if reopening else opened.open_folder
    target = old_doc.path if reopening else tmp_path
    with patch.object(persistence, "save_task", side_effect=OSError("磁盘空间不足")), patch.object(
        QMessageBox, "warning"
    ) as warning:
        load(target)
        _wait_for(opened.action_open_folder.isEnabled)
        assert warning.call_count == 1 and "磁盘空间不足" in warning.call_args.args[2]
    assert opened.task is old_task and opened.viewer.document is old_doc
    assert progress.read_bytes() == before
    assert not persistence.progress_path_for_folder(tmp_path).exists()
    assert _recent(opened) == [str(old_doc.path)]
    key = old_task.current_file, old_task.current_layer
    opened.issue_panel.pass_btn.click()
    load(target)
    _wait_for(lambda: opened.viewer.document not in (None, old_doc))
    assert persistence.load_task(progress).status_of(*key) == PASSED


def test_recovery_of_active_path_backs_up_latest_edit_before_rebuild(opened, tmp_path):
    opened.settings.experimental_mismatch_recovery = True
    old_doc = opened.viewer.document
    key = opened.task.current_file, opened.task.current_layer
    progress = opened.progress_file_path()
    # 改变文件大小触发身份不匹配，保留图层内容。
    with old_doc.path.open("ab") as file:
        file.write(b"\x00")
    with patch.object(
        MismatchRecoveryDialog, "exec", lambda dialog: dialog.ignore_btn.click()
    ), patch.object(QMessageBox, "warning") as warning:
        opened.open_single(old_doc.path)
        _wait_for(lambda: opened.viewer.document not in (None, old_doc))
        assert warning.call_count == 1 and "已忽略差异" in warning.call_args.args[1]
    backup, = tmp_path.glob(progress.name + ".bak-*")
    original = persistence.load_task(backup)
    recovered = persistence.load_task(progress)
    assert recovered.status_of(*key) == original.status_of(*key) == FAILED
    assert original.files[0].size + 1 == recovered.files[0].size == old_doc.path.stat().st_size
    assert _recent(opened) == [str(old_doc.path)]


@pytest.mark.parametrize("outcome", ["cancel", "failure"])
def test_unsuccessful_load_keeps_active_task_and_autosave(opened, tmp_path, outcome):
    old_doc = opened.viewer.document
    old_task = opened.task
    key = old_task.current_file, old_task.current_layer
    with patch.object(QMessageBox, "critical") as error:
        if outcome == "cancel":
            opened.open_folder(tmp_path)
            dialog = next(
                d for d in opened.findChildren(QProgressDialog)
                if d.isVisible() and d.windowTitle() == "打开任务"
            )
            next(b for b in dialog.findChildren(QPushButton) if b.text() == "取消").click()
        else:
            opened.open_single(tmp_path / "missing.psd")
        _wait_for(opened.action_open_folder.isEnabled)
        assert error.call_count == int(outcome == "failure")
    assert opened.task is old_task and opened.viewer.document is old_doc
    assert _recent(opened) == [str(old_doc.path)]
    assert not persistence.progress_path_for_folder(tmp_path).exists()
    _wait_for(lambda: opened.save_label.text().startswith("已保存"))
    assert persistence.load_task(opened.progress_file_path()).status_of(*key) == FAILED


@pytest.mark.parametrize("failure", ["old_save", "recovery_save", "preload_timeout", None])
def test_replace_with_recovery_respects_save_and_preload_results(opened, tmp_path, failure):
    """恢复目标必须在旧任务能安全释放后写入，写失败也要保留当前任务。"""
    opened.settings.experimental_mismatch_recovery = True
    old_doc = opened.viewer.document
    old_progress = opened.progress_file_path()
    old_task = opened.task
    key = old_task.current_file, old_task.current_layer
    target, _ = persistence.create_task_folder(tmp_path, [old_doc.path])
    target.files[0].size += 1  # 进度中的文件大小不匹配
    target.set_status(*key, PASSED)
    progress = persistence.progress_path_for_folder(tmp_path)
    persist = persistence.save_task
    persist(target, progress)
    before = progress.read_bytes()
    wait = PreloadWorker.wait

    def save(task, path):
        if path == progress:
            # 写恢复结果时旧任务已经保存，不能让回调再改判旧页。
            opened.issue_panel.pass_btn.click()
        if (failure == "old_save" and path == old_progress) or (
            failure == "recovery_save" and path == progress
        ):
            raise OSError("磁盘只读")
        persist(task, path)

    def wait_for_stop(worker, timeout):
        return False if failure == "preload_timeout" else wait(worker, timeout)

    with patch.object(
        MismatchRecoveryDialog, "exec", lambda dialog: dialog.ignore_btn.click()
    ), patch.object(persistence, "save_task", save), patch.object(
        PreloadWorker, "wait", wait_for_stop
    ), patch.object(QMessageBox, "warning") as warning, patch.object(
        QMessageBox, "critical"
    ) as error:
        opened.open_folder(tmp_path)
        _wait_for(opened.action_open_folder.isEnabled)
    backup, = tmp_path.glob(".mangaproof.json.bak-*")
    assert backup.read_bytes() == before
    assert old_task.status_of(*key) == FAILED
    if failure:
        message = error if failure == "recovery_save" else warning
        reason = "预加载" if failure == "preload_timeout" else "磁盘只读"
        assert message.call_count == 1 and reason in message.call_args.args[2]
        assert opened.task is old_task and opened.viewer.document is old_doc
        assert progress.read_bytes() == before
        assert _recent(opened) == [str(old_doc.path)]
        assert opened.save_task()
        assert persistence.load_task(old_progress).status_of(*key) == FAILED
        # 恢复写入失败时预加载已经停止，原线程必须能恢复。
        _wait_for(lambda: any(w.isRunning() for w in opened.findChildren(PreloadWorker)))
    else:
        error.assert_not_called()
        assert opened.task.task_id == target.task_id
        assert _recent(opened) == [str(tmp_path), str(old_doc.path)]
        assert persistence.load_task(old_progress).status_of(*key) == FAILED
        saved = persistence.load_task(progress)
        assert saved.status_of(*key) == PASSED
        assert saved.files[0].size == old_doc.path.stat().st_size


@pytest.mark.parametrize("accept, recover", [(True, False), (False, False), (True, True)])
def test_renamed_single_rebind_uses_selected_psd_and_sidecar(opened, tmp_path, accept, recover):
    """复制并改名的 PSD 仍在原目录内。验证、解析、批注和保存须指向副本。"""
    old = opened.viewer.document
    old_progress = opened.progress_file_path()
    layer = opened.task.current_layer
    copy = tmp_path / "002.psd"
    shutil.copy2(old.path, copy)
    progress = persistence.progress_path_for_single(copy)
    snapshot = persistence.load_task(old_progress)
    snapshot.set_status(old.path.name, layer, PASSED)
    issue = snapshot.add_issue(old.path.name, layer, "图层", "其它", "副本", (1, 2, 3, 4))
    snapshot.integrations = {"example": {"value": "原样保留"}}
    if recover:
        opened.settings.experimental_mismatch_recovery = True
        snapshot.files[0].size += 1
    persistence.save_task(snapshot, progress)
    before = progress.read_bytes()
    answer = QMessageBox.StandardButton.Yes if accept else QMessageBox.StandardButton.Cancel
    with patch.object(QMessageBox, "exec", return_value=answer) as prompt, patch.object(
        MismatchRecoveryDialog, "exec", lambda dialog: dialog.ignore_btn.click()
    ), patch.object(QMessageBox, "warning") as warning:
        opened.open_single(copy)
        _wait_for(opened.action_open_psd.isEnabled)
        prompt.assert_called_once()
        assert warning.call_count == int(recover)
    if not accept:
        assert opened.viewer.document is old
        assert progress.read_bytes() == before
        assert _recent(opened) == [str(old.path)]
        return
    _wait_for(lambda: opened.viewer.document not in (None, old))
    assert opened.viewer.document.path == copy
    assert opened.progress_file_path() == progress
    assert opened.save_task()
    assert persistence.load_task(old_progress).status_of(old.path.name, layer) == FAILED
    saved = persistence.load_task(progress)
    assert saved.source == str(copy) and saved.task_name == copy.stem
    assert saved.files[0].relative_path == saved.files[0].file_name == saved.current_file == copy.name
    assert saved.current_layer == layer and saved.status_of(copy.name, layer) == PASSED
    assert saved.status_of(old.path.name, layer) == UNREVIEWED
    assert saved.issues_for(copy.name, layer)[0].issue_id == issue.issue_id
    assert saved.integrations == snapshot.integrations
    assert _recent(opened) == [str(copy), str(old.path)]


@pytest.mark.parametrize("target_type", ["single", "folder"])
def test_other_task_type_in_sidecar_cannot_redirect_saves(opened, tmp_path, target_type):
    old = opened.viewer.document
    if target_type == "folder":
        progress = persistence.progress_path_for_folder(tmp_path)
        shutil.copy2(opened.progress_file_path(), progress)
        load, selection = opened.open_folder, tmp_path
    else:
        path = tmp_path / "copy.psd"
        shutil.copy2(old.path, path)
        progress = persistence.progress_path_for_single(path)
        wrong, _ = persistence.create_task_folder(tmp_path, [path])
        persistence.save_task(wrong, progress)
        load, selection = opened.open_single, path
    before = progress.read_bytes()
    titles = []

    def cancel(box):
        titles.append(box.windowTitle())
        return QMessageBox.StandardButton.Cancel

    with patch.object(QMessageBox, "exec", cancel):
        load(selection)
        _wait_for(opened.action_open_folder.isEnabled)
    assert titles == ["进度文件读取失败"]
    assert progress.read_bytes() == before
    assert opened.viewer.document is old and _recent(opened) == [str(old.path)]


@pytest.mark.parametrize("recover", [False, True])
def test_all_parse_failures_keep_old_task_and_target_progress(opened, tmp_path, recover):
    old = opened.viewer.document
    damaged = tmp_path / "broken.psd"
    damaged.write_bytes(b"not a PSD")
    progress = persistence.progress_path_for_single(damaged)
    if recover:
        opened.settings.experimental_mismatch_recovery = True
        task, _ = persistence.create_task_single(damaged)
        task.files[0].size += 1
        persistence.save_task(task, progress)
        before = progress.read_bytes()
    with patch.object(
        MismatchRecoveryDialog, "exec", lambda dialog: dialog.ignore_btn.click()
    ), patch.object(QMessageBox, "warning") as warning, patch.object(
        QMessageBox, "critical"
    ) as error:
        opened.open_single(damaged)
        _wait_for(opened.action_open_psd.isEnabled)
        messages = warning.call_args_list + error.call_args_list
        assert len(messages) == 1 and "无法读取该 PSD 文件" in messages[0].args[2]
    assert opened.viewer.document is old and opened.current_doc is old
    assert _recent(opened) == [str(old.path)]
    if recover:
        assert progress.read_bytes() == before
    else:
        assert not progress.exists()


def test_one_valid_zero_layer_psd_allows_partial_replacement(opened, tmp_path):
    folder = tmp_path / "partial"
    folder.mkdir()
    (folder / "broken.psd").write_bytes(b"not a PSD")
    valid = folder / "zero.psd"
    PSDImage.frompil(Image.new("RGBA", (32, 32), (32, 40, 50, 255))).save(valid)
    with patch.object(QMessageBox, "warning") as warning:
        opened.open_folder(folder)
        _wait_for(lambda: opened.viewer.document is not None and opened.viewer.document.path == valid)
        assert warning.call_count == 1 and "broken.psd" in warning.call_args.args[2]
    assert opened.current_doc.layers == []
    assert _recent(opened)[0] == str(folder)


@pytest.mark.parametrize("bad_rows", [(0,), (1,), (0, 1)])
def test_lazy_bbox_failure_during_folder_load(opened, tmp_path, monkeypatch, bad_rows):
    folder = tmp_path / "partial"
    folder.mkdir()
    paths = [folder / "1.psd", folder / "2.psd"]
    img = Image.new("RGB", (8, 8), "white")
    psd = PSDImage.frompil(img)
    PixelLayer.frompil(img, psd, name="original")
    for path in paths:
        psd.save(path)
    old = opened.current_doc
    attempts = []
    read = loader.open_psd_tools

    class BrokenLayer:
        kind = "pixel"

        @property
        def bbox(self):
            attempts.append(threading.current_thread())
            raise ValueError("损坏的 bbox")

    def open_psd(path):
        if path in paths and paths.index(path) in bad_rows:
            return [BrokenLayer()]
        return read(path)

    monkeypatch.setattr(loader, "open_psd_tools", open_psd)
    with patch.object(QMessageBox, "warning") as warning, patch.object(
        QMessageBox, "critical"
    ) as error:
        opened.open_folder(folder)
        _wait_for(opened.action_open_folder.isEnabled)
        assert len(attempts) == len(bad_rows) and threading.main_thread() not in attempts
        if len(bad_rows) == 2:
            error.assert_called_once()
            assert all(path.name in error.call_args.args[2] for path in paths)
            assert opened.viewer.document is old and _recent(opened) == [str(old.path)]
            assert not persistence.progress_path_for_folder(folder).exists()
            return

        bad, = bad_rows
        valid = paths[1 - bad]
        _wait_for(lambda: opened.current_doc is not None and opened.current_doc.path == valid)
        warning.assert_called_once()
        assert paths[bad].name in warning.call_args.args[2]
        assert _recent(opened)[0] == str(folder)
        files = opened.file_panel.list_widget
        assert files.item(bad).text() == f"{STATUS_ICONS[UNREVIEWED]} {paths[bad].name}"
        files.setCurrentRow(bad)
        assert files.currentRow() == 1 - bad and opened.viewer.document.path == valid
        assert warning.call_count == 2 and paths[bad].name in warning.call_args.args[2]
        assert len(attempts) == 1

        opened.mark_fail()
        key = opened.task.current_file, opened.task.current_layer
        progress = opened.progress_file_path()
        opened.close_task()
        assert opened.task is None and opened.viewer.document is None
        assert persistence.load_task(progress).status_of(*key) == FAILED
        opened.open_folder(folder)
        _wait_for(lambda: opened.current_doc is not None)
        assert len(attempts) == 2 and threading.main_thread() not in attempts
        assert warning.call_count == 3 and opened.viewer.document.path == valid
        assert opened.task.status_of(*key) == FAILED
        error.assert_not_called()

        # 重开后能重新探测已恢复的文件，仍保留其他页面的进度。
        monkeypatch.setattr(loader, "open_psd_tools", read)
        previous = opened.current_doc
        opened.open_folder(folder)
        _wait_for(lambda: opened.current_doc not in (None, previous))
        (opened.next_psd if bad else opened.prev_psd)()
        _wait_for(lambda: opened.current_doc.path == paths[bad])
        assert opened.task.status_of(*key) == FAILED
        assert warning.call_count == 3
        error.assert_not_called()


def test_switch_to_zero_layer_file_restores_position_after_reopen(opened, tmp_path):
    """零图层页也有工作位置，存盘时不能残留上一页的文件名或图层。"""
    zero = tmp_path / "zero.psd"
    PSDImage.frompil(Image.new("RGB", (32, 32), "white")).save(zero)
    opened.open_folder(tmp_path)
    _wait_for(lambda: opened.task.task_type == "folder" and opened.current_doc is not None)
    assert opened.task.current_layer
    opened.next_psd()
    _wait_for(lambda: opened.current_doc.path == zero)
    assert opened.save_task()
    saved = persistence.load_task(opened.progress_file_path())
    assert (saved.current_file, saved.current_layer) == (zero.name, "")
    assert not saved.reviews
    opened.close_task()
    opened.open_folder(tmp_path)
    _wait_for(lambda: opened.current_doc is not None)
    assert opened.current_doc.path == zero
    assert opened.layer_panel.list_widget.currentRow() == -1


def test_open_during_recovery_rebind_cannot_redirect_writes(opened, tmp_path):
    opened.settings.experimental_mismatch_recovery = True
    old = opened.viewer.document
    task, _ = persistence.create_task_folder(tmp_path, [old.path])
    task.source = str(tmp_path / "original")
    task.files[0].size += 1
    progress = persistence.progress_path_for_folder(tmp_path)
    persistence.save_task(task, progress)
    other = tmp_path / "other"
    other.mkdir()

    def confirm(box):
        assert "重要提醒" in box.windowTitle()
        opened.open_folder(other)
        return QMessageBox.StandardButton.Yes

    with patch.object(
        MismatchRecoveryDialog, "exec", lambda dialog: dialog.ignore_btn.click()
    ), patch.object(QMessageBox, "exec", confirm), patch.object(
        QMessageBox, "information"
    ), patch.object(QMessageBox, "warning"):
        opened.open_folder(tmp_path)
        _wait_for(opened.action_open_folder.isEnabled)
    assert not persistence.progress_path_for_folder(other).exists()
    assert opened.task.task_id == task.task_id
    assert persistence.load_task(progress).source == str(tmp_path)
    assert _recent(opened) == [str(tmp_path), str(old.path)]


def _symlink(alias, target):
    try:
        alias.symlink_to(target)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"当前平台无法创建符号链接：{exc}")


def test_single_symlink_reuses_target_progress_and_protects_alias(opened, tmp_path):
    old = opened.viewer.document
    layer = opened.task.current_layer
    task_id = opened.task.task_id
    alias = tmp_path / "alias.psd"
    _symlink(alias, old.path)
    alias_progress = persistence.progress_path_for_single(alias)
    snapshot = persistence.load_task(opened.progress_file_path())
    snapshot.set_status(old.path.name, layer, PASSED)
    persistence.save_task(snapshot, alias_progress)
    before = alias_progress.read_bytes()
    with patch.object(QMessageBox, "exec", return_value=QMessageBox.StandardButton.Yes):
        opened.open_single(alias)
        _wait_for(lambda: opened.viewer.document not in (None, old))
    assert opened.viewer.document.path == old.path
    assert opened.task.task_id == task_id and opened.task.status_of(old.path.name, layer) == FAILED
    assert opened.save_task()
    assert alias_progress.read_bytes() == before
    assert _recent(opened) == [str(old.path)]


@pytest.mark.parametrize("mode", ["new", "verified", "recover"])
def test_single_symlink_progress_survives_recent_reopen(opened, tmp_path, mode):
    old = opened.viewer.document
    layer = opened.task.current_layer
    target = tmp_path / "target.psd"
    shutil.copy2(old.path, target)
    alias = tmp_path / "alias.psd"
    _symlink(alias, target)
    progress = persistence.progress_path_for_single(target)
    alias_progress = persistence.progress_path_for_single(alias)
    if mode != "new":
        # 模拟旧版在链接旁写下的进度。
        prior = persistence.load_task(opened.progress_file_path())
        prior.files[0].relative_path = prior.files[0].file_name = prior.current_file = alias.name
        prior.source = str(target)
        prior.set_status(alias.name, layer, FAILED)
        prior.add_issue(alias.name, layer, "图层", "其它", "旧批注", (1, 2, 3, 4))
        if mode == "recover":
            opened.settings.experimental_mismatch_recovery = True
            prior.files[0].size += 1
        persistence.save_task(prior, alias_progress)
        original = alias_progress.read_bytes()

    with patch.object(QMessageBox, "exec", return_value=QMessageBox.StandardButton.Yes), patch.object(
        MismatchRecoveryDialog, "exec", lambda dialog: dialog.ignore_btn.click()
    ), patch.object(QMessageBox, "warning") as warning:
        opened.open_single(alias)
        _wait_for(lambda: opened.viewer.document not in (None, old))
        assert warning.call_count == int(mode == "recover")
    current = opened.viewer.document
    if mode == "new":
        opened.mark_fail()
    assert opened.save_task()
    assert opened.progress_file_path() == progress
    assert _recent(opened) == [str(target), str(old.path)]
    opened.recent_menu.actions()[0].trigger()
    _wait_for(lambda: opened.viewer.document not in (None, current))
    assert opened.viewer.document.path == target and opened.task.status_of(target.name, layer) == FAILED
    if mode == "new":
        assert not alias_progress.exists()
    else:
        assert alias_progress.read_bytes() == original
        assert opened.task.issues_for(target.name, layer)[0].comment == "旧批注"
        assert opened.task.source == str(target)
        if mode == "recover":
            backup, = tmp_path.glob(alias_progress.name + ".bak-*")
            assert backup.read_bytes() == original


def test_symlink_migration_keeps_target_created_during_confirmation(opened, tmp_path):
    old = opened.viewer.document
    target = tmp_path / "target.psd"
    shutil.copy2(old.path, target)
    directory = tmp_path / "links"
    directory.mkdir()
    alias = directory / "alias.psd"
    _symlink(alias, target)
    source = persistence.progress_path_for_single(alias)
    shutil.copy2(opened.progress_file_path(), source)
    before = source.read_bytes()
    destination = persistence.progress_path_for_single(target)
    other, _ = persistence.create_task_single(target)

    def confirm(box):
        persistence.save_task(other, destination)
        return QMessageBox.StandardButton.Yes

    with patch.object(QMessageBox, "exec", confirm), patch.object(QMessageBox, "critical") as error:
        opened.open_single(alias)
        _wait_for(opened.action_open_psd.isEnabled)
        assert error.call_count == 1 and "已有进度文件" in error.call_args.args[2]
    assert opened.viewer.document is old and _recent(opened) == [str(old.path)]
    assert source.read_bytes() == before
    assert persistence.load_task(destination).task_id == other.task_id
