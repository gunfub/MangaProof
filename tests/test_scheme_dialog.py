# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""方案管理弹窗 / 设置页方案入口 / 核心快捷键保留键的界面回归。"""

from __future__ import annotations

import json
import os
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).parent.parent))

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QKeySequence
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton

from mangaproof.config.issue_schemes import (
    OFFICIAL_SCHEMES,
    IssueSchemeStore,
    SchemeWriteError,
)
from mangaproof.config.settings import (
    DEFAULT_KEYBINDINGS,
    Settings,
)
from mangaproof.ui.scheme_dialog import SchemeManagerDialog, SchemeNameDialog
from mangaproof.ui.settings_dialog import KeybindingsDialog, SettingsDialog, SettingsRow
from mangaproof.ui.theme import COLOR_FAIL, COLOR_TEXT_DIM
from tests.settings_ui import binding_editor


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def _store(tmp_path: Path) -> IssueSchemeStore:
    return IssueSchemeStore(tmp_path / "issue_schemes")


def _manager(
    store: IssueSchemeStore,
    active: str = "常见问题",
    selected: str = "常见问题",
    core: dict | None = None,
) -> SchemeManagerDialog:
    return SchemeManagerDialog(
        store,
        active_name=active,
        selected_name=selected,
        core_keybindings=dict(core if core is not None else DEFAULT_KEYBINDINGS),
    )


def _select(mgr: SchemeManagerDialog, name: str, qapp) -> None:
    for idx in range(mgr.scheme_list.count()):
        item = mgr.scheme_list.item(idx)
        if item.text() in (name, f"内置 · {name}"):
            mgr.scheme_list.setCurrentItem(item)
            qapp.processEvents()
            return
    raise AssertionError(f"方案不存在：{name}")


def _visible_types(mgr: SchemeManagerDialog) -> list[dict[str, str]]:
    table = mgr.type_table
    return [
        {"name": table.item(row, 0).text(), "key": table.cellWidget(row, 1).sequence()}
        for row in range(table.rowCount())
    ]


@contextmanager
def _answer_name(name: str):
    with patch.object(
        SchemeNameDialog, "exec",
        return_value=SchemeNameDialog.DialogCode.Accepted,
    ), patch.object(SchemeNameDialog, "value", return_value=name):
        yield


def test_scheme_name_dialog_validation(qapp):
    dlg = SchemeNameDialog("新建方案", "CON", [])
    try:
        dlg.show()
        qapp.processEvents()
        dlg.accept()
        assert dlg.result() != SchemeNameDialog.DialogCode.Accepted
        assert dlg.error_label.isVisible() is True
        assert "保留" in dlg.error_label.text()
        dlg.name_edit.setText("问题大类")
        dlg.accept()
        assert dlg.result() != SchemeNameDialog.DialogCode.Accepted
        assert "官方" in dlg.error_label.text()
        dlg.name_edit.setText("新方案")
        dlg.accept()
        assert dlg.result() == SchemeNameDialog.DialogCode.Accepted
        assert dlg.value() == "新方案"
    finally:
        dlg.deleteLater()


def test_official_readonly_and_copy(tmp_path: Path, qapp):
    store = _store(tmp_path)
    mgr = _manager(store, selected="问题大类")
    try:
        mgr.show()
        qapp.processEvents()
        assert mgr.scheme_list.currentItem().text() == "内置 · 问题大类"
        assert mgr.btn_rename.isEnabled() is False
        assert mgr.btn_delete.isEnabled() is False
        assert mgr.btn_add_type.isEnabled() is False
        assert mgr.btn_copy.isEnabled() is True
        assert mgr.type_table.rowCount() == 4
        # 名称全部只读；快捷键控件全部禁用（官方只读）
        for row in range(mgr.type_table.rowCount()):
            item = mgr.type_table.item(row, 0)
            assert not (item.flags() & Qt.ItemFlag.ItemIsEditable)
            cell = mgr.type_table.cellWidget(row, 1)
            assert cell.edit.isEnabled() is False
            assert cell.clear_btn.isEnabled() is False
        # 官方方案列表显示「内置」
        assert "内置" in mgr.scheme_list.item(0).text()

        with _answer_name("复制官方"):
            mgr.btn_copy.click()
        qapp.processEvents()
        assert mgr.scheme_list.currentItem().text() == "复制官方"
        assert mgr.btn_rename.isEnabled() and mgr.btn_add_type.isEnabled()
        assert _visible_types(mgr) == OFFICIAL_SCHEMES["问题大类"]
        mgr.accept()
        assert mgr.result() == SchemeManagerDialog.DialogCode.Accepted
        assert (tmp_path / "issue_schemes" / "复制官方.json").is_file()
        copy = store.get("复制官方")
        assert copy is not None and copy.usable and not copy.official
        assert copy.types == OFFICIAL_SCHEMES["问题大类"]
        assert mgr.rename_map == {}
        assert mgr.changed is True
    finally:
        mgr.deleteLater()


