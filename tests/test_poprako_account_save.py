# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""离线验证同步窗口的登录地址、凭据与关闭重试。"""

import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QLineEdit, QListWidget, QMessageBox, QPushButton

from mangaproof.config.settings import SettingsManager
from mangaproof.poprako import credentials
from mangaproof.poprako.account import PoprakoAccount, clear_legacy_login, login as login_account
from mangaproof.poprako.errors import PoprakoAuthError, PoprakoForbiddenError, PoprakoNetworkError
from mangaproof.poprako.last_choice import LastChoiceStore
from mangaproof.poprako.models import AuthSession, User
from mangaproof.review.state import TaskState
from mangaproof.ui import poprako_dialog
from mangaproof.ui.poprako_jobs import PoprakoJobs
from mangaproof.ui.poprako_worker import CallWorker
from mangaproof.ui.widgets import ToggleSwitch
from mangaproof.utils.platform import PlatformFacts, use_platform
from tests.poprako_ui import start_and_wait


A = "https://a.example.test"
B = "https://b.example.test"


class Keyring:
    def __init__(self):
        self.store = {}
        self.fail = set()

    def set_password(self, service, key, value):
        if "set" in self.fail or ("publish" in self.fail and key == credentials.KEYRING_USERNAME):
            raise RuntimeError(f"secret-backend-error {value}")
        self.store[service, key] = value

    def get_password(self, service, key):
        if "get" in self.fail:
            raise RuntimeError("secret-backend-error")
        return self.store.get((service, key))

    def delete_password(self, service, key):
        if "delete" in self.fail:
            raise RuntimeError("secret-backend-error")
        self.store.pop((service, key), None)


def button(dialog, text):
    return next(b for b in dialog.findChildren(QPushButton) if b.text() == text)


def login(dialog):
    fields = dialog.findChildren(QLineEdit)
    next(field for field in fields if field.text() == A).setText(B)
    next(field for field in fields if "QQ" in field.placeholderText()).setText("222")
    password = next(field for field in fields if field.echoMode() == QLineEdit.EchoMode.Password)
    password.setText("only-for-login")
    button(dialog, "登录").click()


@pytest.fixture
def prompts(monkeypatch):
    """进入真实模态循环，按用例指定的按钮操作。未预期的弹窗一律取消。"""
    choices, seen = [], []
    execute = QMessageBox.exec

    def respond(box):
        def act():
            try:
                seen.append((
                    box.isVisible() and QApplication.activeModalWidget() is box,
                    box.text() + box.informativeText(),
                    box.defaultButton().text() if box.defaultButton() else "",
                ))
                choice = choices.pop(0) if choices else "esc"
                if choice == "esc":
                    QTest.keyClick(box, Qt.Key.Key_Escape)
                else:
                    button(box, choice).click()
            finally:
                if box.isVisible():
                    box.reject()

        QTimer.singleShot(0, box, act)
        return execute(box)

    monkeypatch.setattr(QMessageBox, "exec", respond)
    return choices, seen


