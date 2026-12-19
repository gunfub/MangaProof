# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""一份 PSD 的解码与图像缓存。锁的顺序固定为文档在先，共享 LRU 在后。"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Collection
from pathlib import Path

import numpy as np

from mangaproof.psd import background, loader
from mangaproof.psd.background import BackgroundImage, BackgroundResult
from mangaproof.psd.image_cache import LayerImageCache
from mangaproof.psd.layer_model import LayerDecodeError, LayerInfo
from mangaproof.psd.layer_pixels import LayerPixels, pil_to_rgba_np
from mangaproof.psd.layer_tree import build_layer_tree

log = logging.getLogger(__name__)


class DocumentResource:
    """图层树、像素和 alpha 共用一个可重入锁，释放不能插入解码与缓存回填之间。"""

    def __init__(self, path: Path, psd, layer_cache: LayerImageCache | None):
        self.path = path
        self._cache: LayerImageCache | None = (
            layer_cache if layer_cache is not None else LayerImageCache()
        )
        self._generation = self._cache.current_generation()
        self.psd = psd if psd is not None else loader.open_psd_tools(path)
        self.io = threading.RLock()
        self._pixels = LayerPixels(self.io)
        self._merged: np.ndarray | str | None = None
        self.background: BackgroundResult | None = None
        self._bg: BackgroundImage | None = None
        self._bg_checked = False

    @property
    def size(self) -> tuple[int, int]:
        return int(self.psd.width), int(self.psd.height)

    def layer_tree(self) -> list[LayerInfo]:
        with self.io, loader.reading_metadata(self.path, "无法读取 PSD 图层"):
            return build_layer_tree(
                self.psd, self._pixels.image_loader, self._pixels.bounds_loader,
            )

    def read_layer(self, info: LayerInfo) -> np.ndarray | None:
        """查询与写入使用同一代次。保留解码异常供背景判定使用。"""
        path = str(self.path)
        with self.io:
            if self._cache is not None:
                cached = self._cache.get(path, info.id, self._generation)
                if cached is not None:
                    return cached
            # 超预算或已被逐出的背景仍由文档持有。预热和补钉复用同一份像素。
            if (
                self._bg is not None and self.background is not None
                and self.background.layer_id == info.id
            ):
                image = self._bg[2]
            else:
                image = info.decode_image()
            if image is not None and self._cache is not None:
                self._cache.put(path, info.id, image, self._generation)
            return image

    def has_merged(self) -> bool:
        return self._merged is not None

    def read_merged(self) -> np.ndarray:
        """只读文件内的合成图。仅缓存不可用原因的文本，避免 traceback 留住解码缓冲区。"""
        with self.io:
            if isinstance(self._merged, str):
                raise loader.NoCompositeError(self._merged)
            if self._merged is not None:
                return self._merged
            try:
                fast = loader.get_merged_pil_fast(self.path, expect_size=self.size)
                if fast is not None:
                    self._merged = np.asarray(fast).copy()
                else:
                    self._merged = pil_to_rgba_np(loader.get_merged_pil(self.psd))
            except loader.NoCompositeError as exc:
                self._merged = str(exc)
                raise
            except loader.DECODE_ERRORS as exc:
                self._merged = str(exc) or type(exc).__name__
                raise loader.NoCompositeError(self._merged) from exc
            return self._merged

    def has_bg(self) -> bool:
        return self._bg_checked

    def probe_background(self, layers: Collection[LayerInfo]) -> BackgroundResult:
        """扫描只留判定结果。提取背景时复用本次探测的像素，即使超出 LRU 预算。"""
        with self.io:
            if self._bg_checked:
                self.background, self._bg = background.read_background(layers, self.read_layer)
            else:
                self.background = background.resolve_background(layers, self.read_layer)
            return self.background

    def background_image(
        self, select: Callable[[], LayerInfo | None], *, prepare: bool = False,
    ) -> BackgroundImage | None:
        """一次读取覆盖候选选择和像素发布。后台失败保留结果，释放后允许重试。"""
        if self._bg_checked:
            # 已在后台读取时，绘制线程仍可先使用 merged。
            return self._bg
        with self.io:
            if self._bg_checked:
                return self._bg
            self._bg_checked = True
            completed = False
            try:
                info = select()
                if info is not None and self._bg is None:
                    try:
                        image = self.read_layer(info)
                    except LayerDecodeError as exc:
                        # 探测成功后像素可能被 LRU 逐出。
                        self.background = BackgroundResult(info.id, error=str(exc))
                    else:
                        if image is not None:
                            self._bg = (info.bounds[0], info.bounds[1], image)
            except loader.PSDReadError:
                if not prepare:
                    raise
                # 首次访问可能触发第三方图层树、bbox 等惰性解析。
                log.warning("无法预加载背景图层：%s", self.path.name, exc_info=True)
                self.background = BackgroundResult(error="背景图层解析失败")
                completed = True
            else:
                completed = True
            finally:
                # 在途标记只在正常结束或已发布可恢复失败时保留。
                self._bg_checked = completed
            return self._bg

    def _reset_images(self) -> None:
        self._merged = self._bg = None
        self._bg_checked = False
        if self.background is not None and self.background.error:
            self.background = None

    def release(self) -> None:
        """释放后仍可通过此文档重新读取和缓存。"""
        with self.io:
            self._reset_images()
            if self._cache is not None:
                self._cache.drop(str(self.path), self._generation)

    def try_release(self, *, evict: bool) -> bool:
        """UI 忙时跳过。完整驱逐后，预加载线程持有的旧引用不得再写共享缓存。"""
        if not self.io.acquire(blocking=False):
            return False
        try:
            if evict:
                self.release()
                self._cache = None
            else:
                self._reset_images()
            return True
        finally:
            self.io.release()
