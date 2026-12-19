# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""核心逻辑冒烟测试（无 GUI）：加载、视觉边界、背景选择、相机、持久化验证、PDF。

运行：uv run python -m pytest tests/test_smoke.py -v
     （或直接 uv run python tests/test_smoke.py）
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from mangaproof.camera.camera import Camera
from mangaproof.camera.centering import layer_visual_bounds, layer_visual_center
from mangaproof.camera.zoom import fit_zoom
from mangaproof.psd.document import PSDDocument
from mangaproof.report.generator import generate_report, resolve_report_path
from mangaproof.review import persistence
from mangaproof.review.state import FAILED, PASSED, UNREVIEWED
from mangaproof.utils.natural_sort import natural_sorted

DATA_DIR = Path(__file__).parent / "data" / "chapter01"


def test_natural_sort():
    assert natural_sorted(["10.psd", "001.psd", "003.psd", "002.psd"]) == [
        "001.psd", "002.psd", "003.psd", "10.psd",
    ]
    assert natural_sorted(["010.psd", "2.psd", "002.psd"]) == ["002.psd", "2.psd", "010.psd"]


def test_fixture_files_are_real_artwork():
    """夹具完整性守卫：必须是美术真实 PSD，不能被占位夹具顶替。

    历史背景：`tests/make_test_psd.py` 会用 psd-tools 程序化生成 400x600 的
    英文层占位夹具（bg / dialogue_0x / text1 / text2 / 10.psd）。夹具改为真实
    美术 PSD 后该脚本已删除——它一旦被重新运行，就会**静默覆盖** `001.psd`
    等真实素材，而真实素材是手工维护、无法程序化重建的。这里把「真实素材」
    的特征写死成断言，作为最后一道防线：谁再把占位夹具放回来，测试立刻红。
    """
    expected = {
        "001.psd": (1024, 1536),
        "002.psd": (1024, 1536),
        "003.psd": (1024, 1536),
    }
    found = {p.name for p in DATA_DIR.glob("*.psd")}
    assert found == set(expected), (
        f"夹具文件集不符：{sorted(found)}；"
        "真实夹具应为 001/002/003.psd（10.psd 是已删除的占位夹具）"
    )
    for name, (w, h) in expected.items():
        path = DATA_DIR / name
        # 1) 真实素材远大于占位夹具（各约 11 MB vs 34～117 KB）
        assert path.stat().st_size > 1_000_000, (
            f"{name} 只有 {path.stat().st_size} 字节，疑似被占位夹具覆盖"
        )
        # 2) 画布尺寸
        doc = PSDDocument(path)
        assert doc.size == (w, h), (name, doc.size)
        names = [i.name for i in doc.layers]
        # 3) 精确 "bg" + 「bg 拷贝」双底图结构（真实素材特征）
        assert names[0] == "bg", (name, names[:3])
        assert "bg 拷贝" in names, (name, names[:3])
        # 4) 占位夹具的层名一个都不许回来
        legacy = {"dialogue_01", "dialogue_02", "dialogue_03", "text1", "text2"}
        assert not (legacy & set(names)), (name, sorted(legacy & set(names)))


def test_document_load_001():
    doc = PSDDocument(DATA_DIR / "001.psd")
    names = [info.name for info in doc.layers]
    # 真实夹具（美术完整 PSD）结构：bg（可见原版底图）+ bg 拷贝（已涂抹原文的
    # 修图底版）+「框内翻译」组内 10 个 type 文字层。隐藏图层不进入可监制列表；
    # 顺序为 psd-tools 迭代顺序（自下而上）。
    assert names[0] == "bg", names
    assert names[1] == "bg 拷贝", names
    assert len(doc.layers) == 12, names
    assert [i.image_mode for i in doc.layers[2:]] == ["topil_only"] * 10, names
    # 旧占位夹具的层名不应再出现（完整性守卫见 test_fixture_files_are_real_artwork）
    assert not ({"dialogue_01", "text1", "text2"} & set(names)), names
    # merged image 来自 PSD 自带数据，尺寸与画布一致
    merged = doc.merged_np()
    assert merged.shape == (1536, 1024, 4), merged.shape
    # 图层像素形状 = 该图层 bbox 尺寸（bg 为全画布）
    img = doc.layer_image(doc.layers[0].id)
    assert img.shape == (1536, 1024, 4), img.shape
    # bg 选择：精确 "bg"（可见原版底图 → 自动对比基准）
    assert doc.bg_layer_id() == doc.layers[0].id
    assert doc.layer_by_id(doc.bg_layer_id()).name == "bg"


def test_hidden_layers_excluded_from_structure():
    """隐藏图层（含隐藏组内的图层）不进入可监制结构。

    可监制图层列表是唯一数据源：图层面板、统计、预加载、返修单都由它派生，
    结构里剔除即处处忽略（不解析像素、不占内存、不计入进度）。
    """
    from PIL import Image
    from psd_tools import PSDImage
    from psd_tools.api.layers import Group, PixelLayer

    with tempfile.TemporaryDirectory() as tmp:
        canvas = Image.new("RGBA", (200, 200), (255, 255, 255, 255))
        box = Image.new("RGBA", (50, 50), (10, 10, 10, 255))
        psd = PSDImage.frompil(canvas)
        PixelLayer.frompil(canvas, psd, name="bg", top=0, left=0)
        PixelLayer.frompil(box, psd, name="top_visible", top=10, left=10)
        hidden = PixelLayer.frompil(box, psd, name="top_hidden", top=20, left=20)
        hidden.visible = False

        group_visible = Group.new(psd, name="visible_group")
        PixelLayer.frompil(box, psd, name="in_visible_group", top=30, left=30)
        group_visible.append(psd[-1])
        child_hidden = PixelLayer.frompil(
            box, psd, name="in_visible_group_hidden", top=40, left=40
        )
        child_hidden.visible = False
        group_visible.append(psd[-1])

        # 隐藏组：子层自身 visible=True，但在 Photoshop 里不显示
        group_hidden = Group.new(psd, name="hidden_group")
        group_hidden.visible = False
        PixelLayer.frompil(box, psd, name="in_hidden_group", top=50, left=50)
        group_hidden.append(psd[-1])

        # 隐藏组里再套一层组：整棵子树都不可见
        group_outer = Group.new(psd, name="hidden_outer")
        group_outer.visible = False
        group_inner = Group.new(group_outer, name="inner")
        PixelLayer.frompil(box, psd, name="deep_in_hidden_group", top=60, left=60)
        group_inner.append(psd[-1])

        path = Path(tmp) / "groups.psd"
        psd.save(path)

        doc = PSDDocument(path)
        names = [info.name for info in doc.layers]
        assert names == ["bg", "top_visible", "in_visible_group"], names
        # 编号沿用 PSD 内的索引路径（稳定），隐藏层只是不出现
        assert [info.id for info in doc.layers] == ["0.0", "0.1", "0.3.0"]
        assert all(info.visible for info in doc.layers)
        # 背景选择面向完整图层树，本例可见的精确 bg 优先
        assert doc.bg_layer_id() == doc.layers[0].id


def _make_psd(path: Path, layers) -> None:
    """按 (名字, 尺寸, 是否可见) 自下而上生成测试 PSD（ASCII 名）。"""
    from PIL import Image
    from psd_tools import PSDImage
    from psd_tools.api.layers import PixelLayer

    canvas = Image.new("RGBA", (200, 200), (255, 255, 255, 255))
    box = Image.new("RGBA", (50, 50), (10, 10, 10, 255))
    psd = PSDImage.frompil(canvas)
    for name, size, visible in layers:
        img = canvas if size == "page" else box
        layer = PixelLayer.frompil(img, psd, name=name, top=0, left=0)
        layer.visible = visible
    psd.save(path)


def test_hidden_bg_is_never_excluded():
    """隐藏的背景层永不被隐藏过滤排除（需求 §87）。

    bg 由需求 §24 的同一套判据在**全量图层**（含隐藏层）上选出；选中的
    那层即使隐藏也照常进可监制列表，`visible` 如实记为 False。否则隐藏
    过滤会把对比基准提前剔除，"最底部可见层"顶替成基准（真实工程文件里
    被隐藏的最底层原版底图就是这样被跳过的）。
    """
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "hidden_bg.psd"
        _make_psd(path, [
            ("bg", "page", False),          # 原版底图被隐藏
            ("top_visible", "box", True),
        ])

        doc = PSDDocument(path)
        assert [(i.id, i.name, i.visible) for i in doc.layers] == [
            ("0.0", "bg", False),
            ("0.1", "top_visible", True),
        ]
        # 基准仍是被隐藏的 bg，而不是上面那个可见的层
        assert doc.bg_layer_id() == "0.0"
        # 豁免不等于"假装可见"：像素照常可取（预加载 / 对比基准要用）
        assert doc.layer_image("0.0") is not None


def test_hidden_fallback_bg_is_never_excluded():
    """没有 bg 名时，最底部（隐藏的）兜底层同样永不被排除。

    豁免只给真正的背景层：压在基准之上、名字也不是 bg 的隐藏层照旧剔除。
    """
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "hidden_fallback.psd"
        _make_psd(path, [
            ("flatbase", "page", False),    # 无 bg 名 → 兜底选中的基准层
            ("top_visible", "box", True),
            ("sketch", "box", False),       # 普通隐藏层：不是 bg，照旧剔除
        ])

        doc = PSDDocument(path)
        assert [(i.id, i.name, i.visible) for i in doc.layers] == [
            ("0.0", "flatbase", False),
            ("0.1", "top_visible", True),
        ]
        assert doc.bg_layer_id() == "0.0"


