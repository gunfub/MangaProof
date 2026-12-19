# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""一个工作台的同步入口。上传互斥、账号和在途连接仍由应用级 PoprakoJobs 托管。"""

from __future__ import annotations

import logging
from collections.abc import Callable

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QMessageBox, QWidget

from mangaproof.config.settings import Settings
from mangaproof.review.session import TaskSession
from mangaproof.ui.poprako_jobs import PoprakoJobs

log = logging.getLogger(__name__)


class PoprakoFlow(QObject):
    binding_changed = Signal()
    message = Signal(str, int)

    def __init__(
        self, session: TaskSession, settings: Settings, parent: QWidget, *,
        commit_settings: Callable[[Settings], bool],
    ):
        super().__init__(parent)
        self._parent = parent
        self._session = session
        self._settings = settings
        self._commit_settings = commit_settings
        self._jobs = PoprakoJobs.for_application()
        self._jobs.upload_interrupted.connect(self._notify_interrupted)
        self._opening = False

    def _notify_interrupted(self, text: str) -> None:
        self.message.emit(text, 30000)

    def open(self) -> None:
        if self._opening or self._session.read_only:
            return
        self._opening = True
        try:
            self._run_dialog()
        except Exception as exc:
            # 先停请求再弹窗，避免提示期间继续回写。运行时异常可能带有账号草稿。
            log.error("监制数据同步：对话框运行失败（%s）", type(exc).__name__)
            QMessageBox.critical(self._parent, "监制数据同步", "同步窗口异常中断，请重试。")
        finally:
            self._opening = False

    def _run_dialog(self) -> None:
        # 只在用户进入时加载同步客户端。没有任务也允许登录和设置代理。
        task, base_dir = self._session.task, self._session.base_dir
        log.info("监制数据同步：点击入口（task=%s, base_dir=%s）", task is not None, base_dir)
        try:
            from mangaproof.ui.poprako_dialog import PoprakoSyncDialog

            dialog = PoprakoSyncDialog(
                task, base_dir, self._settings, parent=self._parent,
                commit_settings=self._commit_settings, jobs=self._jobs,
            )
        except Exception as exc:
            # Qt 槽内发生异常时菜单会静默合上，保留日志及可用于排查的错误提示。
            log.exception("监制数据同步：对话框构造失败")
            QMessageBox.critical(
                self._parent, "监制数据同步",
                "打开同步窗口失败，已记录到日志。\n\n"
                f"{type(exc).__name__}: {exc}\n\n"
                "日志文件：logs/mangaproof.log",
            )
            return
        active = True

        def save_binding() -> None:
            if active and task is not None and task is self._session.task:
                self.binding_changed.emit()

        try:
            dialog.binding_changed.connect(save_binding)
            log.info("监制数据同步：对话框已构造，准备显示")
            dialog.exec()
        finally:
            active = False
            try:
                dialog.stop_requests()
            finally:
                dialog.deleteLater()
        log.info("监制数据同步：对话框已关闭")

    def wait_for_close(self) -> bool:
        return not self._opening and self._jobs.wait_for_close()
