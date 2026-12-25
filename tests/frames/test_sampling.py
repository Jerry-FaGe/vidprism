"""Scene, fixed-interval and inclusive frame-range sampling."""

from __future__ import annotations

import pytest

from vidprism.errors import VidprismError
from vidprism.pipelines.frames import (
    FrameRange,
    compute_desired_frame_count,
    parse_frame_index,
    parse_frame_range,
    select_fixed_interval_timestamps,
    select_frame_range_indices,
    select_hybrid_timestamps,
)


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
    # Dense preset unlocks multi-sheet coverage on fast-cut ~105s MVs; sparse trims long videos.
    assert compute_desired_frame_count(105.6, 3, 4, max_sheets=8, density="auto") == 12
    assert compute_desired_frame_count(105.6, 3, 4, max_sheets=8, density="dense") == 36
    assert compute_desired_frame_count(600.0, 3, 3, max_sheets=4, density="sparse") == 27


def test_select_fixed_interval_timestamps_exact_and_capped() -> None:
    frames, eff_iv, capped, req = select_fixed_interval_timestamps(0.0, 12.0, 2.0, max_frames=12)
    assert capped is False
    assert req == 6
    assert eff_iv == pytest.approx(2.0)
    assert [f.time_sec for f in frames] == [0.0, 2.0, 4.0, 6.0, 8.0, 10.0]
    assert all(f.source == "interval" for f in frames)

    # Capped case spreads frames evenly across the full span instead of truncating the tail.
    capped_frames, capped_iv, was_capped, req_cap = select_fixed_interval_timestamps(
        0.0, 105.6, 1.0, max_frames=36, display_offset=60.0
    )
    assert was_capped is True
    assert req_cap == 106
    assert len(capped_frames) == 36
    assert capped_iv > 2.9
    assert capped_frames[0].file_seek_sec == pytest.approx(0.0)
    assert capped_frames[0].time_sec == pytest.approx(60.0)
    assert capped_frames[-1].file_seek_sec == pytest.approx(105.5)
    assert capped_frames[-1].time_sec == pytest.approx(165.5)


def test_parse_frame_helpers_and_range_selection() -> None:
    assert parse_frame_index("0") == 0
    assert parse_frame_index("386") == 386
    with pytest.raises(VidprismError):
        parse_frame_index("-1")
    with pytest.raises(VidprismError):
        parse_frame_index("3.5")

    assert parse_frame_range("383:390") == FrameRange(383, 390)
    assert parse_frame_range("10-12") == FrameRange(10, 12)
    with pytest.raises(VidprismError):
        parse_frame_range("20:10")

    exact, capped, req = select_frame_range_indices(10, 17, max_frames=8)
    assert exact == [10, 11, 12, 13, 14, 15, 16, 17]
    assert capped is False
    assert req == 8

    sampled, capped2, req2 = select_frame_range_indices(0, 100, max_frames=6)
    assert capped2 is True
    assert req2 == 101
    assert sampled[0] == 0 and sampled[-1] == 100 and len(sampled) == 6
