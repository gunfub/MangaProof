# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""隔离进程检验启动入口、路径和退出策略，不在 pytest 进程中退出或重建 Qt。"""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tomllib

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("entry", ["script", "module", "console", "desktop", "android", "embedded"])
def test_application_entry(entry, tmp_path):
    """从不同目录启动。只有进程入口执行退出策略，嵌入调用应返回事件循环的值。"""
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    command = config["project"]["scripts"]["mangaproof"]
    app = tmp_path / "app"
    (app / "mangaproof").mkdir(parents=True)
    for name in ("main.py", "mangaproof/main.py"):
        shutil.copyfile(ROOT / name, app / name)

    # 用真实 Qt 和设置加载。替换顶层窗口与事件循环，避免首次运行对话框及阻塞。
    script = """
import atexit, importlib, json, os, runpy, sys
from pathlib import Path
from types import SimpleNamespace

root, command, entry = sys.argv[1:]
sys.path.insert(0, root)
import mangaproof
app = Path.cwd() / "app"
mangaproof.__path__.insert(0, str(app / "mangaproof"))
from PySide6.QtCore import QObject
from PySide6.QtWidgets import QApplication
from mangaproof.config import paths
from mangaproof.update import detector

class Window(QObject):
    def __init__(self, manager):
        super().__init__()
        self.manager = manager
    def show(self):
        # 嵌入方或插件在启动后改变进程环境，不应影响路径或退出策略。
        if entry == "desktop":
            os.environ["ANDROID_ROOT"] = "/system"
        else:
            os.environ.pop("ANDROID_ROOT", None)
        sys.modules["__main__"].__file__ = str(Path.cwd() / "unrelated.py")
        Path("seen.json").write_text(json.dumps([
            str(self.manager.path), str(paths.recent_paths_path()),
            detector.current_os(), self.manager.settings.position_mode,
        ]), encoding="utf-8")
    def maybe_prompt_first_run_settings(self):
        raise AssertionError("test should finish without entering the event loop")
    def dispose(self):
        self.deleteLater()

sys.modules["mangaproof.ui.main_window"] = SimpleNamespace(MainWindow=Window)
QApplication.exec = lambda self: 17
atexit.register(Path("finalized").touch)
sys.argv = [str(app / "mangaproof-command")]
__file__ = sys.argv[0]
if entry == "script":
    runpy.run_path(str(app / "main.py"), run_name="__main__")
elif entry == "module":
    runpy.run_module("mangaproof.main", run_name="__main__", alter_sys=True)
elif entry in ("console", "desktop"):
    module, name = command.split(":")
    sys.exit(getattr(importlib.import_module(module), name)())
elif entry == "android":
    from mangaproof.main import bootstrap
    from mangaproof.utils.platform import PlatformFacts, use_platform
    with use_platform(PlatformFacts("linux", "aarch64", qt_os_type="Android")):
        bootstrap(entry_file=str(app / "main.py"))
else:
    from mangaproof.main import main
    from mangaproof.utils.platform import PlatformFacts
    __file__ = str(Path.cwd() / "host.py")
    context = paths.PathContext(app, app / "python")
    facts = PlatformFacts("linux", "aarch64", qt_os_type="Android")
    code = main(sys.argv, facts=facts, path_context=context)
    assert detector.current_os() != "android"
    assert paths.get_app_dir() == Path.cwd()
    Path("returned").write_text(str(code), encoding="utf-8")
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", script, str(ROOT), command, entry],
        cwd=tmp_path, capture_output=True, text=True, timeout=15,
        env={
            **os.environ, "QT_QPA_PLATFORM": "offscreen",
            "ANDROID_ROOT": "" if entry == "desktop" else "/system",
            "XDG_CACHE_HOME": str(tmp_path), "TEMP": str(tmp_path), "TMP": str(tmp_path),
        },
    )
    assert result.returncode == (0 if entry == "embedded" else 17), result.stderr
    assert (tmp_path / "finalized").exists() is (entry in ("desktop", "embedded"))
    if entry == "embedded":
        assert (tmp_path / "returned").read_text(encoding="utf-8") == "17"
    settings, recent, os_key, mode = json.loads((tmp_path / "seen.json").read_text(encoding="utf-8"))
    assert Path(settings) == app / "settings.json"
    assert Path(recent) == app / "recent.json"
    # ANDROID_ROOT 只影响退出，不能影响设置或更新平台。
    if entry in ("android", "embedded"):
        assert (os_key, mode) == ("android", "fast")
    else:
        assert os_key != "android"
        assert mode == "visual"
    assert (app / "logs").is_dir()


@pytest.mark.parametrize(
    "system, qt_os, android_root, frozen, os_key, source, android_exit",
    [
        ("linux", "Unknown", True, False, "linux", True, True),
        ("android", "unknown", False, False, "android", False, True),
        ("linux", "Android", False, False, "android", False, True),
        ("darwin", "MacOS", False, True, "macos", False, False),
        ("win32", "Windows", False, False, "windows", True, False),
    ],
)
def test_platform_policies(system, qt_os, android_root, frozen, os_key, source, android_exit):
    from mangaproof.update import detector, platform
    from mangaproof.utils import shutdown
    from mangaproof.utils.platform import (
        PlatformFacts, current_platform, is_android_strict, is_source_run, use_platform,
    )

    outer = current_platform()
    facts = PlatformFacts(system, "aarch64", frozen, qt_os, android_root)
    with use_platform(outer):
        with use_platform(facts):
            assert detector.current_os() == platform.current_name() == os_key
            assert is_android_strict() is (os_key == "android")
            assert is_source_run() is facts.source_run is source
            assert shutdown.is_android() is android_exit
        assert current_platform() is outer


@pytest.mark.parametrize("system", ["win32", "linux", "darwin"])
def test_frozen_resource_and_install_dirs(system, tmp_path):
    from mangaproof.config import paths
    from mangaproof.fonts import FONT_FILENAME, find_font_path
    from mangaproof.update import platform
    from mangaproof.utils.platform import PlatformFacts, use_platform

    root = tmp_path / ("MangaProof.app" if system == "darwin" else "MangaProof")
    app = root / "Contents" / "MacOS" if system == "darwin" else root
    executable = app / ("MangaProof.exe" if system == "win32" else "MangaProof")
    bundle = app / "_internal"
    font = bundle / "font" / FONT_FILENAME
    font.parent.mkdir(parents=True)
    font.touch()
    context = paths.PathContext.from_entry(
        entry_file=tmp_path / "other" / "main.py", executable=executable,
        frozen=True, bundle_dir=bundle,
    )
    with use_platform(PlatformFacts(system, "x86_64", frozen=True)), paths.use_paths(context):
        assert paths.settings_path() == app / "settings.json"
        assert paths.issue_schemes_dir() == app / "issue_schemes"
        assert paths.logs_dir() == app / "logs"
        assert platform.current().install_dir() == root
        assert find_font_path() == font
        override = app / "font" / FONT_FILENAME
        override.parent.mkdir()
        override.touch()
        assert find_font_path() == override


def test_interpreter_without_entry_file(tmp_path):
    from mangaproof.config.paths import PathContext

    context = PathContext.from_entry(entry_file=None, executable=tmp_path / "python", frozen=False)
    assert context.app_dir == tmp_path


def test_console_visibility_uses_snapshot(monkeypatch):
    from types import SimpleNamespace

    from mangaproof import console
    from mangaproof.utils.platform import PlatformFacts

    calls = []
    monkeypatch.setattr(console, "set_console_visible", calls.append)
    for system, frozen in [("linux", True), ("win32", False), ("win32", True)]:
        facts = PlatformFacts(system, "amd64", frozen=frozen)
        for hide in (True, False):
            console.apply_console_visibility(SimpleNamespace(hide_console=hide), facts=facts)
    assert calls == [False, True]


def _run_qt_script(script, tmp_path, *args, exit_code=0):
    env = {
        **os.environ, "QT_QPA_PLATFORM": "offscreen",
        "XDG_CACHE_HOME": str(tmp_path), "TEMP": str(tmp_path), "TMP": str(tmp_path),
    }
    for key in ("QT_SCALE_FACTOR", "QT_SCREEN_SCALE_FACTORS"):
        env.pop(key, None)
    result = subprocess.run(
        [sys.executable, "-I", "-c", script, str(ROOT), *args],
        cwd=tmp_path, capture_output=True, text=True, timeout=20, env=env,
    )
    assert result.returncode == exit_code, result.stderr
    return result


@pytest.mark.parametrize("factor", ["0.75", "0.9"])
def test_embedded_launch_preserves_host(tmp_path, factor):
    """Qt 应用每进程一次。真正进入事件循环，返回后宿主对象和日志仍可使用。"""
    script = """