def test_write_and_refresh_failure_keeps_draft_for_retry(tmp_path, qapp, caplog):
    store = _store(tmp_path)
    mgr = _manager(store)
    try:
        mgr.show()
        with _answer_name("新方案"):
            mgr.btn_new.click()
        mgr.btn_add_type.click()
        mgr.type_table.item(0, 0).setText("保留的修改")
        draft = _visible_types(mgr)

        with (
            patch.object(store, "create_scheme", side_effect=SchemeWriteError("磁盘已满")),
            patch.object(store, "refresh", side_effect=OSError("目录不可读")),
            patch.object(QMessageBox, "warning") as warn,
        ):
            mgr.accept()

        warn.assert_called_once_with(mgr, "保存方案失败", "磁盘已满")
        assert "磁盘已满" in caplog.text and "目录不可读" in caplog.text
        assert mgr.isVisible() and _visible_types(mgr) == draft
        assert store.get("新方案") is None
        mgr.accept()
        assert mgr.result() == SchemeManagerDialog.DialogCode.Accepted
        assert store.get("新方案").types == draft
    finally:
        mgr.deleteLater()


def test_other_locked_clear_button_move_and_accept(tmp_path: Path, qapp):
    store = _store(tmp_path)
    store.create_scheme(
        "我的方案",
        [
            {"name": "居中", "key": "7"},
            {"name": "字体", "key": "8"},
            {"name": "其它", "key": ""},
        ],
    )
    mgr = _manager(store, selected="我的方案")
    try:
        mgr.show()
        qapp.processEvents()
        assert mgr.scheme_list.currentItem().text() == "我的方案"
        other_item = mgr.type_table.item(2, 0)
        assert other_item.text() == "其它"
        assert not (other_item.flags() & Qt.ItemFlag.ItemIsEditable)
        assert other_item.foreground().color() == QColor(COLOR_TEXT_DIM)
        other_cell = mgr.type_table.cellWidget(2, 1)
        assert other_cell.edit.isEnabled() is True
        assert other_cell.clear_btn.isEnabled() is True
        # 最后一行的删除/移动按钮禁用
        ops = mgr.type_table.cellWidget(2, 2)
        for btn in ops.findChildren(QPushButton):
            assert btn.isEnabled() is False

        # 清空「其它」快捷键：按钮可清空
        other_cell.edit.setKeySequence(QKeySequence("Ctrl+Q"))
        qapp.processEvents()
        assert "已修改" in mgr.scheme_status_label.text()
        other_cell.clear_btn.click()
        qapp.processEvents()
        assert other_cell.sequence() == ""
        # 新增类型只能插在「其它」前
        mgr.btn_add_type.click()
        qapp.processEvents()
        assert [t["name"] for t in _visible_types(mgr)][-2:] == ["新类型", "其它"]
        # 修改类型名
        mgr.type_table.item(2, 0).setText("改过的类型")
        qapp.processEvents()
        assert [t["name"] for t in _visible_types(mgr)] == [
            "居中", "字体", "改过的类型", "其它",
        ]
        # 上移「改过的类型」
        ops = mgr.type_table.cellWidget(2, 2)
        up_btn, = (b for b in ops.findChildren(QPushButton) if b.toolTip() == "上移")
        up_btn.click()
        qapp.processEvents()
        assert [t["name"] for t in _visible_types(mgr)] == [
            "居中", "改过的类型", "字体", "其它",
        ]
        mgr.accept()
        assert mgr.result() == SchemeManagerDialog.DialogCode.Accepted
        saved = json.loads(
            (tmp_path / "issue_schemes" / "我的方案.json").read_text(encoding="utf-8")
        )
        assert [t["name"] for t in saved["types"]] == [
            "居中", "改过的类型", "字体", "其它",
        ]
        assert saved["types"][-1]["key"] == ""
    finally:
        mgr.deleteLater()


