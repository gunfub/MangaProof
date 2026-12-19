# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""同一进程反复或同时生成返修单时，字体取决于本次导出的资源。"""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from shutil import copyfile
from threading import Barrier
from unittest.mock import Mock

import pytest
from reportlab.pdfbase import pdfmetrics

from mangaproof.config.paths import PathContext, use_paths
from mangaproof.fonts import FONT_FILENAME
from mangaproof.report.fonts import resolve_report_font
from mangaproof.report.generator import generate_report
from mangaproof.review.state import TaskState


BUNDLED = Path(__file__).resolve().parents[1] / "font" / FONT_FILENAME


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


def test_concurrent_registration_reuses_the_same_font(tmp_path, monkeypatch):
    # 通过独立的公开接口替身统计首次注册次数，两个不同目录里放相同的字体。
    copy = tmp_path / FONT_FILENAME
    copyfile(BUNDLED, copy)
    registered = {}
    monkeypatch.setattr(pdfmetrics, "getRegisteredFontNames", lambda: list(registered))
    register = Mock(side_effect=lambda font: registered.update({font.fontName: font}))
    monkeypatch.setattr(pdfmetrics, "registerFont", register)
    start = Barrier(2, timeout=5)

    def resolve(path):
        start.wait()
        return resolve_report_font(lambda: path)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(resolve, (BUNDLED, copy))
    assert first == second and first in registered
    assert first != "STSong-Light"
    assert resolve_report_font(lambda: copy) == first
    register.assert_called_once()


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
