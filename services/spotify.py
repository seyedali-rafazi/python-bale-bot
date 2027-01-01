# services/spotify.py
"""
High-scale async Spotify Service (metadata from Spotify + smart audio matching via yt-dlp):
- Safe URL/URI parsing & short-link resolution (`open.spotify.com`, `intl-*`, `spotify.link`, `spoti.fi`, `spotify:` URIs)
- Dual-mode metadata engine (works BOTH with and without Spotify API keys):
  1. Official Spotify Web API (Client Credentials OAuth 2.0) when `SPOTIFY_CLIENT_ID` & `SPOTIFY_CLIENT_SECRET` are set
  2. Public Embed (`__NEXT_DATA__`) + oEmbed fallback for direct track/album/playlist links (zero cookies / zero login)
  3. Graceful search fallback (YouTube Music / YouTube via `yt-dlp`) when Web API credentials are unavailable
- Smart scored audio matching (title, artist, duration proximity, unwanted-modifier penalties, 7-day match cache)
- Full ID3v2.3 metadata & high-res cover artwork embedding via ffmpeg
- High-concurrency engineering:
  - Explicit bounded FIFO download queue (`SpotifyDownloadQueue`) with live queue position & max-pending backpressure
  - Separate semaphores for API, downloads, batch ZIP, and ffmpeg tagging
  - Singleflight / in-flight request coalescing (prevents thundering herd)
  - L2 Redis cache + negative caching
  - 429 circuit breaker with `Retry-After` handling
  - Per-user sliding-window Redis rate limiter (with bounded local fallback)
  - Hard file-size guards & guaranteed temp-file cleanup
"""

from __future__ import annotations

import asyncio
import base64
from collections import OrderedDict
from contextlib import asynccontextmanager
import glob
import hashlib
import html as html_lib
import json
import logging
import os
import re
import shutil
import tempfile
import time
from typing import Any, Awaitable, Callable
import unicodedata
from urllib.parse import quote, urlparse
import uuid
import zipfile

import aiohttp
from dotenv import load_dotenv

from core.task_utils import remove_file_async
from services.cache_service import cache_get, cache_set
from services.http_client import get_http_session
from services.redis_client import get_async_redis, mark_redis_failure
from services.youtube import _base_ytdlp_cmd, get_base_search_cmd
from services.zip_utils import build_zip_and_split

load_dotenv()
logger = logging.getLogger(__name__)

# =========================================================
# Configuration (tunable via .env for high-volume scale)
# =========================================================

DOWNLOAD_DIR = os.getenv("SPOTIFY_DOWNLOAD_DIR", "sp_downloads")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

SPOTIFY_CLIENT_ID = (os.getenv("SPOTIFY_CLIENT_ID") or "").strip()
SPOTIFY_CLIENT_SECRET = (os.getenv("SPOTIFY_CLIENT_SECRET") or "").strip()
SPOTIFY_PROXY = (os.getenv("SPOTIFY_PROXY") or "").strip() or None
SPOTIFY_MARKET = (os.getenv("SPOTIFY_MARKET") or "US").strip().upper() or "US"

SPOTIFY_API_MAX_CONCURRENT = max(1, int(os.getenv("SPOTIFY_API_MAX_CONCURRENT", "8")))
SPOTIFY_DOWNLOAD_MAX_CONCURRENT = max(
    1, int(os.getenv("SPOTIFY_DOWNLOAD_MAX_CONCURRENT", "4"))
)
SPOTIFY_QUEUE_MAX_PENDING = max(
    SPOTIFY_DOWNLOAD_MAX_CONCURRENT,
    int(os.getenv("SPOTIFY_QUEUE_MAX_PENDING", "60")),
)
SPOTIFY_ZIP_MAX_CONCURRENT = max(1, int(os.getenv("SPOTIFY_ZIP_MAX_CONCURRENT", "2")))
SPOTIFY_FFMPEG_MAX_CONCURRENT = max(1, int(os.getenv("SPOTIFY_FFMPEG_MAX_CONCURRENT", "2")))

SPOTIFY_HTTP_TIMEOUT_SEC = max(5.0, float(os.getenv("SPOTIFY_HTTP_TIMEOUT_SEC", "15.0")))
SPOTIFY_SEARCH_TIMEOUT_SEC = max(10.0, float(os.getenv("SPOTIFY_SEARCH_TIMEOUT_SEC", "28.0")))
SPOTIFY_DL_TIMEOUT_SEC = max(30.0, float(os.getenv("SPOTIFY_DL_TIMEOUT_SEC", "180.0")))
SPOTIFY_MAX_BYTES = int(os.getenv("SPOTIFY_MAX_BYTES", str(120 * 1024 * 1024)))
SPOTIFY_MAX_PLAYLIST_TRACKS = max(5, int(os.getenv("SPOTIFY_MAX_PLAYLIST_TRACKS", "100")))
SPOTIFY_ZIP_MAX_TRACKS = max(1, int(os.getenv("SPOTIFY_ZIP_MAX_TRACKS", "25")))
SPOTIFY_ZIP_MAX_TOTAL_BYTES = int(
    os.getenv("SPOTIFY_ZIP_MAX_TOTAL_BYTES", str(350 * 1024 * 1024))
)

SPOTIFY_RESOLVE_CACHE_TTL = max(60, int(os.getenv("SPOTIFY_RESOLVE_CACHE_TTL", "1200")))
SPOTIFY_SEARCH_CACHE_TTL = max(60, int(os.getenv("SPOTIFY_SEARCH_CACHE_TTL", "600")))
SPOTIFY_MATCH_CACHE_TTL = max(3600, int(os.getenv("SPOTIFY_MATCH_CACHE_TTL", str(7 * 24 * 3600))))
SPOTIFY_NEGATIVE_CACHE_TTL = max(30, int(os.getenv("SPOTIFY_NEGATIVE_CACHE_TTL", "120")))
SPOTIFY_CIRCUIT_429_COOLDOWN_SEC = max(
    15.0, float(os.getenv("SPOTIFY_CIRCUIT_429_COOLDOWN_SEC", "60.0"))
)

SPOTIFY_USER_MAX_PER_MIN = max(1, int(os.getenv("SPOTIFY_USER_MAX_PER_MIN", "12")))
SPOTIFY_USER_WINDOW_SEC = max(10, int(os.getenv("SPOTIFY_USER_WINDOW_SEC", "60")))

_SPOTIFY_API_BASE = "https://api.spotify.com/v1"
_SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
_SPOTIFY_OEMBED_URL = "https://open.spotify.com/oembed"
_DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/132.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

_SPOTIFY_MAIN_HOSTS = frozenset({"open.spotify.com", "play.spotify.com"})
_SPOTIFY_SHORT_HOSTS = frozenset({"spotify.link", "spoti.fi", "www.spotify.link"})
_SPOTIFY_ALL_HOSTS = _SPOTIFY_MAIN_HOSTS | _SPOTIFY_SHORT_HOSTS

_URL_IN_TEXT_RE = re.compile(
    r"(?:https?://)?(?:open\.spotify\.com|play\.spotify\.com|spotify\.link|spoti\.fi|www\.spotify\.link)/[^\s<>'\"`]+",
    re.IGNORECASE,
)
_SPOTIFY_URI_RE = re.compile(
    r"\bspotify:(track|album|playlist):([A-Za-z0-9]{22})\b",
    re.IGNORECASE,
)
_SPOTIFY_PATH_RE = re.compile(
    r"^/(?:intl-[A-Za-z]{2}(?:-[A-Za-z]{2})?/)?(?:embed/)?(track|album|playlist)/([A-Za-z0-9]{22})(?:/|$)",
    re.IGNORECASE,
)
_NEXT_DATA_RE = re.compile(
    r'<script\s+id="__NEXT_DATA__"\s+type="application/json"[^>]*>(.*?)</script>',
    re.DOTALL | re.IGNORECASE,
)
_YT_PLAYLIST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,64}$")
_TRAILING_PUNCT = ".,;:!?)»]}\"'،؛"

_UNWANTED_TITLE_MODIFIERS = (
    "karaoke",
    "nightcore",
    "8d",
    "slowed",
    "reverb",
    "sped up",
    "speed up",
    "bass boosted",
    "cover",
    "instrumental",
    "live",
    "acoustic",
    "remix",
    "tutorial",
    "reaction",
    "lyrics video",
    "1 hour",
    "loop",
    "mashup",
    "parody",
    "piano version",
    "guitar version",
    "teaser",
    "trailer",
    "preview",
)

# =========================================================
# Runtime State (loop-safe lazy semaphores & singleflight)
# =========================================================

_api_sem: asyncio.Semaphore | None = None
_api_sem_loop: asyncio.AbstractEventLoop | None = None
_zip_sem: asyncio.Semaphore | None = None
_zip_sem_loop: asyncio.AbstractEventLoop | None = None
_ffmpeg_sem: asyncio.Semaphore | None = None
_ffmpeg_sem_loop: asyncio.AbstractEventLoop | None = None

