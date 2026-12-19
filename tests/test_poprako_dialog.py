# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""Poprako 同步对话框单测（需求 §10；设计文档 §13）。

离屏 Qt、**全程不联网**，隔离系统凭据库，
客户端换成"一碰就报错"的假对象——只有显式注入数据的方法才被调用。

钉住四类东西：

1. 结构：侧栏五项顺序、窗口尺寸、基线/行距（版式是本文件自带的，必须自己守）；
2. 门禁：未登录 / 已发布 / 非 REVIEWER / 未映射且含问题 → 上传禁用且 tooltip 说明；
3. 映射表：每行一个下拉框、同一页被选两次时旧的自动解除、滚轮不改值；
4. 收尾：关闭窗口把绑定写回任务并发信号（主窗口据此落盘）。
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from copy import copy
from dataclasses import replace
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, Qt
from PySide6.QtTest import QTest
from PySide6.QtGui import QWheelEvent
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDialog, QFileDialog, QFrame, QLabel, QLineEdit, QListWidget,
    QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QStackedWidget, QTableWidget,
)

import mangaproof.ui.poprako_dialog as dialog_module
from mangaproof.config.settings import SettingsManager
from mangaproof.poprako import credentials
from mangaproof.poprako.binding import PoprakoBinding
from mangaproof.poprako.errors import PoprakoAuthError, PoprakoForbiddenError, PoprakoNetworkError
from mangaproof.poprako.last_choice import LastChoice, LastChoiceStore
from mangaproof.poprako.models import (
    Assignment, AuthSession, Chapter, Comic, ImportResult, Membership, PageArtwork,
    Rect, RemoteIssue, User, Workset,
)
from mangaproof.review.issue import Issue
from mangaproof.review.persistence import load_task, save_task
from mangaproof.review.state import FileRecord, TaskState
from mangaproof.ui.poprako_comics import SCORE_ROLE, SPANS_ROLE, percent_text
from mangaproof.ui.poprako_dialog import (
    BOTTOM_MARGIN, DEFAULT_DIALOG_SIZE, MINIMUM_DIALOG_SIZE, PoprakoSyncDialog,
)
from mangaproof.ui.poprako_mapping import ISSUE_COLUMN_WIDTH
from mangaproof.ui.poprako_navigation import NAV_WIDTH
from mangaproof.ui.poprako_page import BUTTON_GAP, GUTTER, ROW_SPACING
from mangaproof.ui.poprako_upload import PREVIEW_LIMIT
from mangaproof.ui.poprako_worker import CallWorker, ComicsLoadWorker, RequestWorker, UploadWorker
from mangaproof.ui.theme import COLOR_FAIL, COLOR_WARN
from mangaproof.ui.widgets import ToggleSwitch
from tests.poprako_ui import start_and_wait


class _NoNetworkClient:
    """任何网络方法被调用都直接失败——测试里不该发请求。"""

    def __init__(self, base_url: str = "", proxy: str = ""):
        self.base_url = base_url
        self.proxy = proxy
        self.token = ""

    def close(self) -> None:      # 生命周期方法，不是网络调用
        return None

    def __getattr__(self, name: str):
        if name.startswith("__"):
            raise AttributeError(name)
        raise AssertionError(f"测试不应发起网络调用：{name}")


@pytest.fixture
def qapp():
    app = QApplication.instance() or QApplication([])
    existing = set(app.topLevelWidgets())
    yield app
    for dialog in app.topLevelWidgets():
        if isinstance(dialog, PoprakoSyncDialog) and dialog not in existing:
            dialog.deleteLater()
            app.sendPostedEvents(dialog, QEvent.Type.DeferredDelete)
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


pytestmark = pytest.mark.usefixtures("no_keyring")


# ---------------------------------------------------------------- 构造工具


def make_issue(file: str, no: int, *, rect=(0.0, 0.0, 0.0, 0.0)) -> Issue:
    return Issue(
        file=file, layer_id="0.1", layer_name="对白图层", type="文字位置错误",
        comment="向左移动", rect=rect, issue_no=no,
    )


def make_task(*files: str, issues=()) -> TaskState:
    task = TaskState(task_name="Ch01", task_type="folder")
    task.files = [FileRecord(rel, Path(rel).name, 1024) for rel in files]
    task.issues = list(issues)
    return task


def make_chapter(stages: int = 0, subtitle: str = "初次见面") -> Chapter:
    return Chapter(id="ch_1", comic_id="co_1", index=11, subtitle=subtitle,
                   page_count=2, stages=stages)


def make_artwork(pid: str, index: int, raw: str | None = None) -> PageArtwork:
    return PageArtwork(id=pid, index=index, raw_ident=raw or f"{index + 1:03d}.psd",
                       image_uploaded=True, ext="png")


def open_dialog(tmp_path: Path, task: TaskState, client=None, factory=None,
                last_store=None) -> PoprakoSyncDialog:
    """``client`` 传实例时复用；要验证"重建客户端"就传 ``factory``。"""
    manager = SettingsManager(tmp_path / "settings.json")
    manager.save()
    if factory is not None:
        make = factory
    elif client is not None:
        make = lambda base, proxy: client
    else:
        make = lambda base, proxy: _NoNetworkClient(base, proxy)
    dialog = PoprakoSyncDialog(
        task, tmp_path, manager.settings, client_factory=make,
        last_store=last_store or LastChoiceStore(tmp_path / "poprako_last.json"),
        commit_settings=manager.save,
    )
    return dialog


def button(dialog, text):
    return next(b for b in dialog.findChildren(QPushButton) if b.text() == text)


def field(dialog, label, kind=QLabel):
    row = next(
        item for item in dialog.findChildren(QLabel, "settingsRowLabel") if item.text() == label
    )
    return next(w for w in row.parentWidget().findChildren(kind) if w is not row)


def status(dialog):
    # 过长的状态在界面右侧省略，悬浮提示保留完整文案。
    return dialog.findChild(QLabel, "syncStatus").toolTip()


def workflow(dialog, row):
    dialog.findChild(QListWidget, "syncNavGroup").setCurrentRow(row)


def nav_titles(dialog):
    titles = []
    for name in ("syncNav", "syncNavGroup"):
        nav = dialog.findChild(QListWidget, name)
        titles.extend(nav.item(i).text() for i in range(nav.count()))
    return titles


def select(dialog, *values):
    for value in values:
        combo = next(c for c in dialog.findChildren(QComboBox) if c.findData(value) >= 0)
        assert combo.isEnabled()
        assert combo.currentData() is None
        combo.setCurrentIndex(combo.findData(value))


# ---------------------------------------------------------------- 结构


def test_sidebar_has_five_pages_in_pipeline_order(qapp, tmp_path):
    """代理独立成页（2026-10-20 需求方），位置紧跟账号之后。"""
    dialog = open_dialog(tmp_path, make_task("001.psd"))
    try:
        titles = nav_titles(dialog)
        assert titles == ["账号", "代理", "目标章节", "页面映射", "预览与上传"]
        assert dialog.findChild(QStackedWidget).count() == 5
        stack = dialog.findChild(QStackedWidget)
        assert [stack.widget(i).findChild(QLabel, "syncPageTitle").text()
                for i in range(stack.count())] == titles
    finally:
        dialog.done(0)


def test_window_geometry_matches_settings_spec(qapp, tmp_path):
    dialog = open_dialog(tmp_path, make_task("001.psd"))
    try:
        assert (dialog.width(), dialog.height()) == DEFAULT_DIALOG_SIZE
        assert (dialog.minimumWidth(), dialog.minimumHeight()) == MINIMUM_DIALOG_SIZE
        margins = dialog.layout().contentsMargins()
        # 2026-10-21：底部留白收窄到 16（= 侧栏底到状态行的间距），状态文字才居中
        assert (margins.left(), margins.top(), margins.right(), margins.bottom()) == (
            GUTTER, GUTTER, GUTTER, BOTTOM_MARGIN,
        )
        assert dialog.layout().spacing() == BOTTOM_MARGIN
        assert dialog.findChild(QFrame, "syncNavFrame").width() == NAV_WIDTH
        _show(dialog, qapp)
        rows = _visible_rows(dialog)
        assert len(rows) == 6
        assert rows[1].y() - rows[0].geometry().bottom() - 1 == ROW_SPACING
    finally:
        dialog.done(0)


def test_window_ratio_matches_main_window(qapp, tmp_path):
    """默认尺寸与主界面同比例（主窗口 1440×900 = 1.6 → 1088×680）。"""
    dialog = open_dialog(tmp_path, make_task("001.psd"))
    try:
        width, height = DEFAULT_DIALOG_SIZE
        assert width * 5 == height * 8, "默认尺寸必须是 1.6（宽:高 = 8:5）"
        assert width * 900 == height * 1440, "与主窗口 1440×900 同比例"
        assert width > 860 and height > 560, "比旧尺寸（860×560）更高更大"
        min_width, min_height = MINIMUM_DIALOG_SIZE
        assert min_width * 900 == min_height * 1440, "最小尺寸保持同一比例"
    finally:
        dialog.done(0)


def test_row_label_greys_out_together_with_control(sync_dialog):
    dialog = sync_dialog()
    workflow(dialog, 0)
    label = next(w for w in dialog.findChildren(QLabel, "settingsRowLabel") if w.text() == "项目集")
    combo = field(dialog, "项目集", QComboBox)
    assert not combo.isEnabled() and not label.isEnabled()
    select(dialog, "t_1")
    assert combo.isEnabled() and label.isEnabled()


def test_account_page_password_is_masked(qapp, tmp_path):
    dialog = open_dialog(tmp_path, make_task("001.psd"))
    try:
        assert field(dialog, "密码", QLineEdit).echoMode() == QLineEdit.EchoMode.Password
    finally:
        dialog.done(0)


# ---------------------------------------------------------------- 门禁


def test_upload_disabled_before_login(qapp, tmp_path):
    dialog = open_dialog(tmp_path, make_task("001.psd"))
    try:
        assert button(dialog, "上传").isEnabled() is False
        assert "登录" in button(dialog, "上传").toolTip()
    finally:
        dialog.done(0)


def test_published_chapter_blocks_upload(mapping_dialog):
    dialog = mapping_dialog(make_task("001.psd"), _FakeClient(stages=2 << 10))
    workflow(dialog, 0)
    assert not button(dialog, "上传").isEnabled()
    assert "已发布" in button(dialog, "上传").toolTip()
    assert any("已发布" in w.text() and w.isVisible() for w in dialog.findChildren(QLabel))


def test_missing_reviewer_role_blocks_upload(mapping_dialog):
    client = _FakeClient(roles=4)
    client.assignments = None   # 未读到分工时，以团队角色预检
    dialog = mapping_dialog(make_task("001.psd"), client)
    assert not button(dialog, "上传").isEnabled()
    assert "监修" in button(dialog, "上传").toolTip()
    assert field(dialog, "账号角色").text() == "校对"
    assert field(dialog, "项目角色").text() == "—"


def test_role_rows_show_account_and_project_roles(sync_dialog):
    client = _FakeClient(roles=32 | 128, assignment_roles=4)
    dialog = sync_dialog(client=client)
    workflow(dialog, 0)
    select(dialog, "t_1", "w_1", "co_1", "ch_1")
    assert field(dialog, "账号角色").text() == "监修 / 管理员"
    assert field(dialog, "项目角色").text() == "—"
    button(dialog, "加载章节信息").click()
    assert field(dialog, "项目角色").text() == "校对（不可导入）"


def test_join_reviewer_button_enable_matrix(sync_dialog):
    client = _FakeClient(assignment_roles=None)
    dialog = sync_dialog(client=client)
    workflow(dialog, 0)
    select(dialog, "t_1", "w_1", "co_1", "ch_1")
    join = button(dialog, "加入监修分工")
    assert not join.isEnabled() and "加载章节信息" in join.toolTip()
    button(dialog, "加载章节信息").click()
    assert join.isEnabled()
    assert field(dialog, "项目角色").text() == "无（未参与）"
    client.assignments = [Assignment("as_1", "ch_1", "u_1", 32)]
    button(dialog, "加载章节信息").click()
    assert not join.isEnabled() and "已经是" in join.toolTip()


@pytest.mark.parametrize("roles, enabled", [(4, False), (128, True)])
def test_join_reviewer_requires_account_role_but_admin_is_enough(mapping_dialog, roles, enabled):
    dialog = mapping_dialog(make_task("001.psd"), _FakeClient(roles=roles, assignment_roles=None))
    join = button(dialog, "加入监修分工")
    assert join.isEnabled() is enabled
    if not enabled:
        assert "账号" in join.toolTip()


def test_join_reviewer_calls_api_and_updates_gate(mapping_dialog):
    client = _FakeClient(assignment_roles=None)
    dialog = mapping_dialog(make_task("001.psd"), client)
    workflow(dialog, 0)
    assert not button(dialog, "上传").isEnabled()
    client.calls.clear()
    button(dialog, "加入监修分工").click()
    assert client.calls == [("join", "ch_1", 32)], "加入成功后不应再请求分工"
    assert field(dialog, "项目角色").text() == "监修（可导入）"
    assert "已加入" in status(dialog)
    assert button(dialog, "上传").isEnabled()


@pytest.mark.parametrize("team, assignment, allowed", [(32, 4, False), (4, 32, True)])
def test_upload_gate_uses_chapter_assignment_not_team_role(mapping_dialog, team, assignment, allowed):
    client = _FakeClient(roles=team, assignment_roles=assignment)
    dialog = mapping_dialog(make_task("001.psd"), client)
    assert button(dialog, "上传").isEnabled() is allowed
    if not allowed:
        assert "加入监修分工" in button(dialog, "上传").toolTip()


