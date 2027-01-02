# services/youtube.py

import os
import glob
import uuid
import math
import asyncio
import logging
import subprocess
import shutil
import sys
import threading
import time
from collections import deque
from functools import lru_cache
from dotenv import load_dotenv
import random
import json
import re

load_dotenv()
logger = logging.getLogger(__name__)

DOWNLOAD_DIR = "downloads"
COOKIE_FILE = os.getenv("YTDLP_COOKIE_FILE", "cookies.txt")
COOKIE_FILES_ENV = os.getenv("YTDLP_COOKIE_FILES", "")
COOKIE_DIR_ENV = os.getenv("YTDLP_COOKIE_DIR", "")
YTDLP_COOKIE_COOLDOWN_SEC = max(
    60, int(os.getenv("YTDLP_COOKIE_COOLDOWN_SEC", "3600"))
)
YTDLP_CONCURRENT_FRAGMENTS = max(
    1, min(16, int(os.getenv("YTDLP_CONCURRENT_FRAGMENTS", "4")))
)
YTDLP_PLAYER_CLIENT = os.getenv("YTDLP_PLAYER_CLIENT", "web_embedded").strip() or "web_embedded"

os.makedirs(DOWNLOAD_DIR, exist_ok=True)

MAX_DOWNLOAD_SIZE = 1 * 1024 * 1024 * 1024
MAX_TELEGRAM_DOWNLOAD_SIZE = 1 * 1024 * 1024 * 1024
SPLIT_SIZE_LIMIT = 50 * 1024 * 1024

IPV6_PREFIX = os.getenv("IPV6_PREFIX")
ENABLE_IPV6_ROTATION = os.getenv("ENABLE_IPV6_ROTATION", "false").lower() in ("true", "1", "yes")
# Optional IPv6: set USE_IPV6=true to force IPv6 (default: IPv4)
USE_IPV6 = os.getenv("USE_IPV6", "false").lower() in ("true", "1", "yes")
IP_FORCE_FLAG = "--force-ipv6" if USE_IPV6 else "--force-ipv4"


def get_random_ipv6():
    """تولید یک آی‌پی تصادفی از ساب‌نت /64 در صورت فعال بودن"""
    if not IPV6_PREFIX:
        return None
    clean_prefix = IPV6_PREFIX.split("/")[0].rstrip(":")
    hextets = [f"{random.randint(0, 65535):x}" for _ in range(4)]
    suffix = ":".join(hextets)
    return f"{clean_prefix}:{suffix}"


def get_video_duration(file_path):
    try:
        cmd = [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            file_path,
        ]
        output = subprocess.check_output(cmd, text=True, timeout=20)
        return float(output.strip())
    except Exception as e:
        print(f"Error getting duration: {e}")
        return 0


_cookie_cache_checked_at: float = 0.0
_cookie_cache_exists: bool = False
_cookie_warned_missing: bool = False
_cookie_pool_lock = threading.Lock()
_cookie_pool_files: list[str] = []
_cookie_rr_index: int = 0
_cookie_cooldown_until: dict[str, float] = {}

_RATE_LIMIT_ERROR_MARKERS = (
    "rate-limited",
    "rate limit",
    "try again later",
    "confirm you’re not a bot",
    "confirm you're not a bot",
    "too many requests",
    "http error 429",
)


def _discover_configured_cookie_candidates() -> list[str]:
    """Collect candidate cookie file paths from YTDLP_COOKIE_FILES, YTDLP_COOKIE_DIR, or YTDLP_COOKIE_FILE."""
    candidates: list[str] = []
    seen: set[str] = set()

    raw_list = (os.getenv("YTDLP_COOKIE_FILES") or COOKIE_FILES_ENV or "").strip()
    if raw_list:
        for item in raw_list.split(","):
            p = item.strip()
            if p and p not in seen:
                seen.add(p)
                candidates.append(p)

    cookie_dir = (os.getenv("YTDLP_COOKIE_DIR") or COOKIE_DIR_ENV or "").strip()
    if cookie_dir and os.path.isdir(cookie_dir):
        try:
            for fname in sorted(os.listdir(cookie_dir)):
                if fname.lower().endswith(".txt"):
                    p = os.path.join(cookie_dir, fname)
                    if p not in seen:
                        seen.add(p)
                        candidates.append(p)
        except OSError:
            pass

    if not candidates and COOKIE_FILE:
        candidates.append(COOKIE_FILE)

    return candidates


def _refresh_cookie_pool_locked(now: float) -> list[str]:
    global _cookie_cache_checked_at, _cookie_cache_exists, _cookie_warned_missing, _cookie_pool_files
    if now - _cookie_cache_checked_at > 60.0:
        candidates = _discover_configured_cookie_candidates()
        existing = [p for p in candidates if os.path.exists(p)]
        _cookie_pool_files = existing
        _cookie_cache_exists = bool(existing)
        _cookie_cache_checked_at = now
        if not existing and candidates and not _cookie_warned_missing:
            print(f"Cookie file not found: {candidates[0]}")
            _cookie_warned_missing = True
    return _cookie_pool_files


def _select_next_cookie(exclude: set[str] | None = None) -> str | None:
    """Pick the next healthy (non-rate-limited) cookie file in round-robin order."""
    global _cookie_rr_index
    now = time.monotonic()
    excl = exclude or set()
    with _cookie_pool_lock:
        files = _refresh_cookie_pool_locked(now)
        if not files:
            return None

        # Filter out excluded paths
        pool = [p for p in files if p not in excl]
        if not pool:
            return None

        n = len(pool)
        # First pass: pick next cookie whose cooldown has expired
        for offset in range(n):
            idx = (_cookie_rr_index + offset) % n
            candidate = pool[idx]
            if now >= _cookie_cooldown_until.get(candidate, 0.0):
                _cookie_rr_index = (idx + 1) % n
                return candidate

        # All cookies in cooldown: pick the one expiring soonest
        soonest = min(pool, key=lambda p: _cookie_cooldown_until.get(p, 0.0))
        return soonest


def mark_cookie_rate_limited(cookie_path: str | None, cooldown_sec: float | None = None) -> None:
    """Put a rate-limited YouTube cookie file on cooldown so other cookies take over."""
    if not cookie_path:
        return
    cd = YTDLP_COOKIE_COOLDOWN_SEC if cooldown_sec is None else max(10.0, float(cooldown_sec))
    until = time.monotonic() + cd
    with _cookie_pool_lock:
        _cookie_cooldown_until[cookie_path] = until
        now = time.monotonic()
        healthy = sum(1 for p in _cookie_pool_files if now >= _cookie_cooldown_until.get(p, 0.0))
        total = len(_cookie_pool_files)
    logger.warning(
        "[yt-cookies] Cookie '%s' rate-limited; cooldown %.0fs (healthy=%d/%d)",
        os.path.basename(cookie_path),
        cd,
        healthy,
        total,
    )


def _is_youtube_rate_limit_output(output: str) -> bool:
    low = (output or "").lower()
    return any(marker in low for marker in _RATE_LIMIT_ERROR_MARKERS)


def _extract_cookie_from_cmd(cmd: list[str]) -> str | None:
    try:
        idx = cmd.index("--cookies")
        if idx + 1 < len(cmd):
            return cmd[idx + 1]
    except ValueError:
        pass
    return None


def _cookie_args(cookie_path: str | None = None, *, exclude: set[str] | None = None) -> list[str]:
    chosen = cookie_path if cookie_path is not None else _select_next_cookie(exclude=exclude)
    if chosen:
        return ["--cookies", chosen]
    return []