def test_hidden_group_bg_is_never_excluded():
    """藏在隐藏组里的背景层同样永不被排除。

    隐藏组不再整棵子树直接跳过：bg 判定必须先看到全量图层，否则藏在
    隐藏文件夹里的基准层根本进不了候选集。
    """
    from PIL import Image
    from psd_tools import PSDImage
    from psd_tools.api.layers import Group, PixelLayer

    with tempfile.TemporaryDirectory() as tmp:
        canvas = Image.new("RGBA", (200, 200), (255, 255, 255, 255))
        box = Image.new("RGBA", (50, 50), (10, 10, 10, 255))
        psd = PSDImage.frompil(canvas)
        folder = Group.new(psd, name="hidden_folder")
        folder.visible = False
        PixelLayer.frompil(canvas, folder, name="bg", top=0, left=0)
        PixelLayer.frompil(box, psd, name="top_visible", top=10, left=10)
        path = Path(tmp) / "bg_in_hidden_group.psd"
        psd.save(path)

        doc = PSDDocument(path)
        assert [(i.id, i.name, i.visible) for i in doc.layers] == [
            ("0.0.0", "bg", False),
            ("0.1", "top_visible", True),
        ]
        assert doc.bg_layer_id() == "0.0.0"


def test_hidden_layer_above_bg_keeps_bg_probe_lazy():
    """隐藏层压在 bg 之上时不解析 bg：建结构阶段必须零像素提取。

    背景豁免需要 bg 判定（§24 要读像素），所以只在「隐藏层有可能是 bg」
    时才解析；打开任务是逐页建结构，普通文件不能平白多解一次全页像素。
    """
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "hidden_above.psd"
        _make_psd(path, [
            ("bg", "page", True),           # 可见且在最底部 → 不可能是隐藏层当 bg
            ("top_hidden", "box", False),
        ])

        doc = PSDDocument(path)
        assert [i.name for i in doc.layers] == ["bg"]
        assert doc.resolved_bg_layer_id() is None      # 建结构阶段未解析 bg
        assert doc.bg_layer_id() == "0.0"              # 真要基准时再解析


def test_statistics_ignore_hidden_layers():
    """已隐藏/已消失图层的历史监制记录不计入总体统计。"""
    from mangaproof.review.state import TaskState

    task = TaskState()
    # 001.psd 有 3 个可见层；其中 1 个"已隐藏"的旧记录不该被计入
    visible = {"001.psd": ["0.0", "0.1", "0.2"]}
    task.set_status("001.psd", "0.0", PASSED)
    task.set_status("001.psd", "0.1", FAILED)
    task.set_status("001.psd", "0.9", PASSED)      # 已隐藏图层（已不在列表里）
    counts = task.count_all(visible)
    assert counts == {
        "files": 1, "total": 3, "reviewed": 2,
        "passed": 1, "failed": 1, "unreviewed": 1, "issues": 0,
    }, counts
    # 隐藏层的记录仍留在文件里（不破坏数据），只是统计与进度按可见层算
    assert task.status_of("001.psd", "0.9") == PASSED
    assert len(task.reviews) == 3
    # 逐文件统计与总体口径一致
    assert task.count_file("001.psd", visible["001.psd"])["passed"] == 1


def test_layer_image_mode_split():
    """图层预热分流：type→topil_only，bg/最底部→topil，其余→composite。"""
    import numpy as np
    from psd_tools import PSDImage
    from psd_tools.api.layers import Group

    doc = PSDDocument(DATA_DIR / "001.psd")
    by_name = {info.name: info for info in doc.layers}
    # 迭代顺序自下而上：bg 是第一个（最底部）可见 pixel 层
    assert by_name["bg"].image_mode == "topil"
    # bg 拷贝 是顶层 pixel 层（非最底部）→ composite 路径
    assert by_name["bg 拷贝"].image_mode == "composite"
    # 「框内翻译」组内的 type 层 → 仅 topil
    type_names = [i.name for i in doc.layers if i.image_mode == "topil_only"]
    assert len(type_names) == 10, type_names

    # type 层视觉边界 = PS 预生成文字栅格的 alpha bbox（与 topil 一致），
    # 而不是整个 bbox 矩形（composite 不渲染字形，只会整块/全透明）
    text_name = type_names[0]
    vb = layer_visual_bounds(by_name[text_name])
    assert vb is not None
    # type 层嵌在「框内翻译」组里，需递归查找同名节点
    psd = PSDImage.open(DATA_DIR / "001.psd")

    def _find(node, name):
        if node.name == name:
            return node
        if isinstance(node, Group):
            for child in node:
                found = _find(child, name)
                if found is not None:
                    return found
        return None

    node = None
    for top in psd:
        node = _find(top, text_name)
        if node is not None:
            break
    assert node is not None and node.kind == "type", text_name
    img = np.asarray(node.topil().convert("RGBA"))
    ys, xs = np.where(img[:, :, 3] > 0)
    left, top = int(node.bbox[0]), int(node.bbox[1])
    expect = (left + int(xs.min()), top + int(ys.min()),
              left + int(xs.max()) + 1, top + int(ys.max()) + 1)
    assert vb == expect, (vb, expect)

    # type 层像素可提取、视觉边界已可用（WARM_ALL 预热路径）
    for name in type_names:
        info = by_name[name]
        img = doc.layer_image(info.id)
        assert img is not None and img.shape[2] == 4
        assert info.visual_bounds() is not None


def test_visual_bounds_and_center():
    doc = PSDDocument(DATA_DIR / "001.psd")
    # bg：全画布、alpha 完全不透明 → 视觉边界 == bounds
    info = doc.layers[0]
    assert info.name == "bg", info.name
    w, h = doc.size
    vb = layer_visual_bounds(info)
    assert vb == (0, 0, w, h), vb
    cx, cy = layer_visual_center(info)
    assert (cx, cy) == (w / 2.0, h / 2.0)
    # type 文字层：视觉边界 = bbox + 栅格 alpha 偏移（世界坐标）
    text = next(i for i in doc.layers if i.image_mode == "topil_only")
    tvb = layer_visual_bounds(text)
    tb = text.bounds
    assert tvb is not None
    assert tb[0] <= tvb[0] and tb[1] <= tvb[1]
    assert tvb[2] <= tb[2] and tvb[3] <= tb[3]
    tcx, tcy = layer_visual_center(text)
    assert (tcx, tcy) == ((tvb[0] + tvb[2]) / 2.0, (tvb[1] + tvb[3]) / 2.0)
    # 全透明图层 → fallback 到 bounds
    import numpy as np
    from mangaproof.psd.layer_model import LayerInfo
    empty = LayerInfo(
        id="x", name="empty", bounds=(10, 10, 30, 30), visible=True,
        layer_type="pixel",
        image_loader=lambda: np.zeros((20, 20, 4), dtype=np.uint8),
    )
    assert layer_visual_bounds(empty) is None
    assert layer_visual_center(empty) is None


def test_bg_exact_match_on_real_fixture():
    """真实夹具：精确 "bg" 命中，且不会误选到「bg 拷贝」（已涂抹原文的修图底版）。

    「bg 拷贝」与「bg」像素仅差 1～2%（白色涂抹掉原文的区域），一旦选错，
    自动对比就会拿修图底版当原版基准，肉眼几乎看不出来——所以这里同时断言
    「选中了谁」和「没选中谁」。
    """
    for name in ("001.psd", "002.psd", "003.psd"):
        doc = PSDDocument(DATA_DIR / name)
        bg_id = doc.bg_layer_id()
        info = doc.layer_by_id(bg_id)
        assert info.name == "bg", (name, info.name)
        assert info.image_mode == "topil", (name, info.image_mode)
        copy_info = next((i for i in doc.layers if i.name == "bg 拷贝"), None)
        assert copy_info is not None, name
        assert copy_info.id != bg_id, name
        # 1) 严格名称匹配优先于「最底部有内容图层」兜底
        assert doc.layers[0].id == bg_id, name
        bg = doc.bg_image()
        assert bg is not None
        w, h = doc.size
        assert bg[2].shape == (h, w, 4), (name, bg[2].shape)


def test_bg_fallback_bottom_most():
    """无精确 "bg" 名时兜底选最底部有内容图层（需求 §24）。

    真实夹具（001/002/003）都有可见的精确 "bg"，走的是严格名称匹配，
    所以这条兜底分支必须用合成 PSD 单独覆盖。

    psd-tools 1.18 迭代顺序为自下而上（实证）：第一个即 PS 图层面板
    最底部图层——回归保护：不能选到最顶部的内容图层（合成用例里的 text_01）。
    """
    from PIL import Image
    from psd_tools import PSDImage
    from psd_tools.api.layers import PixelLayer

    with tempfile.TemporaryDirectory() as tmp:
        canvas = Image.new("RGBA", (400, 600), (255, 255, 255, 255))
        bottom = Image.new("RGBA", (400, 200), (240, 220, 180, 255))
        top_box = Image.new("RGBA", (200, 100), (10, 120, 200, 255))
        psd = PSDImage.frompil(canvas)
        PixelLayer.frompil(canvas, psd, name="underlay", top=0, left=0)
        PixelLayer.frompil(bottom, psd, name="background_painting", top=400, left=0)
        PixelLayer.frompil(top_box, psd, name="text_01", top=100, left=100)
        path = Path(tmp) / "nobg.psd"
        psd.save(path)

        doc = PSDDocument(path)
        names = [info.name for info in doc.layers]
        assert names[0] == "underlay", names           # 最底部
        assert names[-1] == "text_01", names           # 最顶部（不得被选中）
        bg_id = doc.bg_layer_id()
        info = doc.layer_by_id(bg_id)
        # 最底部有内容者胜出：underlay 是全画布白底，比 background_painting 更靠下
        assert info.name == "underlay", info.name
        assert info.id != doc.layers[-1].id, "不得选到最顶部内容图层"
        # bg 取 topil 路径（原版底图无蒙版/特效）
        assert info.image_mode == "topil", info.image_mode
        bg = doc.bg_image()
        assert bg is not None and bg[2].shape == (600, 400, 4)


