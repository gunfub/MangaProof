# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""内存策略 GUI 集成测试（QT_QPA_PLATFORM=offscreen，无需显示器）。

覆盖：打开任务流式扫描（窗口外文档不驻留）、驱逐+重开（监制进度
完整保留、图层 id 重建一致）、档位热应用（LRU 预算即时变化）、
bg QImage 池配额驱逐。

运行：QT_QPA_PLATFORM=offscreen uv run python -m pytest tests/test_memory_gui.py -v
"""

from __future__ import annotations

import os
import shutil
import sys
import threading
import time
import weakref
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(0, str(Path(__file__).parent.parent))

from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication, QMessageBox, QProgressDialog

from mangaproof.config.settings import SettingsManager
from mangaproof.psd.document import PSDDocument
from mangaproof.psd.image_cache import LayerImageCache
from mangaproof.review.state import PASSED
from mangaproof.ui.main_window import MainWindow
from mangaproof.ui.viewer_widget import numpy_to_qimage
from mangaproof.ui.preloader import DisplayImages, PreloadDriver
from mangaproof.ui.settings_dialog import SettingsDialog

DATA_DIR = Path(__file__).parent / "data" / "chapter01"

app = QApplication.instance() or QApplication([])


def _make_folder(tmp: Path, n: int) -> Path:
    """复制测试 PSD 到 n 页任务（名字 p01..pN，内容可重复）。"""
    folder = tmp / "book"
    folder.mkdir(parents=True, exist_ok=True)
    src = sorted(DATA_DIR.glob("*.psd"))
    for i in range(n):
        shutil.copy2(src[i % len(src)], folder / f"p{i + 1:02d}.psd")
    return folder


def _wait(pred, timeout_s: float = 30.0) -> None:
    deadline = time.time() + timeout_s
    while not pred() and time.time() < deadline:
        app.processEvents()
        time.sleep(0.02)
    assert pred(), "等待超时"


@pytest.fixture()
def window(tmp_path):
    w = MainWindow(SettingsManager(tmp_path / "settings.json"))
    with patch.object(QMessageBox, "warning") as warning, patch.object(QMessageBox, "critical") as error:
        try:
            yield w
        finally:
            assert w.close()
            w.deleteLater()
            app.processEvents()
        warning.assert_not_called()
        error.assert_not_called()


def _open_task(window: MainWindow, folder: Path) -> None:
    window.open_folder(folder)
    _wait(lambda: window.task is not None and window.position.file != "")


def test_streaming_open_keeps_only_window_docs(window, tmp_path, monkeypatch):
    from mangaproof import preload
    from mangaproof.ui import task_loader

    parsed = []

    def record(path, **kwargs):
        doc = PSDDocument(path, **kwargs)
        parsed.append((path.name, weakref.ref(doc)))
        return doc

    monkeypatch.setattr(task_loader, "PSDDocument", record)
    monkeypatch.setattr(preload, "PSDDocument", record)
    folder = _make_folder(tmp_path, 8)
    _open_task(window, folder)
    assert window.preload_label.text()
    # 全部页面参与统计，文档是否已被驱逐不影响总图层数。
    assert len(window.task.files) == 8
    assert ">8<" in window.stats_panel.total_cells["files"].text()
    assert window.layer_panel.list_widget.count() == len(window.current_doc.layers)
    # 窗口外文档即使没有解码合成图，也会持有整棵图层树。核实实际存活对象。
    _wait_until_ready(window)
    assert {name for name, _ in parsed} == {f"p{i:02d}.psd" for i in range(1, 9)}
    assert sorted(name for name, ref in parsed if ref() is not None) == [
        "p01.psd", "p02.psd", "p03.psd", "p04.psd",
    ]
    window.file_panel.set_current_row(7)
    assert window.position.file == "p01.psd"
    assert any(d.isVisible() for d in window.findChildren(QProgressDialog))
    _wait(lambda: window.position.file == "p08.psd")
    _wait_until_ready(window)
    assert sorted(name for name, ref in parsed if ref() is not None) == [
        "p06.psd", "p07.psd", "p08.psd",
    ]


def _wait_until_ready(window):
    _wait(lambda: (
        window.preload_label.text() == "图像预加载完成"
        and window.warmup_label.text() == "图层预热完成"
    ))


def test_neighbor_preload_coverage_forward_chain(window, tmp_path, monkeypatch):
    """检查实际解码过的邻页和翻页是否同步，涵盖扫描时已被释放的第六页。"""
    prepared = set()
    prepare = PSDDocument.prepare_merged

    def record(doc):
        prepare(doc)
        if doc.has_merged():
            prepared.add(doc.path.name)

    monkeypatch.setattr(PSDDocument, "prepare_merged", record)
    _open_task(window, _make_folder(tmp_path, 8))
    _wait_until_ready(window)
    assert prepared == {"p01.psd", "p02.psd", "p03.psd", "p04.psd"}
    for nxt in ("p02.psd", "p03.psd", "p04.psd", "p05.psd", "p06.psd"):
        window.next_psd()
        assert window.position.file == nxt
        assert window.current_doc.has_merged()
        assert not any(d.isVisible() for d in window.findChildren(QProgressDialog))
        _wait_until_ready(window)
    assert "p06.psd" in prepared


def test_rescheduling_during_merged_decode_reuses_worker_image(window, tmp_path, monkeypatch):
    """分别在后台发布合成像素之前、之后重排，首帧应直接使用后台转换好的图。"""
    started, publish = threading.Event(), threading.Event()
    published, finish = threading.Event(), threading.Event()
    prepare = PSDDocument.prepare_merged

    def hold(doc):
        if doc.path.name != "p02.psd":
            return prepare(doc)
        started.set()
        if not publish.wait(10):
            raise TimeoutError("等待合成图解码超时")
        prepare(doc)
        published.set()
        if not finish.wait(10):
            raise TimeoutError("等待显示图转换超时")

    monkeypatch.setattr(PSDDocument, "prepare_merged", hold)
    try:
        _open_task(window, _make_folder(tmp_path, 2))
        driver = window.findChild(PreloadDriver)
        assert started.wait(5)
        driver.schedule(window.settings.position_mode)
        publish.set()
        assert published.wait(5)
        driver.schedule(window.settings.position_mode)
    finally:
        publish.set()
        finish.set()
    _wait_until_ready(window)
    with patch("mangaproof.ui.viewer_widget.numpy_to_qimage", wraps=numpy_to_qimage) as convert:
        window.next_psd()
        assert window.position.file == "p02.psd"
        assert not window.viewer.grab().isNull()
        convert.assert_not_called()


def test_eviction_reopen_preserves_progress(window, tmp_path):
    folder = _make_folder(tmp_path, 8)
    _open_task(window, folder)

    original = weakref.ref(window.current_doc)
    rel1 = "p01.psd"
    ids1 = [info.id for info in window.current_doc.layers]
    names1 = [info.name for info in window.current_doc.layers]
    window.issue_panel.pass_btn.click()

    # 跳到窗口外页面（p08）→ p01 应被驱逐
    window.file_panel.set_current_row(7)
    _wait(lambda: window.position.file == "p08.psd")
    app.processEvents()
    # 允许在途解码返回，确认文档本身已经释放。
    _wait(lambda: original() is None)

    # 重开被驱逐页：惰性重建，进度与图层列表完整保留
    window.file_panel.set_current_row(0)
    _wait(lambda: window.position.file == rel1)
    assert [info.id for info in window.current_doc.layers] == ids1, "重建后图层 id 应逐位一致"
    assert [info.name for info in window.current_doc.layers] == names1
    rows = window.layer_panel.list_widget
    assert rows.count() == len(names1)
    assert all(rows.item(i).text().endswith(name) for i, name in enumerate(names1))
    assert window.task.status_of(rel1, ids1[0]) == PASSED, "监制状态应保留"


def test_memory_policy_hot_apply(window, monkeypatch):
    budgets = []
    resize = LayerImageCache.set_max_bytes

    def record(cache, size):
        resize(cache, size)
        budgets.append(cache.max_bytes)

    monkeypatch.setattr(LayerImageCache, "set_max_bytes", record)
    monkeypatch.setattr("mangaproof.console.apply_console_visibility", lambda settings: None)
    for policy, mib in (("aggressive", 256), ("relaxed", 768), ("balanced", 512)):
        def choose(dialog):
            combo = dialog.pages["task"].memory_policy_combo
            combo.setCurrentIndex(combo.findData(policy))
            dialog.accept()
            return dialog.result()

        with patch.object(SettingsDialog, "exec", choose):
            window.open_settings_dialog()
        assert budgets.pop() == mib * 1024 * 1024


@pytest.mark.parametrize("allowance", [0, 2])
def test_bg_qimage_trim_keeps_current_evicts_oldest(allowance):
    arr = np.zeros((64, 64, 4), dtype=np.uint8)
    arr[:, :, 3] = 255
    qimg = numpy_to_qimage(arr)
    assert isinstance(qimg, QImage)
    pool = DisplayImages()
    for rel in ("old1.psd", "keep.psd", "old2.psd"):
        pool.store(rel, "merged", qimg)
        pool.store(rel, "bg", qimg)
    pool.trim("keep.psd", allowance * qimg.sizeInBytes())

    assert pool.take("keep.psd") == {"merged": qimg, "bg": qimg}
    assert pool.take("old1.psd") == {"merged": qimg}
    assert pool.take("old2.psd") == ({"merged": qimg, "bg": qimg} if allowance else {"merged": qimg})
    assert not pool.take("keep.psd")


@pytest.mark.parametrize(("failure", "stage", "expected_ok", "message"), [
    ("missing", "open", True, "合成图不可用"),
    ("conversion", "open", False, "合成图转换为 QImage 失败"),
    ("conversion", "extra", False, "背景图转换为 QImage 失败"),
    ("memory", "open", False, "MemoryError"),
    ("null", "open", False, "QImage"),
    ("read", "open", False, "意外读取错误"),
    ("layer", "open", False, "预加载失败"),
])
def test_preload_worker_distinguishes_read_and_conversion_failures(
    monkeypatch, caplog, failure, stage, expected_ok, message,
):
    from mangaproof.preload import PreloadJob
    from mangaproof.psd.loader import NoCompositeError
    from mangaproof.ui import preloader
    from tests.task_ui import StubDocument

    class Doc(StubDocument):
        def prepare_bg(self):
            pass

        def bg_image(self):
            return (0, 0, self.merged_np())

        def merged_np(self):
            if failure == "missing":
                raise NoCompositeError("无合成图")
            if failure == "read":
                raise RuntimeError("意外读取错误")
            return super().merged_np()

        def layer_by_id(self, layer_id):
            if failure == "layer":
                raise RuntimeError("意外解码错误")
            return super().layer_by_id(layer_id)

    def convert(image):
        if failure == "conversion":
            raise ValueError("格式错误")
        if failure == "memory":
            raise MemoryError
        if failure == "null":
            return QImage()
        return numpy_to_qimage(image)

    monkeypatch.setattr(preloader, "numpy_to_qimage", convert)
    result = []
    worker = preloader.PreloadWorker()
    worker.task_done.connect(lambda *args: result.append(args))
    job = PreloadJob("test.psd", stage, Doc([]), "a")
    worker.start()
    try:
        worker.jobs.replace((job,))
        _wait(lambda: bool(result), timeout_s=5)
        assert result[0][:2] == (job, expected_ok)
        if failure != "layer":
            assert result[0][2] is None
        assert message in caplog.text and job.file in caplog.text
        if failure == "missing":
            assert "QImage" not in caplog.text
    finally:
        worker.stop()
        assert worker.wait(5000)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
