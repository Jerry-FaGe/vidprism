"""Shelf 3 (`frames`) execution orchestrator: validation, batch cache lookup, extraction, and atomic publish."""

from __future__ import annotations

import math
import sys
import tempfile
from pathlib import Path
from typing import Any, Literal

from PIL import Image

from ...cache import (
    ArtifactPublishItem,
    clip_cache_tag,
    find_cached_source,
    get_video_cache_dir,
    lookup_artifact_cache,
    lookup_artifact_cache_batch,
    publish_artifact_batch,
    resolve_output_dir,
    touch_cache_meta,
)
from ...errors import ErrorCode, ExitCode, VidprismError
from ...media_tools import MediaTools, detect_media_tools, probe_media
from ...models import ClipRange, CookieConfig, TargetSpec, build_envelope
from ...output import format_filename_ts_ms, format_hms, format_hms_ms, parse_grid
from ...providers.ytdlp import download_remote_media
from .extraction import (
    count_video_frames,
    detect_scene_changes,
    extract_frames_by_index,
    extract_frames_by_timestamps_dense,
    extract_single_frame_file,
    should_use_dense_single_pass,
)
from .models import DEFAULT_SCENE_SETTLE_SEC, DensityMode, FrameRange, ImageFormat, SelectedFrame
from .rendering import compose_contact_sheet, default_tile_width
from .sampling import (
    compute_desired_frame_count,
    select_fixed_interval_timestamps,
    select_frame_range_indices,
    select_hybrid_timestamps,
)


def _frames_pkg_attr(name: str, default: Any) -> Any:
    """Resolve hookable symbols through `vidprism.pipelines.frames` for monkeypatch compatibility."""
    pkg = sys.modules.get("vidprism.pipelines.frames")
    return getattr(pkg, name, default)


def _acquire_video_for_frames(
    target: TargetSpec,
    *,
    cache_dir: Path,
    cookies: CookieConfig,
    tools: MediaTools,
    clip_range: ClipRange | None,
    no_cache: bool,
    verbose: bool,
) -> tuple[Path, bool]:
    if target.source.kind == "local" and target.local_path is not None:
        return target.local_path, False

    assert target.source.url is not None
    if not no_cache:
        cached_raw = find_cached_source(cache_dir, "video") or find_cached_source(cache_dir, "vonly")
        if cached_raw is not None:
            return cached_raw, False

    source_dir = cache_dir / "source"
    c_tag = clip_cache_tag(clip_range)
    dl_prefix = f"fclip_{c_tag}" if clip_range is not None else "vonly_h720"
    fmt_sel = (
        "bestvideo[height<=720][vcodec^=avc1]/bestvideo[height<=720]/"
        "best[height<=720]/best"
    )
    downloader = _frames_pkg_attr("download_remote_media", download_remote_media)
    return downloader(
        target.source.url,
        source_dir,
        prefix=dl_prefix,
        format_selector=fmt_sel,
        cookies=cookies,
        tools=tools,
        merge_output_format="mp4",
        clip_range=clip_range,
        part=target.source.part,
        verbose=verbose,
    )


def _call_acquire_video(
    target: TargetSpec,
    *,
    cache_dir: Path,
    cookies: CookieConfig,
    tools: MediaTools,
    clip_range: ClipRange | None,
    no_cache: bool,
    verbose: bool,
) -> tuple[Path, bool]:
    fn = _frames_pkg_attr("_acquire_video_for_frames", _acquire_video_for_frames)
    return fn(
        target,
        cache_dir=cache_dir,
        cookies=cookies,
        tools=tools,
        clip_range=clip_range,
        no_cache=no_cache,
        verbose=verbose,
    )


