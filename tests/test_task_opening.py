# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""用原始信号载荷验证命令、重试和写回条件，不需要 Qt 或 PSD 解析器。"""

from dataclasses import replace
from unittest.mock import Mock

import pytest

from mangaproof.review.opening import (
    Handoff, LoadExit, LoadTask, OpenChoice, OpenProblem, ReadyTask, RecoverTask, TaskLoadResult,
)
from mangaproof.review.persistence import FAILURE_MISSING, FileFailure
from mangaproof.review.session import TaskSession
from mangaproof.review.state import FileRecord, TaskState


@pytest.fixture
def load(tmp_path):
    request = TaskSession().prepare_open("folder", tmp_path, save_current=lambda: True)
    return LoadTask(request, recursive=True, experimental=True)


def _scan(folder):
    paths = ("broken.psd", "zero.psd")
    task = TaskState(task_type="folder", files=[FileRecord(rel, rel, 1) for rel in paths])
    return TaskLoadResult(
        "ok", task, folder,
        layer_ids_by_file={"zero.psd": []}, layer_names_by_file={"zero.psd": []},
        docs={"zero.psd": object()}, file_errors=["broken.psd"],
    )


@pytest.mark.parametrize("kind, experimental, has_task", [
    ("task_file_error", True, True), ("mismatch", False, True), ("mismatch", True, False),
])
def test_unavailable_recovery_cannot_be_forced(load, kind, experimental, has_task):
    load = replace(load, experimental=experimental)
    task = TaskState(task_type="folder") if has_task else None
    problem = TaskLoadResult(kind, task=task, reason="无法恢复").resolve(load)
    assert isinstance(problem, OpenProblem) and problem.unreadable == (kind == "task_file_error")
    assert problem.recoverable_task is None
    for choice in OpenChoice:
        if choice != OpenChoice.ABANDON:
            assert problem.retry(choice) is None
    fresh = problem.retry(OpenChoice.ABANDON)
    assert fresh == replace(load, force_fresh=True)
    assert fresh.request is load.request
    with pytest.raises(ValueError, match="操作不匹配"):
        TaskLoadResult(kind).resolve(fresh)


@pytest.mark.parametrize("choice", [OpenChoice.IGNORE_DIFFERENCES, OpenChoice.CLEAR_FAILED])
def test_recovery_keeps_original_request_and_rejects_unrelated_success(load, choice):
    task = TaskState(task_type="folder")
    missing = FileFailure("old.psd", FAILURE_MISSING, "缺失")
    problem = TaskLoadResult("mismatch", task, failures=[missing]).resolve(load)
    retry = problem.retry(choice)
    assert isinstance(retry, RecoverTask) and retry.request is load.request
    assert retry.recursive and retry.task is task and retry.failures == (missing,)
    assert TaskLoadResult("cancelled").resolve(retry) is LoadExit.CANCELLED
    assert TaskLoadResult("no_files").resolve(load) is LoadExit.NO_FILES
    scan = _scan(load.request.path)
    with pytest.raises(ValueError, match="操作不匹配"):
        scan.resolve(retry)
    with pytest.raises(ValueError, match="操作不匹配"):
        replace(scan, recovery_action=choice.value).resolve(load)
    candidate = replace(scan, recovery_action=choice.value).resolve(retry)
    assert isinstance(candidate, ReadyTask) and candidate.recovery == choice
    assert candidate.file_errors == ("broken.psd",)


@pytest.mark.parametrize("changes", [
    {"kind": "unknown"}, {"task": None}, {"base_dir": None}, {"layer_ids_by_file": {}},
    {"docs": {}},
    {"layer_names_by_file": {"zero.psd": ["extra"]}}, {"task": TaskState(task_type="single")},
])
def test_malformed_results_cannot_be_handed_off(load, changes):
    with pytest.raises(ValueError):
        replace(_scan(load.request.path), **changes).resolve(load)


def test_ready_task_keeps_scanned_index_and_documents_during_confirmation(load):
    scan = _scan(load.request.path)
    scan.rebind = True
    candidate = scan.resolve(load)
    scan.layer_ids_by_file["zero.psd"].append("late")
    scan.layer_names_by_file.clear()
    scan.docs.clear()
    assert candidate.confirm_rebind
    assert candidate.layer_ids_by_file == candidate.layer_names_by_file == {"zero.psd": ()}
    assert set(candidate.docs) == {"zero.psd"}


@pytest.mark.parametrize("scenario", ["stale", "blocked", "write_error", "success"])
def test_handoff_checks_revision_before_stopping_and_writing(tmp_path, scenario):
    session = TaskSession()
    current = _scan(tmp_path)
    session.bind(current.task, tmp_path, current.layer_ids_by_file, current.layer_names_by_file)
    request = session.prepare_open("folder", tmp_path, save_current=lambda: True)
    command = RecoverTask(request, False, OpenChoice.CLEAR_FAILED, current.task, ())
    candidate = replace(_scan(tmp_path), recovery_action="clear_failed").resolve(command)
    prepare = Mock(return_value=scenario != "blocked")
    write = Mock()
    if scenario == "stale":
        session.mark_changed()
    if scenario == "write_error":
        write.side_effect = OSError("只读")
        with pytest.raises(OSError, match="只读"):
            candidate.prepare_handoff(session, prepare_switch=prepare, write=write)
    else:
        status = candidate.prepare_handoff(session, prepare_switch=prepare, write=write)
        assert status == {
            "stale": Handoff.STALE, "blocked": Handoff.BLOCKED, "success": Handoff.READY,
        }[scenario]
    assert session.task is current.task
    if scenario == "stale":
        prepare.assert_not_called()
    else:
        prepare.assert_called_once_with(True)
    if scenario in ("write_error", "success"):
        write.assert_called_once_with(candidate.task, request.progress)
    else:
        write.assert_not_called()
