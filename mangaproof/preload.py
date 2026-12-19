# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""协调任务的 PSD 驻留、前台打开和两阶段预热。只有工作队列跨线程。"""

from __future__ import annotations

import logging
import threading
from collections import deque
from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace
from typing import Literal

from mangaproof.position_modes import POSITION_FAST
from mangaproof.psd.document import PSDDocument
from mangaproof.psd.image_cache import LayerImageCache
from mangaproof.psd.layer_model import LayerInfo
from mangaproof.review.session import Position, TaskSession
from mangaproof.review.state import TaskState

log = logging.getLogger(__name__)

WARM_ALL = "*"
_MIB = 1024 * 1024


@dataclass(frozen=True)
class MemoryBudget:
    layers: int
    backgrounds: int


MEMORY_BUDGETS = {
    "aggressive": MemoryBudget(256 * _MIB, 68 * _MIB),
    "balanced": MemoryBudget(512 * _MIB, 512 * _MIB),
    "relaxed": MemoryBudget(768 * _MIB, 768 * _MIB),
}


def page_window(
    task: TaskState, offsets: tuple[int, ...], *, current: str | None = None,
) -> tuple[str, ...]:
    """扫描、预热和驱逐共享范围与顺序。当前页优先，进度失效时从首页开始。"""
    files = [r.relative_path for r in task.files]
    if not files:
        return ()
    try:
        i = files.index(task.current_file if current is None else current)
    except ValueError:
        i = 0
    return (files[i], *(files[i + d] for d in offsets if d and 0 <= i + d < len(files)))


@dataclass(frozen=True, eq=False)
class PreloadJob:
    """每次提交产生独立请求。后台原样交还，重试同一文件、图层也有不同身份。"""

    file: str
    kind: Literal["open", "layer", "merged", "extra"]
    document: PSDDocument
    layer_id: str = ""

    def warm_layers(self) -> None:
        """平坦图层直接读取 alpha，其他图层复用已解码的像素。"""
        if self.layer_id == WARM_ALL:
            for info in self.document.layers:
                if not info.has_visual_bounds():
                    self._warm(info)
            # 个别图层没有像素时，也结束本轮，避免下次调度反复解码。
            self.document.mark_all_layers_warmed()
        elif self.layer_id:
            info = self.document.layer_by_id(self.layer_id)
            if info is not None:
                self._warm(info)

    def _warm(self, info: LayerInfo) -> None:
        info.warm_bounds(
            lambda: self.document.layer_image(info.id), retry=self.kind in ("open", "layer"),
        )


@dataclass(frozen=True)
class OpenRequest:
    kind: Literal["file", "layer"]
    target: Position
    document: PSDDocument
    job: PreloadJob | None  # 已就绪时同步提交
    wait_for: PreloadJob | None = None  # 可复用的邻页首帧，和前台请求各有独立身份


@dataclass(frozen=True)
class PreloadProgress:
    merged: int
    extra: int


class PreloadQueue:
    """单消费者。前台请求优先并可替换，暂停保留队列供关窗失败后恢复。"""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._open: PreloadJob | None = None
        self._background: deque[PreloadJob] = deque()
        self._stopped = False

    def set_open(self, job: PreloadJob | None) -> None:
        """共享的邻页作业还在排队时提到队首，已被取走时只等待它的回执。"""
        with self._condition:
            if self._open is not None and self._open.kind == "merged":
                # 取消或替换前台请求不应丢掉原来的邻页预热。
                self._background.appendleft(self._open)
            if job is not None and job.kind == "merged":
                if job in self._background:
                    self._background.remove(job)
                else:
                    job = None
            self._open = job
            self._condition.notify()

    def replace(
        self, jobs: tuple[PreloadJob, ...], *, outstanding: Collection[PreloadJob] = (),
    ) -> set[PreloadJob]:
        """在同一把锁下区分在途和排队请求，返回仍需接收结果的请求。"""
        with self._condition:
            in_flight = set(outstanding).difference(self._background)
            # 合成图的像素解码与显示图转换共用一次请求。即使尚未发布像素，
            # 同一文档也只等在途结果。同名重建的文档仍需重新提取。
            merged = {job.file: job.document for job in in_flight if job.kind == "merged"}
            self._background = deque(
                job for job in jobs
                if job.kind != "merged" or merged.get(job.file) is not job.document
            )
            self._condition.notify()
            return in_flight.union(self._background)

    def take(self) -> PreloadJob | None:
        with self._condition:
            self._condition.wait_for(lambda: self._stopped or self._open or self._background)
            if self._stopped:
                return None
            if self._open is not None:
                job, self._open = self._open, None
                return job
            return self._background.popleft()

    def stop(self) -> None:
        with self._condition:
            self._stopped = True
            self._condition.notify()

    def resume(self) -> None:
        with self._condition:
            self._stopped = False


