"""FFmpeg-backed scene detection, exact frame-index decoding, and dense single-pass extraction."""

from __future__ import annotations

import bisect
import re
from pathlib import Path

from ...media_tools import MediaTools, run_ffmpeg
from .models import DensityMode, ImageFormat, SelectedFrame

_PTS_TIME_RE = re.compile(r"pts_time:\s*(\d+(?:\.\d+)?)")
_FRAME_COUNT_RE = re.compile(r"frame=\s*(\d+)")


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


def count_video_frames(src_path: Path, tools: MediaTools) -> int | None:
    """Count total video frames rapidly via packet demux (`-c copy -f null -`, no decoding)."""
    if not tools.ffmpeg_available:
        return None
    proc = run_ffmpeg(
        ["-i", str(src_path), "-map", "0:v:0", "-c", "copy", "-f", "null", "-"],
        tools,
        command="frames",
        reason="counting video frames",
        timeout=60.0,
        check=False,
    )
    matches = _FRAME_COUNT_RE.findall(proc.stderr or "")
    if not matches:
        return None
    try:
        count = int(matches[-1])
        return count if count > 0 else None
    except ValueError:
        return None


def detect_scene_changes(
    src_path: Path,
    *,
    tools: MediaTools,
    threshold: float,
    span_start: float,
    span_end: float,
    density: DensityMode = "auto",
) -> list[float]:
    """Detect scene change timestamps using ffmpeg's native `select='gt(scene,T)'` filter."""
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


def extract_single_frame_file(
    src_path: Path,
    timestamp_sec: float,
    out_path: Path,
    *,
    tools: MediaTools,
    tile_width: int | None = None,
    img_format: ImageFormat = "jpg",
    quality_level: int = 2,
) -> bool:
    """Extract one frame at `timestamp_sec` (microsecond precision seek)."""
    args: list[str] = [
        "-y",
        "-ss",
        f"{max(0.0, timestamp_sec):.6f}",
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


def extract_frames_by_index(
    src_path: Path,
    sorted_indices: list[int],
    dest_dir: Path,
    *,
    tools: MediaTools,
    tile_width: int | None = None,
    img_format: ImageFormat = "jpg",
    quality_level: int = 2,
) -> dict[int, tuple[Path, float | None]]:
    """Extract exact 0-indexed decoded frames in a single pass via ffmpeg `select` + `showinfo`."""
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


def should_use_dense_single_pass(
    frames: list[SelectedFrame],
    src_fps: float | None,
) -> bool:
    """Use single-pass continuous decoding for short/dense ranges so high-fps sampling never skips frames."""
    if len(frames) < 2:
        return False
    seeks = [f.file_seek_sec for f in frames]
    span = max(seeks) - min(seeks)
    if span <= 0.0:
        return True
    avg_gap = span / max(1, len(frames) - 1)
    est_fps = src_fps if (src_fps and src_fps > 0) else 30.0
    est_source_frames = span * est_fps
    return span <= 15.0 and est_source_frames <= 450.0 and avg_gap <= 1.0


def extract_frames_by_timestamps_dense(
    src_path: Path,
    frames: list[SelectedFrame],
    dest_dir: Path,
    *,
    tools: MediaTools,
    tile_width: int | None = None,
    img_format: ImageFormat = "jpg",
    quality_level: int = 3,
    src_fps: float | None = None,
) -> list[tuple[SelectedFrame, Path | None]]:
    """Decode a short continuous window in one ffmpeg pass and match each target to its nearest decoded PTS."""
    if not frames:
        return []

    seeks = [f.file_seek_sec for f in frames]
    min_t = min(seeks)
    max_t = max(seeks)
    frame_dur = 1.0 / (src_fps if (src_fps and src_fps > 0) else 30.0)
    margin = max(0.05, frame_dur * 2.0)
    lo = max(0.0, min_t - margin)
    hi = max_t + margin

    vf_parts = [f"select='between(t,{lo:.6f},{hi:.6f})'", "showinfo"]
    if tile_width is not None:
        vf_parts.append(f"scale={tile_width}:-2")
    vf = ",".join(vf_parts)

    pattern = dest_dir / f"dense_%05d.{img_format}"

    def _decode_window(seek_base: float) -> str:
        for stale in dest_dir.glob(f"dense_*.{img_format}"):
            try:
                stale.unlink(missing_ok=True)
            except OSError:
                pass
        args: list[str] = ["-y"]
        if seek_base > 0.0:
            # Keep playback-relative timestamps even when the container starts at a non-zero PTS.
            args.extend(["-ss", f"{seek_base:.6f}", "-copyts", "-start_at_zero"])
        # Limit input duration before select so decoding stops promptly after `hi`.
        args.extend(["-t", f"{max(0.1, hi + 0.5 - seek_base):.6f}", "-i", str(src_path)])
        args.extend(
            [
                "-an",
                "-vf",
                vf,
                "-fps_mode",
                "passthrough",
                "-start_number",
                "1",
            ]
        )
        if img_format == "jpg":
            args.extend(["-q:v", str(quality_level)])
        args.append(str(pattern))

        proc = run_ffmpeg(
            args,
            tools,
            command="frames",
            reason="dense single-pass frame extraction",
            timeout=300.0,
            check=False,
        )
        return proc.stderr or ""

    seek_base = lo - 1.0 if lo > 1.5 else 0.0
    diagnostics = _decode_window(seek_base)
    if (
        seek_base > 0.0
        and not _PTS_TIME_RE.search(diagnostics)
        and (src_path.suffix.lower() in {".ts", ".mts", ".m2ts"} or hi <= 60.0)
    ):
        # Transport-stream or sparse-keyframe seeks may overshoot `hi`; retry from the start.
        diagnostics = _decode_window(0.0)

    pts_list: list[float] = []
    for match in _PTS_TIME_RE.finditer(diagnostics):
        try:
            pts_list.append(float(match.group(1)))
        except ValueError:
            continue

    decoded: list[tuple[float, Path]] = []
    for seq_num, pts_val in enumerate(pts_list, start=1):
        img_file = dest_dir / f"dense_{seq_num:05d}.{img_format}"
        if img_file.is_file() and img_file.stat().st_size > 0:
            decoded.append((pts_val, img_file))

    if not decoded:
        return [(f, None) for f in frames]

    decoded.sort(key=lambda pair: pair[0])
    decoded_pts = [pair[0] for pair in decoded]
    max_tolerance = max(0.5, frame_dur * 3.0)

    matched: list[tuple[SelectedFrame, Path | None]] = []
    for frame in frames:
        target_t = frame.file_seek_sec
        pos = bisect.bisect_left(decoded_pts, target_t)
        candidates: list[tuple[float, Path]] = []
        if pos < len(decoded):
            candidates.append(decoded[pos])
        if pos > 0:
            candidates.append(decoded[pos - 1])
        best_pts, best_path = min(candidates, key=lambda pair: abs(pair[0] - target_t))
        if abs(best_pts - target_t) <= max_tolerance:
            matched.append((frame, best_path))
        else:
            matched.append((frame, None))
    return matched
