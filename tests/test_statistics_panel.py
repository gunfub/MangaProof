# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""统计面板的图层芯片、导航信号与未读 PSD 进度（需求 §41～§43）。

背景：芯片墙每行原写死 12 个。``QGridLayout`` 的最小宽度是各列之和，12 个芯片
= 12×22 + 11×2 = 286px，比左栏的自然宽度还宽（左栏宽度由上面的 PSD 文件列表
决定：``QListWidget`` 默认 sizeHint 256 + 面板边距 12 = 268px）。于是芯片墙反过来
把左 dock 撑到 306px、画布被挤掉 38px——观感就是"界面莫名被撑宽两个格子"。
现在上限是 ``CHIP_COLUMNS``（10 个 = 238px，放得下）。

布局约束：

- 第 11 个芯片必须落到下一行（用 ``QGridLayout.getItemPosition`` 判定，
  不依赖像素与间距——间距只是最小值，多余宽度会被布局摊到列间）；
- 真实 ``MainWindow`` 里塞 11/12/24/40 个图层，左 dock 与画布宽度不得变化，
  且面板最小宽度不得反超左边文件列表的自然宽度（取运行时值，不硬编码 268）。

运行：QT_QPA_PLATFORM=offscreen uv run python -m pytest tests/test_statistics_panel.py -v
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(0, str(Path(__file__).parent.parent))

from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from mangaproof.config.settings import SettingsManager  # noqa: E402
from mangaproof.psd.layer_model import LayerInfo
from mangaproof.review import persistence
from mangaproof.review.state import UNREVIEWED  # noqa: E402
from mangaproof.ui import task_loader
from mangaproof.ui.dialogs import IssueDialog
from mangaproof.ui.main_window import MainWindow  # noqa: E402
from mangaproof.ui.statistics_panel import CHIP_COLUMNS, StatisticsPanel  # noqa: E402
from tests.task_ui import StubDocument, open_stub, wait_for_document

app = QApplication.instance() or QApplication([])


def _feed(panel: StatisticsPanel, n: int, psd: str = "001.psd") -> None:
    """给面板塞 n 个图层（全部未监制）。"""
    panel.set_current_psd(
        psd, [f"图层 {i}" for i in range(n)], [UNREVIEWED] * n, [0] * n
    )


def _positions(panel: StatisticsPanel) -> list[tuple[int, int]]:
    """每个芯片在网格里的 (行, 列)。"""
    layout = panel.chip_layout
    return [layout.getItemPosition(i)[:2] for i in range(layout.count())]


def _settle(rounds: int = 3) -> None:
    """跑几轮事件循环，让 QMainWindow 把布局走完。

    offscreen 下 ``show()`` 之后还会再走一轮布局（例如右栏按字体度量定宽后，
    中央区要让出宽度），只 pump 一次就取基线会读到中间态，把"窗口自己收敛"
    误判成"芯片把画布挤窄"。
    """
    for _ in range(rounds):
        app.processEvents()


