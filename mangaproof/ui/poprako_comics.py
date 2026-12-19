# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""排序中的模态进度窗和带匹配率、高亮区间的作品下拉框。"""

from __future__ import annotations

import html
import math
import time
from typing import Optional

from PySide6.QtCore import QRectF, QSignalBlocker, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QTextDocument
from PySide6.QtWidgets import (
    QApplication, QDialog, QLabel, QProgressBar, QStyle, QStyledItemDelegate,
    QStyleOptionComboBox, QStyleOptionViewItem, QStylePainter, QVBoxLayout, QWidget,
)

from mangaproof.poprako.title_match import RankedComic
from mangaproof.ui.poprako_page import GUTTER, SyncCombo
from mangaproof.ui.theme import COLOR_PASS, COLOR_TEXT, COLOR_TEXT_DIM

SCORE_WIDTH = 44
SCORE_GAP = 8
MIN_PROGRESS_VISIBLE = 0.45
SPANS_ROLE = int(Qt.ItemDataRole.UserRole) + 21
SCORE_ROLE = int(Qt.ItemDataRole.UserRole) + 22


def _rich_title(text: str, span: Optional[tuple[int, int]],
                base_color: str = COLOR_TEXT,
                highlight: str = COLOR_PASS) -> str:
    """把标题渲染成富文本：``span`` 区间的字标绿（2026-10-20 决策：B 方案）。"""
    body = html.escape(text or "")
    if not span or span[1] <= span[0]:
        return f'<span style="color:{base_color}">{body}</span>'
    start = max(0, min(int(span[0]), len(text)))
    end = max(start, min(int(span[1]), len(text)))
    parts = [
        f'<span style="color:{base_color}">{html.escape(text[:start])}</span>',
        f'<span style="color:{highlight}">{html.escape(text[start:end])}</span>',
        f'<span style="color:{base_color}">{html.escape(text[end:])}</span>',
    ]
    return "".join(parts)


def percent_text(score: float) -> str:
    """匹配度 → 百分数文案：**四舍五入到个位**（0.945 → 95%，不用银行的四舍六入五成双）。"""
    value = max(0.0, min(1.0, float(score)))
    return f"{int(math.floor(value * 100 + 0.5))}%"


def _paint_scored_text(painter, rect, font, text: str,
                       span: Optional[tuple[int, int]],
                       score: Optional[float],
                       base_color: str,
                       reserve: bool = False) -> None:
    """画一行「94% 作品名」：百分数在 ``SCORE_WIDTH`` 的预留区里**右对齐**，
    作品名紧跟着**左对齐**；命中字仍旧标绿（2026-10-21 需求方）。

    ``score=None``（占位项 / 未排序）时不画百分数；``reserve=True`` 时仍让出
    那一段，占位项的名字才能和真实作品名对齐。
    """
    painter.save()
    painter.setClipRect(rect)
    left = rect.left()
    if score is not None or reserve:
        if score is not None:
            color = "#ffffff" if base_color == "#ffffff" else COLOR_PASS
            painter.setPen(QColor(color))
            painter.drawText(
                QRectF(left, rect.top(), SCORE_WIDTH, rect.height()).toRect(),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                percent_text(score),
            )
        left += SCORE_WIDTH + SCORE_GAP

    document = QTextDocument()
    document.setDefaultFont(font)
    document.setDocumentMargin(0)
    document.setHtml(_rich_title(text, span, base_color=base_color))
    width = max(10, int(rect.right() - left))
    document.setTextWidth(width)
    top = rect.top() + max(0.0, (rect.height() - document.size().height()) / 2.0)
    painter.translate(left, top)
    document.drawContents(painter, QRectF(0, 0, width, rect.height()))
    painter.restore()


class _MatchDelegate(QStyledItemDelegate):
    """下拉行富文本渲染：「匹配率 + 名字」，命中字标绿。

    QComboBox 的默认 delegate 只画纯文本，所以要自己画：先用 ``CE_ItemViewItem``
    交给样式系统画背景/选中态（**不带文字**），再把「百分数 + 富文本标题」
    画到同一矩形里（2026-10-21：匹配率从下面单独一行挪到名字前面）。
    """

    scored = False

    def paint(self, painter, option, index) -> None:   # noqa: D102（Qt 命名）
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        opt.text = ""                                  # 背景交给样式，文字我们自己画
        style = opt.widget.style() if opt.widget is not None else QApplication.style()
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, opt.widget)

        text = str(index.data(Qt.ItemDataRole.DisplayRole) or "")
        span = index.data(SPANS_ROLE)
        score = index.data(SCORE_ROLE)
        selected = bool(opt.state & QStyle.StateFlag.State_Selected)
        base_color = "#ffffff" if selected else COLOR_TEXT
        _paint_scored_text(
            painter,
            opt.rect.adjusted(6, 0, -6, 0),
            opt.font,
            text,
            span if isinstance(span, tuple) else None,
            float(score) if isinstance(score, (int, float)) else None,
            base_color,
            reserve=self.scored,
        )

    def sizeHint(self, option, index) -> QSize:        # noqa: D102（Qt 命名）
        size = super().sizeHint(option, index)
        if self.scored:
            size.setWidth(size.width() + SCORE_WIDTH + SCORE_GAP)
        size.setHeight(max(24, size.height()))
        return size


