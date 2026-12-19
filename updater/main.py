# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""安装器 CLI 入口（需求 §43/§45/§46/§83）。

职责很窄：解析参数 → 规范化绝对路径 → 交给 :class:`updater.installer.Installer`
→ 返回退出码。**不依赖 ``cwd`` 推断任何路径**（§45 明令禁止）。

在最早期就要解决两件 PyInstaller windowed onefile 的坑：

1. ``console=False`` 构建时 ``sys.stdout`` / ``sys.stderr`` 可能是 ``None``，
   任何 ``print`` 都会 ``AttributeError``。因此先手工扫描 argv 拿到
   ``--status-file``（或 ``--success-marker``）的目录，把日志文件
   ``installer-<token>.log`` 建好，必要时**把 stdout/stderr 重定向到它**；
2. 主线程异常在入口记录。独立进程运行期间另捕获后台线程异常，按本次
   参数写入状态文件（§64）。嵌入调用沿用宿主的异常钩子。

直接双击的防护见 §83：打包后的安装器缺参启动时**必须弹提示框并优雅退出**，
而不是像以前那样只写一行日志、退出码 2、用户什么都看不到。

命令行（与主程序侧的跨进程契约一致）::

    MangaProof-update-installer --install-dir <绝对路径> --package <绝对路径>
        --data-backup <绝对路径> --success-marker <绝对路径>
        --version <版本号> --sha256 <hex|""> --parent-pid <pid>
        --token <一次性 token> --platform windows|linux|macos
        [--cli] [--status-file <路径>] [--allow-direct-launch]

退出码见 :class:`updater.installer.ExitCode`：0 成功，其余非 0 且必已完成回滚。
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import tempfile
import threading
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from typing import Iterator, Sequence, TextIO

# 允许 `python updater/main.py` 直接运行（PyInstaller spec 的入口就是本文件）
if __package__ in (None, ""):  # pragma: no cover - 只在直接执行时进入
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mangaproof_shared import platform_dirs  # noqa: E402
from updater import INSTALLER_NAME, privilege, ui  # noqa: E402
from updater import state as state_mod  # noqa: E402
from updater.installer import (  # noqa: E402
    ExitCode,
    Installer,
    InstallerOptions,
    Runtime,
    rerun_argv_from_process,
    safe_token,
)
from updater.processes import max_process_id  # noqa: E402

log = logging.getLogger("mangaproof.updater.main")

PROGRAM = INSTALLER_NAME
LOG_PREFIX = "installer-"

#: 调试逃生参数（§83）：跳过"只能由主程序调用"的提示与检查
ALLOW_DIRECT_FLAG = "--allow-direct-launch"

#: 必填参数（§45 的接口契约；用于生成"缺少启动参数：…"诊断行）
REQUIRED_FLAGS: tuple[str, ...] = (
    "--install-dir",
    "--package",
    "--data-backup",
    "--success-marker",
    "--version",
    "--token",
    "--platform",
)

# --------------------------------------------------------------------------- #
# 参数
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    """§45 的参数集合（必填项按接口契约；可选参数给出安全默认）。"""
    parser = argparse.ArgumentParser(
        prog=PROGRAM,
        description="MangaProof 更新安装器（独立程序，不依赖主程序运行环境）",
    )
    parser.add_argument("--install-dir", required=True,
                        help="安装目录（Windows/Linux：含主程序可执行文件的目录；macOS：MangaProof.app）")
    parser.add_argument("--package", required=True, help="已下载并校验过的更新包（绝对路径）")
    parser.add_argument("--data-backup", required=True, help="用户数据备份目录（绝对路径）")
    parser.add_argument("--success-marker", required=True,
                        help="成功标记文件路径（在更新临时目录里，需求 §58）")
    parser.add_argument("--version", required=True, help="目标版本号")
    parser.add_argument("--token", required=True, help="一次性 token（写入 marker 校验用，需求 §59/§61）")
    parser.add_argument("--platform", required=True, choices=["windows", "linux", "macos"],
                        help="目标平台")
    parser.add_argument("--sha256", default="", help="更新包期望 SHA-256（可为空字符串）")
    parser.add_argument("--parent-pid", type=int, default=0, help="主程序 pid（等待其退出，§46）")
    parser.add_argument("--cli", action="store_true", help="无 GUI 模式（无 tkinter/无图形会话）")
    parser.add_argument("--status-file", default=None,
                        help=f"安装器状态文件（建议持久目录下的 {state_mod.STATE_FILE_NAME}）")
    parser.add_argument(ALLOW_DIRECT_FLAG, action="store_true",
                        help="调试用：允许直接启动（跳过「只能由主程序调用」的提示与检查，需求 §83）")
    return parser