import io, json, logging, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])

from PySide6.QtCore import QObject, QThread, Qt
from PySide6.QtWidgets import QApplication
from mangaproof.config.paths import PathContext
from mangaproof.config.settings import effective_ui_scale
from mangaproof.main import main
from mangaproof.ui import main_window
from mangaproof.utils.platform import PlatformFacts

class Window(main_window.MainWindow):
    def show(self):
        super().show()
        host_thread.start()
        logger.info('window-%s', directory.name)
        assert effective_ui_scale() == factor
        # Qt 启动后才设置环境变量就来不及了。
        assert abs(QApplication.primaryScreen().devicePixelRatio() - factor) < 0.001
        assert QApplication.testAttribute(menu_attribute)

    def maybe_prompt_first_run_settings(self):
        # 启动成功后仍应执行 Android 内存策略自愈，不能等到正常关窗保存才生效。
        started.append(json.loads(self.settings_manager.path.read_text(encoding='utf-8')))
        self.close()

main_window.MainWindow = Window
started = []
host_object = QObject()
host_object.setObjectName('host-owned')
host_thread = QThread()
host_output = io.StringIO()
logger = logging.getLogger('mangaproof')
logger.addHandler(logging.StreamHandler(host_output))
logger.setLevel(logging.WARNING)
facts = PlatformFacts('linux', 'aarch64', qt_os_type='Android')
menu_attribute = Qt.ApplicationAttribute.AA_DontUseNativeMenuBar
host_menu = QApplication.testAttribute(menu_attribute)
factor = float(sys.argv[2])
directory = Path.cwd() / sys.argv[2]
directory.mkdir()
(directory / 'settings.json').write_text(json.dumps({'ui_scale': factor}), encoding='utf-8')
context = PathContext(directory, directory / 'python')
try:
    assert main(['app'], facts=facts, path_context=context) == 0
    assert host_thread.isRunning()
finally:
    host_thread.quit()
    assert host_thread.wait(5000)
