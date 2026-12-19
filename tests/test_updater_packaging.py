# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""打包与 CLI 契约单测（需求 §43/§45/§46）。

1. ``packaging/installer.spec`` 是 **onefile + windowed + 不 exclude tkinter**
   （CI 直接按 ``--distpath dist-installer`` 构建，产物名必须对得上）；
2. CLI 入口的参数名/退出码与主程序侧约定一致，且**不依赖 cwd**；
3. 三份桌面主程序清单收录运行时才选择的平台模块；
4. 各端包含共享包，安装器独立运行，wheel 和 Android 不收桌面安装器源码。
"""

from __future__ import annotations

import io
import logging
import os
import runpy
import shutil
import subprocess
import sys
import textwrap
import threading
import tomllib
from pathlib import Path
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).parent.parent
SPEC = ROOT / "packaging" / "installer.spec"
MAIN_SPECS = [SPEC.with_name(f"main_{os_name}.spec") for os_name in ("linux", "macos", "win")]
SHARED_MODULES = {
    "mangaproof_shared.user_data",
    "mangaproof_shared.hashing",
    "mangaproof_shared.checksum",
    "mangaproof_shared.install_permissions",
    "mangaproof_shared.platform_dirs",
    "mangaproof_shared.paths",
    "mangaproof_shared.update_recovery",
}

from mangaproof.update.platform import PLATFORM_MODULES  # noqa: E402
from updater import main as updater_main  # noqa: E402
from updater import state, ui  # noqa: E402
from updater.installer import ExitCode  # noqa: E402


def _read_spec(path: Path):
    """只求值清单，记录传给 PyInstaller 的实际参数，不执行分析或打包。"""
    builders = {key: Mock() for key in ("Analysis", "PYZ", "EXE", "COLLECT", "BUNDLE")}
    runpy.run_path(str(path), init_globals={"SPECPATH": str(path.parent), **builders})
    return builders


def test_installer_spec_is_onefile_windowed_without_excluding_tkinter():
    builders = _read_spec(SPEC)
    analysis = builders["Analysis"].call_args
    assert analysis.args[0] == [str(ROOT / "updater" / "main.py")]
    assert SHARED_MODULES <= set(analysis.kwargs["hiddenimports"])
    assert all(name.split(".")[0] != "mangaproof" for name in analysis.kwargs["hiddenimports"])
    assert "mangaproof" in analysis.kwargs["excludes"]
    assert not {"tkinter", "mangaproof_shared"} & set(analysis.kwargs["excludes"])
    exe = builders["EXE"].call_args.kwargs
    assert exe["name"] == "MangaProof-update-installer"
    assert exe["exclude_binaries"] is False
    assert exe["console"] is False
    assert exe["upx"] is False
    builders["COLLECT"].assert_not_called()


def test_wheel_includes_application_entry_and_shared_package():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    packages = project["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"]
    assert {"mangaproof", "mangaproof_shared"} <= set(packages)
    assert "updater" not in packages
    assert project["project"]["scripts"]["mangaproof"] == "mangaproof.main:bootstrap"


def test_android_includes_application_and_shared_sources_only():
    from scripts.android import build_android

    excluded = build_android.SOURCE_EXCLUDE_DIRS.split(",")
    assert "py" in build_android.SOURCE_INCLUDE_EXTS.split(",")
    assert not {"mangaproof", "mangaproof_shared"} & set(excluded)
    assert "updater" in excluded


def _required_args(directory: Path) -> list[str]:
    return [
        "--install-dir", str(directory / "app"), "--package", str(directory / "pkg"),
        "--data-backup", str(directory / "backup"), "--success-marker", str(directory / "marker"),
        "--version", "1.1.0", "--token", "tok", "--platform", "linux",
    ]


def test_cli_flags_match_the_cross_process_contract(tmp_path):
    args = _required_args(tmp_path)
    options = updater_main.parse_options(args)
    assert options.sha256 == "" and options.parent_pid == 0
    assert options.status_file is None and options.cli is False
    assert options.allow_direct_launch is False
    status = tmp_path / "installer-state.json"
    explicit = updater_main.parse_options([
        *args, "--sha256", "a" * 64, "--parent-pid", "25", "--cli",
        "--status-file", str(status), "--allow-direct-launch",
    ])
    assert explicit.sha256 == "a" * 64 and explicit.parent_pid == 25
    assert explicit.status_file == status and explicit.cli is True
    assert explicit.allow_direct_launch is True


@pytest.mark.parametrize("missing", [
    "--install-dir", "--package", "--data-backup", "--success-marker",
    "--version", "--token", "--platform",
])
def test_each_required_flag_is_enforced(tmp_path, capsys, missing):
    args = _required_args(tmp_path)
    index = args.index(missing)
    del args[index:index + 2]
    with pytest.raises(SystemExit) as exc:
        updater_main.parse_options(args)
    assert exc.value.code == ExitCode.USAGE
    assert missing in capsys.readouterr().err.splitlines()[-1]


def test_marker_argv_contract_constants():
    from updater import state as st

    assert st.ARG_TOKEN == "--update-token"
    assert st.ARG_MARKER == "--success-marker"
    assert st.ARG_VERSION == "--update-version"
    assert st.STATE_FILE_NAME == "installer-state.json"


def test_normalize_path_requires_absolute(tmp_path: Path, monkeypatch):
    assert updater_main.normalize_path(str(tmp_path / "a" / ".." / "b")) == tmp_path / "b"
    with pytest.raises(ValueError):
        updater_main.normalize_path("relative/path")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError):
        updater_main.normalize_path("MangaProof")  # cwd 里有同名目录也不行（§45）


def test_parse_options_builds_absolute_paths(tmp_path: Path):
    argv = [
        "--install-dir", str(tmp_path / "MangaProof"),
        "--package", str(tmp_path / "pkg.tar.gz"),
        "--data-backup", str(tmp_path / "backup"),
        "--success-marker", str(tmp_path / "tmp" / "marker.json"),
        "--version", "1.1.0.alpha",
        "--token", "tok",
        "--platform", "linux",
        "--sha256", "a" * 64,
        "--parent-pid", "4242",
        "--cli",
    ]
    options = updater_main.parse_options(argv)
    assert options.install_dir.is_absolute()
    assert options.parent_pid == 4242
    assert options.cli is True
    assert options.state_path == tmp_path / "tmp" / "installer-state.json"


@pytest.mark.parametrize("platform, maximum", [
    ("windows", 2**32 - 1), ("linux", 2**31 - 1), ("macos", 2**31 - 1),
])
def test_parent_pid_must_fit_platform_process_id(tmp_path, platform, maximum):
    argv = [
        "--install-dir", str(tmp_path / "app"), "--package", str(tmp_path / "pkg"),
        "--data-backup", str(tmp_path / "backup"), "--success-marker", str(tmp_path / "marker"),
        "--version", "1.1.0", "--token", "tok", "--platform", platform, "--cli", "--parent-pid",
    ]
    for valid in (0, maximum):
        assert updater_main.parse_options([*argv, str(valid)]).parent_pid == valid
    for invalid in (-1, maximum + 1, 2**100):
        with pytest.raises(ValueError, match="--parent-pid"):
            updater_main.parse_options([*argv, str(invalid)])
    assert updater_main.main([*argv, str(2**100)]) == ExitCode.USAGE
    assert not (tmp_path / "installer-state.json").exists()


@pytest.mark.parametrize("stream_name", ["stdout", "stderr"])
@pytest.mark.parametrize("already_configured", [False, True])
def test_cli_invalid_invocation_with_detached_stream(
    tmp_path, monkeypatch, stream_name, already_configured,
):
    args = ["--cli", "--status-file", str(tmp_path / "installer-state.json")]
    if already_configured:
        assert updater_main.main(args) == ExitCode.USAGE
    stream = io.TextIOWrapper(io.BytesIO())
    stream.detach()
    with monkeypatch.context() as patch:
        patch.setattr(sys, stream_name, stream)
        code = updater_main.main(args)
        assert getattr(sys, stream_name) is stream
        if stream_name == "stdout":
            assert updater_main.main([*args, "--help"]) == 0
            assert sys.stdout is stream
    assert code == ExitCode.USAGE
    log = (tmp_path / "installer-notoken.log").read_text(encoding="utf-8")
    assert "--install-dir" in log


def test_main_returns_usage_code_on_bad_arguments(tmp_path: Path):
    code = updater_main.main(["--status-file", str(tmp_path / "installer-state.json")])
    assert code == int(ExitCode.USAGE)


def test_main_help_exits_zero(capsys, tmp_path):
    status = tmp_path / "installer-state.json"
    assert updater_main.main(["--status-file", str(status), "--help"]) == 0
    assert "--install-dir" in capsys.readouterr().out


def test_main_reports_failure_with_nonzero_code(tmp_path: Path):
    """参数齐全但安装目录不存在 → 非 0 退出码 + 可读原因（需求 §45/§62）。"""
    package = tmp_path / "pkg.tar.gz"
    package.write_bytes(b"not a real package")
    status = tmp_path / "installer-state.json"
    code = updater_main.main([
        "--install-dir", str(tmp_path / "missing-install"),
        "--package", str(package),
        "--data-backup", str(tmp_path / "backup"),
        "--success-marker", str(tmp_path / "tmp" / "marker.json"),
        "--version", "1.1.0.alpha",
        "--token", "tok-cli-test",
        "--platform", "linux",
        "--cli",
        "--status-file", str(status),
    ])
    assert code != 0
    assert status.is_file(), "状态文件必须被写出来（§64）"
    # 日志文件名按契约：--status-file 同目录下的 installer-<token>.log
    assert (tmp_path / "installer-tok-cli-test.log").is_file()


@pytest.mark.parametrize("closed", [True, False])
def test_cli_temporarily_redirects_missing_streams(tmp_path: Path, monkeypatch, closed):
    stream = None
    if closed:
        stream = io.StringIO()
        stream.close()
    monkeypatch.setattr(sys, "stdout", stream)
    monkeypatch.setattr(sys, "stderr", stream)
    for name in ("first", "next"):
        status = tmp_path / name / "installer-state.json"
        argv = ["--status-file", str(status), "--token", "tok-log", "--cli"]
        assert updater_main.main([*argv, "--help"]) == 0
        assert sys.stdout is stream and sys.stderr is stream
        assert updater_main.main(argv) == ExitCode.USAGE
        assert sys.stdout is stream and sys.stderr is stream
    for name in ("first", "next"):
        log = (tmp_path / name / "installer-tok-log.log").read_text(encoding="utf-8")
        assert log.count("更新安装器（独立程序") == 1
        assert log.count("安装器日志") == 2
        assert "--platform" in log


@pytest.mark.parametrize("joined", [True, False])
def test_log_file_uses_safe_token_and_status_dir_for_either_argument_form(tmp_path, joined):
    status = tmp_path / "state" / "installer-state.json"
    token = "../../etc/passwd-1234567890"
    args = [f"--token={token}", f"--status-file={status}"] if joined else [
        "--token", token, "--status-file", str(status),
    ]
    marker = tmp_path / "other" / "marker"
    assert updater_main.main([*args, "--success-marker", str(marker), "--cli"]) == ExitCode.USAGE
    assert list(tmp_path.rglob("*.log")) == [status.parent / "installer-.._.._etc_passwd-1234567.log"]


def test_log_directory_and_token_follow_last_argument(tmp_path, monkeypatch):
    old = tmp_path / "old" / "installer-state.json"
    current = tmp_path / "current" / "installer-state.json"
    monkeypatch.setattr(ui, "run_with_ui", Mock(return_value=ExitCode.OK))
    args = [
        *_required_args(tmp_path), "--status-file", str(old), "--cli",
        "--token=second", f"--status-file={current}",
    ]
    assert updater_main.main(args) == ExitCode.OK
    assert list(tmp_path.rglob("*.log")) == [current.parent / "installer-second.log"]


def test_log_open_failure_with_missing_streams_preserves_exit_codes(tmp_path, monkeypatch):
    (tmp_path / "installer-notoken.log").mkdir()
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    args = ["--status-file", str(tmp_path / "installer-state.json"), "--cli"]
    assert updater_main.main([*args, "--help"]) == 0
    assert sys.stdout is None and sys.stderr is None
    assert updater_main.main(args) == ExitCode.USAGE
    assert sys.stdout is None and sys.stderr is None


@pytest.mark.parametrize("result", [ExitCode.OK, ExitCode.VALIDATION, KeyboardInterrupt(), SystemExit(37)])
def test_log_close_error_cannot_replace_result_or_interrupt(tmp_path, monkeypatch, result):
    # 使用真实临时文件，模拟文件系统把写入错误推迟到 close 才报告。
    log_path = tmp_path / "installer-tok.log"
    original_open = Path.open
    opened = []

    class FailingClose(io.TextIOWrapper):
        def close(self):
            super().close()
            raise OSError("关闭时的敏感内容")

    def open_log(path, mode="r", **kwargs):
        if path == log_path and mode == "a":
            stream = FailingClose(original_open(path, "ab"), encoding="utf-8", line_buffering=True)
            opened.append(stream)
            return stream
        return original_open(path, mode, **kwargs)

    def finish(*args, **kwargs):
        if isinstance(result, BaseException):
            raise result
        return result

    stderr = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stderr)
    monkeypatch.setattr(Path, "open", open_log)
    monkeypatch.setattr(ui, "run_with_ui", finish)
    argv = [*_required_args(tmp_path), "--cli"]
    if isinstance(result, BaseException):
        with pytest.raises(type(result)) as caught:
            updater_main.main(argv)
        assert caught.value is result
    else:
        assert updater_main.main(argv) == result
    assert len(opened) == 1 and opened[0].closed
    assert "安装器启动" in log_path.read_text(encoding="utf-8")
    assert "关闭时的敏感内容" not in stderr.getvalue()


def test_explicit_logging_can_be_reconfigured_and_survives_scoped_main(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    first, second, nested = (tmp_path / name for name in ("first", "second", "nested"))
    previous = logging.getLogger("mangaproof.updater")
    before = previous.level, previous.propagate, list(previous.handlers)
    try:
        path = updater_main.setup_logging(_required_args(first))
        assert path == first / "installer-tok.log"
        print("第一次")
        first_stream = sys.stdout
        path = updater_main.setup_logging(_required_args(second))
        assert path == second / "installer-tok.log"
        assert first_stream.closed
        redirected = sys.stdout
        assert updater_main.main([*_required_args(nested), "--help"]) == 0
        assert sys.stdout is redirected and sys.stderr is redirected
        logging.getLogger("mangaproof.updater.ui").info("第二次")
    finally:
        updater_main.close_diagnostics()
    assert sys.stdout is None and sys.stderr is None
    assert redirected.closed
    assert (previous.level, previous.propagate, previous.handlers) == before
    a, b, c = ((p / "installer-tok.log").read_text(encoding="utf-8")
               for p in (first, second, nested))
    assert "第一次" in a and "第一次" not in b + c
    assert b.count("第二次") == 1 and "第二次" not in a + c
    assert "--install-dir" in c and "--install-dir" not in a + b
    assert str(nested) not in a + b


def test_explicit_exception_hooks_record_crashes_and_restore_host(tmp_path, monkeypatch):
    original = Mock()
    monkeypatch.setattr(sys, "excepthook", original)
    previous_thread = threading.excepthook
    try:
        path = updater_main.setup_logging(_required_args(tmp_path))
        updater_main.install_excepthooks()
        updater_main.install_excepthooks()
        sys.excepthook(RuntimeError, RuntimeError("主线程出错"), None)
        error = ValueError("后台出错")
        threading.excepthook(threading.ExceptHookArgs(
            (type(error), error, None, threading.current_thread())
        ))
        stop = KeyboardInterrupt()
        sys.excepthook(KeyboardInterrupt, stop, None)
        original.assert_called_once_with(KeyboardInterrupt, stop, None)
    finally:
        updater_main.close_diagnostics()
    assert sys.excepthook is original and threading.excepthook is previous_thread
    log = path.read_text(encoding="utf-8")
    assert log.count("主线程出错") == 1 and log.count("后台出错") == 1
    assert not (tmp_path / state.STATE_FILE_NAME).exists()


def test_cli_restores_host_logging_and_exception_hooks_on_every_exit(tmp_path, monkeypatch):
    root = logging.getLogger()
    installer = logging.getLogger("mangaproof.updater")
    previous = (installer.level, installer.propagate, list(installer.handlers))
    host_output = tmp_path / "host.log"
    handler = logging.FileHandler(host_output, mode="w", encoding="utf-8")
    root.addHandler(handler)
    monkeypatch.setattr(sys, "excepthook", Mock())
    monkeypatch.setattr(threading, "excepthook", Mock())
    hooks = (sys.excepthook, threading.excepthook)
    root_config = root.level, list(root.handlers)
    observed = []

    def success(*args, **kwargs):
        observed.append((sys.excepthook, threading.excepthook))
        return ExitCode.OK

    monkeypatch.setattr(ui, "run_with_ui", success)
    try:
        args = [*_required_args(tmp_path), "--cli"]
        for extra, expected in ((["--help"], 0), (["--bad-flag"], 2), ([], 0)):
            assert updater_main.main([*args, *extra]) == expected
            assert (sys.excepthook, threading.excepthook) == hooks
            assert (root.level, root.handlers) == root_config
            assert (installer.level, installer.propagate, installer.handlers) == previous
            root.warning("host message")
    finally:
        root.removeHandler(handler)
        handler.close()
    assert observed == [hooks]
    assert host_output.read_text(encoding="utf-8").splitlines() == ["host message"] * 3
    assert "host message" not in (tmp_path / "installer-tok.log").read_text(encoding="utf-8")


def test_cli_closes_only_its_own_stream_after_interrupt(tmp_path, monkeypatch):
    host = io.StringIO()
    captured = []

    def stop(*args, **kwargs):
        captured.append(sys.stderr)
        sys.stdout = host
        raise KeyboardInterrupt

    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    monkeypatch.setattr(ui, "run_with_ui", stop)
    with pytest.raises(KeyboardInterrupt):
        updater_main.main([*_required_args(tmp_path), "--cli"])
    assert sys.stderr is None
    assert sys.stdout is host and not host.closed
    assert captured[0].closed
    assert not (tmp_path / state.STATE_FILE_NAME).exists()


@pytest.mark.parametrize("storage", ["ok", "denied", "unreadable"])
def test_main_reports_crash_even_if_state_is_unavailable(tmp_path, monkeypatch, capsys, storage):
    status = tmp_path / "installer-state.json"

    def crashed(*args, **kwargs):
        raise RuntimeError("原始故障")

    def denied(*args):
        raise PermissionError("秘密内容")

    if storage == "denied":
        monkeypatch.setattr(state, "atomic_write_json", denied)
    elif storage == "unreadable":
        monkeypatch.setattr(state, "read_json", Mock(side_effect=RecursionError("秘密内容")))
    monkeypatch.setattr(ui, "run_with_ui", crashed)
    code = updater_main.main([*_required_args(tmp_path), "--cli", "--status-file", str(status)])
    log = (tmp_path / "installer-tok.log").read_text(encoding="utf-8")
    assert code == ExitCode.INTERNAL and "原始故障" in log
    assert "秘密内容" not in log + capsys.readouterr().err
    if storage == "ok":
        payload = state.read_json(status)
        assert payload["phase"] == "FAILED" and payload["crashed"] is True
        assert "原始故障" in payload["error"]
    elif storage == "denied":
        assert not status.exists() and "PermissionError" in log
    else:
        assert "RecursionError" in log


@pytest.mark.parametrize("prior", [
    {"phase": "SUCCESS", "token": "previous", "message": "上次更新已完成"},
    {"phase": "FAILED", "token": "tok", "error": {"cdk": "秘密内容"}},
])
def test_crash_preserves_unrelated_or_sensitive_state(tmp_path, monkeypatch, capsys, prior):
    status = tmp_path / state.STATE_FILE_NAME
    state.atomic_write_json(status, prior)
    monkeypatch.setattr(ui, "run_with_ui", Mock(side_effect=RuntimeError("原始故障")))
    assert updater_main.main([*_required_args(tmp_path), "--cli"]) == ExitCode.INTERNAL
    assert state.read_json(status) == prior
    log = (tmp_path / "installer-tok.log").read_text(encoding="utf-8")
    diagnostics = log + capsys.readouterr().err
    assert "原始故障" in diagnostics
    assert "上次更新已完成" not in diagnostics and "秘密内容" not in diagnostics


def test_invalid_path_keeps_usage_code_with_closed_error_stream(tmp_path, monkeypatch):
    stream = io.StringIO()
    stream.close()
    monkeypatch.setattr(sys, "stderr", stream)
    code = updater_main.main([
        "--install-dir", "relative", "--package", str(tmp_path / "pkg"),
        "--data-backup", str(tmp_path / "backup"), "--success-marker", str(tmp_path / "marker"),
        "--version", "1.1.0", "--token", "tok", "--platform", "linux", "--cli",
    ])
    assert code == ExitCode.USAGE
    assert sys.stderr is stream
    assert "绝对路径" in (tmp_path / "installer-tok.log").read_text(encoding="utf-8")


def test_rerun_argv_and_elevated_argv(tmp_path: Path):
    from updater.installer import InstallerOptions, build_elevated_argv

    options = InstallerOptions(
        install_dir=tmp_path / "MangaProof",
        package=tmp_path / "pkg.tar.gz",
        data_backup=tmp_path / "backup",
        success_marker=tmp_path / "marker.json",
        version="1.1.0.alpha",
        token="tok",
        platform="linux",
        rerun_argv=("/path/to/installer", "--install-dir", "/x", "--cli"),
    )
    argv = build_elevated_argv(options)
    assert argv == ["/path/to/installer", "--install-dir", "/x", "--cli"]
    assert argv.count("--cli") == 1


def test_state_file_path_follows_the_main_program_contract(tmp_path: Path):
    """状态文件固定叫 installer-state.json，且与 --status-file 同目录。"""
    from updater import state as st
    from updater.installer import InstallerOptions, resolve_state_path

    marker = tmp_path / "tmp" / "marker.json"
    canonical = tmp_path / "state" / st.STATE_FILE_NAME

    # ① 主程序按约定传 installer-state.json → 原样使用
    assert resolve_state_path(canonical, marker) == canonical
    # ② 传了别的名字且文件已存在 → 尊重现状（主程序确实在用它）
    other = tmp_path / "state" / "installer-status.json"
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_text("{}", encoding="utf-8")
    assert resolve_state_path(other, marker) == other
    # ③ 传了别的名字但不存在 → 用同目录下的约定文件名，不另造新名字
    assert resolve_state_path(tmp_path / "state" / "whatever.json", marker) == canonical
    # ④ 完全没传 → 与 success-marker 同目录
    assert resolve_state_path(None, marker) == marker.parent / st.STATE_FILE_NAME

    options = InstallerOptions(
        install_dir=tmp_path / "MangaProof", package=tmp_path / "pkg.tar.gz",
        data_backup=tmp_path / "backup", success_marker=marker,
        version="1.1.0.alpha", token="t", platform="linux", status_file=canonical,
    )
    assert options.state_path == canonical


def test_privilege_run_direct_is_plain_subprocess():
    """不需要提权时直接普通执行（需求 §42 的第一条分支）。"""
    from updater import privilege

    class FakeResult:
        returncode = 0
        stdout = ""
        stderr = ""

    calls = []

    def runner(argv, *, env=None):
        calls.append((list(argv), dict(env or {})))
        return FakeResult()

    assert privilege.run_direct(["true"], runner=runner, env={"_PYI_X": "1", "PATH": "/usr/bin"}) == 0
    argv, env = calls[0]
    assert argv == ["true"]
    assert "_PYI_X" not in env and env["PYINSTALLER_RESET_ENVIRONMENT"] == "1"

    class Fail(FakeResult):
        returncode = 3

    with pytest.raises(privilege.PrivilegeError):
        privilege.run_direct(["false"], runner=lambda *a, **k: Fail(), env={})


# -- 主程序 spec：平台模块必须进包 -------------------------------------------


def test_platform_module_names_cover_every_branch():
    """``PLATFORM_MODULES`` 必须与 ``current()`` 可能导入的分支一一对应。

    少一个名字 = 那个平台的更新功能会在"点安装"时才炸（见下面 spec 断言）。
    """
    from mangaproof.update import detector, platform as platform_pkg

    assert set(PLATFORM_MODULES) == {target.os_key for target in detector.TARGETS.values()}
    pkg_dir = Path(platform_pkg.__file__).parent
    for name in PLATFORM_MODULES:
        assert (pkg_dir / f"{name}.py").is_file(), f"{name}.py 不存在"
    # 当前平台的分支必须在名单里（否则本机打包就会漏）
    assert platform_pkg.current_name() in PLATFORM_MODULES
    # 模块名不要带包前缀（spec 里会拼），否则拼出来是错的
    assert all("." not in name for name in PLATFORM_MODULES)


@pytest.mark.parametrize("spec_path", MAIN_SPECS, ids=lambda p: p.name)
def test_main_specs_declare_platform_modules_as_hiddenimports(spec_path, tmp_path, monkeypatch):
    installer = tmp_path / "MangaProof-update-installer"
    installer.touch()
    monkeypatch.setenv("MANGAPROOF_INSTALLER", str(installer))
    analysis = _read_spec(spec_path)["Analysis"].call_args
    assert analysis.args[0] == [str(ROOT / "main.py")]
    hidden = set(analysis.kwargs["hiddenimports"])
    assert {name for name in hidden if name.startswith("mangaproof.update.platform.")} == {
        f"mangaproof.update.platform.{name}" for name in PLATFORM_MODULES
    }
    assert "psd_tools" in hidden
    assert SHARED_MODULES <= hidden
    assert not {"PySide6", "mangaproof", "mangaproof_shared"} & set(analysis.kwargs["excludes"])


def test_pyinstaller_can_resolve_platform_and_shared_modules():
    """用 PyInstaller 自身的 import hook 验证模块均可找到。"""
    pytest.importorskip("PyInstaller")
    from PyInstaller.depend.analysis import initialize_modgraph

    graph = initialize_modgraph()
    graph.path.extend(str(p) for p in (ROOT, *sys.path) if p)
    platforms = {f"mangaproof.update.platform.{name}" for name in PLATFORM_MODULES}
    for full in sorted(platforms | SHARED_MODULES):
        nodes = graph.import_hook(full)     # 找不到会抛 ImportError
        assert nodes and nodes[0].identifier == full


@pytest.mark.parametrize(
    "system, expected",
    [("win32", "windows"), ("linux", "linux"), ("darwin", "macos")],
)
def test_prepare_invocation_passes_sha256_to_the_installer(
    tmp_path: Path, separate_update_caches, system, expected, monkeypatch,
):
    """主程序必须把 SHA-256 传下去（需求 §53），不能留空让安装器跳过复核。

    空 --sha256 时安装器只能打"未提供 --sha256，本次不做哈希校验"——
    而三个渠道其实都能给出文件名与哈希，缺的只是把它一路递过去。
    """
    from mangaproof.config.paths import PathContext, use_paths
    from mangaproof.update import installer as installer_mod
    from mangaproof.utils.platform import PlatformFacts, use_platform

    windows, xdg = separate_update_caches
    root = windows if expected == "windows" else xdg
    install = tmp_path / ("MangaProof.app" if expected == "macos" else "MangaProof")
    app = install / "Contents" / "MacOS" if expected == "macos" else install
    suffix = ".exe" if expected == "windows" else ""
    exe = app / f"MangaProof-update-installer{suffix}"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"fake installer")
    package_dir = root / "MangaProof-update-package"
    package_dir.mkdir()
    package = package_dir / ("package.tar.gz" if expected == "linux" else "package.zip")
    package.write_bytes(b"pkg")

    digest = "a" * 64
    paths = PathContext(app, app / f"MangaProof{suffix}")
    with use_platform(PlatformFacts(system, "amd64", frozen=True)), use_paths(paths):
        assert installer_mod.find_installer() == exe
        invocation = installer_mod.prepare_invocation(
            package=package, version="1.1.5.alpha", sha256=digest, parent_pid=4321
        )
        # 没有哈希时也要给出空串，不能省掉参数。
        invocation2 = installer_mod.prepare_invocation(
            package=package, version="1.1.5.alpha", sha256=None
        )
    options = updater_main.parse_options(invocation.args)
    assert options.platform == expected
    assert options.install_dir == install
    assert options.package == package
    assert options.sha256 == digest
    assert options.parent_pid == 4321
    assert invocation.exe == root / "MangaProof-update-installer" / exe.name
    assert invocation.exe.read_bytes() == b"fake installer"
    assert options.data_backup == package_dir / "MangaProof-update-data"
    assert options.success_marker == package_dir / "success.marker"
    assert options.state_path == package_dir / "installer-state.json"
    assert invocation2.args[invocation2.args.index("--sha256") + 1] == ""
    assert not any((xdg if root == windows else windows).iterdir())

    # 启动与准备分开调用，离开构造时的上下文也应使用同一平台。
    popen = Mock(return_value=Mock(pid=1234))
    monkeypatch.setattr(subprocess, "Popen", popen)
    with use_platform(PlatformFacts("android", "aarch64")):
        assert installer_mod.launch(invocation) == 1234
    assert popen.call_args.args == ([str(invocation.exe), *invocation.args],)
    if expected == "windows":
        assert Path(popen.call_args.kwargs["cwd"]) == windows


def test_android_never_prepares_a_desktop_installer(tmp_path, isolated_update_cache):
    from mangaproof.config.paths import PathContext, use_paths
    from mangaproof.update import installer
    from mangaproof.update.errors import InstallerError
    from mangaproof.utils.platform import PlatformFacts, use_platform

    app = tmp_path / "android"
    app.mkdir()
    (app / "MangaProof-update-installer").touch()
    facts = PlatformFacts("linux", "aarch64", qt_os_type="Android")
    with use_platform(facts), use_paths(PathContext(app, app / "python")):
        with pytest.raises(InstallerError, match="Android"):
            installer.prepare_invocation(package=tmp_path / "update.apk", version="1.1.5")
    assert not any(isolated_update_cache.iterdir())


# --------------------------------------------------------------------------- #
# §83：直接启动防护（弹窗 + 优雅退出；**不做**运行目录自检）
# --------------------------------------------------------------------------- #


class _NoticeSpy:
    """替身：记录提示调用，绝不真的弹窗（CI 无图形会话，也不该被挡住）。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, bool]] = []

    def __call__(self, detail: str = "", *, gui: bool = True) -> bool:
        self.calls.append((detail, gui))
        return True

    @property
    def called(self) -> bool:
        return bool(self.calls)

    @property
    def detail(self) -> str:
        return self.calls[-1][0] if self.calls else ""


