# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""Poprako 专用版式。与设置页保持视觉一致，各平台可以独立调整页面。"""

from __future__ import annotations

from collections.abc import Callable
from typing import Optional

from PySide6.QtCore import QEvent, QSize, Qt, Signal
from PySide6.QtGui import QFontMetrics
from PySide6.QtWidgets import (
    QComboBox, QFrame, QHBoxLayout, QLabel, QPushButton, QScrollArea, QSizePolicy,
    QVBoxLayout, QWidget,
)

from mangaproof.ui.theme import COLOR_BORDER, COLOR_TEXT_DIM
from mangaproof.ui.widgets import NoWheelComboBox, ToggleSwitch

GUTTER = 24
SCROLL_GAP = 6
NAV_PADDING = 4
HEADER_FONT_QSS = "font-size: 15px; font-weight: bold;"
ROW_SPACING = 16
ROW_LABEL_GAP = 10
BUTTON_GAP = 6
BOTTOM_ROW_HEIGHT = 38

PAGES: dict[str, tuple[str, str]] = {
    "account": ("账号", "登录 Poprako；密码不保存，令牌优先存系统凭据库"),
    "proxy": ("代理", "连接方式：留空表示直连；测试只做临时连接，保存后才生效"),
    "target": ("目标章节", "选择要写入的团队 / 项目集 / 作品 / 章节"),
    "mapping": ("页面映射", "把本地 PSD 对应到章节的复合图页；对不上的页不会被写入"),
    "upload": ("预览与上传", "上传会用本次结果整体替换该章节的全部问题"),
}


def action(text: str, callback: Callable) -> QPushButton:
    button = QPushButton(text)
    button.setAutoDefault(False)
    button.clicked.connect(callback)
    return button


class SyncCombo(NoWheelComboBox):
    """选项较长时仍保持字段列宽度，避免切换上级时挤压其他控件。"""

    def __init__(self):
        super().__init__()
        self.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.setMinimumContentsLength(16)


class ElidedLabel(QLabel):
    """单行文字：宽度不够时右侧省略，完整文本放 tooltip（底部条摘要用）。

    底部条要和状态文字同一行，横向空间有限；摘要偶尔很长，宁可省略也不能
    把状态文字挤没或把窗口撑宽。
    """

    def __init__(self, text: str = "", parent: Optional[QWidget] = None):
        super().__init__("", parent)
        self._full = ""
        self._updating = False
        self.setWordWrap(False)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.setText(text)

    def setText(self, text: str) -> None:   # noqa: N802（Qt 命名）
        self._full = text or ""
        self.setToolTip(self._full)
        self._apply_elided()

    def sizeHint(self) -> QSize:            # noqa: N802（Qt 命名）
        """按**完整文本**报宽度：布局据此分空间，再由 _apply_elided 决定显示多少。"""
        metrics = QFontMetrics(self.font())
        return QSize(metrics.horizontalAdvance(self._full) + 2, metrics.height())

    def minimumSizeHint(self) -> QSize:     # noqa: N802（Qt 命名）
        metrics = QFontMetrics(self.font())
        return QSize(40, metrics.height())

    def resizeEvent(self, event) -> None:   # noqa: N802（Qt 命名）
        super().resizeEvent(event)
        self._apply_elided()

    def _apply_elided(self) -> None:
        if self._updating:
            return
        self._updating = True
        try:
            metrics = QFontMetrics(self.font())
            QLabel.setText(
                self,
                metrics.elidedText(self._full, Qt.TextElideMode.ElideRight,
                                   max(0, self.width())),
            )
        finally:
            self._updating = False