assert len(started) == 1 and started[0]['memory_policy'] == 'aggressive'
assert host_object.objectName() == 'host-owned'
logger.warning('host-only')
assert host_output.getvalue().count('host-only') == 1
assert logger.level == logging.WARNING
assert 'QT_SCALE_FACTOR' not in os.environ
assert effective_ui_scale() == 1.0
assert QApplication.testAttribute(menu_attribute) == host_menu
"""
    result = _run_qt_script(script, tmp_path, factor)
    log = (tmp_path / factor / "logs" / "mangaproof.log").read_text(encoding="utf-8")
    assert log.count("window-") == log.count("window-" + factor) == 1
    assert "host-only" not in log
    assert result.stderr.count("window-" + factor) == 1


@pytest.mark.parametrize("scenario", ["empty", "edited", "disk_full"])
@pytest.mark.parametrize("entry", ["embedded", "direct"])
def test_host_exit_without_closing_window(tmp_path, scenario, entry):
    """宿主直接结束事件循环。即使进度写入失败，也不能弹框或留下预加载线程。"""
    script = """
import sys
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
scenario = sys.argv[2]

from PySide6.QtCore import QCoreApplication, QThread, QTimer, Qt
from PySide6.QtWidgets import QApplication, QMessageBox, QWidget
from mangaproof.config.paths import PathContext
from mangaproof.config.settings import SettingsManager
from mangaproof.main import main
from mangaproof.psd.layer_model import LayerInfo
from mangaproof.review import persistence
from mangaproof.review.state import FAILED, UNREVIEWED
from mangaproof.ui import main_window
from mangaproof.ui.preloader import PreloadWorker
from tests.task_ui import StubDocument, open_stub

folder = Path.cwd()
events, hosts = [], []
thread = QThread()
failure = patch.object(persistence, 'save_task', side_effect=OSError('disk full'))

class Window(main_window.MainWindow):
    def maybe_prompt_first_run_settings(self):
        host = QWidget()
        hosts.append(host)
        host.show()
        thread.start()
        self.destroyed.connect(lambda: events.append('destroyed'))
        worker = self.findChild(PreloadWorker)
        worker.finished.connect(lambda: events.append('stopped'), Qt.DirectConnection)
        if scenario != 'empty':
            open_stub(self, StubDocument([LayerInfo('1', 'text', (0, 0, 10, 10), True, 'pixel')]))
            assert self.save_task()
            self.mark_fail()
            assert self.task.status_of('001.psd', '1') == FAILED
            if scenario == 'disk_full':
                failure.start()
        QCoreApplication.exit(37)

main_window.MainWindow = Window
try:
    with patch.object(QMessageBox, 'warning') as warning:
        if sys.argv[3] == 'direct':
            app = QApplication([])
            window = Window(SettingsManager(folder / 'settings.json'))
            window.show()
            QTimer.singleShot(0, window.maybe_prompt_first_run_settings)
            assert app.exec() == 37
        else:
            assert main(['app'], path_context=PathContext(folder, folder / 'python')) == 37
        warning.assert_not_called()
    assert thread.isRunning() and hosts[0].isVisible()
    if scenario != 'empty':
        saved = persistence.load_task(persistence.progress_path_for_single(folder / '001.psd'))
        assert saved.status_of('001.psd', '1') == (FAILED if scenario == 'edited' else UNREVIEWED)
    assert events == ['stopped', 'destroyed'], tuple(events)
finally:
    failure.stop()
    thread.quit()
    assert thread.wait(5000)
    # 回归时也要先停止线程，避免 Qt 在解释器收尾时 abort 而掩盖断言。
    for window in QApplication.topLevelWidgets():
        if isinstance(window, Window):
            window.close()
"""
    result = _run_qt_script(script, tmp_path, scenario, entry)
    assert "RuntimeError:" not in result.stderr
    if scenario == "disk_full" and entry == "embedded":
        assert "disk full" in (tmp_path / "logs" / "mangaproof.log").read_text(encoding="utf-8")


@pytest.mark.parametrize("kind", ["preload", "load", "report", "numbering", "update", "update_ui"])
@pytest.mark.parametrize("resume_host", [True, False])
def test_host_exit_with_stalled_worker(tmp_path, kind, resume_host):
    """后台尚未响应取消。宿主可继续处理事件或直接结束进程。"""
    script = """
import sys, threading
from pathlib import Path
sys.path.insert(0, sys.argv[1])
sys.modules['keyring'] = None
from PySide6.QtCore import QCoreApplication, QEvent, QTimer
from PySide6.QtWidgets import QMessageBox
from mangaproof.config.paths import PathContext
from mangaproof.main import main
from mangaproof.psd.layer_model import LayerInfo
from mangaproof.review import persistence
from mangaproof.review.numbering import plan_numbering
from mangaproof.review.state import FAILED
from mangaproof.ui import main_window, numbering_worker, preloader, report_worker, task_loader, update_dialog
from tests.task_ui import StubDocument, open_stub

started, release = threading.Event(), threading.Event()
events, workers, plans, windows = [], [], [], []
kind = sys.argv[2]