@pytest.fixture
def account(tmp_path, monkeypatch, prompts):
    app = QApplication.instance() or QApplication([])
    ring = Keyring()
    monkeypatch.setitem(sys.modules, "keyring", ring)
    # 保留真实线程与信号，仅替换网络和密钥后端。
    monkeypatch.setattr(CallWorker, "start", start_and_wait)
    path = tmp_path / "settings.json"
    manager = SettingsManager(path)
    manager.settings.poprako.base_url = A
    manager.settings.poprako.user_id = "1"
    manager.settings.poprako.qid = "111"
    manager.settings.poprako.nickname = "111"
    assert manager.save()
    ring.store[credentials.KEYRING_SERVICE, credentials.KEYRING_USERNAME] = "secret-A"
    requests = []
    dialogs = []
    owners = set()
    faults = set()

    class Client:
        def __init__(self, base_url, proxy):
            if base_url == B and "construct" in faults:
                raise ValueError("secret-backend-error")
            self.base_url = base_url
            self.proxy = proxy
            self.token = ""

        def login(self, qid, password):
            requests.append(("login", self.base_url, self.token))
            if "bad-password" in faults:
                raise PoprakoAuthError()
            if "login" in faults:
                raise RuntimeError(f"secret-backend-error {password}")
            self.token = "secret-B"
            return AuthSession(token=self.token, user_id="" if "invalid-session" in faults else "2")

        def me(self):
            requests.append(("me", self.base_url, self.token))
            if "expired" in faults or (self.base_url == B and "expired-candidate" in faults):
                raise PoprakoAuthError()
            if "offline" in faults:
                raise PoprakoNetworkError()
            if "forbidden" in faults:
                raise PoprakoForbiddenError()
            if self.base_url == B and "verify" in faults:
                raise ConnectionError(f"secret-backend-error {self.token}")
            ident = "1" if self.base_url == A else "2"
            if self.base_url == B and "mismatch" in faults:
                ident = "1"
            if self.base_url == B and "missing" in faults:
                ident = ""
            return User(id=ident, qid=ident * 3, nickname=ident * 3, is_sadmin=False)

        def close(self):
            pass

        def my_teams(self):
            if "expired" in faults:
                raise PoprakoAuthError()
            return []

    def open_dialog(with_task=False, *, current=None, jobs=None, show=True):
        current = current or SettingsManager(path)
        if jobs is not None:
            owners.add(jobs)
        dialog = poprako_dialog.PoprakoSyncDialog(
            TaskState() if with_task else None, tmp_path if with_task else None,
            current.settings, client_factory=Client,
            last_store=LastChoiceStore(tmp_path / "choices.json"),
            commit_settings=current.save, jobs=jobs,
        )
        dialogs.append(dialog)
        if show:
            dialog.show()
            app.processEvents()
        return dialog

    yield open_dialog, path, requests, ring, faults
    ring.fail.clear()
    for dialog in dialogs:
        if dialog.isVisible():
            dialog.reject()
        dialog.deleteLater()
        # processEvents 本身不会保证派发 DeferredDelete，避免留给下一轮嵌套事件循环。
        app.sendPostedEvents(dialog, QEvent.Type.DeferredDelete)
    for jobs in owners:
        assert jobs.wait_for_close()
        jobs.deleteLater()
        app.sendPostedEvents(jobs, QEvent.Type.DeferredDelete)
    app.processEvents()


def keep_login(dialog, checked):
    next(control for control in dialog.findChildren(ToggleSwitch) if control.isVisible()).setChecked(
        checked
    )


@pytest.mark.parametrize("plaintext", [False, True])
def test_expired_saved_login_is_cleared_and_not_retried(account, plaintext, monkeypatch):
    open_dialog, path, requests, ring, faults = account
    if plaintext:
        ring.store.clear()
        monkeypatch.setitem(sys.modules, "keyring", None)
        manager = SettingsManager(path)
        manager.settings.poprako.token = "secret-A"
        assert manager.save()
    faults.add("expired")
    dialog = open_dialog()
    assert "登录已失效，请重新登录" in dialog.findChild(QLabel, "syncStatus").text()
    assert not button(dialog, "退出登录").isEnabled()
    assert not credentials.load_token(SettingsManager(path).settings.poprako)
    assert not ring.store and "secret-A" not in path.read_text(encoding="utf-8")
    assert dialog.close()
    open_dialog()
    assert requests == [("me", A, "secret-A")]


@pytest.mark.parametrize("fault", ["bad-password", "expired-candidate", "offline", "forbidden"])
def test_failed_authentication_does_not_erase_another_token(account, fault):
    open_dialog, path, requests, ring, faults = account
    faults.add(fault)
    dialog = open_dialog()
    if fault in ("bad-password", "expired-candidate"):
        login(dialog)
        assert button(dialog, "退出登录").isEnabled()
        assert "登录失败" in dialog.findChild(QLabel, "syncStatus").text()
    assert dialog.close()
    faults.clear()
    requests.clear()
    open_dialog()
    assert requests == [("me", A, "secret-A")]


def test_expiration_while_writing_settings_fails_is_retryable(account):
    open_dialog, path, requests, ring, faults = account
    dialog = open_dialog(with_task=True)
    original = path.read_bytes()
    faults.add("expired")
    with patch.object(Path, "replace", side_effect=PermissionError("read only")):
        dialog.findChild(QListWidget, "syncNavGroup").setCurrentRow(0)
        assert "登录已失效" in dialog.findChild(QLabel, "syncStatus").text()
        assert not button(dialog, "退出登录").isEnabled()
        assert not dialog.close()
        assert dialog.isVisible() and path.read_bytes() == original
        assert credentials.load_token(SettingsManager(path).settings.poprako) == "secret-A"
    button(dialog, "重试并关闭").click()
    assert not dialog.isVisible() and not ring.store
    open_dialog()
    assert requests == [("me", A, "secret-A")]


