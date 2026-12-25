"""Discovery of complete source downloads."""

from __future__ import annotations

from pathlib import Path

from vidprism.cache import (
    find_cached_source,
    get_video_cache_dir,
    is_intermediate_download_file,
)


def test_find_cached_source_ignores_dash_fragments_and_vonly(isolated_cache_dir: Path) -> None:
    d = get_video_cache_dir("bili_BV1TESTFRAG0")
    src_dir = d / "source"
    src_dir.mkdir(parents=True, exist_ok=True)

    # Leftover yt-dlp DASH split-track fragments & partial files must be ignored.
    for toxic in (
        "video_h720.f30064.mp4",
        "video_h720.f30280.m4a",
        "video_h720.f140-drc.m4a",
        "video_h720.mp4.part",
        "video_h720.mp4.ytdl",
        "vonly_h720.mp4",
    ):
        (src_dir / toxic).write_bytes(b"data" * 100)

    assert is_intermediate_download_file("video_h720.f30064.mp4") is True
    assert is_intermediate_download_file("video_h720.f140-drc.m4a") is True
    assert is_intermediate_download_file("video_h720.mp4") is False

    # `watch` (`kind="video"`) must NOT match DASH fragments or `vonly_` files.
    assert find_cached_source(d, "video") is None
    # `frames` (`kind="vonly"`) finds its isolated pure-video cache.
    assert find_cached_source(d, "vonly") == src_dir / "vonly_h720.mp4"

    # Once a completed merged video_h720.mp4 exists, `kind="video"` resolves to it.
    merged = src_dir / "video_h720.mp4"
    merged.write_bytes(b"merged" * 100)
    assert find_cached_source(d, "video") == merged
