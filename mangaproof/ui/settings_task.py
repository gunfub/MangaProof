# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""任务扫描、进度恢复与返修单设置。"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLineEdit, QMessageBox, QWidget

from mangaproof.config.settings import (
    DEFAULT_JPEG_QUALITY,
    JPEG_QUALITY_CHOICES,
    Settings,
    android_memory_policy_locked,
    default_memory_policy,
    effective_memory_policy,
)
from mangaproof.ui.settings_page import SettingsPage, select_value
from mangaproof.ui.widgets import NoWheelComboBox, ToggleSwitch
from mangaproof.utils.platform import is_windows

#: 实验性恢复开关的界面文案（需求方指定，不要随意改写）。
EXPERIMENTAL_RECOVERY_LABEL = "「进度文件验证失败」后提供更多恢复选项 (实验性功能)"
EXPERIMENTAL_RECOVERY_WARNING_TITLE = "实验性功能风险提示"
EXPERIMENTAL_RECOVERY_WARNING_TEXT = (
    "开启后，打开项目时若「进度文件验证失败」，将在原有选项之外额外提供以下两项操作：\n\n"
    "• 仅清除失败文件的进度：失败文件已有的通过/未通过状态、问题、红框与批注会被清除；"
    "仍存在的文件会用当前文件重新登记身份；已缺失的文件会从任务中移除。\n\n"
    "• 忽略差异并保留全部进度：即使现有文件被修改、大小或 SHA-256 不一致，"
    "也会保留其全部进度，并按当前目录重建全部文件记录；已缺失的文件会从任务中移除。"
    "该操作可能导致数据错乱，尤其是文件内容已变化时，批注、红框与图层状态可能与实际画面不符，"
    "运行过程中也可能出现无法预知的问题。\n\n"
    "两项操作前都会自动备份原进度文件。\n\n"
    "该功能为实验性功能，请确认理解风险后再开启。"
)
EXPERIMENTAL_RECOVERY_WARNING_ACCEPT = "我已了解风险，仍要开启"
EXPERIMENTAL_RECOVERY_WARNING_CANCEL = "取消"


def confirm_experimental_recovery_risk(parent: QWidget | None = None) -> bool:
    """开启实验性恢复开关时的风险确认；只有明确点确认才返回 True。"""
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle(EXPERIMENTAL_RECOVERY_WARNING_TITLE)
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(EXPERIMENTAL_RECOVERY_WARNING_TEXT)
    accept_btn = box.addButton(
        EXPERIMENTAL_RECOVERY_WARNING_ACCEPT, QMessageBox.ButtonRole.AcceptRole
    )
    box.addButton(
        EXPERIMENTAL_RECOVERY_WARNING_CANCEL, QMessageBox.ButtonRole.RejectRole
    )
    box.exec()
    return box.clickedButton() is accept_btn


