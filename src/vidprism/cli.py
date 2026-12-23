"""CLI entry point and Click commands for vidprism."""

from __future__ import annotations

import functools
import sys
import time
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, TypeVar, cast

import click

from . import __version__
from .auth import (
    SyncPolicy,
    finalize_bilibili_login,
    get_auth_status_report,
    import_cookies_from_file,
    logout_managed_auth,
    poll_bilibili_qr_once,
    start_bilibili_qr_login,
    sync_managed_to_bili_cli,
)
from .cache import clean_cache, get_cache_root
from .cookies import load_domain_cookies, resolve_cookies
from .errors import DegradedItem, ErrorCode, ExitCode, VidprismError
from .models import ClipRange, SourceInfo, build_envelope
from .output import OutputFormat, emit_payload, ensure_utf8_stdio, parse_timecode
from .pipelines.frames import (
    DEFAULT_SCENE_SETTLE_SEC,
    DensityMode,
    ImageFormat,
    parse_frame_index,
    parse_frame_range,
    run_frames,
)
from .pipelines.info import run_info
from .pipelines.listen import AudioFormat, run_listen
from .pipelines.watch import (
    DEFAULT_MAX_DURATION_SEC,
    DEFAULT_MAX_FPS,
    DEFAULT_MAX_HEIGHT,
    DEFAULT_MAX_MB,
    run_watch,
)
from .target import resolve_target

F = TypeVar("F", bound=Callable[..., Any])


def _resolve_output_format(as_json: bool) -> OutputFormat:
    return "json" if as_json else "yaml"


def _build_clip_range(start: str | None, end: str | None) -> ClipRange | None:
    if start is None and end is None:
        return None
    start_sec = parse_timecode(start) if start is not None else 0.0
    end_sec = parse_timecode(end) if end is not None else None
    return ClipRange(start_sec=start_sec, end_sec=end_sec)


def _common_output_options(func: F) -> F:
    func = click.option(
        "--json",
        "as_json",
        is_flag=True,
        default=False,
        help="Emit structured output as JSON (default is compact YAML).",
    )(func)
    func = click.option(
        "--yaml",
        "as_yaml",
        is_flag=True,
        default=False,
        help="Emit structured output as compact YAML (default).",
    )(func)
    func = click.option(
        "-v",
        "--verbose",
        is_flag=True,
        default=False,
        help="Write diagnostic logs to stderr (stdout remains strictly structured).",
    )(func)
    return func


def _common_target_options(func: F) -> F:
    func = _common_output_options(func)
    func = click.option(
        "-p",
        "--part",
        type=int,
        default=None,
        help="Part number for multi-P videos (1-indexed, e.g. Bilibili ?p=2).",
    )(func)
    func = click.option(
        "--cookies",
        "cookies_file",
        type=click.Path(dir_okay=False, path_type=Path),
        default=None,
        help="Path to Netscape cookies.txt (priority 1; overrides VIDPRISM_COOKIES).",
    )(func)
    func = click.option(
        "--cookies-from-browser",
        type=str,
        default=None,
        help="Explicitly read cookies from browser (e.g. chrome, edge, firefox). Never enabled by default.",
    )(func)
    func = click.option(
        "--anonymous",
        is_flag=True,
        default=False,
        help="Force anonymous mode, ignoring saved vidprism or bilibili-cli credentials.",
    )(func)
    func = click.option(
        "--out",
        "out_dir",
        type=click.Path(file_okay=False, path_type=Path),
        default=None,
        help="Override output directory for generated files (defaults to OS user cache).",
    )(func)
    return func


