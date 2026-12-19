# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""安装器内置字体单测（调研报告 §11.2）。

Tk 没法像 Qt 那样"加载字体文件"，只能按平台把字体注册进本进程；这一层最容易
悄悄退化，所以用测试钉住四件事：

1. **家族名候选必须与真实字体文件一致** —— 直接解析 ``MiSans-Medium.ttf`` 的 name
   表（stdlib ``struct``，不引入依赖）：nameID16=``MiSans``、nameID1=``MiSans Medium``。
   Windows 的 GDI 只认前者之外的 legacy 名，漏了任何一个都会"注册成功但 Tk 看不到"；
2. 文件定位：冻结态 ``sys._MEIPASS/font/`` 优先，源码态回落到仓库 ``font/``；
3. 平台后端分派与**失败降级**：缺文件、后端抛异常、未知平台都不能影响安装器；
4. ``pick_family`` 先注册再在 Tk 家族表里核对，命中候选名才返回 —— 注册成功但
   Tk 看不到（例如没有 Xft 的 Tk）时返回 ``None``，由 UI 回退系统字体链。

不启动 GUI、不改系统字体配置。原生 fontconfig 验证在独立进程内进行。
"""

from __future__ import annotations

import ctypes
import os
import struct
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from updater import fonts

ROOT = Path(__file__).parent.parent
FONT_FILE = ROOT / "font" / fonts.FONT_FILENAME


def _name_table(path: Path) -> dict[tuple[int, int], str]:
    """读 TTF 的 name 表：``{(platform_id, name_id): 文本}``（只解 UTF-16BE 记录）。"""
    data = path.read_bytes()
    num_tables = struct.unpack(">H", data[4:6])[0]
    tables: dict[bytes, tuple[int, int]] = {}
    offset = 12
    for _ in range(num_tables):
        tag, _checksum, table_offset, length = struct.unpack(">4sIII", data[offset:offset + 16])
        tables[tag] = (table_offset, length)
        offset += 16
    name_offset, _name_length = tables[b"name"]
    _fmt, count, string_offset = struct.unpack(">HHH", data[name_offset:name_offset + 6])
    found: dict[tuple[int, int], str] = {}
    for index in range(count):
        base = name_offset + 6 + index * 12
        platform, encoding, language, name_id, length, text_offset = struct.unpack(
            ">HHHHHH", data[base:base + 12]
        )
        raw = data[name_offset + string_offset + text_offset:
                   name_offset + string_offset + text_offset + length]
        if platform == 3 and encoding == 1 and language == 0x409:  # Windows/Unicode/英文
            found[(platform, name_id)] = raw.decode("utf-16-be")
    return found


def test_family_candidates_match_the_real_font_name_table():
    """候选家族名必须覆盖 GDI（nameID1）与 CoreText/fontconfig（nameID16）两套口径。"""
    assert FONT_FILE.is_file(), f"随包字体缺失：{FONT_FILE}"
    names = _name_table(FONT_FILE)

    legacy = names[(3, 1)]      # Windows GDI 用的家族名
    typographic = names[(3, 16)]  # 排版家族名（CoreText / fontconfig / Qt）
    assert legacy == "MiSans Medium", legacy
    assert typographic == "MiSans", typographic

    assert fonts.FAMILY_CANDIDATES == (typographic, legacy), (
        "候选家族名与字体文件的 name 表不一致：会「注册成功但 Tk 找不到字体」"
    )
    # 顺序即优先级：先试排版家族（Linux/macOS），再试 GDI 口径
    assert fonts.FAMILY_CANDIDATES[0] == typographic


def test_font_candidates_prefers_the_frozen_bundle(tmp_path: Path, monkeypatch):
    """打包后字体在 sys._MEIPASS/font/ 下（spec 的 datas 决定），必须优先命中。"""
    bundle = tmp_path / "_MEI123" / "font"
    bundle.mkdir(parents=True)
    (bundle / fonts.FONT_FILENAME).write_bytes(b"fake")
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path / "_MEI123"), raising=False)

    candidates = fonts.font_candidates()

    assert candidates[0] == bundle / fonts.FONT_FILENAME
    assert fonts.find_font_path() == bundle / fonts.FONT_FILENAME


def test_font_candidates_falls_back_to_the_source_tree(monkeypatch):
    """源码 / 开发态：仓库根的 font/ 就是那一份（与主程序同源）。"""
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)

    candidates = fonts.font_candidates()

    assert candidates[0] == ROOT / "font" / fonts.FONT_FILENAME
    assert fonts.find_font_path() == FONT_FILE


def test_register_bundled_uses_the_injected_backend(tmp_path: Path):
    """使用调用方提供的注册后端，并把成功注册的文件报回来。"""
    font = tmp_path / fonts.FONT_FILENAME
    font.write_bytes(b"fake")
    called: list[Path] = []

    def backend(path: Path) -> bool:
        called.append(path)
        return True

    done = fonts.register_bundled(
        candidates=[font], platform="linux", backend=backend, registry=fonts.FontRegistry()
    )

    assert done == [font] and called == [font]


def test_register_bundled_swallows_backend_errors(tmp_path: Path, caplog):
    """后端抛异常（缺 libfontconfig / API 不存在）→ 只记日志，绝不抛给调用方。"""
    font = tmp_path / fonts.FONT_FILENAME
    font.write_bytes(b"fake")

    def boom(path: Path) -> bool:
        raise OSError("libfontconfig.so.1: cannot open shared object file")

    registry = fonts.FontRegistry()
    with caplog.at_level("WARNING", logger="mangaproof.updater.fonts"):
        for _ in range(2):
            assert fonts.register_bundled(
                candidates=[font], backend=boom, registry=registry
            ) == []
    assert caplog.text.count("回退系统字体") == 1


def test_register_bundled_without_files_is_a_noop(tmp_path: Path):
    assert fonts.register_bundled(candidates=[tmp_path / "missing.ttf"], platform="linux") == []


def test_unknown_platform_never_registers(tmp_path: Path):
    font = tmp_path / fonts.FONT_FILENAME
    font.write_bytes(b"fake")

    assert fonts.register_bundled(candidates=[font], platform="android") == []
    assert fonts.backend_for("android")(font) is False


@pytest.mark.parametrize(("visible", "expected"), [
    (("MiSans Medium", "Microsoft YaHei UI"), "MiSans Medium"),
    (("MiSans Medium", "MiSans", "Noto Sans CJK SC"), "MiSans"),
    (("misans",), "misans"),
    (("Noto Sans CJK SC",), None),
])
def test_pick_family_uses_visible_names_even_without_a_bundle(visible, expected):
    assert fonts.pick_family(None, families=visible, candidates=[]) == expected


def test_pick_family_registers_once_and_checks_each_window(tmp_path: Path):
    """先注册再查询。登记成功后还要逐窗确认 Tk 能看到该家族。"""
    font = tmp_path / fonts.FONT_FILENAME
    font.write_bytes(b"fake")
    calls: list[Path] = []

    def backend(path: Path) -> bool:
        calls.append(path)
        return True

    registry = fonts.FontRegistry()

    def visible():
        assert calls == [font]
        yield "MiSans"

    for names, expected in [(visible(), "MiSans"), ((), None), (visible(), "MiSans")]:
        assert fonts.pick_family(
            None, families=names, candidates=[font], backend=backend, registry=registry
        ) == expected

    assert calls == [font]


def test_pick_family_without_tk_returns_none():
    """还没有 Tk（无图形会话）→ 直接 None，不注册、不抛异常。"""
    assert fonts.pick_family(None, candidates=[FONT_FILE], backend=pytest.fail) is None


def test_default_registry_is_shared_by_register_and_pick(tmp_path: Path):
    font = tmp_path / fonts.FONT_FILENAME
    font.touch()
    backend = Mock(side_effect=[False, True])
    assert fonts.register_bundled(candidates=[font], backend=backend) == []
    assert fonts.pick_family(
        None, families=("MiSans",), candidates=[font], backend=backend
    ) == "MiSans"
    assert fonts.register_bundled(candidates=[font], backend=backend) == [font]
    assert backend.call_count == 2


def test_same_frozen_and_source_path_is_attempted_once_per_request(tmp_path: Path):
    font = tmp_path / fonts.FONT_FILENAME
    font.touch()
    registry = fonts.FontRegistry()
    attempts = []

    class Backend:
        def register(self, path: Path) -> bool:
            attempts.append(path)
            return len(attempts) > 1

    backend = Backend()
    for expected in ([], [font], [font]):
        assert fonts.register_bundled(
            candidates=[font, font], backend=backend.register, registry=registry
        ) == expected
    assert attempts == [font, font]


@pytest.mark.parametrize("failure", [False, OSError("缺少字体库")])
def test_pick_family_retries_only_unsuccessful_files(tmp_path: Path, failure):
    first = tmp_path / "first.ttf"
    second = tmp_path / "second.ttf"
    first.touch()
    second.touch()
    backend = Mock(side_effect=[True, failure, True])
    registry = fonts.FontRegistry()
    for names in [(), ("MiSans",), ("MiSans",)]:
        assert fonts.pick_family(
            None, families=names, candidates=[first, second], backend=backend, registry=registry
        ) == (names[0] if names else None)
    assert [call.args[0] for call in backend.call_args_list] == [first, second, second]


def test_registration_follows_available_files_and_backend(tmp_path: Path):
    font = tmp_path / fonts.FONT_FILENAME
    registry = fonts.FontRegistry()
    backend = Mock(return_value=True)
    other = Mock(return_value=True)
    assert fonts.register_bundled(candidates=[font], backend=backend, registry=registry) == []
    font.touch()
    for register in (backend, other, backend):
        assert fonts.register_bundled(
            candidates=[font], backend=register, registry=registry
        ) == [font]
    backend.assert_called_once_with(font)
    other.assert_called_once_with(font)

    assert fonts.register_bundled(
        candidates=[font], backend=backend, registry=fonts.FontRegistry()
    ) == [font]
    assert backend.call_count == 2


@pytest.fixture
def platform_libraries(monkeypatch):
    """替换本进程的动态库入口，三个平台分支均不调用真实注册 API。"""
    gdi, fc, cf, ct = Mock(), Mock(), Mock(), Mock()
    libraries = {
        "gdi32": gdi,
        "libfontconfig.so.1": fc,
        "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation": cf,
        "/System/Library/Frameworks/CoreText.framework/CoreText": ct,
    }
    monkeypatch.setattr(ctypes, "WinDLL", libraries.__getitem__, raising=False)
    monkeypatch.setattr(ctypes, "CDLL", libraries.__getitem__)
    return gdi, fc, cf, ct


@pytest.mark.parametrize("added", [0, 1])
def test_windows_registers_process_private_font(platform_libraries, added):
    gdi, _, _, _ = platform_libraries
    gdi.AddFontResourceExW.return_value = added
    assert fonts.backend_for("windows")(FONT_FILE) is bool(added)
    gdi.AddFontResourceExW.assert_called_once_with(str(FONT_FILE), 0x10, None)


@pytest.mark.parametrize(("initialized", "config", "added"), [
    (0, None, None), (1, None, None), (1, 42, 0), (1, 42, 1),
])
def test_linux_adds_only_to_current_fontconfig(platform_libraries, initialized, config, added):
    _, fc, _, _ = platform_libraries
    fc.FcInit.return_value = initialized
    fc.FcConfigGetCurrent.return_value = config
    fc.FcConfigAppFontAddFile.return_value = added
    assert fonts.backend_for("linux")(FONT_FILE) is bool(added)
    if config:
        fc.FcConfigAppFontAddFile.assert_called_once()
        handle, encoded = fc.FcConfigAppFontAddFile.call_args.args
        assert (handle.value, encoded) == (config, os.fsencode(FONT_FILE))
    else:
        fc.FcConfigAppFontAddFile.assert_not_called()


@pytest.mark.parametrize("success", [True, False])
def test_macos_uses_process_scope_and_releases_url(platform_libraries, success):
    _, _, cf, ct = platform_libraries
    cf.CFURLCreateFromFileSystemRepresentation.return_value = 42
    ct.CTFontManagerRegisterFontsForURL.return_value = success
    assert fonts.backend_for("macos")(FONT_FILE) is success
    raw = os.fsencode(FONT_FILE)
    cf.CFURLCreateFromFileSystemRepresentation.assert_called_once_with(None, raw, len(raw), False)
    ct.CTFontManagerRegisterFontsForURL.assert_called_once()
    url, scope, error = ct.CTFontManagerRegisterFontsForURL.call_args.args
    assert (url.value, scope, error) == (42, 1, None)
    cf.CFRelease.assert_called_once()
    assert cf.CFRelease.call_args.args[0].value == 42


@pytest.mark.skipif(sys.platform != "linux", reason="只有 Linux 用 fontconfig 后端")
def test_linux_backend_registers_the_bundled_font_for_this_process(tmp_path):
    """真机验证 Linux 后端：注册后 fontconfig 必须能把 MiSans 解析到这一份文件。

    走的是与 Tk/Xft 完全相同的 fontconfig 默认配置（进程内，不动系统字体目录）。
    若系统自带 MiSans 优先命中，再用空字体配置验证随包文件能被解析。
    """
    if not FONT_FILE.is_file():
        pytest.skip(f"随包字体不在源码树里：{FONT_FILE}")
    try:
        ctypes.CDLL("libfontconfig.so.1")
    except OSError as exc:  # pragma: no cover - 极简环境才没有 fontconfig
        pytest.skip(f"没有 libfontconfig：{exc}")

    # 将 fontconfig 的应用字体集限制在子进程内，避免改变后续 Tk 测试。
    script = """
