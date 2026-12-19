# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""用文档的就绪状态、资源释放与消费者实际取得的请求验证预加载，不依赖 Qt。"""

from concurrent.futures import CancelledError
from pathlib import Path
from unittest.mock import Mock

import numpy as np
import pytest

from mangaproof import preload
from mangaproof.config.settings import (
    PRELOAD_WINDOW_OFFSETS_ANDROID as MOBILE,
    PRELOAD_WINDOW_OFFSETS_DESKTOP as DESKTOP,
)
from mangaproof.position_modes import POSITION_FAST as FAST, POSITION_VISUAL as VISUAL
from mangaproof.preload import (
    MEMORY_BUDGETS,
    WARM_ALL,
    PreloadCoordinator,
    PreloadJob,
    PreloadProgress,
    PreloadQueue,
)
from mangaproof.psd.layer_model import LayerInfo
from mangaproof.review.session import TaskSession
from mangaproof.review.state import FileRecord, TaskState


class Layer:
    def __init__(self, name):
        self.id = self.name = name
        self.ready = False

    def has_visual_bounds(self):
        return self.ready


class Document:
    def __init__(self, path, *, layer_cache=None):
        self.path = path
        self.layers = [Layer("a"), Layer("b")]
        self.merged = self.bg = self.all_layers_warmed = False
        self.busy = self.evicted = False
        self.bg_id = None

    def has_merged(self):
        return self.merged

    def has_bg(self):
        return self.bg

    def layer_by_id(self, layer_id):
        return next(info for info in self.layers if info.id == layer_id)

    def resolved_bg_layer_id(self):
        return self.bg_id

    def try_evict(self):
        if self.busy:
            return False
        self.evicted = True
        return True


def book(monkeypatch, *, offsets=DESKTOP, pages=10):
    monkeypatch.setattr(preload, "PSDDocument", Document)
    names = [f"{i}.psd" for i in range(pages)]
    task = TaskState()
    task.files = [FileRecord(relative_path=n, file_name=n, size=1) for n in names]
    session = TaskSession()
    layers = dict.fromkeys(names, ["a", "b"])
    session.bind(task, Path("chapter"), layers, layers)
    coordinator = PreloadCoordinator(session)
    cache = coordinator.new_cache()
    coordinator.bind({}, cache, offsets)
    return session, coordinator, cache


def visit(session, pages, name):
    request = pages.request_file(name, FAST)
    assert request.target.file == name
    if request.job is not None:
        assert request.job.layer_id == ""
        request.document.merged = True
        assert pages.finish_open(request.job) is request
    assert session.select(request.target)
    return request.document


@pytest.mark.parametrize("error", [MemoryError, CancelledError, RuntimeError, TypeError, IndexError])
def test_reopen_after_eviction_keeps_original_position_and_permits_retry(monkeypatch, error):
    session, pages, _ = book(monkeypatch, offsets=())
    visit(session, pages, "0.psd")
    current = visit(session, pages, "1.psd")
    pages.schedule(FAST, PreloadQueue())
    with monkeypatch.context() as patch:
        reopen = Mock(side_effect=error("重开失败"))
        patch.setattr(preload, "PSDDocument", reopen)
        assert pages.request_file("0.psd", FAST) is None
        reopen.assert_called_once()
    assert pages.current is current and session.position.file == "1.psd" and not pages.opening
    visit(session, pages, "0.psd")
    assert session.position.file == "0.psd"


@pytest.mark.parametrize("error", [TypeError, IndexError, AttributeError, LookupError])
def test_bad_neighbor_tree_does_not_abort_scheduling_other_pages(monkeypatch, error):
    session, pages, _ = book(monkeypatch, offsets=(1, 2))
    current = visit(session, pages, "0.psd")
    queue = PreloadQueue()
    with monkeypatch.context() as patch:
        ready = Document(Path("2.psd"))
        patch.setattr(preload, "PSDDocument", Mock(side_effect=[error(), ready]))
        pages.schedule(FAST, queue)
    assert pages.current is current and session.position.file == "0.psd"
    assert pages.progress == PreloadProgress(1, 2)
    assert queue.take().document is ready