def _run_structured(command_name: str) -> Callable[[F], F]:
    """Catch VidprismError and unexpected failures and emit clean structured output on stdout."""

    def decorator(func: F) -> F:
        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> None:
            fmt = _resolve_output_format(bool(kwargs.get("as_json", False)))
            verbose = bool(kwargs.get("verbose", False))
            try:
                result = func(*args, **kwargs)
                emit_payload(result, fmt=fmt)
                sys.exit(int(ExitCode.OK))
            except VidprismError as exc:
                source_obj = exc.extra.get("source")
                source = source_obj if isinstance(source_obj, SourceInfo) else None
                payload = {
                    k: v for k, v in exc.extra.items() if k not in {"source", "command"}
                }
                envelope = build_envelope(
                    command_name,
                    status="error",
                    source=source,
                    payload=payload or None,
                    warnings=exc.warnings,
                    degraded=[exc.to_degraded()],
                )
                emit_payload(envelope, fmt=fmt)
                sys.exit(int(exc.exit_code))
            except SystemExit:
                raise
            except Exception as exc:
                if verbose:
                    traceback.print_exc(file=sys.stderr)
                envelope = build_envelope(
                    command_name,
                    status="error",
                    degraded=[
                        DegradedItem(
                            component=command_name,
                            code=ErrorCode.INTERNAL_ERROR,
                            message=f"Unexpected error: {exc}",
                            fallback="Re-run with --verbose to inspect diagnostics on stderr.",
                        )
                    ],
                )
                emit_payload(envelope, fmt=fmt)
                sys.exit(int(ExitCode.RUNTIME_ERROR))

        return wrapper  # type: ignore[return-value]

    return decorator


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(__version__, prog_name="vidprism")
def cli() -> None:
    """vidprism — Multimodal video prism CLI for AI agents.

    Inspect lightweight metadata first (`info`), then pick the channel that fits your host:
    `watch` (size-capped MP4), `listen` (lightweight audio), or `frames` (contact sheets & zoom).
    """


@cli.command("info")
@click.argument("target", type=str)
@click.option("--comments", "comments_limit", type=int, default=5, show_default=True, help="Max Bilibili hot comments (0 to disable).")
@click.option("--danmaku/--no-danmaku", "include_danmaku", default=True, show_default=True, help="Include Bilibili danmaku density peaks and keywords.")
@click.option("--subtitles/--no-subtitles", "include_subtitles", default=True, show_default=True, help="Check and cache soft/AI subtitles.")
@click.option("--subtitle-lang", type=str, default=None, help="Preferred subtitle language (e.g. zh-Hans, en).")
@click.option("--full-subtitles", is_flag=True, default=False, help="Inline entire subtitle transcript instead of truncating.")
@_common_target_options
@_run_structured("info")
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


@cli.command("watch")
@click.argument("target", type=str)
@click.option("--max-mb", type=float, default=DEFAULT_MAX_MB, show_default=True, help="Maximum MP4 output size in MB.")
@click.option("--max-height", type=int, default=DEFAULT_MAX_HEIGHT, show_default=True, help="Maximum video height in pixels.")
@click.option("--max-fps", type=int, default=DEFAULT_MAX_FPS, show_default=True, help="Maximum frame rate when transcoding.")
@click.option("--start", type=str, default=None, help="Clip start time (seconds, MM:SS, or HH:MM:SS).")
@click.option("--end", type=str, default=None, help="Clip end time (seconds, MM:SS, or HH:MM:SS).")
@click.option("--max-duration", type=float, default=DEFAULT_MAX_DURATION_SEC, show_default=True, help="Long-video safety guardrail in seconds.")
@click.option("--allow-long", is_flag=True, default=False, help="Explicitly override the long-video duration guardrail.")
@click.option("--no-cache", is_flag=True, default=False, help="Ignore cached MP4 and regenerate.")
@_common_target_options
@_run_structured("watch")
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
    clip_range = _build_clip_range(start, end)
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


