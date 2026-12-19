# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""不同安装会话之间的恢复。只在临时目录里模拟替换，不启动实际应用。"""

import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from mangaproof import __version__
from mangaproof.update import cache, platform, platform_dirs, startup
from mangaproof_shared.update_recovery import session_file

from updater import rollback, state
from updater.installer import ExitCode, Installer

import test_updater_support as sup
from test_updater_support import (
    PowerLoss, build_env, interrupt_after_publish, make_options, make_runtime, read_state,
)

pytestmark = pytest.mark.usefixtures("isolated_update_cache")


class SuccessfulStartup(sup.ScriptedLookupOps):
    def __init__(self, env):
        super().__init__()
        self.env = env

    def spawn(self, argv, **kwargs):
        state.write_marker(self.env.marker, self.env.token, self.env.version)
        return 125


def committed_with_partial_old(tmp_path, *, missing="MangaProof", app_cache=False):
    env = build_env(tmp_path)
    if app_cache:
        env.status = platform_dirs.state_file_path()
        env.marker = platform_dirs.success_marker_path()
        env.version = str(__version__)

    old = rollback.old_dir_for(env.install)

    def cleanup(path, **kwargs):
        assert path == old
        (old / missing).unlink()
        raise OSError("旧版部分清理后目录被占用")

    runtime = make_runtime(env, ops=SuccessfulStartup(env), remove_tree=cleanup)
    assert Installer(make_options(env), runtime).run() == ExitCode.OK
    assert read_state(env.status)["phase"] == "SUCCESS"
    assert state.check_marker(env.marker, env.token, env.version).valid
    assert old.is_dir() and not (old / missing).exists()
    (env.install / "settings.json").write_text("new settings", encoding="utf-8")
    return env


def run_next(env, **runtime_kwargs):
    # 令牌和目标版本均改变，故意让本次 SHA 校验失败以检验替换前的现场。
    options = make_options(env, token="tok-next", version="2.0.0", sha256="0" * 64)
    return Installer(options, make_runtime(env, **runtime_kwargs)).run()


def assert_committed_copy(env):
    assert (env.install / "MangaProof").is_file()
    assert (env.install / "_internal" / "data.txt").read_bytes() == b"new build\n"
    assert (env.install / "settings.json").read_text(encoding="utf-8") == "new settings"


def use_cache(env, root, monkeypatch, token):
    root.mkdir(exist_ok=True)
    for name in ("TEMP", "TMP", "XDG_CACHE_HOME"):
        monkeypatch.setenv(name, str(root))
    package_dir = platform_dirs.update_package_dir()
    assert package_dir.parent == root
    package = sup.make_linux_package(package_dir / "update.tar.gz", main_content=token.encode())
    return replace(
        env, package=package, sha256=sup.sha256_of(package), token=token, version=str(__version__),
        status=platform_dirs.state_file_path(), marker=platform_dirs.success_marker_path(),
        backup=platform_dirs.data_backup_dir(), reporter=sup.RecordingReporter(),
    )


@pytest.mark.parametrize("entry", ["installer", "startup"])
@pytest.mark.parametrize("marker", [False, True])
def test_other_cache_cannot_commit_an_interrupted_install(tmp_path, monkeypatch, entry, marker):
    first = use_cache(build_env(tmp_path), tmp_path / "first", monkeypatch, "A")
    runtime = make_runtime(first, ops=SuccessfulStartup(first))
    assert Installer(make_options(first), runtime).run() == ExitCode.OK
    assert read_state(first.status)["phase"] == "SUCCESS"
    assert not first.marker.exists()
    if marker:
        state.write_marker(first.marker, first.token, first.version)
    original_status = first.status.read_bytes()
    (first.install / "settings.json").write_text("new settings", encoding="utf-8")

    second = use_cache(first, tmp_path / "second", monkeypatch, "B")
    with pytest.raises(PowerLoss):
        runtime = make_runtime(second, replace_path=interrupt_after_publish(second.install))
        Installer(make_options(second), runtime).run()
    old = rollback.old_dir_for(first.install)
    assert (first.install / "MangaProof").read_bytes() == b"B"
    assert (old / "MangaProof").read_bytes() == b"A"

    third = use_cache(first, tmp_path / "first", monkeypatch, "C")
    if entry == "startup":
        monkeypatch.setattr(platform, "current_name", lambda facts=None: "linux")
        monkeypatch.setattr(platform.current(), "install_dir", lambda: first.install)
        assert startup.detect_interrupted_update().needs_attention
    else:
        assert run_next(third) == ExitCode.ROLLBACK_FAILED
    assert first.status.read_bytes() == original_status
    assert (old / "settings.json").read_text(encoding="utf-8") == "new settings"
    assert (first.install / "MangaProof").read_bytes() == b"B"
    assert third.package.is_file()

    # 原会话仍能恢复，不能把另一缓存里的旧成功状态当成本次提交。
    retry = use_cache(first, tmp_path / "second", monkeypatch, "D")
    assert run_next(retry) == ExitCode.VALIDATION
    assert_committed_copy(first)
    assert not old.exists()


