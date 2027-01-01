# services/lyrics_search.py
"""
High-scale async song-by-lyrics search service (supports both Persian & English lyrics):
- Zero-key multi-source lookup:
  1. LRCLIB public lyrics API (`lrclib.net/api/search`) with exact/token match verification
  2. Genius public search API (`genius.com/api/search/multi`) with lyric-highlight extraction
  3. Web search fallback (`services.web_scraper.async_search_web`) tuned for Persian & English lyric sites
  4. Final fallback to YouTube track search (`services.music.async_search_track`) so users still get candidates
- High-concurrency engineering:
  - L2 Redis cache (`cache_get` / `cache_set` with `ttl_sec`)
  - Singleflight request coalescing (prevents duplicate upstream storms)
  - Bounded global semaphore (`LYRICS_SEARCH_MAX_CONCURRENT`)
  - Strict timeouts so one slow source never blocks the others
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

import aiohttp

from services.cache_service import cache_get, cache_set
from services.http_client import get_http_session
from services.music import async_search_track
from services.web_scraper import async_search_web

logger = logging.getLogger(__name__)

LYRICS_SEARCH_MAX_CONCURRENT = max(1, int(os.getenv("LYRICS_SEARCH_MAX_CONCURRENT", "6")))
LYRICS_HTTP_TIMEOUT_SEC = max(4.0, float(os.getenv("LYRICS_HTTP_TIMEOUT_SEC", "10.0")))
LYRICS_CACHE_TTL_SEC = max(60, int(os.getenv("LYRICS_CACHE_TTL_SEC", "1800")))
LYRICS_NEGATIVE_CACHE_TTL_SEC = max(30, int(os.getenv("LYRICS_NEGATIVE_CACHE_TTL_SEC", "120")))

_LRCLIB_SEARCH_URL = "https://lrclib.net/api/search"
_GENIUS_SEARCH_URL = "https://genius.com/api/search/multi"
_DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/132.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
    "Accept-Language": "fa,en-US;q=0.9,en;q=0.8",
}

_TRUSTED_LYRICS_DOMAINS = (
    "genius.com",
    "azlyrics.com",
    "lyrics.com",
    "musixmatch.com",
    "songlyrics.com",
    "metrolyrics.com",
    "music-fa.com",
    "nex1music.ir",
    "upmusics.com",
    "tabamusic.com",
    "golsarmusic.ir",
    "irmp3.ir",
    "musicsweb.ir",
    "mokhtalefmusic.com",
    "ahang.ir",
    "lyricsfa.com",
    "mybia2music.com",
    "sultanmusic.ir",
    "nicmusic.net",
    "rozmusic.com",
    "pop-music.ir",
    "joyamusic.ir",
    "sevilmusic.com",
    "sakhamusic.ir",
    "delava.ir",
    "lyrics-fa.ir",
    "taranenevesht.com",
)

_PERSIAN_CHAR_RE = re.compile(r"[\u0600-\u06FF]")
_ARABIC_MAP = str.maketrans(
    {
        "ي": "ی",
        "ك": "ک",
        "ة": "ه",
        "ۀ": "ه",
        "ؤ": "و",
        "إ": "ا",
        "أ": "ا",
        "ٱ": "ا",
        "ى": "ی",
        "\u200c": " ",
        "\u200f": "",
        "\u200e": "",
    }
)
_NOISE_TITLE_RE = re.compile(
    r"(?i)\b("
    r"دانلود\s+آهنگ|دانلود\s+موزیک|متن\s+آهنگ|تکست\s+آهنگ|متن\s+ترانه|متن\s+و\s+ترجمه|"
    r"پخش\s+آنلاین|با\s+کیفیت\s+عالی|320|128|mp3|full\s+lyrics|official\s+lyrics|"
    r"lyrics\s+video|lyrics|song\s+lyrics|lyric\s+video|ترجمه\s+فارسی|"
    r"\[.*?\]|\(lyrics\)|\(official.*?\)"
    r")\b"
)
_SPLIT_SITE_RE = re.compile(r"\s*[\|\-–—•»«:]\s*")
_TIMESTAMP_RE = re.compile(r"\[\d{1,2}:\d{2}(?:\.\d{1,3})?\]")

_search_sem: asyncio.Semaphore | None = None
_search_sem_loop: asyncio.AbstractEventLoop | None = None
_inflight: dict[str, asyncio.Task] = {}


def _get_sem() -> asyncio.Semaphore:
    global _search_sem, _search_sem_loop
    loop = asyncio.get_running_loop()
    if _search_sem is None or _search_sem_loop is not loop:
        _search_sem = asyncio.Semaphore(LYRICS_SEARCH_MAX_CONCURRENT)
        _search_sem_loop = loop
    return _search_sem


async def _singleflight(key: str, factory: Callable[[], Awaitable[Any]]) -> Any:
    existing = _inflight.get(key)
    if existing is not None and not existing.done():
        return await asyncio.shield(existing)
    task = asyncio.create_task(factory())
    _inflight[key] = task
    try:
        return await asyncio.shield(task)
    finally:
        if _inflight.get(key) is task:
            _inflight.pop(key, None)


def is_persian_text(text: str) -> bool:
    return bool(_PERSIAN_CHAR_RE.search(text or ""))


def normalize_lyrics_text(text: str) -> str:
    """Normalize Persian/Arabic/Latin lyric text for reliable substring & token matching."""
    if not text:
        return ""
    s = text.translate(_ARABIC_MAP).lower()
    s = _TIMESTAMP_RE.sub(" ", s)
    s = re.sub(r"[^\w\s\u0600-\u06FF]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def clean_lyrics_query(raw: str, max_len: int = 200) -> str:
    """Clean raw user input snippet before querying upstream services."""
    if not raw:
        return ""
    s = raw.replace("\r", " ").replace("\n", " ")
    s = s.strip().strip("\"'«»“”‘’`")
    s = re.sub(r"\s+", " ", s).strip()
    return s[:max_len].strip()


def _extract_matching_line(lyrics_body: str, norm_query: str) -> str:
    """Return a short preview line from lyrics that best matches the user's snippet."""
    if not lyrics_body:
        return ""
    q_tokens = [t for t in norm_query.split() if len(t) >= 2]
    best_line = ""
    best_hits = 0
    for line in lyrics_body.splitlines():
        clean = _TIMESTAMP_RE.sub("", line).strip()
        if not clean:
            continue
        norm_line = normalize_lyrics_text(clean)
        if norm_query and norm_query in norm_line:
            return clean[:100]
        if q_tokens:
            hits = sum(1 for tok in q_tokens if tok in norm_line)
            if hits > best_hits:
                best_hits = hits
                best_line = clean[:100]
    return best_line if best_hits >= 1 else ""


