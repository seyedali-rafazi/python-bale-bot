# handlers/states/state_insta.py

import os
import asyncio
import logging
import uuid
from telegram import Update, InlineKeyboardMarkup, InlineKeyboardButton, KeyboardButton, ReplyKeyboardMarkup
from telegram.ext import ContextTypes
from core.constants import BTN_BACK
from core.state_manager import StateCache, set_state
from core.task_utils import bounded_large_upload, get_file_size_async, load_input_file, remove_file_async, track_task
from handlers.utils import safe_answer_query, safe_edit_or_reply

logger = logging.getLogger(__name__)
_ig_link_cache = StateCache(max_capacity=2000, default_ttl=3600.0)
from services.instagram import (
    DOWNLOAD_DIR as IG_DOWNLOAD_DIR,
    async_download_cdn_url,
    async_download_instagram,
    async_download_instagram_carousel,
)
from services.instagram_search import (
    IGAuthError,
    IGNotFoundError,
    IGPrivateProfileError,
    IGRateLimitError,
    IGSearchError,
    check_ig_search_rate_limit,
    extract_instagram_username,
    format_count,
    get_instagram_user_posts,
    get_instagram_user_stories,
    normalize_search_query,
    resolve_instagram_post_slides,
    search_instagram_global,
)
from services.music_identify import (
    async_extract_audio_to_mp3,
    format_identified_info_message,
    recognize_music_from_file,
)
from services.media_splitter import (
    is_audio_path,
    is_splittable_media_path,
    send_media_with_split,
)
from services.rate_limiter import user_action_lock
from core.database import (
    get_available_cloud_mb,
    reserve_cloud_quota,
    release_cloud_quota,
    record_cloud_upload,
    log_upload_success,
    log_upload_failed,
)

from core.constants import is_s3_enabled

try:
    from services.parspack_s3 import async_upload_to_s3_with_key, upload_to_s3_with_key
except ImportError:
    async_upload_to_s3_with_key = None
    upload_to_s3_with_key = None


MAX_BALE_MEDIA_BYTES = 50 * 1024 * 1024

INSTA_SEMAPHORE = asyncio.Semaphore(5)


async def start_insta_download(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    link: str,
    chat_id: str,
    *,
    keep_state: bool = True,
    media_kind: str | None = None,
    direct_image_url: str | None = None,
    direct_video_url: str | None = None,
    carousel_items: list[dict] | None = None,
) -> None:
    clean_link = link.strip()
    if keep_state:
        set_state(chat_id, "waiting_ig_link")

    if not is_s3_enabled():
        user = getattr(update, "effective_user", None)
        user_id = str(user.id) if user else chat_id
        async with user_action_lock(user_id, "insta_dl", timeout_sec=10) as acquired:
            if not acquired:
                await update.message.reply_text(
                    "⏳ درخواست شما در حال پردازش است. لطفاً صبر کنید."
                )
                return
            track_task(
                background_download_insta_link(
                    context,
                    chat_id,
                    clean_link,
                    destination="telegram",
                    media_kind=media_kind,
                    direct_image_url=direct_image_url,
                    direct_video_url=direct_video_url,
                    carousel_items=carousel_items,
                ),
                name=f"insta_tel_{chat_id}",
            )
        return

    token = uuid.uuid4().hex[:12]
    _ig_link_cache[token] = {
        "url": clean_link,
        "media_kind": media_kind,
        "image_url": direct_image_url,
        "video_url": direct_video_url,
        "carousel_items": carousel_items or [],
    }

    keyboard = [
        [
            InlineKeyboardButton("📱 بله", callback_data=f"ig_dl_tel_{token}"),
            InlineKeyboardButton(
                "☁️ فضای ابری", callback_data=f"ig_dl_cloud_{token}"
            ),
        ]
    ]

    await update.message.reply_text(
        "📍 لطفاً محل آپلود فایل را انتخاب کنید:",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


_MEDIA_KIND_BADGES = {
    "reel": "🎬 ریلز",
    "video": "🎥 ویدیو",
    "carousel": "📚 آلبوم",
    "photo": "🖼 عکس",
}

_IG_DOWNLOAD_BTN_PREFIX = "📥 دانلود اینستا "
_IG_STORY_BTN_PREFIX = "📥 دانلود استوری "
_IG_STORY_ALL_BTN = "📥 دانلود همه استوری‌ها"


def _make_reel_audio_markup(link: str, *, video_url: str | None = None) -> InlineKeyboardMarkup:
    token = uuid.uuid4().hex[:12]
    _ig_link_cache[token] = {
        "url": link,
        "video_url": video_url or "",
    }
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🎵 استخراج صدا (MP3)", callback_data=f"ig_mp3_{token}"),
                InlineKeyboardButton("🎙 تشخیص آهنگ ریلز", callback_data=f"ig_shazam_{token}"),
            ]
        ]
    )


