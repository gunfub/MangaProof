# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""滚轮、核心快捷键和问题类型方案。仅方案管理器的文件修改即时生效。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

from PySide6.QtCore import QSignalBlocker
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QGroupBox, QHBoxLayout, QKeySequenceEdit,
    QLabel, QMessageBox, QPushButton, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

from mangaproof.config.issue_schemes import (
    DEFAULT_SCHEME_NAME,
    IssueSchemeStore,
    SchemeWriteError,
)
from mangaproof.config.settings import (
    CORE_SHORTCUT_LABELS,
    DEFAULT_KEYBINDINGS,
    DEFAULT_WHEEL_MODE,
    Settings,
    reserved_core_shortcuts,
    shortcut_conflicts,
)
from mangaproof.ui.scheme_dialog import SchemeManagerDialog
from mangaproof.ui.settings_page import SettingsPage, select_value
from mangaproof.ui.theme import COLOR_TEXT_DIM, COLOR_WARN
from mangaproof.ui.widgets import NoWheelComboBox


def _format_conflicts(conflicts: dict[str, list[tuple[str, str]]]) -> str:
    lines = []
    for seq, names in sorted(conflicts.items()):
        who = " ／ ".join(f"{kind}：{label}" for kind, label in names)
        lines.append(f"· {seq}　→　{who}")
    return "\n".join(lines)


