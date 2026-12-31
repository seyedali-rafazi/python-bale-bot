# services/twitter.py
"""
High-scale Twitter / X Service (Latest User Tweets, Global Search, Thread Reader, Media Downloader).

Architecture (2026 X Web Relay GraphQL — Zero Chromium):
- Direct TLS-impersonated HTTP via `primp` (0 MB Chromium RAM, ~200-400ms latency).
- Dynamic self-healing Relay GraphQL Query Registry: ships with verified 2026 query IDs and
  providedVariables, caches them in Redis, and auto-discovers updated IDs from X's x-web bundles
  whenever X rotates hashes.
- Netscape cookie pool (`X_COOKIE_FILES` / `X_COOKIES_FILE` / `x.com_cookies.txt`) with mtime
  hot-reload, round-robin rotation, automatic stripping of IP-bound Cloudflare cookies (`__cf_bm`),
  and per-cookie circuit breaker cooldowns on 429/401/403.
- L2 Redis cache + negative caching for missing/protected/suspended targets.
- Singleflight / in-flight request coalescing for concurrent identical requests.
- Global concurrency semaphore + jittered pacing + per-user Redis sliding rate limiter.
- Graceful public fallback (`api.fxtwitter.com`) for single tweets and `yt-dlp` fallback for videos.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
import glob
import html as _html
import json
import logging
import os
import random
import re
import shutil
import sys
import threading
import time
from typing import Any
import urllib.parse
import uuid

import aiohttp
from dotenv import load_dotenv

try:
    import primp
except ImportError:
    primp = None

from core.task_utils import remove_file_async, stream_aiohttp_to_file
from services.cache_service import cache_get, cache_set
from services.http_client import get_http_session
from services.redis_client import get_async_redis, mark_redis_failure

load_dotenv()
logger = logging.getLogger(__name__)

# =========================================================
# Configuration (tunable via .env for high-volume scale)
# =========================================================

DOWNLOAD_DIR = os.getenv("X_DOWNLOAD_DIR", "x_downloads")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

_PUBLIC_BEARER = (
    "Bearer AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs"
    "%3D1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA"
)

X_API_MAX_CONCURRENT = max(1, int(os.getenv("X_API_MAX_CONCURRENT", "4")))
X_DOWNLOAD_MAX_CONCURRENT = max(1, int(os.getenv("X_DOWNLOAD_MAX_CONCURRENT", "5")))
X_API_MIN_INTERVAL_SEC = max(0.1, float(os.getenv("X_API_MIN_INTERVAL_SEC", "0.35")))
X_HTTP_TIMEOUT_SEC = max(5.0, float(os.getenv("X_HTTP_TIMEOUT_SEC", "15.0")))
X_MAX_BYTES = int(os.getenv("X_MAX_BYTES", str(200 * 1024 * 1024)))

X_PROFILE_CACHE_TTL = max(60, int(os.getenv("X_PROFILE_CACHE_TTL", "600")))       # 10 min
X_SEARCH_CACHE_TTL = max(60, int(os.getenv("X_SEARCH_CACHE_TTL", "600")))         # 10 min
X_THREAD_CACHE_TTL = max(60, int(os.getenv("X_THREAD_CACHE_TTL", "1200")))        # 20 min
X_NEGATIVE_CACHE_TTL = max(30, int(os.getenv("X_NEGATIVE_CACHE_TTL", "120")))     # 2 min
X_OPS_CACHE_TTL = max(600, int(os.getenv("X_OPS_CACHE_TTL", "21600")))            # 6 hours

X_CIRCUIT_429_COOLDOWN_SEC = max(30.0, float(os.getenv("X_CIRCUIT_429_COOLDOWN_SEC", "180")))
X_CIRCUIT_AUTH_COOLDOWN_SEC = max(60.0, float(os.getenv("X_CIRCUIT_AUTH_COOLDOWN_SEC", "300")))

X_USER_MAX_PER_MIN = max(1, int(os.getenv("X_USER_MAX_PER_MIN", "8")))
X_USER_WINDOW_SEC = max(10, int(os.getenv("X_USER_WINDOW_SEC", "60")))

_DEFAULT_COOKIE_CANDIDATES = (
    "x.com_cookies.txt",
    "x.com_cookies",
    "twitter_cookies.txt",
)

# Cookies bound to origin IP/browser state that cause Cloudflare 403 when replayed from a VPS
_STRIPPED_COOKIES = frozenset({"__cf_bm", "g_state", "cf_clearance"})

_USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
_PROFILE_URL_RE = re.compile(
    r"(?:https?://)?(?:(?:www|mobile|m)\.)?(?:x\.com|twitter\.com|fxtwitter\.com|vxtwitter\.com|fixupx\.com)/"
    r"([A-Za-z0-9_]{1,15})(?:[/?#]|$)",
    re.IGNORECASE,
)
_STATUS_URL_RE = re.compile(
    r"(?:https?://)?(?:(?:www|mobile|m)\.)?"
    r"(?:x\.com|twitter\.com|fxtwitter\.com|vxtwitter\.com|fixupx\.com|fixvx\.com)/"
    r"(?:(?:[A-Za-z0-9_]{1,15}|i/web|i)/)?status(?:es)?/(\d{5,22})",
    re.IGNORECASE,
)
_TCO_URL_RE = re.compile(r"https?://t\.co/[A-Za-z0-9]+", re.IGNORECASE)
_RESERVED_USERNAMES = frozenset(
    {
        "home",
        "explore",
        "search",
        "notifications",
        "messages",
        "i",
        "settings",
        "compose",
        "intent",
        "login",
        "signup",
        "logout",
        "tos",
        "privacy",
        "hashtag",
        "share",
        "download",
        "jobs",
        "communities",
        "lists",
        "bookmarks",
    }
)

# =========================================================
# Verified 2026 x-web Relay GraphQL Operations (Auto-healed)
# =========================================================

_DEFAULT_RELAY_PVS_USER = [
    "__relay_internal__pv__xclientsfeaturesappviewercansendmoneyrelayprovider",
    "__relay_internal__pv__xclientsfeaturesappviewerisloggedinrelayprovider",
]

_DEFAULT_RELAY_PVS_TIMELINE = [
    "__relay_internal__pv__xclientsfeaturesappviewerisloggedinrelayprovider",
    "__relay_internal__pv__xclientsfeaturestweetcomponentssupplementaryframeenabledrelayprovider",
    "__relay_internal__pv__xclientsfeaturestranslationgroktranslatedpostenabledrelayprovider",
    "__relay_internal__pv__replydownvoteenabledrelayprovider",
    "__relay_internal__pv__xclientsfeaturestweetcomponentspostctapostctafetchenabledrelayprovider",
    "__relay_internal__pv__xclientsfeaturestweetcomponentsgrokanalyzepostrelayprovider",
    "__relay_internal__pv__xclientsfeaturestranslationnoteautotranslationenabledrelayprovider",
    "__relay_internal__pv__brandpartnerlabelenabledrelayprovider",
    "__relay_internal__pv__brandpartnerreviewenabledrelayprovider",
    "__relay_internal__pv__xclientsfeaturestweetcomponentsmediavideochaptersfetchenabledrelayprovider",
    "__relay_internal__pv__brandpartnertaggingenabledrelayprovider",
    "__relay_internal__pv__composerv2enabledrelayprovider",
    "__relay_internal__pv__xclientsfeaturestweetliveeventpostcontextliveeventpostcontextenabledrelayprovider",
    "__relay_internal__pv__xclientsfeaturestweetsportspostcontextenabledrelayprovider",
    "__relay_internal__pv__timelineuserbioautotranslationrelayprovider",
]

_DEFAULT_RELAY_OPS: dict[str, dict[str, Any]] = {
    "UserByScreenName": {
        "id": "gFItwaarqCVk6mXBeVywRA",
        "pvs": list(_DEFAULT_RELAY_PVS_USER),
    },
    "UserOriginalsTimeline": {
        "id": "r-eElidz5MzCI7PqMOUPlg",
        "pvs": list(_DEFAULT_RELAY_PVS_TIMELINE),
    },
    "SearchByRawQuery": {
        "id": "cYV_uJTpW2nt6m4PSKKRsQ",
        "pvs": list(_DEFAULT_RELAY_PVS_TIMELINE),
    },
    "TweetDetail": {
        "id": "4JZY_uKkLE8UD637ceBc-A",
        "pvs": list(_DEFAULT_RELAY_PVS_TIMELINE),
    },
}

_RELAY_OPS_CACHE_KEY = "x:relay_ops:v1"
_relay_ops: dict[str, dict[str, Any]] = {
    k: {"id": v["id"], "pvs": list(v["pvs"])} for k, v in _DEFAULT_RELAY_OPS.items()
}
_relay_ops_loaded_from_cache = False
_relay_ops_refresh_lock = asyncio.Lock()
_relay_ops_last_refresh = 0.0
_RELAY_OPS_REFRESH_COOLDOWN_SEC = 900.0  # 15 min minimum between bundle scans


# =========================================================
# Exceptions (clean separation for Persian user messages)
# =========================================================


class TwitterError(Exception):
    """Base error for Twitter/X operations."""


class TwitterRateLimitError(TwitterError):
    """Raised when X rate-limits requests or circuit breaker is open."""


class TwitterAuthError(TwitterError):
    """Raised when cookies are missing, expired, or rejected."""


class TwitterNotFoundError(TwitterError):
    """Raised when a user, tweet, or thread does not exist."""


class TwitterProtectedError(TwitterError):
    """Raised when a user account is protected/suspended."""


# =========================================================
# Concurrency, Pacing, Cookie Pool & Singleflight State
# =========================================================

_X_API_SEMAPHORE = asyncio.Semaphore(X_API_MAX_CONCURRENT)
_X_DL_SEMAPHORE = asyncio.Semaphore(X_DOWNLOAD_MAX_CONCURRENT)
_x_pace_lock = asyncio.Lock()
_x_last_request_ts = 0.0

_inflight_profiles: dict[str, asyncio.Task] = {}
_inflight_searches: dict[str, asyncio.Task] = {}
_inflight_threads: dict[str, asyncio.Task] = {}

_thread_local = threading.local()
_local_user_rate: OrderedDict[str, list[float]] = OrderedDict()

_USER_RATE_LUA = """
local count = redis.call("incr", KEYS[1])
if count == 1 then
    redis.call("expire", KEYS[1], ARGV[1])
