"""Public frames entry point and mode dispatch."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ...cache import (
    get_video_cache_dir,
    resolve_output_dir,
    touch_cache_meta,
)
from ...media_tools import MediaTools, detect_media_tools
from ...models import ClipRange, CookieConfig, TargetSpec
from .models import (
    DEFAULT_SCENE_SETTLE_SEC,
    DensityMode,
    FrameContext,
    FrameRange,
    ImageFormat,
)
from .sheets import run_contact_sheets
from .singles import run_single_frames
from .validation import validate_options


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
    options = validate_options(
        grid=grid,
        img_format=img_format,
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
    context = FrameContext(
        target=target,
        cookies=cookies,
        tools=detect_media_tools() if tools is None else tools,
        cache_dir=get_video_cache_dir(target.source.canonical_id, create=True),
        output_dir=resolve_output_dir(target.source.canonical_id, out_dir),
        no_cache=no_cache,
        verbose=verbose,
    )
    touch_cache_meta(context.cache_dir, target.source)
    if frame_indices:
        return run_single_frames(context, "frames_index", frame_indices, img_format)
    if at_timestamps:
        timestamps_ms = [max(0, round(ts * 1000)) for ts in at_timestamps]
        return run_single_frames(context, "frames_at", timestamps_ms, img_format)
    return run_contact_sheets(context, options)
