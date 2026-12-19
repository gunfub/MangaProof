# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""一次 Poprako 同步中的目标、映射和上传决策。网络与界面只传入结果。"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import Enum, auto
from pathlib import Path
from types import MappingProxyType

from mangaproof.poprako import PLATFORM_NAME, normalize_base_url
from mangaproof.poprako.binding import PoprakoBinding
from mangaproof.poprako.convert import build_payload
from mangaproof.poprako.last_choice import LastChoice
from mangaproof.poprako.mapping import MatchResult, align_in_order, auto_match
from mangaproof.poprako.models import (
    ROLE_ADMIN, ROLE_REVIEWER, Assignment, Chapter, Comic, Membership, PageArtwork,
    RemoteIssue, User, Workset,
)
from mangaproof.poprako.upload import (
    UploadOutcome, UploadPreview, UploadRequest, UploadResult, UploadStatus,
)
from mangaproof.review.state import TaskState


@dataclass(frozen=True, slots=True)
class SyncTarget:
    membership: Membership | None = None
    workset: Workset | None = None
    comic: Comic | None = None
    chapter_id: str = ""

    @property
    def last_choice(self) -> LastChoice:
        return LastChoice(
            team_id=self.membership.team_id if self.membership else "",
            team_name=self.membership.display_name if self.membership else "",
            workset_id=self.workset.id if self.workset else "",
            workset_name=self.workset.name if self.workset else "",
            comic_id=self.comic.id if self.comic else "",
            comic_title=self.comic.title if self.comic else "",
        )


class ChapterLoadStatus(Enum):
    STALE = auto()
    INVALID = auto()
    RESTORED = auto()
    MATCHED = auto()


@dataclass(frozen=True, slots=True)
class ChapterLoadResult:
    status: ChapterLoadStatus
    match: MatchResult | None = None


@dataclass(frozen=True, slots=True)
class PoprakoSyncState:
    """选中章节和已加载章节分开。更换上级目标后一并撤销全部下级结果。"""

    task_open: bool
    preserve_unmapped: bool
    user: User | None = None
    target: SyncTarget = SyncTarget()
    chapter: Chapter | None = None
    artworks: tuple[PageArtwork, ...] = ()
    remote_issues: tuple[RemoteIssue, ...] = ()
    assignments_loaded: bool = False
    assignment: Assignment | None = None
    mapping: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    preview: UploadPreview | None = None

    @property
    def can_apply_for_reviewer(self) -> bool:
        membership = self.target.membership
        return bool(membership and membership.roles & (ROLE_REVIEWER | ROLE_ADMIN))

    @property
    def is_reviewer(self) -> bool:
        return bool(self.assignment and self.assignment.is_reviewer)

    @property
    def chapter_warning(self) -> str:
        if self.chapter is None:
            return ""
        if self.chapter.is_published:
            return f"⚠ 该章节已发布，{PLATFORM_NAME} 不接受问题导入"
        if self.assignments_loaded and not self.is_reviewer:
            return "⚠ 你在该章节没有「监修」分工，上传会被拒绝（可点「加入监修分工」）"
        if not self.assignments_loaded and not self.can_apply_for_reviewer:
            return "⚠ 你的账号没有「监修」角色，也读不到章节分工，上传会被拒绝"
        if not self.artworks:
            return "⚠ 该章节还没有复合图页，请先在平台上传 PSD 复合图"
        return ""

    def join_blocker(self, busy: str | None = None) -> str:
        if self.user is None:
            return "请先在「账号」页登录"
        if self.chapter is None:
            return "请先点「加载章节信息」读取该章节"
        if not self.assignments_loaded:
            return "章节分工还没读到，请重新点「加载章节信息」"
        if busy:
            return busy
        if not self.target.membership:
            return "请先选择团队"
        if not self.can_apply_for_reviewer:
            return "你的账号没有「监修」或「管理员」角色，无法申请该章节的监修分工"
        if self.is_reviewer:
            return "你已经是该章节的监修"
        return ""

    def upload_blockers(self, busy: str | None = None) -> tuple[str, ...]:
        if not self.task_open:
            return ("未打开任务：请先打开 PSD 或文件夹",)
        if busy:
            return (busy,)
        if self.user is None:
            return ("请先在「账号」页登录",)
        if self.chapter is None:
            if self.target.chapter_id:
                return ("请先点「加载章节信息」读取该章节",)
            return ("请先在「目标章节」选择章节",)
        if self.chapter.is_published:
            return (f"该章节已发布，{PLATFORM_NAME} 不接受问题导入",)
        if self.assignments_loaded:
            if not self.is_reviewer:
                return ("你在该章节没有「监修」分工，上传会被拒绝（点「加入监修分工」可自助加入）",)
        elif self.target.membership and not self.target.membership.is_reviewer:
            return ("你的账号没有「监修」角色，上传会被拒绝",)
        if not self.artworks:
            return ("该章节还没有复合图页",)
        if self.preview is None:
            return ("转换结果还没有生成",)
        return self.preview.blocking

    def prepare_upload(self, busy: str | None = None) -> UploadRequest | None:
        if self.upload_blockers(busy) or self.chapter is None or self.preview is None:
            return None
        return UploadRequest(self.chapter, self.preview)

    def accepts(self, request: UploadRequest, busy: str | None = None) -> bool:
        """确认窗口打开期间也可能刷新目标，旧预览不再授权上传。"""
        return (
            request.preview is self.preview and request.chapter == self.chapter
            and not self.upload_blockers(busy)
        )

    def unmapped_remote(self) -> tuple[int, tuple[str, ...]]:
        used = set(self.mapping.values())
        remaining = [page for page in self.artworks if page.id not in used]
        with_issues = {item.page_artwork_id for item in self.remote_issues}
        return len(remaining), tuple(p.display_name for p in remaining if p.id in with_issues)


