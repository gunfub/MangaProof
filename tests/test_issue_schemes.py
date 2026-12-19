# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""问题类型快捷键方案存储 / 校验 / 官方恢复 / 当前方案回退单测。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from mangaproof.config.issue_schemes import (  # noqa: E402
    DEFAULT_SCHEME_NAME,
    OFFICIAL_SCHEMES,
    OFFICIAL_SCHEME_KEYS,
    OFFICIAL_SCHEME_NAMES,
    OTHER_TYPE_NAME,
    IssueSchemeStore,
    SchemeValidationError,
    SchemeWriteError,
    normalize_scheme_types,
    validate_custom_scheme_name,
    validate_scheme_name,
    validate_scheme_types,
)


def _payload(types: list[dict], version: int = 1) -> str:
    return json.dumps(
        {"schema_version": version, "types": types},
        ensure_ascii=False,
        indent=2,
    )


def test_official_schemes_seeded_and_ordered(tmp_path: Path):
    store = IssueSchemeStore(tmp_path / "issue_schemes")
    records = store.records()
    assert [r.name for r in records] == list(OFFICIAL_SCHEME_NAMES)
    assert all(r.official and r.usable for r in records)
    assert [r.name for r in records] == ["问题大类", "常见问题"]
    assert records[0].types == OFFICIAL_SCHEMES["问题大类"]
    assert records[1].types == OFFICIAL_SCHEMES["常见问题"]
    assert records[0].types[-1]["name"] == OTHER_TYPE_NAME
    assert store.types_for("常见问题")[0] == {"name": "居中", "key": "1"}
    assert DEFAULT_SCHEME_NAME == "常见问题"
    assert OFFICIAL_SCHEME_KEYS == frozenset({"1", "2", "3", "4", "5", "6"})

    folder = tmp_path / "issue_schemes"
    assert (folder / "问题大类.json").is_file()
    assert (folder / "常见问题.json").is_file()
    raw = json.loads((folder / "问题大类.json").read_text(encoding="utf-8"))
    assert raw["schema_version"] == 1
    assert "name" not in raw
    assert raw["types"] == OFFICIAL_SCHEMES["问题大类"]


@pytest.mark.parametrize(
    "name",
    [
        "",
        "   ",
        " 前后空格",
        "后空格 ",
        ".",
        "..",
        ".隐藏",
        "结尾点.",
        "a/b",
        "a\\b",
        "a:b",
        "a*b",
        "a?b",
        'a"b',
        "a<b",
        "a>b",
        "a|b",
        "a\nb",
        "a\x01b",
        "CON",
        "con",
        "COM1",
        "LPT9",
        "CON.abc",
        "方案.json",
        "A" * 51,
        "坏\x7f名",
    ],
)
def test_invalid_scheme_names_rejected(name: str):
    assert validate_scheme_name(name) != ""


def test_valid_scheme_names_and_custom_reserved_names():
    for name in ("问题大类", "常见问题", "我的方案", "方案 一", "A" * 50):
        assert validate_scheme_name(name) == "", name
    assert validate_custom_scheme_name("我的方案", []) == ""
    assert validate_custom_scheme_name("问题大类", []) != ""
    assert validate_custom_scheme_name("常见问题", []) != ""
    assert validate_custom_scheme_name("Foo", ["foo"]) != ""
    assert validate_custom_scheme_name("Foo", ["bar"]) == ""


def test_normalize_and_validate_types():
    normalized, changed = normalize_scheme_types(
        [{"name": "居中", "key": " 1 "}, {"name": "其它", "key": ""}]
    )
    assert changed is True
    assert normalized == [{"name": "居中", "key": "1"}, {"name": "其它", "key": ""}]

    # 缺「其它」→ 末尾补一个空键位的「其它」
    normalized, changed = normalize_scheme_types([{"name": "居中", "key": "1"}])
    assert changed is True
    assert normalized[-1] == {"name": "其它", "key": ""}
    assert validate_scheme_types(normalized) == []

    # 「其它」不在末尾 → 移到末尾（保留键位）
    normalized, changed = normalize_scheme_types([
        {"name": "其它", "key": "2"},
        {"name": "居中", "key": "1"},
    ])
    assert changed is True
    assert normalized == [
        {"name": "居中", "key": "1"},
        {"name": "其它", "key": "2"},
    ]
    assert validate_scheme_types(normalized) == []

    # 已规范：不改变
    already = [{"name": "居中", "key": "1"}, {"name": "其它", "key": ""}]
    normalized, changed = normalize_scheme_types(already)
    assert changed is False
    assert normalized == already

    # 合法：空快捷键、组合键
    ok = [
        {"name": "居中", "key": ""},
        {"name": "字号", "key": "Ctrl+1"},
        {"name": "其它", "key": "Ctrl+Alt+Q"},
    ]
    assert validate_scheme_types(ok) == []


