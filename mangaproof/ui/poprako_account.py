# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""Poprako 账号与代理页面。编辑中的地址只在用户登录或保存时提交。"""

from __future__ import annotations

from PySide6.QtCore import QSignalBlocker, Signal
from PySide6.QtWidgets import QLabel, QLineEdit, QMessageBox

from mangaproof.poprako.account import PoprakoAccount
from mangaproof.poprako.client import SLOW_PROBE_MS, mask_proxy, validate_proxy
from mangaproof.poprako.models import User
from mangaproof.ui.poprako_page import SyncPage, action
from mangaproof.ui.theme import COLOR_TEXT, COLOR_TEXT_DIM, COLOR_WARN
from mangaproof.ui.widgets import PROXY_PLACEHOLDER, ToggleSwitch


class AccountPage(SyncPage):
    key = "account"
    login_requested = Signal()
    logout_requested = Signal()

    def __init__(self, nav_height: int, account: PoprakoAccount):
        super().__init__(nav_height)
        self._account = account
        self.enable_scroll()
        self._base_url_edit = QLineEdit(account.draft.base_url)
        self._base_url_edit.setToolTip("一般不用改；必须是 http(s) 地址")
        self.add_row("服务器地址", self._base_url_edit, expand=True)
        self._qid_edit = QLineEdit(account.draft.qid)
        self._qid_edit.setPlaceholderText("登录用的 QQ 号")
        self.add_row("QQ 号", self._qid_edit, expand=True)

        self._password_edit = QLineEdit()
        self._password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._password_edit.setPlaceholderText("密码只用于本次登录，不会保存")
        self._password_edit.returnPressed.connect(self.login_requested)
        self.add_row("密码", self._password_edit, expand=True)
        self._keep_switch = ToggleSwitch()
        self._keep_switch.setChecked(account.draft.keep_signed_in)
        self._keep_switch.toggled.connect(self._keep_login)
        self.add_row("保持登录", self._keep_switch)
        self._status = self.add_value("状态")
        self._token_hint = self.add_value("令牌")
        self._logout = action("退出登录", self.logout_requested.emit)
        self._login = action("登录", self.login_requested.emit)
        self.add_actions(self._logout, self._login)
        self.show_user(None)

    def set_available(self, *, idle: bool, signed_in: bool) -> None:
        self._login.setEnabled(idle)
        self._logout.setEnabled(idle and signed_in)

    def login_fields(self) -> tuple[str, str, str] | None:
        """密码不进草稿和 Qt 信号，只交给本次后台登录。"""
        server = self._base_url_edit.text().strip()
        qid = self._qid_edit.text().strip()
        password = self._password_edit.text()
        if not server.lower().startswith(("http://", "https://")):
            self.notice.emit("服务器地址必须是 http(s) 地址", "warn")
            return None
        if not qid or not password:
            self.notice.emit("请填写 QQ 号与密码", "warn")
            return None
        return server, qid, password

    def clear_password(self) -> None:
        self._password_edit.clear()

    def show_user(self, user: User | None) -> None:
        self._signed_in = user is not None
        text, color = "未登录", COLOR_TEXT_DIM
        if user is not None:
            text, color = f"已登录 · {user.nickname or user.qid}", COLOR_TEXT
            if user.qid:
                text += f"（qid {user.qid}）"
        self._status.setText(text)
        self._status.setStyleSheet(f"color: {color};")
        with QSignalBlocker(self._keep_switch):
            self._keep_switch.setChecked(self._account.draft.keep_signed_in)
        self.refresh_token_hint()

    def _keep_login(self, checked: bool) -> None:
        self._account.draft.keep_signed_in = checked
        self._account.dirty = True
        self.refresh_token_hint()

    def refresh_token_hint(self) -> None:
        account = self._account
        color = COLOR_TEXT_DIM
        if not self._signed_in:
            text = "—"
        elif not account.draft.keep_signed_in:
            text = "仅本次运行有效，退出程序时清除"
        elif account.pending_login:
            if account.keyring_ok:
                text = "待保存到系统凭据库"
            else:
                text, color = "待保存到 settings.json（明文）", COLOR_WARN
        elif (account.draft.token or "").strip():
            text, color = "settings.json（明文，keyring 不可用）", COLOR_WARN
        elif account.keyring_ok:
            text = "系统凭据库（keyring）"
        else:
            text, color = "settings.json（明文）", COLOR_WARN
        self._token_hint.setText(text)
        self._token_hint.setStyleSheet(f"color: {color};")

    def confirm_plaintext_token(self) -> bool:
        """后台进度可能盖住状态行。每次回退都必须明确确认，Esc 和关闭等同取消。"""
        box = QMessageBox(self)
        box.setWindowTitle("保存 Poprako 登录令牌")
        box.setIcon(QMessageBox.Icon.Warning)
        box.setText("系统凭据库不可用。是否将登录令牌以明文保存到 settings.json？")
        box.setInformativeText(
            "能读取此文件的人可以使用你的登录令牌。取消后可以重试，或放弃本次设置。"
        )
        save = box.addButton("明文保存", QMessageBox.ButtonRole.AcceptRole)
        cancel = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        try:
            box.exec()
            return box.clickedButton() is save
        finally:
            box.deleteLater()


