# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""任务统计面板（需求 §41、§42、§43）。

布局：
- 当前 PSD：图层状态芯片（可点击跳转，需求 §43）+ 2×2 统计卡片；
- 总体统计：3×2 统计卡片 + 总体进度条；
- 统计值使用语义颜色（通过绿 / 未通过红 / 未监制灰 / 问题橙）。
- 芯片换行：每行最多 CHIP_COLUMNS 个，见该常量的注释（别按"能塞多少塞多少"改）。
"""

from __future__ import annotations

from typing import Dict, List, Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QLabel,
    QProgressBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from mangaproof.review.state import FAILED, PASSED, UNREVIEWED, LayerCounts
from mangaproof.ui.theme import (
    COLOR_ACCENT,
    COLOR_BG_WIDGET,
    COLOR_FAIL,
    COLOR_PASS,
    COLOR_TEXT,
    COLOR_TEXT_DIM,
    COLOR_UNREVIEWED,
    COLOR_WARN,
)

CHIP_STYLES = {
    UNREVIEWED: (COLOR_UNREVIEWED, "○"),
    PASSED: (COLOR_PASS, "✓"),
    FAILED: (COLOR_FAIL, "✗"),
}

#: 芯片墙每行最多几个。**不要按"左栏还能塞几个"往上调**：左栏宽度不归这里管。
#:
#: 左栏（QDockWidget）的宽度由同一个左栏里的 PSD 文件列表决定——QListWidget 默认
#: sizeHint 256px + FilePanel 边距 12px = 268px；统计面板再扣掉自己的边距
#: （面板 12 + 分组 8）后只有 248px 可用。
#:
#: 芯片 22px，``chip_layout.setSpacing(2)`` 是**最小**间距、不是恒定间距：数量少时
#: QGridLayout 会把多余宽度摊到列间（看起来就是"间距自动变大 + 整行居中"），所以
#: 一行能排几个只取决于**最小**宽度：10 个 = 10×22 + 9×2 = 238px，正好放得下；
#: 11 个 = 262px、12 个 = 286px 就顶穿可用宽度了，而 QGridLayout 的最小宽度会反过来
#: 把左 dock 撑到 282 / 306px（画布被挤掉 14 / 38px，用户看到的是"界面莫名被撑宽
#: 两个格子"）。12 列时代的实测与定位手法见 docs/开发踩坑记录.md 第 8 条。
CHIP_COLUMNS = 10


def _stat_cell(value: str, label: str, color: str = COLOR_TEXT) -> QLabel:
    """统计卡片：大号彩色数值 + 小号灰色标签，居中两行。"""
    cell = QLabel()
    cell.setTextFormat(Qt.TextFormat.RichText)
    cell.setAlignment(Qt.AlignmentFlag.AlignCenter)
    cell.setMinimumHeight(44)
    # 元数据挂在 cell 上，供 _set_cell 重渲染
    cell._stat_label = label
    cell._stat_color = color
    StatisticsPanel._render_cell(cell, value, color)
    return cell


class StatisticsPanel(QWidget):
    layer_chip_clicked = Signal(int)   # 当前 PSD 图层索引

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._chips: List[QToolButton] = []
        self._chip_file: Optional[str] = None
        self._layer_names: List[str] = []
        self.psd_cells: Dict[str, QLabel] = {}
        self.total_cells: Dict[str, QLabel] = {}

        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(8)

        # ---- 当前 PSD ----
        self.psd_group = QFrame()
        psd_layout = QVBoxLayout(self.psd_group)
        psd_layout.setContentsMargins(4, 4, 4, 4)
        psd_layout.setSpacing(6)

        self.psd_name_label = QLabel("当前 PSD：-")
        self.psd_name_label.setStyleSheet("font-weight: bold;")
        psd_layout.addWidget(self.psd_name_label)

        self.chip_layout = QGridLayout()
        self.chip_layout.setSpacing(2)
        psd_layout.addLayout(self.chip_layout)

        # 当前 PSD 统计：2×2 卡片
        psd_grid = QGridLayout()
        psd_grid.setSpacing(4)
        self.psd_cells["reviewed"] = _stat_cell("0 / 0", "已监制", COLOR_ACCENT)
        self.psd_cells["passed"] = _stat_cell("0", "通过", COLOR_PASS)
        self.psd_cells["failed"] = _stat_cell("0", "未通过", COLOR_FAIL)
        self.psd_cells["unreviewed"] = _stat_cell("0", "未监制", COLOR_UNREVIEWED)
        for i, key in enumerate(("reviewed", "passed", "failed", "unreviewed")):
            psd_grid.addWidget(self.psd_cells[key], i // 2, i % 2)
        psd_layout.addLayout(psd_grid)
        layout.addWidget(self.psd_group)

        # ---- 总体统计 ----
        self.total_group = QFrame()
        total_layout = QVBoxLayout(self.total_group)
        total_layout.setContentsMargins(4, 4, 4, 4)
        total_layout.setSpacing(6)

        self.total_title = QLabel("总体统计")
        self.total_title.setWordWrap(True)
        self.total_title.setStyleSheet("font-weight: bold;")
        total_layout.addWidget(self.total_title)

        # 总体统计：3×2 卡片
        total_grid = QGridLayout()
        total_grid.setSpacing(4)
        self.total_cells["files"] = _stat_cell("0", "PSD")
        self.total_cells["layers"] = _stat_cell("0", "总图层")
        self.total_cells["passed"] = _stat_cell("0", "通过", COLOR_PASS)
        self.total_cells["failed"] = _stat_cell("0", "未通过", COLOR_FAIL)
        self.total_cells["unreviewed"] = _stat_cell("0", "未监制", COLOR_UNREVIEWED)
        self.total_cells["issues"] = _stat_cell("0", "问题")
        for i, key in enumerate(
            ("files", "layers", "passed", "failed", "unreviewed", "issues")
        ):
            total_grid.addWidget(self.total_cells[key], i // 3, i % 3)
        total_layout.addLayout(total_grid)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 1000)
        total_layout.addWidget(self.progress_bar)
        layout.addWidget(self.total_group)

        layout.addStretch(1)

    # -- 当前 PSD ----------------------------------------------------------

    def set_current_psd(
        self,
        psd_name: str,
        layer_names: List[str],
        statuses: List[str],
        issue_counts: List[int],
        *,
        counts: LayerCounts | None = None,
    ) -> None:
        self.psd_name_label.setText(f"当前 PSD：{psd_name}")

        # 仅切换文件时重建芯片（图层数量/名称变化）；
        # 状态刷新只更新样式——高频重建 deleteLater 的芯片会导致
        # Qt 布局在延迟销毁期间崩溃，且拖慢每次监制操作。
        if self._chip_file != psd_name or len(self._chips) != len(layer_names):
            self._chip_file = psd_name
            for chip in self._chips:
                self.chip_layout.removeWidget(chip)
                chip.setParent(None)
                chip.deleteLater()
            self._chips = []
            for idx, name in enumerate(layer_names):
                chip = QToolButton()
                chip.setFixedSize(22, 22)
                chip.clicked.connect(lambda _=False, i=idx: self.layer_chip_clicked.emit(i))
                self._chips.append(chip)
                row, col = divmod(idx, CHIP_COLUMNS)
                self.chip_layout.addWidget(chip, row, col)
        self._layer_names = list(layer_names)
        self._update_chips(statuses, issue_counts)

        if counts is None:
            counts = LayerCounts.from_statuses(statuses)
        self._set_cell(self.psd_cells["reviewed"], f"{counts.reviewed} / {counts.total}")
        self._set_cell(self.psd_cells["passed"], str(counts.passed))
        self._set_cell(self.psd_cells["failed"], str(counts.failed))
        self._set_cell(self.psd_cells["unreviewed"], str(counts.unreviewed))

    # -- 总体 --------------------------------------------------------------

    def clear(self) -> None:
        """回到「未打开任务」的初始状态（关闭当前任务用）。"""
        for chip in self._chips:
            self.chip_layout.removeWidget(chip)
            chip.setParent(None)
            chip.deleteLater()
        self._chips = []
        self._chip_file = None
        self._layer_names = []
        self.psd_name_label.setText("当前 PSD：-")
        self._set_cell(self.psd_cells["reviewed"], "0 / 0")
        for key in ("passed", "failed", "unreviewed"):
            self._set_cell(self.psd_cells[key], "0")
        self.set_total({**LayerCounts().as_dict(), "files": 0, "issues": 0})

    def set_total(self, counts: dict, *, total_files: int | None = None) -> None:
        """总页数含未读 PSD。进度条的分母只含可读图层，缺页时明确标出范围。"""
        total = counts["total"]
        scanned = counts["files"]
        if total_files is None:
            total_files = scanned
        unread = total_files - scanned
        self.total_title.setText(
            f"总体统计（已读 {scanned} / {total_files} 页）" if unread else "总体统计"
        )
        self._set_cell(self.total_cells["files"], str(total_files))
        self._set_cell(self.total_cells["layers"], str(total))
        self._set_cell(self.total_cells["passed"], str(counts["passed"]))
        self._set_cell(self.total_cells["failed"], str(counts["failed"]))
        self._set_cell(self.total_cells["unreviewed"], str(counts["unreviewed"]))
        # 有问题时问题数用警告色
        self._set_cell(
            self.total_cells["issues"],
            str(counts["issues"]),
            color=COLOR_WARN if counts["issues"] > 0 else COLOR_TEXT,
        )
        ratio = counts["reviewed"] / total if total > 0 else 0.0
        self.progress_bar.setFormat(
            f"已读图层 {counts['reviewed']} / {total} · {unread} 页未读" if unread else "%p%"
        )
        self.progress_bar.setValue(int(ratio * 1000))

    # -- 内部 --------------------------------------------------------------

    def _update_chips(self, statuses: List[str], issue_counts: List[int]) -> None:
        """仅更新芯片样式（不重建），供高频状态刷新调用。"""
        for idx, chip in enumerate(self._chips):
            if idx >= len(statuses):
                break
            status = statuses[idx]
            color, icon = CHIP_STYLES.get(status, CHIP_STYLES[UNREVIEWED])
            name = self._layer_names[idx] if idx < len(self._layer_names) else ""
            chip.setText(icon)
            chip.setToolTip(
                f"{icon} {name}"
                + (f"（{issue_counts[idx]} 个问题）" if issue_counts[idx] else "")
            )
            chip.setStyleSheet(
                f"QToolButton {{ color: {color}; font-weight: bold;"
                f" background: {COLOR_BG_WIDGET}; border: 1px solid transparent;"
                f" border-radius: 3px; padding: 0; }}"
                f"QToolButton:hover {{ border-color: {color}; }}"
            )

    @staticmethod
    def _render_cell(cell: QLabel, value: str, color: Optional[str] = None) -> None:
        """按「数值 + 标签」重渲染卡片，保持语义颜色。"""
        if color is None:
            color = cell._stat_color
        cell.setText(
            f"<div style='text-align:center;'>"
            f"<span style='font-size:16px; font-weight:bold; color:{color};'>{value}</span>"
            f"<br/><span style='font-size:10px; color:{COLOR_TEXT_DIM};'>{cell._stat_label}</span>"
            f"</div>"
        )

    @staticmethod
    def _set_cell(cell: QLabel, value: str, color: Optional[str] = None) -> None:
        """只更新卡片数值，保留标签文案与默认颜色。"""
        StatisticsPanel._render_cell(cell, value, color)
