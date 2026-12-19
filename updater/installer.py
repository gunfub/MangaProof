# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""安装器状态机（需求 §45/§46/§53~§64/§78，调研报告 §5.4/§11.4）。

严格按 §78 的顺序推进::

    INIT → VALIDATE → BACKUP_DATA → VERIFY_PACKAGE → RENAME_OLD → EXTRACT
         → RESTORE_DATA → LAUNCH_NEW → WAIT_SUCCESS → (CLEANUP → SUCCESS
                                                        / 否则 ROLLBACK)

三条不容妥协的规则：

1. **破坏性操作前完成全部校验**（§53）：``MangaProof → MangaProof.old`` 之前必须
   已经过了"包存在 + SHA-256 + 结构 + 主程序存在"。
2. **等待成功标记最长 60 秒**（§59），并且新版**提前退出且没有标记时立即回滚**，
   不等满 60 秒（§60）。标记必须 token + version 双匹配（§59/§61）。
   "新版提前退出"的判据是**按进程名找不到主程序**，而不是"跟踪的 pid 消失"：
   macOS 用 ``open -n -a`` 启动 .app，``spawn`` 拿到的 pid 属于 ``open`` 自己，
   它必然秒退（2026-09-24 实测的"更新后误报失败"根因）。pid 消失后先按名字
   重定位（宽限 :data:`RELOCATE_TIMEOUT` 秒），找不到才判失败。等待期间不结束
   主程序；仅超时才按既有语义结束它。安装前同理：pid 退出后要用进程名复核一次。
3. **替换开始后、成功标记确认前的失败与中断必须回滚**（§62/§63）。
   校验失败时不触碰安装目录，收到有效成功标记后清理失败也不得删除新版。

