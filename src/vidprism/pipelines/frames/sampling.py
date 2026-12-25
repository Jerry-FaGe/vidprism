"""Pure sampling planners for scene-hybrid, fixed-interval, and frame-range selection."""

from __future__ import annotations

import math
from typing import Literal

from ...errors import ErrorCode, ExitCode, VidprismError
from ...models import ClipRange
from ...output import format_hms_ms
from .models import DEFAULT_SCENE_SETTLE_SEC, DensityMode, SelectedFrame

_DENSITY_SEC_PER_FRAME: dict[DensityMode, float] = {
    "sparse": 28.0,
    "auto": 14.0,
    "dense": 3.0,
}


def select_frame_range_indices(
    start_frame: int,
    end_frame: int,
    max_frames: int,
) -> tuple[list[int], bool, int]:
    """Select inclusive integer frame indices within `max_frames`, spreading evenly if capped."""
    requested = end_frame - start_frame + 1
    if requested <= max_frames:
        return list(range(start_frame, end_frame + 1)), False, requested
    if max_frames <= 1:
        mid = start_frame + (end_frame - start_frame) // 2
        return [mid], requested > 1, requested
    step = (end_frame - start_frame) / (max_frames - 1)
    indices = [start_frame + round(i * step) for i in range(max_frames)]
    deduped = list(dict.fromkeys(indices))
    return deduped, True, requested


def compute_desired_frame_count(
    span_sec: float,
    cols: int,
    rows: int,
    max_sheets: int,
    *,
    density: DensityMode = "auto",
) -> int:
    """Scale desired frame count smoothly to span duration, density preset, and grid capacity."""
    cells_per_sheet = cols * rows
    max_total = cells_per_sheet * max_sheets
    if span_sec <= 1.0:
        return 1
    sec_per_frame = _DENSITY_SEC_PER_FRAME[density]
    ideal_sheets = min(max_sheets, max(1, math.ceil(span_sec / (cells_per_sheet * sec_per_frame))))
    target = ideal_sheets * cells_per_sheet
    max_rate = 2.0 if density == "dense" else 1.5
    max_sensible_for_short = max(1, int(math.ceil(span_sec * max_rate)))
    return max(1, min(max_total, target, max_sensible_for_short))


def select_fixed_interval_timestamps(
    span_start: float,
    span_end: float,
    interval_sec: float,
    max_frames: int,
    *,
    display_offset: float = 0.0,
    at_video_end: bool = True,
) -> tuple[list[SelectedFrame], float, bool, int]:
    """Select evenly spaced fixed-interval timestamps, capping cleanly across the full span.

    Preserves microsecond precision in `seek_sec` so high-fps sampling (e.g. 24/30/60 fps) does
    not skip or duplicate frames due to millisecond rounding. For interior time windows
    (`at_video_end=False`), uses half-open `[span_start, span_end)` sampling (absorbing <=2ms
    millisecond-quantized endpoint rounding); near physical EOF (`at_video_end=True`), keeps a
    proportional tail guard so seeks stay inside valid media.
    """
    span = max(0.0, span_end - span_start)
    if at_video_end:
        tail_guard = min(0.1, span * 0.05)
    else:
        tail_guard = min(0.002, interval_sec * 0.25)
    safe_end = max(span_start, span_end - tail_guard)
    usable_span = max(0.0, safe_end - span_start)
    requested_count = max(1, int(math.floor(usable_span / interval_sec + 1e-9)) + 1)

    if span <= 0.005 or max_frames <= 1:
        mid = round(span_start + span * 0.5, 6)
        was_capped = max_frames <= 1 and requested_count > 1
        eff_interval = usable_span if (was_capped and usable_span > 0) else interval_sec
        return (
            [SelectedFrame(time_sec=round(mid + display_offset, 3), source="interval", seek_sec=mid)],
            eff_interval,
            was_capped,
            requested_count,
        )

    if requested_count <= max_frames:
        frames = [
            SelectedFrame(
                time_sec=round(span_start + idx * interval_sec + display_offset, 3),
                source="interval",
                seek_sec=round(span_start + idx * interval_sec, 6),
            )
            for idx in range(requested_count)
        ]
        return frames, interval_sec, False, requested_count

    effective_interval = usable_span / max(1, max_frames - 1)
    frames = [
        SelectedFrame(
            time_sec=round(span_start + idx * effective_interval + display_offset, 3),
            source="interval",
            seek_sec=round(span_start + idx * effective_interval, 6),
        )
        for idx in range(max_frames)
    ]
    return frames, effective_interval, True, requested_count


