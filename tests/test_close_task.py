# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""关闭当前任务（Ctrl+W）、关闭窗口与「文件 → 退出」测试。

覆盖：
- 关闭后窗口完整回到「未打开」状态（任务、文档缓存、画布、面板、按钮、标题）；
- 「先保存再关闭」：自动保存有 1.5s 防抖，标完立刻关闭也不丢改动；
- 保存失败（磁盘满 / 只读 / 权限）时中止关闭并说明原因，不静默丢进度；
- 关闭不清除「最近打开」记录，重新打开同一文件夹能接着上次的进度；
- 快捷键与菜单/工具栏接入：Ctrl+W 默认绑定、无冲突、无任务时是禁用状态。

运行：QT_QPA_PLATFORM=offscreen uv run python -m pytest tests/test_close_task.py -v
     （或直接 uv run python tests/test_close_task.py）
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
import weakref
from pathlib import Path
from unittest.mock import PropertyMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(0, str(Path(__file__).parent.parent))

from PySide6.QtGui import QKeySequence
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from mangaproof import APP_NAME, __version__
from mangaproof.config.issue_schemes import OFFICIAL_SCHEMES
from mangaproof.config.settings import (
    CORE_SHORTCUT_LABELS,
    DEFAULT_KEYBINDINGS,
    SettingsManager,
    reserved_core_shortcuts,
    shortcut_conflicts,
)
from mangaproof.review import persistence
from mangaproof.review.session import TaskSession
from mangaproof.review.state import FAILED, PASSED
from mangaproof.ui.main_window import AUTOSAVE_DEBOUNCE_MS, MainWindow
from mangaproof.ui.viewer_widget import SOURCE_MERGED
from tests.settings_ui import save_shortcuts

DATA_DIR = Path(__file__).parent / "data" / "chapter01"

app = QApplication.instance() or QApplication([])


def _copy_fixtures(dst: Path) -> Path:
    dst.mkdir(parents=True, exist_ok=True)
    for p in sorted(DATA_DIR.glob("*.psd")):
        shutil.copy2(p, dst / p.name)
    return dst


def _wait_for_task(window: MainWindow, expected_file: str = "001.psd") -> None:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        app.processEvents()
        if (
            window.task is not None and window.task.current_file == expected_file
            and window.viewer.document is not None
            and window.viewer.document.path.name == expected_file
        ):
            return
        time.sleep(0.02)
    raise AssertionError(f"打开 {expected_file} 超时，当前窗口为 {window.windowTitle()}")


def _open_fixture_task(root: Path, window: MainWindow) -> Path:
    """打开夹具文件夹，等待首个文档可用。"""
    folder = _copy_fixtures(root / "chapter01")
    window.resize(1000, 700)
    window.show()
    app.processEvents()
    window.open_folder(folder)
    _wait_for_task(window)
    window.activateWindow()      # 快捷键只在窗口激活时触发
    app.processEvents()
    return folder


# ==================================================================== 状态复位


