# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""psd-tools 解码加速的运行时补丁（需求：预加载/提取提速）。

- RLE 解压核心：psd-tools 1.18 官方 wheel 已自带 Cython `_rle` 扩展
  （三平台均含编译产物，实测 50MB 通道仅 5ms），无需补丁；
- 本模块补丁 `decode_prediction`（ZIP_WITH_PREDICTION）：原
  `_delta_decode` 为逐像素纯 Python 循环（50MB 通道约 1s），
  纯 C 循环实现 8/16 位（实测约 200× 加速）；32 位回退原实现；
- 原生扩展（纯 C + ctypes，无需 Python.h）缺失时自动回退原实现，
  功能不受影响，仅速度下降。

由 PSD 服务在首次解码前显式调用 patch_psd_tools()，重复调用复用安装结果。
"""

from __future__ import annotations

import ctypes
import logging
from functools import cache
from pathlib import Path
from threading import Lock

from mangaproof.utils.platform import is_windows

log = logging.getLogger("mangaproof.psd_accel")

# cache 本身允许并发首次调用重复执行，探测和安装共用同一把锁。
_init_lock = Lock()


@cache
def _load_library() -> ctypes.CDLL | None:
    name = "_psd_fast.pyd" if is_windows() else "_psd_fast.so"
    try:
        lib = ctypes.CDLL(str(Path(__file__).resolve().parent / name))
        for decode in (lib.mp_delta_decode_8, lib.mp_delta_decode_16):
            decode.argtypes = [
                ctypes.c_char_p, ctypes.c_longlong, ctypes.c_longlong, ctypes.c_char_p,
            ]
            decode.restype = None
        return lib
    except (OSError, AttributeError, TypeError):
        log.info("PSD 解码加速扩展不可用，使用 psd-tools 原实现")
        return None


def is_accel_available() -> bool:
    """探测原生扩展，不安装补丁。"""
    with _init_lock:
        return _load_library() is not None


def patch_psd_tools() -> bool:
    """启用进程级预测解码加速。首次探测和安装后复用结果，包括缺少扩展时。"""
    with _init_lock:
        return _install_decoder()


@cache
def _install_decoder() -> bool:
    lib = _load_library()
    if lib is None:
        return False
    try:
        import psd_tools.compression as comp

        original = comp.decode_prediction
    except (ImportError, AttributeError):
        log.warning("psd-tools 预测解码不可用，跳过加速", exc_info=True)
        return False

    # 先绑定库与回退函数，再一次性替换入口。解码本身不持初始化锁。
    def decode_prediction(data: bytes, w: int, h: int, depth: int) -> bytes:
        if depth not in (8, 16):
            return original(data, w, h, depth)
        size = w * h * (depth // 8)
        if len(data) < size:
            raise ValueError("insufficient data")
        out = bytearray(size)
        decode = lib.mp_delta_decode_8 if depth == 8 else lib.mp_delta_decode_16
        decode(data, w, h, (ctypes.c_char * size).from_buffer(out))
        return bytes(out)

    comp.decode_prediction = decode_prediction
    log.info("已应用 PSD 解码加速（ZIP 预测 C 解码）")
    return True