def _build_ig_results_message_and_keyboard(
    header: str,
    items: list[dict],
    *,
    show_owner: bool = True,
) -> tuple[str, ReplyKeyboardMarkup, list[dict]]:
    lines = [header, ""]
    keyboard: list[list[KeyboardButton]] = []
    compact_items: list[dict] = []

    for i, item in enumerate(items, 1):
        badge = _MEDIA_KIND_BADGES.get(item.get("media_kind", ""), "📸 پست")
        title = item.get("title") or "بدون کپشن"
        owner = item.get("owner") or ""
        stats_parts: list[str] = []
        views_str = format_count(item.get("views"))
        likes_str = format_count(item.get("likes"))
        if views_str:
            stats_parts.append(f"👁 {views_str}")
        if likes_str:
            stats_parts.append(f"❤️ {likes_str}")

        meta_parts = [badge]
        if show_owner and owner:
            meta_parts.append(f"@{owner}")
        if stats_parts:
            meta_parts.append(" | ".join(stats_parts))

        lines.append(f"{i}. {' • '.join(meta_parts)}\n   {title}")

        btn = KeyboardButton(f"{_IG_DOWNLOAD_BTN_PREFIX}{i}")
        if i % 2 != 0:
            keyboard.append([btn])
        else:
            keyboard[-1].append(btn)

        # Keep Redis state lightweight (only what download needs)
        compact_items.append(
            {
                "url": item["url"],
                "title": title,
                "media_kind": item.get("media_kind", "post"),
                "image_url": item.get("image_url") or "",
                "video_url": item.get("video_url") or "",
                "carousel_items": (item.get("carousel_items") or [])[:10],
            }
        )

    lines.append("")
    lines.append("👇 برای دانلود هر مورد، روی دکمه شماره آن بزنید:")
    keyboard.append([KeyboardButton(BTN_BACK)])

    return (
        "\n".join(lines),
        ReplyKeyboardMarkup(keyboard, resize_keyboard=True),
        compact_items,
    )


