"""Shelf 2 (`listen`): Lightweight mono/stereo audio track extraction with optional slicing."""

from __future__ import annotations

import re
import tempfile
import wave
from pathlib import Path
from typing import Any, Literal

from ..cache import (
    ArtifactPublishItem,
    clip_cache_tag,
    find_cached_source,
    get_video_cache_dir,
    lookup_artifact_cache,
    publish_artifact_batch,
    resolve_output_dir,
    touch_cache_meta,
)
from ..errors import ErrorCode, ExitCode, VidprismError
from ..media_tools import MediaTools, detect_media_tools, probe_media, run_ffmpeg
from ..models import ClipRange, CookieConfig, TargetSpec, build_envelope
from ..output import format_hms
from ..providers.ytdlp import download_remote_media

AudioFormat = Literal["m4a", "mp3", "wav"]
_BITRATE_RE = re.compile(r"^(\d+)[kK]$")
_MIN_SAMPLE_RATE = 8000
_MAX_SAMPLE_RATE = 48000


def _parse_bitrate_kbps(bitrate: str) -> tuple[str, int]:
    match = _BITRATE_RE.match((bitrate or "").strip())
    if not match:
        raise VidprismError(
            f"Invalid --bitrate '{bitrate}'. Expected values like 32k, 48k, 64k, 96k, or 128k.",
            code=ErrorCode.INVALID_ARGUMENT,
            component="listen",
            exit_code=ExitCode.USAGE,
        )
    kbps = int(match.group(1))
    if not (16 <= kbps <= 320):
        raise VidprismError(
            f"--bitrate must be between 16k and 320k, got {bitrate}.",
            code=ErrorCode.INVALID_ARGUMENT,
            component="listen",
            exit_code=ExitCode.USAGE,
        )
    return f"{kbps}k", kbps


def _audio_size_warning(size_mb: float, max_mb: float, audio_format: AudioFormat) -> str | None:
    if size_mb <= max_mb:
        return None
    if audio_format == "wav":
        return (
            f"Audio track ({size_mb} MB) exceeded --max-mb {max_mb}; "
            "consider shortening the clip with --start/--end, lowering --sample-rate, "
            "or using a compressed format (--format m4a)."
        )
    return (
        f"Audio track ({size_mb} MB) exceeded --max-mb {max_mb}; "
        "consider --bitrate 32k or slicing with --start/--end."
    )