end
return count
"""


@dataclass
class _CookieBundle:
    path: str
    mtime: float
    cookies: dict[str, str]
    cookie_header: str
    ct0: str
    has_auth: bool
    cooldown_until: float = 0.0
    cooldown_reason: str = ""


_cookie_cache: dict[str, _CookieBundle] = {}
_cookie_rr_index = 0
_no_cookie_warned = False


# =========================================================
# Helpers: Input Normalization & Formatting
# =========================================================


def _get_proxy() -> str | None:
    return (
        os.getenv("X_PROXY")
        or os.getenv("TWITTER_PROXY")
        or os.getenv("HTTPS_PROXY")
        or os.getenv("HTTP_PROXY")
    )


def extract_twitter_username(raw: str) -> str | None:
    """Normalize '@user', 'user', or 'https://x.com/user' into a valid lowercase handle."""
    if not raw:
        return None
    text = raw.strip()
    if _STATUS_URL_RE.search(text):
        return None
    m = _PROFILE_URL_RE.search(text)
    if m:
        candidate = m.group(1).strip().lstrip("@")
    else:
        candidate = text.lstrip("@").strip().strip("/")
    if not candidate:
        return None
    if candidate.lower() in _RESERVED_USERNAMES:
        return None
    if not _USERNAME_RE.match(candidate):
        return None
    return candidate.lower()


def extract_tweet_id(raw: str) -> str | None:
    """Extract numeric tweet/status ID from an X/Twitter URL or bare numeric ID."""
    if not raw:
        return None
    text = raw.strip()
    m = _STATUS_URL_RE.search(text)
    if m:
        return m.group(1)
    if re.fullmatch(r"\d{5,22}", text):
        return text
    return None


def normalize_search_query(raw: str) -> str:
    """Clean and bound a user search query."""
    cleaned = re.sub(r"\s+", " ", (raw or "").strip())
    return cleaned[:120]


def format_count(n: int | None) -> str:
    if not n or n <= 0:
        return ""
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def _truncate_text(text: str | None, max_len: int = 120) -> str:
    if not text:
        return ""
    flat = re.sub(r"\s+", " ", text).strip()
    if len(flat) > max_len:
        return flat[: max_len - 1].rstrip() + "…"
    return flat


def _format_timestamp_ms(ms: int | None, fallback_str: str | None = None) -> str:
    if ms and ms > 0:
        try:
            dt = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
            return dt.strftime("%Y-%m-%d %H:%M UTC")
        except Exception:
            pass
    if fallback_str:
        try:
            dt = datetime.strptime(fallback_str, "%a %b %d %H:%M:%S %z %Y")
            return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        except Exception:
            return str(fallback_str)[:20]
    return ""


# =========================================================
# Per-User Sliding Rate Limiter (Redis Lua + Local LRU)
# =========================================================


async def check_twitter_rate_limit(user_id: str | int) -> tuple[bool, int]:
    """Check if user is allowed to perform a Twitter/X query. Returns (allowed, retry_after_sec)."""
    uid = str(user_id)
    redis = get_async_redis()
    if redis is not None:
        try:
            key = f"bale:x:rl:{uid}"
            count = int(await redis.eval(_USER_RATE_LUA, 1, key, X_USER_WINDOW_SEC))
            if count <= X_USER_MAX_PER_MIN:
                return True, 0
            ttl = await redis.ttl(key)
            return False, max(1, int(ttl) if ttl and ttl > 0 else X_USER_WINDOW_SEC)
        except Exception as e:
            mark_redis_failure(e)
            logger.debug("Redis X rate limit error, falling back to local: %s", e)

    now = time.monotonic()
    cutoff = now - X_USER_WINDOW_SEC
    timestamps = [t for t in _local_user_rate.get(uid, []) if t > cutoff]
    if len(timestamps) >= X_USER_MAX_PER_MIN:
        retry = max(1, int(X_USER_WINDOW_SEC - (now - timestamps[0])))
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
# Cookie Pool Loader, Hot-Reload & Circuit Breaker
# =========================================================


def _get_cookie_file_paths() -> list[str]:
    pool_env = (os.getenv("X_COOKIE_FILES") or "").strip()
    if pool_env:
        paths = [p.strip() for p in pool_env.split(",") if p.strip()]
        if paths:
            return paths

    single_env = (os.getenv("X_COOKIES_FILE") or "").strip()
    if single_env:
        return [single_env]

    found: list[str] = []
    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for name in _DEFAULT_COOKIE_CANDIDATES:
        for candidate in (name, os.path.join(project_root, name)):
            if os.path.isfile(candidate):
                abs_p = os.path.abspath(candidate)
                if abs_p not in found:
                    found.append(abs_p)
    return found or [os.path.abspath(_DEFAULT_COOKIE_CANDIDATES[0])]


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
                s = line.strip()
                if not s or (s.startswith("#") and not s.startswith("#HttpOnly_")):
                    continue
                if s.startswith("#HttpOnly_"):
                    s = s[len("#HttpOnly_"):]
                parts = s.split("\t") if "\t" in s else s.split()
                if len(parts) < 7:
                    continue
                domain, _, _cpath, _secure, _exp, name, value = parts[:7]
                dom_l = domain.lower()
                if "x.com" not in dom_l and "twitter.com" not in dom_l:
                    continue
                name = name.strip()
                value = value.strip()
                if not name or name in _STRIPPED_COOKIES:
                    continue
                cookies[name] = value
    except OSError as e:
        logger.warning("[Twitter] Failed reading cookie file %s: %s", path, e)
        return None

    if not cookies:
        return None

    ct0 = cookies.get("ct0", "")
    has_auth = bool(cookies.get("auth_token") and ct0)
    cookie_header = "; ".join(f"{k}={v}" for k, v in cookies.items())

    bundle = _CookieBundle(
        path=path,
        mtime=mtime,
        cookies=cookies,
        cookie_header=cookie_header,
        ct0=ct0,
        has_auth=has_auth,
        cooldown_until=cached.cooldown_until if cached else 0.0,
        cooldown_reason=cached.cooldown_reason if cached else "",
    )
    _cookie_cache[path] = bundle
    return bundle


def _acquire_cookie_bundle() -> _CookieBundle:
    """Select an available authenticated cookie bundle via round-robin."""
    global _cookie_rr_index, _no_cookie_warned
    paths = _get_cookie_file_paths()
    bundles: list[_CookieBundle] = []

    for p in paths:
        if not os.path.isfile(p):
            continue
        b = _parse_netscape_cookies(p)
        if b is not None and b.has_auth:
            bundles.append(b)

    if not bundles:
        if not _no_cookie_warned:
            _no_cookie_warned = True
            logger.warning("[Twitter] No valid X cookie file (auth_token + ct0) found in %s", paths)
        raise TwitterAuthError(
            "فایل کوکی معتبر توییتر/X (x.com_cookies.txt شامل auth_token و ct0) یافت نشد."
        )

    now = time.monotonic()
    n = len(bundles)
    for offset in range(n):
        idx = (_cookie_rr_index + offset) % n
        candidate = bundles[idx]
        if candidate.cooldown_until <= now:
            _cookie_rr_index = (idx + 1) % n
            return candidate

    soonest = min(bundles, key=lambda b: b.cooldown_until)
    if soonest.cooldown_reason == "auth":
        raise TwitterAuthError("نشست توییتر/X نیاز به تمدید کوکی دارد.")
    raise TwitterRateLimitError(
        "محدودیت موقت درخواست از سمت X اعمال شده است. لطفاً چند دقیقه دیگر تلاش کنید."
    )


def _trip_bundle_cooldown(bundle: _CookieBundle, reason: str, duration_sec: float) -> None:
    bundle.cooldown_until = time.monotonic() + duration_sec
    bundle.cooldown_reason = reason
    logger.warning(
        "[Twitter] Circuit breaker tripped (%s) for %s for %.0fs",
        reason,
        bundle.path,
        duration_sec,
    )


def _get_first_existing_cookie_path() -> str | None:
    for p in _get_cookie_file_paths():
        if os.path.isfile(p):
            return p
    return None


# =========================================================
# Pooled `primp` HTTP Client & Pacing
# =========================================================


def _get_primp_client(*, use_proxy: bool = True):
    if primp is None:
        raise TwitterError("کتابخانه primp روی سرور نصب نیست.")
    proxy = _get_proxy() if use_proxy else None
    attr_client = "x_primp_client" if use_proxy else "x_primp_direct_client"
    attr_proxy = "x_primp_proxy" if use_proxy else "x_primp_direct_proxy"
    cached_proxy = getattr(_thread_local, attr_proxy, None)
    client = getattr(_thread_local, attr_client, None)
    if client is None or cached_proxy != proxy:
        kwargs: dict[str, Any] = {
            "impersonate": "random",
            "timeout": X_HTTP_TIMEOUT_SEC,
        }
        if proxy:
            kwargs["proxy"] = proxy
        client = primp.Client(**kwargs)
        setattr(_thread_local, attr_client, client)
        setattr(_thread_local, attr_proxy, proxy)
    return client


async def _pace_x_api() -> None:
    global _x_last_request_ts
    async with _x_pace_lock:
        now = time.monotonic()
        jitter = random.uniform(0.03, 0.18)
        wait = (X_API_MIN_INTERVAL_SEC + jitter) - (now - _x_last_request_ts)
        if wait > 0:
            await asyncio.sleep(wait)
        _x_last_request_ts = time.monotonic()


def _build_gql_headers(bundle: _CookieBundle) -> dict[str, str]:
    return {
        "authorization": _PUBLIC_BEARER,
        "x-csrf-token": bundle.ct0,
        "x-twitter-active-user": "yes",
        "x-twitter-auth-type": "OAuth2Session",
        "x-twitter-client-language": "en",
        "cookie": bundle.cookie_header,
        "referer": "https://x.com/",
        "accept": "*/*",
    }


def _build_relay_variables(base_vars: dict[str, Any], pvs: list[str]) -> dict[str, Any]:
    out = dict(base_vars)
    for pv in pvs:
        out[pv] = True if "loggedin" in pv.lower() else False
    return out


# =========================================================
# Self-Healing Relay Operation Registry
# =========================================================


async def _ensure_ops_loaded() -> None:
    global _relay_ops_loaded_from_cache
    if _relay_ops_loaded_from_cache:
        return
    _relay_ops_loaded_from_cache = True
    cached = await cache_get(_RELAY_OPS_CACHE_KEY)
    if isinstance(cached, dict):
        for op_name, spec in cached.items():
            if (
                op_name in _relay_ops
                and isinstance(spec, dict)
                and isinstance(spec.get("id"), str)
                and spec["id"]
            ):
                _relay_ops[op_name] = {
                    "id": spec["id"],
                    "pvs": list(spec.get("pvs") or _relay_ops[op_name]["pvs"]),
                }


def _extract_relay_ops_from_js(js_text: str) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for m in re.finditer(
        r"params:\{id:`([A-Za-z0-9_-]{15,35})`,metadata:\{[^}]*\},name:`([^`]+)`,"
        r"operationKind:`query`,text:null(?:,providedVariables:\{([^}]*)\})?\}",
        js_text,
    ):
        qid, name, pv_raw = m.group(1), m.group(2), m.group(3) or ""
        pvs = re.findall(r"([A-Za-z0-9_]+):", pv_raw)
        found[name] = {"id": qid, "pvs": pvs}
    return found


def _discover_relay_ops_sync(cookie_header: str) -> dict[str, dict[str, Any]]:
    """Scan x-web JS bundles to refresh rotated Relay GraphQL query IDs."""
    client = _get_primp_client()
    needed = set(_DEFAULT_RELAY_OPS.keys())
    discovered: dict[str, dict[str, Any]] = {}

    r_home = client.get("https://x.com/openai", headers={"cookie": cookie_header})
    if r_home.status_code != 200:
        return discovered

    scripts = list(dict.fromkeys(re.findall(r'https://abs\.twimg\.com/[^"\'<> ]+\.js', r_home.text)))
    base_url = "https://abs.twimg.com/x-web/x-web/assets/"
    if scripts:
        m_base = re.match(r"(https://abs\.twimg\.com/[^\"'<> ]+/assets/)", scripts[0])
        if m_base:
            base_url = m_base.group(1)

    # 1. Inspect startup-dynamic for route chunks (/search and /$username/status/$id/)
    extra_chunks: list[str] = []
    for s_url in scripts:
        if "startup-dynamic" in s_url:
            resp = client.get(s_url)
            if resp.status_code != 200:
                continue
            dyn = resp.text
            for needle in ("E(`/search`)", "E(`/$username/status/$id/`)"):
                idx = dyn.find(needle)
                if idx != -1:
                    snip = dyn[max(0, idx - 900) : idx + 600]
                    for ch in re.findall(r"\./([A-Za-z0-9_-]+\.js)", snip):
                        extra_chunks.append(base_url + ch)

    visited: set[str] = set()
    queue: list[str] = list(dict.fromkeys(extra_chunks + scripts))
    max_scans = 180

    while queue and len(discovered) < len(needed) and len(visited) < max_scans:
        url = queue.pop(0)
        if url in visited:
            continue
        visited.add(url)
        try:
            resp = client.get(url)
            if resp.status_code != 200:
                continue
            txt = resp.text
        except Exception:
            continue

        ops = _extract_relay_ops_from_js(txt)
        for name in needed - set(discovered):
            if name in ops:
                discovered[name] = ops[name]

        # Follow 1-hop imports from route chunks (extra_chunks)
        if url in extra_chunks:
            for sub in re.findall(r"\./([A-Za-z0-9_-]+\.js)", txt)[:20]:
                sub_url = base_url + sub
                if sub_url not in visited:
                    queue.insert(0, sub_url)

    return discovered


async def _refresh_relay_ops(bundle: _CookieBundle) -> bool:
    global _relay_ops_last_refresh
    now = time.monotonic()
    if now - _relay_ops_last_refresh < _RELAY_OPS_REFRESH_COOLDOWN_SEC:
        return False

    async with _relay_ops_refresh_lock:
        now = time.monotonic()
        if now - _relay_ops_last_refresh < _RELAY_OPS_REFRESH_COOLDOWN_SEC:
            return False
        _relay_ops_last_refresh = now
        try:
            discovered = await asyncio.to_thread(_discover_relay_ops_sync, bundle.cookie_header)
            if discovered:
                for name, spec in discovered.items():
                    if name in _relay_ops and spec.get("id"):
                        _relay_ops[name] = spec
                await cache_set(_RELAY_OPS_CACHE_KEY, _relay_ops, ttl_sec=X_OPS_CACHE_TTL)
                logger.info("[Twitter] Refreshed Relay GraphQL ops: %s", list(discovered.keys()))
                return True
        except Exception as e:
            logger.warning("[Twitter] Failed refreshing Relay ops: %s", e)
    return False


# =========================================================
# Core GraphQL Executor (with Retry + Auto-Heal + Circuit Breaker)
# =========================================================


def _sync_gql_get(url: str, headers: dict[str, str]) -> tuple[int, str]:
    client = _get_primp_client(use_proxy=True)
    try:
        resp = client.get(url, headers=headers)
        return int(resp.status_code), resp.text
    except Exception as e:
        if _get_proxy() and "proxy" in str(e).lower():
            logger.warning("[Twitter] Proxy connect failed (%s); falling back to direct connection", e)
            direct_client = _get_primp_client(use_proxy=False)
            resp = direct_client.get(url, headers=headers)
            return int(resp.status_code), resp.text
        raise


async def _gql_query(op_name: str, base_vars: dict[str, Any]) -> dict[str, Any]:
    await _ensure_ops_loaded()

    for attempt in range(2):
        bundle = _acquire_cookie_bundle()
        spec = _relay_ops[op_name]
        qid = spec["id"]
        variables = _build_relay_variables(base_vars, spec["pvs"])
        url = (
            f"https://x.com/i/api/graphql/{qid}/{op_name}?"
            + urllib.parse.urlencode({"variables": json.dumps(variables, separators=(",", ":"))})
        )
        headers = _build_gql_headers(bundle)

        async with _X_API_SEMAPHORE:
            await _pace_x_api()
            try:
                status, body = await asyncio.wait_for(
                    asyncio.to_thread(_sync_gql_get, url, headers),
                    timeout=X_HTTP_TIMEOUT_SEC + 5.0,
                )
            except asyncio.TimeoutError:
                raise TwitterError("زمان پاسخ‌دهی سرور X به پایان رسید. لطفاً کمی بعد تلاش کنید.")
            except Exception as e:
                logger.warning("[Twitter] Network error on %s: %s", op_name, e)
                raise TwitterError("خطای ارتباط شبکه با سرور X.")

        if status == 200:
            try:
                data = json.loads(body)
            except Exception:
                raise TwitterError("پاسخ نامعتبر از سرور X دریافت شد.")
            if isinstance(data, dict):
                return data
            raise TwitterError("ساختار پاسخ سرور X نامعتبر بود.")

        if status == 429:
            _trip_bundle_cooldown(bundle, "rate_limit", X_CIRCUIT_429_COOLDOWN_SEC)
            # If another cookie is available in the pool, retry immediately
            if attempt == 0:
                try:
                    _acquire_cookie_bundle()
                    continue
                except TwitterError:
                    pass
            raise TwitterRateLimitError(
                "محدودیت موقت X (429). لطفاً چند دقیقه دیگر دوباره تلاش کنید."
            )

        if status in (401, 403):
            _trip_bundle_cooldown(bundle, "auth", X_CIRCUIT_AUTH_COOLDOWN_SEC)
            if attempt == 0:
                try:
                    _acquire_cookie_bundle()
                    continue
                except TwitterError:
                    pass
            raise TwitterAuthError(
                "کوکی توییتر/X منقضی شده یا نیاز به ورود مجدد دارد."
            )

        if status in (400, 404, 422) and attempt == 0:
            logger.warning(
                "[Twitter] %s returned HTTP %s (body=%s); attempting Relay op refresh...",
                op_name,
                status,
                body[:180],
            )
            refreshed = await _refresh_relay_ops(bundle)
            if refreshed:
                continue

        logger.warning("[Twitter] %s failed with HTTP %s: %s", op_name, status, body[:200])
        raise TwitterError(f"خطای سرویس X (کد {status}). لطفاً دوباره تلاش کنید.")

    raise TwitterError("دریافت اطلاعات از X با خطا مواجه شد.")


# =========================================================
# Tweet & Media Normalizers (2026 x-web Relay + Legacy Dual)
# =========================================================


def _unwrap_tweet_result(node: Any) -> dict[str, Any] | None:
    if not isinstance(node, dict):
        return None
    tname = node.get("__typename")
    if tname == "TweetWithVisibilityResults" and isinstance(node.get("tweet"), dict):
        node = node["tweet"]
        tname = node.get("__typename")
    if tname == "TweetTombstone" or not node.get("rest_id"):
        return None
    return node


def _extract_media_list(tr: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract normalized photos, videos (with MP4 variants), and GIFs from a tweet result."""
    raw_media = (
        tr.get("media_entities2")
        or ((tr.get("legacy") or {}).get("extended_entities") or {}).get("media")
        or ((tr.get("legacy") or {}).get("entities") or {}).get("media")
        or []
    )
    if not isinstance(raw_media, list):
        return []

    items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for m in raw_media:
        if not isinstance(m, dict):
            continue
        mid = str(m.get("id_str") or m.get("media_key") or m.get("media_url_https") or "")
        if mid and mid in seen_ids:
            continue
        if mid:
            seen_ids.add(mid)

        mtype = str(m.get("type") or "").lower()
        thumb_url = str(m.get("media_url_https") or "")

        if mtype == "photo" and thumb_url:
            orig_url = thumb_url
            if "pbs.twimg.com/media/" in orig_url and "name=" not in orig_url:
                sep = "&" if "?" in orig_url else "?"
                orig_url = f"{orig_url}{sep}name=orig"
            items.append(
                {
                    "type": "photo",
                    "url": orig_url,
                    "thumb_url": thumb_url,
                }
            )
        elif mtype in ("video", "animated_gif"):
            vinfo = m.get("video_info") or {}
            variants_raw = vinfo.get("variants") or []
            mp4s = [
                {
                    "url": str(v.get("url") or ""),
                    "bitrate": int(v.get("bitrate") or 0),
                }
                for v in variants_raw
                if isinstance(v, dict)
                and str(v.get("content_type") or "").lower() == "video/mp4"
                and v.get("url")
            ]
            mp4s.sort(key=lambda x: x["bitrate"], reverse=True)
            best_url = mp4s[0]["url"] if mp4s else ""
            # Also pick a mid/720p friendly variant (~1.5-3 Mbps) when top variant is huge 1080p+
            mid_url = best_url
            for v in mp4s:
                if 0 < v["bitrate"] <= 2_500_000:
                    mid_url = v["url"]
                    break
            items.append(
                {
                    "type": "gif" if mtype == "animated_gif" else "video",
                    "url": best_url,
                    "fallback_url": mid_url,
                    "thumb_url": thumb_url,
                    "duration_ms": int(vinfo.get("duration_millis") or 0),
                    "variants": mp4s[:4],
                }
            )

    return items


