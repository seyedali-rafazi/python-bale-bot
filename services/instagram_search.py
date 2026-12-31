# services/instagram_search.py
"""
High-scale Instagram Username (Latest Posts/Reels) & Global Search Service.

Production best practices built-in:
- Netscape cookie file parsing with mtime caching + optional multi-cookie pool rotation (IG_COOKIE_FILES).
- L2 Redis cache (services.cache_service) with negative caching for missing/private profiles.
- Singleflight / in-flight request coalescing so concurrent users searching the same query hit IG once.
- Global concurrency semaphore + human-like pacing with jitter.
- Circuit breaker on HTTP 429 / 401 / checkpoint_required / login_required to protect cookie accounts.
- Per-user sliding/fixed-window rate limiting backed by Redis (with local LRU fallback).
- Shared aiohttp connection pool (services.http_client) + optional proxy (IG_PROXY) + yt-dlp fallback.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import time
import urllib.parse
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

import aiohttp
from dotenv import load_dotenv

from services.cache_service import cache_get, cache_set
from services.http_client import get_http_session
from services.redis_client import get_async_redis, mark_redis_failure

load_dotenv()
logger = logging.getLogger(__name__)

# =========================================================
# Configuration (tunable via .env for high-volume scale)
# =========================================================
DEFAULT_COOKIES_FILE = os.getenv("IG_COOKIES_FILE", "insta_cookies.txt")
IG_API_MAX_CONCURRENT = max(1, int(os.getenv("IG_API_MAX_CONCURRENT", "2")))
IG_API_MIN_INTERVAL_SEC = max(0.3, float(os.getenv("IG_API_MIN_INTERVAL_SEC", "1.2")))
IG_API_TIMEOUT_SEC = max(5.0, float(os.getenv("IG_API_TIMEOUT_SEC", "15.0")))

IG_PROFILE_CACHE_TTL = max(60, int(os.getenv("IG_PROFILE_CACHE_TTL", "900")))       # 15 min
IG_SEARCH_CACHE_TTL = max(60, int(os.getenv("IG_SEARCH_CACHE_TTL", "1200")))        # 20 min
IG_NEGATIVE_CACHE_TTL = max(30, int(os.getenv("IG_NEGATIVE_CACHE_TTL", "120")))     # 2 min

IG_CIRCUIT_429_COOLDOWN_SEC = max(30.0, float(os.getenv("IG_CIRCUIT_429_COOLDOWN_SEC", "180")))
IG_CIRCUIT_AUTH_COOLDOWN_SEC = max(60.0, float(os.getenv("IG_CIRCUIT_AUTH_COOLDOWN_SEC", "300")))

IG_SEARCH_USER_MAX_PER_MIN = max(1, int(os.getenv("IG_SEARCH_USER_MAX_PER_MIN", "4")))
IG_SEARCH_USER_WINDOW_SEC = max(10, int(os.getenv("IG_SEARCH_USER_WINDOW_SEC", "60")))

_IG_WEB_APP_ID = "936619743392459"
_IG_ASBD_ID = "129477"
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
_RESERVED_PATHS = frozenset(
    {"p", "reel", "reels", "stories", "explore", "accounts", "direct", "tv", "tags"}
)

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

# Per-cookie-file circuit breaker & mtime cache
@dataclass
class _CookieBundle:
    path: str
    mtime: float
    cookie_header: str
    csrftoken: str
    has_session: bool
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
# Helpers: Proxy, Normalization, Formatting
# =========================================================


def _get_ig_proxy() -> str | None:
    proxy = (
        os.getenv("IG_PROXY")
        or os.getenv("HTTPS_PROXY")
        or os.getenv("HTTP_PROXY")
        or ""
    ).strip()
    if proxy and proxy.startswith(("http://", "https://")):
        return proxy
    return None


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
    # Keep unicode letters/digits/underscore; remove spaces & punctuation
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
            k, ts = next(iter(_local_user_rate.items()))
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
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if not line or (line.startswith("#") and not line.startswith("#HttpOnly_")):
                    continue
                if line.startswith("#HttpOnly_"):
                    line = line[len("#HttpOnly_"):]
                parts = line.split("\t") if "\t" in line else line.split()
                if len(parts) < 7:
                    continue
                domain, _, _, _, _, name, value = parts[:7]
                if "instagram.com" in domain.lower():
                    cookies[name.strip()] = value.strip()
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
        cooldown_until=cached.cooldown_until if cached else 0.0,
        cooldown_reason=cached.cooldown_reason if cached else "",
    )
    _cookie_cache[path] = bundle
    return bundle


def _acquire_cookie_bundle() -> _CookieBundle:
    """
    Select an available (non-cooled-down) cookie bundle using round-robin.
    Falls back to anonymous web requests if no cookie file with sessionid exists.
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
                "Falling back to anonymous mode (rate-limited by Instagram).",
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

    # All cookie accounts are currently in cooldown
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


