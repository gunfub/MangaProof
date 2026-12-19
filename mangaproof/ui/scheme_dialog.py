# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""问题类型快捷键方案的统一管理弹窗（新建/编辑/重命名/删除/复制/恢复内置）。

设计要点（与需求细节一致）：

- 两套官方方案（问题大类 / 常见问题）只读：可查看、可复制为自建方案，
  其余编辑类控件一律置灰；
- 「其它」永远是最后一行：名称置灰不可改、不可删除/移动，但快捷键可编辑；
- 新增类型只能插在「其它」之前；
- 无效自建方案红色显示原因：可删除、可编辑（不可选用）；JSON 解析失败时
  编辑界面按新建方案展示（只有「其它」）；校验不通过不能保存；
- 所有改动在点「确定」时统一校验并写入方案文件；点「取消」不写任何文件；
- 「恢复内置方案」仅在点「确定」时覆盖两套官方文件（点击只标记并二次确认）。

本模块只负责方案管理弹窗；活动方案的持久化与主设置页的“确定/取消”语义
由 :class:`mangaproof.ui.settings_dialog.SettingsDialog` 负责。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QKeySequence
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
    QKeySequenceEdit,
    QSizePolicy,
)

from mangaproof.config.issue_schemes import (
    OFFICIAL_SCHEME_NAMES,
    OTHER_TYPE_NAME,
    IssueSchemeStore,
    SchemeCleanupError,
    SchemeValidationError,
    SchemeWriteError,
    join_errors,
    normalize_scheme_types,
    validate_custom_scheme_name,
    validate_scheme_types,
)
from mangaproof.config.settings import (
    shortcut_conflicts,
)
from mangaproof.ui.theme import (
    COLOR_FAIL,
    COLOR_TEXT_DIM,
    COLOR_WARN,
)

#: 官方方案在列表中的只读提示文案
_OFFICIAL_HINT = "内置方案（只读）：可查看、可复制为自建方案，不能修改/重命名/删除"


def _copy_types(types: Iterable[dict]) -> list[dict[str, str]]:
    return [
        {"name": str(item.get("name", "")), "key": str(item.get("key", ""))}
        for item in types
    ]


# ---------------------------------------------------------------------------
# 方案名称输入弹窗
# ---------------------------------------------------------------------------