@pytest.fixture
def confirm_upload(monkeypatch):
    seen = []

    def confirm(box):
        seen.append((box.text(), box.informativeText()))
        box.checkBox().setChecked(True)
        button(box, "上传").click()

    monkeypatch.setattr(QMessageBox, "exec", confirm)
    return seen


@pytest.mark.parametrize("action", ["取消", "上传"])
def test_upload_requires_checkbox_and_confirmation(mapping_dialog, monkeypatch, action):
    client = _FakeClient()
    task = make_task("001.psd")
    dialog = mapping_dialog(task, client)
    workflow(dialog, 2)
    monkeypatch.setattr(QMessageBox, "exec", lambda box: button(box, action).click())
    button(dialog, "上传").click()
    assert not client.uploads
    if action == "上传":
        assert "勾选" in status(dialog)
    assert dialog.close()
    assert not PoprakoBinding.from_task(task).last_upload_at


def test_confirmation_does_not_authorize_replaced_preview(mapping_dialog, monkeypatch):
    client = _FakeClient()
    dialog = mapping_dialog(make_task("001.psd", "002.psd"), client)
    workflow(dialog, 2)

    def change_mapping(box):
        dialog.findChild(QTableWidget).cellWidget(0, 2).setCurrentIndex(0)
        box.checkBox().setChecked(True)
        button(box, "上传").click()

    monkeypatch.setattr(QMessageBox, "exec", change_mapping)
    button(dialog, "上传").click()
    assert not client.uploads
    assert button(dialog, "上传").isEnabled()


def test_upload_progress_reaches_100_and_resets(mapping_dialog, confirm_upload):
    task = make_task("001.psd", "002.psd")
    dialog = mapping_dialog(task)
    nav = dialog.findChild(QListWidget, "syncNavGroup")
    nav.setCurrentRow(2)
    progress = dialog.findChild(QProgressBar)
    seen = []
    progress.valueChanged.connect(lambda value: seen.append((value, progress.maximum())))
    button(dialog, "上传").click()
    assert make_chapter().label in confirm_upload[0][0]
    assert "写入：2 页 · 0 条问题" in confirm_upload[0][1]
    assert (1, 2) in seen
    assert progress.value() == 100
    assert progress.text() == "100%"
    nav.setCurrentRow(1)
    dialog.findChild(QTableWidget).cellWidget(1, 2).setCurrentIndex(0)
    assert progress.value() == 0
    assert not task.integrations
    assert dialog.close()
    binding = PoprakoBinding.from_task(task)
    assert binding.last_upload_at
    assert (binding.last_page_count, binding.last_issue_count) == (2, 0)
    assert binding.pages == {"001.psd": "pa_1"}


def test_readback_mismatch_preserves_last_verified_upload(mapping_dialog, confirm_upload):
    task = make_task("001.psd", issues=[make_issue("001.psd", 1)])
    task.integrations = {"poprako": {"last_upload_at": "2026-12-18", "last_issue_count": 7}}
    dialog = mapping_dialog(task)
    dialog.findChild(QListWidget, "syncNavGroup").setCurrentRow(2)
    button(dialog, "上传").click()
    assert "不一致" in status(dialog)
    assert dialog.close()
    binding = PoprakoBinding.from_task(task)
    assert (binding.last_upload_at, binding.last_issue_count) == ("2026-12-18", 7)


@pytest.mark.parametrize("phase", ["running", "queued", "partial"])
def test_late_readback_cannot_modify_closed_dialog_or_binding(
    mapping_dialog, confirm_upload, qapp, monkeypatch, phase,
):
    client = _FakeClient()
    task = make_task("001.psd")
    dialog = mapping_dialog(task, client)
    workflow(dialog, 2)
    started, resume = threading.Event(), threading.Event()
    threads, closed, changes = [], [], []

    def readback(chapter):
        threads.append(threading.current_thread())
        started.set()
        assert resume.wait(3)
        if phase == "partial":
            raise PoprakoNetworkError()
        return []

    monkeypatch.setattr(UploadWorker, "start", RequestWorker.start)
    client.issues = readback
    client.close = lambda: closed.append(1)
    dialog.binding_changed.connect(lambda: changes.append(1))
    button(dialog, "上传").click()
    try:
        assert started.wait(1)
        if phase == "queued":
            resume.set()
            threads[0].join(2)
            assert not threads[0].is_alive()
        assert dialog.close()
        assert changes == [1] and not closed
        progress = dialog.findChild(QProgressBar)
        before = status(dialog), progress.value()
    finally:
        resume.set()
        threads[0].join(2)
        assert not threads[0].is_alive()
        qapp.processEvents()
    assert closed == [1] and changes == [1]
    assert before == (status(dialog), progress.value())
    assert not PoprakoBinding.from_task(task).last_upload_at


@pytest.mark.parametrize("alias", [
    "https://api.poprako.com/api/v1",
    "https://API.poprako.com:443/wrong/../api/./v1///",
    "https://api.poprako.com/api/v1/.",
])
def test_reopened_dialog_waits_for_old_import(
    mapping_dialog, confirm_upload, qapp, monkeypatch, tmp_path, alias,
):
    started, resume = threading.Event(), threading.Event()
    calls, threads = [], []
    task = make_task("001.psd")
    old_client = _FakeClient()
    old = mapping_dialog(task, old_client)
    workflow(old, 2)

    def slow_import(chapter_id, payload):
        calls.append(chapter_id)
        threads.append(threading.current_thread())
        started.set()
        assert resume.wait(4)
        return ImportResult(1, 0)

    old_client.import_issues = slow_import
    old_client.calls.clear()
    with monkeypatch.context() as patch:
        patch.setattr(UploadWorker, "start", RequestWorker.start)
        button(old, "上传").click()
    try:
        assert started.wait(1)
        assert old.close()
        manager = SettingsManager(tmp_path / "settings.json")
        manager.settings.poprako.base_url = alias
        assert manager.save()
        new_client = _FakeClient()
        current = mapping_dialog(task, new_client)
        workflow(current, 2)
        button(current, "上传").click()
        assert not new_client.uploads
        assert "上传" in button(current, "上传").toolTip()
    finally:
        resume.set()
        threads[0].join(2)
        assert not threads[0].is_alive()
        qapp.processEvents()
    assert old_client.calls == [] and calls == ["ch_1"]
    workflow(current, 0)
    button(current, "加载章节信息").click()
    workflow(current, 2)
    button(current, "上传").click()
    assert len(new_client.uploads) == 1


def test_changing_target_does_not_write_orphaned_pages(mapping_dialog):
    task = make_task("001.psd", "002.psd")
    previous = {"chapter_id": "old", "pages": {"001.psd": "old_page"}, "future": 1}
    task.integrations = {"poprako": dict(previous)}
    dialog = mapping_dialog(task)
    dialog.findChild(QListWidget, "syncNavGroup").setCurrentRow(0)
    workset = next(c for c in dialog.findChildren(QComboBox) if c.currentData() == "w_1")
    workset.setCurrentIndex(0)
    assert not dialog.findChild(QTableWidget).rowCount()
    assert dialog.close()
    assert task.integrations == {"poprako": previous}


@pytest.mark.parametrize("level", ["t_1", "w_1"])
def test_changing_parent_clears_saved_child_choices(mapping_dialog, tmp_path, level):
    dialog = mapping_dialog(make_task("001.psd"))
    dialog.findChild(QListWidget, "syncNavGroup").setCurrentRow(0)
    combo = next(c for c in dialog.findChildren(QComboBox) if c.currentData() == level)
    combo.setCurrentIndex(0)
    saved = LastChoiceStore(tmp_path / "last.json").load()
    assert saved.team_id == ("t_1" if level == "w_1" else "")
    assert not saved.workset_id and not saved.comic_id


@pytest.mark.parametrize("phase, value, maximum, notice, color", [
    ("readback", 1, 2, "已导入，但回读校验失败", COLOR_WARN),
    ("import", 0, 100, "无法连接", COLOR_FAIL),
])
def test_upload_failure_progress_and_retry(
    mapping_dialog, confirm_upload, phase, value, maximum, notice, color,
):
    client = _FakeClient()
    task = make_task("001.psd", "002.psd")
    dialog = mapping_dialog(task, client)
    workflow(dialog, 2)
    client.failure = phase
    button(dialog, "上传").click()
    progress = dialog.findChild(QProgressBar)
    assert (progress.value(), progress.maximum()) == (value, maximum)
    assert notice in status(dialog)
    assert color in dialog.findChild(QLabel, "syncStatus").styleSheet()
    assert button(dialog, "上传").isEnabled()
    assert not task.integrations
    client.failure = None
    button(dialog, "上传").click()
    assert progress.text() == "100%"
    assert "已同步" in status(dialog)


def test_unmapped_page_with_issues_blocks_upload(mapping_dialog):
    task = make_task("001.psd", "002.psd",
                     issues=[make_issue("001.psd", 1), make_issue("002.psd", 2)])
    dialog = mapping_dialog(task)
    dialog.findChild(QTableWidget).cellWidget(1, 2).setCurrentIndex(0)
    assert not button(dialog, "上传").isEnabled()
    assert "002.psd" in button(dialog, "上传").toolTip()
    assert any("未映射且含问题" in w.toolTip() for w in dialog.findChildren(QLabel))


def test_ready_dialog_enables_upload(mapping_dialog):
    dialog = mapping_dialog(make_task("001.psd", "002.psd", issues=[make_issue("001.psd", 1)]))
    assert button(dialog, "上传").isEnabled()
    assert field(dialog, "写入").text() == "2 页 · 1 条问题"


# ---------------------------------------------------------------- 映射表


def test_mapping_table_lists_every_file_with_combo(mapping_dialog):
    dialog = mapping_dialog(make_task("001.psd", "002.psd"))
    table = dialog.findChild(QTableWidget)
    assert table.rowCount() == 2
    for i, name in enumerate(("001.psd", "002.psd")):
        assert table.item(i, 0).text() == name
        assert isinstance(table.cellWidget(i, 2), QComboBox)
        assert table.cellWidget(i, 2).currentData() == f"pa_{i + 1}"


def test_choosing_same_page_twice_clears_previous_row(mapping_dialog):
    task = make_task("001.psd", "002.psd")
    dialog = mapping_dialog(task)
    table = dialog.findChild(QTableWidget)
    combo = table.cellWidget(0, 2)
    combo.setCurrentIndex(combo.findData("pa_2"))
    assert table.cellWidget(1, 2).currentData() is None
    assert dialog.close()
    assert PoprakoBinding.from_task(task).pages == {"001.psd": "pa_2"}


def test_choosing_sync_disabled_removes_mapping(mapping_dialog):
    task = make_task("001.psd", "002.psd")
    dialog = mapping_dialog(task)
    dialog.findChild(QTableWidget).cellWidget(0, 2).setCurrentIndex(0)
    assert dialog.close()
    assert PoprakoBinding.from_task(task).pages == {"002.psd": "pa_2"}


def test_mapping_combo_ignores_wheel(mapping_dialog):
    dialog = mapping_dialog(make_task("001.psd", "002.psd"))
    combo = dialog.findChild(QTableWidget).cellWidget(0, 2)
    before = combo.currentIndex()
    point = QPointF(10.0, 10.0)
    event = QWheelEvent(
        point, point, QPoint(0, 0), QPoint(0, -120),
        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase, False,
    )
    QApplication.sendEvent(combo, event)
    assert combo.currentIndex() == before, "滚轮不得改动映射"


def test_mapping_toolbar_rebuilds_preview_and_gates(mapping_dialog):
    dialog = mapping_dialog(make_task("002.psd", "001.psd"))
    table = dialog.findChild(QTableWidget)
    button(dialog, "清空映射").click()
    assert not button(dialog, "上传").isEnabled()
    assert not button(dialog, "清空映射").isEnabled()
    assert json.loads(dialog.findChild(QPlainTextEdit).toPlainText()) == {"pages": []}
    button(dialog, "按顺序对齐").click()
    assert table.cellWidget(0, 2).currentData() == "pa_1"
    assert button(dialog, "上传").isEnabled()
    button(dialog, "自动匹配").click()
    assert table.cellWidget(0, 2).currentData() == "pa_2"


# ---------------------------------------------------------------- 预览 / 导出


@pytest.mark.parametrize("preserve", [True, False])
def test_preserve_toggle_changes_payload(mapping_dialog, confirm_upload, preserve):
    client = _FakeClient()
    client.remote = [
        RemoteIssue("r1", "pa_2", 0, "文字位置", None, Rect(0.1, 0.1, 0.2, 0.2), "旧")
    ]
    dialog = mapping_dialog(make_task("001.psd", "002.psd"), client)
    dialog.findChild(QTableWidget).cellWidget(1, 2).setCurrentIndex(0)
    workflow(dialog, 2)
    toggle = field(dialog, "未映射的远端页保留现有问题", ToggleSwitch)
    assert toggle.isChecked() and field(dialog, "保留").text().startswith("1 页")
    toggle.setChecked(preserve)
    assert field(dialog, "保留").text().startswith("1 页" if preserve else "0 页")
    assert field(dialog, "清空").text().startswith("0 页" if preserve else "1 页")
    preview = json.loads(dialog.findChild(QPlainTextEdit).toPlainText())
    assert len(preview["pages"]) == (2 if preserve else 1)
    if not preserve:
        client.remote = []
    button(dialog, "上传").click()
    assert client.uploads == [("ch_1", preview)]
    assert ("保留：1 页" if preserve else "清空：1 页") in confirm_upload[0][1]
    assert "已同步" in status(dialog)