def _validate_and_normalize_args(
    *,
    max_sheets: int,
    density: DensityMode,
    interval_sec: float | None,
    fps: float | None,
    scene_threshold: float,
    scene_settle: float,
    tile_width: int | None,
    clip_range: ClipRange | None,
    at_timestamps: list[float] | None,
    frame_indices: list[int] | None,
    frame_range: FrameRange | None,
) -> tuple[float, float, float | None, int | None]:
    if max_sheets < 1 or max_sheets > 20:
        raise VidprismError(
            f"--max-sheets must be between 1 and 20, got {max_sheets}.",
            code=ErrorCode.INVALID_ARGUMENT,
            component="frames",
            exit_code=ExitCode.USAGE,
        )
    active_special_modes = sum(bool(x) for x in (at_timestamps, frame_indices, frame_range))
    if active_special_modes > 1:
        raise VidprismError(
            "Cannot combine --at, --frame, and --frame-range; choose one mode.",
            code=ErrorCode.INVALID_ARGUMENT,
            component="frames",
            exit_code=ExitCode.USAGE,
        )
    if frame_indices is not None:
        if any(idx < 0 for idx in frame_indices):
            raise VidprismError(
                "All --frame indices must be non-negative integers.",
                code=ErrorCode.INVALID_ARGUMENT,
                component="frames",
                exit_code=ExitCode.USAGE,
            )
        if len(frame_indices) > 200:
            raise VidprismError(
                f"Too many --frame indices ({len(frame_indices)}); maximum is 200 per call.",
                code=ErrorCode.INVALID_ARGUMENT,
                component="frames",
                exit_code=ExitCode.USAGE,
            )
        if clip_range is not None:
            raise VidprismError(
                "Cannot combine --frame with --start/--end; --frame uses 0-indexed absolute video frame numbers.",
                code=ErrorCode.INVALID_ARGUMENT,
                component="frames",
                exit_code=ExitCode.USAGE,
            )
    if frame_range is not None:
        if frame_range.start_frame < 0 or frame_range.end_frame < frame_range.start_frame:
            raise VidprismError(
                f"Invalid --frame-range {frame_range.start_frame}:{frame_range.end_frame}.",
                code=ErrorCode.INVALID_ARGUMENT,
                component="frames",
                exit_code=ExitCode.USAGE,
            )
        if clip_range is not None or interval_sec is not None or fps is not None or density != "auto":
            raise VidprismError(
                "Cannot combine --frame-range with --start/--end, --interval/--fps, or --density.",
                code=ErrorCode.INVALID_ARGUMENT,
                component="frames",
                exit_code=ExitCode.USAGE,
            )
    if interval_sec is not None and fps is not None:
        raise VidprismError(
            "Cannot combine --interval and --fps; provide one or the other.",
            code=ErrorCode.INVALID_ARGUMENT,
            component="frames",
            exit_code=ExitCode.USAGE,
        )
    if interval_sec is not None and not (0.001 <= interval_sec <= 3600.0):
        raise VidprismError(
            f"--interval must be between 0.001 and 3600 seconds, got {interval_sec}.",
            code=ErrorCode.INVALID_ARGUMENT,
            component="frames",
            exit_code=ExitCode.USAGE,
        )
    if fps is not None and not (0.001 <= fps <= 240.0):
        raise VidprismError(
            f"--fps must be between 0.001 and 240.0, got {fps}.",
            code=ErrorCode.INVALID_ARGUMENT,
            component="frames",
            exit_code=ExitCode.USAGE,
        )
    fixed_interval: float | None = (
        interval_sec if interval_sec is not None else (1.0 / fps if fps is not None else None)
    )
    if fixed_interval is not None and density != "auto":
        raise VidprismError(
            "Cannot combine --density with --interval/--fps; choose either scene-hybrid density or fixed-interval sampling.",
            code=ErrorCode.INVALID_ARGUMENT,
            component="frames",
            exit_code=ExitCode.USAGE,
        )
    if not (0.05 <= scene_threshold <= 0.95):
        raise VidprismError(
            f"--scene-threshold must be between 0.05 and 0.95, got {scene_threshold}.",
            code=ErrorCode.INVALID_ARGUMENT,
            component="frames",
            exit_code=ExitCode.USAGE,
        )
    if not (0.0 <= scene_settle <= 3.0):
        raise VidprismError(
            f"--scene-settle must be between 0.0 and 3.0 seconds, got {scene_settle}.",
            code=ErrorCode.INVALID_ARGUMENT,
            component="frames",
            exit_code=ExitCode.USAGE,
        )
    if tile_width is not None and not (120 <= tile_width <= 1920):
        raise VidprismError(
            f"--tile-width must be between 120 and 1920, got {tile_width}.",
            code=ErrorCode.INVALID_ARGUMENT,
            component="frames",
            exit_code=ExitCode.USAGE,
        )
    if clip_range is not None and clip_range.end_sec is not None and clip_range.end_sec <= clip_range.start_sec:
        raise VidprismError(
            "Clip end time must be greater than start time.",
            code=ErrorCode.INVALID_ARGUMENT,
            component="frames",
            exit_code=ExitCode.USAGE,
        )

    norm_threshold = round(scene_threshold, 3)
    norm_settle = round(scene_settle, 3)
    interval_us: int | None = None
    if fixed_interval is not None:
        interval_us = max(1, round(fixed_interval * 1_000_000))
        fixed_interval = interval_us / 1_000_000.0
    return norm_threshold, norm_settle, fixed_interval, interval_us