def test_expired_uncommitted_login_does_not_remove_other_server_credentials(account):
    open_dialog, path, requests, ring, faults = account
    dialog = open_dialog(with_task=True)
    login(dialog)
    faults.add("expired")
    dialog.findChild(QListWidget, "syncNavGroup").setCurrentRow(0)
    assert not button(dialog, "退出登录").isEnabled()
    assert dialog.close()
    faults.clear()
    open_dialog()
    assert requests[-1] == ("me", A, "secret-A")


@pytest.mark.parametrize("logout, keep", [(True, True), (False, False), (True, False)])
def test_candidate_expiration_preserves_original_logout_and_retention_decision(
    account, logout, keep,
):
    open_dialog, path, requests, ring, faults = account
    current = SettingsManager(path)
    jobs = PoprakoJobs()
    dialog = open_dialog(with_task=True, current=current, jobs=jobs)
    if logout:
        button(dialog, "退出登录").click()
    keep_login(dialog, keep)
    login(dialog)
    assert requests[-1] == ("me", B, "secret-B")
    faults.add("expired")
    dialog.findChild(QListWidget, "syncNavGroup").setCurrentRow(0)
    assert not button(dialog, "退出登录").isEnabled()
    with patch.object(Path, "replace", side_effect=PermissionError("read only")):
        assert not dialog.close()
        assert credentials.load_token(SettingsManager(path).settings.poprako) == "secret-A"
    assert dialog.close()
    saved = SettingsManager(path).settings.poprako
    assert saved.base_url == A and saved.keep_signed_in is keep
    assert not credentials.load_token(saved) and not ring.store
    faults.clear()
    requests.clear()
    assert open_dialog(current=current, jobs=jobs).close()
    assert requests == ([] if logout else [("me", A, "secret-A")])
    jobs.shutdown()
    requests.clear()
    assert open_dialog().close()
    assert not requests


@pytest.mark.parametrize("temporary", [False, True])
def test_delayed_startup_cannot_send_replacement_credentials_to_original_server(
    account, temporary,
):
    open_dialog, path, requests, _, _ = account
    current = SettingsManager(path)
    jobs = PoprakoJobs()
    if temporary:
        first = open_dialog(current=current, jobs=jobs)
        keep_login(first, False)
        assert first.close()
    stale = open_dialog(current=current, jobs=jobs, show=False)
    other = open_dialog(current=current, jobs=jobs)
    login(other)
    assert other.close()
    requests.clear()
    stale.show()
    QApplication.processEvents()
    assert not requests and not button(stale, "退出登录").isEnabled()
    assert stale.close()
    assert open_dialog(current=current, jobs=jobs).close()
    assert requests == [("me", B, "secret-B")]
    jobs.shutdown()


@pytest.mark.parametrize("new_user", ["1", "2"])
def test_delayed_startup_rejects_replaced_temporary_login_on_same_server(account, new_user):
    open_dialog, path, requests, _, _ = account
    current = SettingsManager(path)
    jobs = PoprakoJobs()
    dialog = open_dialog(current=current, jobs=jobs)
    keep_login(dialog, False)
    assert dialog.close()
    stale = open_dialog(current=current, jobs=jobs, show=False)
    current.settings.poprako.user_id = new_user
    jobs.login_session.store(current.settings, "replacement")
    requests.clear()
    stale.show()
    QApplication.processEvents()
    assert not requests
    assert stale.close()
    assert jobs.login_session.restore(current.settings) == "replacement"
    jobs.shutdown()


def test_restore_cannot_load_old_login_onto_expired_candidate_connection(account):
    from types import SimpleNamespace

    _, path, _, _, _ = account
    current = SettingsManager(path)
    identity = PoprakoAccount(current.settings, lambda base, proxy: SimpleNamespace(
        token="", base_url=base, close=lambda: None,
        login=lambda qid, password: AuthSession("candidate", "2"),
        me=lambda: User("2", "222", "222", False),
    ))
    try:
        assert identity.restore()
        identity.accept_login(login_account(identity.begin_login(B), "222", "unused"))
        assert not identity.expire()
        assert not identity.restore()
        assert not identity.client.token
    finally:
        identity.close()


