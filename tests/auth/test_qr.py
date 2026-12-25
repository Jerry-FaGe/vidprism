"""QR sign-in through the service, poll command and interactive terminal."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from click.testing import CliRunner
from PIL import Image

from vidprism.auth import (
    finalize_bilibili_login,
    get_bili_cli_dir,
    poll_bilibili_qr_once,
    start_bilibili_qr_login,
)
from vidprism.cli import cli
from vidprism.errors import ErrorCode, ExitCode


def test_qr_login_start_and_poll_states() -> None:
    qr_key = "a1b2c3d4e5f6g7h8i9j0k1l2"
    poll_state = {"step": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/x/passport-login/web/qrcode/generate":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "url": f"https://passport.bilibili.com/h5-app/passport/login/scan?qrcode_key={qr_key}",
                        "qrcode_key": qr_key,
                    },
                },
            )
        if request.url.path == "/x/passport-login/web/qrcode/poll":
            step = poll_state["step"]
            poll_state["step"] += 1
            if step == 0:
                return httpx.Response(200, json={"code": 0, "data": {"code": 86101, "message": "waiting"}})
            if step == 1:
                return httpx.Response(200, json={"code": 0, "data": {"code": 86090, "message": "scanned"}})
            if step == 2:
                return httpx.Response(200, json={"code": 0, "data": {"code": 86038, "message": "expired"}})
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "code": 0,
                        "refresh_token": "RT_QR_OK",
                        "url": "https://passport.biligame.com/x/passport-login/web/crossDomain?DedeUserID=7788&SESSDATA=QR_SESS&bili_jct=QR_JCT",
                    },
                },
            )
        if request.url.path == "/x/frontend/finger/spi":
            return httpx.Response(200, json={"code": 0, "data": {"b_3": "DEV_B3", "b_4": "DEV_B4"}})
        if request.url.path == "/x/web-interface/nav":
            return httpx.Response(
                200,
                json={"code": 0, "data": {"isLogin": True, "mid": 7788, "uname": "QRUser", "vipStatus": 0}},
            )
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        started = start_bilibili_qr_login(http_client=client)
        qr_png = Path(started["qr_image_path"])
        assert qr_png.is_file()
        with Image.open(qr_png) as im:
            assert im.width > 50 and im.height > 50

        assert poll_bilibili_qr_once(qr_key, http_client=client)["state"] == "waiting"
        assert poll_bilibili_qr_once(qr_key, http_client=client)["state"] == "scanned"
        assert poll_bilibili_qr_once(qr_key, http_client=client)["state"] == "expired"

        ok_poll = poll_bilibili_qr_once(qr_key, http_client=client)
        assert ok_poll["state"] == "success"
        assert ok_poll["cookies"]["SESSDATA"] == "QR_SESS"
        assert ok_poll["cookies"]["buvid3"] == "DEV_B3"

        # Finalize saves cookies and removes temporary QR PNG.
        get_bili_cli_dir().mkdir(parents=True, exist_ok=True)
        final = finalize_bilibili_login(
            ok_poll["cookies"],
            ac_time_value=ok_poll["ac_time_value"],
            sync_policy="auto",
            qr_key=qr_key,
            http_client=client,
        )
        assert final["authenticated"] is True
        assert final["account"]["uname"] == "QRUser"
        assert final["bili_cli_sync"]["synced"] is True
        assert not qr_png.exists()
    finally:
        client.close()


def test_cli_auth_poll_waiting_and_expired(monkeypatch: pytest.MonkeyPatch) -> None:
    from vidprism.auth import service

    replies = iter([{"state": "waiting", "message": "Waiting"}, {"state": "expired", "message": "Expired"}])
    monkeypatch.setattr(service, "poll_bilibili_qr_once", lambda key: next(replies))
    args = ["auth", "login", "--poll", "sample-key", "--json"]
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert data["status"] == "partial" and data["state"] == "waiting"
    assert data["next_command"] == "vidprism auth login --poll sample-key"
    expired = CliRunner().invoke(cli, args)
    assert expired.exit_code == int(ExitCode.RUNTIME_ERROR)
    detail = json.loads(expired.output)["degraded"][0]
    assert detail["code"] == ErrorCode.AUTH_REQUIRED and "--no-wait" in detail["fallback"]


def test_interactive_login_announces_scan_once(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from types import SimpleNamespace

    from vidprism.auth import service

    replies = iter([{"state": "scanned"}, {"state": "scanned"}, {"state": "success", "cookies": {}}])
    monkeypatch.setattr(service, "time", SimpleNamespace(monotonic=lambda: 0, sleep=lambda seconds: None))
    monkeypatch.setattr(service, "poll_bilibili_qr_once", lambda key: next(replies))
    monkeypatch.setattr(service, "finalize_bilibili_login", lambda *a, **kw: {"authenticated": True})
    monkeypatch.setattr(
        "vidprism.cli.auth.start_bilibili_qr_login",
        lambda: {
            "qrcode_key": "sample-key",
            "qr_image_path": "test.png",
            "qr_ascii": "test-qr",
        },
    )
    with pytest.raises(SystemExit) as exit_info:
        cli.main(args=["auth", "login", "--json"])
    assert exit_info.value.code == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["authenticated"]
    assert captured.err.count("QR scanned!") == 1
