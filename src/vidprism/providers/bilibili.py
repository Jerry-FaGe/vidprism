"""Thin read-only Bilibili enricher: anonymous spi + WBI signing, danmaku summary, hot comments, subtitles."""

from __future__ import annotations

import hashlib
import html
import json
import re
import time
import xml.etree.ElementTree as ET
import zlib
from collections import Counter
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, urlencode

import httpx

from ..cookies import load_domain_cookies
from ..errors import DegradedItem, ErrorCode
from ..models import CookieConfig
from ..output import format_hms

API_ORIGIN = "https://api.bilibili.com"
SPI_PATH = "/x/frontend/finger/spi"
NAV_PATH = "/x/web-interface/nav"
VIEW_WBI_PATH = "/x/web-interface/wbi/view"
VIEW_PLAIN_PATH = "/x/web-interface/view"
REPLY_WBI_PATH = "/x/v2/reply/wbi/main"
REPLY_PLAIN_PATH = "/x/v2/reply"
PLAYER_WBI_PATH = "/x/player/wbi/v2"

WBI_INDICES = (
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 62, 6, 63, 57, 20, 34, 52, 59, 11, 36, 44,
)
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.bilibili.com/",
    "Accept-Language": "zh-CN,zh;q=0.9",
}
REFRESH_CODES = frozenset({-403, -352, -412})
AUTH_CODES = frozenset({-101, -111, -401})
RATE_LIMIT_CODES = frozenset({-352, -403, -412, -509, -799})

_DEVICE_COOKIE_RE = re.compile(r"^[A-Za-z0-9._~+/=-]{1,512}$")
_HTML_TAG_RE = re.compile(r"<[^>]*>")
_WHITESPACE_RE = re.compile(r"\s+")
_DANMAKU_NOISE_RE = re.compile(r"^[\s\W_0-9a-zA-Z]{1,2}$")
_DANMAKU_REPEAT_RE = re.compile(r"^(.)\1{2,}$")
_STOP_PHRASES = frozenset({"哈哈", "哈哈哈", "哈哈哈哈", "233", "2333", "23333", "666", "6666", "???", "？？？", "！！！"})


def wbi_sign(params: dict[str, Any], mixin_key: str, timestamp: int | None = None) -> str:
    """Compute Bilibili WBI signed query string."""
    values = {str(k): re.sub(r"[!'()*]", "", str(v)) for k, v in params.items()}
    values["wts"] = str(int(time.time()) if timestamp is None else timestamp)
    query = urlencode(sorted(values.items()), quote_via=quote)
    w_rid = hashlib.md5((query + mixin_key).encode("utf-8")).hexdigest()
    return f"{query}&w_rid={w_rid}"


def _clean_text(value: Any, max_len: int = 300) -> str:
    cleaned = html.unescape(_HTML_TAG_RE.sub("", str(value or "")))
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    if len(cleaned) > max_len:
        return cleaned[: max_len - 1].rstrip() + "…"
    return cleaned


@dataclass(slots=True)
class PlayerFetchResult:
    """Structured result from `/x/player/wbi/v2` (subtitles + chapter view_points in one call)."""

    selected_lang: str | None = None
    source: str = "none"
    subtitle_text: str = ""
    available_languages: list[str] = field(default_factory=list)
    view_points: list[dict[str, Any]] = field(default_factory=list)
    need_login_subtitle: bool | None = None


@dataclass(slots=True)
class CommentsFetchResult:
    """Structured result from Bilibili hot-comment retrieval."""

    pinned_comment: dict[str, Any] | None
    hot_comments: list[dict[str, Any]]
    degraded: DegradedItem | None = None
    note: str | None = None
    used_fallback: bool = False


@dataclass(slots=True)
class BiliApiError(Exception):
    """Internal Bilibili API error converted to DegradedItem by callers."""

    code: str
    message: str
    api_code: int | None = None


