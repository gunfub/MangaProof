# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""主窗口：打开流程、双重导航、快捷键、自动对比、问题、统计、自动保存、返修单。

对应需求：§5～§9、§11～§16、§21～§27、§30～§46、§59、§61、§66。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from PySide6.QtCore import QEvent, QTimer, Qt
from PySide6.QtGui import QAction, QKeySequence, QShortcut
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
from mangaproof.compare.controller import BG_ONLY, ORIGINAL, CompareController, hz_to_interval_ms
from mangaproof.config.recent import RecentManager
from mangaproof.config.issue_schemes import IssueSchemeStore
from mangaproof.config.settings import (
    DISPLAY_RATIOS,
    Settings,
    SettingsManager,
    android_ui_scaling,
    effective_memory_policy,
    effective_ui_scale,
    first_run_banner,
    normalize_key,
    preload_window_offsets,
    shortcut_conflicts,
)
from mangaproof.psd.document import PSDDocument
from mangaproof.psd.image_cache import LayerImageCache
from mangaproof.psd.loader import (
    NoCompositeError,
    PSDReadError,
)
from mangaproof.report.generator import (
    default_report_name,
    resolve_report_path,
)
from mangaproof.review import navigator, persistence
from mangaproof.review.issue import Issue
from mangaproof.review.numbering import NumberingPlan, apply_numbering
from mangaproof.review.persistence import (
    backup_progress_file,
    progress_path_for_folder,
    progress_path_for_single,
)
from mangaproof.review.recovery import ACTION_IGNORE_DIFFERENCES
from mangaproof.review.state import (
    FAILED,
    PASSED,
    UNREVIEWED,
    TaskState,
)
from mangaproof.storage import picker
from mangaproof.ui.about_dialog import AboutDialog
from mangaproof.ui.dialogs import IssueDialog, ReportDialog
from mangaproof.ui.file_panel import FilePanel
from mangaproof.ui.issue_panel import IssuePanel
from mangaproof.ui.layer_panel import ZERO_LAYER_PLACEHOLDER, LayerPanel
from mangaproof.ui.nav_pad import NavPad
from mangaproof.ui.license_dialog import AppLicenseDialog, LicenseDialog
from mangaproof.ui.numbering_worker import (
    KIND_CANCELLED as NUMBERING_CANCELLED,
    NumberingWorker,
)
from mangaproof.ui.recovery_dialog import FAILURE_KIND_LABELS, MismatchRecoveryDialog
from mangaproof.ui.preloader import (
    KIND_EXTRA,
    KIND_OPEN,
    KIND_PRELOAD,
    WARM_ALL,
    PreloadWorker,
)
from mangaproof.ui.report_worker import (
    KIND_CANCELLED as REPORT_CANCELLED,
    ReportWorker,
)
from mangaproof.ui.settings_dialog import SettingsDialog
from mangaproof.ui.statistics_panel import StatisticsPanel
from mangaproof.ui.update_dialog import UpdateDialog
from mangaproof.ui.task_loader import (
    KIND_CANCELLED,
    KIND_MISMATCH,
    KIND_NO_FILES,
    KIND_TASK_FILE_ERROR,
    TaskRecoveryWorker,
    TaskLoadWorker,
)
from mangaproof.ui.theme import COLOR_ACCENT, COLOR_BG_WIDGET, COLOR_BORDER, COLOR_TEXT
from mangaproof.ui.viewer_widget import SOURCE_BG, SOURCE_MERGED, ViewerWidget
from mangaproof.utils.platform import is_android_strict
from mangaproof.ui.widgets import NoWheelComboBox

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

_TEXT_INPUT_TYPES = ("QLineEdit", "QTextEdit", "QPlainTextEdit", "QComboBox")

# 首次使用引导（启动时还没有 settings.json）：
# 只把「设置页面」摆到用户面前让他自己过一遍，不预设、不推荐、不代替决策——
# 默认值已经在 config/settings.py 里定好，用户不改也照常工作。
FIRST_RUN_INTRO = (
    "首次使用：左侧是分类，点哪个就只看那一类设置，按自己的习惯调整即可。\n"
    "每一项都有说明文字；全部保持默认也可以，随时可在 设置 →「设置…」里再改。"
)
# 提醒条文案按平台给（config/settings.py 的 first_run_banner）：Android 上
# 内存策略锁定为激进、不可调，文案里不提它，免得指向一个改不了的设置项。


# 内存回收策略三档预算（文档结构卸载三档一致，见 _schedule_preloads）：
# - bg_qimage_bytes：预生成 bg QImage 池字节上限（merged 不受限，窗口有界）
# - lru_bytes：共享图层像素 LRU 预算
_MEMORY_POLICIES = {
    "aggressive": {"bg_qimage_bytes": 68 * 1024 * 1024, "lru_bytes": 256 * 1024 * 1024},
    "balanced": {"bg_qimage_bytes": 512 * 1024 * 1024, "lru_bytes": 512 * 1024 * 1024},
    "relaxed": {"bg_qimage_bytes": 768 * 1024 * 1024, "lru_bytes": 768 * 1024 * 1024},
}

# 推迟驱逐的重试节奏：io 锁被预加载线程占用时，按此间隔重试，
# 上限次数避免预加载长期占锁时无限重试（上限内没等到就交给下次调度）。
_EVICT_RETRY_MS = 200
_EVICT_RETRY_MAX = 25


