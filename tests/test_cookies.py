"""Unit tests for safe cookie priority chain and Netscape cookie parsing."""

from __future__ import annotations

from pathlib import Path

import pytest

from vidprism.cookies import ENV_COOKIES_VAR, load_domain_cookies, resolve_cookies, ytdlp_cookie_options
from vidprism.errors import ErrorCode, VidprismError


def _write_netscape_cookies(path: Path) -> None:
    path.write_text(
        "# Netscape HTTP Cookie File\n"
        ".bilibili.com\tTRUE\t/\tFALSE\t2147483647\tSESSDATA\tabc123\n"
        ".bilibili.com\tTRUE\t/\tFALSE\t2147483647\tbili_jct\tcsrf456\n"
        ".example.com\tTRUE\t/\tFALSE\t2147483647\tOTHER\tignoreme\n",
        encoding="utf-8",
    )


def test_cookie_priority_chain(tmp_path: Path) -> None:
    cli_cookie = tmp_path / "cli.txt"
    env_cookie = tmp_path / "env.txt"
    _write_netscape_cookies(cli_cookie)
    _write_netscape_cookies(env_cookie)

    # 1. Explicit --cookies wins over env and browser
    c1 = resolve_cookies(
        cookies_file=cli_cookie,
        cookies_from_browser="chrome",
        env={ENV_COOKIES_VAR: str(env_cookie)},
    )
    assert c1.mode == "file"
    assert c1.file_path == cli_cookie.resolve()

    # 2. VIDPRISM_COOKIES wins over browser
    c2 = resolve_cookies(cookies_from_browser="chrome", env={ENV_COOKIES_VAR: str(env_cookie)})
    assert c2.mode == "env_file"
    assert c2.file_path == env_cookie.resolve()

    # 3. Explicit browser opt-in
    c3 = resolve_cookies(cookies_from_browser="firefox", env={})
    assert c3.mode == "browser"
    assert c3.browser == "firefox"
    assert ytdlp_cookie_options(c3) == {"cookiesfrombrowser": ("firefox",)}

    # 4. Default is strictly anonymous
    c4 = resolve_cookies(env={})
    assert c4.mode == "none"
    assert not c4.active
    assert ytdlp_cookie_options(c4) == {}


def test_load_domain_cookies_filters_domains(tmp_path: Path) -> None:
    cookie_file = tmp_path / "cookies.txt"
    _write_netscape_cookies(cookie_file)
    cfg = resolve_cookies(cookies_file=cookie_file, env={})

    bili_cookies, degraded = load_domain_cookies(cfg, "bilibili.com")
    assert degraded is None
    assert bili_cookies == {"SESSDATA": "abc123", "bili_jct": "csrf456"}
    assert "OTHER" not in bili_cookies


def test_missing_cookie_file_raises() -> None:
    with pytest.raises(VidprismError) as exc_info:
        resolve_cookies(cookies_file="/nonexistent/cookies.txt", env={})
    assert exc_info.value.code == ErrorCode.COOKIE_ERROR
