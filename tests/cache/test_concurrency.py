"""Concurrent CLI processes sharing a single output directory."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import vidprism

from .helpers import _file_of, _invoke, _is_cached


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
    same_workers = [
        _spawn_frames_cli(sample_multiscene_mp4, same_dir, "--at", "1", "--format", "png") for _ in range(2)
    ]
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
