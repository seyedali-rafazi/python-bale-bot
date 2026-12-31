# handlers/states/state_reddit.py
"""
High-scale Telegram/Bale state & callback handlers for Reddit:
- Download & read post by link (video with audio, images, galleries, text)
- Hot / Top / New posts of any subreddit (r/subreddit)
- Global & subreddit-scoped search (Relevance / Top / New toggle)
- Top Comments reader (paginated) + Persian translation via services.translator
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
    get_reddit_usage,
    increment_reddit_usage,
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
from services.reddit import (
    RedditAuthError,
    RedditError,
    RedditNSFWError,
    RedditNotFoundError,
    RedditPrivateError,
    RedditRateLimitError,
    async_download_reddit_media,
    check_reddit_rate_limit,
    extract_reddit_post_ref,
    extract_subreddit_name,
    format_count,
    get_reddit_post_detail,
    get_reddit_top_comments,
    get_subreddit_posts,
    normalize_search_query,
    search_reddit,
)
from services.translator import async_translate_text

logger = logging.getLogger(__name__)

MAX_BALE_MEDIA_BYTES = 50 * 1024 * 1024
_MAX_MSG_LEN = 3800
_RD_POST_BTN_PREFIX = "🟠 پست "
_COMMENTS_PAGE_SIZE = 5

# Bounded LRU+TTL caches for callback payloads (safe under high concurrency)
_rd_post_cache = StateCache(max_capacity=4000, default_ttl=3600.0)
_rd_comment_tr_cache = StateCache(max_capacity=4000, default_ttl=1800.0)
_rd_sort_cache = StateCache(max_capacity=2000, default_ttl=1800.0)
_pending_rd_ops: dict[str, int] = {}


async def _check_reddit_daily_limit(reply_target, user_id: str) -> bool:
    vip, used = await asyncio.gather(
        is_vip(user_id),
        get_reddit_usage(user_id),
    )
    max_allowed = get_limit("reddit_usage", vip)
    pending = _pending_rd_ops.get(str(user_id), 0)
    if used + pending >= max_allowed:
        await reply_target.reply_text(
            f"❌ محدودیت استفاده روزانه ردیت شما ({max_allowed} بار موفق) به پایان رسیده است.\n"
            "💡 سقف روزانه: ۵ بار برای کاربران رایگان و ۳۰ بار برای اشتراک پرو."
        )
        return False
    return True


# =========================================================
# Formatting Helpers
# =========================================================


def _media_badge(item: dict[str, Any]) -> str:
    media = item.get("media") or []
    ptype = str(item.get("post_type") or "").lower()
    if media:
        types = [str(m.get("type") or "") for m in media]
        if "video" in types:
            return "🎬 ویدیو"
        if "gif" in types:
            return "🎞 GIF"
        if len(types) > 1:
            return f"🖼 {len(types)} عکس"
        return "🖼 عکس"
    if ptype == "video":
        return "🎬 ویدیو"
    if ptype == "gallery":
        return "🖼 گالری"
    if ptype == "image":
        return "🖼 عکس"
    if ptype == "link" or item.get("external_url"):
        return "🔗 لینک"
    if ptype == "post":
        return "🟠 پست"
    return "💬 متن"


def _format_stats_line(item: dict[str, Any]) -> str:
    parts: list[str] = []
    score_s = format_count(item.get("score"))
    if score_s:
        parts.append(f"⬆️ {score_s}")
    cmts_s = format_count(item.get("num_comments"))
    if cmts_s:
        parts.append(f"💬 {cmts_s}")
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


def _build_posts_list_ui(
    header: str,
    items: list[dict[str, Any]],
    *,
    show_subreddit: bool = True,
) -> tuple[str, ReplyKeyboardMarkup, list[dict[str, Any]]]:
    lines = [header, ""]
    keyboard: list[list[KeyboardButton]] = []
    compact_items: list[dict[str, Any]] = []

    for i, item in enumerate(items, 1):
        badge = _media_badge(item)
        sub = item.get("subreddit") or ""
        stats = _format_stats_line(item)
        meta = [badge]
        if show_subreddit and sub:
            meta.append(f"r/{sub}")
        if stats:
            meta.append(stats)

        preview = item.get("preview") or item.get("title") or "بدون عنوان"
        lines.append(f"{i}. {' • '.join(meta)}\n   {preview}")

        btn = KeyboardButton(f"{_RD_POST_BTN_PREFIX}{i}")
        if i % 2 != 0:
            keyboard.append([btn])
        else:
            keyboard[-1].append(btn)

        # Keep Redis state compact
        compact_items.append(
            {
                "id": item["id"],
                "subreddit": sub,
                "author": item.get("author") or "",
                "title": (item.get("title") or "")[:500],
                "text": (item.get("text") or "")[:3500],
                "score": item.get("score") or 0,
                "num_comments": item.get("num_comments") or 0,
                "created_at": item.get("created_at") or "",
                "permalink": item.get("permalink") or "",
                "url": item.get("url") or "",
                "external_url": item.get("external_url") or "",
                "post_type": item.get("post_type") or "text",
                "flair": item.get("flair") or "",
                "media": (item.get("media") or [])[:10],
                "_needs_detail": item.get("post_type") == "post",
            }
        )

    lines.append("")
    lines.append("👇 برای مشاهده کامل، دانلود رسانه، کامنت‌های برتر یا ترجمه، شماره پست را انتخاب کنید:")
    keyboard.append([KeyboardButton(BTN_BACK)])

    full_text = "\n".join(lines)
    if len(full_text) > _MAX_MSG_LEN:
        full_text = full_text[: _MAX_MSG_LEN - 45].rstrip() + "\n\n👇 شماره پست را انتخاب کنید:"

    return full_text, ReplyKeyboardMarkup(keyboard, resize_keyboard=True), compact_items


def _format_post_detail(item: dict[str, Any]) -> str:
    sub = item.get("subreddit") or ""
    author = item.get("author") or ""
    title = (item.get("title") or "پست ردیت").strip()
    flair = (item.get("flair") or "").strip()

    header_parts = []
    if sub:
        header_parts.append(f"r/{sub}")
    if author:
        header_parts.append(f"u/{author}")
    meta_line = " • ".join(header_parts)

    parts = [f"🟠 {title}"]
    if flair:
        parts.append(f"🏷 [{flair}]")
    if meta_line:
        parts.append(f"📌 {meta_line}")
    if item.get("created_at"):
        parts.append(f"🕒 {item['created_at']}")

    body = (item.get("text") or "").strip()
    if body:
        parts.append("")
        parts.append(body)

    ext_url = (item.get("external_url") or "").strip()
    if ext_url:
        parts.append("")
        parts.append(f"🌐 لینک پیوست: {ext_url}")

    stats = _format_stats_line(item)
    if stats:
        parts.append("")
        parts.append(stats)

    if item.get("url"):
        parts.append(f"🔗 {item['url']}")

    return "\n".join(parts)


def _format_comments_page(
    post_title: str,
    subreddit: str,
    comments: list[dict[str, Any]],
    *,
    offset: int,
    total_loaded: int,
) -> tuple[str, str]:
    """Return (formatted_display_text, plain_translatable_text)."""
    page = comments[offset : offset + _COMMENTS_PAGE_SIZE]
    start_num = offset + 1
    end_num = offset + len(page)

    header = f"💬 کامنت‌های برتر ({start_num} تا {end_num} از {total_loaded})"
    if subreddit:
        header += f" • r/{subreddit}"

    display_blocks = [header]
    if post_title:
        display_blocks.append(f"📌 {post_title[:120]}")

    tr_lines: list[str] = []
    for idx, cm in enumerate(page, start_num):
        author = cm.get("author") or "کاربر"
        score_s = format_count(cm.get("score"))
        score_badge = f" (⬆️ {score_s})" if score_s else ""
        body = (cm.get("text") or "").strip()
        display_blocks.append(f"#{idx} 👤 u/{author}{score_badge}\n{body}")
        tr_lines.append(f"[{idx}] u/{author}{score_badge}:\n{body}")

    return "\n\n".join(display_blocks), "\n\n".join(tr_lines)


def _build_post_inline_buttons(item: dict[str, Any], token: str) -> InlineKeyboardMarkup:
    media = item.get("media") or []
    buttons: list[list[InlineKeyboardButton]] = []
    if media:
        buttons.append(
            [
                InlineKeyboardButton(
                    f"📥 دانلود رسانه ({_media_badge(item)})",
                    callback_data=f"rd_media_{token}",
                )
            ]
        )

    cmt_count = item.get("num_comments") or 0
    cmt_label = f"💬 کامنت‌های برتر ({format_count(cmt_count)})" if cmt_count else "💬 کامنت‌های برتر"
    buttons.append(
        [
            InlineKeyboardButton(cmt_label, callback_data=f"rd_cmts_{token}_0"),
            InlineKeyboardButton("🔤 ترجمه فارسی", callback_data=f"rd_tr_{token}"),
        ]
    )

    if len(item.get("text") or "") > 300:
        buttons.append(
            [InlineKeyboardButton("📄 فایل متنی (.txt)", callback_data=f"rd_txt_{token}")]
        )

    return InlineKeyboardMarkup(buttons)


def _cache_post_entry(chat_id: str, item: dict[str, Any]) -> str:
    token = uuid.uuid4().hex[:12]
    translatable = item.get("title") or ""
    if item.get("text"):
        translatable = f"{translatable}\n\n{item['text']}" if translatable else item["text"]
    _rd_post_cache[token] = {
        "chat_id": chat_id,
        "id": item.get("id") or "",
        "subreddit": item.get("subreddit") or "",
        "author": item.get("author") or "",
        "title": item.get("title") or "",
        "url": item.get("url") or "",
        "full_text": _format_post_detail(item),
        "translatable_text": translatable,
        "media": item.get("media") or [],
    }
    return token


# =========================================================
# Media Sender (Bale 50MB + Auto-Splitter Support)
# =========================================================


async def _send_reddit_media_file(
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
        extra = "\nمی‌توانید از فضای ابری استفاده کنید." if is_s3_enabled() else ""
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


async def _background_send_reddit_media(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: str,
    media_items: list[dict[str, Any]],
    post_url: str,
    title: str = "",
    *,
    user_id: str | None = None,
    charge_quota: bool = True,
    counted_pending: bool = False,
) -> None:
    uid = str(user_id or chat_id)
    processing_msg = await context.bot.send_message(
        chat_id=chat_id,
        text=f"⏳ در حال دانلود {len(media_items)} فایل رسانه از ردیت...",
    )
    downloaded: list[tuple[str, str]] = []
    try:
        downloaded = await async_download_reddit_media(
            media_items,
            post_url=post_url,
            max_items=min(len(media_items), 10),
        )
        if not downloaded:
            await safe_edit_or_reply(
                processing_msg,
                "❌ دانلود رسانه از ردیت با خطا مواجه شد. لطفاً کمی بعد دوباره تلاش کنید.",
            )
            await log_upload_failed("reddit", chat_id)
            return

        sent = 0
        total = len(downloaded)
        short_title = (title or "").strip()[:120]
        for idx, (path, mtype) in enumerate(downloaded, 1):
            if total > 1:
                await safe_edit_or_reply(
                    processing_msg,
                    f"📤 در حال ارسال فایل {idx} از {total}...",
                )
            else:
                await safe_edit_or_reply(processing_msg, "📤 دانلود تکمیل شد! در حال ارسال...")

            if total > 1:
                caption = f"🟠 رسانه {idx} از {total}" + (f"\n{short_title}" if idx == 1 and short_title else "")
            else:
                caption = f"🟠 {short_title}" if short_title else "🟠 دانلود شده از ردیت"

            try:
                await _send_reddit_media_file(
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
            if charge_quota:
                await increment_reddit_usage(uid)
            try:
                await processing_msg.delete()
            except Exception:
                pass
        else:
            await log_upload_failed("reddit", chat_id)
    except Exception as e:
        logger.error("Reddit media send failed | user=%s | error=%s", chat_id, e, exc_info=True)
        await safe_edit_or_reply(processing_msg, "❌ خطایی هنگام ارسال رسانه رخ داد.")
        await log_upload_failed("reddit", chat_id)
    finally:
        if counted_pending:
            rem = _pending_rd_ops.get(uid, 0) - 1
            if rem <= 0:
                _pending_rd_ops.pop(uid, None)
            else:
                _pending_rd_ops[uid] = rem
        for path, _ in downloaded:
            await remove_file_async(path)


# =========================================================
# Reusable Feature Entrypoints (also called by smart_link.py)
# =========================================================


async def _send_post_card(
    target_msg,
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: str,
    item: dict[str, Any],
    *,
    auto_download_media: bool = False,
) -> None:
    token = _cache_post_entry(chat_id, item)
    markup = _build_post_inline_buttons(item, token)
    detail_text = _format_post_detail(item)
    chunks = _split_long_message(detail_text)

    for ci, ch in enumerate(chunks):
        await target_msg.reply_text(
            ch,
            reply_markup=markup if ci == len(chunks) - 1 else None,
        )
        if ci < len(chunks) - 1:
            await asyncio.sleep(0.35)

    media_items = item.get("media") or []
    if auto_download_media and media_items:
        track_task(
            _background_send_reddit_media(
                context,
                chat_id,
                media_items,
                item.get("url") or "",
                title=item.get("title") or "",
                charge_quota=False,
            ),
            name=f"rd_media_{chat_id}",
        )


async def run_reddit_post_link(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    raw_input: str,
    chat_id: str,
    *,
    auto_download_media: bool = True,
    charge_quota: bool = True,
    reply_target=None,
) -> None:
    user = getattr(update, "effective_user", None)
    user_id = str(user.id) if user else chat_id
    target_msg = reply_target or update.message

    if not extract_reddit_post_ref(raw_input):
        await target_msg.reply_text(
            "❌ لینک پست ردیت نامعتبر است.\n"
            "لطفاً لینک معتبر مثل `https://www.reddit.com/r/programming/comments/...` یا `https://redd.it/...` ارسال کنید."
        )
        return

    allowed, retry_after = await check_reddit_rate_limit(user_id)
    if not allowed:
        await target_msg.reply_text(
            f"⏳ سقف درخواست‌های ردیت شما پر شده است. لطفاً {retry_after} ثانیه دیگر تلاش کنید."
        )
        return

    if charge_quota and not await _check_reddit_daily_limit(target_msg, user_id):
        return

    async with user_action_lock(user_id, "rd_post", timeout_sec=30) as acquired:
        if not acquired:
            await target_msg.reply_text("⏳ درخواست قبلی شما در حال پردازش است. لطفاً صبر کنید.")
            return

        status_msg = await target_msg.reply_text("🟠 در حال دریافت پست از ردیت...")
        try:
            post = await get_reddit_post_detail(raw_input)
        except RedditNSFWError as e:
            await safe_edit_or_reply(status_msg, f"🔞 {e}")
            await log_upload_failed("reddit", chat_id)
            return
        except RedditPrivateError as e:
            await safe_edit_or_reply(status_msg, f"🔒 {e}")
            await log_upload_failed("reddit", chat_id)
            return
        except RedditNotFoundError as e:
            await safe_edit_or_reply(status_msg, f"❌ {e}")
            await log_upload_failed("reddit", chat_id)
            return
        except RedditRateLimitError as e:
            await safe_edit_or_reply(status_msg, f"⚠️ {e}")
            await log_upload_failed("reddit", chat_id)
            return
        except RedditAuthError as e:
            logger.warning("Reddit Auth error fetching post: %s", e)
            await safe_edit_or_reply(
                status_msg,
                "⚠️ سرویس ردیت موقتاً نیاز به تمدید نشست (کوکی) دارد. لطفاً کمی بعد تلاش کنید.",
            )
            await log_upload_failed("reddit", chat_id)
            return
        except RedditError as e:
            await safe_edit_or_reply(status_msg, f"❌ {e}")
            await log_upload_failed("reddit", chat_id)
            return
        except Exception:
            logger.exception("Unexpected error fetching Reddit post")
            await safe_edit_or_reply(status_msg, "❌ خطای غیرمنتظره‌ای در دریافت پست ردیت رخ داد.")
            await log_upload_failed("reddit", chat_id)
            return

    try:
        await status_msg.delete()
    except Exception:
        pass

    await _send_post_card(
        target_msg,
        context,
        chat_id,
        post,
        auto_download_media=auto_download_media,
    )
    if charge_quota:
        await increment_reddit_usage(user_id)


async def run_reddit_subreddit(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    raw_input: str,
    chat_id: str,
    *,
    sort: str = "hot",
    time_filter: str = "week",
    reply_target=None,
) -> None:
    user = getattr(update, "effective_user", None)
    user_id = str(user.id) if user else chat_id
    target_msg = reply_target or update.message

    sub = extract_subreddit_name(raw_input)
    if not sub:
        await target_msg.reply_text(
            "❌ نام ساب‌ردیت نامعتبر است. مثال: `programming` یا `r/LocalLLaMA`"
        )
        return

    allowed, retry_after = await check_reddit_rate_limit(user_id)
    if not allowed:
        await target_msg.reply_text(
            f"⏳ سقف درخواست‌های ردیت شما پر شده است. لطفاً {retry_after} ثانیه دیگر تلاش کنید."
        )
        return

    if not await _check_reddit_daily_limit(target_msg, user_id):
        return

    sort_labels = {
        "hot": "🔥 داغ‌ترین‌ها (Hot)",
        "top": "🏆 برترین‌های هفته (Top)",
        "new": "🆕 جدیدترین‌ها (New)",
    }
    mode_label = sort_labels.get(sort, "🔥 داغ‌ترین‌ها")

    async with user_action_lock(user_id, "rd_query", timeout_sec=25) as acquired:
        if not acquired:
            await target_msg.reply_text("⏳ درخواست قبلی شما در حال پردازش است. لطفاً صبر کنید.")
            return

        status_msg = await target_msg.reply_text(
            f"⏳ در حال دریافت {mode_label} از r/{sub}..."
        )
        try:
            feed = await get_subreddit_posts(
                sub, sort=sort, time_filter=time_filter, limit=10
            )
        except RedditPrivateError as e:
            await safe_edit_or_reply(status_msg, f"🔒 {e}")
            await log_upload_failed("reddit", chat_id)
            return
        except RedditNotFoundError as e:
            await safe_edit_or_reply(status_msg, f"❌ {e}")
            await log_upload_failed("reddit", chat_id)
            return
        except RedditRateLimitError as e:
            await safe_edit_or_reply(status_msg, f"⚠️ {e}")
            await log_upload_failed("reddit", chat_id)
            return
        except RedditAuthError as e:
            logger.warning("Reddit Auth error for r/%s: %s", sub, e)
            await safe_edit_or_reply(
                status_msg,
                "⚠️ سرویس ردیت موقتاً نیاز به تمدید نشست (کوکی) دارد. لطفاً کمی بعد تلاش کنید.",
            )
            await log_upload_failed("reddit", chat_id)
            return
        except RedditError as e:
            await safe_edit_or_reply(status_msg, f"❌ {e}")
            await log_upload_failed("reddit", chat_id)
            return
        except Exception:
            logger.exception("Unexpected error fetching r/%s", sub)
            await safe_edit_or_reply(status_msg, "❌ خطایی در دریافت پست‌های ساب‌ردیت رخ داد.")
            await log_upload_failed("reddit", chat_id)
            return

    items = feed.get("items") or []
    display_sub = feed.get("subreddit") or sub
    if not items:
        await safe_edit_or_reply(
            status_msg, f"📭 پستی در ساب‌ردیت r/{display_sub} یافت نشد."
        )
        return

    header = f"🟠 {mode_label} در r/{display_sub}:"
    res_text, reply_markup, compact_items = _build_posts_list_ui(
        header, items, show_subreddit=False
    )
    set_state(chat_id, "waiting_rd_selection", items=compact_items)
    await increment_reddit_usage(user_id)

    try:
        await status_msg.delete()
    except Exception:
        pass

    await target_msg.reply_text(res_text, reply_markup=reply_markup)

    # Inline sort switcher
    sort_row: list[InlineKeyboardButton] = []
    for s_key, s_label in (("hot", "🔥 داغ‌ترین"), ("top", "🏆 برترین هفته"), ("new", "🆕 جدیدترین")):
        if s_key == sort:
            continue
        tok = uuid.uuid4().hex[:12]
        _rd_sort_cache[tok] = {
            "chat_id": chat_id,
            "subreddit": display_sub,
            "sort": s_key,
            "time_filter": "week",
        }
        sort_row.append(InlineKeyboardButton(s_label, callback_data=f"rd_sub_{tok}"))

    if sort_row:
        await target_msg.reply_text(
            "🔄 تغییر مرتب‌سازی پست‌ها:",
            reply_markup=InlineKeyboardMarkup([sort_row]),
        )


async def run_reddit_search(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    raw_query: str,
    chat_id: str,
    *,
    sort: str = "relevance",
    reply_target=None,
) -> None:
    user = getattr(update, "effective_user", None)
    user_id = str(user.id) if user else chat_id
    target_msg = reply_target or update.message

    query = normalize_search_query(raw_query)
    if len(query) < 2:
        await target_msg.reply_text("❌ لطفاً حداقل ۲ کاراکتر برای جستجو وارد کنید.")
        return

    allowed, retry_after = await check_reddit_rate_limit(user_id)
    if not allowed:
        await target_msg.reply_text(
            f"⏳ سقف درخواست‌های ردیت شما پر شده است. لطفاً {retry_after} ثانیه دیگر تلاش کنید."
        )
        return

    if not await _check_reddit_daily_limit(target_msg, user_id):
        return

    sort_labels = {
        "relevance": "🎯 مرتبط‌ترین‌ها",
        "top": "🏆 محبوب‌ترین‌ها",
        "new": "🆕 جدیدترین‌ها",
    }
    mode_label = sort_labels.get(sort, "🎯 مرتبط‌ترین‌ها")

    async with user_action_lock(user_id, "rd_query", timeout_sec=25) as acquired:
        if not acquired:
            await target_msg.reply_text("⏳ درخواست قبلی شما در حال پردازش است. لطفاً صبر کنید.")
            return

        status_msg = await target_msg.reply_text(
            f"⏳ در حال جستجو در ردیت برای «{query}» ({mode_label})..."
        )
        try:
            items = await search_reddit(query, sort=sort, limit=10)
        except RedditRateLimitError as e:
            await safe_edit_or_reply(status_msg, f"⚠️ {e}")
            await log_upload_failed("reddit", chat_id)
            return
        except RedditAuthError as e:
            logger.warning("Reddit Auth error during search '%s': %s", query, e)
            await safe_edit_or_reply(
                status_msg,
                "⚠️ سرویس ردیت موقتاً نیاز به تمدید نشست (کوکی) دارد. لطفاً کمی بعد تلاش کنید.",
            )
            await log_upload_failed("reddit", chat_id)
            return
        except RedditError as e:
            await safe_edit_or_reply(status_msg, f"❌ {e}")
            await log_upload_failed("reddit", chat_id)
            return
        except Exception:
            logger.exception("Unexpected error during Reddit search '%s'", query)
            await safe_edit_or_reply(status_msg, "❌ خطایی در جستجوی ردیت رخ داد.")
            await log_upload_failed("reddit", chat_id)
            return

    if not items:
        await safe_edit_or_reply(
            status_msg,
            f"❌ نتیجه‌ای برای «{query}» در ردیت پیدا نشد. عبارت دیگری امتحان کنید.",
        )
        return

    header = f"🔍 نتایج جستجوی ردیت ({mode_label}) برای «{query}»:"
    res_text, reply_markup, compact_items = _build_posts_list_ui(
        header, items, show_subreddit=True
    )
    set_state(chat_id, "waiting_rd_selection", items=compact_items)
    await increment_reddit_usage(user_id)

    try:
        await status_msg.delete()
    except Exception:
        pass

    await target_msg.reply_text(res_text, reply_markup=reply_markup)

    # Inline sort switcher for search results
    sort_row: list[InlineKeyboardButton] = []
    for s_key, s_label in (("relevance", "🎯 مرتبط‌ترین"), ("top", "🏆 محبوب‌ترین"), ("new", "🆕 جدیدترین")):
        if s_key == sort:
            continue
        tok = uuid.uuid4().hex[:12]
        _rd_sort_cache[tok] = {
            "chat_id": chat_id,
            "query": query,
            "sort": s_key,
        }
        sort_row.append(InlineKeyboardButton(s_label, callback_data=f"rd_srch_{tok}"))

    if sort_row:
        await target_msg.reply_text(
            "🔄 تغییر ترتیب نمایش نتایج:",
            reply_markup=InlineKeyboardMarkup([sort_row]),
        )


# =========================================================
# Main State Dispatcher (`waiting_rd*`)
# =========================================================


async def handle_reddit_state(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    step: str,
    text: str,
    chat_id: str,
    state_data: dict,
):
    if step == "waiting_rd_post_link":
        await run_reddit_post_link(update, context, text, chat_id, auto_download_media=True)
        return

    if step == "waiting_rd_subreddit":
        await run_reddit_subreddit(update, context, text, chat_id, sort="hot")
        return

    if step == "waiting_rd_search":
        await run_reddit_search(update, context, text, chat_id, sort="relevance")
        return

    if step == "waiting_rd_selection":
        items = state_data.get("items") or []
        if not items:
            await update.message.reply_text(
                "❌ لیست منقضی شده است. لطفاً دوباره از منوی ردیت اقدام کنید."
            )
            return

        raw_num = text
        if text.startswith(_RD_POST_BTN_PREFIX):
            raw_num = text[len(_RD_POST_BTN_PREFIX) :].strip()

        if raw_num.isdigit():
            idx = int(raw_num) - 1
            if idx < 0 or idx >= len(items):
                await update.message.reply_text(
                    f"❌ لطفاً عددی بین 1 تا {len(items)} انتخاب کنید."
                )
                return

            selected = items[idx]
            # Search results only contain summary metadata; fetch full post detail on selection
            if selected.get("_needs_detail") and selected.get("url"):
                await run_reddit_post_link(
                    update,
                    context,
                    selected["url"],
                    chat_id,
                    auto_download_media=False,
                    charge_quota=False,
                )
                return

            await _send_post_card(
                update.message,
                context,
                chat_id,
                selected,
                auto_download_media=False,
            )
            return

        await update.message.reply_text(
            f"👇 لطفاً یکی از دکمه‌های پست (1 تا {len(items)}) را بزنید یا «{BTN_BACK}» را انتخاب کنید."
        )
        return


# =========================================================
# Translation Helper (uses services.translator)
# =========================================================


async def _translate_and_reply(
    query_msg,
    raw_text: str,
    header_label: str,
    chat_id: str,
) -> None:
    wait_msg = await query_msg.reply_text("🔤 در حال ترجمه به فارسی...")
    try:
        blocks = _split_long_message(raw_text, max_len=3200)
        translated_parts: list[str] = []
        for blk in blocks:
            tr_res = await async_translate_text("auto", "fa", blk)
            translated_parts.append(tr_res)
        translated_full = "\n\n".join(translated_parts)
    except Exception:
        logger.exception("Reddit translation failed for user %s", chat_id)
        await safe_edit_or_reply(wait_msg, "❌ خطا در ترجمه متن. لطفاً کمی بعد تلاش کنید.")
        return

    try:
        await wait_msg.delete()
    except Exception:
        pass

    out_chunks = _split_long_message(f"{header_label}\n\n{translated_full}")
    for idx, ch in enumerate(out_chunks):
        await query_msg.reply_text(ch)
        if idx < len(out_chunks) - 1:
            await asyncio.sleep(0.3)


# =========================================================
# Inline Callback Handler (`rd_media_`, `rd_cmts_`, `rd_tr_`, `rd_trc_`, `rd_txt_`, `rd_sub_`, `rd_srch_`)
# =========================================================


async def handle_reddit_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await safe_answer_query(query)

    if not await ensure_membership(update, context):
        return

    data = query.data or ""
    chat_id = str(query.message.chat_id)
    user = update.effective_user
    user_id = str(user.id) if user else chat_id

    # 1. Subreddit sort switcher
    if data.startswith("rd_sub_"):
        tok = data[len("rd_sub_") :]
        entry = _rd_sort_cache.get(tok)
        if not entry or str(entry.get("chat_id")) != chat_id:
            await query.message.reply_text("❌ نشست منقضی شده است. لطفاً نام ساب‌ردیت را دوباره ارسال کنید.")
            return
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        await run_reddit_subreddit(
            update,
            context,
            entry["subreddit"],
            chat_id,
            sort=entry["sort"],
            time_filter=entry.get("time_filter", "week"),
            reply_target=query.message,
        )
        return

    # 2. Search sort switcher
    if data.startswith("rd_srch_"):
        tok = data[len("rd_srch_") :]
        entry = _rd_sort_cache.get(tok)
        if not entry or str(entry.get("chat_id")) != chat_id:
            await query.message.reply_text("❌ نشست جستجو منقضی شده است. لطفاً دوباره جستجو کنید.")
            return
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        await run_reddit_search(
            update,
            context,
            entry["query"],
            chat_id,
            sort=entry["sort"],
            reply_target=query.message,
        )
        return

    # 3. Translate displayed top comments page
    if data.startswith("rd_trc_"):
        tok = data[len("rd_trc_") :]
        entry = _rd_comment_tr_cache.get(tok)
        if not entry or str(entry.get("chat_id")) != chat_id:
            await query.message.reply_text("❌ نشست کامنت‌ها منقضی شده است. لطفاً دوباره کامنت‌ها را باز کنید.")
            return
        raw_text = (entry.get("text") or "").strip()
        if not raw_text:
            await query.message.reply_text("❌ متنی برای ترجمه وجود ندارد.")
            return
        async with user_action_lock(user_id, "rd_tr", timeout_sec=25) as acquired:
            if not acquired:
                await query.message.reply_text("⏳ ترجمه قبلی شما در حال انجام است. لطفاً صبر کنید.")
                return
            await _translate_and_reply(
                query.message,
                raw_text,
                "🇮🇷 ترجمه فارسی کامنت‌های برتر:",
                chat_id,
            )
        return

    # 4. Paginated Top Comments (`rd_cmts_<token>_<offset>`)
    if data.startswith("rd_cmts_"):
        rest = data[len("rd_cmts_") :]
        if "_" in rest:
            token, offset_s = rest.rsplit("_", 1)
            offset = int(offset_s) if offset_s.isdigit() else 0
        else:
            token, offset = rest, 0

        entry = _rd_post_cache.get(token)
        if not entry or str(entry.get("chat_id")) != chat_id:
            await query.message.reply_text("❌ نشست پست منقضی شده است. لطفاً پست را دوباره باز کنید.")
            return

        sub = entry.get("subreddit") or ""
        pid = entry.get("id") or ""
        if not sub or not pid:
            await query.message.reply_text("❌ اطلاعات کافی برای دریافت کامنت‌های این پست وجود ندارد.")
            return

        allowed, retry_after = await check_reddit_rate_limit(user_id)
        if not allowed:
            await query.message.reply_text(
                f"⏳ سقف درخواست‌های ردیت شما پر شده است. لطفاً {retry_after} ثانیه دیگر تلاش کنید."
            )
            return

        async with user_action_lock(user_id, "rd_cmts", timeout_sec=25) as acquired:
            if not acquired:
                await query.message.reply_text("⏳ درخواست قبلی شما در حال پردازش است. لطفاً صبر کنید.")
                return

            wait_msg = await query.message.reply_text("💬 در حال دریافت کامنت‌های برتر از ردیت...")
            try:
                comments = await get_reddit_top_comments(sub, pid, sort="top", limit=15)
            except RedditRateLimitError as e:
                await safe_edit_or_reply(wait_msg, f"⚠️ {e}")
                return
            except RedditAuthError:
                await safe_edit_or_reply(
                    wait_msg,
                    "⚠️ سرویس ردیت موقتاً نیاز به تمدید نشست (کوکی) دارد. لطفاً کمی بعد تلاش کنید.",
                )
                return
            except RedditError as e:
                await safe_edit_or_reply(wait_msg, f"❌ {e}")
                return
            except Exception:
                logger.exception("Unexpected error fetching Reddit comments for r/%s/%s", sub, pid)
                await safe_edit_or_reply(wait_msg, "❌ خطایی در دریافت کامنت‌های برتر رخ داد.")
                return

        if not comments:
            await safe_edit_or_reply(wait_msg, "📭 کامنت متنی برای این پست ثبت نشده است.")
            return

        if offset >= len(comments):
            await safe_edit_or_reply(wait_msg, "✅ تمام کامنت‌های برتر این پست نمایش داده شد.")
            return

        display_text, plain_tr_text = _format_comments_page(
            entry.get("title") or "",
            sub,
            comments,
            offset=offset,
            total_loaded=len(comments),
        )

        tr_token = uuid.uuid4().hex[:12]
        _rd_comment_tr_cache[tr_token] = {
            "chat_id": chat_id,
            "text": plain_tr_text,
        }

        btn_row: list[InlineKeyboardButton] = [
            InlineKeyboardButton("🔤 ترجمه فارسی کامنت‌ها", callback_data=f"rd_trc_{tr_token}")
        ]
        next_offset = offset + _COMMENTS_PAGE_SIZE
        if next_offset < len(comments):
            rem = min(_COMMENTS_PAGE_SIZE, len(comments) - next_offset)
            btn_row.append(
                InlineKeyboardButton(
                    f"➕ {rem} کامنت بعدی",
                    callback_data=f"rd_cmts_{token}_{next_offset}",
                )
            )

        try:
            await wait_msg.delete()
        except Exception:
            pass

        chunks = _split_long_message(display_text)
        for ci, ch in enumerate(chunks):
            await query.message.reply_text(
                ch,
                reply_markup=InlineKeyboardMarkup([btn_row]) if ci == len(chunks) - 1 else None,
            )
            if ci < len(chunks) - 1:
                await asyncio.sleep(0.3)
        return

    # 5. Actions bound to cached post token (`rd_media_`, `rd_tr_`, `rd_txt_`)
    action = ""
    token = ""
    for prefix in ("rd_media_", "rd_tr_", "rd_txt_"):
        if data.startswith(prefix):
            action = prefix
            token = data[len(prefix) :]
            break

    if not action or not token:
        return

    entry = _rd_post_cache.get(token)
    if not entry or str(entry.get("chat_id")) != chat_id:
        await query.message.reply_text("❌ نشست منقضی شده است. لطفاً درخواست را دوباره ارسال کنید.")
        return

    if action == "rd_media_":
        media_items = entry.get("media") or []
        if not media_items:
            await query.message.reply_text("ℹ️ این پست رسانه‌ای برای دانلود ندارد.")
            return
        if not await _check_reddit_daily_limit(query.message, user_id):
            return
        async with user_action_lock(user_id, "rd_dl", timeout_sec=10) as acquired:
            if not acquired:
                await query.message.reply_text("⏳ دانلود قبلی شما در حال انجام است. لطفاً صبر کنید.")
                return
            _pending_rd_ops[user_id] = _pending_rd_ops.get(user_id, 0) + 1
            track_task(
                _background_send_reddit_media(
                    context,
                    chat_id,
                    media_items,
                    entry.get("url") or "",
                    title=entry.get("title") or "",
                    user_id=user_id,
                    charge_quota=True,
                    counted_pending=True,
                ),
                name=f"rd_media_{chat_id}",
            )
        return

    if action == "rd_txt_":
        full_text = (entry.get("full_text") or "").strip()
        if not full_text:
            await query.message.reply_text("❌ متنی برای ذخیره وجود ندارد.")
            return
        sub = entry.get("subreddit") or "reddit"
        pid = entry.get("id") or "post"
        buf = io.BytesIO(full_text.encode("utf-8"))
        buf.name = f"reddit_{sub}_{pid}.txt"
        await context.bot.send_document(
            chat_id=chat_id,
            document=InputFile(buf, filename=buf.name),
            caption=f"📄 فایل متنی پست r/{sub}",
        )
        return

    if action == "rd_tr_":
        raw_text = (entry.get("translatable_text") or entry.get("full_text") or "").strip()
        if not raw_text:
            await query.message.reply_text("❌ متنی برای ترجمه وجود ندارد.")
            return
        async with user_action_lock(user_id, "rd_tr", timeout_sec=25) as acquired:
            if not acquired:
                await query.message.reply_text("⏳ ترجمه قبلی شما در حال انجام است. لطفاً صبر کنید.")
                return
            await _translate_and_reply(
                query.message,
                raw_text,
                "🇮🇷 ترجمه فارسی پست:",
                chat_id,
            )
