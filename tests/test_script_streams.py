# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""构建脚本仅在命令行入口调整输出编码。"""

import io
from pathlib import Path
import runpy
import shutil
import sys
from unittest.mock import Mock

import pytest
from PIL import Image


@pytest.fixture(params=["build_accel.py", "make_icns.py"])
def script(request, tmp_path, monkeypatch):
    # 隔离编译产物和图标，缺少 C 源文件时构建脚本会诊断后退出。
    path = tmp_path / "scripts" / request.param
    path.parent.mkdir()
    shutil.copyfile(Path(__file__).resolve().parents[1] / "scripts" / path.name, path)
    source = tmp_path / "icon.png"
    Image.new("RGBA", (16, 16)).save(source)
    monkeypatch.setattr(sys, "argv", [str(path), str(source)])
    return path


def test_import_preserves_host_streams(script, monkeypatch):
    stdout, stderr = Mock(), Mock()
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)
    runpy.run_path(str(script))
    stdout.reconfigure.assert_not_called()
    stderr.reconfigure.assert_not_called()


@pytest.mark.parametrize("error", [None, OSError, ValueError])
def test_cli_handles_redirected_streams(script, monkeypatch, error):
    output = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", write_through=True)
    redirected = io.StringIO()
    if error:
        redirected.reconfigure = Mock(side_effect=error)
    build = script.name == "build_accel.py"
    monkeypatch.setattr(sys, "stderr", output if build else redirected)
    monkeypatch.setattr(sys, "stdout", redirected if build else output)
    with pytest.raises(SystemExit) as result:
        runpy.run_path(str(script), run_name="__main__")
    assert result.value.code == (1 if build else 0)
    assert ("缺少源文件" if build else "已生成") in output.buffer.getvalue().decode("utf-8")


def test_cli_propagates_unexpected_stream_failure(script, monkeypatch):
    stdout = Mock()
    stdout.reconfigure.side_effect = RuntimeError("unexpected")
    monkeypatch.setattr(sys, "stdout", stdout)
    with pytest.raises(RuntimeError, match="unexpected"):
        runpy.run_path(str(script), run_name="__main__")
