"""Shelf 1 (`watch`): Size-capped playable MP4 with smart fast-path, slicing, and long-video guardrail."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import Any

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
from ..errors import ErrorCode, ExitCode, VidprismError, make_ffmpeg_missing_error
from ..media_tools import MediaTools, detect_media_tools, probe_media, run_ffmpeg
from ..models import ClipRange, CookieConfig, MediaProbe, TargetSpec, build_envelope
from ..output import format_hms
from ..providers.ytdlp import download_remote_media

DEFAULT_MAX_MB = 80.0
DEFAULT_MAX_HEIGHT = 720
DEFAULT_MAX_FPS = 30
DEFAULT_MAX_DURATION_SEC = 1200.0
_SILENT_MARKER = ".silent_confirmed"


def _validate_clip(clip_range: ClipRange | None) -> None:
    if clip_range is None:
        return
    if clip_range.start_sec < 0:
        raise VidprismError(
            "Clip start time must be >= 0.",
            code=ErrorCode.INVALID_ARGUMENT,
            component="watch",
            exit_code=ExitCode.USAGE,
        )
    if clip_range.end_sec is not None and clip_range.end_sec <= clip_range.start_sec:
        raise VidprismError(
            f"Clip end time ({format_hms(clip_range.end_sec)}) must be greater than start time ({format_hms(clip_range.start_sec)}).",
            code=ErrorCode.INVALID_ARGUMENT,
            component="watch",
            exit_code=ExitCode.USAGE,
        )


def _build_artifact_dict(
    path: Path,
    *,
    max_mb: float,
    clip_range: ClipRange | None,
    transcoded: bool,
    cached: bool,
    tools: MediaTools,
    probe: MediaProbe | None = None,
) -> dict[str, Any]:
    if probe is None:
        probe = probe_media(path, tools=tools)
    return {
        "path": str(path),
        "format": path.suffix.lstrip(".").lower() or "mp4",
        "size_mb": probe.size_mb,
        "max_mb": round(max_mb, 2),
        "duration_sec": probe.duration_sec,
        "duration_hms": format_hms(probe.duration_sec) if probe.duration_sec is not None else None,
        "clip_range": clip_range.to_dict(format_hms) if clip_range is not None else None,
        "resolution": probe.resolution,
        "fps": probe.fps,
        "video_codec": probe.video_codec,
        "audio_codec": probe.audio_codec,
        "transcoded": transcoded,
        "cached": cached,
    }


def _compute_effective_duration(
    clip_range: ClipRange | None,
    source_duration: float | None,
    delivered_duration: float | None = None,
) -> float | None:
    """Compute canonical planned duration (rounded to ms) used consistently by guardrail checks."""
    if clip_range is not None:
        if clip_range.end_sec is not None:
            effective_end = (
                min(clip_range.end_sec, source_duration)
                if source_duration is not None
                else clip_range.end_sec
            )
            return round(max(0.0, effective_end - clip_range.start_sec), 3)
        if source_duration is not None:
            return round(max(0.0, source_duration - clip_range.start_sec), 3)
        return round(delivered_duration, 3) if delivered_duration is not None else None
    if source_duration is not None:
        return round(source_duration, 3)
    return round(delivered_duration, 3) if delivered_duration is not None else None


def _enforce_duration_guardrail(
    effective_dur: float | None,
    *,
    max_duration_sec: float,
    allow_long: bool,
    source: Any,
) -> None:
    if allow_long or effective_dur is None:
        return
    if round(effective_dur, 3) > round(max_duration_sec, 3):
        raise VidprismError(
            f"Video duration ({format_hms(effective_dur)}) exceeds the {format_hms(max_duration_sec)} watch guardrail.",
            code=ErrorCode.LONG_VIDEO_GUARDRAIL,
            component="guardrail",
            exit_code=ExitCode.RUNTIME_ERROR,
            fallback=(
                "Narrow with --start/--end (e.g. --start 00:00 --end 10:00), "
                "use `vidprism listen` or `vidprism frames` to skim first, "
                "or pass --allow-long to override."
            ),
            extra={
                "source": source,
                "duration_sec": round(effective_dur, 3),
                "duration_hms": format_hms(effective_dur),
                "max_duration_sec": max_duration_sec,
            },
        )


def _transcode_size_capped(
    src_path: Path,
    out_path: Path,
    *,
    tools: MediaTools,
    max_mb: float,
    max_height: int,
    max_fps: int,
    clip_range: ClipRange | None,
    range_already_applied: bool,
    src_duration: float | None,
    src_height: int | None,
    src_fps: float | None,
    has_audio: bool,
) -> None:
    if clip_range is not None and not range_already_applied:
        target_dur = clip_range.duration(src_duration) or src_duration or 60.0
    else:
        target_dur = src_duration or 60.0
    target_dur = max(1.0, float(target_dur))

    tmp_path = out_path.with_suffix(".tmp.mp4")

    for safety in (0.88, 0.72):
        if has_audio:
            audio_kbps = 96 if (target_dur <= 600 and max_mb >= 10.0) else (64 if max_mb >= 2.0 else 32)
            audio_channels = 2 if (target_dur <= 600 and max_mb >= 10.0) else 1
        else:
            audio_kbps = 0
            audio_channels = 0

        total_budget_kbps = (max_mb * safety * 8192.0) / target_dur
        raw_video_kbps = total_budget_kbps - audio_kbps
        max_sensible_vbr = 8000.0 if max_height >= 1080 else (4500.0 if max_height >= 720 else 2200.0)
        video_kbps = int(max(80.0, min(max_sensible_vbr, raw_video_kbps)))

        target_h = min(max_height, src_height or max_height)
        if video_kbps < 200:
            target_h = min(target_h, 360)
        elif video_kbps < 420:
            target_h = min(target_h, 480)
        # Ensure even height for yuv420p / libx264.
        target_h = max(144, target_h - (target_h % 2))

        vf_parts = [f"scale=-2:'min(ih,{target_h})'"]
        if src_fps is None or src_fps > max_fps + 0.5:
            vf_parts.append(f"fps={max_fps}")
        vf_expr = ",".join(vf_parts)

        args: list[str] = ["-y"]
        if clip_range is not None and not range_already_applied:
            args.extend(["-ss", f"{clip_range.start_sec:.3f}"])
        args.extend(["-i", str(src_path)])
        if clip_range is not None and not range_already_applied and clip_range.end_sec is not None:
            span = max(0.001, clip_range.end_sec - clip_range.start_sec)
            args.extend(["-t", f"{span:.3f}"])

        args.extend(
            [
                "-vf",
                vf_expr,
                "-c:v",
                "libx264",
                "-preset",
                "fast",
                "-pix_fmt",
                "yuv420p",
                "-b:v",
                f"{video_kbps}k",
                "-maxrate",
                f"{int(video_kbps * 1.15)}k",
                "-bufsize",
                f"{int(max(video_kbps * 2, 200))}k",
            ]
        )
        if has_audio:
            args.extend(["-c:a", "aac", "-b:a", f"{audio_kbps}k", "-ac", str(audio_channels)])
        else:
            args.append("-an")
        args.extend(["-movflags", "+faststart", str(tmp_path)])

        run_ffmpeg(args, tools, command="watch", reason="size-capped video transcoding", timeout=900.0)
        actual_mb = tmp_path.stat().st_size / (1024 * 1024)
        if actual_mb <= max_mb:
            break

    if tmp_path.is_file():
        tmp_path.replace(out_path)


def run_watch(
    target: TargetSpec,
    *,
    cookies: CookieConfig,
    tools: MediaTools | None = None,
    out_dir: Path | None = None,
    max_mb: float = DEFAULT_MAX_MB,
    max_height: int = DEFAULT_MAX_HEIGHT,
    max_fps: int = DEFAULT_MAX_FPS,
    clip_range: ClipRange | None = None,
    max_duration_sec: float = DEFAULT_MAX_DURATION_SEC,
    allow_long: bool = False,
    no_cache: bool = False,
    verbose: bool = False,
) -> dict[str, Any]:
    """Execute Shelf 1 (`watch`): deliver a size-bounded playable MP4."""
    if max_mb <= 0.1:
        raise VidprismError(
            f"--max-mb must be > 0.1, got {max_mb}.",
            code=ErrorCode.INVALID_ARGUMENT,
            component="watch",
            exit_code=ExitCode.USAGE,
        )
    if max_height < 144:
        raise VidprismError(
            f"--max-height must be >= 144, got {max_height}.",
            code=ErrorCode.INVALID_ARGUMENT,
            component="watch",
            exit_code=ExitCode.USAGE,
        )
    if max_fps < 1:
        raise VidprismError(
            f"--max-fps must be >= 1, got {max_fps}.",
            code=ErrorCode.INVALID_ARGUMENT,
            component="watch",
            exit_code=ExitCode.USAGE,
        )
    _validate_clip(clip_range)
    effective_max_mb = round(float(max_mb), 3)

    resolved_tools = detect_media_tools() if tools is None else tools
    has_probe_tools = resolved_tools.ffmpeg_available or resolved_tools.ffprobe_available
    cache_dir = get_video_cache_dir(target.source.canonical_id, create=True)
    output_dir = resolve_output_dir(target.source.canonical_id, out_dir)
    touch_cache_meta(cache_dir, target.source)

    warnings: list[str] = list(target.warnings)
    c_tag = clip_cache_tag(clip_range)
    mb_tag = f"{effective_max_mb:g}".replace(".", "p")
    cache_params: dict[str, Any] = {
        "max_mb": effective_max_mb,
        "max_height": max_height,
        "max_fps": max_fps,
        "clip": c_tag,
    }

    # 1. Cache hit check (contract-verified, audio-checked, and duration-guardrail enforced).
    silent_marker = cache_dir / "source" / _SILENT_MARKER
    cached_entry = (
        None
        if no_cache
        else lookup_artifact_cache(
            output_dir,
            canonical_id=target.source.canonical_id,
            command="watch",
            params=cache_params,
        )
    )
    if cached_entry is not None:
        cached_path = output_dir / cached_entry["files"][0]
        cached_probe = probe_media(cached_path, tools=resolved_tools)
        cached_video_ok = (not has_probe_tools) or cached_probe.has_video
        cached_audio_ok = (
            target.source.kind == "local"
            or not has_probe_tools
            or cached_probe.has_audio
            or silent_marker.is_file()
        )
        if cached_video_ok and cached_audio_ok:
            cached_payload = cached_entry.get("payload") or {}
            stored_eff_dur = cached_payload.get("effective_duration_sec")
            cached_eff_dur = (
                float(stored_eff_dur)
                if isinstance(stored_eff_dur, (int, float))
                else _compute_effective_duration(clip_range, None, cached_probe.duration_sec)
            )
            _enforce_duration_guardrail(
                cached_eff_dur,
                max_duration_sec=max_duration_sec,
                allow_long=allow_long,
                source=target.source,
            )
            cached_art = cached_payload.get("artifact") or {}
            was_transcoded = bool(cached_art.get("transcoded", False))
            artifact = _build_artifact_dict(
                cached_path,
                max_mb=effective_max_mb,
                clip_range=clip_range,
                transcoded=was_transcoded,
                cached=True,
                tools=resolved_tools,
                probe=cached_probe,
            )
            if artifact["size_mb"] > effective_max_mb:
                warnings.append(
                    f"Final output ({artifact['size_mb']} MB) slightly exceeded --max-mb {effective_max_mb}; "
                    "consider narrowing with --start/--end or lowering --max-height."
                )
            return build_envelope(
                "watch",
                status="ok",
                source=target.source,
                payload={"artifact": artifact},
                warnings=warnings,
            )

    preferred_name = f"watch_h{max_height}_fps{max_fps}_mb{mb_tag}_{c_tag}.mp4"

    # 2. Acquire source & enforce long-video guardrail before heavy work.
    range_already_applied = False
    known_total_duration: float | None = None

    if target.source.kind == "local" and target.local_path is not None:
        src_path = target.local_path
        src_probe = probe_media(src_path, tools=resolved_tools)
        known_total_duration = src_probe.duration_sec
    else:
        assert target.source.url is not None
        cached_raw = None if no_cache else find_cached_source(cache_dir, "video")
        usable_cached_raw: Path | None = None
        usable_cached_probe = None
        if cached_raw is not None:
            candidate_probe = probe_media(cached_raw, tools=resolved_tools)
            if not has_probe_tools or (
                candidate_probe.has_video and (candidate_probe.has_audio or silent_marker.is_file())
            ):
                usable_cached_raw = cached_raw
                usable_cached_probe = candidate_probe

        if usable_cached_raw is not None and usable_cached_probe is not None:
            src_path = usable_cached_raw
            src_probe = usable_cached_probe
            known_total_duration = src_probe.duration_sec
        else:
            source_dir = cache_dir / "source"
            if resolved_tools.ffmpeg_available:
                fmt_sel = (
                    f"bestvideo[height<={max_height}][vcodec^=avc1]+bestaudio[ext=m4a]/"
                    f"bestvideo[height<={max_height}]+bestaudio/"
                    f"best[height<={max_height}]/best"
                )
            else:
                if clip_range is not None:
                    raise make_ffmpeg_missing_error("watch", "Video clipping (--start/--end)")
                fmt_sel = (
                    f"best[ext=mp4][height<={max_height}][vcodec!=none][acodec!=none]/"
                    f"best[ext=mp4][vcodec!=none][acodec!=none]"
                )

            remote_has_audio: bool | None = None

            def _pre_download_check(entry: dict[str, Any]) -> None:
                nonlocal known_total_duration, remote_has_audio
                raw_dur = entry.get("duration")
                if isinstance(raw_dur, (int, float)):
                    known_total_duration = float(raw_dur)

                formats = entry.get("formats") or []
                if isinstance(formats, list) and formats:
                    remote_has_audio = any(
                        isinstance(f, dict) and f.get("acodec") not in (None, "none") for f in formats
                    )

                eff_dur = _compute_effective_duration(clip_range, known_total_duration)
                _enforce_duration_guardrail(
                    eff_dur,
                    max_duration_sec=max_duration_sec,
                    allow_long=allow_long,
                    source=target.source,
                )

            dl_prefix = f"clip_{c_tag}_h{max_height}" if clip_range is not None else f"video_h{max_height}"
            try:
                src_path, range_already_applied = download_remote_media(
                    target.source.url,
                    source_dir,
                    prefix=dl_prefix,
                    format_selector=fmt_sel,
                    cookies=cookies,
                    tools=resolved_tools,
                    merge_output_format="mp4",
                    clip_range=clip_range,
                    part=target.source.part,
                    pre_download_check=_pre_download_check,
                    verbose=verbose,
                )
            except VidprismError as exc:
                if exc.code == ErrorCode.LONG_VIDEO_GUARDRAIL:
                    raise
                if not resolved_tools.ffmpeg_available:
                    raise make_ffmpeg_missing_error(
                        "watch",
                        "Merging separate video/audio streams (DASH)",
                    ) from None
                raise
            src_probe = probe_media(src_path, tools=resolved_tools)
            if known_total_duration is None and not range_already_applied:
                known_total_duration = src_probe.duration_sec

            # Verify downloaded remote video actually carries audio when remote streams have audio.
            if has_probe_tools and not src_probe.has_audio:
                if remote_has_audio is False:
                    source_dir.mkdir(parents=True, exist_ok=True)
                    silent_marker.write_text("silent\n", encoding="utf-8")
                else:
                    try:
                        src_path.unlink()
                    except OSError:
                        pass
                    raise VidprismError(
                        "Downloaded video stream is missing its audio track (incomplete DASH download or mux).",
                        code=ErrorCode.DOWNLOAD_FAILED,
                        component="watch",
                        exit_code=ExitCode.RUNTIME_ERROR,
                        fallback="Re-run with --no-cache to retry downloading both video and audio streams.",
                        extra={"source": target.source},
                    )

    if clip_range is not None and known_total_duration is not None and clip_range.start_sec >= known_total_duration:
        raise VidprismError(
            f"Clip start ({format_hms(clip_range.start_sec)}) is at or beyond video duration ({format_hms(known_total_duration)}).",
            code=ErrorCode.INVALID_ARGUMENT,
            component="watch",
            exit_code=ExitCode.USAGE,
        )

    # Guardrail check using unified planned/effective duration (never mixes full duration with trimmed clip).
    effective_dur = _compute_effective_duration(
        clip_range,
        known_total_duration,
        src_probe.duration_sec,
    )
    _enforce_duration_guardrail(
        effective_dur,
        max_duration_sec=max_duration_sec,
        allow_long=allow_long,
        source=target.source,
    )

    # 3. Fast path vs budgeted transcode into isolated staging dir, then publish atomically under lock.
    needs_trim = clip_range is not None and not range_already_applied
    within_size = src_probe.size_mb <= effective_max_mb
    within_height = src_probe.height is None or src_probe.height <= max_height
    within_fps = src_probe.fps is None or src_probe.fps <= max_fps + 0.5
    is_mp4_compatible = (
        src_path.suffix.lower() == ".mp4"
        and (src_probe.video_codec in {None, "h264"})
        and (src_probe.audio_codec in {None, "aac"})
    )

    with tempfile.TemporaryDirectory(prefix="vidprism_watch_") as tmp_dir_str:
        staged_mp4 = Path(tmp_dir_str) / "staged.mp4"
        if not needs_trim and within_size and within_height and within_fps and is_mp4_compatible:
            if resolved_tools.ffmpeg_available:
                run_ffmpeg(
                    ["-y", "-i", str(src_path), "-c", "copy", "-movflags", "+faststart", str(staged_mp4)],
                    resolved_tools,
                    command="watch",
                    reason="MP4 faststart remux",
                    timeout=180.0,
                )
            else:
                shutil.copy2(src_path, staged_mp4)
            transcoded = False
        else:
            if not resolved_tools.ffmpeg_available:
                reason = (
                    "Video clipping (--start/--end)"
                    if needs_trim
                    else f"Transcoding video ({src_probe.size_mb} MB) to fit within {effective_max_mb} MB / {max_height}p"
                )
                raise make_ffmpeg_missing_error("watch", reason)

            _transcode_size_capped(
                src_path,
                staged_mp4,
                tools=resolved_tools,
                max_mb=effective_max_mb,
                max_height=max_height,
                max_fps=max_fps,
                clip_range=clip_range,
                range_already_applied=range_already_applied,
                src_duration=src_probe.duration_sec or known_total_duration,
                src_height=src_probe.height,
                src_fps=src_probe.fps,
                has_audio=src_probe.has_audio if src_probe.probed else True,
            )
            transcoded = True

        staged_probe = probe_media(staged_mp4, tools=resolved_tools)
        if has_probe_tools and not staged_probe.has_video:
            raise VidprismError(
                "The requested clip produced no video track.",
                code=ErrorCode.TRANSCODE_FAILED,
                component="watch",
                exit_code=ExitCode.RUNTIME_ERROR,
            )

        def _build_published_payload(final_paths: list[Path]) -> dict[str, Any]:
            art = _build_artifact_dict(
                final_paths[0],
                max_mb=effective_max_mb,
                clip_range=clip_range,
                transcoded=transcoded,
                cached=False,
                tools=resolved_tools,
                probe=staged_probe,
            )
            return {
                "artifact": art,
                "effective_duration_sec": effective_dur,
            }

        published, index_warnings = publish_artifact_batch(
            output_dir,
            [
                ArtifactPublishItem(
                    canonical_id=target.source.canonical_id,
                    command="watch",
                    params=cache_params,
                    staged_files=[staged_mp4],
                    preferred_names=[preferred_name],
                    payload_builder=_build_published_payload,
                    # Do not let generic cache verification revive an entry rejected by domain checks above.
                    reuse_existing=not no_cache and cached_entry is None,
                )
            ],
        )

    warnings.extend(index_warnings)
    pub = published[0]
    artifact = dict(pub.payload["artifact"])
    artifact["path"] = str(pub.paths[0])
    artifact["cached"] = pub.reused_existing

    if artifact["size_mb"] > effective_max_mb:
        warnings.append(
            f"Final output ({artifact['size_mb']} MB) slightly exceeded --max-mb {effective_max_mb}; "
            "consider narrowing with --start/--end or lowering --max-height."
        )

    return build_envelope(
        "watch",
        status="ok",
        source=target.source,
        payload={"artifact": artifact},
        warnings=warnings,
    )
