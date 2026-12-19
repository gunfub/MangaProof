# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""MangaProof 程序入口。

启动顺序：日志 → Android 界面缩放（写 QT_SCALE_FACTOR，需早于 QApplication）
→ QApplication → Android 菜单栏属性（早于任何 QMenuBar）→ 暗色主题 → 设置 → 主窗口。
程序目录判定统一走 config.paths.get_app_dir()（需求 §56、§57）。
"""

from __future__ import annotations

import sys
from contextlib import ExitStack
from pathlib import Path
from typing import NoReturn

from mangaproof import APP_NAME, __version__
from mangaproof.config import paths
from mangaproof.utils.platform import PlatformFacts, current_platform, use_platform
from mangaproof.utils.shutdown import exit_app


def apply_app_icon(app, icon_path: Path | None = None) -> Path | None:
    """加载应用图标（ico/ico.png）。

    - PySide6 直接加载 PNG，主窗口与所有对话框统一生效；
    - 图标查找顺序：显式路径 → 程序目录/ico/ico.png →
      PyInstaller 冻结资源目录（sys._MEIPASS，PyInstaller 6.x 将
      数据文件放在 onedir 的 _internal/ 下）；
    - 图标缺失时不阻塞启动（仅记录日志）。
    """
    from PySide6.QtGui import QIcon

    from mangaproof.utils.logging_setup import get_logger

    log = get_logger("main")
    if icon_path is not None:
        candidates = [Path(icon_path)]
    else:
        candidates = paths.resource_candidates(Path("ico/ico.png"))

    for path in candidates:
        if path.exists():
            app.setWindowIcon(QIcon(str(path)))
            log.info("已加载应用图标：%s", path)
            return path
    log.warning("未找到应用图标（查找：%s），继续启动", [str(p) for p in candidates])
    return None


def configure_android_menu_bar() -> bool:
    """Android 上禁用 Qt 的"原生菜单栏"路径，让 文件/设置/关于 回到窗口内。

    为什么需要（源码级）：Android 平台主题实现了
    `QAndroidPlatformTheme::createPlatformMenuBar()`，Qt 因此认为该平台"有原生
    菜单栏"，在 `QMenuBarPrivate::init()` 里直接 `q->hide()`，并把菜单交给 Android
    的 options menu（ActionBar 溢出菜单）；而本项目打包出的 Activity 主题是
    p4a 的 `Theme.NoTitleBar.Fullscreen` + `@style/KivySupportCutout`
    （`windowNoTitle=true`、沉浸式全屏）→ `getActionBar()` 为 null，
    `QtActivityDelegate::setActionBarVisibility()` 直接返回 → 菜单既不在窗口内，
    也没有系统入口，用户看不到 文件/设置/关于。

    用法要点：
    - 必须在**任何 QMenuBar 创建之前**设置该属性（`QMenuBarPrivate::init()` 里判定）；
    - 用属性而不是"事后 `menuBar().setNativeMenuBar(False)`"：后者只删菜单栏、
      不清理各顶层菜单已经绑定的原生子菜单对象（`QMenuBarPrivate::getPlatformMenu()`），
      存在悬空引用隐患；
    - 桌面端不设置 → macOS 的系统菜单栏行为保持不变。

    返回是否已设置（供日志/测试使用）。
    """
    from mangaproof.utils.platform import is_android_strict

    if not is_android_strict():
        return False
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    QApplication.setAttribute(Qt.ApplicationAttribute.AA_DontUseNativeMenuBar)
    return True


def bootstrap(*, entry_file: str | None = None) -> NoReturn:
    """脚本、模块和控制台命令共用的进程入口。退出策略使用启动时的快照。"""
    facts = current_platform()
    context = paths.PathContext.detect(entry_file=entry_file, facts=facts)
    code = main(facts=facts, path_context=context)
    exit_app(code, facts=facts)


def main(
    argv=None, *, facts: PlatformFacts | None = None,
    path_context: paths.PathContext | None = None,
) -> int:
    """嵌入调用只返回事件循环退出码，保留宿主 Qt 对象与仍在收尾的后台线程。"""
    from mangaproof.utils.logging_setup import use_logging

    facts = facts or current_platform()
    with ExitStack() as startup:
        startup.enter_context(use_platform(facts))
        context = path_context or paths.current_paths()
        startup.enter_context(paths.use_paths(context))
        startup.enter_context(use_logging(context.app_dir))
        return _run(list(sys.argv if argv is None else argv), facts, startup)


def _run(argv: list[str], facts: PlatformFacts, startup: ExitStack) -> int:
    from mangaproof.utils.logging_setup import get_logger

    app_dir = paths.get_app_dir()
    log = get_logger("main")
    log.info("%s v%s 启动，程序目录：%s", APP_NAME, __version__, app_dir)

    # ---- 更新握手与异常中断恢复（需求 §57/§58/§64）----
    # 必须在创建 QApplication 之前摘掉 --update-* 参数：Qt 不认识它们。
    from mangaproof.update.startup import (
        detect_interrupted_update,
        mark_update_launch_success,
        parse_handshake,
        recovery_message,
    )

    handshake, qt_argv = parse_handshake(argv)
    recovery = detect_interrupted_update()
    # 关键：**被安装器拉起时不能报"上次更新未完成"**。此时 `.old` 必然还在
    # （安装器要等新版写出成功标记后才删），marker 也还没写（要等窗口显示后才写），
    # 这是正常流程的中间态；只有"用户自己启动程序"时才是真的中断残留。
    recovery_needs_ui = recovery.needs_attention and not handshake.active
    if recovery.needs_attention:
        log.info(
            "更新残留检查：%s（%s）",
            recovery.old_dir,
            "本次由安装器拉起，属正常收尾流程" if handshake.active else "需要提示用户",
        )

    # ---- Android 专有界面缩放（必须在创建 QApplication 之前）----
    # Qt 只在启动时读一次 QT_SCALE_FACTOR（QHighDpiScaling 在 QGuiApplication
    # 初始化时取值），因此这里先算好并写入环境变量；桌面端由平台判定硬保证
    # 恒为 1.0（Windows/macOS 是编译期平台类型、Linux 为 Unknown，且不看任何
    # 环境变量），所以桌面显示逻辑不受影响，详见 config/settings.py。
    # 默认值按设备形态分档（手机 0.55 / 折叠屏内屏与平板 0.75）：机型信息由
    # Android 侧 ContentProvider 通过 MANGAPROOF_SW_DP 提前注入进程环境。
    from mangaproof.config.settings import (
        android_device_class,
        android_sw_dp,
        reconcile_android_memory_policy,
        reconcile_android_ui_scale,
        use_ui_scale,
    )

    ui_scale = startup.enter_context(use_ui_scale(app_dir))
    sw_dp = android_sw_dp() if facts.android else None
    log.info(
        "界面缩放 = %.2f（Qt 平台类型：%s，Android 专有判定：%s%s）",
        ui_scale,
        facts.qt_os_type,
        "是" if facts.android else "否",
        f"，最小宽度 {sw_dp} dp → {android_device_class()}" if sw_dp else "",
    )

    from PySide6.QtCore import QTimer, Qt
    from PySide6.QtWidgets import QApplication, QMessageBox

    app = QApplication(qt_argv)
    if facts.android:
        attr = Qt.ApplicationAttribute.AA_DontUseNativeMenuBar
        startup.callback(QApplication.setAttribute, attr, QApplication.testAttribute(attr))
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(__version__)
    app.setOrganizationName("MangaProof")

    # ---- 找回「文件 / 设置 / 关于」（Android 专有）----
    # 必须在任何 QMenuBar 创建之前调用（QMenuBarPrivate::init() 里判定该属性）。
    configure_android_menu_bar()

    from mangaproof.config.settings import SettingsManager
    from mangaproof.console import apply_console_visibility
    from mangaproof.fonts import load_app_fonts, load_symbol_fallback_families
    from mangaproof.poprako.account import clear_legacy_login
    from mangaproof.ui.dark_titlebar import install_dark_titlebar
    from mangaproof.ui.main_window import MainWindow
    from mangaproof.ui.theme import apply_dark_theme

    # 统一字体：先注册 MiSans（直接运行 → 程序目录/font/；
    # 打包产物 → 冻结资源目录），再以其为首选字体应用主题。
    # Android 上再把符号回退字体挂进**字体家族链**：该平台的 Qt 没有系统字体回退，
    # MiSans 缺 5 个界面符号的字形（✗ ▣ ✎ 🗑 ⚠）会显示成空白；桌面不挂、观感不变。
    font_family = load_app_fonts(app)
    symbol_fallbacks = load_symbol_fallback_families()
    apply_dark_theme(
        app, primary_family=font_family, fallback_families=symbol_fallbacks
    )
    log.info(
        "字体家族链：%s", [f for f in (font_family, *symbol_fallbacks) if f]
    )
    install_dark_titlebar(app)
    apply_app_icon(app)
    settings_manager = SettingsManager(paths.settings_path())
    # 控制台可见性：直接运行 py 始终保留；打包产物默认隐藏（设置可关）
    apply_console_visibility(settings_manager.settings, facts=facts)

    window = MainWindow(settings_manager)

    def finish_startup() -> None:
        # 设备默认值和内存策略在读取时已确定。等到事件循环确实启动再写回，
        # 避免 show 或 exec 失败后覆盖原设置，或提前创建配置跳过首次引导。
        if not window.isVisible():
            return
        reconcile_android_ui_scale(settings_manager)
        reconcile_android_memory_policy(settings_manager)
        if settings_manager.last_save_error:
            window.statusBar().showMessage(
                f"设备默认设置未能写入。{settings_manager.last_save_error}", 10000
            )
        if not clear_legacy_login(settings_manager):
            window.statusBar().showMessage(
                f"Poprako 旧令牌已停用，但清理失败。{settings_manager.last_save_error}", 10000
            )
        if recovery_needs_ui:
            # 需求 §64：上一次更新没走完，只提示、不擅自改动当前程序。
            QMessageBox.warning(window, "更新未完成", recovery_message(recovery))
        window.maybe_prompt_first_run_settings()

    startup_error: BaseException | None = None

    def on_started() -> None:
        # Qt 不会把定时器回调的异常传回 exec()。退回调用栈后按启动失败统一收尾。
        nonlocal startup_error
        try:
            finish_startup()
        except BaseException as exc:
            startup_error = exc
            app.exit(1)

    try:
        window.show()
        # 需求 §57：核心初始化、旧数据加载和窗口显示均完成后才通知安装器。
        mark_update_launch_success(handshake)
        QTimer.singleShot(0, window, on_started)
        code = app.exec()
        if startup_error is not None:
            raise startup_error
        return code
    finally:
        # 宿主直接 exit(code) 时 exec 正常返回，但不经过主窗口的 closeEvent。
        try:
            window.dispose()
        except Exception:
            # 仅清理自有窗口。二次故障不能替换启动异常或退出请求。
            log.exception("清理主窗口失败")


if __name__ == "__main__":
    bootstrap(entry_file=__file__)