def test_camera():
    cam = Camera(center_x=100, center_y=200, zoom=2.0)
    wx, wy = cam.screen_to_world(*cam.world_to_screen(50, 60, 800, 600), 800, 600)
    assert abs(wx - 50) < 1e-9 and abs(wy - 60) < 1e-9
    # 锚点缩放后，锚点处世界坐标不变
    sx, sy = 300.0, 200.0
    before = cam.screen_to_world(sx, sy, 800, 600)
    cam.zoom_around(sx, sy, 800, 600, 1.5)
    after = cam.screen_to_world(sx, sy, 800, 600)
    assert abs(before[0] - after[0]) < 1e-9 and abs(before[1] - after[1]) < 1e-9
    assert abs(cam.zoom - 3.0) < 1e-9
    cam.pan_by_screen(80, -40)
    moved = cam.screen_to_world(sx, sy, 800, 600)
    assert abs(moved[0] - (before[0] - 80 / 3.0)) < 1e-6
    assert abs(moved[1] - (before[1] + 40 / 3.0)) < 1e-6


def test_fit_zoom():
    z = fit_zoom((0, 0, 800, 1200), (1000, 1000), 0.8)
    assert abs(z - 1000 * 0.8 / 1200) < 1e-9
    z2 = fit_zoom((0, 0, 1200, 800), (1000, 1000), 0.6)
    assert abs(z2 - 1000 * 0.6 / 1200) < 1e-9
    assert fit_zoom(None, (100, 100), 0.6) is None
    assert fit_zoom((0, 0, 0, 0), (100, 100), 0.6) is None


def _copy_fixtures(dst: Path) -> Path:
    dst.mkdir(parents=True, exist_ok=True)
    for p in sorted(DATA_DIR.glob("*.psd")):
        shutil.copy2(p, dst / p.name)
    return dst


def test_persistence_roundtrip_and_verify():
    with tempfile.TemporaryDirectory() as tmp:
        folder = _copy_fixtures(Path(tmp) / "chapter01")
        files = sorted(folder.glob("*.psd"))
        task, samples = persistence.create_task_folder(folder, files)
        assert task.task_type == "folder"
        assert len(task.files) == 3
        # 3 个文件 → 2 个抽样 Hash
        sampled = [f for f in task.files if f.sample_sha256]
        assert len(sampled) == 2, [f.file_name for f in sampled]
        assert sampled[0].relative_path == "001.psd"
        assert sampled[-1].relative_path == "003.psd"

        ok, reason = persistence.verify_folder(task, files, folder)
        assert ok, reason

        # 保存 + 重载
        path = persistence.progress_path_for_folder(folder)
        task.set_status("001.psd", "x", FAILED)  # 写入一些状态
        persistence.save_task(task, path)
        loaded = persistence.load_task(path)
        assert loaded.schema_version == 1
        assert loaded.status_of("001.psd", "x") == FAILED

        # 篡改：改变文件大小 → 验证失败
        with open(folder / "002.psd", "ab") as f:
            f.write(b"tamper")
        ok, reason = persistence.verify_folder(task, files, folder)
        assert not ok and "002.psd" in reason
        # 篡改抽样的 001 但大小不变 → Hash 不匹配
        with open(folder / "001.psd", "r+b") as f:
            f.seek(0)
            data = bytearray(f.read(8))
            data[0] ^= 0xFF
            f.seek(0)
            f.write(bytes(data))
        ok, reason = persistence.verify_folder(task, files, folder)
        assert not ok and "001.psd" in reason


def test_single_psd_identity():
    with tempfile.TemporaryDirectory() as tmp:
        dst = Path(tmp)
        src = DATA_DIR / "001.psd"
        shutil.copy2(src, dst / "001.psd")
        psd_path = dst / "001.psd"
        task, _ = persistence.create_task_single(psd_path)
        assert task.task_type == "single"
        assert task.files[0].sample_sha256  # 单文件 = 完整 Hash
        ok, reason = persistence.verify_single(task, psd_path)
        assert ok, reason
        with open(psd_path, "ab") as f:
            f.write(b"x")
        ok, reason = persistence.verify_single(task, psd_path)
        assert not ok


def test_report_generation():
    with tempfile.TemporaryDirectory() as tmp:
        folder = _copy_fixtures(Path(tmp) / "chapter01")
        files = sorted(folder.glob("*.psd"))
        task, _ = persistence.create_task_folder(folder, files)

        doc1 = PSDDocument(folder / "001.psd")
        ids1 = [i.id for i in doc1.layers]
        task.set_status("001.psd", ids1[1], FAILED)
        task.add_issue("001.psd", ids1[1], "dialogue_01", "字体选择错误",
                       "这里应使用 Bold，而不是 Regular。", (40, 60, 120, 60))
        task.add_issue("001.psd", ids1[2], "dialogue_02", "漏字", "", (60, 240, 140, 60))
        task.set_status("001.psd", ids1[2], FAILED)
        task.set_status("001.psd", ids1[3], PASSED)
        task.set_status("001.psd", ids1[0], PASSED)
        for other in ("002.psd", "003.psd"):
            doc = PSDDocument(folder / other)
            for i in doc.layers:
                task.set_status(other, i.id, PASSED)

        layer_ids = {
            "001.psd": [i.id for i in PSDDocument(folder / "001.psd").layers],
            "002.psd": [i.id for i in PSDDocument(folder / "002.psd").layers],
            "003.psd": [i.id for i in PSDDocument(folder / "003.psd").layers],
        }
        out = resolve_report_path(folder, "Chapter01_Final_Review.pdf", "chapter01")
        assert out.name == "Chapter01_Final_Review.pdf"
        out2 = resolve_report_path(folder, "", "chapter01")
        assert out2.name == "chapter01.pdf"

        generate_report(task, layer_ids, out, image_provider=lambda rel: PSDDocument(folder / rel))
        assert out.exists() and out.stat().st_size > 1000
        with open(out, "rb") as f:
            assert f.read(5) == b"%PDF-"
        # 任务未完成 → 封面应包含“未完成”字样（PDF 内码验证粗略跳过，仅确认生成成功）
        print("PDF OK:", out, out.stat().st_size, "bytes")


def test_report_progress_and_cancel():
    """返修单生成进度回调（GUI 进度条数据源）与取消语义。

    - 进度单调不减、总步数一致、首步从 0 开始、末步到达总数；
    - 问题明细页按 PSD 合并后逐页上报（消息含文件名与问题数）；
    - 回调内抛 ReportCancelled → 生成中断且不落盘（PDF 尚未开始写入）。
    """
    import pytest

    from mangaproof.report.generator import ReportCancelled

    with tempfile.TemporaryDirectory() as tmp:
        folder = _copy_fixtures(Path(tmp) / "chapter01")
        task, _ = persistence.create_task_folder(folder, sorted(folder.glob("*.psd")))
        doc1 = PSDDocument(folder / "001.psd")
        ids1 = [i.id for i in doc1.layers]
        ids2 = [i.id for i in PSDDocument(folder / "002.psd").layers]
        # 001.psd 两个图层（同一页 → 共用一张页面图像）+ 002.psd 一处问题
        task.set_status("001.psd", ids1[1], FAILED)
        task.add_issue("001.psd", ids1[1], "dialogue_01", "字体选择错误",
                       "这里应使用 Bold", (40, 60, 120, 60))
        task.add_issue("001.psd", ids1[2], "dialogue_02", "漏字", "", (60, 240, 140, 60))
        task.set_status("001.psd", ids1[2], FAILED)
        task.set_status("002.psd", ids2[1], FAILED)
        task.add_issue("002.psd", ids2[1], "dialogue_01", "居中错误", "", (30, 30, 90, 60))
        layer_ids = {
            "001.psd": ids1,
            "002.psd": ids2,
            "003.psd": [i.id for i in PSDDocument(folder / "003.psd").layers],
        }
        provider = lambda rel: PSDDocument(folder / rel)  # noqa: E731

        steps: list = []
        out = folder / "progress.pdf"
        generate_report(
            task, layer_ids, out, provider,
            progress_cb=lambda done, total, msg: steps.append((done, total, msg)),
        )
        assert out.exists()
        assert steps, "进度回调未被调用"
        assert steps[0][0] == 0, "进度应从 0 开始（准备阶段）"
        assert steps[-1][0] == steps[-1][1], "结束时应到达总步数"
        assert len({total for _, total, _ in steps}) == 1, "总步数应保持一致"
        values = [done for done, _, _ in steps]
        assert values == sorted(values), f"进度必须单调不减：{values}"
        # 2 个 PSD 有问题 → 2 个明细页：准备 1 + 封面/总览 1 + 明细 2 + 写入 1
        assert steps[-1][1] == 5, steps
        assert any("001.psd" in msg for _, _, msg in steps), "明细页进度应含文件名"
        assert any("问题 2 处" in msg for _, _, msg in steps), "进度应含该页问题数"
        assert all(msg for _, _, msg in steps), "进度说明不应为空"

        # 取消：第 1 步（封面/总览）前中断 → 不产生 PDF 文件
        out_cancel = folder / "cancelled.pdf"

        def cancel_cb(done, total, message):
            if done >= 1:
                raise ReportCancelled()

        with pytest.raises(ReportCancelled):
            generate_report(task, layer_ids, out_cancel, provider, progress_cb=cancel_cb)
        assert not out_cancel.exists(), "取消后不应留下返修单文件"