def _clean_tweet_text(tr: dict[str, Any]) -> str:
    """Extract full tweet text (preferring note_tweet for >280 char posts) and expand t.co URLs."""
    note_res = ((tr.get("note_tweet") or {}).get("note_tweet_results") or {}).get("result") or {}
    note_text = note_res.get("text") if isinstance(note_res, dict) else None

    details = tr.get("details") or {}
    legacy = tr.get("legacy") or {}
    raw_text = str(note_text or details.get("full_text") or legacy.get("full_text") or "")
    if not raw_text:
        return ""

    # Replace t.co links with expanded URLs
    url_entities: list[dict[str, Any]] = []
    for src in (
        (note_res.get("entity_set") or {}).get("urls") if isinstance(note_res, dict) else None,
        tr.get("url_entities"),
        (legacy.get("entities") or {}).get("urls"),
    ):
        if isinstance(src, list):
            url_entities.extend(u for u in src if isinstance(u, dict))

    for ue in url_entities:
        short_u = ue.get("url")
        exp_u = ue.get("expanded_url") or ue.get("display_url")
        if short_u and exp_u:
            raw_text = raw_text.replace(str(short_u), str(exp_u))

    # Strip trailing media t.co links (they only point back to the tweet's own attached media)
    media_raw = (
        tr.get("media_entities2")
        or ((legacy.get("entities") or {}).get("media"))
        or []
    )
    for m in media_raw:
        if isinstance(m, dict) and m.get("url"):
            raw_text = raw_text.replace(str(m["url"]), "")

    # Also strip any lone trailing t.co link when media is attached
    if media_raw:
        raw_text = re.sub(r"\s*https?://t\.co/[A-Za-z0-9]+\s*$", "", raw_text)

    text = _html.unescape(raw_text).strip()
    return text


