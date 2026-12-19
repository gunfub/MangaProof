# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""文件大小与流式 SHA-256 的兼容入口。"""

from mangaproof_shared.hashing import CHUNK_SIZE, file_sha256, file_size

__all__ = ["CHUNK_SIZE", "file_sha256", "file_size"]
