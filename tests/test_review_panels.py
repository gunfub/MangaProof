# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""无 Qt 的面板数据。核对缺页、同名图层和历史问题的统计范围。"""

from unittest.mock import patch

from mangaproof.review.panels import project_panels, project_selection
from mangaproof.review.session import TaskSession
from mangaproof.review.state import FAILED, PARTIAL, PASSED, UNREVIEWED, FileRecord, TaskState


def test_projection_reads_each_layer_and_issue_once(tmp_path):
    class Issues(list):
        scans = 0

        def __iter__(self):
            self.scans += 1
            return super().__iter__()

    session = TaskSession()
    paths = ["bad.psd", "a.psd", "zero.psd", "b.psd"]
    task = TaskState(files=[FileRecord(path, path, 1) for path in paths])
    ids = {"a.psd": ["1", "2"], "zero.psd": [], "b.psd": ["1"]}
    session.bind(task, tmp_path, ids, ids)
    task.set_status("a.psd", "1", FAILED)
    task.set_status("a.psd", "hidden", PASSED)
    task.set_status("b.psd", "1", PASSED)
    task.set_status("bad.psd", "1", PASSED)
    for path, lid in (
        ("b.psd", "1"), ("a.psd", "1"), ("a.psd", "2"),
        ("a.psd", "hidden"), ("a.psd", "1"),
    ):
        task.add_issue(path, lid, lid, "漏字", "", (1, 2, 3, 4))
    assert session.select(session.file_target("a.psd"))
    assert session.select(session.layer_at(0))
    task.issues = Issues(task.issues)
    with patch.object(task, "status_of", wraps=task.status_of) as read:
        panels = project_panels(session)
        assert read.call_count == 3
    assert task.issues.scans == 1
    assert panels.file_statuses == {
        "bad.psd": UNREVIEWED, "a.psd": PARTIAL, "zero.psd": PASSED, "b.psd": PASSED,
    }
    assert panels.file_row == 1
    assert panels.totals == session.counts()
    assert panels.current.as_dict() == {
        "total": 2, "reviewed": 1, "passed": 0, "failed": 1, "unreviewed": 1,
    }
    assert panels.statuses == [FAILED, UNREVIEWED]
    assert panels.issue_counts == [2, 1]
    assert [i.issue_no for i in panels.selection.visible_issues("layer")] == [2, 5]
    assert [i.issue_no for i in panels.selection.visible_issues("page")] == [2, 3, 4, 5]
    assert session.select(session.layer_at(1))
    assert project_selection(session).issues == [task.issues[2]]


def test_pending_first_page_and_released_session_have_no_selection(tmp_path):
    session = TaskSession()
    task = TaskState(files=[FileRecord("a.psd", "a.psd", 1)])
    session.bind(task, tmp_path, {"a.psd": []}, {"a.psd": []})
    pending = project_panels(session)
    assert pending.file_row is None and pending.file == ""
    assert pending.selection.index == -1 and not pending.statuses
    assert session.select(session.file_target("a.psd"))
    opened = project_panels(session)
    assert opened.file_row == 0 and opened.file == "a.psd"
    assert opened.selection.index == -1 and not opened.statuses
    session.release()
    assert project_panels(session) is None
    assert project_selection(session).visible_issues("page") == []


def test_duplicate_history_uses_first_original_row_and_unique_counts(tmp_path):
    paths = ["bad.psd", "bad.psd", "a.psd", "a.psd", "zero.psd", "zero.psd"]
    task = TaskState.from_dict({
        "task_type": "folder",
        "files": [FileRecord(path, path, i).to_dict() for i, path in enumerate(paths)],
    })
    originals = task.to_dict()["files"]
    ids = {"a.psd": ["1"], "zero.psd": []}
    session = TaskSession()
    session.bind(task, tmp_path, ids, ids)
    assert session.select(session.file_target("a.psd"))
    task.set_status("a.psd", "1", PASSED)
    projected = project_panels(session)
    assert projected.totals == session.counts()
    assert projected.file_row == session.file_index == 2
    assert projected.file_statuses == {
        "bad.psd": UNREVIEWED, "a.psd": PASSED, "zero.psd": PASSED,
    }
    assert not session.all_reviewed()
    assert session.adjacent_file(1) == "zero.psd"
    assert session.select(session.file_target("zero.psd"))
    assert project_panels(session).file_row == session.file_index == 4
    assert session.adjacent_file(1) is None
    session.register_layers("bad.psd", [], [])
    assert session.all_reviewed()
    assert task.to_dict()["files"] == originals
