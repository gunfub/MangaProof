# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""安装前复核旧进程，启动新版并等待与本次更新匹配的成功标记。"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Callable

from updater import archive, privilege, state as state_mod
from updater.runtime import ExitCode, InstallerFailure, InstallerOptions, Runtime


class ApplicationStartup:
    """跟踪启动器和应用的 PID 变化。安装阶段、状态持久化及回滚由调用方负责。"""

    def __init__(
        self, options: InstallerOptions, runtime: Runtime, record_pid: Callable[[int], None]
    ) -> None:
        self.options = options
        self.rt = runtime
        self.reporter = runtime.reporter_or_default
        self.record_pid = record_pid

    def check_manual_invocation_safety(self) -> None:
        """§83：没给 ``--parent-pid`` 时，绝不能在主程序仍在运行时替换它的文件。

        正常更新一定带 pid（主程序侧 ``prepare_invocation`` 固定传 ``os.getpid()``），
        所以这条实际只会拦住"手工拼一条命令行直接跑安装器"——那正是最危险的用法：
        Linux/macOS 上会把**正在运行**的程序目录改名再解压，Windows 上多半是
        WinError 32 一堆失败。

        查不了进程（``ps`` 不可用）时按 §46 的既有哲学**只记日志、不拦截**：
        宁可漏拦一次手工调用，也不能把正常更新挡在"查不了进程"上。
        """
        if self.options.allow_direct_launch or int(self.options.parent_pid) > 0:
            return
        name = self._main_process_name()
        if not name:
            return
        found = self.rt.ops.find_running(name, exclude={os.getpid()})
        if found is None:
            self.reporter.log(f"无法枚举进程（ps 不可用），跳过「{name} 是否在运行」检查")
            return
        if found:
            raise InstallerFailure(
                ExitCode.VALIDATION,
                f"检测到 {name} 正在运行（pid={found[0]}），而本次调用没有提供主程序 pid："
                "不能直接替换正在运行的程序。请从 MangaProof 的「更新」页面发起更新"
                "（调试可用 --allow-direct-launch 跳过，需求 §83）",
            )

    # -- 等待主程序退出（§46） ------------------------------------------ #
    def wait_parent(self) -> None:
        """等待主程序退出：pid 确认 + **进程名复核**。

        只看 pid 不够（2026-09-24 实测修正），两种反向情况都会出事：

        - pid 被系统复用给别的进程 → ``alive(pid)`` 永远为真，只能干等到超时
          （按名字查一次就能认出来：主程序确实不在了 → 放行）；
        - pid 没了但主程序还在跑（换了 pid / 另有实例）→ 会**在程序运行时替换它的
          文件**，所以 pid 退出后必须再确认"没有任何叫这个名字的进程"。
        """
        pid = int(self.options.parent_pid)
        if pid <= 0:
            return
        name = self._main_process_name()
        deadline = self.rt.now() + self.rt.parent_timeout
        self.reporter.item(f"主程序 pid={pid}", "等待退出")
        self.reporter.progress(0, -1)

        while self.rt.ops.alive(pid):
            if name and self.rt.ops.exe_matches(pid, name) is False:
                # 这个 pid 已经不属于主程序了。三种可能，都靠"按名字查一次"区分：
                #   · 查得到 → 主程序换了 pid 还在跑（继续等它，别去动它的文件）；
                #   · 查得到且为空 → pid 只是被系统复用，主程序确实已经退出；
                #   · 查不了（None）→ 保守起见继续等这个 pid，直到超时。
                found = self.rt.ops.find_running(name, exclude={os.getpid()})
                if found:
                    self.reporter.log(
                        f"pid={pid} 已不是 {name}，但检测到 {name} 仍在运行"
                        f"（pid={found[0]}），继续等待它退出"
                    )
                    break
                if found is not None:
                    self.reporter.log(
                        f"pid={pid} 已被系统分配给其它进程（不是 {name}），"
                        "视为主程序已退出"
                    )
                    break
            if self.rt.now() >= deadline:
                raise InstallerFailure(
                    ExitCode.VALIDATION,
                    f"等待主程序退出超时（pid={pid}，{self.rt.parent_timeout:.0f} 秒）",
                )
            self.rt.sleep(self.rt.poll_interval)

        # pid 退出（或已确认换人）之后：**再按进程名确认一次**。只看 pid 会在
        # "主程序换了 pid / 还有另一个实例"时带着运行中的程序去替换文件。
        while name:
            found = self.rt.ops.find_running(name, exclude={os.getpid()})
            if found is None:
                self.reporter.log(f"无法枚举进程（ps 不可用），跳过 {name} 的名称复核")
                break
            if not found:
                break
            if self.rt.now() >= deadline:
                raise InstallerFailure(
                    ExitCode.VALIDATION,
                    f"仍有 {name} 进程在运行（pid={found[0]}）："
                    "请先退出该程序，再重新发起更新",
                )
            self.reporter.item(f"{name}（pid={found[0]}）", "等待退出")
            self.rt.sleep(self.rt.poll_interval)
        self.reporter.log(f"主程序（pid={pid}）已退出，开始安装")

    def _main_process_name(self) -> str:
        """主程序的可执行文件名（按平台取；取不到 = 空串，表示不做名称校验）。"""
        try:
            return Path(archive.install_main_rel(self.options.platform)).name
        except archive.ArchiveError:      # pragma: no cover - VALIDATE 已挡住非法平台
            return ""

    # -- LAUNCH_NEW（§57） ---------------------------------------------- #
    def _launch_argv(self) -> tuple[list[str], str | None]:
        """新版启动命令行（**跨进程契约**，与主程序侧一致）。

        Windows/Linux：``[新版可执行文件, --update-token … --success-marker …
        --update-version …]``；macOS：``/usr/bin/open -n -a <MangaProof.app> --args …``。
        """
        opts = self.options
        args = [
            state_mod.ARG_TOKEN, opts.token,
            state_mod.ARG_MARKER, str(opts.success_marker),
            state_mod.ARG_VERSION, opts.version,
        ]
        if opts.platform == "macos":
            return (
                ["/usr/bin/open", "-n", "-a", str(opts.install_dir), "--args", *args],
                None,
            )
        entry = opts.install_dir / archive.install_main_rel(opts.platform)
        return ([str(entry), *args], str(opts.install_dir))

    def clear_stale_marker(self) -> None:
        marker = Path(self.options.success_marker)
        if marker.exists():
            # 清掉可能残留的标记：否则上一次更新的标记会被误判成本次成功（§59）
            self.reporter.log(f"清除残留的成功标记：{marker}")
            if not state_mod.remove_marker(marker) and marker.exists():
                raise InstallerFailure(ExitCode.LAUNCH, f"无法清除残留的成功标记：{marker}")

    def launch(self) -> int:
        opts = self.options
        self.clear_stale_marker()
        argv, cwd = self._launch_argv()
        env = privilege.strip_pyinstaller_env()
        self.reporter.item(os.path.basename(argv[0]), "启动新版本")
        self.reporter.progress(0, -1)
        user_kwargs = dict(self.rt.user_kwargs)
        try:
            pid = self.rt.ops.spawn(argv, cwd=cwd, env=env, **user_kwargs)
        except OSError as exc:
            if user_kwargs:  # 降权启动失败：退回普通启动（不要因此判更新失败）
                self.reporter.log(f"以降权身份启动新版失败（{exc}），改为普通启动")
                try:
                    pid = self.rt.ops.spawn(argv, cwd=cwd, env=env)
                except OSError as exc2:
                    raise InstallerFailure(
                        ExitCode.LAUNCH, f"新版本无法启动：{argv[0]}（{exc2}）（需求 §62）"
                    ) from exc2
            else:
                raise InstallerFailure(
                    ExitCode.LAUNCH, f"新版本无法启动：{argv[0]}（{exc}）（需求 §62）"
                ) from exc
        self.record_pid(pid)
        self.reporter.log(f"新版本已启动（pid={pid}），等待成功标记（§59）")
        return pid

    # -- WAIT_SUCCESS（§59/§60/§61） ------------------------------------ #
    def wait_success(self, pid: int) -> None:
        """等待新版写成功标记（§59/§60/§61）。

        **"新版提前退出"的判据是"按进程名找不到主程序"，不是"跟踪的 pid 消失"**
        （2026-09-24 实测修正）。macOS 上 ``_launch_argv`` 用 ``open -n -a`` 启动
        .app，``spawn`` 返回的是 ``open`` 自己的 pid —— 它一定会立刻退出，而真正
        的 app 由 LaunchServices 稍后拉起、pid 完全不同。旧实现看到 pid 消失就
        立刻判"新版已退出但没写标记"并回滚，于是每次 macOS 更新都被误判失败、
        而且在 app 正在启动时把它的目录删掉了。

        现在的顺序（每次 pid 消失时走一遍）：

        1. 退出前可能刚写完标记 → 最后再确认一次（§60 原有语义）；
        2. 按进程名找主程序：找到 → 记下新 pid 继续等标记（**不判失败**）；
        3. 找不到 → 进入 :data:`RELOCATE_TIMEOUT` 宽限期（``open`` 退出到 app
           出现之间本来就有几百毫秒到几秒），宽限期内一直找不到才判失败；
        4. 查不了（``ps`` 不可用）→ 当作"可能还活着"，等满 ``success_timeout``
           再按超时处理，绝不因为查不到而早判失败。

        等待期间**不结束主程序**；只有真到了超时（§59 的 60 秒）才按既有语义
        结束它并回滚（需求方 2026-09-24 决策：超时维持现状）。
        """
        last_marker_reason = ""
        next_lookup_at = 0.0
        opts = self.options
        marker = Path(opts.success_marker)
        name = self._main_process_name()
        deadline = self.rt.now() + self.rt.success_timeout
        relocate_deadline: float | None = None
        self.reporter.item(
            f"等待新版本写入成功标记（最长 {self.rt.success_timeout:.0f} 秒）", "等待"
        )
        while True:
            check = state_mod.check_marker(marker, opts.token, opts.version)
            if check.valid:
                return
            if check.exists and check.reason != last_marker_reason:
                last_marker_reason = check.reason
                self.reporter.log(f"暂不接受成功标记：{check.reason}")

            child_alive = pid > 0 and self.rt.ops.alive(pid)
            if not child_alive and pid > 0:
                # 新版已退出：退出前可能刚写完标记，最后再确认一次（§60）
                final = state_mod.check_marker(marker, opts.token, opts.version)
                if final.valid:
                    return

            if child_alive:
                relocate_deadline = None
            else:
                now = self.rt.now()
                if now >= next_lookup_at:
                    next_lookup_at = now + max(0.0, self.rt.lookup_interval)
                    found = (
                        self.rt.ops.find_running(name, exclude={os.getpid()})
                        if name else None
                    )
                    if found:
                        self._adopt_child(pid, found[0])
                        pid = found[0]
                        relocate_deadline = None
                    elif found is None:
                        if relocate_deadline is None:
                            self.reporter.log(
                                f"pid={pid} 已退出，且无法枚举进程（ps 不可用）："
                                "只能等满超时再判定"
                            )
                        relocate_deadline = None
                    elif relocate_deadline is None:
                        relocate_deadline = now + self.rt.relocate_timeout
                        self.reporter.log(
                            f"跟踪的进程（pid={pid}）已退出，正在按名称查找主程序"
                            f"（最多 {self.rt.relocate_timeout:.0f} 秒）"
                        )
                if relocate_deadline is not None and now >= relocate_deadline:
                    self.reporter.item(f"新版本（{name or pid}）", "已退出且未写成功标记")
                    raise InstallerFailure(
                        ExitCode.SUCCESS_TIMEOUT,
                        f"新版本进程已退出且没有写入成功标记（等待 {name or pid} "
                        f"{self.rt.relocate_timeout:.0f} 秒未出现），立即回滚（需求 §60）",
                    )

            if self.rt.now() >= deadline:
                if pid > 0:
                    self.rt.ops.terminate(pid)  # 超时：尽力结束挂住的新版
                raise InstallerFailure(
                    ExitCode.SUCCESS_TIMEOUT,
                    f"等待成功标记超时（{self.rt.success_timeout:.0f} 秒），"
                    "更新失败（需求 §59/§62）",
                )
            self.rt.sleep(self.rt.poll_interval)

    def _adopt_child(self, old: int, pid: int) -> None:
        """把跟踪目标换成"按进程名找到的"那个 pid（同步状态文件，便于事后排查）。"""
        if pid == old:
            return
        self.reporter.log(
            f"pid={old} 已退出，主程序以 pid={pid} 在运行，继续等待成功标记（§59）"
        )
        self.reporter.item(f"主程序（pid={pid}）", "继续等待")
        self.record_pid(pid)