@pytest.fixture
def packaged_notice(monkeypatch, isolated_update_cache) -> _NoticeSpy:
    """模拟 PyInstaller 的公开运行环境，沿用安装器的真实目录选择规则。"""
    (isolated_update_cache / "MangaProof-update-installer").mkdir()
    spy = _NoticeSpy()
    monkeypatch.setattr(ui, "show_launch_notice", spy)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    return spy


def test_frozen_direct_launch_shows_notice_and_exits_usage(packaged_notice):
    """打包后的安装器被直接双击（零参数）→ 必须弹提示 + 退出码 2（§83）。"""
    assert updater_main.main([]) == int(ExitCode.USAGE)
    assert packaged_notice.calls == [(packaged_notice.detail, True)]
    assert "--install-dir" in packaged_notice.detail and "--platform" in packaged_notice.detail


def test_frozen_partial_arguments_also_show_the_notice(tmp_path: Path, packaged_notice):
    """只给了一部分参数（或缺必填项）同样算直接启动 → 提示里列出缺的参数。"""
    code = updater_main.main(["--install-dir", str(tmp_path)])

    assert code == int(ExitCode.USAGE)
    assert "--install-dir" not in packaged_notice.detail, "已给的参数不该出现在缺失清单里"
    assert "--package" in packaged_notice.detail


