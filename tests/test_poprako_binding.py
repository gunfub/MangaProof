# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""进度文件中的平台扩展在载入、恢复和同步后的兼容性。"""

import json

import pytest

from mangaproof.poprako.binding import PoprakoBinding
from mangaproof.poprako.models import PageArtwork
from mangaproof.review.persistence import load_task, save_task
from mangaproof.review.recovery import (
    ACTION_CLEAR_FAILED,
    ACTION_IGNORE_DIFFERENCES,
    rebuild_recovered_task,
)
from mangaproof.review.state import TaskState


@pytest.mark.parametrize("raw", [
    {}, {"integrations": None}, {"integrations": ["poprako"]},
    {"integrations": {"poprako": "bad"}}, {"integrations": {"poprako": {"pages": []}}},
])
def test_missing_or_malformed_binding_opens_as_empty_without_rewriting(raw):
    task = TaskState.from_dict(raw)
    assert PoprakoBinding.from_task(task) == PoprakoBinding()
    extensions = raw.get("integrations")
    assert task.to_dict()["integrations"] == (extensions if isinstance(extensions, dict) else {})


@pytest.mark.parametrize("bad", [True, -2, None, "?", [], {}, 1.5, float("inf")])
def test_bad_values_fall_back_independently(bad):
    task = TaskState(integrations={"poprako": {
        "team_id": True, "workset_id": "set", "comic_id": ["comic"],
        "chapter_id": "ch", "chapter_label": "第一话", "last_upload_at": {},
        "last_issue_count": bad, "last_page_count": "5",
    }})
    assert PoprakoBinding.from_task(task) == PoprakoBinding(
        workset_id="set", chapter_id="ch", chapter_label="第一话", last_page_count=5,
    )


def test_snapshot_and_edits_stay_separate_until_written():
    old = {"001.psd": "p1"}
    task = TaskState(integrations={"poprako": {"chapter_id": "ch", "pages": old}})
    binding = PoprakoBinding.from_task(task)
    old.clear()
    assert binding.pages == {"001.psd": "p1"}
    edited = binding.restore_pages("ch", ["001.psd"], [PageArtwork("p1", 0, None, True, None)])
    edited.clear()
    assert binding.pages == {"001.psd": "p1"}
    task.integrations["poprako"] = {"extra": True}
    binding.write_to(task)
    assert PoprakoBinding.from_task(task) == binding
    assert task.to_dict()["integrations"]["poprako"]["extra"] is True


@pytest.mark.parametrize(("chapter", "extra", "expected"), [
    ("other", {}, None),
    ("ch", {"gone.psd": "p2"}, {"001.psd": "p1"}),
    ("ch", {"002.psd": "gone"}, {"001.psd": "p1"}),
    ("ch", {"002.psd": "gone", "gone.psd": "p2"}, None),
    ("ch", {"002.psd": None, "bad.psd": []}, None),
])
def test_restore_requires_same_chapter_and_half_the_original_page_entries(chapter, extra, expected):
    pages = {"001.psd": "p1", **extra}
    task = TaskState(integrations={"poprako": {"chapter_id": "ch", "pages": pages}})
    artworks = [PageArtwork(pid, i, None, True, None) for i, pid in enumerate(("p1", "p2"))]
    binding = PoprakoBinding.from_task(task)
    assert binding.restore_pages(chapter, ["001.psd", "002.psd"], artworks) == expected


@pytest.mark.parametrize("action", [ACTION_CLEAR_FAILED, ACTION_IGNORE_DIFFERENCES])
def test_recovery_round_trip_retains_opaque_integrations(tmp_path, action):
    path = tmp_path / "progress.json"
    psd = tmp_path / "001.psd"
    psd.write_bytes(b"current")
    extensions = {
        "poprako": {
            "chapter_id": "ch",
            "pages": {psd.name: "p1", "missing.psd": "p2"},
            "extra": {"nested": [True, None, 3]},
        },
        "other": {"chapter_id": "elsewhere"},
        "unknown": [None, {"x": 2}],
    }
    original = {
        "schema_version": 1, "task_type": "folder",
        "files": [{"relative_path": psd.name, "size": 3}], "integrations": extensions,
    }
    path.write_text(json.dumps(original), encoding="utf-8")
    task = load_task(path)
    recovered = rebuild_recovered_task(task, action, [psd], tmp_path, tmp_path, [psd.name])
    save_task(recovered, path)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["schema_version"] == 1
    assert saved["integrations"] == extensions
