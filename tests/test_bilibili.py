"""Unit tests for Bilibili WBI signing, danmaku XML peak summary, hot comments, and graceful degradation."""

from __future__ import annotations

import json

import httpx
import pytest

from vidprism.errors import ErrorCode
from vidprism.providers.bilibili import BilibiliClient, summarize_danmaku_xml, wbi_sign


def test_wbi_sign_deterministic() -> None:
    query = wbi_sign({"bvid": "BV1SvUTzGEzD", "cid": 12345}, "ea1db124af3c7062474693fa704f4ff8", timestamp=1700000000)
    assert "bvid=BV1SvUTzGEzD" in query
    assert "cid=12345" in query
    assert "wts=1700000000" in query
    assert "&w_rid=" in query


def test_summarize_danmaku_xml_peaks_and_keywords() -> None:
    xml_body = """<?xml version="1.0" encoding="UTF-8"?>
<i>
  <d p="10.2,1,25,16777215,1700000000,0,u1,1">前方高能</d>
  <d p="12.5,1,25,16777215,1700000001,0,u2,2">前方高能</d>
  <d p="14.0,1,25,16777215,1700000002,0,u3,3">哈哈哈哈</d>
  <d p="92.0,1,25,16777215,1700000003,0,u4,4">神转场</d>
  <d p="95.0,1,25,16777215,1700000004,0,u5,5">神转场</d>
  <d p="97.5,1,25,16777215,1700000005,0,u6,6">泪目</d>
  <d p="98.0,1,25,16777215,1700000006,0,u7,7">神转场</d>
  <d p="99.0,1,25,16777215,1700000007,0,u8,8">泪目</d>
</i>
"""
    summary = summarize_danmaku_xml(xml_body, bucket_sec=15, max_peaks=3)
    assert summary["total_fetched"] == 8
    assert "神转场" in summary["top_keywords"]
    assert "前方高能" in summary["top_keywords"]
    assert "哈哈哈哈" not in summary["top_keywords"]  # stop phrase filtered
    assert len(summary["high_energy_peaks"]) == 2
    assert summary["high_energy_peaks"][1]["density"] == 5
    assert summary["high_energy_peaks"][1]["samples"][0] == "神转场"


def test_summarize_danmaku_xml_normalizes_keyword_casing_and_whitespace() -> None:
    xml_body = """<?xml version="1.0" encoding="UTF-8"?>
<i>
  <d p="10.0,1,25,16777215,1700000000,0,u1,1">kksk</d>
  <d p="11.0,1,25,16777215,1700000001,0,u2,2">Kksk!</d>
  <d p="12.0,1,25,16777215,1700000002,0,u3,3">KKsK</d>
  <d p="13.0,1,25,16777215,1700000003,0,u4,4">kksk</d>
  <d p="14.0,1,25,16777215,1700000004,0,u5,5">GPT  太强了</d>
  <d p="15.0,1,25,16777215,1700000005,0,u6,6">gpt 太强了！</d>
  <d p="16.0,1,25,16777215,1700000006,0,u7,7">aAaAa</d>
  <d p="17.0,1,25,16777215,1700000007,0,u8,8">aAaAa</d>
</i>
"""
    summary = summarize_danmaku_xml(xml_body, bucket_sec=15, max_peaks=2, max_keywords=5)
    assert summary["total_fetched"] == 8
    # kksk / Kksk / KKsK collapse into a single keyword slot displaying the dominant form `kksk`.
    assert summary["top_keywords"] == ["kksk", "gpt 太强了"]
    # Peak samples keep original danmaku phrasing.
    assert "kksk" in summary["high_energy_peaks"][0]["samples"]


def _mock_nav_response() -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "code": -101,
            "data": {
                "wbi_img": {
                    "img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                    "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png",
                }
            },
        },
    )


def test_bilibili_client_hot_comments_success_with_spi_and_wbi() -> None:
    seen_cookies: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/x/frontend/finger/spi":
            return httpx.Response(200, json={"code": 0, "data": {"b_3": "DEV3_ABC", "b_4": "DEV4_XYZ"}})
        if request.url.path == "/x/web-interface/nav":
            seen_cookies.append(request.headers.get("cookie", ""))
            return _mock_nav_response()
        if request.url.path == "/x/v2/reply/wbi/main":
            seen_cookies.append(request.headers.get("cookie", ""))
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "top": {
                            "upper": {
                                "member": {"uname": "UPTester", "mid": 999},
                                "like": 1200,
                                "content": {"message": "置顶说明：纯手工制作"},
                            }
                        },
                        "replies": [
                            {
                                "member": {"uname": "ViewerA", "mid": 111},
                                "like": 888,
                                "content": {"message": "这个转场太神了"},
                            }
                        ],
                    },
                },
            )
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    with BilibiliClient(http_client=http) as client:
        res = client.fetch_hot_comments(aid=123456, up_mid=999, limit=5)

    assert res.degraded is None
    assert res.pinned_comment is not None
    assert res.pinned_comment["is_up"] is True
    assert res.pinned_comment["likes"] == 1200
    assert len(res.hot_comments) == 1
    assert res.hot_comments[0]["author"] == "ViewerA"
    assert res.note is not None  # anonymous preview note
    assert any("buvid3=DEV3_ABC" in hdr for hdr in seen_cookies)


