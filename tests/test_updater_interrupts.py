# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""安装器出错和中断时，检查用户最终能启动哪个版本及进程退出语义。"""

import pytest

from updater import main, rollback, state, ui
from updater.installer import ExitCode, Installer

import test_updater_support as sup
from test_updater_support import build_env, make_options, make_runtime, read_state


pytestmark = pytest.mark.usefixtures("isolated_update_cache")


def assert_restored(env):
    assert (env.install / "_internal" / "old-only.txt").is_file()
    assert (env.install / "settings.json").read_text(encoding="utf-8") == sup.USER_SETTINGS
    assert not rollback.old_dir_for(env.install).exists()
    assert env.package.is_file()
    assert read_state(env.status)["phase"] == "FAILED"


@pytest.mark.parametrize("stop", [KeyboardInterrupt(), SystemExit(43)])
def test_exit_during_rename_restores_before_propagating(tmp_path, stop):
    env = build_env(tmp_path)

    def replace(src, dst, **kwargs):
        # 模拟改名已完成但 renamed_old 尚未落盘就被中断。
        src.rename(dst)
        raise stop

    runtime = make_runtime(env, replace_path=replace)
    with pytest.raises(type(stop)) as info:
        Installer(make_options(env), runtime).run()

    assert info.value is stop
    assert_restored(env)
    assert "内部错误" not in read_state(env.status)["error"]


def test_reporting_failure_cannot_prevent_rollback(tmp_path):
    env = build_env(tmp_path)

    class BrokenReporter(sup.RecordingReporter):
        def phase(self, phase):
            super().phase(phase)
            if "EXTRACT" in self.phases:
                raise RuntimeError("进度窗口异常")

        def item(self, rel_path, action=""):
            if "EXTRACT" in self.phases:
                raise RuntimeError("进度窗口异常")

    runtime = make_runtime(env, reporter=BrokenReporter())
    assert Installer(make_options(env), runtime).run() == ExitCode.INTERNAL
    assert_restored(env)
    assert "进度窗口异常" in read_state(env.status)["error"]


class MarkingOps(sup.ScriptedLookupOps):
    def __init__(self, env):
        super().__init__()
        self.env = env

    def spawn(self, argv, **kwargs):
        state.write_marker(self.env.marker, self.env.token, self.env.version)
        return 123


@pytest.mark.parametrize("error", [KeyboardInterrupt(), SystemExit(42), RuntimeError("清理失败")])
def test_cleanup_failure_after_old_removed_keeps_new_version(tmp_path, error):
    env = build_env(tmp_path)

    def remove(path, **kwargs):
        assert path == rollback.old_dir_for(env.install)
        assert rollback.remove_tree(path)
        raise error

    runtime = make_runtime(env, ops=MarkingOps(env), remove_tree=remove)
    installer = Installer(make_options(env), runtime)
    if isinstance(error, Exception):
        assert installer.run() == ExitCode.OK
    else:
        with pytest.raises(type(error)) as info:
            installer.run()
        assert info.value is error
    assert (env.install / "_internal" / "data.txt").read_text() == "new build\n"
    assert (env.install / "settings.json").read_text(encoding="utf-8") == sup.USER_SETTINGS
    assert "ROLLBACK" not in env.reporter.phases
    assert read_state(env.status)["phase"] == "SUCCESS"


@pytest.mark.parametrize("stop", [KeyboardInterrupt(), SystemExit(47)])
def test_console_propagates_exit(stop):
    def work(reporter):
        raise stop

    with pytest.raises(type(stop)) as info:
        ui.run_with_ui(work, cli=True)
    assert info.value is stop


@pytest.mark.parametrize("stop", [KeyboardInterrupt(), SystemExit(45)])
def test_main_propagates_exit_without_marking_crash(tmp_path, monkeypatch, stop):
    env = build_env(tmp_path)

    def run(options):
        raise stop

    monkeypatch.setattr(main, "setup_logging", lambda args: None)
    monkeypatch.setattr(main, "install_excepthooks", lambda: None)
    monkeypatch.setattr(main, "run", run)
    with pytest.raises(type(stop)) as info:
        main.main([
            "--install-dir", str(env.install), "--package", str(env.package),
            "--data-backup", str(env.backup), "--success-marker", str(env.marker),
            "--version", env.version, "--token", env.token, "--platform", env.platform,
            "--status-file", str(env.status), "--cli",
        ])
    assert info.value is stop
    assert not env.status.exists()


def test_launch_error_and_rollback_error_have_distinct_results(tmp_path, monkeypatch):
    env = build_env(tmp_path)

    def denied(*args, **kwargs):
        raise PermissionError("启动被拒")

    def blocked(*args, **kwargs):
        raise rollback.RollbackError("旧版被占用")

    ops = sup.ScriptedLookupOps()
    monkeypatch.setattr(ops, "spawn", denied)
    monkeypatch.setattr(rollback, "rollback", blocked)
    code = Installer(make_options(env), make_runtime(env, ops=ops)).run()
    assert code == ExitCode.ROLLBACK_FAILED
    error = read_state(env.status)["error"]
    assert "启动被拒" in error and "旧版被占用" in error
    assert env.reporter.result == (False, error)
    assert (rollback.old_dir_for(env.install) / "settings.json").is_file()


