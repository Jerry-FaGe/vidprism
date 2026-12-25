"""FFmpeg / FFprobe discovery (FFMPEG_PATH -> PATH -> imageio-ffmpeg) and dual-track media probing."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .errors import ErrorCode, ExitCode, VidprismError, make_ffmpeg_missing_error
from .models import MediaProbe

FFmpegSource = Literal["env", "system", "imageio-ffmpeg", "missing"]

_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_BITRATE_RE = re.compile(r"bitrate:\s*(\d+)\s*kb/s")
_VIDEO_STREAM_RE = re.compile(r"Stream #\d+:\d+(?:\[[^\]]*\])?(?:\([^)]*\))?:\s*Video:\s*([A-Za-z0-9_+-]+)(.*)")
_AUDIO_STREAM_RE = re.compile(r"Stream #\d+:\d+(?:\[[^\]]*\])?(?:\([^)]*\))?:\s*Audio:\s*([A-Za-z0-9_+-]+)(.*)")
_SUBTITLE_STREAM_RE = re.compile(r"Stream #\d+:\d+(?:\[[^\]]*\])?(?:\(([^)]*)\))?:\s*Subtitle:")
_RESOLUTION_RE = re.compile(r"(?:,\s*|\s)(\d{2,5})x(\d{2,5})(?:\s|,|\[|$)")
_FPS_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:fps|tbr)")
_AUDIO_KBPS_RE = re.compile(r"(\d+)\s*kb/s")


@dataclass(slots=True)
class MediaTools:
    """Resolved ffmpeg and ffprobe executables."""

    ffmpeg_path: str | None
    ffprobe_path: str | None
    ffmpeg_source: FFmpegSource

    @property
    def ffmpeg_available(self) -> bool:
        return self.ffmpeg_path is not None

    @property
    def ffprobe_available(self) -> bool:
        return self.ffprobe_path is not None

    def require_ffmpeg(self, command: str, reason: str) -> str:
        if not self.ffmpeg_path:
            raise make_ffmpeg_missing_error(command, reason)
        return self.ffmpeg_path


def _resolve_binary_from_path(raw: str, names: tuple[str, ...]) -> str | None:
    candidate = Path(raw).expanduser()
    if candidate.is_file():
        return str(candidate.resolve())
    if candidate.is_dir():
        for name in names:
            exe = candidate / name
            if exe.is_file():
                return str(exe.resolve())
    found = shutil.which(raw)
    return found


def _try_imageio_ffmpeg() -> str | None:
    try:
        import imageio_ffmpeg

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).is_file():
            return str(Path(exe).resolve())
    except Exception:
        return None
    return None


def detect_media_tools(
    env: Mapping[str, str] | None = None,
    *,
    allow_imageio: bool = True,
) -> MediaTools:
    """Detect ffmpeg & ffprobe strictly in priority order:
    1. `FFMPEG_PATH` environment variable
    2. System `PATH`
    3. Optional `imageio-ffmpeg` package (`vidprism[ffmpeg]`)
    """
    environ = os.environ if env is None else env

    ffmpeg_path: str | None = None
    ffmpeg_source: FFmpegSource = "missing"

    env_ffmpeg = (environ.get("FFMPEG_PATH") or "").strip()
    if env_ffmpeg:
        resolved = _resolve_binary_from_path(env_ffmpeg, ("ffmpeg.exe", "ffmpeg"))
        if resolved:
            ffmpeg_path = resolved
            ffmpeg_source = "env"

    if ffmpeg_path is None:
        sys_ffmpeg = shutil.which("ffmpeg")
        if sys_ffmpeg:
            ffmpeg_path = sys_ffmpeg
            ffmpeg_source = "system"

    if ffmpeg_path is None and allow_imageio:
        bundled = _try_imageio_ffmpeg()
        if bundled:
            ffmpeg_path = bundled
            ffmpeg_source = "imageio-ffmpeg"

    # Resolve ffprobe (note: imageio-ffmpeg intentionally does NOT ship ffprobe).
    ffprobe_path: str | None = None
    env_ffprobe = (environ.get("FFPROBE_PATH") or "").strip()
    if env_ffprobe:
        ffprobe_path = _resolve_binary_from_path(env_ffprobe, ("ffprobe.exe", "ffprobe"))
    if ffprobe_path is None and ffmpeg_path:
        sibling_dir = Path(ffmpeg_path).parent
        for name in ("ffprobe.exe", "ffprobe"):
            sibling = sibling_dir / name
            if sibling.is_file():
                ffprobe_path = str(sibling.resolve())
                break
    if ffprobe_path is None:
        ffprobe_path = shutil.which("ffprobe")

    return MediaTools(
        ffmpeg_path=ffmpeg_path,
        ffprobe_path=ffprobe_path,
        ffmpeg_source=ffmpeg_source,
    )


def run_ffmpeg(
    args: list[str],
    tools: MediaTools,
    *,
    command: str = "ffmpeg",
    reason: str = "Media processing",
    timeout: float | None = 600.0,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Execute ffmpeg silently (never writes to parent stdout/stderr)."""
    exe = tools.require_ffmpeg(command, reason)
    cmd = [exe, "-hide_banner", "-nostdin", *args]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise VidprismError(
            f"ffmpeg timed out during {reason}.",
            code=ErrorCode.TRANSCODE_FAILED,
            component="ffmpeg",
            exit_code=ExitCode.RUNTIME_ERROR,
        ) from exc
    except OSError as exc:
        raise VidprismError(
            f"Failed to execute ffmpeg ({exe}): {exc}",
            code=ErrorCode.TRANSCODE_FAILED,
            component="ffmpeg",
            exit_code=ExitCode.RUNTIME_ERROR,
        ) from exc

    if check and proc.returncode != 0:
        tail = "\n".join((proc.stderr or "").strip().splitlines()[-6:])
        raise VidprismError(
            f"ffmpeg failed during {reason} (exit {proc.returncode}): {tail}",
            code=ErrorCode.TRANSCODE_FAILED,
            component="ffmpeg",
            exit_code=ExitCode.RUNTIME_ERROR,
        )
    return proc


