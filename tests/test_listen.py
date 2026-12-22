"""Unit tests for Shelf 2 (`listen`): mono/stereo encoding, slicing, cache reuse, and missing ffmpeg."""

from __future__ import annotations

from pathlib import Path

import pytest

from vidprism.cookies import CookieConfig
from vidprism.errors import ErrorCode, ExitCode, VidprismError
from vidprism.media_tools import MediaTools
from vidprism.models import ClipRange
from vidprism.pipelines.listen import run_listen
from vidprism.target import resolve_target


def test_listen_local_m4a_and_cache_hit(sample_multiscene_mp4: Path) -> None:
    spec = resolve_target(str(sample_multiscene_mp4))
    res1 = run_listen(spec, cookies=CookieConfig(), bitrate="64k", audio_format="m4a", mono=True)
    assert res1["status"] == "ok"
    art1 = res1["artifact"]
    assert Path(art1["path"]).is_file()
    assert art1["format"] == "m4a"
    assert art1["channels"] == 1
    assert art1["duration_sec"] == pytest.approx(12.0, abs=0.6)
    assert art1["cached"] is False

    res2 = run_listen(spec, cookies=CookieConfig(), bitrate="64k", audio_format="m4a", mono=True)
    assert res2["artifact"]["cached"] is True
    assert res2["artifact"]["path"] == art1["path"]


def test_listen_clip_mp3_stereo(sample_multiscene_mp4: Path) -> None:
    spec = resolve_target(str(sample_multiscene_mp4))
    res = run_listen(
        spec,
        cookies=CookieConfig(),
        bitrate="96k",
        audio_format="mp3",
        mono=False,
        clip_range=ClipRange(start_sec=2.0, end_sec=7.0),
    )
    art = res["artifact"]
    assert Path(art["path"]).is_file()
    assert art["format"] == "mp3"
    assert art["channels"] == 2
    assert art["duration_sec"] == pytest.approx(5.0, abs=0.7)
    assert art["clip_range"]["label"] == "00:02-00:07"


def test_listen_missing_ffmpeg_raises_structured_error(sample_multiscene_mp4: Path) -> None:
    spec = resolve_target(str(sample_multiscene_mp4))
    missing = MediaTools(ffmpeg_path=None, ffprobe_path=None, ffmpeg_source="missing")
    with pytest.raises(VidprismError) as exc_info:
        run_listen(spec, cookies=CookieConfig(), tools=missing, no_cache=True)
    assert exc_info.value.code == ErrorCode.FFMPEG_MISSING
    assert exc_info.value.exit_code == ExitCode.MISSING_DEPENDENCY
