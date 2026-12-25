"""Canonical parameter keys shared by all artifact producers."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from ..models import ClipRange

CACHE_SCHEMA_VERSION = 1


def _format_sec_tag(seconds: float) -> str:
    """Format seconds as a collision-free, dot-free token (e.g. `84s`, `83p5s`, `83p05s`)."""
    total_ms = max(0, round(seconds * 1000))
    whole_s, ms = divmod(total_ms, 1000)
    if ms == 0:
        return f"{whole_s}s"
    frac = f"{ms:03d}".rstrip("0")
    return f"{whole_s}p{frac}s"


def clip_cache_tag(clip_range: ClipRange | None) -> str:
    """Build a canonical millisecond-accurate range tag shared across all pipelines."""
    if clip_range is None:
        return "full"
    start_tag = _format_sec_tag(clip_range.start_sec)
    end_tag = _format_sec_tag(clip_range.end_sec) if clip_range.end_sec is not None else "end"
    return f"{start_tag}-{end_tag}"


def build_artifact_cache_key(
    canonical_id: str,
    command: str,
    params: dict[str, Any],
    *,
    schema_version: int | None = None,
) -> str:
    """Build a deterministic cache contract key binding schema version, source, command, and params."""
    ver = CACHE_SCHEMA_VERSION if schema_version is None else schema_version
    raw = json.dumps(
        {
            "schema_version": ver,
            "canonical_id": canonical_id,
            "command": command,
            "params": params,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
