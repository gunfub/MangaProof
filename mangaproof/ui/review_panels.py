# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""将同一份监制数据应用到四个面板，程序更新列表不触发导航。"""

from __future__ import annotations

from dataclasses import dataclass, field

from PySide6.QtCore import QSignalBlocker

from mangaproof.review.panels import LayerSelection, PanelSnapshot
from mangaproof.ui.file_panel import FilePanel
from mangaproof.ui.issue_panel import IssuePanel
from mangaproof.ui.layer_panel import ZERO_LAYER_PLACEHOLDER, LayerPanel
from mangaproof.ui.statistics_panel import StatisticsPanel


@dataclass
class ReviewPanels:
    files: FilePanel
    layers: LayerPanel
    issues: IssuePanel
    stats: StatisticsPanel
    _shown_file: str = field(init=False, default="")

    def bind(self, name: str, kind: str, files: list[str]) -> None:
        with QSignalBlocker(self.files):
            self.files.set_task_info(name, kind)
            self.files.set_files(files)

    def clear(self) -> None:
        with QSignalBlocker(self.files), QSignalBlocker(self.layers):
            self._shown_file = ""
            self.files.clear()
            self.layers.set_layers([])
            self.issues.clear()
            self.stats.clear()

    def restore_layer(self, index: int) -> None:
        with QSignalBlocker(self.layers):
            self.layers.set_current_row(index)

    def restore_file(self, row: int | None) -> None:
        with QSignalBlocker(self.files):
            if row is None:
                self.files.clear_selection()
            else:
                self.files.set_current_row(row)

    def select(self, selection: LayerSelection) -> None:
        self.restore_layer(selection.index)
        if selection.index < 0:
            self.issues.clear()
        else:
            self.issues.set_current(selection.name, selection.status, selection.issues)
            self.issues.set_buttons_enabled(True)

    def show(self, data: PanelSnapshot) -> None:
        # QListWidget 清空旧列表时可能先选中相邻行。重建和选中目标行都要阻断。
        with QSignalBlocker(self.files), QSignalBlocker(self.layers):
            self.files.set_file_statuses(data.file_statuses)
            self.restore_file(data.file_row)
            names = list(data.names)
            if self._shown_file != data.file:
                placeholder = ZERO_LAYER_PLACEHOLDER if data.file and not names else ""
                self.layers.set_layers(names, placeholder=placeholder)
                self._shown_file = data.file
            self.layers.set_statuses(data.statuses, data.issue_counts)
            self.stats.set_current_psd(
                data.file or "-", names, data.statuses, data.issue_counts, counts=data.current,
            )
            self.stats.set_total(data.totals, total_files=len(data.file_statuses))
            self.select(data.selection)
