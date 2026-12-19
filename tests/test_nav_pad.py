# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""Android 浮动方向键（NavPad）：创建条件、置灰规则、直连动作、定位。

对应需求方的三条决策：**B**（Viewer 右下角浮动）+ **①**（直接调用动作方法，
不伪造按键）+ **置灰**（到边界/未打开任务时禁用，不做长按连发）。

桌面端必须**完全不创建**该控件 —— 这是"桌面零改动"的可验证形式。
"""

from __future__ import annotations

import shutil
import time
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication, QWidget

from mangaproof.config.settings import SettingsManager
from mangaproof.review.session import TaskSession
from mangaproof.review.state import FileRecord, TaskState
from mangaproof.ui.main_window import MainWindow
from mangaproof.ui.nav_pad import MARGIN_DP, NavPad
from mangaproof.utils.platform import PlatformFacts, use_platform

DATA_DIR = Path(__file__).parent / "data" / "chapter01"

app = QApplication.instance() or QApplication([])


@pytest.fixture()
def window(tmp_path):
    w = MainWindow(SettingsManager(tmp_path / "settings.json"))
    yield w
    w.close()
    app.processEvents()


@pytest.fixture()
def android():
    with use_platform(PlatformFacts("android", "arm64")):
        yield


def _wait(predicate, timeout_s: float = 30.0) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        app.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("等待超时")


def _open_task(window: MainWindow, tmp_path: Path) -> None:
    folder = tmp_path / "chapter"
    folder.mkdir(exist_ok=True)
    for psd in sorted(DATA_DIR.glob("*.psd"))[:2]:
        shutil.copy2(psd, folder / psd.name)
    window.open_folder(folder)
    _wait(lambda: window.task is not None and window.position.file != "")


# --------------------------------------------------------------------- 创建条件

def test_desktop_does_not_create_nav_pad(window):
    """桌面端不得创建该控件（布局零改动的可验证形式）。"""
    assert window.nav_pad is None


def test_android_creates_four_buttons(android, window):
    pad = window.nav_pad
    assert pad is not None
    for btn in (pad.btn_up, pad.btn_down, pad.btn_left, pad.btn_right):
        assert btn.text() in ("▲", "▼", "◀", "▶")
        assert btn.focusPolicy().name == "NoFocus"      # 点击不抢焦点
    assert pad.parent() is window.viewer                # 浮动在画布上


def test_hidden_until_task_opened(android, window):
    """未打开任务：四个禁用且整体隐藏（空画布上不该出现一组不能用的按钮）。"""
    pad = window.nav_pad
    assert pad is not None
    # 用 isHidden() 而不是 isVisible()：无头测试里父窗口从未 show()，
    # 子控件的 isVisible() 恒为 False，判不出"我们主动隐藏了它"。
    assert pad.isHidden()
    assert not any(b.isEnabled() for b in (pad.btn_up, pad.btn_down, pad.btn_left, pad.btn_right))


# --------------------------------------------------------------------- 置灰规则

@pytest.mark.parametrize("connected", [(), ("prev_file", "next_layer"), ("next_file", "prev_layer")])
def test_refresh_never_enables_buttons_without_commands(tmp_path, connected):
    """即使当前位置可以向四个方向移动，也只能启用已接通命令的按钮。"""
    viewer = QWidget()
    calls = []
    callbacks = {key: lambda _checked=False, k=key: calls.append(k) for key in connected}
    pad = NavPad(viewer, callbacks or None)
    buttons = {
        "prev_file": pad.btn_up, "next_file": pad.btn_down,
        "prev_layer": pad.btn_left, "next_layer": pad.btn_right,
    }
    session = TaskSession()
    pad.refresh(session)
    assert not any(button.isEnabled() for button in buttons.values())
    pages = {name: ["1", "2", "3"] for name in ("a.psd", "b.psd", "c.psd")}
    task = TaskState(task_type="folder", files=[FileRecord(name, name, 1) for name in pages])
    session.bind(task, tmp_path, pages, pages)
    assert session.select(session.file_target("b.psd"))
    assert session.select(session.layer_at(1))
    pad.refresh(session)
    for key, button in buttons.items():
        assert button.isEnabled() == (key in connected)
        button.click()
    assert calls == list(connected)


def test_edge_states_after_open(android, window, tmp_path):
    """第一个 PSD 的第一个图层：▲ 与 ◀ 必须置灰；内容存在时 ▼/▶ 可用。"""
    _open_task(window, tmp_path)
    pad = window.nav_pad
    assert not pad.isHidden()
    assert not pad.btn_up.isEnabled()          # 已在第一个 PSD
    assert not pad.btn_left.isEnabled()        # 已在第一个图层
    assert pad.btn_down.isEnabled()            # 后面还有 PSD
    assert pad.btn_right.isEnabled()           # 后面还有图层


def test_buttons_track_position(android, window, tmp_path):
    """走到末尾：▼ 与 ▶ 也置灰（置灰而不是"点了没反应"）。"""
    _open_task(window, tmp_path)
    pad = window.nav_pad
    window.next_psd()
    # 翻页异步完成，等待按钮状态一并刷新。
    _wait(lambda: window.position.file != "001.psd" and not pad.btn_down.isEnabled())
    assert not pad.btn_down.isEnabled()        # 只有 2 个 PSD，已在最后一个
    assert pad.btn_up.isEnabled()
    while pad.btn_right.isEnabled():           # 一直往右直到最后一个图层
        window.next_layer()
        app.processEvents()
    assert not pad.btn_right.isEnabled()
    assert pad.btn_left.isEnabled()


def test_disabled_after_close_task(android, window, tmp_path):
    _open_task(window, tmp_path)
    window.close_task()
    app.processEvents()
    pad = window.nav_pad
    assert pad.isHidden()
    assert not any(b.isEnabled() for b in (pad.btn_up, pad.btn_down, pad.btn_left, pad.btn_right))


# --------------------------------------------------------------------- 直连动作（①）

def test_buttons_are_wired_to_the_four_actions(android, tmp_path):
    """直接点击并同步确认调用的公开命令，不依赖内部回调表或键盘事件。"""
    calls = []

    class Window(MainWindow):
        def prev_psd(self):
            calls.append("prev_psd")

        def next_psd(self):
            calls.append("next_psd")

        def prev_layer(self):
            calls.append("prev_layer")

        def next_layer(self):
            calls.append("next_layer")

    win = Window(SettingsManager(tmp_path / "settings.json"))
    try:
        _open_task(win, tmp_path)
        pad = win.nav_pad
        pad.set_enabled_state(
            can_prev_file=True, can_next_file=True, can_prev_layer=True, can_next_layer=True,
        )
        for button in (pad.btn_up, pad.btn_down, pad.btn_left, pad.btn_right):
            button.click()
        assert calls == ["prev_psd", "next_psd", "prev_layer", "next_layer"]
    finally:
        assert win.close()
        win.deleteLater()
        app.processEvents()


def test_click_actually_navigates(android, window, tmp_path):
    """真实点击要真的产生导航效果（不只是调了个桩）。"""
    _open_task(window, tmp_path)
    pad = window.nav_pad
    first = window.position.file
    pad.btn_down.click()
    _wait(lambda: window.position.file != first)
    assert window.position.file != first


# --------------------------------------------------------------------- 定位

def test_pad_kept_inside_bottom_right(android, window, tmp_path):
    """贴在画布右下角，且随画布尺寸变化重新定位。"""
    _open_task(window, tmp_path)
    pad = window.nav_pad
    window.show()
    app.processEvents()
    viewer = window.viewer
    initial = viewer.size()
    window.resize(window.width() + 200, window.height() + 100)
    app.processEvents()
    assert viewer.size() != initial
    assert pad.x() + pad.width() + MARGIN_DP == viewer.width()
    assert pad.y() + pad.height() + MARGIN_DP == viewer.height()
    assert pad.x() + pad.width() <= viewer.width()
    assert pad.y() + pad.height() <= viewer.height()
    assert pad.x() > viewer.width() / 2          # 右半边
    assert pad.y() > viewer.height() / 2         # 下半边
