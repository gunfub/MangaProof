# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""离线凭据后端。可按操作或条目模拟插件异常、无声丢写和拒删。"""

from __future__ import annotations


class MemoryKeyring:
    def __init__(self):
        self.store: dict[tuple[str, str], str] = {}
        self.calls: list[tuple[str, str, str]] = []
        self.fail: set[str | tuple[str, str]] = set()
        self.ignore: set[str | tuple[str, str]] = set()

    def _call(self, operation: str, service: str, key: str, value: str = "") -> bool:
        self.calls.append((operation, service, key))
        if operation in self.fail or (operation, key) in self.fail:
            raise RuntimeError(f"secret-backend-error {service} {key} {value}")
        return operation not in self.ignore and (operation, key) not in self.ignore

    def get_password(self, service: str, key: str) -> str | None:
        if self._call("get", service, key):
            return self.store.get((service, key))
        return None

    def set_password(self, service: str, key: str, value: str) -> None:
        if self._call("set", service, key, value):
            self.store[service, key] = value

    def delete_password(self, service: str, key: str) -> None:
        if self._call("delete", service, key):
            # 模仿删除不存在条目时会抛异常的系统后端。
            del self.store[service, key]
