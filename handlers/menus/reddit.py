# handlers/menus/reddit.py

from telegram import Update
from telegram.ext import ContextTypes

from core.keyboards import get_back_only_keyboard, get_reddit_menu_keyboard
from core.state_manager import set_state
from handlers.ensure_membership import ensure_membership


async def btn_reddit_req(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_membership(update, context):
        return
    await update.message.reply_text(
        "🟠 به بخش ردیت (Reddit) خوش آمدید.\nیک گزینه را انتخاب کنید:",
        reply_markup=get_reddit_menu_keyboard(),
    )


async def btn_rd_post_link_req(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_membership(update, context):
        return
    chat_id = str(update.effective_chat.id)
    set_state(chat_id, "waiting_rd_post_link")
    await update.message.reply_text(
        "🔗 لطفاً لینک پست ردیت (`reddit.com/r/.../comments/...` یا لینک اشتراک‌گذاری `/s/...` یا `redd.it/...`) را ارسال کنید:\n"
        "💡 ویدیو (با صدا)، عکس/گالری، متن پست، کامنت‌های برتر و ترجمه فارسی پشتیبانی می‌شود.",
        reply_markup=get_back_only_keyboard(),
    )


async def btn_rd_subreddit_req(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_membership(update, context):
        return
    chat_id = str(update.effective_chat.id)
    set_state(chat_id, "waiting_rd_subreddit")
    await update.message.reply_text(
        "🔥 لطفاً نام ساب‌ردیت مورد نظر (مثلاً `programming` یا `r/LocalLLaMA` یا `Damnthatsinteresting`) یا لینک آن را ارسال کنید:",
        reply_markup=get_back_only_keyboard(),
    )


async def btn_rd_search_req(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_membership(update, context):
        return
    chat_id = str(update.effective_chat.id)
    set_state(chat_id, "waiting_rd_search")
    await update.message.reply_text(
        "🔍 لطفاً موضوع یا کلمه کلیدی مورد نظر خود را برای جستجو در ردیت ارسال کنید:\n"
        "💡 برای جستجو داخل یک ساب‌ردیت خاص می‌توانید بنویسید: `r/programming python`",
        reply_markup=get_back_only_keyboard(),
    )
