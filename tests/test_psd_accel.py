# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""各解码入口在独立进程中首次使用，避免测试收集或执行顺序预装补丁。"""

import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, nullcontext
from pathlib import Path
from threading import Barrier, Event, RLock
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest


def run_isolated(*args):
    subprocess.run(
        [sys.executable, "-I", str(Path(__file__).resolve()), *args],
        check=True,
        timeout=20,
    )


@pytest.mark.parametrize("entry", [
    "open", "merged", "layer", "alpha", "missing", "failed", "explicit",
])
def test_first_decode(entry, tmp_path):
    run_isolated(entry, str(tmp_path))


def check_first_decode(entry: str, folder: Path):
    if entry == "open":
        from mangaproof.psd import loader

        assert "psd_tools" not in sys.modules
    from PIL import Image
    from psd_tools import PSDImage, compression
    from psd_tools.api.layers import PixelLayer
    from psd_tools.constants import Compression

    original = compression.decode_prediction
    from mangaproof.psd import loader
    from mangaproof.psd.document import PSDDocument

    path = folder / "prediction.psd"
    mode = Compression.ZIP_WITH_PREDICTION
    pixels = Image.frombytes("RGB", (3, 2), bytes(range(18)))
    psd = PSDImage.frompil(pixels, compression=mode)
    psd.save(path)
    assert loader.scan_psd_files(folder) == [path]
    assert loader.file_sha256(path)
    assert compression.decode_prediction is original
    assert "mangaproof.psd_accel" not in sys.modules

    if entry == "explicit":
        from mangaproof import psd_accel

        available = psd_accel.is_accel_available()
        with psd_accel.prediction_scope():
            assert psd_accel.patch_psd_tools() == available
            installed = compression.decode_prediction
        assert (installed is not original) == available
        assert loader.get_merged_pil(psd).tobytes() == pixels.tobytes()
        assert psd_accel.patch_psd_tools() == available
        assert compression.decode_prediction is installed
        raw = bytes(range(24))
        assert installed(compression.encode_prediction(raw, 3, 2, 32), 3, 2, 32) == raw
        return
    if entry == "failed":
        with (
            patch("ctypes.CDLL", side_effect=RuntimeError("initialization failed")) as probe,
            patch.object(compression, "decode_prediction", wraps=original) as host,
        ):
            assert loader.get_merged_pil(psd).tobytes() == pixels.tobytes()
            assert host.called
            assert compression.decode_prediction is host
        probe.assert_called_once()
        return

    opened = loader.open_psd_tools(path)
    # 打开时仅解析元数据。单独使用返回的 psd-tools 对象仍走宿主入口。
    assert "mangaproof.psd_accel" not in sys.modules
    assert compression.decode_prediction is original
    assert opened.topil().tobytes() == pixels.tobytes()

    host = Mock(wraps=original)
    compression.decode_prediction = host
    if entry == "merged":
        assert loader.get_merged_pil(psd).tobytes() == pixels.tobytes()
    elif entry in ("layer", "alpha"):
        rgba = pixels.convert("RGBA")
        psd = PSDImage.frompil(rgba)
        PixelLayer.frompil(rgba, psd, name="bg", compression=mode)
        doc = PSDDocument(path, psd=psd)
        layer = doc.layers[0]
        if entry == "layer":
            assert doc.layer_image(layer.id).tobytes() == rgba.tobytes()
        else:
            assert layer.load_bounds_image().tobytes() == rgba.getchannel("A").tobytes()
    else:
        # 各线程同时首次读取不同文档，原生库只探测一次。
        start = Barrier(4, timeout=5)

        def read(_):
            opened = loader.open_psd_tools(path)
            start.wait()
            assert loader.get_merged_pil(opened).tobytes() == pixels.tobytes()

        extension = (
            patch("ctypes.CDLL", side_effect=OSError("extension unavailable"))
            if entry == "missing" else nullcontext()
        )
        with extension as probe, ThreadPoolExecutor(max_workers=4) as workers:
            list(workers.map(read, range(4)))
        if entry == "missing":
            probe.assert_called_once()

    # 无原生扩展时解码器不会变，先确认解码入口已触发初始化，再由测试导入。
    assert "mangaproof.psd_accel" in sys.modules
    from mangaproof import psd_accel

    assert compression.decode_prediction is host
    available = psd_accel.is_accel_available()
    assert host.called == (not available)
    if entry == "missing":
        assert not available
        assert not psd_accel.patch_psd_tools()
        assert compression.decode_prediction is host


def check_with_extension(check):
    """在独立进程替换原生库，避免探测缓存影响其他测试或受其影响。"""
    from psd_tools import compression

    def fast8(data, w, h, out):
        out[:] = b"A" * w * h

    def fast16(data, w, h, out):
        out[:] = b"BC" * w * h

    lib = SimpleNamespace(mp_delta_decode_8=fast8, mp_delta_decode_16=fast16)
    with (
        patch("ctypes.CDLL", return_value=lib) as probe,
        patch.object(compression, "decode_prediction", return_value=b"host") as host,
    ):
        check(compression, host)
        probe.assert_called_once()


