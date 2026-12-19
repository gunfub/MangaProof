# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""左右并排对比（2026-10，第二种对比形态）回归。

覆盖：
- ``SplitLayout`` 几何：固定 50/50、4px 分隔、命中、适配尺寸；
- ``fit_zoom`` 的 contain 语义（单栏 / 窄栏都完整装下）；
- Viewer 分栏像素：左 bg（原图）/ 右 merged（成品图）、分隔条颜色；
- 角标计时：切分屏 3 秒、无任务常显、同任务换文件不重复；
- 无 bg 回退 merged；阶段 B 注入 bg 后左栏切换；
- 按栏滚轮锚点、拖框只截中线方向；
- compare_form 设置读写、设置页置灰、主窗口模式接线与设置保存后的重定位。

运行：QT_QPA_PLATFORM=offscreen uv run python -m pytest tests/test_split_view.py -v
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import Mock

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QImage, QWheelEvent
from PySide6.QtTest import QTest, QSignalSpy
from PySide6.QtWidgets import QApplication

from mangaproof.camera.zoom import fit_zoom
from mangaproof.config.settings import (
    DEFAULT_COMPARE_FORM,
    SettingsManager,
)
from mangaproof.position_modes import POSITION_FAST
from mangaproof.psd.layer_model import LayerInfo
from mangaproof.ui.main_window import MainWindow
from mangaproof.ui.split_view import GAP_PX, SplitLayout
from mangaproof.ui.viewer_widget import (
    SOURCE_BG,
    SOURCE_MERGED,
    ViewerWidget,
    numpy_to_qimage,
)

from tests.settings_ui import choose, save_settings
from tests.task_ui import StubDocument, open_stub

app = QApplication.instance() or QApplication([])


class FakeDoc:
    """只够 Viewer 绘制/定位用：merged 绿、bg 红且可裁剪偏移。"""

    def __init__(
        self,
        size=(1600, 2400),
        bg_size=(1200, 2000),
        bg_offset=(200, 300),
        *,
        with_bg: bool = True,
        bg_available: bool = True,
    ):
        self.size = size
        self._merged = np.zeros((size[1], size[0], 4), dtype=np.uint8)
        self._merged[..., 1] = 255      # RGBA：绿
        self._merged[..., 3] = 255
        self._bg = None
        self._has_bg = with_bg
        if with_bg and bg_available:
            arr = np.zeros((bg_size[1], bg_size[0], 4), dtype=np.uint8)
            arr[..., 0] = 255           # RGBA：红
            arr[..., 3] = 255
            self._bg = (bg_offset[0], bg_offset[1], arr)

    def merged_np(self):
        return self._merged

    def bg_image(self):
        return self._bg

    def has_bg(self):
        return self._has_bg


def _viewer(doc=None, width: int = 1200, height: int = 800) -> ViewerWidget:
    v = ViewerWidget()
    v.resize(width, height)
    v.show()
    if doc is not None:
        v.set_document(doc)
    app.processEvents()
    return v


def _rgb(viewer: ViewerWidget):
    img = viewer.grab().toImage().convertToFormat(QImage.Format.Format_RGB32)
    buf = np.frombuffer(img.constBits(), dtype=np.uint8)
    buf = buf.reshape(img.height(), img.bytesPerLine() // 4, 4)[:, : img.width(), :]
    # 必须 copy：QImage 在函数返回后释放，返回视图会读到已释放内存（段错误）
    return buf[:, :, 2].copy(), buf[:, :, 1].copy(), buf[:, :, 0].copy()  # RGB32 内存序 BGRA


def _wait(seconds: float) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.01)


# --------------------------------------------------------------------------- #
# 几何 / 拟合
# --------------------------------------------------------------------------- #


