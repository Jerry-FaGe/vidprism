"""Read, convert and synchronize bilibili-cli credentials under the selected sync policy."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from ..errors import ErrorCode, ExitCode, VidprismError
from .storage import chmod_private, get_config_root, write_netscape_cookies

ENV_BILI_CLI_DIR_VAR = "VIDPRISM_BILI_CLI_DIR"
BILI_BRIDGE_COOKIES_NAME = "bili_cli_bridge.cookies.txt"
SyncPolicy = Literal["auto", "always", "never"]


def get_bili_cli_dir(env: Mapping[str, str] | None = None) -> Path:
    """Return bilibili-cli config directory (`~/.bilibili-cli`, overrideable for tests)."""
    environ = os.environ if env is None else env
    override = (environ.get(ENV_BILI_CLI_DIR_VAR) or "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return Path.home() / ".bilibili-cli"


def get_bili_cli_credential_path(env: Mapping[str, str] | None = None) -> Path:
    return get_bili_cli_dir(env) / "credential.json"


def is_bili_cli_present(env: Mapping[str, str] | None = None) -> bool:
    """Detect whether `jackwener/bilibili-cli` is installed (guards against unrelated `bili` binaries)."""
    if get_bili_cli_dir(env).is_dir():
        return True
    # Only probe PATH when not overridden to an isolated test path.
    environ = os.environ if env is None else env
    if (environ.get(ENV_BILI_CLI_DIR_VAR) or "").strip():
        return False
    bili_exe = shutil.which("bili")
    if not bili_exe:
        return False
    try:
        proc = subprocess.run(
            [bili_exe, "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3.0,
            check=False,
        )
        combined = f"{proc.stdout or ''}\n{proc.stderr or ''}".lower()
        return "bilibili" in combined
    except Exception:
        return False


def read_bili_cli_credential(env: Mapping[str, str] | None = None) -> dict[str, Any] | None:
    """Read `~/.bilibili-cli/credential.json` if present and containing a non-empty SESSDATA."""
    cred_path = get_bili_cli_credential_path(env)
    if not cred_path.is_file():
        return None
    try:
        data = json.loads(cred_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    sessdata = str(data.get("sessdata") or "").strip()
    if not sessdata:
        return None
    return data


def bili_cli_data_to_cookies(data: Mapping[str, Any]) -> dict[str, str]:
    """Convert `bilibili-cli` credential JSON dict to standard Bilibili HTTP cookie names."""
    mapping = {
        "sessdata": "SESSDATA",
        "bili_jct": "bili_jct",
        "buvid3": "buvid3",
        "buvid4": "buvid4",
        "dedeuserid": "DedeUserID",
    }
    out: dict[str, str] = {}
    for src_key, cookie_name in mapping.items():
        val = str(data.get(src_key) or "").strip()
        if val:
            out[cookie_name] = val
    return out


def materialize_bili_cli_netscape_file(env: Mapping[str, str] | None = None) -> Path | None:
    """Write a private Netscape bridge file from `~/.bilibili-cli/credential.json` for yt-dlp."""
    cred_path = get_bili_cli_credential_path(env)
    data = read_bili_cli_credential(env)
    if data is None:
        return None
    cookies = bili_cli_data_to_cookies(data)
    if "SESSDATA" not in cookies:
        return None

    bridge_path = get_config_root(env) / BILI_BRIDGE_COOKIES_NAME
    try:
        if bridge_path.is_file() and bridge_path.stat().st_mtime >= cred_path.stat().st_mtime:
            return bridge_path
    except OSError:
        pass
    return write_netscape_cookies(bridge_path, cookies)


def sync_credentials_to_bili_cli(
    cookies: Mapping[str, str],
    *,
    ac_time_value: str = "",
    force: bool = False,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Write Bilibili credentials to `~/.bilibili-cli/credential.json` in bilibili-cli's exact schema."""
    sessdata = str(cookies.get("SESSDATA") or "").strip()
    if not sessdata:
        raise VidprismError(
            "Cannot sync to bilibili-cli: missing SESSDATA cookie.",
            code=ErrorCode.AUTH_REQUIRED,
            component="auth",
            exit_code=ExitCode.RUNTIME_ERROR,
        )

    cred_path = get_bili_cli_credential_path(env)
    existing = read_bili_cli_credential(env)
    if existing is not None and not force:
        return {
            "synced": False,
            "reason": "already_exists",
            "path": str(cred_path),
            "note": "bilibili-cli already has saved credentials; pass --force (or --sync-bili) to overwrite.",
        }

    cred_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "sessdata": sessdata,
        "bili_jct": str(cookies.get("bili_jct") or "").strip(),
        "ac_time_value": ac_time_value or "",
        "buvid3": str(cookies.get("buvid3") or "").strip(),
        "buvid4": str(cookies.get("buvid4") or "").strip(),
        "dedeuserid": str(cookies.get("DedeUserID") or "").strip(),
        "saved_at": time.time(),
    }
    tmp = cred_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    chmod_private(tmp)
    tmp.replace(cred_path)
    chmod_private(cred_path)
    return {
        "synced": True,
        "path": str(cred_path),
    }


def apply_sync_policy(
    cookies: Mapping[str, str],
    *,
    ac_time_value: str,
    sync_policy: SyncPolicy,
    env: Mapping[str, str] | None = None,
) -> tuple[dict[str, Any], str | None]:
    """Apply `auto | always | never` sync behavior with bilibili-cli."""
    if sync_policy == "never":
        return {"synced": False, "reason": "disabled"}, None

    if sync_policy == "always":
        res = sync_credentials_to_bili_cli(
            cookies,
            ac_time_value=ac_time_value,
            force=True,
            env=env,
        )
        return res, None

    # Default `auto`: only sync if bilibili-cli is installed/present AND has no credential yet.
    if not is_bili_cli_present(env):
        tip = "Later, if you install bilibili-cli, run `vidprism auth sync-bili` to share this login without scanning again."
        return {"synced": False, "reason": "bili_cli_not_installed"}, tip

    existing = read_bili_cli_credential(env)
    if existing is not None:
        tip = "bilibili-cli already has saved credentials (kept unchanged). Run `vidprism auth sync-bili --force` to overwrite."
        return {
            "synced": False,
            "reason": "already_exists",
            "path": str(get_bili_cli_credential_path(env)),
        }, tip

    res = sync_credentials_to_bili_cli(
        cookies,
        ac_time_value=ac_time_value,
        force=False,
        env=env,
    )
    return res, None
