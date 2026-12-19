# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""图层判定、标注模式和问题编辑。会话提供已提交的位置，画布提供当前拖框模式。"""

from __future__ import annotations

import logging
from collections.abc import Callable, Collection
from dataclasses import dataclass
from enum import Enum, auto

from mangaproof.review.issue import Issue
from mangaproof.review.session import Position, TaskSession
from mangaproof.review.state import FAILED, PASSED, TaskState

log = logging.getLogger(__name__)
Rect = tuple[float, float, float, float]


@dataclass(frozen=True)
class DrawingMode:
    """浏览、自由拖框或已选类型。画布和命令共用这一份模式。"""

    redraw: bool = False
    issue_type: str | None = None

    def __post_init__(self) -> None:
        if self.redraw and self.issue_type is not None:
            raise ValueError("自由拖框与预选问题类型互斥")

    @classmethod
    def begin(cls, issue_type: str | None) -> DrawingMode:
        return cls(redraw=issue_type is None, issue_type=issue_type)

    @property
    def active(self) -> bool:
        return self.redraw or self.issue_type is not None

    def for_scheme(self, types: Collection[str]) -> DrawingMode:
        # 换方案时，类型仍在列表内就保持待选，即使快捷键已改绑。
        if self.issue_type is not None and self.issue_type not in types:
            return DrawingMode()
        return self


class ReviewStep(Enum):
    STAY = auto()
    ADVANCE = auto()
    CHECK_COMPLETION = auto()
    HINT_COMPLETION = auto()


class ReviewHint(Enum):
    CLEAR = auto()
    FAILED = auto()


@dataclass(frozen=True)
class ReviewResult:
    changed: bool
    interrupt_compare: bool
    step: ReviewStep
    hint: ReviewHint | None

    @property
    def focus_canvas(self) -> bool:
        return self.step is not ReviewStep.ADVANCE


@dataclass(frozen=True)
class CanvasResult:
    # None 表示保持现状，DrawingMode() 表示明确退出拖框。
    mode: DrawingMode | None = None
    focus_canvas: bool = False
    interrupt_compare: bool = False
    changed: bool = False


class AutoBoxProblem(Enum):
    NOT_DRAWING = auto()
    EMPTY_LAYER = auto()


@dataclass(frozen=True)
class IssueRequest:
    """弹窗存续期间只保留任务引用及原位置，不依赖会随自动保存变化的修订号。"""

    task: TaskState
    position: Position
    rect: Rect | None = None
    drawing: DrawingMode | None = None
    automatic: bool = False
    issue: Issue | None = None
    original_values: tuple[str, str] | None = None

    @property
    def default_type(self) -> str | None:
        if self.drawing is not None:
            return self.drawing.issue_type
        return "其它" if self.issue is None else None

    def before_dialog(self, *, continuous: bool) -> CanvasResult:
        # 单次拖框先退出，防止弹窗期间切层带走旧模式。选类型后也可能再次开启对比。
        return CanvasResult(
            mode=DrawingMode() if self.drawing is not None and not continuous else None,
            interrupt_compare=self.issue is None,
        )

    def still_current(self, session: TaskSession) -> bool:
        if session.read_only or self.task is not session.task or self.position != session.position:
            return False
        issue = self.issue
        return issue is None or (
            self.task.issue_by_id(issue.issue_id) is issue
            and (issue.file, issue.layer_id) == (self.position.file, self.position.layer_id)
            and (issue.type, issue.comment) == self.original_values
        )


