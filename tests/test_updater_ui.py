# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""安装器 UI 单测（需求 §43，调研报告 §11.2/§11.4）。

**不启动 GUI、不依赖 tkinter**（本机没有 tkinter，CI 的 Linux 也未必有）：

- 调色板逐值与 ``mangaproof/ui/theme.py:18-32`` 对齐 —— 通过**读源码文本**校验，
  绝不 import 那个模块（它依赖 PySide6）；
- 控制台降级必须呈现"阶段 + 具体文件 + 计数"三层信息；
- ``stdout``/``stderr`` 为 ``None``（windowed onefile）时不得抛异常；
- tkinter 缺失时自动降级，字体缺失时退回 Tk 默认字体且不崩。
"""

from __future__ import annotations

import io
import logging
import queue
import re
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

from updater import ui

ROOT = Path(__file__).parent.parent
THEME_SOURCE = ROOT / "mangaproof" / "ui" / "theme.py"

#: 语义 → 期待色值（调研报告 §11.2 的逐值表）
PALETTE_SPEC = {
    "COLOR_BG_MAIN": "#2b2d30",
    "COLOR_BG_PANEL": "#313438",
    "COLOR_BG_WIDGET": "#3a3d42",
    "COLOR_BG_HOVER": "#45494f",
    "COLOR_BG_SELECTED": "#2d5f8a",
    "COLOR_BORDER": "#4a4e54",
    "COLOR_TEXT": "#e4e6eb",
    "COLOR_TEXT_DIM": "#a0a4ab",
    "COLOR_ACCENT": "#4a90d9",
    "COLOR_PASS": "#4caf50",
    "COLOR_FAIL": "#e53935",
    "COLOR_WARN": "#f5a623",
}


def _theme_colors_from_source() -> dict[str, str]:
    text = THEME_SOURCE.read_text(encoding="utf-8")
    found: dict[str, str] = {}
    for line in text.splitlines():
        match = re.match(r'^(COLOR_[A-Z_]+)\s*=\s*"([^"]+)"', line)
        if match:
            found[match.group(1)] = match.group(2)
    return found


def test_palette_matches_theme_source_exactly():
    theme = _theme_colors_from_source()
    for name, expected in PALETTE_SPEC.items():
        assert theme.get(name) == expected, f"theme.py 里的 {name} 变了，安装器需同步"
        assert getattr(ui, name) == expected, f"updater/ui.py 的 {name} 与规格不符"


def test_ui_source_documents_theme_line_numbers():
    """规格要求"把色值抄成常量并注明来源行号"（调研报告 §11.2）。"""
    text = (ROOT / "updater" / "ui.py").read_text(encoding="utf-8")
    assert "theme.py:18" in text and "theme.py:29" in text


def test_font_fallback_order_matches_spec():
    assert ui.FONT_CANDIDATES == (
        "MiSans",
        "Microsoft YaHei UI",
        "Microsoft YaHei",
        "Noto Sans CJK SC",
        "PingFang SC",
    )


def test_pick_font_family_never_raises():
    """没有 tkinter / 没有 Tk() 时也只能返回 None（用 Tk 默认字体），不得抛错。"""
    assert ui.pick_font_family(None) is None


def test_console_reporter_renders_three_layers():
    stream = io.StringIO()
    reporter = ui.ConsoleReporter(stream)
    reporter.phase("RESTORE_DATA")
    reporter.item("logs/2026-09-22.log", "恢复")
    reporter.progress(3, 12)
    reporter.log("已恢复 3 项")
    reporter.finish(False, "测试失败")

    text = stream.getvalue()
    assert "正在恢复用户数据" in text          # ① 阶段
    assert "恢复：logs/2026-09-22.log" in text  # ② 具体文件
    assert "3/12" in text                      # ③ 计数
    assert "更新失败" in text and "测试失败" in text
    assert reporter.finished is True
    assert reporter.lines


def test_console_reporter_tolerates_missing_stdout(monkeypatch):
    """windowed onefile 下 sys.stdout/stderr 可能是 None（需求 §43 的构建形态）。"""
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    reporter = ui.ConsoleReporter(None)
    reporter.phase("EXTRACT")
    reporter.item("MangaProof/_internal/x.so", "解压")
    reporter.progress(1, 2)
    reporter.progress(-1, -1)
    reporter.finish(True, "")
    assert any("解压" in line for line in reporter.lines)


def test_console_reporter_tolerates_broken_stream(capsys):
    stream = io.StringIO()
    stream.close()
    reporter = ui.ConsoleReporter(stream)
    reporter.phase("VALIDATE")
    reporter.progress(1, 2)
    output = capsys.readouterr().out
    assert "正在校验安装参数" in output and "1/2" in output


def test_full_event_queue_reports_only_event_kind(caplog):
    events = queue.Queue(maxsize=1)
    reporter = ui.TkReporter(events, window=None)
    reporter.phase("INIT")
    reporter.log("敏感内容")
    assert events.get_nowait() == ("phase", "INIT")
    assert "log" in caplog.text and "敏感内容" not in caplog.text


def test_progress_with_unknown_total_is_accepted():
    reporter = ui.ConsoleReporter(io.StringIO())
    reporter.progress(0, -1)
    reporter.progress(5, None)  # type: ignore[arg-type]
    assert reporter.finished is False


def test_make_reporter_cli_returns_console_backed_reporter():
    reporter = ui.make_reporter(cli=True, stream=io.StringIO())
    assert isinstance(reporter, ui.MultiReporter)
    reporter.phase("INIT")
    reporter.finish(True, "")


def test_run_with_ui_degrades_to_console_when_tkinter_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "tkinter", None)

    def work(reporter):
        reporter.phase("INIT")
        reporter.item("settings.json", "备份")
        return 0

    assert ui.run_with_ui(work, cli=False) == 0


def test_run_with_ui_cli_mode_returns_exit_code():
    def work(reporter):
        reporter.phase("INIT")
        reporter.finish(False, "boom")
        return 42

    assert ui.run_with_ui(work, cli=True) == 42


def test_run_with_ui_finishes_when_work_forgets(monkeypatch):
    monkeypatch.setitem(sys.modules, "tkinter", None)
    reporter_holder: list = []

    def work(reporter):
        reporter_holder.append(reporter)
        return 7

    assert ui.run_with_ui(work) == 7
    assert reporter_holder[0].finished is True


def test_run_with_ui_handles_work_exception(monkeypatch):
    monkeypatch.setitem(sys.modules, "tkinter", None)

    def work(reporter):
        raise RuntimeError("内核炸了")

    assert ui.run_with_ui(work) == 90  # INTERNAL


def test_logging_reporter_writes_to_logger(caplog):
    reporter = ui.LoggingReporter(logging.getLogger("test.updater.ui"))
    with caplog.at_level(logging.INFO):
        reporter.phase("ROLLBACK")
        reporter.item("MangaProof.old → MangaProof", "回滚")
        reporter.progress(1, 3)
    assert any("ROLLBACK" in record.getMessage() for record in caplog.records)
    assert any("回滚" in record.getMessage() for record in caplog.records)


def test_null_reporter_accepts_everything():
    reporter = ui.NullReporter()
    reporter.phase("X")
    reporter.item("a")
    reporter.progress(1, 1)
    reporter.log("x")
    reporter.finish(True)
    assert reporter.finished


def test_tkinter_availability_is_consistent():
    reason = ui.tkinter_unavailable_reason()
    assert ui.tkinter_available() is (reason is None)
    if reason is not None:
        assert "tkinter" in reason or "图形" in reason


def test_missing_tkinter_reason_is_recorded(tmp_path):
    """独立进程模拟 Python 未安装 tkinter，验证入口仍能执行工作并给出退出码。"""
    script = """
