# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""任务状态模型（需求 §63、§64）。

所有监制信息（通过/未通过、问题、红框、批注、进度）都属于
MangaProof 自己的数据，绝不写入 PSD（需求 §2.4）。
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, TypeAlias

from mangaproof.review.issue import Issue

JsonValue: TypeAlias = str | int | float | bool | None | list["JsonValue"] | dict[str, "JsonValue"]

UNREVIEWED = "unreviewed"
PASSED = "passed"
FAILED = "failed"
PARTIAL = "partial"   # 仅文件级：部分图层已监制（图层级不会出现）

LAYER_STATUSES = (UNREVIEWED, PASSED, FAILED)

STATUS_LABELS = {
    UNREVIEWED: "未监制",
    PASSED: "已通过",
    FAILED: "未通过",
    PARTIAL: "部分监制",
}

STATUS_ICONS = {
    UNREVIEWED: "○",
    PASSED: "✓",
    FAILED: "✗",
    PARTIAL: "●",
}


@dataclass(frozen=True)
class LayerCounts:
    """只统计可监制图层，文件和问题数量由调用方按各自范围补充。"""

    total: int = 0
    passed: int = 0
    failed: int = 0

    @classmethod
    def from_statuses(cls, statuses: Iterable[str]) -> LayerCounts:
        counts = Counter(statuses)
        return cls(counts.total(), counts[PASSED], counts[FAILED])

    @property
    def reviewed(self) -> int:
        return self.passed + self.failed

    @property
    def unreviewed(self) -> int:
        return self.total - self.reviewed

    def file_status(self) -> str:
        if not self.total:
            return UNREVIEWED
        if self.unreviewed:
            return PARTIAL if self.reviewed else UNREVIEWED
        return FAILED if self.failed else PASSED

    def as_dict(self) -> dict[str, int]:
        return {
            "total": self.total, "reviewed": self.reviewed,
            "passed": self.passed, "failed": self.failed, "unreviewed": self.unreviewed,
        }


@dataclass
class FileRecord:
    """任务内单个 PSD 的身份记录（需求 §7.3、§64）。"""

    relative_path: str
    file_name: str
    size: int
    mtime: float = 0.0
    sample_sha256: Optional[str] = None   # 仅抽样文件记录完整 Hash

    def to_dict(self) -> dict:
        d = {
            "relative_path": self.relative_path,
            "file_name": self.file_name,
            "size": self.size,
            "mtime": self.mtime,
        }
        if self.sample_sha256:
            d["sample_sha256"] = self.sample_sha256
        return d

    @classmethod
    def from_dict(cls, raw: dict) -> "FileRecord":
        return cls(
            relative_path=str(raw.get("relative_path", "")),
            file_name=str(raw.get("file_name", "")),
            size=int(raw.get("size", 0)),
            mtime=float(raw.get("mtime", 0.0)),
            sample_sha256=raw.get("sample_sha256"),
        )


