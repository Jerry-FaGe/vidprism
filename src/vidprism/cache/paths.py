"""Cache roots, output directories and raw source discovery."""

from __future__ import annotations

import os
import re
from pathlib import Path

from platformdirs import user_cache_path

ENV_CACHE_DIR_VAR = "VIDPRISM_CACHE_DIR"
_INTERMEDIATE_SUFFIXES = (".part", ".ytdl", ".tmp", ".temp")
_YTDLP_FORMAT_FRAGMENT_RE = re.compile(r"\.f\d+(?:-[A-Za-z0-9]+)?\.[^.]+$", re.IGNORECASE)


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


def is_intermediate_download_file(name: str) -> bool:
    """Return True for partial downloads or yt-dlp split-track DASH fragments (e.g. `.f30064.mp4`)."""
    lower = name.lower()
    if lower.endswith(_INTERMEDIATE_SUFFIXES):
        return True
    return bool(_YTDLP_FORMAT_FRAGMENT_RE.search(name))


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
