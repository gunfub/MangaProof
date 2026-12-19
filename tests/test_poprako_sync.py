# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""离线验证 Poprako 的同步决策，不构造窗口或网络客户端。"""

import json
from dataclasses import replace
from datetime import datetime

import pytest

from mangaproof.poprako import API_BASE_URL
from mangaproof.poprako.models import (
    ROLE_ADMIN, ROLE_PROOFREADER, ROLE_REVIEWER, Assignment, Chapter, Comic, ImportResult,
    Membership, PageArtwork, RemoteIssue, User, Workset,
)
from mangaproof.poprako.sync import ChapterLoadStatus, PoprakoSyncController
from mangaproof.poprako.upload import UploadOutcome, UploadResult, UploadStatus
from mangaproof.review.issue import Issue
from mangaproof.review.state import FileRecord, TaskState


USER = User("me", "123", "用户", False)
TEAM = Membership("team", "翻译组", ROLE_REVIEWER)
WORKSET = Workset("work", "项目集", 1)
COMIC = Comic("comic", "作品", "", 1, False)
CHAPTER = Chapter("chapter", "comic", 0, "初见", 2, 0)
REVIEWER = Assignment("a", "chapter", "me", ROLE_REVIEWER)
PAGES = (
    PageArtwork("p2", 1, "002.psd", True, "png"),
    PageArtwork("p1", 0, "001.psd", True, "png"),
)
REMOTE = RemoteIssue("old", "p2", 0, "错字", None, None, "旧问题")


@pytest.fixture
def task():
    return TaskState(
        files=[FileRecord(name, name, 128) for name in ("001.psd", "002.psd")],
        issues=[Issue("001.psd", "1", "对白", "错字", "新问题")],
    )


def select(task, tmp_path, roles=ROLE_REVIEWER):
    sync = PoprakoSyncController(task, tmp_path, now=lambda: datetime(2026, 12, 18, 12, 30))
    sync.set_user(USER)
    sync.select_team(replace(TEAM, roles=roles))
    sync.select_workset(WORKSET)
    sync.select_comic(COMIC)
    sync.select_chapter(CHAPTER.id)
    return sync


def load(sync, chapter, pages, issues, assignments):
    target = sync.begin_chapter_load()
    assert target is not None
    return sync.load_chapter(target, chapter, pages, issues, assignments)


def test_login_and_explicit_chapter_load_are_required(task, tmp_path):
    empty = PoprakoSyncController(None, None)
    assert "未打开任务" in empty.state.upload_blockers()[0]
    sync = PoprakoSyncController(task, tmp_path)
    assert "登录" in sync.state.upload_blockers()[0]
    assert "登录" in sync.state.join_blocker()
    sync.set_user(USER)
    sync.select_chapter(CHAPTER.id)
    assert sync.begin_chapter_load() is None
    assert "选择章节" in sync.state.upload_blockers()[0]
    sync = select(task, tmp_path)
    assert "加载章节信息" in sync.state.upload_blockers()[0]
    assert sync.state.prepare_upload() is None
    load(sync, CHAPTER, PAGES, [], [REVIEWER])
    assert sync.state.prepare_upload() is not None
    assert sync.state.prepare_upload("正在上传") is None


@pytest.mark.parametrize("level", ["user", "team", "workset", "comic", "chapter"])
def test_selection_invalidates_children_and_rejects_stale_chapter(task, tmp_path, level):
    sync = select(task, tmp_path)
    original = sync.begin_chapter_load()
    sync.load_chapter(original, CHAPTER, PAGES, [REMOTE], [REVIEWER])
    assert sync.state.prepare_upload()
    if level == "user":
        sync.set_user(None)
    elif level == "team":
        sync.select_team(replace(TEAM, team_id="new"))
    elif level == "workset":
        sync.select_workset(replace(WORKSET, id="new"))
    elif level == "comic":
        sync.select_comic(replace(COMIC, id="new"))
    else:
        sync.select_chapter("new")
    outcome = sync.load_chapter(original, CHAPTER, PAGES, [REMOTE], [REVIEWER])
    assert outcome.status is ChapterLoadStatus.STALE
    state = sync.state
    assert state.chapter is None and state.preview is None
    assert not state.assignment and not state.assignments_loaded
    assert not state.artworks and not state.remote_issues and not state.mapping
    assert state.prepare_upload() is None and sync.binding_to_save() is None
    assert not task.integrations
    choice = state.target.last_choice
    if level in ("user", "team"):
        assert not choice.workset_id
    if level in ("user", "team", "workset"):
        assert not choice.comic_id
    assert state.target.chapter_id == ("new" if level == "chapter" else "")