def test_split_layout_geometry():
    layout = SplitLayout()
    panes = layout.panes(1200, 800, SOURCE_BG, SOURCE_MERGED)
    assert [p.size_px() for p in panes] == [(598, 800), (598, 800)]
    assert layout.gap == GAP_PX == 4
    assert layout.fit_size(1200, 800) == (598, 800)
    divider = layout.divider(1200, 800)
    assert (divider.x(), divider.y(), divider.width(), divider.height()) == (598, 0, 4, 800)

    # 命中：左栏 / 4px 分隔条 / 右栏
    assert SplitLayout.pane_at(QPointF(0, 10), panes).source == SOURCE_BG
    assert SplitLayout.pane_at(QPointF(597, 10), panes).source == SOURCE_BG
    assert SplitLayout.pane_at(QPointF(598, 10), panes) is None
    assert SplitLayout.pane_at(QPointF(601, 10), panes) is None
    assert SplitLayout.pane_at(QPointF(602, 10), panes).source == SOURCE_MERGED

    # 奇数宽度：左栏是较小侧，右栏多 1px，总数仍等于窗口宽
    odd = layout.panes(1201, 800, SOURCE_BG, SOURCE_MERGED)
    assert [p.size_px()[0] for p in odd] == [598, 599]
    assert odd[1].rect.x() == 602
    assert odd[1].rect.right() == 1201


def test_fit_zoom_contain():
    """Q2：单栏/窄栏都用 contain；100% = 宽高都能完整装下。"""
    # 1600×2400 放进 448×800 半栏 → 宽度是更紧的一侧
    assert fit_zoom((0, 0, 1600, 2400), (448, 800), 1.0) == pytest.approx(0.28)
    # 放进 900×800 整窗 → 高度是更紧的一侧（与旧算法相同）
    assert fit_zoom((0, 0, 1600, 2400), (900, 800), 1.0) == pytest.approx(1.0 / 3.0)
    # 放进 598×800 半栏 → 高度受限（旧算法也相同）
    assert fit_zoom((0, 0, 1600, 2400), (598, 800), 1.0) == pytest.approx(1.0 / 3.0)
    # 60% 比例乘在 contain 上
    expect = 0.6 * min(448 / 400.0, 800 / 300.0)
    assert fit_zoom((0, 0, 400, 300), (448, 800), 0.6) == pytest.approx(expect)
    # 退化输入
    assert fit_zoom(None, (100, 100), 0.6) is None
    assert fit_zoom((0, 0, 0, 10), (100, 100), 0.6) is None


# --------------------------------------------------------------------------- #
# Viewer：像素 / 角标 / 回退
# --------------------------------------------------------------------------- #


def test_split_paint_pixels_and_divider():
    doc = FakeDoc()
    v = _viewer(doc)
    v.set_split_mode(True)
    v.recenter_on_rect((0, 0, *doc.size), 1.0)
    app.processEvents()

    r, g, b = _rgb(v)
    # 左栏：bg 红（裁剪图 1200×2000 @ 偏移 (200,300)，fit 0.333）
    assert r[400, 300] > 200 and g[400, 300] < 60 and b[400, 300] < 60
    # 右栏：merged 绿
    assert g[400, 900] > 200 and r[400, 900] < 60 and b[400, 900] < 60
    # 4px 分隔条：COLOR_BORDER #4a4e54
    c = v.grab().toImage().pixelColor(599, 400)
    assert (c.red(), c.green(), c.blue()) == (0x4A, 0x4E, 0x54)


def test_split_labels_timer_and_empty_state():
    v = _viewer(FakeDoc())
    v.set_split_mode(True)
    app.processEvents()
    assert v.labels_visible, "切到并排时角标应出现"

    v.show_labels(60)
    _wait(0.25)
    assert not v.labels_visible, "到时后角标应消失"

    # 无任务：角标常显（Q5）
    v.set_document(None)
    assert v.labels_visible
    # 无任务 → 有任务：重新显示 3 秒（Q3）
    v.set_document(FakeDoc())
    assert v.labels_visible

    # 退出分屏：角标不再显示
    v.set_split_mode(False)
    assert not v.labels_visible


