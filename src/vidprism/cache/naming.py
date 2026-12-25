"""Choose output names under lock, preserving unowned files and in-batch reservations."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

from . import index as cache_index
from . import keys
from .locking import artifact_index_lock


def _short_source_tag(canonical_id: str) -> str:
    return hashlib.sha256(canonical_id.encode("utf-8")).hexdigest()[:8]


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


def allocate_path_in_index(
    output_dir: Path,
    index: dict[str, Any],
    preferred_name: str,
    *,
    canonical_id: str,
    cache_key: str,
    reserved_names: set[str] | None = None,
) -> Path:
    owners = index["file_owners"]
    schema_version = keys.CACHE_SCHEMA_VERSION
    reserved = reserved_names if reserved_names is not None else set()

    def _name_available(name: str) -> bool:
        if name in reserved:
            return False
        owner = owners.get(name)
        candidate = output_dir / name
        if owner is None:
            return not candidate.exists()
        return _owner_allows_reuse(
            owner,
            canonical_id=canonical_id,
            cache_key=cache_key,
            schema_version=schema_version,
        )

    if _name_available(preferred_name):
        reserved.add(preferred_name)
        return output_dir / preferred_name

    stem = Path(preferred_name).stem
    suffix = Path(preferred_name).suffix
    src_tag = _short_source_tag(canonical_id)
    for tag in (src_tag, cache_key[:8], f"{src_tag}_{cache_key[:8]}", f"{src_tag}_{cache_key[:12]}"):
        alt_name = f"{stem}_{tag}{suffix}"
        if _name_available(alt_name):
            reserved.add(alt_name)
            return output_dir / alt_name

    counter = 1
    while True:
        alt_name = f"{stem}_{src_tag}_{cache_key[:12]}_{counter}{suffix}"
        if _name_available(alt_name):
            reserved.add(alt_name)
            return output_dir / alt_name
        counter += 1


def allocate_prefix_in_index(
    output_dir: Path,
    index: dict[str, Any],
    preferred_prefix: str,
    *,
    canonical_id: str,
    cache_key: str,
    ext: str,
    file_count: int = 0,
    reserved_names: set[str] | None = None,
) -> str:
    owners = index["file_owners"]
    schema_version = keys.CACHE_SCHEMA_VERSION
    ext_suffix = f".{ext.lstrip('.').lower()}"
    reserved = reserved_names if reserved_names is not None else set()

    def _prefix_free(prefix: str) -> bool:
        sheet_pat = re.compile(rf"^{re.escape(prefix)}_\d+{re.escape(ext_suffix)}$", re.IGNORECASE)
        for name in reserved:
            if sheet_pat.match(name):
                return False
        for fname, owner in owners.items():
            if sheet_pat.match(fname):
                if not _owner_allows_reuse(
                    owner,
                    canonical_id=canonical_id,
                    cache_key=cache_key,
                    schema_version=schema_version,
                ):
                    return False
        if output_dir.is_dir():
            for existing in output_dir.glob(f"{prefix}_*{ext_suffix}"):
                if sheet_pat.match(existing.name) and existing.name not in owners:
                    return False
        return True

    chosen: str | None = None
    if _prefix_free(preferred_prefix):
        chosen = preferred_prefix
    else:
        src_tag = _short_source_tag(canonical_id)
        for tag in (src_tag, cache_key[:8], f"{src_tag}_{cache_key[:8]}", f"{src_tag}_{cache_key[:12]}"):
            alt_prefix = f"{preferred_prefix}_{tag}"
            if _prefix_free(alt_prefix):
                chosen = alt_prefix
                break
        if chosen is None:
            counter = 1
            while True:
                alt_prefix = f"{preferred_prefix}_{src_tag}_{cache_key[:12]}_{counter}"
                if _prefix_free(alt_prefix):
                    chosen = alt_prefix
                    break
                counter += 1

    for idx in range(1, file_count + 1):
        reserved.add(f"{chosen}_{idx:02d}{ext_suffix}")
    return chosen


def allocate_artifact_path(
    output_dir: Path,
    preferred_name: str,
    *,
    canonical_id: str,
    cache_key: str,
) -> Path:
    """Allocate a collision-free output path while keeping single-video filenames clean."""
    with artifact_index_lock(output_dir):
        index = cache_index.load_index(output_dir)
        return allocate_path_in_index(
            output_dir,
            index,
            preferred_name,
            canonical_id=canonical_id,
            cache_key=cache_key,
        )


def allocate_artifact_prefix(
    output_dir: Path,
    preferred_prefix: str,
    *,
    canonical_id: str,
    cache_key: str,
    ext: str,
) -> str:
    """Allocate a collision-free multi-file prefix (e.g. contact sheets) in `output_dir`."""
    with artifact_index_lock(output_dir):
        index = cache_index.load_index(output_dir)
        return allocate_prefix_in_index(
            output_dir,
            index,
            preferred_prefix,
            canonical_id=canonical_id,
            cache_key=cache_key,
            ext=ext,
        )
