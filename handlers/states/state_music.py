# handlers/states/state_music.py


import os
import re
import asyncio
import logging
import uuid
from telegram import Update, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.error import BadRequest
from telegram.ext import ContextTypes

logger = logging.getLogger(__name__)

from core.database import (
    is_vip,
    get_music_downloads,
    increment_music_downloads,
    get_available_cloud_mb,
    reserve_cloud_quota,
    release_cloud_quota,
    record_cloud_upload,
    log_upload_success,
    log_upload_failed,
)
from core.state_manager import StateCache, clear_state
from core.limits import get_limit
from core.task_utils import bounded_large_upload, get_file_size_async, load_input_file, remove_file_async, remove_files_async, track_task
from handlers.utils import safe_answer_query, safe_edit_or_reply
from services.media_splitter import send_media_with_split
from services.rate_limiter import user_action_lock
from services.music import (
    async_search_track,
    async_search_album,
    search_artist,
    async_get_album_tracks,
    async_get_artist_top_tracks,
)
from services.lyrics_search import (
    async_search_songs_by_lyrics,
    normalize_lyrics_text,
)
from services.music_identify import (
    IDENTIFY_DIR,
    MAX_DURATION_SEC,
    async_extract_audio_to_mp3,
    format_duration_fa,
    format_identified_info_message,
    get_api_duration_sec,
    get_message_media,
    async_probe_media_duration_sec,
    recognize_music_from_file,
)
from services.youtube import async_download_youtube_audio

from core.constants import is_s3_enabled

try:
    from services.parspack_s3 import async_upload_to_s3_with_key, upload_to_s3, upload_to_s3_with_key
except ImportError:
    async_upload_to_s3_with_key = None
    upload_to_s3 = None
    upload_to_s3_with_key = None

# صف دانلود برای جلوگیری از فشار به سرور و محدودیت‌های یوتیوب
MAX_MUSIC_CONCURRENT = 3
music_download_semaphore = asyncio.Semaphore(MAX_MUSIC_CONCURRENT)
_MUSIC_IDENTIFY_SEMAPHORE = asyncio.Semaphore(max(1, int(os.getenv("MUSIC_IDENTIFY_CONCURRENT", "3"))))
_music_track_cache = StateCache(max_capacity=2000, default_ttl=3600.0)
_music_artist_cache = StateCache(max_capacity=2000, default_ttl=3600.0)
_music_lyrics_cache = StateCache(max_capacity=3000, default_ttl=1800.0)
_pending_music_downloads: dict[str, int] = {}


def _artist_callback_data(prefix: str, artist_id: str) -> str:
    direct = f"{prefix}_{artist_id}"
    if len(direct.encode("utf-8")) <= 64:
        return direct
    token = uuid.uuid4().hex[:12]
    _music_artist_cache[token] = artist_id
    return f"{prefix}_tok_{token}"


def _resolve_artist_id(raw: str) -> str | None:
    if raw.startswith("tok_"):
        return _music_artist_cache.get(raw[4:])
    return raw


