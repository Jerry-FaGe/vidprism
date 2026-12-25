"""Lock-scoped batch lookups and publication for all pipelines."""

from __future__ import annotations

import copy
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..errors import ErrorCode, VidprismError
from . import index as cache_index
from . import keys
from .files import file_batch
from .locking import artifact_index_lock
from .naming import allocate_path_in_index, allocate_prefix_in_index


@dataclass(slots=True)
class ArtifactPublishItem:
    """One logical artifact entry (1 or more staged files) to publish under the directory lock."""

    canonical_id: str
    command: str
    params: dict[str, Any]
    staged_files: list[Path]
    preferred_names: list[str] | None = None
    preferred_prefix: str | None = None
    prefix_ext: str | None = None
    payload_builder: Callable[[list[Path]], dict[str, Any]] | None = None
    payload: dict[str, Any] | None = None
    warnings: list[str] = field(default_factory=list)
    reuse_existing: bool = True


@dataclass(slots=True)
class PublishedArtifact:
    """Resolved result after lock-protected publishing or concurrent-hit reuse."""

    paths: list[Path]
    payload: dict[str, Any]
    warnings: list[str]
    reused_existing: bool = False


def lookup_artifact_cache(
    output_dir: Path,
    *,
    canonical_id: str,
    command: str,
    params: dict[str, Any],
) -> dict[str, Any] | None:
    """Return verified cached artifact record matching current schema, source, command, and params."""
    return lookup_artifact_cache_batch(output_dir, [(canonical_id, command, params)])[0]


def lookup_artifact_cache_batch(
    output_dir: Path,
    requests: list[tuple[str, str, dict[str, Any]]],
) -> list[dict[str, Any] | None]:
    """Batch-lookup verified artifact entries with at most one lock & index read."""
    if not requests:
        return []
    index_path = output_dir / cache_index.ARTIFACT_INDEX_FILENAME
    if not index_path.is_file():
        return [None] * len(requests)

    schema_version = keys.CACHE_SCHEMA_VERSION
    with artifact_index_lock(output_dir):
        index = cache_index.load_index(output_dir)
        results: list[dict[str, Any] | None] = []
        for canonical_id, command, params in requests:
            key = keys.build_artifact_cache_key(canonical_id, command, params, schema_version=schema_version)
            results.append(
                cache_index.verify_entry(
                    output_dir,
                    index,
                    key=key,
                    canonical_id=canonical_id,
                    command=command,
                    schema_version=schema_version,
                )
            )
        return results