def test_bilibili_fallback_comments_sorted_and_drops_zero_like_spam() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/x/frontend/finger/spi":
            return httpx.Response(200, json={"code": 0, "data": {"b_3": "DEV3", "b_4": "DEV4"}})
        if request.url.path == "/x/web-interface/nav":
            return _mock_nav_response()
        if request.url.path == "/x/v2/reply/wbi/main":
            return httpx.Response(200, json={"code": -352, "message": "risk"})
        if request.url.path == "/x/v2/reply":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "replies": [
                            {"member": {"uname": "Low"}, "like": 9, "content": {"message": "普通评论"}},
                            {"member": {"uname": "SpamAd"}, "like": 0, "content": {"message": "0赞广告贴"}},
                            {"member": {"uname": "Top"}, "like": 27, "content": {"message": "高赞热评"}},
                        ]
                    },
                },
            )
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    with BilibiliClient(http_client=http) as client:
        res = client.fetch_hot_comments(aid=123456, limit=5)

    assert res.degraded is None
    assert res.used_fallback is True
    assert res.note is not None and "fallback" in res.note.lower()
    # Sorted descending by likes, 0-like ad dropped because positively liked comments exist
    assert [c["likes"] for c in res.hot_comments] == [27, 9]
    assert res.hot_comments[0]["author"] == "Top"


def test_bilibili_client_rate_limit_degrades_gracefully() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/x/frontend/finger/spi":
            return httpx.Response(200, json={"code": 0, "data": {"b_3": "DEV3", "b_4": "DEV4"}})
        if request.url.path == "/x/web-interface/nav":
            return _mock_nav_response()
        if request.url.path in {"/x/v2/reply/wbi/main", "/x/v2/reply"}:
            return httpx.Response(200, content=json.dumps({"code": -352, "message": "risk"}).encode())
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    with BilibiliClient(http_client=http) as client:
        res = client.fetch_hot_comments(aid=123456, limit=5)

    assert res.pinned_comment is None
    assert res.hot_comments == []
    assert res.degraded is not None
    assert res.degraded.component == "bilibili_comments"
    assert res.degraded.code == ErrorCode.RATE_LIMITED
    assert res.degraded.fallback is not None


@pytest.mark.parametrize("code", [-101, -401])
def test_bilibili_client_auth_required_degrades_gracefully(code: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/x/frontend/finger/spi":
            return httpx.Response(200, json={"code": 0, "data": {"b_3": "DEV3", "b_4": "DEV4"}})
        if request.url.path == "/x/web-interface/nav":
            return _mock_nav_response()
        return httpx.Response(200, json={"code": code, "message": "auth"})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    with BilibiliClient(http_client=http) as client:
        res = client.fetch_hot_comments(aid=123456, limit=3)

    assert res.degraded is not None
    assert res.degraded.code == ErrorCode.AUTH_REQUIRED


def test_bilibili_pinned_comment_nested_replies_prioritize_up_and_cap_three() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/x/frontend/finger/spi":
            return httpx.Response(200, json={"code": 0, "data": {"b_3": "DEV3", "b_4": "DEV4"}})
        if request.url.path == "/x/web-interface/nav":
            return _mock_nav_response()
        if request.url.path == "/x/v2/reply/wbi/main":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "top": {
                            "upper": {
                                "member": {"uname": "UPMaker", "mid": 999},
                                "like": 500,
                                "content": {"message": "置顶原评"},
                                "replies": [
                                    {"member": {"uname": "Fan1", "mid": 10}, "like": 50, "content": {"message": "普通回复A"}},
                                    {"member": {"uname": "UPMaker", "mid": 999}, "like": 12, "content": {"message": "UP主追评：用的是minimax"}},
                                    {"member": {"uname": "Fan2", "mid": 11}, "like": 120, "content": {"message": "高赞回复B"}},
                                    {"member": {"uname": "Fan3", "mid": 12}, "like": 5, "content": {"message": "低赞回复C"}},
                                ],
                            }
                        },
                        "replies": [],
                    },
                },
            )
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    with BilibiliClient(http_client=http) as client:
        res = client.fetch_hot_comments(aid=123456, up_mid=999, limit=5)

    assert res.pinned_comment is not None
    assert "replies" in res.pinned_comment
    subs = res.pinned_comment["replies"]
    assert len(subs) == 3
    # UP author's follow-up comes first even with fewer likes than Fan2
    assert subs[0]["is_up"] is True
    assert "minimax" in subs[0]["text"]
    assert [s["likes"] for s in subs[1:]] == [120, 50]


def test_bilibili_fetch_player_info_returns_view_points() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/x/frontend/finger/spi":
            return httpx.Response(200, json={"code": 0, "data": {"b_3": "DEV3", "b_4": "DEV4"}})
        if request.url.path == "/x/web-interface/nav":
            return _mock_nav_response()
        if request.url.path == "/x/player/wbi/v2":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "need_login_subtitle": True,
                        "subtitle": {"subtitles": []},
                        "view_points": [
                            {"type": 2, "from": 0, "to": 65, "content": "开场"},
                            {"type": 2, "from": 65, "to": 180, "content": "正片高潮"},
                        ],
                    },
                },
            )
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    with BilibiliClient(http_client=http) as client:
        player = client.fetch_player_info("BV1TEST00001", 777)

    assert player.need_login_subtitle is True
    assert len(player.view_points) == 2
    assert player.view_points[1]["content"] == "正片高潮"
