# services/reddit.py
"""
High-scale Reddit Service (Subreddit Feeds, Global/Subreddit Search, Post Reader,
Top Comments Extractor, and Video/Image/Gallery Media Downloader).

Architecture (2026 Zero-Chromium Hybrid OAuth + Shreddit):
- Direct TLS-impersonated HTTP via `primp` (0 MB Chromium RAM, fast low-latency).
- Dual transport:
  1. `oauth.reddit.com` using the `token_v2` bearer token from the Netscape cookie file
     for ultra-fast JSON subreddit feeds (~15 KB), with automatic Shreddit HTML fallback
     if `token_v2` expires or returns 401/403.
  2. `www.reddit.com` + `/svc/shreddit/comments/...` with full authenticated session
     cookies for post details, top comments (`<shreddit-comment>`), search results,
     and short-link (`/s/...`, `redd.it/...`) resolution.
- Netscape cookie pool (`REDDIT_COOKIE_FILES` / `REDDIT_COOKIES_FILE` /
  `www.reddit.com_cookies.txt` / `www.reddit.com_cookies`) with mtime hot-reload,
  round-robin rotation, IP-bound cookie stripping, `Set-Cookie` token refresh, and
  per-cookie circuit-breaker cooldowns on 429/401/403.
- L2 Redis cache + negative caching for missing/private/NSFW targets.
- Singleflight / in-flight request coalescing for concurrent identical requests.
- Global concurrency semaphores + jittered pacing + per-user Redis sliding rate limiter.
- Video downloads merge audio+video via `ffmpeg` from Reddit's signed `HLSPlaylist.m3u8`
  (zero re-encode, fast) with `yt-dlp` fallback; image/gallery downloads verify magic bytes.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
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

from bs4 import BeautifulSoup, Comment, NavigableString, Script, Stylesheet
from dotenv import load_dotenv

try:
    import primp
except ImportError:
    primp = None

from core.task_utils import remove_file_async
from services.cache_service import cache_get, cache_set
from services.redis_client import get_async_redis, mark_redis_failure

load_dotenv()
logger = logging.getLogger(__name__)

# =========================================================
# Configuration (tunable via .env for high-volume scale)
# =========================================================

DOWNLOAD_DIR = os.getenv("REDDIT_DOWNLOAD_DIR", "reddit_downloads")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

REDDIT_API_MAX_CONCURRENT = max(1, int(os.getenv("REDDIT_API_MAX_CONCURRENT", "4")))
REDDIT_DOWNLOAD_MAX_CONCURRENT = max(1, int(os.getenv("REDDIT_DOWNLOAD_MAX_CONCURRENT", "5")))
REDDIT_API_MIN_INTERVAL_SEC = max(0.1, float(os.getenv("REDDIT_API_MIN_INTERVAL_SEC", "0.35")))
REDDIT_HTTP_TIMEOUT_SEC = max(5.0, float(os.getenv("REDDIT_HTTP_TIMEOUT_SEC", "18.0")))
REDDIT_MAX_BYTES = int(os.getenv("REDDIT_MAX_BYTES", str(200 * 1024 * 1024)))
REDDIT_ALLOW_NSFW = os.getenv("REDDIT_ALLOW_NSFW", "false").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)

REDDIT_SUB_CACHE_TTL = max(60, int(os.getenv("REDDIT_SUB_CACHE_TTL", "300")))         # 5 min
REDDIT_SEARCH_CACHE_TTL = max(60, int(os.getenv("REDDIT_SEARCH_CACHE_TTL", "600")))   # 10 min
REDDIT_POST_CACHE_TTL = max(60, int(os.getenv("REDDIT_POST_CACHE_TTL", "1200")))      # 20 min
REDDIT_COMMENTS_CACHE_TTL = max(60, int(os.getenv("REDDIT_COMMENTS_CACHE_TTL", "600")))  # 10 min
REDDIT_NEGATIVE_CACHE_TTL = max(30, int(os.getenv("REDDIT_NEGATIVE_CACHE_TTL", "120")))  # 2 min

REDDIT_CIRCUIT_429_COOLDOWN_SEC = max(30.0, float(os.getenv("REDDIT_CIRCUIT_429_COOLDOWN_SEC", "180")))
REDDIT_CIRCUIT_AUTH_COOLDOWN_SEC = max(60.0, float(os.getenv("REDDIT_CIRCUIT_AUTH_COOLDOWN_SEC", "300")))

REDDIT_USER_MAX_PER_MIN = max(1, int(os.getenv("REDDIT_USER_MAX_PER_MIN", "8")))
REDDIT_USER_WINDOW_SEC = max(10, int(os.getenv("REDDIT_USER_WINDOW_SEC", "60")))

_DEFAULT_COOKIE_CANDIDATES = (
    "www.reddit.com_cookies.txt",
    "www.reddit.com_cookies",
    "reddit.com_cookies.txt",
    "reddit.com_cookies",
    "reddit_cookies.txt",
    "reddit_cookies",
)

# IP-bound cookies that may cause edge 403 when replayed from a server
_STRIPPED_COOKIES = frozenset({"__cf_bm", "g_state", "cf_clearance"})

_SUBREDDIT_NAME_RE = re.compile(r"^[A-Za-z0-9_]{2,24}$")
_SUBREDDIT_URL_RE = re.compile(
    r"(?:https?://)?(?:(?:www|old|new|m|np|sh)\.)?reddit\.com/r/([A-Za-z0-9_]{2,24})(?:/(?:hot|new|top|rising|controversial))?/?(?:[?#].*)?$",
    re.IGNORECASE,
)
_POST_URL_RE = re.compile(
    r"(?:https?://)?(?:(?:www|old|new|m|np|sh)\.)?reddit\.com/"
    r"(?:(?:r/([A-Za-z0-9_]{2,24})|u(?:ser)?/([A-Za-z0-9_-]{2,32}))/)?"
    r"comments/([A-Za-z0-9]{4,12})(?:/([^/?#\s]+))?/?",
    re.IGNORECASE,
)
_SHARE_URL_RE = re.compile(
    r"(?:https?://)?(?:(?:www|old|new|m|np|sh)\.)?reddit\.com/"
    r"(?:r/[A-Za-z0-9_]{2,24}|u(?:ser)?/[A-Za-z0-9_-]{2,32})/s/([A-Za-z0-9]{6,20})(?:[/?#]|$)",
    re.IGNORECASE,
)
_SHORT_REDDIT_RE = re.compile(
    r"(?:https?://)?redd\.it/([A-Za-z0-9]{4,12})(?:[/?#]|$)",
    re.IGNORECASE,
)
_BARE_POST_ID_RE = re.compile(r"^(?:t3_)?([a-z0-9]{5,10})$", re.IGNORECASE)

_RESERVED_SUBREDDITS = frozenset(
    {
        "submit",
        "search",
        "settings",
        "prefs",
        "login",
        "register",
        "logout",
        "coins",
        "premium",
        "chat",
        "notifications",
        "message",
        "messages",
        "mod",
        "explore",
        "topics",
    }
)

_IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif"})
_VIDEO_EXTS = frozenset({".mp4", ".webm", ".mov", ".m4v"})

_VALID_SUB_SORTS = frozenset({"hot", "top", "new", "rising"})
_VALID_SEARCH_SORTS = frozenset({"relevance", "top", "new", "comments"})
_VALID_COMMENT_SORTS = frozenset({"top", "best", "new", "controversial"})
_VALID_TIME_FILTERS = frozenset({"hour", "day", "week", "month", "year", "all"})


# =========================================================
# Exceptions (clean separation for Persian user messages)
# =========================================================


class RedditError(Exception):
    """Base error for Reddit operations."""


class RedditRateLimitError(RedditError):
    """Raised when Reddit rate-limits requests or circuit breaker is open."""


class RedditAuthError(RedditError):
    """Raised when cookies are missing, expired, or rejected."""


class RedditNotFoundError(RedditError):
    """Raised when a subreddit, post, or comment thread does not exist."""


class RedditPrivateError(RedditError):
    """Raised when a subreddit or post is private/quarantined/banned."""


class RedditNSFWError(RedditError):
    """Raised when NSFW content is blocked by policy."""


# =========================================================
# Concurrency, Pacing, Cookie Pool & Singleflight State
# =========================================================

_REDDIT_API_SEMAPHORE = asyncio.Semaphore(REDDIT_API_MAX_CONCURRENT)
_REDDIT_DL_SEMAPHORE = asyncio.Semaphore(REDDIT_DOWNLOAD_MAX_CONCURRENT)
_reddit_pace_lock = asyncio.Lock()
_reddit_last_request_ts = 0.0

_inflight_subs: dict[str, asyncio.Task] = {}
_inflight_searches: dict[str, asyncio.Task] = {}
_inflight_posts: dict[str, asyncio.Task] = {}
_inflight_comments: dict[str, asyncio.Task] = {}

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
class _RedditCookieBundle:
    path: str
    mtime: float
    cookies: dict[str, str]
    cookie_header: str
    token_v2: str
    has_session: bool
    cooldown_until: float = 0.0
    cooldown_reason: str = ""
    oauth_cooldown_until: float = 0.0


_cookie_cache: dict[str, _RedditCookieBundle] = {}
_cookie_rr_index = 0
_no_cookie_warned = False


# =========================================================
# Helpers: Input Normalization & Formatting
# =========================================================


def _get_proxy() -> str | None:
    return (
        os.getenv("REDDIT_PROXY")
        or os.getenv("HTTPS_PROXY")
        or os.getenv("HTTP_PROXY")
    )


def extract_subreddit_name(raw: str) -> str | None:
    """Normalize 'r/programming', '/r/programming', 'programming', or a subreddit URL."""
    if not raw:
        return None
    text = raw.strip()
    if _POST_URL_RE.search(text) or _SHARE_URL_RE.search(text) or _SHORT_REDDIT_RE.search(text):
        return None

    m = _SUBREDDIT_URL_RE.match(text)
    if m:
        candidate = m.group(1).strip()
    else:
        candidate = text.strip().strip("/")
        if candidate.lower().startswith("r/"):
            candidate = candidate[2:].strip().strip("/")
        if "/" in candidate or " " in candidate:
            return None

    if not candidate or candidate.lower() in _RESERVED_SUBREDDITS:
        return None
    if not _SUBREDDIT_NAME_RE.match(candidate):
        return None
    return candidate


def extract_reddit_post_ref(raw: str) -> dict[str, str] | None:
    """
    Extract a post reference from any Reddit post URL, short URL, or bare post ID.
    Returns dict with keys: kind ('post' | 'share'), post_id, subreddit, url.
    """
    if not raw:
        return None
    text = raw.strip()

    m_share = _SHARE_URL_RE.search(text)
    if m_share:
        url = m_share.group(0)
        if not url.lower().startswith(("http://", "https://")):
            url = f"https://{url}"
        return {"kind": "share", "post_id": "", "subreddit": "", "url": url}

    m_post = _POST_URL_RE.search(text)
    if m_post:
        sub = m_post.group(1) or ""
        pid = m_post.group(3).lower()
        slug = (m_post.group(4) or "").strip("/")
        # Note: /r/{sub}/comments/{id}/ without a slug serves an empty Shreddit shell (no <shreddit-post>),
        # whereas /r/{sub}/comments/{id}/{slug}/ OR bare /comments/{id}/ serves full SSR HTML.
        if sub and slug and slug.lower() != "comment":
            canonical = f"https://www.reddit.com/r/{sub}/comments/{pid}/{slug}/"
        else:
            canonical = f"https://www.reddit.com/comments/{pid}/"
        return {"kind": "post", "post_id": pid, "subreddit": sub, "slug": slug, "url": canonical}

    m_short = _SHORT_REDDIT_RE.search(text)
    if m_short:
        pid = m_short.group(1)
        return {
            "kind": "post",
            "post_id": pid.lower(),
            "subreddit": "",
            "url": f"https://www.reddit.com/comments/{pid}/",
        }

    # Bare post ID only if it has digits (avoids matching plain English words like "python")
    m_bare = _BARE_POST_ID_RE.match(text)
    if m_bare and any(ch.isdigit() for ch in m_bare.group(1)):
        pid = m_bare.group(1).lower()
        return {
            "kind": "post",
            "post_id": pid,
            "subreddit": "",
            "url": f"https://www.reddit.com/comments/{pid}/",
        }

    return None


def normalize_search_query(raw: str) -> str:
    cleaned = re.sub(r"\s+", " ", (raw or "").strip())
    return cleaned[:150]


def format_count(n: int | None) -> str:
    if n is None:
        return ""
    if n == 0:
        return "0"
    neg = n < 0
    val = abs(int(n))
    if val >= 1_000_000:
        s = f"{val / 1_000_000:.1f}M"
    elif val >= 1_000:
        s = f"{val / 1_000:.1f}K"
    else:
        s = str(val)
    return f"-{s}" if neg else s


def _truncate_text(text: str | None, max_len: int = 120) -> str:
    if not text:
        return ""
    flat = re.sub(r"\s+", " ", text).strip()
    if len(flat) > max_len:
        return flat[: max_len - 1].rstrip() + "…"
    return flat


def _parse_int(val: Any, default: int = 0) -> int:
    if val is None or val == "":
        return default
    if isinstance(val, bool):
        return int(val)
    if isinstance(val, (int, float)):
        return int(val)
    s = str(val).strip().replace(",", "")
    try:
        if s.lower().endswith("k"):
            return int(float(s[:-1]) * 1000)
        if s.lower().endswith("m"):
            return int(float(s[:-1]) * 1_000_000)
        return int(float(s))
    except Exception:
        return default


def _format_timestamp(ts: float | int | str | None) -> str:
    if ts is None or ts == "":
        return ""
    if isinstance(ts, (int, float)) and ts > 0:
        try:
            dt = datetime.fromtimestamp(float(ts), tz=timezone.utc)
            return dt.strftime("%Y-%m-%d %H:%M UTC")
        except Exception:
            return ""
    s = str(ts).strip()
    if not s:
        return ""
    try:
        iso = s.replace("Z", "+00:00")
        # Handle "+0000" without colon on Python < 3.11 edge cases
        if re.search(r"[+-]\d{4}$", iso):
            iso = iso[:-2] + ":" + iso[-2:]
        dt = datetime.fromisoformat(iso)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    except Exception:
        return s[:19]


def _extract_tag_text(tag) -> str:
    """Extract text from a BeautifulSoup tag, including nodes wrapped inside <template>."""
    if tag is None:
        return ""
    txt = tag.get_text("\n", strip=True)
    if txt:
        return txt
    # BeautifulSoup 4.12+ wraps text inside <template> as TemplateString, which get_text() skips.
    parts: list[str] = []
    for node in tag.descendants:
        if isinstance(node, NavigableString) and not isinstance(node, (Comment, Script, Stylesheet)):
            s = str(node).strip()
            if s:
                parts.append(s)
    return "\n".join(parts)


def _clean_text(text: str | None) -> str:
    if not text:
        return ""
    unescaped = _html.unescape(text)
    # Collapse excessive blank lines while preserving paragraphs
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in unescaped.splitlines()]
    out: list[str] = []
    blank_run = 0
    for ln in lines:
        if not ln:
            blank_run += 1
            if blank_run <= 1 and out:
                out.append("")
        else:
            blank_run = 0
            out.append(ln)
    return "\n".join(out).strip()


# =========================================================
# Per-User Sliding Rate Limiter (Redis Lua + Local LRU)
# =========================================================


async def check_reddit_rate_limit(user_id: int | str) -> tuple[bool, int]:
    """Return (allowed, retry_after_sec) for per-user Reddit queries."""
    uid = str(user_id)
    now = time.time()
    bucket = int(now // REDDIT_USER_WINDOW_SEC)
    key = f"bale:rl:reddit:{uid}:{bucket}"
    retry_after = max(1, REDDIT_USER_WINDOW_SEC - int(now % REDDIT_USER_WINDOW_SEC))

    r = get_async_redis()
    if r is not None:
        try:
            count = await r.eval(_USER_RATE_LUA, 1, key, REDDIT_USER_WINDOW_SEC + 5)
            if int(count) > REDDIT_USER_MAX_PER_MIN:
                return False, retry_after
            return True, 0
        except Exception as e:
            mark_redis_failure(e)

    cutoff = now - REDDIT_USER_WINDOW_SEC
    timestamps = _local_user_rate.get(uid, [])
    timestamps = [t for t in timestamps if t > cutoff]
    if len(timestamps) >= REDDIT_USER_MAX_PER_MIN:
        _local_user_rate[uid] = timestamps
        _local_user_rate.move_to_end(uid)
        wait = max(1, int(timestamps[0] + REDDIT_USER_WINDOW_SEC - now))
        return False, wait
    timestamps.append(now)
    _local_user_rate[uid] = timestamps
    _local_user_rate.move_to_end(uid)
    while len(_local_user_rate) > 10000:
        _local_user_rate.popitem(last=False)
    return True, 0


# =========================================================
# Netscape Cookie Pool (Hot-Reload + Rotation + Breaker)
# =========================================================


def _discover_cookie_files() -> list[str]:
    paths: list[str] = []
    seen: set[str] = set()

    def _add(raw_path: str) -> None:
        p = raw_path.strip()
        if not p:
            return
        expanded = glob.glob(p) if any(ch in p for ch in "*?[]") else [p]
        for item in expanded:
            if os.path.isfile(item):
                real = os.path.realpath(item)
                if real not in seen:
                    seen.add(real)
                    paths.append(item)

    multi = os.getenv("REDDIT_COOKIE_FILES", "")
    if multi:
        for part in re.split(r"[,;\n]+", multi):
            _add(part)

    single = os.getenv("REDDIT_COOKIES_FILE", "")
    if single:
        _add(single)

    if not paths:
        for cand in _DEFAULT_COOKIE_CANDIDATES:
            _add(cand)

    return paths


def parse_netscape_cookies(path: str) -> dict[str, str]:
    """Parse a Netscape/Mozilla cookies file and return clean Reddit cookies."""
    cookies: dict[str, str] = {}
    now = time.time()
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith("#HttpOnly_"):
                line = line[len("#HttpOnly_") :]
            elif line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) < 7:
                continue
            domain, _flag, _cpath, _secure, expires_s, name, value = parts[:7]
            dom_low = domain.lower().lstrip(".")
            if not (dom_low == "reddit.com" or dom_low.endswith(".reddit.com")):
                continue
            if name in _STRIPPED_COOKIES:
                continue
            try:
                exp = int(expires_s)
                if exp > 0 and exp < now:
                    # Keep token_v2 check lenient if clock skew, otherwise skip expired cookies
                    if name != "token_v2":
                        continue
            except ValueError:
                pass
            if name and value:
                cookies[name] = value
    return cookies


def _load_cookie_pool() -> list[_RedditCookieBundle]:
    global _no_cookie_warned
    files = _discover_cookie_files()
    if not files:
        if not _no_cookie_warned:
            logger.warning(
                "[Reddit] No Reddit cookie file found. Place www.reddit.com_cookies.txt in project root "
                "or set REDDIT_COOKIES_FILE / REDDIT_COOKIE_FILES."
            )
            _no_cookie_warned = True
        return []

    _no_cookie_warned = False
    active: list[_RedditCookieBundle] = []
    valid_paths: set[str] = set()

    for path in files:
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        valid_paths.add(path)
        existing = _cookie_cache.get(path)
        if existing is not None and existing.mtime == mtime:
            active.append(existing)
            continue

        try:
            cookies = parse_netscape_cookies(path)
        except Exception as e:
            logger.warning("[Reddit] Failed parsing cookie file %s: %s", path, e)
            continue

        if not cookies:
            logger.warning("[Reddit] Cookie file %s contained no valid reddit.com cookies", path)
            continue

        cookie_header = "; ".join(f"{k}={v}" for k, v in cookies.items())
        token_v2 = cookies.get("token_v2", "")
        has_session = bool(cookies.get("reddit_session") or token_v2)
        bundle = _RedditCookieBundle(
            path=path,
            mtime=mtime,
            cookies=cookies,
            cookie_header=cookie_header,
            token_v2=token_v2,
            has_session=has_session,
        )
        _cookie_cache[path] = bundle
        active.append(bundle)
        logger.info(
            "[Reddit] Loaded cookie bundle %s (%d cookies, session=%s, oauth=%s)",
            os.path.basename(path),
            len(cookies),
            has_session,
            bool(token_v2),
        )

    for stale in list(_cookie_cache.keys()):
        if stale not in valid_paths:
            _cookie_cache.pop(stale, None)

    return active


def _acquire_cookie_bundle(*, require_oauth: bool = False) -> _RedditCookieBundle | None:
    """Round-robin select a healthy cookie bundle respecting circuit-breaker cooldowns."""
    global _cookie_rr_index
    pool = _load_cookie_pool()
    if not pool:
        return None
    now = time.monotonic()
    candidates = [
        b
        for b in pool
        if b.cooldown_until <= now
        and (not require_oauth or (bool(b.token_v2) and b.oauth_cooldown_until <= now))
    ]
    if not candidates:
        return None
    idx = _cookie_rr_index % len(candidates)
    _cookie_rr_index += 1
    return candidates[idx]


def _mark_cookie_cooldown(
    bundle: _RedditCookieBundle | None,
    seconds: float,
    reason: str,
    *,
    oauth_only: bool = False,
) -> None:
    if bundle is None:
        return
    until = time.monotonic() + seconds
    if oauth_only:
        bundle.oauth_cooldown_until = max(bundle.oauth_cooldown_until, until)
    else:
        bundle.cooldown_until = max(bundle.cooldown_until, until)
        bundle.cooldown_reason = reason
    logger.warning(
        "[Reddit] Cookie %s placed on %.0fs %s cooldown (%s)",
        os.path.basename(bundle.path),
        seconds,
        "oauth" if oauth_only else "full",
        reason,
    )


def _refresh_bundle_from_set_cookie(bundle: _RedditCookieBundle | None, headers: Any) -> None:
    """If Reddit rotates token_v2 or session cookies via Set-Cookie, update in-memory bundle."""
    if bundle is None or not headers:
        return
    raw_sc = ""
    try:
        if hasattr(headers, "get_list"):
            raw_sc = "\n".join(headers.get_list("set-cookie"))
        else:
            raw_sc = str(headers.get("set-cookie") or "")
    except Exception:
        return
    if not raw_sc or "token_v2=" not in raw_sc:
        return
    m = re.search(r"\btoken_v2=([^;\s,]+)", raw_sc)
    if m and m.group(1) and m.group(1) != bundle.token_v2:
        bundle.token_v2 = m.group(1)
        bundle.cookies["token_v2"] = m.group(1)
        bundle.cookie_header = "; ".join(f"{k}={v}" for k, v in bundle.cookies.items())
        bundle.oauth_cooldown_until = 0.0
        logger.info("[Reddit] Auto-refreshed token_v2 in memory for %s", os.path.basename(bundle.path))


# =========================================================
# Low-Level TLS-Impersonated HTTP Transport (Zero Chromium)
# =========================================================


def _get_primp_client(*, use_proxy: bool = True):
    if primp is None:
        raise RedditError("کتابخانه primp روی سرور نصب نیست.")
    proxy = _get_proxy() if use_proxy else None
    attr_client = "rd_primp_client" if use_proxy else "rd_primp_direct_client"
    attr_proxy = "rd_primp_proxy" if use_proxy else "rd_primp_direct_proxy"
    cached_proxy = getattr(_thread_local, attr_proxy, None)
    client = getattr(_thread_local, attr_client, None)
    if client is None or cached_proxy != proxy:
        kwargs: dict[str, Any] = {
            "impersonate": "chrome",
            "impersonate_os": "windows",
            "timeout": REDDIT_HTTP_TIMEOUT_SEC,
        }
        if proxy:
            kwargs["proxy"] = proxy
        try:
            client = primp.Client(**kwargs)
        except Exception:
            kwargs.pop("impersonate_os", None)
            kwargs["impersonate"] = "random"
            client = primp.Client(**kwargs)
        setattr(_thread_local, attr_client, client)
        setattr(_thread_local, attr_proxy, proxy)
    return client


def _build_oauth_headers(token_v2: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token_v2}",
        "Accept": "application/json",
        "Accept-Language": "en-US,en;q=0.9",
        "Origin": "https://www.reddit.com",
        "Referer": "https://www.reddit.com/",
    }


def _build_web_headers(cookie_header: str, *, accept: str | None = None) -> dict[str, str]:
    h = {
        "Accept": accept or "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.reddit.com/",
    }
    if cookie_header:
        h["Cookie"] = cookie_header
    return h


async def _pace_request() -> None:
    """Gentle jittered pacing to keep request cadence human-like under high concurrency."""
    global _reddit_last_request_ts
    async with _reddit_pace_lock:
        now = time.monotonic()
        wait = REDDIT_API_MIN_INTERVAL_SEC - (now - _reddit_last_request_ts)
        if wait > 0:
            await asyncio.sleep(wait + random.uniform(0.03, 0.14))
        _reddit_last_request_ts = time.monotonic()


def _sync_http_get(
    url: str,
    headers: dict[str, str],
    *,
    binary: bool = False,
) -> tuple[int, str | bytes, str, Any]:
    client = _get_primp_client(use_proxy=True)
    try:
        resp = client.get(url, headers=headers)
    except Exception as e:
        if _get_proxy() and "proxy" in str(e).lower():
            logger.warning("[Reddit] Proxy connect failed (%s); falling back to direct", e)
            direct_client = _get_primp_client(use_proxy=False)
            resp = direct_client.get(url, headers=headers)
        else:
            raise
    payload: str | bytes = resp.content if binary else resp.text
    return int(resp.status_code), payload, str(resp.url or url), resp.headers


async def _oauth_get_json(url: str) -> dict[str, Any] | list[Any]:
    """Execute an authenticated oauth.reddit.com GET using token_v2 from cookie pool."""
    async with _REDDIT_API_SEMAPHORE:
        for _attempt in range(2):
            bundle = _acquire_cookie_bundle(require_oauth=True)
            if bundle is None:
                raise RedditAuthError("توکن OAuth ردیت در دسترس نیست.")

            await _pace_request()
            headers = _build_oauth_headers(bundle.token_v2)
            try:
                status, body, _final_url, resp_headers = await asyncio.to_thread(
                    _sync_http_get, url, headers
                )
            except Exception as e:
                raise RedditError(f"خطا در اتصال به سرور ردیت: {e}") from e

            if status == 200 and isinstance(body, str):
                ct = str(resp_headers.get("content-type", "") if resp_headers else "").lower()
                if "json" in ct or body.lstrip().startswith(("{", "[")):
                    try:
                        return json.loads(body)
                    except json.JSONDecodeError as e:
                        raise RedditError("پاسخ نامعتبر از ردیت دریافت شد.") from e
                raise RedditAuthError("پاسخ غیر JSON از OAuth ردیت دریافت شد.")

            if status == 404:
                raise RedditNotFoundError("ساب‌ردیت یا پست مورد نظر یافت نشد.")

            if status == 403:
                # Could be private subreddit OR network-security block / expired token_v2
                if isinstance(body, str) and '"reason":"private"' in body.replace(" ", ""):
                    raise RedditPrivateError("این ساب‌ردیت خصوصی است و قابل مشاهده نیست.")
                if isinstance(body, str) and '"reason":"banned"' in body.replace(" ", ""):
                    raise RedditPrivateError("این ساب‌ردیت مسدود شده است.")
                if isinstance(body, str) and '"reason":"quarantined"' in body.replace(" ", ""):
                    raise RedditPrivateError("این ساب‌ردیت قرنطینه شده است.")
                _mark_cookie_cooldown(
                    bundle, REDDIT_CIRCUIT_AUTH_COOLDOWN_SEC, "oauth HTTP 403", oauth_only=True
                )
                continue

            if status == 401:
                _mark_cookie_cooldown(
                    bundle, REDDIT_CIRCUIT_AUTH_COOLDOWN_SEC, "oauth HTTP 401", oauth_only=True
                )
                continue

            if status == 429:
                _mark_cookie_cooldown(
                    bundle, REDDIT_CIRCUIT_429_COOLDOWN_SEC, "oauth HTTP 429", oauth_only=True
                )
                continue

            raise RedditError(f"خطای غیرمنتظره از ردیت (کد {status}).")

        raise RedditAuthError("نشست OAuth ردیت موقتاً در دسترس نیست.")


async def _web_get_html(url: str, *, accept: str | None = None) -> tuple[str, str]:
    """
    Execute an authenticated Shreddit HTML GET (`www.reddit.com`) with cookie rotation.
    Returns (html_text, final_url).
    """
    async with _REDDIT_API_SEMAPHORE:
        last_status = 0
        for _attempt in range(2):
            bundle = _acquire_cookie_bundle(require_oauth=False)
            if bundle is None:
                pool = _load_cookie_pool()
                if pool:
                    raise RedditRateLimitError(
                        "سرویس ردیت موقتاً به سقف درخواست رسید. لطفاً ۲ تا ۳ دقیقه دیگر تلاش کنید."
                    )
                raise RedditAuthError(
                    "فایل کوکی ردیت (www.reddit.com_cookies.txt) یافت نشد."
                )

            await _pace_request()
            headers = _build_web_headers(bundle.cookie_header, accept=accept)
            try:
                status, body, final_url, resp_headers = await asyncio.to_thread(
                    _sync_http_get, url, headers
                )
            except Exception as e:
                raise RedditError(f"خطا در اتصال به ردیت: {e}") from e

            last_status = status
            _refresh_bundle_from_set_cookie(bundle, resp_headers)

            if status == 200 and isinstance(body, str):
                # Detect Reddit network-security block page even if status ever varied
                if "blocked by network security" in body[:3000].lower():
                    _mark_cookie_cooldown(
                        bundle, REDDIT_CIRCUIT_AUTH_COOLDOWN_SEC, "network security block"
                    )
                    continue
                return body, final_url

            if status == 404:
                raise RedditNotFoundError("صفحه یا پست مورد نظر در ردیت یافت نشد.")

            if status == 429:
                _mark_cookie_cooldown(bundle, REDDIT_CIRCUIT_429_COOLDOWN_SEC, "HTTP 429")
                continue

            if status in (401, 403):
                if isinstance(body, str):
                    low = body[:4000].lower()
                    if "private community" in low or "this is a private community" in low:
                        raise RedditPrivateError("این ساب‌ردیت خصوصی است و قابل دسترسی نیست.")
                    if "has been banned" in low or "community has been banned" in low:
                        raise RedditPrivateError("این ساب‌ردیت توسط ردیت مسدود شده است.")
                _mark_cookie_cooldown(bundle, REDDIT_CIRCUIT_AUTH_COOLDOWN_SEC, f"HTTP {status}")
                continue

            raise RedditError(f"خطا در دریافت صفحه ردیت (کد {status}).")

        if last_status == 429:
            raise RedditRateLimitError(
                "سرویس ردیت موقتاً محدود شده است. لطفاً کمی بعد دوباره تلاش کنید."
            )
        raise RedditAuthError(
            "نشست (کوکی) ردیت منقضی یا توسط ردیت مسدود شده است."
        )


# =========================================================
# Parsers: OAuth JSON + Shreddit HTML (Posts, Feeds, Search, Comments)
# =========================================================


def _extract_media_from_oauth_post(d: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract normalized media descriptors from an oauth.reddit.com post dict."""
    media: list[dict[str, Any]] = []

    # 1. Native Reddit Video (prefer HLS playlist which contains audio+video)
    secure_media = d.get("secure_media") or d.get("media") or {}
    rv = secure_media.get("reddit_video") if isinstance(secure_media, dict) else None
    if isinstance(rv, dict) and (rv.get("hls_url") or rv.get("fallback_url")):
        media.append(
            {
                "type": "gif" if rv.get("is_gif") else "video",
                "hls_url": _html.unescape(str(rv.get("hls_url") or "")),
                "fallback_url": _html.unescape(str(rv.get("fallback_url") or "")),
                "dash_url": _html.unescape(str(rv.get("dash_url") or "")),
                "has_audio": bool(rv.get("has_audio", True)),
                "duration": _parse_int(rv.get("duration"), 0),
                "width": _parse_int(rv.get("width"), 0),
                "height": _parse_int(rv.get("height"), 0),
            }
        )
        return media

    # 2. Crosspost parent media
    crossposts = d.get("crosspost_parent_list")
    if isinstance(crossposts, list) and crossposts and isinstance(crossposts[0], dict):
        parent_media = _extract_media_from_oauth_post(crossposts[0])
        if parent_media:
            return parent_media

    # 3. Gallery (multiple images)
    if d.get("is_gallery") and isinstance(d.get("media_metadata"), dict):
        meta = d["media_metadata"]
        items = (d.get("gallery_data") or {}).get("items") or []
        ordered_ids = [it.get("media_id") for it in items if isinstance(it, dict) and it.get("media_id")]
        if not ordered_ids:
            ordered_ids = list(meta.keys())
        for mid in ordered_ids[:10]:
            info = meta.get(mid)
            if not isinstance(info, dict) or info.get("status") != "valid":
                continue
            src = info.get("s") or {}
            img_url = src.get("u") or src.get("gif") or src.get("mp4")
            if not img_url:
                continue
            img_url = _html.unescape(str(img_url))
            mtype = "gif" if src.get("gif") or info.get("e") == "AnimatedImage" else "photo"
            media.append({"type": mtype, "url": img_url})
        if media:
            return media

    # 4. Direct image / GIF
    url = _html.unescape(str(d.get("url_overridden_by_dest") or d.get("url") or ""))
    post_hint = str(d.get("post_hint") or "").lower()
    lower_url = url.lower().split("?", 1)[0]
    if post_hint == "image" or any(lower_url.endswith(ext) for ext in _IMAGE_EXTS):
        mtype = "gif" if lower_url.endswith(".gif") else "photo"
        media.append({"type": mtype, "url": url})
        return media

    # 5. Preview MP4 / image fallback (e.g. gifv/imgur/redgifs)
    preview = d.get("preview")
    if isinstance(preview, dict):
        rvid = preview.get("reddit_video_preview")
        if isinstance(rvid, dict) and (rvid.get("hls_url") or rvid.get("fallback_url")):
            media.append(
                {
                    "type": "gif" if rvid.get("is_gif") else "video",
                    "hls_url": _html.unescape(str(rvid.get("hls_url") or "")),
                    "fallback_url": _html.unescape(str(rvid.get("fallback_url") or "")),
                    "has_audio": False,
                }
            )
            return media

    return media