def test_new_scheme_initial_other_and_cancel_does_not_write(tmp_path: Path, qapp):
    store = _store(tmp_path)
    mgr = _manager(store)
    try:
        mgr.show()
        qapp.processEvents()
        with _answer_name("新方案"):
            mgr.btn_new.click()
        qapp.processEvents()
        assert mgr.scheme_list.currentItem().text() == "新方案"
        assert _visible_types(mgr) == [{"name": "其它", "key": ""}]
        # 取消：不写文件
        mgr.reject()
        assert mgr.result() != SchemeManagerDialog.DialogCode.Accepted
        assert not (tmp_path / "issue_schemes" / "新方案.json").exists()

        mgr2 = _manager(store)
        mgr2.show()
        qapp.processEvents()
        with _answer_name("新方案"):
            mgr2.btn_new.click()
        mgr2.accept()
        assert mgr2.result() == SchemeManagerDialog.DialogCode.Accepted
        raw = json.loads(
            (tmp_path / "issue_schemes" / "新方案.json").read_text(encoding="utf-8")
        )
        assert raw["types"] == [{"name": "其它", "key": ""}]
        assert store.get("新方案").usable
    finally:
        mgr.deleteLater()


def test_delete_rules_and_restore_official(tmp_path: Path, qapp):
    store = _store(tmp_path)
    store.create_scheme("自建A", [{"name": "其它", "key": ""}])
    store.create_scheme("自建B", [{"name": "其它", "key": ""}])
    # 自建删除（非当前生效）
    mgr = _manager(store, active="常见问题", selected="自建A")
    try:
        mgr.show()
        qapp.processEvents()
        _select(mgr, "自建A", qapp)
        assert mgr.btn_delete.isEnabled() is True
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            mgr.btn_delete.click()
        qapp.processEvents()
        mgr.accept()
        assert mgr.result() == SchemeManagerDialog.DialogCode.Accepted
        assert not (tmp_path / "issue_schemes" / "自建A.json").exists()
        assert mgr.deleted_names == {"自建A"}
    finally:
        mgr.deleteLater()

    # 当前生效的自建方案不能删除
    mgr2 = _manager(store, active="自建B", selected="自建B")
    try:
        mgr2.show()
        qapp.processEvents()
        _select(mgr2, "自建B", qapp)
        assert mgr2.btn_delete.isEnabled() is False
        with patch.object(QMessageBox, "information") as info:
            # 按钮已禁用，模拟仍有点击信号送达，验证二次保护。
            mgr2.btn_delete.clicked.emit()
            assert info.called
            assert "正在使用" in info.call_args.args[2]
    finally:
        mgr2.deleteLater()

    # 官方只读不可删除
    mgr3 = _manager(store)
    try:
        mgr3.show()
        qapp.processEvents()
        _select(mgr3, "问题大类", qapp)
        assert mgr3.btn_delete.isEnabled() is False
    finally:
        mgr3.deleteLater()

    # 恢复内置方案：仅在确定时覆盖两套官方
    changed = {
        "schema_version": 1,
        "types": [{"name": "外部改的", "key": "9"}, {"name": "其它", "key": ""}],
    }
    for name in ("问题大类", "常见问题"):
        (tmp_path / "issue_schemes" / f"{name}.json").write_text(
            json.dumps(changed, ensure_ascii=False), encoding="utf-8"
        )
    store.refresh()
    mgr4 = _manager(store)
    try:
        mgr4.show()
        qapp.processEvents()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            mgr4.btn_restore.click()
        assert mgr4.restore_note.isVisible() and "已标记" in mgr4.restore_note.text()
        assert "外部改的" in (tmp_path / "issue_schemes" / "问题大类.json").read_text(encoding="utf-8")
        # 取消不恢复
        mgr4.reject()
        assert "外部改的" in (tmp_path / "issue_schemes" / "问题大类.json").read_text(encoding="utf-8")

        mgr5 = _manager(store)
        mgr5.show()
        qapp.processEvents()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            mgr5.btn_restore.click()
        mgr5.accept()
        assert mgr5.result() == SchemeManagerDialog.DialogCode.Accepted
        assert store.get("问题大类").types == OFFICIAL_SCHEMES["问题大类"]
        assert store.get("常见问题").types == OFFICIAL_SCHEMES["常见问题"]
        assert store.get("自建B").usable
    finally:
        mgr4.deleteLater()