def test_source_run_never_shows_the_notice(tmp_path: Path, monkeypatch):
    """源码运行（非打包）保持命令行行为：usage 文本 + 退出码 2，不弹窗（§83）。"""
    spy = _NoticeSpy()
    monkeypatch.setattr(ui, "show_launch_notice", spy)
    monkeypatch.delattr(sys, "frozen", raising=False)

    code = updater_main.main(["--status-file", str(tmp_path / "installer-state.json")])

    assert code == int(ExitCode.USAGE)
    assert not spy.called, "源码运行时弹窗会挡住开发、排障与单测"


def test_allow_direct_launch_suppresses_the_notice(packaged_notice):
    """``--allow-direct-launch``（调试）不弹窗，退出码仍是用法错误（§45/§83）。"""
    code = updater_main.main([updater_main.ALLOW_DIRECT_FLAG])

    assert code == int(ExitCode.USAGE)
    assert not packaged_notice.called


def test_cli_direct_launch_degrades_to_the_command_line(packaged_notice):
    """``--cli`` 是显式"不要 GUI"：提示降级为 stderr，不许弹窗（§83）。"""
    assert updater_main.main(["--cli"]) == int(ExitCode.USAGE)
    assert packaged_notice.calls == [(packaged_notice.detail, False)]


def test_help_never_shows_the_notice(packaged_notice, capsys):
    assert updater_main.main(["--help"]) == 0
    assert not packaged_notice.called
    assert "--install-dir" in capsys.readouterr().out