def _build_ig_headers(bundle: _CookieBundle, referer: str = "https://www.instagram.com/") -> dict[str, str]:
    headers = {
        "User-Agent": _IG_USER_AGENT,
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9,fa;q=0.8",
        "X-IG-App-ID": _IG_WEB_APP_ID,
        "X-ASBD-ID": _IG_ASBD_ID,
        "X-IG-WWW-Claim": "0",
        "X-Requested-With": "XMLHttpRequest",
        "Referer": referer,
        "Origin": "https://www.instagram.com",
    }
    if bundle.cookie_header:
        headers["Cookie"] = bundle.cookie_header
    if bundle.csrftoken:
        headers["X-CSRFToken"] = bundle.csrftoken
    return headers


# =========================================================
# Paced Low-Level HTTP Request to Instagram Web API
# =========================================================


async def _pace_ig_api() -> None:
    global _ig_last_request_ts
    async with _ig_pace_lock:
        now = time.monotonic()
        jitter = random.uniform(0.05, 0.35)
        wait = (IG_API_MIN_INTERVAL_SEC + jitter) - (now - _ig_last_request_ts)
        if wait > 0:
            await asyncio.sleep(wait)
        _ig_last_request_ts = time.monotonic()


async def _ig_api_get_json(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    referer: str = "https://www.instagram.com/",
) -> tuple[int, dict[str, Any] | None]:
    """
    Execute a paced, semaphore-bounded GET request to an Instagram Web API endpoint.
    Automatically handles circuit breaking for 429 / 401 / checkpoint_required / login_required.
    """
    bundle = _acquire_cookie_bundle()
    headers = _build_ig_headers(bundle, referer=referer)
    proxy = _get_ig_proxy()

    async with _IG_API_SEMAPHORE:
        await _pace_ig_api()
        session = await get_http_session()
        kwargs: dict[str, Any] = {
            "headers": headers,
            "params": params,
            "timeout": aiohttp.ClientTimeout(total=IG_API_TIMEOUT_SEC),
            "allow_redirects": False,
        }
        if proxy:
            kwargs["proxy"] = proxy

        try:
            async with session.get(url, **kwargs) as resp:
                status = resp.status
                location = resp.headers.get("Location", "")

                # Redirect to login/challenge page
                if status in (301, 302, 303, 307, 308):
                    if "login" in location.lower() or "challenge" in location.lower():
                        _trip_bundle_cooldown(bundle, "auth", IG_CIRCUIT_AUTH_COOLDOWN_SEC)
                        raise IGAuthError("کوکی اینستاگرام منقضی شده یا نیاز به ورود مجدد دارد.")
                    return status, None

                if status == 429:
                    _trip_bundle_cooldown(bundle, "rate_limit", IG_CIRCUIT_429_COOLDOWN_SEC)
                    raise IGRateLimitError("محدودیت موقت اینستاگرام (429). لطفاً چند دقیقه بعد تلاش کنید.")

                if status in (401, 403):
                    text_body = await resp.text(errors="ignore")
                    lower_body = text_body.lower()
                    if "checkpoint_required" in lower_body or "challenge_required" in lower_body or "login_required" in lower_body:
                        _trip_bundle_cooldown(bundle, "auth", IG_CIRCUIT_AUTH_COOLDOWN_SEC)
                        raise IGAuthError("اکانت کوکی اینستاگرام نیاز به تأیید امنیتی (Checkpoint) دارد.")
                    if "please wait a few minutes" in lower_body or "rate_limit" in lower_body:
                        _trip_bundle_cooldown(bundle, "rate_limit", IG_CIRCUIT_429_COOLDOWN_SEC)
                        raise IGRateLimitError("محدودیت موقت اینستاگرام. لطفاً چند دقیقه بعد تلاش کنید.")
                    return status, None

                if status == 404:
                    return 404, None

                raw_text = await resp.text(errors="ignore")
                if not raw_text:
                    return status, None

                try:
                    data = json.loads(raw_text)
                except ValueError:
                    if "login" in raw_text[:600].lower():
                        _trip_bundle_cooldown(bundle, "auth", IG_CIRCUIT_AUTH_COOLDOWN_SEC)
                        raise IGAuthError("کوکی اینستاگرام منقضی شده است.")
                    return status, None

                if isinstance(data, dict):
                    msg = str(data.get("message") or "").lower()
                    if data.get("require_login") or "login_required" in msg or "checkpoint_required" in msg:
                        _trip_bundle_cooldown(bundle, "auth", IG_CIRCUIT_AUTH_COOLDOWN_SEC)
                        raise IGAuthError("کوکی اینستاگرام نیاز به تمدید دارد.")
                    if "please wait a few minutes" in msg:
                        _trip_bundle_cooldown(bundle, "rate_limit", IG_CIRCUIT_429_COOLDOWN_SEC)
                        raise IGRateLimitError("محدودیت موقت اینستاگرام. لطفاً چند دقیقه بعد تلاش کنید.")

                return status, data if isinstance(data, dict) else None

        except (IGSearchError, asyncio.CancelledError):
            raise
        except asyncio.TimeoutError:
            logger.warning("[IG Search] Request timed out: %s", url)
            return 408, None
        except Exception as e:
            logger.warning("[IG Search] HTTP error for %s: %s", url, e)
            return 0, None


