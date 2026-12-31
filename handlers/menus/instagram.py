from telegram import Update
from telegram.ext import ContextTypes

from core.state_manager import set_state
from core.keyboards import get_insta_menu_keyboard, get_back_only_keyboard
from handlers.ensure_membership import ensure_membership


async def btn_ig_req(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_membership(update, context):
        return
    await update.message.reply_text(
        "📸 به بخش اینستاگرام خوش آمدید. یک گزینه را انتخاب کنید:",
        reply_markup=get_insta_menu_keyboard(),
    )


async def btn_ig_link_dl_req(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_membership(update, context):
        return
    chat_id = str(update.effective_chat.id)
    set_state(chat_id, "waiting_ig_link")
    await update.message.reply_text(
        "🔗 لطفاً لینک پست یا ریلز اینستاگرام را ارسال کنید:",
        reply_markup=get_back_only_keyboard(),
    )


async def btn_ig_user_search_req(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_membership(update, context):
        return
    chat_id = str(update.effective_chat.id)
    set_state(chat_id, "waiting_ig_username")
    await update.message.reply_text(
        "👤 لطفاً یوزرنیم پیج (مثلاً `cristiano` یا `@cristiano`) یا لینک پروفایل عمومی را بفرستید:",
        reply_markup=get_back_only_keyboard(),
    )


async def btn_ig_global_search_req(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_membership(update, context):
        return
    chat_id = str(update.effective_chat.id)
    set_state(chat_id, "waiting_ig_global_search")
    await update.message.reply_text(
        "🔍 لطفاً موضوع، کلمه کلیدی یا هشتگ مورد نظر خود را برای جستجوی ریلز و پست بفرستید:",
        reply_markup=get_back_only_keyboard(),
    )


async def btn_ig_stories_req(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_membership(update, context):
        return
    chat_id = str(update.effective_chat.id)
    set_state(chat_id, "waiting_ig_stories")
    await update.message.reply_text(
        "⭕ لطفاً یوزرنیم پیج (مثلاً `cristiano` یا `@cristiano`) یا لینک پروفایل را بفرستید تا عکس پروفایل HD و استوری‌های ۲۴ ساعت اخیر را دریافت کنید:",
        reply_markup=get_back_only_keyboard(),
    )


async def btn_ig_reel_audio_req(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_membership(update, context):
        return
    chat_id = str(update.effective_chat.id)
    set_state(chat_id, "waiting_ig_reel_audio")
    await update.message.reply_text(
        "🎵 لطفاً لینک ریلز یا ویدیوی اینستاگرام را بفرستید تا صدای آن (MP3) را استخراج یا آهنگش را تشخیص دهم:",
        reply_markup=get_back_only_keyboard(),
    )
