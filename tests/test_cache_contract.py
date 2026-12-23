"""End-to-end cache contract tests across frames, listen, and watch.

Verifies the core cache invariant: same source (`canonical_id`) + same effective quantized
parameters + same `CACHE_SCHEMA_VERSION` must return semantically identical files, metadata,
and warnings whether cold or cached; any difference must never serve a stale or foreign artifact.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from PIL import Image

from vidprism import cache
from vidprism.cli import cli
from vidprism.pipelines import frames, listen, watch


def _invoke(src: Path, cmd: str, *args: str, out: Path | None = None, code: int = 0) -> dict[str, Any]:
    output = ["--out", str(out)] if out is not None else []
    res = CliRunner().invoke(cli, [cmd, str(src), *args, *output, "--json"])
    assert res.exit_code == code, res.output or repr(res.exception)
    data = json.loads(res.output)
    assert data["status"] == ("ok" if code == 0 else "error"), data
    return data


def _file_of(data: dict[str, Any]) -> Path:
    if "sheets" in data:
        return Path(data["sheets"][0]["path"])
    if "frames" in data:
        return Path(data["frames"][0]["path"])
    return Path(data["artifact"]["path"])


def _is_cached(data: dict[str, Any]) -> bool:
    return bool(data.get("artifact", data)["cached"])


_PRODUCTS = [
    pytest.param("frames", ("--at", "1"), id="single"),
    pytest.param("frames", ("--frame", "12"), id="frame_index"),
    pytest.param("frames", ("--grid", "2x1", "--interval", "4", "--tile-width", "160"), id="sheet"),
    pytest.param("frames", ("--grid", "2x1", "--frame-range", "10:11", "--tile-width", "160"), id="frame_range"),
    pytest.param("listen", ("--format", "wav"), id="wav"),
    pytest.param("watch", (), id="mp4"),
]


@pytest.mark.parametrize(("cmd", "args"), _PRODUCTS)
def test_shared_output_never_serves_or_overwrites_another_video(
    sample_multiscene_mp4: Path,
    sample_static_mp4: Path,
    tmp_path: Path,
    cmd: str,
    args: tuple[str, ...],
) -> None:
    shared = tmp_path / "shared"
    a = _invoke(sample_multiscene_mp4, cmd, *args, out=shared)
    a_path = _file_of(a)
    a_bytes = a_path.read_bytes()

    b = _invoke(sample_static_mp4, cmd, *args, out=shared)
    b_path = _file_of(b)
    b_bytes = b_path.read_bytes()

    ref = _invoke(sample_static_mp4, cmd, *args, "--no-cache", out=tmp_path / "reference")
    assert a["source"]["canonical_id"] != b["source"]["canonical_id"]
    assert a_bytes != _file_of(ref).read_bytes()
    assert not _is_cached(b)
    assert b_path != a_path
    # A's artifact remains intact and still hits cache.
    assert a_path.read_bytes() == a_bytes
    assert _is_cached(_invoke(sample_multiscene_mp4, cmd, *args, out=shared))
    # B matches independent reference and hits cache on repeat.
    if cmd == "watch":
        assert b["artifact"]["duration_sec"] == ref["artifact"]["duration_sec"]
    else:
        assert b_bytes == _file_of(ref).read_bytes()
    assert _is_cached(_invoke(sample_static_mp4, cmd, *args, out=shared))


@pytest.mark.parametrize(("cmd", "args"), _PRODUCTS)
def test_schema_bump_invalidates_all_artifacts_even_after_info(
    sample_multiscene_mp4: Path,
    monkeypatch: pytest.MonkeyPatch,
    cmd: str,
    args: tuple[str, ...],
) -> None:
    src = sample_multiscene_mp4
    assert not _is_cached(_invoke(src, cmd, *args))
    assert _is_cached(_invoke(src, cmd, *args))

    new_version = cache.CACHE_SCHEMA_VERSION + 1
    for module in (cache, frames, listen, watch):
        if hasattr(module, "CACHE_SCHEMA_VERSION"):
            monkeypatch.setattr(module, "CACHE_SCHEMA_VERSION", new_version)

    _invoke(src, "info")
    assert not _is_cached(_invoke(src, cmd, *args))
    assert _is_cached(_invoke(src, cmd, *args))


def test_at_clamped_time_and_warning_survive_cache(sample_multiscene_mp4: Path) -> None:
    cold = _invoke(sample_multiscene_mp4, "frames", "--at", "1,20")
    warm = _invoke(sample_multiscene_mp4, "frames", "--at", "1,20")
    assert cold["warnings"] and cold["frames"][1]["time_sec"] < 12
    assert _is_cached(warm)
    assert warm["frames"] == cold["frames"]
    assert warm["warnings"] == cold["warnings"]


def test_sheet_format_switch_never_returns_wrong_image_format(sample_multiscene_mp4: Path) -> None:
    args = ("--interval", "6", "--grid", "2x1", "--format")
    for fmt in ("jpg", "png", "jpg"):
        res = _invoke(sample_multiscene_mp4, "frames", *args, fmt)
        with Image.open(_file_of(res)) as img:
            assert img.format == {"jpg": "JPEG", "png": "PNG"}[fmt]


def test_watch_fps_switch_produces_requested_fps(sample_multiscene_mp4: Path) -> None:
    args = ("--start", "1", "--end", "3", "--max-fps")
    first = _invoke(sample_multiscene_mp4, "watch", *args, "24")
    second = _invoke(sample_multiscene_mp4, "watch", *args, "12")
    assert first["artifact"]["fps"] == pytest.approx(24)
    assert second["artifact"]["fps"] == pytest.approx(12)


def test_interval_rounding_does_not_change_frame_count(
    sample_multiscene_mp4: Path,
    tmp_path: Path,
) -> None:
    args = ("--grid", "4x2", "--end", "2.098", "--tile-width", "160")
    _invoke(sample_multiscene_mp4, "frames", *args, "--interval", "0.333")
    cached = _invoke(sample_multiscene_mp4, "frames", *args, "--fps", "3")
    ref = _invoke(sample_multiscene_mp4, "frames", *args, "--fps", "3", "--no-cache", out=tmp_path / "ref")
    assert cached["sheets"][0]["frames"] == ref["sheets"][0]["frames"]


def test_threshold_precision_matches_requested_value(sample_multiscene_mp4: Path) -> None:
    args = ("--grid", "2x1", "--max-sheets", "1", "--scene-threshold")
    _invoke(sample_multiscene_mp4, "frames", *args, "0.101")
    res = _invoke(sample_multiscene_mp4, "frames", *args, "0.104")
    assert res["sampling"]["scene_threshold"] == pytest.approx(0.104)


def test_one_cell_grid_capacity_warning_survives_cache(sample_multiscene_mp4: Path) -> None:
    args = ("--interval", "1", "--grid", "1x1", "--max-sheets", "1")
    cold = _invoke(sample_multiscene_mp4, "frames", *args)
    warm = _invoke(sample_multiscene_mp4, "frames", *args)
    assert cold["sampling"]["frames_selected"] == 1
    assert cold["warnings"]
    assert _is_cached(warm)
    assert warm["warnings"] == cold["warnings"]


def test_sub_millisecond_clip_endpoints_give_consistent_pcm(
    sample_multiscene_mp4: Path,
    tmp_path: Path,
) -> None:
    src = sample_multiscene_mp4
    _invoke(src, "listen", "--format", "wav", "--start", "1", "--end", "1.5")
    args = ("--format", "wav", "--start", "1.0004", "--end", "1.4996")
    res = _invoke(src, "listen", *args)
    ref = _invoke(src, "listen", *args, "--no-cache", out=tmp_path / "reference")
    assert _file_of(res).read_bytes() == _file_of(ref).read_bytes()


def test_watch_guardrail_enforced_even_after_allow_long_cache(sample_multiscene_mp4: Path) -> None:
    _invoke(sample_multiscene_mp4, "watch", "--max-duration", "5", "--allow-long")
    blocked = _invoke(sample_multiscene_mp4, "watch", "--max-duration", "5", code=4)
    assert blocked["degraded"][0]["code"] == "LONG_VIDEO_GUARDRAIL"


def test_wav_size_warning_follows_current_limit_and_actionable_advice(
    sample_multiscene_mp4: Path,
) -> None:
    cold = _invoke(sample_multiscene_mp4, "listen", "--format", "wav", "--max-mb", "0.1")
    warm = _invoke(sample_multiscene_mp4, "listen", "--format", "wav", "--max-mb", "0.1")
    relaxed = _invoke(sample_multiscene_mp4, "listen", "--format", "wav", "--max-mb", "1")
    assert _is_cached(warm)
    assert cold["warnings"] and warm["warnings"] == cold["warnings"]
    assert "--bitrate" not in cold["warnings"][0]
    assert "--sample-rate" in cold["warnings"][0]
    assert not relaxed["warnings"]
