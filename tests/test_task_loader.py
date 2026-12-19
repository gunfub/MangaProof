# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""直接执行加载器的 run，按进度信号控制取消时机。真实线程另由 GUI 冒烟覆盖。"""

import pytest
from PIL import Image
from psd_tools import PSDImage

from mangaproof.psd.document import PSDDocument
from mangaproof.review import persistence
from mangaproof.review.recovery import ACTION_IGNORE_DIFFERENCES
from mangaproof.ui.task_loader import (
    KIND_CANCELLED,
    KIND_MISMATCH,
    KIND_NO_FILES,
    KIND_OK,
    KIND_TASK_FILE_ERROR,
    TaskLoadWorker,
    TaskRecoveryWorker,
)


def _run(worker):
    messages, results, errors = [], [], []
    worker.progress.connect(lambda *args: messages.append(args))
    worker.succeeded.connect(results.append)
    worker.failed.connect(errors.append)
    worker.run()
    assert not errors
    result, = results
    return result, messages


@pytest.fixture(params=["single", "folder"])
def selection(request, tmp_path):
    first = tmp_path / "1.psd"
    PSDImage.frompil(Image.new("RGB", (4, 4))).save(first)
    if request.param == "single":
        task, _ = persistence.create_task_single(first)
        return "single", first, persistence.progress_path_for_single(first), task
    second = tmp_path / "2.psd"
    second.write_bytes(first.read_bytes())
    task, _ = persistence.create_task_folder(tmp_path, [first, second])
    return "folder", tmp_path, persistence.progress_path_for_folder(tmp_path), task


@pytest.mark.parametrize("details", [False, True])
def test_verification_stops_at_first_error_unless_details_requested(selection, details):
    mode, path, progress, task = selection
    for record in task.files:
        record.sample_sha256 = "0" * 64
    if mode == "single":
        # 验证失败时仍需通过旧名关联原进度，不能提前绑定新文件名。
        task.files[0].relative_path = "old.psd"
    persistence.save_task(task, progress)
    before = progress.read_bytes()
    result, messages = _run(TaskLoadWorker(mode, path, collect_failures=details))

    assert result.kind == KIND_MISMATCH
    assert result.task == task
    assert not result.docs and not result.rebind
    assert "SHA-256" in result.reason
    assert sum("SHA-256" in m for _, _, m in messages) == (len(task.files) if details else 1)
    if details:
        assert result.reason == result.failures[0].detail
        assert [f.relative_path for f in result.failures] == [r.relative_path for r in task.files]
    else:
        assert result.failures == []
    assert progress.read_bytes() == before


@pytest.mark.parametrize("details", [False, True])
def test_cancel_on_verification_stops_before_parse(selection, details):
    mode, path, progress, task = selection
    persistence.save_task(task, progress)
    before = progress.read_bytes()
    worker = TaskLoadWorker(mode, path, collect_failures=details)

    def cancel(done, total, message):
        if "SHA-256" in message:
            worker.request_cancel()

    worker.progress.connect(cancel)
    result, messages = _run(worker)
    assert result.kind == KIND_CANCELLED
    assert result.task is None and not result.docs and not result.failures
    assert "SHA-256" in messages[-1][2]
    assert progress.read_bytes() == before


@pytest.mark.parametrize("recover", [False, True])
def test_already_cancelled_workers_skip_io_and_emit_only_cancelled(selection, recover):
    mode, path, progress, task = selection
    path = path.parent / "missing"
    if recover:
        worker = TaskRecoveryWorker(mode, path, ACTION_IGNORE_DIFFERENCES, task)
    else:
        worker = TaskLoadWorker(mode, path)
    worker.request_cancel()
    worker.request_cancel()
    result, messages = _run(worker)
    assert result.kind == KIND_CANCELLED and not messages and not progress.exists()