async def handle_insta_state(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    step: str,
    text: str,
    chat_id: str,
    state_data: dict,
):
    user = getattr(update, "effective_user", None)
    user_id = str(user.id) if user else chat_id

    if step == "waiting_ig_link":
        if "instagram.com" not in text and "instagr.am" not in text:
            await update.message.reply_text("❌ لینک نامعتبر است.")
            return

        await start_insta_download(update, context, text, chat_id, keep_state=True)
        return

    if step == "waiting_ig_username":
        username = extract_instagram_username(text)
        if not username:
            await update.message.reply_text(
                "❌ یوزرنیم نامعتبر است. لطفاً یوزرنیم معتبر (مثلاً `cristiano` یا `@cristiano`) یا لینک پروفایل بفرستید."
            )
            return

        allowed, retry_after = await check_ig_search_rate_limit(user_id)
        if not allowed:
            await update.message.reply_text(
                f"⏳ سقف جستجوی اینستاگرام شما پر شده است. لطفاً {retry_after} ثانیه دیگر تلاش کنید."
            )
            return

        async with user_action_lock(user_id, "insta_search", timeout_sec=30) as acquired:
            if not acquired:
                await update.message.reply_text(
                    "⏳ جستجوی قبلی شما در حال انجام است. لطفاً صبر کنید."
                )
                return

            status_msg = await update.message.reply_text(
                f"⏳ در حال دریافت آخرین پست‌ها و ریلزهای @{username}..."
            )
            try:
                profile = await get_instagram_user_posts(username, limit=10)
            except IGPrivateProfileError as e:
                await safe_edit_or_reply(status_msg, f"🔒 {e}")
                return
            except IGNotFoundError as e:
                await safe_edit_or_reply(status_msg, f"❌ {e}")
                return
            except IGRateLimitError as e:
                await safe_edit_or_reply(status_msg, f"⚠️ {e}")
                return
            except IGAuthError as e:
                logger.warning("IG Auth error during profile lookup: %s", e)
                await safe_edit_or_reply(
                    status_msg,
                    "⚠️ سرویس جستجوی اینستاگرام موقتاً نیاز به تمدید نشست دارد. لطفاً کمی بعد تلاش کنید.",
                )
                return
            except IGSearchError as e:
                await safe_edit_or_reply(status_msg, f"❌ {e}")
                return
            except Exception:
                logger.exception("Instagram profile search failed for %s", username)
                await safe_edit_or_reply(
                    status_msg, "❌ خطایی در دریافت پست‌های پیج رخ داد."
                )
                return

        items = profile.get("items") or []
        if not items:
            await safe_edit_or_reply(
                status_msg, f"📭 پستی در پیج @{profile.get('username', username)} یافت نشد."
            )
            return

        followers_str = format_count(profile.get("followers"))
        full_name = profile.get("full_name") or profile.get("username", username)
        header = f"👤 آخرین پست‌ها و ریلزهای {full_name} (@{profile.get('username', username)})"
        if followers_str:
            header += f" • 👥 {followers_str}"

        res_text, reply_markup, compact_items = _build_ig_results_message_and_keyboard(
            header, items, show_owner=False
        )
        set_state(chat_id, "waiting_ig_selection", items=compact_items)
        try:
            await status_msg.delete()
        except Exception:
            pass
        await update.message.reply_text(res_text, reply_markup=reply_markup)
        return

    if step == "waiting_ig_global_search":
        query = normalize_search_query(text)
        if len(query) < 2:
            await update.message.reply_text(
                "❌ لطفاً حداقل ۲ کاراکتر برای جستجو وارد کنید."
            )
            return

        allowed, retry_after = await check_ig_search_rate_limit(user_id)
        if not allowed:
            await update.message.reply_text(
                f"⏳ سقف جستجوی اینستاگرام شما پر شده است. لطفاً {retry_after} ثانیه دیگر تلاش کنید."
            )
            return

        async with user_action_lock(user_id, "insta_search", timeout_sec=30) as acquired:
            if not acquired:
                await update.message.reply_text(
                    "⏳ جستجوی قبلی شما در حال انجام است. لطفاً صبر کنید."
                )
                return

            status_msg = await update.message.reply_text(
                f"⏳ در حال جستجوی ریلز و پست برای «{query}»..."
            )
            try:
                items = await search_instagram_global(query, limit=10)
            except IGRateLimitError as e:
                await safe_edit_or_reply(status_msg, f"⚠️ {e}")
                return
            except IGAuthError as e:
                logger.warning("IG Auth error during global search: %s", e)
                await safe_edit_or_reply(
                    status_msg,
                    "⚠️ سرویس جستجوی اینستاگرام موقتاً نیاز به تمدید نشست دارد. لطفاً کمی بعد تلاش کنید.",
                )
                return
            except IGSearchError as e:
                await safe_edit_or_reply(status_msg, f"❌ {e}")
                return
            except Exception:
                logger.exception("Instagram global search failed for '%s'", query)
                await safe_edit_or_reply(
                    status_msg, "❌ خطایی در جستجوی اینستاگرام رخ داد."
                )
                return

        if not items:
            await safe_edit_or_reply(
                status_msg,
                f"❌ نتیجه‌ای برای «{query}» پیدا نشد. کلمه کلیدی یا هشتگ دیگری امتحان کنید.",
            )
            return

        header = f"🔍 نتایج جستجوی اینستاگرام برای «{query}»:"
        res_text, reply_markup, compact_items = _build_ig_results_message_and_keyboard(
            header, items, show_owner=True
        )
        set_state(chat_id, "waiting_ig_selection", items=compact_items)
        try:
            await status_msg.delete()
        except Exception:
            pass
        await update.message.reply_text(res_text, reply_markup=reply_markup)
        return

    if step == "waiting_ig_selection":
        items = state_data.get("items") or []
        if not items:
            await update.message.reply_text(
                "❌ لیست منقضی شده است. لطفاً دوباره جستجو کنید."
            )
            return

        raw_num = text
        if text.startswith(_IG_DOWNLOAD_BTN_PREFIX):
            raw_num = text[len(_IG_DOWNLOAD_BTN_PREFIX):].strip()

        if raw_num.isdigit():
            index = int(raw_num) - 1
            if index < 0 or index >= len(items):
                await update.message.reply_text(
                    f"❌ لطفاً عددی بین 1 تا {len(items)} انتخاب کنید."
                )
                return

            selected = items[index]
            await start_insta_download(
                update,
                context,
                selected["url"],
                chat_id,
                keep_state=False,
                media_kind=selected.get("media_kind"),
                direct_image_url=selected.get("image_url") or None,
                direct_video_url=selected.get("video_url") or None,
                carousel_items=selected.get("carousel_items") or None,
            )
            return

        await update.message.reply_text(
            f"👇 لطفاً یکی از دکمه‌های دانلود (1 تا {len(items)}) را بزنید یا «{BTN_BACK}» را انتخاب کنید."
        )
        return

    if step == "waiting_ig_stories":
        username = extract_instagram_username(text)
        if not username:
            await update.message.reply_text(
                "❌ یوزرنیم نامعتبر است. لطفاً یوزرنیم معتبر (مثلاً `cristiano` یا `@cristiano`) یا لینک پروفایل بفرستید."
            )
            return

        allowed, retry_after = await check_ig_search_rate_limit(user_id)
        if not allowed:
            await update.message.reply_text(
                f"⏳ سقف جستجوی اینستاگرام شما پر شده است. لطفاً {retry_after} ثانیه دیگر تلاش کنید."
            )
            return

        async with user_action_lock(user_id, "insta_search", timeout_sec=30) as acquired:
            if not acquired:
                await update.message.reply_text(
                    "⏳ درخواست قبلی شما در حال انجام است. لطفاً صبر کنید."
                )
                return

            status_msg = await update.message.reply_text(
                f"⏳ در حال دریافت عکس پروفایل HD و استوری‌های @{username}..."
            )
            try:
                data = await get_instagram_user_stories(username, limit=15)
            except IGNotFoundError as e:
                await safe_edit_or_reply(status_msg, f"❌ {e}")
                return
            except IGRateLimitError as e:
                await safe_edit_or_reply(status_msg, f"⚠️ {e}")
                return
            except IGAuthError as e:
                logger.warning("IG Auth error during stories lookup: %s", e)
                await safe_edit_or_reply(
                    status_msg,
                    "⚠️ سرویس اینستاگرام موقتاً نیاز به تمدید نشست دارد. لطفاً کمی بعد تلاش کنید.",
                )
                return
            except IGSearchError as e:
                await safe_edit_or_reply(status_msg, f"❌ {e}")
                return
            except Exception:
                logger.exception("Instagram stories lookup failed for %s", username)
                await safe_edit_or_reply(
                    status_msg, "❌ خطایی در دریافت اطلاعات پیج رخ داد."
                )
                return

        # 1) Send HD profile picture + bio + followers
        full_name = data.get("full_name") or username
        followers_str = format_count(data.get("followers"))
        bio = (data.get("bio") or "").strip()
        avatar_caption_lines = [f"👤 {full_name} (@{username})"]
        if followers_str:
            avatar_caption_lines.append(f"👥 فالوور: {followers_str}")
        if bio:
            avatar_caption_lines.append(f"\n📝 {bio[:400]}")
        avatar_caption = "\n".join(avatar_caption_lines)

        avatar_url = data.get("avatar_url") or ""
        avatar_path = None
        if avatar_url:
            try:
                avatar_path = await async_download_cdn_url(avatar_url, default_ext="jpg", timeout_sec=30.0)
                if avatar_path and await asyncio.to_thread(os.path.exists, avatar_path):
                    async with bounded_large_upload():
                        media_input = await load_input_file(avatar_path, filename=f"{username}_hd.jpg")
                        try:
                            await context.bot.send_photo(
                                chat_id=chat_id,
                                photo=media_input,
                                caption=avatar_caption[:900],
                            )
                        finally:
                            del media_input
            except Exception as e:
                logger.warning("Failed sending HD avatar for %s: %s", username, e)
                await update.message.reply_text(avatar_caption)
            finally:
                await remove_file_async(avatar_path)
        else:
            await update.message.reply_text(avatar_caption)

        try:
            await status_msg.delete()
        except Exception:
            pass

        if data.get("is_private"):
            await update.message.reply_text(
                f"🔒 پیج @{username} خصوصی (Private) است؛ فقط عکس پروفایل HD و بیو قابل دریافت بود."
            )
            return

        stories = data.get("stories") or []
        if not stories:
            await update.message.reply_text(
                f"⭕ پیج @{username} در ۲۴ ساعت اخیر استوری فعالی ندارد."
            )
            return

        lines = [f"⭕ {len(stories)} استوری فعال از @{username} پیدا شد:", ""]
        keyboard: list[list[KeyboardButton]] = [[KeyboardButton(_IG_STORY_ALL_BTN)]]
        for i, st in enumerate(stories, 1):
            badge = "🎬 ویدیو" if st.get("media_kind") == "video" else "🖼 عکس"
            lines.append(f"{i}. {badge}")
            btn = KeyboardButton(f"{_IG_STORY_BTN_PREFIX}{i}")
            if i % 2 != 0:
                keyboard.append([btn])
            else:
                keyboard[-1].append(btn)
        lines.append("")
        lines.append("👇 برای دانلود، شماره استوری یا «دانلود همه استوری‌ها» را انتخاب کنید:")
        keyboard.append([KeyboardButton(BTN_BACK)])

        set_state(chat_id, "waiting_ig_story_selection", username=username, stories=stories)
        await update.message.reply_text(
            "\n".join(lines),
            reply_markup=ReplyKeyboardMarkup(keyboard, resize_keyboard=True),
        )
        return

    if step == "waiting_ig_story_selection":
        stories = state_data.get("stories") or []
        username = state_data.get("username") or "instagram"
        if not stories:
            await update.message.reply_text("❌ لیست استوری‌ها منقضی شده است. لطفاً دوباره یوزرنیم بفرستید.")
            return

        if text == _IG_STORY_ALL_BTN:
            async with user_action_lock(user_id, "insta_dl", timeout_sec=15) as acquired:
                if not acquired:
                    await update.message.reply_text("⏳ درخواست شما در حال پردازش است. لطفاً صبر کنید.")
                    return
                track_task(
                    background_download_insta_stories(context, chat_id, username, stories[:10]),
                    name=f"insta_stories_all_{chat_id}",
                )
            return

        raw_num = text
        if text.startswith(_IG_STORY_BTN_PREFIX):
            raw_num = text[len(_IG_STORY_BTN_PREFIX):].strip()

        if raw_num.isdigit():
            idx = int(raw_num) - 1
            if idx < 0 or idx >= len(stories):
                await update.message.reply_text(f"❌ لطفاً عددی بین 1 تا {len(stories)} انتخاب کنید.")
                return
            async with user_action_lock(user_id, "insta_dl", timeout_sec=10) as acquired:
                if not acquired:
                    await update.message.reply_text("⏳ درخواست شما در حال پردازش است. لطفاً صبر کنید.")
                    return
                track_task(
                    background_download_insta_stories(context, chat_id, username, [stories[idx]]),
                    name=f"insta_story_{chat_id}_{idx + 1}",
                )
            return

        await update.message.reply_text(
            f"👇 لطفاً یکی از دکمه‌های استوری (1 تا {len(stories)}) یا «{_IG_STORY_ALL_BTN}» را بزنید."
        )
        return

    if step == "waiting_ig_reel_audio":
        if "instagram.com" not in text and "instagr.am" not in text:
            await update.message.reply_text("❌ لینک اینستاگرام نامعتبر است.")
            return

        markup = _make_reel_audio_markup(text.strip())
        await update.message.reply_text(
            "🎵 کدام عملیات را روی این ریلز/ویدیو انجام دهم؟",
            reply_markup=markup,
        )
        return