@pytest.mark.parametrize(
    "types,needle",
    [
        ([{"name": "居中", "key": "1"}], "最后一个类型必须是「其它」"),
        (
            [{"name": "居中", "key": "1"}, {"name": "其它", "key": ""}, {"name": "其它", "key": "2"}],
            "类型名重复",
        ),
        (
            [{"name": "", "key": "1"}, {"name": "其它", "key": "2"}],
            "缺少名称",
        ),
        (
            [{"name": "居中\n", "key": "1"}, {"name": "其它", "key": "2"}],
            "控制字符",
        ),
        (
            [{"name": "A" * 21, "key": "1"}, {"name": "其它", "key": "2"}],
            "超过",
        ),
        (
            [{"name": "居中", "key": "1"}, {"name": "居中", "key": "2"}, {"name": "其它", "key": ""}],
            "类型名重复",
        ),
        (
            [{"name": "居中", "key": "1"}, {"name": "字体", "key": " 1 "}, {"name": "其它", "key": ""}],
            "快捷键重复",
        ),
        (
            [{"name": "其它", "key": "1"}, {"name": "居中", "key": "2"}],
            "「其它」必须位于最后一行",
        ),
        (
            [{"name": "其它", "key": ""}, {"name": "其它", "key": "1"}],
            "类型名重复",
        ),
        (
            [{"name": str(i), "key": ""} for i in range(1, 51)] + [{"name": "其它", "key": ""}],
            "类型数量",
        ),
    ],
)
def test_invalid_types_rejected(types, needle):
    errors = validate_scheme_types(types)
    assert errors
    assert any(needle in err for err in errors), errors


def test_store_crud_and_file_format(tmp_path: Path):
    store = IssueSchemeStore(tmp_path / "issue_schemes")
    store.create_scheme(
        "我的方案",
        [{"name": "居中", "key": "7"}, {"name": "其它", "key": ""}],
    )
    file = tmp_path / "issue_schemes" / "我的方案.json"
    assert file.is_file()
    raw = json.loads(file.read_text(encoding="utf-8"))
    assert raw == {
        "schema_version": 1,
        "types": [{"name": "居中", "key": "7"}, {"name": "其它", "key": ""}],
    }
    names = [r.name for r in store.records()]
    assert names == ["问题大类", "常见问题", "我的方案"]

    store.update_scheme(
        "我的方案",
        [{"name": "居中", "key": "8"}, {"name": "其它", "key": ""}],
    )
    assert store.get("我的方案").types[0]["key"] == "8"

    # 复制（保留全部键位）
    store.copy_scheme("问题大类", "复制方案")
    assert store.get("复制方案").types == OFFICIAL_SCHEMES["问题大类"]
    assert store.get("复制方案").official is False

    # 重命名（文件名 = 方案名）
    store.rename_scheme("复制方案", "改名方案")
    assert not (tmp_path / "issue_schemes" / "复制方案.json").exists()
    assert (tmp_path / "issue_schemes" / "改名方案.json").is_file()
    assert store.get("改名方案") is not None
    # 仅大小写重命名
    store.rename_scheme("改名方案", "改名方案2")
    assert store.get("改名方案2") is not None

    # 删除
    store.delete_scheme("我的方案")
    assert store.get("我的方案") is None
    assert not (tmp_path / "issue_schemes" / "我的方案.json").exists()

    # 禁止：官方保留名 / 不存在 / 修改官方
    with pytest.raises(SchemeValidationError):
        store.create_scheme("常见问题", [{"name": "其它", "key": ""}])
    with pytest.raises(SchemeValidationError):
        store.update_scheme("常见问题", [{"name": "其它", "key": ""}])
    with pytest.raises(SchemeValidationError):
        store.delete_scheme("常见问题")
    with pytest.raises(SchemeValidationError):
        store.rename_scheme("常见问题", "新名字")
    with pytest.raises(SchemeValidationError):
        store.delete_scheme("不存在")

    # 大小写不敏感判重
    store.create_scheme("Foo", [{"name": "其它", "key": ""}])
    with pytest.raises(SchemeValidationError):
        store.create_scheme("foo", [{"name": "其它", "key": ""}])

    # 非 JSON 文件与临时文件被忽略
    (tmp_path / "issue_schemes" / "readme.txt").write_text("x", encoding="utf-8")
    (tmp_path / "issue_schemes" / "Foo.json.tmp").write_text("{", encoding="utf-8")
    store.refresh()
    assert store.get("readme") is None
    assert store.get("Foo") is not None


