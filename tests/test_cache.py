"""Unit tests for user cache directory isolation, inspection, and cleanup."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from vidprism.cache import (
    CACHE_SCHEMA_VERSION,
    clean_cache,
    clip_cache_tag,
    find_cached_source,
    get_video_cache_dir,
    is_intermediate_download_file,
    list_cache_entries,
    touch_cache_meta,
)
from vidprism.models import ClipRange, SourceInfo


@pytest.mark.parametrize(
    ("clip", "expected"),
    [
        (None, "full"),
        (ClipRange(0.0, 10.0), "0s-10s"),
        (ClipRange(83.5, 85.5), "83p5s-85p5s"),
        (ClipRange(84.5, 86.5), "84p5s-86p5s"),
        (ClipRange(83.05, 83.5), "83p05s-83p5s"),
        (ClipRange(83.005, None), "83p005s-end"),
        (ClipRange(59.9999, 60.0), "60s-60s"),
    ],
)
def test_clip_cache_tag_millisecond_accurate_and_dot_free(clip: ClipRange | None, expected: str) -> None:
    tag = clip_cache_tag(clip)
    assert tag == expected
    assert "." not in tag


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


def test_cache_lifecycle_and_clean_filters(isolated_cache_dir: Path) -> None:
    src_old = SourceInfo(input="BV1OLD000001", kind="bilibili", canonical_id="bili_BV1OLD000001")
    src_new = SourceInfo(input="BV1NEW000002", kind="bilibili", canonical_id="bili_BV1NEW000002")

    d_old = get_video_cache_dir(src_old.canonical_id)
    d_new = get_video_cache_dir(src_new.canonical_id)
    (d_old / "watch.mp4").write_bytes(b"x" * 2048)
    (d_new / "watch.mp4").write_bytes(b"y" * 4096)

    touch_cache_meta(d_old, src_old)
    touch_cache_meta(d_new, src_new)

    # Backdate old entry to 10 days ago and verify schema version is recorded
    meta_path = d_old / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["cache_schema_version"] == CACHE_SCHEMA_VERSION
    meta["last_used_at"] = time.time() - 10 * 86400
    meta_path.write_text(json.dumps(meta), encoding="utf-8")

    entries = list_cache_entries(isolated_cache_dir)
    assert len(entries) == 2

    # Dry run older-than 5 days should only match old entry without deleting
    dry = clean_cache(cache_root=isolated_cache_dir, older_than_days=5, dry_run=True)
    assert dry["removed_count"] == 1
    assert dry["remaining_count"] == 1
    assert d_old.exists()

    # Actual older-than 5 days removes only old entry
    res = clean_cache(cache_root=isolated_cache_dir, older_than_days=5, dry_run=False)
    assert res["removed_count"] == 1
    assert not d_old.exists()
    assert d_new.exists()

    # Clean remaining all
    res_all = clean_cache(cache_root=isolated_cache_dir, dry_run=False)
    assert res_all["removed_count"] == 1
    assert res_all["remaining_count"] == 0
    assert not d_new.exists()
