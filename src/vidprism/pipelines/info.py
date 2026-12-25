"""Shelf 0 (`info`): Lightweight metadata, subtitles, Bilibili community signals, and budget hints."""

from __future__ import annotations

import datetime as dt
import math
import re
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..cache import (
    ArtifactPublishItem,
    get_video_cache_dir,
    publish_artifact_batch,
    resolve_output_dir,
    touch_cache_meta,
)
from ..errors import DegradedItem
from ..media_tools import MediaTools, detect_media_tools
from ..models import CookieConfig, StatusKind, TargetSpec, build_envelope
from ..output import format_hms
from ..providers.bilibili import BilibiliClient, summarize_danmaku_xml
from ..providers.local import inspect_local_media
from ..providers.ytdlp import (
    _pick_subtitle_track,
    extract_remote_info,
    fetch_subtitle_text_from_tracks,
    summarize_formats,
)

LONG_VIDEO_THRESHOLD_SEC = 1200.0
DEFAULT_WATCH_CAP_MB = 80.0
DESCRIPTION_MAX_CHARS = 600
INLINE_SUBTITLE_MAX_CHARS = 3000
EXCERPT_SUBTITLE_CHARS = 800
MAX_CHAPTERS = 30
_SAFE_LANG_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_BILI_IMAGE_DOMAINS = ("hdslb.com", "biliimg.com")


def _normalize_thumbnail_url(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    url = raw.strip()
    if not url:
        return None
    if url.startswith("//"):
        url = "https:" + url
    if url.startswith("http://"):
        host = (urlsplit(url).hostname or "").lower()
        if any(host == d or host.endswith("." + d) for d in _BILI_IMAGE_DOMAINS):
            url = "https://" + url[len("http://") :]
    if not url.startswith(("https://", "http://")):
        return None
    return url


def _normalize_chapters(
    raw_items: Any,
    *,
    max_chapters: int = MAX_CHAPTERS,
) -> tuple[list[dict[str, Any]], bool]:
    """Normalize yt-dlp `chapters` or Bilibili `view_points` into compact chapter records."""
    if not isinstance(raw_items, list) or not raw_items:
        return [], False

    normalized: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or item.get("content") or "").strip()
        start_raw = item.get("start_time")
        if start_raw is None:
            start_raw = item.get("from")
        end_raw = item.get("end_time")
        if end_raw is None:
            end_raw = item.get("to")
        if not title or start_raw is None:
            continue
        try:
            start_sec = round(max(0.0, float(start_raw)), 2)
        except (ValueError, TypeError):
            continue
        entry: dict[str, Any] = {
            "title": title[:120],
            "start_sec": int(start_sec) if start_sec.is_integer() else start_sec,
            "start_hms": format_hms(start_sec),
        }
        if end_raw is not None:
            try:
                end_sec = round(float(end_raw), 2)
                if end_sec > start_sec:
                    entry["end_hms"] = format_hms(end_sec)
            except (ValueError, TypeError):
                pass
        normalized.append(entry)

    if not normalized:
        return [], False
    normalized.sort(key=lambda c: float(c["start_sec"]))
    truncated = len(normalized) > max_chapters
    return normalized[:max_chapters], truncated


def _truncate_text(text: str | None, limit: int) -> tuple[str | None, bool]:
    if not text:
        return None, False
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned, False
    return cleaned[:limit].rstrip() + "…", True


def _format_upload_date(raw: Any) -> str | None:
    if isinstance(raw, (int, float)) and raw > 0:
        try:
            return dt.datetime.fromtimestamp(float(raw), tz=dt.timezone.utc).strftime("%Y-%m-%d")
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(raw, str) and re.fullmatch(r"\d{8}", raw):
        return f"{raw[0:4]}-{raw[4:6]}-{raw[6:8]}"
    return None