@pytest.mark.parametrize("in_flight", [False, True])
def test_active_open_shares_merge_across_cancel_and_replan(monkeypatch, in_flight):
    session, pages, _ = book(monkeypatch, offsets=(1, 2))
    current = visit(session, pages, "0.psd")
    queue = PreloadQueue()
    pages.schedule(FAST, queue)
    if in_flight:
        queue.take()  # 1.psd
        shared = queue.take()
    old = pages.request_file("2.psd", FAST)
    assert old.wait_for is not None
    if in_flight:
        assert old.wait_for is shared
    else:
        shared = old.wait_for
    queue.set_open(old.wait_for)
    assert pages.cancel() is old
    queue.set_open(None)
    retry = pages.request_file("2.psd", FAST)
    assert retry.job is not old.job and retry.wait_for is shared
    queue.set_open(retry.wait_for)
    pages.schedule(VISUAL, queue)
    visual = pages.replan_open_file(VISUAL)
    assert visual.wait_for is shared and visual.job is not retry.job
    queue.set_open(visual.wait_for)
    if not in_flight:
        assert queue.take() is shared
    assert pages.finish_open(old.job) is None and pages.finish_open(retry.job) is None
    shared.document.merged = True
    assert pages.finish_preload(shared)
    assert pages.finish_shared_open(shared, queue, ok=True) is None
    layer = queue.take()
    assert layer.kind == "layer" and layer.layer_id == "a"
    assert layer.document is shared.document and pages.current is current
    assert pages.finish_open(layer).target == visual.target
    assert not pages.finish_preload(shared)


def test_open_can_share_busy_neighbor_even_after_window_moved(monkeypatch):
    session, pages, _ = book(monkeypatch, offsets=(1,))
    queue = PreloadQueue()
    visit(session, pages, "0.psd")
    pages.schedule(FAST, queue)
    shared = queue.take()
    shared.document.busy = True
    visit(session, pages, "8.psd")
    pages.schedule(FAST, queue)
    assert "1.psd" not in pages.retained
    request = pages.request_file("1.psd", FAST)
    assert request.wait_for is shared
    queue.set_open(shared)
    shared.document.busy = False
    pages.retry_evictions()
    assert not shared.document.evicted and "1.psd" in pages.retained
    assert pages.finish_preload(shared)
    assert pages.finish_shared_open(shared, queue, ok=True) is request


def test_repeated_file_entry_only_queues_one_display_conversion(monkeypatch):
    session, pages, _ = book(monkeypatch, offsets=(1, 2))
    session.task.files[2] = session.task.files[1]
    visit(session, pages, "0.psd")
    queue = PreloadQueue()
    pages.schedule(FAST, queue)
    request = pages.request_file("1.psd", FAST)
    queue.set_open(request.wait_for)
    assert queue.take() is request.wait_for
    assert queue.take().kind == "extra"


def test_merged_pixels_alone_cannot_commit_fast_page_after_failed_conversion(monkeypatch):
    session, pages, _ = book(monkeypatch, offsets=(1,))
    current = visit(session, pages, "0.psd")
    queue = PreloadQueue()
    pages.schedule(FAST, queue)
    merged = queue.take()
    merged.document.merged = True
    pending = pages.request_file("1.psd", FAST)
    assert pending.job is not None and pages.current is current
    pages.cancel()
    assert pages.finish_preload(merged, ok=False)
    first = pages.request_file("1.psd", FAST)
    assert first.job is not None
    assert pages.finish_open(first.job, ok=False) is first
    assert pages.current is current and session.position.file == "0.psd"
    retry = pages.request_file("1.psd", FAST)
    assert retry.job is not None and retry.job is not first.job
    assert pages.finish_open(retry.job, ok=True) is retry
    assert pages.request_file("1.psd", FAST).job is None


@pytest.mark.parametrize("alpha", [True, False])
def test_failed_front_warm_is_not_retried_until_next_selection(alpha):
    doc = Document(Path("broken.psd"))
    layer = LayerInfo("a", "标题", (2, 3, 6, 7), True, "type")
    doc.layers = [layer]
    doc.mark_all_layers_warmed = Mock()
    pixels = Mock(side_effect=[OSError("坏通道"), np.ones((4, 4))])
    layer.image_loader = pixels
    doc.layer_image = lambda _: layer.load_image()
    if alpha:
        layer.bounds_loader = Mock(side_effect=OSError("坏 alpha"))

    PreloadJob("broken.psd", "open", doc, "a").warm_layers()
    assert not layer.has_visual_bounds()
    assert layer.visual_bounds() is None
    PreloadJob("broken.psd", "extra", doc, WARM_ALL).warm_layers()
    assert layer.visual_bounds() is None
    pixels.assert_called_once()
    PreloadJob("broken.psd", "open", doc, "a").warm_layers()
    assert layer.has_visual_bounds() and layer.visual_bounds() == (0, 0, 4, 4)
    assert pixels.call_count == 2