class MainWindow(QMainWindow):
    def __init__(self, settings_manager: SettingsManager):
        super().__init__()
        self.settings_manager = settings_manager
        self.settings: Settings = settings_manager.settings
        # 问题类型方案仓库：与 settings.json 同目录的 issue_schemes/。
        # 构造即刷新：保证两套官方文件存在、加载/恢复/校验全部方案（Q38/Q39/Q40）。
        self.scheme_store = IssueSchemeStore(settings_manager.scheme_dir)
        # 当前方案可用性解析（不可用/冲突回退默认官方方案；Q26b/Q45/Q49）
        self.settings.issue_scheme = self._resolve_active_scheme()
        # 最近打开记录：独立 recent.json（与 settings.json 同目录，见 config/recent.py）
        self.recent_manager = RecentManager(
            settings_manager.recent_path,
            legacy_paths=settings_manager.legacy_recent_paths,
        )

        self.task: Optional[TaskState] = None
        self._base_dir: Optional[Path] = None

        self._docs: Dict[str, PSDDocument] = {}
        self._layer_cache = LayerImageCache()
        self._layer_ids_by_file: Dict[str, List[str]] = {}
        self._layer_names_by_file: Dict[str, List[str]] = {}

        self._current_file = ""
        self._current_index = -1
        self._warned_no_composite: set = set()

        # 后台加载状态
        self._loader = None
        self._load_dialog = None
        self._load_mode = ""
        self._load_path: Optional[Path] = None

        # 后台生成返修单状态（进度框 + 防 GUI 卡死）
        self._report_worker = None
        self._report_dialog = None

        # 后台问题编号检查状态（进度框 + 防 GUI 卡死）
        self._numbering_worker = None
        self._numbering_dialog = None

        # 「全部监制完成」是否已提示/已自动生成返修单（同一次完成只做一次；
        # 之后再改动内容会复位，下次完成/Enter 时重新生成）
        self._completion_announced = False

        # 最近一次保存失败的原因（关闭任务时据此中止关闭，避免丢进度）
        self._save_error = ""

        # PSD 预加载线程（切换大文件不卡顿）
        self._preload = PreloadWorker(lambda rel: self._docs.get(rel), self)
        self._preload.task_done.connect(self._on_preload_done)
        self._preload.start()
        self._pending_open = None  # (rel, "file") 或 (rel, "layer", index)
        self._open_restore = False
        self._open_dialog = None      # 切换文件的忙碌进度框
        self._preload_targets: set = set()   # 阶段 A 未完成（merged）
        self._extra_targets: set = set()     # 阶段 B 未完成（背景图/图层）
        self._pending_qimages: Dict[str, Dict[str, object]] = {}  # 后台预热显示图
        self._preload_scheduled = False      # 是否已开始调度（未调度时状态栏留空）
        # 内存策略状态（_apply_memory_policy 热应用）
        self._bg_qimage_quota = _MEMORY_POLICIES["balanced"]["bg_qimage_bytes"]
        self._pinned_bg_key = None           # 当前文档钉住的 LRU 键 (path, layer_id)
        self._keep_set: set = set()          # 最近一次预加载调度的窗口集合
        self._evict_pending: set = set()     # 因 io 锁被占而推迟驱逐的文档
        self._evict_retries = 0              # 推迟驱逐的连续重试计数
        self._evict_timer = QTimer(self)     # 推迟驱逐的重试定时器
        self._evict_timer.setSingleShot(True)
        self._evict_timer.setInterval(_EVICT_RETRY_MS)
        self._evict_timer.timeout.connect(self._drain_pending_evictions)

        self._compare = CompareController(self)
        self._compare.display_changed.connect(self._on_compare_display_changed)
        self._compare.running_changed.connect(self._on_compare_running_changed)
        self._compare.set_interval_ms(hz_to_interval_ms(self.settings.compare_speed_hz))
        self._applying_compare_ui = False   # 程序内部改按钮状态时抑制 toggled 处理

        self._autosave_timer = QTimer(self)
        self._autosave_timer.setSingleShot(True)
        self._autosave_timer.setInterval(AUTOSAVE_DEBOUNCE_MS)
        self._autosave_timer.timeout.connect(self.save_task)

        self._shortcuts: List[QShortcut] = []
        self._updating_panels = False
        # 首次使用提醒条是否被本次会话手动关闭（不落盘：下次启动仍会提示）
        self._settings_banner_dismissed = False
        # Android 专有浮动方向键：仅 Android 上创建，桌面恒为 None
        self.nav_pad: Optional[NavPad] = None

        self._build_ui()
        self._build_menus()
        self._rebuild_shortcuts()
        self._update_save_label(initial=True)
        self._refresh_enabled_state()
        self._apply_memory_policy()   # 按设置档位初始化 LRU 预算与 bg QImage 配额
        self._refresh_settings_banner()   # 首次使用（无配置文件）才显示提醒条
        self._setup_nav_pad()         # Android 专有：画布右下角的方向键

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
        self.stats_panel.layer_chip_clicked.connect(self._on_chip_clicked)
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
        self.layer_panel.layer_activated.connect(self._on_layer_activated)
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
            toolbar, "打开 PSD", "Ctrl+O", self.open_psd_dialog
        )
        self.action_open_folder = self._add_tool_action(
            toolbar, "打开文件夹", "Ctrl+Shift+O", self.open_folder_dialog
        )
        self.action_close = self._add_tool_action(
            toolbar, "关闭任务", "Ctrl+W", self.close_task
        )
        self.action_close.setToolTip(
            "关闭当前任务（文件夹 / 单个 PSD），回到未打开状态\n"
            "进度已自动保存，随时可从「文件 → 最近打开」回来继续"
        )
        toolbar.addSeparator()
        self.action_save = self._add_tool_action(toolbar, "保存", "Ctrl+S", self.save_task)
        self.action_renumber = self._add_tool_action(
            toolbar, "检查问题编号", "", self.check_issue_numbers
        )
        self.action_renumber.setToolTip(
            "按 PSD / 图层顺序检查并重排问题编号\n"
            "（修正删除问题、回头补问题造成的空号/跳号；显式触发，不影响标记性能）\n"
            "同时把标记未通过但未注明问题的图层改回未监制"
        )
        self.action_report = self._add_tool_action(
            toolbar, "生成返修单", "Ctrl+R", self.generate_report_dialog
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
            toolbar, "定位当前图层", "", self.recenter_current_layer
        )
        toolbar.addSeparator()
        toolbar.addWidget(QLabel(" 显示比例 "))
        # 不响应滚轮：工具栏上误滚会静默改掉显示比例，且不易察觉
        self.ratio_combo = NoWheelComboBox()
        for r in DISPLAY_RATIOS:
            self.ratio_combo.addItem(f"{int(r * 100)}%", r)
        idx = self.ratio_combo.findData(self.settings.layer_display_ratio)
        self.ratio_combo.setCurrentIndex(max(0, idx))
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

        self._update_shortcut_hints()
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

    def _add_tool_action(self, toolbar, text: str, seq: str, slot) -> QAction:
        action = QAction(text, self)
        # 快捷键统一由 _rebuild_shortcuts 绑定（可重绑），这里只显示提示文本
        if seq:
            action.setText(f"{text} ({seq})")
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
            self.task is not None, self._base_dir,
        )
        # 2026-10-20：入口永远可以进——没打开任务也要能登录、设代理；
        # 没有任务时由对话框自己把「目标章节 / 页面映射 / 预览与上传」三页置灰。
        try:
            from mangaproof.ui.poprako_dialog import PoprakoSyncDialog

            dialog = PoprakoSyncDialog(
                self.task, self._base_dir, self.settings, parent=self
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

        dialog.settings_committed.connect(self._save_settings)
        dialog.binding_changed.connect(self.save_task)
        try:
            dialog.exec()
        except Exception:             # pragma: no cover —— 事件循环异常仅记录
            log.exception("监制数据同步：对话框运行期异常")
        log.info("监制数据同步：对话框已关闭")

    def _show_update_dialog(self) -> None:
        """「关于 → 检查更新…」：打开更新页面（需求 §10/§11）。

        - 对话框内部在点「保存并检查更新」或「下载更新」时提交配置（需求 §13），
          这里负责在提交后落盘；
        - 用户确认安装时，由本窗口负责"启动安装器 → 确认拉起成功 → 退出"（需求 §46）。
        """
        # CDK 明文迁移（需求 §15）：桌面端发现 settings.json 里有明文且 keyring 可用时，
        # 迁到系统凭据库并删除明文（失败则保留明文，绝不禁用更新功能）。
        from mangaproof.update import cdk_store

        if cdk_store.migrate_plaintext_cdk(self.settings.update):
            self._save_settings()

        dialog = UpdateDialog(self.settings, parent=self)
        dialog.settings_committed.connect(self._save_settings)
        dialog.install_requested.connect(self._start_update_installer)
        dialog.exec()
        # 关窗时若有后台线程没能及时退出（典型：下载阻塞在 socket 读上），
        # 对话框会把它们"脱离"出来。**必须在这里接管**：QThread 绝不能在被
        # 析构时仍在运行（Qt 会直接 abort 进程 → 闪退），而对话框是局部变量，
        # 本函数一返回就会被回收。
        self._adopt_update_workers(dialog)

    def _adopt_update_workers(self, dialog: object) -> None:
        """接管更新页脱离出来的后台线程，等它们收尾后回收（防闪退）。

        只持引用、不做任何 UI 回调：线程的信号在脱离时已被 ``disown()`` 摘掉，
        它们剩下的工作就是被取消后退出网络循环，通常在几百毫秒内结束。
        """
        workers = list(getattr(dialog, "_orphaned_workers", ()) or ())
        if not workers:
            return
        log.info("接管 %s 个仍在收尾的更新后台线程", len(workers))
        adopted: list[object] = getattr(self, "_adopted_update_workers", None) or []

        def _drop(worker=workers):
            for item in worker:
                if item in adopted:
                    adopted.remove(item)
            if not adopted:
                self._adopted_update_workers = None

        for worker in workers:
            adopted.append(worker)
            try:
                worker.finished.connect(_drop)
            except (RuntimeError, TypeError):  # pragma: no cover - 已结束/已断开
                _drop()
        self._adopted_update_workers = adopted

    def _start_update_installer(self, payload: object) -> None:
        """安装更新：桌面启动独立安装器；**Android 交给系统安装器**（需求 §65）。

        桌面顺序不能颠倒：**先确认安装器进程创建成功，再退出主程序**（需求 §46）。
        启动失败时保持运行并报告错误 —— 否则用户会既没更新、程序也没了。

        ``payload`` 是对话框递过来的 ``(包路径, SHA-256)``：哈希必须一路带到安装器
        （``--sha256``），否则安装器只能打一句"未提供 --sha256，本次不做哈希校验"
        就跳过复核（需求 §53）。

        Android 走另一条路：**不使用独立安装器**，也**不退出主程序** —— 见
        :meth:`_install_apk_via_system`。
        """
        package, sha256 = payload if isinstance(payload, tuple) else (payload, "")
        if is_android_strict():
            self._install_apk_via_system(Path(str(package)))
            return

        from mangaproof.update import installer as installer_module
        from mangaproof.update.errors import InstallerError
        from mangaproof.update.version import AppVersion

        version = str(AppVersion.parse(__version__))
        try:
            invocation = installer_module.prepare_invocation(
                package=Path(str(package)),
                version=version,
                sha256=str(sha256 or ""),
                parent_pid=os.getpid(),
            )
            installer_module.launch(invocation)
        except InstallerError as exc:
            log.error("启动更新安装器失败：%s", exc)
            QMessageBox.critical(self, "更新失败", str(exc))
            return
        except Exception as exc:  # pragma: no cover - 兜底
            log.exception("启动更新安装器时出现未预期异常")
            QMessageBox.critical(self, "更新失败", f"启动安装器失败：\n{exc}")
            return

        self._saved_update_token = invocation.token
        log.info("安装器已启动，主程序即将退出以完成更新")
        # 让对话框先关闭、再走正常的关闭流程（closeEvent 会保存设置并收敛后台线程）
        QTimer.singleShot(0, self.close)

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

    # 常用键的友好显示名（与设置对话框的 Qt 键名对应）
    _DISPLAY_KEY_MAP = {
        "Up": "↑", "Down": "↓", "Left": "←", "Right": "→",
        "Return": "Enter", "Enter": "Enter",
    }

    @staticmethod
    def _display_key(key: str) -> str:
        return MainWindow._DISPLAY_KEY_MAP.get(key, key)

    def _update_shortcut_hints(self) -> None:
        kb = self.settings.keybindings
        d = self._display_key
        parts = [
            f"{d(kb.get('prev_psd', 'Up'))}/{d(kb.get('next_psd', 'Down'))} PSD",
            f"{d(kb.get('prev_layer', 'Left'))}/{d(kb.get('next_layer', 'Right'))} 图层",
            f"{d(kb.get('pass_layer', 'Return'))} 通过",
            f"{d(kb.get('fail_layer', '/'))} 未通过",
        ]
        # 左右并排是独立显示模式：Space 静默无效（A3/F6），不再提示"对比"
        if self.settings.compare_form != "split":
            parts.append(f"{d(kb.get('toggle_compare', 'Space'))} 对比")
        parts += [
            f"{d(kb.get('cancel_operation', 'Esc'))} 取消",
            f"{d(kb.get('save_task', 'Ctrl+S'))} 保存",
            f"{d(kb.get('close_task', 'Ctrl+W'))} 关闭",
            "Ctrl+滚轮 缩放",
            "Alt+滚轮 左右移动",
        ]
        self.hint_label.setText("　".join(parts))

        # 空画布（未打开 / 已关闭任务）提示：随当前绑定更新，不写死默认键。
        # 分屏版把两个快捷键拆成两行——半栏较窄，整行会在"打开漫画文件夹"中间折行。
        open_key = d(kb.get("open_psd", "Ctrl+O"))
        folder_key = d(kb.get("open_folder", "Ctrl+Shift+O"))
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
        self.action_open_psd.setText(f"打开 PSD ({d(kb.get('open_psd', 'Ctrl+O'))})")
        self.action_open_folder.setText(f"打开文件夹 ({d(kb.get('open_folder', 'Ctrl+Shift+O'))})")
        self.action_close.setText(f"关闭任务 ({d(kb.get('close_task', 'Ctrl+W'))})")
        self.action_save.setText(f"保存 ({d(kb.get('save_task', 'Ctrl+S'))})")
        self.action_report.setText(f"生成返修单 ({d(kb.get('generate_report', 'Ctrl+R'))})")
        self.action_redraw.setText(f"红框模式 ({d(kb.get('redraw_mode', 'R'))})")
        self._update_compare_action_text()

    # -- 问题类型方案（当前方案读取 / 回退解析） ---------------------------

    def _active_scheme_types(self) -> List[dict]:
        """当前方案的类型列表（顺序即问题弹窗下拉顺序）。"""
        record = self.scheme_store.get(self.settings.issue_scheme)
        if record is None or not record.usable:
            return []
        return [dict(item) for item in record.types]

    def _issue_type_names(self) -> List[str]:
        return [str(item.get("name", "")) for item in self._active_scheme_types()]

    def _issue_key_map(self) -> dict:
        return {
            str(item.get("name", "")): str(item.get("key", "") or "")
            for item in self._active_scheme_types()
        }

    def _scheme_has_core_conflict(self, record) -> bool:
        """方案与当前核心快捷键是否存在冲突（只看涉及问题类型的冲突条目）。"""
        conflicts = shortcut_conflicts(self.settings.keybindings, record.types)
        return any(
            any(kind == "问题类型" for kind, _label in names)
            for names in conflicts.values()
        )

    def _resolve_active_scheme(self) -> str:
        """解析可用的当前方案（Q26b/Q45/Q49）：不可用/冲突回退默认官方方案。"""
        requested = self.settings.issue_scheme
        resolved = self.scheme_store.resolve_active(
            requested, self._scheme_has_core_conflict
        )
        if resolved != requested:
            log.warning(
                "当前问题类型方案「%s」不可用或与核心快捷键冲突，回退为「%s」",
                requested, resolved,
            )
        return resolved

    # ================================================================= 快捷键

    def _rebuild_shortcuts(self) -> None:
        for sc in self._shortcuts:
            sc.setParent(None)
            sc.deleteLater()
        self._shortcuts = []

        kb = self.settings.keybindings

        def bind(key: str, slot, guard=None):
            seq = self._parse_seq(key)
            if seq is None:
                return
            sc = QShortcut(seq, self)
            sc.setContext(Qt.ShortcutContext.WindowShortcut)

            def handler():
                if guard is not None and not guard():
                    return
                slot()

            sc.activated.connect(handler)
            # 同一序列被绑定多次时 Qt 判定为歧义：activated 不触发，
            # 只发 activatedAmbiguously（表现就是"按键完全没反应"）。
            # 这里给出明确提示，否则用户无从知道是哪个键跟谁撞了。
            sc.activatedAmbiguously.connect(
                lambda s=seq.toString(): self._on_ambiguous_shortcut(s)
            )
            self._shortcuts.append(sc)

        # 单键快捷键在文本输入框聚焦时不触发（问题类型、自动框选等）
        issue_guard = self._focus_not_text_input

        bind(kb.get("prev_psd", "Up"), self.prev_psd)
        bind(kb.get("next_psd", "Down"), self.next_psd)
        bind(kb.get("prev_layer", "Left"), self.prev_layer)
        bind(kb.get("next_layer", "Right"), self.next_layer)
        bind(kb.get("pass_layer", "Return"), self.mark_pass)
        bind(kb.get("fail_layer", "/"), self.mark_fail)
        bind(kb.get("toggle_compare", "Space"), self.toggle_compare)
        bind(kb.get("cancel_operation", "Esc"), self.cancel_operation)
        bind(kb.get("save_task", "Ctrl+S"), self.save_task)
        bind(kb.get("custom_comment", "Ctrl+Return"), self._on_custom_comment)
        bind(kb.get("redraw_mode", "R"), self.toggle_redraw_mode)
        # 自动框选：仅在拖框模式下生效（否则给提示，见 auto_box_current_layer）
        bind(kb.get("auto_box", "A"), self.auto_box_current_layer, guard=issue_guard)
        # 工具栏/菜单上标注的这三个也必须真的绑定（历史缺陷：只印了提示文本，
        # 没绑 QShortcut，按下去没有任何反应）
        bind(kb.get("open_psd", "Ctrl+O"), self.open_psd_dialog)
        bind(kb.get("open_folder", "Ctrl+Shift+O"), self.open_folder_dialog)
        bind(kb.get("close_task", "Ctrl+W"), self.close_task)
        bind(kb.get("generate_report", "Ctrl+R"), self.generate_report_dialog)

        # 问题类型快捷键：来自当前方案；文本输入框聚焦时不触发
        for item in self._active_scheme_types():
            key = item.get("key", "")
            name = item["name"]
            if key:
                bind(key, lambda n=name: self._on_issue_key(n), guard=issue_guard)

        self._warn_shortcut_conflicts()
        self._update_shortcut_hints()
        self._update_issue_panel_shortcuts()

    def _shortcut_conflict_text(self, seq: str) -> str:
        """该序列撞车的动作名（用于提示），无冲突返回空串。"""
        conflicts = shortcut_conflicts(
            self.settings.keybindings,
            self._active_scheme_types(),
        )
        names = conflicts.get(normalize_key(seq))
        if not names:
            return ""
        return " ／ ".join(f"{kind}：{label}" for kind, label in names)

    def _on_ambiguous_shortcut(self, seq: str) -> None:
        """歧义快捷键被按下：明确告诉用户撞在哪，而不是静默无反应。"""
        detail = self._shortcut_conflict_text(seq)
        msg = (
            f"快捷键 {seq} 被绑定到多个动作，已失效：{detail}"
            if detail
            else f"快捷键 {seq} 存在歧义，未能触发（请在设置中重新绑定）"
        )
        log.warning("%s", msg)
        self.statusBar().showMessage(msg, 6000)

    def _warn_shortcut_conflicts(self) -> None:
        """启动/改绑后检查一遍冲突，冲突则提示（不静默失效）。"""
        conflicts = shortcut_conflicts(
            self.settings.keybindings,
            self._active_scheme_types(),
        )
        if not conflicts:
            return
        detail = "；".join(
            f"{seq}（" + " ／ ".join(f"{kind}：{label}" for kind, label in names) + "）"
            for seq, names in sorted(conflicts.items())
        )
        log.warning("快捷键冲突：%s", detail)
        self.statusBar().showMessage(
            f"⚠ 快捷键冲突，按下不会有反应：{detail}（可在 设置 →「设置快捷键…」中改绑）",
            10000,
        )

    def _update_issue_panel_shortcuts(self) -> None:
        """问题面板按钮动态显示当前绑定（需求 §30）。"""
        kb = self.settings.keybindings
        d = self._display_key
        bindings = {
            "pass": d(kb.get("pass_layer", "Return")),
            "fail": d(kb.get("fail_layer", "/")),
            "redraw": d(kb.get("redraw_mode", "R")),
            "auto_box": d(kb.get("auto_box", "A")),
            "custom": d(kb.get("custom_comment", "Ctrl+Return")),
            "cancel": d(kb.get("cancel_operation", "Esc")),
        }
        tips = [f"问题类型快捷键（方案：{self.settings.issue_scheme}）："]
        for item in self._active_scheme_types():
            key = item.get("key", "")
            if key:
                tips.append(f"{key}　{item['name']}")
        tips.append(f"{bindings['custom']}　自定义批注")
        tips.append(f"{bindings['cancel']}　取消拖框")
        self.issue_panel.set_shortcut_labels(bindings, "\n".join(tips))

    @staticmethod
    def _parse_seq(key: str) -> Optional[QKeySequence]:
        if not key:
            return None
        seq = QKeySequence(key)
        if not seq.isEmpty():
            return seq
        if len(key) == 1:
            ch = key[0]
            mapping = {
                "/": QKeySequence(Qt.Key.Key_Slash),
                "\\": QKeySequence(Qt.Key.Key_Backslash),
                "`": QKeySequence(Qt.Key.Key_QuoteLeft),
            }
            if ch in mapping:
                return mapping[ch]
            if ch.isalnum():
                return QKeySequence(ch.upper())
        log.warning("无法解析快捷键：%r", key)
        return None

    def _focus_widget(self):
        return QApplication.focusWidget()

    def _focus_not_text_input(self) -> bool:
        w = self._focus_widget()
        if w is None:
            return True
        return type(w).__name__ not in _TEXT_INPUT_TYPES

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
        self._start_load("single", path, force_fresh=False)

    def open_folder(self, folder: Path) -> None:
        self._start_load("folder", folder, force_fresh=False)

    # -- 后台加载（扫描/验证/解析均在工作线程，UI 显示进度，防止假死） ----

    @staticmethod
    def _selection_progress_path(mode: str, path: Path) -> Path:
        if mode == "single":
            return progress_path_for_single(path)
        return progress_path_for_folder(path)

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

    def _open_picker_for_current_mode(self) -> None:
        if self._load_mode == "single":
            self.open_psd_dialog()
        else:
            self.open_folder_dialog()

    def _start_load(self, mode: str, path: Path, force_fresh: bool = False) -> None:
        if self._loader is not None and self._loader.isRunning():
            return
        self._compare.interrupt()
        self._load_mode = mode
        self._load_path = Path(path)

        worker = TaskLoadWorker(
            mode, path,
            recursive=self.settings.recursive_scan,
            force_fresh=force_fresh,
            layer_cache=self._layer_cache,
            collect_failures=self.settings.experimental_mismatch_recovery,
        )
        dialog = QProgressDialog("准备…", "取消", 0, 1, self)
        dialog.setWindowTitle("打开任务")
        dialog.setWindowModality(Qt.WindowModality.WindowModal)
        dialog.setMinimumDuration(0)
        dialog.setMinimumWidth(460)
        dialog.setAutoClose(True)
        # autoReset 会在值到达 100% 时触发 reset 并连带 canceled 信号，
        # 由 _close_load_ui 统一关闭，无需自动重置。
        dialog.setAutoReset(False)

        worker.progress.connect(self._on_load_progress)
        worker.succeeded.connect(self._on_load_finished)
        worker.failed.connect(self._on_load_failed)
        dialog.canceled.connect(worker.request_cancel)

        self._loader = worker
        self._load_dialog = dialog
        self.action_open_psd.setEnabled(False)
        self.action_open_folder.setEnabled(False)
        dialog.show()
        worker.start()

    def _on_load_progress(self, done: int, total: int, message: str) -> None:
        dialog = self._load_dialog
        if dialog is None:
            return
        dialog.setMaximum(max(total, 1))
        dialog.setValue(min(done, total))
        # 模态进度框的 setValue 内部会 pump 事件循环，可能重入导致对话框
        # 已被关闭（self._load_dialog 置 None），需复查后再更新文案。
        if self._load_dialog is dialog:
            dialog.setLabelText(message)

    def _close_load_ui(self) -> None:
        self.action_open_psd.setEnabled(True)
        self.action_open_folder.setEnabled(True)
        if self._load_dialog is not None:
            self._load_dialog.close()
            self._load_dialog.deleteLater()
            self._load_dialog = None
        if self._loader is not None:
            self._loader.deleteLater()
            self._loader = None

    def _on_load_failed(self, message: str) -> None:
        self._close_load_ui()
        QMessageBox.critical(self, "打开失败", f"加载任务时发生错误：\n{message}")

    def _on_recovery_failed(self, message: str) -> None:
        self._close_load_ui()
        QMessageBox.warning(
            self,
            "恢复失败",
            "恢复任务失败，原进度文件未改动。\n\n"
            f"原因：{message}",
        )

    def _on_load_finished(self, result) -> None:
        self._close_load_ui()
        kind = result.kind

        if kind == KIND_CANCELLED:
            self.statusBar().showMessage("已取消打开", 3000)
            return
        if kind == KIND_NO_FILES:
            QMessageBox.information(self, "打开文件夹", "该文件夹中没有找到 PSD 文件。")
            return
        if kind == KIND_TASK_FILE_ERROR:
            self._handle_task_file_error(result)
            return
        if kind == KIND_MISMATCH:
            if self.settings.experimental_mismatch_recovery and result.task is not None:
                self._handle_experimental_mismatch(result)
            else:
                self._handle_legacy_mismatch(result)
            return

        # KIND_OK：恢复或新建成功
        if result.rebind and not self._strong_rebind_warning():
            return

        is_recovery = bool(result.recovery_action)
        if is_recovery:
            # 实验性恢复成功后：更新 source 并以原子写入落盘恢复后的任务
            result.task.source = str(self._load_path.resolve())
            progress = self._selection_progress_path(self._load_mode, self._load_path)
            try:
                persistence.save_task(result.task, progress)
            except OSError as exc:
                log.exception("恢复后的任务文件写入失败：%s", progress)
                QMessageBox.critical(
                    self,
                    "恢复失败",
                    "恢复后的任务文件写入失败，未打开任务，原进度文件保持不变。\n\n"
                    f"原因：{exc}",
                )
                return

        self._attach_task(
            result.task,
            result.base_dir,
            layer_ids_by_file=result.layer_ids_by_file,
            layer_names_by_file=result.layer_names_by_file,
            docs=result.docs,
        )
        self.recent_manager.add(self._load_path)
        self._rebuild_recent_menu()
        if result.file_errors:
            QMessageBox.warning(
                self,
                "部分 PSD 无法读取",
                "以下文件解析失败，已跳过：\n" + "\n".join(result.file_errors),
            )
        if is_recovery and result.recovery_action == ACTION_IGNORE_DIFFERENCES:
            self._show_ignored_differences_warning(result.ignored_failures)

    def _handle_legacy_mismatch(self, result) -> None:
        """开关关闭：保持原有 QMessageBox 三选项流程（备份失败已改为中止）。"""
        reselect_file = self._load_mode == "single"
        if self._ask_discard_or_reselect(
            "进度文件验证失败", result.reason, reselect_file
        ):
            progress = self._selection_progress_path(self._load_mode, self._load_path)
            if not self._backup_progress_or_warn(progress):
                return
            self._start_load(self._load_mode, self._load_path, force_fresh=True)

    def _handle_experimental_mismatch(self, result) -> None:
        """开关开启：自定义详情对话框，提供两个实验性恢复选项。"""
        dialog = MismatchRecoveryDialog(result.reason, result.failures, self)
        dialog.exec()
        action = dialog.chosen_action
        if action == MismatchRecoveryDialog.ACTION_RESELECT:
            self._open_picker_for_current_mode()
            return
        if action == MismatchRecoveryDialog.ACTION_ABANDON:
            progress = self._selection_progress_path(self._load_mode, self._load_path)
            if not self._backup_progress_or_warn(progress):
                return
            self._start_load(self._load_mode, self._load_path, force_fresh=True)
            return
        if action in (
            MismatchRecoveryDialog.ACTION_CLEAR_FAILED,
            MismatchRecoveryDialog.ACTION_IGNORE_DIFFERENCES,
        ):
            self._start_recovery(result, action)

    def _handle_task_file_error(self, result) -> None:
        """进度文件本身无法读取：三选项，不提供实验性恢复。"""
        action = self._ask_task_file_error_action(result.reason)
        if action == "reselect":
            self._open_picker_for_current_mode()
        elif action == "backup_new":
            progress = self._selection_progress_path(self._load_mode, self._load_path)
            if not self._backup_progress_or_warn(progress):
                return
            self._start_load(self._load_mode, self._load_path, force_fresh=True)

    def _ask_task_file_error_action(self, reason: str) -> str:
        """进度文件读取失败弹窗；返回 reselect / backup_new / cancel。"""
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
            return "reselect"
        if clicked is backup_btn:
            return "backup_new"
        return "cancel"

    def _start_recovery(self, result, action: str) -> None:
        """启动实验性恢复：先备份旧进度，再后台重建并解析。"""
        if self._loader is not None and self._loader.isRunning():
            return
        progress = self._selection_progress_path(self._load_mode, self._load_path)
        if not self._backup_progress_or_warn(progress):
            return
        self._compare.interrupt()
        worker = TaskRecoveryWorker(
            self._load_mode,
            self._load_path,
            action,
            result.task,
            failures=result.failures,
            recursive=self.settings.recursive_scan,
            layer_cache=self._layer_cache,
        )
        dialog = QProgressDialog("准备恢复…", "取消", 0, 1, self)
        dialog.setWindowTitle("恢复任务")
        dialog.setWindowModality(Qt.WindowModality.WindowModal)
        dialog.setMinimumDuration(0)
        dialog.setMinimumWidth(460)
        dialog.setAutoClose(True)
        dialog.setAutoReset(False)

        worker.progress.connect(self._on_load_progress)
        worker.succeeded.connect(self._on_load_finished)
        worker.failed.connect(self._on_recovery_failed)
        dialog.canceled.connect(worker.request_cancel)

        self._loader = worker
        self._load_dialog = dialog
        self.action_open_psd.setEnabled(False)
        self.action_open_folder.setEnabled(False)
        dialog.show()
        worker.start()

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

    def _ask_discard_or_reselect(self, title: str, reason: str, reselect_file: bool) -> bool:
        """验证失败：禁止恢复（需求 §7.6），询问用户重新选择或放弃进度。"""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(title)
        box.setText(f"进度文件与当前选择不匹配，禁止恢复原监制状态（需求 §7.6）。\n\n{reason}")
        reselect_btn = box.addButton("重新选择", QMessageBox.ButtonRole.ActionRole)
        box.addButton("放弃进度，新建任务", QMessageBox.ButtonRole.DestructiveRole)
        box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        clicked = box.clickedButton()
        if clicked is reselect_btn:
            if reselect_file:
                self.open_psd_dialog()
            else:
                self.open_folder_dialog()
            return False
        return clicked.text() == "放弃进度，新建任务"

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

    def _attach_task(
        self,
        task: TaskState,
        base_dir: Path,
        layer_ids_by_file=None,
        layer_names_by_file=None,
        docs=None,
    ) -> None:
        """绑定任务并打开。

        后台加载时传入预扫描的图层数据与文档；未提供时同步兜底扫描。
        """
        self.task = task
        self._base_dir = base_dir.resolve()
        self._docs = dict(docs) if docs is not None else {}
        self._layer_ids_by_file = (
            dict(layer_ids_by_file) if layer_ids_by_file is not None else {}
        )
        self._layer_names_by_file = (
            dict(layer_names_by_file) if layer_names_by_file is not None else {}
        )
        self._current_file = ""
        self._current_index = -1

        # 打开时任务若已完成，视为「已提示过」：不因重新打开而自动生成返修单
        # （需要时按 Ctrl+R 手动生成）
        self._completion_announced = False

        # 兜底：补齐未扫描的 PSD 图层树（每个 PSD 只解析一次，需求 §59）
        for record in task.files:
            rel = record.relative_path
            if rel in self._layer_ids_by_file:
                continue
            try:
                doc = self._ensure_doc(rel)
                if doc is None:
                    log.warning("跳过无法解析的 PSD：%s", rel)
                    continue
                self._layer_ids_by_file[rel] = [info.id for info in doc.layers]
                self._layer_names_by_file[rel] = [info.name for info in doc.layers]
            except (PSDReadError, OSError) as exc:
                log.warning("解析失败 %s：%s", rel, exc)

        self._completion_announced = self._all_reviewed()

        self.file_panel.set_task_info(task.task_name, task.task_type)
        self.file_panel.set_files([r.relative_path for r in task.files])
        self._preload_targets.clear()
        self._extra_targets.clear()
        self._pending_qimages.clear()
        self._preload_scheduled = False
        self._update_preload_label()

        rel = task.current_file
        if rel not in self._layer_ids_by_file:
            rel = next(iter(self._layer_ids_by_file), "")
        if rel:
            self._request_open_file(rel, restore=True)
        self._refresh_all_panels()
        self._mark_dirty(save_immediately=False)
        # 布局完成后重新定位一次（窗口尺寸此时才确定）；自动定位关闭时这一步
        # 改算「整页视角」，见 _reposition_after_layout。
        QTimer.singleShot(0, self._reposition_after_layout)
        self.viewer.setFocus()
        log.info("任务已加载：%s（%s）", task.task_name, task.task_type)

    # ================================================================= 关闭任务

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
        if self.task is None:
            return
        name = self.task.task_name

        # 后台仍在读任务数据的 worker（返修单 / 编号检查）：先取消并等待，
        # 避免它们回调到已经清空的窗口状态（与 closeEvent 同一策略）
        for worker in (self._report_worker, self._numbering_worker):
            if worker is not None and worker.isRunning():
                worker.request_cancel()
                worker.wait(5000)

        self._autosave_timer.stop()
        if not self.save_task():
            QMessageBox.warning(
                self,
                "关闭当前任务",
                "任务保存失败，已取消关闭以免丢失监制进度。\n"
                "请检查磁盘空间 / 文件权限后重试。\n\n"
                f"原因：{self._save_error}",
            )
            return

        # 交互状态复位：停对比（回 Original）→ 退出拖框/待标注
        self._compare.interrupt()
        self.viewer.cancel_pending()
        self.action_redraw.setChecked(False)

        # 预加载：作废队列与在途请求（后台线程只读已创建文档，清空 _docs 后空转）
        self._preload.set_preloads([], [])
        self._preload.cancel_open()
        self._pending_open = None
        self._open_restore = False
        self._close_open_progress()

        # 任务数据与缓存（重载荷释放：见 _release_task_data）
        self._release_task_data()

        # 画布与面板回到初始空态
        self.viewer.set_document(None)
        self.viewer.set_issues([])
        self.viewer.set_layer_outline(None)
        self.viewer.set_source(SOURCE_MERGED)
        camera = self.viewer.camera
        camera.center_x = camera.center_y = 0.0
        camera.zoom = 1.0
        self.zoom_label.setText("缩放：100%")

        self.file_panel.clear()
        self.layer_panel.set_layers([])
        self.stats_panel.clear()
        self.issue_panel.clear()

        self._update_preload_label()          # 清空状态栏两阶段提示
        self._update_save_label(initial=True)
        self._refresh_enabled_state()
        self._refresh_title()
        self.viewer.setFocus()
        self.statusBar().showMessage("已关闭当前任务", 3000)
        log.info("任务已关闭：%s", name)

    def _release_task_data(self) -> None:
        """释放与当前任务绑定的全部重载荷，回到「无任务」数据态。

        为什么单独抽一个方法
        --------------------
        窗口关闭（closeEvent）过去只停线程 + 存盘，**没有释放文档与图层像素
        缓存**：实测每关一个窗口常驻内存只涨不落（真实尺寸 PSD 下约 110 MB/
        窗口），开着多个任务或反复开关窗口会持续积累，最终把进程撑爆。
        这里与 close_task() 共用同一段释放逻辑，保证「关任务」和「关窗口」
        两条路径的释放行为不会再次分叉。

        释放对象（都是随任务生命周期存在的重载荷）：
        - _docs：每份 PSDDocument 持有 merged / 背景 numpy（全分辨率）；
        - _layer_cache：图层像素 LRU（全分辨率 RGBA）；
        - _pending_qimages：预加载预生成的 QImage；
        - 以及各查询表 / 预加载调度状态。

        幂等：无任务时调用无副作用；`task` 本身只置 None，任务文件不动
        （落盘由调用方负责，见 close_task 的「先落盘再关闭」）。
        """
        # 先开启缓存新一代：预加载线程可能仍持有旧文档并在途写入像素，
        # 递增代次后这些迟到写入会被丢弃，不会在 clear() 之后重新长回来。
        self._layer_cache.begin_release()
        self.task = None
        self._base_dir = None
        self._current_file = ""
        self._current_index = -1
        self._docs.clear()
        self._layer_ids_by_file.clear()
        self._layer_names_by_file.clear()
        self._layer_cache.clear()
        self._warned_no_composite.clear()
        self._pending_qimages.clear()
        self._preload_targets.clear()
        self._extra_targets.clear()
        self._keep_set.clear()
        self._evict_pending.clear()
        self._evict_timer.stop()
        self._evict_retries = 0
        self._pinned_bg_key = None
        self._preload_scheduled = False
        self._completion_announced = False

    # ================================================================= 文档管理

    def _ensure_doc(self, rel: str) -> Optional[PSDDocument]:
        if self._base_dir is None:
            return None
        doc = self._docs.get(rel)
        if doc is None:
            # 保留窗口之外的页不得因「迟到的预加载」重新住留：预加载线程
            # 在切页后仍可能为旧页请求文档，若无条件重建就会把刚被驱逐的
            # 文档对象重新塞回 _docs（真实尺寸下每份都很大）。
            # 需要时后续正常打开路径会重新创建，不影响功能。
            if self._preload_scheduled and rel not in self._keep_set:
                if rel != self._current_file:
                    return None
            try:
                doc = PSDDocument(self._base_dir / rel, layer_cache=self._layer_cache)
            except PSDReadError:
                log.exception("无法读取该 PSD 文件：%s", rel)
                return None
            self._docs[rel] = doc
        return doc

    @property
    def current_doc(self) -> Optional[PSDDocument]:
        return self._docs.get(self._current_file)

    def _is_zero_layer_file(self, rel: str) -> bool:
        """该 PSD 是否「0 图层文件」（解析成功，但 PSD 里没有任何图层）。

        必须与「解析失败」区分开：读不出来的文件根本不在
        `_layer_ids_by_file` 里，不能跟着一起算通过。0 图层文件没有可监制
        的内容，按需求 §88 直接算通过（左侧文件列表 ✓），
        图层区改显示说明文字（见 LayerPanel.ZERO_LAYER_PLACEHOLDER）；
        只是显示口径，**不写任何图层状态**，任务文件不受影响。
        """
        return rel in self._layer_ids_by_file and not self._layer_ids_by_file[rel]

    # ================================================================= 导航（需求 §11～§13）

    def _on_file_activated(self, index: int) -> None:
        if self.task is None or self._updating_panels:
            return
        if 0 <= index < len(self.task.files):
            rel = self.task.files[index].relative_path
            if rel != self._current_file:
                self._switch_file(rel)

    def _switch_file(self, rel: str) -> None:
        self._compare.interrupt()
        self._request_open_file(rel, restore=False)

    def _request_open_file(self, rel: str, restore: bool) -> None:
        """打开文件入口：merged 与目标图层均已预热走快路径；
        否则交后台线程 + 进度框（UI 不冻结）。

        快速连续切换时，新请求会替换未处理的旧请求（见 PreloadWorker）。
        """
        # 先把保留窗口切到目标页：_ensure_doc 会拒绝为窗口外页面重建文档
        # （防迟到的预加载把已驱逐的大文档塞回来），所以顺序不能反。
        if self.task is not None:
            self._keep_set = self._window_keep_set(rel)
        doc = self._ensure_doc(rel)
        if doc is None:
            QMessageBox.warning(self, "打开 PSD", f"无法读取该 PSD 文件：{rel}")
            return
        self._open_restore = restore
        index = self._choose_layer_index(rel, restore)
        layer_id = ""
        if index is not None:
            ids = self._layer_ids_by_file.get(rel, [])
            if index < len(ids):
                layer_id = ids[index]
        # 快路径：merged 已缓存 且 目标图层像素已预热
        #（否则 visual_bounds 会在 UI 线程提取像素造成半秒级卡顿）
        if doc.has_merged() and self._target_layer_warm(doc, layer_id):
            self._open_file_internal(rel, restore)
            self._refresh_all_panels()
            self._mark_dirty()
            self.viewer.setFocus()
            self._schedule_preloads(rel)
            return
        # 未预热：后台提取 + 非模态忙碌进度框（不阻塞继续切换）
        self._pending_open = (rel, "file")
        self._preload.submit_open(rel, layer_id if self._layers_need_warm() else "")
        self._show_open_progress(rel)

    def _layers_need_warm(self) -> bool:
        """图层视觉边界是否需要预热（阶段 B 的"图层"部分）。

        快速定位模式（``POSITION_FAST``）只读 PSD 图层原始框，**永远不需要**
        视觉边界 —— 这里返回 False，让预热队列只做背景图、切图层走同步路径。
        与"图像预加载"无关：merged / bg 的预取照旧（那是显示与对比的必需品）。
        """
        return self.settings.position_mode != POSITION_FAST

    def _layer_ready(self, info) -> bool:
        """该图层现在能否直接定位（无需在 UI 线程解像素）。"""
        return not self._layers_need_warm() or info.has_visual_bounds()

    def _target_layer_warm(self, doc: PSDDocument, layer_id: str) -> bool:
        """目标图层的视觉边界是否已计算（无需 UI 线程提取像素）。"""
        if not self._layers_need_warm():
            return True
        if not layer_id:
            return True
        info = doc.layer_by_id(layer_id)
        return info is None or info.has_visual_bounds()

    def _choose_layer_index(self, rel: str, restore: bool) -> Optional[int]:
        """目标图层选择（需求 §13）：restore 用上次位置；
        否则优先第一个未监制，全部完成则回上次位置。"""
        layer_ids = self._layer_ids_by_file.get(rel, [])
        if not layer_ids:
            return None
        if restore:
            index = None
            if self.task and self.task.current_layer in layer_ids:
                index = layer_ids.index(self.task.current_layer)
            if index is None:
                index = navigator.first_unreviewed_index(
                    layer_ids, self.task.reviews, rel
                )
            return 0 if index is None else index
        index = navigator.first_unreviewed_index(layer_ids, self.task.reviews, rel)
        if index is None:
            index = None
            if self.task and self.task.current_layer in layer_ids:
                index = layer_ids.index(self.task.current_layer)
            return 0 if index is None else index
        return index

    def _open_file_internal(self, rel: str, restore: bool) -> None:
        """打开 PSD 并选择图层（快路径：图像已缓存，需求 §12、§13）。

        文档对象可能已被内存策略驱逐（窗口外），此处惰性重建。
        """
        doc = self._ensure_doc(rel)
        if doc is None:
            QMessageBox.warning(self, "打开 PSD", f"无法读取该 PSD 文件：{rel}")
            return
        self._current_file = rel
        self._pin_current_bg()
        self.viewer.set_document(doc)
        self.viewer.set_source(SOURCE_MERGED)
        # 注入后台预热好的显示图像（首帧免 QImage 转换，消除切换卡顿）
        warm_images = self._pending_qimages.pop(rel, None)
        if warm_images:
            if warm_images.get("merged") is not None:
                self.viewer.inject_qimage(doc, SOURCE_MERGED, warm_images["merged"])
            if warm_images.get("bg") is not None:
                self.viewer.inject_qimage(doc, SOURCE_BG, warm_images["bg"])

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

        layer_ids = self._layer_ids_by_file.get(rel, [])
        placeholder = ZERO_LAYER_PLACEHOLDER if self._is_zero_layer_file(rel) else ""
        self.layer_panel.set_layers(
            self._layer_names_by_file.get(rel, []), placeholder=placeholder
        )

        if not layer_ids:
            # 0 图层文件（需求 §88）：没有图层 → 没有定位目标，用**画布**兜底，
            # 一律摆成整页视角。**不看「自动定位与缩放」开关**：这类页唯一的视角
            # 就是整页，开关在这里没有可切换的对象（见 docs/自动定位开关_技术设计.md）。
            self._current_index = -1
            self.viewer.set_issues(self._viewer_issues())
            self._refresh_viewer_outline()
            self._fit_page_view()
            return

        index = self._choose_layer_index(rel, restore)
        # 打开 / 翻页的**第一帧**：开关开着 → 定位到当前图层；关着 → 不定位，
        # 改由下面 _fit_page_view() 把画布摆到「整页视角」（只写一次相机，不抖）。
        auto = self.settings.auto_locate
        self._select_layer_internal(index, auto_position=auto)
        if not auto:
            self._fit_page_view()
        # 文件与图层都落定后再刷新方向键：_switch_file 是异步的，"刚设置
        # _current_file"那一刻任务/图层状态还没确定，早刷新会算出错误的上/下边界。
        self._refresh_nav_pad()

    # -- 预加载与异步打开（大 PSD 切换不卡顿） -----------------------------

    def _on_preload_done(self, rel: str, kind: str, ok: bool, images=None) -> None:
        if images and (rel in self._keep_set or rel == self._current_file):
            # 被驱逐文档的在途结果不再入池（避免窗口外残留）
            # 重插字典键保持「最近预生成」序，供配额驱逐按最久未用挑选
            slot = self._pending_qimages.pop(rel, {})
            for source in ("merged", "bg"):
                if images.get(source) is not None:
                    slot[source] = images[source]
            if slot:
                self._pending_qimages[rel] = slot
                self._trim_bg_qimages()
        # 预加载目标告一段落：重试被 io 锁推迟的驱逐
        self._drain_pending_evictions()
        if kind == KIND_PRELOAD:
            # 阶段 A（merged）完成：切换文件已可用
            self._preload_targets.discard(rel)
            self._update_preload_label()
            return
        if kind == KIND_EXTRA:
            # 阶段 B（背景图/目标图层像素）完成
            self._extra_targets.discard(rel)
            self._update_preload_label()
            if rel == self._current_file:
                self._pin_current_bg()   # bg id 此刻已解析，补钉当前页
                # 左右并排左栏在等 bg：到达后注入并重绘（从 merged 切到原图）。
                # 不在 paint 里触发提取，避免打开大图时 UI 线程卡 0.3～1s。
                doc = self.current_doc
                bg_image = images.get("bg") if images else None
                if (
                    self.viewer.split_mode
                    and doc is not None
                    and bg_image is not None
                ):
                    self.viewer.inject_qimage(doc, SOURCE_BG, bg_image)
            return
        # open 结果：统一按单一 pending 标记分派（文件 / 图层），过期结果丢弃
        pending = self._pending_open
        if pending is None or pending[0] != rel:
            return
        self._pending_open = None
        self._close_open_progress()
        if pending[1] == "layer":
            _, _, index = pending
            if ok and self.current_doc is not None:
                self._select_layer_internal(index)
                self._refresh_layer_selection()
                self._mark_dirty()
                # 慢路径也把焦点还给画布：与快路径（_request_layer_switch
                # 命中已预热边界）保持一致。进度框是非模态的，关闭后焦点
                # 可能停在按钮上，单键快捷键（Enter/Space/←→）就按不动了。
                self.viewer.setFocus()
            return
        # 文件打开
        if not ok:
            QMessageBox.warning(self, "打开 PSD", f"无法读取该 PSD 文件：{rel}")
            return
        self._open_file_internal(rel, self._open_restore)
        self._refresh_all_panels()
        self._mark_dirty()
        self.viewer.setFocus()
        self._schedule_preloads(rel)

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

    def _on_open_progress_cancelled(self) -> None:
        self._preload.cancel_open()
        self._pending_open = None
        self._close_open_progress()
        self.statusBar().showMessage("已取消打开", 3000)

    def _window_keep_set(self, rel: str) -> set:
        """以 rel 为当前页的驱逐保留窗口 = 当前页 + 全部邻域（与预热范围同源）。

        与 _current_keep_set 的区别：那个以「已生效」的 _current_file 为准，
        这个接受调用方指定的目标页——切页时必须**先**用目标页刷新窗口，
        否则目标页会被当成窗口外页面拒绝创建（见 _ensure_doc 的迟到预加载防护）。
        """
        if self.task is None:
            return set()
        order = [r.relative_path for r in self.task.files]
        try:
            i = order.index(rel)
        except ValueError:
            return {rel}
        return {
            order[i + d]
            for d in preload_window_offsets()
            if 0 <= i + d < len(order)
        }

    def _schedule_preloads(self, rel: str) -> None:
        """预加载当前文件邻域（后 3 个 + 前 1 个），并回收窗口外大图内存。

        两阶段队列（见 PreloadWorker）：
        - 阶段 A：候选文件的 merged image（切换关键路径，优先铺开）；
        - 阶段 B：背景图（自动对比用）+ 目标图层像素（定位缩放用），
          当前文件优先。
        """
        if self.task is None:
            return
        order = [r.relative_path for r in self.task.files]
        try:
            i = order.index(rel)
        except ValueError:
            return
        # 邻域（平台分档，见 config/settings.preload_window_offsets）：
        # 桌面 = 后 3 + 前 1；Android = 后 1 + 前 1。
        offsets = preload_window_offsets()
        candidates: List[str] = [
            order[i + d]
            for d in offsets
            if d != 0 and 0 <= i + d < len(order)
        ]
        # 驱逐保留窗口 = 当前页 + 全部邻域（与预热范围同源）
        keep = self._window_keep_set(rel)

        def target_layer_of(target_rel: str) -> str:
            index = self._choose_layer_index(target_rel, restore=False)
            if index is None:
                return ""
            ids = self._layer_ids_by_file.get(target_rel, [])
            return ids[index] if index < len(ids) else ""

        merged_jobs: List[Tuple[str, str]] = []
        extra_jobs: List[Tuple[str, str]] = []
        # 当前文件与邻域文件：后台预热背景图 + 全部图层的视觉边界
        #（任意文件的任意 ←→ 图层切换免等待）；已完成的部分跳过，
        # 避免重复排队。流式加载/驱逐后窗口内邻域文档可能缺失，
        # 此处惰性创建保证预加载覆盖（否则新邻居永不入队，切换必走慢路径）。
        # 快速定位模式（Android 默认）只补背景图：图层视觉边界永远不算，
        # 任务里的 layer_id 传空串即可（PreloadWorker._warm_layer("") 直接返回，
        # 预加载代码本身零改动）；merged / bg 的预取照旧，不受定位模式影响。
        for c in [rel, *candidates]:
            doc = self._docs.get(c)
            if doc is None:
                doc = self._ensure_doc(c)
                if doc is None:
                    continue
            if not doc.has_merged():
                merged_jobs.append((c, target_layer_of(c)))
            warm_spec = self._extra_warm_spec(doc)
            if warm_spec is not None:
                extra_jobs.append((c, warm_spec))

        self._preload_targets = {r for r, _ in merged_jobs}
        self._extra_targets = {r for r, _ in extra_jobs}
        self._keep_set = keep
        self._preload.set_preloads(merged_jobs, extra_jobs)
        self._preload_scheduled = True
        self._update_preload_label()

        # 内存策略：释放窗口外文档的 merged/bg 与预热显示图
        #（图层树与 LRU 保留）。release_images 非阻塞：后台仍在
        # 提取的文档自动跳过，下轮再回收。
        for r in order:
            if r in keep:
                continue
            doc = self._docs.get(r)
            if doc is not None:
                doc.release_images()
            self._pending_qimages.pop(r, None)
        # 内存策略：窗口外完整文档对象驱逐（psd-tools 结构 ≈ 文件大小，
        # 是最大的随书增长内存池）。驱逐后重看时 _ensure_doc 惰性重建。
        self._evict_outside_window(keep)

    def _extra_warm_spec(self, doc: PSDDocument) -> Optional[str]:
        """阶段 B 该给这个文档排什么任务（None = 不需要排队）。

        - ``WARM_ALL``：视觉定位模式且图层边界还没算过 → 背景图 + 全部图层；
        - ``""``：只需背景图（快速定位模式，或图层已预热完但 bg 还没有）；
        - ``None``：背景图与图层都齐了。

        返回值直接作为预加载任务的 ``layer_id``：空串会命中
        ``PreloadWorker._warm_layer("")`` 的早退分支（只做 ``prepare_bg``），
        因此本模块不需要给预加载线程传"定位模式"。
        """
        if self._layers_need_warm() and not self._all_layers_warm(doc):
            return WARM_ALL
        if not doc.has_bg():
            return ""
        return None

    @staticmethod
    def _all_layers_warm(doc: PSDDocument) -> bool:
        """文档全部图层的视觉边界是否已计算（图层切换免提取）。

        已标记「全量预热完成」的文档直接视为就绪（个别失败图层不重试）。
        """
        return doc.all_layers_warmed or all(
            info.has_visual_bounds() for info in doc.layers
        )

    # -- 内存策略（三档热应用 / 驱逐 / 钉住 / bg QImage 池配额） -----------

    def _apply_memory_policy(self) -> None:
        """按设置档位热应用 LRU 预算与 bg QImage 池配额（无需重启）。

        档位先过 effective_memory_policy()：它负责平台侧规整（Android 恒激进）
        与非法值回落。设置对象本身已是规整后的值，这里再兜一层，防的是将来
        有人绕过设置读取直接改字段。
        """
        policy = effective_memory_policy(self.settings.memory_policy)
        cfg = _MEMORY_POLICIES.get(policy)
        if cfg is None:   # effective_memory_policy 保证不会走到这里，防御性回落
            log.warning("未知内存策略 %r，回落 balanced", policy)
            cfg = _MEMORY_POLICIES["balanced"]
        self._layer_cache.set_max_bytes(cfg["lru_bytes"])
        self._bg_qimage_quota = cfg["bg_qimage_bytes"]
        self._trim_bg_qimages()

    def _trim_bg_qimages(self) -> None:
        """bg QImage 池超配额时按「最久未预生成」驱逐（当前页除外）。

        merged QImage 不参与配额（窗口有界，且是切页关键路径）。
        """
        total = 0
        for slot in self._pending_qimages.values():
            bg = slot.get("bg")
            if bg is not None:
                total += int(bg.sizeInBytes())
        if total <= self._bg_qimage_quota:
            return
        for rel in list(self._pending_qimages):   # 插入序 = 最旧在前
            if rel == self._current_file:
                continue
            slot = self._pending_qimages.get(rel)
            if slot is None or slot.get("bg") is None:
                continue
            total -= int(slot["bg"].sizeInBytes())
            del slot["bg"]
            if not slot:
                self._pending_qimages.pop(rel, None)
            if total <= self._bg_qimage_quota:
                return

    def _pin_current_bg(self) -> None:
        """钉住当前文档的 bg 条目（LRU 淘汰时跳过），解钉旧页。

        bg id 未解析（None）时跳过：LRU 条目尚不存在，等阶段 B
        完成后由 _on_preload_done 补钉；钉住集与条目存在性解耦。
        """
        if self._pinned_bg_key is not None:
            self._layer_cache.unpin(*self._pinned_bg_key)
            self._pinned_bg_key = None
        doc = self.current_doc
        if doc is None:
            return
        bg_id = doc.resolved_bg_layer_id()
        if bg_id:
            key = (str(doc.path), bg_id)
            self._layer_cache.pin(*key)
            self._pinned_bg_key = key

    def _current_keep_set(self) -> set:
        """驱逐保留窗口：当前页 + 邻域（范围按平台，见 preload_window_offsets）。

        桌面 = 当前 + 后 3 + 前 1 + 前 2 松弛（共 6 页）；Android = 前 1 + 当前
        + 后 1（共 3 页）。
        """
        if self.task is None or not self._current_file:
            return set()
        return self._window_keep_set(self._current_file)

    def _evict_outside_window(self, keep: set) -> None:
        """驱逐窗口外的完整文档对象（psd-tools 结构 ≈ 文件大小，
        是唯一随书本页数线性增长的内存池）。

        保护规则：当前页 / 在途打开目标 / io 锁被预加载线程占用
        的文档跳过本轮（下次调度再试）；监制进度数据（task 模型
        与图层 id/名称缓存）与文档对象解耦，驱逐不影响进度。
        """
        for rel in list(self._docs):
            if rel in keep or rel == self._current_file:
                self._evict_pending.discard(rel)
                continue
            pending = self._pending_open
            if pending is not None and pending[0] == rel:
                continue
            doc = self._docs.get(rel)
            if doc is None:
                self._evict_pending.discard(rel)
                continue
            # 非阻塞拿锁：后台正在提取则跳过，避免 UI 卡在锁上
            if not doc._io_lock.acquire(blocking=False):
                # 锁被预加载线程占着 → 记入待驱逐集，等该线程交还后再收。
                # 只跳过不重试会让窗口外文档永久驻留（实测切到 p08 后
                # p01 因预加载在途而留在 _docs），内存窗口就形同虚设。
                self._evict_pending.add(rel)
                continue
            try:
                self._docs.pop(rel, None)
                self._pending_qimages.pop(rel, None)
                self._evict_pending.discard(rel)
                doc.release()   # 释放 merged/bg + 按路径逐出共享 LRU 条目
            finally:
                doc._io_lock.release()

    def _drain_pending_evictions(self) -> None:
        """重试因 io 锁被占而推迟的驱逐（无待驱逐项时零开销）。

        预加载线程是一次性的短任务，完成一个目标后锁即交还；每当预加载
        结果回到主线程就重试一次，窗口外文档随即被回收，不会永久驻留。

        单靠回调还不够：文档的 io 锁覆盖整段像素提取，若预加载线程手上
        还压着整队邻域任务，排队期间窗口外文档会一直挂着。所以待驱逐集
        非空时再挂一个短定时器持续重试——有界（最多 _EVICT_RETRY_MAX 次），
        锁一空出来就收，避免"只在队列全部跑完才回收"。
        """
        if not self._evict_pending:
            self._evict_retries = 0
            return
        self._evict_outside_window(self._current_keep_set())
        if self._evict_pending and self._evict_retries < _EVICT_RETRY_MAX:
            self._evict_retries += 1
            self._evict_timer.start(_EVICT_RETRY_MS)
        else:
            self._evict_retries = 0

    def _update_preload_label(self) -> None:
        """两阶段独立显示：图像预加载（A）在左、阶段 B 在右。

        阶段 B 随定位模式变化：视觉模式是「图层预热」（背景图 + 全部图层的
        视觉边界），快速模式只剩背景图 —— 文案必须如实反映，不能把
        "没有预热"说成"预热完成"。
        """
        if self.task is None or not self._preload_scheduled:
            self.preload_label.setText("")
            self.warmup_label.setText("")
            return
        if self._preload_targets:
            self.preload_label.setText(f"图像预加载中…（{len(self._preload_targets)}）")
            self.preload_label.setStyleSheet("color: #f5a623;")
        else:
            self.preload_label.setText("图像预加载完成")
            self.preload_label.setStyleSheet("color: #4caf50;")
        warm_layers = self._layers_need_warm()
        if self._extra_targets:
            text = (
                f"图层预热中…（{len(self._extra_targets)}）"
                if warm_layers
                else f"背景图准备中…（{len(self._extra_targets)}）"
            )
            self.warmup_label.setText(text)
            self.warmup_label.setStyleSheet("color: #f5a623;")
        else:
            self.warmup_label.setText(
                "图层预热完成" if warm_layers else "背景图就绪（快速定位：图层不预热）"
            )
            self.warmup_label.setStyleSheet("color: #4caf50;")

    def _select_layer_internal(self, index: int, *, auto_position: Optional[bool] = None) -> None:
        """切换图层统一行为（需求 §12）：停对比 → Original → 切换 → 定位 → 缩放。

        ``auto_position``：本次是否自动居中与缩放。
        - ``None``（默认）：跟随设置「切换图层时自动定位与缩放」（``auto_locate``），
          图层切换走这一支；
        - ``True`` / ``False``：显式指定（打开文件 / 翻页的首帧由 ``_open_file_internal``
          直接传开关值：开 → 定位到当前图层，关 → 不定位、改摆整页视角）。

        关闭自动定位时**只跳过那一次相机调用**：蓝色虚线框照旧刷新（它要的图层
        数据与自动定位同源，见 _refresh_viewer_outline），也**不能**提前 return，
        否则蓝框会跟着一起消失。
        """
        self._compare.interrupt()
        doc = self.current_doc
        if doc is None or not (0 <= index < len(doc.layers)):
            self._current_index = -1
            self._refresh_viewer_outline()   # 清除上一个图层残留的虚线框
            self._refresh_nav_pad()
            return
        self._current_index = index
        info = doc.layers[index]
        if self.task is not None:
            self.task.current_file = self._current_file
            self.task.current_layer = info.id
        self._refresh_nav_pad()          # 图层位置变了 → 刷新方向键置灰

        self.viewer.set_issues(self._viewer_issues())
        self._refresh_viewer_outline()
        if auto_position is None:
            auto_position = self.settings.auto_locate
        if auto_position:
            # 自动定位 + 自动缩放（需求 §17、§20；bg / bg 拷贝 可用独立比例，§20.2）
            self.viewer.recenter_on_layer(
                info,
                self._effective_display_ratio(info),
                self.settings.position_mode,
            )
        else:
            # 画布保持不动，只用蓝框提示当前图层（需求方 2026-10 开关）
            log.debug("自动定位已关闭：切到图层 %s 只刷新蓝框", info.id)
        self._refresh_issue_panel()
        self.viewer.setFocus()

    def prev_psd(self) -> None:
        if self.task is None:
            return
        idx = navigator.prev_file_index(self.task, self._current_file)
        if idx is not None:
            self._switch_file(self.task.files[idx].relative_path)

    def next_psd(self) -> None:
        if self.task is None:
            return
        idx = navigator.next_file_index(self.task, self._current_file)
        if idx is not None:
            self._switch_file(self.task.files[idx].relative_path)

    def _request_layer_switch(self, index: int) -> None:
        """图层切换入口：可直接定位走快路径；否则交后台线程预热（进度框）。

        「可直接定位」在视觉模式下 = 视觉边界已算过；快速模式下恒为真
        （定位只读 PSD 图层原始框，根本不需要预热）。
        """
        doc = self.current_doc
        if doc is None or not (0 <= index < len(doc.layers)):
            return
        info = doc.layers[index]
        if self._layer_ready(info):
            self._select_layer_internal(index)
            self._refresh_layer_selection()
            self._mark_dirty()
            self.viewer.setFocus()
            return
        # 未预热：后台提取视觉边界（merged 已缓存，仅图层像素）
        self._pending_open = (self._current_file, "layer", index)
        self._preload.submit_open(self._current_file, info.id)
        self._show_open_progress(f"{self._current_file} / {info.name}")

    def _on_layer_activated(self, index: int) -> None:
        if self._updating_panels:
            return
        self._request_layer_switch(index)

    def prev_layer(self) -> None:
        if self.current_doc is None or self._current_index <= 0:
            return
        self._request_layer_switch(self._current_index - 1)

    def next_layer(self) -> None:
        if self.current_doc is None or self._current_index >= len(self.current_doc.layers) - 1:
            return
        self._request_layer_switch(self._current_index + 1)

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
        if not (0 <= self._current_index < len(doc.layers)):
            self._fit_page_view()
            return
        info = doc.layers[self._current_index]
        self.viewer.recenter_on_layer(
            info,
            self._effective_display_ratio(info),
            self.settings.position_mode,
        )

    def _fit_page_view(self) -> None:
        """整页基准视角：整页居中 + 显示比例 100%。

        两个调用场景：
        - 「自动定位与缩放」关闭时的翻页 / 打开文件（见 _open_file_internal）；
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
        if self.task is None or self.current_doc is None or self._current_index < 0:
            return
        self._compare.interrupt()
        info = self.current_doc.layers[self._current_index]
        status = self.task.status_of(self._current_file, info.id)
        if status == UNREVIEWED:
            self.task.set_status(self._current_file, info.id, PASSED)
            log.info("图层通过：%s/%s", self._current_file, info.id)
        self._refresh_all_panels()
        self._mark_dirty()
        self._advance_to_next_unreviewed()

    def mark_fail(self) -> None:
        if self.task is None or self.current_doc is None or self._current_index < 0:
            return
        self._compare.interrupt()
        info = self.current_doc.layers[self._current_index]
        self.task.set_status(self._current_file, info.id, FAILED)
        self._completion_announced = False   # 内容还会变（拖框批注）→ 允许再次触发
        self.issue_panel.set_hint(
            "已标记 ✗ 未通过 — 可拖框添加问题或输入自定义批注；"
            f"{self._display_key(self.settings.binding('pass_layer') or 'Return')} 跳到下一个未监制图层。"
        )
        self._refresh_all_panels()
        self._mark_dirty()
        self.viewer.setFocus()
        self._hint_if_all_reviewed()
        log.info("图层未通过：%s/%s", self._current_file, info.id)

    def _on_status_change_requested(self, status: str) -> None:
        if self.task is None or self.current_doc is None or self._current_index < 0:
            return
        info = self.current_doc.layers[self._current_index]
        self.task.set_status(self._current_file, info.id, status)
        self.issue_panel.set_hint("")
        self._refresh_all_panels()
        self._refresh_viewer_issues()
        self._mark_dirty()
        self.viewer.setFocus()
        if status == FAILED:
            # 未通过通常紧接着拖框/写批注：只提示，不弹窗、不提前生成
            self._completion_announced = False
            self._hint_if_all_reviewed()
        else:
            self._on_all_reviewed()

    def _advance_to_next_unreviewed(self) -> None:
        """Enter 后的自动跳转（需求 §15、§44）。"""
        if self.task is None:
            return
        doc = self.current_doc
        if doc is None:
            return
        layer_ids = self._layer_ids_by_file.get(self._current_file, [])
        idx = navigator.next_unreviewed_in_list(
            layer_ids, self.task.reviews, self._current_file, self._current_index
        )
        if idx is not None:
            # 统一走图层切换通道（快路径/异步预热）
            self._request_layer_switch(idx)
            return

        # 当前 PSD 完成 → 寻找下一个仍有未监制图层的 PSD（需求 §66）
        order = [r.relative_path for r in self.task.files]
        try:
            cur = order.index(self._current_file)
        except ValueError:
            cur = -1
        for offset in range(1, len(order) + 1):
            rel = order[(cur + offset) % len(order)]
            ids = self._layer_ids_by_file.get(rel, [])
            if any(
                self.task.status_of(rel, lid) == UNREVIEWED for lid in ids
            ):
                self._switch_file(rel)
                return

        self._on_all_reviewed()

    def _all_reviewed(self) -> bool:
        """任务是否所有可监制图层都已检查（需求 §44）。"""
        if self.task is None:
            return False
        counts = self.task.count_all(self._layer_ids_by_file)
        return counts["total"] > 0 and counts["unreviewed"] == 0

    def _on_all_reviewed(self) -> None:
        """全部图层已检查（需求 §44、§46）。

        - 同一次「完成」只提示一次、只自动生成一次返修单：连按 Enter 不会
          反复弹窗、反复生成；
        - 之后若又改动了内容（补问题、改状态等），标志复位，下次完成时会
          重新提示并按设置重新生成；
        - 是否自动生成返修单由设置「完成监制后自动生成返修单」控制（默认开）；
        - 会弹选项窗口时（自动生成 + 设置「生成返修单前显示选项窗口」都开），
          由那个窗口顶部的「✓ 所有图层已检查完成」承担完成告知，这里不再先弹
          提示框——完成流程只打断一次（需求 §86.3）；
        - 在选项窗口里点「取消」不会自动重来：本次完成已经提示过，需要时按
          Ctrl+R 手动生成（需求 §86.4）。
        """
        if not self._all_reviewed():
            self._completion_announced = False      # 有图层回到未监制 → 复位
            return
        if self._completion_announced:
            return
        self._completion_announced = True
        self.issue_panel.set_hint("")
        # 只有「自动生成 + 选项窗口」同时成立时窗口才会出现并接手完成告知
        dialog_carries_notice = (
            self.settings.generate_pdf_on_complete
            and self.settings.report_show_options
        )
        if not dialog_carries_notice:
            QMessageBox.information(
                self,
                "监制完成",
                "所有图层已经检查。\n\n任务：%s" % (self.task.task_name if self.task else ""),
            )
        if self.settings.generate_pdf_on_complete:
            self._generate_report(completed=dialog_carries_notice)

    def _hint_if_all_reviewed(self) -> None:
        """刚标记未通过时通常还要拖框批注：只给状态栏提示，不弹窗打断。"""
        if not self._all_reviewed():
            return
        tail = "按 Enter 结束并生成返修单" if self.settings.generate_pdf_on_complete else "按 Enter 结束"
        self.statusBar().showMessage(f"所有图层已检查 — {tail}", 5000)

    # ================================================================= 自动对比（需求 §21～§26）

    def toggle_compare(self) -> None:
        # 左右并排是**显示模式**而不是对比开关：Space 静默无效（A3/F6）。
        # 切回闪切请到设置页改「对比形式」，模式会写入配置。
        if self.settings.compare_form == "split":
            return
        if self.current_doc is None:
            return
        # 预取 bg 图像，避免闪切中途卡顿（需求 §59：不重新读取）
        if self.current_doc.bg_image() is None:
            self.statusBar().showMessage("未找到可用背景图层，无法对比", 3000)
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
        key = self._display_key(self.settings.binding("toggle_compare") or "Space")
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
        self._update_shortcut_hints()   # 内含 _update_compare_action_text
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
        if self.task is None or self.current_doc is None or self._current_index < 0:
            return
        self._compare.interrupt()   # 需求 §40：停止对比后创建
        self.viewer.set_pending_type(type_name)
        self.issue_panel.set_hint(self._annotation_hint(f"请在画布上拖拽红框：{type_name}"))
        self.viewer.setFocus()

    def _on_issue_drawn(
        self, issue_type: str, x: float, y: float, w: float, h: float, auto: bool = False
    ) -> None:
        dialog = IssueDialog(
            self._issue_type_names(),
            self,
            default_type=issue_type,
            rect=(x, y, w, h),
            title=f"添加问题：{issue_type}",
            type_keys=self._issue_key_map(),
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
        dialog = IssueDialog(
            self._issue_type_names(),
            self,
            rect=(x, y, w, h),
            type_keys=self._issue_key_map(),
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
        if self.task is None or self.current_doc is None or self._current_index < 0:
            return
        if not self.viewer.any_issue_mode():
            self.statusBar().showMessage(
                f"自动框选：请先进入拖框模式（"
                f"{self._display_key(self.settings.binding('redraw_mode') or 'R')} 红框模式，"
                f"或按问题类型快捷键）",
                5000,
            )
            self.issue_panel.set_hint(
                self._annotation_hint(
                    "自动框选需先进入拖框模式：按 "
                    f"{self._display_key(self.settings.binding('redraw_mode') or 'R')}"
                    " 或问题类型快捷键"
                )
            )
            return
        info = self.current_doc.layers[self._current_index]
        rect = auto_box_rect(info, position_mode=self.settings.position_mode)
        if rect is None:
            self.statusBar().showMessage(
                f"自动框选：图层「{info.name}」没有可框选的内容", 5000
            )
            return
        self._compare.interrupt()
        x, y, w, h = rect
        pending = self.viewer.pending_type
        log.info("自动框选：%s %s → %s", self._current_file, info.id, rect)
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
        cancel = self._display_key(self.settings.binding("cancel_operation") or "Esc")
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
        self.settings.continuous_annotation = bool(enabled)
        self._save_settings()
        self.statusBar().showMessage(
            "连续标注：开启（标完一个问题仍保持拖框模式）"
            if enabled
            else "连续标注：关闭（标完一个问题自动退出拖框模式）",
            4000,
        )
        # 提示文案随开关刷新（正在拖框时立即反映新语义）
        if self.viewer.any_issue_mode():
            if self.viewer.pending_type is not None:
                prefix = f"请在画布上拖拽红框：{self.viewer.pending_type}"
            else:
                prefix = "拖框模式：在画布上拖拽红框"
            self.issue_panel.set_hint(self._annotation_hint(prefix))

    def _on_custom_comment(self) -> None:
        """自定义批注（需求 §36），无红框。"""
        if self.task is None or self.current_doc is None or self._current_index < 0:
            return
        self._compare.interrupt()
        dialog = IssueDialog(
            self._issue_type_names(), self, default_type="其它",
            title="自定义批注",
            type_keys=self._issue_key_map(),
        )
        if dialog.exec() == IssueDialog.DialogCode.Accepted:
            self._commit_new_issue(*dialog.result_values(), rect=(0, 0, 0, 0))

    def _refresh_viewer_issues(self) -> None:
        """问题变化后刷新 Viewer 红框 Overlay（需求 §39）。

        显示范围跟随设置（见 _viewer_issues）：默认显示当前页全部问题。
        """
        self.viewer.set_issues(self._viewer_issues())

    def _refresh_viewer_outline(self) -> None:
        """刷新当前图层的蓝色虚线框（设置中可关闭）。

        框的语义随「图层定位依据」变化，始终与本次居中用的矩形同源：

        - 视觉模式：视觉内容边界（世界坐标由 camera.centering 换算）；
        - 快速模式：PSD 图层原始框（不解像素）。

        关闭设置、无文档、无当前图层、或矩形无效时一律传 None（不绘制）。
        """
        doc = self.current_doc
        info = (
            doc.layers[self._current_index]
            if doc is not None and 0 <= self._current_index < len(doc.layers)
            else None
        )
        outline = None
        if info is not None and self.settings.show_layer_outline:
            if self.settings.position_mode == POSITION_FAST:
                outline = position_bounds(info, POSITION_FAST)
            else:
                outline = layer_visual_bounds(info)
        self.viewer.set_layer_outline(outline)

    def _viewer_issues(self) -> List[Issue]:
        """Veiwer 当前应显示的问题集合。

        - issue_scope == "page"（默认）：当前 PSD 的全部问题（跨图层），
          翻到哪页就看全哪页的标注，便于整页通盘检查；
        - issue_scope == "layer"：仅当前图层的问题（旧版本行为）。
        """
        if self.task is None:
            return []
        if self.settings.issue_scope == "layer":
            if self.current_doc is None or self._current_index < 0:
                return []
            info = self.current_doc.layers[self._current_index]
            return self.task.issues_for(self._current_file, info.id)
        return self.task.issues_for_file(self._current_file)

    def _commit_new_issue(self, issue_type: str, comment: str, rect) -> None:
        if self.task is None or self.current_doc is None or self._current_index < 0:
            return
        info = self.current_doc.layers[self._current_index]
        self.task.add_issue(
            self._current_file, info.id, info.name, issue_type, comment, rect
        )
        self.task.set_status(self._current_file, info.id, FAILED)
        self._refresh_all_panels()
        self._refresh_viewer_issues()
        self._mark_dirty()
        self._completion_announced = False   # 内容已变：允许再次触发自动生成
        self.viewer.setFocus()

    def _on_edit_issue(self, issue_id: str) -> None:
        if self.task is None:
            return
        issue = next((i for i in self.task.issues if i.issue_id == issue_id), None)
        if issue is None:
            return
        dialog = IssueDialog(
            self._issue_type_names(), self, issue=issue, title="编辑问题",
            type_keys=self._issue_key_map(),
        )
        if dialog.exec() == IssueDialog.DialogCode.Accepted:
            issue_type, comment = dialog.result_values()
            issue.type = issue_type
            issue.comment = comment
            self._refresh_all_panels()
            self._refresh_viewer_issues()
            self._mark_dirty()
            self._completion_announced = False

    def _on_delete_issue(self, issue_id: str) -> None:
        if self.task is None:
            return
        self.task.remove_issue(issue_id)
        self._refresh_all_panels()
        self._refresh_viewer_issues()
        self._mark_dirty()
        self._completion_announced = False

    # ================================================================= 问题编号检查/重排

    def check_issue_numbers(self) -> None:
        """按 PSD / 图层顺序检查并重排问题编号（显式触发，不在标记时维护）。

        编号在新增时取「最大值 + 1」：删除问题、或回头给前面的 PSD 补问题
        会造成空号/跳号，红框徽标与问题面板的 #编号看起来就不对。这里按
        文档顺序重排为 1..N，扫描过程在后台线程执行（进度框，界面不卡死），
        结果回主线程一次性写回并立即保存。

        同一次检查还会把「标记未通过但未注明问题」的图层改回未监制。
        结果统一用弹窗呈现（不写状态栏）。
        """
        if self.task is None:
            QMessageBox.information(self, "检查问题编号", "请先打开 PSD 或文件夹。")
            return
        if self._numbering_worker is not None:
            # 上一轮仍在进行（或结果尚未处理）→ 忽略重复请求
            return

        self._autosave_timer.stop()   # 避免与重排后的保存交错
        worker = NumberingWorker(self.task, dict(self._layer_ids_by_file))
        dialog = QProgressDialog("准备检查…", "取消", 0, 1, self)
        dialog.setWindowTitle("检查问题编号")
        dialog.setWindowModality(Qt.WindowModality.WindowModal)
        dialog.setMinimumDuration(0)
        dialog.setMinimumWidth(460)
        dialog.setAutoClose(True)
        # 与「打开任务」一致：autoReset 会在值到达 100% 时触发 reset 并连带
        # canceled 信号，由 _close_numbering_ui 统一关闭。
        dialog.setAutoReset(False)

        worker.progress.connect(self._on_numbering_progress)
        worker.succeeded.connect(self._on_numbering_finished)
        worker.failed.connect(self._on_numbering_failed)
        dialog.canceled.connect(worker.request_cancel)

        self._numbering_worker = worker
        self._numbering_dialog = dialog
        self.action_renumber.setEnabled(False)
        dialog.show()
        worker.start()

    def _on_numbering_progress(self, done: int, total: int, message: str) -> None:
        dialog = self._numbering_dialog
        if dialog is None:
            return
        dialog.setMaximum(max(total, 1))
        dialog.setValue(min(done, total))
        # 模态进度框的 setValue 内部会 pump 事件循环，可能重入导致对话框
        # 已被关闭（self._numbering_dialog 置 None），需复查后再更新文案。
        if self._numbering_dialog is dialog:
            dialog.setLabelText(message)

    def _close_numbering_ui(self) -> None:
        self.action_renumber.setEnabled(self.task is not None)
        if self._numbering_dialog is not None:
            # 先断开 canceled：close() 可能触发该信号导致重入
            try:
                self._numbering_dialog.canceled.disconnect()
            except (RuntimeError, TypeError):
                pass
            self._numbering_dialog.close()
            self._numbering_dialog.deleteLater()
            self._numbering_dialog = None
        if self._numbering_worker is not None:
            worker = self._numbering_worker
            self._numbering_worker = None
            worker.deleteLater()

    def _on_numbering_failed(self, message: str) -> None:
        self._close_numbering_ui()
        QMessageBox.critical(
            self,
            "检查问题编号",
            f"检查问题编号失败：\n{message}\n\n详情见 logs/mangaproof.log。",
        )

    def _on_numbering_finished(self, result) -> None:
        self._close_numbering_ui()
        if result.kind == NUMBERING_CANCELLED:
            return
        plan = result.plan
        apply_numbering(self.task, plan)
        if plan.changed:
            # 图层可能被改回未监制：允许下次真正完成时重新走完成流程
            self._completion_announced = False
        self._refresh_all_panels()
        self._refresh_viewer_issues()
        self.save_task()      # 编号 / 状态已变更：立即落盘（不等防抖）
        QMessageBox.information(self, "检查结果", self._numbering_report(plan))
        log.info(
            "问题编号检查完成：共 %d 个，修正 %d 个，归属不明 %d 个，"
            "撤销未通过标记 %d 个图层",
            plan.total, plan.fixed, plan.orphans, plan.reset,
        )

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
        if self.task is None or self.current_doc is None or self._current_index < 0:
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
        if self.task is None or self._base_dir is None:
            return None
        if self.task.task_type == "single":
            if self.task.files:
                return progress_path_for_single(self._base_dir / self.task.files[0].relative_path)
            return None
        return progress_path_for_folder(self._base_dir)

    def _mark_dirty(self, save_immediately: bool = False) -> None:
        self._update_save_label(initial=False)
        if save_immediately:
            self.save_task()
        else:
            self._autosave_timer.start()

    def save_task(self) -> bool:
        """保存任务，返回是否成功（无任务 / 无进度文件路径时视为成功）。

        自动保存、Ctrl+S、生成返修单都不看返回值；只有「关闭当前任务」用它
        判断要不要中止关闭——保存失败（磁盘满 / 只读 / 权限）时宁可留在原地，
        也不静默丢弃监制进度。
        """
        if self.task is None:
            return True
        path = self.progress_file_path()
        if path is None:
            return True
        try:
            persistence.save_task(self.task, path)
        except OSError as exc:
            log.exception("保存任务失败")
            self._save_error = str(exc)
            self._update_save_label(initial=False, error=str(exc))
            return False
        self._save_error = ""
        self._update_save_label(initial=False, saved=True)
        log.info("任务已保存：%s", path)
        return True

    def _update_save_label(self, initial: bool = False, saved: bool = False, error: str = ""):
        if initial:
            self._save_error = ""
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
        if self.task is None or self._base_dir is None:
            QMessageBox.information(self, "生成返修单", "请先打开 PSD 或文件夹。")
            return
        self.save_task()
        self._generate_report()

    def _generate_report(self, completed: bool = False) -> None:
        """生成返修单：手动（Ctrl+R）与「全部图层完成」后的自动生成共用这条路。

        是否先弹选项窗口由设置 `report_show_options` 决定（需求 §86：两条触发
        路径共用同一个开关，不再一条弹一条不弹）；关闭时直接用设置里的名称 /
        页面图像格式 / JPEG 质量 / 总览表选项生成。

        completed：本次是否由「全部图层已检查完成」触发——选项窗口据此在顶部
        显示完成告知，替代原先单独弹的「监制完成」提示框（见 _on_all_reviewed）。
        """
        if self.task is None or self._base_dir is None:
            return
        default_name = default_report_name(
            self.task.task_type,
            self._base_dir,
            psd_file_name=(
                self.task.files[0].file_name if self.task.files else ""
            ),
        )

        name = self.settings.report_name or default_name
        if self.settings.report_show_options:
            incomplete = self.task.count_all(self._layer_ids_by_file)["unreviewed"] > 0
            dialog = ReportDialog(
                name,
                self.task.task_name,
                incomplete,
                self,
                image_format=self.settings.report_image_format,
                jpeg_quality=self.settings.report_jpeg_quality,
                hide_clean_files=self.settings.report_hide_clean_files,
                completed=completed,
            )
            if dialog.exec() != ReportDialog.DialogCode.Accepted:
                return
            name = dialog.report_name()
            # 生成选项（图片压缩 / 总览表隐藏干净页）记回设置，下次沿用
            if (
                dialog.image_format() != self.settings.report_image_format
                or dialog.jpeg_quality() != self.settings.report_jpeg_quality
                or dialog.hide_clean_files() != self.settings.report_hide_clean_files
            ):
                self.settings.report_image_format = dialog.image_format()
                self.settings.report_jpeg_quality = dialog.jpeg_quality()
                self.settings.report_hide_clean_files = dialog.hide_clean_files()
                self._save_settings()

        out_path = resolve_report_path(self._base_dir, name, default_name)
        # 确保全部任务文件的图层 id 都已扫描（每个 PSD 只解析一次，需求 §59）
        for record in self.task.files:
            if record.relative_path not in self._layer_ids_by_file:
                doc = self._ensure_doc(record.relative_path)
                if doc is not None:
                    self._layer_ids_by_file[record.relative_path] = [
                        info.id for info in doc.layers
                    ]
                    self._layer_names_by_file[record.relative_path] = [
                        info.name for info in doc.layers
                    ]

        self._start_report(out_path)

    # -- 后台生成（进度框 + 防 GUI 卡死） ----------------------------------

    def _start_report(self, out_path: Path) -> None:
        """把返修单生成交给后台线程，UI 显示页面级进度（可取消）。"""
        if self._report_worker is not None:
            # 上一轮生成仍在进行（或结果尚未处理）→ 忽略重复请求，
            # 避免同时开两个 worker / 关掉新进度框
            self.statusBar().showMessage("正在生成返修单…", 3000)
            return

        worker = ReportWorker(
            self.task,
            dict(self._layer_ids_by_file),
            out_path,
            base_dir=self._base_dir,
            docs=self._docs,           # 已打开文档快照（worker 内部再复制一份）
            layer_cache=self._layer_cache,
            image_format=self.settings.report_image_format,
            image_quality=self.settings.report_jpeg_quality,
            hide_clean_files=self.settings.report_hide_clean_files,
        )
        dialog = QProgressDialog("准备返修单…", "取消", 0, 1, self)
        dialog.setWindowTitle("生成返修单")
        dialog.setWindowModality(Qt.WindowModality.WindowModal)
        dialog.setMinimumDuration(0)
        dialog.setMinimumWidth(460)
        dialog.setAutoClose(True)
        # 与「打开任务」一致：autoReset 会在值到达 100% 时触发 reset 并连带
        # canceled 信号，由 _close_report_ui 统一关闭，无需自动重置。
        dialog.setAutoReset(False)

        worker.progress.connect(self._on_report_progress)
        worker.succeeded.connect(self._on_report_finished)
        worker.failed.connect(self._on_report_failed)
        dialog.canceled.connect(worker.request_cancel)

        self._report_worker = worker
        self._report_dialog = dialog
        self.action_report.setEnabled(False)
        dialog.show()
        worker.start()

    def _on_report_progress(self, done: int, total: int, message: str) -> None:
        dialog = self._report_dialog
        if dialog is None:
            return
        dialog.setMaximum(max(total, 1))
        dialog.setValue(min(done, total))
        # 模态进度框的 setValue 内部会 pump 事件循环，可能重入导致对话框
        # 已被关闭（self._report_dialog 置 None），需复查后再更新文案。
        if self._report_dialog is dialog:
            dialog.setLabelText(message)

    def _close_report_ui(self) -> None:
        self.action_report.setEnabled(self.task is not None)
        if self._report_dialog is not None:
            # 先断开 canceled：close() 可能触发该信号导致重入
            try:
                self._report_dialog.canceled.disconnect()
            except (RuntimeError, TypeError):
                pass
            self._report_dialog.close()
            self._report_dialog.deleteLater()
            self._report_dialog = None
        if self._report_worker is not None:
            worker = self._report_worker
            self._report_worker = None
            worker.deleteLater()

    def _on_report_failed(self, message: str) -> None:
        self._close_report_ui()
        QMessageBox.critical(
            self,
            "生成返修单",
            f"生成返修单失败：\n{message}\n\n详情见 logs/mangaproof.log。",
        )

    def _on_report_finished(self, result) -> None:
        self._close_report_ui()
        if result.kind == REPORT_CANCELLED:
            self.statusBar().showMessage("已取消生成返修单", 3000)
            return
        # 报告按需重开的文档对象及时回收，避免驻留
        self._evict_outside_window(self._current_keep_set())
        QMessageBox.information(self, "生成返修单", f"已生成：\n{result.path}")
        log.info("返修单已生成：%s", result.path)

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

    def _save_settings(self) -> None:
        """保存设置的统一入口（顺手刷新首次使用提醒条的状态）。"""
        self.settings_manager.save()
        self._refresh_settings_banner()

    # ================================================================= 设置

    def _refresh_scheme_state(self) -> None:
        """重新读取方案目录并解析当前方案（不负责重建快捷键）。"""
        self.scheme_store.refresh()
        resolved = self._resolve_active_scheme()
        self.settings.issue_scheme = resolved

    def _handle_pending_after_scheme_change(self) -> None:
        """Q47：切换方案后，待选类型仍存在则保留，否则清空并退出拖框。"""
        pending = self.viewer.pending_type
        if pending is None:
            return
        if pending not in self._issue_type_names():
            self.viewer.cancel_pending()
            self.issue_panel.set_hint("")

    def open_settings_dialog(self, intro: str = "") -> None:
        dialog = SettingsDialog(
            self.settings,
            self.scheme_store,
            self,
            intro=intro,
            persist_settings=self._save_settings,
        )
        accepted = dialog.exec() == SettingsDialog.DialogCode.Accepted
        if accepted:
            old_form = self.settings.compare_form
            old_position_mode = self.settings.position_mode
            old_auto_locate = self.settings.auto_locate
            dialog.apply_to(self.settings)
            self._refresh_scheme_state()
            self._save_settings()
            self._handle_pending_after_scheme_change()
            self._rebuild_shortcuts()
            self._apply_compare_settings()
            self._apply_memory_policy()   # 内存策略档位热应用
            self.viewer.set_wheel_mode(self.settings.wheel_mode)
            # 蓝框线宽热应用（与开/关、定位依据无关，先下发再刷新蓝框）
            self.viewer.set_outline_pen_width(self.settings.layer_outline_width)
            self._refresh_viewer_issues()  # 红框显示范围（整页/仅当前图层）热应用
            idx = self.ratio_combo.findData(self.settings.layer_display_ratio)
            self.ratio_combo.setCurrentIndex(max(0, idx))
            # 「定位当前图层」按钮 tooltip 常显当前定位依据 + 自动定位状态
            self._refresh_position_mode_ui()
            # 对比形式变化 = 视口从整窗变半栏（或反向）：必须按新视口重算一次相机。
            # 复用布局完成后的 _reposition_after_layout()：auto_locate 开 → 当前图层
            # 适配新视口；关 → 整页适配新视口（Q8）。
            form_changed = old_form != self.settings.compare_form
            if form_changed:
                self._reposition_after_layout()
                if self.settings.compare_form == "split":
                    self.statusBar().showMessage("左原图 / 右成品图", 3000)
            # 定位依据可能变了：蓝框语义、预热策略、当前视图都要跟着变
            mode_changed = old_position_mode != self.settings.position_mode
            if mode_changed:
                self._on_position_mode_changed(old_position_mode)
            else:
                self._refresh_viewer_outline()  # 蓝色虚线边界框开关热应用
                # 自动定位关闭时改设置**不挪画布**（改个快捷键画布就跳回图层太刺眼）；
                # 反之把它从关改成开时立刻定位一次，让开关"看得见效果"。
                # 对比形式刚变过时已经重算过相机，这里不重复跳。
                if self.settings.auto_locate and not form_changed:
                    self.recenter_current_layer()
            if old_auto_locate != self.settings.auto_locate:
                log.info("自动定位与缩放：%s", "开" if self.settings.auto_locate else "关")
            # 控制台开关即时生效（打包产物下隐藏/恢复控制台窗口）。
            # AllocConsole 可能阻塞数百毫秒，放后台线程避免 UI 卡顿。
            import threading

            from mangaproof.console import apply_console_visibility

            threading.Thread(
                target=apply_console_visibility,
                args=(self.settings,),
                daemon=True,
            ).start()
            self._notify_ui_scale_restart_needed()
        else:
            # 方案管理弹窗的文件写入/重命名即时生效（即使主设置取消，Q13/Q29）：
            # 重新读方案文件并刷新运行期快捷键与提示（不改变用户其他设置）。
            self._refresh_scheme_state()
            self._handle_pending_after_scheme_change()
            self._rebuild_shortcuts()

    def _on_position_mode_changed(self, old_mode: str) -> None:
        """「图层定位依据」热切换：刷新蓝框/视图，并重新排预加载队列。

        切到快速模式：重新定位立即生效，预热队列改回"只补背景图"；
        切回视觉模式：当前图层若还没算过视觉边界，走带进度框的异步路径
        （`_request_layer_switch`），避免在 UI 线程里解图层像素造成冻结。

        **不弹状态栏消息**（2026-10-21 需求方）：底栏左侧是常驻提示区，
        改设置这种"用户自己刚做完的动作"没必要再回显一遍，反而会盖掉
        正在显示的提示。当前依据常显在「定位当前图层」按钮 tooltip 与
        阶段 B 文案里，够用了。
        """
        self._refresh_position_mode_ui()
        doc = self.current_doc
        current = (
            doc.layers[self._current_index]
            if doc is not None and 0 <= self._current_index < len(doc.layers)
            else None
        )
        if current is not None and not self._layer_ready(current):
            # 切回视觉模式且当前层未预热：异步预热后自动定位（进度框可见）
            self._request_layer_switch(self._current_index)
        else:
            self._refresh_viewer_outline()
            # 自动定位关闭时不挪画布，只换蓝框语义（与切图层同一口径）
            if self.settings.auto_locate:
                self.recenter_current_layer()
        if self.task is not None and self._current_file:
            self._schedule_preloads(self._current_file)
        log.info("定位依据切换：%s → %s", old_mode, self.settings.position_mode)

    def _notify_ui_scale_restart_needed(self) -> None:
        """界面缩放（Android 专有）改动后提示需重启应用。

        Qt 只在启动时读一次 QT_SCALE_FACTOR（见 config/settings.apply_startup_ui_scale），
        所以本次会话改不了，必须重启才完全生效——这里如实告知，不做"假装生效"。
        桌面端恒为 1.0，不会进入提示分支。
        """
        if not android_ui_scaling():
            return
        if abs(self.settings.ui_scale - effective_ui_scale()) < 1e-9:
            return
        QMessageBox.information(
            self,
            "界面缩放",
            "界面缩放已保存。\n\n"
            f"当前显示仍为 {int(round(effective_ui_scale() * 100))}%，"
            f"新设置的 {int(round(self.settings.ui_scale * 100))}% 需要"
            "**重启应用**后完全生效。",
        )

    def _on_ratio_changed(self, index: int) -> None:
        ratio = float(self.ratio_combo.itemData(index))
        if abs(ratio - self.settings.layer_display_ratio) < 1e-6:
            return
        self.settings.layer_display_ratio = ratio
        self._save_settings()
        # 自动定位关闭时改比例只存值、不挪画布：它只影响「定位当前图层」那一下
        if self.settings.auto_locate:
            self.recenter_current_layer()

    # ================================================================= 面板刷新

    def _refresh_all_panels(self) -> None:
        self._updating_panels = True
        try:
            self._refresh_file_panel()
            self._refresh_layer_panel()
            self._refresh_stats_panel()
            self._refresh_issue_panel()
            self._refresh_layer_selection()
            self._refresh_enabled_state()
            self._refresh_title()
        finally:
            self._updating_panels = False

    def _refresh_file_panel(self) -> None:
        if self.task is None:
            return
        statuses = {}
        for record in self.task.files:
            rel = record.relative_path
            ids = self._layer_ids_by_file.get(rel, [])
            if self._is_zero_layer_file(rel):
                # 0 图层文件：没有可监制内容 → 直接按通过显示
                statuses[rel] = PASSED
            else:
                statuses[rel] = self.task.file_status(rel, ids)
        self.file_panel.set_file_statuses(statuses)
        try:
            row = [r.relative_path for r in self.task.files].index(self._current_file)
            self.file_panel.set_current_row(row)
        except ValueError:
            self.file_panel.clear_selection()

    def _refresh_layer_panel(self) -> None:
        ids = self._layer_ids_by_file.get(self._current_file, [])
        statuses = [
            self.task.status_of(self._current_file, lid) for lid in ids
        ] if self.task else []
        issue_counts = [
            len(self.task.issues_for(self._current_file, lid)) for lid in ids
        ] if self.task else []
        self.layer_panel.set_statuses(statuses, issue_counts)

    def _refresh_layer_selection(self) -> None:
        self.layer_panel.set_current_row(self._current_index)

    def _refresh_stats_panel(self) -> None:
        if self.task is None:
            return
        # 当前 PSD
        ids = self._layer_ids_by_file.get(self._current_file, [])
        names = self._layer_names_by_file.get(self._current_file, [])
        statuses = [self.task.status_of(self._current_file, lid) for lid in ids]
        issue_counts = [len(self.task.issues_for(self._current_file, lid)) for lid in ids]
        self.stats_panel.set_current_psd(
            self._current_file, names, statuses, issue_counts
        )
        # 总体
        self.stats_panel.set_total(self.task.count_all(self._layer_ids_by_file))

    def _refresh_issue_panel(self) -> None:
        if self.task is None or self.current_doc is None or self._current_index < 0:
            self.issue_panel.clear()
            return
        info = self.current_doc.layers[self._current_index]
        status = self.task.status_of(self._current_file, info.id)
        issues = self.task.issues_for(self._current_file, info.id)
        self.issue_panel.set_current(info.name, status, issues)
        self.issue_panel.set_buttons_enabled(True)

    def _refresh_enabled_state(self) -> None:
        has_task = self.task is not None
        self.action_close.setEnabled(has_task)
        self.action_save.setEnabled(has_task)
        self.action_renumber.setEnabled(has_task)
        self.action_report.setEnabled(has_task)
        self.action_redraw.setEnabled(has_task)
        # 并排是独立显示模式：闪切按钮仅置灰，文案不改（Q1）
        self.action_compare.setEnabled(
            has_task and self.settings.compare_form != "split"
        )
        self.action_recenter.setEnabled(has_task)
        self.ratio_combo.setEnabled(has_task)
        if not has_task:
            self.issue_panel.set_buttons_enabled(False)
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
        files = self.task.files
        try:
            file_idx = next(i for i, f in enumerate(files) if f.relative_path == self._current_file)
        except StopIteration:
            file_idx = -1
        doc = self.current_doc
        layer_count = len(doc.layers) if doc is not None else 0
        pad.set_enabled_state(
            can_prev_file=file_idx > 0,
            can_next_file=0 <= file_idx < len(files) - 1,
            can_prev_layer=self._current_index > 0,
            can_next_layer=0 <= self._current_index < layer_count - 1,
        )
        pad.setVisible(True)
        pad.raise_()
        pad.reposition()

    def _refresh_title(self) -> None:
        if self.task is None:
            self.setWindowTitle(f"{APP_NAME} v{__version__}")
            return
        self.setWindowTitle(
            f"{APP_NAME} v{__version__} — {self.task.task_name} — {self._current_file}"
        )

    def _on_camera_changed(self) -> None:
        self.zoom_label.setText(f"缩放：{self.viewer.camera.zoom * 100:.0f}%")

    def _on_chip_clicked(self, index: int) -> None:
        if 0 <= index < len(self._layer_ids_by_file.get(self._current_file, [])):
            self._request_layer_switch(index)

    # ================================================================= 生命周期

    def closeEvent(self, event) -> None:
        # 后台加载仍在运行 → 请求取消并等待其退出，避免线程残留
        if self._loader is not None and self._loader.isRunning():
            self._loader.request_cancel()
            self._loader.wait(5000)
        # 返修单仍在生成 → 同样请求取消并等待（取消在页边界生效）
        if self._report_worker is not None and self._report_worker.isRunning():
            self._report_worker.request_cancel()
            self._report_worker.wait(5000)
        # 问题编号检查仍在进行 → 请求取消并等待
        if self._numbering_worker is not None and self._numbering_worker.isRunning():
            self._numbering_worker.request_cancel()
            self._numbering_worker.wait(5000)
        self._preload.stop()
        self._preload.wait(8000)
        self._evict_timer.stop()   # 关窗后不再重试驱逐
        if self.task is not None:
            self._autosave_timer.stop()
            self.save_task()
        # 释放文档 / 图层像素 / 预生成 QImage 等重载荷。
        # 关闭路径过去漏了这一步：窗口对象关闭后仍持有整份任务数据，
        # 每窗口常驻内存只涨不落（真实尺寸 PSD 下约 110 MB）。
        # 放在 save_task() 之后：任务数据已落盘，清空不会丢进度。
        self._release_task_data()
        self._save_settings()
        super().closeEvent(event)
