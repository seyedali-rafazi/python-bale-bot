# handlers/states/state_soundcloud.py
"""
High-scale Telegram/Bale state & callback handlers for SoundCloud:
- Direct link download (tracks, remixes, playlists, albums, secret links, short links `on.soundcloud.com`)
- Fast track & remix search with pagination & "All / Remix only" toggle
- Playlist & album browsing/search with pagination, single-track downloads, and batch ZIP download
- Go+ (30s preview) detection with one-click full-track YouTube Music fallback
- High-res artwork download button
- Long audio/DJ mix auto-splitting for Bale 50MB limit + optional S3 cloud upload
- Strict daily quota + per-user sliding rate limiting + distributed action locks
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import shutil
import uuid
from typing import Any

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputFile,
    Update,
)
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from core.constants import is_s3_enabled
from core.database import (
    get_available_cloud_mb,
    get_soundcloud_usage,
    increment_soundcloud_usage,
    is_vip,
    log_upload_failed,
    record_cloud_upload,
    release_cloud_quota,
    reserve_cloud_quota,
)
from core.limits import get_limit
from core.state_manager import StateCache
from core.task_utils import (
    bounded_large_upload,
    get_file_size_async,
    load_input_file,
    remove_file_async,
    track_task,
)
from handlers.ensure_membership import ensure_membership
from handlers.utils import safe_answer_query, safe_edit_or_reply
from services.media_splitter import send_media_with_split
from services.music import async_search_track as yt_search_music_track
from services.rate_limiter import user_action_lock
from services.soundcloud import (
    SOUNDCLOUD_ZIP_MAX_TRACKS,
    SoundCloudError,
    SoundCloudGeoBlockedError,
    SoundCloudNotFoundError,
    SoundCloudRateLimitError,
    SoundCloudTooLargeError,
    async_download_soundcloud_artwork,
    async_download_soundcloud_set_zip,
    async_download_soundcloud_track,
    check_soundcloud_rate_limit,
    extract_soundcloud_url,
    format_count,
    format_duration,
    get_soundcloud_set_detail,
    make_safe_filename,
    resolve_soundcloud_url,
    search_soundcloud_sets,
    search_soundcloud_tracks,
)
from services.youtube import async_download_youtube_audio
from services.zip_utils import format_merge_instructions, part_display_filename

try:
    from services.parspack_s3 import (
        async_upload_to_s3_with_key,
        upload_to_s3,
        upload_to_s3_with_key,
    )
except ImportError:
    async_upload_to_s3_with_key = None
    upload_to_s3 = None
    upload_to_s3_with_key = None

logger = logging.getLogger(__name__)

_TRACKS_PAGE_SIZE = 8
_SETS_PAGE_SIZE = 6
_MAX_BTN_LABEL = 52
_BALE_ZIP_PART_LIMIT_BYTES = 45 * 1024 * 1024

# Bounded LRU+TTL caches for callback payloads (safe under high concurrency)
_sc_track_cache = StateCache(max_capacity=4000, default_ttl=3600.0)
_sc_search_cache = StateCache(max_capacity=2000, default_ttl=1800.0)
_sc_set_cache = StateCache(max_capacity=2000, default_ttl=3600.0)
_sc_set_search_cache = StateCache(max_capacity=2000, default_ttl=1800.0)
_pending_sc_ops: dict[str, int] = {}


# =========================================================
# Quota & Pending Tracking
# =========================================================


async def _check_sc_daily_limit(reply_target, user_id: str) -> bool:
    vip, used = await asyncio.gather(
        is_vip(user_id),
        get_soundcloud_usage(user_id),
    )
    max_allowed = get_limit("soundcloud_usage", int(bool(vip)))
    pending = _pending_sc_ops.get(str(user_id), 0)
    if used + pending >= max_allowed:
        await reply_target.reply_text(
            f"❌ محدودیت دانلود روزانه ساندکلاد شما ({max_allowed} بار موفق) به پایان رسیده است.\n"
            f"💡 سقف روزانه: {get_limit('soundcloud_usage', 0)} بار برای کاربران رایگان و "
            f"{get_limit('soundcloud_usage', 1)} بار برای اشتراک ویژه."
        )
        return False
    return True


def _reserve_pending(chat_id: str) -> None:
    uid = str(chat_id)
    _pending_sc_ops[uid] = _pending_sc_ops.get(uid, 0) + 1


def _release_pending(chat_id: str) -> None:
    uid = str(chat_id)
    cur = _pending_sc_ops.get(uid, 0)
    if cur <= 1:
        _pending_sc_ops.pop(uid, None)
    else:
        _pending_sc_ops[uid] = cur - 1


def _store_track(chat_id: str, track: dict[str, Any], album_name: str = "") -> str:
    token = uuid.uuid4().hex[:12]
    compact = {
        "chat_id": str(chat_id),
        "id": track.get("id") or "",
        "title": track.get("title") or "بدون عنوان",
        "artist": track.get("artist") or "ناشناس",
        "url": track.get("url") or "",
        "duration_sec": int(track.get("duration_sec") or 0),
        "full_duration_sec": int(track.get("full_duration_sec") or 0),
        "playback_count": int(track.get("playback_count") or 0),
        "likes_count": int(track.get("likes_count") or 0),
        "genre": track.get("genre") or "",
        "artwork_url": track.get("artwork_url"),
        "release_year": track.get("release_year") or "",
        "track_authorization": track.get("track_authorization") or "",
        "is_preview": bool(track.get("is_preview")),
        "is_blocked": bool(track.get("is_blocked")),
        "transcodings": track.get("transcodings") or [],
        "album_name": album_name,
    }
    _sc_track_cache[token] = compact
    return token


# =========================================================
# Formatting & UI Builders
# =========================================================


def _truncate(text: str, limit: int = _MAX_BTN_LABEL) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _format_track_info(track: dict[str, Any]) -> str:
    title = track.get("title") or "بدون عنوان"
    artist = track.get("artist") or "ناشناس"
    dur = format_duration(track.get("duration_sec"))
    plays = format_count(track.get("playback_count"))
    likes = format_count(track.get("likes_count"))
    genre = (track.get("genre") or "").strip()

    lines = [
        f"🎧 {title}",
        f"🎤 {artist}",
    ]
    meta_parts = [f"⏱ {dur}"]
    if plays:
        meta_parts.append(f"▶️ {plays}")
    if likes:
        meta_parts.append(f"❤️ {likes}")
    if genre:
        meta_parts.append(f"🏷 {genre}")
    lines.append(" • ".join(meta_parts))

    if track.get("is_preview"):
        full_dur = format_duration(track.get("full_duration_sec"))
        lines.append(
            f"\n⚠️ این ترک در ساندکلاد نسخه پولی (Go+) است و فقط پیش‌نمایش ۳۰ ثانیه‌ای دارد (مدت کامل: {full_dur})."
        )
    return "\n".join(lines)


def _render_track_search_page(
    session_token: str,
    session: dict[str, Any],
    page: int,
) -> tuple[str, InlineKeyboardMarkup]:
    items: list[dict[str, Any]] = session["items"]
    query: str = session["query"]
    remix_only: bool = bool(session.get("remix_only"))
    total = len(items)
    total_pages = max(1, (total + _TRACKS_PAGE_SIZE - 1) // _TRACKS_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))

    start = page * _TRACKS_PAGE_SIZE
    page_items = items[start : start + _TRACKS_PAGE_SIZE]
    track_tokens: list[str] = session["track_tokens"]

    mode_label = "🎛 فقط ریمیکس‌ها" if remix_only else "🎵 همه نتایج"
    lines = [
        f"🎧 نتایج جستجوی ساندکلاد برای «{query}» ({mode_label})",
        f"صفحه {page + 1} از {total_pages} • کل نتایج: {total}",
        "",
    ]

    keyboard: list[list[InlineKeyboardButton]] = []
    for idx, tr in enumerate(page_items, start=start + 1):
        dur = format_duration(tr.get("duration_sec"))
        plays = format_count(tr.get("playback_count"))
        preview_badge = " 🔒30s" if tr.get("is_preview") else ""
        stat_str = f" • ▶️ {plays}" if plays else ""
        lines.append(
            f"{idx}. {tr['title']} — {tr['artist']}\n"
            f"   ⏱ {dur}{stat_str}{preview_badge}"
        )
        tok = track_tokens[idx - 1]
        btn_label = _truncate(f"{idx}. {tr['title']} - {tr['artist']} ({dur})")
        keyboard.append([InlineKeyboardButton(btn_label, callback_data=f"sc_dl_{tok}")])

    # Filter toggle row
    all_label = "✅ همه" if not remix_only else "همه"
    remix_label = "✅ فقط ریمیکس" if remix_only else "🎛 فقط ریمیکس"
    keyboard.append(
        [
            InlineKeyboardButton(all_label, callback_data=f"sc_sflt_{session_token}_all"),
            InlineKeyboardButton(remix_label, callback_data=f"sc_sflt_{session_token}_remix"),
        ]
    )

    # Pagination row
    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(
                InlineKeyboardButton("➡️ قبلی", callback_data=f"sc_spg_{session_token}_{page - 1}")
            )
        if page + 1 < total_pages:
            nav.append(
                InlineKeyboardButton("بعدی ⬅️", callback_data=f"sc_spg_{session_token}_{page + 1}")
            )
        if nav:
            keyboard.append(nav)

    lines.append("\n👇 برای دانلود روی ترک مورد نظر کلیک کنید:")
    return "\n".join(lines), InlineKeyboardMarkup(keyboard)


def _render_set_search_page(
    session_token: str,
    session: dict[str, Any],
    page: int,
) -> tuple[str, InlineKeyboardMarkup]:
    items: list[dict[str, Any]] = session["items"]
    query: str = session["query"]
    kind_filter: str = session.get("kind_filter") or "all"
    total = len(items)
    total_pages = max(1, (total + _SETS_PAGE_SIZE - 1) // _SETS_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))

    start = page * _SETS_PAGE_SIZE
    page_items = items[start : start + _SETS_PAGE_SIZE]

    filter_titles = {
        "all": "همه",
        "album": "آلبوم‌ها",
        "playlist": "پلی‌لیست‌ها",
    }
    lines = [
        f"💿 نتایج جستجوی پلی‌لیست و آلبوم برای «{query}» ({filter_titles.get(kind_filter, 'همه')})",
        f"صفحه {page + 1} از {total_pages} • کل نتایج: {total}",
        "",
    ]

    keyboard: list[list[InlineKeyboardButton]] = []
    for idx, item in enumerate(page_items, start=start + 1):
        icon = "💿 آلبوم" if item.get("is_album") else "📃 پلی‌لیست"
        tcount = item.get("track_count") or 0
        dur = format_duration(item.get("duration_sec"))
        lines.append(
            f"{idx}. {icon}: {item['title']}\n"
            f"   👤 {item['artist']} • 🎵 {tcount} ترک • ⏱ {dur}"
        )
        btn_label = _truncate(f"{idx}. {item['title']} ({tcount} ترک)")
        keyboard.append(
            [InlineKeyboardButton(btn_label, callback_data=f"sc_set_{session_token}_{idx - 1}")]
        )

    # Filter toggle row
    keyboard.append(
        [
            InlineKeyboardButton(
                "✅ همه" if kind_filter == "all" else "همه",
                callback_data=f"sc_ssflt_{session_token}_all",
            ),
            InlineKeyboardButton(
                "✅ آلبوم‌ها" if kind_filter == "album" else "💿 آلبوم‌ها",
                callback_data=f"sc_ssflt_{session_token}_album",
            ),
            InlineKeyboardButton(
                "✅ پلی‌لیست‌ها" if kind_filter == "playlist" else "📃 پلی‌لیست‌ها",
                callback_data=f"sc_ssflt_{session_token}_playlist",
            ),
        ]
    )

    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(
                InlineKeyboardButton("➡️ قبلی", callback_data=f"sc_sspg_{session_token}_{page - 1}")
            )
        if page + 1 < total_pages:
            nav.append(
                InlineKeyboardButton("بعدی ⬅️", callback_data=f"sc_sspg_{session_token}_{page + 1}")
            )
        if nav:
            keyboard.append(nav)

    lines.append("\n👇 برای مشاهده ترک‌ها و دانلود روی مورد دلخواه کلیک کنید:")
    return "\n".join(lines), InlineKeyboardMarkup(keyboard)


def _render_set_detail_page(
    set_token: str,
    set_entry: dict[str, Any],
    page: int,
) -> tuple[str, InlineKeyboardMarkup]:
    tracks: list[dict[str, Any]] = set_entry["tracks"]
    track_tokens: list[str] = set_entry["track_tokens"]
    total = len(tracks)
    total_pages = max(1, (total + _TRACKS_PAGE_SIZE - 1) // _TRACKS_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))

    start = page * _TRACKS_PAGE_SIZE
    page_tracks = tracks[start : start + _TRACKS_PAGE_SIZE]

    is_album = bool(set_entry.get("is_album"))
    kind_label = "💿 آلبوم ساندکلاد" if is_album else "📃 پلی‌لیست ساندکلاد"
    dur_total = format_duration(set_entry.get("duration_sec"))
    declared_count = set_entry.get("track_count") or total

    lines = [
        f"{kind_label}: {set_entry['title']}",
        f"👤 {set_entry['artist']} • 🎵 {declared_count} ترک • ⏱ {dur_total}",
        f"صفحه {page + 1} از {total_pages}",
        "",
    ]

    keyboard: list[list[InlineKeyboardButton]] = []
    for idx, tr in enumerate(page_tracks, start=start + 1):
        dur = format_duration(tr.get("duration_sec"))
        preview_badge = " 🔒30s" if tr.get("is_preview") else ""
        lines.append(f"{idx}. {tr['title']} — {tr['artist']} ({dur}){preview_badge}")
        tok = track_tokens[idx - 1]
        btn_label = _truncate(f"🎵 {idx}. {tr['title']} ({dur})")
        keyboard.append([InlineKeyboardButton(btn_label, callback_data=f"sc_dl_{tok}")])

    # Batch ZIP + Cover actions
    zip_count = min(total, SOUNDCLOUD_ZIP_MAX_TRACKS)
    action_row: list[InlineKeyboardButton] = []
    if zip_count > 1:
        action_row.append(
            InlineKeyboardButton(
                f"📦 دانلود یکجا ZIP ({zip_count} ترک)",
                callback_data=f"sc_setzip_{set_token}",
            )
        )
    if set_entry.get("artwork_url"):
        action_row.append(
            InlineKeyboardButton("🖼 کاور", callback_data=f"sc_cov_set_{set_token}")
        )
    if action_row:
        keyboard.append(action_row)

    # Pagination
    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(
                InlineKeyboardButton("➡️ قبلی", callback_data=f"sc_setpg_{set_token}_{page - 1}")
            )
        if page + 1 < total_pages:
            nav.append(
                InlineKeyboardButton("بعدی ⬅️", callback_data=f"sc_setpg_{set_token}_{page + 1}")
            )
        if nav:
            keyboard.append(nav)

    lines.append("\n👇 روی هر ترک بزنید تا دانلود شود یا گزینه دانلود یکجا (ZIP) را انتخاب کنید:")
    return "\n".join(lines), InlineKeyboardMarkup(keyboard)


# =========================================================
# Background Download & Upload Tasks
# =========================================================


async def _upload_file_to_s3(file_path: str) -> tuple[str | None, str | None]:
    progress_dict = {"text": "شروع آپلود ابری...", "is_finished": False}
    if upload_to_s3_with_key is not None:
        if async_upload_to_s3_with_key is not None:
            return await async_upload_to_s3_with_key(
                file_path, None, progress_dict, upload_fn=upload_to_s3_with_key
            )
        return await asyncio.to_thread(upload_to_s3_with_key, file_path, None, progress_dict)
    if upload_to_s3 is not None:
        s3_url = await asyncio.to_thread(upload_to_s3, file_path, None, progress_dict)
        return s3_url, None
    return None, None


async def _bg_download_single_track(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: str,
    track: dict[str, Any],
    *,
    destination: str = "bale",
    track_token: str | None = None,
) -> None:
    status_msg = await context.bot.send_message(
        chat_id=chat_id,
        text=f"⏳ در حال آماده‌سازی و دانلود از ساندکلاد...\n🎧 {track.get('title', '')}",
    )
    file_path: str | None = None
    try:
        dl = await async_download_soundcloud_track(
            track,
            album_name=track.get("album_name") or "",
            embed_metadata=True,
        )
        file_path = dl["file_path"]
        title = dl["title"]
        artist = dl["artist"]
        safe_name = make_safe_filename(title, artist)

        if destination == "server":
            file_size_mb = round((await get_file_size_async(file_path)) / (1024 * 1024), 2)
            reserved = await reserve_cloud_quota(chat_id, file_size_mb)
            if not reserved:
                avail = await get_available_cloud_mb(chat_id)
                avail_mb = round(avail, 2) if avail and avail > 0 else 0
                await safe_edit_or_reply(
                    status_msg,
                    f"❌ فضای ابری شما کافی نیست!\n\n"
                    f"حجم فایل: {file_size_mb} مگابایت\n"
                    f"فضای باقیمانده: {avail_mb} مگابایت",
                )
                return

            try:
                await status_msg.edit_text("📤 دانلود تکمیل شد! در حال آپلود در فضای ابری...")
            except BadRequest:
                pass

            try:
                s3_url, s3_key = await _upload_file_to_s3(file_path)
            except BaseException:
                await release_cloud_quota(chat_id, file_size_mb)
                raise

            if not s3_url:
                await release_cloud_quota(chat_id, file_size_mb)
                await safe_edit_or_reply(status_msg, "❌ خطا در آپلود به فضای ابری.")
                await log_upload_failed("soundcloud", chat_id)
                return

            await record_cloud_upload(
                chat_id,
                f"{safe_name}.mp3",
                file_size_mb,
                s3_url,
                s3_key=s3_key,
                quota_reserved=True,
            )
            await increment_soundcloud_usage(chat_id)
            await safe_edit_or_reply(
                status_msg,
                f"✅ آهنگ با موفقیت در فضای ابری ذخیره شد:\n\n"
                f"🎧 {title} — {artist}\n"
                f"📉 حجم کسر شده: {file_size_mb} مگابایت\n\n"
                f"🔗 [لینک دانلود]({s3_url})",
                parse_mode="Markdown",
            )
            return

        # Destination: Bale (auto-split >45MB for long DJ mixes & podcasts)
        try:
            await status_msg.edit_text("📤 دانلود تکمیل شد! در حال ارسال فایل صوتی...")
        except BadRequest:
            pass

        async def _on_splitting(size_mb: float):
            try:
                await status_msg.edit_text(
                    f"✂️ حجم فایل صوتی ({size_mb} مگابایت) بالای سقف بله است. در حال تقسیم به پارت‌های قابل پخش..."
                )
            except BadRequest:
                pass

        async def _on_part(idx: int, total: int):
            try:
                await status_msg.edit_text(f"📤 در حال ارسال پارت {idx} از {total}...")
            except BadRequest:
                pass

        caption_extra = "⚠️ نسخه پیش‌نمایش ۳۰ ثانیه‌ای (Go+)" if dl.get("is_preview") else "🎧 SoundCloud"
        await send_media_with_split(
            context.bot,
            chat_id,
            file_path,
            media_type="audio",
            filename=f"{safe_name}.mp3",
            title=title,
            performer=artist,
            caption=f"{title} — {artist}\n{caption_extra}",
            read_timeout=120,
            write_timeout=120,
            connect_timeout=60,
            on_splitting=_on_splitting,
            on_sending_part=_on_part,
        )

        await increment_soundcloud_usage(chat_id)
        try:
            await status_msg.delete()
        except BadRequest:
            pass

        # Offer optional artwork button if artwork exists and token available
        if track_token and dl.get("artwork_url"):
            await context.bot.send_message(
                chat_id=chat_id,
                text="✅ ارسال انجام شد!",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("🖼 دریافت کاور باکیفیت", callback_data=f"sc_cov_{track_token}")]]
                ),
            )

    except SoundCloudTooLargeError as e:
        await safe_edit_or_reply(status_msg, f"❌ {e}")
        await log_upload_failed("soundcloud", chat_id)
    except SoundCloudGeoBlockedError as e:
        await safe_edit_or_reply(status_msg, f"❌ {e}")
        await log_upload_failed("soundcloud", chat_id)
    except SoundCloudRateLimitError:
        await safe_edit_or_reply(
            status_msg,
            "⏳ ساندکلاد موقتاً درخواست‌ها را محدود کرده است. لطفاً یک دقیقه دیگر مجدداً تلاش کنید.",
        )
        await log_upload_failed("soundcloud", chat_id)
    except SoundCloudError as e:
        await safe_edit_or_reply(status_msg, f"❌ {e}")
        await log_upload_failed("soundcloud", chat_id)
    except Exception as e:
        logger.error("SoundCloud single track error | user=%s | err=%s", chat_id, e, exc_info=True)
        await safe_edit_or_reply(status_msg, "❌ خطایی در دانلود یا ارسال این ترک رخ داد.")
        await log_upload_failed("soundcloud", chat_id)
    finally:
        _release_pending(chat_id)
        await remove_file_async(file_path)


async def _bg_download_yt_fallback(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: str,
    track: dict[str, Any],
) -> None:
    """Fallback to YouTube Music when a SoundCloud track is Go+ (30s preview)."""
    title = track.get("title") or ""
    artist = track.get("artist") or ""
    query = f"{artist} {title}".strip()
    status_msg = await context.bot.send_message(
        chat_id=chat_id,
        text=f"🔍 در حال جستجوی نسخه کامل در یوتیوب موزیک...\n🎧 {title}",
    )
    file_path: str | None = None
    try:
        results = await yt_search_music_track(query, limit=5)
        if not results:
            await safe_edit_or_reply(
                status_msg,
                "❌ نسخه کاملی برای این ترک در یوتیوب موزیک پیدا نشد.",
            )
            return

        best = results[0]
        try:
            await status_msg.edit_text("⏳ نسخه کامل پیدا شد! در حال دانلود MP3...")
        except BadRequest:
            pass

        file_path = await async_download_youtube_audio(best["id"])
        if not file_path or not await asyncio.to_thread(os.path.exists, file_path):
            await safe_edit_or_reply(status_msg, "❌ دانلود نسخه کامل ناموفق بود.")
            await log_upload_failed("soundcloud", chat_id)
            return

        safe_name = make_safe_filename(title, artist)
        await send_media_with_split(
            context.bot,
            chat_id,
            file_path,
            media_type="audio",
            filename=f"{safe_name}.mp3",
            title=title or best.get("name") or "Track",
            performer=artist,
            caption=f"🎧 {title} — {artist}\n✅ نسخه کامل (تطبیق‌یافته از یوتیوب موزیک)",
            read_timeout=120,
            write_timeout=120,
            connect_timeout=60,
        )
        await increment_soundcloud_usage(chat_id)
        try:
            await status_msg.delete()
        except BadRequest:
            pass
    except Exception as e:
        logger.error("SoundCloud YT fallback error | user=%s | err=%s", chat_id, e, exc_info=True)
        await safe_edit_or_reply(status_msg, "❌ خطایی در دریافت نسخه کامل رخ داد.")
        await log_upload_failed("soundcloud", chat_id)
    finally:
        _release_pending(chat_id)
        await remove_file_async(file_path)


async def _bg_download_set_zip(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: str,
    set_entry: dict[str, Any],
    *,
    destination: str = "bale",
) -> None:
    set_title = set_entry.get("title") or "SoundCloud_Playlist"
    tracks = set_entry.get("tracks") or []
    cap = min(len(tracks), SOUNDCLOUD_ZIP_MAX_TRACKS)
    status_msg = await context.bot.send_message(
        chat_id=chat_id,
        text=f"📦 در حال آماده‌سازی دانلود یکجای «{set_title}» ({cap} ترک)...",
    )
    work_dir: str | None = None
    try:
        async def _on_progress(done: int, total: int):
            try:
                await status_msg.edit_text(
                    f"⏳ در حال دانلود ترک‌های «{set_title}»...\n"
                    f"پیشرفت: {done} از {total} ترک"
                )
            except BadRequest:
                pass

        res = await async_download_soundcloud_set_zip(
            tracks,
            set_title,
            max_tracks=cap,
            max_part_bytes=_BALE_ZIP_PART_LIMIT_BYTES,
            split_for_bale=(destination != "server"),
            on_progress=_on_progress,
        )
        work_dir = res["work_dir"]
        parts: list[str] = res["parts"]
        archive_basename: str = res["archive_basename"]
        split_method: str = res["split_method"]
        dl_count = res["downloaded_count"]
        skip_count = res["skipped_count"]

        if destination == "server":
            zip_path = parts[0]
            file_size_mb = round((await get_file_size_async(zip_path)) / (1024 * 1024), 2)
            reserved = await reserve_cloud_quota(chat_id, file_size_mb)
            if not reserved:
                avail = await get_available_cloud_mb(chat_id)
                avail_mb = round(avail, 2) if avail and avail > 0 else 0
                await safe_edit_or_reply(
                    status_msg,
                    f"❌ فضای ابری شما کافی نیست!\n"
                    f"حجم فایل ZIP: {file_size_mb} مگابایت\n"
                    f"فضای باقیمانده: {avail_mb} مگابایت",
                )
                return

            try:
                await status_msg.edit_text("📤 فشرده‌سازی انجام شد! در حال آپلود در فضای ابری...")
            except BadRequest:
                pass

            try:
                s3_url, s3_key = await _upload_file_to_s3(zip_path)
            except BaseException:
                await release_cloud_quota(chat_id, file_size_mb)
                raise

            if not s3_url:
                await release_cloud_quota(chat_id, file_size_mb)
                await safe_edit_or_reply(status_msg, "❌ خطا در آپلود فایل ZIP به فضای ابری.")
                await log_upload_failed("soundcloud", chat_id)
                return

            await record_cloud_upload(
                chat_id,
                f"{archive_basename}.zip",
                file_size_mb,
                s3_url,
                s3_key=s3_key,
                quota_reserved=True,
            )
            await increment_soundcloud_usage(chat_id)
            skip_note = f"\n⚠️ {skip_count} ترک قابل دانلود نبود و رد شد." if skip_count else ""
            await safe_edit_or_reply(
                status_msg,
                f"✅ پلی‌لیست/آلبوم در فضای ابری ذخیره شد!\n\n"
                f"💿 {set_title}\n"
                f"🎵 تعداد ترک‌ها: {dl_count}\n"
                f"📉 حجم کسر شده: {file_size_mb} مگابایت{skip_note}\n\n"
                f"🔗 [لینک دانلود ZIP]({s3_url})",
                parse_mode="Markdown",
            )
            return

        # Destination: Bale (send 1 or multiple split ZIP parts)
        total_parts = len(parts)
        for idx, part_path in enumerate(parts, 1):
            try:
                await status_msg.edit_text(
                    f"📤 در حال ارسال فایل ZIP (پارت {idx} از {total_parts})..."
                )
            except BadRequest:
                pass

            disp_name = part_display_filename(
                part_path, archive_basename, idx, total_parts, split_method
            )
            caption = (
                f"📦 {set_title} ({dl_count} ترک)"
                if total_parts == 1
                else f"📦 {set_title} — پارت {idx} از {total_parts}"
            )
            async with bounded_large_upload():
                inp = await load_input_file(part_path, filename=disp_name)
                await context.bot.send_document(
                    chat_id=chat_id,
                    document=inp,
                    caption=caption,
                    read_timeout=180,
                    write_timeout=180,
                    connect_timeout=60,
                )
            if idx < total_parts:
                await asyncio.sleep(1.5)

        await increment_soundcloud_usage(chat_id)
        try:
            await status_msg.delete()
        except BadRequest:
            pass

        summary_parts = [f"✅ دانلود یکجای «{set_title}» تکمیل شد ({dl_count} ترک)."]
        if skip_count:
            summary_parts.append(f"⚠️ {skip_count} ترک در دسترس نبود یا از سقف حجم گذشت.")
        if total_parts > 1:
            summary_parts.append(
                "\n" + format_merge_instructions(archive_basename, total_parts, split_method)
            )
        await context.bot.send_message(
            chat_id=chat_id,
            text="\n".join(summary_parts),
            parse_mode="Markdown" if total_parts > 1 else None,
        )

    except SoundCloudError as e:
        await safe_edit_or_reply(status_msg, f"❌ {e}")
        await log_upload_failed("soundcloud", chat_id)
    except Exception as e:
        logger.error("SoundCloud set ZIP error | user=%s | err=%s", chat_id, e, exc_info=True)
        await safe_edit_or_reply(status_msg, "❌ خطایی در ساخت یا ارسال فایل ZIP پلی‌لیست رخ داد.")
        await log_upload_failed("soundcloud", chat_id)
    finally:
        _release_pending(chat_id)
        if work_dir:
            await asyncio.to_thread(shutil.rmtree, work_dir, True)


# =========================================================
# Entry Points (State & Smart Link)
# =========================================================


async def _present_resolved_set(
    reply_target,
    chat_id: str,
    resolved: dict[str, Any],
    *,
    edit_message=None,
) -> None:
    tracks = resolved.get("tracks") or []
    if not tracks:
        msg = "❌ این پلی‌لیست/آلبوم هیچ ترک قابل نمایشی ندارد."
        if edit_message is not None:
            await safe_edit_or_reply(edit_message, msg)
        else:
            await reply_target.reply_text(msg)
        return

    set_title = resolved.get("title") or "پلی‌لیست ساندکلاد"
    track_tokens = [_store_track(chat_id, tr, album_name=set_title) for tr in tracks]
    set_token = uuid.uuid4().hex[:12]
    set_entry = {
        "chat_id": str(chat_id),
        "id": resolved.get("id") or "",
        "title": set_title,
        "artist": resolved.get("artist") or "ناشناس",
        "url": resolved.get("url") or "",
        "is_album": bool(resolved.get("is_album")),
        "track_count": int(resolved.get("track_count") or len(tracks)),
        "duration_sec": int(resolved.get("duration_sec") or 0),
        "artwork_url": resolved.get("artwork_url"),
        "tracks": tracks,
        "track_tokens": track_tokens,
    }
    _sc_set_cache[set_token] = set_entry

    text, markup = _render_set_detail_page(set_token, set_entry, page=0)
    if edit_message is not None:
        await safe_edit_or_reply(edit_message, text, reply_markup=markup)
    else:
        await reply_target.reply_text(text, reply_markup=markup)


async def run_soundcloud_link(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    url_text: str,
    chat_id: str,
) -> None:
    """Resolve and handle any SoundCloud URL (track, remix, playlist, album, short link)."""
    clean_url = extract_soundcloud_url(url_text)
    if not clean_url:
        await update.message.reply_text(
            "❌ لینک ساندکلاد معتبر نیست.\n"
            "لطفاً لینک مستقیم آهنگ، پلی‌لیست، آلبوم یا لینک کوتاه `on.soundcloud.com` را ارسال کنید."
        )
        return

    if not await check_soundcloud_rate_limit(chat_id):
        await update.message.reply_text(
            "⏳ تعداد درخواست‌های شما در دقیقه به سقف مجاز رسیده است. لطفاً کمی صبر کنید."
        )
        return

    async with user_action_lock(chat_id, "sc_resolve", timeout_sec=20) as acquired:
        if not acquired:
            await update.message.reply_text("⏳ درخواست قبلی ساندکلاد شما در حال پردازش است.")
            return

        status_msg = await update.message.reply_text("🎧 در حال بررسی لینک ساندکلاد...")
        try:
            resolved = await resolve_soundcloud_url(clean_url)
        except SoundCloudNotFoundError as e:
            await safe_edit_or_reply(status_msg, f"❌ {e}")
            return
        except SoundCloudRateLimitError:
            await safe_edit_or_reply(
                status_msg,
                "⏳ ساندکلاد موقتاً درخواست‌ها را محدود کرده است. یک دقیقه دیگر مجدداً تلاش کنید.",
            )
            return
        except Exception as e:
            logger.warning("SoundCloud resolve failed for %s: %s", clean_url, e)
            await safe_edit_or_reply(
                status_msg,
                "❌ دریافت اطلاعات این لینک از ساندکلاد ناموفق بود. لطفاً لینک را بررسی کنید.",
            )
            return

        kind = resolved.get("kind")
        if kind == "playlist":
            await _present_resolved_set(
                update.message, chat_id, resolved, edit_message=status_msg
            )
            return

        # Single track
        if resolved.get("is_blocked"):
            await safe_edit_or_reply(
                status_msg,
                "❌ این ترک در منطقه سرور مسدود (Geo-blocked) است و قابل دانلود نیست.",
            )
            return

        tok = _store_track(chat_id, resolved)
        info_text = _format_track_info(resolved)

        # Go+ 30s preview -> warn and offer Preview OR full YouTube Music match
        if resolved.get("is_preview"):
            buttons = [
                [
                    InlineKeyboardButton(
                        "🔍 دانلود نسخه کامل (یوتیوب موزیک)",
                        callback_data=f"sc_yt_{tok}",
                    )
                ],
                [
                    InlineKeyboardButton(
                        "🎵 دانلود پیش‌نمایش ۳۰ ثانیه‌ای",
                        callback_data=f"sc_dl_b_{tok}",
                    )
                ],
            ]
            if resolved.get("artwork_url"):
                buttons.append(
                    [InlineKeyboardButton("🖼 دریافت کاور باکیفیت", callback_data=f"sc_cov_{tok}")]
                )
            await safe_edit_or_reply(
                status_msg, info_text, reply_markup=InlineKeyboardMarkup(buttons)
            )
            return

        # If S3 cloud is enabled, let user pick destination cleanly
        if is_s3_enabled():
            buttons = [
                [
                    InlineKeyboardButton("📱 ارسال در بله (MP3)", callback_data=f"sc_dl_b_{tok}"),
                    InlineKeyboardButton("☁️ ذخیره در فضای ابری", callback_data=f"sc_dl_s_{tok}"),
                ]
            ]
            if resolved.get("artwork_url"):
                buttons.append(
                    [InlineKeyboardButton("🖼 دریافت کاور باکیفیت", callback_data=f"sc_cov_{tok}")]
                )
            await safe_edit_or_reply(
                status_msg,
                info_text + "\n\nمحل دریافت فایل را انتخاب کنید 👇",
                reply_markup=InlineKeyboardMarkup(buttons),
            )
            return

        # Direct Bale download for normal track link
        if not await _check_sc_daily_limit(update.message, chat_id):
            try:
                await status_msg.delete()
            except BadRequest:
                pass
            return

        try:
            await status_msg.edit_text(info_text)
        except BadRequest:
            pass

        _reserve_pending(chat_id)
        track_task(
            _bg_download_single_track(
                context, chat_id, resolved, destination="bale", track_token=tok
            ),
            name=f"sc_dl_{chat_id}",
        )


async def run_soundcloud_track_search(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    query: str,
    chat_id: str,
    *,
    remix_only: bool = False,
) -> None:
    clean_q = (query or "").strip()
    if not clean_q:
        await update.message.reply_text("❌ لطفاً نام آهنگ یا ریمیکس را وارد کنید.")
        return

    # Convenience: if user pasted a SoundCloud link inside search, handle it smoothly!
    if extract_soundcloud_url(clean_q):
        await run_soundcloud_link(update, context, clean_q, chat_id)
        return

    if not await check_soundcloud_rate_limit(chat_id):
        await update.message.reply_text(
            "⏳ تعداد درخواست‌های شما در دقیقه به سقف مجاز رسیده است. لطفاً کمی صبر کنید."
        )
        return

    async with user_action_lock(chat_id, "sc_search", timeout_sec=15) as acquired:
        if not acquired:
            await update.message.reply_text("⏳ جستجوی قبلی شما هنوز در حال انجام است.")
            return

        status_msg = await update.message.reply_text(f"🔍 در حال جستجوی «{clean_q}» در ساندکلاد...")
        tracks = await search_soundcloud_tracks(clean_q, limit=24, remix_only=remix_only)

    if not tracks:
        await safe_edit_or_reply(
            status_msg,
            f"❌ نتیجه‌ای برای «{clean_q}» در ساندکلاد پیدا نشد.",
        )
        return

    session_token = uuid.uuid4().hex[:12]
    track_tokens = [_store_track(chat_id, tr) for tr in tracks]
    session = {
        "chat_id": str(chat_id),
        "query": clean_q,
        "remix_only": remix_only,
        "items": tracks,
        "track_tokens": track_tokens,
    }
    _sc_search_cache[session_token] = session

    text, markup = _render_track_search_page(session_token, session, page=0)
    await safe_edit_or_reply(status_msg, text, reply_markup=markup)


async def run_soundcloud_set_search(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    query: str,
    chat_id: str,
    *,
    kind_filter: str = "all",
) -> None:
    clean_q = (query or "").strip()
    if not clean_q:
        await update.message.reply_text("❌ لطفاً نام پلی‌لیست یا آلبوم را وارد کنید.")
        return

    if extract_soundcloud_url(clean_q):
        await run_soundcloud_link(update, context, clean_q, chat_id)
        return

    if not await check_soundcloud_rate_limit(chat_id):
        await update.message.reply_text(
            "⏳ تعداد درخواست‌های شما در دقیقه به سقف مجاز رسیده است. لطفاً کمی صبر کنید."
        )
        return

    async with user_action_lock(chat_id, "sc_set_search", timeout_sec=15) as acquired:
        if not acquired:
            await update.message.reply_text("⏳ جستجوی قبلی شما هنوز در حال انجام است.")
            return

        status_msg = await update.message.reply_text(
            f"💿 در حال جستجوی پلی‌لیست و آلبوم برای «{clean_q}»..."
        )
        sets = await search_soundcloud_sets(clean_q, limit=18, kind_filter=kind_filter)

    if not sets:
        await safe_edit_or_reply(
            status_msg,
            f"❌ پلی‌لیست یا آلبومی برای «{clean_q}» در ساندکلاد پیدا نشد.",
        )
        return

    session_token = uuid.uuid4().hex[:12]
    session = {
        "chat_id": str(chat_id),
        "query": clean_q,
        "kind_filter": kind_filter,
        "items": sets,
    }
    _sc_set_search_cache[session_token] = session

    text, markup = _render_set_search_page(session_token, session, page=0)
    await safe_edit_or_reply(status_msg, text, reply_markup=markup)


async def handle_soundcloud_state(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    step: str,
    text: str,
    chat_id: str,
    state_data: dict,
) -> None:
    if step == "waiting_sc_link":
        await run_soundcloud_link(update, context, text, chat_id)
    elif step == "waiting_sc_search_track":
        await run_soundcloud_track_search(update, context, text, chat_id)
    elif step == "waiting_sc_search_set":
        await run_soundcloud_set_search(update, context, text, chat_id)


# =========================================================
# Callback Handler (`^sc_...`)
# =========================================================


async def handle_soundcloud_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    query = update.callback_query
    if not query or not query.message:
        return
    await safe_answer_query(query)

    if not await ensure_membership(update, context):
        return

    data = (query.data or "").strip()
    chat_id = str(query.message.chat_id)

    # 1. Track search pagination: sc_spg_{tok}_{page}
    if data.startswith("sc_spg_"):
        rest = data[len("sc_spg_") :]
        parts = rest.rsplit("_", 1)
        if len(parts) != 2 or not parts[1].isdigit():
            return
        tok, page = parts[0], int(parts[1])
        session = _sc_search_cache.get(tok)
        if not session or str(session.get("chat_id")) != chat_id:
            await query.message.reply_text("❌ نشست جستجو منقضی شده است. لطفاً مجدداً جستجو کنید.")
            return
        text, markup = _render_track_search_page(tok, session, page)
        await safe_edit_or_reply(query.message, text, reply_markup=markup)
        return

    # 2. Track search filter toggle: sc_sflt_{tok}_{all|remix}
    if data.startswith("sc_sflt_"):
        rest = data[len("sc_sflt_") :]
        parts = rest.rsplit("_", 1)
        if len(parts) != 2:
            return
        tok, mode = parts[0], parts[1]
        session = _sc_search_cache.get(tok)
        if not session or str(session.get("chat_id")) != chat_id:
            await query.message.reply_text("❌ نشست جستجو منقضی شده است. لطفاً مجدداً جستجو کنید.")
            return
        want_remix = mode == "remix"
        if bool(session.get("remix_only")) == want_remix:
            return
        if not await check_soundcloud_rate_limit(chat_id):
            await query.message.reply_text("⏳ لطفاً کمی صبر کنید و سپس دوباره تلاش کنید.")
            return
        tracks = await search_soundcloud_tracks(
            session["query"], limit=24, remix_only=want_remix
        )
        if not tracks:
            await query.message.reply_text("❌ نتیجه‌ای با این فیلتر پیدا نشد.")
            return
        session["remix_only"] = want_remix
        session["items"] = tracks
        session["track_tokens"] = [_store_track(chat_id, tr) for tr in tracks]
        _sc_search_cache[tok] = session
        text, markup = _render_track_search_page(tok, session, page=0)
        await safe_edit_or_reply(query.message, text, reply_markup=markup)
        return

    # 3. Set search pagination: sc_sspg_{tok}_{page}
    if data.startswith("sc_sspg_"):
        rest = data[len("sc_sspg_") :]
        parts = rest.rsplit("_", 1)
        if len(parts) != 2 or not parts[1].isdigit():
            return
        tok, page = parts[0], int(parts[1])
        session = _sc_set_search_cache.get(tok)
        if not session or str(session.get("chat_id")) != chat_id:
            await query.message.reply_text("❌ نشست جستجو منقضی شده است. لطفاً مجدداً جستجو کنید.")
            return
        text, markup = _render_set_search_page(tok, session, page)
        await safe_edit_or_reply(query.message, text, reply_markup=markup)
        return

    # 4. Set search filter toggle: sc_ssflt_{tok}_{all|album|playlist}
    if data.startswith("sc_ssflt_"):
        rest = data[len("sc_ssflt_") :]
        parts = rest.rsplit("_", 1)
        if len(parts) != 2:
            return
        tok, kind_filter = parts[0], parts[1]
        session = _sc_set_search_cache.get(tok)
        if not session or str(session.get("chat_id")) != chat_id:
            await query.message.reply_text("❌ نشست جستجو منقضی شده است. لطفاً مجدداً جستجو کنید.")
            return
        if session.get("kind_filter") == kind_filter:
            return
        if not await check_soundcloud_rate_limit(chat_id):
            await query.message.reply_text("⏳ لطفاً کمی صبر کنید و سپس دوباره تلاش کنید.")
            return
        sets = await search_soundcloud_sets(
            session["query"], limit=18, kind_filter=kind_filter
        )
        if not sets:
            await query.message.reply_text("❌ موردی با این فیلتر پیدا نشد.")
            return
        session["kind_filter"] = kind_filter
        session["items"] = sets
        _sc_set_search_cache[tok] = session
        text, markup = _render_set_search_page(tok, session, page=0)
        await safe_edit_or_reply(query.message, text, reply_markup=markup)
        return

    # 5. Open a playlist/album from set search: sc_set_{session_tok}_{idx}
    if data.startswith("sc_set_"):
        rest = data[len("sc_set_") :]
        parts = rest.rsplit("_", 1)
        if len(parts) != 2 or not parts[1].isdigit():
            return
        tok, idx = parts[0], int(parts[1])
        session = _sc_set_search_cache.get(tok)
        if not session or str(session.get("chat_id")) != chat_id:
            await query.message.reply_text("❌ نشست منقضی شده است. لطفاً مجدداً جستجو کنید.")
            return
        items = session.get("items") or []
        if idx < 0 or idx >= len(items):
            return
        chosen = items[idx]
        target = chosen.get("id") or chosen.get("url")
        if not target:
            return
        loading = await query.message.reply_text(
            f"⏳ در حال دریافت لیست ترک‌های «{chosen.get('title', '')}»..."
        )
        try:
            detail = await get_soundcloud_set_detail(str(target))
            await _present_resolved_set(query.message, chat_id, detail, edit_message=loading)
        except SoundCloudError as e:
            await safe_edit_or_reply(loading, f"❌ {e}")
        except Exception as e:
            logger.warning("Open SoundCloud set error: %s", e)
            await safe_edit_or_reply(loading, "❌ خطا در دریافت لیست ترک‌های این پلی‌لیست/آلبوم.")
        return

    # 6. Opened set pagination: sc_setpg_{set_tok}_{page}
    if data.startswith("sc_setpg_"):
        rest = data[len("sc_setpg_") :]
        parts = rest.rsplit("_", 1)
        if len(parts) != 2 or not parts[1].isdigit():
            return
        set_tok, page = parts[0], int(parts[1])
        set_entry = _sc_set_cache.get(set_tok)
        if not set_entry or str(set_entry.get("chat_id")) != chat_id:
            await query.message.reply_text("❌ نشست پلی‌لیست منقضی شده است. لطفاً لینک را مجدداً ارسال کنید.")
            return
        text, markup = _render_set_detail_page(set_tok, set_entry, page)
        await safe_edit_or_reply(query.message, text, reply_markup=markup)
        return

    # 7. High-res artwork download: sc_cov_set_{set_tok} or sc_cov_{track_tok}
    if data.startswith("sc_cov_"):
        if data.startswith("sc_cov_set_"):
            set_tok = data[len("sc_cov_set_") :]
            entry = _sc_set_cache.get(set_tok)
        else:
            tr_tok = data[len("sc_cov_") :]
            entry = _sc_track_cache.get(tr_tok)
        if not entry or str(entry.get("chat_id")) != chat_id:
            await query.message.reply_text("❌ نشست منقضی شده است.")
            return
        art_url = entry.get("artwork_url")
        if not art_url:
            await query.message.reply_text("❌ کاور برای این مورد موجود نیست.")
            return
        art_bytes = await async_download_soundcloud_artwork(art_url)
        if not art_bytes:
            await query.message.reply_text("❌ دریافت تصویر کاور ناموفق بود.")
            return
        safe_name = make_safe_filename(entry.get("title") or "cover", max_len=40)
        await context.bot.send_photo(
            chat_id=chat_id,
            photo=InputFile(io.BytesIO(art_bytes), filename=f"{safe_name}.jpg"),
            caption=f"🖼 کاور: {entry.get('title', '')} — {entry.get('artist', '')}",
        )
        return

    # 8. Go+ YouTube Music full-track fallback: sc_yt_{tok}
    if data.startswith("sc_yt_"):
        tok = data[len("sc_yt_") :]
        track = _sc_track_cache.get(tok)
        if not track or str(track.get("chat_id")) != chat_id:
            await query.message.reply_text("❌ نشست منقضی شده است. لطفاً مجدداً اقدام کنید.")
            return
        async with user_action_lock(chat_id, "sc_dl", timeout_sec=10) as acquired:
            if not acquired:
                await query.message.reply_text("⏳ درخواست دانلود قبلی شما در حال ثبت است.")
                return
            if not await _check_sc_daily_limit(query.message, chat_id):
                return
            _reserve_pending(chat_id)
            track_task(
                _bg_download_yt_fallback(context, chat_id, track),
                name=f"sc_yt_fb_{chat_id}",
            )
        return

    # 9. Batch playlist/album ZIP download: sc_setzip_{set_tok} / sc_setzdest_{b|s}_{set_tok}
    if data.startswith("sc_setzip_") or data.startswith("sc_setzdest_"):
        if data.startswith("sc_setzdest_"):
            rest = data[len("sc_setzdest_") :]
            dest_flag, set_tok = rest.split("_", 1)
            destination = "server" if dest_flag == "s" else "bale"
        else:
            set_tok = data[len("sc_setzip_") :]
            destination = None

        set_entry = _sc_set_cache.get(set_tok)
        if not set_entry or str(set_entry.get("chat_id")) != chat_id:
            await query.message.reply_text("❌ نشست پلی‌لیست منقضی شده است. لطفاً لینک را مجدداً ارسال کنید.")
            return

        if destination is None and is_s3_enabled():
            await query.message.reply_text(
                f"📦 محل دریافت فایل ZIP «{set_entry['title']}» را انتخاب کنید:",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "📱 ارسال در بله", callback_data=f"sc_setzdest_b_{set_tok}"
                            ),
                            InlineKeyboardButton(
                                "☁️ ذخیره در فضای ابری", callback_data=f"sc_setzdest_s_{set_tok}"
                            ),
                        ]
                    ]
                ),
            )
            return

        final_dest = destination or "bale"
        async with user_action_lock(chat_id, "sc_setzip", timeout_sec=15) as acquired:
            if not acquired:
                await query.message.reply_text("⏳ درخواست دانلود یکجای قبلی شما در حال ثبت است.")
                return
            if not await _check_sc_daily_limit(query.message, chat_id):
                return
            _reserve_pending(chat_id)
            track_task(
                _bg_download_set_zip(context, chat_id, set_entry, destination=final_dest),
                name=f"sc_setzip_{chat_id}",
            )
        return

    # 10. Single track download: sc_dl_{tok} | sc_dl_b_{tok} | sc_dl_s_{tok}
    if data.startswith("sc_dl_"):
        rest = data[len("sc_dl_") :]
        if rest.startswith("b_"):
            destination = "bale"
            tok = rest[2:]
            explicit_dest = True
        elif rest.startswith("s_"):
            destination = "server"
            tok = rest[2:]
            explicit_dest = True
        else:
            destination = "bale"
            tok = rest
            explicit_dest = False

        track = _sc_track_cache.get(tok)
        if not track or str(track.get("chat_id")) != chat_id:
            await query.message.reply_text("❌ نشست دانلود منقضی شده است. لطفاً مجدداً جستجو یا لینک ارسال کنید.")
            return

        # If track is Go+ preview and user clicked generic button from search/playlist, warn first
        if not explicit_dest and track.get("is_preview"):
            buttons = [
                [
                    InlineKeyboardButton(
                        "🔍 دانلود نسخه کامل (یوتیوب موزیک)",
                        callback_data=f"sc_yt_{tok}",
                    )
                ],
                [
                    InlineKeyboardButton(
                        "🎵 دانلود پیش‌نمایش ۳۰ ثانیه‌ای",
                        callback_data=f"sc_dl_b_{tok}",
                    )
                ],
            ]
            if track.get("artwork_url"):
                buttons.append(
                    [InlineKeyboardButton("🖼 دریافت کاور باکیفیت", callback_data=f"sc_cov_{tok}")]
                )
            await query.message.reply_text(
                _format_track_info(track),
                reply_markup=InlineKeyboardMarkup(buttons),
            )
            return

        # If S3 enabled and destination not chosen yet, ask Bale vs Cloud
        if not explicit_dest and is_s3_enabled():
            buttons = [
                [
                    InlineKeyboardButton("📱 ارسال در بله (MP3)", callback_data=f"sc_dl_b_{tok}"),
                    InlineKeyboardButton("☁️ ذخیره در فضای ابری", callback_data=f"sc_dl_s_{tok}"),
                ]
            ]
            if track.get("artwork_url"):
                buttons.append(
                    [InlineKeyboardButton("🖼 دریافت کاور باکیفیت", callback_data=f"sc_cov_{tok}")]
                )
            await query.message.reply_text(
                _format_track_info(track) + "\n\nمحل دریافت فایل را انتخاب کنید 👇",
                reply_markup=InlineKeyboardMarkup(buttons),
            )
            return

        async with user_action_lock(chat_id, "sc_dl", timeout_sec=10) as acquired:
            if not acquired:
                await query.message.reply_text("⏳ درخواست دانلود قبلی شما در حال ثبت است.")
                return
            if not await _check_sc_daily_limit(query.message, chat_id):
                return
            _reserve_pending(chat_id)
            track_task(
                _bg_download_single_track(
                    context, chat_id, track, destination=destination, track_token=tok
                ),
                name=f"sc_dl_{chat_id}",
            )
