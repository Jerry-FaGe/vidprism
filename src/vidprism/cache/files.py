"""File replacement and cross-volume publication primitives."""

from __future__ import annotations

import os
import shutil
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from uuid import uuid4

from ..errors import ErrorCode, VidprismError


def replace_with_retry(src: Path, dst: Path, *, attempts: int = 10, delay: float = 0.015) -> None:
    for attempt in range(attempts):
        try:
            src.replace(dst)
            return
        except PermissionError:
            if attempt + 1 >= attempts:
                raise
            time.sleep(delay)


def publish_staged_file(staged: Path, target: Path) -> int:
    """Atomically publish `staged` into `target` (safe across drives/volumes)."""
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        same_file = staged.resolve() == target.resolve()
    except OSError:
        same_file = False
    if same_file:
        return target.stat().st_size

    try:
        replace_with_retry(staged, target)
    except OSError:
        tmp_in_dir = target.parent / (
            f".vidprism_stage.{os.getpid()}.{threading.get_ident()}.{time.time_ns()}{target.suffix}"
        )
        try:
            shutil.copy2(staged, tmp_in_dir)
            replace_with_retry(tmp_in_dir, target)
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


def _backup(target: Path) -> Path | None:
    try:
        target.lstat()
    except FileNotFoundError:
        return None
    backup = target.with_name(f".vidprism_backup.{uuid4().hex}")
    try:
        # Publishing replaces the directory entry, so the old inode need not be copied.
        os.link(target, backup)
    except OSError:
        try:
            shutil.copy2(target, backup)
        except BaseException:
            with suppress(OSError):
                backup.unlink(missing_ok=True)
            raise
    return backup


@contextmanager
def file_batch() -> Iterator[Callable[[Path, Path], int]]:
    """Undo changes on exceptions while the caller still holds the output directory lock."""
    changes: list[tuple[Path, Path | None]] = []

    def publish(staged: Path, target: Path) -> int:
        # Fail fast before creating any backup when the staged file is missing.
        staged.stat()
        backup = _backup(target)
        try:
            size = publish_staged_file(staged, target)
        except BaseException:
            if backup is not None:
                with suppress(OSError):
                    backup.unlink(missing_ok=True)
            raise
        changes.append((target, backup))
        return size

    try:
        yield publish
    except BaseException as exc:
        failures: list[str] = []
        for target, backup in reversed(changes):
            try:
                if backup is None:
                    target.unlink(missing_ok=True)
                elif target.exists() and backup.samefile(target):
                    # The replacement itself failed; the original is still in place.
                    backup.unlink()
                else:
                    replace_with_retry(backup, target)
            except OSError as error:
                location = f" (backup: {backup})" if backup is not None else ""
                failures.append(f"{target}{location}: {error}")
        if failures:
            raise VidprismError(
                f"Publication failed ({exc}). Could not roll back: " + "; ".join(failures),
                code=ErrorCode.CACHE_PUBLISH_FAILED,
                component="cache",
            ) from exc
        raise
    else:
        for _, backup in changes:
            if backup is not None:
                with suppress(OSError):
                    backup.unlink()
