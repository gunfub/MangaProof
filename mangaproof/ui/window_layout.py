# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""工作台的固定控件树、首次设置提醒和状态栏。"""

from __future__ import annotations

from datetime import datetime

from PySide6.QtWidgets import (
    QDockWidget, QFrame, QHBoxLayout, QLabel, QPushButton, QToolButton, QVBoxLayout, QWidget,
)

from mangaproof.config.settings import SettingsManager, first_run_banner
from mangaproof.preload import PreloadProgress
from mangaproof.ui.theme import COLOR_BG_WIDGET, COLOR_BORDER, COLOR_TEXT


class SettingsBanner(QFrame):
    """配置尚未落盘时显示，关闭操作只在本窗口有效。"""

    def __init__(self, manager: SettingsManager):
        super().__init__()
        self._manager = manager
        self._dismissed = False
        self.setObjectName("settingsBanner")
        self.setStyleSheet(
            f"QFrame#settingsBanner {{ background: {COLOR_BG_WIDGET};"
            f" border-bottom: 1px solid {COLOR_BORDER}; }}"
            f"QFrame#settingsBanner QLabel {{ color: {COLOR_TEXT}; }}"
        )
        row = QHBoxLayout(self)
        row.setContentsMargins(10, 5, 6, 5)
        row.setSpacing(8)

        self.label = QLabel(first_run_banner())
        self.label.setWordWrap(True)
        row.addWidget(self.label, 1)

        self.open_button = QPushButton("打开设置…")
        self.open_button.setToolTip("打开设置页面（默认值已在代码中定好，不改也照常工作）")
        row.addWidget(self.open_button)

        self.dismiss_button = QToolButton()
        self.dismiss_button.setText("✕")
        self.dismiss_button.setToolTip("本次不再提示（设置项保持默认值）")
        self.dismiss_button.clicked.connect(self._dismiss)
        row.addWidget(self.dismiss_button)

    def _dismiss(self) -> None:
        self._dismissed = True
        self.hide()

    def refresh(self) -> None:
        self.setVisible(
            self._manager.was_missing
            and not self._manager.has_settings_file
            and not self._dismissed
        )


def canvas_container(banner: SettingsBanner, viewer: QWidget) -> QWidget:
    central = QWidget()
    layout = QVBoxLayout(central)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(0)
    layout.addWidget(banner)
    layout.addWidget(viewer, 1)
    banner.refresh()
    return central


def panel_dock(title: str, top: QWidget, bottom: QWidget) -> QDockWidget:
    """左右栏保持相同的拉伸比，让文件列表与图层列表对齐。"""
    container = QWidget()
    layout = QVBoxLayout(container)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.addWidget(top, 2)
    layout.addWidget(bottom, 3)
    dock = QDockWidget(title)
    dock.setWidget(container)
    return dock


_PENDING = "color: #f5a623;"
_READY = "color: #4caf50;"


class SaveLabel(QLabel):
    def reset(self) -> None:
        self.setText("未打开任务")

    def pending(self) -> None:
        self.setText("未保存")
        self.setStyleSheet(_PENDING)

    def failed(self, error: str) -> None:
        self.setText(f"保存失败：{error}")
        self.setStyleSheet("color: #e53935;")

    def saved(self) -> None:
        self.setText("已保存 " + datetime.now().strftime("%H:%M:%S"))
        self.setStyleSheet(_READY)


def show_preload(
    images: QLabel, warmup: QLabel, progress: PreloadProgress | None, *,
    fast: bool, background_failed: bool,
) -> None:
    """图像预加载与图层预热分开显示。快速定位只准备背景图。"""
    if progress is None:
        images.clear()
        warmup.clear()
        return
    if progress.merged:
        images.setText(f"图像预加载中…（{progress.merged}）")
        images.setStyleSheet(_PENDING)
    else:
        images.setText("图像预加载完成")
        images.setStyleSheet(_READY)
    if background_failed:
        # 并排模式缺少背景时也要提示，不能等到用户按对比键。
        warmup.setText("背景图层解码失败，无法对比")
        warmup.setStyleSheet(_PENDING)
    elif progress.extra:
        title = "背景图准备中" if fast else "图层预热中"
        warmup.setText(f"{title}…（{progress.extra}）")
        warmup.setStyleSheet(_PENDING)
    else:
        warmup.setText("背景图就绪（快速定位：图层不预热）" if fast else "图层预热完成")
        warmup.setStyleSheet(_READY)