_inflight_tasks: dict[str, asyncio.Task] = {}
_api_token_cache: tuple[str, float] | None = None
_api_token_lock: asyncio.Lock | None = None
_api_token_lock_loop: asyncio.AbstractEventLoop | None = None
_circuit_open_until: float = 0.0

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


class SpotifyError(Exception):
    """Base exception for Spotify service operations."""


class SpotifyNotFoundError(SpotifyError):
    """Track, album, or playlist was not found or is private/unavailable."""


class SpotifyRateLimitError(SpotifyError):
    """Rate limit, circuit breaker, or queue saturation hit."""


class SpotifyQueueFullError(SpotifyRateLimitError):
    """Global download queue is temporarily full (backpressure)."""


class SpotifyTooLargeError(SpotifyError):
    """Downloaded audio exceeds configured maximum file size."""


class SpotifyAudioMatchError(SpotifyError):
    """Could not find a playable matching audio stream for the Spotify track."""


# =========================================================
# Bounded FIFO Download Queue
# =========================================================


class SpotifyDownloadQueue:
    """
    Explicit bounded FIFO queue controlling concurrent audio downloads.

    Guarantees:
    - At most `max_concurrent` downloads execute simultaneously.
    - Pending waiters never exceed `max_pending` (sheds excess load early).
    - Tracks live queue position so users get accurate feedback while waiting.
    - Loop-safe (rebinds cleanly if tests create a new event loop).
    """

    def __init__(self, max_concurrent: int, max_pending: int) -> None:
        self.max_concurrent = max(1, int(max_concurrent))
        self.max_pending = max(self.max_concurrent, int(max_pending))
        self._loop: asyncio.AbstractEventLoop | None = None
        self._waiters: list[asyncio.Future[None]] = []
        self._active = 0
        self._total_completed = 0
        self._total_rejected = 0

    def _ensure_loop(self) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self._loop = loop
            self._waiters = []
            self._active = 0

    def snapshot(self) -> dict[str, int]:
        return {
            "active": self._active,
            "waiting": len(self._waiters),
            "max_concurrent": self.max_concurrent,
            "max_pending": self.max_pending,
            "total_completed": self._total_completed,
            "total_rejected": self._total_rejected,
        }

    def _grant_next(self) -> None:
        while self._active < self.max_concurrent and self._waiters:
            fut = self._waiters.pop(0)
            if not fut.done():
                self._active += 1
                fut.set_result(None)

    @asynccontextmanager
    async def slot(
        self,
        on_queued: Callable[[int, int], Awaitable[Any]] | None = None,
        on_started: Callable[[], Awaitable[Any]] | None = None,
    ):
        self._ensure_loop()
        waiter: asyncio.Future[None] | None = None
        acquired = False

        if self._active < self.max_concurrent and not self._waiters:
            self._active += 1
            acquired = True
        else:
            if len(self._waiters) >= self.max_pending:
                self._total_rejected += 1
                raise SpotifyQueueFullError(
                    f"صف دانلود اسپاتیفای موقتاً پر است ({len(self._waiters)} درخواست در انتظار). "
                    "لطفاً چند لحظه دیگر دوباره تلاش کنید."
                )
            loop = asyncio.get_running_loop()
            waiter = loop.create_future()
            self._waiters.append(waiter)
            position = len(self._waiters)
            if on_queued is not None:
                try:
                    await on_queued(position, self.max_concurrent)
                except Exception:
                    pass
            try:
                await waiter
                acquired = True
            except asyncio.CancelledError:
                if waiter in self._waiters:
                    self._waiters.remove(waiter)
                if waiter.done() and not waiter.cancelled():
                    # Slot was already granted right as cancellation arrived — release it.
                    self._active = max(0, self._active - 1)
                    self._grant_next()
                raise

        try:
            if on_started is not None:
                try:
                    await on_started()
                except Exception:
                    pass
            yield self.snapshot()
        finally:
            if acquired:
                self._active = max(0, self._active - 1)
                self._total_completed += 1
                self._grant_next()


download_queue = SpotifyDownloadQueue(
    max_concurrent=SPOTIFY_DOWNLOAD_MAX_CONCURRENT,
    max_pending=SPOTIFY_QUEUE_MAX_PENDING,
)


def get_spotify_queue_snapshot() -> dict[str, int]:
    """Return a lightweight snapshot of the Spotify download queue."""
    return download_queue.snapshot()


# =========================================================
# Concurrency & Coalescing Primitives
# =========================================================


def _get_api_sem() -> asyncio.Semaphore:
    global _api_sem, _api_sem_loop
    loop = asyncio.get_running_loop()
    if _api_sem is None or _api_sem_loop is not loop:
        _api_sem = asyncio.Semaphore(SPOTIFY_API_MAX_CONCURRENT)
        _api_sem_loop = loop
    return _api_sem


def _get_zip_sem() -> asyncio.Semaphore:
    global _zip_sem, _zip_sem_loop
    loop = asyncio.get_running_loop()
    if _zip_sem is None or _zip_sem_loop is not loop:
        _zip_sem = asyncio.Semaphore(SPOTIFY_ZIP_MAX_CONCURRENT)
        _zip_sem_loop = loop
    return _zip_sem


def _get_ffmpeg_sem() -> asyncio.Semaphore:
    global _ffmpeg_sem, _ffmpeg_sem_loop
    loop = asyncio.get_running_loop()
    if _ffmpeg_sem is None or _ffmpeg_sem_loop is not loop:
        _ffmpeg_sem = asyncio.Semaphore(SPOTIFY_FFMPEG_MAX_CONCURRENT)
        _ffmpeg_sem_loop = loop
    return _ffmpeg_sem


def _get_token_lock() -> asyncio.Lock:
    global _api_token_lock, _api_token_lock_loop
    loop = asyncio.get_running_loop()
    if _api_token_lock is None or _api_token_lock_loop is not loop:
        _api_token_lock = asyncio.Lock()
        _api_token_lock_loop = loop
    return _api_token_lock


async def _singleflight(key: str, factory: Callable[[], Awaitable[Any]]) -> Any:
    """Coalesce concurrent identical async operations into one upstream call."""
    existing = _inflight_tasks.get(key)
    if existing is not None and not existing.done():
        return await asyncio.shield(existing)

    task = asyncio.create_task(factory())
    _inflight_tasks[key] = task
    try:
        return await asyncio.shield(task)
    finally:
        if _inflight_tasks.get(key) is task:
            _inflight_tasks.pop(key, None)


def _is_circuit_open() -> bool:
    return time.monotonic() < _circuit_open_until


def _trip_circuit(cooldown_sec: float | None = None) -> None:
    global _circuit_open_until
    wait = SPOTIFY_CIRCUIT_429_COOLDOWN_SEC if cooldown_sec is None else max(5.0, float(cooldown_sec))
    _circuit_open_until = max(_circuit_open_until, time.monotonic() + wait)
    logger.warning("Spotify API circuit breaker opened for %.1fs", wait)


def has_spotify_api_credentials() -> bool:
    return bool(SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET)


async def check_spotify_rate_limit(user_id: str | int) -> bool:
    """Sliding-window per-user rate limit (Redis Lua with bounded local fallback)."""
    uid = str(user_id)
    now = time.time()
    member = f"{now:.6f}:{uuid.uuid4().hex[:8]}"
    redis_client = get_async_redis()
    if redis_client is not None:
        try:
            allowed = await redis_client.eval(
                _USER_RL_LUA,
                1,
                f"rl:sp:{uid}",
                now,
                SPOTIFY_USER_WINDOW_SEC,
                SPOTIFY_USER_MAX_PER_MIN,
                member,
            )
            return bool(int(allowed or 0))
        except Exception as exc:
            mark_redis_failure(exc)

    cutoff = now - SPOTIFY_USER_WINDOW_SEC
    hits = _local_user_rl.get(uid)
    if hits is None:
        if len(_local_user_rl) >= _LOCAL_RL_MAX_USERS:
            _local_user_rl.popitem(last=False)
        hits = []
        _local_user_rl[uid] = hits
    else:
        _local_user_rl.move_to_end(uid)
        hits[:] = [ts for ts in hits if ts > cutoff]

    if len(hits) >= SPOTIFY_USER_MAX_PER_MIN:
        return False
    hits.append(now)
    return True


# =========================================================
# Formatting & URL/URI Parsing Helpers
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


def make_safe_filename(title: str, artist: str = "", max_len: int = 80) -> str:
    clean_title = (title or "").strip()
    clean_artist = (artist or "").strip()
    if clean_artist and clean_title and not clean_title.lower().startswith(clean_artist.lower()):
        raw = f"{clean_artist} - {clean_title}"
    else:
        raw = clean_title or clean_artist or "spotify_track"
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", raw)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ._")
    if not cleaned:
        cleaned = "spotify_track"
    return cleaned[:max_len].rstrip(" ._") or "spotify_track"


