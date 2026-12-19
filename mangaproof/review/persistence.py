# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""任务持久化与文件身份验证（需求 §5～§10、§58）。

- 单 PSD：同目录同名 <name>.mangaproof.json；
- 文件夹：<folder>/.mangaproof.json；
- 单文件匹配：文件大小 + 完整 SHA-256（需求 §7.2）；
- 文件夹匹配：2～3 个抽样 Hash + 其他文件 Size 检查（需求 §7.3～§7.6）；
- 绝不通过 PSD 内部结构做身份验证（需求 §7.1）。
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import shutil
from collections.abc import Callable
from concurrent.futures import CancelledError
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from itertools import chain
from pathlib import Path
from typing import List, Optional, Tuple

from mangaproof.review.state import FileRecord, TaskState
from mangaproof.utils import hashing

log = logging.getLogger("mangaproof.review.persistence")

PROGRESS_SUFFIX = ".mangaproof.json"
FOLDER_PROGRESS_NAME = ".mangaproof.json"

# 验证失败的文件级类型（仅详细验证报告使用；旧 verify_* 仍只返回第一条原因）。
FAILURE_MISSING = "missing"
FAILURE_UNREADABLE = "unreadable"
FAILURE_SIZE = "size"
FAILURE_HASH = "hash"


@dataclass(frozen=True)
class FileFailure:
    """一个身份验证失败的文件及类型/说明（供实验性详情弹窗使用）。"""

    relative_path: str
    kind: str
    detail: str


@dataclass
class VerificationReport:
    """完整验证结果；reason 始终是第一条失败原因（与旧 verify_* 一致）。"""

    ok: bool
    reason: str
    failures: List[FileFailure] = field(default_factory=list)


class LoadCancelled(CancelledError):
    """用户取消加载（由 progress_cb 抛出，逐级向上传播）。"""


def now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------------------
# 进度文件路径（需求 §6.1、§6.2）
# ---------------------------------------------------------------------------

def progress_path_for_single(psd_path: Path) -> Path:
    """001.psd → 001.mangaproof.json"""
    return psd_path.with_name(psd_path.stem + PROGRESS_SUFFIX)


def progress_path_for_folder(folder: Path) -> Path:
    """Chapter01/ → Chapter01/.mangaproof.json"""
    return folder / FOLDER_PROGRESS_NAME


# ---------------------------------------------------------------------------
# 身份记录（需求 §7.3）
# ---------------------------------------------------------------------------

def sample_indices(count: int) -> List[int]:
    """抽样 Hash 文件索引：1～2 全部；3～9 两个；≥10 三个（首/中/尾分散）。"""
    if count <= 2:
        return list(range(count))
    if count <= 9:
        return [0, count - 1]
    mid = (count - 1) // 2
    indices = [0, mid, count - 1]
    return sorted(set(indices))


def build_file_records(
    files: List[Path], base_dir: Path, progress_cb=None
) -> Tuple[List[FileRecord], List[Path]]:
    """为任务建立文件身份记录。

    files 需已按自然排序；返回 (records, 抽样文件绝对路径列表)。
    相对路径统一使用 posix 风格（/），保证跨平台一致。
    progress_cb(done, total, message)：耗时步骤（Hash）时回调。
    """
    base = base_dir.resolve()
    records: List[FileRecord] = []
    samples = sample_indices(len(files))
    sample_paths: List[Path] = []
    for idx, path in enumerate(files):
        abs_path = path.resolve()
        rel = abs_path.relative_to(base).as_posix()
        if progress_cb:
            progress_cb(idx, len(files), f"记录文件身份：{abs_path.name}")
        size = hashing.file_size(abs_path)
        mtime = abs_path.stat().st_mtime
        sha = None
        if idx in samples:
            if progress_cb:
                progress_cb(idx, len(files), f"计算 SHA-256：{abs_path.name}")
            sha = hashing.file_sha256(abs_path)
            sample_paths.append(abs_path)
        records.append(
            FileRecord(
                relative_path=rel,
                file_name=abs_path.name,
                size=size,
                mtime=mtime,
                sample_sha256=sha,
            )
        )
    return records, sample_paths


