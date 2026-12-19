# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""任务进度中 Poprako 的章节绑定。沿用 1.2.0 的字段和任务版本。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType

from mangaproof.poprako.models import PageArtwork
from mangaproof.review.state import JsonValue, TaskState


def _data(task: TaskState) -> dict[str, JsonValue]:
    value = task.integrations.get("poprako")
    return value if isinstance(value, dict) else {}


def _text(value: JsonValue) -> str:
    return value if isinstance(value, str) else ""


def _count(value: JsonValue) -> int:
    # 旧进度也接受十进制数字字符串。损坏的单个计数不应阻止打开同步窗口。
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return 0
    try:
        return max(0, int(value))
    except ValueError:
        return 0


@dataclass(frozen=True, slots=True)
class PoprakoBinding:
    """进度中的已知字段快照，与窗口中正在编辑的映射相互独立。"""

    team_id: str = ""
    workset_id: str = ""
    comic_id: str = ""
    chapter_id: str = ""
    chapter_label: str = ""
    pages: Mapping[str, str] = field(default_factory=dict)
    last_upload_at: str = ""
    last_page_count: int = 0
    last_issue_count: int = 0
    _invalid_pages: int = field(default=0, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "pages", MappingProxyType(dict(self.pages)))

    @classmethod
    def from_task(cls, task: TaskState) -> PoprakoBinding:
        data = _data(task)
        raw = data.get("pages")
        entries = raw if isinstance(raw, dict) else {}
        pages = {
            name: pid for name, pid in entries.items()
            if isinstance(name, str) and name and isinstance(pid, str) and pid
        }
        return cls(
            team_id=_text(data.get("team_id")),
            workset_id=_text(data.get("workset_id")),
            comic_id=_text(data.get("comic_id")),
            chapter_id=_text(data.get("chapter_id")),
            chapter_label=_text(data.get("chapter_label")),
            pages=pages,
            last_upload_at=_text(data.get("last_upload_at")),
            last_page_count=_count(data.get("last_page_count")),
            last_issue_count=_count(data.get("last_issue_count")),
            _invalid_pages=len(entries) - len(pages),
        )

    def restore_pages(
        self, chapter_id: str, files: Sequence[str], artworks: Sequence[PageArtwork],
    ) -> dict[str, str] | None:
        """同章且至少一半旧记录仍有效时恢复，否则由调用者重新匹配。"""
        if not chapter_id or chapter_id != self.chapter_id or not self.pages:
            return None
        local = set(files)
        remote = {page.id for page in artworks}
        restored = {
            name: pid for name, pid in self.pages.items() if name in local and pid in remote
        }
        if 2 * len(restored) < len(self.pages) + self._invalid_pages:
            return None
        return restored

    def write_to(self, task: TaskState) -> None:
        """只覆盖本平台已知字段，保留写入时任务中已有的其他扩展。"""
        task.integrations["poprako"] = {
            **_data(task),
            "team_id": self.team_id,
            "workset_id": self.workset_id,
            "comic_id": self.comic_id,
            "chapter_id": self.chapter_id,
            "chapter_label": self.chapter_label,
            "pages": dict(self.pages),
            "last_upload_at": self.last_upload_at,
            "last_page_count": self.last_page_count,
            "last_issue_count": self.last_issue_count,
        }
