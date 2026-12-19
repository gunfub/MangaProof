# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""将标注命令接到画布、问题面板、红框按钮和快捷键。"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import replace

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QAction

from mangaproof.camera.centering import POSITION_FAST, auto_box_rect
from mangaproof.config.settings import Settings
from mangaproof.review.annotations import (
    AnnotationCommands, AutoBoxProblem, CanvasResult, IssueRequest, ReviewHint, ReviewStep,
)
from mangaproof.review.session import TaskSession
from mangaproof.review.state import FAILED, PASSED
from mangaproof.ui.dialogs import IssueDialog
from mangaproof.ui.issue_panel import IssuePanel
from mangaproof.ui.shortcuts import ShortcutManager
from mangaproof.ui.viewer_widget import ViewerWidget

log = logging.getLogger(__name__)


class AnnotationControls(QObject):
    interrupt_compare = Signal()
    review_changed = Signal()
    advance = Signal()
    check_completion = Signal()
    message = Signal(str, int)

    def __init__(
        self, session: TaskSession, settings: Settings, shortcuts: ShortcutManager,
        viewer: ViewerWidget, panel: IssuePanel, redraw: QAction, *,
        save_settings: Callable[[Settings], bool], announced: Callable[[], bool],
    ):
        super().__init__(viewer)
        self._commands = AnnotationCommands(session)
        self._session = session
        self._settings = settings
        self._save_settings = save_settings
        self._announced = announced
        self._shortcuts = shortcuts
        self._viewer = viewer
        self._panel = panel
        self._redraw = redraw

        viewer.rect_drawn.connect(self._rect_drawn)
        viewer.issue_drawn.connect(self._issue_drawn)
        viewer.pending_changed.connect(self._sync_mode)
        redraw.toggled.connect(self._toggle_action)
        panel.set_continuous(settings.continuous_annotation)
        panel.status_change_requested.connect(self._review)
        panel.add_issue_requested.connect(self._begin)
        panel.continuous_toggled.connect(self._toggle_continuous)
        panel.auto_box_requested.connect(self.auto_box)
        panel.custom_comment_requested.connect(self._comment)
        panel.edit_issue_requested.connect(self._edit)
        panel.delete_issue_requested.connect(self._delete)
        shortcuts.issue_requested.connect(self._begin)
        shortcuts.activated("pass_layer").connect(self.mark_pass)
        shortcuts.activated("fail_layer").connect(self.mark_fail)
        shortcuts.activated("cancel_operation").connect(self.cancel)
        shortcuts.activated("custom_comment").connect(self._comment)
        shortcuts.activated("redraw_mode").connect(self.toggle_redraw)
        shortcuts.activated("auto_box").connect(self.auto_box)

    def refresh_shortcuts(self) -> None:
        keys = self._shortcuts.issue_keys
        mode = self._viewer.drawing
        if mode.for_scheme(keys) != mode:
            self._viewer.cancel_pending()

        key = self._shortcuts.display_key
        bindings = {
            "pass": key("pass_layer"), "fail": key("fail_layer"),
            "redraw": key("redraw_mode"), "auto_box": key("auto_box"),
            "custom": key("custom_comment"), "cancel": key("cancel_operation"),
        }
        tips = [f"问题类型快捷键（方案：{self._settings.issue_scheme}）："]
        tips.extend(f"{binding}　{name}" for name, binding in keys.items() if binding)
        tips.append(f"{bindings['custom']}　自定义批注")
        tips.append(f"{bindings['cancel']}　取消拖框")
        self._panel.set_shortcut_labels(bindings, "\n".join(tips))
        self._refresh_hint()

    def mark_pass(self) -> None:
        self._review(PASSED, keyboard=True)

    def mark_fail(self) -> None:
        self._review(FAILED, keyboard=True)

    def _review(self, status: str, *, keyboard: bool = False) -> None:
        result = self._commands.review(status, keyboard=keyboard, announced=self._announced())
        if result is None:
            return
        if result.interrupt_compare:
            self.interrupt_compare.emit()
        if result.changed:
            self.review_changed.emit()
        if result.focus_canvas:
            self._viewer.setFocus()
        if result.hint is ReviewHint.CLEAR:
            self._panel.set_hint("")
        elif result.hint is ReviewHint.FAILED:
            self._panel.set_hint(
                "已标记 ✗ 未通过 — 可拖框添加问题或输入自定义批注；"
                f"{self._shortcuts.display_key('pass_layer')} 跳到下一个未监制图层。"
            )
        if result.step is ReviewStep.ADVANCE:
            self.advance.emit()
        elif result.step is ReviewStep.CHECK_COMPLETION:
            self.check_completion.emit()
        elif result.step is ReviewStep.HINT_COMPLETION:
            key = self._shortcuts.display_key("pass_layer")
            tail = "并生成返修单" if self._settings.generate_pdf_on_complete else ""
            self.message.emit(f"所有图层已检查 — 按 {key} 结束{tail}", 5000)

    def _apply(self, result: CanvasResult | None) -> None:
        if result is None:
            return
        if result.interrupt_compare:
            self.interrupt_compare.emit()
        if result.changed:
            self.review_changed.emit()
        if result.mode is not None:
            self._viewer.set_drawing(result.mode)
        if result.focus_canvas:
            self._viewer.setFocus()

    def _begin(self, issue_type: str | None = None) -> None:
        self._apply(self._commands.begin(issue_type))

    def toggle_redraw(self) -> None:
        self._apply(self._commands.toggle_redraw(self._viewer.drawing))

    def _toggle_action(self, checked: bool) -> None:
        if checked != self._viewer.redraw_mode:
            self.toggle_redraw()
            if checked != self._viewer.redraw_mode:
                self._redraw.setChecked(self._viewer.redraw_mode)

    def cancel(self) -> None:
        self._apply(self._commands.cancel(self._viewer.drawing))

    def _sync_mode(self) -> None:
        self._redraw.setChecked(self._viewer.redraw_mode)
        self._panel.set_auto_box_enabled(self._viewer.any_issue_mode())
        if self._viewer.any_issue_mode():
            self._refresh_hint()
        else:
            self._panel.set_hint("")

    def _hint(self, prefix: str) -> str:
        tail = (
            "连续标注中，可接着标下一个"
            if self._settings.continuous_annotation else "标完一个自动退出"
        )
        cancel = self._shortcuts.display_key("cancel_operation")
        return f"{prefix}（{tail}；{cancel} 取消）"

    def _refresh_hint(self) -> None:
        if self._viewer.any_issue_mode():
            pending = self._viewer.pending_type
            prefix = (
                f"请在画布上拖拽红框：{pending}"
                if pending is not None else "拖框模式：在画布上拖拽红框"
            )
            self._panel.set_hint(self._hint(prefix))

    def _toggle_continuous(self, enabled: bool) -> None:
        if not self._save_settings(replace(self._settings, continuous_annotation=enabled)):
            self._panel.set_continuous(self._settings.continuous_annotation)
            return
        self.message.emit(
            "连续标注：开启（标完一个问题仍保持拖框模式）"
            if enabled else "连续标注：关闭（标完一个问题自动退出拖框模式）",
            4000,
        )
        self._refresh_hint()

    def auto_box(self) -> None:
        doc = self._viewer.document
        if doc is None:
            return

        def bounds(pos):
            layer = doc.layers[pos.index]
            try:
                return auto_box_rect(layer, position_mode=self._settings.position_mode)
            except Exception:
                log.exception("自动框选无法读取图层 %s，改用原始边框", pos.layer_id)
                return auto_box_rect(layer, position_mode=POSITION_FAST)

        request = self._commands.auto_box(self._viewer.drawing, bounds)
        if request is AutoBoxProblem.NOT_DRAWING:
            key = self._shortcuts.display_key("redraw_mode")
            self.message.emit(
                f"自动框选：请先进入拖框模式（{key} 红框模式，或按问题类型快捷键）", 5000,
            )
            self._panel.set_hint(self._hint(f"自动框选需先进入拖框模式：按 {key} 或问题类型快捷键"))
        elif request is AutoBoxProblem.EMPTY_LAYER:
            name = doc.layers[self._session.position.index].name
            self.message.emit(f"自动框选：图层「{name}」没有可框选的内容", 5000)
        else:
            self._prompt(request)

    def _rect_drawn(self, x: float, y: float, w: float, h: float) -> None:
        self._prompt(self._commands.draw((x, y, w, h)))

    def _issue_drawn(self, issue_type: str, x: float, y: float, w: float, h: float) -> None:
        self._prompt(self._commands.draw((x, y, w, h), issue_type))

    def _comment(self) -> None:
        self._prompt(self._commands.comment())

    def _edit(self, issue_id: str) -> None:
        self._prompt(self._commands.edit(issue_id))

    def _delete(self, issue_id: str) -> None:
        if self._commands.delete(issue_id):
            self.review_changed.emit()

    def _prompt(self, request: IssueRequest | None) -> None:
        if request is None:
            return
        self._apply(request.before_dialog(continuous=self._settings.continuous_annotation))
        # DrawingMode 不可变。即使用户再次选择同一类型，也属于一次新操作。
        mode_at_open = self._viewer.drawing
        if request.issue is not None:
            title = "编辑问题"
        elif request.drawing is None:
            title = "自定义批注"
        else:
            title = f"添加问题：{request.default_type}" if request.default_type else "添加问题"
        keys = self._shortcuts.issue_keys
        dialog = IssueDialog(
            list(keys), self._viewer.window(), type_keys=keys, title=title,
            default_type=request.default_type, issue=request.issue,
            rect=request.rect, auto_pick=request.automatic,
        )
        try:
            accepted = dialog.exec() == IssueDialog.DialogCode.Accepted
            values = dialog.result_values() if accepted else None
        finally:
            dialog.deleteLater()
        self._apply(self._commands.finish(
            request, values, continuous=self._settings.continuous_annotation,
            types=self._shortcuts.issue_keys,
            mode_replaced=self._viewer.drawing is not mode_at_open,
        ))