def parse_spotify_ref(url_or_uri: str) -> tuple[str, str] | None:
    """Return `(kind, spotify_id)` for canonical Spotify track/album/playlist URLs or URIs."""
    raw = (url_or_uri or "").strip().rstrip(_TRAILING_PUNCT)
    if not raw:
        return None

    m_uri = _SPOTIFY_URI_RE.search(raw)
    if m_uri:
        return m_uri.group(1).lower(), m_uri.group(2)

    if not raw.lower().startswith(("http://", "https://")):
        raw = f"https://{raw}"
    try:
        parsed = urlparse(raw)
    except ValueError:
        return None

    host = (parsed.hostname or "").lower()
    if host not in _SPOTIFY_MAIN_HOSTS:
        return None
    m_path = _SPOTIFY_PATH_RE.match(parsed.path or "")
    if not m_path:
        return None
    return m_path.group(1).lower(), m_path.group(2)


def extract_spotify_url(text: str) -> str | None:
    """Extract a Spotify URL (track/album/playlist/short link) from user text."""
    if not text:
        return None
    m_uri = _SPOTIFY_URI_RE.search(text)
    if m_uri:
        kind, sp_id = m_uri.group(1).lower(), m_uri.group(2)
        return f"https://open.spotify.com/{kind}/{sp_id}"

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
    if host not in _SPOTIFY_ALL_HOSTS:
        return None
    if host in _SPOTIFY_SHORT_HOSTS:
        if not parsed.path or parsed.path == "/":
            return None
        return raw
    ref = parse_spotify_ref(raw)
    if not ref:
        return None
    kind, sp_id = ref
    return f"https://open.spotify.com/{kind}/{sp_id}"


def _cache_key(prefix: str, value: str) -> str:
    digest = hashlib.sha1(value.encode("utf-8", errors="ignore")).hexdigest()[:20]
    return f"sp:{prefix}:{digest}"


# =========================================================
# HTTP Helpers & Official Spotify Web API (Optional)
# =========================================================


async def _resolve_short_link(url: str) -> str:
    """Safely expand `spotify.link` / `spoti.fi` short URLs with host allowlist."""
    current = url
    session = await get_http_session()
    timeout = aiohttp.ClientTimeout(total=SPOTIFY_HTTP_TIMEOUT_SEC)
    for _ in range(5):
        parsed = urlparse(current)
        host = (parsed.hostname or "").lower()
        if host not in _SPOTIFY_ALL_HOSTS:
            raise SpotifyNotFoundError("لینک مقصد متعلق به اسپاتیفای نیست.")
        if host in _SPOTIFY_MAIN_HOSTS and parse_spotify_ref(current):
            return current
        async with session.get(
            current,
            headers=_DEFAULT_HEADERS,
            allow_redirects=False,
            proxy=SPOTIFY_PROXY,
            timeout=timeout,
        ) as resp:
            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.headers.get("Location", "").strip()
                if not loc:
                    break
                if loc.startswith("/"):
                    current = f"{parsed.scheme}://{parsed.netloc}{loc}"
                else:
                    current = loc
                continue
            body_text = await resp.text(errors="ignore")
            m = re.search(
                r"https://open\.spotify\.com/(?:intl-[A-Za-z-]+/)?(track|album|playlist)/([A-Za-z0-9]{22})",
                body_text,
            )
            if m:
                return f"https://open.spotify.com/{m.group(1)}/{m.group(2)}"
            break
    ref = parse_spotify_ref(current)
    if not ref:
        raise SpotifyNotFoundError("لینک کوتاه اسپاتیفای معتبر نبود یا منقضی شده است.")
    return f"https://open.spotify.com/{ref[0]}/{ref[1]}"


