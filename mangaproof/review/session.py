# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""活动监制任务、导航和重开时的进度保护。会话只保存图层标识和名称。"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypeAlias

from mangaproof.review import navigator
from mangaproof.review.persistence import progress_path_for_folder, progress_path_for_single
from mangaproof.review.state import PASSED, UNREVIEWED, TaskState


log = logging.getLogger(__name__)

LoadMode: TypeAlias = Literal["single", "folder"]


@dataclass(frozen=True)
class Position:
    """空文件名表示画布尚未打开。文件已打开时，只有零图层页的索引为 -1。"""

    file: str = ""
    index: int = -1
    layer_id: str = ""


@dataclass(frozen=True)
class LoadRequest:
    """同一次打开、备份和恢复必须使用同一个目标和同一份进度快照。"""

    mode: LoadMode
    path: Path
    progress: Path
    source: Path
    reopen_revision: int | None

    @property
    def reopening(self) -> bool:
        return self.reopen_revision is not None

    @property
    def from_alias(self) -> bool:
        return self.source != self.progress

    def save_recovery(self, task: TaskState, write: Callable[[TaskState, Path], None]) -> None:
        if self.from_alias and self.progress.exists():
            raise FileExistsError("目标 PSD 已有进度文件，已取消迁移。请重新打开任务。")
        task.source = str(self.path)
        write(task, self.progress)


def scanned_pages(
    task: TaskState, ids: Mapping[str, Sequence[str]], names: Mapping[str, Sequence[str]],
) -> list[str]:
    """交接前和直接绑定时都校验索引。零图层页可读，解析失败的页没有键。"""
    scanned = [rel for rel in task.page_rows() if rel in ids]
    if any(rel not in names or len(ids[rel]) != len(names[rel]) for rel in scanned):
        raise ValueError("图层编号和名称数量不一致")
    return scanned


