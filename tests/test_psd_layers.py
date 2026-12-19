# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""注入 PSD，验证图层结构、候选解码和对比结果。"""

import logging
from concurrent.futures import CancelledError
from pathlib import Path
from unittest.mock import Mock

import numpy as np
import pytest
from PIL import Image

from mangaproof.psd.document import PSDDocument
from mangaproof.psd.layer_model import LayerDecodeError
from mangaproof.psd.loader import PSDReadError


class Group(list):
    kind = "group"

    def __init__(self, *children, visible=True):
        super().__init__(children)
        self.visible = visible


class Layer:
    bbox = (-1, 3, 3, 7)

    def __init__(self, name, kind="pixel", *, visible=True, raster=None, rendered=None):
        self.name = name
        self.kind = kind
        self.visible = visible
        self.raster = raster
        self.rendered = rendered
        self.calls = []

    def topil(self):
        self.calls.append("topil")
        if isinstance(self.raster, Exception):
            raise self.raster
        return self.raster

    def composite(self, *, force, layer_filter=None):
        self.calls.append("composite")
        if isinstance(self.rendered, Exception):
            raise self.rendered
        return self.rendered


def document(*layers):
    return PSDDocument(Path("sample.psd"), psd=Group(*layers))


def pixels(red=1, alpha=255):
    return Image.new("RGBA", (4, 4), (red, 2, 3, alpha))


def test_invalid_layer_bounds_fail_the_whole_scan_without_publishing_a_partial_tree():
    broken = Layer("损坏")
    broken.bbox = (0, 0, "?", 4)
    doc = document(Layer("原稿"), broken)
    with pytest.raises(PSDReadError, match="sample.psd"):
        doc.build_layers()
    with pytest.raises(PSDReadError):
        doc.layer_by_id("0.0")
    broken.bbox = (0, 0, 4, 4)
    assert [layer.name for layer in doc.layers] == ["原稿", "损坏"]


def test_malformed_shape_metadata_preserves_cause_and_can_be_repaired():
    from psd_tools.api.shape import Origination
    from psd_tools.psd.descriptor import Descriptor, Integer

    bbox = Descriptor({b"Top ": Integer(1), b"Rght": Integer(6), b"Btom": Integer(7)})
    metadata = Origination(Descriptor({b"keyOriginShapeBBox": bbox}))

    class MalformedShape(Layer):
        @property
        def bbox(self):
            return metadata.bbox

    shape = MalformedShape("形状", kind="shape")
    doc = document(Layer("原稿"), shape)
    with pytest.raises(PSDReadError, match="sample.psd") as caught:
        doc.layers
    assert isinstance(caught.value.__cause__, AttributeError)
    bbox[b"Left"] = Integer(2)
    assert doc.layers[1].bounds == (2, 1, 6, 7)


@pytest.mark.parametrize("name, visible", [("bg", True), ("bg", False), ("底图", True)])
@pytest.mark.parametrize("rendered", [None, OSError("无法合成")])
def test_failed_background_decode_never_uses_a_different_layer(name, visible, rendered):
    broken = Layer(name, visible=visible, raster=ValueError("损坏的通道"), rendered=rendered)
    other = Layer("修图", raster=pixels(), rendered=pixels())
    doc = document(other, broken) if name == "bg" else document(broken, other)

    doc.prepare_bg()
    assert doc.has_bg()
    assert doc.bg_image() is None
    assert doc.bg_layer_id() is None
    assert not other.calls
    assert name in doc.bg_error and "解码失败" in doc.bg_error


def test_nested_hidden_groups_without_psd_tools_visibility_helper():
    hidden = Group(Group(Layer("原文", raster=pixels()), Layer("草稿")), visible=False)
    doc = document(hidden, Layer("修图", rendered=pixels()))
    assert [(i.id, i.parent_id, i.name, i.visible) for i in doc.layers] == [
        ("0.0.0.0", "0.0.0", "原文", False),
        ("0.1", "0", "修图", True),
    ]
    assert doc.bg_layer_id() == "0.0.0.0"