async def background_download_task(
    context,
    chat_id,
    track_id,
    title,
    performer,
    safe_filename,
    destination: str = "telegram",
):
    status_msg = await context.bot.send_message(
        chat_id=chat_id,
        text="⏳ درخواست شما در صف دانلود قرار گرفت.\nلطفاً شکیبا باشید...",
    )

    file_path = None  # برای استفاده در بلاک finally

    try:
        # قفل صف فقط برای مرحله دانلود (آپلود به بله/S3 سمافور دانلود را اشغال نمی‌کند)
        async with music_download_semaphore:
            try:
                await context.bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=status_msg.message_id,
                    text="⏳ نوبت شما رسید! در حال دانلود...",
                )
            except BadRequest:
                pass

            # دانلود ناهمگام بدون اشغال ThreadPool
            file_path = await async_download_youtube_audio(track_id)

        if file_path and await asyncio.to_thread(os.path.exists, file_path):
                # =====================================
                # چک و رزرو اتمیک فضای ابری برای آپلود به سرور
                # =====================================
                file_size_mb = 0.0
                if destination == "server":
                    file_size_mb = round((await get_file_size_async(file_path)) / (1024 * 1024), 2)
                    reserved = await reserve_cloud_quota(chat_id, file_size_mb)
                    if not reserved:
                        user_storage_mb = await get_available_cloud_mb(chat_id)
                        if user_storage_mb is None or user_storage_mb <= 0:
                            user_storage_mb = 0
                        await context.bot.send_message(
                            chat_id=chat_id,
                            text=(
                                f"❌ فضای ابری شما کافی نیست!\n\n"
                                f"حجم فایل صوتی: {file_size_mb} مگابایت\n"
                                f"فضای باقیمانده شما: {round(user_storage_mb, 2)} مگابایت\n\n"
                                f"لطفاً برای ارتقای حجم ابری خود از طریق منوی فروشگاه اقدام کنید."
                            ),
                        )
                        return

                # =====================================

                try:
                    await context.bot.edit_message_text(
                        chat_id=chat_id,
                        message_id=status_msg.message_id,
                        text="📤 دانلود تکمیل شد! در حال آپلود...",
                    )
                except BadRequest:
                    pass

                # ========================
                # آپلود به سرور ابری
                # ========================
                if destination == "server":
                    progress_dict = {"text": "شروع آپلود ابری...", "is_finished": False}

                    try:
                        if upload_to_s3_with_key is not None:
                            if async_upload_to_s3_with_key is not None:
                                s3_url, s3_key = await async_upload_to_s3_with_key(
                                    file_path,
                                    None,
                                    progress_dict,
                                    upload_fn=upload_to_s3_with_key,
                                )
                            else:
                                s3_url, s3_key = await asyncio.to_thread(
                                    upload_to_s3_with_key,
                                    file_path,
                                    None,
                                    progress_dict,
                                )
                        else:
                            s3_url = await asyncio.to_thread(
                                upload_to_s3,
                                file_path,
                                None,
                                progress_dict,
                            )
                            s3_key = None
                    except BaseException:
                        await release_cloud_quota(chat_id, file_size_mb)
                        raise

                    if s3_url:
                        file_name = os.path.basename(file_path)

                        await record_cloud_upload(
                            chat_id,
                            file_name,
                            file_size_mb,
                            s3_url,
                            s3_key=s3_key,
                            quota_reserved=True,
                        )

                        await context.bot.send_message(
                            chat_id=chat_id,
                            text=f"✅ آهنگ با موفقیت در فضای ابری ذخیره شد:\n\n📉 حجم کسر شده: {file_size_mb} مگابایت\n\n🔗 [لینک دانلود]({s3_url})",
                            parse_mode="Markdown",
                        )

                        await increment_music_downloads(chat_id)
                        return

                    else:
                        await release_cloud_quota(chat_id, file_size_mb)
                        await context.bot.send_message(
                            chat_id=chat_id,
                            text="❌ خطا در آپلود ابری.",
                        )
                        await log_upload_failed("music", chat_id)
                        return

                # ========================
                # آپلود به بله
                # ========================
                else:
                    async def _on_splitting(size_mb: float):
                        try:
                            await context.bot.edit_message_text(
                                chat_id=chat_id,
                                message_id=status_msg.message_id,
                                text=f"✂️ حجم فایل صوتی ({size_mb} مگابایت) بالای سقف مجاز بله است. در حال تقسیم به پارت‌های کوچک‌تر...",
                            )
                        except BadRequest:
                            pass

                    async def _on_part(idx: int, total: int):
                        try:
                            await context.bot.edit_message_text(
                                chat_id=chat_id,
                                message_id=status_msg.message_id,
                                text=f"📤 در حال ارسال پارت {idx} از {total}...",
                            )
                        except BadRequest:
                            pass

                    await send_media_with_split(
                        context.bot,
                        chat_id,
                        file_path,
                        media_type="audio",
                        filename=f"{safe_filename}.mp3",
                        title=title,
                        performer=performer,
                        read_timeout=120,
                        write_timeout=120,
                        connect_timeout=60,
                        on_splitting=_on_splitting,
                        on_sending_part=_on_part,
                    )

                    # ثبت آمار پس از موفقیت
                    await increment_music_downloads(chat_id)

                    try:
                        await context.bot.edit_message_text(
                            chat_id=chat_id,
                            message_id=status_msg.message_id,
                            text="✅ آهنگ با موفقیت ارسال شد!",
                        )
                    except BadRequest:
                        pass
        else:
                await context.bot.send_message(
                    chat_id, "❌ دانلود از سرور مبدا شکست خورد یا فایل یافت نشد."
                )
                await log_upload_failed("music", chat_id)

    except Exception as e:
        logger.error("Music Download/Upload Error | user=%s | error=%s", chat_id, e, exc_info=True)
        try:
            await context.bot.send_message(
                chat_id, "❌ خطایی در فرآیند دانلود یا ارسال رخ داد."
            )
        except Exception:
            pass
        await log_upload_failed("music", chat_id)

    finally:
        uid = str(chat_id)
        cur = _pending_music_downloads.get(uid, 0)
        if cur <= 1:
            _pending_music_downloads.pop(uid, None)
        else:
            _pending_music_downloads[uid] = cur - 1
        # تضمین پاک شدن فایل از روی هارد سرور در هر شرایطی (حتی در صورت کرش یا قطعی اینترنت)
        await remove_file_async(file_path)