class ProxyPage(SyncPage):
    key = "proxy"
    test_requested = Signal(str)
    save_requested = Signal(str)

    def __init__(self, nav_height: int, proxy: str):
        super().__init__(nav_height)
        rows = self.enable_scroll()
        self._proxy_edit = QLineEdit(proxy)
        self._proxy_edit.setPlaceholderText(PROXY_PLACEHOLDER)
        self._proxy_edit.setToolTip(
            "留空表示直连（与更新功能的代理设置同口径）；支持 http / https / socks5，"
            "可带账号密码：http://user:pass@host:port（会明文保存在 settings.json）"
        )
        self.add_row("代理地址", self._proxy_edit, expand=True)
        self._proxy_current = self.add_value("当前生效")
        hint = QLabel(
            "「测试连接」只用输入框里的地址访问 poprako.com（留空则测直连）并显示延迟，"
            "不会保存；点「保存」后才写入设置、重建客户端并自动验证一次。"
        )
        hint.setWordWrap(True)
        hint.setStyleSheet(f"color: {COLOR_TEXT_DIM};")
        rows.addWidget(hint)
        self._test = action("测试连接", self._submit)
        self._save = action("保存", self._submit)
        self.add_actions(self._test, self._save)

    def _submit(self) -> None:
        value, error = validate_proxy(self._proxy_edit.text())
        if error:
            self.notice.emit(error, "warn")
        elif self.sender() is self._save:
            self.save_requested.emit(value)
        else:
            self.test_requested.emit(value)

    def set_available(self, *, idle: bool, probing: bool) -> None:
        self._save.setEnabled(idle)
        self._test.setEnabled(idle and not probing)
        self._test.setText("测试中…" if probing else "测试连接")

    def show_connection(self, saved: str, effective: str) -> None:
        """按客户端实际使用的地址显示，保留输入框中未保存的编辑。"""
        saved = (saved or "").strip()
        effective = (effective or "").strip()
        if saved and not effective:
            self._proxy_current.setText("直连（保存的代理未生效）")
            self._proxy_current.setStyleSheet(f"color: {COLOR_WARN};")
            self._proxy_current.setToolTip(validate_proxy(saved)[1] or "")
            return
        self._proxy_current.setText(mask_proxy(effective) or "直连")
        self._proxy_current.setToolTip("")
        self._proxy_current.setStyleSheet(
            f"color: {COLOR_TEXT if effective else COLOR_TEXT_DIM};"
        )

    def show_probe(self, ok: bool, message: str, elapsed_ms: int, *, saved: str | None) -> None:
        if saved is not None:
            if not ok:
                self.notice.emit(f"已保存，但{message}", "warn")
                return
            extra = (
                f"（{mask_proxy(saved)}，含账号密码，已明文存入 settings.json）"
                if "@" in saved else ""
            )
            self.notice.emit(f"✓ 已保存并生效 · {message}{extra}", "ok")
            return
        slow = ok and elapsed_ms >= SLOW_PROBE_MS
        self.notice.emit(
            ("✓ " if ok else "✗ ") + message,
            "warn" if slow else ("ok" if ok else "error"),
        )
