# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""问题编号检查与重排（主界面标注修正）。

问题编号（``Issue.issue_no``）在新增问题时取「当前最大值 + 1」：删除问题、
或监制完后面的 PSD 又回到前面补问题时，编号就会出现空号、跳号，
界面上（红框徽标、问题面板 ``#编号``）看起来就是「号码不对」。

本模块提供按 **文档顺序**（PSD 顺序 → 图层顺序 → 创建顺序）的检查与重排：

- :func:`plan_numbering`：同步生成「问题 → 新编号」方案。后台扫描先在主线程
  调用 :meth:`NumberingSnapshot.capture`，再由工作线程调用 :func:`scan_numbering`。
- :func:`apply_numbering`：主线程核对快照并一次性写回。

重排只在用户显式触发时执行（见主窗口「检查问题编号」按钮）：新增/删除问题
时不做编号维护，避免每次标记都全量重排。

同一次检查还会撤销「标记为未通过、但没有注明任何问题」的图层状态（改回未
监制）：这类图层在返修单里没有任何明细可列，状态悬在「未通过」没有意义。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Callable, Dict, List, Optional, Tuple
from weakref import ReferenceType, ref

from mangaproof.review.issue import Issue
from mangaproof.review.state import FAILED, UNREVIEWED, FileRecord, TaskState

log = logging.getLogger("mangaproof.review.numbering")

# 进度回调：(已完成步数, 总步数, 阶段说明)
ProgressCb = Callable[[int, int, str], None]

# 图层顺序未知（文件未扫描/图层已不存在）时的排序哨兵：排在已知图层之后
_RANK_MISSING = 1 << 30


class NumberingConflict(ValueError):
    """扫描结果已失效，保留当前任务及其待保存的编辑。"""


@dataclass(frozen=True, slots=True)
class NumberingSnapshot:
    """扫描和提交共用不可变的原始记录。导航、保存时间和平台绑定不参与比较。"""

    owner: ReferenceType[TaskState] = field(compare=False)
    task_id: str
    task_type: str
    source: str
    files: tuple[tuple[str, str, int, float, str | None], ...]
    reviews: Mapping[str, str]
    issues: tuple[tuple[str, str, str, str, str, tuple[float, ...], str, int], ...]
    layers: Mapping[str, tuple[str, ...]]

    @classmethod
    def capture(cls, task: TaskState, layers: Mapping[str, Sequence[str]]) -> NumberingSnapshot:
        return cls(
            ref(task), task.task_id, task.task_type, task.source,
            files=tuple(
                (f.relative_path, f.file_name, f.size, f.mtime, f.sample_sha256)
                for f in task.files
            ),
            reviews=MappingProxyType(task.reviews.copy()),
            issues=tuple(
                (i.file, i.layer_id, i.layer_name, i.type, i.comment, tuple(i.rect), i.issue_id, i.issue_no)
                for i in task.issues
            ),
            layers=MappingProxyType({rel: tuple(ids) for rel, ids in layers.items()}),
        )

    @property
    def task(self) -> TaskState:
        """每次读取生成独立工作副本，复用任务的页序和判定逻辑。"""
        return TaskState(
            task_id=self.task_id, task_type=self.task_type, source=self.source,
            files=[FileRecord(*row) for row in self.files], reviews=dict(self.reviews),
            issues=[Issue(*row) for row in self.issues],
        )

    def matches(self, task: TaskState, layers: dict[str, list[str]] | None) -> bool:
        current = self.layers if layers is None else layers
        return self.owner() is task and self == self.capture(task, current)