@cli.command("listen")
@click.argument("target", type=str)
@click.option("--bitrate", type=str, default="64k", show_default=True, help="Target audio bitrate for compressed formats (e.g. 32k, 48k, 64k, 96k).")
@click.option("--format", "audio_format", type=click.Choice(["m4a", "mp3", "wav"], case_sensitive=False), default="m4a", show_default=True, help="Output audio container format (wav emits 16-bit PCM, ideal for ASR/signal tools).")
@click.option("--sample-rate", type=int, default=None, help="Output sample rate in Hz (8000-48000; wav defaults to 16000).")
@click.option("--mono/--stereo", default=True, show_default=True, help="Channel layout (mono default for compact speech).")
@click.option("--max-mb", type=float, default=40.0, show_default=True, help="Soft size ceiling in MB (warns if exceeded).")
@click.option("--start", type=str, default=None, help="Clip start time (seconds, MM:SS, or HH:MM:SS).")
@click.option("--end", type=str, default=None, help="Clip end time (seconds, MM:SS, or HH:MM:SS).")
@click.option("--no-cache", is_flag=True, default=False, help="Ignore cached audio and regenerate.")
@_common_target_options
@_run_structured("listen")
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
    clip_range = _build_clip_range(start, end)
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


@cli.command("frames")
@click.argument("target", type=str)
@click.option("--grid", type=str, default="3x3", show_default=True, help="Flexible contact sheet matrix COLS×ROWS (e.g. 2x2, 3x3, 4x3, 5x4, 6x4; 1..10 per axis).")
@click.option("--max-sheets", type=int, default=4, show_default=True, help="Maximum number of contact sheets to generate.")
@click.option("--density", type=click.Choice(["auto", "sparse", "dense"], case_sensitive=False), default="auto", show_default=True, help="Scene-hybrid sampling density preset (dense ~3s/frame for MVs/fast edits, sparse ~28s/frame).")
@click.option("--interval", "interval_sec", type=float, default=None, help="Fixed sampling interval in seconds (0.001-3600, e.g. 1, 0.016667); skips scene detection.")
@click.option("--fps", type=float, default=None, help="Fixed sampling rate in frames/sec (0.001-240, e.g. 1, 60); alias for --interval (1 / fps).")
@click.option("--scene-threshold", type=float, default=0.30, show_default=True, help="Scene-change detection threshold (0.05-0.95).")
@click.option("--scene-settle", type=float, default=DEFAULT_SCENE_SETTLE_SEC, show_default=True, help="Forward offset (seconds) after detected scene cuts so fade/crossfade transitions settle cleanly.")
@click.option("--tile-width", type=int, default=None, help="Per-tile pixel width (auto-balanced by grid width if omitted).")
@click.option("--start", type=str, default=None, help="Restrict contact sheet sampling to start time.")
@click.option("--end", type=str, default=None, help="Restrict contact sheet sampling to end time.")
@click.option("--at", "at_raw", type=str, multiple=True, help="Extract native-resolution single frame(s) at timestamp(s) (repeatable or comma-separated, e.g. --at 01:24,02:36).")
@click.option("--frame", "frame_raw", type=str, multiple=True, help="Extract native-resolution single frame(s) by 0-indexed frame number (repeatable or comma-separated, e.g. --frame 385,386,387).")
@click.option("--frame-range", "frame_range_raw", type=str, default=None, help="Generate contact sheet(s) for an inclusive 0-indexed frame range START:END (e.g. --frame-range 383:390).")
@click.option("--format", "img_format", type=click.Choice(["jpg", "png"], case_sensitive=False), default="jpg", show_default=True, help="Output image format.")
@click.option("--no-cache", is_flag=True, default=False, help="Ignore cached sheets/frames and regenerate.")
@_common_target_options
@_run_structured("frames")
def frames_cmd(
    target: str,
    grid: str,
    max_sheets: int,
    density: str,
    interval_sec: float | None,
    fps: float | None,
    scene_threshold: float,
    scene_settle: float,
    tile_width: int | None,
    start: str | None,
    end: str | None,
    at_raw: tuple[str, ...],
    frame_raw: tuple[str, ...],
    frame_range_raw: str | None,
    img_format: str,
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
    """Shelf 3: Generate timestamped/frame-indexed contact sheets or high-res single frames."""
    del as_json, as_yaml
    cookie_cfg = resolve_cookies(cookies_file, cookies_from_browser, anonymous=anonymous)
    target_spec = resolve_target(target, part=part)
    clip_range = _build_clip_range(start, end)
    at_timestamps: list[float] = []
    for raw_item in at_raw:
        for piece in raw_item.split(","):
            piece = piece.strip()
            if piece:
                at_timestamps.append(parse_timecode(piece))
    frame_indices: list[int] = []
    for raw_item in frame_raw:
        for piece in raw_item.split(","):
            piece = piece.strip()
            if piece:
                frame_indices.append(parse_frame_index(piece))
    frame_range = parse_frame_range(frame_range_raw) if frame_range_raw is not None else None
    fmt_choice = cast(ImageFormat, cast(Literal["jpg", "png"], img_format.lower()))
    density_choice = cast(DensityMode, cast(Literal["auto", "sparse", "dense"], density.lower()))
    return run_frames(
        target_spec,
        cookies=cookie_cfg,
        out_dir=out_dir,
        grid=grid,
        max_sheets=max_sheets,
        density=density_choice,
        interval_sec=interval_sec,
        fps=fps,
        scene_threshold=scene_threshold,
        scene_settle=scene_settle,
        tile_width=tile_width,
        clip_range=clip_range,
        at_timestamps=at_timestamps or None,
        frame_indices=frame_indices or None,
        frame_range=frame_range,
        img_format=fmt_choice,
        no_cache=no_cache,
        verbose=verbose,
    )


@cli.group("auth")
def auth_group() -> None:
    """Manage optional Bilibili login and credential interop with bilibili-cli."""


def _resolve_sync_policy(sync_bili: bool | None) -> SyncPolicy:
    if sync_bili is True:
        return "always"
    if sync_bili is False:
        return "never"
    return "auto"


@auth_group.command("status")
@click.option("--cookies", "cookies_file", type=click.Path(dir_okay=False, path_type=Path), default=None, help="Inspect a specific Netscape cookies.txt file.")
@click.option("--cookies-from-browser", type=str, default=None, help="Inspect cookies from a specific browser.")
@click.option("--anonymous", is_flag=True, default=False, help="Check status with anonymous mode forced.")
@_common_output_options
@_run_structured("auth")
def auth_status_cmd(
    cookies_file: Path | None,
    cookies_from_browser: str | None,
    anonymous: bool,
    as_json: bool,
    as_yaml: bool,
    verbose: bool,
) -> dict[str, Any]:
    """Check current authentication source, account validity, and bilibili-cli sync status."""
    del as_json, as_yaml, verbose
    cookie_cfg = resolve_cookies(cookies_file, cookies_from_browser, anonymous=anonymous)
    cookies_dict, cookie_deg = load_domain_cookies(cookie_cfg, "bilibili.com")
    report = get_auth_status_report(cookie_cfg, cookies_dict)
    degraded = [cookie_deg] if cookie_deg is not None else []
    return build_envelope(
        "auth",
        status="partial" if degraded else "ok",
        payload={"action": "status", **report},
        degraded=degraded,
    )


@auth_group.command("login")
@click.option("--no-wait", is_flag=True, default=False, help="Generate QR PNG + qrcode_key and exit immediately (ideal for AI agent chats).")
@click.option("--poll", "poll_key", type=str, default=None, help="Poll an existing qrcode_key returned by `vidprism auth login --no-wait`.")
@click.option("--timeout", type=int, default=180, show_default=True, help="Maximum seconds to wait for QR scan in interactive mode.")
@click.option("--sync-bili/--no-sync-bili", "sync_bili", default=None, help="Sync login to ~/.bilibili-cli/credential.json (default: auto when bilibili-cli is installed without credentials).")
@_common_output_options
@_run_structured("auth")
def auth_login_cmd(
    no_wait: bool,
    poll_key: str | None,
    timeout: int,
    sync_bili: bool | None,
    as_json: bool,
    as_yaml: bool,
    verbose: bool,
) -> dict[str, Any]:
    """Sign in to Bilibili via official Web QR code (optional; unlocks subtitles, full comments, and higher quality)."""
    del as_json, as_yaml, verbose
    if no_wait and poll_key:
        raise VidprismError(
            "Cannot combine --no-wait and --poll.",
            code=ErrorCode.INVALID_ARGUMENT,
            component="auth",
            exit_code=ExitCode.USAGE,
        )
    sync_policy = _resolve_sync_policy(sync_bili)

    # Non-blocking step 2: poll an existing QR key once.
    if poll_key:
        poll_res = poll_bilibili_qr_once(poll_key.strip())
        state = poll_res["state"]
        if state == "success":
            finalized = finalize_bilibili_login(
                poll_res["cookies"],
                ac_time_value=poll_res.get("ac_time_value", ""),
                sync_policy=sync_policy,
                qr_key=poll_key.strip(),
            )
            return build_envelope("auth", status="ok", payload={"action": "login", **finalized})
        if state == "expired":
            raise VidprismError(
                poll_res["message"],
                code=ErrorCode.AUTH_REQUIRED,
                component="auth",
                exit_code=ExitCode.RUNTIME_ERROR,
                fallback="Run `vidprism auth login --no-wait` to generate a fresh QR code.",
            )
        return build_envelope(
            "auth",
            status="partial",
            payload={
                "action": "login",
                "authenticated": False,
                "state": state,
                "qrcode_key": poll_key.strip(),
                "message": poll_res["message"],
                "next_command": f"vidprism auth login --poll {poll_key.strip()}",
            },
        )

    # Generate QR session.
    started = start_bilibili_qr_login()

    # Non-blocking step 1: return PNG path & qrcode_key immediately for Agent UI display.
    if no_wait:
        return build_envelope(
            "auth",
            status="ok",
            payload={
                "action": "login",
                "authenticated": False,
                "state": "pending",
                "qrcode_key": started["qrcode_key"],
                "qr_image_path": started["qr_image_path"],
                "qr_url": started["qr_url"],
                "expires_in": started["expires_in"],
                "next_command": f"vidprism auth login --poll {started['qrcode_key']}",
                "instruction": "Scan the QR code with the Bilibili mobile app, confirm login, then run next_command.",
            },
        )

    # Interactive terminal mode: render QR on stderr (stdout stays strictly structured YAML/JSON).
    sys.stderr.write("\nScan this QR code with the Bilibili mobile app to sign in:\n")
    sys.stderr.write(started["qr_ascii"] + "\n")
    sys.stderr.write(f"QR image also saved to: {started['qr_image_path']}\n")
    sys.stderr.flush()

    deadline = time.monotonic() + max(10, timeout)
    announced_scanned = False
    while time.monotonic() < deadline:
        poll_res = poll_bilibili_qr_once(started["qrcode_key"])
        state = poll_res["state"]
        if state == "success":
            finalized = finalize_bilibili_login(
                poll_res["cookies"],
                ac_time_value=poll_res.get("ac_time_value", ""),
                sync_policy=sync_policy,
                qr_key=started["qrcode_key"],
            )
            return build_envelope("auth", status="ok", payload={"action": "login", **finalized})
        if state == "expired":
            raise VidprismError(
                poll_res["message"],
                code=ErrorCode.AUTH_REQUIRED,
                component="auth",
                exit_code=ExitCode.RUNTIME_ERROR,
                fallback="Run `vidprism auth login` again to generate a fresh QR code.",
            )
        if state == "scanned" and not announced_scanned:
            sys.stderr.write("QR scanned! Please tap Confirm on your phone...\n")
            sys.stderr.flush()
            announced_scanned = True
        time.sleep(2.0)

    raise VidprismError(
        f"Bilibili QR login timed out after {timeout}s.",
        code=ErrorCode.AUTH_REQUIRED,
        component="auth",
        exit_code=ExitCode.RUNTIME_ERROR,
        fallback="Re-run `vidprism auth login` or use `--no-wait` + `--poll <key>` in agent chats.",
    )


@auth_group.command("import")
@click.argument("cookies_file", type=click.Path(dir_okay=False, path_type=Path))
@click.option("--sync-bili/--no-sync-bili", "sync_bili", default=None, help="Sync imported cookies to ~/.bilibili-cli/credential.json (default: auto).")
@click.option("--no-verify", is_flag=True, default=False, help="Skip online verification against Bilibili nav API.")
@_common_output_options
@_run_structured("auth")
def auth_import_cmd(
    cookies_file: Path,
    sync_bili: bool | None,
    no_verify: bool,
    as_json: bool,
    as_yaml: bool,
    verbose: bool,
) -> dict[str, Any]:
    """Import a Netscape cookies.txt file into vidprism's managed config directory."""
    del as_json, as_yaml, verbose
    sync_policy = _resolve_sync_policy(sync_bili)
    result = import_cookies_from_file(
        cookies_file,
        sync_policy=sync_policy,
        verify=not no_verify,
    )
    return build_envelope("auth", status="ok", payload={"action": "import", **result})


@auth_group.command("sync-bili")
@click.option("--force", is_flag=True, default=False, help="Overwrite existing ~/.bilibili-cli/credential.json if present.")
@_common_output_options
@_run_structured("auth")
def auth_sync_bili_cmd(
    force: bool,
    as_json: bool,
    as_yaml: bool,
    verbose: bool,
) -> dict[str, Any]:
    """Sync vidprism's saved Bilibili login to ~/.bilibili-cli/credential.json for bilibili-cli reuse."""
    del as_json, as_yaml, verbose
    result = sync_managed_to_bili_cli(force=force)
    return build_envelope("auth", status="ok", payload={"action": "sync-bili", **result})


@auth_group.command("logout")
@click.option("--all", "include_bili", is_flag=True, default=False, help="Also delete ~/.bilibili-cli/credential.json if present.")
@_common_output_options
@_run_structured("auth")
def auth_logout_cmd(
    include_bili: bool,
    as_json: bool,
    as_yaml: bool,
    verbose: bool,
) -> dict[str, Any]:
    """Clear vidprism's managed login credentials."""
    del as_json, as_yaml, verbose
    result = logout_managed_auth(include_bili_cli=include_bili)
    return build_envelope("auth", status="ok", payload={"action": "logout", **result})


@cli.command("clean")
@click.option("--target", "target_filter", type=str, default=None, help="Clean cache for a specific target (URL, BV ID, local path, or canonical_id).")
@click.option("--older-than", "older_than_days", type=float, default=None, help="Only delete cache entries older than N days.")
@click.option("--dry-run", is_flag=True, default=False, help="Preview cache entries to be removed without deleting.")
@_common_output_options
@_run_structured("clean")
def clean_cmd(
    target_filter: str | None,
    older_than_days: float | None,
    dry_run: bool,
    as_json: bool,
    as_yaml: bool,
    verbose: bool,
) -> dict[str, Any]:
    """Inspect or clean vidprism's user cache directory."""
    del as_json, as_yaml, verbose
    target_id: str | None = None
    if target_filter:
        if (get_cache_root() / target_filter).is_dir() or target_filter.startswith(
            ("bili_", "yt_", "local_", "url_")
        ):
            target_id = target_filter
        else:
            spec = resolve_target(target_filter)
            target_id = spec.source.canonical_id

    report = clean_cache(
        target_id=target_id,
        older_than_days=older_than_days,
        dry_run=dry_run,
    )
    return build_envelope("clean", status="ok", payload=report)


def main() -> None:
    ensure_utf8_stdio()
    cli()