def _parse_tweet_node(node: Any, *, include_quoted: bool = True) -> dict[str, Any] | None:
    tr = _unwrap_tweet_result(node)
    if tr is None:
        return None

    # Handle retweets cleanly by unwrapping the original tweet while recording who retweeted
    retweeted_by = ""
    rt_res = (
        ((tr.get("legacy") or {}).get("retweeted_status_result") or {}).get("result")
        or (tr.get("retweeted_status_result") or {}).get("result")
    )
    if rt_res:
        rt_inner = _unwrap_tweet_result(rt_res)
        if rt_inner:
            outer_user = ((tr.get("core") or {}).get("user_results") or {}).get("result") or {}
            outer_core = outer_user.get("core") or outer_user.get("legacy") or {}
            retweeted_by = str(outer_core.get("screen_name") or "")
            tr = rt_inner

    tweet_id = str(tr.get("rest_id") or "")
    if not tweet_id:
        return None

    user_res = ((tr.get("core") or {}).get("user_results") or {}).get("result") or {}
    user_core = user_res.get("core") or {}
    user_leg = user_res.get("legacy") or {}
    author_handle = str(user_core.get("screen_name") or user_leg.get("screen_name") or "")
    author_name = str(user_core.get("name") or user_leg.get("name") or author_handle or "کاربر X")
    is_verified = bool(
        user_res.get("is_blue_verified")
        or (user_res.get("verification") or {}).get("is_blue_verified")
        or user_leg.get("verified")
    )

    details = tr.get("details") or {}
    legacy = tr.get("legacy") or {}
    counts = tr.get("counts") or {}
    views_obj = tr.get("views") or {}

    def _int(val: Any) -> int:
        try:
            return int(val or 0)
        except Exception:
            return 0

    likes = _int(counts.get("favorite_count") if counts.get("favorite_count") is not None else legacy.get("favorite_count"))
    retweets = _int(counts.get("retweet_count") if counts.get("retweet_count") is not None else legacy.get("retweet_count"))
    replies = _int(counts.get("reply_count") if counts.get("reply_count") is not None else legacy.get("reply_count"))
    bookmarks = _int(counts.get("bookmark_count") if counts.get("bookmark_count") is not None else legacy.get("bookmark_count"))
    views = _int(views_obj.get("count"))

    created_at_ms = _int(details.get("created_at_ms"))
    created_at_str = _format_timestamp_ms(created_at_ms, legacy.get("created_at"))

    text = _clean_tweet_text(tr)
    media = _extract_media_list(tr)

    quoted: dict[str, Any] | None = None
    if include_quoted:
        q_node = (tr.get("quoted_status_result") or {}).get("result")
        if q_node:
            q_parsed = _parse_tweet_node(q_node, include_quoted=False)
            if q_parsed:
                quoted = {
                    "id": q_parsed["id"],
                    "author_handle": q_parsed["author_handle"],
                    "author_name": q_parsed["author_name"],
                    "text": _truncate_text(q_parsed["text"], 280),
                    "url": q_parsed["url"],
                }

    url = (
        f"https://x.com/{author_handle}/status/{tweet_id}"
        if author_handle
        else f"https://x.com/i/status/{tweet_id}"
    )

    conv_id = str(legacy.get("conversation_id_str") or tweet_id)
    in_reply_to = str(legacy.get("in_reply_to_status_id_str") or "")

    return {
        "id": tweet_id,
        "url": url,
        "author_handle": author_handle,
        "author_name": author_name,
        "is_verified": is_verified,
        "retweeted_by": retweeted_by,
        "text": text,
        "preview": _truncate_text(text, 110) or ("🎬 ویدیو" if media else "توییت بدون متن"),
        "likes": likes,
        "retweets": retweets,
        "replies": replies,
        "bookmarks": bookmarks,
        "views": views,
        "created_at_ms": created_at_ms,
        "created_at": created_at_str,
        "conversation_id": conv_id,
        "in_reply_to": in_reply_to,
        "media": media,
        "quoted": quoted,
    }