def test_frozen_run_outside_the_installer_temp_dir_is_not_refused(tmp_path: Path, packaged_notice):
    """**不做**运行目录（来源）自检：参数合法就照常进入安装器流程（§83）。

    这条同时是回归护栏：若以后有人加上"必须在 MangaProof-update-installer 目录里"
    的检查，这里会立刻失败（那会挡住单测、开发与排障）。
    """
    package = tmp_path / "pkg.tar.gz"
    package.write_bytes(b"not a real package")

    code = updater_main.main([
        "--install-dir", str(tmp_path / "missing-install"),
        "--package", str(package),
        "--data-backup", str(tmp_path / "backup"),
        "--success-marker", str(tmp_path / "tmp" / "marker.json"),
        "--version", "1.1.0.alpha",
        "--token", "tok-direct-launch",
        "--platform", "linux",
        "--cli",
        "--status-file", str(tmp_path / "installer-state.json"),
    ])

    assert code == int(ExitCode.VALIDATION), "参数合法 → 该进状态机（安装目录不存在 → 10）"
    assert not packaged_notice.called, "不得因为运行目录不是临时目录就拒绝执行"


@pytest.mark.parametrize("prepared", [True, False])
def test_standalone_cli_writes_log_without_creating_installer_dir(tmp_path: Path, prepared):
    """只提供安装器与共享包。日志优先用已有安装器目录，否则回退系统临时目录。"""
    for package in ("updater", "mangaproof_shared"):
        shutil.copytree(ROOT / package, tmp_path / package, ignore=shutil.ignore_patterns("__pycache__"))
    installer_dir = tmp_path / "MangaProof-update-installer"
    if prepared:
        installer_dir.mkdir()
    env = dict(os.environ, XDG_CACHE_HOME=str(tmp_path), TEMP=str(tmp_path),
               TMP=str(tmp_path), TMPDIR=str(tmp_path))
    result = subprocess.run(
        [sys.executable, "-I", "-X", "utf8", "-S", str(tmp_path / "updater" / "main.py"), "--help"],
        cwd=tmp_path, env=env, stdout=subprocess.PIPE, encoding="utf-8", timeout=10, check=True,
    )
    assert "--install-dir" in result.stdout
    assert "更新安装器" in result.stdout
    assert installer_dir.exists() == prepared
    assert ((installer_dir if prepared else tmp_path) / "installer-notoken.log").is_file()


