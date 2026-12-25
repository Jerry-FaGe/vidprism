"""Acquire a local, cached, or remotely clipped video on a cache miss."""

from __future__ import annotations

from pathlib import Path

from ...cache import (
    clip_cache_tag,
    find_cached_source,
)
from ...media_tools import MediaTools
from ...models import ClipRange, CookieConfig, TargetSpec
from ...providers.ytdlp import download_remote_media
from .models import (
    FrameContext,
)


def _acquire_video_for_frames(
    target: TargetSpec,
    *,
    cache_dir: Path,
    cookies: CookieConfig,
    tools: MediaTools,
    clip_range: ClipRange | None,
    no_cache: bool,
    verbose: bool,
) -> tuple[Path, bool]:
    if target.source.kind == "local" and target.local_path is not None:
        return target.local_path, False

    assert target.source.url is not None
    if not no_cache:
        cached_raw = find_cached_source(cache_dir, "video") or find_cached_source(cache_dir, "vonly")
        if cached_raw is not None:
            return cached_raw, False

    source_dir = cache_dir / "source"
    c_tag = clip_cache_tag(clip_range)
    dl_prefix = f"fclip_{c_tag}" if clip_range is not None else "vonly_h720"
    fmt_sel = "bestvideo[height<=720][vcodec^=avc1]/bestvideo[height<=720]/best[height<=720]/best"
    return download_remote_media(
        target.source.url,
        source_dir,
        prefix=dl_prefix,
        format_selector=fmt_sel,
        cookies=cookies,
        tools=tools,
        merge_output_format="mp4",
        clip_range=clip_range,
        part=target.source.part,
        verbose=verbose,
    )


def acquire_video(context: FrameContext, clip_range: ClipRange | None = None) -> tuple[Path, bool]:
    return _acquire_video_for_frames(
        context.target,
        cache_dir=context.cache_dir,
        cookies=context.cookies,
        tools=context.tools,
        clip_range=clip_range,
        no_cache=context.no_cache,
        verbose=context.verbose,
    )