def test_expired_older_window_does_not_remove_replacement_credentials(account):
    open_dialog, path, requests, _, faults = account
    current = SettingsManager(path)
    old = open_dialog(with_task=True, current=current)
    other = open_dialog(current=current)
    login(other)
    assert other.close()
    faults.add("expired")
    old.findChild(QListWidget, "syncNavGroup").setCurrentRow(0)
    assert not button(old, "退出登录").isEnabled() and old.close()
    faults.clear()
    open_dialog()
    assert requests[-1] == ("me", B, "secret-B")


def test_failed_expiration_retry_cannot_replace_a_new_login(account):
    open_dialog, path, requests, _, faults = account
    current = SettingsManager(path)
    old = open_dialog(with_task=True, current=current)
    faults.add("expired")
    with patch.object(Path, "replace", side_effect=PermissionError("read only")):
        old.findChild(QListWidget, "syncNavGroup").setCurrentRow(0)
        assert not old.close()
    faults.clear()
    other = open_dialog(current=current)
    login(other)
    assert other.close()
    button(old, "重试并关闭").click()
    assert old.isVisible()
    assert "已更改" in old.findChild(QLabel, "syncStatus").text()
    button(old, "放弃设置并关闭").click()
    open_dialog()
    assert requests[-1] == ("me", B, "secret-B")


@pytest.mark.parametrize("new_login", [False, True])
def test_temporary_login_survives_only_within_application(account, prompts, new_login):
    open_dialog, path, requests, ring, faults = account
    current = SettingsManager(path)
    jobs = PoprakoJobs()
    dialog = open_dialog(current=current, jobs=jobs)
    keep_login(dialog, False)
    if new_login:
        ring.fail.add("set")
        login(dialog)
    assert dialog.close()
    assert not prompts[1]
    assert not credentials.load_token(SettingsManager(path).settings.poprako)
    assert not ring.store
    requests.clear()
    assert open_dialog(current=current, jobs=jobs).close()
    assert requests == [("me", B, "secret-B") if new_login else ("me", A, "secret-A")]
    jobs.shutdown()
    requests.clear()
    open_dialog(current=current, jobs=jobs)
    assert not requests


@pytest.mark.parametrize("change", ["base_url", "user_id", "settings"])
def test_temporary_login_scoped_to_profile_server_and_user(account, change):
    open_dialog, path, requests, _, _ = account
    current = SettingsManager(path)
    jobs = PoprakoJobs()
    dialog = open_dialog(current=current, jobs=jobs)
    keep_login(dialog, False)
    assert dialog.close()
    if change == "settings":
        current = SettingsManager(path)
    elif change == "user_id":
        current.settings.poprako.user_id = "2"
    else:
        current.settings.poprako.base_url = B
    requests.clear()
    assert open_dialog(current=current, jobs=jobs).close()
    assert not requests
    jobs.shutdown()


def test_temporary_login_is_published_only_after_successful_commit(account):
    open_dialog, path, requests, ring, _ = account
    current = SettingsManager(path)
    jobs = PoprakoJobs()
    dialog = open_dialog(current=current, jobs=jobs)
    keep_login(dialog, False)
    login(dialog)
    with patch.object(Path, "replace", side_effect=PermissionError("read only")):
        assert not dialog.close()
        assert credentials.load_token(SettingsManager(path).settings.poprako) == "secret-A"
        assert open_dialog(current=current, jobs=jobs).close()
        assert requests[-1] == ("me", A, "secret-A")
    assert dialog.close()
    assert not ring.store
    assert open_dialog(current=current, jobs=jobs).close()
    assert requests[-1] == ("me", B, "secret-B")
    jobs.shutdown()


def test_legacy_unchecked_login_is_not_sent_to_server(account):
    open_dialog, path, requests, ring, _ = account
    current = SettingsManager(path)
    current.settings.poprako.keep_signed_in = False
    # 同一份令牌在旧配置与凭据库中均有记录，能够确认清理对象。
    current.settings.poprako.token = "secret-A"
    assert current.save()
    assert open_dialog().close()
    assert not requests and not ring.store
    assert not credentials.load_token(SettingsManager(path).settings.poprako)