def test_invalid_custom_scheme_red_and_editable(tmp_path: Path, qapp):
    store = _store(tmp_path)
    bad = tmp_path / "issue_schemes" / "坏方案.json"
    bad.write_text("{ not json", encoding="utf-8")
    store.refresh()
    mgr = _manager(store, selected="坏方案")
    try:
        mgr.show()
        qapp.processEvents()
        item = mgr.scheme_list.currentItem()
        assert "坏方案" in item.text() and "不可用" in item.text()
        assert item.foreground().color() == QColor(COLOR_FAIL)
        assert mgr.btn_delete.isEnabled() is True
        assert mgr.btn_copy.isEnabled() is False
        assert mgr.btn_rename.isEnabled() is True
        assert mgr.btn_add_type.isEnabled() is True
        # JSON 解析失败：编辑界面和新建一样只有「其它」
        assert mgr.type_table.rowCount() == 1
        assert mgr.type_table.item(0, 0).text() == "其它"
        # 通过校验后保存 → 恢复为可用方案
        mgr.btn_add_type.click()
        qapp.processEvents()
        mgr.type_table.item(0, 0).setText("居中")
        qapp.processEvents()
        mgr.accept()
        assert mgr.result() == SchemeManagerDialog.DialogCode.Accepted
        rec = store.get("坏方案")
        assert rec is not None and rec.usable
        assert [t["name"] for t in rec.types] == ["居中", "其它"]
    finally:
        mgr.deleteLater()


def test_validation_failure_blocks_save_and_core_conflict(tmp_path: Path, qapp):
    store = _store(tmp_path)
    store.create_scheme("冲突方案", [{"name": "居中", "key": "R"}, {"name": "其它", "key": ""}])
    mgr = _manager(store, selected="冲突方案")
    try:
        mgr.show()
        qapp.processEvents()
        # 冲突在列表中红色显示
        item = mgr.scheme_list.currentItem()
        assert "冲突方案" in item.text() and "不可用" in item.text()
        assert "核心功能快捷键冲突" in item.toolTip()
        assert mgr.btn_copy.isEnabled() is False
        # 修改（删除类型名/快捷键冲突）后校验不通过不能保存
        cell = mgr.type_table.cellWidget(0, 1)
        cell.edit.setKeySequence(QKeySequence("R"))
        qapp.processEvents()
        # 把冲突键改成 7，仍然 dirty，保存通过
        cell.edit.setKeySequence(QKeySequence("7"))
        qapp.processEvents()
        # 先把类型名改空触发校验失败
        mgr.type_table.item(0, 0).setText("")
        qapp.processEvents()
        with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Ok) as warn:
            mgr.accept()
            assert warn.called
        assert mgr.result() != SchemeManagerDialog.DialogCode.Accepted
        # 修复后保存
        mgr.type_table.item(0, 0).setText("居中")
        qapp.processEvents()
        mgr.accept()
        assert mgr.result() == SchemeManagerDialog.DialogCode.Accepted
        assert store.get("冲突方案").types[0]["key"] == "7"
    finally:
        mgr.deleteLater()


def test_settings_page_rows_and_scheme_switch(tmp_path: Path, qapp):
    store = _store(tmp_path)
    settings = Settings()
    dlg = SettingsDialog(settings, store)
    try:
        dlg.show()
        qapp.processEvents()
        # 精确文案
        texts = [row.label.text() for row in dlg.shortcuts.findChildren(SettingsRow)]
        assert "核心功能快捷键：" in texts
        assert "问题类型快捷键方案选择：" in texts
        assert "问题类型快捷键方案管理：" in texts
        assert dlg.shortcuts.kb_button.text() == "设置快捷键…"
        assert dlg.shortcuts.scheme_manage_btn.text() == "管理方案…"
        # 官方方案固定在前
        assert [dlg.shortcuts.scheme_combo.itemData(i) for i in range(dlg.shortcuts.scheme_combo.count())] == [
            "问题大类", "常见问题",
        ]
        # 切换并 apply
        dlg.shortcuts.scheme_combo.setCurrentIndex(dlg.shortcuts.scheme_combo.findData("问题大类"))
        out = Settings()
        dlg.apply_to(out)
        assert out.issue_scheme == "问题大类"
    finally:
        dlg.deleteLater()


