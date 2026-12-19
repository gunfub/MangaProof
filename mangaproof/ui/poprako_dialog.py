# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""组装 Poprako 同步工作区，连接各页操作与当前窗口的账号、请求和任务绑定。"""

from __future__ import annotations

import logging
from collections.abc import Callable
from functools import partial
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import QDialog, QHBoxLayout, QStackedWidget, QVBoxLayout, QWidget

from mangaproof import APP_NAME
from mangaproof.config.settings import Settings
from mangaproof.poprako.account import PoprakoAccount, SaveStatus, VerifiedLogin, login, verify
from mangaproof.poprako.client import PoprakoClient, create_client
from mangaproof.poprako.last_choice import LastChoiceStore
from mangaproof.poprako.models import ROLE_REVIEWER, User
from mangaproof.poprako.operation import check_operation
from mangaproof.poprako.sync import PoprakoSyncController
from mangaproof.poprako.upload import UploadResult
from mangaproof.review.state import TaskState
from mangaproof.ui.poprako_account import AccountPage, ProxyPage
from mangaproof.ui.poprako_jobs import PoprakoJobs
from mangaproof.ui.poprako_mapping import MappingPage
from mangaproof.ui.poprako_navigation import NO_TASK, WORKFLOW_KEYS, SyncSidebar, SyncStatus
from mangaproof.ui.poprako_page import GUTTER, PAGES, SyncPage, action
from mangaproof.ui.poprako_target import TargetPage
from mangaproof.ui.poprako_upload import UploadPage
from mangaproof.ui.poprako_worker import CallWorker, ComicsLoadWorker, ProxyProbeWorker, UploadWorker
from mangaproof.utils.task_naming import task_display_name

log = logging.getLogger(__name__)

DEFAULT_DIALOG_SIZE = (1088, 680)
MINIMUM_DIALOG_SIZE = (864, 540)
BOTTOM_MARGIN = 16
UPLOAD_PENDING = "该章节仍在上传，请稍后重新加载章节信息"


def _read_chapter(client: PoprakoClient, chapter_id: str) -> tuple:
    """后台函数只捕获连接和请求参数，关窗后不依赖任何控件。"""
    parts = []
    for read in (client.chapter, client.page_artworks, client.issues, client.chapter_assignments):
        check_operation()
        parts.append(read(chapter_id))
    return tuple(parts)