def publish_artifact_batch(
    output_dir: Path,
    items: list[ArtifactPublishItem],
) -> tuple[list[PublishedArtifact], list[str]]:
    """Publish under one lock and undo file changes if the batch raises before index commit."""
    if not items:
        return [], []

    output_dir.mkdir(parents=True, exist_ok=True)
    schema_version = keys.CACHE_SCHEMA_VERSION
    results: list[PublishedArtifact] = []
    index_warnings: list[str] = []

    with artifact_index_lock(output_dir), file_batch() as publish:
        index = cache_index.load_index(output_dir)
        replaces_owned = False
        reserved_names: set[str] = set()
        dirty = False

        for item in items:
            key = keys.build_artifact_cache_key(
                item.canonical_id,
                item.command,
                item.params,
                schema_version=schema_version,
            )
            if item.reuse_existing:
                existing = cache_index.verify_entry(
                    output_dir,
                    index,
                    key=key,
                    canonical_id=item.canonical_id,
                    command=item.command,
                    schema_version=schema_version,
                )
                if existing is not None:
                    existing_paths = [output_dir / fname for fname in existing["files"]]
                    existing_resolved = {p.resolve() for p in existing_paths}
                    for staged in item.staged_files:
                        try:
                            if staged.resolve() not in existing_resolved:
                                staged.unlink(missing_ok=True)
                        except OSError:
                            pass
                    results.append(
                        PublishedArtifact(
                            paths=existing_paths,
                            payload=copy.deepcopy(existing.get("payload") or {}),
                            warnings=[str(w) for w in (existing.get("warnings") or [])],
                            reused_existing=True,
                        )
                    )
                    continue

            final_paths: list[Path] = []
            if item.preferred_prefix is not None:
                ext = (
                    item.prefix_ext or (item.staged_files[0].suffix if item.staged_files else "bin")
                ).lstrip(".")
                chosen_prefix = allocate_prefix_in_index(
                    output_dir,
                    index,
                    item.preferred_prefix,
                    canonical_id=item.canonical_id,
                    cache_key=key,
                    ext=ext,
                    file_count=len(item.staged_files),
                    reserved_names=reserved_names,
                )
                for idx in range(1, len(item.staged_files) + 1):
                    final_paths.append(output_dir / f"{chosen_prefix}_{idx:02d}.{ext}")
            else:
                pref_names = item.preferred_names or [p.name for p in item.staged_files]
                if len(pref_names) != len(item.staged_files):
                    raise ValueError("preferred_names length must match staged_files length")
                for pref_name in pref_names:
                    final_paths.append(
                        allocate_path_in_index(
                            output_dir,
                            index,
                            pref_name,
                            canonical_id=item.canonical_id,
                            cache_key=key,
                            reserved_names=reserved_names,
                        )
                    )

            file_sizes: dict[str, int] = {}
            for staged, final_path in zip(item.staged_files, final_paths, strict=True):
                if final_path.name in index["file_owners"]:
                    replaces_owned = True
                file_sizes[final_path.name] = publish(staged, final_path)

            rel_names = [p.name for p in final_paths]
            old_entry = index["entries"].get(key)
            if isinstance(old_entry, dict):
                old_files = old_entry.get("files") or []
                for old_fname in old_files:
                    if isinstance(old_fname, str) and old_fname not in file_sizes:
                        old_owner = index["file_owners"].get(old_fname)
                        if isinstance(old_owner, dict) and old_owner.get("cache_key") == key:
                            index["file_owners"].pop(old_fname, None)

            payload_obj = (
                item.payload_builder(final_paths)
                if item.payload_builder is not None
                else copy.deepcopy(item.payload or {})
            )
            index["entries"][key] = {
                "schema_version": schema_version,
                "canonical_id": item.canonical_id,
                "command": item.command,
                "params": copy.deepcopy(item.params),
                "files": rel_names,
                "file_sizes": file_sizes,
                "payload": copy.deepcopy(payload_obj),
                "warnings": list(item.warnings),
                "updated_at": time.time(),
            }
            for fname in rel_names:
                index["file_owners"][fname] = {
                    "canonical_id": item.canonical_id,
                    "cache_key": key,
                    "schema_version": schema_version,
                }
            dirty = True
            results.append(
                PublishedArtifact(
                    paths=final_paths,
                    payload=payload_obj,
                    warnings=list(item.warnings),
                    reused_existing=False,
                )
            )

        if dirty:
            save_warn = cache_index.save_index(output_dir, index)
            if save_warn:
                # New, unindexed files remain usable. Replacing an indexed file without
                # committing its metadata could serve new bytes with stale payloads.
                if replaces_owned:
                    raise VidprismError(save_warn, code=ErrorCode.CACHE_PUBLISH_FAILED, component="cache")
                index_warnings.append(save_warn)

    return results, index_warnings


def store_artifact_cache(
    output_dir: Path,
    *,
    canonical_id: str,
    command: str,
    params: dict[str, Any],
    files: list[Path],
    payload: dict[str, Any],
    warnings: list[str] | None = None,
) -> str | None:
    """Persist an artifact cache contract record and file ownership mapping atomically."""
    schema_version = keys.CACHE_SCHEMA_VERSION
    key = keys.build_artifact_cache_key(canonical_id, command, params, schema_version=schema_version)
    with artifact_index_lock(output_dir):
        index = cache_index.load_index(output_dir)
        rel_names = [f.name for f in files]
        file_sizes: dict[str, int] = {}
        for f in files:
            try:
                file_sizes[f.name] = f.stat().st_size
            except OSError:
                file_sizes[f.name] = 0
        index["entries"][key] = {
            "schema_version": schema_version,
            "canonical_id": canonical_id,
            "command": command,
            "params": copy.deepcopy(params),
            "files": rel_names,
            "file_sizes": file_sizes,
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
        return cache_index.save_index(output_dir, index)
