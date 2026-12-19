# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""通过 settings.json 验证设置迁移、分域解码及保存格式。"""

import json
from dataclasses import fields, replace
from pathlib import Path

import pytest

from mangaproof.config.settings import (
    ANDROID_SW_DP_ENV,
    DEFAULT_KEYBINDINGS,
    PoprakoSettings,
    Settings,
    SettingsManager,
    UpdateSettings,
    reconcile_android_memory_policy,
    reconcile_android_ui_scale,
    use_ui_scale,
)
from mangaproof.utils.platform import PlatformFacts, use_platform


@pytest.fixture(autouse=True)
def desktop():
    with use_platform(PlatformFacts("linux", "x86_64")):
        yield


@pytest.mark.parametrize("value", [
    True, False, "false", "true", "", 0, 1, 0.5, None, [], [1], {}, {"a": 1},
])
def test_only_json_booleans_override_each_flag(tmp_path, value):
    # 覆盖默认开、默认关和嵌套字段，新增布尔字段也遵守同一契约。
    def overrides(model):
        return {f.name: value for f in fields(model) if isinstance(f.default, bool)}

    defaults = Settings()
    flags = overrides(defaults)
    nested = overrides(defaults.poprako)
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({**flags, "poprako": nested}), encoding="utf-8")

    manager = SettingsManager(path)
    manager.save()
    saved = json.loads(path.read_text(encoding="utf-8"))
    for keys, original, decoded, encoded in (
        (flags, defaults, manager.settings, saved),
        (nested, defaults.poprako, manager.settings.poprako, saved["poprako"]),
    ):
        for name in keys:
            expected = value if isinstance(value, bool) else getattr(original, name)
            assert getattr(decoded, name) is expected, name
            assert encoded[name] is expected, name


def test_nondefault_settings_roundtrip_preserves_wire_format(tmp_path):
    path = tmp_path / "settings.json"
    payload = {
        "settings_version": 1,
        "layer_display_ratio": 1.23, "bg_ratio_enabled": True,
        "bg_display_ratio": 0.4, "bg_copy_display_ratio": 0.3,
        "compare_form": "split", "compare_mode": "manual", "compare_speed_hz": 7,
        "wheel_mode": "zoom", "issue_scope": "layer", "show_layer_outline": False,
        "auto_locate": False, "layer_outline_width": 5.0, "position_mode": "fast",
        "continuous_annotation": True, "recursive_scan": True,
        "experimental_mismatch_recovery": True,
        "generate_pdf_on_complete": False, "report_name": "第一册",
        "report_image_format": "jpeg", "report_jpeg_quality": 95,
        "report_hide_clean_files": False, "report_show_options": False,
        "hide_console": False, "keybindings": {**DEFAULT_KEYBINDINGS, "prev_psd": "F8"},
        "issue_scheme": "自定义", "memory_policy": "relaxed", "ui_scale": 0.85,
        "update": {
            "branch": "beta", "channel": "github", "proxy": "http://example.test",
            "speed_limit": 20, "mirrorchyan_cdk": "cdk", "github_token": "test",
        },
        "poprako": {
            "base_url": "https://example.test", "proxy": "socks5://example.test",
            "token": "test", "user_id": "123", "qid": "456", "nickname": "测试",
            "keep_signed_in": False, "preserve_unmapped": False, "rank_comics": False,
        },
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    manager = SettingsManager(path)
    assert manager.settings.update.cdk == "cdk"
    manager.save()
    assert json.loads(path.read_text(encoding="utf-8")) == payload
    assert SettingsManager(path).settings == manager.settings


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
@pytest.mark.parametrize("header", [{}, {"settings_version": 0}, {"settings_version": 1}])
def test_legacy_fields_migrate_before_shortcut_validation(tmp_path, header, encoding):
    path = tmp_path / "settings.json"
    recent = [f"page-{i}" for i in range(12)]
    payload = {
        **header, "custom_comment_key": " 2 ", "keybindings": {"next_psd": " F8 "},
        "recent_paths": [None, "", "  ", 2, *recent], "issue_types": [{"key": "F7"}],
        "issue_types_version": 1,
    }
    path.write_text(json.dumps(payload), encoding=encoding)
    manager = SettingsManager(path)
    assert manager.settings.binding("custom_comment") == DEFAULT_KEYBINDINGS["custom_comment"]
    assert manager.settings.binding("next_psd") == "F8"
    assert manager.legacy_recent_paths == recent[:10]
    assert json.loads(path.read_text(encoding=encoding)) == payload
    assert manager.save()
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved.keys().isdisjoint({
        "custom_comment_key", "recent_paths", "issue_types", "issue_types_version",
    })
    assert SettingsManager(path).legacy_recent_paths == []


@pytest.mark.parametrize("bindings, expected", [
    ({}, "F8"), ({"custom_comment": " F9 "}, "F9"),
    ({"custom_comment": ""}, "Ctrl+Return"), (None, "Ctrl+Return"),
])
def test_legacy_comment_key_only_fills_absent_binding(tmp_path, bindings, expected):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({
        "keybindings": bindings, "custom_comment_key": " F8 ",
    }), encoding="utf-8")
    assert SettingsManager(path).settings.binding("custom_comment") == expected


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
@pytest.mark.parametrize("version", [999, "next", None, [2]])
def test_unknown_version_reads_recognized_keys_without_rewriting(tmp_path, version, encoding):
    path = tmp_path / "settings.json"
    payload = {"settings_version": version, "wheel_mode": "zoom", "future": {"v": 42}}
    original = json.dumps(payload).encode(encoding)
    path.write_bytes(original)
    manager = SettingsManager(path)
    assert manager.settings.wheel_mode == "zoom"
    assert path.read_bytes() == original
    assert manager.save() is False
    assert "版本" in manager.last_save_error
    assert path.read_bytes() == original


