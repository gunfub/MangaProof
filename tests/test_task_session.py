# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""监制会话的选择、导航、重开与交接。不构造 Qt 对象或 PSD 文档。"""

from dataclasses import FrozenInstanceError
from unittest.mock import Mock

import pytest

from mangaproof.review.session import Position, TaskSession
from mangaproof.review.state import FAILED, PASSED, UNREVIEWED, FileRecord, TaskState


@pytest.fixture
def session(tmp_path):
    s = TaskSession()
    files = ["a.psd", "zero.psd", "broken.psd", "b.psd"]
    task = TaskState(
        task_type="folder", current_file="a.psd", current_layer="2",
        files=[FileRecord(rel, rel, 1) for rel in files],
    )
    ids = {"a.psd": ["0", "1", "2"], "b.psd": ["0", "1", "2"], "zero.psd": []}
    names = {rel: [f"图层 {lid}" for lid in layers] for rel, layers in ids.items()}
    s.bind(task, tmp_path, ids, names)
    ids["a.psd"].clear()
    names["a.psd"].clear()
    return s


def test_restore_and_switch_use_different_priorities(session):
    s = session
    assert s.position == Position()
    assert s.initial_file == "a.psd"
    assert s.layer_names("a.psd") == ("图层 0", "图层 1", "图层 2")
    restored = s.file_target(s.initial_file, restore=True)
    assert restored == Position("a.psd", 2, "2")
    assert s.file_target("a.psd") == Position("a.psd", 0, "0")
    assert s.select(restored)
    assert s.adjacent_file(-1) is None and s.adjacent_file(1) == "zero.psd"
    assert s.file_at(-1) is None and s.file_at(4) is None
    assert s.layer_at(-1) is None and s.layer_at(3) is None
    # 另一页的同名编号不能覆盖已完成页最后一次选中的图层。
    for rel in ("a.psd", "b.psd"):
        for lid in s.layer_ids(rel):
            s.task.set_status(rel, lid, PASSED)
    assert not s.all_reviewed()
    s.register_layers("broken.psd", [], [])
    assert s.all_reviewed()
    assert s.file_target("b.psd") == Position("b.psd", 0, "0")
    assert s.select(s.file_target("b.psd"))
    assert s.select(s.layer_at(1))
    assert s.adjacent_file(1) is None
    assert s.file_target("a.psd") == restored


def test_invalid_saved_file_and_layer_fall_back_to_first_unreviewed(session):
    s = session
    task = s.task
    task.current_file = "broken.psd"
    task.current_layer = "2"
    task.set_status("a.psd", "0", FAILED)
    s.bind(task, s.base_dir, {"a.psd": ["0", "1", "2"]}, {"a.psd": ["A", "B", "C"]})
    assert s.initial_file == "a.psd"
    assert s.file_target(s.initial_file, restore=True) == Position("a.psd", 1, "1")
    task.current_layer = "missing"
    task.current_file = "a.psd"
    s.bind(task, s.base_dir, {"a.psd": ["0", "1"]}, {"a.psd": ["A", "B"]})
    assert s.file_target(s.initial_file, restore=True) == Position("a.psd", 1, "1")


def test_preview_and_rejected_target_do_not_change_saved_position(session):
    s = session
    assert s.select(s.file_target("a.psd"))
    original = s.position
    previous = s.revision
    assert s.file_target("b.psd") is not None
    assert s.file_target("broken.psd") is None
    assert not s.select(Position("broken.psd"))
    assert not s.select(Position("b.psd", 10, "0"))
    assert not s.select(Position("b.psd", 2, "1"))
    assert not s.select(Position("zero.psd", 1, "1"))
    assert s.revision == previous and s.position == original
    assert s.task.current_file == original.file and s.task.current_layer == original.layer_id
    with pytest.raises(FrozenInstanceError):
        original.index = 99


def test_keyboard_navigation_skips_unreadable_pages_but_keeps_their_list_rows(session):
    assert session.select(session.file_target("zero.psd"))
    assert session.file_at(2) == "broken.psd"
    assert session.adjacent_file(1) == "b.psd"
    assert session.select(session.file_target("b.psd"))
    assert session.adjacent_file(-1) == "zero.psd"


def test_zero_layers_are_distinct_from_an_unreadable_file(session):
    s = session
    assert s.file_status("zero.psd") == PASSED
    assert s.file_status("broken.psd") == UNREVIEWED
    assert s.select(s.file_target("zero.psd"))
    assert s.position == Position("zero.psd")
    assert s.task.current_file == "zero.psd" and not s.task.current_layer
    assert not s.task.reviews and not s.all_reviewed()
    assert s.counts()["files"] == 3
    s.register_layers("broken.psd", [], [])
    assert s.file_status("broken.psd") == PASSED
    assert s.counts()["files"] == 4