def test_interrupt_during_rollback_progress_waits_for_old_version(tmp_path, monkeypatch):
    env = build_env(tmp_path)

    def denied(*args, **kwargs):
        raise PermissionError("启动被拒")

    class InterruptedReporter(sup.RecordingReporter):
        def phase(self, phase):
            super().phase(phase)
            if phase == "ROLLBACK":
                raise SystemExit(30)

    ops = sup.ScriptedLookupOps()
    monkeypatch.setattr(ops, "spawn", denied)
    runtime = make_runtime(env, ops=ops, reporter=InterruptedReporter())
    with pytest.raises(SystemExit) as info:
        Installer(make_options(env), runtime).run()
    assert info.value.code == 30
    assert_restored(env)
    assert "启动被拒" in read_state(env.status)["error"]


def test_error_before_init_preserves_previous_old_dir(tmp_path):
    env = build_env(tmp_path)
    old = rollback.old_dir_for(env.install)
    old.mkdir()
    (old / "previous").touch()

    options = make_options(env, package=env.package.relative_to(tmp_path))
    assert Installer(options, make_runtime(env)).run() == ExitCode.VALIDATION
    assert (env.install / "settings.json").is_file()
    assert (old / "previous").is_file()


def test_rollback_with_missing_old_keeps_only_remaining_copy(tmp_path):
    env = build_env(tmp_path)
    st = state.UpdateState(install_dir=str(env.install), renamed_old=True)
    with pytest.raises(rollback.RollbackError):
        rollback.rollback(st)
    assert (env.install / "MangaProof").is_file()
    assert (env.install / "settings.json").is_file()


def test_stale_marker_removal_failure_rejects_launch(tmp_path, monkeypatch):
    env = build_env(tmp_path)
    state.write_marker(env.marker, env.token, env.version)
    monkeypatch.setattr(state, "remove_marker", lambda marker: False)

    def should_not_launch(*args, **kwargs):
        pytest.fail("残留标记未清除，不能启动并误判成功")

    ops = sup.ScriptedLookupOps()
    monkeypatch.setattr(ops, "spawn", should_not_launch)
    code = Installer(make_options(env), make_runtime(env, ops=ops)).run()
    assert code == ExitCode.LAUNCH
    assert_restored(env)


def test_interrupt_while_moving_old_back_finishes_recovery(tmp_path, monkeypatch):
    env = build_env(tmp_path)
    original_replace = rollback.replace_path
    stop = KeyboardInterrupt()

    def denied(*args, **kwargs):
        raise PermissionError("启动被拒")

    def interrupt_once(src, dst, **kwargs):
        monkeypatch.setattr(rollback, "replace_path", original_replace)
        raise stop

    ops = sup.ScriptedLookupOps()
    monkeypatch.setattr(ops, "spawn", denied)
    runtime = make_runtime(env, ops=ops, replace_path=original_replace)
    monkeypatch.setattr(rollback, "replace_path", interrupt_once)
    with pytest.raises(KeyboardInterrupt) as info:
        Installer(make_options(env), runtime).run()
    assert info.value is stop
    assert_restored(env)


@pytest.mark.parametrize("stop", [KeyboardInterrupt(), SystemExit(48)])
def test_interrupt_while_waiting_for_marker_rolls_back(tmp_path, monkeypatch, stop):
    env = build_env(tmp_path)

    def wait(seconds):
        raise stop

    ops = sup.ScriptedLookupOps()
    monkeypatch.setattr(ops, "spawn", lambda *args, **kwargs: 123)
    monkeypatch.setattr(ops, "alive", lambda pid: True)
    runtime = make_runtime(env, ops=ops, sleep=wait)
    with pytest.raises(type(stop)) as info:
        Installer(make_options(env), runtime).run()
    assert info.value is stop
    assert_restored(env)
    assert env.reporter.phases[-3:] == ["WAIT_SUCCESS", "ROLLBACK", "FAILED"]


def test_interrupt_after_rollback_rename_keeps_restored_files(tmp_path, monkeypatch):
    env = build_env(tmp_path)
    original_replace = rollback.replace_path

    def denied(*args, **kwargs):
        raise PermissionError("启动被拒")

    def interrupt_after_move(src, dst, **kwargs):
        original_replace(src, dst, **kwargs)
        raise SystemExit(55)

    ops = sup.ScriptedLookupOps()
    monkeypatch.setattr(ops, "spawn", denied)
    runtime = make_runtime(env, ops=ops, replace_path=original_replace)
    monkeypatch.setattr(rollback, "replace_path", interrupt_after_move)
    with pytest.raises(SystemExit) as info:
        Installer(make_options(env), runtime).run()
    assert info.value.code == 55
    assert_restored(env)


def test_interruption_restoring_previous_run_finishes_before_exit(tmp_path, monkeypatch):
    env = build_env(tmp_path)
    env.install.rename(rollback.old_dir_for(env.install))
    original_replace = rollback.replace_path
    stop = KeyboardInterrupt()

    def interrupt_once(src, dst, **kwargs):
        monkeypatch.setattr(rollback, "replace_path", original_replace)
        raise stop

    monkeypatch.setattr(rollback, "replace_path", interrupt_once)
    with pytest.raises(KeyboardInterrupt) as info:
        Installer(make_options(env), make_runtime(env)).run()
    assert info.value is stop
    assert_restored(env)
    assert "BACKUP_DATA" not in env.reporter.phases