async def _send_single_media_file(
    bot,
    chat_id: str,
    file_path: str,
    *,
    caption: str | None = None,
    processing_msg=None,
) -> bool:
    """Send a downloaded photo, video, or document cleanly to Bale. Returns True if video/reel."""
    ext = os.path.splitext(file_path)[1].lower()
    if ext in (".jpg", ".jpeg", ".png", ".webp"):
        async with bounded_large_upload():
            media_input = await load_input_file(file_path)
            try:
                await bot.send_photo(chat_id=chat_id, photo=media_input, caption=caption)
            finally:
                del media_input
        return False

    if is_splittable_media_path(file_path):
        media_kind = "audio" if is_audio_path(file_path) else "video"

        async def _on_splitting(size_mb: float):
            if processing_msg is not None:
                await safe_edit_or_reply(
                    processing_msg,
                    f"✂️ حجم فایل ({size_mb} مگابایت) بالای سقف مجاز بله است. در حال تقسیم به پارت‌های کوچک‌تر...",
                )

        async def _on_part(idx: int, total: int):
            if processing_msg is not None:
                await safe_edit_or_reply(
                    processing_msg,
                    f"📤 در حال ارسال پارت {idx} از {total}...",
                )

        await send_media_with_split(
            bot,
            chat_id,
            file_path,
            media_type=media_kind,
            caption=caption,
            on_splitting=_on_splitting,
            on_sending_part=_on_part,
        )
        return media_kind == "video"

    file_size_bytes = await get_file_size_async(file_path)
    if file_size_bytes > MAX_BALE_MEDIA_BYTES:
        size_mb = round(file_size_bytes / (1024 * 1024), 1)
        extra_hint = (
            "\nمی‌توانید برای ارسال فایل‌های بزرگ‌تر از گزینه «☁️ فضای ابری» استفاده کنید."
            if is_s3_enabled()
            else ""
        )
        if processing_msg is not None:
            await safe_edit_or_reply(
                processing_msg,
                f"❌ حجم فایل ({size_mb} مگابایت) از سقف مجاز پیام‌رسان بله (۵۰ مگابایت) بیشتر است.{extra_hint}",
            )
        raise ValueError("FILE_TOO_LARGE_FOR_BALE")

    async with bounded_large_upload():
        media_input = await load_input_file(file_path)
        try:
            await bot.send_document(chat_id=chat_id, document=media_input, caption=caption)
        finally:
            del media_input
    return False


