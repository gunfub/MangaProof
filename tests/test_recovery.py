# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""任务恢复纯逻辑单测：身份验证、详细失败报告、备份、任务重建。"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from mangaproof.review import persistence
from mangaproof.review.persistence import (
    FAILURE_HASH,
    FAILURE_MISSING,
    FAILURE_SIZE,
    FAILURE_UNREADABLE,
)
from mangaproof.review.recovery import (
    ACTION_CLEAR_FAILED,
    ACTION_IGNORE_DIFFERENCES,
    rebuild_recovered_task,
)
from mangaproof.review.state import FAILED, PASSED, TaskState
from mangaproof.utils import hashing


def _make_files(folder: Path, contents: dict[str, bytes]) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    for name, data in contents.items():
        (folder / name).write_bytes(data)
    return folder


def _folder_task(folder: Path):
    files = sorted(folder.glob("*.psd"))
    task, _samples = persistence.create_task_folder(folder, files)
    return task, files


def _set_progress(task: TaskState) -> None:
    task.set_status("001.psd", "l1", PASSED)
    task.set_status("001.psd", "l2", FAILED)
    task.set_status("002.psd", "l1", FAILED)
    task.set_status("003.psd", "l1", PASSED)
    task.add_issue("001.psd", "l2", "layer-a", "其它", "", (1, 2, 3, 4))
    task.add_issue("002.psd", "l1", "layer-b", "其它", "", (5, 6, 7, 8))
    task.add_issue("003.psd", "l1", "layer-c", "其它", "", (9, 10, 11, 12))
    task.current_file = "003.psd"
    task.current_layer = "l1"
    task.integrations = {
        "poprako": {
            "chapter_id": "chapter-1",
            "pages": {"001.psd": "page-1", "003.psd": "page-3"},
        }
    }


def test_folder_detailed_report_collects_all_failures(tmp_path):
    folder = _make_files(
        tmp_path / "chapter",
        {
            "001.psd": b"a" * 64,
            "002.psd": b"b" * 64,
            "003.psd": b"c" * 64,
        },
    )
    task, files = _folder_task(folder)
    # 3 个文件 → 抽样 001、003；002 只校验大小
    (folder / "001.psd").write_bytes(b"x" * 64)          # 同大小 Hash 变化
    (folder / "002.psd").write_bytes(b"b" * 65)          # 大小变化
    (folder / "003.psd").unlink()                        # 抽样文件缺失
    (folder / "004.psd").write_bytes(b"d" * 64)          # 额外文件忽略
    current = sorted(folder.glob("*.psd"))

    report = persistence.verify_folder_report(task, current, folder)
    assert not report.ok
    assert persistence.verify_folder(task, current, folder) == (False, report.reason)
    assert [f.relative_path for f in report.failures] == ["001.psd", "003.psd", "002.psd"]
    by_rel = {failure.relative_path: failure for failure in report.failures}
    assert set(by_rel) == {"001.psd", "002.psd", "003.psd"}
    assert by_rel["001.psd"].kind == FAILURE_HASH
    assert by_rel["002.psd"].kind == FAILURE_SIZE
    assert by_rel["003.psd"].kind == FAILURE_MISSING
    assert report.reason == report.failures[0].detail
    assert all("004.psd" != failure.relative_path for failure in report.failures)


def test_single_detailed_report_and_unreadable(tmp_path):
    folder = _make_files(tmp_path / "single", {"001.psd": b"a" * 32})
    path = folder / "001.psd"
    task, _ = persistence.create_task_single(path)

    path.write_bytes(b"b" * 32)
    report = persistence.verify_single_report(task, path)
    assert not report.ok
    assert report.failures[0].kind == FAILURE_HASH
    assert persistence.verify_single(task, path) == (False, report.reason)

    path.write_bytes(b"b" * 33)
    report = persistence.verify_single_report(task, path)
    assert report.failures[0].kind == FAILURE_SIZE
    assert persistence.verify_single(task, path) == (False, report.reason)

    with patch.object(hashing, "file_size", side_effect=OSError("权限不足")):
        report = persistence.verify_single_report(task, path)
        assert persistence.verify_single(task, path) == (False, report.reason)
    assert not report.ok
    assert report.failures[0].kind == FAILURE_UNREADABLE
    assert "权限不足" in report.reason

    empty = TaskState(task_type="single")
    report = persistence.verify_single_report(empty, path)
    assert not report.ok and report.failures == []
    assert report.reason == "任务中没有文件记录"
    assert persistence.verify_single(empty, path) == (False, report.reason)
    empty_folder = TaskState(task_type="folder")
    assert persistence.verify_folder_report(empty_folder, [], folder) == report
    assert persistence.verify_folder(empty_folder, [], folder) == (False, report.reason)


