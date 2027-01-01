from telegram import Update
from telegram.ext import ContextTypes

from core.state_manager import set_state
from core.keyboards import get_music_menu_keyboard
from handlers.ensure_membership import ensure_membership



async def btn_music_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_membership(update, context):
        return
    await update.message.reply_text(
        "🎵 به بخش موسیقی خوش آمدید!\nیک گزینه را انتخاب کنید 👇",
        reply_markup=get_music_menu_keyboard(),
    )


async def btn_music_track_req(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_membership(update, context):
        return
    chat_id = str(update.effective_chat.id)
    set_state(chat_id, "waiting_music_track")
    await update.message.reply_text("🔍 نام آهنگ یا خواننده را بفرستید:")


async def btn_music_album_req(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_membership(update, context):
        return
    chat_id = str(update.effective_chat.id)
    set_state(chat_id, "waiting_music_album")
    await update.message.reply_text("💿 نام آلبوم را برای جستجو بفرستید:")


async def btn_music_artist_req(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_membership(update, context):
        return
    chat_id = str(update.effective_chat.id)
    set_state(chat_id, "waiting_music_artist")
    await update.message.reply_text("🎤 نام خواننده مورد نظر را بفرستید:")


async def btn_music_lyrics_req(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_membership(update, context):
        return
    chat_id = str(update.effective_chat.id)
    set_state(chat_id, "waiting_music_lyrics")
    await update.message.reply_text(
        "📝 یک تیکه از متن یا شعر آهنگ (فارسی یا انگلیسی) را بفرستید:\n"
        "💡 مثال: `I'm blinded by the lights` یا `برام از آسمون ستاره بچین`\n\n"
        "هر چقدر جمله دقیق‌تر باشد، نتیجه بهتر پیدا می‌شود."
    )


async def btn_music_identify_req(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_membership(update, context):
        return
    chat_id = str(update.effective_chat.id)
    set_state(chat_id, "waiting_music_identify")
    await update.message.reply_text(
        "🎙 یکی از موارد زیر را ارسال کنید:\n"
        "• پیام صوتی (ویس)\n"
        "• فایل صوتی\n"
        "• ویدیو (حداکثر ۳ دقیقه)\n\n"
        "ربات سعی می‌کند نام آهنگ را تشخیص دهد و نتیجه را برای دانلود نشان می‌دهد."
    )