def test_invalid_progress_can_be_bypassed_without_writing(selection):
    mode, path, progress, task = selection
    if mode == "single":
        task.files *= 2
    else:
        task.task_type = "single"
    persistence.save_task(task, progress)
    before = progress.read_bytes()
    invalid, _ = _run(TaskLoadWorker(mode, path, collect_failures=True))
    assert invalid.kind == KIND_TASK_FILE_ERROR and invalid.reason
    assert invalid.task is None and not invalid.failures

    fresh, messages = _run(TaskLoadWorker(mode, path, force_fresh=True))
    assert fresh.kind == KIND_OK and fresh.task.task_type == mode
    assert fresh.task.task_id != task.task_id and not fresh.rebind
    assert set(fresh.docs) == set(fresh.layer_ids_by_file) == set(fresh.layer_names_by_file)
    assert isinstance(fresh.docs["1.psd"], PSDDocument)
    assert messages[-1][2] == "加载完成"
    assert progress.read_bytes() == before


def test_empty_folder_before_reading_progress(tmp_path):
    persistence.progress_path_for_folder(tmp_path).write_text("{", encoding="utf-8")
    result, messages = _run(TaskLoadWorker("folder", tmp_path))
    assert result.kind == KIND_NO_FILES
    assert len(messages) == 1 and "扫描 PSD" in messages[0][2]


@pytest.mark.parametrize("saved_index", [0, 9])
@pytest.mark.parametrize("android", [False, True])
def test_unreadable_initial_page_keeps_window_around_first_success(tmp_path, saved_index, android):
    from mangaproof.utils.platform import PlatformFacts, use_platform

    files = [tmp_path / f"{i}.psd" for i in range(10)]
    for i, path in enumerate(files):
        if i < 4 or i == saved_index:
            path.write_bytes(b"not a PSD")
        else:
            PSDImage.frompil(Image.new("RGB", (4, 4))).save(path)
    task, _ = persistence.create_task_folder(tmp_path, files)
    task.current_file = files[saved_index].name
    persistence.save_task(task, persistence.progress_path_for_folder(tmp_path))

    platform = (
        PlatformFacts("linux", "aarch64", qt_os_type="Android")
        if android else PlatformFacts("linux", "amd64")
    )
    with use_platform(platform):
        result, _ = _run(TaskLoadWorker("folder", tmp_path))
    try:
        assert result.kind == KIND_OK
        expected = {"4.psd", "5.psd"} if android else {"4.psd", "5.psd", "6.psd", "7.psd"}
        assert set(result.docs) == expected
        assert all(name in result.layer_ids_by_file for name in result.docs)
        assert files[saved_index].name not in result.layer_ids_by_file
        assert [msg.split("：")[0] for msg in result.file_errors] == [
            path.name for i, path in enumerate(files) if i < 4 or i == saved_index
        ]
    finally:
        for doc in result.docs.values():
            doc.release()


@pytest.mark.parametrize("recover", [False, True])
def test_worker_uses_preload_window_from_creation_thread(tmp_path, recover):
    """加载和恢复进入没有 UI 上下文的线程后也应只保留 Android 的三页。"""
    from mangaproof.utils.platform import PlatformFacts, use_platform

    files = [tmp_path / f"{i}.psd" for i in range(7)]
    for file in files:
        PSDImage.frompil(Image.new("RGB", (4, 4))).save(file)
    task, _ = persistence.create_task_folder(tmp_path, files)
    task.current_file = "3.psd"
    persistence.save_task(task, persistence.progress_path_for_folder(tmp_path))
    with use_platform(PlatformFacts("linux", "aarch64", qt_os_type="Android")):
        if recover:
            worker = TaskRecoveryWorker("folder", tmp_path, ACTION_IGNORE_DIFFERENCES, task)
        else:
            worker = TaskLoadWorker("folder", tmp_path)
    with use_platform(PlatformFacts("linux", "amd64")):
        result, _ = _run(worker)
    try:
        assert result.kind == KIND_OK
        assert set(result.docs) == {"2.psd", "3.psd", "4.psd"}
    finally:
        for doc in result.docs.values():
            doc.release()