@pytest.mark.parametrize("new_name", ["新方案", "draft"])
def test_failed_rename_commit_restores_original_file(tmp_path: Path, new_name: str):
    store = IssueSchemeStore(tmp_path)
    store.create_scheme("Draft", [{"name": "校对", "key": "8"}])
    original = {p.name: p.read_bytes() for p in tmp_path.iterdir()}

    def fail(name):
        assert name == new_name
        assert "复核" in store.path_for(name).read_text(encoding="utf-8")
        raise OSError("read only")

    with pytest.raises(SchemeWriteError, match="read only"):
        store.rename_scheme(
            "Draft", new_name, [{"name": "复核", "key": "9"}], commit_name=fail,
        )
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == original
    store.refresh()
    assert store.resolve_active("Draft") == "Draft"


def test_normalization_needs_writeback_only_when_saved(tmp_path: Path):
    folder = tmp_path / "issue_schemes"
    store = IssueSchemeStore(folder)
    file = folder / "缺其它.json"
    file.write_text(_payload([{"name": "居中", "key": "1"}]), encoding="utf-8")
    store.refresh()
    record = store.get("缺其它")
    assert record is not None and record.usable
    assert record.types[-1] == {"name": "其它", "key": ""}
    assert record.needs_writeback is True
    # 加载规范化只在内存；磁盘尚未写回
    assert "其它" not in file.read_text(encoding="utf-8")
    store.update_scheme("缺其它", record.types)
    assert store.get("缺其它").needs_writeback is False
    disk = json.loads(file.read_text(encoding="utf-8"))
    assert disk["types"][-1] == {"name": "其它", "key": ""}


def test_invalid_custom_scheme_retained_and_editable_rename(tmp_path: Path):
    folder = tmp_path / "issue_schemes"
    store = IssueSchemeStore(folder)
    bad = folder / "坏方案.json"
    bad.write_text("{ not json", encoding="utf-8")
    wrong_version = folder / "旧版本.json"
    wrong_version.write_text(_payload([{"name": "其它", "key": ""}], version=99), encoding="utf-8")
    store.refresh()
    records = store.records()
    names = [r.name for r in records]
    assert "坏方案" in names and "旧版本" in names
    bad_rec = store.get("坏方案")
    assert bad_rec.usable is False
    assert bad_rec.parse_failed is True
    assert "JSON 解析失败" in bad_rec.error
    assert bad_rec.types == []
    assert bad.exists(), "无效文件原样保留"
    version_rec = store.get("旧版本")
    assert version_rec.usable is False
    assert "schema_version" in version_rec.error

    # 通过重命名提交合法内容 → 恢复为可用方案
    store.rename_scheme("坏方案", "修好的方案", [{"name": "居中", "key": "7"}, {"name": "其它", "key": ""}])
    assert not bad.exists()
    assert (folder / "修好的方案.json").is_file()
    assert store.get("修好的方案").usable