def test_export_writes_full_json(mapping_dialog, tmp_path, monkeypatch):
    dialog = mapping_dialog(make_task("001.psd"))
    workflow(dialog, 2)
    out = tmp_path / "export.json"
    monkeypatch.setattr(
        QFileDialog, "getSaveFileName",
        staticmethod(lambda *args, **kwargs: (str(out), "")),
    )
    button(dialog, "导出 JSON…").click()
    assert out.read_text(encoding="utf-8") == dialog.findChild(QPlainTextEdit).toPlainText()
    assert json.loads(out.read_text(encoding="utf-8")) == {
        "pages": [{"page_artwork_id": "pa_1", "issues": []}]
    }
    assert "已导出" in status(dialog)


def test_preview_is_truncated_but_full_json_kept(mapping_dialog, tmp_path, monkeypatch, qapp):
    issue = make_issue("001.psd", 1)
    issue.comment = "文" * (PREVIEW_LIMIT + 500)
    dialog = mapping_dialog(make_task("001.psd", issues=[issue]))
    workflow(dialog, 2)
    text = dialog.findChild(QPlainTextEdit).toPlainText()
    assert "预览已截断" in text and PREVIEW_LIMIT > 1000
    out = tmp_path / "large.json"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **kw: (str(out), ""))
    button(dialog, "导出 JSON…").click()
    full = out.read_text(encoding="utf-8")
    assert text.startswith(full[:PREVIEW_LIMIT])
    assert json.loads(full)["pages"][0]["issues"][0]["note"] == issue.comment
    button(dialog, "复制").click()
    assert qapp.clipboard().text() == full
    qapp.clipboard().clear()


# ---------------------------------------------------------------- 收尾


@pytest.mark.parametrize("count, expected_count", [("2", 2), ("异常", 0)])
def test_closing_writes_binding_and_emits_signal(mapping_dialog, tmp_path, count, expected_count):
    task = make_task("001.psd", "002.psd")
    task.integrations = {
        "poprako": {
            "chapter_id": "ch_1", "pages": {"001.psd": "pa_2"},
            "last_upload_at": "2026-12-18", "last_page_count": count, "last_issue_count": 5,
            "future": {"nested": [1, 2]},
        },
        "other": {"id": "keep"},
    }
    dialog = mapping_dialog(task)
    path = tmp_path / "progress.json"
    emitted: list[int] = []

    def save():
        save_task(task, path)
        emitted.append(1)

    dialog.binding_changed.connect(save)
    table = dialog.findChild(QTableWidget)
    assert table.cellWidget(0, 2).currentData() == "pa_2"
    second = table.cellWidget(1, 2)
    assert second.currentData() is None
    second.setCurrentIndex(second.findData("pa_1"))
    assert not path.exists()
    assert dialog.close()

    assert emitted == [1]
    assert load_task(path).integrations == {
        "poprako": {
            "team_id": "t_1", "workset_id": "w_1", "comic_id": "co_1",
            "chapter_id": "ch_1", "chapter_label": make_chapter().label,
            "pages": {"001.psd": "pa_2", "002.psd": "pa_1"},
            "last_upload_at": "2026-12-18", "last_page_count": expected_count,
            "last_issue_count": 5, "future": {"nested": [1, 2]},
        },
        "other": {"id": "keep"},
    }


def test_closing_without_chapter_does_not_write_integrations(qapp, tmp_path):
    task = make_task("001.psd")
    dialog = open_dialog(tmp_path, task)
    dialog.done(0)
    assert "poprako" not in task.integrations


def test_closing_without_chapter_leaves_previous_binding_intact(qapp, tmp_path):
    previous = {"last_upload_at": "2026-12-18", "last_issue_count": ["bad"], "future": 1}
    task = make_task("001.psd")
    task.integrations = {"poprako": dict(previous)}
    dialog = open_dialog(tmp_path, task)
    emitted = []
    dialog.binding_changed.connect(lambda: emitted.append(1))
    try:
        assert "上次同步 2026-12-18" in dialog.findChild(QLabel, "syncStatus").text()
    finally:
        dialog.reject()
    assert emitted == []
    assert task.integrations == {"poprako": previous}


def test_settings_dirty_emits_commit_signal(qapp, tmp_path):
    manager = SettingsManager(tmp_path / "settings.json")
    dialog = PoprakoSyncDialog(
        make_task("001.psd"), tmp_path, manager.settings, client_factory=_NoNetworkClient,
        last_store=LastChoiceStore(tmp_path / "last.json"), commit_settings=manager.save,
    )
    emitted = []
    dialog.settings_committed.connect(lambda: emitted.append(1))
    field(dialog, "保持登录", ToggleSwitch).setChecked(False)
    assert not emitted
    dialog.done(0)
    assert emitted == [1]
    assert not SettingsManager(tmp_path / "settings.json").settings.poprako.keep_signed_in


def test_json_preview_text_matches_payload(mapping_dialog, confirm_upload):
    client = _FakeClient()
    dialog = mapping_dialog(make_task("001.psd", "002.psd"), client)
    workflow(dialog, 2)
    payload = json.loads(dialog.findChild(QPlainTextEdit).toPlainText())
    button(dialog, "上传").click()
    assert client.uploads == [("ch_1", payload)]


# ---------------------------------------------------------------- 端到端（离线）


class _FakeClient(_NoNetworkClient):
    """通过正常的客户端接口注入层级、章节、失败及回读结果。"""

    def __init__(self, *, roles=32, assignment_roles=32, stages=0):
        super().__init__()
        self.calls = []
        self.uploads = []
        self.failure = None
        self.teams = [Membership("t_1", "木叶翻译组", roles)]
        self.workset_rows = [Workset("w_1", "2026 春季", 1)]
        self.comic_rows = [Comic("co_1", "某漫画", "作者", 1, False)]
        self.chapter_rows = [make_chapter(stages)]
        self.remote = []
        self.assignments = [] if assignment_roles is None else [
            Assignment("as_1", "ch_1", "u_1", assignment_roles)
        ]

    def login(self, qid, password):
        self.calls.append("login")
        assert qid and password
        return AuthSession(token="tok-1", user_id="u_1")

    def me(self):
        self.calls.append("me")
        return User(id="u_1", qid="123456", nickname="秋叶声生", is_sadmin=False)

    def my_teams(self):
        self.calls.append("teams")
        if self.failure == "teams":
            raise PoprakoNetworkError()
        return self.teams

    def worksets(self, team_id):
        self.calls.append(("worksets", team_id))
        return self.workset_rows

    def comics(self, workset_id, *, progress=None):
        self.calls.append(("comics", workset_id))
        if progress:
            progress(1, len(self.comic_rows))
        return self.comic_rows

    def chapters(self, comic_id):
        self.calls.append(("chapters", comic_id))
        return self.chapter_rows

    def chapter(self, chapter_id):
        self.calls.append(("chapter", chapter_id))
        return self.chapter_rows[0]

    def page_artworks(self, chapter_id):
        self.calls.append(("pages", chapter_id))
        return [make_artwork("pa_1", 0), make_artwork("pa_2", 1)]

    def issues(self, chapter_id):
        self.calls.append(("issues", chapter_id))
        if self.failure == "readback":
            raise PoprakoNetworkError()
        return self.remote

    def chapter_assignments(self, chapter_id):
        self.calls.append(("assignments", chapter_id))
        return self.assignments

    def join_chapter(self, chapter_id, roles):
        self.calls.append(("join", chapter_id, roles))
        return Assignment("as_1", chapter_id, "u_1", roles)

    def import_issues(self, chapter_id, payload):
        self.uploads.append((chapter_id, payload))
        if self.failure == "import":
            raise PoprakoNetworkError()
        return ImportResult(
            imported_page_count=len(payload["pages"]),
            imported_issue_count=sum(len(page["issues"]) for page in payload["pages"]),
        )


@pytest.fixture
def sync_dialog(qapp, tmp_path, monkeypatch):
    """执行真实工作函数和信号，测试只替换网络与线程调度。"""
    for worker in (CallWorker, UploadWorker, ComicsLoadWorker):
        monkeypatch.setattr(worker, "start", start_and_wait)
    dialogs = []

    def open_sync(task=None, client=None, *, rank=False, cached=True, commit=None):
        monkeypatch.setattr(credentials, "load_token", lambda settings: "tok-1" if cached else "")
        manager = SettingsManager(tmp_path / "settings.json")
        manager.settings.poprako.rank_comics = rank
        manager.save()
        service = client or _FakeClient()
        clients = []

        def factory(base, proxy):
            # 连接有独立令牌，离线服务共享接口数据和调用记录。
            connection = copy(service) if clients else service
            connection.token, connection.base_url, connection.proxy = "", base, proxy
            clients.append(connection)
            return connection

        dialog = PoprakoSyncDialog(
            task or make_task("001.psd"), tmp_path, manager.settings,
            client_factory=factory,
            last_store=LastChoiceStore(tmp_path / "last.json"), commit_settings=commit or manager.save,
        )
        dialogs.append(dialog)
        dialog.show()
        qapp.processEvents()
        return dialog

    yield open_sync
    for dialog in dialogs:
        dialog.reject()
        dialog.deleteLater()
        qapp.sendPostedEvents(dialog, QEvent.Type.DeferredDelete)
    qapp.processEvents()


@pytest.fixture
def mapping_dialog(sync_dialog):
    def open_mapping(task, client=None):
        dialog = sync_dialog(task, client)
        workflow(dialog, 0)
        select(dialog, "t_1", "w_1", "co_1", "ch_1")
        button(dialog, "加载章节信息").click()
        workflow(dialog, 1)
        return dialog

    return open_mapping


def test_login_then_manual_lazy_cascade(sync_dialog, monkeypatch):
    """每选择一级只拉下一层，选完章节仍需用户点击加载。"""
    # 关闭时明确选择明文回退，独立账号测试覆盖真实确认框与取消。
    monkeypatch.setattr(
        QMessageBox, "exec", lambda box: button(box, "明文保存").click(),
    )
    client = _FakeClient()
    task = make_task("001.psd", issues=[make_issue("001.psd", 1)])
    dialog = sync_dialog(task, client, cached=False)
    assert field(dialog, "状态").text() == "未登录"
    field(dialog, "QQ 号", QLineEdit).setText("123456")
    password = field(dialog, "密码", QLineEdit)
    password.setText("p@ss")
    button(dialog, "登录").click()
    assert "秋叶声生" in field(dialog, "状态").text()
    assert not password.text()
    assert client.calls == ["login", "me"]
    workflow(dialog, 0)
    assert client.calls == ["login", "me", "teams"]
    client.calls.clear()
    for value, request in (("t_1", "worksets"), ("w_1", "comics"), ("co_1", "chapters")):
        select(dialog, value)
        assert client.calls == [(request, value)]
        client.calls.clear()
    select(dialog, "ch_1")
    assert client.calls == []
    load = button(dialog, "加载章节信息")
    assert load.isEnabled()
    assert not button(dialog, "上传").isEnabled()
    load.click()
    assert client.calls == [(req, "ch_1") for req in ("chapter", "pages", "issues", "assignments")]
    assert field(dialog, "目标章节").text() == make_chapter().label
    assert dialog.findChild(QTableWidget).cellWidget(0, 2).currentData() == "pa_1"
    assert button(dialog, "上传").isEnabled()
    assert dialog.close()


def test_startup_with_cached_token_only_verifies(sync_dialog):
    client = _FakeClient()
    dialog = sync_dialog(client=client)
    assert client.token == "tok-1"
    assert field(dialog, "状态").text().startswith("已登录 · 秋叶声生")
    assert client.calls == ["me"]
    workflow(dialog, 0)
    assert client.calls == ["me", "teams"]
    assert field(dialog, "团队", QComboBox).itemData(1) == "t_1"
    assert not button(dialog, "加载章节信息").isEnabled()


def expired(*args, **kwargs):
    raise PoprakoAuthError()


@pytest.mark.parametrize("phase", ["import_issues", "issues", "chapter"])
@pytest.mark.parametrize("switch", ["same", "account", "server"])
def test_expired_session_retains_edits_only_for_same_identity(
    mapping_dialog, confirm_upload, monkeypatch, phase, switch,
):
    task = make_task("001.psd", "002.psd")
    client = _FakeClient()
    dialog = mapping_dialog(task, client)
    table = dialog.findChild(QTableWidget)
    table.cellWidget(0, 2).setCurrentIndex(0)
    setattr(client, phase, expired)
    if phase == "chapter":
        workflow(dialog, 0)
        button(dialog, "加载章节信息").click()
    else:
        workflow(dialog, 2)
        button(dialog, "上传").click()
    assert "登录已失效，请重新登录" in status(dialog)
    assert ("已导入" in status(dialog)) == (phase == "issues")
    if phase == "issues":
        progress = dialog.findChild(QProgressBar)
        assert (progress.value(), progress.maximum()) == (1, 2)
    assert field(dialog, "状态").text() == "未登录" and not client.token
    assert not button(dialog, "上传").isEnabled()
    assert not button(dialog, "加入监修分工").isEnabled()
    assert not button(dialog, "加载章节信息").isEnabled()
    dialog.findChild(QListWidget, "syncNav").setCurrentRow(0)
    if switch == "server":
        field(dialog, "服务器地址", QLineEdit).setText("https://other.example.test")
    elif switch == "account":
        client.login = lambda qid, password: AuthSession("tok-2", "u_2")
        client.me = lambda: User("u_2", "222", "第二账号", False)
    monkeypatch.setattr(
        QMessageBox, "exec", lambda box: button(box, "明文保存").click(),
    )
    field(dialog, "QQ 号", QLineEdit).setText("222" if switch == "account" else "123456")
    field(dialog, "密码", QLineEdit).setText("test")
    button(dialog, "登录").click()
    assert field(dialog, "状态").text().startswith("已登录")
    if switch == "same":
        assert field(dialog, "章节", QComboBox).currentData() == "ch_1"
        assert table.rowCount() == 2
        assert not table.cellWidget(0, 2).currentData()
        assert table.cellWidget(1, 2).currentData() == "pa_2"
        assert button(dialog, "上传").isEnabled()
    else:
        assert field(dialog, "团队", QComboBox).currentData() is None
        assert not table.rowCount() and not button(dialog, "上传").isEnabled()
    assert dialog.close()
    assert not PoprakoBinding.from_task(task).last_upload_at