# ----------------------------------------------------------------


def _make_safe_filename(title: str, performer: str) -> str:
    label = f"{title} - {performer}"
    return "".join(c for c in label if c.isalnum() or c in " -_").strip() or "track"


async def _can_download_music(chat_id: str) -> tuple[bool, int]:
    user_vip_status, current_downloads = await asyncio.gather(
        is_vip(chat_id),
        get_music_downloads(chat_id),
    )
    limit = get_limit("music_download", int(bool(user_vip_status)))
    pending = _pending_music_downloads.get(str(chat_id), 0)
    return (current_downloads + pending) < limit, limit


async def _run_music_identify_bg(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: str,
    file_obj,
    filename: str,
    status_msg,
) -> None:
    safe_orig = re.sub(r"[^\w.\-]", "_", os.path.basename(filename or "media.bin")) or "media.bin"
    req_id = uuid.uuid4().hex[:8]
    raw_path = os.path.join(IDENTIFY_DIR, f"{chat_id}_{req_id}_{safe_orig[:60]}")
    audio_path = os.path.join(IDENTIFY_DIR, f"{chat_id}_{req_id}_identify.mp3")
    paths_to_remove = []

    try:
        file_size = getattr(file_obj, "file_size", None)
        if file_size and file_size > 50 * 1024 * 1024:
            await safe_edit_or_reply(status_msg, "❌ حجم فایل نباید بیشتر از ۵۰ مگابایت باشد.")
            return

        async with _MUSIC_IDENTIFY_SEMAPHORE:
            tg_file = await context.bot.get_file(file_obj.file_id)
            await asyncio.wait_for(tg_file.download_to_drive(raw_path), timeout=60.0)
            paths_to_remove.append(raw_path)

            real_duration = await async_probe_media_duration_sec(raw_path)
            if real_duration is not None and real_duration > MAX_DURATION_SEC:
                await status_msg.edit_text(
                    f"❌ حداکثر مدت مجاز ۳ دقیقه است. مدت فایل شما: {format_duration_fa(real_duration)}."
                )
                return

            is_video = (
                update.message.video is not None
                or update.message.video_note is not None
                or (
                    update.message.document
                    and (update.message.document.mime_type or "").startswith("video/")
                )
            )

            recognize_path = raw_path
            if is_video or not raw_path.lower().endswith((".mp3", ".ogg", ".m4a", ".wav")):
                ok = await async_extract_audio_to_mp3(
                    raw_path, audio_path, MAX_DURATION_SEC
                )
                if not ok:
                    await status_msg.edit_text("❌ استخراج صدا از فایل ناموفق بود.")
                    return
                recognize_path = audio_path
                paths_to_remove.append(audio_path)

            identified = await recognize_music_from_file(recognize_path)

        if not identified:
            await status_msg.edit_text(
                "❌ آهنگی شناسایی نشد.\n"
                "لطفاً بخش واضح‌تری از آهنگ (بدون نویز زیاد) ارسال کنید."
            )
            return

        query = f"{identified['title']} {identified['artist']}".strip()
        results = await async_search_track(query, 5)

        try:
            await status_msg.delete()
        except BadRequest:
            pass

        if not results:
            await update.message.reply_text(
                format_identified_info_message(identified, pending_download=False)
                + "\n\n❌ اما نتیجه‌ای برای دانلود در یوتیوب موزیک پیدا نشد."
            )
            return

        await update.message.reply_text(format_identified_info_message(identified))

        async with user_action_lock(chat_id, "music_dl", timeout_sec=10) as acquired:
            if not acquired:
                await update.message.reply_text("⏳ درخواست دانلود قبلی شما در حال ثبت است.")
                return

            can_download, limit = await _can_download_music(chat_id)
            if not can_download:
                await update.message.reply_text(
                    f"❌ محدودیت دانلود روزانه شما به پایان رسیده است ({limit} آهنگ).\n"
                    "فردا مجدداً تلاش کنید."
                )
                return

            best = results[0]
            track_id = best["id"]
            dl_title = best["name"]
            dl_performer = (
                best["artists"][0]["name"] if best.get("artists") else identified["artist"]
            )
            safe_filename = _make_safe_filename(dl_title, dl_performer)
            _pending_music_downloads[str(chat_id)] = _pending_music_downloads.get(str(chat_id), 0) + 1

            track_task(
                background_download_task(
                    context,
                    chat_id,
                    track_id,
                    dl_title,
                    dl_performer,
                    safe_filename,
                    destination="telegram",
                ),
                name=f"music_identify_dl_{chat_id}",
            )

    except Exception as e:
        logger.warning("Music identify error: %s", e)
        try:
            await status_msg.edit_text("❌ خطایی در تشخیص آهنگ رخ داد.")
        except BadRequest:
            await update.message.reply_text("❌ خطایی در تشخیص آهنگ رخ داد.")

    finally:
        await remove_files_async(paths_to_remove)


