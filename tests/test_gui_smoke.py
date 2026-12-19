# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""GUI 冒烟测试（QT_QPA_PLATFORM=offscreen，无需显示器）。

覆盖：打开文件夹 → 自动恢复 → Enter// 状态流转 → 问题红框 →
←→↑↓ 导航 → Space 自动对比 → 自动保存 → 重启恢复 → 返修单生成。

运行：QT_QPA_PLATFORM=offscreen uv run python tests/test_gui_smoke.py

**写用例前必读**：未 patch 的模态框（`QMessageBox.information/warning/...`）会把
offscreen 测试永久卡死——被测代码弹框、测试没 patch，两边都没错，合起来就是
"没有任何输出地挂着"。症状与定位手法见 `docs/开发踩坑记录.md` 第 1 条。
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(0, str(Path(__file__).parent.parent))

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QFont, QKeyEvent, QKeySequence, QMouseEvent, QShortcut, QWheelEvent
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import (
    QApplication,
    QMessageBox,
    QProgressBar,
    QProgressDialog,
    QPushButton,
    QSizePolicy,
    QWidget,
)

import mangaproof.ui.main_window as mw
from mangaproof.camera.centering import layer_visual_bounds, layer_visual_center
from mangaproof.camera.zoom import fit_zoom
from mangaproof.config.settings import SettingsManager
from mangaproof.psd.document import PSDDocument
from mangaproof.report.generator import ReportCancelled
from mangaproof.review import persistence
from mangaproof.review.state import FAILED, PARTIAL, PASSED, UNREVIEWED, TaskState
from mangaproof.storage import picker
from mangaproof.ui.dialogs import IssueDialog, ReportDialog
from mangaproof.ui.main_window import MainWindow
from mangaproof.ui.task_loader import TaskLoadWorker
from mangaproof.ui.theme import COLOR_FAIL, COLOR_PASS, COLOR_UNREVIEWED, COLOR_WARN
from tests.settings_ui import binding_editor, choose, save_settings, save_shortcuts

DATA_DIR = Path(__file__).parent / "data" / "chapter01"

app = QApplication.instance() or QApplication([])


def _copy_fixtures(dst: Path) -> Path:
    dst.mkdir(parents=True, exist_ok=True)
    for p in sorted(DATA_DIR.glob("*.psd")):
        shutil.copy2(p, dst / p.name)
    return dst


def _wait_for_task(window: MainWindow, timeout_s: float = 30.0) -> None:
    """打开为后台异步流程：轮询事件循环直到任务绑定且首文件打开完成。"""
    deadline = time.time() + timeout_s
    while (window.task is None or window.position.file == "") and time.time() < deadline:
        app.processEvents()
        time.sleep(0.02)
    assert window.task is not None, "任务加载超时（后台 worker 未完成）"
    assert window.position.file != "", "首文件异步打开超时"


def _wait_for_file(window: MainWindow, rel: str, timeout_s: float = 30.0) -> None:
    """文件切换为异步流程（未命中预加载时经后台线程 + 进度框）。"""
    deadline = time.time() + timeout_s
    while window.position.file != rel and time.time() < deadline:
        app.processEvents()
        time.sleep(0.02)
    assert window.position.file == rel, (
        f"切换文件超时：期望 {rel}，实际 {window.position.file}"
    )


def _visible_progress(window: MainWindow, title: str) -> QProgressDialog | None:
    return next(
        (d for d in window.findChildren(QProgressDialog)
         if d.isVisible() and d.windowTitle() == title),
        None,
    )


def _wait_for_report(window: MainWindow, timeout_s: float = 60.0) -> None:
    """取消会先隐藏进度框，按钮恢复后才可以再次生成。"""
    assert _pump_until(window.action_report.isEnabled, timeout_s), "返修单生成超时"
    assert _visible_progress(window, "生成返修单") is None, "返修单进度框未关闭"


def _wait_layer_settled(window: MainWindow, timeout_s: float = 30.0) -> None:
    """等待异步图层切换落定（后台提取完成、进度框关闭）。

    图层切换在未预热时走后台线程 + 进度框；进度框存在期间窗口失去激活态，
    WindowShortcut 类快捷键不会触发，所以按键体检必须逐个等落定。
    """
    assert _pump_until(lambda: _visible_progress(window, "切换 PSD") is None, timeout_s)
    app.processEvents()


def _select_layer(window: MainWindow, index: int) -> None:
    """像点击列表一样选层，等待画布、任务和列表一致后再继续。"""
    window.layer_panel.set_current_row(index)
    assert _pump_until(lambda: window.position.index == index)
    assert window.task.current_layer == window.current_doc.layers[index].id
    assert window.layer_panel.list_widget.currentRow() == index


def _close_window(window: MainWindow) -> None:
    """先走关任务路径，再关闭窗口。"""
    with patch.object(
        QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
    ):
        window.close_task()
    window.close()
    app.processEvents()


def test_preload_worker() -> None:
    """真实线程交还原请求，前台只预热目标层，邻域分阶段准备显示图。"""
    from mangaproof.preload import PreloadJob, WARM_ALL
    from mangaproof.ui.preloader import PreloadWorker

    with tempfile.TemporaryDirectory() as tmp:
        folder = _copy_fixtures(Path(tmp) / "chapter01")
        docs = [PSDDocument(p) for p in sorted(folder.glob("*.psd"))]
        for doc in docs:
            doc.build_layers()

        done = []
        worker = PreloadWorker()
        worker.task_done.connect(lambda job, ok, image: done.append((job, ok, image)))

        def wait_for(*requests):
            deadline = time.monotonic() + 30
            while len(done) < len(requests) and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.02)
            assert [job for job, _, _ in done] == list(requests)
            assert all(ok and image is not None for _, ok, image in done)
            done.clear()

        worker.start()
        try:
            first, second, third = docs
            target = first.layers[1]
            front = PreloadJob(first.name, "open", first, target.id)
            worker.jobs.set_open(front)
            wait_for(front)
            assert first.has_merged() and not first.has_bg()
            assert first.layer_image(target.id) is not None
            assert target.has_visual_bounds() and target.visual_bounds() is not None

            jobs = tuple(
                PreloadJob(doc.name, kind, doc, doc.layers[0].id)
                for kind in ("merged", "extra") for doc in (second, third)
            )
            worker.jobs.replace(jobs)
            wait_for(*jobs)
            for doc in (second, third):
                assert doc.has_merged() and doc.bg_image() is not None
                assert doc.layer_image(doc.layers[0].id) is not None
                assert doc.layers[0].has_visual_bounds()
            assert second.layers[0].visual_bounds() is not None

            worker.jobs.set_open(None)
            retry = PreloadJob(second.name, "open", second, second.layers[0].id)
            worker.jobs.set_open(retry)
            wait_for(retry)

            all_layers = PreloadJob(first.name, "extra", first, WARM_ALL)
            worker.jobs.replace((all_layers,))
            wait_for(all_layers)
            assert first.all_layers_warmed
            assert all(info.has_visual_bounds() for info in first.layers)
        finally:
            worker.stop()
            assert worker.wait(8000)


def test_layer_panel_layout_and_elide() -> None:
    """图层列表：竖向占用与左侧文件面板对齐（2:3），长名省略号截断、
    禁止横向滚动、完整名 tooltip（与问题面板 _ElidedLabel 风格一致）。"""
    with tempfile.TemporaryDirectory() as tmp:
        sm = SettingsManager(Path(tmp) / "settings.json")
        window = MainWindow(sm)
        window.resize(1200, 800)
        window.show()
        app.processEvents()

        # 左右 dock 拉伸比一致：file:stats = layer:issue = 2:3
        left_layout = window.left_dock.widget().layout()
        right_layout = window.right_dock.widget().layout()
        assert left_layout.stretch(0) == 2 and left_layout.stretch(1) == 3
        assert right_layout.stretch(0) == 2 and right_layout.stretch(1) == 3

        lw = window.layer_panel.list_widget
        assert lw.textElideMode() == Qt.TextElideMode.ElideRight
        assert lw.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        assert lw.wordWrap() is False
        assert lw.uniformItemSizes() is True

        # 长图层名：条目保留完整文本、tooltip 完整、无横向滚动
        long_name = "对话气泡_第3页_主角台词_这一段非常长需要省略号截断" * 3
        window.layer_panel.set_layers([long_name])
        app.processEvents()
        item = lw.item(0)
        assert item is not None and long_name in item.text()
        assert item.toolTip() == item.text()

        # set_statuses 后 tooltip 跟随更新（含问题数后缀）
        window.layer_panel.set_statuses(["failed"], [2])
        item = lw.item(0)
        assert item is not None and "（2 个问题）" in item.toolTip()

        _close_window(window)
        app.processEvents()

    print("PASS test_layer_panel_layout_and_elide")


def test_file_panel_status_icons() -> None:
    """回归：PSD 文件列表状态图标必须与 TaskState.file_status() 取值域对齐。

    历史缺陷：面板图标表按 "done" 取键，而 file_status() 全通过时返回
    "passed"，导致全部通过的 PSD 落到未监制兜底样式（灰 ○），
    而"有未通过"因键名恰好都是 "failed" 而正常显示红 ✗。
    """
    from mangaproof.ui.file_panel import STATUS_STYLES

    # 1) 契约：状态取值域必须全部被图标表覆盖，且不能有失效键
    probe = TaskState()
    probed = {
        probe.file_status("empty.psd", []),          # 无图层
        probe.file_status("none.psd", ["a", "b"]),   # 未监制
        probe.file_status("half.psd", ["a", "b"]),
        probe.file_status("pass.psd", ["a", "b"]),
        probe.file_status("fail.psd", ["a", "b"]),
    }
    probe.set_status("half.psd", "a", PASSED)        # 部分监制
    for lid in ("a", "b"):
        probe.set_status("pass.psd", lid, PASSED)    # 全部通过
        probe.set_status("fail.psd", lid, FAILED)    # 全部未通过
    probed |= {
        probe.file_status("half.psd", ["a", "b"]),
        probe.file_status("pass.psd", ["a", "b"]),
        probe.file_status("fail.psd", ["a", "b"]),
    }
    assert probed == {UNREVIEWED, PASSED, FAILED, PARTIAL}, probed
    assert probed <= set(STATUS_STYLES), set(probed) - set(STATUS_STYLES)

    # 2) 端到端：真实窗口 → 文件列表条目文本与前景色
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        folder = _copy_fixtures(root / "chapter01")
        window = MainWindow(SettingsManager(root / "settings.json"))
        window.resize(1200, 800)
        window.show()
        app.processEvents()
        with patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ):
            window.open_folder(folder)
        _wait_for_task(window)

        rels = [r.relative_path for r in window.task.files]
        assert len(rels) >= 3, rels
        all_pass, all_fail, partial = rels[0], rels[1], rels[2]
        def snapshot() -> dict:
            lw = window.file_panel.list_widget
            assert lw.count() == len(rels)
            return {
                lw.item(i).data(Qt.ItemDataRole.UserRole): (
                    lw.item(i).text(), lw.item(i).foreground().color().name()
                )
                for i in range(lw.count())
            }

        # 全部未监制：○ 灰
        for rel, (text, color) in snapshot().items():
            assert text.startswith("○ "), (rel, text)
            assert color == QColor(COLOR_UNREVIEWED).name(), (rel, color)

        for row, status in enumerate((PASSED, FAILED, PASSED)):
            window.file_panel.set_current_row(row)
            _wait_for_file(window, rels[row])
            count = window.layer_panel.list_widget.count()
            assert count >= 2
            # 第三页只通过第一层，保留部分监制状态。
            for index in range(1 if row == 2 else count):
                _select_layer(window, index)
                window.issue_panel.status_change_requested.emit(status)
        app.processEvents()

        shown = snapshot()
        text, color = shown[all_pass]
        assert text.startswith("✓ "), (text, color)
        assert color == QColor(COLOR_PASS).name(), (text, color)
        text, color = shown[all_fail]
        assert text.startswith("✗ "), (text, color)
        assert color == QColor(COLOR_FAIL).name(), (text, color)
        text, color = shown[partial]
        assert text.startswith("● "), (text, color)
        assert color == QColor(COLOR_WARN).name(), (text, color)

        _close_window(window)
        app.processEvents()

    print("PASS test_file_panel_status_icons")


def test_task_loader_progress() -> None:
    """后台加载 worker：进度消息覆盖扫描/解析阶段，任务正确产出。"""
    with tempfile.TemporaryDirectory() as tmp:
        folder = _copy_fixtures(Path(tmp) / "chapter01")
        messages = []
        results = []
        worker = TaskLoadWorker("folder", folder)
        worker.progress.connect(lambda d, t, m: messages.append((d, t, m)))
        worker.succeeded.connect(lambda r: results.append(r))
        worker.start()
        deadline = time.time() + 30
        while not results and time.time() < deadline:
            app.processEvents()
            time.sleep(0.02)
        assert results, "worker 未完成"
        result = results[0]
        assert result.kind == "ok"
        assert result.task is not None
        assert any("扫描 PSD" in m for _, _, m in messages)
        parse_msgs = [m for _, _, m in messages if "解析 PSD" in m]
        assert len(parse_msgs) == 3, parse_msgs
        assert messages[-1][2] == "加载完成"

    print("PASS test_task_loader_progress")


def _pump_until(cond, timeout_s: float = 30.0) -> bool:
    """轮询事件循环直到条件成立（后台线程测试用），返回是否成立。"""
    deadline = time.time() + timeout_s
    while not cond() and time.time() < deadline:
        app.processEvents()
        time.sleep(0.02)
    return bool(cond())


def _wait_for_numbering(window: MainWindow, timeout_s: float = 60.0) -> None:
    assert _pump_until(window.action_renumber.isEnabled, timeout_s), "编号检查超时"
    assert _visible_progress(window, "检查问题编号") is None, "编号检查进度框未关闭"


def test_numbering_worker() -> None:
    """后台编号 worker：正常产出方案；先请求取消 → 不改动任务。"""
    from mangaproof.review.numbering import apply_numbering
    from mangaproof.ui.numbering_worker import KIND_CANCELLED, KIND_OK, NumberingWorker

    with tempfile.TemporaryDirectory() as tmp:
        folder = _copy_fixtures(Path(tmp) / "chapter01")
        files = sorted(folder.glob("*.psd"))
        task, _ = persistence.create_task_folder(folder, files)
        from mangaproof.psd.document import PSDDocument

        layer_ids = {
            p.name: [i.id for i in PSDDocument(folder / p.name).layers] for p in files
        }
        ids1 = layer_ids["001.psd"]
        a = task.add_issue("001.psd", ids1[1], "dialogue_01", "字体选择错误", "", (0, 0, 1, 1))
        task.add_issue("003.psd", layer_ids["003.psd"][1], "dialogue_01", "漏字", "", (0, 0, 1, 1))
        task.remove_issue(a.issue_id)          # 制造空号
        task.add_issue("001.psd", ids1[1], "dialogue_01", "居中错误", "", (0, 0, 1, 1))
        assert [i.issue_no for i in task.issues] == [2, 3]

        # 1) 正常：产出方案（不修改任务），进度推进到结束
        messages = []
        results = []
        worker = NumberingWorker(task, layer_ids)
        worker.progress.connect(lambda d, t, m: messages.append((d, t, m)))
        worker.succeeded.connect(lambda r: results.append(r))
        worker.start()
        _pump_until(lambda: bool(results))
        assert worker.wait(5000)
        assert results and results[0].kind == KIND_OK
        plan = results[0].plan
        # 001.psd 的问题排在 003.psd 之前：#2（003.psd）保持 2，#3（001.psd）改为 1
        assert plan.total == 2 and plan.fixed == 1
        assert [i.issue_no for i in task.issues] == [2, 3], "worker 不应直接修改任务"
        assert messages[-1][0] == messages[-1][1]
        assert messages[-1][2] == "编号检查完成"
        apply_numbering(task, plan)
        assert [i.issue_no for i in task.issues] == [1, 2]

        # 2) 取消：先请求取消 → 第一次进度回调即中断，任务不变
        task.issues[0].issue_no = 42
        results2 = []
        worker2 = NumberingWorker(task, layer_ids)
        worker2.succeeded.connect(lambda r: results2.append(r))
        worker2.request_cancel()
        worker2.start()
        _pump_until(lambda: bool(results2))
        assert worker2.wait(5000)
        assert results2 and results2[0].kind == KIND_CANCELLED
        assert task.issues[0].issue_no == 42, "取消后任务不应被改动"

    print("PASS test_numbering_worker")


def test_check_issue_numbers_workflow() -> None:
    """主界面「检查问题编号」：进度框 → 编号按文档顺序重排 → 立即保存。"""
    from mangaproof.review.state import FAILED

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        folder = _copy_fixtures(root / "chapter01")
        window = MainWindow(SettingsManager(root / "settings.json"))
        window.resize(1200, 800)
        window.show()
        app.processEvents()
        with patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ):
            window.open_folder(folder)
        _wait_for_task(window)

        # 无任务时按钮禁用；打开任务后可用
        assert window.action_renumber.isEnabled()

        ids = [info.id for info in window.current_doc.layers]
        window.file_panel.set_current_row(2)
        _wait_for_file(window, "003.psd")
        ids3 = [info.id for info in window.current_doc.layers]
        window.file_panel.set_current_row(0)
        _wait_for_file(window, "001.psd")
        first = window.task.add_issue("001.psd", ids[1], "dialogue_01", "字体选择错误",
                                      "", (10, 10, 50, 50))
        removed = window.task.add_issue("001.psd", ids[1], "dialogue_01", "漏字",
                                        "", (60, 60, 50, 50))
        last = window.task.add_issue("003.psd", ids3[1], "dialogue_01", "居中错误",
                                     "", (10, 10, 50, 50))
        window.task.remove_issue(removed.issue_id)
        back = window.task.add_issue("001.psd", ids[1], "dialogue_01", "原文字擦除错误",
                                     "", (120, 120, 50, 50))   # 回头补问题 → 编号最大
        for issue in (first, last, back):
            window.task.set_status(issue.file, issue.layer_id, FAILED)
        # 问题面板显示「当前图层」的问题 → 切到放了问题的图层
        _select_layer(window, 1)
        assert [i.issue_no for i in window.task.issues] == [1, 3, 4]

        with patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ) as info:
            window.check_issue_numbers()
            assert _visible_progress(window, "检查问题编号") is not None
            assert not window.action_renumber.isEnabled(), "检查期间按钮应禁用"
            _wait_for_numbering(window)
            assert info.called, "有编号被修正时应给出结果提示"

        # 文档顺序：001.psd（按创建顺序）→ 003.psd，编号连续
        assert [i.issue_id for i in window.task.issues] == [
            first.issue_id, back.issue_id, last.issue_id
        ]
        assert [i.issue_no for i in window.task.issues] == [1, 2, 3]
        # 问题面板同步显示新编号
        assert window.issue_panel.issue_list.item(0).text().startswith("#1")
        assert window.issue_panel.issue_list.item(1).text().startswith("#2")
        # 立即落盘：重新读取进度文件编号已修正
        saved = persistence.load_task(window.progress_file_path())
        assert [i.issue_no for i in saved.issues] == [1, 2, 3]

        # 再次检查：编号已连续 → 仍然弹「检查结果」，不再写状态栏
        window.statusBar().clearMessage()
        with patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ) as info2:
            window.check_issue_numbers()
            _wait_for_numbering(window)
            assert info2.called, "无需调整时也应给出「检查结果」"
        assert info2.call_args[0][1] == "检查结果"
        text = info2.call_args[0][2]
        assert text.startswith("问题总数：")
        assert "\n　" not in text and "\n " not in text, "正文不应有缩进"
        assert "编号已连续，无需调整" in text
        assert "未发现需要撤销标记的图层" in text
        assert window.statusBar().currentMessage() == ""

        _close_window(window)
        app.processEvents()

    print("PASS test_check_issue_numbers_workflow")