class SyncRow(QWidget):
    """一行：左文本（统一左对齐）+ 右控件（填充型或右对齐型）。"""

    def __init__(self, text: str, control: QWidget, expand: bool = False,
                 parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.label = QLabel(text)
        self.label.setObjectName("settingsRowLabel")   # 复用主题里的置灰规则
        self.control = control
        # 竖向**固定**：行高只由内容决定。默认的 Preferred 策略会让
        # QVBoxLayout 把剩余空间平摊给每一行（账号页曾因此 30→37、行距 53/69 混着），
        # 于是"各项之间的竖向间隔"看起来不统一。
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)

        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(ROW_LABEL_GAP)
        row.addWidget(self.label, 0,
                      Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        if expand:
            control.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            row.addWidget(control, 1)
        else:
            control.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            row.addStretch(1)
            row.addWidget(control, 0,
                          Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        if isinstance(control, ToggleSwitch):
            control.setAccessibleName(text)
        if control.toolTip():
            self.label.setToolTip(control.toolTip())
        control.installEventFilter(self)
        self.label.setEnabled(control.isEnabled())

    def eventFilter(self, obj, event) -> bool:   # noqa: N802（Qt 命名）
        if obj is self.control and event.type() == QEvent.Type.EnabledChange:
            self.label.setEnabled(self.control.isEnabled())
        return super().eventFilter(obj, event)


class SyncPage(QWidget):
    """固定页头和页尾动作行。表格及预览自带滚动，其余页面使用表单滚动区。"""

    notice = Signal(str, str)
    key: str

    def __init__(self, nav_height: int):
        super().__init__()
        title, hint = PAGES[self.key]
        page_layout = QVBoxLayout(self)
        page_layout.setContentsMargins(0, 1 + NAV_PADDING, 0, 0)
        page_layout.setSpacing(0)

        title_label = QLabel(title)
        title_label.setObjectName("syncPageTitle")
        title_label.setStyleSheet(HEADER_FONT_QSS)
        title_label.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )
        title_label.setFixedHeight(nav_height)
        page_layout.addWidget(title_label)

        page_layout.addSpacing(2)
        hint_label = QLabel(hint)
        hint_label.setObjectName("syncPageHint")
        hint_label.setWordWrap(True)
        hint_label.setStyleSheet(f"color: {COLOR_TEXT_DIM};")
        page_layout.addWidget(hint_label)

        page_layout.addSpacing(ROW_SPACING)
        divider = QFrame()
        divider.setObjectName("syncDivider")
        divider.setFixedHeight(1)
        divider.setStyleSheet(f"background: {COLOR_BORDER}; border: none;")
        page_layout.addWidget(divider)
        page_layout.addSpacing(ROW_SPACING)

        self.body = QVBoxLayout()
        self.body.setContentsMargins(0, 0, 0, 0)
        self.body.setSpacing(ROW_SPACING)

        page_layout.addLayout(self.body, 1)
        self._fields = self.body
        self._expanded: list[SyncRow] = []
        self._scroll: QScrollArea | None = None

    def add_row(self, text: str, control: QWidget, expand: bool = False) -> None:
        row = SyncRow(text, control, expand)
        self._fields.addWidget(row)
        if expand:
            self._expanded.append(row)

    def add_value(self, text: str) -> QLabel:
        label = QLabel("—")
        label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        label.setStyleSheet(f"color: {COLOR_TEXT_DIM};")
        self.add_row(text, label)
        return label

    def add_actions(self, *buttons: QPushButton) -> None:
        # 每页按最长标签对齐。sizeHint 含主题样式生效后的字体宽度。
        width = max((row.label.sizeHint().width() for row in self._expanded), default=0)
        for row in self._expanded:
            row.label.setMinimumWidth(width)
        bar = QHBoxLayout()
        bar.setSpacing(BUTTON_GAP)
        bar.addStretch(1)
        for button in buttons:
            bar.addWidget(button)
        self.body.addLayout(bar)

    def enable_scroll(self) -> QVBoxLayout:
        """正文改成独立滚动区，返回「行」容器。"""
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)

        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 14)
        content_layout.setSpacing(0)

        rows = QVBoxLayout()
        rows.setContentsMargins(0, 0, 0, 0)
        rows.setSpacing(ROW_SPACING)
        content_layout.addLayout(rows)
        # 行高固定后，内容往往比视口矮：必须显式加一条尾部弹簧，否则
        # QVBoxLayout 会把整块行"居中"在视口里（首行离页头空出一大截）。
        content_layout.addStretch(1)
        scroll.setWidget(content)

        self.body.addWidget(scroll, 1)
        self._scroll, self._fields = scroll, rows
        scroll.verticalScrollBar().installEventFilter(self)
        return rows

    def eventFilter(self, obj, event) -> bool:   # noqa: N802（Qt 命名）
        """滚动条出现/隐藏时同步右侧让位（规范 §7）。"""
        if (
            self._scroll is not None
            and obj is self._scroll.verticalScrollBar()
            and event.type() in (QEvent.Type.Show, QEvent.Type.Hide)
        ):
            margin = SCROLL_GAP if self._scroll.verticalScrollBar().isVisible() else 0
            self._scroll.widget().layout().setContentsMargins(0, 0, margin, 14)
        return super().eventFilter(obj, event)