def stalled(worker):
    workers.append(worker)
    started.set()
    release.wait(30)
    if kind == 'preload':
        run(worker)  # 收到永久停止请求后才能离开预加载队列。
    elif kind == 'load':
        worker.progress.emit(1, 1, 'late load')
        worker.failed.emit('late error')
    elif kind == 'report':
        worker.succeeded.emit(report_worker.ReportResult("ok", folder / 'late.pdf'))
    elif kind == 'numbering':
        worker.succeeded.emit(numbering_worker.NumberingResult("ok", plans[0]))
    elif kind == 'update_ui':
        worker.progress.emit("late check")
        worker.failed.emit(RuntimeError("late check"))
    else:
        worker.finished_with.emit(True, 'late proxy test')

def start_proxy_test(dialog):
    if kind == 'update_ui':
        def start_check():
            dialog.check_btn.click()
            stop()
        QTimer.singleShot(0, dialog, start_check)
        return run_dialog(dialog)
    dialog.proxy_test_btn.click()
    dialog.reject()
    return dialog.result()

def stop():
    assert started.wait(2)
    workers[0].destroyed.connect(lambda: events.append('worker'))
    QCoreApplication.exit(21)

class Window(main_window.MainWindow):
    def maybe_prompt_first_run_settings(self):
        windows.append(self)
        self.destroyed.connect(lambda: events.append('window'))
        if kind == 'load':
            self.open_single(folder / '001.psd')
        elif kind in ('report', 'numbering'):
            open_stub(self, StubDocument([LayerInfo('1', 'text', (0, 0, 10, 10), True, 'pixel')]))
            self.mark_fail()
            if kind == 'report':
                self.settings.report_show_options = False
                self.generate_report_dialog()
            else:
                plans.append(plan_numbering(self.task, {'001.psd': ['1']}))
                self.check_issue_numbers()
        elif kind.startswith('update'):
            menu = next(a.menu() for a in self.menuBar().actions() if a.text() == '关于')
            next(a for a in menu.actions() if a.text() == '检查更新…').trigger()
        if kind != 'update_ui':
            stop()

worker_type = {'preload': preloader.PreloadWorker, 'load': task_loader.TaskLoadWorker,
               'report': report_worker.ReportWorker, 'numbering': numbering_worker.NumberingWorker,
               'update': update_dialog.ProxyTestWorker, 'update_ui': update_dialog.UpdateCheckWorker}[kind]
run, worker_type.run = worker_type.run, stalled
run_dialog = update_dialog.UpdateDialog.exec
update_dialog.UpdateDialog.exec = start_proxy_test
main_window.MainWindow = Window
QMessageBox.information = QMessageBox.warning = QMessageBox.critical = lambda *args: events.append('warning')
folder = Path.cwd()
code = main(['app'], path_context=PathContext(folder, folder / 'python'))
assert code == 21
windows[0].dispose()
assert events == ['window'] and workers[0].isRunning(), events
if kind in ('report', 'numbering'):
    progress = persistence.progress_path_for_single(folder / '001.psd')
    saved = progress.read_bytes()
    assert persistence.load_task(progress).status_of('001.psd', '1') == FAILED
if sys.argv[3] == 'True':
    app = QCoreApplication.instance()
    workers[0].destroyed.connect(lambda: app.exit(22))
    QTimer.singleShot(3000, lambda: app.exit(99))
    QTimer.singleShot(0, release.set)
    assert app.exec() == 22
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert events == ['window', 'worker'], events
    if kind in ('report', 'numbering'):
        assert progress.read_bytes() == saved
sys.exit(code)
"""
    result = _run_qt_script(script, tmp_path, kind, str(resume_host), exit_code=21)
    assert "Traceback" not in result.stderr and "Destroyed while thread" not in result.stderr


@pytest.mark.parametrize("command", ["close_task", "switch"])
def test_host_exit_while_releasing_task_cannot_restart_preload(tmp_path, command):
    """预加载已停止，清空面板会同步通知宿主。退出后不能为下一任务重启线程。"""
    script = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from PySide6.QtCore import QEvent, QObject, QTimer
from PySide6.QtWidgets import QApplication
from mangaproof.config.settings import SettingsManager
from mangaproof.psd.layer_model import LayerInfo
from mangaproof.ui import main_window, preloader, task_loader
from tests.task_ui import StubDocument, open_stub

app = QApplication([])
folder = Path.cwd()
window = main_window.MainWindow(SettingsManager(folder / 'settings.json'))
window.show()
events = []
window.destroyed.connect(lambda: events.append('destroyed'))
class ExitOnDisable(QObject):
    def eventFilter(self, button, event):
        if event.type() == QEvent.Type.EnabledChange and not button.isEnabled():
            events.append('exit')
            app.exit(44)
        return False

def document():
    return StubDocument([LayerInfo("1", "text", (0, 0, 10, 10), True, "pixel")])

watch = ExitOnDisable()
def start():
    open_stub(window, document())
    window.issue_panel.pass_btn.installEventFilter(watch)
    preloader.PreloadWorker.start = lambda worker: events.append("restart")
    if sys.argv[2] == "close_task":
        window.close_task()
    else:
        doc = document()
        doc.path = folder / "002.psd"
        doc.path.touch()
        task_loader.PSDDocument = lambda *args, **kwargs: doc
        window.open_single(doc.path)

QTimer.singleShot(0, start)
QTimer.singleShot(5000, lambda: app.exit(99))
assert app.exec() == 44
try:
    assert events == ["exit", "destroyed"], events
    assert window.task is None and window.current_doc is None
    assert not (folder / "002.mangaproof.json").exists()
finally:
    window.dispose()
"""
    result = _run_qt_script(script, tmp_path, command)
    assert "Traceback" not in result.stderr, result.stderr


