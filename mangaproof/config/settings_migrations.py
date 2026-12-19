# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""将旧设置整理为当前解码器的输入，迁移过程中不读写文件。"""

from typing import Any

from mangaproof.config.recent import MAX_RECENT


def migrate_to_v1(raw: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """返回当前字段和待交给 RecentManager 的旧记录。

    早期布局和现行布局都用过版本 1，也有文件缺少版本号，故按旧键迁移。
    对未知版本仅解释认识的字段，SettingsManager 在写入时保护原文件。
    """
    current = raw.copy()
    # 旧问题类型表已废弃，方案由独立的方案文件管理。
    current.pop("issue_types", None)
    current.pop("issue_types_version", None)

    comment = current.pop("custom_comment_key", None)
    bindings = current.get("keybindings", {})
    if isinstance(bindings, dict) and "custom_comment" not in bindings and isinstance(comment, str):
        # 保留新字段的优先级，空串和保留键交给普通快捷键校验处理。
        current["keybindings"] = {**bindings, "custom_comment": comment}

    recent = current.pop("recent_paths", None)
    paths = []
    if isinstance(recent, list):
        paths = [p for p in recent if isinstance(p, str) and p.strip()][:MAX_RECENT]
    return current, paths
