"""yt-dlp Python API wrapper for metadata inspection, subtitle extraction, and media downloads."""

from __future__ import annotations

import copy
import json
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from ..cache import is_intermediate_download_file
from ..cookies import ytdlp_cookie_options
from ..errors import ErrorCode, ExitCode, VidprismError
from ..media_tools import MediaTools
from ..models import ClipRange, CookieConfig
from ..output import format_hms

DEFAULT_SUBTITLE_LANGS = ("zh-Hans", "zh-CN", "zh-Hant", "zh", "en", "en-US", "ja")
_VTT_TIME_RE = re.compile(
    r"^(?:(\d{1,2}):)?(\d{2}):(\d{2})[.,](\d{3})\s*-->\s*(?:(\d{1,2}):)?(\d{2}):(\d{2})[.,](\d{3})"
)
_TAG_RE = re.compile(r"<[^>]+>")


class _YtdlpLogger:
    """Strict logger that keeps stdout completely clean (writes only to stderr when verbose)."""

    def __init__(self, verbose: bool = False) -> None:
        self.verbose = verbose

    def debug(self, msg: str) -> None:
        if self.verbose and not msg.startswith("[debug] "):
            sys.stderr.write(f"[yt-dlp] {msg}\n")

    def info(self, msg: str) -> None:
        if self.verbose:
            sys.stderr.write(f"[yt-dlp] {msg}\n")

    def warning(self, msg: str) -> None:
        if self.verbose:
            sys.stderr.write(f"[yt-dlp WARN] {msg}\n")

    def error(self, msg: str) -> None:
        if self.verbose:
            sys.stderr.write(f"[yt-dlp ERROR] {msg}\n")


def _base_ydl_opts(
    *,
    cookies: CookieConfig,
    tools: MediaTools,
    verbose: bool = False,
) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "logger": _YtdlpLogger(verbose=verbose),
        "socket_timeout": 20,
        "retries": 2,
    }
    opts.update(ytdlp_cookie_options(cookies))
    if tools.ffmpeg_path:
        opts["ffmpeg_location"] = tools.ffmpeg_path
    return opts


def _estimate_format_mb(fmt: dict[str, Any], duration_sec: float | None, extra_kbps: float = 0.0) -> float | None:
    size = fmt.get("filesize") or fmt.get("filesize_approx")
    if isinstance(size, (int, float)) and size > 0:
        mb = float(size) / (1024 * 1024)
        if extra_kbps > 0 and duration_sec:
            mb += (extra_kbps * duration_sec / 8.0) / 1024.0
        return round(mb, 2)
    tbr = fmt.get("tbr") or fmt.get("vbr") or fmt.get("abr")
    if isinstance(tbr, (int, float)) and tbr > 0 and duration_sec and duration_sec > 0:
        total_kbps = float(tbr) + extra_kbps
        return round((total_kbps * duration_sec / 8.0) / 1024.0, 2)
    return None