@pytest.mark.parametrize("interrupted", [False, True])
def test_retry_after_cleanup_failure_respects_deleted_scheme(tmp_path, interrupted):
    env = committed_with_partial_old(tmp_path)
    scheme = "issue_schemes/常见问题.json"
    (env.install / scheme).unlink()
    assert (env.backup / scheme).is_file()

    env.token = "retry"
    if interrupted:
        with pytest.raises(PowerLoss):
            runtime = make_runtime(env, replace_path=interrupt_after_publish(env.install))
            Installer(make_options(env), runtime).run()
        assert run_next(env) == ExitCode.VALIDATION
    else:
        runtime = make_runtime(env, ops=SuccessfulStartup(env))
        assert Installer(make_options(env), runtime).run() == ExitCode.OK
    assert_committed_copy(env)
    assert not (env.install / scheme).exists()
    assert (env.backup / scheme).read_text(encoding="utf-8") == sup.USER_SCHEME


def test_canonical_backup_isolated_across_failed_verification_and_success(
    tmp_path, monkeypatch, isolated_update_cache,
):
    first = use_cache(build_env(tmp_path), isolated_update_cache, monkeypatch, "A")
    scheme = "issue_schemes/常见问题.json"
    assert run_next(first) == ExitCode.VERIFY
    previous = read_state(first.status)
    (first.install / scheme).unlink()
    (first.install / "settings.json").write_text("new settings", encoding="utf-8")
    second = use_cache(first, isolated_update_cache, monkeypatch, "B")
    assert run_next(second) == ExitCode.VERIFY
    current = read_state(second.status)
    old_backup, new_backup = Path(previous["data_backup"]), Path(current["data_backup"])
    assert old_backup != new_backup
    assert (old_backup / scheme).is_file() and not (new_backup / scheme).exists()
    assert (old_backup / "settings.json").read_text(encoding="utf-8") == sup.USER_SETTINGS
    third = use_cache(first, isolated_update_cache, monkeypatch, "C")
    runtime = make_runtime(third, ops=SuccessfulStartup(third))
    assert Installer(make_options(third), runtime).run() == ExitCode.OK
    assert_committed_copy(third)
    assert not (third.install / scheme).exists()
    assert not third.backup.exists() and not third.marker.exists()


@pytest.mark.parametrize("committed", [True, False])
@pytest.mark.parametrize("replace_old", [True, False])
def test_session_cannot_authorize_replaced_directories(tmp_path, committed, replace_old):
    if committed:
        env = committed_with_partial_old(tmp_path, missing="not-user-data.bin")
    else:
        env = build_env(tmp_path)
        with pytest.raises(PowerLoss):
            runtime = make_runtime(env, replace_path=interrupt_after_publish(env.install))
            Installer(make_options(env), runtime).run()
    old = rollback.old_dir_for(env.install)
    path = old if replace_old else env.install
    path.rename(tmp_path / "detached")
    shutil.copytree(tmp_path / "detached", path)
    (path / "keep").touch()
    prior = env.status.read_bytes()
    assert run_next(env) == ExitCode.ROLLBACK_FAILED
    assert (path / "keep").is_file()
    assert (old / "MangaProof").is_file() and (env.install / "MangaProof").is_file()
    assert env.status.read_bytes() == prior


