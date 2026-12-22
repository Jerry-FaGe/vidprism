"""Safe, opt-in cookie resolution with managed auth & bilibili-cli credential reuse."""

from __future__ import annotations

import http.cookiejar
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .auth import (
    bili_cli_data_to_cookies,
    get_bili_cli_credential_path,
    get_managed_cookies_path,
    load_netscape_domain_cookies,
    materialize_bili_cli_netscape_file,
    read_bili_cli_credential,
)
from .errors import DegradedItem, ErrorCode, ExitCode, VidprismError
from .models import CookieConfig

ENV_COOKIES_VAR = "VIDPRISM_COOKIES"
ENV_ANONYMOUS_VAR = "VIDPRISM_ANONYMOUS"


def resolve_cookies(
    cookies_file: str | Path | None = None,
    cookies_from_browser: str | None = None,
    *,
    anonymous: bool = False,
    env: Mapping[str, str] | None = None,
) -> CookieConfig:
    """Resolve cookie configuration in strict priority order:
    1. `--anonymous` / `VIDPRISM_ANONYMOUS=1` -> force anonymous mode
    2. Explicit `--cookies <path>`
    3. `VIDPRISM_COOKIES` environment variable
    4. Explicit `--cookies-from-browser <browser>`
    5. Managed `vidprism` credentials (`<user_config_dir>/vidprism/cookies.txt`)
    6. Existing `bilibili-cli` credentials (`~/.bilibili-cli/credential.json`)
    7. Anonymous mode (never probes browser databases by default)
    """
    environ = os.environ if env is None else env

    if anonymous or (environ.get(ENV_ANONYMOUS_VAR) or "").strip().lower() in {"1", "true", "yes"}:
        return CookieConfig(mode="none")

    if cookies_file:
        path = Path(cookies_file).expanduser().resolve()
        if not path.is_file():
            raise VidprismError(
                f"Cookie file not found: {path}",
                code=ErrorCode.COOKIE_ERROR,
                component="cookies",
                exit_code=ExitCode.USAGE,
                fallback="Provide a valid Netscape cookies.txt path, or run `vidprism auth login`.",
            )
        return CookieConfig(mode="file", file_path=path)

    env_path_raw = (environ.get(ENV_COOKIES_VAR) or "").strip()
    if env_path_raw:
        path = Path(env_path_raw).expanduser().resolve()
        if not path.is_file():
            raise VidprismError(
                f"{ENV_COOKIES_VAR} points to a non-existent file: {path}",
                code=ErrorCode.COOKIE_ERROR,
                component="cookies",
                exit_code=ExitCode.USAGE,
                fallback=f"Fix or unset {ENV_COOKIES_VAR}, or pass --cookies explicitly.",
            )
        return CookieConfig(mode="env_file", file_path=path)

    if cookies_from_browser:
        browser = cookies_from_browser.strip()
        if not browser:
            raise VidprismError(
                "Empty browser name passed to --cookies-from-browser.",
                code=ErrorCode.COOKIE_ERROR,
                component="cookies",
                exit_code=ExitCode.USAGE,
            )
        return CookieConfig(mode="browser", browser=browser)

    managed_path = get_managed_cookies_path(environ)
    if managed_path.is_file() and managed_path.stat().st_size > 0:
        return CookieConfig(mode="managed", file_path=managed_path)

    if read_bili_cli_credential(environ) is not None:
        return CookieConfig(mode="bilibili_cli", file_path=get_bili_cli_credential_path(environ))

    return CookieConfig(mode="none")


def load_domain_cookies(
    config: CookieConfig,
    domain_suffix: str = "bilibili.com",
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[dict[str, str], DegradedItem | None]:
    """Load cookies matching `domain_suffix` for direct HTTP calls (e.g. Bilibili API).

    Returns `(cookies_dict, optional_degraded_item)` so browser decryption issues degrade gracefully.
    """
    if config.mode == "none":
        return {}, None

    suffix = domain_suffix.lower().lstrip(".")

    if config.mode in {"file", "env_file", "managed"} and config.file_path is not None:
        try:
            return load_netscape_domain_cookies(config.file_path, suffix), None
        except Exception as exc:
            return {}, DegradedItem(
                component="cookies",
                code=ErrorCode.COOKIE_ERROR,
                message=f"Failed to parse Netscape cookie file '{config.file_path}': {exc}",
                fallback="Re-run `vidprism auth login` or export standard Netscape cookies.txt.",
            )

    if config.mode == "bilibili_cli":
        if suffix != "bilibili.com" and not suffix.endswith(".bilibili.com"):
            return {}, None
        data = read_bili_cli_credential(env)
        if data is None:
            return {}, None
        return bili_cli_data_to_cookies(data), None

    if config.mode == "browser" and config.browser:
        try:
            from yt_dlp.cookies import extract_cookies_from_browser

            jar = extract_cookies_from_browser(config.browser)
            return _extract_from_jar(jar, suffix), None
        except Exception as exc:
            return {}, DegradedItem(
                component="cookies",
                code=ErrorCode.COOKIE_ERROR,
                message=f"Could not read cookies from browser '{config.browser}': {exc}",
                fallback="Run `vidprism auth login` (QR code) or pass --cookies <cookies.txt>.",
            )

    return {}, None


def _extract_from_jar(jar: http.cookiejar.CookieJar, suffix: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for cookie in jar:
        domain = (cookie.domain or "").lower().lstrip(".")
        if domain == suffix or domain.endswith("." + suffix):
            if cookie.name and cookie.value is not None:
                result[cookie.name] = cookie.value
    return result


def ytdlp_cookie_options(
    config: CookieConfig,
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build yt-dlp options dict for the resolved cookie strategy."""
    if config.mode in {"file", "env_file", "managed"} and config.file_path is not None:
        return {"cookiefile": str(config.file_path)}
    if config.mode == "bilibili_cli":
        bridge = materialize_bili_cli_netscape_file(env)
        if bridge is not None:
            return {"cookiefile": str(bridge)}
        return {}
    if config.mode == "browser" and config.browser:
        parts = [p for p in config.browser.split(":", 1) if p]
        return {"cookiesfrombrowser": tuple(parts)}
    return {}
