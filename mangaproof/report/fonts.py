# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""为本次返修单解析并注册中文字体，返回可直接交给 ReportLab 的字体名。"""

from __future__ import annotations

import logging
from collections.abc import Callable
from hashlib import sha256
from io import BytesIO
from itertools import count
from pathlib import Path
from threading import Lock
from typing import Literal
from weakref import ref

from reportlab.lib.fonts import ps2tt, tt2ps
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont

try:  # reportlab >= 5
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
except ImportError:  # reportlab 4.x
    from reportlab.pdfbase.pdfmetrics import UnicodeCIDFont

from mangaproof import fonts

log = logging.getLogger(__name__)

ZH_FONT_FALLBACK = "STSong-Light"

# ReportLab 的字体表是进程级的，且同一 TTFont 不支持同时构建多个文档。
# 只在注册及 multiBuild 时持锁，图像读取、进度回调都在锁外。
REPORTLAB_LOCK = Lock()

# unregister() 会留下字体族映射。保留已登记的名字以便复用，弱引用不保留字形数据。
_owned: dict[str, ref[TTFont | UnicodeCIDFont]] = {}


def _family_state(name: str) -> Literal["available", "ready", "conflict"]:
    """登记字体会同时写入四种样式及反向映射，遇到宿主的任意一项都需换名。"""
    known = name in _owned
    try:
        family, _, _ = ps2tt(name)
    except ValueError:
        family = None
    if family is not None and (not known or family != name.lower()):
        return "conflict"

    complete = family is not None
    for bold, italic in ((0, 0), (1, 0), (0, 1), (1, 1)):
        try:
            mapped = tt2ps(name, bold, italic)
        except ValueError:
            complete = False
            continue
        if not known or mapped != name:
            return "conflict"
    return "ready" if complete else "available"


def _register(base: str, create: Callable[[str], TTFont | UnicodeCIDFont]) -> str:
    with REPORTLAB_LOCK:
        registered = set(pdfmetrics.getRegisteredFontNames())
        for index in count():
            name = f"{base}-{index}" if index else base
            family = _family_state(name)
            if family == "conflict":
                continue
            font = None
            if name in registered:
                font = _owned[name]() if name in _owned else None
                if font is None or pdfmetrics.getFont(name) is not font:
                    continue
                if family == "ready":
                    return name

            # 上次登记在字体入表后、族映射完成前失败时，复用已解析的对象重试。
            if font is None:
                font = create(name)
            try:
                pdfmetrics.registerFont(font)
            finally:
                # 族映射出错时，字体对象可能已入表。只认领实际登记成功的对象。
                accepted = (
                    name in pdfmetrics.getRegisteredFontNames()
                    and pdfmetrics.getFont(name) is font
                )
                if accepted:
                    _owned[name] = ref(font)
            if isinstance(font, UnicodeCIDFont) and hasattr(pdfmetrics, "addMapping"):
                pdfmetrics.addMapping(name, 0, 0, name)  # reportlab 4.x
            # ReportLab 可能按 PostScript 名将本次注册指向已有的其他对象。
            if not accepted or _family_state(name) != "ready":
                raise RuntimeError(f"返修单字体注册未生效：{name}")
            return name


def _register_misans(path: Path) -> str:
    # 同名文件可来自不同的启动目录，也可能被原地替换。只复用内容相同的
    # 注册结果，解析与取摘要使用同一份字节，避免重复解析大字体的字形表。
    data = path.read_bytes()
    digest = sha256(data).hexdigest()[:24]

    def create(name: str) -> TTFont:
        font = TTFont(name, BytesIO(data))
        # 原始 PostScript 名留给宿主，即使宿主在导出后才注册自己的字体。
        font.face.name += b"-" + name.encode("ascii")
        return font

    name = _register(f"MangaProof-{digest}", create)
    log.info("返修单 PDF 使用 MiSans 字体：%s", path)
    return name


def _fallback(name: str) -> UnicodeCIDFont:
    font = UnicodeCIDFont(ZH_FONT_FALLBACK)
    # 注册名和文档内的映射键要一致。PDF 中的实际字体名仍是 STSong-Light。
    font.name = font.fontName = name
    return font


def resolve_report_font(find_font: Callable[[], Path | None] | None = None) -> str:
    """每次按调用线程的路径查找 MiSans。失败只影响本次导出，下一次重试。

    两种字体都不可用时，在排版前报告注册错误，避免返回无效的字体名。
    """
    path = None
    try:
        path = (find_font or fonts.find_font_path)()
        if path is not None:
            return _register_misans(path)
        log.warning("未找到 MiSans 字体，返修单回退内置宋体")
    except Exception:
        log.warning("MiSans 字体加载失败（%s），返修单回退内置宋体", path, exc_info=True)

    return _register(f"MangaProof-{ZH_FONT_FALLBACK}", _fallback)
