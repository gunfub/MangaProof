# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""主工具栏和菜单共用动作，快捷键只在 ShortcutManager 注册。"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QSignalBlocker, Signal
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QLabel, QMainWindow, QMenu, QMessageBox, QToolBar, QWidget

from mangaproof.compare.controller import CompareController
from mangaproof.config.recent import RecentManager
from mangaproof.config.settings import DISPLAY_RATIOS, Settings
from mangaproof.position_modes import POSITION_FAST
from mangaproof.ui.shortcuts import ShortcutManager
from mangaproof.ui.viewer_widget import ViewerWidget
from mangaproof.ui.widgets import NoWheelComboBox


class RecentMenu(QMenu):
    """只在点击时检查路径。启动时保留暂时离线的目录和文件。"""

    folder_requested = Signal(object)
    file_requested = Signal(object)
    message = Signal(str, int)

    def __init__(self, manager: RecentManager, parent: QWidget):
        super().__init__("最近打开", parent)
        self._manager = manager
        self.refresh()

    def refresh(self) -> None:
        # 动作由子菜单持有，clear 时随菜单项一起销毁。
        self.clear()
        paths = self._manager.paths
        if not paths:
            self.addAction("（无记录）").setEnabled(False)
            return
        for path in paths:
            self.addAction(path).triggered.connect(lambda _=False, p=path: self._open(p))
        self.addSeparator()
        self.addAction("清除最近打开记录").triggered.connect(self._clear_history)

    def _open(self, text: str) -> None:
        path = Path(text)
        if path.is_dir():
            self.folder_requested.emit(path)
        elif path.is_file():
            self.file_requested.emit(path)
        else:
            self._manager.remove(text)
            self.refresh()
            QMessageBox.warning(
                self.parentWidget(), "最近打开",
                f"路径已不存在，已从「最近打开」中移除：\n{text}",
            )

    def _clear_history(self) -> None:
        if not self._manager.is_empty():
            self._manager.clear()
            self.refresh()
            self.message.emit("已清除最近打开记录", 3000)


class DisplayRatioCombo(NoWheelComboBox):
    def __init__(self, current: float):
        super().__init__()
        for ratio in DISPLAY_RATIOS:
            self.addItem(f"{int(ratio * 100)}%", ratio)
        self.select(current)

    def select(self, ratio: float) -> None:
        """支持旧配置中的自定义值，应用设置或回滚时不触发再次写入。"""
        with QSignalBlocker(self):
            if self.findData(ratio) < 0:
                self.addItem(f"{ratio * 100:g}%", ratio)
            self.setCurrentIndex(self.findData(ratio))


class CompareAction(QAction):
    """勾选状态只反映自动对比实际运行状态。手动、并排及启动失败均不保持勾选。"""

    toggle_requested = Signal()

    def __init__(
        self, controller: CompareController, settings: Settings, shortcuts: ShortcutManager,
        parent: QWidget,
    ):
        super().__init__("自动对比", parent)
        self._controller = controller
        self._settings = settings
        self._shortcuts = shortcuts
        self.setCheckable(True)
        self.toggled.connect(self._toggled)
        controller.running_changed.connect(self.refresh)

    def _toggled(self, checked: bool) -> None:
        if checked == self._controller.is_running:
            return  # 控制器通知后的界面刷新
        if self._settings.compare_form != "split":
            self.toggle_requested.emit()
        # 无法开始对比或只手动切换了一帧时，没有 running_changed 信号。
        self.setChecked(self._controller.is_running)

    def refresh(self) -> None:
        running = self._controller.is_running
        self.setChecked(running)
        if self._settings.compare_mode == "manual":
            text = "对比切换"
        else:
            text = "停止自动对比" if running else "自动对比"
        self.setText(f"{text} ({self._shortcuts.display_key('toggle_compare')})")