def _decode_pdf_streams(pdf_bytes: bytes) -> list[bytes]:
    """解出 PDF 内容流（ASCII85/FlateDecode），返回字节列表。"""
    import re

    out = []
    for m in re.finditer(rb"stream\r?\n(.*?)endstream", pdf_bytes, re.S):
        data = _inflate_stream(m.group(1).strip())
        if data:
            out.append(data)
    return out


def _inflate_stream(body: bytes) -> bytes:
    """解压单个 PDF 流（zlib / ASCII85+Flate / 原样）。"""
    import base64
    import zlib

    for decode in (
        lambda b: zlib.decompress(b),
        lambda b: zlib.decompress(base64.a85decode(b, adobe=True)),
        lambda b: b,
    ):
        try:
            return decode(body)
        except Exception:
            continue
    return b""


def _pdf_objects(raw: bytes) -> dict:
    """{对象号: 对象体}（简易解析，够用于 reportlab 生成的 PDF）。"""
    import re

    return {
        int(m.group(1)): m.group(2)
        for m in re.finditer(rb"(?m)^(\d+) 0 obj(.*?)endobj", raw, re.S)
    }


def _pdf_page_objects(raw: bytes) -> list:
    """按页面树顺序返回页对象号（目录/书签页码的权威依据）。"""
    import re

    kids = re.search(rb"/Kids \[([^\]]*)\]", raw)
    assert kids is not None, "未找到页面树"
    return [int(n) for n in re.findall(rb"(\d+) 0 R", kids.group(1))]


def _pdf_page_sizes(raw: bytes):
    """按页面树顺序返回每页 (宽, 高)（pt）——明细页尺寸随图幅变化，需按页取。"""
    import re

    objs = _pdf_objects(raw)
    sizes = []
    for obj in _pdf_page_objects(raw):
        m = re.search(rb"/MediaBox \[\s*([\d.]+) ([\d.]+) ([\d.]+) ([\d.]+)", objs.get(obj, b""))
        assert m is not None, f"页对象 {obj} 缺少 MediaBox"
        sizes.append((float(m.group(3)), float(m.group(4))))
    return sizes


def _pdf_object_stream(raw: bytes, obj: int) -> bytes:
    """取对象的内容流（已解压）。"""
    import re

    objs = _pdf_objects(raw)
    m = re.search(rb"stream\r?\n(.*?)endstream", objs.get(obj, b""), re.S)
    assert m is not None, f"对象 {obj} 没有流"
    return _inflate_stream(m.group(1).strip())


def _pdf_literal(text: bytes) -> str:
    """解码 PDF 字面字符串（八进制转义 + UTF-16BE BOM）。"""
    body = text
    out = bytearray()
    i = 0
    while i < len(body):
        ch = body[i:i + 1]
        if ch == b"\\":
            nxt = body[i + 1:i + 2]
            if nxt.isdigit():
                out += bytes([int(body[i + 1:i + 4], 8)])
                i += 4
                continue
            out += {b"n": b"\n", b"r": b"\r", b"t": b"\t", b"b": b"\b",
                    b"f": b"\f", b"(": b"(", b")": b")", b"\\": b"\\"}.get(nxt, nxt)
            i += 2
            continue
        out += ch
        i += 1
    data = bytes(out)
    if data.startswith(b"\xfe\xff"):
        return data[2:].decode("utf-16-be", "replace")
    return data.decode("latin-1")


def _pdf_outline_entries(raw: bytes):
    """返回 PDF 书签（大纲）[(标题, 页码)]，按大纲顺序。"""
    import re

    order = _pdf_page_objects(raw)
    page_no = {obj: i + 1 for i, obj in enumerate(order)}
    entries = []
    for _num, body in _pdf_objects(raw).items():
        title = re.search(rb"/Title \(((?:[^()\\]|\\.)*)\)", body)
        dest = re.search(rb"/Dest \[ (\d+) 0 R", body)
        if title is not None and dest is not None:
            entries.append((_pdf_literal(title.group(1)), page_no.get(int(dest.group(1)), -1)))
    return entries


def _pdf_toc_page_numbers(raw: bytes):
    """目录页上实际印出的页码（点线串尾部的数字，按目录顺序）。"""
    import re

    order = _pdf_page_objects(raw)
    objs = _pdf_objects(raw)
    toc_obj = order[1]                      # 第 2 页 = 目录页
    contents = int(re.search(rb"/Contents (\d+) 0 R", objs[toc_obj]).group(1))
    data = _pdf_object_stream(raw, contents).decode("latin-1")
    return [int(m.group(1)) for m in re.finditer(r"\([ .]*?(\d+)\) Tj", data)]


def _pdf_text_fonts(raw: bytes) -> set:
    """返回 PDF 中真正用于绘制文本的字体（BaseFont 名集合）。

    按「页对象 → /Font 资源字典 → 内容流」逐页解析：字体资源名（如 /F2+0）
    仅在页内有效，只统计出现在 Tj/TJ 之前的字体，忽略 canvas 的初始字体状态。
    """
    import re

    objs = {
        int(m.group(1)): m.group(2)
        for m in re.finditer(rb"(?m)^(\d+) 0 obj(.*?)endobj", raw, re.S)
    }
    fonts: set = set()
    for body in objs.values():
        if b"/Type /Page" not in body or b"/Contents" not in body:
            continue
        contents = re.search(rb"/Contents (\d+) 0 R", body)
        font_dict = re.search(rb"/Font (\d+) 0 R", body)
        if not contents or not font_dict:
            continue
        mapping = {
            m.group(1): int(m.group(2))
            for m in re.finditer(
                rb"/(F[^\s/]+) (\d+) 0 R", objs.get(int(font_dict.group(1)), b"")
            )
        }
        stream = re.search(
            rb"stream\r?\n(.*?)endstream", objs.get(int(contents.group(1)), b""), re.S
        )
        if stream is None:
            continue
        current = None
        for m in re.finditer(
            rb"/(F[^\s/]+) [\d.]+ Tf|(?<![A-Za-z])(Tj|TJ)(?![A-Za-z])",
            _inflate_stream(stream.group(1).strip()),
        ):
            if m.group(1):
                current = m.group(1)
            elif current is not None:
                base = re.search(
                    rb"/BaseFont\s*/([^\s/]+)",
                    objs.get(mapping.get(current, -1), b""),
                )
                if base is not None:
                    fonts.add(base.group(1).decode())
    return fonts


def test_pdf_badge_number_outside_rect():
    """回归：PDF 徽标必须是纯数字、位于红框外侧上方，且字号按图幅缩放。

    夹具 001.psd 为 1024×1536（竖图）→ 图像 210×315mm，叠加系数 1.0，
    所以徽标数字字号正好是 ``BADGE_NUM_SIZE``（12pt），基线落在红框顶边之上。
    """
    import re
    import tempfile

    import pytest

    from mangaproof.report import detail_page as dp

    with tempfile.TemporaryDirectory() as tmp:
        folder = _copy_fixtures(Path(tmp) / "chapter01")
        task, _ = persistence.create_task_folder(folder, sorted(folder.glob("*.psd")))
        doc1 = PSDDocument(folder / "001.psd")
        ids = [i.id for i in doc1.layers]
        task.set_status("001.psd", ids[1], FAILED)
        task.add_issue("001.psd", ids[1], "dialogue_01", "字体选择错误",
                       "这里应使用 Bold", (40, 60, 120, 60))
        out = folder / "badge.pdf"
        generate_report(
            task,
            {"001.psd": ids, "002.psd": [], "003.psd": []},
            out,
            image_provider=lambda rel: PSDDocument(folder / rel),
        )
        streams = _decode_pdf_streams(out.read_bytes())
        raw = out.read_bytes()
        # 徽标与正文同字体（MiSans）：内嵌子集在内容流中被子集引用为 /F<n>
        assert re.search(rb"/BaseFont\s*/[A-Z]{6}\+MiSans", raw), "未内嵌 MiSans"
        annotated = next(
            (s for s in streams if b" re S" in s and b"(1)" in s), None
        )
        assert annotated is not None, "未找到带红框与徽标的页面流"

        text = annotated.decode("latin-1")
        m_rect = re.search(r"([\d.]+) ([\d.]+) ([\d.]+) ([\d.]+) re S", text)
        m_num = re.search(
            r"([\d.]+) ([\d.]+) Tm /F[^\s/]+ ([\d.]+) Tf[^\n]*\(1\) Tj", text
        )
        assert m_rect and m_num, "未解析到红框或徽标文本"
        rx, ry, rw, rh = (float(v) for v in m_rect.groups())
        num_y = float(m_num.group(2))
        num_size = float(m_num.group(3))

        assert num_size == pytest.approx(dp.BADGE_NUM_SIZE, abs=0.01), num_size
        expected = (ry + rh + dp.BADGE_GAP + dp.BADGE_H / 2.0
                    - dp.BADGE_NUM_SIZE * 0.34)
        assert num_y == pytest.approx(expected, abs=0.6), (
            f"徽标应在框外上方：基线 y={num_y}，红框顶边 y={ry + rh}"
        )
        print("PDF badge OK：徽标基线", num_y, "红框顶边", ry + rh)


