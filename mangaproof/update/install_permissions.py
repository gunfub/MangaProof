# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""桌面更新实现共用的安装目录写入探测（需求 §39）。"""

from mangaproof_shared.install_permissions import probe_writable

__all__ = ["probe_name", "probe_writable"]


def probe_name() -> str:
    return "MangaProof-upgrade-test"
