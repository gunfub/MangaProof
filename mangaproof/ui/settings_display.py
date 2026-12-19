# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""画布的缩放、标注与对比设置。"""

from __future__ import annotations

from mangaproof.compare.controller import hz_to_interval_ms
from mangaproof.config.settings import (
    COMPARE_SPEED_TIERS,
    DISPLAY_RATIOS,
    OUTLINE_WIDTH_CHOICES,
    Settings,
    android_ui_scaling,
    default_position_mode,
    default_ui_scale,
    ui_scale_choices,
)
from mangaproof.position_modes import POSITION_FAST, POSITION_VISUAL
from mangaproof.ui.settings_page import SettingsPage, select_value
from mangaproof.ui.widgets import NoWheelComboBox, ToggleSwitch


def _ratio_combo(current: float) -> NoWheelComboBox:
    """显示设置文件里的自定义比例，含两个背景比例。"""
    combo = NoWheelComboBox()
    for ratio in DISPLAY_RATIOS:
        combo.addItem(f"{int(ratio * 100)}%", ratio)
    if current not in DISPLAY_RATIOS:
        combo.addItem(f"{int(current * 100)}%", current)
    return combo


class DisplayPage(SettingsPage):
    def __init__(self, settings: Settings, header_height: int):
        super().__init__("display", header_height)
        self.auto_locate_check = ToggleSwitch()
        self.auto_locate_check.setToolTip(
            "开（默认）：切换图层 / 翻页后，把当前图层居中并按「显示比例」自动缩放。\n"
            "关：切换图层时画布保持不动，只用蓝色虚线框标出当前图层；\n"
            "    翻页 / 打开文件时回到「整页视角」（整页居中、显示比例 100%）；\n"
            "    随时可按「定位当前图层」跳回当前图层。\n"
            "关闭期间，下面的显示比例与 bg 独立比例都不参与自动定位（数值保留）。"
        )
        self.add_row("切换图层时自动定位与缩放", self.auto_locate_check)

        self.ratio_combo = _ratio_combo(settings.layer_display_ratio)
        self.ratio_combo.setToolTip(
            "自动缩放的目标比例：定位当前图层 / 切换图层 / 翻页时，把该图层\n"
            "完整装进视口后，占视口对应尺寸的这个比例（100% = 正好完整装下，\n"
            "宽高都不会被裁）。\n"
            "它**不是像素缩放百分比**——状态栏那个「缩放：xx%」才是当前的实际像素缩放；\n"
            "手动滚轮缩放不会被它覆盖，只影响下一次自动定位。"
        )
        self.add_row("图层自动显示比例：", self.ratio_combo, expand=True)

        # 图层定位依据（需求 §17、§18）：两档取舍，不是开关——开关只有一句话
        # 的空间，说不清"快在哪、差在哪"；下拉与「对比模式 / 问题红框显示」同类。
        #
        # 写代码的人注意（**不要**写进 tooltip，用户界面不需要这条）：
        # 后续任何"某些图层居中更准"的改进只做在视觉内容模式（visual 分支），
        # 快速模式是纯元数据路径，见 camera/centering.py 的模块不变量。
        self.position_combo = NoWheelComboBox()
        self.position_combo.addItem("视觉内容边界（精准，逐层解析像素）", POSITION_VISUAL)
        self.position_combo.addItem("PSD 图层原始框（快速，零像素解析）", POSITION_FAST)
        self.position_combo.setToolTip(
            "定位与自动缩放以哪个矩形为准：\n"
            "· 视觉内容边界（桌面默认）：逐层解析 alpha、取实际内容包围盒，居中更准；\n"
            "  代价是首次切换要解图层像素（大图层有等待，且占内存）。\n"
            "· PSD 图层原始框（Android 默认）：直接读 PSD 里该图层自带的 x / y / w / h，\n"
            "  零像素解析，切换与定位瞬时完成；图层有透明留白、蒙版或特效时，\n"
            "  居中会不如上面精准——这是刻意的取舍。\n"
            "快速模式下：蓝色虚线框画的就是原始框，图层预热不再进行（图像预加载照旧），\n"
            "自动框选也直接用原始框。"
        )
        self.add_row("图层定位依据：", self.position_combo, expand=True)

        # bg / bg 拷贝 的独立比例（需求 §20.2，默认关）。
        # 关闭时两个下拉置灰：值仍保留在设置里，只是不参与自动缩放。
        self.bg_ratio_check = ToggleSwitch()
        self.bg_ratio_check.setToolTip(
            "开启后，只有下面这两类图层用自己的比例，其余图层仍用上面的全局比例：\n"
            "· bg：PS 里名为 bg 的图层；没有 bg 名时按既有规则退回「最底部有内容的图层」；\n"
            "· bg 拷贝：名为「bg 拷贝」（中文版）或「bg copy」（英文版）的图层，\n"
            "  没有这一层就不套用独立比例、也不做兜底。\n"
            "关闭（默认）时所有图层统一用全局比例，行为与旧版一致。\n"
            "上面「切换图层时自动定位与缩放」关闭时，本项与其下两个比例一并置灰且不生效。"
        )
        self.add_row("bg / bg 拷贝 使用独立的自动显示比例", self.bg_ratio_check)

        self.bg_ratio_combo = _ratio_combo(settings.bg_display_ratio)
        self.bg_copy_ratio_combo = _ratio_combo(settings.bg_copy_display_ratio)
        self.bg_ratio_combo.setToolTip(
            "bg 图层（含「没有 bg 名时退回最底部有内容图层」的兜底）的自动显示比例。\n"
            "默认 100%：完整装进视口（宽高都不裁）。"
        )
        self.bg_copy_ratio_combo.setToolTip(
            "「bg 拷贝 / bg copy」图层的自动显示比例，默认 100%。\n"
            "文件里没有这一层时这个值不生效（没有就不做兜底）。"
        )
        self.bg_ratio_check.toggled.connect(self._update_bg_ratio_enabled)
        # 自动定位关闭时，bg 整块（开关 + 两个比例）一并置灰，且**不能**被勾选"复活"：
        # 判定写在 _update_bg_ratio_enabled 里、读两个控件的当前状态（而不是跟随某次
        # toggled 事件），所以程序化 setChecked（复位、测试）也只会算出"仍然灰"。
        self.auto_locate_check.toggled.connect(self._update_bg_ratio_enabled)
        self.add_row("bg 自动显示比例：", self.bg_ratio_combo, expand=True)
        self.add_row(
            "bg 拷贝自动显示比例：", self.bg_copy_ratio_combo, expand=True
        )

        self.issue_scope_combo = NoWheelComboBox()
        self.issue_scope_combo.addItem("当前页全部问题（默认，跨图层显示红框）", "page")
        self.issue_scope_combo.addItem("仅当前图层的问题（旧版行为）", "layer")
        self.issue_scope_combo.setToolTip(
            "画布上红框（问题标注）的显示范围：\n"
            "· 当前页全部问题：当前 PSD 的所有问题都显示，翻到哪页就看全哪页的标注；\n"
            "· 仅当前图层：只显示当前图层的问题，其余图层红框隐藏。\n"
            "切换图层/翻页即时生效，不影响已保存的问题数据。"
        )
        self.add_row("问题红框显示：", self.issue_scope_combo, expand=True)

        self.layer_outline_check = ToggleSwitch()
        self.layer_outline_check.setToolTip(
            "画布上标出当前图层内容范围的蓝色虚线框（定位辅助）。\n"
            "框的语义跟随上面的「图层定位依据」：视觉内容模式画实际内容边界，\n"
            "快速模式画 PSD 图层原始框（与本次居中用的矩形同源）。\n"
            "关闭后不再绘制该框，图层定位与自动缩放行为不受影响；\n"
            "切换图层、翻页、改设置均即时生效。"
        )
        self.add_row("显示当前图层的蓝色虚线边界框", self.layer_outline_check)

        # 蓝框线宽（2026-10-21 需求方）：1～6px、步进 1px、默认 3px；
        # 最大值与问题红框同宽（红框固定 6px，没有设置项）。关闭蓝框时整行置灰。
        self.outline_width_combo = NoWheelComboBox()
        for px in OUTLINE_WIDTH_CHOICES:
            self.outline_width_combo.addItem(f"{int(px)}px", px)
        current_width = settings.layer_outline_width
        if current_width not in OUTLINE_WIDTH_CHOICES:   # 兼容手工写入的合法值
            self.outline_width_combo.addItem(
                f"{int(current_width)}px", current_width
            )
        self.outline_width_combo.setToolTip(
            "蓝色虚线边界框的线宽（屏幕像素，不随画布缩放变化）：\n"
            "默认 3px；最小 1px（旧版粗细），最大 6px —— 6px 与问题红框同宽。\n"
            "关闭上面的开关时此项置灰，数值会保留。"
        )
        self.layer_outline_check.toggled.connect(self._update_outline_width_enabled)
        self.add_row("蓝色虚线边界框线宽：", self.outline_width_combo, expand=True)

        # 界面缩放：**仅 Android 显示**。桌面端缩放恒为 1.0（由
        # config/settings.resolve_ui_scale 的平台判定硬保证），因此桌面既不
        # 显示这一项、也不读取设置文件里的值，避免误改桌面显示。
        self.ui_scale_combo: NoWheelComboBox | None = None
        if android_ui_scaling():
            self.ui_scale_combo = NoWheelComboBox()
            for scale in ui_scale_choices():
                self.ui_scale_combo.addItem(f"{int(round(scale * 100))}%", scale)
            if self.ui_scale_combo.findData(settings.ui_scale) < 0:   # 兼容手工写入的非标准档位
                self.ui_scale_combo.addItem(
                    f"{int(round(settings.ui_scale * 100))}%",
                    settings.ui_scale,
                )
            self.ui_scale_combo.setToolTip(
                "整个界面（含对话框）的显示缩放，安卓端专有；桌面端恒为 100%。\n"
                "默认值按机型给出：手机 55%，折叠屏内屏 / 平板 75%。\n"
                "改动需要**重启应用**后完全生效——Qt 只在启动时读取一次缩放。\n"
                "提示：50% 时文字会非常小；折叠屏内屏上想让顶部工具栏整行不折叠，\n"
                "经验值是 75% 及以下（与设备宽度有关）。"
            )
            self.add_row(
                "界面缩放（重启后生效）：", self.ui_scale_combo, expand=True
            )
        self._load(settings)

    def _load(self, settings: Settings) -> None:
        self.auto_locate_check.setChecked(settings.auto_locate)
        select_value(self.ratio_combo, settings.layer_display_ratio)
        select_value(self.position_combo, settings.position_mode)
        self.bg_ratio_check.setChecked(settings.bg_ratio_enabled)
        select_value(self.bg_ratio_combo, settings.bg_display_ratio)
        select_value(self.bg_copy_ratio_combo, settings.bg_copy_display_ratio)
        select_value(self.issue_scope_combo, settings.issue_scope)
        self.layer_outline_check.setChecked(settings.show_layer_outline)
        select_value(self.outline_width_combo, settings.layer_outline_width)
        if self.ui_scale_combo is not None:
            select_value(self.ui_scale_combo, settings.ui_scale)
        self._update_bg_ratio_enabled()
        self._update_outline_width_enabled()

    def _update_bg_ratio_enabled(self) -> None:
        """每次都按两个开关重算，程序化切换也不能让关闭的背景比例重新可用。"""
        auto = self.auto_locate_check.isChecked()
        self.bg_ratio_check.setEnabled(auto)
        enabled = auto and self.bg_ratio_check.isChecked()
        self.bg_ratio_combo.setEnabled(enabled)
        self.bg_copy_ratio_combo.setEnabled(enabled)

    def _update_outline_width_enabled(self) -> None:
        """蓝框线宽仅在「显示蓝色虚线边界框」打开时可用（关闭时置灰，值保留）。"""
        self.outline_width_combo.setEnabled(self.layer_outline_check.isChecked())

    def reset_defaults(self) -> None:
        self._load(Settings(position_mode=default_position_mode(), ui_scale=default_ui_scale()))

    def apply_to(self, settings: Settings) -> None:
        settings.layer_display_ratio = float(self.ratio_combo.currentData())
        # 关闭状态的控件照样读值（Qt 的 isChecked 不受 setEnabled 影响）：
        # 自动定位关闭时 bg 块虽置灰，用户已填的独立比例必须原样保留。
        settings.auto_locate = self.auto_locate_check.isChecked()
        settings.bg_ratio_enabled = self.bg_ratio_check.isChecked()
        settings.bg_display_ratio = float(self.bg_ratio_combo.currentData())
        settings.bg_copy_display_ratio = float(self.bg_copy_ratio_combo.currentData())
        settings.issue_scope = str(self.issue_scope_combo.currentData())
        settings.show_layer_outline = self.layer_outline_check.isChecked()
        settings.layer_outline_width = float(self.outline_width_combo.currentData())
        settings.position_mode = str(self.position_combo.currentData())
        if self.ui_scale_combo is not None:   # 仅 Android 存在
            settings.ui_scale = float(self.ui_scale_combo.currentData())


