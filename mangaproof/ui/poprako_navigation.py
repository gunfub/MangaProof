# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""同步窗口的两组互斥导航和底部状态行。"""

from __future__ import annotations

from PySide6.QtCore import QSignalBlocker, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFontMetrics
from PySide6.QtWidgets import QFrame, QListWidget, QListWidgetItem, QVBoxLayout

from mangaproof.poprako.sync import PoprakoSyncController
from mangaproof.ui.poprako_page import BOTTOM_ROW_HEIGHT, HEADER_FONT_QSS, NAV_PADDING, PAGES, ElidedLabel
from mangaproof.ui.theme import (
    COLOR_BG_HOVER, COLOR_BG_MAIN, COLOR_BG_PANEL, COLOR_BG_SELECTED, COLOR_BORDER,
    COLOR_FAIL, COLOR_PASS, COLOR_TEXT_DIM, COLOR_WARN,
)
from mangaproof.ui.widgets import NoWheelListWidget

NAV_WIDTH = 180
NAV_ITEM_VPAD = 8
STATUS_LIMIT = 120
WORKFLOW_KEYS = ("target", "mapping", "upload")
NO_TASK = "请先打开一个任务（PSD 或文件夹）"


class SyncSidebar(QFrame):
    selected = Signal(str)

    def __init__(self, task_open: bool):
        super().__init__()
        self.setObjectName("syncNavFrame")
        self.setFixedWidth(NAV_WIDTH)
        self.setStyleSheet(
            f"""
            QFrame#syncNavFrame {{
                background: {COLOR_BG_PANEL};
                border: 1px solid {COLOR_BORDER};
                border-radius: 6px;
            }}
            """
        )
        side_layout = QVBoxLayout(self)
        side_layout.setContentsMargins(NAV_PADDING, NAV_PADDING, NAV_PADDING, NAV_PADDING)
        side_layout.setSpacing(4)

        header_font = self.font()
        header_font.setPixelSize(15)
        header_font.setBold(True)
        self.row_height = QFontMetrics(header_font).height() + 2 * NAV_ITEM_VPAD

        self._settings_nav = self._make_nav_list("syncNav", header_font)
        self._workflow_nav = self._make_nav_list("syncNavGroup", header_font)
        # 流程组自带 1px 边框，可视区比"账号/代理"这组内缩 1px；
        # 把上组视口也右移 1px，保证两组文字左缘严格对齐（截图核对过）
        self._settings_nav.setViewportMargins(1, 0, 0, 0)
        side_layout.addWidget(self._settings_nav)
        side_layout.addWidget(self._workflow_nav)
        side_layout.addStretch(1)
        for key, (title, _) in PAGES.items():
            item = QListWidgetItem(title)
            item.setData(Qt.ItemDataRole.UserRole, key)
            item.setSizeHint(QSize(0, self.row_height))
            workflow = key in WORKFLOW_KEYS
            if workflow and not task_open:
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEnabled)
                item.setToolTip(NO_TASK)
                item.setForeground(QColor(COLOR_TEXT_DIM))
            nav = self._workflow_nav if workflow else self._settings_nav
            nav.addItem(item)
        for nav in (self._settings_nav, self._workflow_nav):
            nav.currentRowChanged.connect(self._select)
        self.fit_height()

    def show_account(self) -> None:
        self._settings_nav.setCurrentRow(0)

    def _select(self, row: int) -> None:
        if row < 0:
            return
        nav = self.sender()
        other = self._workflow_nav if nav is self._settings_nav else self._settings_nav
        with QSignalBlocker(other):
            other.setCurrentRow(-1)
            other.clearSelection()
        self.selected.emit(nav.item(row).data(Qt.ItemDataRole.UserRole))

    def fit_height(self) -> None:
        # 包含样式应用后的 frame，确保最后一行始终可见，也不会滚动。
        for widget in (self._settings_nav, self._workflow_nav):
            content = sum(widget.sizeHintForRow(row) for row in range(widget.count()))
            widget.setFixedHeight(content + 2 * widget.frameWidth())

    def _make_nav_list(self, object_name: str, font) -> QListWidget:
        """侧栏列表：无边框、透明底；条目样式与旧版逐字一致（左对齐不变）。

        用 :class:`NoWheelListWidget`：条目固定 5 条、永远不需要滚动，
        滚轮在侧栏上什么都不该发生（``ScrollBarAlwaysOff`` 只藏条，藏不住滚动）。
        """
        widget = NoWheelListWidget()
        widget.setObjectName(object_name)
        widget.setUniformItemSizes(True)
        widget.setFrameShape(QFrame.Shape.NoFrame)
        widget.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        widget.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        widget.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        widget.setFont(font)
        if object_name == "syncNavGroup":
            # 流程三项的"框"：深一档底色 + 与外框同样 1px 细边 + 圆角
            panel = (
                f"background: {COLOR_BG_MAIN};"
                f" border: 1px solid {COLOR_BORDER};"
                " border-radius: 5px;"
            )
        else:
            panel = "background: transparent; border: none;"
        widget.setStyleSheet(
            f"""
            QListWidget#{object_name} {{
                {panel}
                outline: none;
                {HEADER_FONT_QSS}
            }}
            QListWidget#{object_name}::item {{
                padding: {NAV_ITEM_VPAD}px 10px;
                margin: 0px;
                border-radius: 5px;
            }}
            QListWidget#{object_name}::item:selected {{
                background: {COLOR_BG_SELECTED};
                color: white;
            }}
            QListWidget#{object_name}::item:hover {{
                background: {COLOR_BG_HOVER};
            }}
            """
        )
        return widget


