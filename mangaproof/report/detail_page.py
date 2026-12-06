# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""返修单「问题明细」页排版：图像满幅 + 沿长边的批注条（需求 §51.3、§52、§53）。

版式规则（2026-12 版式优化）
================================================
1. **图像满幅**：页面尺寸不再固定 A4。图像按比例放进 A4 信封（长边 297mm，
   短边不超过 210mm），占满页面，页面上不留白边。
2. **批注条沿长边**：图像宽高比 > 16:10（超宽横幅）→ 条带在图像下方；
   否则 → 条带在右侧。两种情形条带都沿着图像的「长边」排列。
3. **条带厚度自适应**：右侧条带宽在 60～112mm 之间取「刚好装得下」的最窄值；
   一列装不下就加列（页面继续变宽），不做续页。下方条带按图宽分列，
   高度 = 表头 + 各行最高单元。
4. **单元**：编号 + 问题类型 + 备注，整块不可拆（不显示图层名）。
   编号与图上徽标同款「红底白数字」，不受字体是否覆盖 ①～⑩ 影响。
5. **字号恒定**：条带文字是阅读尺寸，不随原图像素或图幅缩放
   （明细页页宽都落在 270～365mm，适宽查看时观感一致）。
6. **叠加物按图幅缩放**：徽标块、徽标数字、红框线宽按
   ``图像短边 / 210mm`` 缩放并夹在 [0.85, 1.10]，保证任何图幅下
   数字都看得清，同时与画面比例协调。
7. **断行自研**：reportlab 的 CJK 断行不做禁则、还会把 ``8px`` 拆成
   ``8p``/``x``，这里用 token 级断行（避头尾 + 拉丁词不拆 + 末行不留孤字）。