def test_expired_login_can_close_without_losing_manual_mapping(mapping_dialog, confirm_upload):
    task = make_task("001.psd", "002.psd")
    client = _FakeClient()
    dialog = mapping_dialog(task, client)
    dialog.findChild(QTableWidget).cellWidget(0, 2).setCurrentIndex(0)
    client.import_issues = expired
    workflow(dialog, 2)
    button(dialog, "上传").click()
    assert dialog.close()
    binding = PoprakoBinding.from_task(task)
    assert binding.chapter_id == "ch_1"
    assert binding.pages == {"002.psd": "pa_2"}
    assert not binding.last_upload_at


@pytest.mark.parametrize("rank", [True, False])
def test_comic_load_unauthorized_disables_follow_up_requests(sync_dialog, rank):
    client = _FakeClient()
    client.comics = expired
    dialog = sync_dialog(client=client, rank=rank)
    workflow(dialog, 0)
    select(dialog, "t_1", "w_1")
    assert "登录已失效" in status(dialog)
    assert field(dialog, "状态").text() == "未登录"
    assert not client.token


def test_forbidden_upload_keeps_verified_login_and_mapping(mapping_dialog, confirm_upload):
    def forbidden(*args):
        raise PoprakoForbiddenError()

    client = _FakeClient()
    dialog = mapping_dialog(make_task("001.psd"), client)
    client.import_issues = forbidden
    workflow(dialog, 2)
    button(dialog, "上传").click()
    assert "监修" in status(dialog) and client.token
    assert field(dialog, "状态").text().startswith("已登录")
    assert button(dialog, "上传").isEnabled()


@pytest.mark.parametrize("bad_detail", [
    replace(make_chapter(), id=""),
    replace(make_chapter(), id="other"),
    replace(make_chapter(), comic_id="other"),
])
def test_invalid_chapter_response_explains_retry_and_then_restores_mapping(sync_dialog, bad_detail):
    task = make_task("001.psd")
    task.integrations["poprako"] = {"chapter_id": "ch_1", "pages": {"001.psd": "pa_2"}}
    client = _FakeClient()
    dialog = sync_dialog(task, client)
    workflow(dialog, 0)
    select(dialog, "t_1", "w_1", "co_1", "ch_1")
    client.chapter_rows = [bad_detail]
    load = button(dialog, "加载章节信息")
    load.click()
    assert "章节" in status(dialog) and "重试" in status(dialog)
    assert load.isEnabled() and not button(dialog, "上传").isEnabled()
    assert not dialog.findChild(QPlainTextEdit).toPlainText()
    client.chapter_rows = [make_chapter()]
    load.click()
    assert "重试" not in status(dialog)
    assert button(dialog, "上传").isEnabled()
    assert dialog.findChild(QTableWidget).cellWidget(0, 2).currentData() == "pa_2"


@pytest.mark.parametrize("response_id", ["", "ch_1"])
def test_stale_chapter_response_has_no_effect(sync_dialog, monkeypatch, response_id):
    client = _FakeClient()
    dialog = sync_dialog(client=client)
    workflow(dialog, 0)
    select(dialog, "t_1", "w_1", "co_1", "ch_1")
    pending = []
    monkeypatch.setattr(CallWorker, "start", lambda worker: pending.append(worker))
    client.chapter_rows = [replace(make_chapter(), id=response_id)]
    button(dialog, "加载章节信息").click()
    combo = field(dialog, "章节", QComboBox)
    combo.setCurrentIndex(0)
    combo.setCurrentIndex(1)
    start_and_wait(pending.pop())
    assert "重试" not in status(dialog)
    assert "已选择章节" in status(dialog)
    assert button(dialog, "加载章节信息").isEnabled()
    assert not button(dialog, "上传").isEnabled()


def test_relogin_ignores_server_trailing_slashes(mapping_dialog, monkeypatch):
    monkeypatch.setattr(
        QMessageBox, "exec", lambda box: button(box, "明文保存").click(),
    )
    dialog = mapping_dialog(make_task("001.psd", "002.psd"))
    table = dialog.findChild(QTableWidget)
    table.cellWidget(0, 2).setCurrentIndex(0)
    dialog.findChild(QListWidget, "syncNav").setCurrentRow(0)
    server = field(dialog, "服务器地址", QLineEdit)
    base_url = server.text().rstrip("/")
    for url in (base_url + "///", base_url):
        server.setText(url)
        field(dialog, "QQ 号", QLineEdit).setText("123456")
        field(dialog, "密码", QLineEdit).setText("password")
        button(dialog, "登录").click()
        assert not field(dialog, "密码", QLineEdit).text()
        assert table.rowCount() == 2 and table.cellWidget(0, 2).currentData() is None
        assert button(dialog, "上传").isEnabled()


@pytest.mark.parametrize("same_server", [True, False])
def test_relogin_preserves_draft_only_for_same_identity(mapping_dialog, monkeypatch, same_server):
    monkeypatch.setattr(
        QMessageBox, "exec", lambda box: button(box, "明文保存").click(),
    )
    task = make_task("001.psd", "002.psd")
    dialog = mapping_dialog(task)
    table = dialog.findChild(QTableWidget)
    table.cellWidget(0, 2).setCurrentIndex(0)
    dialog.findChild(QListWidget, "syncNav").setCurrentRow(0)
    if not same_server:
        field(dialog, "服务器地址", QLineEdit).setText("https://other.example.test")
    field(dialog, "QQ 号", QLineEdit).setText("123456")
    field(dialog, "密码", QLineEdit).setText("password")
    button(dialog, "登录").click()
    assert not field(dialog, "密码", QLineEdit).text()
    if same_server:
        assert table.rowCount() == 2 and table.cellWidget(0, 2).currentData() is None
        assert button(dialog, "上传").isEnabled()
    else:
        assert not table.rowCount()
        assert field(dialog, "团队", QComboBox).currentData() is None
        assert not dialog.findChild(QPlainTextEdit).toPlainText()
        assert not button(dialog, "上传").isEnabled()


@pytest.mark.parametrize("action", ["logout", "switch", "failed"])
def test_switch_account_resets_only_after_verification(mapping_dialog, monkeypatch, action):
    monkeypatch.setattr(
        QMessageBox, "exec", lambda box: button(box, "明文保存").click(),
    )
    task = make_task("001.psd", "002.psd")
    client = _FakeClient()
    dialog = mapping_dialog(task, client)
    table = dialog.findChild(QTableWidget)
    table.cellWidget(0, 2).setCurrentIndex(0)
    before = dialog.findChild(QPlainTextEdit).toPlainText()
    assert before and button(dialog, "上传").isEnabled()
    dialog.findChild(QListWidget, "syncNav").setCurrentRow(0)
    if action == "logout":
        button(dialog, "退出登录").click()
    else:
        client.login = lambda qid, password: AuthSession("tok-2", "u_2")
        if action == "switch":
            client.me = lambda: User("u_2", "222", "第二账号", False)
            client.teams = [Membership("t_2", "第二团队", 32)]
        field(dialog, "QQ 号", QLineEdit).setText("222")
        field(dialog, "密码", QLineEdit).setText("test")
        button(dialog, "登录").click()
    teams = field(dialog, "团队", QComboBox)
    if action == "failed":
        assert "不一致" in status(dialog)
        assert "秋叶声生" in field(dialog, "状态").text()
        assert teams.currentData() == "t_1" and table.cellWidget(0, 2).currentData() is None
        assert dialog.findChild(QPlainTextEdit).toPlainText() == before
        assert button(dialog, "上传").isEnabled()
        return
    assert not table.rowCount() and not dialog.findChild(QPlainTextEdit).toPlainText()
    for label in ("团队", "项目集", "作品", "章节"):
        combo = field(dialog, label, QComboBox)
        assert combo.count() == 1 and combo.currentData() is None
    for label in ("账号角色", "项目角色", "目标章节"):
        assert field(dialog, label).text() == "—"
    for text in ("加载章节信息", "上传", "复制", "导出 JSON…"):
        assert not button(dialog, text).isEnabled()
    workflow(dialog, 0)
    if action == "switch":
        assert teams.findData("t_1") < 0 and teams.findData("t_2") > 0
    else:
        assert not teams.isEnabled()
    assert dialog.close()
    assert not task.integrations


# ---------------------------------------------------------------- 真实入口


def test_dialog_constructs_real_client_with_malformed_proxy_env(qapp, tmp_path, monkeypatch):
    """回归：真实客户端（非注入的假对象）在代理环境变量损坏时也必须能构造。"""
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1,::1,[::1]")
    monkeypatch.setenv("no_proxy", "localhost,127.0.0.1,::1,[::1]")
    manager = SettingsManager(tmp_path / "settings.json")
    manager.save()

    dialog = PoprakoSyncDialog(make_task("001.psd"), tmp_path, manager.settings)
    try:
        dialog.show()
        qapp.processEvents()
        assert field(dialog, "状态").text() == "未登录"
        assert not button(dialog, "退出登录").isEnabled()
    finally:
        dialog.done(0)


def test_main_window_menu_opens_dialog(qapp, tmp_path, monkeypatch):
    """从主窗口真实入口点一次：菜单能打开对话框（用户报「点不开」的回归）。"""
    from mangaproof.ui.main_window import MainWindow

    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1,::1,[::1]")
    monkeypatch.setenv("no_proxy", "localhost,127.0.0.1,::1,[::1]")
    manager = SettingsManager(tmp_path / "settings.json")
    manager.save()
    window = MainWindow(manager)
    try:
        from tests.task_ui import StubDocument, open_stub

        open_stub(window, StubDocument([]))
        assert window.action_sync_poprako.isEnabled() is True

        opened: dict = {}

        def _fake_exec(self):
            opened["title"] = self.windowTitle()
            opened["nav"] = nav_titles(self)
            return 0

        monkeypatch.setattr(PoprakoSyncDialog, "exec", _fake_exec)
        window.action_sync_poprako.trigger()

        assert opened["nav"] == ["账号", "代理", "目标章节", "页面映射", "预览与上传"]
        assert "监制数据同步" in opened["title"]
    finally:
        window.close()


# ---------------------------------------------------------------- 入口容错


class _RecordingBox:
    """替身 QMessageBox：只记录调用，不弹真窗口。"""

    calls: list[tuple[str, str]] = []

    @classmethod
    def information(cls, _parent, _title, text, *args, **kwargs):   # noqa: D401
        cls.calls.append(("info", str(text)))
        return None

    @classmethod
    def critical(cls, _parent, _title, text, *args, **kwargs):      # noqa: D401
        cls.calls.append(("critical", str(text)))
        return None


def test_menu_handler_opens_dialog_without_task(qapp, tmp_path, monkeypatch):
    """没打开任务也能进对话框（2026-10-20）：只有流程三页置灰。"""
    from mangaproof.ui import main_window as mw_module

    _RecordingBox.calls = []
    monkeypatch.setattr(QMessageBox, "critical", _RecordingBox.critical)
    monkeypatch.setattr(QMessageBox, "information", _RecordingBox.information)
    manager = SettingsManager(tmp_path / "settings.json")
    manager.save()
    window = mw_module.MainWindow(manager)
    try:
        opened: dict = {}

        def _fake_exec(self):
            opened["status"] = status(self)
            opened["nav"] = nav_titles(self)
            workflow_nav = self.findChild(QListWidget, "syncNavGroup")
            opened["disabled"] = [
                workflow_nav.item(i).text() for i in range(workflow_nav.count())
                if not (workflow_nav.item(i).flags() & Qt.ItemFlag.ItemIsEnabled)
            ]
            return 0

        monkeypatch.setattr(PoprakoSyncDialog, "exec", _fake_exec)
        window.action_sync_poprako.trigger()

        assert "未打开任务" in opened["status"]
        assert opened["nav"] == ["账号", "代理", "目标章节", "页面映射", "预览与上传"]
        assert opened["disabled"] == ["目标章节", "页面映射", "预览与上传"]
        assert _RecordingBox.calls == [], "不该再弹「请先打开任务」"
    finally:
        window.close()


