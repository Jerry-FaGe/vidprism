"""User-level cache management using platformdirs (never pollutes the working directory)."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from platformdirs import user_cache_path

from .models import ClipRange, SourceInfo

ENV_CACHE_DIR_VAR = "VIDPRISM_CACHE_DIR"
META_FILENAME = "meta.json"
ARTIFACT_INDEX_FILENAME = ".vidprism_cache.json"
ARTIFACT_LOCK_FILENAME = ".vidprism_cache.lock"
CACHE_SCHEMA_VERSION = 2
_INDEX_VERSION = 2
_INTERMEDIATE_SUFFIXES = (".part", ".ytdl", ".tmp", ".temp")
_YTDLP_FORMAT_FRAGMENT_RE = re.compile(r"\.f\d+(?:-[A-Za-z0-9]+)?\.[^.]+$", re.IGNORECASE)

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.RLock] = {}
_LOCK_STATE = threading.local()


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


def _normalize_lock_key(output_dir: Path) -> str:
    try:
        resolved = str(output_dir.resolve())
    except OSError:
        resolved = str(output_dir)
    return resolved.lower() if sys.platform == "win32" else resolved


def _get_thread_lock(lock_key: str) -> threading.RLock:
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(lock_key)
        if lock is None:
            lock = threading.RLock()
            _THREAD_LOCKS[lock_key] = lock
        return lock


def _acquire_os_file_lock(lock_path: Path, *, timeout: float = 30.0) -> int:
    """Acquire a non-blocking cross-process exclusive file lock with bounded backoff."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
    deadline = time.monotonic() + max(0.1, timeout)
    sleep_s = 0.005

    try:
        if sys.platform == "win32":
            import msvcrt

            if os.fstat(fd).st_size == 0:
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(fd, b"\0")
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    return fd
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out waiting for cache lock: {lock_path}") from None
                    time.sleep(sleep_s)
                    sleep_s = min(0.05, sleep_s * 1.5)
        else:
            import fcntl

            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return fd
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out waiting for cache lock: {lock_path}") from None
                    time.sleep(sleep_s)
                    sleep_s = min(0.05, sleep_s * 1.5)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _release_os_file_lock(fd: int) -> None:
    try:
        if sys.platform == "win32":
            import msvcrt

            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        else:
            import fcntl

            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


@contextmanager
def artifact_index_lock(output_dir: Path, *, timeout: float = 30.0) -> Iterator[None]:
    """Re-entrant thread + cross-process lock guarding `.vidprism_cache.json` and artifact publishing."""
    lock_key = _normalize_lock_key(output_dir)
    tlock = _get_thread_lock(lock_key)
    depths_raw: dict[str, int] | None = getattr(_LOCK_STATE, "depths", None)
    if depths_raw is None:
        depths_raw = {}
        _LOCK_STATE.depths = depths_raw
    depths = depths_raw

    with tlock:
        current_depth = depths.get(lock_key, 0)
        if current_depth > 0:
            depths[lock_key] = current_depth + 1
            try:
                yield
            finally:
                depths[lock_key] = current_depth
            return

        fd = _acquire_os_file_lock(output_dir / ARTIFACT_LOCK_FILENAME, timeout=timeout)
        depths[lock_key] = 1
        try:
            yield
        finally:
            depths.pop(lock_key, None)
            _release_os_file_lock(fd)


def _replace_with_retry(src: Path, dst: Path, *, attempts: int = 10, delay: float = 0.015) -> None:
    for attempt in range(attempts):
        try:
            src.replace(dst)
            return
        except PermissionError:
            if attempt + 1 >= attempts:
                raise
            time.sleep(delay)


def _publish_staged_file(staged: Path, target: Path) -> int:
    """Atomically publish `staged` into `target` (safe across drives/volumes)."""
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        same_file = staged.resolve() == target.resolve()
    except OSError:
        same_file = False
    if same_file:
        return target.stat().st_size

    try:
        _replace_with_retry(staged, target)
    except OSError:
        tmp_in_dir = target.parent / (
            f".vidprism_stage.{os.getpid()}.{threading.get_ident()}.{time.time_ns()}{target.suffix}"
        )
        try:
            shutil.copy2(staged, tmp_in_dir)
            _replace_with_retry(tmp_in_dir, target)
        except Exception:
            try:
                tmp_in_dir.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        try:
            staged.unlink(missing_ok=True)
        except OSError:
            pass
    return target.stat().st_size


def _empty_artifact_index() -> dict[str, Any]:
    return {"index_version": _INDEX_VERSION, "entries": {}, "file_owners": {}}


def _load_artifact_index(output_dir: Path) -> dict[str, Any]:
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