def _score_text_match(norm_query: str, text_blob: str) -> float:
    norm_blob = normalize_lyrics_text(text_blob)
    if not norm_query or not norm_blob:
        return 0.0
    if norm_query in norm_blob:
        return 100.0
    q_tokens = [t for t in norm_query.split() if len(t) >= 2]
    if not q_tokens:
        return 0.0
    blob_tokens = set(norm_blob.split())
    hits = sum(1 for tok in q_tokens if tok in blob_tokens or tok in norm_blob)
    return 55.0 * (hits / len(q_tokens))


def _dedupe_and_rank(candidates: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    best_by_key: dict[str, dict[str, Any]] = {}
    for item in candidates:
        title = str(item.get("title") or "").strip()
        artist = str(item.get("artist") or "").strip()
        if not title:
            continue
        key = f"{normalize_lyrics_text(artist)}|{normalize_lyrics_text(title)}"
        if not key or key == "|":
            continue
        existing = best_by_key.get(key)
        if existing is None or float(item.get("_score", 0.0)) > float(existing.get("_score", 0.0)):
            # Preserve yt_video_id if the lower-scored duplicate already had it
            if existing and existing.get("yt_video_id") and not item.get("yt_video_id"):
                item = {**item, "yt_video_id": existing["yt_video_id"]}
            best_by_key[key] = item

    ranked = sorted(
        best_by_key.values(),
        key=lambda x: float(x.get("_score", 0.0)),
        reverse=True,
    )
    cleaned: list[dict[str, Any]] = []
    for item in ranked[:limit]:
        out = {k: v for k, v in item.items() if k != "_score"}
        cleaned.append(out)
    return cleaned


# =========================================================
# Source 1: LRCLIB (Public, zero-key)
# =========================================================


async def _search_lrclib(query: str, norm_query: str) -> list[dict[str, Any]]:
    session = await get_http_session()
    timeout = aiohttp.ClientTimeout(total=LYRICS_HTTP_TIMEOUT_SEC)
    try:
        async with session.get(
            _LRCLIB_SEARCH_URL,
            params={"q": query},
            headers=_DEFAULT_HEADERS,
            timeout=timeout,
        ) as resp:
            if resp.status != 200:
                return []
            data = await resp.json()
    except Exception as exc:
        logger.debug("LRCLIB lyrics search error: %s", exc)
        return []

    if not isinstance(data, list):
        return []

    results: list[dict[str, Any]] = []
    for entry in data[:12]:
        if not isinstance(entry, dict):
            continue
        title = str(entry.get("trackName") or entry.get("name") or "").strip()
        artist = str(entry.get("artistName") or "ناشناس").strip()
        if not title:
            continue
        plain = str(entry.get("plainLyrics") or "")
        synced = str(entry.get("syncedLyrics") or "")
        lyrics_body = plain or synced
        match_score = _score_text_match(norm_query, f"{title} {artist} {lyrics_body}")
        if match_score < 20.0 and lyrics_body:
            continue
        dur = entry.get("duration")
        results.append(
            {
                "title": title,
                "artist": artist,
                "source": "lrclib",
                "snippet": _extract_matching_line(lyrics_body, norm_query),
                "duration_sec": int(round(float(dur))) if isinstance(dur, (int, float)) and dur > 0 else None,
                "artwork_url": None,
                "_score": match_score + 20.0,
            }
        )
    return results


# =========================================================
# Source 2: Genius public multi-search (lyric hits!)
# =========================================================


async def _search_genius(query: str, norm_query: str) -> list[dict[str, Any]]:
    session = await get_http_session()
    timeout = aiohttp.ClientTimeout(total=LYRICS_HTTP_TIMEOUT_SEC)
    try:
        async with session.get(
            _GENIUS_SEARCH_URL,
            params={"q": query},
            headers=_DEFAULT_HEADERS,
            timeout=timeout,
        ) as resp:
            if resp.status != 200:
                return []
            payload = await resp.json()
    except Exception as exc:
        logger.debug("Genius lyrics search error: %s", exc)
        return []

    sections = ((payload or {}).get("response") or {}).get("sections") or []
    results: list[dict[str, Any]] = []
    for sec in sections:
        if not isinstance(sec, dict):
            continue
        sec_type = str(sec.get("type") or "").lower()
        if sec_type not in ("lyric", "song", "top_hit"):
            continue
        for hit in (sec.get("hits") or [])[:8]:
            if not isinstance(hit, dict) or hit.get("type") not in ("song", None):
                continue
            res = hit.get("result") or {}
            if not isinstance(res, dict):
                continue
            title = str(res.get("title") or "").strip()
            artist_obj = res.get("primary_artist") or {}
            artist = str(artist_obj.get("name") or res.get("artist_names") or "ناشناس").strip()
            if not title:
                continue

            snippet = ""
            highlights = hit.get("highlights") or []
            if highlights and isinstance(highlights[0], dict):
                snippet = str(highlights[0].get("value") or "").replace("\n", " ").strip()[:110]

            bonus = 24.0 if sec_type == "lyric" else 18.0
            score = _score_text_match(norm_query, f"{title} {artist} {snippet}") + bonus
            results.append(
                {
                    "title": title,
                    "artist": artist,
                    "source": "genius",
                    "snippet": snippet,
                    "duration_sec": None,
                    "artwork_url": str(res.get("song_art_image_thumbnail_url") or "").strip() or None,
                    "_score": score,
                }
            )
    return results


# =========================================================
# Source 3: Web Search (especially effective for Persian!)
# =========================================================


def _parse_web_result_to_song(item: dict[str, Any], norm_query: str) -> dict[str, Any] | None:
    raw_title = str(item.get("title") or "").strip()
    body = str(item.get("body") or item.get("snippet") or "").strip()
    href = str(item.get("href") or item.get("url") or "").strip()
    if not raw_title:
        return None

    host = ""
    if href:
        try:
            host = (urlparse(href).hostname or "").lower().removeprefix("www.")
        except ValueError:
            host = ""

    # Strip known domain/site names and boilerplate
    cleaned = raw_title
    # Remove trailing " | SiteName" or " - Genius"
    parts = [p.strip() for p in _SPLIT_SITE_RE.split(cleaned) if p.strip()]
    if len(parts) >= 2 and any(
        w in parts[-1].lower()
        for w in ("lyrics", "genius", "azlyrics", "موزیک", "آهنگ", "تکست", "سایت", "music", "ahang", "fa", ".ir", ".com")
    ):
        parts = parts[:-1]
    cleaned = " - ".join(parts)
    cleaned = _NOISE_TITLE_RE.sub(" ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -–—|:،.")
    if not cleaned or len(cleaned) < 2:
        return None

    artist = ""
    title = cleaned
    if " به نام " in cleaned:
        p = cleaned.split(" به نام ", 1)
        artist, title = p[0].strip(), p[1].strip()
    elif " - " in cleaned:
        p = cleaned.split(" - ", 1)
        left, right = p[0].strip(), p[1].strip()
        if left and right:
            artist, title = left, right
    elif " by " in cleaned.lower():
        p = re.split(r"\s+by\s+", cleaned, maxsplit=1, flags=re.IGNORECASE)
        if len(p) == 2:
            title, artist = p[0].strip(), p[1].strip()

    title = title.strip(" -–—|:،.")
    artist = artist.strip(" -–—|:،.") or "ناشناس"
    if not title or len(title) < 2:
        return None

    trusted_bonus = 16.0 if any(host.endswith(d) for d in _TRUSTED_LYRICS_DOMAINS) else 0.0
    score = _score_text_match(norm_query, f"{raw_title} {body}") + trusted_bonus
    return {
        "title": title[:80],
        "artist": artist[:60],
        "source": "web",
        "snippet": body[:100].replace("\n", " ").strip(),
        "duration_sec": None,
        "artwork_url": None,
        "_score": score,
    }


async def _search_web_lyrics(query: str, norm_query: str) -> list[dict[str, Any]]:
    persian = is_persian_text(query)
    search_q = f'"{query}" متن آهنگ' if persian else f'"{query}" lyrics'
    try:
        raw_results = await async_search_web(search_q, max_results=10)
    except Exception as exc:
        logger.debug("Web lyrics search error: %s", exc)
        return []

    parsed: list[dict[str, Any]] = []
    for item in raw_results or []:
        if not isinstance(item, dict):
            continue
        song = _parse_web_result_to_song(item, norm_query)
        if song:
            parsed.append(song)
    return parsed


# =========================================================
# Public API
# =========================================================


async def async_search_songs_by_lyrics(
    raw_snippet: str,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """
    Find songs matching a lyric snippet (Persian or English).
    Returns ranked list of dicts: `{title, artist, source, snippet, duration_sec, artwork_url, [yt_video_id]}`.
    """
    query = clean_lyrics_query(raw_snippet)
    norm_query = normalize_lyrics_text(query)
    if len(norm_query) < 3:
        return []

    limit = max(1, min(15, int(limit)))
    digest = hashlib.sha1(f"{norm_query}:{limit}".encode("utf-8", errors="ignore")).hexdigest()[:18]
    ckey = f"music:lyrics:{digest}"

    async def _do_search() -> list[dict[str, Any]]:
        cached = await cache_get(ckey)
        if isinstance(cached, list):
            return cached

        async with _get_sem():
            persian = is_persian_text(query)
            tasks = [
                asyncio.create_task(_search_lrclib(query, norm_query)),
                asyncio.create_task(_search_genius(query, norm_query)),
                asyncio.create_task(_search_web_lyrics(query, norm_query)),
            ]
            done_lists = await asyncio.gather(*tasks, return_exceptions=True)

            combined: list[dict[str, Any]] = []
            for res in done_lists:
                if isinstance(res, list):
                    combined.extend(res)

            # For Persian snippets, also tolerate a fallback web query without exact quotes if empty
            if not combined and persian:
                try:
                    raw_web = await async_search_web(f"{query} متن آهنگ", max_results=8)
                    for item in raw_web or []:
                        if isinstance(item, dict):
                            song = _parse_web_result_to_song(item, norm_query)
                            if song:
                                combined.append(song)
                except Exception:
                    pass

            ranked = _dedupe_and_rank(combined, limit=limit)

            # Final fallback: YouTube search so the user isn't stuck with zero results
            if not ranked:
                try:
                    yt_hits = await async_search_track(query, limit=min(limit, 6))
                    for tr in yt_hits or []:
                        artist_name = (
                            tr["artists"][0]["name"] if tr.get("artists") else "ناشناس"
                        )
                        ranked.append(
                            {
                                "title": str(tr.get("name") or "بدون عنوان").strip(),
                                "artist": str(artist_name).strip(),
                                "source": "youtube",
                                "snippet": "",
                                "duration_sec": None,
                                "artwork_url": None,
                                "yt_video_id": str(tr.get("id") or "").strip(),
                            }
                        )
                except Exception as exc:
                    logger.debug("Lyrics YouTube fallback error: %s", exc)

        ttl = LYRICS_CACHE_TTL_SEC if ranked else LYRICS_NEGATIVE_CACHE_TTL_SEC
        await cache_set(ckey, ranked, ttl_sec=ttl)
        return ranked

    return await _singleflight(ckey, _do_search)
