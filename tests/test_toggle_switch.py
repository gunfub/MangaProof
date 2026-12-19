# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""胶囊开关 ToggleSwitch：点击切换（不拖动）、禁用、状态即时、开/关配色。

这个控件是设置页里所有「开 / 关」项的载体，交互上刻意保持最简单：
点任意位置切换一次，滑块只是视觉（120ms 滑动），不跟随鼠标拖动，
所以不会出现"拖到一半"的中间状态。

运行：QT_QPA_PLATFORM=offscreen uv run python -m pytest tests/test_toggle_switch.py -v
"""

from __future__ import annotations

import os
import sys
from math import sqrt
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(0, str(Path(__file__).parent.parent))

from PySide6.QtCore import QPoint, QSize, Qt
from PySide6.QtGui import QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QHBoxLayout, QWidget

from mangaproof.ui.widgets import ToggleSwitch


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def _standalone(qapp) -> ToggleSwitch:
    switch = ToggleSwitch()
    switch.resize(switch.sizeHint())
    switch.show()
    qapp.processEvents()
    return switch


def test_size_is_compact_pill(qapp):
    switch = _standalone(qapp)
    try:
        assert switch.sizeHint() == switch.minimumSizeHint() == switch.size() == QSize(40, 20)
        assert switch.isCheckable() and not switch.isChecked()
    finally:
        switch.close()
        switch.deleteLater()


def test_click_anywhere_toggles(qapp):
    switch = _standalone(qapp)
    try:
        # 点左半边（关着时滑块在这一侧）也能切换，不需要瞄准滑块
        QTest.mouseClick(
            switch, Qt.MouseButton.LeftButton, pos=QPoint(6, switch.height() // 2)
        )
        assert switch.isChecked() is True
        # 点右半边同样切换
        QTest.mouseClick(
            switch,
            Qt.MouseButton.LeftButton,
            pos=QPoint(switch.width() - 6, switch.height() // 2),
        )
        assert switch.isChecked() is False
    finally:
        switch.close()
        switch.deleteLater()


def test_space_key_toggles(qapp):
    switch = _standalone(qapp)
    try:
        switch.setFocus()
        qapp.processEvents()
        QTest.keyClick(switch, Qt.Key.Key_Space)
        assert switch.isChecked() is True
        QTest.keyClick(switch, Qt.Key.Key_Space)
        assert switch.isChecked() is False
    finally:
        switch.close()
        switch.deleteLater()


def test_dragging_does_not_toggle(qapp):
    """按住滑块拖到外面松手：不切换（没有"拖动滑块"这种交互）。"""
    switch = _standalone(qapp)
    try:
        QTest.mousePress(
            switch, Qt.MouseButton.LeftButton, pos=QPoint(8, switch.height() // 2)
        )
        QTest.mouseMove(switch, QPoint(switch.width() + 60, switch.height() + 40))
        QTest.mouseRelease(
            switch,
            Qt.MouseButton.LeftButton,
            pos=QPoint(switch.width() + 60, switch.height() + 40),
        )
        assert switch.isChecked() is False
    finally:
        switch.close()
        switch.deleteLater()


def test_disabled_does_not_toggle(qapp):
    switch = _standalone(qapp)
    try:
        switch.setEnabled(False)
        QTest.mouseClick(
            switch, Qt.MouseButton.LeftButton, pos=switch.rect().center()
        )
        assert switch.isChecked() is False
    finally:
        switch.close()
        switch.deleteLater()


def test_state_is_immediate(qapp):
    """滑块滑动只是视觉：`isChecked()` 在点击当拍就是新状态。"""
    switch = _standalone(qapp)
    try:
        QTest.mouseClick(switch, Qt.MouseButton.LeftButton, pos=switch.rect().center())
        assert switch.isChecked() is True     # 不等动画
        switch.setChecked(False)
        assert switch.isChecked() is False    # 程序化设置同样即时
    finally:
        switch.close()
        switch.deleteLater()


def test_on_off_paint_differs(qapp):
    """开/关两态的配色必须不同（轨道强调色 vs 边框色；滑块左右位置不同）。"""
    host = QWidget()
    lay = QHBoxLayout(host)
    lay.setSpacing(8)
    off = ToggleSwitch()
    on = ToggleSwitch()
    on.setChecked(True)
    lay.addWidget(off)
    lay.addWidget(on)
    host.resize(140, 40)
    host.show()
    qapp.processEvents()
    try:
        off_img = off.grab().toImage()
        on_img = on.grab().toImage()
        assert off_img.size() == on_img.size()
        # grab() 返回物理像素，按图像尺寸取样才能在不同缩放下都命中滑块中心。
        y = off_img.height() // 2
        left, right = y, off_img.width() - 1 - y
        off_left = off_img.pixelColor(left, y)      # 关：这一侧是滑块（浅灰）
        on_left = on_img.pixelColor(left, y)        # 开：这一侧是轨道（强调色）
        assert off_left != on_left
        assert on_left.blue() > on_left.red(), on_left.name()   # 开：蓝色轨道
        # 另一侧相反：关是深色轨道，开是白色滑块
        off_right = off_img.pixelColor(right, y)
        on_right = on_img.pixelColor(right, y)
        assert off_right != on_right
        assert off_left.lightness() > off_right.lightness()
        assert on_right.lightness() > on_left.lightness()
        assert on_right.lightness() > off_right.lightness(), (on_right.name(), off_right.name())
    finally:
        host.close()
        host.deleteLater()


@pytest.mark.parametrize("checked", [False, True])
def test_knob_and_track_have_concentric_corners(qapp, checked):
    """沿直边法线和 45° 对角线测量实际间隙，两者都应为 2 个逻辑像素。"""
    switch = ToggleSwitch()
    try:
        switch.resize(switch.sizeHint())
        switch.setChecked(checked)
        # 放大渲染，避免抗锯齿掩盖圆角不贴合时约 0.83 px 的差异。
        scale = 12
        image = QImage(switch.size() * scale, QImage.Format.Format_ARGB32_Premultiplied)
        image.setDevicePixelRatio(scale)
        image.fill(Qt.GlobalColor.transparent)
        switch.render(image, renderFlags=QWidget.RenderFlag.DrawChildren)

        def pixel(x, y):
            # 滑块靠右时从右上角量起，靠左时从左上角量起。
            return image.pixelColor(image.width() - 1 - x if checked else x, y)

        mid = image.height() // 2
        knob = pixel(mid, mid)
        track = pixel(image.width() // 2, mid)
        assert track != knob
        horizontal = [pixel(i, mid) for i in range(image.width())]
        vertical = [pixel(mid, i) for i in range(image.height())]
        assert horizontal.count(knob) == vertical.count(knob) == 16 * scale
        assert horizontal.index(knob) == vertical.index(knob) == 2 * scale

        diagonal = [pixel(i, i) for i in range(mid)]
        outer = diagonal.index(track)
        inner = diagonal.index(knob)
        # 半径 6 和 4 的同心圆弧。沿对角线的每一步长为 √2 个物理像素。
        tolerance = 2 / scale
        assert outer * sqrt(2) / scale == pytest.approx(6 * (sqrt(2) - 1), abs=tolerance)
        assert (inner - outer) * sqrt(2) / scale == pytest.approx(2, abs=tolerance)
    finally:
        switch.deleteLater()