@dataclass
class NumberingPlan:
    """检查方案。公开的列表供同步调用方读取，写回前核对原始计算结果。"""

    entries: List[Tuple[Issue, int]] = field(default_factory=list)  # (问题, 新编号)
    total: int = 0          # 问题总数
    fixed: int = 0          # 编号需要变更的问题数
    orphans: int = 0        # 所属 PSD/图层已不存在的问题数（排在最后）
    files: int = 0          # 参与排序的 PSD 数
    reset_layers: List[Tuple[str, str]] = field(default_factory=list)  # (PSD, 图层 id)
    _result: _ScanResult | None = field(default=None, repr=False, compare=False)

    @property
    def reset(self) -> int:
        """需要撤销「未通过」标记的图层数。"""
        return len(self.reset_layers)

    @property
    def reset_files(self) -> List[str]:
        """撤销涉及的 PSD（按文档顺序去重）。"""
        return list(dict.fromkeys(rel for rel, _ in self.reset_layers))

    @property
    def changed(self) -> bool:
        return self.fixed > 0 or self.reset > 0


@dataclass(frozen=True, slots=True)
class _ScanResult:
    snapshot: NumberingSnapshot
    order: tuple[int, ...]  # 旧进度可能有重复 issue_id，用原始行号保留每一条。
    resets: tuple[tuple[str, str], ...]
    fixed: int
    orphans: int
    files: int

    def covers(self, count: int) -> bool:
        """顺序必须恰好覆盖每行一次，包括值完全相同的两条历史记录。"""
        if len(self.order) != count:
            return False
        seen = bytearray(count)
        for row in self.order:
            if type(row) is not int or not 0 <= row < count or seen[row]:
                return False
            seen[row] = 1
        return True

    def plan(self, issues: list[Issue]) -> NumberingPlan:
        return NumberingPlan(
            entries=[(issues[index], n) for n, index in enumerate(self.order, 1)],
            total=len(self.order), fixed=self.fixed, orphans=self.orphans,
            files=self.files, reset_layers=list(self.resets), _result=self,
        )


def _emit(
    progress_cb: Optional[ProgressCb], done: int, total: int, message: str
) -> None:
    if progress_cb is not None:
        progress_cb(done, total, message)


def plan_numbering(
    task: TaskState,
    layer_ids_by_file: Dict[str, List[str]],
    progress_cb: Optional[ProgressCb] = None,
) -> NumberingPlan:
    """在任务所属线程取快照并同步扫描。"""
    return scan_numbering(NumberingSnapshot.capture(task, layer_ids_by_file), progress_cb)