def summarize_formats(formats: list[dict[str, Any]], duration_sec: float | None) -> dict[str, Any]:
    """Produce a compact, token-efficient summary of available video/audio streams."""
    audio_formats = [
        f
        for f in formats
        if f.get("acodec") not in (None, "none") and f.get("vcodec") in (None, "none")
    ]
    video_formats = [f for f in formats if f.get("vcodec") not in (None, "none") and f.get("height")]

    best_audio_kbps = 0.0
    audio_summary: dict[str, Any] | None = None
    if audio_formats:
        # Prefer medium/good audio stream (e.g. m4a/aac)
        audio_sorted = sorted(
            audio_formats,
            key=lambda f: (1 if f.get("ext") in {"m4a", "mp4"} else 0, float(f.get("abr") or f.get("tbr") or 0)),
            reverse=True,
        )
        top_audio = audio_sorted[0]
        best_audio_kbps = float(top_audio.get("abr") or top_audio.get("tbr") or 128.0)
        audio_summary = {
            "codec": str(top_audio.get("ext") or top_audio.get("acodec") or "m4a"),
            "abr_kbps": round(best_audio_kbps, 1) if best_audio_kbps else None,
            "est_mb": _estimate_format_mb(top_audio, duration_sec),
        }

    # Deduplicate video candidates by (height, fps_bucket) keeping preferred codec/size.
    buckets: dict[tuple[int, int], dict[str, Any]] = {}
    for fmt in video_formats:
        height = int(fmt.get("height") or 0)
        if height <= 0:
            continue
        fps = int(round(float(fmt.get("fps") or 30)))
        fps_bucket = 60 if fps >= 50 else (30 if fps >= 20 else fps)
        has_audio = fmt.get("acodec") not in (None, "none")
        extra_kbps = 0.0 if has_audio else (best_audio_kbps or 96.0)
        est_mb = _estimate_format_mb(fmt, duration_sec, extra_kbps=extra_kbps)
        codec = str(fmt.get("vcodec") or "")
        is_h264 = codec.startswith(("avc", "h264"))
        key = (height, fps_bucket)
        candidate = {
            "label": f"{height}p{fps_bucket}",
            "height": height,
            "fps": fps_bucket,
            "est_mb": est_mb,
            "_prefer": (1 if is_h264 else 0, 1 if est_mb is not None else 0, -(est_mb or 99999.0)),
        }
        prev = buckets.get(key)
        if prev is None or candidate["_prefer"] > prev["_prefer"]:
            buckets[key] = candidate

    ranked = sorted(buckets.values(), key=lambda c: (c["height"], c["fps"]), reverse=True)
    clean_candidates = [
        {"label": c["label"], "height": c["height"], "fps": c["fps"], "est_mb": c["est_mb"]}
        for c in ranked[:6]
    ]

    summary: dict[str, Any] = {}
    if clean_candidates:
        summary["best_video"] = clean_candidates[0]
        summary["candidates"] = clean_candidates
    if audio_summary:
        summary["audio_only"] = audio_summary
    return summary


def normalize_vtt_or_srt(raw_text: str) -> str:
    """Convert VTT or SRT subtitle text into clean deduplicated `[MM:SS] text` lines."""
    lines_out: list[str] = []
    current_ts: str | None = None
    buffer: list[str] = []

    def _flush() -> None:
        nonlocal current_ts, buffer
        if current_ts and buffer:
            joined = " ".join(part.strip() for part in buffer if part.strip())
            joined = _TAG_RE.sub("", joined).strip()
            if joined and (not lines_out or not lines_out[-1].endswith(f"] {joined}")):
                lines_out.append(f"[{current_ts}] {joined}")
        current_ts = None
        buffer = []

    for raw_line in raw_text.splitlines():
        line = raw_line.strip().lstrip("\ufeff")
        if not line:
            _flush()
            continue
        if line.upper().startswith(("WEBVTT", "KIND:", "LANGUAGE:", "NOTE")):
            continue
        if line.isdigit() and current_ts is None:
            continue
        m = _VTT_TIME_RE.match(line)
        if m:
            _flush()
            h = int(m.group(1) or 0)
            mins = int(m.group(2))
            secs = int(m.group(3))
            current_ts = format_hms(h * 3600 + mins * 60 + secs)
            continue
        if current_ts is not None:
            buffer.append(line)
    _flush()
    return "\n".join(lines_out)


def normalize_json_subtitles(raw_text: str) -> str:
    """Convert Bilibili/YouTube JSON subtitle payloads into `[MM:SS] text` lines."""
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError:
        return ""
    lines_out: list[str] = []

    # Bilibili BCC JSON format: {"body": [{"from": 1.2, "to": 3.4, "content": "..."}]}
    if isinstance(data, dict) and isinstance(data.get("body"), list):
        for item in data["body"]:
            if not isinstance(item, dict):
                continue
            content = str(item.get("content") or "").strip()
            if not content:
                continue
            ts = format_hms(float(item.get("from") or 0.0))
            lines_out.append(f"[{ts}] {content}")
        return "\n".join(lines_out)

    # YouTube json3 format: {"events": [{"tStartMs": 1200, "segs": [{"utf8": "..."}]}]}
    if isinstance(data, dict) and isinstance(data.get("events"), list):
        for event in data["events"]:
            if not isinstance(event, dict):
                continue
            segs = event.get("segs")
            if not isinstance(segs, list):
                continue
            text = "".join(str(s.get("utf8") or "") for s in segs if isinstance(s, dict)).replace("\n", " ").strip()
            if not text:
                continue
            ts = format_hms(float(event.get("tStartMs") or 0.0) / 1000.0)
            lines_out.append(f"[{ts}] {text}")
        return "\n".join(lines_out)

    return ""