def _save_artifact_index(output_dir: Path, index: dict[str, Any]) -> str | None:
    output_dir.mkdir(parents=True, exist_ok=True)
    index_path = output_dir / ARTIFACT_INDEX_FILENAME
    tmp_path = output_dir / f".vidprism_cache.tmp.{os.getpid()}.{threading.get_ident()}.{time.time_ns()}"
    try:
        tmp_path.write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")
        _replace_with_retry(tmp_path, index_path)
        return None
    except OSError as exc:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        return f"Failed to persist cache index ({index_path.name}): {exc}"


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


def _allocate_path_in_index(
    output_dir: Path,
    index: dict[str, Any],
    preferred_name: str,
    *,
    canonical_id: str,
    cache_key: str,
    reserved_names: set[str] | None = None,
) -> Path:
    owners = index["file_owners"]
    schema_version = CACHE_SCHEMA_VERSION
    reserved = reserved_names if reserved_names is not None else set()

    def _name_available(name: str) -> bool:
        if name in reserved:
            return False
        owner = owners.get(name)
        candidate = output_dir / name
        if owner is None:
            return (not candidate.exists()) or (output_dir.name == canonical_id)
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


def _allocate_prefix_in_index(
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
    schema_version = CACHE_SCHEMA_VERSION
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
        if output_dir.name != canonical_id and output_dir.is_dir():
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


def _verify_entry_in_index(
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


@dataclass(slots=True)
class ArtifactPublishItem:
    """One logical artifact entry (1 or more staged files) to publish atomically under lock."""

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
    """Resolved result after atomic lock-protected publishing or concurrent-hit reuse."""

    paths: list[Path]
    payload: dict[str, Any]
    warnings: list[str]
    reused_existing: bool = False


def lookup_artifact_cache_batch(
    output_dir: Path,
    requests: list[tuple[str, str, dict[str, Any]]],
) -> list[dict[str, Any] | None]:
    """Batch-lookup verified artifact entries with at most one lock & index read."""
    if not requests:
        return []
    index_path = output_dir / ARTIFACT_INDEX_FILENAME
    if not index_path.is_file():
        return [None] * len(requests)

    schema_version = CACHE_SCHEMA_VERSION
    with artifact_index_lock(output_dir):
        index = _load_artifact_index(output_dir)
        results: list[dict[str, Any] | None] = []
        for canonical_id, command, params in requests:
            key = build_artifact_cache_key(canonical_id, command, params, schema_version=schema_version)
            results.append(
                _verify_entry_in_index(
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
    """Atomically allocate paths, move staged files into place, and commit `.vidprism_cache.json` once."""
    if not items:
        return [], []

    output_dir.mkdir(parents=True, exist_ok=True)
    schema_version = CACHE_SCHEMA_VERSION
    results: list[PublishedArtifact] = []
    index_warnings: list[str] = []

    with artifact_index_lock(output_dir):
        index = _load_artifact_index(output_dir)
        reserved_names: set[str] = set()
        dirty = False

        for item in items:
            key = build_artifact_cache_key(
                item.canonical_id,
                item.command,
                item.params,
                schema_version=schema_version,
            )
            if item.reuse_existing:
                existing = _verify_entry_in_index(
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
                ext = (item.prefix_ext or (item.staged_files[0].suffix if item.staged_files else "bin")).lstrip(".")
                chosen_prefix = _allocate_prefix_in_index(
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
                        _allocate_path_in_index(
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
                file_sizes[final_path.name] = _publish_staged_file(staged, final_path)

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
            save_warn = _save_artifact_index(output_dir, index)
            if save_warn:
                index_warnings.append(save_warn)

    return results, index_warnings


def allocate_artifact_path(
    output_dir: Path,
    preferred_name: str,
    *,
    canonical_id: str,
    cache_key: str,
) -> Path:
    """Allocate a collision-free output path while keeping single-video filenames clean."""
    with artifact_index_lock(output_dir):
        index = _load_artifact_index(output_dir)
        return _allocate_path_in_index(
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
        index = _load_artifact_index(output_dir)
        return _allocate_prefix_in_index(
            output_dir,
            index,
            preferred_prefix,
            canonical_id=canonical_id,
            cache_key=cache_key,
            ext=ext,
        )


def lookup_artifact_cache(
    output_dir: Path,
    *,
    canonical_id: str,
    command: str,
    params: dict[str, Any],
) -> dict[str, Any] | None:
    """Return verified cached artifact record matching current schema, source, command, and params."""
    return lookup_artifact_cache_batch(output_dir, [(canonical_id, command, params)])[0]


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
    schema_version = CACHE_SCHEMA_VERSION
    key = build_artifact_cache_key(canonical_id, command, params, schema_version=schema_version)
    with artifact_index_lock(output_dir):
        index = _load_artifact_index(output_dir)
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
        return _save_artifact_index(output_dir, index)
