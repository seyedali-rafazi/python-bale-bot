# services/soundcloud.py
"""
High-scale async SoundCloud Service:
- Link resolution (tracks, remixes, playlists, albums, secret links, short links `on.soundcloud.com` / `snd.sc`, user profiles)
- Fast track & remix search + playlist/album search
- High-speed hybrid downloading:
  1. Direct progressive MP3 streaming via SoundCloud api-v2 transcodings (zero subprocesses)
  2. Direct HLS download via ffmpeg (zero re-encode for HLS MP3)
  3. Automatic `yt-dlp` fallback for maximum resilience
- Full ID3 metadata & 500x500 cover artwork embedding (stream-copy, zero re-encode)
- Go+ (30s preview / SNIP) detection so handlers can offer YouTube Music full-track fallback
- High-concurrency engineering:
  - Shared aiohttp connection pool + automatic `client_id` extraction/caching/self-healing
  - L2 Redis cache + negative caching
  - Singleflight / in-flight request coalescing (prevents thundering herd)
  - Bounded global semaphores (API, downloads, batch ZIP) + 429 circuit breaker
  - Per-user sliding-window Redis rate limiter (with bounded local fallback)
  - Hard file-size guards & guaranteed temp-file cleanup
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import glob
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import time
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
import uuid
import zipfile

import aiohttp
from dotenv import load_dotenv

from core.task_utils import remove_file_async
from services.cache_service import cache_get, cache_set
from services.http_client import get_http_session
from services.redis_client import get_async_redis, mark_redis_failure
from services.youtube import (
    async_download_youtube_audio,
    get_base_search_cmd,
    get_ytdlp_executable,
)
from services.zip_utils import build_zip_and_split

load_dotenv()
logger = logging.getLogger(__name__)

# =========================================================
# Configuration (tunable via .env for high-volume scale)
# =========================================================

DOWNLOAD_DIR = os.getenv("SOUNDCLOUD_DOWNLOAD_DIR", "sc_downloads")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

SOUNDCLOUD_PROXY = (os.getenv("SOUNDCLOUD_PROXY") or "").strip() or None
SOUNDCLOUD_COOKIE_FILE = (os.getenv("SOUNDCLOUD_COOKIE_FILE") or "").strip() or None
_ENV_CLIENT_ID = (os.getenv("SOUNDCLOUD_CLIENT_ID") or "").strip() or None

SOUNDCLOUD_API_MAX_CONCURRENT = max(1, int(os.getenv("SOUNDCLOUD_API_MAX_CONCURRENT", "8")))
SOUNDCLOUD_DOWNLOAD_MAX_CONCURRENT = max(1, int(os.getenv("SOUNDCLOUD_DOWNLOAD_MAX_CONCURRENT", "5")))
SOUNDCLOUD_ZIP_MAX_CONCURRENT = max(1, int(os.getenv("SOUNDCLOUD_ZIP_MAX_CONCURRENT", "2")))
SOUNDCLOUD_HTTP_TIMEOUT_SEC = max(5.0, float(os.getenv("SOUNDCLOUD_HTTP_TIMEOUT_SEC", "18.0")))
SOUNDCLOUD_DL_TIMEOUT_SEC = max(30.0, float(os.getenv("SOUNDCLOUD_DL_TIMEOUT_SEC", "180.0")))
SOUNDCLOUD_MAX_BYTES = int(os.getenv("SOUNDCLOUD_MAX_BYTES", str(250 * 1024 * 1024)))
SOUNDCLOUD_MAX_PLAYLIST_TRACKS = max(5, int(os.getenv("SOUNDCLOUD_MAX_PLAYLIST_TRACKS", "100")))
SOUNDCLOUD_ZIP_MAX_TRACKS = max(1, int(os.getenv("SOUNDCLOUD_ZIP_MAX_TRACKS", "25")))
SOUNDCLOUD_ZIP_MAX_TOTAL_BYTES = int(
    os.getenv("SOUNDCLOUD_ZIP_MAX_TOTAL_BYTES", str(350 * 1024 * 1024))
)

SOUNDCLOUD_CLIENT_ID_TTL = max(600, int(os.getenv("SOUNDCLOUD_CLIENT_ID_TTL", str(12 * 3600))))
SOUNDCLOUD_RESOLVE_CACHE_TTL = max(60, int(os.getenv("SOUNDCLOUD_RESOLVE_CACHE_TTL", "1200")))
SOUNDCLOUD_SEARCH_CACHE_TTL = max(60, int(os.getenv("SOUNDCLOUD_SEARCH_CACHE_TTL", "600")))
SOUNDCLOUD_NEGATIVE_CACHE_TTL = max(30, int(os.getenv("SOUNDCLOUD_NEGATIVE_CACHE_TTL", "120")))
SOUNDCLOUD_CIRCUIT_429_COOLDOWN_SEC = max(
    15.0, float(os.getenv("SOUNDCLOUD_CIRCUIT_429_COOLDOWN_SEC", "60.0"))
)

SOUNDCLOUD_USER_MAX_PER_MIN = max(1, int(os.getenv("SOUNDCLOUD_USER_MAX_PER_MIN", "12")))
SOUNDCLOUD_USER_WINDOW_SEC = max(10, int(os.getenv("SOUNDCLOUD_USER_WINDOW_SEC", "60")))

_API_V2_BASE = "https://api-v2.soundcloud.com"
_DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/132.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/javascript, */*; q=0.1",
    "Accept-Language": "en-US,en;q=0.9",
    "Origin": "https://soundcloud.com",
    "Referer": "https://soundcloud.com/",
}

_SC_MAIN_HOSTS = frozenset({"soundcloud.com", "www.soundcloud.com", "m.soundcloud.com"})
_SC_SHORT_HOSTS = frozenset({"on.soundcloud.com", "snd.sc", "www.snd.sc"})
_SC_ALL_HOSTS = _SC_MAIN_HOSTS | _SC_SHORT_HOSTS

_RESERVED_PATHS = frozenset(
    {
        "discover",
        "stream",
        "feed",
        "upload",
        "you",
        "settings",
        "search",
        "signin",
        "signup",
        "login",
        "pro",
        "go",
        "terms-of-use",
        "pages",
        "jobs",
        "imprint",
        "mobile",
        "charts",
        "messages",
        "notifications",
        "people",
        "stations",
        "logout",
    }
)

_URL_IN_TEXT_RE = re.compile(
    r"(?:https?://)?(?:(?:www|m|on)\.)?(?:soundcloud\.com|snd\.sc)/[^\s<>'\"`]+",
    re.IGNORECASE,
)
_SCRIPT_SRC_RE = re.compile(
    r'<script[^>]+src=["\'](https://a-v2\.sndcdn\.com/assets/[^"\']+\.js)["\']',
    re.IGNORECASE,
)
_CLIENT_ID_PATTERNS = (
    re.compile(r'client_id\s*:\s*["\']([A-Za-z0-9]{20,64})["\']'),
    re.compile(r'client_id=([A-Za-z0-9]{20,64})'),
)
_TRAILING_PUNCT = ".,;:!?)»]}\"'،؛"

# Concurrency primitives & state
_api_semaphore = asyncio.Semaphore(SOUNDCLOUD_API_MAX_CONCURRENT)
_download_semaphore = asyncio.Semaphore(SOUNDCLOUD_DOWNLOAD_MAX_CONCURRENT)
_zip_semaphore = asyncio.Semaphore(SOUNDCLOUD_ZIP_MAX_CONCURRENT)
_client_id_lock = asyncio.Lock()

_cached_client_id: str | None = _ENV_CLIENT_ID
_cached_client_id_exp: float = float("inf") if _ENV_CLIENT_ID else 0.0
_circuit_open_until: float = 0.0

_inflight_requests: dict[str, asyncio.Task] = {}
_local_user_rl: OrderedDict[str, list[float]] = OrderedDict()
_LOCAL_RL_MAX_USERS = 8000

_USER_RL_LUA = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local max_req = tonumber(ARGV[3])
local member = ARGV[4]
redis.call("ZREMRANGEBYSCORE", key, 0, now - window)
local count = redis.call("ZCARD", key)
if count >= max_req then
    return 0
end
redis.call("ZADD", key, now, member)
redis.call("EXPIRE", key, math.ceil(window) + 5)
return 1
"""