def test_check_resets_failed_layers_without_issues() -> None:
    """检查问题编号：标记未通过但未注明问题的图层改回未监制（按 PSD 去重列出）。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        folder = _copy_fixtures(root / "chapter01")
        window = MainWindow(SettingsManager(root / "settings.json"))
        window.resize(1200, 800)
        window.show()
        app.processEvents()
        with patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ):
            window.open_folder(folder)
        _wait_for_task(window)

        ids = [info.id for info in window.current_doc.layers]
        names = [info.name for info in window.current_doc.layers]
        # 先全部通过，再制造两个「只标未通过、没有注明问题」的空壳图层，
        # 以及一个「未通过且有问题」的图层（后者不应被撤销）
        for lid in ids:
            window.task.set_status("001.psd", lid, PASSED)
        window.task.set_status("001.psd", ids[1], FAILED)
        window.task.set_status("001.psd", ids[2], FAILED)
        window.task.set_status("001.psd", ids[3], FAILED)
        window.task.add_issue(
            "001.psd", ids[3], names[3], "漏字", "", (10, 10, 50, 50)
        )
        _select_layer(window, 3)
        assert window.task.file_status("001.psd", ids) == FAILED

        with patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ) as info:
            window.check_issue_numbers()
            _wait_for_numbering(window)
            assert info.called, "有图层被撤销标记时应给出检查结果"

        assert info.call_args[0][1] == "检查结果"
        text = info.call_args[0][2]
        assert "撤销“未通过图层”标记：2" in text
        assert "撤销涉及文件：" in text
        assert text.count("001.psd") == 1, "同一 PSD 只列一次"
        assert "未注明问题的图层，其“未通过”标记已被撤销，请重新监制" in text

        # 空壳图层改回未监制；有问题 / 已通过的图层不受影响
        assert window.task.status_of("001.psd", ids[1]) == UNREVIEWED
        assert window.task.status_of("001.psd", ids[2]) == UNREVIEWED
        assert window.task.status_of("001.psd", ids[3]) == FAILED
        assert window.task.status_of("001.psd", ids[0]) == PASSED
        # 文件级状态变「部分监制」→ 文件列表橙色 ●
        assert window.task.file_status("001.psd", ids) == PARTIAL
        row = next(
            i for i in range(window.file_panel.list_widget.count())
            if "001.psd" in window.file_panel.list_widget.item(i).text()
        )
        assert window.file_panel.list_widget.item(row).text().startswith("●")

        # 幂等：再查一次没有可撤销的图层
        with patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ) as info2:
            window.check_issue_numbers()
            _wait_for_numbering(window)
        assert "未发现需要撤销标记的图层" in info2.call_args[0][2]
        assert window.task.status_of("001.psd", ids[1]) == UNREVIEWED

        # 删掉最后一个问题后状态仍停在未通过 → 再检查同样撤销；
        # 任务里没有问题也要能跑（不再提前返回）
        window.issue_panel.delete_issue_requested.emit(window.task.issues[0].issue_id)
        with patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ) as info3:
            window.check_issue_numbers()
            _wait_for_numbering(window)
        text3 = info3.call_args[0][2]
        assert text3.startswith("问题总数：0")
        assert "撤销“未通过图层”标记：1" in text3
        assert window.task.status_of("001.psd", ids[3]) == UNREVIEWED

        _close_window(window)
        app.processEvents()

    print("PASS test_check_resets_failed_layers_without_issues")


def test_report_worker() -> None:
    """后台返修单 worker：进度信号推进到完成；请求取消后不落盘。"""
    from mangaproof.psd.document import PSDDocument
    from mangaproof.review import persistence
    from mangaproof.ui.report_worker import KIND_CANCELLED, KIND_OK, ReportWorker

    with tempfile.TemporaryDirectory() as tmp:
        folder = _copy_fixtures(Path(tmp) / "chapter01")
        task, _ = persistence.create_task_folder(folder, sorted(folder.glob("*.psd")))
        doc = PSDDocument(folder / "001.psd")
        ids = [i.id for i in doc.layers]
        task.set_status("001.psd", ids[1], FAILED)
        task.add_issue(
            "001.psd", ids[1], "dialogue_01", "字体选择错误", "这里应使用 Bold",
            (40, 60, 120, 60),
        )
        layer_ids = {"001.psd": ids, "002.psd": [], "003.psd": []}

        # 1) 正常生成：进度消息推进，产物落盘
        out = folder / "worker.pdf"
        messages = []
        results = []
        worker = ReportWorker(task, layer_ids, out, folder, docs={"001.psd": doc})
        worker.progress.connect(lambda d, t, m: messages.append((d, t, m)))
        worker.succeeded.connect(lambda r: results.append(r))
        worker.start()
        _pump_until(lambda: bool(results))
        assert worker.wait(5000)
        assert results, "返修单 worker 未完成"
        assert results[0].kind == KIND_OK
        assert Path(results[0].path) == out
        assert out.exists() and out.stat().st_size > 1000
        assert messages and messages[0][0] == 0
        assert messages[-1][0] == messages[-1][1]
        assert messages[-1][2] == "生成完成"

        # 2) 取消：请求取消后第一次进度回调即中断，PDF 不落盘
        out_cancel = folder / "worker_cancelled.pdf"
        results2 = []
        worker2 = ReportWorker(task, layer_ids, out_cancel, folder, docs={"001.psd": doc})
        worker2.succeeded.connect(lambda r: results2.append(r))
        worker2.request_cancel()
        worker2.start()
        _pump_until(lambda: bool(results2))
        assert worker2.wait(5000)
        assert results2, "取消后 worker 未返回"
        assert results2[0].kind == KIND_CANCELLED
        assert not out_cancel.exists(), "取消后不应留下返修单文件"

    print("PASS test_report_worker")


def test_report_progress_dialog_and_cancel() -> None:
    """返修单导出：进度框逐页推进（界面不冻结）；「取消」不留下半成品。"""
    import threading

    from mangaproof.report.generator import generate_report

    with tempfile.TemporaryDirectory() as tmp, ExitStack() as cleanup:
        root = Path(tmp)
        folder = _copy_fixtures(root / "chapter01")
        window = MainWindow(SettingsManager(root / "settings.json"))
        cleanup.callback(_close_window, window)
        window.resize(1200, 800)
        window.show()
        app.processEvents()
        with patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ):
            window.open_folder(folder)
        _wait_for_task(window)

        # 同一 PSD 的 4 个未通过图层合并为一张明细页。
        doc = window.current_doc
        for info in doc.layers[:4]:
            window.task.set_status(window.position.file, info.id, FAILED)
            window.task.add_issue(
                window.position.file, info.id, info.name, "漏字", "", (10, 20, 80, 40)
            )

        release = threading.Event()
        cleanup.callback(release.set)

        def pause_on_detail(*args, progress_cb, **kwargs):
            def progress(done, total, message):
                progress_cb(done, total, message)
                if done == 2:
                    release.wait(30)

            return generate_report(*args, progress_cb=progress, **kwargs)

        with patch("mangaproof.ui.report_worker.generate_report", pause_on_detail), patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ):
            # 关掉选项窗口：本用例测的是后台进度框与主线程不冻结
            window.settings.report_show_options = False
            window.generate_report_dialog()
            dialog = _visible_progress(window, "生成返修单")
            assert dialog is not None, "导出未显示进度框"
            assert dialog.windowModality() == Qt.WindowModality.WindowModal
            bar = dialog.findChild(QProgressBar)
            assert bar is not None, "进度框缺少进度条"
            # 不覆盖样式表 → 沿用全局主题的 QProgressBar 样式（与既有进度框一致）
            assert bar.styleSheet() == "", "返修单进度条不应单独定制样式"
            # 生成期间主线程仍在跑事件循环 → 进度持续推进，界面未冻结
            assert _pump_until(lambda: dialog.value() >= 2, 30), (
                f"进度未推进（当前 {dialog.value()}/{dialog.maximum()}）"
            )
            assert dialog.isVisible(), "生成期间进度框应保持可见"
            cancel_btn = next(
                b for b in dialog.findChildren(QPushButton) if b.text() == "取消"
            )
            cancel_btn.click()
            release.set()
            _wait_for_report(window)

        assert not (folder / "chapter01.pdf").exists(), "取消后不应留下返修单文件"
        assert "已取消" in window.statusBar().currentMessage()

    print("PASS test_report_progress_dialog_and_cancel")


def test_dark_titlebar_installed() -> None:
    """暗色标题栏：应用级过滤器安装成功；Linux 下应用调用为 no-op。"""
    from mangaproof.ui.dark_titlebar import apply_dark_title_bar, install_dark_titlebar

    install_dark_titlebar(app)
    probe = QWidget()
    probe.resize(200, 100)
    with patch("mangaproof.ui.dark_titlebar.apply_dark_title_bar") as apply:
        probe.show()
        app.processEvents()
        apply.assert_any_call(probe)
    apply_dark_title_bar(probe)   # 非 Windows 平台必须静默 no-op
    probe.close()

    print("PASS test_dark_titlebar_installed")


def test_app_icon_loaded() -> None:
    """应用图标：从 ico/ico.png 加载到 QApplication，窗口默认继承。"""
    from mangaproof.main import apply_app_icon

    icon_path = Path(__file__).parent.parent / "ico" / "ico.png"
    assert icon_path.exists(), "缺少 ico/ico.png"
    result = apply_app_icon(app, icon_path)
    assert result == icon_path
    assert not app.windowIcon().isNull()

    # 图标缺失时不阻塞启动
    assert apply_app_icon(app, icon_path.parent / "missing.png") is None

    print("PASS test_app_icon_loaded")


@pytest.fixture
def dialog_parent():
    """独立设置窗口在当前测试的 GUI 线程销毁，避免延迟到下一次 PSD 加载。"""
    parent = QWidget()
    try:
        yield parent
    finally:
        parent.deleteLater()
        app.sendPostedEvents(parent, QEvent.Type.DeferredDelete)


def test_console_switch_platform_aware(dialog_parent) -> None:
    """控制台开关仅 Windows 可用；其他平台置灰且不影响直接运行 py。"""
    import sys

    from mangaproof.config.settings import Settings
    from mangaproof.ui.settings_dialog import SettingsDialog

    dialog = SettingsDialog(Settings(), parent=dialog_parent)
    # 仅 Windows 打包产物支持运行时切换 → 非 Windows 上复选框应禁用
    assert dialog.pages["task"].console_check.isEnabled() == (sys.platform == "win32")
    assert dialog.pages["task"].console_check.isChecked()  # 默认开启隐藏

    print("PASS test_console_switch_platform_aware")


def test_font_loading() -> None:
    """统一字体：MiSans 注册为应用字体与主题首选字体族；缺失回退。"""
    from mangaproof.fonts import load_app_fonts
    from mangaproof.ui.theme import apply_dark_theme

    font_path = Path(__file__).parent.parent / "font" / "MiSans-Medium.ttf"
    assert font_path.exists(), "缺少 font/MiSans-Medium.ttf"

    family = load_app_fonts(app, [font_path])
    assert family == "MiSans", family
    assert app.font().family() == "MiSans"

    # 缺失时回退，不阻塞启动
    assert load_app_fonts(app, [font_path.parent / "missing.ttf"]) is None

    # 主题样式表字体族首位为 MiSans
    apply_dark_theme(app, primary_family=family)
    css = app.styleSheet()
    assert '"MiSans"' in css
    first = css.split("font-family:", 1)[1].strip().split(";", 1)[0]
    assert first.startswith('"MiSans"'), first

    print("PASS test_font_loading")


def test_license_page() -> None:
    """第三方许可页：与「关于」分离，覆盖全部依赖/库/打包工具/字体。"""
    from mangaproof.third_party import build_third_party_items
    from mangaproof.ui.license_dialog import LicenseDialog

    items = build_third_party_items()
    names = [i.name for i in items]
    # 覆盖：运行时、PSD 解析、图像分析、GUI、PDF、图像处理、传递依赖、
    # 打包工具及其依赖、Android 打包工具链（p4a / buildozer / Cython / Nuitka / SDK / NDK）、字体
    for keyword in ("Python", "psd-tools", "NumPy", "PySide6", "shiboken6",
                    "reportlab", "Pillow", "attrs", "typing-extensions",
                    "charset-normalizer", "PyInstaller", "altgraph",
                    "pyinstaller-hooks-contrib", "setuptools", "macholib",
                    "pefile", "pywin32-ctypes", "MiSans",
                    "python-for-android", "buildozer", "Cython", "Nuitka",
                    "Jinja2", "Android SDK", "Android NDK"):
        assert any(keyword in n for n in names), f"缺少组件：{keyword}"
    for item in items:
        assert item.name and item.version and item.spdx and item.copyright
        assert item.homepage.startswith("http")
        assert len(item.license_text) > 100
    # MiSans 条目包含完整协议与出处
    misans = next(i for i in items if "MiSans" in i.name)
    assert "小米" in misans.license_text and "hyperos.mi.com" in misans.homepage
    # 版本解析：已安装包应返回真实版本
    psd = next(i for i in items if "psd-tools" in i.name)
    assert psd.version == "1.18.0"

    # 对话框：组件列表与详情联动
    dialog = LicenseDialog()
    assert dialog.component_list.count() == len(items)
    dialog.component_list.setCurrentRow(1)
    app.processEvents()
    detail = dialog.detail_view.toPlainText()
    assert "许可证" in detail and "psd-tools" in detail
    dialog.close()

    print("PASS test_license_page")


def test_app_license_page_and_about(tmp_path: Path) -> None:
    """自身许可（GPL-3.0-only）：全文可离线查看，「关于」页给出标识与版权。

    GPLv3 §6 要求分发目标码时随附一份本许可副本，所以「关于 → 许可证…」
    必须能在**打包产物里**读到 LICENSE（源码布局下读仓库根的同名文件）。

    「关于」页 2026-10-07 由 `QMessageBox.about()` 改为 `AboutDialog`：
    页面内容与四条链接由 tests/test_about_page.py 逐条断言，这里只验主窗口接线。
    """
    from mangaproof import __copyright__
    from mangaproof.ui.license_dialog import AppLicenseDialog

    dialog = AppLicenseDialog()
    text = dialog.text_view.toPlainText()
    assert "GNU GENERAL PUBLIC LICENSE" in text
    assert "Version 3" in text
    assert __copyright__ in text, "许可全文里应有本项目的版权行"
    dialog.close()

    window = MainWindow(SettingsManager(tmp_path / "settings.json"))
    opened: list[object] = []

    class _FakeAboutDialog:
        def __init__(self, parent=None):        # noqa: ANN001 - 与 AboutDialog 签名一致
            opened.append(parent)

        def exec(self) -> int:
            return 0

    with ExitStack() as cleanup, patch.object(mw, "AboutDialog", _FakeAboutDialog):
        cleanup.callback(window.close)
        menu = next(a.menu() for a in window.menuBar().actions() if a.text() == "关于")
        next(a for a in menu.actions() if a.text() == "关于 MangaProof").trigger()

    assert opened == [window], "「关于」动作必须打开 AboutDialog 页面"

    print("PASS test_app_license_page_and_about")


def test_full_workflow() -> None:
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as cleanup:
        root = Path(tmp)
        folder = _copy_fixtures(root / "chapter01")

        sm = SettingsManager(root / "settings.json")
        window = MainWindow(sm)
        cleanup.callback(window.close)
        window.resize(1200, 800)
        window.show()
        app.processEvents()

        with patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ):
            window.open_folder(folder)
        _wait_for_task(window)
        app.processEvents()

        assert window.task is not None
        assert window.task.task_type == "folder"
        assert window.position.file == "001.psd"
        assert window.position.index == 0  # 第一个未监制图层
        # 第一个图层是 bg（整幅画布）→ 自动缩放为画布比例、中心在画布中心
        doc = window.current_doc
        cw, ch = doc.size
        info0 = doc.layers[0]
        vb0 = info0.visual_bounds()
        expect_zoom = fit_zoom(
            vb0 if vb0 is not None else info0.bounds,
            (window.viewer.width(), window.viewer.height()),
            window.settings.layer_display_ratio,
        )
        assert window.viewer.camera.zoom == expect_zoom, (
            window.viewer.camera.zoom, expect_zoom
        )
        assert abs(window.viewer.camera.center_x - cw / 2.0) < 1.0
        assert abs(window.viewer.camera.center_y - ch / 2.0) < 1.0

        ids = [info.id for info in doc.layers]

        # 回归：统计面板卡片必须按富文本渲染（否则 HTML 源码会直接显示）
        for cell in window.stats_panel.total_cells.values():
            assert cell.textFormat() == Qt.TextFormat.RichText
            assert "<br/>" in cell.text()
        assert "通过" in window.stats_panel.total_cells["passed"].text()
        assert "3" in window.stats_panel.total_cells["files"].text()  # 3 个 PSD
        # 总图层 = 各夹具可监制层数之和（不写死，随夹具走）
        expect_layers = sum(
            len(PSDDocument(folder / p.name).layers)
            for p in sorted(folder.glob("*.psd"))
        )
        assert str(expect_layers) in window.stats_panel.total_cells["layers"].text()

        # 回归：按钮动态显示当前绑定（需求 §30），重绑定后文案跟随更新
        assert "Enter" in window.issue_panel.pass_btn.text()
        assert "/" in window.issue_panel.fail_btn.text()
        assert "Ctrl+Return" in window.issue_panel.custom_btn.text()
        assert "R" in window.issue_panel.add_btn.text()
        assert "居中" in window.issue_panel.add_btn.toolTip()
        assert "常见问题" in window.issue_panel.add_btn.toolTip()
        assert "Enter" in window.hint_label.text() and "↑/↓" in window.hint_label.text()
        save_shortcuts(window, pass_layer="Ctrl+P", fail_layer="F2")
        assert "Ctrl+P" in window.issue_panel.pass_btn.text()
        assert "F2" in window.issue_panel.fail_btn.text()
        save_shortcuts(window, pass_layer="Return", fail_layer="/")
        assert "Enter" in window.issue_panel.pass_btn.text()
        assert "/" in window.issue_panel.fail_btn.text()

        # 预加载状态标签：两阶段独立显示
        # （图像预加载=阶段A / 图层预热=阶段B / 双完成后切换零等待）
        assert window.preload_label.text() != "", "预加载标签应有内容"
        deadline = time.time() + 30
        while (
            window.preload_label.text() != "图像预加载完成"
            or window.warmup_label.text() != "图层预热完成"
        ) and time.time() < deadline:
            app.processEvents()
            time.sleep(0.02)
        assert window.preload_label.text() == "图像预加载完成"
        assert window.warmup_label.text() == "图层预热完成"
        # 当前文件全部图层视觉边界已预热（←→ 图层切换零等待）
        assert all(
            info.has_visual_bounds() for info in window.current_doc.layers
        )

        # Enter → 通过并跳到下一个未监制
        window.mark_pass()
        app.processEvents()
        assert window.task.status_of("001.psd", ids[0]) == PASSED
        assert window.task.current_layer == ids[1]
        # 切到下一个图层 → 视觉中心定位 + 按比例缩放（需求 §17、§20）
        info_next = window.current_doc.layers[1]
        vb_next = layer_visual_bounds(info_next)
        cx_next, cy_next = layer_visual_center(info_next)
        assert abs(window.viewer.camera.center_x - cx_next) < 1.0
        assert abs(window.viewer.camera.center_y - cy_next) < 1.0
        assert window.viewer.camera.zoom > 0.0
        if vb_next is not None:
            expect_next = fit_zoom(
                vb_next,
                (window.viewer.width(), window.viewer.height()),
                window.settings.layer_display_ratio,
            )
            assert window.viewer.camera.zoom == expect_next

        # / → 未通过，停留在当前图层
        window.mark_fail()
        app.processEvents()
        assert window.task.status_of("001.psd", ids[1]) == FAILED
        assert window.task.current_layer == ids[1]
        assert "未通过" in window.issue_panel.hint_label.text()
        assert window.focusWidget() is window.viewer

        # 方式 B：拖框 → 问题对话框（patched）→ 问题入库 + 红框世界坐标
        with patch.object(
            IssueDialog, "exec", return_value=IssueDialog.DialogCode.Accepted
        ), patch.object(
            IssueDialog, "result_values", return_value=("字体选择错误", "这里应使用 Bold")
        ):
            window.viewer.rect_drawn.emit(40, 60, 120, 60)
        assert len(window.task.issues) == 1
        issue = window.task.issues[0]
        assert issue.issue_no == 1
        assert issue.rect == (40.0, 60.0, 120.0, 60.0)
        assert _visible_issue_indexes(window.viewer, [issue.rect]) == {0}

        # 方式 A：快捷键类型 → pending → 拖框 → 问题入库（需求 §35、§37）
        _press_issue_shortcut(window, "居中")
        assert window.viewer.pending_type == "居中"
        with patch.object(
            IssueDialog, "exec", return_value=IssueDialog.DialogCode.Accepted
        ), patch.object(
            IssueDialog, "result_values", return_value=("居中", "")
        ):
            window.viewer.issue_drawn.emit("居中", 60, 240, 140, 60)
        assert len(window.task.issues) == 2
        assert window.task.issues[1].type == "居中"

        # Enter on FAILED → 保持未通过，跳到下一个未监制（需求 §38）
        window.mark_pass()
        assert window.task.status_of("001.psd", ids[1]) == FAILED
        assert window.task.current_layer == ids[2]
        assert len(window.task.issues_for("001.psd", ids[1])) == 2

        # ← → 图层导航
        window.prev_layer()
        assert window.position.index == 1
        window.next_layer()
        assert window.position.index == 2

        # Esc 取消 pending 批注操作（需求 §30）
        window.viewer.set_pending_type("错字")
        assert window.viewer.pending_type == "错字"
        window.cancel_operation()
        assert window.viewer.pending_type is None

        # 两阶段完成后应能同步切到邻页，使用后台转换好的首帧。
        with patch.object(window.viewer, "inject_qimage", wraps=window.viewer.inject_qimage) as inject:
            for name in ("002.psd", "003.psd"):
                window.next_psd()
                assert window.position.file == name
                assert window.position.index == 0 and window.current_doc.layers[0].has_visual_bounds()
                assert any(
                    call.args[0] is window.current_doc and call.args[1] == "merged"
                    for call in inject.call_args_list
                )
        window.prev_psd()
        assert window.position.file == "002.psd" and window.position.index == 0
        window.prev_psd()
        _wait_for_file(window, "001.psd")

        # Space 自动对比：merged ↔ bg 闪切
        window.toggle_compare()
        assert window.action_compare.isChecked()
        seen = set()
        for _ in range(10):
            seen.add(window.viewer.source)
            app.processEvents()
            time.sleep(0.12)
        assert "bg" in seen and "merged" in seen
        window.toggle_compare()
        assert not window.action_compare.isChecked()
        assert window.viewer.source == "merged"  # 停止后恢复 Original（需求 §26）

        # 保存 + 磁盘校验
        window.save_task()
        progress = persistence.progress_path_for_folder(folder)
        assert progress.exists()
        loaded = persistence.load_task(progress)
        assert loaded.schema_version == 1
        assert loaded.status_of("001.psd", ids[0]) == PASSED
        assert loaded.status_of("001.psd", ids[1]) == FAILED
        assert len(loaded.issues) == 2
        _close_window(window)
        app.processEvents()

        # ---- 重启恢复（需求 §6：自动恢复进度，无需手动加载） ----
        sm2 = SettingsManager(root / "settings2.json")
        window2 = MainWindow(sm2)
        cleanup.callback(window2.close)
        window2.resize(1200, 800)
        window2.show()
        app.processEvents()
        with patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ):
            window2.open_folder(folder)
        _wait_for_task(window2)
        app.processEvents()

        assert window2.task.task_id == loaded.task_id  # 恢复的是同一个任务
        assert window2.position.file == "001.psd"
        assert window2.position.index == 2  # 上次工作位置
        assert window2.task.status_of("001.psd", ids[0]) == PASSED
        assert window2.task.status_of("001.psd", ids[1]) == FAILED
        assert len(window2.task.issues_for("001.psd", ids[1])) == 2

        # 生成返修单（关掉选项窗口）：后台线程 + 进度框，避免大批量任务冻结界面
        with patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ):
            window2.settings.report_show_options = False
            window2.generate_report_dialog()
            assert not window2.action_report.isEnabled()
            assert _visible_progress(window2, "生成返修单") is not None
            _wait_for_report(window2)
        out = folder / "chapter01.pdf"
        assert out.exists() and out.stat().st_size > 1000
        with open(out, "rb") as f:
            assert f.read(5) == b"%PDF-"

        _close_window(window2)
        app.processEvents()

    print("PASS test_full_workflow")


def test_compare_controller_unit() -> None:
    """CompareController：频率换算、间隔设置、手动切换、打断。"""
    from mangaproof.compare.controller import (
        BG_ONLY,
        DEFAULT_SPEED_HZ,
        ORIGINAL,
        CompareController,
        hz_to_interval_ms,
    )

    # 档位 → 每张停留时长（均为整数毫秒）
    assert hz_to_interval_ms(1) == 1000
    assert hz_to_interval_ms(2) == 500
    assert hz_to_interval_ms(4) == 250
    assert hz_to_interval_ms(5) == 200
    assert hz_to_interval_ms(8) == 125

    c = CompareController()
    assert c.interval_ms == hz_to_interval_ms(DEFAULT_SPEED_HZ)
    c.set_interval_ms(200)
    assert c.interval_ms == 200
    c.set_interval_ms(0)   # 下限钳制
    assert c.interval_ms == 1

    # 手动挡：swap_once 不启动定时器
    assert c.display_state == ORIGINAL
    c.swap_once()
    assert c.display_state == BG_ONLY and not c.is_running
    c.swap_once()
    assert c.display_state == ORIGINAL

    # interrupt：手动挡下强制回原图
    c.swap_once()
    c.interrupt()
    assert c.display_state == ORIGINAL and not c.is_running

    # interrupt：自动挡运行中 → 停止并回原图
    c.set_interval_ms(250)
    c.start()
    assert c.is_running
    c.interrupt()
    assert not c.is_running and c.display_state == ORIGINAL

    print("PASS test_compare_controller_unit")


def test_settings_compare_options() -> None:
    """设置对话框：对比模式/速度档位、手动挡灰显速度、应用与恢复默认。"""
    from mangaproof.config.settings import Settings
    from mangaproof.ui.settings_dialog import SettingsDialog

    dialog = SettingsDialog(Settings())
    compare = dialog.pages["compare"]
    # 默认：自动模式，速度=正常 4 次/秒
    assert compare.compare_mode_combo.currentData() == "auto"
    assert compare.compare_speed_combo.isEnabled()
    assert compare.compare_speed_combo.currentData() == 4
    assert "4 次/秒（每张 250ms）" in compare.compare_speed_combo.currentText()

    # 切手动挡 → 速度灰显
    compare.compare_mode_combo.setCurrentIndex(
        compare.compare_mode_combo.findData("manual")
    )
    assert not compare.compare_speed_combo.isEnabled()

    s = Settings()
    dialog.apply_to(s)
    assert s.compare_mode == "manual"

    # 自动挡选 8 次/秒 → 应用到设置
    compare.compare_mode_combo.setCurrentIndex(
        compare.compare_mode_combo.findData("auto")
    )
    assert compare.compare_speed_combo.isEnabled()
    compare.compare_speed_combo.setCurrentIndex(
        compare.compare_speed_combo.findData(8)
    )
    s2 = Settings()
    dialog.apply_to(s2)
    assert s2.compare_mode == "auto" and s2.compare_speed_hz == 8

    # 恢复默认 → 自动 + 4 次/秒
    dialog.reset_btn.click()
    s3 = Settings()
    dialog.apply_to(s3)
    assert s3.compare_mode == "auto" and s3.compare_speed_hz == 4

    # 自定义速度（档位外数值）也能回显选中
    compare.compare_speed_combo.setCurrentIndex(
        compare.compare_speed_combo.findData(8)
    )
    s_custom = Settings()
    s_custom.compare_speed_hz = 3
    dialog2 = SettingsDialog(s_custom)
    assert dialog2.pages["compare"].compare_speed_combo.currentData() == 3
    s_custom_out = Settings()
    dialog2.apply_to(s_custom_out)
    assert s_custom_out.compare_speed_hz == 3

    print("PASS test_settings_compare_options")


def test_compare_manual_mode_workflow() -> None:
    """手动挡：Space/按钮按一下切一次；Esc、通过等操作打断并强制回原图。"""
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as cleanup:
        root = Path(tmp)
        folder = _copy_fixtures(root / "chapter01")

        sm = SettingsManager(root / "settings.json")
        sm.settings.compare_mode = "manual"
        window = MainWindow(sm)
        cleanup.callback(_close_window, window)
        window.resize(1200, 800)
        window.show()
        app.processEvents()

        # 工具栏按钮文案随模式变化
        assert window.action_compare.text() == "对比切换 (Space)"

        with patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ):
            window.open_folder(folder)
        _wait_for_task(window)
        app.processEvents()

        # 等待背景图预热（对比依赖 bg 图）
        doc = window.current_doc
        assert _pump_until(lambda: doc.has_bg() and doc.bg_image() is not None, 30)
        window.activateWindow()
        app.processEvents()

        # 快捷键：按一下切一次，无运行状态
        assert window.viewer.source == "merged"
        QTest.keyClick(window, Qt.Key.Key_Space)
        assert window.viewer.source == "bg"
        assert not window.action_compare.isChecked()
        QTest.keyClick(window, Qt.Key.Key_Space)
        assert window.viewer.source == "merged"

        # 工具栏按钮点击：切换一次且不保持勾选
        window.action_compare.trigger()
        app.processEvents()
        assert window.viewer.source == "bg"
        assert not window.action_compare.isChecked()

        # 打断：Esc 回原图
        QTest.keyClick(window, Qt.Key.Key_Escape)
        assert window.viewer.source == "merged"

        # 打断：通过当前图层（mark_pass）回原图
        QTest.keyClick(window, Qt.Key.Key_Space)
        assert window.viewer.source == "bg"
        window.mark_pass()
        assert window.viewer.source == "merged"

        # 切回自动挡：按钮文案与 Space 行为恢复自动闪切
        save_settings(window, lambda d: choose(d.pages["compare"].compare_mode_combo, "auto"))
        assert window.action_compare.text() == "自动对比 (Space)"
        QTest.keyClick(window, Qt.Key.Key_Space)
        assert window.action_compare.isChecked()
        QTest.keyClick(window, Qt.Key.Key_Space)
        assert not window.action_compare.isChecked()
        assert window.viewer.source == "merged"

    print("PASS test_compare_manual_mode_workflow")


def test_split_mode_workflow() -> None:
    """左右并排：启动即分屏、Space 静默、左 bg / 右 merged、切回闪切恢复。

    2026-10 第二种对比形态。用真实夹具验证阶段 B 的 bg 注入：
    打开文件时左栏先回退 merged，bg 就绪后应自动切到原图。
    """
    from threading import Event

    from mangaproof.compare.controller import CompareController
    from mangaproof.ui.split_view import SplitLayout

    with tempfile.TemporaryDirectory() as tmp, ExitStack() as cleanup:
        root = Path(tmp)
        folder = _copy_fixtures(root / "chapter01")

        sm = SettingsManager(root / "settings.json")
        sm.settings.compare_form = "split"
        window = MainWindow(sm)
        cleanup.callback(window.close)
        window.resize(1200, 800)
        window.show()
        app.processEvents()
        viewer = window.viewer

        def pane_colors():
            # 夹具 001.psd 的 (100, 90) 在背景和成品上颜色不同。放大后取两栏中心，
            # 避免缩小插值、奇数栏宽取整或边缘虚线影响读色。
            viewer.camera.center_on(100.5, 90.5)
            viewer.camera.zoom = 8.0
            image = viewer.grab().toImage()
            scale = image.devicePixelRatio()
            layout = SplitLayout()
            divider = layout.divider(viewer.width(), viewer.height())
            centers = (divider.left() / 2, (viewer.width() + divider.right()) / 2)
            return tuple(image.pixelColor(int(x * scale), image.height() // 2) for x in centers)

        release = Event()
        cleanup.callback(release.set)
        prepare_bg = PSDDocument.prepare_bg

        def delayed_bg(doc):
            release.wait(15)
            prepare_bg(doc)

        with (
            patch.object(PSDDocument, "prepare_bg", delayed_bg),
            patch.object(viewer, "inject_qimage", wraps=viewer.inject_qimage) as inject,
            patch.object(QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok),
        ):
            window.open_folder(folder)
            _wait_for_task(window)
            app.processEvents()
            doc = window.current_doc
            assert not doc.has_bg()
            merged = QColor(*doc.merged_np()[90, 100].tolist())
            assert pane_colors() == (merged, merged)
            release.set()
            assert _pump_until(
                lambda: any(c.args[:2] == (doc, "bg") for c in inject.call_args_list), 10
            ), "后台准备完成后应将背景图传给画布"

        assert window.settings.compare_form == "split"
        assert viewer.split_mode
        assert not window.action_compare.isEnabled(), "并排下工具栏仅置灰"
        assert "对比" not in window.hint_label.text()
        assert doc.has_bg() and doc.bg_image() is not None
        x, y, pixels = doc.bg_image()
        bg = QColor(*pixels[90 - y, 100 - x].tolist())
        assert bg != merged
        assert pane_colors() == (bg, merged)

        # 背景就绪后再按 Space，排除因背景缺失而无法对比的情况。
        window.activateWindow()
        app.processEvents()
        # 分屏会忽略闪切画面并清掉工具栏勾选，因此还要验证控制器没有启动。
        controller = window.findChild(CompareController)
        running = QSignalSpy(controller.running_changed)
        QTest.keyClick(window, Qt.Key.Key_Space)
        assert running.count() == 0
        assert not window.action_compare.isChecked()
        assert viewer.split_mode
        assert pane_colors() == (bg, merged)

        save_settings(window, lambda d: choose(d.pages["compare"].compare_form_combo, "flash"))
        assert not viewer.split_mode
        assert window.action_compare.isEnabled()
        assert "对比" in window.hint_label.text()
        QTest.keyClick(window, Qt.Key.Key_Space)
        assert running.count() == 1 and running.at(0) == [True]

        save_settings(window, lambda d: choose(d.pages["compare"].compare_form_combo, "split"))
        assert running.count() == 2 and running.at(1) == [False]
        assert viewer.split_mode
        assert not window.action_compare.isEnabled()
        assert pane_colors() == (bg, merged)

    print("PASS test_split_mode_workflow")


def test_settings_keybindings_subdialog(dialog_parent) -> None:
    """核心功能快捷键子对话框：只编辑核心功能；恢复默认不含问题类型方案。"""
    from PySide6.QtWidgets import QTableWidget

    from mangaproof.config.settings import (
        DEFAULT_KEYBINDINGS,
        DEFAULT_WHEEL_MODE,
        Settings,
    )
    from mangaproof.ui.settings_dialog import KeybindingsDialog, SettingsDialog

    s = Settings()
    # 未打开子对话框 → 主对话框 apply 不动快捷键
    dlg = SettingsDialog(s, parent=dialog_parent)
    dlg.apply_to(s)
    assert s.keybindings["prev_psd"] == "Up"

    # 子对话框只包含核心功能（含自定义批注），不再有问题类型表
    kb = KeybindingsDialog(s, parent=dialog_parent)
    assert kb.findChildren(QTableWidget) == [kb.core_table]
    custom = binding_editor(kb, "自定义批注")
    assert custom.keySequence().toString() == DEFAULT_KEYBINDINGS["custom_comment"]
    binding_editor(kb, "上一个 PSD").setKeySequence(QKeySequence("F1"))
    kb.apply_to(s)
    assert s.keybindings["prev_psd"] == "F1"
    assert s.issue_scheme == "常见问题"

    # 子对话框内恢复默认快捷键
    kb.reset_btn.click()
    kb.apply_to(s)
    assert s.keybindings["prev_psd"] == DEFAULT_KEYBINDINGS["prev_psd"]
    assert s.keybindings["custom_comment"] == DEFAULT_KEYBINDINGS["custom_comment"]

    # 主对话框"恢复默认设置"→ apply 后核心快捷键回默认、方案回到默认官方方案
    s2 = Settings()
    s2.keybindings["prev_psd"] = "F2"
    s2.keybindings["custom_comment"] = "F4"
    s2.issue_scheme = "问题大类"
    dlg2 = SettingsDialog(s2, parent=dialog_parent)
    dlg2.reset_btn.click()
    dlg2.apply_to(s2)
    assert s2.keybindings["prev_psd"] == DEFAULT_KEYBINDINGS["prev_psd"]
    assert s2.keybindings["custom_comment"] == DEFAULT_KEYBINDINGS["custom_comment"]
    assert s2.issue_scheme == "常见问题"

    # 主对话框接受过子对话框 → apply 写回子对话框修改
    s3 = Settings()
    dlg3 = SettingsDialog(s3, parent=dialog_parent)

    def edit_next(kb):
        binding_editor(kb, "下一个 PSD").setKeySequence(QKeySequence("F3"))
        kb.accept()
        return kb.result()

    with patch.object(KeybindingsDialog, "exec", edit_next):
        dlg3.shortcuts.kb_button.click()
    dlg3.apply_to(s3)
    assert s3.keybindings["next_psd"] == "F3"

    # 主对话框 Cancel（不 apply）→ 设置不变
    s4 = Settings()
    dlg4 = SettingsDialog(s4, parent=dialog_parent)
    with patch.object(KeybindingsDialog, "exec", edit_next):
        dlg4.shortcuts.kb_button.click()
    dlg4.reject()
    assert s4.keybindings["next_psd"] == DEFAULT_KEYBINDINGS["next_psd"]

    # 滚轮模式下拉框：默认上下移动；切换缩放后 apply 写回；恢复默认复位
    s5 = Settings()
    assert s5.wheel_mode == DEFAULT_WHEEL_MODE == "pan"
    dlg5 = SettingsDialog(s5, parent=dialog_parent)
    zidx = dlg5.shortcuts.wheel_mode_combo.findData("zoom")
    assert zidx >= 0
    dlg5.shortcuts.wheel_mode_combo.setCurrentIndex(zidx)
    dlg5.apply_to(s5)
    assert s5.wheel_mode == "zoom"
    dlg5.reset_btn.click()
    dlg5.apply_to(s5)
    assert s5.wheel_mode == DEFAULT_WHEEL_MODE

    print("PASS test_settings_keybindings_subdialog")


def test_report_dialog_hide_clean_option() -> None:
    """生成对话框：总览隐藏干净页默认开启；改选后写回设置并持久化。"""
    from mangaproof.config.settings import Settings

    assert Settings().report_hide_clean_files is True, "默认开启"
    dialog = ReportDialog("n", "task", False, None, hide_clean_files=True)
    assert dialog.hide_clean_files() is True
    dialog.hide_clean_check.setChecked(False)
    assert dialog.hide_clean_files() is False

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        folder = _copy_fixtures(root / "chapter01")
        sm = SettingsManager(root / "settings.json")
        window = MainWindow(sm)
        window.resize(1200, 800)
        window.show()
        app.processEvents()
        with patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ):
            window.open_folder(folder)
        _wait_for_task(window)
        ids = [info.id for info in window.current_doc.layers]
        window.task.set_status("001.psd", ids[1], FAILED)
        window.task.add_issue("001.psd", ids[1], "dialogue_01", "漏字", "", (10, 10, 40, 40))

        def accept_and_uncheck(dialog_self):
            assert dialog_self.hide_clean_check.isChecked(), "对话框应预填设置值"
            dialog_self.hide_clean_check.setChecked(False)
            return ReportDialog.DialogCode.Accepted

        out = folder / "chapter01.pdf"
        with patch.object(ReportDialog, "exec", accept_and_uncheck), patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ):
            assert window.settings.report_show_options is True, "默认弹选项窗口"
            window.generate_report_dialog()
            assert _visible_progress(window, "生成返修单") is not None
            _wait_for_report(window)

        assert out.exists() and out.stat().st_size > 1000
        assert window.settings.report_hide_clean_files is False, "选择应写回设置"
        assert SettingsManager(root / "settings.json").settings.report_hide_clean_files is False

        _close_window(window)
        app.processEvents()

    print("PASS test_report_dialog_hide_clean_option")


def test_report_options_switch_controls_dialog() -> None:
    """设置「生成返修单前显示选项窗口」：手动与自动两条路径共用同一个开关。

    - 关：手动 (Ctrl+R) 不弹窗，直接用设置里的名称 / 页面图像格式生成；
    - 开：完成监制后的自动生成前弹窗，窗口顶部给出「已完成」告知（替代原先
      单独弹的那个完成提示框）；点取消则不生成，且不会自动重来。
    """

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)

        # ① 关掉开关：手动触发不弹窗，按设置里的名称与格式直接生成
        folder_off = _copy_fixtures(root / "off")
        sm_off = SettingsManager(root / "off" / "settings.json")
        sm_off.settings.report_show_options = False
        sm_off.settings.report_name = "custom_report"
        sm_off.settings.report_image_format = "jpeg"

        window = MainWindow(sm_off)
        window.resize(1200, 800)
        window.show()
        app.processEvents()
        with patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ):
            window.open_folder(folder_off)
        _wait_for_task(window)

        shown: list = []

        def record_exec(dialog_self):
            shown.append(dialog_self)
            return ReportDialog.DialogCode.Accepted

        with patch.object(ReportDialog, "exec", record_exec), patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ):
            window.generate_report_dialog()
            assert shown == [], "关掉开关后不应弹选项窗口"
            assert _visible_progress(window, "生成返修单") is not None, "应直接进入后台生成"
            _wait_for_report(window)
        out = folder_off / "custom_report.pdf"
        assert out.exists() and out.stat().st_size > 1000, out

        _close_window(window)
        app.processEvents()

        # ② 开着开关：完成监制后的自动生成先弹选项窗口，并承担完成告知
        folder_on = _copy_fixtures(root / "on")
        sm_on = SettingsManager(root / "on" / "settings.json")
        assert sm_on.settings.report_show_options is True
        window2 = MainWindow(sm_on)
        window2.resize(1200, 800)
        window2.show()
        app.processEvents()
        with patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ):
            window2.open_folder(folder_on)
        _wait_for_task(window2)
        _open_and_prepare_completion(window2)

        notes: list = []

        def reject_with_note(dialog_self):
            notes.append(dialog_self.note_label.text())
            return ReportDialog.DialogCode.Rejected

        with patch.object(ReportDialog, "exec", reject_with_note), patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ) as info:
            window2.mark_pass()
            app.processEvents()
            assert info.call_count == 0, "选项窗口接手完成告知，不再弹提示框"
            assert len(notes) == 1 and "已检查完成" in notes[0], notes
            assert window2.action_report.isEnabled()
            assert _visible_progress(window2, "生成返修单") is None, "取消后不生成"

            # 取消后不自动重来：再按 Enter 不会重新弹窗、也不会生成
            window2.mark_pass()
            app.processEvents()
            assert len(notes) == 1, notes
            assert window2.action_report.isEnabled()
            assert _visible_progress(window2, "生成返修单") is None

        _close_window(window2)
        app.processEvents()

    print("PASS test_report_options_switch_controls_dialog")


def test_report_show_options_setting_roundtrip() -> None:
    """新开关的默认值、设置对话框读写与落盘往返（缺失键回落到默认开）。"""
    import json

    from mangaproof.config.settings import Settings
    from mangaproof.ui.settings_dialog import SettingsDialog

    assert Settings().report_show_options is True, "默认要弹选项窗口"

    dlg = SettingsDialog(Settings())
    try:
        assert dlg.pages["report"].report_options_check.isChecked() is True
        dlg.pages["report"].report_options_check.setChecked(False)
        out = Settings()
        dlg.apply_to(out)
        assert out.report_show_options is False
    finally:
        dlg.deleteLater()

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "settings.json"
        sm = SettingsManager(path)
        sm.settings.report_show_options = False
        sm.save()
        assert SettingsManager(path).settings.report_show_options is False

        # 旧配置文件里没有这个键 → 用默认值（开），不能让老用户静默失去弹窗
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload.pop("report_show_options")
        path.write_text(json.dumps(payload), encoding="utf-8")
        assert SettingsManager(path).settings.report_show_options is True

    print("PASS test_report_show_options_setting_roundtrip")


def _open_and_prepare_completion(window: MainWindow) -> None:
    """沿用真实翻页、选层入口，只有最后一页的最后一层待监制。"""
    task = window.task
    for index, record in enumerate(task.files):
        if index:
            window.next_psd()
        assert _pump_until(lambda: task.current_file == record.relative_path)
        layers = window.current_doc.layers
        reviewed = layers[:-1] if index == len(task.files) - 1 else layers
        for layer in reviewed:
            task.set_status(record.relative_path, layer.id, PASSED)
    window.layer_panel.list_widget.setCurrentRow(len(layers) - 1)
    assert _pump_until(lambda: task.current_layer == layers[-1].id)
    assert task.status_of(task.current_file, task.current_layer) == UNREVIEWED


def test_completion_auto_report_once() -> None:
    """全部监制完成后按设置自动生成返修单：默认开、只触发一次、改动后可再次触发。

    默认还开着「生成返修单前显示选项窗口」：完成告知由选项窗口顶部的绿字承担，
    这里不再先弹「监制完成」提示框（需求 §86.3：完成流程只打断一次）；
    关掉选项窗口（或关掉自动生成）时提示框回来。
    """
    from mangaproof.config.settings import Settings

    defaults = Settings()
    assert defaults.generate_pdf_on_complete is True, "默认要自动生成"
    assert defaults.report_show_options is True, "默认要弹选项窗口"

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        folder = _copy_fixtures(root / "chapter01")
        window = MainWindow(SettingsManager(root / "settings.json"))
        window.resize(1200, 800)
        window.show()
        app.processEvents()
        with patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ):
            window.open_folder(folder)
        _wait_for_task(window)
        _open_and_prepare_completion(window)

        def annotate(offset, comment):
            with patch.object(
                IssueDialog, "exec", return_value=IssueDialog.DialogCode.Accepted
            ), patch.object(IssueDialog, "result_values", return_value=("漏字", comment)):
                window.viewer.rect_drawn.emit(offset, offset, 40, 40)
            assert window.task.status_of(window.task.current_file, window.task.current_layer) == FAILED
            assert window.task.issues[-1].comment == comment

        notes = []

        def accept_options(dialog):
            notes.append(dialog.note_label.text())
            return ReportDialog.DialogCode.Accepted

        # 记录实际选项框和生成请求，仅在生成 PDF 时模拟取消。
        with patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ) as info, patch.object(ReportDialog, "exec", accept_options), patch(
            "mangaproof.ui.report_worker.generate_report", side_effect=ReportCancelled
        ) as generate:
            # Enter（mark_pass）完成最后一个图层 → 直接进选项窗口，不再弹完成提示框
            window.mark_pass()
            _wait_for_report(window)
            assert info.call_count == 0, "选项窗口接手告知，不应再弹提示框"
            assert len(notes) == generate.call_count == 1 and "已检查完成" in notes[0]

            # 再按 Enter：不重复弹窗、生成或标成未保存
            assert window.save_task()
            window.mark_pass()
            _wait_for_report(window)
            assert info.call_count == 0 and len(notes) == generate.call_count == 1
            assert window.save_label.text().startswith("已保存")

            # 内容又变了（补问题）→ 复位，再完成时重新生成
            window.statusBar().clearMessage()
            annotate(10, "补一条")
            assert "所有图层已检查" not in window.statusBar().currentMessage()
            assert len(notes) == generate.call_count == 1 and info.call_count == 0
            window.mark_pass()
            _wait_for_report(window)
            assert info.call_count == 0 and len(notes) == generate.call_count == 2
            assert "已检查完成" in notes[1]

            # 关掉自动生成 → 没有任何窗口会告知完成，提示框回来、不生成
            window.settings.generate_pdf_on_complete = False
            annotate(20, "再来一条")
            window.mark_pass()
            _wait_for_report(window)
            assert info.call_count == 1, info.call_count
            assert len(notes) == generate.call_count == 2

            # 恢复自动生成但关掉选项窗口 → 提示框告知 + 直接生成（不再弹窗）
            window.settings.generate_pdf_on_complete = True
            window.settings.report_show_options = False
            annotate(30, "第三条")
            window.mark_pass()
            _wait_for_report(window)
            assert info.call_count == 2, info.call_count
            assert len(notes) == 2 and generate.call_count == 3

            # 不变的编辑不重新完成，改动或删除后下次 Enter 各完成一次。
            panel = window.issue_panel
            issue = window.task.issues[-1]
            with patch.object(IssueDialog, "exec", return_value=IssueDialog.DialogCode.Accepted):
                panel.edit_issue_requested.emit(issue.issue_id)
                window.mark_pass()
                _wait_for_report(window)
                assert info.call_count == 2 and generate.call_count == 3
                with patch.object(IssueDialog, "result_values", return_value=("漏字", "")):
                    panel.edit_issue_requested.emit(issue.issue_id)
                assert info.call_count == 2 and generate.call_count == 3
                window.mark_pass()
                _wait_for_report(window)
                assert info.call_count == 3 and generate.call_count == 4
            panel.delete_issue_requested.emit(issue.issue_id)
            assert info.call_count == 3 and generate.call_count == 4
            window.mark_pass()
            _wait_for_report(window)
            assert info.call_count == 4 and generate.call_count == 5

        _close_window(window)
        app.processEvents()

    print("PASS test_completion_auto_report_once")


def test_completion_paths_from_panel_and_fail() -> None:
    """完成监制的各条路径：面板「通过」按钮同样触发；「/」只提示不打断标注。"""
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as cleanup:
        root = Path(tmp)
        folder = _copy_fixtures(root / "chapter01")
        window = MainWindow(SettingsManager(root / "settings.json"))
        cleanup.callback(_close_window, window)
        window.resize(1200, 800)
        window.show()
        app.processEvents()
        with patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ):
            window.open_folder(folder)
        _wait_for_task(window)
        # 本用例盯的是「完成提示框」这条路径：关掉选项窗口，完成告知才回到提示框
        # （开着时由选项窗口顶部绿字承担，见 test_completion_auto_report_once）
        window.settings.report_show_options = False

        def titles(mock) -> list:
            return [c.args[1] for c in mock.call_args_list if len(c.args) > 1]

        with (
            patch("mangaproof.ui.report_worker.generate_report", side_effect=ReportCancelled) as generate,
            patch.object(ReportDialog, "exec", return_value=ReportDialog.DialogCode.Rejected) as options,
        ):
            # 1) 最后一个图层用「/」标记未通过 → 不弹完成提示（继续拖框批注），
            #    只给状态栏提示；随后 Enter 才完成
            _open_and_prepare_completion(window)
            with patch.object(
                QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
            ) as info:
                window.mark_fail()
                app.processEvents()
                assert "监制完成" not in titles(info), "未通过时不应立即弹完成提示"
                assert "所有图层已检查" in window.statusBar().currentMessage()
                window.mark_pass()
                _wait_for_report(window)
                assert "监制完成" in titles(info), titles(info)
                assert generate.call_count == 1
                # 完成后重复标记，既没有可跳转的图层，也不应再次生成返修单。
                window.statusBar().clearMessage()
                window.mark_fail()
                assert window.issue_panel.hint_label.text() == ""
                assert "所有图层已检查" not in window.statusBar().currentMessage()
                window.mark_pass()
                _wait_for_report(window)
                assert window.issue_panel.hint_label.text() == ""
                assert titles(info) == ["监制完成"] and generate.call_count == 1

            # 2) 面板「✓ 通过」按钮完成最后一个图层 → 同样触发完成 + 自动生成
            with patch.object(
                QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
            ) as info2:
                panel = window.issue_panel
                key = window.task.current_file, window.task.current_layer
                panel.reset_btn.click()
                assert window.task.status_of(*key) == UNREVIEWED
                panel.pass_btn.click()
                _wait_for_report(window)
                assert window.task.status_of(*key) == PASSED
                assert titles(info2) == ["监制完成"]
                assert generate.call_count == 2
                window.statusBar().clearMessage()
                panel.fail_btn.click()
                assert window.task.status_of(*key) == FAILED
                assert panel.hint_label.text() == ""
                assert "所有图层已检查" in window.statusBar().currentMessage()
                assert info2.call_count == 1 and generate.call_count == 2
                panel.pass_btn.click()
                _wait_for_report(window)
                assert window.task.status_of(*key) == PASSED
                assert (window.task.current_file, window.task.current_layer) == key
                panel.pass_btn.click()
                _wait_for_report(window)
                assert titles(info2) == ["监制完成", "监制完成"]
                assert generate.call_count == 3 and not options.called

    print("PASS test_completion_paths_from_panel_and_fail")


def test_completed_layer_rejudged_from_panel(tmp_path) -> None:
    """完成后实际改判应重新告知一次。重复操作、取消和重开都不自动再试。"""
    from mangaproof.psd.layer_model import LayerInfo
    from tests.task_ui import StubDocument, open_stub

    window = MainWindow(SettingsManager(tmp_path / "settings.json"))
    layer = LayerInfo("1", "对白", (0, 0, 10, 10), True, "pixel")
    with (
        ExitStack() as cleanup,
        patch.object(QMessageBox, "information") as info,
        patch.object(ReportDialog, "exec", return_value=ReportDialog.DialogCode.Rejected) as options,
        patch("mangaproof.ui.report_worker.generate_report", side_effect=ReportCancelled) as generate,
    ):
        cleanup.callback(_close_window, window)
        window.show()
        open_stub(window, StubDocument([layer]))
        panel = window.issue_panel
        panel.fail_btn.click()
        options.assert_not_called()
        window.mark_pass()
        options.assert_called_once()
        assert window.task.status_of("001.psd", layer.id) == FAILED
        window.close_task()
        open_stub(window, StubDocument([layer]))
        panel.fail_btn.click()
        window.mark_pass()
        options.assert_called_once()
        generate.assert_not_called()

        # 重开已完成任务，面板将未通过改判为通过，重新生成一次。
        options.return_value = ReportDialog.DialogCode.Accepted
        panel.pass_btn.click()
        _wait_for_report(window)
        assert window.task.status_of("001.psd", layer.id) == PASSED
        assert options.call_count == 2
        generate.assert_called_once()
        assert window.save_task()
        panel.pass_btn.click()
        window.mark_pass()
        _wait_for_report(window)
        assert window.save_label.text().startswith("已保存")
        assert options.call_count == 2
        generate.assert_called_once()
        info.assert_not_called()


def test_panel_issue_edits_preserve_status_focus_and_number() -> None:
    """用真实对话框取值，检查空批注、取消、改判、删除及防抖写盘。"""

    def accept_comment(dialog):
        dialog.comment_edit.setPlainText("  补充说明  ")
        return IssueDialog.DialogCode.Accepted

    def clear_comment(dialog):
        dialog.type_combo.setCurrentIndex(dialog.type_combo.findData("居中"))
        dialog.comment_edit.setPlainText("   ")
        return IssueDialog.DialogCode.Accepted

    with tempfile.TemporaryDirectory() as tmp, patch.object(
        QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
    ):
        psd = Path(tmp) / "001.psd"
        shutil.copy2(DATA_DIR / psd.name, psd)
        window = MainWindow(SettingsManager(Path(tmp) / "settings.json"))
        window.settings.generate_pdf_on_complete = False
        window.show()
        try:
            window.open_single(psd)
            assert _pump_until(lambda: window.viewer.document is not None)
            task, panel = window.task, window.issue_panel
            key = task.current_file, task.current_layer
            panel.custom_btn.setFocus()
            with patch.object(IssueDialog, "exec", accept_comment):
                panel.custom_btn.click()
            assert window.focusWidget() is window.viewer
            assert task.status_of(*key) == FAILED
            (issue,) = task.issues_for(*key)
            assert issue.comment == "补充说明" and issue.rect == (0, 0, 0, 0)
            panel.pass_btn.setFocus()
            panel.pass_btn.click()
            assert (task.current_file, task.current_layer) == key
            assert task.status_of(*key) == PASSED
            assert window.focusWidget() is window.viewer
            assert "补充说明" in panel.issue_list.item(0).text()
            assert window.save_task()

            panel.issue_list.setFocus()
            with patch.object(IssueDialog, "exec", return_value=IssueDialog.DialogCode.Rejected) as dialog:
                panel.edit_issue_requested.emit("deleted")
                panel.delete_issue_requested.emit("deleted")
                assert not dialog.called
                panel.issue_list.itemDoubleClicked.emit(panel.issue_list.item(0))
                assert dialog.call_count == 1
            assert window.save_label.text().startswith("已保存")
            assert task.issues_for(*key)[0].comment == "补充说明"
            before = issue.to_dict()
            with patch.object(persistence, "save_task", wraps=persistence.save_task) as save:
                with patch.object(IssueDialog, "exec", clear_comment):
                    panel.issue_list.itemDoubleClicked.emit(panel.issue_list.item(0))
                assert window.focusWidget() is panel.issue_list
                assert panel.issue_list.item(0).text() == "#1 居中"
                assert window.save_label.text() == "未保存"
                assert not save.called
                assert _pump_until(lambda: window.save_label.text().startswith("已保存"))
                assert save.call_count == 1
            saved = persistence.load_task(window.progress_file_path())
            assert saved.status_of(*key) == PASSED
            assert saved.issues[0].to_dict() == {**before, "type": "居中", "comment": ""}

            panel.issue_list.setCurrentRow(0)
            panel.delete_btn.setFocus()
            panel.delete_btn.click()
            assert window.focusWidget() is panel.delete_btn
            assert task.status_of(*key) == PASSED
            assert panel.issue_list.count() == 0 and task.issues == []
            assert window.save_label.text() == "未保存"
            with patch.object(IssueDialog, "exec", accept_comment):
                window.viewer.rect_drawn.emit(1, 2, 3, 4)
            assert task.status_of(*key) == FAILED
            panel.reset_btn.click()
            assert task.status_of(*key) == UNREVIEWED
            assert panel.issue_list.count() == 0 and task.issues == []
            assert (task.current_file, task.current_layer) == key
        finally:
            _close_window(window)


def _visible_issue_indexes(viewer, rects):
    """适配所有候选矩形，检查四条边中点是否都显示问题红框。"""
    bounds = (
        min(x for x, y, w, h in rects), min(y for x, y, w, h in rects),
        max(x + w for x, y, w, h in rects), max(y + h for x, y, w, h in rects),
    )
    viewer.recenter_on_rect(bounds, 0.8)
    image = viewer.grab().toImage()
    scale = image.devicePixelRatio()

    def red(x, y):
        sx, sy = viewer.camera.world_to_screen(x, y, viewer.width(), viewer.height())
        return image.pixelColor(round(sx * scale), round(sy * scale)) == QColor(COLOR_FAIL)

    visible = set()
    for index, (x, y, w, h) in enumerate(rects):
        cx, cy = x + w / 2, y + h / 2
        if red(x, cy) and red(x + w, cy) and red(cx, y) and red(cx, y + h):
            visible.add(index)
    return visible


def test_issue_scope_setting_and_viewer() -> None:
    """问题红框显示范围：默认「当前页全部问题」，可切换为「仅当前图层」。"""
    from mangaproof.config.settings import DEFAULT_ISSUE_SCOPE, Settings
    from mangaproof.ui.settings_dialog import SettingsDialog

    # 设置项默认值与下拉框读写/复位
    s = Settings()
    assert s.issue_scope == DEFAULT_ISSUE_SCOPE == "page"
    dlg = SettingsDialog(s)
    display = dlg.pages["display"]
    assert display.issue_scope_combo.currentData() == "page"
    lidx = display.issue_scope_combo.findData("layer")
    assert lidx >= 0
    display.issue_scope_combo.setCurrentIndex(lidx)
    dlg.apply_to(s)
    assert s.issue_scope == "layer"
    dlg.reset_btn.click()
    dlg.apply_to(s)
    assert s.issue_scope == DEFAULT_ISSUE_SCOPE

    with tempfile.TemporaryDirectory() as tmp, ExitStack() as cleanup:
        root = Path(tmp)
        folder = _copy_fixtures(root / "chapter01")
        sm = SettingsManager(root / "settings.json")
        window = MainWindow(sm)
        cleanup.callback(_close_window, window)
        window.resize(1200, 800)
        window.show()
        app.processEvents()
        with patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ):
            window.open_folder(folder)
        _wait_for_task(window)

        # 分开画三个框，让同一页内的图层过滤能从画布像素直接区分。
        rects = [(10 + 60 * i, 10, 40, 40) for i in range(3)]
        for index, rect in enumerate(rects):
            layer = window.current_doc.layers[index]
            window.task.add_issue("001.psd", layer.id, layer.name, "漏字", "", rect)
        _select_layer(window, 1)
        assert _visible_issue_indexes(window.viewer, rects) == {0, 1, 2}
        _select_layer(window, 2)
        assert _visible_issue_indexes(window.viewer, rects) == {0, 1, 2}

        save_settings(window, lambda d: choose(d.pages["display"].issue_scope_combo, "layer"))
        assert SettingsManager(sm.path).settings.issue_scope == "layer"
        assert _visible_issue_indexes(window.viewer, rects) == {2}
        _select_layer(window, 0)
        assert _visible_issue_indexes(window.viewer, rects) == {0}

        save_settings(window, lambda d: choose(d.pages["display"].issue_scope_combo, "page"))
        assert _visible_issue_indexes(window.viewer, rects) == {0, 1, 2}

        # 翻到没有问题的页面，上一页的红框全部消失，问题数据保留。
        window.file_panel.set_current_row(2)
        _wait_for_file(window, "003.psd")
        app.processEvents()
        assert _visible_issue_indexes(window.viewer, rects) == set()
        assert len(window.task.issues) == 3

        assert SettingsManager(sm.path).settings.issue_scope == "page"

    print("PASS test_issue_scope_setting_and_viewer")


def _send_wheel(
    viewer: QWidget,
    angle: tuple[int, int] = (0, 0),
    pixel: tuple[int, int] = (0, 0),
    modifiers: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier,
) -> None:
    """构造真实 QWheelEvent 并同步派发。"""
    w, h = viewer.width(), viewer.height()
    ev = QWheelEvent(
        QPointF(w / 2.0, h / 2.0),  # pos
        QPointF(w / 2.0, h / 2.0),  # globalPos
        QPoint(*pixel),             # pixelDelta
        QPoint(*angle),             # angleDelta
        Qt.MouseButton.NoButton,
        modifiers,
        Qt.ScrollPhase.NoScrollPhase,
        False,                      # inverted
    )
    QApplication.sendEvent(viewer, ev)


def test_wheel_modes() -> None:
    """滚轮交互：裸滚轮默认上下平移/可设置切换为缩放；Ctrl=缩放；
    Alt=左右平移；触控板双指滚（pixelDelta）恒为双轴平移。"""
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as cleanup:
        root = Path(tmp)
        folder = _copy_fixtures(root / "chapter01")
        sm = SettingsManager(root / "settings.json")
        window = MainWindow(sm)
        cleanup.callback(_close_window, window)
        window.resize(1200, 800)
        window.show()
        app.processEvents()

        with patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ):
            window.open_folder(folder)
        _wait_for_task(window)
        app.processEvents()

        viewer = window.viewer
        cam = viewer.camera
        assert viewer.document is window.current_doc is not None

        cx0, cy0, zoom0 = cam.center_x, cam.center_y, cam.zoom

        # 默认：裸鼠标滚轮 → 上下平移，不缩放
        _send_wheel(viewer, angle=(0, 120))
        assert cam.zoom == zoom0
        assert cam.center_x == cx0
        assert cam.center_y < cy0  # 滚轮向上 → 视图向上

        # Ctrl+滚轮 → 缩放（锚点=视口中心 → 相机中心不动）
        cx1, cy1, zoom1 = cam.center_x, cam.center_y, cam.zoom
        _send_wheel(viewer, angle=(0, 120), modifiers=Qt.KeyboardModifier.ControlModifier)
        assert cam.zoom == pytest.approx(zoom1 * 1.25)
        assert cam.center_x == cx1 and cam.center_y == cy1

        # Alt+滚轮 → 左右平移（纵向刻度映射为横向）
        cx2, cy2, zoom2 = cam.center_x, cam.center_y, cam.zoom
        _send_wheel(viewer, angle=(0, 120), modifiers=Qt.KeyboardModifier.AltModifier)
        assert cam.zoom == zoom2
        assert cam.center_x < cx2
        assert cam.center_y == cy2

        # 设置切换：裸滚轮 → 缩放
        viewer.set_wheel_mode("zoom")
        cx3, cy3, zoom3 = cam.center_x, cam.center_y, cam.zoom
        _send_wheel(viewer, angle=(0, 120))
        assert cam.zoom == pytest.approx(zoom3 * 1.25)
        assert cam.center_x == cx3 and cam.center_y == cy3

        # 触控板双指滚（pixelDelta）：无论 wheel_mode 如何，恒为双轴平移
        cx4, cy4, zoom4 = cam.center_x, cam.center_y, cam.zoom
        _send_wheel(viewer, pixel=(100, 60))
        assert cam.zoom == zoom4
        assert cam.center_x < cx4 and cam.center_y < cy4

        # 恢复默认模式后，裸滚轮再次为上下平移
        viewer.set_wheel_mode("pan")
        cx5, cy5, zoom5 = cam.center_x, cam.center_y, cam.zoom
        _send_wheel(viewer, angle=(0, -120))
        assert cam.zoom == zoom5
        assert cam.center_x == cx5 and cam.center_y > cy5

    print("PASS test_wheel_modes")


def test_layer_outline_geometry_and_setting() -> None:
    """当前图层蓝色虚线边界框：几何按世界坐标 LTRB 映射 + 可关闭。

    历史缺陷：layer_visual_bounds() 返回 (left, top, right, bottom)，
    Viewer 却按 (x, y, w, h) 解包，右下角被画到 (left+right, top+bottom)——
    左上角正确、右下角严重外扩（bg 层因 left=top=0 恰好无误差而掩盖了问题）。
    """
    from mangaproof.camera.camera import Camera
    from mangaproof.camera.centering import layer_visual_bounds
    from mangaproof.config.settings import DEFAULT_SHOW_LAYER_OUTLINE, Settings
    from mangaproof.ui.settings_dialog import SettingsDialog
    from mangaproof.ui.viewer_widget import outline_screen_rect

    # 1) 纯几何：LTRB 的两个角点分别映射（zoom=2, center=(200,300), 视口 800x600）
    cam = Camera(center_x=200.0, center_y=300.0, zoom=2.0)
    rect = outline_screen_rect(cam, (100, 200, 300, 400), 800, 600)
    assert rect is not None
    x0, y0 = cam.world_to_screen(100, 200, 800, 600)
    x1, y1 = cam.world_to_screen(300, 400, 800, 600)
    assert (rect.left(), rect.top()) == (x0, y0)
    assert (rect.right(), rect.bottom()) == (x1, y1)
    assert (rect.width(), rect.height()) == (400.0, 400.0)   # (300-100)*2
    # 旧误解（x,y,w,h）会得到 (x0, y0, 300*2, 400*2)——右下角恰好翻倍
    assert rect.right() != x0 + 300 * 2 and rect.bottom() != y0 + 400 * 2
    # 退化输入不绘制
    assert outline_screen_rect(cam, None, 800, 600) is None
    assert outline_screen_rect(cam, (100, 200, 100, 400), 800, 600) is None
    assert outline_screen_rect(cam, (100, 200, 300, 200), 800, 600) is None

    # 2) 设置项：默认显示，对话框读写与复位
    s = Settings()
    assert s.show_layer_outline is DEFAULT_SHOW_LAYER_OUTLINE is True
    dlg = SettingsDialog(s)
    assert dlg.pages["display"].layer_outline_check.isChecked() is True
    dlg.pages["display"].layer_outline_check.setChecked(False)
    dlg.apply_to(s)
    assert s.show_layer_outline is False
    dlg.reset_btn.click()
    dlg.apply_to(s)
    assert s.show_layer_outline is DEFAULT_SHOW_LAYER_OUTLINE

    # 3) 端到端：真实窗口 → 虚线框随图层/设置更新
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as cleanup:
        root = Path(tmp)
        folder = _copy_fixtures(root / "chapter01")
        sm = SettingsManager(root / "settings.json")
        window = MainWindow(sm)
        cleanup.callback(_close_window, window)
        window.resize(1200, 800)
        window.show()
        app.processEvents()
        with patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ):
            window.open_folder(folder)
        _wait_for_task(window)
        _wait_for_file(window, "001.psd")
        app.processEvents()

        # 取一个 left/top 明显不为 0 的图层（对话气泡）
        doc = window.current_doc
        index = next(
            i for i, info in enumerate(doc.layers)
            if (vb := layer_visual_bounds(info)) and vb[0] > 0 and vb[1] > 0
        )
        info = doc.layers[index]
        _select_layer(window, index)
        app.processEvents()

        expected = layer_visual_bounds(info)
        assert window.viewer.layer_outline == expected
        # 世界坐标下右下角必须是 right/bottom，而不是 left+right/top+bottom
        left, top, right, bottom = expected
        assert window.viewer.layer_outline[2] == right < left + right
        assert window.viewer.layer_outline[3] == bottom < top + bottom

        # 绘制矩形：与视觉边界两端点对齐，且不超出画布
        vw, vh = window.viewer.width(), window.viewer.height()
        drawn = outline_screen_rect(window.viewer.camera, expected, vw, vh)
        assert drawn is not None
        cw, ch = doc.size
        canvas = outline_screen_rect(window.viewer.camera, (0, 0, cw, ch), vw, vh)
        assert canvas is not None
        assert drawn.width() <= canvas.width() + 1
        assert drawn.height() <= canvas.height() + 1

        # 关闭开关：立即不再绘制（定位行为不受影响）
        save_settings(window, lambda d: d.pages["display"].layer_outline_check.setChecked(False))
        assert SettingsManager(sm.path).settings.show_layer_outline is False
        assert window.viewer.layer_outline is None
        assert window.viewer.camera.zoom > 0
        # 切图层仍保持关闭
        _select_layer(window, (index + 1) % len(doc.layers))
        assert window.viewer.layer_outline is None

        # 重新打开：当前图层虚线框恢复
        save_settings(window, lambda d: d.pages["display"].layer_outline_check.setChecked(True))
        current = doc.layers[window.position.index]
        assert window.viewer.layer_outline == layer_visual_bounds(current)

        assert SettingsManager(sm.path).settings.show_layer_outline is True

    print("PASS test_layer_outline_geometry_and_setting")


def test_layer_outline_paint_path() -> None:
    """真实 paintEvent 像素校验：蓝虚线框画在视觉边界上，右下角不外扩。

    历史缺陷在绘制环节（把 LTRB 当 x,y,w,h），只看 _layer_outline 数据
    是抓不到的：这里把纯灰画布渲染出来，用蓝色像素的包围盒反推实际画的框。
    """
    import numpy as np
    from PySide6.QtGui import QImage

    from mangaproof.ui.viewer_widget import ViewerWidget

    class _FakeDoc:
        """仅够 Viewer 绘制用：纯灰 merged 画布，无 bg。"""

        def __init__(self, w: int, h: int):
            self._arr = np.full((h, w, 4), 128, dtype=np.uint8)

        def merged_np(self):
            return self._arr

        def bg_image(self):
            return None

    viewer = ViewerWidget()
    viewer.set_document(_FakeDoc(400, 600))
    viewer.resize(800, 600)
    # 视口 800x600、center=(200,300)、zoom=1 → 世界坐标 1:1 映射到屏幕
    viewer.camera.center_on(200.0, 300.0)
    viewer.camera.zoom = 1.0
    viewer.set_layer_outline((100, 200, 300, 400))
    app.processEvents()

    img: QImage = viewer.grab().toImage().convertToFormat(
        QImage.Format.Format_RGB32
    )
    assert (img.width(), img.height()) == (800, 600), (img.width(), img.height())
    buf = np.frombuffer(img.constBits(), dtype=np.uint8)
    buf = buf.reshape(img.height(), img.bytesPerLine() // 4, 4)[:, : img.width(), :]
    r, g, b = buf[:, :, 2], buf[:, :, 1], buf[:, :, 0]   # RGB32 内存序为 BGRA
    blue = (b > r + 40) & (b > 120)
    assert blue.any(), "未画出蓝色虚线框"
    ys, xs = np.nonzero(blue)
    bbox = (int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max()))

    def near(a, b_, tol=2):
        return abs(a - b_) <= tol

    # 期望：世界 (100,200)-(300,400) → 屏幕 (300,200)-(500,400)
    assert near(bbox[0], 300) and near(bbox[1], 200), bbox
    assert near(bbox[2], 500) and near(bbox[3], 400), bbox
    # 旧误解会画到 (300,200)-(600,600)：右下角必须明显更小
    assert bbox[2] < 550 and bbox[3] < 450, bbox

    # 关闭显示（outline=None）后不再有蓝色像素
    viewer.set_layer_outline(None)
    app.processEvents()
    img = viewer.grab().toImage().convertToFormat(QImage.Format.Format_RGB32)
    buf = np.frombuffer(img.constBits(), dtype=np.uint8)
    buf = buf.reshape(img.height(), img.bytesPerLine() // 4, 4)[:, : img.width(), :]
    r, g, b = buf[:, :, 2], buf[:, :, 1], buf[:, :, 0]
    assert not ((b > r + 40) & (b > 120)).any(), "关闭后仍有蓝色虚线框"

    print("PASS test_layer_outline_paint_path")


def test_settings_dialog_sidebar_layout() -> None:
    """设置对话框：左侧分类 + 每页独立滚动，底部按钮常驻；下拉框聚焦与否都不响应滚轮。

    历史问题：分组全部平铺，minimumSizeHint 高达 717px，768p 笔记本上
    按钮会被挤出屏幕且无法缩小。改成侧边栏后继续钉住：任何窗口高度下
    底部按钮都可见可点，内容只在分类页内部滚动。
    """
    from mangaproof.config.settings import Settings
    from mangaproof.ui.settings_dialog import SettingsDialog
    from mangaproof.ui.widgets import NoWheelComboBox

    # 带首次使用引导条（最挤的形态）压到最小尺寸
    dlg = SettingsDialog(Settings(), None, intro="首次使用：左侧是分类。")
    display = dlg.pages["display"]
    dlg.resize(640, 440)
    dlg.show()
    app.processEvents()

    # 1) 结构：五个分类各有自己的滚动区，控件在对应页里，底部按钮不在任何滚动区
    assert dlg.nav_list.count() == 5
    assert dlg.stack.count() == 5
    for key, page in dlg.pages.items():
        scroll = page.scroll
        assert page.isAncestorOf(scroll), key
        assert scroll.widget() is not None, key
        assert not scroll.isAncestorOf(dlg.button_box), key
    assert display.scroll.widget().isAncestorOf(display.ratio_combo)
    assert display.scroll.widget().isAncestorOf(display.layer_outline_check)
    assert dlg.pages["task"].scroll.widget().isAncestorOf(dlg.pages["task"].memory_policy_combo)
    assert dlg.pages["report"].scroll.widget().isAncestorOf(dlg.pages["report"].report_options_check)
    assert dlg.shortcuts.scroll.widget().isAncestorOf(dlg.shortcuts.kb_button)

    # 2) 小屏可用：最小尺寸下按钮完整可见
    assert dlg.minimumSizeHint().height() < 480, dlg.minimumSizeHint()
    assert dlg.button_box.geometry().bottom() <= dlg.height() + 1

    # 3) 再矮于最小尺寸（极端小屏，仅测试用）：按钮仍不跑出窗口，内容只在分类页内滚
    dlg.setMinimumSize(0, 0)
    dlg.resize(640, 300)
    app.processEvents()
    vbar = display.scroll.verticalScrollBar()
    assert vbar.maximum() > 0, "内容高于视口时分类页内应有滚动条"
    assert dlg.button_box.geometry().bottom() <= dlg.height() + 1
    vbar.setValue(vbar.maximum())
    app.processEvents()
    vp = display.scroll.viewport()
    # 滚到底时「本页最后一行」必须完整落在视口内。取最后一行而不是写死某个
    # 控件：设置项会随需求增加（2026-10-21 就在蓝框开关下面加了线宽下拉），
    # 写死控件的话每加一行这条用例都要返工。
    display_rows = [
        display.rows.itemAt(i).widget()
        for i in range(display.rows.count())
    ]
    last_row = [w for w in display_rows if w is not None][-1]
    assert 0 <= last_row.mapTo(vp, QPoint(0, 0)).y() < vp.height()

    # 4) 下拉框不响应滚轮：聚焦与否都不改值（原生 QComboBox 会直接改值）
    def wheel_event(dy: int = -120) -> QWheelEvent:
        p = QPointF(10.0, 10.0)
        return QWheelEvent(
            p, p, QPoint(0, 0), QPoint(0, dy),
            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase, False,
        )

    assert isinstance(display.ratio_combo, NoWheelComboBox)
    combo = display.issue_scope_combo
    for focused in (False, True):
        if focused:
            combo.setFocus()
            app.processEvents()
        else:
            combo.clearFocus()
            app.processEvents()
        assert combo.hasFocus() is focused
        before = combo.currentIndex()
        for dy in (-120, 120):          # 两个方向都不动
            ev = wheel_event(dy)
            QApplication.sendEvent(combo, ev)
            assert not ev.isAccepted(), f"应忽略滚轮（focused={focused}）"
            assert combo.currentIndex() == before, (focused, dy)

    # 对照：原生 QComboBox 未聚焦也会被滚轮改值（说明该保护确有作用）
    from PySide6.QtWidgets import QComboBox as _QComboBox

    plain = _QComboBox()
    plain.addItems(["a", "b", "c"])
    plain.clearFocus()
    ev = wheel_event()
    QApplication.sendEvent(plain, ev)
    assert ev.isAccepted() and plain.currentIndex() == 1

    # 键盘仍可正常改值（禁用滚轮不等于禁用该控件）
    combo.setFocus()
    app.processEvents()
    before = combo.currentIndex()
    QApplication.sendEvent(
        combo,
        QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Down, Qt.KeyboardModifier.NoModifier),
    )
    app.processEvents()
    assert combo.currentIndex() != before, "键盘方向键应仍可改值"

    dlg.close()
    app.processEvents()

    print("PASS test_settings_dialog_sidebar_layout")


def test_no_wheel_combo_app_wide() -> None:
    """全应用下拉框统一禁用滚轮改值：问题类型 / 返修单选项 / 主界面显示比例。"""
    from mangaproof.ui.dialogs import IssueDialog, ReportDialog
    from mangaproof.ui.widgets import NoWheelComboBox

    def wheel(combo, dy: int = -120) -> QWheelEvent:
        p = QPointF(10.0, 10.0)
        ev = QWheelEvent(
            p, p, QPoint(0, 0), QPoint(0, dy),
            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase, False,
        )
        QApplication.sendEvent(combo, ev)
        return ev

    def assert_wheel_inert(combo, focused: bool) -> None:
        if focused:
            combo.window().raise_()
            combo.window().activateWindow()
            app.processEvents()
            combo.setFocus()
        else:
            combo.clearFocus()
        app.processEvents()
        assert combo.hasFocus() is focused
        before = combo.currentIndex()
        for dy in (-120, 120):
            assert not wheel(combo, dy).isAccepted(), (type(combo).__name__, focused, dy)
            assert combo.currentIndex() == before, (type(combo).__name__, focused, dy)

    issue_dlg = IssueDialog(["漏字", "错字", "其他"])
    report_dlg = ReportDialog("返修单", "chapter01", False)
    issue_dlg.show()
    report_dlg.show()
    app.processEvents()
    assert isinstance(issue_dlg.type_combo, NoWheelComboBox)
    assert isinstance(report_dlg.image_format_combo, NoWheelComboBox)
    assert isinstance(report_dlg.quality_combo, NoWheelComboBox)
    for combo in (issue_dlg.type_combo, report_dlg.image_format_combo):
        assert_wheel_inert(combo, focused=False)
        assert_wheel_inert(combo, focused=True)
    issue_dlg.close()
    report_dlg.close()

    with tempfile.TemporaryDirectory() as tmp:
        window = MainWindow(SettingsManager(Path(tmp) / "settings.json"))
        window.show()
        app.processEvents()
        ratio = window.ratio_combo   # 工具栏「显示比例」
        assert isinstance(ratio, NoWheelComboBox)
        ratio.setEnabled(True)       # 未开任务时该控件是禁用的，这里只测焦点行为
        saved = window.settings.layer_display_ratio
        assert_wheel_inert(ratio, focused=False)
        assert_wheel_inert(ratio, focused=True)
        assert window.settings.layer_display_ratio == saved, "滚轮不得改动设置值"
        _close_window(window)
        app.processEvents()

    print("PASS test_no_wheel_combo_app_wide")


def _watch_shortcuts(window):
    """记录主窗口注册的 Qt 键序列和实际发出的触发、歧义信号。"""
    keys, fired = [], []
    for shortcut in window.findChildren(QShortcut, options=Qt.FindChildOption.FindDirectChildrenOnly):
        key = shortcut.key().toString()
        keys.append(key)
        shortcut.activated.connect(lambda k=key: fired.append(k))
        shortcut.activatedAmbiguously.connect(lambda k=key: fired.append(f"{k}(歧义)"))
    return keys, fired


def test_all_default_shortcuts_fire() -> None:
    """快捷键全量体检：默认键位全部真的绑上、互不冲突、按下就对得上动作。

    历史缺陷：①「红框模式 R」与问题类型「漏字 R」撞车 → Qt 判歧义，
    两个都不触发（用户按 R 完全没反应）；②工具栏上印着 Ctrl+O /
    Ctrl+Shift+O / Ctrl+R 的按钮其实只写了文本、没绑快捷键。
    """
    from collections import Counter

    from mangaproof.config.issue_schemes import OFFICIAL_SCHEMES
    from mangaproof.config.settings import (
        DEFAULT_KEYBINDINGS,
        reserved_core_shortcuts,
        shortcut_conflicts,
    )

    # 1) 默认配置自身零冲突
    assert DEFAULT_KEYBINDINGS["redraw_mode"] == "R", "红框模式应保持 R"
    for types in OFFICIAL_SCHEMES.values():
        assert shortcut_conflicts(DEFAULT_KEYBINDINGS, types) == {}
    assert reserved_core_shortcuts(DEFAULT_KEYBINDINGS) == {}

    with tempfile.TemporaryDirectory() as tmp, ExitStack() as cleanup:
        root = Path(tmp)
        folder = _copy_fixtures(root / "chapter01")
        window = MainWindow(SettingsManager(root / "settings.json"))
        cleanup.callback(_close_window, window)
        window.resize(1200, 800)
        window.show()
        app.processEvents()
        with patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ):
            window.open_folder(folder)
        _wait_for_task(window)
        window.activateWindow()
        app.processEvents()

        # 2) 结构：每个默认键位都必须绑上，且没有重复序列
        keys, fired = _watch_shortcuts(window)
        duplicates = {key: n for key, n in Counter(keys).items() if n > 1}
        assert duplicates == {}, f"存在同键多绑（Qt 会判歧义）: {duplicates}"

        expected = set(DEFAULT_KEYBINDINGS.values()) | {
            t["key"] for t in OFFICIAL_SCHEMES[window.settings.issue_scheme] if t["key"]
        }
        missing = expected - set(keys)
        assert missing == set(), f"这些默认快捷键没有绑定：{sorted(missing)}"
        # 按钮上印出来的快捷键必须真的可用（不能只印不绑）
        for action in ("open_psd", "open_folder", "generate_report", "save_task"):
            seq = DEFAULT_KEYBINDINGS[action]
            assert seq in keys, f"按钮标注了 {seq}（{action}）却没有绑定"

        # 3) 逐个真按：只有对应序列触发 activated，绝不出现歧义
        opened: list = []
        with patch.object(mw.IssueDialog, "exec", lambda self: 0), \
             patch.object(ReportDialog, "exec", lambda self: 0), \
             patch.object(
                 picker, "pick_psd_file",
                 lambda *a, **k: (opened.append("psd"), "")[1],
             ), \
             patch.object(
                 picker, "pick_folder",
                 lambda *a, **k: (opened.append("folder"), "")[1],
             ):
            # 「关闭当前任务」会卸载任务（之后再按别的键就无任务可操作了），
            # 因此留到最后单独按
            close_seq = DEFAULT_KEYBINDINGS["close_task"]
            # 先测不触发异步切换的键，导航键最后单独测
            order = [s for s in keys if s not in ("Up", "Down", close_seq)]
            for seq in order:
                fired.clear()
                combo = QKeySequence(seq)[0]
                QTest.keyClick(window, combo.key(), combo.keyboardModifiers())
                app.processEvents()
                # 图层切换对真实尺寸 PSD 是异步的（未预热 → 后台提取 + 进度框）。
                # 不等它落定就按下一个键，下一个键会打在仍开着进度框的窗口上
                # （窗口失去激活态 → WindowShortcut 不触发），表现为"按键没反应"。
                _wait_layer_settled(window)
                assert fired == [seq], f"{seq} 应恰好触发自身，实际 {fired}"
            assert sorted(opened) == ["folder", "psd"]
            window.cancel_operation()
            assert not window.action_compare.isChecked()
            # 导航键：Up/Down 切换 PSD（异步），逐个等待落定
            for seq, target in (("Down", "002.psd"), ("Up", "001.psd")):
                fired.clear()
                combo = QKeySequence(seq)[0]
                QTest.keyClick(window, combo.key(), combo.keyboardModifiers())
                app.processEvents()
                assert fired == [seq], f"{seq} 应恰好触发自身，实际 {fired}"
                _wait_for_file(window, target)
            assert not window.action_compare.isChecked()
            # 关闭任务的快捷键：真的关闭且回到未打开状态
            fired.clear()
            combo = QKeySequence(close_seq)[0]
            QTest.keyClick(window, combo.key(), combo.keyboardModifiers())
            app.processEvents()
            assert fired == [close_seq], f"{close_seq} 应恰好触发自身，实际 {fired}"
            assert window.task is None, f"{close_seq}（关闭当前任务）应卸载当前任务"

    print("PASS test_all_default_shortcuts_fire")


def test_shortcut_conflict_detection_and_reserved_keys() -> None:
    """快捷键冲突检测（配置期 + 运行期）与核心快捷键保留键 1~6。"""

    from mangaproof.config.settings import (
        DEFAULT_KEYBINDINGS,
        Settings,
        reserved_core_shortcuts,
        shortcut_conflicts,
    )
    from mangaproof.ui.settings_dialog import KeybindingsDialog

    # 1) 冲突检测：同一序列绑两个动作能被查出来，空绑定不算冲突
    kb = dict(DEFAULT_KEYBINDINGS)
    types = [{"name": "测试类型", "key": "R"}]
    kb["redraw_mode"] = "R"
    conflicts = shortcut_conflicts(kb, types)
    assert list(conflicts) == ["R"], conflicts
    assert ("核心快捷键", "红框模式") in conflicts["R"]
    assert ("问题类型", "测试类型") in conflicts["R"]
    assert shortcut_conflicts(kb, [{"name": "测试类型", "key": ""}]) == {}

    # 保留键只禁裸单键 1~6，组合键（Ctrl+1）允许
    kb2 = dict(DEFAULT_KEYBINDINGS)
    kb2["redraw_mode"] = "1"
    assert reserved_core_shortcuts(kb2) == {"1": ["红框模式"]}
    kb2["redraw_mode"] = "Ctrl+1"
    assert reserved_core_shortcuts(kb2) == {}

    # 2) 核心快捷键弹窗：与方案键位冲突 + 保留键都阻止保存
    scheme_types = [{"name": "测试类型", "key": "F9"}]
    kb_dlg = KeybindingsDialog(Settings(), scheme_types)
    kb_dlg.show()
    app.processEvents()
    assert kb_dlg.conflicts() == {}
    assert kb_dlg.conflict_label.isVisible() is False
    binding_editor(kb_dlg, "下一个 PSD").setKeySequence(QKeySequence("F9"))
    app.processEvents()
    assert list(kb_dlg.conflicts()) == ["F9"]
    assert kb_dlg.conflict_label.isVisible() is True
    assert "测试类型" in kb_dlg.conflict_label.text()
    with patch.object(
        QMessageBox, "warning", return_value=QMessageBox.StandardButton.Ok
    ) as warn:
        kb_dlg.accept()
        assert warn.called, "与问题类型冲突时应弹窗拦截"
    assert kb_dlg.result() != KeybindingsDialog.DialogCode.Accepted
    binding_editor(kb_dlg, "下一个 PSD").setKeySequence(
        QKeySequence(DEFAULT_KEYBINDINGS["next_psd"])
    )
    app.processEvents()
    assert kb_dlg.conflicts() == {}

    binding_editor(kb_dlg, "下一个 PSD").setKeySequence(QKeySequence("1"))
    app.processEvents()
    assert kb_dlg.reserved() == {"1": ["下一个 PSD"]}
    assert kb_dlg.conflict_label.isVisible() is True
    with patch.object(
        QMessageBox, "warning", return_value=QMessageBox.StandardButton.Ok
    ) as warn2:
        kb_dlg.accept()
        assert warn2.called, "占用官方保留键 1~6 时应弹窗拦截"
    assert kb_dlg.result() != KeybindingsDialog.DialogCode.Accepted
    binding_editor(kb_dlg, "下一个 PSD").setKeySequence(
        QKeySequence(DEFAULT_KEYBINDINGS["next_psd"])
    )
    app.processEvents()
    kb_dlg.accept()
    assert kb_dlg.result() == KeybindingsDialog.DialogCode.Accepted
    kb_dlg.reset_btn.click()
    assert kb_dlg.conflicts() == {} and kb_dlg.reserved() == {}

    # 3) 运行期：方案类型键位与核心快捷键冲突 → 歧义并明确提示
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as cleanup:
        root = Path(tmp)
        folder = _copy_fixtures(root / "chapter01")
        window = MainWindow(SettingsManager(root / "settings.json"))
        cleanup.callback(_close_window, window)
        window.show()
        app.processEvents()
        with patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ):
            window.open_folder(folder)
        _wait_for_task(window)
        window.activateWindow()
        app.processEvents()

        window.scheme_store.create_scheme(
            "冲突方案",
            [{"name": "测试类型", "key": "R"}, {"name": "其它", "key": ""}],
        )
        # 正常加载会回退到官方方案。模拟方案解析器错误放行冲突配置，
        # 在关闭设置页时热加载，验证 Qt 运行时仍能识别歧义并提示两个动作。
        with patch.object(window.scheme_store, "resolve_active", return_value="冲突方案"), patch.object(
            mw.SettingsDialog, "exec", return_value=mw.SettingsDialog.DialogCode.Rejected
        ):
            window.open_settings_dialog()
        assert window.settings.issue_scheme == "冲突方案"
        window.statusBar().clearMessage()
        app.processEvents()
        _, fired = _watch_shortcuts(window)
        QTest.keyClick(window, Qt.Key.Key_R)
        app.processEvents()
        assert fired == ["R(歧义)"], "冲突键只应发出歧义信号"
        assert not window.viewer.any_issue_mode()
        msg = window.statusBar().currentMessage()
        assert "红框模式" in msg and "测试类型" in msg, msg

    print("PASS test_shortcut_conflict_detection_and_reserved_keys")


def test_legacy_settings_cleanup_and_core_key_sanitize() -> None:
    """旧 settings 清理：旧问题类型丢弃；核心保留键回退；旧自定义批注键迁入统一字段。"""
    import json

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        legacy = root / "legacy.json"
        legacy.write_text(json.dumps({
            "issue_types_version": 2,
            "issue_types": [
                {"name": "漏字", "key": "R"},
                {"name": "自建类型", "key": "F10"},
            ],
            "keybindings": {"redraw_mode": "1", "next_psd": "F2"},
            "custom_comment_key": "F8",
        }, ensure_ascii=False), encoding="utf-8")
        manager = SettingsManager(legacy)
        s = manager.settings
        assert not hasattr(s, "issue_types")
        assert not hasattr(s, "custom_comment_key")
        assert s.issue_scheme == "常见问题"
        assert s.keybindings["redraw_mode"] == "R", "核心键占 1~6 应回退默认"
        assert s.keybindings["next_psd"] == "F2"
        assert s.keybindings["custom_comment"] == "F8"
        manager.save()
        saved = json.loads(legacy.read_text(encoding="utf-8"))
        assert "issue_types" not in saved
        assert "issue_types_version" not in saved
        assert "custom_comment_key" not in saved
        assert saved["issue_scheme"] == "常见问题"
        assert saved["keybindings"]["redraw_mode"] == "R"
        assert saved["keybindings"]["custom_comment"] == "F8"

        other = root / "other.json"
        other.write_text(json.dumps({
            "keybindings": {"custom_comment": "F9"},
            "custom_comment_key": "F8",
        }, ensure_ascii=False), encoding="utf-8")
        s2 = SettingsManager(other).settings
        assert s2.keybindings["custom_comment"] == "F9"

    print("PASS test_legacy_settings_cleanup_and_core_key_sanitize")


def test_shortcut_actions_take_effect() -> None:
    """按下的快捷键要真的产生对应动作（不只是"触发了信号"）。"""

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        folder = _copy_fixtures(root / "chapter01")
        window = MainWindow(SettingsManager(root / "settings.json"))
        window.resize(1200, 800)
        window.show()
        app.processEvents()
        with patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ):
            window.open_folder(folder)
        _wait_for_task(window)
        window.activateWindow()
        app.processEvents()

        calls: list = []
        with patch.object(
            mw.IssueDialog, "exec",
            lambda self: (calls.append(("issue", self.type_combo.currentText())), 0)[1],
        ), patch.object(
            ReportDialog, "exec",
            lambda self: (calls.append(("report", self.hide_clean_files())), 0)[1],
        ), patch.object(
            picker, "pick_psd_file",
            lambda *a, **k: (calls.append(("open_psd", None)), "")[1],
        ), patch.object(
            picker, "pick_folder",
            lambda *a, **k: (calls.append(("open_folder", None)), "")[1],
        ):
            # R：进入拖框（红框）模式
            assert window.viewer.redraw_mode is False
            QTest.keyClick(window, Qt.Key.Key_R)
            app.processEvents()
            assert window.viewer.redraw_mode is True, "R 应进入红框模式"
            QTest.keyClick(window, Qt.Key.Key_R)
            app.processEvents()
            assert window.viewer.redraw_mode is False, "R 再按一次应退出"

            # 问题类型快捷键：居中（来自当前方案）
            _press_issue_shortcut(window, "居中")
            assert window.viewer.pending_type == "居中"

            # Esc：取消待创建的问题
            QTest.keyClick(window, Qt.Key.Key_Escape)
            app.processEvents()
            assert window.viewer.pending_type is None

            # Ctrl+Enter：自定义批注对话框
            calls.clear()
            QTest.keyClick(window, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
            app.processEvents()
            assert calls and calls[0][0] == "issue", calls

            # 工具栏上标注的三个快捷键必须真的打开对应对话框
            calls.clear()
            QTest.keyClick(window, Qt.Key.Key_O, Qt.KeyboardModifier.ControlModifier)
            app.processEvents()
            assert calls == [("open_psd", None)], calls

            calls.clear()
            QTest.keyClick(
                window, Qt.Key.Key_O,
                Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier,
            )
            app.processEvents()
            assert calls == [("open_folder", None)], calls

            calls.clear()
            QTest.keyClick(window, Qt.Key.Key_R, Qt.KeyboardModifier.ControlModifier)
            app.processEvents()
            assert [c[0] for c in calls] == ["report"], calls

        # Ctrl+S：保存任务（写入进度文件 + 状态栏「已保存」）
        window.mark_fail()
        assert window.save_label.text() == "未保存"
        QTest.keyClick(window, Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
        app.processEvents()
        assert window.save_label.text().startswith("已保存"), window.save_label.text()
        progress = persistence.progress_path_for_folder(folder)
        assert progress.exists(), progress

        _close_window(window)
        app.processEvents()

    print("PASS test_shortcut_actions_take_effect")


def _issue_key(window, type_name):
    types = window.scheme_store.types_for(window.settings.issue_scheme)
    key = next((item["key"] for item in types if item["name"] == type_name), "")
    assert key, f"问题类型「{type_name}」没有绑定快捷键"
    return key


def _press_issue_shortcut(window: MainWindow, type_name: str) -> None:
    """按当前方案为该问题类型分配的快捷键。"""
    QTest.keySequence(window, QKeySequence(_issue_key(window, type_name)))
    app.processEvents()


def _drag_rect(viewer, wx0: float, wy0: float, wx1: float, wy1: float) -> None:
    """在 Viewer 上模拟一次真实拖框（世界坐标 → 屏幕坐标 → 鼠标事件）。"""
    p0 = viewer.camera.world_to_screen(wx0, wy0, viewer.width(), viewer.height())
    p1 = viewer.camera.world_to_screen(wx1, wy1, viewer.width(), viewer.height())
    for kind, pt in (
        (QEvent.Type.MouseButtonPress, p0),
        (QEvent.Type.MouseMove, p1),
        (QEvent.Type.MouseButtonRelease, p1),
    ):
        ev = QMouseEvent(
            kind, QPointF(*pt), QPointF(*pt),
            Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        QApplication.sendEvent(viewer, ev)
        app.processEvents()


def test_one_shot_annotation_and_continuous_toggle() -> None:
    """默认"标完一个即退出"，右侧「连续标注」按钮可切回连续标注。

    覆盖：红框模式（R / 按钮）与问题类型快捷键两条路径；按钮勾选状态可见；
    开关持久化到 settings.json。
    """

    from mangaproof.config.settings import (
        DEFAULT_CONTINUOUS_ANNOTATION,
        Settings,
    )
    from mangaproof.ui.issue_panel import IssuePanel

    # 1) 默认值与按钮外观：可勾选、默认关、状态一眼可见（文字 + 高亮样式）
    assert DEFAULT_CONTINUOUS_ANNOTATION is False
    assert Settings().continuous_annotation is False
    panel = IssuePanel()
    panel.resize(300, 400)
    panel.show()
    app.processEvents()
    assert panel.continuous_btn.isCheckable() is True
    assert panel.continuous() is False
    assert panel.continuous_btn.text() == "连续标注"
    assert "关闭" in panel.continuous_btn.toolTip()
    # 与「添加问题」同一行、位于其右侧（左按钮 / 右开关）
    assert panel.continuous_btn.parentWidget() is panel.add_btn.parentWidget()
    assert panel.add_btn.geometry().right() <= panel.continuous_btn.geometry().left()
    assert "添加问题" in panel.add_btn.text()
    panel.set_continuous(True)
    assert panel.continuous() is True
    assert panel.continuous_btn.text().startswith("✓")
    assert "开启" in panel.continuous_btn.toolTip()
    assert ":checked" in panel.continuous_btn.styleSheet(), "勾选态需要高亮样式"
    panel.close()

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        folder = _copy_fixtures(root / "chapter01")
        sm = SettingsManager(root / "settings.json")
        window = MainWindow(sm)
        window.resize(1200, 800)
        window.show()
        app.processEvents()
        with patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ):
            window.open_folder(folder)
        _wait_for_task(window)
        window.activateWindow()
        app.processEvents()
        viewer = window.viewer
        assert viewer.redraw_mode is False
        assert window.issue_panel.continuous() is False

        accepted = patch.object(
            mw.IssueDialog, "exec", return_value=mw.IssueDialog.DialogCode.Accepted
        )
        values = patch.object(
            mw.IssueDialog, "result_values", return_value=("居中", "")
        )
        with accepted, values:
            # 2) 红框模式（R 快捷键）：标完一个自动退出
            QTest.keyClick(window, Qt.Key.Key_R)
            app.processEvents()
            assert viewer.redraw_mode is True
            assert "自动退出" in window.issue_panel.hint_label.text()
            _drag_rect(viewer, 50, 50, 150, 110)
            assert len(window.task.issues) == 1
            assert viewer.redraw_mode is False, "默认标完一个应自动退出"
            assert window.issue_panel.hint_label.text() == ""

            # 3) 「添加问题」按钮：同样一标一退
            window.issue_panel.add_btn.click()
            app.processEvents()
            assert viewer.redraw_mode is True
            _drag_rect(viewer, 60, 60, 160, 120)
            assert len(window.task.issues) == 2
            assert viewer.redraw_mode is False

            # 4) 问题类型快捷键：一标一退（类型不再保持）
            _press_issue_shortcut(window, "居中")
            assert viewer.pending_type == "居中"
            assert "自动退出" in window.issue_panel.hint_label.text()
            _drag_rect(viewer, 70, 70, 170, 130)
            assert len(window.task.issues) == 3
            assert viewer.pending_type is None
            assert viewer.redraw_mode is False

            # 5) 打开「连续标注」：两条路径都保持待标状态
            window.issue_panel.continuous_btn.click()
            app.processEvents()
            assert window.issue_panel.continuous() is True
            assert window.settings.continuous_annotation is True

            QTest.keyClick(window, Qt.Key.Key_R)
            app.processEvents()
            assert "连续标注中" in window.issue_panel.hint_label.text()
            _drag_rect(viewer, 80, 80, 180, 140)
            assert len(window.task.issues) == 4
            assert viewer.redraw_mode is True, "连续标注应保持红框模式"
            _drag_rect(viewer, 90, 90, 190, 150)
            assert len(window.task.issues) == 5

            QTest.keyClick(window, Qt.Key.Key_Escape)
            app.processEvents()
            assert viewer.redraw_mode is False

            _press_issue_shortcut(window, "居中")
            assert viewer.pending_type == "居中"
            _drag_rect(viewer, 100, 100, 200, 160)
            assert len(window.task.issues) == 6
            assert viewer.pending_type == "居中", "连续标注应保持同一类型"
            _drag_rect(viewer, 110, 110, 210, 170)
            assert len(window.task.issues) == 7
            assert window.task.issues[6].type == "居中"
            QTest.keyClick(window, Qt.Key.Key_Escape)
            app.processEvents()
            assert viewer.pending_type is None

            # 6) 关掉开关：恢复一标一退
            window.issue_panel.continuous_btn.click()
            app.processEvents()
            assert window.settings.continuous_annotation is False
            QTest.keyClick(window, Qt.Key.Key_R)
            app.processEvents()
            _drag_rect(viewer, 120, 120, 220, 180)
            assert len(window.task.issues) == 8
            assert viewer.redraw_mode is False

        # 7) 持久化：开关状态写入 settings.json，重启后按钮直接是勾选态
        window.issue_panel.continuous_btn.click()
        app.processEvents()
        sm.save()
        assert (
            SettingsManager(root / "settings.json").settings.continuous_annotation is True
        )
        reborn = MainWindow(SettingsManager(root / "settings.json"))
        app.processEvents()
        assert reborn.settings.continuous_annotation is True
        assert reborn.issue_panel.continuous() is True, "启动时应恢复勾选态"
        assert reborn.issue_panel.continuous_btn.text().startswith("✓")
        _close_window(reborn)
        app.processEvents()

        _close_window(window)
        app.processEvents()

    print("PASS test_one_shot_annotation_and_continuous_toggle")


def test_auto_box_current_layer() -> None:
    """自动框选：按视觉边界（蓝色虚线框）四周各外扩 5px，中心不变。

    覆盖几何计算（含视觉边界为空的 Layer Bounds 回退）、按钮可用状态、
    快捷键 A、以及红框模式 / 问题类型两条路径 + 连续标注语义。
    """

    from mangaproof.camera.centering import (
        AUTO_BOX_MARGIN,
        auto_box_rect,
        layer_visual_bounds,
    )
    from mangaproof.config.settings import DEFAULT_KEYBINDINGS
    from mangaproof.psd.layer_model import LayerInfo

    # 1) 几何：对称外扩 margin，中心与视觉边界中心完全一致
    assert DEFAULT_KEYBINDINGS["auto_box"] == "A"
    assert AUTO_BOX_MARGIN == 5.0

    class _Info(LayerInfo):
        """测试替身：直接给出视觉边界 / Layer Bounds。"""

        def __init__(self, bounds, visual):
            super().__init__(
                id="0.0", name="stub", bounds=bounds, visible=True, layer_type="pixel"
            )
            self._visual = visual

        def visual_bounds(self, alpha_threshold: float = 0.0, image=None):
            return self._visual

    stub = _Info((100, 200, 300, 400), (0, 0, 200, 200))   # 视觉边界 → 世界 (100,200)-(300,400)
    rect = auto_box_rect(stub)
    assert rect == (95.0, 195.0, 210.0, 210.0), rect
    vb = layer_visual_bounds(stub)
    assert vb == (100, 200, 300, 400)
    assert (rect[0] + rect[2] / 2, rect[1] + rect[3] / 2) == (
        (vb[0] + vb[2]) / 2, (vb[1] + vb[3]) / 2
    ), "中心必须与蓝色虚线框一致"
    assert rect[2] == (vb[2] - vb[0]) + 2 * AUTO_BOX_MARGIN
    assert rect[3] == (vb[3] - vb[1]) + 2 * AUTO_BOX_MARGIN
    # 整层透明 → 回退 Layer Bounds；Bounds 也不可用 → 不生成
    assert auto_box_rect(_Info((10, 20, 110, 220), None)) == (5.0, 15.0, 110.0, 210.0)
    assert auto_box_rect(_Info((0, 0, 0, 0), None)) is None

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        folder = _copy_fixtures(root / "chapter01")
        window = MainWindow(SettingsManager(root / "settings.json"))
        window.resize(1200, 800)
        window.show()
        app.processEvents()
        with patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ):
            window.open_folder(folder)
        _wait_for_task(window)
        window.activateWindow()
        app.processEvents()

        # 2) 未进入拖框模式：按钮禁用、快捷键只给提示、不产生问题
        assert window.issue_panel.auto_box_btn.isEnabled() is False
        assert "自动框选" in window.issue_panel.auto_box_btn.text()
        assert "A" in window.issue_panel.auto_box_btn.text()
        QTest.keyClick(window, Qt.Key.Key_A)
        app.processEvents()
        assert window.task.issues == []
        assert "拖框模式" in window.statusBar().currentMessage()

        accepted = patch.object(
            mw.IssueDialog, "exec", return_value=mw.IssueDialog.DialogCode.Accepted
        )
        values = patch.object(
            mw.IssueDialog, "result_values", return_value=("居中", "")
        )
        with accepted, values:
            # 3) 红框模式 + 自动框选：红框 = 视觉边界四周各 +5
            QTest.keyClick(window, Qt.Key.Key_R)
            app.processEvents()
            assert window.issue_panel.auto_box_btn.isEnabled() is True
            info = window.current_doc.layers[window.position.index]
            expect = auto_box_rect(info)
            window.issue_panel.auto_box_btn.click()
            app.processEvents()
            assert len(window.task.issues) == 1
            assert window.task.issues[0].rect == expect, window.task.issues[0].rect
            # 一标一退：模式与按钮同时复位
            assert window.viewer.redraw_mode is False
            assert window.issue_panel.auto_box_btn.isEnabled() is False

            # 4) 问题类型快捷键 + 自动框选：直接建该类型
            _press_issue_shortcut(window, "居中")
            assert window.viewer.pending_type == "居中"
            assert window.issue_panel.auto_box_btn.isEnabled() is True
            info = window.current_doc.layers[window.position.index]
            expect = auto_box_rect(info)
            QTest.keyClick(window, Qt.Key.Key_A)          # 快捷键路径
            app.processEvents()
            assert len(window.task.issues) == 2
            assert window.task.issues[1].type == "居中"
            assert window.task.issues[1].rect == expect
            assert window.viewer.pending_type is None, "默认一标一退"

            # 5) 连续标注开启：自动框选后保持待标状态
            window.issue_panel.continuous_btn.click()
            app.processEvents()
            QTest.keyClick(window, Qt.Key.Key_R)
            app.processEvents()
            window.issue_panel.auto_box_btn.click()
            app.processEvents()
            assert len(window.task.issues) == 3
            assert window.viewer.redraw_mode is True, "连续标注应保持红框模式"
            assert window.issue_panel.auto_box_btn.isEnabled() is True
            QTest.keyClick(window, Qt.Key.Key_Escape)
            app.processEvents()
            assert window.issue_panel.auto_box_btn.isEnabled() is False

        _close_window(window)
        app.processEvents()

    print("PASS test_auto_box_current_layer")


def test_auto_box_type_picker_dialog() -> None:
    """自动框选触发的类型对话框：自动展开下拉 → 快捷键直选 → 跳到批注框。

    手动拖框触发的对话框保持原逻辑（自己点开下拉栏选择）。
    """
    from mangaproof.ui.dialogs import IssueDialog

    types = ["居中错误", "字体选择错误", "漏字", "气泡处理错误", "其他"]
    keys = {
        "居中错误": "1", "字体选择错误": "2", "漏字": "P",
        "气泡处理错误": "7", "其他": "O",
    }

    # 1) 自动模式 + 类型未定：自动展开下拉栏，焦点在下拉框
    dlg = IssueDialog(types, None, type_keys=keys, auto_pick=True)
    dlg.show()
    app.processEvents()
    app.processEvents()
    assert dlg.type_combo.view().isVisible(), "应自动展开下拉栏"
    assert dlg.focusWidget() is dlg.type_combo
    # 按数字快捷键 → 选中该类型 + 收起下拉栏 + 自动跳到批注输入框
    QTest.keyClick(dlg.type_combo.view(), Qt.Key.Key_7)
    app.processEvents()
    assert dlg.type_combo.currentData() == "气泡处理错误"
    assert dlg.result_values()[0] == "气泡处理错误"
    assert not dlg.type_combo.view().isVisible(), "选定后应收起下拉栏"
    assert dlg.focusWidget() is dlg.comment_edit, "应自动跳转到文本输入框"
    dlg.close()

    # 字母快捷键同理（漏字 = P）
    dlg2 = IssueDialog(types, None, type_keys=keys, auto_pick=True)
    dlg2.show()
    app.processEvents()
    app.processEvents()
    QTest.keyClick(dlg2.type_combo.view(), Qt.Key.Key_P)
    app.processEvents()
    assert dlg2.type_combo.currentData() == "漏字"
    assert dlg2.focusWidget() is dlg2.comment_edit
    dlg2.close()

    # 2) 自动模式 + 类型已由问题类型快捷键确定：不展开下拉，直接停在批注框
    dlg3 = IssueDialog(types, None, default_type="漏字", type_keys=keys, auto_pick=True)
    dlg3.show()
    app.processEvents()
    app.processEvents()
    assert not dlg3.type_combo.view().isVisible()
    assert dlg3.type_combo.currentData() == "漏字"
    assert dlg3.focusWidget() is dlg3.comment_edit
    dlg3.close()

    # 3) 手动拖框：保持原逻辑——不展开下拉栏，快捷键不代选类型
    dlg4 = IssueDialog(types, None, type_keys=keys, auto_pick=False)
    dlg4.show()
    app.processEvents()
    app.processEvents()
    assert not dlg4.type_combo.view().isVisible()
    before = dlg4.type_combo.currentData()
    QTest.keyClick(dlg4, Qt.Key.Key_7)
    app.processEvents()
    assert dlg4.type_combo.currentData() == before
    dlg4.close()

    # 4) 端到端：自动框选走 auto_pick，手动拖框不走
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as cleanup:
        root = Path(tmp)
        folder = _copy_fixtures(root / "chapter01")
        window = MainWindow(SettingsManager(root / "settings.json"))
        cleanup.callback(_close_window, window)
        window.resize(1200, 800)
        window.show()
        app.processEvents()
        with patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ):
            window.open_folder(folder)
        _wait_for_task(window)
        window.activateWindow()
        app.processEvents()

        seen: dict = {}

        def fake_exec(self):
            self.show()
            app.processEvents()
            app.processEvents()          # 让 singleShot(0) 的展开动作执行
            seen["popup"] = self.type_combo.view().isVisible()
            if seen["popup"]:
                # 按下当前方案「居中」绑定的快捷键（键位来自方案，不写死）
                seq = QKeySequence(_issue_key(window, "居中"))
                QTest.keyClick(self.type_combo.view(), seq[0].key())
                app.processEvents()
            seen["type"] = self.type_combo.currentData()
            seen["focus_comment"] = self.focusWidget() is self.comment_edit
            self.accept()
            window.activateWindow()
            app.processEvents()
            return self.result()

        with patch.object(mw.IssueDialog, "exec", fake_exec):
            # 红框模式 + 自动框选 → 展开下拉 + 快捷键选类型
            QTest.keyClick(window, Qt.Key.Key_R)
            app.processEvents()
            QTest.keyClick(window, Qt.Key.Key_A)
            app.processEvents()
            assert seen == {
                "popup": True,
                "type": "居中", "focus_comment": True,
            }, seen
            assert window.task.issues[-1].type == "居中"

            # 问题类型快捷键 + 自动框选 → 类型已定，不展开下拉、直奔批注框
            seen.clear()
            _press_issue_shortcut(window, "居中")
            QTest.keyClick(window, Qt.Key.Key_A)
            app.processEvents()
            assert seen == {
                "popup": False,
                "type": "居中", "focus_comment": True,
            }, seen
            assert window.task.issues[-1].type == "居中"

            # 手动拖框 → 原逻辑（auto_pick=False，不自动展开）
            seen.clear()
            QTest.keyClick(window, Qt.Key.Key_R)
            app.processEvents()
            assert window.viewer.redraw_mode
            _drag_rect(window.viewer, 10, 10, 70, 70)
            app.processEvents()
            assert len(window.task.issues) == 3
            assert window.task.issues[-1].rect == pytest.approx((10, 10, 60, 60))
            assert seen == {
                "popup": False,
                "type": "居中", "focus_comment": False,
            }, seen

    print("PASS test_auto_box_type_picker_dialog")


def test_issue_dialog_enter_submits_shift_enter_newline() -> None:
    """批注框：Enter 等同「确定」，Shift+Enter 才换行（键盘流快速标注）。"""
    from PySide6.QtWidgets import QDialog

    from mangaproof.ui.dialogs import IssueDialog

    # 1) 组件级：Enter 直接确认
    dlg = IssueDialog(["居中错误", "漏字", "其他"])
    dlg.show()
    app.processEvents()
    dlg.comment_edit.setFocus()
    app.processEvents()
    assert "Enter 确认" in dlg.comment_hint.text()
    assert "Shift+Enter 换行" in dlg.comment_hint.text()
    QTest.keyClicks(dlg.comment_edit, "typo here")
    app.processEvents()
    assert dlg.result() != QDialog.DialogCode.Accepted, "打字过程中不应确认"
    QTest.keyClick(dlg.comment_edit, Qt.Key.Key_Return)
    app.processEvents()
    assert dlg.result() == QDialog.DialogCode.Accepted, "Enter 应等同确定"
    assert dlg.result_values() == ("居中错误", "typo here")
    dlg.close()

    # 2) 组件级：Shift+Enter 换行且不确认；小键盘 Enter 同样确认
    dlg2 = IssueDialog(["居中错误", "漏字"])
    dlg2.show()
    app.processEvents()
    dlg2.comment_edit.setFocus()
    app.processEvents()
    QTest.keyClicks(dlg2.comment_edit, "line1")
    QTest.keyClick(
        dlg2.comment_edit, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier
    )
    app.processEvents()
    QTest.keyClicks(dlg2.comment_edit, "line2")
    app.processEvents()
    assert dlg2.result() != QDialog.DialogCode.Accepted, "Shift+Enter 不应确认"
    assert dlg2.comment_edit.toPlainText() == "line1\nline2"
    QTest.keyClick(dlg2.comment_edit, Qt.Key.Key_Enter)     # 小键盘 Enter
    app.processEvents()
    assert dlg2.result() == QDialog.DialogCode.Accepted
    assert dlg2.result_values()[1] == "line1\nline2", "批注保留换行"
    dlg2.close()

    # 3) 端到端：框选流程里 Enter 确认后，多行批注原样入库
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        folder = _copy_fixtures(root / "chapter01")
        window = MainWindow(SettingsManager(root / "settings.json"))
        window.resize(1200, 800)
        window.show()
        app.processEvents()
        with patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ):
            window.open_folder(folder)
        _wait_for_task(window)
        window.activateWindow()
        app.processEvents()

        def fake_exec(self):
            """真实对话框 + 真实按键：Shift+Enter 换行，Enter 确认。"""
            self.show()
            app.processEvents()
            app.processEvents()
            self.comment_edit.setFocus()
            app.processEvents()
            QTest.keyClicks(self.comment_edit, "line1")
            QTest.keyClick(
                self.comment_edit, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier
            )
            app.processEvents()
            QTest.keyClicks(self.comment_edit, "line2")
            QTest.keyClick(self.comment_edit, Qt.Key.Key_Return)   # 直接确认
            app.processEvents()
            self.close()
            return self.result()

        with patch.object(mw.IssueDialog, "exec", fake_exec):
            QTest.keyClick(window, Qt.Key.Key_R)
            app.processEvents()
            QTest.keyClick(window, Qt.Key.Key_A)      # 自动框选 → 弹类型对话框
            app.processEvents()
            assert len(window.task.issues) == 1
            issue = window.task.issues[0]
            assert issue.comment == "line1\nline2", repr(issue.comment)
            # 一标一退：Enter 确认后模式同样自动退出
            assert window.viewer.redraw_mode is False

        _close_window(window)
        app.processEvents()

    print("PASS test_issue_dialog_enter_submits_shift_enter_newline")


def test_issue_type_picker_shows_keys() -> None:
    """问题类型下拉来自当前方案：显示「快捷键 类型名」、取值纯类型名；旧类型编辑兼容。"""

    from mangaproof.config.issue_schemes import OFFICIAL_SCHEMES
    from mangaproof.config.settings import DEFAULT_KEYBINDINGS, shortcut_conflicts
    from mangaproof.review.issue import Issue
    from mangaproof.ui.dialogs import IssueDialog

    types = OFFICIAL_SCHEMES["常见问题"]
    keys = {t["name"]: t["key"] for t in types}
    names = [t["name"] for t in types]

    assert names == ["居中", "字体", "字号", "字重", "修图", "其它"]
    assert [keys[n] for n in names] == ["1", "2", "3", "4", "5", "6"]
    assert shortcut_conflicts(DEFAULT_KEYBINDINGS, types) == {}

    # 1) 下拉项文本带快捷键前缀，itemData 是纯类型名
    dlg = IssueDialog(names, None, type_keys=keys, auto_pick=True)
    dlg.show()
    app.processEvents()
    app.processEvents()
    assert dlg.type_combo.count() == len(names)
    for i, name in enumerate(names):
        assert dlg.type_combo.itemData(i) == name
        assert dlg.type_combo.itemText(i) == f"{keys[name]}　{name}"
    assert dlg.result_values()[0] == "居中"

    # 2) 下拉栏里按类型快捷键 → 直接选中它
    QTest.keyClick(dlg.type_combo.view(), Qt.Key.Key_4)
    app.processEvents()
    assert dlg.type_combo.currentData() == "字重"
    assert dlg.result_values()[0] == "字重"
    dlg.close()

    # 3) 编辑旧问题时：旧类型（旧版 21 类已废弃）临时加入下拉，不被悄然改写
    old = Issue(
        file="001.psd", layer_id="x", layer_name="layer", type="漏字",
        comment="旧问题",
    )
    old_dlg = IssueDialog(names, None, issue=old, type_keys=keys)
    old_dlg.show()
    app.processEvents()
    assert old_dlg.type_combo.currentData() == "漏字"
    assert old_dlg.result_values()[0] == "漏字"
    old_dlg.close()

    # 4) 端到端：默认方案下新增问题入库为纯类型名
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as cleanup:
        root = Path(tmp)
        folder = _copy_fixtures(root / "chapter01")
        window = MainWindow(SettingsManager(root / "settings.json"))
        cleanup.callback(_close_window, window)
        window.show()
        app.processEvents()
        with patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ):
            window.open_folder(folder)
        _wait_for_task(window)
        window.activateWindow()
        app.processEvents()
        assert window.settings.issue_scheme == "常见问题"

        def fake_exec(self):
            offered.extend(self.type_combo.itemData(i) for i in range(self.type_combo.count()))
            self.show()
            app.processEvents()
            app.processEvents()
            idx = self.type_combo.findData("字体")
            assert idx >= 0
            self.type_combo.setCurrentIndex(idx)
            self.accept()
            self.close()
            return self.result()

        offered = []
        with patch.object(mw.IssueDialog, "exec", fake_exec):
            QTest.keyClick(window, Qt.Key.Key_R)
            app.processEvents()
            _drag_rect(window.viewer, 10, 10, 70, 70)
            app.processEvents()
        assert offered == names
        assert window.task.issues[-1].type == "字体", window.task.issues[-1].type

    print("PASS test_issue_type_picker_shows_keys")


def _make_hidden_layers_psd(path: Path) -> None:
    """生成含隐藏图层 / 隐藏组的 PSD（验证隐藏内容被整体忽略）。"""
    from PIL import Image
    from psd_tools import PSDImage
    from psd_tools.api.layers import Group, PixelLayer

    canvas = Image.new("RGBA", (200, 200), (255, 255, 255, 255))
    box = Image.new("RGBA", (50, 50), (10, 10, 10, 255))
    psd = PSDImage.frompil(canvas)
    PixelLayer.frompil(canvas, psd, name="bg", top=0, left=0)
    PixelLayer.frompil(box, psd, name="top_visible", top=10, left=10)
    hidden = PixelLayer.frompil(box, psd, name="top_hidden", top=20, left=20)
    hidden.visible = False

    group = Group.new(psd, name="visible_group")
    PixelLayer.frompil(box, psd, name="in_visible_group", top=30, left=30)
    group.append(psd[-1])

    hidden_group = Group.new(psd, name="hidden_group")
    hidden_group.visible = False
    PixelLayer.frompil(box, psd, name="in_hidden_group", top=50, left=50)
    hidden_group.append(psd[-1])
    psd.save(path)


def test_hidden_layers_ignored_in_gui() -> None:
    """隐藏图层（含隐藏组内的图层）不进图层列表、统计与预加载。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        folder = root / "chapter"
        folder.mkdir(parents=True)
        _make_hidden_layers_psd(folder / "hidden_layers.psd")

        window = MainWindow(SettingsManager(root / "settings.json"))
        window.resize(1200, 800)
        window.show()
        app.processEvents()
        with patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ):
            window.open_folder(folder)
        _wait_for_task(window)
        app.processEvents()

        rel = "hidden_layers.psd"
        names = [info.name for info in window.current_doc.layers]
        assert names == ["bg", "top_visible", "in_visible_group"], names
        assert len(window.current_doc.layers) == 3

        # 图层列表只有可见图层
        assert window.layer_panel.list_widget.count() == 3
        listed = [window.layer_panel.list_widget.item(i).text()
                  for i in range(window.layer_panel.list_widget.count())]
        assert all("hidden" not in text for text in listed), listed

        # 统计只按可见图层算（total 不会把隐藏层算进去）
        counts = window.task.count_all({rel: [info.id for info in window.current_doc.layers]})
        assert counts["total"] == 3, counts
        assert "3" in window.stats_panel.total_cells["layers"].text()

        # 预加载只预热可见图层：隐藏层根本不在列表里，全部预热完成即可
        assert window.current_doc is not None
        assert len(window.current_doc.layers) == 3
        deadline = time.time() + 30
        while window.warmup_label.text() != "图层预热完成" and time.time() < deadline:
            app.processEvents()
            time.sleep(0.02)
        assert window.warmup_label.text() == "图层预热完成"
        for info in window.current_doc.layers:
            assert info.has_visual_bounds(), info.name

        _close_window(window)
        app.processEvents()

    print("PASS test_hidden_layers_ignored_in_gui")


