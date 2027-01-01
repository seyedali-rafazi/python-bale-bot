# handlers/states/state_spotify.py
"""
High-scale Telegram/Bale state & callback handlers for standalone Spotify menu:
- Direct link download (tracks, albums, playlists, `spotify.link`, `spoti.fi`, `spotify:` URIs)
- Dedicated track search with pagination & one-click queued download
- Dedicated playlist search with pagination, tracklist browsing, single-track & batch ZIP download
- Bounded FIFO download queue with live queue position feedback
- High-res artwork download button
- Long/large audio auto-splitting for Bale 50MB limit + optional S3 cloud upload
- Strict daily quota (with pending reservation) + per-user sliding rate limiting + action locks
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
    get_spotify_usage,
    increment_spotify_usage,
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
from services.rate_limiter import user_action_lock
from services.spotify import (
    SPOTIFY_ZIP_MAX_TRACKS,
    SpotifyAudioMatchError,
    SpotifyError,
    SpotifyNotFoundError,
    SpotifyQueueFullError,
    SpotifyRateLimitError,
    SpotifyTooLargeError,
    async_download_spotify_artwork,
    async_download_spotify_set_zip,
    async_download_spotify_track,
    check_spotify_rate_limit,
    extract_spotify_url,
    format_duration,
    get_spotify_playlist_detail,
    get_spotify_queue_snapshot,
    make_safe_filename,
    resolve_spotify_url,
    search_spotify_playlists,
    search_spotify_tracks,
)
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
_PLAYLISTS_PAGE_SIZE = 6
_MAX_BTN_LABEL = 52
_BALE_ZIP_PART_LIMIT_BYTES = 45 * 1024 * 1024

# Bounded LRU+TTL caches for callback tokens (safe under high concurrency)
_sp_track_cache = StateCache(max_capacity=4000, default_ttl=3600.0)
_sp_track_search_cache = StateCache(max_capacity=2000, default_ttl=1800.0)
_sp_playlist_cache = StateCache(max_capacity=2000, default_ttl=3600.0)
_sp_playlist_search_cache = StateCache(max_capacity=2000, default_ttl=1800.0)
_pending_sp_ops: dict[str, int] = {}


# =========================================================
# Quota & Pending Tracking
# =========================================================


async def _check_sp_daily_limit(reply_target, user_id: str) -> bool:
    vip, used = await asyncio.gather(
        is_vip(user_id),
        get_spotify_usage(user_id),
    )
    max_allowed = get_limit("spotify_usage", int(bool(vip)))
    pending = _pending_sp_ops.get(str(user_id), 0)
    if used + pending >= max_allowed:
        await reply_target.reply_text(
            f"❌ محدودیت دانلود روزانه اسپاتیفای شما ({max_allowed} بار موفق) به پایان رسیده است.\n"
            "برای افزایش محدودیت، اشتراک VIP تهیه کنید."
        )
        return False
    return True


def _inc_pending(user_id: str) -> None:
    uid = str(user_id)
    _pending_sp_ops[uid] = _pending_sp_ops.get(uid, 0) + 1


def _dec_pending(user_id: str) -> None:
    uid = str(user_id)
    val = _pending_sp_ops.get(uid, 0) - 1
    if val <= 0:
        _pending_sp_ops.pop(uid, None)
    else:
        _pending_sp_ops[uid] = val


def _truncate_label(text: str, max_len: int = _MAX_BTN_LABEL) -> str:
    clean = " ".join((text or "").split())
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 1].rstrip() + "…"


def _store_track(track: dict[str, Any]) -> str:
    tok = uuid.uuid4().hex[:10]
    _sp_track_cache[tok] = track
    return tok


def _store_playlist(playlist: dict[str, Any]) -> str:
    tok = uuid.uuid4().hex[:10]
    _sp_playlist_cache[tok] = playlist
    return tok


# =========================================================
# Card & Keyboard Builders
# =========================================================


def _build_track_card(track: dict[str, Any], tok: str) -> tuple[str, InlineKeyboardMarkup]:
    title = str(track.get("title") or "بدون عنوان")
    artist = str(track.get("artist") or "Unknown Artist")
    album = str(track.get("album") or "").strip()
    year = str(track.get("year") or "").strip()
    dur = format_duration(track.get("duration_sec"))
    explicit_tag = " [E]" if track.get("explicit") else ""
    source_line = (
        "🟢 منبع اطلاعات: اسپاتیفای"
        if track.get("source") == "spotify"
        else "🎵 منبع جستجو: YouTube Music (جایگزین بدون API)"
    )

    lines = [
        f"🎵 {title}{explicit_tag}",
        f"🎤 هنرمند: {artist}",
    ]
    if album:
        lines.append(f"💿 آلبوم: {album}" + (f" ({year})" if year else ""))
    elif year:
        lines.append(f"📅 سال: {year}")
    if track.get("duration_sec"):
        lines.append(f"⏱ مدت‌زمان: {dur}")
    lines.append(source_line)

    snap = get_spotify_queue_snapshot()
    if snap["waiting"] > 0 or snap["active"] >= snap["max_concurrent"]:
        lines.append(
            f"⏳ وضعیت صف: {snap['active']}/{snap['max_concurrent']} فعال | {snap['waiting']} در انتظار"
        )

    rows: list[list[InlineKeyboardButton]] = []
    if is_s3_enabled():
        rows.append(
            [
                InlineKeyboardButton("📱 ارسال در بله", callback_data=f"sp_dl_b_{tok}"),
                InlineKeyboardButton("☁️ ذخیره در فضای ابری", callback_data=f"sp_dl_s_{tok}"),
            ]
        )
    else:
        rows.append([InlineKeyboardButton("⬇️ دانلود MP3", callback_data=f"sp_dl_b_{tok}")])

    if track.get("artwork_url"):
        rows.append([InlineKeyboardButton("🖼 دریافت کاور اصلی", callback_data=f"sp_cov_{tok}")])

    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _render_track_search_page(
    search_tok: str,
    page: int = 0,
) -> tuple[str, InlineKeyboardMarkup]:
    entry = _sp_track_search_cache.get(search_tok)
    if not entry:
        return "⚠️ نتایج جستجو منقضی شده‌اند. لطفاً دوباره جستجو کنید.", InlineKeyboardMarkup([])

    query = str(entry.get("query") or "")
    items: list[dict[str, Any]] = entry.get("items") or []
    mode = str(entry.get("mode") or "fallback")
    total = len(items)
    total_pages = max(1, (total + _TRACKS_PAGE_SIZE - 1) // _TRACKS_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))

    start = page * _TRACKS_PAGE_SIZE
    slice_items = items[start : start + _TRACKS_PAGE_SIZE]
    mode_label = "اسپاتیفای" if mode == "spotify_api" else "جستجوی هوشمند موسیقی"

    text = (
        f"🔍 نتایج جستجوی آهنگ برای «{query}»\n"
        f"📚 منبع: {mode_label} | تعداد: {total} | صفحه {page + 1} از {total_pages}\n\n"
        "روی آهنگ مورد نظر بزنید 👇"
    )

    rows: list[list[InlineKeyboardButton]] = []
    for idx, tr in enumerate(slice_items, start=start + 1):
        tok = tr.get("_tok")
        if not tok:
            tok = _store_track(tr)
            tr["_tok"] = tok
        dur = format_duration(tr.get("duration_sec")) if tr.get("duration_sec") else ""
        artist = str(tr.get("artist") or "")
        title = str(tr.get("title") or "بدون عنوان")
        label = f"{idx}. {title}"
        if artist and artist != "Unknown Artist":
            label += f" — {artist}"
        if dur:
            label += f" ({dur})"
        rows.append([InlineKeyboardButton(_truncate_label(label), callback_data=f"sp_dl_{tok}")])

    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️ قبلی", callback_data=f"sp_stpg_{search_tok}_{page - 1}"))
    if page + 1 < total_pages:
        nav.append(InlineKeyboardButton("بعدی ▶️", callback_data=f"sp_stpg_{search_tok}_{page + 1}"))
    if nav:
        rows.append(nav)

    return text, InlineKeyboardMarkup(rows)


def _render_playlist_search_page(
    search_tok: str,
    page: int = 0,
) -> tuple[str, InlineKeyboardMarkup]:
    entry = _sp_playlist_search_cache.get(search_tok)
    if not entry:
        return "⚠️ نتایج جستجو منقضی شده‌اند. لطفاً دوباره جستجو کنید.", InlineKeyboardMarkup([])

    query = str(entry.get("query") or "")
    items: list[dict[str, Any]] = entry.get("items") or []
    mode = str(entry.get("mode") or "fallback")
    total = len(items)
    total_pages = max(1, (total + _PLAYLISTS_PAGE_SIZE - 1) // _PLAYLISTS_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))

    start = page * _PLAYLISTS_PAGE_SIZE
    slice_items = items[start : start + _PLAYLISTS_PAGE_SIZE]
    mode_label = "اسپاتیفای" if mode == "spotify_api" else "جستجوی هوشمند پلی‌لیست"

    text = (
        f"🎧 نتایج جستجوی پلی‌لیست برای «{query}»\n"
        f"📚 منبع: {mode_label} | تعداد: {total} | صفحه {page + 1} از {total_pages}\n\n"
        "برای دیدن لیست آهنگ‌ها و دانلود تکی یا ZIP انتخاب کنید 👇"
    )

    rows: list[list[InlineKeyboardButton]] = []
    for idx, pl in enumerate(slice_items, start=start + 1):
        ptok = pl.get("_ptok")
        if not ptok:
            ptok = _store_playlist(pl)
            pl["_ptok"] = ptok
        title = str(pl.get("title") or "پلی‌لیست")
        cnt = int(pl.get("track_count") or 0)
        suffix = f" ({cnt} آهنگ)" if cnt > 0 else ""
        rows.append([InlineKeyboardButton(_truncate_label(f"{idx}. {title}{suffix}"), callback_data=f"sp_pl_{ptok}")])

    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️ قبلی", callback_data=f"sp_sppg_{search_tok}_{page - 1}"))
    if page + 1 < total_pages:
        nav.append(InlineKeyboardButton("بعدی ▶️", callback_data=f"sp_sppg_{search_tok}_{page + 1}"))
    if nav:
        rows.append(nav)

    return text, InlineKeyboardMarkup(rows)


def _render_playlist_detail_page(
    pl_tok: str,
    page: int = 0,
) -> tuple[str, InlineKeyboardMarkup]:
    pl = _sp_playlist_cache.get(pl_tok)
    if not pl:
        return "⚠️ اطلاعات پلی‌لیست/آلبوم منقضی شده است. لطفاً دوباره ارسال کنید.", InlineKeyboardMarkup([])

    tracks: list[dict[str, Any]] = pl.get("tracks") or []
    total = len(tracks)
    total_pages = max(1, (total + _TRACKS_PAGE_SIZE - 1) // _TRACKS_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))

    start = page * _TRACKS_PAGE_SIZE
    slice_items = tracks[start : start + _TRACKS_PAGE_SIZE]
    kind_label = "💿 آلبوم" if pl.get("kind") == "album" else "🎧 پلی‌لیست"
    title = str(pl.get("title") or "بدون عنوان")
    owner = str(pl.get("owner") or "").strip()
    reported_total = int(pl.get("track_count") or total)

    lines = [f"{kind_label}: {title}"]
    if owner:
        lines.append(f"👤 سازنده/هنرمند: {owner}")
    lines.append(
        f"🎵 تعداد ترک‌ها: {reported_total}"
        + (f" (نمایش {total} ترک)" if total < reported_total else "")
        + f" | صفحه {page + 1} از {total_pages}"
    )
    if pl.get("embed_truncated"):
        lines.append("ℹ️ در حالت بدون کلید API حداکثر ۱۰۰ ترک اول نمایش داده می‌شود.")

    rows: list[list[InlineKeyboardButton]] = []
    if tracks:
        zip_count = min(total, SPOTIFY_ZIP_MAX_TRACKS)
        rows.append(
            [
                InlineKeyboardButton(
                    f"📦 دانلود یکجا ZIP ({zip_count} آهنگ)",
                    callback_data=f"sp_plzip_{pl_tok}",
                )
            ]
        )
    if pl.get("artwork_url"):
        rows.append([InlineKeyboardButton("🖼 دریافت کاور اصلی", callback_data=f"sp_cov_pl_{pl_tok}")])

    for idx, tr in enumerate(slice_items, start=start + 1):
        tok = tr.get("_tok")
        if not tok:
            tok = _store_track(tr)
            tr["_tok"] = tok
        dur = format_duration(tr.get("duration_sec")) if tr.get("duration_sec") else ""
        t_title = str(tr.get("title") or "بدون عنوان")
        label = f"{idx}. {t_title}"
        if dur:
            label += f" ({dur})"
        rows.append([InlineKeyboardButton(_truncate_label(label), callback_data=f"sp_dl_{tok}")])

    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️ قبلی", callback_data=f"sp_plpg_{pl_tok}_{page - 1}"))
    if page + 1 < total_pages:
        nav.append(InlineKeyboardButton("بعدی ▶️", callback_data=f"sp_plpg_{pl_tok}_{page + 1}"))
    if nav:
        rows.append(nav)

    return "\n".join(lines), InlineKeyboardMarkup(rows)


# =========================================================
# Background Workers (Queue-Aware)
# =========================================================


async def _upload_single_to_s3(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: str,
    status_msg,
    file_path: str,
    safe_name: str,
    file_size_bytes: int,
    title: str,
    performer: str,
) -> bool:
    file_size_mb = file_size_bytes / (1024 * 1024)
    avail_mb = await get_available_cloud_mb(chat_id)
    if avail_mb < file_size_mb:
        await safe_edit_or_reply(
            status_msg,
            f"❌ فضای ابری کافی نیست.\nحجم فایل: {file_size_mb:.2f} MB | فضای خالی: {avail_mb:.2f} MB",
        )
        return False

    reserved = await reserve_cloud_quota(chat_id, file_size_mb)
    if not reserved:
        await safe_edit_or_reply(status_msg, "❌ فضای ابری کافی نیست یا در حال پردازش است.")
        return False

    s3_key = f"users/{chat_id}/spotify/{uuid.uuid4().hex[:8]}_{safe_name}.mp3"
    s3_url = None
    try:
        await safe_edit_or_reply(status_msg, "☁️ در حال آپلود در فضای ابری...")
        if async_upload_to_s3_with_key is not None:
            s3_url = await async_upload_to_s3_with_key(file_path, s3_key)
        elif upload_to_s3_with_key is not None:
            s3_url = await asyncio.to_thread(upload_to_s3_with_key, file_path, s3_key)
        elif upload_to_s3 is not None:
            s3_url = await asyncio.to_thread(upload_to_s3, file_path, s3_key)

        if not s3_url:
            await release_cloud_quota(chat_id, file_size_mb)
            await safe_edit_or_reply(status_msg, "❌ آپلود در فضای ابری ناموفق بود.")
            await log_upload_failed("spotify", chat_id)
            return False

        await record_cloud_upload(
            user_id=chat_id,
            file_name=f"{safe_name}.mp3",
            file_size_mb=file_size_mb,
            s3_url=s3_url,
            s3_key=s3_key,
        )
        await safe_edit_or_reply(
            status_msg,
            f"✅ فایل با موفقیت در فضای ابری ذخیره شد!\n"
            f"🎵 {title} — {performer}\n"
            f"💾 حجم: {file_size_mb:.2f} MB\n"
            f"🔗 {s3_url}",
        )
        return True
    except Exception as exc:
        await release_cloud_quota(chat_id, file_size_mb)
        logger.warning("Spotify S3 upload failed: %s", exc)
        await safe_edit_or_reply(status_msg, "❌ خطا در آپلود به فضای ابری.")
        await log_upload_failed("spotify", chat_id)
        return False


async def _run_track_download_job(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: str,
    track: dict[str, Any],
    destination: str = "bale",
) -> None:
    title = str(track.get("title") or "بدون عنوان")
    performer = str(track.get("artist") or "Unknown Artist")
    safe_name = make_safe_filename(title, performer)
    status_msg = await context.bot.send_message(
        chat_id=chat_id,
        text="⏳ در حال آماده‌سازی دانلود از اسپاتیفای...",
    )
    _inc_pending(chat_id)
    file_path: str | None = None
    succeeded = False

    async def _on_queued(pos: int, max_c: int) -> None:
        try:
            await context.bot.edit_message_text(
                chat_id=chat_id,
                message_id=status_msg.message_id,
                text=(
                    f"⏳ درخواست شما در صف دانلود قرار گرفت.\n"
                    f"🔢 جایگاه در صف: {pos}\n"
                    f"⚡ حداکثر دانلود همزمان سرور: {max_c}\n"
                    "به‌محض رسیدن نوبت، دانلود شروع می‌شود..."
                ),
            )
        except BadRequest:
            pass

    async def _on_started() -> None:
        try:
            await context.bot.edit_message_text(
                chat_id=chat_id,
                message_id=status_msg.message_id,
                text="⬇️ نوبت شما رسید! در حال تطبیق و دانلود آهنگ...",
            )
        except BadRequest:
            pass

    try:
        file_path, enriched = await async_download_spotify_track(
            track,
            on_queued=_on_queued,
            on_started=_on_started,
        )
        fsize = await get_file_size_async(file_path)
        if fsize <= 0:
            await safe_edit_or_reply(status_msg, "❌ فایل دانلود شده خالی یا خراب بود.")
            await log_upload_failed("spotify", chat_id)
            return

        if destination == "s3" and is_s3_enabled():
            succeeded = await _upload_single_to_s3(
                context,
                chat_id,
                status_msg,
                file_path,
                safe_name,
                fsize,
                title,
                performer,
            )
        else:
            caption = f"🟢 {title}\n🎤 {performer}"

            async def _on_splitting(size_mb: float) -> None:
                try:
                    await context.bot.edit_message_text(
                        chat_id=chat_id,
                        message_id=status_msg.message_id,
                        text=f"✂️ حجم فایل صوتی ({size_mb} مگابایت) بالای سقف بله است. در حال تقسیم به پارت‌های قابل پخش...",
                    )
                except BadRequest:
                    pass

            async def _on_sending_part(idx: int, total: int) -> None:
                try:
                    await context.bot.edit_message_text(
                        chat_id=chat_id,
                        message_id=status_msg.message_id,
                        text=f"📤 در حال ارسال پارت {idx} از {total}...",
                    )
                except BadRequest:
                    pass

            await send_media_with_split(
                bot=context.bot,
                chat_id=chat_id,
                file_path=file_path,
                media_type="audio",
                caption=caption,
                title=title,
                performer=performer if performer != "Unknown Artist" else None,
                filename=f"{safe_name}.mp3",
                on_splitting=_on_splitting,
                on_sending_part=_on_sending_part,
            )
            try:
                await status_msg.delete()
            except Exception:
                pass
            succeeded = True

        if succeeded:
            await increment_spotify_usage(chat_id)
    except SpotifyQueueFullError as exc:
        await safe_edit_or_reply(status_msg, f"⏳ {exc}")
        await log_upload_failed("spotify", chat_id)
    except (SpotifyNotFoundError, SpotifyTooLargeError, SpotifyAudioMatchError, SpotifyRateLimitError) as exc:
        await safe_edit_or_reply(status_msg, f"❌ {exc}")
        await log_upload_failed("spotify", chat_id)
    except SpotifyError as exc:
        await safe_edit_or_reply(status_msg, f"❌ {exc}")
        await log_upload_failed("spotify", chat_id)
    except Exception as exc:
        logger.exception("Spotify download task failed for %s: %s", chat_id, exc)
        await safe_edit_or_reply(status_msg, "❌ خطای غیرمنتظره در دانلود آهنگ. لطفاً دوباره تلاش کنید.")
        await log_upload_failed("spotify", chat_id)
    finally:
        _dec_pending(chat_id)
        if file_path:
            await remove_file_async(file_path)


async def _run_playlist_zip_job(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: str,
    collection: dict[str, Any],
    destination: str = "bale",
) -> None:
    title = str(collection.get("title") or "Spotify Playlist")
    status_msg = await context.bot.send_message(
        chat_id=chat_id,
        text=f"📦 آماده‌سازی دانلود یکجا برای «{title}»...\n(حداکثر {SPOTIFY_ZIP_MAX_TRACKS} آهنگ در هر ZIP)",
    )
    _inc_pending(chat_id)
    temp_dir: str | None = None
    last_progress_edit = 0.0

    async def _progress(done: int, failed: int, total: int) -> None:
        nonlocal last_progress_edit
        now = asyncio.get_running_loop().time()
        if done + failed < total and now - last_progress_edit < 3.5:
            return
        last_progress_edit = now
        try:
            await context.bot.edit_message_text(
                chat_id=chat_id,
                message_id=status_msg.message_id,
                text=(
                    f"📦 در حال دانلود پلی‌لیست «{title}»...\n"
                    f"✅ دانلود شده: {done}/{total}"
                    + (f" | ⚠️ ناموفق: {failed}" if failed else "")
                ),
            )
        except BadRequest:
            pass

    try:
        max_part = None if (destination == "s3" and is_s3_enabled()) else _BALE_ZIP_PART_LIMIT_BYTES
        zip_paths, done, failed, temp_dir, archive_basename, split_method = (
            await async_download_spotify_set_zip(
                collection,
                max_part_bytes=max_part,
                progress_cb=_progress,
            )
        )

        if destination == "s3" and is_s3_enabled() and len(zip_paths) == 1:
            zpath = zip_paths[0]
            fsize = await get_file_size_async(zpath)
            fsize_mb = fsize / (1024 * 1024)
            avail_mb = await get_available_cloud_mb(chat_id)
            if avail_mb < fsize_mb:
                await safe_edit_or_reply(
                    status_msg,
                    f"❌ فضای ابری کافی نیست.\nحجم ZIP: {fsize_mb:.2f} MB | فضای خالی: {avail_mb:.2f} MB",
                )
                return
            if not await reserve_cloud_quota(chat_id, fsize_mb):
                await safe_edit_or_reply(status_msg, "❌ فضای ابری کافی نیست.")
                return
            s3_key = f"users/{chat_id}/spotify/{uuid.uuid4().hex[:8]}_{archive_basename}.zip"
            try:
                s3_url = None
                if async_upload_to_s3_with_key is not None:
                    s3_url = await async_upload_to_s3_with_key(zpath, s3_key)
                elif upload_to_s3_with_key is not None:
                    s3_url = await asyncio.to_thread(upload_to_s3_with_key, zpath, s3_key)
                if not s3_url:
                    await release_cloud_quota(chat_id, fsize_mb)
                    await safe_edit_or_reply(status_msg, "❌ آپلود ZIP در فضای ابری ناموفق بود.")
                    return
                await record_cloud_upload(
                    user_id=chat_id,
                    file_name=f"{archive_basename}.zip",
                    file_size_mb=fsize_mb,
                    s3_url=s3_url,
                    s3_key=s3_key,
                )
                await safe_edit_or_reply(
                    status_msg,
                    f"✅ فایل ZIP پلی‌لیست ذخیره شد!\n"
                    f"📦 {title} ({done} آهنگ"
                    + (f"، {failed} ناموفق" if failed else "")
                    + f")\n💾 حجم: {fsize_mb:.2f} MB\n🔗 {s3_url}",
                )
                await increment_spotify_usage(chat_id)
                return
            except Exception:
                await release_cloud_quota(chat_id, fsize_mb)
                raise

        total_parts = len(zip_paths)
        async with bounded_large_upload():
            for idx, zpath in enumerate(zip_paths, start=1):
                display_name = part_display_filename(archive_basename, idx, total_parts, split_method)
                caption = (
                    f"📦 {title}\n✅ {done} آهنگ"
                    + (f" | ⚠️ {failed} ناموفق" if failed else "")
                )
                if total_parts > 1:
                    caption += f"\n🧩 پارت {idx} از {total_parts}"
                inp = await load_input_file(zpath, filename=display_name)
                await context.bot.send_document(
                    chat_id=chat_id,
                    document=inp,
                    filename=display_name,
                    caption=caption,
                    read_timeout=180,
                    write_timeout=180,
                )
                if idx < total_parts:
                    await asyncio.sleep(2.0)

        if total_parts > 1:
            await context.bot.send_message(
                chat_id=chat_id,
                text=format_merge_instructions(archive_basename, total_parts, split_method),
            )
        try:
            await status_msg.delete()
        except Exception:
            pass
        await increment_spotify_usage(chat_id)
    except SpotifyQueueFullError as exc:
        await safe_edit_or_reply(status_msg, f"⏳ {exc}")
    except SpotifyError as exc:
        await safe_edit_or_reply(status_msg, f"❌ {exc}")
        await log_upload_failed("spotify", chat_id)
    except Exception as exc:
        logger.exception("Spotify ZIP task failed for %s: %s", chat_id, exc)
        await safe_edit_or_reply(status_msg, "❌ خطا در ساخت یا ارسال فایل ZIP پلی‌لیست.")
        await log_upload_failed("spotify", chat_id)
    finally:
        _dec_pending(chat_id)
        if temp_dir:
            await asyncio.to_thread(shutil.rmtree, temp_dir, True)


# =========================================================
# Public Entrypoints (used by state dispatcher & smart_link)
# =========================================================


async def run_spotify_link(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    raw_text: str,
    chat_id: str,
) -> None:
    if not await check_spotify_rate_limit(chat_id):
        await update.message.reply_text("⏳ تعداد درخواست‌های شما زیاد است. لطفاً چند ثانیه صبر کنید.")
        return

    url = extract_spotify_url(raw_text)
    if not url:
        await update.message.reply_text(
            "❌ لینک معتبر اسپاتیفای یافت نشد.\n"
            "لطفاً لینک آهنگ، آلبوم یا پلی‌لیست (`open.spotify.com/...` یا `spotify.link/...`) ارسال کنید."
        )
        return

    status = await update.message.reply_text("🔎 در حال دریافت اطلاعات از اسپاتیفای...")
    try:
        entity = await resolve_spotify_url(url)
    except SpotifyNotFoundError as exc:
        await safe_edit_or_reply(status, f"❌ {exc}")
        return
    except SpotifyRateLimitError as exc:
        await safe_edit_or_reply(status, f"⏳ {exc}")
        return
    except SpotifyError as exc:
        await safe_edit_or_reply(status, f"❌ {exc}")
        return
    except Exception as exc:
        logger.exception("run_spotify_link error: %s", exc)
        await safe_edit_or_reply(status, "❌ خطا در خواندن اطلاعات اسپاتیفای.")
        return

    if entity.get("kind") == "track":
        tok = _store_track(entity)
        text, kb = _build_track_card(entity, tok)
        await safe_edit_or_reply(status, text, reply_markup=kb)
        return

    ptok = _store_playlist(entity)
    text, kb = _render_playlist_detail_page(ptok, page=0)
    await safe_edit_or_reply(status, text, reply_markup=kb)


async def run_spotify_track_search(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    query: str,
    chat_id: str,
) -> None:
    if not await check_spotify_rate_limit(chat_id):
        await update.message.reply_text("⏳ تعداد درخواست‌های شما زیاد است. لطفاً چند ثانیه صبر کنید.")
        return

    # If user pastes a direct Spotify URL in search box, handle it seamlessly!
    if extract_spotify_url(query):
        await run_spotify_link(update, context, query, chat_id)
        return

    status = await update.message.reply_text(f"🔍 در حال جستجوی آهنگ «{query}»...")
    try:
        items, mode = await search_spotify_tracks(query)
    except SpotifyError as exc:
        await safe_edit_or_reply(status, f"❌ {exc}")
        return
    except Exception as exc:
        logger.exception("run_spotify_track_search error: %s", exc)
        await safe_edit_or_reply(status, "❌ خطا در جستجوی آهنگ.")
        return

    if not items:
        await safe_edit_or_reply(status, "❌ آهنگی با این عبارت پیدا نشد. عبارت دیگری امتحان کنید.")
        return

    search_tok = uuid.uuid4().hex[:10]
    _sp_track_search_cache[search_tok] = {"query": query, "items": items, "mode": mode}
    text, kb = _render_track_search_page(search_tok, page=0)
    await safe_edit_or_reply(status, text, reply_markup=kb)


async def run_spotify_playlist_search(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    query: str,
    chat_id: str,
) -> None:
    if not await check_spotify_rate_limit(chat_id):
        await update.message.reply_text("⏳ تعداد درخواست‌های شما زیاد است. لطفاً چند ثانیه صبر کنید.")
        return

    if extract_spotify_url(query):
        await run_spotify_link(update, context, query, chat_id)
        return

    status = await update.message.reply_text(f"🎧 در حال جستجوی پلی‌لیست «{query}»...")
    try:
        items, mode = await search_spotify_playlists(query)
    except SpotifyError as exc:
        await safe_edit_or_reply(status, f"❌ {exc}")
        return
    except Exception as exc:
        logger.exception("run_spotify_playlist_search error: %s", exc)
        await safe_edit_or_reply(status, "❌ خطا در جستجوی پلی‌لیست.")
        return

    if not items:
        await safe_edit_or_reply(status, "❌ پلی‌لیستی با این عبارت پیدا نشد. عبارت دیگری امتحان کنید.")
        return

    search_tok = uuid.uuid4().hex[:10]
    _sp_playlist_search_cache[search_tok] = {"query": query, "items": items, "mode": mode}
    text, kb = _render_playlist_search_page(search_tok, page=0)
    await safe_edit_or_reply(status, text, reply_markup=kb)


async def handle_spotify_state(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    step: str,
    text: str,
    chat_id: str,
    state_data: dict,
) -> None:
    if not await ensure_membership(update, context):
        return
    if step == "waiting_sp_link":
        await run_spotify_link(update, context, text, chat_id)
    elif step == "waiting_sp_search_track":
        await run_spotify_track_search(update, context, text, chat_id)
    elif step == "waiting_sp_search_playlist":
        await run_spotify_playlist_search(update, context, text, chat_id)


# =========================================================
# Inline Callback Router
# =========================================================


async def handle_spotify_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return
    if not await ensure_membership(update, context):
        return

    data = query.data
    chat_id = str(update.effective_chat.id)

    # 1. Track search pagination: sp_stpg_{tok}_{page}
    if data.startswith("sp_stpg_"):
        await safe_answer_query(query)
        parts = data[len("sp_stpg_") :].rsplit("_", 1)
        if len(parts) != 2 or not parts[1].isdigit():
            return
        text, kb = _render_track_search_page(parts[0], page=int(parts[1]))
        await safe_edit_or_reply(query.message, text, reply_markup=kb)
        return

    # 2. Playlist search pagination: sp_sppg_{tok}_{page}
    if data.startswith("sp_sppg_"):
        await safe_answer_query(query)
        parts = data[len("sp_sppg_") :].rsplit("_", 1)
        if len(parts) != 2 or not parts[1].isdigit():
            return
        text, kb = _render_playlist_search_page(parts[0], page=int(parts[1]))
        await safe_edit_or_reply(query.message, text, reply_markup=kb)
        return

    # 3. Playlist/album tracklist pagination: sp_plpg_{pl_tok}_{page}
    if data.startswith("sp_plpg_"):
        await safe_answer_query(query)
        parts = data[len("sp_plpg_") :].rsplit("_", 1)
        if len(parts) != 2 or not parts[1].isdigit():
            return
        text, kb = _render_playlist_detail_page(parts[0], page=int(parts[1]))
        await safe_edit_or_reply(query.message, text, reply_markup=kb)
        return

    # 4. Open playlist/album detail: sp_pl_{pl_tok}
    if data.startswith("sp_pl_"):
        await safe_answer_query(query)
        pl_tok = data[len("sp_pl_") :]
        pl = _sp_playlist_cache.get(pl_tok)
        if not pl:
            await safe_edit_or_reply(query.message, "⚠️ اطلاعات پلی‌لیست منقضی شده است.")
            return
        if not pl.get("tracks"):
            await safe_edit_or_reply(query.message, "⏳ در حال دریافت لیست آهنگ‌های پلی‌لیست...")
            try:
                detailed = await get_spotify_playlist_detail(pl)
                _sp_playlist_cache[pl_tok] = detailed
            except SpotifyError as exc:
                await safe_edit_or_reply(query.message, f"❌ {exc}")
                return
        text, kb = _render_playlist_detail_page(pl_tok, page=0)
        await safe_edit_or_reply(query.message, text, reply_markup=kb)
        return

    # 5. Artwork download: sp_cov_pl_{pl_tok} | sp_cov_{tok}
    if data.startswith("sp_cov_"):
        await safe_answer_query(query, "در حال دریافت کاور...")
        if data.startswith("sp_cov_pl_"):
            entry = _sp_playlist_cache.get(data[len("sp_cov_pl_") :])
        else:
            entry = _sp_track_cache.get(data[len("sp_cov_") :])
        if not entry or not entry.get("artwork_url"):
            await query.message.reply_text("❌ کاور برای این آیتم در دسترس نیست.")
            return
        art_bytes = await async_download_spotify_artwork(entry.get("artwork_url"))
        if not art_bytes:
            await query.message.reply_text("❌ دانلود کاور ناموفق بود.")
            return
        bio = io.BytesIO(art_bytes)
        bio.name = f"{make_safe_filename(str(entry.get('title') or 'cover'))}.jpg"
        await context.bot.send_photo(
            chat_id=chat_id,
            photo=InputFile(bio, filename=bio.name),
            caption=f"🖼 کاور: {entry.get('title') or ''}",
        )
        return

    # 6. Batch playlist/album ZIP: sp_plzip_{pl_tok} | sp_plzdest_{b|s}_{pl_tok}
    if data.startswith("sp_plzip_") or data.startswith("sp_plzdest_"):
        await safe_answer_query(query)
        if data.startswith("sp_plzdest_"):
            rest = data[len("sp_plzdest_") :]
            dest = "s3" if rest.startswith("s_") else "bale"
            pl_tok = rest[2:]
        else:
            dest = ""
            pl_tok = data[len("sp_plzip_") :]

        pl = _sp_playlist_cache.get(pl_tok)
        if not pl:
            await query.message.reply_text("⚠️ اطلاعات پلی‌لیست منقضی شده است.")
            return
        if not dest and is_s3_enabled():
            kb = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("📱 ارسال در بله", callback_data=f"sp_plzdest_b_{pl_tok}"),
                        InlineKeyboardButton("☁️ ذخیره در فضای ابری", callback_data=f"sp_plzdest_s_{pl_tok}"),
                    ]
                ]
            )
            await query.message.reply_text(
                "📦 محل تحویل فایل ZIP پلی‌لیست را انتخاب کنید:",
                reply_markup=kb,
            )
            return

        if not dest:
            dest = "bale"
        if not await check_spotify_rate_limit(chat_id):
            await query.message.reply_text("⏳ تعداد درخواست‌های شما زیاد است. لطفاً کمی صبر کنید.")
            return
        async with user_action_lock(chat_id, f"sp_zip_{pl_tok}") as acquired:
            if not acquired:
                await query.message.reply_text("⏳ این درخواست در حال پردازش است.")
                return
            if not await _check_sp_daily_limit(query.message, chat_id):
                return
            track_task(
                _run_playlist_zip_job(context, chat_id, pl, destination=dest),
                name=f"sp_zip_{chat_id}",
            )
        return

    # 7. Single track download: sp_dl_{tok} | sp_dl_b_{tok} | sp_dl_s_{tok}
    if data.startswith("sp_dl_"):
        await safe_answer_query(query)
        rest = data[len("sp_dl_") :]
        if rest.startswith("b_"):
            dest = "bale"
            tok = rest[2:]
        elif rest.startswith("s_"):
            dest = "s3"
            tok = rest[2:]
        else:
            dest = ""
            tok = rest

        track = _sp_track_cache.get(tok)
        if not track:
            await query.message.reply_text("⚠️ اطلاعات آهنگ منقضی شده است. لطفاً دوباره جستجو یا ارسال کنید.")
            return

        if not dest and is_s3_enabled():
            text, kb = _build_track_card(track, tok)
            await query.message.reply_text(text, reply_markup=kb)
            return

        if not dest:
            dest = "bale"
        if not await check_spotify_rate_limit(chat_id):
            await query.message.reply_text("⏳ تعداد درخواست‌های شما زیاد است. لطفاً کمی صبر کنید.")
            return
        async with user_action_lock(chat_id, f"sp_dl_{tok}") as acquired:
            if not acquired:
                await query.message.reply_text("⏳ این آهنگ هم‌اکنون در حال دانلود است.")
                return
            if not await _check_sp_daily_limit(query.message, chat_id):
                return
            track_task(
                _run_track_download_job(context, chat_id, track, destination=dest),
                name=f"sp_dl_{chat_id}",
            )