@pytest.mark.parametrize("roles, assignments, join, upload", [
    (ROLE_PROOFREADER, None, False, False),
    (ROLE_REVIEWER, None, False, True),
    (ROLE_ADMIN, [], True, False),
    (ROLE_PROOFREADER, [], False, False),
    (ROLE_REVIEWER, [replace(REVIEWER, roles=ROLE_PROOFREADER)], True, False),
    (ROLE_PROOFREADER, [REVIEWER], False, True),
    (ROLE_REVIEWER, [REVIEWER], False, True),
    (ROLE_REVIEWER, [replace(REVIEWER, user_id="other")], True, False),
    (ROLE_REVIEWER, [replace(REVIEWER, chapter_id="other")], True, False),
])
def test_team_roles_control_join_and_assignment_controls_import(
    task, tmp_path, roles, assignments, join, upload,
):
    sync = select(task, tmp_path, roles)
    load(sync, CHAPTER, PAGES, [], assignments)
    assert (not sync.state.join_blocker()) == join
    assert (sync.state.prepare_upload() is not None) == upload
    if not upload:
        assert "监修" in sync.state.upload_blockers()[0]
    if join:
        assert sync.state.join_blocker("正在加入") == "正在加入"
        assert not sync.joined_reviewer(replace(REVIEWER, user_id="other"))
        assert not sync.joined_reviewer(replace(REVIEWER, chapter_id="other"))
        assert not sync.joined_reviewer(replace(REVIEWER, roles=ROLE_PROOFREADER))
        assert sync.state.prepare_upload() is None
        assert sync.joined_reviewer(REVIEWER)
        assert sync.state.prepare_upload() is not None
        assert "已经是" in sync.state.join_blocker()


def test_published_or_no_artwork_blocks_upload(task, tmp_path):
    sync = select(task, tmp_path)
    load(sync, replace(CHAPTER, stages=2 << 10), PAGES, [], [REVIEWER])
    assert "已发布" in sync.state.chapter_warning
    assert "已发布" in sync.state.upload_blockers()[0]
    assert sync.state.prepare_upload() is None
    load(sync, CHAPTER, [], [], [REVIEWER])
    assert not sync.state.preview and not sync.state.mapping
    assert "没有复合图页" in sync.state.upload_blockers()[0]


def test_mapping_commands_and_preflight(task, tmp_path):
    sync = select(task, tmp_path)
    result = load(sync, CHAPTER, [replace(p, raw_ident="page_01") for p in PAGES], [], [REVIEWER])
    assert result.status is ChapterLoadStatus.MATCHED
    assert result.match.ambiguous and not sync.state.mapping
    assert "还没有任何页面映射" in sync.state.upload_blockers()
    sync.align()
    initial = sync.state
    assert initial.mapping == {"001.psd": "p1", "002.psd": "p2"}
    assert sync.map_file("002.psd", "p1") == ("001.psd",)
    assert sync.state.preview.unmapped_with_issues == (("001.psd", 1),)
    assert sync.state.prepare_upload() is None
    assert len(initial.mapping) == 2
    sync.clear_mapping()
    assert not sync.state.mapping
    sync.auto_match()
    assert not sync.state.mapping
    load(sync, CHAPTER, PAGES, [], [REVIEWER])
    assert sync.state.mapping == initial.mapping
    with pytest.raises(TypeError):
        sync.state.mapping["001.psd"] = "p2"


def test_restored_mapping_preservation_and_snapshot_isolation(task, tmp_path):
    task.integrations["poprako"] = {"chapter_id": "chapter", "pages": {"001.psd": "p1"}}
    sync = select(task, tmp_path)
    result = load(sync, CHAPTER, PAGES, [REMOTE], [REVIEWER])
    assert result.status is ChapterLoadStatus.RESTORED
    request = sync.state.prepare_upload()
    assert request.preview.unmapped_without_issues == ("002.psd",)
    assert request.preview.pages_preserved == request.preview.issues_preserved == 1
    assert sync.state.unmapped_remote() == (1, (PAGES[0].display_name,))
    payload = request.payload()
    assert [p["issues"][0]["note"] for p in payload["pages"]] == ["新问题", "旧问题"]
    payload["pages"].clear()
    sync.set_preserve_unmapped(False)
    assert len(request.payload()["pages"]) == 2
    assert json.loads(request.preview.json_text) == request.payload()
    assert sync.state.preview.pages_cleared == ((PAGES[0].display_name, 1),)
    assert len(sync.state.prepare_upload().payload()["pages"]) == 1
    assert task.integrations["poprako"] == {"chapter_id": "chapter", "pages": {"001.psd": "p1"}}