def test_report_uses_misans_font(monkeypatch):
    """返修单 PDF 使用程序自带的 MiSans（与界面同一字体文件）。

    - 正文/徽标字体名均切到 MiSans，唯一内嵌字体为 MiSans 子集；
    - 页面上实际绘制文本的字体（逐页解析资源字典）只有 MiSans；
    - 画布文本（徽标数字）显式使用所选字体和 12pt 字号（叠加系数 1.0 时）；
    - 条带内的编号也用同一字体（红底白数字，不依赖 ①～⑩ 是否覆盖）。
    """
    import re
    import tempfile

    from reportlab.pdfgen import canvas as rl_canvas

    from mangaproof.report.fonts import resolve_report_font

    setfont_calls: list = []
    real_setfont = rl_canvas.Canvas.setFont

    def spy(self, psfontname, size, leading=None):
        setfont_calls.append((psfontname, float(size)))
        return real_setfont(self, psfontname, size, leading)

    monkeypatch.setattr(rl_canvas.Canvas, "setFont", spy)

    with tempfile.TemporaryDirectory() as tmp:
        folder = _copy_fixtures(Path(tmp) / "chapter01")
        task, _ = persistence.create_task_folder(folder, sorted(folder.glob("*.psd")))
        doc1 = PSDDocument(folder / "001.psd")
        ids = [i.id for i in doc1.layers]
        task.set_status("001.psd", ids[1], FAILED)
        task.add_issue("001.psd", ids[1], "dialogue_01", "字体选择错误",
                       "这里应使用 Bold", (40, 60, 120, 60))
        out = folder / "misans.pdf"
        generate_report(
            task,
            {"001.psd": ids, "002.psd": [], "003.psd": []},
            out,
            image_provider=lambda rel: PSDDocument(folder / rel),
        )

        from mangaproof.report import detail_page as dp

        # 徽标（画布文本）用 MiSans + 加大的 12pt（夹具竖图 → 叠加系数 1.0）；
        # reportlab 表格机制另有 Helvetica 10pt 的空 setFont（绘制 Paragraph
        # 单元格前的默认状态），不绘制字形——「实际使用字体」由下面的逐页
        # 解析与内嵌字体校验覆盖。
        assert (resolve_report_font(), dp.BADGE_NUM_SIZE) in setfont_calls, setfont_calls

        raw = out.read_bytes()
        assert b"STSong" not in raw and b"Helvetica-Bold" not in raw
        # 唯一内嵌的字体流必须是 MiSans 子集（基础字体不内嵌，无 FontFile）
        embedded = [
            body for _, body in re.findall(rb"(?m)^(\d+) 0 obj(.*?)endobj", raw, re.S)
            if b"/FontFile2" in body
        ]
        assert embedded, "未内嵌任何字体流"
        assert raw.count(b"/FontFile3") == 0 and raw.count(b"/FontFile ") == 0
        for body in embedded:
            assert re.search(rb"/FontName\s*/[A-Z]{6}\+MiSans", body), body[:200]
        # 逐页确认实际绘制文本的字体只有 MiSans
        fonts = _pdf_text_fonts(raw)
        assert fonts, "未解析到文本字体"
        assert all("MiSans" in name for name in fonts), fonts

        print("PDF 字体 OK：MiSans 子集内嵌，正文/徽标/条带编号同字体")


def test_report_font_fallback():
    """MiSans 缺失时回退内置 CID 宋体，PDF 仍可生成（徽标改用纯数字，不依赖字形）。"""
    import tempfile

    from mangaproof.report.fonts import resolve_report_font

    with tempfile.TemporaryDirectory() as tmp:
        folder = _copy_fixtures(Path(tmp) / "chapter01")
        task, _ = persistence.create_task_folder(folder, sorted(folder.glob("*.psd")))
        doc1 = PSDDocument(folder / "001.psd")
        ids = [i.id for i in doc1.layers]
        task.set_status("001.psd", ids[1], FAILED)
        task.add_issue("001.psd", ids[1], "dialogue_01", "字体选择错误", "", (40, 60, 120, 60))
        out = folder / "fallback.pdf"
        generate_report(
            task,
            {"001.psd": ids, "002.psd": [], "003.psd": []},
            out,
            image_provider=lambda rel: PSDDocument(folder / rel),
            font_provider=lambda: resolve_report_font(lambda: None),
        )

        raw = out.read_bytes()
        assert _pdf_text_fonts(raw) == {"STSong-Light"}
        assert b"STSong-Light" in raw
        assert b"Helvetica-Bold" not in raw, "徽标已改纯数字，不再需要 Helvetica"
        assert out.stat().st_size > 1000
        print("PDF 字体回退 OK：CID 宋体")


def test_issue_numbering_check_and_renumber():
    """问题编号检查/重排：删除问题、回头补问题造成的空号与乱序被修正。

    复现用户场景：先监制完后面的 PSD，再回到前面的 PSD 补问题；中途删除过
    问题 → 编号出现空号且新问题编号最大。显式检查后应按文档顺序排成 1..N。
    """
    import tempfile

    from mangaproof.review.numbering import apply_numbering, plan_numbering

    with tempfile.TemporaryDirectory() as tmp:
        folder = _copy_fixtures(Path(tmp) / "chapter01")
        files = sorted(folder.glob("*.psd"))          # 001 / 002 / 10（自然顺序）
        task, _ = persistence.create_task_folder(folder, files)
        layer_ids = {
            p.name: [i.id for i in PSDDocument(folder / p.name).layers] for p in files
        }
        ids1 = layer_ids["001.psd"]
        ids2 = layer_ids["002.psd"]
        ids3 = layer_ids["003.psd"]

        # 001.psd：#1、#2（#2 稍后删除）
        first = task.add_issue("001.psd", ids1[1], "dialogue_01", "字体选择错误", "", (0, 0, 10, 10))
        removed = task.add_issue("001.psd", ids1[1], "dialogue_01", "漏字", "", (0, 0, 10, 10))
        # 监制完后面的 PSD：#3（003.psd 最后）、#4（002.psd 中间）
        last = task.add_issue("003.psd", ids3[1], "dialogue_01", "居中错误", "", (0, 0, 10, 10))
        middle = task.add_issue("002.psd", ids2[1], "dialogue_01", "字号错误", "", (0, 0, 10, 10))
        task.remove_issue(removed.issue_id)           # 删除 → 编号空号
        # 回到前面的 PSD 再补一个问题 → 编号最大（用户报告的第二个场景）
        back = task.add_issue("001.psd", ids1[1], "dialogue_01", "原文字擦除错误", "", (0, 0, 10, 10))
        assert [i.issue_no for i in task.issues] == [1, 3, 4, 5], "前置条件：存在空号与乱序"

        steps: list = []
        plan = plan_numbering(
            task, layer_ids, progress_cb=lambda d, t, m: steps.append((d, t, m))
        )
        assert plan.total == 4
        assert plan.fixed == 3          # first=1 保持不变；last/middle/back 均需修正
        assert plan.orphans == 0
        assert steps[0][0] == 0 and steps[-1][0] == steps[-1][1]
        assert [d for d, _, _ in steps] == sorted(d for d, _, _ in steps)
        assert any("001.psd" in m for _, _, m in steps)

        assert apply_numbering(task, plan) == 3
        # 文档顺序：001.psd（同图层按创建顺序）→ 002.psd → 003.psd，编号连续 1..N
        assert [i.issue_id for i in task.issues] == [
            first.issue_id, back.issue_id, middle.issue_id, last.issue_id
        ]
        assert [i.issue_no for i in task.issues] == [1, 2, 3, 4]

        # 幂等：再检查一次无需调整
        again = plan_numbering(task, layer_ids)
        assert again.fixed == 0 and not again.changed
        print("问题编号重排 OK：空号与乱序已按文档顺序修正为 1..N")


def test_issue_numbering_duplicate_paths_stay_stable_across_saves(tmp_path):
    """同一路径的多条身份记录不应让每次编号都复制问题或重复撤销图层。"""
    from mangaproof.review.numbering import apply_numbering, plan_numbering
    from mangaproof.review.state import FileRecord, TaskState

    task = TaskState(task_type="folder", files=[
        FileRecord("a.psd", "a.psd", 1), FileRecord("b.psd", "b.psd", 2),
        FileRecord("a.psd", "alias.psd", 3),
    ])
    records = task.to_dict()["files"]
    ids = {"a.psd": ["1", "2"], "b.psd": ["1"]}
    for layer in ids["a.psd"]:
        task.set_status("a.psd", layer, FAILED)
    issue = task.add_issue("a.psd", "1", "对白", "漏字", "补字", (1, 2, 3, 4))
    expected = issue.to_dict()
    issue.issue_no = 9
    progress = persistence.progress_path_for_folder(tmp_path)
    plans = []
    for _ in range(2):
        steps = []
        before = task.to_dict()
        plan = plan_numbering(task, ids, progress_cb=lambda d, t, m: steps.append((d, t, m)))
        assert task.to_dict() == before
        plans.append(plan)
        apply_numbering(task, plan)
        persistence.save_task(task, progress)
        task = persistence.load_task(progress)
        assert task.to_dict()["files"] == records
    assert [p.total for p in plans] == [1, 1]
    assert [p.files for p in plans] == [2, 2]
    assert [p.fixed for p in plans] == [1, 0]
    assert plans[0].reset_layers == [("a.psd", "2")]
    assert not plans[1].changed
    assert task.status_of("a.psd", "2") == UNREVIEWED
    assert [item.to_dict() for item in task.issues] == [expected]
    assert steps[-1][:2] == (3, 3)
    assert [message.split("：")[-1] for _, _, message in steps[:-2]] == ["a.psd", "b.psd"]