@lru_cache(maxsize=1)
def _cached_ytdlp_executable() -> tuple[str, ...]:
    which = shutil.which("yt-dlp")
    if which:
        return (which,)
    venv_dir = os.path.dirname(sys.executable)
    for name in ("yt-dlp.exe", "yt-dlp"):
        candidate = os.path.join(venv_dir, name)
        if os.path.exists(candidate):
            return (candidate,)
    return (sys.executable, "-m", "yt_dlp")


def get_ytdlp_executable() -> list[str]:
    return list(_cached_ytdlp_executable())


def get_base_search_cmd() -> list[str]:
    cmd = list(get_ytdlp_executable())
    cmd.extend(
        [
            IP_FORCE_FLAG,
            "--socket-timeout",
            "15",
        ]
    )

    if USE_IPV6 and ENABLE_IPV6_ROTATION and IPV6_PREFIX:
        random_ip = get_random_ipv6()
        if random_ip:
            cmd.extend(["--source-address", random_ip])

    cmd.extend(_cookie_args())
    return cmd


def _base_ytdlp_cmd(cookie_path: str | None = None, *, exclude_cookies: set[str] | None = None):
    cmd = list(get_ytdlp_executable())
    cmd.extend(
        [
            IP_FORCE_FLAG,
        ]
    )

    # Only use --source-address if IPv6 is enabled and rotation is explicitly enabled
    if USE_IPV6 and ENABLE_IPV6_ROTATION and IPV6_PREFIX:
        random_ip = get_random_ipv6()
        if random_ip:
            logger.debug("Using Random IPv6: %s", random_ip)
            cmd.extend(["--source-address", random_ip])

    cmd.extend(
        [
            "--socket-timeout",
            "20",
            "--js-runtimes",
            "node",
            "--remote-components",
            "ejs:github",
            "--extractor-args",
            f"youtube:player_client={YTDLP_PLAYER_CLIENT}",
            "--no-playlist",
        ]
    )

    cmd.extend(_cookie_args(cookie_path=cookie_path, exclude=exclude_cookies))

    return cmd


def generate_progress_bar(percent: float, length: int = 10) -> str:
    filled = int((percent / 100) * length)
    bar = "█" * filled + "░" * (length - filled)
    return f"[{bar}] {percent:.1f}%"


_YT_ID_RE = re.compile(
    r"(?:v=|youtu\.be/|youtube\.com/(?:shorts|live|embed)/|^)([0-9A-Za-z_-]{11})(?:[?&/#]|$)"
)


def extract_yt_id_fast(url: str) -> str | None:
    """Extract 11-character YouTube video ID from common URLs without spawning yt-dlp."""
    if not url:
        return None
    m = _YT_ID_RE.search(url.strip())
    return m.group(1) if m else None


def _format_bytes_estimate(fmt: dict, duration: float | int | None) -> int | None:
    size = fmt.get("filesize") or fmt.get("filesize_approx")
    if isinstance(size, (int, float)) and size > 0:
        return int(size)
    tbr = fmt.get("tbr") or fmt.get("abr") or fmt.get("vbr")
    if isinstance(tbr, (int, float)) and tbr > 0 and isinstance(duration, (int, float)) and duration > 0:
        return int((tbr * 1000.0 / 8.0) * float(duration))
    return None


def _estimate_format_sizes_from_formats(formats: list, duration: float | int | None) -> dict[str, int]:
    """Estimate total bytes per common quality selector from yt-dlp --dump-json formats."""
    if not isinstance(formats, list) or not formats:
        return {}

    audio_only = [
        f for f in formats
        if isinstance(f, dict)
        and f.get("acodec") not in (None, "none")
        and f.get("vcodec") in (None, "none")
    ]
    best_audio_size: int | None = None
    best_audio_score = (-1, -1.0)
    for af in audio_only:
        sz = _format_bytes_estimate(af, duration)
        if not sz:
            continue
        is_m4a = 1 if af.get("ext") == "m4a" else 0
        abr = float(af.get("abr") or af.get("tbr") or 0)
        score = (is_m4a, abr)
        if score > best_audio_score:
            best_audio_score = score
            best_audio_size = sz

    sizes: dict[str, int] = {}
    if best_audio_size:
        sizes["bestaudio"] = best_audio_size

    for q_str in ("144", "240", "360", "480", "720", "1080"):
        max_h = int(q_str)
        best_video_only: int | None = None
        best_vo_score = (-1, -1, -1.0)
        best_muxed: int | None = None
        best_mx_score = (-1, -1.0)

        for vf in formats:
            if not isinstance(vf, dict):
                continue
            h = vf.get("height")
            if not isinstance(h, (int, float)) or h <= 0 or h > max_h:
                continue
            vcodec = vf.get("vcodec")
            acodec = vf.get("acodec")
            if vcodec in (None, "none"):
                continue
            sz = _format_bytes_estimate(vf, duration)
            if not sz:
                continue
            if acodec in (None, "none"):
                is_mp4 = 1 if vf.get("ext") == "mp4" else 0
                score = (int(h), is_mp4, float(vf.get("tbr") or 0))
                if score > best_vo_score:
                    best_vo_score = score
                    best_video_only = sz
            else:
                score = (int(h), float(vf.get("tbr") or 0))
                if score > best_mx_score:
                    best_mx_score = score
                    best_muxed = sz

        if best_video_only and best_audio_size:
            sizes[q_str] = best_video_only + best_audio_size
        elif best_muxed:
            sizes[q_str] = best_muxed

    return sizes


def _extract_info_dict(data: dict) -> dict:
    return {
        "title": data.get("title", "بدون عنوان"),
        "thumbnail": data.get("thumbnail"),
        "duration": data.get("duration", 0),
        "uploader": data.get("uploader") or data.get("channel") or "ناشناس",
        "channel": data.get("channel"),
        "channel_id": data.get("channel_id"),
        "uploader_id": data.get("channel_id") or data.get("uploader_id"),
        "channel_url": data.get("channel_url") or data.get("uploader_url"),
        "uploader_url": data.get("uploader_url"),
        "upload_date": data.get("upload_date"),
        "timestamp": data.get("timestamp") or data.get("release_timestamp"),
    }


def _parse_video_info_json(raw_stdout: str) -> dict | None:
    data = json.loads(raw_stdout)
    return _extract_info_dict(data)


def _parse_video_info_and_sizes_json(raw_stdout: str) -> tuple[dict | None, dict[str, int]]:
    data = json.loads(raw_stdout)
    info = _extract_info_dict(data)
    sizes = _estimate_format_sizes_from_formats(
        data.get("formats") or [],
        data.get("duration"),
    )
    return info, sizes


def _normalize_format_selector(format_selector) -> str:
    if isinstance(format_selector, str) and format_selector.isdigit():
        quality = format_selector
        if quality == "720":
            return "136+140/bestvideo[height<=720]+bestaudio/best[height<=720]"
        if quality == "480":
            return "135+140/bestvideo[height<=480]+bestaudio/best[height<=480]"
        if quality == "360":
            return "134+140/bestvideo[height<=360]+bestaudio/best[height<=360]"
        if quality == "240":
            return (
                "133+140/"
                "bestvideo[height<=240]+bestaudio/best[height<=240]/"
                "bestvideo[width<=240]+bestaudio/best[width<=240]/"
                "worstvideo+bestaudio/worst"
            )
        if quality == "144":
            return (
                "160+140/"
                "bestvideo[height<=144]+bestaudio/best[height<=144]/"
                "bestvideo[width<=144]+bestaudio/best[width<=144]/"
                "worstvideo+bestaudio/worst"
            )
        return (
            f"bv*[height<={quality}][ext=mp4]+ba[ext=m4a]/"
            f"bv*[height<={quality}]+ba/"
            f"b[height<={quality}]"
        )
    return str(format_selector)


