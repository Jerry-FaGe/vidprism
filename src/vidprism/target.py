"""Target resolution and canonical ID normalization for URLs, Bilibili IDs, short links, and local files."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx

from .errors import ErrorCode, ExitCode, VidprismError
from .models import SourceInfo, TargetSpec

BILIBILI_CONTENT_HOSTS = frozenset(
    {
        "bilibili.com",
        "www.bilibili.com",
        "m.bilibili.com",
    }
)
BILIBILI_SHORT_HOSTS = frozenset(
    {
        "b23.tv",
        "b23.wtf",
        "bili2233.cn",
        "bili22.cn",
        "bili23.cn",
        "bili33.cn",
    }
)
YOUTUBE_HOSTS = frozenset(
    {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtu.be",
    }
)
LOCAL_MEDIA_EXTENSIONS = frozenset(
    {
        ".mp4",
        ".mkv",
        ".mov",
        ".webm",
        ".avi",
        ".flv",
        ".m4v",
        ".ts",
        ".mts",
        ".m2ts",
        ".wmv",
        ".mpg",
        ".mpeg",
        ".m4a",
        ".mp3",
        ".wav",
        ".flac",
        ".ogg",
        ".aac",
    }
)

_BVID_RE = re.compile(r"^(?i:BV)([0-9A-Za-z]{10})$")
_AVID_RE = re.compile(r"^(?i:av)([1-9]\d{0,19})$")
_BILI_PATH_RE = re.compile(
    r"^/(?:(?:(?:zh-Hans|zh-Hant)/)?video/)?((?i:BV)[0-9A-Za-z]{10}|(?i:av)[1-9]\d{0,19})(?:/.*)?$"
)
_SLUG_RE = re.compile(r"[^A-Za-z0-9_-]+")

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _slugify(name: str, max_len: int = 24) -> str:
    slug = _SLUG_RE.sub("_", name).strip("_")
    return (slug[:max_len] or "video").lower()


def _parse_url_part(query: str) -> int | None:
    params = parse_qs(query)
    raw = params.get("p")
    if raw:
        try:
            value = int(raw[0])
            if value >= 1:
                return value
        except ValueError:
            return None
    return None


def _looks_like_url(value: str) -> bool:
    return value.startswith(("http://", "https://"))


def _expand_short_url(url: str, http_client: httpx.Client | None = None) -> str:
    """Resolve Bilibili short links (e.g. b23.tv) via HTTP redirect."""
    headers = {"User-Agent": DEFAULT_UA}
    close_client = False
    client = http_client
    if client is None:
        client = httpx.Client(headers=headers, timeout=10.0, follow_redirects=True)
        close_client = True
    try:
        resp = client.get(url, follow_redirects=True)
        return str(resp.url)
    finally:
        if close_client:
            client.close()


def _extract_youtube_id(url: str) -> str | None:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if host not in YOUTUBE_HOSTS:
        return None
    if host == "youtu.be":
        vid = parsed.path.strip("/").split("/", 1)[0]
        return vid if re.fullmatch(r"[A-Za-z0-9_-]{6,20}", vid) else None
    if parsed.path == "/watch":
        vid = (parse_qs(parsed.query).get("v") or [""])[0]
        return vid if re.fullmatch(r"[A-Za-z0-9_-]{6,20}", vid) else None
    match = re.match(r"^/(?:shorts|embed|live)/([A-Za-z0-9_-]{6,20})", parsed.path)
    if match:
        return match.group(1)
    return None


def _build_bilibili_target(
    raw_input: str,
    bvid: str | None,
    aid: int | None,
    part: int,
    warnings: list[str] | None = None,
) -> TargetSpec:
    effective_part = max(1, part)
    if bvid:
        norm_bvid = "BV" + bvid[2:]
        base_id = f"bili_{norm_bvid}"
        url = f"https://www.bilibili.com/video/{norm_bvid}"
    elif aid is not None:
        norm_bvid = None
        base_id = f"bili_av{aid}"
        url = f"https://www.bilibili.com/video/av{aid}"
    else:
        raise VidprismError(
            f"Could not extract Bilibili ID from '{raw_input}'.",
            code=ErrorCode.INVALID_TARGET,
            component="target",
            exit_code=ExitCode.USAGE,
        )

    canonical_id = f"{base_id}_p{effective_part}" if effective_part > 1 else base_id
    if effective_part > 1:
        url = f"{url}?p={effective_part}"

    return TargetSpec(
        source=SourceInfo(
            input=raw_input,
            kind="bilibili",
            canonical_id=canonical_id,
            url=url,
            bvid=norm_bvid,
            aid=aid,
            part=effective_part,
        ),
        warnings=list(warnings or []),
    )


def _resolve_local_file(raw_input: str, candidate: Path) -> TargetSpec:
    resolved = candidate.resolve()
    if not resolved.is_file():
        raise VidprismError(
            f"Local video file not found: {resolved}",
            code=ErrorCode.NOT_FOUND,
            component="target",
            exit_code=ExitCode.USAGE,
            fallback="Check the file path and ensure the local media file exists.",
        )
    stat = resolved.stat()
    fingerprint = f"{resolved}|{stat.st_size}|{stat.st_mtime_ns}".encode()
    digest = hashlib.sha256(fingerprint).hexdigest()[:10]
    canonical_id = f"local_{_slugify(resolved.stem)}_{digest}"
    return TargetSpec(
        source=SourceInfo(
            input=raw_input,
            kind="local",
            canonical_id=canonical_id,
            path=str(resolved),
        ),
        local_path=resolved,
    )


def resolve_target(
    raw_target: str,
    *,
    part: int | None = None,
    http_client: httpx.Client | None = None,
) -> TargetSpec:
    """Resolve user-supplied TARGET into a normalized TargetSpec.

    Supports local paths, bare BV/av IDs, Bilibili short links (b23.tv etc.),
    Bilibili full URLs, YouTube URLs, and arbitrary yt-dlp-compatible URLs.
    """
    cleaned = (raw_target or "").strip()
    if not cleaned:
        raise VidprismError(
            "Target cannot be empty.",
            code=ErrorCode.INVALID_TARGET,
            component="target",
            exit_code=ExitCode.USAGE,
        )

    if part is not None and part < 1:
        raise VidprismError(
            f"Part index must be >= 1, got {part}.",
            code=ErrorCode.INVALID_ARGUMENT,
            component="target",
            exit_code=ExitCode.USAGE,
        )

    # 1. Existing local path (takes precedence if file exists on disk).
    if not _looks_like_url(cleaned):
        candidate = Path(cleaned).expanduser()
        if candidate.exists():
            if candidate.is_dir():
                raise VidprismError(
                    f"Target is a directory, not a media file: {candidate.resolve()}",
                    code=ErrorCode.INVALID_TARGET,
                    component="target",
                    exit_code=ExitCode.USAGE,
                )
            return _resolve_local_file(cleaned, candidate)

    # 2. Bare Bilibili ID (BV... or av...).
    if m := _BVID_RE.match(cleaned):
        return _build_bilibili_target(cleaned, "BV" + m.group(1), None, part or 1)
    if m := _AVID_RE.match(cleaned):
        return _build_bilibili_target(cleaned, None, int(m.group(1)), part or 1)

    # 3. URL without scheme like `b23.tv/xxxx` or `www.bilibili.com/video/BV...`.
    url_candidate = cleaned
    if not _looks_like_url(url_candidate):
        first_seg = url_candidate.split("/", 1)[0].lower()
        if first_seg in BILIBILI_SHORT_HOSTS or first_seg in BILIBILI_CONTENT_HOSTS or first_seg in YOUTUBE_HOSTS:
            url_candidate = "https://" + url_candidate

    # 4. URL handling.
    if _looks_like_url(url_candidate):
        parsed = urlsplit(url_candidate)
        host = (parsed.hostname or "").lower()
        warnings: list[str] = []

        # Expand Bilibili short links.
        if host in BILIBILI_SHORT_HOSTS:
            try:
                expanded = _expand_short_url(url_candidate, http_client=http_client)
                parsed = urlsplit(expanded)
                host = (parsed.hostname or "").lower()
                url_candidate = expanded
            except Exception as exc:
                warnings.append(f"Short link expansion failed ({exc}); passing original URL to extractor.")

        # Bilibili full URL.
        if host in BILIBILI_CONTENT_HOSTS:
            url_part = _parse_url_part(parsed.query)
            effective_part = part if part is not None else (url_part or 1)
            path_match = _BILI_PATH_RE.match(parsed.path)
            if path_match:
                token = path_match.group(1)
                if token.lower().startswith("bv"):
                    return _build_bilibili_target(cleaned, token, None, effective_part, warnings)
                return _build_bilibili_target(cleaned, None, int(token[2:]), effective_part, warnings)

        # YouTube URL.
        yt_id = _extract_youtube_id(url_candidate)
        if yt_id:
            return TargetSpec(
                source=SourceInfo(
                    input=cleaned,
                    kind="youtube",
                    canonical_id=f"yt_{yt_id}",
                    url=url_candidate,
                    part=part or 1,
                ),
                warnings=warnings,
            )

        # Generic URL.
        url_hash = hashlib.sha256(url_candidate.encode("utf-8")).hexdigest()[:12]
        host_slug = _slugify(host.split(".")[-2] if "." in host else host, max_len=12)
        return TargetSpec(
            source=SourceInfo(
                input=cleaned,
                kind="generic",
                canonical_id=f"{host_slug}_{url_hash}",
                url=url_candidate,
                part=part or 1,
            ),
            warnings=warnings,
        )

    # 5. Non-URL, non-Bilibili ID: treat as missing local file if it looks like a file path.
    candidate = Path(cleaned).expanduser()
    if (
        candidate.suffix.lower() in LOCAL_MEDIA_EXTENSIONS
        or "/" in cleaned
        or "\\" in cleaned
        or cleaned.startswith(".")
    ):
        return _resolve_local_file(cleaned, candidate)

    raise VidprismError(
        f"Unrecognized target '{cleaned}'. Pass a video URL, Bilibili BV/av/b23.tv link, or an existing local video file.",
        code=ErrorCode.INVALID_TARGET,
        component="target",
        exit_code=ExitCode.USAGE,
    )
