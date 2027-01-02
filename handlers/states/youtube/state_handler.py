import asyncio
from telegram import (
    Update,
    KeyboardButton,
    ReplyKeyboardMarkup,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.ext import ContextTypes

from core.state_manager import set_state
from core.constants import BTN_YT_VIDEO, BTN_YT_AUDIO, BTN_BACK, is_s3_enabled
from core.limits import get_limit
from core.keyboards import (
    get_main_menu_keyboard,
    get_yt_format_keyboard,
    get_yt_delivery_keyboard,
)
from services.youtube import (
    async_search_yt_videos,
    async_search_yt_videos_range,
    get_video_info_cached,
)

BTN_YT_PREV_PAGE = "⬅️ صفحه قبل"
BTN_YT_NEXT_PAGE = "➡️ صفحه بعد"
_YT_MAX_PAGINATED_ITEMS = 100
_YT_GLOBAL_BATCH_SIZE = 30
_YT_CHANNEL_BATCH_SIZE = 25


async def _send_yt_paginated_results(
    message,
    chat_id: str,
    *,
    header: str,
    source_query: str,
    all_videos: list[dict],
    page: int,
    page_size: int,
    batch_size: int,
    has_more: bool,
    two_columns: bool = False,
) -> None:
    """Render one page of YouTube search/channel results with Next/Previous buttons."""
    total_loaded = len(all_videos)
    max_page = max(0, (total_loaded - 1) // page_size) if total_loaded else 0
    page = max(0, min(page, max_page))
    start_i = page * page_size
    page_videos = all_videos[start_i : start_i + page_size]

    range_start = start_i + 1
    range_end = start_i + len(page_videos)
    res_text = f"{header}\n📄 صفحه {page + 1} (موارد {range_start} تا {range_end}):\n\n"

    keyboard: list[list[KeyboardButton]] = []
    for idx, vid in enumerate(page_videos, 1):
        res_text += f"{idx}️⃣ {vid['title']}\n\n"
        btn = KeyboardButton(f"📥 دانلود ویدیو {idx}")
        if two_columns and idx % 2 == 0 and keyboard:
            keyboard[-1].append(btn)
        else:
            keyboard.append([btn])

    can_prev = page > 0
    can_next = (start_i + page_size < total_loaded) or (
        has_more and total_loaded < _YT_MAX_PAGINATED_ITEMS
    )
    nav_row: list[KeyboardButton] = []
    if can_prev:
        nav_row.append(KeyboardButton(BTN_YT_PREV_PAGE))
    if can_next:
        nav_row.append(KeyboardButton(BTN_YT_NEXT_PAGE))
    if nav_row:
        keyboard.append(nav_row)

    keyboard.append([KeyboardButton(BTN_BACK)])

    set_state(
        chat_id,
        "waiting_yt_selection",
        videos=page_videos,
        all_videos=all_videos,
        page=page,
        page_size=page_size,
        batch_size=batch_size,
        has_more=has_more,
        source_query=source_query,
        header=header,
        two_columns=two_columns,
    )
    await message.reply_text(
        res_text,
        reply_markup=ReplyKeyboardMarkup(keyboard, resize_keyboard=True),
    )
from core.yt_moderation import (
    MSG_BLOCKED_CHANNEL,
    MSG_BLOCKED_SEARCH,
    is_search_query_blocked,
    check_channel_allowed,
    check_video_info_allowed,
)
from .callbacks import (
    DELIVERY_PROMPT_TEXT,
    build_yt_destination_keyboard,
    create_yt_link_session,
    send_yt_subtitle_options,
    start_yt_audio_download,
)
from .helpers import check_user_limit


async def _send_yt_post_format_prompt(
    context: ContextTypes.DEFAULT_TYPE,
    message,
    chat_id: str,
    url: str,
    format_type: str,
    *,
    use_token: bool = False,
) -> None:
    if is_s3_enabled():
        if use_token:
            token = create_yt_link_session(chat_id, yt_url=url, format_type=format_type)
            keyboard = build_yt_destination_keyboard(token=token)
        else:
            set_state(chat_id, "waiting_yt_destination", yt_url=url, format=format_type)
            keyboard = build_yt_destination_keyboard()
        await message.reply_text(
            "📍 لطفاً محل آپلود فایل را انتخاب کنید:",
            reply_markup=keyboard,
        )
        return

    # S3 غیرفعال است: مستقیم برای آپلود به بله ادامه می‌دهیم بدون پرسیدن مقصد
    if format_type == "video":
        if use_token:
            token = create_yt_link_session(
                chat_id,
                yt_url=url,
                format_type=format_type,
                step="waiting_yt_delivery",
                destination="telegram",
            )
        else:
            token = None
            set_state(
                chat_id,
                "waiting_yt_delivery",
                yt_url=url,
                format=format_type,
                destination="telegram",
            )
        await message.reply_text(
            DELIVERY_PROMPT_TEXT,
            reply_markup=get_yt_delivery_keyboard(token=token),
            parse_mode="Markdown",
        )
        return

    # دانلود صوتی (MP3): بدون پرسیدن کیفیت ویدیو مستقیماً وارد صف دانلود می‌شود
    if use_token:
        await message.reply_text(
            "✅ درخواست دانلود صوتی (MP3) ثبت شد. در حال انتقال به صف دانلود..."
        )
        await start_yt_audio_download(
            context,
            chat_id,
            url,
            destination="telegram",
            token=None,
            finish_session=False,
            send_main_menu=False,
        )
    else:
        await message.reply_text(
            "✅ درخواست دانلود صوتی (MP3) ثبت شد. در حال انتقال به صف دانلود...",
            reply_markup=get_main_menu_keyboard(),
        )
        await start_yt_audio_download(
            context,
            chat_id,
            url,
            destination="telegram",
            token=None,
            finish_session=True,
            send_main_menu=False,
        )


async def handle_youtube_state(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    step: str,
    text: str,
    chat_id: str,
    state_data: dict,
):
    if step == "waiting_yt_last5_channel":
        raw_ch = text.strip()
        if "youtube.com/" in raw_ch:
            raw_ch = raw_ch.rstrip("/").split("/")[-1]
        channel = raw_ch.lstrip("@").strip()
        if not channel:
            await update.message.reply_text("❌ آیدی کانال نامعتبر است.")
            return
        if not await check_channel_allowed(channel):
            await update.message.reply_text(MSG_BLOCKED_CHANNEL)
            return
        url = f"https://www.youtube.com/@{channel}/videos"
        await update.message.reply_text("⏳ در حال دریافت لیست ویدیوها...")
        try:
            results = await async_search_yt_videos_range(url, 1, _YT_CHANNEL_BATCH_SIZE)
        except Exception:
            await update.message.reply_text("❌ خطا در دریافت لیست ویدیوها. لطفاً دوباره تلاش کنید.")
            return

        if not results:
            await update.message.reply_text("❌ کانال پیدا نشد یا ویدیویی ندارد.")
            return

        await _send_yt_paginated_results(
            update.message,
            chat_id,
            header=f"🎥 ویدیوهای اخیر کانال {channel}:",
            source_query=url,
            all_videos=results,
            page=0,
            page_size=5,
            batch_size=_YT_CHANNEL_BATCH_SIZE,
            has_more=len(results) >= _YT_CHANNEL_BATCH_SIZE,
            two_columns=False,
        )
        return

    elif step == "waiting_yt_global_search":
        if await is_search_query_blocked(text):
            await update.message.reply_text(MSG_BLOCKED_SEARCH)
            return
        await update.message.reply_text("⏳ در حال جستجو...")
        try:
            results = await async_search_yt_videos_range(text, 1, _YT_GLOBAL_BATCH_SIZE)
        except Exception:
            await update.message.reply_text("❌ خطا در جستجوی یوتیوب. لطفاً دوباره تلاش کنید.")
            return

        if not results:
            await update.message.reply_text("❌ نتیجه‌ای یافت نشد.")
            return

        await _send_yt_paginated_results(
            update.message,
            chat_id,
            header=f"🌍 نتایج جستجو برای `{text}`:",
            source_query=text,
            all_videos=results,
            page=0,
            page_size=10,
            batch_size=_YT_GLOBAL_BATCH_SIZE,
            has_more=len(results) >= _YT_GLOBAL_BATCH_SIZE,
            two_columns=True,
        )
        return

    elif step == "waiting_yt_ch_search_name":
        if not await check_channel_allowed(text):
            await update.message.reply_text(MSG_BLOCKED_CHANNEL)
            return
        set_state(chat_id, "waiting_yt_ch_search_query", channel=text)
        await update.message.reply_text(
            "حالا کلمه کلیدی یا نام ویدیویی که در این کانال دنبالش هستید را بفرستید:"
        )
        return

    elif step == "waiting_yt_ch_search_query":
        channel = state_data.get("channel", "").replace("@", "")
        query = text

        if await is_search_query_blocked(query):
            await update.message.reply_text(MSG_BLOCKED_SEARCH)
            return

        await update.message.reply_text("⏳ در حال جستجو در کانال...")
        search_query = f"{channel} {query}"
        try:
            results = await async_search_yt_videos_range(search_query, 1, _YT_CHANNEL_BATCH_SIZE)
        except Exception:
            await update.message.reply_text("❌ خطا در جستجوی کانال. لطفاً دوباره تلاش کنید.")
            return

        if not results:
            await update.message.reply_text("❌ نتیجه‌ای یافت نشد.")
            return

        await _send_yt_paginated_results(
            update.message,
            chat_id,
            header=f"🔎 نتایج جستجو در کانال {channel}:",
            source_query=search_query,
            all_videos=results,
            page=0,
            page_size=5,
            batch_size=_YT_CHANNEL_BATCH_SIZE,
            has_more=len(results) >= _YT_CHANNEL_BATCH_SIZE,
            two_columns=False,
        )
        return

    elif step == "waiting_yt_selection":
        if text in (BTN_YT_NEXT_PAGE, BTN_YT_PREV_PAGE):
            all_videos = list(state_data.get("all_videos") or state_data.get("videos") or [])
            page = int(state_data.get("page", 0) or 0)
            page_size = max(1, int(state_data.get("page_size", 10) or 10))
            batch_size = max(page_size, int(state_data.get("batch_size", _YT_GLOBAL_BATCH_SIZE) or _YT_GLOBAL_BATCH_SIZE))
            has_more = bool(state_data.get("has_more", False))
            source_query = state_data.get("source_query") or ""
            header = state_data.get("header") or "🎥 نتایج:"
            two_columns = bool(state_data.get("two_columns", page_size >= 10))

            if text == BTN_YT_PREV_PAGE:
                if page <= 0:
                    await update.message.reply_text("ℹ️ شما در صفحه اول هستید.")
                    return
                await _send_yt_paginated_results(
                    update.message,
                    chat_id,
                    header=header,
                    source_query=source_query,
                    all_videos=all_videos,
                    page=page - 1,
                    page_size=page_size,
                    batch_size=batch_size,
                    has_more=has_more,
                    two_columns=two_columns,
                )
                return

            # Next page
            target_page = page + 1
            needed_count = (target_page + 1) * page_size
            if len(all_videos) < needed_count and has_more and source_query and len(all_videos) < _YT_MAX_PAGINATED_ITEMS:
                await update.message.reply_text("⏳ در حال دریافت صفحه بعدی...")
                next_start = len(all_videos) + 1
                next_end = min(_YT_MAX_PAGINATED_ITEMS, next_start + batch_size - 1)
                try:
                    more = await async_search_yt_videos_range(source_query, next_start, next_end)
                except Exception:
                    await update.message.reply_text("❌ خطا در دریافت نتایج بیشتر. لطفاً دوباره تلاش کنید.")
                    return
                existing_urls = {v.get("url") for v in all_videos}
                added = [v for v in (more or []) if v.get("url") not in existing_urls]
                all_videos.extend(added)
                has_more = bool(more) and len(more) >= (next_end - next_start + 1) and len(all_videos) < _YT_MAX_PAGINATED_ITEMS

            if target_page * page_size >= len(all_videos):
                await update.message.reply_text("ℹ️ نتیجه بیشتری برای نمایش وجود ندارد.")
                return

            await _send_yt_paginated_results(
                update.message,
                chat_id,
                header=header,
                source_query=source_query,
                all_videos=all_videos,
                page=target_page,
                page_size=page_size,
                batch_size=batch_size,
                has_more=has_more,
                two_columns=two_columns,
            )
            return

        if text.startswith("📥 دانلود ویدیو "):
            if not await check_user_limit(chat_id):
                free_lim = get_limit("youtube_download", 0)
                vip_lim = get_limit("youtube_download", 1)
                await update.message.reply_text(
                    f"❌ محدودیت دانلود روزانه شما ($ {free_lim} $ ویدیو برای عادی، $ {vip_lim} $ ویدیو برای VIP) به پایان رسیده است."
                )
                return

            try:
                index = int(text.replace("📥 دانلود ویدیو ", "").strip()) - 1
                videos = state_data.get("videos", [])

                if index < 0 or index >= len(videos):
                    await update.message.reply_text(
                        f"❌ شماره نامعتبر است. لطفاً عددی بین 1 تا {len(videos)} وارد کنید."
                    )
                    return

                selected_video = videos[index]

                set_state(
                    chat_id,
                    "waiting_yt_format",
                    yt_url=selected_video["url"],
                )
                await update.message.reply_text(
                    "✅ ویدیو انتخاب شد! فرمت را انتخاب کنید 👇",
                    reply_markup=get_yt_format_keyboard(),
                )

            except ValueError:
                await update.message.reply_text("❌ فرمت شماره اشتباه است.")
            except Exception as e:
                print(f"❌ Error: {e}")
                await update.message.reply_text("❌ خطایی در انتخاب ویدیو رخ داد.")
        return

    elif step == "waiting_yt_subtitle_link":
        if "youtube.com" not in text and "youtu.be" not in text:
            await update.message.reply_text("❌ لینک یوتیوب نامعتبر است.")
            return
        await send_yt_subtitle_options(update.message, chat_id, text.strip())
        return

    elif step == "waiting_yt_link":
        if "youtube.com" not in text and "youtu.be" not in text:
            await update.message.reply_text("❌ لینک نامعتبر است.")
            return

        dl_format = state_data.get("format")
        if dl_format and not await check_user_limit(chat_id):
            await update.message.reply_text(
                "❌ محدودیت دانلود روزانه شما ($ 1 $ ویدیو برای عادی، $ 20 $ ویدیو برای VIP) به پایان رسیده است."
            )
            return

        status_msg = await update.message.reply_text("⏳ در حال بررسی لینک...")

        try:
            info = await get_video_info_cached(text)
        except Exception as e:
            print(f"get_video_info error: {e}")
            try:
                await status_msg.delete()
            except Exception:
                pass
            await update.message.reply_text(
                "❌ خطا در دریافت اطلاعات ویدیو. لطفاً دوباره تلاش کنید."
            )
            return

        try:
            await status_msg.delete()
        except Exception:
            pass

        if not info:
            await update.message.reply_text(
                "❌ ویدیو پیدا نشد یا یوتیوب در دسترس نیست. لینک را بررسی کنید."
            )
            return

        if not await check_video_info_allowed(info):
            await update.message.reply_text(MSG_BLOCKED_CHANNEL)
            return

        if not dl_format:
            set_state(chat_id, "waiting_yt_format", yt_url=text)
            await update.message.reply_text(
                "✅ لینک دریافت شد! فرمت را انتخاب کنید 👇",
                reply_markup=get_yt_format_keyboard(),
            )
            return

        set_state(chat_id, "waiting_yt_link", format=dl_format)
        await _send_yt_post_format_prompt(
            context, update.message, chat_id, text, dl_format, use_token=True
        )
        return

    elif step == "waiting_yt_format":
        url = state_data.get("yt_url")
        if not url:
            await update.message.reply_text(
                "❌ لینک منقضی شده. دوباره از منو لینک را ارسال کنید."
            )
            return

        if text not in (BTN_YT_VIDEO, BTN_YT_AUDIO):
            await update.message.reply_text(
                "لطفاً یکی از دکمه‌های «دانلود ویدیو» یا «دانلود MP3» را بزنید.",
                reply_markup=get_yt_format_keyboard(),
            )
            return

        if not await check_user_limit(chat_id):
            await update.message.reply_text(
                "❌ محدودیت دانلود روزانه شما ($ 1 $ ویدیو برای عادی، $ 20 $ ویدیو برای VIP) به پایان رسیده است."
            )
            return

        format_type = "video" if text == BTN_YT_VIDEO else "audio"

        await _send_yt_post_format_prompt(
            context, update.message, chat_id, url, format_type, use_token=False
        )
        return