@pytest.mark.parametrize("kind", ["load", "report", "numbering"])
def test_host_exit_during_worker_registration(tmp_path, kind):
    """禁用按钮会同步发出信号。宿主退出后不得再启动已被收回的线程。"""
    script = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication
from mangaproof.config.settings import SettingsManager
from mangaproof.psd.layer_model import LayerInfo
from mangaproof.ui import main_window, numbering_worker, report_worker, task_loader
from tests.task_ui import StubDocument, open_stub

app = QApplication([])
folder = Path.cwd()
window = main_window.MainWindow(SettingsManager(folder / 'settings.json'))
window.show()
kind = sys.argv[2]
events = []
window.destroyed.connect(lambda: events.append('destroyed'))
worker_type, action, command = {
    "load": (task_loader.TaskLoadWorker, window.action_open_psd, lambda: window.open_folder(folder)),
    "report": (report_worker.ReportWorker, window.action_report, window.generate_report_dialog),
    "numbering": (numbering_worker.NumberingWorker, window.action_renumber, window.check_issue_numbers),
}[kind]
def exit_when_disabled(enabled):
    if not enabled:
        events.append('exit')
        app.exit(39)

def register():
    if kind != "load":
        open_stub(window, StubDocument([LayerInfo("1", "text", (0, 0, 10, 10), True, "pixel")]))
        window.settings.report_show_options = False
    action.enabledChanged.connect(exit_when_disabled)
    worker_type.start = lambda worker: events.append("start")
    command()

QTimer.singleShot(0, register)
QTimer.singleShot(4000, lambda: app.exit(99))
assert app.exec() == 39
assert events == ['exit', 'destroyed'], events
"""
    result = _run_qt_script(script, tmp_path, kind)
    assert "Traceback" not in result.stderr, result.stderr


@pytest.mark.parametrize("while_saving", [False, True])
def test_host_exit_in_report_options_does_not_restart_task_jobs(tmp_path, while_saving):
    """设置警告中退出，解码仍在收尾。窗口尚有任务引用，但已不能再启动操作。"""
    script = """
import sys, threading
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QMessageBox
from mangaproof.config.settings import SettingsManager
from mangaproof.psd.layer_model import LayerInfo
from mangaproof.ui import main_window, numbering_worker, preloader, report_worker, task_loader
from mangaproof.ui.dialogs import ReportDialog
from tests.task_ui import StubDocument, open_stub

app = QApplication([])
folder = Path.cwd()
manager = SettingsManager(folder / 'settings.json')
manager.settings.report_show_options = True
manager.save = lambda draft: False
events = []
release = threading.Event()
run = preloader.PreloadWorker.run
def stall(worker):
    run(worker)
    release.wait(30)

def options(dialog):
    dialog.hide_clean_check.setChecked(not dialog.hide_clean_check.isChecked())
    return ReportDialog.DialogCode.Accepted

def warn(parent, title, message):
    events.append(title)
    QTimer.singleShot(0, lambda: app.exit(32))
    QMessageBox(parent).exec()

def attempt_more_jobs():
    window.check_issue_numbers()
    window.open_folder(folder)

preloader.PreloadWorker.run = stall
window = main_window.MainWindow(manager)
window.show()
window.destroyed.connect(lambda: events.append('destroyed'))
window.findChild(preloader.PreloadWorker).destroyed.connect(lambda: app.exit(33))
def start():
    open_stub(window, StubDocument([LayerInfo("1", "text", (0, 0, 10, 10), True, "pixel")]))
    for worker_type in (numbering_worker.NumberingWorker, report_worker.ReportWorker, task_loader.TaskLoadWorker):
        worker_type.start = lambda worker: events.append(type(worker).__name__)
    if sys.argv[2] == 'True':
        save = window.save_task
        def save_when_exiting():
            if '设置保存失败' in events:
                attempt_more_jobs()
            return save()
        window.save_task = save_when_exiting
    QMessageBox.warning = warn
    QMessageBox.information = QMessageBox.critical = lambda *args: events.append("late message")
    ReportDialog.exec = options
    window.generate_report_dialog()
    if sys.argv[2] != 'True':
        attempt_more_jobs()