def test_menu_handler_reports_constructor_failure(qapp, tmp_path, monkeypatch):
    """构造抛异常时必须弹框（含异常类型），而不是"点了没反应"。"""
    from mangaproof.ui import main_window as mw_module

    _RecordingBox.calls = []
    monkeypatch.setattr(QMessageBox, "critical", _RecordingBox.critical)
    monkeypatch.setattr(QMessageBox, "information", _RecordingBox.information)

    def boom(self, *args, **kwargs):
        raise RuntimeError("构造失败测试")

    monkeypatch.setattr(PoprakoSyncDialog, "__init__", boom)

    manager = SettingsManager(tmp_path / "settings.json")
    manager.save()
    window = mw_module.MainWindow(manager)
    try:
        from tests.task_ui import StubDocument, open_stub

        open_stub(window, StubDocument([]))
        window.action_sync_poprako.trigger()
        assert _RecordingBox.calls
        kind, text = _RecordingBox.calls[-1]
        assert kind == "critical"
        assert "RuntimeError" in text and "构造失败测试" in text
    finally:
        window.close()


def test_sync_entry_rejects_nested_open_and_releases_failed_dialog(qapp, tmp_path, monkeypatch):
    from mangaproof.ui.main_window import MainWindow

    opened, closed, notices = [], [], []

    class Client(_NoNetworkClient):
        def close(self):
            closed.append(True)

    def edit(dialog):
        opened.append(dialog)
        if len(opened) == 1:
            window.action_sync_poprako.trigger()
            raise RuntimeError("窗口中断")
        dialog.reject()
        return dialog.result()

    monkeypatch.setattr(dialog_module, "create_client", Client)
    monkeypatch.setattr(PoprakoSyncDialog, "exec", edit)
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: notices.append(args[1]))
    window = MainWindow(SettingsManager(tmp_path / "settings.json"))
    try:
        window.action_sync_poprako.trigger()
        assert len(opened) == len(closed) == 1
        assert notices == ["监制数据同步"]
        window.action_sync_poprako.trigger()
        assert len(opened) == len(closed) == 2
        qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert not window.findChildren(PoprakoSyncDialog)
    finally:
        assert window.close()


def test_failed_client_does_not_retain_partial_dialog(qapp, tmp_path, monkeypatch):
    from mangaproof.ui.main_window import MainWindow

    def fail(*args):
        raise RuntimeError("读取代理失败")

    notices = []
    monkeypatch.setattr(dialog_module, "create_client", fail)
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: notices.append(args[2]))
    window = MainWindow(SettingsManager(tmp_path / "settings.json"))
    try:
        window.action_sync_poprako.trigger()
        qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert len(notices) == 1 and "无法创建同步连接" in notices[0]
        assert not window.findChildren(PoprakoSyncDialog)
    finally:
        assert window.close()


def test_sync_binding_save_only_while_dialog_active(qapp, tmp_path, monkeypatch):
    from mangaproof.review import persistence
    from mangaproof.ui.main_window import MainWindow
    from tests.task_ui import StubDocument, open_stub

    opened, saved = [], []

    def bind(dialog):
        opened.append(dialog)
        dialog.binding_changed.emit()
        dialog.reject()
        return dialog.result()

    monkeypatch.setattr(dialog_module, "create_client", _NoNetworkClient)
    monkeypatch.setattr(PoprakoSyncDialog, "exec", bind)
    window = MainWindow(SettingsManager(tmp_path / "settings.json"))
    try:
        open_stub(window, StubDocument([]))
        monkeypatch.setattr(persistence, "save_task", lambda *args, **kwargs: saved.append(1))
        window.action_sync_poprako.trigger()
        assert saved == [1]
        opened[0].binding_changed.emit()  # deleteLater 尚未派发
        assert saved == [1]
    finally:
        assert window.close()


def test_sync_binding_signal_cannot_save_replacement_task(qapp, tmp_path, monkeypatch):
    from mangaproof.review.persistence import progress_path_for_single
    from mangaproof.ui.main_window import MainWindow
    from tests.task_ui import StubDocument, open_stub

    observed = []
    replacement = progress_path_for_single(tmp_path / "B.psd")

    def switch_task(dialog):
        dialog.show()
        open_stub(window, StubDocument([]), "B.psd")
        observed.append((dialog.isVisible(), window.progress_file_path(), replacement.exists()))
        dialog.binding_changed.emit()  # 来自仍在运行的 A 任务同步窗口
        observed.append((dialog.isVisible(), window.progress_file_path(), replacement.exists()))
        dialog.reject()
        return dialog.result()

    monkeypatch.setattr(dialog_module, "create_client", _NoNetworkClient)
    monkeypatch.setattr(PoprakoSyncDialog, "exec", switch_task)
    window = MainWindow(SettingsManager(tmp_path / "settings.json"))
    try:
        open_stub(window, StubDocument([]), "A.psd")
        window.action_sync_poprako.trigger()
        assert observed == [(True, replacement, False)] * 2
        assert progress_path_for_single(tmp_path / "A.psd").is_file()
        assert not replacement.exists()
        assert window.save_task() and replacement.is_file()
    finally:
        assert window.close()


# ---------------------------------------------------------------- 代理页


#: 假探针的默认结果：(连通, 文案, 毫秒)
PROBE_OK = (True, "代理可用（poprako.com → HTTP 200，354 ms）", 354)


class Probe:
    def __init__(self):
        self.result = PROBE_OK
        self.addresses = []

    def __call__(self, proxy):
        self.addresses.append(proxy)
        return self.result


@pytest.fixture(autouse=True)
def offline_probe(monkeypatch):
    from mangaproof.ui import poprako_worker

    probe = Probe()
    monkeypatch.setattr(poprako_worker, "probe_connection", probe)
    monkeypatch.setattr(poprako_worker.ProxyProbeWorker, "start", start_and_wait)
    return probe


def edit_proxy(dialog, value, action="保存"):
    dialog.findChild(QListWidget, "syncNav").setCurrentRow(1)
    field(dialog, "代理地址", QLineEdit).setText(value)
    button(dialog, action).click()


def saved_proxy(tmp_path):
    return SettingsManager(tmp_path / "settings.json").settings.poprako.proxy


def test_proxy_page_exists_with_test_and_save(qapp, tmp_path):
    dialog = open_dialog(tmp_path, make_task("001.psd"))
    try:
        assert "代理" in nav_titles(dialog)
        assert field(dialog, "当前生效").text() == "直连"
        assert button(dialog, "测试连接").text() == "测试连接"
        assert button(dialog, "保存").text() == "保存"
    finally:
        dialog.done(0)


def test_proxy_test_does_not_save(qapp, tmp_path, offline_probe):
    """测试只用输入框里的地址，不写设置、不重建客户端。"""
    dialog = open_dialog(tmp_path, make_task("001.psd"))
    try:
        edit_proxy(dialog, "http://127.0.0.1:7897", "测试连接")

        assert offline_probe.addresses == ["http://127.0.0.1:7897"]
        assert saved_proxy(tmp_path) == "", "测试不得保存"
        assert field(dialog, "当前生效").text() == "直连"
        assert "✓" in status(dialog)
        assert button(dialog, "测试连接").text() == "测试连接"
    finally:
        dialog.done(0)


def test_proxy_test_reports_failure(qapp, tmp_path, offline_probe):
    dialog = open_dialog(tmp_path, make_task("001.psd"))
    try:
        offline_probe.result = (
            False, "代理不可用：ConnectTimeout: timed out（10.0 s）", 10000,
        )
        edit_proxy(dialog, "http://127.0.0.1:9", "测试连接")
        assert "✗" in status(dialog)
        assert "ConnectTimeout" in status(dialog)
        assert saved_proxy(tmp_path) == ""
    finally:
        dialog.done(0)


def test_proxy_save_persists_and_rebuilds_client(qapp, tmp_path):
    dialog = open_dialog(
        tmp_path, make_task("001.psd"), factory=_NoNetworkClient
    )
    emitted: list[int] = []
    dialog.settings_committed.connect(lambda: emitted.append(1))
    try:
        edit_proxy(dialog, "  http://127.0.0.1:7897  ")

        assert saved_proxy(tmp_path) == "http://127.0.0.1:7897"
        assert field(dialog, "当前生效").text() == "http://127.0.0.1:7897"
        assert emitted == [1], "保存要立即落盘"
        assert "已保存并生效" in status(dialog)
    finally:
        dialog.done(0)


def test_main_window_proxy_failure_preserves_client_and_edit(qapp, tmp_path, monkeypatch, offline_probe):
    from PySide6.QtWidgets import QLineEdit, QMessageBox
    from mangaproof.ui.main_window import MainWindow

    manager = SettingsManager(tmp_path / "settings.json")
    win = MainWindow(manager)
    notices = []
    commits = []
    clients = []
    observed = []

    def client(base_url, proxy):
        clients.append(proxy)
        return _NoNetworkClient(base_url, proxy)

    def edit(dialog):
        dialog.settings_committed.connect(lambda: commits.append(1))
        address = next(
            field for field in dialog.findChildren(QLineEdit) if "代理地址" in field.toolTip()
            or "直连" in field.toolTip()
        )
        save = next(btn for btn in dialog.findChildren(QPushButton) if btn.text() == "保存")
        address.setText("http://example.test")
        with monkeypatch.context() as m:
            m.setattr(manager, "save", lambda *args: False)
            save.click()
        observed.append((
            manager.settings.poprako.proxy, address.text(), list(clients),
            list(commits), list(offline_probe.addresses),
        ))
        save.click()
        dialog.reject()
        return dialog.result()

    try:
        monkeypatch.setattr(dialog_module, "create_client", client)
        monkeypatch.setattr(QMessageBox, "warning", lambda *args: notices.append(args))
        monkeypatch.setattr(PoprakoSyncDialog, "exec", edit)
        win.action_sync_poprako.trigger()
        assert observed == [("", "http://example.test", [""], [], [])]
        assert len(notices) == 1 and commits == [1]
        assert clients == ["", "http://example.test"]
        assert SettingsManager(manager.path).settings.poprako.proxy == "http://example.test"
    finally:
        assert win.close()


def test_proxy_save_does_not_touch_update_settings(qapp, tmp_path):
    """自更新的代理是另一个顶层键：保存 Poprako 代理不许动它。"""
    manager = SettingsManager(tmp_path / "settings.json")
    manager.settings.update.proxy = "http://127.0.0.1:7890"
    assert manager.save()
    dialog = open_dialog(tmp_path, make_task("001.psd"))
    try:
        edit_proxy(dialog, "http://127.0.0.1:7897")

        assert saved_proxy(tmp_path) == "http://127.0.0.1:7897"
        assert SettingsManager(tmp_path / "settings.json").settings.update.proxy == "http://127.0.0.1:7890"
    finally:
        dialog.done(0)


def test_proxy_save_empty_means_direct(qapp, tmp_path):
    dialog = open_dialog(tmp_path, make_task("001.psd"))
    try:
        edit_proxy(dialog, "http://127.0.0.1:7897")
        edit_proxy(dialog, "")
        assert saved_proxy(tmp_path) == ""
        assert field(dialog, "当前生效").text() == "直连"
    finally:
        dialog.done(0)


def test_proxy_save_rejects_invalid_input(qapp, tmp_path):
    dialog = open_dialog(tmp_path, make_task("001.psd"))
    emitted: list[int] = []
    dialog.settings_committed.connect(lambda: emitted.append(1))
    try:
        edit_proxy(dialog, "127.0.0.1:7897")
        assert saved_proxy(tmp_path) == ""
        assert emitted == []
        assert "协议" in status(dialog)
    finally:
        dialog.done(0)


def test_proxy_rebuild_failure_can_retry_without_losing_connection(
    qapp, tmp_path, offline_probe, caplog,
):
    attempts, closed = [], []

    def factory(base, proxy):
        attempts.append(proxy)
        if len(attempts) == 2:
            raise RuntimeError("private-proxy")
        client = _NoNetworkClient(base, proxy)
        client.close = lambda: closed.append(proxy)
        return client

    dialog = open_dialog(tmp_path, make_task("001.psd"), factory=factory)
    try:
        edit_proxy(dialog, "http://proxy.test")
        assert "重建失败" in status(dialog)
        assert "private-proxy" not in status(dialog) + caplog.text
        assert not offline_probe.addresses and not closed
        assert "未生效" in field(dialog, "当前生效").text()
        button(dialog, "保存").click()
        assert offline_probe.addresses == ["http://proxy.test"]
        assert field(dialog, "当前生效").text() == "http://proxy.test"
        assert closed == [""]
    finally:
        dialog.done(0)
    assert closed == ["", "http://proxy.test"]


def test_proxy_masked_when_saving_credentials(qapp, tmp_path):
    dialog = open_dialog(tmp_path, make_task("001.psd"))
    try:
        edit_proxy(dialog, "http://user:secret@127.0.0.1:7897")
        assert "secret" not in status(dialog), "状态行不得回显代理密码"
        assert "***@" in status(dialog)
        assert "secret" not in field(dialog, "当前生效").text()
    finally:
        dialog.done(0)


def test_proxy_actually_reaches_the_real_client(qapp, tmp_path):
    """回归（2026-10-20）：代理串曾被当成 ``token`` 位置参数，客户端永远直连。

    这里用**真实** ``PoprakoClient``（不注入工厂、不发请求）验证接线：
    构造与重建之后，客户端拿到的 proxy 都必须等于设置值，token 不能被顶掉。
    """
    from mangaproof.poprako.account import PoprakoAccount
    from mangaproof.poprako.client import create_client

    manager = SettingsManager(tmp_path / "settings.json")
    manager.settings.poprako.proxy = "http://127.0.0.1:7897"
    account = PoprakoAccount(manager.settings, create_client)
    try:
        assert account.client.proxy == "http://127.0.0.1:7897"
        assert account.client.token == ""
        account.client.token = "tok-1"
        account.draft.proxy = "socks5://127.0.0.1:1080"
        assert account.rebuild()
        assert account.client.proxy == "socks5://127.0.0.1:1080"
        assert account.client.token == "tok-1"
    finally:
        account.close()