class PoprakoSyncController:
    """对话框关闭前不修改任务。只有完整的章节绑定可以提交。"""

    def __init__(
        self, task: TaskState | None, base_dir: Path | None, *,
        preserve_unmapped: bool = True, now: Callable[[], datetime] = datetime.now,
    ):
        self._task = task
        self._base_dir = base_dir
        self._now = now
        self._server = ""
        self.files = tuple(record.relative_path for record in task.files) if task else ()
        self.issue_counts = MappingProxyType(Counter(i.file for i in task.issues) if task else {})
        self._binding = PoprakoBinding.from_task(task) if task else PoprakoBinding()
        self._verified: PoprakoBinding | None = None
        self._state = PoprakoSyncState(task is not None and base_dir is not None, preserve_unmapped)
        self._suspended: PoprakoSyncState | None = None
        self._before_reload: PoprakoSyncState | None = None

    @property
    def state(self) -> PoprakoSyncState:
        return self._state

    @property
    def last_upload_at(self) -> str:
        return (self._verified or self._binding).last_upload_at

    def set_user(self, user: User | None, *, server: str = "") -> bool:
        """服务器和用户共同确定目标范围。返回是否应重置下拉列表。"""
        previous = self._suspended or self.state
        current = previous.user
        self._suspended = self._before_reload = None
        server = normalize_base_url(server)
        if user and current and user.id and user.id == current.id and self._server == server:
            self._state = replace(previous, user=user)
            return False
        self._server = server if user else ""
        self._state = PoprakoSyncState(self.state.task_open, self.state.preserve_unmapped, user)
        return True

    def expire_login(self) -> None:
        """暂停当前草稿，重新验证同服务器的同一用户后才能继续操作。"""
        if self.state.user is not None:
            self._suspended = self._before_reload or self.state
            self._before_reload = None
            self._state = PoprakoSyncState(self.state.task_open, self.state.preserve_unmapped)

    def _select(self, target: SyncTarget) -> None:
        self._before_reload = None
        self._state = PoprakoSyncState(
            self.state.task_open, self.state.preserve_unmapped, self.state.user, target,
        )

    def select_team(self, team: Membership | None) -> None:
        if self.state.task_open and self.state.user:
            self._select(SyncTarget(team))

    def select_workset(self, workset: Workset | None) -> None:
        if self.state.target.membership:
            self._select(SyncTarget(self.state.target.membership, workset))

    def select_comic(self, comic: Comic | None) -> None:
        if self.state.target.workset:
            self._select(replace(self.state.target, comic=comic, chapter_id=""))

    def select_chapter(self, chapter_id: str) -> None:
        if self.state.target.comic:
            self._select(replace(self.state.target, chapter_id=chapter_id))

    def begin_chapter_load(self) -> SyncTarget | None:
        """每次加载新建目标快照，即使重选同一章也不接受先前的响应。"""
        if not self.state.target.chapter_id:
            return None
        previous = self.state
        self.select_chapter(self.state.target.chapter_id)
        if previous.chapter:
            self._before_reload = previous
        return self.state.target

    def load_chapter(
        self, target: SyncTarget, chapter: Chapter, pages: Sequence[PageArtwork],
        issues: Sequence[RemoteIssue], assignments: Sequence[Assignment] | None,
    ) -> ChapterLoadResult:
        """只接收当前选择的章节。None 分工表示未读到，空列表表示已确认无人参与。"""
        state = self.state
        if (
            target is not state.target or not state.user
            or not target.comic or not target.chapter_id or state.chapter
        ):
            return ChapterLoadResult(ChapterLoadStatus.STALE)
        self._before_reload = None
        if (
            not chapter.id or chapter.id != target.chapter_id
            or (chapter.comic_id and chapter.comic_id != target.comic.id)
        ):
            # 保留选择供用户重试，本次请求的快照不能再被接受。
            self.select_chapter(target.chapter_id)
            return ChapterLoadResult(ChapterLoadStatus.INVALID)
        assignment = next((
            item for item in assignments or ()
            if state.user.id and item.user_id == state.user.id and item.chapter_id == chapter.id
        ), None)
        self._state = replace(
            state, chapter=chapter, artworks=tuple(pages), remote_issues=tuple(issues),
            assignments_loaded=assignments is not None, assignment=assignment,
        )
        restored = self._binding.restore_pages(chapter.id, self.files, pages)
        if restored is None:
            return ChapterLoadResult(ChapterLoadStatus.MATCHED, self.auto_match())
        self._set_mapping(restored)
        return ChapterLoadResult(ChapterLoadStatus.RESTORED)

    def joined_reviewer(self, joined: Assignment) -> bool:
        state = self.state
        if (
            state.join_blocker() or not state.chapter or not state.user
            or not joined.user_id or joined.user_id != state.user.id
            or joined.chapter_id != state.chapter.id or not joined.is_reviewer
        ):
            return False
        self._state = replace(state, assignment=joined, assignments_loaded=True)
        return True

    def auto_match(self) -> MatchResult:
        result = auto_match(self.files, self.state.artworks)
        self._set_mapping(result.mapping)
        return result

    def align(self) -> None:
        self._set_mapping(align_in_order(self.files, self.state.artworks))

    def clear_mapping(self) -> None:
        self._set_mapping({})

    def map_file(self, name: str, page_id: str | None) -> tuple[str, ...]:
        """同一页只能给一个文件，返回需联动清除的其他文件。"""
        if name not in self.files or (page_id and all(p.id != page_id for p in self.state.artworks)):
            return ()
        mapping = dict(self.state.mapping)
        mapping.pop(name, None)
        removed = tuple(key for key, value in mapping.items() if value == page_id)
        for key in removed:
            del mapping[key]
        if page_id:
            mapping[name] = page_id
        self._set_mapping(mapping)
        return removed

    def set_preserve_unmapped(self, preserve: bool) -> None:
        self._state = replace(self.state, preserve_unmapped=preserve)
        self._set_mapping(self.state.mapping)

    def _set_mapping(self, mapping: Mapping[str, str]) -> None:
        state = self.state
        if not state.chapter or not self._task or self._base_dir is None:
            return
        preview = None
        if state.artworks:
            payload, report = build_payload(
                files=self.files, issues=self._task.issues, base_dir=self._base_dir,
                mapping=mapping, pages=state.artworks, remote_issues=state.remote_issues,
                preserve_unmapped=state.preserve_unmapped,
            )
            preview = UploadPreview.from_payload(payload, report)
        self._state = replace(state, mapping=MappingProxyType(dict(mapping)), preview=preview)

    def finish_upload(self, request: UploadRequest, outcome: UploadOutcome) -> UploadResult:
        binding = self.binding_to_save()
        if not binding or not self.state.accepts(request):
            return UploadResult(
                UploadStatus.STALE, "上传已返回成功，但当前预览已变化，请在平台核对",
            )
        if not outcome.verifies(request):
            return UploadResult(
                UploadStatus.MISMATCH, "上传已返回成功，但回读校验与提交的条数不一致，请在平台核对",
            )
        result = outcome.result
        self._verified = replace(
            binding, last_upload_at=self._now().strftime("%Y-%m-%d %H:%M:%S"),
            last_page_count=result.imported_page_count, last_issue_count=result.imported_issue_count,
        )
        return UploadResult(
            UploadStatus.VERIFIED,
            f"已同步：{result.imported_page_count} 页 {result.imported_issue_count} 条",
        )

    def binding_to_save(self) -> PoprakoBinding | None:
        """换目标但尚未加载新章节时，保留本次已校验的同步记录或保持任务原样。"""
        state = self._suspended or self.state
        if not state.chapter:
            return self._verified
        choice = state.target.last_choice
        return replace(
            self._verified or self._binding, team_id=choice.team_id,
            workset_id=choice.workset_id, comic_id=choice.comic_id,
            chapter_id=state.chapter.id, chapter_label=state.chapter.label, pages=state.mapping,
        )
