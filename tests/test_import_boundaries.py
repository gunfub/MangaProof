# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""检查模块间的显式依赖和导入时的间接依赖。"""

import ast
import subprocess
import sys
from functools import cache
from graphlib import CycleError, TopologicalSorter
from importlib.util import resolve_name
from pathlib import Path
from textwrap import dedent

import pytest

ROOT = Path(__file__).resolve().parents[1]
PSD_MODULES = ("mangaproof.psd", "mangaproof.psd_accel", "psd_tools", "numpy", "PIL")
SETTINGS_EXCLUDED = PSD_MODULES + (
    "mangaproof.camera", "mangaproof.poprako", "mangaproof.update", "httpx",
)


def _imports(module: str, root: Path = ROOT):
    """包括函数内的导入，按包名解析相对导入和 from ... import ...。"""
    path = root.joinpath(*module.split(".")).with_suffix(".py")
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    package = module.rpartition(".")[0]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package)
            for alias in node.names:
                yield f"{base}.{alias.name}"


def _dependencies(names, roots):
    return sorted(
        name for name in names
        if any(name == root or name.startswith(root + ".") for root in roots)
    )


@cache
def _project_imports():
    """包的 __init__.py 对应包本身，保留原有导入路径以解析相对导入。"""
    imports = {"main": set(_imports("main"))}
    for package in ("mangaproof", "mangaproof_shared", "updater", "scripts"):
        for path in (ROOT / package).rglob("*.py"):
            module = ".".join(path.relative_to(ROOT).with_suffix("").parts)
            imports[module.removesuffix(".__init__")] = set(_imports(module))
    return imports


def _check_acyclic(imports):
    graph = TopologicalSorter()
    for module, names in imports.items():
        # 直接执行构建脚本时，Python 优先从脚本所在目录加载模块。
        prefixes = ("",)
        if module.startswith("scripts."):
            prefixes = (module.rpartition(".")[0] + ".", "")
        for name in names:
            for prefix in prefixes:
                # from a import b 优先匹配子模块 a.b，否则 b 是 a 导出的符号。
                dependency = prefix + name
                if dependency not in imports and "." in name:
                    dependency = dependency.rpartition(".")[0]
                if dependency in imports:
                    graph.add(module, dependency)
                    break
    graph.prepare()  # 检出环时 CycleError 会列出完整路径。


def test_project_explicit_imports_are_acyclic():
    _check_acyclic(_project_imports())


@pytest.mark.parametrize("suite", ["gui_smoke", "poprako_dialog", "update_dialog"])
def test_ui_integration_uses_public_window_members(suite):
    """只检查本函数直接构造的产品窗口，避免按变量名猜测或限制测试替身。"""
    path = ROOT / "tests" / f"test_{suite}.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    classes = {"MainWindow", "ViewerWidget", "PoprakoSyncDialog", "UpdateDialog"}
    for function in tree.body:
        if not isinstance(function, ast.FunctionDef):
            continue
        windows = set()
        for node in ast.walk(function):
            match node:
                case ast.Assign(targets=[ast.Name(id=name)], value=ast.Call(func=ast.Name(id=cls))):
                    if cls in classes:
                        windows.add(name)
        for node in ast.walk(function):
            match node:
                case ast.Attribute(value=ast.Name(id=name), attr=member) if name in windows:
                    if member.startswith("_") and not member.startswith("__"):
                        pytest.fail(f"{path.name}:{node.lineno} 请通过公开行为验证 {name}.{member}")


def test_script_cycle_through_sibling_symbol_import(tmp_path):
    scripts = tmp_path / "scripts" / "android"
    scripts.mkdir(parents=True)
    (scripts / "build_android.py").write_text("import analyze_lock_deps\n", encoding="utf-8")
    (scripts / "analyze_lock_deps.py").write_text(
        "from build_android import REPO_ROOT\n", encoding="utf-8"
    )
    names = ("scripts.android.build_android", "scripts.android.analyze_lock_deps")
    imports = {name: set(_imports(name, tmp_path)) for name in names}
    with pytest.raises(CycleError) as error:
        _check_acyclic(imports)
    assert set(error.value.args[1]) == set(names)


def test_application_dependencies_point_away_from_entry_points_and_ui():
    for module, names in _project_imports().items():
        package, _, relative = module.partition(".")
        if package != "mangaproof":
            continue
        feature = relative.partition(".")[0]
        forbidden = ("main", "updater", "mangaproof.main")
        if feature not in {"main", "ui"}:
            forbidden += ("mangaproof.ui",)
        if feature in {"camera", "review", "psd", "poprako", "report", "update"}:
            forbidden += ("PySide6",)
        if feature == "config":
            forbidden += SETTINGS_EXCLUDED
        if feature == "review":
            forbidden += PSD_MODULES + ("mangaproof.poprako", "mangaproof.report", "mangaproof.update")
        assert not _dependencies(names, forbidden), module


