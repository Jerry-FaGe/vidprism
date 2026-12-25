"""Local media file metadata provider (works offline, degrades cleanly without ffmpeg)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..errors import DegradedItem, ErrorCode, ffmpeg_install_hint
from ..media_tools import MediaTools, probe_media
from ..output import format_hms


def inspect_local_media(path: Path, tools: MediaTools) -> dict[str, Any]:
    """Extract normalized info fields from a local video/audio file."""
    probe = probe_media(path, tools=tools)
    degraded: list[DegradedItem] = []
    warnings: list[str] = []

    if not probe.probed and (tools.ffmpeg_available or tools.ffprobe_available):
        degraded.append(
            DegradedItem(
                component="ffmpeg",
                code=ErrorCode.MEDIA_PROBE_FAILED,
                message="Could not identify media streams. Audio and video availability are unknown.",
                fallback="Check the input file and try probing with ffprobe.",
            )
        )
    elif not probe.probed:
        degraded.append(
            DegradedItem(
                component="ffmpeg",
                code=ErrorCode.FFMPEG_MISSING,
                message="ffmpeg/ffprobe unavailable; local media metadata limited to file size.",
                fallback="Install ffmpeg or vidprism[ffmpeg] to probe duration, resolution, and streams.",
                install_hint=ffmpeg_install_hint(),
            )
        )

    metadata: dict[str, Any] = {
        "title": path.stem,
        "duration_sec": probe.duration_sec,
        "duration_hms": format_hms(probe.duration_sec) if probe.duration_sec is not None else None,
        "resolution": probe.resolution,
        "fps": probe.fps,
        "size_mb": probe.size_mb,
        "video_codec": probe.video_codec,
        "audio_codec": probe.audio_codec,
        "has_video": probe.has_video if probe.probed else None,
        "has_audio": probe.has_audio if probe.probed else None,
    }

    streams_summary: dict[str, Any] = {}
    if probe.probed:
        if probe.has_video:
            streams_summary["best_video"] = {
                "height": probe.height,
                "fps": probe.fps,
                "est_mb": probe.size_mb,
                "codec": probe.video_codec,
            }
            streams_summary["candidates"] = [
                {
                    "label": f"{probe.height or 0}p{int(round(probe.fps or 0)) if probe.fps else ''}",
                    "height": probe.height,
                    "fps": probe.fps,
                    "est_mb": probe.size_mb,
                }
            ]
        if probe.has_audio:
            est_audio_mb = (
                round((probe.duration_sec * 64 / 8) / 1024, 2)
                if probe.duration_sec
                else probe.size_mb
            )
            streams_summary["audio_only"] = {
                "codec": probe.audio_codec or "m4a",
                "est_mb": est_audio_mb,
            }

    subtitles: dict[str, Any] = {
        "available": probe.has_embedded_subtitles,
        "languages": probe.subtitle_languages,
        "source": "embedded" if probe.has_embedded_subtitles else "none",
        "saved_path": None,
        "char_count": 0,
        "excerpt": None,
    }

    return {
        "probe": probe,
        "metadata": metadata,
        "streams_summary": streams_summary,
        "subtitles": subtitles,
        "warnings": warnings,
        "degraded": degraded,
    }
