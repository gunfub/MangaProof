# SPDX-FileCopyrightText: 2026 gunfub
# SPDX-License-Identifier: GPL-3.0-only

"""MirrorChyan 客户端的单测（需求 §17/§18/§19/§20/§21）。

全部用 ``httpx.MockTransport`` 离线跑，**不联网**：

- 检查请求逐字断言"不含 cdk / 不含 user_agent"（需求 §17 的结构性保证）；
- 下载信息请求逐字断言带上了 cdk 与 user_agent（需求 §18/§20）；
- 错误码 → 用户文案的映射（官方 ErrorCode.md）；
- 版本号无法解析（真实案例：alpha 通道返回字面量 "alpha"）必须抛错，
  不能被当成"已是最新版本"。
"""

from __future__ import annotations

import logging
import sys
import traceback
from contextvars import Context
from pathlib import Path
from urllib.parse import quote, quote_plus

import httpx
import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

from mangaproof.update import detector  # noqa: E402
from mangaproof.update.errors import (  # noqa: E402
    MirrorChyanError,
    NetworkError,
    VersionInfoError,
)
from mangaproof.update.mirrorchyan import check_update, fetch_download_info  # noqa: E402
from mangaproof.update.version import is_newer  # noqa: E402

TARGET = detector.target_for("linux", "x64")
SECRET_CDK = "0001bf520b5a75eb3e61f458"