def _make_hidden_bg_psd(path: Path) -> None:
    """生成「背景层被隐藏」的 PSD：最底部 bg 隐藏 + 一层可见内容层。

    真实形态即原始工程文件：最底层原版底图被隐藏（画师在其上描图），
    但对比基准仍然应该是那一层。
    """
    from PIL import Image
    from psd_tools import PSDImage
    from psd_tools.api.layers import PixelLayer

    canvas = Image.new("RGBA", (200, 200), (255, 255, 255, 255))
    box = Image.new("RGBA", (50, 50), (10, 10, 10, 255))
    psd = PSDImage.frompil(canvas)
    bg = PixelLayer.frompil(canvas, psd, name="bg", top=0, left=0)
    bg.visible = False
    PixelLayer.frompil(box, psd, name="top_visible", top=10, left=10)
    psd.save(path)


def test_hidden_bg_kept_in_gui() -> None:
    """被隐藏的背景层照样进图层列表与统计（需求 §87）。

    隐藏过滤只剔除普通隐藏层；背景层永不被排除，进列表后与普通图层一样
    参与统计、预热与返修单，只是 PSD 里它自身是隐藏的。
    """
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        folder = root / "chapter"
        folder.mkdir(parents=True)
        _make_hidden_bg_psd(folder / "hidden_bg.psd")

        window = MainWindow(SettingsManager(root / "settings.json"))
        window.resize(1200, 800)
        window.show()
        app.processEvents()
        with patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ):
            window.open_folder(folder)
        _wait_for_task(window)
        app.processEvents()

        rel = "hidden_bg.psd"
        assert [info.name for info in window.current_doc.layers] == ["bg", "top_visible"]
        assert window.layer_panel.list_widget.count() == 2
        listed = [
            window.layer_panel.list_widget.item(i).text()
            for i in range(window.layer_panel.list_widget.count())
        ]
        assert "bg" in listed[0] and "top_visible" in listed[1], listed

        # 统计把它算作可监制图层（可见性只影响 PSD 里怎么显示）
        counts = window.task.count_all({rel: [info.id for info in window.current_doc.layers]})
        assert counts["total"] == 2, counts

        # 预加载照常完成：隐藏的 bg 也要取像素（对比基准要用）
        assert window.current_doc is not None
        deadline = time.time() + 30
        while window.warmup_label.text() != "图层预热完成" and time.time() < deadline:
            app.processEvents()
            time.sleep(0.02)
        assert window.warmup_label.text() == "图层预热完成"
        assert window.current_doc.bg_layer_id() == "0.0"
        assert window.current_doc.layer_by_id("0.0").visible is False

        _close_window(window)
        app.processEvents()

    print("PASS test_hidden_bg_kept_in_gui")


