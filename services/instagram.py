# services/instagram.py

import asyncio
import glob
import html as _html
import logging
import os
import re
import shutil
import sys
import time
import uuid
import aiohttp
from dotenv import load_dotenv

from core.task_utils import stream_aiohttp_to_file
from services.http_client import get_http_session

load_dotenv()
logger = logging.getLogger(__name__)

DOWNLOAD_DIR = "ig_downloads"
COOKIES_FILE = "insta_cookies.txt"
IG_MAX_FILESIZE = os.getenv("IG_MAX_FILESIZE", "1G")
_IG_DOWNLOAD_SEMAPHORE = asyncio.Semaphore(max(1, int(os.getenv("IG_MAX_CONCURRENT", "4"))))
_cookies_checked_at = 0.0
_cookies_exists = False

os.makedirs(DOWNLOAD_DIR, exist_ok=True)


def _has_ig_cookies() -> bool:
    global _cookies_checked_at, _cookies_exists
    now = time.monotonic()
    if now - _cookies_checked_at > 60.0:
        _cookies_exists = os.path.isfile(COOKIES_FILE)
        _cookies_checked_at = now
    return _cookies_exists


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


def _cleanup_ig_prefix(req_id: str) -> None:
    for path in glob.glob(os.path.join(DOWNLOAD_DIR, f"{req_id}_*")):
        try:
            os.remove(path)
        except OSError:
            pass


def _find_ig_file(req_id: str) -> str | None:
    files = [
        f
        for f in glob.glob(os.path.join(DOWNLOAD_DIR, f"{req_id}_*"))
        if not f.endswith((".part", ".ytdl", ".temp"))
    ]
    if not files:
        return None
    files.sort(key=os.path.getsize, reverse=True)
    return files[0]


_OG_IMAGE_RE = re.compile(
    r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
    re.IGNORECASE,
)


async def _download_direct_cdn_media(
    media_url: str,
    req_id: str,
    *,
    default_ext: str = "jpg",
    timeout_sec: float = 45.0,
) -> str | None:
    if not media_url or not media_url.startswith(("http://", "https://")):
        return None
    session = await get_http_session()
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "Referer": "https://www.instagram.com/",
    }
    proxy = os.getenv("IG_PROXY") or os.getenv("HTTPS_PROXY") or os.getenv("HTTP_PROXY")
    kwargs = {"headers": headers, "timeout": aiohttp.ClientTimeout(total=timeout_sec)}
    if proxy and proxy.startswith(("http://", "https://")):
        kwargs["proxy"] = proxy

    try:
        async with session.get(media_url, **kwargs) as resp:
            if resp.status != 200:
                return None
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "mp4" in ctype or "video" in ctype:
                ext = "mp4"
            elif "png" in ctype:
                ext = "png"
            elif "webp" in ctype:
                ext = "webp"
            else:
                ext = default_ext
            out_path = os.path.join(DOWNLOAD_DIR, f"{req_id}_direct.{ext}")
            written = await stream_aiohttp_to_file(
                resp, out_path, max_bytes=200 * 1024 * 1024
            )
            if written and written > 1024:
                return out_path
            await asyncio.to_thread(_cleanup_ig_prefix, req_id)
            return None
    except Exception as e:
        logger.warning("Instagram direct CDN download failed: %s", e)
        await asyncio.to_thread(_cleanup_ig_prefix, req_id)
        return None


async def _fetch_og_image_url(post_url: str) -> str | None:
    """Fallback for direct photo links when yt-dlp reports 'No video formats found'."""
    try:
        session = await get_http_session()
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "en-US,en;q=0.9",
        }
        async with session.get(
            post_url, headers=headers, timeout=aiohttp.ClientTimeout(total=15)
        ) as resp:
            if resp.status != 200:
                return None
            body = await resp.text(errors="ignore")
            m = _OG_IMAGE_RE.search(body[:30000])
            if m:
                return _html.unescape(m.group(1))
    except Exception:
        pass
    return None


async def async_download_cdn_url(
    media_url: str,
    *,
    default_ext: str = "jpg",
    timeout_sec: float = 45.0,
) -> str | None:
    """Download a single Instagram CDN image or video URL (used for stories, HD avatars, carousel slides)."""
    req_id = uuid.uuid4().hex
    return await _download_direct_cdn_media(
        media_url, req_id, default_ext=default_ext, timeout_sec=timeout_sec
    )