def _run_frame_index_mode(
    target: TargetSpec,
    *,
    frame_indices: list[int],
    img_format: ImageFormat,
    cache_dir: Path,
    output_dir: Path,
    cookies: CookieConfig,
    tools: MediaTools,
    no_cache: bool,
    verbose: bool,
    warnings: list[str],
) -> dict[str, Any]:
    """Mode C: Exact 0-indexed native frame extraction (`--frame`) with batch lookup & atomic publish."""
    ext = img_format
    unique_indices = list(dict.fromkeys(frame_indices))
    if no_cache:
        cached_by_idx: dict[int, dict[str, Any] | None] = {idx: None for idx in unique_indices}
    else:
        batch_reqs = [
            (target.source.canonical_id, "frames_index", {"frame_index": idx, "img_format": ext})
            for idx in unique_indices
        ]
        batch_hits = lookup_artifact_cache_batch(output_dir, batch_reqs)
        cached_by_idx = dict(zip(unique_indices, batch_hits, strict=True))

    if not no_cache and all(cached_by_idx[idx] is not None for idx in unique_indices):
        cached_frames: list[dict[str, Any]] = []
        for f_idx in frame_indices:
            entry = cached_by_idx[f_idx]
            assert entry is not None
            f_path = output_dir / entry["files"][0]
            frame_meta = dict(entry["payload"]["frame"])
            frame_meta["path"] = str(f_path)
            cached_frames.append(frame_meta)
        return build_envelope(
            "frames",
            status="ok",
            source=target.source,
            payload={"mode": "single_frame", "frames": cached_frames, "cached": True},
            warnings=warnings,
        )

    tools.require_ffmpeg("frames", "Exact frame-index extraction (--frame)")
    src_path, _ = _call_acquire_video(
        target,
        cache_dir=cache_dir,
        cookies=cookies,
        tools=tools,
        clip_range=None,
        no_cache=no_cache,
        verbose=verbose,
    )
    src_probe = probe_media(src_path, tools=tools)
    missing_indices = sorted(idx for idx in unique_indices if cached_by_idx[idx] is None)

    newly_extracted: dict[int, dict[str, Any]] = {}
    if missing_indices:
        with tempfile.TemporaryDirectory(prefix="vidprism_fidx_") as tmp_dir_str:
            tmp_dir = Path(tmp_dir_str)
            raw_map = extract_frames_by_index(
                src_path,
                missing_indices,
                tmp_dir,
                tools=tools,
                tile_width=None,
                img_format=ext,
                quality_level=2,
            )
            not_found = [idx for idx in missing_indices if idx not in raw_map]
            if not_found:
                raise VidprismError(
                    f"Requested frame index {not_found[0]} exceeds video frame count.",
                    code=ErrorCode.INVALID_ARGUMENT,
                    component="frames",
                    exit_code=ExitCode.USAGE,
                )

            publish_items: list[ArtifactPublishItem] = []
            for f_idx in missing_indices:
                tmp_img, pts_sec = raw_map[f_idx]
                eff_pts = (
                    pts_sec
                    if pts_sec is not None
                    else ((f_idx / src_probe.fps) if (src_probe.fps and src_probe.fps > 0) else 0.0)
                )
                with Image.open(tmp_img) as im:
                    w, h = im.size
                size_mb = round(tmp_img.stat().st_size / (1024 * 1024), 3)

                def _make_builder(
                    idx_val: int,
                    pts_val: float,
                    width_val: int,
                    height_val: int,
                    size_val: float,
                ) -> Any:
                    def _builder(final_paths: list[Path]) -> dict[str, Any]:
                        return {
                            "frame": {
                                "frame_index": idx_val,
                                "time_sec": round(pts_val, 6),
                                "time_hms": format_hms_ms(pts_val),
                                "path": str(final_paths[0]),
                                "width": width_val,
                                "height": height_val,
                                "size_mb": size_val,
                            }
                        }

                    return _builder

                publish_items.append(
                    ArtifactPublishItem(
                        canonical_id=target.source.canonical_id,
                        command="frames_index",
                        params={"frame_index": f_idx, "img_format": ext},
                        staged_files=[tmp_img],
                        preferred_names=[f"frame_f{f_idx:06d}.{ext}"],
                        payload_builder=_make_builder(f_idx, eff_pts, w, h, size_mb),
                        reuse_existing=not no_cache,
                    )
                )

            published, index_warnings = publish_artifact_batch(output_dir, publish_items)
            warnings.extend(index_warnings)
            for f_idx, pub in zip(missing_indices, published, strict=True):
                frame_meta = dict(pub.payload["frame"])
                frame_meta["path"] = str(pub.paths[0])
                newly_extracted[f_idx] = frame_meta

    ordered_frames: list[dict[str, Any]] = []
    for f_idx in frame_indices:
        entry = cached_by_idx[f_idx]
        if entry is not None:
            f_path = output_dir / entry["files"][0]
            frame_meta = dict(entry["payload"]["frame"])
            frame_meta["path"] = str(f_path)
            ordered_frames.append(frame_meta)
        else:
            ordered_frames.append(dict(newly_extracted[f_idx]))

    return build_envelope(
        "frames",
        status="ok",
        source=target.source,
        payload={"mode": "single_frame", "frames": ordered_frames, "cached": False},
        warnings=warnings,
    )


