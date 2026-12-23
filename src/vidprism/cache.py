"""User-level cache management using platformdirs (never pollutes the working directory)."""

from __future__ import annotations

import json
import os
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from platformdirs import user_cache_path

from .models import ClipRange, SourceInfo

ENV_CACHE_DIR_VAR = "VIDPRISM_CACHE_DIR"
META_FILENAME = "meta.json"
CACHE_SCHEMA_VERSION = 1
_INTERMEDIATE_SUFFIXES = (".part", ".ytdl", ".tmp", ".temp")
_YTDLP_FORMAT_FRAGMENT_RE = re.compile(r"\.f\d+(?:-[A-Za-z0-9]+)?\.[^.]+$", re.IGNORECASE)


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


def is_intermediate_download_file(name: str) -> bool:
    """Return True for partial downloads or yt-dlp split-track DASH fragments (e.g. `.f30064.mp4`)."""
    lower = name.lower()
    if lower.endswith(_INTERMEDIATE_SUFFIXES):
        return True
    return bool(_YTDLP_FORMAT_FRAGMENT_RE.search(name))


@dataclass(slots=True)
class CacheEntry:
    canonical_id: str
    path: Path
    size_bytes: int
    last_used_ts: float

    @property
    def size_mb(self) -> float:
        return round(self.size_bytes / (1024 * 1024), 2)

    def age_days(self, now: float | None = None) -> float:
        ref = time.time() if now is None else now
        return round(max(0.0, ref - self.last_used_ts) / 86400.0, 2)


def get_cache_root() -> Path:
    """Return the root cache directory (`VIDPRISM_CACHE_DIR` override or OS standard cache)."""
    override = (os.environ.get(ENV_CACHE_DIR_VAR) or "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return user_cache_path("vidprism", appauthor=False)


def get_video_cache_dir(canonical_id: str, *, create: bool = True) -> Path:
    """Return `<cache_root>/<canonical_id>/`, creating it when requested."""
    video_dir = get_cache_root() / canonical_id
    if create:
        video_dir.mkdir(parents=True, exist_ok=True)
    return video_dir


def resolve_output_dir(canonical_id: str, out_dir: str | Path | None = None) -> Path:
    """Return output directory for generated artifacts (`--out` or video cache dir)."""
    if out_dir is not None:
        target = Path(out_dir).expanduser().resolve()
        target.mkdir(parents=True, exist_ok=True)
        return target
    return get_video_cache_dir(canonical_id, create=True)


def touch_cache_meta(video_dir: Path, source: SourceInfo) -> None:
    """Record last-access metadata inside `<video_dir>/meta.json`."""
    video_dir.mkdir(parents=True, exist_ok=True)
    meta_path = video_dir / META_FILENAME
    payload: dict[str, Any] = {
        "cache_schema_version": CACHE_SCHEMA_VERSION,
        "canonical_id": source.canonical_id,
        "last_used_at": time.time(),
        "source": source.to_dict(),
    }
    try:
        meta_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def _dir_size_and_mtime(path: Path) -> tuple[int, float]:
    total = 0
    latest_mtime = path.stat().st_mtime
    for child in path.rglob("*"):
        try:
            st = child.stat()
        except OSError:
            continue
        if child.is_file():
            total += st.st_size
        if st.st_mtime > latest_mtime:
            latest_mtime = st.st_mtime
    return total, latest_mtime


def list_cache_entries(cache_root: Path | None = None) -> list[CacheEntry]:
    """Enumerate cached video directories and their sizes/ages."""
    root = get_cache_root() if cache_root is None else cache_root
    if not root.exists():
        return []

    entries: list[CacheEntry] = []
    for child in sorted(root.iterdir()):
        if not child.is_dir():
            continue
        size_bytes, latest_mtime = _dir_size_and_mtime(child)
        last_used = latest_mtime
        meta_file = child / META_FILENAME
        if meta_file.is_file():
            try:
                data = json.loads(meta_file.read_text(encoding="utf-8"))
                ts = data.get("last_used_at")
                if isinstance(ts, (int, float)) and ts > 0:
                    last_used = float(ts)
            except (OSError, json.JSONDecodeError):
                pass
        entries.append(
            CacheEntry(
                canonical_id=child.name,
                path=child,
                size_bytes=size_bytes,
                last_used_ts=last_used,
            )
        )
    return entries


def clean_cache(
    *,
    cache_root: Path | None = None,
    target_id: str | None = None,
    older_than_days: float | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Inspect or remove cache entries, returning a structured report."""
    root = get_cache_root() if cache_root is None else cache_root
    now = time.time()
    entries = list_cache_entries(root)

    removed_count = 0
    freed_bytes = 0
    remaining_count = 0
    remaining_bytes = 0
    report_entries: list[dict[str, Any]] = []

    for entry in entries:
        matched = True
        if target_id is not None and entry.canonical_id != target_id:
            matched = False
        if matched and older_than_days is not None:
            age = (now - entry.last_used_ts) / 86400.0
            if age < older_than_days:
                matched = False

        if matched:
            action = "would_delete" if dry_run else "deleted"
            if not dry_run:
                shutil.rmtree(entry.path, ignore_errors=True)
            removed_count += 1
            freed_bytes += entry.size_bytes
            report_entries.append(
                {
                    "canonical_id": entry.canonical_id,
                    "size_mb": entry.size_mb,
                    "age_days": entry.age_days(now),
                    "action": action,
                }
            )
        else:
            remaining_count += 1
            remaining_bytes += entry.size_bytes

    if dry_run:
        # In dry-run, nothing was actually deleted yet; remaining reflects post-delete projection.
        pass

    return {
        "cache_root": str(root),
        "dry_run": dry_run,
        "removed_count": removed_count,
        "freed_mb": round(freed_bytes / (1024 * 1024), 2),
        "remaining_count": remaining_count,
        "remaining_mb": round(remaining_bytes / (1024 * 1024), 2),
        "entries": report_entries,
    }


def find_cached_source(video_dir: Path, kind: str = "video") -> Path | None:
    """Locate a completed, non-fragment raw source file in `<video_dir>/source/`."""
    source_dir = video_dir / "source"
    if not source_dir.is_dir():
        return None
    prefix = f"{kind}_"
    candidates = [
        p
        for p in sorted(source_dir.iterdir(), key=lambda item: item.stat().st_mtime, reverse=True)
        if p.is_file()
        and p.name.startswith(prefix)
        and not is_intermediate_download_file(p.name)
        and p.stat().st_size > 0
    ]
    return candidates[0] if candidates else None
