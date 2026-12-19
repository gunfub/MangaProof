# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""MangaProof 启动入口（需求 §56：python main.py）。

程序目录 = 本文件所在目录（config.paths.get_app_dir() 会自动判定）。
"""

from mangaproof.main import bootstrap, main as main

if __name__ == "__main__":
    bootstrap(entry_file=globals().get("__file__"))