def _run_at_timestamp_mode(
    target: TargetSpec,
    *,
    at_timestamps: list[float],
    img_format: ImageFormat,
    cache_dir: Path,
    output_dir: Path,
    cookies: CookieConfig,
    tools: MediaTools,
    no_cache: bool,
    verbose: bool,
    warnings: list[str],
) -> dict[str, Any]:
    """Mode B: High-res single-frame extraction (`--at`) with batch lookup & lock-safe atomic publish."""
    ext = img_format
    norm_requests = [(max(0, round(ts * 1000)), max(0, round(ts * 1000)) / 1000.0) for ts in at_timestamps]
    unique_ms = list(dict.fromkeys(ts_ms for ts_ms, _ in norm_requests))

    if no_cache:
        cached_by_ms: dict[int, dict[str, Any] | None] = {ms: None for ms in unique_ms}
    else:
        batch_reqs = [
            (target.source.canonical_id, "frames_at", {"at_ms": ms, "img_format": ext})
            for ms in unique_ms
        ]
        batch_hits = lookup_artifact_cache_batch(output_dir, batch_reqs)
        cached_by_ms = dict(zip(unique_ms, batch_hits, strict=True))

    if not no_cache and all(cached_by_ms[ms] is not None for ms in unique_ms):
        cached_frames: list[dict[str, Any]] = []
        cached_warnings: list[str] = []
        for ts_ms, _ in norm_requests:
            entry = cached_by_ms[ts_ms]
            assert entry is not None
            f_path = output_dir / entry["files"][0]
            frame_meta = dict(entry["payload"]["frame"])
            frame_meta["path"] = str(f_path)
            cached_frames.append(frame_meta)
            for w in entry.get("warnings") or []:
                if str(w) not in cached_warnings:
                    cached_warnings.append(str(w))
        return build_envelope(
            "frames",
            status="ok",
            source=target.source,
            payload={"mode": "single_frame", "frames": cached_frames, "cached": True},
            warnings=warnings + cached_warnings,
        )

    tools.require_ffmpeg("frames", "High-resolution single-frame extraction (--at)")
    src_path, _ = _call_acquire_video(
        target,
        cache_dir=cache_dir,
        cookies=cookies,
        tools=tools,
        clip_range=None,
        no_cache=no_cache,
        verbose=verbose,
    )
    src_probe = probe_media(src_path, tools=tools)
    max_dur = src_probe.duration_sec

    missing_ms = [ms for ms in unique_ms if cached_by_ms[ms] is None]
    newly_by_ms: dict[int, tuple[dict[str, Any], list[str]]] = {}

    if missing_ms:
        with tempfile.TemporaryDirectory(prefix="vidprism_at_") as tmp_dir_str:
            tmp_dir = Path(tmp_dir_str)
            publish_items: list[ArtifactPublishItem] = []

            for idx_pos, ts_ms in enumerate(missing_ms):
                norm_ts = ts_ms / 1000.0
                eff_ts = norm_ts
                frame_warnings: list[str] = []
                if max_dur is not None and eff_ts >= max_dur:
                    eff_ts = max(0.0, max_dur - 0.15)
                    frame_warnings.append(
                        f"Requested timestamp {format_hms(norm_ts)} exceeded duration ({format_hms(max_dur)}); "
                        f"clamped to {format_hms(eff_ts)}."
                    )

                staged_file = tmp_dir / f"at_{idx_pos:04d}.{ext}"
                ok = extract_single_frame_file(
                    src_path,
                    eff_ts,
                    staged_file,
                    tools=tools,
                    tile_width=None,
                    img_format=ext,
                    quality_level=2,
                )
                if not ok:
                    raise VidprismError(
                        f"Could not extract frame at {format_hms(eff_ts)}.",
                        code=ErrorCode.TRANSCODE_FAILED,
                        component="frames",
                        exit_code=ExitCode.RUNTIME_ERROR,
                    )
                with Image.open(staged_file) as im:
                    w, h = im.size
                size_mb = round(staged_file.stat().st_size / (1024 * 1024), 3)

                def _make_at_builder(
                    eff_val: float,
                    width_val: int,
                    height_val: int,
                    size_val: float,
                ) -> Any:
                    def _builder(final_paths: list[Path]) -> dict[str, Any]:
                        return {
                            "frame": {
                                "time_sec": round(eff_val, 3),
                                "time_hms": format_hms(eff_val),
                                "path": str(final_paths[0]),
                                "width": width_val,
                                "height": height_val,
                                "size_mb": size_val,
                            }
                        }

                    return _builder

                publish_items.append(
                    ArtifactPublishItem(
                        canonical_id=target.source.canonical_id,
                        command="frames_at",
                        params={"at_ms": ts_ms, "img_format": ext},
                        staged_files=[staged_file],
                        preferred_names=[f"frame_{format_filename_ts_ms(norm_ts)}.{ext}"],
                        payload_builder=_make_at_builder(eff_ts, w, h, size_mb),
                        warnings=frame_warnings,
                        reuse_existing=not no_cache,
                    )
                )

            published, index_warnings = publish_artifact_batch(output_dir, publish_items)
            warnings.extend(index_warnings)
            for ts_ms, pub in zip(missing_ms, published, strict=True):
                frame_meta = dict(pub.payload["frame"])
                frame_meta["path"] = str(pub.paths[0])
                newly_by_ms[ts_ms] = (frame_meta, list(pub.warnings))

    extracted_frames: list[dict[str, Any]] = []
    batch_warnings: list[str] = []
    for ts_ms, _ in norm_requests:
        entry = cached_by_ms[ts_ms]
        if entry is not None:
            f_path = output_dir / entry["files"][0]
            frame_meta = dict(entry["payload"]["frame"])
            frame_meta["path"] = str(f_path)
            extracted_frames.append(frame_meta)
            for w in entry.get("warnings") or []:
                if str(w) not in batch_warnings:
                    batch_warnings.append(str(w))
        else:
            done_meta, done_warns = newly_by_ms[ts_ms]
            extracted_frames.append(dict(done_meta))
            for w in done_warns:
                if w not in batch_warnings:
                    batch_warnings.append(w)

    return build_envelope(
        "frames",
        status="ok",
        source=target.source,
        payload={"mode": "single_frame", "frames": extracted_frames, "cached": False},
        warnings=warnings + batch_warnings,
    )