def test_issue_numbering_orphans_and_progress():
    """归属不明的问题（图层已不存在 / PSD 已移出任务）保留并排在最后。"""
    import tempfile

    from mangaproof.review.issue import Issue
    from mangaproof.review.numbering import apply_numbering, plan_numbering

    with tempfile.TemporaryDirectory() as tmp:
        folder = _copy_fixtures(Path(tmp) / "chapter01")
        files = sorted(folder.glob("*.psd"))
        task, _ = persistence.create_task_folder(folder, files)
        layer_ids = {
            p.name: [i.id for i in PSDDocument(folder / p.name).layers] for p in files
        }
        ids1 = layer_ids["001.psd"]
        kept = task.add_issue("001.psd", ids1[1], "dialogue_01", "字体选择错误", "", (0, 0, 1, 1))
        # 图层已不存在（PSD 被改动）与 PSD 已移出任务的历史问题
        ghost_layer = Issue(file="001.psd", layer_id="99.99", layer_name="gone",
                            type="其他", issue_no=7)
        ghost_file = Issue(file="999.psd", layer_id="0", layer_name="gone",
                           type="其他", issue_no=8)
        task.issues.extend([ghost_layer, ghost_file])

        plan = plan_numbering(task, layer_ids)
        assert plan.total == 3 and plan.orphans == 2
        assert [issue.issue_id for issue, _ in plan.entries] == [
            kept.issue_id, ghost_layer.issue_id, ghost_file.issue_id
        ]
        assert [no for _, no in plan.entries] == [1, 2, 3]
        apply_numbering(task, plan)
        assert [i.issue_no for i in task.issues] == [1, 2, 3]
        assert task.issues[-1] is ghost_file

        # 没有问题时：方案为空且无变化
        empty, _ = persistence.create_task_folder(folder, files)
        plan_empty = plan_numbering(empty, layer_ids)
        assert plan_empty.total == 0 and not plan_empty.changed
        print("问题编号归属不明 OK：保留问题并排在最后")


def test_check_resets_failed_layers_without_issues():
    """检查编号：标记未通过但没有注明问题的图层改回未监制（按 PSD 去重）。"""
    import tempfile

    from mangaproof.review.numbering import apply_numbering, plan_numbering
    from mangaproof.review.state import PARTIAL, UNREVIEWED

    with tempfile.TemporaryDirectory() as tmp:
        folder = _copy_fixtures(Path(tmp) / "chapter01")
        files = sorted(folder.glob("*.psd"))
        task, _ = persistence.create_task_folder(folder, files)
        layer_ids = {
            p.name: [i.id for i in PSDDocument(folder / p.name).layers] for p in files
        }
        ids1 = layer_ids["001.psd"]

        # 全部通过 → 制造两个空壳未通过图层 + 一个「未通过且有问题」的图层
        for lid in ids1:
            task.set_status("001.psd", lid, PASSED)
        task.set_status("001.psd", ids1[1], FAILED)
        task.set_status("001.psd", ids1[2], FAILED)
        task.set_status("001.psd", ids1[3], FAILED)
        task.add_issue("001.psd", ids1[3], "dialogue_01", "漏字", "", (0, 0, 10, 10))
        assert task.file_status("001.psd", ids1) == FAILED

        plan = plan_numbering(task, layer_ids)
        assert plan.reset_layers == [("001.psd", ids1[1]), ("001.psd", ids1[2])]
        assert plan.reset == 2
        assert plan.reset_files == ["001.psd"], "同一 PSD 应去重"
        assert plan.changed

        apply_numbering(task, plan)
        assert task.status_of("001.psd", ids1[1]) == UNREVIEWED
        assert task.status_of("001.psd", ids1[2]) == UNREVIEWED
        assert f"001.psd|{ids1[1]}" not in task.reviews, "状态记录应删除"
        assert task.status_of("001.psd", ids1[3]) == FAILED, "有问题的不应被撤销"
        assert task.file_status("001.psd", ids1) == PARTIAL

        # 幂等：再检查一次没有可撤销的图层
        again = plan_numbering(task, layer_ids)
        assert again.reset == 0 and not again.changed
        print("未通过标记撤销 OK：空壳图层改回未监制并按 PSD 去重")


def test_report_groups_issues_by_page_and_compression():
    """同一 PSD 的问题合并到同一明细页（共用页面图像）；图片压缩可选。

    - 3 个图层的问题（同一 PSD）+ 另一个 PSD 的 1 个问题
      → 明细页只有 2 页（而非每图层/每问题一页），总页数 = 封面 + 总览 + 2；
    - 同一明细页上 3 个红框与徽标 (1)(2)(3) 出现在同一个内容流；
    - JPEG 压缩：PDF 使用 DCTDecode 编码，矢量红框数量不变；
    - 编码器单测：照片类内容（渐变+噪声）JPEG 明显小于 PNG。
    """
    import re
    import tempfile

    import numpy as np

    from mangaproof.report.generator import _encode_page_image

    def page_count(raw: bytes) -> int:
        return len(re.findall(rb"/Type\s*/Page[^s]", raw))

    with tempfile.TemporaryDirectory() as tmp:
        folder = _copy_fixtures(Path(tmp) / "chapter01")
        task, _ = persistence.create_task_folder(folder, sorted(folder.glob("*.psd")))
        docs = {p.name: PSDDocument(folder / p.name) for p in sorted(folder.glob("*.psd"))}
        ids1 = [i.id for i in docs["001.psd"].layers]
        ids2 = [i.id for i in docs["002.psd"].layers]
        # 001.psd 的三个图层各一个问题（同一页）
        for n, lid in enumerate(ids1[:3]):
            task.set_status("001.psd", lid, FAILED)
            task.add_issue("001.psd", lid, f"layer_{n}", "漏字", f"批注 {n}",
                           (20 + 60 * n, 40 + 40 * n, 90, 50))
        # 002.psd 一个问题（另一页）
        task.set_status("002.psd", ids2[1], FAILED)
        task.add_issue("002.psd", ids2[1], "dialogue_01", "居中错误", "", (30, 30, 90, 60))
        layer_ids = {p.name: [i.id for i in docs[p.name].layers]
                     for p in sorted(folder.glob("*.psd"))}
        provider = lambda rel: PSDDocument(folder / rel)  # noqa: E731

        png_path = folder / "grouped_png.pdf"
        generate_report(task, layer_ids, png_path, provider)
        raw_png = png_path.read_bytes()
        # 封面 + 目录 + 总览 + 2 个明细页（同一 PSD 的 3 个图层共用一页）
        assert page_count(raw_png) == 5, page_count(raw_png)
        assert b"/DCTDecode" not in raw_png

        streams = _decode_pdf_streams(raw_png)
        detail = [s for s in streams if b" re S" in s]
        # 3 个红框 + 徽标 1/2/3 在同一个内容流（同一页）
        grouped = [s for s in detail if s.count(b" re S") == 3]
        assert grouped, [s.count(b" re S") for s in detail]
        assert all(("(%d)" % n).encode() in grouped[0] for n in (1, 2, 3)), (
            "同一页的徽标编号应按页内顺序连续"
        )
        assert any(s.count(b" re S") == 1 and b"(1)" in s for s in detail), (
            "第二个明细页应重新从 ① 开始编号"
        )

        # JPEG 压缩：DCTDecode 编码；矢量红框数量与 PNG 版一致
        jpg_path = folder / "grouped_jpg.pdf"
        generate_report(task, layer_ids, jpg_path, provider,
                        image_format="jpeg", image_quality=60)
        raw_jpg = jpg_path.read_bytes()
        assert b"/DCTDecode" in raw_jpg, "JPEG 压缩未生效"
        assert page_count(raw_jpg) == 5
        assert sum(s.count(b" re S") for s in _decode_pdf_streams(raw_jpg)) == sum(
            s.count(b" re S") for s in streams
        ), "压缩不应影响矢量红框"

        # 编码器：照片类内容（渐变+噪声）JPEG 明显小于 PNG
        h, w = 400, 300
        grad = np.linspace(0, 255, w, dtype=np.uint8)[None, :].repeat(h, 0)
        noise = np.random.default_rng(0).integers(0, 40, (h, w), dtype=np.uint8)
        rgb = np.clip(grad.astype(np.int16) + noise, 0, 255).astype(np.uint8)
        rgba = np.dstack([rgb, rgb, rgb, np.full((h, w), 255, np.uint8)])
        size_png = len(_encode_page_image(rgba, "png"))
        size_jpg = len(_encode_page_image(rgba, "jpeg", 60))
        assert size_jpg < size_png * 0.5, (size_jpg, size_png)
        print(f"PDF 分页/压缩 OK：4 页；渐变图 JPEG {size_jpg}B vs PNG {size_png}B")