def _extract_timeline_entries(instructions: list[Any]) -> tuple[list[dict[str, Any]], str | None]:
    """Extract ordered tweets and bottom pagination cursor from X timeline instructions."""
    tweets: list[dict[str, Any]] = []
    seen: set[str] = set()
    bottom_cursor: str | None = None

    def _add_tweet_node(t_node: Any) -> None:
        parsed = _parse_tweet_node(t_node)
        if parsed and parsed["id"] not in seen:
            seen.add(parsed["id"])
            tweets.append(parsed)

    def _inspect_item_content(ic: dict[str, Any]) -> None:
        nonlocal bottom_cursor
        if not isinstance(ic, dict):
            return
        tname = ic.get("__typename")
        if tname == "TimelineTimelineCursor" and str(ic.get("cursorType") or ic.get("cursor_type") or "").lower() == "bottom":
            val = ic.get("value")
            if val:
                bottom_cursor = str(val)
            return
        tr = (ic.get("tweet_results") or {}).get("result")
        if tr:
            _add_tweet_node(tr)

    for inst in instructions or []:
        if not isinstance(inst, dict):
            continue
        itype = inst.get("__typename")
        if itype == "TimelinePinEntry":
            ent = inst.get("entry") or {}
            content = ent.get("content") or {}
            _inspect_item_content(content.get("itemContent") or content.get("content") or {})
        elif itype in ("TimelineAddEntries", "TimelineAddToModule"):
            entries = inst.get("entries") or inst.get("moduleItems") or []
            for ent in entries:
                if not isinstance(ent, dict):
                    continue
                eid = str(ent.get("entry_id") or ent.get("entryId") or "")
                # Skip promoted ads
                if "promoted" in eid.lower():
                    continue
                content = ent.get("content") or ent.get("item") or {}
                ctype = content.get("__typename")
                if ctype == "TimelineTimelineCursor":
                    if str(content.get("cursorType") or content.get("cursor_type") or "").lower() == "bottom":
                        if content.get("value"):
                            bottom_cursor = str(content["value"])
                elif ctype == "TimelineTimelineItem":
                    _inspect_item_content(content.get("itemContent") or content.get("content") or {})
                elif ctype == "TimelineTimelineModule":
                    for sub in content.get("items") or []:
                        if not isinstance(sub, dict):
                            continue
                        sub_eid = str(sub.get("entry_id") or sub.get("entryId") or "")
                        if "promoted" in sub_eid.lower():
                            continue
                        sub_item = sub.get("item") or {}
                        _inspect_item_content(sub_item.get("itemContent") or sub_item.get("content") or {})

    return tweets, bottom_cursor


# =========================================================
# Feature 1: Latest Tweets of a User (@username)
# =========================================================


async def _fetch_user_tweets_uncached(username: str, limit: int) -> dict[str, Any]:
    # Fetch profile metadata and latest tweets concurrently (2 fast ~200ms HTTP calls)
    profile_task = asyncio.create_task(
        _gql_query("UserByScreenName", {"screenName": username, "withIdentity": True})
    )
    timeline_task = asyncio.create_task(
        _gql_query(
            "UserOriginalsTimeline",
            {"screenName": username, "count": max(limit + 5, 15), "sortByMostLiked": False},
        )
    )

    profile_raw, timeline_raw = await asyncio.gather(
        profile_task, timeline_task, return_exceptions=True
    )

    # Propagate auth / rate-limit errors if both failed
    if isinstance(timeline_raw, Exception) and isinstance(profile_raw, Exception):
        raise timeline_raw

    user_meta: dict[str, Any] = {
        "username": username,
        "name": username,
        "bio": "",
        "followers": 0,
        "following": 0,
        "is_verified": False,
        "protected": False,
    }

    if isinstance(profile_raw, dict):
        ur = ((profile_raw.get("data") or {}).get("user_result_by_screen_name") or {}).get("result") or {}
        if not ur or ur.get("__typename") == "UserUnavailable":
            reason = str(ur.get("reason") or "").lower()
            if "suspend" in reason:
                raise TwitterProtectedError(f"حساب کاربری @{username} توسط X تعلیق (Suspended) شده است.")
            raise TwitterNotFoundError(f"حساب کاربری @{username} پیدا نشد.")
        ucore = ur.get("core") or {}
        uleg = ur.get("legacy") or {}
        rel = ur.get("relationship_counts") or {}
        privacy = ur.get("privacy") or {}
        is_protected = bool(privacy.get("protected") or uleg.get("protected"))
        user_meta.update(
            {
                "username": str(ucore.get("screen_name") or uleg.get("screen_name") or username),
                "name": str(ucore.get("name") or uleg.get("name") or username),
                "bio": str((ur.get("profile_bio") or {}).get("description") or uleg.get("description") or "").strip(),
                "followers": int(rel.get("followers") or uleg.get("followers_count") or 0),
                "following": int(rel.get("following") or uleg.get("friends_count") or 0),
                "is_verified": bool(
                    ur.get("is_blue_verified")
                    or (ur.get("verification") or {}).get("is_blue_verified")
                    or uleg.get("verified")
                ),
                "protected": is_protected,
            }
        )
        if is_protected:
            raise TwitterProtectedError(f"حساب کاربری @{user_meta['username']} خصوصی (Protected) است.")

    if isinstance(timeline_raw, Exception):
        raise timeline_raw

    tl_user = ((timeline_raw.get("data") or {}).get("user_result_by_screen_name") or {}).get("result") or {}
    if not tl_user or tl_user.get("__typename") == "UserUnavailable":
        raise TwitterNotFoundError(f"حساب کاربری @{username} پیدا نشد.")

    instructions = (
        ((tl_user.get("profile_user_originals_timeline") or {}).get("timeline") or {}).get("instructions")
        or []
    )
    tweets, _ = _extract_timeline_entries(instructions)

    # Keep only the user's own tweets/threads (and sort newest first while keeping pinned if present)
    tweets = tweets[:limit]
    return {
        **user_meta,
        "items": tweets,
    }


