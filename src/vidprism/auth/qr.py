"""Generate and poll official Bilibili QR sessions."""

from __future__ import annotations

import io
import re
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import qrcode

from ..cache import get_cache_root
from ..errors import ErrorCode, ExitCode, VidprismError
from .verification import API_ORIGIN, HEADERS

SPI_PATH = "/x/frontend/finger/spi"
PASSPORT_ORIGIN = "https://passport.bilibili.com"
QR_GENERATE_PATH = "/x/passport-login/web/qrcode/generate"
QR_POLL_PATH = "/x/passport-login/web/qrcode/poll"
BILI_COOKIE_NAMES = ("SESSDATA", "bili_jct", "DedeUserID", "DedeUserID__ckMd5", "buvid3", "buvid4")
_QRCODE_KEY_RE = re.compile(r"^[A-Za-z0-9]{16,128}$")
_DEVICE_COOKIE_RE = re.compile(r"^[A-Za-z0-9._~+/=-]{1,512}$")


def _fetch_device_cookies(client: httpx.Client) -> dict[str, str]:
    try:
        resp = client.get(API_ORIGIN + SPI_PATH, headers=HEADERS)
        if resp.status_code != 200:
            return {}
        data = resp.json().get("data") or {}
        out: dict[str, str] = {}
        b3 = data.get("b_3")
        b4 = data.get("b_4")
        if isinstance(b3, str) and _DEVICE_COOKIE_RE.match(b3):
            out["buvid3"] = b3
        if isinstance(b4, str) and _DEVICE_COOKIE_RE.match(b4):
            out["buvid4"] = b4
        return out
    except Exception:
        return {}


def _qr_auth_dir() -> Path:
    d = get_cache_root() / "_auth"
    d.mkdir(parents=True, exist_ok=True)
    return d


