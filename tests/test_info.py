"""Unit tests for Shelf 0 (`info`) and `clean` across local files, mocked Bilibili, and missing ffmpeg."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from click.testing import CliRunner

from vidprism.cli import cli
from vidprism.cookies import CookieConfig, resolve_cookies
from vidprism.errors import ErrorCode
from vidprism.media_tools import MediaTools
from vidprism.pipelines.info import run_info
from vidprism.providers.bilibili import BilibiliClient
from vidprism.target import resolve_target


def test_info_local_video_full_and_degraded_without_ffmpeg(sample_multiscene_mp4: Path) -> None:
    spec = resolve_target(str(sample_multiscene_mp4))

    # Full local info with ffmpeg available
    res = run_info(spec, cookies=CookieConfig())
    assert res["status"] == "ok"
    assert res["command"] == "info"
    assert res["metadata"]["resolution"] == "640x360"
    assert res["metadata"]["duration_sec"] == pytest.approx(12.0, abs=0.6)
    assert res["budget_hints"]["duration_bucket"] == "short"
    assert res["budget_hints"]["long_video_guardrail"] is False

    # Degraded local info when ffmpeg is missing (must still succeed cleanly!)
    missing_tools = MediaTools(ffmpeg_path=None, ffprobe_path=None, ffmpeg_source="missing")
    deg_res = run_info(spec, cookies=CookieConfig(), tools=missing_tools)
    assert deg_res["status"] == "partial"
    assert deg_res["budget_hints"]["ffmpeg_available"] is False
    assert any(item["code"] == ErrorCode.FFMPEG_MISSING for item in deg_res["degraded"])


def test_info_bilibili_mocked_enrichment_and_subtitle_caching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_extracted: dict[str, Any] = {
        "raw": {
            "title": "测试短片标题",
            "uploader": "测试UP",
            "uploader_id": "42",
            "upload_date": "20260315",
            "duration": 243,
            "width": 1920,
            "height": 1080,
            "fps": 60,
            "description": "简介内容",
            "tags": ["动画", "二创"],
            "view_count": 50000,
            "like_count": 4000,
            "formats": [
                {"height": 1080, "fps": 60, "vcodec": "avc1", "acodec": "none", "tbr": 3800},
                {"height": 720, "fps": 30, "vcodec": "avc1", "acodec": "none", "tbr": 1200},
                {"vcodec": "none", "acodec": "mp4a", "ext": "m4a", "abr": 128},
            ],
            "subtitles": {},
            "automatic_captions": {},
        },
        "parts": None,
        "danmaku_url": "https://comment.bilibili.com/777.xml",
    }
    monkeypatch.setattr("vidprism.pipelines.info.extract_remote_info", lambda *a, **kw: fake_extracted)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/x/frontend/finger/spi":
            return httpx.Response(200, json={"code": 0, "data": {"b_3": "B3", "b_4": "B4"}})
        if request.url.path == "/x/web-interface/nav":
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
        if request.url.path in {"/x/web-interface/wbi/view", "/x/web-interface/view"}:
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "aid": 98765,
                        "bvid": "BV1SvUTzGEzD",
                        "cid": 777,
                        "pic": "http://i2.hdslb.com/bfs/archive/demo_cover.jpg",
                        "owner": {"mid": 42, "name": "测试UP"},
                        "stat": {
                            "view": 51000,
                            "like": 4200,
                            "coin": 666,
                            "favorite": 1234,
                            "share": 321,
                            "reply": 88,
                            "danmaku": 120,
                        },
                        "pages": [{"page": 1, "cid": 777, "part": "正片", "duration": 243}],
                    },
                },
            )
        if request.url.path == "/x/player/wbi/v2":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "need_login_subtitle": False,
                        "subtitle": {"subtitles": []},
                        "view_points": [
                            {"type": 2, "from": 0, "to": 90, "content": "铺垫"},
                            {"type": 2, "from": 90, "to": 243, "content": "告别"},
                        ],
                    },
                },
            )
        if request.url.path == "/x/v2/reply/wbi/main":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "top": None,
                        "replies": [
                            {
                                "member": {"uname": "观众1", "mid": 100},
                                "like": 250,
                                "content": {"message": "神中神"},
                            }
                        ],
                    },
                },
            )
        if request.url.host == "comment.bilibili.com":
            return httpx.Response(
                200,
                text='<i><d p="65.0,1,25,16777215,0,0,1,1">泪目</d><d p="66.0,1,25,16777215,0,0,2,2">泪目</d></i>',
            )
        return httpx.Response(404)

    spec = resolve_target("BV1SvUTzGEzD")
    http = httpx.Client(transport=httpx.MockTransport(handler))
    with BilibiliClient(http_client=http) as bili_client:
        res = run_info(spec, cookies=CookieConfig(), bili_client=bili_client)

    assert res["status"] == "ok"
    assert res["metadata"]["title"] == "测试短片标题"
    assert res["metadata"]["thumbnail"] == "https://i2.hdslb.com/bfs/archive/demo_cover.jpg"
    assert res["metadata"]["stats"]["coins"] == 666
    assert res["metadata"]["stats"]["favorites"] == 1234
    assert res["metadata"]["stats"]["shares"] == 321
    assert res["metadata"]["stats"]["comments"] == 88
    assert res["chapters"] == [
        {"title": "铺垫", "start_sec": 0, "start_hms": "00:00", "end_hms": "01:30"},
        {"title": "告别", "start_sec": 90, "start_hms": "01:30", "end_hms": "04:03"},
    ]
    assert res["subtitles"]["available"] is False
    assert res["subtitles"]["login_required"] is False
    assert "auth_note" not in res["subtitles"]
    assert res["community"]["hot_comments"][0]["text"] == "神中神"
    assert res["community"]["danmaku_summary"]["total_fetched"] == 2
    assert res["community"]["danmaku_summary"]["top_keywords"] == ["泪目"]
    assert res["budget_hints"]["duration_bucket"] == "short"


def test_info_generic_chapters_truncation_and_thumbnail(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_chapters = [
        {"start_time": i * 30, "end_time": (i + 1) * 30, "title": f"Chapter {i + 1}"}
        for i in range(35)
    ]
    fake_extracted: dict[str, Any] = {
        "raw": {
            "title": "Long Lecture",
            "uploader": "Prof",
            "duration": 1050,
            "thumbnail": "https://i.ytimg.com/vi/abc/maxresdefault.jpg",
            "chapters": fake_chapters,
            "formats": [],
            "subtitles": {},
            "automatic_captions": {},
        },
        "parts": None,
        "danmaku_url": None,
    }
    monkeypatch.setattr("vidprism.pipelines.info.extract_remote_info", lambda *a, **kw: fake_extracted)

    spec = resolve_target("https://youtu.be/dQw4w9WgXcQ")
    res = run_info(spec, cookies=CookieConfig())

    assert res["metadata"]["thumbnail"] == "https://i.ytimg.com/vi/abc/maxresdefault.jpg"
    assert len(res["chapters"]) == 30
    assert res["chapters_truncated"] is True
    assert res["chapters"][0] == {"title": "Chapter 1", "start_sec": 0, "start_hms": "00:00", "end_hms": "00:30"}


def test_info_bilibili_login_required_subtitle_signal(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_extracted: dict[str, Any] = {
        "raw": {
            "title": "有字幕但需登录的视频",
            "uploader": "UP",
            "duration": 105,
            "formats": [],
            "subtitles": {},
            "automatic_captions": {},
        },
        "parts": None,
        "danmaku_url": None,
    }
    monkeypatch.setattr("vidprism.pipelines.info.extract_remote_info", lambda *a, **kw: fake_extracted)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/x/frontend/finger/spi":
            return httpx.Response(200, json={"code": 0, "data": {"b_3": "B3", "b_4": "B4"}})
        if request.url.path == "/x/web-interface/nav":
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
        if request.url.path in {"/x/web-interface/wbi/view", "/x/web-interface/view"}:
            return httpx.Response(
                200,
                json={"code": 0, "data": {"aid": 123, "bvid": "BV176W46PE7c", "cid": 456, "pages": []}},
            )
        if request.url.path == "/x/player/wbi/v2":
            return httpx.Response(
                200,
                json={"code": 0, "data": {"need_login_subtitle": True, "subtitle": {"subtitles": []}}},
            )
        return httpx.Response(200, json={"code": 0, "data": {}})

    spec = resolve_target("BV176W46PE7c")
    http = httpx.Client(transport=httpx.MockTransport(handler))
    with BilibiliClient(http_client=http) as bili_client:
        res = run_info(
            spec,
            cookies=CookieConfig(),
            comments_limit=0,
            include_danmaku=False,
            bili_client=bili_client,
        )

    assert res["subtitles"]["available"] is False
    assert res["subtitles"]["login_required"] is True
    assert "auth_note" in res["subtitles"]
    assert "login is required" in res["subtitles"]["auth_note"]


def test_cli_info_and_clean_yaml_json(sample_multiscene_mp4: Path) -> None:
    runner = CliRunner()
    res = runner.invoke(cli, ["info", str(sample_multiscene_mp4)])
    assert res.exit_code == 0
    parsed = yaml.safe_load(res.output)
    assert parsed["status"] == "ok"
    assert parsed["command"] == "info"

    res_json = runner.invoke(cli, ["clean", "--dry-run", "--json"])
    assert res_json.exit_code == 0
    cleaned_dry = json.loads(res_json.output)
    assert cleaned_dry["removed_count"] == 1
    assert cleaned_dry["dry_run"] is True

    res_clean = runner.invoke(cli, ["clean", "--json"])
    assert res_clean.exit_code == 0
    cleaned = json.loads(res_clean.output)
    assert cleaned["removed_count"] == 1
    assert cleaned["remaining_count"] == 0


def test_info_warns_when_anonymous_bilibili_stream_capped_at_480p(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_extracted: dict[str, Any] = {
        "raw": {
            "title": "匿名480p封顶视频",
            "uploader": "UP",
            "duration": 180,
            "formats": [
                {"height": 480, "fps": 30, "vcodec": "avc1", "acodec": "none", "tbr": 800},
                {"vcodec": "none", "acodec": "mp4a", "ext": "m4a", "abr": 128},
            ],
            "subtitles": {},
            "automatic_captions": {},
        },
        "parts": None,
        "danmaku_url": None,
    }
    monkeypatch.setattr("vidprism.pipelines.info.extract_remote_info", lambda *a, **kw: fake_extracted)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/x/frontend/finger/spi":
            return httpx.Response(200, json={"code": 0, "data": {"b_3": "B3", "b_4": "B4"}})
        if request.url.path == "/x/web-interface/nav":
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
        if request.url.path in {"/x/web-interface/wbi/view", "/x/web-interface/view"}:
            return httpx.Response(200, json={"code": 0, "data": {"aid": 1, "bvid": "BV1LOWRES001", "cid": 2}})
        if request.url.path == "/x/player/wbi/v2":
            return httpx.Response(
                200, json={"code": 0, "data": {"need_login_subtitle": False, "subtitle": {"subtitles": []}}}
            )
        return httpx.Response(200, json={"code": 0, "data": {}})

    spec = resolve_target("BV1LOWRES001")
    http = httpx.Client(transport=httpx.MockTransport(handler))
    with BilibiliClient(http_client=http) as bili_client:
        res = run_info(
            spec,
            cookies=resolve_cookies(anonymous=True),
            comments_limit=0,
            include_danmaku=False,
            bili_client=bili_client,
        )

    assert any("480p" in w and "vidprism auth login" in w for w in res["warnings"])
