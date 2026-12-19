# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""编号检查、返修单生成的完成信号载荷。旧调用方仍可使用字符串 kind。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Literal

from mangaproof.review.numbering import NumberingPlan


class ResultKind(StrEnum):
    OK = "ok"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class NumberingResult:
    kind: ResultKind | Literal["ok", "cancelled"]
    plan: NumberingPlan | None = None

    def resolve(self) -> NumberingPlan | None:
        if ResultKind(self.kind) is ResultKind.CANCELLED:
            return None
        if not isinstance(self.plan, NumberingPlan):
            raise ValueError("缺少有效的编号方案")
        return self.plan


@dataclass(frozen=True)
class ReportResult:
    kind: ResultKind | Literal["ok", "cancelled"]
    path: Path | None = None

    def resolve(self) -> Path | None:
        # 旧调用方可能也在取消信号里附加目标路径，不能据此宣告写入成功。
        if ResultKind(self.kind) is ResultKind.CANCELLED:
            return None
        if not isinstance(self.path, Path) or not self.path.name:
            raise ValueError("缺少有效的返修单路径")
        return self.path
