# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""更新窗口、下载任务与安装请求的交接。桌面安装仅在本次关窗获准后启动。"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QDeadlineTimer, QObject, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QDialog, QMessageBox, QWidget

from mangaproof.config.settings import Settings
from mangaproof.ui.update_jobs import UpdateJobs
from mangaproof.update import cdk_store
from mangaproof.update.errors import InstallerError
from mangaproof.update.models import DownloadedPackage
from mangaproof.utils.platform import is_android_strict

if TYPE_CHECKING:
    from mangaproof.ui.update_dialog import UpdateDialog

log = logging.getLogger(__name__)


def _package(payload: object) -> DownloadedPackage:
    """保留旧窗口的单路径和 (路径, 摘要) 信号，拒绝缺失或错误的路径。"""
    if isinstance(payload, DownloadedPackage):
        path, digest, version = payload.path, payload.sha256, payload.version
    else:
        path, digest = payload if isinstance(payload, tuple) else (payload, "")
        version = ""
    if not isinstance(path, (str, Path)) or not str(path).strip() or not Path(path).name:
        raise ValueError("更新包路径无效")
    return DownloadedPackage(Path(path), str(digest or ""), version)


def _install_apk(parent: QWidget, package: Path) -> None:
    # Qt 的 Android 平台层通过 FileProvider 把 file:// 换成可共享的 content://。
    # 成功发起不代表安装成功，系统接手后主程序继续运行。
    try:
        if not package.is_file():
            log.error("安装失败：更新包不存在：%s", package)
            QMessageBox.critical(parent, "更新失败", f"更新包不存在：\n{package}")
            return
        if QDesktopServices.openUrl(QUrl.fromLocalFile(str(package))):
            log.info("已把 APK 交给系统安装器：%s", package)
            return
    except Exception as exc:
        log.error("系统安装器调用异常（%s）", type(exc).__name__)
    else:
        log.error("调起系统安装器失败：%s", package)
    QMessageBox.critical(
        parent, "更新失败",
        "无法调起系统安装器。\n\n"
        "请确认已为本应用授予「安装未知应用」权限后重试；"
        f"也可以在文件管理器中手动安装：\n{package}",
    )


class UpdateFlow(QObject):
    close_requested = Signal()

    def __init__(
        self, settings: Settings, parent: QWidget, *,
        commit_settings: Callable[..., bool], available: Callable[[], bool],
    ):
        super().__init__(parent)
        self._parent = parent
        self._settings = settings
        self._commit_settings = commit_settings
        self._available = available
        self._jobs = UpdateJobs(managed_by_window=True)
        self._opening = False
        self._dialog: UpdateDialog | None = None
        self._pending: DownloadedPackage | None = None
        self._closing = False

    def open(self) -> None:
        if self._opening or self._pending is not None or not self._available():
            return
        # 迁移凭据和提示设置失败时就可能进入嵌套事件循环。
        self._opening = True
        try:
            if self._jobs.files_busy:
                QMessageBox.warning(self._parent, "检查更新", "更新文件仍在收尾，请稍后再试。")
                return
            update = replace(self._settings.update)
            if cdk_store.migrate_plaintext_cdk(update):
                self._commit_settings(
                    replace(self._settings, update=update),
                    warning="CDK 已存入系统凭据库，但设置文件中仍保留明文。",
                )
            if self._available():
                self._pending = self._run_dialog()
        except Exception as exc:
            # 构造和编辑期间的异常文本可能包含未脱敏的凭据。
            log.error("更新窗口异常（%s）", type(exc).__name__)
            QMessageBox.critical(self._parent, "检查更新", "更新窗口异常，已记录到日志。请重试。")
        finally:
            self._opening = False
        if self._pending is not None:
            QTimer.singleShot(0, self, self._request_close)

    def _run_dialog(self) -> DownloadedPackage | None:
        from mangaproof.ui.update_dialog import UpdateDialog

        android = is_android_strict()
        dialog = UpdateDialog(
            self._settings, parent=self._parent, commit_settings=self._commit_settings,
            jobs=self._jobs,
        )
        self._dialog = dialog
        accepting = True
        desktop: DownloadedPackage | None = None

        def cancel() -> None:
            # rejected 的其他订阅者可能在 exec() 返回前再次处理事件。
            nonlocal accepting, desktop
            accepting = False
            desktop = None

        def install(payload: object) -> None:
            nonlocal accepting, desktop
            if not accepting or not self._available():
                return
            accepting = False
            try:
                package = _package(payload)
            except (TypeError, ValueError):
                QMessageBox.critical(self._parent, "更新失败", "更新包信息无效，请重新下载。")
                return
            if android:
                # 交接必须先于 accept() 对尚未退出的代理探测做有限等待。
                _install_apk(self._parent, package.path)
            else:
                desktop = package

        try:
            # 构造时凭据库可能要求系统认证，期间宿主可以发起正常退出。
            if not self._available():
                return None
            if isinstance(dialog, QDialog):
                dialog.rejected.connect(cancel)
            request = getattr(dialog, "package_install_requested", None)
            if request is None:
                request = dialog.install_requested
            request.connect(install)
            result = dialog.exec()
            # 兼容只发信号且 exec 无返回值的旧窗口。明确取消或异常不交接。
            return None if result == QDialog.DialogCode.Rejected else desktop
        finally:
            accepting = False
            self._dialog = None
            self._jobs.cancel()
            dialog.deleteLater()

    def wait_for_close(self) -> bool:
        if not self._closing:
            # 用户主动关窗时，尚未派发的安装请求不能跟随窗口下次 show() 复活。
            self._pending = None
        if self._dialog is not None:
            self._dialog.reject()  # 对话框已经短暂等待过。
            return self._jobs.cancel_and_wait(0)
        return self._jobs.cancel_and_wait()

    def cancel_for_exit(self) -> None:
        self._pending = None
        self._jobs.cancel_for_exit()

    def stop_on_exit(self, deadline: QDeadlineTimer) -> None:
        self._pending = None
        self._jobs.stop_on_exit(deadline)

    def _request_close(self) -> None:
        # 仅本次同步 closeEvent 可以启动安装器，失败后普通退出不得重试。
        try:
            if self._pending is not None and self._available():
                self._closing = True
                self.close_requested.emit()
        finally:
            self._closing = False
            self._pending = None

    @property
    def installing(self) -> bool:
        return self._closing

    def launch_desktop_installer(self) -> bool:
        if not self._closing or self._pending is None:
            return False
        try:
            from mangaproof.update import installer

            installer.launch_package(self._pending)
        except InstallerError as exc:
            log.error("启动更新安装器失败：%s", exc)
            QMessageBox.critical(self._parent, "更新失败", str(exc))
            return False
        except Exception as exc:
            log.exception("启动更新安装器时出现未预期异常")
            QMessageBox.critical(self._parent, "更新失败", f"启动安装器失败：\n{exc}")
            return False
        log.info("安装器已启动，主程序即将退出以完成更新")
        return True