def _parse_oauth_post(d: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(d, dict):
        return None
    pid = str(d.get("id") or "").strip()
    if not pid:
        return None
    is_nsfw = bool(d.get("over_18"))
    if is_nsfw and not REDDIT_ALLOW_NSFW:
        return None

    sub = str(d.get("subreddit") or "").strip()
    permalink = str(d.get("permalink") or f"/r/{sub}/comments/{pid}/")
    if not permalink.startswith("/"):
        permalink = "/" + permalink
    title = _clean_text(d.get("title") or "")
    selftext = _clean_text(d.get("selftext") or "")
    media = _extract_media_from_oauth_post(d)
    ext_url = ""
    raw_url = _html.unescape(str(d.get("url_overridden_by_dest") or d.get("url") or ""))
    if raw_url and not media and "reddit.com" not in raw_url.lower():
        ext_url = raw_url

    post_type = "text"
    if media:
        if len(media) > 1:
            post_type = "gallery"
        else:
            post_type = media[0].get("type", "photo")
    elif ext_url:
        post_type = "link"

    return {
        "id": pid,
        "subreddit": sub,
        "author": str(d.get("author") or "[deleted]"),
        "title": title,
        "text": selftext,
        "preview": _truncate_text(title or selftext, 120),
        "score": _parse_int(d.get("score"), 0),
        "num_comments": _parse_int(d.get("num_comments"), 0),
        "created_at": _format_timestamp(d.get("created_utc")),
        "permalink": permalink,
        "url": f"https://www.reddit.com{permalink}",
        "external_url": ext_url,
        "post_type": post_type,
        "is_nsfw": is_nsfw,
        "flair": _clean_text(d.get("link_flair_text") or ""),
        "media": media,
    }


def _extract_media_from_shreddit_post(sp) -> list[dict[str, Any]]:
    """Extract normalized media descriptors from a `<shreddit-post>` BeautifulSoup tag."""
    media: list[dict[str, Any]] = []
    post_type = str(sp.get("post-type") or "").lower()
    content_href = _html.unescape(str(sp.get("content-href") or "")).strip()

    # 1. Video player (<shreddit-player> or <shreddit-player-2>)
    player = sp.find("shreddit-player") or sp.find("shreddit-player-2")
    if player is not None:
        hls_url = _html.unescape(str(player.get("src") or "")).strip()
        packaged = player.get("packaged-media-json") or ""
        fallback_url = ""
        if packaged:
            try:
                pjson = json.loads(_html.unescape(packaged))
                mp4s = (
                    (pjson.get("playbackMp4s") or {}).get("permutations")
                    or []
                )
                best_url = ""
                best_h = -1
                for perm in mp4s:
                    src_obj = perm.get("source") or {}
                    u = src_obj.get("url") or ""
                    dims = src_obj.get("dimensions") or {}
                    h = _parse_int(dims.get("height"), 0)
                    if u and h > best_h:
                        best_h = h
                        best_url = _html.unescape(u)
                fallback_url = best_url
            except Exception:
                pass
        if not fallback_url and player.get("preview"):
            fallback_url = _html.unescape(str(player.get("preview")))
        if hls_url or fallback_url:
            media.append(
                {
                    "type": "gif" if post_type == "gif" else "video",
                    "hls_url": hls_url if ".m3u8" in hls_url else "",
                    "fallback_url": fallback_url or (hls_url if ".mp4" in hls_url else ""),
                    "has_audio": True,
                }
            )
            return media

    # 2. Gallery (<gallery-carousel>)
    gallery = sp.find("gallery-carousel")
    if gallery is not None or post_type == "gallery":
        seen_keys: set[str] = set()
        if gallery is not None:
            for li in gallery.find_all("li"):
                img = li.find("img")
                if not img:
                    continue
                src = _html.unescape(
                    str(img.get("src") or img.get("data-lazy-src") or "")
                ).strip()
                if not src or src.startswith("data:"):
                    continue
                # Deduplicate by path (Reddit duplicates blurred bg + foreground image)
                key = urllib.parse.urlparse(src).path
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                media.append({"type": "photo", "url": src})
                if len(media) >= 10:
                    break
            # Fallback: scan all imgs inside gallery if no <li>
            if not media:
                for img in gallery.find_all("img"):
                    src = _html.unescape(
                        str(img.get("src") or img.get("data-lazy-src") or "")
                    ).strip()
                    if not src or src.startswith("data:"):
                        continue
                    key = urllib.parse.urlparse(src).path
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)
                    media.append({"type": "photo", "url": src})
                    if len(media) >= 10:
                        break
        if media:
            return media

    # 3. Single image / GIF
    low_href = content_href.lower().split("?", 1)[0]
    if post_type in ("image", "gif") or any(low_href.endswith(ext) for ext in _IMAGE_EXTS):
        img_url = content_href
        if not img_url:
            img_tag = sp.find("img", id="post-image") or sp.find("img", attrs={"slot": "post-media-container"})
            if img_tag:
                img_url = _html.unescape(str(img_tag.get("src") or "")).strip()
        if img_url:
            mtype = "gif" if (post_type == "gif" or low_href.endswith(".gif")) else "photo"
            media.append({"type": mtype, "url": img_url})
            return media

    return media