class AnnotationCommands:
    def __init__(self, session: TaskSession):
        self._session = session

    def _target(self) -> tuple[TaskState, Position] | None:
        if self._session.read_only:
            return None
        task, pos = self._session.task, self._session.position
        return (task, pos) if task is not None and pos.index >= 0 else None

    def review(self, status: str, *, keyboard: bool, announced: bool) -> ReviewResult | None:
        """Enter 跳过已有判定。面板可以改判。未通过时先让用户继续标注。"""
        target = self._target()
        if target is None:
            return None
        task, pos = target
        advance = keyboard and status == PASSED
        changed = task.set_status(pos.file, pos.layer_id, status, only_if_unreviewed=advance)
        if changed:
            self._session.mark_changed()
            if keyboard:
                log.info("图层%s：%s/%s", "通过" if advance else "未通过", pos.file, pos.layer_id)
        hint = None if keyboard else ReviewHint.CLEAR
        step = ReviewStep.STAY
        if advance:
            step = ReviewStep.ADVANCE
        elif status != FAILED:
            step = ReviewStep.CHECK_COMPLETION
        elif changed or not announced:
            if keyboard:
                hint = ReviewHint.FAILED
            if self._session.all_reviewed():
                step = ReviewStep.HINT_COMPLETION
        return ReviewResult(changed, interrupt_compare=keyboard, step=step, hint=hint)

    def begin(self, issue_type: str | None = None) -> CanvasResult | None:
        if self._target() is None:
            return None
        return CanvasResult(DrawingMode.begin(issue_type), focus_canvas=True, interrupt_compare=True)

    def toggle_redraw(self, mode: DrawingMode) -> CanvasResult | None:
        if self._session.read_only or not self._session.position.file:
            return None
        return CanvasResult(DrawingMode(redraw=not mode.redraw), interrupt_compare=True)

    @staticmethod
    def cancel(mode: DrawingMode) -> CanvasResult:
        if mode.active:
            return CanvasResult(DrawingMode())
        return CanvasResult(interrupt_compare=True)

    def draw(self, rect: Rect, issue_type: str | None = None) -> IssueRequest | None:
        target = self._target()
        if target is None:
            return None
        return IssueRequest(*target, rect, DrawingMode.begin(issue_type))

    def auto_box(
        self, mode: DrawingMode, bounds: Callable[[Position], Rect | None],
    ) -> IssueRequest | AutoBoxProblem | None:
        target = self._target()
        if target is None:
            return None
        if not mode.active:
            return AutoBoxProblem.NOT_DRAWING
        task, pos = target
        rect = bounds(pos)
        if rect is None:
            return AutoBoxProblem.EMPTY_LAYER
        log.info("自动框选：%s %s → %s", pos.file, pos.layer_id, rect)
        return IssueRequest(task, pos, rect, mode, automatic=True)

    def comment(self) -> IssueRequest | None:
        target = self._target()
        return IssueRequest(*target) if target is not None else None

    def edit(self, issue_id: str) -> IssueRequest | None:
        target = self._target()
        if target is None:
            return None
        task, pos = target
        issue = task.issue_by_id(issue_id)
        if issue is None or (issue.file, issue.layer_id) != (pos.file, pos.layer_id):
            return None
        return IssueRequest(task, pos, issue=issue, original_values=(issue.type, issue.comment))

    def delete(self, issue_id: str) -> bool:
        request = self.edit(issue_id)
        if request is None or not request.task.remove_issue(issue_id):
            return False
        self._session.mark_changed()
        return True

    def finish(
        self, request: IssueRequest, values: tuple[str, str] | None, *,
        continuous: bool, types: Collection[str], mode_replaced: bool = False,
    ) -> CanvasResult | None:
        """取消也要收尾拖框。任务或层已切换时不再提交，也不影响新的拖框和焦点。"""
        task, pos = request.task, request.position
        if not request.still_current(self._session):
            return None
        issue = request.issue
        if issue is not None:
            if values is None or not task.update_issue(issue.issue_id, *values):
                return None
            self._session.mark_changed()
            return CanvasResult(changed=True)

        if values is not None:
            name = self._session.layer_names(pos.file)[pos.index]
            task.add_issue(pos.file, pos.layer_id, name, *values, request.rect or (0, 0, 0, 0))
            task.set_status(pos.file, pos.layer_id, FAILED)
            # 已经未通过的层再加一条问题也只产生一次变更。
            self._session.mark_changed()

        if mode_replaced:
            # 目标仍有效，保留输入内容。模式、提示和焦点由后一次操作决定。
            return CanvasResult(changed=values is not None)
        mode = request.drawing
        if mode is not None:
            mode = mode.for_scheme(types) if continuous else DrawingMode()
        return CanvasResult(mode, focus_canvas=values is not None, changed=values is not None)
