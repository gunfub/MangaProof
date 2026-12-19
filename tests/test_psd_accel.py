# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""各解码入口在独立进程中首次使用，避免测试收集或执行顺序预装补丁。"""

import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

import pytest


@pytest.mark.parametrize("entry", ["open", "merged", "layer", "alpha", "missing", "failed"])
def test_first_decode(entry, tmp_path):
    subprocess.run(
        [sys.executable, "-I", str(Path(__file__).resolve()), entry, str(tmp_path)],
        check=True,
        timeout=20,
    )


def check_first_decode(entry: str, folder: Path):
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

    if entry == "failed":
        with patch(
            "mangaproof.psd_accel.patch_psd_tools", side_effect=RuntimeError
        ) as install:
            assert loader.get_merged_pil(psd).tobytes() == pixels.tobytes()
        install.assert_called_once_with()
        assert compression.decode_prediction is original
        return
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
        # 各线程同时首次打开，独立 PSD 实例共享进程级解码器。
        start = Barrier(4, timeout=5)

        def read(_):
            start.wait()
            opened = loader.open_psd_tools(path)
            assert opened.topil().tobytes() == pixels.tobytes()
            return compression.decode_prediction

        extension = (
            patch("ctypes.CDLL", side_effect=OSError("extension unavailable"))
            if entry == "missing" else nullcontext()
        )
        with extension as probe, ThreadPoolExecutor(max_workers=4) as workers:
            decoders = list(workers.map(read, range(4)))
        if entry == "missing":
            probe.assert_called_once()
        assert all(decoder is compression.decode_prediction for decoder in decoders)

    # 无原生扩展时解码器不会变，先确认解码入口已触发初始化，再由测试导入。
    assert "mangaproof.psd_accel" in sys.modules
    from mangaproof import psd_accel

    installed = compression.decode_prediction
    available = psd_accel.is_accel_available()
    if entry == "missing":
        assert not available
    assert (installed is not original) == available
    assert psd_accel.patch_psd_tools() == available
    assert compression.decode_prediction is installed
    # 32 位始终走原始解码器，重复安装不能让回退递归调用自身。
    raw = bytes(range(24))
    assert installed(compression.encode_prediction(raw, 3, 2, 32), 3, 2, 32) == raw


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    entry, folder = sys.argv[1:]
    check_first_decode(entry, Path(folder))
