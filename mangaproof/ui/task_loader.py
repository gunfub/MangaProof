# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""后台任务加载器：打开 PSD/文件夹时把耗时操作放到子线程。

耗时步骤（扫描、抽样 SHA-256 验证、逐个 PSD 解析图层树）全部在
QThread 中执行，通过 progress(done, total, message) 信号把阶段信息
推给 UI 的进度对话框，防止大批量 PSD 打开时界面假死。

主线程只负责：启动 worker、显示进度、处理结果（恢复/不匹配/新建/取消）。
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Literal

from PySide6.QtCore import QThread, Signal

from mangaproof.config.settings import preload_window_offsets
from mangaproof.preload import page_window
from mangaproof.psd.document import PSDDocument
from mangaproof.psd.image_cache import LayerImageCache
from mangaproof.psd.loader import PSDReadError, scan_psd_files
from mangaproof.review.persistence import (
    FileFailure,
    LoadCancelled,
    VerificationReport,
    create_task_folder,
    create_task_single,
    load_task,
    progress_path_for_folder,
    progress_path_for_single,
    verify_folder,
    verify_folder_report,
    verify_single_report,
)
from mangaproof.review.recovery import (
    ACTION_IGNORE_DIFFERENCES,
    rebuild_recovered_task,
)
from mangaproof.review.state import TaskState

log = logging.getLogger("mangaproof.ui.task_loader")

KIND_OK: Final = "ok"                 # 任务就绪（含恢复或新建）
KIND_MISMATCH: Final = "mismatch"     # 进度文件验证失败，禁止恢复
KIND_TASK_FILE_ERROR: Final = "task_file_error"  # 进度文件损坏/不可读/版本过高
KIND_NO_FILES: Final = "no_files"     # 文件夹中没有 PSD
KIND_CANCELLED: Final = "cancelled"   # 用户取消

_ProgressCallback = Callable[[int, int, str], None]


@dataclass
class TaskLoadResult:
    kind: Literal["ok", "mismatch", "task_file_error", "no_files", "cancelled"]
    task: TaskState | None = None
    base_dir: Path | None = None
    layer_ids_by_file: dict[str, list[str]] = field(default_factory=dict)
    layer_names_by_file: dict[str, list[str]] = field(default_factory=dict)
    docs: dict[str, PSDDocument] = field(default_factory=dict)
    reason: str = ""
    rebind: bool = False        # 原路径与当前选择不同（需求 §7.7）
    file_errors: list[str] = field(default_factory=list)
    # 实验性恢复相关（开关关闭时保持为空）
    failures: list[FileFailure] = field(default_factory=list)
    recovery_action: str = ""
    ignored_failures: list[FileFailure] = field(default_factory=list)


def _selected_files(
    mode: str, path: Path, recursive: bool, cb: _ProgressCallback
) -> tuple[list[Path], Path]:
    """返回选中的文件及其相对路径基准目录。只有文件夹任务需要扫描。"""
    if mode == "single":
        return [path], path.parent
    files = scan_psd_files(path, recursive)
    cb(0, max(len(files), 1), f"扫描 PSD 文件：找到 {len(files)} 个")
    return files, path


def _needs_rebind(task: TaskState, source: Path) -> bool:
    """按旧记录判断。单文件经链接打开时原路径可能相同，记录的文件名仍需迁移。"""
    if task.task_type == "single" and task.files and task.files[0].relative_path != source.name:
        return True
    return bool(task.source) and Path(task.source) != source


