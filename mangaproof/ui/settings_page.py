# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""设置分类页的固定页头、滚动区、行距与字段列对齐。"""

from __future__ import annotations

from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)

from mangaproof.config.settings import Settings
from mangaproof.ui.theme import COLOR_BORDER, COLOR_TEXT_DIM
from mangaproof.ui.widgets import NoWheelComboBox, ToggleSwitch

#: 侧边栏分类：内部键 -> (侧边栏 / 页头标题, 页头的一句说明)。
PAGES: dict[str, tuple[str, str]] = {
    "display": ("缩放与标注显示", "画布上的自动缩放与叠加显示"),
    "compare": ("对比呈现", "对比形式（闪切 / 左右并排）与闪切方式、速度"),
    "task": (
        "扫描与运行策略",
        "打开任务时的扫描方式、进度恢复策略、控制台窗口与内存回收",
    ),
    "report": ("返修单参数", "完成监制后自动生成的返修单：名称、页面图像与总览"),
    "shortcut": (
        "快捷键与滚轮",
        "核心功能快捷键、问题类型快捷键方案，以及不按修饰键时的滚轮行为",
    ),
}


#: 滚动条出现时，控件右缘与滚动条左侧的间隙（不滚动时控件回到基线，不留这段）
SCROLL_GAP = 6
#: 侧边栏列表内边距 / 列表项上下内边距：页头靠这两个值 + 边框与第一项文字对齐
NAV_PADDING = 4
#: 页头标题与侧边栏项共用的字号 / 字重（反馈要求"侧边栏文本同标题格式"）
HEADER_FONT_QSS = "font-size: 15px; font-weight: bold;"
#: 同一分类内相邻设置项的纵向间距（原来 QFormLayout 默认约 6px）
ROW_SPACING = 16

#: 行内"文本 → 控件"的间距（下拉框贴着冒号）
ROW_LABEL_GAP = 10


def select_value(combo: NoWheelComboBox, value: str | int | float) -> None:
    """按数据选择档位。找不到时沿用首项兜底。"""
    combo.setCurrentIndex(max(0, combo.findData(value)))


class SettingsRow(QWidget):
    """下拉与输入框占满字段列，开关与按钮贴右缘。标签随控件一起置灰。"""

    def __init__(
        self,
        text: str,
        control: QWidget,
        expand: bool = False,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.label = QLabel(text)
        self.label.setObjectName("settingsRowLabel")
        self.control = control
        self.expand = expand      # True = 填充型（下拉框/输入框），参与字段列对齐

        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(ROW_LABEL_GAP)   # 标签与控件之间固定间距（"贴着冒号"）
        row.addWidget(
            self.label, 0,
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
        )
        if expand:
            control.setSizePolicy(
                QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
            )
            row.addWidget(control, 1)
        else:
            control.setSizePolicy(
                QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
            )
            row.addStretch(1)
            row.addWidget(
                control, 0,
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            )
        if isinstance(control, ToggleSwitch):
            # 开关本身没有文字，读屏软件用的是行文本
            control.setAccessibleName(text)
        if control.toolTip():
            self.label.setToolTip(control.toolTip())

        control.installEventFilter(self)
        self.label.setEnabled(control.isEnabled())

    def eventFilter(self, obj, event) -> bool:   # noqa: N802（Qt 命名）
        """控件启用状态变化 → 文本跟着置灰/恢复。"""
        if obj is self.control and event.type() == QEvent.Type.EnabledChange:
            self.label.setEnabled(self.control.isEnabled())
        return super().eventFilter(obj, event)


class SettingsPage(QWidget):
    """每页有自己的滚动区。切换分类时保留控件和滚动位置。"""

    def __init__(self, key: str, header_height: int):
        super().__init__()
        self.key = key
        title, hint = PAGES[key]
        page_layout = QVBoxLayout(self)
        # 与侧边栏第一项的文字顶端对齐：下沉「列表边框 1px + 列表内边距」
        page_layout.setContentsMargins(0, 1 + NAV_PADDING, 0, 0)
        page_layout.setSpacing(0)      # 页头三段的距离全部显式给，便于精确控制

        title_label = QLabel(title)
        title_label.setObjectName("settingsPageTitle")
        title_label.setStyleSheet(HEADER_FONT_QSS)
        title_label.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )
        # 与侧边栏项同高：两边文字都在各自的盒子里垂直居中，文字顶端自然对齐
        title_label.setFixedHeight(header_height)
        page_layout.addWidget(title_label)
        page_layout.addSpacing(2)
        self.title = title_label

        hint_label = QLabel(hint)
        hint_label.setObjectName("settingsPageHint")
        hint_label.setWordWrap(True)
        hint_label.setStyleSheet(f"color: {COLOR_TEXT_DIM};")
        page_layout.addWidget(hint_label)
        self.hint = hint_label

        # 分割线：说明与设置项之间，上下留空都取设置项行距（ROW_SPACING）。
        # 它属于固定页头——滚动区在它下面，翻页时标题/说明/分割线都不动。
        page_layout.addSpacing(ROW_SPACING)
        divider = QFrame()
        divider.setObjectName("settingsDivider")
        divider.setFixedHeight(1)
        divider.setStyleSheet(f"background: {COLOR_BORDER}; border: none;")
        page_layout.addWidget(divider)
        page_layout.addSpacing(ROW_SPACING)
        self.divider = divider

        # 每页自己的滚动区：内容再长也只滚这一页，底部按钮始终在滚动区外
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)

        content = QWidget()
        content_layout = QVBoxLayout(content)
        # 顶部不再留白（页头下方的 16px 已经给了）；右侧间隙由滚动条显示时动态补
        content_layout.setContentsMargins(0, 0, 0, 14)
        content_layout.setSpacing(0)

        self.rows = QVBoxLayout()
        self.rows.setContentsMargins(0, 0, 0, 0)
        self.rows.setSpacing(ROW_SPACING)
        content_layout.addLayout(self.rows)
        scroll.setWidget(content)
        page_layout.addWidget(scroll, 1)
        self.scroll = scroll
        scroll.verticalScrollBar().installEventFilter(self)

    def reset_defaults(self) -> None:
        """把本页草稿还原为平台默认值。"""
        raise NotImplementedError

    def apply_to(self, settings: Settings) -> None:
        """只写入本页负责的字段。"""
        raise NotImplementedError

    def add_row(self, text: str, control: QWidget, *, expand: bool = False) -> None:
        """请先设好提示文字。建行时它会复制给标签。"""
        self.rows.addWidget(SettingsRow(text, control, expand, self.scroll.widget()))

    def finish_layout(self) -> None:
        """按本页最长字段标签对齐，开关和按钮行不参与计算。"""
        fields = [
            row for row in self.scroll.widget().findChildren(SettingsRow) if row.expand
        ]
        if fields:
            width = max(row.label.sizeHint().width() for row in fields)
            for row in fields:
                row.label.setMinimumWidth(width)
        self.rows.addStretch(1)

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        """滚动条可见时给控件让出 6px，隐藏时收回到窗口右侧基线。"""
        if event.type() in (QEvent.Type.Show, QEvent.Type.Hide):
            gap = SCROLL_GAP if event.type() == QEvent.Type.Show else 0
            layout = self.scroll.widget().layout()
            margins = layout.contentsMargins()
            if margins.right() != gap:
                margins.setRight(gap)
                layout.setContentsMargins(margins)
        return super().eventFilter(obj, event)
