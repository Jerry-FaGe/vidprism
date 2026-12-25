"""Single-frame requests by timestamp and index, including cache hits."""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

from vidprism.cookies import CookieConfig
from vidprism.errors import ErrorCode, VidprismError
from vidprism.models import ClipRange
from vidprism.pipelines.frames import (
    FrameRange,
    run_frames,
)
from vidprism.target import resolve_target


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
    warm_rev = run_frames(
        spec, cookies=CookieConfig(), out_dir=fwd_dir, at_timestamps=list(reversed(timestamps))
    )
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
    res_rev = run_frames(
        spec, cookies=CookieConfig(), out_dir=f_out, frame_indices=[72, 71], img_format="png"
    )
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