def _resolve_sheet_time_window(
    clip_range: ClipRange | None,
    *,
    total_dur: float,
    range_already_applied: bool,
) -> tuple[float, float, float, bool]:
    """Resolve `(span_start, span_end, display_offset, at_video_end)` for contact-sheet sampling."""
    if clip_range is not None and not range_already_applied:
        if total_dur > 0.0 and clip_range.start_sec >= total_dur:
            raise VidprismError(
                f"Requested clip start ({format_hms_ms(clip_range.start_sec)}) is at or beyond video duration ({format_hms_ms(total_dur)}).",
                code=ErrorCode.INVALID_ARGUMENT,
                component="frames",
                exit_code=ExitCode.USAGE,
            )
        span_start = clip_range.start_sec
        span_end = (
            min(clip_range.end_sec, total_dur)
            if (clip_range.end_sec is not None and total_dur > 0.0)
            else (clip_range.end_sec if clip_range.end_sec is not None else total_dur)
        )
        if span_end <= span_start:
            raise VidprismError(
                f"Requested clip range ({format_hms_ms(span_start)}-{format_hms_ms(span_end)}) is empty after clamping to video duration ({format_hms_ms(total_dur)}).",
                code=ErrorCode.INVALID_ARGUMENT,
                component="frames",
                exit_code=ExitCode.USAGE,
            )
        at_video_end = clip_range.end_sec is None or total_dur <= 0.0 or span_end >= (total_dur - 0.05)
        return span_start, span_end, 0.0, at_video_end

    display_offset = clip_range.start_sec if (clip_range is not None and range_already_applied) else 0.0
    return 0.0, total_dur, display_offset, True