def _parse_shreddit_post_tag(sp, *, allow_nsfw: bool | None = None) -> dict[str, Any] | None:
    if sp is None:
        return None
    raw_id = str(sp.get("id") or "").strip()
    pid = raw_id[3:] if raw_id.startswith("t3_") else raw_id
    if not pid:
        perm = str(sp.get("permalink") or "")
        m = re.search(r"/comments/([A-Za-z0-9]{4,12})", perm)
        pid = m.group(1) if m else ""
    if not pid:
        return None

    is_nsfw = (
        sp.has_attr("nsfw")
        and str(sp.get("nsfw") or "true").lower() not in ("false", "0")
    ) or str(sp.get("is-nsfw") or "").lower() == "true"

    effective_allow_nsfw = REDDIT_ALLOW_NSFW if allow_nsfw is None else allow_nsfw
    if is_nsfw and not effective_allow_nsfw:
        return {"id": pid, "is_nsfw": True, "_blocked_nsfw": True}

    sub_prefixed = str(sp.get("subreddit-prefixed-name") or sp.get("subreddit-name") or "").strip()
    sub = sub_prefixed[2:] if sub_prefixed.lower().startswith("r/") else sub_prefixed
    permalink = str(sp.get("permalink") or f"/r/{sub}/comments/{pid}/").strip()
    if permalink and not permalink.startswith("/"):
        permalink = "/" + permalink

    title = _clean_text(sp.get("post-title") or "")
    if not title:
        h1 = sp.find("h1")
        if h1:
            title = _clean_text(h1.get_text(" ", strip=True))

    # Extract post body text
    body_div = (
        sp.find("div", id=f"t3_{pid}-post-rtjson-content")
        or sp.find(attrs={"slot": "text-body"})
    )
    selftext = ""
    if body_div is not None:
        selftext = _clean_text(_extract_tag_text(body_div))

    media = _extract_media_from_shreddit_post(sp)
    content_href = _html.unescape(str(sp.get("content-href") or "")).strip()
    ext_url = ""
    if content_href and not media and "reddit.com" not in content_href.lower() and "redd.it" not in content_href.lower():
        ext_url = content_href

    post_type = str(sp.get("post-type") or "").lower()
    if not post_type:
        if len(media) > 1:
            post_type = "gallery"
        elif media:
            post_type = media[0].get("type", "photo")
        elif ext_url:
            post_type = "link"
        else:
            post_type = "text"

    return {
        "id": pid,
        "subreddit": sub,
        "author": str(sp.get("author") or "[deleted]"),
        "title": title,
        "text": selftext,
        "preview": _truncate_text(title or selftext, 120),
        "score": _parse_int(sp.get("score"), 0),
        "num_comments": _parse_int(sp.get("comment-count"), 0),
        "created_at": _format_timestamp(sp.get("created-timestamp")),
        "permalink": permalink,
        "url": f"https://www.reddit.com{permalink}",
        "external_url": ext_url,
        "post_type": post_type,
        "is_nsfw": is_nsfw,
        "flair": "",
        "media": media,
    }