def normalize_path(value: str) -> Path:
    """把参数规范成绝对路径（``~`` 展开 + 去冗余），不解析软链接（§45）。"""
    text = str(value).strip()
    if not text:
        raise ValueError("路径为空")
    path = Path(os.path.expandvars(os.path.expanduser(text)))
    if not path.is_absolute():
        raise ValueError(f"必须是绝对路径（不得依赖 cwd）：{value!r}")
    return Path(os.path.normpath(str(path)))


def parse_options(argv: Sequence[str], parser: argparse.ArgumentParser | None = None) -> InstallerOptions:
    """解析并校验参数，路径或父进程号不合法时抛 :class:`ValueError`。"""
    parser = parser or build_parser()
    ns = parser.parse_args(list(argv))
    # 0 保留为未提供父进程。拒绝可能被底层 API 截断成另一个 PID 的参数。
    maximum = max_process_id(windows=ns.platform == "windows")
    if not 0 <= ns.parent_pid <= maximum:
        raise ValueError(f"--parent-pid 必须在 0 到 {maximum} 之间")
    return InstallerOptions(
        install_dir=normalize_path(ns.install_dir),
        package=normalize_path(ns.package),
        data_backup=normalize_path(ns.data_backup),
        success_marker=normalize_path(ns.success_marker),
        version=str(ns.version).strip(),
        token=str(ns.token),
        platform=str(ns.platform),
        sha256=str(ns.sha256 or "").strip(),
        parent_pid=ns.parent_pid,
        status_file=normalize_path(ns.status_file) if ns.status_file else None,
        cli=bool(ns.cli),
        allow_direct_launch=bool(ns.allow_direct_launch),
        rerun_argv=rerun_argv_from_process(),
    )


# --------------------------------------------------------------------------- #
# 日志（必须在最早期可用）
# --------------------------------------------------------------------------- #


def _scan_value(argv: Sequence[str], flag: str) -> str | None:
    """不用 argparse 手工扫 ``--flag value`` / ``--flag=value``（解析失败也要能建日志）。"""
    prefix = flag + "="
    # 与 argparse 一致，重复传参时最后一次生效。
    for index in reversed(range(len(argv))):
        arg = argv[index]
        if arg == flag and index + 1 < len(argv):
            return argv[index + 1]
        if arg.startswith(prefix):
            return arg[len(prefix):]
    return None


def _flag_present(argv: Sequence[str], flag: str) -> bool:
    """命令行里是否出现了 ``--flag`` / ``--flag=…``（argparse 之前的粗判）。"""
    prefix = flag + "="
    return any(arg == flag or arg.startswith(prefix) for arg in argv)


def _direct_launch_log_dir() -> Path | None:
    """主程序准备的安装器临时目录（存在才用）。

    直接双击时没有 ``--status-file`` / ``--success-marker`` 可用，日志原本落在
    系统临时根目录（永远是残渣）。放进安装器临时目录后，§82「清理升级缓存」
    能一起清掉。**不存在就不创建**：不能让一次误双击凭空造出目录。
    """
    try:
        candidate = platform_dirs.installer_dir(create=False)
    except (OSError, RuntimeError) as exc:  # 临时根目录或用户目录无法解析
        log.debug("无法解析安装器临时目录：%s", exc)
        return None
    return candidate if candidate.is_dir() else None


def _log_directory(argv: Sequence[str]) -> Path:
    status = _scan_value(argv, "--status-file")
    marker = _scan_value(argv, "--success-marker")
    for value in (status, marker):
        if value:
            try:
                parent = normalize_path(value).parent
            except ValueError:
                continue
            if parent.is_dir():
                return parent
            try:
                parent.mkdir(parents=True, exist_ok=True)
                return parent
            except OSError:
                continue
    fallback = _direct_launch_log_dir()
    if fallback is not None:
        return fallback
    return Path(tempfile.gettempdir())


