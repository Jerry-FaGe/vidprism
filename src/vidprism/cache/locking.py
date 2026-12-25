"""Reentrant directory locking for threads and cooperating processes."""

from __future__ import annotations

import os
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

ARTIFACT_LOCK_FILENAME = ".vidprism_cache.lock"
_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.RLock] = {}
_LOCK_STATE = threading.local()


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
