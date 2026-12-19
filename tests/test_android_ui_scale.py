# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""Android 专有界面缩放 +「找回 文件/设置/关于」的测试。

覆盖：
- **桌面端永远不缩放**（这是本文件最重要的守门测试）：即使 settings.json 里写着
  0.5、即使环境里注入 ANDROID_ROOT，resolve/apply 也必须返回 1.0 且不写
  QT_SCALE_FACTOR —— 记录"为什么不能复用 utils/shutdown.is_android()"；
- Android：默认 75%、设置值覆盖、非法/越界回默认、档位对齐 5%；
- 环境里已有 QT_SCALE_FACTOR 时绝不被覆盖（setdefault 语义）；
- 设置页「界面缩放」仅 Android 出现，21 档 50%…150%，apply_to 能写回；
- 菜单栏属性（AA_DontUseNativeMenuBar）仅 Android 设置；
- 主窗口的文件、监制数据同步、设置、关于四个菜单及其动作确实存在；
- 顶栏末项叫「关于」且**不带 `&`**（2026-09-25 起解除 Alt+H 助记符，且不设新绑定）。

运行：QT_QPA_PLATFORM=offscreen uv run python -m pytest tests/test_android_ui_scale.py -v
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(0, str(Path(__file__).parent.parent))

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication

import mangaproof.ui.settings_dialog as sd_mod
from mangaproof.config.settings import (
    ANDROID_DEFAULT_UI_SCALE,
    ANDROID_LARGE_UI_SCALE,
    ANDROID_PHONE_UI_SCALE,
    ANDROID_SW_DP_ENV,
    DEFAULT_UI_SCALE,
    Settings,
    SettingsManager,
    android_device_class,
    android_sw_dp,
    apply_startup_ui_scale,
    clamp_ui_scale,
    default_ui_scale,
    effective_ui_scale,
    reconcile_android_ui_scale,
    resolve_ui_scale,
    ui_scale_choices,
    use_ui_scale,
)
from mangaproof.utils.platform import PlatformFacts, is_android_strict, use_platform

ANDROID = PlatformFacts("android", "arm64")
DESKTOP = PlatformFacts("linux", "x86_64", android_root=True)


@pytest.fixture()
def android():
    with use_platform(ANDROID):
        yield


@pytest.fixture()
def desktop():
    with use_platform(DESKTOP):
        yield


@pytest.fixture(autouse=True)
def _clear_scale_environment(monkeypatch):
    """由用例显式提供设备形态及已有的 Qt 缩放值。"""
    monkeypatch.delenv("QT_SCALE_FACTOR", raising=False)
    monkeypatch.delenv(ANDROID_SW_DP_ENV, raising=False)


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def _screen(monkeypatch, width, height):
    screen = SimpleNamespace(geometry=lambda: QRect(0, 0, width, height))
    monkeypatch.setattr(QGuiApplication, "primaryScreen", staticmethod(lambda: screen))


def _write_raw(tmp_path: Path, payload: dict) -> Path:
    path = tmp_path / "settings.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


# ---------------------------------------------------------------- 桌面端守门


def test_is_android_strict_is_env_proof(monkeypatch):
    """严格判定不看环境变量：桌面 Linux 上注入 ANDROID_* 也必须为 False。"""
    if is_android_strict():          # 真机/模拟器上跳过
        pytest.skip("当前运行在 Android 上")
    monkeypatch.setenv("ANDROID_ROOT", "/system")
    monkeypatch.setenv("ANDROID_DATA", "/data")
    monkeypatch.setenv("ANDROID_ASSETS", "/system/app")
    assert is_android_strict() is False


def test_legacy_is_android_would_be_fooled(monkeypatch):
    """反例记录：旧判定会被 ANDROID_ROOT 骗到，所以缩放不能复用它。"""
    from mangaproof.utils.shutdown import is_android

    if is_android_strict():
        pytest.skip("当前运行在 Android 上")
    monkeypatch.setenv("ANDROID_ROOT", "/system")
    assert is_android() is True            # 旧判定：误判
    assert is_android_strict() is False    # 新判定：不受影响


def test_desktop_never_scales(desktop, monkeypatch, tmp_path):
    """桌面端：文件里写着 0.5 + 环境里有 ANDROID_ROOT → 仍然 1.0，且不写环境变量。"""
    monkeypatch.setenv("ANDROID_ROOT", "/system")
    _write_raw(tmp_path, {"ui_scale": 0.5})

    assert resolve_ui_scale(tmp_path) == DEFAULT_UI_SCALE
    with use_ui_scale(tmp_path) as scale:
        assert scale == DEFAULT_UI_SCALE
        assert "QT_SCALE_FACTOR" not in os.environ
        assert effective_ui_scale() == DEFAULT_UI_SCALE