def _parse_filesize_stdout(stdout_text: str) -> int | None:
    lines = [x.strip() for x in stdout_text.splitlines() if x.strip()]
    if not lines:
        return None
    size_text = lines[-1].strip()
    if size_text.upper() in {"NA", "N/A", "NONE"}:
        return None
    match = re.search(r"(\d+(?:\.\d+)?)", size_text)
    if not match:
        return None
    size = int(float(match.group(1)))
    logger.debug("Estimated size: %.2f MB", size / (1024 * 1024))
    return size


async def _run_async_subprocess(
    cmd: list[str],
    timeout_sec: float = 60.0,
) -> tuple[int, str, str]:
    """Run a subprocess asynchronously without occupying ThreadPoolExecutor slots."""
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(
            proc.communicate(),
            timeout=timeout_sec,
        )
        return (
            proc.returncode if proc.returncode is not None else -1,
            stdout_b.decode("utf-8", errors="replace") if stdout_b else "",
            stderr_b.decode("utf-8", errors="replace") if stderr_b else "",
        )
    except (asyncio.TimeoutError, asyncio.CancelledError):
        try:
            proc.kill()
            await proc.wait()
        except Exception:
            pass
        raise


_inflight_info: dict[str, asyncio.Task] = {}
_inflight_size: dict[str, asyncio.Task] = {}
_inflight_search: dict[str, asyncio.Task] = {}
_YTDLP_INFO_SEMAPHORE = asyncio.Semaphore(max(2, int(os.getenv("YTDLP_INFO_CONCURRENT", "6"))))
_YTDLP_DOWNLOAD_SEMAPHORE = asyncio.Semaphore(max(2, int(os.getenv("YTDLP_DOWNLOAD_CONCURRENT", "6"))))
_FFMPEG_SPLIT_SEMAPHORE = asyncio.Semaphore(max(1, int(os.getenv("FFMPEG_SPLIT_CONCURRENT", "2"))))


async def async_get_video_duration(file_path: str) -> float:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        file_path,
    ]
    try:
        rc, out, _ = await _run_async_subprocess(cmd, timeout_sec=20.0)
        if rc == 0 and out.strip():
            return float(out.strip())
    except Exception as e:
        print(f"Error getting duration: {e}")
    return 0


def _filesize_cache_key(vid: str, format_selector: str) -> str:
    import hashlib

    sel_hash = hashlib.md5(str(format_selector).encode("utf-8")).hexdigest()[:12]
    return f"yt_size:{vid}:{sel_hash}"


async def _async_get_video_info_with_sizes(url: str) -> tuple[dict | None, dict[str, int]]:
    cmd = _base_ytdlp_cmd()
    cmd.extend(["--dump-json", "--skip-download", url])
    try:
        async with _YTDLP_INFO_SEMAPHORE:
            rc, out, _ = await _run_async_subprocess(cmd, timeout_sec=60.0)
        if rc == 0 and out.strip():
            return _parse_video_info_and_sizes_json(out)
    except Exception as e:
        logger.warning("Error getting video info: %s", e)
    return None, {}


async def async_get_video_info(url: str) -> dict | None:
    info, _ = await _async_get_video_info_with_sizes(url)
    return info


async def async_get_video_filesize(
    url: str,
    format_selector="best[height<=480][ext=mp4]/best[height<=480]/best",
) -> int | None:
    selector = _normalize_format_selector(format_selector)
    cmd = _base_ytdlp_cmd()
    cmd.extend(["-f", selector, "--print", "%(filesize,filesize_approx)s", "--skip-download", url])
    try:
        async with _YTDLP_INFO_SEMAPHORE:
            rc, out, err = await _run_async_subprocess(cmd, timeout_sec=60.0)
        if rc != 0:
            logger.warning("Failed getting filesize: %s", err[:250])
            return None
        return _parse_filesize_stdout(out)
    except Exception as e:
        logger.warning("Error getting filesize: %s", e)
        return None


async def get_video_info_cached(url: str) -> dict | None:
    """Fetch YouTube video info with 6-hour Redis/memory caching and shielded singleflight dedup."""
    from services.cache_service import cache_get, cache_set, cache_set_many

    vid = extract_yt_id_fast(url)
    cache_key = f"yt_info:{vid}" if vid else None
    if cache_key:
        cached = await cache_get(cache_key)
        if isinstance(cached, dict) and cached.get("title"):
            return cached

    async def _fetch():
        format_sizes: dict[str, int] = {}
        if get_video_info is not _ORIG_GET_VIDEO_INFO:
            info = await asyncio.to_thread(get_video_info, url)
        elif async_get_video_info is not _ORIG_ASYNC_GET_VIDEO_INFO:
            info = await async_get_video_info(url)
        else:
            info, format_sizes = await _async_get_video_info_with_sizes(url)

        if info and cache_key:
            await cache_set(cache_key, info, ttl_sec=21600)
            if vid and format_sizes:
                size_items = {
                    _filesize_cache_key(vid, sel): int(sz)
                    for sel, sz in format_sizes.items()
                    if sz > 0
                }
                if size_items:
                    await cache_set_many(size_items, ttl_sec=3600)
        return info

    if not cache_key:
        return await _fetch()

    existing = _inflight_info.get(cache_key)
    if existing is not None and not existing.done():
        return await asyncio.shield(existing)

    task = asyncio.create_task(_fetch())
    _inflight_info[cache_key] = task

    def _cleanup(done_task: asyncio.Task) -> None:
        if _inflight_info.get(cache_key) is done_task:
            _inflight_info.pop(cache_key, None)
        if not done_task.cancelled():
            try:
                done_task.exception()
            except Exception:
                pass

    task.add_done_callback(_cleanup)
    return await asyncio.shield(task)


async def get_video_filesize_cached(
    url: str,
    format_selector: str = "best[height<=480][ext=mp4]/best[height<=480]/best",
) -> int | None:
    """Fetch estimated filesize with 1-hour Redis/memory caching and shielded singleflight dedup."""
    from services.cache_service import cache_get, cache_set

    vid = extract_yt_id_fast(url)
    cache_key = _filesize_cache_key(vid, format_selector) if vid else None
    if cache_key:
        cached = await cache_get(cache_key)
        if isinstance(cached, int) and cached > 0:
            return cached

    async def _fetch():
        if get_video_filesize is not _ORIG_GET_VIDEO_FILESIZE:
            size = await asyncio.to_thread(get_video_filesize, url, format_selector)
        else:
            size = await async_get_video_filesize(url, format_selector)
        if size and cache_key:
            await cache_set(cache_key, int(size), ttl_sec=3600)
        return size

    if not cache_key:
        return await _fetch()

    existing = _inflight_size.get(cache_key)
    if existing is not None and not existing.done():
        return await asyncio.shield(existing)

    task = asyncio.create_task(_fetch())
    _inflight_size[cache_key] = task

    def _cleanup(done_task: asyncio.Task) -> None:
        if _inflight_size.get(cache_key) is done_task:
            _inflight_size.pop(cache_key, None)
        if not done_task.cancelled():
            try:
                done_task.exception()
            except Exception:
                pass

    task.add_done_callback(_cleanup)
    return await asyncio.shield(task)