def _needs_redirect(stream) -> bool:
    if stream is None:
        return True
    try:
        return bool(getattr(stream, "closed", False))
    except (ValueError, OSError, RuntimeError):
        # TextIOWrapper.detach() 后，连读取 closed 也会失败。
        return True


@contextmanager
def _temporary_attribute(owner, name: str, value) -> Iterator[None]:
    """仅恢复自己接管的标准流或钩子，保留宿主在运行期间的新设置。"""
    original = getattr(owner, name)
    setattr(owner, name, value)
    try:
        yield
    finally:
        if getattr(owner, name) is value:
            setattr(owner, name, original)


def _close_output(stream: TextIO) -> None:
    """延迟到关闭才上报的写入失败不能覆盖安装结果或中断。"""
    try:
        stream.close()
    except OSError as exc:
        ui.write_stderr(f"关闭安装器日志失败（{type(exc).__name__}）")


class _InstallerOutput(logging.StreamHandler):
    """识别安装器自己的输出，方便嵌套调用时暂时分离外层输出。"""

    def __init__(self, stream: TextIO, redirected: TextIO | None):
        super().__init__(stream)
        self.redirected = redirected


@contextmanager
def _use_logging(argv: Sequence[str]) -> Iterator[Path | None]:
    """按调用管理日志文件和输出，连同用法错误、中断等提前返回路径一起清理。"""
    token = safe_token(_scan_value(argv, "--token"))
    with ExitStack() as stack:
        try:
            target = _log_directory(argv) / f"{LOG_PREFIX}{token}.log"
            stream = target.open("a", encoding="utf-8", errors="replace", buffering=1)
            stack.callback(_close_output, stream)
        except (OSError, ValueError):
            target = stream = None

        # 显式调用 setup_logging 后仍可嵌入 main，临时分离之前的输出。
        logger = logging.getLogger("mangaproof.updater")
        outer = [h for h in logger.handlers if isinstance(h, _InstallerOutput)]
        for handler in outer:
            logger.removeHandler(handler)
            stack.callback(logger.addHandler, handler)

        # argparse 在参数校验之前就可能输出帮助或错误。
        missing = [
            name for name in ("stdout", "stderr")
            if _needs_redirect(getattr(sys, name))
            or any(getattr(sys, name) is h.redirected for h in outer)
        ]
        sink = None
        if missing:
            sink = stream
            if sink is None:
                sink = open(os.devnull, "w", encoding="utf-8")
                stack.callback(_close_output, sink)
            for name in missing:
                stack.enter_context(_temporary_attribute(sys, name, sink))

        # 所有安装器模块都在该命名空间下。不要重配根 logger 或关闭宿主的 handler。
        stack.callback(logger.setLevel, logger.level)
        stack.callback(setattr, logger, "propagate", logger.propagate)
        logger.setLevel(logging.INFO)
        logger.propagate = False
        formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
        outputs = [sys.stderr]
        if stream is not None and sys.stderr is not stream:
            outputs.append(stream)
        for output in outputs:
            handler = _InstallerOutput(output, sink)
            stack.callback(handler.close)
            handler.setFormatter(formatter)
            logger.addHandler(handler)
            stack.callback(logger.removeHandler, handler)
        if target is not None:
            log.info("安装器日志：%s", target)
        yield target


def _record_crash(status: Path, token: str, error: BaseException) -> None:
    """把未捕获异常写进状态文件（§64：异常中断后要能判断更新未完成）。"""
    try:
        payload = state_mod.read_json(status) or {}
        if payload.get("token", token) != token:
            # 尚未进入本次安装流程时，文件可能是上次清理/恢复仍需使用的记录。
            log.warning("保留其他更新的状态文件：%s", status)
            return
        state_mod.assert_no_secrets(payload)
        message = f"{type(error).__name__}: {error}"
        payload.update({"token": token, "phase": "FAILED", "error": message, "crashed": True})
        payload.pop("history", None)
        state_mod.atomic_write_json(status, payload)
    except Exception as exc:
        # 异常钩子的最后一道防线。保留原始故障，避免把状态内容或敏感字段写入日志。
        log.error("记录异常状态失败：%s（%s）", status, type(exc).__name__)


