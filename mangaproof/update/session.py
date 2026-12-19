# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""一次更新会话。只处理选择与操作结果，不访问 Qt、磁盘、网络或凭据。"""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum, auto
from pathlib import Path

from mangaproof.update.checksum import normalize_sha256
from mangaproof.update.models import CheckOutcome, CheckResult, DownloadedPackage, ReleaseInfo


class UpdatePhase(Enum):
    IDLE = auto()
    CHECKING = auto()
    UNSUPPORTED = auto()
    UP_TO_DATE = auto()
    AVAILABLE = auto()
    DOWNLOADING = auto()
    READY = auto()
    CLEARING = auto()


class PackageAction(Enum):
    """右侧按钮的点击结果。缺 CDK 时仍允许点击以显示填写提示。"""

    DISABLED = auto()
    SOURCE_RUN = auto()
    STALE = auto()
    NEEDS_CDK = auto()
    DOWNLOAD = auto()
    INSTALL = auto()

    @property
    def enabled(self) -> bool:
        return self in (self.NEEDS_CDK, self.DOWNLOAD, self.INSTALL)


@dataclass(frozen=True)
class UpdateSelection:
    """只有分支、渠道决定检查结果是否仍然有效。"""

    branch: str
    channel: str


class UpdateSession:
    """由同一个会话判断按钮状态及执行条件。失败的配置提交不触发状态迁移。"""

    def __init__(self, *, source_run: bool, android: bool):
        self.source_run = source_run
        self.android = android
        self._phase = UpdatePhase.IDLE
        self._selection: UpdateSelection | None = None
        self._result: CheckResult | None = None
        self._package: DownloadedPackage | None = None

    @property
    def phase(self) -> UpdatePhase:
        return self._phase

    @property
    def package(self) -> DownloadedPackage | None:
        return self._package

    @property
    def busy(self) -> bool:
        return self.phase in (
            UpdatePhase.CHECKING, UpdatePhase.DOWNLOADING, UpdatePhase.CLEARING,
        )

    @property
    def can_clear(self) -> bool:
        return not self.android and not self.busy

    def start_check(self, selection: UpdateSelection) -> bool:
        if self.busy:
            return False
        self._phase = UpdatePhase.CHECKING
        self._selection = selection
        self._result = None
        self._package = None
        return True

    def finish_check(self, outcome: CheckOutcome) -> bool:
        if self.phase is not UpdatePhase.CHECKING:
            return False
        self._result = outcome.result
        if self._result is None:
            self._phase = UpdatePhase.UNSUPPORTED
        elif self._result.has_update:
            self._phase = UpdatePhase.AVAILABLE
        else:
            self._phase = UpdatePhase.UP_TO_DATE
        return True

    def fail_check(self) -> bool:
        if self.phase is not UpdatePhase.CHECKING:
            return False
        self._phase = UpdatePhase.IDLE
        self._selection = None
        return True

    def stale(self, selection: UpdateSelection) -> bool:
        return (
            self.phase in (UpdatePhase.AVAILABLE, UpdatePhase.READY)
            and selection != self._selection
        )

    def package_action(
        self, selection: UpdateSelection, *, has_cdk: bool,
    ) -> PackageAction:
        if self.source_run:
            return PackageAction.SOURCE_RUN
        if self.stale(selection):
            return PackageAction.STALE
        if self.phase is UpdatePhase.READY:
            return PackageAction.INSTALL
        if self.phase is not UpdatePhase.AVAILABLE:
            return PackageAction.DISABLED
        if selection.channel == "mirrorchyan" and not has_cdk:
            return PackageAction.NEEDS_CDK
        return PackageAction.DOWNLOAD

    def start_download(
        self, selection: UpdateSelection, *, has_cdk: bool,
    ) -> ReleaseInfo | None:
        action = self.package_action(selection, has_cdk=has_cdk)
        if action is not PackageAction.DOWNLOAD or self._result is None:
            return None
        self._phase = UpdatePhase.DOWNLOADING
        return self._result.release

    def fail_download(self) -> bool:
        """取消和失败都保留检查结果，允许修改代理等设置后重试。"""
        if self.phase is not UpdatePhase.DOWNLOADING:
            return False
        self._phase = UpdatePhase.AVAILABLE
        return True

    def finish_download(self, path: Path, sha256: str) -> bool:
        """兼容仅能提供路径和摘要的下载方。"""
        return self.finish_package(DownloadedPackage(path, sha256))

    def finish_package(self, package: DownloadedPackage) -> bool:
        if self.phase is not UpdatePhase.DOWNLOADING:
            return False
        self._package = replace(package, sha256=normalize_sha256(package.sha256))
        self._phase = UpdatePhase.READY
        return True

    def start_clear(self) -> bool:
        if not self.can_clear:
            return False
        self._phase = UpdatePhase.CLEARING
        self._package = None
        return True

    def finish_clear(self) -> bool:
        """部分清理也可能删掉更新包。返回是否应提示已有结果作废。"""
        if self.phase is not UpdatePhase.CLEARING:
            return False
        had_result = self._result is not None
        self._phase = UpdatePhase.IDLE
        self._selection = None
        self._result = None
        return had_result
