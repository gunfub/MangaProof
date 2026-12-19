# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""更新线程负责网络、文件操作与取消，UpdateJobs 在主线程处理信号和释放。"""

from __future__ import annotations

import logging
import threading
from pathlib import Path

from PySide6.QtCore import QThread, Signal

from mangaproof import __version__
from mangaproof.update import detector, sources
from mangaproof.update.downloader import DownloadCancelled, download_package
from mangaproof.update.errors import UpdateError
from mangaproof.update.mirrorchyan import check_update, fetch_download_info
from mangaproof.update.models import (
    CheckOutcome, CheckResult, DownloadedPackage, DownloadPlan, ReleaseInfo,
)
from mangaproof.update.version import is_newer
from mangaproof.utils.platform import current_platform, use_platform

log = logging.getLogger("mangaproof.ui.update_worker")


class _AbortableWorker(QThread):
    """网络层在工作线程等待传输时也检查同一个取消标志。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._cancel = threading.Event()

    def request_cancel(self) -> None:
        self._cancel.set()

    def _cancel_pending(self) -> bool:
        return self._cancel.is_set()

    def _check_cancel(self) -> None:
        if self._cancel_pending():
            raise UpdateError("已取消更新请求")

    def disown(self) -> None:
        """兼容自行托管线程的调用方。解除与旧父对象的连接，保留 finished 通知。"""
        parent = self.parent()
        if parent is not None:
            self.disconnect(parent)
            self.setParent(None)


class UpdateCheckWorker(_AbortableWorker):
    """检查更新（**不带 CDK**，需求 §17）。"""

    progress = Signal(str)          # 阶段文案（"正在检查更新……"）
    succeeded = Signal(object)      # CheckOutcome
    failed = Signal(object)         # UpdateError

    def __init__(
        self,
        *,
        branch: str,
        source: str = "r2",
        proxy: str = "",
        github_token: str = "",
        parent=None,
    ):
        super().__init__(parent)
        # QThread 不继承启动线程的上下文。检查和下载须使用同一平台与架构。
        self._platform = current_platform()
        self._branch = branch
        self._source = source
        self._proxy = proxy
        #: GitHub Token：只给 GitHub 渠道的"大小探测"用（与下载阶段同一个函数）。
        #: 空串 = 匿名请求；被拒时 sources 内部会回落匿名，不会中断检查。
        self._github_token = github_token

    def run(self) -> None:
        if self._cancel_pending():
            return
        try:
            target = detector.current_target(self._platform)
            if target is None:
                self.succeeded.emit(
                    CheckOutcome(
                        kind="unsupported",
                        message=(
                            "当前系统架构暂不支持更新\n"
                            f"（系统 {self._platform.os_key}，"
                            f"架构 {self._platform.machine or '未知'}）"
                        ),
                    )
                )
                return

            self.progress.emit("正在检查更新……")
            release, current = check_update(
                target=target, channel=self._branch, current_version=__version__,
                check_cancel=self._check_cancel,
            )
            if self._cancel_pending():
                return
            result = CheckResult(
                current=_parse_current(current), release=release, branch=self._branch
            )
            if result.has_update:
                outcome = self._with_file_and_size(result, target)
            else:
                outcome = CheckOutcome(kind="ok", result=result)
            log.info(
                "检查更新完成：当前 %s，目标 %s，有更新=%s",
                result.current_display, result.latest_display, result.has_update,
            )
            if not self._cancel_pending():
                self.succeeded.emit(outcome)
        except UpdateError as exc:
            if not self._cancel_pending():
                log.warning("检查更新失败：%s", exc)
                self.failed.emit(exc)
        except Exception as exc:  # pragma: no cover - 兜底
            log.exception("检查更新出现未预期异常")
            if not self._cancel_pending():
                self.failed.emit(UpdateError(f"检查更新失败：{exc}"))

    def _with_file_and_size(
        self, result: CheckResult, target: detector.Target,
    ) -> CheckOutcome:
        """补齐需求 §33 的"文件 / 大小"（R2/GitHub 渠道）。

        MirrorChyan 渠道**故意不预取**：那需要 CDK，而 CDK 只能用在
        "立即更新"阶段（§18）。该渠道在点击后再把大小补显到下载界面。

        2026-10-20：GitHub 渠道这次探测**带 GitHub Token**。它不是"版本检测"
        （检测只由 MirrorChyan 决定），而是下载侧元数据（size/digest），
        与下载阶段的 ``github_plan()`` 是同一个请求 —— token 在两边必须一致，
        否则会出现"检查时显示大小、下载时却 403"的割裂。
        """
        version = str(result.release.version)
        filename = detector.artifact_name(version, target)
        if self._source == "mirrorchyan":
            return CheckOutcome(
                kind="ok", result=result, filename=filename,
                size_note="大小将在点击「立即更新」后获取",
            )
        filesize = None
        size_note = notice = ""
        try:
            if self._source == "r2":
                plan = sources.r2_plan(
                    version=version, target=target, branch=self._branch,
                    proxy=self._proxy, with_sha256=False,
                )
                filesize = sources.probe_size(
                    plan.url, proxy=self._proxy, check_cancel=self._check_cancel,
                )
            else:
                plan = sources.github_plan(
                    version=version, target=target, proxy=self._proxy,
                    with_sha256=True, token=self._github_token,
                    check_cancel=self._check_cancel,
                )
                filesize = plan.filesize
                # Token 被拒后回落匿名等提示：这里不显示的话，用户只会看到
                # "大小获取失败"，分不清是 Token 坏了还是 IP 被限流。
                if plan.notes:
                    notice = "；".join(plan.notes)
        except UpdateError as exc:
            if self._cancel_pending():
                raise
            log.info("补齐文件大小失败（可忽略）：%s", exc)
            size_note = "大小获取失败，将在下载时显示"
            # 探测失败不影响"有没有新版本"的结论，但原因要给用户看
            # （典型：匿名配额用尽 → 提示去填 GitHub Token）。
            notice = str(exc)
        if filesize is None and not size_note:
            size_note = "大小未知，将在下载时显示"
        return CheckOutcome(
            kind="ok", result=result, filename=filename, filesize=filesize,
            size_note=size_note, notice=notice,
        )


class ProxyTestWorker(_AbortableWorker):
    """测试代理连通性（需求 §29：必须明确显示成功/失败及错误原因）。"""

    finished_with = Signal(bool, str)   # 成功?, 说明文本

    def __init__(self, *, proxy: str, parent=None):
        super().__init__(parent)
        self._proxy = proxy

    def run(self) -> None:
        if self._cancel_pending():
            return
        try:
            ok, message = sources.probe_proxy(self._proxy, check_cancel=self._check_cancel)
        except Exception as exc:
            if self._cancel_pending():
                return
            ok, message = False, f"代理测试失败：{type(exc).__name__}"
        log.info("代理测试结果：%s（%s）", "成功" if ok else "失败", message)
        if not self._cancel_pending():
            self.finished_with.emit(ok, message)


class CacheClearWorker(_AbortableWorker):
    """清理升级缓存（需求 §36/§37 的两个临时目录）。

    走后台线程的原因：目录里可能有上百 MB 的更新包，Windows 上还会被杀毒软件
    逐个文件扫描——同步删会让界面卡住，而"整个 GUI 必须保持响应"是这个更新页
    一贯的要求（§31）。

    删除逻辑全在 :mod:`mangaproof.update.cache`（**主程序侧**，与安装器无关），
    本类只负责搬结果；取消请求在两个目录之间被检查，删到一半不做回滚。
    """

    finished_with = Signal(object)      # CacheClearReport

    def __init__(self, parent=None):
        super().__init__(parent)
        # QThread 不继承确认清理时的平台上下文。
        self._platform = current_platform()

    def run(self) -> None:
        from mangaproof.update import cache

        with use_platform(self._platform):
            try:
                report = cache.clear_update_cache(cancel=self._cancel_pending)
            except Exception as exc:  # pragma: no cover - cache 模块已兜住 OSError
                log.exception("清理升级缓存出现未预期异常")
                report = cache.failed_report(str(exc))
        if not self._cancel_pending():
            self.finished_with.emit(report)


class UpdateDownloadWorker(_AbortableWorker):
    """下载更新包（含 MirrorChyan 的"带 CDK 取下载信息"步骤）。

    渠道差异（需求 §28）在这里体现：

    - R2 / GitHub：直接按版本拼资产名并取哈希；
    - MirrorChyan：**先**用 CDK 请求下载信息（只有用户点「立即更新」才会走到这里），
      再用服务端下发的短效 URL 下载。
    """

    progress = Signal(int, object, object, str)   # 已下载, 总数|None, 速度|None, 阶段
    #: 下载前/下载中需要用户知道、但不该中断流程的提示（2026-10-20 追加）：
    #: 典型来源是 ``DownloadPlan.notes`` —— GitHub Token 被拒后回落匿名、
    #: 服务端未提供 SHA-256（本次跳过校验）等。更新页把它显示在独立提示行里，
    #: 不塞进 ``progress`` 的文案（那段文字每 100ms 就被进度覆盖一次）。
    notice = Signal(str)
    succeeded = Signal(object)                    # Path（校验通过后的正式文件）
    failed = Signal(object)                       # UpdateError

    def __init__(
        self,
        *,
        branch: str,
        source: str,
        release: ReleaseInfo,
        target: detector.Target,
        dest_dir: Path,
        proxy: str = "",
        speed_limit_mbps: int = 0,
        cdk: str = "",
        github_token: str = "",
        parent=None,
    ):
        super().__init__(parent)
        self._branch = branch
        self._source = source
        self._release = release
        self._target = target
        self._dest_dir = Path(dest_dir)
        self.package: DownloadedPackage | None = None
        self._proxy = proxy
        self._speed_limit = speed_limit_mbps
        self._cdk = cdk
        #: GitHub Token：只用于 github 渠道解析资产元数据；字节下载不带它
        #: （服务端下发的下载地址是签名短链，无需凭证）。
        self._github_token = github_token

    @property
    def sha256(self) -> str:
        """兼容订阅 succeeded(Path) 后单独读取摘要的调用方。"""
        return self.package.sha256 if self.package else ""

    def run(self) -> None:
        self.package = None
        try:
            self._check_cancel()
            plan = self._build_plan()
            self._check_cancel()
            # plan.notes 是"下载前就该知道"的提示：先逐条发给界面再开始下载，
            # 这样即使下载随后失败，用户仍能看到（例如）Token 已被拒这件事。
            for note in plan.notes:
                self.notice.emit(note)
            package = download_package(
                plan,
                self._dest_dir,
                proxy=self._proxy,
                speed_limit_mbps=self._speed_limit,
                on_progress=self._on_progress,
                cancel=self._cancel_pending,
            )
            # 改名完成即下载成功。沿用 succeeded(Path)，复用临时文件上的摘要。
            self.package = package
            self.succeeded.emit(package.path)
        except DownloadCancelled:
            log.info("下载被用户取消")
            self.failed.emit(DownloadCancelled())
        except OSError as exc:
            log.warning("更新包文件操作失败：%s", exc)
            self.failed.emit(UpdateError(f"更新包文件操作失败：{exc}"))
        except UpdateError as exc:
            log.warning("下载失败：%s", exc)
            self.failed.emit(exc)
        except Exception as exc:  # pragma: no cover - 兜底
            log.exception("下载出现未预期异常")
            self.failed.emit(UpdateError(f"下载失败：{exc}"))

    def _build_plan(self) -> DownloadPlan:
        version = str(self._release.version)
        if self._source == "mirrorchyan":
            # 需求 §18：CDK 只在这里、且只在用户点击「立即更新」之后使用
            self.progress.emit(0, None, None, "正在获取下载地址…")
            fresh = fetch_download_info(
                target=self._target, channel=self._branch, cdk=self._cdk,
                check_cancel=self._check_cancel,
            )
            self._check_cancel()
            # 初检后发布者可能撤回更新。按刷新后的版本复核 §3/§4，再接触本地包。
            current = _parse_current(__version__)
            if not is_newer(fresh.version, current):
                raise UpdateError(
                    f"MirrorChyan 返回的版本 {fresh.version.display()} "
                    f"不高于当前版本 {current.display()}，已停止下载。请重新检查更新。"
                )
            return sources.mirrorchyan_plan(release=fresh, target=self._target)
        return sources.build_plan(
            source=self._source,
            branch=self._branch,
            version=version,
            target=self._target,
            proxy=self._proxy,
            token=self._github_token,
            check_cancel=self._check_cancel,
        )

    def _on_progress(
        self, done: int, total: int | None, speed: float | None, phase: str
    ) -> None:
        self._check_cancel()
        self.progress.emit(done, total, speed, phase)

    def _check_cancel(self) -> None:
        if self._cancel_pending():
            raise DownloadCancelled()


def _parse_current(raw: str):
    """当前版本串 → :class:`AppVersion`（失败时抛 UpdateError，由 run() 兜住）。"""
    from mangaproof.update.version import AppVersion, InvalidVersion

    try:
        return AppVersion.parse(raw)
    except InvalidVersion as exc:  # pragma: no cover - 除非源码版本号写坏
        raise UpdateError(f"本程序版本号异常：{raw!r}") from exc


__all__ = [
    "CacheClearWorker",
    "CheckOutcome",
    "ProxyTestWorker",
    "UpdateCheckWorker",
    "UpdateDownloadWorker",
    "is_newer",
]
