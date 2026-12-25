"""End-to-end cache contract tests across frames, listen, and watch.

Verifies the core cache invariant: same source (`canonical_id`) + same effective quantized
parameters + same `CACHE_SCHEMA_VERSION` must return semantically identical files, metadata,
and warnings whether cold or cached; any difference must never serve a stale or foreign artifact.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from PIL import Image

import vidprism
from vidprism import cache
from vidprism.cli import cli
from vidprism.pipelines import frames, info, listen, watch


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


def test_index_disagrees_with_file_owner_misses_and_regenerates(
    sample_multiscene_mp4: Path,
    sample_static_mp4: Path,
    tmp_path: Path,
) -> None:
    folder = tmp_path / "shared"
    opts = ("--at", "1", "--format", "png")
    a = _invoke(sample_multiscene_mp4, "frames", *opts, out=folder)
    b = _invoke(sample_static_mp4, "frames", *opts, out=folder)
    expected_a = _file_of(a).read_bytes()
    assert expected_a != _file_of(b).read_bytes()

    index_file = folder / cache.ARTIFACT_INDEX_FILENAME
    data = json.loads(index_file.read_text(encoding="utf-8"))
    key_a = data["file_owners"][_file_of(a).name]["cache_key"]
    key_b = data["file_owners"][_file_of(b).name]["cache_key"]
    assert key_a != key_b

    # Corrupt A's entry so it points at B's file while B still owns that file.
    data["entries"][key_a]["files"] = [_file_of(b).name]
    data["entries"][key_a]["file_sizes"] = {_file_of(b).name: _file_of(b).stat().st_size}
    data["entries"][key_a]["payload"]["frame"]["path"] = str(_file_of(b))
    index_file.write_text(json.dumps(data), encoding="utf-8")

    retry = _invoke(sample_multiscene_mp4, "frames", *opts, out=folder)
    assert not _is_cached(retry)
    assert _file_of(retry).read_bytes() == expected_a


def test_truncated_cached_image_is_not_served(sample_multiscene_mp4: Path) -> None:
    cold = _invoke(sample_multiscene_mp4, "frames", "--at", "1", "--format", "png")
    img_path = _file_of(cold)
    img_path.write_bytes(img_path.read_bytes()[:16])

    warm = _invoke(sample_multiscene_mp4, "frames", "--at", "1", "--format", "png")
    assert not _is_cached(warm)
    with Image.open(_file_of(warm)) as im:
        im.load()


def test_cache_index_save_failure_emits_warning(
    sample_multiscene_mp4: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        cache,
        "_save_artifact_index",
        lambda output_dir, index: "Failed to persist cache index (.vidprism_cache.json): simulated error",
    )
    res = _invoke(sample_multiscene_mp4, "frames", "--at", "1", "--format", "png", out=tmp_path / "ro")
    assert any("Failed to persist cache index" in w for w in res["warnings"])


def test_info_out_preserves_project_meta_and_isolates_same_language_subtitles(
    sample_multiscene_mp4: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    meta = project / "meta.json"
    original = b'{"project": "rough cut"}'
    meta.write_bytes(original)
    _invoke(sample_multiscene_mp4, "info", out=project)
    assert meta.read_bytes() == original

    def fake_extract(url: str, **_kwargs: Any) -> dict[str, Any]:
        return {
            "raw": {"duration": 5, "subtitles": {"zh": [{"ext": "vtt", "url": url}]}},
            "parts": None,
            "danmaku_url": None,
        }

    monkeypatch.setattr(info, "extract_remote_info", fake_extract)
    monkeypatch.setattr(
        info,
        "fetch_subtitle_text_from_tracks",
        lambda tracks: tracks[0]["url"].split("/")[-1],
    )
    shared = tmp_path / "subtitles"
    runner = CliRunner()
    ra = runner.invoke(cli, ["info", "https://example.invalid/A", "--out", str(shared), "--anonymous", "--json"])
    rb = runner.invoke(cli, ["info", "https://example.invalid/B", "--out", str(shared), "--anonymous", "--json"])
    assert ra.exit_code == 0 and rb.exit_code == 0
    ja = json.loads(ra.output)
    jb = json.loads(rb.output)
    pa = Path(ja["subtitles"]["saved_path"])
    pb = Path(jb["subtitles"]["saved_path"])
    assert pa != pb
    assert (pa.read_text(encoding="utf-8"), pb.read_text(encoding="utf-8")) == ("A", "B")


def _spawn_frames_cli(src: Path, out_dir: Path, *extra: str) -> subprocess.Popen[bytes]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(vidprism.__file__).resolve().parents[1])
    cmd = [
        sys.executable,
        "-c",
        "from vidprism.cli import main; main()",
        "frames",
        str(src),
        *extra,
        "--out",
        str(out_dir),
        "--anonymous",
        "--json",
    ]
    return subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def test_concurrent_two_processes_different_videos_same_out(
    sample_multiscene_mp4: Path,
    sample_static_mp4: Path,
    tmp_path: Path,
) -> None:
    inputs = [sample_multiscene_mp4, sample_static_mp4]
    refs = [_file_of(_invoke(src, "frames", "--at", "1", "--format", "png")).read_bytes() for src in inputs]
    assert refs[0] != refs[1]

    for round_idx in range(3):
        shared = tmp_path / f"race-diff-{round_idx}"
        workers = [_spawn_frames_cli(src, shared, "--at", "1", "--format", "png") for src in inputs]
        try:
            outputs = [w.communicate(timeout=60) for w in workers]
        finally:
            for w in workers:
                if w.poll() is None:
                    w.kill()
                    w.communicate()
        assert all(w.returncode == 0 for w in workers), outputs
        paths = [_file_of(json.loads(out)) for out, _ in outputs]
        assert len(set(paths)) == 2
        assert [p.read_bytes() == ref for p, ref in zip(paths, refs, strict=True)] == [True, True]

        # Subsequent lookups must both hit cache cleanly with matching bytes.
        for src, ref in zip(inputs, refs, strict=True):
            warm = _invoke(src, "frames", "--at", "1", "--format", "png", out=shared)
            assert _is_cached(warm)
            assert _file_of(warm).read_bytes() == ref


def test_concurrent_two_processes_same_video_and_distinct_params(
    sample_multiscene_mp4: Path,
    tmp_path: Path,
) -> None:
    ref1 = _file_of(_invoke(sample_multiscene_mp4, "frames", "--at", "1", "--format", "png")).read_bytes()
    ref2 = _file_of(_invoke(sample_multiscene_mp4, "frames", "--at", "2", "--format", "png")).read_bytes()

    # 1. Identical concurrent requests share the same slot cleanly without corrupting output.
    same_dir = tmp_path / "race-same"
    same_workers = [_spawn_frames_cli(sample_multiscene_mp4, same_dir, "--at", "1", "--format", "png") for _ in range(2)]
    try:
        same_out = [w.communicate(timeout=60) for w in same_workers]
    finally:
        for w in same_workers:
            if w.poll() is None:
                w.kill()
                w.communicate()
    assert all(w.returncode == 0 for w in same_workers), same_out
    same_paths = [_file_of(json.loads(out)) for out, _ in same_out]
    assert len(set(same_paths)) == 1
    assert same_paths[0].read_bytes() == ref1

    # 2. Distinct concurrent requests in one directory keep both index entries intact.
    diff_dir = tmp_path / "race-params"
    diff_workers = [
        _spawn_frames_cli(sample_multiscene_mp4, diff_dir, "--at", "1", "--format", "png"),
        _spawn_frames_cli(sample_multiscene_mp4, diff_dir, "--at", "2", "--format", "png"),
    ]
    try:
        diff_out = [w.communicate(timeout=60) for w in diff_workers]
    finally:
        for w in diff_workers:
            if w.poll() is None:
                w.kill()
                w.communicate()
    assert all(w.returncode == 0 for w in diff_workers), diff_out
    warm1 = _invoke(sample_multiscene_mp4, "frames", "--at", "1", "--format", "png", out=diff_dir)
    warm2 = _invoke(sample_multiscene_mp4, "frames", "--at", "2", "--format", "png", out=diff_dir)
    assert _is_cached(warm1) and _file_of(warm1).read_bytes() == ref1
    assert _is_cached(warm2) and _file_of(warm2).read_bytes() == ref2


def test_batch_frame_index_uses_constant_index_io(
    sample_multiscene_mp4: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counts = {"load": 0, "save": 0}
    orig_load = cache._load_artifact_index
    orig_save = cache._save_artifact_index

    def counted_load(output_dir: Path) -> dict[str, Any]:
        counts["load"] += 1
        return orig_load(output_dir)

    def counted_save(output_dir: Path, index: dict[str, Any]) -> str | None:
        counts["save"] += 1
        return orig_save(output_dir, index)

    monkeypatch.setattr(cache, "_load_artifact_index", counted_load)
    monkeypatch.setattr(cache, "_save_artifact_index", counted_save)

    batch_arg = ",".join(str(i) for i in range(40))
    out_dir = tmp_path / "batch40"
    cold = _invoke(sample_multiscene_mp4, "frames", "--frame", batch_arg, out=out_dir)
    assert not _is_cached(cold) and len(cold["frames"]) == 40
    assert counts["load"] <= 2 and counts["save"] == 1

    counts["load"] = 0
    counts["save"] = 0
    warm = _invoke(sample_multiscene_mp4, "frames", "--frame", batch_arg, out=out_dir)
    assert _is_cached(warm) and len(warm["frames"]) == 40
    assert counts["load"] == 1 and counts["save"] == 0


@pytest.mark.parametrize("kind", ["at", "sheet", "listen", "watch"])
@pytest.mark.parametrize("named_like_source", [False, True])
def test_external_destination_named_like_canonical_id_never_overwrites_unowned_files(
    sample_multiscene_mp4: Path,
    tmp_path: Path,
    kind: str,
    named_like_source: bool,
) -> None:
    from vidprism.target import resolve_target

    cmd, opts = {
        "at": ("frames", ("--at", "1", "--format", "png")),
        "sheet": ("frames", ("--grid", "5x2", "--tile-width", "160", "--max-sheets", "1", "--frame-range", "0:9")),
        "listen": ("listen", ("--format", "wav")),
        "watch": ("watch", ()),
    }[kind]
    ref_path = _file_of(_invoke(sample_multiscene_mp4, cmd, *opts, out=tmp_path / "ref"))
    cid = resolve_target(str(sample_multiscene_mp4)).source.canonical_id
    folder = tmp_path / "ext" / (cid if named_like_source else "ordinary")
    folder.mkdir(parents=True)
    sentinel_file = folder / ref_path.name
    sentinel_bytes = b"pre-existing unowned user file"
    sentinel_file.write_bytes(sentinel_bytes)

    saved_path = _file_of(_invoke(sample_multiscene_mp4, cmd, *opts, out=folder))
    assert sentinel_file.read_bytes() == sentinel_bytes
    assert saved_path != sentinel_file and saved_path.is_file()


@pytest.mark.parametrize("cmd", ["frames", "watch", "listen"])
@pytest.mark.parametrize("start", ["12", "15"])
def test_empty_past_end_clip_never_publishes_empty_artifact(
    sample_multiscene_mp4: Path,
    cmd: str,
    start: str,
) -> None:
    from vidprism.target import resolve_target

    opts = ("--format", "wav") if cmd == "listen" else ()
    end = str(int(start) + 1)
    for _ in range(2):
        err = _invoke(sample_multiscene_mp4, cmd, *opts, "--start", start, "--end", end, code=2)
        assert err["degraded"][0]["code"] == "INVALID_ARGUMENT"
    cid = resolve_target(str(sample_multiscene_mp4)).source.canonical_id
    assert not (cache.get_video_cache_dir(cid) / cache.ARTIFACT_INDEX_FILENAME).exists()
