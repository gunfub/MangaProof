# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""返修单明细页版式（mangaproof.report.detail_page）的纯几何回归。

覆盖 2026-12 版式优化的核心约定：
- 图像按「横图宽 297mm / 竖图高 297mm」铺满，条带沿长边；
- 宽高比 > 16:10 才把条带放下面；
- 条带宽在 60～112mm 自适应，装不下就加列（页面变宽，不再续页）；
- 叠加物（徽标/红框线）按图像短边缩放并夹在 [0.85, 1.10]；
- 断行做避头尾、不拆拉丁词、末行不留孤字。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from reportlab.lib.units import mm

from mangaproof.report import detail_page as dp
from mangaproof.report.fonts import resolve_report_font


@pytest.fixture(scope="module")
def font_name() -> str:
    return resolve_report_font()


def _issue(typ="居中错误", comment="", rect=(10.0, 10.0, 100.0, 50.0)):
    return SimpleNamespace(type=typ, comment=comment, rect=rect)


# ---------------------------------------------------------------------------
# 图像尺寸与条带朝向
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "px_w, px_h, expect_mm",
    [
        (2451, 3483, (210.0, 298.4)),      # 单页竖版
        (3483, 2451, (297.0, 209.0)),      # 跨页
        (2451, 1225, (297.0, 148.4)),      # 超宽 2:1
        (1000, 1000, (297.0, 297.0)),      # 方形 → 宽占满 297
        (800, 4000, (210.0, 1050.0)),      # 条漫 1:5 → 宽定 210，页面变高
    ],
)
def test_base_rect(px_w, px_h, expect_mm):
    w, h = dp.base_rect(px_w, px_h)
    assert (round(w / mm, 1), round(h / mm, 1)) == expect_mm
    # 比例必须保持
    assert (w / h) == pytest.approx(px_w / px_h, rel=1e-6)


def test_strip_side_follows_aspect(font_name):
    """宽高比 > 16:10 → 条带在下；否则在右。"""
    portrait = dp.plan_detail(2451, 3483, [_issue()], font_name)
    assert portrait.side == "right"

    spread = dp.plan_detail(3483, 2451, [_issue()], font_name)   # 1.42 < 1.6
    assert spread.side == "right"

    wide = dp.plan_detail(2451, 1225, [_issue()], font_name)     # 2.0 > 1.6
    assert wide.side == "bottom"


def test_right_strip_width_is_adaptive_and_bounded(font_name):
    """右条带在 60～112mm 之间取最窄可行值；信息越多只加列，不加宽单列。"""
    one = dp.plan_detail(2451, 3483, [_issue(comment="短备注")], font_name)
    strip_w = one.page_w - one.image_rect[2]
    assert dp.RIGHT_MIN <= one.col_width <= dp.RIGHT_MAX
    assert len(one.groups) == 1
    assert strip_w == pytest.approx(one.col_width + 2 * dp.PAD)

    many_issues = [
        _issue(comment="气泡内文字整体偏右约 8px，需按样例重新居中，行距与相邻气泡保持一致")
        for _ in range(30)
    ]
    many = dp.plan_detail(2451, 3483, many_issues, font_name)
    assert len(many.groups) > 1, "装不下时应加列"
    assert many.page_w > one.page_w, "加列后页面变宽"
    # 列数变多，但单列宽度仍在上限内
    assert many.col_width <= dp.RIGHT_MAX


def test_bottom_strip_columns_and_rows(font_name):
    """下条带：列数 ≈ 可用宽 / 110mm，行数 = ⌈问题数 / 列数⌉，高度按行累加。"""
    few = dp.plan_detail(2451, 1225, [_issue()], font_name)
    strip_few = few.page_h - few.image_rect[3]
    assert strip_few >= dp.BOTTOM_MIN
    assert few.col_width <= dp.BOTTOM_COL_MAX + 0.01
    assert len(few.groups) == 1

    long_comment = "气泡内文字整体偏右约 8px，需按样例重新居中，行距与相邻气泡保持一致"
    more = dp.plan_detail(2451, 1225, [_issue(comment=long_comment)] * 12, font_name)
    strip_more = more.page_h - more.image_rect[3]
    assert len(more.groups) > 1, "12 条应当分成多行"
    assert strip_more > strip_few, "行数变多，条带变高"
    assert more.col_width <= dp.BOTTOM_COL_MAX + 0.01


