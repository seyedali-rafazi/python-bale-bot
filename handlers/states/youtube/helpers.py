import asyncio
import re
import os
import logging
from core.database import is_vip, get_yt_downloads, save_cached_video
from core.task_utils import bounded_large_upload, load_input_file
from .config import STORAGE_CHANNEL_ID
from core.limits import get_limit
from services.zip_utils import format_merge_instructions, part_display_filename
from .bale_send import (
    ForwardStatus,
    adaptive_part_delay,
    chat_send_lock,
    forward_file_id_to_user,
    run_storage_upload,
    pause_between_parts,
    format_uncertain_parts_message,
)

logger = logging.getLogger(__name__)

_STORAGE_UPLOAD_TIMEOUTS = {
    "read_timeout": 180,
    "write_timeout": 180,
    "connect_timeout": 30,
    "pool_timeout": 30,
}


async def check_user_limit(chat_id: str) -> bool:
    vip_status, usage = await asyncio.gather(
        is_vip(chat_id),
        get_yt_downloads(chat_id),
    )
    limit = get_limit("youtube_download", vip_status)
    return usage < limit


def extract_yt_id(url: str):
    match = re.search(r"(?:v=|\/)([0-9A-Za-z_-]{11}).*", url)
    return match.group(1) if match else url


def parse_format_from_cache_key(cache_key: str) -> str:
    if "_audio_" in cache_key or cache_key.endswith("_audio"):
        return "audio_zip"
    if "_video_zip" in cache_key or "_zip" in cache_key:
        return "video_zip"
    if "_video_" in cache_key:
        return "video"
    return "video_zip"


_PLACEHOLDER_YT_TITLES = frozenset({"بدون عنوان", "unknown", "untitled"})
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON", "PRN", "AUX", "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


def sanitize_youtube_filename_stem(
    title: str | None,
    fallback: str = "audio",
    max_len: int = 80,
) -> str:
    """Build a clean, cross-platform filename stem from a YouTube video title."""
    def _clean(raw: str | None) -> str:
        text = (raw or "").strip()
        if not text or text.lower() in _PLACEHOLDER_YT_TITLES:
            return ""
        text = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", text)
        text = re.sub(r"\s+", " ", text).strip(" .-_")
        if len(text) > max_len:
            text = text[:max_len].rstrip(" .-_")
        if text.upper() in _WINDOWS_RESERVED_NAMES:
            text = f"{text}_audio"
        return text

    return _clean(title) or _clean(fallback) or "audio"


def build_audio_filename(
    title: str | None,
    fallback: str = "audio",
    ext: str = ".mp3",
) -> str:
    stem = sanitize_youtube_filename_stem(title, fallback=fallback)
    clean_ext = ext if ext.startswith(".") else f".{ext}"
    if stem.lower().endswith(clean_ext.lower()):
        return stem
    return f"{stem}{clean_ext}"


def parse_quality_from_cache_key(cache_key: str) -> str:
    if (
        "_audio_" in cache_key
        or cache_key.endswith("_audio")
        or cache_key.endswith("_bestaudio")
    ):
        return "bestaudio"
    parts = cache_key.split("_")
    for p in reversed(parts):
        if p.isdigit() and len(p) <= 4:
            return p
    return "480"


async def save_to_global_cache(
    cache_key: str,
    video_id: str,
    file_ids: list,
    title: str | None = None,
    channel_name: str | None = None,
    uploaded_at: str | None = None,
    *,
    resolve_missing_meta: bool = True,
):
    yt_id = video_id or extract_yt_id(cache_key)
    if resolve_missing_meta and not (uploaded_at or "").strip() and yt_id:
        try:
            from services.youtube import get_video_info_cached, uploaded_at_from_video_info

            info = await get_video_info_cached(
                f"https://www.youtube.com/watch?v={yt_id}"
            )
            uploaded_at = uploaded_at_from_video_info(info)
            if not title and info:
                title = info.get("title")
            if not channel_name and info:
                channel_name = info.get("uploader")
        except Exception as e:
            print(f"⚠️ Could not resolve YouTube upload date for cache: {e}")

    await save_cached_video(
        cache_key,
        file_ids,
        title=title,
        channel_name=channel_name,
        yt_video_id=yt_id,
        format_type=parse_format_from_cache_key(cache_key),
        quality=parse_quality_from_cache_key(cache_key),
        uploaded_at=uploaded_at,
    )


