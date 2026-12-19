# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""实验性恢复操作的任务重建逻辑（无 Qt，便于单测）。

两个动作：
- ``clear_failed``：仅清除失败文件的进度，其余文件进度保留；
- ``ignore_differences``：忽略身份差异并保留现存文件的全部进度。

两者都按当前扫描到的 PSD 重建整个 ``task.files``（自然顺序），重新登记身份与
抽样 Hash，并加入新文件（进度自然为空）。已不在当前目录中的文件记录与进度一并
清理（含无主数据）。不修改 ``integrations``（Poprako 绑定原样保留），不重排问题编号。
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Iterable, Sequence, Set

from mangaproof.review.persistence import build_file_records, now_iso
from mangaproof.review.state import TaskState

ACTION_CLEAR_FAILED = "clear_failed"
ACTION_IGNORE_DIFFERENCES = "ignore_differences"


def _fresh_task(
    *,
    task_type: str,
    source_path: Path,
    records,
) -> TaskState:
    """按新建任务的语义构造全新 TaskState（保留任务类型，不复制旧进度）。"""
    source = source_path.resolve()
    if task_type == "single":
        task_name = source.stem
    else:
        task_name = source.name
    return TaskState(
        task_name=task_name,
        task_type=task_type,
        source=str(source),
        current_file=records[0].relative_path if records else "",
        files=list(records),
        created_at=now_iso(),
        updated_at=now_iso(),
    )


def _filter_progress(task: TaskState, keep_rels: Set[str]) -> None:
    """只保留属于 ``keep_rels`` 的状态与问题；其余（含无主数据）全部清理。"""
    task.reviews = {
        key: value
        for key, value in task.reviews.items()
        if key.rsplit("|", 1)[0] in keep_rels
    }
    task.issues = [issue for issue in task.issues if issue.file in keep_rels]


def rebuild_recovered_task(
    task: TaskState,
    action: str,
    actual_files: Sequence[Path],
    base_dir: Path,
    source_path: Path,
    failed_relative_paths: Iterable[str] = (),
    progress_cb=None,
) -> TaskState:
    """按当前文件重建任务文件记录并应用恢复动作。

    读取身份（大小/Hash）失败会向上抛出 OSError；调用方负责中止并保留原任务文件。
    """
    if action not in (ACTION_CLEAR_FAILED, ACTION_IGNORE_DIFFERENCES):
        raise ValueError(f"未知的恢复动作：{action!r}")

    failed = set(failed_relative_paths)
    base = base_dir.resolve()
    files = list(actual_files)
    records, _samples = build_file_records(files, base, progress_cb=progress_cb)
    old_rels = {record.relative_path for record in task.files}
    new_rels = {record.relative_path for record in records}

    # 仅清除失败文件的进度：若原有记录与当前目录没有任何交集（旧文件全部缺失），
    # 旧进度已无可依附的文件，按需求转入新建任务流程。
    if action == ACTION_CLEAR_FAILED and not (old_rels & new_rels):
        return _fresh_task(
            task_type=task.task_type,
            source_path=source_path,
            records=records,
        )

    new_task = copy.deepcopy(task)
    if action == ACTION_IGNORE_DIFFERENCES and task.task_type == "single" and task.files:
        # 必须在按新文件列表清理之前迁移旧名，保留状态、批注和当前图层。
        new_task.bind_single_filename(source_path.resolve())
    new_task.files = list(records)

    if action == ACTION_CLEAR_FAILED:
        keep_rels = new_rels - failed
    else:
        keep_rels = set(new_rels)
    _filter_progress(new_task, keep_rels)

    if new_task.current_file not in new_rels:
        new_task.current_file = records[0].relative_path if records else ""
        new_task.current_layer = ""
    return new_task