def test_legacy_unchecked_login_keeps_another_servers_bound_token(account):
    open_dialog, path, requests, _, _ = account
    other = SettingsManager(path.with_name("other.json"))
    other.settings.poprako.base_url = B
    credentials.save_token(other.settings.poprako, "other-token")
    current = SettingsManager(path)
    current.settings.poprako.keep_signed_in = False
    assert current.save()
    assert open_dialog().close()
    assert not requests
    assert credentials.load_token(other.settings.poprako) == "other-token"


@pytest.mark.parametrize("bound", [False, True])
@pytest.mark.parametrize("legacy_plaintext", ["", "old-plaintext"])
def test_legacy_cleanup_preserves_newer_account_on_same_server(account, bound, legacy_plaintext):
    _, path, _, ring, _ = account
    stale = SettingsManager(path)
    stale.settings.poprako.keep_signed_in = False
    stale.settings.poprako.token = legacy_plaintext
    assert stale.save()
    other = SettingsManager(path.with_name("other.json"))
    other.settings.poprako.base_url = A
    other.settings.poprako.user_id = "2"
    if bound:
        credentials.save_token(other.settings.poprako, "newer")
    else:
        ring.store[credentials.KEYRING_SERVICE, credentials.KEYRING_USERNAME] = "newer"
    original = ring.store.copy()
    assert clear_legacy_login(stale)
    local = SettingsManager(path).settings.poprako
    assert not local.token and not credentials.load_token(local)
    assert ring.store == original
    assert credentials.load_token(other.settings.poprako) == "newer"


def test_expired_temporary_token_is_not_restored_if_settings_write_fails(account):
    open_dialog, path, requests, _, faults = account
    current = SettingsManager(path)
    jobs = PoprakoJobs()
    dialog = open_dialog(current=current, jobs=jobs)
    keep_login(dialog, False)
    assert dialog.close()
    faults.add("expired")
    with patch.object(Path, "replace", side_effect=PermissionError("read only")):
        dialog = open_dialog(current=current, jobs=jobs)
        assert not button(dialog, "退出登录").isEnabled()
        if not dialog.close():
            button(dialog, "放弃设置并关闭").click()
    requests.clear()
    open_dialog(current=current, jobs=jobs)
    assert not requests
    jobs.shutdown()


def test_temporary_login_can_be_saved_after_reopening_with_consent(account, prompts):
    open_dialog, path, requests, ring, _ = account
    current = SettingsManager(path)
    jobs = PoprakoJobs()
    dialog = open_dialog(current=current, jobs=jobs)
    keep_login(dialog, False)
    assert dialog.close()
    ring.fail.add("set")
    dialog = open_dialog(current=current, jobs=jobs)
    keep_login(dialog, True)
    assert not dialog.close()
    assert not credentials.load_token(SettingsManager(path).settings.poprako)
    prompts[0].append("明文保存")
    assert dialog.close()
    jobs.shutdown()
    assert SettingsManager(path).settings.poprako.token == "secret-A"


@pytest.mark.parametrize("close", ["button", "esc", "window"])
def test_failed_switch_keeps_old_server_token_and_retries(account, close, caplog):
    open_dialog, path, requests, ring, _ = account
    dialog = open_dialog()
    original = path.read_bytes()
    original_keys = ring.store.copy()
    assert requests == [("me", A, "secret-A")]
    with patch.object(Path, "replace", side_effect=PermissionError("read only")):
        login(dialog)
        if close == "button":
            button(dialog, "关闭").click()
        elif close == "esc":
            QTest.keyClick(dialog, Qt.Key.Key_Escape)
        else:
            dialog.close()
        check = open_dialog()
        assert requests[-1] == ("me", A, "secret-A")
        check.close()
        assert dialog.isVisible()
        assert "失败" in dialog.findChild(QLabel, "syncStatus").text()
        assert path.read_bytes() == original and ring.store == original_keys

    assert dialog.close()
    assert not dialog.isVisible()
    assert SettingsManager(path).settings.poprako.base_url == B
    assert not SettingsManager(path).settings.poprako.token
    assert "secret-B" not in path.read_text(encoding="utf-8")
    open_dialog()
    assert requests[-1] == ("me", B, "secret-B")
    assert [req for req in requests if req[0] == "login"] == [("login", B, "")]
    assert all(secret not in caplog.text for secret in ("secret-A", "secret-B", "only-for-login"))