@pytest.mark.parametrize(("offsets", "expected"), [
    (MOBILE, ["4.psd", "3.psd", "5.psd"]),
    (DESKTOP, ["4.psd", "2.psd", "3.psd", "5.psd", "6.psd", "7.psd"]),
])
def test_real_queue_and_eviction_share_platform_range(monkeypatch, offsets, expected):
    session, pages, _ = book(monkeypatch, offsets=offsets)
    old = visit(session, pages, "0.psd")
    current = visit(session, pages, "4.psd")
    queue = PreloadQueue()
    pages.schedule(VISUAL, queue)
    assert pages.retained == set(expected)
    assert old.evicted and not current.evicted
    assert pages.progress == PreloadProgress(len(expected) - 1, len(expected))
    for name in expected[1:]:
        job = queue.take()
        assert (job.file, job.kind) == (name, "merged")
        assert pages.finish_preload(job)
    assert pages.progress == PreloadProgress(0, len(expected))
    for name in expected:
        job = queue.take()
        assert (job.file, job.kind, job.layer_id) == (name, "extra", WARM_ALL)
        assert pages.finish_preload(job)
    assert pages.progress == PreloadProgress(0, 0)


@pytest.mark.parametrize(("mode", "bg", "warm", "expected"), [
    (FAST, False, False, ""),
    (FAST, True, False, None),
    (VISUAL, True, False, WARM_ALL),
    (VISUAL, False, True, ""),
    (VISUAL, True, True, None),
])
def test_extra_stage_only_does_missing_work(monkeypatch, mode, bg, warm, expected):
    session, pages, _ = book(monkeypatch, pages=1)
    doc = visit(session, pages, "0.psd")
    doc.bg = bg
    for layer in doc.layers:
        layer.ready = warm
    queue = PreloadQueue()
    pages.schedule(mode, queue)
    assert pages.progress == PreloadProgress(0, int(expected is not None))
    if expected is not None:
        job = queue.take()
        assert job.kind == "extra" and job.layer_id == expected
        assert pages.finish_preload(job)
    doc.bg = doc.all_layers_warmed = True
    pages.schedule(mode, queue)
    assert pages.progress == PreloadProgress(0, 0)


@pytest.mark.parametrize("publish_before_reschedule", [False, True])
def test_rescheduling_keeps_same_merged_request_once(monkeypatch, publish_before_reschedule):
    session, pages, _ = book(monkeypatch, offsets=MOBILE)
    queue = PreloadQueue()
    visit(session, pages, "0.psd")
    pages.schedule(FAST, queue)
    merged = queue.take()
    assert (merged.kind, merged.file) == ("merged", "1.psd")
    pages.schedule(VISUAL, queue)
    merged.document.merged = publish_before_reschedule
    pages.schedule(FAST, queue)
    assert pages.progress == PreloadProgress(1, 2)
    # 即使两次调度时尚未解码完，下一项也应该进入背景阶段。
    assert queue.take().kind == "extra"
    merged.document.merged = True
    assert pages.finish_preload(merged)
    assert not pages.finish_preload(merged)
    assert pages.progress == PreloadProgress(0, 2)


@pytest.mark.parametrize("release", [False, True])
def test_late_merged_result_cannot_replace_reopened_page(monkeypatch, release):
    session, pages, _ = book(monkeypatch, offsets=MOBILE)
    queue = PreloadQueue()
    visit(session, pages, "0.psd")
    pages.schedule(FAST, queue)
    stale = queue.take()
    if release:
        pages.release()
        pages.bind({}, pages.new_cache(), MOBILE)
    else:
        visit(session, pages, "9.psd")
        pages.schedule(FAST, queue)
        assert stale.document.evicted
    visit(session, pages, "0.psd")
    pages.schedule(VISUAL, queue)
    replacement = queue.take()
    assert stale.document is not replacement.document
    assert stale.file == replacement.file and stale.kind == replacement.kind
    assert not pages.finish_preload(stale)
    assert pages.progress == PreloadProgress(1, 2)
    assert pages.finish_preload(replacement)
    assert not pages.finish_preload(replacement)
    old = queue.take()
    visit(session, pages, "9.psd")
    pages.schedule(FAST, queue)
    assert old.document.evicted
    assert not pages.finish_preload(old)
    assert old.file not in pages.retained
    assert pages.progress == PreloadProgress(1, 2)


