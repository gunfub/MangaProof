# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""更新凭证（MirrorChyan CDK / GitHub Token）的存取测试。

覆盖需求 §14/§15 的存储策略，以及 2026-10-20 追加的一条：

- 界面上把凭证**清空并保存**时，keyring 条目与 settings.json 明文都要删干净。
  只清明文不删 keyring 的话，下次打开更新页会把旧值读回来
  （"清掉了、重开又出现"）。

向公开接口注入内存后端，不读取系统凭据库。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

from mangaproof.config.settings import UpdateSettings  # noqa: E402
from mangaproof.update import cdk_store  # noqa: E402
from tests.credential_backend import MemoryKeyring  # noqa: E402

pytestmark = pytest.mark.usefixtures("no_keyring")

SERVICE = cdk_store.KEYRING_SERVICE


@pytest.fixture
def ring():
    return MemoryKeyring()


# --- 正常存取 ----------------------------------------------------------------

def test_save_cdk_goes_to_keyring_and_clears_plaintext(ring):
    draft = UpdateSettings(cdk="OLD")
    assert cdk_store.save_cdk(draft, "NEW-CDK", backend=ring) == cdk_store.STORED_IN_KEYRING
    assert ring.store[(SERVICE, cdk_store.KEYRING_USERNAME)] == "NEW-CDK"
    assert draft.cdk == "", "写进 keyring 后明文必须清空（需求 §14）"
    assert cdk_store.load_cdk(draft, backend=ring) == "NEW-CDK"


def test_save_github_token_uses_its_own_keyring_slot(ring):
    draft = UpdateSettings()
    assert cdk_store.save_github_token(draft, "ghp_1", backend=ring) == cdk_store.STORED_IN_KEYRING
    assert ring.store[(SERVICE, cdk_store.KEYRING_USERNAME_GITHUB_TOKEN)] == "ghp_1"
    assert draft.github_token == ""
    assert cdk_store.load_github_token(draft, backend=ring) == "ghp_1"


def test_credentials_do_not_shadow_each_other(ring):
    """CDK 与 Token 是两个独立条目：存一个不能把另一个挤掉。"""
    draft = UpdateSettings()
    cdk_store.save_cdk(draft, "CDK-1", backend=ring)
    cdk_store.save_github_token(draft, "ghp_1", backend=ring)
    assert cdk_store.load_cdk(draft, backend=ring) == "CDK-1"
    assert cdk_store.load_github_token(draft, backend=ring) == "ghp_1"


def test_credential_rollback_restores_deleted_and_new_entries(ring):
    draft = UpdateSettings()
    cdk_store.save_cdk(draft, "old-cdk", backend=ring)
    restore = cdk_store.credential_rollback(backend=ring)
    cdk_store.clear_cdk(draft, backend=ring)
    cdk_store.save_github_token(draft, "new-token", backend=ring)
    assert restore()
    assert cdk_store.load_cdk(draft, backend=ring) == "old-cdk"
    assert cdk_store.load_github_token(draft, backend=ring) == ""


def test_rollback_preserves_unknown_entry_and_restores_readable_entry(ring):
    cdk = (SERVICE, cdk_store.KEYRING_USERNAME)
    token = (SERVICE, cdk_store.KEYRING_USERNAME_GITHUB_TOKEN)
    ring.store[cdk] = "unknown"
    ring.store[token] = "saved"
    ring.fail.add(("get", cdk_store.KEYRING_USERNAME))
    restore = cdk_store.credential_rollback(backend=ring)
    ring.fail.clear()
    ring.store[token] = "new"
    assert not restore()
    assert ring.store == {cdk: "unknown", token: "saved"}


@pytest.mark.parametrize("operation", ["set", "delete"])
def test_rollback_reports_failed_verification_and_restores_other_entry(ring, operation):
    cdk = (SERVICE, cdk_store.KEYRING_USERNAME)
    token = (SERVICE, cdk_store.KEYRING_USERNAME_GITHUB_TOKEN)
    if operation == "set":
        ring.store[cdk] = "old"
    restore = cdk_store.credential_rollback(backend=ring)
    ring.store.update({cdk: "changed", token: "changed"})
    ring.ignore.add((operation, cdk_store.KEYRING_USERNAME))
    assert not restore()
    assert ring.store == {cdk: "changed"}


# --- 清空（2026-10-20 的核心约定） -------------------------------------------