def test_single_hash_read_error_after_rename(tmp_path):
    old = tmp_path / "old.psd"
    old.write_bytes(b"old")
    task, _ = persistence.create_task_single(old)
    renamed = old.rename(tmp_path / "new.psd")
    events = []
    with patch.object(hashing, "file_sha256", side_effect=OSError("文件被占用")):
        report = persistence.verify_single_report(task, renamed, lambda *args: events.append(args))
        assert events == [(0, 1, "验证文件身份（SHA-256）：new.psd")]
        assert not report.ok and report.reason == "无法读取文件：文件被占用"
        assert report.failures == [
            persistence.FileFailure(old.name, FAILURE_UNREADABLE, report.reason)
        ]
        assert persistence.verify_single(task, renamed) == (False, report.reason)


@pytest.mark.parametrize("operation", ["file_size", "file_sha256"])
def test_folder_read_error_stops_at_first_or_collects_all(tmp_path, operation):
    folder = _make_files(tmp_path, {"1.psd": b"a", "2.psd": b"b", "3.psd": b"c"})
    task, files = _folder_task(folder)
    original = getattr(hashing, operation)
    reads = []

    def read(path):
        reads.append(path.name)
        if path.name == "1.psd":
            raise OSError("权限不足")
        return original(path)

    files[1].write_bytes(b"bb")
    files[2].write_bytes(b"d")
    with patch.object(hashing, operation, read):
        assert persistence.verify_folder(task, files, folder) == (False, "无法读取 1.psd：权限不足")
        assert reads == ["1.psd"]
        report = persistence.verify_folder_report(task, files, folder)
    assert not report.ok and report.reason == "无法读取 1.psd：权限不足"
    assert [(f.relative_path, f.kind) for f in report.failures] == [
        ("1.psd", FAILURE_UNREADABLE), ("3.psd", FAILURE_HASH), ("2.psd", FAILURE_SIZE),
    ]


def test_folder_skips_bad_samples_without_renumbering_progress(tmp_path):
    folder = _make_files(tmp_path, {f"{n:02}.psd": b"a" for n in range(1, 11)})
    task, files = _folder_task(folder)
    files[0].write_bytes(b"aa")
    files[1].unlink()  # 非抽样文件
    files[4].unlink()  # 中间抽样文件
    current = sorted(folder.glob("*.psd"))
    events = []
    with patch.object(hashing, "file_sha256", wraps=hashing.file_sha256) as digest:
        report = persistence.verify_folder_report(
            task, current, folder, lambda *args: events.append(args)
        )
        digest.assert_called_once_with(files[-1].resolve())
    assert events == [(2, 3, "验证抽样文件（SHA-256）：10.psd")]
    assert [(f.relative_path, f.kind) for f in report.failures] == [
        ("01.psd", FAILURE_SIZE), ("05.psd", FAILURE_MISSING), ("02.psd", FAILURE_MISSING),
    ]
    assert persistence.verify_folder(task, current, folder) == (False, report.reason)


@pytest.mark.parametrize("verify", [persistence.verify_folder, persistence.verify_folder_report])
def test_folder_checks_saved_samples_only_and_ignores_additions(tmp_path, verify):
    folder = _make_files(tmp_path, {f"{n}.psd": b"a" for n in range(1, 4)})
    task, files = _folder_task(folder)
    files[1].write_bytes(b"x")  # 未抽样文件同大小变化不影响验证
    (folder / "4.psd").write_bytes(b"d")
    events = []
    result = verify(task, sorted(folder.glob("*.psd")), folder, lambda *args: events.append(args))
    reason = "验证通过（抽样 2 个 Hash + 全部 Size）"
    if verify is persistence.verify_folder_report:
        assert result == persistence.VerificationReport(True, reason)
    else:
        assert result == (True, reason)
    assert events == [
        (0, 2, "验证抽样文件（SHA-256）：1.psd"),
        (1, 2, "验证抽样文件（SHA-256）：3.psd"),
    ]


@pytest.mark.parametrize("error", [persistence.LoadCancelled, OSError])
@pytest.mark.parametrize("verify", [
    persistence.verify_single, persistence.verify_single_report,
    persistence.verify_folder, persistence.verify_folder_report,
])
def test_verification_callback_errors_propagate_before_hash(tmp_path, verify, error):
    folder = _make_files(tmp_path, {"1.psd": b"a", "2.psd": b"b"})
    if verify in (persistence.verify_single, persistence.verify_single_report):
        path = folder / "1.psd"
        task, _ = persistence.create_task_single(path)
        args = (task, path)
    else:
        task, files = _folder_task(folder)
        args = (task, files, folder)

    def cancel(*_args):
        raise error("中止验证")

    with patch.object(hashing, "file_sha256") as digest:
        with pytest.raises(error, match="中止验证"):
            verify(*args, progress_cb=cancel)
        digest.assert_not_called()


