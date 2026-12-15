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
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Tuple

from mangaproof.psd import loader
from mangaproof.review.state import FileRecord, TaskState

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


class LoadCancelled(Exception):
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
        size = loader.file_size(abs_path)
        mtime = abs_path.stat().st_mtime
        sha = None
        if idx in samples:
            if progress_cb:
                progress_cb(idx, len(files), f"计算 SHA-256：{abs_path.name}")
            sha = loader.file_sha256(abs_path)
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

def verify_single(task: TaskState, actual_file: Path, progress_cb=None) -> Tuple[bool, str]:
    """单 PSD 验证：文件大小 + 完整 SHA-256。"""
    if not task.files:
        return False, "任务中没有文件记录"
    record = task.files[0]
    try:
        size = loader.file_size(actual_file)
    except OSError as exc:
        return False, f"无法读取文件：{exc}"
    if size != record.size:
        return False, (
            f"文件大小不匹配（任务记录 {record.size} 字节，"
            f"当前文件 {size} 字节）"
        )
    if progress_cb:
        progress_cb(0, 1, f"验证文件身份（SHA-256）：{actual_file.name}")
    sha = loader.file_sha256(actual_file)
    if record.sample_sha256 and sha != record.sample_sha256:
        return False, "SHA-256 不匹配：当前文件与任务记录不是同一个 PSD"
    return True, ""


def verify_folder(
    task: TaskState,
    actual_files: List[Path],
    base_dir: Path,
    progress_cb=None,
) -> Tuple[bool, str]:
    """文件夹验证（需求 §7.4）：
    抽样文件 → 大小 + SHA-256；其他文件 → 只检查大小。
    任何一项不通过即整体不匹配（需求 §7.6）。
    """
    if not task.files:
        return False, "任务中没有文件记录"

    base = base_dir.resolve()
    actual_map = {
        p.resolve().relative_to(base).as_posix(): p.resolve()
        for p in actual_files
    }

    # 1) 抽样 Hash 文件：大小 + SHA-256
    samples = [r for r in task.files if r.sample_sha256]
    for i, record in enumerate(samples):
        path = actual_map.get(record.relative_path)
        if path is None:
            return False, f"抽样文件缺失：{record.relative_path}"
        try:
            size = loader.file_size(path)
        except OSError as exc:
            return False, f"无法读取 {record.relative_path}：{exc}"
        if size != record.size:
            return False, (
                f"抽样文件大小不匹配：{record.relative_path}"
                f"（任务记录 {record.size}，实际 {size}）"
            )
        if progress_cb:
            progress_cb(
                i, len(samples),
                f"验证抽样文件（SHA-256）：{record.relative_path}",
            )
        sha = loader.file_sha256(path)
        if sha != record.sample_sha256:
            return False, f"抽样文件 SHA-256 不匹配：{record.relative_path}"

    # 2) 其他文件：存在 + 大小一致
    for record in task.files:
        if record.sample_sha256:
            continue
        path = actual_map.get(record.relative_path)
        if path is None:
            return False, f"任务文件缺失：{record.relative_path}"
        try:
            size = loader.file_size(path)
        except OSError as exc:
            return False, f"无法读取 {record.relative_path}：{exc}"
        if size != record.size:
            return False, (
                f"文件大小不匹配：{record.relative_path}"
                f"（任务记录 {record.size}，实际 {size}）"
            )

    # 3) 多出的文件不属于任务（不阻止恢复，但不算匹配失败）
    return True, f"验证通过（抽样 {len(samples)} 个 Hash + 全部 Size）"