@pytest.mark.parametrize("original", [
    pytest.param(b"", id="empty"),
    pytest.param(b'{"settings_version": 9, "token": "private"', id="truncated"),
    pytest.param(b'{"settings_version": 9, "future": "\xff"}', id="invalid-utf8"),
    pytest.param(b'[{"settings_version": 9}]', id="non-object"),
    pytest.param(b'{"settings_version": 9, "settings_version": 1}', id="ambiguous-version"),
    pytest.param(
        b'{"settings_version": 9, "items":' + b"[" * 10000 + b"]" * 10000 + b"}",
        id="deeply-nested",
    ),
])
def test_unreadable_settings_keep_original_and_allow_retry(tmp_path, original):
    path = tmp_path / "settings.json"
    path.write_bytes(original)
    manager = SettingsManager(path)
    assert not manager.is_first_use
    assert manager.settings == Settings()
    draft = replace(manager.settings, wheel_mode="zoom")
    assert manager.save(draft) is False
    assert "原文件" in manager.last_save_error and "private" not in manager.last_save_error
    assert path.read_bytes() == original
    assert manager.settings.wheel_mode == "pan"

    path.write_bytes(b'{"settings_version": 1}')
    assert manager.save(draft)
    assert not manager.last_save_error
    assert SettingsManager(path).settings.wheel_mode == "zoom"


def test_save_rechecks_version_if_file_changed_after_startup(tmp_path):
    path = tmp_path / "settings.json"
    manager = SettingsManager(path)
    original = b'{"settings_version": 9, "future": {"keep": true}}'
    path.write_bytes(original)
    assert manager.save() is False
    assert path.read_bytes() == original