def _parse_task_files(
    task: TaskState,
    base_dir: Path,
    layer_cache: LayerImageCache | None,
    cb: _ProgressCallback,
    *,
    rebind: bool,
    offsets: tuple[int, ...],
) -> TaskLoadResult:
    """逐个解析 PSD 图层树（每个 PSD 只解析一次，需求 §59）。

    流式扫描：解析一页 → 存 ids/names → 窗口外页面立即释放，
    只保留「当前页 + 邻域」的完整文档对象（邻域范围按平台，见
    preload_window_offsets：桌面 6 页 / Android 3 页）。这样打开大书时
    内存峰值 O(窗口) 而非 O(全书)（文档结构 ≈ 文件大小）。
    """
    result = TaskLoadResult(kind=KIND_OK, task=task, base_dir=base_dir, rebind=rebind)
    total = len(task.files)
    # 首个解析成功的页就是会话将打开的页。优先尝试恢复位置，失败再按原顺序找。
    # 这样无需为两种可能各保留一个窗口，也不用在界面线程重新读取回退页。
    records = sorted(task.files, key=lambda record: record.relative_path != task.current_file)
    keep: set[str] = set()
    for i, record in enumerate(records):
        rel = record.relative_path
        cb(i, total, f"解析 PSD（{i + 1}/{total}）：{record.file_name}")
        try:
            doc = PSDDocument(base_dir / rel, layer_cache=layer_cache)
            layers = doc.layers
        except (PSDReadError, OSError) as exc:
            log.warning("解析失败 %s：%s", rel, exc)
            continue
        if not keep:
            keep = set(page_window(task, offsets, current=rel))
        result.layer_ids_by_file[rel] = [info.id for info in layers]
        result.layer_names_by_file[rel] = [info.name for info in layers]
        if rel in keep:
            result.docs[rel] = doc
        else:
            # 窗口外只留图层索引，重看时按需重建文档。
            doc.release()
    # 按任务原顺序提示。解析成功的零图层文件也会留下键。
    result.file_errors = [
        f"{record.relative_path}：无法读取该 PSD 文件"
        for record in task.files if record.relative_path not in result.layer_ids_by_file
    ]
    # 没有任何成功记录时不能交接任务，
    # 特别是实验性恢复不得把无法读取的 PSD 身份写回进度文件。
    if result.file_errors and not result.layer_ids_by_file:
        raise PSDReadError("\n".join(result.file_errors))
    cb(total, total, "加载完成")
    return result


class TaskLoadWorker(QThread):
    """后台加载线程。

    progress(done, total, message)：阶段进度；
    succeeded(TaskLoadResult)：完成（含取消/不匹配等非致命结果）；
    failed(str)：致命错误。
    """

    progress = Signal(int, int, str)
    succeeded = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        mode: str,                  # "single" | "folder"
        path: Path,
        recursive: bool = False,
        force_fresh: bool = False,  # 放弃旧进度，强制新建任务
        layer_cache: LayerImageCache | None = None,
        collect_failures: bool = False,  # 实验性开关开启时收集全部失败文件
        parent=None,
        *,
        progress_source: Path | None = None,
    ):
        super().__init__(parent)
        self._mode = mode
        self._path = Path(path)
        self._recursive = recursive
        self._force_fresh = force_fresh
        self._layer_cache = layer_cache
        self._offsets = preload_window_offsets()
        self._collect_failures = collect_failures
        self._progress_source = progress_source
        self._cancel = False

    def request_cancel(self) -> None:
        self._cancel = True

    # -- 线程入口 ----------------------------------------------------------

    def run(self) -> None:
        try:
            result = self._load()
        except LoadCancelled:
            self.succeeded.emit(TaskLoadResult(kind=KIND_CANCELLED))
            return
        except Exception as exc:
            log.exception("任务加载失败：%s", self._path)
            self.failed.emit(str(exc))
            return
        self.succeeded.emit(result)

    # -- 内部 --------------------------------------------------------------

    def _cb(self, done: int, total: int, message: str) -> None:
        """进度回调：转发进度；用户取消时抛出 LoadCancelled 中断。"""
        self.progress.emit(done, total, message)
        if self._cancel:
            raise LoadCancelled()

    def _verify(self, task: TaskState, path: Path, files: list[Path]) -> VerificationReport:
        # 单文件只验证一条记录。目录的普通模式需要在首错时停止读取。
        if self._mode == "single":
            return verify_single_report(task, path, progress_cb=self._cb)
        if self._collect_failures:
            return verify_folder_report(task, files, path, progress_cb=self._cb)
        ok, reason = verify_folder(task, files, path, progress_cb=self._cb)
        return VerificationReport(ok, reason)

    def _load(self) -> TaskLoadResult:
        single = self._mode == "single"
        path = self._path.resolve() if single else self._path
        files, base_dir = _selected_files(self._mode, path, self._recursive, self._cb)
        if not files:
            return TaskLoadResult(kind=KIND_NO_FILES)

        progress_path = self._progress_source or (
            progress_path_for_single(path) if single else progress_path_for_folder(path)
        )
        rebind = False
        if not self._force_fresh and progress_path.exists():
            try:
                task = load_task(progress_path)
                if single:
                    if task.task_type != "single" or len(task.files) != 1:
                        raise ValueError("单文件进度必须且只能包含一个 PSD 记录")
                elif task.task_type != "folder":
                    raise ValueError("该进度文件不属于文件夹任务")
            except (OSError, ValueError, TypeError, AttributeError, OverflowError, RecursionError) as exc:
                # 进度读取、版本和字段格式错误。文件身份验证与 PSD 解析另行处理。
                log.warning("读取进度文件失败：%s", exc, exc_info=True)
                return TaskLoadResult(
                    kind=KIND_TASK_FILE_ERROR,
                    reason=str(exc) or type(exc).__name__,
                )

            report = self._verify(task, path, files)
            if not report.ok:
                return TaskLoadResult(
                    kind=KIND_MISMATCH,
                    reason=report.reason,
                    task=task,
                    failures=report.failures if self._collect_failures else [],
                )

            source = path if single else path.resolve()
            rebind = _needs_rebind(task, source)
            if single:
                task.bind_single_filename(path)
            if rebind:
                task.source = str(source)
        elif single:
            task, _ = create_task_single(path, progress_cb=self._cb)
        else:
            task, _ = create_task_folder(path, files, progress_cb=self._cb)

        return _parse_task_files(
            task, base_dir, self._layer_cache, self._cb, rebind=rebind, offsets=self._offsets
        )