async def handle_music_identify_media(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    chat_id = str(update.effective_chat.id)
    media = get_message_media(update.message)
    if not media:
        await update.message.reply_text(
            "❌ لطفاً ویس، فایل صوتی یا ویدیو (حداکثر ۳ دقیقه) ارسال کنید."
        )
        return

    file_obj, filename = media
    api_duration = get_api_duration_sec(file_obj)
    if api_duration is not None and api_duration > MAX_DURATION_SEC:
        await update.message.reply_text(
            f"❌ حداکثر مدت مجاز ۳ دقیقه است. مدت فایل شما: {format_duration_fa(api_duration)}."
        )
        return

    async with user_action_lock(chat_id, "music_identify", timeout_sec=10) as acquired:
        if not acquired:
            await update.message.reply_text("⏳ درخواست تشخیص قبلی شما در حال پردازش است.")
            return
        status_msg = await update.message.reply_text("🔎 در حال تشخیص آهنگ...")
        track_task(
            _run_music_identify_bg(
                update, context, chat_id, file_obj, filename, status_msg
            ),
            name=f"music_identify_{chat_id}",
        )


async def handle_music_state(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    step: str,
    text: str,
    chat_id: str,
    state_data: dict,
):
    if step == "waiting_music_track":
        async with user_action_lock(chat_id, "music_search", timeout_sec=10) as acquired:
            if not acquired:
                await update.message.reply_text("⏳ جستجوی قبلی شما در حال انجام است.")
                return
            results = await async_search_track(text)
        if not results:
            await update.message.reply_text("❌ نتیجه‌ای یافت نشد.")
            return

        keyboard = []
        for item in results:
            artist_name = (
                item["artists"][0]["name"] if item.get("artists") else "ناشناس"
            )
            btn_text = f"{item['name']} - {artist_name}"
            keyboard.append(
                [InlineKeyboardButton(btn_text, callback_data=f"dltrack_{item['id']}")]
            )

        await update.message.reply_text(
            "نتایج یافت شده. برای دانلود کلیک کنید:",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
        clear_state(chat_id)

    elif step == "waiting_music_album":
        async with user_action_lock(chat_id, "music_search", timeout_sec=10) as acquired:
            if not acquired:
                await update.message.reply_text("⏳ جستجوی قبلی شما در حال انجام است.")
                return
            results = await async_search_album(text)
        if not results:
            await update.message.reply_text("❌ نتیجه‌ای یافت نشد.")
            return

        keyboard = []
        for item in results:
            artist_name = (
                item["artists"][0]["name"] if item.get("artists") else "ناشناس"
            )
            btn_text = f"{item['name']} - {artist_name}"
            keyboard.append(
                [InlineKeyboardButton(btn_text, callback_data=f"album_{item['id']}")]
            )

        await update.message.reply_text(
            "آلبوم‌های یافت شده:", reply_markup=InlineKeyboardMarkup(keyboard)
        )
        clear_state(chat_id)

    elif step == "waiting_music_artist":
        results = search_artist(text)
        if not results:
            await update.message.reply_text("❌ نتیجه‌ای یافت نشد.")
            return

        keyboard = []
        for item in results:
            keyboard.append(
                [
                    InlineKeyboardButton(
                        item["name"],
                        callback_data=_artist_callback_data("artist", str(item["id"])),
                    )
                ]
            )

        await update.message.reply_text(
            "خواننده‌های یافت شده:", reply_markup=InlineKeyboardMarkup(keyboard)
        )
        clear_state(chat_id)

    elif step == "waiting_music_lyrics":
        if len(normalize_lyrics_text(text)) < 3:
            await update.message.reply_text(
                "❌ متن ارسالی خیلی کوتاه است. لطفاً حداقل یک عبارت کوتاه (۳ حرف یا بیشتر) از متن آهنگ بفرستید."
            )
            return

        status_msg = await update.message.reply_text("📝 در حال جستجوی آهنگ از روی متن...")
        async with user_action_lock(chat_id, "music_lyrics_search", timeout_sec=15) as acquired:
            if not acquired:
                await safe_edit_or_reply(status_msg, "⏳ جستجوی قبلی شما در حال انجام است.")
                return
            results = await async_search_songs_by_lyrics(text, limit=8)

        if not results:
            await safe_edit_or_reply(
                status_msg,
                "❌ آهنگی با این متن پیدا نشد.\n"
                "💡 سعی کنید بخش دیگری از شعر یا بدون غلط املایی را بفرستید.",
            )
            return

        lines = ["📝 آهنگ‌های یافت‌شده از روی متن:\n"]
        keyboard = []
        for idx, item in enumerate(results, start=1):
            title = str(item.get("title") or "بدون عنوان").strip()
            artist = str(item.get("artist") or "ناشناس").strip()
            snippet = str(item.get("snippet") or "").strip()
            tok = uuid.uuid4().hex[:10]
            _music_lyrics_cache[tok] = item

            entry_line = f"{idx}. {title}" + (f" — {artist}" if artist and artist != "ناشناس" else "")
            if snippet:
                preview = snippet[:75] + ("…" if len(snippet) > 75 else "")
                entry_line += f"\n   «{preview}»"
            lines.append(entry_line)

            btn_label = f"{idx}. {title}" + (f" - {artist}" if artist and artist != "ناشناس" else "")
            if len(btn_label) > 52:
                btn_label = btn_label[:51].rstrip() + "…"
            keyboard.append(
                [InlineKeyboardButton(btn_label, callback_data=f"lyricdl_{tok}")]
            )

        lines.append("\nبرای دانلود روی آهنگ مورد نظر بزنید 👇")
        await safe_edit_or_reply(
            status_msg,
            "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
        clear_state(chat_id)


# هندلر برای دریافت کال‌بک‌های دکمه‌های شیشه‌ای
async def handle_music_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query

    # جلوگیری از کرش ربات در صورت قطعی یا کندی سرور بله
    try:
        await query.answer()
    except Exception as e:
        print(f"Query answer error (Ignored): {e}")

    data = query.data
    chat_id = str(update.effective_chat.id)

    if data.startswith("album_"):
        album_id = data.split("_", 1)[1]
        async with user_action_lock(chat_id, "music_browse", timeout_sec=10) as acquired:
            if not acquired:
                await query.message.reply_text("⏳ درخواست قبلی شما در حال انجام است.")
                return
            tracks = await async_get_album_tracks(album_id)
        if not tracks:
            await query.message.reply_text("❌ آهنگی در این آلبوم یافت نشد.")
            return

        keyboard = [
            [InlineKeyboardButton(t["name"], callback_data=f"dltrack_{t['id']}")]
            for t in tracks
        ]
        await query.message.reply_text(
            "آهنگ‌های این آلبوم:", reply_markup=InlineKeyboardMarkup(keyboard)
        )

    elif data.startswith("lyricdl_"):
        tok = data[len("lyricdl_") :]
        item = _music_lyrics_cache.get(tok)
        if not item:
            await query.message.reply_text(
                "⚠️ اطلاعات این نتیجه منقضی شده است. لطفاً متن آهنگ را دوباره جستجو کنید."
            )
            return

        can_download, limit = await _can_download_music(chat_id)
        if not can_download:
            await query.message.reply_text(
                f"❌ محدودیت دانلود روزانه شما به پایان رسیده است ($ {limit} $ آهنگ).\nفردا مجدداً تلاش کنید."
            )
            return

        title = str(item.get("title") or "Unknown Track").strip()
        performer = str(item.get("artist") or "ناشناس").strip()
        track_id = str(item.get("yt_video_id") or "").strip()

        if not track_id:
            search_q = f"{performer} {title}" if performer and performer != "ناشناس" else title
            try:
                yt_hits = await async_search_track(search_q, limit=3)
            except Exception:
                yt_hits = []
            if not yt_hits:
                await query.message.reply_text("❌ نسخه صوتی این آهنگ در یوتیوب پیدا نشد.")
                return
            track_id = str(yt_hits[0].get("id") or "").strip()
            if not track_id:
                await query.message.reply_text("❌ نسخه صوتی این آهنگ در یوتیوب پیدا نشد.")
                return
            item["yt_video_id"] = track_id

        safe_filename = "".join(
            c for c in f"{performer} - {title}" if c.isalnum() or c in " -_"
        ).strip() or "track"

        if not is_s3_enabled():
            async with user_action_lock(chat_id, "music_dl", timeout_sec=10) as acquired:
                if not acquired:
                    await query.message.reply_text("⏳ درخواست شما در حال ثبت است. لطفاً صبر کنید.")
                    return

                can_download, limit = await _can_download_music(chat_id)
                if not can_download:
                    await query.message.reply_text(
                        f"❌ محدودیت دانلود روزانه شما به پایان رسیده است ($ {limit} $ آهنگ).\nفردا مجدداً تلاش کنید."
                    )
                    return

                _pending_music_downloads[str(chat_id)] = _pending_music_downloads.get(str(chat_id), 0) + 1
                track_task(
                    background_download_task(
                        context,
                        chat_id,
                        track_id,
                        title,
                        performer,
                        safe_filename,
                        destination="telegram",
                    ),
                    name=f"music_dl_tel_{chat_id}",
                )
            return

        _music_track_cache[f"{chat_id}:{track_id}"] = {
            "title": title,
            "performer": performer,
            "safe_filename": safe_filename,
        }
        keyboard = [
            [
                InlineKeyboardButton("📱 بله", callback_data=f"dltrack_tel_{track_id}"),
                InlineKeyboardButton("☁️ فضای ابری", callback_data=f"dltrack_cloud_{track_id}"),
            ]
        ]
        await query.message.reply_text(
            f"🎵 {title} — {performer}\n📍 لطفاً محل آپلود فایل را انتخاب کنید:",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )

    elif data.startswith("artist_"):
        artist_id = _resolve_artist_id(data.split("_", 1)[1])
        if not artist_id:
            await query.message.reply_text("❌ نشست منقضی شده است. لطفاً دوباره جستجو کنید.")
            return
        keyboard = [
            [
                InlineKeyboardButton(
                    "🎧 دریافت آهنگ‌های برتر خواننده",
                    callback_data=_artist_callback_data("toptracks", artist_id),
                )
            ]
        ]
        await query.message.reply_text(
            "برای دریافت آهنگ‌های برتر کلیک کنید:",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )

    elif data.startswith("toptracks_"):
        artist_id = _resolve_artist_id(data.split("_", 1)[1])
        if not artist_id:
            await query.message.reply_text("❌ نشست منقضی شده است. لطفاً دوباره جستجو کنید.")
            return
        async with user_action_lock(chat_id, "music_browse", timeout_sec=10) as acquired:
            if not acquired:
                await query.message.reply_text("⏳ درخواست قبلی شما در حال انجام است.")
                return
            tracks = await async_get_artist_top_tracks(artist_id)
        if not tracks:
            await query.message.reply_text("❌ آهنگی برای این خواننده یافت نشد.")
            return

        keyboard = [
            [InlineKeyboardButton(t["name"], callback_data=f"dltrack_{t['id']}")]
            for t in tracks
        ]
        await query.message.reply_text(
            "آهنگ‌های برتر:", reply_markup=InlineKeyboardMarkup(keyboard)
        )

    # ===================================
    # بررسی کال‌بک‌های دانلود به بله و ابری (قبل از dltrack_ عام)
    # ===================================
    elif data.startswith("dltrack_tel_") or data.startswith("dltrack_cloud_"):
        is_cloud = data.startswith("dltrack_cloud_")
        if is_cloud and not is_s3_enabled():
            await query.message.reply_text("❌ آپلود در فضای ابری در حال حاضر غیرفعال است.")
            return
        track_id = data.split("_", 2)[2]
        destination = "server" if is_cloud else "telegram"

        async with user_action_lock(chat_id, "music_dl", timeout_sec=10) as acquired:
            if not acquired:
                await query.message.reply_text("⏳ درخواست شما در حال ثبت است. لطفاً صبر کنید.")
                return

            can_download, limit = await _can_download_music(chat_id)
            if not can_download:
                await query.message.reply_text(
                    f"❌ محدودیت دانلود روزانه شما به پایان رسیده است ($ {limit} $ آهنگ).\nفردا مجدداً تلاش کنید."
                )
                return

            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except Exception:
                pass

            track_info = (
                _music_track_cache.pop(f"{chat_id}:{track_id}", None)
                or context.user_data.pop(f"track_{track_id}", None)
                or {}
            )

            _pending_music_downloads[str(chat_id)] = _pending_music_downloads.get(str(chat_id), 0) + 1
            track_task(
                background_download_task(
                    context,
                    chat_id,
                    track_id,
                    track_info.get("title", "Unknown"),
                    track_info.get("performer", "Unknown"),
                    track_info.get("safe_filename", "track"),
                    destination=destination,
                ),
                name=f"music_dl_{'cloud' if is_cloud else 'tel'}_{chat_id}",
            )

    # ===================================
    # کال‌بک دانلود عام (انتخاب مقصد)
    # ===================================
    elif data.startswith("dltrack_"):
        track_id = data.split("_", 1)[1]

        can_download, limit = await _can_download_music(chat_id)
        if not can_download:
            await query.message.reply_text(
                f"❌ محدودیت دانلود روزانه شما به پایان رسیده است ($ {limit} $ آهنگ).\nفردا مجدداً تلاش کنید."
            )
            return

        # پیدا کردن متن دکمه‌ای که کاربر روی آن کلیک کرده برای استخراج نام و خواننده
        button_text = "Unknown Track"
        if query.message.reply_markup and query.message.reply_markup.inline_keyboard:
            for row in query.message.reply_markup.inline_keyboard:
                for btn in row:
                    if btn.callback_data == data:
                        button_text = btn.text
                        break

        # جدا کردن نام آهنگ و خواننده
        title = button_text
        performer = "YouTube Music"

        if " - " in button_text:
            try:
                parts = button_text.split(" - ", 1)
                title = parts[0].strip()
                performer = parts[1].strip()
            except ValueError:
                pass

        # تمیز کردن نام فایل برای جلوگیری از خطای بله
        safe_filename = "".join(
            c for c in button_text if c.isalnum() or c in " -_"
        ).strip() or "track"

        # اگر S3 غیرفعال باشد، بدون پرسیدن مقصد مستقیم به بله دانلود و ارسال شود
        if not is_s3_enabled():
            async with user_action_lock(chat_id, "music_dl", timeout_sec=10) as acquired:
                if not acquired:
                    await query.message.reply_text("⏳ درخواست شما در حال ثبت است. لطفاً صبر کنید.")
                    return

                can_download, limit = await _can_download_music(chat_id)
                if not can_download:
                    await query.message.reply_text(
                        f"❌ محدودیت دانلود روزانه شما به پایان رسیده است ($ {limit} $ آهنگ).\nفردا مجدداً تلاش کنید."
                    )
                    return

                _pending_music_downloads[str(chat_id)] = _pending_music_downloads.get(str(chat_id), 0) + 1
                track_task(
                    background_download_task(
                        context,
                        chat_id,
                        track_id,
                        title,
                        performer,
                        safe_filename,
                        destination="telegram",
                    ),
                    name=f"music_dl_tel_{chat_id}",
                )
            return

        # ===================================
        # نمایش گزینه‌های مقصد
        # ===================================
        keyboard = [
            [
                InlineKeyboardButton(
                    "📱 بله", callback_data=f"dltrack_tel_{track_id}"
                ),
                InlineKeyboardButton(
                    "☁️ فضای ابری", callback_data=f"dltrack_cloud_{track_id}"
                ),
            ]
        ]

        await query.message.reply_text(
            "📍 لطفاً محل آپلود فایل را انتخاب کنید:",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )

        # ذخیره اطلاعات در کش محدود با TTL (جلوگیری از رشد بی‌حد context.user_data)
        _music_track_cache[f"{chat_id}:{track_id}"] = {
            "title": title,
            "performer": performer,
            "safe_filename": safe_filename,
        }