def test_units_keep_document_order(font_name):
    """多列时编号必须按文档顺序连续（①…⑨ 在第一列，其后接着排）。"""
    issues = [_issue(comment="备注" * 8) for _ in range(20)]
    plan = dp.plan_detail(2451, 3483, issues, font_name)
    flat = [i for col in plan.groups for i in col]
    assert flat == list(range(len(issues)))
    assert [u.no for u in plan.units] == list(range(1, len(issues) + 1))


# ---------------------------------------------------------------------------
# 叠加物缩放
# ---------------------------------------------------------------------------

def test_overlay_scale_clamped():
    # 竖版 / 跨页短边都是 209～210mm → 系数 1.0，徽标一致
    assert dp.overlay_scale(210 * mm, 298 * mm) == pytest.approx(1.0, abs=1e-3)
    assert dp.overlay_scale(297 * mm, 209 * mm) == pytest.approx(0.995, abs=1e-3)
    # 超宽横幅短边只有 124mm → 夹到下限（编号必须看得清）
    assert dp.overlay_scale(297 * mm, 124 * mm) == pytest.approx(dp.OVERLAY_MIN)
    # 极大的方图 → 夹到上限
    assert dp.overlay_scale(600 * mm, 600 * mm) == pytest.approx(dp.OVERLAY_MAX)


def test_overlay_scale_ignores_pixel_size(font_name):
    """同比例不同像素尺寸 → 叠加系数完全相同（版式与像素无关）。"""
    a = dp.plan_detail(1200, 1700, [_issue()], font_name)
    b = dp.plan_detail(4800, 6800, [_issue()], font_name)
    assert a.overlay == pytest.approx(b.overlay)
    assert (a.page_w, a.page_h) == pytest.approx((b.page_w, b.page_h))
    assert len(a.units) == len(b.units)
    assert a.units[0].lines == b.units[0].lines


# ---------------------------------------------------------------------------
# 断行
# ---------------------------------------------------------------------------

def test_break_lines_no_forbidden_head(font_name):
    """任何行都不能以禁则标点开头。"""
    text = "气泡内文字整体偏右约 8px，需按样例重新居中；行距与相邻气泡保持一致"
    for width_mm in (40, 46, 52, 58, 64):
        for line in dp.break_lines(text, width_mm * mm, font_name):
            assert line[0] not in dp.NO_HEAD, (line, width_mm)


def test_break_lines_keeps_latin_words_whole(font_name):
    """拉丁/数字连写（StrokeWidth=3.5px）不能被拆到两行。"""
    text = "把描边设为 StrokeWidth=3.5px 再对比"
    lines = dp.break_lines(text, 46 * mm, font_name)
    assert "".join(lines).replace(" ", "") == text.replace(" ", "")
    # 整个 token 必须完整落在同一行里
    assert sum("StrokeWidth=3.5px" in line for line in lines) == 1, lines


def test_break_lines_avoids_single_char_last_line(font_name):
    """末行不留孤字：上一行的末尾字被拉下来。"""
    text = "这一段旁白共 6 行，行距不一致，第 3 行与第 4 行挤在一起；另外整体太靠页面边缘"
    for width_mm in (44, 50, 56, 62):
        lines = dp.break_lines(text, width_mm * mm, font_name)
        assert len(lines[-1]) > 1 or len(lines) == 1, (lines, width_mm)


def test_break_lines_empty(font_name):
    assert dp.break_lines("", 50 * mm, font_name) == []


def test_fit_text_middle_ellipsis(font_name):
    long_name = "第01话_某某作品_汉化组_最终版_修订_2026.psd"
    out = dp.fit_text(long_name, 40 * mm, font_name, dp.HEADER_SIZE)
    assert out.endswith(".psd") or ".psd" in out
    assert "…" in out
    from reportlab.pdfbase.pdfmetrics import stringWidth

    assert stringWidth(out, font_name, dp.HEADER_SIZE) <= 40 * mm
    # 没超宽时原样返回
    assert dp.fit_text("01.psd", 80 * mm, font_name, dp.HEADER_SIZE) == "01.psd"