为可测试性，进程/时间/提权都是可注入的接缝（:class:`Runtime`）：单测不会真的
起 GUI、不会真的提权，也不会等满 60 秒。
"""

from __future__ import annotations

import logging
import shutil
import sys
import tempfile
import uuid
from pathlib import Path

from mangaproof_shared import platform_dirs
from mangaproof_shared.checksum import normalize_sha256
from mangaproof_shared.paths import logs_dir
from mangaproof_shared.update_recovery import (
    InstallOutcome, directory_id, matches_replacement, previous_install_outcome,
    read_session, release_session, session_file,
)
from mangaproof_shared.user_data import InvalidRule, validate_rules

from updater import archive, backup, privilege, rollback, state as state_mod
from updater import verify as verify_mod
from updater.processes import ProcessOps
from updater.runtime import (
    LOOKUP_INTERVAL,
    PARENT_EXIT_TIMEOUT,
    POLL_INTERVAL,
    RELOCATE_TIMEOUT,
    SUCCESS_TIMEOUT,
    ExitCode,
    InstallerFailure,
    InstallerOptions,
    Runtime,
    resolve_state_path,
)
from updater.startup import ApplicationStartup
from updater.ui import LoggingReporter, Reporter

log = logging.getLogger("mangaproof.updater.installer")

#: 安装器临时目录名前缀（需求 §40/§36/§37：TEMP|CACHE/MangaProof-update-installer）
INSTALLER_TEMP_PREFIX = platform_dirs.INSTALLER_DIRNAME


def safe_token(value: str | None) -> str:
    """把 token/版本号变成可安全用于文件名的片段（供安装日志命名）。"""
    import re

    text = re.sub(r"[^A-Za-z0-9._-]", "_", (value or "").strip())
    return (text[:24] or "notoken")


def rerun_argv_from_process() -> tuple[str, ...]:
    """本安装器的重跑命令行（提权时用；frozen 与源码运行两种情况）。"""
    if getattr(sys, "frozen", False):  # PyInstaller onefile
        return (sys.executable, *sys.argv[1:])
    return (sys.executable, *sys.argv)


def build_elevated_argv(options: InstallerOptions) -> list[str]:
    """提权重跑自己的命令行：去掉 ``--cli`` 再补上（提权只跑 CLI 逻辑）。"""
    base = list(options.rerun_argv) or [sys.executable]
    filtered = [arg for arg in base if arg != "--cli"]
    if not options.rerun_argv:  # 退化情况：按参数重建（单测/嵌入调用）
        filtered = [sys.executable, "--install-dir", str(options.install_dir),
                    "--package", str(options.package),
                    "--data-backup", str(options.data_backup),
                    "--success-marker", str(options.success_marker),
                    "--version", options.version, "--token", options.token,
                    "--platform", options.platform,
                    "--sha256", options.sha256]
        if options.status_file is not None:
            filtered += ["--status-file", str(options.status_file)]
    return [*filtered, "--cli"]


class Installer:
    """执行一次完整安装（一次更新 = 一个实例）。"""

    def __init__(self, options: InstallerOptions, runtime: Runtime | None = None) -> None:
        self.options = options
        self.rt = runtime or Runtime()
        self.reporter = self.rt.reporter_or_default
        state_path = options.state_path
        self.state = state_mod.UpdateState(
            token=options.token,
            version=options.version,
            install_dir=str(options.install_dir),
            old_dir=str(rollback.old_dir_for(options.install_dir)),
            package=str(options.package),
            data_backup=str(options.data_backup),
            success_marker=str(options.success_marker),
            status_file=str(state_path),
            platform=options.platform,
            parent_pid=int(options.parent_pid),
        )
        self.store = self.rt.store or state_mod.StateStore(
            state_path if state_path.is_absolute() else None
        )
        self._elevation_required = False
        self._rename_attempted = False
        self._preserve_status = False
        self._startup = ApplicationStartup(options, self.rt, self._record_pid)

    def _record_pid(self, pid: int) -> None:
        self.state.child_pid = int(pid)
        self.store.save(self.state)

    # ------------------------------------------------------------------ #
    # 状态推进
    # ------------------------------------------------------------------ #
    def _phase(self, phase: str) -> None:
        self.reporter.phase(phase)
        self.store.transition(self.state, phase)

    def _item(self, rel: str, action: str = "") -> None:
        self.reporter.item(rel, action)

    # ------------------------------------------------------------------ #
    # 主流程
    # ------------------------------------------------------------------ #
    def run(self) -> int:
        """有效成功标记是提交点。之前的失败恢复旧版，之后只做尽力清理。"""
        try:
            self._init()
            self._validate()
            if self._elevation_required and self.rt.allow_elevation:
                return self._reexec_elevated()
            self._startup.wait_parent()
            self._backup_data()
            self._verify_package()
            self._rename_old()
            self._extract()
            self._restore_data()
            self._phase("LAUNCH_NEW")
            pid = self._startup.launch()
            self._phase("WAIT_SUCCESS")
            self._startup.wait_success(pid)
        except InstallerFailure as exc:
            return self._handle_failure(exc.code, str(exc))
        except Exception as exc:
            log.exception("安装器内部异常")
            return self._handle_failure(ExitCode.INTERNAL, f"安装器内部错误：{exc}")
        except (KeyboardInterrupt, SystemExit) as exc:
            self._handle_failure(None, f"安装被中断（{type(exc).__name__}）")
            raise

        # .old 可能已被部分或完全删除。清理失败时不能再调用回滚删除新版。
        try:
            self.reporter.log(f"收到有效成功标记：{self.options.success_marker}")
            self._cleanup()
        except Exception:
            log.exception("更新已成功，清理临时文件时发生异常")
        finally:
            self._finish(True, "更新成功")
        return int(ExitCode.OK)

    # -- INIT ----------------------------------------------------------- #
    def _validate_invocation(self) -> None:
        """恢复目录前先确认路径、目标平台和会话参数（§45）。"""
        opts = self.options
        candidates = [
            ("--install-dir", self.options.install_dir),
            ("--package", self.options.package),
            ("--data-backup", self.options.data_backup),
            ("--success-marker", self.options.success_marker),
        ]
        if self.options.status_file is not None:
            candidates.append(("--status-file", self.options.status_file))
        problems = [
            f"{label} 必须是绝对路径（不得依赖 cwd）：{path}"
            for label, path in candidates
            if not Path(path).is_absolute()
        ]
        if opts.platform not in archive.PLATFORMS:
            problems.append(f"--platform 只能是 {list(archive.PLATFORMS)}：{opts.platform!r}")
        if not isinstance(opts.version, str) or not state_mod.normalize_version(opts.version):
            problems.append("--version 不能为空（成功标记要按版本校验，需求 §59）")
        if not isinstance(opts.token, str) or not opts.token.strip():
            problems.append("--token 不能为空（成功标记要按 token 校验，需求 §59）")
        if problems:
            raise InstallerFailure(ExitCode.VALIDATION, "；".join(problems))

    def _init(self) -> None:
        old = Path(self.state.old_dir)
        self._preserve_status = old.is_absolute() and old.exists()
        self._validate_invocation()
        # INIT 自身也会写状态。在确认上次残留已处理之前，任何出口都要保留旧记录。
        if self._preserve_status:
            try:
                self._recover_previous_run()
            finally:
                self._preserve_status = old.exists()
        self._phase("INIT")
        opts = self.options
        try:
            opts.data_backup.parent.mkdir(parents=True, exist_ok=True)
            opts.success_marker.parent.mkdir(parents=True, exist_ok=True)
            if opts.status_file is not None:
                opts.status_file.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise InstallerFailure(
                ExitCode.VALIDATION, f"无法创建安装器工作目录：{exc}"
            ) from exc
        self.store.save(self.state)
        self.reporter.log(
            f"安装目录：{opts.install_dir}（平台 {opts.platform}，目标版本 {opts.version}）"
        )

    def _recover_previous_run(self) -> None:
        """§64：根据上一次安装的提交状态选择清理或恢复，不能用本次令牌误判。"""
        old = Path(self.state.old_dir)
        status_file = Path(self.state.status_file)
        previous = state_mod.read_json(status_file)
        outcome = previous_install_outcome(
            previous, install_dir=self.options.install_dir,
            platform=self.options.platform, status_file=status_file, marker=self.options.success_marker,
        )
        self.reporter.log(f"检测到残留的 {old.name}，正在检查上一次更新是否完成…")
        try:
            result = rollback.recover_interrupted(
                self.state,
                outcome=outcome,
                remove_old=self.rt.remove_tree,
                on_item=lambda rel: self._item(rel, "恢复"),
                on_progress=self.reporter.progress,
                sleep=self.rt.sleep,
                retries=self.rt.retries,
                retry_delay=self.rt.retry_delay,
            )
        except (KeyboardInterrupt, SystemExit):
            if outcome is not InstallOutcome.COMMITTED:
                self._resume_rollback(previous=outcome)
            raise
        except (rollback.RollbackError, OSError) as exc:
            raise InstallerFailure(ExitCode.ROLLBACK_FAILED, str(exc)) from exc
        if previous and outcome is not InstallOutcome.UNKNOWN:
            release_session(self.options.install_dir, previous["session"])
        self.reporter.log(result.message)
        if result.action == "broken":
            raise InstallerFailure(ExitCode.VALIDATION, result.message)
        if result.action == "restored":
            # 安装目录刚刚被换回旧版本：本次更新作废，要求重新发起（状态一致优先）
            raise InstallerFailure(
                ExitCode.VALIDATION,
                f"{result.message}；请重新发起一次更新（需求 §64）",
            )

    # -- VALIDATE ------------------------------------------------------- #
    def _validate(self) -> None:
        self._phase("VALIDATE")
        opts = self.options
        problems: list[str] = []
        if opts.sha256:
            try:
                normalize_sha256(opts.sha256)
            except ValueError as exc:
                problems.append(f"--sha256 不合法：{exc}")
        if not opts.install_dir.is_dir():
            problems.append(f"安装目录不存在：{opts.install_dir}（需求 §38）")
        if not opts.package.is_file():
            problems.append(f"更新包不存在：{opts.package}（需求 §53）")
        try:
            validate_rules()
        except InvalidRule as exc:
            problems.append(f"用户数据白名单非法：{exc}（需求 §47）")
        if problems:
            raise InstallerFailure(ExitCode.VALIDATION, "；".join(problems))

        self._startup.check_manual_invocation_safety()

        main_rel = archive.install_main_rel(opts.platform)
        if not (opts.install_dir / main_rel).is_file():
            self.reporter.log(
                f"警告：现有安装目录内未找到 {main_rel}（仍按 §54 整体替换）"
            )
        if not opts.sha256:
            self.reporter.log("警告：未提供 --sha256，本次不做哈希校验（需求 §53）")

        self._elevation_required = bool(self.rt.needs_elevation(opts.install_dir))
        if self._elevation_required:
            self.reporter.log(
                f"安装目录父目录不可写：{opts.install_dir.parent}（需求 §39）"
            )
        self.store.save(self.state)
        self.reporter.log("参数校验通过")

    def _reexec_elevated(self) -> int:
        """需要提权时：用平台原生机制重跑自己（``--cli``），本进程不再动文件。"""
        argv = build_elevated_argv(self.options)
        self.reporter.log("需要管理员权限，正在请求平台授权（仅用于文件操作）…")
        self.store.transition(
            self.state, "VALIDATE", message="等待平台授权（提权只执行文件操作）"
        )
        elevate = self.rt.elevate or privilege.run_elevated
        try:
            code = int(elevate(argv, platform=self.options.platform))
        except privilege.PrivilegeCancelled as exc:
            raise InstallerFailure(ExitCode.CANCELLED, str(exc)) from exc
        except privilege.PrivilegeError as exc:
            raise InstallerFailure(ExitCode.VALIDATION, str(exc)) from exc
        self.reporter.finish(code == 0, "" if code == 0 else f"提权安装退出码 {code}")
        return code

    # -- BACKUP_DATA（§49） --------------------------------------------- #
    def _backup_data(self) -> None:
        self._phase("BACKUP_DATA")
        try:
            target = backup.new_backup_dir(self.options.install_dir, self.options.data_backup)
            self.state.data_backup = str(target)
            self.store.save(self.state)
            report = backup.backup_user_data(
                self.options.install_dir,
                target,
                on_item=lambda rel: self._item(rel, "备份"),
                on_progress=self.reporter.progress,
            )
        except backup.BackupError as exc:
            raise InstallerFailure(ExitCode.BACKUP, str(exc)) from exc
        self.reporter.log(f"已备份用户数据 {report.copied} 项（复制而非移动，需求 §49）")
        if report.skipped:
            self.reporter.log("白名单中不存在的项：" + "、".join(report.skipped))

    # -- VERIFY_PACKAGE（§53） ------------------------------------------ #
    def _verify_package(self) -> None:
        self._phase("VERIFY_PACKAGE")
        try:
            result = verify_mod.verify_package(
                self.options.package,
                platform=self.options.platform,
                expected_sha256=self.options.sha256,
                on_item=lambda rel: self._item(rel, "校验"),
                on_progress=self.reporter.progress,
            )
        except verify_mod.VerifyError as exc:
            raise InstallerFailure(ExitCode.VERIFY, str(exc)) from exc
        self.state.package_sha256 = result.sha256
        self.store.save(self.state)
        self.reporter.log(
            f"更新包校验通过：{result.package.name}"
            f"（{result.size} 字节，{result.info.member_count} 个条目）"
        )

    # -- RENAME_OLD（§54/§55） ------------------------------------------ #
    def _rename_old(self) -> None:
        # 写入失败时旧记录可能仍是上一次的 SUCCESS，不能再用 FAILED 覆盖它。
        self._preserve_status = True
        self.state.session = uuid.uuid4().hex
        self.state.old_id = directory_id(self.options.install_dir)
        self._phase("RENAME_OLD")
        install = self.options.install_dir
        old = Path(self.state.old_dir)
        self._item(f"{install.name} → {old.name}", "重命名")
        self.reporter.progress(0, -1)
        # 普通进度写入允许失败。改名前必须从主程序和下次恢复真正使用的位置
        # 读到本次会话的记录，否则断电后可能把旧 SUCCESS 用于尚未完成的版本。
        status_file = Path(self.state.status_file)
        if state_mod.read_json(status_file) != self.state.to_dict():
            raise InstallerFailure(
                ExitCode.REPLACE,
                "无法确认状态文件已记录本次更新，未替换安装目录。"
                f"请检查磁盘空间和读写权限后重试：{status_file}",
            )
        # 进入 INIT 前已经处理过残留，此时再出现的 .old 不能视为本次可删的目录。
        if old.exists() or old.is_symlink():
            raise InstallerFailure(ExitCode.REPLACE, f"旧版本目录重新出现，已停止替换：{old}")
        self._preserve_status = False
        # 之前的 .old 已处理。现在清除旧标记，保证解压期间中断后不会与上次提交冲突。
        self._startup.clear_stale_marker()
        if not self.state.old_id or directory_id(install) != self.state.old_id:
            raise InstallerFailure(ExitCode.REPLACE, f"无法确认原安装目录，未执行替换：{install}")
        try:
            # 上次清理可能在删除 .old 后被中断。未知文件必须保留，不能被覆盖。
            read_session(install)
            state_mod.atomic_write_bytes(
                session_file(install), f"MangaProof {self.state.session}\n".encode("ascii"),
            )
            if read_session(install) != self.state.session:
                raise OSError("会话号不匹配")
        except OSError as exc:
            raise InstallerFailure(ExitCode.REPLACE, f"无法确认安装目录的会话记录：{exc}") from exc
        try:
            # 带重试：Windows 的 WinError 32 大多是瞬时占用（杀毒/索引器/句柄
            # 未完全释放），与删除路径保持同样的五次重试语义
            self._rename_attempted = True
            self.rt.replace_path(
                install, old,
                retries=self.rt.retries, delay=self.rt.retry_delay,
                sleep=self.rt.sleep,
            )
        except OSError as exc:
            raise InstallerFailure(
                ExitCode.REPLACE, f"重命名安装目录失败：{install} → {old}（{exc}）"
            ) from exc
        self.state.renamed_old = True
        # 立刻落盘：此后若安装器被杀，靠这个标记才能判断"更新未完成"（§64）
        self.store.save(self.state)

    # -- EXTRACT（§51/§52/§54） ----------------------------------------- #
    def _extract(self) -> None:
        self._phase("EXTRACT")
        install = self.options.install_dir
        # 归档顶层名可能正是另一份安装。只在同一卷上的独占目录中解压。
        try:
            stage = Path(tempfile.mkdtemp(prefix=".mp-", dir=install.parent))
        except OSError as exc:
            raise InstallerFailure(ExitCode.EXTRACT, f"无法创建暂存目录：{exc}") from exc
        stage_id = directory_id(stage)
        candidate = stage / archive.app_root_name(self.options.platform)
        try:
            if not stage_id:
                raise InstallerFailure(ExitCode.EXTRACT, f"无法确认暂存目录身份：{stage}")
            candidate.mkdir()
            self.state.install_id = directory_id(candidate)
            if not self.state.install_id:
                raise InstallerFailure(ExitCode.EXTRACT, f"无法确认新版本目录身份：{candidate}")
            self.store.save(self.state)
            self._confirm_staged_install(candidate, stage_id)
            result = archive.safe_extract(
                self.options.package,
                stage,
                platform=self.options.platform,
                on_item=lambda rel: self._item(rel, "解压"),
                on_progress=self.reporter.progress,
            )
            entry = verify_mod.verify_installed(
                candidate,
                self.options.platform,
                on_item=lambda rel: self._item(rel, "确认主程序"),
            )
            self._item(f"{stage.name}/{candidate.name} → {install.name}", "改名")
            self._confirm_staged_install(candidate, stage_id)
            self.rt.replace_path(
                candidate, install, retries=self.rt.retries, delay=self.rt.retry_delay,
                sleep=self.rt.sleep,
            )
            if not matches_replacement(install, self.state.to_dict()):
                raise InstallerFailure(ExitCode.EXTRACT, f"无法确认已就位的新版本：{install}")
        except (archive.ArchiveError, verify_mod.VerifyError, OSError) as exc:
            raise InstallerFailure(ExitCode.EXTRACT, str(exc)) from exc
        finally:
            self._discard_stage(candidate, stage_id)
        self.reporter.log(
            f"解压完成：{result.extracted} 个条目（跳过 {len(result.skipped)} 个），"
            f"主程序 {entry.name}"
        )

    def _confirm_staged_install(self, candidate: Path, stage_id: str) -> None:
        """新版就位前须确认本次记录已落盘，且空出的安装位置没有被占用。"""
        record = self.state.to_dict()
        install = self.options.install_dir
        if state_mod.read_json(Path(self.state.status_file)) != record:
            raise InstallerFailure(ExitCode.EXTRACT, "无法确认状态文件已记录新版本目录，停止替换。")
        if (
            directory_id(candidate.parent) != stage_id
            or directory_id(candidate) != self.state.install_id
            or not matches_replacement(install, record, allow_missing_install=True)
        ):
            raise InstallerFailure(ExitCode.EXTRACT, "本次更新的目录已变化，停止替换。")
        try:
            install.lstat()
        except FileNotFoundError:
            return
        raise InstallerFailure(ExitCode.EXTRACT, f"安装位置已被占用，停止替换：{install}")

    def _discard_stage(self, candidate: Path, stage_id: str) -> None:
        """只清理本次创建的对象。目录被替换或新增了其他文件时留待人工检查。"""
        stage = candidate.parent
        try:
            if not stage_id or directory_id(stage) != stage_id:
                return
            if self.state.install_id and directory_id(candidate) == self.state.install_id:
                shutil.rmtree(candidate)
            elif not self.state.install_id:
                # 创建后未能获取标识，尚未开始解压。只尝试撤销空目录。
                candidate.rmdir()
            stage.rmdir()
        except OSError as exc:
            log.warning("无法清理更新暂存目录：%s（%s）", stage, exc)

    # -- RESTORE_DATA（§56） -------------------------------------------- #
    def _restore_data(self) -> None:
        self._phase("RESTORE_DATA")
        try:
            report = backup.restore_user_data(
                Path(self.state.data_backup),
                self.options.install_dir,
                on_item=lambda rel: self._item(rel, "恢复"),
                on_progress=self.reporter.progress,
            )
        except backup.BackupError as exc:
            raise InstallerFailure(ExitCode.RESTORE, str(exc)) from exc
        self.reporter.log(f"已恢复用户数据 {report.copied} 项（需求 §56）")

    # -- CLEANUP（§61） ------------------------------------------------- #
    def _cleanup(self) -> None:
        self._phase("CLEANUP")
        opts = self.options
        # 先把安装日志搬进程序目录 logs/：它是"这次更新到底做了什么"的唯一记录，
        # 而它此刻正躺在马上要被删掉的更新包目录里。
        self._preserve_installer_log()
        # 顺序照 §61：删 .old → 删数据备份 → 删更新包 → 删安装器临时目录 → 删标记
        old = Path(self.state.old_dir)
        self._item(old.name, "删除旧版本")
        if not matches_replacement(opts.install_dir, self.state.to_dict()):
            self.reporter.log("无法核对本次替换的目录，保留旧版本和数据备份。")
            return
        removed = self.rt.remove_tree(
            old, retries=self.rt.retries, delay=self.rt.retry_delay, sleep=self.rt.sleep
        )
        if not removed or old.exists() or old.is_symlink():
            self.reporter.log(f"警告：旧版本目录删除失败，可手动删除：{old}")
            return  # 保留标记和状态，下次更新可识别已经提交的新版。
        data_backup = Path(self.state.data_backup)
        self._item(data_backup.name, "删除数据备份")
        if not backup.remove_backup_dir(data_backup):
            self.reporter.log(f"警告：数据备份目录删除失败：{data_backup}")
        self._item(opts.package.name, "删除更新包")
        try:
            Path(opts.package).unlink(missing_ok=True)
        except OSError as exc:
            self.reporter.log(f"警告：更新包删除失败：{opts.package}（{exc}）")
        # 更新包目录里剩下的东西（含安装日志）一并清掉：这里没有"正在运行的
        # 文件"，删不掉才是异常，所以用带重试的 remove_tree 并把失败如实报出来。
        self._cleanup_package_dir()
        self._cleanup_installer_temp()
        self._item(Path(opts.success_marker).name, "删除成功标记")
        state_mod.remove_marker(opts.success_marker)

    def _preserve_installer_log(self) -> None:
        """把安装日志复制进程序目录 ``logs/``（更新包目录随后会被整个删掉）。

        命名 ``installer-<目标版本>-<token前8位>.log``：一次更新一个文件，
        不会互相覆盖，也不会混进 ``mangaproof.log`` 的轮转序列里。
        复制失败只是少一份诊断材料，**绝不能因此让更新判失败**。
        """
        source = self.rt.log_path
        if source is None or not Path(source).is_file():
            return
        install = Path(self.options.install_dir)
        target_dir = logs_dir(install)
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            target = target_dir / (
                f"installer-{safe_token(self.options.version)}"
                f"-{safe_token(self.options.token)[:8]}.log"
            )
            shutil.copy2(source, target)
        except OSError as exc:
            self.reporter.log(f"警告：安装日志留存失败（{exc}）：{source}")
            return
        self._item(f"logs/{target.name}", "留存安装日志")

    def _cleanup_package_dir(self) -> None:
        """清掉更新包目录（更新包本体 + 数据备份 + 成功标记 + 安装日志）。

        安全约束（**别删错东西**）：只删"更新临时目录下那个固定名字的目录"，
        即 ``TEMP|CACHE/MangaProof-update-package``。绝不照搬 ``--package`` 的父目录
        —— 单测/嵌入调用时包可能就放在安装目录里，照搬会把整个程序删掉。
        """
        canonical = platform_dirs.update_package_dir(create=False)
        if canonical.name != platform_dirs.PACKAGE_DIRNAME:
            return                      # 契约变了就宁可不删
        if not canonical.is_dir():
            return
        # 更新包本体此刻应该已经在里面被删过一次了；这里连同日志/备份/标记一起收尾
        if self.rt.remove_tree(
            canonical, retries=self.rt.retries, delay=self.rt.retry_delay,
            sleep=self.rt.sleep,
        ):
            self._item(canonical.name, "删除更新包目录")
        else:
            self.reporter.log(f"警告：更新包目录删除失败，可手动删除：{canonical}")

    def _cleanup_installer_temp(self) -> None:
        """删除安装器临时目录（§40/§61）——**尽力而为**，删不掉不是失败。

        Windows 上这个 exe 删不掉自己：running onefile 程序的可执行文件带
        FILE_SHARE_DELETE 以外的共享模式（而且它删自己的目录），
        :func:`rollback.remove_tree` 重试几次后会登记"重启后删除"；
        实在删不掉也无所谓 —— 下一次更新会把新副本覆盖过去（同名同目录），
        目录永远不会越堆越多。这里只在真的没删掉时把原因写清楚，
        免得用户看到"未删除"以为更新失败了。
        """
        if not getattr(sys, "frozen", False):
            return
        exe = Path(sys.executable)
        temp_dir = exe.parent
        if not temp_dir.name.startswith(INSTALLER_TEMP_PREFIX):
            return
        self._item(temp_dir.name, "删除安装器临时目录")
        removed = self.rt.remove_tree(
            exe, retries=2, delay=self.rt.retry_delay, sleep=self.rt.sleep
        )
        removed = self.rt.remove_tree(
            temp_dir, retries=2, delay=self.rt.retry_delay, sleep=self.rt.sleep
        ) and removed
        if not removed:
            self.reporter.log(
                f"注：安装器自身的副本暂时无法删除（Windows 上正在运行的 exe 不能"
                f"删自己），下次更新会直接覆盖：{temp_dir}"
            )

    # -- 失败与回滚（§62/§63） ------------------------------------------ #
    def _finish(self, ok: bool, message: str) -> None:
        release_session(self.options.install_dir, self.state.session)
        phase = "SUCCESS" if ok else "FAILED"
        try:
            if self._preserve_status:
                self.state.touch(phase, message=message)
            else:
                self.store.transition(self.state, phase, message=message)
        except Exception:
            log.exception("安装结果写入失败")
        try:
            self.reporter.phase(phase)
            self.reporter.log(message)
            self.reporter.finish(ok, "" if ok else message)
        except Exception:
            log.exception("安装结果上报失败")

    def _handle_failure(self, code: ExitCode | None, message: str) -> int:
        """只恢复本次改动。状态写入或通知失败不得阻断恢复，退出请求在恢复后传递。"""
        interrupted: KeyboardInterrupt | SystemExit | None = None

        def report(callback, *args, **kwargs) -> None:
            nonlocal interrupted
            try:
                callback(*args, **kwargs)
            except (KeyboardInterrupt, SystemExit) as exc:
                interrupted = interrupted or exc
            except Exception:
                log.exception("回滚进度上报失败")

        self.state.rollback_reason = message
        self.state.error = f"{message}；{self.state.error}" if self.state.error else message
        report(self.reporter.log, f"失败（退出码 {int(code)}）：{message}" if code else message)
        if not self._rename_attempted:
            # 上一次更新留下的 .old 只能由 recover_interrupted 判定。
            report(self.reporter.log, "本次未发生替换，无需回滚")
        else:
            report(self.reporter.phase, "ROLLBACK")
            report(self.store.transition, self.state, "ROLLBACK", message="正在回滚到旧版本…")
            try:
                result = rollback.rollback(
                    self.state,
                    on_item=lambda rel: report(self.reporter.item, rel, "回滚"),
                    on_progress=lambda done, total: report(self.reporter.progress, done, total),
                    sleep=self.rt.sleep,
                    retries=self.rt.retries,
                    retry_delay=self.rt.retry_delay,
                )
            except (KeyboardInterrupt, SystemExit) as exc:
                interrupted = interrupted or exc
                self._resume_rollback()
            except Exception as exc:
                log.exception("回滚失败")
                self.state.error = f"{message}；回滚失败：{exc}"
                code = ExitCode.ROLLBACK_FAILED
            else:
                report(self.reporter.log, f"回滚结果：{result.reason}")
                for action in result.actions:
                    report(self.reporter.log, f"  · {action}")
        self._finish(False, self.state.error)
        if interrupted is not None:
            raise interrupted
        return int(code or ExitCode.INTERNAL)

    def _resume_rollback(self, *, previous: InstallOutcome | None = None) -> None:
        """回滚本身被中断时，在退出前尝试一次无 UI 的恢复。"""
        if not Path(self.state.old_dir).is_dir():
            # .old 已改回原名，目录里的原始数据也已就位，禁止再次删除安装目录。
            return
        try:
            kwargs = dict(
                sleep=self.rt.sleep, retries=self.rt.retries, retry_delay=self.rt.retry_delay,
            )
            if previous is not None:
                # 重试沿用上次判据，不能用新 token 重新判断。
                rollback.recover_interrupted(self.state, outcome=previous, **kwargs)
            else:
                rollback.rollback(self.state, **kwargs)
        except Exception as exc:
            log.exception("中断后继续回滚失败")
            self.state.error = f"{self.state.error}；回滚失败：{exc}".lstrip("；")


def run_install(
    options: InstallerOptions,
    *,
    reporter: Reporter | None = None,
    runtime: Runtime | None = None,
) -> int:
    """便捷入口：跑一次安装并返回退出码。"""
    rt = runtime or Runtime()
    if reporter is not None:
        rt.reporter = reporter
    return Installer(options, rt).run()


def default_reporter() -> Reporter:
    """控制台降级用的 reporter（GUI 由 ``ui.run_with_ui`` 提供）。"""
    from updater.ui import ConsoleReporter, MultiReporter

    return MultiReporter(ConsoleReporter(), LoggingReporter())


__all__ = [
    "INSTALLER_TEMP_PREFIX",
    "LOOKUP_INTERVAL",
    "PARENT_EXIT_TIMEOUT",
    "POLL_INTERVAL",
    "RELOCATE_TIMEOUT",
    "SUCCESS_TIMEOUT",
    "ExitCode",
    "Installer",
    "InstallerFailure",
    "InstallerOptions",
    "ProcessOps",
    "Runtime",
    "build_elevated_argv",
    "default_reporter",
    "rerun_argv_from_process",
    "resolve_state_path",
    "run_install",
]