@pytest.mark.parametrize(
    "kind, raster, rendered, red, calls",
    [
        ("type", pixels(), pixels(9), 1, ["topil"]),
        ("type", None, pixels(9), None, ["topil"]),
        ("type", OSError(), pixels(9), None, ["topil"]),
        ("pixel", pixels(), pixels(9), 1, ["topil"]),
        ("pixel", None, pixels(9), 9, ["topil", "composite"]),
        ("pixel", OSError(), pixels(9), 9, ["topil", "composite"]),
        ("shape", pixels(), pixels(9), 9, ["composite"]),
        ("shape", pixels(), None, 1, ["composite", "topil"]),
        ("shape", pixels(), OSError(), 1, ["composite", "topil"]),
        ("shape", pixels(), ImportError("缺少可选合成组件"), 1, ["composite", "topil"]),
    ],
)
def test_layer_image_modes(kind, raster, rendered, red, calls):
    layer = Layer("文字或图像", kind, raster=raster, rendered=rendered)
    doc = document(layer)
    info = doc.layers[0]
    assert not layer.calls
    image = doc.layer_image(info.id)
    if red is None:
        assert image is None
    else:
        assert image[0, 0].tolist() == [red, 2, 3, 255]
    assert layer.calls == calls


def test_unrelated_import_error_never_triggers_composition():
    layer = Layer("bg", raster=ImportError("读取器安装损坏"), rendered=pixels())
    with pytest.raises(ImportError, match="读取器安装损坏"):
        document(layer).layer_image("0.0")
    assert layer.calls == ["topil"]


def test_bg_copy_names_accept_chinese_and_english_spellings():
    from mangaproof.psd.document import BG_COPY_LAYER_NAMES

    assert set(BG_COPY_LAYER_NAMES) == {"bg 拷贝", "bg copy"}


@pytest.mark.parametrize(
    "name, expected",
    [
        ("bg 拷贝", True), ("bg copy", True), ("BG COPY", True), ("Bg Copy", True),
        ("bg copy 2", False), ("bg 拷贝 2", False), ("background", False), ("bg", False),
    ],
)
def test_bg_copy_matching_uses_name_only(name, expected):
    layer = Layer(name)
    doc = document(layer)
    assert doc.bg_copy_layer_id() == ("0.0" if expected else None)
    assert not layer.calls


def test_bg_copy_matching_returns_none_without_that_layer():
    doc = document(Layer("bg"), Layer("文字层", "type"), Layer("bg copy", visible=False))
    assert doc.bg_copy_layer_id() is None
    assert doc.resolved_bg_layer_id() is None


def test_exact_bg_takes_priority_and_lru_reuses_probe():
    bottom = Layer("BG", raster=pixels())
    exact = Layer("bg", raster=OSError(), rendered=pixels(42))
    hidden = Layer("草稿", visible=False)
    doc = document(bottom, exact, hidden)
    assert [i.name for i in doc.layers] == ["BG", "bg"]
    assert not any(layer.calls for layer in (bottom, exact, hidden))
    assert doc.resolved_bg_layer_id() is None
    assert doc.bg_layer_id() == "0.1"
    assert doc.resolved_bg_layer_id() == "0.1"
    assert doc.bg_error is None
    left, top, image = doc.bg_image()
    assert (left, top) == (-1, 3)
    assert image[0, 0, 0] == 42
    assert doc.layer_image("0.1") is image
    assert exact.calls == ["topil", "composite"]
    assert not bottom.calls and not hidden.calls


def test_empty_candidate_allows_fallback_but_never_retries_it():
    zero = Layer("bg", raster=ValueError())
    zero.bbox = (0, 0, 0, 1)
    empty = Layer("bg")
    bottom = Layer("底图", rendered=pixels())
    doc = document(zero, empty, bottom)
    assert doc.bg_layer_id() == "0.2"
    assert doc.bg_error is None
    assert not zero.calls
    assert empty.calls == ["topil", "composite"]


def test_transparent_pixels_still_have_a_raster_but_no_visual_bounds():
    doc = document(Layer("bg", raster=pixels(alpha=0)))
    assert doc.bg_layer_id() == "0.0"
    assert doc.bg_error is None
    assert doc.layers[0].visual_bounds() is None


