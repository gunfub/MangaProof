# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""工作台的关闭顺序。允许用户重试时始终保留在途工作的所有权。"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field

from PySide6.QtCore import QDeadlineTimer
from PySide6.QtWidgets import QMessageBox, QWidget

from mangaproof.preload import PreloadCoordinator
from mangaproof.report.controller import ReportController
from mangaproof.review import persistence
from mangaproof.review.opening import Handoff, ReadyTask
from mangaproof.review.session import TaskSession
from mangaproof.ui.navigation import ReviewNavigation
from mangaproof.ui.poprako_flow import PoprakoFlow
from mangaproof.ui.report_jobs import ReportJobs
from mangaproof.ui.task_open import TaskOpener
from mangaproof.ui.update_flow import UpdateFlow
from mangaproof.ui.worker_handle import WorkerHandle


@dataclass
class WindowShutdown:
    window: QWidget
    session: TaskSession
    pages: PreloadCoordinator
    navigation: ReviewNavigation
    opener: TaskOpener
    reports: ReportController
    report_jobs: ReportJobs
    updates: UpdateFlow
    poprako: PoprakoFlow
    save_before_close: Callable[[str], bool]
    disposed: bool = field(default=False, init=False)
    _preparing: bool = field(default=False, init=False)

    @property
    def accepting_jobs(self) -> bool:
        """保留任务供超时的线程读取，不代表还可以启动新工作或向窗口交付结果。"""
        return not self.disposed and not self._preparing and self.navigation.preload is not None

    @property
    def closed(self) -> bool:
        """清空面板时也会短暂无预加载线程，此时窗口仍处在关闭或交接流程中。"""
        return not self._preparing and self.navigation.preload is None

    @contextmanager
    def suspend_jobs(self, *, allow_edits: bool = False):
        """按钮状态和对比切换都能触发同步编辑。操作停止、保存及释放期间保护同一份进度。"""
        previous, read_only = self._preparing, self.session.read_only
        owner = self.navigation.preload
        if not previous and owner is not None:
            owner.pause_open()
        self._preparing = True
        self.session.read_only = self.disposed or not allow_edits
        try:
            yield
        finally:
            self._preparing = previous
            self.session.read_only = self.disposed or read_only
            if self.accepting_jobs and owner is self.navigation.preload:
                owner.resume_open()

    def _cancel_task_jobs(self) -> list[WorkerHandle]:
        # 保存失败的模态警告仍会处理 Qt 事件。先作废在途结果和待生成的返修单。
        self.reports.discard_completion()
        jobs = [job for job in (self.opener.active, *self.report_jobs.active()) if job]
        for job in jobs:
            job.cancel_for_close()
        return jobs

    def prepare_handoff(self, candidate: ReadyTask) -> Handoff:
        """写入恢复结果也属于交接过程。旧任务保存后到正式替换前不能再接受编辑。"""
        if not self.accepting_jobs:
            return Handoff.BLOCKED
        with self.suspend_jobs():
            return candidate.prepare_handoff(
                self.session, prepare_switch=lambda saved: self._stop_task("切换任务", already_saved=saved),
                write=persistence.save_task,
            )

    def prepare_task_close(self) -> bool:
        if not self.accepting_jobs:
            return False
        with self.suspend_jobs():
            return self._stop_task("关闭当前任务", already_saved=False)

    def _stop_task(self, action: str, *, already_saved: bool) -> bool:
        jobs = self._cancel_task_jobs()
        if not already_saved and not self.save_before_close(action):
            return False

        deadline = QDeadlineTimer(5000)
        pending = [job.title for job in jobs if not job.wait_for_close(deadline.remainingTime())]
        if self.disposed:  # 按钮恢复可同步通知宿主退出。
            return False
        if not pending:
            # 解码线程在此才收到停止请求，保留其独立等待时限及超时恢复策略。
            if self.navigation.preload.stop():
                return True
            pending.append("PSD 预加载")
        QMessageBox.warning(
            self.window, action,
            f"等待后台操作结束超时：{'、'.join(pending)}。\n"
            f"已取消{action}，请稍后重试。",
        )
        return False

    def _resume_after_rejection(self) -> None:
        if not self.disposed:
            self.navigation.preload.resume()

    def _network_ready(self, action: str) -> bool:
        if not self.poprako.wait_for_close():
            QMessageBox.warning(self.window, action, f"同步窗口或后台请求仍在运行，已取消{action}，请稍后重试。")
            return False
        if not self.updates.wait_for_close():
            QMessageBox.warning(self.window, action, f"更新后台线程仍在收尾，已取消{action}，请稍后重试。")
            return False
        return not self.disposed

    def prepare_exit(self, save_settings: Callable[..., bool]) -> bool:
        """正常退出或交接安装器。设置告警期间若进度变化，须再次保存。"""
        installing = self.updates.installing
        action = "安装更新" if installing else "退出"
        # 网络忙时关闭已被拒绝。此时尚未作废任务，警告期间的结果应照常核对和交付。
        if not self.accepting_jobs or not self._network_ready(action):
            return False
        with self.suspend_jobs():
            if not self._stop_task(action, already_saved=False):
                return False
            revision = self.session.revision
            # 设置告警可能处理排队的编辑。保留这些修改，返回后再核对并补存。
            with self.suspend_jobs(allow_edits=True):
                saved = save_settings(warning=f"程序设置未写入。检查任务进度后将继续{action}。")
            if not saved or self.session.revision != revision:
                if self.disposed or not self._network_ready(action) or not self._stop_task(
                    action, already_saved=revision == self.session.revision,
                ):
                    self._resume_after_rejection()
                    return False
            if installing and not self.updates.launch_desktop_installer():
                self._resume_after_rejection()
                return False
            return not self.disposed

    def stop_on_exit(self, save_task: Callable[[], bool]) -> None:
        """启动中断或宿主结束事件循环。尽力保存，不弹框。应用级同步由 aboutToQuit 收尾。"""
        if self.disposed:
            return
        self.disposed = True
        self.session.read_only = True
        if self.navigation.preload is None:
            return  # 已正常关闭，或旧任务正由 release_task 同步释放。
        jobs = self._cancel_task_jobs()
        self.updates.cancel_for_exit()
        try:
            save_task()
        finally:
            # Qt 子控件随窗口销毁。若宿主仍持有窗口的 Python 对象，最后一个超时
            # 线程回收后还需显式清空文档和图层缓存，届时不能再访问 Qt 控件。
            pending = 0

            def reclaimed() -> None:
                nonlocal pending
                pending -= 1
                if not pending:
                    self._release_resources()

            deadline = QDeadlineTimer(1000)
            if not self.navigation.preload.stop_on_exit(deadline, on_reclaimed=reclaimed):
                pending += 1
            for job in jobs:
                if not job.wait_on_exit(deadline, on_reclaimed=reclaimed):
                    pending += 1
            self.updates.stop_on_exit(deadline)
            self.navigation.release()
            if not pending:
                self._release_resources()

    def release_task(self) -> None:
        """只在访问任务的线程都已结束后释放。"""
        self.navigation.release()
        self._release_resources()

    def _release_resources(self) -> None:
        self.pages.release()
        self.session.release()
        self.reports.reset_for_task()