QTimer.singleShot(0, start)
QTimer.singleShot(6000, lambda: app.exit(99))
assert app.exec() == 32
assert window.task is not None
QTimer.singleShot(0, release.set)
assert app.exec() == 33
assert window.task is None and events == ['设置保存失败', 'destroyed'], events
"""
    result = _run_qt_script(script, tmp_path, str(while_saving))
    assert "Traceback" not in result.stderr, result.stderr


@pytest.mark.parametrize("outcome", ["success", "failure", "load_failure"])
def test_host_exit_when_reenabling_actions_discards_result(tmp_path, outcome):
    """进度框已收起，按钮恢复时同步退出。待派发的成功或失败不能再访问窗口。"""
    script = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QMessageBox
from mangaproof.config.settings import SettingsManager
from mangaproof.psd.layer_model import LayerInfo
from mangaproof.ui import main_window, report_worker, task_loader
from tests.task_ui import StubDocument, open_stub

app = QApplication([])
folder = Path.cwd()
window = main_window.MainWindow(SettingsManager(folder / 'settings.json'))
window.settings.report_show_options = False
window.show()
events = []
window.destroyed.connect(lambda: events.append('destroyed'))
outcome = sys.argv[2]

def finish(worker):
    if outcome == "success":
        worker.succeeded.emit(report_worker.ReportResult("ok", folder / 'finished.pdf'))
    else:
        worker.failed.emit("late failure")

def exit_on_enable(enabled):
    if enabled:
        events.append("enabled")
        app.exit(34)

def start():
    open_stub(window, StubDocument([LayerInfo("1", "text", (0, 0, 10, 10), True, "pixel")]))
    QMessageBox.information = QMessageBox.critical = lambda *args: events.append("late message")
    if outcome == "load_failure":
        task_loader.TaskLoadWorker.run = finish
        window.action_open_psd.enabledChanged.connect(exit_on_enable)
        window.open_folder(folder)
    else:
        report_worker.ReportWorker.run = finish
        window.action_report.enabledChanged.connect(exit_on_enable)
        window.generate_report_dialog()

QTimer.singleShot(0, start)
QTimer.singleShot(6000, lambda: app.exit(99))
assert app.exec() == 34
assert events == ['enabled', 'destroyed'], events
"""
    result = _run_qt_script(script, tmp_path, outcome)
    assert "Traceback" not in result.stderr, result.stderr


@pytest.mark.parametrize("last", ["report", "preload"])
def test_stalled_task_releases_cache_after_last_worker(tmp_path, last):
    """宿主持有主窗包装对象，两条线程都超时。最后一条结束后释放原文档和图层缓存。"""
    script = """
import gc, shutil, sys, threading, weakref
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QMessageBox
from mangaproof.config.settings import SettingsManager
from mangaproof.ui import main_window, preloader, report_worker
from tests.task_ui import wait_for_document

app = QApplication([])
folder = Path.cwd()
path = folder / "001.psd"
shutil.copy2(Path(sys.argv[1]) / "tests/data/chapter01/001.psd", path)
release = {"report": threading.Event(), "preload": threading.Event()}
last = sys.argv[2]
first = "preload" if last == "report" else "report"
running = threading.Event()
refs, events = {}, []

def stalled_report(worker):
    running.set()
    release['report'].wait(30)
    worker.failed.emit('late error')

run = preloader.PreloadWorker.run
def stalled_preload(worker):
    run(worker)
    release['preload'].wait(30)

report_worker.ReportWorker.run = stalled_report
preloader.PreloadWorker.run = stalled_preload
window = main_window.MainWindow(SettingsManager(folder / 'settings.json'))
window.settings.report_show_options = False
window.show()
window.destroyed.connect(lambda: events.append('window'))
QMessageBox.critical = lambda *args: events.append('error')

def stopped(kind):
    events.append(kind)
    app.exit(41)

def start():
    window.open_single(path)
    wait_for_document(window, path.name)
    doc = window.current_doc
    refs['task'] = weakref.ref(window.task)
    refs['doc'] = weakref.ref(doc)
    pixels = doc.layer_image(doc.layers[1].id)
    assert pixels is not None and doc.layer_image(doc.layers[1].id) is pixels
    refs['pixels'] = weakref.ref(pixels)
    window.generate_report_dialog()
    assert running.wait(2)
    window.findChild(preloader.PreloadWorker).destroyed.connect(lambda: stopped('preload'))
    window.findChild(report_worker.ReportWorker).destroyed.connect(lambda: stopped('report'))
    app.exit(40)

QTimer.singleShot(0, start)
QTimer.singleShot(12000, lambda: app.exit(99))
assert app.exec() == 40
assert events == ['window'], events
for kind in (first, last):
    gc.collect()
    assert all(ref() is not None for ref in refs.values()), events
    QTimer.singleShot(0, release[kind].set)
    assert app.exec() == 41
    assert events[-1] == kind, events
assert events == ['window', first, last], events
gc.collect()
assert not [name for name, ref in refs.items() if ref() is not None], list(refs.items())
assert window.task is None and window.current_doc is None
"""
    result = _run_qt_script(script, tmp_path, last)
    assert "Traceback" not in result.stderr, result.stderr


@pytest.mark.parametrize("resume_host", [True, False])
def test_standalone_update_dialog_on_external_exit(tmp_path, resume_host):
    """宿主也可单用更新对话框，不一定有 MangaProof 主窗口接管线程。"""
    script = """
import sys, threading
sys.path.insert(0, sys.argv[1])
sys.modules['keyring'] = None
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QPushButton
from mangaproof.config.settings import Settings
from mangaproof.ui.update_dialog import UpdateDialog, ProxyTestWorker

app = QApplication([])
started, release = threading.Event(), threading.Event()
workers, events, clicked = [], [], []
host = QPushButton()
host.clicked.connect(lambda: clicked.append(True))
host.show()

def stall(worker):
    workers.append(worker)
    started.set()
    release.wait(30)
    worker.finished_with.emit(True, 'late')

def start():
    dialog.proxy_test_btn.click()
    assert started.wait(2)
    assert app.activeModalWidget() is dialog
    workers[0].destroyed.connect(lambda: events.append('worker'))
    app.exit(27)

ProxyTestWorker.run = stall
dialog = UpdateDialog(Settings())
dialog.show()
QTimer.singleShot(0, start)
assert app.exec() == 27
assert not events and workers[0].isRunning()
before = dialog.output_text()
assert not dialog.isVisible() and app.activeModalWidget() is None
dialog.check_btn.click()
assert before == dialog.output_text()
if sys.argv[2] == 'True':
    workers[0].destroyed.connect(lambda: app.exit(28))
    QTimer.singleShot(3000, lambda: app.exit(99))
    QTimer.singleShot(0, host.click)
    QTimer.singleShot(0, release.set)
    assert app.exec() == 28 and events == ['worker']
    assert clicked == [True] and app.activeModalWidget() is None
    assert before == dialog.output_text()
sys.exit(27)
"""
    result = _run_qt_script(script, tmp_path, str(resume_host), exit_code=27)
    assert "Traceback" not in result.stderr and "Destroyed while thread" not in result.stderr