def _parse_fraction(raw: str | None) -> float | None:
    if not raw or raw in {"0/0", "N/A"}:
        return None
    if "/" in raw:
        num, den = raw.split("/", 1)
        try:
            d = float(den)
            return round(float(num) / d, 3) if d > 0 else None
        except ValueError:
            return None
    try:
        val = float(raw)
        return round(val, 3) if val > 0 else None
    except ValueError:
        return None


def _probe_with_ffprobe(path: Path, ffprobe_path: str, size_bytes: int) -> MediaProbe | None:
    cmd = [
        ffprobe_path,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30.0,
            check=False,
        )
        if proc.returncode != 0:
            return None
        data = json.loads(proc.stdout)
    except Exception:
        return None

    fmt = data.get("format") or {}
    streams = data.get("streams") or []
    if not streams:
        return None

    duration_sec: float | None = None
    try:
        if fmt.get("duration") is not None:
            duration_sec = round(float(fmt["duration"]), 2)
    except (ValueError, TypeError):
        pass

    total_bitrate_kbps: int | None = None
    try:
        if fmt.get("bit_rate") is not None:
            total_bitrate_kbps = int(int(fmt["bit_rate"]) / 1000)
    except (ValueError, TypeError):
        pass

    probe = MediaProbe(
        size_bytes=size_bytes,
        duration_sec=duration_sec,
        total_bitrate_kbps=total_bitrate_kbps,
        probed=True,
    )

    for stream in streams:
        codec_type = stream.get("codec_type")
        if codec_type == "video" and not probe.has_video:
            # Skip attached cover art (mjpeg/png with attached_pic disposition).
            if (stream.get("disposition") or {}).get("attached_pic") == 1:
                continue
            probe.has_video = True
            probe.video_codec = stream.get("codec_name")
            if stream.get("width"):
                probe.width = int(stream["width"])
            if stream.get("height"):
                probe.height = int(stream["height"])
            probe.fps = _parse_fraction(stream.get("avg_frame_rate")) or _parse_fraction(
                stream.get("r_frame_rate")
            )
        elif codec_type == "audio" and not probe.has_audio:
            probe.has_audio = True
            probe.audio_codec = stream.get("codec_name")
            if stream.get("channels"):
                probe.audio_channels = int(stream["channels"])
            try:
                if stream.get("bit_rate"):
                    probe.audio_bitrate_kbps = int(int(stream["bit_rate"]) / 1000)
            except (ValueError, TypeError):
                pass
        elif codec_type == "subtitle":
            probe.has_embedded_subtitles = True
            lang = (stream.get("tags") or {}).get("language") or "und"
            if lang not in probe.subtitle_languages:
                probe.subtitle_languages.append(str(lang))

    return probe