def layer_ready(info: LayerInfo | None, mode: str) -> bool:
    """快速模式只读原始边框。视觉模式下即使关闭自动定位，蓝框也需要视觉边界。"""
    return mode == POSITION_FAST or info is None or info.has_visual_bounds()


def _extra_work(doc: PSDDocument, mode: str) -> str | None:
    if mode != POSITION_FAST and not doc.all_layers_warmed:
        if any(not info.has_visual_bounds() for info in doc.layers):
            return WARM_ALL
    return None if doc.has_bg() else ""


class PreloadCoordinator:
    """任务会话持有进度和图层索引，此处只保留窗口内文档、在途目标与暂时忙碌的文档。"""

    def __init__(self, session: TaskSession) -> None:
        self._session = session
        self._docs: dict[str, PSDDocument] = {}
        self._cache = LayerImageCache()
        self._offsets: tuple[int, ...] = ()
        self._keep: set[str] = set()
        self._pending: OpenRequest | None = None
        self._jobs: set[PreloadJob] = set()
        # 解码像素在转换显示图之前就可用。只记尚未确认显示成功的页，不持有图像。
        self._needs_display: set[str] = set()
        self._pinned: tuple[str, str] | None = None
        self._busy: set[str] = set()
        self._retries = 0

    def new_cache(self) -> LayerImageCache:
        """候选任务独用缓存。同路径重开也不读取原任务的旧像素。"""
        return LayerImageCache(self._cache.max_bytes)

    def bind(
        self, docs: Mapping[str, PSDDocument], cache: LayerImageCache, offsets: tuple[int, ...],
    ) -> None:
        cache.set_max_bytes(self._cache.max_bytes)
        self._cache = cache
        self._offsets = offsets
        self._docs = dict(docs)

    def set_budget(self, budget: MemoryBudget) -> None:
        self._cache.set_max_bytes(budget.layers)

    def release(self) -> None:
        """所有使用者已停机。先作废旧文档的缓存访问，再断开文档和在途请求。"""
        self._cache.begin_release()
        self._cache.clear()
        self._pending = None
        self._pinned = None
        self._docs.clear()
        self._keep.clear()
        self._jobs.clear()
        self._needs_display.clear()
        self._busy.clear()
        self._retries = 0

    @property
    def current_file(self) -> str:
        return self._session.position.file

    @property
    def current(self) -> PSDDocument | None:
        return self._docs.get(self._session.position.file)

    @property
    def retained(self) -> frozenset[str]:
        """窗口外只保留正在打开的目标，包含复用在途首帧后仍需预热图层的页面。"""
        if self._pending is not None:
            return frozenset(self._keep | {self._pending.target.file})
        return frozenset(self._keep)

    @property
    def progress(self) -> PreloadProgress | None:
        if not self._keep:
            return None
        # 同一页可以同时有在途的背景解码和排队中的图层预热，进度按页计。
        pending = {(job.kind, job.file) for job in self._jobs if job.file in self._keep}
        merged = sum(kind == "merged" for kind, _ in pending)
        return PreloadProgress(merged, len(pending) - merged)

    @property
    def opening(self) -> bool:
        """前台队列已用于翻页或切层，临时定位不得抢占它。"""
        return self._pending is not None

    def awaiting(self, job: PreloadJob) -> bool:
        """当前前台请求可能在等待自己的作业，或与邻页预加载共用的首帧。"""
        request = self._pending
        return request is not None and (request.wait_for or request.job) is job

    @property
    def opening_file(self) -> bool:
        return self._pending is not None and self._pending.kind == "file"

    @property
    def warming_current_layer(self) -> bool:
        """切换定位依据时，区分当前层的视觉预热与真正的导航请求。"""
        request = self._pending
        return (
            request is not None and request.kind == "layer"
            and request.target == self._session.position
        )

    def report_resources(self) -> tuple[dict[str, PSDDocument], LayerImageCache]:
        return dict(self._docs), self._cache

    def _document(self, rel: str) -> PSDDocument | None:
        """仅打开扫描成功的页。缺少索引表示解析失败，重开任务时由后台重新扫描。"""
        base = self._session.base_dir
        if base is None or not self._session.is_scanned(rel):
            return None
        doc = self._docs.get(rel)
        if doc is not None:
            return doc
        try:
            doc = PSDDocument(base / rel, layer_cache=self._cache)
            layers = doc.layers
        except Exception:
            # 仅隔离第三方文档打开和惰性图层树解析。前台重建失败保留原位置和索引。
            log.exception("无法读取该 PSD 文件：%s", rel)
            return None
        self._session.register_layers(
            rel, [info.id for info in layers], [info.name for info in layers],
        )
        self._docs[rel] = doc
        return doc

    def request_file(self, rel: str, mode: str, *, restore: bool = False) -> OpenRequest | None:
        doc = self._document(rel)
        if doc is None:
            return None
        target = self._session.file_target(rel, restore=restore)
        if target is None:
            return None
        layer_id = "" if mode == POSITION_FAST else target.layer_id
        info = doc.layer_by_id(layer_id) if layer_id else None
        job = None
        if not doc.has_merged() or rel in self._needs_display:
            self._needs_display.add(rel)
            job = PreloadJob(rel, "open", doc, layer_id)
        elif not layer_ready(info, mode):
            job = PreloadJob(rel, "layer", doc, layer_id)
        return self._open(OpenRequest("file", target, doc, job))

    def request_layer(self, index: int, mode: str) -> OpenRequest | None:
        doc = self.current
        target = self._session.layer_at(index)
        if target is None or doc is None:
            return None
        job = None
        if not layer_ready(doc.layers[index], mode):
            job = PreloadJob(target.file, "layer", doc, target.layer_id)
        return self._open(OpenRequest("layer", target, doc, job))

    def replan_open_file(self, mode: str) -> OpenRequest | None:
        """在原目标上替换预热任务。保留恢复位置及窗口外文档，拒收旧结果。"""
        request = self._pending
        if request is None or request.kind != "file" or request.job is None:
            return None
        layer_id = "" if mode == POSITION_FAST else request.target.layer_id
        if request.job.layer_id == layer_id:
            return None
        job = PreloadJob(request.target.file, request.job.kind, request.document, layer_id)
        return self._open(OpenRequest("file", request.target, request.document, job))

    def _open(self, request: OpenRequest) -> OpenRequest:
        if request.job is not None and request.job.kind == "open":
            shared = next((
                job for job in self._jobs
                if job.kind == "merged" and job.document is request.document
                and job.file == request.target.file
            ), None)
            if shared is not None:
                request = replace(request, wait_for=shared)
        self._pending = request if request.job is not None else None
        return request

    def cancel(self) -> OpenRequest | None:
        request, self._pending = self._pending, None
        return request

    def finish_open(self, job: PreloadJob, *, ok: bool = True) -> OpenRequest | None:
        if (
            self._pending is None or self._pending.job is not job
            or self._pending.wait_for is not None
        ):
            return None
        if job.kind == "open":
            if ok:
                self._needs_display.discard(job.file)
            else:
                self._needs_display.add(job.file)
        return self.cancel()

    def finish_shared_open(
        self, job: PreloadJob, queue: PreloadQueue, *, ok: bool,
    ) -> OpenRequest | None:
        """邻页首帧已完成。只给仍在等待它的请求补做定位，失败由用户决定是否重试。"""
        request = self._pending
        if request is None or request.job is None or request.wait_for is not job:
            return None
        layer_id = request.job.layer_id
        if ok and layer_id:
            info = request.document.layer_by_id(layer_id)
            if info is not None and not info.has_visual_bounds():
                warm = PreloadJob(job.file, "layer", request.document, layer_id)
                self._pending = replace(request, job=warm, wait_for=None)
                queue.set_open(warm)
                return None
        return self.cancel()

    def display_failed(self, rel: str) -> None:
        """已有像素的页面再次展示时转换失败，下次选择交给后台重试。"""
        self._needs_display.add(rel)

    def schedule(self, mode: str, queue: PreloadQueue) -> None:
        """提交位置后先铺合成图，再按相同顺序补背景和图层。"""
        task = self._session.task
        if task is None or self.current is None:
            return
        window = page_window(task, self._offsets)
        merged, extra = [], []
        # 历史任务可能有多个条目映射到同一页，只为同一文档排一次作业。
        for rel in dict.fromkeys(window):
            doc = self._document(rel)
            if doc is None:
                continue
            if not doc.has_merged():
                self._needs_display.add(rel)
                merged.append(PreloadJob(rel, "merged", doc))
            warm = _extra_work(doc, mode)
            if warm is not None:
                extra.append(PreloadJob(rel, "extra", doc, warm))
        active = queue.replace((*merged, *extra), outstanding=self._jobs)
        self._keep = set(window)
        self._pin_background()
        self.trim()
        # 图层任务和在途背景可以并存。驱逐后即使同名页重开，也不再接收旧结果。
        self._jobs = {job for job in active if self._docs.get(job.file) is job.document}

    def finish_preload(self, job: PreloadJob, *, ok: bool = True) -> bool:
        if job not in self._jobs:
            return False
        self._jobs.remove(job)
        if job.file not in self.retained or self._docs.get(job.file) is not job.document:
            return False
        if job.kind == "merged" and ok:
            self._needs_display.discard(job.file)
        if job.kind == "extra" and job.document is self.current:
            self._pin_background()
        return True

    def _pin_background(self) -> None:
        doc = self.current
        bg_id = doc.resolved_bg_layer_id() if doc is not None else None
        key = (str(doc.path), bg_id) if bg_id else None
        if key == self._pinned:
            return
        if self._pinned is not None:
            self._cache.unpin(*self._pinned)
        if key is not None:
            self._cache.pin(*key)
        self._pinned = key

    def trim(self) -> None:
        """裁剪活跃窗口。异步打开失败或取消时，已显示位置从未改变。"""
        self._retries = 0
        self._evict(set(self._docs) - self._keep)

    def _evict(self, candidates: set[str]) -> None:
        self._busy.clear()
        for rel in candidates:
            if rel == self._session.position.file:
                continue
            if self._pending and self._pending.target.file == rel:
                continue
            if self._docs[rel].try_evict():
                del self._docs[rel]
                self._needs_display.discard(rel)
            else:
                self._busy.add(rel)

    @property
    def needs_retry(self) -> bool:
        return bool(self._busy) and self._retries < 25

    def retry_evictions(self) -> None:
        """计时器有界重试。即使次数耗尽，解码完成后仍会再试。"""
        if self._busy:
            self._retries += 1
            self._evict(self._busy - self._keep)