def parse_shreddit_search_html(html_text: str, *, limit: int = 10) -> list[dict[str, Any]]:
    """Parse post results from `https://www.reddit.com/search/?q=...&type=posts`."""
    soup = BeautifulSoup(html_text, "lxml")
    results: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for a in soup.find_all("a", attrs={"data-testid": "post-title"}):
        href = str(a.get("href") or "").strip()
        m = re.search(r"/r/([A-Za-z0-9_]{2,24})/comments/([A-Za-z0-9]{4,12})", href)
        if not m:
            continue
        sub, pid = m.group(1), m.group(2).lower()
        if pid in seen_ids:
            continue

        # Check tracking JSON for exact nsfw flag / title
        tracker = a.find_parent("search-telemetry-tracker")
        is_nsfw = False
        if tracker is not None:
            raw_tc = tracker.get("data-faceplate-tracking-context")
            if raw_tc:
                try:
                    tc = json.loads(_html.unescape(raw_tc))
                    post_meta = tc.get("post") or {}
                    if post_meta.get("nsfw"):
                        is_nsfw = True
                except Exception:
                    pass

        if is_nsfw and not REDDIT_ALLOW_NSFW:
            continue

        # Walk up to card container that holds faceplate-number metrics
        card = a
        for _ in range(6):
            if card.parent is not None and not card.find("faceplate-number"):
                card = card.parent

        nums = [_parse_int(n.get("number") or n.get_text(strip=True), 0) for n in card.find_all("faceplate-number")]
        score = nums[0] if len(nums) >= 1 else 0
        num_comments = nums[1] if len(nums) >= 2 else 0

        ts_tag = card.find("faceplate-timeago")
        created_at = _format_timestamp(ts_tag.get("ts") if ts_tag else "")

        title = _clean_text(a.get_text(" ", strip=True))
        if not title:
            continue

        permalink = href if href.startswith("/") else "/" + href
        seen_ids.add(pid)
        results.append(
            {
                "id": pid,
                "subreddit": sub,
                "author": "",
                "title": title,
                "text": "",
                "preview": _truncate_text(title, 120),
                "score": score,
                "num_comments": num_comments,
                "created_at": created_at,
                "permalink": permalink,
                "url": f"https://www.reddit.com{permalink}",
                "external_url": "",
                "post_type": "post",
                "is_nsfw": is_nsfw,
                "flair": "",
                "media": [],
            }
        )
        if len(results) >= limit:
            break

    return results


