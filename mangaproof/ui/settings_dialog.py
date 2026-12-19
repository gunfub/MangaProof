# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""设置对话框的分类导航、草稿提交和当前方案改名。

五个分类常驻 QStackedWidget。切换页面保留滚动位置和未提交的编辑。
「确定」统一提交各页，失败后保留窗口以便重试。方案管理器的文件操作和
当前方案改名独立提交，即使主设置取消也生效。布局见 docs/设置页设计规范.md。
"""

from __future__ import annotations

import tempfile
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QFontMetrics
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
    QPushButton, QStackedWidget, QVBoxLayout, QWidget,
)

from mangaproof.config.issue_schemes import IssueSchemeStore
from mangaproof.config.settings import Settings
from mangaproof.ui.settings_display import ComparePage, DisplayPage
from mangaproof.ui.settings_page import HEADER_FONT_QSS, NAV_PADDING, PAGES, SettingsRow
from mangaproof.ui.settings_shortcuts import KeybindingsDialog, ShortcutPage
from mangaproof.ui.settings_task import ReportPage, TaskPage
from mangaproof.ui.theme import (
    COLOR_ACCENT,
    COLOR_BG_PANEL,
    COLOR_BG_SELECTED,
    COLOR_BG_WIDGET,
    COLOR_BG_HOVER,
    COLOR_BORDER,
    COLOR_TEXT,
)

__all__ = ["SettingsDialog", "SettingsRow", "KeybindingsDialog", "PAGES"]

#: 统一留白基线：控件右缘距窗口右缘、左侧标题/侧边栏/底部按钮的留白都取它
GUTTER = 24

#: 侧边栏宽度（固定）：15px 粗体下最长项「缩放与标注显示 / 扫描与运行策略」
#: 实宽 105px，180 够用
NAV_WIDTH = 180
NAV_ITEM_VPAD = 8

#: 窗口默认尺寸。**宽高比 43:28（= 860:560）是硬约束**，改尺寸必须横竖等比，
#: 唯一保持该比例的整数放大档是 903×588（+5%）。
#: 为什么不在 860×560：显示页加了「切换图层时自动定位与缩放」一行后，主题字体下
#: 9 行的内容高 382px，560 高的视口只有 378px —— 差 4px 就会出现滚动条，
#: 所以等比放大一档（视口 406px，余量 24px），见 tests/test_settings_dialog.py。
#: 与最小尺寸（小屏仍可缩，每个分类页各自滚动）
DEFAULT_DIALOG_SIZE = (903, 588)
MINIMUM_DIALOG_SIZE = (720, 440)


class SettingsDialog(QDialog):
    """程序设置主对话框：左侧分类侧边栏 + 右侧分类页。

    每个分类页都有自己的滚动区（768p 笔记本上内容也不会把底部按钮挤出去）；
    底部「恢复默认设置 / 确定 / 取消」固定在分类区之外，任何窗口高度下都
    可见可点。「确定」写回**所有分类**的改动，「取消」全部丢弃（含窗口 X / Esc）。
    """

    def __init__(
        self,
        settings: Settings,
        scheme_store: Optional[IssueSchemeStore] = None,
        parent: Optional[QWidget] = None,
        intro: str = "",
        persist_settings: Optional[Callable[[], bool | None]] = None,
        *,
        commit_settings: Optional[Callable[[Settings], bool]] = None,
    ):
        super().__init__(parent)
        self.setWindowTitle("MangaProof 设置")
        # 默认横向：侧边栏 180 + 内容区约 650（903 - 两倍 GUTTER - 侧边栏 - GUTTER）
        self.resize(*DEFAULT_DIALOG_SIZE)
        self.setMinimumSize(*MINIMUM_DIALOG_SIZE)
        self._settings = settings
        if scheme_store is None:
            # 仅用于独立构造（测试等）不污染真实程序目录的兜底：临时目录方案仓库。
            # 生产路径由 MainWindow 传入与 settings.json 同目录的真实仓库。
            self._temp_scheme_dir = tempfile.TemporaryDirectory(
                prefix="mangaproof-schemes-"
            )
            scheme_store = IssueSchemeStore(
                Path(self._temp_scheme_dir.name) / "issue_schemes"
            )
        else:
            self._temp_scheme_dir = None
        self._persist_settings = persist_settings
        self._commit_settings = commit_settings

        layout = QVBoxLayout(self)
        # 四边留白统一用基线值：左侧与右缘（控件基线到窗口边）对称
        layout.setContentsMargins(GUTTER, GUTTER, GUTTER, GUTTER)
        layout.setSpacing(10)

        # 首次使用引导文案（可选）：只说明「这里是全部设置项、不改就用默认值」，
        # 不预设、不推荐任何值——放在分类区之外，任何窗口高度下都看得见
        self.intro_label: Optional[QLabel] = None
        if intro:
            self.intro_label = QLabel(intro)
            self.intro_label.setObjectName("settingsIntro")
            self.intro_label.setWordWrap(True)
            self.intro_label.setStyleSheet(
                f"QLabel#settingsIntro {{ color: {COLOR_TEXT};"
                f" background: {COLOR_BG_WIDGET};"
                f" border-left: 3px solid {COLOR_ACCENT};"
                f" padding: 6px 8px; }}"
            )
            layout.addWidget(self.intro_label)

        # ---- 主体：左侧分类 + 右侧分类页 ----
        body = QHBoxLayout()
        body.setSpacing(GUTTER)

        self.nav_list = QListWidget()
        self.nav_list.setObjectName("settingsNav")
        self.nav_list.setFixedWidth(NAV_WIDTH)
        self.nav_list.setUniformItemSizes(True)
        self.nav_list.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.nav_list.setStyleSheet(
            f"""
            QListWidget#settingsNav {{
                background: {COLOR_BG_PANEL};
                border: 1px solid {COLOR_BORDER};
                border-radius: 6px;
                padding: {NAV_PADDING}px;
                outline: none;
                {HEADER_FONT_QSS}
            }}
            QListWidget#settingsNav::item {{
                padding: {NAV_ITEM_VPAD}px 10px;
                margin: 0px;
                border-radius: 5px;
            }}
            QListWidget#settingsNav::item:selected {{
                background: {COLOR_BG_SELECTED};
                color: white;
            }}
            QListWidget#settingsNav::item:hover {{
                background: {COLOR_BG_HOVER};
            }}
            """
        )
        # 侧边栏文字与页头同一格式（15px 粗体）。绘制由上面的 QSS 负责；
        # 这里再设一次同尺寸 QFont，用它算出统一行高——QSS 的字号要等窗口
        # 显示后才进 fontMetrics()，建页时算不准。
        header_font = self.nav_list.font()
        header_font.setPixelSize(15)
        header_font.setBold(True)
        self.nav_list.setFont(header_font)
        header_height = QFontMetrics(header_font).height() + 2 * NAV_ITEM_VPAD
        body.addWidget(self.nav_list)

        self.stack = QStackedWidget()
        body.addWidget(self.stack, 1)
        layout.addLayout(body, 1)

        self.shortcuts = ShortcutPage(
            settings, header_height, scheme_store, self._commit_active_scheme_name
        )
        self.pages = {
            page.key: page for page in (
                DisplayPage(settings, header_height),
                ComparePage(settings, header_height),
                TaskPage(settings, header_height),
                ReportPage(settings, header_height),
                self.shortcuts,
            )
        }
        for key, page in self.pages.items():
            item = QListWidgetItem(page.title.text())
            item.setData(Qt.ItemDataRole.UserRole, key)
            item.setSizeHint(QSize(0, header_height))
            self.nav_list.addItem(item)
            page.finish_layout()
            self.stack.addWidget(page)

        self.nav_list.currentRowChanged.connect(self.stack.setCurrentIndex)
        self.nav_list.setCurrentRow(0)

        # ---- 按钮 ----
        button_row = QHBoxLayout()
        self.reset_btn = QPushButton("恢复默认设置")
        self.reset_btn.clicked.connect(self._reset_defaults)
        button_row.addWidget(self.reset_btn)
        button_row.addStretch(1)
        self.button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        # 程序没装 Qt 翻译，标准按钮默认是英文 "OK / Cancel"；这里是全中文界面，显式改中文
        # （与 ui/about_dialog.py、ui/license_dialog.py 的做法一致）
        self.button_box.button(QDialogButtonBox.StandardButton.Ok).setText("确定")
        self.button_box.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        self.button_box.accepted.connect(self.accept)
        self.button_box.rejected.connect(self.reject)
        button_row.addWidget(self.button_box)
        layout.addLayout(button_row)

    def _commit_active_scheme_name(self, name: str) -> bool:
        """只提交当前方案改名，主设置页的其他编辑仍可取消（Q29a）。"""
        if self._commit_settings is not None:
            if not self._commit_settings(replace(self._settings, issue_scheme=name)):
                return False
            self._settings.issue_scheme = name
            return True
        # 兼容原有无参通知：回调从共享设置读取新名称，未返回结果视为成功。
        previous = self._settings.issue_scheme
        self._settings.issue_scheme = name
        committed = False
        try:
            committed = self._persist_settings is None or self._persist_settings() is not False
            return committed
        finally:
            if not committed:
                self._settings.issue_scheme = previous

    def conflicts(self) -> dict[str, list[tuple[str, str]]]:
        return self.shortcuts.conflicts()

    def reserved_core_conflicts(self) -> dict[str, list[str]]:
        return self.shortcuts.reserved_core_conflicts()

    def _reset_defaults(self) -> None:
        """只更新草稿，仍需点「确定」才生效。"""
        for page in self.pages.values():
            page.reset_defaults()

    def apply_to(self, settings: Settings) -> None:
        """收集所有分类的当前编辑，包括未显示与置灰的设置。"""
        for page in self.pages.values():
            page.apply_to(settings)

    def accept(self) -> None:
        if not self.shortcuts.prepare_commit():
            return
        if self._commit_settings is not None:
            draft = replace(self._settings, keybindings=self._settings.keybindings.copy())
            self.apply_to(draft)
            if not self._commit_settings(draft):
                return
        super().accept()