async def get_twitter_user_tweets(username_raw: str, limit: int = 10) -> dict[str, Any]:
    """
    Fetch latest tweets of an X user with L2 Redis cache, negative cache, and singleflight deduplication.
    """
    username = extract_twitter_username(username_raw)
    if not username:
        raise TwitterNotFoundError("نام کاربری وارد شده نامعتبر است.")

    limit = max(1, min(int(limit), 15))
    cache_key = f"x:profile:v1:{username}:{limit}"
    neg_key = f"x:profile:neg:v1:{username}"

    cached = await cache_get(cache_key)
    if isinstance(cached, dict) and "items" in cached:
        return cached

    neg = await cache_get(neg_key)
    if isinstance(neg, dict):
        reason = neg.get("reason")
        if reason == "protected":
            raise TwitterProtectedError(neg.get("msg") or f"حساب @{username} خصوصی یا تعلیق‌شده است.")
        if reason == "not_found":
            raise TwitterNotFoundError(f"حساب کاربری @{username} پیدا نشد.")

    existing = _inflight_profiles.get(cache_key)
    if existing is not None and not existing.done():
        return await asyncio.shield(existing)

    async def _run() -> dict[str, Any]:
        try:
            res = await _fetch_user_tweets_uncached(username, limit)
            await cache_set(cache_key, res, ttl_sec=X_PROFILE_CACHE_TTL)
            return res
        except TwitterProtectedError as e:
            await cache_set(neg_key, {"reason": "protected", "msg": str(e)}, ttl_sec=X_NEGATIVE_CACHE_TTL)
            raise
        except TwitterNotFoundError:
            await cache_set(neg_key, {"reason": "not_found"}, ttl_sec=X_NEGATIVE_CACHE_TTL)
            raise

    task = asyncio.create_task(_run())
    _inflight_profiles[cache_key] = task
    try:
        return await asyncio.shield(task)
    finally:
        if _inflight_profiles.get(cache_key) is task:
            _inflight_profiles.pop(cache_key, None)


# =========================================================
# Feature 2: Global Search in X (Top & Latest)
# =========================================================


async def _search_twitter_uncached(query: str, product: str, limit: int) -> list[dict[str, Any]]:
    prod = "Latest" if str(product).lower() == "latest" else "Top"
    raw = await _gql_query(
        "SearchByRawQuery",
        {
            "rawQuery": query,
            "count": max(limit + 5, 15),
            "product": prod,
            "querySource": "typed_query",
            "withMediaGridTweet": False,
        },
    )
    instructions = (
        (((raw.get("data") or {}).get("search_by_raw_query") or {}).get("search_timeline") or {})
        .get("timeline", {})
        .get("instructions")
        or []
    )
    tweets, _ = _extract_timeline_entries(instructions)
    return tweets[:limit]


async def search_twitter(
    query_raw: str,
    *,
    product: str = "Top",
    limit: int = 10,
) -> list[dict[str, Any]]:
    """
    Search tweets globally in X (product='Top' or 'Latest') with Redis caching and singleflight.
    """
    query = normalize_search_query(query_raw)
    if not query:
        return []

    prod = "Latest" if str(product).lower() == "latest" else "Top"
    limit = max(1, min(int(limit), 15))
    cache_key = f"x:search:v1:{prod.lower()}:{query.lower()}:{limit}"

    cached = await cache_get(cache_key)
    if isinstance(cached, list):
        return cached

    existing = _inflight_searches.get(cache_key)
    if existing is not None and not existing.done():
        return await asyncio.shield(existing)

    async def _run() -> list[dict[str, Any]]:
        items = await _search_twitter_uncached(query, prod, limit)
        ttl = X_SEARCH_CACHE_TTL if items else X_NEGATIVE_CACHE_TTL
        await cache_set(cache_key, items, ttl_sec=ttl)
        return items

    task = asyncio.create_task(_run())
    _inflight_searches[cache_key] = task
    try:
        return await asyncio.shield(task)
    finally:
        if _inflight_searches.get(cache_key) is task:
            _inflight_searches.pop(cache_key, None)


# =========================================================
# Feature 3: Thread Reader (Full Chronological Self-Thread)
# =========================================================


async def _resolve_short_tco_url(raw: str) -> str:
    """Resolve https://t.co/... short links to the final x.com/twitter.com URL."""
    m = _TCO_URL_RE.search(raw or "")
    if not m:
        return raw
    short_url = m.group(0)
    session = await get_http_session()
    proxy = _get_proxy()
    kwargs: dict[str, Any] = {
        "allow_redirects": True,
        "timeout": aiohttp.ClientTimeout(total=10),
        "headers": {"User-Agent": "Mozilla/5.0"},
    }
    if proxy and proxy.startswith(("http://", "https://")):
        kwargs["proxy"] = proxy
    try:
        async with session.get(short_url, **kwargs) as resp:
            return str(resp.url)
    except Exception:
        return raw


async def _fetch_fxtwitter_fallback(tweet_id: str) -> dict[str, Any] | None:
    """Public fallback via api.fxtwitter.com when cookies are temporarily unavailable."""
    session = await get_http_session()
    proxy = _get_proxy()
    kwargs: dict[str, Any] = {
        "timeout": aiohttp.ClientTimeout(total=12),
        "headers": {"User-Agent": "BaleDownloaderBot/1.0"},
    }
    if proxy and proxy.startswith(("http://", "https://")):
        kwargs["proxy"] = proxy
    try:
        async with session.get(f"https://api.fxtwitter.com/i/status/{tweet_id}", **kwargs) as resp:
            if resp.status != 200:
                return None
            data = await resp.json(content_type=None)
            tw = data.get("tweet") if isinstance(data, dict) else None
            if not isinstance(tw, dict):
                return None
            author = tw.get("author") or {}
            media_obj = tw.get("media") or {}
            media_list: list[dict[str, Any]] = []
            for p in media_obj.get("photos") or []:
                if isinstance(p, dict) and p.get("url"):
                    media_list.append({"type": "photo", "url": p["url"], "thumb_url": p["url"]})
            for v in media_obj.get("videos") or []:
                if isinstance(v, dict) and v.get("url"):
                    mtype = "gif" if v.get("type") == "gif" else "video"
                    media_list.append(
                        {
                            "type": mtype,
                            "url": v["url"],
                            "fallback_url": v["url"],
                            "thumb_url": v.get("thumbnail_url") or "",
                            "duration_ms": int((v.get("duration") or 0) * 1000),
                            "variants": [{"url": v["url"], "bitrate": 0}],
                        }
                    )
            handle = str(author.get("screen_name") or "")
            tid = str(tw.get("id") or tweet_id)
            text = str(tw.get("text") or "").strip()
            return {
                "id": tid,
                "url": f"https://x.com/{handle}/status/{tid}" if handle else f"https://x.com/i/status/{tid}",
                "author_handle": handle,
                "author_name": str(author.get("name") or handle or "کاربر X"),
                "is_verified": False,
                "retweeted_by": "",
                "text": text,
                "preview": _truncate_text(text, 110),
                "likes": int(tw.get("likes") or 0),
                "retweets": int(tw.get("retweets") or 0),
                "replies": int(tw.get("replies") or 0),
                "bookmarks": int(tw.get("bookmarks") or 0),
                "views": int(tw.get("views") or 0),
                "created_at_ms": int((tw.get("created_timestamp") or 0) * 1000),
                "created_at": str(tw.get("created_at") or ""),
                "conversation_id": tid,
                "in_reply_to": str(tw.get("replying_to_status") or ""),
                "media": media_list,
                "quoted": None,
            }
    except Exception:
        return None