def get_video_info(url: str):
    cmd = _base_ytdlp_cmd()
    cmd.extend(["--dump-json", "--skip-download", url])

    try:
        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=60,
        )

        if result.returncode == 0:
            data = json.loads(result.stdout)

            return {
                "title": data.get("title", "بدون عنوان"),
                "thumbnail": data.get("thumbnail"),
                "duration": data.get("duration", 0),
                "uploader": data.get("uploader") or data.get("channel") or "ناشناس",
                "channel": data.get("channel"),
                "channel_id": data.get("channel_id"),
                "uploader_id": data.get("channel_id") or data.get("uploader_id"),
                "channel_url": data.get("channel_url") or data.get("uploader_url"),
                "uploader_url": data.get("uploader_url"),
                "upload_date": data.get("upload_date"),
                "timestamp": data.get("timestamp") or data.get("release_timestamp"),
            }

    except Exception as e:
        print(f"Error getting video info: {e}")

    return None


def uploaded_at_from_video_info(info: dict | None) -> str | None:
    """Sortable publish time from yt-dlp (YouTube channel upload, not bot cache)."""
    if not info:
        return None
    ts = info.get("timestamp") or info.get("release_timestamp")
    if ts is not None:
        try:
            from datetime import datetime, timezone

            return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime(
                "%Y%m%d%H%M%S"
            )
        except (ValueError, OSError, TypeError):
            pass
    upload_date = info.get("upload_date")
    if upload_date:
        s = str(upload_date).strip()
        if len(s) >= 8 and s[:8].isdigit():
            return s[:8]
    return None


def get_video_filesize(
    url: str,
    format_selector="best[height<=480][ext=mp4]/best[height<=480]/best",
):
    """
    گرفتن حجم فایل قبل دانلود
    """

    format_selector = _normalize_format_selector(format_selector)

    cmd = _base_ytdlp_cmd()

    cmd.extend(
        [
            "-f",
            format_selector,
            "--print",
            "%(filesize,filesize_approx)s",
            "--skip-download",
            url,
        ]
    )

    try:
        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=60,
        )

        if result.returncode != 0:
            print("❌ Failed getting filesize")
            print(result.stderr)
            return None

        lines = [x.strip() for x in result.stdout.splitlines() if x.strip()]

        if not lines:
            return None

        size_text = lines[-1].strip()
        if size_text.upper() in {"NA", "N/A", "NONE"}:
            return None

        match = re.search(r"(\d+(?:\.\d+)?)", size_text)
        if not match:
            return None

        size = int(float(match.group(1)))

        logger.debug("Estimated size: %.2f MB", size / (1024 * 1024))

        return size

    except Exception as e:
        print(f"❌ Error getting filesize: {e}")
        return None


YTDLP_DOWNLOAD_TIMEOUT_SEC = max(
    60, int(os.getenv("YTDLP_DOWNLOAD_TIMEOUT_SEC", "900"))
)


async def _run_async_subprocess_and_capture(
    cmd: list[str],
    progress_dict=None,
    timeout_sec: int = YTDLP_DOWNLOAD_TIMEOUT_SEC,
) -> tuple[bool, str]:
    """Run yt-dlp asynchronously with live progress parsing and zero ThreadPool usage."""
    logger.debug("Running yt-dlp command: %s", " ".join(cmd))

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    output_lines: deque[str] = deque(maxlen=200)

    async def _pump_and_wait() -> int:
        if proc.stdout is not None:
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip()
                output_lines.append(line)
                if progress_dict is not None:
                    if "[download]" in line and "%" in line:
                        match = re.search(r"(\d+\.\d+)%", line)
                        if match:
                            percent = float(match.group(1))
                            bar = generate_progress_bar(percent)
                            clean_line = line.split("]", 1)[-1].strip()
                            progress_dict["text"] = (
                                f"📥 در حال دانلود...\n{bar}\n{clean_line}"
                            )
                    elif "Destination:" in line:
                        progress_dict["text"] = "📥 شروع دانلود..."
                        logger.debug("%s", line)
                elif not line.startswith("[download]"):
                    logger.debug("%s", line)
        return await proc.wait()

    timed_out = False
    try:
        rc = await asyncio.wait_for(_pump_and_wait(), timeout=timeout_sec)
    except asyncio.TimeoutError:
        timed_out = True
        try:
            proc.kill()
            await proc.wait()
        except Exception:
            pass
        rc = -1
    except asyncio.CancelledError:
        try:
            proc.kill()
            await proc.wait()
        except Exception:
            pass
        raise

    full_output = "\n".join(output_lines)
    if timed_out:
        logger.warning("yt-dlp timed out after %ss", timeout_sec)
        return False, f"{full_output}\nTimed out after {timeout_sec}s".strip()
    if rc != 0:
        logger.warning("yt-dlp failed (rc=%s): %s", rc, full_output[-400:])
        if _is_youtube_rate_limit_output(full_output):
            mark_cookie_rate_limited(_extract_cookie_from_cmd(cmd))
        return False, full_output
    return True, full_output


def _run_subprocess_and_capture(
    cmd,
    progress_dict=None,
    timeout_sec: int = YTDLP_DOWNLOAD_TIMEOUT_SEC,
):
    logger.debug("Running command: %s", " ".join(cmd))

    process = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )

    timed_out = False

    def _on_timeout():
        nonlocal timed_out
        timed_out = True
        try:
            process.kill()
        except Exception:
            pass

    timer = threading.Timer(timeout_sec, _on_timeout)
    timer.daemon = True
    timer.start()

    output_lines: deque[str] = deque(maxlen=200)
    try:
        if process.stdout is not None:
            for line in process.stdout:
                line = line.rstrip()
                output_lines.append(line)

                if progress_dict is not None:
                    if "[download]" in line and "%" in line:
                        match = re.search(r"(\d+\.\d+)%", line)

                        if match:
                            percent = float(match.group(1))
                            bar = generate_progress_bar(percent)

                            clean_line = line.split("]", 1)[-1].strip()

                            progress_dict["text"] = (
                                f"📥 در حال دانلود...\n{bar}\n{clean_line}"
                            )

                    elif "Destination:" in line:
                        progress_dict["text"] = "📥 شروع دانلود..."
                        logger.debug("%s", line)
                elif not line.startswith("[download]"):
                    logger.debug("%s", line)

        process.wait()
    finally:
        timer.cancel()
        if process.stdout is not None:
            try:
                process.stdout.close()
            except Exception:
                pass
        if process.poll() is None:
            try:
                process.kill()
                process.wait(timeout=5)
            except Exception:
                pass

    full_output = "\n".join(output_lines)

    if timed_out:
        print(f"❌ yt-dlp timed out after {timeout_sec}s")
        return False, f"{full_output}\nTimed out after {timeout_sec}s".strip()

    if process.returncode != 0:
        print("❌ yt-dlp failed")
        print(full_output)
        return False, full_output

    return True, full_output


def _find_downloaded_file(video_id, req_id, preferred_ext=None):
    prefix = video_id or "*"
    if preferred_ext:
        pattern = os.path.join(DOWNLOAD_DIR, f"{prefix}_{req_id}.{preferred_ext}")
        files = glob.glob(pattern)

        if files:
            return files[0]

    pattern = os.path.join(DOWNLOAD_DIR, f"{prefix}_{req_id}.*")

    files = glob.glob(pattern)

    files = [
        f
        for f in files
        if not f.endswith(".part")
        and not f.endswith(".ytdl")
        and not f.endswith(".temp")
    ]

    if not files:
        return None

    files.sort(key=lambda x: os.path.getsize(x), reverse=True)

    return files[0]


def _get_video_id_by_ytdlp(url):
    cmd = _base_ytdlp_cmd()

    cmd.extend(
        [
            "--print",
            "%(id)s",
            "--skip-download",
            url,
        ]
    )

    try:
        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=60,
        )

        if result.returncode != 0:
            print("❌ Failed to get video id")
            print(result.stderr)
            return None

        lines = [x.strip() for x in result.stdout.splitlines() if x.strip()]

        if not lines:
            return None

        return lines[-1]

    except Exception as e:
        print(f"❌ Error getting video id: {e}")
        return None


