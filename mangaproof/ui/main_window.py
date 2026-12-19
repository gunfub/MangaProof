# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""主窗口：打开流程、双重导航、快捷键、自动对比、问题、统计、自动保存、返修单。

对应需求：§5～§9、§11～§16、§21～§27、§30～§46、§59、§61、§66。
"""

from __future__ import annotations

import logging
from dataclasses import replace
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QEvent, QTimer, Qt, Slot
from PySide6.QtWidgets import QApplication, QLabel, QMainWindow, QMessageBox

from mangaproof import APP_NAME, __version__
from mangaproof.compare.controller import BG_ONLY, CompareController, hz_to_interval_ms
from mangaproof.config.issue_schemes import IssueSchemeStore
from mangaproof.config.recent import RecentManager
from mangaproof.config.settings import (
    Settings,
    SettingsManager,
    android_ui_scaling,
    effective_ui_scale,
    preload_window_offsets,
)
from mangaproof.config.settings_runtime import SettingsChanges, activate_scheme
from mangaproof.console import schedule_console_visibility
from mangaproof.position_modes import POSITION_FAST
from mangaproof.preload import PreloadCoordinator
from mangaproof.psd.document import PSDDocument
from mangaproof.psd.image_cache import LayerImageCache
from mangaproof.report.controller import ReportController, ReportOptions, ReportRequest
from mangaproof.review import persistence
from mangaproof.review.numbering import NumberingConflict, NumberingPlan
from mangaproof.review.opening import ReadyTask
from mangaproof.review.session import Position, TaskSession
from mangaproof.review.state import TaskState
from mangaproof.ui.about_dialog import AboutDialog
from mangaproof.ui.annotations import AnnotationControls
from mangaproof.ui.dialogs import ReportDialog
from mangaproof.ui.file_panel import FilePanel
from mangaproof.ui.issue_panel import IssuePanel
from mangaproof.ui.layer_panel import LayerPanel
from mangaproof.ui.license_dialog import AppLicenseDialog, LicenseDialog
from mangaproof.ui.nav_pad import NavPad
from mangaproof.ui.navigation import ReviewNavigation
from mangaproof.ui.poprako_flow import PoprakoFlow
from mangaproof.ui.report_jobs import ReportJobs
from mangaproof.ui.review_panels import ReviewPanels
from mangaproof.ui.settings_dialog import SettingsDialog
from mangaproof.ui.shortcuts import ShortcutManager
from mangaproof.ui.statistics_panel import StatisticsPanel
from mangaproof.ui.task_open import TaskOpener
from mangaproof.ui.update_flow import UpdateFlow
from mangaproof.ui.viewer_widget import SOURCE_BG, SOURCE_MERGED, ViewerWidget
from mangaproof.ui.window_commands import CompareAction, RecentMenu, WindowCommands, position_tip
from mangaproof.ui.window_layout import (
    SaveLabel, SettingsBanner, canvas_container, panel_dock, show_preload,
)
from mangaproof.ui.window_shutdown import WindowShutdown
from mangaproof.utils.platform import current_platform

log = logging.getLogger("mangaproof.ui.main_window")

AUTOSAVE_DEBOUNCE_MS = 1500

# 「检查结果」弹窗最多列出的 PSD 数（超出部分汇总成一行）
_NUMBERING_REPORT_FILES = 20

# 首次使用引导（启动时还没有 settings.json）：
# 只把「设置页面」摆到用户面前让他自己过一遍，不预设、不推荐、不代替决策——
# 默认值已经在 config/settings.py 里定好，用户不改也照常工作。
FIRST_RUN_INTRO = (
    "首次使用：左侧是分类，点哪个就只看那一类设置，按自己的习惯调整即可。\n"
    "每一项都有说明文字；全部保持默认也可以，随时可在 设置 →「设置…」里再改。"
)


class MainWindow(QMainWindow):
    def __init__(self, settings_manager: SettingsManager):
        super().__init__()
        self.settings_manager = settings_manager
        self.settings: Settings = settings_manager.settings
        self._platform = current_platform()
        # Qt 缩放只能在启动时确定，后续打开设置页时不能以新的配置或环境代替。
        self._startup_ui_scale = effective_ui_scale() if android_ui_scaling() else None
        # 问题类型方案仓库：与 settings.json 同目录的 issue_schemes/。
        # 构造即刷新：保证两套官方文件存在、加载/恢复/校验全部方案（Q38/Q39/Q40）。
        self.scheme_store = IssueSchemeStore(settings_manager.scheme_dir)
        # 最近打开记录：独立 recent.json（与 settings.json 同目录，见 config/recent.py）
        self.recent_manager = RecentManager(
            settings_manager.recent_path,
            legacy_paths=settings_manager.legacy_recent_paths,
        )

        self._session = TaskSession()
        self._pages = PreloadCoordinator(self._session)
        self._reports = ReportController(self._session)

        self._compare = CompareController(self)
        self._compare.display_changed.connect(self._on_compare_display_changed)
        self._compare.running_changed.connect(self._on_compare_running_changed)
        self._compare.set_interval_ms(hz_to_interval_ms(self.settings.compare_speed_hz))

        self._autosave_timer = QTimer(self)
        self._autosave_timer.setSingleShot(True)
        self._autosave_timer.setInterval(AUTOSAVE_DEBOUNCE_MS)
        self._autosave_timer.timeout.connect(self.save_task)

        self._shortcuts = ShortcutManager(self)
        self._build_ui()
        self._navigation = ReviewNavigation(
            self._session, self._pages, self.settings, self.viewer,
            ReviewPanels(self.file_panel, self.layer_panel, self.issue_panel, self.stats_panel),
        )
        self._poprako = PoprakoFlow(
            self._session, self.settings, self, commit_settings=self._commit_dialog_settings,
        )
        self._poprako.binding_changed.connect(self.save_task)
        self._poprako.message.connect(self.statusBar().showMessage)
        self._updates = UpdateFlow(
            self.settings, self, commit_settings=self._commit_dialog_settings,
            available=lambda: self._shutdown.accepting_jobs,
        )
        self._updates.close_requested.connect(self.close)
        self._build_commands()
        self._navigation.interrupt_compare.connect(self._compare.interrupt)
        self._navigation.check_completion.connect(self._on_all_reviewed)
        self._navigation.message.connect(self.statusBar().showMessage)
        self._navigation.save_requested.connect(self._schedule_save)
        self._navigation.page_changed.connect(self._refresh_enabled_state)
        self._navigation.page_changed.connect(self._refresh_title)
        self._navigation.layer_changed.connect(self._refresh_nav_pad)
        self._navigation.progress_changed.connect(self._update_preload_label)
        self._opener = TaskOpener(
            self._session, self._pages, self.settings, self.centralWidget(),
            preload=lambda: self._navigation.preload if self._shutdown.accepting_jobs else None,
            save_current=lambda: self._save_before_close("重新打开任务"),
            prepare_handoff=lambda candidate: self._shutdown.prepare_handoff(candidate),
        )
        self._opener.starting.connect(self._compare.interrupt)
        self._opener.busy_changed.connect(self.action_open_psd.setDisabled)
        self._opener.busy_changed.connect(self.action_open_folder.setDisabled)
        self._opener.cancelled.connect(lambda: self.statusBar().showMessage("已取消打开", 3000))
        self._opener.ready.connect(self._attach_task)
        self._report_jobs = ReportJobs(
            self._session, self._pages, self.centralWidget(),
            available=lambda: self._shutdown.accepting_jobs,
        )
        self._report_jobs.activity_changed.connect(self._refresh_enabled_state)
        self._report_jobs.ready_for_report.connect(self._start_confirmed_report)
        self._report_jobs.report_finished.connect(self._on_report_finished)
        self._report_jobs.numbering_finished.connect(self._on_numbering_finished)
        self._report_jobs.failed.connect(self._on_report_job_failed)
        self._shutdown = WindowShutdown(
            self, self._session, self._pages, self._navigation, self._opener, self._reports,
            self._report_jobs, self._updates, self._poprako, self._save_before_close,
        )
        self._annotations = AnnotationControls(
            self._session, self.settings, self._shortcuts,
            self.viewer, self.issue_panel, self.action_redraw,
            save_settings=self._save_settings, announced=lambda: self._reports.announced,
        )
        self._annotations.interrupt_compare.connect(self._compare.interrupt)
        self._annotations.review_changed.connect(self._review_changed)
        self._annotations.advance.connect(self._navigation.advance)
        self._annotations.check_completion.connect(self._on_all_reviewed)
        self._annotations.message.connect(self.statusBar().showMessage)
        self._connect_shortcuts()
        self._apply_shortcuts()
        self.save_label.reset()
        self._refresh_enabled_state()
        # 宿主可直接构造工作台，此时没有入口的 finally 兜底。
        QApplication.instance().aboutToQuit.connect(self._on_host_quit)
        # 窗口构造失败时调用方拿不到实例，无法通过 closeEvent 停止线程。
        self._navigation.start_preload()

    @property
    def task(self) -> TaskState | None:
        return self._session.task

    @property
    def position(self) -> Position:
        return self._session.position

    # ================================================================= UI

    def _build_ui(self) -> None:
        self._refresh_title()
        self.resize(1440, 900)
        self.viewer = ViewerWidget()
        self.viewer.set_wheel_mode(self.settings.wheel_mode)
        self.viewer.set_outline_pen_width(self.settings.layer_outline_width)
        self.viewer.set_split_mode(self.settings.compare_form == "split")
        self.settings_banner = SettingsBanner(self.settings_manager)
        self.settings_banner.open_button.clicked.connect(
            lambda: self.open_settings_dialog(intro=FIRST_RUN_INTRO)
        )
        self.setCentralWidget(canvas_container(self.settings_banner, self.viewer))

        self.file_panel = FilePanel()
        self.stats_panel = StatisticsPanel()
        self.left_dock = panel_dock("任务", self.file_panel, self.stats_panel)
        self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, self.left_dock)
        self.layer_panel = LayerPanel()
        self.issue_panel = IssuePanel()
        self.right_dock = panel_dock("图层与问题", self.layer_panel, self.issue_panel)
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.right_dock)

        self.save_label = SaveLabel()
        self.preload_label = QLabel()
        self.warmup_label = QLabel()
        self.zoom_label = QLabel("缩放：100%")
        self.hint_label = QLabel()
        status = self.statusBar()
        status.addPermanentWidget(self.save_label)
        status.addPermanentWidget(self.preload_label)
        status.addPermanentWidget(self.warmup_label)
        status.addPermanentWidget(self.zoom_label)
        status.addWidget(self.hint_label)
        self.viewer.camera_changed.connect(self._on_camera_changed)

        self.nav_pad = None
        if self._platform.android:
            self.nav_pad = NavPad(self.viewer, {
                "prev_file": self.prev_psd, "next_file": self.next_psd,
                "prev_layer": self.prev_layer, "next_layer": self.next_layer,
            })

    def _build_commands(self) -> None:
        commands = self._commands = WindowCommands(self, self._shortcuts)
        self.action_open_psd = commands.file_command("打开 PSD", self.open_psd_dialog, "open_psd")
        self.action_open_folder = commands.file_command(
            "打开文件夹", self.open_folder_dialog, "open_folder",
        )
        self.recent_menu = RecentMenu(self.recent_manager, self)
        self.recent_menu.file_requested.connect(self.open_single)
        self.recent_menu.folder_requested.connect(self.open_folder)
        self.recent_menu.message.connect(self.statusBar().showMessage)
        commands.add_recent(self.recent_menu)
        self.action_close = commands.add_close(self.close_task)
        self.action_save = commands.file_command("保存", self.save_task, "save_task")
        self.action_renumber = commands.add_renumber(self.check_issue_numbers)
        self.action_report = commands.file_command(
            "生成返修单", self.generate_report_dialog, "generate_report",
        )
        commands.file_menu.addSeparator()
        commands.file_menu.addAction("退出").triggered.connect(self.close)

        self.action_redraw = commands.add_redraw()
        self.action_compare = CompareAction(self._compare, self.settings, self._shortcuts, self)
        self.action_compare.toggle_requested.connect(self.toggle_compare)
        commands.toolbar.addAction(self.action_compare)
        self.action_recenter = commands.toolbar.addAction("定位当前图层")
        self.action_recenter.triggered.connect(self.recenter_current_layer)
        self.action_recenter.setToolTip(position_tip(self.settings))
        self.ratio_combo = commands.add_ratio(self.settings.layer_display_ratio)
        self.ratio_combo.currentIndexChanged.connect(self._on_ratio_changed)

        # 同步、关于均不设助记符。检查更新只由用户主动触发。
        sync_menu = self.menuBar().addMenu("监制数据同步")
        self.action_sync_poprako = sync_menu.addAction("同步到 Poprako…")
        self.action_sync_poprako.triggered.connect(self._poprako.open)
        settings_menu = self.menuBar().addMenu("设置(&S)")
        settings_menu.addAction("设置…").triggered.connect(lambda: self.open_settings_dialog())
        about_menu = self.menuBar().addMenu("关于")
        about_menu.addAction("关于 MangaProof").triggered.connect(self._show_about)
        about_menu.addAction("检查更新…").triggered.connect(self._updates.open)
        about_menu.addAction("许可证…").triggered.connect(self._show_app_license)
        about_menu.addAction("第三方许可…").triggered.connect(self._show_licenses)

    def _show_about(self) -> None:
        """「关于 → 关于 MangaProof」：打开关于页（需求：开源地址 / 官网 / 意见与反馈）。

        2026-10-07 由 `QMessageBox.about()` 改为 `AboutDialog`：四条网址需要
        "说明 + 链接 + 复制"的层级，消息框塞不下（长网址还会顶住框宽）。
        更新与两个许可入口**仍在「关于」菜单里**，页面底部只有「关闭」。
        """
        dialog = AboutDialog(self)
        dialog.exec()

    def _show_app_license(self) -> None:
        dialog = AppLicenseDialog(self)
        dialog.exec()

    def _show_licenses(self) -> None:
        dialog = LicenseDialog(self)
        dialog.exec()

    # ================================================================= 快捷键

    def _connect_shortcuts(self) -> None:
        shortcuts = self._shortcuts
        shortcuts.warning.connect(self.statusBar().showMessage)
        shortcuts.activated("prev_psd").connect(self.prev_psd)
        shortcuts.activated("next_psd").connect(self.next_psd)
        shortcuts.activated("prev_layer").connect(self.prev_layer)
        shortcuts.activated("next_layer").connect(self.next_layer)
        shortcuts.activated("toggle_compare").connect(self.toggle_compare)

    def _apply_shortcuts(self) -> None:
        types = activate_scheme(self.settings, self.scheme_store)
        self._shortcuts.apply(self.settings, types)
        self._commands.refresh_hints(
            self.viewer, self.hint_label, split=self.settings.compare_form == "split",
        )
        self.action_compare.refresh()
        self._annotations.refresh_shortcuts()

    # ================================================================= 打开任务（需求 §5～§7）

    def open_psd_dialog(self) -> None:
        self._opener.open("single")

    def open_folder_dialog(self) -> None:
        self._opener.open("folder")

    def open_single(self, path: Path) -> None:
        self._opener.open("single", path)

    def open_folder(self, folder: Path) -> None:
        self._opener.open("folder", folder)

    def _attach_task(self, result: ReadyTask[PSDDocument], cache: LayerImageCache) -> None:
        """绑定成功载入的任务。缓存与图层索引的生命周期分开管理。"""
        if self.task is not None and not self._detach_task():
            return
        task = result.task
        self._session.bind(
            task, result.base_dir, result.layer_ids_by_file, result.layer_names_by_file,
        )
        self._pages.bind(result.docs, cache, preload_window_offsets())
        self._reports.reset_for_task()

        self._navigation.show_initial()
        if self.task is not task:
            return
        self.recent_manager.add(result.request.path)
        self.recent_menu.refresh()
        log.info("任务已加载：%s（%s）", task.task_name, task.task_type)

    # ================================================================= 关闭任务

    def _save_before_close(self, action: str) -> bool:
        """先写入防抖期内的进度。失败时保留工作现场，允许编辑和重试。"""
        if self.task is None:
            return True
        self._autosave_timer.stop()
        if self.save_task():
            return True
        QMessageBox.warning(
            self,
            action,
            f"任务保存失败，已取消{action}以免丢失监制进度。\n"
            "请检查进度文件路径、磁盘空间和文件权限后重试。\n\n"
            f"原因：{self._session.save_error}",
        )
        return False

    def close_task(self) -> None:
        """关闭当前任务（文件夹 / 单个 PSD），回到「未打开」状态。

        Ctrl+W /「文件 → 关闭当前任务」。任务文件**不会被删除**：状态、红框、
        批注都留在磁盘上，下次打开同一文件夹或从「最近打开」回来即可继续。

        - 先落盘再关闭：自动保存有 1.5s 防抖，标完最后一项立刻关闭会丢掉改动，
          所以这里同步保存一次；保存失败则中止关闭并说明原因（磁盘满 / 只读 /
          权限），保留现场让用户处理，不静默丢进度；
        - 停掉自动对比与拖框标注、作废预加载队列、释放文档与图层像素缓存，
          长时间开着多个任务不会积累内存。
        """
        if self.task is None or not self._shutdown.prepare_task_close():
            return
        name = self.task.task_name
        if not self._detach_task():
            return
        self._refresh_enabled_state()
        self._refresh_title()
        self.viewer.setFocus()
        self.statusBar().showMessage("已关闭当前任务", 3000)
        log.info("任务已关闭：%s", name)

    def _detach_task(self, *, restart: bool = True) -> bool:
        """关闭任务或确认替换后，清空原任务的交互状态、资源和画布。"""
        # 对比按钮取消勾选、画布复位也会同步通知宿主，继续屏蔽新工作直到旧任务释放。
        with self._shutdown.suspend_jobs():
            self._compare.interrupt()
            self.viewer.cancel_pending()
            if self._shutdown.disposed:
                return False
            self._shutdown.release_task()
            if self._shutdown.disposed:  # 清空面板会同步发出按钮禁用事件。
                return False
            if restart:
                self._navigation.start_preload()
            self._on_camera_changed()
            self._update_preload_label()
            self.save_label.reset()
        return not self._shutdown.disposed

    @property
    def current_doc(self) -> Optional[PSDDocument]:
        return self._pages.current

    # ================================================================= 导航（需求 §11～§13）

    def prev_psd(self) -> None:
        self._navigation.step_file(-1)

    def next_psd(self) -> None:
        self._navigation.step_file(1)

    def prev_layer(self) -> None:
        self._navigation.step_layer(-1)

    def next_layer(self) -> None:
        self._navigation.step_layer(1)

    def recenter_current_layer(self) -> None:
        self._navigation.recenter()

    def _update_preload_label(self) -> None:
        doc = self.current_doc
        show_preload(
            self.preload_label, self.warmup_label, self._pages.progress,
            fast=self.settings.position_mode == POSITION_FAST,
            background_failed=doc is not None and bool(doc.bg_error),
        )

    # ================================================================= 监制操作（需求 §14～§16）

    def mark_pass(self) -> None:
        self._annotations.mark_pass()

    def mark_fail(self) -> None:
        self._annotations.mark_fail()

    def toggle_redraw_mode(self) -> None:
        self._annotations.toggle_redraw()

    def auto_box_current_layer(self) -> None:
        self._annotations.auto_box()

    def cancel_operation(self) -> None:
        self._annotations.cancel()

    def _review_changed(self) -> None:
        """一次监制或问题变更只安排一次防抖保存。"""
        self._reports.review_changed()
        self._navigation.refresh_panels()
        self._schedule_save()

    def _on_all_reviewed(self) -> None:
        if not self._shutdown.accepting_jobs:
            return
        request = self._reports.prepare(self.settings, completed=True)
        if request is None:
            return
        self.issue_panel.set_hint("")
        if request.show_notice:
            QMessageBox.information(
                self, "监制完成", f"所有图层已经检查。\n\n任务：{request.task.task_name}",
            )
        if request.generate:
            self._generate_report(request)

    # ================================================================= 自动对比（需求 §21～§26）

    def toggle_compare(self) -> None:
        # 左右并排是**显示模式**而不是对比开关：Space 静默无效（A3/F6）。
        # 切回闪切请到设置页改「对比形式」，模式会写入配置。
        if self.settings.compare_form == "split":
            return
        doc = self.current_doc
        if doc is None:
            return
        if self._compare.is_running:
            self._compare.stop()
            return
        # 完成读取与显示图转换后再启动闪切，绘制事件不重试失败的分配。
        if not self.viewer.prepare_background():
            reason = doc.bg_error or "未找到可用背景图层或无法读取"
            self.statusBar().showMessage(f"{reason}，无法对比", 3000)
            return
        if self.settings.compare_mode == "manual":
            # 手动挡：按一下切一次，无运行/停止状态
            self._compare.swap_once()
            return
        self._compare.start()

    def _apply_compare_settings(self) -> None:
        """把设置中的对比形式/模式/速度应用到 Viewer、控制器与工具栏。

        - 无论切到手动挡、切到并排还是离开并排，先停定时器并回 merged；
        - 并排是显示模式：直接改 Viewer，不存在"开/关"瞬态；
        - 工具栏按钮在并排下仅置灰、文案不改（Q1）；底部提示去掉 Space 对比（Q7）。
        """
        self._compare.set_interval_ms(
            hz_to_interval_ms(self.settings.compare_speed_hz)
        )
        self._compare.interrupt()
        self.viewer.set_split_mode(self.settings.compare_form == "split")
        self._refresh_enabled_state()   # 并排下 action_compare 置灰

    def _on_compare_display_changed(self, state: str) -> None:
        # 分屏下两栏各自固定源；控制器的 ORIGINAL/BG_ONLY 不参与绘制
        if self.settings.compare_form == "split":
            return
        self.viewer.set_source(SOURCE_BG if state == BG_ONLY else SOURCE_MERGED)

    def _on_compare_running_changed(self, running: bool) -> None:
        if not running:
            self.viewer.set_source(SOURCE_MERGED)

    # ================================================================= 问题编号检查/重排

    def check_issue_numbers(self) -> None:
        """显式检查，扫描阶段保留原有的防抖保存。"""
        if not self._shutdown.accepting_jobs:
            return
        if self.task is None:
            QMessageBox.information(self, "检查问题编号", "请先打开 PSD 或文件夹。")
            return
        self._report_jobs.check_numbering()

    def _on_numbering_finished(self, plan: NumberingPlan) -> None:
        try:
            self._reports.apply_numbering(plan)
        except NumberingConflict as exc:
            QMessageBox.warning(self, "检查问题编号", str(exc))
            return
        self._navigation.refresh_panels()
        if self.save_task():  # 只有成功写回后才可取消先前的防抖保存。
            self._autosave_timer.stop()
        QMessageBox.information(self, "检查结果", self._numbering_report(plan))

    def _numbering_report(self, plan: NumberingPlan) -> str:
        """「检查结果」弹窗正文：编号修正 + 未通过标记撤销（正文顶格，不缩进）。"""
        lines = [f"问题总数：{plan.total}"]
        if plan.fixed:
            lines.append(f"修正编号：{plan.fixed}")
        else:
            lines.append("编号已连续，无需调整")
        if plan.orphans:
            lines.append(
                f"归属不明：{plan.orphans}（所属 PSD / 图层已不存在，已排在最后）"
            )
        lines.append("=================")
        if plan.reset:
            lines.append(f"撤销“未通过图层”标记：{plan.reset}")
            lines.append("撤销涉及文件：")
            files = plan.reset_files
            lines.extend(files[:_NUMBERING_REPORT_FILES])
            if len(files) > _NUMBERING_REPORT_FILES:
                lines.append(f"…等{len(files)}个PSD")
            lines.append(
                "未注明问题的图层，其“未通过”标记已被撤销，请重新监制"
            )
        else:
            lines.append("未发现需要撤销标记的图层")
        return "\n".join(lines)

    # ================================================================= 保存（需求 §8～§9）

    def progress_file_path(self) -> Optional[Path]:
        return self._session.progress_path

    def _schedule_save(self) -> None:
        self.save_label.pending()
        self._autosave_timer.start()

    def save_task(self) -> bool:
        """无任务时直接成功。有任务时只有进度文件写入成功才允许关闭。"""
        if self.task is None:
            return True
        if not self._session.save(persistence.save_task):
            self.save_label.failed(self._session.save_error)
            return False
        self.save_label.saved()
        return True

    # ================================================================= 返修单（需求 §45～§54）

    def generate_report_dialog(self) -> None:
        """手动生成入口（工具栏 / Ctrl+R）。"""
        if self._manual_report_blocked():
            return
        request = self._reports.prepare(self.settings)
        if request is None:
            QMessageBox.information(self, "生成返修单", "请先打开 PSD 或文件夹。")
            return
        self.save_task()
        self._generate_report(request)

    def _manual_report_blocked(self) -> bool:
        """Ctrl+R 独立于工具栏动作，后台忙时仍给出提示。"""
        if not self._shutdown.accepting_jobs:
            return True
        if not self._report_jobs.busy:
            return False
        message = "问题编号检查尚未结束，请稍后再生成返修单。" if self._report_jobs.numbering else "正在生成返修单…"
        self.statusBar().showMessage(message, 3000)
        return True

    def _generate_report(self, request: ReportRequest) -> None:
        """手动与完成监制后自动生成共用选项窗口。"""
        if not self._shutdown.accepting_jobs or self.task is not request.task:
            return
        options = request.options
        if request.show_options:
            dialog = ReportDialog(
                options.name, request.task.task_name, request.incomplete, self,
                image_format=options.image_format, jpeg_quality=options.jpeg_quality,
                hide_clean_files=options.hide_clean_files, completed=request.completed,
            )
            if (
                dialog.exec() != ReportDialog.DialogCode.Accepted
                or not self._shutdown.accepting_jobs or self.task is not request.task
            ):
                self._reports.discard_completion(request)
                return
            options = ReportOptions(
                dialog.report_name(), dialog.image_format(), dialog.jpeg_quality(),
                dialog.hide_clean_files(),
            )
            draft = options.settings_draft(self.settings)
            if draft is not None:
                self._save_settings(draft, warning="所选生成选项只用于本次返修单。")
        if request.completed:
            if not self._reports.confirm_completion(request, options):
                return
            if self._report_jobs.busy:
                self.statusBar().showMessage("当前操作结束后，将重新核对并生成返修单。", 5000)
            else:
                self._start_confirmed_report()
        elif not self._manual_report_blocked():  # 选项或设置告警的模态窗口可能处理了新的命令。
            self._report_jobs.generate(replace(request, options=options))

    def _start_confirmed_report(self) -> None:
        if request := self._reports.take_completion():
            self._report_jobs.generate(request)

    def _on_report_job_failed(self, title: str, message: str) -> None:
        QMessageBox.critical(
            self, title, f"{title}失败：\n{message}\n\n详情见 logs/mangaproof.log。",
        )

    def _on_report_finished(self, path: Path | None) -> None:
        if path is None:
            message = "已取消上一份返修单，正在生成新返修单…" if self._report_jobs.reporting else "已取消生成返修单"
            self.statusBar().showMessage(message, 3000)
            return
        # 报告按需重开的文档对象及时回收，避免驻留
        self._navigation.preload.trim()
        QMessageBox.information(self, "生成返修单", f"已生成：\n{path}")
        log.info("返修单已生成：%s", path)

    # ================================================================= 首次使用引导

    def maybe_prompt_first_run_settings(self) -> None:
        """首次使用：把设置页面直接打开，让用户自己过一遍（不代替他做决定）。

        只在「启动时既没有 settings.json 也没有 recent.json」时触发——从没配置过、
        也从没打开过任务（老用户升级至少会有其一，不会被打扰）。只展示设置项，
        不预设、不推荐、不写文件；用户点「取消」就什么都不做，默认值照常生效。
        """
        if not self.settings_manager.is_first_use:
            return
        log.info("首次使用：打开设置页面，由用户自行决定是否调整")
        self.open_settings_dialog(intro=FIRST_RUN_INTRO)

    def _save_settings(self, draft: Settings | None = None, *, warning: str = "") -> bool:
        """成功后刷新首次使用提醒。快捷操作失败只提示状态栏，避免反复打断。"""
        saved = (
            self.settings_manager.save() if draft is None else self.settings_manager.save(draft)
        )
        if saved:
            self.settings_banner.refresh()
            return True
        reason = self.settings_manager.last_save_error
        if warning:
            QMessageBox.warning(
                QApplication.activeModalWidget() or self, "设置保存失败",
                f"{warning}\n\n{reason}",
            )
        else:
            self.statusBar().showMessage(f"设置保存失败，已保留原设置。{reason}", 8000)
        return False

    def _commit_dialog_settings(
        self, draft: Settings, *, warning: str = "设置未写入，请处理后重试。",
    ) -> bool:
        return self._save_settings(draft, warning=warning)

    # ================================================================= 设置

    def open_settings_dialog(self, intro: str = "") -> None:
        previous = replace(self.settings)
        dialog = SettingsDialog(
            self.settings,
            self.scheme_store,
            self,
            intro=intro,
            commit_settings=self._commit_dialog_settings,
        )
        try:
            accepted = dialog.exec() == SettingsDialog.DialogCode.Accepted
        finally:
            dialog.deleteLater()

        # 方案文件的编辑、改名独立提交，取消主设置也要读回（Q13/Q29）。
        self.scheme_store.refresh()
        self._apply_shortcuts()
        if not accepted:
            return

        changes = SettingsChanges.between(
            previous, self.settings, startup_ui_scale=self._startup_ui_scale,
        )
        self._apply_compare_settings()
        self.ratio_combo.select(self.settings.layer_display_ratio)
        self.action_recenter.setToolTip(position_tip(self.settings))
        self._update_preload_label()
        self._navigation.apply_settings(changes)

        if changes.entered_split:
            self.statusBar().showMessage("左原图 / 右成品图", 3000)
        if previous.auto_locate != self.settings.auto_locate:
            log.info("自动定位与缩放：%s", "开" if self.settings.auto_locate else "关")
        if changes.console_changed:
            schedule_console_visibility(self.settings.hide_console, facts=self._platform)
        if changes.restart_scale is not None:
            self._notify_ui_scale_restart_needed(*changes.restart_scale)

    def _notify_ui_scale_restart_needed(self, current: float, selected: float) -> None:
        QMessageBox.information(
            self,
            "界面缩放",
            "界面缩放已保存。\n\n"
            f"当前显示仍为 {int(round(current * 100))}%，"
            f"新设置的 {int(round(selected * 100))}% 需要"
            "**重启应用**后完全生效。",
        )

    def _on_ratio_changed(self, index: int) -> None:
        ratio = float(self.ratio_combo.itemData(index))
        if abs(ratio - self.settings.layer_display_ratio) < 1e-6:
            return
        if not self._save_settings(replace(self.settings, layer_display_ratio=ratio)):
            self.ratio_combo.select(self.settings.layer_display_ratio)
            return
        self._navigation.ratio_changed()

    # ================================================================= 面板刷新

    def _refresh_enabled_state(self) -> None:
        has_task = self.task is not None
        self.action_close.setEnabled(has_task)
        self.action_save.setEnabled(has_task)
        self.action_renumber.setEnabled(has_task and not self._report_jobs.numbering)
        self.action_report.setEnabled(has_task and not self._report_jobs.busy)
        self.action_redraw.setEnabled(has_task)
        # 并排是独立显示模式：闪切按钮仅置灰，文案不改（Q1）
        self.action_compare.setEnabled(
            has_task and self.settings.compare_form != "split"
        )
        self.action_recenter.setEnabled(has_task)
        self.ratio_combo.setEnabled(has_task)
        self._refresh_nav_pad()

    def _refresh_nav_pad(self) -> None:
        if self.nav_pad is not None:
            self.nav_pad.refresh(self._session)

    def _refresh_title(self) -> None:
        if self.task is None:
            self.setWindowTitle(f"{APP_NAME} v{__version__}")
            return
        self.setWindowTitle(
            f"{APP_NAME} v{__version__} — {self.task.task_name} — {self.position.file}"
        )

    def _on_camera_changed(self) -> None:
        self.zoom_label.setText(f"缩放：{self.viewer.camera.zoom * 100:.0f}%")

    # ================================================================= 生命周期

    def showEvent(self, event) -> None:
        # QWidget.close() 后宿主仍可再次 show()，新任务只能使用新线程。
        if self._shutdown.closed and not self._shutdown.disposed:
            self._navigation.start_preload()
            self._refresh_enabled_state()
            self._refresh_title()
        super().showEvent(event)

    @Slot()
    def _on_host_quit(self) -> None:
        # 此信号可能在模态对话框的 exec() 内同步发出。等 Qt 退回外层循环再删除窗口。
        if not self._shutdown.disposed and not self._shutdown.closed:
            self._dispose()

    def dispose(self) -> None:
        """宿主收回工作台。线程超时脱离窗口后也不能再次访问已删除的 Qt 对象。"""
        if self._shutdown.disposed:
            return
        try:
            self._dispose()
        finally:
            # 启动中断时可能从未进入事件循环。只派发本窗口的删除事件。
            QApplication.sendPostedEvents(self, QEvent.Type.DeferredDelete)

    def _dispose(self) -> None:
        try:
            self._shutdown.stop_on_exit(self._save_on_exit)
        finally:
            self.hide()
            self.deleteLater()

    def _save_on_exit(self) -> bool:
        # 先封闭操作入口，再发送可能重入的对比状态信号。
        self._autosave_timer.stop()
        self._compare.interrupt()
        return self.save_task()

    def closeEvent(self, event) -> None:
        if not self._shutdown.closed:
            if not self._shutdown.prepare_exit(self._save_settings):
                event.ignore()
                return
            self._detach_task(restart=False)
        super().closeEvent(event)