def _pick_subtitle_track(
    subtitles: dict[str, Any],
    auto_captions: dict[str, Any],
    preferred_lang: str | None = None,
) -> tuple[str | None, str, list[dict[str, Any]]]:
    """Return `(lang, source_kind, track_entries)` excluding danmaku."""
    soft_tracks = {k: v for k, v in (subtitles or {}).items() if k.lower() != "danmaku" and v}
    auto_tracks = {k: v for k, v in (auto_captions or {}).items() if k.lower() != "danmaku" and v}

    prefs: list[str] = []
    if preferred_lang and preferred_lang.lower() != "auto":
        prefs.extend([p.strip() for p in preferred_lang.split(",") if p.strip()])
    prefs.extend(DEFAULT_SUBTITLE_LANGS)

    def _find_in(mapping: dict[str, Any]) -> str | None:
        lowered = {k.lower(): k for k in mapping}
        for pref in prefs:
            p = pref.lower()
            if p in lowered:
                return lowered[p]
            for lk, orig in lowered.items():
                if lk.startswith(p + "-") or lk.startswith(p + "_"):
                    return orig
        return next(iter(mapping.keys()), None)

    if soft_tracks:
        lang = _find_in(soft_tracks)
        if lang:
            source = "ai" if "ai" in lang.lower() else "soft"
            return lang, source, list(soft_tracks[lang])
    if auto_tracks:
        lang = _find_in(auto_tracks)
        if lang:
            return lang, "ai", list(auto_tracks[lang])
    return None, "none", []


def fetch_subtitle_text_from_tracks(
    tracks: list[dict[str, Any]],
    http_client: httpx.Client | None = None,
) -> str:
    """Download and normalize the best subtitle format (json3/vtt/srt/json) from yt-dlp track dicts."""
    priority = {"vtt": 1, "srt": 2, "json3": 3, "json": 4, "bcc": 4}
    ordered = sorted(tracks, key=lambda t: priority.get(str(t.get("ext") or "").lower(), 99))

    close_client = False
    client = http_client
    if client is None:
        client = httpx.Client(timeout=12.0, follow_redirects=True)
        close_client = True

    try:
        for track in ordered:
            url = track.get("url")
            if not url or not isinstance(url, str):
                continue
            try:
                resp = client.get(url)
                if resp.status_code != 200 or not resp.text:
                    continue
                ext = str(track.get("ext") or "").lower()
                text = resp.text
                if ext in {"json", "json3", "bcc"} or text.lstrip().startswith("{"):
                    normalized = normalize_json_subtitles(text)
                else:
                    normalized = normalize_vtt_or_srt(text)
                if normalized.strip():
                    return normalized
            except Exception:
                continue
    finally:
        if close_client:
            client.close()
    return ""


