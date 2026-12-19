# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""psd-tools 图层像素与视觉边界的惰性读取。回调只持有解码器和节点。"""

from __future__ import annotations

import logging
import threading
from typing import Optional

import numpy as np
from PIL import Image
from psd_tools.constants import BlendMode, ChannelID

from mangaproof.psd import loader
from mangaproof.psd.layer_model import PixelLoader
from mangaproof.psd.layer_tree import COMPOSITE, TOPIL, TOPIL_ONLY

log = logging.getLogger(__name__)

_DECODE_ORDER = {
    TOPIL_ONLY: (TOPIL,),
    TOPIL: (TOPIL, COMPOSITE),
    COMPOSITE: (COMPOSITE, TOPIL),
}


class LayerPixels:
    def __init__(self, io_lock: threading.RLock):
        self._io_lock = io_lock

    def image_loader(self, node, mode: str, visible: bool) -> PixelLoader:
        """按图层类型延迟提取像素。文字只读预生成字形，其余路径可互相回退。"""
        def include_source(layer):
            # force 只控制矢量重绘。仅放行被隐藏的源图层，剪贴层仍按实际可见性处理。
            return layer is node or layer.is_visible()

        def composite():
            try:
                if visible:
                    return node.composite(force=True)
                return node.composite(force=True, layer_filter=include_source)
            except ImportError as exc:
                # psd-tools 的矢量合成依赖是可选的，仍可读取文件中的像素。
                raise NotImplementedError("缺少可选的图层合成组件") from exc

        def load():
            with self._io_lock:
                # 在同一图层上尝试另一条解码路径。只有全部路径正常返回
                # None 才表示无像素，任何异常均需保留到回退成功为止。
                failure = None
                for method in _DECODE_ORDER[mode]:
                    try:
                        if method == TOPIL:
                            with loader.decoding():
                                img = node.topil()
                        elif (mode == TOPIL or (not visible and node.kind == "pixel")) and getattr(
                            node, "clipping", False
                        ):
                            # 独立合成会跳过剪贴层，即使它是隐藏的兜底背景候选。
                            # 必须用其原始像素，不能把空白画布当成成功解码。
                            continue
                        else:
                            with loader.decoding():
                                img = composite()
                        if img is not None:
                            return pil_to_rgba_np(img)
                    except loader.DECODE_ERRORS as exc:
                        log.debug("图层 %s 解码失败", method, exc_info=True)
                        if failure is None:
                            # 回退时只需保留首错本身，不能让它通过栈帧留住临时像素。
                            failure = exc.with_traceback(None)
                if failure is not None:
                    raise failure
                return None

        return load

    @staticmethod
    def _is_flat_layer(node) -> bool:
        """图层是否「平坦」：无蒙版/矢量蒙版/特效/剪贴关系，
        NORMAL 混合且完全不透明。

        平坦图层的 alpha 通道即有效 alpha，视觉边界可走 alpha
        直取快路径（跳过 composite 合成管线/ICC/RGBA 转换）。
        元数据不可用时保守返回 False（回退完整提取）。
        """
        try:
            if getattr(node, "blend_mode", None) != BlendMode.NORMAL:
                return False
            if int(getattr(node, "opacity", 0)) != 255:
                return False
            if node.has_mask() or node.has_vector_mask() or node.has_effects():
                return False
            # 剪贴层：有效 alpha 由基底图层决定，通道 alpha 不准确
            if bool(getattr(node, "clipping", False)):
                return False
            # 存在剪贴关系的图层组保守回退（罕见场景，正确性优先）
            if getattr(node, "clip_layers", None):
                return False
            return True
        except (*loader.DECODE_ERRORS, AttributeError):
            log.debug("无法读取图层元数据，回退完整像素提取", exc_info=True)
            return False

    @staticmethod
    def _alpha_fast(node) -> Optional[np.ndarray]:
        """直接解码图层 alpha 通道（8/16 位），返回 (h, w) 掩码数组。

        与 psd-tools numpy_io.get_layer_data 相同的通道定位方式：
        channel_info.id == TRANSPARENCY_MASK 的通道。缺少私有属性或
        非常规位深返回 None，通道损坏交由调用方处理。
        """
        try:
            width, height = node.width, node.height
            depth, version = node._psd.depth, node._psd.version
            iterator = zip(node._record.channel_info, node._channels)
            for info, data in iterator:
                if getattr(info, "id", None) != ChannelID.TRANSPARENCY_MASK:
                    continue
                if not getattr(data, "data", b""):
                    continue
                with loader.decoding():
                    raw = data.get_data(width, height, depth, version)
                if depth == 8:
                    return np.frombuffer(raw, dtype=">u1").reshape(height, width)
                if depth == 16:
                    return np.frombuffer(raw, dtype=">u2").reshape(height, width)
                return None
            return None
        except AttributeError:
            log.debug("无法读取透明度通道，回退完整像素提取", exc_info=True)
            return None

    def bounds_loader(self, node, mode: str) -> PixelLoader | None:
        """视觉边界专用加载器：平坦图层走 alpha 直取快路径，其余 None。

        type 图层（topil_only）本身约 10ms，保持原路径；
        提取过程持 io 锁，与像素提取一致。
        """
        if mode not in (TOPIL, COMPOSITE):
            return None
        if not self._is_flat_layer(node):
            return None

        def load_alpha():
            with self._io_lock:
                return self._alpha_fast(node)

        return load_alpha


def pil_to_rgba_np(pil: Image.Image) -> np.ndarray:
    return np.asarray(pil.convert("RGBA")).copy()