def test_clearing_cdk_removes_keyring_entry_and_plaintext(ring):
    draft = UpdateSettings(cdk="PLAINTEXT")
    ring.store[(SERVICE, cdk_store.KEYRING_USERNAME)] = "OLD-IN-KEYRING"

    assert cdk_store.save_cdk(draft, "", backend=ring) == cdk_store.STORED_NOWHERE
    assert (SERVICE, cdk_store.KEYRING_USERNAME) not in ring.store, \
        "keyring 条目必须删掉，否则下次会被读回来"
    assert draft.cdk == "", "settings.json 明文也必须清掉"
    assert cdk_store.load_cdk(draft, backend=ring) == ""


def test_clearing_token_removes_keyring_entry_and_plaintext(ring):
    draft = UpdateSettings(github_token="PLAINTEXT")
    ring.store[(SERVICE, cdk_store.KEYRING_USERNAME_GITHUB_TOKEN)] = "OLD-IN-KEYRING"

    assert cdk_store.save_github_token(draft, "", backend=ring) == cdk_store.STORED_NOWHERE
    assert (SERVICE, cdk_store.KEYRING_USERNAME_GITHUB_TOKEN) not in ring.store
    assert draft.github_token == ""
    assert cdk_store.load_github_token(draft, backend=ring) == ""


def test_clearing_without_keyring_does_not_raise():
    """keyring 根本不可用时，清空也必须安静成功（Android / 无桌面会话）。"""
    draft = UpdateSettings(cdk="X", github_token="Y")
    assert cdk_store.save_cdk(draft, "") == cdk_store.STORED_NOWHERE
    assert cdk_store.save_github_token(draft, "") == cdk_store.STORED_NOWHERE
    assert draft.cdk == "" and draft.github_token == ""


def test_clear_helpers_are_equivalent():
    draft = UpdateSettings(cdk="X", github_token="Y")
    cdk_store.clear_cdk(draft)
    cdk_store.clear_github_token(draft)
    assert draft.cdk == "" and draft.github_token == ""


# --- 回退 --------------------------------------------------------------------

def test_without_keyring_values_land_in_settings():
    draft = UpdateSettings()
    assert cdk_store.save_github_token(draft, " ghp_x ") == cdk_store.STORED_IN_SETTINGS
    assert draft.github_token == "ghp_x", "两端空白要被 strip 掉"
    assert cdk_store.load_github_token(draft) == "ghp_x"


def test_keyring_write_failure_falls_back_and_drops_stale_entry(ring):
    """keyring 能读不能写时：写明文，并把旧条目删掉。

    否则 ``_load_secret`` 会继续读到 keyring 里的旧值，把这次刚写进
    settings.json 的新值盖掉 —— 表现为"保存了但没生效"。
    """
    ring.store[SERVICE, cdk_store.KEYRING_USERNAME_GITHUB_TOKEN] = "STALE"
    ring.fail.add("set")

    draft = UpdateSettings()
    assert cdk_store.save_github_token(draft, "ghp_new", backend=ring) == cdk_store.STORED_IN_SETTINGS
    assert draft.github_token == "ghp_new"
    assert (SERVICE, cdk_store.KEYRING_USERNAME_GITHUB_TOKEN) not in ring.store
    assert cdk_store.load_github_token(draft, backend=ring) == "ghp_new"


def test_load_prefers_keyring_over_plaintext(ring):
    ring.store[(SERVICE, cdk_store.KEYRING_USERNAME_GITHUB_TOKEN)] = "FROM-KEYRING"
    draft = UpdateSettings(github_token="FROM-FILE")
    assert cdk_store.load_github_token(draft, backend=ring) == "FROM-KEYRING"


def test_opening_legacy_settings_cannot_migrate_stale_plaintext_over_keyring(ring):
    ring.store[SERVICE, cdk_store.KEYRING_USERNAME] = "current-cdk"
    ring.store[SERVICE, cdk_store.KEYRING_USERNAME_GITHUB_TOKEN] = "current-token"
    settings = UpdateSettings.from_dict({"mirrorchyan_cdk": "old-cdk", "github_token": "old-token"})
    assert not cdk_store.migrate_plaintext_cdk(settings, backend=ring)
    assert cdk_store.load_cdk(settings, backend=ring) == "current-cdk"
    assert cdk_store.load_github_token(settings, backend=ring) == "current-token"


def test_newer_plaintext_and_clear_stay_authoritative_until_replaced(ring):
    ring.store[SERVICE, cdk_store.KEYRING_USERNAME] = "stale-cdk"
    ring.store[SERVICE, cdk_store.KEYRING_USERNAME_GITHUB_TOKEN] = "stale-token"
    ring.fail.update({"set", "delete"})
    draft = UpdateSettings()
    cdk_store.save_cdk(draft, "new-cdk", backend=ring)
    cdk_store.clear_github_token(draft, backend=ring)
    reopened = UpdateSettings.from_dict(draft.to_dict())
    ring.fail.clear()
    assert cdk_store.load_cdk(reopened, backend=ring) == "new-cdk"
    assert cdk_store.load_github_token(reopened, backend=ring) == ""
    assert cdk_store.migrate_plaintext_cdk(reopened, backend=ring)
    cdk_store.save_github_token(reopened, "new-token", backend=ring)
    saved = UpdateSettings.from_dict(reopened.to_dict())
    assert not saved.cdk and not saved.github_token
    assert cdk_store.load_cdk(saved, backend=ring) == "new-cdk"
    assert cdk_store.load_github_token(saved, backend=ring) == "new-token"