def _compute_budget_hints(
    *,
    duration_sec: float | None,
    has_soft_subtitles: bool,
    streams_summary: dict[str, Any],
    tools: MediaTools,
    local_size_mb: float | None = None,
) -> dict[str, Any]:
    if duration_sec is None:
        bucket = "unknown"
    elif duration_sec <= 300:
        bucket = "short"
    elif duration_sec <= LONG_VIDEO_THRESHOLD_SEC:
        bucket = "medium"
    else:
        bucket = "long"

    # Estimate default watch size (<=720p stream if available, capped at 80 MB).
    est_watch_mb: float | None = None
    candidates = streams_summary.get("candidates") or []
    for cand in candidates:
        if (cand.get("height") or 9999) <= 720 and cand.get("est_mb") is not None:
            est_watch_mb = min(DEFAULT_WATCH_CAP_MB, float(cand["est_mb"]))
            break
    if est_watch_mb is None and local_size_mb is not None:
        est_watch_mb = min(DEFAULT_WATCH_CAP_MB, local_size_mb)
    if est_watch_mb is None and duration_sec is not None:
        # Rough 720p30 estimate (~1.5 Mbps) capped at 80 MB.
        est_watch_mb = min(DEFAULT_WATCH_CAP_MB, round((1500.0 * duration_sec / 8.0) / 1024.0, 2))

    est_listen_mb = (
        round((64.0 * duration_sec / 8.0) / 1024.0, 2) if duration_sec is not None else None
    )
    est_frames_sheets = (
        min(4, max(1, math.ceil(max(9, math.ceil(duration_sec / 10.0)) / 9.0)))
        if duration_sec is not None and duration_sec > 0
        else None
    )

    return {
        "duration_bucket": bucket,
        "has_soft_subtitles": has_soft_subtitles,
        "est_watch_mb": est_watch_mb,
        "est_listen_mb": est_listen_mb,
        "est_frames_sheets": est_frames_sheets,
        "long_video_guardrail": bool(duration_sec is not None and duration_sec > LONG_VIDEO_THRESHOLD_SEC),
        "ffmpeg_available": tools.ffmpeg_available,
        "ffmpeg_source": tools.ffmpeg_source,
    }


def _save_subtitle_file(
    dest_dir: Path,
    canonical_id: str,
    lang: str,
    sub_source: str,
    text: str,
    *,
    full_subtitles: bool,
) -> tuple[str, int, str, bool, list[str]]:
    safe_lang = _SAFE_LANG_RE.sub("_", lang or "sub").strip("_") or "sub"
    safe_source = _SAFE_LANG_RE.sub("_", sub_source or "sub").strip("_") or "sub"
    with tempfile.TemporaryDirectory(prefix="vidprism_sub_") as tmp_dir_str:
        staged = Path(tmp_dir_str) / f"subtitles_{safe_lang}.txt"
        staged.write_text(text, encoding="utf-8")
        published, index_warnings = publish_artifact_batch(
            dest_dir,
            [
                ArtifactPublishItem(
                    canonical_id=canonical_id,
                    command="info_subtitle",
                    params={"lang": safe_lang, "source": safe_source},
                    staged_files=[staged],
                    preferred_names=[f"subtitles_{safe_lang}.txt"],
                    payload_builder=lambda paths: {
                        "path": str(paths[0]),
                        "lang": safe_lang,
                        "source": safe_source,
                    },
                    reuse_existing=False,
                )
            ],
        )
    sub_path = published[0].paths[0]
    char_count = len(text)
    if full_subtitles or char_count <= INLINE_SUBTITLE_MAX_CHARS:
        return str(sub_path), char_count, text, False, index_warnings
    excerpt = (
        text[:EXCERPT_SUBTITLE_CHARS].rstrip()
        + "\n... (truncated; read full transcript from saved_path or pass --full-subtitles)"
    )
    return str(sub_path), char_count, excerpt, True, index_warnings


