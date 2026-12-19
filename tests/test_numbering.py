# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""编号检查的快照和提交边界。"""

from dataclasses import replace

import pytest

from mangaproof.report.controller import ReportController
from mangaproof.review.numbering import (
    NumberingConflict, NumberingPlan, NumberingSnapshot, apply_numbering, plan_numbering,
    scan_numbering,
)
from mangaproof.review.session import TaskSession
from mangaproof.review.state import FAILED, PASSED, FileRecord, TaskState


@pytest.fixture
def task():
    state = TaskState(files=[FileRecord("a.psd", "a.psd", 1)])
    for lid in ("1", "2"):
        state.set_status("a.psd", lid, FAILED)
    state.add_issue("a.psd", "2", "SFX", "漏字", "缺一个字", (1, 2, 3, 4)).issue_no = 7
    return state


@pytest.mark.parametrize("change", [
    "add", "remove", "edit", "rect", "number", "status", "file", "task_id", "other_task",
    "empty", "missing_entry", "foreign_entry", "altered_entry", "wrong_number", "wrong_reset", "wrong_count",
])
def test_reject_plan_before_any_reset_or_renumber(task, change):
    layers = {"a.psd": ["1", "2"]}
    issue, = task.issues
    plan = plan_numbering(task, layers)
    assert plan.reset == plan.fixed == 1
    if change == "add":
        task.add_issue("a.psd", "1", "对白", "漏字", "", (0, 0, 10, 10))
    elif change == "remove":
        task.remove_issue(issue.issue_id)
    elif change == "edit":
        task.update_issue(issue.issue_id, "居中", "偏移")
    elif change == "rect":
        issue.rect = (1, 2, 3, 8)
    elif change == "number":
        issue.issue_no = 9
    elif change == "status":
        task.set_status("a.psd", "1", PASSED)
    elif change == "file":
        task.files[0].relative_path = "b.psd"
    elif change == "task_id":
        task.task_id = "another"
    elif change == "other_task":
        # 重新打开同一进度，task_id 和内容都相同。
        task = TaskState.from_dict(task.to_dict())
    elif change == "empty":
        plan = NumberingPlan()
    elif change == "missing_entry":
        plan.entries.clear()
    elif change == "foreign_entry":
        plan.entries[0] = (replace(issue, issue_id="other"), 1)
    elif change == "altered_entry":
        # 修改公开方案也不能把新编辑伪装成原始快照。
        issue.comment = plan.entries[0][0].comment = "新批注"
    elif change == "wrong_number":
        plan.entries[0] = (plan.entries[0][0], 42)
    elif change == "wrong_reset":
        plan.reset_layers.append(("a.psd", "2"))
    else:
        plan = replace(plan, fixed=0)
    before = task.to_dict()
    with pytest.raises(ValueError, match="重新检查"):
        apply_numbering(task, plan)
    assert task.to_dict() == before


@pytest.mark.parametrize("layers", [["2", "1"], [], ["1", "2", "3"]])
def test_layer_changes_invalidate_scan_even_without_user_edit(task, tmp_path, layers):
    session = TaskSession()
    session.bind(task, tmp_path, {"a.psd": ["1", "2"]}, {"a.psd": ["对白", "SFX"]})
    reports = ReportController(session)
    plan = plan_numbering(task, session.layer_snapshot())
    session.register_layers("a.psd", layers, layers)
    before = task.to_dict()
    with pytest.raises(ValueError, match="重新检查"):
        reports.apply_numbering(plan)
    assert task.to_dict() == before
    assert reports.announced


def test_numbering_keeps_each_original_issue_even_with_duplicate_ids(task):
    old = task.issues[0]
    other = replace(old, layer_id="1", layer_name="对白", issue_no=8)
    duplicate = replace(old)
    task.issues.extend((other, duplicate))
    plan = plan_numbering(task, {"a.psd": ["1", "2"]})
    assert apply_numbering(task, plan) == 3
    assert [i.issue_no for i in task.issues] == [1, 2, 3]
    assert task.issues[0] is other and task.issues[1] is old and task.issues[2] is duplicate


@pytest.mark.parametrize("when", ["before_scan", "after_scan"])
def test_public_snapshot_cannot_hide_later_edits(task, when):
    layers = {"a.psd": ["1", "2"]}
    snapshot = NumberingSnapshot.capture(task, layers)
    if when == "after_scan":
        plan = scan_numbering(snapshot)
    added = task.add_issue("a.psd", "1", "对白", "漏字", "新增", (0, 0, 3, 4))
    snapshot.task.issues.append(added)
    if when == "before_scan":
        plan = scan_numbering(snapshot)
    before = task.to_dict()
    with pytest.raises(NumberingConflict):
        apply_numbering(task, plan)
    assert task.to_dict() == before and task.issues[-1] is added
    assert plan.total == 1 and plan.reset == 1


def test_snapshot_preserves_files_reviews_issues_and_layer_order(task):
    layers = {"a.psd": ["1", "2"]}
    snapshot = NumberingSnapshot.capture(task, layers)
    copy = snapshot.task
    copy.files[0].relative_path = "b.psd"
    copy.reviews.clear()
    copy.issues[0].comment = "改过"
    layers["a.psd"].reverse()
    with pytest.raises(TypeError):
        snapshot.layers["a.psd"][0] = "0"
    with pytest.raises(TypeError):
        snapshot.layers["b.psd"] = ()
    plan = scan_numbering(snapshot)
    assert plan.entries[0][0].comment == "缺一个字"
    assert plan.reset_layers == [("a.psd", "1")]
    assert apply_numbering(task, plan) == 1


@pytest.mark.parametrize("order", [(0,), (1, 1), (-1, 0), (0, 2), (1, 0, 0)])
def test_corrupt_sort_order_cannot_drop_or_duplicate_an_original_record(task, order):
    original = task.issues[0]
    second = replace(original)
    task.issues.append(second)
    plan = plan_numbering(task, {"a.psd": ["1", "2"]})
    # 直接模拟排序实现返回错误行号，公开的计数和条目也可能与错误排序一致。
    result = replace(plan._result, order=order)
    plan = replace(plan, _result=result, total=len(order), entries=[
        (replace(original), n) for n in range(1, len(order) + 1)
    ])
    before = task.to_dict()
    with pytest.raises(NumberingConflict):
        apply_numbering(task, plan)
    assert task.to_dict() == before
    assert task.issues[0] is original and task.issues[1] is second


def test_synchronous_numbering_with_same_issue_object_twice(task):
    original = task.issues[0]
    task.issues.append(original)
    plan = plan_numbering(task, {"a.psd": ["1", "2"]})
    assert apply_numbering(task, plan) == 2
    assert [issue.issue_no for issue in task.issues] == [1, 2]
    assert task.issues[0] is original and task.issues[1] == replace(original, issue_no=2)
