"""Batch single-frame requests while preserving request order, duplicates and warnings."""

from __future__ import annotations

import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from PIL import Image

from ...cache import ArtifactPublishItem, lookup_artifact_cache_batch, publish_artifact_batch
from ...errors import ErrorCode, ExitCode, VidprismError
from ...media_tools import probe_media
from ...models import build_envelope
from ...output import format_filename_ts_ms, format_hms, format_hms_ms
from . import source
from .extraction import extract_frames_by_index, extract_single_frame_file
from .models import FrameContext, ImageFormat

Mode = Literal["frames_index", "frames_at"]


@dataclass(frozen=True, slots=True)
class _StagedFrame:
    path: Path
    name: str
    time_sec: float
    index: int | None = None
    warnings: list[str] = field(default_factory=list)

    def payload_builder(self) -> Callable[[list[Path]], dict[str, Any]]:
        with Image.open(self.path) as image:
            width, height = image.size
        frame: dict[str, Any] = {}
        if self.index is not None:
            frame["frame_index"] = self.index
        frame.update(
            time_sec=round(self.time_sec, 6 if self.index is not None else 3),
            time_hms=format_hms_ms(self.time_sec) if self.index is not None else format_hms(self.time_sec),
            width=width,
            height=height,
            size_mb=round(self.path.stat().st_size / (1024 * 1024), 3),
        )

        def build(paths: list[Path]) -> dict[str, Any]:
            return {"frame": dict(frame, path=str(paths[0]))}

        return build


def _by_index(
    ctx: FrameContext,
    indices: list[int],
    tmp_dir: Path,
    ext: ImageFormat,
) -> dict[int, _StagedFrame]:
    ctx.tools.require_ffmpeg("frames", "Exact frame-index extraction (--frame)")
    path, _ = source.acquire_video(ctx)
    fps = probe_media(path, tools=ctx.tools).fps
    decoded = extract_frames_by_index(
        path,
        indices,
        tmp_dir,
        tools=ctx.tools,
        tile_width=None,
        img_format=ext,
        quality_level=2,
    )
    frames = {}
    for idx in indices:
        if idx not in decoded:
            raise VidprismError(
                f"Requested frame index {idx} exceeds video frame count.",
                code=ErrorCode.INVALID_ARGUMENT,
                component="frames",
                exit_code=ExitCode.USAGE,
            )
        image, pts = decoded[idx]
        if pts is None:
            pts = idx / fps if fps and fps > 0 else 0.0
        frames[idx] = _StagedFrame(image, f"frame_f{idx:06d}.{ext}", pts, index=idx)
    return frames


def _by_timestamp(
    ctx: FrameContext,
    timestamps_ms: list[int],
    tmp_dir: Path,
    ext: ImageFormat,
) -> dict[int, _StagedFrame]:
    ctx.tools.require_ffmpeg("frames", "High-resolution single-frame extraction (--at)")
    path, _ = source.acquire_video(ctx)
    duration = probe_media(path, tools=ctx.tools).duration_sec
    frames = {}
    for pos, ms in enumerate(timestamps_ms):
        requested = ms / 1000.0
        effective = requested
        warnings = []
        if duration is not None and requested >= duration:
            effective = max(0.0, duration - 0.15)
            warnings.append(
                f"Requested timestamp {format_hms(requested)} exceeded duration ({format_hms(duration)}); "
                f"clamped to {format_hms(effective)}."
            )
        image = tmp_dir / f"at_{pos:04d}.{ext}"
        if not extract_single_frame_file(
            path,
            effective,
            image,
            tools=ctx.tools,
            tile_width=None,
            img_format=ext,
            quality_level=2,
        ):
            raise VidprismError(
                f"Could not extract frame at {format_hms(effective)}.",
                code=ErrorCode.TRANSCODE_FAILED,
                component="frames",
                exit_code=ExitCode.RUNTIME_ERROR,
            )
        frames[ms] = _StagedFrame(
            image, f"frame_{format_filename_ts_ms(requested)}.{ext}", effective, warnings=warnings
        )
    return frames


def run_single_frames(
    ctx: FrameContext,
    mode: Mode,
    requests: list[int],
    ext: ImageFormat,
) -> dict[str, Any]:
    """Keys are integer frame numbers or integer milliseconds, according to mode."""
    video = ctx.target.source
    param = "frame_index" if mode == "frames_index" else "at_ms"
    params: dict[int, dict[str, Any]] = {key: {param: key, "img_format": ext} for key in requests}
    results: dict[int, tuple[dict[str, Any], list[str]]] = {}
    if not ctx.no_cache:
        hits = lookup_artifact_cache_batch(
            ctx.output_dir,
            [(video.canonical_id, mode, values) for values in params.values()],
        )
        for key, entry in zip(params, hits, strict=True):
            if entry is not None:
                frame = dict(entry["payload"]["frame"], path=str(ctx.output_dir / entry["files"][0]))
                results[key] = frame, list(entry.get("warnings") or [])

    missing = [key for key in params if key not in results]
    warnings = list(ctx.target.warnings)
    if missing:
        with tempfile.TemporaryDirectory(prefix="vidprism_frames_") as tmp:
            if mode == "frames_index":
                staged = _by_index(ctx, sorted(missing), Path(tmp), ext)
            else:
                staged = _by_timestamp(ctx, missing, Path(tmp), ext)
            items = [
                ArtifactPublishItem(
                    canonical_id=video.canonical_id,
                    command=mode,
                    params=params[key],
                    staged_files=[image.path],
                    preferred_names=[image.name],
                    payload_builder=image.payload_builder(),
                    warnings=image.warnings,
                    reuse_existing=not ctx.no_cache,
                )
                for key, image in staged.items()
            ]
            published, index_warnings = publish_artifact_batch(ctx.output_dir, items)
            warnings.extend(index_warnings)
            for key, pub in zip(staged, published, strict=True):
                results[key] = dict(pub.payload["frame"], path=str(pub.paths[0])), pub.warnings

    frames = [dict(results[key][0]) for key in requests]
    warnings.extend(dict.fromkeys(str(w) for key in requests for w in results[key][1]))
    return build_envelope(
        "frames",
        source=video,
        warnings=warnings,
        payload={"mode": "single_frame", "frames": frames, "cached": not missing},
    )
