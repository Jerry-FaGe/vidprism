"""Shared pytest fixtures, including synthetic multi-scene test videos generated via ffmpeg."""

from __future__ import annotations

from pathlib import Path

import pytest

from vidprism.media_tools import detect_media_tools, run_ffmpeg


@pytest.fixture(autouse=True)
def isolated_cache_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Ensure unit tests never touch the user's real OS cache, config, or bilibili-cli credentials."""
    cache_dir = tmp_path / "vidprism_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("VIDPRISM_CACHE_DIR", str(cache_dir))
    monkeypatch.setenv("VIDPRISM_CONFIG_DIR", str(tmp_path / "vidprism_config"))
    monkeypatch.setenv("VIDPRISM_BILI_CLI_DIR", str(tmp_path / "bili_cli_empty"))
    return cache_dir


@pytest.fixture(scope="session")
def synthetic_video_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("synthetic_videos")


@pytest.fixture(scope="session")
def sample_multiscene_mp4(synthetic_video_dir: Path) -> Path:
    """Generate a 12-second 640x360 H.264/AAC MP4 with 4 distinct high-contrast scenes + sine audio."""
    tools = detect_media_tools()
    if not tools.ffmpeg_available:
        pytest.skip("ffmpeg not available for generating synthetic test video")

    out_path = synthetic_video_dir / "multiscene_12s.mp4"
    if out_path.is_file():
        return out_path

    # 4 distinct visual scenes of 3s each (red, green, blue, smptebars) concatenated with a sine wave tone.
    filter_complex = (
        "color=c=red:s=640x360:d=3:r=24[v0];"
        "color=c=green:s=640x360:d=3:r=24[v1];"
        "color=c=blue:s=640x360:d=3:r=24[v2];"
        "smptebars=size=640x360:duration=3:rate=24[v3];"
        "[v0][v1][v2][v3]concat=n=4:v=1:a=0[vout];"
        "sine=frequency=440:duration=12:sample_rate=44100[aout]"
    )
    run_ffmpeg(
        [
            "-y",
            "-filter_complex",
            filter_complex,
            "-map",
            "[vout]",
            "-map",
            "[aout]",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            "-movflags",
            "+faststart",
            str(out_path),
        ],
        tools,
        command="test_fixture",
        reason="synthetic multiscene video generation",
    )
    return out_path


@pytest.fixture(scope="session")
def sample_static_mp4(synthetic_video_dir: Path) -> Path:
    """Generate an 8-second static single-color MP4 (for testing uniform sampling fallback)."""
    tools = detect_media_tools()
    if not tools.ffmpeg_available:
        pytest.skip("ffmpeg not available for generating synthetic test video")

    out_path = synthetic_video_dir / "static_8s.mp4"
    if out_path.is_file():
        return out_path

    run_ffmpeg(
        [
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=navy:s=640x360:d=8:r=24",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=330:duration=8:sample_rate=44100",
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
            "-movflags",
            "+faststart",
            str(out_path),
        ],
        tools,
        command="test_fixture",
        reason="synthetic static video generation",
    )
    return out_path
