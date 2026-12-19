# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""返修单的生成条件、设置草稿和编号变更，不启动 Qt。"""

from dataclasses import replace

import pytest

from mangaproof.config.settings import Settings
from mangaproof.report.controller import ReportController
from mangaproof.review.numbering import plan_numbering
from mangaproof.review.session import TaskSession
from mangaproof.review.state import FAILED, PASSED, UNREVIEWED, FileRecord, TaskState


@pytest.fixture
def session(tmp_path):
    session = TaskSession()
    task = TaskState(files=[FileRecord("001.psd", "001.psd", 1)])
    session.bind(task, tmp_path / "第 1 话" / "output", {"001.psd": ["1"]}, {"001.psd": ["对白"]})
    return session


@pytest.mark.parametrize("auto", [False, True])
@pytest.mark.parametrize("show", [False, True])
def test_each_completion_has_one_notice_and_manual_export_is_independent(session, auto, show):
    settings = Settings(generate_pdf_on_complete=auto, report_show_options=show)
    reports = ReportController(session)
    assert reports.prepare(settings, completed=True) is None
    manual = reports.prepare(settings)
    assert manual.incomplete and manual.generate and manual.show_options == show
    assert not manual.completed and not manual.show_notice
    assert manual.default_name == manual.options.name == "第 1 话"

    session.task.set_status("001.psd", "1", PASSED)
    completed = reports.prepare(settings, completed=True)
    assert completed.completed and not completed.incomplete
    assert completed.generate == auto
    assert completed.show_options == (auto and show)
    assert completed.show_notice != completed.show_options
    assert reports.prepare(settings, completed=True) is None
    manual = reports.prepare(settings)
    assert not manual.incomplete and not manual.completed and not manual.show_notice
    assert manual.generate and manual.show_options == show
    assert reports.prepare(settings, completed=True) is None


def test_report_name_is_temporary_and_only_changed_options_need_saving(session):
    settings = Settings(report_name="自定义.pdf")
    request = ReportController(session).prepare(settings)
    assert request.options.name == settings.report_name
    renamed = replace(request.options, name="仅本次.PDF")
    assert renamed.settings_draft(settings) is None
    chosen = replace(renamed, image_format="jpeg", jpeg_quality=55, hide_clean_files=False)
    draft = chosen.settings_draft(settings)
    assert draft.report_name == settings.report_name == "自定义.pdf"
    assert (draft.report_image_format, draft.report_jpeg_quality) == ("jpeg", 55)
    assert not draft.report_hide_clean_files
    assert settings.report_image_format == "png" and settings.report_hide_clean_files


def test_unreadable_page_blocks_completion_but_allows_a_partial_report(session):
    session.task.files.append(FileRecord("002.psd", "002.psd", 1))
    session.task.set_status("001.psd", "1", PASSED)
    settings = Settings()
    reports = ReportController(session)
    assert reports.prepare(settings).incomplete
    assert reports.prepare(settings, completed=True) is None
    session.register_layers("002.psd", [], [])
    assert not reports.prepare(settings).incomplete
    assert reports.prepare(settings, completed=True).completed


def test_numbering_changes_reenable_completion_but_noop_check_does_not(session):
    task, layers = session.task, session.layer_snapshot()
    settings = Settings()
    task.set_status("001.psd", "1", FAILED)
    issue = task.add_issue("001.psd", "1", "对白", "漏字", "", (1, 1, 1, 1))
    issue.issue_no = 7
    reports = ReportController(session)
    assert reports.prepare(settings, completed=True) is None  # 重开已完成任务
    reports.apply_numbering(plan_numbering(task, layers))
    assert issue.issue_no == 1
    assert reports.prepare(settings, completed=True).generate
    reports.apply_numbering(plan_numbering(task, layers))
    assert reports.prepare(settings, completed=True) is None

    task.remove_issue(issue.issue_id)
    reports.apply_numbering(plan_numbering(task, layers))
    assert task.status_of("001.psd", "1") == UNREVIEWED
    assert reports.prepare(settings, completed=True) is None
    task.set_status("001.psd", "1", PASSED)
    assert reports.prepare(settings, completed=True).generate
    session.release()
    assert reports.prepare(settings) is None


@pytest.mark.parametrize("invalidated_by", ["edit", "new_task", "incomplete", "numbering"])
def test_confirmation_tracks_review_contents_and_task(session, tmp_path, invalidated_by):
    reports = ReportController(session)
    task = session.task
    task.set_status("001.psd", "1", FAILED)
    request = reports.prepare(Settings(), completed=True)
    # 老线程在选项窗口打开期间就退出，此时还没有任何确认可用。
    assert reports.take_completion() is None
    assert reports.confirm_completion(request, request.options)
    if invalidated_by == "edit":
        task.set_status("001.psd", "1", PASSED)
        reports.review_changed()
    elif invalidated_by == "new_task":
        other = TaskState.from_dict(task.to_dict())
        session.bind(other, tmp_path, {"001.psd": ["1"]}, {"001.psd": ["对白"]})
        assert session.all_reviewed()
    elif invalidated_by == "incomplete":
        task.set_status("001.psd", "1", UNREVIEWED)
    else:
        reports.apply_numbering(plan_numbering(task, session.layer_snapshot()))
    assert reports.take_completion() is None
    assert not reports.confirm_completion(request, request.options)