def test_proxy_row_shows_effective_value_not_settings(qapp, tmp_path):
    """「当前生效」显示客户端真正在用的链路；设置值没被接受时必须说出来。"""
    manager = SettingsManager(tmp_path / "settings.json")
    manager.save()
    manager.settings.poprako.proxy = "http://127.0.0.1:7897"
    dialog = PoprakoSyncDialog(
        make_task("001.psd"), tmp_path, manager.settings,
        # 工厂无视代理 → 模拟"保存值没生效"
        client_factory=lambda base, proxy: _NoNetworkClient(base, ""),
        last_store=LastChoiceStore(tmp_path / "poprako_last.json"),
    )
    try:
        assert field(dialog, "当前生效").text() == "直连（保存的代理未生效）"
    finally:
        dialog.done(0)


def test_proxy_save_runs_a_self_check_with_latency(qapp, tmp_path, offline_probe):
    """保存后自动探一次：状态行要给出真实往返与延迟，而不是只说"生效了"。"""
    dialog = open_dialog(tmp_path, make_task("001.psd"))
    try:
        edit_proxy(dialog, "http://127.0.0.1:7897")

        text = status(dialog)
        assert text.startswith("✓ 已保存并生效")
        assert "poprako.com" in text and "354 ms" in text
        assert offline_probe.addresses == ["http://127.0.0.1:7897"]
    finally:
        dialog.done(0)


def test_older_probe_does_not_overwrite_new_proxy(qapp, tmp_path, monkeypatch):
    from mangaproof.ui import poprako_worker

    started, resume = threading.Event(), threading.Event()
    old_thread = []

    def probe(address):
        if address == "http://old.test":
            old_thread.append(threading.current_thread())
            started.set()
            assert resume.wait(3)
            return False, "过期结果", 1000
        return True, "新连接", 100

    monkeypatch.setattr(poprako_worker, "probe_connection", probe)
    monkeypatch.setattr(poprako_worker.ProxyProbeWorker, "start", RequestWorker.start)
    dialog = open_dialog(tmp_path, make_task("001.psd"))
    dialog.show()
    dialog.findChild(QListWidget, "syncNav").setCurrentRow(1)
    edit = field(dialog, "代理地址", QLineEdit)
    try:
        edit.setText("http://old.test")
        button(dialog, "测试连接").click()
        assert started.wait(1)
        edit.setText("http://new.test")
        button(dialog, "保存").click()
        wait_for(lambda: "新连接" in status(dialog))
        resume.set()
        old_thread[0].join(2)
        assert not old_thread[0].is_alive()
        qapp.processEvents()
        assert "新连接" in status(dialog)
    finally:
        resume.set()
        dialog.done(0)


def test_slow_probe_turns_status_orange(qapp, tmp_path, offline_probe):
    """延迟超过阈值只改提示颜色/措辞，不改"可用"的判定。"""
    from mangaproof.ui.theme import COLOR_WARN

    dialog = open_dialog(tmp_path, make_task("001.psd"))
    try:
        offline_probe.result = (
            True, "代理可用（poprako.com → HTTP 200，2100 ms）（较慢）", 2100,
        )
        edit_proxy(dialog, "http://127.0.0.1:7897", "测试连接")

        assert "✓" in status(dialog)
        assert "（较慢）" in status(dialog)
        assert COLOR_WARN in dialog.findChild(QLabel, "syncStatus").styleSheet()
    finally:
        dialog.done(0)


def test_team_load_failure_resets_and_can_retry(sync_dialog):
    client = _FakeClient()
    client.failure = "teams"
    dialog = sync_dialog(client=client)
    workflow(dialog, 0)
    assert "无法连接" in status(dialog)
    teams = field(dialog, "团队", QComboBox)
    assert not teams.isEnabled()
    assert "读取失败" in teams.currentText()
    client.failure = None
    workflow(dialog, 1)
    workflow(dialog, 0)
    assert client.calls == ["me", "teams", "teams"]
    assert teams.isEnabled() and teams.itemData(1) == "t_1"


def wait_for(predicate):
    deadline = time.monotonic() + 2
    while not predicate() and time.monotonic() < deadline:
        QTest.qWait(5)
    assert predicate()


@pytest.mark.parametrize("finish", ["close", "destroy"])
def test_exit_during_login_releases_both_connections(qapp, tmp_path, finish):
    """真实后台线程 在窗体关闭后才返回，候选连接应恰好关闭一次。"""
    started, resume = threading.Event(), threading.Event()
    clients = []

    class Client(_FakeClient):
        def __init__(self, base_url, proxy):
            super().__init__()
            clients.append(self)
            self.closes = 0

        def login(self, qid, password):
            self.thread = threading.current_thread()
            started.set()
            assert resume.wait(3)
            return super().login(qid, password)

        def close(self):
            self.closes += 1

    dialog = open_dialog(tmp_path, make_task("001.psd"), factory=Client)
    saved = []
    dialog.settings_committed.connect(lambda: saved.append(1))
    dialog.show()
    qapp.processEvents()
    field(dialog, "QQ 号", QLineEdit).setText("123456")
    field(dialog, "密码", QLineEdit).setText("test")
    button(dialog, "登录").click()
    try:
        assert started.wait(1)
        if finish == "close":
            assert dialog.close()
        else:
            dialog.deleteLater()
            qapp.sendPostedEvents(dialog, QEvent.Type.DeferredDelete)
        assert not clients[1].closes
    finally:
        resume.set()
        clients[1].thread.join(2)
        assert not clients[1].thread.is_alive()
        qapp.processEvents()
    assert [client.closes for client in clients] == [1, 1]
    assert not saved


def test_main_window_waits_for_closed_sync_request(qapp, tmp_path, monkeypatch):
    from mangaproof.ui import main_window

    started, resume = threading.Event(), threading.Event()
    notices, threads, closed = [], [], []

    class Client(_NoNetworkClient):
        def me(self):
            threads.append(threading.current_thread())
            started.set()
            assert resume.wait(5)
            return User("1", "123", "测试账号", False)

        def close(self):
            closed.append(1)

    def edit(dialog):
        dialog.show()
        qapp.processEvents()
        assert started.wait(1)
        dialog.reject()
        return dialog.result()

    monkeypatch.setattr(credentials, "load_token", lambda _: "test-token")
    monkeypatch.setattr(dialog_module, "create_client", Client)
    monkeypatch.setattr(PoprakoSyncDialog, "exec", edit)
    monkeypatch.setattr(main_window.QMessageBox, "warning", lambda *args: notices.append(args[-1]))
    window = main_window.MainWindow(SettingsManager(tmp_path / "settings.json"))
    try:
        window.action_sync_poprako.trigger()
        assert started.is_set() and not closed
        assert not window.close()
        assert not closed and notices and "同步" in notices[0]
    finally:
        resume.set()
        for thread in threads:
            thread.join(2)
            assert not thread.is_alive()
        assert window.close()
        qapp.processEvents()
    assert closed == [1]


def test_application_shutdown_returns_while_blocked_client_is_still_owned(qapp, tmp_path, monkeypatch):
    from mangaproof.ui.poprako_jobs import PoprakoJobs

    started, resume, closed = threading.Event(), threading.Event(), threading.Event()

    class Client(_NoNetworkClient):
        def me(self):
            started.set()
            assert resume.wait(3)
            return User("1", "123", "测试账号", False)

        def close(self):
            closed.set()

    jobs = PoprakoJobs(qapp)
    monkeypatch.setattr(credentials, "load_token", lambda _: "test-token")
    dialog = PoprakoSyncDialog(
        None, None, SettingsManager(tmp_path / "settings.json").settings, jobs=jobs,
        client_factory=Client, last_store=LastChoiceStore(tmp_path / "last.json"),
    )
    dialog.show()
    qapp.processEvents()
    try:
        assert started.wait(1)
        start = time.monotonic()
        jobs.shutdown()
        assert time.monotonic() - start < 1
        assert not closed.is_set()
        dialog.deleteLater()
        qapp.sendPostedEvents(dialog, QEvent.Type.DeferredDelete)
        jobs.deleteLater()
        qapp.sendPostedEvents(jobs, QEvent.Type.DeferredDelete)
    finally:
        resume.set()
    assert closed.wait(2)
    qapp.processEvents()


def test_rebuild_defers_closing_client_while_workers_run(qapp, tmp_path, monkeypatch):
    """真实校验线程持有旧客户端期间不能重建，完成后可以重试。"""
    started, resume = threading.Event(), threading.Event()
    clients = []
    closed = []

    class Client(_FakeClient):
        def __init__(self, base_url, proxy):
            super().__init__()
            self.proxy = proxy
            clients.append(self)

        def me(self):
            self.thread = threading.current_thread()
            started.set()
            assert resume.wait(3)
            return super().me()

        def close(self):
            closed.append(self)

    monkeypatch.setattr(credentials, "load_token", lambda _: "test-token")
    dialog = open_dialog(tmp_path, make_task("001.psd"), factory=Client)
    dialog.show()
    qapp.processEvents()
    try:
        assert started.wait(1)
        edit_proxy(dialog, "http://127.0.0.1:7897")
        assert not button(dialog, "保存").isEnabled()
        assert not closed and len(clients) == 1
        resume.set()
        wait_for(lambda: button(dialog, "保存").isEnabled())
        button(dialog, "保存").click()
        assert closed == clients[:1] and len(clients) == 2
        assert clients[1].token == "test-token"
    finally:
        resume.set()
        dialog.done(0)
    assert closed == clients


# ---------------------------------------------------------------- 版式（2026-10-21）


def _show(dialog, qapp) -> None:
    dialog.show()
    for _ in range(3):
        qapp.processEvents()


def _rect(dialog, widget):
    top_left = widget.mapTo(dialog, widget.rect().topLeft())
    return top_left.x(), top_left.y(), widget.width(), widget.height()


def _select_title(dialog, title):
    for name in ("syncNav", "syncNavGroup"):
        nav = dialog.findChild(QListWidget, name)
        for index in range(nav.count()):
            if nav.item(index).text() == title:
                nav.setCurrentRow(index)
                return
    raise AssertionError(f"侧栏缺少「{title}」")


def _visible_rows(dialog):
    labels = dialog.findChildren(QLabel, "settingsRowLabel")
    return sorted((w.parentWidget() for w in labels if w.isVisible()), key=lambda row: row.y())


def test_rows_keep_natural_height_and_uniform_gap(qapp, tmp_path):
    """行高只由内容决定、行距恒为 16（不能被子布局拉伸，也不能有额外 addSpacing）。"""
    dialog = open_dialog(tmp_path, make_task("001.psd"))
    try:
        _show(dialog, qapp)
        for key in ("账号", "代理", "目标章节"):
            _select_title(dialog, key)
            qapp.processEvents()
            row_widgets = _visible_rows(dialog)
            for row in row_widgets:
                assert row.height() == row.sizeHint().height(), f"{key}: 行被拉伸"

        # 账号 / 目标章节两页里行与行是连续的（中间没有别的控件）
        workflow(dialog, 0)
        qapp.processEvents()
        row_widgets = _visible_rows(dialog)
        for upper, lower in zip(row_widgets, row_widgets[1:]):
            _, y1, _, h1 = _rect(dialog, upper)
            _, y2, _, _ = _rect(dialog, lower)
            assert y2 - (y1 + h1) == ROW_SPACING
    finally:
        dialog.done(0)


def test_fill_controls_share_one_column_per_page(qapp, tmp_path):
    """每页各自一条字段列（设置页同款）：同页内输入框/下拉框左缘必须一致。"""
    dialog = open_dialog(tmp_path, make_task("001.psd"))
    try:
        _show(dialog, qapp)
        columns: dict[str, int] = {}
        for key in ("账号", "代理", "目标章节"):
            _select_title(dialog, key)
            qapp.processEvents()
            xs = {
                _rect(dialog, control)[0]
                for kind in (QLineEdit, QComboBox) for control in dialog.findChildren(kind)
                if control.isVisible()
            }
            assert len(xs) == 1, f"{key} 页填充控件左缘不一致：{sorted(xs)}"
            columns[key] = xs.pop()
        assert columns["账号"] > columns["目标章节"], (
            "字段列按本页最长标签算：账号页的「服务器地址」比目标页的「项目集」宽"
        )
    finally:
        dialog.done(0)


def test_action_buttons_sit_on_sidebar_bottom(qapp, tmp_path):
    """四页的动作按钮：底边 = 侧栏下边缘，两两间隙 = 设置页 确定/取消 的 6px。"""
    dialog = open_dialog(tmp_path, make_task("001.psd"))
    try:
        _show(dialog, qapp)
        _, sidebar_y, _, sidebar_h = _rect(dialog, dialog.findChild(QFrame, "syncNavFrame"))
        sidebar_bottom = sidebar_y + sidebar_h
        pages = {
            "账号": ("退出登录", "登录"),
            "代理": ("测试连接", "保存"),
            "目标章节": ("清空所有选择", "加入监修分工", "加载章节信息"),
            "预览与上传": ("复制", "导出 JSON…", "上传"),
        }
        for key, names in pages.items():
            _select_title(dialog, key)
            qapp.processEvents()
            buttons = [button(dialog, name) for name in names]
            for control in buttons:
                x, y, w, h = _rect(dialog, control)
                assert y + h == sidebar_bottom, f"{key}: 按钮底边没贴侧栏底"
            for left, right in zip(buttons, buttons[1:]):
                lx, _ly, lw, _lh = _rect(dialog, left)
                rx, _ry, _rw, _rh = _rect(dialog, right)
                assert rx - (lx + lw) == BUTTON_GAP, f"{key}: 按钮间隙不是 6"
    finally:
        dialog.done(0)