def select_hybrid_timestamps(
    span_start: float,
    span_end: float,
    scene_timestamps: list[float],
    desired_frames: int,
    *,
    settle_sec: float = DEFAULT_SCENE_SETTLE_SEC,
    display_offset: float = 0.0,
) -> tuple[list[SelectedFrame], Literal["scene_hybrid", "uniform_fallback"]]:
    """Combine scene-change cuts with anchor frames, settle delay, and largest-gap uniform fallback."""
    span = max(0.0, span_end - span_start)
    if desired_frames <= 1 or span <= 0.2:
        mid = round(span_start + span * 0.5, 2)
        return [
            SelectedFrame(time_sec=round(mid + display_offset, 2), source="anchor", seek_sec=mid)
        ], "uniform_fallback"

    margin = min(0.5, span * 0.03)
    start_anchor = round(span_start + margin, 2)
    end_anchor = round(max(start_anchor + 0.1, span_end - margin), 2)

    min_gap = max(0.4, span / (desired_frames * 2.5))
    valid_scenes = sorted(t for t in scene_timestamps if start_anchor + min_gap < t < end_anchor - min_gap)

    deduped_scenes: list[float] = []
    for ts in valid_scenes:
        if not deduped_scenes or (ts - deduped_scenes[-1]) >= min_gap:
            deduped_scenes.append(round(ts, 2))

    max_scene_slots = max(0, desired_frames - 2)
    if len(deduped_scenes) > max_scene_slots and max_scene_slots > 0:
        step = (len(deduped_scenes) - 1) / max(1, max_scene_slots - 1) if max_scene_slots > 1 else 0.0
        picked_scenes = [deduped_scenes[int(round(i * step))] for i in range(max_scene_slots)]
    else:
        picked_scenes = deduped_scenes[:max_scene_slots]

    raw_selected: list[tuple[float, Literal["anchor", "scene", "uniform"]]] = [(start_anchor, "anchor")]
    raw_selected.extend((ts, "scene") for ts in picked_scenes)
    raw_selected.append((end_anchor, "anchor"))
    raw_selected.sort(key=lambda item: item[0])

    while len(raw_selected) < desired_frames:
        best_gap = -1.0
        best_idx = 0
        for idx in range(len(raw_selected) - 1):
            gap = raw_selected[idx + 1][0] - raw_selected[idx][0]
            if gap > best_gap:
                best_gap = gap
                best_idx = idx
        if best_gap <= 0.15:
            break
        midpoint = round((raw_selected[best_idx][0] + raw_selected[best_idx + 1][0]) / 2.0, 2)
        raw_selected.insert(best_idx + 1, (midpoint, "uniform"))

    settled: list[SelectedFrame] = []
    for idx, (seek_t, src_kind) in enumerate(raw_selected):
        adj_seek = seek_t
        if src_kind == "scene" and settle_sec > 0.0:
            next_t = raw_selected[idx + 1][0] if idx + 1 < len(raw_selected) else span_end
            headroom = max(0.0, min(span_end - 0.15 - seek_t, (next_t - seek_t) * 0.45))
            shift = min(settle_sec, headroom)
            if shift > 0.05:
                adj_seek = round(seek_t + shift, 2)
        settled.append(
            SelectedFrame(
                time_sec=round(adj_seek + display_offset, 2),
                source=src_kind,
                seek_sec=adj_seek,
            )
        )

    strategy: Literal["scene_hybrid", "uniform_fallback"] = (
        "scene_hybrid" if any(f.source == "scene" for f in settled) else "uniform_fallback"
    )
    return settled, strategy


def resolve_sheet_time_window(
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
