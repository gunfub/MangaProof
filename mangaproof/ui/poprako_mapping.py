# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""页面映射表及窗口底部的本地、远端两行摘要。"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QHBoxLayout, QHeaderView, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

from mangaproof.poprako.sync import PoprakoSyncController, PoprakoSyncState
from mangaproof.ui.poprako_page import BOTTOM_ROW_HEIGHT, ElidedLabel, SyncCombo, SyncPage, action
from mangaproof.ui.theme import COLOR_TEXT_DIM, COLOR_WARN

ISSUE_COLUMN_WIDTH = 72


class MappingSummary(QWidget):
    """窗口底部的独立部件，映射页可见时显示，不占用表格的高度。"""

    def __init__(self):
        super().__init__()
        self.setFixedHeight(BOTTOM_ROW_HEIGHT)
        self.setMaximumWidth(460)
        summaries = QVBoxLayout(self)
        summaries.setContentsMargins(0, 0, 0, 0)
        summaries.setSpacing(2)
        self._local = ElidedLabel()
        self._remote = ElidedLabel()
        for label in (self._local, self._remote):
            label.setStyleSheet(f"color: {COLOR_TEXT_DIM};")
            label.setFixedHeight(18)
            summaries.addWidget(label)

    def refresh(self, state: PoprakoSyncState, count: int) -> None:
        report = state.preview
        if report is None:
            self._local.setText("请先在「目标章节」选择章节")
            self._local.setStyleSheet(f"color: {COLOR_TEXT_DIM};")
            self._remote.setText("")
            return
        issues = report.unmapped_with_issues
        missing = report.unmapped_without_issues
        text = f"已映射 {len(state.mapping)}/{count} 页"
        if issues:
            detail = "、".join(f"{name}（{total} 条）" for name, total in issues[:3])
            text += f" · 未映射且含问题 {len(issues)} 个：{detail}"
        elif missing:
            text += f" · 未映射 {len(missing)} 个（均无问题）"
        self._local.setStyleSheet(f"color: {COLOR_WARN if issues else COLOR_TEXT_DIM};")
        self._local.setText(text)
        remote, with_issues = state.unmapped_remote()
        if not remote:
            self._remote.setText("远端所有复合图页都已映射")
        elif with_issues:
            names = "、".join(with_issues[:3])
            self._remote.setText(f"远端未映射 {remote} 页，其中 {len(with_issues)} 页有旧问题：{names}")
        else:
            self._remote.setText(f"远端未映射 {remote} 页（均无旧问题）")


class MappingPage(SyncPage):
    key = "mapping"
    mapping_changed = Signal()

    def __init__(self, nav_height: int, sync: PoprakoSyncController, base_dir: Path | None):
        super().__init__(nav_height)
        self._sync = sync
        self._base_dir = base_dir
        self._combos: dict[str, QComboBox] = {}
        self.summary = MappingSummary()

        toolbar = QHBoxLayout()
        toolbar.setSpacing(8)
        self._auto = action("自动匹配", self._auto_match)
        self._order = action("按顺序对齐", self._align)
        self._clear = action("清空映射", self._clear_mapping)
        for button in (self._auto, self._order, self._clear):
            toolbar.addWidget(button)
        toolbar.addStretch(1)
        self.body.addLayout(toolbar)

        self._table = QTableWidget(0, 3)
        self._table.setHorizontalHeaderLabels(["本地 PSD", "问题", "对应复合图页"])
        self._table.verticalHeader().setVisible(False)
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self._table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._table.setAlternatingRowColors(False)
        self._table.verticalHeader().setDefaultSectionSize(30)
        # 列宽（2026-10-21 需求方）：本地 PSD / 对应复合图页各占一半，
        # 中间的「问题」列固定窄栏并居中。
        header = self._table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self._table.setColumnWidth(1, ISSUE_COLUMN_WIDTH)
        header_item = self._table.horizontalHeaderItem(1)
        if header_item is not None:
            header_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self.body.addWidget(self._table, 1)

    def set_available(self, *, idle: bool) -> None:
        state = self._sync.state
        editable = idle and bool(state.artworks)
        self._auto.setEnabled(editable)
        self._order.setEnabled(editable)
        self._clear.setEnabled(editable and bool(state.mapping))
        self._table.setEnabled(idle)

    def show_chapter(self) -> None:
        """换章节才重建控件。更改映射时保留焦点及表格滚动位置。"""
        self._combos.clear()
        self._table.setRowCount(0)
        state = self._sync.state
        if state.artworks:
            self._table.setRowCount(len(self._sync.files))
            for row, name in enumerate(self._sync.files):
                self._add_file(row, name, state)
        self._show_selection(notify=False)

    def _add_file(self, row: int, name: str, state: PoprakoSyncState) -> None:
        file_item = QTableWidgetItem(name)
        if self._base_dir is not None:
            file_item.setToolTip(f"{name}\n{self._base_dir / name}")
        self._table.setItem(row, 0, file_item)
        count = QTableWidgetItem(str(self._sync.issue_counts.get(name, 0)))
        count.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self._table.setItem(row, 1, count)
        combo = SyncCombo()
        combo.setProperty("file", name)
        combo.addItem("（不同步）", None)
        for page in state.artworks:
            combo.addItem(page.display_name, page.id)
        combo.currentIndexChanged.connect(self._changed)
        self._table.setCellWidget(row, 2, combo)
        self._combos[name] = combo

    def _changed(self) -> None:
        combo = self.sender()
        name = combo.property("file")
        if self._combos.get(name) is not combo:
            return
        for other in self._sync.map_file(name, combo.currentData()):
            previous = self._combos[other]
            with QSignalBlocker(previous):
                previous.setCurrentIndex(0)
            self.notice.emit(f"{other} 的映射已解除（与 {name} 选了同一页）", "warn")
        self.summary.refresh(self._sync.state, len(self._sync.files))
        self.mapping_changed.emit()

    def _show_selection(self, *, notify: bool = True) -> None:
        state = self._sync.state
        for name, combo in self._combos.items():
            page = state.mapping.get(name)
            with QSignalBlocker(combo):
                combo.setCurrentIndex(max(0, combo.findData(page)) if page else 0)
        self.summary.refresh(state, len(self._sync.files))
        if notify:
            self.mapping_changed.emit()

    def _auto_match(self) -> None:
        result = self._sync.auto_match()
        self._show_selection()
        if result.ambiguous:
            self.notice.emit(
                f"自动匹配：{len(result.mapping)} 页命中，{len(result.ambiguous)} 个同名候选待手动选择",
                "warn",
            )
        else:
            self.notice.emit(f"自动匹配：{len(result.mapping)}/{len(self._sync.files)} 页命中", "ok")

    def _align(self) -> None:
        self._sync.align()
        self._show_selection()
        self.notice.emit(f"已按顺序对齐：{len(self._sync.state.mapping)} 页", "info")

    def _clear_mapping(self) -> None:
        self._sync.clear_mapping()
        self._show_selection()
        self.notice.emit("已清空映射", "info")