def test_mapping_table_fills_to_sidebar_and_columns_are_even(mapping_dialog, qapp):
    dialog = mapping_dialog(make_task("001.psd", "002.psd"))
    qapp.processEvents()
    _, sidebar_y, _, sidebar_h = _rect(dialog, dialog.findChild(QFrame, "syncNavFrame"))
    table = dialog.findChild(QTableWidget)
    _, table_y, _, table_h = _rect(dialog, table)
    assert table_y + table_h == sidebar_y + sidebar_h
    assert table.columnWidth(0) == table.columnWidth(2), "本地 PSD 与复合图页应等宽"
    assert table.columnWidth(1) == ISSUE_COLUMN_WIDTH
    assert table.horizontalHeaderItem(1).textAlignment() & Qt.AlignmentFlag.AlignHCenter


def test_mapping_summaries_live_in_the_bottom_bar(mapping_dialog, qapp):
    dialog = mapping_dialog(make_task("001.psd", "002.psd"))
    qapp.processEvents()
    labels = dialog.findChildren(QLabel)
    local = next(w for w in labels if w.toolTip().startswith("已映射"))
    remote = next(w for w in labels if w.toolTip().startswith("远端所有复合图页"))
    assert local.isVisible() and remote.isVisible()
    _, sy, _, sh = _rect(dialog, dialog.findChild(QLabel, "syncStatus"))
    _, ry, _, rh = _rect(dialog, remote)
    assert ry + rh == sy + sh, "摘要底边要和状态文字底边齐平"
    assert local.parentWidget() is remote.parentWidget()
    dialog.findChild(QListWidget, "syncNav").setCurrentRow(0)
    qapp.processEvents()
    assert not local.parentWidget().isVisible(), "只有映射页需要这两行摘要"


def test_percent_rounds_half_up():
    assert percent_text(0.9447) == "94%"
    assert percent_text(0.945) == "95%", "四舍五入，不是银行的五成双"
    assert percent_text(1.0) == "100%"
    assert percent_text(0.0) == "0%"


def test_progress_bars_use_theme_default_style(sync_dialog, monkeypatch):
    pending = []
    monkeypatch.setattr(ComicsLoadWorker, "start", lambda worker: pending.append(worker))
    dialog = sync_dialog(rank=True)
    upload = dialog.findChild(QProgressBar)
    workflow(dialog, 0)
    select(dialog, "t_1", "w_1")
    popup = QApplication.activeModalWidget()
    assert popup.windowTitle() == "正在整理作品列表"
    for bar in (upload, popup.findChild(QProgressBar)):
        assert bar.isTextVisible() and bar.height() > 20
    worker = pending.pop()
    worker.progress.emit(2, 3, "正在匹配名称…（2/3）")
    assert any("2/3" in label.text() for label in popup.findChildren(QLabel))
    progress = popup.findChild(QProgressBar)
    assert (progress.value(), progress.maximum()) == (2, 3)
    start_and_wait(worker)


# ---------------------------------------------------------------- 空列表提示


@pytest.mark.parametrize("empty, path, notice, child, placeholder", [
    ("workset_rows", ["t_1"], "没有项目集", "作品", "请先选择项目集"),
    ("comic_rows", ["t_1", "w_1"], "没有作品", "章节", "请先选择作品"),
    ("chapter_rows", ["t_1", "w_1", "co_1"], "没有章节", "章节", "（该作品下没有章节）"),
])
def test_empty_levels_clear_children(sync_dialog, empty, path, notice, child, placeholder):
    client = _FakeClient()
    setattr(client, empty, [])
    dialog = sync_dialog(client=client)
    workflow(dialog, 0)
    select(dialog, *path)
    assert notice in status(dialog)
    assert field(dialog, child, QComboBox).itemText(0) == placeholder
    assert not button(dialog, "加载章节信息").isEnabled()
    assert not dialog.findChild(QTableWidget).rowCount()


@pytest.mark.parametrize("level", ["团队", "项目集", "作品", "章节"])
@pytest.mark.parametrize("bad_id", ["", "  "])
def test_empty_id_clears_loaded_target_without_request(mapping_dialog, tmp_path, level, bad_id):
    client = _FakeClient()
    client.teams.append(Membership.from_api({"team_id": bad_id, "team": {"name": "坏团队"}}))
    client.workset_rows.append(Workset.from_api({"id": bad_id, "name": "坏项目集"}))
    client.comic_rows.append(Comic.from_api({"id": bad_id, "title": "坏作品"}))
    client.chapter_rows.append(Chapter.from_api({"id": bad_id, "subtitle": "坏章节"}))
    task = make_task("001.psd")
    dialog = mapping_dialog(task, client)
    workflow(dialog, 0)
    assert button(dialog, "上传").isEnabled()
    client.calls.clear()
    combo = field(dialog, level, QComboBox)
    assert "坏" in combo.itemText(2)
    combo.setCurrentIndex(2)
    assert client.calls == []
    assert level in status(dialog) and "ID" in status(dialog)
    assert combo.currentData() is None
    assert not button(dialog, "加载章节信息").isEnabled()
    assert not button(dialog, "上传").isEnabled()
    assert not dialog.findChild(QTableWidget).rowCount()
    assert not dialog.findChild(QPlainTextEdit).toPlainText()
    saved = LastChoiceStore(tmp_path / "last.json").load()
    levels = ("团队", "项目集", "作品", "章节")
    selected = levels.index(level)
    for label in levels[selected + 1:]:
        child = field(dialog, label, QComboBox)
        assert child.currentData() is None and not child.isEnabled()
    names = (saved.team_name, saved.workset_name, saved.comic_title)
    assert names[:selected] == ("木叶翻译组", "2026 春季", "某漫画")[:selected]
    assert not any(names[selected:])
    # 可以重新选择同一条有效路径，清空的下级仍按需加载。
    path = ("t_1", "w_1", "co_1", "ch_1")
    select(dialog, *path[selected:])
    assert button(dialog, "加载章节信息").isEnabled()
    assert dialog.close()
    assert not task.integrations


def test_missing_workset_id_skips_ranked_request_and_modal(sync_dialog, progress_events):
    client = _FakeClient()
    client.workset_rows = [Workset.from_api({"name": "缺少编号"})]
    dialog = sync_dialog(client=client, rank=True)
    workflow(dialog, 0)
    select(dialog, "t_1")
    client.calls.clear()
    field(dialog, "项目集", QComboBox).setCurrentIndex(1)
    assert client.calls == [] and not progress_events
    assert "项目集" in status(dialog) and "ID" in status(dialog)
    assert not field(dialog, "作品", QComboBox).isEnabled()


# ---------------------------------------------------------------- 逐级懒加载


def test_target_page_starts_with_placeholders(sync_dialog):
    dialog = sync_dialog(cached=False)
    for name, placeholder in (
        ("团队", "请先登录"), ("项目集", "请先选择团队"),
        ("作品", "请先选择项目集"), ("章节", "请先选择作品"),
    ):
        combo = field(dialog, name, QComboBox)
        assert combo.itemText(0) == placeholder
        assert combo.currentData() is None
    assert not button(dialog, "加载章节信息").isEnabled()
    assert not button(dialog, "清空所有选择").isEnabled()


def test_clear_all_button_resets_every_level(mapping_dialog):
    dialog = mapping_dialog(make_task("001.psd", "002.psd"))
    workflow(dialog, 0)
    button(dialog, "清空所有选择").click()
    teams = field(dialog, "团队", QComboBox)
    assert teams.currentData() is None and teams.findData("t_1") > 0
    assert field(dialog, "项目集", QComboBox).itemText(0) == "请先选择团队"
    assert field(dialog, "作品", QComboBox).itemText(0) == "请先选择项目集"
    assert field(dialog, "章节", QComboBox).itemText(0) == "请先选择作品"
    assert not dialog.findChild(QTableWidget).rowCount()
    assert not dialog.findChild(QPlainTextEdit).toPlainText()
    for text in ("加载章节信息", "上传", "复制", "导出 JSON…"):
        assert not button(dialog, text).isEnabled()
    assert "已清空选择" in status(dialog)


# ---------------------------------------------------------------- 排序 / 进度窗


@pytest.fixture
def progress_events(qapp):
    """观察真实模态窗的出现、初始提示和关闭，不替换进度窗实现。"""
    events = []

    class Watcher(QObject):
        def eventFilter(self, obj, event):
            if (event.type() in (QEvent.Type.Show, QEvent.Type.Hide)
                    and isinstance(obj, QDialog) and obj.windowTitle() == "正在整理作品列表"):
                events.append((event.type(), [label.text() for label in obj.findChildren(QLabel)]))
            return False

    watcher = Watcher()
    qapp.installEventFilter(watcher)
    yield events
    qapp.removeEventFilter(watcher)
    watcher.deleteLater()
    qapp.sendPostedEvents(watcher, QEvent.Type.DeferredDelete)


def test_rank_toggle_persists_to_settings(sync_dialog, tmp_path):
    dialog = sync_dialog(rank=True)
    emitted = []
    dialog.settings_committed.connect(lambda: emitted.append(1))
    rank = field(dialog, "按名称匹配度排序作品", ToggleSwitch)
    assert rank.isChecked()
    rank.setChecked(False)
    assert not SettingsManager(tmp_path / "settings.json").settings.poprako.rank_comics
    assert emitted == [1]
    assert "已关闭" in status(dialog)


def test_failed_rank_save_keeps_draft_and_previous_loading_mode(sync_dialog, progress_events):
    attempts = []

    def commit(settings):
        attempts.append((settings.poprako.rank_comics, settings.poprako.keep_signed_in))
        return len(attempts) > 1

    dialog = sync_dialog(rank=False, commit=commit)
    field(dialog, "保持登录", ToggleSwitch).setChecked(False)
    workflow(dialog, 0)
    rank = field(dialog, "按名称匹配度排序作品", ToggleSwitch)
    rank.setChecked(True)
    assert not rank.isChecked() and "保存失败" in status(dialog)
    select(dialog, "t_1", "w_1")
    assert not progress_events and "未排序" in status(dialog)
    assert dialog.close()
    assert attempts == [(True, False), (False, False)]


@pytest.mark.parametrize("initial", [True, False])
def test_failed_rank_save_restores_track_and_slider(sync_dialog, initial):
    attempts = []

    def commit(settings):
        attempts.append(settings.poprako.rank_comics)
        # 模拟保存错误弹窗的嵌套事件循环，确保第一次切换动画已完成。
        QTest.qWait(200)
        return len(attempts) > 1

    dialog = sync_dialog(rank=initial, commit=commit)
    workflow(dialog, 0)
    rank = field(dialog, "按名称匹配度排序作品", ToggleSwitch)
    assert rank.isVisible() and rank.progress == float(initial)
    rank.setFocus()
    before = rank.grab().toImage()
    rank.click()
    QTest.qWait(200)
    assert attempts == [not initial] and "保存失败" in status(dialog)
    assert rank.isChecked() is initial and rank.progress == float(initial)
    assert rank.grab().toImage() == before
    rank.click()
    assert attempts == [not initial, not initial]
    assert rank.isChecked() is not initial


def test_ranked_load_shows_progress_popup_and_sorts(sync_dialog, monkeypatch, progress_events):
    from mangaproof.poprako.title_match import RankedComic
    from mangaproof.ui import poprako_worker

    client = _FakeClient()
    client.comic_rows = [Comic("c2", "某漫画 第二部", "", 1, False), Comic("c1", "某漫画", "", 1, False)]
    monkeypatch.setattr(poprako_worker, "rank_comics", lambda title, rows, **kw: [
        RankedComic(rows[1], 0.9447, (0, 3)), RankedComic(rows[0], 0.78, (0, 3)),
    ])
    dialog = sync_dialog(client=client, rank=True)
    workflow(dialog, 0)
    select(dialog, "t_1", "w_1")
    assert progress_events[0][0] == QEvent.Type.Show
    assert any("正在读取作品" in text for text in progress_events[0][1])
    wait_for(lambda: progress_events[-1][0] == QEvent.Type.Hide)
    combo = field(dialog, "作品", QComboBox)
    assert [combo.itemData(i) for i in (1, 2)] == ["c1", "c2"]
    assert combo.itemText(1) == "某漫画"
    # 分数和高亮由代理绘制，普通文本不含它们，直接检查 Qt 提供的绘制数据。
    assert combo.itemData(1, SPANS_ROLE) == (0, 3)
    assert combo.itemData(1, SCORE_ROLE) == pytest.approx(0.9447)
    assert combo.itemData(0, SCORE_ROLE) is None
    assert "匹配度" in combo.itemData(1, Qt.ItemDataRole.ToolTipRole)
    assert "已按匹配度排序" in status(dialog)


