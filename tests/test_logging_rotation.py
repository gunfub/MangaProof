# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""日志轮转回归测试：磁盘占用有上界、最旧备份被覆盖删除、启动清理越界文件。

覆盖：
- 小记录持续写入不触发轮转；
- 超过阈值触发滚动，且备份链最多保留 backupCount 份（最旧被删除）；
- logs/ 总占用不超过 (backupCount + 1) × maxBytes；
- setup_logging 启动时清除编号越界的历史轮转文件，且不误删其他文件。

运行：uv run python -m pytest tests/test_logging_rotation.py -v
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from mangaproof.utils import logging_setup as ls

MAX_BYTES = 2 * 1024 * 1024
BACKUP_COUNT = 3
BASE = "mangaproof.log"


@pytest.fixture
def configured_logging(tmp_path):
    with ls.use_logging(tmp_path) as logger:
        yield tmp_path / "logs", logger


def test_small_writes_do_not_rotate(configured_logging):
    log_dir, logger = configured_logging
    for _ in range(100):
        logger.info("y" * 1024)
    assert not (log_dir / f"{BASE}.1").exists()
    assert (log_dir / BASE).stat().st_size < MAX_BYTES


def test_rotation_caps_backups_and_drops_oldest(configured_logging):
    log_dir, logger = configured_logging

    # 每条记录都超过阈值：每次写入前都触发一次滚动
    big = "x" * (MAX_BYTES + 4096)
    for _ in range(5):
        logger.info(big)

    names = sorted(p.name for p in log_dir.glob(f"{BASE}*"))
    assert names == [BASE, f"{BASE}.1", f"{BASE}.2", f"{BASE}.3"], names
    # 最旧的备份被覆盖删除，绝不出现超出保留份数的编号
    assert not (log_dir / f"{BASE}.4").exists()

    # 磁盘占用上界：(backupCount + 1) × maxBytes（含少量写穿余量）
    total = sum(p.stat().st_size for p in log_dir.glob(f"{BASE}*"))
    assert total <= MAX_BYTES * (BACKUP_COUNT + 1) + 64 * 1024, total


def test_sweep_removes_only_out_of_range_backups(tmp_path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    keep = [BASE, f"{BASE}.1", f"{BASE}.2", f"{BASE}.3", f"{BASE}.0"]
    stale = [f"{BASE}.4", f"{BASE}.5", f"{BASE}.12"]
    decoys = [
        f"{BASE}.bak-20260822",   # 非纯数字后缀：不动
        f"{BASE}.x",              # 非纯数字后缀：不动
        "other.log.1",            # 其他日志：不动
    ]
    for name in keep + stale + decoys:
        (log_dir / name).write_text("junk", encoding="utf-8")

    with ls.use_logging(tmp_path):
        pass

    remaining = sorted(p.name for p in log_dir.iterdir())
    assert remaining == sorted(keep + decoys), remaining


def test_setup_logging_triggers_sweep(tmp_path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / f"{BASE}.9").write_text("old", encoding="utf-8")

    with ls.use_logging(tmp_path):
        assert not (log_dir / f"{BASE}.9").exists()
        assert (log_dir / BASE).exists()


def test_logging_restores_host_and_outer_directory_after_error(tmp_path, capsys):
    logger = logging.getLogger("mangaproof")
    original_level = logger.level
    # 文件以 w 模式打开，关闭后不会被下条记录重新打开，能查出误关宿主输出。
    host_path = tmp_path / "host.log"
    host = logging.FileHandler(host_path, mode="w", encoding="utf-8")
    logger.addHandler(host)
    child = ls.get_logger("test")
    first, second = tmp_path / "first", tmp_path / "second"
    try:
        with ls.use_logging(first):
            child.info("before-nested")
            with pytest.raises(RuntimeError, match="failed"):
                with ls.use_logging(second):
                    ls.setup_logging(second)
                    ls.setup_logging(second)
                    child.info("during-nested")
                    raise RuntimeError("failed")
            child.info("after-nested")
        assert logger.level == original_level
        child.warning("host-only")
    finally:
        logger.removeHandler(host)
        host.close()

    outer = (first / "logs" / BASE).read_text(encoding="utf-8")
    inner = (second / "logs" / BASE).read_text(encoding="utf-8")
    assert outer.count("before-nested") == outer.count("after-nested") == 1
    assert "during-nested" not in outer and "host-only" not in outer
    assert inner.count("during-nested") == 1
    assert "before-nested" not in inner and "after-nested" not in inner
    assert "host-only" not in inner
    assert host_path.read_text(encoding="utf-8").splitlines() == [
        "before-nested", "during-nested", "after-nested", "host-only",
    ]
    assert capsys.readouterr().err.count("during-nested") == 1


def test_unwritable_log_file_does_not_break_console_or_next_launch(tmp_path, capsys):
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "logs").touch()
    with ls.use_logging(bad) as logger:
        logger.info("only-console")
    with ls.use_logging(tmp_path) as logger:
        logger.info("also-file")
    assert capsys.readouterr().err.count("only-console") == 1
    log = (tmp_path / "logs" / BASE).read_text(encoding="utf-8")
    assert "only-console" not in log and log.count("also-file") == 1