def test_effective_scale_defaults_to_one_without_apply():
    assert effective_ui_scale() == DEFAULT_UI_SCALE


# ---------------------------------------------------------------- Android 路径


def test_android_default_when_no_settings(android, monkeypatch, tmp_path):
    """无 ui_scale 键时按设备形态给默认值；这里给平板/折叠屏口径（≥600 dp）。"""
    monkeypatch.setenv(ANDROID_SW_DP_ENV, "1097")          # 平板/折叠屏内屏口径
    assert resolve_ui_scale(tmp_path) == ANDROID_DEFAULT_UI_SCALE


def test_android_uses_stored_value_and_writes_env(android, tmp_path):
    _write_raw(tmp_path, {"ui_scale": 0.9})

    assert resolve_ui_scale(tmp_path) == 0.9
    with use_ui_scale(tmp_path) as scale:
        assert scale == apply_startup_ui_scale(tmp_path) == 0.9
        assert os.environ["QT_SCALE_FACTOR"] == "0.9"
        assert effective_ui_scale() == 0.9
    assert "QT_SCALE_FACTOR" not in os.environ
    assert effective_ui_scale() == DEFAULT_UI_SCALE


@pytest.mark.parametrize("bad", ["abc", None, 0.1, 3.0, -1, float("nan")])
def test_android_invalid_value_falls_back(android, monkeypatch, tmp_path, bad):
    monkeypatch.setenv(ANDROID_SW_DP_ENV, "1097")
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"ui_scale": bad}), encoding="utf-8")
    assert resolve_ui_scale(tmp_path) == ANDROID_DEFAULT_UI_SCALE


# ------------------------------------------------- 设备形态分支（手机 vs 大屏）


def test_android_sw_dp_from_env(android, qapp, monkeypatch):
    _screen(monkeypatch, 800, 1200)
    monkeypatch.setenv(ANDROID_SW_DP_ENV, "393")
    assert android_sw_dp() == 393
    assert default_ui_scale() == ANDROID_PHONE_UI_SCALE


@pytest.mark.parametrize("raw", ["", "abc", "0", "50", "99999", "-3"])
def test_android_sw_dp_ignores_unreasonable_env(android, qapp, monkeypatch, raw):
    """环境变量不合理时忽略它（改用 QScreen 兜底），不参与分类。"""
    monkeypatch.setenv(ANDROID_SW_DP_ENV, raw)
    monkeypatch.setattr(QGuiApplication, "primaryScreen", staticmethod(lambda: None))
    assert android_sw_dp() is None
    assert android_device_class() == "unknown"
    assert default_ui_scale() == ANDROID_LARGE_UI_SCALE
    _screen(monkeypatch, 852, 393)
    assert android_sw_dp() == 393
    assert default_ui_scale() == ANDROID_PHONE_UI_SCALE


@pytest.mark.parametrize(
    "sw_dp,expected_class,expected_scale",
    [
        (393, "phone", ANDROID_PHONE_UI_SCALE),      # 主流手机（1080x2400@440）
        (360, "phone", ANDROID_PHONE_UI_SCALE),      # 小屏手机
        (599, "phone", ANDROID_PHONE_UI_SCALE),      # 分界之下
        (600, "large", ANDROID_LARGE_UI_SCALE),      # 分界（Android sw600dp）
        (617, "large", ANDROID_LARGE_UI_SCALE),      # 1920x1080@280 平板模拟器
        (690, "large", ANDROID_LARGE_UI_SCALE),      # 折叠屏内屏（Fold 类）
        (800, "large", ANDROID_LARGE_UI_SCALE),      # 10 寸平板
    ],
)
def test_android_device_class_branch(android, monkeypatch, sw_dp, expected_class, expected_scale):
    monkeypatch.setenv(ANDROID_SW_DP_ENV, str(sw_dp))
    assert android_sw_dp() == sw_dp
    assert android_device_class() == expected_class
    assert default_ui_scale() == expected_scale


def test_android_phone_default_flows_into_startup(android, monkeypatch, tmp_path):
    """手机（393 dp）首次启动就用 0.55（不是先 0.75 再重启）。"""
    monkeypatch.setenv(ANDROID_SW_DP_ENV, "393")
    with use_ui_scale(tmp_path) as scale:
        assert scale == ANDROID_PHONE_UI_SCALE
        assert os.environ["QT_SCALE_FACTOR"] == "0.55"


