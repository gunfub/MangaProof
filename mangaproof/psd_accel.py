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

PSD 服务只在读取像素时使用 prediction_scope()。仅显式调用
patch_psd_tools() 的宿主会启用进程级加速。
"""

from __future__ import annotations

import ctypes
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import cache
from pathlib import Path
from threading import Lock, local
from types import ModuleType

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


class _PredictionDecoder:
    """psd-tools 的 decompress 直接调用模块全局函数，未提供解码器参数。

    同一入口的并发读者共享计数，线程内按嵌套层数启用加速。每次安装单独
    保存当时的宿主实现，外部持有的旧入口不会随下一轮读取重新启用。
    """

    def __init__(self, compression: ModuleType, original: Callable[..., bytes], lib: ctypes.CDLL):
        self.compression = compression
        self.original = original
        self.lib = lib
        self.thread = local()
        self.users = 0
        self.permanent = False

    def __call__(self, *args, **kwargs) -> bytes:
        if self.permanent or getattr(self.thread, "depth", 0):
            return self._decode(*args, **kwargs)
        return self.original(*args, **kwargs)

    def _decode(self, data: bytes, w: int, h: int, depth: int) -> bytes:
        if depth not in (8, 16):
            return self.original(data, w, h, depth)
        size = w * h * (depth // 8)
        if len(data) < size:
            raise ValueError("insufficient data")
        out = bytearray(size)
        decode = self.lib.mp_delta_decode_8 if depth == 8 else self.lib.mp_delta_decode_16
        decode(data, w, h, (ctypes.c_char * size).from_buffer(out))
        return bytes(out)


def _install_decoder(*, permanent: bool = False) -> _PredictionDecoder | None:
    """在初始化锁内取得或安装当前入口。"""
    lib = _load_library()
    if lib is None:
        return None
    try:
        import psd_tools.compression as comp

        current = comp.decode_prediction
    except (ImportError, AttributeError):
        log.warning("psd-tools 预测解码不可用，跳过加速", exc_info=True)
        return None
    # 宿主的临时替换可能在最后一个读者退出后写回旧入口。旧别名必须保持失效。
    if isinstance(current, _PredictionDecoder) and (current.users or current.permanent):
        decoder = current
    else:
        decoder = _PredictionDecoder(comp, current, lib)
    if permanent:
        decoder.permanent = True
    else:
        decoder.thread.depth = getattr(decoder.thread, "depth", 0) + 1
        decoder.users += 1
    if decoder is not current:
        if getattr(comp, "decode_prediction", None) is not current:
            return None
        comp.decode_prediction = decoder
    return decoder


@contextmanager
def prediction_scope() -> Iterator[None]:
    """临时加速当前线程的预测解码。只在进入和退出时加锁。"""
    with _init_lock:
        decoder = _install_decoder()
    try:
        yield
    finally:
        if decoder is not None:
            with _init_lock:
                decoder.thread.depth -= 1
                decoder.users -= 1
                comp = decoder.compression
                if not decoder.users and not decoder.permanent:
                    if getattr(comp, "decode_prediction", None) is decoder:
                        comp.decode_prediction = decoder.original
                    # 宿主连续写回旧入口时，避免失效别名的回退链不断增长。
                    if isinstance(decoder.original, _PredictionDecoder):
                        decoder.original = decoder.original.original


def patch_psd_tools() -> bool:
    """兼容显式请求进程级加速的调用者。可在临时作用域中启用，重复调用复用入口。"""
    with _init_lock:
        return _install_decoder(permanent=True) is not None
