"""Validate mutually exclusive modes and normalize sampling parameters once."""

from __future__ import annotations

from ...errors import ErrorCode, ExitCode, VidprismError
from ...models import ClipRange
from ...output import parse_grid
from .models import (
    DensityMode,
    FrameRange,
    ImageFormat,
    SheetOptions,
)
from .rendering import default_tile_width


def validate_options(
    *,
    grid: str,
    img_format: ImageFormat,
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
) -> SheetOptions:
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
    if (
        clip_range is not None
        and clip_range.end_sec is not None
        and clip_range.end_sec <= clip_range.start_sec
    ):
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
    cols, rows = parse_grid(grid)
    return SheetOptions(
        cols=cols,
        rows=rows,
        max_sheets=max_sheets,
        density=density,
        interval_us=interval_us,
        scene_threshold=norm_threshold,
        scene_settle=norm_settle,
        tile_width=tile_width if tile_width is not None else default_tile_width(cols),
        clip_range=clip_range,
        frame_range=frame_range,
        img_format=img_format,
    )