def test_host_exit_inside_close_warning(tmp_path):
    """正常退出中的设置警告会运行嵌套事件循环，宿主可以在这里直接结束它。"""
    script = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QMessageBox
from mangaproof.config.settings import SettingsManager
from mangaproof.ui.main_window import MainWindow

app = QApplication([])
manager = SettingsManager(Path.cwd() / 'settings.json')
manager.save = lambda: False
window = MainWindow(manager)
window.show()
events = []
window.destroyed.connect(lambda: events.append('destroyed'))
def warn(parent, title, message):
    events.append(title)
    QTimer.singleShot(0, lambda: app.exit(35))
    QMessageBox(parent).exec()
QMessageBox.warning = warn
QTimer.singleShot(0, window.close)
assert app.exec() == 35
assert events == ['设置保存失败', 'destroyed'], events
"""
    result = _run_qt_script(script, tmp_path)
    assert "Traceback" not in result.stderr, result.stderr


def test_standalone_update_exit_before_worker_start(tmp_path):
    """停用代理按钮时宿主可结束事件循环，此后不能再启动未注册的操作。"""
    script = """
import sys
sys.path.insert(0, sys.argv[1])
sys.modules['keyring'] = None
from PySide6.QtCore import QObject, QEvent, QTimer
from PySide6.QtWidgets import QApplication
from mangaproof.config.settings import Settings
from mangaproof.ui.update_dialog import UpdateDialog, ProxyTestWorker

app = QApplication([])
events = []
class StopOnDisable(QObject):
    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.EnabledChange and not obj.isEnabled():
            events.append('exit')
            app.exit(38)
        return False

ProxyTestWorker.start = lambda worker: events.append('start')
dialog = UpdateDialog(Settings())
dialog.show()
watch = StopOnDisable()
dialog.proxy_test_btn.installEventFilter(watch)
QTimer.singleShot(0, dialog.proxy_test_btn.click)
QTimer.singleShot(4000, lambda: app.exit(99))
assert app.exec() == 38
assert not dialog.isVisible() and app.activeModalWidget() is None
assert events == ['exit'], events
"""
    result = _run_qt_script(script, tmp_path)
    assert "Traceback" not in result.stderr, result.stderr


def test_android_startup_and_exit_keep_newer_settings_intact(tmp_path):
    script = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from PySide6.QtWidgets import QMessageBox
from mangaproof.config.paths import PathContext
from mangaproof.main import main
from mangaproof.ui import main_window
from mangaproof.utils.platform import PlatformFacts

class Window(main_window.MainWindow):
    def maybe_prompt_first_run_settings(self):
        started.append((self.statusBar().currentMessage(), path.read_bytes()))
        self.close()

main_window.MainWindow = Window
started, warnings = [], []
QMessageBox.warning = lambda _, title, text: warnings.append(text)
directory = Path.cwd()
path = directory / 'settings.json'
original = b'{"settings_version": 42, "memory_policy": "balanced", "other": [2]}'
path.write_bytes(original)
facts = PlatformFacts('android', 'aarch64')
assert main(['app'], facts=facts, path_context=PathContext(directory, directory / 'python')) == 0
assert len(started) == 1 and '版本' in started[0][0] and started[0][1] == original
assert len(warnings) == 1 and '版本' in warnings[0]
assert path.read_bytes() == original
"""
    _run_qt_script(script, tmp_path)


def test_startup_drops_legacy_temporary_login_even_without_opening_sync(tmp_path):
    script = """
import json, sys
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, sys.argv[1])
from mangaproof.config.paths import PathContext
from mangaproof.main import main
from mangaproof.poprako import credentials
from mangaproof.ui import main_window
from mangaproof.utils.platform import PlatformFacts

class Window(main_window.MainWindow):
    def maybe_prompt_first_run_settings(self):
        self.close()

main_window.MainWindow = Window
directory = Path.cwd()
path = directory / 'settings.json'
path.write_text(json.dumps({'poprako': {'keep_signed_in': False, 'token': 'legacy'}}))
ring = {(credentials.KEYRING_SERVICE, credentials.KEYRING_USERNAME): 'legacy'}
sys.modules['keyring'] = SimpleNamespace(
    get_password=lambda *key: ring.get(key),
    delete_password=lambda *key: ring.pop(key, None),
)
facts = PlatformFacts('linux', 'amd64')
assert main(['app'], facts=facts, path_context=PathContext(directory, directory / 'python')) == 0
saved = json.loads(path.read_text(encoding='utf-8'))['poprako']
assert not saved['token'] and not saved['keep_signed_in']
assert not ring, ring.keys()
"""
    _run_qt_script(script, tmp_path)


