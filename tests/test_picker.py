# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""选择器门面：桌面分支**必须与改造前逐参数一致**，只有 Android 多一个选项。

这是本轮改动的核心约束——"桌面端逻辑不变"。所以这里断言的是**调用参数本身**
（而不是只看返回值）：桌面不得传任何 options，Android 必须传 `DontUseNativeDialog`
（Qt 在 Android 上默认走原生 SAF 对话框，那条路会死锁，见 picker.py 模块文档）。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtWidgets import QFileDialog

from mangaproof.storage import picker
from mangaproof.utils.platform import PlatformFacts, use_platform

DESKTOP = PlatformFacts("linux", "x86_64", android_root=True)
ANDROID = PlatformFacts("linux", "arm64", qt_os_type="Android")
STORAGE = "/storage/emulated/0"
DOWNLOAD = f"{STORAGE}/Download"
DOCUMENTS = f"{STORAGE}/Documents"


@pytest.fixture()
def storage(monkeypatch, tmp_path):
    """只记录候选目录的实际查询，保留真实的文件和目录类型判断。"""
    is_dir = Path.is_dir
    targets = {path: tmp_path / path.lstrip("/") for path in (STORAGE, DOWNLOAD, DOCUMENTS)}
    probes = []

    def probe(path, *args, **kwargs):
        candidate = path.as_posix()
        if candidate in targets:
            probes.append(candidate)
            path = targets[candidate]
        return is_dir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "is_dir", probe)
    return targets[STORAGE], probes


def _capture(monkeypatch, return_value):
    """把 QFileDialog 的两个静态方法换成记录参数的桩。

    注意两者返回形状不同：`getOpenFileName` 返回 `(path, selected_filter)`，
    `getExistingDirectory` 返回 `path`。
    """
    calls: list[tuple] = []

    def fake_open(*args, **kwargs):
        calls.append(("open", args, kwargs))
        return (return_value, "")

    def fake_dir(*args, **kwargs):
        calls.append(("folder", args, kwargs))
        return return_value

    monkeypatch.setattr(QFileDialog, "getOpenFileName", staticmethod(fake_open))
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", staticmethod(fake_dir))
    return calls


# --------------------------------------------------------------------- 桌面

def test_desktop_passes_no_options(monkeypatch):
    """桌面：与改造前完全一致 —— 标题/初始目录/过滤器老三样，options 为空。"""
    calls = _capture(monkeypatch, "/tmp/x.psd")
    with use_platform(DESKTOP):
        assert picker.pick_psd_file(None) == "/tmp/x.psd"
    kind, args, kwargs = calls[-1]
    assert kind == "open"
    assert args[1] == "打开单个 PSD"
    assert args[2] == ""                                   # 桌面初始目录不变
    assert args[3] == "PSD/PSB 文件 (*.psd *.psb)"
    assert kwargs["options"] == QFileDialog.Option(0)      # 不带任何选项


def test_desktop_folder_passes_no_options(monkeypatch):
    calls = _capture(monkeypatch, "/tmp/dir")
    with use_platform(DESKTOP):
        assert picker.pick_folder(None) == "/tmp/dir"
    kind, args, kwargs = calls[-1]
    assert kind == "folder"
    assert args[1] == "打开漫画文件夹"
    assert args[2] == ""
    assert kwargs["options"] == QFileDialog.Option(0)      # 桌面不加 ShowDirsOnly


def test_desktop_no_android_start_dir(monkeypatch, storage):
    """桌面不许探 Android 目录（避免任何多余的文件系统访问）。"""
    root, probes = storage
    (root / "Download").mkdir(parents=True)
    calls = _capture(monkeypatch, "")
    with use_platform(DESKTOP):
        picker.pick_psd_file()
        picker.pick_folder()
    assert probes == []
    assert [args[2] for _, args, _ in calls] == ["", ""]


# --------------------------------------------------------------------- Android

def test_android_file_uses_widget_dialog(monkeypatch, storage):
    """Android：必须带 DontUseNativeDialog，否则会走 Qt 原生 SAF 对话框并死锁。"""
    root, probes = storage
    (root / "Download").mkdir(parents=True)
    (root / "Documents").mkdir()
    calls = _capture(monkeypatch, "/storage/emulated/0/a.psd")
    with use_platform(ANDROID):
        assert picker.pick_psd_file(None) == "/storage/emulated/0/a.psd"
    assert probes == [DOWNLOAD]
    kind, args, kwargs = calls[-1]
    assert kind == "open"
    assert args == (None, "打开单个 PSD", DOWNLOAD, "PSD/PSB 文件 (*.psd *.psb)")
    assert kwargs["options"] == QFileDialog.Option.DontUseNativeDialog


def test_android_folder_uses_widget_dialog_with_dirs_only(monkeypatch, storage):
    root, probes = storage
    (root / "Documents").mkdir(parents=True)
    (root / "Download").touch()  # 同名普通文件不可作为起始目录
    calls = _capture(monkeypatch, "/storage/emulated/0/manga")
    with use_platform(ANDROID):
        assert picker.pick_folder(None) == "/storage/emulated/0/manga"
    assert probes == [DOWNLOAD, DOCUMENTS]
    kind, args, kwargs = calls[-1]
    assert kind == "folder"
    assert args == (None, "打开漫画文件夹", DOCUMENTS)
    opts = kwargs["options"]
    assert opts & QFileDialog.Option.DontUseNativeDialog
    assert opts & QFileDialog.Option.ShowDirsOnly


@pytest.mark.parametrize("select", [picker.pick_psd_file, picker.pick_folder])
@pytest.mark.parametrize("start", [STORAGE, ""])
def test_android_start_dir_falls_back_to_storage_or_qt(monkeypatch, storage, select, start):
    """常用子目录均不存在时尝试存储根目录，仍不可用时交给 Qt。"""
    root, probes = storage
    if start:
        root.mkdir(parents=True)
    calls = _capture(monkeypatch, "")
    with use_platform(ANDROID):
        select()
    assert probes == [DOWNLOAD, DOCUMENTS, STORAGE]
    assert calls[0][1][2] == start


# --------------------------------------------------------------------- 取消语义

@pytest.mark.parametrize("platform", [DESKTOP, ANDROID])
def test_cancel_returns_empty_string(monkeypatch, storage, platform):
    """取消的返回值语义与 QFileDialog 一致（空串），调用方据此不打开任务。"""
    _capture(monkeypatch, "")
    with use_platform(platform):
        assert picker.pick_psd_file(None) == ""
        assert picker.pick_folder(None) == ""