def parse_shreddit_comments_html(html_text: str, *, limit: int = 15) -> list[dict[str, Any]]:
    """Parse top-level comments (`depth="0"`) from Shreddit comments partial HTML."""
    soup = BeautifulSoup(html_text, "lxml")
    comments: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for cm in soup.find_all("shreddit-comment"):
        if str(cm.get("depth") or "") != "0":
            continue
        thingid = str(cm.get("thingid") or "").strip()
        if thingid and thingid in seen_ids:
            continue

        author = str(cm.get("author") or "[deleted]").strip()
        # Skip stickied AutoModerator boilerplate unless it's the only thing
        is_automod = author.lower() == "automoderator"

        body_div = None
        if thingid:
            body_div = (
                cm.find("div", id=f"{thingid}-comment-rtjson-content")
                or cm.find("div", id=f"{thingid}-post-rtjson-content")
            )
        if body_div is None:
            for d in cm.find_all("div", attrs={"slot": "comment"}):
                if d.find_parent("shreddit-comment") == cm:
                    body_div = d
                    break

        body_text = _clean_text(_extract_tag_text(body_div)) if body_div is not None else ""
        if not body_text:
            # Comment might be an image/GIF reaction only
            if body_div is not None and body_div.find("img"):
                body_text = "[تصویر / GIF]"
            else:
                continue

        if body_text.lower() in ("[deleted]", "[removed]") and author.lower() == "[deleted]":
            continue

        score = _parse_int(cm.get("score"), 0)
        created_at = _format_timestamp(cm.get("created"))
        if thingid:
            seen_ids.add(thingid)

        comments.append(
            {
                "id": thingid,
                "author": author,
                "score": score,
                "text": body_text[:1500],
                "created_at": created_at,
                "is_automod": is_automod,
            }
        )

    # Prefer human comments first, push AutoModerator to the end
    human = [c for c in comments if not c.get("is_automod")]
    automod = [c for c in comments if c.get("is_automod")]
    ordered = human + automod
    return ordered[:limit]