def check_nested_decode_and_error_restore_host(compression, host):
    from mangaproof import psd_accel

    with pytest.raises(RuntimeError, match="decode failed"):
        with psd_accel.prediction_scope():
            decoder = compression.decode_prediction
            assert decoder(b"0", 1, 1, 8) == b"A"
            with pytest.raises(ValueError, match="insufficient"):
                with psd_accel.prediction_scope():
                    assert compression.decode_prediction is decoder
                    assert decoder(b"00", 1, 1, 16) == b"BC"
                    decoder(b"0", 1, 1, 16)
            assert compression.decode_prediction(b"0", 1, 1, 8) == b"A"
            assert decoder(b"0000", 1, 1, 32) == b"host"
            host.assert_called_once_with(b"0000", 1, 1, 32)
            raise RuntimeError("decode failed")
    assert compression.decode_prediction is host
    # 作用域内由其他库保存的别名退出后也必须回到原始行为。
    assert decoder(b"0", 1, 1, 8) == b"host"


def check_concurrent_reads_leave_external_thread_unaccelerated(compression, host):
    from mangaproof.psd import loader

    entered = Barrier(3, timeout=5)
    releases = [Event(), Event()]

    def topil(release):
        entered.wait()
        assert release.wait(timeout=5)
        return compression.decode_prediction(b"0", 1, 1, 8)

    def read(release):
        return loader.get_merged_pil(SimpleNamespace(topil=lambda: topil(release)))

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, last = [pool.submit(read, event) for event in releases]
        try:
            entered.wait()
            # 宿主自定义入口可能支持 psd-tools 默认签名之外的参数。
            assert compression.decode_prediction(b"0", 1, 1, 8, trace=True) == b"host"
            host.assert_called_once_with(b"0", 1, 1, 8, trace=True)
            releases[0].set()
            assert first.result(timeout=5) == b"A"
            assert compression.decode_prediction(b"0", 1, 1, 8) == b"host"
        finally:
            for event in releases:
                event.set()
        assert last.result(timeout=5) == b"A"
    assert compression.decode_prediction is host
    assert host.call_count == 2


def check_composite_fallback_and_fatal_error_restore_host(compression, host):
    from mangaproof.psd.layer_pixels import LayerPixels
    from mangaproof.psd.layer_tree import COMPOSITE

    def composite(*, force):
        assert force
        assert compression.decode_prediction(b"0", 1, 1, 8) == b"A"
        raise ImportError("missing optional component")

    def topil():
        assert compression.decode_prediction(b"0", 1, 1, 8) == b"A"
        raise MemoryError

    node = SimpleNamespace(composite=composite, topil=topil)
    load = LayerPixels(RLock()).image_loader(node, COMPOSITE, visible=True)
    with pytest.raises(MemoryError):
        load()
    assert compression.decode_prediction is host


def check_external_replacement_wins_on_exit(compression, host):
    from mangaproof import psd_accel

    replacement = Mock(return_value=b"external")
    with psd_accel.prediction_scope():
        assert compression.decode_prediction(b"0", 1, 1, 8) == b"A"
        compression.decode_prediction = replacement
    assert compression.decode_prediction is replacement
    with psd_accel.prediction_scope():
        assert compression.decode_prediction(b"0", 1, 1, 8) == b"A"
        assert compression.decode_prediction(b"0000", 1, 1, 32) == b"external"
    assert compression.decode_prediction is replacement
    host.assert_not_called()


def check_external_patch_restores_expired_alias_without_reactivating_it(compression, host):
    from mangaproof import psd_accel

    with ExitStack() as external:
        with psd_accel.prediction_scope():
            saved = compression.decode_prediction
            replacement = external.enter_context(patch.object(compression, "decode_prediction"))
        assert compression.decode_prediction is replacement
    assert compression.decode_prediction is saved

    with psd_accel.prediction_scope():
        assert saved(b"0", 1, 1, 8) == b"host"
        active = compression.decode_prediction
        assert active(b"0", 1, 1, 8) == b"A"
        with psd_accel.prediction_scope():
            assert compression.decode_prediction is active
            assert saved(b"00", 1, 1, 16) == b"host"
            assert active(b"00", 1, 1, 16) == b"BC"
        assert compression.decode_prediction is active
    assert compression.decode_prediction is saved
    assert host.call_count == 2


def check_missing_host_entry_does_not_prevent_later_use(compression, host):
    from mangaproof import psd_accel

    del compression.decode_prediction
    with psd_accel.prediction_scope():
        assert not hasattr(compression, "decode_prediction")
    compression.decode_prediction = host
    with psd_accel.prediction_scope():
        assert compression.decode_prediction(b"0", 1, 1, 8) == b"A"
    assert compression.decode_prediction is host


SCOPE_CHECKS = {
    "nested": check_nested_decode_and_error_restore_host,
    "concurrent": check_concurrent_reads_leave_external_thread_unaccelerated,
    "composite": check_composite_fallback_and_fatal_error_restore_host,
    "replacement": check_external_replacement_wins_on_exit,
    "expired_alias": check_external_patch_restores_expired_alias_without_reactivating_it,
    "missing_host": check_missing_host_entry_does_not_prevent_later_use,
}


@pytest.mark.parametrize("case", SCOPE_CHECKS)
def test_prediction_scope(case):
    run_isolated(case)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    entry = sys.argv[1]
    if entry in SCOPE_CHECKS:
        check_with_extension(SCOPE_CHECKS[entry])
    else:
        check_first_decode(entry, Path(sys.argv[2]))