async def split_video_if_needed(original_file_path):
    HARD_LIMIT = 45 * 1024 * 1024

    if await asyncio.to_thread(os.path.getsize, original_file_path) <= HARD_LIMIT:
        return [original_file_path]

    files_to_process = [original_file_path]
    final_valid_parts = []

    part_counter = 1

    base_name, ext = os.path.splitext(original_file_path)

    if ext.lower() == ".part":
        base_name, ext = os.path.splitext(base_name)

        if not ext:
            ext = ".mp4"

    while files_to_process:
        current_file = files_to_process.pop(0)

        file_size = await asyncio.to_thread(os.path.getsize, current_file)
        if file_size <= HARD_LIMIT:
            final_valid_parts.append(current_file)
            continue

        duration = await async_get_video_duration(current_file)

        if not duration or duration <= 0:
            final_valid_parts.append(current_file)
            continue

        num_chunks = math.ceil(file_size / HARD_LIMIT)

        if num_chunks == 1:
            num_chunks = 2

        segment_time = duration / num_chunks

        output_pattern = f"{base_name}_temp_{part_counter}_%03d{ext}"

        part_counter += 1

        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            current_file,
            "-c",
            "copy",
            "-f",
            "segment",
            "-segment_time",
            str(segment_time),
            "-reset_timestamps",
            "1",
            output_pattern,
        ]

        part_glob = f"{base_name}_temp_{part_counter - 1}_*{ext}"

        def _cleanup_glob(pattern: str) -> None:
            for p in glob.glob(pattern):
                if p != original_file_path:
                    try:
                        os.remove(p)
                    except OSError:
                        pass

        try:
            async with _FFMPEG_SPLIT_SEMAPHORE:
                process = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )

                try:
                    await asyncio.wait_for(process.communicate(), timeout=300)
                except asyncio.TimeoutError:
                    try:
                        process.kill()
                        await process.wait()
                    except Exception:
                        pass
                    await asyncio.to_thread(_cleanup_glob, part_glob)
                    raise RuntimeError("ffmpeg segment timed out")
                except asyncio.CancelledError:
                    try:
                        process.kill()
                        await process.wait()
                    except Exception:
                        pass
                    await asyncio.to_thread(_cleanup_glob, part_glob)
                    raise

            if process.returncode == 0:
                new_parts = await asyncio.to_thread(
                    lambda p=part_glob: sorted(glob.glob(p))
                )

                # Guard against infinite loop when keyframe spacing prevents splitting into smaller parts
                if not new_parts:
                    final_valid_parts.append(current_file)
                    continue
                if len(new_parts) == 1:
                    only_size = await asyncio.to_thread(os.path.getsize, new_parts[0])
                    if only_size >= file_size * 0.95:
                        if new_parts[0] != current_file and await asyncio.to_thread(os.path.exists, new_parts[0]):
                            await asyncio.to_thread(os.remove, new_parts[0])
                        final_valid_parts.append(current_file)
                        continue

                files_to_process = new_parts + files_to_process

                if current_file != original_file_path and await asyncio.to_thread(os.path.exists, current_file):
                    await asyncio.to_thread(os.remove, current_file)

            else:
                await asyncio.to_thread(_cleanup_glob, part_glob)
                final_valid_parts.append(current_file)

        except asyncio.CancelledError:
            await asyncio.to_thread(_cleanup_glob, f"{base_name}_temp_*{ext}")
            raise
        except Exception as e:
            print(f"Error in ffmpeg: {e}")
            await asyncio.to_thread(_cleanup_glob, part_glob)
            final_valid_parts.append(current_file)

    if original_file_path not in final_valid_parts and await asyncio.to_thread(
        os.path.exists, original_file_path
    ):
        await asyncio.to_thread(os.remove, original_file_path)

    return final_valid_parts


def download_youtube_video(
    url, quality="480", progress_dict=None, max_filesize=MAX_DOWNLOAD_SIZE
):
    req_id = uuid.uuid4().hex

    video_id = extract_yt_id_fast(url) or _get_video_id_by_ytdlp(url)

    if not video_id:
        print("❌ Could not detect video id")
        return None

    output_template = os.path.join(DOWNLOAD_DIR, f"%(id)s_{req_id}.%(ext)s")

    # 🎯 MAP QUALITY → EXACT GOOD COMBOS
    format_selector = _normalize_format_selector(str(quality))

    cmd = _base_ytdlp_cmd()

    cmd.extend(
        [
            "-f",
            format_selector,
            # 🔥 force proper merge like your working CLI
            "--merge-output-format",
            "mp4",
            # "--no-part",
            "--max-filesize",
            str(max_filesize),
            "-o",
            output_template,
            url,
        ]
    )

    ok, output = _run_subprocess_and_capture(cmd, progress_dict=progress_dict)

    if not ok:
        if "File is larger than max-filesize" in output or "max-filesize" in output:
            return "TOO_LARGE"
        return None

    final_file = _find_downloaded_file(video_id, req_id)

    if not final_file or not os.path.exists(final_file):
        print("❌ Download finished but file not found")
        return None

    actual_size = os.path.getsize(final_file)

    if actual_size > max_filesize:
        try:
            os.remove(final_file)
        except Exception:
            pass
        return "TOO_LARGE"

    return final_file


def download_youtube_audio(video_id_or_url: str, max_filesize=MAX_DOWNLOAD_SIZE):
    if video_id_or_url.startswith("http://") or video_id_or_url.startswith("https://"):
        url = video_id_or_url
    else:
        url = f"https://www.youtube.com/watch?v={video_id_or_url}"

    req_id = uuid.uuid4().hex

    video_id = extract_yt_id_fast(url) or _get_video_id_by_ytdlp(url)

    if not video_id:
        print("❌ Could not detect video id")
        return None

    output_template = os.path.join(DOWNLOAD_DIR, f"%(id)s_{req_id}.%(ext)s")

    cmd = _base_ytdlp_cmd()

    cmd.extend(
        [
            "-f",
            "bestaudio/best",
            "--extract-audio",
            "--audio-format",
            "mp3",
            "--audio-quality",
            "192K",
            "--embed-metadata",
            "--max-filesize",
            str(max_filesize),
            "-o",
            output_template,
            url,
        ]
    )

    ok, output = _run_subprocess_and_capture(cmd)

    if not ok:
        if "File is larger than max-filesize" in output or "max-filesize" in output:
            return "TOO_LARGE"

        return None

    final_file = _find_downloaded_file(video_id, req_id, preferred_ext="mp3")

    if not final_file or not os.path.exists(final_file):
        print("❌ Audio download finished but mp3 file not found")
        return None

    actual_size = os.path.getsize(final_file)

    if actual_size > max_filesize:
        try:
            os.remove(final_file)
        except Exception:
            pass

        return "TOO_LARGE"

    return final_file