@pytest.mark.parametrize("width,height,device,scale", [
    (393, 852, "phone", ANDROID_PHONE_UI_SCALE),
    (852, 393, "phone", ANDROID_PHONE_UI_SCALE),
    (1024, 600, "large", ANDROID_LARGE_UI_SCALE),
])
def test_android_class_from_screen_fallback(android, qapp, monkeypatch, width, height, device, scale):
    """环境变量缺失时用 QScreen 兜底（此时 QApplication 已存在）。"""
    _screen(monkeypatch, width, height)
    assert android_sw_dp() == min(width, height)
    assert android_device_class() == device
    assert default_ui_scale() == scale


def test_android_unknown_device_when_screen_unavailable(android, qapp, monkeypatch):
    def unavailable():
        raise RuntimeError("screen unavailable")

    monkeypatch.setattr(QGuiApplication, "primaryScreen", staticmethod(unavailable))
    assert android_sw_dp() is None
    assert android_device_class() == "unknown"
    assert default_ui_scale() == ANDROID_LARGE_UI_SCALE


def test_explicit_setting_beats_device_default(android, monkeypatch, tmp_path):
    """用户明确设过 ui_scale 时，设备形态默认值不参与。"""
    monkeypatch.setenv(ANDROID_SW_DP_ENV, "393")           # 手机
    _write_raw(tmp_path, {"ui_scale": 1.0})
    assert resolve_ui_scale(tmp_path) == 1.0


def test_reconcile_writes_device_default_only_when_unset(android, qapp, monkeypatch, tmp_path):
    """兜底自愈：机型信息缺失时按 QScreen 判定并写回设置；已有设置则不覆盖。"""
    path = _write_raw(tmp_path, {})
    _screen(monkeypatch, 852, 393)
    # 同一块屏幕在 QApplication 创建前不可用，就绪后才能读到短边。
    monkeypatch.setattr(QGuiApplication, "instance", staticmethod(lambda: None))
    with use_ui_scale(tmp_path):
        assert effective_ui_scale() == ANDROID_LARGE_UI_SCALE
        monkeypatch.setattr(QGuiApplication, "instance", staticmethod(lambda: qapp))
        assert android_sw_dp() == 393
        manager = SettingsManager(path)
        assert reconcile_android_ui_scale(manager) == ANDROID_PHONE_UI_SCALE
        assert json.loads(path.read_text(encoding="utf-8"))["ui_scale"] == 0.55
        assert reconcile_android_ui_scale(manager) is None


def test_reconcile_noop_when_scale_already_matches(monkeypatch, tmp_path):
    path = _write_raw(tmp_path, {})
    monkeypatch.setenv(ANDROID_SW_DP_ENV, "800")
    with use_platform(ANDROID), use_ui_scale(tmp_path):
        assert effective_ui_scale() == ANDROID_LARGE_UI_SCALE
        assert reconcile_android_ui_scale(SettingsManager(path)) is None
        assert json.loads(path.read_text(encoding="utf-8")) == {}


def test_reconcile_disabled_on_desktop(desktop, tmp_path):
    manager = SettingsManager(tmp_path / "settings.json")
    assert reconcile_android_ui_scale(manager) is None


def test_reconcile_respects_explicit_setting_in_other_directory(monkeypatch, tmp_path):
    from mangaproof.config.paths import PathContext, use_paths

    monkeypatch.setenv(ANDROID_SW_DP_ENV, "393")
    path = _write_raw(tmp_path, {"ui_scale": 0.85})
    other = PathContext(tmp_path / "other", tmp_path / "python")
    with use_platform(ANDROID), use_paths(other):
        manager = SettingsManager(path)
        assert reconcile_android_ui_scale(manager) is None
        assert manager.settings.ui_scale == 0.85
        assert json.loads(path.read_text(encoding="utf-8")) == {"ui_scale": 0.85}


def test_existing_env_value_is_never_overwritten(android, monkeypatch, tmp_path):
    """setdefault 语义：用户/系统已设的 QT_SCALE_FACTOR 不被我们覆盖。"""
    monkeypatch.setenv("QT_SCALE_FACTOR", "1.5")
    _write_raw(tmp_path, {"ui_scale": 0.75})

    with use_ui_scale(tmp_path) as scale:
        assert scale == effective_ui_scale() == 1.5
        assert os.environ["QT_SCALE_FACTOR"] == "1.5"
    assert os.environ["QT_SCALE_FACTOR"] == "1.5"


