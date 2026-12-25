"""Typed data models and CLI argument parsers for Shelf 3 (`frames`)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ...errors import ErrorCode, ExitCode, VidprismError
from ...media_tools import MediaTools
from ...models import ClipRange, CookieConfig, TargetSpec

ImageFormat = Literal["jpg", "png"]
DensityMode = Literal["auto", "sparse", "dense"]

DEFAULT_SCENE_SETTLE_SEC = 0.85

_FRAME_RANGE_RE = re.compile(r"^\s*(\d+)\s*[:\-]\s*(\d+)\s*$")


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


@dataclass(frozen=True, slots=True)
class FrameContext:
    """Dependencies shared by a single invocation, including resolved directories."""

    target: TargetSpec
    cookies: CookieConfig
    tools: MediaTools
    cache_dir: Path
    output_dir: Path
    no_cache: bool
    verbose: bool


@dataclass(frozen=True, slots=True)
class SheetOptions:
    """Effective settings used for both sampling and cache identity."""

    cols: int
    rows: int
    max_sheets: int
    density: DensityMode
    interval_us: int | None
    scene_threshold: float
    scene_settle: float
    tile_width: int
    clip_range: ClipRange | None
    frame_range: FrameRange | None
    img_format: ImageFormat

    @property
    def interval_sec(self) -> float | None:
        return self.interval_us / 1_000_000.0 if self.interval_us is not None else None

    @property
    def capacity(self) -> int:
        return self.cols * self.rows * self.max_sheets
