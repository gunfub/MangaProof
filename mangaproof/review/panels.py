# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""从会话已提交的位置生成一次刷新所需的数据，不持有文档或控件。"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass

from mangaproof.review.issue import Issue
from mangaproof.review.session import TaskSession
from mangaproof.review.state import PASSED, UNREVIEWED, LayerCounts


@dataclass(frozen=True)
class LayerSelection:
    index: int
    name: str
    status: str
    issues: list[Issue]
    page_issues: list[Issue]
    issues_by_layer: Counter[str]

    def visible_issues(self, scope: str) -> list[Issue]:
        return self.issues if scope == "layer" else self.page_issues


def project_selection(
    session: TaskSession, *, statuses: list[str] | None = None,
) -> LayerSelection:
    """单独切层时只查该层状态，无需重算全书。整页和当前层标注保持原有顺序。"""
    task, pos = session.task, session.position
    issues, page = [], []
    counts: Counter[str] = Counter()
    name, status = "", UNREVIEWED
    if task is not None and pos.file:
        if pos.index >= 0:
            name = session.layer_names(pos.file)[pos.index]
            status = (
                statuses[pos.index] if statuses is not None
                else task.status_of(pos.file, pos.layer_id)
            )
        for issue in task.issues:
            if issue.file != pos.file:
                continue
            page.append(issue)
            counts[issue.layer_id] += 1
            if pos.index >= 0 and issue.layer_id == pos.layer_id:
                issues.append(issue)
    return LayerSelection(pos.index, name, status, issues, page, counts)


@dataclass(frozen=True)
class PanelSnapshot:
    file_statuses: dict[str, str]
    file_row: int | None
    file: str
    names: tuple[str, ...]
    statuses: list[str]
    issue_counts: list[int]
    current: LayerCounts
    totals: dict[str, int]
    selection: LayerSelection


def project_panels(session: TaskSession) -> PanelSnapshot | None:
    """只查一次每个图层的状态，只有当前页保留逐层结果。未读页不参与图层统计。"""
    task = session.task
    if task is None:
        return None
    rel = session.position.file
    files = {}
    row = None
    statuses: list[str] = []
    current = LayerCounts()
    scanned = total = passed = failed = 0
    for path, index in task.page_rows().items():
        if not session.is_scanned(path):
            files[path] = UNREVIEWED
            continue
        scanned += 1
        ids = session.layer_ids(path)
        values = (task.status_of(path, lid) for lid in ids)
        if path == rel:
            row = index
            statuses = list(values)
            current = counts = LayerCounts.from_statuses(statuses)
        else:
            counts = LayerCounts.from_statuses(values)
        files[path] = counts.file_status() if ids else PASSED
        total += counts.total
        passed += counts.passed
        failed += counts.failed

    selection = project_selection(session, statuses=statuses)
    totals = LayerCounts(total, passed, failed).as_dict()
    totals.update(files=scanned, issues=len(task.issues))
    return PanelSnapshot(
        files, row, rel, session.layer_names(rel), statuses,
        [selection.issues_by_layer[lid] for lid in session.layer_ids(rel)],
        current, totals, selection,
    )
