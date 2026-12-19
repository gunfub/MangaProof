# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""目标章节。上级改变时清空所有下级，标记上次选择但不自动请求下一级。"""

from __future__ import annotations

from collections.abc import Iterable

from PySide6.QtCore import QSignalBlocker, Signal
from PySide6.QtWidgets import QComboBox, QLabel

from mangaproof.poprako.last_choice import LastChoiceStore
from mangaproof.poprako.models import (
    PHASE_LABELS, Assignment, Chapter, Comic, Membership, Workset, roles_text, stage_phases,
)
from mangaproof.poprako.sync import ChapterLoadStatus, PoprakoSyncController, SyncTarget
from mangaproof.poprako.title_match import RankedComic
from mangaproof.ui.poprako_comics import ComicCombo, ComicsProgress
from mangaproof.ui.poprako_page import SyncCombo, SyncPage, action
from mangaproof.ui.theme import COLOR_TEXT, COLOR_TEXT_DIM, COLOR_WARN
from mangaproof.ui.widgets import ToggleSwitch


def _fill(
    combo: QComboBox, placeholder: str, items: Iterable[tuple[str, str]] = (), last_id: str = "",
) -> None:
    with QSignalBlocker(combo):
        combo.clear()
        combo.addItem(placeholder, None)
        for text, value in items:
            combo.addItem(text + ("（上次）" if last_id and value == last_id else ""), value)
        combo.setCurrentIndex(0)