class KeybindingsDialog(QDialog):
    """核心功能快捷键设置子对话框（不再包含问题类型方案）。

    确认后将核心快捷键快照交给设置页，主窗口完成保存前不改运行时设置。

    冲突校验同时检查：核心动作之间重复、核心动作与当前方案问题类型键位重复、
    以及核心动作占用了官方方案保留的裸单键 ``1~6``（Q20/Q45/最新补充）。
    """

    def __init__(
        self,
        settings: Settings,
        issue_types: list[dict] | None = None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle("设置快捷键")
        self.resize(560, 430)
        self._issue_types = [
            {"name": str(item.get("name", "")), "key": str(item.get("key", "") or "")}
            for item in (issue_types or [])
        ]

        layout = QVBoxLayout(self)

        # ---- 核心功能快捷键 ----
        core_group = QGroupBox("核心功能快捷键（点击后按键重新绑定）")
        core_layout = QVBoxLayout(core_group)
        self.core_table = QTableWidget(len(CORE_SHORTCUT_LABELS), 2)
        self.core_table.setHorizontalHeaderLabels(["功能", "快捷键"])
        self.core_table.verticalHeader().setVisible(False)
        self.core_table.horizontalHeader().setStretchLastSection(True)
        self.core_table.setColumnWidth(0, 300)
        self._core_edits: dict[str, QKeySequenceEdit] = {}
        for row, (action, label) in enumerate(CORE_SHORTCUT_LABELS.items()):
            self.core_table.setItem(row, 0, QTableWidgetItem(label))
            edit = QKeySequenceEdit()
            edit.setKeySequence(QKeySequence(settings.binding(action)))
            self.core_table.setCellWidget(row, 1, edit)
            self._core_edits[action] = edit
        core_layout.addWidget(self.core_table)
        layout.addWidget(core_group)

        hint = QLabel(
            "问题类型快捷键属于「方案」，请在设置页的"
            "「问题类型快捷键方案管理」中编辑。"
        )
        hint.setWordWrap(True)
        hint.setStyleSheet(f"color: {COLOR_TEXT_DIM};")
        layout.addWidget(hint)

        # ---- 冲突提示（同一按键绑给多个动作时 Qt 会判定歧义，全都不触发）----
        self.conflict_label = QLabel("")
        self.conflict_label.setWordWrap(True)
        self.conflict_label.setStyleSheet(f"color: {COLOR_WARN};")
        self.conflict_label.setVisible(False)
        layout.addWidget(self.conflict_label)

        # ---- 按钮 ----
        button_row = QHBoxLayout()
        self.reset_btn = QPushButton("恢复默认快捷键")
        self.reset_btn.clicked.connect(self._reset_defaults)
        button_row.addWidget(self.reset_btn)
        button_row.addStretch(1)
        self.button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        # 与主设置对话框 / 「关于」页一致：没装 Qt 翻译时标准按钮是英文，显式改中文
        self.button_box.button(QDialogButtonBox.StandardButton.Ok).setText("确定")
        self.button_box.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        self.button_box.accepted.connect(self.accept)
        self.button_box.rejected.connect(self.reject)
        button_row.addWidget(self.button_box)
        layout.addLayout(button_row)

        # 任一快捷键变化就即时重算冲突提示
        for edit in self._core_edits.values():
            edit.keySequenceChanged.connect(self._refresh_conflicts)
        self._refresh_conflicts()

    # -- 冲突检查 ----------------------------------------------------------

    def preview_keybindings(self) -> dict[str, str]:
        """当前编辑框内容对应的核心功能快捷键（未保存也取）。"""
        result: dict[str, str] = {}
        for action, edit in self._core_edits.items():
            seq = edit.keySequence().toString()
            result[action] = seq or DEFAULT_KEYBINDINGS.get(action, "")
        return result

    def conflicts(self) -> dict[str, list[tuple[str, str]]]:
        """当前编辑框内容的重复快捷键（未保存也检查）。"""
        return shortcut_conflicts(self.preview_keybindings(), self._issue_types)

    def reserved(self) -> dict[str, list[str]]:
        """核心快捷键里占用了官方方案保留键（裸 1~6）的动作。"""
        return reserved_core_shortcuts(self.preview_keybindings())

    def _refresh_conflicts(self) -> None:
        conflicts = self.conflicts()
        reserved = self.reserved()
        if not conflicts and not reserved:
            self.conflict_label.setVisible(False)
            self.conflict_label.setText("")
            return
        lines = []
        if conflicts:
            lines.append(
                "⚠ 快捷键冲突（同一按键绑了多个动作时，按下不会有任何反应，"
                "请改绑其中一个）：\n" + _format_conflicts(conflicts)
            )
        if reserved:
            who = "；".join(
                f"{seq}　→　{' ／ '.join(labels)}"
                for seq, labels in sorted(reserved.items())
            )
            lines.append(
                "⚠ 核心功能快捷键不能使用官方方案保留的键 1~6：\n" + who
            )
        self.conflict_label.setText("\n\n".join(lines))
        self.conflict_label.setVisible(True)

    def accept(self) -> None:
        conflicts = self.conflicts()
        reserved = self.reserved()
        if conflicts or reserved:
            parts = []
            if conflicts:
                parts.append(
                    "以下按键被绑定到了多个动作，保存后按下不会有任何反应：\n\n"
                    + _format_conflicts(conflicts)
                )
            if reserved:
                who = "；".join(
                    f"{seq}（{' ／ '.join(labels)}）"
                    for seq, labels in sorted(reserved.items())
                )
                parts.append(
                    "以下核心功能快捷键占用了官方方案保留键 1~6，"
                    "请改绑后再保存：\n\n" + who
                )
            QMessageBox.warning(
                self,
                "快捷键冲突",
                "\n\n".join(parts) + "\n\n请先处理以上问题，再点「确定」。",
            )
            self._refresh_conflicts()
            return
        super().accept()

    def _reset_defaults(self) -> None:
        for action, edit in self._core_edits.items():
            edit.setKeySequence(QKeySequence(DEFAULT_KEYBINDINGS.get(action, "")))
        self._refresh_conflicts()

    def apply_to(self, settings: Settings) -> None:
        settings.keybindings.update(self.preview_keybindings())


class ShortcutPage(SettingsPage):
    def __init__(
        self,
        settings: Settings,
        header_height: int,
        scheme_store: IssueSchemeStore,
        commit_active_name: Callable[[str], bool],
    ):
        super().__init__("shortcut", header_height)
        self._settings = settings
        self._scheme_store = scheme_store
        self._commit_active_name = commit_active_name
        self._scheme_store.refresh()
        self._scheme_restore_defaults = False
        self._pending_bindings: dict[str, str] | None = None

        self.wheel_mode_combo = NoWheelComboBox()
        self.wheel_mode_combo.addItem("上下移动视图（默认）", "pan")
        self.wheel_mode_combo.addItem("缩放视图", "zoom")
        select_value(self.wheel_mode_combo, settings.wheel_mode)
        self.wheel_mode_combo.setToolTip(
            "不按修饰键时鼠标滚轮的行为。\n"
            "Ctrl+滚轮始终为缩放，Alt+滚轮始终为左右移动；\n"
            "触控板双指滚不受影响，始终为平移。"
        )
        self.add_row(
            "鼠标滚轮（不按修饰键）：", self.wheel_mode_combo, expand=True
        )

        self.kb_button = QPushButton("设置快捷键…")
        self.kb_button.setToolTip(
            "在独立窗口中设置核心功能快捷键（含自定义批注）\n"
            "问题类型快捷键请在下方「问题类型快捷键方案管理」中编辑"
        )
        self.kb_button.clicked.connect(self._open_keybindings_dialog)
        self.add_row("核心功能快捷键：", self.kb_button)

        self.scheme_combo = NoWheelComboBox()
        self._reload_scheme_combo(preferred=settings.issue_scheme)
        self.scheme_combo.setToolTip(
            "当前使用的问题类型快捷键方案。\n"
            "官方方案「问题大类」「常见问题」只读；自建方案可在「问题类型快捷键方案管理」中编辑。\n"
            "选择结果在主设置点「确定」后生效；切换时若原待选类型在新方案中存在则保留，否则退出拖框。"
        )
        self.add_row(
            "问题类型快捷键方案选择：", self.scheme_combo, expand=True
        )

        self.scheme_manage_btn = QPushButton("管理方案…")
        self.scheme_manage_btn.setToolTip(
            "打开方案管理弹窗：新建、复制/另存为、重命名、删除自建方案，"
            "编辑类型与快捷键；官方方案只读，可恢复到内置内容"
        )
        self.scheme_manage_btn.clicked.connect(self._open_scheme_manager)
        self.add_row("问题类型快捷键方案管理：", self.scheme_manage_btn)

    def _effective_keybindings(self) -> dict[str, str]:
        """管理器和冲突校验均以最后确认的编辑为准。"""
        if self._pending_bindings is not None:
            return self._pending_bindings.copy()
        return self._settings.keybindings.copy()

    def _selected_scheme_name(self) -> str:
        data = self.scheme_combo.currentData()
        if isinstance(data, str) and data:
            return data
        return DEFAULT_SCHEME_NAME

    def _selected_scheme_types(self) -> list[dict[str, str]]:
        record = self._scheme_store.get(self._selected_scheme_name())
        if record is None or not record.usable:
            return []
        return [dict(item) for item in record.types]

    def _reload_scheme_combo(self, preferred: str) -> None:
        """只列可用方案。官方在前、自建按名称排序由仓库保证。"""
        with QSignalBlocker(self.scheme_combo):
            self.scheme_combo.clear()
            for record in self._scheme_store.usable_records():
                self.scheme_combo.addItem(record.name, record.name)
            idx = self.scheme_combo.findData(preferred)
            if idx < 0:
                idx = self.scheme_combo.findData(DEFAULT_SCHEME_NAME)
            if idx < 0 and self.scheme_combo.count() > 0:
                idx = 0
            self.scheme_combo.setCurrentIndex(idx)

    def _open_keybindings_dialog(self) -> None:
        draft = replace(self._settings, keybindings=self._effective_keybindings())
        dialog = KeybindingsDialog(draft, self._selected_scheme_types(), self.window())
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted:
                dialog.apply_to(draft)
                self._pending_bindings = draft.keybindings
        finally:
            dialog.deleteLater()

    def _open_scheme_manager(self) -> None:
        """打开统一方案管理弹窗；其文件写入/重命名立即生效（Q13/Q29）。"""
        self._scheme_store.refresh()
        selected = self._selected_scheme_name()
        active = self._settings.issue_scheme
        dialog = SchemeManagerDialog(
            self._scheme_store,
            active_name=active,
            selected_name=selected,
            core_keybindings=self._effective_keybindings(),
            parent=self.window(),
            commit_active_name=self._commit_active_name,
        )
        try:
            dialog.exec()
            # 改名失败后取消管理器时，其他已写入的文件也要反映到下拉框。
            # 选中但非生效的方案被删除则退回生效方案（Q8）。
            mapped = dialog.rename_map.get(selected, selected)
            if selected == active or selected in dialog.deleted_names:
                mapped = self._settings.issue_scheme
        finally:
            dialog.deleteLater()
        self._reload_scheme_combo(preferred=mapped)

    # -- 确定时的完整校验 / 官方恢复 --------------------------------------

    def conflicts(self) -> dict[str, list[tuple[str, str]]]:
        """当前设置页将提交的核心键位与选中方案之间的冲突。"""
        return shortcut_conflicts(
            self._effective_keybindings(), self._selected_scheme_types()
        )

    def reserved_core_conflicts(self) -> dict[str, list[str]]:
        return reserved_core_shortcuts(self._effective_keybindings())

    def prepare_commit(self) -> bool:
        """主设置「确定」：先做最终双向校验，再执行标记的官方方案恢复。"""
        # Q26c：点确定时重新从磁盘读取并校验目标方案（外部可能刚改坏/删除文件）
        self._scheme_store.refresh()
        record = self._scheme_store.get(self._selected_scheme_name())
        if record is None or not record.usable:
            QMessageBox.warning(
                self.window(),
                "问题类型方案不可用",
                "当前选择的问题类型方案不可用（可能文件已损坏或缺失）。\n"
                "请重新选择方案或打开方案管理处理后再确定。",
            )
            self._reload_scheme_combo(preferred=self._settings.issue_scheme)
            return False

        reserved = self.reserved_core_conflicts()
        conflicts = self.conflicts()
        if reserved or conflicts:
            parts = []
            if reserved:
                who = "；".join(
                    f"{seq}（{' ／ '.join(labels)}）"
                    for seq, labels in sorted(reserved.items())
                )
                parts.append(
                    "核心功能快捷键不能使用官方方案保留键 1~6：\n" + who
                )
            if conflicts:
                parts.append(
                    "核心功能快捷键与问题类型方案「"
                    f"{record.name}」的键位冲突：\n"
                    + _format_conflicts(conflicts)
                )
            QMessageBox.warning(
                self.window(),
                "快捷键冲突",
                "\n\n".join(parts)
                + "\n\n请先改绑相关快捷键或选择其他方案，再点「确定」。",
            )
            return False

        if self._scheme_restore_defaults:
            try:
                self._scheme_store.restore_official()
            except SchemeWriteError as exc:
                QMessageBox.warning(
                    self.window(),
                    "恢复默认设置",
                    f"恢复两套官方方案文件失败：\n{exc}\n\n本次设置未保存。",
                )
                return False
            self._reload_scheme_combo(preferred=self._selected_scheme_name())
        return True

    def reset_defaults(self) -> None:
        select_value(self.wheel_mode_combo, DEFAULT_WHEEL_MODE)
        self._pending_bindings = DEFAULT_KEYBINDINGS.copy()
        self._scheme_restore_defaults = True
        self._reload_scheme_combo(preferred=DEFAULT_SCHEME_NAME)

    def apply_to(self, settings: Settings) -> None:
        settings.wheel_mode = str(self.wheel_mode_combo.currentData())
        settings.issue_scheme = self._selected_scheme_name()
        if self._pending_bindings is not None:
            settings.keybindings = self._pending_bindings.copy()