def test_main_reset_restores_official_on_ok_not_cancel(tmp_path: Path, qapp):
    store = _store(tmp_path)
    changed = {
        "schema_version": 1,
        "types": [{"name": "外部改的", "key": "9"}, {"name": "其它", "key": ""}],
    }
    for name in ("问题大类", "常见问题"):
        (tmp_path / "issue_schemes" / f"{name}.json").write_text(
            json.dumps(changed, ensure_ascii=False), encoding="utf-8"
        )
    store.refresh()
    store.create_scheme("自建", [{"name": "其它", "key": ""}])

    # 取消：不恢复、不改当前方案
    settings = Settings(issue_scheme="自建")
    dlg = SettingsDialog(settings, store)
    try:
        dlg.show()
        qapp.processEvents()
        dlg.reset_btn.click()
        assert dlg.shortcuts.scheme_combo.currentData() == "常见问题"
        dlg.reject()
        assert "外部改的" in (tmp_path / "issue_schemes" / "问题大类.json").read_text(encoding="utf-8")
    finally:
        dlg.deleteLater()

    # 确定：覆盖两套官方、保留自建、当前方案回默认
    settings2 = Settings(issue_scheme="自建")
    dlg2 = SettingsDialog(settings2, store)
    try:
        dlg2.show()
        qapp.processEvents()
        dlg2.reset_btn.click()
        dlg2.accept()
        assert dlg2.result() == SettingsDialog.DialogCode.Accepted
        dlg2.apply_to(settings2)
        assert settings2.issue_scheme == "常见问题"
        assert store.get("问题大类").types == OFFICIAL_SCHEMES["问题大类"]
        assert store.get("常见问题").types == OFFICIAL_SCHEMES["常见问题"]
        assert store.get("自建").usable
    finally:
        dlg2.deleteLater()


def test_settings_accept_rejects_core_scheme_conflict(tmp_path: Path, qapp):
    store = _store(tmp_path)
    store.create_scheme("冲突方案", [{"name": "居中", "key": "R"}, {"name": "其它", "key": ""}])
    settings = Settings()
    dlg = SettingsDialog(settings, store)
    try:
        dlg.show()
        qapp.processEvents()
        dlg.shortcuts.scheme_combo.setCurrentIndex(dlg.shortcuts.scheme_combo.findData("冲突方案"))
        with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Ok) as warn:
            dlg.accept()
            assert warn.called
        assert dlg.result() != SettingsDialog.DialogCode.Accepted
    finally:
        dlg.deleteLater()


def test_settings_accept_rechecks_scheme_file_at_confirm(tmp_path: Path, qapp):
    """Q26c：确定时目标方案文件已失效 → 拒绝切换/不关闭，提示失效。"""
    store = _store(tmp_path)
    store.create_scheme("临时方案", [{"name": "其它", "key": ""}])
    settings = Settings(issue_scheme="常见问题")
    dlg = SettingsDialog(settings, store)
    try:
        dlg.show()
        qapp.processEvents()
        dlg.shortcuts.scheme_combo.setCurrentIndex(dlg.shortcuts.scheme_combo.findData("临时方案"))
        # 对话框打开期间外部把方案文件改坏
        (tmp_path / "issue_schemes" / "临时方案.json").write_text(
            "{ broken", encoding="utf-8"
        )
        with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Ok) as warn:
            dlg.accept()
            assert warn.called
        assert dlg.result() != SettingsDialog.DialogCode.Accepted
        assert dlg.shortcuts.scheme_combo.currentData() == "常见问题"
    finally:
        dlg.deleteLater()


def test_settings_manager_rename_active_syncs_and_persists(tmp_path: Path, qapp):
    """重命名当前生效方案：立即同步 settings.issue_scheme 并持久化 + 下拉跟随。"""
    store = _store(tmp_path)
    store.create_scheme("自建", [{"name": "居中", "key": "7"}, {"name": "其它", "key": ""}])
    settings = Settings(issue_scheme="自建")
    persisted: list[str] = []
    dlg = SettingsDialog(
        settings, store, persist_settings=lambda: persisted.append(settings.issue_scheme)
    )
    try:
        dlg.show()
        qapp.processEvents()
        assert dlg.shortcuts.scheme_combo.currentData() == "自建"

        def fake_exec(mgr):
            with _answer_name("新名字"):
                mgr.btn_rename.click()
            mgr.accept()
            return mgr.result()

        with patch.object(SchemeManagerDialog, "exec", fake_exec):
            dlg.shortcuts.scheme_manage_btn.click()
        assert settings.issue_scheme == "新名字"
        assert persisted == ["新名字"]
        assert dlg.shortcuts.scheme_combo.currentData() == "新名字"
        assert dlg.shortcuts.scheme_combo.findData("自建") < 0
        assert (tmp_path / "issue_schemes" / "新名字.json").is_file()
        assert not (tmp_path / "issue_schemes" / "自建.json").exists()
    finally:
        dlg.deleteLater()