# =========================================================
# Media Item Parsers (GraphQL nodes & V1 REST media dicts)
# =========================================================


def _parse_graphql_node(node: dict[str, Any], default_owner: str = "") -> dict[str, Any] | None:
    shortcode = node.get("shortcode") or node.get("code")
    if not shortcode:
        return None

    is_video = bool(node.get("is_video"))
    typename = str(node.get("__typename") or "")
    product_type = str(node.get("product_type") or "").lower()

    if product_type == "clips" or (is_video and typename == "GraphVideo"):
        media_kind = "reel"
        url = f"https://www.instagram.com/reel/{shortcode}/"
    elif typename == "GraphSidecar":
        media_kind = "carousel"
        url = f"https://www.instagram.com/p/{shortcode}/"
    elif is_video:
        media_kind = "video"
        url = f"https://www.instagram.com/p/{shortcode}/"
    else:
        media_kind = "photo"
        url = f"https://www.instagram.com/p/{shortcode}/"

    caption_text = ""
    edges = (node.get("edge_media_to_caption") or {}).get("edges") or []
    if edges and isinstance(edges[0], dict):
        caption_text = (edges[0].get("node") or {}).get("text") or ""

    likes = (
        (node.get("edge_liked_by") or {}).get("count")
        or (node.get("edge_media_preview_like") or {}).get("count")
        or 0
    )
    views = node.get("video_view_count") or node.get("video_play_count") or 0
    owner = (node.get("owner") or {}).get("username") or default_owner

    return {
        "id": str(shortcode),
        "url": url,
        "media_kind": media_kind,
        "owner": str(owner),
        "title": _clean_caption(caption_text) or (f"ریلز @{owner}" if media_kind == "reel" else f"پست @{owner}"),
        "likes": int(likes or 0),
        "views": int(views or 0),
        "taken_at": int(node.get("taken_at_timestamp") or 0),
    }


def _parse_v1_media(media: dict[str, Any], default_owner: str = "") -> dict[str, Any] | None:
    if not isinstance(media, dict):
        return None
    # Sometimes wrapped inside {"media": {...}}
    if "media" in media and isinstance(media["media"], dict):
        media = media["media"]

    shortcode = media.get("code") or media.get("shortcode")
    if not shortcode:
        return None

    media_type = media.get("media_type")  # 1=photo, 2=video/reel, 8=carousel
    product_type = str(media.get("product_type") or "").lower()

    if product_type == "clips" or media_type == 2:
        media_kind = "reel" if product_type == "clips" else "video"
        url = f"https://www.instagram.com/reel/{shortcode}/" if media_kind == "reel" else f"https://www.instagram.com/p/{shortcode}/"
    elif media_type == 8:
        media_kind = "carousel"
        url = f"https://www.instagram.com/p/{shortcode}/"
    else:
        media_kind = "photo"
        url = f"https://www.instagram.com/p/{shortcode}/"

    cap_obj = media.get("caption")
    caption_text = cap_obj.get("text") if isinstance(cap_obj, dict) else (cap_obj if isinstance(cap_obj, str) else "")

    owner = (media.get("user") or {}).get("username") or default_owner
    likes = media.get("like_count") or 0
    views = media.get("play_count") or media.get("view_count") or 0

    return {
        "id": str(shortcode),
        "url": url,
        "media_kind": media_kind,
        "owner": str(owner),
        "title": _clean_caption(caption_text) or (f"ریلز @{owner}" if media_kind == "reel" else f"پست @{owner}"),
        "likes": int(likes or 0),
        "views": int(views or 0),
        "taken_at": int(media.get("taken_at") or 0),
    }


