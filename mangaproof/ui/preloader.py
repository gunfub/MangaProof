# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""PSD 预加载的 Qt 适配。解码线程只使用请求自带的文档，显示图和计时器由主线程管理。"""

from __future__ import annotations

import logging
from collections.abc import Callable

from PySide6.QtCore import QDeadlineTimer, QObject, QThread, QTimer, Signal, Slot
from PySide6.QtGui import QImage

from mangaproof.preload import (
    MEMORY_BUDGETS,
    OpenRequest,
    PreloadCoordinator,
    PreloadJob,
    PreloadQueue,
)
from mangaproof.psd.document import PSDDocument
from mangaproof.psd.loader import NoCompositeError, PSDReadError
from mangaproof.ui.viewer_widget import SOURCE_BG, SOURCE_MERGED, numpy_to_qimage
from mangaproof.ui.worker_handle import wait_or_detach

log = logging.getLogger(__name__)


def _convert(pixels, source: str, rel: str) -> tuple[bool, QImage | None]:
    try:
        image = numpy_to_qimage(pixels)
        # Qt 分配失败也可能返回空图。此时不能让前台再次分配同一张大图。
        if image is None or image.isNull():
            raise MemoryError(f"{source}转换为 QImage 返回空图：{rel}")
    except Exception:
        log.exception("%s转换为 QImage 失败：%s", source, rel)
        return False, None
    return True, image


def _merged_image(doc: PSDDocument, rel: str) -> tuple[bool, QImage | None]:
    try:
        pixels = doc.merged_np()
    except (NoCompositeError, PSDReadError, OSError):
        # 缺图时前台仍可打开文档、提示缺少 Original。
        log.warning("合成图不可用：%s", rel, exc_info=True)
        return True, None
    return _convert(pixels, "合成图", rel)


def _process(job: PreloadJob) -> tuple[bool, QImage | None]:
    doc = job.document
    try:
        if job.kind == "layer":
            job.warm_layers()
            return True, None

        if job.kind == "extra":
            doc.prepare_bg()
            job.warm_layers()
            bg = doc.bg_image()
            return _convert(bg[2], "背景图", job.file) if bg is not None else (True, None)

        doc.prepare_merged()
        ok, image = _merged_image(doc, job.file)
        if ok and job.kind == "open":
            job.warm_layers()
        return ok, image
    except Exception:
        # 线程边界。单次请求失败不能终止后续请求，也不能交付其部分结果。
        log.exception("预加载失败：%s（%s）", job.file, job.kind)
        return False, None


class PreloadWorker(QThread):
    task_done = Signal(object, bool, object)  # 原请求、解码结果、可选显示图

    def __init__(self, parent=None):
        super().__init__(parent)
        self.jobs = PreloadQueue()
        self._resume_requested = False
        self.finished.connect(self._resume_if_stopped)

    def stop(self) -> None:
        self._resume_requested = False
        self.jobs.stop()

    def resume(self) -> None:
        """关闭被拒绝。等在途解码返回再重启同一线程。"""
        self._resume_requested = True
        self._resume_if_stopped()

    @Slot()
    def _resume_if_stopped(self) -> None:
        if self._resume_requested and self.isFinished():
            self._resume_requested = False
            self.jobs.resume()
            self.start()

    def run(self) -> None:
        while (job := self.jobs.take()) is not None:
            self.task_done.emit(job, *_process(job))
            del job  # 等待下一次请求时不能留住已驱逐的 PSD


class DisplayImages:
    """合成图按页窗口保留。背景按最近生成顺序、字节配额淘汰，保护当前页。"""

    def __init__(self) -> None:
        self._images: dict[str, dict[str, QImage]] = {}

    def store(self, rel: str, source: str, image: QImage) -> None:
        slot = self._images.pop(rel, {})
        slot[source] = image
        self._images[rel] = slot

    def take(self, rel: str) -> dict[str, QImage]:
        return self._images.pop(rel, {})

    def retain(self, files: frozenset[str]) -> None:
        for rel in self._images.keys() - files:
            self._images.pop(rel)

    def trim(self, current: str, budget: int) -> None:
        total = sum(
            slot[SOURCE_BG].sizeInBytes() for slot in self._images.values() if SOURCE_BG in slot
        )
        for rel in list(self._images):
            if total <= budget:
                break
            slot = self._images[rel]
            if rel != current and SOURCE_BG in slot:
                total -= slot.pop(SOURCE_BG).sizeInBytes()
                if not slot:
                    del self._images[rel]