def test_failed_bounds_fallback_preserves_decode_cause_and_retries(caplog):
    caplog.set_level(logging.DEBUG, logger="mangaproof.psd")
    first = OSError("像素损坏")
    layer = Layer("bg", raster=first, rendered=ValueError("合成失败"))
    info, = document(layer).layers
    with pytest.raises(LayerDecodeError) as caught:
        info.decode_image()
    assert caught.value.__cause__ is first
    info.bounds_loader = Mock(side_effect=OSError("透明通道损坏"))
    assert info.visual_bounds() is None and not info.has_visual_bounds()
    assert "透明通道损坏" in caplog.text and "像素损坏" in caplog.text
    layer.raster = layer.rendered = None
    assert info.visual_bounds() is None and not info.has_visual_bounds()
    layer.raster = pixels()
    assert info.visual_bounds() == (0, 0, 4, 4) and info.has_visual_bounds()


@pytest.mark.parametrize("error", [MemoryError, CancelledError, TypeError])
def test_bounds_interruption_never_loads_full_layer_or_caches_transparency(error):
    layer = Layer("bg", raster=pixels())
    info, = document(layer).layers
    info.bounds_loader = Mock(side_effect=[error("中断"), np.zeros((4, 4))])
    with pytest.raises(error, match="中断"):
        info.visual_bounds()
    assert not info.has_visual_bounds() and not layer.calls
    assert info.visual_bounds() is None and info.has_visual_bounds()
    assert info.visual_bounds() is None and info.bounds_loader.call_count == 2
    assert not layer.calls


def test_native_alpha_memory_failure_never_retries_as_rgba(tmp_path, monkeypatch):
    from psd_tools import PSDImage
    from psd_tools.api.layers import PixelLayer
    from psd_tools.psd.layer_and_mask import ChannelData

    psd = PSDImage.frompil(pixels())
    PixelLayer.frompil(pixels(), psd, name="bg")
    info, = PSDDocument(tmp_path / "alpha.psd", psd).layers
    channel = Mock(side_effect=MemoryError)
    with monkeypatch.context() as patch:
        patch.setattr(ChannelData, "get_data", channel)
        with pytest.raises(MemoryError):
            info.visual_bounds()
    channel.assert_called_once()
    assert not info.has_visual_bounds()
    assert info.visual_bounds() == (0, 0, 4, 4)


def test_no_background_is_distinct_from_failed_background():
    doc = document(Layer("bg"))
    doc.prepare_bg()
    assert doc.has_bg() and doc.bg_image() is None
    assert doc.bg_error is None


def test_unreadable_only_background_is_not_a_zero_layer_page():
    broken = Layer("bg", visible=False, raster=ValueError("损坏的通道"))
    doc = document(broken)
    assert [(i.name, i.visible) for i in doc.layers] == [("bg", False)]
    assert doc.bg_layer_id() is None
    assert doc.bg_image() is None
    assert doc.bg_error


def test_bg_error_after_eviction_is_distinct_and_releasable():
    from mangaproof.psd.image_cache import LayerImageCache

    bg = Layer("bg", raster=pixels())
    cache = LayerImageCache()
    doc = PSDDocument(Path("sample.psd"), psd=Group(bg), layer_cache=cache)
    assert doc.bg_layer_id() == "0.0"
    cache.drop(str(doc.path))
    bg.raster = OSError("损坏的通道")
    assert doc.bg_image() is None
    assert doc.bg_error
    bg.raster = pixels()
    doc.release_images()
    assert doc.bg_image() is not None
    assert doc.bg_error is None


def _broken_channel(*args, **kwargs):
    raise OSError("通道损坏")


@pytest.mark.parametrize("broken", [False, True])
def test_first_nonempty_hidden_clipping_layer_uses_source_pixels(monkeypatch, broken):
    from psd_tools import PSDImage
    from psd_tools.api.layers import PixelLayer

    empty = Layer("空底层")
    empty.bbox = (0, 0, 0, 4)
    canvas = pixels(42)
    psd = PSDImage.frompil(canvas)
    clip = PixelLayer.frompil(canvas, psd, name="原稿")
    clip.visible = False
    clip.clipping = True
    if broken:
        monkeypatch.setattr(clip, "topil", _broken_channel)
    doc = document(empty, clip, Layer("修图", rendered=pixels(99)))

    doc.prepare_bg()
    assert doc.layer_by_id("0.1") in doc.layers
    if broken:
        assert doc.bg_image() is None and doc.bg_layer_id() is None
        assert "原稿" in doc.bg_error and "解码失败" in doc.bg_error
    else:
        assert doc.bg_layer_id() == "0.1" and doc.bg_error is None
        assert doc.bg_image()[2].tobytes() == canvas.tobytes()


