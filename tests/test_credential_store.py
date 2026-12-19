# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""在内存中覆盖系统凭据库边界，禁止请求真实后端。"""

import logging

import pytest

from mangaproof.config.settings import PoprakoSettings, UpdateSettings
from mangaproof.poprako import credentials
from mangaproof.update import cdk_store
from mangaproof.utils import credential_store
from mangaproof.utils.platform import PlatformFacts, use_platform
from tests.credential_backend import MemoryKeyring


def test_error_is_distinct_from_missing_or_empty_entry():
    ring = MemoryKeyring()
    store = credential_store.CredentialStore(ring)
    missing = store.read("service", "key")
    assert not missing.failed and missing.value is None
    assert store.remove("service", "key")
    assert store.write_verified("service", "key", "")
    assert store.read("service", "key").value == ""
    ring.fail.add("get")
    assert store.read("service", "key").failed
    assert not store.remove("service", "key")


@pytest.mark.parametrize("operation", ["get", "set", "delete"])
def test_plugin_failures_never_log_exception_or_secret(operation, caplog):
    caplog.set_level(logging.DEBUG)
    ring = MemoryKeyring()
    store = credential_store.CredentialStore(ring)
    service, key, secret = "service", "sensitive-key", "private-value"
    ring.store[service, key] = secret
    assert secret not in repr(store.read(service, key))
    ring.fail.add(operation)
    if operation == "delete":
        assert not store.remove(service, key)
    else:
        assert not store.write_verified(service, key, secret)
    assert caplog.records
    assert all(data not in caplog.text for data in (key, secret, "secret-backend-error"))
    assert all(record.exc_info is None for record in caplog.records)


def test_probe_attempts_cleanup_even_if_write_raises_after_storing():
    class Interrupted(MemoryKeyring):
        def set_password(self, service, key, value):
            super().set_password(service, key, value)
            raise RuntimeError(value)

    ring = Interrupted()
    assert not credential_store.CredentialStore(ring).probe("service", "probe")
    assert not ring.store


def test_android_skips_desktop_backend_even_when_injected(monkeypatch):
    def unexpected():
        pytest.fail("Android 不应加载桌面凭据库")

    monkeypatch.setattr(credential_store, "desktop_keyring", unexpected)
    ring = MemoryKeyring()
    with use_platform(PlatformFacts("linux", "arm64", qt_os_type="Android")):
        assert not credentials.keyring_available()
        assert not cdk_store.keyring_available()
        assert cdk_store.credential_rollback()()
        update = UpdateSettings()
        assert cdk_store.save_cdk(update, "cdk", backend=ring) == cdk_store.STORED_IN_SETTINGS
        assert not cdk_store.migrate_plaintext_cdk(update, backend=ring)
        assert cdk_store.load_cdk(update) == "cdk"
        account = PoprakoSettings()
        assert credentials.save_token(account, "token", backend=ring) == credentials.STORE_SETTINGS
        assert not credentials.migrate_plaintext(account, backend=ring)
        assert credentials.load_token(account) == "token"
        assert not ring.calls