@pytest.mark.parametrize("failure", ["serialization", "replace"])
def test_save_failure_leaves_no_partial_settings(tmp_path, monkeypatch, failure):
    path = tmp_path / "settings.json"
    original = b'{"wheel_mode":"zoom"}'
    path.write_bytes(original)
    manager = SettingsManager(path)
    live = manager.settings
    draft = replace(live, wheel_mode="pan")
    with monkeypatch.context() as m:
        if failure == "serialization":
            draft.keybindings = {"not_serializable": object()}
        else:
            def read_only(*args):
                raise PermissionError("read only")

            m.setattr(Path, "replace", read_only)
        assert manager.save(draft) is False
        assert manager.last_save_error
        assert manager.settings is live and live.wheel_mode == "zoom"
        assert path.read_bytes() == original
        assert list(tmp_path.iterdir()) == [path]

    draft.keybindings = dict(DEFAULT_KEYBINDINGS)
    assert manager.save(draft) is True
    assert not manager.last_save_error
    assert manager.settings is live and live.wheel_mode == "pan"
    assert SettingsManager(path).settings == live


@pytest.mark.parametrize("version, encoding", [(1, "utf-8"), (99, "utf-8"), (99, "utf-8-sig")])
def test_android_reconciliation_does_not_report_failed_write(
    tmp_path, monkeypatch, caplog, version, encoding,
):
    path = tmp_path / "settings.json"
    original = json.dumps({
        "settings_version": version, "future": [1], "memory_policy": "balanced",
    }).encode(encoding)
    path.write_bytes(original)
    monkeypatch.delenv("QT_SCALE_FACTOR", raising=False)
    monkeypatch.setenv(ANDROID_SW_DP_ENV, "800")
    with use_platform(PlatformFacts("android", "arm64")), use_ui_scale(tmp_path):
        manager = SettingsManager(path)
        monkeypatch.setenv(ANDROID_SW_DP_ENV, "390")
        if version == 1:
            def read_only(*args):
                raise PermissionError("read only")

            monkeypatch.setattr(Path, "replace", read_only)
        assert reconcile_android_ui_scale(manager) is None
        assert manager.settings.ui_scale == 0.75
        assert reconcile_android_memory_policy(manager) is None
        assert manager.settings.memory_policy == "aggressive"
        assert path.read_bytes() == original
        assert manager.last_save_error
        assert "已写入" not in caplog.text and "已写回" not in caplog.text


@pytest.mark.parametrize("content", [None, "{", "[]", "null", "42", '"text"', "{}"])
def test_missing_or_invalid_settings_use_android_defaults(monkeypatch, tmp_path, content):
    monkeypatch.setenv(ANDROID_SW_DP_ENV, "390")
    path = tmp_path / "settings.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    with use_platform(PlatformFacts("android", "arm64")):
        manager = SettingsManager(path)
    assert manager.settings == Settings(
        position_mode="fast", memory_policy="aggressive", ui_scale=0.55,
    )
    assert manager.was_missing is (content is None)
    assert manager.legacy_recent_paths == []
    assert path.exists() is (content is not None)


def test_malformed_fields_do_not_reset_other_domains(tmp_path):
    path = tmp_path / "settings.json"
    content = json.dumps({
        "layer_display_ratio": "1.5", "bg_display_ratio": 10**400,
        "layer_outline_width": 10**400, "compare_speed_hz": float("inf"),
        "issue_scheme": [], "compare_mode": {}, "report_jpeg_quality": float("inf"),
        "position_mode": None, "ui_scale": 10**400, "recursive_scan": True,
        "report_image_format": "jpeg", "keybindings": [], "recent_paths": "path",
        "update": {"speed_limit": float("inf"), "branch": "alpha"},
        "poprako": {"token": [], "nickname": " 用户 "},
    })
    # JSON 合法指数，float 解析后为正无穷；不能让整数字段转换溢出。
    path.write_text(content.replace("Infinity", "1e999"), encoding="utf-8")
    manager = SettingsManager(path)
    assert manager.settings == Settings(
        layer_display_ratio=1.5, recursive_scan=True, report_image_format="jpeg",
        update=UpdateSettings(branch="alpha"), poprako=PoprakoSettings(nickname="用户"),
    )
    assert manager.legacy_recent_paths == []