"""

from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass
from io import BytesIO
from typing import List, Optional, Sequence, Tuple

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.platypus import Flowable

log = logging.getLogger("mangaproof.report.detail_page")

# ---------------------------------------------------------------------------
# 版式常量（全部为「阅读尺寸」，不随图幅缩放）
# ---------------------------------------------------------------------------

A4_W, A4_H = A4                      # 595.28 × 841.89 pt
WIDE_THRESHOLD = 16 / 10             # 宽高比阈值：超过则条带在下

TYPE_SIZE = 13.0
TYPE_LEADING = 17.0
NOTE_SIZE = 11.0
NOTE_LEADING = 16.0
HEADER_SIZE = 13.0
PAGE_LABEL_SIZE = 9.0

TYPE_NUM_W = 8.4 * mm                # 条带内编号块
TYPE_NUM_H = 6.4 * mm
TYPE_NUM_SIZE = 10.0
NUM_GAP = 2.4 * mm

RIGHT_MIN = 60 * mm
RIGHT_MAX = 112 * mm
RIGHT_STEP = 2 * mm
BOTTOM_COL_MAX = 110 * mm            # 下方条带每列最宽（列数 = ⌈可用宽 / 此值⌉）
BOTTOM_MIN = 54 * mm
PAD = 4.5 * mm
HEADER_H = 10 * mm
COL_GUTTER = 5 * mm
UNIT_GAP = 6 * mm

# 图上叠加物（基准值，实际乘以 overlay_scale）
BADGE_W = 10.5 * mm
BADGE_H = 8.0 * mm
BADGE_NUM_SIZE = 12.0
BADGE_GAP = 1.5 * mm
BADGE_RADIUS = 1.3 * mm
BOX_LINE_WIDTH = 2.2
OVERLAY_MIN, OVERLAY_MAX = 0.85, 1.10

# 配色
RED = colors.HexColor("#E53935")
INK = colors.HexColor("#141414")
NOTE_INK = colors.HexColor("#3D3D3D")
DIM = colors.HexColor("#6E6E6E")
RULE = colors.HexColor("#DCDCDC")
EDGE = colors.HexColor("#C8C8C8")
STRIP_BG = colors.HexColor("#F7F7F7")
PLACEHOLDER_BG = colors.HexColor("#EFEFEF")

# 断行禁则（行首禁止 / 行尾禁止）
NO_HEAD = set("，。、；：！？）〕】》」』”’%…·,.;:!?)]}>")
NO_TAIL = set("（〔【《「『“‘([{<")
_LATIN_RUN = re.compile(r"[A-Za-z0-9][A-Za-z0-9.\-_/=+%#'\"]*")
_SPACE_RUN = re.compile(r"[ \t]+")


# ---------------------------------------------------------------------------
# 断行：避头尾 + 拉丁词不拆 + 末行不留孤字
# ---------------------------------------------------------------------------

def _tokenize(text: str) -> List[str]:
    """切 token：拉丁/数字连写算一个 token，CJK 单字一个 token，空格一个 token。"""
    out: List[str] = []
    i = 0
    while i < len(text):
        m = _LATIN_RUN.match(text, i) or _SPACE_RUN.match(text, i)
        if m:
            out.append(m.group(0))
            i = m.end()
            continue
        out.append(text[i])
        i += 1
    return out


def break_lines(
    text: str, width: float, font_name: str, size: float = NOTE_SIZE
) -> List[str]:
    """按宽度断行：禁止行首标点、禁止行尾开括号、拉丁词不拆、末行不留孤字。"""
    if not text:
        return []
    tokens = _tokenize(text)

    def measure(chunk: Sequence[str]) -> float:
        return stringWidth("".join(chunk), font_name, size)

    groups: List[List[str]] = []
    cur: List[str] = []
    for tok in tokens:
        if not cur or measure(cur + [tok]) <= width:
            cur.append(tok)
            continue
        carry: List[str] = []
        if tok[:1] in NO_HEAD and len(cur) >= 2:
            carry, cur = [cur[-1]], cur[:-1]
        elif cur[-1][-1:] in NO_TAIL and len(cur) >= 2:
            carry, cur = [cur[-1]], cur[:-1]
        groups.append(cur)
        cur = list(carry) + [tok]
        while cur and cur[0].isspace():
            cur.pop(0)
    if cur:
        groups.append(cur)

    # 寡行修正：末行只剩一个 token 时，把上一行末尾的 token 挪下来
    if len(groups) >= 2 and len(groups[-1]) == 1 and len(groups[-2]) >= 2:
        moved = groups[-2][-1]
        if moved.strip() and measure([moved] + groups[-1]) <= width:
            groups[-2] = groups[-2][:-1]
            groups[-1] = [moved] + groups[-1]

    return [s for s in ("".join(g).strip() for g in groups) if s]


def fit_text(text: str, width: float, font_name: str, size: float) -> str:
    """单行文本超宽时中间省略（保留头尾，适合文件名）。"""
    if stringWidth(text, font_name, size) <= width:
        return text
    ellipsis = "…"
    keep = 0
    for total in range(len(text) - 1, 0, -1):
        head = max(1, int(total * 0.6))
        tail = max(0, total - head)
        candidate = text[:head] + ellipsis + (text[-tail:] if tail else "")
        if stringWidth(candidate, font_name, size) <= width:
            keep = total
            break
    head = max(1, int(keep * 0.6))
    tail = max(0, keep - head)
    return text[:head] + ellipsis + (text[-tail:] if tail else "")


# ---------------------------------------------------------------------------
# 版式规划
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Unit:
    """一个批注单元：编号 + 问题类型 + 备注（备注已按列宽断好行）。"""

    no: int
    type: str
    lines: Tuple[str, ...]

    @property
    def height(self) -> float:
        return TYPE_LEADING + len(self.lines) * NOTE_LEADING + UNIT_GAP


@dataclass(frozen=True)
class DetailPlan:
    """一页明细的完整几何：页面尺寸、图像框、条带框、每个单元落在哪一列。"""

    page_w: float
    page_h: float
    image_rect: Tuple[float, float, float, float]     # x, y, w, h（PDF 坐标，左下原点）
    strip_rect: Tuple[float, float, float, float]
    side: str                                          # "right" | "bottom"
    groups: Tuple[Tuple[int, ...], ...]                # 右条带=每列的单元下标；下条带=每行
    col_width: float
    row_heights: Tuple[float, ...] = ()
    units: Tuple[Unit, ...] = ()
    overlay: float = 1.0


def overlay_scale(img_w: float, img_h: float) -> float:
    """叠加物缩放系数 = 图像短边 / 210mm，夹在 [0.85, 1.10]。

    短边代表画面在纸上的可利用尺度：竖版与跨页都在 209～210mm → 系数≈1
    （徽标一致）；超宽横幅短边只有 124mm → 夹到下限。下限守的是
    「编号必须看得清」，不是几何完美。
    """
    return max(OVERLAY_MIN, min(OVERLAY_MAX, min(img_w, img_h) / A4_W))


def base_rect(img_w_px: int, img_h_px: int) -> Tuple[float, float]:
    """图像在纸上的尺寸（不缩放像素，只决定mm）。

    横图：宽占满 297mm；竖图：高占满 297mm；比 A4 还瘦长的竖图（宽高比
    < 0.707）则把宽定在 210mm，让页面继续变高——条漫那种长条页仍然可读。
    """
    aspect = img_w_px / img_h_px
    if aspect >= 1.0:                  # 横图 → 宽 297mm，高按比例
        return A4_H, A4_H / aspect
    if aspect >= A4_W / A4_H:          # 竖图（比 A4 宽高比更方）→ 高 297mm
        return A4_H * aspect, A4_H
    return A4_W, A4_W / aspect         # 瘦长竖图 → 宽 210mm，高按比例


def _units(issues, text_w: float, font_name: str) -> List[Unit]:
    built = []
    for n, issue in enumerate(issues, 1):
        lines = tuple(break_lines(issue.comment, text_w, font_name)) if issue.comment else ()
        built.append(Unit(no=n, type=str(issue.type), lines=lines))
    return built


def _pack_columns(heights: Sequence[float], avail_h: float) -> List[List[int]]:
    """按文档顺序装列：装不下换下一列（单个单元超高时独占一列并告警）。"""
    columns: List[List[int]] = [[]]
    used = 0.0
    for idx, h in enumerate(heights):
        if h > avail_h:
            log.warning(
                "批注条：第 %d 个单元高 %.1fmm，超出单列可用高度 %.1fmm（批注过长，会溢出到页外）",
                idx + 1, h / mm, avail_h / mm,
            )
        if columns[-1] and used + h > avail_h:
            columns.append([])
            used = 0.0
        columns[-1].append(idx)
        used += h
    return columns


def plan_detail(
    img_w_px: Optional[int],
    img_h_px: Optional[int],
    issues,
    font_name: str,
) -> DetailPlan:
    """算出一页明细的几何（不涉及绘制）。"""
    if img_w_px and img_h_px and img_w_px > 0 and img_h_px > 0:
        img_w, img_h = base_rect(img_w_px, img_h_px)
        wide = (img_w_px / img_h_px) > WIDE_THRESHOLD
    else:                               # 图像缺失：退回 A4 竖版 + 右条带
        img_w, img_h = A4_W, A4_H
        wide = False
    if wide:
        return _plan_bottom(img_w, img_h, issues, font_name)
    return _plan_right(img_w, img_h, issues, font_name)


def _plan_right(img_w: float, img_h: float, issues, font_name: str) -> DetailPlan:
    """右条带：在 [60,112]mm 里取「总宽最小」的列宽与列数。"""
    avail_h = img_h - HEADER_H - 2 * PAD
    best = None
    col_w = RIGHT_MIN
    while col_w <= RIGHT_MAX + 0.01:
        text_w = col_w - TYPE_NUM_W - NUM_GAP - 1.5 * mm
        units = _units(issues, text_w, font_name)
        columns = _pack_columns([u.height for u in units], avail_h)
        total_w = len(columns) * col_w + (len(columns) - 1) * COL_GUTTER + 2 * PAD
        if best is None or total_w < best[0] - 0.5:
            best = (total_w, col_w, units, columns)
        col_w += RIGHT_STEP
    strip_w, col_w, units, columns = best
    return DetailPlan(
        page_w=img_w + strip_w,
        page_h=img_h,
        image_rect=(0.0, 0.0, img_w, img_h),
        strip_rect=(img_w, 0.0, strip_w, img_h),
        side="right",
        groups=tuple(tuple(c) for c in columns),
        col_width=col_w,
        units=tuple(units),
        overlay=overlay_scale(img_w, img_h),
    )


def _plan_bottom(img_w: float, img_h: float, issues, font_name: str) -> DetailPlan:
    """下条带：按图宽分列，高度 = 表头 + 各行最高单元。"""
    usable = img_w - 2 * PAD
    cols = max(1, math.ceil(usable / BOTTOM_COL_MAX))
    col_w = usable / cols
    text_w = col_w - TYPE_NUM_W - NUM_GAP - 1.5 * mm
    units = _units(issues, text_w, font_name)
    rows = [list(range(r, min(r + cols, len(units)))) for r in range(0, len(units), cols)]
    row_heights = [max((units[i].height for i in row), default=TYPE_LEADING) for row in rows]
    strip_h = max(BOTTOM_MIN, HEADER_H + PAD + sum(row_heights))
    return DetailPlan(
        page_w=img_w,
        page_h=img_h + strip_h,
        image_rect=(0.0, strip_h, img_w, img_h),
        strip_rect=(0.0, 0.0, img_w, strip_h),
        side="bottom",
        groups=tuple(tuple(r) for r in rows),
        col_width=col_w,
        row_heights=tuple(row_heights),
        units=tuple(units),
        overlay=overlay_scale(img_w, img_h),
    )


# ---------------------------------------------------------------------------
# Flowable：整页绘制
# ---------------------------------------------------------------------------

class DetailPageFlowable(Flowable):
    """一页「问题明细」：图像满幅 + 矢量红框 + 徽标 + 批注条。

    整页由本 Flowable 直接绘制（每页页面尺寸可以不同），因此它同时承载
    书签信息：``afterFlowable`` 会在本页绘制完成后登记目录条目。
    """

    def __init__(
        self,
        issues,
        image_bytes: Optional[bytes],
        image_size: Tuple[int, int],
        rel_path: str,
        font_name: str,
        bookmark_key: str = "",
        bookmark_title: str = "",
    ):
        super().__init__()
        self.issues = list(issues)
        self.rel_path = rel_path
        self.font_name = font_name
        self._image_bytes = image_bytes
        self._img_w_px, self._img_h_px = image_size
        self.plan = plan_detail(
            self._img_w_px if image_bytes else None,
            self._img_h_px if image_bytes else None,
            self.issues,
            font_name,
        )
        self.width = self.plan.page_w
        self.height = self.plan.page_h
        self.hAlign = "LEFT"
        self.vAlign = "TOP"
        # 供 ReportDocTemplate.afterFlowable 登记书签 / 目录
        self.bookmark_key = bookmark_key
        self.bookmark_title = bookmark_title or rel_path
        self.bookmark_level = 0
        self.bookmark_in_toc = True

    # -- 布局 ----------------------------------------------------------
    def wrap(self, availWidth, availHeight):
        return (self.width, self.height)

    # -- 绘制 ----------------------------------------------------------
    def draw(self) -> None:
        c = self.canv
        c.saveState()
        try:
            self._draw_image(c)
            self._draw_boxes(c)
            self._draw_strip(c)
        finally:
            c.restoreState()

    def _draw_image(self, c) -> None:
        x, y, w, h = self.plan.image_rect
        if self._image_bytes is None:
            c.setFillColor(PLACEHOLDER_BG)
            c.rect(x, y, w, h, stroke=0, fill=1)
            c.setFillColor(DIM)
            c.setFont(self.font_name, 14)
            c.drawCentredString(x + w / 2, y + h / 2,
                                "页面图像不可用（PSD 未找到或无法读取）")
            return
        c.drawImage(ImageReader(BytesIO(self._image_bytes)), x, y, w, h)

    def _draw_boxes(self, c) -> None:
        if self._image_bytes is None:
            return
        plan = self.plan
        ix, iy, iw, ih = plan.image_rect
        f = plan.overlay
        badge_w, badge_h = BADGE_W * f, BADGE_H * f
        gap, num_size = BADGE_GAP * f, BADGE_NUM_SIZE * f
        sx = iw / self._img_w_px
        sy = ih / self._img_h_px
        margin = 0.8 * mm * f

        c.setLineWidth(BOX_LINE_WIDTH * f)
        c.setStrokeColor(RED)
        for idx, issue in enumerate(self.issues):
            x, y, w, h = issue.rect
            if w <= 0 or h <= 0:
                continue
            px = ix + x * sx
            py_top = iy + ih - y * sy
            box_w, box_h = w * sx, h * sy
            c.rect(px, py_top - box_h, box_w, box_h, stroke=1, fill=0)
            bx = max(ix + margin, min(px, ix + iw - badge_w - margin))
            by = py_top + gap                      # 框外上方
            if by + badge_h > iy + ih - margin:     # 上方不够 → 框外下方
                by = py_top - box_h - badge_h - gap
            if by < iy + margin:                    # 下方也不够 → 框内左上
                by = py_top - badge_h - gap
            self._draw_badge(c, bx, by, badge_w, badge_h, num_size, idx + 1)

    def _draw_badge(self, c, bx, by, badge_w, badge_h, num_size, n: int) -> None:
        c.setFillColor(colors.white)               # 白色描边：深色画面上也看得清
        c.roundRect(bx - 0.6, by - 0.6, badge_w + 1.2, badge_h + 1.2,
                    BADGE_RADIUS * 2, stroke=0, fill=1)
        c.setFillColor(RED)
        c.roundRect(bx, by, badge_w, badge_h, BADGE_RADIUS, stroke=0, fill=1)
        c.setFillColor(colors.white)
        c.setFont(self.font_name, num_size)
        c.drawCentredString(bx + badge_w / 2.0,
                            by + badge_h / 2.0 - num_size * 0.34, str(n))

    # -- 条带 ----------------------------------------------------------
    def _strip_title(self) -> str:
        return f"{self.rel_path} — 问题 {len(self.issues)} 处"

    def _draw_strip(self, c) -> None:
        plan = self.plan
        sx, sy, sw, sh = plan.strip_rect
        c.setFillColor(STRIP_BG)
        c.rect(sx, sy, sw, sh, stroke=0, fill=1)
        c.setStrokeColor(EDGE)                     # 图像与条带的分隔线
        c.setLineWidth(0.8)
        if plan.side == "right":
            c.line(sx, sy, sx, sy + sh)
        else:
            c.line(sx, sy + sh, sx + sw, sy + sh)
        self._draw_strip_header(c, sx, sy, sw, sh)
        if plan.side == "right":
            self._draw_strip_right(c, sx, sy, sh)
        else:
            self._draw_strip_bottom(c, sx, sy, sh)

    def _draw_strip_header(self, c, sx, sy, sw, sh) -> None:
        top = sy + sh - 7.4 * mm
        label = f"第 {self.canv.getPageNumber()} 页"
        c.setFont(self.font_name, PAGE_LABEL_SIZE)
        label_w = stringWidth(label, self.font_name, PAGE_LABEL_SIZE)
        c.setFillColor(DIM)
        c.drawRightString(sx + sw - PAD, top, label)

        title_w = max(10 * mm, sw - 2 * PAD - label_w - 4 * mm)
        title = fit_text(self._strip_title(), title_w, self.font_name, HEADER_SIZE)
        c.setFillColor(INK)
        c.setFont(self.font_name, HEADER_SIZE)
        c.drawString(sx + PAD, top, title)

        c.setStrokeColor(RULE)
        c.setLineWidth(0.6)
        c.line(sx, sy + sh - HEADER_H, sx + sw, sy + sh - HEADER_H)

    def _draw_strip_right(self, c, sx, sy, sh) -> None:
        plan = self.plan
        top = sy + sh - HEADER_H - 2.5 * mm
        for ci, idxs in enumerate(plan.groups):
            x = sx + PAD + ci * (plan.col_width + COL_GUTTER)
            if ci:
                c.setStrokeColor(RULE)
                c.setLineWidth(0.5)
                c.line(x - COL_GUTTER / 2, sy + PAD,
                       x - COL_GUTTER / 2, sy + sh - HEADER_H)
            y = top
            for i in idxs:
                unit = plan.units[i]
                self._draw_unit(c, x, y, unit)
                y -= unit.height

    def _draw_strip_bottom(self, c, sx, sy, sh) -> None:
        plan = self.plan
        y = sy + sh - HEADER_H - 2.5 * mm
        for ri, idxs in enumerate(plan.groups):
            for pos, i in enumerate(idxs):
                x = sx + PAD + pos * plan.col_width
                self._draw_unit(c, x, y, plan.units[i])
            y -= plan.row_heights[ri]

    def _draw_unit(self, c, x, y_top, unit: Unit) -> None:
        """单元：红底白数字 + 问题类型（一行）+ 备注（自动断行）。"""
        c.setFillColor(RED)
        c.roundRect(x, y_top - TYPE_NUM_H, TYPE_NUM_W, TYPE_NUM_H,
                    BADGE_RADIUS, stroke=0, fill=1)
        c.setFillColor(colors.white)
        c.setFont(self.font_name, TYPE_NUM_SIZE)
        c.drawCentredString(x + TYPE_NUM_W / 2.0,
                            y_top - TYPE_NUM_H / 2.0 - TYPE_NUM_SIZE * 0.34,
                            str(unit.no))

        tx = x + TYPE_NUM_W + NUM_GAP
        c.setFillColor(INK)
        c.setFont(self.font_name, TYPE_SIZE)
        c.drawString(tx, y_top - TYPE_SIZE * 0.95, unit.type)
        if unit.lines:
            c.setFillColor(NOTE_INK)
            c.setFont(self.font_name, NOTE_SIZE)
            ty = y_top - TYPE_LEADING - NOTE_SIZE * 0.95
            for line in unit.lines:
                c.drawString(tx, ty, line)
                ty -= NOTE_LEADING