class TaskSession:
    """已显示的位置只在文档和图层可用时提交，预热期间仍可保存原位置。"""

    def __init__(self) -> None:
        # 关闭或交接时保留原任务供保存和后台读取，禁止编辑命令改变已保存的内容。
        self.read_only = False
        self._revision = 0
        self._save_error = ""
        self._task: TaskState | None = None
        self._base_dir: Path | None = None
        self._position = Position()
        self._ids: dict[str, tuple[str, ...]] = {}
        self._names: dict[str, tuple[str, ...]] = {}
        self._last_layer: dict[str, str] = {}

    @property
    def task(self) -> TaskState | None:
        return self._task

    @property
    def base_dir(self) -> Path | None:
        return self._base_dir

    @property
    def position(self) -> Position:
        return self._position

    def bind(
        self, task: TaskState, base_dir: Path,
        ids: Mapping[str, Sequence[str]], names: Mapping[str, Sequence[str]],
    ) -> None:
        # 先核对并复制工作线程的扫描结果。失败的候选不能破坏原会话。
        scanned = scanned_pages(task, ids, names)
        layer_ids = {rel: tuple(ids[rel]) for rel in scanned}
        layer_names = {rel: tuple(names[rel]) for rel in scanned}
        self.release()
        self._task = task
        self._base_dir = base_dir
        self._ids = layer_ids
        self._names = layer_names
        if task.current_file and task.current_layer:
            self._last_layer[task.current_file] = task.current_layer

    def release(self) -> None:
        self._task = None
        self._base_dir = None
        self._position = Position()
        self._ids.clear()
        self._names.clear()
        self._last_layer.clear()
        self._save_error = ""
        self._revision += 1

    @property
    def progress_path(self) -> Path | None:
        if self._task is None or self._base_dir is None:
            return None
        if self._task.task_type == "single":
            if not self._task.files:
                return None
            return progress_path_for_single(self._base_dir / self._task.files[0].relative_path)
        return progress_path_for_folder(self._base_dir)

    @property
    def revision(self) -> int:
        return self._revision

    def mark_changed(self) -> None:
        self._revision += 1

    @property
    def save_error(self) -> str:
        return self._save_error

    def save(self, write: Callable[[TaskState, Path], None]) -> bool:
        """编号和绑定可直接保存；即使写入失败也不能再接管此前的重开快照。"""
        if self._task is None:
            return True
        self.mark_changed()
        try:
            path = self.progress_path
            if path is None:
                raise ValueError("无法确定任务进度文件路径")
            write(self._task, path)
        except (OSError, TypeError, ValueError, RecursionError) as exc:
            log.exception("保存任务失败")
            self._save_error = str(exc) or type(exc).__name__
            return False
        self._save_error = ""
        log.info("任务已保存：%s", path)
        return True

    def prepare_open(
        self, mode: LoadMode, path: Path, *, save_current: Callable[[], bool],
    ) -> LoadRequest | None:
        """同路径先保存再读盘。其他目标等候选可用后才交接，取消不影响防抖。"""
        selection = Path(path).absolute()
        path = selection.resolve()
        progress = (
            progress_path_for_single(path) if mode == "single" else progress_path_for_folder(path)
        )
        revision = None
        source = progress
        if self.progress_path == progress:
            if not save_current():
                return None
            revision = self.revision
        elif mode == "single" and selection.is_symlink() and not progress.exists():
            # 旧版本在链接旁写进度。只有真实目标没有记录时才提供迁移。
            legacy = progress_path_for_single(selection)
            if legacy.exists():
                source = legacy
        return LoadRequest(mode, path, progress, source, revision)

    def can_accept(self, request: LoadRequest) -> bool:
        """重开期间的导航、编辑和直接保存都使读出的快照失效。"""
        return not request.reopening or request.reopen_revision == self.revision

    def register_layers(self, rel: str, ids: Sequence[str], names: Sequence[str]) -> None:
        """补齐未扫描的文件。空列表表示成功打开的零图层页。"""
        if self._task is None or navigator.file_index_by_rel(self._task, rel) is None:
            raise ValueError("文件不属于当前任务")
        if rel == self.position.file and tuple(ids) != self._ids[rel]:
            raise ValueError("当前打开的文件不能更换图层索引")
        if len(ids) != len(names):
            raise ValueError("图层编号和名称数量不一致")
        self._ids[rel] = tuple(ids)
        self._names[rel] = tuple(names)

    def is_scanned(self, rel: str) -> bool:
        return rel in self._ids

    def layer_ids(self, rel: str) -> tuple[str, ...]:
        return self._ids.get(rel, ())

    def layer_names(self, rel: str) -> tuple[str, ...]:
        return self._names.get(rel, ())

    def layer_snapshot(self) -> dict[str, list[str]]:
        """编号和报告线程各自持有独立快照。"""
        return {rel: list(ids) for rel, ids in self._ids.items()}

    def file_status(self, rel: str) -> str:
        if self._task is None or rel not in self._ids:
            return UNREVIEWED
        ids = self._ids[rel]
        return self._task.file_status(rel, ids) if ids else PASSED

    def counts(self) -> dict[str, int]:
        return self._task.count_all(self._ids) if self._task else {}

    def all_reviewed(self) -> bool:
        if self._task is None:
            return False
        counts = self.counts()
        return counts["total"] > 0 and self._task.is_review_complete(counts)

    @property
    def initial_file(self) -> str:
        if self._task and self._task.current_file in self._ids:
            return self._task.current_file
        return next(iter(self._ids), "")

    @property
    def file_index(self) -> int | None:
        if self._task is None:
            return None
        return navigator.file_index_by_rel(self._task, self.position.file)

    def file_at(self, index: int) -> str | None:
        if self._task is not None and 0 <= index < len(self._task.files):
            return self._task.files[index].relative_path
        return None

    def adjacent_file(self, step: int) -> str | None:
        """上下翻页跳过别名重复行和解析失败的文件，列表点选仍按原索引定位。"""
        if self._task is None or not step:
            return None
        rows = self._task.page_rows()
        i = rows.get(self.position.file)
        if i is None:
            return None
        while (rel := self.file_at(i + step)) is not None:
            if rows[rel] == i + step and self.is_scanned(rel):
                return rel
            i += step
        return None

    def layer_at(self, index: int) -> Position | None:
        rel = self.position.file
        ids = self.layer_ids(rel)
        if 0 <= index < len(ids):
            return Position(rel, index, ids[index])
        return None

    def file_target(self, rel: str, *, restore: bool = False) -> Position | None:
        """重开先找原位置，切页先找未监制层。不同文件的同名编号不可互用。"""
        if self._task is None or rel not in self._ids:
            return None
        ids = self._ids[rel]
        if not ids:
            return Position(rel)
        previous = self._last_layer.get(rel)
        index = ids.index(previous) if previous in ids else None
        if not restore or index is None:
            first = navigator.first_unreviewed_index(ids, self._task.reviews, rel)
            if first is not None:
                index = first
        if index is None:
            index = 0
        return Position(rel, index, ids[index])

    def select(self, target: Position) -> bool:
        """一次提交画布和进度位置。未解析文件、失效索引均不改变当前位置。"""
        if self.read_only or self._task is None or target.file not in self._ids:
            return False
        ids = self._ids[target.file]
        if ids:
            if not 0 <= target.index < len(ids) or ids[target.index] != target.layer_id:
                return False
            self._last_layer[target.file] = target.layer_id
        elif target.index != -1 or target.layer_id:
            return False
        self._position = target
        self._task.current_file = target.file
        self._task.current_layer = target.layer_id
        self.mark_changed()
        return True

    def next_unreviewed(self) -> Position | None:
        """先从当前层往后、再从页首查找；当前页已完成则按任务顺序循环翻页。"""
        if self._task is None:
            return None
        # 原始行号可能包含别名行，循环导航使用去重后的页序号。
        files = list(self._task.page_rows())
        try:
            current = files.index(self.position.file)
        except ValueError:
            return None
        for offset in range(len(files)):
            rel = files[(current + offset) % len(files)]
            ids = self.layer_ids(rel)
            index = navigator.next_unreviewed_in_list(
                ids, self._task.reviews, rel, self.position.index if offset == 0 else None,
            )
            if index is not None:
                return Position(rel, index, ids[index])
        return None
