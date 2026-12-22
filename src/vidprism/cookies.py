"""Safe, opt-in cookie resolution following vidprism's strict privacy priority chain."""

from __future__ import annotations

import http.cookiejar
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .errors import DegradedItem, ErrorCode, ExitCode, VidprismError
from .models import CookieConfig

ENV_COOKIES_VAR = "VIDPRISM_COOKIES"


def resolve_cookies(
    cookies_file: str | Path | None = None,
    cookies_from_browser: str | None = None,
    env: Mapping[str, str] | None = None,
) -> CookieConfig:
    """Resolve cookie configuration in strict priority order:
    1. Explicit `--cookies <path>`
    2. `VIDPRISM_COOKIES` environment variable
    3. Explicit `--cookies-from-browser <browser>`
    4. Anonymous mode (never probes browser databases by default)
    """
    environ = os.environ if env is None else env

    if cookies_file:
        path = Path(cookies_file).expanduser().resolve()
        if not path.is_file():
            raise VidprismError(
                f"Cookie file not found: {path}",
                code=ErrorCode.COOKIE_ERROR,
                component="cookies",
                exit_code=ExitCode.USAGE,
                fallback="Provide a valid Netscape cookies.txt path, or omit --cookies to run anonymously.",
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

    return CookieConfig(mode="none")


def load_domain_cookies(
    config: CookieConfig,
    domain_suffix: str = "bilibili.com",
) -> tuple[dict[str, str], DegradedItem | None]:
    """Load cookies matching `domain_suffix` for direct HTTP calls (e.g. Bilibili API).

    Returns `(cookies_dict, optional_degraded_item)` so browser decryption issues degrade gracefully.
    """
    if config.mode == "none":
        return {}, None

    suffix = domain_suffix.lower().lstrip(".")

    if config.mode in {"file", "env_file"} and config.file_path is not None:
        jar = http.cookiejar.MozillaCookieJar()
        try:
            jar.load(str(config.file_path), ignore_discard=True, ignore_expires=True)
        except Exception as exc:
            return {}, DegradedItem(
                component="cookies",
                code=ErrorCode.COOKIE_ERROR,
                message=f"Failed to parse Netscape cookie file '{config.file_path}': {exc}",
                fallback="Export cookies in standard Netscape cookies.txt format, or run anonymously.",
            )
        return _extract_from_jar(jar, suffix), None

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
                fallback="Export a Netscape cookies.txt file and pass --cookies <path>, or omit browser cookies to run anonymously.",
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


def ytdlp_cookie_options(config: CookieConfig) -> dict[str, Any]:
    """Build yt-dlp options dict for the resolved cookie strategy."""
    if config.mode in {"file", "env_file"} and config.file_path is not None:
        return {"cookiefile": str(config.file_path)}
    if config.mode == "browser" and config.browser:
        # yt-dlp expects a tuple like ("chrome",) or ("chrome", "Default") if profile given via browser:profile.
        parts = [p for p in config.browser.split(":", 1) if p]
        return {"cookiesfrombrowser": tuple(parts)}
    return {}
