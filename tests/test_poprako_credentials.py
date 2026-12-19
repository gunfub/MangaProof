# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""Poprako 令牌存取单测（需求 §5.3、§12.5；设计文档 §13）。

向公开接口注入内存后端，覆盖以下行为。

- keyring 可用 → 只写 keyring，settings.json 明文字段被清空；
- keyring 不可用（Android / 未安装 / 后端报错）→ 回退明文；
- 空值即清除、两处都删；
- 明文迁移成功/失败两条路径（失败必须保留明文，绝不禁用登录）。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

from mangaproof.poprako import credentials  # noqa: E402
from tests.credential_backend import MemoryKeyring  # noqa: E402

pytestmark = pytest.mark.usefixtures("no_keyring")


class _Settings:
    """``PoprakoSettings`` 的轻量桩：本模块只要求一个可读写 ``token``。"""

    def __init__(self, token: str = ""):
        self.token = token


@pytest.fixture
def ring():
    return MemoryKeyring()


@pytest.mark.parametrize("keyring", [True, False])
def test_token_uses_the_same_server_as_requests(keyring):
    from mangaproof.config.settings import PoprakoSettings
    from mangaproof.poprako.client import PoprakoClient

    ring = MemoryKeyring() if keyring else None
    base = "https://example.test/Api/v1"
    settings = PoprakoSettings(base_url=f"  {base}/// ")
    with PoprakoClient(settings.base_url) as client:
        assert client.base_url == base
        credentials.save_token(settings, "tok", backend=ring)
        settings.base_url = client.base_url
    assert credentials.load_token(settings, backend=ring) == "tok"
    settings.base_url = base.lower()
    assert not credentials.load_token(settings, backend=ring)


# ---------------------------------------------------------------- keyring 可用


def test_save_token_goes_to_keyring_and_clears_plaintext(ring):
    settings = _Settings()

    location = credentials.save_token(settings, "tok-1", backend=ring)

    assert location == credentials.STORE_KEYRING
    assert settings.token == "", "keyring 可用时明文必须清空"
    assert ring.store[(credentials.KEYRING_SERVICE, credentials.KEYRING_USERNAME)] == "tok-1"
    assert credentials.load_token(settings, backend=ring) == "tok-1"


def test_load_prefers_keyring_over_stale_plaintext(ring):
    ring.store[(credentials.KEYRING_SERVICE, credentials.KEYRING_USERNAME)] = "from-keyring"
    settings = _Settings(token="stale-plain")

    assert credentials.load_token(settings, backend=ring) == "from-keyring"


def test_clear_token_removes_both_copies(ring):
    settings = _Settings(token="plain")
    ring.store[(credentials.KEYRING_SERVICE, credentials.KEYRING_USERNAME)] = "plain"

    credentials.clear_token(settings, backend=ring)

    assert settings.token == ""
    assert (credentials.KEYRING_SERVICE, credentials.KEYRING_USERNAME) not in ring.store


def test_save_empty_value_clears_and_reports_nowhere(ring):
    settings = _Settings(token="old")

    assert credentials.save_token(settings, "   ", backend=ring) == credentials.STORE_NOWHERE
    assert settings.token == ""


def test_save_strips_surrounding_whitespace(ring):
    settings = _Settings()

    assert credentials.save_token(settings, "  tok-1  ", backend=ring) == credentials.STORE_KEYRING
    assert credentials.load_token(settings, backend=ring) == "tok-1"


# ---------------------------------------------------------------- keyring 不可用


def test_without_keyring_token_falls_back_to_plaintext():
    settings = _Settings()

    location = credentials.save_token(settings, "tok-1")

    assert location == credentials.STORE_SETTINGS
    assert settings.token == "tok-1"
    assert credentials.load_token(settings) == "tok-1"


def test_keyring_write_failure_falls_back_to_plaintext(ring):
    ring.fail.add("set")
    settings = _Settings()

    location = credentials.save_token(settings, "tok-1", backend=ring)

    assert location == credentials.STORE_SETTINGS
    assert settings.token == "tok-1"


def test_keyring_silently_dropping_value_falls_back_to_plaintext(ring):
    """写进去但读不回来（某些后端的行为）也算不可用。"""
    ring.ignore.add("set")
    settings = _Settings()

    assert credentials.save_token(settings, "tok-1", backend=ring) == credentials.STORE_SETTINGS
    assert settings.token == "tok-1"


# ---------------------------------------------------------------- 可用性探测