async def background_download_insta_stories(
    context,
    chat_id: str,
    username: str,
    stories: list[dict],
):
    total = len(stories)
    status_msg = await context.bot.send_message(
        chat_id=chat_id,
        text=f"⏳ در حال دانلود {total} استوری از @{username}...",
    )
    sent_count = 0
    try:
        async with INSTA_SEMAPHORE:
            for idx, st in enumerate(stories, 1):
                if total > 1:
                    await safe_edit_or_reply(
                        status_msg,
                        f"📤 در حال ارسال استوری {idx} از {total}...",
                    )
                kind = st.get("media_kind") or "photo"
                url = st.get("video_url") if kind == "video" else st.get("image_url")
                if not url:
                    url = st.get("image_url") or st.get("video_url") or ""
                if not url:
                    continue

                default_ext = "mp4" if kind == "video" else "jpg"
                fpath = await async_download_cdn_url(url, default_ext=default_ext, timeout_sec=45.0)
                if not fpath:
                    continue
                try:
                    cap = f"⭕ استوری {idx}/{total} • @{username}" if total > 1 else f"⭕ استوری @{username}"
                    await _send_single_media_file(context.bot, chat_id, fpath, caption=cap)
                    sent_count += 1
                finally:
                    await remove_file_async(fpath)

                if idx < total:
                    await asyncio.sleep(0.7)

        if sent_count > 0:
            await log_upload_success("instagram", chat_id)
            try:
                await status_msg.delete()
            except Exception:
                pass
        else:
            await safe_edit_or_reply(status_msg, "❌ دانلود استوری ناموفق بود. ممکن است منقضی شده باشد.")
            await log_upload_failed("instagram", chat_id)
    except Exception as e:
        logger.error("Insta Stories DL Error | user=%s | error=%s", chat_id, e, exc_info=True)
        await safe_edit_or_reply(status_msg, "❌ خطایی در دانلود استوری رخ داد.")
        await log_upload_failed("instagram", chat_id)