@contextmanager
def _thread_errors(status: Path | None = None, token: str = "") -> Iterator[None]:
    """只有独立运行且已验证参数时，才把未捕获的线程异常写入状态。"""
    previous = threading.excepthook

    def report(args: threading.ExceptHookArgs) -> None:
        if issubclass(args.exc_type, (KeyboardInterrupt, SystemExit)):
            previous(args)
            return
        log.error("后台线程未捕获异常（%s）", args.thread.name if args.thread else "?",
                  exc_info=(args.exc_type, args.exc_value, args.exc_traceback))
        if status is not None:
            _record_crash(status, token, args.exc_value)

    with _temporary_attribute(threading, "excepthook", report):
        yield


# 仅显式兼容入口持有长期资源。main 不读取或修改这两组清理操作。
_explicit_logging = ExitStack()
_explicit_hooks = ExitStack()


def setup_logging(argv: Sequence[str]) -> Path | None:
    """显式配置安装器日志与缺失的标准流，返回日志路径，失败时返回 None。

    保留给自行组织安装流程的调用方。配置持续到下一次 setup_logging 或
    close_diagnostics。常规入口直接用 main，调用结束时会自动恢复原输出。
    """
    _explicit_logging.close()
    return _explicit_logging.enter_context(_use_logging(argv))


def install_excepthooks() -> None:
    """显式接管进程和线程异常，持续到 close_diagnostics，重复调用会替换旧配置。

    该兼容入口只记录异常日志，不能推断异常对应哪个安装任务。要按任务
    写入失败状态，请直接使用 main。
    """
    _explicit_hooks.close()
    previous = sys.excepthook

    def report(exc_type, exc_value, exc_tb):
        if issubclass(exc_type, (KeyboardInterrupt, SystemExit)):
            previous(exc_type, exc_value, exc_tb)
            return
        log.error("未捕获异常", exc_info=(exc_type, exc_value, exc_tb))

    _explicit_hooks.enter_context(_temporary_attribute(sys, "excepthook", report))
    _explicit_hooks.enter_context(_thread_errors())


def close_diagnostics() -> None:
    """释放 setup_logging 和 install_excepthooks 显式接管的资源，可重复调用。"""
    _explicit_hooks.close()
    _explicit_logging.close()


# --------------------------------------------------------------------------- #
# 直接启动提示（§83）
# --------------------------------------------------------------------------- #


def _is_frozen() -> bool:
    """是否是打包后的安装器（PyInstaller onefile）。

    只有打包产物才拦：源码运行（``python updater/main.py``）必须保持命令行行为，
    否则开发、排障、单测都会被一个弹窗挡住（§83）。
    """
    return bool(getattr(sys, "frozen", False))


def _missing_args_detail(argv: Sequence[str]) -> str:
    """缺参诊断行（§83）：列出命令行里没出现的必填参数。"""
    missing = [flag for flag in REQUIRED_FLAGS if not _flag_present(argv, flag)]
    if missing:
        return "缺少启动参数：" + "、".join(missing)
    return "启动参数不完整或非法"


def notify_direct_launch(
    detail: str = "",
    *,
    allow: bool = False,
    cli: bool = False,
) -> bool:
    """§83：直接启动（缺参/参数非法）时的提示；返回是否真的弹了窗。

    三种情况不弹窗，只留日志（命令行本来就有报错可看）：

    - ``--allow-direct-launch``：调试逃生参数；
    - ``--cli``：显式不要 GUI；
    - 源码运行（非 frozen）。
    """
    if allow:
        log.info("%s：已跳过「只能由主程序调用」提示（调试参数，§83）", ALLOW_DIRECT_FLAG)
        return False
    if not _is_frozen():
        log.info("源码运行（非打包）：不做直接启动提示，按命令行报错处理（§83）")
        return False
    return ui.show_launch_notice(detail, gui=not cli)


# --------------------------------------------------------------------------- #
# 运行
# --------------------------------------------------------------------------- #


