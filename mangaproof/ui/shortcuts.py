# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""工作台窗口快捷键。核心动作只连接一次，问题类型随当前方案重建。"""

from __future__ import annotations

import logging

from PySide6.QtCore import QObject, Qt, Signal, SignalInstance, Slot
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication, QComboBox, QLineEdit, QPlainTextEdit, QTextEdit, QWidget,
)

from mangaproof.config.settings import (
    DEFAULT_KEYBINDINGS, Settings, normalize_key, shortcut_conflicts,
)

log = logging.getLogger(__name__)

_DISPLAY_KEYS = {
    "Up": "↑", "Down": "↓", "Left": "←", "Right": "→",
    "Return": "Enter", "Enter": "Enter",
}


def _sequence(key: str) -> QKeySequence:
    seq = QKeySequence(key)
    if not key or not seq.isEmpty():
        return seq
    # 个别平台的本地键名可能无法识别单字符。
    symbols = {"/": Qt.Key.Key_Slash, "\\": Qt.Key.Key_Backslash, "`": Qt.Key.Key_QuoteLeft}
    if key in symbols:
        return QKeySequence(symbols[key])
    if len(key) == 1 and key.isalnum():
        return QKeySequence(key.upper())
    log.warning("无法解析快捷键：%r", key)
    return QKeySequence()


class ShortcutManager(QObject):
    """Qt 父窗口只提供 WindowShortcut 范围和对象生命周期。"""

    issue_requested = Signal(str)
    warning = Signal(str, int)
    _auto_box_requested = Signal()

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self._core = {action: self._shortcut() for action in DEFAULT_KEYBINDINGS}
        self._core["auto_box"].activated.connect(self._on_annotation)
        self._issues: dict[QShortcut, str] = {}
        self._issue_keys: dict[str, str] = {}
        self._labels: dict[str, str] = {}
        self._conflicts: dict[str, str] = {}

    def _shortcut(self) -> QShortcut:
        shortcut = QShortcut(self.parent())
        shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
        shortcut.activatedAmbiguously.connect(self._on_ambiguous)
        return shortcut

    def activated(self, action: str) -> SignalInstance:
        """核心动作的触发信号，自动框选与问题类型共用焦点检查。"""
        if action == "auto_box":
            return self._auto_box_requested
        return self._core[action].activated

    @Slot()
    def _on_annotation(self) -> None:
        if isinstance(QApplication.focusWidget(), (QLineEdit, QTextEdit, QPlainTextEdit, QComboBox)):
            return
        shortcut = self.sender()
        if shortcut is self._core["auto_box"]:
            self._auto_box_requested.emit()
        elif shortcut in self._issues:
            self.issue_requested.emit(self._issues[shortcut])

    def display_key(self, action: str) -> str:
        return self._labels[action]

    @property
    def issue_keys(self) -> dict[str, str]:
        """顺序即问题弹窗的下拉顺序，也包括未分配快捷键的类型。"""
        return self._issue_keys.copy()

    def apply(self, settings: Settings, types: list[dict[str, str]]) -> None:
        for action, shortcut in self._core.items():
            key = settings.binding(action)
            shortcut.setKey(_sequence(key))
            self._labels[action] = _DISPLAY_KEYS.get(key, key)

        for shortcut in self._issues:
            # 同一轮事件循环内可能再次打开设置，在延迟删除前先停用原键。
            shortcut.setEnabled(False)
            shortcut.setParent(None)
            shortcut.deleteLater()
        self._issues.clear()
        self._issue_keys = {item["name"]: item.get("key", "") for item in types}
        for name, key in self._issue_keys.items():
            if key:
                shortcut = self._shortcut()
                shortcut.setKey(_sequence(key))
                shortcut.activated.connect(self._on_annotation)
                self._issues[shortcut] = name

        self._conflicts = {
            seq: " ／ ".join(f"{kind}：{label}" for kind, label in names)
            for seq, names in shortcut_conflicts(settings.keybindings, types).items()
        }
        if self._conflicts:
            detail = "；".join(f"{seq}（{names}）" for seq, names in sorted(self._conflicts.items()))
            log.warning("快捷键冲突：%s", detail)
            self.warning.emit(
                f"⚠ 快捷键冲突，按下不会有反应：{detail}（可在 设置 →「设置快捷键…」中改绑）",
                10000,
            )

    @Slot()
    def _on_ambiguous(self) -> None:
        seq = self.sender().key().toString()
        detail = self._conflicts.get(normalize_key(seq))
        msg = (
            f"快捷键 {seq} 被绑定到多个动作，已失效：{detail}"
            if detail
            else f"快捷键 {seq} 存在歧义，未能触发（请在设置中重新绑定）"
        )
        log.warning("%s", msg)
        self.warning.emit(msg, 6000)