async def _download_reel_and_extract_mp3(
    link: str,
    *,
    direct_video_url: str | None = None,
    max_seconds: int = 300,
) -> tuple[str | None, str | None]:
    """
    Download a Reel/video and extract MP3 audio reliably.
    Handles Instagram DASH reels where direct CDN video_url may lack an audio stream
    by automatically falling back to yt-dlp (which merges video + audio).
    Returns (mp3_path, error_reason).
    """
    img_exts = (".jpg", ".jpeg", ".png", ".webp")
    candidates: list[str] = []

    async def _try_extract(vpath: str | None) -> str | None:
        if not vpath or not await asyncio.to_thread(os.path.exists, vpath):
            return None
        if vpath.lower().endswith(img_exts):
            return None
        out_mp3 = os.path.join(IG_DOWNLOAD_DIR, f"{uuid.uuid4().hex}_reel.mp3")
        ok = await async_extract_audio_to_mp3(vpath, out_mp3, max_seconds=max_seconds)
        if ok and await asyncio.to_thread(os.path.exists, out_mp3):
            if await get_file_size_async(out_mp3) > 1024:
                return out_mp3
        await remove_file_async(out_mp3)
        return None

    try:
        # Attempt 1: fast direct CDN video URL (if provided)
        if direct_video_url:
            async with INSTA_SEMAPHORE:
                cdn_path = await async_download_cdn_url(
                    direct_video_url, default_ext="mp4", timeout_sec=45.0
                )
            if cdn_path:
                candidates.append(cdn_path)
                mp3_path = await _try_extract(cdn_path)
                if mp3_path:
                    return mp3_path, None

        # Attempt 2: yt-dlp (merges separate DASH video + audio tracks)
        async with INSTA_SEMAPHORE:
            yt_path = await async_download_instagram(link, timeout_sec=60.0)
        if yt_path:
            candidates.append(yt_path)
            if yt_path.lower().endswith(img_exts):
                return None, "no_video"
            mp3_path = await _try_extract(yt_path)
            if mp3_path:
                return mp3_path, None
            return None, "no_audio"

        return None, "download_failed"
    finally:
        for p in candidates:
            await remove_file_async(p)


async def background_extract_reel_mp3(
    context,
    chat_id: str,
    link: str,
    *,
    direct_video_url: str | None = None,
):
    status_msg = await context.bot.send_message(
        chat_id=chat_id,
        text="🎵 در حال دانلود ریلز و استخراج صدای MP3...",
    )
    mp3_path = None
    try:
        mp3_path, reason = await _download_reel_and_extract_mp3(
            link, direct_video_url=direct_video_url, max_seconds=300
        )
        if not mp3_path:
            if reason == "no_video":
                msg = "❌ این لینک عکس است و ویدیویی برای استخراج صدا ندارد."
            elif reason == "no_audio":
                msg = "❌ این ویدیو فاقد ترک صوتی (بی‌صدا) است و صدایی برای استخراج ندارد."
            else:
                msg = "❌ دانلود ویدیو برای استخراج صدا ناموفق بود."
            await safe_edit_or_reply(status_msg, msg)
            await log_upload_failed("instagram", chat_id)
            return

        await safe_edit_or_reply(status_msg, "📤 در حال ارسال فایل صوتی MP3...")
        await send_media_with_split(
            context.bot,
            chat_id,
            mp3_path,
            media_type="audio",
            filename="instagram_reel_audio.mp3",
            caption="🎵 صدای استخراج‌شده از ریلز اینستاگرام",
        )
        await log_upload_success("instagram", chat_id)
        try:
            await status_msg.delete()
        except Exception:
            pass
    except Exception as e:
        logger.error("Insta MP3 Error | user=%s | error=%s", chat_id, e, exc_info=True)
        await safe_edit_or_reply(status_msg, "❌ خطایی در استخراج صدای ریلز رخ داد.")
        await log_upload_failed("instagram", chat_id)
    finally:
        await remove_file_async(mp3_path)