def run(options: InstallerOptions, *, log_path: Path | None = None) -> int:
    """按是否需要 GUI 选择 UI，并执行安装。"""

    def work(reporter) -> int:
        runtime = Runtime(
            reporter=reporter,
            user_kwargs=privilege.child_user_kwargs(),
            log_path=log_path,  # 收尾时复制进程序目录 logs/
        )
        return Installer(options, runtime).run()

    if options.cli:
        log.info("命令行模式：不启动 GUI（--cli）")
        return ui.run_with_ui(work, cli=True, version=options.version)
    return ui.run_with_ui(
        work,
        title="MangaProof 更新安装器",
        subtitle=f"正在更新到 {options.version}",
        version=options.version,
    )


def main(argv: Sequence[str] | None = None) -> int:
    """入口：返回退出码（0 = 成功）。"""
    args = list(sys.argv[1:] if argv is None else argv)
    with _use_logging(args) as log_path:
        try:
            return _start(args, log_path)
        except Exception:
            # 在日志作用域内记录启动阶段的异常，不能等到 sys.excepthook。
            log.exception("安装器启动异常")
            return int(ExitCode.INTERNAL)


def _failure_reason(status: Path, token: str) -> str:
    """只显示当前更新的失败信息。诊断失败不影响退出码，也不回显状态文件内容。"""
    try:
        payload = state_mod.read_json(status)
        # 上次成功更新的 .old 若仍被占用，状态文件会保留上次记录供重试。
        if payload and payload.get("token") == token and payload.get("phase") == "FAILED":
            state_mod.assert_no_secrets(payload)
            text = payload.get("error") or payload.get("message")
            if isinstance(text, str):
                return text
    except (OSError, ValueError, RecursionError, state_mod.StateError) as exc:
        log.warning("无法读取失败原因：%s（%s）", status, type(exc).__name__)
    return ""


def _start(args: Sequence[str], log_path: Path | None) -> int:
    allow_direct = _flag_present(args, ALLOW_DIRECT_FLAG)
    cli_requested = _flag_present(args, "--cli")
    try:
        options = parse_options(args)
    except SystemExit as exc:  # argparse：--help（0）或用法错误（2）
        code = int(exc.code or 0)
        if code != 0:
            # §83：打包后缺参/参数非法 = 十有八九是被人直接双击了 → 必须给出可见提示
            notify_direct_launch(
                _missing_args_detail(args), allow=allow_direct, cli=cli_requested
            )
        return code
    except ValueError as exc:
        message = f"安装器参数错误：{exc}"
        log.error("%s", message)
        ui.write_stderr(message)
        return int(ExitCode.USAGE)

    status = options.state_path
    if options.allow_direct_launch:
        # 放宽了检查就必须留痕：出问题时能一眼看出"这次是谁绕过了防护"（§83）
        log.warning("调试参数 %s：已放宽「只能由主程序调用」检查（需求 §83）", ALLOW_DIRECT_FLAG)
    try:
        # Windows 下 cwd 在安装目录里会阻止改名（WinError 32）。
        if options.platform == "windows":
            privilege.ensure_safe_cwd(options.install_dir)
        log.info(
            "安装器启动：版本=%s 平台=%s 安装目录=%s 包=%s pid=%s",
            options.version, options.platform, options.install_dir,
            options.package.name, options.parent_pid,
        )
        # 嵌入时沿用宿主钩子，避免把宿主线程异常记为安装失败。
        with _thread_errors(status, options.token) if __name__ == "__main__" else nullcontext():
            code = int(run(options, log_path=log_path))
    except Exception as exc:  # UI 层之外的兜底，进程退出请求原样传递
        log.exception("安装器异常")
        _record_crash(status, options.token, exc)
        code = int(ExitCode.INTERNAL)
    log.info("安装器结束：退出码 %s", code)
    if code != 0:
        reason = _failure_reason(status, options.token)
        detail = f"：{reason}" if reason else ""
        message = f"{PROGRAM} 更新失败（退出码 {code}）{detail}"
        if log_path is not None:
            message = f"{message}；详见日志 {log_path}"
        ui.write_stderr(message)
    return code


if __name__ == "__main__":  # pragma: no cover - 脚本入口
    raise SystemExit(main())
