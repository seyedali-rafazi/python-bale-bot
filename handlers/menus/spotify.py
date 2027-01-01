# handlers/menus/spotify.py

from telegram import Update
from telegram.ext import ContextTypes

from core.keyboards import get_back_only_keyboard, get_spotify_menu_keyboard
from core.state_manager import set_state
from handlers.ensure_membership import ensure_membership


async def btn_spotify_req(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_membership(update, context):
        return
    await update.message.reply_text(
        "🟢 به بخش اسپاتیفای (Spotify) خوش آمدید!\n"
        "• دانلود با لینک مستقیم (آهنگ، آلبوم و پلی‌لیست)\n"
        "• جستجوی اختصاصی آهنگ\n"
        "• جستجوی اختصاصی پلی‌لیست (دانلود تکی یا یکجا ZIP)\n"
        "• صف هوشمند دانلود برای سرعت و پایداری بالا\n\n"
        "یک گزینه را انتخاب کنید 👇",
        reply_markup=get_spotify_menu_keyboard(),
    )


async def btn_sp_link_req(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_membership(update, context):
        return
    chat_id = str(update.effective_chat.id)
    set_state(chat_id, "waiting_sp_link")
    await update.message.reply_text(
        "🔗 لطفاً لینک اسپاتیفای را ارسال کنید:\n"
        "• لینک آهنگ (`open.spotify.com/track/...`)\n"
        "• لینک آلبوم (`open.spotify.com/album/...`)\n"
        "• لینک پلی‌لیست (`open.spotify.com/playlist/...`)\n"
        "• لینک کوتاه (`spotify.link/...`) یا URI (`spotify:track:...`)\n\n"
        "💡 می‌توانید لینک‌های بعدی را پشت‌سرهم ارسال کنید.",
        reply_markup=get_back_only_keyboard(),
    )


async def btn_sp_search_track_req(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_membership(update, context):
        return
    chat_id = str(update.effective_chat.id)
    set_state(chat_id, "waiting_sp_search_track")
    await update.message.reply_text(
        "🔍 نام آهنگ یا خواننده مورد نظر را برای جستجو بفرستید:\n"
        "💡 مثال: `Blinding Lights` یا `Shayea`",
        reply_markup=get_back_only_keyboard(),
    )


async def btn_sp_search_playlist_req(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_membership(update, context):
        return
    chat_id = str(update.effective_chat.id)
    set_state(chat_id, "waiting_sp_search_playlist")
    await update.message.reply_text(
        "🎧 نام پلی‌لیست مورد نظر (یا لینک مستقیم پلی‌لیست/آلبوم اسپاتیفای) را بفرستید:\n"
        "💡 مثال: `Chill Vibes` یا `Persian Rap`",
        reply_markup=get_back_only_keyboard(),
    )