def test_camera_positioning_leaves_pixel_processing_to_layer_model():
    assert not _dependencies(_imports("mangaproof.camera.centering"), ("numpy", "PIL", "psd_tools"))


def _loaded_modules(code: str, *, stdlib_only: bool = True):
    """隔离 pytest 收集阶段的导入。默认禁用 site，验证仅标准库环境。"""
    flags = ["-I", "-S"] if stdlib_only else ["-I"]
    result = subprocess.run(
        [
            sys.executable, *flags, "-c",
            "import sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            f"{dedent(code)}\n"
            "print(*sys.modules, sep='\\n')",
            str(ROOT),
        ],
        stdout=subprocess.PIPE,
        text=True,
        check=True,
        timeout=10,
    )
    return result.stdout.splitlines()


def test_task_session_needs_only_stdlib_and_no_ui():
    forbidden = PSD_MODULES + ("mangaproof.ui", "PySide6")
    assert not _dependencies(_imports("mangaproof.review.session"), forbidden)
    loaded = _loaded_modules("from mangaproof.review.session import TaskSession\nTaskSession()")
    assert not _dependencies(loaded, forbidden)


def test_task_open_decisions_do_not_need_ui_or_decoders():
    forbidden = PSD_MODULES + ("mangaproof.ui", "PySide6")
    loaded = _loaded_modules("from mangaproof.review.opening import LoadTask, TaskLoadResult")
    assert not _dependencies(loaded, forbidden)
    assert not _dependencies(_imports("mangaproof.ui.task_open"), ("mangaproof.ui.main_window",))


def test_annotation_commands_need_only_stdlib_and_no_ui():
    forbidden = PSD_MODULES + ("mangaproof.ui", "PySide6")
    loaded = _loaded_modules(
        "from mangaproof.review.annotations import AnnotationCommands, DrawingMode\n"
        "from mangaproof.review.session import TaskSession\n"
        "assert AnnotationCommands(TaskSession()).cancel(DrawingMode()).interrupt_compare"
    )
    assert not _dependencies(loaded, forbidden)
    assert not _dependencies(_imports("mangaproof.ui.annotations"), ("mangaproof.ui.main_window",))


def test_review_panel_projection_needs_only_stdlib_and_no_ui():
    forbidden = PSD_MODULES + ("mangaproof.ui", "PySide6")
    assert not _dependencies(_imports("mangaproof.review.panels"), forbidden)
    loaded = _loaded_modules("from mangaproof.review.panels import project_panels")
    assert not _dependencies(loaded, forbidden)
    assert not _dependencies(
        _imports("mangaproof.ui.review_panels"), ("mangaproof.ui.main_window",),
    )


def test_review_navigation_and_canvas_do_not_depend_on_window():
    for module in ("mangaproof.ui.navigation", "mangaproof.ui.review_canvas"):
        assert not _dependencies(_imports(module), ("mangaproof.ui.main_window",))
    assert not _dependencies(
        _imports("mangaproof.ui.main_window"),
        ("mangaproof.camera.centering", "mangaproof.camera.zoom", "mangaproof.preload.OpenRequest"),
    )


def test_window_controls_do_not_depend_on_window_or_background_jobs():
    for module in ("window_layout", "window_commands", "nav_pad"):
        assert not _dependencies(
            _imports(f"mangaproof.ui.{module}"),
            (
                "mangaproof.ui.main_window", "mangaproof.ui.task_open",
                "mangaproof.ui.report_jobs", "mangaproof.ui.update_jobs",
                "mangaproof.ui.poprako_jobs",
            ),
        )


def test_task_extensions_are_platform_independent_and_binding_needs_only_stdlib():
    forbidden = ("mangaproof.poprako",)
    assert not _dependencies(_imports("mangaproof.review.state"), forbidden)
    loaded = _loaded_modules("from mangaproof.review.state import TaskState\nTaskState().to_dict()")
    assert not _dependencies(loaded, forbidden)
    loaded = _loaded_modules("from mangaproof.poprako.binding import PoprakoBinding")
    assert not _dependencies(loaded, ("mangaproof.ui", "PySide6", "httpx"))