@pytest.mark.parametrize("failure", ["unreadable", "ignored", "raises"])
def test_failed_commit_restores_writable_entry_without_losing_other_secret(ring, failure, caplog):
    cdk = (SERVICE, cdk_store.KEYRING_USERNAME)
    token = (SERVICE, cdk_store.KEYRING_USERNAME_GITHUB_TOKEN)
    ring.store.update({cdk: "old-cdk", token: "old-token"})
    if failure == "unreadable":
        ring.fail.add(("get", cdk_store.KEYRING_USERNAME))
    elif failure == "ignored":
        ring.ignore.add(("set", cdk_store.KEYRING_USERNAME))
    else:
        ring.fail.add(("set", cdk_store.KEYRING_USERNAME))

    def fail():
        raise RuntimeError("private-error")

    result = cdk_store.commit_credentials(
        UpdateSettings(), "new-cdk", "new-token", fail, backend=ring,
    )
    assert result == cdk_store.CommitStatus.SAVE_FAILED
    assert ring.store == {cdk: "old-cdk", token: "old-token"}
    assert ("set", *token) in ring.calls
    assert ("delete", *cdk) not in ring.calls
    assert "private-error" not in caplog.text


def test_silently_lost_write_cannot_mask_the_plaintext_fallback(ring):
    ring.store[SERVICE, cdk_store.KEYRING_USERNAME] = "stale-cdk"
    ring.ignore.add("set")
    draft = UpdateSettings()
    assert cdk_store.save_cdk(draft, "current-cdk", backend=ring) == cdk_store.STORED_IN_SETTINGS
    assert cdk_store.load_cdk(draft, backend=ring) == "current-cdk"


def test_probe_must_confirm_deletion_before_migrating(ring):
    ring.ignore.add("delete")
    draft = UpdateSettings(cdk="keep-plaintext")
    assert not cdk_store.migrate_plaintext_cdk(draft, backend=ring)
    assert draft.cdk == "keep-plaintext"
    assert (SERVICE, cdk_store.KEYRING_USERNAME) not in ring.store


@pytest.mark.parametrize("explicit", [True, False])
@pytest.mark.parametrize("failure", ["none", "set", "get", "silent"])
def test_migration_requires_verified_write_to_actual_entry(ring, explicit, failure):
    draft = UpdateSettings(cdk="saved-cdk", cdk_from_settings=explicit)
    if failure == "silent":
        ring.ignore.add(("set", cdk_store.KEYRING_USERNAME))
    elif failure != "none":
        ring.fail.add((failure, cdk_store.KEYRING_USERNAME))
    assert cdk_store.migrate_plaintext_cdk(draft, backend=ring) == (failure == "none")
    # 未标明优先级时，先确认凭据库中是否已有其他值。读取失败则跳过迁移。
    attempted = ("set", SERVICE, cdk_store.KEYRING_USERNAME) in ring.calls
    assert attempted == (explicit or failure != "get")
    assert all(service == SERVICE for service, key in ring.store)
    if failure == "none":
        assert not draft.cdk
        assert cdk_store.load_cdk(draft, backend=ring) == "saved-cdk"
    else:
        assert draft.cdk == "saved-cdk"


def test_successful_commit_only_removes_obsolete_entries_after_persist(ring):
    original = {
        (SERVICE, cdk_store.KEYRING_USERNAME): "old-cdk",
        (SERVICE, cdk_store.KEYRING_USERNAME_GITHUB_TOKEN): "old-token",
    }
    ring.store.update(original)
    ring.ignore.add("set")
    draft = UpdateSettings()
    saved = []

    def persist():
        saved.append((draft.to_dict(), ring.store.copy()))
        return True

    assert cdk_store.commit_credentials(
        draft, "new-cdk", "", persist, backend=ring,
    ) == cdk_store.CommitStatus.SAVED
    assert saved == [(draft.to_dict(), original)]
    assert not ring.store
    ring.store.update(original)
    reopened = UpdateSettings.from_dict(saved[0][0])
    assert cdk_store.load_cdk(reopened, backend=ring) == "new-cdk"
    assert cdk_store.load_github_token(reopened, backend=ring) == ""
