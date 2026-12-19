# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""Poprako 的预检快照、上传请求和回读结果。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from enum import Enum, auto

from mangaproof.poprako.convert import PreflightReport
from mangaproof.poprako.models import Chapter, ImportResult


@dataclass(frozen=True, slots=True)
class UploadPreview:
    """展示、导出与实际上传共享同一份 JSON。保留预检结论，避免暴露可变的报告。"""

    json_text: str
    pages_written: int
    issues_written: int
    pages_cleared: tuple[tuple[str, int], ...]
    pages_preserved: int
    issues_preserved: int
    pages_with_issues: int
    unmapped_with_issues: tuple[tuple[str, int], ...]
    unmapped_without_issues: tuple[str, ...]
    blocking: tuple[str, ...]
    warnings: tuple[str, ...]

    @classmethod
    def from_payload(cls, payload: dict, report: PreflightReport) -> UploadPreview:
        return cls(
            json_text=json.dumps(payload, ensure_ascii=False, indent=2),
            pages_written=report.pages_written,
            issues_written=report.issues_written,
            pages_cleared=tuple(report.pages_cleared),
            pages_preserved=report.pages_preserved,
            issues_preserved=report.issues_preserved,
            pages_with_issues=sum(bool(page["issues"]) for page in payload["pages"]),
            unmapped_with_issues=tuple(report.unmapped_with_issues),
            unmapped_without_issues=tuple(report.unmapped_without_issues),
            blocking=tuple(report.blocking),
            warnings=tuple(report.warnings),
        )


@dataclass(frozen=True, slots=True)
class UploadRequest:
    chapter: Chapter
    preview: UploadPreview

    def payload(self) -> dict:
        """给工作线程独立的对象，后台操作不会修改已确认的预览。"""
        return json.loads(self.preview.json_text)


@dataclass(frozen=True, slots=True)
class UploadOutcome:
    """回读接口只列出有问题的页，允许少于导入页数。"""

    result: ImportResult
    remote_page_count: int
    remote_issue_count: int

    @property
    def counts_match(self) -> bool:
        return (
            self.result.imported_issue_count == self.remote_issue_count
            and self.result.imported_page_count >= self.remote_page_count
        )

    def verifies(self, request: UploadRequest) -> bool:
        preview = request.preview
        return (
            self.counts_match
            and self.remote_page_count == preview.pages_with_issues
            and self.result.imported_page_count == preview.pages_written + preview.pages_preserved
            and self.result.imported_issue_count == preview.issues_written + preview.issues_preserved
        )


class UploadStatus(Enum):
    VERIFIED = auto()
    MISMATCH = auto()
    STALE = auto()
    READBACK_FAILED = auto()
    IMPORT_FAILED = auto()


@dataclass(frozen=True, slots=True)
class UploadResult:
    status: UploadStatus
    message: str

    @classmethod
    def failure(cls, message: str, *, imported: bool) -> UploadResult:
        status = UploadStatus.READBACK_FAILED if imported else UploadStatus.IMPORT_FAILED
        return cls(status, message)
