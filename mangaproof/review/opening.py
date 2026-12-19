# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""打开任务的命令、加载结果和交接规则。文档仅随结果传递，不在这里解码。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from enum import Enum, StrEnum, auto
from pathlib import Path
from types import MappingProxyType
from typing import Generic, Literal, TypeVar

from mangaproof.review.persistence import FileFailure
from mangaproof.review.recovery import ACTION_CLEAR_FAILED, ACTION_IGNORE_DIFFERENCES
from mangaproof.review.session import LoadRequest, TaskSession, scanned_pages
from mangaproof.review.state import TaskState

Document = TypeVar("Document")


class LoadKind(StrEnum):
    OK = "ok"
    MISMATCH = "mismatch"
    TASK_FILE_ERROR = "task_file_error"
    NO_FILES = "no_files"
    CANCELLED = "cancelled"


class OpenChoice(StrEnum):
    RESELECT = "reselect"
    ABANDON = "abandon"
    CANCEL = "cancel"
    CLEAR_FAILED = ACTION_CLEAR_FAILED
    IGNORE_DIFFERENCES = ACTION_IGNORE_DIFFERENCES


@dataclass(frozen=True)
class LoadTask:
    request: LoadRequest
    recursive: bool
    experimental: bool
    force_fresh: bool = False


@dataclass(frozen=True)
class RecoverTask:
    request: LoadRequest
    recursive: bool
    action: OpenChoice
    task: TaskState
    failures: tuple[FileFailure, ...]


@dataclass(frozen=True)
class OpenProblem:
    """只有完整验证过的身份不匹配才提供实验性恢复。重试始终复用原路径和修订。"""

    load: LoadTask
    reason: str
    unreadable: bool
    recoverable_task: TaskState | None = None
    failures: tuple[FileFailure, ...] = ()

    def retry(self, choice: OpenChoice) -> LoadTask | RecoverTask | None:
        """返回须先备份的重试命令。取消和重选都不得备份或使用原任务重试。"""
        if choice == OpenChoice.ABANDON:
            return replace(self.load, force_fresh=True)
        if self.recoverable_task is not None and choice in (
            OpenChoice.CLEAR_FAILED, OpenChoice.IGNORE_DIFFERENCES,
        ):
            return RecoverTask(
                self.load.request, self.load.recursive, OpenChoice(choice),
                self.recoverable_task, self.failures,
            )
        return None


class Handoff(Enum):
    READY = auto()
    STALE = auto()
    BLOCKED = auto()


@dataclass(frozen=True)
class ReadyTask(Generic[Document]):
    request: LoadRequest
    task: TaskState
    base_dir: Path
    layer_ids_by_file: Mapping[str, tuple[str, ...]]
    layer_names_by_file: Mapping[str, tuple[str, ...]]
    docs: Mapping[str, Document]
    confirm_rebind: bool
    file_errors: tuple[str, ...]
    recovery: OpenChoice | None
    ignored_failures: tuple[FileFailure, ...]

    def prepare_handoff(
        self, session: TaskSession, *, prepare_switch: Callable[[bool], bool],
        write: Callable[[TaskState, Path], None],
    ) -> Handoff:
        """确认后再查旧进度。旧任务安全停下后才写恢复结果，写入异常交调用者恢复预加载。"""
        if not session.can_accept(self.request):
            return Handoff.STALE
        if session.task is not None and not prepare_switch(self.request.reopening):
            return Handoff.BLOCKED
        if self.recovery is not None or self.request.from_alias:
            self.request.save_recovery(self.task, write)
        return Handoff.READY


class LoadExit(Enum):
    NO_FILES = auto()
    CANCELLED = auto()


@dataclass
class TaskLoadResult(Generic[Document]):
    """保留加载线程的信号载荷。先按发起命令校验并分类，只有 ReadyTask 可交接。"""

    kind: LoadKind | Literal["ok", "mismatch", "task_file_error", "no_files", "cancelled"]
    task: TaskState | None = None
    base_dir: Path | None = None
    layer_ids_by_file: dict[str, list[str]] = field(default_factory=dict)
    layer_names_by_file: dict[str, list[str]] = field(default_factory=dict)
    docs: dict[str, Document] = field(default_factory=dict)
    reason: str = ""
    rebind: bool = False
    file_errors: list[str] = field(default_factory=list)
    failures: list[FileFailure] = field(default_factory=list)
    recovery_action: str = ""
    ignored_failures: list[FileFailure] = field(default_factory=list)

    def resolve(self, command: LoadTask | RecoverTask) -> LoadExit | OpenProblem | ReadyTask[Document]:
        kind = LoadKind(self.kind)
        if kind == LoadKind.CANCELLED:
            return LoadExit.CANCELLED
        if isinstance(command, LoadTask):
            if kind == LoadKind.NO_FILES:
                return LoadExit.NO_FILES
            if not command.force_fresh:
                if kind == LoadKind.TASK_FILE_ERROR:
                    return OpenProblem(command, self.reason, unreadable=True)
                if kind == LoadKind.MISMATCH:
                    return OpenProblem(
                        command, self.reason, False,
                        self.task if command.experimental else None, tuple(self.failures),
                    )

        recovery = command.action if isinstance(command, RecoverTask) else None
        if kind != LoadKind.OK or self.recovery_action != (recovery or ""):
            raise ValueError("加载结果与请求的操作不匹配")
        request = command.request
        task = self.task
        single = request.mode == "single"
        expected_dir = request.path.parent if single else request.path
        if (
            not isinstance(task, TaskState) or task.task_type != request.mode
            or self.base_dir != expected_dir
        ):
            raise ValueError("加载结果缺少任务或与所选路径不匹配")
        if single and (len(task.files) != 1 or task.files[0].relative_path != request.path.name):
            raise ValueError("单文件任务与所选文件不匹配")
        pages = scanned_pages(task, self.layer_ids_by_file, self.layer_names_by_file)
        if not pages:
            raise ValueError("没有可读取的 PSD 文件")
        first = task.current_file if task.current_file in pages else pages[0]
        if not isinstance(self.docs, Mapping) or self.docs.get(first) is None:
            raise ValueError("加载结果缺少初始页文档")
        # 确认弹窗会处理事件，接管前原信号载荷的容器仍可能被其他接收者修改。
        return ReadyTask(
            request, task, expected_dir,
            MappingProxyType({rel: tuple(self.layer_ids_by_file[rel]) for rel in pages}),
            MappingProxyType({rel: tuple(self.layer_names_by_file[rel]) for rel in pages}),
            MappingProxyType(dict(self.docs)), self.rebind or request.from_alias,
            tuple(self.file_errors), recovery, tuple(self.ignored_failures),
        )
