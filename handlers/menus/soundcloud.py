# handlers/menus/soundcloud.py

from telegram import Update
from telegram.ext import ContextTypes

from core.keyboards import get_back_only_keyboard, get_soundcloud_menu_keyboard
from core.state_manager import set_state
from handlers.ensure_membership import ensure_membership


async def btn_soundcloud_req(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_membership(update, context):
        return
    await update.message.reply_text(
        "🎧 به بخش ساندکلاد (SoundCloud) خوش آمدید!\n"
        "• دانلود تک‌آهنگ و ریمیکس با تگ و کاور اصلی\n"
        "• جستجوی سریع آهنگ و ریمیکس\n"
        "• پشتیبانی کامل از پلی‌لیست و آلبوم (دانلود تکی یا یکجا ZIP)\n\n"
        "یک گزینه را انتخاب کنید 👇",
        reply_markup=get_soundcloud_menu_keyboard(),
    )


async def btn_sc_link_req(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_membership(update, context):
        return
    chat_id = str(update.effective_chat.id)
    set_state(chat_id, "waiting_sc_link")
    await update.message.reply_text(
        "🔗 لطفاً لینک ساندکلاد را ارسال کنید:\n"
        "• لینک آهنگ یا ریمیکس (`soundcloud.com/artist/track`)\n"
        "• لینک پلی‌لیست یا آلبوم (`soundcloud.com/artist/sets/...`)\n"
        "• لینک کوتاه اپ موبایل (`on.soundcloud.com/...`)\n\n"
        "💡 می‌توانید لینک‌های بعدی را پشت‌سرهم ارسال کنید.",
        reply_markup=get_back_only_keyboard(),
    )


async def btn_sc_search_track_req(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_membership(update, context):
        return
    chat_id = str(update.effective_chat.id)
    set_state(chat_id, "waiting_sc_search_track")
    await update.message.reply_text(
        "🔍 نام آهنگ، ریمیکس یا خواننده مورد نظر را برای جستجو در ساندکلاد بفرستید:\n"
        "💡 مثال: `Shayea` یا `Daft Punk remix`",
        reply_markup=get_back_only_keyboard(),
    )


async def btn_sc_search_set_req(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_membership(update, context):
        return
    chat_id = str(update.effective_chat.id)
    set_state(chat_id, "waiting_sc_search_set")
    await update.message.reply_text(
        "💿 نام پلی‌لیست یا آلبوم مورد نظر (یا لینک مستقیم آن در ساندکلاد) را بفرستید:\n"
        "💡 مثال: `Persian Rap` یا `Deep House Mix`",
        reply_markup=get_back_only_keyboard(),
    )