def test_unrecognized_session_file_survives_failed_update(tmp_path):
    env = build_env(tmp_path)
    sibling = session_file(env.install)
    sibling.write_bytes(b"other data")
    runtime = make_runtime(env, ops=SuccessfulStartup(env))
    assert Installer(make_options(env), runtime).run() == ExitCode.REPLACE
    assert sibling.read_bytes() == b"other data"
    assert (env.install / "_internal" / "old-only.txt").is_file()
    assert not rollback.old_dir_for(env.install).exists()


@pytest.mark.parametrize("commit", [True, False])
def test_foreign_old_directory_during_install_is_not_removed_or_restored(tmp_path, commit):
    env = build_env(tmp_path)
    old = rollback.old_dir_for(env.install)
    saved = tmp_path / "saved"

    class ReplaceBackup(SuccessfulStartup):
        def spawn(self, argv, **kwargs):
            old.rename(saved)
            old.mkdir()
            (old / "keep").touch()
            if not commit:
                raise OSError("未能启动")
            return super().spawn(argv, **kwargs)

    runtime = make_runtime(env, ops=ReplaceBackup(env))
    code = Installer(make_options(env), runtime).run()
    assert code == (ExitCode.OK if commit else ExitCode.ROLLBACK_FAILED)
    assert (env.install / "_internal" / "data.txt").is_file()
    assert (old / "keep").is_file()
    assert (saved / "_internal" / "old-only.txt").is_file()


@pytest.mark.parametrize("target", ["windows", "macos"])
def test_desktop_layout_retries_committed_update(tmp_path, target):
    env = build_env(tmp_path)
    env.platform = target
    env.install = sup.make_install_dir(tmp_path / target, platform=target)
    env.package = sup.write_zip(tmp_path / "update.zip", [
        sup.ArchiveEntry(sup.package_main_rel(target), mode=0o755, data=b"new version"),
    ])
    env.sha256 = sup.sha256_of(env.package)
    old = rollback.old_dir_for(env.install)
    runtime = make_runtime(env, ops=SuccessfulStartup(env), remove_tree=lambda *a, **kw: False)
    assert Installer(make_options(env), runtime).run() == ExitCode.OK
    assert old.is_dir()
    env.marker.unlink()
    assert run_next(env) == ExitCode.VERIFY
    assert not old.exists()
    assert (env.install / sup.install_main_rel(target)).read_bytes() == b"new version"
    assert list(env.install.parent.iterdir()) == [env.install]


def test_backup_root_must_not_contain_installation(tmp_path):
    env = build_env(tmp_path)
    opts = make_options(env, data_backup=env.install.parent)
    runtime = make_runtime(env, ops=SuccessfulStartup(env))
    assert Installer(opts, runtime).run() == ExitCode.BACKUP
    assert (env.install / "_internal" / "old-only.txt").is_file()
    assert list(env.install.parent.iterdir()) == [env.install]


@pytest.mark.parametrize("kind", ["other_install", "link", "file"])
def test_renamed_install_preserves_unrelated_archive_name(tmp_path, kind):
    env = build_env(tmp_path)
    sibling = env.install
    env.install = sibling.rename(sibling.with_name("MyReader"))
    if kind == "other_install":
        sup.make_install_dir(sibling.parent)
        (sibling / "keep").touch()
    elif kind == "link":
        target = tmp_path / "other"
        target.mkdir()
        (target / "keep").touch()
        try:
            sibling.symlink_to(target, target_is_directory=True)
        except OSError as exc:
            pytest.skip(f"无法创建目录软链接：{exc}")
    else:
        sibling.write_bytes(b"my file")
    runtime = make_runtime(env, ops=SuccessfulStartup(env))
    assert Installer(make_options(env), runtime).run() == ExitCode.OK
    assert (env.install / "_internal/data.txt").is_file()
    if kind == "file":
        assert sibling.read_bytes() == b"my file"
    else:
        assert sibling.is_symlink() == (kind == "link")
        assert (sibling / "keep").is_file()
    assert set(sibling.parent.iterdir()) == {sibling, env.install}


