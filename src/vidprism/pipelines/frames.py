"""Shelf 3 (`frames`): Scene-change hybrid contact sheets (flexible COLS×ROWS grid) + `--at` high-res zoom."""

from __future__ import annotations

import math
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from PIL import Image, ImageDraw, ImageFont

from ..cache import (
    allocate_artifact_path,
    allocate_artifact_prefix,
    build_artifact_cache_key,
    clip_cache_tag,
    find_cached_source,
    get_video_cache_dir,
    lookup_artifact_cache,
    resolve_output_dir,
    store_artifact_cache,
    touch_cache_meta,
)
from ..errors import ErrorCode, ExitCode, VidprismError
from ..media_tools import MediaTools, detect_media_tools, probe_media, run_ffmpeg
from ..models import ClipRange, CookieConfig, TargetSpec, build_envelope
from ..output import format_filename_ts_ms, format_hms, format_hms_ms, parse_grid
from ..providers.ytdlp import download_remote_media

ImageFormat = Literal["jpg", "png"]
DensityMode = Literal["auto", "sparse", "dense"]

_DENSITY_SEC_PER_FRAME: dict[DensityMode, float] = {
    "sparse": 28.0,
    "auto": 14.0,
    "dense": 3.0,
}

_PTS_TIME_RE = re.compile(r"pts_time:\s*(\d+(?:\.\d+)?)")
_BG_COLOR = (17, 19, 24)
_HEADER_BG = (24, 27, 36)
_TILE_EMPTY_BG = (28, 31, 40)
_BORDER_COLOR = (46, 52, 68)
_TEXT_COLOR = (244, 246, 250)
_MUTED_TEXT_COLOR = (178, 186, 204)
_BADGE_BG = (12, 14, 20, 215)
_GUTTER = 6
_HEADER_HEIGHT = 40


DEFAULT_SCENE_SETTLE_SEC = 0.85


@dataclass(slots=True)
class SelectedFrame:
    time_sec: float
    source: Literal["anchor", "scene", "uniform", "interval", "frame"]
    seek_sec: float | None = None
    frame_index: int | None = None

    @property
    def file_seek_sec(self) -> float:
        return self.time_sec if self.seek_sec is None else self.seek_sec


@dataclass(slots=True)
class FrameRange:
    """Inclusive 0-indexed frame number range."""

    start_frame: int
    end_frame: int

    def to_dict(self) -> dict[str, int]:
        return {"start_frame": self.start_frame, "end_frame": self.end_frame}


_FRAME_RANGE_RE = re.compile(r"^\s*(\d+)\s*[:\-]\s*(\d+)\s*$")


def parse_frame_index(value: str | int) -> int:
    """Parse a non-negative 0-indexed frame number."""
    raw = str(value).strip()
    if not raw or not raw.isdigit():
        raise VidprismError(
            f"Invalid frame index '{value}'. Expected a non-negative integer (e.g. 0, 385).",
            code=ErrorCode.INVALID_ARGUMENT,
            component="frames",
            exit_code=ExitCode.USAGE,
        )
    return int(raw)


def parse_frame_range(value: str) -> FrameRange:
    """Parse an inclusive 0-indexed frame range `START:END` (or `START-END`)."""
    match = _FRAME_RANGE_RE.match(value or "")
    if not match:
        raise VidprismError(
            f"Invalid --frame-range '{value}'. Expected START:END (e.g. 383:390).",
            code=ErrorCode.INVALID_ARGUMENT,
            component="frames",
            exit_code=ExitCode.USAGE,
        )
    start_f = int(match.group(1))
    end_f = int(match.group(2))
    if end_f < start_f:
        raise VidprismError(
            f"Invalid --frame-range '{value}': end frame ({end_f}) must be >= start frame ({start_f}).",
            code=ErrorCode.INVALID_ARGUMENT,
            component="frames",
            exit_code=ExitCode.USAGE,
        )
    return FrameRange(start_frame=start_f, end_frame=end_f)


def select_frame_range_indices(start_frame: int, end_frame: int, max_frames: int) -> tuple[list[int], bool, int]:
    """Select inclusive integer frame indices within `max_frames`, spreading evenly if capped."""
    requested = end_frame - start_frame + 1
    if requested <= max_frames:
        return list(range(start_frame, end_frame + 1)), False, requested
    if max_frames <= 1:
        mid = start_frame + (end_frame - start_frame) // 2
        return [mid], requested > 1, requested
    step = (end_frame - start_frame) / (max_frames - 1)
    indices = [start_frame + round(i * step) for i in range(max_frames)]
    # Guarantee strictly unique indices in order while preserving endpoints.
    deduped = list(dict.fromkeys(indices))
    return deduped, True, requested