class BilibiliClient:
    """Thin read-only Bilibili client supporting optional user cookies + anonymous spi/WBI."""

    def __init__(
        self,
        cookie_config: CookieConfig | None = None,
        *,
        http_client: httpx.Client | None = None,
        timeout: float = 8.0,
    ) -> None:
        self.cookie_config = cookie_config or CookieConfig()
        self._owns_client = http_client is None
        self.http = http_client or httpx.Client(headers=HEADERS, timeout=timeout, follow_redirects=False)
        self.user_cookies, self.cookie_degraded = load_domain_cookies(self.cookie_config, "bilibili.com")
        self._device_cookies: dict[str, str] = {}
        self._wbi_key: str = ""
        self._wbi_expires: float = 0.0

    def close(self) -> None:
        if self._owns_client:
            self.http.close()

    def __enter__(self) -> BilibiliClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _cookie_header(self) -> str:
        merged = {**self._device_cookies, **self.user_cookies}
        return "; ".join(f"{k}={v}" for k, v in merged.items() if k and v)

    def _request_json(
        self,
        path: str,
        *,
        query: str = "",
        params: dict[str, Any] | None = None,
        allow_anonymous: bool = False,
        send_cookies: bool = True,
    ) -> dict[str, Any]:
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError(f"Invalid Bilibili API path: {path}")
        url = API_ORIGIN + path + (f"?{query}" if query else "")
        headers = dict(HEADERS)
        if send_cookies:
            cookie_hdr = self._cookie_header()
            if cookie_hdr:
                headers["Cookie"] = cookie_hdr
        try:
            resp = self.http.get(url, params=params if not query else None, headers=headers)
        except httpx.TimeoutException as exc:
            raise BiliApiError(ErrorCode.NETWORK_ERROR, "Bilibili API request timed out.") from exc
        except httpx.HTTPError as exc:
            raise BiliApiError(ErrorCode.NETWORK_ERROR, f"Bilibili API connection error: {exc}") from exc

        if resp.status_code in {403, 412, 429}:
            raise BiliApiError(
                ErrorCode.RATE_LIMITED,
                f"Bilibili API returned HTTP {resp.status_code}.",
                api_code=-412,
            )
        if not (200 <= resp.status_code < 300):
            raise BiliApiError(ErrorCode.NETWORK_ERROR, f"Bilibili API HTTP {resp.status_code}.")
        if len(resp.content) > 2 * 1024 * 1024:
            raise BiliApiError(ErrorCode.NETWORK_ERROR, "Bilibili API response exceeded 2 MB safety cap.")

        try:
            payload = resp.json()
        except json.JSONDecodeError as exc:
            raise BiliApiError(ErrorCode.NETWORK_ERROR, "Bilibili API returned invalid JSON.") from exc

        if not isinstance(payload, dict) or type(payload.get("code")) is not int:
            raise BiliApiError(ErrorCode.NETWORK_ERROR, "Unexpected Bilibili API envelope.")

        code = payload["code"]
        if code != 0 and not (allow_anonymous and code == -101):
            if code in AUTH_CODES:
                raise BiliApiError(
                    ErrorCode.AUTH_REQUIRED,
                    f"Bilibili API requires authentication (code {code}).",
                    api_code=code,
                )
            if code in RATE_LIMIT_CODES:
                raise BiliApiError(
                    ErrorCode.RATE_LIMITED,
                    f"Bilibili API rate-limited or blocked anonymous request (code {code}).",
                    api_code=code,
                )
            if code in {-404, 62002}:
                raise BiliApiError(ErrorCode.NOT_FOUND, f"Bilibili resource not found (code {code}).", api_code=code)
            raise BiliApiError(ErrorCode.NETWORK_ERROR, f"Bilibili API returned error code {code}.", api_code=code)

        data = payload.get("data")
        return data if isinstance(data, dict) else {}

    def _ensure_session_and_wbi(self, *, force_refresh: bool = False) -> str:
        if force_refresh:
            self._device_cookies = {}
            self._wbi_key = ""
            self._wbi_expires = 0.0

        # Obtain official anonymous buvid3/buvid4 device cookies if not supplied.
        if "buvid3" not in self.user_cookies and "buvid3" not in self._device_cookies:
            try:
                spi = self._request_json(SPI_PATH, send_cookies=False)
                b3 = spi.get("b_3")
                b4 = spi.get("b_4")
                if isinstance(b3, str) and _DEVICE_COOKIE_RE.match(b3):
                    self._device_cookies["buvid3"] = b3
                if isinstance(b4, str) and _DEVICE_COOKIE_RE.match(b4):
                    self._device_cookies["buvid4"] = b4
            except BiliApiError:
                pass

        if self._wbi_key and time.monotonic() < self._wbi_expires:
            return self._wbi_key

        nav = self._request_json(NAV_PATH, allow_anonymous=True)
        wbi_img = nav.get("wbi_img") or {}
        if not isinstance(wbi_img, dict):
            raise BiliApiError(ErrorCode.NETWORK_ERROR, "Missing wbi_img in Bilibili nav response.")
        raw = "".join(
            str(wbi_img.get(k) or "").rsplit("/", 1)[-1].split(".", 1)[0]
            for k in ("img_url", "sub_url")
        )
        if not re.fullmatch(r"[0-9a-fA-F]{64}", raw):
            raise BiliApiError(ErrorCode.NETWORK_ERROR, "Malformed wbi_img key from Bilibili nav.")
        self._wbi_key = "".join(raw[i] for i in WBI_INDICES)[:32]
        self._wbi_expires = time.monotonic() + 600.0
        return self._wbi_key

    def signed_get(self, path: str, **params: Any) -> dict[str, Any]:
        """Execute a WBI-signed GET request with 1-time session refresh on -352/-412/-403."""
        for attempt in range(2):
            key = self._ensure_session_and_wbi(force_refresh=(attempt > 0))
            query = wbi_sign(params, key)
            try:
                return self._request_json(path, query=query)
            except BiliApiError as exc:
                if attempt == 0 and exc.api_code in REFRESH_CODES:
                    continue
                raise
        raise BiliApiError(ErrorCode.RATE_LIMITED, "Bilibili signed request failed after refresh.")

    def fetch_view(self, *, bvid: str | None = None, aid: int | None = None) -> dict[str, Any]:
        """Fetch Bilibili video view metadata (`aid`, `bvid`, `cid`, `pages`, `owner`, `stat`)."""
        params: dict[str, Any] = {}
        if bvid:
            params["bvid"] = bvid
        elif aid is not None:
            params["aid"] = aid
        else:
            return {}
        try:
            return self.signed_get(VIEW_WBI_PATH, **params)
        except BiliApiError:
            return self._request_json(VIEW_PLAIN_PATH, params=params)

    def fetch_hot_comments(
        self,
        aid: int,
        *,
        up_mid: int | None = None,
        limit: int = 5,
    ) -> CommentsFetchResult:
        """Fetch pinned comment + top N hot comments with sorting, spam filtering, and degradation."""
        if limit <= 0:
            return CommentsFetchResult(pinned_comment=None, hot_comments=[])

        data: dict[str, Any] | None = None
        last_err: BiliApiError | None = None
        used_fallback = False

        # Prefer WBI main reply endpoint (mode=3 hot sort), fallback to legacy reply endpoint.
        try:
            data = self.signed_get(
                REPLY_WBI_PATH,
                oid=aid,
                type=1,
                mode=3,
                pagination_str='{"offset":""}',
                plat=1,
            )
        except BiliApiError as exc:
            last_err = exc
            try:
                data = self._request_json(
                    REPLY_PLAIN_PATH,
                    params={"type": 1, "oid": aid, "sort": 2, "ps": min(20, max(limit * 2, 10)), "pn": 1},
                )
                used_fallback = True
            except BiliApiError as fallback_exc:
                last_err = fallback_exc

        if data is None:
            err = last_err or BiliApiError(ErrorCode.COMMENTS_UNAVAILABLE, "Comments unavailable.")
            return CommentsFetchResult(
                pinned_comment=None,
                hot_comments=[],
                degraded=DegradedItem(
                    component="bilibili_comments",
                    code=err.code,
                    message=err.message,
                    fallback="Run `vidprism auth login` (or pass --cookies / use `bilibili-cli`) to fetch full Bilibili comments.",
                ),
            )

        pinned: dict[str, Any] | None = None
        top_reply = (data.get("top") or {}).get("upper") or (data.get("upper") or {}).get("top")
        if isinstance(top_reply, dict):
            pinned = _format_reply_item(top_reply, up_mid=up_mid)
            if pinned is not None:
                raw_sub_replies = top_reply.get("replies") or []
                if isinstance(raw_sub_replies, list) and raw_sub_replies:
                    formatted_subs: list[dict[str, Any]] = []
                    seen_subs: set[tuple[str, str]] = set()
                    for sub in raw_sub_replies:
                        if not isinstance(sub, dict):
                            continue
                        sub_item = _format_reply_item(sub, up_mid=up_mid, max_len=240)
                        if sub_item is None:
                            continue
                        key = (sub_item["author"], sub_item["text"])
                        if key in seen_subs:
                            continue
                        seen_subs.add(key)
                        formatted_subs.append(sub_item)
                    if formatted_subs:
                        formatted_subs.sort(
                            key=lambda item: (1 if item.get("is_up") else 0, int(item.get("likes") or 0)),
                            reverse=True,
                        )
                        pinned["replies"] = formatted_subs[:3]

        # Collect both `hots` (legacy reply endpoint) and `replies`, deduplicating cleanly.
        combined_raw: list[dict[str, Any]] = []
        for field_name in ("hots", "replies"):
            raw_list = data.get(field_name) or []
            if isinstance(raw_list, list):
                combined_raw.extend(item for item in raw_list if isinstance(item, dict))

        seen_keys: set[tuple[str, str]] = set()
        if pinned:
            seen_keys.add((pinned["author"], pinned["text"]))

        candidates: list[dict[str, Any]] = []
        for item in combined_raw:
            formatted = _format_reply_item(item, up_mid=up_mid)
            if formatted is None:
                continue
            dedup_key = (formatted["author"], formatted["text"])
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            candidates.append(formatted)

        # Always sort by likes descending so hot comments rise above unsorted/recent items.
        candidates.sort(key=lambda c: int(c.get("likes") or 0), reverse=True)

        is_anonymous = "SESSDATA" not in self.user_cookies
        if (used_fallback or is_anonymous) and any(int(c.get("likes") or 0) > 0 for c in candidates):
            # Drop 0-like spam/ad replies when positively liked comments exist in anonymous preview.
            candidates = [c for c in candidates if int(c.get("likes") or 0) > 0]

        hot_items = candidates[:limit]

        note: str | None = None
        if used_fallback:
            note = (
                "Anonymous fallback preview (WBI comments restricted; legacy replies sorted by likes). "
                "Run `vidprism auth login` (or pass --cookies / use `bilibili-cli`) for full hot comments."
            )
        elif is_anonymous and len(hot_items) <= 3:
            note = (
                "Anonymous Bilibili preview (limited reply count, sorted by likes). "
                "Run `vidprism auth login` (or pass --cookies / use `bilibili-cli`) for full hot comments."
            )

        return CommentsFetchResult(
            pinned_comment=pinned,
            hot_comments=hot_items,
            degraded=None,
            note=note,
            used_fallback=used_fallback,
        )

    def fetch_player_info(
        self,
        bvid: str,
        cid: int,
        *,
        include_subtitles: bool = True,
        preferred_lang: str | None = None,
    ) -> PlayerFetchResult:
        """Fetch Bilibili player metadata (`/x/player/wbi/v2`): subtitles and chapter `view_points` in one call."""
        try:
            data = self.signed_get(PLAYER_WBI_PATH, bvid=bvid, cid=cid)
        except BiliApiError:
            return PlayerFetchResult()

        raw_vps = data.get("view_points") or []
        view_points = [vp for vp in raw_vps if isinstance(vp, dict)] if isinstance(raw_vps, list) else []
        raw_need_login = data.get("need_login_subtitle")
        need_login_subtitle = raw_need_login if isinstance(raw_need_login, bool) else None

        if not include_subtitles:
            return PlayerFetchResult(view_points=view_points, need_login_subtitle=need_login_subtitle)

        sub_block = data.get("subtitle") or {}
        sub_list = sub_block.get("subtitles") or []
        if not isinstance(sub_list, list) or not sub_list:
            return PlayerFetchResult(view_points=view_points, need_login_subtitle=need_login_subtitle)

        langs: list[str] = []
        candidates: list[tuple[str, str, str]] = []
        for item in sub_list:
            if not isinstance(item, dict):
                continue
            lan = str(item.get("lan") or "").strip()
            url = str(item.get("subtitle_url") or "").strip()
            if not lan or not url:
                continue
            if url.startswith("//"):
                url = "https:" + url
            is_ai = "ai" in lan.lower() or int(item.get("ai_type") or 0) > 0
            label = f"{lan} (ai)" if is_ai else lan
            langs.append(label)
            candidates.append((lan, "ai" if is_ai else "soft", url))

        if not candidates:
            return PlayerFetchResult(view_points=view_points, need_login_subtitle=need_login_subtitle)

        chosen = candidates[0]
        if preferred_lang and preferred_lang.lower() != "auto":
            prefs = [p.strip().lower() for p in preferred_lang.split(",") if p.strip()]
            for pref in prefs:
                for cand in candidates:
                    if cand[0].lower().startswith(pref):
                        chosen = cand
                        break
                else:
                    continue
                break
        else:
            for pref in ("zh-cn", "zh-hans", "zh", "ai-zh", "en"):
                for cand in candidates:
                    if cand[0].lower().startswith(pref):
                        chosen = cand
                        break
                else:
                    continue
                break

        try:
            resp = self.http.get(chosen[2], headers={"User-Agent": HEADERS["User-Agent"]})
            if resp.status_code != 200:
                return PlayerFetchResult(
                    selected_lang=chosen[0],
                    source=chosen[1],
                    available_languages=langs,
                    view_points=view_points,
                    need_login_subtitle=need_login_subtitle,
                )
            body = resp.json().get("body") or []
            lines: list[str] = []
            for row in body:
                if not isinstance(row, dict):
                    continue
                content = str(row.get("content") or "").strip()
                if not content:
                    continue
                ts = format_hms(float(row.get("from") or 0.0))
                lines.append(f"[{ts}] {content}")
            return PlayerFetchResult(
                selected_lang=chosen[0],
                source=chosen[1],
                subtitle_text="\n".join(lines),
                available_languages=langs,
                view_points=view_points,
                need_login_subtitle=need_login_subtitle,
            )
        except Exception:
            return PlayerFetchResult(
                selected_lang=chosen[0],
                source=chosen[1],
                available_languages=langs,
                view_points=view_points,
                need_login_subtitle=need_login_subtitle,
            )

    def fetch_player_subtitles(
        self,
        bvid: str,
        cid: int,
        preferred_lang: str | None = None,
    ) -> tuple[str | None, str, str, list[str]]:
        """Backward-compatible wrapper returning `(selected_lang, source, text, languages)`."""
        res = self.fetch_player_info(bvid, cid, include_subtitles=True, preferred_lang=preferred_lang)
        return res.selected_lang, res.source, res.subtitle_text, res.available_languages

    def fetch_danmaku_xml(self, cid: int | None, danmaku_url: str | None = None) -> tuple[str | None, DegradedItem | None]:
        """Download Bilibili danmaku XML (handles gzip/deflate encoding safely)."""
        url = danmaku_url or (f"https://comment.bilibili.com/{cid}.xml" if cid else None)
        if not url:
            return None, None
        try:
            resp = self.http.get(url, headers={"User-Agent": HEADERS["User-Agent"]}, follow_redirects=True)
            if resp.status_code != 200:
                return None, DegradedItem(
                    component="danmaku",
                    code=ErrorCode.DANMAKU_UNAVAILABLE,
                    message=f"Failed to fetch danmaku XML (HTTP {resp.status_code}).",
                )
            if len(resp.content) > 8 * 1024 * 1024:
                return None, DegradedItem(
                    component="danmaku",
                    code=ErrorCode.DANMAKU_UNAVAILABLE,
                    message="Danmaku XML exceeded 8 MB safety limit.",
                )
            raw_bytes = resp.content
            # Bilibili comment.bilibili.com occasionally returns raw deflate without zlib header.
            if not raw_bytes.lstrip().startswith(b"<"):
                try:
                    raw_bytes = zlib.decompress(raw_bytes, -zlib.MAX_WBITS)
                except zlib.error:
                    pass
            return raw_bytes.decode("utf-8", errors="replace"), None
        except Exception as exc:
            return None, DegradedItem(
                component="danmaku",
                code=ErrorCode.DANMAKU_UNAVAILABLE,
                message=f"Could not fetch danmaku XML: {exc}",
            )


