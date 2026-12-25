"""Online Bilibili account verification."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import httpx

API_ORIGIN = "https://api.bilibili.com"
NAV_PATH = "/x/web-interface/nav"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.bilibili.com/",
    "Accept-Language": "zh-CN,zh;q=0.9",
}


def verify_bilibili_cookies(
    cookies: Mapping[str, str],
    *,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Validate Bilibili cookies against `/x/web-interface/nav` without logging secret values."""
    if not cookies.get("SESSDATA"):
        return {"valid": False, "reason": "missing_sessdata"}

    cookie_header = "; ".join(f"{k}={v}" for k, v in cookies.items() if k and v)
    headers = {**HEADERS, "Cookie": cookie_header}
    owns = http_client is None
    client = http_client or httpx.Client(headers=HEADERS, timeout=10.0, follow_redirects=False)
    try:
        resp = client.get(API_ORIGIN + NAV_PATH, headers=headers)
        if resp.status_code != 200:
            return {"valid": None, "reason": f"http_{resp.status_code}"}
        payload = resp.json()
        code = payload.get("code")
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        if code == 0 and data.get("isLogin"):
            return {
                "valid": True,
                "uid": str(data.get("mid") or ""),
                "uname": str(data.get("uname") or ""),
                "vip": bool(data.get("vipStatus")),
            }
        if code == -101 or not data.get("isLogin"):
            return {"valid": False, "reason": "expired_or_invalid"}
        return {"valid": None, "reason": f"api_{code}"}
    except Exception as exc:
        return {"valid": None, "reason": f"network_error: {exc}"}
    finally:
        if owns:
            client.close()