@dataclass
class TaskState:
    """任务状态（需求 §64）。"""

    schema_version: int = 1
    task_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    task_name: str = ""
    task_type: str = "single"            # "single" | "folder"
    source: str = ""                     # 原始路径（单 PSD 或文件夹）
    current_file: str = ""               # 相对路径
    current_layer: str = ""              # 图层 id
    files: List[FileRecord] = field(default_factory=list)
    reviews: Dict[str, str] = field(default_factory=dict)  # "<file>|<layer_id>" -> status
    issues: List[Issue] = field(default_factory=list)
    #: 只约定平台名称到 JSON 的映射。每个平台负责解码自己的绑定，其他扩展原样保留。
    integrations: dict[str, JsonValue] = field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""

    # -- 状态操作（需求 §14） ---------------------------------------------

    @staticmethod
    def _review_key(file_rel: str, layer_id: str) -> str:
        return f"{file_rel}|{layer_id}"

    def bind_single_filename(self, path: Path) -> None:
        """让单文件任务的身份、当前位置、监制状态和批注跟随文件改名。"""
        if self.task_type != "single" or len(self.files) != 1:
            raise ValueError("单文件进度必须且只能包含一个 PSD 记录")
        record = self.files[0]
        old = record.relative_path
        if old == path.name:
            return
        record.relative_path = record.file_name = self.current_file = path.name
        self.task_name = path.stem
        prefix = self._review_key(old, "")
        replacement = self._review_key(path.name, "")
        self.reviews = {
            (replacement + key[len(prefix):] if key.startswith(prefix) else key): status
            for key, status in self.reviews.items()
        }
        for issue in self.issues:
            if issue.file == old:
                issue.file = path.name

    def status_of(self, file_rel: str, layer_id: str) -> str:
        return self.reviews.get(self._review_key(file_rel, layer_id), UNREVIEWED)

    def set_status(
        self, file_rel: str, layer_id: str, status: str, *, only_if_unreviewed: bool = False
    ) -> bool:
        """返回状态或问题是否变动。顺序监制可跳过已判定的图层，手动改判则不受限。"""
        if status not in LAYER_STATUSES:
            raise ValueError(f"非法图层状态：{status}")
        key = self._review_key(file_rel, layer_id)
        previous = self.reviews.get(key, UNREVIEWED)
        if only_if_unreviewed and previous != UNREVIEWED:
            return False
        if status == UNREVIEWED:
            # 旧进度可能有问题却没有图层状态，重置仍要清理问题。
            removed = self.reviews.pop(key, None)
            before = len(self.issues)
            self.drop_issues_for_layer(file_rel, layer_id)
            return removed is not None or len(self.issues) != before
        self.reviews[key] = status
        return previous != status

    # -- 问题 --------------------------------------------------------------

    def add_issue(
        self,
        file_rel: str,
        layer_id: str,
        layer_name: str,
        issue_type: str,
        comment: str,
        rect,
    ) -> Issue:
        next_no = max((i.issue_no for i in self.issues), default=0) + 1
        issue = Issue(
            file=file_rel,
            layer_id=layer_id,
            layer_name=layer_name,
            type=issue_type,
            comment=comment,
            rect=tuple(float(v) for v in rect),
            issue_no=next_no,
        )
        self.issues.append(issue)
        return issue

    def issue_by_id(self, issue_id: str) -> Optional[Issue]:
        return next((i for i in self.issues if i.issue_id == issue_id), None)

    def update_issue(self, issue_id: str, issue_type: str, comment: str) -> bool:
        """只改类型和批注，允许清空批注。问题已删除或内容相同时返回 False。"""
        issue = self.issue_by_id(issue_id)
        if issue is None or (issue.type, issue.comment) == (issue_type, comment):
            return False
        issue.type = issue_type
        issue.comment = comment
        return True

    def remove_issue(self, issue_id: str) -> bool:
        before = len(self.issues)
        self.issues = [i for i in self.issues if i.issue_id != issue_id]
        return len(self.issues) != before

    def drop_issues_for_layer(self, file_rel: str, layer_id: str) -> None:
        self.issues = [
            i for i in self.issues
            if not (i.file == file_rel and i.layer_id == layer_id)
        ]

    def issues_for(self, file_rel: str, layer_id: str) -> List[Issue]:
        return [i for i in self.issues if i.file == file_rel and i.layer_id == layer_id]

    def issues_for_file(self, file_rel: str) -> List[Issue]:
        return [i for i in self.issues if i.file == file_rel]

    # -- 统计（需求 §41、§42） --------------------------------------------

    def count_file(self, file_rel: str, layer_ids) -> dict:
        counts = LayerCounts.from_statuses(self.status_of(file_rel, lid) for lid in layer_ids)
        return {**counts.as_dict(), "issues": len(self.issues_for_file(file_rel))}

    def count_all(self, layer_ids_by_file: Mapping[str, Sequence[str]]) -> dict:
        """总体统计。layer_ids_by_file: {file_rel: 当前可监制图层 id 列表}

        只统计「当前真实存在且可见」的图层：PSD 里被隐藏、或已删除/改名
        的图层，其历史监制记录不再计入任何一项（否则会出现 passed 比
        total 还大的怪数；隐藏图层同样不该出现在进度里）。
        """
        counts = LayerCounts.from_statuses(
            self.status_of(rel, lid)
            for rel, layer_ids in layer_ids_by_file.items() for lid in layer_ids
        )
        return {
            "files": len(layer_ids_by_file), **counts.as_dict(), "issues": len(self.issues),
        }

    def page_rows(self) -> dict[str, int]:
        """每个相对路径对应第一条记录的原始行号。保留别名和旧进度的全部身份记录供校验。"""
        rows = {}
        for index, record in enumerate(self.files):
            rows.setdefault(record.relative_path, index)
        return rows

    def is_review_complete(self, counts: Mapping[str, int]) -> bool:
        """count_all 只统计扫描成功的页。缺页时不能根据已知图层宣告整本完成。"""
        return counts["unreviewed"] == 0 and counts["files"] == len(self.page_rows())

    def file_status(self, file_rel: str, layer_ids) -> str:
        """PSD 级状态：PASSED / FAILED / PARTIAL / UNREVIEWED。

        返回值为 state 模块的状态常量（不是图层级 LAYER_STATUSES 的子集：
        额外可能返回 PARTIAL），调用方必须按下表映射图标/颜色，
        不要自行硬编码字符串。
        """
        counts = LayerCounts.from_statuses(self.status_of(file_rel, lid) for lid in layer_ids)
        return counts.file_status()

    # -- 序列化（需求 §8、§10） -------------------------------------------

    def to_dict(self) -> dict:
        return {
            "schema_version": self.schema_version,
            "task_id": self.task_id,
            "task_name": self.task_name,
            "task_type": self.task_type,
            "source": self.source,
            "current_file": self.current_file,
            "current_layer": self.current_layer,
            "files": [f.to_dict() for f in self.files],
            "reviews": dict(self.reviews),
            "issues": [i.to_dict() for i in self.issues],
            "integrations": deepcopy(self.integrations),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "TaskState":
        task = cls()
        task.schema_version = int(raw.get("schema_version", 1))
        task.task_id = str(raw.get("task_id") or task.task_id)
        task.task_name = str(raw.get("task_name") or "")
        task.task_type = str(raw.get("task_type") or "single")
        task.source = str(raw.get("source") or "")
        task.current_file = str(raw.get("current_file") or "")
        task.current_layer = str(raw.get("current_layer") or "")
        task.files = [FileRecord.from_dict(f) for f in (raw.get("files") or [])]
        reviews = raw.get("reviews") or {}
        task.reviews = {
            str(k): str(v) for k, v in reviews.items() if v in LAYER_STATUSES
        }
        task.issues = [Issue.from_dict(m) for m in (raw.get("issues") or [])]
        integrations = raw.get("integrations")
        if isinstance(integrations, dict):
            task.integrations = deepcopy(integrations)
        task.created_at = str(raw.get("created_at") or "")
        task.updated_at = str(raw.get("updated_at") or "")
        return task
