# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""主窗口：打开流程、双重导航、快捷键、自动对比、问题、统计、自动保存、返修单。

对应需求：§5～§9、§11～§16、§21～§27、§30～§46、§59、§61、§66。
"""

from __future__ import annotations

import logging
import os
from dataclasses import replace
from pathlib import Path
from typing import Literal, Optional

from PySide6.QtCore import QDeadlineTimer, QEvent, QSignalBlocker, QTimer, Qt
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QApplication,
    QDockWidget,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QProgressDialog,
    QPushButton,
    QToolBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from mangaproof import APP_NAME, __version__
from mangaproof.camera.centering import (
    POSITION_FAST,
    auto_box_rect,
    layer_visual_bounds,
    position_bounds,
)
from mangaproof.camera.zoom import resolve_display_ratio
from mangaproof.compare.controller import BG_ONLY, CompareController, hz_to_interval_ms
from mangaproof.config.issue_schemes import IssueSchemeStore
from mangaproof.config.recent import RecentManager
from mangaproof.config.settings import (
    DISPLAY_RATIOS,
    Settings,
    SettingsManager,
    android_ui_scaling,
    effective_memory_policy,
    effective_ui_scale,
    first_run_banner,
    preload_window_offsets,
)
from mangaproof.config.settings_runtime import SettingsChanges, activate_scheme
from mangaproof.console import schedule_console_visibility
from mangaproof.preload import OpenRequest, PreloadCoordinator, layer_ready
from mangaproof.psd.document import PSDDocument
from mangaproof.psd.image_cache import LayerImageCache
from mangaproof.psd.loader import NoCompositeError
from mangaproof.report.controller import ReportController, ReportOptions, ReportRequest
from mangaproof.review import persistence
from mangaproof.review.numbering import NumberingPlan
from mangaproof.review.panels import project_panels, project_selection
from mangaproof.review.persistence import backup_progress_file
from mangaproof.review.recovery import ACTION_IGNORE_DIFFERENCES
from mangaproof.review.session import LoadRequest, Position, TaskSession
from mangaproof.review.state import FAILED, PASSED, TaskState
from mangaproof.storage import picker
from mangaproof.ui.about_dialog import AboutDialog
from mangaproof.ui.dialogs import IssueDialog, ReportDialog
from mangaproof.ui.file_panel import FilePanel
from mangaproof.ui.issue_panel import IssuePanel
from mangaproof.ui.layer_panel import LayerPanel
from mangaproof.ui.nav_pad import NavPad
from mangaproof.ui.license_dialog import AppLicenseDialog, LicenseDialog
from mangaproof.ui.recovery_dialog import FAILURE_KIND_LABELS, MismatchRecoveryDialog
from mangaproof.ui.preloader import PreloadDriver
from mangaproof.ui.report_jobs import ReportJobs
from mangaproof.ui.review_panels import ReviewPanels
from mangaproof.ui.settings_dialog import SettingsDialog
from mangaproof.ui.shortcuts import ShortcutManager
from mangaproof.ui.statistics_panel import StatisticsPanel
from mangaproof.ui.update_dialog import UpdateDialog
from mangaproof.ui.poprako_jobs import PoprakoJobs
from mangaproof.ui.update_jobs import UpdateJobs
from mangaproof.ui.task_loader import (
    KIND_CANCELLED,
    KIND_MISMATCH,
    KIND_NO_FILES,
    KIND_TASK_FILE_ERROR,
    TaskRecoveryWorker,
    TaskLoadResult,
    TaskLoadWorker,
)
from mangaproof.ui.theme import COLOR_BG_WIDGET, COLOR_BORDER, COLOR_TEXT
from mangaproof.ui.viewer_widget import SOURCE_BG, SOURCE_MERGED, ViewerWidget
from mangaproof.update.models import DownloadedPackage
from mangaproof.utils.platform import current_platform, is_android_strict
from mangaproof.ui.widgets import NoWheelComboBox
from mangaproof.ui.worker_handle import WorkerHandle

log = logging.getLogger("mangaproof.ui.main_window")

AUTOSAVE_DEBOUNCE_MS = 1500

# 「检查结果」弹窗最多列出的 PSD 数（超出部分汇总成一行）
_NUMBERING_REPORT_FILES = 20

_REBIND_WARNING = (
    "⚠ 重要提醒\n\n"
    "MangaProof 将尝试把当前选择的文件/文件夹重新绑定到已有监制记录。\n"
    "如果选择了错误的 PSD 或错误的文件夹，已有的通过/未通过状态、"
    "红框与批注可能对应到错误内容。\n"
    "程序会先进行文件身份验证，验证失败时不会自动恢复任务。"
)

# 首次使用引导（启动时还没有 settings.json）：
# 只把「设置页面」摆到用户面前让他自己过一遍，不预设、不推荐、不代替决策——
# 默认值已经在 config/settings.py 里定好，用户不改也照常工作。
FIRST_RUN_INTRO = (
    "首次使用：左侧是分类，点哪个就只看那一类设置，按自己的习惯调整即可。\n"
    "每一项都有说明文字；全部保持默认也可以，随时可在 设置 →「设置…」里再改。"
)
# 提醒条文案按平台给（config/settings.py 的 first_run_banner）：Android 上
# 内存策略锁定为激进、不可调，文案里不提它，免得指向一个改不了的设置项。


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
        self._warned_no_composite: set = set()

        # 加载与恢复共用入口；各操作在实际退出前始终由窗口持有。
        self._loading: WorkerHandle | None = None
        self._asking_load_question = False

        # 仅在桌面更新请求的这一次 close() 中有效。
        self._update_on_close: DownloadedPackage | None = None
        self._update_jobs = UpdateJobs()
        self._poprako_jobs = PoprakoJobs.for_application()
        self._poprako_jobs.upload_interrupted.connect(self._notify_interrupted_upload)
        self._update_dialog: UpdateDialog | None = None

        self._preload: PreloadDriver | None = None
        self._open_dialog = None
        self._deferred_position: Position | None = None

        self._compare = CompareController(self)
        self._compare.display_changed.connect(self._on_compare_display_changed)
        self._compare.running_changed.connect(self._on_compare_running_changed)
        self._compare.set_interval_ms(hz_to_interval_ms(self.settings.compare_speed_hz))
        self._applying_compare_ui = False   # 程序内部改按钮状态时抑制 toggled 处理

        self._autosave_timer = QTimer(self)
        self._autosave_timer.setSingleShot(True)
        self._autosave_timer.setInterval(AUTOSAVE_DEBOUNCE_MS)
        self._autosave_timer.timeout.connect(self.save_task)

        # 首次使用提醒条是否被本次会话手动关闭（不落盘：下次启动仍会提示）
        self._settings_banner_dismissed = False
        # Android 专有浮动方向键：仅 Android 上创建，桌面恒为 None
        self.nav_pad: Optional[NavPad] = None

        self._build_ui()
        self._panels = ReviewPanels(
            self.file_panel, self.layer_panel, self.issue_panel, self.stats_panel,
        )
        self._panels.clear()
        self._report_jobs = ReportJobs(self._session, self._pages, self.centralWidget())
        self._report_jobs.activity_changed.connect(self._refresh_enabled_state)
        self._report_jobs.ready_for_report.connect(self._start_confirmed_report)
        self._report_jobs.report_finished.connect(self._on_report_finished)
        self._report_jobs.numbering_finished.connect(self._on_numbering_finished)
        self._report_jobs.failed.connect(self._on_report_job_failed)
        self._build_menus()
        self._shortcuts = ShortcutManager(self)
        self._connect_shortcuts()
        self._apply_shortcuts()
        self._update_save_label(initial=True)
        self._refresh_enabled_state()
        self._refresh_settings_banner()   # 首次使用（无配置文件）才显示提醒条
        self._setup_nav_pad()         # Android 专有：画布右下角的方向键
        # 窗口构造失败时调用方拿不到实例，无法通过 closeEvent 停止线程。
        self._preload = self._start_preloader()

    @property
    def task(self) -> TaskState | None:
        return self._session.task

    @property
    def position(self) -> Position:
        return self._session.position

    # ================================================================= UI

    def _build_ui(self) -> None:
        self.setWindowTitle(f"{APP_NAME} v{__version__}")
        self.resize(1440, 900)

        # ---- 中央 Viewer ----
        self.viewer = ViewerWidget()
        self.viewer.set_wheel_mode(self.settings.wheel_mode)
        # 蓝框线宽来自设置（应用级默认 3px，Viewer 自身默认 1px）
        self.viewer.set_outline_pen_width(self.settings.layer_outline_width)
        # 对比形式是持久化的显示模式（不是开关）：启动时就按配置进分屏/单栏
        self.viewer.set_split_mode(self.settings.compare_form == "split")
        self.viewer.rect_drawn.connect(self._on_rect_drawn)
        self.viewer.issue_drawn.connect(self._on_issue_drawn)
        self.viewer.camera_changed.connect(self._on_camera_changed)
        self.viewer.pending_changed.connect(self._on_pending_changed)

        # 首次使用提醒条（仅在没有配置文件时出现）+ 画布一起放进中央控件
        central = QWidget()
        central_layout = QVBoxLayout(central)
        central_layout.setContentsMargins(0, 0, 0, 0)
        central_layout.setSpacing(0)
        central_layout.addWidget(self._build_settings_banner())
        central_layout.addWidget(self.viewer, 1)
        self.setCentralWidget(central)

        # ---- 左侧：文件列表 + 统计 ----
        self.file_panel = FilePanel()
        self.file_panel.file_activated.connect(self._on_file_activated)
        self.stats_panel = StatisticsPanel()
        self.stats_panel.layer_chip_clicked.connect(self._request_layer_switch)
        left_container = QWidget()
        left_layout = QVBoxLayout(left_container)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.addWidget(self.file_panel, 2)
        left_layout.addWidget(self.stats_panel, 3)
        self.left_dock = QDockWidget("任务", self)
        self.left_dock.setWidget(left_container)
        self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, self.left_dock)

        # ---- 右侧：图层列表 + 问题 ----
        self.layer_panel = LayerPanel()
        self.layer_panel.layer_activated.connect(self._request_layer_switch)
        self.issue_panel = IssuePanel()
        self.issue_panel.status_change_requested.connect(self._on_status_change_requested)
        self.issue_panel.add_issue_requested.connect(self._on_add_issue_requested)
        self.issue_panel.continuous_toggled.connect(self._on_continuous_toggled)
        self.issue_panel.auto_box_requested.connect(self.auto_box_current_layer)
        self.issue_panel.custom_comment_requested.connect(self._on_custom_comment)
        self.issue_panel.edit_issue_requested.connect(self._on_edit_issue)
        self.issue_panel.delete_issue_requested.connect(self._on_delete_issue)
        self.issue_panel.set_continuous(self.settings.continuous_annotation)
        right_container = QWidget()
        right_layout = QVBoxLayout(right_container)
        right_layout.setContentsMargins(0, 0, 0, 0)
        # 拉伸比与左侧 file_panel:stats_panel（2:3）一致：
        # 图层列表竖向占用与左侧 PSD 文件选择对齐
        right_layout.addWidget(self.layer_panel, 2)
        right_layout.addWidget(self.issue_panel, 3)
        self.right_dock = QDockWidget("图层与问题", self)
        self.right_dock.setWidget(right_container)
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.right_dock)

        # ---- 工具栏（按钮均显示快捷键，需求 §29、§30） ----
        toolbar = QToolBar("主工具栏", self)
        toolbar.setMovable(False)
        self.addToolBar(toolbar)

        self.action_open_psd = self._add_tool_action(
            toolbar, "打开 PSD", self.open_psd_dialog
        )
        self.action_open_folder = self._add_tool_action(
            toolbar, "打开文件夹", self.open_folder_dialog
        )
        self.action_close = self._add_tool_action(
            toolbar, "关闭任务", self.close_task
        )
        self.action_close.setToolTip(
            "关闭当前任务（文件夹 / 单个 PSD），回到未打开状态\n"
            "进度已自动保存，随时可从「文件 → 最近打开」回来继续"
        )
        toolbar.addSeparator()
        self.action_save = self._add_tool_action(toolbar, "保存", self.save_task)
        self.action_renumber = self._add_tool_action(
            toolbar, "检查问题编号", self.check_issue_numbers
        )
        self.action_renumber.setToolTip(
            "按 PSD / 图层顺序检查并重排问题编号\n"
            "（修正删除问题、回头补问题造成的空号/跳号；显式触发，不影响标记性能）\n"
            "同时把标记未通过但未注明问题的图层改回未监制"
        )
        self.action_report = self._add_tool_action(
            toolbar, "生成返修单", self.generate_report_dialog
        )
        toolbar.addSeparator()
        self.action_redraw = QAction("红框模式", self)
        self.action_redraw.setCheckable(True)
        self.action_redraw.toggled.connect(self._on_redraw_mode_toggled)
        toolbar.addAction(self.action_redraw)
        self.action_compare = QAction("自动对比", self)
        self.action_compare.setCheckable(True)
        self.action_compare.toggled.connect(self._on_compare_action_toggled)
        toolbar.addAction(self.action_compare)
        self.action_recenter = self._add_tool_action(
            toolbar, "定位当前图层", self.recenter_current_layer
        )
        toolbar.addSeparator()
        toolbar.addWidget(QLabel(" 显示比例 "))
        # 不响应滚轮：工具栏上误滚会静默改掉显示比例，且不易察觉
        self.ratio_combo = NoWheelComboBox()
        for r in DISPLAY_RATIOS:
            self.ratio_combo.addItem(f"{int(r * 100)}%", r)
        self._sync_ratio_combo()
        self.ratio_combo.currentIndexChanged.connect(self._on_ratio_changed)
        toolbar.addWidget(self.ratio_combo)

        # ---- 状态栏 ----
        # 两阶段预加载独立显示（阶段 A 图像在左、阶段 B 图层预热在右），
        # 位于「已保存」左边（addPermanentWidget 右对齐、先加者在最右）
        self.preload_label = QLabel("")    # 阶段 A：图像预加载
        self.warmup_label = QLabel("")     # 阶段 B：图层预热
        self.save_label = QLabel("")
        self.zoom_label = QLabel("缩放：100%")
        self.hint_label = QLabel("")
        self.statusBar().addPermanentWidget(self.save_label)
        # 实测 addPermanentWidget 后加者紧邻先前者左侧：
        # 先加 A（阶段A），再加 B（阶段B）→ 视觉顺序 A | B | 已保存
        self.statusBar().addPermanentWidget(self.preload_label)
        self.statusBar().addPermanentWidget(self.warmup_label)
        self.statusBar().addPermanentWidget(self.zoom_label)
        self.statusBar().addWidget(self.hint_label)

        self._refresh_position_mode_ui()

    def _refresh_position_mode_ui(self) -> None:
        """把当前「图层定位依据」与「自动定位」状态反映到定位按钮 tooltip。

        快速模式是"看得见的状态"：用户随时能在状态栏与按钮提示里确认当前
        走的是原始框（精度有限）还是视觉边界，不必回设置页找。自动定位同理——
        开关藏在设置页里，关掉后画布不再跟着图层走，这个 tooltip 是唯一的常驻提示。
        """
        fast = self.settings.position_mode == POSITION_FAST
        tip = "把当前图层定位到视口中心，并按显示比例自动缩放"
        tip += (
            "\n当前定位依据：PSD 图层原始框（快速，零像素解析；居中精度有限）"
            if fast
            else "\n当前定位依据：视觉内容边界（精准，按图层实际内容居中）"
        )
        if not self.settings.auto_locate:
            tip += (
                "\n自动定位：已关闭（切图层不移动画布，翻页回到整页视角）\n"
                "　　　　　本按钮仍可随时把当前图层拉回视口中心"
            )
        self.action_recenter.setToolTip(tip)
        self._update_preload_label()

    def _build_settings_banner(self) -> QWidget:
        """首次使用提醒条：只提示「可以按自己的习惯调设置」，不替用户改任何值。

        显示条件见 _refresh_settings_banner（没有 settings.json 时）。
        可关闭（本次会话有效）、可直达设置页面，不阻塞任何操作。
        """
        banner = QFrame()
        banner.setObjectName("settingsBanner")
        banner.setStyleSheet(
            f"QFrame#settingsBanner {{ background: {COLOR_BG_WIDGET};"
            f" border-bottom: 1px solid {COLOR_BORDER}; }}"
            f"QFrame#settingsBanner QLabel {{ color: {COLOR_TEXT}; }}"
        )
        row = QHBoxLayout(banner)
        row.setContentsMargins(10, 5, 6, 5)
        row.setSpacing(8)

        self.settings_banner_label = QLabel(first_run_banner())
        self.settings_banner_label.setWordWrap(True)
        row.addWidget(self.settings_banner_label, 1)

        self.settings_banner_button = QPushButton("打开设置…")
        self.settings_banner_button.setToolTip("打开设置页面（默认值已在代码中定好，不改也照常工作）")
        self.settings_banner_button.clicked.connect(
            lambda: self.open_settings_dialog(intro=FIRST_RUN_INTRO)
        )
        row.addWidget(self.settings_banner_button)

        self.settings_banner_close = QToolButton()
        self.settings_banner_close.setText("✕")
        self.settings_banner_close.setToolTip("本次不再提示（设置项保持默认值）")
        self.settings_banner_close.clicked.connect(self._dismiss_settings_banner)
        row.addWidget(self.settings_banner_close)

        banner.setVisible(False)
        self.settings_banner = banner
        return banner

    def _add_tool_action(self, toolbar, text: str, slot) -> QAction:
        action = QAction(text, self)
        action.triggered.connect(slot)
        toolbar.addAction(action)
        return action

    def _build_menus(self) -> None:
        menubar = self.menuBar()

        file_menu = menubar.addMenu("文件(&F)")
        file_menu.addAction(self.action_open_psd)
        file_menu.addAction(self.action_open_folder)
        self.recent_menu = file_menu.addMenu("最近打开")
        # 启动即填充：旧版要等本次会话打开过一次任务才出现记录（菜单恒为空）
        self._rebuild_recent_menu()
        file_menu.addSeparator()
        file_menu.addAction(self.action_close)
        file_menu.addAction(self.action_save)
        file_menu.addAction(self.action_renumber)
        file_menu.addAction(self.action_report)
        file_menu.addSeparator()
        quit_action = QAction("退出", self)
        quit_action.triggered.connect(self.close)
        file_menu.addAction(quit_action)

        # 顶栏第二项（1.2.0）：文件右边、设置左边。每个平台一条**独立**子项
        # ——平台之间不共享界面代码（docs/1.2.0开发需求.md §4）；接入第二个平台
        # 时在这里加一条同级 action + 一个打开方法即可，不动本平台的任何文件。
        # 不带助记符、不分配快捷键（2026-10-20 需求方：同步不是高频场景，
        # 且 Alt+T 与既有快捷键冲突）——与「关于」一样只有标题，没有 &。
        sync_menu = menubar.addMenu("监制数据同步")
        self.action_sync_poprako = QAction("同步到 Poprako…", self)
        self.action_sync_poprako.triggered.connect(self._open_poprako_sync)
        sync_menu.addAction(self.action_sync_poprako)

        settings_menu = menubar.addMenu("设置(&S)")
        settings_action = QAction("设置…", self)
        # triggered 会带 checked 参数 → 用 lambda 显式调用（open_settings_dialog 有 intro 形参）
        settings_action.triggered.connect(lambda: self.open_settings_dialog())
        settings_menu.addAction(settings_action)

        # 顶栏第三项：2026-09-25 由「帮助(&H)」改名为「关于」——**不带 `&`**
        # 即不设助记符（需求量方要求解除 Alt+H 且不设新绑定）；下辖动作一个不动。
        about_menu = menubar.addMenu("关于")
        about_action = QAction("关于 MangaProof", self)
        about_action.triggered.connect(self._show_about)
        about_menu.addAction(about_action)
        # 需求 §10：「关于 → 更新」——更新入口与"关于"同处这个菜单，且**不自动触发**，
        # 只有用户主动点开才检查（不做启动自动检查，需求 §1）。
        update_action = QAction("检查更新…", self)
        update_action.triggered.connect(self._show_update_dialog)
        about_menu.addAction(update_action)
        # 本软件自身的许可（GPL-3.0-only）与第三方组件许可分开，两个入口都不占快捷键
        app_license_action = QAction("许可证…", self)
        app_license_action.triggered.connect(self._show_app_license)
        about_menu.addAction(app_license_action)
        license_action = QAction("第三方许可…", self)
        license_action.triggered.connect(self._show_licenses)
        about_menu.addAction(license_action)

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

    def _open_poprako_sync(self) -> None:
        """「监制数据同步 → 同步到 Poprako…」（1.2.0）。

        对话框负责全部界面与网络；主窗口只做三件事：拿任务/目录/设置构造它、
        在它改过绑定后保存任务、在它改过平台设置后落盘 settings.json。

        **这里刻意"什么都记、什么都弹"**：入口曾经因为客户端构造抛异常而
        "点了没反应"（异常落在 Qt 槽里，用户端只看得到菜单合上）。所以：
        进入/构造/关闭各写一条日志，任何异常都弹一个带类型与消息的框并写
        traceback —— 再有问题就能凭一份日志定位，而不是靠猜。
        """
        log.info(
            "监制数据同步：点击入口（task=%s, base_dir=%s）",
            self.task is not None, self._session.base_dir,
        )
        # 2026-10-20：入口永远可以进——没打开任务也要能登录、设代理；
        # 没有任务时由对话框自己把「目标章节 / 页面映射 / 预览与上传」三页置灰。
        try:
            from mangaproof.ui.poprako_dialog import PoprakoSyncDialog

            dialog = PoprakoSyncDialog(
                self.task, self._session.base_dir, self.settings, parent=self,
                commit_settings=self._commit_dialog_settings, jobs=self._poprako_jobs,
            )
            log.info("监制数据同步：对话框已构造，准备显示")
        except Exception as exc:      # noqa: BLE001 —— 兜住一切，别让点击静默失败
            log.exception("监制数据同步：对话框构造失败")
            QMessageBox.critical(
                self,
                "监制数据同步",
                "打开同步窗口失败，已记录到日志。\n\n"
                f"{type(exc).__name__}: {exc}\n\n"
                "日志文件：logs/mangaproof.log",
            )
            return

        dialog.binding_changed.connect(self.save_task)
        try:
            dialog.exec()
        except Exception:             # pragma: no cover —— 事件循环异常仅记录
            log.exception("监制数据同步：对话框运行期异常")
        finally:
            dialog.stop_requests()
            dialog.deleteLater()
        log.info("监制数据同步：对话框已关闭")

    def _show_update_dialog(self) -> None:
        """「关于 → 检查更新…」：打开更新页面（需求 §10/§11）。

        - 对话框内部在点「保存并检查更新」或「下载更新」时提交配置（需求 §13），
          这里负责在提交后落盘；
        - 用户确认安装时，由本窗口负责"启动安装器 → 确认拉起成功 → 退出"（需求 §46）。
        """
        if self._update_dialog is not None or self._preload is None:
            return
        # 上次下载或清理尚未退出时，避免新一轮操作读写同一个临时文件。
        if self._update_jobs.files_busy:
            QMessageBox.warning(self, "检查更新", "更新文件仍在收尾，请稍后再试。")
            return

        # CDK 明文迁移（需求 §15）：桌面端发现 settings.json 里有明文且 keyring 可用时，
        # 迁到系统凭据库并删除明文（失败则保留明文，绝不禁用更新功能）。
        from mangaproof.update import cdk_store

        update = replace(self.settings.update)
        if cdk_store.migrate_plaintext_cdk(update):
            self._save_settings(
                replace(self.settings, update=update),
                warning="CDK 已存入系统凭据库，但设置文件中仍保留明文。",
            )

        dialog = UpdateDialog(
            self.settings, parent=self, commit_settings=self._commit_dialog_settings,
            jobs=self._update_jobs,
        )
        self._update_dialog = dialog
        try:
            request = getattr(dialog, "package_install_requested", dialog.install_requested)
            request.connect(self._start_update_installer)
            dialog.exec()
        finally:
            # exec 也可能被宿主中断，无论是否走过 done 都先摘除回调。
            self._update_jobs.cancel()
            self._update_dialog = None
            dialog.deleteLater()

    def _notify_interrupted_upload(self, message: str) -> None:
        self.statusBar().showMessage(message, 30000)

    def _stop_network_jobs(self, action: str) -> bool:
        if not self._poprako_jobs.wait_for_close():
            QMessageBox.warning(self, action, f"同步窗口或后台请求仍在运行，已取消{action}，请稍后重试。")
            return False
        if self._update_dialog is not None:
            self._update_dialog.reject()  # 对话框已经短暂等待过。
            stopped = self._update_jobs.cancel_and_wait(0)
        else:
            stopped = self._update_jobs.cancel_and_wait()
        if stopped:
            return True
        QMessageBox.warning(self, action, f"更新后台线程仍在收尾，已取消{action}，请稍后重试。")
        return False

    def _start_update_installer(self, payload: object) -> None:
        """安装更新：桌面启动独立安装器；**Android 交给系统安装器**（需求 §65）。

        桌面由 closeEvent 同步保存任务，确认安装器进程创建成功后再退出（需求 §46）。
        保存或启动失败时都保留当前任务与窗口。

        新对话框一次交接下载结果。旧对话框只传 ``(包路径, SHA-256)`` 或单个路径。

        Android 走另一条路：**不使用独立安装器**，也**不退出主程序** —— 见
        :meth:`_install_apk_via_system`。
        """
        if isinstance(payload, DownloadedPackage):
            package = payload
        else:
            path, sha256 = payload if isinstance(payload, tuple) else (payload, "")
            package = DownloadedPackage(Path(str(path)), str(sha256 or ""))
        if is_android_strict():
            self._install_apk_via_system(package.path)
            return

        # 等对话框关闭，再让关窗流程在同一次保存与资源释放之间启动安装器。
        # 安装器会等待本进程退出，不能在保存失败时让它空等。
        def close_for_update() -> None:
            self._update_on_close = package
            try:
                self.close()
            finally:
                self._update_on_close = None

        QTimer.singleShot(0, self, close_for_update)

    def _launch_desktop_installer(self, package: DownloadedPackage) -> bool:
        from mangaproof.update import installer as installer_module
        from mangaproof.update.errors import InstallerError
        from mangaproof.update.version import AppVersion

        try:
            # 旧接口缺版本时沿用旧握手。重启恢复仍要求记录匹配实际运行版本。
            invocation = installer_module.prepare_invocation(
                package=package.path,
                version=str(AppVersion.parse(package.version or __version__)),
                sha256=package.sha256,
                parent_pid=os.getpid(),
            )
            installer_module.launch(invocation)
        except InstallerError as exc:
            log.error("启动更新安装器失败：%s", exc)
            QMessageBox.critical(self, "更新失败", str(exc))
            return False
        except Exception as exc:  # pragma: no cover - 兜底
            log.exception("启动更新安装器时出现未预期异常")
            QMessageBox.critical(self, "更新失败", f"启动安装器失败：\n{exc}")
            return False

        log.info("安装器已启动，主程序即将退出以完成更新")
        return True

    def _install_apk_via_system(self, package: Path) -> None:
        """把已下载的 APK 交给 Android 系统安装器（需求 §65）。

        为什么走 ``QDesktopServices.openUrl()`` 而**不是** JNI / pyjnius：
        Qt 的 Android 平台层自己就把这件事做完了 —— 对 ``file://`` URL（SDK 24+）
        它会用清单里的 ``FileProvider`` 换成可共享的 ``content://`` URI，再以
        ``ACTION_VIEW`` + ``FLAG_GRANT_READ_URI_PERMISSION`` 调起 Activity
        （`qandroidplatformservices.cpp` / `QtNative.java`）。因此本仓库**不需要**
        引入任何 Java 桥 —— 这也符合 `storage/picker.py` 里"自建 Java 原生桥
        勿再引入"的既有决定。清单里那个 ``androidx.core.content.FileProvider``
        由 `packaging/android/p4a_hook.py` 注入。

        **不退出主程序**（与桌面不同，需求方 2026-09-26 决策）：系统安装界面会覆盖
        在本程序之上，安装时由系统结束本进程；`openUrl` 只能回报"是否成功发起"，
        拿不到安装结果，所以这里既不等结果、也不显示"安装成功"。
        """
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices

        if not package.is_file():
            log.error("安装失败：更新包不存在：%s", package)
            QMessageBox.critical(self, "更新失败", f"更新包不存在：\n{package}")
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(package))):
            log.error("调起系统安装器失败：%s", package)
            QMessageBox.critical(
                self,
                "更新失败",
                "无法调起系统安装器。\n\n"
                "请确认已为本应用授予「安装未知应用」权限后重试；"
                f"也可以在文件管理器中手动安装：\n{package}",
            )
            return
        # 成功发起：不做任何额外提示 —— 系统安装界面马上会覆盖上来
        # （需求方决策："交给系统安装器就行"），再弹一个确认框只是多一次点击。
        log.info("已把 APK 交给系统安装器：%s", package)

    def _show_licenses(self) -> None:
        dialog = LicenseDialog(self)
        dialog.exec()

    def _rebuild_recent_menu(self) -> None:
        """按 recent.json 重建「最近打开」子菜单。

        QAction 一律挂在子菜单下（而非主窗口），这样 clear() 会连同旧项
        一起销毁——否则每重建一次都会在窗口上留下永不回收的孤儿 action。
        """
        self.recent_menu.clear()
        recent = self.recent_manager.paths
        if not recent:
            empty = QAction("（无记录）", self.recent_menu)
            empty.setEnabled(False)
            self.recent_menu.addAction(empty)
            return
        for path_str in recent:
            action = QAction(path_str, self.recent_menu)
            action.triggered.connect(
                lambda _=False, p=path_str: self._open_recent(p)
            )
            self.recent_menu.addAction(action)
        self.recent_menu.addSeparator()
        clear_action = QAction("清除最近打开记录", self.recent_menu)
        clear_action.triggered.connect(self._clear_recent)
        self.recent_menu.addAction(clear_action)

    def _open_recent(self, path_str: str) -> None:
        path = Path(path_str)
        if path.is_dir():
            self.open_folder(path)
        elif path.is_file():
            self.open_single(path)
        else:
            # 失效记录：提示的同时直接移除，不然每次点到都弹一次同样的框
            self.recent_manager.remove(path_str)
            self._rebuild_recent_menu()
            QMessageBox.warning(
                self, "最近打开",
                f"路径已不存在，已从「最近打开」中移除：\n{path_str}",
            )

    def _clear_recent(self) -> None:
        if self.recent_manager.is_empty():
            return
        self.recent_manager.clear()
        self._rebuild_recent_menu()
        self.statusBar().showMessage("已清除最近打开记录", 3000)

    # ================================================================= 快捷键

    def _connect_shortcuts(self) -> None:
        shortcuts = self._shortcuts
        shortcuts.warning.connect(self.statusBar().showMessage)
        shortcuts.issue_requested.connect(self._on_issue_key)
        shortcuts.activated("prev_psd").connect(self.prev_psd)
        shortcuts.activated("next_psd").connect(self.next_psd)
        shortcuts.activated("prev_layer").connect(self.prev_layer)
        shortcuts.activated("next_layer").connect(self.next_layer)
        shortcuts.activated("pass_layer").connect(self.mark_pass)
        shortcuts.activated("fail_layer").connect(self.mark_fail)
        shortcuts.activated("toggle_compare").connect(self.toggle_compare)
        shortcuts.activated("cancel_operation").connect(self.cancel_operation)
        shortcuts.activated("save_task").connect(self.save_task)
        shortcuts.activated("custom_comment").connect(self._on_custom_comment)
        shortcuts.activated("redraw_mode").connect(self.toggle_redraw_mode)
        shortcuts.activated("auto_box").connect(self.auto_box_current_layer)
        shortcuts.activated("open_psd").connect(self.open_psd_dialog)
        shortcuts.activated("open_folder").connect(self.open_folder_dialog)
        shortcuts.activated("close_task").connect(self.close_task)
        shortcuts.activated("generate_report").connect(self.generate_report_dialog)

    def _apply_shortcuts(self) -> None:
        types = activate_scheme(self.settings, self.scheme_store)
        self._shortcuts.apply(self.settings, types)
        # 切换方案时，仍存在的待选类型继续拖框（Q47）。
        pending = self.viewer.pending_type
        if pending is not None and pending not in self._shortcuts.issue_keys:
            self.viewer.cancel_pending()
            self.issue_panel.set_hint("")
        self._update_shortcut_hints()
        self._update_issue_panel_shortcuts()
        self._refresh_annotation_hint()

    def _update_shortcut_hints(self) -> None:
        key = self._shortcuts.display_key
        parts = [
            f"{key('prev_psd')}/{key('next_psd')} PSD",
            f"{key('prev_layer')}/{key('next_layer')} 图层",
            f"{key('pass_layer')} 通过",
            f"{key('fail_layer')} 未通过",
        ]
        # 左右并排是独立显示模式：Space 静默无效（A3/F6），不再提示"对比"
        if self.settings.compare_form != "split":
            parts.append(f"{key('toggle_compare')} 对比")
        parts += [
            f"{key('cancel_operation')} 取消",
            f"{key('save_task')} 保存",
            f"{key('close_task')} 关闭",
            "Ctrl+滚轮 缩放",
            "Alt+滚轮 左右移动",
        ]
        self.hint_label.setText("　".join(parts))

        # 空画布（未打开 / 已关闭任务）提示：随当前绑定更新，不写死默认键。
        # 分屏版把两个快捷键拆成两行——半栏较窄，整行会在"打开漫画文件夹"中间折行。
        open_key = key("open_psd")
        folder_key = key("open_folder")
        self.viewer.set_empty_hint(
            "未打开任务\n\n"
            f"{open_key}　打开单个 PSD　　{folder_key}　打开漫画文件夹\n"
            "「文件 → 最近打开」可回到打开过的任务",
            "未打开任务\n\n"
            f"{open_key}　打开单个 PSD\n"
            f"{folder_key}　打开漫画文件夹\n"
            "「文件 → 最近打开」可回到打开过的任务",
        )
        # 工具栏/菜单按钮同步显示当前绑定（需求 §30）
        self.action_open_psd.setText(f"打开 PSD ({key('open_psd')})")
        self.action_open_folder.setText(f"打开文件夹 ({key('open_folder')})")
        self.action_close.setText(f"关闭任务 ({key('close_task')})")
        self.action_save.setText(f"保存 ({key('save_task')})")
        self.action_report.setText(f"生成返修单 ({key('generate_report')})")
        self.action_redraw.setText(f"红框模式 ({key('redraw_mode')})")
        self._update_compare_action_text()

    def _update_issue_panel_shortcuts(self) -> None:
        """问题面板按钮动态显示当前绑定（需求 §30）。"""
        key = self._shortcuts.display_key
        bindings = {
            "pass": key("pass_layer"),
            "fail": key("fail_layer"),
            "redraw": key("redraw_mode"),
            "auto_box": key("auto_box"),
            "custom": key("custom_comment"),
            "cancel": key("cancel_operation"),
        }
        tips = [f"问题类型快捷键（方案：{self.settings.issue_scheme}）："]
        for name, binding in self._shortcuts.issue_keys.items():
            if binding:
                tips.append(f"{binding}　{name}")
        tips.append(f"{bindings['custom']}　自定义批注")
        tips.append(f"{bindings['cancel']}　取消拖框")
        self.issue_panel.set_shortcut_labels(bindings, "\n".join(tips))

    # ================================================================= 打开任务（需求 §5～§7）

    def open_psd_dialog(self) -> None:
        # 选择器按平台分流（桌面 = 原来那两行 QFileDialog，逐参数不变；
        # Android = 同一 API 但强制 DontUseNativeDialog，绕开 Qt 原生 SAF 对话框的卡死）
        # —— 见 mangaproof/storage/picker.py
        path_str = picker.pick_psd_file(self)
        if path_str:
            self.open_single(Path(path_str))

    def open_folder_dialog(self) -> None:
        folder = picker.pick_folder(self)
        if folder:
            self.open_folder(Path(folder))

    def open_single(self, path: Path) -> None:
        self._start_load("single", path)

    def open_folder(self, folder: Path) -> None:
        self._start_load("folder", folder)

    # -- 后台加载（扫描/验证/解析均在工作线程，UI 显示进度，防止假死） ----

    def _backup_progress_or_warn(self, progress: Path) -> bool:
        """复制备份旧进度文件；失败则提示并返回 False（调用方必须中止操作）。"""
        try:
            backup = backup_progress_file(progress)
        except OSError as exc:
            log.exception("备份进度文件失败：%s", progress)
            QMessageBox.warning(
                self,
                "备份失败",
                "备份旧进度文件失败，已中止操作，原进度文件未改动。\n\n"
                f"原因：{exc}",
            )
            return False
        if backup is not None:
            log.info("已备份进度文件：%s", backup)
        return True

    def _ask_load_question(self, ask, *args):
        """工作线程已退出，询问期间冻结加载目标。任务或窗口关闭后丢弃回答。"""
        preload = self._preload
        self._asking_load_question = True
        try:
            answer = ask(*args)
        finally:
            self._asking_load_question = False
        return answer if self._preload is preload else None

    def _start_load(self, mode: str, path: Path) -> None:
        if self._loading is not None or self._asking_load_question or self._preload is None:
            return
        try:
            request = self._session.prepare_open(
                mode, path, save_current=lambda: self._save_before_close("重新打开任务"),
            )
        except (OSError, RuntimeError) as exc:
            self._on_load_failed(str(exc))
            return
        if request is not None:
            self._load_request(request)

    def _load_request(self, request: LoadRequest, *, force_fresh: bool = False) -> None:
        self._compare.interrupt()
        # 解析时文档已记录缓存代次。候选文档使用独立缓存，避免释放旧任务
        # 时作废新文档，也避免同路径重开命中旧图层像素。
        cache = self._pages.new_cache()
        worker = TaskLoadWorker(
            request.mode, request.path,
            recursive=self.settings.recursive_scan,
            force_fresh=force_fresh,
            layer_cache=cache,
            collect_failures=self.settings.experimental_mismatch_recovery,
            progress_source=request.source,
        )
        self._begin_loading(request, worker, cache, "打开任务", "准备…", self._on_load_failed)

    def _begin_loading(self, request: LoadRequest, worker, cache, title, label, on_failure) -> None:
        self._loading = WorkerHandle(
            self, worker, title, label,
            on_stopped=self._loading_stopped,
            on_success=lambda result: self._on_load_finished(request, result, cache),
            on_failure=on_failure,
            on_cancelled=self._on_load_cancelled,
        )
        self.action_open_psd.setEnabled(False)
        self.action_open_folder.setEnabled(False)
        self._loading.start()

    def _loading_stopped(self) -> None:
        self._loading = None
        self.action_open_psd.setEnabled(True)
        self.action_open_folder.setEnabled(True)

    def _on_load_failed(self, message: str) -> None:
        QMessageBox.critical(self, "打开失败", f"加载任务时发生错误：\n{message}")

    def _on_recovery_failed(self, message: str) -> None:
        QMessageBox.warning(
            self,
            "恢复失败",
            "恢复任务失败，原进度文件未改动。\n\n"
            f"原因：{message}",
        )

    def _on_load_cancelled(self) -> None:
        self.statusBar().showMessage("已取消打开", 3000)

    def _on_load_finished(
        self, request: LoadRequest, result: TaskLoadResult, cache: LayerImageCache,
    ) -> None:
        kind = result.kind

        if kind == KIND_CANCELLED:
            self._on_load_cancelled()
            return
        if kind == KIND_NO_FILES:
            QMessageBox.information(self, "打开文件夹", "该文件夹中没有找到 PSD 文件。")
            return
        if kind in (KIND_TASK_FILE_ERROR, KIND_MISMATCH):
            self._handle_load_problem(request, result)
            return

        # KIND_OK：恢复或新建成功
        if result.rebind or request.from_alias:
            if not self._ask_load_question(self._strong_rebind_warning):
                return

        replacing = self.task is not None
        if replacing:
            # 等待期间，先前的异步切页、编号等仍可能更新原任务。此时即使
            # 新进度已经自动保存，也不能用之前读出的快照覆盖它。
            if not self._session.can_accept(request):
                QMessageBox.warning(
                    self, "重新打开任务",
                    "加载期间当前任务的进度有更新，已取消本次重开。请重新打开任务。",
                )
                return
            if not self._prepare_close("切换任务", already_saved=request.reopening):
                return

        is_recovery = bool(result.recovery_action)
        if is_recovery or request.from_alias:
            # 恢复或从链接旁迁移的进度写入成功后才能接管当前窗口。
            try:
                request.save_recovery(result.task, persistence.save_task)
            except (OSError, TypeError, ValueError, RecursionError) as exc:
                if replacing:
                    self._preload.resume()
                log.exception("恢复后的任务文件写入失败：%s", request.progress)
                QMessageBox.critical(
                    self,
                    "恢复失败",
                    "恢复后的任务文件写入失败，未打开任务，原进度文件保持不变。\n\n"
                    f"原因：{exc}",
                )
                return

        if replacing:
            self._detach_task()
        self._attach_task(result, cache)
        self.recent_manager.add(request.path)
        self._rebuild_recent_menu()
        if result.file_errors:
            QMessageBox.warning(
                self,
                "部分 PSD 无法读取",
                "以下文件解析失败，已跳过：\n" + "\n".join(result.file_errors),
            )
        if is_recovery and result.recovery_action == ACTION_IGNORE_DIFFERENCES:
            self._show_ignored_differences_warning(result.ignored_failures)

    def _choose_load_action(self, result) -> str:
        """读取失败、旧版验证失败和实验性恢复的提示不同，选择后统一处理。"""
        if result.kind == KIND_TASK_FILE_ERROR:
            return self._ask_task_file_error_action(result.reason)
        if not self.settings.experimental_mismatch_recovery or result.task is None:
            return self._ask_discard_or_reselect(result.reason)
        dialog = MismatchRecoveryDialog(result.reason, result.failures, self)
        dialog.exec()
        return dialog.chosen_action

    def _handle_load_problem(self, request: LoadRequest, result: TaskLoadResult) -> None:
        action = self._ask_load_question(self._choose_load_action, result)
        if action == MismatchRecoveryDialog.ACTION_RESELECT:
            # 询问结束后才能发起合法的下一次打开。
            if request.mode == "single":
                self.open_psd_dialog()
            else:
                self.open_folder_dialog()
            return
        if action not in (
            MismatchRecoveryDialog.ACTION_ABANDON,
            MismatchRecoveryDialog.ACTION_CLEAR_FAILED,
            MismatchRecoveryDialog.ACTION_IGNORE_DIFFERENCES,
        ):
            return
        if not self._backup_progress_or_warn(request.source):
            return
        if action == MismatchRecoveryDialog.ACTION_ABANDON:
            self._load_request(request, force_fresh=True)
        else:
            self._start_recovery(request, result, action)

    def _ask_task_file_error_action(self, reason: str) -> str:
        """进度文件本身无法读取时不提供实验性恢复。"""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("进度文件读取失败")
        box.setText(
            "无法读取进度文件，未恢复任何监制状态。\n\n"
            f"原因：{reason or '未知错误'}"
        )
        reselect_btn = box.addButton("重新选择", QMessageBox.ButtonRole.ActionRole)
        backup_btn = box.addButton(
            "备份后新建任务", QMessageBox.ButtonRole.DestructiveRole
        )
        box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        clicked = box.clickedButton()
        if clicked is reselect_btn:
            return MismatchRecoveryDialog.ACTION_RESELECT
        if clicked is backup_btn:
            return MismatchRecoveryDialog.ACTION_ABANDON
        return MismatchRecoveryDialog.ACTION_CANCEL

    def _start_recovery(self, request: LoadRequest, result: TaskLoadResult, action: str) -> None:
        """旧进度已备份，启动实验性恢复的后台重建与解析。"""
        if self._loading is not None:
            return
        self._compare.interrupt()
        cache = self._pages.new_cache()
        worker = TaskRecoveryWorker(
            request.mode,
            request.path,
            action,
            result.task,
            failures=result.failures,
            recursive=self.settings.recursive_scan,
            layer_cache=cache,
        )
        self._begin_loading(request, worker, cache, "恢复任务", "准备恢复…", self._on_recovery_failed)

    def _show_ignored_differences_warning(self, failures) -> None:
        """忽略差异恢复成功后显示一次汇总警告。"""
        lines = [
            f"· {failure.relative_path}（"
            f"{FAILURE_KIND_LABELS.get(failure.kind, failure.kind)}）"
            for failure in (failures or [])
        ]
        if lines:
            body = (
                "本次恢复未经过身份验证，以下差异已被忽略：\n\n"
                + "\n".join(lines)
            )
        else:
            body = "本次恢复未经过身份验证，已按当前目录重建文件记录。"
        QMessageBox.warning(self, "已忽略差异恢复任务", body)

    def _ask_discard_or_reselect(self, reason: str) -> str:
        """验证失败：禁止恢复（需求 §7.6），询问用户重新选择或放弃进度。"""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("进度文件验证失败")
        box.setText(f"进度文件与当前选择不匹配，禁止恢复原监制状态（需求 §7.6）。\n\n{reason}")
        reselect_btn = box.addButton("重新选择", QMessageBox.ButtonRole.ActionRole)
        abandon_btn = box.addButton("放弃进度，新建任务", QMessageBox.ButtonRole.DestructiveRole)
        box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        clicked = box.clickedButton()
        if clicked is reselect_btn:
            return MismatchRecoveryDialog.ACTION_RESELECT
        if clicked is abandon_btn:
            return MismatchRecoveryDialog.ACTION_ABANDON
        return MismatchRecoveryDialog.ACTION_CANCEL

    def _strong_rebind_warning(self) -> bool:
        """重新选择文件/文件夹时的醒目提醒（需求 §7.8）。"""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("⚠ 重要提醒")
        box.setText(_REBIND_WARNING)
        box.setStandardButtons(
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel
        )
        box.button(QMessageBox.StandardButton.Yes).setText("继续绑定并恢复")
        box.button(QMessageBox.StandardButton.Cancel).setText("取消")
        return box.exec() == QMessageBox.StandardButton.Yes

    def _attach_task(self, result: TaskLoadResult, cache: LayerImageCache) -> None:
        """绑定成功载入的任务。缓存与图层索引的生命周期分开管理。"""
        task = result.task
        self._session.bind(
            task, result.base_dir, result.layer_ids_by_file, result.layer_names_by_file,
        )
        self._pages.bind(result.docs, cache, preload_window_offsets())
        self._reports.reset_for_task()

        self._panels.bind(task.task_name, task.task_type, [r.relative_path for r in task.files])
        self._update_preload_label()

        rel = self._session.initial_file
        if rel:
            self._request_open_file(rel, restore=True)
        if not rel or self._pages.opening_file:
            # 同步就绪或失败时，展示路径已经刷新过面板。
            self._refresh_all_panels()
        self._schedule_save()
        # 布局完成后重新定位一次（窗口尺寸此时才确定）；自动定位关闭时这一步
        # 改算「整页视角」，见 _reposition_after_layout。
        QTimer.singleShot(0, self._reposition_after_layout)
        self.viewer.setFocus()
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

    def _cancel_task_jobs(self) -> list[WorkerHandle]:
        self._reports.discard_completion()
        jobs = [job for job in (self._loading, *self._report_jobs.active()) if job]
        for job in jobs:
            job.cancel_for_close()
        return jobs

    def _prepare_close(self, action: str, *, already_saved: bool = False) -> bool:
        """关闭和切换任务共用。任一后台操作未结束时，窗口继续持有任务。"""
        # 保存失败的模态警告会继续处理 Qt 事件。先作废在途结果，防止它们
        # 在警告期间覆盖尚未保存的任务；预加载则保留到保存成功以后再停。
        jobs = self._cancel_task_jobs()
        if not already_saved and not self._save_before_close(action):
            return False

        pending = [job.title for job in jobs if not job.wait_for_close(5000)]
        if not pending:
            # 先等一次性操作，超时时当前任务仍需预加载。停止预加载后才能
            # 释放文档或启动桌面安装器（安装器会等待主进程退出）。
            if self._preload.stop():
                return True
            pending.append("PSD 预加载")

        QMessageBox.warning(
            self, action,
            f"等待后台操作结束超时：{'、'.join(pending)}。\n"
            f"已取消{action}，请稍后重试。",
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
        if self.task is None or not self._prepare_close("关闭当前任务"):
            return
        name = self.task.task_name
        self._detach_task()
        self._refresh_enabled_state()
        self._refresh_title()
        self.viewer.setFocus()
        self.statusBar().showMessage("已关闭当前任务", 3000)
        log.info("任务已关闭：%s", name)

    def _detach_task(self) -> None:
        """关闭任务或确认替换后，清空原任务的交互状态、资源和画布。"""
        # 交互状态复位：停对比（回 Original）→ 退出拖框/待标注
        self._compare.interrupt()
        self.viewer.cancel_pending()
        self.action_redraw.setChecked(False)

        self._release_task_data()
        self._preload = self._start_preloader()

        # 画布与面板回到初始空态
        self.viewer.set_issues([])
        self.viewer.set_layer_outline(None)
        self.viewer.set_source(SOURCE_MERGED)
        camera = self.viewer.camera
        camera.center_x = camera.center_y = 0.0
        camera.zoom = 1.0
        self.zoom_label.setText("缩放：100%")

        self._panels.clear()

        self._update_preload_label()          # 清空状态栏两阶段提示
        self._update_save_label(initial=True)

    def _release_task_data(self) -> None:
        """窗口关闭和任务切换共用。保存成功、所有线程停止后才释放。"""
        self._deferred_position = None
        self._preload.release()
        self._preload = None
        self._close_open_progress()
        self.viewer.set_document(None)
        self._session.release()
        self._reports.reset_for_task()
        self._warned_no_composite.clear()

    @property
    def current_doc(self) -> Optional[PSDDocument]:
        return self._pages.current

    # ================================================================= 导航（需求 §11～§13）

    def _on_file_activated(self, index: int) -> None:
        rel = self._session.file_at(index)
        if rel == self.position.file:
            # 点选当前页的别名不会触发切页刷新，仍需选中首条身份记录。
            self._panels.restore_file(self._session.file_index)
        self._switch_file(rel)

    def _switch_file(self, rel: str | None) -> None:
        if rel and rel != self.position.file:
            self._compare.interrupt()
            self._request_open_file(rel, restore=False)
        elif rel and self._pages.opening_file:
            self._cancel_pending_open()
            self._resume_deferred_position()

    def _request_open_file(self, rel: str, restore: bool) -> None:
        self._cancel_pending_open(restore=False)
        request = self._pages.request_file(rel, self.settings.position_mode, restore=restore)
        if request is None:
            self._open_failed(rel)
        elif request.job is None:
            self._show_file(request.target, request.document)
        else:
            self._preload.submit(request)
            self._show_open_progress(rel)

    def _open_failed(self, rel: str) -> None:
        self._preload.trim()
        self._refresh_all_panels()
        self._resume_deferred_position()
        QMessageBox.warning(self, "打开 PSD", f"无法读取该 PSD 文件：{rel}")

    def _show_file(self, target: Position, doc: PSDDocument) -> None:
        """首帧和异步预热完成后走同一条提交、展示和保存路径。"""
        if not self._session.select(target):
            self._preload.trim()
            self._refresh_all_panels()
            self._resume_deferred_position()
            return
        self._deferred_position = None
        # 进度框非模态，预热期间用户可能在原页重新开启对比。
        self._compare.interrupt()
        rel = target.file
        self.viewer.set_document(doc)
        self.viewer.set_source(SOURCE_MERGED)
        # 注入后台预热好的显示图像（首帧免 QImage 转换，消除切换卡顿）
        for source, image in self._preload.take_images(rel).items():
            self.viewer.inject_qimage(doc, source, image)

        # Original 必须来自 PSD 自带 merged image（需求 §2.3、§61）
        if rel not in self._warned_no_composite:
            try:
                doc.merged_np()
            except NoCompositeError:
                self._warned_no_composite.add(rel)
                QMessageBox.warning(
                    self,
                    "无 Original",
                    "该 PSD 不包含可用的 merged/composite image，\n"
                    "本程序无法提供 Original 显示（不进行程序重新合成）。",
                )
            except Exception:
                self._warned_no_composite.add(rel)
                QMessageBox.warning(self, "打开 PSD", f"无法读取该 PSD 文件：{rel}")

        if self.current_doc is not doc:
            # 警告框的嵌套事件循环可能已经切换或关闭任务。
            return
        if target.index < 0:
            # 零图层页没有定位目标，始终摆成整页视角。
            self._refresh_viewer_outline()
        else:
            self._show_current_layer()
        if target.index < 0 or not self.settings.auto_locate:
            self._fit_page_view()
        self._refresh_all_panels()
        self._schedule_save()
        self.viewer.setFocus()
        self._preload.schedule(self.settings.position_mode)

    # -- 预加载与异步打开（大 PSD 切换不卡顿） -----------------------------

    def _start_preloader(self) -> PreloadDriver:
        driver = PreloadDriver(self._pages, effective_memory_policy(self.settings.memory_policy), self)
        driver.open_finished.connect(self._on_open_finished)
        driver.progress_changed.connect(self._update_preload_label)
        driver.background_ready.connect(self._on_background_ready)
        return driver

    def _on_background_ready(self, image) -> None:
        if self.viewer.split_mode and self.current_doc is not None:
            self.viewer.inject_qimage(self.current_doc, SOURCE_BG, image)

    def _on_open_finished(self, request: OpenRequest, ok: bool) -> None:
        self._close_open_progress()
        if request.kind == "layer":
            if ok and request.document is self.current_doc:
                self._select_layer(request.target)
            else:
                self._panels.restore_layer(self.position.index)
                self._resume_deferred_position()
        elif ok:
            self._show_file(request.target, request.document)
        else:
            self._open_failed(request.target.file)

    def _show_open_progress(self, rel: str) -> None:
        if self._open_dialog is None:
            dialog = QProgressDialog("正在加载…", "取消", 0, 0, self)
            dialog.setWindowTitle("切换 PSD")
            # 非模态：用户可继续用键盘快速连续切换
            dialog.setWindowModality(Qt.WindowModality.NonModal)
            dialog.setMinimumDuration(0)
            dialog.setMinimumWidth(400)
            dialog.setAutoClose(True)
            dialog.canceled.connect(self._on_open_progress_cancelled)
            self._open_dialog = dialog
        self._open_dialog.setLabelText(
            f"正在加载 {rel}…\n（提取 merged image、背景图层与目标图层像素）"
        )
        self._open_dialog.show()

    def _close_open_progress(self) -> None:
        dialog = self._open_dialog
        if dialog is None:
            return
        self._open_dialog = None
        # 先断开 canceled：close() 可能触发该信号导致重入
        try:
            dialog.canceled.disconnect(self._on_open_progress_cancelled)
        except (RuntimeError, TypeError):
            pass
        dialog.close()
        dialog.deleteLater()
        # 进度框会抢走窗口激活态：非模态框关闭后系统不一定会还给主窗口，
        # 窗口不激活则所有 WindowShortcut 单键快捷键（Enter/Space/←→）全部失效
        #（实测按 ←/→ 触发一次后台提取后，后续 Enter 完全无响应）。
        # 这里显式把激活态与焦点交还主窗口 / 画布。
        self.activateWindow()
        self.raise_()
        self.viewer.setFocus()

    def _cancel_pending_open(self, *, restore: bool = True) -> None:
        request = self._preload.cancel()
        if request is None:
            return
        self._close_open_progress()
        if restore:
            if request.kind == "file":
                self._refresh_all_panels()
            else:
                self._panels.restore_layer(self.position.index)

    def _on_open_progress_cancelled(self) -> None:
        self._cancel_pending_open()
        self._resume_deferred_position()
        self.statusBar().showMessage("已取消打开", 3000)

    def _update_preload_label(self) -> None:
        """两阶段独立显示：图像预加载（A）在左、阶段 B 在右。

        阶段 B 随定位模式变化：视觉模式是「图层预热」（背景图 + 全部图层的
        视觉边界），快速模式只剩背景图 —— 文案必须如实反映，不能把
        "没有预热"说成"预热完成"。
        """
        progress = self._pages.progress
        if progress is None:
            self.preload_label.setText("")
            self.warmup_label.setText("")
            return
        if progress.merged:
            self.preload_label.setText(f"图像预加载中…（{progress.merged}）")
            self.preload_label.setStyleSheet("color: #f5a623;")
        else:
            self.preload_label.setText("图像预加载完成")
            self.preload_label.setStyleSheet("color: #4caf50;")
        warm_layers = self.settings.position_mode != POSITION_FAST
        doc = self.current_doc
        if doc is not None and doc.bg_error:
            # 并排模式会在背景不可用时显示两份合成图，提示不能等到用户按对比键。
            self.warmup_label.setText("背景图层解码失败，无法对比")
            self.warmup_label.setStyleSheet("color: #f5a623;")
        elif progress.extra:
            text = (
                f"图层预热中…（{progress.extra}）"
                if warm_layers
                else f"背景图准备中…（{progress.extra}）"
            )
            self.warmup_label.setText(text)
            self.warmup_label.setStyleSheet("color: #f5a623;")
        else:
            self.warmup_label.setText(
                "图层预热完成" if warm_layers else "背景图就绪（快速定位：图层不预热）"
            )
            self.warmup_label.setStyleSheet("color: #4caf50;")

    def _select_layer(self, target: Position) -> None:
        if self.current_doc is None or not self._session.select(target):
            return
        self._deferred_position = None
        self._compare.interrupt()
        self._show_current_layer()
        selection = project_selection(self._session)
        self._panels.select(selection)
        self.viewer.set_issues(selection.visible_issues(self.settings.issue_scope))
        self._refresh_nav_pad()
        self._schedule_save()
        self.viewer.setFocus()

    def _show_current_layer(self) -> None:
        """无论是否自动定位都刷新蓝框。"""
        info = self.current_doc.layers[self.position.index]
        self._refresh_viewer_outline()
        if self.settings.auto_locate:
            # 自动定位 + 自动缩放（需求 §17、§20；bg / bg 拷贝 可用独立比例，§20.2）
            self.viewer.recenter_on_layer(
                info,
                self._effective_display_ratio(info),
                self.settings.position_mode,
            )
        else:
            # 画布保持不动，只用蓝框提示当前图层（需求方 2026-10 开关）
            log.debug("自动定位已关闭：切到图层 %s 只刷新蓝框", info.id)

    def prev_psd(self) -> None:
        self._switch_file(self._session.adjacent_file(-1))

    def next_psd(self) -> None:
        self._switch_file(self._session.adjacent_file(1))

    def _request_layer_switch(self, index: int) -> None:
        if self._session.layer_at(index) is None:
            return
        if index == self.position.index:
            # 这次请求已包含当前层定位，用户若取消预热，不再自动重试。
            self._deferred_position = None
        self._cancel_pending_open()
        request = self._pages.request_layer(index, self.settings.position_mode)
        if request is None:
            return
        if request.job is None:
            self._select_layer(request.target)
        else:
            self._preload.submit(request)
            self._show_open_progress(f"{request.target.file} / {request.document.layers[index].name}")

    def prev_layer(self) -> None:
        self._request_layer_switch(self.position.index - 1)

    def next_layer(self) -> None:
        self._request_layer_switch(self.position.index + 1)

    def _effective_display_ratio(self, info) -> float:
        """这次自动缩放该用哪个比例（需求 §20.2：bg / bg 拷贝 可用独立值）。

        规则本身在 :func:`mangaproof.camera.zoom.resolve_display_ratio`（纯函数、
        可单测）；这里只负责把当前文档的两个图层 id 查出来，并且**功能关闭时一次
        查询都不做**——`bg_layer_id()` 在"文件里没有 bg 名"时会走内容探测（触发
        图层像素提取），不该让默认关闭的用户承担这个代价。

        「自动定位与缩放」关闭时同样一律用全局比例（设置页那三行整体置灰）：
        此时唯一的调用方是显式「定位当前图层」，按需求方口径独立比例不生效，
        顺带也躲掉上面那次可能的内容探测。
        """
        settings = self.settings
        doc = self.current_doc
        enabled = (
            bool(settings.bg_ratio_enabled)
            and bool(settings.auto_locate)
            and doc is not None
        )
        return resolve_display_ratio(
            global_ratio=settings.layer_display_ratio,
            per_layer_enabled=enabled,
            bg_ratio=settings.bg_display_ratio,
            bg_copy_ratio=settings.bg_copy_display_ratio,
            layer_id=getattr(info, "id", None),
            bg_layer_id=doc.bg_layer_id() if enabled else None,
            bg_copy_layer_id=doc.bg_copy_layer_id() if enabled else None,
        )

    def recenter_current_layer(self) -> None:
        """显式重新定位（需求 §27）。

        不受「切换图层时自动定位与缩放」影响：开关关掉后，这是把画布拉回当前
        图层的唯一入口。比例恒用**全局**显示比例（关闭期间 bg 独立比例不生效，
        见 _effective_display_ratio）。

        文档在、但**没有当前图层**时（0 图层文件，需求 §88）退化成整页视角——
        这类页没有图层可定位，按钮不该点了没反应。
        """
        doc = self.current_doc
        if doc is None:
            return
        if not (0 <= self.position.index < len(doc.layers)):
            self._fit_page_view()
            return
        info = doc.layers[self.position.index]
        self.viewer.recenter_on_layer(
            info,
            self._effective_display_ratio(info),
            self.settings.position_mode,
        )

    def _fit_page_view(self) -> None:
        """整页基准视角：整页居中 + 显示比例 100%。

        两个调用场景：
        - 「自动定位与缩放」关闭时的翻页 / 打开文件（见 _show_file）；
        - **0 图层文件**（需求 §88）：没有图层可定位，只能用画布兜底——
          与开关无关，这类页永远按整页显示。

        模板取**画布** ``(0, 0, W, H)``，不查 bg：`bg_layer_id()` 的回退分支要解
        图层像素（UI 线程 0.3～1s），而正常 PSD 里 bg 边界与画布逐像素相同。
        「显示比例 100%」是 contain 语义（宽、高都能完整装下，都不裁），
        左右并排时视口是一栏，因此整页会装进半栏；与设置项那个比例无关。
        """
        doc = self.current_doc
        if doc is None:
            return
        try:
            width, height = doc.size
        except Exception:            # 文档已释放 / 尺寸不可用 → 保持当前 Camera
            log.exception("整页视角：取画布尺寸失败")
            return
        if width <= 0 or height <= 0:
            return
        self.viewer.recenter_on_rect((0, 0, width, height), 1.0)

    def _reposition_after_layout(self) -> None:
        """窗口布局完成后的补定位（_attach_task 的 QTimer 槽）。

        窗口尺寸此时才确定，所以整页视角也要在这里重算一次；开关开着时行为与
        改造前一致（重新定位到当前图层）。
        """
        if self.settings.auto_locate:
            self.recenter_current_layer()
        else:
            self._fit_page_view()

    # ================================================================= 监制操作（需求 §14～§16）

    def mark_pass(self) -> None:
        self._set_current_status(PASSED, source="keyboard")

    def mark_fail(self) -> None:
        self._set_current_status(FAILED, source="keyboard")

    def _on_status_change_requested(self, status: str) -> None:
        self._set_current_status(status, source="panel")

    def _set_current_status(
        self, status: str, *, source: Literal["keyboard", "panel", "annotation"]
    ) -> None:
        """Enter 只判定未监制层，面板可改判，新增标注留在原层继续编辑。"""
        if self.task is None or self.current_doc is None or self.position.index < 0:
            return
        if source == "keyboard":
            self._compare.interrupt()
        info = self.current_doc.layers[self.position.index]
        advance = source == "keyboard" and status == PASSED
        changed = self.task.set_status(
            self.position.file, info.id, status, only_if_unreviewed=advance
        )
        if source == "panel":
            self.issue_panel.set_hint("")
        # 即使图层原先就未通过，新加的问题仍要刷新和保存。
        if changed or source == "annotation":
            self._review_changed()
        if source == "keyboard" and changed:
            log.info("图层%s：%s/%s", "通过" if advance else "未通过", self.position.file, info.id)
        if advance:
            self._advance_to_next_unreviewed()
            return
        self.viewer.setFocus()
        if source == "annotation":
            return  # 拖框模式有自己的提示和连续标注逻辑
        if status != FAILED:
            self._on_all_reviewed()
        elif not self._reports.announced:
            if source == "keyboard":
                self.issue_panel.set_hint(
                    "已标记 ✗ 未通过 — 可拖框添加问题或输入自定义批注；"
                    f"{self._shortcuts.display_key('pass_layer')} 跳到下一个未监制图层。"
                )
            self._hint_if_all_reviewed()

    def _review_changed(self) -> None:
        """一次监制或问题变更只安排一次防抖保存。"""
        self._reports.review_changed()
        self._refresh_all_panels()
        self._session.mark_changed()
        self._schedule_save()

    def _advance_to_next_unreviewed(self) -> None:
        target = self._session.next_unreviewed()
        if target is None:
            self._on_all_reviewed()
        elif target.file == self.position.file:
            self._request_layer_switch(target.index)
        else:
            self._switch_file(target.file)

    def _on_all_reviewed(self) -> None:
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

    def _hint_if_all_reviewed(self) -> None:
        """刚标记未通过时通常还要拖框批注：只给状态栏提示，不弹窗打断。"""
        if not self._session.all_reviewed():
            return
        tail = "按 Enter 结束并生成返修单" if self.settings.generate_pdf_on_complete else "按 Enter 结束"
        self.statusBar().showMessage(f"所有图层已检查 — {tail}", 5000)

    # ================================================================= 自动对比（需求 §21～§26）

    def toggle_compare(self) -> None:
        # 左右并排是**显示模式**而不是对比开关：Space 静默无效（A3/F6）。
        # 切回闪切请到设置页改「对比形式」，模式会写入配置。
        if self.settings.compare_form == "split":
            return
        doc = self.current_doc
        if doc is None:
            return
        # 预取 bg 图像，避免闪切中途卡顿（需求 §59：不重新读取）
        if doc.bg_image() is None:
            reason = doc.bg_error or "未找到可用背景图层"
            self.statusBar().showMessage(f"{reason}，无法对比", 3000)
            return
        if self.settings.compare_mode == "manual":
            # 手动挡：按一下切一次，无运行/停止状态
            self._compare.swap_once()
            return
        if self._compare.is_running:
            self._compare.stop()
            return
        self._compare.start()

    def _update_compare_action_text(self) -> None:
        key = self._shortcuts.display_key("toggle_compare")
        if self.settings.compare_mode == "manual":
            self.action_compare.setText(f"对比切换 ({key})")
        elif self._compare.is_running:
            self.action_compare.setText(f"停止自动对比 ({key})")
        else:
            self.action_compare.setText(f"自动对比 ({key})")

    def _apply_compare_settings(self) -> None:
        """把设置中的对比形式/模式/速度应用到 Viewer、控制器与工具栏。

        - 无论切到手动挡、切到并排还是离开并排，先停定时器并回 merged；
        - 并排是显示模式：直接改 Viewer，不存在"开/关"瞬态；
        - 工具栏按钮在并排下仅置灰、文案不改（Q1）；底部提示去掉 Space 对比（Q7）。
        """
        self._compare.set_interval_ms(
            hz_to_interval_ms(self.settings.compare_speed_hz)
        )
        self._applying_compare_ui = True
        try:
            self._compare.interrupt()   # 停止自动切换并回原图
            self.action_compare.setChecked(False)
        finally:
            self._applying_compare_ui = False
        self.viewer.set_split_mode(self.settings.compare_form == "split")
        self._refresh_enabled_state()   # 并排下 action_compare 置灰

    def _on_compare_display_changed(self, state: str) -> None:
        # 分屏下两栏各自固定源；控制器的 ORIGINAL/BG_ONLY 不参与绘制
        if self.settings.compare_form == "split":
            return
        self.viewer.set_source(SOURCE_BG if state == BG_ONLY else SOURCE_MERGED)

    def _on_compare_running_changed(self, running: bool) -> None:
        self.action_compare.setChecked(running)
        self._update_compare_action_text()
        if not running:
            self.viewer.set_source(SOURCE_MERGED)

    def _on_compare_action_toggled(self, checked: bool) -> None:
        if self._applying_compare_ui:
            return
        if self.settings.compare_form == "split":
            # 按钮已置灰，正常点不到；防程序化勾选留下错误状态
            self._applying_compare_ui = True
            try:
                self.action_compare.setChecked(False)
            finally:
                self._applying_compare_ui = False
            return
        if self.settings.compare_mode == "manual":
            # 手动挡：按钮不保持勾选状态，每次点击切换一次
            self._applying_compare_ui = True
            try:
                self.action_compare.setChecked(False)
            finally:
                self._applying_compare_ui = False
            self.toggle_compare()
            return
        if checked != self._compare.is_running:
            self.toggle_compare()

    # ================================================================= 问题（需求 §31～§40）

    def _on_issue_key(self, type_name: str) -> None:
        """方式 A：快捷键选类型 → 拖框（需求 §35、§37）。"""
        if self.task is None or self.current_doc is None or self.position.index < 0:
            return
        self._compare.interrupt()   # 需求 §40：停止对比后创建
        self.viewer.set_pending_type(type_name)
        self.issue_panel.set_hint(self._annotation_hint(f"请在画布上拖拽红框：{type_name}"))
        self.viewer.setFocus()

    def _on_issue_drawn(
        self, issue_type: str, x: float, y: float, w: float, h: float, auto: bool = False
    ) -> None:
        keys = self._shortcuts.issue_keys
        dialog = IssueDialog(
            list(keys),
            self,
            default_type=issue_type,
            rect=(x, y, w, h),
            title=f"添加问题：{issue_type}",
            type_keys=keys,
            auto_pick=auto,
        )
        if dialog.exec() == IssueDialog.DialogCode.Accepted:
            self._commit_new_issue(
                *dialog.result_values(), rect=(x, y, w, h)
            )
        self._after_issue_draw(rearm_type=issue_type)

    def _on_rect_drawn(
        self, x: float, y: float, w: float, h: float, auto: bool = False
    ) -> None:
        """方式 B：先拖框 → 选择类型（需求 §37）。

        auto=True 表示由「自动框选」触发：对话框自动展开下拉栏、
        问题类型快捷键直接选定并跳到批注框（手动拖框保持原逻辑）。
        """
        self._compare.interrupt()
        keys = self._shortcuts.issue_keys
        dialog = IssueDialog(
            list(keys),
            self,
            rect=(x, y, w, h),
            type_keys=keys,
            auto_pick=auto,
        )
        if dialog.exec() == IssueDialog.DialogCode.Accepted:
            self._commit_new_issue(*dialog.result_values(), rect=(x, y, w, h))
        self._after_issue_draw(rearm_type=None)

    def auto_box_current_layer(self) -> None:
        """自动框选当前图层：按定位目标矩形自动生成红框（拖框模式内可用）。

        矩形跟随「图层定位依据」（与定位、蓝色虚线框同源）：视觉模式下是
        视觉边界，快速模式下是 PSD 图层原始框；上下左右各外扩 5 像素，
        对称外扩，因此中心与虚线框中心完全一致。随后走与手动拖框完全相同的
        流程：已选问题类型 → 直接建该类型；否则弹对话框选类型。
        """
        if self.task is None or self.current_doc is None or self.position.index < 0:
            return
        if not self.viewer.any_issue_mode():
            self.statusBar().showMessage(
                f"自动框选：请先进入拖框模式（"
                f"{self._shortcuts.display_key('redraw_mode')} 红框模式，"
                f"或按问题类型快捷键）",
                5000,
            )
            self.issue_panel.set_hint(
                self._annotation_hint(
                    "自动框选需先进入拖框模式：按 "
                    f"{self._shortcuts.display_key('redraw_mode')}"
                    " 或问题类型快捷键"
                )
            )
            return
        info = self.current_doc.layers[self.position.index]
        rect = auto_box_rect(info, position_mode=self.settings.position_mode)
        if rect is None:
            self.statusBar().showMessage(
                f"自动框选：图层「{info.name}」没有可框选的内容", 5000
            )
            return
        self._compare.interrupt()
        x, y, w, h = rect
        pending = self.viewer.pending_type
        log.info("自动框选：%s %s → %s", self.position.file, info.id, rect)
        if pending is not None:
            self._on_issue_drawn(pending, x, y, w, h, auto=True)
        else:
            self._on_rect_drawn(x, y, w, h, auto=True)

    def _annotation_hint(self, prefix: str) -> str:
        """拖框提示：说明标完是否自动退出 + 退出键。"""
        tail = (
            "连续标注中，可接着标下一个"
            if self.settings.continuous_annotation
            else "标完一个自动退出"
        )
        cancel = self._shortcuts.display_key("cancel_operation")
        return f"{prefix}（{tail}；{cancel} 取消）"

    def _after_issue_draw(self, rearm_type: Optional[str]) -> None:
        """一次拖框标注收尾（默认标完即退出，见「连续标注」开关）。

        - 连续标注关（默认）：清掉拖框/待选类型模式，回到普通浏览状态；
        - 连续标注开：保持拖框模式；类型快捷键路径则重新武装同一类型，
          便于连续标注同类问题。
        """
        self.issue_panel.set_hint("")
        if not self.settings.continuous_annotation:
            self.viewer.set_pending_type(None)
            self.viewer.set_redraw_mode(False)
            return
        if rearm_type is not None:
            self.viewer.set_pending_type(rearm_type)
            self.issue_panel.set_hint(
                self._annotation_hint(f"请在画布上拖拽红框：{rearm_type}")
            )
        else:
            self.viewer.set_redraw_mode(True)
            self.issue_panel.set_hint(self._annotation_hint("拖框模式：在画布上拖拽红框"))

    def _on_continuous_toggled(self, enabled: bool) -> None:
        """「连续标注」开关：立即生效并持久化。"""
        if not self._save_settings(replace(self.settings, continuous_annotation=bool(enabled))):
            self.issue_panel.set_continuous(self.settings.continuous_annotation)
            return
        self.statusBar().showMessage(
            "连续标注：开启（标完一个问题仍保持拖框模式）"
            if enabled
            else "连续标注：关闭（标完一个问题自动退出拖框模式）",
            4000,
        )
        self._refresh_annotation_hint()

    def _refresh_annotation_hint(self) -> None:
        """正在拖框时，连续标注开关和退出键的改动都应立即可见。"""
        if self.viewer.any_issue_mode():
            if self.viewer.pending_type is not None:
                prefix = f"请在画布上拖拽红框：{self.viewer.pending_type}"
            else:
                prefix = "拖框模式：在画布上拖拽红框"
            self.issue_panel.set_hint(self._annotation_hint(prefix))

    def _on_custom_comment(self) -> None:
        """自定义批注（需求 §36），无红框。"""
        if self.task is None or self.current_doc is None or self.position.index < 0:
            return
        self._compare.interrupt()
        keys = self._shortcuts.issue_keys
        dialog = IssueDialog(
            list(keys), self, default_type="其它",
            title="自定义批注",
            type_keys=keys,
        )
        if dialog.exec() == IssueDialog.DialogCode.Accepted:
            self._commit_new_issue(*dialog.result_values(), rect=(0, 0, 0, 0))

    def _refresh_viewer_outline(self) -> None:
        """刷新当前图层的蓝色虚线框（设置中可关闭）。

        框的语义随「图层定位依据」变化，始终与本次居中用的矩形同源：

        - 视觉模式：视觉内容边界（世界坐标由 camera.centering 换算）；
        - 快速模式：PSD 图层原始框（不解像素）。

        关闭设置、无文档、无当前图层、或矩形无效时一律传 None（不绘制）。
        """
        doc = self.current_doc
        info = (
            doc.layers[self.position.index]
            if doc is not None and 0 <= self.position.index < len(doc.layers)
            else None
        )
        outline = None
        if info is not None and self.settings.show_layer_outline:
            if self.settings.position_mode == POSITION_FAST:
                outline = position_bounds(info, POSITION_FAST)
            else:
                outline = layer_visual_bounds(info)
        self.viewer.set_layer_outline(outline)

    def _commit_new_issue(self, issue_type: str, comment: str, rect) -> None:
        if self.task is None or self.current_doc is None or self.position.index < 0:
            return
        info = self.current_doc.layers[self.position.index]
        self.task.add_issue(
            self.position.file, info.id, info.name, issue_type, comment, rect
        )
        self._set_current_status(FAILED, source="annotation")

    def _on_edit_issue(self, issue_id: str) -> None:
        task = self.task
        if task is None:
            return
        issue = task.issue_by_id(issue_id)
        if issue is None:
            return
        keys = self._shortcuts.issue_keys
        dialog = IssueDialog(
            list(keys), self, issue=issue, title="编辑问题",
            type_keys=keys,
        )
        if dialog.exec() != IssueDialog.DialogCode.Accepted or self.task is not task:
            return
        if task.update_issue(issue_id, *dialog.result_values()):
            self._review_changed()

    def _on_delete_issue(self, issue_id: str) -> None:
        if self.task is not None and self.task.remove_issue(issue_id):
            self._review_changed()

    # ================================================================= 问题编号检查/重排

    def check_issue_numbers(self) -> None:
        """显式检查，扫描阶段保留原有的防抖保存。"""
        if self.task is None:
            QMessageBox.information(self, "检查问题编号", "请先打开 PSD 或文件夹。")
            return
        self._report_jobs.check_numbering()

    def _on_numbering_finished(self, plan: NumberingPlan) -> None:
        self._reports.apply_numbering(plan)
        self._refresh_all_panels()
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

    def toggle_redraw_mode(self) -> None:
        if self.task is None or self.current_doc is None:
            return
        self._compare.interrupt()
        self.viewer.set_redraw_mode(not self.viewer.redraw_mode)
        if self.viewer.redraw_mode:
            self.issue_panel.set_hint(
                self._annotation_hint("拖框模式：在画布上拖拽红框")
            )

    def _on_redraw_mode_toggled(self, checked: bool) -> None:
        if checked != self.viewer.redraw_mode:
            self.viewer.set_redraw_mode(checked)

    def _on_add_issue_requested(self) -> None:
        if self.task is None or self.current_doc is None or self.position.index < 0:
            return
        self._compare.interrupt()
        self.viewer.set_redraw_mode(True)
        self.issue_panel.set_hint(self._annotation_hint("拖框模式：在画布上拖拽红框"))
        self.viewer.setFocus()

    def _on_pending_changed(self) -> None:
        self.action_redraw.setChecked(self.viewer.redraw_mode)
        # 自动框选只在拖框模式下可用（进入/退出模式即时反映在按钮上）
        self.issue_panel.set_auto_box_enabled(self.viewer.any_issue_mode())
        if not self.viewer.any_issue_mode():
            self.issue_panel.set_hint("")

    def cancel_operation(self) -> None:
        """Esc：取消/退出当前批注操作（需求 §30）；对比中则停止并恢复原图。"""
        if self.viewer.any_issue_mode():
            self.viewer.cancel_pending()
            self.issue_panel.set_hint("")
            return
        self._compare.interrupt()

    # ================================================================= 保存（需求 §8～§9）

    def progress_file_path(self) -> Optional[Path]:
        return self._session.progress_path

    def _schedule_save(self) -> None:
        self._update_save_label(initial=False)
        self._autosave_timer.start()

    def save_task(self) -> bool:
        """无任务时直接成功。有任务时只有进度文件写入成功才允许关闭。"""
        if self.task is None:
            return True
        if not self._session.save(persistence.save_task):
            self._update_save_label(error=self._session.save_error)
            return False
        self._update_save_label(saved=True)
        return True

    def _update_save_label(self, initial: bool = False, saved: bool = False, error: str = ""):
        if initial:
            self.save_label.setText("未打开任务")
        elif error:
            self.save_label.setText(f"保存失败：{error}")
            self.save_label.setStyleSheet("color: #e53935;")
        elif saved:
            from datetime import datetime
            self.save_label.setText("已保存 " + datetime.now().strftime("%H:%M:%S"))
            self.save_label.setStyleSheet("color: #4caf50;")
        else:
            self.save_label.setText("未保存")
            self.save_label.setStyleSheet("color: #f5a623;")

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
        if not self._report_jobs.busy:
            return False
        message = "问题编号检查尚未结束，请稍后再生成返修单。" if self._report_jobs.numbering else "正在生成返修单…"
        self.statusBar().showMessage(message, 3000)
        return True

    def _generate_report(self, request: ReportRequest) -> None:
        """手动与完成监制后自动生成共用选项窗口。"""
        options = request.options
        if request.show_options:
            dialog = ReportDialog(
                options.name, request.task.task_name, request.incomplete, self,
                image_format=options.image_format, jpeg_quality=options.jpeg_quality,
                hide_clean_files=options.hide_clean_files, completed=request.completed,
            )
            if dialog.exec() != ReportDialog.DialogCode.Accepted or self.task is not request.task:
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
        self._preload.trim()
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

    def _dismiss_settings_banner(self) -> None:
        """关闭首次使用提醒条（仅本次会话；不写任何文件）。"""
        self._settings_banner_dismissed = True
        self._refresh_settings_banner()

    def _refresh_settings_banner(self) -> None:
        """提醒条只在「首次使用且还没确认过设置」时出现。

        一旦 settings.json 存在（用户在设置里点了确定，或程序正常退出时落盘），
        提醒条自动收起，不再打扰。
        """
        show = (
            self.settings_manager.was_missing
            and not self.settings_manager.has_settings_file
            and not self._settings_banner_dismissed
        )
        self.settings_banner.setVisible(show)

    def _save_settings(self, draft: Settings | None = None, *, warning: str = "") -> bool:
        """成功后刷新首次使用提醒。快捷操作失败只提示状态栏，避免反复打断。"""
        saved = (
            self.settings_manager.save() if draft is None else self.settings_manager.save(draft)
        )
        if saved:
            self._refresh_settings_banner()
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

    def _commit_dialog_settings(self, draft: Settings) -> bool:
        return self._save_settings(draft, warning="设置未写入，请处理后重试。")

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
        self._preload.apply_policy(effective_memory_policy(self.settings.memory_policy))
        self.viewer.set_wheel_mode(self.settings.wheel_mode)
        self.viewer.set_outline_pen_width(self.settings.layer_outline_width)
        selection = project_selection(self._session)
        self.viewer.set_issues(selection.visible_issues(self.settings.issue_scope))
        self._sync_ratio_combo()
        self._refresh_position_mode_ui()
        self._apply_position_settings(changes)

        if changes.entered_split:
            self.statusBar().showMessage("左原图 / 右成品图", 3000)
        if previous.auto_locate != self.settings.auto_locate:
            log.info("自动定位与缩放：%s", "开" if self.settings.auto_locate else "关")
        if changes.console_changed:
            schedule_console_visibility(self.settings.hide_console, facts=self._platform)
        if changes.restart_scale is not None:
            self._notify_ui_scale_restart_needed(*changes.restart_scale)

    def _apply_position_settings(self, changes: SettingsChanges) -> None:
        """同时切换分屏与定位依据时，也要等视觉边界预热后再刷新相机和蓝框。"""
        self._deferred_position = None
        if not self.settings.show_layer_outline:
            # 关闭蓝框不依赖像素，预热尚未返回或随后取消都要立即清掉。
            self.viewer.set_layer_outline(None)
        if changes.camera == "page":
            self._fit_page_view()

        if changes.position_mode_changed:
            request = self._pages.replan_open_file(self.settings.position_mode)
            if request is not None:
                self._preload.submit(request)
        if self._pages.warming_current_layer:
            if self.settings.position_mode != POSITION_FAST:
                # 非模态进度框仍在等待，完成信号会应用本次设置。
                return
            # 已切回快速模式，过期的视觉预热不能重新移动相机。
            self._cancel_pending_open()
        doc = self.current_doc
        current = (
            doc.layers[self.position.index]
            if doc is not None and 0 <= self.position.index < len(doc.layers)
            else None
        )
        if layer_ready(current, self.settings.position_mode):
            self._refresh_viewer_outline()
            if changes.camera == "layer":
                self.recenter_current_layer()
        elif self._open_dialog is None:
            self._request_layer_switch(self.position.index)
        else:
            # 前台队列先完成导航。若切换失败或被取消，原页仍须应用新定位。
            self._deferred_position = self.position
        if changes.position_mode_changed and self.task is not None and self.position.file:
            self._preload.schedule(self.settings.position_mode)

    def _resume_deferred_position(self) -> None:
        """仅在导航最终停留于原页原层时，按最新设置复用异步定位路径。"""
        if self._deferred_position == self.position:
            self._request_layer_switch(self.position.index)

    def _notify_ui_scale_restart_needed(self, current: float, selected: float) -> None:
        QMessageBox.information(
            self,
            "界面缩放",
            "界面缩放已保存。\n\n"
            f"当前显示仍为 {int(round(current * 100))}%，"
            f"新设置的 {int(round(selected * 100))}% 需要"
            "**重启应用**后完全生效。",
        )

    def _sync_ratio_combo(self) -> None:
        with QSignalBlocker(self.ratio_combo):
            ratio = self.settings.layer_display_ratio
            if self.ratio_combo.findData(ratio) < 0:
                self.ratio_combo.addItem(f"{ratio * 100:g}%", ratio)
            self.ratio_combo.setCurrentIndex(self.ratio_combo.findData(ratio))

    def _on_ratio_changed(self, index: int) -> None:
        ratio = float(self.ratio_combo.itemData(index))
        if abs(ratio - self.settings.layer_display_ratio) < 1e-6:
            return
        if not self._save_settings(replace(self.settings, layer_display_ratio=ratio)):
            self._sync_ratio_combo()
            return
        # 自动定位关闭时改比例只存值、不挪画布：它只影响「定位当前图层」那一下
        if self.settings.auto_locate:
            self.recenter_current_layer()

    # ================================================================= 面板刷新

    def _refresh_all_panels(self) -> None:
        data = project_panels(self._session)
        if data is not None:
            self._panels.show(data)
            self.viewer.set_issues(data.selection.visible_issues(self.settings.issue_scope))
        self._refresh_enabled_state()
        self._refresh_title()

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

    # ------------------------------------------------- Android 专有：浮动方向键

    def _setup_nav_pad(self) -> None:
        """Android 上给画布右下角加一组十字键（模拟键盘方向键）。

        为什么需要：触屏没有方向键，而画布手势已用于平移/拖框，不适合再抢来翻页；
        按钮点击**直接调用**下面四个动作方法（不伪造按键事件），行为与快捷键一致。
        桌面端不创建 —— 布局与改造前逐像素相同。
        """
        if not is_android_strict():
            return
        callbacks = {
            "prev_file": self.prev_psd,
            "next_file": self.next_psd,
            "prev_layer": self.prev_layer,
            "next_layer": self.next_layer,
        }
        self.nav_pad: Optional[NavPad] = NavPad(self.viewer, callbacks)
        self.viewer.installEventFilter(self)
        self.nav_pad.show()
        self._refresh_nav_pad()

    def eventFilter(self, obj, event) -> bool:
        """画布尺寸变化时把十字键重新贴到右下角。"""
        pad = getattr(self, "nav_pad", None)
        if pad is not None and obj is self.viewer and event.type() == QEvent.Type.Resize:
            pad.reposition()
        return super().eventFilter(obj, event)

    def _refresh_nav_pad(self) -> None:
        """按当前任务/文件/图层位置刷新十字键的置灰状态。

        未打开任务 → 四个全部禁用（并隐藏，避免在空画布上多出一组不能用的按钮）；
        到边界（第一个/最后一个）→ 对应方向禁用。
        """
        pad = getattr(self, "nav_pad", None)
        if pad is None:
            return
        if self.task is None:
            pad.set_enabled_state(
                can_prev_file=False, can_next_file=False,
                can_prev_layer=False, can_next_layer=False,
            )
            pad.setVisible(False)
            return
        pad.set_enabled_state(
            can_prev_file=self._session.adjacent_file(-1) is not None,
            can_next_file=self._session.adjacent_file(1) is not None,
            can_prev_layer=self._session.layer_at(self.position.index - 1) is not None,
            can_next_layer=self._session.layer_at(self.position.index + 1) is not None,
        )
        pad.setVisible(True)
        pad.raise_()
        pad.reposition()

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

    def dispose(self) -> None:
        """启动中断或宿主直接退出时，仅收尾自有窗口，不弹框或改写首次设置。"""
        if self._preload is None:  # 正常关窗已经完成保存和收尾。
            return
        self._autosave_timer.stop()
        self._compare.interrupt()
        jobs = self._cancel_task_jobs()
        try:
            self.save_task()  # 写入失败由任务会话记录。此时已无法让用户重试。
        finally:
            # 所有线程共用一次有限等待。Poprako 已在 aboutToQuit 中独立收尾。
            deadline = QDeadlineTimer(1000)
            stopped = self._preload.stop_on_exit(deadline)
            for job in jobs:
                if not job.wait_on_exit(deadline):
                    stopped = False
            self._update_jobs.stop_on_exit(deadline)
            if stopped:
                self._release_task_data()
            self.hide()
            self.deleteLater()
            # 可能再也不进入事件循环。只派发本窗口的删除事件。
            QApplication.sendPostedEvents(self, QEvent.Type.DeferredDelete)

    def closeEvent(self, event) -> None:
        if self._preload is None:  # 已完成关闭
            super().closeEvent(event)
            return
        update = self._update_on_close
        action = "安装更新" if update else "退出"
        if not self._stop_network_jobs(action) or not self._prepare_close(action):
            event.ignore()
            return
        # 设置失败不阻止退出。警告框会处理排队的 Qt 事件，启动安装器或释放任务
        # 之前再次确认任务与线程状态，进度未变化时不重复写任务文件。
        revision = self._session.revision
        if not self._save_settings(warning=f"程序设置未写入。检查任务进度后将继续{action}。"):
            if not self._stop_network_jobs(action) or not self._prepare_close(
                action, already_saved=revision == self._session.revision,
            ):
                self._preload.resume()
                event.ignore()
                return
        if update and not self._launch_desktop_installer(update):
            self._preload.resume()
            event.ignore()
            return

        self._compare.interrupt()
        self._release_task_data()
        super().closeEvent(event)
