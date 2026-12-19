# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""背景图层判定（需求 §24、§87）。候选集包含隐藏图层，按文档顺序自下而上。"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass

import numpy as np

from mangaproof.psd.layer_model import LayerDecodeError, LayerInfo

BG_COPY_LAYER_NAMES = ("bg 拷贝", "bg copy")
BackgroundImage = tuple[int, int, np.ndarray]


def bg_copy_layer_id(layers: Iterable[LayerInfo]) -> str | None:
    """独立显示比例只按拷贝层名称匹配，不读像素、不做兜底。"""
    return next((i.id for i in layers if i.name.lower() in BG_COPY_LAYER_NAMES), None)


def needs_hidden_probe(layers: Collection[LayerInfo]) -> bool:
    """逐页扫描只在存在隐藏的 bg 或最底部有面积的层被隐藏时读像素。"""
    if any(not layer.visible and layer.name == "bg" for layer in layers):
        return True
    return next((not layer.visible for layer in layers if layer.width and layer.height), False)


@dataclass(frozen=True)
class BackgroundResult:
    candidate_id: str | None = None
    error: str | None = None

    @property
    def layer_id(self) -> str | None:
        """只有成功解码的候选才能作为对比基准。"""
        return self.candidate_id if self.error is None else None


def resolve_background(
    layers: Collection[LayerInfo],
    read_image: Callable[[LayerInfo], np.ndarray | None],
) -> BackgroundResult:
    """只查询候选时不额外保留大图。"""
    return read_background(layers, read_image)[0]


def read_background(
    layers: Collection[LayerInfo],
    read_image: Callable[[LayerInfo], np.ndarray | None],
) -> tuple[BackgroundResult, BackgroundImage | None]:
    """精确小写 bg 优先，再查最底部有像素的层。失败时禁止猜测另一个基准。"""
    for named in (True, False):
        for layer in layers:
            if (layer.name == "bg") != named or not layer.width or not layer.height:
                continue
            try:
                image = read_image(layer)
            except LayerDecodeError as exc:
                return BackgroundResult(layer.id, error=str(exc)), None
            # 延续原有口径，背景判断只要求存在像素数据。透明度由视觉边界处理。
            if image is not None and image.size:
                return BackgroundResult(layer.id), (layer.bounds[0], layer.bounds[1], image)
    return BackgroundResult(), None