# =========================================================
# Singleflight Helper
# =========================================================


async def _singleflight(registry: dict[str, asyncio.Task], key: str, coro_factory):
    existing = registry.get(key)
    if existing is not None and not existing.done():
        return await asyncio.shield(existing)
    task = asyncio.create_task(coro_factory())
    registry[key] = task
    try:
        return await asyncio.shield(task)
    finally:
        if registry.get(key) is task:
            registry.pop(key, None)


# =========================================================
# Public Async Service APIs
# =========================================================


async def get_subreddit_posts(
    subreddit: str,
    *,
    sort: str = "hot",
    time_filter: str = "week",
    limit: int = 10,
) -> dict[str, Any]:
    """Fetch posts from a subreddit (Hot / Top / New / Rising) with Redis cache + singleflight."""
    sub = extract_subreddit_name(subreddit)
    if not sub:
        raise RedditError("نام ساب‌ردیت نامعتبر است. مثال: `programming` یا `r/LocalLLaMA`")

    sort_key = sort.lower() if sort.lower() in _VALID_SUB_SORTS else "hot"
    t_key = time_filter.lower() if time_filter.lower() in _VALID_TIME_FILTERS else "week"
    sub_low = sub.lower()
    cache_key = f"rd:sub:v1:{sub_low}:{sort_key}:{t_key}:{limit}"

    cached = await cache_get(cache_key)
    if isinstance(cached, dict):
        err = cached.get("_error")
        if err == "not_found":
            raise RedditNotFoundError(f"ساب‌ردیت r/{sub} یافت نشد.")
        if err == "private":
            raise RedditPrivateError(f"ساب‌ردیت r/{sub} خصوصی یا مسدود است.")
        if cached.get("items") is not None:
            return cached

    async def _fetch() -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        display_sub = sub

        # 1. Fast path: OAuth JSON (~15KB, super low latency)
        oauth_params = {"limit": str(min(25, max(limit + 6, 15))), "raw_json": "1"}
        if sort_key == "top":
            oauth_params["t"] = t_key
        oauth_url = f"https://oauth.reddit.com/r/{urllib.parse.quote(sub)}/{sort_key}?{urllib.parse.urlencode(oauth_params)}"

        oauth_ok = False
        try:
            data = await _oauth_get_json(oauth_url)
            if isinstance(data, dict):
                children = (data.get("data") or {}).get("children") or []
                for ch in children:
                    if not isinstance(ch, dict) or ch.get("kind") != "t3":
                        continue
                    parsed = _parse_oauth_post(ch.get("data") or {})
                    if parsed:
                        display_sub = parsed.get("subreddit") or display_sub
                        items.append(parsed)
                        if len(items) >= limit:
                            break
                oauth_ok = True
        except RedditNotFoundError:
            await cache_set(cache_key, {"_error": "not_found"}, ttl_sec=REDDIT_NEGATIVE_CACHE_TTL)
            raise
        except RedditPrivateError:
            await cache_set(cache_key, {"_error": "private"}, ttl_sec=REDDIT_NEGATIVE_CACHE_TTL)
            raise
        except (RedditAuthError, RedditRateLimitError, RedditError) as e:
            logger.info("[Reddit] OAuth feed fallback to Shreddit HTML for r/%s: %s", sub, e)

        # 2. Automatic fallback: Shreddit HTML (works even if token_v2 expired!)
        if not oauth_ok:
            web_url = f"https://www.reddit.com/r/{urllib.parse.quote(sub)}/{sort_key}/"
            if sort_key == "top":
                web_url += f"?t={t_key}"
            try:
                html_text, _final = await _web_get_html(web_url)
            except RedditNotFoundError:
                await cache_set(cache_key, {"_error": "not_found"}, ttl_sec=REDDIT_NEGATIVE_CACHE_TTL)
                raise
            except RedditPrivateError:
                await cache_set(cache_key, {"_error": "private"}, ttl_sec=REDDIT_NEGATIVE_CACHE_TTL)
                raise

            soup = BeautifulSoup(html_text, "lxml")
            for sp in soup.find_all("shreddit-post"):
                parsed = _parse_shreddit_post_tag(sp)
                if not parsed or parsed.get("_blocked_nsfw"):
                    continue
                display_sub = parsed.get("subreddit") or display_sub
                items.append(parsed)
                if len(items) >= limit:
                    break

            if not items:
                low = html_text[:6000].lower()
                if "community not found" in low or "there aren't any communities" in low:
                    await cache_set(cache_key, {"_error": "not_found"}, ttl_sec=REDDIT_NEGATIVE_CACHE_TTL)
                    raise RedditNotFoundError(f"ساب‌ردیت r/{sub} یافت نشد.")

        result = {
            "subreddit": display_sub,
            "sort": sort_key,
            "time_filter": t_key,
            "items": items[:limit],
        }
        await cache_set(cache_key, result, ttl_sec=REDDIT_SUB_CACHE_TTL)
        return result

    return await _singleflight(_inflight_subs, cache_key, _fetch)