@pytest.mark.parametrize("android", [False, True])
def test_failed_logout_retries_on_close_then_reopens_logged_out(account, android, monkeypatch):
    open_dialog, path, requests, ring, _ = account
    if android:
        monkeypatch.setitem(sys.modules, "keyring", None)
        manager = SettingsManager(path)
        manager.settings.poprako.token = "secret-A"
        assert manager.save()
    with use_platform(PlatformFacts("android" if android else "linux", "arm64")):
        dialog = open_dialog()
        assert requests == [("me", A, "secret-A")]
        original = path.read_bytes()
        with patch.object(Path, "replace", side_effect=PermissionError("read only")):
            button(dialog, "退出登录").click()
            QTest.keyClick(dialog, Qt.Key.Key_Escape)
            assert dialog.isVisible()
            assert path.read_bytes() == original
            assert credentials.load_token(SettingsManager(path).settings.poprako) == "secret-A"
        assert dialog.close()
        assert not SettingsManager(path).settings.poprako.token
        if not android:
            assert not ring.store
        open_dialog()
        assert requests == [("me", A, "secret-A")]


@pytest.mark.parametrize("failure", ["set", "get", "delete", "publish"])
def test_backend_failure_never_reuses_other_server_token(account, failure, caplog, prompts):
    open_dialog, path, requests, ring, _ = account
    dialog = open_dialog()
    ring.fail.add(failure)
    login(dialog)
    prompts[0].append("明文保存")
    assert dialog.close()
    ring.fail.clear()
    open_dialog()
    assert requests[-1] == ("me", B, "secret-B")
    assert "secret-backend-error" not in caplog.text
    assert "secret-B" not in caplog.text


def test_restoring_legacy_file_must_not_send_new_token_to_original_server(account):
    open_dialog, path, requests, ring, _ = account
    original = path.read_bytes()
    dialog = open_dialog()
    login(dialog)
    assert dialog.close()
    path.write_bytes(original)
    requests.clear()
    open_dialog()
    assert ("me", A, "secret-B") not in requests


def test_unexpected_plaintext_fallback_is_visible_before_retry(account, prompts):
    open_dialog, path, requests, ring, _ = account
    original = path.read_bytes()
    dialog = open_dialog()
    login(dialog)
    ring.fail.add("set")
    assert not dialog.close()
    assert path.read_bytes() == original
    assert "明文" in dialog.findChild(QLabel, "syncStatus").text()
    prompts[0].append("明文保存")
    button(dialog, "重试并关闭").click()
    assert not dialog.isVisible()
    assert SettingsManager(path).settings.poprako.token == "secret-B"
    ring.fail.clear()
    open_dialog()
    assert requests[-1] == ("me", B, "secret-B")


def test_android_plaintext_login_rejects_a_changed_server(account, monkeypatch, prompts):
    open_dialog, path, requests, _, _ = account
    monkeypatch.setitem(sys.modules, "keyring", None)
    with use_platform(PlatformFacts("android", "arm64")):
        dialog = open_dialog()
        login(dialog)
        assert "明文" in dialog.findChild(QLabel, "syncStatus").text()
        prompts[0].append("明文保存")
        assert dialog.close()
        assert len(prompts[1]) == 1
        assert SettingsManager(path).settings.poprako.token == "secret-B"
        open_dialog().close()
        assert requests[-1] == ("me", B, "secret-B")
        # 手工改地址不应把明文令牌带到另一个服务器。
        changed = SettingsManager(path)
        changed.settings.poprako.base_url = A
        assert changed.save()
        requests.clear()
        open_dialog()
        assert not requests


