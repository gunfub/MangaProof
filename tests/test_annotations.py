# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""不用图形环境验证标注命令、焦点和弹窗目标。"""

from dataclasses import replace

import pytest

from mangaproof.review.annotations import (
    AnnotationCommands, AutoBoxProblem, DrawingMode, ReviewHint, ReviewStep,
)
from mangaproof.review.session import TaskSession
from mangaproof.review.state import FAILED, PASSED, UNREVIEWED, FileRecord, TaskState

PAGE = "001.psd"
RECT = (10, 20, 30, 40)
TYPES = ("居中", "字体", "其它")


@pytest.fixture
def session(tmp_path):
    task = TaskState(files=[FileRecord(PAGE, PAGE, 0)])
    session = TaskSession()
    session.bind(task, tmp_path, {PAGE: ["L", "M"]}, {PAGE: ["对白", "音效"]})
    assert session.select(session.file_target(PAGE))
    return session


def test_no_target_skips_commands_and_never_requests_pixels(session):
    session.release()
    commands = AnnotationCommands(session)
    assert commands.begin("居中") is None
    assert commands.toggle_redraw(DrawingMode()) is None
    assert commands.draw(RECT) is commands.comment() is commands.edit("1") is None
    assert commands.review(PASSED, keyboard=True, announced=False) is None
    assert not commands.delete("1")
    assert commands.auto_box(DrawingMode(redraw=True), lambda _: pytest.fail()) is None


def test_sequential_and_manual_review_focus_completion_and_revision(session):
    commands = AnnotationCommands(session)
    initial = session.revision
    failed = commands.review(FAILED, keyboard=True, announced=False)
    assert failed.changed and failed.focus_canvas and failed.interrupt_compare
    assert failed.hint == ReviewHint.FAILED and failed.step == ReviewStep.STAY
    skip = commands.review(PASSED, keyboard=True, announced=False)
    assert not skip.changed and not skip.focus_canvas and skip.step == ReviewStep.ADVANCE
    assert session.task.status_of(PAGE, "L") == FAILED
    assert session.revision == initial + 1

    manual = commands.review(PASSED, keyboard=False, announced=False)
    assert manual.changed and manual.focus_canvas and not manual.interrupt_compare
    assert manual.hint == ReviewHint.CLEAR and manual.step == ReviewStep.CHECK_COMPLETION
    assert session.select(session.layer_at(1))
    last = commands.review(FAILED, keyboard=False, announced=True)
    assert last.changed and last.step == ReviewStep.HINT_COMPLETION
    repeat = commands.review(FAILED, keyboard=True, announced=True)
    assert not repeat.changed and repeat.hint is None and repeat.step == ReviewStep.STAY
    assert commands.review(UNREVIEWED, keyboard=False, announced=True).changed
    assert not session.all_reviewed()


def test_mode_transitions_cancel_priority_and_scheme_refresh(session):
    commands = AnnotationCommands(session)
    with pytest.raises(ValueError):
        DrawingMode(redraw=True, issue_type="居中")
    selected = commands.begin("居中")
    assert selected.focus_canvas and selected.interrupt_compare
    assert selected.mode.for_scheme({"居中": ""}) == selected.mode
    assert not selected.mode.for_scheme({"字体": "1"}).active
    redraw = commands.toggle_redraw(selected.mode)
    assert redraw.mode.redraw and redraw.mode.issue_type is None
    assert not redraw.focus_canvas and redraw.interrupt_compare
    assert commands.begin().mode == redraw.mode
    assert not commands.toggle_redraw(redraw.mode).mode.active
    cancelled = commands.cancel(selected.mode)
    assert not cancelled.mode.active and not cancelled.interrupt_compare
    assert commands.cancel(cancelled.mode).interrupt_compare


