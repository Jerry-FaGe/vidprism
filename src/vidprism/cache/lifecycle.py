"""Video cache metadata, enumeration and cleanup."""

from __future__ import annotations

import json
import math
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..models import SourceInfo
from . import keys
from .paths import get_cache_root

META_FILENAME = "meta.json"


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


def touch_cache_meta(video_dir: Path, source: SourceInfo) -> None:
    """Record last-access metadata inside `<video_dir>/meta.json`."""
    video_dir.mkdir(parents=True, exist_ok=True)
    meta_path = video_dir / META_FILENAME
    payload: dict[str, Any] = {
        "cache_schema_version": keys.CACHE_SCHEMA_VERSION,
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
        try:
            size_bytes, latest_mtime = _dir_size_and_mtime(child)
        except FileNotFoundError:
            continue  # A concurrent clean already removed it.
        last_used = latest_mtime
        meta_file = child / META_FILENAME
        if meta_file.is_file():
            try:
                data = json.loads(meta_file.read_text(encoding="utf-8"))
                ts = data.get("last_used_at") if isinstance(data, dict) else None
                if (
                    isinstance(ts, (int, float))
                    and not isinstance(ts, bool)
                    and math.isfinite(ts)
                    and ts > 0
                ):
                    last_used = float(ts)
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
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

    failed_count = 0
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

        if not matched:
            remaining_count += 1
            remaining_bytes += entry.size_bytes
            continue

        detail: dict[str, Any] = {
            "canonical_id": entry.canonical_id,
            "size_mb": entry.size_mb,
            "age_days": entry.age_days(now),
            "action": "would_delete" if dry_run else "deleted",
        }
        if not dry_run:
            try:
                shutil.rmtree(entry.path)
            except OSError as exc:
                # A locked file can stop rmtree after it has already removed other files.
                try:
                    residual, _ = _dir_size_and_mtime(entry.path)
                except FileNotFoundError:
                    continue  # Another process already removed the directory.
                except OSError:
                    residual = entry.size_bytes  # Could not verify any freed space.
                detail.update(action="failed", error=str(exc))
                report_entries.append(detail)
                failed_count += 1
                remaining_count += 1
                remaining_bytes += residual
                freed_bytes += max(0, entry.size_bytes - residual)
                continue
        report_entries.append(detail)
        removed_count += 1
        freed_bytes += entry.size_bytes

    return {
        "cache_root": str(root),
        "dry_run": dry_run,
        "removed_count": removed_count,
        "failed_count": failed_count,
        "freed_mb": round(freed_bytes / (1024 * 1024), 2),
        "remaining_count": remaining_count,
        "remaining_mb": round(remaining_bytes / (1024 * 1024), 2),
        "entries": report_entries,
    }
