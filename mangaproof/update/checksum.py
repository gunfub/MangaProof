# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""更新包校验兼容入口。主程序和安装器使用同一份实现与异常类型。"""

from mangaproof_shared.checksum import (
    ChecksumMismatch,
    file_sha256,
    file_size,
    log,
    normalize_sha256,
    sha256_of,
    verify_file,
    verify_size,
)

__all__ = [
    "ChecksumMismatch", "file_sha256", "file_size", "log", "normalize_sha256",
    "sha256_of", "verify_file", "verify_size",
]