@pytest.mark.parametrize("fault", ["identity", "write", "read"])
def test_unconfirmed_new_directory_restores_original_and_allows_retry(tmp_path, monkeypatch, fault):
    from updater import installer

    env = build_env(tmp_path)
    original_id = installer.directory_id
    original_write = state.atomic_write_json
    original_read = state.read_json
    triggered = False

    def missing_identity(path):
        nonlocal triggered
        if path.name == env.install.name and rollback.old_dir_for(env.install).is_dir():
            triggered = True
            return ""
        return original_id(path)

    def no_space(path, payload):
        nonlocal triggered
        if payload.get("phase") == "EXTRACT" and payload.get("install_id"):
            triggered = True
            raise OSError("disk full")
        original_write(path, payload)

    def unreadable(path):
        nonlocal triggered
        data = original_read(path)
        if data and data["phase"] == "EXTRACT" and data.get("install_id"):
            triggered = True
            return None
        return data

    with monkeypatch.context() as patch:
        if fault == "identity":
            patch.setattr(installer, "directory_id", missing_identity)
        elif fault == "write":
            patch.setattr(state, "atomic_write_json", no_space)
        else:
            patch.setattr(state, "read_json", unreadable)
        runtime = make_runtime(env, ops=SuccessfulStartup(env))
        code = Installer(make_options(env), runtime).run()
    assert triggered
    assert code == ExitCode.EXTRACT
    assert "LAUNCH_NEW" not in env.reporter.phases
    assert (env.install / "_internal/old-only.txt").is_file()
    assert (env.install / "settings.json").read_text(encoding="utf-8") == sup.USER_SETTINGS
    assert list(env.install.parent.iterdir()) == [env.install]
    env.token = "retry"
    assert Installer(make_options(env), make_runtime(env, ops=SuccessfulStartup(env))).run() == ExitCode.OK
    assert (env.install / "_internal/data.txt").is_file()


def test_move_failure_after_verification_rolls_back_and_cleans_only_own_stage(tmp_path):
    env = build_env(tmp_path)
    other = env.install.parent / ".mp-unrelated"
    other.mkdir()
    (other / "keep").touch()

    def move(src, dst, **kwargs):
        if dst == env.install:
            assert src.parent.parent == env.install.parent
            assert (src / "_internal/data.txt").is_file()
            assert ("确认主程序", "MangaProof") in env.reporter.items
            assert not env.install.exists()
            raise PermissionError("access denied")
        rollback.replace_path(src, dst, **kwargs)

    runtime = make_runtime(env, replace_path=move, ops=SuccessfulStartup(env))
    assert Installer(make_options(env), runtime).run() == ExitCode.EXTRACT
    assert (env.install / "_internal/old-only.txt").is_file()
    assert (other / "keep").is_file()
    assert set(env.install.parent.iterdir()) == {env.install, other}


@pytest.mark.parametrize("replaced", ["stage", "candidate", "state"])
def test_recheck_before_moving_cannot_publish_or_clean_foreign_data(tmp_path, replaced):
    env = build_env(tmp_path)
    foreign = []

    class ReplaceBeforeMove(sup.RecordingReporter):
        def item(self, rel_path, action=""):
            super().item(rel_path, action)
            if action != "改名":
                return
            if replaced == "state":
                env.status.write_text("{}", encoding="utf-8")
                return
            stage, = env.install.parent.glob(".mp-*")
            path = stage if replaced == "stage" else stage / sup.LINUX_ROOT
            path.rename(tmp_path / "detached")
            path.mkdir()
            (path / "keep").touch()
            foreign.append(path / "keep")

    runtime = make_runtime(env, reporter=ReplaceBeforeMove(), ops=SuccessfulStartup(env))
    assert Installer(make_options(env), runtime).run() == ExitCode.EXTRACT
    assert (env.install / "_internal/old-only.txt").is_file()
    assert not rollback.old_dir_for(env.install).exists()
    if replaced == "state":
        assert list(env.install.parent.iterdir()) == [env.install]
    else:
        assert foreign and foreign[0].is_file()


def test_locked_failure_does_not_remove_an_unrelated_parked_copy(tmp_path, monkeypatch):
    env = build_env(tmp_path)
    unrelated = env.install.with_name(env.install.name + ".new-failed")
    unrelated.mkdir()
    (unrelated / "keep").touch()
    original_remove = rollback.remove_tree

    def locked(path, **kwargs):
        return False if path == env.install else original_remove(path, **kwargs)

    class CannotLaunch(sup.ScriptedLookupOps):
        def spawn(self, argv, **kwargs):
            raise OSError("启动失败")

    monkeypatch.setattr(rollback, "remove_tree", locked)
    runtime = make_runtime(env, ops=CannotLaunch())
    assert Installer(make_options(env), runtime).run() == ExitCode.LAUNCH
    assert (unrelated / "keep").is_file()
    assert (env.install / "_internal/old-only.txt").is_file()
    assert not rollback.old_dir_for(env.install).exists()