def test_keyring_available_probes_and_cleans_up(ring):
    assert credentials.keyring_available(backend=ring) is True
    assert ("set", credentials.KEYRING_SERVICE, "__mangaproof_poprako_probe__") in ring.calls
    assert ("delete", credentials.KEYRING_SERVICE, "__mangaproof_poprako_probe__") in ring.calls
    assert not any("probe" in username for _service, username in ring.store)


def test_keyring_available_false_when_module_missing():
    assert credentials.keyring_available() is False


def test_keyring_available_false_when_probe_raises(ring):
    ring.fail.add("set")
    assert credentials.keyring_available(backend=ring) is False


def test_probe_refuses_a_backend_that_cannot_delete(ring):
    ring.fail.add("delete")
    assert not credentials.keyring_available(backend=ring)


def test_plaintext_fallback_preserves_another_accounts_published_token(ring):
    from mangaproof.config.settings import PoprakoSettings

    other = PoprakoSettings(base_url="https://other.example.test")
    assert credentials.save_token(other, "other-token", backend=ring) == credentials.STORE_KEYRING
    ring.ignore.add("set")
    current = PoprakoSettings()
    assert credentials.save_token(current, "my-token", backend=ring) == credentials.STORE_SETTINGS
    assert credentials.load_token(current, backend=ring) == "my-token"
    assert credentials.load_token(other, backend=ring) == "other-token"


@pytest.mark.parametrize("binding", ["unreadable", "empty", "another-server"])
def test_legacy_settings_reject_unverified_binding(ring, binding):
    from mangaproof.config.settings import PoprakoSettings

    server = PoprakoSettings(base_url="https://other.example.test")
    credentials.save_token(server, "other-token", backend=ring)
    key = "poprako_token_binding"
    if binding == "unreadable":
        ring.fail.add(("get", key))
    elif binding == "empty":
        ring.store[credentials.KEYRING_SERVICE, key] = ""
    assert credentials.load_token(PoprakoSettings(), backend=ring) == ""
    assert credentials.load_token(_Settings(), backend=ring) == ""


def test_restore_interrupted_publication_after_failed_retry(ring):
    from dataclasses import replace

    from mangaproof.config.settings import PoprakoSettings

    current = PoprakoSettings()
    ring.fail.add(("set", credentials.KEYRING_USERNAME))
    assert credentials.commit_token(current, "staged", lambda: True, backend=ring)
    assert not current.token
    assert not credentials.commit_token(replace(current), "staged", lambda: False, backend=ring)
    assert credentials.load_token(current, backend=ring) == "staged"


def test_unencodable_published_token_does_not_block_staged_token(ring, caplog):
    from mangaproof.config.settings import PoprakoSettings

    current = PoprakoSettings()
    ring.fail.add(("set", credentials.KEYRING_USERNAME))
    assert credentials.commit_token(current, "staged", lambda: True, backend=ring)
    ring.store[credentials.KEYRING_SERVICE, credentials.KEYRING_USERNAME] = "private-\ud800"
    assert credentials.load_token(current, backend=ring) == "staged"
    assert not credentials.load_token(PoprakoSettings(), backend=ring)
    assert "private-" not in caplog.text


# ---------------------------------------------------------------- 明文迁移


def test_migrate_plaintext_moves_token_into_keyring(ring):
    settings = _Settings(token="tok-plain")

    assert credentials.migrate_plaintext(settings, backend=ring) is True
    assert settings.token == ""
    assert ring.store[(credentials.KEYRING_SERVICE, credentials.KEYRING_USERNAME)] == "tok-plain"


def test_migrate_plaintext_noop_without_plaintext(ring):
    settings = _Settings()
    assert credentials.migrate_plaintext(settings, backend=ring) is False
    assert ring.calls == []


def test_migrate_plaintext_keeps_plaintext_when_keyring_missing():
    settings = _Settings(token="tok-plain")

    assert credentials.migrate_plaintext(settings) is False
    assert settings.token == "tok-plain", "keyring 不可用时明文必须保留（登录不能被卡死）"


def test_migrate_plaintext_keeps_plaintext_when_write_is_lost(ring):
    ring.ignore.add("set")
    settings = _Settings(token="tok-plain")

    assert credentials.migrate_plaintext(settings, backend=ring) is False
    assert settings.token == "tok-plain"


@pytest.mark.parametrize("fail", ["set", "get"])
def test_migrate_plaintext_survives_backend_errors(ring, fail: str):
    ring.fail.add(fail)
    settings = _Settings(token="tok-plain")

    assert credentials.migrate_plaintext(settings, backend=ring) is False
    assert settings.token == "tok-plain"