class PreloadDriver(QObject):
    """每个任务独立的线程、完成信号和显示图缓存。"""

    open_finished = Signal(object, bool)
    progress_changed = Signal()
    background_ready = Signal(object)

    def __init__(self, pages: PreloadCoordinator, policy: str, parent=None):
        super().__init__(parent)
        self._pages = pages
        self._images = DisplayImages()
        self._timer = QTimer(self)
        self._timer.setInterval(200)
        self._timer.timeout.connect(self._retry)
        self._worker = PreloadWorker(self)
        self._worker.task_done.connect(self._receive)
        self._released = False
        self._paused = False
        self._deferred: list[tuple[PreloadJob, bool, QImage | None]] = []
        self.apply_policy(policy)
        self._worker.start()

    def apply_policy(self, policy: str) -> None:
        budget = MEMORY_BUDGETS[policy]
        self._pages.set_budget(budget)
        self._quota = budget.backgrounds
        self._images.trim(self._pages.current_file, self._quota)

    def stop(self) -> bool:
        self._worker.stop()
        if self._worker.wait(8000):
            return True
        self.resume()
        return False

    def stop_on_exit(
        self, deadline: QDeadlineTimer, *, on_reclaimed: Callable[[], None] | None = None,
    ) -> bool:
        """外部退出后，即使在途解码超时也不能恢复预加载。"""
        self._released = True
        self._timer.stop()
        self._worker.stop()
        return wait_or_detach(self._worker, deadline, on_reclaimed=on_reclaimed)

    def resume(self) -> None:
        self._worker.resume()

    def release(self) -> None:
        """停止或脱离后清空显示缓存和待处理队列。共享文档由工作台在最后一个使用者结束后释放。"""
        self._released = True
        self._deferred.clear()
        self._timer.stop()
        self._worker.jobs.set_open(None)
        self._worker.jobs.replace(())
        self._images.retain(frozenset())
        self.deleteLater()

    def take_images(self, request: OpenRequest) -> dict[str, QImage] | None:
        """提交位置前取首帧。回看已访问过的页面时，旧显示图已随画布释放。

        这类页面仍可同步使用现有像素，转换失败则保留原页，下次走后台重试。
        """
        rel = request.target.file
        images = self._images.take(rel)
        if SOURCE_MERGED in images or (request.job and request.job.kind == "open"):
            return images
        try:
            ok, image = _merged_image(request.document, rel)
        except Exception:
            log.exception("读取已准备的合成图失败：%s", rel)
            ok = False
        if not ok:
            self._pages.display_failed(rel)
            return None
        if image is not None:
            images[SOURCE_MERGED] = image
        return images

    def submit(self, request: OpenRequest) -> None:
        self._worker.jobs.set_open(request.wait_for or request.job)

    def cancel(self) -> OpenRequest | None:
        request = self._pages.cancel()
        if request is not None:
            self._worker.jobs.set_open(None)
            self.trim()
        return request

    def schedule(self, mode: str) -> None:
        self._pages.schedule(mode, self._worker.jobs)
        self._sync_cache()
        self._images.trim(self._pages.current_file, self._quota)
        self.progress_changed.emit()

    def trim(self) -> None:
        self._pages.trim()
        self._sync_cache()

    def _retry(self) -> None:
        if not self._released:
            self._pages.retry_evictions()
            self._sync_cache()

    def _sync_cache(self) -> None:
        self._images.retain(self._pages.retained)
        if self._pages.needs_retry:
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._timer.stop()

    def pause_open(self) -> None:
        """暂不取走前台请求，保留进度框和用户取消的机会。"""
        self._paused = True

    def resume_open(self) -> None:
        self._paused = False
        if self._deferred:
            # 等关闭调用栈退出再交付。原任务若已释放，release 会清空结果。
            QTimer.singleShot(0, self, self._deliver_deferred)

    def _deliver_deferred(self) -> None:
        results, self._deferred = self._deferred, []
        for result in results:
            self._receive(*result)  # 按原请求身份重新过滤取消、切页和重试。

    @Slot(object, bool, object)
    def _receive(self, job: PreloadJob, ok: bool, image: QImage | None) -> None:
        if self._released:
            return
        if self._paused and self._pages.awaiting(job):
            self._deferred.append((job, ok, image))
            return
        self._retry()
        if job.kind in ("open", "layer"):
            request = self._pages.finish_open(job, ok=ok)
            if request is None:
                return
            if ok and job.kind == "open" and image is not None:
                self._images.store(job.file, SOURCE_MERGED, image)
            self.open_finished.emit(request, ok)
            return
        if not self._pages.finish_preload(job, ok=ok):
            return
        if ok and image is not None and not (
            job.kind == "merged" and job.document is self._pages.current
        ):
            source = SOURCE_BG if job.kind == "extra" else SOURCE_MERGED
            self._images.store(job.file, source, image)
            self._images.trim(self._pages.current_file, self._quota)
            if source == SOURCE_BG and job.document is self._pages.current:
                self.background_ready.emit(image)
        self.progress_changed.emit()
        if job.kind == "merged":
            request = self._pages.finish_shared_open(job, self._worker.jobs, ok=ok)
            if request is not None:
                self.open_finished.emit(request, ok)
