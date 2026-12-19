# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""将会话已提交的页和图层投到画布。相机和蓝框共用同一定位依据。"""

from __future__ import annotations

import logging

from PySide6.QtCore import QTimer
from PySide6.QtGui import QImage

from mangaproof.camera.centering import POSITION_FAST, layer_visual_bounds, position_bounds
from mangaproof.camera.zoom import resolve_display_ratio
from mangaproof.config.settings import Settings
from mangaproof.psd.document import PSDDocument
from mangaproof.psd.layer_model import LayerInfo
from mangaproof.review.session import TaskSession
from mangaproof.ui.viewer_widget import SOURCE_BG, SOURCE_MERGED, ViewerWidget

log = logging.getLogger(__name__)


class ReviewCanvas:
    def __init__(self, session: TaskSession, settings: Settings, viewer: ViewerWidget):
        self._session = session
        self._settings = settings
        self._viewer = viewer
        self._bounds_failed = False
        self._bg_ratio_failed = False
        self._layout = QTimer(viewer)
        self._layout.setSingleShot(True)
        self._layout.timeout.connect(self._position_page)
        # 补定位在首帧相机变更之后才排队。若用户先定位、平移或缩放，保留新视角。
        viewer.camera_changed.connect(self._layout.stop)

    @property
    def layer(self) -> LayerInfo | None:
        doc = self._viewer.document
        index = self._session.position.index
        if doc is not None and 0 <= index < len(doc.layers):
            return doc.layers[index]
        return None

    def clear(self) -> None:
        self._layout.stop()
        self._viewer.set_document(None)
        self._viewer.set_issues([])
        self._viewer.set_layer_outline(None)
        self._viewer.set_source(SOURCE_MERGED)
        camera = self._viewer.camera
        camera.center_x = camera.center_y = 0.0
        camera.zoom = 1.0

    def show_page(self, doc: PSDDocument, images: dict[str, QImage]) -> None:
        first = self._viewer.document is None
        self._bg_ratio_failed = False
        self._layout.stop()
        self._viewer.set_document(doc)
        self._viewer.set_source(SOURCE_MERGED)
        for source, image in images.items():
            self._viewer.inject_qimage(doc, source, image)
        self.refresh_outline()
        self._position_page()
        if first:
            # 首帧可能晚于任务绑定。此时才排布局补定位，后续切层、换页或设置会撤销。
            self._layout.start(0)

    def show_background(self, image: QImage) -> None:
        doc = self._viewer.document
        if self._viewer.split_mode and doc is not None:
            self._viewer.inject_qimage(doc, SOURCE_BG, image)

    def show_layer(self) -> None:
        self._layout.stop()
        self._viewer.cancel_drag()
        self.refresh_outline()
        if self._settings.auto_locate:
            self.recenter()

    def prepare_position_change(self) -> None:
        self._layout.stop()
        if not self._settings.show_layer_outline:
            # 关闭蓝框不需要等待视觉边界，取消预热也保持关闭。
            self._viewer.set_layer_outline(None)

    def refresh_outline(self) -> None:
        info = self.layer
        outline = None
        self._bounds_failed = False
        if info is not None and self._settings.show_layer_outline:
            # 透明层没有视觉蓝框。相机仍可按原始框定位。
            if self._settings.position_mode == POSITION_FAST:
                outline = position_bounds(info, POSITION_FAST)
            else:
                try:
                    outline = layer_visual_bounds(info)
                except Exception:
                    self._bounds_failed = True
                    log.exception("图层 %s 视觉边界读取失败，隐藏蓝框", info.id)
        self._viewer.set_layer_outline(outline)

    def _position_page(self) -> None:
        if self._settings.auto_locate:
            self.recenter(retry_background=False)
        else:
            self.fit_page()

    def recenter(self, *, retry_background: bool = True) -> None:
        """手动定位始终可用。零图层页按整页定位。"""
        doc, info = self._viewer.document, self.layer
        if doc is None or info is None:
            self.fit_page()
            return
        settings = self._settings
        # 查找无名背景可能触发像素解码。独立比例关闭时不要查，手动定位也用全局比例。
        enabled = settings.auto_locate and settings.bg_ratio_enabled
        bg_id = copy_id = None
        if enabled and (retry_background or not self._bg_ratio_failed):
            try:
                bg_id, copy_id = doc.bg_layer_id(), doc.bg_copy_layer_id()
            except Exception:
                # 位置已提交。回退全局比例，首帧布局回调也不能重试这次解码。
                self._bg_ratio_failed = True
                log.exception("背景图层查询失败，改用全局显示比例")
            else:
                self._bg_ratio_failed = False
        ratio = resolve_display_ratio(
            global_ratio=settings.layer_display_ratio,
            per_layer_enabled=enabled,
            bg_ratio=settings.bg_display_ratio,
            bg_copy_ratio=settings.bg_copy_display_ratio,
            layer_id=info.id,
            bg_layer_id=bg_id,
            bg_copy_layer_id=copy_id,
        )
        mode = POSITION_FAST if self._bounds_failed else settings.position_mode
        try:
            rect = position_bounds(info, mode)
        except Exception:
            self._bounds_failed = True
            log.exception("图层 %s 视觉定位失败，改用原始边框", info.id)
            rect = position_bounds(info, POSITION_FAST)
        if rect is not None:
            self._viewer.recenter_on_rect(rect, ratio)

    def fit_page(self) -> None:
        """以画布尺寸为准，不探测背景。并排时 Viewer 自动按半栏计算。"""
        doc = self._viewer.document
        if doc is None:
            return
        try:
            width, height = doc.size
        except Exception:
            log.exception("整页视角：取画布尺寸失败")
            return
        if width > 0 and height > 0:
            self._viewer.recenter_on_rect((0, 0, width, height), 1.0)
