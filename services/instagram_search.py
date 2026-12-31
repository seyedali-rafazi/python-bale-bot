# services/instagram_search.py
"""
High-scale Instagram Username (Latest Posts/Reels) & Global Search Service.

Architecture (2026 Instagram Web GraphQL):
- Uses the bot's shared PlaywrightBrowserManager + heavy_chromium_semaphore so no extra Chromium
  processes are spawned and RAM stays strictly bounded across Pinterest / SingleFile / IG Search.
- Blocks images, media, fonts, and stylesheets for minimal bandwidth & fast ~2-4s lookups.
- Intercepts Instagram's live `/api/graphql` responses (plus DOM link fallback) with early-exit
  once `limit` items are collected.
- Netscape cookie parser with mtime caching + multi-cookie round-robin pool (IG_COOKIE_FILES).
- L2 Redis cache + negative caching for missing/private profiles.
- Singleflight / in-flight request coalescing for concurrent identical queries.
- Global concurrency semaphore + human-like pacing with jitter + per-cookie circuit breaker.
- Per-user Redis rate limiting (with local LRU fallback).
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import re
import time
import urllib.parse
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

from dotenv import load_dotenv

from services.cache_service import cache_get, cache_set
from services.chromium_workload import heavy_chromium_semaphore
from services.playwright_browser_manager import get_browser_manager
from services.redis_client import get_async_redis, mark_redis_failure

load_dotenv()
logger = logging.getLogger(__name__)

# =========================================================
# Configuration (tunable via .env for high-volume scale)
# =========================================================
DEFAULT_COOKIES_FILE = os.getenv("IG_COOKIES_FILE", "insta_cookies.txt")
IG_API_MAX_CONCURRENT = max(1, int(os.getenv("IG_API_MAX_CONCURRENT", "2")))
IG_API_MIN_INTERVAL_SEC = max(0.3, float(os.getenv("IG_API_MIN_INTERVAL_SEC", "1.2")))
IG_PAGE_TIMEOUT_MS = max(10000, int(os.getenv("IG_PAGE_TIMEOUT_MS", "22000")))
IG_GQL_WAIT_SEC = max(2.0, float(os.getenv("IG_GQL_WAIT_SEC", "6.0")))

IG_PROFILE_CACHE_TTL = max(60, int(os.getenv("IG_PROFILE_CACHE_TTL", "900")))       # 15 min
IG_SEARCH_CACHE_TTL = max(60, int(os.getenv("IG_SEARCH_CACHE_TTL", "1200")))        # 20 min
IG_STORIES_CACHE_TTL = max(60, int(os.getenv("IG_STORIES_CACHE_TTL", "300")))       # 5 min
IG_CAROUSEL_CACHE_TTL = max(60, int(os.getenv("IG_CAROUSEL_CACHE_TTL", "1800")))    # 30 min
IG_NEGATIVE_CACHE_TTL = max(30, int(os.getenv("IG_NEGATIVE_CACHE_TTL", "120")))     # 2 min

IG_CIRCUIT_429_COOLDOWN_SEC = max(30.0, float(os.getenv("IG_CIRCUIT_429_COOLDOWN_SEC", "180")))
IG_CIRCUIT_AUTH_COOLDOWN_SEC = max(60.0, float(os.getenv("IG_CIRCUIT_AUTH_COOLDOWN_SEC", "300")))

IG_SEARCH_USER_MAX_PER_MIN = max(1, int(os.getenv("IG_SEARCH_USER_MAX_PER_MIN", "4")))
IG_SEARCH_USER_WINDOW_SEC = max(10, int(os.getenv("IG_SEARCH_USER_WINDOW_SEC", "60")))

_IG_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_USERNAME_RE = re.compile(r"^[a-zA-Z0-9._]{1,30}$")
_PROFILE_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.)?instagram\.com/([a-zA-Z0-9._]{1,30})(?:[/?#]|$)",
    re.IGNORECASE,
)
_POST_HREF_RE = re.compile(r"/(p|reel)/([A-Za-z0-9_-]+)/?", re.IGNORECASE)
_RESERVED_PATHS = frozenset(
    {"p", "reel", "reels", "stories", "explore", "accounts", "direct", "tv", "tags"}
)
_BLOCKED_RESOURCE_TYPES = frozenset({"image", "media", "font", "stylesheet"})

# =========================================================
# Exceptions (clean separation for user-facing messages)
# =========================================================


class IGSearchError(Exception):
    """Base error for Instagram search/profile operations."""


class IGRateLimitError(IGSearchError):
    """Raised when Instagram rate-limits requests or circuit breaker is open."""


class IGAuthError(IGSearchError):
    """Raised when cookies are missing, expired, or require checkpoint/login."""


class IGPrivateProfileError(IGSearchError):
    """Raised when the requested profile is private."""


class IGNotFoundError(IGSearchError):
    """Raised when the requested profile does not exist."""


# =========================================================
# Concurrency, Pacing, Circuit Breaker & Singleflight State
# =========================================================

_IG_API_SEMAPHORE = asyncio.Semaphore(IG_API_MAX_CONCURRENT)
_ig_pace_lock = asyncio.Lock()
_ig_last_request_ts = 0.0

_inflight_profiles: dict[str, asyncio.Task] = {}
_inflight_searches: dict[str, asyncio.Task] = {}
_inflight_stories: dict[str, asyncio.Task] = {}
_inflight_carousels: dict[str, asyncio.Task] = {}


@dataclass
class _CookieBundle:
    path: str
    mtime: float
    cookie_header: str
    csrftoken: str
    has_session: bool
    pw_cookies: list[dict[str, Any]] = field(default_factory=list)
    cooldown_until: float = 0.0
    cooldown_reason: str = ""


_cookie_cache: dict[str, _CookieBundle] = {}
_cookie_rr_index = 0
_anon_bundle = _CookieBundle(
    path="<anonymous>",
    mtime=0.0,
    cookie_header="",
    csrftoken="",
    has_session=False,
    pw_cookies=[],
)
_no_cookie_warned = False

# Local fallback for per-user rate limit when Redis is unavailable
_local_user_rate: OrderedDict[str, list[float]] = OrderedDict()

_USER_RATE_LUA = """
local count = redis.call("incr", KEYS[1])
if count == 1 then
    redis.call("expire", KEYS[1], ARGV[1])