def test_nested_startup_failure_restores_outer_scale(tmp_path):
    _write_raw(tmp_path, {"ui_scale": 0.85})
    with use_platform(ANDROID), use_ui_scale(tmp_path):
        with pytest.raises(RuntimeError, match="startup"):
            with use_platform(PlatformFacts("linux", "x86_64")), use_ui_scale(tmp_path):
                assert "QT_SCALE_FACTOR" not in os.environ
                assert effective_ui_scale() == DEFAULT_UI_SCALE
                raise RuntimeError("startup")
        assert os.environ["QT_SCALE_FACTOR"] == "0.85"
        assert effective_ui_scale() == 0.85
    assert "QT_SCALE_FACTOR" not in os.environ


def test_scale_changed_by_host_during_startup_is_preserved(tmp_path):
    _write_raw(tmp_path, {"ui_scale": 0.85})
    try:
        with use_platform(ANDROID), use_ui_scale(tmp_path):
            os.environ["QT_SCALE_FACTOR"] = "1.1"
            assert effective_ui_scale() == 0.85
        assert os.environ["QT_SCALE_FACTOR"] == "1.1"
    finally:
        os.environ.pop("QT_SCALE_FACTOR", None)


def test_ui_scale_choices_are_50_to_150_by_5():
    choices = ui_scale_choices()
    assert len(choices) == 21
    assert choices[0] == 0.5
    assert choices[-1] == 1.5
    assert choices[5] == 0.75          # Android 默认档位在表内
    assert choices[10] == 1.0
    assert all(abs(b - a - 0.05) < 1e-9 for a, b in zip(choices, choices[1:]))


def test_clamp_aligns_to_step_and_rejects_out_of_range():
    assert clamp_ui_scale(0.83) == 0.85
    assert clamp_ui_scale("0.80") == 0.8
    assert clamp_ui_scale(1.0) == 1.0
    assert clamp_ui_scale(0.0) == DEFAULT_UI_SCALE
    assert clamp_ui_scale("abc") == DEFAULT_UI_SCALE


# ---------------------------------------------------------------- 设置持久化


def test_ui_scale_round_trip(desktop, tmp_path):
    path = tmp_path / "settings.json"

    manager = SettingsManager(path)
    assert manager.settings.ui_scale == DEFAULT_UI_SCALE
    manager.settings.ui_scale = 0.8
    manager.save()

    assert json.loads(path.read_text(encoding="utf-8"))["ui_scale"] == 0.8
    assert SettingsManager(path).settings.ui_scale == 0.8


def test_missing_key_uses_platform_default(monkeypatch, tmp_path):
    """有配置文件但没有 ui_scale 键：内存值 = 平台默认（设置页显示即实际生效值）。"""
    _write_raw(tmp_path, {"layer_display_ratio": 0.6})
    path = tmp_path / "settings.json"

    with use_platform(ANDROID):
        monkeypatch.setenv(ANDROID_SW_DP_ENV, "1097")          # 平板/折叠屏口径
        assert SettingsManager(path).settings.ui_scale == ANDROID_DEFAULT_UI_SCALE
        monkeypatch.setenv(ANDROID_SW_DP_ENV, "393")           # 手机口径
        assert SettingsManager(path).settings.ui_scale == ANDROID_PHONE_UI_SCALE

    with use_platform(DESKTOP):
        assert SettingsManager(path).settings.ui_scale == DEFAULT_UI_SCALE


def test_no_settings_file_uses_platform_default(android, monkeypatch, tmp_path):
    path = tmp_path / "settings.json"      # 不创建文件
    monkeypatch.setenv(ANDROID_SW_DP_ENV, "1097")
    assert SettingsManager(path).settings.ui_scale == ANDROID_DEFAULT_UI_SCALE


# ---------------------------------------------------------------- 设置对话框


def test_settings_dialog_hides_ui_scale_on_desktop(desktop, qapp):
    dialog = sd_mod.SettingsDialog(Settings())
    try:
        assert dialog.pages["display"].ui_scale_combo is None
    finally:
        dialog.deleteLater()


def test_settings_dialog_shows_choices_and_writes_back_on_android(android, monkeypatch, qapp):
    monkeypatch.setenv(ANDROID_SW_DP_ENV, "1097")          # 平板口径 → 默认 75%
    settings = Settings()
    settings.ui_scale = ANDROID_DEFAULT_UI_SCALE

    dialog = sd_mod.SettingsDialog(settings)
    try:
        combo = dialog.pages["display"].ui_scale_combo
        assert combo is not None
        assert combo.count() == 21
        assert combo.currentData() == ANDROID_DEFAULT_UI_SCALE

        combo.setCurrentIndex(combo.findData(1.25))
        out = Settings()
        dialog.apply_to(out)
        assert out.ui_scale == 1.25

        # 恢复默认 → 平台默认（平板 75%），而不是硬编码 1.0
        dialog.reset_btn.click()
        assert combo.currentData() == ANDROID_DEFAULT_UI_SCALE

        # 手机口径下恢复默认 → 55%
        monkeypatch.setenv(ANDROID_SW_DP_ENV, "393")
        dialog.reset_btn.click()
        assert combo.currentData() == ANDROID_PHONE_UI_SCALE
    finally:
        dialog.deleteLater()


