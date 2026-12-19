# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""PSD 文件扫描与打开（需求 §4、§5、§59）。

- 文件夹扫描：自然排序（需求 §5.2）；
- PSD 解析：每个 PSD 尽量只解析一次（需求 §59）；
- Original 严格使用 PSD 自身 merged image，绝不重新合成（需求 §2.3）。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import List

from mangaproof.utils import hashing as _hashing
from mangaproof.utils.natural_sort import natural_sorted

log = logging.getLogger("mangaproof.psd.loader")

SUPPORTED_SUFFIXES = (".psd", ".psb")


class PSDReadError(Exception):
    """PSD 无法读取。"""


class NoCompositeError(Exception):
    """PSD 不包含可用的 merged/composite image（需求 §61，禁止 fallback 合成）。"""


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


def ensure_decoder() -> None:
    """仅在使用 psd-tools 解码时初始化可选加速，扫描和哈希无需此依赖。"""
    try:
        from mangaproof import psd_accel

        psd_accel.patch_psd_tools()
    except (ImportError, OSError, RuntimeError):
        log.warning("无法启用 PSD 解码加速，继续使用原实现", exc_info=True)


def open_psd_tools(path: Path):
    """用 psd-tools 打开 PSD（惰性解析），失败抛 PSDReadError。"""
    from psd_tools import PSDImage

    ensure_decoder()
    try:
        return PSDImage.open(path)
    except Exception as exc:
        log.exception("无法读取该 PSD 文件：%s", path)
        raise PSDReadError(f"无法读取该 PSD 文件：{path.name}") from exc


def get_merged_pil(psd):
    """返回 PSD 自带的 merged/composite 图像（PIL）。

    若 PSD 不含 merged image，抛 NoCompositeError。
    绝不调用 psd.composite() 重新合成（需求 §2.3）。
    """
    ensure_decoder()
    try:
        img = psd.topil()
    except Exception as exc:
        raise NoCompositeError(str(exc)) from exc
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
                return None
            return img.convert("RGBA")
    except Exception:
        return None
