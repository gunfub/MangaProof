# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""同一进程反复或同时生成返修单时，字体取决于本次导出的资源。"""

import gc
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from shutil import copyfile
from threading import Barrier
from unittest.mock import Mock, patch
from weakref import ref

import pytest
from reportlab.lib.fonts import addMapping, ps2tt, tt2ps
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfbase.ttfonts import TTFont

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mangaproof.config.paths import PathContext, use_paths
from mangaproof.fonts import FALLBACK_FONT_FILENAME, FONT_FILENAME
from mangaproof.report.fonts import resolve_report_font
from mangaproof.report.generator import generate_report
from mangaproof.review.state import TaskState


BUNDLED = Path(__file__).resolve().parents[1] / "font" / FONT_FILENAME
SYMBOLS = BUNDLED.with_name(FALLBACK_FONT_FILENAME)
STYLES = {"normal": (0, 0), "bold": (1, 0), "italic": (0, 1), "both": (1, 1)}


def _render(path: Path, **kwargs) -> str:
    generate_report(TaskState(task_name="中文导出"), {}, path, lambda _: None, **kwargs)
    pdf = path.read_bytes()
    assert pdf.startswith(b"%PDF-") and pdf.rstrip().endswith(b"%%EOF")
    if b"/STSong-Light" in pdf:
        assert b"+MiSans" not in pdf
        return "STSong-Light"
    assert b"+MiSans" in pdf and b"/FontFile2" in pdf
    return "MiSans"


def test_report_retries_when_font_is_repaired(tmp_path):
    font = tmp_path / "font" / FONT_FILENAME
    font.parent.mkdir()
    font.write_bytes(b"invalid font")
    with use_paths(PathContext(tmp_path, tmp_path / "python")):
        assert _render(tmp_path / "broken.pdf") == "STSong-Light"
        copyfile(BUNDLED, font)
        assert _render(tmp_path / "repaired.pdf") == "MiSans"
        font.write_bytes(b"damaged again")
        assert _render(tmp_path / "broken-again.pdf") == "STSong-Light"


def test_font_lookup_retries_once_per_report(tmp_path):
    find_font = Mock(side_effect=[PermissionError("无权访问"), BUNDLED, None, BUNDLED])

    def provider():
        return resolve_report_font(find_font)

    for i, expected in enumerate(("STSong-Light", "MiSans", "STSong-Light", "MiSans")):
        assert _render(tmp_path / f"{i}.pdf", font_provider=provider) == expected
        assert find_font.call_count == i + 1


def test_registration_failure_and_retry_leave_previous_report_intact(tmp_path, monkeypatch):
    out = tmp_path / "out.pdf"
    out.write_bytes(b"previous report")
    # 模拟空的 ReportLab 注册表，通过公开注册接口注入错误，不受前序测试影响。
    with monkeypatch.context() as patch:
        patch.setattr(pdfmetrics, "getRegisteredFontNames", lambda: [])
        register = Mock(side_effect=[ValueError("TTF error"), OSError("CID error")])
        patch.setattr(pdfmetrics, "registerFont", register)
        with pytest.raises(OSError, match="CID error"):
            _render(out)
        assert register.call_count == 2
    assert out.read_bytes() == b"previous report"
    assert _render(out) == "MiSans"


@pytest.mark.parametrize("case", [
    "concurrent", "host-first", "report-first", "replaced", "family", "fallback",
    "partial", "partial-style", "silent", "changed", "unregister", "reverse", *STYLES,
])
def test_report_registry_isolation(case, tmp_path):
    """每次从真实的空白进程开始，避免宿主的注册和替换影响其他用例。"""
    subprocess.run(
        [sys.executable, "-I", str(Path(__file__).resolve()), case, str(tmp_path)],
        check=True, timeout=20,
    )