def test_restart_prompt_uses_window_startup_scale(monkeypatch, qapp, tmp_path):
    """后续设置对话框使用创建窗口时的显示比例，改回原值时不询问。"""
    from PySide6.QtWidgets import QMessageBox

    from mangaproof.ui.main_window import MainWindow

    notices = []
    chosen = iter([0.9, 0.75])

    def accept_scale(dialog):
        combo = dialog.pages["display"].ui_scale_combo
        combo.setCurrentIndex(combo.findData(next(chosen)))
        dialog.accept()
        return dialog.result()

    monkeypatch.setattr(sd_mod.SettingsDialog, "exec", accept_scale)
    monkeypatch.setattr(QMessageBox, "information", lambda _, title, text: notices.append((title, text)))
    path = _write_raw(tmp_path, {"ui_scale": 0.75})
    with use_platform(ANDROID):
        with use_ui_scale(tmp_path):
            window = MainWindow(SettingsManager(path))
        try:
            assert effective_ui_scale() == DEFAULT_UI_SCALE
            window.open_settings_dialog()
            assert json.loads(path.read_text(encoding="utf-8"))["ui_scale"] == 0.9
            assert len(notices) == 1
            title, text = notices[0]
            assert title == "界面缩放"
            assert "75%" in text and "90%" in text and "重启应用" in text
            window.open_settings_dialog()
            assert len(notices) == 1
        finally:
            window.close()


# ---------------------------------------------------------------- 菜单栏


def test_menu_bar_attribute_only_on_android(monkeypatch, qapp):
    """AA_DontUseNativeMenuBar 只在 Android 设置；桌面一律不碰。"""
    import mangaproof.main as main_mod
    calls: list = []
    monkeypatch.setattr(QApplication, "setAttribute", staticmethod(calls.append))
    with use_platform(DESKTOP):
        assert main_mod.configure_android_menu_bar() is False
    assert calls == []

    with use_platform(ANDROID):
        assert main_mod.configure_android_menu_bar() is True
    assert calls == [Qt.ApplicationAttribute.AA_DontUseNativeMenuBar]


def test_main_window_has_file_settings_about_menus(qapp, tmp_path):
    """文件/监制数据同步/设置/关于 四个菜单及其动作必须存在。

    Android 上可见性靠 ``AA_DontUseNativeMenuBar``；顺序也钉住——「监制数据同步」
    必须在文件右边、设置左边（1.2.0 需求 §3.1）。
    """
    from mangaproof.ui.main_window import MainWindow

    manager = SettingsManager(tmp_path / "settings.json")
    manager.save()
    window = MainWindow(manager)
    try:
        menubar = window.menuBar()
        titles = [a.text() for a in menubar.actions()]
        assert titles == ["文件(&F)", "监制数据同步", "设置(&S)", "关于"]
        assert "&" not in titles[1], \
            "「监制数据同步」不设助记符/快捷键（2026-10-20：非高频场景且与 Alt+T 冲突）"
        assert "&" not in titles[3], \
            "「关于」不许带助记符（2026-09-25：解除 Alt+H 且不设新绑定）"

        file_menu = menubar.actions()[0].menu()
        file_actions = [a.text() for a in file_menu.actions()]
        assert "最近打开" in file_actions
        assert "退出" in file_actions

        sync_menu = menubar.actions()[1].menu()
        assert [a.text() for a in sync_menu.actions()] == ["同步到 Poprako…"]
        # 子项**永远可点**（2026-10-20：没任务也要能登录 / 设代理）
        assert window.action_sync_poprako.isEnabled() is True

        settings_menu = menubar.actions()[2].menu()
        assert [a.text() for a in settings_menu.actions()] == ["设置…"]

        # 改名只动菜单标题：下辖四个动作一个不少、文案不变（功能不受影响）
        about_menu = menubar.actions()[3].menu()
        assert [a.text() for a in about_menu.actions()] == [
            "关于 MangaProof", "检查更新…", "许可证…", "第三方许可…",
        ]
    finally:
        window.close()


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