async def _get_spotify_api_token() -> str | None:
    """Fetch & cache Client Credentials OAuth token when configured."""
    global _api_token_cache
    if not has_spotify_api_credentials() or _is_circuit_open():
        return None
    now = time.monotonic()
    if _api_token_cache and now < _api_token_cache[1] - 30.0:
        return _api_token_cache[0]

    async with _get_token_lock():
        now = time.monotonic()
        if _api_token_cache and now < _api_token_cache[1] - 30.0:
            return _api_token_cache[0]

        basic = base64.b64encode(
            f"{SPOTIFY_CLIENT_ID}:{SPOTIFY_CLIENT_SECRET}".encode("utf-8")
        ).decode("ascii")
        session = await get_http_session()
        timeout = aiohttp.ClientTimeout(total=SPOTIFY_HTTP_TIMEOUT_SEC)
        try:
            async with session.post(
                _SPOTIFY_TOKEN_URL,
                data={"grant_type": "client_credentials"},
                headers={
                    "Authorization": f"Basic {basic}",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                proxy=SPOTIFY_PROXY,
                timeout=timeout,
            ) as resp:
                if resp.status == 429:
                    retry_after = float(resp.headers.get("Retry-After", "60") or 60)
                    _trip_circuit(retry_after)
                    return None
                if resp.status != 200:
                    logger.warning("Spotify token request failed: HTTP %s", resp.status)
                    return None
                data = await resp.json()
                token = str(data.get("access_token") or "").strip()
                expires_in = max(60, int(data.get("expires_in") or 3600))
                if not token:
                    return None
                _api_token_cache = (token, time.monotonic() + expires_in)
                return token
        except Exception as exc:
            logger.warning("Spotify token error: %s", exc)
            return None


async def _spotify_api_get(path: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """GET against Spotify Web API with semaphore, 429 circuit breaker, and graceful None fallback."""
    if _is_circuit_open():
        return None
    token = await _get_spotify_api_token()
    if not token:
        return None

    url = path if path.startswith("http") else f"{_SPOTIFY_API_BASE}{path}"
    session = await get_http_session()
    timeout = aiohttp.ClientTimeout(total=SPOTIFY_HTTP_TIMEOUT_SEC)
    async with _get_api_sem():
        try:
            async with session.get(
                url,
                params=params,
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                proxy=SPOTIFY_PROXY,
                timeout=timeout,
            ) as resp:
                if resp.status == 429:
                    retry_after = float(resp.headers.get("Retry-After", "60") or 60)
                    _trip_circuit(retry_after)
                    return None
                if resp.status == 404:
                    raise SpotifyNotFoundError("آیتم مورد نظر در اسپاتیفای یافت نشد یا خصوصی است.")
                if resp.status != 200:
                    logger.warning("Spotify API %s returned HTTP %s", path, resp.status)
                    return None
                return await resp.json()
        except SpotifyNotFoundError:
            raise
        except Exception as exc:
            logger.warning("Spotify API request failed (%s): %s", path, exc)
            return None


# =========================================================
# Normalizers (API + Public Embed JSON)
# =========================================================


def _pick_best_image(images: Any) -> str | None:
    if not isinstance(images, list) or not images:
        return None
    best_url = None
    best_width = -1
    for img in images:
        if not isinstance(img, dict):
            continue
        url = str(img.get("url") or "").strip()
        if not url:
            continue
        width = int(img.get("width") or 0)
        if width > best_width or best_url is None:
            best_width = width
            best_url = url
    return best_url


def _normalize_api_track(raw: dict[str, Any], album_override: dict[str, Any] | None = None) -> dict[str, Any]:
    sp_id = str(raw.get("id") or "").strip()
    artists_list = raw.get("artists") or []
    artists = [str(a.get("name") or "").strip() for a in artists_list if isinstance(a, dict) and a.get("name")]
    album_obj = raw.get("album") if isinstance(raw.get("album"), dict) else (album_override or {})
    release_date = str(album_obj.get("release_date") or "").strip()
    year = release_date[:4] if len(release_date) >= 4 else ""
    duration_ms = raw.get("duration_ms") or 0
    return {
        "kind": "track",
        "source": "spotify",
        "id": sp_id,
        "title": str(raw.get("name") or "بدون عنوان").strip(),
        "artist": ", ".join(artists) if artists else "Unknown Artist",
        "artists": artists,
        "album": str(album_obj.get("name") or "").strip(),
        "year": year,
        "track_number": int(raw.get("track_number") or 0) or None,
        "duration_sec": int(round(float(duration_ms) / 1000.0)) if duration_ms else None,
        "artwork_url": _pick_best_image(album_obj.get("images")),
        "url": f"https://open.spotify.com/track/{sp_id}" if sp_id else "",
        "explicit": bool(raw.get("explicit")),
    }


def _normalize_api_playlist(raw: dict[str, Any], tracks: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    sp_id = str(raw.get("id") or "").strip()
    owner_obj = raw.get("owner") if isinstance(raw.get("owner"), dict) else {}
    tracks_meta = raw.get("tracks") if isinstance(raw.get("tracks"), dict) else {}
    total = int(tracks_meta.get("total") or len(tracks or []))
    return {
        "kind": "playlist",
        "source": "spotify",
        "id": sp_id,
        "title": str(raw.get("name") or "پلی‌لیست اسپاتیفای").strip(),
        "owner": str(owner_obj.get("display_name") or owner_obj.get("id") or "").strip(),
        "description": html_lib.unescape(re.sub(r"<[^>]+>", "", str(raw.get("description") or ""))).strip(),
        "artwork_url": _pick_best_image(raw.get("images")),
        "track_count": total,
        "url": f"https://open.spotify.com/playlist/{sp_id}" if sp_id else "",
        "tracks": tracks if tracks is not None else [],
    }


def _parse_embed_entity(entity: dict[str, Any], kind: str, sp_id: str) -> dict[str, Any]:
    """Parse Spotify embed `__NEXT_DATA__` entity object into our canonical dict."""
    cover_sources = (entity.get("visualIdentity") or {}).get("image") or []
    artwork_url = None
    best_w = -1
    for img in cover_sources:
        if not isinstance(img, dict):
            continue
        u = str(img.get("url") or "").strip()
        w = int(img.get("maxWidth") or img.get("width") or 0)
        if u and w > best_w:
            best_w = w
            artwork_url = u
    if not artwork_url:
        artwork_url = _pick_best_image((entity.get("coverArt") or {}).get("sources"))

    if kind == "track":
        artists_raw = entity.get("artists") or []
        artists = [
            str(a.get("name") or "").strip()
            for a in artists_raw
            if isinstance(a, dict) and a.get("name")
        ]
        duration_ms = entity.get("duration") or 0
        release_iso = str((entity.get("releaseDate") or {}).get("isoString") or "")
        return {
            "kind": "track",
            "source": "spotify",
            "id": str(entity.get("id") or sp_id),
            "title": str(entity.get("title") or entity.get("name") or "بدون عنوان").strip(),
            "artist": ", ".join(artists) if artists else str(entity.get("subtitle") or "Unknown Artist").strip(),
            "artists": artists,
            "album": "",
            "year": release_iso[:4] if len(release_iso) >= 4 else "",
            "track_number": None,
            "duration_sec": int(round(float(duration_ms) / 1000.0)) if duration_ms else None,
            "artwork_url": artwork_url,
            "url": f"https://open.spotify.com/track/{sp_id}",
            "explicit": bool(entity.get("isExplicit")),
        }

    # album or playlist
    raw_tracks = entity.get("trackList") or []
    tracks: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_tracks[:SPOTIFY_MAX_PLAYLIST_TRACKS], start=1):
        if not isinstance(item, dict):
            continue
        t_uri = str(item.get("uri") or "")
        t_ref = parse_spotify_ref(t_uri)
        t_id = t_ref[1] if t_ref else ""
        subtitle = str(item.get("subtitle") or "").replace("\xa0", " ").strip()
        artists = [a.strip() for a in subtitle.split(",") if a.strip()] if subtitle else []
        dur_ms = item.get("duration") or 0
        tracks.append(
            {
                "kind": "track",
                "source": "spotify",
                "id": t_id or f"{sp_id}_{idx}",
                "title": str(item.get("title") or "بدون عنوان").strip(),
                "artist": subtitle or "Unknown Artist",
                "artists": artists,
                "album": str(entity.get("name") or entity.get("title") or "").strip() if kind == "album" else "",
                "year": "",
                "track_number": idx,
                "duration_sec": int(round(float(dur_ms) / 1000.0)) if dur_ms else None,
                "artwork_url": artwork_url,
                "url": f"https://open.spotify.com/track/{t_id}" if t_id else "",
                "explicit": bool(item.get("isExplicit")),
            }
        )

    owner = str(entity.get("subtitle") or "").replace("\xa0", " ").strip()
    release_iso = str((entity.get("releaseDate") or {}).get("isoString") or "")
    return {
        "kind": kind,
        "source": "spotify",
        "id": str(entity.get("id") or sp_id),
        "title": str(entity.get("name") or entity.get("title") or ("آلبوم اسپاتیفای" if kind == "album" else "پلی‌لیست اسپاتیفای")).strip(),
        "owner": owner,
        "year": release_iso[:4] if len(release_iso) >= 4 else "",
        "description": "",
        "artwork_url": artwork_url,
        "track_count": len(tracks),
        "url": f"https://open.spotify.com/{kind}/{sp_id}",
        "tracks": tracks,
        "embed_truncated": len(raw_tracks) >= 100,
    }


def _extract_embed_json(page_html: str) -> dict[str, Any] | None:
    if not page_html:
        return None
    m = _NEXT_DATA_RE.search(page_html)
    if not m:
        return None
    try:
        data = json.loads(m.group(1))
    except (ValueError, TypeError):
        return None
    entity = (
        data.get("props", {})
        .get("pageProps", {})
        .get("state", {})
        .get("data", {})
        .get("entity")
    )
    return entity if isinstance(entity, dict) else None


async def _fetch_embed_metadata(kind: str, sp_id: str) -> dict[str, Any]:
    """Fetch public Spotify embed page metadata (no API keys or cookies required)."""
    embed_url = f"https://open.spotify.com/embed/{kind}/{sp_id}"
    session = await get_http_session()
    timeout = aiohttp.ClientTimeout(total=SPOTIFY_HTTP_TIMEOUT_SEC)
    async with _get_api_sem():
        try:
            async with session.get(
                embed_url,
                headers=_DEFAULT_HEADERS,
                proxy=SPOTIFY_PROXY,
                timeout=timeout,
            ) as resp:
                if resp.status == 404:
                    raise SpotifyNotFoundError("آیتم مورد نظر در اسپاتیفای یافت نشد یا خصوصی است.")
                if resp.status == 429:
                    raise SpotifyRateLimitError("محدودیت موقت اسپاتیفای. لطفاً کمی بعد دوباره تلاش کنید.")
                if resp.status != 200:
                    raise SpotifyError(f"خطا در دریافت اطلاعات از اسپاتیفای (HTTP {resp.status}).")
                body = await resp.text(errors="ignore")
        except SpotifyError:
            raise
        except Exception as exc:
            raise SpotifyError(f"خطا در ارتباط با اسپاتیفای: {exc}") from exc

    entity = _extract_embed_json(body)
    if entity:
        return _parse_embed_entity(entity, kind, sp_id)

    # Fallback to oEmbed for minimal track/album/playlist title & cover
    try:
        async with session.get(
            _SPOTIFY_OEMBED_URL,
            params={"url": f"https://open.spotify.com/{kind}/{sp_id}"},
            headers=_DEFAULT_HEADERS,
            proxy=SPOTIFY_PROXY,
            timeout=timeout,
        ) as oresp:
            if oresp.status == 200:
                odata = await oresp.json()
                title = str(odata.get("title") or "").strip()
                thumb = str(odata.get("thumbnail_url") or "").strip() or None
                if kind == "track" and title:
                    return {
                        "kind": "track",
                        "source": "spotify",
                        "id": sp_id,
                        "title": title,
                        "artist": "Unknown Artist",
                        "artists": [],
                        "album": "",
                        "year": "",
                        "track_number": None,
                        "duration_sec": None,
                        "artwork_url": thumb,
                        "url": f"https://open.spotify.com/track/{sp_id}",
                        "explicit": False,
                    }
    except Exception:
        pass

    raise SpotifyNotFoundError("اطلاعات این لینک اسپاتیفای در دسترس نیست (ممکن است خصوصی یا حذف شده باشد).")


async def _fetch_api_collection_tracks(kind: str, sp_id: str, album_meta: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    tracks: list[dict[str, Any]] = []
    offset = 0
    limit = 50 if kind == "album" else 100
    endpoint = f"/albums/{sp_id}/tracks" if kind == "album" else f"/playlists/{sp_id}/tracks"

    while len(tracks) < SPOTIFY_MAX_PLAYLIST_TRACKS:
        data = await _spotify_api_get(
            endpoint,
            params={"limit": min(limit, SPOTIFY_MAX_PLAYLIST_TRACKS - len(tracks)), "offset": offset, "market": SPOTIFY_MARKET},
        )
        if not data or not isinstance(data.get("items"), list):
            break
        items = data["items"]
        if not items:
            break
        for entry in items:
            raw_track = entry.get("track") if kind == "playlist" and isinstance(entry, dict) else entry
            if not isinstance(raw_track, dict):
                continue
            if raw_track.get("is_local") or not raw_track.get("name"):
                continue
            tracks.append(_normalize_api_track(raw_track, album_override=album_meta))
            if len(tracks) >= SPOTIFY_MAX_PLAYLIST_TRACKS:
                break
        if not data.get("next"):
            break
        offset += len(items)
    return tracks


async def _resolve_via_api(kind: str, sp_id: str) -> dict[str, Any] | None:
    if not has_spotify_api_credentials() or _is_circuit_open():
        return None
    if kind == "track":
        raw = await _spotify_api_get(f"/tracks/{sp_id}", params={"market": SPOTIFY_MARKET})
        if not raw:
            return None
        return _normalize_api_track(raw)

    if kind == "album":
        raw = await _spotify_api_get(f"/albums/{sp_id}", params={"market": SPOTIFY_MARKET})
        if not raw:
            return None
        items = ((raw.get("tracks") or {}).get("items")) or []
        tracks = [_normalize_api_track(t, album_override=raw) for t in items[:SPOTIFY_MAX_PLAYLIST_TRACKS] if isinstance(t, dict)]
        total = int((raw.get("tracks") or {}).get("total") or len(tracks))
        if len(tracks) < min(total, SPOTIFY_MAX_PLAYLIST_TRACKS) and (raw.get("tracks") or {}).get("next"):
            tracks = await _fetch_api_collection_tracks("album", sp_id, album_meta=raw)
        artists = [str(a.get("name") or "").strip() for a in (raw.get("artists") or []) if isinstance(a, dict) and a.get("name")]
        release_date = str(raw.get("release_date") or "").strip()
        return {
            "kind": "album",
            "source": "spotify",
            "id": str(raw.get("id") or sp_id),
            "title": str(raw.get("name") or "آلبوم اسپاتیفای").strip(),
            "owner": ", ".join(artists),
            "year": release_date[:4] if len(release_date) >= 4 else "",
            "description": "",
            "artwork_url": _pick_best_image(raw.get("images")),
            "track_count": total,
            "url": f"https://open.spotify.com/album/{sp_id}",
            "tracks": tracks,
        }

    # playlist
    raw = await _spotify_api_get(f"/playlists/{sp_id}", params={"market": SPOTIFY_MARKET})
    if not raw:
        return None
    tracks_obj = raw.get("tracks") or {}
    tracks: list[dict[str, Any]] = []
    for entry in (tracks_obj.get("items") or []):
        t = entry.get("track") if isinstance(entry, dict) else None
        if isinstance(t, dict) and not t.get("is_local") and t.get("name"):
            tracks.append(_normalize_api_track(t))
            if len(tracks) >= SPOTIFY_MAX_PLAYLIST_TRACKS:
                break
    total = int(tracks_obj.get("total") or len(tracks))
    if len(tracks) < min(total, SPOTIFY_MAX_PLAYLIST_TRACKS) and tracks_obj.get("next"):
        tracks = await _fetch_api_collection_tracks("playlist", sp_id)
    return _normalize_api_playlist(raw, tracks=tracks)


async def resolve_spotify_url(url_or_uri: str) -> dict[str, Any]:
    """
    Resolve a Spotify URL or URI into canonical metadata (`track`, `album`, or `playlist`).
    Uses L2 cache + singleflight + Official Web API (if configured) + public Embed fallback.
    """
    cleaned = extract_spotify_url(url_or_uri)
    if not cleaned:
        raise SpotifyNotFoundError("لینک یا شناسه معتبر اسپاتیفای یافت نشد.")

    parsed = urlparse(cleaned)
    if (parsed.hostname or "").lower() in _SPOTIFY_SHORT_HOSTS:
        cleaned = await _resolve_short_link(cleaned)

    ref = parse_spotify_ref(cleaned)
    if not ref:
        raise SpotifyNotFoundError("فقط لینک‌های آهنگ (track)، آلبوم (album) و پلی‌لیست (playlist) پشتیبانی می‌شوند.")
    kind, sp_id = ref
    ckey = _cache_key("resolve", f"{kind}:{sp_id}")

    async def _do_resolve() -> dict[str, Any]:
        cached = await cache_get(ckey)
        if cached is not None:
            if cached == {"__not_found__": True}:
                raise SpotifyNotFoundError("آیتم مورد نظر در اسپاتیفای یافت نشد یا خصوصی است.")
            return cached

        result: dict[str, Any] | None = None
        try:
            result = await _resolve_via_api(kind, sp_id)
            if result is None:
                result = await _fetch_embed_metadata(kind, sp_id)
        except SpotifyNotFoundError:
            await cache_set(ckey, {"__not_found__": True}, ttl_sec=SPOTIFY_NEGATIVE_CACHE_TTL)
            raise

        await cache_set(ckey, result, ttl_sec=SPOTIFY_RESOLVE_CACHE_TTL)
        return result

    return await _singleflight(ckey, _do_resolve)


# =========================================================
# Dedicated Search: Tracks & Playlists
# =========================================================


async def _run_ytdlp_json_lines(args: list[str], timeout_sec: float) -> list[dict[str, Any]]:
    cmd = [*get_base_search_cmd(), "--dump-json", "--no-warnings", "--ignore-errors", *args]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, _stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
    except asyncio.TimeoutError:
        try:
            proc.kill()
            await proc.wait()
        except Exception:
            pass
        raise SpotifyError("زمان جستجو به پایان رسید. لطفاً دوباره تلاش کنید.")

    items: list[dict[str, Any]] = []
    for line in stdout.decode("utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                items.append(obj)
        except ValueError:
            continue
    return items


def _normalize_yt_track_item(raw: dict[str, Any]) -> dict[str, Any] | None:
    vid = str(raw.get("id") or "").strip()
    title = str(raw.get("track") or raw.get("title") or "").strip()
    if not vid or not title:
        return None
    artist = str(raw.get("artist") or raw.get("uploader") or raw.get("channel") or "Unknown Artist").strip()
    artist = re.sub(r"\s*-\s*Topic$", "", artist, flags=re.IGNORECASE).strip()
    if " - " in title and not raw.get("artist"):
        parts = title.split(" - ", 1)
        if len(parts[0].strip()) >= 2 and len(parts[1].strip()) >= 2:
            artist = parts[0].strip()
            title = parts[1].strip()
    dur = raw.get("duration")
    thumb = raw.get("thumbnail") or _pick_best_image(raw.get("thumbnails"))
    return {
        "kind": "track",
        "source": "youtube_fallback",
        "id": f"yt_{vid}",
        "yt_video_id": vid,
        "title": title,
        "artist": artist or "Unknown Artist",
        "artists": [artist] if artist else [],
        "album": str(raw.get("album") or "").strip(),
        "year": str(raw.get("release_year") or "").strip(),
        "track_number": None,
        "duration_sec": int(round(float(dur))) if isinstance(dur, (int, float)) and dur > 0 else None,
        "artwork_url": str(thumb).strip() if thumb else None,
        "url": f"https://www.youtube.com/watch?v={vid}",
        "explicit": False,
    }


async def search_spotify_tracks(query: str, limit: int = 24) -> tuple[list[dict[str, Any]], str]:
    """
    Search tracks in Spotify (Web API when configured, otherwise YouTube Music/YouTube fallback).
    Returns `(tracks, mode)` where `mode` is `"spotify_api"` or `"fallback"`.
    """
    q = (query or "").strip()[:120]
    if not q:
        return [], "spotify_api" if has_spotify_api_credentials() else "fallback"

    limit = max(1, min(50, int(limit)))
    ckey = _cache_key("srch_trk", f"{q.lower()}:{limit}")

    async def _do_search() -> tuple[list[dict[str, Any]], str]:
        cached = await cache_get(ckey)
        if isinstance(cached, dict) and isinstance(cached.get("items"), list):
            return cached["items"], str(cached.get("mode") or "fallback")

        if has_spotify_api_credentials() and not _is_circuit_open():
            data = await _spotify_api_get(
                "/search",
                params={"q": q, "type": "track", "limit": limit, "market": SPOTIFY_MARKET},
            )
            if data and isinstance((data.get("tracks") or {}).get("items"), list):
                items = [
                    _normalize_api_track(t)
                    for t in data["tracks"]["items"]
                    if isinstance(t, dict) and t.get("id") and t.get("name")
                ]
                await cache_set(ckey, {"items": items, "mode": "spotify_api"}, ttl_sec=SPOTIFY_SEARCH_CACHE_TTL)
                return items, "spotify_api"

        # Graceful fallback without API keys
        async with _get_api_sem():
            raw_items = await _run_ytdlp_json_lines(
                ["--flat-playlist", "--no-playlist", f"ytsearch{min(limit, 24)}:{q}"],
                timeout_sec=SPOTIFY_SEARCH_TIMEOUT_SEC,
            )
        items = []
        seen: set[str] = set()
        for raw in raw_items:
            norm = _normalize_yt_track_item(raw)
            if norm and norm["yt_video_id"] not in seen:
                seen.add(norm["yt_video_id"])
                items.append(norm)
        if items:
            await cache_set(ckey, {"items": items, "mode": "fallback"}, ttl_sec=SPOTIFY_SEARCH_CACHE_TTL)
        return items, "fallback"

    return await _singleflight(ckey, _do_search)


async def search_spotify_playlists(query: str, limit: int = 18) -> tuple[list[dict[str, Any]], str]:
    """
    Search playlists in Spotify (Web API when configured, otherwise music playlist fallback).
    Returns `(playlists, mode)` where `mode` is `"spotify_api"` or `"fallback"`.
    """
    q = (query or "").strip()[:120]
    if not q:
        return [], "spotify_api" if has_spotify_api_credentials() else "fallback"

    limit = max(1, min(30, int(limit)))
    ckey = _cache_key("srch_pl", f"{q.lower()}:{limit}")

    async def _do_search() -> tuple[list[dict[str, Any]], str]:
        cached = await cache_get(ckey)
        if isinstance(cached, dict) and isinstance(cached.get("items"), list):
            return cached["items"], str(cached.get("mode") or "fallback")

        if has_spotify_api_credentials() and not _is_circuit_open():
            data = await _spotify_api_get(
                "/search",
                params={"q": q, "type": "playlist", "limit": limit, "market": SPOTIFY_MARKET},
            )
            if data and isinstance((data.get("playlists") or {}).get("items"), list):
                items = [
                    _normalize_api_playlist(p)
                    for p in data["playlists"]["items"]
                    if isinstance(p, dict) and p.get("id") and p.get("name")
                ]
                await cache_set(ckey, {"items": items, "mode": "spotify_api"}, ttl_sec=SPOTIFY_SEARCH_CACHE_TTL)
                return items, "spotify_api"

        # Graceful fallback: YouTube music playlist search (sp=EgIQAw== filters to playlists)
        search_url = f"https://www.youtube.com/results?search_query={quote(q + ' playlist music')}&sp=EgIQAw%3D%3D"
        async with _get_api_sem():
            raw_items = await _run_ytdlp_json_lines(
                ["--flat-playlist", "--playlist-end", str(min(limit, 18)), search_url],
                timeout_sec=SPOTIFY_SEARCH_TIMEOUT_SEC,
            )
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw in raw_items:
            pid = str(raw.get("id") or "").strip()
            title = str(raw.get("title") or "").strip()
            if not pid or not title or pid in seen or not _YT_PLAYLIST_ID_RE.match(pid):
                continue
            seen.add(pid)
            p_url = str(raw.get("url") or f"https://www.youtube.com/playlist?list={pid}").strip()
            if not p_url.startswith("http"):
                p_url = f"https://www.youtube.com/playlist?list={pid}"
            items.append(
                {
                    "kind": "playlist",
                    "source": "youtube_fallback",
                    "id": f"ytpl_{pid}",
                    "yt_playlist_id": pid,
                    "title": title,
                    "owner": str(raw.get("uploader") or raw.get("channel") or "").strip(),
                    "description": "",
                    "artwork_url": str(raw.get("thumbnail") or _pick_best_image(raw.get("thumbnails")) or "").strip() or None,
                    "track_count": int(raw.get("playlist_count") or 0),
                    "url": p_url,
                    "tracks": [],
                }
            )
        if items:
            await cache_set(ckey, {"items": items, "mode": "fallback"}, ttl_sec=SPOTIFY_SEARCH_CACHE_TTL)
        return items, "fallback"

    return await _singleflight(ckey, _do_search)


async def get_spotify_playlist_detail(playlist: dict[str, Any]) -> dict[str, Any]:
    """Hydrate a playlist/album summary with its full tracklist (supports both Spotify & fallback playlists)."""
    if playlist.get("tracks"):
        return playlist

    if playlist.get("source") == "youtube_fallback" or playlist.get("yt_playlist_id"):
        pid = str(playlist.get("yt_playlist_id") or "").strip()
        p_url = str(playlist.get("url") or f"https://www.youtube.com/playlist?list={pid}").strip()
        ckey = _cache_key("pl_det_yt", pid or p_url)

        async def _load_yt_pl() -> dict[str, Any]:
            cached = await cache_get(ckey)
            if isinstance(cached, dict) and isinstance(cached.get("tracks"), list):
                return cached
            async with _get_api_sem():
                raw_items = await _run_ytdlp_json_lines(
                    ["--flat-playlist", "--playlist-end", str(SPOTIFY_MAX_PLAYLIST_TRACKS), p_url],
                    timeout_sec=SPOTIFY_SEARCH_TIMEOUT_SEC,
                )
            tracks: list[dict[str, Any]] = []
            for idx, raw in enumerate(raw_items, start=1):
                norm = _normalize_yt_track_item(raw)
                if norm:
                    norm["track_number"] = idx
                    tracks.append(norm)
            result = {
                **playlist,
                "tracks": tracks,
                "track_count": len(tracks),
            }
            if tracks:
                await cache_set(ckey, result, ttl_sec=SPOTIFY_RESOLVE_CACHE_TTL)
            return result

        return await _singleflight(ckey, _load_yt_pl)

    url = str(playlist.get("url") or "").strip()
    if not url and playlist.get("id"):
        kind = playlist.get("kind") or "playlist"
        url = f"https://open.spotify.com/{kind}/{playlist['id']}"
    return await resolve_spotify_url(url)


# =========================================================
# Smart Audio Matching (Title + Artist + Duration Scoring)
# =========================================================


def _strip_latin_accents(text: str) -> str:
    """Fold Latin diacritics (e.g. château -> chateau) without altering Persian/Arabic script."""
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if 0x00C0 <= code <= 0x024F or 0x1E00 <= code <= 0x1EFF:
            decomposed = unicodedata.normalize("NFKD", ch)
            out.append("".join(c for c in decomposed if unicodedata.category(c) != "Mn"))
        else:
            out.append(ch)
    return "".join(out)


def _normalize_match_text(text: str) -> str:
    s = _strip_latin_accents((text or "").lower())
    s = re.sub(r"[\(\[\{].*?[\)\]\}]", " ", s)
    s = re.sub(r"\b(feat|ft|featuring)\.?\b", " ", s)
    s = re.sub(r"[^\w\s\u0600-\u06FF]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def score_audio_candidate(track: dict[str, Any], candidate: dict[str, Any]) -> float:
    """
    Score how well a YouTube candidate matches a Spotify track.
    Higher is better; negative scores are rejected as poor matches.
    """
    sp_title_raw = str(track.get("title") or "").lower()
    sp_title = _normalize_match_text(sp_title_raw)
    sp_artists_raw = str(track.get("artist") or "").lower()
    sp_artist_tokens = [
        tok for tok in _normalize_match_text(sp_artists_raw).split() if len(tok) >= 2
    ]
    sp_title_tokens = [tok for tok in sp_title.split() if len(tok) >= 2]
    sp_dur = track.get("duration_sec")

    cand_title_raw = str(candidate.get("title") or "").lower()
    cand_channel = str(candidate.get("uploader") or candidate.get("channel") or "").lower()
    cand_combined = f"{cand_title_raw} {cand_channel}"
    cand_norm = _normalize_match_text(cand_title_raw)
    cand_dur = candidate.get("duration")

    score = 0.0

    # Title overlap (up to +50)
    if sp_title_tokens:
        hits = sum(1 for tok in sp_title_tokens if tok in cand_norm)
        score += 50.0 * (hits / len(sp_title_tokens))
    if sp_title and sp_title in cand_norm:
        score += 12.0

    # Artist overlap (up to +30)
    if sp_artist_tokens:
        hits = sum(1 for tok in sp_artist_tokens if tok in _normalize_match_text(cand_combined))
        score += 30.0 * (hits / len(sp_artist_tokens))

    # Duration proximity (huge signal — rejects clips/loops/wrong versions)
    if isinstance(sp_dur, (int, float)) and sp_dur > 0 and isinstance(cand_dur, (int, float)) and cand_dur > 0:
        diff = abs(float(cand_dur) - float(sp_dur))
        if diff <= 3:
            score += 35.0
        elif diff <= 8:
            score += 22.0
        elif diff <= 15:
            score += 8.0
        elif diff <= 30:
            score -= 12.0
        elif diff <= 60:
            score -= 35.0
        else:
            score -= 70.0

    # Official audio / Topic bonus
    if "topic" in cand_channel or "official audio" in cand_title_raw:
        score += 14.0
    elif "official" in cand_title_raw and "video" not in cand_title_raw:
        score += 6.0

    # Penalize unwanted modifiers unless requested by the original Spotify title
    for mod in _UNWANTED_TITLE_MODIFIERS:
        if mod in cand_title_raw and mod not in sp_title_raw:
            score -= 28.0

    return score


_MAX_YT_CANDIDATE_ATTEMPTS = 3

_YT_UNAVAILABLE_MARKERS = (
    "video unavailable",
    "this video is not available",
    "this video is unavailable",
    "private video",
    "video has been removed",
    "has not made this video available",
    "not available in your country",
    "members-only",
    "join this channel to get access",
)


def _is_yt_video_unavailable(err_txt: str) -> bool:
    low = (err_txt or "").lower()
    return any(marker in low for marker in _YT_UNAVAILABLE_MARKERS)


def _track_match_cache_key(track: dict[str, Any]) -> str | None:
    sp_id = str(track.get("id") or "").strip()
    title = str(track.get("title") or "").strip()
    artist = str(track.get("artist") or "").strip()
    if sp_id:
        return _cache_key("ytmatch", sp_id)
    if title:
        return _cache_key("ytmatch", f"{artist}:{title}")
    return None


async def _find_youtube_match_candidates(
    track: dict[str, Any],
    *,
    exclude_ids: set[str] | None = None,
    max_candidates: int = 4,
) -> list[str]:
    """Search YouTube and return ranked playable-candidate video IDs for a track."""
    title = str(track.get("title") or "").strip()
    artist = str(track.get("artist") or "").strip()
    if not title:
        raise SpotifyAudioMatchError("نام آهنگ برای جستجوی صوتی مشخص نیست.")

    query = f"{artist} {title} audio".strip() if artist and artist != "Unknown Artist" else f"{title} audio"
    candidates = await _run_ytdlp_json_lines(
        ["--flat-playlist", "--no-playlist", f"ytsearch6:{query}"],
        timeout_sec=SPOTIFY_SEARCH_TIMEOUT_SEC,
    )
    if not candidates:
        return []

    excluded = exclude_ids or set()
    scored: list[tuple[float, str]] = []
    seen: set[str] = set()
    for cand in candidates:
        vid = str(cand.get("id") or "").strip()
        if not vid or len(vid) != 11 or vid in excluded or vid in seen:
            continue
        seen.add(vid)
        sc = score_audio_candidate(track, cand)
        if sc >= -15.0:
            scored.append((sc, vid))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [vid for _sc, vid in scored[: max(1, max_candidates)]]


async def _find_best_youtube_match(track: dict[str, Any]) -> str:
    """Resolve the best matching YouTube video ID for a Spotify track."""
    existing_vid = str(track.get("yt_video_id") or "").strip()
    if existing_vid:
        return existing_vid

    match_key = _track_match_cache_key(track)
    if match_key:
        cached_vid = await cache_get(match_key)
        if isinstance(cached_vid, str) and len(cached_vid) == 11:
            return cached_vid

    candidates = await _find_youtube_match_candidates(track, max_candidates=1)
    if not candidates:
        raise SpotifyAudioMatchError("نسخه صوتی دقیق و مطمئنی برای این آهنگ پیدا نشد.")
    return candidates[0]


# =========================================================
# Artwork & ID3 Metadata Embedding
# =========================================================


async def async_download_spotify_artwork(artwork_url: str | None) -> bytes | None:
    url = (artwork_url or "").strip()
    if not url or not url.startswith(("http://", "https://")):
        return None
    session = await get_http_session()
    timeout = aiohttp.ClientTimeout(total=SPOTIFY_HTTP_TIMEOUT_SEC)
    try:
        async with session.get(url, headers=_DEFAULT_HEADERS, proxy=SPOTIFY_PROXY, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            data = await resp.read()
            if 0 < len(data) <= 8 * 1024 * 1024:
                return data
    except Exception:
        pass
    return None


async def _embed_id3_and_cover(
    mp3_path: str,
    track: dict[str, Any],
    artwork_bytes: bytes | None,
) -> str:
    """Embed Spotify ID3v2.3 tags and cover art into MP3 using ffmpeg stream-copy."""
    if not shutil.which("ffmpeg"):
        return mp3_path

    out_path = f"{os.path.splitext(mp3_path)[0]}.tagged.mp3"
    cover_path: str | None = None
    try:
        cmd = ["ffmpeg", "-y", "-v", "error", "-i", mp3_path]
        if artwork_bytes:
            cover_path = f"{os.path.splitext(mp3_path)[0]}.cover.jpg"
            await asyncio.to_thread(_write_bytes, cover_path, artwork_bytes)
            cmd.extend(["-i", cover_path, "-map", "0:a:0", "-map", "1:v:0", "-c:v", "copy"])
            cmd.extend(
                [
                    "-metadata:s:v",
                    "title=Album cover",
                    "-metadata:s:v",
                    "comment=Cover (front)",
                ]
            )
        else:
            cmd.extend(["-map", "0:a:0"])

        cmd.extend(["-c:a", "copy", "-id3v2_version", "3"])
        title = str(track.get("title") or "").strip()
        artist = str(track.get("artist") or "").strip()
        album = str(track.get("album") or "").strip()
        year = str(track.get("year") or "").strip()
        track_num = track.get("track_number")
        if title:
            cmd.extend(["-metadata", f"title={title}"])
        if artist and artist != "Unknown Artist":
            cmd.extend(["-metadata", f"artist={artist}"])
        if album:
            cmd.extend(["-metadata", f"album={album}"])
        if year:
            cmd.extend(["-metadata", f"date={year}"])
        if track_num:
            cmd.extend(["-metadata", f"track={track_num}"])
        cmd.append(out_path)

        async with _get_ffmpeg_sem():
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await asyncio.wait_for(proc.communicate(), timeout=45.0)
            if proc.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 0:
                await remove_file_async(mp3_path)
                return out_path
    except Exception as exc:
        logger.debug("ffmpeg tagging skipped: %s", exc)
    finally:
        if cover_path:
            await remove_file_async(cover_path)
    if os.path.exists(out_path):
        await remove_file_async(out_path)
    return mp3_path


def _write_bytes(path: str, data: bytes) -> None:
    with open(path, "wb") as fh:
        fh.write(data)


def _find_downloaded_audio(prefix: str) -> str | None:
    matches = sorted(glob.glob(f"{prefix}.*"), key=lambda p: os.path.getsize(p) if os.path.exists(p) else 0, reverse=True)
    for m in matches:
        if os.path.splitext(m)[1].lower() in (".mp3", ".m4a", ".opus", ".ogg", ".webm"):
            return m
    return None


# =========================================================
# Track Download & Batch ZIP (Queue-Controlled)
# =========================================================


def _build_spotify_ytdlp_cmd(*, use_embed_client: bool = False) -> list[str]:
    """Build yt-dlp base command for Spotify audio downloads.

    Default (`use_embed_client=False`) strips `youtube:player_client=android_embed,web_embedded`
    so yt-dlp can fetch pure audio-only streams (faster, smaller) and download music tracks
    whose record labels disable embedding. Keeps IPv4/IPv6 flags, node JS runtime, ejs, and cookies.
    """
    base = list(_base_ytdlp_cmd())
    if use_embed_client:
        return base
    filtered: list[str] = []
    skip_next = False
    for i, arg in enumerate(base):
        if skip_next:
            skip_next = False
            continue
        if arg == "--extractor-args" and i + 1 < len(base) and "player_client=" in base[i + 1]:
            skip_next = True
            continue
        filtered.append(arg)
    return filtered


async def _run_single_ytdlp_audio(
    yt_vid: str,
    base_prefix: str,
    out_template: str,
    *,
    use_embed_client: bool = False,
) -> tuple[str | None, str, int]:
    yt_url = f"https://www.youtube.com/watch?v={yt_vid}"
    cmd = [
        *_build_spotify_ytdlp_cmd(use_embed_client=use_embed_client),
        "--no-warnings",
        "-f",
        "bestaudio/best",
        "--extract-audio",
        "--audio-format",
        "mp3",
        "--audio-quality",
        "192K",
        "--max-filesize",
        f"{max(1, SPOTIFY_MAX_BYTES // (1024 * 1024))}M",
        "-o",
        out_template,
        yt_url,
    ]
    proc: asyncio.subprocess.Process | None = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _out, err = await asyncio.wait_for(proc.communicate(), timeout=SPOTIFY_DL_TIMEOUT_SEC)
    except asyncio.TimeoutError:
        if proc is not None:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
        for leftover in glob.glob(f"{base_prefix}.*"):
            await remove_file_async(leftover)
        raise SpotifyError("زمان دانلود آهنگ به پایان رسید. لطفاً دوباره تلاش کنید.")
    except BaseException:
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
        for leftover in glob.glob(f"{base_prefix}.*"):
            await remove_file_async(leftover)
        raise

    raw_path = _find_downloaded_audio(base_prefix)
    err_txt = (err or b"").decode("utf-8", errors="ignore")
    rc = proc.returncode if proc and proc.returncode is not None else -1
    if raw_path and os.path.exists(raw_path):
        return raw_path, err_txt, rc
    for leftover in glob.glob(f"{base_prefix}.*"):
        await remove_file_async(leftover)
    return None, err_txt, rc


async def _download_track_unlocked(track: dict[str, Any], target_dir: str | None = None) -> tuple[str, dict[str, Any]]:
    """Core track download (caller MUST hold a `download_queue.slot()`)."""
    out_dir = target_dir or DOWNLOAD_DIR
    os.makedirs(out_dir, exist_ok=True)

    match_key = _track_match_cache_key(track)
    candidate_queue: list[str] = []
    searched_alternatives = False

    cached_vid = await cache_get(match_key) if match_key else None
    if isinstance(cached_vid, str) and len(cached_vid) == 11:
        candidate_queue.append(cached_vid)

    existing_vid = str(track.get("yt_video_id") or "").strip()
    if existing_vid and len(existing_vid) == 11 and existing_vid not in candidate_queue:
        candidate_queue.append(existing_vid)

    if not candidate_queue:
        searched_alternatives = True
        candidate_queue = await _find_youtube_match_candidates(
            track, max_candidates=_MAX_YT_CANDIDATE_ATTEMPTS
        )
        if not candidate_queue:
            raise SpotifyAudioMatchError("نسخه صوتی دقیق و مطمئنی برای این آهنگ پیدا نشد.")

    # Kick off cover download concurrently with audio download
    art_task = asyncio.create_task(async_download_spotify_artwork(track.get("artwork_url")))

    tried: set[str] = set()
    raw_path: str | None = None
    winning_vid: str | None = None
    last_err_txt = ""
    attempts = 0

    try:
        while attempts < _MAX_YT_CANDIDATE_ATTEMPTS:
            # Refill queue from YouTube search if initial cached/pre-selected ID failed
            while candidate_queue and candidate_queue[0] in tried:
                candidate_queue.pop(0)
            if not candidate_queue:
                if searched_alternatives or not str(track.get("title") or "").strip():
                    break
                searched_alternatives = True
                try:
                    alts = await _find_youtube_match_candidates(
                        track,
                        exclude_ids=tried,
                        max_candidates=_MAX_YT_CANDIDATE_ATTEMPTS,
                    )
                except SpotifyError:
                    alts = []
                candidate_queue.extend(v for v in alts if v not in tried)
                if not candidate_queue:
                    break

            yt_vid = candidate_queue.pop(0)
            tried.add(yt_vid)
            attempts += 1

            base_prefix = os.path.join(out_dir, f"sp_{uuid.uuid4().hex[:12]}")
            out_template = f"{base_prefix}.%(ext)s"

            raw_path, err_txt, rc = await _run_single_ytdlp_audio(
                yt_vid, base_prefix, out_template, use_embed_client=False
            )
            if not raw_path and "larger than max-filesize" in err_txt.lower():
                raise SpotifyTooLargeError("حجم فایل صوتی بیشتر از حد مجاز سرور است.")

            # If default client failed for a non-availability reason (e.g. client/403), retry with embed client
            if not raw_path and not _is_yt_video_unavailable(err_txt):
                raw_path, err_txt2, rc2 = await _run_single_ytdlp_audio(
                    yt_vid, base_prefix, out_template, use_embed_client=True
                )
                if err_txt2.strip():
                    err_txt = err_txt2
                    rc = rc2
                if not raw_path and "larger than max-filesize" in err_txt.lower():
                    raise SpotifyTooLargeError("حجم فایل صوتی بیشتر از حد مجاز سرور است.")

            if raw_path and os.path.exists(raw_path):
                winning_vid = yt_vid
                break

            last_err_txt = err_txt
            if err_txt.strip():
                logger.warning(
                    "Spotify yt-dlp failed for %s (attempt %d/%d, rc=%s): %s",
                    yt_vid,
                    attempts,
                    _MAX_YT_CANDIDATE_ATTEMPTS,
                    rc,
                    err_txt.strip()[-500:],
                )
    except BaseException:
        art_task.cancel()
        try:
            await art_task
        except BaseException:
            pass
        raise

    if not raw_path or not winning_vid or not os.path.exists(raw_path):
        art_task.cancel()
        try:
            await art_task
        except BaseException:
            pass
        if "larger than max-filesize" in last_err_txt.lower():
            raise SpotifyTooLargeError("حجم فایل صوتی بیشتر از حد مجاز سرور است.")
        raise SpotifyAudioMatchError("دانلود فایل صوتی این آهنگ ناموفق بود.")

    fsize = await asyncio.to_thread(os.path.getsize, raw_path)
    if fsize > SPOTIFY_MAX_BYTES:
        art_task.cancel()
        try:
            await art_task
        except BaseException:
            pass
        await remove_file_async(raw_path)
        raise SpotifyTooLargeError("حجم فایل صوتی بیشتر از حد مجاز سرور است.")

    # Cache the verified playable YouTube match only after download succeeds
    if match_key:
        await cache_set(match_key, winning_vid, ttl_sec=SPOTIFY_MATCH_CACHE_TTL)

    try:
        artwork_bytes = await art_task
    except Exception:
        artwork_bytes = None

    final_path = await _embed_id3_and_cover(raw_path, track, artwork_bytes)
    enriched = {**track, "yt_video_id": winning_vid}
    return final_path, enriched


async def async_download_spotify_track(
    track: dict[str, Any],
    on_queued: Callable[[int, int], Awaitable[Any]] | None = None,
    on_started: Callable[[], Awaitable[Any]] | None = None,
) -> tuple[str, dict[str, Any]]:
    """
    Download a single Spotify track through the bounded global FIFO queue.
    Raises `SpotifyQueueFullError` if the queue is saturated.
    """
    async with download_queue.slot(on_queued=on_queued, on_started=on_started):
        return await _download_track_unlocked(track)


async def async_download_spotify_set_zip(
    collection: dict[str, Any],
    max_part_bytes: int | None = None,
    progress_cb: Callable[[int, int, int], Awaitable[Any]] | None = None,
) -> tuple[list[str], int, int, str, str, str]:
    """
    Download up to `SPOTIFY_ZIP_MAX_TRACKS` tracks from a playlist/album into ZIP archive(s).
    Shares the global `download_queue` (max 2 parallel per ZIP so big playlists never starve other users).
    Returns `(zip_paths, downloaded_count, failed_count, temp_dir, archive_basename, split_method)`.
    """
    tracks = list(collection.get("tracks") or [])[:SPOTIFY_ZIP_MAX_TRACKS]
    if not tracks:
        raise SpotifyNotFoundError("هیچ آهنگ قابل دانلودی در این پلی‌لیست/آلبوم پیدا نشد.")

    title = make_safe_filename(str(collection.get("title") or "spotify_playlist"), max_len=60)
    temp_dir = tempfile.mkdtemp(prefix="sp_zip_", dir=DOWNLOAD_DIR)
    tracks_dir = os.path.join(temp_dir, "tracks")
    os.makedirs(tracks_dir, exist_ok=True)

    downloaded_files: list[tuple[str, str]] = []
    downloaded = 0
    failed = 0
    total_bytes = 0
    lock = asyncio.Lock()
    local_sem = asyncio.Semaphore(min(2, SPOTIFY_DOWNLOAD_MAX_CONCURRENT))

    async def _fetch_one(idx: int, tr: dict[str, Any]) -> None:
        nonlocal downloaded, failed, total_bytes
        async with local_sem:
            if total_bytes >= SPOTIFY_ZIP_MAX_TOTAL_BYTES:
                async with lock:
                    failed += 1
                return
            try:
                async with download_queue.slot():
                    fp, enriched = await _download_track_unlocked(tr, target_dir=tracks_dir)
                fsize = await asyncio.to_thread(os.path.getsize, fp)
                async with lock:
                    if total_bytes + fsize > SPOTIFY_ZIP_MAX_TOTAL_BYTES:
                        await remove_file_async(fp)
                        failed += 1
                    else:
                        ext = os.path.splitext(fp)[1] or ".mp3"
                        arcname = f"{idx:02d} - {make_safe_filename(str(enriched.get('title') or 'track'), str(enriched.get('artist') or ''), max_len=70)}{ext}"
                        downloaded_files.append((fp, arcname))
                        total_bytes += fsize
                        downloaded += 1
            except Exception as exc:
                logger.warning("ZIP track %d failed (%s): %s", idx, tr.get("title"), exc)
                async with lock:
                    failed += 1
            if progress_cb is not None:
                try:
                    await progress_cb(downloaded, failed, len(tracks))
                except Exception:
                    pass

    try:
        async with _get_zip_sem():
            await asyncio.gather(*(_fetch_one(i, tr) for i, tr in enumerate(tracks, start=1)))

            if not downloaded_files:
                raise SpotifyAudioMatchError("هیچ‌یک از آهنگ‌های این پلی‌لیست قابل دانلود نبود.")

            def _pack_zip() -> tuple[list[str], str, str]:
                zip_base = os.path.join(temp_dir, f"{title}.zip")
                with zipfile.ZipFile(zip_base, "w", compression=zipfile.ZIP_STORED) as zf:
                    for fp, arcname in sorted(downloaded_files, key=lambda x: x[1]):
                        if os.path.exists(fp):
                            zf.write(fp, arcname=arcname)
                if max_part_bytes and os.path.getsize(zip_base) > max_part_bytes:
                    parts, archive_basename, split_method = build_zip_and_split(
                        input_path=zip_base,
                        out_dir=temp_dir,
                        zip_basename=title,
                        max_part_bytes=max_part_bytes,
                    )
                    if split_method != "single" and os.path.exists(zip_base):
                        os.remove(zip_base)
                    return parts, archive_basename, split_method
                return [zip_base], title, "single"

            zip_paths, archive_basename, split_method = await asyncio.to_thread(_pack_zip)
            return zip_paths, downloaded, failed, temp_dir, archive_basename, split_method
    except BaseException:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise
