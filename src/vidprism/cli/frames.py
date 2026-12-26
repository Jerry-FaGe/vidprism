"""Parse frame selectors and dispatch the frames pipeline."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import click

from ..cookies import resolve_cookies
from ..errors import ErrorCode, ExitCode, VidprismError
from ..output import parse_timecode
from ..pipelines.frames import (
    DEFAULT_SCENE_SETTLE_SEC,
    DensityMode,
    ImageFormat,
    parse_frame_index,
    parse_frame_range,
    run_frames,
)
from ..target import resolve_target
from .common import build_clip_range, common_target_options, run_structured


def _selector_values(items: tuple[str, ...]) -> Iterator[str]:
    """Expand repeated, comma-separated selectors in request order."""
    for item in items:
        for value in item.split(","):
            value = value.strip()
            if value:
                yield value


@click.command("frames")
@click.argument("target", type=str)
@click.option(
    "--grid",
    type=str,
    default="3x3",
    show_default=True,
    help="Flexible contact sheet matrix COLS×ROWS (e.g. 2x2, 3x3, 4x3, 5x4, 6x4; 1..10 per axis).",
)
@click.option(
    "--max-sheets",
    type=int,
    default=4,
    show_default=True,
    help="Maximum number of contact sheets to generate.",
)
@click.option(
    "--density",
    type=click.Choice(["auto", "sparse", "dense"], case_sensitive=False),
    default="auto",
    show_default=True,
    help="Scene-hybrid sampling density preset (dense ~3s/frame for MVs/fast edits, sparse ~28s/frame).",
)
@click.option(
    "--interval",
    "interval_sec",
    type=float,
    default=None,
    help="Fixed sampling interval in seconds (0.001-3600, e.g. 1, 0.016667); skips scene detection.",
)
@click.option(
    "--fps",
    type=float,
    default=None,
    help="Fixed sampling rate in frames/sec (0.001-240, e.g. 1, 60); alias for --interval (1 / fps).",
)
@click.option(
    "--scene-threshold",
    type=float,
    default=0.30,
    show_default=True,
    help="Scene-change detection threshold (0.05-0.95).",
)
@click.option(
    "--scene-settle",
    type=float,
    default=DEFAULT_SCENE_SETTLE_SEC,
    show_default=True,
    help="Forward offset (seconds) after detected scene cuts so fade/crossfade transitions settle cleanly.",
)
@click.option(
    "--tile-width",
    type=int,
    default=None,
    help="Per-tile pixel width (auto-balanced by grid width if omitted).",
)
@click.option("--start", type=str, default=None, help="Restrict contact sheet sampling to start time.")
@click.option("--end", type=str, default=None, help="Restrict contact sheet sampling to end time.")
@click.option(
    "--at",
    "at_raw",
    type=str,
    multiple=True,
    help="Extract native-resolution single frame(s) at timestamp(s) (repeatable or comma-separated, e.g. --at 01:24,02:36).",
)
@click.option(
    "--frame",
    "frame_raw",
    type=str,
    multiple=True,
    help="Extract native-resolution single frame(s) by 0-indexed frame number (repeatable or comma-separated, e.g. --frame 385,386,387).",
)
@click.option(
    "--frame-range",
    "frame_range_raw",
    type=str,
    default=None,
    help="Generate contact sheet(s) for an inclusive 0-indexed frame range START:END (e.g. --frame-range 383:390).",
)
@click.option(
    "--format",
    "img_format",
    type=click.Choice(["jpg", "png"], case_sensitive=False),
    default="jpg",
    show_default=True,
    help="Output image format.",
)
@click.option("--no-cache", is_flag=True, default=False, help="Ignore cached sheets/frames and regenerate.")
@common_target_options
@run_structured("frames")
def frames_cmd(
    target: str,
    grid: str,
    max_sheets: int,
    density: str,
    interval_sec: float | None,
    fps: float | None,
    scene_threshold: float,
    scene_settle: float,
    tile_width: int | None,
    start: str | None,
    end: str | None,
    at_raw: tuple[str, ...],
    frame_raw: tuple[str, ...],
    frame_range_raw: str | None,
    img_format: str,
    no_cache: bool,
    part: int | None,
    cookies_file: Path | None,
    cookies_from_browser: str | None,
    anonymous: bool,
    out_dir: Path | None,
    as_json: bool,
    as_yaml: bool,
    verbose: bool,
) -> dict[str, Any]:
    """Shelf 3: Generate timestamped/frame-indexed contact sheets or high-res single frames."""
    del as_json, as_yaml
    cookie_cfg = resolve_cookies(cookies_file, cookies_from_browser, anonymous=anonymous)
    target_spec = resolve_target(target, part=part)
    clip_range = build_clip_range(start, end)
    at_values = list(_selector_values(at_raw))
    if at_raw and not at_values:
        raise VidprismError(
            "Expected at least one timestamp for --at (e.g. --at 01:24,02:36).",
            code=ErrorCode.INVALID_ARGUMENT,
            component="frames",
            exit_code=ExitCode.USAGE,
        )
    frame_values = list(_selector_values(frame_raw))
    if frame_raw and not frame_values:
        raise VidprismError(
            "Expected at least one 0-indexed frame number for --frame (e.g. --frame 385,386).",
            code=ErrorCode.INVALID_ARGUMENT,
            component="frames",
            exit_code=ExitCode.USAGE,
        )
    at_timestamps = [parse_timecode(value) for value in at_values]
    frame_indices = [parse_frame_index(value) for value in frame_values]
    frame_range = parse_frame_range(frame_range_raw) if frame_range_raw is not None else None
    fmt_choice = cast(ImageFormat, img_format.lower())
    density_choice = cast(DensityMode, density.lower())
    return run_frames(
        target_spec,
        cookies=cookie_cfg,
        out_dir=out_dir,
        grid=grid,
        max_sheets=max_sheets,
        density=density_choice,
        interval_sec=interval_sec,
        fps=fps,
        scene_threshold=scene_threshold,
        scene_settle=scene_settle,
        tile_width=tile_width,
        clip_range=clip_range,
        at_timestamps=at_timestamps or None,
        frame_indices=frame_indices or None,
        frame_range=frame_range,
        img_format=fmt_choice,
        no_cache=no_cache,
        verbose=verbose,
    )