@pytest.mark.parametrize(
    "phase,keep_marker",
    [("SUCCESS", True), ("SUCCESS", False), ("CLEANUP", False), ("WAIT_SUCCESS", True)],
)
def test_new_token_preserves_committed_install(tmp_path, phase, keep_marker):
    env = committed_with_partial_old(tmp_path)
    prior = read_state(env.status)
    prior["phase"] = phase
    state.atomic_write_json(env.status, prior)
    if not keep_marker:
        env.marker.unlink()

    code = run_next(env)

    assert_committed_copy(env)
    assert not rollback.old_dir_for(env.install).exists()
    assert code == ExitCode.VERIFY
    assert read_state(env.status)["token"] == "tok-next"


@pytest.mark.parametrize("outcome", ["denied", "scheduled", "error", "interrupt"])
def test_blocked_old_cleanup_stops_before_next_install_and_preserves_evidence(tmp_path, outcome):
    env = committed_with_partial_old(tmp_path)
    env.marker.unlink()
    prior = env.status.read_bytes()
    old = rollback.old_dir_for(env.install)

    def still_locked(path, **kwargs):
        assert path == old
        if outcome == "interrupt":
            raise KeyboardInterrupt()
        if outcome == "error":
            raise OSError("占用")
        return outcome == "scheduled"  # Windows 只登记重启删除，目录实际仍在。

    if outcome == "interrupt":
        with pytest.raises(KeyboardInterrupt):
            run_next(env, remove_tree=still_locked)
    else:
        assert run_next(env, remove_tree=still_locked) == ExitCode.ROLLBACK_FAILED

    assert old.exists()
    assert_committed_copy(env)
    assert env.status.read_bytes() == prior
    assert run_next(env) == ExitCode.VERIFY
    assert_committed_copy(env)


@pytest.mark.parametrize(
    "invalid", ["token", "other_token", "version", "install_dir", "foreign_marker", "old_dir"],
)
def test_unrelated_success_evidence_cannot_discard_a_valid_backup(tmp_path, invalid):
    env = committed_with_partial_old(tmp_path, missing="not-user-data.bin")
    old = rollback.old_dir_for(env.install)
    (env.install / "MangaProof").write_bytes(b"half-extracted")
    other = tmp_path / "another-install"
    other.mkdir()
    (other / "keep").touch()
    previous = state.UpdateState.from_dict(read_state(env.status))
    previous.phase = "WAIT_SUCCESS"
    if invalid == "token":
        previous.token = " "
        state.write_marker(env.marker, previous.token, env.version)
    elif invalid == "other_token":
        previous.token = "tok-next"
    elif invalid == "version":
        previous.version = "3.0"
    elif invalid == "install_dir":
        previous.install_dir = str(other)
    elif invalid == "old_dir":
        previous.old_dir = str(other)
    else:
        alternate = other / "marker.json"
        env.marker.rename(alternate)
        previous.success_marker = str(alternate)
    state.StateStore(env.status).save(previous)

    assert run_next(env) == ExitCode.ROLLBACK_FAILED
    assert (old / "_internal" / "old-only.txt").is_file()
    assert (env.install / "MangaProof").read_bytes() == b"half-extracted"
    assert (other / "keep").is_file()


def test_lost_state_and_incomplete_backup_keep_current_install(tmp_path):
    env = committed_with_partial_old(tmp_path)
    env.status.unlink()
    env.marker.unlink()
    assert run_next(env) == ExitCode.ROLLBACK_FAILED
    assert_committed_copy(env)
    assert rollback.old_dir_for(env.install).is_dir()