def test_close_task_resets_to_empty_state() -> None:
    """关闭后窗口回到未打开状态：任务/缓存/画布/面板/按钮/标题全部复位。"""
    from mangaproof.ui.preloader import DisplayImages

    cached_images = {}
    store = DisplayImages.store

    def record(pool, rel, source, image):
        store(pool, rel, source, image)
        cached_images[rel, source] = weakref.ref(image)

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        window = MainWindow(SettingsManager(root / "settings.json"))
        try:
            with patch.object(DisplayImages, "store", record):
                folder = _open_fixture_task(root, window)
                deadline = time.monotonic() + 30
                while window.warmup_label.text() != "图层预热完成" and time.monotonic() < deadline:
                    app.processEvents()
                    time.sleep(0.02)
            # 邻页从未展示，合成图、背景图均由预加载的显示图池持有。
            assert cached_images["002.psd", "merged"]() is not None
            assert cached_images["002.psd", "bg"]() is not None
            # 关闭前：确实处于「有任务 + 正在标注 + 正在自动对比」的状态
            assert window.action_close.isEnabled()
            assert window.file_panel.list_widget.count() >= 3
            # has_bg() 在开始提取时就置位，自动对比要等实际像素就绪。
            deadline = time.monotonic() + 60
            while window.current_doc.bg_image() is None and time.monotonic() < deadline:
                QTest.qWait(20)
            window.toggle_compare()
            assert window.action_compare.isChecked()
            window.toggle_redraw_mode()
            assert window.viewer.redraw_mode is True
            assert window.stats_panel.psd_name_label.text() != "当前 PSD：-"

            old_doc = window.current_doc
            # 选一个不作背景的图层，以像素的实际生命周期验证共享缓存释放。
            layer_id = old_doc.layers[1].id
            pixels = old_doc.layer_image(layer_id)
            assert pixels is not None and old_doc.layer_image(layer_id) is pixels
            cached = weakref.ref(pixels)
            del pixels
            window.close_task()
            app.processEvents()

            # 任务与文档
            assert window.task is None
            assert window.progress_file_path() is None
            assert window.current_doc is None
            assert not window.action_compare.isChecked()
            assert not window.position.file and window.position.index == -1
            assert cached() is None, "图层像素缓存未释放"
            assert all(ref() is None for ref in cached_images.values()), "预加载显示图未释放"
            # 模拟持有旧文档的调用方迟到写入，验证清空后仍有缓存代次保护。
            late = old_doc.layer_image(layer_id)
            assert late is not None and old_doc.layer_image(layer_id) is not late
            assert window.preload_label.text() == window.warmup_label.text() == ""

            # 画布：无文档、原图、非拖框、无虚线框、相机复位
            assert window.viewer.document is None
            assert window.viewer.source == SOURCE_MERGED
            assert window.viewer.redraw_mode is False
            assert window.viewer.pending_type is None
            assert window.viewer.layer_outline is None
            assert window.viewer.camera.zoom == 1.0
            assert window.zoom_label.text() == "缩放：100%"

            # 面板
            assert window.file_panel.list_widget.count() == 0
            assert window.file_panel.title_label.text() == "PSD 文件"
            assert window.layer_panel.list_widget.count() == 0
            assert window.stats_panel.psd_name_label.text() == "当前 PSD：-"
            assert "0 / 0" in window.stats_panel.psd_cells["reviewed"].text()
            assert window.stats_panel.progress_bar.value() == 0
            assert window.stats_panel.chip_layout.count() == 0
            assert window.issue_panel.layer_name_label.text() == "图层：-"
            assert window.issue_panel.status_label.text() == "状态：○ 未监制"
            assert window.issue_panel.issue_list.count() == 0
            assert window.issue_panel.pass_btn.isEnabled() is False

            # 标题 / 状态栏 / 按钮状态
            assert window.windowTitle() == f"{APP_NAME} v{__version__}"
            assert window.save_label.text() == "未打开任务"
            assert window.preload_label.text() == ""
            assert window.warmup_label.text() == ""
            assert window.action_close.isEnabled() is False
            assert window.action_save.isEnabled() is False
            assert window.action_report.isEnabled() is False
            assert window.ratio_combo.isEnabled() is False

            # 关闭 ≠ 删除记录：任务文件还在，「最近打开」仍留着这个文件夹
            assert persistence.progress_path_for_folder(folder).exists()
            assert str(folder.resolve()) in window.recent_manager.paths

            # 空画布能正常绘制，并给出下一步指引
            assert "未打开任务" in window.viewer.empty_hint
            assert window.viewer.grab().isNull() is False
        finally:
            window.close()
            app.processEvents()

    print("PASS test_close_task_resets_to_empty_state")


def test_close_task_noop_without_task() -> None:
    """没打开任务时关闭：静默无操作，不弹框、不报错。"""
    with tempfile.TemporaryDirectory() as tmp:
        window = MainWindow(SettingsManager(Path(tmp) / "settings.json"))
        try:
            window.show()
            with patch.object(QMessageBox, "warning") as warn, patch.object(
                persistence, "save_task"
            ) as save:
                window.close_task()
                assert window.isVisible()
                assert window.close()
                assert not window.isVisible()
            save.assert_not_called()
            assert warn.call_count == 0
            assert window.task is None
        finally:
            window.close()
            app.processEvents()

    print("PASS test_close_task_noop_without_task")


# ============================================================ 先保存再关闭 / 中止


