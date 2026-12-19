# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""问题类型快捷键方案：文件格式、校验、加载/恢复与增删改。

需求（2026-12 图层问题类型选项优化）：

- 方案是程序级数据：程序目录 ``issue_schemes/``（与 settings.json 同级），
  一个方案一个 ``<方案名>.json`` 文件；**方案名就是文件名**，JSON 内不存 ``name``；
- 两套官方方案 ``问题大类`` / ``常见问题`` 为只读内置方案（GUI 不可编辑，
  只能复制为自建方案），缺失自动补回，真正损坏时**覆盖恢复两套官方文件**；
- 自建方案可新建/编辑/重命名/删除/复制；最后一行固定为「其它」；
- 方案名校验同时覆盖 Windows / Linux / macOS 文件命名限制；
- 加载时自动把缺失/错位的「其它」规范化（内存），用户保存时写回文件；
- 无效自建方案保留原文件、记录错误原因，在管理弹窗中红色显示；
- 官方方案与核心快捷键冲突不算文件损坏（不覆盖），由 UI 标红并拒绝使用。

本模块只负责方案数据与文件读写，**不导入** ``config.settings``（避免循环依赖）；
快捷键冲突检测由调用方用 ``settings.shortcut_conflicts`` 完成，并通过
``is_conflicting`` 回调传给 :meth:`IssueSchemeStore.resolve_active`。
"""

from __future__ import annotations

import json
import logging
import os
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional

from mangaproof.config import paths

log = logging.getLogger("mangaproof.config.issue_schemes")

# ---------------------------------------------------------------------------
# 常量与内置官方方案
# ---------------------------------------------------------------------------

SCHEME_SCHEMA_VERSION = 1
SCHEME_SUFFIX = ".json"

OFFICIAL_SCHEME_NAMES: tuple[str, ...] = ("问题大类", "常见问题")
DEFAULT_SCHEME_NAME = "常见问题"
OTHER_TYPE_NAME = "其它"

#: 官方方案使用的类型快捷键；核心功能快捷键禁止占用这些裸单键。
OFFICIAL_SCHEME_KEYS: frozenset[str] = frozenset({"1", "2", "3", "4", "5", "6"})

MAX_SCHEME_NAME_LEN = 50
MAX_TYPE_NAME_LEN = 20
MAX_TYPES = 50

#: 内置官方方案（**不要**在运行时修改；写盘时总是复制一份）。
OFFICIAL_SCHEMES: dict[str, list[dict[str, str]]] = {
    "问题大类": [
        {"name": "文字位置", "key": "1"},
        {"name": "文字格式", "key": "2"},
        {"name": "修图", "key": "3"},
        {"name": "其它", "key": "4"},
    ],
    "常见问题": [
        {"name": "居中", "key": "1"},
        {"name": "字体", "key": "2"},
        {"name": "字号", "key": "3"},
        {"name": "字重", "key": "4"},
        {"name": "修图", "key": "5"},
        {"name": "其它", "key": "6"},
    ],
}

#: Windows 保留设备名（不区分大小写；带扩展名同样非法，如 CON.json）。
_WINDOWS_RESERVED_NAMES: frozenset[str] = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)

_INVALID_FILENAME_CHARS = frozenset('<>:"/\\|?*')


class SchemeValidationError(ValueError):
    """方案名/内容校验失败（信息可直接展示给用户）。"""


class SchemeWriteError(RuntimeError):
    """方案文件写入失败（磁盘/权限/文件占用等）。"""


class SchemeCleanupError(SchemeWriteError):
    """当前方案和设置均已提交，仅旧文件清理失败。"""


# ---------------------------------------------------------------------------
# 纯校验函数
# ---------------------------------------------------------------------------


def normalize_shortcut_text(seq: str) -> str:
    """快捷键归一化（只用于方案内判重；不改变保存值）。"""
    return "".join(str(seq).split()).upper()


def validate_scheme_name(name: str) -> str:
    """方案名校验（三平台文件命名规则取并集）；返回错误文案或空串。"""
    if not isinstance(name, str):
        return "方案名必须是文本"
    if not name.strip():
        return "方案名不能为空"
    if name != name.strip():
        return "方案名不能以空白开头或结尾"
    if len(name) > MAX_SCHEME_NAME_LEN:
        return f"方案名最长 {MAX_SCHEME_NAME_LEN} 个字符"
    if name in (".", ".."):
        return "方案名不能是 . 或 .."
    if name.startswith("."):
        return "方案名不能以 . 开头"
    if name.endswith(".") or name.endswith(" "):
        return "方案名不能以 . 或空格结尾"
    if name.lower().endswith(SCHEME_SUFFIX):
        return "方案名不能以 .json 结尾"
    for ch in name:
        if ord(ch) < 32 or ch == "\x7f":
            return "方案名不能包含控制字符"
        if ch in _INVALID_FILENAME_CHARS:
            return f"方案名不能包含字符：{ch}"
    # Windows 保留名（含带扩展名的形式，如 CON.xxx）
    reserved_head = name.split(".", 1)[0].strip().upper()
    if reserved_head in _WINDOWS_RESERVED_NAMES:
        return f"方案名是 Windows 保留设备名，不能使用：{name}"
    return ""


def validate_custom_scheme_name(name: str, existing_names: Iterable[str] = ()) -> str:
    """自建方案名：文件名规则 + 官方保留名 + 不区分大小写判重。"""
    err = validate_scheme_name(name)
    if err:
        return err
    if name in OFFICIAL_SCHEME_NAMES:
        return f"「{name}」是官方方案保留名，自建方案不能使用"
    folded = name.casefold()
    for other in existing_names:
        if str(other).casefold() == folded:
            return f"已有同名方案：{other}"
    return ""


def normalize_scheme_types(types: Iterable[dict]) -> tuple[list[dict[str, str]], bool]:
    """规范化类型列表：去首尾空白、补齐/移动「其它」到末尾。

    只做结构规范化，不做合法性判定（由 :func:`validate_scheme_types` 负责）。
    返回 ``(规范化后的列表, 是否发生变化)``。
    """
    normalized: list[dict[str, str]] = []
    changed = False
    for item in types:
        if not isinstance(item, dict):
            continue
        name = item.get("name", "")
        key = item.get("key", "")
        name = name if isinstance(name, str) else str(name)
        key = key if isinstance(key, str) else str(key)
        new_name = name.strip()
        new_key = key.strip()
        if new_name != name or new_key != key:
            changed = True
        if set(item) - {"name", "key"}:
            # 未知字段不合法化，但不应被写回文件
            changed = True
        normalized.append({"name": new_name, "key": new_key})

    other_indices = [
        i for i, item in enumerate(normalized) if item.get("name") == OTHER_TYPE_NAME
    ]
    if not other_indices:
        normalized.append({"name": OTHER_TYPE_NAME, "key": ""})
        changed = True
    elif len(other_indices) == 1 and other_indices[0] != len(normalized) - 1:
        other = normalized.pop(other_indices[0])
        normalized.append(other)
        changed = True
    return normalized, changed


def validate_scheme_types(types: list[dict[str, str]]) -> list[str]:
    """类型列表内容校验（输入应是规范化后的列表）；返回错误列表。"""
    errors: list[str] = []
    if not isinstance(types, list):
        return ["types 必须是数组"]
    if not types:
        return ["方案至少需要一个「其它」类型"]
    if len(types) > MAX_TYPES:
        errors.append(f"类型数量不能超过 {MAX_TYPES} 个")

    seen_names: set[str] = set()
    seen_keys: dict[str, str] = {}
    last_index = len(types)
    for index, item in enumerate(types, 1):
        if not isinstance(item, dict):
            errors.append(f"第 {index} 个类型不是对象")
            continue
        name = item.get("name")
        key = item.get("key", "")
        if not isinstance(name, str):
            errors.append(f"第 {index} 个类型的名称不是文本")
            continue
        if not name:
            errors.append(f"第 {index} 个类型缺少名称")
        elif name != name.strip():
            errors.append(f"第 {index} 个类型名称不能以空白开头或结尾")
        if len(name) > MAX_TYPE_NAME_LEN:
            errors.append(
                f"类型「{name}」的名称超过 {MAX_TYPE_NAME_LEN} 个字符"
            )
        if any(ord(ch) < 32 or ch == "\x7f" for ch in name):
            errors.append(f"类型「{name}」的名称包含控制字符")
        if name == OTHER_TYPE_NAME and index != last_index:
            errors.append("「其它」必须位于最后一行")
        if index == last_index and name != OTHER_TYPE_NAME:
            errors.append("最后一个类型必须是「其它」")
        if name:
            if name in seen_names:
                errors.append(f"类型名重复：{name}")
            seen_names.add(name)
        if not isinstance(key, str):
            errors.append(f"类型「{name}」的快捷键不是文本")
            continue
        if key != key.strip():
            errors.append(f"类型「{name}」的快捷键不能以空白开头或结尾")
        if any(ord(ch) < 32 or ch == "\x7f" for ch in key):
            errors.append(f"类型「{name}」的快捷键包含控制字符")
        nk = normalize_shortcut_text(key)
        if nk:
            if nk in seen_keys:
                errors.append(f"快捷键重复：{key}（{seen_keys[nk]} 与 {name}）")
            else:
                seen_keys[nk] = name
    return errors


def build_scheme_payload(types: list[dict[str, str]]) -> dict:
    """生成保存到文件的 JSON 载荷（不包含 name；类型顺序即数组顺序）。"""
    return {
        "schema_version": SCHEME_SCHEMA_VERSION,
        "types": [{"name": str(t["name"]), "key": str(t.get("key", ""))} for t in types],
    }


def _dedupe_errors(errors: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for err in errors:
        if err and err not in seen:
            seen.add(err)
            result.append(err)
    return result


def join_errors(errors: Iterable[str]) -> str:
    return "；".join(_dedupe_errors(errors))


# ---------------------------------------------------------------------------
# 记录与读写
# ---------------------------------------------------------------------------


@dataclass
class SchemeRecord:
    """一个方案文件的加载结果。``error`` 非空表示不可用（自建红色显示）。"""

    name: str
    path: Path
    official: bool = False
    types: list[dict[str, str]] = field(default_factory=list)
    error: str = ""
    needs_writeback: bool = False
    parse_failed: bool = False

    @property
    def usable(self) -> bool:
        return not self.error


def _coerce_loaded_types(raw_types: list) -> tuple[list[dict[str, str]], list[str]]:
    """把 JSON 里的 types 数组尽量转成可编辑行，同时收集结构错误。"""
    errors: list[str] = []
    types: list[dict[str, str]] = []
    for index, item in enumerate(raw_types, 1):
        if not isinstance(item, dict):
            errors.append(f"第 {index} 个类型不是对象")
            continue
        name = item.get("name")
        key = item.get("key", "")
        if not isinstance(name, str):
            errors.append(f"第 {index} 个类型的名称不是文本")
            name = "" if name is None else str(name)
        if not isinstance(key, str):
            errors.append(f"第 {index} 个类型的快捷键不是文本")
            key = "" if key is None else str(key)
        types.append({"name": name, "key": key})
    return types, errors


def read_scheme_record(path: Path, official: bool) -> SchemeRecord:
    """读取并校验一个方案文件；失败不抛错，而是记录到 ``SchemeRecord.error``。"""
    name = path.stem
    try:
        with open(path, "r", encoding="utf-8") as handle:
            text = handle.read()
    except (OSError, UnicodeDecodeError) as exc:
        return SchemeRecord(
            name=name,
            path=path,
            official=official,
            error=f"读取方案文件失败：{exc}",
            parse_failed=True,
        )

    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, ValueError) as exc:
        return SchemeRecord(
            name=name,
            path=path,
            official=official,
            error=f"JSON 解析失败：{exc}",
            parse_failed=True,
        )
    if not isinstance(payload, dict):
        return SchemeRecord(
            name=name,
            path=path,
            official=official,
            error="方案文件内容必须是 JSON 对象",
            parse_failed=True,
        )

    errors: list[str] = []
    if official:
        if name not in OFFICIAL_SCHEME_NAMES:
            errors.append("官方方案文件名不正确")
    else:
        name_error = validate_scheme_name(name)
        if name_error:
            errors.append(name_error)

    version = payload.get("schema_version")
    if isinstance(version, bool) or version != SCHEME_SCHEMA_VERSION:
        errors.append(f"schema_version 必须为 {SCHEME_SCHEMA_VERSION}")

    raw_types = payload.get("types")
    types: list[dict[str, str]] = []
    changed = False
    if not isinstance(raw_types, list):
        errors.append("types 必须是数组")
    else:
        types, parse_errors = _coerce_loaded_types(raw_types)
        errors.extend(parse_errors)
        types, changed = normalize_scheme_types(types)
        errors.extend(validate_scheme_types(types))

    error = join_errors(errors)
    return SchemeRecord(
        name=name,
        path=path,
        official=official,
        types=types,
        error=error,
        # 只有合法自建方案才需要“用户保存时写回规范化结果”；官方方案只读
        needs_writeback=bool(changed and not error and not official),
    )


def scheme_payload_from_types(types: Iterable[dict]) -> dict:
    """规范化并校验后生成载荷（供测试/调用方使用）。"""
    normalized, _ = normalize_scheme_types(types)
    errors = validate_scheme_types(normalized)
    if errors:
        raise SchemeValidationError(join_errors(errors))
    return build_scheme_payload(normalized)


def write_scheme_file(path: Path, types: list[dict[str, str]]) -> None:
    """原子写入单个方案文件（临时文件 + replace；失败抛 SchemeWriteError）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = build_scheme_payload(types)
    tmp = path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except OSError as exc:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise SchemeWriteError(f"写入方案文件失败：{path}（{exc}）") from exc


