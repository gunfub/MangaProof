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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from PySide6.QtCore import QThread, Signal

from mangaproof.config.settings import preload_window_offsets
from mangaproof.psd.document import PSDDocument
from mangaproof.psd.loader import scan_psd_files
from mangaproof.review import persistence
from mangaproof.review.persistence import (
    FileFailure,
    LoadCancelled,
    create_task_folder,
    create_task_single,
    load_task,
    progress_path_for_folder,
    progress_path_for_single,
    verify_folder_report,
    verify_folder,
    verify_single,
    verify_single_report,
)
from mangaproof.review.recovery import (
    ACTION_IGNORE_DIFFERENCES,
    rebuild_recovered_task,
)
from mangaproof.review.state import TaskState

log = logging.getLogger("mangaproof.ui.task_loader")

KIND_OK = "ok"                 # 任务就绪（含恢复或新建）
KIND_MISMATCH = "mismatch"     # 进度文件验证失败，禁止恢复
KIND_TASK_FILE_ERROR = "task_file_error"  # 进度文件损坏/不可读/版本过高
KIND_NO_FILES = "no_files"     # 文件夹中没有 PSD
KIND_CANCELLED = "cancelled"   # 用户取消


@dataclass
class TaskLoadResult:
    kind: str
    task: Optional[TaskState] = None
    base_dir: Optional[Path] = None
    layer_ids_by_file: Dict[str, List[str]] = field(default_factory=dict)
    layer_names_by_file: Dict[str, List[str]] = field(default_factory=dict)
    docs: Dict[str, object] = field(default_factory=dict)   # rel -> PSDDocument
    reason: str = ""
    rebind: bool = False        # 原路径与当前选择不同（需求 §7.7）
    file_errors: List[str] = field(default_factory=list)
    # 实验性恢复相关（开关关闭时保持为空）
    failures: List[FileFailure] = field(default_factory=list)
    recovery_action: str = ""
    ignored_failures: List[FileFailure] = field(default_factory=list)