@pytest.mark.parametrize("finish", ["discard", "retry", "approve"])
def test_busy_close_requires_explicit_plaintext_consent(account, prompts, monkeypatch, finish):
    open_dialog, path, requests, ring, _ = account
    dialog = open_dialog(with_task=True)
    login(dialog)
    before = path.read_bytes()
    old_keys = ring.store.copy()
    pending = []
    monkeypatch.setattr(CallWorker, "start", lambda worker: pending.append(worker))
    dialog.findChild(QListWidget, "syncNavGroup").setCurrentRow(0)
    assert len(pending) == 1 and "读取团队" in dialog.findChild(QLabel, "syncStatus").text()
    ring.fail.add("set")
    choices, seen = prompts
    choices.extend(["取消", "esc"])
    assert not dialog.close()
    QTest.keyClick(dialog, Qt.Key.Key_Escape)
    assert dialog.isVisible() and path.read_bytes() == before and ring.store == old_keys
    assert len(seen) == 2
    for visible, text, default in seen:
        assert visible and "明文" in text and "settings.json" in text
        assert "secret-B" not in text and default == "取消"
    if finish == "discard":
        button(dialog, "放弃设置并关闭").click()
        assert path.read_bytes() == before and ring.store == old_keys
    elif finish == "retry":
        ring.fail.clear()
        button(dialog, "重试并关闭").click()
        assert len(seen) == 2 and "secret-B" not in path.read_text(encoding="utf-8")
        assert credentials.load_token(SettingsManager(path).settings.poprako) == "secret-B"
    else:
        choices.append("明文保存")
        button(dialog, "重试并关闭").click()
        assert len(seen) == 3 and SettingsManager(path).settings.poprako.token == "secret-B"
    assert not dialog.isVisible()
    start_and_wait(pending[0])


def test_plaintext_consent_does_not_survive_failed_write(account, prompts):
    open_dialog, path, _, ring, _ = account
    dialog = open_dialog()
    login(dialog)
    before = path.read_bytes()
    ring.fail.add("set")
    choices, seen = prompts
    choices.extend(["明文保存", "esc"])
    with patch.object(Path, "replace", side_effect=PermissionError("read only")):
        assert not dialog.close()
    button(dialog, "重试并关闭").click()
    assert len(seen) == 2 and dialog.isVisible()
    assert path.read_bytes() == before
    button(dialog, "放弃设置并关闭").click()
    assert not dialog.isVisible() and path.read_bytes() == before


def test_completed_login_after_close_does_not_replace_credentials(account, monkeypatch):
    open_dialog, path, requests, ring, _ = account
    dialog = open_dialog()
    original = path.read_bytes()
    original_keys = ring.store.copy()
    pending = []
    monkeypatch.setattr(CallWorker, "start", lambda worker: pending.append(worker))
    login(dialog)
    assert len(pending) == 1 and dialog.close()
    start_and_wait(pending[0])
    assert original == path.read_bytes() and ring.store == original_keys


def test_logout_remains_effective_if_keyring_refuses_deletion(account):
    open_dialog, path, requests, ring, _ = account
    dialog = open_dialog()
    ring.fail.add("delete")
    button(dialog, "退出登录").click()
    assert dialog.close()
    ring.fail.clear()
    assert not credentials.load_token(SettingsManager(path).settings.poprako)
    open_dialog()
    assert requests == [("me", A, "secret-A")]


def test_failed_switch_can_be_discarded_explicitly_without_changing_credentials(account):
    open_dialog, path, requests, ring, _ = account
    dialog = open_dialog()
    original = path.read_bytes()
    with patch.object(Path, "replace", side_effect=PermissionError("read only")):
        login(dialog)
        assert not dialog.close()
        button(dialog, "放弃设置并关闭").click()
    assert not dialog.isVisible() and path.read_bytes() == original
    open_dialog()
    assert requests[-1] == ("me", A, "secret-A")


@pytest.mark.parametrize("failure", [
    "login", "verify", "construct", "mismatch", "missing", "invalid-session",
])
def test_failed_login_does_not_commit_address_with_previous_token(account, failure, caplog):
    open_dialog, path, requests, ring, faults = account
    dialog = open_dialog()
    faults.add(failure)
    login(dialog)
    if failure == "construct":
        assert requests == [("me", A, "secret-A")]
    # 生成另一项待保存变更，关闭时也不能一起写入登录失败的地址。
    keep_login(dialog, False)
    assert dialog.close()
    assert SettingsManager(path).settings.poprako.base_url == A
    assert all(secret not in caplog.text for secret in (
        "secret-backend-error", "secret-A", "secret-B", "only-for-login",
    ))
