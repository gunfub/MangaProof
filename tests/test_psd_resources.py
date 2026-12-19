# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""用可控的惰性解码器验证文档释放与共享像素缓存的边界。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from PIL import Image

from mangaproof.psd.document import PSDDocument
from mangaproof.psd.image_cache import LayerImageCache
from mangaproof.psd.loader import NoCompositeError


class Raster:
    kind = "pixel"
    name = "bg"
    bbox = (0, 0, 4, 4)

    def __init__(self, red=1):
        self.red = red
        self.reads = 0

    def topil(self):
        self.reads += 1
        return Image.new("RGBA", (4, 4), (self.red, 2, 3, 255))


class Source(list):
    width = height = 4

    def topil(self):
        return Image.new("RGB", (4, 4), "white")


def test_release_images_retains_layer_tree_and_lru_but_release_drops_only_own_path(tmp_path):
    cache = LayerImageCache()
    layer = Raster()
    doc = PSDDocument(tmp_path / "a.psd", Source([layer]), cache)
    other = PSDDocument(tmp_path / "b.psd", Source([Raster()]), cache)
    info, = doc.layers
    assert layer.reads == 0
    doc.prepare_images()
    bg = doc.bg_image()[2]
    cache.pin(str(doc.path), info.id)
    other_image = other.layer_image(info.id)
    doc.release_images()
    assert not doc.has_merged() and not doc.has_bg()
    assert doc.layer_by_id(info.id) is info
    assert doc.bg_image()[2] is bg and layer.reads == 1

    doc.release()
    assert not doc.has_bg()
    assert cache.pinned_count == 0 and len(cache) == 1
    assert other.layer_image(info.id) is other_image
    assert doc.layer_image(info.id) is not bg and layer.reads == 2


@pytest.mark.parametrize("visible", [False, True])
def test_uncacheable_background_reuses_the_pixels_from_this_probe(tmp_path, visible):
    layer = Raster()
    layer.visible = visible
    cache = LayerImageCache(max_bytes=1)
    doc = PSDDocument(tmp_path / "large.psd", Source([layer]), cache)
    doc.prepare_bg()
    assert doc.bg_image()[2][0, 0, 0] == 1
    assert layer.reads == 1 and len(cache) == 0


def test_oversized_background_is_shared_with_visual_bounds_warmup(tmp_path):
    layer = Raster()
    cache = LayerImageCache(max_bytes=1)
    doc = PSDDocument(tmp_path / "large.psd", Source([layer]), cache)
    info, = doc.layers
    doc.prepare_bg()
    background = doc.bg_image()[2]
    # 非平坦图层的预热会向文档取 RGBA 算视觉边界。
    image = doc.layer_image(info.id)
    assert info.visual_bounds(image=image) == (0, 0, 4, 4)
    assert image is background and layer.reads == 1
    assert len(cache) == 0

    # 当前页补钉后仍用同一份像素，解钉并释放大图后才需再解码。
    cache.pin(str(doc.path), info.id)
    assert doc.layer_image(info.id) is background
    assert cache.get(str(doc.path), info.id) is background
    cache.unpin(str(doc.path), info.id)
    doc.release_images()
    assert doc.layer_image(info.id) is not background and layer.reads == 2


@pytest.mark.parametrize("status", ["ready", "empty", "failed"])
def test_resolved_background_id_does_not_wait_for_another_layer(tmp_path, status):
    started, resume = Event(), Event()

    class Background(Raster):
        def topil(self):
            if status == "failed":
                raise OSError("通道损坏")
            return super().topil() if status == "ready" else None

        def composite(self, *, force):
            return None

    class Other(Raster):
        kind = "type"
        name = "文字"
        pause = False

        def topil(self):
            if not self.pause:
                return None
            started.set()
            assert resume.wait(5)
            return super().topil()

    other = Other()
    doc = PSDDocument(tmp_path / "busy.psd", Source([Background(), other]))
    expected = "0.0" if status == "ready" else None
    assert doc.bg_layer_id() == expected
    assert bool(doc.bg_error) == (status == "failed")
    other.pause = True
    with ThreadPoolExecutor(max_workers=2) as pool:
        decoding = pool.submit(doc.layer_image, "0.1")
        try:
            assert started.wait(5)
            assert pool.submit(doc.bg_layer_id).result(timeout=1) == expected
        finally:
            resume.set()
        assert decoding.result(timeout=5) is not None


