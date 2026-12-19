# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""从公开打开入口加载轻量文档。仅替换耗时的 PSD 解析，仍使用真实任务和保存路径。"""

import time
from unittest.mock import patch

import numpy as np
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from mangaproof.psd.document import PSDDocument
from mangaproof.ui import task_loader


class StubDocument(PSDDocument):
    """画布和图层定位测试不依赖真实解码器。"""

    all_layers_warmed = True
    bg_error = None

    def __init__(self, layers, *, size=(2000, 3000), bg_id=None):
        self._test_layers = layers
        self.size = size
        self._bg_id = bg_id

    @property
    def layers(self):
        return self._test_layers

    @property
    def size(self):
        return self._test_size

    @size.setter
    def size(self, value):
        self._test_size = value

    def has_bg(self):
        return True

    def has_merged(self):
        return True

    def prepare_merged(self):
        pass

    def layer_by_id(self, layer_id):
        return next((info for info in self.layers if info.id == layer_id), None)

    def layer_image(self, layer_id):
        return None

    def bg_image(self):
        return None

    def bg_layer_id(self):
        return self._bg_id

    def resolved_bg_layer_id(self):
        return self._bg_id

    def bg_copy_layer_id(self):
        return None

    def merged_np(self):
        return np.zeros((4, 4, 4), dtype=np.uint8)


def wait_for_document(window, name: str) -> None:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        QTest.qWait(10)
        if window.viewer.document is not None and window.viewer.document.path.name == name:
            QApplication.processEvents()
            return
    raise AssertionError(f"等待 {name} 超时，当前窗口为 {window.windowTitle()}")


def open_stub(window, doc: PSDDocument, name: str = "001.psd") -> None:
    doc.path = window.settings_manager.path.parent / name
    doc.path.touch()
    with (
        patch.object(task_loader, "PSDDocument", return_value=doc),
        patch.object(QMessageBox, "critical") as error,
        patch.object(QMessageBox, "warning") as warning,
    ):
        window.open_single(doc.path)
        wait_for_document(window, name)
        error.assert_not_called()
        warning.assert_not_called()
    assert window.current_doc is doc


def resize_after_first_position(window) -> None:
    """首帧后改变视口，验证布局完成时按新尺寸重新定位。"""
    def resize():
        window.viewer.camera_changed.disconnect(resize)
        window.resize(1500, 1050)

    window.viewer.camera_changed.connect(resize)