def test_prior_commit_without_current_executable_keeps_old_backup(tmp_path):
    env = committed_with_partial_old(tmp_path)
    old = rollback.old_dir_for(env.install)
    (old / "MangaProof").write_bytes(b"previous")
    (env.install / "MangaProof").unlink()
    assert run_next(env) == ExitCode.ROLLBACK_FAILED
    assert (old / "MangaProof").read_bytes() == b"previous"
    assert (env.install / "settings.json").read_text(encoding="utf-8") == "new settings"


@pytest.mark.parametrize("invalid", [{"platform": "invalid"}, {"token": " "}, {"version": ""}])
def test_invalid_invocation_cannot_trigger_recovery_before_validation(tmp_path, invalid):
    env = committed_with_partial_old(tmp_path)
    prior = env.status.read_bytes()
    options = make_options(env, **invalid)
    assert Installer(options, make_runtime(env)).run() == ExitCode.VALIDATION
    assert_committed_copy(env)
    assert env.status.read_bytes() == prior


def test_cli_failure_does_not_show_previous_success_as_reason(tmp_path, monkeypatch, capsys):
    from updater import main

    env = committed_with_partial_old(tmp_path)
    monkeypatch.setattr(main, "setup_logging", lambda args: None)
    monkeypatch.setattr(main, "install_excepthooks", lambda: None)
    monkeypatch.setattr(main, "run", lambda options: ExitCode.ROLLBACK_FAILED)
    code = main.main([
        "--install-dir", str(env.install), "--package", str(env.package),
        "--data-backup", str(env.backup), "--success-marker", str(env.marker),
        "--version", "2.0.0", "--token", "tok-next", "--platform", env.platform,
        "--status-file", str(env.status), "--cli",
    ])
    assert code == ExitCode.ROLLBACK_FAILED
    assert "更新成功" not in capsys.readouterr().err


@pytest.fixture
def after_partial_cleanup(tmp_path, monkeypatch):
    """旧版主程序文件还在，部分依赖已删除，当前安装与最后编辑必须保留。"""
    env = committed_with_partial_old(
        tmp_path, missing="_internal/old-only.txt", app_cache=True,
    )
    # 用 Linux 假安装包验证跨端握手逻辑。
    monkeypatch.setattr(platform, "current_name", lambda facts=None: "linux")
    monkeypatch.setattr(platform.current(), "install_dir", lambda: env.install)
    return env


def test_restart_cleans_committed_install_and_matching_cache(after_partial_cleanup):
    env = after_partial_cleanup
    old = rollback.old_dir_for(env.install)
    prior = read_state(env.status)
    prior["phase"] = "WAIT_SUCCESS"
    state.atomic_write_json(env.status, prior)
    report = startup.detect_interrupted_update()
    assert report.finished_marker and not report.needs_attention
    assert not old.exists() and str(old) in report.cleaned
    assert not platform_dirs.update_package_dir(create=False).exists()
    assert_committed_copy(env)
    assert list(env.install.parent.iterdir()) == [env.install]


def test_restart_keeps_both_versions_if_legacy_handshake_used_old_version(
    after_partial_cleanup, monkeypatch,
):
    """旧主程序或人工安装传错版本，标记与状态虽一致也不能据此删除旧目录。"""
    env = after_partial_cleanup
    old = rollback.old_dir_for(env.install)
    prior = env.status.read_bytes()
    assert state.check_marker(env.marker, env.token, env.version).valid
    monkeypatch.setattr(startup, "__version__", "99.0.0")
    report = startup.detect_interrupted_update()
    assert report.needs_attention and not report.finished_marker and not report.cleaned
    assert env.status.read_bytes() == prior and env.marker.is_file()
    assert (old / "MangaProof").is_file()
    assert_committed_copy(env)


def test_restart_cleanup_failure_keeps_commit_for_next_token(after_partial_cleanup, monkeypatch):
    env = after_partial_cleanup
    old = rollback.old_dir_for(env.install)
    before = env.status.read_bytes()
    original = shutil.rmtree

    def blocked(path, *args, **kwargs):
        if path == old:
            raise PermissionError("旧版依赖被占用")
        return original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "rmtree", blocked)
        report = startup.detect_interrupted_update()

    assert report.finished_marker
    assert not report.cleaned
    assert env.status.read_bytes() == before
    assert state.check_marker(env.marker, env.token, env.version).valid
    assert (old / "MangaProof").is_file()
    assert run_next(env) == ExitCode.VERIFY
    assert_committed_copy(env)
    assert not old.exists()