def test_main_window_only_wires_independent_service_entries():
    assert not _dependencies(
        _imports("mangaproof.ui.main_window"),
        (
            "mangaproof.update", "mangaproof.poprako", "mangaproof.ui.update_dialog",
            "mangaproof.ui.poprako_dialog", "mangaproof.ui.update_jobs", "mangaproof.ui.poprako_jobs",
            "mangaproof.ui.worker_handle", "PySide6.QtCore.QDeadlineTimer", "PySide6.QtCore.QThread",
        ),
    )
    assert not _dependencies(
        _imports("mangaproof.ui.window_shutdown"), ("mangaproof.ui.main_window",),
    )
    for name, other in (("update", "poprako"), ("poprako", "update")):
        assert not _dependencies(
            _imports(f"mangaproof.ui.{name}_flow"),
            ("mangaproof.ui.main_window", f"mangaproof.ui.{other}_flow", f"mangaproof.{other}"),
        )
    loaded = _loaded_modules(
        "from mangaproof.ui.main_window import MainWindow", stdlib_only=False,
    )
    assert not _dependencies(
        loaded,
        ("mangaproof.ui.poprako_dialog", "mangaproof.poprako.client", "mangaproof.ui.update_dialog"),
    )


def test_poprako_account_works_without_qt_network_or_psd_decoders():
    loaded = _loaded_modules("from mangaproof.poprako.account import PoprakoAccount")
    assert not _dependencies(
        loaded, PSD_MODULES + ("mangaproof.ui", "PySide6", "mangaproof.poprako.client", "httpx"),
    )


def test_credentials_are_lazy_and_work_without_the_desktop_backend():
    imports = (
        "from mangaproof.poprako import credentials\n"
        "from mangaproof.update import cdk_store\n"
    )
    forbidden = ("PySide6", "keyring", "httpx", "mangaproof.ui")
    assert not _dependencies(_loaded_modules(imports, stdlib_only=False), forbidden)
    # -S 隔离系统凭据库，在确实缺少依赖时检查两个入口的默认回退。
    modules = _loaded_modules(
        imports
        + "from mangaproof.utils.platform import PlatformFacts, use_platform\n"
        + "with use_platform(PlatformFacts('linux', 'x64')):\n"
        + "    assert not credentials.keyring_available()\n"
        + "    assert not cdk_store.keyring_available()\n"
    )
    assert not _dependencies(modules, forbidden)


def test_poprako_sync_works_without_qt_network_or_psd_decoders():
    forbidden = PSD_MODULES + ("mangaproof.ui", "PySide6", "mangaproof.poprako.client", "httpx")
    for module in ("mangaproof.poprako.sync", "mangaproof.poprako.upload"):
        assert not _dependencies(_imports(module), forbidden)
    loaded = _loaded_modules(
        "from mangaproof.poprako.sync import PoprakoSyncController\n"
        "assert PoprakoSyncController(None, None).state.prepare_upload() is None"
    )
    assert not _dependencies(loaded, forbidden)


def test_poprako_pages_do_not_depend_on_dialog_or_background_requests():
    forbidden = (
        "mangaproof.ui.poprako_dialog", "mangaproof.ui.poprako_jobs", "mangaproof.ui.poprako_worker",
    )
    for name in ("page", "navigation", "account", "target", "comics", "mapping", "upload"):
        module = f"mangaproof.ui.poprako_{name}"
        assert not _dependencies(_imports(module), forbidden), module


def test_report_decisions_do_not_load_qt_psd_or_pdf_engine():
    forbidden = PSD_MODULES + ("mangaproof.ui", "PySide6", "mangaproof.report.generator", "reportlab")
    assert not _dependencies(_imports("mangaproof.report.controller"), forbidden)
    loaded = _loaded_modules(
        "from mangaproof.report.controller import ReportController\n"
        "from mangaproof.report.results import NumberingResult, ReportResult"
    )
    assert not _dependencies(loaded, forbidden)


def test_preload_coordinator_does_not_import_ui_or_settings():
    forbidden = ("mangaproof.ui", "PySide6", "mangaproof.config.settings")
    assert not _dependencies(_imports("mangaproof.preload"), forbidden)
    loaded = _loaded_modules("from mangaproof.preload import PreloadCoordinator", stdlib_only=False)
    assert not _dependencies(loaded, forbidden)


def test_layer_rules_do_not_import_psd_parser_or_ui():
    forbidden = ("mangaproof.psd.document", "mangaproof.ui", "PySide6", "psd_tools")
    for module in ("mangaproof.psd.layer_tree", "mangaproof.psd.background"):
        assert not _dependencies(_imports(module), forbidden)
    loaded = _loaded_modules("from mangaproof.psd import layer_tree, background", stdlib_only=False)
    assert not _dependencies(loaded, forbidden)