def format_duration(seconds: float) -> str:
    try:
        total_seconds = int(seconds)
    except Exception:
        return "نامشخص"
    hours, remainder = divmod(total_seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    parts = []
    if hours:
        parts.append(f"{hours} ساعت")
    if minutes:
        parts.append(f"{minutes} دقیقه")
    if secs or not parts:
        parts.append(f"{secs} ثانیه")
    return " ".join(parts)


def format_size(bytes_size: int) -> str:
    try:
        mb = bytes_size / (1024 * 1024)
        if mb >= 1024:
            gb = mb / 1024
            return f"{gb:.2f} گیگابایت"
        return f"{mb:.1f} مگابایت"
    except Exception:
        return "نامشخص"


def get_waiting_count(semaphore: asyncio.Semaphore, max_concurrent: int) -> int:
    try:
        waiters = len(semaphore._waiters) if semaphore._waiters else 0
        running = max_concurrent - semaphore._value
        return max(0, running + waiters)
    except Exception:
        return 0


async def send_video_once(context, chat_id: str, file_id: str) -> bool:
    return (
        await forward_file_id_to_user(context, chat_id, file_id, "video")
        == ForwardStatus.OK
    )


async def send_audio_once(context, chat_id: str, file_id: str) -> bool:
    return (
        await forward_file_id_to_user(context, chat_id, file_id, "audio")
        == ForwardStatus.OK
    )


async def send_document_once(context, chat_id: str, file_id: str) -> bool:
    return (
        await forward_file_id_to_user(context, chat_id, file_id, "document")
        == ForwardStatus.OK
    )


async def upload_document_to_storage_once(
    context, file_path: str, caption: str, filename: str | None = None
):
    async def _upload():
        async with bounded_large_upload():
            doc_file = await load_input_file(file_path, filename=filename)
            try:
                channel_msg = await context.bot.send_document(
                    chat_id=STORAGE_CHANNEL_ID,
                    document=doc_file,
                    filename=filename,
                    caption=caption,
                    **_STORAGE_UPLOAD_TIMEOUTS,
                )
                return channel_msg.document.file_id
            finally:
                del doc_file

    return await run_storage_upload(
        _upload, label=f"storage document {filename or file_path}"
    )


async def _update_part_status(context, chat_id: str, status_msg, text: str):
    """Create or edit a single status message across multi-part transfers to avoid Bale API spam."""
    if status_msg is None:
        return await context.bot.send_message(chat_id=chat_id, text=text)
    try:
        await context.bot.edit_message_text(
            chat_id=chat_id,
            message_id=status_msg.message_id,
            text=text,
            read_timeout=10,
            write_timeout=10,
            connect_timeout=10,
            pool_timeout=10,
        )
    except Exception:
        pass
    return status_msg


async def _deliver_stored_parts(
    context,
    chat_id: str,
    file_ids: list[str],
    media_kind: str,
    *,
    total_parts: int | None = None,
    status_msg=None,
) -> list[int]:
    """Forward file_ids to user once each; return indexes with uncertain delivery."""
    total = total_parts or len(file_ids)
    uncertain: list[int] = []
    async with chat_send_lock(chat_id):
        for idx, file_id in enumerate(file_ids, 1):
            if total > 1 and (idx == 1 or idx % 5 == 0 or idx == total):
                status_msg = await _update_part_status(
                    context, chat_id, status_msg, f"📤 ارسال پارت {idx} از {total}..."
                )
            status = await forward_file_id_to_user(context, chat_id, file_id, media_kind)
            if status == ForwardStatus.UNCERTAIN:
                uncertain.append(idx)
            elif status == ForwardStatus.FAILED:
                uncertain.append(idx)
                logger.error("Forward failed for part %s/%s to %s", idx, total, chat_id)
            if idx < total:
                delay = adaptive_part_delay(idx, total, status=status)
                await asyncio.sleep(delay)
    return uncertain


async def process_and_send_document_parts(
    context,
    chat_id: str,
    result_files: list,
    label: str,
    cache_key: str,
    archive_basename: str = "archive",
    split_method: str = "single",
    video_id: str | None = None,
    title: str | None = None,
    channel_name: str | None = None,
    uploaded_at: str | None = None,
):
    uploaded_file_ids = []
    uncertain_parts: list[int] = []
    total_parts = len(result_files)
    part_msg = f" (شامل {total_parts} پارت)" if total_parts > 1 else ""
    status_msg = await context.bot.send_message(
        chat_id=chat_id, text=f"📤 در حال آپلود فایل ZIP{part_msg}..."
    )

    for idx, file_path in enumerate(result_files, 1):
        if total_parts > 1:
            status_msg = await _update_part_status(
                context, chat_id, status_msg, f"📤 آپلود پارت {idx} از {total_parts}..."
            )

        display_name = part_display_filename(
            file_path, archive_basename, idx, total_parts, split_method
        )
        caption = f"{label} | {display_name}"
        try:
            current_file_id = await upload_document_to_storage_once(
                context=context,
                file_path=file_path,
                caption=caption,
                filename=display_name,
            )
        except Exception as e:
            logger.exception("ZIP part %s storage upload failed", idx)
            await context.bot.send_message(
                chat_id=chat_id,
                text=(
                    f"❌ آپلود پارت ZIP {idx} از {total_parts} در سرور ذخیره‌سازی ناموفق بود.\n"
                    f"پارت‌های 1 تا {idx - 1} ممکن است قبلاً ارسال شده باشند — "
                    "قبل از درخواست مجدد چت را بررسی کنید."
                ),
            )
            raise e

        uploaded_file_ids.append(current_file_id)
        forward_status = await forward_file_id_to_user(
            context, chat_id, current_file_id, "document"
        )
        if forward_status != ForwardStatus.OK:
            uncertain_parts.append(idx)

        if idx < total_parts:
            await pause_between_parts(
                extra_sec=1.0 if forward_status != ForwardStatus.OK else 0.0
            )

    if len(uploaded_file_ids) == total_parts:
        await save_cached_video(
            cache_key,
            uploaded_file_ids,
            title=title,
            channel_name=channel_name,
            yt_video_id=video_id,
            format_type=parse_format_from_cache_key(cache_key),
            quality=parse_quality_from_cache_key(cache_key),
            uploaded_at=uploaded_at,
        )
        if total_parts > 1:
            await context.bot.send_message(
                chat_id=chat_id,
                text=format_merge_instructions(
                    archive_basename, total_parts, split_method
                ),
            )
        if uncertain_parts:
            await context.bot.send_message(
                chat_id=chat_id,
                text=format_uncertain_parts_message(uncertain_parts, total_parts),
            )
        await context.bot.send_message(chat_id=chat_id, text="✅ پایان عملیات ارسال ZIP.")


async def process_and_send_mp4_videos_no_cache(
    context,
    chat_id: str,
    result_files: list,
    video_id: str,
    label: str = "",
):
    """Send MP4 video parts directly to user as video; no channel upload and no DB cache."""
    total_parts = len(result_files)
    part_msg = f" (شامل {total_parts} پارت)" if total_parts > 1 else ""
    await context.bot.send_message(
        chat_id=chat_id, text=f"📤 در حال ارسال ویدیو (MP4){part_msg}..."
    )

    for idx, file_path in enumerate(result_files, 1):
        if total_parts > 1:
            await context.bot.send_message(
                chat_id=chat_id, text=f"📤 ارسال پارت {idx} از {total_parts}..."
            )
        display_name = (
            f"{video_id}.mp4"
            if total_parts == 1
            else f"{video_id}_part{idx}.mp4"
        )
        caption = f"{label or f'Video ID: {video_id}'} | {display_name}"
        try:
            async with bounded_large_upload():
                vid_file = await load_input_file(file_path, filename=display_name)
                try:
                    await context.bot.send_video(
                        chat_id=chat_id,
                        video=vid_file,
                        caption=caption,
                        filename=display_name,
                        read_timeout=180,
                        write_timeout=180,
                        connect_timeout=30,
                        pool_timeout=30,
                    )
                finally:
                    del vid_file
        except Exception as e:
            logger.exception("MP4 video part %s send failed", idx)
            await context.bot.send_message(
                chat_id=chat_id,
                text=(
                    f"❌ ارسال پارت {idx} از {total_parts} ناموفق بود.\n"
                    "لطفاً دوباره تلاش کنید."
                ),
            )
            raise e

        if idx < total_parts:
            await pause_between_parts()

    await context.bot.send_message(chat_id=chat_id, text="✅ پایان عملیات ارسال ویدیو.")


process_and_send_mp4_documents_no_cache = process_and_send_mp4_videos_no_cache


async def upload_video_to_storage_once(context, file_path: str, caption: str):
    async def _upload():
        async with bounded_large_upload():
            vid_file = await load_input_file(file_path)
            try:
                channel_msg = await context.bot.send_video(
                    chat_id=STORAGE_CHANNEL_ID,
                    video=vid_file,
                    caption=caption,
                    **_STORAGE_UPLOAD_TIMEOUTS,
                )
                return channel_msg.video.file_id
            finally:
                del vid_file

    return await run_storage_upload(_upload, label=f"storage video {file_path}")


async def upload_audio_to_storage_once(
    context,
    file_path: str,
    caption: str,
    *,
    filename: str | None = None,
    title: str | None = None,
    performer: str | None = None,
):
    async def _upload():
        async with bounded_large_upload():
            aud_file = await load_input_file(file_path, filename=filename)
            try:
                send_kwargs = {
                    "chat_id": STORAGE_CHANNEL_ID,
                    "audio": aud_file,
                    "title": (title or "صوت یوتیوب")[:200],
                    "performer": (performer or "ربات دانلودر")[:100],
                    "caption": caption,
                    **_STORAGE_UPLOAD_TIMEOUTS,
                }
                if filename:
                    send_kwargs["filename"] = filename
                channel_msg = await context.bot.send_audio(**send_kwargs)
                return channel_msg.audio.file_id
            finally:
                del aud_file

    return await run_storage_upload(
        _upload, label=f"storage audio {filename or file_path}"
    )


async def process_and_send_video_parts(
    context,
    chat_id: str,
    result_files: list,
    video_id: str,
    cache_key: str,
    title: str | None = None,
    channel_name: str | None = None,
    uploaded_at: str | None = None,
):
    uploaded_file_ids = []
    uncertain_parts: list[int] = []
    total_parts = len(result_files)
    part_msg = f" (شامل {total_parts} پارت)" if total_parts > 1 else ""
    status_msg = await context.bot.send_message(
        chat_id=chat_id, text=f"📤 در حال آپلود ویدیو{part_msg}..."
    )

    for idx, file_path in enumerate(result_files, 1):
        if total_parts > 1:
            status_msg = await _update_part_status(
                context, chat_id, status_msg, f"📤 آپلود پارت {idx} از {total_parts}..."
            )
        caption = f"Video ID: {video_id} | Part {idx}/{total_parts}"
        try:
            current_file_id = await upload_video_to_storage_once(
                context=context, file_path=file_path, caption=caption
            )
        except Exception as e:
            logger.exception("Video part %s storage upload failed", idx)
            await context.bot.send_message(
                chat_id=chat_id,
                text=(
                    f"❌ آپلود پارت {idx} از {total_parts} ناموفق بود.\n"
                    "قبل از درخواست مجدد، پارت‌های قبلی را در چت بررسی کنید."
                ),
            )
            raise e

        uploaded_file_ids.append(current_file_id)
        forward_status = await forward_file_id_to_user(
            context, chat_id, current_file_id, "video"
        )
        if forward_status != ForwardStatus.OK:
            uncertain_parts.append(idx)

        if idx < total_parts:
            await pause_between_parts(
                extra_sec=1.0 if forward_status != ForwardStatus.OK else 0.0
            )

    if len(uploaded_file_ids) == total_parts:
        await save_cached_video(
            cache_key,
            uploaded_file_ids,
            title=title,
            channel_name=channel_name,
            yt_video_id=video_id,
            format_type=parse_format_from_cache_key(cache_key),
            quality=parse_quality_from_cache_key(cache_key),
            uploaded_at=uploaded_at,
        )
        if uncertain_parts:
            await context.bot.send_message(
                chat_id=chat_id,
                text=format_uncertain_parts_message(uncertain_parts, total_parts),
            )
        await context.bot.send_message(chat_id=chat_id, text="✅ پایان عملیات ارسال.")


async def send_cached_files(
    context, chat_id: str, cached_files: list, format_type: str
):
    status_msg = await context.bot.send_message(
        chat_id=chat_id, text="✅ این فایل در سرور موجود است. در حال ارسال فوری..."
    )
    total_parts = len(cached_files)
    if format_type.endswith("_zip"):
        media_kind = "document"
    elif format_type == "video":
        media_kind = "video"
    else:
        media_kind = "audio"

    uncertain = await _deliver_stored_parts(
        context,
        chat_id,
        cached_files,
        media_kind,
        total_parts=total_parts,
        status_msg=status_msg,
    )
    if uncertain:
        await context.bot.send_message(
            chat_id=chat_id,
            text=format_uncertain_parts_message(uncertain, total_parts),
        )
    elif total_parts > 1:
        await _update_part_status(
            context,
            chat_id,
            status_msg,
            f"✅ ارسال تمام {total_parts} پارت با موفقیت انجام شد.",
        )