# ---------------------------------------------------------------------------
# 匹配验证（需求 §7.2～§7.6）
# ---------------------------------------------------------------------------

_ProgressCallback = Callable[[int, int, str], None]


def _verify_file(
    record: FileRecord,
    path: Path | None,
    progress_cb: _ProgressCallback | None,
    *,
    single: bool,
    index: int = 0,
    total: int = 1,
) -> FileFailure | None:
    """核验一条记录。扫描列表中缺项视为缺失，已选路径的大小或哈希读取失败视为不可读。"""
    rel = record.relative_path
    if path is None:
        kind = "抽样文件" if record.sample_sha256 else "任务文件"
        return FileFailure(rel, FAILURE_MISSING, f"{kind}缺失：{rel}")

    # 单文件可改名。详情仍按旧名关联进度，读取与进度提示使用实际路径。
    label = (rel or path.name) if single else rel

    def unreadable(exc: OSError) -> FileFailure:
        detail = f"无法读取文件：{exc}" if single else f"无法读取 {rel}：{exc}"
        return FileFailure(label, FAILURE_UNREADABLE, detail)

    try:
        size = hashing.file_size(path)
    except OSError as exc:
        return unreadable(exc)
    if size != record.size:
        if single:
            detail = f"文件大小不匹配（任务记录 {record.size} 字节，当前文件 {size} 字节）"
        else:
            kind = "抽样文件" if record.sample_sha256 else "文件"
            detail = f"{kind}大小不匹配：{rel}（任务记录 {record.size}，实际 {size}）"
        return FileFailure(label, FAILURE_SIZE, detail)

    if not single and not record.sample_sha256:
        return None

    # 回调可能抛出 LoadCancelled 等异常，不应当作文件读取失败。
    if progress_cb:
        message = (
            f"验证文件身份（SHA-256）：{path.name}" if single
            else f"验证抽样文件（SHA-256）：{rel}"
        )
        progress_cb(index, total, message)
    try:
        sha = hashing.file_sha256(path)
    except OSError as exc:
        return unreadable(exc)
    if record.sample_sha256 and sha != record.sample_sha256:
        detail = (
            "SHA-256 不匹配：当前文件与任务记录不是同一个 PSD" if single
            else f"抽样文件 SHA-256 不匹配：{rel}"
        )
        return FileFailure(label, FAILURE_HASH, detail)
    return None


def verify_single(task: TaskState, actual_file: Path, progress_cb=None) -> Tuple[bool, str]:
    """单 PSD 验证：文件大小 + 完整 SHA-256。"""
    report = verify_single_report(task, actual_file, progress_cb)
    return report.ok, report.reason


def verify_single_report(task: TaskState, actual_file: Path, progress_cb=None) -> VerificationReport:
    """单 PSD 的完整验证报告。"""
    if not task.files:
        return VerificationReport(False, "任务中没有文件记录")
    failure = _verify_file(task.files[0], actual_file, progress_cb, single=True)
    if failure is not None:
        return VerificationReport(False, failure.detail, [failure])
    return VerificationReport(True, "")


def _verify_folder(
    task: TaskState,
    actual_files: List[Path],
    base_dir: Path,
    progress_cb: _ProgressCallback | None,
    *,
    collect_all: bool,
) -> VerificationReport:
    """按任务记录先验证抽样文件，再验证其余文件大小；忽略扫描到的额外文件。"""
    if not task.files:
        return VerificationReport(False, "任务中没有文件记录")

    base = base_dir.resolve()
    actual_map = {}
    for path in actual_files:
        resolved = path.resolve()
        actual_map[resolved.relative_to(base).as_posix()] = resolved

    samples = [record for record in task.files if record.sample_sha256]
    others = (record for record in task.files if not record.sample_sha256)
    failures: List[FileFailure] = []
    for index, record in enumerate(chain(samples, others)):
        failure = _verify_file(
            record, actual_map.get(record.relative_path), progress_cb,
            single=False, index=index, total=len(samples),
        )
        if failure is not None:
            failures.append(failure)
            if not collect_all:
                break

    if failures:
        return VerificationReport(False, failures[0].detail, failures)
    return VerificationReport(True, f"验证通过（抽样 {len(samples)} 个 Hash + 全部 Size）")