import sys
sys.path.insert(0, sys.argv[1])
sys.modules["tkinter"] = None
from updater import ui
assert "tkinter" in ui.tkinter_unavailable_reason()
assert ui.run_with_ui(lambda reporter: 42) == 42
"""
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-X", "utf8", "-c", script, str(ROOT)],
        cwd=tmp_path, capture_output=True, encoding="utf-8", timeout=10, check=True,
    )
    assert "退出码 42" in result.stdout


# --------------------------------------------------------------------------- #
# §83：直接启动提示（系统原生 messagebox + 三级降级）
# --------------------------------------------------------------------------- #


def test_launch_notice_text_keeps_the_fixed_wording():
    assert ui.launch_notice_text() == ui.LAUNCH_NOTICE_TEXT
    text = ui.launch_notice_text("缺少启动参数：--package")
    assert text.startswith(ui.LAUNCH_NOTICE_TEXT), "固定文案必须原样保留"
    assert text.endswith("缺少启动参数：--package"), "诊断行追加在末尾"


@pytest.mark.parametrize("unsupported", [False, True])
def test_show_launch_notice_falls_back_to_the_native_dialog(fake_tk, unsupported, capsys):
    """深色窗口创建失败时先销毁它，再用独立的隐藏窗口承载原生警告。"""
    fake_tk.fail_dark = True
    fake_tk.topmost_error = fake_tk.TclError if unsupported else None
    detail = "缺少启动参数：--token"
    assert ui.show_launch_notice(detail) is True

    dark, native = fake_tk.roots
    assert fake_tk.events == ["title", "destroy", "withdraw", "warning", "destroy"]
    assert dark.destroyed and native.destroyed
    assert native.attributes_calls == [("-topmost", True)]
    assert fake_tk.warnings == [(ui.LAUNCH_NOTICE_TITLE, ui.launch_notice_text(detail), native)]
    assert "只能由 MangaProof 主程序的「更新」功能自动调用" in fake_tk.warnings[0][1]
    assert detail in fake_tk.warnings[0][1]
    assert not capsys.readouterr().err


def test_show_launch_notice_degrades_without_a_graphical_session(fake_tk, monkeypatch, capsys):
    assert ui.tkinter_available()
    monkeypatch.delenv("DISPLAY")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    if sys.platform in {"win32", "darwin"}:
        # 这两个平台不依赖 X11 或 Wayland，改为模拟 Tk 不可用。
        monkeypatch.setitem(sys.modules, "tkinter", None)

    assert ui.show_launch_notice() is False
    assert not fake_tk.roots
    err = capsys.readouterr().err
    assert ui.LAUNCH_NOTICE_TITLE in err
    assert "只能由 MangaProof 主程序" in err


def test_show_launch_notice_survives_a_failing_dialog(fake_tk, capsys):
    """两种窗口均失败时仍清理各自的窗口并在命令行输出诊断。"""
    fake_tk.fail_dark = fake_tk.fail_native = True
    assert ui.show_launch_notice("细节") is False
    assert fake_tk.events == ["title", "destroy", "withdraw", "warning", "destroy"]
    assert len(fake_tk.roots) == 2 and all(root.destroyed for root in fake_tk.roots)
    assert ui.launch_notice_text("细节") in capsys.readouterr().err


def test_display_disappears_before_window_creation(fake_tk, capsys):
    """图形会话探测成功后，Tk 仍可能连不上显示器。"""
    def unavailable():
        raise fake_tk.TclError("无法连接显示器")

    fake_tk.Tk = unavailable
    assert ui.show_launch_notice("缺少参数") is False
    assert ui.launch_notice_text("缺少参数") in capsys.readouterr().err
    assert ui.run_with_ui(lambda reporter: 42) == 42
    assert "退出码 42" in capsys.readouterr().out


def test_show_launch_notice_respects_cli(fake_tk, capsys):
    assert ui.show_launch_notice("细节", gui=False) is False
    assert not fake_tk.roots
    assert ui.launch_notice_text("细节") in capsys.readouterr().err


def test_show_launch_notice_tolerates_missing_stderr(monkeypatch):
    """windowed onefile 下 stderr 可能是 None，降级路径也不得抛异常。"""
    monkeypatch.setitem(sys.modules, "tkinter", None)
    monkeypatch.setattr(sys, "stderr", None)
    assert ui.show_launch_notice("细节") is False


@pytest.mark.parametrize(("families", "expected"), [
    (("Microsoft YaHei UI", "MiSans"), "MiSans"),
    (("Microsoft YaHei UI", "MiSans Medium"), "MiSans Medium"),
    (("Microsoft YaHei", "Microsoft YaHei UI"), "Microsoft YaHei UI"),
    (("PingFang SC", "Noto Sans CJK SC"), "Noto Sans CJK SC"),
    ((), None),
])
def test_pick_font_family_prefers_misans_then_system_chain(fake_tk, families, expected):
    fake_tk.font.families = lambda root: families
    assert ui.pick_font_family(fake_tk.Tk()) == expected


def test_pick_font_family_survives_a_failing_system_lookup(fake_tk):
    def boom(root):
        raise RuntimeError("no display")

    fake_tk.font.families = boom
    assert ui.pick_font_family(fake_tk.Tk()) is None


class _FakeWidget:
    """假 Tk 控件：记录构造参数与 pack 参数，供"窗口长什么样"的断言使用。

    `InstallerWindow` / 深色提示窗构建期会碰到一整套 Tk API；与断言无关的那些
    一律 no-op（下面集中列出），需要断言的方法才记录状态。
    """

    def __init__(self, master=None, *, tk=None, **kwargs) -> None:
        self.master = master
        self.kwargs = dict(kwargs)
        self.pack_kwargs: dict = {}
        self.destroyed = False
        self.tk = tk if master is None else master.tk
        self.tk.widgets.append(self)
        self.attributes_calls = []

    def pack(self, **kwargs) -> None:
        self.pack_kwargs = kwargs

    def configure(self, **kwargs) -> None:
        self.kwargs.update(kwargs)

    config = configure

    def bind(self, sequence, func=None, **kw) -> None:
        self.bound = getattr(self, "bound", []) + [sequence]

    def protocol(self, name, func=None) -> None:
        self.protocols = getattr(self, "protocols", {})
        self.protocols[name] = func

    def title(self, text) -> None:
        self.title_text = text
        self.tk.events.append("title")
        if self.tk.fail_dark:
            raise self.tk.TclError("无法创建深色窗口")

    def withdraw(self) -> None:
        self.tk.events.append("withdraw")

    # -- 与断言无关的 Tk API：no-op -------------------------------------- #
    def resizable(self, *_args) -> None: ...
    def minsize(self, *_args) -> None: ...
    def option_add(self, *_args) -> None: ...
    def after(self, *_args) -> None: ...
    def yview(self, *_args) -> None: ...
    def insert(self, *_args) -> None: ...
    def see(self, *_args) -> None: ...
    def start(self, *_args) -> None: ...
    def stop(self, *_args) -> None: ...
    def set(self, *_args) -> None: ...
    def focus_set(self) -> None: ...
    def update_idletasks(self) -> None: ...
    def lift(self) -> None: ...

    def index(self, *_args) -> str:      # tk.Text.index("end-1c") 只用于日志区裁剪
        return "1.0"

    def attributes(self, *args) -> None:
        self.attributes_calls.append(args)
        if self.tk.topmost_error:
            raise self.tk.topmost_error("不支持置顶")

    def geometry(self, spec) -> None:
        self.geometry_spec = spec

    def winfo_reqwidth(self) -> int:
        return 320

    def winfo_reqheight(self) -> int:
        return 180

    def winfo_screenwidth(self) -> int:
        return 1920

    def winfo_screenheight(self) -> int:
        return 1080

    def mainloop(self) -> None:
        self.tk.events.append("mainloop")
        button = next(w for w in self.tk.widgets if w.kwargs.get("text") == ui.LAUNCH_NOTICE_BUTTON)
        button.kwargs["command"]()

    def quit(self) -> None:
        self.tk.events.append("quit")

    def destroy(self) -> None:
        self.tk.events.append("destroy")
        self.destroyed = True


class _FakeStyle:
    def __init__(self, *_args, **_kwargs) -> None: ...
    def theme_use(self, *_args) -> None: ...
    def configure(self, *_args, **_kwargs) -> None: ...


@pytest.fixture
def fake_tk(monkeypatch):
    """所有窗口走真实 UI 的组装流程，仅替换 Tk 和随包资源的查找。"""
    module = types.ModuleType("tkinter")
    module.TclError = type("TclError", (Exception,), {})
    module.roots, module.widgets, module.events, module.warnings = [], [], [], []
    module.fail_dark = module.fail_native = False
    module.topmost_error = None

    def create_root():
        root = _FakeWidget(tk=module)
        module.roots.append(root)
        return root

    def showwarning(title, text, parent=None):
        module.events.append("warning")
        module.warnings.append((title, text, parent))
        if module.fail_native:
            raise module.TclError("没有窗口管理器")

    module.Tk = create_root
    module.Frame = module.Label = module.Button = module.Text = module.Scrollbar = _FakeWidget
    module.ttk = types.ModuleType("tkinter.ttk")
    module.ttk.Style = _FakeStyle
    module.ttk.Progressbar = _FakeWidget
    module.messagebox = types.ModuleType("tkinter.messagebox")
    module.messagebox.showwarning = showwarning
    module.font = types.ModuleType("tkinter.font")
    module.font.families = lambda root: ("MiSans",)
    for submodule in (module, module.ttk, module.messagebox, module.font):
        monkeypatch.setitem(sys.modules, submodule.__name__, submodule)
    monkeypatch.setenv("DISPLAY", ":fake")
    monkeypatch.setattr(ui.fonts, "font_candidates", lambda: [])
    return module


def test_dark_notice_builds_a_styled_window(fake_tk):
    """深色提示窗使用安装器主题和右下角按钮，用户确认后只销毁一次。"""
    assert ui.show_launch_notice("缺少启动参数：--package") is True

    root, = fake_tk.roots
    assert fake_tk.events == ["title", "mainloop", "quit", "destroy"]
    assert not fake_tk.warnings
    assert root.title_text == ui.LAUNCH_NOTICE_TITLE
    assert root.kwargs["bg"] == ui.COLOR_BG_MAIN, "窗口底色必须是主题主背景"
    assert root.geometry_spec.endswith("+800+") or "+" in root.geometry_spec

    texts = [w.kwargs.get("text") for w in fake_tk.widgets]
    assert ui.LAUNCH_NOTICE_BODY in texts
    assert ui.LAUNCH_NOTICE_HINT in texts
    assert "缺少启动参数：--package" in texts

    detail = next(w for w in fake_tk.widgets if w.kwargs.get("text") == "缺少启动参数：--package")
    assert detail.kwargs["fg"] == ui.COLOR_WARN, "诊断行要用警告色"

    button = next(w for w in fake_tk.widgets if w.kwargs.get("text") == ui.LAUNCH_NOTICE_BUTTON)
    assert button.kwargs["bg"] == ui.COLOR_BG_WIDGET
    assert button.kwargs["activebackground"] == ui.COLOR_BG_SELECTED
    assert button.pack_kwargs.get("side") == "right", "主按钮在右下角（§11.2 版式）"
    assert button.kwargs["font"] == ("MiSans", 10), "用与主窗口同一份字体"

    header = next(w for w in fake_tk.widgets if w.kwargs.get("text") == ui.LAUNCH_NOTICE_TITLE
                  and w is not root)
    assert header.kwargs["font"] == ("MiSans", 14, "bold")

    assert root.protocols.get("WM_DELETE_WINDOW") is not None
    assert "<Escape>" in getattr(button, "bound", []) or root.bound == ["<Escape>", "<Return>"]
    assert root.destroyed is True, "确认后必须销毁窗口"


def test_dark_notice_omits_the_diagnostic_line_without_a_detail(fake_tk):
    """没有诊断行时不留空标签，找不到字体则沿用 Tk 默认字体。"""
    fake_tk.font.families = lambda root: ()
    assert ui.show_launch_notice() is True
    labels = [w.kwargs for w in fake_tk.widgets if "text" in w.kwargs]
    assert [label["text"] for label in labels] == [
        ui.LAUNCH_NOTICE_TITLE, ui.LAUNCH_NOTICE_BODY, ui.LAUNCH_NOTICE_HINT,
        ui.LAUNCH_NOTICE_BUTTON,
    ]
    assert all("font" not in label for label in labels)


@pytest.mark.parametrize("unsupported", [False, True])
def test_installer_window_requests_topmost_and_tolerates_rejection(fake_tk, unsupported):
    fake_tk.topmost_error = fake_tk.TclError if unsupported else None
    window = ui.InstallerWindow(
        title="MangaProof 更新安装器", subtitle="正在更新", version="1.1.11.alpha"
    )
    assert window.root.attributes_calls == [("-topmost", True)]
    assert any(w.kwargs.get("text") == "正在更新" for w in fake_tk.widgets)


@pytest.mark.parametrize("error", [None, RuntimeError, AttributeError])
def test_dark_notice_requests_topmost_and_tolerates_rejection(fake_tk, error):
    fake_tk.topmost_error = error
    assert ui.show_launch_notice("缺少启动参数：--package") is True
    root, = fake_tk.roots
    assert root.attributes_calls == [("-topmost", True)]
    assert fake_tk.events == ["title", "mainloop", "quit", "destroy"]
    assert not fake_tk.warnings


@pytest.mark.parametrize("stop", [KeyboardInterrupt(), SystemExit(46)])
@pytest.mark.parametrize("reported", [False, True])
def test_window_propagates_worker_exit_without_waiting_for_user(fake_tk, stop, reported):
    window = ui.InstallerWindow(title="安装测试")
    pending = []

    def mainloop():
        deadline = time.monotonic() + 1
        while pending and not window.root.destroyed and time.monotonic() < deadline:
            pending.pop(0)()
            time.sleep(0.001)

    window.root.after = lambda delay, callback: pending.append(callback)
    window.root.mainloop = mainloop

    def work(reporter):
        if reported:
            reporter.finish(False, "中断，已回滚")
        raise stop

    with pytest.raises(type(stop)) as info:
        window.run(work)
    assert info.value is stop
    assert window.root.destroyed


def test_failed_window_close_exits_loop_and_preserves_worker_exit(fake_tk, caplog):
    fake_tk.font.families = lambda root: ()
    window = ui.InstallerWindow(title="安装测试")
    pending = []
    exited = []

    def mainloop():
        deadline = time.monotonic() + 1
        while pending and not exited and time.monotonic() < deadline:
            pending.pop(0)()
            time.sleep(0.001)

    def broken_destroy():
        raise window.tk.TclError("窗口无法销毁")

    stop = SystemExit(49)

    def work(reporter):
        raise stop

    window.root.after = lambda delay, callback: pending.append(callback)
    window.root.mainloop = mainloop
    window.root.destroy = broken_destroy
    window.root.quit = lambda: exited.append(True)
    with pytest.raises(SystemExit) as info:
        window.run(work)
    assert info.value is stop
    assert exited and "窗口无法销毁" in caplog.text