def test_active_rename_honors_failed_legacy_save(tmp_path: Path, qapp):
    store = _store(tmp_path)
    store.create_scheme("自建", [{"name": "其它", "key": ""}])
    settings = Settings(issue_scheme="自建")
    dlg = SettingsDialog(settings, store, persist_settings=lambda: False)

    def rename(mgr):
        with _answer_name("新名字"):
            mgr.btn_rename.click()
        mgr.accept()
        mgr.reject()
        return mgr.result()

    try:
        with patch.object(SchemeManagerDialog, "exec", rename):
            dlg.shortcuts.scheme_manage_btn.click()
        assert settings.issue_scheme == dlg.shortcuts.scheme_combo.currentData() == "自建"
        assert store.path_for("自建").is_file()
        assert not store.path_for("新名字").exists()
    finally:
        dlg.deleteLater()


def test_settings_manager_rename_selected_non_active_keeps_active(tmp_path: Path, qapp):
    store = _store(tmp_path)
    store.create_scheme("自建", [{"name": "其它", "key": ""}])
    settings = Settings(issue_scheme="常见问题")
    persisted: list[str] = []
    dlg = SettingsDialog(
        settings, store, persist_settings=lambda: persisted.append(settings.issue_scheme)
    )
    try:
        dlg.show()
        qapp.processEvents()
        dlg.shortcuts.scheme_combo.setCurrentIndex(dlg.shortcuts.scheme_combo.findData("自建"))

        def fake_exec(mgr):
            with _answer_name("改名的自建"):
                mgr.btn_rename.click()
            mgr.accept()
            return mgr.result()

        with patch.object(SchemeManagerDialog, "exec", fake_exec):
            dlg.shortcuts.scheme_manage_btn.click()
        assert settings.issue_scheme == "常见问题"
        assert persisted == []
        assert dlg.shortcuts.scheme_combo.currentData() == "改名的自建"
    finally:
        dlg.deleteLater()


def test_settings_manager_delete_selected_non_active_falls_back_to_active(tmp_path: Path, qapp):
    store = _store(tmp_path)
    store.create_scheme("要删的", [{"name": "其它", "key": ""}])
    settings = Settings(issue_scheme="常见问题")
    dlg = SettingsDialog(settings, store)
    try:
        dlg.show()
        qapp.processEvents()
        dlg.shortcuts.scheme_combo.setCurrentIndex(dlg.shortcuts.scheme_combo.findData("要删的"))

        def fake_exec(mgr):
            with patch.object(
                QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes
            ):
                mgr.btn_delete.click()
            mgr.accept()
            return mgr.result()

        with patch.object(SchemeManagerDialog, "exec", fake_exec):
            dlg.shortcuts.scheme_manage_btn.click()
        assert dlg.shortcuts.scheme_combo.currentData() == "常见问题"
        assert not (tmp_path / "issue_schemes" / "要删的.json").exists()
    finally:
        dlg.deleteLater()


def test_keybindings_dialog_reserved_and_scheme_conflict(qapp):
    from mangaproof.config.settings import Settings

    kb = KeybindingsDialog(Settings(), [{"name": "居中", "key": "1"}])
    try:
        kb.show()
        qapp.processEvents()
        # 默认核心键位无冲突
        assert kb.conflicts() == {}
        assert kb.reserved() == {}
        # 核心键设为 1（保留键 + 与方案冲突）→ 禁止保存
        binding_editor(kb, "红框模式").setKeySequence(QKeySequence("1"))
        qapp.processEvents()
        assert kb.reserved() == {"1": ["红框模式"]}
        with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Ok) as warn:
            kb.accept()
            assert warn.called
        assert kb.result() != KeybindingsDialog.DialogCode.Accepted
        # 改回默认后可保存
        binding_editor(kb, "红框模式").setKeySequence(QKeySequence("R"))
        qapp.processEvents()
        kb.accept()
        assert kb.result() == KeybindingsDialog.DialogCode.Accepted
    finally:
        kb.deleteLater()