class TaskPage(SettingsPage):
    def __init__(self, settings: Settings, header_height: int):
        super().__init__("task", header_height)
        self.recursive_check = ToggleSwitch()
        self.add_row("递归扫描子文件夹", self.recursive_check)

        # 进度文件验证失败后的实验性恢复选项（默认关）。
        # 行文案由需求方指定；开关的 tooltip 要在 add_row 之前设好（会复制给行文本）。
        self.experimental_recovery_check = ToggleSwitch()
        self.experimental_recovery_check.setToolTip(
            "开启后，进度文件验证失败时额外提供「仅清除失败文件的进度」与"
            "「忽略差异并保留全部进度」。\n"
            "该功能可能导致数据错乱或运行过程中出现无法预知的问题，请谨慎开启。"
        )
        self.add_row(EXPERIMENTAL_RECOVERY_LABEL, self.experimental_recovery_check)

        # 控制台开关仅 Windows 打包产物有意义（见 mangaproof/console.py）
        self.console_check = ToggleSwitch()
        self.console_check.setToolTip(
            "仅对 Windows 打包产物生效（默认关闭）。\n"
            "开启后控制台窗口直接消失（FreeConsole 销毁，不是最小化）；\n"
            "关闭此开关后重新显示控制台窗口（AllocConsole）。\n"
            "macOS / Linux 无独立控制台窗口，由打包参数决定。\n"
            "直接运行 python main.py 时控制台始终显示，不受此开关影响。"
        )
        if not is_windows():
            self.console_check.setEnabled(False)
        self.add_row("打包产物关闭控制台窗口（仅 Windows）", self.console_check)

        # 内存回收策略（三档：宽松/平衡/激进），运行时热应用。
        # Android 端锁定为激进：控件**禁用但保留**（与上面 console_check 同做法），
        # 让用户看得到"现在用的是哪一档"，同时不给改——直接隐藏会让人以为
        # 设置项做丢了。
        self.memory_policy_combo = NoWheelComboBox()
        self.memory_policy_combo.addItem("宽松（LRU 768MB，bg 预生成池 768MB）", "relaxed")
        self.memory_policy_combo.addItem("平衡（LRU 512MB，bg 预生成池 512MB）", "balanced")
        self.memory_policy_combo.addItem("激进（LRU 256MB，bg 预生成仅留 2 张）", "aggressive")
        if android_memory_policy_locked():
            self.memory_policy_combo.setEnabled(False)
            self.memory_policy_combo.setToolTip(
                "Android 端固定为「激进」档，不可更改：移动设备内存紧张，\n"
                "激进档（LRU 256MB、bg 预生成仅留 2 张）能显著降低被系统回收的概率。\n"
                "三档均会驱逐窗口外文档结构（内存与书本页数无关）。"
            )
        else:
            self.memory_policy_combo.setToolTip(
                "内存占用与缓存慷慨度的平衡档位，切换后立即生效，无需重启。\n"
                "三档均会驱逐窗口外文档结构（内存与书本页数无关）。"
            )
        self.add_row("内存策略：", self.memory_policy_combo, expand=True)
        # 载入已保存的开关值后再监听变化，打开窗口不重复弹风险提示。
        self._load(settings)
        self.experimental_recovery_check.toggled.connect(self._on_experimental_recovery_toggled)

    def _load(self, settings: Settings) -> None:
        self.recursive_check.setChecked(settings.recursive_scan)
        self.experimental_recovery_check.setChecked(settings.experimental_mismatch_recovery)
        self.console_check.setChecked(settings.hide_console)
        select_value(self.memory_policy_combo, settings.memory_policy)

    def _on_experimental_recovery_toggled(self, checked: bool) -> None:
        """只有打开开关才询问，拒绝与恢复默认均回到关闭。"""
        if checked and not confirm_experimental_recovery_risk(self.window()):
            self.experimental_recovery_check.setChecked(False)

    def reset_defaults(self) -> None:
        self._load(Settings(memory_policy=default_memory_policy()))

    def apply_to(self, settings: Settings) -> None:
        settings.recursive_scan = self.recursive_check.isChecked()
        settings.experimental_mismatch_recovery = (
            self.experimental_recovery_check.isChecked()
        )
        settings.hide_console = self.console_check.isChecked()
        # 过一层平台规整：Android 的控件已禁用，但程序化改下拉仍可能绕过，
        # 收敛在这里能保证写回设置的值永远是本平台该用的档位。
        settings.memory_policy = effective_memory_policy(
            self.memory_policy_combo.currentData()
        )