# ---------------------------------------------------------------------------
# 方案仓库
# ---------------------------------------------------------------------------


class IssueSchemeStore:
    """``issue_schemes/`` 目录的加载、恢复与增删改。

    构造时立即刷新一次：保证官方文件存在、加载并校验全部方案。之后可通过
    :meth:`refresh` 重新读取（例如用户在外部改了文件）。
    """

    def __init__(self, directory: Optional[Path] = None):
        self._directory = (
            Path(directory) if directory is not None else paths.issue_schemes_dir()
        )
        self._records: list[SchemeRecord] = []
        self.refresh()

    @property
    def directory(self) -> Path:
        return self._directory

    def path_for(self, name: str) -> Path:
        return self._directory / f"{name}{SCHEME_SUFFIX}"

    def records(self) -> list[SchemeRecord]:
        """全部方案（含无效自建方案与加载失败的官方方案），已按规则排序。"""
        return list(self._records)

    def usable_records(self) -> list[SchemeRecord]:
        return [record for record in self._records if record.usable]

    def get(self, name: str) -> Optional[SchemeRecord]:
        for record in self._records:
            if record.name == name:
                return record
        return None

    def official_names(self) -> tuple[str, ...]:
        return OFFICIAL_SCHEME_NAMES

    def exists(self, name: str) -> bool:
        return self.get(name) is not None

    def existing_names(self, exclude: Optional[str] = None) -> list[str]:
        return [r.name for r in self._records if r.name != exclude]

    def types_for(self, name: str) -> list[dict[str, str]]:
        record = self.get(name)
        return [dict(item) for item in record.types] if record is not None else []

    # -- 加载 / 恢复 -------------------------------------------------------

    def refresh(self) -> None:
        """重新扫描目录：补建缺失官方文件并加载全部方案。"""
        self._ensure_directory()
        self._seed_missing_official()
        self._load_records()
        bad_official = [
            record
            for record in self._records
            if record.official and record.error
        ]
        if bad_official:
            log.warning(
                "官方方案加载失败（%s），覆盖恢复两套官方方案",
                "、".join(f"{r.name}: {r.error}" for r in bad_official),
            )
            try:
                self._write_official_files()
            except SchemeWriteError as exc:
                log.warning("恢复官方方案失败：%s", exc)
            else:
                self._load_records()

    def _ensure_directory(self) -> None:
        try:
            self._directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            log.warning("创建方案目录失败：%s（%s）", self._directory, exc)

    def _seed_missing_official(self) -> None:
        for name in OFFICIAL_SCHEME_NAMES:
            path = self.path_for(name)
            if path.exists():
                continue
            try:
                write_scheme_file(
                    path, [dict(item) for item in OFFICIAL_SCHEMES[name]]
                )
            except SchemeWriteError as exc:
                log.warning("创建官方方案失败：%s", exc)

    def _official_or_none(self, name: str) -> bool:
        return name in OFFICIAL_SCHEME_NAMES

    def _load_records(self) -> None:
        records: list[SchemeRecord] = []
        try:
            files = sorted(
                (
                    p
                    for p in self._directory.iterdir()
                    if p.is_file() and p.suffix.lower() == SCHEME_SUFFIX
                ),
                key=lambda p: p.name.casefold(),
            )
        except OSError as exc:
            log.warning("读取方案目录失败：%s（%s）", self._directory, exc)
            files = []
        for path in files:
            official = self._official_or_none(path.stem)
            records.append(read_scheme_record(path, official))

        # 官方文件缺失（且补建失败）也要在列表里显示错误，避免静默缺失
        present_official = {r.name for r in records if r.official}
        for name in OFFICIAL_SCHEME_NAMES:
            if name not in present_official:
                records.append(
                    SchemeRecord(
                        name=name,
                        path=self.path_for(name),
                        official=True,
                        error="官方方案文件缺失且无法创建",
                        parse_failed=True,
                    )
                )

        # 同名（不区分大小写）冲突：全部标为无效
        groups: dict[str, list[SchemeRecord]] = {}
        for record in records:
            groups.setdefault(record.name.casefold(), []).append(record)
        for group in groups.values():
            if len(group) > 1:
                for record in group:
                    record.error = join_errors(
                        [record.error, "方案名重复（不区分大小写）"]
                    )
                    record.needs_writeback = False

        def sort_key(record: SchemeRecord) -> tuple:
            if record.official:
                try:
                    index = OFFICIAL_SCHEME_NAMES.index(record.name)
                except ValueError:
                    index = len(OFFICIAL_SCHEME_NAMES)
                return (0, index, record.name.casefold())
            return (1, 0, record.name.casefold())

        records.sort(key=sort_key)
        self._records = records

    def _write_official_files(self) -> None:
        """无条件用内置副本覆盖两套官方文件（纯覆盖）。"""
        for name in OFFICIAL_SCHEME_NAMES:
            write_scheme_file(
                self.path_for(name),
                [dict(item) for item in OFFICIAL_SCHEMES[name]],
            )

    def restore_official(self) -> None:
        """纯覆盖恢复两套官方方案（失败抛 SchemeWriteError）。"""
        self._ensure_directory()
        self._write_official_files()
        self._load_records()
        log.info("已覆盖恢复两套官方问题类型方案")

    # -- 当前方案解析 ------------------------------------------------------

    def _usable_with_conflicts(
        self,
        name: str,
        is_conflicting: Optional[Callable[[SchemeRecord], bool]],
    ) -> bool:
        record = self.get(name)
        if record is None or not record.usable:
            return False
        if is_conflicting is not None and is_conflicting(record):
            return False
        return True

    def resolve_active(
        self,
        requested: str,
        is_conflicting: Optional[Callable[[SchemeRecord], bool]] = None,
    ) -> str:
        """确定可用的当前方案名。

        规则（Q26b/Q45/Q49）：
        - 请求的方案可用且无冲突 → 用它；
        - 否则尝试默认官方方案「常见问题」；
        - 默认官方方案不可用时：覆盖恢复两套官方文件并重新加载后再试；
        - 仍不可用时，最后才退到第一个可用且无冲突的自建方案，再不行回退默认名。
        """
        if self._usable_with_conflicts(requested, is_conflicting):
            return requested
        if self._usable_with_conflicts(DEFAULT_SCHEME_NAME, is_conflicting):
            return DEFAULT_SCHEME_NAME
        try:
            self._ensure_directory()
            self._write_official_files()
            self._load_records()
        except SchemeWriteError as exc:
            log.warning("恢复官方方案失败：%s", exc)
        if self._usable_with_conflicts(DEFAULT_SCHEME_NAME, is_conflicting):
            return DEFAULT_SCHEME_NAME
        for record in self._records:
            if record.official:
                continue
            if self._usable_with_conflicts(record.name, is_conflicting):
                return record.name
        return DEFAULT_SCHEME_NAME

    # -- 修改 --------------------------------------------------------------

    @staticmethod
    def _normalize_and_validate(types: Iterable[dict]) -> list[dict[str, str]]:
        normalized, _ = normalize_scheme_types(types)
        errors = validate_scheme_types(normalized)
        if errors:
            raise SchemeValidationError(join_errors(errors))
        return normalized

    def create_scheme(self, name: str, types: Iterable[dict]) -> None:
        name_error = validate_custom_scheme_name(
            name, [record.name for record in self._records]
        )
        if name_error:
            raise SchemeValidationError(name_error)
        normalized = self._normalize_and_validate(types)
        write_scheme_file(self.path_for(name), normalized)
        self.refresh()

    def update_scheme(self, name: str, types: Iterable[dict]) -> None:
        record = self.get(name)
        if record is None:
            raise SchemeValidationError(f"方案不存在：{name}")
        if record.official:
            raise SchemeValidationError("官方方案只读，不能在软件内修改")
        name_error = validate_scheme_name(name)
        if name_error:
            raise SchemeValidationError(name_error)
        normalized = self._normalize_and_validate(types)
        write_scheme_file(self.path_for(name), normalized)
        self.refresh()

    def rename_scheme(
        self,
        old_name: str,
        new_name: str,
        types: Optional[Iterable[dict]] = None,
        *,
        commit_name: Optional[Callable[[str], bool]] = None,
    ) -> bool:
        """改名并保存内容。新文件写好后才提交外部引用，提交失败保留旧文件并返回 False。"""
        record = self.get(old_name)
        if record is None:
            raise SchemeValidationError(f"方案不存在：{old_name}")
        if record.official:
            raise SchemeValidationError("官方方案只读，不能在软件内重命名")
        name_error = validate_custom_scheme_name(
            new_name, self.existing_names(exclude=old_name)
        )
        if name_error:
            raise SchemeValidationError(name_error)
        if types is None:
            types = record.types
        normalized = self._normalize_and_validate(types)

        old_path = record.path
        new_path = self.path_for(new_name)
        try:
            if old_name == new_name:
                write_scheme_file(old_path, normalized)
            else:
                with ExitStack() as rollback:
                    # Windows 上仅大小写不同的 Path 也会相等，按原始名称判断。
                    original = old_path
                    if old_name.casefold() == new_name.casefold():
                        original = old_path.with_name(old_path.name + ".rename-tmp")
                        if original.exists():
                            raise SchemeWriteError(f"请先检查上次改名保留的文件：{original}")
                        old_path.rename(original)
                        rollback.callback(original.rename, old_path)
                    write_scheme_file(new_path, normalized)
                    rollback.callback(new_path.unlink)
                    if commit_name is not None and not commit_name(new_name):
                        return False
                    rollback.pop_all()
                try:
                    original.unlink()
                except OSError as exc:
                    if commit_name is None:
                        raise
                    self.refresh()
                    raise SchemeCleanupError(
                        f"已改名为「{new_name}」，但未能删除旧文件：{original}（{exc}）"
                    ) from exc
        except OSError as exc:
            raise SchemeWriteError(f"重命名方案失败：{exc}") from exc
        self.refresh()
        return True

    def delete_scheme(self, name: str) -> None:
        record = self.get(name)
        if record is None:
            raise SchemeValidationError(f"方案不存在：{name}")
        if record.official:
            raise SchemeValidationError("官方方案只读，不能在软件内删除")
        try:
            record.path.unlink()
        except OSError as exc:
            raise SchemeWriteError(f"删除方案文件失败：{record.path}（{exc}）") from exc
        self.refresh()

    def copy_scheme(self, source_name: str, new_name: str) -> None:
        record = self.get(source_name)
        if record is None:
            raise SchemeValidationError(f"方案不存在：{source_name}")
        if not record.usable:
            raise SchemeValidationError("无效方案不能复制")
        name_error = validate_custom_scheme_name(
            new_name, [item.name for item in self._records]
        )
        if name_error:
            raise SchemeValidationError(name_error)
        normalized = self._normalize_and_validate(
            [dict(item) for item in record.types]
        )
        write_scheme_file(self.path_for(new_name), normalized)
        self.refresh()


__all__ = [
    "DEFAULT_SCHEME_NAME",
    "MAX_SCHEME_NAME_LEN",
    "MAX_TYPES",
    "MAX_TYPE_NAME_LEN",
    "OFFICIAL_SCHEMES",
    "OFFICIAL_SCHEME_KEYS",
    "OFFICIAL_SCHEME_NAMES",
    "OTHER_TYPE_NAME",
    "SCHEME_SCHEMA_VERSION",
    "SCHEME_SUFFIX",
    "IssueSchemeStore",
    "SchemeCleanupError",
    "SchemeRecord",
    "SchemeValidationError",
    "SchemeWriteError",
    "build_scheme_payload",
    "join_errors",
    "normalize_shortcut_text",
    "normalize_scheme_types",
    "read_scheme_record",
    "scheme_payload_from_types",
    "validate_custom_scheme_name",
    "validate_scheme_name",
    "validate_scheme_types",
    "write_scheme_file",
]