def verify_single_report(task: TaskState, actual_file: Path, progress_cb=None) -> VerificationReport:
    """单 PSD 的完整验证报告（与 verify_single 同判定，但保留失败详情）。"""
    if not task.files:
        return VerificationReport(False, "任务中没有文件记录", [])
    record = task.files[0]
    label = record.relative_path or actual_file.name
    try:
        size = loader.file_size(actual_file)
    except OSError as exc:
        detail = f"无法读取文件：{exc}"
        return VerificationReport(
            False, detail, [FileFailure(label, FAILURE_UNREADABLE, detail)]
        )
    if size != record.size:
        detail = (
            f"文件大小不匹配（任务记录 {record.size} 字节，"
            f"当前文件 {size} 字节）"
        )
        return VerificationReport(
            False, detail, [FileFailure(label, FAILURE_SIZE, detail)]
        )
    if progress_cb:
        progress_cb(0, 1, f"验证文件身份（SHA-256）：{actual_file.name}")
    try:
        sha = loader.file_sha256(actual_file)
    except OSError as exc:
        detail = f"无法读取文件：{exc}"
        return VerificationReport(
            False, detail, [FileFailure(label, FAILURE_UNREADABLE, detail)]
        )
    if record.sample_sha256 and sha != record.sample_sha256:
        detail = "SHA-256 不匹配：当前文件与任务记录不是同一个 PSD"
        return VerificationReport(
            False, detail, [FileFailure(label, FAILURE_HASH, detail)]
        )
    return VerificationReport(True, "")


def verify_folder_report(
    task: TaskState,
    actual_files: List[Path],
    base_dir: Path,
    progress_cb=None,
) -> VerificationReport:
    """文件夹任务完整验证报告（收集所有失败文件，不再遇错即停）。"""
    if not task.files:
        return VerificationReport(False, "任务中没有文件记录", [])

    base = base_dir.resolve()
    actual_map = {
        p.resolve().relative_to(base).as_posix(): p.resolve()
        for p in actual_files
    }
    failures: List[FileFailure] = []

    # 与 verify_folder 同顺序：先抽样（大小 + Hash），再其他文件（大小）。
    samples = [r for r in task.files if r.sample_sha256]
    for i, record in enumerate(samples):
        rel = record.relative_path
        path = actual_map.get(rel)
        if path is None:
            detail = f"抽样文件缺失：{rel}"
            failures.append(FileFailure(rel, FAILURE_MISSING, detail))
            continue
        try:
            size = loader.file_size(path)
        except OSError as exc:
            detail = f"无法读取 {rel}：{exc}"
            failures.append(FileFailure(rel, FAILURE_UNREADABLE, detail))
            continue
        if size != record.size:
            detail = (
                f"抽样文件大小不匹配：{rel}"
                f"（任务记录 {record.size}，实际 {size}）"
            )
            failures.append(FileFailure(rel, FAILURE_SIZE, detail))
            continue
        if progress_cb:
            progress_cb(
                i, len(samples),
                f"验证抽样文件（SHA-256）：{rel}",
            )
        try:
            sha = loader.file_sha256(path)
        except OSError as exc:
            detail = f"无法读取 {rel}：{exc}"
            failures.append(FileFailure(rel, FAILURE_UNREADABLE, detail))
            continue
        if sha != record.sample_sha256:
            detail = f"抽样文件 SHA-256 不匹配：{rel}"
            failures.append(FileFailure(rel, FAILURE_HASH, detail))

    for record in task.files:
        if record.sample_sha256:
            continue
        rel = record.relative_path
        path = actual_map.get(rel)
        if path is None:
            detail = f"任务文件缺失：{rel}"
            failures.append(FileFailure(rel, FAILURE_MISSING, detail))
            continue
        try:
            size = loader.file_size(path)
        except OSError as exc:
            detail = f"无法读取 {rel}：{exc}"
            failures.append(FileFailure(rel, FAILURE_UNREADABLE, detail))
            continue
        if size != record.size:
            detail = (
                f"文件大小不匹配：{rel}"
                f"（任务记录 {record.size}，实际 {size}）"
            )
            failures.append(FileFailure(rel, FAILURE_SIZE, detail))

    if failures:
        return VerificationReport(False, failures[0].detail, failures)
    return VerificationReport(
        True, f"验证通过（抽样 {len(samples)} 个 Hash + 全部 Size）", []
    )


# ---------------------------------------------------------------------------
# 保存 / 加载（需求 §8、§9、§10）
# ---------------------------------------------------------------------------

def save_task(task: TaskState, path: Path, backup_on_conflict: bool = False) -> None:
    """原子写入任务文件（临时文件 + replace）。"""
    task.updated_at = now_iso()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(task.to_dict(), f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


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