def _extract_medias_from_sections(sections: list[Any], limit: int, seen: set[str]) -> list[dict[str, Any]]:
    """Extract normalized media dicts from Instagram layout_content sections (top_serp / tags/web_info)."""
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

        # Common shapes: medias, fill_items, one_by_two_item.clips.items, two_by_two_item.channel.media
        for key in ("medias", "fill_items"):
            for entry in lc.get(key) or []:
                if len(results) >= limit:
                    break
                _add(_parse_v1_media(entry))

        one_by_two = lc.get("one_by_two_item") or {}
        clips_items = (one_by_two.get("clips") or {}).get("items") or []
        for entry in clips_items:
            if len(results) >= limit:
                break
            _add(_parse_v1_media(entry))

        two_by_two = lc.get("two_by_two_item") or {}
        ch_media = (two_by_two.get("channel") or {}).get("media")
        if ch_media and len(results) < limit:
            _add(_parse_v1_media(ch_media))

    return results


# =========================================================
# Feature 1: Username Search (Latest Posts & Reels)
# =========================================================


async def _fetch_profile_posts_uncached(username: str, limit: int) -> dict[str, Any]:
    """Fetch profile metadata + latest posts/reels via web_profile_info (single request)."""
    url = "https://www.instagram.com/api/v1/users/web_profile_info/"
    status, data = await _ig_api_get_json(
        url,
        params={"username": username},
        referer=f"https://www.instagram.com/{username}/",
    )

    if status == 404:
        raise IGNotFoundError(f"پیج @{username} پیدا نشد.")

    user_obj = (data or {}).get("data", {}).get("user") if isinstance(data, dict) else None
    if not user_obj:
        if status == 200:
            raise IGNotFoundError(f"پیج @{username} پیدا نشد.")
        raise IGSearchError("دریافت اطلاعات پیج از اینستاگرام ناموفق بود.")

    is_private = bool(user_obj.get("is_private"))
    full_name = str(user_obj.get("full_name") or username)
    followers = int(((user_obj.get("edge_followed_by") or {}).get("count")) or 0)
    resolved_username = str(user_obj.get("username") or username)

    seen: set[str] = set()
    items: list[dict[str, Any]] = []

    # Timeline posts + reels
    timeline_edges = ((user_obj.get("edge_owner_to_timeline_media") or {}).get("edges")) or []
    for edge in timeline_edges:
        if len(items) >= limit:
            break
        node = edge.get("node") if isinstance(edge, dict) else None
        if not node:
            continue
        parsed = _parse_graphql_node(node, default_owner=resolved_username)
        if parsed and parsed["id"] not in seen:
            seen.add(parsed["id"])
            items.append(parsed)

    # Also check felix/video timeline if fewer than limit
    if len(items) < limit:
        video_edges = ((user_obj.get("edge_felix_video_timeline") or {}).get("edges")) or []
        for edge in video_edges:
            if len(items) >= limit:
                break
            node = edge.get("node") if isinstance(edge, dict) else None
            if not node:
                continue
            parsed = _parse_graphql_node(node, default_owner=resolved_username)
            if parsed and parsed["id"] not in seen:
                seen.add(parsed["id"])
                items.append(parsed)

    if is_private and not items:
        raise IGPrivateProfileError(f"پیج @{resolved_username} خصوصی (Private) است و پست‌های آن قابل مشاهده نیست.")

    return {
        "username": resolved_username,
        "full_name": full_name,
        "followers": followers,
        "is_private": is_private,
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
    cache_key = f"ig:profile:v1:{username}:{limit}"
    neg_key = f"ig:profile:neg:v1:{username}"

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

    # Singleflight coalescing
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


async def _search_via_top_serp(query: str, limit: int, seen: set[str]) -> list[dict[str, Any]]:
    """Primary global search: Instagram's own web SERP for keyword Reels & Posts."""
    url = "https://www.instagram.com/api/v1/fbsearch/web/top_serp/"
    params = {
        "enable_metadata": "true",
        "query": query,
    }
    status, data = await _ig_api_get_json(
        url,
        params=params,
        referer=f"https://www.instagram.com/explore/search/keyword/?q={urllib.parse.quote(query)}",
    )
    if status != 200 or not isinstance(data, dict):
        return []

    media_grid = data.get("media_grid") or {}
    sections = media_grid.get("sections") or []
    return _extract_medias_from_sections(sections, limit, seen)


async def _search_via_hashtag(tag: str, limit: int, seen: set[str]) -> list[dict[str, Any]]:
    """Secondary global search: Instagram hashtag web_info (top + recent reels/posts)."""
    if not tag:
        return []
    url = "https://www.instagram.com/api/v1/tags/web_info/"
    status, data = await _ig_api_get_json(
        url,
        params={"tag_name": tag},
        referer=f"https://www.instagram.com/explore/tags/{urllib.parse.quote(tag)}/",
    )
    if status != 200 or not isinstance(data, dict):
        return []

    tag_data = data.get("data") or data
    results: list[dict[str, Any]] = []

    for bucket in ("top", "recent"):
        if len(results) >= limit:
            break
        sections = (tag_data.get(bucket) or {}).get("sections") or []
        chunk = _extract_medias_from_sections(sections, limit - len(results), seen)
        results.extend(chunk)

    return results


async def _search_via_topsearch_accounts(query: str, limit: int, seen: set[str]) -> list[dict[str, Any]]:
    """
    Tertiary fallback: Instagram blended topsearch -> pick top matching hashtag or public account
    and pull their latest reels/posts. Keeps upstream calls tightly capped (max 2 extra calls).
    """
    url = "https://www.instagram.com/api/v1/web/search/topsearch/"
    params = {
        "context": "blended",
        "query": query,
        "include_reel": "true",
    }
    status, data = await _ig_api_get_json(url, params=params)
    if status != 200 or not isinstance(data, dict):
        return []

    results: list[dict[str, Any]] = []

    # 1) Try top matched hashtag if available
    hashtags = data.get("hashtags") or []
    for h_entry in hashtags[:1]:
        if len(results) >= limit:
            break
        tag_name = ((h_entry.get("hashtag") or {}).get("name") or "").strip()
        if tag_name:
            tag_items = await _search_via_hashtag(tag_name, limit - len(results), seen)
            results.extend(tag_items)

    # 2) If still short, pull latest posts from top 1-2 matching public users
    if len(results) < limit:
        users = data.get("users") or []
        checked_users = 0
        for u_entry in users:
            if len(results) >= limit or checked_users >= 2:
                break
            u = u_entry.get("user") or {}
            uname = (u.get("username") or "").strip()
            if not uname or u.get("is_private"):
                continue
            checked_users += 1
            try:
                profile = await get_instagram_user_posts(uname, limit=min(6, limit - len(results)))
                for item in profile.get("items") or []:
                    if item["id"] not in seen and len(results) < limit:
                        seen.add(item["id"])
                        results.append(item)
            except IGSearchError:
                continue

    return results


async def _search_global_uncached(query: str, limit: int) -> list[dict[str, Any]]:
    seen: set[str] = set()
    results: list[dict[str, Any]] = []

    # 1. Direct Instagram global keyword SERP (Reels + Posts in 1 request)
    serp_items = await _search_via_top_serp(query, limit, seen)
    results.extend(serp_items)

    # 2. If insufficient, try hashtag web_info directly
    if len(results) < limit:
        slug = _slugify_hashtag(query)
        if slug:
            tag_items = await _search_via_hashtag(slug, limit - len(results), seen)
            results.extend(tag_items)

    # 3. If still very few results, fallback to topsearch (matched hashtags / top public pages)
    if len(results) < max(3, limit // 2):
        fallback_items = await _search_via_topsearch_accounts(query, limit - len(results), seen)
        results.extend(fallback_items)

    # Prioritize reels/videos slightly when engagement is comparable, while keeping order natural
    results.sort(
        key=lambda x: (1 if x.get("media_kind") in ("reel", "video") else 0, x.get("views", 0), x.get("likes", 0)),
        reverse=True,
    )
    return results[:limit]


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
    cache_key = f"ig:search:v1:{norm_key}:{limit}"

    cached = await cache_get(cache_key)
    if isinstance(cached, list):
        return cached

    existing_task = _inflight_searches.get(cache_key)
    if existing_task is not None and not existing_task.done():
        return await asyncio.shield(existing_task)

    async def _run() -> list[dict[str, Any]]:
        items = await _search_global_uncached(query, limit)
        # Cache non-empty results for full TTL; cache empty results briefly to avoid repeated hammering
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
