# handlers/states/state_twitter.py
"""
High-scale Telegram/Bale state & callback handlers for Twitter / X:
- Latest tweets of a user (@username)
- Global search in X (Top & Latest toggle)
- Full chronological Thread Reader (with media download, .txt export, and Persian translation)
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import uuid
from typing import Any

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputFile,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.ext import ContextTypes

from core.constants import BTN_BACK, is_s3_enabled
from core.database import (
    get_twitter_usage,
    increment_twitter_usage,
    is_vip,
    log_upload_failed,
)
from core.limits import get_limit
from core.state_manager import StateCache, set_state
from core.task_utils import (
    bounded_large_upload,
    get_file_size_async,
    load_input_file,
    remove_file_async,
    track_task,
)
from handlers.ensure_membership import ensure_membership
from handlers.utils import safe_answer_query, safe_edit_or_reply
from services.media_splitter import (
    is_audio_path,
    is_splittable_media_path,
    send_media_with_split,
)
from services.rate_limiter import user_action_lock
from services.translator import async_translate_text
from services.twitter import (
    TwitterAuthError,
    TwitterError,
    TwitterNotFoundError,
    TwitterProtectedError,
    TwitterRateLimitError,
    async_download_twitter_media,
    check_twitter_rate_limit,
    extract_tweet_id,
    extract_twitter_username,
    format_count,
    get_twitter_thread,
    get_twitter_user_tweets,
    normalize_search_query,
    search_twitter,
)

logger = logging.getLogger(__name__)

MAX_BALE_MEDIA_BYTES = 50 * 1024 * 1024
_MAX_MSG_LEN = 3800
_X_TWEET_BTN_PREFIX = "🐦 توییت "

# Bounded LRU+TTL caches for callback payloads (safe under high concurrency)
_x_action_cache = StateCache(max_capacity=4000, default_ttl=3600.0)
_x_search_toggle_cache = StateCache(max_capacity=2000, default_ttl=1800.0)
_pending_x_ops: dict[str, int] = {}


async def _check_twitter_daily_limit(reply_target, user_id: str) -> bool:
    vip, used = await asyncio.gather(
        is_vip(user_id),
        get_twitter_usage(user_id),
    )
    max_allowed = get_limit("twitter_usage", vip)
    pending = _pending_x_ops.get(str(user_id), 0)
    if used + pending >= max_allowed:
        await reply_target.reply_text(
            f"❌ محدودیت استفاده روزانه توییتر / X شما ({max_allowed} بار موفق) به پایان رسیده است.\n"
            "💡 سقف روزانه: ۵ بار برای کاربران رایگان و ۳۰ بار برای اشتراک پرو."
        )
        return False
    return True


# =========================================================
# Formatting Helpers
# =========================================================


def _media_badge(media: list[dict[str, Any]] | None) -> str:
    if not media:
        return "💬 متن"
    types = [str(m.get("type") or "") for m in media]
    if "video" in types:
        return "🎬 ویدیو"
    if "gif" in types:
        return "🎞 GIF"
    if len(types) > 1:
        return f"🖼 {len(types)} عکس"
    return "🖼 عکس"


def _format_stats_line(item: dict[str, Any]) -> str:
    parts: list[str] = []
    for icon, key in (("👁", "views"), ("❤️", "likes"), ("🔁", "retweets"), ("💬", "replies")):
        s = format_count(item.get(key))
        if s:
            parts.append(f"{icon} {s}")
    return " | ".join(parts)


def _split_long_message(text: str, max_len: int = _MAX_MSG_LEN) -> list[str]:
    if len(text) <= max_len:
        return [text]
    chunks: list[str] = []
    current: list[str] = []
    cur_len = 0
    for block in text.split("\n\n"):
        piece = block.strip()
        if not piece:
            continue
        add_len = len(piece) + (2 if current else 0)
        if cur_len + add_len <= max_len:
            current.append(piece)
            cur_len += add_len
        else:
            if current:
                chunks.append("\n\n".join(current))
                current = []
                cur_len = 0
            if len(piece) <= max_len:
                current.append(piece)
                cur_len = len(piece)
            else:
                for i in range(0, len(piece), max_len - 50):
                    chunks.append(piece[i : i + max_len - 50])
    if current:
        chunks.append("\n\n".join(current))
    return chunks or [text[:max_len]]


def _build_tweets_list_ui(
    header: str,
    items: list[dict[str, Any]],
    *,
    show_author: bool = True,
) -> tuple[str, ReplyKeyboardMarkup, list[dict[str, Any]]]:
    lines = [header, ""]
    keyboard: list[list[KeyboardButton]] = []
    compact_items: list[dict[str, Any]] = []

    for i, item in enumerate(items, 1):
        badge = _media_badge(item.get("media"))
        author = item.get("author_handle") or ""
        stats = _format_stats_line(item)
        meta = [badge]
        if show_author and author:
            meta.append(f"@{author}")
        if stats:
            meta.append(stats)

        preview = item.get("preview") or "بدون متن"
        lines.append(f"{i}. {' • '.join(meta)}\n   {preview}")

        btn = KeyboardButton(f"{_X_TWEET_BTN_PREFIX}{i}")
        if i % 2 != 0:
            keyboard.append([btn])
        else:
            keyboard[-1].append(btn)

        # Keep Redis state compact (cap stored media variants & text length)
        compact_items.append(
            {
                "id": item["id"],
                "url": item["url"],
                "author_handle": author,
                "author_name": item.get("author_name") or author,
                "is_verified": bool(item.get("is_verified")),
                "text": (item.get("text") or "")[:3500],
                "likes": item.get("likes") or 0,
                "retweets": item.get("retweets") or 0,
                "replies": item.get("replies") or 0,
                "views": item.get("views") or 0,
                "created_at": item.get("created_at") or "",
                "media": (item.get("media") or [])[:4],
                "quoted": item.get("quoted"),
            }
        )

    lines.append("")
    lines.append("👇 برای مشاهده کامل، دانلود مدیا یا ترجمه، شماره توییت را انتخاب کنید:")
    keyboard.append([KeyboardButton(BTN_BACK)])

    full_text = "\n".join(lines)
    if len(full_text) > _MAX_MSG_LEN:
        full_text = full_text[: _MAX_MSG_LEN - 40].rstrip() + "\n\n👇 شماره توییت را انتخاب کنید:"

    return full_text, ReplyKeyboardMarkup(keyboard, resize_keyboard=True), compact_items


def _format_single_tweet_detail(item: dict[str, Any]) -> str:
    verified = " ☑️" if item.get("is_verified") else ""
    name = item.get("author_name") or item.get("author_handle") or "کاربر X"
    handle = item.get("author_handle") or ""
    header = f"𝕏 {name}{verified}" + (f" (@{handle})" if handle else "")

    parts = [header]
    if item.get("created_at"):
        parts.append(f"🕒 {item['created_at']}")

    body = (item.get("text") or "").strip()
    if body:
        parts.append("")
        parts.append(body)

    quoted = item.get("quoted")
    if isinstance(quoted, dict) and quoted.get("text"):
        q_handle = quoted.get("author_handle") or ""
        q_header = f"💬 نقل‌قول از @{q_handle}:" if q_handle else "💬 توییت نقل‌شده:"
        parts.append("")
        parts.append(f"{q_header}\n{quoted['text']}")

    stats = _format_stats_line(item)
    if stats:
        parts.append("")
        parts.append(stats)

    if item.get("url"):
        parts.append(f"🔗 {item['url']}")

    return "\n".join(parts)


def _format_thread_text(thread: dict[str, Any]) -> str:
    tweets = thread.get("tweets") or []
    total = len(tweets)
    verified = " ☑️" if thread.get("is_verified") else ""
    name = thread.get("author_name") or thread.get("author_handle") or "کاربر X"
    handle = thread.get("author_handle") or ""

    title = (
        f"🧵 رشته توییت ({total} توییت) از {name}{verified}"
        if total > 1
        else f"𝕏 توییت از {name}{verified}"
    )
    if handle:
        title += f" (@{handle})"

    blocks: list[str] = [title]
    if thread.get("partial_fallback"):
        blocks.append("ℹ️ به دلیل محدودیت موقت نشست، فقط توییت اصلی نمایش داده شد.")

    for idx, tw in enumerate(tweets, 1):
        prefix = f"📌 [{idx}/{total}]" if total > 1 else "📌"
        media_note = f" ({_media_badge(tw.get('media'))})" if tw.get("media") else ""
        body = (tw.get("text") or "").strip() or "(فقط رسانه)"
        entry_lines = [f"{prefix}{media_note}", body]

        quoted = tw.get("quoted")
        if isinstance(quoted, dict) and quoted.get("text"):
            qh = quoted.get("author_handle") or ""
            entry_lines.append(f"↳ نقل‌قول از @{qh}: {quoted['text']}")

        blocks.append("\n".join(entry_lines))

    root = tweets[0] if tweets else {}
    stats = _format_stats_line(root)
    footer_lines: list[str] = []
    if stats:
        footer_lines.append(stats)
    if thread.get("url"):
        footer_lines.append(f"🔗 {thread['url']}")
    if footer_lines:
        blocks.append("\n".join(footer_lines))

    return "\n\n".join(blocks)


def _collect_thread_media(thread: dict[str, Any], max_items: int = 10) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    for tw in thread.get("tweets") or []:
        for m in tw.get("media") or []:
            if len(collected) >= max_items:
                return collected
            collected.append({**m, "_tweet_url": tw.get("url") or thread.get("url") or ""})
    return collected


# =========================================================
# Media Sender (Bale 50MB + Auto-Splitter Support)
# =========================================================


async def _send_x_media_file(
    bot,
    chat_id: str,
    file_path: str,
    media_type: str,
    *,
    caption: str | None = None,
    processing_msg=None,
) -> None:
    ext = os.path.splitext(file_path)[1].lower()
    if media_type == "photo" or ext in (".jpg", ".jpeg", ".png", ".webp"):
        async with bounded_large_upload():
            media_input = await load_input_file(file_path)
            try:
                await bot.send_photo(chat_id=chat_id, photo=media_input, caption=caption)
            finally:
                del media_input
        return

    if is_splittable_media_path(file_path):
        kind = "audio" if is_audio_path(file_path) else "video"

        async def _on_splitting(size_mb: float):
            if processing_msg is not None:
                await safe_edit_or_reply(
                    processing_msg,
                    f"✂️ حجم ویدیو ({size_mb} مگابایت) بالای سقف مجاز بله است. در حال تقسیم به پارت‌های کوچک‌تر...",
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
            media_type=kind,
            caption=caption,
            on_splitting=_on_splitting,
            on_sending_part=_on_part,
        )
        return

    fsize = await get_file_size_async(file_path)
    if fsize > MAX_BALE_MEDIA_BYTES:
        size_mb = round(fsize / (1024 * 1024), 1)
        extra = (
            "\nمی‌توانید از فضای ابری استفاده کنید." if is_s3_enabled() else ""
        )
        if processing_msg is not None:
            await safe_edit_or_reply(
                processing_msg,
                f"❌ حجم فایل ({size_mb} مگابایت) از سقف مجاز بله (۵۰ مگابایت) بیشتر است.{extra}",
            )
        raise ValueError("FILE_TOO_LARGE_FOR_BALE")

    async with bounded_large_upload():
        media_input = await load_input_file(file_path)
        try:
            await bot.send_document(chat_id=chat_id, document=media_input, caption=caption)
        finally:
            del media_input


async def _background_send_media(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: str,
    media_items: list[dict[str, Any]],
    tweet_url: str,
    *,
    user_id: str | None = None,
    counted_pending: bool = False,
) -> None:
    uid = str(user_id or chat_id)
    processing_msg = await context.bot.send_message(
        chat_id=chat_id,
        text=f"⏳ در حال دانلود {len(media_items)} فایل رسانه از X...",
    )
    downloaded: list[tuple[str, str]] = []
    try:
        downloaded = await async_download_twitter_media(
            media_items,
            tweet_url=tweet_url,
            max_items=min(len(media_items), 10),
        )
        if not downloaded:
            await safe_edit_or_reply(
                processing_msg,
                "❌ دانلود رسانه از X با خطا مواجه شد. لطفاً کمی بعد دوباره تلاش کنید.",
            )
            await log_upload_failed("twitter", chat_id)
            return

        sent = 0
        total = len(downloaded)
        for idx, (path, mtype) in enumerate(downloaded, 1):
            if total > 1:
                await safe_edit_or_reply(
                    processing_msg,
                    f"📤 در حال ارسال فایل {idx} از {total}...",
                )
            else:
                await safe_edit_or_reply(processing_msg, "📤 دانلود تکمیل شد! در حال ارسال...")

            caption = f"𝕏 رسانه {idx} از {total}" if total > 1 else "𝕏 دانلود شده از X"
            try:
                await _send_x_media_file(
                    context.bot,
                    chat_id,
                    path,
                    mtype,
                    caption=caption,
                    processing_msg=processing_msg,
                )
                sent += 1
            except ValueError:
                pass
            if idx < total:
                await asyncio.sleep(0.5)

        if sent > 0:
            await increment_twitter_usage(uid)
            try:
                await processing_msg.delete()
            except Exception:
                pass
        else:
            await log_upload_failed("twitter", chat_id)
    except Exception as e:
        logger.error("Twitter media send failed | user=%s | error=%s", chat_id, e, exc_info=True)
        await safe_edit_or_reply(processing_msg, "❌ خطایی هنگام ارسال رسانه رخ داد.")
        await log_upload_failed("twitter", chat_id)
    finally:
        if counted_pending:
            rem = _pending_x_ops.get(uid, 0) - 1
            if rem <= 0:
                _pending_x_ops.pop(uid, None)
            else:
                _pending_x_ops[uid] = rem
        for path, _ in downloaded:
            await remove_file_async(path)


# =========================================================
# Reusable Feature Entrypoints (also called by smart_link.py)
# =========================================================


async def run_twitter_user_tweets(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    raw_input: str,
    chat_id: str,
) -> None:
    user = getattr(update, "effective_user", None)
    user_id = str(user.id) if user else chat_id

    username = extract_twitter_username(raw_input)
    if not username:
        await update.message.reply_text(
            "❌ یوزرنیم نامعتبر است. لطفاً یوزرنیم معتبر (مثلاً `OpenAI` یا `@elonmusk`) یا لینک پروفایل بفرستید."
        )
        return

    allowed, retry_after = await check_twitter_rate_limit(user_id)
    if not allowed:
        await update.message.reply_text(
            f"⏳ سقف درخواست‌های X شما پر شده است. لطفاً {retry_after} ثانیه دیگر تلاش کنید."
        )
        return

    if not await _check_twitter_daily_limit(update.message, user_id):
        return

    async with user_action_lock(user_id, "x_query", timeout_sec=25) as acquired:
        if not acquired:
            await update.message.reply_text("⏳ درخواست قبلی شما در حال پردازش است. لطفاً صبر کنید.")
            return

        status_msg = await update.message.reply_text(
            f"⏳ در حال دریافت آخرین توییت‌های @{username}..."
        )
        try:
            profile = await get_twitter_user_tweets(username, limit=10)
        except TwitterProtectedError as e:
            await safe_edit_or_reply(status_msg, f"🔒 {e}")
            await log_upload_failed("twitter", chat_id)
            return
        except TwitterNotFoundError as e:
            await safe_edit_or_reply(status_msg, f"❌ {e}")
            await log_upload_failed("twitter", chat_id)
            return
        except TwitterRateLimitError as e:
            await safe_edit_or_reply(status_msg, f"⚠️ {e}")
            await log_upload_failed("twitter", chat_id)
            return
        except TwitterAuthError as e:
            logger.warning("Twitter Auth error for @%s: %s", username, e)
            await safe_edit_or_reply(
                status_msg,
                "⚠️ سرویس X موقتاً نیاز به تمدید نشست (کوکی) دارد. لطفاً کمی بعد تلاش کنید.",
            )
            await log_upload_failed("twitter", chat_id)
            return
        except TwitterError as e:
            await safe_edit_or_reply(status_msg, f"❌ {e}")
            await log_upload_failed("twitter", chat_id)
            return
        except Exception:
            logger.exception("Unexpected error fetching X user tweets for @%s", username)
            await safe_edit_or_reply(status_msg, "❌ خطای غیرمنتظره‌ای در دریافت توییت‌ها رخ داد.")
            await log_upload_failed("twitter", chat_id)
            return

    items = profile.get("items") or []
    if not items:
        await safe_edit_or_reply(
            status_msg, f"📭 توییتی در حساب @{profile.get('username', username)} یافت نشد."
        )
        return

    verified = " ☑️" if profile.get("is_verified") else ""
    followers_str = format_count(profile.get("followers"))
    display_name = profile.get("name") or profile.get("username", username)
    header = f"👤 آخرین توییت‌های {display_name}{verified} (@{profile.get('username', username)})"
    if followers_str:
        header += f" • 👥 {followers_str}"

    res_text, reply_markup, compact_items = _build_tweets_list_ui(
        header, items, show_author=False
    )
    set_state(chat_id, "waiting_x_selection", items=compact_items)
    await increment_twitter_usage(user_id)

    try:
        await status_msg.delete()
    except Exception:
        pass
    await update.message.reply_text(res_text, reply_markup=reply_markup)


async def run_twitter_search(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    raw_query: str,
    chat_id: str,
    *,
    product: str = "Top",
    reply_target=None,
) -> None:
    user = getattr(update, "effective_user", None)
    user_id = str(user.id) if user else chat_id
    target_msg = reply_target or update.message

    query = normalize_search_query(raw_query)
    if len(query) < 2:
        await target_msg.reply_text("❌ لطفاً حداقل ۲ کاراکتر برای جستجو وارد کنید.")
        return

    allowed, retry_after = await check_twitter_rate_limit(user_id)
    if not allowed:
        await target_msg.reply_text(
            f"⏳ سقف درخواست‌های X شما پر شده است. لطفاً {retry_after} ثانیه دیگر تلاش کنید."
        )
        return

    if not await _check_twitter_daily_limit(target_msg, user_id):
        return

    async with user_action_lock(user_id, "x_query", timeout_sec=25) as acquired:
        if not acquired:
            await target_msg.reply_text("⏳ درخواست قبلی شما در حال پردازش است. لطفاً صبر کنید.")
            return

        mode_label = "جدیدترین‌ها" if product.lower() == "latest" else "محبوب‌ترین‌ها"
        status_msg = await target_msg.reply_text(
            f"⏳ در حال جستجو در X برای «{query}» ({mode_label})..."
        )
        try:
            items = await search_twitter(query, product=product, limit=10)
        except TwitterRateLimitError as e:
            await safe_edit_or_reply(status_msg, f"⚠️ {e}")
            await log_upload_failed("twitter", chat_id)
            return
        except TwitterAuthError as e:
            logger.warning("Twitter Auth error during search '%s': %s", query, e)
            await safe_edit_or_reply(
                status_msg,
                "⚠️ سرویس X موقتاً نیاز به تمدید نشست (کوکی) دارد. لطفاً کمی بعد تلاش کنید.",
            )
            await log_upload_failed("twitter", chat_id)
            return
        except TwitterError as e:
            await safe_edit_or_reply(status_msg, f"❌ {e}")
            await log_upload_failed("twitter", chat_id)
            return
        except Exception:
            logger.exception("Unexpected error during X search '%s'", query)
            await safe_edit_or_reply(status_msg, "❌ خطایی در جستجوی X رخ داد.")
            await log_upload_failed("twitter", chat_id)
            return

    if not items:
        await safe_edit_or_reply(
            status_msg,
            f"❌ نتیجه‌ای برای «{query}» در X پیدا نشد. عبارت دیگری امتحان کنید.",
        )
        return

    header = f"🔍 نتایج جستجوی X ({mode_label}) برای «{query}»:"
    res_text, reply_markup, compact_items = _build_tweets_list_ui(
        header, items, show_author=True
    )
    set_state(chat_id, "waiting_x_selection", items=compact_items)
    await increment_twitter_usage(user_id)

    try:
        await status_msg.delete()
    except Exception:
        pass

    await target_msg.reply_text(res_text, reply_markup=reply_markup)

    # Inline button to switch between Top and Latest results cleanly
    next_product = "Top" if product.lower() == "latest" else "Latest"
    toggle_label = "🔥 نمایش محبوب‌ترین‌ها (Top)" if next_product == "Top" else "🕒 نمایش جدیدترین‌ها (Latest)"
    toggle_token = uuid.uuid4().hex[:12]
    _x_search_toggle_cache[toggle_token] = {
        "chat_id": chat_id,
        "query": query,
        "product": next_product,
    }
    await target_msg.reply_text(
        "🔄 تغییر ترتیب نمایش نتایج:",
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton(toggle_label, callback_data=f"x_srch_{toggle_token}")]]
        ),
    )


async def run_twitter_thread_reader(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    raw_input: str,
    chat_id: str,
    *,
    reply_target=None,
) -> None:
    user = getattr(update, "effective_user", None)
    user_id = str(user.id) if user else chat_id
    target_msg = reply_target or update.message

    text_in = (raw_input or "").strip()
    if not extract_tweet_id(text_in) and "t.co/" not in text_in.lower():
        await target_msg.reply_text(
            "❌ لینک توییت نامعتبر است.\n"
            "لطفاً لینک معتبر مثل `https://x.com/user/status/1234567890` ارسال کنید."
        )
        return

    allowed, retry_after = await check_twitter_rate_limit(user_id)
    if not allowed:
        await target_msg.reply_text(
            f"⏳ سقف درخواست‌های X شما پر شده است. لطفاً {retry_after} ثانیه دیگر تلاش کنید."
        )
        return

    if not await _check_twitter_daily_limit(target_msg, user_id):
        return

    async with user_action_lock(user_id, "x_thread", timeout_sec=30) as acquired:
        if not acquired:
            await target_msg.reply_text("⏳ درخواست قبلی شما در حال پردازش است. لطفاً صبر کنید.")
            return

        status_msg = await target_msg.reply_text("🧵 در حال استخراج رشته توییت از X...")
        try:
            thread = await get_twitter_thread(text_in, max_tweets=25)
        except TwitterNotFoundError as e:
            await safe_edit_or_reply(status_msg, f"❌ {e}")
            await log_upload_failed("twitter", chat_id)
            return
        except TwitterRateLimitError as e:
            await safe_edit_or_reply(status_msg, f"⚠️ {e}")
            await log_upload_failed("twitter", chat_id)
            return
        except TwitterAuthError as e:
            logger.warning("Twitter Auth error reading thread: %s", e)
            await safe_edit_or_reply(
                status_msg,
                "⚠️ سرویس X موقتاً نیاز به تمدید نشست (کوکی) دارد. لطفاً کمی بعد تلاش کنید.",
            )
            await log_upload_failed("twitter", chat_id)
            return
        except TwitterError as e:
            await safe_edit_or_reply(status_msg, f"❌ {e}")
            await log_upload_failed("twitter", chat_id)
            return
        except Exception:
            logger.exception("Unexpected error reading X thread")
            await safe_edit_or_reply(status_msg, "❌ خطایی در خواندن رشته توییت رخ داد.")
            await log_upload_failed("twitter", chat_id)
            return

    full_text = _format_thread_text(thread)
    chunks = _split_long_message(full_text)
    all_media = _collect_thread_media(thread, max_items=10)

    token = uuid.uuid4().hex[:12]
    _x_action_cache[token] = {
        "chat_id": chat_id,
        "kind": "thread",
        "url": thread.get("url") or "",
        "author_handle": thread.get("author_handle") or "x_user",
        "root_id": thread.get("root_id") or "",
        "full_text": full_text,
        "media": all_media,
    }

    buttons: list[list[InlineKeyboardButton]] = []
    if all_media:
        buttons.append(
            [
                InlineKeyboardButton(
                    f"📥 دانلود رسانه‌های رشته ({len(all_media)} فایل)",
                    callback_data=f"x_media_{token}",
                )
            ]
        )
    buttons.append(
        [
            InlineKeyboardButton("🔤 ترجمه به فارسی", callback_data=f"x_tr_{token}"),
            InlineKeyboardButton("📄 فایل متنی (.txt)", callback_data=f"x_txt_{token}"),
        ]
    )

    try:
        await status_msg.delete()
    except Exception:
        pass

    for idx, chunk in enumerate(chunks):
        is_last = idx == len(chunks) - 1
        await target_msg.reply_text(
            chunk,
            reply_markup=InlineKeyboardMarkup(buttons) if is_last else None,
        )
        if not is_last:
            await asyncio.sleep(0.35)

    await increment_twitter_usage(user_id)


# =========================================================
# Main State Dispatcher (`waiting_x*`)
# =========================================================


async def handle_twitter_state(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    step: str,
    text: str,
    chat_id: str,
    state_data: dict,
):
    if step == "waiting_x_username":
        await run_twitter_user_tweets(update, context, text, chat_id)
        return

    if step == "waiting_x_search":
        await run_twitter_search(update, context, text, chat_id, product="Top")
        return

    if step == "waiting_x_thread":
        await run_twitter_thread_reader(update, context, text, chat_id)
        return

    if step == "waiting_x_selection":
        items = state_data.get("items") or []
        if not items:
            await update.message.reply_text(
                "❌ لیست منقضی شده است. لطفاً دوباره از منوی توییتر / X اقدام کنید."
            )
            return

        raw_num = text
        if text.startswith(_X_TWEET_BTN_PREFIX):
            raw_num = text[len(_X_TWEET_BTN_PREFIX) :].strip()

        if raw_num.isdigit():
            idx = int(raw_num) - 1
            if idx < 0 or idx >= len(items):
                await update.message.reply_text(
                    f"❌ لطفاً عددی بین 1 تا {len(items)} انتخاب کنید."
                )
                return

            selected = items[idx]
            detail_text = _format_single_tweet_detail(selected)
            media_list = selected.get("media") or []

            token = uuid.uuid4().hex[:12]
            _x_action_cache[token] = {
                "chat_id": chat_id,
                "kind": "tweet",
                "url": selected.get("url") or "",
                "author_handle": selected.get("author_handle") or "x_user",
                "root_id": selected.get("id") or "",
                "full_text": selected.get("text") or detail_text,
                "media": media_list,
            }

            buttons: list[list[InlineKeyboardButton]] = []
            if media_list:
                buttons.append(
                    [
                        InlineKeyboardButton(
                            f"📥 دانلود رسانه ({_media_badge(media_list)})",
                            callback_data=f"x_media_{token}",
                        )
                    ]
                )
            buttons.append(
                [
                    InlineKeyboardButton("🧵 خواندن رشته توییت", callback_data=f"x_thrd_{token}"),
                    InlineKeyboardButton("🔤 ترجمه فارسی", callback_data=f"x_tr_{token}"),
                ]
            )

            chunks = _split_long_message(detail_text)
            for ci, ch in enumerate(chunks):
                await update.message.reply_text(
                    ch,
                    reply_markup=InlineKeyboardMarkup(buttons) if ci == len(chunks) - 1 else None,
                )
            return

        await update.message.reply_text(
            f"👇 لطفاً یکی از دکمه‌های توییت (1 تا {len(items)}) را بزنید یا «{BTN_BACK}» را انتخاب کنید."
        )
        return


# =========================================================
# Inline Callback Handler (`x_media_`, `x_tr_`, `x_txt_`, `x_thrd_`, `x_srch_`)
# =========================================================


async def handle_twitter_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await safe_answer_query(query)

    if not await ensure_membership(update, context):
        return

    data = query.data or ""
    chat_id = str(query.message.chat_id)
    user = update.effective_user
    user_id = str(user.id) if user else chat_id

    # 1. Search Top/Latest toggle
    if data.startswith("x_srch_"):
        token = data.split("x_srch_", 1)[1]
        entry = _x_search_toggle_cache.get(token)
        if not entry or str(entry.get("chat_id")) != chat_id:
            await query.message.reply_text("❌ نشست جستجو منقضی شده است. لطفاً دوباره جستجو کنید.")
            return
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        await run_twitter_search(
            update,
            context,
            entry["query"],
            chat_id,
            product=entry["product"],
            reply_target=query.message,
        )
        return

    # 2. Actions bound to a cached tweet/thread token
    action = ""
    token = ""
    for prefix in ("x_media_", "x_tr_", "x_txt_", "x_thrd_"):
        if data.startswith(prefix):
            action = prefix
            token = data[len(prefix) :]
            break

    if not action or not token:
        return

    entry = _x_action_cache.get(token)
    if not entry or str(entry.get("chat_id")) != chat_id:
        await query.message.reply_text("❌ نشست منقضی شده است. لطفاً درخواست را دوباره ارسال کنید.")
        return

    if action == "x_media_":
        media_items = entry.get("media") or []
        if not media_items:
            await query.message.reply_text("ℹ️ این توییت رسانه‌ای برای دانلود ندارد.")
            return
        if not await _check_twitter_daily_limit(query.message, user_id):
            return
        async with user_action_lock(user_id, "x_dl", timeout_sec=10) as acquired:
            if not acquired:
                await query.message.reply_text("⏳ دانلود قبلی شما در حال انجام است. لطفاً صبر کنید.")
                return
            _pending_x_ops[user_id] = _pending_x_ops.get(user_id, 0) + 1
            track_task(
                _background_send_media(
                    context,
                    chat_id,
                    media_items,
                    entry.get("url") or "",
                    user_id=user_id,
                    counted_pending=True,
                ),
                name=f"x_media_{chat_id}",
            )
        return

    if action == "x_thrd_":
        url_or_id = entry.get("url") or entry.get("root_id") or ""
        if not url_or_id:
            await query.message.reply_text("❌ شناسه توییت پیدا نشد.")
            return
        await run_twitter_thread_reader(
            update,
            context,
            url_or_id,
            chat_id,
            reply_target=query.message,
        )
        return

    if action == "x_txt_":
        full_text = (entry.get("full_text") or "").strip()
        if not full_text:
            await query.message.reply_text("❌ متنی برای ذخیره وجود ندارد.")
            return
        handle = entry.get("author_handle") or "x"
        tid = entry.get("root_id") or "thread"
        buf = io.BytesIO(full_text.encode("utf-8"))
        buf.name = f"thread_{handle}_{tid}.txt"
        await context.bot.send_document(
            chat_id=chat_id,
            document=InputFile(buf, filename=buf.name),
            caption=f"📄 فایل متنی رشته توییت @{handle}",
        )
        return

    if action == "x_tr_":
        raw_text = (entry.get("full_text") or "").strip()
        if not raw_text:
            await query.message.reply_text("❌ متنی برای ترجمه وجود ندارد.")
            return
        async with user_action_lock(user_id, "x_tr", timeout_sec=25) as acquired:
            if not acquired:
                await query.message.reply_text("⏳ ترجمه قبلی شما در حال انجام است. لطفاً صبر کنید.")
                return
            wait_msg = await query.message.reply_text("🔤 در حال ترجمه به فارسی...")
            try:
                # Translate in safe <= 3500 char blocks so Google/MyMemory never truncates
                blocks = _split_long_message(raw_text, max_len=3200)
                translated_parts: list[str] = []
                for blk in blocks:
                    tr_res = await async_translate_text("auto", "fa", blk)
                    translated_parts.append(tr_res)
                translated_full = "\n\n".join(translated_parts)
            except Exception:
                logger.exception("Twitter translation failed for user %s", chat_id)
                await safe_edit_or_reply(wait_msg, "❌ خطا در ترجمه متن. لطفاً کمی بعد تلاش کنید.")
                return

        try:
            await wait_msg.delete()
        except Exception:
            pass

        out_chunks = _split_long_message(f"🇮🇷 ترجمه فارسی:\n\n{translated_full}")
        for idx, ch in enumerate(out_chunks):
            await query.message.reply_text(ch)
            if idx < len(out_chunks) - 1:
                await asyncio.sleep(0.3)