def test_auto_box_needs_a_mode_and_a_valid_rectangle(session):
    commands = AnnotationCommands(session)
    idle = commands.auto_box(DrawingMode(), lambda _: pytest.fail("未进入拖框模式"))
    assert idle == AutoBoxProblem.NOT_DRAWING
    mode = commands.begin("居中").mode
    assert commands.auto_box(mode, lambda _: None) == AutoBoxProblem.EMPTY_LAYER
    request = commands.auto_box(mode, lambda pos: RECT if pos == session.position else None)
    assert request.default_type == "居中" and request.automatic
    assert request.before_dialog(continuous=True).interrupt_compare
    assert request.rect == RECT
    result = commands.finish(request, ("字体", "换类型"), continuous=True, types=TYPES)
    assert result.mode == mode and session.task.issues[0].type == "字体"
    assert session.task.issues[0].rect == RECT


@pytest.mark.parametrize("issue_type", [None, "居中"])
@pytest.mark.parametrize("continuous", [False, True])
@pytest.mark.parametrize("values", [None, ("字体", "标注")])
def test_finish_drawing_rearms_even_after_rejection(session, issue_type, continuous, values):
    commands = AnnotationCommands(session)
    original = session.revision
    request = commands.draw(RECT, issue_type)
    assert request.default_type == issue_type and not request.automatic
    start = request.before_dialog(continuous=continuous)
    assert start.interrupt_compare
    assert start.mode == (None if continuous else DrawingMode())
    result = commands.finish(request, values, continuous=continuous, types=TYPES)
    assert result.mode == (commands.begin(issue_type).mode if continuous else DrawingMode())
    assert result.changed == result.focus_canvas == bool(values)
    assert session.revision == original + bool(values)
    assert session.task.status_of(PAGE, "L") == (FAILED if values else UNREVIEWED)
    assert len(session.task.issues) == bool(values)


def test_removed_type_is_not_rearmed_after_dialog(session):
    commands = AnnotationCommands(session)
    request = commands.draw(RECT, "居中")
    done = commands.finish(request, None, continuous=True, types=["字体"])
    assert not done.mode.active and not done.changed


def test_save_during_comment_does_not_invalidate_the_selected_layer(session):
    commands = AnnotationCommands(session)
    original = commands.comment()
    assert original.default_type == "其它"
    start = original.before_dialog(continuous=False)
    assert start.interrupt_compare and start.mode is None
    assert session.save(lambda *_: None)
    for text in ("一", "二"):
        before = session.revision
        result = commands.finish(original, ("其它", text), continuous=True, types=TYPES)
        assert result.changed and result.focus_canvas and result.mode is None
        assert session.revision == before + 1
        original = commands.comment()
    first, second = session.task.issues
    assert first.rect == (0, 0, 0, 0) and second.layer_name == "对白"
    assert session.task.status_of(PAGE, "L") == FAILED
    edit = commands.edit(first.issue_id)
    assert not edit.before_dialog(continuous=False).interrupt_compare
    assert commands.finish(edit, ("其它", "一"), continuous=True, types=TYPES) is None
    result = commands.finish(edit, ("其它", ""), continuous=True, types=TYPES)
    assert result.changed and not result.focus_canvas and result.mode is None
    assert first.comment == "" and first.issue_no == 1
    assert commands.delete(second.issue_id) and not commands.delete(second.issue_id)
    assert session.select(session.layer_at(1))
    assert commands.edit(first.issue_id) is None and not commands.delete(first.issue_id)
    assert session.task.issues == [first]


@pytest.mark.parametrize("interruption", ["delete", "replace", "change", "close", "switch"])
def test_edit_requires_the_same_issue_and_selection(session, interruption):
    commands = AnnotationCommands(session)
    task = session.task
    issue = task.add_issue(PAGE, "L", "对白", "旧方案", "初稿", RECT)
    request = commands.edit(issue.issue_id)
    if interruption == "delete":
        assert commands.delete(issue.issue_id)
    elif interruption == "replace":
        task.issues[0] = replace(issue)
    elif interruption == "change":
        task.update_issue(issue.issue_id, "字体", "新稿")
    elif interruption == "close":
        session.release()
    else:
        assert session.select(session.layer_at(1))
    before = task.to_dict()
    revision = session.revision
    assert commands.finish(request, ("字体", "迟到"), continuous=True, types=TYPES) is None
    assert task.to_dict() == before and session.revision == revision