async def async_download_youtube_video(
    url: str,
    quality: str = "480",
    progress_dict=None,
    max_filesize: int = MAX_DOWNLOAD_SIZE,
):
    """Native async YouTube video download without occupying ThreadPoolExecutor slots."""
    req_id = uuid.uuid4().hex
    video_id = extract_yt_id_fast(url)

    output_template = os.path.join(DOWNLOAD_DIR, f"%(id)s_{req_id}.%(ext)s")
    format_selector = _normalize_format_selector(str(quality))

    def _build_video_cmd(exclude_cookies: set[str] | None = None) -> list[str]:
        c = _base_ytdlp_cmd(exclude_cookies=exclude_cookies)
        c.extend(
            [
                "--newline",
                "--concurrent-fragments",
                str(YTDLP_CONCURRENT_FRAGMENTS),
                "-f",
                format_selector,
                "--merge-output-format",
                "mp4",
                "--max-filesize",
                str(max_filesize),
                "-o",
                output_template,
                url,
            ]
        )
        return c

    def _cleanup_req_files() -> None:
        for p in glob.glob(os.path.join(DOWNLOAD_DIR, f"*_{req_id}*")):
            try:
                os.remove(p)
            except OSError:
                pass

    tried_cookies: set[str] = set()
    ok = False
    output = ""
    try:
        async with _YTDLP_DOWNLOAD_SEMAPHORE:
            for attempt in range(2):
                cmd = _build_video_cmd(exclude_cookies=tried_cookies if attempt > 0 else None)
                used_cookie = _extract_cookie_from_cmd(cmd)
                ok, output = await _run_async_subprocess_and_capture(cmd, progress_dict=progress_dict)
                if ok:
                    break
                if used_cookie and _is_youtube_rate_limit_output(output):
                    tried_cookies.add(used_cookie)
                    await asyncio.to_thread(_cleanup_req_files)
                    # Only retry if another healthy cookie exists
                    if _select_next_cookie(exclude=tried_cookies) is not None:
                        logger.info("[yt-cookies] Retrying video download with next cookie...")
                        continue
                break
    except BaseException:
        await asyncio.to_thread(_cleanup_req_files)
        raise

    if not ok:
        await asyncio.to_thread(_cleanup_req_files)
        if "File is larger than max-filesize" in output or "max-filesize" in output:
            return "TOO_LARGE"
        return None

    final_file = await asyncio.to_thread(_find_downloaded_file, video_id, req_id)
    if not final_file or not await asyncio.to_thread(os.path.exists, final_file):
        logger.warning("YouTube video download finished but file not found (req_id=%s)", req_id)
        return None

    actual_size = await asyncio.to_thread(os.path.getsize, final_file)
    if actual_size > max_filesize:
        try:
            await asyncio.to_thread(os.remove, final_file)
        except Exception:
            pass
        return "TOO_LARGE"

    return final_file


async def async_download_youtube_audio(
    video_id_or_url: str,
    max_filesize: int = MAX_DOWNLOAD_SIZE,
):
    """Native async YouTube audio download without occupying ThreadPoolExecutor slots."""
    if video_id_or_url.startswith("http://") or video_id_or_url.startswith("https://"):
        url = video_id_or_url
    else:
        url = f"https://www.youtube.com/watch?v={video_id_or_url}"

    req_id = uuid.uuid4().hex
    video_id = extract_yt_id_fast(url)

    output_template = os.path.join(DOWNLOAD_DIR, f"%(id)s_{req_id}.%(ext)s")

    def _build_audio_cmd(exclude_cookies: set[str] | None = None) -> list[str]:
        c = _base_ytdlp_cmd(exclude_cookies=exclude_cookies)
        c.extend(
            [
                "--newline",
                "--concurrent-fragments",
                str(YTDLP_CONCURRENT_FRAGMENTS),
                "-f",
                "bestaudio/best",
                "--extract-audio",
                "--audio-format",
                "mp3",
                "--audio-quality",
                "192K",
                "--embed-metadata",
                "--max-filesize",
                str(max_filesize),
                "-o",
                output_template,
                url,
            ]
        )
        return c

    def _cleanup_audio_req_files() -> None:
        for p in glob.glob(os.path.join(DOWNLOAD_DIR, f"*_{req_id}*")):
            try:
                os.remove(p)
            except OSError:
                pass

    tried_cookies: set[str] = set()
    ok = False
    output = ""
    try:
        async with _YTDLP_DOWNLOAD_SEMAPHORE:
            for attempt in range(2):
                cmd = _build_audio_cmd(exclude_cookies=tried_cookies if attempt > 0 else None)
                used_cookie = _extract_cookie_from_cmd(cmd)
                ok, output = await _run_async_subprocess_and_capture(cmd)
                if ok:
                    break
                if used_cookie and _is_youtube_rate_limit_output(output):
                    tried_cookies.add(used_cookie)
                    await asyncio.to_thread(_cleanup_audio_req_files)
                    if _select_next_cookie(exclude=tried_cookies) is not None:
                        logger.info("[yt-cookies] Retrying audio download with next cookie...")
                        continue
                break
    except BaseException:
        await asyncio.to_thread(_cleanup_audio_req_files)
        raise

    if not ok:
        await asyncio.to_thread(_cleanup_audio_req_files)
        if "File is larger than max-filesize" in output or "max-filesize" in output:
            return "TOO_LARGE"
        return None

    final_file = await asyncio.to_thread(
        _find_downloaded_file, video_id, req_id, "mp3"
    )
    if not final_file or not await asyncio.to_thread(os.path.exists, final_file):
        logger.warning("Audio download finished but mp3 file not found (req_id=%s)", req_id)
        return None

    actual_size = await asyncio.to_thread(os.path.getsize, final_file)
    if actual_size > max_filesize:
        try:
            await asyncio.to_thread(os.remove, final_file)
        except Exception:
            pass
        return "TOO_LARGE"

    return final_file


def _parse_yt_search_stdout(stdout_text: str, max_results: int) -> list[dict]:
    results = []
    for line in stdout_text.splitlines():
        line = line.strip()
        if not line or "|||" not in line:
            continue
        title, video_id = line.split("|||", 1)
        if video_id:
            results.append(
                {
                    "title": title or "Unknown",
                    "url": f"https://www.youtube.com/watch?v={video_id}",
                }
            )
    return results[:max_results]


async def async_search_yt_videos_range(
    query: str,
    start: int = 1,
    end: int = 25,
) -> list[dict]:
    """
    Async paginated YouTube search / channel video listing for items [start..end] (1-indexed).
    Uses --flat-playlist + --playlist-start/--playlist-end with 15-min cache and singleflight dedup.
    """
    import hashlib
    from services.cache_service import cache_get, cache_set

    clean_q = (query or "").strip()
    if not clean_q:
        return []

    start_idx = max(1, int(start))
    end_idx = max(start_idx, int(end))
    expected_count = end_idx - start_idx + 1

    q_hash = hashlib.md5(
        f"{clean_q.lower()}:{start_idx}:{end_idx}".encode("utf-8")
    ).hexdigest()[:16]
    cache_key = f"yt_search_rng:{q_hash}"
    cached = await cache_get(cache_key)
    if isinstance(cached, list) and cached:
        return cached

    existing = _inflight_search.get(cache_key)
    if existing is not None and not existing.done():
        return await asyncio.shield(existing)

    async def _search() -> list[dict]:
        is_url = clean_q.startswith("http")
        search_query = clean_q if is_url else f"ytsearch{end_idx}:{clean_q}"
        cmd = get_base_search_cmd()
        cmd.extend(
            [
                "--flat-playlist",
                "--playlist-start",
                str(start_idx),
                "--playlist-end",
                str(end_idx),
                "--print",
                "%(title)s|||%(id)s",
                "--skip-download",
                search_query,
            ]
        )

        try:
            async with _YTDLP_INFO_SEMAPHORE:
                rc, out, err = await _run_async_subprocess(cmd, timeout_sec=45.0)
            if rc != 0:
                logger.warning("Error searching YT range [%d..%d]: %s", start_idx, end_idx, err[:250])
                return []
            results = _parse_yt_search_stdout(out, expected_count)
            if results:
                await cache_set(cache_key, results, ttl_sec=900)
            return results
        except Exception as e:
            logger.warning("Error searching YT range [%d..%d]: %s", start_idx, end_idx, e)
            return []

    task = asyncio.create_task(_search())
    _inflight_search[cache_key] = task

    def _cleanup(done_task: asyncio.Task) -> None:
        if _inflight_search.get(cache_key) is done_task:
            _inflight_search.pop(cache_key, None)
        if not done_task.cancelled():
            try:
                done_task.exception()
            except Exception:
                pass

    task.add_done_callback(_cleanup)
    return await asyncio.shield(task)