import ctypes
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from updater import fonts

FONT_FILE = Path(sys.argv[2])
fontconfig = ctypes.CDLL("libfontconfig.so.1")
assert fonts.register_bundled(platform="linux") == [FONT_FILE], (
    "随包字体应该注册成功（本机 fontconfig 可用）"
)

fontconfig.FcInit()
fontconfig.FcConfigGetCurrent.restype = ctypes.c_void_p
fontconfig.FcNameParse.argtypes = [ctypes.c_char_p]
fontconfig.FcNameParse.restype = ctypes.c_void_p
fontconfig.FcFontMatch.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
fontconfig.FcFontMatch.restype = ctypes.c_void_p
fontconfig.FcPatternGetString.argtypes = [
    ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int, ctypes.POINTER(ctypes.c_char_p),
]
config = fontconfig.FcConfigGetCurrent()
pattern = fontconfig.FcNameParse(b":family=MiSans")
# 结果指针不能传 NULL：fontconfig 的 FcFontMatch 会直接 assert 掉（实测）
matched = fontconfig.FcFontMatch(config, ctypes.c_void_p(pattern), ctypes.byref(ctypes.c_int(0)))
assert matched, "fontconfig 没有匹配到任何字体（预期是刚注册的 MiSans）"

value = ctypes.c_char_p()
assert fontconfig.FcPatternGetString(
    ctypes.c_void_p(matched), b"file", 0, ctypes.byref(value)
) == 0
matched_path = Path(value.value.decode()).resolve()

matched_family = ctypes.c_char_p()
family_is_misans = (
    fontconfig.FcPatternGetString(
        ctypes.c_void_p(matched), b"family", 0, ctypes.byref(matched_family)
    ) == 0
    and matched_family.value == b"MiSans"
)
assert family_is_misans, "未匹配到 MiSans 字族"
print(matched_path)
"""

    def lookup(env):
        result = subprocess.run(
            [sys.executable, "-I", "-S", "-X", "utf8", "-c", script, str(ROOT), str(FONT_FILE)],
            env=env, cwd=tmp_path, capture_output=True, encoding="utf-8", timeout=20, check=True,
        )
        return Path(result.stdout.strip())

    matched = lookup(os.environ)
    if matched != FONT_FILE.resolve():
        config = tmp_path / "fonts.conf"
        config.write_text("<fontconfig/>", encoding="utf-8")
        matched = lookup(dict(os.environ, FONTCONFIG_FILE=str(config)))
    assert matched == FONT_FILE.resolve()
