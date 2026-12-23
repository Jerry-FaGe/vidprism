"""Structured YAML/JSON output serialization and timecode/grid parsing helpers."""

from __future__ import annotations

import json
import re
import sys
from typing import Any, Literal

import yaml

from .errors import ErrorCode, ExitCode, VidprismError

OutputFormat = Literal["yaml", "json"]

_GRID_RE = re.compile(r"^\s*(\d+)\s*[xX×]\s*(\d+)\s*$")
_MAX_GRID_AXIS = 10


class _NoAliasSafeDumper(yaml.SafeDumper):
    def ignore_aliases(self, data: Any) -> bool:
        return True


def format_payload(data: dict[str, Any], fmt: OutputFormat = "yaml") -> str:
    """Serialize structured response payload to compact YAML or JSON."""
    if fmt == "json":
        return json.dumps(data, ensure_ascii=False, indent=2)
    return yaml.dump(
        data,
        Dumper=_NoAliasSafeDumper,
        allow_unicode=True,
        sort_keys=False,
        width=120,
        default_flow_style=False,
    ).rstrip()


def ensure_utf8_stdio() -> None:
    """Force UTF-8 on stdout/stderr so Windows cp936/gbk pipes never emit mojibake."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def emit_payload(data: dict[str, Any], fmt: OutputFormat = "yaml") -> None:
    """Write formatted payload strictly to stdout as UTF-8."""
    rendered = format_payload(data, fmt=fmt) + "\n"
    enc = (getattr(sys.stdout, "encoding", None) or "").lower().replace("_", "-")
    if enc not in {"utf-8", "utf8"} and hasattr(sys.stdout, "buffer"):
        sys.stdout.buffer.write(rendered.encode("utf-8", errors="replace"))
        sys.stdout.buffer.flush()
        return
    try:
        sys.stdout.write(rendered)
        sys.stdout.flush()
    except UnicodeEncodeError:
        sys.stdout.buffer.write(rendered.encode("utf-8", errors="replace"))
        sys.stdout.buffer.flush()


def parse_timecode(value: str | int | float) -> float:
    """Parse seconds (`90`, `90.5`), `MM:SS`, or `HH:MM:SS(.ms)` into float seconds."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = float(value)
        if seconds < 0:
            raise VidprismError(
                f"Time value must be non-negative: {value}",
                code=ErrorCode.INVALID_ARGUMENT,
                component="cli",
                exit_code=ExitCode.USAGE,
            )
        return seconds

    raw = str(value).strip()
    if not raw:
        raise VidprismError(
            "Empty timecode value.",
            code=ErrorCode.INVALID_ARGUMENT,
            component="cli",
            exit_code=ExitCode.USAGE,
        )

    parts = raw.split(":")
    if len(parts) > 3:
        raise VidprismError(
            f"Invalid timecode '{raw}'. Expected seconds, MM:SS, or HH:MM:SS.",
            code=ErrorCode.INVALID_ARGUMENT,
            component="cli",
            exit_code=ExitCode.USAGE,
        )
    try:
        nums = [float(p) for p in parts]
    except ValueError as exc:
        raise VidprismError(
            f"Invalid timecode '{raw}'. Expected numeric seconds, MM:SS, or HH:MM:SS.",
            code=ErrorCode.INVALID_ARGUMENT,
            component="cli",
            exit_code=ExitCode.USAGE,
        ) from exc

    if any(n < 0 for n in nums):
        raise VidprismError(
            f"Timecode components must be non-negative: '{raw}'.",
            code=ErrorCode.INVALID_ARGUMENT,
            component="cli",
            exit_code=ExitCode.USAGE,
        )

    if len(nums) == 1:
        return nums[0]
    if len(nums) == 2:
        minutes, secs = nums
        return minutes * 60.0 + secs
    hours, minutes, secs = nums
    return hours * 3600.0 + minutes * 60.0 + secs


def format_hms(seconds: float | None) -> str:
    """Format seconds into `MM:SS` (or `HH:MM:SS` when >= 1 hour)."""
    if seconds is None:
        return "00:00"
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def format_hms_ms(seconds: float | None) -> str:
    """Format seconds with millisecond precision into `MM:SS.mmm` (or `HH:MM:SS.mmm`)."""
    if seconds is None:
        return "00:00.000"
    total_ms = max(0, round(seconds * 1000))
    whole_seconds, ms = divmod(total_ms, 1000)
    hours, rem = divmod(whole_seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}.{ms:03d}"
    return f"{minutes:02d}:{secs:02d}.{ms:03d}"


def format_filename_ts(seconds: float) -> str:
    """Format seconds into a filesystem-safe timestamp `HH-MM-SS`."""
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}-{minutes:02d}-{secs:02d}"


def format_filename_ts_ms(seconds: float) -> str:
    """Format seconds into a collision-free millisecond timestamp `HH-MM-SS_mmm`.

    Quantizes to integer milliseconds first so fractional timestamps (e.g. 83.5 vs 84.5,
    83.85, or 59.9999) never mis-round the whole-second prefix separately from milliseconds.
    """
    total_ms = max(0, round(seconds * 1000))
    whole_seconds, ms = divmod(total_ms, 1000)
    hours, rem = divmod(whole_seconds, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}-{minutes:02d}-{secs:02d}_{ms:03d}"


def parse_grid(value: str) -> tuple[int, int]:
    """Parse flexible `COLS×ROWS` grid spec (1..10 per axis, accepts x/X/×)."""
    match = _GRID_RE.match(value or "")
    if not match:
        raise VidprismError(
            f"Invalid grid specification '{value}'. Use COLS×ROWS such as 3x3, 4x3, 5x4, or 6x4.",
            code=ErrorCode.INVALID_ARGUMENT,
            component="frames",
            exit_code=ExitCode.USAGE,
        )
    cols = int(match.group(1))
    rows = int(match.group(2))
    if not (1 <= cols <= _MAX_GRID_AXIS and 1 <= rows <= _MAX_GRID_AXIS):
        raise VidprismError(
            f"Grid '{cols}x{rows}' out of supported bounds (each axis must be between 1 and {_MAX_GRID_AXIS}).",
            code=ErrorCode.INVALID_ARGUMENT,
            component="frames",
            exit_code=ExitCode.USAGE,
        )
    return cols, rows