async def background_identify_reel_song(
    context,
    chat_id: str,
    link: str,
    *,
    direct_video_url: str | None = None,
):
    status_msg = await context.bot.send_message(
        chat_id=chat_id,
        text="🎙 در حال دریافت ریلز و تشخیص آهنگ آن...",
    )
    mp3_path = None
    try:
        mp3_path, reason = await _download_reel_and_extract_mp3(
            link, direct_video_url=direct_video_url, max_seconds=45
        )
        if not mp3_path:
            if reason == "no_video":
                msg = "❌ این لینک عکس است و صدایی برای تشخیص آهنگ ندارد."
            elif reason == "no_audio":
                msg = "❌ این ویدیو بی‌صدا است و آهنگی برای تشخیص ندارد."
            else:
                msg = "❌ دانلود ویدیو برای تشخیص آهنگ ناموفق بود."
            await safe_edit_or_reply(status_msg, msg)
            return

        await safe_edit_or_reply(status_msg, "🔍 در حال جستجوی اثر در پایگاه داده موسیقی...")
        identified = await recognize_music_from_file(mp3_path)

        token = uuid.uuid4().hex[:12]
        _ig_link_cache[token] = {"url": link, "video_url": direct_video_url or ""}
        mp3_btn = InlineKeyboardMarkup(
            [[InlineKeyboardButton("🎵 دانلود صدای ریلز (MP3)", callback_data=f"ig_mp3_{token}")]]
        )

        if identified:
            info_text = format_identified_info_message(identified, pending_download=False)
            await safe_edit_or_reply(status_msg, info_text)
            await context.bot.send_message(
                chat_id=chat_id,
                text="👇 اگر صدای خود ریلز را هم می‌خواهید:",
                reply_markup=mp3_btn,
            )
        else:
            await safe_edit_or_reply(
                status_msg,
                "❌ آهنگ این ریلز شناسایی نشد (ممکن است صدا دیالوگ، ریمیکس یا خیلی کوتاه باشد).",
            )
            await context.bot.send_message(
                chat_id=chat_id,
                text="👇 می‌توانید صدای خود ریلز را به‌صورت MP3 دریافت کنید:",
                reply_markup=mp3_btn,
            )
    except Exception as e:
        logger.error("Insta Identify Error | user=%s | error=%s", chat_id, e, exc_info=True)
        await safe_edit_or_reply(status_msg, "❌ خطایی در تشخیص آهنگ ریلز رخ داد.")
    finally:
        await remove_file_async(mp3_path)


async def background_download_insta_link(
    context,
    chat_id,
    link: str,
    destination: str = "telegram",
    *,
    media_kind: str | None = None,
    direct_image_url: str | None = None,
    direct_video_url: str | None = None,
    carousel_items: list[dict] | None = None,
):
    processing_msg = await context.bot.send_message(
        chat_id=chat_id,
        text="⏳ در حال دانلود از اینستاگرام... لطفا کمی صبر کنید",
    )

    file_path = None
    carousel_paths: list[str] = []
    try:
        # Full Carousel path (for Telegram/Bale delivery)
        if destination != "server":
            slides = list(carousel_items or [])
            if not slides and (media_kind == "carousel" or "/p/" in link.lower()):
                try:
                    resolved = await resolve_instagram_post_slides(link)
                    if len(resolved) > 1:
                        slides = resolved
                except Exception as ce:
                    logger.debug("Carousel slide resolve skipped/failed: %s", ce)

            if len(slides) > 1:
                total_slides = min(len(slides), 10)
                await safe_edit_or_reply(
                    processing_msg,
                    f"📚 آلبوم با {total_slides} اسلاید شناسایی شد! در حال دانلود همه اسلایدها...",
                )
                async with INSTA_SEMAPHORE:
                    downloaded = await async_download_instagram_carousel(
                        slides, max_slides=total_slides, timeout_sec=45.0
                    )
                carousel_paths = [p for p, _ in downloaded]
                if downloaded:
                    sent = 0
                    for idx, (spath, _skind) in enumerate(downloaded, 1):
                        await safe_edit_or_reply(
                            processing_msg,
                            f"📤 در حال ارسال اسلاید {idx} از {len(downloaded)}...",
                        )
                        try:
                            await _send_single_media_file(
                                context.bot,
                                chat_id,
                                spath,
                                caption=f"📚 اسلاید {idx} از {len(downloaded)}",
                            )
                            sent += 1
                        except ValueError:
                            pass
                        if idx < len(downloaded):
                            await asyncio.sleep(0.6)
                    if sent > 0:
                        await log_upload_success("instagram", chat_id)
                        try:
                            await processing_msg.delete()
                        except Exception:
                            pass
                        return

        async with INSTA_SEMAPHORE:
            file_path = await async_download_instagram(
                link,
                timeout_sec=60.0,
                media_kind=media_kind,
                direct_image_url=direct_image_url,
                direct_video_url=direct_video_url,
            )

        if file_path and await asyncio.to_thread(os.path.exists, file_path):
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
                            f"حجم فایل: {file_size_mb} مگابایت\n"
                            f"فضای باقیمانده شما: {round(user_storage_mb, 2)} مگابایت\n\n"
                            f"لطفاً برای ارتقای حجم ابری خود از طریق منوی فروشگاه اقدام کنید."
                        ),
                    )
                    return

            try:
                await processing_msg.edit_text(
                    "📤 دانلود تکمیل شد! در حال آپلود..."
                )
            except Exception:
                pass

            if destination == "server":
                progress_dict = {"text": "شروع آپلود ابری...", "is_finished": False}

                try:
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
                        text=f"✅ فایل با موفقیت در فضای ابری ذخیره شد:\n\n📉 حجم کسر شده: {file_size_mb} مگابایت\n⏳ لینک دانلود تا 3 ساعت معتبر است.\n\n🔗 [لینک دانلود]({s3_url})",
                        parse_mode="Markdown",
                    )
                    await log_upload_success("instagram", chat_id)
                    try:
                        await processing_msg.delete()
                    except Exception:
                        pass
                else:
                    await release_cloud_quota(chat_id, file_size_mb)
                    await context.bot.send_message(
                        chat_id=chat_id,
                        text="❌ خطا در آپلود ابری.",
                    )
                    await log_upload_failed("instagram", chat_id)

            else:
                try:
                    sent_as_video = await _send_single_media_file(
                        context.bot,
                        chat_id,
                        file_path,
                        processing_msg=processing_msg,
                    )
                except ValueError:
                    await log_upload_failed("instagram", chat_id)
                    return

                await log_upload_success("instagram", chat_id)

                try:
                    await processing_msg.delete()
                except Exception:
                    pass

                # Offer instant Reel -> MP3 & Song Identify buttons below every video/reel
                if sent_as_video:
                    try:
                        await context.bot.send_message(
                            chat_id=chat_id,
                            text="🎵 ابزارهای صوتی برای این ویدیو/ریلز:",
                            reply_markup=_make_reel_audio_markup(
                                link, video_url=direct_video_url
                            ),
                        )
                    except Exception:
                        pass
        else:
            await processing_msg.edit_text(
                "❌ دانلود شکست خورد. ممکن است پیج پرایوت باشد."
            )
            await log_upload_failed("instagram", chat_id)

    except asyncio.TimeoutError:
        await safe_edit_or_reply(
            processing_msg,
            "⏳ زمان درخواست به پایان رسید (بیش از ۶۰ ثانیه).",
        )
        await log_upload_failed("instagram", chat_id)
    except Exception as e:
        logger.error("Insta DL Error | user=%s | error=%s", chat_id, e, exc_info=True)
        await safe_edit_or_reply(processing_msg, "❌ خطای غیرمنتظره‌ای رخ داد.")
        await log_upload_failed("instagram", chat_id)
    finally:
        await remove_file_async(file_path)
        for cp in carousel_paths:
            await remove_file_async(cp)


