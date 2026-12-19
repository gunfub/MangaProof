# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""更新页面的单测（需求 §11、§13、§31~§34）。

跑在离屏 Qt 上，不联网。用受控信号测试竞态，另用真实 QThread 验证排队和收尾。
需要 `qapp` fixture（见 tests/test_android_ui_scale.py 的同名 fixture 定义）。

2026-09-24 改版后的两条核心语义，各有一组用例守着：

- **保存不再绑在"会变身的按钮"上**：左侧「保存并检查更新」恒为保存+检查，
  右侧「下载更新」在下载前同样先保存（旧版只在检查那一支保存，检查完之后改的
  代理/限速既不下发也不落盘）；
- **包与选择必须对应**：检查后改分支/渠道 → 右侧按钮置灰并要求重查；
  再点检查会作废上一轮下载的包（防误装旧版本）；MirrorChyan 缺 CDK 时只提示、
  不发请求、不落盘。

另有三条**布局**回归（都是实测踩到过的坑）：
- 下拉框不响应滚轮（与设置页一致）；
- 「代理」行的输入框左右边界、测试按钮右边界与其他行严格对齐；
- 进入「检查中」时进度条与状态文案的变化不许压扁表单行高。
"""

from __future__ import annotations

import hashlib
import sys
import threading
from pathlib import Path

import pytest
from PySide6.QtCore import QEvent, QObject, Qt, Signal
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

from mangaproof.config.settings import SettingsManager, UpdateSettings  # noqa: E402
from mangaproof.ui.update_dialog import (  # noqa: E402
    CACHE_BTN_TEXT,
    CACHE_CLEARED_HINT,
    CHECK_BTN_TEXT,
    DOWNLOAD_BTN_TEXT,
    GITHUB_TOKEN_PLACEHOLDER,
    GITHUB_TOKEN_URL,
    INSTALL_BTN_TEXT,
    MIRRORCHYAN_NEEDS_CDK,
    STALE_SELECTION_HINT,
    SOURCE_RUN_HINT,
    SOURCE_RUN_TOOLTIP,
    CHANNEL_LABELS,
    UpdateDialog,
)


@pytest.fixture(scope="module")
def qapp():
    """复用仓库既有约定：离屏 QApplication（qtbot 未使用，QApplication 全局唯一）。"""
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


pytestmark = pytest.mark.usefixtures("no_keyring", "isolated_update_cache")


class _FakeWorker(QObject):
    """使用真实信号连接，启动和完成由测试驱动，不持有窗口的强引用。"""

    succeeded = Signal(object)
    failed = Signal(object)
    finished = Signal()

    def __init__(self, *, parent=None, **kwargs):
        super().__init__(parent)
        self.kwargs = kwargs
        self.started = False
        self.running = False
        self.cancelled = False
        self.waited = []

    def start(self):
        self.started = True

    def isRunning(self):  # noqa: N802
        return self.running

    def request_cancel(self):
        self.cancelled = True

    def wait(self, ms):
        self.waited.append(ms)
        return not self.running

    def finish(self):
        self.running = False
        self.finished.emit()


class _CheckWorker(_FakeWorker):
    progress = Signal(str)


class _DownloadWorker(_FakeWorker):
    progress = Signal(int, object, object, str)
    notice = Signal(str)
    package = None

    def downloaded(self, package):
        from mangaproof.update.models import DownloadedPackage

        self.package = DownloadedPackage(
            package, hashlib.sha256(package.read_bytes()).hexdigest(),
            str(self.kwargs["release"].version),
        )
        self.succeeded.emit(package)


class _ProxyWorker(_FakeWorker):
    finished_with = Signal(bool, str)


class _CacheWorker(_FakeWorker):
    finished_with = Signal(object)


@pytest.fixture(autouse=True)
def fake_workers(monkeypatch):
    """替换后台线程的构造入口，按类别记录收到的参数。"""
    import mangaproof.ui.update_dialog as ui

    made = {}

    def register(name, kind, worker_type):
        made[kind] = []

        def create(**kwargs):
            worker = worker_type(**kwargs)
            made[kind].append(worker)
            return worker

        monkeypatch.setattr(ui, name, create)

    register("UpdateCheckWorker", "check", _CheckWorker)
    register("UpdateDownloadWorker", "download", _DownloadWorker)
    register("ProxyTestWorker", "proxy", _ProxyWorker)
    register("CacheClearWorker", "cache", _CacheWorker)
    return made


@pytest.fixture(autouse=True)
def cache_prompt(monkeypatch):
    """记录真实确认框内容，默认选取消，避免进入模态事件循环。"""
    from types import SimpleNamespace

    prompt = SimpleNamespace(confirm=False, questions=[])

    def answer(box):
        prompt.questions.append((box.text(), box.defaultButton().text()))
        choice = "清理" if prompt.confirm else "取消"
        next(button for button in box.buttons() if button.text() == choice).click()
        return box.result()

    monkeypatch.setattr(QMessageBox, "exec", answer)
    return prompt


@pytest.fixture(autouse=True)
def packaged_mode():
    """把运行形态钉在**打包产物**上（本模块的默认前提）。

    为什么必须显式钉：pytest 自己就是"源码运行"（没有 ``sys.frozen``），
    所以不钉的话本模块**全部**用例都会落在源码运行分支上 —— 右侧按钮恒置灰、
    输出区还多一段 git 提示。那样一来：

    - 依赖下载路径的用例直接失败；
    - 更糟的是「按钮置灰」类断言会**因为错误的原因通过**（永远是灰的），
      静默失去鉴别力（例如 `test_changing_branch_or_channel_invalidates_result`
      里"分支变了就不该还能下载"那两条）。

    钉成打包态后，本模块其余用例恢复原语义（= 打包产物的行为）；
    源码运行的行为由本文件末尾那组用例专门覆盖（构造时传 ``source_run=True``）。
    """
    from mangaproof.utils.platform import PlatformFacts, use_platform

    with use_platform(PlatformFacts("linux", "x86_64", frozen=True)):
        yield


def _check(
    dlg, workers, *, branch="stable", channel="r2", has_update=True,
    note="新增更新功能", notice="",
):
    """点击检查并从对应的工作线程送回结果。"""
    dlg.branch_combo.setCurrentIndex(dlg.branch_combo.findData(branch))
    dlg.channel_combo.setCurrentIndex(dlg.channel_combo.findData(channel))
    before = len(workers["check"])
    dlg.check_btn.click()
    assert len(workers["check"]) == before + 1
    worker = workers["check"][-1]
    assert worker.started
    outcome = _available_update(branch, has_update, note, notice=notice)
    worker.succeeded.emit(outcome)


def _start_download(dlg, workers):
    before = len(workers["download"])
    dlg.download_btn.click()
    assert len(workers["download"]) == before + 1
    worker = workers["download"][-1]
    assert worker.started
    return worker


def _available_update(branch="stable", has_update=True, note="新增更新功能", *, notice=""):
    from mangaproof.ui.update_worker import CheckOutcome
    from mangaproof.update.models import CheckResult, ReleaseInfo
    from mangaproof.update.version import AppVersion

    target = AppVersion.parse("v1.1.0") if has_update else AppVersion.parse("v1.0.0")
    return CheckOutcome(
        kind="ok",
        result=CheckResult(
            current=AppVersion.parse("1.0.0"),
            release=ReleaseInfo(
                version=target, version_name=str(target), release_note=note
            ),
            branch=branch,
        ),
        notice=notice,
        filename="pkg.tar.gz",
        filesize=1024,
    )


@pytest.fixture
def dialog(qapp, tmp_path):
    manager = SettingsManager(tmp_path / "settings.json")
    manager.save()
    dlg = UpdateDialog(manager.settings)
    yield dlg, manager
    dlg.close()


def test_form_has_all_controls_from_requirement(dialog):
    """需求 §11 的页面元素一个都不能少。"""
    dlg, _ = dialog
    assert dlg.branch_combo.count() == 3
    assert [dlg.branch_combo.itemData(i) for i in range(3)] == ["stable", "beta", "alpha"]
    assert [dlg.channel_combo.itemData(i) for i in range(3)] == [
        "r2", "github", "mirrorchyan",
    ]
    assert dlg.channel_combo.currentData() == "r2"          # 需求 §12 默认渠道
    assert dlg.branch_combo.currentData() == "stable"       # 需求 §12 默认分支
    assert dlg.cdk_edit.isEnabled()
    assert dlg.proxy_edit.text() == ""
    assert dlg.speed_combo.currentData() == 0               # 不限速
    assert dlg.proxy_test_btn.text() == "测试代理"


def test_action_buttons_sit_left_of_cancel(dialog):
    """需求 §11.7：三个动作按钮紧挨着排在最左，「取消」在最右。

    不用 QDialogButtonBox 就是为了这个 —— 它会按平台规范重排。
    2026-09-24 起：主按钮是**语义恒定**的「保存并检查更新」，右边紧挨着常驻置灰的
    「下载更新」（按状态在下载/安装之间切换）与「清理升级缓存」；「取消」不跟它们
    挤在一起，单独留在最右。
    """
    dlg, _ = dialog
    assert dlg.check_btn.text() == CHECK_BTN_TEXT == "保存并检查更新"
    assert dlg.cancel_btn.text() == "取消"
    row = dlg.action_row
    order = [
        row.itemAt(i).widget() for i in range(row.count())
        if row.itemAt(i).widget() is not None
    ]
    assert order == [dlg.check_btn, dlg.download_btn, dlg.cache_btn, dlg.cancel_btn], \
        "动作按钮必须紧挨在最左，取消在最右"
    assert row.indexOf(dlg.cancel_btn) == row.count() - 1
    # 动作按钮与「取消」之间必须有 stretch（否则会被拉成等宽或贴在一起）
    spacer = [i for i in range(row.count()) if row.itemAt(i).spacerItem() is not None]
    assert spacer == [3], f"stretch 必须在第三个动作按钮之后，实际 {spacer}"
    # 两个按钮都常驻占位（不是 show/hide）：避免状态切换时按钮左右位置抖动。
    # 还没 show() 的窗口里 isVisible() 恒为 False，所以看"有没有被显式藏起来"
    assert not dlg.download_btn.isHidden(), "下载按钮必须常驻占位"
    assert not dlg.cache_btn.isHidden(), "清理按钮必须常驻占位"
    assert dlg.download_btn.text() == DOWNLOAD_BTN_TEXT
    assert not dlg.download_btn.isEnabled(), "还没有检查结果时应当置灰"
    assert dlg.cache_btn.text() == CACHE_BTN_TEXT
    assert dlg.cache_btn.isEnabled(), "清理缓存随时可用（没有结果时也能清）"


def test_action_buttons_have_gaps_between_them(dialog):
    """三个动作按钮之间必须有间距 —— 2026-10-20 重排时踩过：

    ``root.setSpacing(0)``（为了给分割线上下精确的 16）会把 0 传给用
    ``addLayout()`` 加进去的子布局，结果三个按钮严丝合缝地粘在一起（gap=0），
    比原型里明显"挤成一块"。现在按钮行自己显式 ``setSpacing(BUTTON_GAP)``。
    """
    dlg, _ = dialog
    _laid_out(dlg)
    row = dlg.action_row
    assert row.spacing() >= 8, f"按钮行间距 {row.spacing()} 太小"

    boxes = [_box(dlg, b) for b in (dlg.check_btn, dlg.download_btn, dlg.cache_btn)]
    gaps = [right[0] - left[1] for left, right in zip(boxes, boxes[1:])]
    assert gaps == [row.spacing()] * 2, f"按钮间隙应等于行间距，实际 {gaps}"
    assert all(gap >= 8 for gap in gaps), "三个动作按钮不许粘在一起"
    # 「取消」被 stretch 推到最右，与动作按钮之间是一大片空白
    assert _box(dlg, dlg.cancel_btn)[0] - boxes[-1][1] > 200


def test_progress_is_disabled_initially(dialog):
    dlg, _ = dialog
    _laid_out(dlg)
    assert dlg.progress.isVisible() and not dlg.progress.isEnabled()
    assert not dlg.detail_label.isVisible()


def test_speed_limit_labels(dialog):
    dlg, _ = dialog
    labels = [dlg.speed_combo.itemText(i) for i in range(dlg.speed_combo.count())]
    assert labels == ["不限速", "10 M", "20 M", "30 M", "40 M", "50 M"]


def test_cancel_does_not_commit_changes(dialog):
    """需求 §13：点「取消」不保存本次未执行检查的修改。"""
    dlg, manager = dialog
    dlg.branch_combo.setCurrentIndex(dlg.branch_combo.findData("beta"))
    dlg.proxy_edit.setText("http://127.0.0.1:7890")
    saved_before = UpdateSettings.from_dict(manager.settings.update.to_dict())

    dlg.cancel_btn.click()

    assert manager.settings.update == saved_before, "取消不该写回设置"
    assert manager.settings.update.branch == "stable"


def test_commit_applies_draft_and_signals(dialog):
    """点「检查更新」才提交（需求 §13），并发信号让主窗口落盘。"""
    dlg, manager = dialog
    dlg.branch_combo.setCurrentIndex(dlg.branch_combo.findData("beta"))
    dlg.channel_combo.setCurrentIndex(dlg.channel_combo.findData("github"))
    dlg.proxy_edit.setText("socks5://127.0.0.1:1080")
    dlg.speed_combo.setCurrentIndex(dlg.speed_combo.findData(20))

    emitted: list[int] = []
    dlg.settings_committed.connect(lambda: emitted.append(1))
    dlg.check_btn.click()

    assert emitted == [1]
    assert manager.settings.update.branch == "beta"
    assert manager.settings.update.channel == "github"
    assert manager.settings.update.proxy == "socks5://127.0.0.1:1080"
    assert manager.settings.update.speed_limit == 20


def test_commit_does_not_touch_poprako_settings(dialog):
    """更新与监制同步的代理**互不影响**：提交 update 段不得动 poprako 段。

    两者各自住在 settings.json 的顶层键里（``update`` / ``poprako``），
    提交只替换自己那一段；这条用例防止以后有人图省事整份 Settings 重建。
    """
    dlg, manager = dialog
    manager.settings.poprako.proxy = "http://127.0.0.1:7897"
    dlg.proxy_edit.setText("http://127.0.0.1:7890")

    dlg.check_btn.click()

    assert manager.settings.update.proxy == "http://127.0.0.1:7890"
    assert manager.settings.poprako.proxy == "http://127.0.0.1:7897"


def test_failed_settings_commit_blocks_actions_and_keeps_draft(
    qapp, tmp_path, fake_workers, monkeypatch,
):
    from PySide6.QtWidgets import QMessageBox
    from mangaproof.ui.main_window import MainWindow

    manager = SettingsManager(tmp_path / "settings.json")
    win = MainWindow(manager)
    notices = []
    commits = []
    completed = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: notices.append(args))

    def edit(dialog):
        dialog.settings_committed.connect(lambda: commits.append(1))
        dialog.proxy_edit.setText("http://example.test")
        with monkeypatch.context() as m:
            m.setattr(manager, "save", lambda *args: False)
            dialog.check_btn.click()
        assert not commits and not fake_workers["check"]
        assert dialog.proxy_edit.text() == "http://example.test" and dialog.check_btn.isEnabled()
        assert not manager.settings.update.proxy
        dialog.check_btn.click()
        fake_workers["check"][0].succeeded.emit(_available_update())
        assert commits == [1]
        dialog.proxy_edit.setText("http://edited.test")
        with monkeypatch.context() as m:
            m.setattr(manager, "save", lambda *args: False)
            dialog.download_btn.click()
        assert commits == [1] and not fake_workers["download"]
        assert manager.settings.update.proxy == "http://example.test"
        assert SettingsManager(manager.path).settings.update.proxy == "http://example.test"
        assert dialog.proxy_edit.text() == "http://edited.test" and dialog.download_btn.isEnabled()
        completed.append(True)
        dialog.reject()
        return dialog.result()

    try:
        monkeypatch.setattr(UpdateDialog, "exec", edit)
        about = next(a.menu() for a in win.menuBar().actions() if a.text() == "关于")
        next(a for a in about.actions() if a.text() == "检查更新…").trigger()
        assert len(notices) == 2 and completed
    finally:
        assert win.close()


def test_failed_update_save_restores_credential_values(qapp, monkeypatch, fake_workers):
    from mangaproof.config.settings import Settings
    from mangaproof.update import cdk_store
    from mangaproof.utils import credential_store
    from tests.credential_backend import MemoryKeyring

    ring = MemoryKeyring()
    ring.store[cdk_store.KEYRING_SERVICE, cdk_store.KEYRING_USERNAME] = "old-cdk"
    monkeypatch.setattr(credential_store, "desktop_keyring", lambda: ring)
    settings = Settings()
    dialog = UpdateDialog(settings, commit_settings=lambda candidate: False)
    try:
        dialog.cdk_edit.clear()
        dialog.token_edit.setText("new-github-token")
        dialog.check_btn.click()
        assert not fake_workers["check"]
        assert cdk_store.load_cdk(settings.update) == "old-cdk"
        assert cdk_store.load_github_token(settings.update) == ""
        assert not dialog.cdk_edit.text()
        assert dialog.token_edit.text() == "new-github-token"
    finally:
        dialog.close()


@pytest.mark.parametrize("failure", ["open", "commit"])
@pytest.mark.parametrize("edit", ["proxy", "cdk", "token"])
def test_unedited_secrets_survive_temporary_read_failure(
    qapp, tmp_path, monkeypatch, fake_workers, failure, edit,
):
    from mangaproof.update import cdk_store
    from mangaproof.utils import credential_store
    from tests.credential_backend import MemoryKeyring

    manager = SettingsManager(tmp_path / "settings.json")
    assert manager.save()
    ring = MemoryKeyring()
    keys = {"cdk": cdk_store.KEYRING_USERNAME, "token": cdk_store.KEYRING_USERNAME_GITHUB_TOKEN}
    expected = {"cdk": "original-cdk", "token": "original-token"}
    for name, key in keys.items():
        ring.store[cdk_store.KEYRING_SERVICE, key] = expected[name]
    faults = {("get", key) for name, key in keys.items() if name != edit}
    monkeypatch.setattr(credential_store, "desktop_keyring", lambda: ring)
    if failure == "open":
        ring.fail.update(faults)
    dialog = UpdateDialog(manager.settings, commit_settings=manager.save)
    try:
        fields = {"cdk": dialog.cdk_edit, "token": dialog.token_edit}
        for name, field in fields.items():
            assert field.text() == ("" if failure == "open" and name != edit else expected[name])
        ring.calls.clear()
        if failure == "open":
            ring.fail.clear()  # 打开时看不到，提交时已经恢复，不能据此清空。
        else:
            ring.fail.update(faults)
        if edit in fields:
            expected[edit] = f"changed-{edit}"
            fields[edit].setText(expected[edit])
        dialog.proxy_edit.setText("http://proxy.test")
        dialog.check_btn.click()
        assert len(fake_workers["check"]) == 1
        for settings in (manager.settings, SettingsManager(manager.path).settings):
            assert settings.update == UpdateSettings(proxy="http://proxy.test")
        assert all(key == keys.get(edit) for _, _, key in ring.calls)
        assert all(value not in manager.path.read_text(encoding="utf-8") for value in expected.values())
        assert ring.store == {
            (cdk_store.KEYRING_SERVICE, key): expected[name] for name, key in keys.items()
        }
        # 首次提交成功后，即使重试时全部读取失败也不能把刚才的编辑再次写成明文。
        fake_workers["check"][-1].failed.emit(OSError("offline"))
        ring.fail.add("get")
        ring.calls.clear()
        dialog.check_btn.click()
        assert len(fake_workers["check"]) == 2
        assert not ring.calls
        assert SettingsManager(manager.path).settings.update == UpdateSettings(proxy="http://proxy.test")
    finally:
        dialog.close()
    ring.fail.clear()
    reopened = UpdateDialog(SettingsManager(manager.path).settings)
    try:
        assert (reopened.cdk_edit.text(), reopened.token_edit.text()) == (
            expected["cdk"], expected["token"],
        )
    finally:
        reopened.close()


@pytest.mark.parametrize("clear", [False, True])
def test_failed_persist_keeps_explicit_edits_for_retry_and_preserves_other_source(
    qapp, tmp_path, monkeypatch, fake_workers, clear,
):
    from mangaproof.update import cdk_store
    from mangaproof.utils import credential_store
    from tests.credential_backend import MemoryKeyring

    manager = SettingsManager(tmp_path / "settings.json")
    manager.settings.update = UpdateSettings(github_token="file-token", github_token_from_settings=True)
    assert manager.save()
    before = manager.path.read_bytes()
    ring = MemoryKeyring()
    token = (cdk_store.KEYRING_SERVICE, cdk_store.KEYRING_USERNAME_GITHUB_TOKEN)
    cdk = (cdk_store.KEYRING_SERVICE, cdk_store.KEYRING_USERNAME)
    ring.store.update({token: "obsolete", cdk: "original"})
    monkeypatch.setattr(credential_store, "desktop_keyring", lambda: ring)
    ring.fail.add(("get", cdk_store.KEYRING_USERNAME))
    attempts = []

    def persist(candidate):
        attempts.append(True)
        return len(attempts) > 1 and manager.save(candidate)

    dialog = UpdateDialog(manager.settings, commit_settings=persist)
    try:
        assert not dialog.cdk_edit.text() and dialog.token_edit.text() == "file-token"
        ring.fail.clear()
        # 主动输入再清空与保持初始空白不同，即使最终字符串相同也要提交。
        QTest.keyClicks(dialog.cdk_edit, "changed")
        if clear:
            dialog.cdk_edit.selectAll()
            QTest.keyClick(dialog.cdk_edit, Qt.Key.Key_Backspace)
        dialog.check_btn.click()
        assert not fake_workers["check"] and manager.path.read_bytes() == before
        assert ring.store == {token: "obsolete", cdk: "original"}
        dialog.check_btn.click()
        assert len(fake_workers["check"]) == 1
        assert ring.store == ({token: "obsolete"} if clear else {token: "obsolete", cdk: "changed"})
        saved = SettingsManager(manager.path).settings.update
        assert saved.github_token == "file-token" and saved.github_token_from_settings
        assert cdk_store.load_cdk(saved) == ("" if clear else "changed")
    finally:
        dialog.close()


@pytest.mark.parametrize("cdk, token", [("new-cdk", ""), ("", "new-token")])
def test_failed_commit_with_silent_keyring_never_removes_either_original(
    qapp, tmp_path, monkeypatch, fake_workers, cdk, token,
):
    from mangaproof.update import cdk_store
    from mangaproof.utils import credential_store
    from tests.credential_backend import MemoryKeyring

    manager = SettingsManager(tmp_path / "settings.json")
    assert manager.save()
    ring = MemoryKeyring()
    old = {
        (cdk_store.KEYRING_SERVICE, cdk_store.KEYRING_USERNAME): "old-cdk",
        (cdk_store.KEYRING_SERVICE, cdk_store.KEYRING_USERNAME_GITHUB_TOKEN): "old-token",
    }
    ring.store.update(old)
    ring.ignore.add("set")
    monkeypatch.setattr(credential_store, "desktop_keyring", lambda: ring)
    during_commit = []

    def deny_save(candidate):
        during_commit.append(ring.store.copy())
        return False

    dialog = UpdateDialog(manager.settings, commit_settings=deny_save)
    try:
        dialog.cdk_edit.setText(cdk)
        dialog.token_edit.setText(token)
        dialog.check_btn.click()
        assert not fake_workers["check"]
        assert during_commit == [old]
        assert ring.store == old
        assert (dialog.cdk_edit.text(), dialog.token_edit.text()) == (cdk, token)
    finally:
        dialog.close()
    reopened = UpdateDialog(SettingsManager(manager.path).settings)
    try:
        assert (reopened.cdk_edit.text(), reopened.token_edit.text()) == ("old-cdk", "old-token")
    finally:
        reopened.close()


@pytest.mark.parametrize("cdk, token", [("new-cdk", ""), ("", "new-token")])
@pytest.mark.parametrize("failure", ["raise", "ignore"])
def test_committed_fallback_and_clear_survive_keyring_refusing_deletion(
    qapp, tmp_path, monkeypatch, fake_workers, caplog, cdk, token, failure,
):
    from mangaproof.update import cdk_store
    from mangaproof.utils import credential_store
    from tests.credential_backend import MemoryKeyring

    manager = SettingsManager(tmp_path / "settings.json")
    ring = MemoryKeyring()
    ring.store[cdk_store.KEYRING_SERVICE, cdk_store.KEYRING_USERNAME] = "old-cdk"
    ring.store[cdk_store.KEYRING_SERVICE, cdk_store.KEYRING_USERNAME_GITHUB_TOKEN] = "old-token"
    monkeypatch.setattr(credential_store, "desktop_keyring", lambda: ring)
    dialog = UpdateDialog(manager.settings, commit_settings=manager.save)
    try:
        # 打开时探测成功，实际保存时系统凭据库变为只读。
        (ring.fail if failure == "raise" else ring.ignore).update({"set", "delete"})
        dialog.cdk_edit.setText(cdk)
        dialog.token_edit.setText(token)
        dialog.check_btn.click()
        assert fake_workers["check"]
        assert len(ring.store) == 2
        for settings in (manager.settings, SettingsManager(manager.path).settings):
            assert cdk_store.load_cdk(settings.update) == cdk
            assert cdk_store.load_github_token(settings.update) == token
        assert "清除" in dialog.hint_label.text() and "明文" in dialog.hint_label.text()
        for secret in ("old-cdk", "old-token", "new-cdk", "new-token", "secret-backend-error"):
            assert secret not in caplog.text + dialog.hint_label.text()
    finally:
        dialog.close()
    ring.fail.clear()
    ring.ignore.clear()
    reopened = UpdateDialog(SettingsManager(manager.path).settings)
    try:
        assert (reopened.cdk_edit.text(), reopened.token_edit.text()) == (cdk, token)
    finally:
        reopened.close()


def test_no_update_text_matches_requirement(qapp, tmp_path, fake_workers):
    """需求 §32 的"无更新"文案。"""
    from mangaproof.ui.update_worker import CheckOutcome
    from mangaproof.update.models import CheckResult, ReleaseInfo
    from mangaproof.update.version import AppVersion

    manager = SettingsManager(tmp_path / "settings.json")
    manager.save()
    dlg = UpdateDialog(manager.settings)
    try:
        current = AppVersion.parse("1.1.0.alpha")
        result = CheckResult(
            current=current,
            release=ReleaseInfo(
                version=AppVersion.parse("v1.0.0"), version_name="v1.0.0"
            ),
            branch="stable",
        )
        dlg.check_btn.click()
        fake_workers["check"][-1].succeeded.emit(CheckOutcome(kind="ok", result=result))
        text = dlg.status_label.text()
        assert "当前已经是最新版本" in text
        assert "当前版本：v1.1.0.alpha" in text
        assert "更新分支：stable" in text
        assert dlg.check_btn.text() == CHECK_BTN_TEXT, "主按钮文案永远不变"
        assert not dlg.download_btn.isEnabled(), "没有更新可下载"
    finally:
        dlg.close()


def test_update_available_text_matches_requirement(qapp, tmp_path, fake_workers):
    """需求 §33 的"有更新"文案（含文件与大小）。"""
    from mangaproof.ui.update_worker import CheckOutcome
    from mangaproof.update.models import CheckResult, ReleaseInfo
    from mangaproof.update.version import AppVersion

    manager = SettingsManager(tmp_path / "settings.json")
    manager.save()
    dlg = UpdateDialog(manager.settings)
    try:
        result = CheckResult(
            current=AppVersion.parse("1.0.0"),
            release=ReleaseInfo(
                version=AppVersion.parse("v1.1.0"), version_name="v1.1.0",
                release_note="新增更新功能",
            ),
            branch="stable",
        )
        # 走真实入口：_start_check 会记下"本轮用的分支/渠道"，右侧按钮据此判断
        # 结果是否还有效（worker 已由 fake_workers 换成假的）
        dlg.check_btn.click()
        fake_workers["check"][-1].succeeded.emit(
            CheckOutcome(
                kind="ok", result=result,
                filename="MangaProof-1.1.0-linux-x64.tar.gz",
                filesize=99862975,
            )
        )
        text = dlg.status_label.text()
        assert "发现新版本" in text
        assert "当前版本：v1.0.0" in text
        assert "最新版本：v1.1.0" in text
        assert "MangaProof-1.1.0-linux-x64.tar.gz" in text
        assert "95.2 MB" in text
        assert "新增更新功能" in text
        # 不自动下载，等用户点右侧的「下载更新」；主按钮不参与变身
        assert dlg.check_btn.text() == CHECK_BTN_TEXT
        assert dlg.download_btn.text() == DOWNLOAD_BTN_TEXT
        assert dlg.download_btn.isEnabled()
    finally:
        dlg.close()


def test_download_progress_uses_indeterminate_without_total(dialog, fake_workers):
    """需求 §34：无 Content-Length 时用不确定进度条。"""
    dlg, _ = dialog
    _check(dlg, fake_workers)
    worker = _start_download(dlg, fake_workers)
    worker.progress.emit(1024 * 1024, None, 2048.0, "正在下载")
    assert dlg.progress.minimum() == 0 and dlg.progress.maximum() == 0
    assert "1.0 MB" in dlg.detail_label.text()


def test_channel_labels_cover_all_values():
    from mangaproof.config.settings import UPDATE_CHANNELS

    assert set(CHANNEL_LABELS) == set(UPDATE_CHANNELS)


# -- 两个固定动作按钮：保存时机 / 失效规则 / 安装（2026-09-24 改版的核心）--------


def test_check_button_text_never_changes(dialog, fake_workers, tmp_path):
    """左侧按钮永远叫「保存并检查更新」：它不再变身成下载/安装。

    旧版三个动作挤在同一个按钮上（检查 → 立即更新 → 立即安装并重启），
    而"保存"只挂在第一支上——检查完之后改的设置恰好落在缝里。
    """
    dlg, _ = dialog
    package = tmp_path / "pkg.tar.gz"
    package.write_bytes(b"fake package bytes")

    labels = [dlg.check_btn.text()]
    dlg.check_btn.click()                     # checking
    labels.append(dlg.check_btn.text())
    fake_workers["check"][-1].succeeded.emit(_available_update())
    labels.append(dlg.check_btn.text())
    _start_download(dlg, fake_workers).downloaded(package)                # done
    labels.append(dlg.check_btn.text())

    assert labels == [CHECK_BTN_TEXT] * 4, labels
    assert dlg.check_btn.isEnabled(), "非忙时左键必须可用（随时能重新检查）"


def test_busy_states_disable_both_action_buttons(dialog, fake_workers):
    """检查/下载进行中两个动作按钮都不可点（取消仍可用）。"""
    dlg, _ = dialog

    def _busy_buttons():
        return [dlg.check_btn.isEnabled(), dlg.download_btn.isEnabled(),
                dlg.cache_btn.isEnabled()]

    dlg.check_btn.click()
    assert "正在检查更新" in dlg.output_text()
    assert _busy_buttons() == [False, False, False]
    assert dlg.cancel_btn.isEnabled()

    fake_workers["check"][-1].succeeded.emit(_available_update())
    dlg.download_btn.click()
    assert "正在准备下载" in dlg.output_text()
    assert _busy_buttons() == [False, False, False]
    assert dlg.cancel_btn.isEnabled()


def test_download_picks_up_and_persists_settings_edited_after_check(dialog, fake_workers):
    """检查完之后改的代理/限速/CDK：下载要用新值，并且必须落盘。

    这就是本次改版要修的主症状——旧版只把"保存"挂在检查上，且下载线程读的是
    检查时刻的 draft，于是检查后改的代理/限速既不下发也不保存，分支/渠道更是
    被静默忽略。
    """
    dlg, manager = dialog
    _check(dlg, fake_workers)

    dlg.proxy_edit.setText("socks5://127.0.0.1:1080")
    dlg.speed_combo.setCurrentIndex(dlg.speed_combo.findData(30))
    dlg.cdk_edit.setText("NEW-CDK")

    dlg.download_btn.click()

    assert len(fake_workers["download"]) == 1, "必须真的发起下载"
    kwargs = fake_workers["download"][0].kwargs
    assert kwargs["proxy"] == "socks5://127.0.0.1:1080"
    assert kwargs["speed_limit_mbps"] == 30
    assert kwargs["cdk"] == "NEW-CDK"
    assert kwargs["branch"] == "stable" and kwargs["source"] == "r2"

    # 同一份配置必须已经写进 settings（主窗口的 settings_committed → _save_settings）
    assert manager.settings.update.proxy == "socks5://127.0.0.1:1080"
    assert manager.settings.update.speed_limit == 30
    assert manager.settings.update.cdk == "NEW-CDK"      # 测试环境没有 keyring


def test_check_failure_and_unsupported_allow_rechecking(dialog, fake_workers):
    from mangaproof.ui.update_worker import CheckOutcome

    dlg, _ = dialog
    _check(dlg, fake_workers)
    dlg.check_btn.click()
    fake_workers["check"][-1].failed.emit(OSError("无法连接"))
    assert "无法连接" in dlg.output_text()
    assert dlg.check_btn.isEnabled() and not dlg.download_btn.isEnabled()
    assert dlg.branch_combo.isEnabled() and not dlg.progress.isEnabled()

    dlg.check_btn.click()
    fake_workers["check"][-1].succeeded.emit(
        CheckOutcome(kind="unsupported", message="架构不支持")
    )
    assert "架构不支持" in dlg.output_text()
    assert dlg.check_btn.isEnabled() and not dlg.download_btn.isEnabled()
    _check(dlg, fake_workers)
    assert dlg.download_btn.isEnabled()


@pytest.mark.parametrize("cancelled", [False, True])
def test_failed_or_cancelled_download_can_retry(dialog, fake_workers, cancelled):
    from mangaproof.update.downloader import DownloadCancelled

    dlg, _ = dialog
    _check(dlg, fake_workers)
    first = _start_download(dlg, fake_workers)
    first.failed.emit(DownloadCancelled() if cancelled else OSError("连接中断"))
    assert ("已取消下载" if cancelled else "连接中断") in dlg.output_text()
    assert dlg.download_btn.isEnabled() and dlg.branch_combo.isEnabled()
    assert not dlg.progress.isEnabled() and dlg.take_package() is None
    dlg.proxy_edit.setText("http://retry.test")
    second = _start_download(dlg, fake_workers)
    assert len(fake_workers["check"]) == 1
    assert second.kwargs["release"] == first.kwargs["release"]
    assert second.kwargs["proxy"] == "http://retry.test"


def test_package_lost_before_hash_is_retryable(dialog, fake_workers, tmp_path):
    """校验完成后若本地包已消失，不能留下可安装的路径或卡在下载中。"""
    dlg, _ = dialog
    _check(dlg, fake_workers)
    _start_download(dlg, fake_workers).failed.emit(FileNotFoundError("gone.zip"))
    assert dlg.take_package() is None and not dlg.take_package_sha256()
    assert "gone.zip" in dlg.output_text()
    assert dlg.download_btn.text() == DOWNLOAD_BTN_TEXT
    assert dlg.download_btn.isEnabled() and dlg.check_btn.isEnabled()
    _start_download(dlg, fake_workers)


def test_cannot_create_download_directory_is_retryable(dialog, fake_workers, monkeypatch):
    from mangaproof.update import platform_dirs

    def denied():
        raise PermissionError("目录不可写")

    dlg, _ = dialog
    _check(dlg, fake_workers)
    with monkeypatch.context() as patch:
        patch.setattr(platform_dirs, "update_package_dir", denied)
        dlg.download_btn.click()
    assert not fake_workers["download"]
    assert "目录不可写" in dlg.output_text()
    assert dlg.download_btn.isEnabled() and dlg.check_btn.isEnabled()
    _start_download(dlg, fake_workers)


def test_download_directory_error_survives_late_proxy_result(dialog, fake_workers, monkeypatch):
    from mangaproof.update import platform_dirs

    def denied():
        raise PermissionError("目录不可写")

    dlg, _ = dialog
    _check(dlg, fake_workers)
    dlg.proxy_test_btn.click()
    proxy, = fake_workers["proxy"]
    proxy.running = True
    with monkeypatch.context() as patch:
        patch.setattr(platform_dirs, "update_package_dir", denied)
        dlg.download_btn.click()
    proxy.finished_with.emit(True, "代理可用")
    proxy.finish()
    assert "目录不可写" in dlg.output_text() and "代理可用" not in dlg.output_text()
    assert proxy.cancelled and dlg.proxy_test_btn.isEnabled()
    assert dlg.proxy_test_btn.text() == "测试代理"
    _start_download(dlg, fake_workers)


def test_install_waits_for_proxy_and_retries_without_downloading(dialog, fake_workers, tmp_path):
    dlg, _ = dialog
    _laid_out(dlg)
    _check(dlg, fake_workers)
    dlg.proxy_test_btn.click()
    proxy, = fake_workers["proxy"]
    proxy.running = True
    path = tmp_path / "new.zip"
    path.write_bytes(b"new")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    _start_download(dlg, fake_workers).downloaded(path)
    requests = []
    dlg.install_requested.connect(requests.append)
    try:
        dlg.download_btn.click()
        assert not requests and dlg.isVisible()
        assert proxy.cancelled and len(proxy.waited) == 1 and 0 < proxy.waited[0] <= 250
        assert dlg.take_package() == path and dlg.take_package_sha256() == digest
        assert dlg.download_btn.isEnabled() and dlg.download_btn.text() == INSTALL_BTN_TEXT
        assert "重试" in dlg.output_text()
    finally:
        proxy.finish()
    dlg.download_btn.click()
    assert requests == [(path, digest)] and not dlg.isVisible()
    assert len(fake_workers["download"]) == 1


def test_changing_branch_or_channel_invalidates_result(dialog, fake_workers):
    """检查后改分支/渠道 → 右侧按钮置灰 + 提示重查；改回原值自动恢复。"""
    dlg, _ = dialog
    _laid_out(dlg)          # 断言 isVisible() 需要真正 show 过
    _check(dlg, fake_workers, branch="stable", channel="r2")
    assert dlg.download_btn.isEnabled()

    dlg.branch_combo.setCurrentIndex(dlg.branch_combo.findData("beta"))
    assert not dlg.download_btn.isEnabled(), "分支变了就不该还能下载"
    assert dlg.detail_label.isVisible()
    assert dlg.detail_label.text() == STALE_SELECTION_HINT
    assert "发现新版本" in dlg.output_text(), "状态正文不许被提示顶掉"

    dlg.branch_combo.setCurrentIndex(dlg.branch_combo.findData("stable"))
    assert dlg.download_btn.isEnabled(), "改回原值应恢复"
    assert not dlg.detail_label.isVisible()

    dlg.channel_combo.setCurrentIndex(dlg.channel_combo.findData("github"))
    assert not dlg.download_btn.isEnabled()
    assert dlg.detail_label.text() == STALE_SELECTION_HINT

    # 直接发信号，验证绕过灰按钮也不能发请求。
    dlg.download_btn.clicked.emit()
    assert fake_workers["download"] == []


def test_mirrorchyan_without_cdk_shows_friendly_hint(dialog, fake_workers):
    """MirrorChyan 渠道缺 CDK：给可读提示，不发请求、不落盘（需求 §11.8/§18）。"""
    dlg, manager = dialog
    _laid_out(dlg)
    _check(dlg, fake_workers, channel="mirrorchyan")
    dlg.proxy_edit.setText("http://127.0.0.1:7890")      # 故意留一处未保存的修改

    dlg.download_btn.click()

    assert fake_workers["download"] == [], "CDK 为空时不得发起下载请求"
    assert dlg.detail_label.text() == MIRRORCHYAN_NEEDS_CDK
    assert "CDK 为空：不得发起" not in dlg.output_text(), "不许把内部措辞丢给用户"
    assert "发现新版本" in dlg.status_label.text()
    assert manager.settings.update.proxy == "", "被拒绝的动作不该有副作用"

    dlg.cdk_edit.setText("REAL-CDK")
    dlg.download_btn.click()
    assert len(fake_workers["download"]) == 1
    assert fake_workers["download"][0].kwargs["cdk"] == "REAL-CDK"


def test_download_button_switches_to_install_and_requests_install(
    dialog, fake_workers, tmp_path
):
    """下载完成 → 右侧按钮变「安装更新」，点它才发安装请求（需求 §46 链路不变）。"""
    dlg, _ = dialog
    _check(dlg, fake_workers)
    package = tmp_path / "MangaProof-1.1.8.alpha-linux-x64.tar.gz"
    package.write_bytes(b"fake package bytes")

    _start_download(dlg, fake_workers).downloaded(package)
    assert dlg.download_btn.text() == INSTALL_BTN_TEXT
    assert dlg.download_btn.isEnabled()
    assert dlg.cancel_btn.text() == "稍后"

    seen: list[object] = []
    dlg.install_requested.connect(seen.append)
    dlg.download_btn.click()
    assert seen and Path(str(seen[0][0])) == package


def test_recheck_clears_previous_package_and_install_state(dialog, fake_workers, tmp_path):
    """再点「保存并检查更新」必须清掉上一轮的包：否则可能误装旧版本。"""
    dlg, _ = dialog
    _check(dlg, fake_workers)
    package = tmp_path / "MangaProof-1.1.8.alpha-linux-x64.tar.gz"
    package.write_bytes(b"fake package bytes")
    _start_download(dlg, fake_workers).downloaded(package)
    assert dlg.take_package() == package

    dlg.check_btn.click()                     # 重新检查

    assert dlg.take_package() is None, "上一轮的包必须作废"
    assert dlg.take_package_sha256() == ""
    assert dlg.download_btn.text() == DOWNLOAD_BTN_TEXT
    assert not dlg.download_btn.isEnabled()

    # 这一轮没查到更新 → 依然是"没有可下载/可安装的东西"
    fake_workers["check"][-1].succeeded.emit(_available_update(has_update=False))
    assert not dlg.download_btn.isEnabled()
    assert dlg.download_btn.text() == DOWNLOAD_BTN_TEXT


def test_download_button_geometry_is_stable(dialog, cache_prompt, fake_workers, tmp_path):
    """动作按钮的常驻占位：文案/可用性变化都不许挪动按钮位置或撑大窗口。"""
    from PySide6.QtWidgets import QApplication

    dlg, _ = dialog
    _laid_out(dlg)

    def geometry():
        return (
            _box(dlg, dlg.check_btn)[0],
            _box(dlg, dlg.download_btn),
            _box(dlg, dlg.cache_btn),
            _box(dlg, dlg.cancel_btn)[1],
            dlg.width(),
        )

    before = geometry()

    _check(dlg, fake_workers)
    QApplication.processEvents()
    assert geometry() == before

    package = tmp_path / "pkg.tar.gz"
    package.write_bytes(b"fake package bytes")
    _start_download(dlg, fake_workers).downloaded(package)
    QApplication.processEvents()
    assert geometry() == before

    cache_prompt.confirm = True
    dlg.cache_btn.click()                      # 进入清理态
    QApplication.processEvents()
    assert geometry() == before


# -- GitHub Token（2026-10-20 追加） ------------------------------------------

def _form_labels(dlg) -> list[str]:
    """按行序取出表单的标签文本（用于钉住新行的位置）。"""
    from PySide6.QtWidgets import QFormLayout

    form = _form_layout(dlg)
    labels: list[str] = []
    for row in range(form.rowCount()):
        item = form.itemAt(row, QFormLayout.ItemRole.LabelRole)
        widget = item.widget() if item is not None else None
        labels.append(widget.text() if widget is not None else "")
    return labels


def test_github_token_row_sits_between_cdk_and_proxy(dialog):
    """位置固定：两项凭据挨着，先 CDK 后 Token，再是代理/限速。"""
    dlg, _ = dialog
    assert _form_labels(dlg) == [
        "更新分支", "更新渠道", "MirrorChyan CDK", "GitHub Token", "代理", "下载限速",
    ]


def test_github_token_row_is_password_and_aligned(dialog):
    """与 CDK 同一形态：Password 回显（防肩窥）、左边界与其他输入行齐平。"""
    from PySide6.QtWidgets import QLineEdit

    dlg, _ = dialog
    _laid_out(dlg)

    assert isinstance(dlg.token_edit, QLineEdit)
    assert dlg.token_edit.echoMode() == QLineEdit.EchoMode.Password
    assert dlg.token_edit.text() == ""
    assert dlg.token_edit.placeholderText() == GITHUB_TOKEN_PLACEHOLDER

    token_left, token_right = _box(dlg, dlg.token_edit)
    cdk_left, cdk_right = _box(dlg, dlg.cdk_edit)
    proxy_left, _ = _box(dlg, dlg.proxy_edit)
    assert token_left == cdk_left == proxy_left, "新行左边界要与其他行一致"
    assert token_right == cdk_right, "新行右边界也要与其他行一致"


def test_github_token_is_saved_and_used_by_both_workers(dialog, fake_workers):
    """检查阶段的大小探测与下载阶段都要拿到 token，并且必须已落盘。"""
    dlg, manager = dialog
    _check(dlg, fake_workers, channel="github")
    assert fake_workers["check"][0].kwargs["github_token"] == ""

    dlg.token_edit.setText("  ghp_new  ")
    dlg.download_btn.click()

    assert len(fake_workers["download"]) == 1
    assert fake_workers["download"][0].kwargs["github_token"] == "ghp_new", \
        "必须读控件而不是 draft（keyring 写成功时 draft 会被清空）"
    # 测试环境没有 keyring → 明文落进 settings
    assert manager.settings.update.github_token == "ghp_new"

    # 下载失败后可以直接重新检查，已提交的令牌仍有效。
    fake_workers["download"][-1].failed.emit(OSError("下载中断"))
    dlg.check_btn.click()
    assert fake_workers["check"][-1].kwargs["github_token"] == "ghp_new"


def test_clearing_github_token_wipes_saved_value(dialog, fake_workers):
    """界面里清空后保存 = settings 里的明文也要清掉（keyring 由凭据层负责）。"""
    dlg, manager = dialog
    dlg.token_edit.setText("ghp_secret")
    dlg.check_btn.click()
    assert manager.settings.update.github_token == "ghp_secret"

    fake_workers["check"][-1].succeeded.emit(_available_update())
    dlg.token_edit.clear()
    dlg.check_btn.click()
    assert manager.settings.update.github_token == ""


def test_editing_token_does_not_invalidate_result(dialog, fake_workers):
    """置灰策略保持现状：改 Token 不置灰、不提示重查（与 CDK 完全一致）。

    这条守的是需求方决定：只有**分支/渠道**改动才让检查结果失效。
    即使将来有人误把 token_edit 接到 _sync_actions 上，这里也会红。
    """
    dlg, _ = dialog
    _laid_out(dlg)
    _check(dlg, fake_workers)
    assert dlg.download_btn.isEnabled()

    dlg.token_edit.setText("ghp_typed")

    assert dlg.download_btn.isEnabled(), "改 Token 不该让下载按钮失效"
    assert not dlg.detail_label.isVisible(), "也不该弹「结果已失效」"
    assert dlg.output_text().count(STALE_SELECTION_HINT) == 0


def test_token_field_is_disabled_while_busy(dialog, fake_workers):
    """检查/下载期间表单整体置灰，新控件必须一起（否则能中途改 token）。"""
    dlg, _ = dialog
    dlg.check_btn.click()
    assert not dlg.token_edit.isEnabled()
    fake_workers["check"][-1].succeeded.emit(_available_update())
    assert dlg.token_edit.isEnabled()


def test_notice_label_shows_appends_and_clears(dialog, fake_workers):
    """提示行：多条累加、进 output_text、新动作清空。"""
    from PySide6.QtWidgets import QApplication

    dlg, _ = dialog
    _laid_out(dlg)
    assert not dlg.notice_label.isVisible()

    _check(dlg, fake_workers)
    worker = _start_download(dlg, fake_workers)
    worker.notice.emit("GitHub Token 无效（HTTP 401），已自动改用匿名请求")
    QApplication.processEvents()
    assert dlg.notice_label.isVisible()
    assert "GitHub Token 无效" in dlg.output_text()

    worker.notice.emit("GitHub 未提供 digest，将跳过校验")
    assert dlg.notice_label.text().count("\n") == 1, "多条提示按行累加"
    assert "跳过校验" in dlg.output_text()

    worker.failed.emit(OSError("下载中断"))
    dlg.check_btn.click()
    assert not dlg.notice_label.isVisible()
    assert "GitHub" not in dlg.output_text()


def test_check_outcome_notice_goes_to_notice_label(dialog, fake_workers):
    """检查阶段的大小探测失败/回退原因写到提示行，不顶掉结论正文。"""
    from PySide6.QtWidgets import QApplication

    dlg, _ = dialog
    _laid_out(dlg)
    _check(dlg, fake_workers, notice="GitHub Token 被拒绝（HTTP 403），已自动改用匿名请求")
    QApplication.processEvents()

    assert dlg.notice_label.isVisible()
    assert "Token 被拒绝" in dlg.notice_label.text()
    assert "发现新版本" in dlg.status_label.text()


def test_download_worker_notice_reaches_the_notice_label(dialog, fake_workers):
    """下载线程的 notice 信号确实接到了提示行（而不是被吞掉）。"""
    from PySide6.QtWidgets import QApplication

    dlg, _ = dialog
    _laid_out(dlg)
    _check(dlg, fake_workers, channel="github")
    dlg.download_btn.click()

    worker = fake_workers["download"][0]
    worker.notice.emit("GitHub Token 无效或已过期（HTTP 401），已自动改用匿名请求")
    QApplication.processEvents()

    assert dlg.notice_label.isVisible()
    assert "已自动改用匿名请求" in dlg.notice_label.text()


def test_new_action_clears_notice(dialog, fake_workers):
    dlg, _ = dialog
    _laid_out(dlg)
    _check(dlg, fake_workers, notice="上一轮留下的提示")
    assert dlg.notice_label.isVisible()

    dlg.check_btn.click()
    assert not dlg.notice_label.isVisible()
    assert "上一轮留下的提示" not in dlg.output_text()


def test_hint_mentions_token_and_storage(dialog):
    """提示行必须说清两件事：Token 存哪、留空/申请的后果。"""
    dlg, _ = dialog
    text = dlg.hint_label.text()
    assert "GitHub Token" in text
    assert GITHUB_TOKEN_URL in text
    assert "keyring" in text or "settings.json" in text
    assert dlg.hint_label.openExternalLinks() is True


# -- 清理升级缓存（主程序侧；需求 §36/§37） ------------------------------------


def test_cache_click_asks_for_confirmation_first(dialog, fake_workers, cache_prompt):
    """默认取消清理，保留已有检查结果。"""
    dlg, _ = dialog
    _check(dlg, fake_workers)
    dlg.cache_btn.click()
    assert len(cache_prompt.questions) == 1
    assert cache_prompt.questions[0][1] == "取消"
    assert not fake_workers["cache"]
    assert dlg.cache_btn.isEnabled() and dlg.download_btn.isEnabled()


def test_cache_clear_runs_in_background_and_disables_actions(dialog, cache_prompt, fake_workers):
    """确认后交给后台线程；清理期间三个动作按钮都不可点（取消仍可用）。"""
    dlg, _ = dialog
    cache_prompt.confirm = True

    dlg.cache_btn.click()

    assert len(fake_workers["cache"]) == 1
    assert fake_workers["cache"][-1].started
    assert [dlg.check_btn.isEnabled(), dlg.download_btn.isEnabled(),
            dlg.cache_btn.isEnabled()] == [False, False, False]
    assert dlg.cancel_btn.isEnabled()
    assert "正在清理升级缓存" in dlg.status_label.text()
    # 即使信号已在队列中，清理期间也不能重新保存、开始检查。
    commits = []
    dlg.settings_committed.connect(lambda: commits.append(1))
    dlg.check_btn.clicked.emit()
    assert not commits and not fake_workers["check"]


def test_cache_cleared_report_is_shown_and_result_invalidated(dialog, cache_prompt, fake_workers):
    """清理结束：结果如实展示；有检查结果时必须提示重新检查。"""
    from mangaproof.update.cache import CacheClearReport, CacheDirResult, ACTION_REMOVED

    dlg, _ = dialog
    cache_prompt.confirm = True
    _check(dlg, fake_workers)
    dlg.cache_btn.click()

    report = CacheClearReport([
        CacheDirResult(
            "MangaProof-update-package", Path("/tmp/MangaProof-update-package"),
            ACTION_REMOVED, freed_bytes=2048,
        )
    ])
    fake_workers["cache"][-1].finished_with.emit(report)

    text = dlg.output_text()
    assert "升级缓存已清理" in text and "2.0 KB" in text
    assert CACHE_CLEARED_HINT in text
    dlg.download_btn.clicked.emit()
    assert not fake_workers["download"]
    assert not dlg.download_btn.isEnabled(), "清理后必须重新检查才能下载"
    assert dlg.download_btn.text() == DOWNLOAD_BTN_TEXT
    assert dlg.check_btn.isEnabled(), "左键随时能重新检查"


def test_cache_clear_drops_downloaded_package(dialog, cache_prompt, fake_workers, tmp_path):
    """已下载更新包时清理缓存：包路径与 SHA-256 必须一起丢掉，安装按钮回退。"""
    dlg, _ = dialog
    cache_prompt.confirm = True
    package = tmp_path / "MangaProof-1.1.10.alpha-linux-x64.tar.gz"
    package.write_bytes(b"fake package bytes")
    _check(dlg, fake_workers)
    _start_download(dlg, fake_workers).downloaded(package)
    assert dlg.download_btn.text() == INSTALL_BTN_TEXT
    assert dlg.take_package() == package

    dlg.cache_btn.click()
    from mangaproof.update.cache import CacheClearReport

    fake_workers["cache"][-1].finished_with.emit(CacheClearReport([]))

    assert dlg.take_package() is None, "包已被删，绝不能还留着可安装的路径"
    assert dlg.take_package_sha256() == ""
    assert dlg.download_btn.text() == DOWNLOAD_BTN_TEXT
    assert not dlg.download_btn.isEnabled()
    assert CACHE_CLEARED_HINT in dlg.output_text()
    assert dlg.branch_combo.isEnabled(), "清理后表单要恢复可编辑（可以改配置再检查）"


def test_cache_clear_failure_is_reported_verbatim(dialog, cache_prompt, fake_workers):
    """清理失败（权限/占用）要原样报出来，而不是假装成功。"""
    from mangaproof.update.cache import (
        ACTION_FAILED, ACTION_REMOVED, CacheClearReport, CacheDirResult,
    )

    dlg, _ = dialog
    _check(dlg, fake_workers)
    cache_prompt.confirm = True
    dlg.cache_btn.click()
    report = CacheClearReport([
        CacheDirResult("MangaProof-update-package", Path("/tmp/x"), ACTION_FAILED,
                       detail="Permission denied"),
        CacheDirResult("MangaProof-update-installer", Path("/tmp/y"), ACTION_REMOVED,
                       freed_bytes=0),
    ])

    fake_workers["cache"][-1].finished_with.emit(report)

    text = dlg.output_text()
    assert "删除失败" in text and "Permission denied" in text
    assert not dlg.download_btn.isEnabled()


def test_confirm_prompt_is_the_shared_copy(dialog, fake_workers, cache_prompt):
    from mangaproof.update.cache import confirm_text

    dlg, _ = dialog
    dlg.cache_btn.click()
    assert cache_prompt.questions == [(confirm_text(), "取消")]
    assert "MangaProof-update-package" in cache_prompt.questions[0][0]
    assert not fake_workers["cache"]


# -- 布局回归 ---------------------------------------------------------------


def _form_layout(dialog):
    """取出对话框里的 QFormLayout（表单区）。"""
    from PySide6.QtWidgets import QFormLayout

    for i in range(dialog.layout().count()):
        item = dialog.layout().itemAt(i)
        if isinstance(item, QFormLayout):
            return item
    raise AssertionError("更新页面里找不到表单布局")


def _laid_out(dialog):
    """让对话框真正走一遍布局（不 show 的话各控件几何值都是 0）。"""
    from PySide6.QtWidgets import QApplication

    dialog.show()
    for _ in range(2):
        QApplication.processEvents()
    return dialog


def _box(dialog, widget):
    """控件在对话框坐标系里的 ``(左, 右)``（代理行嵌在复合控件里，必须换算）。"""
    top_left = widget.mapTo(dialog, widget.rect().topLeft())
    return top_left.x(), top_left.x() + widget.width()


def test_combos_ignore_wheel(dialog):
    """下拉框不许被滚轮改值（与设置页同款 NoWheelComboBox）。

    Fusion 风格默认允许滚轮直接改下拉框的值，误滚改掉分支/渠道后很难察觉，
    而且这里改的还是"检查更新用哪个分支"。
    """
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtGui import QWheelEvent

    from mangaproof.ui.widgets import NoWheelComboBox

    dlg, _ = dialog
    for combo in (dlg.branch_combo, dlg.channel_combo, dlg.speed_combo):
        assert isinstance(combo, NoWheelComboBox)
        before = combo.currentIndex()
        event = QWheelEvent(
            QPoint(5, 5), combo.mapToGlobal(QPoint(5, 5)),
            QPoint(0, -120), QPoint(0, -120),
            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase, False,
        )
        combo.wheelEvent(event)
        assert combo.currentIndex() == before, "滚轮不该改变下拉框选中项"


def test_proxy_placeholder_is_shared_with_sync_dialog(dialog):
    """「代理」输入框的空态灰字与「监制数据同步 → 代理」逐字一致（2026-10-20）。

    两处说的是同一件事（留空 = 直连），各写一套说法只会让用户以为支持的范围不同；
    所以共用 ``ui.widgets.PROXY_PLACEHOLDER``，这条用例把"真的接上常量"钉住。
    """
    from mangaproof.ui.widgets import PROXY_PLACEHOLDER

    dlg, _ = dialog
    assert dlg.proxy_edit.placeholderText() == PROXY_PLACEHOLDER
    assert PROXY_PLACEHOLDER == "留空表示不使用代理；支持 http(s):// 与 socks5://"


def test_proxy_row_aligns_with_other_rows(dialog):
    """「代理」行两端与其他输入行严格对齐（曾经左缩 9px、右缩 9px）。

    复合控件（QWidget 包 QHBoxLayout）自带内容边距，且默认按 sizeHint 摆放，
    所以必须清零边距 + Expanding，才能贴齐字段列的两端。
    """
    dlg, _ = dialog
    _laid_out(dlg)

    proxy_left, proxy_right = _box(dlg, dlg.proxy_edit)
    cdk_left, cdk_right = _box(dlg, dlg.cdk_edit)
    btn_left, btn_right = _box(dlg, dlg.proxy_test_btn)
    branch_left, _ = _box(dlg, dlg.branch_combo)

    assert proxy_left == cdk_left, "代理输入框左边界要与 CDK 一致"
    assert proxy_left == branch_left, "代理输入框左边界要与下拉框一致"
    assert btn_right == cdk_right, "测试代理按钮右边界要与其他输入框一致"
    assert proxy_right < btn_left, "输入框与按钮不能重叠"

    form = _form_layout(dlg)
    # 文本统一左对齐（规范 §4）：两行标签左缘必须齐平
    proxy_label = form.labelForField(dlg.proxy_edit.parentWidget())
    cdk_label = form.labelForField(dlg.cdk_edit)
    assert proxy_label is not None and cdk_label is not None
    assert _box(dlg, proxy_label)[0] == _box(dlg, cdk_label)[0]


# -- 版式：对齐 docs/设置页设计规范.md 的简化形态（2026-10-20） ----------------

def _row_widgets(dlg) -> list:
    """按行序取每行的字段控件（与 _form_labels 同序）。"""
    from PySide6.QtWidgets import QFormLayout

    form = _form_layout(dlg)
    return [
        form.itemAt(r, QFormLayout.ItemRole.FieldRole).widget()
        for r in range(form.rowCount())
    ]


def _row_label_widgets(dlg) -> list:
    from PySide6.QtWidgets import QFormLayout

    form = _form_layout(dlg)
    return [
        form.itemAt(r, QFormLayout.ItemRole.LabelRole).widget()
        for r in range(form.rowCount())
    ]


def test_form_spacing_matches_settings_spec(dialog):
    """行距 16、横向 6（简化形态的落地值，见 ReportDialog 的 _ROW_SPACING）。"""
    dlg, _ = dialog
    form = _form_layout(dlg)
    assert form.verticalSpacing() == 16, "行距要按规范取 ROW_SPACING=16"
    assert form.horizontalSpacing() == 6, "简化形态横向保持 6，文字才贴着控件"


def test_labels_are_left_aligned_on_the_gutter(dialog):
    """文本统一左对齐，且起点就是左留白基线（曾经右对齐，左缘参差不齐）。"""
    dlg, _ = dialog
    _laid_out(dlg)
    lefts = {_box(dlg, label)[0] for label in _row_label_widgets(dlg)}
    assert lefts == {16}, f"标签左缘应齐平在 GUTTER=16，实际 {sorted(lefts)}"


def test_field_column_starts_after_the_widest_label(dialog):
    """字段列 = 本页最长标签 + ROW_LABEL_GAP(6)，不写死数值。"""
    dlg, _ = dialog
    _laid_out(dlg)
    labels = _row_label_widgets(dlg)
    widest = max(labels, key=lambda label: label.width())
    widest_left, widest_right = _box(dlg, widest)
    field_left, _ = _box(dlg, dlg.cdk_edit)
    assert widest.text() == "MirrorChyan CDK", "最长标签变了就要重算字段列"
    assert field_left - widest_right == 6, "文本与控件之间固定 6px"
    assert field_left > widest_left


def test_all_controls_share_the_right_baseline(dialog):
    """所有控件右缘压同一条线：窗口宽 − GUTTER。"""
    dlg, _ = dialog
    _laid_out(dlg)
    baseline = dlg.width() - 16
    for widget in _row_widgets(dlg):
        assert _box(dlg, widget)[1] == baseline, f"{widget.__class__.__name__} 右缘没对齐"


def test_divider_is_one_pixel_flat_line(dialog):
    """分割线是 1px 实线（原来是用 Sunken HLine，实测渲染成 3px 凹槽）。"""
    from PySide6.QtGui import QColor
    from PySide6.QtWidgets import QFrame

    from mangaproof.ui.theme import COLOR_BORDER

    dlg, _ = dialog
    _laid_out(dlg)
    divider = dlg.findChild(QFrame, "updateDivider")
    assert divider is not None
    assert divider.frameShape() == QFrame.Shape.NoFrame
    assert divider.height() == 1
    # 颜色用像素判断（样式表生效时调色板不是最终呈现的颜色，见踩坑记录第 2 条）
    image = divider.grab().toImage()
    assert image.width() > 0
    assert image.pixelColor(image.width() // 2, 0) == QColor(COLOR_BORDER)


def test_description_is_dim_and_compact(dialog):
    """灰色说明：1–2 行、dim 色、带申请链接（规范 §3 + 需求方决定）。"""
    from mangaproof.ui.theme import COLOR_TEXT_DIM

    dlg, _ = dialog
    _laid_out(dlg)
    assert COLOR_TEXT_DIM in dlg.hint_label.styleSheet()
    text = dlg.hint_label.text()
    assert text.count("<br>") <= 1, "说明最多两行（曾经是 4 行的一大段）"
    # 高度兜底：4 行时实测 90px；两行约 38–46px（视布局是否刚走完一遍）
    assert dlg.hint_label.height() < 70
    assert GITHUB_TOKEN_URL in text
    assert dlg.hint_label.openExternalLinks() is True


def test_window_is_a_landscape_rectangle(dialog):
    """窗口是横向长方形，且宽度不低于"提示行不折行"的下限（760）。"""
    dlg, _ = dialog
    _laid_out(dlg)
    assert dlg.width() >= 760
    ratio = dlg.width() / dlg.height()
    assert 1.2 <= ratio <= 1.45, f"宽高比 {ratio:.2f} 跑偏了"


def test_row_labels_grey_out_with_the_form(dialog, fake_workers):
    """控件禁用时行文本一起置灰（规范 §6；颜色规则在 theme.py）。"""
    dlg, _ = dialog
    dlg.check_btn.click()
    assert all(not label.isEnabled() for label in _row_label_widgets(dlg)), \
        "检查中表单整体禁用，行文本也要跟着灰"

    fake_workers["check"][-1].succeeded.emit(_available_update())
    assert all(label.isEnabled() for label in _row_label_widgets(dlg))


def test_progress_bar_does_not_squeeze_form(dialog, fake_workers):
    """进入「检查中」时不许压扁表单（曾经「代理」行被压到 12px）。

    Qt 在"窗口大小不变"的前提下重排布局，空间不够时 QFormLayout 会自己压缩
    行高。修法：进度条常驻占位（空闲禁用置灰）+ 状态区固定高度 + 最小高度一次
    算准，于是状态切换只改内容，不会重新抢高度。
    """
    dlg, _ = dialog
    _laid_out(dlg)
    heights_before = [dlg.proxy_edit.height(), dlg.cdk_edit.height()]
    dialog_height_before = dlg.height()

    dlg.check_btn.click()
    assert dlg.progress.isEnabled() and dlg.progress.maximum() == 0
    from PySide6.QtWidgets import QApplication
    QApplication.processEvents()

    assert dlg.progress.isVisible(), "进度条占位常驻（空闲只是禁用置灰）"
    assert [dlg.proxy_edit.height(), dlg.cdk_edit.height()] == heights_before, \
        "代理行被压扁了"
    assert dlg.height() == dialog_height_before, "窗口高度不该被内容变化改掉"

    fake_workers["check"][-1].succeeded.emit(_available_update())
    assert not dlg.progress.isEnabled(), "空闲时进度条置灰"
    assert [dlg.proxy_edit.height(), dlg.cdk_edit.height()] == heights_before


def test_output_area_scrolls_instead_of_growing(qapp, tmp_path, fake_workers):
    """输出区（对话框下半）文案再长也只滚动，不撑大窗口、不裁掉内容。

    更新说明是外部文本（长度不可控），必须能滚：曾经这里没有滚动容器，
    长说明直接把窗口顶着长；后来换成滚动容器但留了个 addStretch，
    弹性空间顶掉滚动条，长文案就只剩裁掉、滚不动。
    """
    from PySide6.QtWidgets import QApplication

    manager = SettingsManager(tmp_path / "settings.json")
    manager.save()
    dlg = UpdateDialog(manager.settings)
    rows = (dlg.branch_combo, dlg.channel_combo, dlg.cdk_edit,
            dlg.proxy_edit, dlg.speed_combo)
    try:
        _laid_out(dlg)
        height_before = dlg.height()
        area_before = dlg.status_area.height()
        rows_before = [w.height() for w in rows]

        note = "\n".join(f"{i}. 第 {i} 条更新说明，故意写得很长很长。" for i in range(200))
        _check(dlg, fake_workers, note=note)
        for _ in range(3):
            QApplication.processEvents()

        scrollbar = dlg.status_area.verticalScrollBar()
        assert scrollbar.maximum() > 0, "长文案必须产生可滚动范围（有内容被裁掉）"
        assert scrollbar.pageStep() == dlg.status_area.viewport().height()
        assert dlg.height() == height_before, "输出区不许把窗口撑大"
        assert dlg.status_area.height() == area_before, "输出区高度固定"
        # 上面各行的行高不许因为输出变长而改变（逐行与原值比对：
        # 行与行之间本来就有 1px 取整差异，不能拿两行互相比）
        assert [w.height() for w in rows] == rows_before, "表单行高被输出区挤掉了"

        # 用户滚到底，再开始新动作 → 视口回到顶部，且旧内容被清空
        scrollbar.setValue(scrollbar.maximum())
        dlg.check_btn.click()
        QApplication.processEvents()
        assert scrollbar.value() == 0, "清空输出后视口要回到顶部"
        assert "正在检查更新" in dlg.output_text() and note not in dlg.output_text()
    finally:
        dlg.close()


def test_new_action_clears_previous_output(dialog, fake_workers, tmp_path):
    """开始新动作时清空上一轮输出。"""
    dlg, _ = dialog
    _laid_out(dlg)
    _check(dlg, fake_workers)
    assert "发现新版本" in dlg.output_text()
    assert dlg.cancel_btn.text() == "取消"

    worker = _start_download(dlg, fake_workers)
    assert "发现新版本" not in dlg.output_text()
    assert "正在准备下载" in dlg.output_text()

    package = tmp_path / "pkg.tar.gz"
    package.write_bytes(b"package")
    worker.downloaded(package)
    assert dlg.cancel_btn.text() == "稍后"
    dlg.check_btn.click()
    assert dlg.cancel_btn.text() == "取消"
    assert "正在检查更新" in dlg.output_text() and "pkg.tar.gz" not in dlg.output_text()
    assert dlg.status_area.verticalScrollBar().value() == 0


def test_proxy_result_goes_to_output_and_clears_it(dialog, fake_workers):
    """测试代理的结果写进输出区，新一次测试清掉上一次的结果。"""
    dlg, manager = dialog
    _laid_out(dlg)
    dlg.proxy_edit.setText("http://example.test")
    dlg.proxy_test_btn.click()
    worker = fake_workers["proxy"][-1]
    assert worker.started and worker.kwargs["proxy"] == "http://example.test"
    assert not dlg.proxy_test_btn.isEnabled()
    worker.finished_with.emit(True, "代理可用（耗时 123 ms）")
    assert "代理可用" in dlg.output_text()

    dlg.proxy_test_btn.click()
    assert "代理可用" not in dlg.output_text()
    fake_workers["proxy"][-1].finished_with.emit(False, "连接被拒绝")
    assert "连接被拒绝" in dlg.output_text()
    assert dlg.proxy_test_btn.isEnabled() and not manager.settings.update.proxy


def test_download_progress_shows_size_and_speed(qapp, tmp_path, fake_workers):
    """下载中必须在进度条下面显示「已下载 / 总量 + 速度」（曾经整行消失）。

    回归点：_clear_output() 在下载开始时会把详情行藏起来，而进度回调只 setText
    不 setVisible —— 于是数字永远看不见。
    """
    manager = SettingsManager(tmp_path / "settings.json")
    manager.save()
    dlg = UpdateDialog(manager.settings)
    try:
        _laid_out(dlg)
        _check(dlg, fake_workers)
        worker = _start_download(dlg, fake_workers)
        assert not dlg.detail_label.isVisible()

        worker.progress.emit(5 * 1024 * 1024, 100 * 1024 * 1024, 2.5e6, "正在下载")
        from PySide6.QtWidgets import QApplication
        QApplication.processEvents()

        assert dlg.detail_label.isVisible(), "详情行必须重新显示"
        text = dlg.detail_label.text()
        assert "5.0 MB" in text and "100.0 MB" in text, text
        assert "速度" in text, text
        assert dlg.progress.maximum() == 100 and dlg.progress.value() == 5

        # 无 Content-Length：不确定进度 + "未知"总量，但仍要有速度
        worker.progress.emit(1024 * 1024, None, 2048.0, "正在下载")
        QApplication.processEvents()
        assert dlg.progress.minimum() == 0 and dlg.progress.maximum() == 0
        assert "未知" in dlg.detail_label.text()
        assert "速度" in dlg.detail_label.text()
    finally:
        dlg.close()


def test_install_request_carries_sha256(qapp, tmp_path, fake_workers):
    """点「立即安装并重启」时，SHA-256 必须随信号递给主窗口（需求 §53）。

    否则安装器拿到空 --sha256，只能打一句"未提供 --sha256，本次不做哈希校验"
    就跳过替换前的复核 —— 而三个下载渠道其实都能给出文件名与 SHA-256。
    """
    from PySide6.QtWidgets import QApplication

    manager = SettingsManager(tmp_path / "settings.json")
    manager.save()
    dlg = UpdateDialog(manager.settings)
    try:
        _laid_out(dlg)
        package = tmp_path / "MangaProof-1.1.5.alpha-linux-x64.tar.gz"
        package.write_bytes(b"fake package bytes")
        _check(dlg, fake_workers)
        _start_download(dlg, fake_workers).downloaded(package)
        QApplication.processEvents()

        digest = dlg.take_package_sha256()
        assert len(digest) == 64, "应当是完整的 SHA-256（不再是截断的预览）"
        assert digest == hashlib.sha256(package.read_bytes()).hexdigest()
        assert digest in dlg.status_label.text(), "界面也要给出完整哈希供用户核对"

        seen: list[object] = []
        dlg.install_requested.connect(seen.append)
        dlg.download_btn.click()             # done 状态 → 发安装请求
        assert seen, "必须发出 install_requested"
        payload = seen[0]
        assert isinstance(payload, tuple) and len(payload) == 2
        assert Path(str(payload[0])) == package
        assert payload[1] == digest
    finally:
        dlg.close()


def _serve_update(monkeypatch, env, name, target):
    """三种来源共用假归档。下载地址本身不含版本。"""
    import httpx

    url = "https://example.test/download"
    requests = []

    def respond(request):
        requests.append(request.url.path)
        if request.url.path.endswith(".json"):
            return httpx.Response(200, json={name: env.sha256})
        if request.url.host == "api.github.com":
            asset = {"name": name, "digest": env.sha256, "browser_download_url": url}
            return httpx.Response(200, json={"assets": [asset]})
        if request.url.path.endswith("/latest"):
            assert request.url.params["cdk"] == "test-cdk"
            return httpx.Response(200, json={"code": 0, "data": {
                "version_name": f"v{target}", "sha256": env.sha256, "url": url,
            }})
        return httpx.Response(200, content=env.package.read_bytes())

    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(
        httpx.AsyncHTTPTransport, "handle_async_request", staticmethod(transport.handle_async_request),
    )
    return requests


def _download_after_check(dlg, qapp, monkeypatch, fake_workers, channel):
    """运行版本 1.0.0，初检版本 1.1.0，真实下载线程再按渠道获取下载地址。"""
    from mangaproof.ui import update_dialog, update_worker

    workers = []

    def download(**kwargs):
        worker = update_worker.UpdateDownloadWorker(**kwargs)
        workers.append(worker)
        return worker

    monkeypatch.setattr(update_worker, "__version__", "1.0.0")
    monkeypatch.setattr(update_dialog, "UpdateDownloadWorker", download)
    _check(dlg, fake_workers, channel=channel, branch="beta")
    if channel == "mirrorchyan":
        dlg.cdk_edit.setText("test-cdk")
    dlg.download_btn.click()
    assert workers[0].wait(3000)
    qapp.processEvents()


@pytest.mark.parametrize("target", ["1.0.0", "1.0.0.beta", "0.9.9"])
def test_withdrawn_mirrorchyan_update_stops_before_downloading(
    dialog, qapp, tmp_path, monkeypatch, fake_workers, target,
):
    import test_updater_support as sup
    from mangaproof.update import detector, platform_dirs

    dlg, _ = dialog
    name = detector.artifact_name(target, detector.current_target())
    cached = platform_dirs.update_package_dir() / name
    cached.write_bytes(b"previous download")
    requests = _serve_update(monkeypatch, sup.build_env(tmp_path), name, target)
    _download_after_check(dlg, qapp, monkeypatch, fake_workers, "mirrorchyan")

    assert len(requests) == 1 and requests[0].endswith("/latest")
    assert cached.read_bytes() == b"previous download"
    assert dlg.take_package() is None and not dlg.take_package_sha256()
    assert "重新检查" in dlg.output_text() and dlg.check_btn.isEnabled()
    assert dlg.download_btn.text() != INSTALL_BTN_TEXT


def _request_desktop_update(qapp, tmp_path, monkeypatch, fake_workers, channel):
    """经菜单、真实下载线程和关窗流程，截获传给独立安装器的命令行。"""
    from mangaproof.ui import main_window
    from mangaproof.update import installer
    from updater.main import parse_options

    invocations = []

    def install(dlg):
        _download_after_check(dlg, qapp, monkeypatch, fake_workers, channel)
        assert dlg.download_btn.text() == INSTALL_BTN_TEXT, dlg.output_text()
        dlg.download_btn.click()
        return dlg.result()

    monkeypatch.setattr(installer, "__version__", "1.0.0")
    monkeypatch.setattr(UpdateDialog, "exec", install)
    monkeypatch.setattr(installer, "launch", invocations.append)
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: pytest.fail(str(args)))
    win = main_window.MainWindow(SettingsManager(tmp_path / "settings.json"))
    win.show()
    try:
        about = next(a.menu() for a in win.menuBar().actions() if a.text() == "关于")
        next(a for a in about.actions() if a.text() == "检查更新…").trigger()
        qapp.processEvents()
        assert not win.isVisible()
    finally:
        win.close()

    invocation, = invocations
    return parse_options(invocation.args)


@pytest.mark.parametrize("channel,target", [
    ("r2", "1.1.0"), ("github", "1.1.0"), ("mirrorchyan", "1.2.0.beta"),
    ("mirrorchyan", "1.0.1"),  # 低于初检版本，但仍可升级。
])
@pytest.mark.parametrize("stage", ["LAUNCH_NEW", "SUCCESS"])
def test_restart_after_cross_version_install(
    qapp, tmp_path, monkeypatch, fake_workers, channel, target, stage,
):
    """成功标记落盘后安装器断电，或清理旧目录失败。两种情况都应能重启收尾。"""
    import test_updater_support as sup
    from mangaproof.update import detector, platform, platform_dirs, startup
    from updater import rollback, state
    from updater.installer import ExitCode, Installer

    env = sup.build_env(tmp_path, main_content=b"new binary")
    (env.install / platform_dirs.installer_filename()).touch()
    monkeypatch.setattr(platform.current(), "install_dir", lambda: env.install)
    monkeypatch.setattr(platform.current(), "needs_elevation", lambda: False)
    name = detector.artifact_name(target, detector.current_target())
    _serve_update(monkeypatch, env, name, target)
    options = _request_desktop_update(qapp, tmp_path, monkeypatch, fake_workers, channel)
    assert options.install_dir == env.install
    assert options.package == platform_dirs.update_package_dir() / name
    assert options.sha256 == env.sha256
    monkeypatch.setattr(startup, "__version__", target)

    class LaunchNew(sup.ScriptedLookupOps):
        def spawn(self, argv, **kwargs):
            handshake, _ = startup.parse_handshake(argv)
            assert startup.mark_update_launch_success(handshake)
            if stage == "LAUNCH_NEW":
                raise sup.PowerLoss()
            return 123

    runtime = sup.make_runtime(
        env, ops=LaunchNew(launcher_style=True), remove_tree=lambda *a, **kw: False,
    )
    if stage == "LAUNCH_NEW":
        with pytest.raises(sup.PowerLoss):
            Installer(options, runtime).run()
    else:
        assert Installer(options, runtime).run() == ExitCode.OK
    old = rollback.old_dir_for(env.install)
    assert old.is_dir()
    assert sup.read_state(options.state_path)["phase"] == stage
    assert state.check_marker(options.success_marker, options.token, options.version).valid
    report = startup.detect_interrupted_update()
    assert report.finished_marker and not report.needs_attention, (options.version, target)
    assert options.version == target
    assert not old.exists() and (env.install / "MangaProof").read_bytes() == b"new binary"


# -- 取消/关窗时的后台线程收尾（防"卡死一下然后闪退"）------------------------


@pytest.mark.parametrize("dismiss", ["escape", "cancel", "close", "reject"])
def test_closing_invalidates_progress_and_results(dialog, fake_workers, dismiss):
    dlg, _ = dialog
    _laid_out(dlg)
    dlg.check_btn.click()
    worker = fake_workers["check"][-1]
    before = dlg.output_text()
    worker.running = True
    try:
        if dismiss == "escape":
            QTest.keyClick(dlg, Qt.Key.Key_Escape)
        elif dismiss == "cancel":
            dlg.cancel_btn.click()
        elif dismiss == "close":
            dlg.close()
        else:
            dlg.reject()
        assert not dlg.isVisible() and worker.cancelled
        worker.progress.emit("迟到的进度")
        worker.succeeded.emit(_available_update())
        assert dlg.output_text() == before and not dlg.download_btn.isEnabled()
        dlg.reject()
        assert len(worker.waited) == 1 and 0 < worker.waited[0] <= 250
    finally:
        worker.finish()


def test_finished_check_cannot_replace_new_check(dialog, fake_workers):
    dlg, _ = dialog
    _check(dlg, fake_workers)
    previous = fake_workers["check"][-1]
    dlg.check_btn.click()
    previous.progress.emit("迟到的进度")
    previous.failed.emit(OSError("迟到的错误"))
    assert "正在检查更新" in dlg.output_text() and not dlg.check_btn.isEnabled()
    fake_workers["check"][-1].succeeded.emit(_available_update())
    assert dlg.download_btn.isEnabled()


@pytest.mark.parametrize("late", [False, True])
def test_queued_download_is_delivered_only_while_open(
    dialog, fake_workers, tmp_path, monkeypatch, qapp, late,
):
    from mangaproof.ui import update_dialog, update_worker
    from mangaproof.update.models import DownloadedPackage, DownloadPlan

    path = tmp_path / "new.zip"
    path.write_bytes(b"download")
    workers, destroyed = [], []

    def create(**kwargs):
        worker = update_worker.UpdateDownloadWorker(**kwargs)
        worker.destroyed.connect(lambda: destroyed.append(1))
        workers.append(worker)
        return worker

    def download(*args, **kwargs):
        kwargs["on_progress"](1, 2, 100, "更新包进度")
        return DownloadedPackage(path, hashlib.sha256(path.read_bytes()).hexdigest())

    plan = DownloadPlan(filename=path.name, url="https://example.test", source="github")
    monkeypatch.setattr(update_dialog, "UpdateDownloadWorker", create)
    monkeypatch.setattr(update_worker.sources, "build_plan", lambda **kw: plan)
    monkeypatch.setattr(update_worker, "download_package", download)
    dlg, _ = dialog
    _check(dlg, fake_workers)
    dlg.download_btn.click()
    worker, = workers
    # 阻塞主线程至 run 返回，所有回写和 finished 此时都在 Qt 队列中。
    assert worker.wait(3000)
    if late:
        dlg.reject()
    qapp.processEvents()
    qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert destroyed == [1]
    if late:
        assert dlg.take_package() is None and not dlg.take_package_sha256()
        assert "正在准备下载" in dlg.status_label.text()
    else:
        assert dlg.take_package() == path
        assert dlg.take_package_sha256() == hashlib.sha256(path.read_bytes()).hexdigest()
        assert dlg.download_btn.text() == INSTALL_BTN_TEXT


def test_stalled_check_outlives_dialog(qapp, tmp_path, monkeypatch):
    from mangaproof.ui import update_dialog, update_worker

    started, release = threading.Event(), threading.Event()
    threads, destroyed = [], []

    def check(**kwargs):
        started.set()
        release.wait(5)
        return _available_update().result.release, "1.0.0"

    def create(**kwargs):
        worker = update_worker.UpdateCheckWorker(**kwargs)
        worker.destroyed.connect(lambda: destroyed.append(1))
        threads.append(worker)
        return worker

    monkeypatch.setattr(update_worker, "check_update", check)
    monkeypatch.setattr(update_dialog, "UpdateCheckWorker", create)
    dlg = UpdateDialog(SettingsManager(tmp_path / "settings.json").settings)
    dlg.channel_combo.setCurrentIndex(dlg.channel_combo.findData("mirrorchyan"))
    _laid_out(dlg)
    dlg.check_btn.click()
    worker, = threads
    try:
        assert started.wait(2)
        QTest.keyClick(dlg, Qt.Key.Key_Escape)
        dlg.deleteLater()
        qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert worker.isRunning() and not destroyed
    finally:
        release.set()
        assert worker.wait(3000)
    qapp.processEvents()
    qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert destroyed == [1]


def test_proxy_cannot_overwrite_a_check(dialog, fake_workers):
    dlg, _ = dialog
    dlg.proxy_test_btn.click()
    dlg.check_btn.click()
    fake_workers["proxy"][-1].finished_with.emit(True, "代理可用")
    assert "正在检查更新" in dlg.output_text() and not dlg.proxy_test_btn.isEnabled()
    fake_workers["check"][-1].succeeded.emit(_available_update())
    assert dlg.proxy_test_btn.isEnabled() and dlg.proxy_test_btn.text() == "测试代理"


@pytest.mark.parametrize("kind", ["proxy", "check", "download", "cache"])
def test_start_error_restores_update_dialog(dialog, fake_workers, cache_prompt, monkeypatch, kind):
    dlg, _ = dialog
    cache_prompt.confirm = True
    if kind == "download":
        _check(dlg, fake_workers)
    button = {
        "proxy": dlg.proxy_test_btn, "check": dlg.check_btn,
        "download": dlg.download_btn, "cache": dlg.cache_btn,
    }[kind]

    def start(worker):
        raise RuntimeError("private-value")

    with monkeypatch.context() as m:
        m.setattr(_FakeWorker, "start", start)
        button.click()
        assert button.isEnabled() and "启动" in dlg.output_text()
        assert "private-value" not in dlg.output_text()
    button.click()
    first, second = fake_workers[kind]
    assert second.started
    before = dlg.output_text()
    if kind == "proxy":
        first.finished_with.emit(True, "迟到")
    elif kind in ("check", "download"):
        first.failed.emit(RuntimeError("迟到"))
    first.finish()
    assert dlg.output_text() == before


def test_close_waits_for_each_detached_worker(qapp, tmp_path, monkeypatch, fake_workers):
    from mangaproof.ui.main_window import MainWindow

    win = MainWindow(SettingsManager(tmp_path / "settings.json"))
    win.show()
    pending = []
    destroyed = []
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[2]))

    def start_both(dlg):
        dlg.proxy_test_btn.click()
        dlg.check_btn.click()
        for key in ("proxy", "check"):
            worker = fake_workers[key][-1]
            worker.running = True
            worker.destroyed.connect(lambda *args, key=key: destroyed.append(key))
            pending.append(worker)
        dlg.cancel_btn.click()
        return dlg.result()

    monkeypatch.setattr(UpdateDialog, "exec", start_both)
    try:
        about = next(a.menu() for a in win.menuBar().actions() if a.text() == "关于")
        next(a for a in about.actions() if a.text() == "检查更新…").trigger()
        assert len(pending) == 2 and all(worker.cancelled for worker in pending)
        pending[0].finish()
        qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert not win.close() and win.isVisible() and warnings
        assert destroyed == ["proxy"]
        pending[1].finish()
        qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert destroyed == ["proxy", "check"]
        assert win.close()
    finally:
        for worker in pending:
            if worker.running:
                worker.finish()
        win.close()


@pytest.mark.parametrize("kind", ["cache", "download"])
def test_no_second_writer_before_cancelled_job_stops(
    qapp, tmp_path, monkeypatch, fake_workers, cache_prompt, kind,
):
    from mangaproof.ui.main_window import MainWindow
    from mangaproof.update.cache import CacheClearReport

    win = MainWindow(SettingsManager(tmp_path / "settings.json"))
    warnings, opened = [], []
    cache_prompt.confirm = True
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[2]))

    def edit(dlg):
        opened.append(True)
        if len(opened) == 1:
            if kind == "cache":
                dlg.cache_btn.click()
            else:
                _check(dlg, fake_workers)
                dlg.download_btn.click()
            fake_workers[kind][-1].running = True
        dlg.reject()
        return dlg.result()

    monkeypatch.setattr(UpdateDialog, "exec", edit)
    try:
        about = next(a.menu() for a in win.menuBar().actions() if a.text() == "关于")
        action = next(a for a in about.actions() if a.text() == "检查更新…")
        action.trigger()
        worker, = fake_workers[kind]
        assert worker.cancelled
        action.trigger()
        assert len(opened) == 1 and len(warnings) == 1
        if kind == "cache":
            worker.finished_with.emit(CacheClearReport([]))
        else:
            worker.failed.emit(OSError("迟到的失败"))
        worker.finish()
        action.trigger()
        assert len(opened) == 2
    finally:
        for worker in fake_workers[kind]:
            if worker.running:
                worker.finish()
        assert win.close()


def test_abort_detaches_stuck_workers_instead_of_blocking(dialog, fake_workers):
    """下载线程卡在网络读上时，发取消、短暂等待、立即脱离。"""
    dlg, _ = dialog
    _check(dlg, fake_workers)
    stuck = _start_download(dlg, fake_workers)
    stuck.running = True
    dlg.cancel_btn.click()
    assert stuck.cancelled
    assert len(stuck.waited) == 1 and 0 < stuck.waited[0] <= 500
    assert stuck not in dlg.findChildren(QObject)
    stuck.finish()


def test_abort_ignores_idle_workers(dialog, fake_workers):
    """没在跑的线程不碰。"""
    dlg, _ = dialog
    _check(dlg, fake_workers)
    idle = fake_workers["check"][-1]
    dlg.cancel_btn.click()
    assert not idle.cancelled and not idle.waited


def test_cancel_wait_success_then_queued_finished_releases_once(
    dialog, fake_workers, monkeypatch, qapp,
):
    dlg, _ = dialog
    _check(dlg, fake_workers)
    worker = _start_download(dlg, fake_workers)
    worker.running = True
    destroyed, waits = [], []
    worker.destroyed.connect(lambda: destroyed.append(1))

    def finish_during_wait(timeout_ms):
        waits.append(timeout_ms)
        worker.running = False
        return True

    monkeypatch.setattr(worker, "wait", finish_during_wait)
    dlg.cancel_btn.click()
    assert len(waits) == 1 and 0 < waits[0] <= 250 and worker.cancelled
    worker.notice.emit("迟到的提示")
    worker.progress.emit(10, 100, 100, "迟到的下载")
    worker.failed.emit(OSError("迟到的错误"))
    worker.finished.emit()
    qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert destroyed == [1]
    assert "正在准备下载" in dlg.status_label.text() and not dlg.notice_label.text()
    assert dlg.take_package() is None


@pytest.mark.parametrize("close_window", [True, False])
def test_cancel_and_close_keep_download_until_finished(tmp_path, fake_workers, close_window, qapp):
    """关闭方式不同，窗口销毁也不应提前释放线程。"""
    dlg = UpdateDialog(SettingsManager(tmp_path / "settings.json").settings)
    _laid_out(dlg)
    _check(dlg, fake_workers)
    stuck = _start_download(dlg, fake_workers)
    stuck.running = True
    destroyed = []
    stuck.destroyed.connect(lambda: destroyed.append(1))
    if close_window:
        dlg.close()
    else:
        dlg.cancel_btn.click()
    dlg.deleteLater()
    qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not destroyed and stuck.running
    stuck.finish()
    qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert destroyed == [1]


def test_precancelled_workers_make_no_network_requests(qapp, tmp_path, monkeypatch):
    from mangaproof.ui import update_worker
    from mangaproof.update import detector

    calls = []
    monkeypatch.setattr(update_worker, "check_update", lambda **kw: calls.append(kw))
    monkeypatch.setattr(update_worker.sources, "build_plan", lambda **kw: calls.append(kw))
    monkeypatch.setattr(update_worker.sources, "probe_proxy", lambda proxy: calls.append(proxy))
    workers = [
        update_worker.UpdateCheckWorker(branch="stable"),
        update_worker.UpdateDownloadWorker(
            branch="stable", source="github", target=detector.current_target(),
            release=_available_update().result.release, dest_dir=tmp_path,
        ),
        update_worker.ProxyTestWorker(proxy="http://example.test"),
    ]
    for worker in workers:
        worker.request_cancel()
        worker.request_cancel()
        worker.run()
    assert calls == []


# --------------------------------------------------------------------------- #
# 源码运行：只检查、不下载（决策 A2 / B1 / C2 / D1）
#
# 本模块其余用例都跑在 packaged_mode 钉出的**打包态**上，源码运行单独在这一组里
# 覆盖。构造时直接传 source_run=，不走 autouse 的 patch —— 显式参数不受 fixture
# 影响，读用例时一眼能看出这台是什么形态。
# --------------------------------------------------------------------------- #


def _source_dialog(tmp_path, *, source_run: bool = True):
    """构造一个指定运行形态的更新页。"""
    manager = SettingsManager(tmp_path / "settings.json")
    manager.save()
    dlg = UpdateDialog(manager.settings, source_run=source_run)
    return dlg


def test_source_run_still_checks_but_disables_download(qapp, tmp_path, fake_workers):
    """源码运行：检查照常（能查到新版本），右侧按钮恒置灰并给出 git 指引。"""
    dlg = _source_dialog(tmp_path)
    try:
        _check(dlg, fake_workers)
        assert "发现新版本" in dlg.output_text()

        # 只置灰、**不改文案**（第 2 条硬约定：不做 show/hide、不散落 setText）
        assert dlg.download_btn.text() == DOWNLOAD_BTN_TEXT
        assert not dlg.download_btn.isEnabled()
        assert dlg.download_btn.toolTip() == SOURCE_RUN_TOOLTIP

        text = dlg.output_text()
        assert SOURCE_RUN_HINT in text
        assert "git pull" in text
        # 决策 C2：文件与大小照旧显示
        assert "pkg.tar.gz" in text
        assert "1.0 KB" in text
    finally:
        dlg.close()


def test_source_run_hint_sits_above_the_file_details(qapp, tmp_path, fake_workers):
    """提示必须排在「文件：」**之前**。

    输出区固定 180px（STATUS_AREA_HEIGHT），且每个新动作都会把滚动位置归零
    （_clear_output）—— 提示排在文件/大小后面就会掉出首屏，用户只看到一个
    灰掉的「下载更新」却读不到原因。
    """
    dlg = _source_dialog(tmp_path)
    try:
        _check(dlg, fake_workers)
        text = dlg.status_label.text()
        assert text.index(SOURCE_RUN_HINT) < text.index("文件：")
    finally:
        dlg.close()


def test_source_run_never_starts_a_download(qapp, tmp_path, fake_workers):
    """绕过灰按钮直接发信号也不得发请求、提交配置。"""
    dlg = _source_dialog(tmp_path)
    try:
        _check(dlg, fake_workers)
        committed: list[int] = []
        dlg.settings_committed.connect(lambda: committed.append(1))

        dlg.download_btn.clicked.emit()

        assert fake_workers["download"] == [], "源码运行绝不发起下载"
        assert "发现新版本" in dlg.output_text() and dlg.check_btn.isEnabled()
        assert committed == [], "被拒绝的操作不得提交/落盘（与守卫 2 同理）"
        assert SOURCE_RUN_HINT in dlg.output_text()
    finally:
        dlg.close()


def test_source_run_keeps_the_no_update_message_unchanged(qapp, tmp_path, fake_workers):
    """决策 D1：没有更新时不提源码模式，文案与打包态一致。"""
    dlg = _source_dialog(tmp_path)
    try:
        _check(dlg, fake_workers, has_update=False)
        text = dlg.output_text()
        assert "当前已经是最新版本" in text
        assert "源码" not in text
        assert "git pull" not in text
        assert not dlg.download_btn.isEnabled()
    finally:
        dlg.close()


def test_packaged_run_keeps_downloading(qapp, tmp_path, fake_workers):
    """反向守护：打包产物必须仍能下载 —— 闸门别写成恒真。"""
    dlg = _source_dialog(tmp_path, source_run=False)
    try:
        _check(dlg, fake_workers)
        assert dlg.download_btn.isEnabled()
        assert dlg.download_btn.toolTip() == "下载并校验更新包"
        assert "git pull" not in dlg.output_text()

        dlg.download_btn.click()
        assert len(fake_workers["download"]) == 1, "打包产物必须真的发起下载"
    finally:
        dlg.close()


# --------------------------------------------------------------------------- #
# Android（需求 §65 / §66，决策 A1 / B2 / E）
#
# 检查与下载**与桌面一致**，只有两处不同：更新包落到系统 Download；「清理升级缓存」
# 置灰。APK 交接见 ui.update_flow。
# --------------------------------------------------------------------------- #


def _android_dialog(tmp_path, *, source_run: bool = False):
    """构造一个"运行在 Android 上"的更新页（source_run 默认 False：APK 是发行版）。"""
    manager = SettingsManager(tmp_path / "settings.json")
    manager.save()
    dlg = UpdateDialog(manager.settings, source_run=source_run, android=True)
    return dlg


def test_android_still_allows_check_and_download(qapp, tmp_path, fake_workers):
    """安卓必须能检查**并**下载（需求："检查与下载保持现状"）。

    这是回归守卫：`is_source_run()` 一旦漏判 Android，p4a APK 会被当成源码运行，
    下载按钮恒灰、还提示"请 git pull"——而下载 APK 是安卓端唯一的更新方式。
    """
    from mangaproof.utils.platform import PlatformFacts, use_platform

    with use_platform(PlatformFacts("linux", "aarch64", qt_os_type="Android")):
        dlg = UpdateDialog(SettingsManager(tmp_path / "settings.json").settings)
        try:
            _check(dlg, fake_workers)
            assert dlg.download_btn.text() == DOWNLOAD_BTN_TEXT
            assert dlg.download_btn.isEnabled(), "安卓不许被当成源码运行"
            assert dlg.download_btn.toolTip() == "下载并校验更新包"
            assert "git pull" not in dlg.output_text()

            dlg.download_btn.click()
            download, = fake_workers["download"]
            assert download.kwargs["target"].key == "android-aarch64"
            assert download.kwargs["dest_dir"] == Path("/storage/emulated/0/Download")
        finally:
            dlg.close()


def test_android_downloads_to_the_system_download_dir(qapp, tmp_path, fake_workers):
    """决策 A1：APK 落到系统 Download，而不是应用私有缓存目录。"""
    dlg = _android_dialog(tmp_path)
    try:
        _check(dlg, fake_workers)
        worker = _start_download(dlg, fake_workers)
        assert worker.kwargs["dest_dir"] == Path("/storage/emulated/0/Download")
    finally:
        dlg.close()


def test_android_done_text_points_at_the_system_installer(qapp, tmp_path, fake_workers):
    """完成态文案不许再提"启动安装器 / 程序会退出重启"（安卓没有独立安装器）。"""
    dlg = _android_dialog(tmp_path)
    try:
        _check(dlg, fake_workers)
        package = tmp_path / "MangaProof-1.1.14.alpha-android-aarch64.apk"
        package.write_bytes(b"fake apk bytes")

        _start_download(dlg, fake_workers).downloaded(package)
        text = dlg.status_label.text()
        assert "系统安装器" in text
        assert "程序会退出" not in text
        assert "启动安装器" not in text
        # 下载时的哈希仍然展示（决策 D：主程序只保证下载这一层）
        assert dlg.take_package() == package
    finally:
        dlg.close()


def test_android_hands_off_apk_while_proxy_is_still_stopping(
    qapp, tmp_path, fake_workers, monkeypatch,
):
    from PySide6.QtGui import QDesktopServices
    from mangaproof.ui.main_window import MainWindow
    from mangaproof.utils.platform import PlatformFacts, use_platform

    package = tmp_path / "new.apk"
    package.write_bytes(b"apk")
    urls, released = [], []

    def open_apk(url):
        proxy, = fake_workers["proxy"]
        urls.append((Path(url.toLocalFile()), list(proxy.waited)))
        return True

    def install(dlg):
        _check(dlg, fake_workers)
        dlg.proxy_test_btn.click()
        proxy, = fake_workers["proxy"]
        proxy.running = True
        proxy.destroyed.connect(lambda: released.append(True))
        _start_download(dlg, fake_workers).downloaded(package)
        dlg.download_btn.click()
        return dlg.result()

    monkeypatch.setattr(QDesktopServices, "openUrl", staticmethod(open_apk))
    monkeypatch.setattr(UpdateDialog, "exec", install)
    win = MainWindow(SettingsManager(tmp_path / "settings.json"))
    win.show()
    try:
        about = next(a.menu() for a in win.menuBar().actions() if a.text() == "关于")
        with use_platform(PlatformFacts("linux", "aarch64", qt_os_type="Android")):
            next(a for a in about.actions() if a.text() == "检查更新…").trigger()
            qapp.processEvents()
        qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        proxy, = fake_workers["proxy"]
        assert urls == [(package, [])] and win.isVisible()
        assert proxy.cancelled and proxy.running and not released
        assert len(proxy.waited) == 1 and 0 < proxy.waited[0] <= 250
        proxy.finish()
        qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert released == [True]
    finally:
        for worker in fake_workers["proxy"]:
            if worker.running:
                worker.finish()
        assert win.close()


def test_android_greys_out_the_cache_button(qapp, tmp_path, fake_workers, cache_prompt):
    """决策 E：「清理升级缓存」在安卓恒置灰，且点了也不产生任何副作用。"""
    dlg = _android_dialog(tmp_path)
    try:
        assert dlg.cache_btn.text() == CACHE_BTN_TEXT, "只置灰，不改文案"
        assert not dlg.cache_btn.isEnabled()
        assert "系统包管理器" in dlg.cache_btn.toolTip()

        dlg.cache_btn.clicked.emit()
        assert not cache_prompt.questions and not fake_workers["cache"]
        assert dlg.check_btn.isEnabled()
        dlg.check_btn.click()
        assert "正在检查更新" in dlg.output_text()
        assert not dlg.cache_btn.isEnabled()
    finally:
        dlg.close()


def test_desktop_keeps_the_cache_button(qapp, tmp_path, fake_workers, isolated_update_cache):
    """反向守护：桌面端「清理升级缓存」必须仍然可用。"""
    dlg = _source_dialog(tmp_path, source_run=False)
    try:
        assert dlg.cache_btn.isEnabled()
        assert "系统包管理器" not in dlg.cache_btn.toolTip()
        _check(dlg, fake_workers)
        worker = _start_download(dlg, fake_workers)
        assert worker.kwargs["dest_dir"] == isolated_update_cache / "MangaProof-update-package"
    finally:
        dlg.close()