@pytest.mark.parametrize("evidence", ["cache_cleared", "lost_status", "bad_status", "wrong_token",
                                      "wrong_version", "interrupted_wait", "other_install",
                                      "missing_session", "broken_session"])
def test_unknown_recovery_keeps_both_copies_on_restart_and_retry(after_partial_cleanup, evidence):
    env = after_partial_cleanup
    old = rollback.old_dir_for(env.install)
    if evidence == "cache_cleared":
        assert cache.clear_update_cache().ok
        assert not env.status.exists() and not env.marker.exists()
    elif evidence == "lost_status":
        env.status.unlink()
    elif evidence == "bad_status":
        env.status.write_text("{broken", encoding="utf-8")
    elif evidence == "missing_session":
        session_file(env.install).unlink()
    elif evidence == "broken_session":
        session_file(env.install).write_bytes(b"broken")
    elif evidence == "wrong_token":
        state.write_marker(env.marker, "unrelated", env.version)
    elif evidence == "wrong_version":
        state.write_marker(env.marker, env.token, "1.0.1")
    elif evidence == "other_install":
        status = read_state(env.status)
        status["install_dir"] = str(env.install.parent / "OtherApp")
        state.atomic_write_json(env.status, status)
    else:
        status = read_state(env.status)
        status["phase"] = "WAIT_SUCCESS"
        state.atomic_write_json(env.status, status)
        env.marker.unlink()

    report = startup.detect_interrupted_update()
    assert report.needs_attention
    assert report.cleaned == []
    assert run_next(env) == ExitCode.ROLLBACK_FAILED
    assert_committed_copy(env)
    assert (old / "MangaProof").is_file()
    assert (old / "settings.json").read_text(encoding="utf-8") == sup.USER_SETTINGS


@pytest.mark.parametrize("old_exists", [True, False])
def test_success_record_alone_does_not_clear_a_later_download(after_partial_cleanup, old_exists):
    env = after_partial_cleanup
    if not old_exists:
        shutil.rmtree(rollback.old_dir_for(env.install))
    env.marker.unlink()
    next_package = env.status.parent / "next-update.tar.gz"
    next_package.write_bytes(b"new download")

    assert str(next_package.parent) not in startup.detect_interrupted_update().cleaned
    assert next_package.read_bytes() == b"new download"


@pytest.mark.parametrize("phase", ["RENAME_OLD", "EXTRACT", "RESTORE_DATA", "ROLLBACK", "FAILED"])
def test_known_incomplete_session_restores_previous_copy(tmp_path, phase):
    env = build_env(tmp_path)
    old = rollback.old_dir_for(env.install)
    with pytest.raises(PowerLoss):
        runtime = make_runtime(env, replace_path=interrupt_after_publish(env.install))
        Installer(make_options(env), runtime).run()
    prior = read_state(env.status)
    prior["phase"] = phase
    state.atomic_write_json(env.status, prior)

    assert run_next(env) == ExitCode.VALIDATION
    assert (env.install / "_internal" / "old-only.txt").is_file()
    assert (env.install / "settings.json").read_text(encoding="utf-8") == sup.USER_SETTINGS
    assert not old.exists()


