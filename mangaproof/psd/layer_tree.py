# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""按 PSD 文档顺序构建图层元数据。扫描不读取像素，也不剪掉隐藏子树。"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Iterator
from typing import Any

from mangaproof.psd.layer_model import LayerInfo, PixelLoader
from mangaproof.psd.loader import DECODE_ERRORS

log = logging.getLogger(__name__)

_REVIEWABLE_KINDS = {
    "pixel", "type", "shape", "smartobject", "solidcolorfill", "gradientfill", "patternfill",
}

COMPOSITE = "composite"
TOPIL = "topil"
TOPIL_ONLY = "topil_only"


def _visible(node: Any) -> bool:
    checker = getattr(node, "is_visible", None)
    if callable(checker):
        try:
            return bool(checker())
        except DECODE_ERRORS:
            log.debug("无法查询可见性，使用组及图层开关", exc_info=True)
    return bool(getattr(node, "visible", True))


def _walk(
    node: Any, path: str, parent: str | None, parent_visible: bool,
) -> Iterator[tuple[Any, str, str | None, bool]]:
    visible = parent_visible and _visible(node)
    if getattr(node, "kind", None) in _REVIEWABLE_KINDS:
        yield node, path, parent, visible
    if isinstance(node, Iterable):
        for index, child in enumerate(node):
            yield from _walk(child, f"{path}.{index}", path, visible)


def build_layer_tree(
    root: Any,
    make_image_loader: Callable[[Any, str, bool], PixelLoader],
    make_bounds_loader: Callable[[Any, str], PixelLoader | None],
) -> list[LayerInfo]:
    """索引按原树层级生成，跳过的组和非像素节点也占据原来的位置。"""
    layers = []
    seen_pixel = False
    for node, path, parent, visible in _walk(root, "0", None, True):
        name = str(getattr(node, "name", "") or "")
        # psd-tools 自下而上枚举，首个 pixel 即最底部像素层。
        bottom_pixel = node.kind == "pixel" and not seen_pixel
        seen_pixel = seen_pixel or bottom_pixel
        if node.kind == "type":
            mode = TOPIL_ONLY
        elif name == "bg" or bottom_pixel:
            mode = TOPIL
        else:
            mode = COMPOSITE
        left, top, right, bottom = node.bbox or (0, 0, 0, 0)
        layers.append(LayerInfo(
            id=path,
            parent_id=parent,
            name=name,
            bounds=(int(left), int(top), int(right), int(bottom)),
            visible=visible,
            layer_type=str(node.kind),
            image_mode=mode,
            image_loader=make_image_loader(node, mode, visible),
            bounds_loader=make_bounds_loader(node, mode),
        ))
    return layers


def review_layers(layers: Iterable[LayerInfo], candidate_id: str | None) -> list[LayerInfo]:
    """保留背景候选的真实可见性。解码失败仍需人工检查，以免误判为零图层通过。"""
    return [layer for layer in layers if layer.visible or layer.id == candidate_id]
