"""User-level cache management using platformdirs (never pollutes the working directory)."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from platformdirs import user_cache_path

from .models import ClipRange, SourceInfo

ENV_CACHE_DIR_VAR = "VIDPRISM_CACHE_DIR"
META_FILENAME = "meta.json"
ARTIFACT_INDEX_FILENAME = ".vidprism_cache.json"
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


def _short_source_tag(canonical_id: str) -> str:
    return hashlib.sha256(canonical_id.encode("utf-8")).hexdigest()[:8]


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


def _load_artifact_index(output_dir: Path) -> dict[str, Any]:
    index_path = output_dir / ARTIFACT_INDEX_FILENAME
    if not index_path.is_file():
        return {"index_version": 1, "entries": {}, "file_owners": {}}
    try:
        data = json.loads(index_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"index_version": 1, "entries": {}, "file_owners": {}}
        entries = data.get("entries")
        owners = data.get("file_owners")
        return {
            "index_version": 1,
            "entries": entries if isinstance(entries, dict) else {},
            "file_owners": owners if isinstance(owners, dict) else {},
        }
    except (OSError, json.JSONDecodeError):
        return {"index_version": 1, "entries": {}, "file_owners": {}}


def _save_artifact_index(output_dir: Path, index: dict[str, Any]) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    index_path = output_dir / ARTIFACT_INDEX_FILENAME
    tmp_path = output_dir / f".vidprism_cache.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        tmp_path.write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_path.replace(index_path)
    except OSError:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def _owner_allows_reuse(
    owner: Any,
    *,
    canonical_id: str,
    cache_key: str,
    schema_version: int,
) -> bool:
    """Allow overwriting a preferred filename only for the same source (same key or stale schema)."""
    if not isinstance(owner, dict):
        return False
    if owner.get("canonical_id") != canonical_id:
        return False
    if owner.get("cache_key") == cache_key:
        return True
    return owner.get("schema_version") != schema_version


def allocate_artifact_path(
    output_dir: Path,
    preferred_name: str,
    *,
    canonical_id: str,
    cache_key: str,
) -> Path:
    """Allocate a collision-free output path while keeping single-video filenames clean.

    When multiple sources share one `--out` directory (or distinct parameter sets collide on the
    same readable name), appends a short source/key suffix so prior artifacts are never overwritten.
    """
    index = _load_artifact_index(output_dir)
    owners = index["file_owners"]
    schema_version = CACHE_SCHEMA_VERSION

    candidate = output_dir / preferred_name
    owner = owners.get(preferred_name)
    if owner is None:
        if not candidate.exists() or output_dir.name == canonical_id:
            return candidate
    elif _owner_allows_reuse(
        owner,
        canonical_id=canonical_id,
        cache_key=cache_key,
        schema_version=schema_version,
    ):
        return candidate

    stem = Path(preferred_name).stem
    suffix = Path(preferred_name).suffix
    src_tag = _short_source_tag(canonical_id)
    for tag in (src_tag, cache_key[:8], f"{src_tag}_{cache_key[:8]}"):
        alt_name = f"{stem}_{tag}{suffix}"
        alt_owner = owners.get(alt_name)
        alt_path = output_dir / alt_name
        if alt_owner is None and not alt_path.exists():
            return alt_path
        if alt_owner is not None and _owner_allows_reuse(
            alt_owner,
            canonical_id=canonical_id,
            cache_key=cache_key,
            schema_version=schema_version,
        ):
            return alt_path
    return output_dir / f"{stem}_{src_tag}_{cache_key[:12]}{suffix}"


def allocate_artifact_prefix(
    output_dir: Path,
    preferred_prefix: str,
    *,
    canonical_id: str,
    cache_key: str,
    ext: str,
) -> str:
    """Allocate a collision-free multi-file prefix (e.g. contact sheets) in `output_dir`."""
    index = _load_artifact_index(output_dir)
    owners = index["file_owners"]
    schema_version = CACHE_SCHEMA_VERSION
    ext_suffix = f".{ext.lstrip('.').lower()}"

    def _prefix_free(prefix: str) -> bool:
        sheet_pat = re.compile(rf"^{re.escape(prefix)}_\d+{re.escape(ext_suffix)}$", re.IGNORECASE)
        for fname, owner in owners.items():
            if sheet_pat.match(fname):
                if not _owner_allows_reuse(
                    owner,
                    canonical_id=canonical_id,
                    cache_key=cache_key,
                    schema_version=schema_version,
                ):
                    return False
        if output_dir.name != canonical_id and output_dir.is_dir():
            for existing in output_dir.glob(f"{prefix}_*{ext_suffix}"):
                if sheet_pat.match(existing.name) and existing.name not in owners:
                    return False
        return True

    if _prefix_free(preferred_prefix):
        return preferred_prefix

    src_tag = _short_source_tag(canonical_id)
    for tag in (src_tag, cache_key[:8], f"{src_tag}_{cache_key[:8]}"):
        alt_prefix = f"{preferred_prefix}_{tag}"
        if _prefix_free(alt_prefix):
            return alt_prefix
    return f"{preferred_prefix}_{src_tag}_{cache_key[:12]}"


def lookup_artifact_cache(
    output_dir: Path,
    *,
    canonical_id: str,
    command: str,
    params: dict[str, Any],
) -> dict[str, Any] | None:
    """Return verified cached artifact record matching current schema, source, command, and params."""
    schema_version = CACHE_SCHEMA_VERSION
    key = build_artifact_cache_key(canonical_id, command, params, schema_version=schema_version)
    index = _load_artifact_index(output_dir)
    entry = index["entries"].get(key)
    if not isinstance(entry, dict):
        return None
    if (
        entry.get("schema_version") != schema_version
        or entry.get("canonical_id") != canonical_id
        or entry.get("command") != command
    ):
        return None
    files = entry.get("files")
    if not isinstance(files, list) or not files:
        return None
    for fname in files:
        if not isinstance(fname, str):
            return None
        fpath = output_dir / fname
        if not fpath.is_file() or fpath.stat().st_size <= 0:
            return None
    return copy.deepcopy(entry)


def store_artifact_cache(
    output_dir: Path,
    *,
    canonical_id: str,
    command: str,
    params: dict[str, Any],
    files: list[Path],
    payload: dict[str, Any],
    warnings: list[str] | None = None,
) -> None:
    """Persist an artifact cache contract record and file ownership mapping atomically."""
    schema_version = CACHE_SCHEMA_VERSION
    key = build_artifact_cache_key(canonical_id, command, params, schema_version=schema_version)
    index = _load_artifact_index(output_dir)
    rel_names = [f.name for f in files]
    index["entries"][key] = {
        "schema_version": schema_version,
        "canonical_id": canonical_id,
        "command": command,
        "params": copy.deepcopy(params),
        "files": rel_names,
        "payload": copy.deepcopy(payload),
        "warnings": list(warnings or []),
        "updated_at": time.time(),
    }
    for fname in rel_names:
        index["file_owners"][fname] = {
            "canonical_id": canonical_id,
            "cache_key": key,
            "schema_version": schema_version,
        }
    _save_artifact_index(output_dir, index)