end
return count
"""


# =========================================================
# Helpers: Normalization & Formatting
# =========================================================


def extract_instagram_username(raw: str) -> str | None:
    """Normalize '@user', 'user', or 'https://instagram.com/user/' to a valid username."""
    if not raw:
        return None
    text = raw.strip()
    m = _PROFILE_URL_RE.search(text)
    if m:
        candidate = m.group(1).strip().lstrip("@")
    else:
        candidate = text.lstrip("@").strip().strip("/")
    if not candidate:
        return None
    if candidate.lower() in _RESERVED_PATHS:
        return None
    if not _USERNAME_RE.match(candidate):
        return None
    return candidate.lower()


def normalize_search_query(raw: str) -> str:
    """Clean and bound a user search query."""
    cleaned = re.sub(r"\s+", " ", (raw or "").strip())
    return cleaned[:80]


def _slugify_hashtag(query: str) -> str:
    """Convert a search query into an Instagram-compatible hashtag slug."""
    q = query.lstrip("#").strip()
    q = re.sub(r"[^\w\u0600-\u06FF]+", "", q, flags=re.UNICODE)
    return q.lower()[:60]


def format_count(n: int | None) -> str:
    if not n or n <= 0:
        return ""
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def _clean_caption(text: str | None, max_len: int = 75) -> str:
    if not text:
        return ""
    flat = re.sub(r"\s+", " ", text).strip()
    if len(flat) > max_len:
        return flat[: max_len - 1].rstrip() + "…"
    return flat


# =========================================================
# Per-User Search Rate Limiter (Redis + Local Fallback)
# =========================================================


async def check_ig_search_rate_limit(user_id: str | int) -> tuple[bool, int]:
    """
    Check if a user is allowed to perform an Instagram search.
    Returns (allowed, retry_after_sec).
    """
    uid = str(user_id)
    redis = get_async_redis()
    if redis is not None:
        try:
            key = f"bale:ig:search_rl:{uid}"
            count = int(
                await redis.eval(_USER_RATE_LUA, 1, key, IG_SEARCH_USER_WINDOW_SEC)
            )
            if count <= IG_SEARCH_USER_MAX_PER_MIN:
                return True, 0
            ttl = await redis.ttl(key)
            return False, max(1, int(ttl) if ttl and ttl > 0 else IG_SEARCH_USER_WINDOW_SEC)
        except Exception as e:
            mark_redis_failure(e)
            logger.debug("Redis IG rate limit error, falling back to local: %s", e)

    now = time.monotonic()
    cutoff = now - IG_SEARCH_USER_WINDOW_SEC
    timestamps = [t for t in _local_user_rate.get(uid, []) if t > cutoff]
    if len(timestamps) >= IG_SEARCH_USER_MAX_PER_MIN:
        retry = max(1, int(IG_SEARCH_USER_WINDOW_SEC - (now - timestamps[0])))
        _local_user_rate[uid] = timestamps
        _local_user_rate.move_to_end(uid)
        return False, retry

    timestamps.append(now)
    _local_user_rate[uid] = timestamps
    _local_user_rate.move_to_end(uid)

    if len(_local_user_rate) > 5000:
        for _ in range(128):
            _, ts = next(iter(_local_user_rate.items()))
            if not ts or ts[-1] < cutoff:
                _local_user_rate.popitem(last=False)
            else:
                break
        while len(_local_user_rate) > 4500:
            _local_user_rate.popitem(last=False)

    return True, 0


# =========================================================
# Cookie Pool Loader & Circuit Breaker
# =========================================================


def _get_cookie_file_paths() -> list[str]:
    pool_env = (os.getenv("IG_COOKIE_FILES") or "").strip()
    if pool_env:
        paths = [p.strip() for p in pool_env.split(",") if p.strip()]
        if paths:
            return paths
    return [DEFAULT_COOKIES_FILE]


def _parse_netscape_cookies(path: str) -> _CookieBundle | None:
    if not os.path.isfile(path):
        return None
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None

    cached = _cookie_cache.get(path)
    if cached is not None and cached.mtime == mtime:
        return cached

    cookies: dict[str, str] = {}
    pw_cookies: list[dict[str, Any]] = []
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if not line or (line.startswith("#") and not line.startswith("#HttpOnly_")):
                    continue
                http_only = line.startswith("#HttpOnly_")
                if http_only:
                    line = line[len("#HttpOnly_"):]
                parts = line.split("\t") if "\t" in line else line.split()
                if len(parts) < 7:
                    continue
                domain, _, cpath, secure, _exp, name, value = parts[:7]
                if "instagram.com" not in domain.lower():
                    continue
                name = name.strip()
                value = value.strip()
                cookies[name] = value
                pw_cookies.append(
                    {
                        "name": name,
                        "value": value,
                        "domain": domain.strip(),
                        "path": cpath.strip() or "/",
                        "httpOnly": http_only,
                        "secure": secure.strip().upper() == "TRUE",
                    }
                )
    except OSError as e:
        logger.warning("Failed reading IG cookie file %s: %s", path, e)
        return None

    if not cookies:
        return None

    cookie_header = "; ".join(f"{k}={v}" for k, v in cookies.items())
    bundle = _CookieBundle(
        path=path,
        mtime=mtime,
        cookie_header=cookie_header,
        csrftoken=cookies.get("csrftoken", ""),
        has_session=bool(cookies.get("sessionid")),
        pw_cookies=pw_cookies,
        cooldown_until=cached.cooldown_until if cached else 0.0,
        cooldown_reason=cached.cooldown_reason if cached else "",
    )
    _cookie_cache[path] = bundle
    return bundle


def _acquire_cookie_bundle() -> _CookieBundle:
    """
    Select an available (non-cooled-down) cookie bundle using round-robin.
    Falls back to anonymous mode if no cookie file with sessionid exists.
    """
    global _cookie_rr_index, _no_cookie_warned
    paths = _get_cookie_file_paths()
    bundles: list[_CookieBundle] = []
    missing_paths: list[str] = []
    no_session_paths: list[str] = []

    for p in paths:
        if not os.path.isfile(p):
            missing_paths.append(os.path.abspath(p))
            continue
        b = _parse_netscape_cookies(p)
        if b is not None and b.has_session:
            bundles.append(b)
        else:
            no_session_paths.append(os.path.abspath(p))

    now = time.monotonic()

    if not bundles:
        if not _no_cookie_warned:
            _no_cookie_warned = True
            logger.warning(
                "[IG Search] No authenticated IG cookie found (missing=%s, no_sessionid=%s). "
                "Falling back to anonymous mode.",
                missing_paths,
                no_session_paths,
            )
        if _anon_bundle.cooldown_until > now:
            if _anon_bundle.cooldown_reason == "auth":
                raise IGAuthError(
                    "اینستاگرام برای این جستجو نیاز به فایل کوکی معتبر (insta_cookies.txt با sessionid) دارد."
                )
            raise IGRateLimitError(
                "اینستاگرام موقتاً محدودیت درخواست اعمال کرده است. چند دقیقه بعد تلاش کنید."
            )
        return _anon_bundle

    n = len(bundles)
    for offset in range(n):
        idx = (_cookie_rr_index + offset) % n
        candidate = bundles[idx]
        if candidate.cooldown_until <= now:
            _cookie_rr_index = (idx + 1) % n
            return candidate

    soonest = min(bundles, key=lambda b: b.cooldown_until)
    if soonest.cooldown_reason == "auth":
        raise IGAuthError("نشست اینستاگرام نیاز به بررسی یا تمدید کوکی دارد.")
    raise IGRateLimitError("اینستاگرام موقتاً محدودیت درخواست اعمال کرده است. چند دقیقه بعد تلاش کنید.")


def _trip_bundle_cooldown(bundle: _CookieBundle, reason: str, duration_sec: float) -> None:
    bundle.cooldown_until = time.monotonic() + duration_sec
    bundle.cooldown_reason = reason
    logger.warning(
        "[IG Search] Circuit breaker tripped (%s) for %s for %.0fs",
        reason,
        bundle.path,
        duration_sec,
    )


async def _pace_ig_api() -> None:
    global _ig_last_request_ts
    async with _ig_pace_lock:
        now = time.monotonic()
        jitter = random.uniform(0.05, 0.35)
        wait = (IG_API_MIN_INTERVAL_SEC + jitter) - (now - _ig_last_request_ts)
        if wait > 0:
            await asyncio.sleep(wait)
        _ig_last_request_ts = time.monotonic()


# =========================================================
# Media & Profile Parsers (GraphQL + V1 + DOM Fallback)
# =========================================================


def _parse_graphql_node(node: dict[str, Any], default_owner: str = "") -> dict[str, Any] | None:
    shortcode = node.get("shortcode") or node.get("code")
    if not shortcode:
        return None

    is_video = bool(node.get("is_video"))
    typename = str(node.get("__typename") or "")
    product_type = str(node.get("product_type") or "").lower()
    media_type = node.get("media_type")

    if product_type == "clips" or (is_video and typename == "GraphVideo") or (media_type == 2 and product_type == "clips"):
        media_kind = "reel"
        url = f"https://www.instagram.com/reel/{shortcode}/"
    elif typename == "GraphSidecar" or media_type == 8:
        media_kind = "carousel"
        url = f"https://www.instagram.com/p/{shortcode}/"
    elif is_video or media_type == 2:
        media_kind = "video"
        url = f"https://www.instagram.com/p/{shortcode}/"
    else:
        media_kind = "photo"
        url = f"https://www.instagram.com/p/{shortcode}/"

    caption_text = ""
    cap_obj = node.get("caption")
    if isinstance(cap_obj, dict):
        caption_text = cap_obj.get("text") or ""
    elif isinstance(cap_obj, str):
        caption_text = cap_obj
    else:
        edges = (node.get("edge_media_to_caption") or {}).get("edges") or []
        if edges and isinstance(edges[0], dict):
            caption_text = (edges[0].get("node") or {}).get("text") or ""

    likes = (
        node.get("like_count")
        or (node.get("edge_liked_by") or {}).get("count")
        or (node.get("edge_media_preview_like") or {}).get("count")
        or 0
    )
    views = (
        node.get("play_count")
        or node.get("view_count")
        or node.get("video_view_count")
        or node.get("video_play_count")
        or 0
    )
    owner = (
        (node.get("user") or {}).get("username")
        or (node.get("owner") or {}).get("username")
        or default_owner
    )

    # Extract direct CDN URLs & full carousel slides (for instant photo/carousel downloads & video fallback)
    image_url = ""
    candidates = (node.get("image_versions2") or {}).get("candidates") or []
    if candidates and isinstance(candidates[0], dict):
        image_url = str(candidates[0].get("url") or "")
    if not image_url:
        image_url = str(node.get("display_url") or "")

    video_url = ""
    v_versions = node.get("video_versions") or []
    if v_versions and isinstance(v_versions[0], dict):
        video_url = str(v_versions[0].get("url") or "")
    if not video_url:
        video_url = str(node.get("video_url") or "")

    carousel_items: list[dict[str, str]] = []
    raw_carousel = node.get("carousel_media") or []
    if isinstance(raw_carousel, list) and raw_carousel:
        for slide in raw_carousel[:15]:
            if not isinstance(slide, dict):
                continue
            s_vid = ""
            sv = slide.get("video_versions") or []
            if sv and isinstance(sv[0], dict):
                s_vid = str(sv[0].get("url") or "")
            s_img = ""
            sc = (slide.get("image_versions2") or {}).get("candidates") or []
            if sc and isinstance(sc[0], dict):
                s_img = str(sc[0].get("url") or "")
            if s_vid or s_img:
                s_kind = "video" if (s_vid or slide.get("media_type") == 2) else "photo"
                carousel_items.append(
                    {"media_kind": s_kind, "video_url": s_vid, "image_url": s_img}
                )
    else:
        sidecar_edges = (node.get("edge_sidecar_to_children") or {}).get("edges") or []
        for edge in sidecar_edges[:15]:
            s_node = edge.get("node") if isinstance(edge, dict) else None
            if not isinstance(s_node, dict):
                continue
            s_vid = str(s_node.get("video_url") or "")
            s_img = str(s_node.get("display_url") or "")
            if s_vid or s_img:
                s_kind = "video" if (s_vid or s_node.get("is_video")) else "photo"
                carousel_items.append(
                    {"media_kind": s_kind, "video_url": s_vid, "image_url": s_img}
                )

    if not image_url and carousel_items:
        image_url = carousel_items[0].get("image_url") or ""

    return {
        "id": str(shortcode),
        "url": url,
        "media_kind": media_kind,
        "owner": str(owner),
        "title": _clean_caption(caption_text) or (f"ریلز @{owner}" if media_kind == "reel" else f"پست @{owner}"),
        "likes": int(likes or 0),
        "views": int(views or 0),
        "taken_at": int(node.get("taken_at") or node.get("taken_at_timestamp") or 0),
        "image_url": image_url,
        "video_url": video_url,
        "carousel_items": carousel_items,
    }


def _parse_v1_media(media: dict[str, Any], default_owner: str = "") -> dict[str, Any] | None:
    if not isinstance(media, dict):
        return None
    if "media" in media and isinstance(media["media"], dict):
        media = media["media"]
    return _parse_graphql_node(media, default_owner=default_owner)


def _extract_medias_from_sections(sections: list[Any], limit: int, seen: set[str]) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    if not isinstance(sections, list):
        return results

    def _add(m: dict[str, Any] | None) -> None:
        if not m or m["id"] in seen:
            return
        seen.add(m["id"])
        results.append(m)

    for sec in sections:
        if len(results) >= limit:
            break
        if not isinstance(sec, dict):
            continue
        lc = sec.get("layout_content") or {}
        for key in ("medias", "fill_items"):
            for entry in lc.get(key) or []:
                if len(results) >= limit:
                    break
                _add(_parse_v1_media(entry))

        one_by_two = lc.get("one_by_two_item") or {}
        for entry in (one_by_two.get("clips") or {}).get("items") or []:
            if len(results) >= limit:
                break
            _add(_parse_v1_media(entry))

        two_by_two = lc.get("two_by_two_item") or {}
        ch_media = (two_by_two.get("channel") or {}).get("media")
        if ch_media and len(results) < limit:
            _add(_parse_v1_media(ch_media))

    return results


def _walk_graphql_payload(
    obj: Any,
    items: list[dict[str, Any]],
    seen: set[str],
    profile_meta: dict[str, Any],
    *,
    default_owner: str = "",
    target_username: str | None = None,
    limit: int = 12,
    depth: int = 0,
) -> None:
    """Recursively extract media objects and optional profile metadata from /api/graphql JSON."""
    if depth > 12:
        return

    if isinstance(obj, dict):
        # Capture target profile metadata (including HD avatar & bio) when present
        if target_username and isinstance(obj.get("username"), str):
            uname = obj["username"].lower()
            if uname == target_username and (
                "follower_count" in obj
                or "is_private" in obj
                or "full_name" in obj
                or "hd_profile_pic_url_info" in obj
                or "profile_pic_url_hd" in obj
                or "profile_pic_url" in obj
            ):
                if obj.get("full_name"):
                    profile_meta["full_name"] = str(obj["full_name"])
                if obj.get("biography") is not None and not profile_meta.get("bio"):
                    profile_meta["bio"] = str(obj.get("biography") or "").strip()
                if obj.get("follower_count") is not None:
                    profile_meta["followers"] = int(obj["follower_count"] or 0)
                elif isinstance(obj.get("edge_followed_by"), dict):
                    profile_meta["followers"] = int(obj["edge_followed_by"].get("count") or 0)
                if obj.get("following_count") is not None:
                    profile_meta["following"] = int(obj["following_count"] or 0)
                if obj.get("media_count") is not None:
                    profile_meta["media_count"] = int(obj["media_count"] or 0)
                if "is_private" in obj:
                    profile_meta["is_private"] = bool(obj["is_private"])
                if "is_verified" in obj:
                    profile_meta["is_verified"] = bool(obj["is_verified"])

                # Prefer highest-resolution avatar URL
                hd_info = obj.get("hd_profile_pic_url_info")
                hd_url = (
                    (hd_info.get("url") if isinstance(hd_info, dict) else None)
                    or obj.get("profile_pic_url_hd")
                )
                if hd_url:
                    profile_meta["avatar_url"] = str(hd_url)
                elif obj.get("profile_pic_url") and not profile_meta.get("avatar_url"):
                    profile_meta["avatar_url"] = str(obj["profile_pic_url"])

                profile_meta["found_user"] = True

        # Capture media object
        if len(items) < limit and ("code" in obj or "shortcode" in obj) and (
            "media_type" in obj
            or "caption" in obj
            or "like_count" in obj
            or "edge_media_to_caption" in obj
            or "product_type" in obj
        ):
            parsed = _parse_graphql_node(obj, default_owner=default_owner)
            if parsed and parsed["id"] not in seen:
                seen.add(parsed["id"])
                items.append(parsed)
            return

        for v in obj.values():
            if isinstance(v, (dict, list)):
                _walk_graphql_payload(
                    v,
                    items,
                    seen,
                    profile_meta,
                    default_owner=default_owner,
                    target_username=target_username,
                    limit=limit,
                    depth=depth + 1,
                )
    elif isinstance(obj, list):
        for v in obj:
            if isinstance(v, (dict, list)):
                _walk_graphql_payload(
                    v,
                    items,
                    seen,
                    profile_meta,
                    default_owner=default_owner,
                    target_username=target_username,
                    limit=limit,
                    depth=depth + 1,
                )


# =========================================================
# Shared Playwright Page Loader with GraphQL Interception
# =========================================================


async def _browse_instagram_and_collect(
    url: str,
    *,
    limit: int = 10,
    default_owner: str = "",
    target_username: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """
    Open an Instagram page in a lightweight Playwright context (shared browser),
    block heavy assets, intercept `/api/graphql` media payloads, and fall back to DOM links.
    """
    bundle = _acquire_cookie_bundle()
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    profile_meta: dict[str, Any] = {}
    enough_event = asyncio.Event()
    auth_tripped = False
    rate_tripped = False

    async with _IG_API_SEMAPHORE:
        async with heavy_chromium_semaphore:
            await _pace_ig_api()
            manager = get_browser_manager()
            context = None
            page = None
            try:
                context = await manager.new_context(user_agent=_IG_USER_AGENT)
                if bundle.pw_cookies:
                    await context.add_cookies(bundle.pw_cookies)

                page = await context.new_page()

                async def _block_heavy(route):
                    try:
                        if route.request.resource_type in _BLOCKED_RESOURCE_TYPES:
                            await route.abort()
                        else:
                            await route.continue_()
                    except Exception:
                        pass

                await page.route("**/*", _block_heavy)

                async def _handle_response(resp):
                    nonlocal rate_tripped
                    try:
                        rurl = resp.url
                        if "/api/graphql" not in rurl and "/api/v1/" not in rurl:
                            return
                        if resp.status == 429:
                            rate_tripped = True
                            return
                        if resp.status != 200:
                            return
                        data = await resp.json()
                        if not isinstance(data, dict):
                            return
                        _walk_graphql_payload(
                            data,
                            items,
                            seen,
                            profile_meta,
                            default_owner=default_owner,
                            target_username=target_username,
                            limit=limit,
                        )
                        if len(items) >= limit:
                            enough_event.set()
                    except Exception:
                        pass

                page.on("response", lambda resp: asyncio.create_task(_handle_response(resp)))

                await page.goto(url, wait_until="domcontentloaded", timeout=IG_PAGE_TIMEOUT_MS)

                # Wait until GraphQL yields enough items or timeout elapses
                try:
                    await asyncio.wait_for(enough_event.wait(), timeout=IG_GQL_WAIT_SEC)
                except asyncio.TimeoutError:
                    pass

                final_url = (page.url or "").lower()
                if "/accounts/login" in final_url or "/challenge" in final_url:
                    auth_tripped = True
                else:
                    # DOM fallback if GraphQL gave fewer items than limit
                    if len(items) < limit:
                        try:
                            dom_links = await page.eval_on_selector_all(
                                "a[href*='/p/'], a[href*='/reel/']",
                                "els => els.slice(0, 24).map(e => ({href: e.getAttribute('href') || '', alt: (e.querySelector('img') || {}).alt || ''}))",
                            )
                            for entry in dom_links or []:
                                if len(items) >= limit:
                                    break
                                href = entry.get("href") or ""
                                m = _POST_HREF_RE.search(href)
                                if not m:
                                    continue
                                kind_raw, code = m.group(1).lower(), m.group(2)
                                if code in seen:
                                    continue
                                seen.add(code)
                                media_kind = "reel" if kind_raw == "reel" else "photo"
                                full_url = f"https://www.instagram.com/{kind_raw}/{code}/"
                                alt_text = _clean_caption(entry.get("alt"))
                                items.append(
                                    {
                                        "id": code,
                                        "url": full_url,
                                        "media_kind": media_kind,
                                        "owner": default_owner,
                                        "title": alt_text or (f"ریلز {code}" if media_kind == "reel" else f"پست {code}"),
                                        "likes": 0,
                                        "views": 0,
                                        "taken_at": 0,
                                    }
                                )
                        except Exception:
                            pass

                    # Check page text for private / not-found hints when items is empty
                    if not items and target_username:
                        try:
                            body_text = (await page.inner_text("body"))[:1500].lower()
                            if "this account is private" in body_text or "این حساب خصوصی است" in body_text:
                                profile_meta["is_private"] = True
                            elif (
                                "sorry, this page isn't available" in body_text
                                or "page isn't available" in body_text
                                or "profile isn't available" in body_text
                            ):
                                profile_meta["not_found"] = True
                        except Exception:
                            pass
            finally:
                if page is not None:
                    try:
                        await page.close()
                    except Exception:
                        pass
                if context is not None:
                    try:
                        await context.close()
                    except Exception:
                        pass

    if auth_tripped:
        _trip_bundle_cooldown(bundle, "auth", IG_CIRCUIT_AUTH_COOLDOWN_SEC)
        raise IGAuthError("کوکی اینستاگرام منقضی شده یا نیاز به تأیید (Login/Challenge) دارد.")

    if rate_tripped and not items:
        _trip_bundle_cooldown(bundle, "rate_limit", IG_CIRCUIT_429_COOLDOWN_SEC)
        raise IGRateLimitError("محدودیت موقت اینستاگرام (429). لطفاً چند دقیقه بعد تلاش کنید.")

    return items[:limit], profile_meta


# =========================================================
# Feature 1: Username Search (Latest Posts & Reels)
# =========================================================


async def _fetch_profile_posts_uncached(username: str, limit: int) -> dict[str, Any]:
    url = f"https://www.instagram.com/{username}/"
    items, meta = await _browse_instagram_and_collect(
        url,
        limit=limit,
        default_owner=username,
        target_username=username,
    )

    if meta.get("not_found") and not items:
        raise IGNotFoundError(f"پیج @{username} پیدا نشد.")

    if meta.get("is_private") and not items:
        raise IGPrivateProfileError(f"پیج @{username} خصوصی (Private) است و پست‌های آن قابل مشاهده نیست.")

    if not items and not meta.get("found_user"):
        raise IGNotFoundError(f"پیج @{username} پیدا نشد یا پستی برای نمایش وجود ندارد.")

    return {
        "username": username,
        "full_name": meta.get("full_name") or username,
        "bio": meta.get("bio") or "",
        "avatar_url": meta.get("avatar_url") or "",
        "followers": int(meta.get("followers") or 0),
        "is_private": bool(meta.get("is_private", False)),
        "items": items[:limit],
    }


async def get_instagram_user_posts(username_raw: str, limit: int = 10) -> dict[str, Any]:
    """
    Public entry point for username lookup.
    Uses L2 Redis cache + negative cache + singleflight deduplication.
    """
    username = extract_instagram_username(username_raw)
    if not username:
        raise IGNotFoundError("نام کاربری وارد شده نامعتبر است.")

    limit = max(1, min(int(limit), 12))
    cache_key = f"ig:profile:v3:{username}:{limit}"
    neg_key = f"ig:profile:neg:v2:{username}"

    cached = await cache_get(cache_key)
    if isinstance(cached, dict) and "items" in cached:
        return cached

    neg = await cache_get(neg_key)
    if isinstance(neg, dict):
        reason = neg.get("reason")
        if reason == "private":
            raise IGPrivateProfileError(f"پیج @{username} خصوصی (Private) است.")
        if reason == "not_found":
            raise IGNotFoundError(f"پیج @{username} پیدا نشد.")

    existing_task = _inflight_profiles.get(cache_key)
    if existing_task is not None and not existing_task.done():
        return await asyncio.shield(existing_task)

    async def _run() -> dict[str, Any]:
        try:
            res = await _fetch_profile_posts_uncached(username, limit)
            await cache_set(cache_key, res, ttl_sec=IG_PROFILE_CACHE_TTL)
            return res
        except IGPrivateProfileError:
            await cache_set(neg_key, {"reason": "private"}, ttl_sec=IG_NEGATIVE_CACHE_TTL)
            raise
        except IGNotFoundError:
            await cache_set(neg_key, {"reason": "not_found"}, ttl_sec=IG_NEGATIVE_CACHE_TTL)
            raise

    task = asyncio.create_task(_run())
    _inflight_profiles[cache_key] = task
    try:
        return await task
    finally:
        if _inflight_profiles.get(cache_key) is task:
            _inflight_profiles.pop(cache_key, None)


# =========================================================
# Feature 2: Global Search (Reels & Posts)
# =========================================================


async def _search_global_uncached(query: str, limit: int) -> list[dict[str, Any]]:
    encoded_q = urllib.parse.quote(query)
    url = f"https://www.instagram.com/explore/search/keyword/?q={encoded_q}"
    items, _ = await _browse_instagram_and_collect(url, limit=limit)

    # Fallback to hashtag page if keyword search returned empty
    if not items:
        slug = _slugify_hashtag(query)
        if slug:
            tag_url = f"https://www.instagram.com/explore/tags/{urllib.parse.quote(slug)}/"
            items, _ = await _browse_instagram_and_collect(tag_url, limit=limit)

    # Prioritize reels/videos when engagement is comparable
    items.sort(
        key=lambda x: (
            1 if x.get("media_kind") in ("reel", "video") else 0,
            x.get("views", 0),
            x.get("likes", 0),
        ),
        reverse=True,
    )
    return items[:limit]


async def search_instagram_global(query_raw: str, limit: int = 10) -> list[dict[str, Any]]:
    """
    Public entry point for global Instagram Reels & Posts search.
    Uses L2 Redis cache + singleflight deduplication + circuit breaker.
    """
    query = normalize_search_query(query_raw)
    if not query:
        return []

    limit = max(1, min(int(limit), 10))
    norm_key = query.lower()
    cache_key = f"ig:search:v3:{norm_key}:{limit}"

    cached = await cache_get(cache_key)
    if isinstance(cached, list):
        return cached

    existing_task = _inflight_searches.get(cache_key)
    if existing_task is not None and not existing_task.done():
        return await asyncio.shield(existing_task)

    async def _run() -> list[dict[str, Any]]:
        items = await _search_global_uncached(query, limit)
        ttl = IG_SEARCH_CACHE_TTL if items else IG_NEGATIVE_CACHE_TTL
        await cache_set(cache_key, items, ttl_sec=ttl)
        return items

    task = asyncio.create_task(_run())
    _inflight_searches[cache_key] = task
    try:
        return await task
    finally:
        if _inflight_searches.get(cache_key) is task:
            _inflight_searches.pop(cache_key, None)


# =========================================================
# Feature 3: Stories & HD Profile Avatar
# =========================================================


def _extract_stories_from_payload(
    obj: Any,
    stories: list[dict[str, Any]],
    seen: set[str],
    profile_meta: dict[str, Any],
    *,
    target_username: str,
    limit: int = 15,
    depth: int = 0,
) -> None:
    """Recursively extract active story items and HD profile metadata from IG GraphQL/REST payloads."""
    if depth > 12:
        return

    if isinstance(obj, dict):
        # Capture profile info (HD avatar, bio, followers, is_private)
        if isinstance(obj.get("username"), str) and obj["username"].lower() == target_username:
            if obj.get("full_name"):
                profile_meta["full_name"] = str(obj["full_name"])
            if obj.get("biography") is not None and not profile_meta.get("bio"):
                profile_meta["bio"] = str(obj.get("biography") or "").strip()
            if obj.get("follower_count") is not None:
                profile_meta["followers"] = int(obj["follower_count"] or 0)
            if "is_private" in obj:
                profile_meta["is_private"] = bool(obj["is_private"])
            hd_info = obj.get("hd_profile_pic_url_info")
            hd_url = (
                (hd_info.get("url") if isinstance(hd_info, dict) else None)
                or obj.get("profile_pic_url_hd")
            )
            if hd_url:
                profile_meta["avatar_url"] = str(hd_url)
            elif obj.get("profile_pic_url") and not profile_meta.get("avatar_url"):
                profile_meta["avatar_url"] = str(obj["profile_pic_url"])
            profile_meta["found_user"] = True

        # Detect story reels container: {"user": {...}, "items": [...]}
        raw_items = obj.get("items")
        if isinstance(raw_items, list) and raw_items and len(stories) < limit:
            owner_obj = obj.get("user")
            owner_uname = (
                str(owner_obj.get("username") or "").lower()
                if isinstance(owner_obj, dict)
                else ""
            )
            # Only collect story items belonging to target_username (avoid trays of other users)
            if not owner_uname or owner_uname == target_username:
                for st in raw_items:
                    if len(stories) >= limit:
                        break
                    if not isinstance(st, dict):
                        continue
                    # Story items have expiring_at or (pk/id + image_versions2/video_versions without shortcode)
                    if not (st.get("expiring_at") or st.get("video_versions") or st.get("image_versions2")):
                        continue
                    sid = str(st.get("pk") or st.get("id") or "")
                    if not sid or sid in seen:
                        continue
                    st_owner = (
                        str((st.get("user") or {}).get("username") or "").lower()
                        if isinstance(st.get("user"), dict)
                        else owner_uname
                    )
                    if st_owner and st_owner != target_username:
                        continue

                    v_versions = st.get("video_versions") or []
                    video_url = (
                        str(v_versions[0].get("url") or "")
                        if v_versions and isinstance(v_versions[0], dict)
                        else ""
                    )
                    candidates = (st.get("image_versions2") or {}).get("candidates") or []
                    image_url = (
                        str(candidates[0].get("url") or "")
                        if candidates and isinstance(candidates[0], dict)
                        else ""
                    )
                    if not video_url and not image_url:
                        continue

                    media_kind = "video" if (video_url or st.get("media_type") == 2) else "photo"
                    seen.add(sid)
                    stories.append(
                        {
                            "id": sid,
                            "media_kind": media_kind,
                            "video_url": video_url,
                            "image_url": image_url,
                            "taken_at": int(st.get("taken_at") or 0),
                            "url": f"https://www.instagram.com/stories/{target_username}/{sid.split('_')[0]}/",
                        }
                    )

        for v in obj.values():
            if isinstance(v, (dict, list)):
                _extract_stories_from_payload(
                    v,
                    stories,
                    seen,
                    profile_meta,
                    target_username=target_username,
                    limit=limit,
                    depth=depth + 1,
                )
    elif isinstance(obj, list):
        for v in obj:
            if isinstance(v, (dict, list)):
                _extract_stories_from_payload(
                    v,
                    stories,
                    seen,
                    profile_meta,
                    target_username=target_username,
                    limit=limit,
                    depth=depth + 1,
                )


async def _fetch_user_stories_and_avatar_uncached(username: str, limit: int = 15) -> dict[str, Any]:
    """
    Open /stories/{username}/ in shared Playwright browser to intercept active stories + HD avatar.
    If no active stories exist (redirect to profile) or avatar wasn't captured, also reads profile metadata.
    """
    bundle = _acquire_cookie_bundle()
    stories: list[dict[str, Any]] = []
    seen: set[str] = set()
    profile_meta: dict[str, Any] = {}
    got_stories_event = asyncio.Event()
    auth_tripped = False
    rate_tripped = False

    async with _IG_API_SEMAPHORE:
        async with heavy_chromium_semaphore:
            await _pace_ig_api()
            manager = get_browser_manager()
            context = None
            page = None
            try:
                context = await manager.new_context(user_agent=_IG_USER_AGENT)
                if bundle.pw_cookies:
                    await context.add_cookies(bundle.pw_cookies)

                page = await context.new_page()

                async def _block_heavy(route):
                    try:
                        if route.request.resource_type in _BLOCKED_RESOURCE_TYPES:
                            await route.abort()
                        else:
                            await route.continue_()
                    except Exception:
                        pass

                await page.route("**/*", _block_heavy)

                async def _on_resp(resp):
                    nonlocal rate_tripped
                    try:
                        rurl = resp.url
                        if "/api/graphql" not in rurl and "/api/v1/" not in rurl:
                            return
                        if resp.status == 429:
                            rate_tripped = True
                            return
                        if resp.status != 200:
                            return
                        data = await resp.json()
                        if not isinstance(data, dict):
                            return
                        before = len(stories)
                        _extract_stories_from_payload(
                            data,
                            stories,
                            seen,
                            profile_meta,
                            target_username=username,
                            limit=limit,
                        )
                        if len(stories) > before and len(stories) >= 1:
                            got_stories_event.set()
                    except Exception:
                        pass

                page.on("response", lambda resp: asyncio.create_task(_on_resp(resp)))

                # 1) Load profile page first to reliably get HD avatar, bio, followers & privacy status
                await page.goto(
                    f"https://www.instagram.com/{username}/",
                    wait_until="domcontentloaded",
                    timeout=IG_PAGE_TIMEOUT_MS,
                )
                await page.wait_for_timeout(2200)

                final_url = (page.url or "").lower()
                if "/accounts/login" in final_url or "/challenge" in final_url:
                    auth_tripped = True
                else:
                    if not profile_meta.get("found_user"):
                        try:
                            body_text = (await page.inner_text("body"))[:1500].lower()
                            if "this account is private" in body_text or "این حساب خصوصی است" in body_text:
                                profile_meta["is_private"] = True
                            elif (
                                "sorry, this page isn't available" in body_text
                                or "page isn't available" in body_text
                            ):
                                profile_meta["not_found"] = True
                        except Exception:
                            pass

                    # 2) If public & exists, navigate to /stories/{username}/ in the SAME context (fast!)
                    if not profile_meta.get("not_found") and not profile_meta.get("is_private"):
                        try:
                            await page.goto(
                                f"https://www.instagram.com/stories/{username}/",
                                wait_until="domcontentloaded",
                                timeout=IG_PAGE_TIMEOUT_MS,
                            )
                            try:
                                await asyncio.wait_for(got_stories_event.wait(), timeout=5.0)
                                # Small grace window for all story items in the response to settle
                                await page.wait_for_timeout(600)
                            except asyncio.TimeoutError:
                                pass
                        except Exception as e:
                            logger.debug("[IG Stories] Story page load note for %s: %s", username, e)
            finally:
                if page is not None:
                    try:
                        await page.close()
                    except Exception:
                        pass
                if context is not None:
                    try:
                        await context.close()
                    except Exception:
                        pass

    if auth_tripped:
        _trip_bundle_cooldown(bundle, "auth", IG_CIRCUIT_AUTH_COOLDOWN_SEC)
        raise IGAuthError("کوکی اینستاگرام منقضی شده یا نیاز به تأیید دارد.")

    if rate_tripped and not profile_meta.get("found_user") and not stories:
        _trip_bundle_cooldown(bundle, "rate_limit", IG_CIRCUIT_429_COOLDOWN_SEC)
        raise IGRateLimitError("محدودیت موقت اینستاگرام (429). لطفاً چند دقیقه بعد تلاش کنید.")

    if profile_meta.get("not_found") and not profile_meta.get("found_user"):
        raise IGNotFoundError(f"پیج @{username} پیدا نشد.")

    if not profile_meta.get("found_user") and not stories:
        raise IGNotFoundError(f"پیج @{username} پیدا نشد.")

    return {
        "username": username,
        "full_name": profile_meta.get("full_name") or username,
        "bio": profile_meta.get("bio") or "",
        "avatar_url": profile_meta.get("avatar_url") or "",
        "followers": int(profile_meta.get("followers") or 0),
        "is_private": bool(profile_meta.get("is_private", False)),
        "stories": stories[:limit],
    }


async def get_instagram_user_stories(username_raw: str, limit: int = 15) -> dict[str, Any]:
    """
    Fetch HD profile avatar, bio, and active 24h stories for a username.
    Uses L2 Redis cache (5 min) + singleflight deduplication.
    """
    username = extract_instagram_username(username_raw)
    if not username:
        raise IGNotFoundError("نام کاربری وارد شده نامعتبر است.")

    limit = max(1, min(int(limit), 15))
    cache_key = f"ig:stories:v1:{username}:{limit}"
    neg_key = f"ig:profile:neg:v2:{username}"

    cached = await cache_get(cache_key)
    if isinstance(cached, dict) and "stories" in cached:
        return cached

    neg = await cache_get(neg_key)
    if isinstance(neg, dict) and neg.get("reason") == "not_found":
        raise IGNotFoundError(f"پیج @{username} پیدا نشد.")

    existing_task = _inflight_stories.get(cache_key)
    if existing_task is not None and not existing_task.done():
        return await asyncio.shield(existing_task)

    async def _run() -> dict[str, Any]:
        try:
            res = await _fetch_user_stories_and_avatar_uncached(username, limit=limit)
            await cache_set(cache_key, res, ttl_sec=IG_STORIES_CACHE_TTL)
            return res
        except IGNotFoundError:
            await cache_set(neg_key, {"reason": "not_found"}, ttl_sec=IG_NEGATIVE_CACHE_TTL)
            raise

    task = asyncio.create_task(_run())
    _inflight_stories[cache_key] = task
    try:
        return await task
    finally:
        if _inflight_stories.get(cache_key) is task:
            _inflight_stories.pop(cache_key, None)


# =========================================================
# Feature 4: Full Carousel Resolver (for direct /p/ links)
# =========================================================


async def resolve_instagram_post_slides(post_url: str) -> list[dict[str, str]]:
    """
    Resolve all slides (photos & videos) for an Instagram post/carousel URL via GraphQL interception.
    Cached in Redis for 30 min with singleflight deduplication.
    """
    m = _POST_HREF_RE.search(post_url or "")
    if not m:
        return []
    shortcode = m.group(2)
    cache_key = f"ig:carousel:v1:{shortcode}"

    cached = await cache_get(cache_key)
    if isinstance(cached, list):
        return cached

    existing_task = _inflight_carousels.get(cache_key)
    if existing_task is not None and not existing_task.done():
        return await asyncio.shield(existing_task)

    async def _run() -> list[dict[str, str]]:
        canonical_url = f"https://www.instagram.com/p/{shortcode}/"
        items, _ = await _browse_instagram_and_collect(canonical_url, limit=3)
        slides: list[dict[str, str]] = []
        for item in items:
            if item.get("id") == shortcode:
                if item.get("carousel_items"):
                    slides = item["carousel_items"]
                elif item.get("video_url") or item.get("image_url"):
                    slides = [
                        {
                            "media_kind": "video" if item.get("video_url") else "photo",
                            "video_url": item.get("video_url") or "",
                            "image_url": item.get("image_url") or "",
                        }
                    ]
                break
        await cache_set(
            cache_key,
            slides,
            ttl_sec=IG_CAROUSEL_CACHE_TTL if slides else IG_NEGATIVE_CACHE_TTL,
        )
        return slides

    task = asyncio.create_task(_run())
    _inflight_carousels[cache_key] = task
    try:
        return await task
    finally:
        if _inflight_carousels.get(cache_key) is task:
            _inflight_carousels.pop(cache_key, None)