def test_chip_wrap_caps_at_ten_columns():
    panel = StatisticsPanel()
    _feed(panel, CHIP_COLUMNS + 2)

    positions = _positions(panel)
    assert len(positions) == CHIP_COLUMNS + 2
    # 前 10 个一行排满；第 11 个必须换行——12 列时代第 11、12 个还挤在第一行
    assert positions[0] == (0, 0)
    assert positions[CHIP_COLUMNS - 1] == (0, CHIP_COLUMNS - 1)
    assert positions[CHIP_COLUMNS] == (1, 0)
    assert positions[CHIP_COLUMNS + 1] == (1, 1)

    # 多行也不越界：40 个图层 = 4 行 × 10 列
    _feed(panel, 40, psd="002.psd")
    positions = _positions(panel)
    assert len(positions) == 40
    assert positions == [(i // CHIP_COLUMNS, i % CHIP_COLUMNS) for i in range(40)]


def test_chips_never_widen_left_dock(tmp_path):
    window = MainWindow(SettingsManager(tmp_path / "settings.json"))
    window.resize(1440, 900)
    window.show()
    _settle()
    try:
        # 未打开任务时的左栏宽度 = 自然宽度（由文件列表的 sizeHint 决定）
        base_dock = window.left_dock.width()
        base_viewer = window.viewer.width()
        assert base_dock > 0 and base_viewer > 0

        for n in (CHIP_COLUMNS + 1, CHIP_COLUMNS + 2, 24, 40):
            _feed(window.stats_panel, n, psd=f"{n:03d}.psd")
            _settle()
            assert window.left_dock.width() == base_dock, f"{n} 图层把左栏撑宽了"
            assert window.viewer.width() == base_viewer, f"{n} 图层把画布挤窄了"
            # 芯片墙的最小宽度必须留在左栏自然宽度之内（否则 QGridLayout 会反撑 dock）
            assert (
                window.stats_panel.minimumSizeHint().width()
                <= window.file_panel.sizeHint().width()
            ), f"{n} 图层：芯片墙最小宽度超过左栏自然宽度"
    finally:
        window.close()


def test_unreadable_page_does_not_disappear_or_imply_completion(tmp_path):
    def read(path, **kwargs):
        if path.name == "broken.psd":
            raise OSError("读取失败")
        layers = [
            LayerInfo(str(i), f"图层{i}", (0, 0, 10, 10), True, "pixel")
            for i in range(2)
        ]
        doc = StubDocument(layers if path.name == "a.psd" else [])
        doc.path = path
        return doc

    for name in ("a.psd", "broken.psd", "zero.psd"):
        (tmp_path / name).touch()
    window = MainWindow(SettingsManager(tmp_path / "settings.json"))
    window.settings.position_mode = "fast"
    window.settings.generate_pdf_on_complete = False
    window.show()
    stats = window.stats_panel
    progress = stats.progress_bar
    with (
        patch.object(task_loader, "PSDDocument", side_effect=read),
        patch.object(QMessageBox, "warning") as warning,
        patch.object(QMessageBox, "critical") as error,
        patch.object(QMessageBox, "information") as notice,
    ):
        try:
            window.open_folder(tmp_path)
            wait_for_document(window, "a.psd")
            assert warning.call_count == 1 and "broken.psd" in warning.call_args.args[2]
            assert "已读 2 / 3 页" in stats.total_title.text()
            assert ">3<" in stats.total_cells["files"].text()
            assert ">2<" in stats.total_cells["layers"].text()
            rows = window.file_panel.list_widget
            assert rows.item(1).text().startswith("○")
            assert rows.item(2).text().startswith("✓")
            window.mark_pass()
            assert progress.value() * 2 == progress.maximum()
            assert "已读图层" in progress.text() and "1 页未读" in progress.text()
            window.mark_pass()
            assert "2 / 2" in progress.text() and "100%" not in progress.text()
            assert "1 页未读" in progress.text()
            notice.assert_not_called()
            window.next_psd()
            wait_for_document(window, "zero.psd")
            assert rows.currentRow() == 2
            assert window.layer_panel.placeholder_label.text()
            assert stats.chip_layout.count() == 0
            assert not window.issue_panel.pass_btn.isEnabled()
            window.close_task()
            assert progress.value() == 0 and "未读" not in progress.text()
            assert stats.total_title.text() == "总体统计"
            error.assert_not_called()
        finally:
            assert window.close()


def test_only_user_selection_emits_navigation_signals(tmp_path):
    layers = [
        LayerInfo(str(i), f"图层{i}", (0, 0, 10, 10), True, "pixel")
        for i in range(3)
    ]
    window = MainWindow(SettingsManager(tmp_path / "settings.json"))
    window.settings.position_mode = "fast"
    window.show()
    files, selections = [], []
    window.file_panel.file_activated.connect(files.append)
    window.layer_panel.layer_activated.connect(selections.append)
    try:
        open_stub(window, StubDocument(layers))
        window.next_layer()
        assert window.layer_panel.list_widget.currentRow() == 1
        stats = window.stats_panel
        chip = stats.chip_layout.itemAtPosition(0, 2).widget()
        chip.click()
        assert window.layer_panel.list_widget.currentRow() == 2
        assert window.issue_panel.layer_name_label.text().endswith("图层2")
        assert window.focusWidget() is window.viewer
        # 刷新问题和统计时，不能重建当前页的行或让它们再次触发导航。
        row = window.layer_panel.list_widget.item(2)
        with patch.object(IssueDialog, "exec", return_value=IssueDialog.DialogCode.Accepted):
            window.issue_panel.custom_btn.click()
        assert chip.toolTip() == row.text() == "✗ 图层2（1 个问题）"
        assert ">1<" in stats.total_cells["issues"].text()
        window.issue_panel.issue_list.setCurrentRow(0)
        window.issue_panel.delete_btn.click()
        assert chip.toolTip() == row.text() == "✗ 图层2"
        assert ">0<" in stats.total_cells["issues"].text()
        window.layer_panel.set_current_row(0)
        assert window.position.index == 0
        window.close_task()
        assert selections == [0] and files == []
    finally:
        assert window.close()


def test_folder_symlink_counts_one_page_and_retains_both_verification_records(tmp_path):
    target = tmp_path / "a.psd"
    alias = tmp_path / "b.psd"
    shutil.copy2(Path(__file__).parent / "data/chapter01/001.psd", target)
    try:
        alias.symlink_to(target)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"当前平台无法创建符号链接：{exc}")

    window = MainWindow(SettingsManager(tmp_path / "settings.json"))
    window.settings.position_mode = "fast"
    window.settings.generate_pdf_on_complete = False
    window.show()
    with (
        patch.object(QMessageBox, "warning") as warning,
        patch.object(QMessageBox, "critical") as error,
        patch.object(QMessageBox, "information") as notice,
    ):
        try:
            window.open_folder(tmp_path)
            wait_for_document(window, target.name)
            stats = window.stats_panel
            rows = window.file_panel.list_widget
            count = len(window.current_doc.layers)
            assert "未读" not in stats.progress_bar.text()
            assert rows.count() == 2 and rows.currentRow() == 0
            window.file_panel.set_current_row(1)
            assert window.position.file == target.name and rows.currentRow() == 0
            assert ">1<" in stats.total_cells["files"].text()
            assert f">{count}<" in stats.total_cells["layers"].text()
            for _ in range(count):
                window.mark_pass()
            assert stats.progress_bar.text() == "100%"
            assert rows.currentRow() == 0
            notice.assert_called_once()
            warning.assert_not_called()
            error.assert_not_called()
            window.close_task()
        finally:
            assert window.close()
    saved = persistence.load_task(persistence.progress_path_for_folder(tmp_path))
    assert [record.relative_path for record in saved.files] == ["a.psd", "a.psd"]
    assert persistence.verify_folder(saved, [target, alias], tmp_path)[0]
    saved.files[1].size += 1
    assert not persistence.verify_folder(saved, [target, alias], tmp_path)[0]
