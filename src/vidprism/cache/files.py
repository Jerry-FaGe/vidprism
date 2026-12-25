"""File replacement and cross-volume publication primitives."""

from __future__ import annotations

import os
import shutil
import threading
import time
from pathlib import Path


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