async def search_reddit(
    query: str,
    *,
    sort: str = "relevance",
    time_filter: str = "all",
    subreddit: str | None = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Search Reddit globally or inside a specific subreddit (supports `r/sub query` syntax)."""
    q = normalize_search_query(query)
    if len(q) < 2:
        raise RedditError("لطفاً حداقل ۲ کاراکتر برای جستجو وارد کنید.")

    # Optional inline `r/subreddit query` shortcut
    if not subreddit:
        m_sub = re.match(r"^r/([A-Za-z0-9_]{2,24})\s+(.+)$", q, re.IGNORECASE)
        if m_sub:
            subreddit = m_sub.group(1)
            q = m_sub.group(2).strip()

    sort_key = sort.lower() if sort.lower() in _VALID_SEARCH_SORTS else "relevance"
    t_key = time_filter.lower() if time_filter.lower() in _VALID_TIME_FILTERS else "all"
    sub_clean = extract_subreddit_name(subreddit) if subreddit else None

    cache_key = f"rd:srch:v1:{(sub_clean or 'all').lower()}:{sort_key}:{t_key}:{q.lower()}:{limit}"
    cached = await cache_get(cache_key)
    if isinstance(cached, list):
        return cached

    async def _fetch() -> list[dict[str, Any]]:
        params: dict[str, str] = {
            "q": q,
            "type": "posts",
            "sort": sort_key,
        }
        if t_key != "all":
            params["t"] = t_key
        if sub_clean:
            params["restrict_sr"] = "1"
            url = f"https://www.reddit.com/r/{urllib.parse.quote(sub_clean)}/search/?{urllib.parse.urlencode(params)}"
        else:
            url = f"https://www.reddit.com/search/?{urllib.parse.urlencode(params)}"

        html_text, _final = await _web_get_html(url)
        items = parse_shreddit_search_html(html_text, limit=limit)
        await cache_set(cache_key, items, ttl_sec=REDDIT_SEARCH_CACHE_TTL if items else 120)
        return items

    return await _singleflight(_inflight_searches, cache_key, _fetch)


async def get_reddit_post_detail(url_or_id: str) -> dict[str, Any]:
    """Fetch full details and media metadata of a Reddit post from any URL or ID."""
    ref = extract_reddit_post_ref(url_or_id)
    if not ref:
        raise RedditError(
            "لینک پست ردیت نامعتبر است. مثال: `https://www.reddit.com/r/programming/comments/...`"
        )

    cache_id = ref["post_id"] or re.sub(r"[^A-Za-z0-9]", "", ref["url"])[-24:]
    cache_key = f"rd:post:v2:{cache_id}"

    cached = await cache_get(cache_key)
    if isinstance(cached, dict):
        err = cached.get("_error")
        if err == "not_found":
            raise RedditNotFoundError("این پست در ردیت یافت نشد یا حذف شده است.")
        if err == "nsfw":
            raise RedditNSFWError("این پست دارای محتوای نامناسب (NSFW/+18) است و قابل دریافت نیست.")
        if cached.get("id"):
            return cached

    async def _fetch() -> dict[str, Any]:
        target_url = ref["url"]
        try:
            html_text, final_url = await _web_get_html(target_url)
        except RedditNotFoundError:
            await cache_set(cache_key, {"_error": "not_found"}, ttl_sec=REDDIT_NEGATIVE_CACHE_TTL)
            raise

        soup = BeautifulSoup(html_text, "lxml")
        sp = soup.find("shreddit-post")

        # Defensive fallback: if a slugged/custom URL returned an empty shell, retry canonical /comments/{id}/
        if sp is None and ref.get("post_id"):
            fallback_url = f"https://www.reddit.com/comments/{ref['post_id']}/"
            if fallback_url != target_url:
                try:
                    html_text, final_url = await _web_get_html(fallback_url)
                    soup = BeautifulSoup(html_text, "lxml")
                    sp = soup.find("shreddit-post")
                except RedditNotFoundError:
                    pass

        if sp is None:
            low = html_text[:6000].lower()
            if "nsfw" in low or "over18" in final_url.lower():
                await cache_set(cache_key, {"_error": "nsfw"}, ttl_sec=REDDIT_NEGATIVE_CACHE_TTL)
                raise RedditNSFWError(
                    "این پست دارای محتوای نامناسب (NSFW/+18) است و قابل دریافت نیست."
                )
            await cache_set(cache_key, {"_error": "not_found"}, ttl_sec=REDDIT_NEGATIVE_CACHE_TTL)
            raise RedditNotFoundError("پست مورد نظر یافت نشد یا دسترسی به آن ممکن نیست.")

        parsed = _parse_shreddit_post_tag(sp)
        if not parsed:
            raise RedditNotFoundError("اطلاعات پست قابل استخراج نبود.")
        if parsed.get("_blocked_nsfw"):
            await cache_set(cache_key, {"_error": "nsfw"}, ttl_sec=REDDIT_NEGATIVE_CACHE_TTL)
            raise RedditNSFWError(
                "این پست دارای محتوای نامناسب (NSFW/+18) است و قابل دریافت نیست."
            )

        await cache_set(cache_key, parsed, ttl_sec=REDDIT_POST_CACHE_TTL)
        # Also populate by canonical post_id when resolved from a /s/ share link
        if parsed.get("id") and f"rd:post:v2:{parsed['id']}" != cache_key:
            await cache_set(f"rd:post:v2:{parsed['id']}", parsed, ttl_sec=REDDIT_POST_CACHE_TTL)
        return parsed

    return await _singleflight(_inflight_posts, cache_key, _fetch)


async def get_reddit_top_comments(
    subreddit: str,
    post_id: str,
    *,
    sort: str = "top",
    limit: int = 15,
) -> list[dict[str, Any]]:
    """Fetch top-level comments of a Reddit post via Shreddit comments partial."""
    pid = (post_id or "").strip().lower()
    if pid.startswith("t3_"):
        pid = pid[3:]
    sub = (subreddit or "").strip()
    if not pid or not sub:
        raise RedditError("شناسه پست یا ساب‌ردیت برای دریافت کامنت‌ها ناقص است.")

    sort_key = sort.lower() if sort.lower() in _VALID_COMMENT_SORTS else "top"
    cache_key = f"rd:cmts:v1:{sub.lower()}:{pid}:{sort_key}:{limit}"

    cached = await cache_get(cache_key)
    if isinstance(cached, list):
        return cached

    async def _fetch() -> list[dict[str, Any]]:
        url = (
            f"https://www.reddit.com/svc/shreddit/comments/r/{urllib.parse.quote(sub)}/"
            f"t3_{urllib.parse.quote(pid)}?render-mode=partial&sort={sort_key}"
        )
        html_text, _final = await _web_get_html(
            url,
            accept="text/vnd.reddit.partial+html, text/html, */*",
        )
        comments = parse_shreddit_comments_html(html_text, limit=limit)
        await cache_set(cache_key, comments, ttl_sec=REDDIT_COMMENTS_CACHE_TTL if comments else 120)
        return comments

    return await _singleflight(_inflight_comments, cache_key, _fetch)


# =========================================================
# Media Downloader (FFmpeg HLS Audio+Video Merge + Verified Images + yt-dlp Fallback)
# =========================================================


def _detect_image_ext(data: bytes, url: str, content_type: str) -> str | None:
    """Verify binary magic bytes so HTML error pages are never saved as images."""
    if len(data) < 12:
        return None
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if "text/html" in content_type.lower() or data[:20].lstrip().lower().startswith((b"<!doctype", b"<html")):
        return None
    return None


def _sync_download_image(url: str, dest_base: str) -> tuple[str, str] | None:
    headers = {
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        "Sec-Fetch-Dest": "image",
        "Referer": "https://www.reddit.com/",
    }
    status, data, _final, resp_headers = _sync_http_get(url, headers, binary=True)
    if status != 200 or not isinstance(data, bytes):
        return None
    if len(data) > REDDIT_MAX_BYTES:
        return None
    ct = str(resp_headers.get("content-type", "") if resp_headers else "")
    ext = _detect_image_ext(data, url, ct)
    if not ext:
        return None
    out_path = f"{dest_base}{ext}"
    with open(out_path, "wb") as f:
        f.write(data)
    mtype = "gif" if ext == ".gif" else "photo"
    return out_path, mtype


async def _download_hls_with_ffmpeg(hls_url: str, out_path: str) -> bool:
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin or not hls_url:
        return False
    cmd = [
        ffmpeg_bin,
        "-y",
        "-loglevel",
        "error",
        "-headers",
        "Referer: https://www.reddit.com/\r\n",
        "-i",
        hls_url,
        "-c",
        "copy",
        "-bsf:a",
        "aac_adtstoasc",
        "-movflags",
        "+faststart",
        "-fs",
        str(REDDIT_MAX_BYTES),
        out_path,
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=90)
    except asyncio.TimeoutError:
        try:
            proc.kill()
            await proc.wait()
        except Exception:
            pass
        await remove_file_async(out_path)
        return False

    if proc.returncode == 0 and os.path.isfile(out_path) and os.path.getsize(out_path) > 1024:
        return True

    # Retry without aac_adtstoasc (for silent videos / GIFs with no audio stream)
    await remove_file_async(out_path)
    cmd_no_audio_bsf = [
        ffmpeg_bin,
        "-y",
        "-loglevel",
        "error",
        "-headers",
        "Referer: https://www.reddit.com/\r\n",
        "-i",
        hls_url,
        "-c",
        "copy",
        "-movflags",
        "+faststart",
        "-fs",
        str(REDDIT_MAX_BYTES),
        out_path,
    ]
    proc2 = await asyncio.create_subprocess_exec(
        *cmd_no_audio_bsf,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        await asyncio.wait_for(proc2.communicate(), timeout=90)
    except asyncio.TimeoutError:
        try:
            proc2.kill()
            await proc2.wait()
        except Exception:
            pass
        await remove_file_async(out_path)
        return False

    if proc2.returncode == 0 and os.path.isfile(out_path) and os.path.getsize(out_path) > 1024:
        return True

    logger.warning("[Reddit] ffmpeg HLS download failed: %s", stderr.decode("utf-8", errors="ignore")[:250])
    await remove_file_async(out_path)
    return False


async def _download_video_with_ytdlp(post_url: str, out_base: str) -> str | None:
    if not post_url:
        return None
    ytdlp_bin = shutil.which("yt-dlp")
    if ytdlp_bin:
        cmd = [ytdlp_bin]
    else:
        cmd = [sys.executable, "-m", "yt_dlp"]

    bundle = _acquire_cookie_bundle(require_oauth=False)
    out_tmpl = f"{out_base}.%(ext)s"
    cmd.extend(
        [
            "--no-playlist",
            "--no-warnings",
            "--merge-output-format",
            "mp4",
            "-f",
            "bestvideo[height<=720]+bestaudio/best[height<=720]/best",
            "--max-filesize",
            str(REDDIT_MAX_BYTES),
            "-o",
            out_tmpl,
        ]
    )
    if bundle and os.path.isfile(bundle.path):
        cmd.extend(["--cookies", bundle.path])
    proxy = _get_proxy()
    if proxy:
        cmd.extend(["--proxy", proxy])
    cmd.append(post_url)

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        await asyncio.wait_for(proc.communicate(), timeout=90)
    except asyncio.TimeoutError:
        try:
            proc.kill()
            await proc.wait()
        except Exception:
            pass
        return None

    for candidate in glob.glob(f"{out_base}.*"):
        if os.path.isfile(candidate) and os.path.getsize(candidate) > 1024:
            return candidate
    return None


async def async_download_reddit_media(
    media_items: list[dict[str, Any]],
    *,
    post_url: str = "",
    max_items: int = 10,
) -> list[tuple[str, str]]:
    """
    Download Reddit post media (video with audio, images, galleries, GIFs).
    Returns list of (local_file_path, media_type) where media_type is 'video' | 'photo' | 'gif'.
    """
    if not media_items:
        return []

    downloaded: list[tuple[str, str]] = []
    async with _REDDIT_DL_SEMAPHORE:
        for item in media_items[:max_items]:
            mtype = str(item.get("type") or "photo").lower()
            token = uuid.uuid4().hex[:12]
            base = os.path.join(DOWNLOAD_DIR, f"rd_{token}")

            if mtype in ("video", "gif") and (item.get("hls_url") or item.get("fallback_url")):
                out_mp4 = f"{base}.mp4"
                ok = False
                hls_url = str(item.get("hls_url") or "").strip()
                if hls_url:
                    ok = await _download_hls_with_ffmpeg(hls_url, out_mp4)
                if not ok and post_url:
                    ydl_path = await _download_video_with_ytdlp(post_url, base)
                    if ydl_path:
                        downloaded.append((ydl_path, "video"))
                        continue
                if not ok and item.get("fallback_url"):
                    ok = await _download_hls_with_ffmpeg(str(item["fallback_url"]), out_mp4)
                if ok:
                    downloaded.append((out_mp4, "video"))
                continue

            url = str(item.get("url") or "").strip()
            if not url:
                continue
            try:
                res = await asyncio.to_thread(_sync_download_image, url, base)
                if res:
                    downloaded.append(res)
            except Exception as e:
                logger.warning("[Reddit] Image download failed (%s): %s", url[:80], e)

    return downloaded