# =========================================================
# Exceptions
# =========================================================


class SoundCloudError(Exception):
    """Base error for SoundCloud operations."""


class SoundCloudNotFoundError(SoundCloudError):
    """Track, playlist, album, or user was not found or is private."""


class SoundCloudRateLimitError(SoundCloudError):
    """Rate limit or circuit-breaker cooldown active."""


class SoundCloudTooLargeError(SoundCloudError):
    """Audio file exceeds configured maximum size."""


class SoundCloudGeoBlockedError(SoundCloudError):
    """Track is unavailable or blocked in the server region."""


class SoundCloudDrmError(SoundCloudError):
    """Track is DRM-encrypted on SoundCloud and no fallback audio was found."""


# =========================================================
# Formatting & URL Helpers
# =========================================================


def format_duration(seconds: int | float | None) -> str:
    if seconds is None or seconds < 0:
        return "00:00"
    total = int(round(seconds))
    hrs, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def format_count(value: int | float | None) -> str:
    if value is None:
        return ""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return ""
    if n < 0:
        return ""
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def get_hd_artwork_url(artwork_url: str | None, fallback_avatar: str | None = None) -> str | None:
    raw = (artwork_url or fallback_avatar or "").strip()
    if not raw:
        return None
    if "-large." in raw:
        return raw.replace("-large.", "-t500x500.")
    if "-t300x300." in raw:
        return raw.replace("-t300x300.", "-t500x500.")
    return raw


def make_safe_filename(title: str, artist: str = "", max_len: int = 80) -> str:
    clean_title = (title or "").strip()
    clean_artist = (artist or "").strip()
    if clean_artist and clean_title and not clean_title.lower().startswith(clean_artist.lower()):
        raw = f"{clean_artist} - {clean_title}"
    else:
        raw = clean_title or clean_artist or "soundcloud_track"
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", raw)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ._")
    if not cleaned:
        cleaned = "soundcloud_track"
    return cleaned[:max_len].rstrip(" ._") or "soundcloud_track"


def extract_soundcloud_url(text: str) -> str | None:
    if not text:
        return None
    m = _URL_IN_TEXT_RE.search(text.strip())
    if not m:
        return None
    raw = m.group(0).strip().rstrip(_TRAILING_PUNCT)
    if not raw.lower().startswith(("http://", "https://")):
        raw = f"https://{raw}"
    try:
        parsed = urlparse(raw)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    if host not in _SC_ALL_HOSTS:
        return None
    path_parts = [p for p in (parsed.path or "").split("/") if p]
    if not path_parts:
        return None
    if host in _SC_MAIN_HOSTS and path_parts[0].lower() in _RESERVED_PATHS:
        return None
    return normalize_soundcloud_url(raw)


def normalize_soundcloud_url(url: str) -> str:
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    if host in ("www.soundcloud.com", "m.soundcloud.com"):
        host = "soundcloud.com"
    elif host == "www.snd.sc":
        host = "snd.sc"

    # Keep only essential query params (secret_token); drop tracking noise (si, utm_*, in, ref)
    kept_params = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() in ("secret_token",)
    ]
    clean_path = re.sub(r"/{2,}", "/", parsed.path or "/").rstrip("/")
    return urlunparse(
        ("https", host, clean_path, "", urlencode(kept_params), "")
    )


def is_soundcloud_url(text: str) -> bool:
    return extract_soundcloud_url(text) is not None


def classify_soundcloud_url(url: str) -> str:
    """Return one of: 'short', 'playlist', 'track', 'user', 'unknown'."""
    norm = extract_soundcloud_url(url)
    if not norm:
        return "unknown"
    parsed = urlparse(norm)
    host = (parsed.hostname or "").lower()
    parts = [p for p in (parsed.path or "").split("/") if p]
    if not parts:
        return "unknown"
    if host in _SC_SHORT_HOSTS:
        return "short"
    if parts[0].lower() in _RESERVED_PATHS:
        return "unknown"
    if len(parts) >= 3 and parts[1].lower() == "sets":
        return "playlist"
    if len(parts) >= 2:
        if parts[1].lower() in ("tracks", "sets", "albums", "popular-tracks", "reposts", "likes"):
            return "user"
        return "track"
    return "user"


def _cache_key(prefix: str, raw: str) -> str:
    digest = hashlib.sha256(raw.strip().lower().encode("utf-8")).hexdigest()[:20]
    return f"sc:{prefix}:{digest}"


# =========================================================
# Singleflight & Per-User Sliding Rate Limiter
# =========================================================


async def _dedup_inflight(key: str, coro_factory: Callable[[], Awaitable[Any]]) -> Any:
    existing = _inflight_requests.get(key)
    if existing is not None and not existing.done():
        return await asyncio.shield(existing)

    task = asyncio.create_task(coro_factory())
    _inflight_requests[key] = task

    def _cleanup(done_task: asyncio.Task) -> None:
        if _inflight_requests.get(key) is done_task:
            _inflight_requests.pop(key, None)
        if not done_task.cancelled():
            try:
                done_task.exception()
            except Exception:
                pass

    task.add_done_callback(_cleanup)
    return await asyncio.shield(task)


async def check_soundcloud_rate_limit(user_id: str | int) -> bool:
    """Sliding-window per-user rate limiter (Redis atomic ZSET with local fallback)."""
    uid = str(user_id)
    now = time.time()
    redis = get_async_redis()
    if redis is not None:
        try:
            key = f"bale:rl:sc:{uid}"
            res = await redis.eval(
                _USER_RL_LUA,
                1,
                key,
                str(now),
                str(SOUNDCLOUD_USER_WINDOW_SEC),
                str(SOUNDCLOUD_USER_MAX_PER_MIN),
                f"{now}:{uuid.uuid4().hex[:8]}",
            )
            return bool(int(res or 0))
        except Exception as e:
            mark_redis_failure(e)
            logger.debug("SoundCloud Redis RL fallback for %s: %s", uid, e)

    # Local bounded fallback
    cutoff = now - SOUNDCLOUD_USER_WINDOW_SEC
    if len(_local_user_rl) >= _LOCAL_RL_MAX_USERS:
        for _ in range(min(256, len(_local_user_rl))):
            k, ts_list = next(iter(_local_user_rl.items()))
            if not ts_list or ts_list[-1] < cutoff:
                _local_user_rl.popitem(last=False)
            else:
                break
        while len(_local_user_rl) >= _LOCAL_RL_MAX_USERS:
            _local_user_rl.popitem(last=False)

    timestamps = [t for t in _local_user_rl.get(uid, []) if t >= cutoff]
    if len(timestamps) >= SOUNDCLOUD_USER_MAX_PER_MIN:
        _local_user_rl[uid] = timestamps
        _local_user_rl.move_to_end(uid)
        return False
    timestamps.append(now)
    _local_user_rl[uid] = timestamps
    _local_user_rl.move_to_end(uid)
    return True


# =========================================================
# HTTP & Client-ID Management
# =========================================================


def _req_kwargs(timeout_sec: float | None = None) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "headers": _DEFAULT_HEADERS,
        "timeout": aiohttp.ClientTimeout(total=timeout_sec or SOUNDCLOUD_HTTP_TIMEOUT_SEC),
    }
    if SOUNDCLOUD_PROXY:
        kwargs["proxy"] = SOUNDCLOUD_PROXY
    return kwargs