def test_split_left_source_fallback_and_injection():
    doc = FakeDoc(size=(200, 200), with_bg=False)
    v = _viewer(doc)
    v.set_split_mode(True)
    v.recenter_on_rect((0, 0, *doc.size), 1.0)

    def pane_colors():
        image = v.grab().toImage()
        return [image.pixelColor(x, image.height() // 2).name()
                for x in (image.width() // 4, image.width() * 3 // 4)]

    # 尚无背景时双栏都显示绿色成品图。注入红色背景后，只有左栏变色。
    assert pane_colors() == ["#00ff00", "#00ff00"]
    pixels = np.full((200, 200, 4), (255, 0, 0, 255), dtype=np.uint8)
    v.inject_qimage(doc, SOURCE_BG, numpy_to_qimage(pixels))
    assert pane_colors() == ["#ff0000", "#00ff00"]

    # 下一页尝试过提取但没有 bg 像素，不能显示上一页的背景。
    v.set_document(FakeDoc(size=(200, 200), with_bg=True, bg_available=False))
    v.recenter_on_rect((0, 0, 200, 200), 1.0)
    assert pane_colors() == ["#00ff00", "#00ff00"]


def test_interrupted_split_draw_keeps_merged_and_does_not_repeat_decoding():
    doc = FakeDoc(size=(200, 200), with_bg=False)
    doc.has_bg = lambda: True
    doc.bg_image = Mock(side_effect=MemoryError("背景图过大"))
    viewer = _viewer(doc)
    viewer.set_split_mode(True)
    viewer.recenter_on_rect((0, 0, *doc.size), 1.0)
    for _ in range(2):
        image = viewer.grab().toImage()
        assert image.pixelColor(image.width() // 4, image.height() // 2).name() == "#00ff00"
    doc.bg_image.assert_called_once()


def test_split_exit_restores_merged():
    v = _viewer(FakeDoc())
    v.set_split_mode(True)
    v.set_source(SOURCE_BG)
    assert v.split_mode
    v.set_split_mode(False)
    assert v.source == SOURCE_MERGED


# --------------------------------------------------------------------------- #
# Viewer：滚轮 / 拖框
# --------------------------------------------------------------------------- #


def test_split_wheel_anchor_is_pane_local():
    v = _viewer(FakeDoc())
    v.set_split_mode(True)
    v.camera.zoom = 0.5
    v.camera.center_on(800.0, 1200.0)
    vw, vh = SplitLayout().fit_size(v.width(), v.height())
    sx, sy = vw * 0.3, vh * 0.4
    before = v.camera.screen_to_world(sx, sy, vw, vh)

    # 在两栏的同一局部位置各缩放一次，锚点始终对应同一世界坐标。
    for offset in (0, vw + GAP_PX):
        pos = QPointF(offset + sx, sy)
        event = QWheelEvent(
            pos, v.mapToGlobal(pos), QPoint(0, 0), QPoint(0, 120),
            Qt.MouseButton.NoButton, Qt.KeyboardModifier.ControlModifier,
            Qt.ScrollPhase.NoScrollPhase, False,
        )
        zoom = v.camera.zoom
        QApplication.sendEvent(v, event)
        assert v.camera.zoom == pytest.approx(zoom * 1.25)
        after = v.camera.screen_to_world(sx, sy, vw, vh)
        assert after == pytest.approx(before, abs=1e-6)


def test_split_drag_emits_same_world_rect_in_both_panes():
    v = _viewer(FakeDoc())
    try:
        v.set_split_mode(True)
        v.set_redraw_mode(True)
        v.camera.zoom = 0.5
        v.camera.center_on(800.0, 1200.0)
        width, height = SplitLayout().fit_size(v.width(), v.height())
        rects = QSignalSpy(v.rect_drawn)
        for offset in (0, width + GAP_PX):
            start = QPoint(offset + 100, 300)
            end = QPoint(offset + 220, 500)
            QTest.mousePress(v, Qt.MouseButton.LeftButton, pos=start)
            QTest.mouseMove(v, end)
            QTest.mouseRelease(v, Qt.MouseButton.LeftButton, pos=end)

        # 两次拖框都应以各自栏的左上角为屏幕原点。
        x, y = v.camera.screen_to_world(100, 300, width, height)
        assert rects.count() == 2
        assert rects.at(0) == pytest.approx((x, y, 240, 400))
        assert rects.at(1) == pytest.approx(rects.at(0))
    finally:
        v.close()


def test_split_drag_clamps_x_at_divider():
    v = _viewer(FakeDoc())
    v.set_split_mode(True)
    v.set_redraw_mode(True)
    v.camera.zoom = 0.5
    v.camera.center_on(800.0, 1200.0)
    lw, vh = SplitLayout().fit_size(v.width(), v.height())
    rects = QSignalSpy(v.rect_drawn)
    QTest.mousePress(v, Qt.MouseButton.LeftButton, pos=QPoint(100, 300))
    QTest.mouseMove(v, QPoint(lw + 250, 500))
    QTest.mouseRelease(v, Qt.MouseButton.LeftButton, pos=QPoint(lw + 250, 500))

    assert rects.count() == 1, "拖框应发出 rect_drawn"
    x, y, w, h = rects.at(0)
    pane_right_world = v.camera.screen_to_world(lw, 0, lw, vh)[0]
    assert x + w == pytest.approx(pane_right_world, abs=1e-6), "越过中线应截在起手栏右缘"
    assert w > 0 and h > 0


# --------------------------------------------------------------------------- #
# 设置 / 主窗口接线
# --------------------------------------------------------------------------- #


def test_compare_form_settings_roundtrip():
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "settings.json"
        sm = SettingsManager(p)
        assert sm.settings.compare_form == DEFAULT_COMPARE_FORM == "flash"

        sm.settings.compare_form = "split"
        sm.save()
        assert SettingsManager(p).settings.compare_form == "split"

        p.write_text(json.dumps({"compare_form": "bogus"}), encoding="utf-8")
        assert SettingsManager(p).settings.compare_form == DEFAULT_COMPARE_FORM

        p.write_text(json.dumps({"layer_display_ratio": 0.5}), encoding="utf-8")
        assert SettingsManager(p).settings.compare_form == "flash"


def test_settings_dialog_split_form_greys_flash_rows():
    from mangaproof.config.settings import Settings
    from mangaproof.ui.settings_dialog import SettingsDialog

    dlg = SettingsDialog(Settings(), None)
    compare = dlg.pages["compare"]
    try:
        split_idx = compare.compare_form_combo.findData("split")
        assert split_idx >= 0
        compare.compare_form_combo.setCurrentIndex(split_idx)
        assert not compare.compare_mode_combo.isEnabled()
        assert not compare.compare_speed_combo.isEnabled()

        # 回到闪切：模式可用；手动挡只灰速度
        compare.compare_form_combo.setCurrentIndex(compare.compare_form_combo.findData("flash"))
        assert compare.compare_mode_combo.isEnabled()
        compare.compare_mode_combo.setCurrentIndex(
            compare.compare_mode_combo.findData("manual")
        )
        assert not compare.compare_speed_combo.isEnabled()
        compare.compare_mode_combo.setCurrentIndex(
            compare.compare_mode_combo.findData("auto")
        )
        assert compare.compare_speed_combo.isEnabled()

        # 复位 → 闪切；应用 → 写回 settings
        compare.compare_form_combo.setCurrentIndex(split_idx)
        dlg.reset_btn.click()
        assert compare.compare_form_combo.currentData() == "flash"
        compare.compare_form_combo.setCurrentIndex(split_idx)
        s = Settings()
        dlg.apply_to(s)
        assert s.compare_form == "split"
    finally:
        dlg.close()
        app.processEvents()


@pytest.mark.parametrize("form, hidden_only", [("flash", False), ("split", False), ("flash", True)])
def test_background_decode_failure_is_visible_in_both_compare_modes(
    tmp_path, form, hidden_only, monkeypatch,
):
    from PIL import Image
    from psd_tools import PSDImage
    from psd_tools.api.layers import PixelLayer

    from mangaproof.psd.document import PSDDocument
    from mangaproof.review.state import STATUS_ICONS, UNREVIEWED

    def broken(*args, **kwargs):
        raise OSError("通道数据损坏")

    pixels = Image.new("RGBA", (40, 40), (255, 0, 0, 255))
    psd = PSDImage.frompil(pixels)
    if not hidden_only:
        PixelLayer.frompil(pixels, psd, name="修图")
    bg = PixelLayer.frompil(pixels, psd, name="bg")
    bg.visible = not hidden_only
    monkeypatch.setattr(bg, "topil", broken)
    monkeypatch.setattr(bg, "composite", broken)
    doc = PSDDocument(tmp_path / "001.psd", psd=psd)
    sm = SettingsManager(tmp_path / "settings.json")
    sm.settings.compare_form = form
    window = MainWindow(sm)
    try:
        open_stub(window, doc)
        deadline = time.monotonic() + 5
        while "解码失败" not in window.warmup_label.text() and time.monotonic() < deadline:
            _wait(0.01)
        assert "背景图层解码失败" in window.warmup_label.text()
        assert window.viewer.document is doc
        if hidden_only:
            assert window.layer_panel.list_widget.count() == 1
            assert window.file_panel.list_widget.item(0).text().startswith(STATUS_ICONS[UNREVIEWED])
        if form == "flash":
            window.action_compare.trigger()
            assert "bg" in window.statusBar().currentMessage()
            assert "解码失败" in window.statusBar().currentMessage()
    finally:
        window.close()
        window.deleteLater()
        app.processEvents()


def _save_form(window, form):
    save_settings(window, lambda d: choose(d.pages["compare"].compare_form_combo, form))


def test_main_window_split_wiring_and_space():
    with tempfile.TemporaryDirectory() as tmp:
        sm = SettingsManager(Path(tmp) / "settings.json")
        sm.settings.compare_form = "split"
        w = MainWindow(sm)
        try:
            assert w.viewer.split_mode is True
            assert "对比" not in w.hint_label.text(), "分屏下不应再提示 Space 对比"

            # Space 静默无效（A3/F6）
            w.show()
            w.activateWindow()
            app.processEvents()
            QTest.keyClick(w, Qt.Key.Key_Space)
            assert not w.action_compare.isChecked()
            assert w.viewer.split_mode

            open_stub(w, StubDocument([]))
            assert w.action_close.isEnabled()
            assert not w.action_compare.isEnabled(), "并排下工具栏仅置灰"

            # 切回闪切：按钮恢复、底部提示恢复；再切回并排
            _save_form(w, "flash")
            assert w.viewer.split_mode is False
            assert w.action_compare.isEnabled()
            assert "对比" in w.hint_label.text()

            _save_form(w, "split")
            assert w.viewer.split_mode is True
            assert not w.action_compare.isEnabled()
            assert "对比" not in w.hint_label.text()
        finally:
            w.close()
            w.deleteLater()
            app.processEvents()


@pytest.mark.parametrize("auto_locate", [True, False])
def test_open_settings_form_change_repositions(tmp_path, auto_locate):
    """保存并排形式后，只定位一次。自动定位开时适配当前层，关时适配整页。"""
    sm = SettingsManager(tmp_path / "settings.json")
    sm.settings.auto_locate = auto_locate
    sm.settings.position_mode = POSITION_FAST
    sm.settings.layer_display_ratio = 0.5
    w = MainWindow(sm)
    try:
        w.resize(1200, 800)
        w.show()
        app.processEvents()
        layer = LayerInfo("a", "文字", (100, 200, 1100, 400), True, "pixel")
        doc = StubDocument([layer], size=(2400, 1000))
        open_stub(w, doc)
        viewer = w.viewer
        zoom = viewer.camera.zoom
        moved = QSignalSpy(viewer.camera_changed)
        _save_form(w, "split")

        assert w.settings.compare_form == "split"
        assert viewer.split_mode
        assert moved.count() == 1
        viewport = SplitLayout().fit_size(viewer.width(), viewer.height())
        target = layer.bounds if auto_locate else (0, 0, *doc.size)
        expected = fit_zoom(target, viewport, 0.5 if auto_locate else 1.0)
        assert viewer.camera.zoom == pytest.approx(expected)
        assert viewer.camera.zoom < zoom
        center = viewer.camera.center_x, viewer.camera.center_y
        assert center == ((600, 300) if auto_locate else (1200, 500))
        assert "左原图" in w.statusBar().currentMessage()
        assert SettingsManager(sm.path).settings.compare_form == "split"
    finally:
        w.close()
        w.deleteLater()
        app.processEvents()
