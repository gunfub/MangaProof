# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""程序目录内的用户数据路径。由调用方决定程序目录。"""

from pathlib import Path

SETTINGS_FILE_NAME = "settings.json"
RECENT_FILE_NAME = "recent.json"
LOGS_DIR_NAME = "logs"
ISSUE_SCHEMES_DIR_NAME = "issue_schemes"


def logs_dir(app_dir: Path) -> Path:
    """主程序日志与安装日志的共同存放目录。"""
    return Path(app_dir) / LOGS_DIR_NAME