def test_document_resources_are_independent_of_document_facade_and_ui():
    forbidden = ("mangaproof.psd.document", "mangaproof.ui", "PySide6")
    for module in ("mangaproof.psd.resources", "mangaproof.psd.layer_pixels"):
        assert not _dependencies(_imports(module), forbidden)
    loaded = _loaded_modules("from mangaproof.psd import resources, layer_pixels", stdlib_only=False)
    assert not _dependencies(loaded, forbidden)


def test_persistence_has_no_psd_imports():
    assert not _dependencies(_imports("mangaproof.review.persistence"), PSD_MODULES)


def test_persistence_import_does_not_load_psd():
    modules = _loaded_modules("import mangaproof.review.persistence")
    assert not _dependencies(modules, PSD_MODULES)


def test_settings_has_no_feature_imports():
    assert not _dependencies(_imports("mangaproof.config.settings"), SETTINGS_EXCLUDED)
    assert not _dependencies(
        _imports("mangaproof.config.settings_migrations"),
        SETTINGS_EXCLUDED + ("mangaproof.config.settings",),
    )


def test_settings_import_and_defaults_need_only_stdlib():
    # 也在装有依赖的环境中检查，防止可选导入在缺少依赖时静默回退。
    for stdlib_only in (True, False):
        modules = _loaded_modules(
            "from mangaproof.config.settings import Settings\nSettings()",
            stdlib_only=stdlib_only,
        )
        assert not _dependencies(modules, SETTINGS_EXCLUDED + ("PySide6",))


def test_update_sources_has_no_settings_imports():
    imports = _imports("mangaproof.update.sources")
    assert not _dependencies(imports, ("mangaproof.config.settings",))


def test_update_session_needs_only_stdlib_and_no_ui():
    forbidden = ("mangaproof.ui", "PySide6", "httpx", "mangaproof.config")
    assert not _dependencies(_imports("mangaproof.update.session"), forbidden)
    modules = _loaded_modules(
        "from mangaproof.update.session import UpdateSession\n"
        "UpdateSession(source_run=False, android=False)"
    )
    assert not _dependencies(modules, forbidden)


def test_r2_plan_does_not_load_settings_or_poprako():
    # 构造计划时才会取 R2 地址，需覆盖清单请求及下载地址两处。
    modules = _loaded_modules(
        """
        import httpx
        from mangaproof.update import detector, sources

        target = detector.target_for("linux", "x64")
        filename = detector.artifact_name("1.2.11", target)
        transport = httpx.MockTransport(lambda req: httpx.Response(200, json={filename: "a" * 64}))
        sources.r2_plan(version="1.2.11", target=target, branch="stable", transport=transport)
        """,
        stdlib_only=False,
    )
    assert not _dependencies(modules, ("mangaproof.config.settings", "mangaproof.poprako"))


def test_public_settings_constants():
    from mangaproof.config import settings

    assert settings.POSITION_MODES == ("visual", "fast")
    assert settings.Settings().position_mode == settings.POSITION_VISUAL == "visual"
    assert settings.POSITION_FAST == "fast"
    assert settings.R2_PUBLIC_BASE == "https://download.mangaproof.priloba.com"


def test_update_worker_keeps_public_version_comparison():
    from mangaproof.ui import update_worker

    assert "is_newer" in update_worker.__all__
    assert update_worker.is_newer("v1.2.0", "1.2.0.beta")
    assert not update_worker.is_newer("v1.2.0", "1.2.0")


def test_poprako_default_matches_public_api_url():
    from mangaproof.config.settings import DEFAULT_POPRAKO_BASE_URL, PoprakoSettings, Settings
    from mangaproof.poprako import API_BASE_URL

    assert API_BASE_URL == DEFAULT_POPRAKO_BASE_URL == "https://api.poprako.com/api/v1"
    assert Settings().poprako.base_url == API_BASE_URL
    assert PoprakoSettings.from_dict({"base_url": "invalid"}).base_url == API_BASE_URL
    custom = "https://example.test/api/v1"
    assert PoprakoSettings.from_dict({"base_url": custom}).base_url == custom


def test_bootstrap_import_does_not_initialize_qt_or_probe_update_modules():
    modules = _loaded_modules(
        """
        import mangaproof.main
        from mangaproof.config.paths import get_app_dir
        from mangaproof.update import detector, platform

        get_app_dir()
        """,
        stdlib_only=False,
    )
    assert not _dependencies(modules, ("PySide6", "mangaproof.ui"))
    assert not any(name.startswith("mangaproof.update.platform.") for name in modules)