async def async_download_instagram_carousel(
    slides: list[dict],
    *,
    max_slides: int = 10,
    timeout_sec: float = 45.0,
) -> list[tuple[str, str]]:
    """
    Download all slides of an Instagram carousel with bounded concurrency (3 at a time).
    Returns ordered list of (file_path, media_kind) tuples.
    """
    sem = asyncio.Semaphore(3)
    target_slides = slides[:max_slides]

    async def _dl_one(slide: dict) -> tuple[str, str] | None:
        kind = slide.get("media_kind") or "photo"
        url = slide.get("video_url") if kind == "video" else slide.get("image_url")
        if not url:
            url = slide.get("image_url") or slide.get("video_url") or ""
        if not url:
            return None
        default_ext = "mp4" if kind == "video" else "jpg"
        async with sem:
            path = await async_download_cdn_url(
                url, default_ext=default_ext, timeout_sec=timeout_sec
            )
            if path:
                actual_kind = "video" if path.lower().endswith(".mp4") else "photo"
                return path, actual_kind
            return None

    raw = await asyncio.gather(*(_dl_one(s) for s in target_slides), return_exceptions=True)
    results: list[tuple[str, str]] = []
    for item in raw:
        if isinstance(item, tuple):
            results.append(item)
    return results


async def async_download_instagram(
    url: str,
    timeout_sec: float = 60.0,
    *,
    media_kind: str | None = None,
    direct_image_url: str | None = None,
    direct_video_url: str | None = None,
) -> str | None:
    """Download Instagram media (video/reel via yt-dlp + direct CDN fallback for photos/carousels)."""
    req_id = uuid.uuid4().hex

    # Fast path for photo posts from search results (yt-dlp doesn't download IG photos)
    if media_kind == "photo" and direct_image_url:
        photo_path = await _download_direct_cdn_media(
            direct_image_url, req_id, default_ext="jpg", timeout_sec=min(timeout_sec, 45.0)
        )
        if photo_path:
            return photo_path

    outtmpl = os.path.join(DOWNLOAD_DIR, f"{req_id}_%(id)s.%(ext)s")

    cmd = _get_ytdlp_cmd() + [
        "--quiet",
        "--no-warnings",
        "--no-playlist",
        "--max-filesize",
        IG_MAX_FILESIZE,
        "--sleep-interval",
        "2",
        "--max-sleep-interval",
        "5",
        "-o",
        outtmpl,
    ]
    if _has_ig_cookies():
        cmd.extend(["--cookies", COOKIES_FILE])
    proxy = os.getenv("IG_PROXY") or os.getenv("HTTPS_PROXY") or os.getenv("HTTP_PROXY")
    if proxy:
        cmd.extend(["--proxy", proxy])
    cmd.append(url)

    async with _IG_DOWNLOAD_SEMAPHORE:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
            if proc.returncode != 0:
                err = stderr_b.decode("utf-8", errors="replace").strip() if stderr_b else ""
                logger.warning("Instagram yt-dlp failed (%s): %s", proc.returncode, err[:250])
                await asyncio.to_thread(_cleanup_ig_prefix, req_id)

                # Fallback 1: direct video URL if available
                if direct_video_url:
                    vid_path = await _download_direct_cdn_media(
                        direct_video_url, req_id, default_ext="mp4", timeout_sec=min(timeout_sec, 45.0)
                    )
                    if vid_path:
                        return vid_path

                # Fallback 2: photo / carousel image fallback when no video formats exist
                if "no video formats found" in err.lower() or direct_image_url:
                    img_url = direct_image_url or await _fetch_og_image_url(url)
                    if img_url:
                        img_path = await _download_direct_cdn_media(
                            img_url, req_id, default_ext="jpg", timeout_sec=min(timeout_sec, 45.0)
                        )
                        if img_path:
                            return img_path
                return None
            found = await asyncio.to_thread(_find_ig_file, req_id)
            if not found:
                await asyncio.to_thread(_cleanup_ig_prefix, req_id)
            return found
        except asyncio.TimeoutError:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            await asyncio.to_thread(_cleanup_ig_prefix, req_id)
            raise
        except asyncio.CancelledError:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            await asyncio.to_thread(_cleanup_ig_prefix, req_id)
            raise
        except Exception as e:
            if proc.returncode is None:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass
            logger.warning("Instagram download error: %s", e)
            await asyncio.to_thread(_cleanup_ig_prefix, req_id)
            return None


def download_instagram(url):
    import yt_dlp

    req_id = uuid.uuid4().hex

    ydl_opts = {
        "outtmpl": f"{DOWNLOAD_DIR}/{req_id}_%(id)s.%(ext)s",
        "quiet": True,
        "no_warnings": True,
        "sleep_interval": 5,
        "max_sleep_interval": 15,
    }
    if os.path.isfile(COOKIES_FILE):
        ydl_opts["cookiefile"] = COOKIES_FILE
    proxy = os.getenv("IG_PROXY") or os.getenv("HTTPS_PROXY") or os.getenv("HTTP_PROXY")
    if proxy:
        ydl_opts["proxy"] = proxy

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            return ydl.prepare_filename(info)

    except Exception as e:
        logger.warning("Error downloading with yt-dlp: %s", e)
        return None
