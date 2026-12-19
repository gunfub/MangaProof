# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""程序路径服务（需求 §56、§57）。启动时确定目录，兼容独立使用的组件。"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from mangaproof.utils.platform import PlatformFacts, is_frozen
from mangaproof_shared.paths import (
    ISSUE_SCHEMES_DIR_NAME,
    RECENT_FILE_NAME,
    SETTINGS_FILE_NAME,
    logs_dir as _logs_dir,
)


@dataclass(frozen=True, slots=True)
class PathContext:
    """可写程序目录、实际可执行文件和可选的 PyInstaller 资源目录。"""

    app_dir: Path
    executable: Path
    bundle_dir: Path | None = None

    @classmethod
    def from_entry(
        cls, *, entry_file: Path | None, executable: Path, frozen: bool,
        bundle_dir: Path | None = None,
    ) -> PathContext:
        executable = executable.resolve()
        if frozen or entry_file is None:
            # 冻结程序与无入口文件的解释器均使用可执行文件所在目录。
            directory = executable.parent
        else:
            entry = entry_file.resolve()
            directory = entry.parent
            # python -m mangaproof.main 与项目根的 main.py 使用同一目录。
            if entry.name == "main.py" and directory.name == "mangaproof":
                directory = directory.parent
        return cls(directory, executable, bundle_dir)

    @classmethod
    def detect(
        cls, *, entry_file: str | None = None, facts: PlatformFacts | None = None,
    ) -> PathContext:
        """控制台脚本和嵌入调用沿用宿主入口位置，Android 沿用应用私有目录。"""
        frozen = facts.frozen if facts else is_frozen()
        if not frozen and entry_file is None:
            entry_file = getattr(sys.modules.get("__main__"), "__file__", None)
        # 嵌入式解释器（含部分 Android 环境）可能没有 sys.executable。
        executable = sys.executable or entry_file or __file__
        bundle = getattr(sys, "_MEIPASS", None)
        return cls.from_entry(
            entry_file=Path(entry_file) if entry_file else None,
            executable=Path(executable), frozen=frozen,
            bundle_dir=Path(bundle) if bundle else None,
        )


_active: ContextVar[PathContext | None] = ContextVar("mangaproof.paths", default=None)


@contextmanager
def use_paths(context: PathContext) -> Iterator[None]:
    """只在本次启动内固定默认路径，嵌入调用结束后还原宿主的上下文。"""
    token = _active.set(context)
    try:
        yield
    finally:
        _active.reset(token)


def current_paths() -> PathContext:
    return _active.get() or PathContext.detect()


def get_app_dir() -> Path:
    return current_paths().app_dir


def resource_candidates(relative: Path) -> list[Path]:
    """应用图标和字体都先查程序目录，再查打包资源目录。"""
    context = current_paths()
    candidates = [context.app_dir / relative]
    if context.bundle_dir:
        candidates.append(context.bundle_dir / relative)
    return candidates


def settings_path() -> Path:
    return get_app_dir() / SETTINGS_FILE_NAME


def recent_paths_path() -> Path:
    return get_app_dir() / RECENT_FILE_NAME


def issue_schemes_dir() -> Path:
    return get_app_dir() / ISSUE_SCHEMES_DIR_NAME


def logs_dir() -> Path:
    return _logs_dir(get_app_dir())