def test_close_releases_delayed_rank_popup(sync_dialog, progress_events, qapp):
    dialog = sync_dialog(rank=True)
    workflow(dialog, 0)
    select(dialog, "t_1", "w_1")
    popup = QApplication.activeModalWidget()
    assert popup.windowTitle() == "正在整理作品列表"
    QTest.keyClick(popup, Qt.Key.Key_Escape)
    assert popup.isVisible()
    assert dialog.close()
    assert progress_events[-1][0] == QEvent.Type.Hide
    qapp.sendPostedEvents(popup, QEvent.Type.DeferredDelete)
    assert not dialog.findChildren(QDialog)


def test_rank_off_keeps_server_order_and_skips_popup(sync_dialog, progress_events):
    client = _FakeClient()
    client.comic_rows = [
        Comic("c2", "乙作品", "", 1, False),
        Comic("c1", "甲作品", "", 1, False),
    ]
    dialog = sync_dialog(client=client)
    workflow(dialog, 0)
    select(dialog, "t_1", "w_1")
    combo = field(dialog, "作品", QComboBox)
    assert [combo.itemData(i) for i in (1, 2)] == ["c2", "c1"]
    assert combo.itemData(1, SPANS_ROLE) is None
    assert combo.itemData(1, SCORE_ROLE) is None, "没排序时不能显示 0%"
    assert progress_events == [], "关闭排序时不该弹进度窗"
    assert "未排序" in status(dialog)


# ---------------------------------------------------------------- 上次选择


def test_last_choice_written_to_separate_file(sync_dialog, tmp_path):
    dialog = sync_dialog()
    workflow(dialog, 0)
    select(dialog, "t_1")
    store = LastChoiceStore(tmp_path / "last.json")
    saved = store.load()
    assert saved.team_id == "t_1" and saved.team_name == "木叶翻译组"
    assert not saved.workset_id and not saved.comic_id
    select(dialog, "w_1", "co_1")
    assert store.load() == LastChoice("t_1", "木叶翻译组", "w_1", "2026 春季", "co_1", "某漫画")
    assert dialog.close()
    settings = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert "last_team_id" not in settings["poprako"]


def test_last_choice_marker_annotates_without_selecting(sync_dialog, tmp_path):
    store = LastChoiceStore(tmp_path / "last.json")
    store.save(LastChoice(team_id="t_2", team_name="另一个组"))
    client = _FakeClient()
    client.teams.append(Membership("t_2", "另一个组", 32))
    dialog = sync_dialog(client=client)
    workflow(dialog, 0)
    combo = field(dialog, "团队", QComboBox)
    assert combo.itemText(1) == "木叶翻译组"
    assert combo.itemText(2) == "另一个组（上次）"
    assert combo.currentData() is None, "上次标注不能导致自动选择"


@pytest.mark.parametrize("level", ["项目集", "作品"])
def test_last_choice_marks_each_level_after_reopening(sync_dialog, tmp_path, level):
    store = LastChoiceStore(tmp_path / "last.json")
    store.save(LastChoice(team_id="t_1", workset_id="w_1", comic_id="co_1"))
    client = _FakeClient()
    dialog = sync_dialog(client=client)
    workflow(dialog, 0)
    select(dialog, "t_1")
    if level == "作品":
        select(dialog, "w_1")
    combo = field(dialog, level, QComboBox)
    assert combo.currentData() is None and combo.itemText(1).endswith("（上次）")
    assert len(client.calls) == (3 if level == "项目集" else 4)
    # 标注不可把用户尚未选择的下级写进本次选择。
    saved = store.load()
    assert saved.workset_id == ("w_1" if level == "作品" else "")
    assert not saved.comic_id


def test_clear_all_preserves_last_choice_for_reselection(mapping_dialog, tmp_path):
    dialog = mapping_dialog(make_task("001.psd"))
    store = LastChoiceStore(tmp_path / "last.json")
    previous = store.load()
    workflow(dialog, 0)
    button(dialog, "清空所有选择").click()
    assert store.load() == previous
    for label, value in (("团队", "t_1"), ("项目集", "w_1"), ("作品", "co_1")):
        combo = field(dialog, label, QComboBox)
        assert combo.currentData() is None and combo.itemText(1).endswith("（上次）")
        select(dialog, value)


def test_switch_team_discards_children_and_progress(mapping_dialog, confirm_upload, tmp_path):
    client = _FakeClient()
    client.teams.append(Membership("t_2", "另一个组", 4))
    dialog = mapping_dialog(make_task("001.psd"), client)
    workflow(dialog, 2)
    button(dialog, "上传").click()
    assert dialog.findChild(QProgressBar).value() == 100
    workflow(dialog, 0)
    client.calls.clear()
    team = field(dialog, "团队", QComboBox)
    team.setCurrentIndex(team.findData("t_2"))
    assert client.calls == [("worksets", "t_2")]
    assert LastChoiceStore(tmp_path / "last.json").load() == LastChoice("t_2", "另一个组")
    assert field(dialog, "账号角色").text() == "校对"
    assert field(dialog, "项目角色").text() == "—"
    assert field(dialog, "项目集", QComboBox).itemText(1) == "2026 春季"
    for label in ("项目集", "作品", "章节"):
        assert field(dialog, label, QComboBox).currentData() is None
    assert not dialog.findChild(QTableWidget).rowCount()
    assert not dialog.findChild(QPlainTextEdit).toPlainText()
    assert dialog.findChild(QProgressBar).value() == 0
    assert not button(dialog, "上传").isEnabled()
    select(dialog, "w_1")
    assert field(dialog, "作品", QComboBox).itemText(1) == "某漫画"


def test_switch_workset_does_not_mark_another_projects_comic(sync_dialog, tmp_path):
    store = LastChoiceStore(tmp_path / "last.json")
    store.save(LastChoice(team_id="t_1", workset_id="w_1", comic_id="co_1"))
    client = _FakeClient()
    client.workset_rows.append(Workset("w_2", "夏季", 1))
    dialog = sync_dialog(client=client)
    workflow(dialog, 0)
    select(dialog, "t_1", "w_2")
    comic = field(dialog, "作品", QComboBox)
    assert comic.currentData() is None and comic.itemText(1) == "某漫画"
    assert store.load() == LastChoice("t_1", "木叶翻译组", "w_2", "夏季")


def test_failed_close_keeps_mapping_and_preferences_until_retry(sync_dialog):
    attempts = []

    def commit(settings):
        attempts.append(settings.poprako.preserve_unmapped)
        return len(attempts) == 2

    task = make_task("001.psd", "002.psd")
    dialog = sync_dialog(task, commit=commit)
    workflow(dialog, 0)
    select(dialog, "t_1", "w_1", "co_1", "ch_1")
    button(dialog, "加载章节信息").click()
    workflow(dialog, 1)
    table = dialog.findChild(QTableWidget)
    table.cellWidget(0, 2).setCurrentIndex(0)
    workflow(dialog, 2)
    preserve = field(dialog, "未映射的远端页保留现有问题", ToggleSwitch)
    changed = not preserve.isChecked()
    preserve.setChecked(changed)
    preview = dialog.findChild(QPlainTextEdit).toPlainText()
    assert preview and not dialog.close()
    assert dialog.isVisible() and not task.integrations
    assert preserve.isChecked() is changed
    assert dialog.findChild(QPlainTextEdit).toPlainText() == preview
    assert table.cellWidget(0, 2).currentData() is None
    button(dialog, "重试并关闭").click()
    assert attempts == [changed, changed] and not dialog.isVisible()
    assert PoprakoBinding.from_task(task).pages == {"002.psd": "pa_2"}


# ---------------------------------------------------------------- 侧栏分组 / 无任务


def test_sidebar_groups_workflow_pages_in_own_list(qapp, tmp_path):
    """「同步流程」三项单独一个列表（= 界面上的那个框），账号/代理在另一个列表。"""
    dialog = open_dialog(tmp_path, make_task("001.psd"))
    try:
        settings = dialog.findChild(QListWidget, "syncNav")
        targets = dialog.findChild(QListWidget, "syncNavGroup")
        assert [settings.item(i).text() for i in range(settings.count())] == ["账号", "代理"]
        assert [targets.item(i).text() for i in range(targets.count())] == [
            "目标章节", "页面映射", "预览与上传",
        ]
        # 不加序号、不加箭头：标题就是原名
        assert all(not any(ch.isdigit() for ch in title) for title in nav_titles(dialog))
    finally:
        dialog.done(0)


def test_sidebar_selection_is_exclusive_between_groups(qapp, tmp_path):
    dialog = open_dialog(tmp_path, make_task("001.psd"))
    try:
        workflow(dialog, 0)
        assert dialog.findChild(QListWidget, "syncNavGroup").currentRow() == 0
        assert dialog.findChild(QListWidget, "syncNav").currentRow() == -1
        assert dialog.findChild(QStackedWidget).currentIndex() == 2

        dialog.findChild(QListWidget, "syncNav").setCurrentRow(0)
        assert dialog.findChild(QListWidget, "syncNav").currentRow() == 0
        assert dialog.findChild(QListWidget, "syncNavGroup").currentRow() == -1
        assert dialog.findChild(QStackedWidget).currentIndex() == 0
    finally:
        dialog.done(0)


def test_sidebar_lists_cannot_scroll(qapp, tmp_path):
    """侧栏 5 项定高：滚动范围必须为 0，滚轮也不能把内容推走。

    回归（2026-10-20 需求方："侧栏大标题在滚动"）：``ScrollBarAlwaysOff``
    只是把条藏起来，定高若漏算列表自身的 frame 内缩，内容就比 viewport 高
    4px —— 滚轮照样推得动（``ScrollPerItem``，一次跳一整行），表现为标题
    整体错位、最后一项被裁。
    """
    dialog = open_dialog(tmp_path, make_task("001.psd"))
    try:
        from mangaproof.ui.widgets import NoWheelListWidget

        dialog.show()
        qapp.processEvents()
        for nav_name in ("syncNav", "syncNavGroup"):
            widget = dialog.findChild(QListWidget, nav_name)
            assert isinstance(widget, NoWheelListWidget), "侧栏要用不吃滚轮的列表"
            content = sum(widget.sizeHintForRow(row) for row in range(widget.count()))
            assert widget.verticalScrollBar().maximum() == 0, "侧栏不该有可滚动的余地"
            assert widget.viewport().height() >= content, "条目要完整放得下"

            before = widget.visualItemRect(widget.item(0))
            center = QPointF(widget.viewport().rect().center())
            event = QWheelEvent(
                center, center, QPoint(0, 0), QPoint(0, -120),
                Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                Qt.ScrollPhase.NoScrollPhase, False,
            )
            QApplication.sendEvent(widget.viewport(), event)
            qapp.processEvents()
            assert widget.visualItemRect(widget.item(0)) == before, "滚轮不得推动侧栏"
            assert event.isAccepted(), "滚轮要就地吃掉，不许冒泡给父级"
    finally:
        dialog.done(0)


def test_proxy_placeholder_is_shared_with_update_dialog(qapp, tmp_path):
    """代理输入框的空态灰字与「检查更新」的代理输入框逐字一致（共用常量）。"""
    from mangaproof.ui.widgets import PROXY_PLACEHOLDER

    dialog = open_dialog(tmp_path, make_task("001.psd"))
    try:
        assert field(dialog, "代理地址", QLineEdit).placeholderText() == PROXY_PLACEHOLDER
        assert PROXY_PLACEHOLDER == "留空表示不使用代理；支持 http(s):// 与 socks5://"
    finally:
        dialog.done(0)


def _open_dialog_without_task(tmp_path):
    manager = SettingsManager(tmp_path / "settings.json")
    manager.save()
    return PoprakoSyncDialog(
        None, None, manager.settings,
        client_factory=_NoNetworkClient, commit_settings=manager.save,
        last_store=LastChoiceStore(tmp_path / "poprako_last.json"),
    )


def test_no_task_disables_only_workflow_pages(qapp, tmp_path):
    dialog = _open_dialog_without_task(tmp_path)
    try:
        assert dialog.findChild(QStackedWidget).currentIndex() == 0
        for i in range(3):
            item = dialog.findChild(QListWidget, "syncNavGroup").item(i)
            assert not (item.flags() & Qt.ItemFlag.ItemIsEnabled)
            assert item.toolTip()
            assert not dialog.findChild(QStackedWidget).widget(i + 2).isEnabled()
        for i in range(2):
            item = dialog.findChild(QListWidget, "syncNav").item(i)
            assert item.flags() & Qt.ItemFlag.ItemIsEnabled
            assert dialog.findChild(QStackedWidget).widget(i).isEnabled()
        assert "未打开任务" in status(dialog)
        assert button(dialog, "上传").isEnabled() is False
        assert "未打开任务" in button(dialog, "上传").toolTip()
    finally:
        dialog.done(0)


def test_no_task_still_allows_proxy_and_login_ui(qapp, tmp_path):
    dialog = _open_dialog_without_task(tmp_path)
    try:
        assert button(dialog, "登录").isEnabled()
        edit_proxy(dialog, "http://127.0.0.1:7897")
        assert saved_proxy(tmp_path) == "http://127.0.0.1:7897"
        assert field(dialog, "当前生效").text() == "http://127.0.0.1:7897"
    finally:
        dialog.done(0)


def test_no_task_close_does_not_touch_task_binding(qapp, tmp_path):
    dialog = _open_dialog_without_task(tmp_path)
    emitted: list[int] = []
    dialog.binding_changed.connect(lambda: emitted.append(1))
    dialog.done(0)
    assert emitted == []