def run_info(
    target: TargetSpec,
    *,
    cookies: CookieConfig,
    tools: MediaTools | None = None,
    out_dir: Path | None = None,
    comments_limit: int = 5,
    include_danmaku: bool = True,
    include_subtitles: bool = True,
    subtitle_lang: str | None = None,
    full_subtitles: bool = False,
    verbose: bool = False,
    bili_client: BilibiliClient | None = None,
) -> dict[str, Any]:
    """Execute Shelf 0 (`info`) for local or remote video targets."""
    resolved_tools = detect_media_tools() if tools is None else tools
    cache_dir = get_video_cache_dir(target.source.canonical_id, create=True)
    output_dir = resolve_output_dir(target.source.canonical_id, out_dir)
    touch_cache_meta(cache_dir, target.source)

    warnings: list[str] = list(target.warnings)
    degraded: list[DegradedItem] = []

    if target.source.kind == "local" and target.local_path is not None:
        local_data = inspect_local_media(target.local_path, resolved_tools)
        probe = local_data["probe"]
        warnings.extend(local_data["warnings"])
        degraded.extend(local_data["degraded"])
        budget_hints = _compute_budget_hints(
            duration_sec=probe.duration_sec,
            has_soft_subtitles=bool(local_data["subtitles"]["available"]),
            streams_summary=local_data["streams_summary"],
            tools=resolved_tools,
            local_size_mb=probe.size_mb,
        )
        payload: dict[str, Any] = {
            "metadata": local_data["metadata"],
            "streams_summary": local_data["streams_summary"],
            "subtitles": local_data["subtitles"],
            "budget_hints": budget_hints,
            "cache_dir": str(cache_dir),
        }
        status: StatusKind = "partial" if degraded else "ok"
        return build_envelope(
            "info",
            status=status,
            source=target.source,
            payload=payload,
            warnings=warnings,
            degraded=degraded,
        )

    # Remote video extraction via yt-dlp.
    assert target.source.url is not None
    extracted = extract_remote_info(
        target.source.url,
        part=target.source.part,
        cookies=cookies,
        tools=resolved_tools,
        verbose=verbose,
    )
    raw = extracted["raw"]
    parts_info = extracted["parts"]
    danmaku_url = extracted["danmaku_url"]

    duration_sec: float | None = None
    if isinstance(raw.get("duration"), (int, float)):
        duration_sec = round(float(raw["duration"]), 2)

    width = raw.get("width")
    height = raw.get("height")
    resolution = f"{int(width)}x{int(height)}" if width and height else None
    fps = round(float(raw["fps"]), 2) if isinstance(raw.get("fps"), (int, float)) else None

    desc_text, desc_truncated = _truncate_text(raw.get("description"), DESCRIPTION_MAX_CHARS)
    tags = [str(t) for t in (raw.get("tags") or [])[:12] if t]

    stats: dict[str, Any] = {}
    if raw.get("view_count") is not None:
        stats["views"] = int(raw["view_count"])
    if raw.get("like_count") is not None:
        stats["likes"] = int(raw["like_count"])
    if raw.get("comment_count") is not None:
        stats["comments"] = int(raw["comment_count"])

    metadata: dict[str, Any] = {
        "title": str(raw.get("title") or raw.get("fulltitle") or target.source.canonical_id),
        "author": raw.get("uploader") or raw.get("channel"),
        "author_id": str(raw.get("uploader_id") or raw.get("channel_id") or "") or None,
        "published_at": _format_upload_date(raw.get("upload_date") or raw.get("timestamp")),
        "duration_sec": duration_sec,
        "duration_hms": format_hms(duration_sec) if duration_sec is not None else None,
        "resolution": resolution,
        "fps": fps,
        "description": desc_text,
        "tags": tags,
    }
    thumbnail = _normalize_thumbnail_url(raw.get("thumbnail"))
    if thumbnail:
        metadata["thumbnail"] = thumbnail
    if desc_truncated:
        metadata["description_truncated"] = True
    if stats:
        metadata["stats"] = stats

    chapters, chapters_truncated = _normalize_chapters(raw.get("chapters"))

    streams_summary = summarize_formats(raw.get("formats") or [], duration_sec)
    if not metadata["resolution"] and streams_summary.get("best_video"):
        bv = streams_summary["best_video"]
        if bv.get("height"):
            metadata["resolution"] = f"~{bv['height']}p"
        if not metadata["fps"] and bv.get("fps"):
            metadata["fps"] = bv["fps"]

    # Subtitles via yt-dlp.
    raw_subs = raw.get("subtitles") or {}
    raw_auto = raw.get("automatic_captions") or {}
    available_langs = [k for k in raw_subs if k.lower() != "danmaku"] + [
        f"{k} (auto)" for k in raw_auto if k.lower() != "danmaku" and k not in raw_subs
    ]
    subtitles_block: dict[str, Any] = {
        "available": bool(available_langs),
        "languages": available_langs[:10],
        "source": "none",
        "saved_path": None,
        "char_count": 0,
        "excerpt": None,
    }
    if include_subtitles and available_langs:
        chosen_lang, sub_source, tracks = _pick_subtitle_track(raw_subs, raw_auto, subtitle_lang)
        subtitles_block["source"] = sub_source
        if chosen_lang and tracks:
            sub_text = fetch_subtitle_text_from_tracks(tracks)
            if sub_text:
                saved_path, char_count, excerpt, excerpt_trunc, sub_warns = _save_subtitle_file(
                    output_dir,
                    target.source.canonical_id,
                    chosen_lang,
                    sub_source,
                    sub_text,
                    full_subtitles=full_subtitles,
                )
                warnings.extend(sub_warns)
                subtitles_block["saved_path"] = saved_path
                subtitles_block["char_count"] = char_count
                subtitles_block["excerpt"] = excerpt
                if excerpt_trunc:
                    subtitles_block["excerpt_truncated"] = True

    # Layer 2: Thin read-only Bilibili community enrichment.
    community_block: dict[str, Any] | None = None
    if target.source.kind == "bilibili":
        owns_client = bili_client is None
        client = bili_client or BilibiliClient(cookie_config=cookies)
        try:
            if client.cookie_degraded is not None:
                degraded.append(client.cookie_degraded)

            aid = target.source.aid
            cid: int | None = None
            up_mid: int | None = None
            bvid = target.source.bvid

            # Fetch lightweight Bilibili view metadata for reliable aid/cid/pages/stats.
            try:
                view_data = client.fetch_view(bvid=bvid, aid=aid)
            except Exception:
                view_data = {}

            if view_data:
                if view_data.get("aid"):
                    aid = int(view_data["aid"])
                    target.source.aid = aid
                if view_data.get("bvid") and not bvid:
                    bvid = str(view_data["bvid"])
                    target.source.bvid = bvid
                owner = view_data.get("owner") or {}
                if owner.get("mid"):
                    up_mid = int(owner["mid"])
                if owner.get("name") and not metadata.get("author"):
                    metadata["author"] = str(owner["name"])
                if not metadata.get("thumbnail"):
                    bili_thumb = _normalize_thumbnail_url(view_data.get("pic"))
                    if bili_thumb:
                        metadata["thumbnail"] = bili_thumb
                stat = view_data.get("stat") or {}
                if stat:
                    stats_dict = metadata.setdefault("stats", {})
                    if stat.get("view") is not None:
                        stats_dict["views"] = int(stat["view"])
                    if stat.get("like") is not None:
                        stats_dict["likes"] = int(stat["like"])
                    if stat.get("coin") is not None:
                        stats_dict["coins"] = int(stat["coin"])
                    if stat.get("favorite") is not None:
                        stats_dict["favorites"] = int(stat["favorite"])
                    if stat.get("share") is not None:
                        stats_dict["shares"] = int(stat["share"])
                    if stat.get("reply") is not None:
                        stats_dict["comments"] = int(stat["reply"])
                    if stat.get("danmaku") is not None:
                        stats_dict["danmaku_count"] = int(stat["danmaku"])
                pages = view_data.get("pages") or []
                if isinstance(pages, list) and pages:
                    page_idx = min(max(0, target.source.part - 1), len(pages) - 1)
                    active_page = pages[page_idx]
                    if isinstance(active_page, dict) and active_page.get("cid"):
                        cid = int(active_page["cid"])
                    if len(pages) > 1 and parts_info is None:
                        parts_info = {
                            "current": page_idx + 1,
                            "total": len(pages),
                            "items": [
                                {
                                    "part": int(p.get("page") or (i + 1)),
                                    "title": str(p.get("part") or f"P{i + 1}"),
                                    "duration_hms": format_hms(p.get("duration"))
                                    if p.get("duration")
                                    else None,
                                }
                                for i, p in enumerate(pages[:20])
                                if isinstance(p, dict)
                            ],
                        }
                if cid is None and view_data.get("cid"):
                    cid = int(view_data["cid"])

            # Fallback Bilibili player subtitles + chapter view_points (single `/x/player/wbi/v2` call).
            need_login_subtitle: bool | None = None
            if include_subtitles and not subtitles_block["saved_path"] and bvid and cid:
                player_res = client.fetch_player_info(
                    bvid,
                    cid,
                    include_subtitles=True,
                    preferred_lang=subtitle_lang,
                )
                need_login_subtitle = player_res.need_login_subtitle
                if player_res.available_languages:
                    subtitles_block["available"] = True
                    subtitles_block["languages"] = player_res.available_languages[:10]
                    subtitles_block["source"] = player_res.source
                if player_res.selected_lang and player_res.subtitle_text:
                    saved_path, char_count, excerpt, excerpt_trunc, sub_warns = _save_subtitle_file(
                        output_dir,
                        target.source.canonical_id,
                        player_res.selected_lang,
                        player_res.source,
                        player_res.subtitle_text,
                        full_subtitles=full_subtitles,
                    )
                    warnings.extend(sub_warns)
                    subtitles_block["saved_path"] = saved_path
                    subtitles_block["char_count"] = char_count
                    subtitles_block["excerpt"] = excerpt
                    if excerpt_trunc:
                        subtitles_block["excerpt_truncated"] = True
                if not chapters and player_res.view_points:
                    chapters, chapters_truncated = _normalize_chapters(player_res.view_points)

            if not subtitles_block["available"]:
                if need_login_subtitle is True:
                    subtitles_block["login_required"] = True
                    subtitles_block["auth_note"] = (
                        "Bilibili indicates subtitles exist for this video, but login is required to fetch them. "
                        "Run `vidprism auth login` (or pass --cookies / log in via `bilibili-cli`), or fall back to watch/listen/frames."
                    )
                elif need_login_subtitle is False:
                    subtitles_block["login_required"] = False
                elif not cookies.active:
                    subtitles_block["auth_note"] = (
                        "Bilibili subtitles typically require login; run `vidprism auth login` or use watch/listen/frames."
                    )

            # Trigger 3: notify when Bilibili caps anonymous video streams at <= 480p.
            best_vid = streams_summary.get("best_video") or {}
            best_height = best_vid.get("height")
            if (
                not cookies.active
                and isinstance(best_height, int)
                and 0 < best_height <= 480
            ):
                warnings.append(
                    f"Anonymous Bilibili stream is capped at {best_height}p; "
                    "run `vidprism auth login` to unlock 720p/1080p for clearer video and frames."
                )

            community_block = {}

            # Hot comments & pinned comment.
            if comments_limit > 0 and aid is not None:
                c_res = client.fetch_hot_comments(aid, up_mid=up_mid, limit=comments_limit)
                community_block["pinned_comment"] = c_res.pinned_comment
                community_block["hot_comments"] = c_res.hot_comments
                if c_res.note:
                    community_block["comments_note"] = c_res.note
                    warnings.append(c_res.note)
                if c_res.degraded is not None:
                    degraded.append(c_res.degraded)
            elif comments_limit > 0:
                community_block["pinned_comment"] = None
                community_block["hot_comments"] = []

            # Danmaku summary.
            if include_danmaku and (cid or danmaku_url):
                xml_text, dm_deg = client.fetch_danmaku_xml(cid, danmaku_url=danmaku_url)
                if dm_deg is not None:
                    degraded.append(dm_deg)
                if xml_text:
                    community_block["danmaku_summary"] = summarize_danmaku_xml(xml_text)
        finally:
            if owns_client:
                client.close()

    budget_hints = _compute_budget_hints(
        duration_sec=duration_sec,
        has_soft_subtitles=bool(subtitles_block["available"]),
        streams_summary=streams_summary,
        tools=resolved_tools,
    )

    payload = {
        "metadata": metadata,
        "streams_summary": streams_summary,
        "subtitles": subtitles_block,
        "budget_hints": budget_hints,
        "cache_dir": str(cache_dir),
    }
    if parts_info:
        payload["parts"] = parts_info
    if chapters:
        payload["chapters"] = chapters
        if chapters_truncated:
            payload["chapters_truncated"] = True
    if community_block is not None:
        payload["community"] = community_block

    final_status: StatusKind = "partial" if degraded else "ok"
    return build_envelope(
        "info",
        status=final_status,
        source=target.source,
        payload=payload,
        warnings=warnings,
        degraded=degraded,
    )
