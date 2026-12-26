"""Unit tests for Shelf 2 (`listen`): mono/stereo encoding, slicing, cache reuse, and missing ffmpeg."""

from __future__ import annotations

import wave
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


def test_listen_wav_default_16k_and_custom_sample_rate(sample_multiscene_mp4: Path) -> None:
    spec = resolve_target(str(sample_multiscene_mp4))
    res1 = run_listen(spec, cookies=CookieConfig(), audio_format="wav", mono=True)
    assert res1["status"] == "ok"
    art1 = res1["artifact"]
    wav_path = Path(art1["path"])
    assert wav_path.is_file()
    assert wav_path.suffix == ".wav"
    assert art1["format"] == "wav"
    assert art1["bitrate"] is None
    assert art1["sample_rate"] == 16000
    assert art1["channels"] == 1
    assert art1["cached"] is False
    with wave.open(str(wav_path), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getframerate() == 16000
        assert wf.getsampwidth() == 2
        assert wf.getnframes() > 0

    # Cache hit on repeat
    res2 = run_listen(spec, cookies=CookieConfig(), audio_format="wav", mono=True)
    assert res2["artifact"]["cached"] is True
    assert res2["artifact"]["path"] == art1["path"]

    # Custom sample rate stereo WAV uses distinct cache file
    res3 = run_listen(
        spec,
        cookies=CookieConfig(),
        audio_format="wav",
        sample_rate=22050,
        mono=False,
        clip_range=ClipRange(start_sec=1.0, end_sec=4.0),
    )
    art3 = res3["artifact"]
    assert art3["sample_rate"] == 22050
    assert art3["path"] != art1["path"]
    with wave.open(art3["path"], "rb") as wf:
        assert wf.getnchannels() == 2
        assert wf.getframerate() == 22050

    # Out-of-range sample rate raises structured INVALID_ARGUMENT
    with pytest.raises(VidprismError) as exc_info:
        run_listen(spec, cookies=CookieConfig(), audio_format="wav", sample_rate=4000)
    assert exc_info.value.code == ErrorCode.INVALID_ARGUMENT


def test_listen_missing_ffmpeg_raises_structured_error(sample_multiscene_mp4: Path) -> None:
    spec = resolve_target(str(sample_multiscene_mp4))
    missing = MediaTools(ffmpeg_path=None, ffprobe_path=None, ffmpeg_source="missing")
    with pytest.raises(VidprismError) as exc_info:
        run_listen(spec, cookies=CookieConfig(), tools=missing, no_cache=True)
    assert exc_info.value.code == ErrorCode.FFMPEG_MISSING
    assert exc_info.value.exit_code == ExitCode.MISSING_DEPENDENCY


def test_listen_wav_respects_50ms_short_clip(sample_multiscene_mp4: Path) -> None:
    spec = resolve_target(str(sample_multiscene_mp4))
    res = run_listen(
        spec,
        cookies=CookieConfig(),
        audio_format="wav",
        clip_range=ClipRange(start_sec=1.0, end_sec=1.05),
    )
    with wave.open(res["artifact"]["path"], "rb") as wf:
        assert wf.getnframes() == round(0.05 * wf.getframerate())


@pytest.mark.parametrize("audio_format", ["m4a", "mp3", "wav"])
def test_listen_compressed_formats_reject_empty_audio_tail(
    tmp_path: Path,
    audio_format: str,
) -> None:
    from typing import Literal, cast

    from vidprism.media_tools import detect_media_tools, run_ffmpeg

    tools = detect_media_tools()
    if not tools.ffmpeg_available:
        pytest.skip("Requires FFmpeg")
    ffmpeg_only = MediaTools(ffmpeg_path=tools.ffmpeg_path, ffprobe_path=None, ffmpeg_source=tools.ffmpeg_source)
    # 12s video with a shorter 10s audio track: slicing [11, 11.5] yields an empty audio container.
    short_audio = tmp_path / "short_audio.mp4"
    run_ffmpeg(
        [
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=192x144:r=24:d=12",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=10",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            str(short_audio),
        ],
        tools,
    )
    spec = resolve_target(str(short_audio))
    out_dir = tmp_path / f"out_{audio_format}"
    with pytest.raises(VidprismError) as exc_info:
        run_listen(
            spec,
            cookies=CookieConfig(),
            tools=ffmpeg_only,
            out_dir=out_dir,
            audio_format=cast(Literal["m4a", "mp3", "wav"], audio_format),
            clip_range=ClipRange(11.0, 11.5),
        )
    assert exc_info.value.code == ErrorCode.TRANSCODE_FAILED
    assert not (out_dir / ".vidprism_cache.json").exists()