class ReportPage(SettingsPage):
    def __init__(self, settings: Settings, header_height: int):
        super().__init__("report", header_height)
        self.pdf_check = ToggleSwitch()
        self.pdf_check.setToolTip(
            "勾选（默认）：所有图层检查完毕时自动生成返修单——使用上面的名称、\n"
            "页面图像格式与「总览表隐藏无问题 PSD」选项，同一次完成只生成一次；\n"
            "之后又补加/修改问题再完成时会重新生成。\n"
            "生成前是否弹选项窗口由下面的开关控制（默认弹）。\n"
            "关闭后不会自动生成，可随时用「生成返修单」(Ctrl+R) 手动生成。"
        )
        self.add_row("完成监制后自动生成返修单", self.pdf_check)

        self.report_options_check = ToggleSwitch()
        self.report_options_check.setToolTip(
            "勾选（默认）：每次生成返修单前都先弹出选项窗口（名称 / 页面图像格式 /\n"
            "JPEG 质量 / 总览表是否隐藏无问题 PSD）——手动生成 (Ctrl+R) 与完成后\n"
            "自动生成都受这个开关控制；窗口里改过的格式 / 质量 / 总览选择会被记住。\n"
            "关闭后不再弹窗，直接用本页的设置生成。"
        )
        self.add_row("生成返修单前显示选项窗口", self.report_options_check)

        self.report_name_edit = QLineEdit()
        self.report_name_edit.setPlaceholderText("留空使用默认名称（PSD 名 / 文件夹名）")
        self.report_name_edit.setMinimumWidth(320)
        self.add_row("返修单名称：", self.report_name_edit, expand=True)

        self.report_image_combo = NoWheelComboBox()
        self.report_image_combo.addItem("PNG 无损（默认，体积大）", "png")
        self.report_image_combo.addItem("JPEG 压缩（体积小，有损）", "jpeg")
        self.report_image_combo.setToolTip(
            "问题明细页的页面图像格式（生成时也可临时改选，选择会被记住）：\n"
            "· PNG：无损，报告体积大；\n"
            "· JPEG：压缩，体积显著变小（漫画页面常见大幅网点/渐变），画质略降；\n"
            "红框与 ①②③ 编号始终是 PDF 矢量，与图片格式无关。"
        )
        self.add_row("页面图像：", self.report_image_combo, expand=True)

        self.report_quality_combo = NoWheelComboBox()
        for q in JPEG_QUALITY_CHOICES:
            self.report_quality_combo.addItem(
                f"{q}%" + ("（默认）" if q == DEFAULT_JPEG_QUALITY else ""), q
            )
        self.report_quality_combo.setToolTip("仅 JPEG 压缩时生效：质量越低体积越小")
        self.add_row("JPEG 质量：", self.report_quality_combo, expand=True)

        self.report_hide_clean_check = ToggleSwitch()
        self.report_hide_clean_check.setToolTip(
            "返修单的「PSD 总览」表默认只列出有问题或未完成的 PSD；\n"
            "全部通过且无问题的页隐藏（表下注明隐藏数量）。\n"
            "开启选项窗口时可在生成前临时改选，选择会被记住；\n"
            "关闭选项窗口时一律以本页的设置为准。"
        )
        self.add_row(
            "总览表隐藏无问题的 PSD（全部图层通过）", self.report_hide_clean_check
        )
        self.report_image_combo.currentIndexChanged.connect(
            self._update_report_quality_enabled
        )
        self._load(settings)

    def _load(self, settings: Settings) -> None:
        self.pdf_check.setChecked(settings.generate_pdf_on_complete)
        self.report_options_check.setChecked(settings.report_show_options)
        self.report_name_edit.setText(settings.report_name)
        select_value(self.report_image_combo, settings.report_image_format)
        # 兼容手工构造的设置。未知质量用默认档，不回落到第一项。
        quality = settings.report_jpeg_quality
        if quality not in JPEG_QUALITY_CHOICES:
            quality = DEFAULT_JPEG_QUALITY
        select_value(self.report_quality_combo, quality)
        self.report_hide_clean_check.setChecked(settings.report_hide_clean_files)
        self._update_report_quality_enabled()

    def _update_report_quality_enabled(self) -> None:
        """JPEG 质量仅在选择 JPEG 压缩时可用。"""
        self.report_quality_combo.setEnabled(
            self.report_image_combo.currentData() == "jpeg"
        )

    def reset_defaults(self) -> None:
        self._load(Settings())

    def apply_to(self, settings: Settings) -> None:
        settings.generate_pdf_on_complete = self.pdf_check.isChecked()
        settings.report_show_options = self.report_options_check.isChecked()
        settings.report_name = self.report_name_edit.text().strip()
        settings.report_image_format = str(self.report_image_combo.currentData())
        settings.report_jpeg_quality = int(self.report_quality_combo.currentData())
        settings.report_hide_clean_files = self.report_hide_clean_check.isChecked()
