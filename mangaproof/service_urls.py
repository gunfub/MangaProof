# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""设置与客户端共用的服务地址，不依赖设置或网络实现。"""

#: Poprako 生产 API 基址，用户可在设置中覆盖。
POPRAKO_API_BASE_URL = "https://api.poprako.com/api/v1"

#: Cloudflare R2 公网前缀，由发布侧确定（需求 §23）。
R2_PUBLIC_BASE = "https://download.mangaproof.priloba.com"