def _make_zero_layer_psd(path: Path) -> None:
    """生成 0 图层 PSD：只有 merged image，没有任何图层记录。

    这是"把图片拖进 Photoshop、未做任何处理直接保存"的形态（layer count = 0，
    需求 §88 引用的样本 local_samples/_001.psd 实测即此结构）。
    """
    from PIL import Image
    from psd_tools import PSDImage

    PSDImage.frompil(Image.new("RGBA", (120, 90), (200, 30, 30, 255))).save(path)


def test_zero_layer_file_marked_passed() -> None:
    """0 图层文件：左侧文件栏标通过、图层区给说明文字。

    要求（需求 §88）：判断为 0 图层文件后，左侧对应文件直接标记为
    通过、右侧图层区改显示说明；**未打开任务时两栏必须还是初始空态**——
    说明文字只在确实打开这种文件时出现，关任务即清空。
    """
    from mangaproof.review.state import STATUS_ICONS

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        folder = _copy_fixtures(root / "chapter01")
        _make_zero_layer_psd(folder / "zero.psd")

        window = MainWindow(SettingsManager(root / "settings.json"))
        window.resize(1200, 800)
        window.show()
        app.processEvents()
        with patch.object(
            QMessageBox, "information", return_value=QMessageBox.StandardButton.Ok
        ):
            window.open_folder(folder)
        _wait_for_task(window)
        app.processEvents()

        # 左侧文件栏：0 图层文件直接标 ✓ 通过
        files = [r.relative_path for r in window.task.files]
        row = files.index("zero.psd")
        item = window.file_panel.list_widget.item(row)
        assert item.text().startswith(STATUS_ICONS[PASSED]), item.text()

        # 正常页时的面板宽度提示：说明文字不许把它顶宽（实机反馈的回归点）
        layer_panel = window.layer_panel
        title = layer_panel.layout().itemAt(0).widget()
        normal_hint = layer_panel.sizeHint().width()

        # 打开该文件：图层区显示说明文字、没有图层行、没有当前图层
        window.file_panel.set_current_row(row)
        _wait_for_file(window, "zero.psd")
        app.processEvents()
        assert layer_panel.list_widget.count() == 0
        assert layer_panel.placeholder_label.isVisible()
        assert "0 图层" in layer_panel.placeholder_label.text()
        assert window.position.index == -1 and window.current_doc.layers == []
        assert (window.task.current_file, window.task.current_layer) == ("zero.psd", "")

        # 布局回归（实机反馈：图层栏被撑宽 + "图层"二字掉到中间）。这里盯的是
        # **契约**而不是当前字体下的像素值——像素值在不同字号/平台会变，契约不变：
        # 1) 标题竖向 Fixed：多余高度不许摊到标题上（否则二字在其中垂直居中）；
        # 2) 说明区横向 Ignored + 最小宽度 1：说明文字不许反过来决定面板宽度
        #    （窄屏 / 放大字号下最长一行会超过图层列表的默认宽度），只按可用
        #    宽度折行；外面套了滚动区，字号再大也只滚动、不截断。
        label = layer_panel.placeholder_label
        assert title.sizePolicy().verticalPolicy() == QSizePolicy.Policy.Fixed
        assert layer_panel.placeholder_area.sizePolicy().horizontalPolicy() == (
            QSizePolicy.Policy.Ignored
        )
        assert layer_panel.placeholder_area.minimumWidth() == 1
        assert label.wordWrap() is True
        assert title.height() == title.sizeHint().height(), (
            title.height(), title.sizeHint().height()
        )
        assert title.y() < title.height(), title.y()
        assert layer_panel.sizeHint().width() <= normal_hint, (
            layer_panel.sizeHint().width(), normal_hint
        )
        assert label.width() <= layer_panel.width(), (label.width(), layer_panel.width())
        assert label.height() >= label.heightForWidth(label.width()), (
            label.height(), label.heightForWidth(label.width())
        )

        # 放大字号（窄屏 / Android 缩放的等效场景）后仍按可用宽度折行、不截断
        label.setFont(QFont(label.font().family(), 20))
        app.processEvents()
        assert label.height() >= label.heightForWidth(label.width()), (
            label.height(), label.heightForWidth(label.width())
        )

        # 切回正常页：说明文字消失、图层行回来（两者互斥显示）
        window.file_panel.set_current_row(0)
        _wait_for_file(window, files[0])
        app.processEvents()
        assert not window.layer_panel.placeholder_label.isVisible()
        assert window.layer_panel.list_widget.count() > 0
        # 列表高度上限已恢复（说明显示时它是 0，只留下宽度提示撑住面板）
        assert window.layer_panel.list_widget.maximumHeight() > 0

        _close_window(window)
        app.processEvents()

        # 关任务后两栏回到初始空态：不残留说明文字（未打开项目时不受影响）
        assert window.task is None
        assert window.layer_panel.placeholder_label.text() == ""
        assert not window.layer_panel.placeholder_label.isVisible()
        assert window.layer_panel.list_widget.count() == 0
        assert window.layer_panel.list_widget.maximumHeight() > 0
        assert window.file_panel.list_widget.count() == 0

    print("PASS test_zero_layer_file_marked_passed")


def test_issue_panel_long_layer_name() -> None:
    """当前图层问题面板：超长图层名单行省略显示（不撑宽、不换行）。"""
    from mangaproof.ui.issue_panel import IssuePanel

    panel = IssuePanel()
    long_name = "同一段文字内容被用作图层名" * 50
    panel.set_current(long_name, UNREVIEWED, [])
    assert panel.layer_name_label.text() == f"图层：{long_name}"
    assert panel.layer_name_label.wordWrap() is False
    assert panel.layer_name_label.sizePolicy().horizontalPolicy() == (
        QSizePolicy.Policy.Ignored
    )
    assert panel.layer_name_label.toolTip() == f"图层：{long_name}"

    print("PASS test_issue_panel_long_layer_name")


if __name__ == "__main__":
    # 保留脚本入口，由 pytest 注入 tmp_path 等夹具并返回真实退出码。
    raise SystemExit(pytest.main([__file__, *sys.argv[1:]]))