def test_next_unreviewed_wraps_within_page_before_changing_files(session):
    s = session
    assert s.select(s.file_target("a.psd"))
    assert s.next_unreviewed() == Position("a.psd", 1, "1")
    assert s.select(s.layer_at(2))
    s.task.set_status("a.psd", "2", FAILED)
    assert s.next_unreviewed() == Position("a.psd", 0, "0")
    s.task.set_status("a.psd", "0", PASSED)
    s.task.set_status("a.psd", "1", PASSED)
    s.task.set_status("b.psd", "0", PASSED)
    assert s.next_unreviewed() == Position("b.psd", 1, "1")
    assert s.select(s.next_unreviewed())
    s.task.set_status("b.psd", "1", PASSED)
    s.task.set_status("b.psd", "2", FAILED)
    assert s.next_unreviewed() is None and not s.all_reviewed()
    s.register_layers("broken.psd", [], [])
    assert s.next_unreviewed() is None and s.all_reviewed()
    s.task.set_status("a.psd", "2", UNREVIEWED)
    assert s.next_unreviewed() == Position("a.psd", 2, "2")


def test_next_unreviewed_uses_the_same_first_occurrence_order_as_page_navigation(tmp_path):
    paths = ["a.psd", "b.psd", "a.psd", "c.psd"]
    task = TaskState(task_type="folder", files=[FileRecord(p, p, 1) for p in paths])
    ids = {"a.psd": ["1"], "b.psd": ["1"], "c.psd": ["1", "2"]}
    session = TaskSession()
    session.bind(task, tmp_path, ids, ids)
    assert session.select(session.file_target("b.psd"))
    task.set_status("b.psd", "1", PASSED)
    assert session.adjacent_file(1) == "c.psd"
    assert session.next_unreviewed() == Position("c.psd", 0, "1")
    assert session.select(session.next_unreviewed())
    assert session.file_index == 3 and session.adjacent_file(-1) == "b.psd"
    task.set_status("c.psd", "1", PASSED)
    assert session.next_unreviewed() == Position("c.psd", 1, "2")
    task.set_status("c.psd", "2", PASSED)
    assert session.next_unreviewed() == Position("a.psd", 0, "1")
    assert [record.relative_path for record in task.files] == paths


def test_reopen_requires_saved_and_unchanged_progress(session, tmp_path):
    s = session
    assert s.progress_path == tmp_path / ".mangaproof.json"
    assert s.prepare_open("folder", tmp_path, save_current=lambda: False) is None
    save = Mock(return_value=True)
    other = s.prepare_open("single", tmp_path / "a.psd", save_current=save)
    save.assert_not_called()
    assert not other.reopening and other.progress == tmp_path / "a.mangaproof.json"
    request = s.prepare_open("folder", tmp_path, save_current=save)
    save.assert_called_once()
    assert request.reopening and s.can_accept(request)
    assert s.select(s.file_target("b.psd"))
    assert not s.can_accept(request) and s.can_accept(other)
    request = s.prepare_open("folder", tmp_path, save_current=save)
    s.mark_changed()
    assert not s.can_accept(request)


def test_release_and_new_task_reset_indices_and_history(session, tmp_path):
    s = session
    assert s.select(s.file_target("a.psd", restore=True))
    snapshot = s.layer_snapshot()
    snapshot["a.psd"].pop()
    assert s.layer_ids("a.psd") == ("0", "1", "2")
    s.release()
    assert s.position == Position() and s.task is None and s.base_dir is None
    assert s.progress_path is None and s.initial_file == ""
    assert s.next_unreviewed() is None and not s.all_reviewed()
    assert not s.layer_snapshot() and not s.layer_names("a.psd")
    assert snapshot["b.psd"] == ["0", "1", "2"]
    task = TaskState(files=[FileRecord("a.psd", "a.psd", 1)])
    s.bind(task, tmp_path, {"a.psd": ["1", "2"]}, {"a.psd": ["one", "two"]})
    assert s.progress_path == tmp_path / "a.mangaproof.json"
    assert s.file_target("a.psd", restore=True) == Position("a.psd", 0, "1")


def test_failed_save_blocks_snapshot_and_keeps_current_task_for_retry(session, tmp_path):
    s = session
    task = s.task
    write = Mock()
    request = s.prepare_open("folder", tmp_path, save_current=lambda: s.save(write))
    assert s.can_accept(request)
    write.assert_called_once_with(task, tmp_path / ".mangaproof.json")
    write.side_effect = OSError("磁盘满")
    assert not s.save(write)
    assert s.task is task and s.save_error == "磁盘满"
    assert not s.can_accept(request)
    write.side_effect = None
    assert s.save(write) and not s.save_error
    s.release()
    write.reset_mock()
    assert s.save(write)
    write.assert_not_called()


def test_invalid_scan_and_stale_layer_index_do_not_replace_position(session):
    s = session
    assert s.select(s.file_target("a.psd"))
    position = s.position
    with pytest.raises(ValueError):
        s.bind(s.task, s.base_dir, {"a.psd": ["new"]}, {"a.psd": []})
    with pytest.raises(ValueError):
        s.register_layers("unknown.psd", [], [])
    with pytest.raises(ValueError):
        s.register_layers("a.psd", [], [])
    old = s.file_target("b.psd")
    s.register_layers("b.psd", ["new"], ["新图层"])
    assert not s.select(old)
    assert s.position == position and s.task.current_file == position.file
    assert s.select(s.file_target("b.psd"))
    assert s.task.current_layer == "new"