class ComicCombo(SyncCombo):
    """作品下拉：**收起时**也画「94% 名字」。

    ``setItemDelegate`` 只作用于展开的列表；收起后的脸面由 ``QComboBox`` 用样式
    自己画纯文本。既然匹配度已经并进这一行，收起时也必须看得到 —— 否则选完
    作品，匹配率就"消失"了。
    """

    def __init__(self):
        super().__init__()
        self._delegate = _MatchDelegate(self.view())
        self.view().setItemDelegate(self._delegate)

    def reset(self, placeholder: str) -> None:
        self._delegate.scored = False
        with QSignalBlocker(self):
            self.clear()
            self.addItem(placeholder, None)

    def set_entries(
        self, entries: list[RankedComic], task_title: str, last_id: str, *, ranked: bool,
    ) -> None:
        self._delegate.scored = ranked
        with QSignalBlocker(self):
            self.clear()
            self.addItem("请选择作品" if entries else "（该项目集下没有作品）", None)
            for index, entry in enumerate(entries, start=1):
                comic = entry.comic
                suffix = "（上次）" if last_id and comic.id == last_id else ""
                self.addItem(comic.title + suffix, comic.id)
                if ranked:
                    self.setItemData(index, entry.span, SPANS_ROLE)
                    self.setItemData(index, float(entry.score), SCORE_ROLE)
                tip = f"与任务名「{task_title}」的匹配度 {entry.score:.2f}" if ranked else "未参与排序"
                self.setItemData(index, tip, Qt.ItemDataRole.ToolTipRole)
        self.update()

    def paintEvent(self, event) -> None:               # noqa: N802（Qt 命名）
        painter = QStylePainter(self)
        opt = QStyleOptionComboBox()
        self.initStyleOption(opt)
        text = opt.currentText
        opt.currentText = ""                           # 文字自己画
        painter.drawComplexControl(QStyle.ComplexControl.CC_ComboBox, opt)

        rect = self.style().subControlRect(
            QStyle.ComplexControl.CC_ComboBox, opt,
            QStyle.SubControl.SC_ComboBoxEditField, self,
        )
        index = self.currentIndex()
        span = self.itemData(index, SPANS_ROLE) if index >= 0 else None
        score = self.itemData(index, SCORE_ROLE) if index >= 0 else None
        base_color = COLOR_TEXT if self.isEnabled() else COLOR_TEXT_DIM
        _paint_scored_text(
            painter, rect, self.font(), text,
            span if isinstance(span, tuple) else None,
            float(score) if isinstance(score, (int, float)) else None,
            base_color,
            reserve=self._delegate.scored,
        )


class ComicsProgress(QDialog):
    """作品"读取 → 匹配 → 排序"的模态进度窗（不可取消，2026-10-20 决策）。"""

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setWindowTitle("正在整理作品列表")
        self.setModal(True)
        self._started = time.monotonic()
        self.setFixedWidth(420)
        self.setMinimumHeight(170)      # 进度条回到主题默认高度（28px）后留够空间

        layout = QVBoxLayout(self)
        layout.setContentsMargins(GUTTER, GUTTER, GUTTER, GUTTER)
        layout.setSpacing(12)

        self._label = QLabel("正在读取作品…")
        self._label.setWordWrap(True)
        layout.addWidget(self._label)

        # 与主程序「载入 PSD」的 QProgressDialog 同一种样式：主题默认高度 + 显示文字，
        # 不再自己压成 10px 细条（2026-10-21 需求方：两个进度条统一）
        self._bar = QProgressBar()
        self._bar.setRange(0, 0)
        layout.addWidget(self._bar)

        hint = QLabel("完成后即可选择作品；这一步不会修改任何数据。")
        hint.setWordWrap(True)
        hint.setStyleSheet(f"color: {COLOR_TEXT_DIM};")
        layout.addWidget(hint)

    def set_phase(self, done: int, total: int, text: str) -> None:
        self._label.setText(text)
        if total > 0:
            self._bar.setRange(0, total)
            self._bar.setValue(max(0, min(done, total)))
        else:
            self._bar.setRange(0, 0)

    def finish(self) -> None:
        # 以进度窗为定时器上下文，父窗口销毁后不再执行回调。
        remaining = MIN_PROGRESS_VISIBLE - (time.monotonic() - self._started)
        if remaining > 0:
            QTimer.singleShot(int(remaining * 1000) + 10, self, self.accept)
        else:
            self.accept()

    def reject(self) -> None:
        # 匹配和排序不可取消，Esc 不能提前解锁下拉框。
        pass

    def done(self, result: int) -> None:
        super().done(result)
        self.deleteLater()
