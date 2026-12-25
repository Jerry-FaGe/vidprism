"""Playback timestamps for remote clips, nonzero PTS and transport streams."""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

from vidprism.cookies import CookieConfig
from vidprism.models import ClipRange
from vidprism.pipelines.frames import (
    run_frames,
)
from vidprism.target import resolve_target


def test_frames_remote_range_applied_preserves_original_timestamps(
    sample_multiscene_mp4: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Simulate remote `yt-dlp --download-sections` returning a 12s clip starting at original 02:00 (120s).
    monkeypatch.setattr(
        "vidprism.pipelines.frames.source.acquire_video",
        lambda *a, **kw: (sample_multiscene_mp4, True),
    )
    spec = resolve_target("BV1RANGEOFF0")
    res = run_frames(
        spec,
        cookies=CookieConfig(),
        grid="2x2",
        max_sheets=1,
        clip_range=ClipRange(start_sec=120.0, end_sec=132.0),
    )
    assert res["status"] == "ok"
    sheet = res["sheets"][0]
    assert sheet["time_range"].startswith("02:00-")
    for fr in sheet["frames"]:
        assert 120.0 <= fr["time_sec"] <= 132.5


@pytest.mark.parametrize("offset", [0, 0.5, 1, 2, "ts"])
def test_frames_nonzero_start_pts_and_mpegts_match_playback_timeline(
    sample_multiscene_mp4: Path,
    tmp_path: Path,
    offset: float | str,
) -> None:
    from vidprism.media_tools import detect_media_tools, run_ffmpeg

    tools = detect_media_tools()
    if not tools.ffmpeg_available:
        pytest.skip("Requires FFmpeg")

    dst = tmp_path / (f"video_{offset}.ts" if offset == "ts" else f"video_{offset}.mkv")
    extra_opts = [] if offset == "ts" else ["-output_ts_offset", str(offset)]
    run_ffmpeg(
        ["-y", "-i", str(sample_multiscene_mp4), "-map", "0:v:0", "-c", "copy", *extra_opts, str(dst)],
        tools,
    )
    spec = resolve_target(str(dst))
    out_dir = tmp_path / f"out_{offset}"

    def _sheet_colors(res: dict[str, object]) -> str:
        sheets = res["sheets"]
        assert isinstance(sheets, list)
        with Image.open(sheets[0]["path"]) as im:
            pts = [
                im.getpixel((102 + (i % 5) * 198, 100 + (i // 5) * 114))
                for i in range(len(sheets[0]["frames"]))
            ]
        return "".join("RGB"[rgb.index(max(rgb))] for rgb in pts)

    cold = run_frames(
        spec,
        cookies=CookieConfig(),
        out_dir=out_dir,
        grid="5x2",
        tile_width=192,
        max_sheets=1,
        img_format="png",
        fps=10.0,
        clip_range=ClipRange(start_sec=3.0, end_sec=4.0),
    )
    warm = run_frames(
        spec,
        cookies=CookieConfig(),
        out_dir=out_dir,
        grid="5x2",
        tile_width=192,
        max_sheets=1,
        img_format="png",
        fps=10.0,
        clip_range=ClipRange(start_sec=3.0, end_sec=4.0),
    )
    assert cold["cached"] is False and warm["cached"] is True
    assert _sheet_colors(cold) == "G" * 10
    assert _sheet_colors(warm) == "G" * 10


@pytest.mark.parametrize("rate", [24, 30, 60])
def test_frames_interior_second_half_open_sampling_count(
    sample_multiscene_mp4: Path,
    tmp_path: Path,
    rate: int,
) -> None:
    spec = resolve_target(str(sample_multiscene_mp4))
    res = run_frames(
        spec,
        cookies=CookieConfig(),
        out_dir=tmp_path / f"interior_{rate}",
        grid="10x6",
        max_sheets=1,
        tile_width=120,
        fps=float(rate),
        clip_range=ClipRange(start_sec=2.0, end_sec=3.0),
    )
    sheet_frames = res["sheets"][0]["frames"]
    assert len(sheet_frames) == rate
    assert sheet_frames[-1]["time_sec"] == pytest.approx(3.0 - 1.0 / rate, abs=0.001)