def _format_reply_item(
    item: dict[str, Any],
    *,
    up_mid: int | None = None,
    max_len: int = 280,
) -> dict[str, Any] | None:
    content = item.get("content") or {}
    text = _clean_text(content.get("message"), max_len=max_len)
    if not text:
        return None
    member = item.get("member") or {}
    author = _clean_text(member.get("uname"), max_len=60) or "anonymous"
    mid_raw = member.get("mid")
    is_up = False
    if up_mid is not None and mid_raw is not None:
        try:
            is_up = int(mid_raw) == int(up_mid)
        except (ValueError, TypeError):
            pass
    likes = int(item.get("like") or 0)
    return {
        "author": author,
        "is_up": is_up,
        "likes": likes,
        "text": text,
    }


def summarize_danmaku_xml(
    xml_text: str,
    *,
    bucket_sec: int = 15,
    max_peaks: int = 5,
    max_keywords: int = 10,
) -> dict[str, Any]:
    """Parse Bilibili danmaku XML into high-energy time windows and recurring phrases."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return {"total_fetched": 0, "top_keywords": [], "high_energy_peaks": []}

    entries: list[tuple[float, str]] = []
    for node in root.findall("d"):
        attr = node.attrib.get("p", "")
        text = _clean_text(node.text, max_len=80)
        if not attr or not text:
            continue
        first_field = attr.split(",", 1)[0]
        try:
            ts = float(first_field)
        except ValueError:
            continue
        if ts >= 0:
            entries.append((ts, text))

    if not entries:
        return {"total_fetched": 0, "top_keywords": [], "high_energy_peaks": []}

    # Top recurring phrases (case-insensitive & whitespace-normalized; avoids heavy NLP dependency).
    phrase_counts: Counter[str] = Counter()
    phrase_variants: dict[str, Counter[str]] = {}
    for _, txt in entries:
        norm = _WHITESPACE_RE.sub(" ", txt.strip(" !！?？。.,，~～")).strip()
        if not norm or len(norm) > 24:
            continue
        key = norm.casefold()
        if _DANMAKU_NOISE_RE.match(norm) or _DANMAKU_REPEAT_RE.match(key) or key in _STOP_PHRASES:
            continue
        phrase_counts[key] += 1
        variants = phrase_variants.setdefault(key, Counter())
        variants[norm] += 1

    def _display_phrase(key: str) -> str:
        variants = phrase_variants[key]
        return min(variants.items(), key=lambda kv: (-kv[1], kv[0] != key, kv[0]))[0]

    top_keywords = [_display_phrase(key) for key, count in phrase_counts.most_common(max_keywords) if count >= 2]
    if not top_keywords:
        top_keywords = [_display_phrase(key) for key, _ in phrase_counts.most_common(min(5, max_keywords))]

    # Bucket danmaku into `bucket_sec` windows to identify high-energy peaks.
    buckets: dict[int, list[tuple[float, str]]] = {}
    for ts, txt in entries:
        b = int(ts // bucket_sec)
        buckets.setdefault(b, []).append((ts, txt))

    ranked_buckets = sorted(buckets.items(), key=lambda kv: len(kv[1]), reverse=True)
    selected_buckets: list[tuple[int, list[tuple[float, str]]]] = []
    for b_idx, items in ranked_buckets:
        # Enforce non-adjacent buckets so peaks are distinct moments.
        if any(abs(b_idx - prev_idx) <= 1 for prev_idx, _ in selected_buckets):
            continue
        selected_buckets.append((b_idx, items))
        if len(selected_buckets) >= max_peaks:
            break

    selected_buckets.sort(key=lambda kv: kv[0])
    peaks: list[dict[str, Any]] = []
    for b_idx, items in selected_buckets:
        win_start = b_idx * bucket_sec
        win_end = win_start + bucket_sec
        median_ts = sorted(t for t, _ in items)[len(items) // 2]
        # Representative deduplicated samples (preferring popular comments in this window).
        local_counts = Counter(txt for _, txt in items)
        samples = [txt for txt, _ in local_counts.most_common(3)]
        peaks.append(
            {
                "time_hms": format_hms(median_ts),
                "window": f"{format_hms(win_start)}-{format_hms(win_end)}",
                "density": len(items),
                "samples": samples,
            }
        )

    return {
        "total_fetched": len(entries),
        "top_keywords": top_keywords,
        "high_energy_peaks": peaks,
    }
