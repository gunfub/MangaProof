# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""用户数据白名单兼容入口。规则由主程序与独立安装器共享。"""

from mangaproof_shared.user_data import (
    TYPE_DIRECTORY,
    TYPE_FILE,
    USER_DATA_RULES,
    InvalidRule,
    absolute_targets,
    relative_paths,
    rule_for,
    validate_rules,
)

__all__ = [
    "USER_DATA_RULES", "TYPE_FILE", "TYPE_DIRECTORY", "InvalidRule",
    "validate_rules", "relative_paths", "rule_for", "absolute_targets",
]