def parse_ffmpeg_probe_stderr(stderr: str, size_bytes: int) -> MediaProbe:
    """Parse stream metadata from `ffmpeg -hide_banner -i <file>` stderr output.

    Crucial fallback when only `imageio-ffmpeg` (which lacks `ffprobe`) is installed.
    """
    probe = MediaProbe(size_bytes=size_bytes, probed=True)

    if dur := _DURATION_RE.search(stderr):
        h, m, s = int(dur.group(1)), int(dur.group(2)), float(dur.group(3))
        probe.duration_sec = round(h * 3600 + m * 60 + s, 2)

    if br := _BITRATE_RE.search(stderr):
        probe.total_bitrate_kbps = int(br.group(1))

    for line in stderr.splitlines():
        if not probe.has_video and (vm := _VIDEO_STREAM_RE.search(line)):
            if "attached pic" in line.lower():
                continue
            probe.has_video = True
            probe.video_codec = vm.group(1).lower()
            rest = vm.group(2)
            if rm := _RESOLUTION_RE.search(rest):
                probe.width = int(rm.group(1))
                probe.height = int(rm.group(2))
            if fm := _FPS_RE.search(rest):
                probe.fps = round(float(fm.group(1)), 3)
        elif not probe.has_audio and (am := _AUDIO_STREAM_RE.search(line)):
            probe.has_audio = True
            probe.audio_codec = am.group(1).lower()
            rest = am.group(2).lower()
            if "mono" in rest:
                probe.audio_channels = 1
            elif "stereo" in rest:
                probe.audio_channels = 2
            elif "5.1" in rest:
                probe.audio_channels = 6
            if kb := _AUDIO_KBPS_RE.search(rest):
                probe.audio_bitrate_kbps = int(kb.group(1))
        elif sm := _SUBTITLE_STREAM_RE.search(line):
            probe.has_embedded_subtitles = True
            lang = (sm.group(1) or "und").strip()
            if lang not in probe.subtitle_languages:
                probe.subtitle_languages.append(lang)

    # The probe command normally exits nonzero even for a valid input with no output.
    # Recognized streams distinguish a successful probe from diagnostic text alone.
    probe.probed = probe.has_video or probe.has_audio or probe.has_embedded_subtitles
    return probe


def probe_media(path: Path, tools: MediaTools | None = None) -> MediaProbe:
    """Probe local media file via ffprobe, falling back to `ffmpeg -i` stderr parsing."""
    resolved_tools = detect_media_tools() if tools is None else tools
    size_bytes = path.stat().st_size

    if resolved_tools.ffprobe_path:
        probed = _probe_with_ffprobe(path, resolved_tools.ffprobe_path, size_bytes)
        if probed is not None:
            return probed

    if resolved_tools.ffmpeg_path:
        proc = run_ffmpeg(
            ["-i", str(path)],
            resolved_tools,
            command="probe",
            reason="media probing",
            timeout=30.0,
            check=False,
        )
        return parse_ffmpeg_probe_stderr(proc.stderr or "", size_bytes)

    return MediaProbe(size_bytes=size_bytes, probed=False)
