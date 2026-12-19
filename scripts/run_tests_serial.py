#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""离屏收集测试，再分组串行执行。省略路径时覆盖 tests/ 下的全部用例。"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import suppress
from itertools import batched
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
REPORT = "MANGAPROOF_SERIAL_REPORT"
# 也覆盖通过 tests/*_ui.py 间接启动 Qt 的测试文件。
GUI_MARKERS = (
    "QT_QPA_PLATFORM", "QApplication", "from PySide6", "import PySide6",
    "mangaproof.ui", "_ui import",
)

# 每个子进程通过 pytest -p 加载本模块一次。保留原始 nodeid 和各阶段结果，
# 以便识别 setup 跳过、teardown 失败以及同一用例被执行两次等情况。
_reports: list[tuple[str, str, str]] = []


def pytest_runtest_logreport(report):
    _reports.append((report.nodeid, report.when, report.outcome))


def pytest_sessionfinish(session):
    data = [[item.nodeid for item in session.items], _reports]
    Path(os.environ[REPORT]).write_text(json.dumps(data), encoding="utf-8")


def _groups(nodes: list[str]):
    """每组返回 pytest 参数及应执行的 nodeid，轻量组按文件传参以免命令行过长。"""
    files = defaultdict(list)
    for node in nodes:
        files[node.partition("::")[0]].append(node)
    light, separate = [], []
    for name, ids in files.items():
        path = ROOT / name
        source = path.read_text(encoding="utf-8")
        if path.name == "test_gui_smoke.py":
            for batch in batched(ids, 8):
                separate.append((batch, batch))
        elif any(marker in source for marker in GUI_MARKERS):
            separate.append(([name], ids))
        else:
            light.append(name)
    if light:
        yield light, [node for name in light for node in files[name]]
    yield from separate


def _environment(work: Path) -> dict[str, str]:
    env = dict(
        os.environ, QT_QPA_PLATFORM="offscreen", PYTHONFAULTHANDLER="1",
        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PYTEST_ADDOPTS="", PYTEST_PLUGINS="",
    )
    for key in ("XDG_CACHE_HOME", "TEMP", "TMP", "TMPDIR"):
        directory = work / key
        directory.mkdir()
        env[key] = str(directory)
    for key in (
        "OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS",
        "VECLIB_MAXIMUM_THREADS", "BLIS_NUM_THREADS", "NUMEXPR_NUM_THREADS",
    ):
        env[key] = "1"
    return env


def _wait(process: subprocess.Popen, timeout: int) -> int:
    try:
        code = process.wait(timeout=timeout)
    finally:
        # 中断和超时原样向上报告，先回收本组尚未退出的测试进程。
        if process.returncode is None:
            if os.name == "posix":
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
            process.wait()
    # POSIX 下只检查本次创建的会话，主进程崩溃时也不能留下在跑的子进程。
    if os.name == "posix":
        with suppress(ProcessLookupError):
            os.killpg(process.pid, 0)
            os.killpg(process.pid, signal.SIGKILL)
            raise RuntimeError(f"pytest 退出后仍有子进程，已终止该组 (exit={code})")
    return code


def _pytest(paths, env, report, options, *, collect=False):
    cmd = [
        sys.executable, "-u", "-m", "pytest", "-p", "scripts.run_tests_serial",
        "-p", "no:cacheprovider", "-ra", "--tb=short",
        "-o", f"faulthandler_timeout={options.test_timeout}",
        "-o", "faulthandler_exit_on_timeout=true",
        *(["--collect-only", "-qqq"] if collect else ["-q"]), "--", *paths,
    ]
    with subprocess.Popen(
        cmd, cwd=ROOT, env={**env, REPORT: str(report)}, start_new_session=os.name == "posix",
    ) as process:
        code = _wait(process, options.timeout)
    if code not in (0, 1) or not report.is_file() or (collect and code):
        raise RuntimeError(f"pytest 异常结束或未生成结果 (exit={code})")
    nodes, reports = json.loads(report.read_text(encoding="utf-8"))
    return code, nodes, reports


def _check(expected, code, nodes, reports):
    steps = defaultdict(dict)
    for node, when, outcome in reports:
        if when in steps[node]:
            raise RuntimeError(f"重复执行 {node} ({when})")
        steps[node][when] = outcome
    wanted = Counter(expected)
    for actual in (Counter(nodes), Counter(steps.keys())):
        if actual != wanted:
            raise RuntimeError(
                f"与收集结果不符，缺少 {list(wanted - actual)[:5]}，多出 {list(actual - wanted)[:5]}"
            )
    totals = Counter()
    for node, phases in steps.items():
        required = {"setup", "teardown"}
        if phases.get("setup") == "passed":
            required.add("call")
        if phases.keys() != required:
            raise RuntimeError(f"执行阶段不完整 {node} {phases}")
        outcome = max(phases.values(), key=("passed", "skipped", "failed").index)
        totals[outcome] += 1
    if code != int(bool(totals["failed"])):
        raise RuntimeError(f"退出码 {code} 与测试结果不符 {totals}")
    return totals


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="*", default=["tests"], help="项目内测试文件或目录")
    parser.add_argument("--test-timeout", type=int, default=90, help="单项超时秒数（默认 90）")
    parser.add_argument("--timeout", type=int, default=600, help="收集或每组超时秒数（默认 600）")
    options = parser.parse_args()
    if REPORT in os.environ:
        parser.error("不可嵌套运行串行验证")
    if min(options.timeout, options.test_timeout) <= 0:
        parser.error("超时秒数必须为正")
    if any("::" in path for path in options.paths):
        parser.error("只接受测试文件或目录，指定单项请直接使用 pytest")
    with TemporaryDirectory(prefix="mangaproof-tests-") as tmp:
        work = Path(tmp)
        env = _environment(work)
        print("离屏收集中…", flush=True)
        _, nodes, _ = _pytest(options.paths, env, work / "collect.json", options, collect=True)
        if not nodes or len(set(nodes)) != len(nodes):
            raise RuntimeError("收集结果为空或存在重复 nodeid")
        groups = list(_groups(nodes))
        if Counter(node for _, group in groups for node in group) != Counter(nodes):
            raise RuntimeError("分组与收集结果不符")
        print(f"共 {len(nodes)} 项，{len(groups)} 组")
        totals = Counter()
        for index, (paths, expected) in enumerate(groups, 1):
            name = paths[0] if len(paths) == 1 else f"{len(paths)} 个文件"
            if "::" in paths[0]:
                name = paths[0] + " …"
            print(f"[{index}/{len(groups)}] {name}（{len(expected)} 项）", flush=True)
            result = _pytest(paths, env, work / f"{index}.json", options)
            totals.update(_check(expected, *result))
        print(
            f"逐项匹配 {len(nodes)} 项，通过 {totals['passed']}，"
            f"跳过 {totals['skipped']}，失败 {totals['failed']}"
        )
        return int(bool(totals["failed"]))


if __name__ == "__main__":
    # pytest 在独立会话中运行，外部终止本脚本也应触发 _wait 的清理。
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit("串行验证已中断，未完成核对。")
    except subprocess.TimeoutExpired as exc:
        sys.exit(f"串行验证中止，收集或本组运行超过 {exc.timeout} 秒。")
    except (RuntimeError, OSError, ValueError) as exc:
        sys.exit(f"串行验证中止，未完成核对。{exc}")