def scan_numbering(
    snapshot: NumberingSnapshot, progress_cb: Optional[ProgressCb] = None,
) -> NumberingPlan:
    """仅扫描独立快照，可放后台线程。

    排序键：PSD 在任务中的顺序 → 图层在文档中的顺序 → 同图层内按原编号
    （即创建顺序，稳定）。所属 PSD 已从任务移除、或所属图层已不存在的
    问题（orphan）不丢弃，统一排在最后并计入 ``orphans``，由界面提示用户。

    只有「确实有问题」的 PSD 才建立图层顺序索引（大任务下避免为整本书
    建表），因此开销与问题数量成正比而非与书页数成正比。

    同时收集「标记未通过、但没有任何问题」的图层（``reset_layers``）：
    方案只记录待撤销的图层，由主线程写回任务。

    只撤销没有问题的图层，保留所有问题，包括旧进度中的重复记录。
    """
    task, layer_ids_by_file = snapshot.task, snapshot.layers
    # 同一个 PSD 可能有多条身份记录。每次检查只能对同一路径的问题编号一次。
    pages = task.page_rows()

    # 排序始终使用原始行号，不能按 issue_id 或问题内容合并历史记录。
    issues = task.issues
    grouped: Dict[str, List[int]] = {}
    for index, issue in enumerate(issues):
        grouped.setdefault(issue.file, []).append(index)

    layer_rank: Dict[str, Dict[str, int]] = {
        rel: {lid: idx for idx, lid in enumerate(layer_ids_by_file[rel])}
        for rel in grouped
        if rel in layer_ids_by_file
    }

    total_steps = len(pages) + 1
    ordered: List[int] = []
    orphans: List[int] = []
    # 有问题标记的图层：撤销「未通过」标记时跳过这些图层（集合查询，O(1)）
    issue_layers = {(issue.file, issue.layer_id) for issue in issues}
    reset_layers: List[Tuple[str, str]] = []

    for i, (rel, row) in enumerate(pages.items()):
        _emit(
            progress_cb, i, total_steps,
            f"检查问题编号（{i + 1}/{len(pages)}）：{task.files[row].file_name}",
        )
        # 标记未通过但没有注明问题的图层：收集起来，由主线程改回未监制
        for lid in layer_ids_by_file.get(rel, ()):
            if task.status_of(rel, lid) == FAILED and (rel, lid) not in issue_layers:
                reset_layers.append((rel, lid))
        items = grouped.get(rel)
        if not items:
            continue
        ranks = layer_rank.get(rel)
        known: List[int] = []
        for index in items:
            # 未扫描的文件仍保留问题，扫描成功后才能确定图层已不存在。
            if ranks is None or issues[index].layer_id in ranks:
                known.append(index)
            else:
                orphans.append(index)
        known.sort(
            key=lambda index: (
                ranks[issues[index].layer_id] if ranks is not None else _RANK_MISSING,
                issues[index].issue_no,
            )
        )
        ordered.extend(known)

    # 任务文件列表之外的问题（PSD 已从任务移除）→ 同样排在最后
    extra = [index for index, issue in enumerate(issues) if issue.file not in pages]
    extra.sort(key=lambda index: issues[index].issue_no)
    orphans.extend(extra)

    _emit(progress_cb, len(pages), total_steps, "重排问题编号…")
    order = tuple(ordered + orphans)
    result = _ScanResult(
        snapshot, order, tuple(reset_layers),
        fixed=sum(issues[index].issue_no != n for n, index in enumerate(order, 1)),
        orphans=len(orphans), files=len(pages),
    )
    plan = result.plan(issues)
    _emit(progress_cb, total_steps, total_steps, "编号检查完成")
    return plan


def apply_numbering(
    task: TaskState, plan: NumberingPlan, *, layer_ids_by_file: dict[str, list[str]] | None = None,
) -> int:
    """把方案写回任务（主线程调用，返回修正的编号数量）。

    有异步间隔时传入最新图层索引。方案过期或不匹配时抛出 NumberingConflict。
    通过检查后先把「标记未通过但没有注明问题」的图层改回未监制，再把
    ``task.issues`` 调整为方案顺序，保证「列表顺序 = 编号顺序」，
    便于阅读与持久化。
    """
    result = plan._result
    if not isinstance(result, _ScanResult) or not result.covers(len(result.snapshot.issues)):
        raise NumberingConflict("编号方案无效，未修改进度。请重新检查问题编号。")
    if not result.snapshot.matches(task, layer_ids_by_file):
        raise NumberingConflict("任务或图层已变更，已保留当前进度。请重新检查问题编号。")
    if plan != result.plan(task.issues):
        raise NumberingConflict("编号方案无效，未修改进度。请重新检查问题编号。")
    # 全部核对通过后只重排当前任务自己的对象，不写入工作线程的副本。
    ordered = []
    seen = set()
    for index in result.order:
        issue = task.issues[index]
        # 同步调用方若把同一对象放进多行，后续行需独立副本才能分别编号。
        ordered.append(replace(issue) if id(issue) in seen else issue)
        seen.add(id(issue))
    for rel, lid in result.resets:
        # set_status 会一并清掉该图层的问题；这类图层本就没有问题，空操作
        task.set_status(rel, lid, UNREVIEWED)
    for number, issue in enumerate(ordered, 1):
        issue.issue_no = number
    task.issues = ordered
    log.info(
        "问题编号重排完成：共 %d 个，修正 %d 个，归属不明 %d 个；"
        "撤销未通过标记 %d 个图层（%d 个 PSD）",
        plan.total, plan.fixed, plan.orphans,
        plan.reset, len(plan.reset_files),
    )
    return plan.fixed