def start_bilibili_qr_login(
    *,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Generate a Bilibili Web QR login session, rendering both terminal ASCII and a local PNG."""
    owns = http_client is None
    client = http_client or httpx.Client(headers=HEADERS, timeout=10.0, follow_redirects=False)
    try:
        resp = client.get(PASSPORT_ORIGIN + QR_GENERATE_PATH, headers=HEADERS)
        if resp.status_code != 200:
            raise VidprismError(
                f"Bilibili QR generation failed (HTTP {resp.status_code}).",
                code=ErrorCode.NETWORK_ERROR,
                component="auth",
                exit_code=ExitCode.RUNTIME_ERROR,
            )
        payload = resp.json()
        if payload.get("code") != 0 or not isinstance(payload.get("data"), dict):
            raise VidprismError(
                f"Bilibili QR generation returned error code {payload.get('code')}.",
                code=ErrorCode.NETWORK_ERROR,
                component="auth",
                exit_code=ExitCode.RUNTIME_ERROR,
            )
        data = payload["data"]
        qrcode_key = str(data.get("qrcode_key") or "")
        url = str(data.get("url") or "")
        if not _QRCODE_KEY_RE.match(qrcode_key):
            raise VidprismError(
                "Malformed qrcode_key returned by Bilibili passport API.",
                code=ErrorCode.NETWORK_ERROR,
                component="auth",
                exit_code=ExitCode.RUNTIME_ERROR,
            )
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.hostname not in {"account.bilibili.com", "passport.bilibili.com"}
            or parsed.fragment
            or parse_qs(parsed.query).get("qrcode_key") != [qrcode_key]
        ):
            raise VidprismError(
                "Unexpected Bilibili QR login URL.",
                code=ErrorCode.NETWORK_ERROR,
                component="auth",
                exit_code=ExitCode.RUNTIME_ERROR,
            )
    except VidprismError:
        raise
    except Exception as exc:
        raise VidprismError(
            f"Failed to contact Bilibili QR login service: {exc}",
            code=ErrorCode.NETWORK_ERROR,
            component="auth",
            exit_code=ExitCode.RUNTIME_ERROR,
        ) from exc
    finally:
        if owns:
            client.close()

    qr = qrcode.QRCode(border=2, box_size=8)
    qr.add_data(url)
    qr.make(fit=True)

    qr_png_path = _qr_auth_dir() / f"bili_qr_{qrcode_key[:8]}.png"
    img = qr.make_image(fill_color="black", back_color="white")
    img.save(str(qr_png_path))

    buf = io.StringIO()
    qr.print_ascii(out=buf, invert=True)
    qr_ascii = buf.getvalue()

    return {
        "qrcode_key": qrcode_key,
        "qr_url": url,
        "qr_image_path": str(qr_png_path),
        "qr_ascii": qr_ascii,
        "expires_in": 180,
    }


def poll_bilibili_qr_once(
    qrcode_key: str,
    *,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Poll Bilibili Web QR status once. Returns state in `{waiting, scanned, expired, success}`."""
    if not _QRCODE_KEY_RE.match((qrcode_key or "").strip()):
        raise VidprismError(
            "Invalid qrcode_key format.",
            code=ErrorCode.INVALID_ARGUMENT,
            component="auth",
            exit_code=ExitCode.USAGE,
        )

    owns = http_client is None
    client = http_client or httpx.Client(headers=HEADERS, timeout=10.0, follow_redirects=False)
    try:
        resp = client.get(
            PASSPORT_ORIGIN + QR_POLL_PATH,
            params={"qrcode_key": qrcode_key},
            headers=HEADERS,
        )
        if resp.status_code != 200:
            raise VidprismError(
                f"Bilibili QR poll failed (HTTP {resp.status_code}).",
                code=ErrorCode.NETWORK_ERROR,
                component="auth",
                exit_code=ExitCode.RUNTIME_ERROR,
            )
        payload = resp.json()
        if payload.get("code") != 0 or not isinstance(payload.get("data"), dict):
            raise VidprismError(
                f"Bilibili QR poll returned unexpected code {payload.get('code')}.",
                code=ErrorCode.NETWORK_ERROR,
                component="auth",
                exit_code=ExitCode.RUNTIME_ERROR,
            )
        data = payload["data"]
        status_code = data.get("code")
        if status_code == 86101:
            return {"state": "waiting", "message": "Waiting for scan with the Bilibili mobile app."}
        if status_code == 86090:
            return {"state": "scanned", "message": "QR code scanned; please tap Confirm on your phone."}
        if status_code == 86038:
            return {
                "state": "expired",
                "message": "QR code expired; run `vidprism auth login` to generate a new one.",
            }
        if status_code != 0:
            raise VidprismError(
                f"Bilibili QR login returned status code {status_code}: {data.get('message') or ''}",
                code=ErrorCode.AUTH_REQUIRED,
                component="auth",
                exit_code=ExitCode.RUNTIME_ERROR,
            )

        # Success! Collect cookies from Set-Cookie headers, falling back to redirect URL query params.
        cookies: dict[str, str] = {}
        for c in resp.cookies.jar:
            if c.name in BILI_COOKIE_NAMES and c.value:
                cookies[c.name] = c.value

        if not {"SESSDATA", "bili_jct"}.issubset(cookies):
            parsed = urlsplit(str(data.get("url") or ""))
            if parsed.scheme == "https" and (parsed.hostname or "").endswith(
                ("bilibili.com", "biligame.com")
            ):
                for k, vals in parse_qs(parsed.query).items():
                    if k in BILI_COOKIE_NAMES and vals and vals[0]:
                        cookies.setdefault(k, vals[0])

        if "SESSDATA" not in cookies:
            raise VidprismError(
                "Bilibili login succeeded but did not return SESSDATA cookie.",
                code=ErrorCode.AUTH_REQUIRED,
                component="auth",
                exit_code=ExitCode.RUNTIME_ERROR,
            )

        # Fill official buvid3/buvid4 device cookies if not already present.
        if "buvid3" not in cookies:
            for k, v in _fetch_device_cookies(client).items():
                cookies.setdefault(k, v)

        return {
            "state": "success",
            "cookies": cookies,
            "ac_time_value": str(data.get("refresh_token") or "").strip(),
        }
    except VidprismError:
        raise
    except Exception as exc:
        raise VidprismError(
            f"Failed while polling Bilibili QR status: {exc}",
            code=ErrorCode.NETWORK_ERROR,
            component="auth",
            exit_code=ExitCode.RUNTIME_ERROR,
        ) from exc
    finally:
        if owns:
            client.close()


def discard_qr_image(qr_key: str) -> None:
    try:
        (_qr_auth_dir() / f"bili_qr_{qr_key[:8]}.png").unlink(missing_ok=True)
    except OSError:
        pass