def test_standalone_thread_failure_is_recorded_with_windowed_streams(tmp_path):
    """独立脚本模式由解释器实际分发未捕获的线程异常，替换 UI 以免执行安装。"""
    script = textwrap.dedent("""
        import runpy, sys, threading
        sys.path.insert(0, sys.argv.pop(1))
        from updater import ui

        def crash():
            raise RuntimeError("后台故障")

        def run(*args, **kwargs):
            worker = threading.Thread(target=crash, name="test-worker")
            worker.start()
            worker.join()
            return 90

        ui.run_with_ui = run
        original = threading.excepthook
        sys.stdout = sys.stderr = None
        try:
            runpy.run_module("updater.main", run_name="__main__")
        except SystemExit as exc:
            assert exc.code == 90
        else:
            raise AssertionError("脚本未返回退出码")
        assert sys.stdout is None and sys.stderr is None
        assert threading.excepthook is original
    """)
    subprocess.run(
        [sys.executable, "-I", "-X", "utf8", "-S", "-c", script, str(ROOT),
         *_required_args(tmp_path), "--cli"],
        cwd=tmp_path, check=True, timeout=10,
    )
    payload = state.read_json(tmp_path / state.STATE_FILE_NAME)
    assert payload["crashed"] is True and payload["phase"] == "FAILED"
    assert payload["token"] == "tok" and "后台故障" in payload["error"]
    log = (tmp_path / "installer-tok.log").read_text(encoding="utf-8")
    assert "test-worker" in log and "RuntimeError: 后台故障" in log


