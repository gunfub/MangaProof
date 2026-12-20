# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""Poprako 平台接入（1.2.0）。

**本包是独立平台模块**：数据结构、鉴权、请求、匹配、转换全部自成一套，
不与其它平台共享任何业务代码（见 `docs/归档/旧版本需求与功能设计/1.2.0开发需求.md` §4）。

两条硬约束：

- 本包**不得**导入 PySide6 —— 保证它能用 ``httpx.MockTransport`` 离线单测，
  也保证任何非 UI 路径都不会被拖进 Qt 依赖；
- 本包**不得**导入其它平台模块，也不存在"通用同步层"：每个平台各写各的，
  哪怕初版看起来相同。
"""

from __future__ import annotations

from mangaproof.service_urls import POPRAKO_API_BASE_URL as API_BASE_URL

#: 界面文案里使用的平台名（「同步到 Poprako…」取它拼）
PLATFORM_NAME = "Poprako"

#: 站点主页（关于/帮助文案用）
SITE_URL = "https://poprako.com"


def normalize_base_url(base_url: str) -> str:
    """请求、令牌绑定和同步目标共用的 API 基址，保留路径及大小写。"""
    return ((base_url or "").strip() or API_BASE_URL).rstrip("/")


__all__ = ["PLATFORM_NAME", "SITE_URL", "API_BASE_URL", "normalize_base_url"]
