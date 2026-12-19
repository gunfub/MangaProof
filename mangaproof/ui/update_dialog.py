# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""更新页面（需求 §10、§11、§13、§29~§34）。

界面结构按需求 §11（按钮行于 2026-09-24 改为"三个语义固定的动作按钮 +
取消"，三个动作按钮**紧挨着排在最左**）：

.. code-block:: text

    更新分支        [ stable ▼ ]
    更新渠道        [ Cloudflare R2 ▼ ]
    MirrorChyan CDK [                    ]
    GitHub Token    [                    ]
    代理            [                    ] [ 测试代理 ]
    下载限速        [ 不限速 ▼ ]
    --------------------------------
    （提示行：凭证被拒后回落匿名等，有内容才显示）
    （状态/进度区）
    [ 保存并检查更新 ] [ 下载更新 ] [ 清理升级缓存 ]        [ 取消 ]

三条容易做错的约束，这里刻意用代码固化：

1. **动作按钮在左、取消在右**（需求 §11.7）。因此**不用** ``QDialogButtonBox``
   —— 它会按平台规范重排（macOS 会把主按钮放右侧）。三个动作按钮同属更新流程，
   按"保存并检查 → 下载/安装 → 清理缓存"的顺序紧挨着；「取消」单独留在最右。
   「清理升级缓存」只清 :mod:`mangaproof.update.platform_dirs` 里的两个临时目录
   （逻辑在 :mod:`mangaproof.update.cache`，**主程序侧**、与安装器无关），
   清完本轮检查结果作废、必须重新检查。
2. **保存绑定在语义固定的按钮上**（需求 §13）：左侧按钮**永远是**"保存配置 +
   检查更新"，右侧按钮按状态在「下载更新 / 安装更新」之间切换，且**下载前同样
   先保存**。旧版把"检查 / 下载 / 安装"三个动作挤在同一个会改文案的按钮上、
   只在"检查"那一支保存，于是"检查完之后再改设置"掉进缝里：代理与限速既不会
   下发给下载线程、也不会写盘，分支与渠道被静默忽略。现在改动的这套语义由
   :meth:`UpdateDialog._sync_actions` 单点推导，不允许再散落 setText。
   右侧按钮**常驻置灰**（不做 show/hide），与进度条常驻占位同一个理由：
   布局一次算准，状态切换不重排、窗口不跳。
3. **表单区不允许被动态内容压扁**：状态文案可长可短，而 Qt 只会按"窗口大小
   不变"重新分配高度——空间不够时 QFormLayout 会强行压缩行高，实测「代理」
   那一行（内含按钮，行高最大）会被压到 12px。对策见
   :meth:`UpdateDialog._fit_status_height`：状态区固定高度并可滚动、进度条
   常驻占位、窗口最小高度一次算准，于是表单各行高度恒定。
4. **源码运行只检查、不下载**（2026-09-26 补充）：更新包是打包好的二进制发行版
   （.zip / .tar.gz / .apk，见 ``update/detector.py`` 的 ``_TARGETS``），对源码树
   没有意义 —— 源码运行的正确更新方式是 ``git pull``。判定走
   `utils.platform.is_source_run()`，**在构造时定一次**。更新会话禁止下载，
   右侧按钮恒置灰（仍遵守第 2 条的"常驻置灰、不做 show/hide"）。
   「该怎么更新」写进输出区（:data:`SOURCE_RUN_HINT`）且**插在版本行之后**——
   输出区固定 180px、每个新动作又把滚动位置归零，提示只有落在首屏才读得到。
   源码运行下永远拿不到已下载的包，所以「安装更新」分支天然不可达，
   **不需要**再加一道安装守卫。
5. **Android 的差异**（2026-09-26 补充，需求 §65）：检查与下载与桌面**完全一致**，
   只有两处不同 ——
   ① 更新包落到**系统 Download**（`platform/android.py::download_dir()`，决策 A1），
      因为 APK 要交给系统包管理器；
   ② 「清理升级缓存」**恒置灰**：那两个目录是桌面安装器体系的东西，安卓既没有
      独立安装器，更新包也不在里面，清它无事可做（需求方决策）。
   安装请求由 `ui.update_flow` 接收并把 APK 交给系统安装器。
   注意 `utils.platform.is_source_run()` 已把 Android 排除在"源码运行"之外 ——
   APK 是打包发行版，若被误判成源码运行，这一页会连下载都禁掉。
6. **GitHub Token（2026-10-20 追加）与 CDK 同一套语义**：改完**不立即生效**，
   点「保存并检查更新」或「下载更新」时才落盘；输入过程不置灰、不让已查到的
   结果失效（置灰策略只认分支/渠道，与旧版一致）。落盘完成后交给后台线程的是
   **控件里的文本**而不是 ``_draft.github_token`` —— keyring 写成功后 draft 里
   那个字段会被清空（与 CDK 完全同一个坑，见 :meth:`UpdateDialog._start_download`）。
   Token 只在 api.github.com 的请求上出现，字节下载不带（服务端签名短链无需凭证）；
   被拒时由 :mod:`mangaproof.update.sources` 回落匿名，本页只负责把
   ``DownloadPlan.notes`` / ``CheckOutcome.notice`` 显示到提示行
   （:meth:`UpdateDialog._show_notice`）——不塞进状态正文，因为那段文字会被
   每 100ms 一次的进度回调覆盖。

另外两条纯 UI 约定（与设置页保持一致）：

- 下拉框一律用 :class:`~mangaproof.ui.widgets.NoWheelComboBox`：滚轮误改分支/
  渠道/限速后很难察觉，改值只走显式交互；
- 「代理」行两端与其他输入行严格对齐，见 :meth:`UpdateDialog._proxy_row`。

视觉沿用现有 MangaProof 风格（需求 1.1.1）：不写死颜色、不自建样式表，
对话框自动继承 ``ui/theme.py`` 的全局暗色主题；进度条用 ``QProgressBar``
（检查阶段为不确定模式，需求 §31）。

**版式**（2026-10-20）：按 ``docs/设置页设计规范.md`` 附录 A 的**简化形态**排版 ——
本页是单分类、6 行、功能子对话框，所以省掉侧边栏与页头小标题，保留
「灰色说明 + 1px 分割线 + 16px 行距 + 左对齐文本 + 统一右基线 + 置灰联动」。

窗口 **840 × 635（宽高比 1.32）**，与"800 × 605"的原型同比例：

- 高度 635 是**实际排版**的结果 —— 每行控件按 QSS 的自然高度 30px 排（旧版
  605 是把行高从 30 压到 24 挤出来的，控件实际低于自己 minimumSizeHint）；
- 宽度按同一个比例回算：635 × 1.32 ≈ 840。760 是"最长提示行不折行"的下限，
  再窄提示就折行；860 以上字段列超过 700px 会显空，840 正好在中间。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QCoreApplication, Qt, Signal, Slot