async def _fetch_client_id_from_web() -> str | None:
    session = await get_http_session()
    async with session.get("https://soundcloud.com", **_req_kwargs(15.0)) as resp:
        if resp.status != 200:
            logger.warning("SoundCloud homepage returned HTTP %s", resp.status)
            return None
        html_text = await resp.text(errors="replace")

    script_urls = _SCRIPT_SRC_RE.findall(html_text)
    if not script_urls:
        logger.warning("SoundCloud homepage had no asset script URLs")
        return None

    # App bundles containing client_id are almost always among the last scripts
    for script_url in reversed(script_urls[-10:]):
        try:
            async with session.get(script_url, **_req_kwargs(15.0)) as js_resp:
                if js_resp.status != 200:
                    continue
                js_text = await js_resp.text(errors="replace")
            for pattern in _CLIENT_ID_PATTERNS:
                m = pattern.search(js_text)
                if m:
                    cid = m.group(1)
                    logger.info("Extracted fresh SoundCloud client_id (%s...)", cid[:6])
                    return cid
        except Exception as e:
            logger.debug("Error scanning SoundCloud JS %s: %s", script_url, e)
            continue

    return None


async def get_client_id(*, force_refresh: bool = False) -> str | None:
    global _cached_client_id, _cached_client_id_exp

    if _ENV_CLIENT_ID and not force_refresh:
        return _ENV_CLIENT_ID

    now = time.monotonic()
    if not force_refresh and _cached_client_id and now < _cached_client_id_exp:
        return _cached_client_id

    async with _client_id_lock:
        now = time.monotonic()
        if not force_refresh and _cached_client_id and now < _cached_client_id_exp:
            return _cached_client_id

        if not force_refresh:
            redis_cid = await cache_get("sc:client_id")
            if isinstance(redis_cid, str) and len(redis_cid) >= 20:
                _cached_client_id = redis_cid
                _cached_client_id_exp = now + min(3600.0, float(SOUNDCLOUD_CLIENT_ID_TTL))
                return _cached_client_id

        fresh = await _fetch_client_id_from_web()
        if fresh:
            _cached_client_id = fresh
            _cached_client_id_exp = time.monotonic() + float(SOUNDCLOUD_CLIENT_ID_TTL)
            await cache_set("sc:client_id", fresh, ttl_sec=SOUNDCLOUD_CLIENT_ID_TTL)
            return fresh

        return _cached_client_id


async def _api_v2_get(
    path: str,
    params: dict[str, Any] | None = None,
    *,
    allow_retry_auth: bool = True,
) -> dict[str, Any] | list[Any] | None:
    global _circuit_open_until

    now = time.monotonic()
    if now < _circuit_open_until:
        raise SoundCloudRateLimitError("SoundCloud circuit breaker is cooling down")

    client_id = await get_client_id()
    if not client_id:
        return None

    query = dict(params or {})
    query["client_id"] = client_id
    url = f"{_API_V2_BASE}{path}"

    session = await get_http_session()
    async with _api_semaphore:
        async with session.get(url, params=query, **_req_kwargs()) as resp:
            if resp.status == 200:
                return await resp.json(content_type=None)

            if resp.status in (401, 403) and allow_retry_auth:
                logger.info("SoundCloud api-v2 HTTP %s; refreshing client_id", resp.status)
                new_cid = await get_client_id(force_refresh=True)
                if new_cid and new_cid != client_id:
                    return await _api_v2_get(path, params, allow_retry_auth=False)
                return None

            if resp.status == 404:
                raise SoundCloudNotFoundError("Resource not found on SoundCloud")

            if resp.status == 429:
                _circuit_open_until = time.monotonic() + SOUNDCLOUD_CIRCUIT_429_COOLDOWN_SEC
                raise SoundCloudRateLimitError("SoundCloud API rate limited (429)")

            logger.warning("SoundCloud api-v2 %s returned HTTP %s", path, resp.status)
            return None


async def expand_short_url(url: str) -> str:
    """Resolve `on.soundcloud.com/...` or `snd.sc/...` short links safely."""
    norm = normalize_soundcloud_url(url)
    parsed = urlparse(norm)
    if (parsed.hostname or "").lower() not in _SC_SHORT_HOSTS:
        return norm

    ckey = _cache_key("short", norm)
    cached = await cache_get(ckey)
    if isinstance(cached, str) and cached:
        return cached

    async def _expand() -> str:
        session = await get_http_session()
        async with _api_semaphore:
            async with session.get(
                norm,
                allow_redirects=True,
                **_req_kwargs(12.0),
            ) as resp:
                final_url = str(resp.url)
        final_host = (urlparse(final_url).hostname or "").lower()
        if final_host not in _SC_ALL_HOSTS:
            raise SoundCloudNotFoundError("Short link did not resolve to SoundCloud")
        expanded = normalize_soundcloud_url(final_url)
        await cache_set(ckey, expanded, ttl_sec=SOUNDCLOUD_RESOLVE_CACHE_TTL)
        return expanded

    return await _dedup_inflight(ckey, _expand)


# =========================================================
# Normalization Helpers (API v2 & yt-dlp)
# =========================================================


def _normalize_transcodings(raw_track: dict[str, Any]) -> list[dict[str, Any]]:
    media = raw_track.get("media") or {}
    transcodings = media.get("transcodings") or []
    result: list[dict[str, Any]] = []
    for tc in transcodings:
        if not isinstance(tc, dict):
            continue
        url = tc.get("url")
        if not url:
            continue
        fmt = tc.get("format") or {}
        result.append(
            {
                "url": url,
                "protocol": str(fmt.get("protocol") or "").lower(),
                "mime_type": str(fmt.get("mime_type") or "").lower(),
                "preset": str(tc.get("preset") or "").lower(),
                "quality": str(tc.get("quality") or "").lower(),
                "snipped": bool(tc.get("snipped")),
            }
        )
    return result


def normalize_api_track(raw: dict[str, Any]) -> dict[str, Any]:
    user = raw.get("user") or {}
    publisher = raw.get("publisher_metadata") or {}
    artist = (
        (publisher.get("artist") or "").strip()
        or (user.get("username") or "").strip()
        or (user.get("full_name") or "").strip()
        or "ناشناس"
    )
    title = (raw.get("title") or "بدون عنوان").strip()
    duration_ms = raw.get("duration") or 0
    full_duration_ms = raw.get("full_duration") or duration_ms
    duration_sec = int(round(duration_ms / 1000.0))
    full_duration_sec = int(round(full_duration_ms / 1000.0))

    policy = str(raw.get("policy") or "").upper()
    monetization = str(raw.get("monetization_model") or "").upper()
    transcodings = _normalize_transcodings(raw)
    all_snipped = bool(transcodings) and all(tc.get("snipped") for tc in transcodings)
    is_drm = bool(transcodings) and all(
        "encrypted" in tc.get("protocol", "") for tc in transcodings
    )
    is_preview = (
        policy == "SNIP"
        or (monetization == "SUB_HIGH_TIER" and duration_sec <= 35 and full_duration_sec > 45)
        or (full_duration_sec > duration_sec + 15 and duration_sec <= 35)
        or all_snipped
    )
    is_blocked = policy == "BLOCK"

    artwork = get_hd_artwork_url(raw.get("artwork_url"), user.get("avatar_url"))
    permalink_url = (raw.get("permalink_url") or "").strip()
    created_raw = (raw.get("display_date") or raw.get("created_at") or "").strip()
    release_year = created_raw[:4] if len(created_raw) >= 4 and created_raw[:4].isdigit() else ""

    return {
        "kind": "track",
        "id": str(raw.get("id") or ""),
        "title": title,
        "artist": artist,
        "username": (user.get("username") or "").strip(),
        "url": permalink_url,
        "duration_sec": duration_sec,
        "full_duration_sec": full_duration_sec,
        "playback_count": int(raw.get("playback_count") or 0),
        "likes_count": int(raw.get("likes_count") or 0),
        "genre": (raw.get("genre") or "").strip(),
        "artwork_url": artwork,
        "release_year": release_year,
        "track_authorization": (raw.get("track_authorization") or "").strip(),
        "is_preview": is_preview,
        "is_blocked": is_blocked,
        "is_drm": is_drm,
        "transcodings": transcodings,
    }