@pytest.mark.parametrize("entry", ["embedded", "bootstrap"])
@pytest.mark.parametrize("system, failure", [
    ("linux", "show"), ("android", "show"), ("android", "exec"), ("linux", "started"),
])
def test_failed_launch_discards_only_own_window(entry, system, failure, tmp_path):
    """启动失败应停止自有预加载，不依赖全局析构，也不能提前写入设置。"""
    script = """
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
entry, system, failure = sys.argv[2:]
from PySide6.QtCore import QObject, QThread, QTimer, Qt
from PySide6.QtWidgets import QApplication
from mangaproof.config.paths import PathContext
from mangaproof.config.settings import SettingsManager, effective_ui_scale
from mangaproof.main import bootstrap, main
from mangaproof.ui import main_window
from mangaproof.utils.platform import PlatformFacts, use_platform

events = []
class Window(main_window.MainWindow):
    def show(self):
        super().show()
        if failure != 'started':
            pending_host.deleteLater()
        self.destroyed.connect(lambda: events.append('destroyed'))
        for thread in self.findChildren(QThread):
            if thread.isRunning():
                thread.finished.connect(lambda: events.append('stopped'), Qt.DirectConnection)
        if failure == 'show':
            raise RuntimeError('show')

    def maybe_prompt_first_run_settings(self):
        QTimer.singleShot(500, lambda: QApplication.exit(99))
        raise RuntimeError('started')

def failed_exec(app):
    raise RuntimeError('exec')

main_window.MainWindow = Window
if failure != 'started':
    QApplication.exec = failed_exec
host = QObject()
host.setObjectName('host-owned')
pending_host = QObject()
pending_host.setObjectName('awaiting-host-event-loop')
facts = PlatformFacts(system, 'aarch64')
folder = Path.cwd()
path = folder / 'settings.json'
original = b'{"ui_scale": 0.55, "memory_policy": "balanced"}'
if system == 'android':
    path.write_bytes(original)
sys.argv = ['app']
try:
    try:
        with use_platform(facts):
            if entry == 'bootstrap':
                bootstrap(entry_file=str(folder / 'main.py'))
            else:
                main(path_context=PathContext(folder, folder / 'python'))
    except RuntimeError as exc:
        assert str(exc) == failure
    else:
        raise AssertionError('expected startup error')
    if system == 'android':
        assert path.read_bytes() == original
    else:
        assert not path.exists()
        assert SettingsManager(path).is_first_use
    assert events == ['stopped', 'destroyed'], events
    assert host.objectName() == 'host-owned'
    assert pending_host.objectName() == 'awaiting-host-event-loop'
    assert 'QT_SCALE_FACTOR' not in os.environ
    assert effective_ui_scale() == 1.0
finally:
    # 回归时也先停掉仍在运行的线程，避免 Qt 退出时直接 abort 掩盖断言。
    if QApplication.instance() is not None:
        for window in QApplication.topLevelWidgets():
            if isinstance(window, Window):
                window.close()
"""
    _run_qt_script(script, tmp_path, entry, system, failure)


def test_failed_window_cleanup_preserves_startup_exit(tmp_path):
    script = """
import sys
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, sys.argv[1])
from mangaproof.config.paths import PathContext
from mangaproof.main import main

stop = SystemExit(43)
class Window:
    def __init__(self, manager):
        pass
    def show(self):
        raise stop
    def dispose(self):
        raise RuntimeError("window cleanup failed")

sys.modules["mangaproof.ui.main_window"] = SimpleNamespace(MainWindow=Window)
folder = Path.cwd()
try:
    main(["app"], path_context=PathContext(folder, folder / "python"))
except SystemExit as exc:
    assert exc is stop
else:
    raise AssertionError("expected startup exit")
"""
    result = _run_qt_script(script, tmp_path)
    assert "window cleanup failed" in result.stderr


@pytest.mark.parametrize("threaded", [False, True])
def test_report_worker_uses_font_search_path_at_creation(tmp_path, threaded):
    """即使生成时已切换目录，返修单也沿用创建 worker 时的字体目录。"""
    from mangaproof.config.paths import PathContext, use_paths
    from mangaproof.fonts import FONT_FILENAME, find_font_path
    from mangaproof.review.state import TaskState
    from mangaproof.ui import report_worker

    first = PathContext(tmp_path / "first", tmp_path / "python", tmp_path / "bundle")
    second = PathContext(tmp_path / "second", tmp_path / "python")
    first_font = first.bundle_dir / "font" / FONT_FILENAME
    second_font = second.app_dir / "font" / FONT_FILENAME
    first_font.parent.mkdir(parents=True)
    first_font.write_bytes(b"invalid font")  # 只有创建时的目录会回退宋体
    second_font.parent.mkdir(parents=True)
    shutil.copyfile(ROOT / "font" / FONT_FILENAME, second_font)
    out = tmp_path / "out.pdf"
    with use_paths(first):
        assert find_font_path() == first_font
        worker = report_worker.ReportWorker(TaskState(), {}, out, tmp_path)
    with use_paths(second):
        assert find_font_path() == second_font
        if threaded:
            worker.start()
            assert worker.wait(5000)
        else:
            # 同线程执行可观察到 run 返回后是否确实恢复了调用方上下文。
            worker.run()
        pdf = out.read_bytes()
        assert b"/STSong-Light" in pdf and b"+MiSans" not in pdf
        assert find_font_path() == second_font