@pytest.mark.parametrize("old_marker", [None, "first-session", "conflicting-token"])
def test_unwritable_state_cannot_reuse_earlier_success_on_third_run(
    tmp_path, monkeypatch, old_marker,
):
    """A 成功、B 状态未能更新、C 恢复时不能把 B 的半成品当成 A 的完整安装。"""
    env = build_env(tmp_path)
    env.token = "first-session"
    runtime = make_runtime(env, ops=SuccessfulStartup(env))
    assert Installer(make_options(env), runtime).run() == ExitCode.OK
    assert read_state(env.status)["phase"] == "SUCCESS"
    assert not env.marker.exists()
    if old_marker:
        state.write_marker(env.marker, old_marker, env.version)
    prior = env.status.read_bytes()
    (env.install / "settings.json").write_text("new settings", encoding="utf-8")

    # 新的安装包使用相同缓存位置。若仍允许改名，模拟写出新版主程序后断电。
    sup.make_linux_package(env.package, main_content=b"unfinished app")
    env.sha256 = sup.sha256_of(env.package)
    env.reporter = sup.RecordingReporter()
    options = make_options(env, token="second-session", version="2.0")
    original_write = state.atomic_write_json

    def disk_full(path, payload):
        # 即使在失败收尾时恢复写入能力，也不该用 B 的 FAILED 覆盖 A 的状态。
        if path == env.status and payload.get("phase") != "FAILED":
            raise OSError("disk full")
        original_write(path, payload)

    def interrupted_replace(src, dst, **kwargs):
        src.rename(dst)
        src.mkdir()
        (src / "MangaProof").write_bytes(b"unfinished app")
        raise PowerLoss()

    runtime = make_runtime(env, replace_path=interrupted_replace)
    with monkeypatch.context() as patch:
        patch.setattr(state, "atomic_write_json", disk_full)
        try:
            code = Installer(options, runtime).run()
        except PowerLoss:
            code = None

    result = env.reporter.result
    after_second = env.status.read_bytes()
    marker = state.read_marker(env.marker)
    env.reporter = sup.RecordingReporter()
    third = run_next(env)

    assert_committed_copy(env)
    assert third == ExitCode.VERIFY
    assert code == ExitCode.REPLACE
    assert result and not result[0] and "状态文件" in result[1]
    assert after_second == prior
    assert (marker or {}).get("token") == old_marker
    assert not rollback.old_dir_for(env.install).exists()


def test_redirected_state_store_cannot_authorize_replacement(tmp_path):
    env = build_env(tmp_path)
    runtime = make_runtime(env, ops=SuccessfulStartup(env))
    assert Installer(make_options(env), runtime).run() == ExitCode.OK
    prior = env.status.read_bytes()

    sup.make_linux_package(env.package, main_content=b"another version")
    env.sha256 = sup.sha256_of(env.package)
    env.token = "second-session"
    runtime = make_runtime(
        env, ops=SuccessfulStartup(env), store=state.StateStore(tmp_path / "different.json"),
    )
    assert Installer(make_options(env), runtime).run() == ExitCode.REPLACE
    assert env.status.read_bytes() == prior
    assert (env.install / "MangaProof").read_bytes() != b"another version"


def test_diagnostic_state_write_failure_remains_nonfatal(tmp_path, monkeypatch):
    env = build_env(tmp_path)
    original_write = state.atomic_write_json

    def flaky_write(path, payload):
        if path == env.status and payload["phase"] in ("INIT", "BACKUP_DATA", "CLEANUP"):
            raise OSError("transient error")
        original_write(path, payload)

    monkeypatch.setattr(state, "atomic_write_json", flaky_write)
    runtime = make_runtime(env, ops=SuccessfulStartup(env))
    assert Installer(make_options(env), runtime).run() == ExitCode.OK
    assert read_state(env.status)["phase"] == "SUCCESS"
    assert (env.install / "_internal" / "data.txt").is_file()


def test_cannot_read_replacement_checkpoint_stops_before_rename(tmp_path, monkeypatch):
    env = build_env(tmp_path)
    runtime = make_runtime(env, ops=SuccessfulStartup(env))
    with monkeypatch.context() as patch:
        patch.setattr(state, "read_json", lambda path: None)
        assert Installer(make_options(env), runtime).run() == ExitCode.REPLACE
    assert (env.install / "_internal" / "old-only.txt").is_file()
    assert env.package.is_file()
    assert not rollback.old_dir_for(env.install).exists()
    assert read_state(env.status)["phase"] == "RENAME_OLD"
    assert "状态文件" in env.reporter.result[1]


def test_old_dir_appearing_at_replacement_boundary_is_preserved(tmp_path):
    env = build_env(tmp_path)
    old = rollback.old_dir_for(env.install)

    class ConcurrentBackup(sup.RecordingReporter):
        def phase(self, phase):
            super().phase(phase)
            if phase == "RENAME_OLD":
                old.mkdir()
                (old / "keep").touch()

    runtime = make_runtime(env, ops=SuccessfulStartup(env), reporter=ConcurrentBackup())
    assert Installer(make_options(env), runtime).run() == ExitCode.REPLACE
    assert (old / "keep").is_file()
    assert (env.install / "_internal" / "old-only.txt").is_file()
    assert env.package.is_file()