def run_listen(
    target: TargetSpec,
    *,
    cookies: CookieConfig,
    tools: MediaTools | None = None,
    out_dir: Path | None = None,
    bitrate: str = "64k",
    audio_format: AudioFormat = "m4a",
    sample_rate: int | None = None,
    mono: bool = True,
    max_mb: float = 40.0,
    clip_range: ClipRange | None = None,
    no_cache: bool = False,
    verbose: bool = False,
) -> dict[str, Any]:
    """Execute Shelf 2 (`listen`): export a compact mono/stereo audio file (or PCM WAV for ASR/DSP)."""
    norm_bitrate, kbps = _parse_bitrate_kbps(bitrate)
    if sample_rate is not None and not (_MIN_SAMPLE_RATE <= sample_rate <= _MAX_SAMPLE_RATE):
        raise VidprismError(
            f"--sample-rate must be between {_MIN_SAMPLE_RATE} and {_MAX_SAMPLE_RATE} Hz, got {sample_rate}.",
            code=ErrorCode.INVALID_ARGUMENT,
            component="listen",
            exit_code=ExitCode.USAGE,
        )
    if clip_range is not None and clip_range.end_sec is not None and clip_range.end_sec <= clip_range.start_sec:
        raise VidprismError(
            "Clip end time must be greater than start time.",
            code=ErrorCode.INVALID_ARGUMENT,
            component="listen",
            exit_code=ExitCode.USAGE,
        )

    resolved_tools = detect_media_tools() if tools is None else tools
    has_probe_tools = resolved_tools.ffmpeg_available or resolved_tools.ffprobe_available
    cache_dir = get_video_cache_dir(target.source.canonical_id, create=True)
    output_dir = resolve_output_dir(target.source.canonical_id, out_dir)
    touch_cache_meta(cache_dir, target.source)

    warnings: list[str] = list(target.warnings)
    channels = 1 if mono else 2
    ch_tag = "mono" if mono else "stereo"
    c_tag = clip_cache_tag(clip_range)
    if sample_rate is not None:
        effective_sr = sample_rate
    elif audio_format == "wav":
        effective_sr = 16000
    else:
        effective_sr = 24000 if (mono and kbps <= 64) else 44100

    reported_bitrate: str | None = None if audio_format == "wav" else norm_bitrate
    cache_params: dict[str, Any] = {
        "format": audio_format,
        "bitrate": reported_bitrate,
        "sample_rate": effective_sr,
        "channels": channels,
        "clip": c_tag,
    }

    # 1. Cache hit check (contract-verified; soft --max-mb warning evaluated dynamically).
    cached_entry = (
        None
        if no_cache
        else lookup_artifact_cache(
            output_dir,
            canonical_id=target.source.canonical_id,
            command="listen",
            params=cache_params,
        )
    )
    if cached_entry is not None:
        cached_path = output_dir / cached_entry["files"][0]
        probe = probe_media(cached_path, tools=resolved_tools)
        size_warn = _audio_size_warning(probe.size_mb, max_mb, audio_format)
        if size_warn:
            warnings.append(size_warn)
        return build_envelope(
            "listen",
            status="ok",
            source=target.source,
            payload={
                "artifact": {
                    "path": str(cached_path),
                    "format": audio_format,
                    "size_mb": probe.size_mb,
                    "duration_sec": probe.duration_sec,
                    "duration_hms": format_hms(probe.duration_sec) if probe.duration_sec is not None else None,
                    "clip_range": clip_range.to_dict(format_hms) if clip_range is not None else None,
                    "bitrate": reported_bitrate,
                    "sample_rate": effective_sr,
                    "channels": channels,
                    "cached": True,
                }
            },
            warnings=warnings,
        )

    if audio_format == "wav":
        preferred_name = f"listen_pcm16_sr{effective_sr}_{ch_tag}_{c_tag}.wav"
    else:
        sr_tag = f"_sr{effective_sr}" if sample_rate is not None else ""
        preferred_name = f"listen_{norm_bitrate}{sr_tag}_{ch_tag}_{c_tag}.{audio_format}"

    # Audio encoding requires ffmpeg.
    resolved_tools.require_ffmpeg("listen", "Audio extraction and encoding")

    # 2. Acquire source (prefer local -> cached audio -> cached video -> remote audio-only download).
    range_already_applied = False
    if target.source.kind == "local" and target.local_path is not None:
        src_path = target.local_path
    else:
        assert target.source.url is not None
        cached_src = None
        if not no_cache:
            cached_src = find_cached_source(cache_dir, "audio")
            if cached_src is None:
                cached_video = find_cached_source(cache_dir, "video")
                if cached_video is not None:
                    v_probe = probe_media(cached_video, tools=resolved_tools)
                    if not has_probe_tools or v_probe.has_audio:
                        cached_src = cached_video
        if cached_src is not None:
            src_path = cached_src
        else:
            source_dir = cache_dir / "source"
            dl_prefix = f"aclip_{c_tag}" if clip_range is not None else "audio_best"
            src_path, range_already_applied = download_remote_media(
                target.source.url,
                source_dir,
                prefix=dl_prefix,
                format_selector="bestaudio[ext=m4a]/bestaudio/best",
                cookies=cookies,
                tools=resolved_tools,
                merge_output_format=None,
                clip_range=clip_range,
                part=target.source.part,
                verbose=verbose,
            )

    if clip_range is not None and not range_already_applied and clip_range.start_sec > 0.0:
        source_duration = probe_media(src_path, tools=resolved_tools).duration_sec
        if source_duration is not None and clip_range.start_sec >= source_duration:
            raise VidprismError(
                f"Clip start ({format_hms(clip_range.start_sec)}) is at or beyond source duration ({format_hms(source_duration)}).",
                code=ErrorCode.INVALID_ARGUMENT,
                component="listen",
                exit_code=ExitCode.USAGE,
            )

    # 3. Transcode via ffmpeg into isolated staging dir, then publish atomically under lock.
    with tempfile.TemporaryDirectory(prefix="vidprism_listen_") as tmp_dir_str:
        staged_path = Path(tmp_dir_str) / f"staged.{audio_format}"
        args: list[str] = ["-y"]
        if clip_range is not None and not range_already_applied:
            args.extend(["-ss", f"{clip_range.start_sec:.3f}"])
        args.extend(["-i", str(src_path)])
        if clip_range is not None and not range_already_applied and clip_range.end_sec is not None:
            span = max(0.001, clip_range.end_sec - clip_range.start_sec)
            args.extend(["-t", f"{span:.3f}"])

        args.extend(["-vn", "-ac", str(channels), "-ar", str(effective_sr)])
        if audio_format == "m4a":
            args.extend(["-c:a", "aac", "-b:a", norm_bitrate, "-movflags", "+faststart"])
        elif audio_format == "mp3":
            args.extend(["-c:a", "libmp3lame", "-b:a", norm_bitrate])
        else:
            args.extend(["-c:a", "pcm_s16le"])
        args.append(str(staged_path))

        run_ffmpeg(args, resolved_tools, command="listen", reason="audio track encoding", timeout=600.0)

        probe = probe_media(staged_path, tools=resolved_tools)
        has_audio = probe.has_audio if has_probe_tools else True
        if audio_format == "wav":
            try:
                with wave.open(str(staged_path), "rb") as wav_file:
                    has_audio = wav_file.getnframes() > 0
            except (EOFError, wave.Error):
                has_audio = False
        if not has_audio:
            raise VidprismError(
                "The requested clip produced no audio frames.",
                code=ErrorCode.TRANSCODE_FAILED,
                component="listen",
                exit_code=ExitCode.RUNTIME_ERROR,
            )

        def _build_audio_payload(final_paths: list[Path]) -> dict[str, Any]:
            final_file = final_paths[0]
            return {
                "artifact": {
                    "path": str(final_file),
                    "format": audio_format,
                    "size_mb": probe.size_mb,
                    "duration_sec": probe.duration_sec,
                    "duration_hms": format_hms(probe.duration_sec) if probe.duration_sec is not None else None,
                    "clip_range": clip_range.to_dict(format_hms) if clip_range is not None else None,
                    "bitrate": reported_bitrate,
                    "sample_rate": effective_sr,
                    "channels": channels,
                    "cached": False,
                }
            }

        published, index_warnings = publish_artifact_batch(
            output_dir,
            [
                ArtifactPublishItem(
                    canonical_id=target.source.canonical_id,
                    command="listen",
                    params=cache_params,
                    staged_files=[staged_path],
                    preferred_names=[preferred_name],
                    payload_builder=_build_audio_payload,
                    reuse_existing=not no_cache,
                )
            ],
        )

    warnings.extend(index_warnings)
    pub = published[0]
    artifact = dict(pub.payload["artifact"])
    artifact["path"] = str(pub.paths[0])
    artifact["cached"] = pub.reused_existing
    size_warn = _audio_size_warning(float(artifact["size_mb"]), max_mb, audio_format)
    if size_warn:
        warnings.append(size_warn)

    return build_envelope(
        "listen",
        status="ok",
        source=target.source,
        payload={"artifact": artifact},
        warnings=warnings,
    )
