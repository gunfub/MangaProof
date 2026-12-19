# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""单份 PSD 的只读外观，协调可监制图层、背景判定与按需图像读取。"""

from __future__ import annotations

import logging
from pathlib import Path

import numpy as np

from mangaproof.psd import background
from mangaproof.psd.image_cache import LayerImageCache
from mangaproof.psd.layer_model import LayerDecodeError, LayerInfo
from mangaproof.psd.layer_pixels import pil_to_rgba_np as pil_to_rgba_np
from mangaproof.psd.layer_tree import review_layers
from mangaproof.psd.loader import NoCompositeError
from mangaproof.psd.resources import DocumentResource

log = logging.getLogger(__name__)
BG_COPY_LAYER_NAMES = background.BG_COPY_LAYER_NAMES


class PSDDocument:
    def __init__(
        self,
        path: Path,
        psd=None,
        layer_cache: LayerImageCache | None = None,
    ):
        self.path = Path(path)
        self._resource = DocumentResource(self.path, psd, layer_cache)
        self._layers: list[LayerInfo] | None = None
        # 查询表保留原顺序与隐藏图层，背景判定始终以全集为准。
        self._layer_by_id: dict[str, LayerInfo] = {}
        self._all_layers_warmed = False

    @property
    def psd(self):
        return self._resource.psd

    @property
    def size(self) -> tuple[int, int]:
        return self._resource.size

    @property
    def name(self) -> str:
        return self.path.name

    def has_merged(self) -> bool:
        """merged image 是否已提取（或已确认不可用）。"""
        return self._resource.has_merged()

    def merged_np(self) -> np.ndarray:
        """PSD 自带的合成图（RGBA），无法读取时抛出已缓存的异常。"""
        result = self._resource.read_merged()
        if isinstance(result, NoCompositeError):
            raise NoCompositeError(str(result)) from result
        if isinstance(result, Exception):
            raise result
        return result

    def prepare_images(self) -> None:
        """后台预加载。合成图失败不影响独立的背景图读取。"""
        with self._resource.io:
            self.prepare_merged()
            self.prepare_bg()

    def prepare_merged(self) -> None:
        """阶段 A 只提取合成图。前台通过 merged_np 读取原始错误。"""
        result = self._resource.read_merged()
        if isinstance(result, Exception):
            log.warning("无法预加载合成图：%s", self.name, exc_info=result)

    def prepare_bg(self) -> None:
        """阶段 B 提取背景图，后台失败可通过 bg_error 查询。"""
        self._resource.background_image(self._select_background, prepare=True)

    def build_layers(self) -> list[LayerInfo]:
        """建全量索引后再过滤隐藏层。普通页面的逐页扫描不解析背景像素。"""
        with self._resource.io:
            infos = self._resource.layer_tree()
            self._layer_by_id = {info.id: info for info in infos}
            if background.needs_hidden_probe(infos):
                self._resource.probe_background(infos)
            result = self._resource.background
            self._layers = review_layers(infos, result.candidate_id if result else None)
            return self._layers

    def _ensure_layers(self) -> list[LayerInfo]:
        if self._layers is None:
            with self._resource.io:
                if self._layers is None:
                    return self.build_layers()
        return self._layers

    @property
    def layers(self) -> list[LayerInfo]:
        return self._ensure_layers()

    def layer_by_id(self, layer_id: str) -> LayerInfo | None:
        self._ensure_layers()
        return self._layer_by_id.get(layer_id)

    def layer_image(self, layer_id: str) -> np.ndarray | None:
        """图层自身坐标系下的 RGBA。普通读取失败返回 None。"""
        with self._resource.io:
            info = self.layer_by_id(layer_id)
            if info is None:
                return None
            try:
                return self._resource.read_layer(info)
            except LayerDecodeError:
                return None

    def bg_layer_id(self) -> str | None:
        # 已发布的结果不可变，UI 查询无需等待其他图层的解码。缺失时再加锁复查。
        result = self._resource.background
        if result is not None:
            return result.layer_id
        with self._resource.io:
            if self._resource.background is None and self._layers is None:
                self.build_layers()
            result = self._resource.background
            if result is None:
                result = self._resource.probe_background(self._layer_by_id.values())
            return result.layer_id

    def _select_background(self) -> LayerInfo | None:
        layer_id = self.bg_layer_id()
        return self._layer_by_id.get(layer_id) if layer_id is not None else None

    def resolved_bg_layer_id(self) -> str | None:
        """只读已解析的背景 id，供 UI 钉住缓存，不触发提取。"""
        result = self._resource.background
        return result.layer_id if result else None

    @property
    def bg_error(self) -> str | None:
        """最近一次背景解码失败的提示，尚未探测或正常无背景时为 None。"""
        result = self._resource.background
        return result.error if result else None

    def bg_copy_layer_id(self) -> str | None:
        return background.bg_copy_layer_id(self.layers)

    def bg_image(self) -> background.BackgroundImage | None:
        """背景图层在世界坐标中的偏移和图层自身的 RGBA 像素。"""
        return self._resource.background_image(self._select_background)

    def has_bg(self) -> bool:
        """是否已尝试提取背景图（含提取中、无背景和失败）。"""
        return self._resource.has_bg()

    def mark_all_layers_warmed(self) -> None:
        """标记全图层视觉边界预热已完成（失败图层不再重试）。"""
        self._all_layers_warmed = True

    @property
    def all_layers_warmed(self) -> bool:
        return self._all_layers_warmed

    def release_images(self) -> None:
        """只释放合成图和背景图，保留图层树与 LRU。后台忙时跳过。"""
        self._resource.try_release(evict=False)

    def try_evict(self) -> bool:
        """从共享缓存移除并解绑此文档。后台提取仍在进行时返回 False，稍后重试。"""
        return self._resource.try_release(evict=True)

    def release(self) -> None:
        """等待在途读取完成，释放大图和本档在共享 LRU 中的条目（含钉住项）。"""
        self._resource.release()