def _parse_task_files(
    task: TaskState,
    base_dir: Path,
    layer_cache,
    cb,
) -> tuple[Dict[str, List[str]], Dict[str, List[str]], Dict[str, object], List[str]]:
    """逐个解析 PSD 图层树（每个 PSD 只解析一次，需求 §59）。

    流式扫描：解析一页 → 存 ids/names → 窗口外页面立即释放，
    只保留「当前页 + 邻域」的完整文档对象（邻域范围按平台，见
    preload_window_offsets：桌面 6 页 / Android 3 页）。这样打开大书时
    内存峰值 O(窗口) 而非 O(全书)（文档结构 ≈ 文件大小）。
    """
    layer_ids: Dict[str, List[str]] = {}
    layer_names: Dict[str, List[str]] = {}
    docs: Dict[str, object] = {}
    errors: List[str] = []
    total = len(task.files)
    keep = _window_set(task)
    for i, record in enumerate(task.files):
        rel = record.relative_path
        cb(i, total, f"解析 PSD（{i + 1}/{total}）：{record.file_name}")
        try:
            doc = PSDDocument(
                base_dir / rel,
                layer_cache=layer_cache,
            )
            ids = [info.id for info in doc.layers]
            names = [info.name for info in doc.layers]
            layer_ids[rel] = ids
            layer_names[rel] = names
            if rel in keep:
                docs[rel] = doc
            else:
                # 窗口外：只留 id/name 列表（监制进度数据源），
                # 文档对象立即释放，重看时按需重建。
                doc.release()
        except Exception as exc:
            log.warning("解析失败 %s：%s", rel, exc)
            errors.append(f"{rel}：无法读取该 PSD 文件")
    cb(total, total, "加载完成")
    return layer_ids, layer_names, docs, errors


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
        layer_cache=None,           # 共享图层像素 LRU（内存策略统一预算）
        collect_failures: bool = False,  # 实验性开关开启时收集全部失败文件
        parent=None,
    ):
        super().__init__(parent)
        self._mode = mode
        self._path = Path(path)
        self._recursive = recursive
        self._force_fresh = force_fresh
        self._layer_cache = layer_cache
        self._collect_failures = collect_failures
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

    def _load(self) -> TaskLoadResult:
        if self._mode == "single":
            return self._load_single()
        return self._load_folder()

    def _load_folder(self) -> TaskLoadResult:
        folder = self._path
        files = scan_psd_files(folder, self._recursive)
        self._cb(0, max(len(files), 1), f"扫描 PSD 文件：找到 {len(files)} 个")
        if not files:
            return TaskLoadResult(kind=KIND_NO_FILES)

        task: Optional[TaskState] = None
        progress_path = progress_path_for_folder(folder)
        if not self._force_fresh and progress_path.exists():
            try:
                task = load_task(progress_path)
            except Exception as exc:  # noqa: BLE001 —— 损坏/结构异常都归为读取失败
                log.warning("读取进度文件失败：%s", exc, exc_info=True)
                return TaskLoadResult(
                    kind=KIND_TASK_FILE_ERROR,
                    reason=str(exc) or type(exc).__name__,
                )
            if task is not None:
                report = None
                if self._collect_failures:
                    report = verify_folder_report(
                        task, files, folder, progress_cb=self._cb
                    )
                    ok, reason = report.ok, report.reason
                else:
                    ok, reason = verify_folder(
                        task, files, folder, progress_cb=self._cb
                    )
                if ok:
                    rebind = bool(task.source) and Path(task.source) != folder.resolve()
                    return self._parse(task, folder, rebind=rebind)
                return TaskLoadResult(
                    kind=KIND_MISMATCH,
                    reason=reason,
                    task=task,
                    failures=list(report.failures) if report is not None else [],
                )

        task, _ = create_task_folder(folder, files, progress_cb=self._cb)
        return self._parse(task, folder, rebind=False)

    def _load_single(self) -> TaskLoadResult:
        path = self._path
        task: Optional[TaskState] = None
        progress_path = progress_path_for_single(path)
        if not self._force_fresh and progress_path.exists():
            try:
                task = load_task(progress_path)
            except Exception as exc:  # noqa: BLE001 —— 损坏/结构异常都归为读取失败
                log.warning("读取进度文件失败：%s", exc, exc_info=True)
                return TaskLoadResult(
                    kind=KIND_TASK_FILE_ERROR,
                    reason=str(exc) or type(exc).__name__,
                )
            if task is not None:
                report = None
                if self._collect_failures:
                    report = verify_single_report(task, path, progress_cb=self._cb)
                    ok, reason = report.ok, report.reason
                else:
                    ok, reason = verify_single(task, path, progress_cb=self._cb)
                if ok:
                    rebind = bool(task.source) and Path(task.source) != path.resolve()
                    return self._parse(task, path.parent, rebind=rebind)
                return TaskLoadResult(
                    kind=KIND_MISMATCH,
                    reason=reason,
                    task=task,
                    failures=list(report.failures) if report is not None else [],
                )

        task, _ = create_task_single(path, progress_cb=self._cb)
        return self._parse(task, path.parent, rebind=False)

    def _parse(self, task: TaskState, base_dir: Path, rebind: bool) -> TaskLoadResult:
        """解析任务内 PSD 图层树并构造加载结果。"""
        layer_ids, layer_names, docs, errors = _parse_task_files(
            task, base_dir, self._layer_cache, self._cb
        )
        return TaskLoadResult(
            kind=KIND_OK,
            task=task,
            base_dir=base_dir,
            layer_ids_by_file=layer_ids,
            layer_names_by_file=layer_names,
            docs=docs,
            rebind=rebind,
            file_errors=errors,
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
        failures=(),
        recursive: bool = False,
        layer_cache=None,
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
        source_path = self._path
        if self._mode == "single":
            files = [source_path]
            base_dir = source_path.parent
        else:
            files = scan_psd_files(source_path, self._recursive)
            self._cb(0, max(len(files), 1), f"扫描 PSD 文件：找到 {len(files)} 个")
            base_dir = source_path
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
        rebind = bool(task.source) and Path(task.source) != source_path.resolve()
        layer_ids, layer_names, docs, errors = _parse_task_files(
            task, base_dir, self._layer_cache, self._cb
        )
        return TaskLoadResult(
            kind=KIND_OK,
            task=task,
            base_dir=base_dir,
            layer_ids_by_file=layer_ids,
            layer_names_by_file=layer_names,
            docs=docs,
            rebind=rebind,
            file_errors=errors,
            recovery_action=self._action,
            ignored_failures=(
                list(self._failures)
                if self._action == ACTION_IGNORE_DIFFERENCES
                else []
            ),
        )


def _window_set(task: TaskState, offsets: Optional[tuple[int, ...]] = None) -> set:
    """任务打开时保留完整文档对象的窗口集合。

    与 MainWindow 的预热/驱逐窗口**同源**（都取 preload_window_offsets）：
    桌面 = 当前页 + 后 3 + 前 1 + 前 2 回看松弛（共 6 页）；
    Android = 前 1 + 当前 + 后 1（共 3 页）。当前页无效时退化为「第一页 + 后 3」。

    offsets 仅供测试注入平台取值；生产路径一律走平台函数。
    """
    rels = [r.relative_path for r in task.files]
    try:
        i = rels.index(task.current_file)
    except ValueError:
        i = 0
    span = preload_window_offsets() if offsets is None else offsets
    keep = {
        rels[i + d]
        for d in span
        if 0 <= i + d < len(rels)
    }
    return keep or {rels[0]} if rels else set()