def test_missing_canvas_blocks_issues_with_boxes(task, tmp_path):
    task.issues[0].rect = (0, 0, 5, 5)
    sync = select(task, tmp_path)
    load(sync, CHAPTER, PAGES, [], [REVIEWER])
    assert sync.state.prepare_upload() is None
    assert "画布尺寸" in sync.state.upload_blockers()[0]


@pytest.mark.parametrize("outcome", [
    UploadOutcome(ImportResult(2, 1), 1, 0),
    UploadOutcome(ImportResult(2, 1), 2, 1),
    UploadOutcome(ImportResult(2, 2), 1, 2),
    UploadOutcome(ImportResult(1, 1), 1, 1),
])
def test_mismatch_preserves_verified_record_and_allows_retry(task, tmp_path, outcome):
    task.integrations["poprako"] = {"last_upload_at": "previous"}
    sync = select(task, tmp_path)
    load(sync, CHAPTER, PAGES, [], [REVIEWER])
    request = sync.state.prepare_upload()
    assert sync.finish_upload(request, outcome).status is UploadStatus.MISMATCH
    assert sync.binding_to_save().last_upload_at == "previous"
    assert sync.state.prepare_upload() == request
    verified = UploadOutcome(ImportResult(2, 1), 1, 1)
    assert sync.finish_upload(request, verified).status is UploadStatus.VERIFIED
    sync.select_team(None)
    saved = sync.binding_to_save()
    assert saved.last_upload_at == "2026-12-18 12:30:00"
    assert (saved.last_page_count, saved.last_issue_count) == (2, 1)
    assert saved.chapter_id == "chapter" and saved.comic_id == "comic"
    assert task.integrations["poprako"] == {"last_upload_at": "previous"}


def test_import_failure_and_readback_failure_are_distinct():
    assert UploadResult.failure("超时", imported=False).status is UploadStatus.IMPORT_FAILED
    assert UploadResult.failure("超时", imported=True).status is UploadStatus.READBACK_FAILED


def test_switching_user_invalidates_even_an_identical_preview(task, tmp_path):
    sync = select(task, tmp_path)
    load(sync, CHAPTER, PAGES, [], [REVIEWER])
    request = sync.state.prepare_upload()
    sync.set_user(replace(USER, id="new"))
    assert sync.state.preview is None
    assert sync.state.target.last_choice.is_empty()
    sync.select_team(TEAM)
    sync.select_workset(WORKSET)
    sync.select_comic(COMIC)
    sync.select_chapter(CHAPTER.id)
    load(sync, CHAPTER, PAGES, [], [replace(REVIEWER, user_id="new")])
    assert sync.state.preview.json_text == request.preview.json_text
    assert not sync.state.accepts(request)
    result = sync.finish_upload(request, UploadOutcome(ImportResult(2, 1), 1, 1))
    assert result.status is UploadStatus.STALE
    assert not sync.binding_to_save().last_upload_at


@pytest.mark.parametrize("detail", [
    replace(CHAPTER, id=""),
    replace(CHAPTER, id="wrong"),
    replace(CHAPTER, comic_id="wrong"),
])
def test_only_current_load_reports_invalid_details(task, tmp_path, detail):
    sync = select(task, tmp_path)
    first = sync.begin_chapter_load()
    second = sync.begin_chapter_load()
    assert sync.load_chapter(first, detail, PAGES, [], [REVIEWER]).status is ChapterLoadStatus.STALE
    invalid = sync.load_chapter(second, detail, PAGES, [REMOTE], [REVIEWER])
    assert invalid.status is ChapterLoadStatus.INVALID
    assert sync.state.target.chapter_id == CHAPTER.id
    assert not sync.state.chapter and not sync.state.artworks and not sync.state.preview
    assert not sync.state.remote_issues and not sync.state.assignment
    assert not sync.binding_to_save() and not sync.state.prepare_upload()
    assert sync.load_chapter(second, CHAPTER, PAGES, [], []).status is ChapterLoadStatus.STALE
    assert load(sync, CHAPTER, PAGES, [], [REVIEWER]).status is ChapterLoadStatus.MATCHED
    assert sync.state.prepare_upload()
    assert sync.load_chapter(second, detail, PAGES, [], []).status is ChapterLoadStatus.STALE
    assert sync.state.prepare_upload()


def test_server_identity_ignores_whitespace_and_slashes_but_retains_api_path(task, tmp_path):
    sync = select(task, tmp_path)
    load(sync, CHAPTER, PAGES, [], [REVIEWER])
    sync.map_file("002.psd", None)
    assert not sync.set_user(USER, server=f"  {API_BASE_URL}///  ")
    assert sync.state.mapping == {"001.psd": "p1"}
    assert sync.set_user(USER, server=f"{API_BASE_URL}/other")
    assert sync.state.preview is None and sync.state.target.last_choice.is_empty()