@pytest.mark.parametrize("hidden_group, clip_visible, red", [
    (False, False, 255), (False, True, 0), (True, True, 255),
])
def test_hidden_background_fallback_includes_only_source_and_visible_clips(
    tmp_path, monkeypatch, hidden_group, clip_visible, red,
):
    from psd_tools import PSDImage
    from psd_tools.api.layers import Group, PixelLayer

    canvas = Image.new("RGBA", (4, 4), "red")
    psd = PSDImage.frompil(canvas)
    parent = Group.new(psd, name="group") if hidden_group else psd
    bg = PixelLayer.frompil(canvas, parent, name="bg")
    clip = PixelLayer.frompil(Image.new("RGBA", (4, 4), "blue"), parent, name="clip")
    clip.clipping = True
    clip.visible = clip_visible
    if hidden_group:
        parent.visible = False
    else:
        bg.visible = False
    monkeypatch.setattr(bg, "topil", _broken_channel)
    doc = PSDDocument(tmp_path / "hidden.psd", psd=psd)

    doc.prepare_bg()
    assert doc.bg_error is None
    assert not doc.layers[0].visible and not bg.is_visible()
    assert doc.bg_image()[2][0, 0].tolist() == [red, 0, 255 - red, 255]


@pytest.mark.parametrize("clipping", [False, True])
def test_unreadable_hidden_pixel_layer_never_returns_an_empty_composite(
    tmp_path, monkeypatch, clipping,
):
    from psd_tools import PSDImage
    from psd_tools.api.layers import PixelLayer
    from psd_tools.psd.layer_and_mask import ChannelData

    img = pixels()
    psd = PSDImage.frompil(img)
    PixelLayer.frompil(img, psd, name="other")
    bg = PixelLayer.frompil(img, psd, name="bg")
    bg.visible = False
    bg.clipping = clipping
    # 让两条真实解码路径在读取图层通道时失败，保留 psd-tools 自己的过滤与合成。
    monkeypatch.setattr(ChannelData, "get_data", _broken_channel)
    doc = PSDDocument(tmp_path / "broken.psd", psd=psd)

    doc.prepare_bg()
    assert doc.bg_image() is None
    assert doc.bg_layer_id() is None
    assert "bg" in doc.bg_error and "解码失败" in doc.bg_error


def test_hidden_background_can_really_be_transparent(tmp_path, monkeypatch):
    from psd_tools import PSDImage
    from psd_tools.api.layers import PixelLayer

    img = pixels(alpha=0)
    psd = PSDImage.frompil(img)
    bg = PixelLayer.frompil(img, psd, name="bg")
    bg.visible = False
    monkeypatch.setattr(bg, "topil", _broken_channel)
    doc = PSDDocument(tmp_path / "transparent.psd", psd=psd)

    assert doc.bg_layer_id() == "0.0"
    assert doc.bg_error is None
    assert not doc.bg_image()[2][:, :, 3].any()


@pytest.mark.parametrize("release", ["release_images", "release"])
def test_background_preparation_caches_tree_failure_until_release(tmp_path, release, caplog):
    class BrokenLayer(Layer):
        broken = True

        @property
        def bbox(self):
            if self.broken:
                raise ValueError("损坏的 bbox")
            return super().bbox

    bg = BrokenLayer("bg", raster=pixels())
    psd = Group(bg)
    psd.width = psd.height = 4
    psd.topil = pixels
    doc = PSDDocument(tmp_path / "bbox.psd", psd=psd)

    doc.prepare_images()
    assert doc.merged_np().shape == (4, 4, 4)
    assert doc.has_bg() and doc.bg_error and "损坏的 bbox" in caplog.text
    assert doc.bg_image() is None and doc.bg_layer_id() is None
    bg.broken = False
    getattr(doc, release)()
    assert not doc.has_bg() and doc.bg_error is None
    doc.prepare_images()
    assert doc.bg_image() is not None and doc.bg_layer_id() == "0.0"
    assert doc.bg_error is None
