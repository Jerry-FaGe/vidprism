"""Metadata, size-capped video and audio commands."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal, cast

import click

from ..cookies import resolve_cookies
from ..pipelines.info import run_info
from ..pipelines.listen import AudioFormat, run_listen
from ..pipelines.watch import (
    DEFAULT_MAX_DURATION_SEC,
    DEFAULT_MAX_FPS,
    DEFAULT_MAX_HEIGHT,
    DEFAULT_MAX_MB,
    run_watch,
)
from ..target import resolve_target
from .common import build_clip_range, common_target_options, run_structured


@click.command("info")
@click.argument("target", type=str)
@click.option(
    "--comments",
    "comments_limit",
    type=int,
    default=5,
    show_default=True,
    help="Max Bilibili hot comments (0 to disable).",
)
@click.option(
    "--danmaku/--no-danmaku",
    "include_danmaku",
    default=True,
    show_default=True,
    help="Include Bilibili danmaku density peaks and keywords.",
)
@click.option(
    "--subtitles/--no-subtitles",
    "include_subtitles",
    default=True,
    show_default=True,
    help="Check and cache soft/AI subtitles.",
)
@click.option(
    "--subtitle-lang", type=str, default=None, help="Preferred subtitle language (e.g. zh-Hans, en)."
)
@click.option(
    "--full-subtitles",
    is_flag=True,
    default=False,
    help="Inline entire subtitle transcript instead of truncating.",
)
@common_target_options
@run_structured("info")
def info_cmd(
    target: str,
    comments_limit: int,
    include_danmaku: bool,
    include_subtitles: bool,
    subtitle_lang: str | None,
    full_subtitles: bool,
    part: int | None,
    cookies_file: Path | None,
    cookies_from_browser: str | None,
    anonymous: bool,
    out_dir: Path | None,
    as_json: bool,
    as_yaml: bool,
    verbose: bool,
) -> dict[str, Any]:
    """Shelf 0: Fetch compact metadata, subtitles, Bilibili danmaku/comments, and budget hints."""
    del as_json, as_yaml
    cookie_cfg = resolve_cookies(cookies_file, cookies_from_browser, anonymous=anonymous)
    target_spec = resolve_target(target, part=part)
    return run_info(
        target_spec,
        cookies=cookie_cfg,
        out_dir=out_dir,
        comments_limit=comments_limit,
        include_danmaku=include_danmaku,
        include_subtitles=include_subtitles,
        subtitle_lang=subtitle_lang,
        full_subtitles=full_subtitles,
        verbose=verbose,
    )


@click.command("watch")
@click.argument("target", type=str)
@click.option(
    "--max-mb", type=float, default=DEFAULT_MAX_MB, show_default=True, help="Maximum MP4 output size in MB."
)
@click.option(
    "--max-height",
    type=int,
    default=DEFAULT_MAX_HEIGHT,
    show_default=True,
    help="Maximum video height in pixels.",
)
@click.option(
    "--max-fps",
    type=int,
    default=DEFAULT_MAX_FPS,
    show_default=True,
    help="Maximum frame rate when transcoding.",
)
@click.option("--start", type=str, default=None, help="Clip start time (seconds, MM:SS, or HH:MM:SS).")
@click.option("--end", type=str, default=None, help="Clip end time (seconds, MM:SS, or HH:MM:SS).")
@click.option(
    "--max-duration",
    type=float,
    default=DEFAULT_MAX_DURATION_SEC,
    show_default=True,
    help="Long-video safety guardrail in seconds.",
)
@click.option(
    "--allow-long", is_flag=True, default=False, help="Explicitly override the long-video duration guardrail."
)
@click.option("--no-cache", is_flag=True, default=False, help="Ignore cached MP4 and regenerate.")
@common_target_options
@run_structured("watch")
def watch_cmd(
    target: str,
    max_mb: float,
    max_height: int,
    max_fps: int,
    start: str | None,
    end: str | None,
    max_duration: float,
    allow_long: bool,
    no_cache: bool,
    part: int | None,
    cookies_file: Path | None,
    cookies_from_browser: str | None,
    anonymous: bool,
    out_dir: Path | None,
    as_json: bool,
    as_yaml: bool,
    verbose: bool,
) -> dict[str, Any]:
    """Shelf 1: Prepare a size-capped H.264/AAC MP4 for native video-capable hosts."""
    del as_json, as_yaml
    cookie_cfg = resolve_cookies(cookies_file, cookies_from_browser, anonymous=anonymous)
    target_spec = resolve_target(target, part=part)
    clip_range = build_clip_range(start, end)
    return run_watch(
        target_spec,
        cookies=cookie_cfg,
        out_dir=out_dir,
        max_mb=max_mb,
        max_height=max_height,
        max_fps=max_fps,
        clip_range=clip_range,
        max_duration_sec=max_duration,
        allow_long=allow_long,
        no_cache=no_cache,
        verbose=verbose,
    )


@click.command("listen")
@click.argument("target", type=str)
@click.option(
    "--bitrate",
    type=str,
    default="64k",
    show_default=True,
    help="Target audio bitrate for compressed formats (e.g. 32k, 48k, 64k, 96k).",
)
@click.option(
    "--format",
    "audio_format",
    type=click.Choice(["m4a", "mp3", "wav"], case_sensitive=False),
    default="m4a",
    show_default=True,
    help="Output audio container format (wav emits 16-bit PCM, ideal for ASR/signal tools).",
)
@click.option(
    "--sample-rate",
    type=int,
    default=None,
    help="Output sample rate in Hz (8000-48000; wav defaults to 16000).",
)
@click.option(
    "--mono/--stereo",
    default=True,
    show_default=True,
    help="Channel layout (mono default for compact speech).",
)
@click.option(
    "--max-mb",
    type=float,
    default=40.0,
    show_default=True,
    help="Soft size ceiling in MB (warns if exceeded).",
)
@click.option("--start", type=str, default=None, help="Clip start time (seconds, MM:SS, or HH:MM:SS).")
@click.option("--end", type=str, default=None, help="Clip end time (seconds, MM:SS, or HH:MM:SS).")
@click.option("--no-cache", is_flag=True, default=False, help="Ignore cached audio and regenerate.")
@common_target_options
@run_structured("listen")
def listen_cmd(
    target: str,
    bitrate: str,
    audio_format: str,
    sample_rate: int | None,
    mono: bool,
    max_mb: float,
    start: str | None,
    end: str | None,
    no_cache: bool,
    part: int | None,
    cookies_file: Path | None,
    cookies_from_browser: str | None,
    anonymous: bool,
    out_dir: Path | None,
    as_json: bool,
    as_yaml: bool,
    verbose: bool,
) -> dict[str, Any]:
    """Shelf 2: Export a lightweight audio track for audio-capable hosts or speech/podcast review."""
    del as_json, as_yaml
    cookie_cfg = resolve_cookies(cookies_file, cookies_from_browser, anonymous=anonymous)
    target_spec = resolve_target(target, part=part)
    clip_range = build_clip_range(start, end)
    fmt_choice = cast(AudioFormat, cast(Literal["m4a", "mp3", "wav"], audio_format.lower()))
    return run_listen(
        target_spec,
        cookies=cookie_cfg,
        out_dir=out_dir,
        bitrate=bitrate,
        audio_format=fmt_choice,
        sample_rate=sample_rate,
        mono=mono,
        max_mb=max_mb,
        clip_range=clip_range,
        no_cache=no_cache,
        verbose=verbose,
    )
