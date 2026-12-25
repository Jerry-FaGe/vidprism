"""Contact sheet layout, labels and range boundaries."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from PIL import Image

from vidprism.cookies import CookieConfig
from vidprism.errors import ErrorCode, VidprismError
from vidprism.models import ClipRange
from vidprism.pipelines.frames import (
    _GUTTER,
    FrameRange,
    default_tile_width,
    run_frames,
)
from vidprism.target import resolve_target


def test_default_tile_width_keeps_sheet_within_2048px() -> None:
    for cols in range(1, 11):
        tw = default_tile_width(cols)
        assert tw % 2 == 0
        canvas_w = _GUTTER + cols * (tw + _GUTTER)
        assert canvas_w <= 2048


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