def make_transport(payload: dict, *, status: int = 200, record: list | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        if record is not None:
            record.append(request)
        return httpx.Response(status, json=payload)

    return httpx.MockTransport(handler)


def ok_payload(**data) -> dict:
    body = {
        "version_name": "v1.0.0",
        "version_number": 2,
        "channel": "stable",
        "os": "linux",
        "arch": "amd64",
        "release_note": "",
    }
    body.update(data)
    return {"code": 0, "msg": "success", "data": body}


# --- 检查阶段（零凭据） -----------------------------------------------------

def test_check_uses_no_credentials():
    """需求 §17：检查请求不带 CDK、不带 user_agent。"""
    seen: list[httpx.Request] = []
    transport = make_transport(ok_payload(), record=seen)

    release, current = check_update(
        target=TARGET, channel="stable", current_version="1.1.0.alpha",
        transport=transport,
    )

    assert len(seen) == 1
    url = str(seen[0].url)
    assert "cdk" not in url
    assert "user_agent" not in url
    assert url == detector.check_url(TARGET, "stable")
    assert release.version_name == "v1.0.0"
    assert release.version_number == 2
    assert current == "1.1.0.alpha"
    # 目标是 v1.0.0，当前是 1.1.0.alpha → 不更新
    assert is_newer(release.version, current) is False


def test_check_ignores_echoed_normalized_values():
    """服务端会归一化回显（x64→amd64、macos→darwin），不得据此反推请求参数。"""
    payload = ok_payload(os="darwin", arch="amd64")
    release, _ = check_update(
        target=detector.target_for("macos", "x64"), channel="stable",
        current_version="1.0.0", transport=make_transport(payload),
    )
    assert release.os_key == "darwin"      # 原样记录服务端回显（仅用于日志核对）
    assert detector.check_url(detector.target_for("macos", "x64"), "stable").find(
        "os=macos"
    ) > 0


def test_check_detects_newer_version():
    release, current = check_update(
        target=TARGET, channel="beta", current_version="1.0.0",
        transport=make_transport(ok_payload(version_name="v1.1.0.beta", channel="beta")),
    )
    assert is_newer(release.version, current) is True


def test_check_maps_business_error_code():
    transport = make_transport({"code": 8001, "msg": "resource not found"})
    with pytest.raises(MirrorChyanError) as exc:
        check_update(
            target=TARGET, channel="stable", current_version="1.0.0",
            transport=transport,
        )
    assert exc.value.code == 8001
    assert "发行包" in str(exc.value)


@pytest.mark.parametrize(
    "code,keyword",
    [
        (7001, "过期"),
        (7002, "CDK 无效"),
        (7003, "上限"),
        (7004, "不匹配"),
        (7005, "封禁"),
        (8004, "分支"),
    ],
)
def test_error_code_messages(code, keyword):
    err = MirrorChyanError(code, "server says something")
    assert keyword in str(err)


def test_unknown_error_code_falls_back_to_server_message():
    err = MirrorChyanError(9999, "some server text")
    assert "some server text" in str(err)


def test_negative_code_is_reported_as_severe():
    err = MirrorChyanError(-1, "boom")
    assert "严重错误" in str(err)


def test_unparseable_version_raises_not_silently_up_to_date():
    """真实案例：alpha 通道返回字面量 "alpha" → 必须报错，不能报"已是最新"。"""
    transport = make_transport(ok_payload(version_name="alpha", channel="alpha"))
    with pytest.raises(VersionInfoError) as exc:
        check_update(
            target=TARGET, channel="alpha", current_version="1.1.0.alpha",
            transport=transport,
        )
    assert "alpha" in str(exc.value)
    assert "异常" in str(exc.value)


def test_http_error_becomes_network_error_without_secrets():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    with pytest.raises(NetworkError):
        check_update(
            target=TARGET, channel="stable", current_version="1.0.0",
            transport=httpx.MockTransport(handler),
        )


def test_invalid_json_becomes_network_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>not json</html>")

    with pytest.raises(NetworkError):
        check_update(
            target=TARGET, channel="stable", current_version="1.0.0",
            transport=httpx.MockTransport(handler),
        )


@pytest.mark.parametrize("payload", [[], {}, {"code": None}, {"code": 0, "data": []}])
def test_bad_api_payload_is_an_explicit_network_error(payload):
    with pytest.raises(NetworkError, match="检查更新失败"):
        check_update(
            target=TARGET, channel="stable", current_version="1.0.0",
            transport=make_transport(payload),
        )


# --- 下载阶段（带 CDK） -----------------------------------------------------

def test_fetch_download_info_sends_cdk_and_user_agent():
    seen: list[httpx.Request] = []
    payload = ok_payload(
        url="https://mirrorchyan.com/api/resources/download/AbCdEf",
        sha256="a" * 64,
        filesize=176652385,
        update_type="full",
        cdk_expired_time="2027-01-01T00:00:00Z",
    )
    transport = make_transport(payload, record=seen)

    release = fetch_download_info(
        target=TARGET, channel="stable", cdk=SECRET_CDK, transport=transport
    )

    url = str(seen[0].url)
    assert f"cdk={SECRET_CDK}" in url
    assert "user_agent=MangaProofUpgrade" in url
    assert release.url == "https://mirrorchyan.com/api/resources/download/AbCdEf"
    assert release.sha256 == "a" * 64
    assert release.filesize == 176652385
    assert release.update_type == "full"
    assert release.cdk_expired_time == "2027-01-01T00:00:00Z"


def test_android_download_info_uses_android_user_agent():
    seen: list[httpx.Request] = []
    payload = ok_payload(
        url="https://mirrorchyan.com/api/resources/download/x", sha256="b" * 64
    )
    fetch_download_info(
        target=detector.target_for("android", "aarch64"),
        channel="stable",
        cdk=SECRET_CDK,
        transport=make_transport(payload, record=seen),
    )
    url = str(seen[0].url)
    assert "os=android&arch=aarch64" in url
    assert "user_agent=MangaProof_exec" in url


def test_empty_cdk_is_refused_before_request():
    """空 CDK 不发请求：实测会被服务端当成"没带 CDK"静默降级。"""
    seen: list[httpx.Request] = []
    with pytest.raises(ValueError):
        fetch_download_info(
            target=TARGET, channel="stable", cdk="",
            transport=make_transport(ok_payload(), record=seen),
        )
    assert seen == []


def test_missing_url_in_response_is_an_error():
    with pytest.raises(NetworkError):
        fetch_download_info(
            target=TARGET, channel="stable", cdk=SECRET_CDK,
            transport=make_transport(ok_payload()),
        )


@pytest.mark.parametrize("failure", ["connect", "http", "business", "json", "version"])
def test_cdk_never_appears_in_error_text(caplog, failure):
    """需求 §16：检查异常链、HTTP 客户端日志与用户可见报错。"""
    caplog.set_level(logging.DEBUG)
    errors = {
        "connect": (NetworkError, "ConnectError"),
        "http": (NetworkError, "HTTP 502"),
        "business": (MirrorChyanError, "bad input"),
        "json": (NetworkError, "JSON"),
        "version": (VersionInfoError, "版本信息异常"),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if failure == "http":
            return httpx.Response(502)
        if failure == "business":
            return httpx.Response(200, json={"code": 9999, "msg": f"bad input {SECRET_CDK}"})
        if failure == "json":
            return httpx.Response(200, content=b"not json")
        if failure == "version":
            return httpx.Response(200, json=ok_payload(version_name=SECRET_CDK))
        raise httpx.ConnectError(f"failed to connect: {request.url}")

    error, reason = errors[failure]
    with pytest.raises(error, match=reason) as exc:
        fetch_download_info(
            target=TARGET, channel="stable", cdk=SECRET_CDK,
            transport=httpx.MockTransport(handler),
        )
    assert SECRET_CDK not in "".join(traceback.format_exception(exc.value)) + caplog.text
    assert "[REDACTED]" in caplog.text
    if failure == "connect":
        assert "[REDACTED]" in str(exc.value)


@pytest.mark.parametrize("version", [True, False])
def test_no_encoded_cdk_echo_in_error_details(caplog, version):
    caplog.set_level(logging.DEBUG)
    cdk = f"{SECRET_CDK} &+/汉"
    echoes = [cdk, quote(cdk, safe=""), quote_plus(cdk), quote(cdk), quote(cdk).lower()]
    echoed = "invalid input " + " ".join(echoes)
    if version:
        payload = ok_payload(version_name=echoed)
        expected = VersionInfoError
    else:
        payload = {"code": 9999, "msg": echoed}
        expected = MirrorChyanError
    with pytest.raises(expected) as exc:
        fetch_download_info(
            target=TARGET, channel="stable", cdk=cdk, transport=make_transport(payload),
        )
    details = exc.value.raw_version if version else exc.value.server_msg
    assert "invalid input" in details
    assert SECRET_CDK not in details + caplog.text + "".join(traceback.format_exception(exc.value))


@pytest.mark.parametrize("checking", [True, False])
def test_mirrorchyan_client_ignores_env_proxy(monkeypatch, caplog, checking):
    """不注入 transport，确保 httpx 真实执行代理配置及重定向。"""
    caplog.set_level(logging.DEBUG)
    for key in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(key, "invalid://env-proxy")
    seen: list[httpx.Request] = []

    def respond(request):
        seen.append(request)
        if len(seen) == 1:
            return httpx.Response(302, headers={"Location": "/release"})
        return httpx.Response(200, json=ok_payload(url="https://cdn.invalid/pkg"))

    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(
        httpx.AsyncHTTPTransport, "handle_async_request", staticmethod(transport.handle_async_request),
    )
    if checking:
        check_update(target=TARGET, channel="stable", current_version="1.0.0")
        assert "cdk" not in seen[0].url.params
    else:
        cdk = f"one two&{SECRET_CDK}"
        fetch_download_info(target=TARGET, channel="stable", cdk=cdk)
        assert seen[0].url.params["cdk"] == cdk
    assert len(seen) == 2 and seen[-1].url.path == "/release"
    assert seen[0].headers["User-Agent"] == "MangaProof"
    assert seen[0].headers["Accept"] == "application/json"
    assert seen[0].extensions["timeout"] == dict(connect=10, read=20, write=10, pool=10)
    assert SECRET_CDK not in caplog.text


def test_interruption_restores_http_diagnostics(caplog):
    caplog.set_level(logging.DEBUG)
    logger = logging.getLogger("httpcore.http11")
    original = list(logger.filters)

    def interrupt(request):
        logger.debug("Location: %s", request.url)
        Context().run(logger.info, "unrelated request")
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        fetch_download_info(
            target=TARGET, channel="stable", cdk=SECRET_CDK,
            transport=httpx.MockTransport(interrupt),
        )
    logger.info("after interruption")
    assert logger.filters == original
    assert "unrelated request" in caplog.text and "after interruption" in caplog.text
    assert SECRET_CDK not in caplog.text