def test_delayed_background_still_pins_after_reschedule(monkeypatch):
    session, pages, cache = book(monkeypatch, pages=2)
    doc = visit(session, pages, "0.psd")
    queue = PreloadQueue()
    pages.schedule(FAST, queue)
    merged = queue.take()
    merged.document.merged = True
    assert pages.finish_preload(merged)
    bg = queue.take()
    assert bg.document is doc
    doc.bg = True  # 后台开始读取后，展示层可能先于解码完成重新调度。
    pages.schedule(FAST, queue)
    assert cache.pinned_count == 0
    doc.bg_id = "a"
    assert pages.finish_preload(bg)
    assert cache.pinned_count == 1
    assert pages.progress == PreloadProgress(0, 1)
    visit(session, pages, "1.psd")
    pages.schedule(FAST, queue)
    assert cache.pinned_count == 0


@pytest.mark.parametrize("return_to_fast", [True, False])
def test_background_in_flight_survives_layer_plan_changes(monkeypatch, return_to_fast):
    session, pages, cache = book(monkeypatch, pages=1)
    doc = visit(session, pages, "0.psd")
    queue = PreloadQueue()
    pages.schedule(FAST, queue)
    background = queue.take()
    assert background.kind == "extra" and not background.layer_id
    doc.bg = True  # 已进入后台解码，尚未发布像素和背景 ID。
    pages.schedule(VISUAL, queue)
    if return_to_fast:
        pages.schedule(FAST, queue)
    assert pages.progress == PreloadProgress(0, 1)
    doc.bg_id = "a"
    assert pages.finish_preload(background)
    assert cache.pinned_count == 1
    assert not pages.finish_preload(background)
    if not return_to_fast:
        # 先到达的背景不能提前结束仍在队列里的视觉边界预热。
        assert pages.progress == PreloadProgress(0, 1)
        layers = queue.take()
        assert layers.layer_id == WARM_ALL
        assert pages.finish_preload(layers)
    assert pages.progress == PreloadProgress(0, 0)


def test_retry_busy_document_until_idle_and_protect_open_target(monkeypatch):
    session, pages, _ = book(monkeypatch)
    old = visit(session, pages, "0.psd")
    old.busy = True
    visit(session, pages, "9.psd")
    pages.schedule(FAST, PreloadQueue())
    assert not old.evicted and pages.needs_retry
    for _ in range(25):
        pages.retry_evictions()
    assert not pages.needs_retry and not old.evicted
    old.busy = False
    pages.retry_evictions()
    assert old.evicted
    opening = pages.request_file("0.psd", VISUAL)
    assert opening.document is not old
    assert opening.job.layer_id == "a"
    pages.trim()
    assert not opening.document.evicted and pages.opening_file
    assert pages.cancel() is opening
    pages.trim()
    assert opening.document.evicted and not pages.opening_file


def test_retry_same_layer_ignores_old_job_and_keeps_position(monkeypatch):
    session, pages, _ = book(monkeypatch, pages=1)
    doc = visit(session, pages, "0.psd")
    first = pages.request_layer(1, VISUAL)
    assert pages.cancel() is first
    second = pages.request_layer(1, VISUAL)
    assert first.document is second.document is doc
    assert first.target == second.target
    assert pages.finish_open(first.job) is None
    assert session.position.index == 0
    assert pages.finish_open(second.job) is second
    assert session.select(second.target) and session.position.index == 1
    assert pages.finish_open(second.job) is None