def test_close_task_flushes_pending_save() -> None:
    """标完立刻关闭（防抖窗口内）也不丢改动；重开同一文件夹能接着上次。"""
    with tempfile.TemporaryDirectory() as tmp, patch.object(
        MainWindow, "save_task", autospec=True, side_effect=MainWindow.save_task
    ) as save:
        root = Path(tmp)
        window = MainWindow(SettingsManager(root / "settings.json"))
        try:
            folder = _open_fixture_task(root, window)
            rel, lid = window.task.current_file, window.task.current_layer
            window.mark_pass()
            assert window.save_label.text() == "未保存"

            save.reset_mock()
            QTest.keySequence(window, QKeySequence("Ctrl+W"))
            # 若防抖未取消，旧任务会在关闭后再次触发保存，快速重开时影响新任务。
            QTest.qWait(AUTOSAVE_DEBOUNCE_MS + 200)
            save.assert_called_once_with(window)

            assert window.isVisible()
            assert window.task is None
            assert window.save_label.text() == "未打开任务"
            progress = persistence.progress_path_for_folder(folder)
            saved = persistence.load_task(progress)
            assert saved.status_of(rel, lid) == PASSED, "关闭前未落盘，改动丢失"

            # 重新打开：进度原样恢复（关闭只是收起任务，不是丢弃）
            window.open_folder(folder)
            _wait_for_task(window)
            assert window.task.status_of(rel, lid) == PASSED
        finally:
            window.close()
            app.processEvents()

    print("PASS test_close_task_flushes_pending_save")


def test_close_task_aborts_when_save_fails() -> None:
    """保存失败（磁盘满 / 只读 / 权限）→ 中止关闭，保留现场并说明原因。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        window = MainWindow(SettingsManager(root / "settings.json"))
        try:
            _open_fixture_task(root, window)
            task = window.task
            window.mark_fail()
            with patch.object(
                persistence, "save_task", side_effect=OSError("磁盘空间不足")
            ), patch.object(
                QMessageBox, "warning", return_value=QMessageBox.StandardButton.Ok
            ) as warn:
                QTest.keySequence(window, QKeySequence("Ctrl+W"))
            app.processEvents()

            assert window.task is task, "保存失败时不应关闭任务"
            assert window.progress_file_path() is not None
            assert window.viewer.document is not None
            assert warn.call_count == 1, warn.call_args_list
            assert "保存失败" in warn.call_args[0][2]
            assert "磁盘空间不足" in warn.call_args[0][2]
            assert window.save_label.text().startswith("保存失败")

            # 故障排除后再关：正常关闭
            window.close_task()
            assert window.task is None
        finally:
            window.close()
            app.processEvents()

    print("PASS test_close_task_aborts_when_save_fails")


def test_window_and_quit_refuse_failed_save_then_allow_edit_and_retry() -> None:
    """拒绝退出后，切到首屏预加载范围以外的页面仍可编辑并保存。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        folder = _copy_fixtures(root / "chapter01")
        for name in ("004.psd", "005.psd"):
            shutil.copy2(folder / "001.psd", folder / name)
        window = MainWindow(SettingsManager(root / "settings.json"))
        try:
            window.show()
            window.open_folder(folder)
            _wait_for_task(window)
            task = window.task
            first = task.current_file, task.current_layer
            window.mark_fail()
            file_menu = window.menuBar().actions()[0].menu()
            quit_action = next(a for a in file_menu.actions() if a.text() == "退出")
            with patch.object(
                persistence, "save_task", side_effect=OSError("磁盘空间不足")
            ), patch.object(QMessageBox, "warning") as warn:
                assert not window.close()
                assert window.isVisible() and window.task is task
                quit_action.trigger()
                assert window.isVisible() and window.task is task
                assert warn.call_count == 2
                assert all("磁盘空间不足" in c.args[2] for c in warn.call_args_list)
                assert window.save_label.text().startswith("保存失败")
            assert task.status_of(*first) == FAILED
            assert window.save_task()
            progress = persistence.progress_path_for_folder(folder)
            assert persistence.load_task(progress).status_of(*first) == FAILED

            # 退出菜单也必须同步保存刚改过的位置与状态。
            window.file_panel.list_widget.setCurrentRow(4)
            _wait_for_task(window, "005.psd")
            last = task.current_file, task.current_layer
            window.mark_fail()
            assert window.save_label.text() == "未保存"
            quit_action.trigger()
            assert not window.isVisible() and window.task is None
            saved = persistence.load_task(progress)
            assert saved.status_of(*first) == saved.status_of(*last) == FAILED
            assert (saved.current_file, saved.current_layer) == last
        finally:
            window.close()
            app.processEvents()