class SyncStatus(ElidedLabel):
    """忙碌进度优先，操作提示次之，其余时间显示当前工作摘要。"""

    def __init__(self, sync: PoprakoSyncController):
        super().__init__()
        self._sync = sync
        self._busy: str | None = None
        self._notice: tuple[str, str] | None = None
        self.setObjectName("syncStatus")
        self.setFixedHeight(BOTTOM_ROW_HEIGHT)
        self.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.refresh()

    @property
    def busy(self) -> str | None:
        return self._busy

    def set_busy(self, text: str | None) -> None:
        self._busy = text
        if text:
            self._notice = None
        self.refresh()

    def notify(self, text: str, level: str = "info") -> None:
        self._notice = (text, level)
        self.refresh()

    @property
    def last_notice(self) -> tuple[str, str] | None:
        return self._notice

    def refresh(self) -> None:
        if self._busy:
            text, color = self._busy, COLOR_TEXT_DIM
        elif self._notice:
            text, level = self._notice
            color = {
                "ok": COLOR_PASS,
                "warn": COLOR_WARN,
                "error": COLOR_FAIL,
            }.get(level, COLOR_TEXT_DIM)
        else:
            text, color = self._context_summary(), COLOR_TEXT_DIM
        self.setText(text if len(text) <= STATUS_LIMIT else text[: STATUS_LIMIT - 1] + "…")
        self.setStyleSheet(f"color: {color};")

    def _context_summary(self) -> str:
        if not self._sync.state.task_open:
            return "未打开任务：可先登录、设置代理"
        state = self._sync.state
        parts: list[str] = []
        if state.user is not None:
            parts.append(f"已登录 {state.user.nickname or state.user.qid}")
        else:
            parts.append("未登录")
        if state.chapter is not None:
            parts.append(state.chapter.label)
        if state.artworks:
            parts.append(f"{len(state.mapping)}/{len(self._sync.files)} 已映射")
        if state.preview and state.preview.pages_written:
            parts.append(f"{state.preview.issues_written} 条问题")
        if self._sync.last_upload_at:
            parts.append(f"上次同步 {self._sync.last_upload_at}")
        return " · ".join(parts)
