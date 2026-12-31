# handlers/menus/twitter.py

from telegram import Update
from telegram.ext import ContextTypes

from core.keyboards import get_back_only_keyboard, get_twitter_menu_keyboard
from core.state_manager import set_state
from handlers.ensure_membership import ensure_membership


async def btn_twitter_req(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_membership(update, context):
        return
    await update.message.reply_text(
        "𝕏 به بخش توییتر / X خوش آمدید.\nیک گزینه را انتخاب کنید:",
        reply_markup=get_twitter_menu_keyboard(),
    )


async def btn_x_user_tweets_req(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_membership(update, context):
        return
    chat_id = str(update.effective_chat.id)
    set_state(chat_id, "waiting_x_username")
    await update.message.reply_text(
        "👤 لطفاً یوزرنیم کاربر (مثلاً `elonmusk` یا `@OpenAI`) یا لینک پروفایل X را ارسال کنید:",
        reply_markup=get_back_only_keyboard(),
    )


async def btn_x_search_req(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_membership(update, context):
        return
    chat_id = str(update.effective_chat.id)
    set_state(chat_id, "waiting_x_search")
    await update.message.reply_text(
        "🔍 لطفاً موضوع، کلمه کلیدی یا هشتگ مورد نظر خود را برای جستجو در X ارسال کنید:\n"
        "💡 می‌توانید از عملگرهای X مثل `from:OpenAI GPT` هم استفاده کنید.",
        reply_markup=get_back_only_keyboard(),
    )


async def btn_x_thread_req(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_membership(update, context):
        return
    chat_id = str(update.effective_chat.id)
    set_state(chat_id, "waiting_x_thread")
    await update.message.reply_text(
        "🧵 لطفاً لینک توییت یا رشته توییت (`x.com/.../status/...` یا `twitter.com/...`) را ارسال کنید:\n"
        "💡 حتی اگر لینک یکی از توییت‌های وسط رشته را بفرستید، کل رشته از ابتدا تا انتها استخراج می‌شود.",
        reply_markup=get_back_only_keyboard(),
    )
