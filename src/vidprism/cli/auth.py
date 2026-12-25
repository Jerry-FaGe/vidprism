"""Authentication commands and terminal QR presentation."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import click

from ..auth import (
    SyncPolicy,
    get_auth_status_report,
    import_cookies_from_file,
    logout_managed_auth,
    start_bilibili_qr_login,
    sync_managed_to_bili_cli,
)
from ..auth.service import poll_login
from ..cookies import load_domain_cookies, resolve_cookies
from ..errors import ErrorCode, ExitCode, VidprismError
from ..models import build_envelope
from .common import common_output_options, run_structured


@click.group("auth")
def auth_group() -> None:
    """Manage optional Bilibili login and credential interop with bilibili-cli."""


def _resolve_sync_policy(sync_bili: bool | None) -> SyncPolicy:
    if sync_bili is True:
        return "always"
    if sync_bili is False:
        return "never"
    return "auto"


@auth_group.command("status")
@click.option(
    "--cookies",
    "cookies_file",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Inspect a specific Netscape cookies.txt file.",
)
@click.option(
    "--cookies-from-browser", type=str, default=None, help="Inspect cookies from a specific browser."
)
@click.option("--anonymous", is_flag=True, default=False, help="Check status with anonymous mode forced.")
@common_output_options
@run_structured("auth")
def auth_status_cmd(
    cookies_file: Path | None,
    cookies_from_browser: str | None,
    anonymous: bool,
    as_json: bool,
    as_yaml: bool,
    verbose: bool,
) -> dict[str, Any]:
    """Check current authentication source, account validity, and bilibili-cli sync status."""
    del as_json, as_yaml, verbose
    cookie_cfg = resolve_cookies(cookies_file, cookies_from_browser, anonymous=anonymous)
    cookies_dict, cookie_deg = load_domain_cookies(cookie_cfg, "bilibili.com")
    report = get_auth_status_report(cookie_cfg, cookies_dict)
    degraded = [cookie_deg] if cookie_deg is not None else []
    return build_envelope(
        "auth",
        status="partial" if degraded else "ok",
        payload={"action": "status", **report},
        degraded=degraded,
    )


@auth_group.command("login")
@click.option(
    "--no-wait",
    is_flag=True,
    default=False,
    help="Generate QR PNG + qrcode_key and exit immediately (ideal for AI agent chats).",
)
@click.option(
    "--poll",
    "poll_key",
    type=str,
    default=None,
    help="Poll an existing qrcode_key returned by `vidprism auth login --no-wait`.",
)
@click.option(
    "--timeout",
    type=int,
    default=180,
    show_default=True,
    help="Maximum seconds to wait for QR scan in interactive mode.",
)
@click.option(
    "--sync-bili/--no-sync-bili",
    "sync_bili",
    default=None,
    help="Sync login to ~/.bilibili-cli/credential.json (default: auto when bilibili-cli is installed without credentials).",
)
@common_output_options
@run_structured("auth")
def auth_login_cmd(
    no_wait: bool,
    poll_key: str | None,
    timeout: int,
    sync_bili: bool | None,
    as_json: bool,
    as_yaml: bool,
    verbose: bool,
) -> dict[str, Any]:
    """Sign in to Bilibili via official Web QR code (optional; unlocks subtitles, full comments, and higher quality)."""
    del as_json, as_yaml, verbose
    if no_wait and poll_key:
        raise VidprismError(
            "Cannot combine --no-wait and --poll.",
            code=ErrorCode.INVALID_ARGUMENT,
            component="auth",
            exit_code=ExitCode.USAGE,
        )
    sync_policy = _resolve_sync_policy(sync_bili)

    if poll_key:
        key = poll_key.strip()
        result = poll_login(key, sync_policy=sync_policy)
        if not result["authenticated"]:
            result["next_command"] = f"vidprism auth login --poll {key}"
        return build_envelope(
            "auth",
            status="ok" if result["authenticated"] else "partial",
            payload={"action": "login", **result},
        )

    # Generate QR session.
    started = start_bilibili_qr_login()

    # Non-blocking step 1: return PNG path & qrcode_key immediately for Agent UI display.
    if no_wait:
        return build_envelope(
            "auth",
            status="ok",
            payload={
                "action": "login",
                "authenticated": False,
                "state": "pending",
                "qrcode_key": started["qrcode_key"],
                "qr_image_path": started["qr_image_path"],
                "qr_url": started["qr_url"],
                "expires_in": started["expires_in"],
                "next_command": f"vidprism auth login --poll {started['qrcode_key']}",
                "instruction": "Scan the QR code with the Bilibili mobile app, confirm login, then run next_command.",
            },
        )

    # Interactive terminal mode: render QR on stderr (stdout stays strictly structured YAML/JSON).
    sys.stderr.write("\nScan this QR code with the Bilibili mobile app to sign in:\n")
    sys.stderr.write(started["qr_ascii"] + "\n")
    sys.stderr.write(f"QR image also saved to: {started['qr_image_path']}\n")
    sys.stderr.flush()

    def announce_scan() -> None:
        sys.stderr.write("QR scanned! Please tap Confirm on your phone...\n")
        sys.stderr.flush()

    result = poll_login(
        started["qrcode_key"],
        sync_policy=sync_policy,
        timeout=timeout,
        on_scanned=announce_scan,
    )
    return build_envelope("auth", status="ok", payload={"action": "login", **result})


@auth_group.command("import")
@click.argument("cookies_file", type=click.Path(dir_okay=False, path_type=Path))
@click.option(
    "--sync-bili/--no-sync-bili",
    "sync_bili",
    default=None,
    help="Sync imported cookies to ~/.bilibili-cli/credential.json (default: auto).",
)
@click.option(
    "--no-verify", is_flag=True, default=False, help="Skip online verification against Bilibili nav API."
)
@common_output_options
@run_structured("auth")
def auth_import_cmd(
    cookies_file: Path,
    sync_bili: bool | None,
    no_verify: bool,
    as_json: bool,
    as_yaml: bool,
    verbose: bool,
) -> dict[str, Any]:
    """Import a Netscape cookies.txt file into vidprism's managed config directory."""
    del as_json, as_yaml, verbose
    sync_policy = _resolve_sync_policy(sync_bili)
    result = import_cookies_from_file(
        cookies_file,
        sync_policy=sync_policy,
        verify=not no_verify,
    )
    return build_envelope("auth", status="ok", payload={"action": "import", **result})


@auth_group.command("sync-bili")
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Overwrite existing ~/.bilibili-cli/credential.json if present.",
)
@common_output_options
@run_structured("auth")
def auth_sync_bili_cmd(
    force: bool,
    as_json: bool,
    as_yaml: bool,
    verbose: bool,
) -> dict[str, Any]:
    """Sync vidprism's saved Bilibili login to ~/.bilibili-cli/credential.json for bilibili-cli reuse."""
    del as_json, as_yaml, verbose
    result = sync_managed_to_bili_cli(force=force)
    return build_envelope("auth", status="ok", payload={"action": "sync-bili", **result})


@auth_group.command("logout")
@click.option(
    "--all",
    "include_bili",
    is_flag=True,
    default=False,
    help="Also delete ~/.bilibili-cli/credential.json if present.",
)
@common_output_options
@run_structured("auth")
def auth_logout_cmd(
    include_bili: bool,
    as_json: bool,
    as_yaml: bool,
    verbose: bool,
) -> dict[str, Any]:
    """Clear vidprism's managed login credentials."""
    del as_json, as_yaml, verbose
    result = logout_managed_auth(include_bili_cli=include_bili)
    return build_envelope("auth", status="ok", payload={"action": "logout", **result})