def extract_remote_info(
    url: str,
    *,
    part: int = 1,
    cookies: CookieConfig,
    tools: MediaTools,
    verbose: bool = False,
) -> dict[str, Any]:
    """Extract raw yt-dlp info dict without downloading media."""
    import yt_dlp

    opts = _base_ydl_opts(cookies=cookies, tools=tools, verbose=verbose)
    opts["skip_download"] = True
    opts["noplaylist"] = False
    opts["extract_flat"] = False
    # Limit playlist extraction if target is a multi-P video so we don't fetch 500 entries.
    opts["playlist_items"] = f"1-50,{part}" if part > 50 else "1-50"

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:
        raise VidprismError(
            f"Failed to extract video metadata from '{url}': {exc}",
            code=ErrorCode.DOWNLOAD_FAILED,
            component="yt-dlp",
            exit_code=ExitCode.RUNTIME_ERROR,
            fallback="Verify the URL is valid and public, or run `vidprism auth login` / pass --cookies if login is required.",
        ) from exc

    if not isinstance(info, dict):
        raise VidprismError(
            f"Extractor returned empty metadata for '{url}'.",
            code=ErrorCode.DOWNLOAD_FAILED,
            component="yt-dlp",
            exit_code=ExitCode.RUNTIME_ERROR,
        )

    # Handle multi-P / playlist entries cleanly.
    parts_info: dict[str, Any] | None = None
    active = info
    if info.get("_type") == "playlist" and isinstance(info.get("entries"), list):
        entries = [e for e in info["entries"] if isinstance(e, dict)]
        if entries:
            idx = min(max(0, part - 1), len(entries) - 1)
            active = entries[idx]
            if len(entries) > 1:
                parts_info = {
                    "current": idx + 1,
                    "total": len(entries),
                    "items": [
                        {
                            "part": i + 1,
                            "title": str(e.get("title") or f"P{i + 1}"),
                            "duration_hms": format_hms(e.get("duration")) if e.get("duration") else None,
                        }
                        for i, e in enumerate(entries[:20])
                    ],
                }
            # Inherit uploader/description if entry omits them
            for key in ("uploader", "uploader_id", "description", "tags", "upload_date"):
                if not active.get(key) and info.get(key):
                    active[key] = info[key]

    # Extract danmaku URL if yt-dlp found it (Bilibili).
    danmaku_url: str | None = None
    subs = active.get("subtitles") or {}
    if isinstance(subs, dict) and isinstance(subs.get("danmaku"), list) and subs["danmaku"]:
        first_dm = subs["danmaku"][0]
        if isinstance(first_dm, dict) and isinstance(first_dm.get("url"), str):
            danmaku_url = first_dm["url"]

    return {
        "raw": active,
        "parts": parts_info,
        "danmaku_url": danmaku_url,
    }


def _is_final_downloaded_file(path: Path, prefix: str) -> bool:
    return (
        path.is_file()
        and path.stem == prefix
        and not is_intermediate_download_file(path.name)
        and path.stat().st_size > 0
    )


def _find_downloaded_file(dest_dir: Path, prefix: str, before: set[Path]) -> Path | None:
    new_files = [
        p for p in dest_dir.iterdir() if _is_final_downloaded_file(p, prefix) and p not in before
    ]
    if new_files:
        return max(new_files, key=lambda p: p.stat().st_mtime)
    existing = [p for p in dest_dir.iterdir() if _is_final_downloaded_file(p, prefix)]
    return max(existing, key=lambda p: p.stat().st_mtime) if existing else None


def _cleanup_prefix_artifacts(dest_dir: Path, prefix: str, before: set[Path]) -> None:
    """Remove leftover partial/DASH fragment files created for `prefix` during a failed attempt."""
    for p in list(dest_dir.iterdir()):
        if p.is_file() and p.name.startswith(prefix) and (p not in before or is_intermediate_download_file(p.name)):
            try:
                p.unlink()
            except OSError:
                pass


def _select_active_entry(info: dict[str, Any], part: int) -> dict[str, Any]:
    if info.get("_type") == "playlist" and isinstance(info.get("entries"), list):
        entries = [e for e in info["entries"] if isinstance(e, dict)]
        if entries:
            idx = min(max(0, part - 1), len(entries) - 1)
            return entries[idx]
    return info