class TaskRecoveryWorker(QThread):
    """在后台执行实验性恢复：重建文件记录并解析 PSD。

    本线程**不创建备份、不写任务文件**：备份由主线程先完成，恢复后的任务文件
    由主线程在用户确认（含重新绑定提醒）后原子写入。取消/失败时原进度文件不变。
    """

    progress = Signal(int, int, str)
    succeeded = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        mode: str,
        path: Path,
        action: str,
        task: TaskState,
        failures: Iterable[FileFailure] = (),
        recursive: bool = False,
        layer_cache: LayerImageCache | None = None,
        parent=None,
    ):
        super().__init__(parent)
        self._mode = mode
        self._path = Path(path)
        self._action = action
        self._task = task
        self._failures = list(failures)
        self._recursive = recursive
        self._layer_cache = layer_cache
        self._offsets = preload_window_offsets()
        self._cancel = False

    def request_cancel(self) -> None:
        self._cancel = True

    def _cb(self, done: int, total: int, message: str) -> None:
        self.progress.emit(done, total, message)
        if self._cancel:
            raise LoadCancelled()

    def run(self) -> None:
        try:
            result = self._recover()
        except LoadCancelled:
            self.succeeded.emit(TaskLoadResult(kind=KIND_CANCELLED))
            return
        except OSError as exc:
            log.exception("恢复任务时无法读取文件：%s", self._path)
            self.failed.emit(f"无法读取文件：{exc}")
            return
        except Exception as exc:  # noqa: BLE001
            log.exception("恢复任务失败：%s", self._path)
            self.failed.emit(str(exc) or type(exc).__name__)
            return
        self.succeeded.emit(result)

    def _recover(self) -> TaskLoadResult:
        source_path = self._path.resolve()
        rebind = _needs_rebind(self._task, source_path)
        files, base_dir = _selected_files(self._mode, source_path, self._recursive, self._cb)
        if not files:
            raise ValueError("当前目录没有可读取的 PSD 文件")

        failed_paths = [failure.relative_path for failure in self._failures]
        task = rebuild_recovered_task(
            self._task,
            self._action,
            files,
            base_dir,
            source_path,
            failed_relative_paths=failed_paths,
            progress_cb=self._cb,
        )
        result = _parse_task_files(
            task, base_dir, self._layer_cache, self._cb, rebind=rebind, offsets=self._offsets
        )
        result.recovery_action = self._action
        if self._action == ACTION_IGNORE_DIFFERENCES:
            result.ignored_failures = list(self._failures)
        return result