def test_report_overview_hide_clean_files():
    """总览表隐藏「全部通过且无问题」的 PSD；未通过/未监制页始终保留。"""
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        folder = _copy_fixtures(Path(tmp) / "chapter01")
        task, _ = persistence.create_task_folder(folder, sorted(folder.glob("*.psd")))
        docs = {p.name: PSDDocument(folder / p.name) for p in sorted(folder.glob("*.psd"))}
        layer_ids = {p.name: [i.id for i in docs[p.name].layers]
                     for p in sorted(folder.glob("*.psd"))}
        ids1 = layer_ids["001.psd"]
        ids2 = layer_ids["002.psd"]
        # 001.psd：全部通过、无问题 → 干净页
        for lid in ids1:
            task.set_status("001.psd", lid, PASSED)
        # 002.psd：一处问题
        task.set_status("002.psd", ids2[1], FAILED)
        task.add_issue("002.psd", ids2[1], "dialogue_01", "居中错误", "", (10, 10, 40, 40))
        # 003.psd：未监制（不得被隐藏）
        for lid in layer_ids["003.psd"][:1]:
            task.set_status("003.psd", lid, PASSED)

        # 从实际输出的总览页核对行数、文件名和隐藏数量。
        import re

        def overview(path):
            raw = path.read_bytes()
            pages = _pdf_page_objects(raw)
            assert len(pages) == 4  # 封面 + 目录 + 总览 + 002.psd 明细页
            contents = re.search(rb"/Contents (\d+) 0 R", _pdf_objects(raw)[pages[2]])
            return _pdf_object_stream(raw, int(contents.group(1)))

        provider = lambda rel: PSDDocument(folder / rel)  # noqa: E731
        a = folder / "overview_all.pdf"
        b = folder / "overview_hidden.pdf"
        generate_report(task, layer_ids, a, provider, hide_clean_files=False)
        generate_report(task, layer_ids, b, provider, hide_clean_files=True)
        all_rows, filtered = overview(a), overview(b)
        assert re.findall(rb"\d{3}\.psd", all_rows) == [b"001.psd", b"002.psd", b"003.psd"]
        assert re.findall(rb"\d{3}\.psd", filtered) == [b"002.psd", b"003.psd"]
        # MiSans 子集保留 ASCII，说明文字中的隐藏数量两旁有空格。
        hidden_note = rb"\([^()]* 1 [^()]*\) Tj"
        assert not re.search(hidden_note, all_rows)
        assert re.search(hidden_note, filtered)

        # 解析失败的文件无索引，必须保留。真正的零图层文件可以隐藏。
        partial = folder / "partial.pdf"
        generate_report(task, {"002.psd": ids2, "003.psd": []}, partial, provider,
                        hide_clean_files=True)
        partial_rows = overview(partial)
        assert re.findall(rb"\d{3}\.psd", partial_rows) == [b"001.psd", b"002.psd"]
        assert b"(0/0)" not in partial_rows


def test_report_cover_counts_unreadable_pages_and_collapses_aliases(tmp_path):
    """封面页数包括未读页；总览只列各相对路径第一条，零层页可单独隐藏。"""
    import re

    from mangaproof.review.state import FileRecord, TaskState

    task = TaskState(task_type="folder", files=[
        FileRecord("a.psd", "a.psd", 1), FileRecord("a.psd", "alias.psd", 1),
        FileRecord("zero.psd", "zero.psd", 2), FileRecord("zero.psd", "zero.psd", 2),
        FileRecord("bad.psd", "bad.psd", 3), FileRecord("bad.psd", "bad.psd", 3),
    ])
    layers = {"a.psd": ["1"], "zero.psd": []}
    task.set_status("a.psd", "1", FAILED)
    original = task.to_dict()
    for hide_clean in (False, True):
        out = tmp_path / f"overview-{hide_clean}.pdf"
        generate_report(task, layers, out, lambda rel: None, hide_clean_files=hide_clean)
        raw = out.read_bytes()
        pages = _pdf_page_objects(raw)
        assert len(pages) == 3  # 没有问题明细，省略目录
        objects = _pdf_objects(raw)

        def content(page):
            ref = re.search(rb"/Contents (\d+) 0 R", objects[page])
            return _pdf_object_stream(raw, int(ref.group(1)))

        cover, overview = content(pages[0]), content(pages[1])
        assert re.search(rb"\(PSD\) Tj.*?\((\d+)\) Tj", cover, re.S).group(1) == b"3"
        assert b"(1 / 1)" in cover  # 已知图层都已监制，缺页仍保留未完成进度行
        expected = [b"a.psd", b"bad.psd"] if hide_clean else [b"a.psd", b"zero.psd", b"bad.psd"]
        assert re.findall(rb"[a-z]+\.psd", overview) == expected
        assert overview.count(b"(0/0)") == (0 if hide_clean else 1)
        if hide_clean:
            assert re.search(rb"\([^()]* 1 [^()]*\) Tj", overview)
        assert task.to_dict() == original


def test_report_aliases_keep_first_detail_order_and_one_bookmark_per_page(tmp_path):
    from mangaproof.review.state import FileRecord, TaskState

    paths = ["a.psd", "b.psd", "a.psd"]
    task = TaskState(task_type="folder", files=[FileRecord(p, p, 1) for p in paths])
    layers = {"a.psd": ["1"], "b.psd": ["1"]}
    for rel in ("b.psd", "a.psd"):
        task.set_status(rel, "1", FAILED)
        task.add_issue(rel, "1", "对白", "漏字", "", (0, 0, 0, 0))
    requests = []
    progress = []
    out = tmp_path / "aliases.pdf"
    generate_report(
        task, layers, out, requests.append,
        progress_cb=lambda done, total, message: progress.append((done, total)),
    )
    assert requests == ["a.psd", "b.psd"]
    assert progress[-1] == (5, 5)
    raw = out.read_bytes()
    assert len(_pdf_page_objects(raw)) == 5
    entries = [(title, page) for title, page in _pdf_outline_entries(raw) if ".psd" in title]
    assert [(title.partition("（")[0], page) for title, page in entries] == [
        ("a.psd", 4), ("b.psd", 5),
    ]
    assert _pdf_toc_page_numbers(raw) == [3, 4, 5]


def test_report_toc_and_bookmarks():
    """PDF 目录 + 书签：页码按实际落页回填；明细页一页一个 PSD（不再续页）。

    构造「001.psd 36 条长批注」的场景：新版式不再把清单挤到后续页，而是
    把批注条加宽成多列（页面变宽）。因此：
    - 每个 PSD 恰好占一页；书签 = 目录印出的页码；
    - 001.psd 的页面明显比 002.psd 宽（条带加列）；
    - 不再有「图层：」子条目（版式已不显示图层名）。
    """
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        folder = _copy_fixtures(Path(tmp) / "chapter01")
        task, _ = persistence.create_task_folder(folder, sorted(folder.glob("*.psd")))
        docs = {p.name: PSDDocument(folder / p.name) for p in sorted(folder.glob("*.psd"))}
        layer_ids = {p.name: [i.id for i in docs[p.name].layers]
                     for p in sorted(folder.glob("*.psd"))}
        # 001.psd：3 个图层 × 12 条长批注 → 36 条，条带必然加列
        for n, lid in enumerate(layer_ids["001.psd"][:3]):
            task.set_status("001.psd", lid, FAILED)
            for k in range(12):
                task.add_issue("001.psd", lid, f"layer_{n}", "漏字",
                               "批注内容" * 6, (10 + k, 10, 40, 40))
        # 002.psd：1 条（应紧跟在 001.psd 之后的那一页）
        task.set_status("002.psd", layer_ids["002.psd"][1], FAILED)
        task.add_issue("002.psd", layer_ids["002.psd"][1], "dialogue_01",
                       "居中错误", "", (10, 10, 40, 40))

        out = folder / "toc.pdf"
        generate_report(task, layer_ids, out,
                        lambda rel: PSDDocument(folder / rel))
        raw = out.read_bytes()

        entries = _pdf_outline_entries(raw)
        titles = [t for t, _ in entries]
        assert "目录" in titles, titles
        assert "PSD 总览" in titles, titles
        first = next((t, p) for t, p in entries if t.startswith("001.psd"))
        second = next((t, p) for t, p in entries if t.startswith("002.psd"))
        overview_page = next(p for t, p in entries if t == "PSD 总览")
        assert not [t for t in titles if t.startswith("图层：")], titles

        assert overview_page == 3, "封面=1、目录=2，总览应为第 3 页"
        assert first[1] == overview_page + 1 == 4
        # 新版式：一页一个 PSD，清单靠加列消化，不占后续页
        assert second[1] == first[1] + 1, (first, second)
        assert second[1] == len(_pdf_page_objects(raw)), "最后一页应是 002.psd 明细"

        # 目录印出的页码与书签（= 实际落页）完全一致（目录自身不进目录）
        printed = _pdf_toc_page_numbers(raw)
        assert printed == [p for t, p in entries if t != "目录"], (printed, entries)

        # 001.psd（36 条）的页面比 002.psd（1 条）宽：条带加列换来的
        sizes = _pdf_page_sizes(raw)
        assert sizes[first[1] - 1][0] > sizes[second[1] - 1][0] + 40, sizes
        # 明细页仍以图像起点为左边界（图像满幅），比 A4 宽但高度按图幅
        assert sizes[first[1] - 1][1] > 700, sizes
        print(f"PDF 目录/书签 OK：总览 p{overview_page}、001.psd p{first[1]}"
              f"（宽 {sizes[first[1]-1][0]:.0f}pt）、002.psd p{second[1]}")


def test_report_toc_skipped_without_issues():
    """没有任何问题时不插目录页（省页），书签仍可用。"""
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        folder = _copy_fixtures(Path(tmp) / "chapter01")
        task, _ = persistence.create_task_folder(folder, sorted(folder.glob("*.psd")))
        out = folder / "clean.pdf"
        generate_report(task, {"001.psd": [], "002.psd": [], "003.psd": []}, out,
                        lambda rel: PSDDocument(folder / rel))
        raw = out.read_bytes()
        # 封面 + 总览 + 「本任务暂无未通过问题」页；不插目录页（省一页）
        assert len(_pdf_page_objects(raw)) == 3
        titles = [t for t, _ in _pdf_outline_entries(raw)]
        assert "目录" not in titles and "PSD 总览" in titles, titles
        print("PDF 目录 OK：无问题时跳过目录页")


