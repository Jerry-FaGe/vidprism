"""Credential selection, sync policy and bilibili-cli detection."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from vidprism.auth import (
    finalize_bilibili_login,
    get_auth_status_report,
    get_bili_cli_credential_path,
    get_bili_cli_dir,
    get_managed_cookies_path,
    is_bili_cli_present,
    load_netscape_domain_cookies,
    logout_managed_auth,
    read_bili_cli_credential,
    sync_managed_to_bili_cli,
    write_netscape_cookies,
)
from vidprism.cookies import load_domain_cookies, resolve_cookies, ytdlp_cookie_options

from .helpers import _mock_nav_client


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