def test_old_generation_cannot_read_or_release_new_task_pixels(tmp_path):
    path = tmp_path / "same.psd"
    cache = LayerImageCache()
    old = PSDDocument(path, Source([Raster(1)]), cache)
    cache.begin_release()
    cache.clear()
    assert old.layer_image("0.0")[0, 0, 0] == 1 and len(cache) == 0
    new = PSDDocument(path, Source([Raster(2)]), cache)
    fresh = new.layer_image("0.0")
    cache.pin(str(path), "0.0")
    assert old.layer_image("0.0")[0, 0, 0] == 1
    old.release()
    assert cache.get(str(path), "0.0") is fresh
    assert cache.pinned_count == 1


@pytest.mark.parametrize("release", ["release_images", "release"])
def test_failed_merged_preparation_is_cached_until_release(tmp_path, release, caplog):
    class BrokenSource(Source):
        reads = 0

        def topil(self):
            self.reads += 1
            if self.reads == 1:
                raise OSError("文件损坏")
            return super().topil()

    source = BrokenSource([Raster()])
    doc = PSDDocument(tmp_path / "broken.psd", source)
    doc.prepare_images()
    assert doc.has_merged() and doc.bg_image() is not None
    with pytest.raises(NoCompositeError, match="文件损坏"):
        doc.merged_np()
    assert source.reads == 1 and "文件损坏" in caplog.text
    getattr(doc, release)()
    assert not doc.has_merged()
    assert doc.merged_np().shape == (4, 4, 4) and source.reads == 2


@pytest.mark.parametrize("read", ["layer_image", "bg_image"])
def test_release_leaves_no_late_images_after_inflight_decode(tmp_path, read):
    started, resume, releasing = Event(), Event(), Event()

    class PausedRaster(Raster):
        def topil(self):
            started.set()
            assert resume.wait(5)
            return super().topil()

    cache = LayerImageCache()
    doc = PSDDocument(tmp_path / "busy.psd", Source([PausedRaster()]), cache)
    doc.prepare_merged()

    def release():
        releasing.set()
        doc.release()

    with ThreadPoolExecutor(max_workers=2) as pool:
        if read == "layer_image":
            decoded = pool.submit(doc.layer_image, "0.0")
        else:
            decoded = pool.submit(doc.bg_image)
        try:
            assert started.wait(5)
            doc.release_images()  # UI 忙时跳过，不清空已经准备好的 merged。
            assert not doc.try_evict() and doc.has_merged()
            released = pool.submit(release)
            assert releasing.wait(5)
            with pytest.raises(TimeoutError):
                released.result(timeout=0.1)
        finally:
            resume.set()
        assert decoded.result(timeout=5) is not None
        released.result(timeout=5)
    assert len(cache) == 0 and not doc.has_merged() and not doc.has_bg()


def test_evicted_document_cannot_repopulate_shared_cache_between_warmup_steps(tmp_path):
    cache = LayerImageCache()
    path = tmp_path / "evicted.psd"
    doc = PSDDocument(path, Source([Raster()]), cache)
    doc.prepare_images()
    assert doc.try_evict()
    assert len(cache) == 0 and not doc.has_bg() and not doc.has_merged()
    # 预加载线程仍持有该文档，下一步可能读取更多图层。
    assert doc.layer_image("0.0") is not None
    assert len(cache) == 0