class WindowCommands:
    """组装文件菜单和工具栏，同时为同一条命令接通按钮、菜单和按键。"""

    def __init__(self, window: QMainWindow, shortcuts: ShortcutManager):
        self._shortcuts = shortcuts
        self._labels: list[tuple[QAction, str, str]] = []
        self.toolbar = QToolBar("主工具栏", window)
        self.toolbar.setMovable(False)
        window.addToolBar(self.toolbar)
        self.file_menu = window.menuBar().addMenu("文件(&F)")

    def file_command(
        self, text: str, slot: Callable[[], object], binding: str = "",
    ) -> QAction:
        action = self.toolbar.addAction(text)
        action.triggered.connect(slot)
        self.file_menu.addAction(action)
        if binding:
            self._shortcuts.activated(binding).connect(slot)
            self._labels.append((action, text, binding))
        return action

    def add_recent(self, menu: RecentMenu) -> None:
        self.file_menu.addMenu(menu)
        self.file_menu.addSeparator()

    def add_close(self, slot: Callable[[], None]) -> QAction:
        action = self.file_command("关闭任务", slot, "close_task")
        action.setToolTip(
            "关闭当前任务（文件夹 / 单个 PSD），回到未打开状态\n"
            "进度已自动保存，随时可从「文件 → 最近打开」回来继续"
        )
        self.toolbar.addSeparator()
        return action

    def add_renumber(self, slot: Callable[[], None]) -> QAction:
        action = self.file_command("检查问题编号", slot)
        action.setToolTip(
            "按 PSD / 图层顺序检查并重排问题编号\n"
            "（修正删除问题、回头补问题造成的空号/跳号；显式触发，不影响标记性能）\n"
            "同时把标记未通过但未注明问题的图层改回未监制"
        )
        return action

    def add_redraw(self) -> QAction:
        self.toolbar.addSeparator()
        action = self.toolbar.addAction("红框模式")
        action.setCheckable(True)
        # 红框快捷键的焦点与手势处理由 AnnotationControls 负责。
        self._labels.append((action, "红框模式", "redraw_mode"))
        return action

    def add_ratio(self, ratio: float) -> DisplayRatioCombo:
        self.toolbar.addSeparator()
        self.toolbar.addWidget(QLabel(" 显示比例 "))
        combo = DisplayRatioCombo(ratio)
        self.toolbar.addWidget(combo)
        return combo

    def refresh_hints(self, viewer: ViewerWidget, hint: QLabel, *, split: bool) -> None:
        key = self._shortcuts.display_key
        for action, text, binding in self._labels:
            action.setText(f"{text} ({key(binding)})")
        parts = [
            f"{key('prev_psd')}/{key('next_psd')} PSD",
            f"{key('prev_layer')}/{key('next_layer')} 图层",
            f"{key('pass_layer')} 通过",
            f"{key('fail_layer')} 未通过",
        ]
        if not split:
            parts.append(f"{key('toggle_compare')} 对比")
        parts += [
            f"{key('cancel_operation')} 取消",
            f"{key('save_task')} 保存",
            f"{key('close_task')} 关闭",
            "Ctrl+滚轮 缩放",
            "Alt+滚轮 左右移动",
        ]
        hint.setText("　".join(parts))

        # 并排时每栏较窄，把两个打开命令分别放在一行。
        open_key = key("open_psd")
        folder_key = key("open_folder")
        viewer.set_empty_hint(
            "未打开任务\n\n"
            f"{open_key}　打开单个 PSD　　{folder_key}　打开漫画文件夹\n"
            "「文件 → 最近打开」可回到打开过的任务",
            "未打开任务\n\n"
            f"{open_key}　打开单个 PSD\n"
            f"{folder_key}　打开漫画文件夹\n"
            "「文件 → 最近打开」可回到打开过的任务",
        )


def position_tip(settings: Settings) -> str:
    tip = "把当前图层定位到视口中心，并按显示比例自动缩放"
    tip += (
        "\n当前定位依据：PSD 图层原始框（快速，零像素解析；居中精度有限）"
        if settings.position_mode == POSITION_FAST
        else "\n当前定位依据：视觉内容边界（精准，按图层实际内容居中）"
    )
    if not settings.auto_locate:
        tip += (
            "\n自动定位：已关闭（切图层不移动画布，翻页回到整页视角）\n"
            "　　　　　本按钮仍可随时把当前图层拉回视口中心"
        )
    return tip