def _build_select_expr(sorted_indices: list[int]) -> str:
    """Compress sorted frame indices into a concise ffmpeg `select` expression."""
    if not sorted_indices:
        return "0"
    runs: list[tuple[int, int]] = []
    run_start = run_end = sorted_indices[0]
    for idx in sorted_indices[1:]:
        if idx == run_end + 1:
            run_end = idx
        else:
            runs.append((run_start, run_end))
            run_start = run_end = idx
    runs.append((run_start, run_end))
    parts = [f"eq(n,{a})" if a == b else f"between(n,{a},{b})" for a, b in runs]
    return "+".join(parts)


_MAX_DEFAULT_SHEET_WIDTH = 2048


def default_tile_width(cols: int) -> int:
    """Choose a balanced per-tile width keeping default sheet width <= 2048px for any COLS×ROWS grid."""
    if cols <= 3:
        return 640
    raw = (_MAX_DEFAULT_SHEET_WIDTH - _GUTTER) // cols - _GUTTER
    even = raw - (raw % 2)
    return max(160, min(504, even))


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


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
    # Avoid sampling excessive redundant frames per second on ultra-short clips.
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
) -> tuple[list[SelectedFrame], float, bool, int]:
    """Select evenly spaced fixed-interval timestamps, capping cleanly across the full span.

    Returns `(frames, effective_interval_sec, was_capped, requested_count)`.
    """
    span = max(0.0, span_end - span_start)
    tail_guard = min(0.1, span * 0.05)
    safe_end = max(span_start, span_end - tail_guard)
    usable_span = max(0.0, safe_end - span_start)
    requested_count = max(1, int(math.floor(usable_span / interval_sec + 1e-9)) + 1)

    if span <= 0.005 or max_frames <= 1:
        mid = round(span_start + span * 0.5, 3)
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
                seek_sec=round(span_start + idx * interval_sec, 3),
            )
            for idx in range(requested_count)
        ]
        return frames, interval_sec, False, requested_count

    effective_interval = usable_span / max(1, max_frames - 1)
    frames = [
        SelectedFrame(
            time_sec=round(span_start + idx * effective_interval + display_offset, 3),
            source="interval",
            seek_sec=round(span_start + idx * effective_interval, 3),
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
    """Combine scene-change cuts with anchor frames, settle delay, and largest-gap uniform fallback.

    `span_start`/`span_end`/`scene_timestamps` operate in file-local seek coordinates, while
    `display_offset` shifts reported `time_sec` back to the original video timeline (critical when
    remote `--start/--end` downloads an already-trimmed clip starting at local 00:00).
    """
    span = max(0.0, span_end - span_start)
    if desired_frames <= 1 or span <= 0.2:
        mid = round(span_start + span * 0.5, 2)
        return [
            SelectedFrame(time_sec=round(mid + display_offset, 2), source="anchor", seek_sec=mid)
        ], "uniform_fallback"

    margin = min(0.5, span * 0.03)
    start_anchor = round(span_start + margin, 2)
    end_anchor = round(max(start_anchor + 0.1, span_end - margin), 2)

    # Filter scene timestamps inside the active span and enforce minimum separation from anchors too.
    min_gap = max(0.4, span / (desired_frames * 2.5))
    valid_scenes = sorted(t for t in scene_timestamps if start_anchor + min_gap < t < end_anchor - min_gap)

    deduped_scenes: list[float] = []
    for ts in valid_scenes:
        if not deduped_scenes or (ts - deduped_scenes[-1]) >= min_gap:
            deduped_scenes.append(round(ts, 2))

    # Subsample scene cuts evenly if there are more cuts than budget.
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

    # Fill largest empty time gaps with uniform midpoints until desired_frames is reached.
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

    # Shift scene-change cuts slightly forward so fade/crossfade transitions settle cleanly.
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


def detect_scene_changes(
    src_path: Path,
    *,
    tools: MediaTools,
    threshold: float,
    span_start: float,
    span_end: float,
    density: DensityMode = "auto",
) -> list[float]:
    """Detect scene change timestamps using ffmpeg's native `select='gt(scene,T)'` filter.

    Subsampling to 1 fps (2 fps for clips <= 15s, or <= 180s in dense mode) catches both hard
    cuts and smooth 1-2s crossfades/dissolves while keeping long-video decoding fast.
    """
    span = max(0.0, span_end - span_start)
    sample_fps = 2 if (span <= 15.0 or (density == "dense" and span <= 180.0)) else 1
    vf = f"fps={sample_fps},select='gt(scene,{threshold:.3f})',showinfo"

    args: list[str] = []
    if span_start > 0:
        args.extend(["-ss", f"{span_start:.3f}"])
    args.extend(["-i", str(src_path)])
    if span > 0:
        args.extend(["-t", f"{span:.3f}"])
    args.extend(["-an", "-vf", vf, "-f", "null", "-"])

    proc = run_ffmpeg(
        args,
        tools,
        command="frames",
        reason="scene-change detection",
        timeout=600.0,
        check=False,
    )
    timestamps: list[float] = []
    for match in _PTS_TIME_RE.finditer(proc.stderr or ""):
        try:
            rel_ts = float(match.group(1))
            timestamps.append(round(span_start + rel_ts, 2))
        except ValueError:
            continue
    return timestamps


def _extract_single_frame_file(
    src_path: Path,
    timestamp_sec: float,
    out_path: Path,
    *,
    tools: MediaTools,
    tile_width: int | None = None,
    img_format: ImageFormat = "jpg",
    quality_level: int = 2,
) -> bool:
    args: list[str] = [
        "-y",
        "-ss",
        f"{max(0.0, timestamp_sec):.3f}",
        "-i",
        str(src_path),
        "-frames:v",
        "1",
    ]
    if tile_width is not None:
        args.extend(["-vf", f"scale={tile_width}:-2"])
    if img_format == "jpg":
        args.extend(["-q:v", str(quality_level)])
    args.append(str(out_path))

    proc = run_ffmpeg(
        args,
        tools,
        command="frames",
        reason="frame extraction",
        timeout=60.0,
        check=False,
    )
    return proc.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0


def _extract_frames_by_index(
    src_path: Path,
    sorted_indices: list[int],
    dest_dir: Path,
    *,
    tools: MediaTools,
    tile_width: int | None = None,
    img_format: ImageFormat = "jpg",
    quality_level: int = 2,
) -> dict[int, tuple[Path, float | None]]:
    """Extract exact 0-indexed decoded frames in a single pass via ffmpeg `select` + `showinfo`.

    Returns `{frame_index: (extracted_path, decoded_pts_sec)}` for all frames that exist in the video.
    """
    if not sorted_indices:
        return {}
    select_expr = _build_select_expr(sorted_indices)
    vf_parts = [f"select='{select_expr}'", "showinfo"]
    if tile_width is not None:
        vf_parts.append(f"scale={tile_width}:-2")
    vf = ",".join(vf_parts)

    pattern = dest_dir / f"seq_%05d.{img_format}"
    args: list[str] = [
        "-y",
        "-i",
        str(src_path),
        "-an",
        "-vf",
        vf,
        "-fps_mode",
        "passthrough",
        "-frames:v",
        str(len(sorted_indices)),
    ]
    if img_format == "jpg":
        args.extend(["-q:v", str(quality_level)])
    args.append(str(pattern))

    proc = run_ffmpeg(
        args,
        tools,
        command="frames",
        reason="exact frame-index extraction",
        timeout=300.0,
        check=False,
    )
    pts_list: list[float] = []
    for match in _PTS_TIME_RE.finditer(proc.stderr or ""):
        try:
            pts_list.append(float(match.group(1)))
        except ValueError:
            continue

    extracted: dict[int, tuple[Path, float | None]] = {}
    for seq_num, frame_idx in enumerate(sorted_indices, start=1):
        img_file = dest_dir / f"seq_{seq_num:05d}.{img_format}"
        if img_file.is_file() and img_file.stat().st_size > 0:
            pts_val = pts_list[seq_num - 1] if (seq_num - 1) < len(pts_list) else None
            extracted[frame_idx] = (img_file, pts_val)
    return extracted


def _should_use_subsecond_labels(frames: list[SelectedFrame]) -> bool:
    """Switch contact-sheet labels to millisecond precision when whole-second labels would collide or blur."""
    if not frames:
        return False
    if any(f.frame_index is not None for f in frames):
        return True
    if (frames[-1].time_sec - frames[0].time_sec) < 10.0:
        return True
    if any((frames[i + 1].time_sec - frames[i].time_sec) < 1.0 for i in range(len(frames) - 1)):
        return True
    hms_labels = [format_hms(f.time_sec) for f in frames]
    return len(set(hms_labels)) < len(hms_labels)


def _compose_contact_sheet(
    tile_entries: list[tuple[SelectedFrame, Path]],
    *,
    cols: int,
    rows: int,
    tile_width: int,
    sheet_index: int,
    total_sheets: int,
    canonical_id: str,
    out_path: Path,
    img_format: ImageFormat,
) -> tuple[int, int, list[dict[str, Any]]]:
    """Compose a timestamped COLS×ROWS contact sheet using Pillow."""
    opened: list[tuple[SelectedFrame, Image.Image]] = []
    tile_height = max(120, int(round(tile_width * 9 / 16)))

    for frame, img_path in tile_entries:
        with Image.open(img_path) as im:
            rgb = im.convert("RGB")
            if rgb.width != tile_width:
                new_h = max(1, int(round(rgb.height * (tile_width / rgb.width))))
                rgb = rgb.resize((tile_width, new_h), Image.Resampling.LANCZOS)
            opened.append((frame, rgb))

    if opened:
        tile_height = max(im.height for _, im in opened)

    canvas_w = _GUTTER + cols * (tile_width + _GUTTER)
    canvas_h = _HEADER_HEIGHT + _GUTTER + rows * (tile_height + _GUTTER)

    canvas = Image.new("RGBA", (canvas_w, canvas_h), _BG_COLOR + (255,))
    draw = ImageDraw.Draw(canvas, "RGBA")

    # Header bar
    draw.rectangle([0, 0, canvas_w, _HEADER_HEIGHT], fill=_HEADER_BG + (255,))
    header_font = _load_font(max(13, min(18, int(tile_width * 0.032))))
    badge_font = _load_font(max(12, min(20, int(tile_width * 0.034))))
    cell_font = _load_font(max(10, min(15, int(tile_width * 0.024))))

    sheet_frames = [f for f, _ in opened]
    use_subsec = _should_use_subsecond_labels(sheet_frames)
    ts_fmt = format_hms_ms if use_subsec else format_hms
    t_start = ts_fmt(opened[0][0].time_sec) if opened else ts_fmt(0.0)
    t_end = ts_fmt(opened[-1][0].time_sec) if opened else ts_fmt(0.0)
    if opened and opened[0][0].frame_index is not None and opened[-1][0].frame_index is not None:
        frame_span = f"F{opened[0][0].frame_index}-F{opened[-1][0].frame_index}  |  "
    else:
        frame_span = ""
    header_text = f"Sheet {sheet_index}/{total_sheets}  |  {frame_span}{t_start} - {t_end}  |  {cols}x{rows}  |  {canonical_id}"
    draw.text((12, (_HEADER_HEIGHT - 16) // 2), header_text, fill=_TEXT_COLOR + (255,), font=header_font)

    frames_meta: list[dict[str, Any]] = []

    for idx in range(cols * rows):
        r, c = divmod(idx, cols)
        x = _GUTTER + c * (tile_width + _GUTTER)
        y = _HEADER_HEIGHT + _GUTTER + r * (tile_height + _GUTTER)

        if idx >= len(opened):
            draw.rectangle(
                [x, y, x + tile_width, y + tile_height],
                fill=_TILE_EMPTY_BG + (255,),
                outline=_BORDER_COLOR + (255,),
                width=1,
            )
            continue

        frame, tile_im = opened[idx]
        # Letterbox vertically if tile is slightly shorter than row max height.
        draw.rectangle([x, y, x + tile_width, y + tile_height], fill=(0, 0, 0, 255))
        y_off = y + (tile_height - tile_im.height) // 2
        canvas.paste(tile_im, (x, y_off))
        draw.rectangle(
            [x, y, x + tile_width - 1, y + tile_height - 1],
            outline=_BORDER_COLOR + (255,),
            width=1,
        )

        cell_label = f"r{r + 1}c{c + 1}"
        ts_label = ts_fmt(frame.time_sec)
        badge_label = f"F{frame.frame_index} · {ts_label}" if frame.frame_index is not None else ts_label

        # Top-left subtle cell coordinate pill.
        c_bbox = draw.textbbox((0, 0), cell_label, font=cell_font)
        cw = c_bbox[2] - c_bbox[0]
        ch = c_bbox[3] - c_bbox[1]
        draw.rounded_rectangle(
            [x + 6, y + 6, x + 6 + cw + 10, y + 6 + ch + 6],
            radius=4,
            fill=_BADGE_BG,
        )
        draw.text((x + 11, y + 8), cell_label, fill=_MUTED_TEXT_COLOR + (255,), font=cell_font)

        # Bottom-left high-contrast timestamp (and frame index when present) badge.
        t_bbox = draw.textbbox((0, 0), badge_label, font=badge_font)
        tw = t_bbox[2] - t_bbox[0]
        th = t_bbox[3] - t_bbox[1]
        bx0 = x + 6
        by1 = y + tile_height - 6
        by0 = by1 - th - 10
        bx1 = bx0 + tw + 14
        draw.rounded_rectangle([bx0, by0, bx1, by1], radius=5, fill=_BADGE_BG)
        draw.text((bx0 + 7, by0 + 4), badge_label, fill=_TEXT_COLOR + (255,), font=badge_font)

        meta_entry: dict[str, Any] = {
            "cell": cell_label,
            "time_sec": frame.time_sec,
            "time_hms": ts_label,
            "source": frame.source,
        }
        if frame.frame_index is not None:
            meta_entry["frame_index"] = frame.frame_index
        frames_meta.append(meta_entry)

    final_img = canvas.convert("RGB")
    tmp_path = out_path.with_suffix(f".tmp.{img_format}")
    if img_format == "png":
        final_img.save(tmp_path, format="PNG", optimize=True)
    else:
        final_img.save(tmp_path, format="JPEG", quality=88, optimize=True)
    tmp_path.replace(out_path)
    return canvas_w, canvas_h, frames_meta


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
        # Reuse either a muxed video from `watch` or a video-only source from a prior `frames` run.
        cached_raw = find_cached_source(cache_dir, "video") or find_cached_source(cache_dir, "vonly")
        if cached_raw is not None:
            return cached_raw, False

    source_dir = cache_dir / "source"
    c_tag = clip_cache_tag(clip_range)
    # Keep video-only cache strictly separated (`vonly_`) so `watch` never mistakes it for muxed video+audio.
    dl_prefix = f"fclip_{c_tag}" if clip_range is not None else "vonly_h720"
    fmt_sel = (
        "bestvideo[height<=720][vcodec^=avc1]/bestvideo[height<=720]/"
        "best[height<=720]/best"
    )
    return download_remote_media(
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
    scene_threshold = round(scene_threshold, 3)
    scene_settle = round(scene_settle, 3)
    interval_us: int | None = None
    if fixed_interval is not None:
        interval_us = max(1, round(fixed_interval * 1_000_000))
        fixed_interval = interval_us / 1_000_000.0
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

    cols, rows = parse_grid(grid)
    resolved_tools = detect_media_tools() if tools is None else tools
    cache_dir = get_video_cache_dir(target.source.canonical_id, create=True)
    output_dir = resolve_output_dir(target.source.canonical_id, out_dir)
    touch_cache_meta(cache_dir, target.source)

    warnings: list[str] = list(target.warnings)

    # Mode C: Exact 0-indexed native frame extraction (`--frame`) with per-index contract caching.
    if frame_indices:
        ext = img_format
        idx_cached_entries: list[dict[str, Any] | None] = []
        for f_idx in frame_indices:
            idx_params: dict[str, Any] = {"frame_index": f_idx, "img_format": ext}
            idx_entry = (
                None
                if no_cache
                else lookup_artifact_cache(
                    output_dir,
                    canonical_id=target.source.canonical_id,
                    command="frames_index",
                    params=idx_params,
                )
            )
            idx_cached_entries.append(idx_entry)

        if not no_cache and all(e is not None for e in idx_cached_entries):
            cached_idx_frames: list[dict[str, Any]] = []
            for idx_entry in idx_cached_entries:
                assert idx_entry is not None
                f_path = output_dir / idx_entry["files"][0]
                frame_meta = dict(idx_entry["payload"]["frame"])
                frame_meta["path"] = str(f_path)
                cached_idx_frames.append(frame_meta)
            return build_envelope(
                "frames",
                status="ok",
                source=target.source,
                payload={"mode": "single_frame", "frames": cached_idx_frames, "cached": True},
                warnings=warnings,
            )

        resolved_tools.require_ffmpeg("frames", "Exact frame-index extraction (--frame)")
        src_path, _ = _acquire_video_for_frames(
            target,
            cache_dir=cache_dir,
            cookies=cookies,
            tools=resolved_tools,
            clip_range=None,
            no_cache=no_cache,
            verbose=verbose,
        )
        src_probe = probe_media(src_path, tools=resolved_tools)
        missing_indices = sorted(
            {
                f_idx
                for f_idx, entry in zip(frame_indices, idx_cached_entries, strict=True)
                if entry is None
            }
        )

        newly_extracted: dict[int, dict[str, Any]] = {}
        if missing_indices:
            with tempfile.TemporaryDirectory(prefix="vidprism_fidx_") as tmp_dir_str:
                tmp_dir = Path(tmp_dir_str)
                raw_map = _extract_frames_by_index(
                    src_path,
                    missing_indices,
                    tmp_dir,
                    tools=resolved_tools,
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
                for f_idx in missing_indices:
                    tmp_img, pts_sec = raw_map[f_idx]
                    idx_params = {"frame_index": f_idx, "img_format": ext}
                    idx_key = build_artifact_cache_key(
                        target.source.canonical_id, "frames_index", idx_params
                    )
                    out_path = allocate_artifact_path(
                        output_dir,
                        f"frame_f{f_idx:06d}.{ext}",
                        canonical_id=target.source.canonical_id,
                        cache_key=idx_key,
                    )
                    shutil.copy2(tmp_img, out_path)
                    if pts_sec is None:
                        pts_sec = (f_idx / src_probe.fps) if (src_probe.fps and src_probe.fps > 0) else 0.0
                    with Image.open(out_path) as im:
                        w, h = im.size
                    idx_frame_item: dict[str, Any] = {
                        "frame_index": f_idx,
                        "time_sec": round(pts_sec, 6),
                        "time_hms": format_hms_ms(pts_sec),
                        "path": str(out_path),
                        "width": w,
                        "height": h,
                        "size_mb": round(out_path.stat().st_size / (1024 * 1024), 3),
                    }
                    store_artifact_cache(
                        output_dir,
                        canonical_id=target.source.canonical_id,
                        command="frames_index",
                        params=idx_params,
                        files=[out_path],
                        payload={"frame": idx_frame_item},
                    )
                    newly_extracted[f_idx] = idx_frame_item

        ordered_frames: list[dict[str, Any]] = []
        for f_idx, idx_entry in zip(frame_indices, idx_cached_entries, strict=True):
            if idx_entry is not None:
                f_path = output_dir / idx_entry["files"][0]
                frame_meta = dict(idx_entry["payload"]["frame"])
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

    # Mode B: High-res single-frame extraction (`--at`) with per-timestamp contract caching.
    if at_timestamps:
        ext = img_format
        norm_requests = [(max(0, round(ts * 1000)), max(0, round(ts * 1000)) / 1000.0) for ts in at_timestamps]
        cached_entries: list[dict[str, Any] | None] = []
        for ts_ms, _ in norm_requests:
            item_params: dict[str, Any] = {"at_ms": ts_ms, "img_format": ext}
            entry = (
                None
                if no_cache
                else lookup_artifact_cache(
                    output_dir,
                    canonical_id=target.source.canonical_id,
                    command="frames_at",
                    params=item_params,
                )
            )
            cached_entries.append(entry)

        if not no_cache and all(e is not None for e in cached_entries):
            cached_frames: list[dict[str, Any]] = []
            cached_warnings: list[str] = []
            for entry in cached_entries:
                assert entry is not None
                f_path = output_dir / entry["files"][0]
                frame_meta = dict(entry["payload"]["frame"])
                frame_meta["path"] = str(f_path)
                cached_frames.append(frame_meta)
                for w in entry.get("warnings") or []:
                    if w not in cached_warnings:
                        cached_warnings.append(str(w))
            return build_envelope(
                "frames",
                status="ok",
                source=target.source,
                payload={"mode": "single_frame", "frames": cached_frames, "cached": True},
                warnings=warnings + cached_warnings,
            )

        resolved_tools.require_ffmpeg("frames", "High-resolution single-frame extraction (--at)")
        src_path, _ = _acquire_video_for_frames(
            target,
            cache_dir=cache_dir,
            cookies=cookies,
            tools=resolved_tools,
            clip_range=None,
            no_cache=no_cache,
            verbose=verbose,
        )
        src_probe = probe_media(src_path, tools=resolved_tools)
        max_dur = src_probe.duration_sec

        extracted_frames: list[dict[str, Any]] = []
        batch_warnings: list[str] = []
        session_done: dict[int, tuple[dict[str, Any], list[str]]] = {}

        for (ts_ms, norm_ts), entry in zip(norm_requests, cached_entries, strict=True):
            if entry is not None:
                f_path = output_dir / entry["files"][0]
                frame_meta = dict(entry["payload"]["frame"])
                frame_meta["path"] = str(f_path)
                extracted_frames.append(frame_meta)
                for w in entry.get("warnings") or []:
                    if w not in batch_warnings:
                        batch_warnings.append(str(w))
                continue

            if ts_ms in session_done:
                done_meta, done_warns = session_done[ts_ms]
                extracted_frames.append(dict(done_meta))
                for w in done_warns:
                    if w not in batch_warnings:
                        batch_warnings.append(w)
                continue

            item_params = {"at_ms": ts_ms, "img_format": ext}
            item_key = build_artifact_cache_key(target.source.canonical_id, "frames_at", item_params)
            preferred_name = f"frame_{format_filename_ts_ms(norm_ts)}.{ext}"
            out_path = allocate_artifact_path(
                output_dir,
                preferred_name,
                canonical_id=target.source.canonical_id,
                cache_key=item_key,
            )

            eff_ts = norm_ts
            frame_warnings: list[str] = []
            if max_dur is not None and eff_ts >= max_dur:
                eff_ts = max(0.0, max_dur - 0.15)
                frame_warnings.append(
                    f"Requested timestamp {format_hms(norm_ts)} exceeded duration ({format_hms(max_dur)}); "
                    f"clamped to {format_hms(eff_ts)}."
                )

            ok = _extract_single_frame_file(
                src_path,
                eff_ts,
                out_path,
                tools=resolved_tools,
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
            with Image.open(out_path) as im:
                w, h = im.size
            frame_item: dict[str, Any] = {
                "time_sec": round(eff_ts, 3),
                "time_hms": format_hms(eff_ts),
                "path": str(out_path),
                "width": w,
                "height": h,
                "size_mb": round(out_path.stat().st_size / (1024 * 1024), 3),
            }
            store_artifact_cache(
                output_dir,
                canonical_id=target.source.canonical_id,
                command="frames_at",
                params=item_params,
                files=[out_path],
                payload={"frame": frame_item},
                warnings=frame_warnings,
            )
            session_done[ts_ms] = (frame_item, frame_warnings)
            extracted_frames.append(frame_item)
            for fw in frame_warnings:
                if fw not in batch_warnings:
                    batch_warnings.append(fw)

        return build_envelope(
            "frames",
            status="ok",
            source=target.source,
            payload={"mode": "single_frame", "frames": extracted_frames, "cached": False},
            warnings=warnings + batch_warnings,
        )

    # Mode A: Contact sheet generation (unified contract cache in `.vidprism_cache.json`).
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
        preferred_prefix = f"sheet_{cols}x{rows}_ms{max_sheets}{density_tag}_t{thresh_tag}_s{settle_tag}_w{eff_tile_width}_{c_tag}"

    sheet_cache_key = build_artifact_cache_key(target.source.canonical_id, "frames_sheet", sheet_params)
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

    sheet_prefix = allocate_artifact_prefix(
        output_dir,
        preferred_prefix,
        canonical_id=target.source.canonical_id,
        cache_key=sheet_cache_key,
        ext=img_format,
    )

    resolved_tools.require_ffmpeg("frames", "Scene-change detection and contact sheet rendering")
    src_path, range_already_applied = _acquire_video_for_frames(
        target,
        cache_dir=cache_dir,
        cookies=cookies,
        tools=resolved_tools,
        clip_range=clip_range,
        no_cache=no_cache,
        verbose=verbose,
    )
    src_probe = probe_media(src_path, tools=resolved_tools)
    total_dur = src_probe.duration_sec or 0.0

    if clip_range is not None and not range_already_applied:
        span_start = min(clip_range.start_sec, max(0.0, total_dur - 0.1)) if total_dur else clip_range.start_sec
        span_end = (
            min(clip_range.end_sec, total_dur)
            if (clip_range.end_sec is not None and total_dur)
            else (clip_range.end_sec if clip_range.end_sec is not None else total_dur)
        )
        display_offset = 0.0
    else:
        span_start = 0.0
        span_end = total_dur
        display_offset = clip_range.start_sec if (clip_range is not None and range_already_applied) else 0.0

    span_sec = max(0.0, span_end - span_start)
    cells_per_sheet = cols * rows
    max_total_frames = cells_per_sheet * max_sheets

    scene_ts: list[float] = []
    sampling_warnings: list[str] = []
    effective_interval: float | None = None
    selected_frames: list[SelectedFrame] = []
    strategy: Literal["scene_hybrid", "uniform_fallback", "fixed_interval", "frame_range"]

    sheets_out: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="vidprism_tiles_") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        extracted_pairs: list[tuple[SelectedFrame, Path]] = []

        if frame_range is not None:
            strategy = "frame_range"
            chosen_indices, was_capped, requested_count = select_frame_range_indices(
                frame_range.start_frame,
                frame_range.end_frame,
                max_total_frames,
            )
            if was_capped:
                sampling_warnings.append(
                    f"Requested frame range {frame_range.start_frame}:{frame_range.end_frame} "
                    f"({requested_count} frames) exceeded grid capacity ({max_total_frames} frames for "
                    f"{cols}x{rows} x {max_sheets} sheets); sampled {len(chosen_indices)} evenly spaced frames. "
                    "Increase --max-sheets / --grid or narrow --frame-range for every frame."
                )
            raw_map = _extract_frames_by_index(
                src_path,
                chosen_indices,
                tmp_dir,
                tools=resolved_tools,
                tile_width=eff_tile_width,
                img_format="jpg",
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
                selected_frames.append(sf)
                extracted_pairs.append((sf, tile_path))
            if len(selected_frames) < len(chosen_indices):
                last_idx = selected_frames[-1].frame_index
                sampling_warnings.append(
                    f"Requested --frame-range {frame_range.start_frame}:{frame_range.end_frame} "
                    f"exceeded video length; stopped at frame {last_idx}."
                )
        else:
            if fixed_interval is not None:
                selected_frames, effective_interval, was_capped, requested_count = select_fixed_interval_timestamps(
                    span_start,
                    span_end,
                    fixed_interval,
                    max_total_frames,
                    display_offset=display_offset,
                )
                strategy = "fixed_interval"
                if was_capped:
                    sampling_warnings.append(
                        f"Requested fixed sampling (~{requested_count} frames at {fixed_interval:.3g}s interval) "
                        f"exceeded grid capacity ({max_total_frames} frames for {cols}x{rows} x {max_sheets} sheets); "
                        f"capped to {len(selected_frames)} evenly spaced frames ({effective_interval:.3g}s effective interval). "
                        "Increase --max-sheets / --grid or narrow with --start/--end for full density."
                    )
            else:
                desired_frames = compute_desired_frame_count(span_sec, cols, rows, max_sheets, density=density)
                scene_ts = detect_scene_changes(
                    src_path,
                    tools=resolved_tools,
                    threshold=scene_threshold,
                    span_start=span_start,
                    span_end=span_end,
                    density=density,
                )
                selected_frames, strategy = select_hybrid_timestamps(
                    span_start,
                    span_end,
                    scene_ts,
                    desired_frames,
                    settle_sec=scene_settle,
                    display_offset=display_offset,
                )

            for idx, frame in enumerate(selected_frames):
                tile_path = tmp_dir / f"tile_{idx:04d}.jpg"
                ok = _extract_single_frame_file(
                    src_path,
                    frame.file_seek_sec,
                    tile_path,
                    tools=resolved_tools,
                    tile_width=eff_tile_width,
                    img_format="jpg",
                    quality_level=3,
                )
                if ok:
                    extracted_pairs.append((frame, tile_path))

        if not extracted_pairs:
            raise VidprismError(
                "Could not extract any frames from video.",
                code=ErrorCode.TRANSCODE_FAILED,
                component="frames",
                exit_code=ExitCode.RUNTIME_ERROR,
            )

        total_sheets = math.ceil(len(extracted_pairs) / cells_per_sheet)
        for sheet_idx in range(total_sheets):
            chunk = extracted_pairs[sheet_idx * cells_per_sheet : (sheet_idx + 1) * cells_per_sheet]
            sheet_file = output_dir / f"{sheet_prefix}_{sheet_idx + 1:02d}.{img_format}"
            w, h, frames_meta = _compose_contact_sheet(
                chunk,
                cols=cols,
                rows=rows,
                tile_width=eff_tile_width,
                sheet_index=sheet_idx + 1,
                total_sheets=total_sheets,
                canonical_id=target.source.canonical_id,
                out_path=sheet_file,
                img_format=img_format,
            )
            t_start = frames_meta[0]["time_hms"] if frames_meta else "00:00"
            t_end = frames_meta[-1]["time_hms"] if frames_meta else "00:00"
            sheets_out.append(
                {
                    "index": sheet_idx + 1,
                    "path": str(sheet_file),
                    "width": w,
                    "height": h,
                    "size_mb": round(sheet_file.stat().st_size / (1024 * 1024), 3),
                    "time_range": f"{t_start}-{t_end}",
                    "frames": frames_meta,
                }
            )

    sampling_payload: dict[str, Any] = {
        "strategy": strategy,
        "density": "frame_range" if frame_range is not None else ("fixed" if fixed_interval is not None else density),
        "scene_threshold": None if (fixed_interval is not None or frame_range is not None) else scene_threshold,
        "scene_settle_sec": 0.0 if (fixed_interval is not None or frame_range is not None) else scene_settle,
        "scene_candidates_found": len(scene_ts),
        "frames_selected": len(selected_frames),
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

    payload: dict[str, Any] = {
        "mode": "contact_sheet",
        "grid": f"{cols}x{rows}",
        "tile_width": eff_tile_width,
        "sampling": sampling_payload,
        "sheets": sheets_out,
        "cached": False,
    }
    store_artifact_cache(
        output_dir,
        canonical_id=target.source.canonical_id,
        command="frames_sheet",
        params=sheet_params,
        files=[Path(s["path"]) for s in sheets_out],
        payload=payload,
        warnings=sampling_warnings,
    )

    return build_envelope(
        "frames",
        status="ok",
        source=target.source,
        payload=payload,
        warnings=warnings + sampling_warnings,
    )