@pytest.mark.parametrize("cancel", [True, False])
def test_replanned_file_keeps_restore_target_and_rejects_old_results(monkeypatch, cancel):
    session, pages, _ = book(monkeypatch, offsets=MOBILE)
    visit(session, pages, "9.psd")
    assert session.select(session.layer_at(1))
    visit(session, pages, "0.psd")
    pages.schedule(FAST, PreloadQueue())
    original = pages.request_file("9.psd", FAST, restore=True)
    assert original.target.layer_id == "b" and original.job.layer_id == ""
    visual = pages.replan_open_file(VISUAL)
    assert visual.target == original.target and visual.document is original.document
    assert visual.job.layer_id == "b" and pages.replan_open_file(VISUAL) is None
    pages.trim()
    assert not visual.document.evicted and pages.opening_file
    assert pages.finish_open(original.job) is None
    assert session.position.file == "0.psd"
    if cancel:
        assert pages.cancel() is visual
        pages.trim()
        assert visual.document.evicted and pages.finish_open(visual.job) is None
        assert session.position.file == "0.psd"
    else:
        fast = pages.replan_open_file(FAST)
        assert fast.job.layer_id == "" and pages.finish_open(visual.job) is None
        assert pages.finish_open(fast.job) is fast
        assert session.select(fast.target) and session.position == original.target
    assert not pages.opening_file


def test_evicted_page_rereads_layer_order_and_changes_only_its_own_index(monkeypatch):
    session, pages, _ = book(monkeypatch)
    old = visit(session, pages, "0.psd")
    current = visit(session, pages, "9.psd")
    pages.schedule(FAST, PreloadQueue())
    assert old.evicted

    class Reordered(Document):
        def __init__(self, path, **options):
            super().__init__(path, **options)
            self.layers.reverse()

    monkeypatch.setattr(preload, "PSDDocument", Reordered)
    request = pages.request_file("0.psd", VISUAL)
    assert request.job.layer_id == "b"
    assert session.layer_ids("0.psd") == session.layer_names("0.psd") == ("b", "a")
    assert session.position.file == "9.psd" and pages.current is current
    assert session.layer_ids("9.psd") == ("a", "b")


def test_release_invalidates_old_cache_and_all_results(monkeypatch):
    session, pages, cache = book(monkeypatch, pages=1)
    doc = visit(session, pages, "0.psd")
    doc.bg_id = "a"
    queue = PreloadQueue()
    pages.schedule(VISUAL, queue)
    extra = queue.take()
    opening = pages.request_layer(1, VISUAL)
    generation = cache.current_generation()
    pixels = np.zeros(1, dtype=np.uint8)
    cache.put(str(doc.path), "a", pixels, generation)
    assert len(cache) == cache.pinned_count == 1
    pages.release()
    assert len(cache) == cache.pinned_count == 0
    assert pages.current is pages.progress is None and not pages.retained
    cache.put(str(doc.path), "a", pixels, generation)
    assert len(cache) == 0
    pages.bind({}, pages.new_cache(), MOBILE)
    visit(session, pages, "0.psd")
    pages.schedule(VISUAL, queue)
    retry = pages.request_layer(1, VISUAL)
    assert not pages.finish_preload(extra)
    assert pages.finish_open(opening.job) is None
    assert pages.finish_open(retry.job) is retry


def test_budget_applies_to_current_and_concurrent_candidate(monkeypatch):
    session, pages, cache = book(monkeypatch)
    candidate = pages.new_cache()
    for policy, layer, bg in (("aggressive", 256, 68), ("balanced", 512, 512), ("relaxed", 768, 768)):
        budget = MEMORY_BUDGETS[policy]
        pages.set_budget(budget)
        assert cache.max_bytes == pages.new_cache().max_bytes == layer * 1024**2
        assert budget.backgrounds == bg * 1024**2
    pages.release()
    pages.bind({}, candidate, DESKTOP)
    assert candidate.max_bytes == cache.max_bytes


def test_queue_preserves_latest_request_and_priority_after_stop():
    queue = PreloadQueue()
    doc = Document(Path("0.psd"))
    old = PreloadJob("0.psd", "open", doc, "a")
    latest = PreloadJob("0.psd", "open", doc, "b")
    bg = PreloadJob("0.psd", "extra", doc)
    queue.replace((bg,))
    queue.set_open(old)
    queue.stop()
    queue.set_open(latest)
    assert queue.take() is None
    queue.resume()
    assert queue.take() is latest
    queue.set_open(old)
    queue.set_open(None)
    assert queue.take() is bg