async def handle_insta_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await safe_answer_query(query)

    data = query.data
    chat_id = str(update.effective_chat.id)
    user_id = str(update.effective_user.id)

    async with user_action_lock(user_id, "insta_dl", timeout_sec=10) as acquired:
        if not acquired:
            await query.message.reply_text("⏳ درخواست شما در حال پردازش است. لطفاً صبر کنید.")
            return

        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass

        def _resolve_ig_entry(raw_payload: str) -> dict | None:
            if raw_payload.startswith(("http://", "https://")):
                return {"url": raw_payload}
            cached = _ig_link_cache.get(raw_payload)
            if isinstance(cached, dict) and cached.get("url"):
                return cached
            if isinstance(cached, str) and cached:
                return {"url": cached}
            return None

        if data.startswith("ig_dl_tel_"):
            entry = _resolve_ig_entry(data.split("ig_dl_tel_", 1)[1])
            if not entry:
                await query.message.reply_text("❌ نشست منقضی شده است. لطفاً لینک را دوباره بفرستید.")
                return
            track_task(
                background_download_insta_link(
                    context,
                    chat_id,
                    entry["url"],
                    destination="telegram",
                    media_kind=entry.get("media_kind"),
                    direct_image_url=entry.get("image_url"),
                    direct_video_url=entry.get("video_url"),
                    carousel_items=entry.get("carousel_items"),
                ),
                name=f"insta_tel_{chat_id}",
            )

        elif data.startswith("ig_dl_cloud_"):
            if not is_s3_enabled():
                await query.message.reply_text("❌ آپلود در فضای ابری در حال حاضر غیرفعال است.")
                return
            entry = _resolve_ig_entry(data.split("ig_dl_cloud_", 1)[1])
            if not entry:
                await query.message.reply_text("❌ نشست منقضی شده است. لطفاً لینک را دوباره بفرستید.")
                return
            track_task(
                background_download_insta_link(
                    context,
                    chat_id,
                    entry["url"],
                    destination="server",
                    media_kind=entry.get("media_kind"),
                    direct_image_url=entry.get("image_url"),
                    direct_video_url=entry.get("video_url"),
                ),
                name=f"insta_cloud_{chat_id}",
            )

        elif data.startswith("ig_mp3_"):
            entry = _resolve_ig_entry(data.split("ig_mp3_", 1)[1])
            if not entry:
                await query.message.reply_text("❌ نشست منقضی شده است. لطفاً لینک ریلز را دوباره بفرستید.")
                return
            track_task(
                background_extract_reel_mp3(
                    context,
                    chat_id,
                    entry["url"],
                    direct_video_url=entry.get("video_url") or None,
                ),
                name=f"insta_mp3_{chat_id}",
            )

        elif data.startswith("ig_shazam_"):
            entry = _resolve_ig_entry(data.split("ig_shazam_", 1)[1])
            if not entry:
                await query.message.reply_text("❌ نشست منقضی شده است. لطفاً لینک ریلز را دوباره بفرستید.")
                return
            track_task(
                background_identify_reel_song(
                    context,
                    chat_id,
                    entry["url"],
                    direct_video_url=entry.get("video_url") or None,
                ),
                name=f"insta_shazam_{chat_id}",
            )
