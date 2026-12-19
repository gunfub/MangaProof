# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""监制导航。预加载协调器保留唯一的前台请求，会话只提交已就绪的位置。"""

from __future__ import annotations

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import QMessageBox, QProgressDialog

from mangaproof.config.settings import Settings, effective_memory_policy
from mangaproof.config.settings_runtime import SettingsChanges
from mangaproof.position_modes import POSITION_FAST
from mangaproof.preload import OpenRequest, PreloadCoordinator, layer_ready
from mangaproof.psd.loader import NoCompositeError
from mangaproof.review.panels import project_panels, project_selection
from mangaproof.review.session import TaskSession
from mangaproof.ui.preloader import PreloadDriver
from mangaproof.ui.review_canvas import ReviewCanvas
from mangaproof.ui.review_panels import ReviewPanels
from mangaproof.ui.viewer_widget import ViewerWidget


class ReviewNavigation(QObject):
    interrupt_compare = Signal()
    check_completion = Signal()
    message = Signal(str, int)
    save_requested = Signal()
    page_changed = Signal()
    layer_changed = Signal()
    progress_changed = Signal()

    def __init__(
        self, session: TaskSession, pages: PreloadCoordinator, settings: Settings,
        viewer: ViewerWidget, panels: ReviewPanels,
    ):
        super().__init__(viewer)
        self._session = session
        self._pages = pages
        self._settings = settings
        self._viewer = viewer
        self._canvas = ReviewCanvas(session, settings, viewer)
        self._panels = panels
        self._warned: set[str] = set()
        self._dialog: QProgressDialog | None = None
        self._position_deferred = False
        self.preload: PreloadDriver | None = None

        panels.clear()
        panels.files.file_activated.connect(self._activate_file)
        panels.layers.layer_activated.connect(self._request_layer)
        panels.stats.layer_chip_clicked.connect(self._request_layer)

    def start_preload(self) -> None:
        """窗口构造完成或旧任务释放后，启动独立的预加载线程。"""
        policy = effective_memory_policy(self._settings.memory_policy)
        self.preload = PreloadDriver(self._pages, policy, self)
        self.preload.open_finished.connect(self._finish)
        self.preload.progress_changed.connect(self.progress_changed)
        self.preload.background_ready.connect(self._canvas.show_background)

    def release(self) -> None:
        """停止或脱离预加载后，作废旧任务回调，再关闭进度框并释放画布。"""
        self.preload.release()
        self.preload = None
        self._position_deferred = False
        self._warned.clear()
        self._close_progress()
        self._canvas.clear()
        self._panels.clear()

    def show_initial(self) -> None:
        task = self._session.task
        self._panels.bind(task.task_name, task.task_type, [r.relative_path for r in task.files])
        self.progress_changed.emit()
        rel = self._session.initial_file
        if rel:
            self._request_file(rel, restore=True)
        if self._session.task is not task:
            return  # 警告框处理事件期间可能切换或关闭任务。
        if not rel or self._pages.opening_file:
            self.refresh_panels()
        if not self._session.position.file:
            # 首次打开未提交位置时，也要保存新建或重绑的任务。
            self.save_requested.emit()
            self._viewer.setFocus()

    def refresh_panels(self) -> None:
        data = project_panels(self._session)
        if data is not None:
            self._panels.show(data)
            self._viewer.set_issues(data.selection.visible_issues(self._settings.issue_scope))
        self.page_changed.emit()

    def step_file(self, step: int) -> None:
        self._switch_file(self._session.adjacent_file(step))

    def step_layer(self, step: int) -> None:
        self._request_layer(self._session.position.index + step)

    def advance(self) -> None:
        target = self._session.next_unreviewed()
        if target is None:
            self.check_completion.emit()
        elif target.file == self._session.position.file:
            self._request_layer(target.index)
        else:
            self._switch_file(target.file)

    def _activate_file(self, index: int) -> None:
        rel = self._session.file_at(index)
        if rel == self._session.position.file:
            # 选中当前页的重复记录时，仍回到首次出现的行。
            self._panels.restore_file(self._session.file_index)
        self._switch_file(rel)

    def _switch_file(self, rel: str | None) -> None:
        if self._session.read_only:
            self._panels.restore_file(self._session.file_index)
            return
        if rel and rel != self._session.position.file:
            self.interrupt_compare.emit()
            self._request_file(rel)
        elif rel and self._pages.opening_file:
            self._cancel()
            self._resume_position()

    def _request_file(self, rel: str, *, restore: bool = False) -> None:
        if self._session.read_only or self.preload is None:
            return
        self._cancel(restore=False)
        request = self._pages.request_file(rel, self._settings.position_mode, restore=restore)
        if request is None:
            self._file_failed(rel)
        else:
            self._open(request)

    def _request_layer(self, index: int) -> None:
        if self._session.read_only:
            self._panels.restore_layer(self._session.position.index)
            return
        if self._session.layer_at(index) is None:
            return
        self._cancel()
        request = self._pages.request_layer(index, self._settings.position_mode)
        if request is not None:
            self._open(request)

    def _open(self, request: OpenRequest) -> None:
        if request.job is None:
            self._finish(request, True)
            return
        self.preload.submit(request)
        rel = request.target.file
        if request.kind == "layer":
            rel += f" / {request.document.layers[request.target.index].name}"
        self._show_progress(rel)

    def _finish(self, request: OpenRequest, ok: bool) -> None:
        """同步与异步共用提交路径。驱动已按请求身份过滤取消和同名重试的旧结果。"""
        self._close_progress()
        page = request.kind == "file"
        if not ok or (not page and request.document is not self._pages.current):
            if page:
                self._file_failed(request.target.file)
            else:
                self._restore_layer(request)
            return
        if page:
            images = self.preload.take_images(request)
            if images is None:
                self._file_failed(request.target.file)
                return
        if not self._session.select(request.target):
            if page:
                self.preload.trim()
                self.refresh_panels()
                self._resume_position()
            else:
                self._restore_layer(request)
            return

        self._position_deferred = False
        # 进度框非模态。等待时用户可能在原页重新开启对比。
        self.interrupt_compare.emit()
        if page:
            self._canvas.show_page(request.document, images)
            self.refresh_panels()
        else:
            self._canvas.show_layer()
            selection = project_selection(self._session)
            self._panels.select(selection)
            self._viewer.set_issues(selection.visible_issues(self._settings.issue_scope))
            self.layer_changed.emit()
        self.save_requested.emit()
        self._viewer.setFocus()
        if page:
            self.preload.schedule(self._settings.position_mode)
            # 警告框会跑嵌套事件循环。面板、位置和保存先保持一致，返回后不再碰旧页。
            self._check_original(request)

    def _check_original(self, request: OpenRequest) -> None:
        rel = request.target.file
        if rel in self._warned:
            return
        try:
            request.document.merged_np()
        except NoCompositeError:
            self._warned.add(rel)
            QMessageBox.warning(
                self._viewer.window(), "无 Original",
                "该 PSD 不包含可用的 merged/composite image，\n"
                "本程序无法提供 Original 显示（不进行程序重新合成）。",
            )
        except Exception:
            self._warned.add(rel)
            self._warn_unreadable(rel)

    def _warn_unreadable(self, rel: str) -> None:
        QMessageBox.warning(self._viewer.window(), "打开 PSD", f"无法读取该 PSD 文件：{rel}")

    def _file_failed(self, rel: str) -> None:
        self.preload.trim()
        self.refresh_panels()
        self._resume_position()
        self._warn_unreadable(rel)

    def _restore_layer(self, request: OpenRequest) -> None:
        self._panels.restore_layer(self._session.position.index)
        if request.target == self._session.position:
            # 用户取消了补定位本身或补定位失败，不得自动重试。
            self._position_deferred = False
        else:
            self._resume_position()

    def _cancel(self, *, restore: bool = True) -> None:
        """替换请求时只撤回前台作业。是否补定位取决于新导航最终停留的位置。"""
        request = self.preload.cancel()
        if request is None:
            return
        self._close_progress()
        if restore:
            if request.kind == "file":
                self.refresh_panels()
            else:
                self._panels.restore_layer(self._session.position.index)

    def _cancel_clicked(self) -> None:
        if self._pages.warming_current_layer:
            self._position_deferred = False
        self._cancel()
        self._resume_position()
        self.message.emit("已取消打开", 3000)

    def _show_progress(self, rel: str) -> None:
        dialog = QProgressDialog(
            f"正在加载 {rel}…\n（提取 merged image、背景图层与目标图层像素）",
            "取消", 0, 0, self._viewer.window(),
        )
        dialog.setWindowTitle("切换 PSD")
        dialog.setWindowModality(Qt.WindowModality.NonModal)
        dialog.setMinimumDuration(0)
        dialog.setMinimumWidth(400)
        dialog.canceled.connect(self._cancel_clicked)
        self._dialog = dialog
        dialog.show()

    def _close_progress(self) -> None:
        dialog = self._dialog
        if dialog is None:
            return
        self._dialog = None
        # close() 本身可能发出 canceled。先断开，防止旧对话框撤销新导航。
        dialog.canceled.disconnect(self._cancel_clicked)
        dialog.close()
        dialog.deleteLater()
        # 进度框关闭后，窗口必须重新激活才能继续使用单键快捷键。
        window = self._viewer.window()
        window.activateWindow()
        window.raise_()
        self._viewer.setFocus()

    def recenter(self) -> None:
        self._canvas.recenter()

    def ratio_changed(self) -> None:
        if self._settings.auto_locate:
            self._canvas.recenter()

    def apply_settings(self, changes: SettingsChanges) -> None:
        self.preload.apply_policy(effective_memory_policy(self._settings.memory_policy))
        self._viewer.set_wheel_mode(self._settings.wheel_mode)
        self._viewer.set_outline_pen_width(self._settings.layer_outline_width)
        selection = project_selection(self._session)
        self._viewer.set_issues(selection.visible_issues(self._settings.issue_scope))
        self._canvas.prepare_position_change()
        if changes.camera == "page":
            self._canvas.fit_page()

        mode = self._settings.position_mode
        if changes.position_mode_changed:
            request = self._pages.replan_open_file(mode)
            if request is not None:
                self.preload.submit(request)
        if self._pages.warming_current_layer:
            if mode != POSITION_FAST:
                return  # 仍在等待当前层的视觉边界，完成后按最新设置展示。
            self._cancel()

        self._position_deferred = not layer_ready(self._canvas.layer, mode)
        if self._position_deferred:
            self._resume_position()
        else:
            self._canvas.refresh_outline()
            if changes.camera == "layer":
                self._canvas.recenter()
        if changes.position_mode_changed and self._pages.current is not None:
            self.preload.schedule(mode)

    def _resume_position(self) -> None:
        """导航优先。只有仍停在原层且前台队列空闲时，才补做设置要求的定位。"""
        if self._position_deferred and not self._pages.opening:
            self._request_layer(self._session.position.index)
