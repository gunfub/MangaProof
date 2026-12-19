# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""问题类型方案的生效规则与主设置成功提交后的工作台变更决策。"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Literal

from mangaproof.config.issue_schemes import IssueSchemeStore, SchemeRecord
from mangaproof.config.settings import Settings, shortcut_conflicts

log = logging.getLogger(__name__)


def activate_scheme(settings: Settings, store: IssueSchemeStore) -> list[dict[str, str]]:
    """核对当前键位，必要时回退并把实际生效的方案名写回内存。"""
    def conflicts_with_scheme(record: SchemeRecord) -> bool:
        # 核心动作之间的冲突需要提示，不能因此丢弃用户当前的方案。
        conflicts = shortcut_conflicts(settings.keybindings, record.types)
        return any(kind == "问题类型" for names in conflicts.values() for kind, _ in names)

    requested = settings.issue_scheme
    resolved = store.resolve_active(requested, conflicts_with_scheme)
    if resolved != requested:
        log.warning(
            "当前问题类型方案「%s」不可用或与核心快捷键冲突，回退为「%s」",
            requested, resolved,
        )
        settings.issue_scheme = resolved
    record = store.get(resolved)
    return [dict(item) for item in record.types] if record and record.usable else []


@dataclass(frozen=True, slots=True)
class SettingsChanges:
    camera: Literal["layer", "page", "keep"]
    position_mode_changed: bool
    entered_split: bool
    console_changed: bool
    restart_scale: tuple[float, float] | None

    @classmethod
    def between(
        cls, previous: Settings, current: Settings, *, startup_ui_scale: float | None,
    ) -> SettingsChanges:
        form_changed = previous.compare_form != current.compare_form
        if previous.position_mode != current.position_mode:
            log.info("定位依据切换：%s → %s", previous.position_mode, current.position_mode)
        # 改变对比形式会改变视口宽度。关闭自动定位时，仅此时需要重新适配整页。
        return cls(
            camera="layer" if current.auto_locate else "page" if form_changed else "keep",
            position_mode_changed=previous.position_mode != current.position_mode,
            entered_split=form_changed and current.compare_form == "split",
            console_changed=previous.hide_console != current.hide_console,
            # Qt 只在启动时读取缩放值。桌面端没有 Android 缩放提示。
            restart_scale=(
                (startup_ui_scale, current.ui_scale)
                if startup_ui_scale is not None and abs(current.ui_scale - startup_ui_scale) >= 1e-9
                else None
            ),
        )