async def async_search_yt_videos(query: str, max_results: int = 5) -> list[dict]:
    """Async YouTube search with semaphore, shielded singleflight dedup, and 15-min cache."""
    import hashlib
    from services.cache_service import cache_get, cache_set

    clean_q = (query or "").strip()
    if not clean_q:
        return []

    q_hash = hashlib.md5(f"{clean_q.lower()}:{max_results}".encode("utf-8")).hexdigest()[:16]
    cache_key = f"yt_search:{q_hash}"
    cached = await cache_get(cache_key)
    if isinstance(cached, list) and cached:
        return cached

    existing = _inflight_search.get(cache_key)
    if existing is not None and not existing.done():
        return await asyncio.shield(existing)

    async def _search() -> list[dict]:
        search_query = (
            f"ytsearch{max_results}:{clean_q}" if not clean_q.startswith("http") else clean_q
        )
        cmd = get_base_search_cmd()
        cmd.extend(
            [
                "--flat-playlist",
                "--print",
                "%(title)s|||%(id)s",
                "--skip-download",
                search_query,
            ]
        )

        try:
            async with _YTDLP_INFO_SEMAPHORE:
                rc, out, err = await _run_async_subprocess(cmd, timeout_sec=45.0)
            if rc != 0:
                logger.warning("Error searching YT: %s", err[:250])
                return []
            results = _parse_yt_search_stdout(out, max_results)
            if results:
                await cache_set(cache_key, results, ttl_sec=900)
            return results
        except Exception as e:
            logger.warning("Error searching YT: %s", e)
            return []

    task = asyncio.create_task(_search())
    _inflight_search[cache_key] = task

    def _cleanup(done_task: asyncio.Task) -> None:
        if _inflight_search.get(cache_key) is done_task:
            _inflight_search.pop(cache_key, None)
        if not done_task.cancelled():
            try:
                done_task.exception()
            except Exception:
                pass

    task.add_done_callback(_cleanup)
    return await asyncio.shield(task)


_ORIG_GET_VIDEO_INFO = get_video_info
_ORIG_ASYNC_GET_VIDEO_INFO = async_get_video_info
_ORIG_GET_VIDEO_FILESIZE = get_video_filesize


def search_yt_videos(query, max_results=5):
    search_query = (
        f"ytsearch{max_results}:{query}" if not query.startswith("http") else query
    )

    cmd = get_base_search_cmd()

    cmd.extend(
        [
            "--flat-playlist",
            "--print",
            "%(title)s|||%(id)s",
            "--skip-download",
            search_query,
        ]
    )

    try:
        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=45,
        )

        if result.returncode != 0:
            print("❌ Error searching YT:")
            print(result.stderr)
            return []

        return _parse_yt_search_stdout(result.stdout, max_results)

    except Exception as e:
        print(f"Error searching YT: {e}")
        return []


# =========================================================
# SUBTITLES (LIGHTWEIGHT SRT EXTRACTION + OPTIONAL PERSIAN TRANSLATION)
# =========================================================

_SUB_LANG_LABELS: dict[str, str] = {
    "fa": "🇮🇷 فارسی",
    "fa-IR": "🇮🇷 فارسی",
    "en": "🇬🇧 انگلیسی",
    "en-US": "🇺🇸 انگلیسی",
    "en-GB": "🇬🇧 انگلیسی",
    "en-orig": "🇬🇧 انگلیسی (اصلی)",
    "ar": "🇸🇦 عربی",
    "tr": "🇹🇷 ترکی",
    "de": "🇩🇪 آلمانی",
    "fr": "🇫🇷 فرانسوی",
    "es": "🇪🇸 اسپانیایی",
    "ru": "🇷🇺 روسی",
    "ja": "🇯🇵 ژاپنی",
    "ko": "🇰🇷 کره‌ای",
    "zh-Hans": "🇨🇳 چینی",
    "zh-Hant": "🇨🇳 چینی",
}

_PREFERRED_SUB_LANGS = (
    "fa",
    "fa-IR",
    "en",
    "en-orig",
    "en-US",
    "en-GB",
    "ar",
    "tr",
    "de",
    "fr",
    "es",
    "ru",
)


def get_subtitle_lang_label(code: str) -> str:
    return _SUB_LANG_LABELS.get(code, f"🌐 {code}")


def _sort_sub_langs(lang_codes: list[str]) -> list[str]:
    clean = [c for c in lang_codes if c and c.lower() != "live_chat"]
    pref_rank = {c: i for i, c in enumerate(_PREFERRED_SUB_LANGS)}
    return sorted(clean, key=lambda c: (pref_rank.get(c, 999), c.lower()))


def _vtt_to_srt(vtt_text: str) -> str:
    """Convert WebVTT subtitle text to clean numbered SRT format."""
    text = (vtt_text or "").replace("\r\n", "\n").replace("\r", "\n")
    blocks = re.split(r"\n{2,}", text)
    out_cues: list[str] = []
    cue_num = 1
    prev_body = ""

    for block in blocks:
        lines = [ln.strip() for ln in block.split("\n") if ln.strip()]
        if not lines:
            continue
        if lines[0].startswith(("WEBVTT", "NOTE", "STYLE", "Kind:", "Language:")):
            continue

        ts_idx = -1
        for i, ln in enumerate(lines):
            if "-->" in ln:
                ts_idx = i
                break
        if ts_idx < 0:
            continue

        ts_line = lines[ts_idx]
        # Strip trailing VTT cue settings (align:start position:0%) and fix dot->comma
        ts_parts = ts_line.split("-->")
        if len(ts_parts) != 2:
            continue
        start_ts = ts_parts[0].strip().split()[0].replace(".", ",")
        end_ts = ts_parts[1].strip().split()[0].replace(".", ",")
        if start_ts.count(":") == 1:
            start_ts = f"00:{start_ts}"
        if end_ts.count(":") == 1:
            end_ts = f"00:{end_ts}"

        body_lines = []
        for bl in lines[ts_idx + 1 :]:
            cleaned = re.sub(r"<[^>]+>", "", bl).strip()
            if cleaned and (not body_lines or cleaned != body_lines[-1]):
                body_lines.append(cleaned)
        body = "\n".join(body_lines).strip()
        if not body or body == prev_body:
            continue
        prev_body = body

        out_cues.append(f"{cue_num}\n{start_ts} --> {end_ts}\n{body}")
        cue_num += 1

    return "\n\n".join(out_cues) + ("\n" if out_cues else "")


async def async_list_youtube_subtitles(url: str) -> dict | None:
    """Inspect available manual & auto-generated subtitles using cached yt-dlp info."""
    info = await get_video_info_cached(url)
    if not info:
        return None

    manual_raw = info.get("subtitles") or {}
    auto_raw = info.get("automatic_captions") or {}

    manual = _sort_sub_langs(list(manual_raw.keys())) if isinstance(manual_raw, dict) else []
    auto = _sort_sub_langs(list(auto_raw.keys())) if isinstance(auto_raw, dict) else []

    return {
        "title": info.get("title") or "YouTube Video",
        "video_id": info.get("id") or extract_yt_id(url) or "video",
        "manual": manual,
        "auto": auto,
        "info": info,
    }