class ComparePage(SettingsPage):
    def __init__(self, settings: Settings, header_height: int):
        super().__init__("compare", header_height)
        # 对比形式（2026-10）：闪切 / 左右并排。并排是**显示模式**，不是开关；
        # 选中后 Space 静默无效，模式随设置持久化（A3/A4/A5/F2）。
        self.compare_form_combo = NoWheelComboBox()
        self.compare_form_combo.addItem("闪切（Original ↔ 背景，定时/手动）", "flash")
        self.compare_form_combo.addItem("左右并排（左原图 / 右成品图）", "split")
        self.compare_form_combo.setToolTip(
            "闪切：在成品图与原图之间定时/手动来回切换。\n"
            "左右并排：画布固定分成两栏，左栏原图、右栏成品图，共享位置与缩放；\n"
            "它是独立的显示模式——分屏下 Space 不再触发闪切，改回闪切请回到这里。\n"
            "模式会写入配置文件，重启后保持。"
        )
        self.add_row("对比形式：", self.compare_form_combo, expand=True)

        self.compare_mode_combo = NoWheelComboBox()
        self.compare_mode_combo.addItem("自动切换（定时来回闪切）", "auto")
        self.compare_mode_combo.addItem("手动切换（按一下切一次）", "manual")
        self.add_row("对比模式：", self.compare_mode_combo, expand=True)

        self.compare_speed_combo = NoWheelComboBox()
        for hz, name in COMPARE_SPEED_TIERS:
            self.compare_speed_combo.addItem(
                f"{name} · {hz} 次/秒（每张 {hz_to_interval_ms(hz)}ms）", hz
            )
        current_hz = settings.compare_speed_hz
        if current_hz not in [hz for hz, _ in COMPARE_SPEED_TIERS]:
            self.compare_speed_combo.addItem(
                f"自定义 · {current_hz} 次/秒（每张 {hz_to_interval_ms(current_hz)}ms）",
                current_hz,
            )
        self.compare_speed_combo.setToolTip(
            "手动切换 / 左右并排模式下无需设定速度"
        )
        self.add_row("切换速度：", self.compare_speed_combo, expand=True)
        self.compare_form_combo.currentIndexChanged.connect(
            self._update_compare_enabled
        )
        self.compare_mode_combo.currentIndexChanged.connect(
            self._update_compare_enabled
        )
        self._load(settings)

    def _load(self, settings: Settings) -> None:
        select_value(self.compare_form_combo, settings.compare_form)
        select_value(self.compare_mode_combo, settings.compare_mode)
        select_value(self.compare_speed_combo, settings.compare_speed_hz)
        self._update_compare_enabled()

    def _update_compare_enabled(self) -> None:
        """并排时「对比模式 / 切换速度」整行置灰（值保留）；闪切手动挡只灰速度。"""
        split = self.compare_form_combo.currentData() == "split"
        manual = self.compare_mode_combo.currentData() == "manual"
        self.compare_mode_combo.setEnabled(not split)
        self.compare_speed_combo.setEnabled(not split and not manual)

    def reset_defaults(self) -> None:
        self._load(Settings())

    def apply_to(self, settings: Settings) -> None:
        settings.compare_form = str(self.compare_form_combo.currentData())
        settings.compare_mode = str(self.compare_mode_combo.currentData())
        settings.compare_speed_hz = int(self.compare_speed_combo.currentData())
