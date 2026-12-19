# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""PSD 文件扫描与打开（需求 §4、§5、§59）。

- 文件夹扫描：自然排序（需求 §5.2）；
- PSD 解析：每个 PSD 尽量只解析一次（需求 §59）；
- Original 严格使用 PSD 自身 merged image，绝不重新合成（需求 §2.3）。
"""

from __future__ import annotations

import logging
import struct
import zlib
from collections.abc import Iterator
from concurrent.futures import CancelledError
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import List

from mangaproof.utils import hashing as _hashing
from mangaproof.utils.natural_sort import natural_sorted

log = logging.getLogger("mangaproof.psd.loader")

SUPPORTED_SUFFIXES = (".psd", ".psb")

# Pillow、psd-tools 解析截断的数据、无效通道及不支持的格式时会抛出这些异常。
# 仅在读取数据的边界使用。取消、内存不足和意外程序错误不能触发第二次解码。
DECODE_ERRORS = (OSError, EOFError, ValueError, NotImplementedError, struct.error, zlib.error)


class PSDReadError(Exception):
    """PSD 无法读取。"""


class NoCompositeError(Exception):
    """PSD 不包含可用的 merged/composite image（需求 §61，禁止 fallback 合成）。"""


@contextmanager
def reading_metadata(path: Path, message: str) -> Iterator[None]:
    """仅包裹 psd-tools 打开和惰性元数据读取，统一报告损坏的文档。

    组分隔符和形状边框等损坏可能分别表现为类型、索引或属性错误。
    中断、资源不足和运行环境故障必须交给外层任务处理。
    """
    try:
        yield
    except (CancelledError, MemoryError, RuntimeError, ImportError, PSDReadError):
        raise
    except Exception as exc:
        log.exception("%s：%s", message, path)
        raise PSDReadError(f"{message}：{path.name}") from exc


def is_psd_file(path: Path) -> bool:
    return path.is_file() and path.suffix.lower() in SUPPORTED_SUFFIXES


def scan_psd_files(folder: Path, recursive: bool = False) -> List[Path]:
    """扫描文件夹中的 PSD/PSB，按自然排序返回（需求 §5.2）。"""
    if recursive:
        files = [
            p
            for p in folder.rglob("*")
            if is_psd_file(p) and ".mangaproof" not in p.name
        ]
    else:
        files = [p for p in folder.iterdir() if is_psd_file(p)]
    return natural_sorted(files)


def file_size(path: Path) -> int:
    return _hashing.file_size(path)


def file_sha256(path: Path, chunk_size: int = 1024 * 1024) -> str:
    """流式计算完整 SHA-256（避免一次性读入内存）。

    保留此入口兼容已有调用方。任务持久化与独立安装器共用
    :mod:`mangaproof_shared.hashing`，避免为校验文件而加载 PSD 解码依赖。
    """
    return _hashing.file_sha256(path, chunk_size)


@contextmanager
def decoding() -> Iterator[None]:
    """按需启用可选加速。仅处理初始化失败，读取本身的错误由调用方处理。"""
    with ExitStack() as stack:
        try:
            from mangaproof import psd_accel

            stack.enter_context(psd_accel.prediction_scope())
        except (ImportError, OSError, RuntimeError):
            log.warning("无法启用 PSD 解码加速，继续使用原实现", exc_info=True)
        yield


def open_psd_tools(path: Path):
    """用 psd-tools 打开 PSD（惰性解析），失败抛 PSDReadError。"""
    from psd_tools import PSDImage

    with reading_metadata(path, "无法读取该 PSD 文件"):
        return PSDImage.open(path)


def get_merged_pil(psd):
    """返回 PSD 自带的 merged/composite 图像（PIL）。

    若 PSD 不含 merged image，抛 NoCompositeError。
    绝不调用 psd.composite() 重新合成（需求 §2.3）。
    """
    try:
        with decoding():
            img = psd.topil()
    except (*DECODE_ERRORS, IndexError, KeyError) as exc:
        raise NoCompositeError(str(exc) or type(exc).__name__) from exc
    if img is None:
        raise NoCompositeError(
            "该 PSD 不包含可用的 merged/composite image，"
            "本程序无法提供 Original 显示。"
        )
    return img


def get_merged_pil_fast(path: Path, expect_size=None):
    """C 路径：Pillow 原生解码 PSD 自带 composite（约 7× 快于 psd-tools）。

    psd-tools 的 RLE 解压是纯 Python 实现（持 GIL），是 merged 提取的
    主要耗时点；Pillow 的 PSD 解码器走 C 代码，且只读取文件存储的
    合层数据、不重新合成（满足需求 §2.3）。

    校验尺寸与异常兜底：文件缺失/损坏/尺寸不符/PSB 等场景返回 None，
    由调用方回退 psd-tools 纯 Python 路径。
    """
    from PIL import Image

    try:
        with Image.open(path) as img:
            if expect_size is not None and (img.width, img.height) != tuple(expect_size):
                log.debug(
                    "Pillow 合成图尺寸不符，回退 psd-tools：%s（%s，预期 %s）",
                    path, img.size, expect_size,
                )
                return None
            return img.convert("RGBA")
    except (*DECODE_ERRORS, SyntaxError):
        log.debug("Pillow 无法读取合成图，回退 psd-tools：%s", path, exc_info=True)
        return None