class PoprakoSyncDialog(QDialog):
    binding_changed = Signal()
    settings_committed = Signal()

    def __init__(
        self,
        task: TaskState | None,
        base_dir: Path | None,
        settings: Settings,
        *,
        client_factory: Callable[[str, str], PoprakoClient] | None = None,
        last_store: LastChoiceStore | None = None,
        parent: QWidget | None = None,
        commit_settings: Callable[[Settings], bool] | None = None,
        jobs: PoprakoJobs | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle(f"{APP_NAME} 监制数据同步")
        self.setModal(True)
        self.resize(*DEFAULT_DIALOG_SIZE)
        self.setMinimumSize(*MINIMUM_DIALOG_SIZE)
        self._task = task
        self._commit_settings = commit_settings
        self._startup_done = False
        self._finalized = False
        self._closing = False

        requests = None
        try:
            base_dir = Path(base_dir) if base_dir is not None else None
            self._sync = PoprakoSyncController(
                task, base_dir, preserve_unmapped=settings.poprako.preserve_unmapped,
            )
            log.info(
                "监制数据同步：开始构造对话框（任务=%s，文件 %d 个）",
                self._sync.state.task_open, len(self._sync.files),
            )
            jobs = jobs or PoprakoJobs.for_application()
            self._account = PoprakoAccount(settings, client_factory or create_client, jobs.login_session)
            requests = self._requests = jobs.open(self, self._account)
            self._build_ui(base_dir, last_store or LastChoiceStore())
            self._connect_pages()
            self._requests.login_expired.connect(self._on_login_expired)
            jobs.uploads_changed.connect(self._refresh_gates)
            self._sidebar.show_account()
            self._show_connection()
            self._render_chapter()
        except Exception:
            # 父窗口在 super().__init__ 后就已经持有此对象，调用方拿不到失败的实例。
            self.deleteLater()
            if requests is not None:
                requests.close()
            raise
        log.info("监制数据同步：对话框构造完成")

    def _build_ui(self, base_dir: Path | None, last_store: LastChoiceStore) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(GUTTER, GUTTER, GUTTER, BOTTOM_MARGIN)
        root.setSpacing(BOTTOM_MARGIN)
        body = QHBoxLayout()
        body.setSpacing(GUTTER)
        self._sidebar = SyncSidebar(self._sync.state.task_open)
        body.addWidget(self._sidebar)
        self.stack = QStackedWidget()
        body.addWidget(self.stack, 1)
        root.addLayout(body, 1)

        task = self._task
        title = ""
        if task is not None and base_dir is not None:
            psd_name = task.files[0].file_name if task.files else ""
            title = task_display_name(task.task_type, base_dir, psd_name)
        height = self._sidebar.row_height
        draft = self._account.draft
        self._login = AccountPage(height, self._account)
        self._proxy = ProxyPage(height, draft.proxy)
        self._target = TargetPage(
            height, self._sync, rank=draft.rank_comics, task_title=title, last_store=last_store,
        )
        self._mapping = MappingPage(height, self._sync, base_dir)
        self._upload = UploadPage(
            height, draft.preserve_unmapped, base_dir=base_dir, task_name=task.task_name if task else "",
        )
        self._status = SyncStatus(self._sync)
        self._pages: dict[str, SyncPage] = {
            page.key: page for page in (self._login, self._proxy, self._target, self._mapping, self._upload)
        }
        for key in PAGES:
            page = self._pages[key]
            self.stack.addWidget(page)
            page.notice.connect(self._status.notify)
            if key in WORKFLOW_KEYS and not self._sync.state.task_open:
                page.setEnabled(False)
                page.setToolTip(NO_TASK)
        root.addLayout(self._bottom_bar())

    def _bottom_bar(self) -> QHBoxLayout:
        bottom = QHBoxLayout()
        bottom.setSpacing(GUTTER)
        bottom.addWidget(self._status, 3)
        bottom.addWidget(self._mapping.summary, 2, Qt.AlignmentFlag.AlignBottom)
        self._discard_btn = action("放弃设置并关闭", self._discard_settings)
        self._discard_btn.setToolTip("保留原登录状态和设置，任务绑定仍会保存")
        self._discard_btn.hide()
        self._close_btn = action("关闭", self.reject)
        for button in (self._discard_btn, self._close_btn):
            bottom.addWidget(button, 0, Qt.AlignmentFlag.AlignVCenter)
        return bottom

    def _connect_pages(self) -> None:
        self._sidebar.selected.connect(self._show_page)
        self._login.login_requested.connect(self._begin_login)
        self._login.logout_requested.connect(self._logout)
        self._proxy.test_requested.connect(self._probe)
        self._proxy.save_requested.connect(self._save_proxy)
        self._target.worksets_requested.connect(self._load_worksets)
        self._target.comics_requested.connect(self._load_comics)
        self._target.chapters_requested.connect(self._load_chapters)
        self._target.load_requested.connect(self._load_chapter)
        self._target.join_requested.connect(self._join_reviewer)
        self._target.ranking_changed.connect(self._save_ranking)
        self._target.chapter_changed.connect(self._render_chapter)
        self._mapping.mapping_changed.connect(self._render_preview)
        self._upload.preserve_changed.connect(self._set_preserve)
        self._upload.upload_requested.connect(self._begin_upload)

    def _show_page(self, key: str) -> None:
        self.stack.setCurrentWidget(self._pages[key])
        self._mapping.summary.setVisible(key == "mapping")
        if key == "proxy":
            self._show_connection()
        elif key == "target":
            self._ensure_teams_loaded()
        self._status.refresh()

    def _render_chapter(self, *, reset_progress: bool = True) -> None:
        self._target.show_details()
        self._mapping.show_chapter()
        self._render_preview(reset_progress=reset_progress)

    def _render_preview(self, *, reset_progress: bool = True) -> None:
        self._upload.show_preview(
            self._sync.state, reset_progress=reset_progress and not self._status.busy,
        )
        self._refresh_gates()
        self._status.refresh()

    def _refresh_gates(self) -> None:
        if self._finalized:
            return
        state = self._sync.state
        chapter = state.target.chapter_id
        pending = UPLOAD_PENDING if chapter and self._requests.upload_pending(chapter) else ""
        busy = self._status.busy
        self._login.set_available(idle=not busy, signed_in=state.user is not None)
        self._proxy.set_available(idle=not busy, probing=self._requests.probing)
        self._target.set_available(busy, pending)
        self._mapping.set_available(idle=not busy)
        self._upload.set_available(state, busy, pending)

    def _set_busy(self, text: str | None) -> None:
        if text:
            self._requests.cancel_probe()
        self._status.set_busy(text)
        self._refresh_gates()

    def _run(
        self, text: str, call: Callable, success: Callable,
        on_error: Callable[[], None] | None = None,
    ) -> None:
        """普通请求统一释放忙碌状态，失败时由发起的页面恢复重试入口。"""
        def done(result):
            self._status.set_busy(None)
            success(result)
            self._refresh_gates()

        def failed(message: str):
            if on_error is not None:
                on_error()
            self._set_busy(None)
            self._status.notify(message, "error")

        self._set_busy(text)
        self._requests.start(CallWorker(call), done, failed)

    # 先展示窗口，再做可能触发系统认证的凭据读取和后台校验。

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._startup_done:
            self._startup_done = True
            QTimer.singleShot(0, self, self._startup)

    def _startup(self) -> None:
        if self._finalized or self._status.busy or self._account.pending_login:
            return
        self._sidebar.fit_height()
        if self._account.restore():
            self._run(
                "正在校验登录状态…", partial(verify, self._account.client),
                self._on_verified, partial(self._show_user, None),
            )
        else:
            self._show_user(None)

    def _on_verified(self, user: User) -> None:
        self._account.verified(user)
        self._show_user(user)
        self._ensure_teams_loaded()

    def _show_user(self, user: User | None) -> None:
        was_logged_out = self._sync.state.user is None
        reset = self._sync.set_user(user, server=self._account.draft.base_url)
        if reset:
            self._target.reset_identity()
        self._login.show_user(user)
        if reset or was_logged_out:
            self._render_chapter()
        else:
            self._refresh_gates()
            self._status.refresh()

    def _on_login_expired(self) -> None:
        # 回读失败的 401 也要保留导入阶段的提示和进度。
        message, level = self._status.last_notice or ("登录已失效，请重新登录", "error")
        clear_saved = self._account.expire()
        self._sync.expire_login()
        self._login.show_user(None)
        self._render_chapter(reset_progress=False)
        self._sidebar.show_account()
        if clear_saved and not self._save_platform_settings():
            self._status.notify(f"{message}。令牌清除失败，关闭窗口时将重试。", level)

    def _begin_login(self) -> None:
        if self._status.busy or self._account.saving or self._finalized:
            return
        fields = self._login.login_fields()
        if fields is None:
            return
        server, qid, password = fields
        try:
            client = self._account.begin_login(server)
        except Exception as exc:
            log.warning("Poprako 登录客户端构造失败：%s", type(exc).__name__)
            self._status.notify("无法创建登录连接，请检查服务器地址和代理。", "error")
            return
        self._login.clear_password()
        self._run(
            "正在登录…", partial(login, client, qid, password),
            self._on_login_done, self._account.login_failed,
        )

    def _on_login_done(self, result: VerifiedLogin) -> None:
        self._account.accept_login(result)
        self._show_user(result.user)
        self._show_connection()
        if not self._account.draft.keep_signed_in:
            self._status.notify("登录成功，退出程序时将清除令牌。", "ok")
        elif not self._account.keyring_ok:
            self._status.notify("登录成功。系统凭据库不可用，明文保存令牌前会请你确认。", "warn")
        else:
            self._status.notify("登录成功", "ok")
        self._ensure_teams_loaded()

    def _logout(self) -> None:
        if self._status.busy or self._account.saving or self._finalized:
            return
        self._requests.cancel_probe()
        self._account.logout()
        self._show_user(None)
        self._status.notify("本次已退出登录，关闭窗口时将清除保存的令牌。")

    # 代理、排序和关窗共享同一份设置草稿，失败时保留原连接。

    def _show_connection(self) -> None:
        self._proxy.show_connection(self._account.draft.proxy, getattr(self._account.client, "proxy", ""))

    def _probe(self, value: str, *, saved: bool = False) -> None:
        def finished(ok: bool, message: str, elapsed_ms: int) -> None:
            self._refresh_gates()
            self._proxy.show_probe(ok, message, elapsed_ms, saved=value if saved else None)

        self._status.notify(
            "已保存，正在验证连接（poprako.com）…" if saved else "正在测试连接（poprako.com）…"
        )
        self._requests.probe(ProxyProbeWorker(value), finished)
        self._refresh_gates()

    def _save_platform_settings(self) -> bool:
        result = self._account.save(self._commit_settings, self._login.confirm_plaintext_token)
        self._login.refresh_token_hint()
        if result is SaveStatus.DECLINED:
            self._status.notify("已取消明文保存。原登录状态未更改，可重试或放弃设置。", "warn")
            return False
        if result is SaveStatus.CONFLICT:
            self._status.notify("其他窗口已更改账号设置，请放弃本次设置并重新打开。", "warn")
            return False
        if result is SaveStatus.FAILED:
            self._status.notify("设置保存失败，原登录状态未更改。请重试。", "error")
            return False
        self._discard_btn.hide()
        self._close_btn.setText("关闭")
        self.settings_committed.emit()
        return True

    def _save_proxy(self, value: str) -> None:
        if self._status.busy or self._account.saving or self._finalized:
            return
        old_proxy = self._account.draft.proxy
        self._account.draft.proxy = value
        if not self._save_platform_settings():
            self._account.draft.proxy = old_proxy
            return
        if self._finalized or self._status.busy:
            return
        self._requests.cancel_probe()
        rebuilt = self._account.rebuild()
        self._show_connection()
        self._refresh_gates()
        if not rebuilt:
            self._status.notify("代理设置已保存，但客户端重建失败，请检查代理地址。", "error")
            return
        self._probe(value, saved=True)

    def _save_ranking(self, checked: bool) -> None:
        previous = self._account.draft.rank_comics
        self._account.draft.rank_comics = checked
        if not self._save_platform_settings():
            self._account.draft.rank_comics = previous
            self._target.restore_ranking(previous)
            return
        change = "开启" if checked else "关闭"
        self._status.notify(f"已{change}按匹配度排序（下次选择项目集时生效）")

    # 每级只请求下一层，章节详情由用户明确加载。

    def _ensure_teams_loaded(self) -> None:
        if self.stack.currentWidget() is not self._target or self._status.busy:
            return
        if self._target.needs_teams:
            self._run(
                "正在读取团队…", self._account.client.my_teams,
                self._target.show_teams, self._target.teams_failed,
            )

    def _load_worksets(self, team: str) -> None:
        self._run(
            "正在读取项目集…", partial(self._account.client.worksets, team),
            self._target.show_worksets, self._target.worksets_failed,
        )

    def _load_comics(self, workset: str) -> None:
        client = self._account.client
        if not self._account.draft.rank_comics:
            self._run(
                "正在读取作品…", partial(client.comics, workset),
                self._target.show_comics, self._target.comics_failed,
            )
            return
        self._set_busy("正在读取作品…")
        progress = self._target.start_ranking()

        def done(entries):
            progress.finish()
            self._target.show_ranked(entries)
            self._set_busy(None)

        def failed(message: str):
            progress.finish()
            self._target.comics_failed()
            self._set_busy(None)
            self._status.notify(message, "error")

        self._requests.start(
            ComicsLoadWorker(client, workset, self._target.task_title),
            done, failed, progress=progress.set_phase,
        )

    def _load_chapters(self, comic: str) -> None:
        self._run(
            "正在读取章节…", partial(self._account.client.chapters, comic),
            self._target.show_chapters, self._target.chapters_failed,
        )

    def _load_chapter(self) -> None:
        if self._status.busy:
            return
        if self._requests.upload_pending(self._sync.state.target.chapter_id):
            self._status.notify(UPLOAD_PENDING, "warn")
            return
        target = self._sync.begin_chapter_load()
        if target is not None:
            self._render_chapter()
            self._run(
                "正在加载章节信息…", partial(_read_chapter, self._account.client, target.chapter_id),
                partial(self._target.receive_chapter, target),
            )

    def _join_reviewer(self) -> None:
        state = self._sync.state
        if state.join_blocker(self._status.busy) or state.chapter is None:
            return
        self._run(
            "正在加入监修分工…",
            partial(self._account.client.join_chapter, state.chapter.id, ROLE_REVIEWER),
            self._target.joined,
        )

    def _set_preserve(self, checked: bool) -> None:
        self._sync.set_preserve_unmapped(checked)
        self._account.draft.preserve_unmapped = checked
        self._account.dirty = True
        self._render_preview()

    def _begin_upload(self) -> None:
        request = self._sync.state.prepare_upload(self._status.busy)
        if request is None or self._requests.upload_pending(request.chapter.id):
            return
        if not self._upload.confirm_upload(request):
            return
        if self._finalized or not self._sync.state.accepts(request, self._status.busy):
            return
        self._set_busy("正在上传…")
        self._upload.start_upload()
        self._requests.start(
            UploadWorker(self._account.client, request.chapter.id, request.payload()),
            lambda outcome: self._finish_upload(self._sync.finish_upload(request, outcome)),
            lambda message: self._finish_upload(UploadResult.failure(message, imported=False)),
            partial=lambda message: self._finish_upload(UploadResult.failure(message, imported=True)),
            progress=self._upload.show_progress, upload_chapter=request.chapter.id,
        )

    def _finish_upload(self, result: UploadResult) -> None:
        self._set_busy(None)
        self._upload.show_result(result)

    def _discard_settings(self) -> None:
        if not self._account.saving:
            self._account.dirty = False
            self.reject()

    def _finalize(self) -> bool:
        """先提交设置，失败时保留草稿和可操作的窗口，允许重试或明确放弃。"""
        if self._finalized:
            return True
        if self._account.saving or self._closing:
            return False
        self._closing = True
        self._requests.pause()
        if self._account.dirty and not self._save_platform_settings():
            self._closing = False
            self._requests.resume()
            self._discard_btn.show()
            self._close_btn.setText("重试并关闭")
            return False
        self._finalized = True
        self._target.finish_ranking()
        self.stop_requests()

        binding = self._sync.binding_to_save()
        if self._task is not None and binding is not None:
            binding.write_to(self._task)
            self.binding_changed.emit()
        return True

    def stop_requests(self) -> None:
        """exec 异常退出时也应切断旧窗口回调。"""
        self._requests.close()

    def done(self, result: int) -> None:
        if self._finalize():
            super().done(result)

    def closeEvent(self, event) -> None:
        if self._finalize():
            super().closeEvent(event)
        else:
            event.ignore()
