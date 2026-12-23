"""Core typed models and serialization helpers for vidprism."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from .errors import DegradedItem

SourceKind = Literal["bilibili", "youtube", "generic", "local"]
CookieMode = Literal["none", "file", "env_file", "browser", "managed", "bilibili_cli"]
StatusKind = Literal["ok", "partial", "error"]


@dataclass(slots=True)
class SourceInfo:
    """Canonical identity of a video input."""

    input: str
    kind: SourceKind
    canonical_id: str
    url: str | None = None
    path: str | None = None
    bvid: str | None = None
    aid: int | None = None
    part: int = 1

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "input": self.input,
            "kind": self.kind,
            "canonical_id": self.canonical_id,
        }
        if self.url:
            out["url"] = self.url
        if self.path:
            out["path"] = self.path
        if self.bvid:
            out["bvid"] = self.bvid
        if self.aid is not None:
            out["aid"] = self.aid
        if self.part > 1:
            out["part"] = self.part
        return out


@dataclass(slots=True)
class TargetSpec:
    """Resolved video target returned by target.resolve_target."""

    source: SourceInfo
    local_path: Path | None = None
    warnings: list[str] = field(default_factory=list)


@dataclass(slots=True)
class CookieConfig:
    """Resolved cookie strategy following the safe opt-in priority chain."""

    mode: CookieMode = "none"
    file_path: Path | None = None
    browser: str | None = None

    @property
    def active(self) -> bool:
        return self.mode != "none"


@dataclass(slots=True)
class ClipRange:
    """Normalized time range in seconds (millisecond-quantized for deterministic caching)."""

    start_sec: float
    end_sec: float | None = None

    def __post_init__(self) -> None:
        self.start_sec = round(float(self.start_sec), 3)
        if self.end_sec is not None:
            self.end_sec = round(float(self.end_sec), 3)

    def duration(self, total_duration: float | None = None) -> float | None:
        end = self.end_sec if self.end_sec is not None else total_duration
        if end is None:
            return None
        return max(0.0, end - self.start_sec)

    def to_dict(self, format_hms_fn: Any) -> dict[str, Any]:
        start_hms = format_hms_fn(self.start_sec)
        end_hms = format_hms_fn(self.end_sec) if self.end_sec is not None else "end"
        payload: dict[str, Any] = {
            "start_sec": round(self.start_sec, 3),
            "label": f"{start_hms}-{end_hms}",
        }
        if self.end_sec is not None:
            payload["end_sec"] = round(self.end_sec, 3)
        return payload


@dataclass(slots=True)
class MediaProbe:
    """Normalized local media stream metadata."""

    size_bytes: int
    duration_sec: float | None = None
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    video_codec: str | None = None
    audio_codec: str | None = None
    audio_channels: int | None = None
    audio_bitrate_kbps: int | None = None
    total_bitrate_kbps: int | None = None
    has_video: bool = False
    has_audio: bool = False
    has_embedded_subtitles: bool = False
    subtitle_languages: list[str] = field(default_factory=list)
    probed: bool = True

    @property
    def size_mb(self) -> float:
        return round(self.size_bytes / (1024 * 1024), 2)

    @property
    def resolution(self) -> str | None:
        if self.width and self.height:
            return f"{self.width}x{self.height}"
        return None


def build_envelope(
    command: str,
    *,
    status: StatusKind = "ok",
    source: SourceInfo | None = None,
    payload: dict[str, Any] | None = None,
    warnings: list[str] | None = None,
    degraded: list[DegradedItem] | None = None,
) -> dict[str, Any]:
    """Assemble the unified top-level CLI output dictionary."""
    result: dict[str, Any] = {
        "status": status,
        "command": command,
    }
    if source is not None:
        result["source"] = source.to_dict()
    if payload:
        result.update(payload)
    result["warnings"] = list(warnings or [])
    result["degraded"] = [item.to_dict() for item in (degraded or [])]
    return result
