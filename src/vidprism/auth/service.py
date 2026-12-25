"""Application workflows for login, credential import, sync, logout and status."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import httpx

from ..errors import ErrorCode, ExitCode, VidprismError
from ..models import CookieConfig
from . import verification
from .bili_cli import (
    BILI_BRIDGE_COOKIES_NAME,
    SyncPolicy,
    apply_sync_policy,
    get_bili_cli_credential_path,
    is_bili_cli_present,
    read_bili_cli_credential,
    sync_credentials_to_bili_cli,
)
from .qr import discard_qr_image, poll_bilibili_qr_once
from .storage import (
    get_config_root,
    get_managed_cookies_path,
    get_managed_meta_path,
    load_netscape_domain_cookies,
    read_managed_meta,
    save_managed_auth,
)


def finalize_bilibili_login(
    cookies: Mapping[str, str],
    *,
    ac_time_value: str = "",
    sync_policy: SyncPolicy = "auto",
    qr_key: str | None = None,
    http_client: httpx.Client | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Validate, persist to managed cookies.txt, apply bilibili-cli sync policy, and clean QR PNG."""
    verify = verification.verify_bilibili_cookies(cookies, http_client=http_client)
    return _persist_login(
        cookies, verify, ac_time_value=ac_time_value, sync_policy=sync_policy, qr_key=qr_key, env=env
    )


def _persist_login(
    cookies: Mapping[str, str],
    account: Mapping[str, Any],
    *,
    sync_policy: SyncPolicy,
    env: Mapping[str, str] | None,
    ac_time_value: str = "",
    qr_key: str | None = None,
) -> dict[str, Any]:
    """Persist a completed login using the caller's verification result, if any."""
    saved_path = save_managed_auth(cookies, ac_time_value=ac_time_value, env=env)

    # Clean up temporary QR PNG if present.
    if qr_key:
        discard_qr_image(qr_key)

    sync_res, sync_tip = apply_sync_policy(
        cookies,
        ac_time_value=ac_time_value,
        sync_policy=sync_policy,
        env=env,
    )

    result: dict[str, Any] = {
        "authenticated": True,
        "state": "success",
        "source": "managed",
        "saved_path": str(saved_path),
        "account": {
            "uid": account.get("uid"),
            "uname": account.get("uname"),
            "vip": account.get("vip"),
            "verified": account.get("valid"),
        },
        "bili_cli_sync": sync_res,
    }
    if sync_tip:
        result["tip"] = sync_tip
    return result