def _run_contact_sheet_mode(
    target: TargetSpec,
    *,
    cols: int,
    rows: int,
    max_sheets: int,
    density: DensityMode,
    fixed_interval: float | None,
    interval_us: int | None,
    scene_threshold: float,
    scene_settle: float,
    tile_width: int | None,
    clip_range: ClipRange | None,
    frame_range: FrameRange | None,
    img_format: ImageFormat,
    cache_dir: Path,
    output_dir: Path,
    cookies: CookieConfig,
    tools: MediaTools,
    no_cache: bool,
    verbose: bool,
    warnings: list[str],
) -> dict[str, Any]:
    """Mode A: Contact sheet generation (scene-hybrid, fixed-interval, or frame-range)."""
    eff_tile_width = tile_width if tile_width is not None else default_tile_width(cols)
    c_tag = clip_cache_tag(clip_range)
    sheet_params: dict[str, Any] = {
        "grid": f"{cols}x{rows}",
        "max_sheets": max_sheets,
        "tile_width": eff_tile_width,
        "img_format": img_format,
    }
    if frame_range is not None:
        sheet_params["mode"] = "frame_range"
        sheet_params["start_frame"] = frame_range.start_frame
        sheet_params["end_frame"] = frame_range.end_frame
        preferred_prefix = (
            f"sheet_{cols}x{rows}_ms{max_sheets}_f{frame_range.start_frame}-{frame_range.end_frame}_w{eff_tile_width}"
        )
    elif interval_us is not None:
        sheet_params["clip"] = c_tag
        sheet_params["mode"] = "fixed"
        sheet_params["interval_us"] = interval_us
        iv_tag = f"{interval_us // 1000}ms" if interval_us % 1000 == 0 else f"{interval_us}us"
        preferred_prefix = f"sheet_{cols}x{rows}_ms{max_sheets}_iv{iv_tag}_w{eff_tile_width}_{c_tag}"
    else:
        sheet_params["clip"] = c_tag
        sheet_params["mode"] = "scene"
        sheet_params["density"] = density
        sheet_params["scene_threshold"] = scene_threshold
        sheet_params["scene_settle"] = scene_settle
        thresh_tag = f"{int(round(scene_threshold * 1000)):03d}"
        settle_tag = f"{int(round(scene_settle * 1000)):04d}"
        density_tag = f"_d{density}" if density != "auto" else ""
        preferred_prefix = (
            f"sheet_{cols}x{rows}_ms{max_sheets}{density_tag}_t{thresh_tag}_s{settle_tag}_w{eff_tile_width}_{c_tag}"
        )

    cached_sheet_entry = (
        None
        if no_cache
        else lookup_artifact_cache(
            output_dir,
            canonical_id=target.source.canonical_id,
            command="frames_sheet",
            params=sheet_params,
        )
    )
    if cached_sheet_entry is not None:
        payload_out = dict(cached_sheet_entry["payload"])
        sheets_cached = payload_out.get("sheets") or []
        for sheet_item, fname in zip(sheets_cached, cached_sheet_entry["files"], strict=True):
            sheet_item["path"] = str(output_dir / fname)
        payload_out["cached"] = True
        cached_warnings = [str(w) for w in (cached_sheet_entry.get("warnings") or [])]
        return build_envelope(
            "frames",
            status="ok",
            source=target.source,
            payload=payload_out,
            warnings=warnings + cached_warnings,
        )

    tools.require_ffmpeg("frames", "Scene-change detection and contact sheet rendering")
    src_path, range_already_applied = _call_acquire_video(
        target,
        cache_dir=cache_dir,
        cookies=cookies,
        tools=tools,
        clip_range=clip_range,
        no_cache=no_cache,
        verbose=verbose,
    )
    src_probe = probe_media(src_path, tools=tools)
    total_dur = src_probe.duration_sec or 0.0
    span_start, span_end, display_offset, at_video_end = _resolve_sheet_time_window(
        clip_range,
        total_dur=total_dur,
        range_already_applied=range_already_applied,
    )

    span_sec = max(0.0, span_end - span_start)
    cells_per_sheet = cols * rows
    max_total_frames = cells_per_sheet * max_sheets

    scene_ts: list[float] = []
    sampling_warnings: list[str] = []
    effective_interval: float | None = None
    planned_frames: list[SelectedFrame] = []
    strategy: Literal["scene_hybrid", "uniform_fallback", "fixed_interval", "frame_range"]

    tile_fmt: ImageFormat = "png" if img_format == "png" else "jpg"

    with tempfile.TemporaryDirectory(prefix="vidprism_tiles_") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        extracted_pairs: list[tuple[SelectedFrame, Path]] = []

        if frame_range is not None:
            strategy = "frame_range"
            eff_end_frame = frame_range.end_frame
            total_frames = count_video_frames(src_path, tools)
            clamped_tail = False
            if total_frames is not None:
                if frame_range.start_frame >= total_frames:
                    raise VidprismError(
                        f"Requested --frame-range {frame_range.start_frame}:{frame_range.end_frame} "
                        f"starts at or beyond video frame count ({total_frames} frames).",
                        code=ErrorCode.INVALID_ARGUMENT,
                        component="frames",
                        exit_code=ExitCode.USAGE,
                    )
                if eff_end_frame >= total_frames:
                    eff_end_frame = total_frames - 1
                    clamped_tail = True
                    sampling_warnings.append(
                        f"Requested --frame-range {frame_range.start_frame}:{frame_range.end_frame} "
                        f"exceeded video length ({total_frames} frames); clamped to {frame_range.start_frame}:{eff_end_frame}."
                    )

            chosen_indices, was_capped, requested_count = select_frame_range_indices(
                frame_range.start_frame,
                eff_end_frame,
                max_total_frames,
            )
            if was_capped:
                sampling_warnings.append(
                    f"Requested frame range {frame_range.start_frame}:{eff_end_frame} "
                    f"({requested_count} frames) exceeded grid capacity ({max_total_frames} frames for "
                    f"{cols}x{rows} x {max_sheets} sheets); sampled {len(chosen_indices)} evenly spaced frames. "
                    "Increase --max-sheets / --grid or narrow --frame-range for every frame."
                )
            raw_map = extract_frames_by_index(
                src_path,
                chosen_indices,
                tmp_dir,
                tools=tools,
                tile_width=eff_tile_width,
                img_format=tile_fmt,
                quality_level=3,
            )
            if not raw_map:
                raise VidprismError(
                    f"Requested --frame-range {frame_range.start_frame}:{frame_range.end_frame} "
                    "produced no frames (start frame exceeds video length).",
                    code=ErrorCode.INVALID_ARGUMENT,
                    component="frames",
                    exit_code=ExitCode.USAGE,
                )
            for f_idx in chosen_indices:
                if f_idx not in raw_map:
                    continue
                tile_path, pts_sec = raw_map[f_idx]
                if pts_sec is None:
                    pts_sec = (f_idx / src_probe.fps) if (src_probe.fps and src_probe.fps > 0) else 0.0
                sf = SelectedFrame(
                    time_sec=round(pts_sec, 6),
                    source="frame",
                    seek_sec=round(pts_sec, 6),
                    frame_index=f_idx,
                )
                planned_frames.append(sf)
                extracted_pairs.append((sf, tile_path))
            if not clamped_tail and len(extracted_pairs) < len(chosen_indices):
                last_idx = extracted_pairs[-1][0].frame_index
                sampling_warnings.append(
                    f"Requested --frame-range {frame_range.start_frame}:{frame_range.end_frame} "
                    f"exceeded video length; stopped at frame {last_idx}."
                )
        else:
            if fixed_interval is not None:
                planned_frames, effective_interval, was_capped, requested_count = select_fixed_interval_timestamps(
                    span_start,
                    span_end,
                    fixed_interval,
                    max_total_frames,
                    display_offset=display_offset,
                    at_video_end=at_video_end,
                )
                strategy = "fixed_interval"
                if was_capped:
                    sampling_warnings.append(
                        f"Requested fixed sampling (~{requested_count} frames at {fixed_interval:.3g}s interval) "
                        f"exceeded grid capacity ({max_total_frames} frames for {cols}x{rows} x {max_sheets} sheets); "
                        f"capped to {len(planned_frames)} evenly spaced frames ({effective_interval:.3g}s effective interval). "
                        "Increase --max-sheets / --grid or narrow with --start/--end for full density."
                    )
            else:
                desired_frames = compute_desired_frame_count(span_sec, cols, rows, max_sheets, density=density)
                scene_ts = detect_scene_changes(
                    src_path,
                    tools=tools,
                    threshold=scene_threshold,
                    span_start=span_start,
                    span_end=span_end,
                    density=density,
                )
                planned_frames, strategy = select_hybrid_timestamps(
                    span_start,
                    span_end,
                    scene_ts,
                    desired_frames,
                    settle_sec=scene_settle,
                    display_offset=display_offset,
                )

            missing_ts: list[float] = []
            if should_use_dense_single_pass(planned_frames, src_probe.fps):
                dense_matches = extract_frames_by_timestamps_dense(
                    src_path,
                    planned_frames,
                    tmp_dir,
                    tools=tools,
                    tile_width=eff_tile_width,
                    img_format=tile_fmt,
                    quality_level=3,
                    src_fps=src_probe.fps,
                )
                for frame, dense_tile_path in dense_matches:
                    if dense_tile_path is not None:
                        extracted_pairs.append((frame, dense_tile_path))
                    else:
                        missing_ts.append(frame.time_sec)
            else:
                for idx, frame in enumerate(planned_frames):
                    tile_path = tmp_dir / f"tile_{idx:04d}.{tile_fmt}"
                    ok = extract_single_frame_file(
                        src_path,
                        frame.file_seek_sec,
                        tile_path,
                        tools=tools,
                        tile_width=eff_tile_width,
                        img_format=tile_fmt,
                        quality_level=3,
                    )
                    if ok:
                        extracted_pairs.append((frame, tile_path))
                    else:
                        missing_ts.append(frame.time_sec)

            if missing_ts:
                sample_missing = ", ".join(format_hms_ms(t) for t in missing_ts[:5])
                more = f" (+{len(missing_ts) - 5} more)" if len(missing_ts) > 5 else ""
                sampling_warnings.append(
                    f"Planned {len(planned_frames)} frames but extracted {len(extracted_pairs)} "
                    f"(missing {len(missing_ts)} near EOF: {sample_missing}{more})."
                )

        if not extracted_pairs:
            raise VidprismError(
                "Could not extract any frames from video.",
                code=ErrorCode.TRANSCODE_FAILED,
                component="frames",
                exit_code=ExitCode.RUNTIME_ERROR,
            )

        total_sheets = math.ceil(len(extracted_pairs) / cells_per_sheet)
        staged_sheets: list[Path] = []
        sheet_specs: list[tuple[int, int, float, str, list[dict[str, Any]]]] = []
        for sheet_idx in range(total_sheets):
            chunk = extracted_pairs[sheet_idx * cells_per_sheet : (sheet_idx + 1) * cells_per_sheet]
            staged_file = tmp_dir / f"sheet_{sheet_idx + 1:02d}.{img_format}"
            w, h, frames_meta = compose_contact_sheet(
                chunk,
                cols=cols,
                rows=rows,
                tile_width=eff_tile_width,
                sheet_index=sheet_idx + 1,
                total_sheets=total_sheets,
                canonical_id=target.source.canonical_id,
                out_path=staged_file,
                img_format=img_format,
            )
            t_start = frames_meta[0]["time_hms"] if frames_meta else "00:00"
            t_end = frames_meta[-1]["time_hms"] if frames_meta else "00:00"
            size_mb = round(staged_file.stat().st_size / (1024 * 1024), 3)
            staged_sheets.append(staged_file)
            sheet_specs.append((w, h, size_mb, f"{t_start}-{t_end}", frames_meta))

        sampling_payload: dict[str, Any] = {
            "strategy": strategy,
            "density": "frame_range" if frame_range is not None else ("fixed" if fixed_interval is not None else density),
            "scene_threshold": None if (fixed_interval is not None or frame_range is not None) else scene_threshold,
            "scene_settle_sec": 0.0 if (fixed_interval is not None or frame_range is not None) else scene_settle,
            "scene_candidates_found": len(scene_ts),
            "frames_selected": len(extracted_pairs),
            "clip_range": clip_range.to_dict(format_hms) if clip_range is not None else None,
        }
        if frame_range is not None:
            sampling_payload["frame_range"] = frame_range.to_dict()
        if fixed_interval is not None and effective_interval is not None:
            sampling_payload["interval_sec"] = (
                round(fixed_interval, 6) if fixed_interval < 0.1 else round(fixed_interval, 3)
            )
            sampling_payload["effective_interval_sec"] = (
                round(effective_interval, 6) if effective_interval < 0.1 else round(effective_interval, 3)
            )

        def _build_sheet_payload(final_paths: list[Path]) -> dict[str, Any]:
            sheets_out: list[dict[str, Any]] = []
            for idx_s, (final_file, spec) in enumerate(zip(final_paths, sheet_specs, strict=True), start=1):
                w_s, h_s, size_s, trange_s, fmeta_s = spec
                sheets_out.append(
                    {
                        "index": idx_s,
                        "path": str(final_file),
                        "width": w_s,
                        "height": h_s,
                        "size_mb": size_s,
                        "time_range": trange_s,
                        "frames": fmeta_s,
                    }
                )
            return {
                "mode": "contact_sheet",
                "grid": f"{cols}x{rows}",
                "tile_width": eff_tile_width,
                "sampling": sampling_payload,
                "sheets": sheets_out,
                "cached": False,
            }

        published, index_warnings = publish_artifact_batch(
            output_dir,
            [
                ArtifactPublishItem(
                    canonical_id=target.source.canonical_id,
                    command="frames_sheet",
                    params=sheet_params,
                    staged_files=staged_sheets,
                    preferred_prefix=preferred_prefix,
                    prefix_ext=img_format,
                    payload_builder=_build_sheet_payload,
                    warnings=sampling_warnings,
                    reuse_existing=not no_cache,
                )
            ],
        )

    pub = published[0]
    payload_final = dict(pub.payload)
    payload_final["cached"] = pub.reused_existing
    for sheet_item, final_file in zip(payload_final.get("sheets") or [], pub.paths, strict=True):
        sheet_item["path"] = str(final_file)

    return build_envelope(
        "frames",
        status="ok",
        source=target.source,
        payload=payload_final,
        warnings=warnings + list(pub.warnings) + index_warnings,
    )


