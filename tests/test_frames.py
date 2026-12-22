"""Unit tests for Shelf 3 (`frames`): scene detection, flexible grids, uniform fallback, and `--at` zoom."""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

from vidprism.cookies import CookieConfig
from vidprism.errors import ErrorCode, ExitCode, VidprismError
from vidprism.media_tools import MediaTools
from vidprism.models import ClipRange
from vidprism.pipelines.frames import (
    _GUTTER,
    compute_desired_frame_count,
    default_tile_width,
    run_frames,
    select_hybrid_timestamps,
)
from vidprism.target import resolve_target


def test_default_tile_width_keeps_sheet_within_2048px() -> None:
    for cols in range(1, 11):
        tw = default_tile_width(cols)
        assert tw % 2 == 0
        canvas_w = _GUTTER + cols * (tw + _GUTTER)
        assert canvas_w <= 2048


def test_select_hybrid_timestamps_scene_and_gap_filling() -> None:
    # Scene cuts concentrated early -> uniform fallback fills second half gaps;
    # default settle_sec=0.85 shifts scene timestamps forward cleanly without breaking ordering.
    frames, strategy = select_hybrid_timestamps(0.0, 100.0, [10.0, 20.0, 30.0], desired_frames=9)
    assert strategy == "scene_hybrid"
    assert len(frames) == 9
    scene_frames = [f for f in frames if f.source == "scene"]
    assert len(scene_frames) == 3
    assert scene_frames[0].time_sec == pytest.approx(10.85)
    assert any(f.source == "uniform" for f in frames)
    assert [f.time_sec for f in frames] == sorted(f.time_sec for f in frames)

    # Zero settle_sec keeps raw cut timestamp; display_offset shifts reported time_sec only.
    offset_frames, _ = select_hybrid_timestamps(
        0.0, 40.0, [10.0, 25.0], desired_frames=4, settle_sec=0.0, display_offset=120.0
    )
    scene_off = [f for f in offset_frames if f.source == "scene"]
    assert scene_off[0].file_seek_sec == pytest.approx(10.0)
    assert scene_off[0].time_sec == pytest.approx(130.0)

    # Zero scene cuts -> pure uniform_fallback
    static_frames, static_strat = select_hybrid_timestamps(0.0, 60.0, [], desired_frames=6)
    assert static_strat == "uniform_fallback"
    assert len(static_frames) == 6


def test_compute_desired_frame_count_flexible_grids() -> None:
    assert compute_desired_frame_count(12.0, 3, 3, max_sheets=4) == 9
    assert compute_desired_frame_count(243.0, 3, 3, max_sheets=4) == 18
    assert compute_desired_frame_count(243.0, 5, 4, max_sheets=4) == 20
    assert compute_desired_frame_count(1800.0, 4, 3, max_sheets=4) == 48


def test_frames_multiscene_contact_sheet_and_cache(sample_multiscene_mp4: Path) -> None:
    spec = resolve_target(str(sample_multiscene_mp4))
    res1 = run_frames(spec, cookies=CookieConfig(), grid="3x3", max_sheets=2, scene_threshold=0.25)
    assert res1["status"] == "ok"
    assert res1["mode"] == "contact_sheet"
    assert res1["grid"] == "3x3"
    assert res1["sampling"]["strategy"] == "scene_hybrid"
    assert res1["sampling"]["scene_candidates_found"] >= 2
    assert len(res1["sheets"]) == 1

    sheet = res1["sheets"][0]
    sheet_path = Path(sheet["path"])
    assert sheet_path.is_file()
    with Image.open(sheet_path) as im:
        assert im.size == (sheet["width"], sheet["height"])
    assert len(sheet["frames"]) == 9
    assert sheet["frames"][0]["cell"] == "r1c1"
    assert sheet["frames"][-1]["cell"] == "r3c3"

    # Identical call hits manifest cache
    res2 = run_frames(spec, cookies=CookieConfig(), grid="3x3", max_sheets=2, scene_threshold=0.25)
    assert res2["cached"] is True
    assert res2["sheets"][0]["path"] == sheet["path"]


@pytest.mark.parametrize("grid_spec", ["4x2", "5x3", "2x4"])
def test_frames_flexible_non_square_grids(sample_multiscene_mp4: Path, grid_spec: str) -> None:
    spec = resolve_target(str(sample_multiscene_mp4))
    res = run_frames(spec, cookies=CookieConfig(), grid=grid_spec, max_sheets=1)
    assert res["status"] == "ok"
    assert res["grid"] == grid_spec
    assert len(res["sheets"]) == 1
    assert Path(res["sheets"][0]["path"]).is_file()


def test_frames_static_video_triggers_uniform_fallback(sample_static_mp4: Path) -> None:
    spec = resolve_target(str(sample_static_mp4))
    res = run_frames(spec, cookies=CookieConfig(), grid="2x2", max_sheets=1)
    assert res["status"] == "ok"
    assert res["sampling"]["strategy"] == "uniform_fallback"
    assert res["sampling"]["scene_candidates_found"] == 0
    assert len(res["sheets"][0]["frames"]) == 4


def test_frames_single_frame_at_zoom_and_cache(sample_multiscene_mp4: Path) -> None:
    spec = resolve_target(str(sample_multiscene_mp4))
    res1 = run_frames(
        spec,
        cookies=CookieConfig(),
        at_timestamps=[1.5, 7.5],
        img_format="png",
    )
    assert res1["status"] == "ok"
    assert res1["mode"] == "single_frame"
    assert res1["cached"] is False
    assert len(res1["frames"]) == 2
    for fr in res1["frames"]:
        p = Path(fr["path"])
        assert p.is_file()
        assert fr["width"] == 640
        assert fr["height"] == 360

    # Cache hit on repeat
    res2 = run_frames(
        spec,
        cookies=CookieConfig(),
        at_timestamps=[1.5, 7.5],
        img_format="png",
    )
    assert res2["cached"] is True


def test_frames_remote_range_applied_preserves_original_timestamps(
    sample_multiscene_mp4: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Simulate remote `yt-dlp --download-sections` returning a 12s clip starting at original 02:00 (120s).
    monkeypatch.setattr(
        "vidprism.pipelines.frames._acquire_video_for_frames",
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


def test_frames_missing_ffmpeg_degrades(sample_multiscene_mp4: Path) -> None:
    spec = resolve_target(str(sample_multiscene_mp4))
    missing = MediaTools(ffmpeg_path=None, ffprobe_path=None, ffmpeg_source="missing")
    with pytest.raises(VidprismError) as exc_info:
        run_frames(spec, cookies=CookieConfig(), tools=missing, no_cache=True)
    assert exc_info.value.code == ErrorCode.FFMPEG_MISSING
    assert exc_info.value.exit_code == ExitCode.MISSING_DEPENDENCY