def import_cookies_from_file(
    source_path: Path,
    *,
    sync_policy: SyncPolicy = "auto",
    verify: bool = True,
    http_client: httpx.Client | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Import a Netscape cookies.txt into vidprism's managed config directory."""
    resolved = source_path.expanduser().resolve()
    if not resolved.is_file():
        raise VidprismError(
            f"Cookie file not found: {resolved}",
            code=ErrorCode.COOKIE_ERROR,
            component="auth",
            exit_code=ExitCode.USAGE,
        )
    try:
        cookies = load_netscape_domain_cookies(resolved, "bilibili.com")
    except Exception as exc:
        raise VidprismError(
            f"Failed to parse Netscape cookie file '{resolved}': {exc}",
            code=ErrorCode.COOKIE_ERROR,
            component="auth",
            exit_code=ExitCode.USAGE,
        ) from exc

    if "SESSDATA" not in cookies:
        raise VidprismError(
            f"No Bilibili SESSDATA cookie found in '{resolved}'.",
            code=ErrorCode.COOKIE_ERROR,
            component="auth",
            exit_code=ExitCode.USAGE,
            fallback="Ensure you exported cookies while logged in to bilibili.com, or use `vidprism auth login`.",
        )

    check: dict[str, Any] = {}
    if verify:
        check = verification.verify_bilibili_cookies(cookies, http_client=http_client)
        if check.get("valid") is False:
            raise VidprismError(
                "Imported Bilibili cookies are invalid or expired.",
                code=ErrorCode.AUTH_REQUIRED,
                component="auth",
                exit_code=ExitCode.RUNTIME_ERROR,
                fallback="Re-export fresh cookies or use `vidprism auth login` to scan QR.",
            )

    return _persist_login(cookies, check, sync_policy=sync_policy, env=env)


def sync_managed_to_bili_cli(
    *,
    force: bool = False,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Sync vidprism's existing managed credentials to `~/.bilibili-cli/credential.json`."""
    managed_path = get_managed_cookies_path(env)
    if not managed_path.is_file():
        raise VidprismError(
            "No vidprism managed login found to sync.",
            code=ErrorCode.AUTH_REQUIRED,
            component="auth",
            exit_code=ExitCode.RUNTIME_ERROR,
            fallback="Run `vidprism auth login` first to sign in to Bilibili.",
        )
    cookies = load_netscape_domain_cookies(managed_path, "bilibili.com")
    meta = read_managed_meta(env)
    return sync_credentials_to_bili_cli(
        cookies,
        ac_time_value=str(meta.get("ac_time_value") or ""),
        force=force,
        env=env,
    )


def logout_managed_auth(
    *,
    include_bili_cli: bool = False,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Remove vidprism managed credentials (and optionally bilibili-cli credentials)."""
    removed: list[str] = []
    for p in (
        get_managed_cookies_path(env),
        get_managed_meta_path(env),
        get_config_root(env) / BILI_BRIDGE_COOKIES_NAME,
    ):
        if p.is_file():
            p.unlink(missing_ok=True)
            removed.append(str(p))

    bili_cred = get_bili_cli_credential_path(env)
    bili_removed = False
    if include_bili_cli and bili_cred.is_file():
        bili_cred.unlink(missing_ok=True)
        removed.append(str(bili_cred))
        bili_removed = True

    bili_still_present = bili_cred.is_file()
    result: dict[str, Any] = {
        "logged_out": True,
        "removed_files": removed,
        "bili_cli_cleared": bili_removed,
        "bili_cli_still_present": bili_still_present,
    }
    if bili_still_present:
        result["note"] = (
            "bilibili-cli credentials still exist and will be reused by vidprism unless you pass "
            "--anonymous or run `vidprism auth logout --all`."
        )
    return result


def get_auth_status_report(
    cookie_config: CookieConfig,
    cookies_dict: Mapping[str, str],
    *,
    http_client: httpx.Client | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build structured auth status report (never exposes raw secret cookie values)."""
    managed_exists = get_managed_cookies_path(env).is_file()
    bili_present = is_bili_cli_present(env)
    bili_cred_exists = read_bili_cli_credential(env) is not None

    report: dict[str, Any] = {
        "authenticated": False,
        "source": "anonymous" if cookie_config.mode == "none" else cookie_config.mode,
        "managed_cookies_exists": managed_exists,
        "bili_cli_present": bili_present,
        "bili_cli_credential_exists": bili_cred_exists,
    }

    if cookie_config.file_path is not None:
        report["credential_path"] = str(cookie_config.file_path)
    elif cookie_config.browser:
        report["browser"] = cookie_config.browser

    if cookie_config.active and cookies_dict.get("SESSDATA"):
        check = verification.verify_bilibili_cookies(cookies_dict, http_client=http_client)
        report["valid"] = check.get("valid")
        if check.get("valid") is True:
            report["authenticated"] = True
            report["account"] = {
                "uid": check.get("uid"),
                "uname": check.get("uname"),
                "vip": check.get("vip"),
            }
        elif check.get("valid") is False:
            report["reason"] = check.get("reason")
            report["hint"] = "Saved credentials appear expired; run `vidprism auth login` to refresh."
        else:
            report["reason"] = check.get("reason")
    else:
        report["hint"] = (
            "Running anonymously (most features work without login). "
            "Run `vidprism auth login` to unlock Bilibili AI/CC subtitles, full hot comments, and higher quality."
        )

    # Proactive post-install bilibili-cli sync hint!
    if managed_exists and bili_present and not bili_cred_exists:
        report["bili_cli_sync_hint"] = (
            "bilibili-cli is installed without saved credentials; run `vidprism auth sync-bili` "
            "to reuse your vidprism login without scanning QR again."
        )

    return report


def poll_login(
    qr_key: str,
    *,
    sync_policy: SyncPolicy,
    timeout: int | None = None,
    on_scanned: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Poll once for chat clients or wait for confirmation with an optional scan notification."""
    deadline = None if timeout is None else time.monotonic() + max(10, timeout)
    while deadline is None or time.monotonic() < deadline:
        result = poll_bilibili_qr_once(qr_key)
        state = result["state"]
        if state == "success":
            return finalize_bilibili_login(
                result["cookies"],
                ac_time_value=result.get("ac_time_value", ""),
                sync_policy=sync_policy,
                qr_key=qr_key,
            )
        if state == "expired":
            raise VidprismError(
                result["message"],
                code=ErrorCode.AUTH_REQUIRED,
                component="auth",
                exit_code=ExitCode.RUNTIME_ERROR,
                fallback=(
                    "Run `vidprism auth login --no-wait` to generate a fresh QR code."
                    if timeout is None
                    else "Run `vidprism auth login` again to generate a fresh QR code."
                ),
            )
        if deadline is None:
            return {
                "authenticated": False,
                "state": state,
                "qrcode_key": qr_key,
                "message": result["message"],
            }
        if state == "scanned" and on_scanned is not None:
            on_scanned()
            on_scanned = None
        time.sleep(2.0)

    raise VidprismError(
        f"Bilibili QR login timed out after {timeout}s.",
        code=ErrorCode.AUTH_REQUIRED,
        component="auth",
        exit_code=ExitCode.RUNTIME_ERROR,
        fallback="Re-run `vidprism auth login` or use `--no-wait` + `--poll <key>` in agent chats.",
    )
