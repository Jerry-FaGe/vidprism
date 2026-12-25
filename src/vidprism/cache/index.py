"""Read, verify and persist the artifact index while the caller holds its directory lock."""

from __future__ import annotations

import copy
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from .files import replace_with_retry

ARTIFACT_INDEX_FILENAME = ".vidprism_cache.json"
_INDEX_VERSION = 1


def _empty_artifact_index() -> dict[str, Any]:
    return {"index_version": _INDEX_VERSION, "entries": {}, "file_owners": {}}


def load_index(output_dir: Path) -> dict[str, Any]:
    index_path = output_dir / ARTIFACT_INDEX_FILENAME
    if not index_path.is_file():
        return _empty_artifact_index()
    for attempt in range(5):
        try:
            data = json.loads(index_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return _empty_artifact_index()
            entries = data.get("entries")
            owners = data.get("file_owners")
            return {
                "index_version": _INDEX_VERSION,
                "entries": entries if isinstance(entries, dict) else {},
                "file_owners": owners if isinstance(owners, dict) else {},
            }
        except PermissionError:
            if attempt + 1 < 5:
                time.sleep(0.01)
                continue
            return _empty_artifact_index()
        except (OSError, json.JSONDecodeError):
            return _empty_artifact_index()
    return _empty_artifact_index()


def save_index(output_dir: Path, index: dict[str, Any]) -> str | None:
    output_dir.mkdir(parents=True, exist_ok=True)
    index_path = output_dir / ARTIFACT_INDEX_FILENAME
    tmp_path = output_dir / f".vidprism_cache.tmp.{os.getpid()}.{threading.get_ident()}.{time.time_ns()}"
    try:
        tmp_path.write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")
        replace_with_retry(tmp_path, index_path)
        return None
    except OSError as exc:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        return f"Failed to persist cache index ({index_path.name}): {exc}"


def verify_entry(
    output_dir: Path,
    index: dict[str, Any],
    *,
    key: str,
    canonical_id: str,
    command: str,
    schema_version: int,
) -> dict[str, Any] | None:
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
    file_sizes = entry.get("file_sizes")
    if not isinstance(file_sizes, dict):
        return None

    owners = index["file_owners"]
    for fname in files:
        if not isinstance(fname, str):
            return None
        owner = owners.get(fname)
        if not isinstance(owner, dict):
            return None
        if (
            owner.get("canonical_id") != canonical_id
            or owner.get("cache_key") != key
            or owner.get("schema_version") != schema_version
        ):
            return None
        expected_size = file_sizes.get(fname)
        if not isinstance(expected_size, int) or expected_size <= 0:
            return None
        fpath = output_dir / fname
        try:
            st = fpath.stat()
        except OSError:
            return None
        if not fpath.is_file() or st.st_size != expected_size:
            return None
    return copy.deepcopy(entry)
