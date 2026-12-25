"""Unit tests for Shelf 3 (`frames`): scene detection, flexible grids, uniform fallback, and `--at` zoom."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from PIL import Image

from vidprism.cookies import CookieConfig
from vidprism.errors import ErrorCode, ExitCode, VidprismError
from vidprism.media_tools import MediaTools
from vidprism.models import ClipRange
from vidprism.pipelines.frames import (
    _GUTTER,
    FrameRange,
    compute_desired_frame_count,
    default_tile_width,
    parse_frame_index,
    parse_frame_range,
    run_frames,
    select_fixed_interval_timestamps,
    select_frame_range_indices,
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


def test_frames_at_adjacent_half_seconds_no_collision_and_exact_cache(
    sample_multiscene_mp4: Path,
    tmp_path: Path,
) -> None:
    """Regression test: adjacent half-second `--at` timestamps must never collide or poison cache."""
    spec = resolve_target(str(sample_multiscene_mp4))
    timestamps = [1.5, 2.5, 3.5, 4.5]

    # 1. Forward batch produces 4 distinct files matching exact millisecond names.
    fwd_dir = tmp_path / "fwd"
    fwd = run_frames(spec, cookies=CookieConfig(), out_dir=fwd_dir, at_timestamps=timestamps)
    assert fwd["status"] == "ok"
    assert fwd["cached"] is False
    fwd_paths = [Path(fr["path"]) for fr in fwd["frames"]]
    assert len({p.name for p in fwd_paths}) == 4
    assert [p.name for p in fwd_paths] == [
        "frame_00-00-01_500.jpg",
        "frame_00-00-02_500.jpg",
        "frame_00-00-03_500.jpg",
        "frame_00-00-04_500.jpg",
    ]
    assert len(list(fwd_dir.glob("*.jpg"))) == 4

    # 2. Reversed lookup in same dir hits cache in reversed order, and isolated reverse matches bytes.
    warm_rev = run_frames(spec, cookies=CookieConfig(), out_dir=fwd_dir, at_timestamps=list(reversed(timestamps)))
    assert warm_rev["cached"] is True
    assert [Path(fr["path"]) for fr in warm_rev["frames"]] == list(reversed(fwd_paths))

    rev_dir = tmp_path / "rev"
    rev = run_frames(spec, cookies=CookieConfig(), out_dir=rev_dir, at_timestamps=list(reversed(timestamps)))
    rev_by_ts = {fr["time_sec"]: Path(fr["path"]).read_bytes() for fr in rev["frames"]}

    # 3. Solo extraction in isolated dirs and warm cache lookup in `fwd_dir` match byte-for-byte.
    for ts, batch_path in zip(timestamps, fwd_paths, strict=True):
        solo_dir = tmp_path / f"solo_{ts}"
        solo = run_frames(spec, cookies=CookieConfig(), out_dir=solo_dir, at_timestamps=[ts], no_cache=True)
        solo_bytes = Path(solo["frames"][0]["path"]).read_bytes()
        assert batch_path.read_bytes() == solo_bytes
        assert rev_by_ts[ts] == solo_bytes

        warm = run_frames(spec, cookies=CookieConfig(), out_dir=fwd_dir, at_timestamps=[ts])
        assert warm["cached"] is True
        assert Path(warm["frames"][0]["path"]) == batch_path
        assert Path(warm["frames"][0]["path"]).read_bytes() == solo_bytes

    # 4. Fractional timestamp >= .50 (e.g. 3.85s) must keep whole second 3, not round up to 4.
    frac_dir = tmp_path / "frac"
    frac = run_frames(spec, cookies=CookieConfig(), out_dir=frac_dir, at_timestamps=[3.85])
    assert Path(frac["frames"][0]["path"]).name == "frame_00-00-03_850.jpg"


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


def test_frames_density_dense_and_fixed_fps_interval(sample_multiscene_mp4: Path) -> None:
    spec = resolve_target(str(sample_multiscene_mp4))

    # 1. Fixed `--fps 1` on a 12s clip with 2x3 grid x 3 sheets (capacity 18) yields 12 frames across 2 sheets.
    fps_res = run_frames(spec, cookies=CookieConfig(), grid="2x3", max_sheets=3, fps=1.0)
    assert fps_res["status"] == "ok"
    assert fps_res["sampling"]["strategy"] == "fixed_interval"
    assert fps_res["sampling"]["density"] == "fixed"
    assert fps_res["sampling"]["interval_sec"] == pytest.approx(1.0)
    assert fps_res["sampling"]["frames_selected"] == 12
    assert len(fps_res["sheets"]) == 2
    assert fps_res["warnings"] == []

    # 2. Fixed `--interval 1` with tight capacity (2x2 x 1 = 4) caps evenly across span and emits warning,
    # and warm cache hit preserves the capacity warning cleanly without leaking internal manifest keys.
    cap_res = run_frames(spec, cookies=CookieConfig(), grid="2x2", max_sheets=1, interval_sec=1.0)
    assert cap_res["sampling"]["strategy"] == "fixed_interval"
    assert cap_res["sampling"]["frames_selected"] == 4
    assert cap_res["sampling"]["effective_interval_sec"] > 3.0
    assert any("exceeded grid capacity" in w for w in cap_res["warnings"])

    cap_warm = run_frames(spec, cookies=CookieConfig(), grid="2x2", max_sheets=1, interval_sec=1.0)
    assert cap_warm["cached"] is True
    assert "schema_version" not in cap_warm
    assert cap_warm["warnings"] == cap_res["warnings"]

    # Outdated artifact index schema_version triggers clean regeneration rather than stale hit.
    index_file = Path(cap_res["sheets"][0]["path"]).parent / ".vidprism_cache.json"
    stale = json.loads(index_file.read_text(encoding="utf-8"))
    for entry in stale["entries"].values():
        entry["schema_version"] = 0
    index_file.write_text(json.dumps(stale), encoding="utf-8")
    cap_rebuilt = run_frames(spec, cookies=CookieConfig(), grid="2x2", max_sheets=1, interval_sec=1.0)
    assert cap_rebuilt["cached"] is False
    assert cap_rebuilt["warnings"] == cap_res["warnings"]

    # 3. `--density dense` keeps separate cache namespace from default `auto`.
    dense_res = run_frames(spec, cookies=CookieConfig(), grid="2x2", max_sheets=2, density="dense")
    assert dense_res["sampling"]["density"] == "dense"
    assert dense_res["sampling"]["frames_selected"] == 4
    assert "_ddense_" in Path(dense_res["sheets"][0]["path"]).name

    # 4. Mutually exclusive options raise structured INVALID_ARGUMENT.
    with pytest.raises(VidprismError) as exc_both:
        run_frames(spec, cookies=CookieConfig(), interval_sec=1.0, fps=1.0)
    assert exc_both.value.code == ErrorCode.INVALID_ARGUMENT

    with pytest.raises(VidprismError) as exc_combo:
        run_frames(spec, cookies=CookieConfig(), density="dense", fps=1.0)
    assert exc_combo.value.code == ErrorCode.INVALID_ARGUMENT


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


def test_frames_exact_index_and_frame_range_sheet(
    sample_multiscene_mp4: Path,
    tmp_path: Path,
) -> None:
    """Native `--frame` and `--frame-range` decode exact 0-indexed frames with real PTS and caching."""
    spec = resolve_target(str(sample_multiscene_mp4))

    # 1. Exact `--frame` across the 3.0s scene cut (24fps -> frame 71 vs frame 72).
    f_out = tmp_path / "idx"
    res1 = run_frames(spec, cookies=CookieConfig(), out_dir=f_out, frame_indices=[71, 72], img_format="png")
    assert res1["status"] == "ok"
    assert res1["mode"] == "single_frame"
    assert res1["cached"] is False
    fr71, fr72 = res1["frames"]
    assert fr71["frame_index"] == 71
    assert fr72["frame_index"] == 72
    assert fr71["time_sec"] == pytest.approx(71 / 24, abs=0.02)
    assert fr72["time_sec"] == pytest.approx(72 / 24, abs=0.02)
    assert Path(fr71["path"]).name == "frame_f000071.png"
    assert Path(fr72["path"]).name == "frame_f000072.png"
    assert Path(fr71["path"]).read_bytes() != Path(fr72["path"]).read_bytes()

    # Reversed request hits cache in reversed order.
    res_rev = run_frames(spec, cookies=CookieConfig(), out_dir=f_out, frame_indices=[72, 71], img_format="png")
    assert res_rev["cached"] is True
    assert [f["frame_index"] for f in res_rev["frames"]] == [72, 71]

    # Out-of-range frame index raises structured INVALID_ARGUMENT.
    with pytest.raises(VidprismError) as exc_oob:
        run_frames(spec, cookies=CookieConfig(), out_dir=f_out, frame_indices=[9999])
    assert exc_oob.value.code == ErrorCode.INVALID_ARGUMENT

    # 2. `--frame-range` contact sheet includes exact frame indices and millisecond timestamps.
    r_out = tmp_path / "frange"
    sheet_res = run_frames(
        spec,
        cookies=CookieConfig(),
        out_dir=r_out,
        grid="4x2",
        max_sheets=1,
        frame_range=FrameRange(70, 77),
    )
    assert sheet_res["status"] == "ok"
    assert sheet_res["sampling"]["strategy"] == "frame_range"
    assert sheet_res["sampling"]["frame_range"] == {"start_frame": 70, "end_frame": 77}
    sheet_frames = sheet_res["sheets"][0]["frames"]
    assert [f["frame_index"] for f in sheet_frames] == list(range(70, 78))
    assert "." in sheet_frames[0]["time_hms"]
    assert "." in sheet_res["sheets"][0]["time_range"]

    # Cache hit preserves everything.
    sheet_warm = run_frames(
        spec,
        cookies=CookieConfig(),
        out_dir=r_out,
        grid="4x2",
        max_sheets=1,
        frame_range=FrameRange(70, 77),
    )
    assert sheet_warm["cached"] is True
    assert sheet_warm["sheets"][0]["frames"] == sheet_frames

    # Tail exceeding video length truncates gracefully with a warning.
    tail_res = run_frames(
        spec,
        cookies=CookieConfig(),
        out_dir=tmp_path / "tail",
        grid="4x2",
        max_sheets=1,
        frame_range=FrameRange(284, 305),
    )
    assert tail_res["status"] == "ok"
    assert len(tail_res["sheets"][0]["frames"]) < 22
    assert any("exceeded video length" in w for w in tail_res["warnings"])


def test_frames_high_fps_short_clip_and_millisecond_sheet_labels(
    sample_multiscene_mp4: Path,
    tmp_path: Path,
) -> None:
    """High-fps sampling (e.g. 60fps on 0.1s span) works and renders distinct millisecond labels."""
    spec = resolve_target(str(sample_multiscene_mp4))
    res = run_frames(
        spec,
        cookies=CookieConfig(),
        out_dir=tmp_path / "hf",
        grid="3x2",
        max_sheets=1,
        fps=60.0,
        clip_range=ClipRange(start_sec=3.6, end_sec=3.7),
    )
    assert res["status"] == "ok"
    assert res["sampling"]["strategy"] == "fixed_interval"
    assert res["sampling"]["frames_selected"] == 6
    sheet = res["sheets"][0]
    hms_labels = [f["time_hms"] for f in sheet["frames"]]
    assert all("." in lbl for lbl in hms_labels)
    assert len(set(hms_labels)) == 6
    assert sheet["time_range"].startswith("00:03.600-")
    assert sheet["time_range"] != "00:04-00:04"

    # Mutually exclusive mode combinations fail cleanly.
    with pytest.raises(VidprismError) as exc_mix:
        run_frames(spec, cookies=CookieConfig(), at_timestamps=[1.0], frame_indices=[10])
    assert exc_mix.value.code == ErrorCode.INVALID_ARGUMENT

    with pytest.raises(VidprismError) as exc_mix2:
        run_frames(spec, cookies=CookieConfig(), frame_range=FrameRange(0, 5), fps=10.0)
    assert exc_mix2.value.code == ErrorCode.INVALID_ARGUMENT


def test_frames_tail_range_no_backward_shift_and_past_end_rejected(
    sample_multiscene_mp4: Path,
    tmp_path: Path,
) -> None:
    spec = resolve_target(str(sample_multiscene_mp4))

    # 1. Last 50ms must not shift start backwards before 11.95s.
    tail = run_frames(
        spec,
        cookies=CookieConfig(),
        out_dir=tmp_path / "tail50",
        grid="4x2",
        tile_width=160,
        fps=60.0,
        clip_range=ClipRange(start_sec=11.95, end_sec=12.0),
    )
    delivered = [f for s in tail["sheets"] for f in s["frames"]]
    assert delivered and min(f["time_sec"] for f in delivered) >= 11.95
    assert tail["sampling"]["frames_selected"] == len(delivered)

    # 2. Last 100ms reports delivered frame count consistently.
    tail100 = run_frames(
        spec,
        cookies=CookieConfig(),
        out_dir=tmp_path / "tail100",
        grid="4x2",
        tile_width=160,
        fps=60.0,
        clip_range=ClipRange(start_sec=11.90, end_sec=12.0),
    )
    delivered100 = [f for s in tail100["sheets"] for f in s["frames"]]
    assert tail100["sampling"]["frames_selected"] == len(delivered100)

    # 3. Wholly past-end range raises structured INVALID_ARGUMENT instead of silent tail frames.
    with pytest.raises(VidprismError) as exc_past:
        run_frames(
            spec,
            cookies=CookieConfig(),
            out_dir=tmp_path / "past",
            grid="4x2",
            tile_width=160,
            fps=60.0,
            clip_range=ClipRange(start_sec=15.0, end_sec=16.0),
        )
    assert exc_past.value.code == ErrorCode.INVALID_ARGUMENT


def test_frames_partly_valid_frame_range_clamped_before_grid_sampling(
    sample_multiscene_mp4: Path,
    tmp_path: Path,
) -> None:
    spec = resolve_target(str(sample_multiscene_mp4))

    # 1x1 grid on 284:305 (288-frame video) clamps to 284:287 first so the selected frame is valid.
    one_cell = run_frames(
        spec,
        cookies=CookieConfig(),
        out_dir=tmp_path / "onecell",
        grid="1x1",
        max_sheets=1,
        frame_range=FrameRange(284, 305),
    )
    items = [f for s in one_cell["sheets"] for f in s["frames"]]
    assert len(items) == 1 and 284 <= items[0]["frame_index"] <= 287
    assert one_cell["warnings"]

    # 4x2 grid receives all 4 valid tail frames (284..287) after clamping.
    eight_cell = run_frames(
        spec,
        cookies=CookieConfig(),
        out_dir=tmp_path / "eightcell",
        grid="4x2",
        max_sheets=1,
        frame_range=FrameRange(284, 305),
    )
    items8 = [f for s in eight_cell["sheets"] for f in s["frames"]]
    assert [f["frame_index"] for f in items8] == [284, 285, 286, 287]
    assert eight_cell["warnings"]


def test_frames_rejects_frame_index_mixed_with_time_window(sample_multiscene_mp4: Path) -> None:
    spec = resolve_target(str(sample_multiscene_mp4))
    with pytest.raises(VidprismError) as exc_info:
        run_frames(
            spec,
            cookies=CookieConfig(),
            frame_indices=[5],
            clip_range=ClipRange(start_sec=2.0, end_sec=3.0),
        )
    assert exc_info.value.code == ErrorCode.INVALID_ARGUMENT


@pytest.mark.parametrize("rate", [24, 30, 60])
def test_frames_same_rate_dense_sampling_preserves_all_ten_frames(rate: int, tmp_path: Path) -> None:
    from vidprism.media_tools import detect_media_tools, run_ffmpeg

    tools = detect_media_tools()
    if not tools.ffmpeg_available:
        pytest.skip("Requires FFmpeg")
    src = tmp_path / f"ramp_{rate}.mp4"
    ramp = f"nullsrc=s=192x144:r={rate}:d=2,geq=lum='32+mod(N,30)*7':cb=128:cr=128"
    run_ffmpeg(
        [
            "-y",
            "-f",
            "lavfi",
            "-i",
            ramp,
            "-an",
            "-c:v",
            "libx264",
            "-qp",
            "0",
            "-pix_fmt",
            "yuv420p",
            str(src),
        ],
        tools,
    )
    spec = resolve_target(str(src))
    exact = run_frames(
        spec,
        cookies=CookieConfig(),
        out_dir=tmp_path / f"exact_{rate}",
        grid="5x2",
        tile_width=192,
        max_sheets=1,
        img_format="png",
        frame_range=FrameRange(0, 9),
    )
    timed = run_frames(
        spec,
        cookies=CookieConfig(),
        out_dir=tmp_path / f"timed_{rate}",
        grid="5x2",
        tile_width=192,
        max_sheets=1,
        img_format="png",
        fps=float(rate),
        clip_range=ClipRange(start_sec=0.0, end_sec=round(10 / rate, 3)),
    )

    def _tile_centers(res: dict[str, object]) -> list[int]:
        sheets = res["sheets"]
        assert isinstance(sheets, list)
        with Image.open(sheets[0]["path"]) as sheet:
            return [int(sheet.getpixel((102 + 198 * (i % 5), 118 + 150 * (i // 5)))[0]) for i in range(10)]

    ref = _tile_centers(exact)
    assert len(set(ref)) == 10
    assert _tile_centers(timed) == pytest.approx(ref, abs=2)


def test_frames_vfr_mixed_hits_duplicates_and_order(tmp_path: Path) -> None:
    from vidprism.media_tools import detect_media_tools, run_ffmpeg

    tools = detect_media_tools()
    if not tools.ffmpeg_available:
        pytest.skip("Requires FFmpeg")
    src = tmp_path / "vfr.mp4"
    run_ffmpeg(
        [
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=192x144:r=30:d=1",
            "-an",
            "-vf",
            "select='eq(n,0)+eq(n,1)+eq(n,4)+eq(n,6)+eq(n,12)'",
            "-fps_mode",
            "vfr",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(src),
        ],
        tools,
    )
    spec = resolve_target(str(src))
    out_dir = tmp_path / "vfr_out"
    run_frames(spec, cookies=CookieConfig(), out_dir=out_dir, frame_indices=[0, 2])
    mixed = run_frames(spec, cookies=CookieConfig(), out_dir=out_dir, frame_indices=[4, 2, 3, 0, 2, 1])
    warm = run_frames(spec, cookies=CookieConfig(), out_dir=out_dir, frame_indices=[1, 2, 0, 3, 2, 4])
    assert mixed["cached"] is False and warm["cached"] is True
    assert mixed["frames"][::-1] == warm["frames"]
    assert [f["frame_index"] for f in mixed["frames"]] == [4, 2, 3, 0, 2, 1]
    assert [f["time_sec"] for f in mixed["frames"]] == pytest.approx(
        [12 / 30, 4 / 30, 6 / 30, 0.0, 4 / 30, 1 / 30], abs=1e-5
    )


def test_frames_legacy_unindexed_file_neither_used_nor_overwritten(
    sample_multiscene_mp4: Path,
    tmp_path: Path,
) -> None:
    folder = tmp_path / "legacy"
    folder.mkdir()
    legacy_file = folder / "frame_00-00-01_000.png"
    Image.new("RGB", (10, 10), "green").save(legacy_file)
    before = legacy_file.read_bytes()

    spec = resolve_target(str(sample_multiscene_mp4))
    res = run_frames(spec, cookies=CookieConfig(), out_dir=folder, at_timestamps=[1.0], img_format="png")
    out_path = Path(res["frames"][0]["path"])
    assert res["cached"] is False and out_path != legacy_file
    assert legacy_file.read_bytes() == before
    with Image.open(out_path) as im:
        assert im.size == (640, 360)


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


@pytest.mark.parametrize("start", [0.0, 3.5])
def test_frames_dense_decode_stops_near_requested_window(
    sample_multiscene_mp4: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    start: float,
) -> None:
    import re

    from vidprism.media_tools import run_ffmpeg as real_run_ffmpeg
    from vidprism.pipelines.frames import extraction

    timeline: list[float] = []

    def _observe(args: list[str], *pos: object, **kw: object) -> object:
        copied = list(args)
        if kw.get("reason") == "dense single-pass frame extraction":
            vf_idx = copied.index("-vf") + 1
            copied[vf_idx] = "showinfo@upstream=checksum=0," + copied[vf_idx]
        proc = real_run_ffmpeg(copied, *pos, **kw)  # type: ignore[arg-type]
        timeline.extend(
            float(t) for t in re.findall(r"showinfo@upstream.*?pts_time:\s*([0-9.]+)", proc.stderr or "")
        )
        proc.stderr = "\n".join(
            line for line in (proc.stderr or "").splitlines() if "showinfo@upstream" not in line
        )
        return proc

    monkeypatch.setattr(extraction, "run_ffmpeg", _observe)
    spec = resolve_target(str(sample_multiscene_mp4))
    res = run_frames(
        spec,
        cookies=CookieConfig(),
        out_dir=tmp_path / f"win_{start}",
        grid="5x2",
        tile_width=192,
        max_sheets=1,
        img_format="png",
        fps=10.0,
        clip_range=ClipRange(start_sec=start, end_sec=start + 1.0),
    )
    assert res["sampling"]["frames_selected"] == 10
    assert timeline and timeline[-1] <= start + 2.0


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