def verify_folder(
    task: TaskState,
    actual_files: List[Path],
    base_dir: Path,
    progress_cb=None,
) -> Tuple[bool, str]:
    """文件夹验证（需求 §7.4）：首个文件验证失败即停止。"""
    report = _verify_folder(task, actual_files, base_dir, progress_cb, collect_all=False)
    return report.ok, report.reason


def verify_folder_report(
    task: TaskState,
    actual_files: List[Path],
    base_dir: Path,
    progress_cb=None,
) -> VerificationReport:
    """文件夹任务完整验证报告，收集所有失败文件。"""
    return _verify_folder(task, actual_files, base_dir, progress_cb, collect_all=True)


# ---------------------------------------------------------------------------
# 保存 / 加载（需求 §8、§9、§10）
# ---------------------------------------------------------------------------

def save_task(task: TaskState, path: Path, backup_on_conflict: bool = False) -> None:
    """原子写入任务文件（临时文件 + replace）。"""
    task.updated_at = now_iso()
    path.parent.mkdir(parents=True, exist_ok=True)
    # 19 字节的临时名适配旧路径上限，独占创建沿用普通文件的权限和 umask。
    tmp = path.with_name(f".{secrets.token_hex(7)}.tmp")
    stream = tmp.open("x", encoding="utf-8")
    replaced = False
    try:
        json.dump(task.to_dict(), stream, ensure_ascii=False, indent=2)
        stream.close()
        os.replace(tmp, path)
        replaced = True
    finally:
        if not replaced:
            # 关闭时刷新缓冲区也可能失败，不能掩盖最初的写入或序列化错误。
            with suppress(OSError):
                stream.close()
            with suppress(OSError):
                tmp.unlink()


def load_task(path: Path) -> TaskState:
    with open(path, "r", encoding="utf-8") as f:
        raw = json.load(f)
    if not isinstance(raw, dict):
        raise ValueError("任务文件格式错误：根节点必须是对象")
    task = TaskState.from_dict(raw)
    # schema version 高于当前 → 拒绝加载（避免数据损坏）
    if task.schema_version > 1:
        raise ValueError(
            f"任务文件 schema_version={task.schema_version} 高于本程序支持的版本"
        )
    return task


def backup_progress_file(path: Path) -> Optional[Path]:
    """把旧进度文件复制备份为 .bak-<时间戳>，保留原文件，返回备份路径。

    文件不存在返回 None；复制失败抛出 OSError，由调用方中止操作并提示。
    同秒重名时追加序号，避免覆盖已有备份。
    """
    if not path.exists():
        return None
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = path.with_name(path.name + f".bak-{stamp}")
    serial = 1
    while backup.exists():
        backup = path.with_name(path.name + f".bak-{stamp}-{serial}")
        serial += 1
    shutil.copy2(path, backup)
    return backup


def create_task_single(psd_path: Path, progress_cb=None) -> Tuple[TaskState, List[Path]]:
    """为单个 PSD 创建新任务（完整 SHA-256 身份）。"""
    psd_path = psd_path.resolve()
    records, samples = build_file_records([psd_path], psd_path.parent, progress_cb)
    task = TaskState(
        task_name=psd_path.stem,
        task_type="single",
        source=str(psd_path),
        current_file=records[0].relative_path,
        files=records,
        created_at=now_iso(),
        updated_at=now_iso(),
    )
    return task, samples


def create_task_folder(folder: Path, files: List[Path], progress_cb=None) -> Tuple[TaskState, List[Path]]:
    """为文件夹创建新任务（抽样 Hash 身份）。"""
    folder = folder.resolve()
    records, samples = build_file_records(files, folder, progress_cb)
    task = TaskState(
        task_name=folder.name,
        task_type="folder",
        source=str(folder),
        current_file=records[0].relative_path if records else "",
        files=records,
        created_at=now_iso(),
        updated_at=now_iso(),
    )
    return task, samples
