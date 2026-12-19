# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""进度写入失败时保护旧文件、清理本次临时文件并允许重试。"""

import errno
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from mangaproof.review import persistence
from mangaproof.review.state import PASSED, TaskState


@pytest.fixture
def edited_task(tmp_path):
    path = persistence.progress_path_for_folder(tmp_path)
    task = TaskState(task_type="folder", task_name="第一章")
    persistence.save_task(task, path)
    task.set_status("001.psd", "1", PASSED)
    return task, path, path.read_bytes()


def _check_progress_and_retry(task, path, original):
    assert path.read_bytes() == original
    assert list(path.parent.iterdir()) == [path]

    persistence.save_task(task, path)
    assert persistence.load_task(path) == task
    assert task.status_of("001.psd", "1") == PASSED
    assert '\n  "task_name": "第一章"' in path.read_text(encoding="utf-8")
    assert list(path.parent.iterdir()) == [path]


def test_serialization_failure_preserves_progress_and_allows_retry(edited_task):
    task, path, original = edited_task
    with patch.dict(task.integrations, {"example": {"value": object()}}), pytest.raises(TypeError):
        persistence.save_task(task, path)
    _check_progress_and_retry(task, path, original)


def test_partial_write_preserves_progress_and_allows_retry(edited_task):
    task, path, original = edited_task
    error = OSError("磁盘空间不足")

    def fail_after_write(data, stream, **kwargs):
        stream.write("{")
        raise error

    with patch.object(json, "dump", fail_after_write), pytest.raises(OSError) as raised:
        persistence.save_task(task, path)
    assert raised.value is error
    _check_progress_and_retry(task, path, original)


def test_close_flush_failure_keeps_previous_progress(edited_task):
    task, path, original = edited_task
    error = OSError(errno.ENOSPC, "刷新缓冲区失败")
    open_file = Path.open

    def open_with_failing_close(*args, **kwargs):
        stream = open_file(*args, **kwargs)
        close = stream.close

        def fail_on_close():
            close()
            raise error

        stream.close = fail_on_close
        return stream

    with patch.object(Path, "open", open_with_failing_close):
        with pytest.raises(OSError) as raised:
            persistence.save_task(task, path)
        assert raised.value is error
        # 刷新失败与序列化失败同时发生，仍应报告先发生的序列化错误。
        with patch.dict(task.integrations, {"example": {"value": object()}}), pytest.raises(TypeError):
            persistence.save_task(task, path)
    _check_progress_and_retry(task, path, original)


def test_save_fits_old_path_limit_and_leaves_reused_name_alone(edited_task):
    task, path, _ = edited_task
    replace = os.replace

    def replace_and_reuse(source, target):
        # 模拟深目录仅剩旧版文件夹进度临时名所需的 20 字节。
        source = Path(source)
        assert source.parent == path.parent
        if len(source.name.encode("ascii")) > len(".mangaproof.json.tmp"):
            raise OSError(errno.ENAMETOOLONG, "路径过长")
        replace(source, target)
        source.write_bytes(b"next save")

    with patch.object(os, "replace", replace_and_reuse):
        persistence.save_task(task, path)
    assert persistence.load_task(path) == task
    reused, = set(path.parent.iterdir()) - {path}
    assert reused.read_bytes() == b"next save"


def test_save_leaves_existing_temp_file_untouched(edited_task):
    task, path, original = edited_task
    sibling = path.with_name(path.name + ".tmp")
    sibling.write_bytes(b"another save")
    error = PermissionError("目标文件被占用")
    with patch.object(os, "replace", side_effect=error), pytest.raises(PermissionError) as raised:
        persistence.save_task(task, path)
    assert raised.value is error
    assert path.read_bytes() == original
    assert sibling.read_bytes() == b"another save"
    assert set(path.parent.iterdir()) == {path, sibling}

    persistence.save_task(task, path)
    assert persistence.load_task(path) == task
    assert sibling.read_bytes() == b"another save"
    assert set(path.parent.iterdir()) == {path, sibling}


def test_cleanup_error_does_not_hide_save_error(edited_task):
    task, path, original = edited_task
    error = OSError("替换失败")
    with (
        patch.object(os, "replace", side_effect=error),
        patch.object(os, "unlink", side_effect=PermissionError("无权清理")),
        pytest.raises(OSError) as raised,
    ):
        persistence.save_task(task, path)
    assert raised.value is error
    assert path.read_bytes() == original