def test_missing_progress_path_blocks_close_until_repaired() -> None:
    """已打开任务却不能定位进度文件时，不把未写入当作保存成功。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        window = MainWindow(SettingsManager(root / "settings.json"))
        try:
            folder = _open_fixture_task(root, window)
            task = window.task
            window.mark_fail()
            with (
                patch.object(TaskSession, "progress_path", new_callable=PropertyMock, return_value=None),
                patch.object(QMessageBox, "warning") as warn,
            ):
                assert not window.save_task()
                window.action_close.trigger()
                assert not window.close()
                assert window.isVisible() and window.task is task
                assert warn.call_count == 2
                assert all("进度文件路径" in c.args[2] for c in warn.call_args_list)
            assert window.close()
            saved = persistence.load_task(persistence.progress_path_for_folder(folder))
            assert saved.status_of(task.current_file, task.current_layer) == FAILED
        finally:
            window.close()
            app.processEvents()


def test_serialization_error_keeps_previous_progress_and_current_edits() -> None:
    """扩展数据无法写入 JSON 时，原文件和窗口内的新修改都应保留。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        window = MainWindow(SettingsManager(root / "settings.json"))
        try:
            folder = _open_fixture_task(root, window)
            task = window.task
            assert window.save_task()
            progress = persistence.progress_path_for_folder(folder)
            before = progress.read_bytes()
            window.mark_fail()
            with patch.dict(task.integrations, {"example": {"value": object()}}), patch.object(
                QMessageBox, "warning"
            ) as warn:
                assert not window.close()
                assert window.isVisible() and window.task is task
                assert warn.call_count == 1
                assert "JSON" in warn.call_args.args[2]
                assert progress.read_bytes() == before
            assert window.close()
            saved = persistence.load_task(progress)
            assert saved.status_of(task.current_file, task.current_layer) == FAILED
        finally:
            window.close()
            app.processEvents()


# ================================================================ 入口与快捷键


def test_close_task_entry_points_and_shortcut() -> None:
    """菜单/工具栏接入 + Ctrl+W 默认绑定、无冲突、随任务有无切换禁用状态。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        path = root / "settings.json"
        assert DEFAULT_KEYBINDINGS["close_task"] == "Ctrl+W"
        assert CORE_SHORTCUT_LABELS["close_task"] == "关闭当前任务"
        for scheme_types in OFFICIAL_SCHEMES.values():
            assert shortcut_conflicts(DEFAULT_KEYBINDINGS, scheme_types) == {}
        assert reserved_core_shortcuts(DEFAULT_KEYBINDINGS) == {}

        window = MainWindow(SettingsManager(path))
        window.show()
        window.activateWindow()
        app.processEvents()
        try:
            # 未打开任务：按钮/菜单项禁用
            assert window.action_close.isEnabled() is False
            assert "Ctrl+W" in window.action_close.text(), window.action_close.text()
            assert "Ctrl+W 关闭" in window.hint_label.text(), window.hint_label.text()
            # 工具栏与文件菜单都挂上了这个动作
            assert window.action_close in window.findChildren(type(window.action_close))
            file_menu = window.menuBar().actions()[0].menu()
            assert window.action_close in file_menu.actions()

            # 无任务时按 Ctrl+W：静默无操作（不弹框、不崩）
            with patch.object(QMessageBox, "warning") as warn:
                QTest.keyClick(
                    window, QKeySequence("Ctrl+W")[0].key(),
                    QKeySequence("Ctrl+W")[0].keyboardModifiers(),
                )
                app.processEvents()
            assert warn.call_count == 0
            assert window.task is None

            # 打开任务后：可用 → 按 Ctrl+W 关闭
            _open_fixture_task(root, window)
            assert window.action_close.isEnabled() is True
            assert window.settings_manager.settings.binding("close_task") == "Ctrl+W"

            QTest.keyClick(
                window, QKeySequence("Ctrl+W")[0].key(),
                QKeySequence("Ctrl+W")[0].keyboardModifiers(),
            )
            app.processEvents()
            assert window.task is None, "Ctrl+W 应关闭当前任务"
            assert window.action_close.isEnabled() is False

            # 绑定会随设置落盘（可在 设置 →「设置快捷键…」里重绑定）
            window.settings_manager.save()
            import json
            raw = json.loads(path.read_text(encoding="utf-8"))
            assert raw["keybindings"]["close_task"] == "Ctrl+W"

            # 改绑打开类快捷键后，空画布提示跟着更新（不写死默认键）
            save_shortcuts(window, open_folder="Ctrl+Alt+O")
            assert "Ctrl+Alt+O" in window.viewer.empty_hint, window.viewer.empty_hint
        finally:
            window.close()
            app.processEvents()

    print("PASS test_close_task_entry_points_and_shortcut")


if __name__ == "__main__":
    failed = 0
    for name, fn in [
        (k, v) for k, v in sorted(globals().items()) if k.startswith("test_")
    ]:
        try:
            fn()
        except Exception:
            failed += 1
            print(f"FAIL {name}")
            import traceback

            traceback.print_exc()
    sys.exit(1 if failed else 0)