def _extract_thread_from_detail(
    raw: dict[str, Any],
    focal_id: str,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], str | None]:
    """
    Parse TweetDetail payload and extract:
      (focal_tweet, ordered_self_thread_tweets, next_cursor)
    Works whether the user gave the first, middle, or last tweet of a thread.
    """
    data = raw.get("data") or {}
    instructions = (data.get("threaded_conversation_with_injections_v2") or {}).get("instructions") or []

    # 1. Identify focal tweet & all timeline entries in order
    focal_tweet: dict[str, Any] | None = None
    fallback_focal = _parse_tweet_node((data.get("tweet_result_by_rest_id") or {}).get("result"))
    if fallback_focal and fallback_focal["id"] == focal_id:
        focal_tweet = fallback_focal

    ordered_entries: list[tuple[str, list[dict[str, Any]]]] = []
    bottom_cursor: str | None = None

    for inst in instructions:
        if not isinstance(inst, dict):
            continue
        if inst.get("__typename") not in ("TimelineAddEntries", "TimelineAddToModule"):
            continue
        for ent in inst.get("entries") or inst.get("moduleItems") or []:
            if not isinstance(ent, dict):
                continue
            eid = str(ent.get("entry_id") or ent.get("entryId") or "")
            if "promoted" in eid.lower():
                continue
            content = ent.get("content") or ent.get("item") or {}
            ctype = content.get("__typename")

            if ctype == "TimelineTimelineCursor":
                if str(content.get("cursorType") or content.get("cursor_type") or "").lower() in ("bottom", "showmorethreads"):
                    if content.get("value"):
                        bottom_cursor = str(content["value"])
                continue

            if ctype == "TimelineTimelineItem":
                ic = content.get("itemContent") or content.get("content") or {}
                if ic.get("__typename") == "TimelineTimelineCursor":
                    if str(ic.get("cursorType") or ic.get("cursor_type") or "").lower() in ("bottom", "showmorethreads"):
                        if ic.get("value"):
                            bottom_cursor = str(ic["value"])
                    continue
                parsed = _parse_tweet_node((ic.get("tweet_results") or {}).get("result"))
                if parsed:
                    if parsed["id"] == focal_id:
                        focal_tweet = parsed
                    ordered_entries.append((eid, [parsed]))

            elif ctype == "TimelineTimelineModule":
                mod_tweets: list[dict[str, Any]] = []
                for sub in content.get("items") or []:
                    if not isinstance(sub, dict):
                        continue
                    sub_item = sub.get("item") or {}
                    ic = sub_item.get("itemContent") or sub_item.get("content") or {}
                    if ic.get("__typename") == "TimelineTimelineCursor":
                        if str(ic.get("cursorType") or ic.get("cursor_type") or "").lower() in ("bottom", "showmorethreads"):
                            if ic.get("value"):
                                bottom_cursor = str(ic["value"])
                        continue
                    parsed = _parse_tweet_node((ic.get("tweet_results") or {}).get("result"))
                    if parsed:
                        if parsed["id"] == focal_id:
                            focal_tweet = parsed
                        mod_tweets.append(parsed)
                if mod_tweets:
                    ordered_entries.append((eid, mod_tweets))

    if focal_tweet is None:
        return None, [], None

    focal_author = (focal_tweet.get("author_handle") or "").lower()
    focal_conv = str(focal_tweet.get("conversation_id") or focal_id)

    # 2. Collect ancestor tweets (entries before focal tweet) + focal tweet + self-thread continuations
    ancestors: list[dict[str, Any]] = []
    continuations: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    passed_focal = False

    for eid, group in ordered_entries:
        group_has_focal = any(t["id"] == focal_id for t in group)
        if group_has_focal:
            for t in group:
                if t["id"] == focal_id:
                    passed_focal = True
                    continue
                if not passed_focal:
                    if t["id"] not in seen_ids:
                        seen_ids.add(t["id"])
                        ancestors.append(t)
                else:
                    if (t.get("author_handle") or "").lower() == focal_author and t["id"] not in seen_ids:
                        seen_ids.add(t["id"])
                        continuations.append(t)
            continue

        if not passed_focal:
            # Ancestor chain above focal tweet (keep same-author thread parents, or direct parent context)
            for t in group:
                if (
                    (t.get("author_handle") or "").lower() == focal_author
                    and str(t.get("conversation_id") or "") == focal_conv
                    and t["id"] not in seen_ids
                ):
                    seen_ids.add(t["id"])
                    ancestors.append(t)
        else:
            # Below focal tweet: take self-thread module(s) authored by the same author
            if not group:
                continue
            first_author = (group[0].get("author_handle") or "").lower()
            if first_author == focal_author and str(group[0].get("conversation_id") or "") == focal_conv:
                for t in group:
                    if (t.get("author_handle") or "").lower() == focal_author and t["id"] not in seen_ids:
                        seen_ids.add(t["id"])
                        continuations.append(t)
                    else:
                        # Stop inside a conversation module once another user replies
                        break

    thread_tweets = ancestors + [focal_tweet] + continuations
    # Deduplicate preserving chronological order
    final_tweets: list[dict[str, Any]] = []
    final_seen: set[str] = set()
    for t in thread_tweets:
        if t["id"] not in final_seen:
            final_seen.add(t["id"])
            final_tweets.append(t)

    # Sort by numeric tweet ID (Twitter Snowflake IDs are strictly monotonic in creation time!)
    final_tweets.sort(key=lambda t: int(t["id"]) if str(t["id"]).isdigit() else 0)
    return focal_tweet, final_tweets, bottom_cursor


async def _fetch_thread_uncached(tweet_id: str, max_tweets: int) -> dict[str, Any]:
    try:
        raw = await _gql_query(
            "TweetDetail",
            {
                "focalTweetId": tweet_id,
                "rankingMode": "Relevance",
                "withFocalTweet": True,
            },
        )
    except (TwitterAuthError, TwitterRateLimitError):
        # Graceful public fallback for single tweet when cookies are unavailable
        fb = await _fetch_fxtwitter_fallback(tweet_id)
        if fb:
            return {
                "root_id": fb["id"],
                "focal_id": tweet_id,
                "author_handle": fb["author_handle"],
                "author_name": fb["author_name"],
                "is_verified": fb["is_verified"],
                "url": fb["url"],
                "tweets": [fb],
                "partial_fallback": True,
            }
        raise

    focal, tweets, cursor = _extract_thread_from_detail(raw, tweet_id)
    if focal is None or not tweets:
        raise TwitterNotFoundError("توییت یا رشته توییت مورد نظر پیدا نشد (ممکن است حذف شده یا اکانت خصوصی باشد).")

    # If the user linked a middle/end tweet and the thread started earlier or continues further,
    # walk up to 2 extra hops from the tail tweet if cursor/continuation exists
    focal_author = (focal.get("author_handle") or "").lower()
    focal_conv = str(focal.get("conversation_id") or tweet_id)
    seen_ids = {t["id"] for t in tweets}

    # If focal_conv != root tweet we found, also fetch from conversation root to get full beginning
    if focal_conv and focal_conv != tweets[0]["id"] and len(tweets) < max_tweets:
        try:
            root_raw = await _gql_query(
                "TweetDetail",
                {
                    "focalTweetId": focal_conv,
                    "rankingMode": "Relevance",
                    "withFocalTweet": True,
                },
            )
            _, root_tweets, _ = _extract_thread_from_detail(root_raw, focal_conv)
            for rt in root_tweets:
                if (
                    (rt.get("author_handle") or "").lower() == focal_author
                    and rt["id"] not in seen_ids
                ):
                    seen_ids.add(rt["id"])
                    tweets.append(rt)
            tweets.sort(key=lambda t: int(t["id"]) if str(t["id"]).isdigit() else 0)
        except Exception:
            pass

    # Follow continuation from the last tweet in thread if thread is long (up to 2 extra hops)
    hops = 0
    while len(tweets) >= 6 and len(tweets) < max_tweets and hops < 2:
        hops += 1
        tail_id = tweets[-1]["id"]
        if tail_id == tweet_id:
            break
        try:
            more_raw = await _gql_query(
                "TweetDetail",
                {
                    "focalTweetId": tail_id,
                    "rankingMode": "Relevance",
                    "withFocalTweet": True,
                },
            )
            _, more_tweets, _ = _extract_thread_from_detail(more_raw, tail_id)
            added = 0
            for mt in more_tweets:
                if (
                    (mt.get("author_handle") or "").lower() == focal_author
                    and str(mt.get("conversation_id") or "") == focal_conv
                    and mt["id"] not in seen_ids
                ):
                    seen_ids.add(mt["id"])
                    tweets.append(mt)
                    added += 1
            if added == 0:
                break
            tweets.sort(key=lambda t: int(t["id"]) if str(t["id"]).isdigit() else 0)
        except Exception:
            break

    tweets = tweets[:max_tweets]
    root = tweets[0]
    return {
        "root_id": root["id"],
        "focal_id": tweet_id,
        "author_handle": root["author_handle"] or focal["author_handle"],
        "author_name": root["author_name"] or focal["author_name"],
        "is_verified": bool(root.get("is_verified") or focal.get("is_verified")),
        "url": root["url"],
        "tweets": tweets,
        "partial_fallback": False,
    }