def test_allow_direct_launch_is_recorded_in_the_log(tmp_path: Path, packaged_notice):
    """调试参数必须留痕（§83），日志文件里要能查到放宽检查的记录。"""
    package = tmp_path / "pkg.tar.gz"
    package.write_bytes(b"nope")

    code = updater_main.main([
        "--install-dir", str(tmp_path / "missing-install"),
        "--package", str(package),
        "--data-backup", str(tmp_path / "backup"),
        "--success-marker", str(tmp_path / "tmp" / "marker.json"),
        "--version", "1.1.0.alpha",
        "--token", "tok-audit",
        "--platform", "linux",
        "--cli",
        "--status-file", str(tmp_path / "installer-state.json"),
        updater_main.ALLOW_DIRECT_FLAG,
    ])

    assert code == int(ExitCode.VALIDATION)
    assert not packaged_notice.called
    log_text = (tmp_path / "installer-tok-audit.log").read_text(encoding="utf-8")
    assert updater_main.ALLOW_DIRECT_FLAG in log_text
    assert "已放宽" in log_text


def test_installer_spec_bundles_the_builtin_font():
    """安装器必须随包 MiSans（调研报告 §11.2：与主程序同一份字体）。

    少了这条 datas，安装器在没装 MiSans 的机器上就会用系统字体（Linux 极简环境
    甚至可能出现吐司块），而"和主程序一样"这条规格是静默失效的。
    """
    font = ROOT / "font" / "MiSans-Medium.ttf"
    assert font.is_file()
    assert (str(font), "font") in _read_spec(SPEC)["Analysis"].call_args.kwargs["datas"]