def run_frames(
    target: TargetSpec,
    *,
    cookies: CookieConfig,
    tools: MediaTools | None = None,
    out_dir: Path | None = None,
    grid: str = "3x3",
    max_sheets: int = 4,
    density: DensityMode = "auto",
    interval_sec: float | None = None,
    fps: float | None = None,
    scene_threshold: float = 0.30,
    scene_settle: float = DEFAULT_SCENE_SETTLE_SEC,
    tile_width: int | None = None,
    clip_range: ClipRange | None = None,
    at_timestamps: list[float] | None = None,
    frame_indices: list[int] | None = None,
    frame_range: FrameRange | None = None,
    img_format: ImageFormat = "jpg",
    no_cache: bool = False,
    verbose: bool = False,
) -> dict[str, Any]:
    """Execute Shelf 3 (`frames`): contact sheets, `--at` timestamp zoom, or native `--frame` indexing."""
    norm_threshold, norm_settle, fixed_interval, interval_us = _validate_and_normalize_args(
        max_sheets=max_sheets,
        density=density,
        interval_sec=interval_sec,
        fps=fps,
        scene_threshold=scene_threshold,
        scene_settle=scene_settle,
        tile_width=tile_width,
        clip_range=clip_range,
        at_timestamps=at_timestamps,
        frame_indices=frame_indices,
        frame_range=frame_range,
    )

    cols, rows = parse_grid(grid)
    detect_fn = _frames_pkg_attr("detect_media_tools", detect_media_tools)
    resolved_tools = detect_fn() if tools is None else tools
    cache_dir = get_video_cache_dir(target.source.canonical_id, create=True)
    output_dir = resolve_output_dir(target.source.canonical_id, out_dir)
    touch_cache_meta(cache_dir, target.source)

    warnings: list[str] = list(target.warnings)

    if frame_indices:
        return _run_frame_index_mode(
            target,
            frame_indices=frame_indices,
            img_format=img_format,
            cache_dir=cache_dir,
            output_dir=output_dir,
            cookies=cookies,
            tools=resolved_tools,
            no_cache=no_cache,
            verbose=verbose,
            warnings=warnings,
        )

    if at_timestamps:
        return _run_at_timestamp_mode(
            target,
            at_timestamps=at_timestamps,
            img_format=img_format,
            cache_dir=cache_dir,
            output_dir=output_dir,
            cookies=cookies,
            tools=resolved_tools,
            no_cache=no_cache,
            verbose=verbose,
            warnings=warnings,
        )

    return _run_contact_sheet_mode(
        target,
        cols=cols,
        rows=rows,
        max_sheets=max_sheets,
        density=density,
        fixed_interval=fixed_interval,
        interval_us=interval_us,
        scene_threshold=norm_threshold,
        scene_settle=norm_settle,
        tile_width=tile_width,
        clip_range=clip_range,
        frame_range=frame_range,
        img_format=img_format,
        cache_dir=cache_dir,
        output_dir=output_dir,
        cookies=cookies,
        tools=resolved_tools,
        no_cache=no_cache,
        verbose=verbose,
        warnings=warnings,
    )