from PySide6.QtWidgets import (
    QDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from mangaproof import APP_NAME
from mangaproof.config.settings import (
    SPEED_LIMIT_CHOICES,
    UPDATE_BRANCHES,
    UPDATE_CHANNELS,
    Settings,
    UpdateSettings,
)
from mangaproof.ui.update_jobs import UpdateJobs
from mangaproof.ui.update_worker import (
    CacheClearWorker,
    ProxyTestWorker,
    UpdateCheckWorker,
    UpdateDownloadWorker,
)
from mangaproof.ui.theme import COLOR_BORDER, COLOR_TEXT_DIM
from mangaproof.update import cdk_store
from mangaproof.update.cache import CacheClearReport, failed_report
from mangaproof.update.humanize import human_size, human_speed
from mangaproof.update.models import CheckOutcome, DownloadedPackage
from mangaproof.update.session import (
    PackageAction,
    UpdatePhase,
    UpdateSelection,
    UpdateSession,
)
from mangaproof.utils.platform import is_android_strict, is_source_run
from mangaproof.ui.widgets import PROXY_PLACEHOLDER, NoWheelComboBox

log = logging.getLogger("mangaproof.ui.update_dialog")

# ---------------------------------------------------------------------------
# 版式常量：对齐 docs/设置页设计规范.md（简化形态，见模块文档）
# ---------------------------------------------------------------------------

#: 窗口最小宽度（逻辑像素）。高度不写死，由内容算出（实测 635）。
#: 比例沿用定稿原型 800 × 605 ≈ 1.32 → 840 × 635 ≈ 1.32。
#: 760 是"最长提示行不折行"的下限；860 起字段列超过 700px 显得空。
DIALOG_MIN_WIDTH = 840

#: 四边内边距（规范要求左右相等；完整形态 24，小窗口按比例取 16）。
GUTTER = 16

#: 行距（规范 ROW_SPACING）。行高 30（QSS 自然高度）+ 16 = 46，与设置页同节距。
ROW_SPACING = 16

#: 文本 ↔ 控件间距。简化形态的落地值（见 dialogs.py 的 _ROW_FIELD_GAP）：
#: 横向明显小于竖向，文字才"贴着"控件，而不是与行距糊成一片。
ROW_LABEL_GAP = 6

#: 块间距：表单→说明、进度条→按钮。
BLOCK_GAP = 12

#: 进度条之前的间距：它属于"输出区"的一部分，比块间距再紧一点。
OUTPUT_GAP = 10

#: 按钮行**内部**的间距。必须显式写：``root.setSpacing(0)`` 会把 0 传给
#: 用 ``addLayout()`` 加进去的子布局，按钮会严丝合缝地粘在一起（实测 gap=0）。
BUTTON_GAP = 10

#: 状态区的**最小**高度（px）：内容超过就在这一块里滚动。
#: 是"下限"而不是"固定值"，这一点很关键 —— 见 :meth:`UpdateDialog._fit_status_height`
#: 的两条推理：下限保证表单永不被压缩；上不封顶则让**多余高度归输出区**。
#: 取值权衡：够放"发现新版本 + 文件 + 大小"而不用滚动，又不至于让空闲窗口太高。
STATUS_AREA_HEIGHT = 180

#: 渠道显示名（值 → UI 文案）
CHANNEL_LABELS: dict[str, str] = {
    "r2": "Cloudflare R2",
    "github": "GitHub Release",
    "mirrorchyan": "MirrorChyan（需 CDK）",
}

#: 分支显示名
BRANCH_LABELS: dict[str, str] = {
    "stable": "stable（正式版）",
    "beta": "beta（测试版）",
    "alpha": "alpha（内测版）",
}

#: 底部左侧按钮文案：**恒定不变**。它的语义只有一个——保存当前配置并检查更新；
#: 绝不再像旧版那样变成"立即更新 / 立即安装并重启"（那会让"保存"跟着动作跑掉）。
CHECK_BTN_TEXT = "保存并检查更新"

#: 底部右侧按钮文案：按状态在"下载 / 安装"之间切换，控件本身常驻置灰。
DOWNLOAD_BTN_TEXT = "下载更新"
INSTALL_BTN_TEXT = "安装更新"

#: 底部第三个按钮：清空两个升级缓存目录（需求 §36/§37）并重建。
#: 逻辑在 :mod:`mangaproof.update.cache`（**主程序侧**，与安装器无关）。
CACHE_BTN_TEXT = "清理升级缓存"

#: 清理成功后追加在结果后面的一行（与分支/渠道失效同一个语义：必须重新检查）
CACHE_CLEARED_HINT = "请重新点击「保存并检查更新」，再继续下载或安装。"

#: 检查完成后又改了分支/渠道 → 已查到的包跟当前选择不再对应，必须重新检查。
#: 写在输出区的详情行里（不动状态正文，用户仍能读到版本与更新说明）。
STALE_SELECTION_HINT = (
    "分支或渠道已更改，当前检查结果已失效：请重新点击「保存并检查更新」。"
)

#: MirrorChyan 渠道缺 CDK（需求 §11.8/§18：CDK 为空时不得发下载请求）。
#: 必须在界面这一层拦住 —— 否则底层抛的是内部措辞
#: "CDK 为空：不得发起 MirrorChyan 下载信息请求"，用户看不懂该做什么。
MIRRORCHYAN_NEEDS_CDK = (
    "MirrorChyan 渠道需要 CDK：请填写 MirrorChyan CDK 后重试，"
    "或把更新渠道改为 Cloudflare R2 / GitHub。"
)

#: 源码运行时写进输出区的提示：**只检查、不下载**。
#: 理由：更新包是打包好的二进制发行版（.zip / .tar.gz / .apk，见
#: ``update/detector.py`` 的 `_TARGETS`），对源码树没有意义 —— 源码运行的
#: 正确更新方式是 ``git pull``。判定见 `utils.platform.is_source_run()`。
SOURCE_RUN_HINT = (
    "当前以源码方式运行，不提供更新包下载。\n\n"
    "请在项目目录执行：\n"
    "    git pull\n"
    "以拉取最新源代码。"
)

#: 源码运行时右侧按钮的 tooltip。输出区已写完整版 :data:`SOURCE_RUN_HINT`，
#: 这里只留一句，避免长文把 tooltip 撑成一大块。
SOURCE_RUN_TOOLTIP = "源码运行不提供更新包下载：请在项目目录执行 git pull"

#: GitHub Token 输入框的占位文案。
#: 输入框为空时这段字就是唯一的说明，所以直接讲**用途**：绕过 IP 限速
#: （匿名配额 60 次/小时，用尽即 403 —— 本机实测过），而不是先说"仅某渠道需要"。
GITHUB_TOKEN_PLACEHOLDER = (
    "绕过 GitHub API 的 IP 限速（匿名只有 60 次/小时，用尽会被拒绝）"
)

#: 申请 GitHub Token 的官方入口（细粒度令牌，勾 Contents: read 即可）。
GITHUB_TOKEN_URL = "https://github.com/settings/personal-access-tokens/new"


def _speed_label(value: int) -> str:
    return "不限速" if value == 0 else f"{value} M"


class UpdateDialog(QDialog):
    """「关于 → 更新」打开的更新页面。"""

    #: 提交成功后通知观察者。主窗口通过同步回调决定是否可以继续检查或下载。
    settings_committed = Signal()
    #: 关闭对话框前把已校验的路径、摘要与本次下载的目标版本一并交给更新流程。
    package_install_requested = Signal(object)  # DownloadedPackage
    #: 兼容已有的二元组订阅者，两个信号只需订阅其一。
    install_requested = Signal(object)      # (Path, str)

    def __init__(
        self,
        settings: Settings,
        *,
        source_run: bool | None = None,
        android: bool | None = None,
        parent: QWidget | None = None,
        commit_settings: Callable[[Settings], bool] | None = None,
        jobs: UpdateJobs | None = None,
    ):
        """``source_run`` / ``android`` 仅供测试注入运行形态（照
        `utils/platform.is_source_run` 的可注入做法）：默认 ``None`` 表示按真实
        环境判定。刻意**在构造时定一次**，不在每次点击时重算 —— 运行形态在一次
        运行内不会变，而定下来之后「按钮是否可用」「输出区写什么」才是同一个判据，
        不会互相漂移。
        """
        super().__init__(parent)
        self.setWindowTitle(f"{APP_NAME} 更新")
        self.setModal(True)
        # 宽度按 docs/设置页设计规范.md 的简化形态定档（见模块文档的"版式"一节）
        self.setMinimumWidth(DIALOG_MIN_WIDTH)

        self._settings = settings
        self._commit_settings = commit_settings
        self._session = UpdateSession(
            source_run=is_source_run() if source_run is None else source_run,
            android=is_android_strict() if android is None else android,
        )
        # draft：点「取消」时丢弃，点「保存并检查更新」（或「下载更新」）时提交
        # （需求 §13）。**下载前也提交**：否则检查之后改的代理/限速只改界面，
        # 既不下发给下载线程也不写盘。
        self._draft = UpdateSettings.from_dict(settings.update.to_dict())
        self._jobs = jobs if jobs is not None else UpdateJobs()
        self._closed = False
        QCoreApplication.instance().aboutToQuit.connect(self._on_host_quit)

        try:
            self._build_ui()
            self._load_draft()
        except Exception:
            # 读取凭据或构建控件失败时，父窗口仍持有未完成的对话框。
            self.deleteLater()
            raise

    # -- 构建界面 ----------------------------------------------------------

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        # 四边同宽：规范只要求左右相等，但顶/底对称，窗口看起来才不"头重脚轻"。
        root.setContentsMargins(GUTTER, GUTTER, GUTTER, GUTTER)
        # 间距全部显式给：分割线上下按规范固定 ROW_SPACING，其余按层级 12/10 ——
        # 统一 spacing 做不出这种层次（设置页的页面布局也是同一套做法）。
        root.setSpacing(0)

        form = QFormLayout()
        # 文本统一左对齐（规范 §4）：QFormLayout 会自动把字段列算成
        # "本页最长标签 + ROW_LABEL_GAP"，于是所有控件左缘一致、右缘压基线。
        form.setLabelAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )
        form.setVerticalSpacing(ROW_SPACING)
        form.setHorizontalSpacing(ROW_LABEL_GAP)
        # 字段列一律吃掉剩余宽度：显式声明，避免 macOS 等平台默认策略把控件
        # 留在 sizeHint 宽度上（那样右边就与其他行对不齐了）
        form.setFieldGrowthPolicy(
            QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow
        )
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.DontWrapRows)

        #: 各行左侧文本：``_set_form_enabled()`` 里要与控件一起置灰
        self._row_labels: list[QLabel] = []

        self.branch_combo = NoWheelComboBox()
        for value in UPDATE_BRANCHES:
            self.branch_combo.addItem(BRANCH_LABELS.get(value, value), value)
        self._add_row(form, "更新分支", self.branch_combo)

        self.channel_combo = NoWheelComboBox()
        for value in UPDATE_CHANNELS:
            self.channel_combo.addItem(CHANNEL_LABELS.get(value, value), value)
        self._add_row(form, "更新渠道", self.channel_combo)

        self.cdk_edit = QLineEdit()
        self.cdk_edit.setPlaceholderText("仅 MirrorChyan 渠道需要；留空则只能走 R2 / GitHub")
        self.cdk_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._add_row(form, "MirrorChyan CDK", self.cdk_edit)

        # GitHub Token（2026-10-20）：与 CDK 并排放在一起——两者都是凭据，
        # 都是"改完不立即生效、点动作按钮才落盘"。Password 回显同为防肩窥。
        # 文本更改只记录编辑意图，不影响结果有效性和下载按钮状态。
        self.token_edit = QLineEdit()
        self.token_edit.setPlaceholderText(GITHUB_TOKEN_PLACEHOLDER)
        self.token_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.token_edit.setToolTip(
            "GitHub 的匿名 API 配额是 60 次/小时/IP，用尽后下载会失败。\n"
            "填写后只用于 api.github.com 的接口请求，不会随更新包下载发出。\n"
            f"申请（细粒度令牌，勾 Contents: read）：{GITHUB_TOKEN_URL}"
        )
        self._add_row(form, "GitHub Token", self.token_edit)

        # 「代理」行 = 输入框 + 测试按钮，两者贴齐字段列的两端。
        # 复合控件默认带一圈内容边距、且默认按 sizeHint 摆放（不跟着列宽伸展），
        # 结果是输入框左边比别的行右 9px、按钮右边比别的行左 9px、整体还短一截。
        # 对策：内容边距归零 + 水平方向声明 Expanding（见 _proxy_row）。
        self.proxy_edit = QLineEdit()
        # 占位文字与「监制数据同步 → 代理」共用同一句（PROXY_PLACEHOLDER），
        # 两处灰字必须逐字一致（2026-10-20 需求方）。
        self.proxy_edit.setPlaceholderText(PROXY_PLACEHOLDER)
        self.proxy_test_btn = QPushButton("测试代理")
        self.proxy_test_btn.clicked.connect(self._on_test_proxy)
        # 宽度钉死：文字在「测试代理 / 测试中…」之间来回换，不钉死输入框就会
        # 跟着一伸一缩（右边界虽然仍对齐，但看着在抖）
        self.proxy_test_btn.setFixedWidth(
            max(self.proxy_test_btn.sizeHint().width(),
                self.proxy_test_btn.minimumSizeHint().width())
        )
        self._add_row(form, "代理", self._proxy_row())

        self.speed_combo = NoWheelComboBox()
        for value in SPEED_LIMIT_CHOICES:
            self.speed_combo.addItem(_speed_label(value), value)
        self._add_row(form, "下载限速", self.speed_combo)

        root.addLayout(form)
        # 说明区上留空用 ROW_SPACING（与下方、与分割线同一个常量）：实测视觉值 =
        # 布局值 + 1px（富文本行框），所以上下都是 17px，与「分割线 → 状态区首行」
        # 的 18px 只差 1px 行框内边距；关键是不能让它再随窗口变 —— 多余高度归状态区
        # （见 _fit_status_height 的 2026-10-20 说明）。
        root.addSpacing(ROW_SPACING)

        self.hint_label = QLabel()
        self.hint_label.setWordWrap(True)
        self.hint_label.setObjectName("updateHint")
        # 注意：**不要**给这里加 Fixed/Maximum 竖向策略来"防止被撑开"——
        # wordWrap 标签的 sizeHint 是按旧的（未布局的）宽度算的，实测会被钉成
        # 6 行 108px。真正的对策是让多余高度归状态区（见 _fit_status_height）。
        # 提示行里带"申请 GitHub Token"的链接：沿用关于页的做法，
        # 交给 QLabel 直接调系统浏览器（about_dialog.py 同款）。
        self.hint_label.setTextFormat(Qt.TextFormat.RichText)
        self.hint_label.setOpenExternalLinks(True)
        # 规范 §3：说明是灰色小字，不能和正文一个颜色（否则读起来像第 7 行设置）
        self.hint_label.setStyleSheet(f"color: {COLOR_TEXT_DIM};")
        root.addWidget(self.hint_label)

        # 分割线：照抄设置页 settingsDivider（1px 实线 + COLOR_BORDER）。
        # 原来用 QFrame.HLine + Sunken，实测渲染出来是 3px 的凹槽，
        # 与设置页那条细线完全不是一种东西。
        root.addSpacing(ROW_SPACING)
        divider = QFrame()
        divider.setObjectName("updateDivider")
        divider.setFrameShape(QFrame.Shape.NoFrame)
        divider.setFixedHeight(1)
        divider.setStyleSheet(f"background: {COLOR_BORDER}; border: none;")
        root.addWidget(divider)
        root.addSpacing(ROW_SPACING)

        # 状态区（对话框下半的"输出区"）放在**固定高度**的滚动容器里：
        # 文案再长也只在这里滚动，绝不撑大窗口、更不反过来压缩上面表单的行高
        # （见 _fit_status_height 与 _clear_output）。
        self.status_area = QScrollArea()
        self.status_area.setWidgetResizable(True)
        self.status_area.setFrameShape(QFrame.Shape.NoFrame)
        self.status_area.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.status_area.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        status_body = QWidget()
        status_layout = QVBoxLayout(status_body)
        status_layout.setContentsMargins(0, 0, 0, 0)
        status_layout.setSpacing(6)

        # 提示行（2026-10-20）：放**输出区顶部**，只承载"需要知道但不该中断流程"
        # 的提示（GitHub Token 被拒后回落匿名、服务端未给 SHA-256 等）。
        # 不写进 status_label 的原因：下载进度每 100ms 重写一次正文，
        # 写正文等于提示只闪 0.1 秒。放在滚动容器里则长度再长也不会撑窗口、
        # 更不会去压 QFormLayout 的行高（见 _fit_status_height）。
        self.notice_label = QLabel("")
        self.notice_label.setObjectName("updateNotice")
        self.notice_label.setWordWrap(True)
        self.notice_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.notice_label.setVisible(False)
        status_layout.addWidget(self.notice_label)

        self.status_label = QLabel("选择分支与渠道后点击「保存并检查更新」。")
        self.status_label.setWordWrap(True)
        self.status_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.status_label.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop
        )
        status_layout.addWidget(self.status_label)

        self.detail_label = QLabel("")
        self.detail_label.setWordWrap(True)
        self.detail_label.setVisible(False)
        status_layout.addWidget(self.detail_label)
        # 注意：这里**不加** addStretch。加了下方的弹性空间会顶掉滚动条，
        # 长文案就只能被裁掉、滚不动了；内容比视口矮时由 body 的最小高度决定，
        # 不会把文字拉散。
        self.status_area.setWidget(status_body)
        root.addWidget(self.status_area, 1)

        root.addSpacing(OUTPUT_GAP)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        # 进度条**常驻占位**、空闲时禁用置灰，不做 show/hide 切换：
        # 隐藏的控件不参与布局，一露头 Qt 就得在现有窗口高度里重新分配空间——
        # 抢不到高度时 QFormLayout 会去压行高，表现为「代理」那一行被压扁
        # （实测 30px → 12px）。常驻占位后表单高度恒定，最小高度也一次算准，
        # 任何状态切换都不可能再挤上面的表单。
        self.progress.setMinimumHeight(self.progress.sizeHint().height())
        self.progress.setEnabled(False)
        root.addWidget(self.progress)
        root.addSpacing(BLOCK_GAP)

        buttons = QHBoxLayout()
        # 显式给定间距（见 BUTTON_GAP 的说明）：不写的话会被上层布局的 0 间距继承，
        # 三个动作按钮直接贴在一起。
        buttons.setSpacing(BUTTON_GAP)
        # 左：语义恒定（保存 + 检查）。右：常驻置灰，按状态在"下载 / 安装"间切换。
        self.check_btn = QPushButton(CHECK_BTN_TEXT)
        self.check_btn.setDefault(True)
        self.check_btn.clicked.connect(self._start_check)

        self.download_btn = QPushButton(DOWNLOAD_BTN_TEXT)
        self.download_btn.clicked.connect(self._on_download_clicked)
        # 宽度钉死成「下载更新 / 安装更新」里较宽的那个：文案会来回换，
        # 不钉死按钮就会跟着一伸一缩（与「测试代理」按钮同一个理由）。
        # 常驻置灰而不是 show/hide：隐藏的控件不参与布局，一露头就得重排
        # （按钮行只需 ~256px，远小于窗口最小宽 840px，重排虽不至于撑大
        # 窗口，但会让按钮左右位置在状态切换时抖动）。
        widest = 0
        for label in (DOWNLOAD_BTN_TEXT, INSTALL_BTN_TEXT):
            self.download_btn.setText(label)
            widest = max(
                widest,
                self.download_btn.sizeHint().width(),
                self.download_btn.minimumSizeHint().width(),
            )
        self.download_btn.setFixedWidth(widest)
        self.download_btn.setText(DOWNLOAD_BTN_TEXT)

        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.clicked.connect(self.reject)
        # 需求 §11.7：动作按钮在左、取消在右 —— 用 HBox 固定，不交给 QDialogButtonBox。
        # 三个动作按钮**紧挨着排在最左**（清理升级缓存属于更新流程的一部分，
        # 不跟「取消」凑在一起），右侧留 stretch 把取消推到边上。
        buttons.addWidget(self.check_btn)
        buttons.addWidget(self.download_btn)

        self.cache_btn = QPushButton(CACHE_BTN_TEXT)
        self.cache_btn.clicked.connect(self._on_cache_clicked)
        buttons.addWidget(self.cache_btn)

        buttons.addStretch(1)
        buttons.addWidget(self.cancel_btn)
        root.addLayout(buttons)
        #: 按钮行的布局引用：位置是需求 §11.7 的硬要求，测试要能直接断言顺序
        self.action_row = buttons

        self._update_hint()
        self._fit_status_height()
        self._sync_actions()

        # 「检查完之后把分支/渠道改掉」→ 已查到的包不再与选择对应，右侧按钮置灰
        # 并提示重查（需求 §13 的补强）。连接必须放在按钮构造之后：
        # 上面的 addItem 也会发 currentIndexChanged，那时按钮还不存在。
        self.branch_combo.currentIndexChanged.connect(self._on_selection_changed)
        self.channel_combo.currentIndexChanged.connect(self._on_selection_changed)

    # -- 布局辅助 ----------------------------------------------------------

    def _add_row(self, form: QFormLayout, text: str, widget: QWidget) -> QLabel:
        """加一行设置：左侧文本 + 右侧控件（规范 §4）。

        用显式的 :class:`QLabel` 而不是 ``form.addRow("文字", 控件)``，为了三件事：

        1. **能置灰**：标签需要一个 objectName 才能在 ``theme.py`` 里写
           ``:disabled`` 颜色 —— 全局样式表的 ``color`` 会盖掉禁用态调色板，
           不显式写就是"控件灰了、文字还亮着"（docs/开发踩坑记录.md 第 2 条）；
        2. **tooltip 复制**（规范 §9）：鼠标停在文字上也能看到控件说明；
        3. 记住这些标签，:meth:`_set_form_enabled` 里与控件一起置灰。
        """
        label = QLabel(text)
        label.setObjectName("updateRowLabel")
        if widget.toolTip():
            label.setToolTip(widget.toolTip())
        form.addRow(label, widget)
        self._row_labels.append(label)
        return label

    def _proxy_row(self) -> QWidget:
        """「代理」行的复合控件：输入框 + 测试按钮。

        QFormLayout 只支持「标签 / 字段」两列，塞不进第三个控件，所以按钮必须
        和输入框待在同一个字段里。要让它与其他行的边界严格对齐，两个条件缺一不可：

        1. 内容边距归零——默认边距会把输入框左边界推进去、把按钮右边界拉出来；
        2. 水平方向 ``Expanding``——默认 ``Preferred`` 时 QFormLayout 只按
           ``sizeHint`` 给宽度，整行会比别的字段短一截（右边对不齐）。
        """
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        row.addWidget(self.proxy_edit, 1)
        row.addWidget(self.proxy_test_btn)
        widget = QWidget()
        widget.setLayout(row)
        widget.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        return widget

    def _clear_output(self) -> None:
        """清空下半的"输出区"（状态正文 + 提示行 + 详情行 + 滚动位置）。

        每次开始一个新动作（检查 / 下载 / 测试代理）都先清一遍：
        否则上一轮的"发现新版本…"会留在下面，用户分不清哪条是这次的结论；
        滚动位置也一并回到顶部，新文案从第一行开始读。
        """
        self.notice_label.clear()
        self.notice_label.setVisible(False)
        self.status_label.clear()
        self.detail_label.clear()
        self.detail_label.setVisible(False)
        self.status_area.verticalScrollBar().setValue(0)

    def _show_notice(self, text: str) -> None:
        """把一条提示追加到输出区顶部的提示行（只显示，不打断流程）。

        多条提示按行累加（一次下载可能同时有"Token 被拒"与"跳过校验"两条），
        由 :meth:`_clear_output` 在下一个动作开始时清空。
        滚动条拉回顶部：提示在正文上方，不拉回去就只能看到正文。
        """
        text = (text or "").strip()
        if not text:
            return
        existing = self.notice_label.text()
        self.notice_label.setText(f"{existing}\n{text}" if existing else text)
        self.notice_label.setVisible(True)
        self.status_area.verticalScrollBar().setValue(0)

    def _reset_progress(self) -> None:
        """进度条回到空闲态：禁用置灰、显示 0%（占位始终保留）。"""
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setEnabled(False)

    def _show_progress(self) -> None:
        """让进度条进入工作态（控件常驻占位，这里只是解除禁用）。"""
        self.progress.setEnabled(True)

    def _fit_status_height(self) -> None:
        """状态区最小高度 + 窗口最小高度一次算准（表单永不被压扁）。

        为什么需要它：状态文案（"发现新版本"里带更新说明、失败原因）变化时，
        Qt 只在窗口大小不变的假设下重排布局——空间不够时 QFormLayout 会自己
        压缩行高（实测「代理」行被压到 12px）。所以：

        - 状态区**最小**高度为 :data:`STATUS_AREA_HEIGHT`，文案长了只自己滚动；
          **下限**这一步挡住"被压缩"：状态区不会低于 180，行高就恒定了；
        - 进度条常驻占位（见 :meth:`_build_ui`），最小高度里天然含它的位置，
          所以「检查中」只是把它点亮，不会中途多出一个控件来抢高度；
        - 窗口最小高度取布局自己算出来的 ``minimumSize``，再留 8px 余量吸收
          Qt 内部取整误差。

        2026-10-20 追加：**上不封顶**（``Expanding``），让窗口比最小高度高出来的
        部分归输出区。原先这里写的是 ``setFixedHeight``，看似更稳，实测却是个坑：
        页面上只有说明标签 ``hint_label`` 允许长高（状态区被钉死、进度条与按钮行
        固定），多余高度全灌进那个 QLabel，而 QLabel 默认把文字垂直居中 ——
        于是两行灰字的上下留空随窗口一起膨胀（840×700 时上下各 46/51px），
        而「分割线 → 状态区文字」那段始终 18px，看着就是"这两行飘在空中"。
        让状态区吃下余量后，说明标签高度恒为两行（36px）、留空恒定。
        """
        self.status_area.setMinimumHeight(STATUS_AREA_HEIGHT)
        self.status_area.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        self.setMinimumHeight(self.layout().minimumSize().height() + 8)

    def _load_draft(self) -> None:
        self._select(self.branch_combo, self._draft.branch)
        self._select(self.channel_combo, self._draft.channel)
        self._select(self.speed_combo, self._draft.speed_limit)
        self.proxy_edit.setText(self._draft.proxy)
        self.cdk_edit.setText(cdk_store.load_cdk(self._draft))
        self.token_edit.setText(cdk_store.load_github_token(self._draft))
        # 填表后再跟踪编辑。系统凭据库读失败也会显示空白，不能当成主动清空。
        self._cdk_edited = self._token_edited = False
        self.cdk_edit.textChanged.connect(self._on_cdk_edited)
        self.token_edit.textChanged.connect(self._on_token_edited)

    @Slot()
    def _on_cdk_edited(self) -> None:
        self._cdk_edited = True

    @Slot()
    def _on_token_edited(self) -> None:
        self._token_edited = True

    @staticmethod
    def _select(combo, value) -> None:
        index = combo.findData(value)
        combo.setCurrentIndex(index if index >= 0 else 0)

    def _update_hint(self, *, committed: bool = False, cleanup_failed: bool = False) -> None:
        """说明行（规范 §3 的"灰色说明"）：两句话，不再是一大段。

        2026-10-20 按设置页规范简化：第一行讲凭证存哪 + 代理/限速的适用范围，
        第二行给"去哪里申请 GitHub Token"的可点链接。位置留在表单下方、
        分割线上方 —— 它说的是上面这些字段，分割线之后才是输出区。
        （"Token 用来绕过 IP 限速"写在输入框的占位文案里：框为空时那段字
        就是唯一的说明，比堆在这里更贴近用户正在看的地方。）
        """
        # 用构造时定下的 self._session.android，而不是再调一次 is_android_strict()：
        # 同一页里的运行形态判据只应有一个来源（也便于测试注入）。
        plaintext = []
        if self._draft.cdk:
            plaintext.append("CDK")
        if self._draft.github_token:
            plaintext.append("GitHub Token")
        if self._session.android:
            storage = "凭证保存在应用私有目录（受安卓沙箱保护）"
        elif plaintext:
            storage = "、".join(plaintext) + " 以明文保存在 settings.json"
        elif committed:
            storage = (
                "凭证已保存到系统凭据库（keyring）"
                if self.cdk_edit.text().strip() or self.token_edit.text().strip()
                else "本次没有写入新凭证"
            )
        elif cdk_store.keyring_available():
            storage = "凭证保存在系统凭据库（keyring），不写入配置文件"
        else:
            storage = "系统凭据库不可用，凭证将明文保存在 settings.json"
        if cleanup_failed:
            storage += "。无法确认系统凭据库中的旧凭证已清除，请手动核对"
        self.hint_label.setText(
            f"{storage}；代理与限速仅对 R2 / GitHub 生效。<br>"
            "GitHub Token 申请："
            f"<a href='{GITHUB_TOKEN_URL}'>github.com/settings/personal-access-tokens</a>"
        )

    # -- 表单 ↔ draft ------------------------------------------------------

    def _collect_draft(self) -> UpdateSettings:
        # 每次从当前生效设置开始。上次提交失败的回退标记或明文不能混入重试。
        return replace(
            self._settings.update,
            branch=self.branch_combo.currentData(),
            channel=self.channel_combo.currentData(),
            speed_limit=self.speed_combo.currentData(),
            proxy=self.proxy_edit.text().strip(),
        )

    def _commit(self) -> bool:
        """把 draft 提交到真实设置并发信号（需求 §13：保存由两个动作按钮触发）。

        「取消」不调用它 —— 未执行任何动作的修改直接丢弃。

        2026-10-20：GitHub Token 与 CDK 一起提交，语义完全一致；
        **清空 = 两处都删**（keyring 条目 + settings.json 明文），
        见 :mod:`mangaproof.update.cdk_store`。
        """
        draft = self._collect_draft()
        cdk = self.cdk_edit.text() if self._cdk_edited else None
        token = self.token_edit.text() if self._token_edited else None

        def persist() -> bool:
            if self._commit_settings is not None:
                return self._commit_settings(replace(self._settings, update=draft))
            self._settings.update = draft
            return True

        status = cdk_store.commit_credentials(draft, cdk, token, persist)
        if status == cdk_store.CommitStatus.ROLLBACK_FAILED:
            self._show_hint("设置保存失败，无法确认系统凭据库已恢复，请核对 CDK 和 Token。")
            return False
        if status == cdk_store.CommitStatus.SAVE_FAILED:
            self._show_hint("设置保存失败，请重试。")
            return False
        self._draft = replace(draft)
        if cdk == self.cdk_edit.text():
            self._cdk_edited = False
        if token == self.token_edit.text():
            self._token_edited = False
        if cdk is not None or token is not None:
            self._update_hint(
                committed=True, cleanup_failed=status == cdk_store.CommitStatus.CLEANUP_FAILED,
            )
        self.settings_committed.emit()
        return True

    # -- 按钮行为 ----------------------------------------------------------

    def _selection(self) -> UpdateSelection:
        return UpdateSelection(
            self.branch_combo.currentData(), self.channel_combo.currentData(),
        )

    def _package_action(self) -> PackageAction:
        return self._session.package_action(
            self._selection(), has_cdk=bool(self.cdk_edit.text().strip()),
        )

    def _on_download_clicked(self) -> None:
        """点击时重新判断，阻止排队信号绕过按钮置灰或提交无效配置。"""
        if self._closed:
            return
        action = self._package_action()
        if action is PackageAction.INSTALL:
            package = self._session.package
            if package is not None:
                # 桌面安装需要退出主程序。Android 直接交给系统，关窗时照常托管线程。
                if not self._session.android and not self._jobs.cancel_and_wait():
                    self._show_hint("更新后台任务仍在收尾，请稍后点击「安装更新」重试。")
                    return
                self.package_install_requested.emit(package)
                self.install_requested.emit((package.path, package.sha256))
                self.accept()
        elif action is PackageAction.DOWNLOAD:
            self._start_download()
        elif action is PackageAction.NEEDS_CDK:
            self._show_hint(MIRRORCHYAN_NEEDS_CDK)
        elif action is PackageAction.STALE:
            self._sync_actions()
        elif action is PackageAction.SOURCE_RUN:
            self._show_hint(SOURCE_RUN_HINT)

    def _on_selection_changed(self, *_args) -> None:
        """分支/渠道被改动 → 重新判定右侧按钮（可能失效，也可能改回原值而恢复）。"""
        self._sync_actions()

    # -- 清理升级缓存（主程序侧，需求 §36/§37） ----------------------------

    def _on_cache_clicked(self) -> None:
        """清空两个升级缓存目录（先确认，再交给后台线程）。

        默认按钮是「取消」：这是唯一一个会删掉用户磁盘上东西的动作，
        虽然都落在临时目录里，也不该一个回车就执行。
        """
        if self._closed or not self._session.can_clear or not self._confirm_cache_clear():
            return
        if self._closed or not self._session.start_clear():
            return
        self._set_form_enabled(False)
        self._clear_output()
        self.status_label.setText("正在清理升级缓存……")
        self.progress.setRange(0, 0)         # 不确定进度：目录里可能有上百 MB
        self._show_progress()
        self._sync_actions()

        self._jobs.start(
            self, CacheClearWorker(), success=self._on_cache_cleared, writes_files=True,
            failure=lambda exc: self._on_cache_cleared(failed_report(str(exc))),
        )

    def _confirm_cache_clear(self) -> bool:
        """弹窗确认（正文由 :func:`mangaproof.update.cache.confirm_text` 提供）。"""
        from PySide6.QtWidgets import QMessageBox

        from mangaproof.update.cache import confirm_text

        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(CACHE_BTN_TEXT)
        box.setText(confirm_text())
        clear_btn = box.addButton("清理", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(box.buttons()[-1])       # 默认落在「取消」上
        box.exec()
        return box.clickedButton() is clear_btn

    def _on_cache_cleared(self, report: CacheClearReport) -> None:
        """清理结束：如实展示结果，并让本轮检查结果作废（必须重新检查）。"""
        if self._session.phase is not UpdatePhase.CLEARING:
            return
        had_result = self._session.finish_clear()
        self._reset_progress()
        self._set_form_enabled(True)
        self._clear_output()
        self.cancel_btn.setText("取消")

        lines = [report.summary()]
        if had_result:
            lines += ["", CACHE_CLEARED_HINT]
        self.status_label.setText("\n".join(lines))
        if not report.ok:
            log.warning("升级缓存未完全清理：%s", self.status_label.text())
        self._sync_actions()

    # -- 按钮/提示的唯一推导出口 -------------------------------------------

    def _download_tooltip(self, action: PackageAction) -> str:
        if action is PackageAction.SOURCE_RUN:
            return SOURCE_RUN_TOOLTIP
        if action is PackageAction.STALE:
            return STALE_SELECTION_HINT
        if action is PackageAction.INSTALL:
            return "启动安装器安装已下载的更新包（安装时程序会退出并重启）"
        if action.enabled:
            return "下载并校验更新包"
        if self._session.phase is UpdatePhase.CHECKING:
            return "正在检查更新，请稍候"
        if self._session.phase is UpdatePhase.DOWNLOADING:
            return "正在下载更新包，请稍候"
        return "请先点击「保存并检查更新」"

    def _sync_actions(self) -> None:
        """按当前状态刷新底部两个动作按钮 —— **唯一**改它们文案/可用性的地方。

        集中在这里的原因：旧版散落 7 处 ``setText``（检查/立即更新/立即安装并重启），
        状态一多就出现"按钮停在上一个动作的文案上"这类漂移。
        """
        busy = self._session.busy
        done = self._session.phase is UpdatePhase.READY
        action = self._package_action()

        # 三个动作按钮：忙碌时全部不可点（取消仍可用）
        self.check_btn.setText(CHECK_BTN_TEXT)
        self.check_btn.setEnabled(not busy)
        self.check_btn.setToolTip(
            "正在忙，请等待当前动作结束" if busy else "保存当前配置并检查更新"
        )

        self.download_btn.setText(INSTALL_BTN_TEXT if done else DOWNLOAD_BTN_TEXT)
        self.download_btn.setEnabled(action.enabled)
        self.download_btn.setToolTip(self._download_tooltip(action))

        self.cache_btn.setText(CACHE_BTN_TEXT)
        # Android：**恒置灰**（需求方决策）。那两个目录（更新包 / 安装器副本）是
        # 桌面安装器体系的东西：安卓没有独立安装器，更新包也已落到系统 Download
        # （不在那两个目录里），清它既无事可做、又会让人以为能清掉已下载的 APK。
        # 沿用"常驻置灰、不做 show/hide"的既有约定。
        self.cache_btn.setEnabled(self._session.can_clear)
        if self._session.android:
            tooltip = "Android 的更新包由系统包管理器管理，无需在此清理"
        elif busy:
            tooltip = "正在忙，请等待当前动作结束"
        else:
            tooltip = "清空两个升级缓存目录（更新包 / 安装器副本）并重建，之后需要重新检查更新"
        self.cache_btn.setToolTip(tooltip)

        self._refresh_stale_hint()

    def _show_hint(self, text: str) -> None:
        """把一条提示写进输出区的详情行（不动状态正文，信息不丢）。"""
        self.detail_label.setText(text)
        self.detail_label.setVisible(True)

    def _refresh_stale_hint(self) -> None:
        """"结果已失效"提示只在需要时出现，改回原值就撤掉。

        判据直接看详情行当前文本，不另存一个布尔量 —— 那一行还可能被下载进度
        （"已下载 / 总量 + 速度"）或 CDK 缺失提示占用，多存一份状态就会不一致。
        """
        if self._session.stale(self._selection()):
            if self.detail_label.text() != STALE_SELECTION_HINT:
                self._show_hint(STALE_SELECTION_HINT)
        elif self.detail_label.text() == STALE_SELECTION_HINT:
            self.detail_label.clear()
            self.detail_label.setVisible(False)

    @Slot()
    def _on_host_quit(self) -> None:
        # 独立使用时宿主可能重启事件循环。退出模态状态并封住迟到的按钮事件，
        # 等待或脱离仍由线程所有者负责。
        if not self._closed:
            self._closed = True
            self._jobs.cancel_for_exit()
            super().done(QDialog.DialogCode.Rejected)

    def done(self, result: int) -> None:
        # Esc、取消、标题栏关闭和安装后的 accept 都经过这里。
        if self._closed:
            return
        self._closed = True
        self._jobs.cancel_and_wait()
        super().done(result)

    # -- 检查更新 ----------------------------------------------------------

    def _start_check(self) -> None:
        if self._closed or self._session.busy:
            return
        if not self._commit() or self._closed:
            return
        # 只有提交成功才清除旧包。记录实际传给检查线程的分支与渠道。
        selection = UpdateSelection(self._draft.branch, self._draft.channel)
        if not self._session.start_check(selection):
            return
        self._set_form_enabled(False)
        self._clear_output()
        self.cancel_btn.setText("取消")      # 下载完成后这里是「稍后」，新一轮要还原
        self.status_label.setText("正在检查更新……")
        self.progress.setRange(0, 0)         # 需求 §31：不确定进度条
        self._show_progress()
        self._sync_actions()

        worker = UpdateCheckWorker(
            branch=self._draft.branch,
            source=self._draft.channel,
            proxy=self._draft.proxy,
            # GitHub 渠道的"大小探测"要带 token（与下载阶段同一个请求）。
            # 必须读控件：_commit() 写 keyring 成功时 draft.github_token 已被清空。
            github_token=self.token_edit.text().strip(),
        )
        self._jobs.start(
            self, worker, progress=self.status_label.setText,
            success=self._on_check_ok, failure=self._on_check_failed,
        )

    def _on_check_ok(self, outcome: CheckOutcome) -> None:
        if not self._session.finish_check(outcome):
            return
        self._reset_progress()
        self._set_form_enabled(True)
        # GitHub Token 被拒后回落匿名、或大小探测失败的具体原因：写到提示行，
        # 正文只报结论（"发现新版本 …"），原因读得到但不干扰。
        if outcome.notice:
            self._show_notice(outcome.notice)

        result = outcome.result
        if result is None:
            self.status_label.setText(outcome.message)
            self._sync_actions()
            return

        if self._session.phase is UpdatePhase.UP_TO_DATE:
            # 需求 §32
            self.status_label.setText(
                "当前已经是最新版本\n\n"
                f"当前版本：{result.current_display}\n"
                f"更新分支：{result.branch}"
            )
            self._sync_actions()
            return

        # 需求 §33：不自动下载，等用户点「下载更新」
        size_text = human_size(outcome.filesize) if outcome.filesize else (
            outcome.size_note or "—"
        )
        note = f"\n\n更新说明：\n{result.release.release_note}" if result.release.release_note else ""
        # 源码运行：把"该怎么更新"插在版本行之后、分支/文件/大小之前。
        # 位置不是随手放的 —— 输出区固定 180px（STATUS_AREA_HEIGHT）且每个新动作
        # 都会把滚动位置归零（_clear_output），提示必须落在**首屏**，否则用户只看到
        # 一个灰掉的「下载更新」而读不到原因。文件/大小仍按需求照旧显示，只是排在后面。
        guidance = f"\n\n{SOURCE_RUN_HINT}" if self._session.source_run else ""
        self.status_label.setText(
            "发现新版本\n\n"
            f"当前版本：{result.current_display}\n"
            f"最新版本：{result.latest_display}"
            f"{guidance}\n\n"
            f"分支：{result.branch}\n\n"
            f"文件：\n{outcome.filename or '—'}\n\n"
            f"大小：\n{size_text}{note}"
        )
        self._sync_actions()

    def _on_check_failed(self, error: Exception) -> None:
        if not self._session.fail_check():
            return
        self._reset_progress()
        self._set_form_enabled(True)
        self.status_label.setText(self._error_text(error))
        self._sync_actions()

    # -- 下载 --------------------------------------------------------------

    def _start_download(self) -> None:
        # 需求 §13 的补强：下载前把"用户此刻看到的配置"提交并落盘。
        # 旧版不提交 —— 检查完之后改的代理/限速既不下发也不保存，改了等于没改。
        if not self._commit() or self._closed:
            return

        from mangaproof.update import detector

        target = detector.current_target()
        if target is None:
            self.status_label.setText("当前系统架构暂不支持更新")
            return

        cdk = self.cdk_edit.text().strip()
        release = self._session.start_download(self._selection(), has_cdk=bool(cdk))
        if release is None:
            self._sync_actions()
            return
        # 目录准备也可能失败。先作废代理回调，避免它覆盖下载错误。
        self._jobs.cancel()
        try:
            dest_dir = self._download_dir()
        except OSError as exc:
            self._on_download_failed(exc)
            return
        self._set_form_enabled(False)
        self._clear_output()
        self.status_label.setText("正在准备下载……")
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self._show_progress()
        self._sync_actions()

        worker = UpdateDownloadWorker(
            branch=self._draft.branch,
            source=self._draft.channel,
            release=release,
            target=target,
            dest_dir=dest_dir,
            proxy=self._draft.proxy,
            speed_limit_mbps=self._draft.speed_limit,
            cdk=cdk,
            github_token=self.token_edit.text().strip(),
        )
        self._jobs.start(
            self, worker, progress=self._on_download_progress, notice=self._show_notice,
            success=lambda _path: self._on_download_ok(worker.package),
            failure=self._on_download_failed, writes_files=True,
        )

    def _download_dir(self) -> Path:
        """更新包下载目录。

        - 桌面（需求 §36/§37）：Windows 用 TEMP，Linux/macOS 用 CACHE；
        - **Android（需求 §65）**：落到**系统 Download**（`/storage/emulated/0/Download`）
          而不是应用私有目录 —— 因为 APK 要交给系统包管理器安装，放在 Download
          既符合需求原文，也让用户能在文件管理器里看到/重试这个安装包
          （决策 A1；不自动清理，见决策 B2）。

          ⚠️ 该目录需要用户已授予「所有文件访问」（清单已声明
          `MANAGE_EXTERNAL_STORAGE`，见 scripts/android/build_android.py）；
          未授予时这里会在下载阶段如实报错，不会静默失败。
        """
        if self._session.android:
            # 直接取 android 模块，不走 platform.current()：后者按**真实**平台分发，
            # 而这个分支由构造时定下的 self._session.android 决定（测试可注入）。生产环境里
            # 两者一致，但显式取模块才能让"安卓分支"在桌面单测里也跑得起来。
            from mangaproof.update.platform import android as android_platform

            return android_platform.download_dir()
        from mangaproof.update.platform_dirs import update_package_dir

        return update_package_dir()

    def _on_download_progress(
        self, done: int, total: int | None, speed: float | None, phase: str
    ) -> None:
        self.status_label.setText(f"{phase}…" if phase.endswith("…") is False else phase)
        total_int = int(total) if isinstance(total, int) and total > 0 else None
        if total_int:
            percent = min(100, int(done * 100 / total_int))
            self.progress.setRange(0, 100)
            self.progress.setValue(percent)
        else:
            self.progress.setRange(0, 0)     # 需求 §34：无 Content-Length 用不确定进度
        parts = [f"{human_size(done)} / {human_size(total_int) if total_int else '未知'}"]
        if isinstance(speed, (int, float)) and speed:
            parts.append(f"速度：{human_speed(float(speed))}")
        # 详情行是"已下载 / 总量 + 速度"的唯一去处，必须显式可见：
        # _clear_output() 在下载开始时会把它藏起来（避免上一轮的残留），
        # 这里只 setText 不 setVisible 的话进度数字就永远看不到了。
        self.detail_label.setVisible(True)
        self.detail_label.setText("　".join(parts))

    def _on_download_ok(self, package: DownloadedPackage | None) -> None:
        if package is None:
            self._on_download_failed(ValueError("未收到已校验的更新包"))
            return
        try:
            if not self._session.finish_package(package):
                return
        except ValueError as exc:
            self._on_download_failed(exc)
            return
        self.progress.setRange(0, 100)
        self.progress.setValue(100)
        path, digest = package.path, package.sha256
        tail = (
            "点击「安装更新」将调起系统安装器完成安装。"
            if self._session.android
            else "点击「安装更新」将启动安装器：程序会退出并在安装完成后重启。"
        )
        self.status_label.setText(
            "更新包已下载并通过校验\n\n"
            f"文件：{path.name}\n"
            f"SHA-256：{digest}\n\n"
            f"{tail}"
        )
        self.detail_label.setText(str(path))
        self.detail_label.setVisible(True)
        self._set_form_enabled(False)
        self.cancel_btn.setText("稍后")
        self._sync_actions()

    def _on_download_failed(self, error: Exception) -> None:
        from mangaproof.update.downloader import DownloadCancelled

        if not self._session.fail_download():
            return
        self._reset_progress()
        self._set_form_enabled(True)
        self.detail_label.setVisible(False)
        if isinstance(error, DownloadCancelled):
            self.status_label.setText("已取消下载。")
        else:
            self.status_label.setText(self._error_text(error))
        self._sync_actions()

    # -- 代理测试 ----------------------------------------------------------

    def _on_test_proxy(self) -> None:
        if self._closed or not self.proxy_test_btn.isEnabled():
            return
        proxy = self.proxy_edit.text().strip()
        self.proxy_test_btn.setEnabled(False)
        self.proxy_test_btn.setText("测试中…")
        # 输出区只留本次结果：把上一轮的结论/进度先清掉
        self._clear_output()
        self.status_label.setText("正在测试代理……")
        self._jobs.start(
            self, ProxyTestWorker(proxy=proxy), success=self._on_proxy_result,
            failure=lambda exc: self._on_proxy_result(False, str(exc)),
        )

    def _on_proxy_result(self, ok: bool, message: str) -> None:
        self.proxy_test_btn.setEnabled(True)
        self.proxy_test_btn.setText("测试代理")
        self.status_label.setText(("✓ " if ok else "✗ ") + message)

    # -- 辅助 --------------------------------------------------------------

    def _set_form_enabled(self, enabled: bool) -> None:
        self.proxy_test_btn.setText("测试代理")
        for widget in (
            self.branch_combo, self.channel_combo, self.cdk_edit,
            self.token_edit,
            self.proxy_edit, self.proxy_test_btn, self.speed_combo,
        ):
            widget.setEnabled(enabled)
        # 文本跟着控件一起置灰（规范 §6：不能只有控件变灰）。
        # 颜色规则见 ui/theme.py 的 ``QLabel#updateRowLabel:disabled``。
        for label in self._row_labels:
            label.setEnabled(enabled)

    def output_text(self) -> str:
        """输出区当前全文（供测试断言，也方便日志排查）。"""
        parts = [
            self.notice_label.text() if self.notice_label.isVisible() else "",
            self.status_label.text(),
        ]
        if self.detail_label.isVisible() and self.detail_label.text():
            parts.append(self.detail_label.text())
        return "\n".join(p for p in parts if p)

    @staticmethod
    def _error_text(error: Exception) -> str:
        return f"更新失败：\n{error}"

    # -- 供主窗口调用 ------------------------------------------------------

    def take_package(self) -> Path | None:
        """取走已校验的更新包路径（主窗口用它启动安装器）。"""
        package = self._session.package
        return package.path if package else None

    def take_package_sha256(self) -> str:
        """取走更新包的 SHA-256（主窗口作为 ``--sha256`` 传给安装器，需求 §53）。

        渠道侧的哈希可能缺失（MirrorChyan 有时不给），但**本地算出来的这个总有**：
        它是"下载到手的字节"的指纹，让安装器在替换文件前再校验一次，
        而不是打一句"未提供 --sha256，本次不做哈希校验"就跳过。
        """
        package = self._session.package
        return package.sha256 if package else ""


__all__ = [
    "CACHE_BTN_TEXT",
    "UpdateDialog",
    "CHANNEL_LABELS",
    "BRANCH_LABELS",
    "CHECK_BTN_TEXT",
    "DOWNLOAD_BTN_TEXT",
    "GITHUB_TOKEN_PLACEHOLDER",
    "GITHUB_TOKEN_URL",
    "INSTALL_BTN_TEXT",
    "STALE_SELECTION_HINT",
    "MIRRORCHYAN_NEEDS_CDK",
    "SOURCE_RUN_HINT",
    "SOURCE_RUN_TOOLTIP",
]