async def get_twitter_thread(url_or_id: str, max_tweets: int = 25) -> dict[str, Any]:
    """
    Read a full Twitter/X thread from any tweet URL (including t.co) or tweet ID.
    Uses L2 Redis cache + negative cache + singleflight coalescing.
    """
    resolved = url_or_id.strip()
    if _TCO_URL_RE.search(resolved) and not extract_tweet_id(resolved):
        resolved = await _resolve_short_tco_url(resolved)

    tweet_id = extract_tweet_id(resolved)
    if not tweet_id:
        raise TwitterNotFoundError("لینک یا شناسه توییت نامعتبر است.")

    max_tweets = max(1, min(int(max_tweets), 35))
    cache_key = f"x:thread:v1:{tweet_id}:{max_tweets}"
    neg_key = f"x:thread:neg:v1:{tweet_id}"

    cached = await cache_get(cache_key)
    if isinstance(cached, dict) and cached.get("tweets"):
        return cached

    neg = await cache_get(neg_key)
    if isinstance(neg, dict):
        raise TwitterNotFoundError(neg.get("msg") or "توییت یا رشته توییت پیدا نشد.")

    existing = _inflight_threads.get(cache_key)
    if existing is not None and not existing.done():
        return await asyncio.shield(existing)

    async def _run() -> dict[str, Any]:
        try:
            res = await _fetch_thread_uncached(tweet_id, max_tweets)
            ttl = X_THREAD_CACHE_TTL if not res.get("partial_fallback") else 180
            await cache_set(cache_key, res, ttl_sec=ttl)
            return res
        except TwitterNotFoundError as e:
            await cache_set(neg_key, {"msg": str(e)}, ttl_sec=X_NEGATIVE_CACHE_TTL)
            raise

    task = asyncio.create_task(_run())
    _inflight_threads[cache_key] = task
    try:
        return await asyncio.shield(task)
    finally:
        if _inflight_threads.get(cache_key) is task:
            _inflight_threads.pop(cache_key, None)


# =========================================================
# Media Downloader (Direct CDN Streaming + yt-dlp Fallback)
# =========================================================


def _get_ytdlp_cmd() -> list[str]:
    which = shutil.which("yt-dlp")
    if which:
        return [which]
    venv_dir = os.path.dirname(sys.executable)
    for name in ("yt-dlp.exe", "yt-dlp"):
        candidate = os.path.join(venv_dir, name)
        if os.path.exists(candidate):
            return [candidate]
    return [sys.executable, "-m", "yt_dlp"]


def _cleanup_prefix(req_id: str) -> None:
    for path in glob.glob(os.path.join(DOWNLOAD_DIR, f"{req_id}_*")):
        try:
            os.remove(path)
        except OSError:
            pass


async def _download_cdn_url(
    url: str,
    req_id: str,
    *,
    default_ext: str = "mp4",
    timeout_sec: float = 45.0,
) -> str | None:
    if not url or not url.startswith(("http://", "https://")):
        return None
    session = await get_http_session()
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "Referer": "https://x.com/",
    }
    proxy = _get_proxy()
    kwargs: dict[str, Any] = {
        "headers": headers,
        "timeout": aiohttp.ClientTimeout(total=timeout_sec),
    }
    if proxy and proxy.startswith(("http://", "https://")):
        kwargs["proxy"] = proxy

    try:
        async with session.get(url, **kwargs) as resp:
            if resp.status != 200:
                return None
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "mp4" in ctype or "video" in ctype:
                ext = "mp4"
            elif "png" in ctype:
                ext = "png"
            elif "webp" in ctype:
                ext = "webp"
            elif "jpeg" in ctype or "jpg" in ctype:
                ext = "jpg"
            else:
                ext = default_ext
            out_path = os.path.join(DOWNLOAD_DIR, f"{req_id}.{ext}")
            written = await stream_aiohttp_to_file(
                resp, out_path, chunk_size=512 * 1024, max_bytes=X_MAX_BYTES
            )
            if written and written > 512:
                return out_path
            await remove_file_async(out_path)
            return None
    except Exception as e:
        logger.debug("[Twitter] CDN download failed for %s: %s", url[:80], e)
        return None


async def _download_via_ytdlp(tweet_url: str, req_id: str, timeout_sec: float = 55.0) -> str | None:
    cmd = _get_ytdlp_cmd() + [
        "--no-playlist",
        "--no-warnings",
        "-f",
        "best[ext=mp4]/best",
        "-o",
        os.path.join(DOWNLOAD_DIR, f"{req_id}_yt.%(ext)s"),
    ]
    cookie_path = _get_first_existing_cookie_path()
    if cookie_path:
        cmd.extend(["--cookies", cookie_path])
    proxy = _get_proxy()
    if proxy:
        cmd.extend(["--proxy", proxy])
    cmd.append(tweet_url)

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await asyncio.to_thread(_cleanup_prefix, req_id)
        return None

    files = [
        f
        for f in glob.glob(os.path.join(DOWNLOAD_DIR, f"{req_id}_yt.*"))
        if not f.endswith((".part", ".ytdl", ".temp"))
    ]
    if not files:
        return None
    files.sort(key=os.path.getsize, reverse=True)
    return files[0]


async def async_download_twitter_media(
    media_items: list[dict[str, Any]],
    *,
    tweet_url: str = "",
    max_items: int = 10,
    prefer_bale_size: bool = True,
) -> list[tuple[str, str]]:
    """
    Download up to `max_items` media files for a tweet/thread.
    Returns list of (local_file_path, media_type) where media_type is 'photo' | 'video' | 'gif'.
    """
    results: list[tuple[str, str]] = []
    batch = list(media_items or [])[:max_items]
    if not batch:
        return results

    async with _X_DL_SEMAPHORE:
        for idx, m in enumerate(batch):
            req_id = f"x_{uuid.uuid4().hex[:10]}_{idx}"
            mtype = str(m.get("type") or "photo").lower()
            primary_url = str(m.get("url") or "")
            fallback_url = str(m.get("fallback_url") or "")

            if mtype == "photo":
                path = await _download_cdn_url(primary_url, req_id, default_ext="jpg", timeout_sec=30.0)
                if not path and m.get("thumb_url") and m["thumb_url"] != primary_url:
                    path = await _download_cdn_url(str(m["thumb_url"]), req_id, default_ext="jpg", timeout_sec=30.0)
                if path:
                    results.append((path, "photo"))
                continue

            # Video / GIF: prefer fallback_url (<=2.5Mbps 720p) if prefer_bale_size and top bitrate is huge
            urls_to_try = [primary_url]
            if prefer_bale_size and fallback_url and fallback_url != primary_url:
                variants = m.get("variants") or []
                top_br = int(variants[0].get("bitrate") or 0) if variants else 0
                if top_br > 5_000_000:
                    urls_to_try = [fallback_url, primary_url]
                else:
                    urls_to_try = [primary_url, fallback_url]

            path = None
            for u in urls_to_try:
                path = await _download_cdn_url(u, req_id, default_ext="mp4", timeout_sec=50.0)
                if path:
                    break

            if not path and tweet_url:
                path = await _download_via_ytdlp(tweet_url, req_id, timeout_sec=55.0)

            if path:
                results.append((path, mtype))

    return results
