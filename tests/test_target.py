"""Unit tests for target normalization (Bilibili, short links, YouTube, generic URL, local)."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from vidprism.errors import ErrorCode, VidprismError
from vidprism.target import resolve_target


def test_resolve_bare_bvid_and_part() -> None:
    spec = resolve_target("BV1SvUTzGEzD")
    assert spec.source.kind == "bilibili"
    assert spec.source.bvid == "BV1SvUTzGEzD"
    assert spec.source.canonical_id == "bili_BV1SvUTzGEzD"
    assert spec.source.url == "https://www.bilibili.com/video/BV1SvUTzGEzD"

    spec_p2 = resolve_target("bv1SvUTzGEzD", part=2)
    assert spec_p2.source.bvid == "BV1SvUTzGEzD"
    assert spec_p2.source.canonical_id == "bili_BV1SvUTzGEzD_p2"
    assert spec_p2.source.url == "https://www.bilibili.com/video/BV1SvUTzGEzD?p=2"


def test_resolve_bilibili_url_with_lang_prefix_and_query_part() -> None:
    spec = resolve_target("https://www.bilibili.com/zh-Hans/video/BV1SvUTzGEzD/?p=3&vd_source=abc")
    assert spec.source.kind == "bilibili"
    assert spec.source.part == 3
    assert spec.source.canonical_id == "bili_BV1SvUTzGEzD_p3"

    # Explicit --part overrides query string ?p=
    spec_override = resolve_target("https://www.bilibili.com/video/BV1SvUTzGEzD/?p=3", part=1)
    assert spec_override.source.part == 1
    assert spec_override.source.canonical_id == "bili_BV1SvUTzGEzD"


def test_resolve_b23_short_link_expansion() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "b23.tv":
            return httpx.Response(
                302,
                headers={"Location": "https://www.bilibili.com/video/BV1SvUTzGEzD?p=2"},
            )
        return httpx.Response(200, text="ok")

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    try:
        spec = resolve_target("https://b23.tv/abc123", http_client=client)
    finally:
        client.close()

    assert spec.source.kind == "bilibili"
    assert spec.source.bvid == "BV1SvUTzGEzD"
    assert spec.source.part == 2
    assert spec.source.canonical_id == "bili_BV1SvUTzGEzD_p2"


def test_resolve_youtube_and_generic_urls() -> None:
    yt = resolve_target("https://youtu.be/dQw4w9WgXcQ?t=10")
    assert yt.source.kind == "youtube"
    assert yt.source.canonical_id == "yt_dQw4w9WgXcQ"

    gen = resolve_target("https://example.com/watch/12345")
    assert gen.source.kind == "generic"
    assert gen.source.canonical_id.startswith("example_")


def test_resolve_local_file_and_cache_invalidation(tmp_path: Path) -> None:
    video = tmp_path / "My Clip.mp4"
    video.write_bytes(b"fake-mp4-v1")

    spec1 = resolve_target(str(video))
    assert spec1.source.kind == "local"
    assert spec1.local_path == video.resolve()
    assert spec1.source.canonical_id.startswith("local_my_clip_")

    # Updating file contents changes fingerprint -> fresh canonical_id
    video.write_bytes(b"fake-mp4-v2-longer")
    spec2 = resolve_target(str(video))
    assert spec2.source.canonical_id != spec1.source.canonical_id


def test_resolve_missing_local_file_raises() -> None:
    with pytest.raises(VidprismError) as exc_info:
        resolve_target("./does_not_exist_12345.mp4")
    assert exc_info.value.code == ErrorCode.NOT_FOUND
