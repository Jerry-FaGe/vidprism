"""Shared auth test helpers."""

from __future__ import annotations

import httpx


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