def test_update_platform_imports_are_explicit_and_one_way():
    """打包清单中的实现应有可分析的导入，且实现不反向依赖分发器。"""
    from mangaproof.update.platform import PLATFORM_IMPORTS

    package = "mangaproof.update.platform"
    imports = _imports(f"{package}.__init__")
    assert set(_dependencies(imports, (package,))) == set(PLATFORM_IMPORTS)
    for module in PLATFORM_IMPORTS:
        assert not _dependencies(_imports(module), (package,))


def test_update_platform_loads_only_selected_implementation():
    prefix = "mangaproof.update.platform."
    for system, expected in (
        ("win32", "windows"), ("darwin", "macos"), ("linux", "linux"), ("android", "android"),
    ):
        modules = _loaded_modules(
            f"""
            from mangaproof.update import cache, installer, platform
            from mangaproof.utils.platform import PlatformFacts

            cache.cache_dirs()
            facts = PlatformFacts({system!r}, "amd64")
            assert platform.current_name(facts) == {expected!r}
            assert not any(name.startswith({prefix!r}) for name in sys.modules)
            module = platform.current(facts)
            assert module.__name__ == {prefix + expected!r}
            for name in ("install_dir", "parent_dir", "needs_elevation", "launch_installer"):
                assert callable(getattr(module, name))
            """,
            stdlib_only=False,
        )
        assert [name for name in modules if name.startswith(prefix)] == [prefix + expected]
        assert not _dependencies(modules, ("PySide6",))


def test_installer_logging_path_needs_only_stdlib():
    modules = _loaded_modules(
        """
        from pathlib import Path
        from mangaproof.utils.logging_setup import logs_dir

        assert logs_dir(Path("app")) == Path("app/logs")
        """
    )
    assert not _dependencies(modules, ("mangaproof.config", "mangaproof.ui", "PySide6"))


def test_installer_and_shared_import_only_stdlib_and_own_packages():
    """连函数内的延迟导入一起检查，共享包也不能依赖安装器。"""
    for package in ("updater", "mangaproof_shared"):
        allowed = sys.stdlib_module_names | {package, "mangaproof_shared"}
        for path in (ROOT / package).rglob("*.py"):
            module = ".".join(path.relative_to(ROOT).with_suffix("").parts)
            unexpected = {name for name in _imports(module) if name.split(".")[0] not in allowed}
            assert not unexpected, (module, unexpected)


def test_installer_entry_import_without_main_application():
    modules = _loaded_modules(
        """
        from updater.main import build_parser

        assert "--install-dir" in build_parser().format_help()
        """
    )
    assert not _dependencies(modules, ("mangaproof",))
    assert "mangaproof_shared" in modules


def test_shared_package_can_be_imported_on_its_own():
    modules = _loaded_modules(
        """
        import importlib
        import pkgutil
        import mangaproof_shared

        for info in pkgutil.walk_packages(mangaproof_shared.__path__, "mangaproof_shared."):
            importlib.import_module(info.name)
        """
    )
    assert not _dependencies(modules, ("mangaproof", "updater"))


def test_shared_rules_still_work_through_original_imports(tmp_path, monkeypatch):
    from mangaproof.config import user_data
    from mangaproof.update import checksum, platform_dirs
    from mangaproof.utils import hashing, logging_setup
    from mangaproof_shared import checksum as shared_checksum, paths, user_data as shared_data

    package = tmp_path / "package"
    package.write_bytes(b"abc")
    digest = hashing.file_sha256(package, chunk_size=1)
    assert shared_checksum.verify_file(package, "sha256:" + digest) == digest
    assert checksum.ChecksumMismatch is shared_checksum.ChecksumMismatch
    assert user_data.InvalidRule is shared_data.InvalidRule
    assert user_data.USER_DATA_RULES is shared_data.USER_DATA_RULES
    assert logging_setup.logs_dir(tmp_path) == paths.logs_dir(tmp_path) == tmp_path / "logs"

    monkeypatch.setenv("TEMP", str(tmp_path))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    directory = platform_dirs.update_package_dir(create=False)
    assert directory == tmp_path / "MangaProof-update-package"
    assert not directory.exists()
    assert platform_dirs.data_backup_dir() == directory / "MangaProof-update-data"
    assert platform_dirs.success_marker_path() == directory / "success.marker"
    assert platform_dirs.state_file_path() == directory / "installer-state.json"