def test_backup_progress_file_copies_and_never_overwrites(tmp_path):
    progress = tmp_path / "001.mangaproof.json"
    progress.write_text('{"x": 1}', encoding="utf-8")

    first = persistence.backup_progress_file(progress)
    assert first is not None and first != progress
    assert first.exists() and progress.exists()
    assert first.read_bytes() == progress.read_bytes()
    assert ".bak-" in first.name

    second = persistence.backup_progress_file(progress)
    assert second is not None and second != first
    assert second.exists() and first.exists()
    assert persistence.backup_progress_file(tmp_path / "missing.json") is None

    with patch.object(persistence.shutil, "copy2", side_effect=OSError("denied")):
        with pytest.raises(OSError):
            persistence.backup_progress_file(progress)


def test_clear_failed_rebuilds_records_and_preserves_other_progress(tmp_path):
    folder = _make_files(
        tmp_path / "chapter",
        {
            "001.psd": b"a" * 64,
            "002.psd": b"b" * 64,
            "003.psd": b"c" * 64,
        },
    )
    task, files = _folder_task(folder)
    _set_progress(task)
    task_id = task.task_id
    source = task.source

    (folder / "001.psd").write_bytes(b"x" * 64)   # 失败（Hash）
    (folder / "003.psd").unlink()
    (folder / "004.psd").write_bytes(b"d" * 64)
    current = sorted(folder.glob("*.psd"))
    report = persistence.verify_folder_report(task, current, folder)
    failed = {f.relative_path for f in report.failures}
    assert failed == {"001.psd", "003.psd"}

    recovered = rebuild_recovered_task(
        task,
        ACTION_CLEAR_FAILED,
        current,
        folder,
        folder,
        failed_relative_paths=failed,
    )
    assert [r.relative_path for r in recovered.files] == [
        "001.psd", "002.psd", "004.psd",
    ]
    assert recovered.task_id == task_id
    assert recovered.source == source
    assert recovered.integrations == task.integrations
    # 001 失败 → 清空；002 通过 → 保留；003 缺失 → 移除；004 新文件 → 空
    assert all(not key.startswith("001.psd|") for key in recovered.reviews)
    assert recovered.reviews.get("002.psd|l1") == FAILED
    assert all(not key.startswith("003.psd|") for key in recovered.reviews)
    assert [issue.file for issue in recovered.issues] == ["002.psd"]
    # 问题编号不重排：剩下的仍是原来的 2
    assert recovered.issues[0].issue_no == 2
    # 当前文件 003 已不存在 → 回退到第一项并清空当前图层
    assert recovered.current_file == "001.psd"
    assert recovered.current_layer == ""
    # 后续可直接通过身份校验
    assert persistence.verify_folder_report(recovered, current, folder).ok
    # 抽样 Hash 已按当前列表重算：001 / 004 为样本
    assert recovered.files[0].sample_sha256
    assert recovered.files[1].sample_sha256 is None
    assert recovered.files[2].sample_sha256


def test_clear_all_original_files_missing_creates_new_task(tmp_path):
    folder = _make_files(
        tmp_path / "chapter",
        {"001.psd": b"a" * 16, "002.psd": b"b" * 16, "003.psd": b"c" * 16},
    )
    task, _files = _folder_task(folder)
    _set_progress(task)
    task_id = task.task_id
    for old in ("001.psd", "002.psd", "003.psd"):
        (folder / old).unlink()
    (folder / "010.psd").write_bytes(b"new")
    current = sorted(folder.glob("*.psd"))

    recovered = rebuild_recovered_task(
        task,
        ACTION_CLEAR_FAILED,
        current,
        folder,
        folder,
        failed_relative_paths={"001.psd", "002.psd", "003.psd"},
    )
    assert recovered.task_id != task_id
    assert recovered.task_name == folder.name
    assert recovered.source == str(folder.resolve())
    assert [r.relative_path for r in recovered.files] == ["010.psd"]
    assert recovered.reviews == {}
    assert recovered.issues == []
    assert recovered.integrations == {}
    assert recovered.current_file == "010.psd"
    assert persistence.verify_folder_report(recovered, current, folder).ok


