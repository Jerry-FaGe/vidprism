"""Unit tests for media_tools detection, ffmpeg-only fallback probing, and missing degradation."""

from __future__ import annotations

from pathlib import Path

import pytest

from vidprism.errors import ErrorCode, ExitCode, VidprismError
from vidprism.media_tools import (
    MediaTools,
    detect_media_tools,
    parse_ffmpeg_probe_stderr,
    probe_media,
)


def test_parse_ffmpeg_probe_stderr() -> None:
    sample_stderr = """
Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'demo.mp4':
  Duration: 00:04:03.50, start: 0.000000, bitrate: 3820 kb/s
  Stream #0:0[0x1](und): Video: h264 (High) (avc1 / 0x31637661), yuv420p(progressive), 1920x1080 [SAR 1:1 DAR 16:9], 3680 kb/s, 60 fps, 60 tbr, 15360 tbn
  Stream #0:1[0x2](und): Audio: aac (LC) (mp4a / 0x6134706D), 44100 Hz, stereo, fltp, 128 kb/s
  Stream #0:2(chi): Subtitle: mov_text (tx3g / 0x67337874)
"""
    probe = parse_ffmpeg_probe_stderr(sample_stderr, size_bytes=10 * 1024 * 1024)
    assert probe.probed is True
    assert probe.duration_sec == pytest.approx(243.5)
    assert probe.width == 1920
    assert probe.height == 1080
    assert probe.fps == pytest.approx(60.0)
    assert probe.video_codec == "h264"
    assert probe.audio_codec == "aac"
    assert probe.audio_channels == 2
    assert probe.audio_bitrate_kbps == 128
    assert probe.has_embedded_subtitles is True
    assert probe.subtitle_languages == ["chi"]


def test_detect_media_tools_priority_and_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_ffmpeg = tmp_path / "ffmpeg.exe"
    fake_ffmpeg.write_bytes(b"")

    tools = detect_media_tools(env={"FFMPEG_PATH": str(fake_ffmpeg)}, allow_imageio=False)
    assert tools.ffmpeg_source == "env"
    assert tools.ffmpeg_path == str(fake_ffmpeg.resolve())

    monkeypatch.setattr("shutil.which", lambda _: None)
    missing = detect_media_tools(env={}, allow_imageio=False)
    assert not missing.ffmpeg_available
    assert missing.ffmpeg_source == "missing"

    with pytest.raises(VidprismError) as exc_info:
        missing.require_ffmpeg("watch", "video transcoding")
    assert exc_info.value.code == ErrorCode.FFMPEG_MISSING
    assert exc_info.value.exit_code == ExitCode.MISSING_DEPENDENCY
    assert exc_info.value.install_hint is not None


def test_probe_media_without_ffprobe_uses_ffmpeg_fallback(sample_multiscene_mp4: Path) -> None:
    tools = detect_media_tools()
    ffmpeg_only = MediaTools(
        ffmpeg_path=tools.ffmpeg_path,
        ffprobe_path=None,
        ffmpeg_source=tools.ffmpeg_source,
    )
    probe = probe_media(sample_multiscene_mp4, tools=ffmpeg_only)
    assert probe.probed is True
    assert probe.has_video is True
    assert probe.has_audio is True
    assert probe.width == 640
    assert probe.height == 360
    assert probe.duration_sec is not None and 11.5 <= probe.duration_sec <= 12.5
