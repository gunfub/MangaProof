# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""更新流程规则，无 Qt、网络和文件操作。"""

from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from mangaproof.update.models import CheckOutcome, CheckResult, ReleaseInfo
from mangaproof.update.session import (
    DownloadedPackage,
    PackageAction,
    UpdatePhase,
    UpdateSelection,
    UpdateSession,
)
from mangaproof.update.version import AppVersion

STABLE = UpdateSelection("stable", "r2")
BETA = UpdateSelection("beta", "r2")
GITHUB = UpdateSelection("stable", "github")
MIRROR = UpdateSelection("stable", "mirrorchyan")
RELEASE = ReleaseInfo(version=AppVersion.parse("2.0.0"), version_name="v2.0.0")
NEW = CheckOutcome("ok", CheckResult(AppVersion.parse("1.0.0"), RELEASE))
PACKAGE = Path("update.zip")
DIGEST = "ab" * 32


@pytest.fixture
def session():
    return UpdateSession(source_run=False, android=False)


def test_check_outcome_cannot_change_after_delivery():
    with pytest.raises(FrozenInstanceError):
        NEW.notice = "overwritten"
    with pytest.raises(ValueError):
        CheckOutcome("ok")
    with pytest.raises(ValueError):
        CheckOutcome("unsupported", NEW.result)


@pytest.mark.parametrize(("outcome", "phase"), [
    (CheckOutcome("unsupported"), UpdatePhase.UNSUPPORTED),
    (CheckOutcome("ok", CheckResult(RELEASE.version, RELEASE)), UpdatePhase.UP_TO_DATE),
    (NEW, UpdatePhase.AVAILABLE),
])
def test_check_results_and_recheck_failure(session, outcome, phase):
    assert session.start_check(STABLE)
    assert session.phase is UpdatePhase.CHECKING
    assert session.busy and not session.can_clear
    assert not session.start_check(BETA) and not session.start_clear()
    assert not session.start_download(STABLE, has_cdk=True)
    assert session.finish_check(outcome)
    assert session.phase is phase and not session.busy
    assert session.package_action(STABLE, has_cdk=False).enabled == (outcome == NEW)
    assert session.start_check(STABLE)
    assert session.fail_check()
    assert session.phase is UpdatePhase.IDLE and not session.busy
    assert session.package_action(STABLE, has_cdk=False) is PackageAction.DISABLED


@pytest.mark.parametrize("changed", [BETA, GITHUB])
def test_selection_can_be_restored_before_download_or_install(session, changed):
    session.start_check(STABLE)
    session.finish_check(NEW)
    assert session.stale(changed)
    assert session.package_action(changed, has_cdk=True) is PackageAction.STALE
    assert session.start_download(changed, has_cdk=True) is None
    assert not session.stale(STABLE)
    assert session.start_download(STABLE, has_cdk=False) == RELEASE
    assert session.finish_download(PACKAGE, DIGEST)
    assert session.package_action(changed, has_cdk=False) is PackageAction.STALE
    assert session.package_action(STABLE, has_cdk=False) is PackageAction.INSTALL


def test_mirror_cdk_is_required_only_for_download(session):
    session.start_check(MIRROR)
    session.finish_check(NEW)
    action = session.package_action(MIRROR, has_cdk=False)
    assert action is PackageAction.NEEDS_CDK and action.enabled
    assert session.start_download(MIRROR, has_cdk=False) is None
    assert session.start_download(MIRROR, has_cdk=True) == RELEASE
    assert session.finish_download(PACKAGE, DIGEST)
    assert session.package_action(MIRROR, has_cdk=False) is PackageAction.INSTALL


def test_retry_preserves_release_and_recheck_invalidates_package(session):
    session.start_check(STABLE)
    session.finish_check(NEW)
    assert session.start_download(STABLE, has_cdk=False) == RELEASE
    assert session.busy and not session.can_clear
    assert not session.start_check(BETA) and not session.start_clear()
    assert session.start_download(STABLE, has_cdk=False) is None
    assert session.fail_download()
    assert session.phase is UpdatePhase.AVAILABLE and not session.busy
    assert session.package is None
    assert session.start_download(STABLE, has_cdk=False) == RELEASE
    with pytest.raises(ValueError):
        session.finish_download(PACKAGE, "")
    assert session.package is None
    assert session.finish_download(PACKAGE, DIGEST)
    assert session.package == DownloadedPackage(PACKAGE, DIGEST)
    assert session.phase is UpdatePhase.READY
    assert session.start_check(BETA)
    assert session.package is None


@pytest.mark.parametrize("downloaded", [True, False])
def test_clear_drops_only_existing_results_and_blocks_new_actions(session, downloaded):
    assert session.start_clear() and not session.finish_clear()
    session.start_check(STABLE)
    session.finish_check(NEW)
    if downloaded:
        session.start_download(STABLE, has_cdk=False)
        session.finish_download(PACKAGE, DIGEST)

    assert session.start_clear()
    assert session.phase is UpdatePhase.CLEARING
    assert session.busy and session.package is None
    assert not session.start_clear() and not session.start_check(BETA)
    assert session.package_action(STABLE, has_cdk=False) is PackageAction.DISABLED
    assert session.finish_clear()
    assert session.phase is UpdatePhase.IDLE and not session.busy
    assert session.start_download(STABLE, has_cdk=False) is None


def test_out_of_order_results_cannot_grant_installation(session):
    assert not session.finish_check(NEW)
    assert not session.fail_download()
    assert not session.finish_download(PACKAGE, DIGEST)
    assert session.package is None
    session.start_check(STABLE)
    session.finish_check(NEW)
    session.start_download(STABLE, has_cdk=False)
    assert not session.fail_check()
    assert not session.finish_check(CheckOutcome("unsupported"))
    assert session.phase is UpdatePhase.DOWNLOADING


def test_source_can_check_only():
    session = UpdateSession(source_run=True, android=False)
    session.start_check(STABLE)
    session.finish_check(NEW)
    assert session.phase is UpdatePhase.AVAILABLE
    action = session.package_action(STABLE, has_cdk=True)
    assert action is PackageAction.SOURCE_RUN and not action.enabled
    assert session.start_download(STABLE, has_cdk=True) is None


def test_android_can_download_but_cannot_clear():
    session = UpdateSession(source_run=False, android=True)
    assert not session.can_clear and not session.start_clear()
    session.start_check(STABLE)
    session.finish_check(NEW)
    assert session.start_download(STABLE, has_cdk=False) == RELEASE
    session.finish_download(PACKAGE, DIGEST)
    assert not session.start_clear()
    assert session.package_action(STABLE, has_cdk=False) is PackageAction.INSTALL
