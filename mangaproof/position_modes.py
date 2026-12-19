# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""设置文件和相机共用的图层定位模式取值。"""

POSITION_VISUAL = "visual"    # 视觉内容包围盒（解像素，精准）
POSITION_FAST = "fast"        # PSD 图层原始框（零像素解析，快）
POSITION_MODES: tuple[str, ...] = (POSITION_VISUAL, POSITION_FAST)