class TargetPage(SyncPage):
    key = "target"
    chapter_changed = Signal()
    worksets_requested = Signal(str)
    comics_requested = Signal(str)
    chapters_requested = Signal(str)
    load_requested = Signal()
    join_requested = Signal()
    ranking_changed = Signal(bool)

    def __init__(
        self, nav_height: int, sync: PoprakoSyncController, *,
        rank: bool, last_store: LastChoiceStore, task_title: str,
    ):
        super().__init__(nav_height)
        self._sync = sync
        self._store = last_store
        self._last = last_store.load()
        self.task_title = task_title
        self._teams: dict[str, Membership] | None = None
        self._worksets: dict[str, Workset] = {}
        self._comics: dict[str, Comic] = {}

        rows = self.enable_scroll()
        self._team = SyncCombo()
        self._workset = SyncCombo()
        self._comic = ComicCombo()
        self._chapter = SyncCombo()
        for label, combo, changed in (
            ("团队", self._team, self._choose_team),
            ("项目集", self._workset, self._choose_workset),
            ("作品", self._comic, self._choose_comic),
            ("章节", self._chapter, self._choose_chapter),
        ):
            combo.currentIndexChanged.connect(changed)
            self.add_row(label, combo, expand=True)
        self._rank = ToggleSwitch()
        self._rank.setChecked(rank)
        self._rank.setToolTip(
            "开启后：选完项目集会一次性读完作品、按与任务名的匹配度排序，"
            "并弹出进度窗；关闭则按平台返回顺序显示"
        )
        self._rank.toggled.connect(self.ranking_changed)
        self.add_row("按名称匹配度排序作品", self._rank)
        self._stage = self.add_value("阶段")
        self._pages = self.add_value("复合图页")
        self._issues = self.add_value("现存问题")
        self._account_role = self.add_value("账号角色")
        self._project_role = self.add_value("项目角色")
        self._warning = QLabel()
        self._warning.setWordWrap(True)
        self._warning.setStyleSheet(f"color: {COLOR_WARN};")
        self._warning.hide()
        rows.addWidget(self._warning)
        self._clear = action("清空所有选择", self._clear_all)
        self._join = action("加入监修分工", self.join_requested.emit)
        self._load = action("加载章节信息", self.load_requested.emit)
        self.add_actions(self._clear, self._join, self._load)
        self.reset_identity()

    @property
    def needs_teams(self) -> bool:
        state = self._sync.state
        return state.task_open and state.user is not None and self._teams is None

    def set_available(self, busy: str | None, pending: str) -> None:
        state = self._sync.state
        self.setEnabled(state.task_open and state.user is not None)
        idle = not busy
        target = state.target
        self._team.setEnabled(idle and self._teams is not None)
        self._workset.setEnabled(idle and target.membership is not None and bool(self._worksets))
        self._comic.setEnabled(idle and target.workset is not None and bool(self._comics))
        self._chapter.setEnabled(idle and target.comic is not None and self._chapter.count() > 1)
        self._rank.setEnabled(idle)
        self._clear.setEnabled(idle and target.membership is not None)
        self._load.setEnabled(bool(idle and target.chapter_id and not pending))
        self._load.setToolTip(pending or (
            "读取该章节的详情、复合图页、现有问题与分工" if target.chapter_id
            else "请先逐级选择团队 / 项目集 / 作品 / 章节"
        ))
        blocker = state.join_blocker(busy)
        self._join.setEnabled(not blocker)
        self._join.setToolTip(blocker or "把自己加入该章节的「监修」分工（团队角色需为监修或管理员）")

    def restore_ranking(self, checked: bool) -> None:
        # 阻止本页再次发出保存请求。开关自身仍需收到 toggled 才会回退滑块。
        with QSignalBlocker(self):
            self._rank.setChecked(checked)

    def reset_identity(self) -> None:
        self._teams = None
        _fill(self._team, "请选择团队" if self._sync.state.user else "请先登录")
        self._reset_worksets()

    def _reset_worksets(self) -> None:
        self._worksets.clear()
        _fill(self._workset, "请先选择团队")
        self._reset_comics()

    def _reset_comics(self) -> None:
        self._comics.clear()
        self._comic.reset("请先选择项目集")
        _fill(self._chapter, "请先选择作品")

    def _clear_all(self) -> None:
        # 清空本次选择时保留历史标注和已读过的团队列表。
        self._sync.select_team(None)
        self._reset_worksets()
        self._fill_teams()
        self.chapter_changed.emit()
        self.notice.emit("已清空选择", "info")

    def _fill_teams(self) -> None:
        rows = ((item.display_name, item.team_id) for item in (self._teams or {}).values())
        _fill(self._team, "请选择团队", rows, self._last.team_id)

    def show_teams(self, teams: list[Membership]) -> None:
        self._teams = {item.team_id: item for item in teams}
        self._fill_teams()
        if teams:
            self.notice.emit(f"请选择团队（共 {len(teams)} 个）", "info")
        else:
            self.notice.emit("该账号还没有加入任何团队", "warn")

    def teams_failed(self) -> None:
        _fill(self._team, "读取失败，请重新进入本页")

    def _remember(self, level: QComboBox) -> None:
        # 落盘只反映本次明确的选择。沿原路径展开时保留内存中的下级标注，
        # 切换分支或显式选择占位项后丢弃旧标注。
        choice = self._sync.state.target.last_choice
        self._store.save(choice)
        if level is self._team and choice.team_id and choice.team_id == self._last.team_id:
            return
        if level is self._workset and choice.workset_id and choice.workset_id == self._last.workset_id:
            return
        self._last = choice

    def _selected_id(self, combo: QComboBox, label: str) -> str | None:
        """真实条目缺少 ID 时按取消选择处理，仍走完整的下级清理流程。"""
        if combo.currentIndex() <= 0:
            return None
        value = combo.currentData()
        if isinstance(value, str) and value.strip():
            return value
        with QSignalBlocker(combo):
            combo.setCurrentIndex(0)
        self.notice.emit(f"平台返回的{label}缺少 ID，请重新选择", "error")
        return None

    def _choose_team(self) -> None:
        team_id = self._selected_id(self._team, "团队")
        team = self._teams.get(team_id) if self._teams and team_id else None
        self._sync.select_team(team)
        self._reset_worksets()
        self._remember(self._team)
        self.chapter_changed.emit()
        if team:
            _fill(self._workset, "正在读取项目集…")
            self.worksets_requested.emit(team.team_id)

    def show_worksets(self, worksets: list[Workset]) -> None:
        self._worksets = {item.id: item for item in worksets}
        rows = ((item.name, item.id) for item in worksets)
        _fill(self._workset, "请选择项目集", rows, self._last.workset_id)
        if worksets:
            self.notice.emit(f"请选择项目集（共 {len(worksets)} 个）", "info")
        else:
            self.notice.emit("该团队下没有项目集", "warn")

    def worksets_failed(self) -> None:
        _fill(self._workset, "读取失败，请重新选择团队")

    def _choose_workset(self) -> None:
        workset_id = self._selected_id(self._workset, "项目集")
        workset = self._worksets.get(workset_id) if workset_id else None
        self._sync.select_workset(workset)
        self._reset_comics()
        self._remember(self._workset)
        self.chapter_changed.emit()
        if workset:
            self._comic.reset("正在读取作品…")
            self.comics_requested.emit(workset.id)

    def start_ranking(self) -> ComicsProgress:
        progress = ComicsProgress(self)
        progress.show()
        return progress

    def finish_ranking(self) -> None:
        for progress in self.findChildren(ComicsProgress):
            if progress.isVisible():
                progress.accept()

    def show_comics(self, comics: list[Comic]) -> None:
        self._show_entries([RankedComic(item, 0.0, None) for item in comics], ranked=False)

    def show_ranked(self, entries: list[RankedComic]) -> None:
        self._show_entries(entries, ranked=True)

    def _show_entries(self, entries: list[RankedComic], *, ranked: bool) -> None:
        self._comics = {entry.comic.id: entry.comic for entry in entries}
        self._comic.set_entries(entries, self.task_title, self._last.comic_id, ranked=ranked)
        if not entries:
            self.notice.emit("该项目集下没有作品", "warn")
        elif ranked:
            top = entries[0]
            self.notice.emit(f"作品已按匹配度排序（最匹配：{top.comic.title} {top.score:.2f}）", "info")
        else:
            self.notice.emit(f"共 {len(entries)} 部作品（未排序）", "info")

    def comics_failed(self) -> None:
        self._comic.reset("作品读取失败，请重选项目集")

    def _choose_comic(self) -> None:
        comic_id = self._selected_id(self._comic, "作品")
        comic = self._comics.get(comic_id) if comic_id else None
        self._sync.select_comic(comic)
        self._remember(self._comic)
        _fill(self._chapter, "正在读取章节…" if comic else "请先选择作品")
        self.chapter_changed.emit()
        if comic:
            self.chapters_requested.emit(comic.id)

    def show_chapters(self, chapters: list[Chapter]) -> None:
        if chapters:
            _fill(self._chapter, "请选择章节", ((item.label, item.id) for item in chapters))
            self.notice.emit(f"请选择章节（共 {len(chapters)} 个）", "info")
        else:
            _fill(self._chapter, "（该作品下没有章节）")
            self.notice.emit("该作品下没有章节", "warn")

    def chapters_failed(self) -> None:
        _fill(self._chapter, "读取失败，请重新选择作品")

    def _choose_chapter(self) -> None:
        chapter_id = self._selected_id(self._chapter, "章节") or ""
        self._sync.select_chapter(chapter_id)
        self.chapter_changed.emit()
        if chapter_id:
            self.notice.emit("已选择章节，点「加载章节信息」继续", "info")

    def receive_chapter(self, target: SyncTarget, data: tuple) -> None:
        loaded = self._sync.load_chapter(target, *data)
        if loaded.status is ChapterLoadStatus.STALE:
            return
        if loaded.status is ChapterLoadStatus.INVALID:
            self.notice.emit("返回的章节信息与当前选择不符，请点「加载章节信息」重试", "error")
            return
        self.chapter_changed.emit()
        result = loaded.match
        if result and result.ambiguous:
            self.notice.emit(
                f"自动匹配完成，但有 {len(result.ambiguous)} 个文件存在同名候选，请手动选择", "warn",
            )
        elif result and result.unmatched_local:
            self.notice.emit(f"自动匹配完成，{result.matched_count}/{len(self._sync.files)} 页已映射", "info")

    def joined(self, joined: Assignment) -> None:
        if not self._sync.joined_reviewer(joined):
            self.notice.emit("返回的监修分工与当前账号或章节不符，请重新加载章节信息", "warn")
            return
        self.show_details()
        self.notice.emit("已加入该章节的监修分工，现在可以上传问题了", "ok")

    def show_details(self) -> None:
        state = self._sync.state
        chapter = state.chapter
        if chapter is None:
            for label in (self._stage, self._pages, self._issues):
                label.setText("—")
        else:
            active = [
                f"{name}{PHASE_LABELS[phase]}"
                for name, phase in stage_phases(chapter.stages) if phase != "pending"
            ]
            self._stage.setText(" · ".join(active) if active else "未开始")
            self._pages.setText(f"{len(state.artworks)} 页")
            self._issues.setText(f"{len(state.remote_issues)} 条（上传会整体替换）")
        self._warning.setText(state.chapter_warning)
        self._warning.setVisible(bool(state.chapter_warning))
        self._show_roles()

    def _show_roles(self) -> None:
        state = self._sync.state
        team = state.target.membership
        self._account_role.setText(roles_text(team.roles) if team else "—")
        text, color = "—", COLOR_TEXT_DIM
        if state.chapter and state.assignments_loaded:
            if state.assignment is None:
                text = "无（未参与）"
            else:
                suffix = "（可导入）" if state.is_reviewer else "（不可导入）"
                text = f"{roles_text(state.assignment.roles)}{suffix}"
                color = COLOR_TEXT if state.is_reviewer else COLOR_WARN
        self._project_role.setText(text)
        self._project_role.setStyleSheet(f"color: {color};")
