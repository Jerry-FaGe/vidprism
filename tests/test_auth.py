"""Unit and CLI tests for vidprism auth, QR login, and bidirectional bilibili-cli interop."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from click.testing import CliRunner
from PIL import Image

from vidprism.auth import (
    finalize_bilibili_login,
    get_auth_status_report,
    get_bili_cli_credential_path,
    get_bili_cli_dir,
    get_managed_cookies_path,
    import_cookies_from_file,
    is_bili_cli_present,
    load_netscape_domain_cookies,
    logout_managed_auth,
    poll_bilibili_qr_once,
    read_bili_cli_credential,
    start_bilibili_qr_login,
    sync_managed_to_bili_cli,
    write_netscape_cookies,
)
from vidprism.cli import cli
from vidprism.cookies import load_domain_cookies, resolve_cookies, ytdlp_cookie_options
from vidprism.errors import ErrorCode, VidprismError
from vidprism.pipelines.info import run_info
from vidprism.providers.bilibili import BilibiliClient
from vidprism.target import resolve_target


def _write_bili_cli_cred(bili_dir: Path, *, sessdata: str = "BILI_CLI_SESS", uid: str = "42") -> Path:
    bili_dir.mkdir(parents=True, exist_ok=True)
    cred_file = bili_dir / "credential.json"
    cred_file.write_text(
        json.dumps(
            {
                "sessdata": sessdata,
                "bili_jct": "BILI_JCT_1",
                "ac_time_value": "REFRESH_1",
                "buvid3": "BUVID3_1",
                "buvid4": "BUVID4_1",
                "dedeuserid": uid,
                "saved_at": 1766400000.0,
            }
        ),
        encoding="utf-8",
    )
    return cred_file


def _mock_nav_client(*, valid: bool = True, uid: int = 10086, uname: str = "TestBiliUser") -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/x/web-interface/nav":
            if valid:
                return httpx.Response(
                    200,
                    json={"code": 0, "data": {"isLogin": True, "mid": uid, "uname": uname, "vipStatus": 1}},
                )
            return httpx.Response(200, json={"code": -101, "data": {"isLogin": False}})
        return httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_cookie_chain_reuses_bili_cli_and_respects_managed_and_anonymous() -> None:
    bili_dir = get_bili_cli_dir()
    _write_bili_cli_cred(bili_dir, sessdata="FROM_BILI_CLI")

    # 1. With no managed vidprism cookies, bilibili-cli credential is reused automatically.
    cfg = resolve_cookies()
    assert cfg.mode == "bilibili_cli"
    cookies, deg = load_domain_cookies(cfg, "bilibili.com")
    assert deg is None
    assert cookies["SESSDATA"] == "FROM_BILI_CLI"
    assert cookies["DedeUserID"] == "42"

    # yt-dlp bridge file is materialized as valid Netscape cookies.txt.
    ydl_opts = ytdlp_cookie_options(cfg)
    assert "cookiefile" in ydl_opts
    bridge_cookies = load_netscape_domain_cookies(Path(ydl_opts["cookiefile"]), "bilibili.com")
    assert bridge_cookies["SESSDATA"] == "FROM_BILI_CLI"

    # 2. Managed vidprism cookies take precedence over bilibili-cli.
    write_netscape_cookies(get_managed_cookies_path(), {"SESSDATA": "FROM_VIDPRISM", "bili_jct": "JCT2"})
    cfg_managed = resolve_cookies()
    assert cfg_managed.mode == "managed"
    c_managed, _ = load_domain_cookies(cfg_managed, "bilibili.com")
    assert c_managed["SESSDATA"] == "FROM_VIDPRISM"

    # 3. `--anonymous` overrides everything.
    cfg_anon = resolve_cookies(anonymous=True)
    assert cfg_anon.mode == "none"
    assert ytdlp_cookie_options(cfg_anon) == {}


def test_sync_policy_auto_respects_bili_cli_presence_and_existing_creds() -> None:
    nav_http = _mock_nav_client()
    cookies = {
        "SESSDATA": "SECRET_SESS_999",
        "bili_jct": "JCT_999",
        "DedeUserID": "10086",
        "buvid3": "B3_999",
        "buvid4": "B4_999",
    }

    # Case 1: bilibili-cli NOT installed -> auto must NOT create ~/.bilibili-cli!
    res1 = finalize_bilibili_login(cookies, ac_time_value="RT_999", sync_policy="auto", http_client=nav_http)
    assert res1["authenticated"] is True
    assert res1["bili_cli_sync"]["synced"] is False
    assert res1["bili_cli_sync"]["reason"] == "bili_cli_not_installed"
    assert not get_bili_cli_dir().exists()
    assert "sync-bili" in res1["tip"]
    # Secrets must NEVER appear in serialized report
    assert "SECRET_SESS_999" not in json.dumps(res1)

    # Case 2: user later installs bilibili-cli (dir exists without credential.json) -> status surfaces sync hint!
    get_bili_cli_dir().mkdir(parents=True, exist_ok=True)
    cfg = resolve_cookies()
    loaded, _ = load_domain_cookies(cfg, "bilibili.com")
    status_report = get_auth_status_report(cfg, loaded, http_client=nav_http)
    assert status_report["authenticated"] is True
    assert status_report["source"] == "managed"
    assert "bili_cli_sync_hint" in status_report
    assert "SECRET_SESS_999" not in json.dumps(status_report)

    # Running explicit `sync_managed_to_bili_cli` populates ~/.bilibili-cli/credential.json cleanly.
    sync_res = sync_managed_to_bili_cli()
    assert sync_res["synced"] is True
    written = read_bili_cli_credential()
    assert written is not None
    assert written["sessdata"] == "SECRET_SESS_999"
    assert written["ac_time_value"] == "RT_999"
    assert written["dedeuserid"] == "10086"

    # Case 3: auto sync when bilibili-cli ALREADY has credentials -> does NOT clobber!
    res3 = finalize_bilibili_login(
        {**cookies, "SESSDATA": "NEW_SESS_777"},
        sync_policy="auto",
        http_client=nav_http,
    )
    assert res3["bili_cli_sync"]["synced"] is False
    assert res3["bili_cli_sync"]["reason"] == "already_exists"
    assert read_bili_cli_credential()["sessdata"] == "SECRET_SESS_999"  # type: ignore[index]

    # Case 4: logout default keeps bilibili-cli credential, `--all` removes it too.
    out_default = logout_managed_auth(include_bili_cli=False)
    assert not get_managed_cookies_path().exists()
    assert out_default["bili_cli_still_present"] is True
    assert get_bili_cli_credential_path().is_file()

    out_all = logout_managed_auth(include_bili_cli=True)
    assert out_all["bili_cli_cleared"] is True
    assert not get_bili_cli_credential_path().exists()
    nav_http.close()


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


def test_import_cookies_file_and_cli_auth_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ext_cookie = tmp_path / "exported.txt"
    write_netscape_cookies(ext_cookie, {"SESSDATA": "IMP_SESS", "bili_jct": "IMP_JCT", "DedeUserID": "555"})

    nav_http = _mock_nav_client(valid=True, uid=555, uname="ImportedUP")
    try:
        res = import_cookies_from_file(ext_cookie, sync_policy="never", http_client=nav_http)
        assert res["authenticated"] is True
        assert res["account"]["uname"] == "ImportedUP"
    finally:
        nav_http.close()

    # Invalid cookie file without SESSDATA raises COOKIE_ERROR
    bad_cookie = tmp_path / "empty.txt"
    write_netscape_cookies(bad_cookie, {"OTHER": "val"}, domain=".example.com")
    with pytest.raises(VidprismError) as exc_info:
        import_cookies_from_file(bad_cookie, verify=False)
    assert exc_info.value.code == ErrorCode.COOKIE_ERROR

    # CLI auth status & logout roundtrip
    monkeypatch.setattr(
        "vidprism.auth.verification.verify_bilibili_cookies",
        lambda *a, **kw: {"valid": True, "uid": "555", "uname": "ImportedUP", "vip": False},
    )
    runner = CliRunner()
    r_status = runner.invoke(cli, ["auth", "status", "--json"])
    assert r_status.exit_code == 0
    st = json.loads(r_status.output)
    assert st["authenticated"] is True
    assert st["source"] == "managed"
    assert st["account"]["uname"] == "ImportedUP"

    r_logout = runner.invoke(cli, ["auth", "logout", "--json"])
    assert r_logout.exit_code == 0
    assert json.loads(r_logout.output)["logged_out"] is True


def test_info_warns_when_anonymous_bilibili_stream_capped_at_480p(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_extracted: dict[str, Any] = {
        "raw": {
            "title": "匿名480p封顶视频",
            "uploader": "UP",
            "duration": 180,
            "formats": [
                {"height": 480, "fps": 30, "vcodec": "avc1", "acodec": "none", "tbr": 800},
                {"vcodec": "none", "acodec": "mp4a", "ext": "m4a", "abr": 128},
            ],
            "subtitles": {},
            "automatic_captions": {},
        },
        "parts": None,
        "danmaku_url": None,
    }
    monkeypatch.setattr("vidprism.pipelines.info.extract_remote_info", lambda *a, **kw: fake_extracted)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/x/frontend/finger/spi":
            return httpx.Response(200, json={"code": 0, "data": {"b_3": "B3", "b_4": "B4"}})
        if request.url.path == "/x/web-interface/nav":
            return httpx.Response(
                200,
                json={
                    "code": -101,
                    "data": {
                        "wbi_img": {
                            "img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                            "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png",
                        }
                    },
                },
            )
        if request.url.path in {"/x/web-interface/wbi/view", "/x/web-interface/view"}:
            return httpx.Response(200, json={"code": 0, "data": {"aid": 1, "bvid": "BV1LOWRES001", "cid": 2}})
        if request.url.path == "/x/player/wbi/v2":
            return httpx.Response(200, json={"code": 0, "data": {"need_login_subtitle": False, "subtitle": {"subtitles": []}}})
        return httpx.Response(200, json={"code": 0, "data": {}})

    spec = resolve_target("BV1LOWRES001")
    http = httpx.Client(transport=httpx.MockTransport(handler))
    with BilibiliClient(http_client=http) as bili_client:
        res = run_info(
            spec,
            cookies=resolve_cookies(anonymous=True),
            comments_limit=0,
            include_danmaku=False,
            bili_client=bili_client,
        )

    assert any("480p" in w and "vidprism auth login" in w for w in res["warnings"])


def test_is_bili_cli_present_ignores_unrelated_bili_binary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
    monkeypatch.setattr("shutil.which", lambda name: "C:/fake/bili.cmd" if name == "bili" else None)

    # Unrelated `bili` binary (e.g. billion-context proxy or JS bundler) -> False
    monkeypatch.setattr(
        "vidprism.auth.bili_cli.subprocess.run",
        lambda *a, **kw: subprocess.CompletedProcess(
            args=a[0], returncode=0, stdout="bili 0.1.219 — billion-context proxy\n", stderr=""
        ),
    )
    assert is_bili_cli_present(env={}) is False

    # Genuine bilibili-cli -> True
    monkeypatch.setattr(
        "vidprism.auth.bili_cli.subprocess.run",
        lambda *a, **kw: subprocess.CompletedProcess(
            args=a[0], returncode=0, stdout="Usage: bili [OPTIONS]\n  A CLI for Bilibili\n", stderr=""
        ),
    )
    assert is_bili_cli_present(env={}) is True