class SchemeNameDialog(QDialog):
    """输入新方案名（新建/复制/重命名共用），带校验与错误提示。"""

    def __init__(
        self,
        title: str,
        initial: str,
        existing_names: Iterable[str],
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(420, 180)
        self._existing_names = [str(name) for name in existing_names]

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(10)

        prompt = QLabel("方案名（同时作为方案文件名）：")
        layout.addWidget(prompt)

        self.name_edit = QLineEdit(initial)
        self.name_edit.setPlaceholderText("例如：常用问题类型")
        self.name_edit.selectAll()
        layout.addWidget(self.name_edit)

        self.hint_label = QLabel(
            "最多 50 个字符；文件名规则同时兼容 Windows / Linux / macOS；"
            "不能使用官方保留名。"
        )
        self.hint_label.setWordWrap(True)
        self.hint_label.setStyleSheet(f"color: {COLOR_TEXT_DIM};")
        layout.addWidget(self.hint_label)

        self.error_label = QLabel("")
        self.error_label.setWordWrap(True)
        self.error_label.setStyleSheet(f"color: {COLOR_FAIL};")
        self.error_label.setVisible(False)
        layout.addWidget(self.error_label)

        layout.addStretch(1)
        self.button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self.button_box.button(QDialogButtonBox.StandardButton.Ok).setText("确定")
        self.button_box.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        self.button_box.accepted.connect(self.accept)
        self.button_box.rejected.connect(self.reject)
        layout.addWidget(self.button_box)

        self.name_edit.textChanged.connect(self._clear_error)
        self.name_edit.returnPressed.connect(self.accept)

    def _clear_error(self) -> None:
        if self.error_label.isVisible():
            self.error_label.setVisible(False)
            self.error_label.setText("")

    def value(self) -> str:
        return self.name_edit.text()

    def accept(self) -> None:
        name = self.name_edit.text()
        error = validate_custom_scheme_name(name, self._existing_names)
        if error:
            self.error_label.setText(error)
            self.error_label.setVisible(True)
            self.name_edit.setFocus()
            return
        super().accept()


# ---------------------------------------------------------------------------
# 快捷键单元格：QKeySequenceEdit + 清空按钮
# ---------------------------------------------------------------------------


class _ShortcutCell(QWidget):
    """类型行快捷键编辑：输入框 + 「清空」小按钮（空 = 不绑定）。"""

    def __init__(self, sequence: str, parent: Optional[QWidget] = None):
        super().__init__(parent)
        row = QHBoxLayout(self)
        row.setContentsMargins(3, 2, 3, 2)
        row.setSpacing(4)
        self.edit = QKeySequenceEdit()
        self.edit.setKeySequence(QKeySequence(sequence or ""))
        self.edit.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        row.addWidget(self.edit, 1)
        self.clear_btn = QPushButton("清空")
        self.clear_btn.setToolTip("清空快捷键（留空表示不绑定）")
        self.clear_btn.setFixedWidth(48)
        self.clear_btn.clicked.connect(self.edit.clear)
        row.addWidget(self.clear_btn, 0)

    def sequence(self) -> str:
        return self.edit.keySequence().toString()

    def setEditable(self, editable: bool) -> None:
        self.edit.setEnabled(editable)
        self.clear_btn.setEnabled(editable)


@dataclass
class _SchemeDraft:
    """管理弹窗内的方案草稿（所有改动只在「确定」时提交）。"""

    original_name: Optional[str]
    name: str
    official: bool = False
    types: list[dict[str, str]] = field(default_factory=list)
    error: str = ""
    parse_failed: bool = False
    needs_writeback: bool = False
    dirty: bool = False
    created: bool = False

    @property
    def is_new(self) -> bool:
        return self.original_name is None


class SchemeManagerDialog(QDialog):
    """统一方案管理弹窗。

    调用方（SettingsDialog）在 ``exec()`` 返回后读取实际已提交的改动：

    - ``rename_map``：``{旧方案名: 新方案名}``（只含实际发生重命名的方案）；
    - ``deleted_names``：被删除的旧方案名集合；
    - ``active_name_after``：若重命名/删除了当前生效方案后的当前生效方案名；
    - ``changed``：是否对方案文件执行了任何写入。
    """

    def __init__(
        self,
        store: IssueSchemeStore,
        active_name: str,
        selected_name: str,
        core_keybindings: dict[str, str],
        parent: Optional[QWidget] = None,
        *,
        commit_active_name: Optional[Callable[[str], bool]] = None,
    ):
        super().__init__(parent)
        self.setWindowTitle("问题类型快捷键方案管理")
        self.resize(860, 600)
        self.setMinimumSize(700, 480)
        self._store = store
        self._active_name = active_name
        self._commit_active_name = commit_active_name
        self._core_keybindings = dict(core_keybindings)

        #: 完成后供 SettingsDialog 使用的状态
        self.rename_map: dict[str, str] = {}
        self.deleted_names: set[str] = set()
        self.active_name_after = active_name
        self.changed = False

        #: 临时草稿（覆盖官方文件只在确定时执行）
        self._restore_official_pending = False
        self._deleted_originals: list[str] = []
        self._drafts: list[_SchemeDraft] = []
        self._current_index = -1
        self._loading = False

        self._build_ui()
        self._load_drafts()
        self._refresh_scheme_list(select_name=selected_name or active_name)

    # -- UI ----------------------------------------------------------------

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        top_hint = QLabel(
            "官方方案只读（可复制为自建方案）；自建方案可编辑、重命名、删除。"
            "点「确定」时统一校验并保存，点「取消」不保存任何改动。"
        )
        top_hint.setWordWrap(True)
        top_hint.setStyleSheet(f"color: {COLOR_TEXT_DIM};")
        layout.addWidget(top_hint)

        body = QHBoxLayout()
        body.setSpacing(12)

        left = QVBoxLayout()
        left.setSpacing(6)
        left.addWidget(QLabel("方案列表"))
        self.scheme_list = QListWidget()
        self.scheme_list.setMinimumWidth(210)
        self.scheme_list.currentRowChanged.connect(self._on_scheme_changed)
        left.addWidget(self.scheme_list, 1)

        scheme_buttons = _button_column(
            [
                ("新建方案…", self._on_new_scheme),
                ("复制方案…", self._on_copy_scheme),
                ("重命名方案…", self._on_rename_scheme),
                ("删除方案", self._on_delete_scheme),
                ("恢复内置方案", self._on_restore_official),
            ]
        )
        self.btn_new = scheme_buttons[0]
        self.btn_copy = scheme_buttons[1]
        self.btn_rename = scheme_buttons[2]
        self.btn_delete = scheme_buttons[3]
        self.btn_restore = scheme_buttons[4]
        for btn in (
            self.btn_new,
            self.btn_copy,
            self.btn_rename,
            self.btn_delete,
        ):
            left.addWidget(btn)
        left.addWidget(self.btn_restore)
        body.addLayout(left, 0)

        right = QVBoxLayout()
        right.setSpacing(6)
        self.scheme_status_label = QLabel("")
        self.scheme_status_label.setWordWrap(True)
        self.scheme_status_label.setStyleSheet(f"color: {COLOR_TEXT_DIM};")
        right.addWidget(self.scheme_status_label)

        type_row = QHBoxLayout()
        type_row.addWidget(QLabel("问题类型与快捷键（「其它」固定在最后，不可改名/删除）"))
        type_row.addStretch(1)
        self.btn_add_type = QPushButton("添加类型")
        self.btn_add_type.setToolTip("在末尾「其它」之前插入一个新类型")
        self.btn_add_type.clicked.connect(self._on_add_type)
        type_row.addWidget(self.btn_add_type)
        right.addLayout(type_row)

        self.type_table = QTableWidget(0, 3)
        self.type_table.setHorizontalHeaderLabels(["类型名", "快捷键", "顺序/删除"])
        self.type_table.verticalHeader().setVisible(False)
        self.type_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.type_table.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self.type_table.setEditTriggers(
            QAbstractItemView.EditTrigger.DoubleClicked
            | QAbstractItemView.EditTrigger.EditKeyPressed
            | QAbstractItemView.EditTrigger.SelectedClicked
            | QAbstractItemView.EditTrigger.AnyKeyPressed
        )
        header = self.type_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
        self.type_table.setColumnWidth(2, 146)
        self.type_table.itemChanged.connect(self._on_type_item_changed)
        right.addWidget(self.type_table, 1)

        self.type_error_label = QLabel("")
        self.type_error_label.setWordWrap(True)
        self.type_error_label.setStyleSheet(f"color: {COLOR_WARN};")
        self.type_error_label.setVisible(False)
        right.addWidget(self.type_error_label)

        body.addLayout(right, 1)
        layout.addLayout(body, 1)

        self.restore_note = QLabel("")
        self.restore_note.setWordWrap(True)
        self.restore_note.setStyleSheet(f"color: {COLOR_WARN};")
        self.restore_note.setVisible(False)
        layout.addWidget(self.restore_note)

        self.button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self.button_box.button(QDialogButtonBox.StandardButton.Ok).setText("确定")
        self.button_box.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        self.button_box.accepted.connect(self.accept)
        self.button_box.rejected.connect(self.reject)
        layout.addWidget(self.button_box)

    def _load_drafts(self) -> None:
        for record in self._store.records():
            drafts_types = _copy_types(record.types)
            # 解析失败/空内容的无效方案按“新建方案”展示（只有「其它」）
            if record.parse_failed or not drafts_types:
                drafts_types = [{"name": OTHER_TYPE_NAME, "key": ""}]
            self._drafts.append(
                _SchemeDraft(
                    original_name=record.name,
                    name=record.name,
                    official=record.official,
                    types=drafts_types,
                    error=record.error,
                    parse_failed=record.parse_failed,
                    needs_writeback=record.needs_writeback,
                )
            )

    # -- 状态与列表 --------------------------------------------------------

    def _current_draft(self) -> Optional[_SchemeDraft]:
        if 0 <= self._current_index < len(self._drafts):
            return self._drafts[self._current_index]
        return None

    def _core_conflict_text(self, types: Iterable[dict]) -> str:
        """当前方案类型键位与核心功能快捷键的冲突文案（空串=无冲突）。"""
        type_list = _copy_types(types)
        conflicts = shortcut_conflicts(self._core_keybindings, type_list)
        relevant = {
            seq: names
            for seq, names in conflicts.items()
            if any(kind == "问题类型" for kind, _label in names)
        }
        if not relevant:
            return ""
        parts = []
        for seq, names in sorted(relevant.items()):
            who = " ／ ".join(f"{kind}：{label}" for kind, label in names)
            parts.append(f"{seq}（{who}）")
        return "与核心功能快捷键冲突：" + "；".join(parts)

    def _draft_error_text(self, draft: _SchemeDraft) -> str:
        if draft.error:
            return draft.error
        return self._core_conflict_text(draft.types)

    def _refresh_scheme_list(self, select_name: Optional[str] = None) -> None:
        def _sort_key(draft: _SchemeDraft) -> tuple:
            if draft.official:
                try:
                    index = OFFICIAL_SCHEME_NAMES.index(draft.name)
                except ValueError:
                    index = len(OFFICIAL_SCHEME_NAMES)
                return (0, index, draft.name.casefold())
            return (1, 0, draft.name.casefold())

        self._drafts.sort(key=_sort_key)
        self._loading = True
        self.scheme_list.blockSignals(True)
        self.scheme_list.clear()
        target_row = 0
        for index, draft in enumerate(self._drafts):
            error = self._draft_error_text(draft)
            label = draft.name
            if draft.official:
                label = f"内置 · {draft.name}"
            if error:
                label = f"{label}（不可用）"
            item = QListWidgetItem(label)
            item.setToolTip(error if error else (
                "官方方案（只读）" if draft.official else "自建方案"
            ))
            if error:
                item.setForeground(QColor(COLOR_FAIL))
            self.scheme_list.addItem(item)
            if select_name and draft.name == select_name:
                target_row = index
        if self._drafts:
            target_row = max(0, min(target_row, len(self._drafts) - 1))
            self.scheme_list.setCurrentRow(target_row)
        self.scheme_list.blockSignals(False)
        self._loading = False
        if self._drafts:
            self._show_draft(target_row)
        else:
            self._current_index = -1
            self._populate_type_table(None)
            self._update_controls()

    def _on_scheme_changed(self, row: int) -> None:
        if self._loading:
            return
        self._sync_current_draft()
        if row < 0 or row >= len(self._drafts):
            self._current_index = -1
        else:
            self._current_index = row
        self._show_draft(self._current_index)

    def _show_draft(self, row: int) -> None:
        self._current_index = row
        draft = self._current_draft()
        self._populate_type_table(draft)
        self._update_controls()

    def _update_controls(self) -> None:
        draft = self._current_draft()
        has_draft = draft is not None
        custom = bool(has_draft and draft is not None and not draft.official)
        self.btn_new.setEnabled(True)
        self.btn_copy.setEnabled(bool(has_draft and draft and self._usable_for_copy(draft)))
        self.btn_rename.setEnabled(custom)
        self.btn_delete.setEnabled(
            bool(custom and has_draft and draft is not None and self._can_delete(draft))
        )
        self.btn_add_type.setEnabled(custom)
        self.type_table.setEnabled(bool(has_draft))

        if draft is None:
            self.scheme_status_label.setText("没有可用方案")
            return
        if draft.official:
            self.scheme_status_label.setText(
                f"当前选中：{draft.name}　{_OFFICIAL_HINT}"
            )
        else:
            error = self._draft_error_text(draft)
            if error:
                self.scheme_status_label.setText(
                    f"当前选中：{draft.name}　无效方案：{error}（可编辑/删除，不可选用）"
                )
            elif draft.dirty or draft.is_new:
                self.scheme_status_label.setText(
                    f"当前选中：{draft.name}　已修改（点「确定」保存）"
                )
            else:
                self.scheme_status_label.setText(
                    f"当前选中：{draft.name}　自建方案（可编辑）"
                )

    @staticmethod
    def _draft_usable(draft: _SchemeDraft) -> bool:
        return not draft.error and not draft.parse_failed

    def _usable_for_copy(self, draft: _SchemeDraft) -> bool:
        return self._draft_usable(draft) and not self._core_conflict_text(draft.types)

    def _can_delete(self, draft: _SchemeDraft) -> bool:
        if draft.official:
            return False
        # 正在生效的方案拒绝删除
        if draft.name == self._active_name:
            return False
        # 不允许删除最后一个方案
        if len(self._drafts) <= 1:
            return False
        return True

    # -- 类型表 ------------------------------------------------------------

    def _populate_type_table(self, draft: Optional[_SchemeDraft]) -> None:
        self._loading = True
        self.type_table.blockSignals(True)
        try:
            self.type_table.clearContents()
            if draft is None:
                self.type_table.setRowCount(0)
                return
            editable = not draft.official
            rows = list(draft.types)
            # 保证最后一行是「其它」
            if not rows or rows[-1].get("name") != OTHER_TYPE_NAME:
                normalized, _ = normalize_scheme_types(rows)
                rows = normalized
            self.type_table.setRowCount(len(rows))
            for index, item in enumerate(rows):
                name = str(item.get("name", ""))
                key = str(item.get("key", ""))
                is_other = name == OTHER_TYPE_NAME
                name_item = QTableWidgetItem(name)
                if is_other:
                    name_item.setFlags(
                        name_item.flags() & ~Qt.ItemFlag.ItemIsEditable
                    )
                    name_item.setForeground(QColor(COLOR_TEXT_DIM))
                    name_item.setToolTip("「其它」固定在最后一行：不可改名/删除/移动")
                if not editable:
                    name_item.setFlags(
                        name_item.flags() & ~Qt.ItemFlag.ItemIsEditable
                    )
                self.type_table.setItem(index, 0, name_item)

                cell = _ShortcutCell(key)
                cell.edit.setEnabled(editable)
                cell.clear_btn.setEnabled(editable)
                cell.edit.keySequenceChanged.connect(
                    lambda _seq, self=self: self._mark_current_dirty()
                )
                self.type_table.setCellWidget(index, 1, cell)

                ops = QWidget()
                ops_layout = QHBoxLayout(ops)
                ops_layout.setContentsMargins(2, 1, 2, 1)
                ops_layout.setSpacing(3)
                up_btn = QPushButton("↑")
                up_btn.setFixedWidth(30)
                up_btn.setToolTip("上移")
                up_btn.clicked.connect(lambda _checked=False, i=index: self._move_row(i, -1))
                down_btn = QPushButton("↓")
                down_btn.setFixedWidth(30)
                down_btn.setToolTip("下移")
                down_btn.clicked.connect(lambda _checked=False, i=index: self._move_row(i, 1))
                del_btn = QPushButton("删除")
                del_btn.setFixedWidth(48)
                del_btn.setToolTip("删除该类型")
                del_btn.clicked.connect(lambda _checked=False, i=index: self._delete_row(i))
                if not editable or is_other:
                    up_btn.setEnabled(False)
                    down_btn.setEnabled(False)
                    del_btn.setEnabled(False)
                else:
                    if index <= 0:
                        up_btn.setEnabled(False)
                    if index >= len(rows) - 2:
                        down_btn.setEnabled(False)
                ops_layout.addWidget(up_btn)
                ops_layout.addWidget(down_btn)
                ops_layout.addWidget(del_btn)
                self.type_table.setCellWidget(index, 2, ops)
        finally:
            self.type_table.blockSignals(False)
            self._loading = False

    def _sync_current_draft(self) -> None:
        """把当前类型表内容收回当前草稿（不改变 dirty 标记）。"""
        draft = self._current_draft()
        if draft is None:
            return
        types: list[dict[str, str]] = []
        for row in range(self.type_table.rowCount()):
            name_item = self.type_table.item(row, 0)
            name = name_item.text().strip() if name_item is not None else ""
            cell = self.type_table.cellWidget(row, 1)
            key = cell.sequence() if isinstance(cell, _ShortcutCell) else ""
            types.append({"name": name, "key": key})
        draft.types = types

    def _mark_current_dirty(self) -> None:
        if self._loading:
            return
        draft = self._current_draft()
        if draft is None or draft.official:
            return
        self._sync_current_draft()
        draft.dirty = True
        draft.error = ""
        draft.parse_failed = False
        self._update_controls()

    def _on_type_item_changed(self, _item: QTableWidgetItem) -> None:
        if self._loading:
            return
        self._mark_current_dirty()

    def _on_add_type(self) -> None:
        draft = self._current_draft()
        if draft is None or draft.official:
            return
        self._sync_current_draft()
        types = list(draft.types)
        if types and types[-1].get("name") == OTHER_TYPE_NAME:
            insert_at = len(types) - 1
        else:
            insert_at = len(types)
        types.insert(insert_at, {"name": "新类型", "key": ""})
        draft.types = types
        draft.dirty = True
        draft.error = ""
        draft.parse_failed = False
        self._populate_type_table(draft)
        self._update_controls()
        self.type_error_label.setVisible(False)
        self.type_table.setCurrentCell(insert_at, 0)
        self.type_table.editItem(self.type_table.item(insert_at, 0))

    def _move_row(self, row: int, delta: int) -> None:
        draft = self._current_draft()
        if draft is None or draft.official:
            return
        self._sync_current_draft()
        types = list(draft.types)
        target = row + delta
        if not (0 <= row < len(types) and 0 <= target < len(types)):
            return
        # 「其它」不可移动；其他行也不能越过「其它」
        if types[row].get("name") == OTHER_TYPE_NAME:
            return
        if types[target].get("name") == OTHER_TYPE_NAME:
            return
        types[row], types[target] = types[target], types[row]
        draft.types = types
        draft.dirty = True
        draft.error = ""
        draft.parse_failed = False
        self._populate_type_table(draft)
        self.type_table.setCurrentCell(target, 0)
        self._update_controls()

    def _delete_row(self, row: int) -> None:
        draft = self._current_draft()
        if draft is None or draft.official:
            return
        self._sync_current_draft()
        types = list(draft.types)
        if not (0 <= row < len(types)):
            return
        if types[row].get("name") == OTHER_TYPE_NAME:
            return
        del types[row]
        draft.types = types
        draft.dirty = True
        draft.error = ""
        draft.parse_failed = False
        self._populate_type_table(draft)
        self._update_controls()

    # -- 方案级操作 --------------------------------------------------------

    def _staged_existing_names(self, exclude_draft: Optional[_SchemeDraft] = None) -> list[str]:
        return [
            draft.name
            for draft in self._drafts
            if draft is not exclude_draft
        ]

    def _ask_name(self, title: str, initial: str, existing: Iterable[str]) -> str:
        dialog = SchemeNameDialog(title, initial, existing, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return ""
        return dialog.value()

    def _on_new_scheme(self) -> None:
        name = self._ask_name(
            "新建方案", "", self._staged_existing_names()
        )
        if not name:
            return
        self._sync_current_draft()
        draft = _SchemeDraft(
            original_name=None,
            name=name,
            official=False,
            types=[{"name": OTHER_TYPE_NAME, "key": ""}],
            dirty=True,
            created=True,
        )
        self._drafts.append(draft)
        self._refresh_scheme_list(select_name=name)

    def _on_copy_scheme(self) -> None:
        draft = self._current_draft()
        if draft is None:
            return
        if not self._usable_for_copy(draft):
            QMessageBox.warning(
                self, "复制方案", "无效或与核心快捷键冲突的方案不能复制，请先修正或选择其他方案。"
            )
            return
        self._sync_current_draft()
        name = self._ask_name(
            "复制方案 / 另存为", "", self._staged_existing_names()
        )
        if not name:
            return
        new_draft = _SchemeDraft(
            original_name=None,
            name=name,
            official=False,
            types=_copy_types(draft.types),
            dirty=True,
            created=True,
        )
        self._drafts.append(new_draft)
        self._refresh_scheme_list(select_name=name)

    def _on_rename_scheme(self) -> None:
        draft = self._current_draft()
        if draft is None or draft.official:
            return
        self._sync_current_draft()
        old_name = draft.name
        existing = self._staged_existing_names(exclude_draft=draft)
        name = self._ask_name("重命名方案", old_name, existing)
        if not name or name == old_name:
            return
        draft.name = name
        draft.dirty = True
        draft.error = ""
        draft.parse_failed = False
        # 重命名期间按“已改名”的方案名判断删除保护
        if self._active_name == old_name:
            self._active_name = name
        self._refresh_scheme_list(select_name=name)

    def _on_delete_scheme(self) -> None:
        draft = self._current_draft()
        if draft is None or not self._can_delete(draft):
            if draft is not None and draft.name == self._active_name:
                QMessageBox.information(self, "删除方案", "正在使用的方案不能删除。")
            elif draft is not None and draft.official:
                QMessageBox.information(self, "删除方案", "官方方案只读，不能删除。")
            else:
                QMessageBox.information(self, "删除方案", "至少需要保留一个方案。")
            return
        answer = QMessageBox.question(
            self,
            "删除方案",
            f"确定删除方案「{draft.name}」吗？\n删除后不可恢复。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        if draft.original_name is not None:
            self._deleted_originals.append(draft.original_name)
        self._refresh_scheme_list_after_delete(draft)

    def _refresh_scheme_list_after_delete(self, draft: _SchemeDraft) -> None:
        current = self._current_index
        self._drafts = [d for d in self._drafts if d is not draft]
        next_name = self._drafts[min(current, len(self._drafts) - 1)].name if self._drafts else None
        self._current_index = -1
        self._refresh_scheme_list(select_name=next_name)

    def _on_restore_official(self) -> None:
        answer = QMessageBox.question(
            self,
            "恢复内置方案",
            "将用内置副本覆盖两套官方方案（问题大类 / 常见问题）。\n"
            "自建方案不受影响；点「取消」则本次不恢复。\n\n确定继续吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._restore_official_pending = True
        self.restore_note.setText(
            "已标记：点「确定」时覆盖恢复两套官方方案；点「取消」不恢复。"
        )
        self.restore_note.setVisible(True)

    # -- 校验与提交 --------------------------------------------------------

    def _validate_for_commit(self) -> list[tuple[_SchemeDraft, list[dict[str, str]]]]:
        """校验所有需要保存的草稿（不写盘）；返回需要保存的列表。"""
        self._sync_current_draft()
        to_save: list[tuple[_SchemeDraft, list[dict[str, str]]]] = []
        # 名称判重（忽略大小写）：以提交后的草稿集合为准
        for index, draft in enumerate(self._drafts):
            if draft.official:
                continue
            others = [
                other.name for other in self._drafts if other is not draft
            ]
            # 同时把其他现有方案的“旧名字”也视为占用：避免在同一弹窗里
            # 链式重命名/新建同名方案导致提交时中间冲突（如 A→B 同时新建 A）。
            for other in self._drafts:
                if other is draft or other.is_new:
                    continue
                if other.original_name and other.original_name not in others:
                    others.append(other.original_name)
            needs_save = (
                draft.is_new
                or draft.original_name != draft.name
                or draft.dirty
                or draft.needs_writeback
            )
            if not needs_save:
                continue
            name_error = validate_custom_scheme_name(draft.name, others)
            if name_error:
                raise SchemeValidationError(f"方案「{draft.name}」：{name_error}")
            normalized, _ = normalize_scheme_types(draft.types)
            type_errors = validate_scheme_types(normalized)
            if type_errors:
                raise SchemeValidationError(
                    f"方案「{draft.name}」：{join_errors(type_errors)}"
                )
            conflict = self._core_conflict_text(normalized)
            if conflict:
                raise SchemeValidationError(f"方案「{draft.name}」：{conflict}")
            to_save.append((draft, normalized))
        return to_save

    def _rename_draft(self, draft: _SchemeDraft, normalized: list[dict[str, str]]) -> bool:
        old_name = draft.original_name
        assert old_name is not None
        commit = self._commit_active_name if draft.name == self._active_name else None
        try:
            if not self._store.rename_scheme(old_name, draft.name, normalized, commit_name=commit):
                self.type_error_label.setText(
                    f"当前方案仍为「{old_name}」。请点「确定」重试改名。"
                    "其他已保存的方案不受影响。"
                )
                self.type_error_label.show()
                return False
        except SchemeCleanupError as exc:
            QMessageBox.warning(self, "方案已改名", str(exc))
        for original, current in self.rename_map.items():
            if current == old_name:
                self.rename_map[original] = draft.name
        self.rename_map[old_name] = draft.name
        return True

    def accept(self) -> None:
        try:
            to_save = self._validate_for_commit()
        except SchemeValidationError as exc:
            QMessageBox.warning(self, "方案校验失败", str(exc))
            self.type_error_label.setText(str(exc))
            self.type_error_label.setVisible(True)
            return

        try:
            # 先删除（允许之后用同名新建/重命名）
            for old_name in self._deleted_originals:
                if self._store.get(old_name) is not None:
                    self._store.delete_scheme(old_name)
                self.deleted_names.update(
                    original for original, current in self.rename_map.items() if current == old_name
                )
            self.deleted_names.update(self._deleted_originals)
            self._deleted_originals.clear()
            # 官方恢复
            if self._restore_official_pending:
                self._store.restore_official()
                self._restore_official_pending = False
                self.restore_note.hide()
                self.changed = True
            # 当前方案改名放在最后，设置保存失败时其余文件仍按原规则立即生效。
            to_save.sort(key=lambda item: item[0].name == self._active_name)
            for draft, normalized in to_save:
                if draft.is_new:
                    self._store.create_scheme(draft.name, normalized)
                elif draft.original_name != draft.name:
                    if not self._rename_draft(draft, normalized):
                        return
                else:
                    self._store.update_scheme(draft.name, normalized)
                # 失败后可在原弹窗重试，避免重复新建、重命名已写入的方案。
                draft.original_name = draft.name
                draft.dirty = draft.needs_writeback = False
                self.changed = True
        except (SchemeValidationError, SchemeWriteError) as exc:
            QMessageBox.warning(self, "保存方案失败", str(exc))
            try:
                self._store.refresh()
            except Exception:
                # 刷新只用于同步已落盘的部分，保留当前草稿供用户重试。
                logging.getLogger(__name__).exception("保存方案失败（%s）后刷新方案列表也失败", exc)
            return

        self.active_name_after = self._active_name
        super().accept()

    def reject(self) -> None:
        # 取消：不写任何文件；清掉暂存的恢复标记
        self._restore_official_pending = False
        super().reject()


def _button_column(items: list[tuple[str, object]]) -> list[QPushButton]:
    buttons: list[QPushButton] = []
    for text, slot in items:
        button = QPushButton(text)
        button.clicked.connect(slot)
        buttons.append(button)
    return buttons