_inflight_subtitles: dict[str, asyncio.Task] = {}
_YT_SUB_TRANSLATE_SEMAPHORE = asyncio.Semaphore(
    max(1, int(os.getenv("YT_SUB_TRANSLATE_MAX_CONCURRENT", "3")))
)
_YT_SUB_MAX_TRANSLATE_CUES = max(100, int(os.getenv("YT_SUB_MAX_TRANSLATE_CUES", "1200")))
_YT_SUB_CACHE_TTL_SEC = 21600  # 6 hours


async def async_download_youtube_subtitle_srt(
    url: str,
    lang: str,
    *,
    auto: bool = False,
) -> tuple[bytes | None, str | None]:
    """
    Download a single subtitle track as clean UTF-8 .srt bytes without downloading video/audio.
    Uses 6-hour Redis/memory cache + singleflight dedup to avoid duplicate yt-dlp work.
    Cleans up its temporary directory immediately in `finally`.
    """
    import hashlib
    import shutil
    import tempfile
    from services.cache_service import cache_get, cache_set

    safe_lang = re.sub(r"[^a-zA-Z0-9_-]", "", (lang or "").strip())
    if not safe_lang:
        return None, None

    vid_id = extract_yt_id(url) or hashlib.md5(url.encode("utf-8")).hexdigest()[:12]
    out_name = f"subtitle_{vid_id}_{safe_lang}.srt"
    cache_key = f"yt_sub:{vid_id}:{safe_lang}:{'a' if auto else 'm'}"

    cached = await cache_get(cache_key)
    if isinstance(cached, str) and cached.strip():
        return cached.encode("utf-8"), out_name

    existing = _inflight_subtitles.get(cache_key)
    if existing is not None and not existing.done():
        return await asyncio.shield(existing)

    async def _fetch() -> tuple[bytes | None, str | None]:
        tmp_dir = await asyncio.to_thread(tempfile.mkdtemp, prefix="yt_sub_")
        try:
            out_tpl = os.path.join(tmp_dir, "sub.%(ext)s")
            cmd = get_base_search_cmd()
            cmd.extend(
                [
                    "--skip-download",
                    "--no-playlist",
                    "--sub-langs",
                    safe_lang,
                    "--sub-format",
                    "srt/vtt/best",
                    "--convert-subs",
                    "srt",
                    "-o",
                    out_tpl,
                ]
            )
            if auto:
                cmd.append("--write-auto-subs")
            else:
                cmd.append("--write-subs")
            cmd.append(url)

            async with _YTDLP_INFO_SEMAPHORE:
                rc, _out, err = await _run_async_subprocess(cmd, timeout_sec=35.0)

            if rc != 0:
                logger.warning("yt-dlp subtitle download rc=%s lang=%s err=%s", rc, safe_lang, (err or "")[:200])

            def _read_best_sub() -> str | None:
                srt_files = []
                vtt_files = []
                for fname in os.listdir(tmp_dir):
                    fpath = os.path.join(tmp_dir, fname)
                    if not os.path.isfile(fpath):
                        continue
                    low = fname.lower()
                    if low.endswith(".srt"):
                        srt_files.append(fpath)
                    elif low.endswith(".vtt"):
                        vtt_files.append(fpath)

                if srt_files:
                    with open(srt_files[0], "r", encoding="utf-8", errors="replace") as fh:
                        content = fh.read().strip()
                    if content:
                        return content + "\n"

                if vtt_files:
                    with open(vtt_files[0], "r", encoding="utf-8", errors="replace") as fh:
                        vtt_content = fh.read()
                    converted = _vtt_to_srt(vtt_content)
                    if converted.strip():
                        return converted

                return None

            srt_text = await asyncio.to_thread(_read_best_sub)
            if not srt_text:
                return None, None
            # Only cache reasonably sized subtitles (<= 512 KB) to keep Redis lean
            if len(srt_text.encode("utf-8")) <= 512 * 1024:
                await cache_set(cache_key, srt_text, ttl_sec=_YT_SUB_CACHE_TTL_SEC)
            return srt_text.encode("utf-8"), out_name
        finally:
            await asyncio.to_thread(shutil.rmtree, tmp_dir, True)

    task = asyncio.create_task(_fetch())
    _inflight_subtitles[cache_key] = task

    def _cleanup(done_task: asyncio.Task) -> None:
        if _inflight_subtitles.get(cache_key) is done_task:
            _inflight_subtitles.pop(cache_key, None)
        if not done_task.cancelled():
            try:
                done_task.exception()
            except Exception:
                pass

    task.add_done_callback(_cleanup)
    return await asyncio.shield(task)


async def async_translate_srt_to_persian(
    srt_text: str,
    *,
    cache_id: str | None = None,
) -> str:
    """
    Translate SRT subtitle cues to Persian in bounded batches while preserving exact timestamps.
    Protected by concurrency semaphore, max cue cap, total time budget, and optional Redis cache.
    """
    from services.cache_service import cache_get, cache_set
    from services.translator import async_translate_text

    normalized = (srt_text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return ""

    cache_key = f"yt_sub_fa:{cache_id}" if cache_id else None
    if cache_key:
        cached = await cache_get(cache_key)
        if isinstance(cached, str) and cached.strip():
            return cached

    raw_blocks = re.split(r"\n{2,}", normalized)
    cues: list[tuple[str, str, str]] = []
    for block in raw_blocks:
        lines = block.split("\n")
        if len(lines) < 3 or "-->" not in lines[1]:
            continue
        idx_line = lines[0].strip()
        ts_line = lines[1].strip()
        body = " ".join(ln.strip() for ln in lines[2:] if ln.strip())
        if body:
            cues.append((idx_line, ts_line, body))

    if not cues:
        return srt_text

    # Cap translated cues so multi-hour podcasts never monopolize translation slots
    cues_to_translate = cues[:_YT_SUB_MAX_TRANSLATE_CUES]

    sep = "\n<<<SUB_SEP>>>\n"
    batches: list[list[int]] = []
    cur_batch: list[int] = []
    cur_len = 0
    for i, (_idx, _ts, body) in enumerate(cues_to_translate):
        add_len = len(body) + len(sep)
        if cur_batch and (cur_len + add_len > 2200 or len(cur_batch) >= 35):
            batches.append(cur_batch)
            cur_batch = []
            cur_len = 0
        cur_batch.append(i)
        cur_len += add_len
    if cur_batch:
        batches.append(cur_batch)

    translated_bodies = [c[2] for c in cues]
    deadline = time.monotonic() + 45.0

    async with _YT_SUB_TRANSLATE_SEMAPHORE:
        for batch in batches:
            if time.monotonic() >= deadline:
                break
            joined = sep.join(cues[i][2] for i in batch)
            try:
                tr = await asyncio.wait_for(
                    async_translate_text("en", "fa", joined),
                    timeout=12.0,
                )
            except Exception:
                continue
            if not tr or tr.startswith("❌"):
                continue
            parts = re.split(r"\s*<<<\s*SUB_SEP\s*>>>\s*", tr.strip())
            if len(parts) == len(batch):
                for idx_pos, part_text in zip(batch, parts):
                    cleaned = part_text.strip()
                    if cleaned:
                        translated_bodies[idx_pos] = cleaned

    out_blocks = []
    for i, (idx_line, ts_line, _orig) in enumerate(cues):
        out_blocks.append(f"{idx_line}\n{ts_line}\n{translated_bodies[i]}")
    result = "\n\n".join(out_blocks) + "\n"
    if cache_key and len(result.encode("utf-8")) <= 512 * 1024:
        await cache_set(cache_key, result, ttl_sec=43200)
    return result
