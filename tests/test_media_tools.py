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


@pytest.mark.parametrize(
    ("text", "fps", "channels"),
    [
        (
            "Stream #0:0: Video: hevc (Main), yuv420p, 1280x720, 23.98 fps, 24 tbr, 1k tbn\n"
            "Stream #0:1: Audio: aac, 48000 Hz, 5.1(side), fltp, 224 kb/s",
            23.98,
            6,
        ),
        (
            "Stream #0:0[0x100](eng): Video: mpeg2video, yuv420p, 1280x720 [SAR 1:1 DAR 16:9], 50 tbr, 90k tbn\n"
            "Stream #0:1[0x101](eng): Audio: mp2, 48000 Hz, mono, s16p, 128 kb/s",
            50,
            1,
        ),
    ],
)
def test_ffmpeg_fallback_stream_variants(text: str, fps: float, channels: int) -> None:
    probe = parse_ffmpeg_probe_stderr("Duration: N/A, bitrate: N/A\n" + text, size_bytes=180)
    assert probe.probed and probe.duration_sec is None
    assert probe.fps == pytest.approx(fps)
    assert probe.resolution == "1280x720" and probe.audio_channels == channels


def test_ffmpeg_fallback_preserves_audio_only_with_cover_art() -> None:
    probe = parse_ffmpeg_probe_stderr(
        "Stream #0:0: Video: mjpeg, yuvj420p, 600x600, 90k tbr (attached pic)\n"
        "Stream #0:1: Audio: flac, 44100 Hz, stereo, s16",
        size_bytes=180,
    )
    assert probe.probed and probe.has_audio and not probe.has_video
    assert probe.width is None and probe.fps is None


def test_ffmpeg_unrecognized_input_reports_unknown_streams(tmp_path: Path) -> None:
    from vidprism.models import CookieConfig
    from vidprism.pipelines.info import run_info
    from vidprism.target import resolve_target

    ffmpeg = detect_media_tools()
    if not ffmpeg.ffmpeg_available:
        pytest.skip("requires ffmpeg for probing an unreadable input")
    tools = MediaTools(ffmpeg.ffmpeg_path, None, ffmpeg.ffmpeg_source)
    path = tmp_path / "invalid.mp4"
    path.write_bytes(b"invalid data")
    data = run_info(resolve_target(str(path)), cookies=CookieConfig(), tools=tools)
    assert data["status"] == "partial"
    assert data["metadata"]["has_audio"] is None and data["metadata"]["has_video"] is None
    assert data["degraded"][0]["code"] == "MEDIA_PROBE_FAILED"
    assert "install_hint" not in data["degraded"][0]