def test_ignore_differences_keeps_present_progress_and_rebuilds_records(tmp_path):
    folder = _make_files(
        tmp_path / "chapter",
        {
            "001.psd": b"a" * 64,
            "002.psd": b"b" * 64,
            "003.psd": b"c" * 64,
        },
    )
    task, _files = _folder_task(folder)
    _set_progress(task)
    task_id = task.task_id
    (folder / "001.psd").write_bytes(b"x" * 64)   # 失败（Hash），进度应保留
    (folder / "003.psd").unlink()                  # 缺失 → 移除其进度
    (folder / "004.psd").write_bytes(b"d" * 64)   # 新文件 → 空进度
    current = sorted(folder.glob("*.psd"))
    report = persistence.verify_folder_report(task, current, folder)
    failed = {f.relative_path for f in report.failures}

    recovered = rebuild_recovered_task(
        task,
        ACTION_IGNORE_DIFFERENCES,
        current,
        folder,
        folder,
        failed_relative_paths=failed,
    )
    assert [r.relative_path for r in recovered.files] == [
        "001.psd", "002.psd", "004.psd",
    ]
    assert recovered.task_id == task_id
    assert recovered.integrations == task.integrations
    assert recovered.reviews.get("001.psd|l1") == PASSED
    assert recovered.reviews.get("001.psd|l2") == FAILED
    assert recovered.reviews.get("002.psd|l1") == FAILED
    assert all(not key.startswith("003.psd|") for key in recovered.reviews)
    assert all(not key.startswith("004.psd|") for key in recovered.reviews)
    assert {issue.file for issue in recovered.issues} == {"001.psd", "002.psd"}
    assert recovered.current_file == "001.psd"
    assert recovered.current_layer == ""
    assert persistence.verify_folder_report(recovered, current, folder).ok


def test_single_recovery_keeps_task_identity_and_updates_hash(tmp_path):
    folder = _make_files(tmp_path / "single", {"001.psd": b"a" * 32})
    path = folder / "001.psd"
    task, _ = persistence.create_task_single(path)
    task.set_status("001.psd", "l1", PASSED)
    task.add_issue("001.psd", "l1", "layer", "其它", "", (1, 2, 3, 4))
    task_id = task.task_id
    path.write_bytes(b"b" * 32)
    report = persistence.verify_single_report(task, path)
    failed = {f.relative_path for f in report.failures}

    cleared = rebuild_recovered_task(
        task,
        ACTION_CLEAR_FAILED,
        [path],
        folder,
        path,
        failed_relative_paths=failed,
    )
    assert cleared.task_id == task_id
    assert cleared.reviews == {}
    assert cleared.issues == []
    assert persistence.verify_single_report(cleared, path).ok

    ignored = rebuild_recovered_task(
        task,
        ACTION_IGNORE_DIFFERENCES,
        [path],
        folder,
        path,
        failed_relative_paths=failed,
    )
    assert ignored.task_id == task_id
    assert ignored.reviews.get("001.psd|l1") == PASSED
    assert len(ignored.issues) == 1
    assert persistence.verify_single_report(ignored, path).ok


def test_ignore_differences_migrates_single_filename_without_mutating_input(tmp_path):
    folder = _make_files(tmp_path / "single", {"old.psd": b"old"})
    old = folder / "old.psd"
    task, _ = persistence.create_task_single(old)
    task.current_layer = "l1"
    task.set_status(old.name, "l1", FAILED)
    issue = task.add_issue(old.name, "l1", "layer", "其它", "批注", (1, 2, 3, 4))
    before = task.to_dict()
    renamed = old.rename(folder / "renamed.psd")
    recovered = rebuild_recovered_task(
        task, ACTION_IGNORE_DIFFERENCES, [renamed], folder, renamed,
        failed_relative_paths={old.name},
    )
    assert task.to_dict() == before
    assert recovered.current_file == renamed.name and recovered.current_layer == "l1"
    assert recovered.status_of(renamed.name, "l1") == FAILED
    assert recovered.issues_for(renamed.name, "l1")[0].issue_id == issue.issue_id
    assert persistence.verify_single_report(recovered, renamed).ok


def test_rebuild_identity_read_error_propagates(tmp_path):
    folder = _make_files(tmp_path / "single", {"001.psd": b"a" * 32})
    path = folder / "001.psd"
    task, _ = persistence.create_task_single(path)
    with patch.object(hashing, "file_sha256", side_effect=OSError("文件被占用")):
        with pytest.raises(OSError, match="文件被占用"):
            rebuild_recovered_task(
                task,
                ACTION_CLEAR_FAILED,
                [path],
                folder,
                path,
                failed_relative_paths={"001.psd"},
            )