def test_official_external_edits_and_recovery(tmp_path: Path):
    folder = tmp_path / "issue_schemes"
    store = IssueSchemeStore(folder)
    custom_payload = _payload([
        {"name": "自定义类型", "key": "9"},
        {"name": "其它", "key": ""},
    ])

    # 1) 官方文件被外部改成合法内容：照常加载，不改回内置
    (folder / "问题大类.json").write_text(custom_payload, encoding="utf-8")
    store.refresh()
    rec = store.get("问题大类")
    assert rec.usable and rec.official
    assert rec.types[0] == {"name": "自定义类型", "key": "9"}
    assert (folder / "问题大类.json").read_text(encoding="utf-8") == custom_payload

    # 2) 缺「其它」：与自建方案一样在内存规范化，不写回官方文件
    missing_other = _payload([{"name": "只有居中", "key": "8"}])
    (folder / "常见问题.json").write_text(missing_other, encoding="utf-8")
    store.refresh()
    rec2 = store.get("常见问题")
    assert rec2.usable
    assert rec2.types[-1] == {"name": "其它", "key": ""}
    assert (folder / "常见问题.json").read_text(encoding="utf-8") == missing_other

    # 3) 真正损坏：覆盖恢复两套官方文件（只改内容没改名的另一套也被覆盖）
    (folder / "问题大类.json").write_text("{ broken", encoding="utf-8")
    store.refresh()
    assert store.get("问题大类").usable
    assert store.get("问题大类").types == OFFICIAL_SCHEMES["问题大类"]
    assert store.get("常见问题").types == OFFICIAL_SCHEMES["常见问题"]
    assert json.loads((folder / "常见问题.json").read_text(encoding="utf-8"))["types"] == OFFICIAL_SCHEMES["常见问题"]

    # 4) 官方文件缺失：每次启动自动补回；被外部改名的旧文件成为自建方案
    (folder / "问题大类.json").unlink()
    renamed = folder / "改名后的问题大类.json"
    renamed.write_text(custom_payload, encoding="utf-8")
    store.refresh()
    assert (folder / "问题大类.json").is_file()
    assert store.get("问题大类").types == OFFICIAL_SCHEMES["问题大类"]
    renamed_rec = store.get("改名后的问题大类")
    assert renamed_rec is not None and not renamed_rec.official and renamed_rec.usable


def test_resolve_active_fallback_and_conflicts(tmp_path: Path):
    store = IssueSchemeStore(tmp_path / "issue_schemes")
    store.create_scheme("自建", [{"name": "居中", "key": "7"}, {"name": "其它", "key": ""}])

    assert store.resolve_active("自建", None) == "自建"
    assert store.resolve_active("不存在", None) == "常见问题"
    # 自建与核心冲突：回退默认官方方案
    assert store.resolve_active(
        "自建", lambda rec: rec.name == "自建"
    ) == "常见问题"
    # 当前官方方案冲突：同样回退默认官方方案；默认也冲突且可用自建存在时退到自建
    assert store.resolve_active(
        "问题大类", lambda rec: rec.name == "问题大类"
    ) == "常见问题"
    assert store.resolve_active(
        "问题大类", lambda rec: rec.name in ("问题大类", "常见问题")
    ) == "自建"


def test_restore_official_overwrites_both(tmp_path: Path):
    folder = tmp_path / "issue_schemes"
    store = IssueSchemeStore(folder)
    changed = _payload([{"name": "外部改的", "key": "9"}, {"name": "其它", "key": ""}])
    (folder / "问题大类.json").write_text(changed, encoding="utf-8")
    (folder / "常见问题.json").write_text(changed, encoding="utf-8")
    store.create_scheme("自建", [{"name": "其它", "key": ""}])
    store.refresh()
    store.restore_official()
    assert store.get("问题大类").types == OFFICIAL_SCHEMES["问题大类"]
    assert store.get("常见问题").types == OFFICIAL_SCHEMES["常见问题"]
    assert store.get("自建").usable, "自建方案保留"


def test_store_rejects_official_modification_api(tmp_path: Path):
    store = IssueSchemeStore(tmp_path / "issue_schemes")
    with pytest.raises(SchemeValidationError):
        store.update_scheme("问题大类", [{"name": "其它", "key": ""}])
