# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""p4a hook 的本地验证：Java 源安装、清单注入、入口 Activity 保留及首屏主题。

真机构建跑在 CI（NDK 交叉编译），但 hook 本身是纯 Python，可以、也应该在本地
把"幂等 / 硬失败 / 注入结果"全部测掉——这几处一旦出错就是 60 分钟构建后才暴露。

对应实现：`packaging/android/p4a_hook.py`。
"""

from __future__ import annotations

import importlib.util
import re
import shutil
import sys
import xml.etree.ElementTree as ET
from configparser import ConfigParser
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

# p4a Qt 模板给 Activity 用的主题。
STYLES_XML = """<?xml version="1.0" encoding="utf-8"?>
<resources>
    <style name="KivySupportCutout" parent="@android:style/Theme.NoTitleBar.Fullscreen">
        <item name="android:windowLayoutInDisplayCutoutMode">shortEdges</item>
    </style>
    <style name="KivyOther" parent="@android:style/Theme.NoTitleBar"></style>
</resources>
"""
PACKAGING_DIR = REPO_ROOT / "packaging" / "android"
HOOK_PATH = PACKAGING_DIR / "p4a_hook.py"
ANDROID_NS = "{http://schemas.android.com/apk/res/android}"


def _load_script(path: Path):
    """按绝对路径独立加载脚本，兼容 p4a 的 hook 入口和未安装项目的构建环境。"""
    spec = importlib.util.spec_from_file_location(f"mangaproof_{path.stem}", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def hook():
    return _load_script(HOOK_PATH)


@pytest.fixture()
def fake_dist(tmp_path):
    """构造 p4a 已生成清单和主题的 dist 目录。"""
    dist = tmp_path / "dist"
    (dist / "src" / "main").mkdir(parents=True)
    manifest = dist / "src" / "main" / "AndroidManifest.xml"
    manifest.write_text(
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<manifest xmlns:android="http://schemas.android.com/apk/res/android">\n'
        '    <application android:name="org.qtproject.qt.android.bindings.QtApplication"\n'
        '                 android:label="@string/app_name">\n'
        '        <activity android:name="org.qtproject.qt.android.bindings.QtActivity"\n'
        '                  android:exported="true">\n'
        '            <intent-filter>\n'
        '                <action android:name="android.intent.action.MAIN" />\n'
        '            </intent-filter>\n'
        '        </activity>\n'
        '    </application>\n'
        '</manifest>\n',
        encoding="utf-8",
    )
    (dist / "src" / "main" / "res" / "values").mkdir(parents=True)
    (dist / "src" / "main" / "res" / "values" / "styles.xml").write_text(
        STYLES_XML, encoding="utf-8")
    return dist


def _after_build(hook, dist, monkeypatch):
    monkeypatch.chdir(dist)
    hook.after_apk_build()
    return dist / "src" / "main" / "AndroidManifest.xml"


# --------------------------------------------------------------------- Java 源

def test_installs_all_java_sources(hook, fake_dist, monkeypatch):
    monkeypatch.chdir(fake_dist)
    hook.before_apk_build()
    java_root = PACKAGING_DIR / "java"
    expected = sorted(p.relative_to(java_root).as_posix() for p in java_root.rglob("*.java"))
    assert expected, "仓库里应有 Java 源"
    installed = sorted(p.relative_to(fake_dist / "src" / "main" / "java").as_posix()
                       for p in (fake_dist / "src" / "main" / "java").rglob("*.java"))
    assert installed == expected
    # provider 必须在（清单注入指向的就是它）
    assert "com/mangaproof/a11y/A11yEnvProvider.java" in installed


def test_installed_java_matches_source_bytewise(hook, fake_dist, monkeypatch):
    _after_build(hook, fake_dist, monkeypatch)
    src = PACKAGING_DIR / "java" / "com" / "mangaproof" / "a11y" / "A11yEnvProvider.java"
    dest = fake_dist / "src" / "main" / "java" / "com" / "mangaproof" / "a11y" / "A11yEnvProvider.java"
    assert dest.read_bytes() == src.read_bytes()


def test_missing_provider_java_stops_build(fake_dist, tmp_path, monkeypatch):
    """在独立源码树中只放无关类，防止有 Java 源却漏掉清单引用的类。"""
    packaging = tmp_path / "packaging" / "android"
    (packaging / "java").mkdir(parents=True)
    (packaging / "java" / "Other.java").write_text("class Other {}", encoding="utf-8")
    hook = _load_script(shutil.copyfile(HOOK_PATH, packaging / "p4a_hook.py"))
    monkeypatch.chdir(fake_dist)
    with pytest.raises(RuntimeError, match=r"缺少必需文件.*A11yEnvProvider\.java"):
        hook.before_apk_build()


# --------------------------------------------------------------------- 清单

def test_injects_provider_only(hook, fake_dist, monkeypatch):
    """hook 注入 provider 后，入口 Activity 保持 p4a 渲染的原样。"""
    manifest = ET.parse(_after_build(hook, fake_dist, monkeypatch))
    application, = manifest.findall("application")
    assert application.get(f"{ANDROID_NS}name") == "org.qtproject.qt.android.bindings.QtApplication"
    activity, = application.findall("activity")
    assert activity.get(f"{ANDROID_NS}name") == "org.qtproject.qt.android.bindings.QtActivity"
    assert activity.get(f"{ANDROID_NS}exported") == "true"
    provider = application.find(f"provider[@{ANDROID_NS}name='com.mangaproof.a11y.A11yEnvProvider']")
    assert provider is not None
    assert provider.get(f"{ANDROID_NS}authorities") == "com.priloba.mangaproof.a11y.env"
    assert provider.get(f"{ANDROID_NS}exported") == "false"


def test_hook_is_idempotent(hook, fake_dist, monkeypatch):
    first = _after_build(hook, fake_dist, monkeypatch).read_text(encoding="utf-8")
    second = _after_build(hook, fake_dist, monkeypatch).read_text(encoding="utf-8")
    assert first == second, "重复执行不应改变清单（否则每次 before_apk_* 都会重复注入）"
    providers = ET.fromstring(second).findall("application/provider")
    assert [p.get(f"{ANDROID_NS}name") for p in providers].count("com.mangaproof.a11y.A11yEnvProvider") == 1


def test_missing_manifest_is_hard_failure_when_required(hook, tmp_path, monkeypatch):
    (tmp_path / "dist" / "src" / "main").mkdir(parents=True)
    monkeypatch.chdir(tmp_path / "dist")
    with pytest.raises(RuntimeError, match="清单不存在"):
        hook.after_apk_build()


def test_missing_manifest_is_tolerated_early(hook, tmp_path, monkeypatch):
    """before_apk_build 阶段清单还没生成：只拷 Java，不报错。"""
    dist = tmp_path / "dist"
    (dist / "src" / "main").mkdir(parents=True)
    monkeypatch.chdir(dist)
    hook.before_apk_build()
    assert not (dist / "src" / "main" / "AndroidManifest.xml").exists()
    assert (dist / "src" / "main" / "java" / "com" / "mangaproof" / "a11y"
            / "A11yEnvProvider.java").is_file()


# --------------------------------------------------------------------- 阶段断言

def test_before_apk_assemble_asserts_patch_done(hook, tmp_path, monkeypatch):
    """组装前必须确认注入完成（否则会打出"点了没反应"的包）。"""
    dist = tmp_path / "dist"
    (dist / "src" / "main").mkdir(parents=True)
    monkeypatch.chdir(dist)
    with pytest.raises(RuntimeError, match="清单不存在"):
        hook.before_apk_assemble()


def test_assemble_rechecks_manifest_after_successful_build(hook, fake_dist, monkeypatch):
    manifest = _after_build(hook, fake_dist, monkeypatch)
    manifest.unlink()
    with pytest.raises(RuntimeError, match="清单不存在"):
        hook.before_apk_assemble()


def test_before_apk_assemble_passes_after_patch(hook, fake_dist, monkeypatch):
    """按 p4a 的调用次序运行，组装前复核不得重复写入清单或主题。"""
    monkeypatch.chdir(fake_dist)
    manifest = fake_dist / "src" / "main" / "AndroidManifest.xml"
    styles = fake_dist / "src" / "main" / "res" / "values" / "styles.xml"
    original = manifest.read_bytes()
    manifest.unlink()
    hook.before_apk_build()
    manifest.write_bytes(original)
    hook.after_apk_build()
    patched, themed = manifest.read_bytes(), styles.read_bytes()
    assert len(ET.fromstring(patched).findall("application/provider")) == 2
    assert b"@drawable/mangaproof_splash" in themed
    hook.before_apk_assemble()
    assert manifest.read_bytes() == patched
    assert styles.read_bytes() == themed


# ------------------------------------------------------- 首屏背景（启动底色 + Logo）

def test_splash_background_injected_into_activity_theme(hook, fake_dist, monkeypatch):
    """必须注入到 **Activity 实际使用的主题** 上。

    p4a 模板里 Application 主题是 android:apptheme、Activity 主题硬编码
    @style/KivySupportCutout；Activity 主题会覆盖 Application 主题，所以只设
    apptheme 不生效 —— 这条测试钉住"改的是 KivySupportCutout"。
    """
    _after_build(hook, fake_dist, monkeypatch)
    styles = fake_dist / "src" / "main" / "res" / "values" / "styles.xml"
    themes = ET.parse(styles)
    activity = themes.find("style[@name='KivySupportCutout']")
    other = themes.find("style[@name='KivyOther']")
    assert activity is not None and other is not None
    assert activity.findtext("item[@name='android:windowBackground']") == "@drawable/mangaproof_splash"
    assert activity.findtext("item[@name='android:windowLayoutInDisplayCutoutMode']") == "shortEdges"
    assert other.find("item[@name='android:windowBackground']") is None


def test_splash_injection_is_idempotent(hook, fake_dist, monkeypatch):
    styles = fake_dist / "src" / "main" / "res" / "values" / "styles.xml"
    _after_build(hook, fake_dist, monkeypatch)
    first = styles.read_text(encoding="utf-8")
    _after_build(hook, fake_dist, monkeypatch)
    assert styles.read_text(encoding="utf-8") == first
    assert first.count("android:windowBackground") == 1


def test_splash_missing_styles_warns_but_does_not_fail(hook, fake_dist, monkeypatch, capsys):
    """找不到可改写的 styles.xml：只警告、不抛错（首屏是观感问题，不该阻断出包）。"""
    (fake_dist / "src" / "main" / "res" / "values" / "styles.xml").unlink()
    monkeypatch.chdir(fake_dist)
    hook.before_apk_assemble()
    output = capsys.readouterr().out
    assert "未找到可改写的 styles.xml" in output
    assert "首屏背景未注入成功" in output
    manifest = ET.parse(fake_dist / "src" / "main" / "AndroidManifest.xml")
    assert len(manifest.findall("application/provider")) == 2


@pytest.fixture()
def build_config(monkeypatch, tmp_path):
    """模拟部署工具提供的配置接口，检查实际写出的 buildozer.spec。"""
    build_android = _load_script(REPO_ROOT / "scripts" / "android" / "build_android.py")

    class BuildozerConfig:
        def __init__(self, spec_file, pysidedeploy_config):
            self.spec_file = spec_file
            self.parser = ConfigParser()
            self.parser.read(spec_file, encoding="utf-8")

        def get_value(self, section, key):
            return self.parser.get(section, key, fallback=None)

        def update_config(self):
            with self.spec_file.open("w", encoding="utf-8") as stream:
                self.parser.write(stream)

    # Android 部署工具的依赖仅安装在构建机。隔离本次导入和脚本追加的搜索路径。
    buildozer = SimpleNamespace(BuildozerConfig=BuildozerConfig)
    monkeypatch.setitem(sys.modules, "deploy_lib.android", SimpleNamespace(buildozer=buildozer))
    monkeypatch.setattr(sys, "path", sys.path.copy())
    build_android.patch_buildozer_config(
        requirements=[], icons={"fallback": "ico/Android-foreground.png"},
        version="1.3.0", api=35, min_api=30, ndk_api=30, recipes_dir=None,
    )
    spec = tmp_path / "buildozer.spec"
    buildozer.BuildozerConfig(spec, None)
    config = ConfigParser()
    config.read(spec, encoding="utf-8")
    assert Path(config["app"]["p4a.hook"]) == HOOK_PATH
    return config["app"]


def test_splash_resources_exist_and_are_wired(build_config):
    """资源本体与构建参数都要在（防止只改了一半）。"""
    res = PACKAGING_DIR / "res"
    splash = (res / "drawable" / "mangaproof_splash.xml").read_text(encoding="utf-8")
    colors = (res / "values" / "colors.xml").read_text(encoding="utf-8")
    themes = (res / "values" / "themes.xml").read_text(encoding="utf-8")
    assert "@color/mangaproof_splash_bg" in splash
    assert "@drawable/mangaproof_logo" in splash
    assert "#202227" in colors                      # 需求方指定的底色
    # fullscreen 时 p4a 会拼 .Fullscreen，两个变体都要有
    assert 'name="MangaProofSplash"' in themes
    assert 'name="MangaProofSplash.Fullscreen"' in themes

    resources = build_config["android.add_resources"].split(",")
    assert "ico/Android-foreground.png:drawable-nodpi/mangaproof_logo.png" in resources
    for path in ("drawable/mangaproof_splash.xml", "values/colors.xml", "values/themes.xml"):
        assert f"packaging/android/res/{path}:{path}" in resources
    assert build_config["android.apptheme"] == "@style/MangaProofSplash"


def test_injects_file_provider_for_the_system_installer(hook, fake_dist, monkeypatch):
    """需求 §65：注入 androidx FileProvider，供 QDesktopServices.openUrl 把 APK 交出去。

    类名**必须**是 `androidx.core.content.FileProvider` 本身 —— Qt 的
    getFileProviderAuthorities() 是按清单里的类名做子串匹配的，自建子类会被忽略
    （症状：openUrl 返回 false，日志 "No file provider found"）。
    """
    manifest = ET.parse(_after_build(hook, fake_dist, monkeypatch))
    application, = manifest.findall("application")
    assert len(application.findall("activity")) == 1
    providers = application.findall("provider")
    assert len(providers) == 2
    by_name = {p.get(f"{ANDROID_NS}name"): p for p in providers}
    assert "com.mangaproof.a11y.A11yEnvProvider" in by_name
    provider = by_name["androidx.core.content.FileProvider"]
    assert provider.get(f"{ANDROID_NS}authorities") == "com.priloba.mangaproof.qtprovider"
    assert provider.get(f"{ANDROID_NS}exported") == "false"
    assert provider.get(f"{ANDROID_NS}grantUriPermissions") == "true"
    metadata = provider.find(f"meta-data[@{ANDROID_NS}name='android.support.FILE_PROVIDER_PATHS']")
    assert metadata is not None and metadata.get(f"{ANDROID_NS}resource") == "@xml/qtprovider_paths"


def test_file_provider_injection_is_idempotent(hook, fake_dist, monkeypatch):
    """已有清单时三个阶段都可能执行注入，不许叠加。"""
    monkeypatch.chdir(fake_dist)
    hook.before_apk_build()
    first = _after_build(hook, fake_dist, monkeypatch).read_text(encoding="utf-8")
    hook.before_apk_assemble()
    second = (fake_dist / "src" / "main" / "AndroidManifest.xml").read_text(encoding="utf-8")
    assert first == second
    assert second.count("androidx.core.content.FileProvider") == 1


@pytest.mark.parametrize("count", [0, 2])
def test_injection_refuses_ambiguous_manifest(hook, tmp_path, monkeypatch, count):
    """缺少或重复 </application> 时失败，保留原始清单。"""
    dist = tmp_path / "dist"
    (dist / "src" / "main").mkdir(parents=True)
    manifest = dist / "src" / "main" / "AndroidManifest.xml"
    original = "<manifest>" + "</application>" * count + "</manifest>"
    manifest.write_text(original, encoding="utf-8")
    monkeypatch.chdir(dist)
    with pytest.raises(RuntimeError, match="无法安全注入"):
        hook.after_apk_build()
    assert manifest.read_text(encoding="utf-8") == original


def test_file_provider_resource_exists_and_is_wired(build_config, hook, fake_dist, monkeypatch):
    """资源本体、投放参数、清单引用三者必须对齐（只改一半会在构建期才炸）。"""
    paths_xml = (PACKAGING_DIR / "res" / "xml" / "qtprovider_paths.xml").read_text(encoding="utf-8")
    root = ET.fromstring(paths_xml)
    entries = [(child.tag, child.get("name"), child.get("path")) for child in root]
    assert entries == [("external-path", "download", "Download/")], (
        "只开放系统 Download；不要照抄 Qt 模板的 path=\"/\"（会放开整个外部存储）"
    )

    resources = build_config["android.add_resources"].split(",")
    assert "packaging/android/res/xml/qtprovider_paths.xml:xml/qtprovider_paths.xml" in resources
    manifest = ET.parse(_after_build(hook, fake_dist, monkeypatch))
    metadata = manifest.find(
        f"application/provider[@{ANDROID_NS}name='androidx.core.content.FileProvider']"
        f"/meta-data[@{ANDROID_NS}name='android.support.FILE_PROVIDER_PATHS']"
    )
    assert metadata is not None and metadata.get(f"{ANDROID_NS}resource") == "@xml/qtprovider_paths"


def test_request_install_packages_permission_is_declared(build_config):
    """Android 8+ 调起系统安装器必须有 REQUEST_INSTALL_PACKAGES（需求 §65）。"""
    permissions = build_config["android.permissions"].split(",")
    assert "android.permission.REQUEST_INSTALL_PACKAGES" in permissions
    assert "android.permission.MANAGE_EXTERNAL_STORAGE" in permissions


def test_androidx_core_gradle_dependency_is_declared(build_config):
    """声明了 `androidx.core.content.FileProvider` 就必须把它所在的构件也打进去。

    Android 会在**进程启动时**实例化清单里声明的每个 provider —— 清单引用了一个
    不在包内的类 = ClassNotFoundException = **启动即崩**；而清单合并器不校验类是否
    存在，**构建期完全不报错**。实测 v1.1.14.alpha 的 APK 里没有任何 androidx 类，
    所以这条依赖是必需的，不是"预防性"的。

    传递路径：buildozer `android.gradle_dependencies` → p4a `--depend`
    → build.tmpl.gradle 的 `implementation '<dep>'`。
    """
    # 版本必须带显式版本号：androidx 构件不带版本无法解析
    dependencies = build_config["android.gradle_dependencies"].split(",")
    assert any(re.fullmatch(r"androidx\.core:core:1\.\d+\.\d+", dep) for dep in dependencies)


# --------------------------------------------------- Android 资源文件的合法性（防再犯）

def _illegal_double_hyphens(raw: bytes) -> list[int]:
    """返回 XML 注释**内部**非法的连续连字符位置（排除 <!-- 与 --> 自身）。

    XML 规范禁止注释内容出现连续两个连字符。这条规则在**字节层**生效，所以中文里的
    "——"（U+2014 的 UTF-8 编码含 0x2D 0x2D 字节对）同样非法 —— 本项目就因为
    XML 注释里写了中文破折号，导致 aapt2 编译失败、Gradle 秒挂（CI 实测）。
    """
    out: list[int] = []
    i, n = 0, len(raw)
    while i < n:
        if raw[i:i + 4] == b"<!--":
            j = raw.find(b"-->", i + 4)
            if j < 0:
                out.append(i)
                break
            body = raw[i + 4:j]
            k = body.find(b"--")
            if k >= 0:
                out.append(i + 4 + k)
            i = j + 3
        else:
            i += 1
    return out


def test_android_res_xml_has_no_illegal_double_hyphen():
    """所有投放的 Android 资源 XML 都必须能在字节层通过 XML 注释规则。

    这是"构建期才炸、报错信息还指向别处"的典型：aapt2 只报 `not well-formed`，
    Gradle 秒挂，而根因是注释里一个中文破折号。所以放在单测里，改资源立刻能发现。
    """
    res_dir = PACKAGING_DIR / "res"
    files = sorted(res_dir.rglob("*.xml"))
    assert files, "packaging/android/res 下应有资源 XML"
    offenders = {str(f.relative_to(res_dir)): _illegal_double_hyphens(f.read_bytes())
                 for f in files}
    offenders = {k: v for k, v in offenders.items() if v}
    assert not offenders, f"这些资源 XML 的注释里有非法连续连字符：{offenders}"


def test_android_res_xml_is_well_formed():
    """结构上必须是合法 XML（ElementTree 口径）。"""
    res_dir = PACKAGING_DIR / "res"
    for f in sorted(res_dir.rglob("*.xml")):
        ET.fromstring(f.read_bytes())          # 解析失败即测试失败


def test_splash_resources_survive_aapt2_compile():
    """有 aapt2 时真编一遍（这才是构建期真正会炸的地方）；没有就跳过。"""
    aapt2 = None
    for candidate in (
        Path.home() / "Android/Sdk/build-tools",
        Path("/usr/lib/android-sdk/build-tools"),
    ):
        if candidate.is_dir():
            for bt in sorted(candidate.iterdir(), reverse=True):
                if (bt / "aapt2").is_file():
                    aapt2 = bt / "aapt2"
                    break
        if aapt2:
            break
    if aapt2 is None:
        pytest.skip("本机没有 aapt2，跳过（CI 由构建步骤覆盖）")

    import subprocess
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        work = Path(td)
        (work / "res" / "values").mkdir(parents=True)
        (work / "res" / "drawable").mkdir(parents=True)
        (work / "res" / "drawable-nodpi").mkdir(parents=True)
        for src, dst in (
            (PACKAGING_DIR / "res" / "values" / "colors.xml", work / "res" / "values" / "colors.xml"),
            (PACKAGING_DIR / "res" / "values" / "themes.xml", work / "res" / "values" / "themes.xml"),
            (PACKAGING_DIR / "res" / "drawable" / "mangaproof_splash.xml",
             work / "res" / "drawable" / "mangaproof_splash.xml"),
        ):
            dst.write_bytes(src.read_bytes())
        # Logo 用仓库里真实的那张图
        shutil.copyfile(REPO_ROOT / "ico" / "Android-foreground.png",
                        work / "res" / "drawable-nodpi" / "mangaproof_logo.png")
        proc = subprocess.run(
            [str(aapt2), "compile", "--dir", str(work / "res"), "-o", str(work / "out.zip")],
            capture_output=True, text=True, check=False,
        )
        assert proc.returncode == 0, f"aapt2 compile 失败：\n{proc.stdout}\n{proc.stderr}"