def _normalize_ytdlp_track(entry: dict[str, Any]) -> dict[str, Any]:
    title = (entry.get("title") or "بدون عنوان").strip()
    artist = (entry.get("uploader") or entry.get("artist") or "ناشناس").strip()
    url = (entry.get("webpage_url") or entry.get("url") or "").strip()
    duration_sec = int(round(entry.get("duration") or 0))
    artwork = get_hd_artwork_url(entry.get("thumbnail"))
    return {
        "kind": "track",
        "id": str(entry.get("id") or ""),
        "title": title,
        "artist": artist,
        "username": artist,
        "url": url,
        "duration_sec": duration_sec,
        "full_duration_sec": duration_sec,
        "playback_count": int(entry.get("view_count") or 0),
        "likes_count": int(entry.get("like_count") or 0),
        "genre": (entry.get("genre") or "").strip(),
        "artwork_url": artwork,
        "release_year": str(entry.get("upload_date") or "")[:4],
        "track_authorization": "",
        "is_preview": False,
        "is_blocked": False,
        "is_drm": False,
        "transcodings": [],
    }


def normalize_api_set(raw: dict[str, Any], hydrated_tracks: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    user = raw.get("user") or {}
    artist = (user.get("username") or user.get("full_name") or "ناشناس").strip()
    title = (raw.get("title") or "بدون عنوان").strip()
    is_album = bool(raw.get("is_album")) or str(raw.get("set_type") or "").lower() in (
        "album",
        "ep",
        "single",
        "compilation",
    )
    artwork = get_hd_artwork_url(raw.get("artwork_url"), user.get("avatar_url"))
    if not artwork and hydrated_tracks:
        for tr in hydrated_tracks:
            if tr.get("artwork_url"):
                artwork = tr["artwork_url"]
                break

    tracks = hydrated_tracks if hydrated_tracks is not None else []
    track_count = int(raw.get("track_count") or len(tracks))
    duration_sec = int(round((raw.get("duration") or 0) / 1000.0))

    return {
        "kind": "playlist",
        "id": str(raw.get("id") or ""),
        "title": title,
        "artist": artist,
        "url": (raw.get("permalink_url") or "").strip(),
        "is_album": is_album,
        "set_type": (raw.get("set_type") or ("album" if is_album else "playlist")).strip(),
        "track_count": track_count,
        "duration_sec": duration_sec,
        "likes_count": int(raw.get("likes_count") or 0),
        "genre": (raw.get("genre") or "").strip(),
        "artwork_url": artwork,
        "tracks": tracks,
    }


async def _hydrate_playlist_tracks(raw_tracks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """SoundCloud returns full objects for the first ~5 tracks and `{id: ...}` stubs for the rest."""
    if not raw_tracks:
        return []

    limited = raw_tracks[:SOUNDCLOUD_MAX_PLAYLIST_TRACKS]
    ordered_ids: list[str] = []
    hydrated_by_id: dict[str, dict[str, Any]] = {}
    missing_ids: list[str] = []

    for item in limited:
        if not isinstance(item, dict):
            continue
        tid = str(item.get("id") or "")
        if not tid:
            continue
        ordered_ids.append(tid)
        if item.get("title") and item.get("permalink_url"):
            hydrated_by_id[tid] = normalize_api_track(item)
        else:
            missing_ids.append(tid)

    # Fetch missing stub tracks in batches of 50 (SoundCloud API max batch size)
    for idx in range(0, len(missing_ids), 50):
        batch = missing_ids[idx : idx + 50]
        try:
            data = await _api_v2_get("/tracks", {"ids": ",".join(batch)})
            if isinstance(data, list):
                for raw_tr in data:
                    if isinstance(raw_tr, dict) and raw_tr.get("id"):
                        norm = normalize_api_track(raw_tr)
                        hydrated_by_id[norm["id"]] = norm
        except Exception as e:
            logger.warning("Failed hydrating SoundCloud track batch: %s", e)

    return [hydrated_by_id[tid] for tid in ordered_ids if tid in hydrated_by_id]


# =========================================================
# Async Subprocess Runner (yt-dlp / ffmpeg)
# =========================================================


async def _run_subprocess(cmd: list[str], *, timeout_sec: float = 60.0) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
        return (
            proc.returncode if proc.returncode is not None else -1,
            out_b.decode("utf-8", errors="replace") if out_b else "",
            err_b.decode("utf-8", errors="replace") if err_b else "",
        )
    except asyncio.TimeoutError:
        try:
            proc.kill()
            await proc.wait()
        except Exception:
            pass
        return -1, "", f"Process timed out after {timeout_sec}s"
    except asyncio.CancelledError:
        try:
            proc.kill()
            await proc.wait()
        except Exception:
            pass
        raise


def _base_ytdlp_cmd() -> list[str]:
    cmd = list(get_ytdlp_executable())
    cmd.extend(["--socket-timeout", "20", "--no-warnings"])
    if SOUNDCLOUD_PROXY:
        cmd.extend(["--proxy", SOUNDCLOUD_PROXY])
    if SOUNDCLOUD_COOKIE_FILE and os.path.exists(SOUNDCLOUD_COOKIE_FILE):
        cmd.extend(["--cookies", SOUNDCLOUD_COOKIE_FILE])
    return cmd


async def _ytdlp_resolve_fallback(url: str) -> dict[str, Any] | None:
    cmd = _base_ytdlp_cmd()
    cmd.extend(["--dump-single-json", "--flat-playlist", url])
    async with _api_semaphore:
        rc, out, err = await _run_subprocess(cmd, timeout_sec=45.0)
    if rc != 0 or not out.strip():
        logger.warning("yt-dlp SoundCloud resolve fallback failed: %s", err[:250])
        return None
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return None

    if data.get("_type") == "playlist" or isinstance(data.get("entries"), list):
        entries = [
            _normalize_ytdlp_track(e)
            for e in (data.get("entries") or [])[:SOUNDCLOUD_MAX_PLAYLIST_TRACKS]
            if isinstance(e, dict)
        ]
        return {
            "kind": "playlist",
            "id": str(data.get("id") or ""),
            "title": (data.get("title") or "پلی‌لیست ساندکلاد").strip(),
            "artist": (data.get("uploader") or "ناشناس").strip(),
            "url": (data.get("webpage_url") or url).strip(),
            "is_album": "/sets/" in url and "album" in (data.get("title") or "").lower(),
            "set_type": "playlist",
            "track_count": len(entries),
            "duration_sec": sum(t.get("duration_sec", 0) for t in entries),
            "likes_count": 0,
            "genre": "",
            "artwork_url": get_hd_artwork_url(data.get("thumbnail"))
            or next((t.get("artwork_url") for t in entries if t.get("artwork_url")), None),
            "tracks": entries,
        }

    return _normalize_ytdlp_track(data)


async def _ytdlp_search_fallback(query: str, limit: int) -> list[dict[str, Any]]:
    cmd = _base_ytdlp_cmd()
    cmd.extend(
        [
            "--flat-playlist",
            "--dump-json",
            "--skip-download",
            f"scsearch{limit}:{query}",
        ]
    )
    async with _api_semaphore:
        rc, out, err = await _run_subprocess(cmd, timeout_sec=45.0)
    if rc != 0 or not out.strip():
        logger.warning("yt-dlp scsearch fallback failed: %s", err[:250])
        return []
    tracks: list[dict[str, Any]] = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                tracks.append(_normalize_ytdlp_track(obj))
        except json.JSONDecodeError:
            continue
    return tracks[:limit]


# =========================================================
# Public Resolve & Search APIs
# =========================================================


async def resolve_soundcloud_url(url: str) -> dict[str, Any]:
    """
    Resolve any SoundCloud URL (track, remix, playlist, album, secret link, short link, or user profile).
    Returns normalized dict with `kind` in ('track', 'playlist').
    """
    clean_url = extract_soundcloud_url(url)
    if not clean_url:
        raise SoundCloudNotFoundError("لینک ساندکلاد معتبر نیست.")

    expanded = await expand_short_url(clean_url)
    ckey = _cache_key("resolve", expanded)
    cached = await cache_get(ckey)
    if isinstance(cached, dict):
        if cached.get("_not_found"):
            raise SoundCloudNotFoundError("موردی با این لینک در ساندکلاد پیدا نشد یا خصوصی است.")
        return cached

    async def _fetch() -> dict[str, Any]:
        data = None
        try:
            data = await _api_v2_get("/resolve", {"url": expanded})
        except SoundCloudNotFoundError:
            await cache_set(ckey, {"_not_found": True}, ttl_sec=SOUNDCLOUD_NEGATIVE_CACHE_TTL)
            raise
        except SoundCloudRateLimitError:
            # Allow yt-dlp fallback below if circuit breaker tripped
            data = None
        except Exception as e:
            logger.warning("SoundCloud /resolve api-v2 error: %s", e)
            data = None

        result: dict[str, Any] | None = None
        if isinstance(data, dict):
            kind = str(data.get("kind") or "").lower()
            if kind == "track":
                result = normalize_api_track(data)
            elif kind == "playlist":
                hydrated = await _hydrate_playlist_tracks(data.get("tracks") or [])
                result = normalize_api_set(data, hydrated_tracks=hydrated)
            elif kind == "user":
                uid = data.get("id")
                uname = (data.get("username") or data.get("full_name") or "آرتیست").strip()
                user_tracks_resp = await _api_v2_get(
                    f"/users/{uid}/tracks",
                    {"limit": 24, "linked_partitioning": 1},
                )
                collection = (
                    user_tracks_resp.get("collection")
                    if isinstance(user_tracks_resp, dict)
                    else []
                ) or []
                tracks = [
                    normalize_api_track(t)
                    for t in collection
                    if isinstance(t, dict) and t.get("kind") == "track"
                ]
                result = {
                    "kind": "playlist",
                    "id": str(uid or ""),
                    "title": f"ترک‌های {uname}",
                    "artist": uname,
                    "url": (data.get("permalink_url") or expanded).strip(),
                    "is_album": False,
                    "set_type": "user_tracks",
                    "track_count": len(tracks),
                    "duration_sec": sum(t.get("duration_sec", 0) for t in tracks),
                    "likes_count": int(data.get("followers_count") or 0),
                    "genre": "",
                    "artwork_url": get_hd_artwork_url(data.get("avatar_url")),
                    "tracks": tracks,
                }

        if result is None:
            result = await _ytdlp_resolve_fallback(expanded)

        if not result:
            await cache_set(ckey, {"_not_found": True}, ttl_sec=SOUNDCLOUD_NEGATIVE_CACHE_TTL)
            raise SoundCloudNotFoundError("موردی با این لینک در ساندکلاد پیدا نشد یا خصوصی است.")

        await cache_set(ckey, result, ttl_sec=SOUNDCLOUD_RESOLVE_CACHE_TTL)
        return result

    return await _dedup_inflight(ckey, _fetch)


async def get_soundcloud_set_detail(set_id_or_url: str) -> dict[str, Any]:
    """Fetch full hydrated playlist/album by numeric ID or URL."""
    raw = str(set_id_or_url or "").strip()
    if not raw:
        raise SoundCloudNotFoundError("شناسه پلی‌لیست نامعتبر است.")

    if raw.startswith(("http://", "https://")) or "soundcloud.com" in raw:
        return await resolve_soundcloud_url(raw)

    ckey = _cache_key("set_id", raw)
    cached = await cache_get(ckey)
    if isinstance(cached, dict):
        if cached.get("_not_found"):
            raise SoundCloudNotFoundError("پلی‌لیست یا آلبوم یافت نشد.")
        return cached

    async def _fetch() -> dict[str, Any]:
        try:
            data = await _api_v2_get(f"/playlists/{raw}")
        except SoundCloudNotFoundError:
            await cache_set(ckey, {"_not_found": True}, ttl_sec=SOUNDCLOUD_NEGATIVE_CACHE_TTL)
            raise

        if not isinstance(data, dict):
            raise SoundCloudNotFoundError("دریافت اطلاعات پلی‌لیست ناموفق بود.")

        hydrated = await _hydrate_playlist_tracks(data.get("tracks") or [])
        result = normalize_api_set(data, hydrated_tracks=hydrated)
        await cache_set(ckey, result, ttl_sec=SOUNDCLOUD_RESOLVE_CACHE_TTL)
        return result

    return await _dedup_inflight(ckey, _fetch)


async def search_soundcloud_tracks(
    query: str,
    *,
    limit: int = 24,
    remix_only: bool = False,
) -> list[dict[str, Any]]:
    """Fast SoundCloud track & remix search with L2 Redis cache, singleflight, and yt-dlp fallback."""
    clean_q = re.sub(r"\s+", " ", (query or "").strip())
    if not clean_q:
        return []

    effective_q = clean_q
    if remix_only and "remix" not in clean_q.lower() and "ریمیکس" not in clean_q:
        effective_q = f"{clean_q} remix"

    limit = max(1, min(limit, 30))
    ckey = _cache_key("search_tracks", f"{effective_q}:{limit}")
    cached = await cache_get(ckey)
    if isinstance(cached, list):
        return cached

    async def _fetch() -> list[dict[str, Any]]:
        tracks: list[dict[str, Any]] = []
        try:
            data = await _api_v2_get(
                "/search/tracks",
                {"q": effective_q, "limit": limit, "offset": 0},
            )
            if isinstance(data, dict):
                collection = data.get("collection") or []
                for item in collection:
                    if isinstance(item, dict) and item.get("kind") == "track":
                        norm = normalize_api_track(item)
                        if not norm.get("is_blocked"):
                            tracks.append(norm)
        except SoundCloudRateLimitError:
            tracks = []
        except Exception as e:
            logger.warning("SoundCloud track search api-v2 error: %s", e)

        if not tracks:
            tracks = await _ytdlp_search_fallback(effective_q, min(limit, 12))

        if tracks:
            await cache_set(ckey, tracks[:limit], ttl_sec=SOUNDCLOUD_SEARCH_CACHE_TTL)
        return tracks[:limit]

    return await _dedup_inflight(ckey, _fetch)


async def search_soundcloud_sets(
    query: str,
    *,
    limit: int = 16,
    kind_filter: str = "all",
) -> list[dict[str, Any]]:
    """
    Search SoundCloud playlists and albums.
    kind_filter: 'all' | 'album' | 'playlist'
    """
    clean_q = re.sub(r"\s+", " ", (query or "").strip())
    if not clean_q:
        return []

    kf = kind_filter if kind_filter in ("all", "album", "playlist") else "all"
    limit = max(1, min(limit, 24))
    ckey = _cache_key("search_sets", f"{kf}:{clean_q}:{limit}")
    cached = await cache_get(ckey)
    if isinstance(cached, list):
        return cached

    endpoint_map = {
        "all": "/search/playlists",
        "album": "/search/albums",
        "playlist": "/search/playlists_without_albums",
    }
    endpoint = endpoint_map[kf]

    async def _fetch() -> list[dict[str, Any]]:
        sets: list[dict[str, Any]] = []
        try:
            data = await _api_v2_get(
                endpoint,
                {"q": clean_q, "limit": limit, "offset": 0},
            )
            if isinstance(data, dict):
                collection = data.get("collection") or []
                for item in collection:
                    if isinstance(item, dict) and item.get("kind") == "playlist":
                        norm = normalize_api_set(item, hydrated_tracks=[])
                        if norm.get("track_count", 0) > 0:
                            sets.append(norm)
        except Exception as e:
            logger.warning("SoundCloud set search (%s) error: %s", endpoint, e)

        if sets:
            await cache_set(ckey, sets[:limit], ttl_sec=SOUNDCLOUD_SEARCH_CACHE_TTL)
        return sets[:limit]

    return await _dedup_inflight(ckey, _fetch)


# =========================================================
# High-Speed Hybrid Audio Downloader
# =========================================================


def _select_best_transcoding(transcodings: list[dict[str, Any]]) -> dict[str, Any] | None:
    """
    Prefer direct progressive MP3 (fastest, zero subprocesses),
    then HLS MP3 (fast zero-reencode copy), then HLS Opus/AAC.
    Excludes DRM-encrypted HLS streams (`cbc-encrypted-hls`, `ctr-encrypted-hls`).
    """
    if not transcodings:
        return None

    playable = [
        tc for tc in transcodings if "encrypted" not in str(tc.get("protocol") or "").lower()
    ]
    if not playable:
        return None

    def _score(tc: dict[str, Any]) -> int:
        proto = tc.get("protocol", "")
        mime = tc.get("mime_type", "")
        snipped = tc.get("snipped", False)
        base = 0 if snipped else 100
        if proto == "progressive" and "mpeg" in mime:
            return base + 50
        if proto == "hls" and "mpeg" in mime:
            return base + 40
        if proto == "progressive":
            return base + 30
        if proto == "hls" and ("opus" in mime or "ogg" in mime or "mp4" in mime):
            return base + 20
        return base + 10

    ranked = sorted(playable, key=_score, reverse=True)
    return ranked[0] if ranked else None


async def _resolve_transcoding_stream_url(
    transcoding: dict[str, Any],
    track_authorization: str = "",
) -> str | None:
    client_id = await get_client_id()
    if not client_id:
        return None
    params = {"client_id": client_id}
    if track_authorization:
        params["track_authorization"] = track_authorization

    session = await get_http_session()
    async with session.get(transcoding["url"], params=params, **_req_kwargs(15.0)) as resp:
        if resp.status in (401, 403):
            new_cid = await get_client_id(force_refresh=True)
            if not new_cid:
                return None
            params["client_id"] = new_cid
            async with session.get(transcoding["url"], params=params, **_req_kwargs(15.0)) as resp2:
                if resp2.status != 200:
                    return None
                data = await resp2.json(content_type=None)
                return data.get("url") if isinstance(data, dict) else None
        if resp.status != 200:
            return None
        data = await resp.json(content_type=None)
        return data.get("url") if isinstance(data, dict) else None


async def _download_progressive_stream(stream_url: str, dest_path: str) -> bool:
    session = await get_http_session()
    total_written = 0
    try:
        async with session.get(stream_url, **_req_kwargs(SOUNDCLOUD_DL_TIMEOUT_SEC)) as resp:
            if resp.status != 200:
                return False
            cl = resp.headers.get("Content-Length")
            if cl and cl.isdigit() and int(cl) > SOUNDCLOUD_MAX_BYTES:
                raise SoundCloudTooLargeError("حجم فایل صوتی از سقف مجاز سرور بیشتر است.")
            with open(dest_path, "wb") as dst:
                async for chunk in resp.content.iter_chunked(128 * 1024):
                    if not chunk:
                        continue
                    total_written += len(chunk)
                    if total_written > SOUNDCLOUD_MAX_BYTES:
                        raise SoundCloudTooLargeError("حجم فایل صوتی از سقف مجاز سرور بیشتر است.")
                    dst.write(chunk)
        return total_written > 1024
    except SoundCloudTooLargeError:
        await remove_file_async(dest_path)
        raise
    except Exception as e:
        logger.debug("Progressive SoundCloud stream download failed: %s", e)
        await remove_file_async(dest_path)
        return False


async def _download_hls_stream(
    m3u8_url: str,
    dest_path: str,
    *,
    is_mp3: bool,
) -> bool:
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        return False

    cmd = [
        ffmpeg_bin,
        "-y",
        "-loglevel",
        "error",
        "-protocol_whitelist",
        "file,http,https,tcp,tls,crypto",
        "-i",
        m3u8_url,
        "-vn",
    ]
    if is_mp3:
        cmd.extend(["-c:a", "copy"])
    else:
        cmd.extend(["-c:a", "libmp3lame", "-b:a", "192k"])
    cmd.append(dest_path)

    rc, _, err = await _run_subprocess(cmd, timeout_sec=SOUNDCLOUD_DL_TIMEOUT_SEC)
    if rc != 0 or not os.path.isfile(dest_path) or os.path.getsize(dest_path) < 1024:
        logger.debug("HLS ffmpeg download failed (rc=%s): %s", rc, err[:200])
        await remove_file_async(dest_path)
        return False

    if os.path.getsize(dest_path) > SOUNDCLOUD_MAX_BYTES:
        await remove_file_async(dest_path)
        raise SoundCloudTooLargeError("حجم فایل صوتی از سقف مجاز سرور بیشتر است.")
    return True


async def _download_via_ytdlp(track_url: str, out_dir: str, file_stem: str) -> tuple[str | None, bool]:
    """Return (file_path, is_drm_error)."""
    out_tmpl = os.path.join(out_dir, f"{file_stem}.%(ext)s")
    max_mb = max(1, SOUNDCLOUD_MAX_BYTES // (1024 * 1024))
    cmd = _base_ytdlp_cmd()
    cmd.extend(
        [
            "--no-playlist",
            "--extract-audio",
            "--audio-format",
            "mp3",
            "--audio-quality",
            "192K",
            "--max-filesize",
            f"{max_mb}M",
            "-o",
            out_tmpl,
            track_url,
        ]
    )
    rc, _, err = await _run_subprocess(cmd, timeout_sec=SOUNDCLOUD_DL_TIMEOUT_SEC)
    if rc != 0:
        is_drm = "drm protected" in (err or "").lower()
        if not is_drm:
            logger.warning("yt-dlp SoundCloud download failed: %s", err[:250])
        return None, is_drm
    matches = glob.glob(os.path.join(out_dir, f"{file_stem}.*"))
    for path in matches:
        if path.lower().endswith(".mp3") and os.path.getsize(path) > 1024:
            return path, False
    for path in matches:
        if os.path.getsize(path) > 1024:
            return path, False
    return None, False


_UNWANTED_YT_VARIANTS = (
    "live",
    "cover",
    "karaoke",
    "instrumental",
    "slowed",
    "sped up",
    "nightcore",
    "8d",
    "reaction",
    "1 hour",
    "tutorial",
    "concert",
)


def _score_yt_candidate(
    cand_title: str,
    cand_uploader: str,
    cand_duration: int,
    *,
    expected_title: str,
    expected_artist: str,
    expected_duration: int,
) -> float:
    score = 0.0
    lt = (cand_title or "").lower()
    lu = (cand_uploader or "").lower()
    exp_t = (expected_title or "").lower()
    exp_a = (expected_artist or "").lower()

    if expected_duration > 0 and cand_duration > 0:
        diff = abs(cand_duration - expected_duration)
        if diff <= 3:
            score += 60.0
        elif diff <= 8:
            score += 45.0
        elif diff <= 20:
            score += 25.0
        elif diff <= 45:
            score += 5.0
        else:
            score -= min(80.0, diff * 0.5)

    if "topic" in lu or "official audio" in lt or "vevo" in lu:
        score += 18.0
    if "audio" in lt or "lyrics" in lt:
        score += 6.0
    if exp_a and (exp_a in lt or exp_a in lu):
        score += 12.0

    for bad in _UNWANTED_YT_VARIANTS:
        if bad in lt and bad not in exp_t:
            score -= 35.0

    return score


async def find_youtube_fallback_video_id(
    title: str,
    artist: str = "",
    expected_duration_sec: int = 0,
) -> str | None:
    """Find the closest studio-audio YouTube video ID for a SoundCloud DRM / Go+ track."""
    clean_title = (title or "").strip()
    clean_artist = (artist or "").strip()
    if not clean_title and not clean_artist:
        return None

    if clean_artist and clean_title and not clean_title.lower().startswith(clean_artist.lower()):
        base_q = f"{clean_artist} - {clean_title}"
    else:
        base_q = clean_title or clean_artist

    ckey = _cache_key("ytmatch", f"{base_q}:{expected_duration_sec // 5}")
    cached = await cache_get(ckey)
    if isinstance(cached, str) and cached:
        return cached

    async def _search() -> str | None:
        cmd = get_base_search_cmd()
        cmd.extend(
            [
                "--flat-playlist",
                "--print",
                "%(id)s|||%(title)s|||%(duration)s|||%(uploader)s",
                "--skip-download",
                f"ytsearch5:{base_q} audio",
            ]
        )
        async with _api_semaphore:
            rc, out, err = await _run_subprocess(cmd, timeout_sec=35.0)
        if rc != 0 or not out.strip():
            logger.debug("YouTube fallback search failed for '%s': %s", base_q, err[:200])
            return None

        best_id: str | None = None
        best_score = -1e9
        for line in out.splitlines():
            line = line.strip()
            if not line or "|||" not in line:
                continue
            parts = line.split("|||")
            if len(parts) < 2:
                continue
            vid = parts[0].strip()
            ctitle = parts[1].strip()
            dur_raw = parts[2].strip() if len(parts) > 2 else ""
            uploader = parts[3].strip() if len(parts) > 3 else ""
            if not vid or len(vid) < 6:
                continue
            try:
                cdur = int(round(float(dur_raw))) if dur_raw and dur_raw.upper() != "NA" else 0
            except ValueError:
                cdur = 0
            sc_val = _score_yt_candidate(
                ctitle,
                uploader,
                cdur,
                expected_title=clean_title,
                expected_artist=clean_artist,
                expected_duration=expected_duration_sec,
            )
            if sc_val > best_score:
                best_score = sc_val
                best_id = vid

        if best_id:
            await cache_set(ckey, best_id, ttl_sec=24 * 3600)
        return best_id

    return await _dedup_inflight(ckey, _search)


async def async_download_youtube_fallback_track(
    track: dict[str, Any],
    *,
    out_dir: str | None = None,
    album_name: str = "",
    embed_metadata: bool = True,
) -> dict[str, Any]:
    """Download a DRM / Go+ SoundCloud track via YouTube Music match with SoundCloud's tags & artwork."""
    title = track.get("title") or "بدون عنوان"
    artist = track.get("artist") or "ناشناس"
    expected_dur = int(track.get("full_duration_sec") or track.get("duration_sec") or 0)

    vid = await find_youtube_fallback_video_id(title, artist, expected_dur)
    if not vid:
        raise SoundCloudDrmError(
            "این ترک در ساندکلاد دارای محافظت DRM است و نسخه جایگزین آن یافت نشد."
        )

    yt_path = await async_download_youtube_audio(vid, max_filesize=SOUNDCLOUD_MAX_BYTES)
    if yt_path == "TOO_LARGE":
        raise SoundCloudTooLargeError("حجم فایل صوتی از سقف مجاز سرور بیشتر است.")
    if not yt_path or not await asyncio.to_thread(os.path.isfile, yt_path):
        raise SoundCloudDrmError(
            "این ترک در ساندکلاد دارای محافظت DRM است و دانلود نسخه جایگزین ناموفق بود."
        )

    target_dir = out_dir or DOWNLOAD_DIR
    os.makedirs(target_dir, exist_ok=True)
    final_path = os.path.join(target_dir, f"sc_yt_{uuid.uuid4().hex[:10]}.mp3")
    await asyncio.to_thread(shutil.move, yt_path, final_path)

    if embed_metadata:
        final_path = await _embed_mp3_metadata_and_cover(
            final_path,
            title=title,
            artist=artist,
            album=album_name,
            genre=track.get("genre") or "",
            year=track.get("release_year") or "",
            artwork_url=track.get("artwork_url"),
        )

    file_size = await asyncio.to_thread(os.path.getsize, final_path)
    return {
        "file_path": final_path,
        "file_size": file_size,
        "title": title,
        "artist": artist,
        "duration_sec": expected_dur,
        "artwork_url": track.get("artwork_url"),
        "is_preview": False,
        "url": track.get("url") or "",
        "source": "youtube_fallback",
    }


async def async_download_soundcloud_artwork(artwork_url: str | None) -> bytes | None:
    url = get_hd_artwork_url(artwork_url)
    if not url:
        return None
    try:
        session = await get_http_session()
        async with session.get(url, **_req_kwargs(10.0)) as resp:
            if resp.status != 200:
                return None
            data = await resp.content.read(10 * 1024 * 1024 + 1)
            if not data or len(data) > 10 * 1024 * 1024:
                return None
            return data
    except Exception as e:
        logger.debug("Artwork fetch failed (%s): %s", url, e)
        return None


async def _embed_mp3_metadata_and_cover(
    mp3_path: str,
    *,
    title: str,
    artist: str,
    album: str = "",
    genre: str = "",
    year: str = "",
    artwork_url: str | None = None,
) -> str:
    """Fast zero-reencode ID3v2.3 metadata & cover art embedding via ffmpeg."""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin or not mp3_path.lower().endswith(".mp3"):
        return mp3_path

    cover_path: str | None = None
    tagged_path = f"{mp3_path}.tagged.mp3"
    try:
        if artwork_url:
            art_bytes = await async_download_soundcloud_artwork(artwork_url)
            if art_bytes:
                cover_path = f"{mp3_path}.cover.jpg"
                await asyncio.to_thread(_write_bytes_sync, cover_path, art_bytes)

        cmd = [ffmpeg_bin, "-y", "-loglevel", "error", "-i", mp3_path]
        if cover_path:
            cmd.extend(["-i", cover_path, "-map", "0:a", "-map", "1:v", "-c", "copy"])
            cmd.extend(["-metadata:s:v", "title=Album cover", "-metadata:s:v", "comment=Cover (front)"])
        else:
            cmd.extend(["-map", "0:a", "-c:a", "copy"])

        cmd.extend(["-id3v2_version", "3"])
        if title:
            cmd.extend(["-metadata", f"title={title}"])
        if artist:
            cmd.extend(["-metadata", f"artist={artist}"])
        if album:
            cmd.extend(["-metadata", f"album={album}"])
        if genre:
            cmd.extend(["-metadata", f"genre={genre}"])
        if year:
            cmd.extend(["-metadata", f"date={year}"])
        cmd.append(tagged_path)

        rc, _, _ = await _run_subprocess(cmd, timeout_sec=25.0)
        if rc == 0 and os.path.isfile(tagged_path) and os.path.getsize(tagged_path) > 1024:
            await asyncio.to_thread(os.replace, tagged_path, mp3_path)
    except Exception as e:
        logger.debug("Skipping ID3 embed for %s: %s", mp3_path, e)
    finally:
        await remove_file_async(cover_path)
        await remove_file_async(tagged_path)
    return mp3_path


def _write_bytes_sync(path: str, data: bytes) -> None:
    with open(path, "wb") as f:
        f.write(data)


async def async_download_soundcloud_track(
    track_or_url: dict[str, Any] | str,
    *,
    out_dir: str | None = None,
    album_name: str = "",
    embed_metadata: bool = True,
    allow_yt_fallback: bool = True,
) -> dict[str, Any]:
    """
    Download a single SoundCloud track to MP3 with embedded ID3 tags & artwork.
    Automatically falls back to duration-matched YouTube Music audio when SoundCloud
    serves only DRM-encrypted streams (`cbc-encrypted-hls` / `ctr-encrypted-hls`).
    Caller is responsible for deleting `result['file_path']` after upload.
    """
    if isinstance(track_or_url, str):
        track = await resolve_soundcloud_url(track_or_url)
        if track.get("kind") != "track":
            raise SoundCloudError("لینک ارسالی مربوط به یک تک‌آهنگ نیست.")
    else:
        track = dict(track_or_url)
        # If track has no transcodings yet (e.g. from yt-dlp search), resolve once if URL exists
        if not track.get("transcodings") and track.get("url"):
            try:
                resolved = await resolve_soundcloud_url(track["url"])
                if resolved.get("kind") == "track":
                    track = resolved
            except Exception:
                pass

    if track.get("is_blocked"):
        raise SoundCloudGeoBlockedError("این ترک در منطقه سرور در دسترس نیست (Geo-blocked).")

    transcodings = track.get("transcodings") or []
    best_tc = _select_best_transcoding(transcodings)
    is_drm_only = bool(track.get("is_drm")) or (bool(transcodings) and best_tc is None)

    if is_drm_only:
        if allow_yt_fallback:
            logger.info(
                "SoundCloud track %s (%s - %s) is DRM-protected; using YouTube Music fallback",
                track.get("id"),
                track.get("artist"),
                track.get("title"),
            )
            return await async_download_youtube_fallback_track(
                track,
                out_dir=out_dir,
                album_name=album_name,
                embed_metadata=embed_metadata,
            )
        raise SoundCloudDrmError("این ترک در ساندکلاد دارای محافظت DRM است و قابل دانلود مستقیم نیست.")

    target_dir = out_dir or DOWNLOAD_DIR
    os.makedirs(target_dir, exist_ok=True)
    req_id = uuid.uuid4().hex[:10]
    raw_mp3 = os.path.join(target_dir, f"sc_{req_id}.mp3")
    final_path: str | None = None
    ytdlp_hit_drm = False

    async with _download_semaphore:
        # 1) Fast path: api-v2 playable transcodings (progressive MP3 -> HLS MP3 -> HLS Opus)
        if best_tc:
            stream_url = await _resolve_transcoding_stream_url(
                best_tc,
                track_authorization=track.get("track_authorization") or "",
            )
            if stream_url:
                proto = best_tc.get("protocol", "")
                mime = best_tc.get("mime_type", "")
                if proto == "progressive" and "mpeg" in mime:
                    if await _download_progressive_stream(stream_url, raw_mp3):
                        final_path = raw_mp3
                elif proto == "hls":
                    is_mp3 = "mpeg" in mime
                    if await _download_hls_stream(stream_url, raw_mp3, is_mp3=is_mp3):
                        final_path = raw_mp3

        # 2) Resilient fallback: yt-dlp
        if not final_path and track.get("url"):
            final_path, ytdlp_hit_drm = await _download_via_ytdlp(
                track["url"], target_dir, f"sc_{req_id}"
            )

    if not final_path or not os.path.isfile(final_path):
        await remove_file_async(raw_mp3)
        if ytdlp_hit_drm and allow_yt_fallback:
            return await async_download_youtube_fallback_track(
                track,
                out_dir=out_dir,
                album_name=album_name,
                embed_metadata=embed_metadata,
            )
        if ytdlp_hit_drm:
            raise SoundCloudDrmError("این ترک در ساندکلاد دارای محافظت DRM است و قابل دانلود مستقیم نیست.")
        raise SoundCloudError("دانلود فایل صوتی از ساندکلاد ناموفق بود.")

    if embed_metadata:
        final_path = await _embed_mp3_metadata_and_cover(
            final_path,
            title=track.get("title") or "",
            artist=track.get("artist") or "",
            album=album_name,
            genre=track.get("genre") or "",
            year=track.get("release_year") or "",
            artwork_url=track.get("artwork_url"),
        )

    file_size = await asyncio.to_thread(os.path.getsize, final_path)
    return {
        "file_path": final_path,
        "file_size": file_size,
        "title": track.get("title") or "بدون عنوان",
        "artist": track.get("artist") or "ناشناس",
        "duration_sec": int(track.get("duration_sec") or 0),
        "artwork_url": track.get("artwork_url"),
        "is_preview": bool(track.get("is_preview")),
        "url": track.get("url") or "",
        "source": "soundcloud",
    }


def _pack_mp3s_to_zip_sync(mp3_entries: list[tuple[str, str]], zip_path: str) -> str:
    """Pack MP3 files into a ZIP archive with ZIP_STORED (zero CPU waste on MP3s)."""
    os.makedirs(os.path.dirname(zip_path) or ".", exist_ok=True)
    used_names: set[str] = set()
    with zipfile.ZipFile(zip_path, mode="w", compression=zipfile.ZIP_STORED) as zf:
        for file_path, arcname in mp3_entries:
            base, ext = os.path.splitext(arcname)
            candidate = arcname
            counter = 2
            while candidate.lower() in used_names:
                candidate = f"{base} ({counter}){ext}"
                counter += 1
            used_names.add(candidate.lower())
            zf.write(file_path, arcname=candidate)
    return zip_path


async def async_download_soundcloud_set_zip(
    tracks: list[dict[str, Any]],
    set_title: str,
    *,
    max_tracks: int | None = None,
    max_part_bytes: int = 45 * 1024 * 1024,
    split_for_bale: bool = True,
    on_progress: Callable[[int, int], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """
    Download up to `max_tracks` tracks from a playlist/album concurrently (bounded),
    pack into a single ZIP (or split parts for Bale <= 45MB), and return paths.

    Caller MUST delete `result['work_dir']` via `shutil.rmtree` after sending!
    """
    cap = min(max_tracks or SOUNDCLOUD_ZIP_MAX_TRACKS, SOUNDCLOUD_ZIP_MAX_TRACKS)
    selected = [t for t in tracks[:cap] if not t.get("is_blocked")]
    if not selected:
        raise SoundCloudNotFoundError("ترک قابل دانلودی در این پلی‌لیست/آلبوم یافت نشد.")

    work_dir = tempfile.mkdtemp(prefix="sc_set_", dir=DOWNLOAD_DIR)
    tracks_dir = os.path.join(work_dir, "tracks")
    os.makedirs(tracks_dir, exist_ok=True)

    batch_sem = asyncio.Semaphore(3)
    completed = 0
    total = len(selected)
    total_bytes = 0
    bytes_lock = asyncio.Lock()
    downloaded_entries: list[tuple[int, str, str]] = []
    skipped = 0

    async def _dl_one(idx: int, tr: dict[str, Any]) -> None:
        nonlocal completed, total_bytes, skipped
        async with batch_sem:
            if total_bytes >= SOUNDCLOUD_ZIP_MAX_TOTAL_BYTES:
                skipped += 1
                return
            try:
                res = await async_download_soundcloud_track(
                    tr,
                    out_dir=tracks_dir,
                    album_name=set_title,
                    embed_metadata=True,
                )
                async with bytes_lock:
                    if total_bytes + res["file_size"] > SOUNDCLOUD_ZIP_MAX_TOTAL_BYTES:
                        await remove_file_async(res["file_path"])
                        skipped += 1
                    else:
                        total_bytes += res["file_size"]
                        safe_name = make_safe_filename(res["title"], res["artist"], max_len=70)
                        arcname = f"{idx:02d} - {safe_name}.mp3"
                        downloaded_entries.append((idx, res["file_path"], arcname))
            except Exception as e:
                logger.debug("Skipping playlist track #%s (%s): %s", idx, tr.get("title"), e)
                skipped += 1
            finally:
                completed += 1
                if on_progress is not None and (completed == total or completed % 2 == 0):
                    try:
                        await on_progress(completed, total)
                    except Exception:
                        pass

    try:
        async with _zip_semaphore:
            await asyncio.gather(*(_dl_one(i, tr) for i, tr in enumerate(selected, 1)))

        if not downloaded_entries:
            raise SoundCloudError("هیچ‌کدام از ترک‌های این پلی‌لیست قابل دانلود نبودند.")

        downloaded_entries.sort(key=lambda item: item[0])
        ordered_pairs = [(fp, arc) for _, fp, arc in downloaded_entries]

        safe_zip_base = make_safe_filename(set_title, max_len=50)
        zip_path = os.path.join(work_dir, f"{safe_zip_base}.zip")
        await asyncio.to_thread(_pack_mp3s_to_zip_sync, ordered_pairs, zip_path)

        # Free raw track files immediately to save disk before splitting/uploading
        await asyncio.to_thread(shutil.rmtree, tracks_dir, True)

        if split_for_bale:
            parts, archive_basename, split_method = await asyncio.to_thread(
                build_zip_and_split,
                zip_path,
                work_dir,
                safe_zip_base,
                max_part_bytes,
            )
        else:
            parts, archive_basename, split_method = [zip_path], safe_zip_base, "single"

        return {
            "work_dir": work_dir,
            "parts": parts,
            "archive_basename": archive_basename,
            "split_method": split_method,
            "downloaded_count": len(downloaded_entries),
            "skipped_count": skipped,
            "total_requested": total,
            "total_bytes": total_bytes,
        }
    except BaseException:
        await asyncio.to_thread(shutil.rmtree, work_dir, True)
        raise