def download_remote_media(
    url: str,
    dest_dir: Path,
    *,
    prefix: str,
    format_selector: str,
    cookies: CookieConfig,
    tools: MediaTools,
    merge_output_format: str | None = "mp4",
    clip_range: ClipRange | None = None,
    part: int = 1,
    pre_download_check: Callable[[dict[str, Any]], None] | None = None,
    verbose: bool = False,
) -> tuple[Path, bool]:
    """Download media via yt-dlp into `dest_dir` and return `(file_path, range_applied)`.

    Uses a single `extract_info(download=False)` + `process_video_result(download=True)` flow so
    callers can run guardrail/format checks via `pre_download_check` without triggering a second
    webpage extraction. Automatically cleans up leftover DASH fragments on failure.
    """
    import yt_dlp
    from yt_dlp.utils import download_range_func

    dest_dir.mkdir(parents=True, exist_ok=True)
    before = set(dest_dir.iterdir())

    def _build_opts(use_ranges: bool) -> dict[str, Any]:
        opts = _base_ydl_opts(cookies=cookies, tools=tools, verbose=verbose)
        opts["format"] = format_selector
        opts["outtmpl"] = str(dest_dir / f"{prefix}.%(ext)s")
        opts["noplaylist"] = True
        opts["overwrites"] = True
        if merge_output_format and tools.ffmpeg_available:
            opts["merge_output_format"] = merge_output_format
        if use_ranges and clip_range is not None and tools.ffmpeg_available:
            end_val = clip_range.end_sec if clip_range.end_sec is not None else float("inf")
            opts["download_ranges"] = download_range_func(None, [(clip_range.start_sec, end_val)])
            opts["force_keyframes_at_cuts"] = False
        return opts

    # Single webpage/format extraction upfront when pre_download_check is requested.
    extracted_entry: dict[str, Any] | None = None
    if pre_download_check is not None:
        inspect_opts = _build_opts(use_ranges=False)
        inspect_opts["skip_download"] = True
        try:
            with yt_dlp.YoutubeDL(inspect_opts) as ydl:
                raw_info = ydl.extract_info(url, download=False)
        except Exception as exc:
            raise VidprismError(
                f"Failed to extract video metadata from '{url}': {exc}",
                code=ErrorCode.DOWNLOAD_FAILED,
                component="yt-dlp",
                exit_code=ExitCode.RUNTIME_ERROR,
                fallback="Verify the URL is valid and public, or run `vidprism auth login` / pass --cookies if login is required.",
            ) from exc
        if not isinstance(raw_info, dict):
            raise VidprismError(
                f"Extractor returned empty metadata for '{url}'.",
                code=ErrorCode.DOWNLOAD_FAILED,
                component="yt-dlp",
                exit_code=ExitCode.RUNTIME_ERROR,
            )
        extracted_entry = _select_active_entry(raw_info, part)
        # Let VidprismError (e.g. LONG_VIDEO_GUARDRAIL) propagate untouched.
        pre_download_check(extracted_entry)

    def _run_once(use_ranges: bool) -> Path | None:
        opts = _build_opts(use_ranges=use_ranges)
        with yt_dlp.YoutubeDL(opts) as ydl:
            if extracted_entry is not None:
                entry_copy = copy.deepcopy(extracted_entry)
                # Clear pre-resolved requested_formats so format selector + ranges rebind cleanly.
                entry_copy.pop("requested_formats", None)
                entry_copy.pop("requested_downloads", None)
                ydl.process_ie_result(entry_copy, download=True)
            else:
                ydl.download([url])
        return _find_downloaded_file(dest_dir, prefix, before)

    # Try partial download first when clipping.
    if clip_range is not None and tools.ffmpeg_available:
        try:
            clipped_file = _run_once(use_ranges=True)
            if clipped_file is not None:
                return clipped_file, True
        except VidprismError:
            _cleanup_prefix_artifacts(dest_dir, prefix, before)
            raise
        except Exception:
            _cleanup_prefix_artifacts(dest_dir, prefix, before)

    try:
        full_file = _run_once(use_ranges=False)
    except VidprismError:
        _cleanup_prefix_artifacts(dest_dir, prefix, before)
        raise
    except Exception as exc:
        _cleanup_prefix_artifacts(dest_dir, prefix, before)
        raise VidprismError(
            f"Failed to download media from '{url}': {exc}",
            code=ErrorCode.DOWNLOAD_FAILED,
            component="yt-dlp",
            exit_code=ExitCode.RUNTIME_ERROR,
            fallback="Check network connectivity, ffmpeg availability, or run `vidprism auth login` / pass --cookies if access is restricted.",
        ) from exc

    if full_file is None:
        _cleanup_prefix_artifacts(dest_dir, prefix, before)
        raise VidprismError(
            f"yt-dlp completed without producing a merged output file for '{url}'.",
            code=ErrorCode.DOWNLOAD_FAILED,
            component="yt-dlp",
            exit_code=ExitCode.RUNTIME_ERROR,
        )
    return full_file, False
