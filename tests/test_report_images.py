# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""通过实际报告和工作线程信号区分缺图、取消与导出失败。"""

from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
from PIL import Image
from reportlab.pdfgen.canvas import Canvas

from mangaproof.psd.document import PSDDocument
from mangaproof.report.generator import ReportCancelled, generate_report
from mangaproof.report.results import ResultKind
from mangaproof.review.state import FileRecord, TaskState
from mangaproof.ui import report_worker


def report_task(*files):
    task = TaskState(files=[FileRecord(name, name, 1) for name in files])
    for name in files:
        task.add_issue(name, "1", "对白", "漏字", "", (1, 1, 1, 1))
    return task, {name: ["1"] for name in files}


def test_missing_unreadable_and_unmerged_pages_keep_placeholder(tmp_path, monkeypatch, caplog):
    from psd_tools import PSDImage
    from psd_tools.api.layers import Group
    from psd_tools.constants import SectionDivider

    names = ("missing.psd", "broken.psd", "group.psd", "unmerged.psd", "absent.psd")
    (tmp_path / "broken.psd").write_bytes(b"8BPS")
    # 破坏组开始标记。psd-tools 1.18 对不成对的组分隔符抛 TypeError。
    path = tmp_path / "group.psd"
    psd = PSDImage.new("RGB", (4, 4))
    Group.new(psd, name="Group")
    psd.save(path)
    data = bytearray(path.read_bytes())
    offset = data.index(b"8BIMlsct") + 12
    assert int.from_bytes(data[offset:offset + 4]) == SectionDivider.BOUNDING_SECTION_DIVIDER
    data[offset:offset + 4] = SectionDivider.OPEN_FOLDER.to_bytes(4)
    path.write_bytes(data)
    source = SimpleNamespace(width=4, height=4, topil=lambda: None)

    def provide(name):
        if name == "absent.psd":
            return None
        return PSDDocument(tmp_path / name, psd=source if name == "unmerged.psd" else None)

    placeholders = set()
    draw = Canvas.drawCentredString

    def record(canvas, x, y, text, *args, **kwargs):
        if text == "页面图像不可用（PSD 未找到或无法读取）":
            placeholders.add(canvas.getPageNumber())
        return draw(canvas, x, y, text, *args, **kwargs)

    monkeypatch.setattr(Canvas, "drawCentredString", record)
    path = tmp_path / "out.pdf"
    generate_report(*report_task(*names), path, provide)
    assert path.read_bytes().rstrip().endswith(b"%%EOF")
    assert len(placeholders) == len(names)
    assert all(name in caplog.text for name in names[:-1])


@pytest.mark.parametrize("stage, error", [
    (stage, error)
    for stage in ("provider", "merged", "encoding")
    for error in (ReportCancelled, MemoryError, RuntimeError, TypeError)
] + [("encoding", OSError)])
def test_interrupted_report_keeps_previous_file_and_can_retry(tmp_path, monkeypatch, stage, error):
    path = tmp_path / "report.pdf"
    path.write_bytes(b"previous")
    task, layers = report_task("001.psd")
    pixels = np.ones((4, 4, 4), dtype=np.uint8)
    doc = SimpleNamespace(merged_np=Mock(return_value=pixels))
    provide = Mock(return_value=doc)
    with monkeypatch.context() as patch:
        if stage == "encoding":
            patch.setattr(Image.Image, "save", Mock(side_effect=error("中断")))
        else:
            (provide if stage == "provider" else doc.merged_np).side_effect = error("中断")
        with pytest.raises(error, match="中断"):
            generate_report(task, layers, path, provide)
    assert path.read_bytes() == b"previous"
    provide.side_effect = doc.merged_np.side_effect = None
    generate_report(task, layers, path, provide)
    assert b"/Subtype /Image" in path.read_bytes()


@pytest.mark.parametrize("error", [ReportCancelled, MemoryError, RuntimeError])
def test_worker_never_reports_success_when_document_open_aborts(tmp_path, monkeypatch, error):
    from psd_tools import PSDImage

    path = tmp_path / "out.pdf"
    worker = report_worker.ReportWorker(*report_task("001.psd"), path, tmp_path)
    results, failures = [], []
    worker.succeeded.connect(results.append)
    worker.failed.connect(failures.append)
    monkeypatch.setattr(PSDImage, "open", Mock(side_effect=error("读取中断")))
    worker.run()
    if error is ReportCancelled:
        assert [result.kind for result in results] == [ResultKind.CANCELLED] and not failures
    else:
        assert failures == ["读取中断"] and not results
    assert not path.exists()