def test_default_report_name_output_folder():
    """回归：output 固定路径格式下默认名取上一级文件夹名。"""
    from mangaproof.report.generator import default_report_name

    # 文件夹任务
    assert default_report_name("folder", Path("/manga/Chapter01")) == "Chapter01"
    assert default_report_name("folder", Path("/manga/Chapter01/output")) == "Chapter01"
    assert default_report_name("folder", Path("/manga/output")) == "manga"
    assert default_report_name("folder", Path("/manga/Ch/OUTPUT")) == "Ch"  # 大小写不敏感
    assert default_report_name("folder", Path("/output")) == "output"       # 根目录回退

    # 单 PSD 任务
    assert default_report_name("single", Path("/manga/Ch"), "001.psd") == "001"
    assert default_report_name("single", Path("/manga/Ch/output"), "001.psd") == "Ch"
    assert default_report_name("single", Path("/output"), "001.psd") == "001"


def test_console_visibility_rules():
    """回归：直接运行 py 始终保留控制台；打包产物跟随 hide_console 设置。"""
    from mangaproof.console import apply_console_visibility, decide_console_hidden
    from mangaproof.config.settings import Settings

    # 直接运行 python：开关不生效，始终保留控制台
    assert decide_console_hidden(False, "win32", True) is False
    assert decide_console_hidden(False, "win32", False) is False
    # 打包产物（Windows）：默认隐藏，关闭开关后恢复显示
    assert decide_console_hidden(True, "win32", True) is True
    assert decide_console_hidden(True, "win32", False) is False
    # 非 Windows：运行时不可切换
    assert decide_console_hidden(True, "linux", True) is False
    assert decide_console_hidden(True, "darwin", False) is False
    # Linux 下 apply 为 no-op，不抛异常
    s = Settings()
    assert s.hide_console is True
    apply_console_visibility(s)


def test_source_run_predicate():
    """回归：源码运行判定 = ``sys.frozen`` 与 Android **都为假**，且运行事实可注入。

    与 :func:`test_console_visibility_rules` 同一个形状 —— 把运行事实当参数传进去
    枚举真值表，不去 patch 全局 ``sys``（照 `console.decide_console_hidden` 的做法）。

    这条判定是更新页「源码运行只检查、不下载」的唯一依据：
    · 漏判 frozen → 打包发行版也下载不了更新；
    · **漏判 Android → 安卓端被当成源码运行，更新包下载被禁、还提示"请 git pull"**
      （p4a 打的 APK 不是 PyInstaller，不设 sys.frozen，但它同样是打包发行版；
      下载 APK 正是安卓端唯一的更新方式）。这一条是 2026-09-26 真机上要防的回归。
    """
    import sys

    from mangaproof.utils.platform import is_source_run

    # 真值表：只有「非冻结 且 非 Android」才是源码运行
    assert is_source_run(frozen=True, android=False) is False   # PyInstaller 打包产物
    assert is_source_run(frozen=True, android=True) is False    # 冻结 + Android
    assert is_source_run(frozen=False, android=True) is False   # p4a APK ← 关键一格
    assert is_source_run(frozen=False, android=False) is True   # 直接跑 python

    # 不传参数时读真实环境：桌面开发机（pytest）就是源码运行，二者严格互为反面
    assert is_source_run() is (not bool(getattr(sys, "frozen", False)))


def test_settings_hide_console_persisted():
    """hide_console 设置随 settings.json 持久化。"""
    import json
    import tempfile

    from mangaproof.config.settings import SettingsManager

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "settings.json"
        sm = SettingsManager(path)
        assert sm.settings.hide_console is True  # 默认开启隐藏
        sm.settings.hide_console = False
        sm.save()
        sm2 = SettingsManager(path)
        assert sm2.settings.hide_console is False


def test_zoom_scaling_policy():
    """回归：缩放 <100% 平滑下采样，>=100% 最近邻显示像素块（类 PS）。"""
    from mangaproof.ui.viewer_widget import smooth_scaling_for

    assert smooth_scaling_for(0.2) is True
    assert smooth_scaling_for(0.6) is True
    assert smooth_scaling_for(0.99) is True
    assert smooth_scaling_for(1.0) is False
    assert smooth_scaling_for(2.5) is False
    assert smooth_scaling_for(8.0) is False


def test_visual_bounds_computed_flag():
    """回归：视觉边界缓存区分「未计算」与「计算后无内容」（透明图层不反复提取）。"""
    import numpy as np

    from mangaproof.psd.layer_model import LayerInfo

    info = LayerInfo(
        id="x", name="t", bounds=(0, 0, 10, 10), visible=True,
        layer_type="pixel",
        image_loader=lambda: np.zeros((10, 10, 4), dtype=np.uint8),  # 全透明
    )
    assert not info.has_visual_bounds()
    assert info.visual_bounds() is None
    assert info.has_visual_bounds()          # 已计算（结果为空）
    assert info.visual_bounds() is None      # 二次调用命中缓存，不再提取

    filled = LayerInfo(
        id="y", name="f", bounds=(0, 0, 10, 10), visible=True,
        layer_type="pixel",
        image_loader=lambda: np.full((10, 10, 4), 255, dtype=np.uint8),
    )
    assert filled.visual_bounds() == (0, 0, 10, 10)
    assert filled.has_visual_bounds()


def test_merged_fast_path_matches():
    """回归：merged 提取优先走 Pillow C 解码，与 psd-tools 结果像素一致。"""
    import numpy as np

    from psd_tools import PSDImage

    from mangaproof.psd.document import PSDDocument
    from mangaproof.psd.loader import get_merged_pil_fast

    path = DATA_DIR / "001.psd"
    doc = PSDDocument(path)
    arr = doc.merged_np()
    ref = np.asarray(PSDImage.open(path).topil().convert("RGBA"))
    # 尺寸随夹具走（不再写死占位夹具的 400x600）；重点是两条路径结果一致
    assert arr.shape == ref.shape, (arr.shape, ref.shape)
    w, h = doc.size
    assert arr.shape[:2] == (h, w), (arr.shape, (h, w))
    assert np.array_equal(arr, ref), "C 路径与 psd-tools 结果不一致"

    # 直接调用快速路径
    img = get_merged_pil_fast(path, expect_size=(w, h))
    assert img is not None and img.size == (w, h)
    # 尺寸校验不符 → 回退信号
    assert get_merged_pil_fast(path, expect_size=(999, 999)) is None
    # 文件缺失 → 回退信号
    assert get_merged_pil_fast(Path("/nonexistent/x.psd")) is None


def test_psd_accel_prediction_correctness():
    """回归：ZIP 预测解码在原生和回退路径都逐字节还原原始数据。"""
    import numpy as np

    import psd_tools.compression as comp
    from mangaproof import psd_accel

    original = comp.decode_prediction
    rng = np.random.default_rng(7)

    for (w, h, depth) in [
        (300, 200, 8), (17, 5, 8), (256, 256, 16), (3, 3, 16), (100, 50, 8),
        (17, 5, 32),
    ]:
        raw = rng.integers(0, 256, w * h * (depth // 8), dtype=np.uint8).tobytes()
        enc = comp.encode_prediction(raw, w, h, depth)
        with psd_accel.prediction_scope():
            got = comp.decode_prediction(enc, w, h, depth)
        assert comp.decode_prediction is original
        assert got == raw, f"预测解码不一致: {w}x{h} d{depth}"


def test_compare_settings_roundtrip():
    """自动对比设置：新字段读写、非法值回退、旧版配置缺省为默认。"""
    from mangaproof.config.settings import (
        DEFAULT_COMPARE_FORM,
        DEFAULT_COMPARE_MODE,
        DEFAULT_COMPARE_SPEED_HZ,
        SettingsManager,
    )

    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "settings.json"

        # 默认值：对比形式默认闪切，升级后行为零变化
        sm = SettingsManager(p)
        assert sm.settings.compare_form == DEFAULT_COMPARE_FORM == "flash"
        assert sm.settings.compare_mode == "auto"
        assert sm.settings.compare_speed_hz == 4

        # 写入并回读（形式 + 模式 + 速度）
        sm.settings.compare_form = "split"
        sm.settings.compare_mode = "manual"
        sm.settings.compare_speed_hz = 8
        sm.save()
        sm2 = SettingsManager(p)
        assert sm2.settings.compare_form == "split"
        assert sm2.settings.compare_mode == "manual"
        assert sm2.settings.compare_speed_hz == 8

        # 非法值回退默认
        p.write_text(
            json.dumps(
                {
                    "compare_form": "bogus",
                    "compare_mode": "bogus",
                    "compare_speed_hz": 999,
                }
            ),
            encoding="utf-8",
        )
        sm3 = SettingsManager(p)
        assert sm3.settings.compare_form == DEFAULT_COMPARE_FORM
        assert sm3.settings.compare_mode == DEFAULT_COMPARE_MODE
        assert sm3.settings.compare_speed_hz == DEFAULT_COMPARE_SPEED_HZ

        # 旧版配置（无新字段）→ 默认值
        p.write_text(json.dumps({"layer_display_ratio": 0.5}), encoding="utf-8")
        sm4 = SettingsManager(p)
        assert sm4.settings.compare_form == "flash"
        assert sm4.settings.compare_mode == "auto"
        assert sm4.settings.compare_speed_hz == 4


if __name__ == "__main__":
    import pytest

    raise SystemExit(pytest.main([__file__, *sys.argv[1:]]))
