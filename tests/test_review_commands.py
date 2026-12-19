# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""任务问题和监制状态的公开操作。"""

import pytest

from mangaproof.review.state import FAILED, PARTIAL, PASSED, UNREVIEWED, TaskState


def test_edit_changes_only_type_and_comment_and_can_clear_comment():
    task = TaskState()
    key = ("001.psd", "L")
    task.set_status(*key, PASSED)
    first = task.add_issue(*key, "图层", "漏字", "", (0, 0, 0, 0))
    issue = task.add_issue(*key, "图层", "旧方案类型", "旧批注", (1.5, 2, 30, 40))
    task.remove_issue(first.issue_id)
    other = task.add_issue("002.psd", "L", "同名层", "居中", "保留", (1, 2, 3, 4))
    before = issue.to_dict()

    assert not task.update_issue(issue.issue_id, "旧方案类型", "旧批注")
    assert task.update_issue(issue.issue_id, "漏字", "")
    assert task.issues_for(*key)[0].to_dict() == {**before, "type": "漏字", "comment": ""}
    assert task.update_issue(issue.issue_id, "旧方案类型", "第一行\n第二行")
    loaded = TaskState.from_dict(task.to_dict())
    assert loaded.issues[0].to_dict() == {**before, "comment": "第一行\n第二行"}
    assert loaded.issues[1] == other
    assert loaded.status_of(*key) == PASSED
    assert loaded.add_issue(*key, "图层", "错字", "", (0, 0, 0, 0)).issue_no == 4


def test_edit_unknown_or_removed_issue_is_harmless():
    task = TaskState()
    old = task.add_issue("001.psd", "1", "A", "错字", "", (0, 0, 0, 0))
    task.remove_issue(old.issue_id)
    task.add_issue("001.psd", "1", "A", "错字", "", (0, 0, 0, 0))
    before = task.to_dict()
    assert not task.update_issue(old.issue_id, "漏字", "迟到的编辑")
    assert not task.remove_issue(old.issue_id)
    assert task.to_dict() == before


def test_sequential_review_skips_previous_decisions_and_keeps_issues():
    task = TaskState()
    key = ("001.psd", "1")
    assert task.set_status(*key, PASSED, only_if_unreviewed=True)
    assert not task.set_status(*key, PASSED, only_if_unreviewed=True)
    assert task.set_status(*key, FAILED)
    issue = task.add_issue(*key, "A", "错字", "", (1, 2, 3, 4))
    assert not task.set_status(*key, PASSED, only_if_unreviewed=True)
    assert task.status_of(*key) == FAILED
    assert task.issues_for(*key) == [issue]
    assert task.set_status(*key, PASSED)
    assert not task.set_status(*key, PASSED)


def test_reset_clears_issues_even_without_recorded_status():
    task = TaskState()
    key = ("001.psd", "1")
    task.add_issue(*key, "A", "错字", "", (1, 2, 3, 4))
    assert task.status_of(*key) == UNREVIEWED
    assert task.set_status(*key, UNREVIEWED)
    assert not task.issues
    assert not task.set_status(*key, UNREVIEWED)


def test_only_reset_drops_issues_and_only_for_the_selected_layer():
    task = TaskState()
    key = ("001.psd", "L")
    task.set_status(*key, FAILED)
    task.add_issue(*key, "A", "漏字", "批注", (0, 0, 0, 0))
    task.add_issue(*key, "A", "错字", "", (1, 2, 3, 4))
    other_layer = task.add_issue("001.psd", "K", "B", "漏字", "", (0, 0, 0, 0))
    other_file = task.add_issue("002.psd", "L", "A", "居中", "", (0, 0, 0, 0))
    with pytest.raises(ValueError):
        task.set_status(*key, PARTIAL)
    assert task.status_of(*key) == FAILED
    task.set_status(*key, PASSED)
    assert task.status_of(*key) == PASSED
    assert len(task.issues_for(*key)) == 2
    task.set_status(*key, UNREVIEWED)
    assert task.status_of(*key) == UNREVIEWED
    assert task.issues == [other_layer, other_file]
