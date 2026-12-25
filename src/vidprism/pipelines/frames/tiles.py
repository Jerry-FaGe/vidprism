"""Plan and decode the tiles that will be used on a contact sheet."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...errors import ErrorCode, ExitCode, VidprismError
from ...media_tools import MediaTools, probe_media
from ...output import format_hms, format_hms_ms
from . import source
from .extraction import (
    count_video_frames,
    detect_scene_changes,
    extract_frames_by_index,
    extract_frames_by_timestamps_dense,
    extract_single_frame_file,
    should_use_dense_single_pass,
)
from .models import (
    FrameContext,
    SelectedFrame,
    SheetOptions,
)
from .sampling import (
    compute_desired_frame_count,
    resolve_sheet_time_window,
    select_fixed_interval_timestamps,
    select_frame_range_indices,
    select_hybrid_timestamps,
)


@dataclass(slots=True)
class SheetTiles:
    images: list[tuple[SelectedFrame, Path]]
    sampling: dict[str, Any]
    warnings: list[str]


def _indexed_tiles(
    src_path: Path,
    tools: MediaTools,
    options: SheetOptions,
    tmp_dir: Path,
    fps: float | None,
    sampling_warnings: list[str],
) -> list[tuple[SelectedFrame, Path]]:
    assert options.frame_range is not None
    extracted_pairs: list[tuple[SelectedFrame, Path]] = []
    eff_end_frame = options.frame_range.end_frame
    total_frames = count_video_frames(src_path, tools)
    clamped_tail = False
    if total_frames is not None:
        if options.frame_range.start_frame >= total_frames:
            raise VidprismError(
                f"Requested --frame-range {options.frame_range.start_frame}:{options.frame_range.end_frame} "
                f"starts at or beyond video frame count ({total_frames} frames).",
                code=ErrorCode.INVALID_ARGUMENT,
                component="frames",
                exit_code=ExitCode.USAGE,
            )
        if eff_end_frame >= total_frames:
            eff_end_frame = total_frames - 1
            clamped_tail = True
            sampling_warnings.append(
                f"Requested --frame-range {options.frame_range.start_frame}:{options.frame_range.end_frame} "
                f"exceeded video length ({total_frames} frames); clamped to {options.frame_range.start_frame}:{eff_end_frame}."
            )

    chosen_indices, was_capped, requested_count = select_frame_range_indices(
        options.frame_range.start_frame,
        eff_end_frame,
        options.capacity,
    )
    if was_capped:
        sampling_warnings.append(
            f"Requested frame range {options.frame_range.start_frame}:{eff_end_frame} "
            f"({requested_count} frames) exceeded grid capacity ({options.capacity} frames for "
            f"{options.cols}x{options.rows} x {options.max_sheets} sheets); sampled {len(chosen_indices)} evenly spaced frames. "
            "Increase --max-sheets / --grid or narrow --frame-range for every frame."
        )
    raw_map = extract_frames_by_index(
        src_path,
        chosen_indices,
        tmp_dir,
        tools=tools,
        tile_width=options.tile_width,
        img_format=options.img_format,
        quality_level=3,
    )
    if not raw_map:
        raise VidprismError(
            f"Requested --frame-range {options.frame_range.start_frame}:{options.frame_range.end_frame} "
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
            pts_sec = (f_idx / fps) if (fps and fps > 0) else 0.0
        sf = SelectedFrame(
            time_sec=round(pts_sec, 6),
            source="frame",
            seek_sec=round(pts_sec, 6),
            frame_index=f_idx,
        )
        extracted_pairs.append((sf, tile_path))
    if not clamped_tail and len(extracted_pairs) < len(chosen_indices):
        last_idx = extracted_pairs[-1][0].frame_index
        sampling_warnings.append(
            f"Requested --frame-range {options.frame_range.start_frame}:{options.frame_range.end_frame} "
            f"exceeded video length; stopped at frame {last_idx}."
        )
    return extracted_pairs


def _timestamp_tiles(
    src_path: Path,
    tools: MediaTools,
    options: SheetOptions,
    tmp_dir: Path,
    fps: float | None,
    planned_frames: list[SelectedFrame],
    sampling_warnings: list[str],
) -> list[tuple[SelectedFrame, Path]]:
    extracted_pairs: list[tuple[SelectedFrame, Path]] = []
    missing_ts: list[float] = []
    if should_use_dense_single_pass(planned_frames, fps):
        dense_matches = extract_frames_by_timestamps_dense(
            src_path,
            planned_frames,
            tmp_dir,
            tools=tools,
            tile_width=options.tile_width,
            img_format=options.img_format,
            quality_level=3,
            src_fps=fps,
        )
        for frame, dense_tile_path in dense_matches:
            if dense_tile_path is not None:
                extracted_pairs.append((frame, dense_tile_path))
            else:
                missing_ts.append(frame.time_sec)
    else:
        for idx, frame in enumerate(planned_frames):
            tile_path = tmp_dir / f"tile_{idx:04d}.{options.img_format}"
            ok = extract_single_frame_file(
                src_path,
                frame.file_seek_sec,
                tile_path,
                tools=tools,
                tile_width=options.tile_width,
                img_format=options.img_format,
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
    return extracted_pairs


def collect_tiles(ctx: FrameContext, options: SheetOptions, tmp_dir: Path) -> SheetTiles:
    tools = ctx.tools
    tools.require_ffmpeg("frames", "Scene-change detection and contact sheet rendering")
    src_path, clipped = source.acquire_video(ctx, options.clip_range)
    probe = probe_media(src_path, tools=tools)
    span_start, span_end, display_offset, at_video_end = resolve_sheet_time_window(
        options.clip_range,
        total_dur=probe.duration_sec or 0.0,
        range_already_applied=clipped,
    )
    span_sec = max(0.0, span_end - span_start)
    sampling_warnings: list[str] = []
    scene_ts: list[float] = []
    effective_interval: float | None = None
    fixed_interval = options.interval_sec
    strategy: str
    if options.frame_range is not None:
        strategy = "frame_range"
        extracted_pairs = _indexed_tiles(src_path, tools, options, tmp_dir, probe.fps, sampling_warnings)
    else:
        if fixed_interval is not None:
            planned_frames, effective_interval, was_capped, requested_count = (
                select_fixed_interval_timestamps(
                    span_start,
                    span_end,
                    fixed_interval,
                    options.capacity,
                    display_offset=display_offset,
                    at_video_end=at_video_end,
                )
            )
            strategy = "fixed_interval"
            if was_capped:
                sampling_warnings.append(
                    f"Requested fixed sampling (~{requested_count} frames at {fixed_interval:.3g}s interval) "
                    f"exceeded grid capacity ({options.capacity} frames for {options.cols}x{options.rows} x {options.max_sheets} sheets); "
                    f"capped to {len(planned_frames)} evenly spaced frames ({effective_interval:.3g}s effective interval). "
                    "Increase --max-sheets / --grid or narrow with --start/--end for full density."
                )
        else:
            desired_frames = compute_desired_frame_count(
                span_sec, options.cols, options.rows, options.max_sheets, density=options.density
            )
            scene_ts = detect_scene_changes(
                src_path,
                tools=tools,
                threshold=options.scene_threshold,
                span_start=span_start,
                span_end=span_end,
                density=options.density,
            )
            planned_frames, strategy = select_hybrid_timestamps(
                span_start,
                span_end,
                scene_ts,
                desired_frames,
                settle_sec=options.scene_settle,
                display_offset=display_offset,
            )
        extracted_pairs = _timestamp_tiles(
            src_path, tools, options, tmp_dir, probe.fps, planned_frames, sampling_warnings
        )
    if not extracted_pairs:
        raise VidprismError(
            "Could not extract any frames from video.",
            code=ErrorCode.TRANSCODE_FAILED,
            component="frames",
            exit_code=ExitCode.RUNTIME_ERROR,
        )
    sampling_payload: dict[str, Any] = {
        "strategy": strategy,
        "density": "frame_range"
        if options.frame_range is not None
        else ("fixed" if fixed_interval is not None else options.density),
        "scene_threshold": None
        if (fixed_interval is not None or options.frame_range is not None)
        else options.scene_threshold,
        "scene_settle_sec": 0.0
        if (fixed_interval is not None or options.frame_range is not None)
        else options.scene_settle,
        "scene_candidates_found": len(scene_ts),
        "frames_selected": len(extracted_pairs),
        "clip_range": options.clip_range.to_dict(format_hms) if options.clip_range is not None else None,
    }
    if options.frame_range is not None:
        sampling_payload["frame_range"] = options.frame_range.to_dict()
    if fixed_interval is not None and effective_interval is not None:
        sampling_payload["interval_sec"] = (
            round(fixed_interval, 6) if fixed_interval < 0.1 else round(fixed_interval, 3)
        )
        sampling_payload["effective_interval_sec"] = (
            round(effective_interval, 6) if effective_interval < 0.1 else round(effective_interval, 3)
        )
    return SheetTiles(extracted_pairs, sampling_payload, sampling_warnings)