def _concurrent_registration(tmp_path):
    copy = tmp_path / FONT_FILENAME
    copyfile(BUNDLED, copy)
    start = Barrier(2, timeout=5)

    def resolve(path):
        start.wait()
        return resolve_report_font(lambda: path)

    with (
        patch.object(pdfmetrics, "registerFont", wraps=pdfmetrics.registerFont) as register,
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        first, second = pool.map(resolve, (BUNDLED, copy))
        assert first == second == resolve_report_font(lambda: copy)
        register.assert_called_once()
    assert isinstance(pdfmetrics.getFont(first), TTFont)


def _host_style(style, out):
    # 在应用首次成功注册前，宿主仅占用了一个样式，尚无族名到字体的其他映射。
    with patch.object(pdfmetrics, "registerFont", side_effect=ValueError("rejected")) as register:
        with pytest.raises(ValueError, match="rejected"):
            resolve_report_font()
    name = register.call_args_list[0].args[0].fontName
    host = UnicodeCIDFont("HeiseiMin-W3")
    pdfmetrics.registerFont(host)
    addMapping(name, *style, host.fontName)
    active = resolve_report_font()
    assert tt2ps(name, *style) == host.fontName
    assert active != name

    # 正在使用的报告字体族被宿主接管一个样式，也需避开。
    addMapping(active, *style, host.fontName)
    assert _render(out) == "MiSans"
    assert tt2ps(active, *style) == host.fontName
    assert resolve_report_font() not in (name, active)


def _check_registry(case, tmp_path):
    if case == "concurrent":
        return _concurrent_registration(tmp_path)

    out = tmp_path / "report.pdf"
    if case in STYLES:
        _host_style(STYLES[case], out)
    elif case == "unregister":
        name = resolve_report_font()
        for _ in range(3):
            font = ref(pdfmetrics.getFont(name))
            font().unregister()
            gc.collect()
            assert font() is None
            assert name not in pdfmetrics.getRegisteredFontNames()
            assert resolve_report_font() == name
        assert _render(out) == "MiSans"
    elif case == "reverse":
        name = resolve_report_font()
        pdfmetrics.getFont(name).unregister()
        addMapping("Host", 1, 0, name)
        assert resolve_report_font() != name
        assert ps2tt(name) == ("host", 1, 0)
    elif case in ("host-first", "report-first"):
        # 即使注册名不同，ReportLab 也会按 PostScript 名把后注册者指向前者。
        host = TTFont("Host", str(BUNDLED))
        if case == "host-first":
            pdfmetrics.registerFont(host)
        assert _render(out) == "MiSans"
        if case == "report-first":
            pdfmetrics.registerFont(host)
        assert pdfmetrics.getFont("Host") is host
        assert pdfmetrics.getFont(resolve_report_font()) is not host
        assert _render(tmp_path / "host.pdf", font_provider=lambda: "Host") == "MiSans"
    elif case in ("replaced", "family"):
        # 宿主在两次导出之间接管注册名，或仅修改段落所用的字体族映射。
        name = resolve_report_font()
        host = UnicodeCIDFont("HeiseiMin-W3")
        if case == "replaced":
            host.name = host.fontName = name
        pdfmetrics.registerFont(host)
        if case == "family":
            pdfmetrics.registerFontFamily(name, normal=host.fontName)
        assert _render(out) == "MiSans"
        replacement = resolve_report_font()
        assert replacement != name and replacement == resolve_report_font()
        assert pdfmetrics.getFont(host.fontName) is host
        assert tt2ps(name, 0, 0) == host.fontName
    elif case == "fallback":
        host = TTFont("STSong-Light", str(BUNDLED))
        pdfmetrics.registerFont(host)

        def fallback():
            return resolve_report_font(lambda: None)

        assert _render(out, font_provider=fallback) == "STSong-Light"
        alias = fallback()
        assert alias != host.fontName and fallback() == alias
        assert pdfmetrics.getFont(host.fontName) is host
        assert _render(tmp_path / "host.pdf", font_provider=lambda: host.fontName) == "MiSans"
    elif case in ("partial", "partial-style"):
        # ReportLab 先放入字体对象，再登记段落排版需要的族映射。
        out.write_bytes(b"previous")

        def fail_family(name):
            if case == "partial-style":
                addMapping(name, 0, 0, name)
            raise ValueError("family")

        with patch.object(pdfmetrics, "registerFontFamily", fail_family):
            with pytest.raises(ValueError, match="family"):
                _render(out)
        assert out.read_bytes() == b"previous"
        partial = set(pdfmetrics.getRegisteredFontNames())
        assert _render(out) == "MiSans"
        restored = resolve_report_font()
        assert restored in partial
        assert all(tt2ps(restored, *style) == restored for style in STYLES.values())
        assert _render(out, font_provider=lambda: resolve_report_font(lambda: None)) == "STSong-Light"
    elif case == "silent":
        # 首次注册未抛异常，但缺少段落所需的族映射。本次应在排版前回退。
        register = pdfmetrics.registerFontFamily

        def skip_first(name):
            if isinstance(pdfmetrics.getFont(name), UnicodeCIDFont):
                register(name)

        with patch.object(pdfmetrics, "registerFontFamily", skip_first):
            assert _render(out) == "STSong-Light"
        assert _render(out) == "MiSans"
    elif case == "changed":
        path = tmp_path / FONT_FILENAME
        copyfile(BUNDLED, path)
        first = resolve_report_font(lambda: path)
        copyfile(SYMBOLS, path)
        other = resolve_report_font(lambda: path)
        assert isinstance(pdfmetrics.getFont(other), TTFont)
        assert pdfmetrics.getFont(first) is not pdfmetrics.getFont(other)
        copyfile(BUNDLED, path)
        assert resolve_report_font(lambda: path) == first
        assert _render(out, font_provider=lambda: first) == "MiSans"
    else:
        raise AssertionError(case)


def test_concurrent_reports_use_their_own_paths(tmp_path):
    # 字体选好、开始排版前会合，让两份报告的生命周期确定地重叠。
    ready = Barrier(2, timeout=5)

    def wait_for_both(done, total, message):
        if done == 1:
            ready.wait()

    def export(name):
        root = tmp_path / name
        with use_paths(PathContext(root, root / "python")):
            return _render(root / "report.pdf", progress_cb=wait_for_both)

    damaged = tmp_path / "damaged" / "font" / FONT_FILENAME
    damaged.parent.mkdir(parents=True)
    damaged.write_bytes(b"broken")
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(export, ("bundled", "damaged"))) == ["MiSans", "STSong-Light"]


if __name__ == "__main__":
    _check_registry(sys.argv[1], Path(sys.argv[2]))
