# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""为本次返修单解析并注册中文字体，返回可直接交给 ReportLab 的字体名。"""

from __future__ import annotations

import logging
from collections.abc import Callable
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from threading import Lock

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


def _register_misans(path: Path) -> str:
    # 同名文件可来自不同的启动目录，也可能被原地替换。只复用内容相同的
    # 注册结果，解析与取摘要使用同一份字节，避免重复解析大字体的字形表。
    data = path.read_bytes()
    digest = sha256(data).hexdigest()[:24]
    name = f"MiSans-{digest}"
    with REPORTLAB_LOCK:
        registered = pdfmetrics.getRegisteredFontNames()
        if name in registered:
            return name
        font = TTFont(name, BytesIO(data))
        # ReportLab 还会按 PostScript 名合并字体。遇到同名字体的其他版本时，
        # 单独命名新字体的 PDF 资源，防止实际嵌入先注册的版本。
        for other_name in registered:
            other = pdfmetrics.getFont(other_name)
            if isinstance(other, TTFont) and other.face.name == font.face.name:
                font.face.name += b"-" + digest.encode("ascii")
                break
        pdfmetrics.registerFont(font)
    log.info("返修单 PDF 使用 MiSans 字体：%s", path)
    return name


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

    with REPORTLAB_LOCK:
        if ZH_FONT_FALLBACK not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(UnicodeCIDFont(ZH_FONT_FALLBACK))
            if hasattr(pdfmetrics, "addMapping"):  # reportlab 4.x
                pdfmetrics.addMapping(ZH_FONT_FALLBACK, 0, 0, ZH_FONT_FALLBACK)
        return ZH_FONT_FALLBACK
