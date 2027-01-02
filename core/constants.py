# core/constants.py

import os


def is_s3_enabled() -> bool:
    """Return True only when S3 cloud upload is explicitly enabled via S3_ENABLED."""
    return os.getenv("S3_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")


BTN_DL_YOUTUBE = "📺 یوتیوب"
BTN_DL_INSTA = "📸 اینستاگرام"
BTN_WEATHER = "🌤 آب و هوا"
BTN_YT_VIDEO = "🎥 دانلود ویدیو (تصویری)"
BTN_YT_AUDIO = "🎵 دانلود فایل صوتی (MP3)"
BTN_AI = "🤖 هوش مصنوعی"
BTN_AI_CHAT = "💬 دستیار هوشمند"
BTN_AI_OCR = "🖼 تبدیل عکس به متن (OCR)"
BTN_BACK = "🔙 بازگشت به منو"
BTN_AI_TTS = "🗣 تبدیل متن به صدا"
BTN_AI_IMAGE = "🎨 تولید عکس از متن"
BTN_TELEGRAM = "✈️ تلگرام"
BTN_TG_SINGLE = "🔍 دریافت یک پیام (با لینک)"
BTN_TG_LATEST = "آخرین پیام‌های کانال (۲۰ پیام)"

BTN_GOOGLE_SEARCH = "🔍 جستجوی وب"
BTN_GOOGLE_SEARCH_SUBJECT = "موضوع جستجو"
BTN_GOOGLE_SEARCH_LINK = "🔗 دانلود صفحه با لینک"


#  منوی یوتیوب
BTN_YT_LAST5 = "🆕 ۵ ویدیوی آخر کانال"
BTN_YT_CH_SEARCH = "🔎 جستجو در کانال خاص"
BTN_YT_GLOBAL = "🌍 جستجوی جهانی یوتیوب"
BTN_YT_LINK_VID = "🔗 دانلود ویدیو با لینک"
BTN_YT_LINK_MP3 = "🎵 لینک یوتیوب به MP3"
BTN_YT_SUBTITLE = "📝 دانلود زیرنویس (SRT)"
BTN_YT_TOP_VIDEOS = "🔥 ویدیوهای پر بازدید"
BTN_YT_MY_CACHE = "📚 کش مشترک یوتیوب"
BTN_YT_CACHE_SEARCH_TITLE = "🔍 جستجو در عنوان ویدیو"
BTN_YT_CACHE_SEARCH_CHANNEL = "🔍 جستجو در کانال"

#  منوی اینستاگرام
BTN_IG_LINK_DL = "🔗 دانلود با لینک (پست/ریلز)"
BTN_IG_USER_SEARCH = "👤 آخرین پست‌های پیج"
BTN_IG_GLOBAL_SEARCH = "🔍 جستجوی ریلز و پست"

# منو ترجمه
BTN_TRANSLATE = "🔤 ترجمه متن"
BTN_TR_FA_EN = "🇮🇷 فارسی به 🇬🇧 انگلیسی"
BTN_TR_EN_FA = "🇬🇧 انگلیسی به 🇮🇷 فارسی"

# پشتبانی
BTN_SUPPORT = "👨‍💻 پشتیبانی و مشکلات"
BALE_SUPPORT_URL = "https://ble.ir/digiachar_admin"
BTN_PROFILE = "🪪 حساب کاربری"
BTN_BUY_VIP = "خرید اشتراک 🌟"

# منوی برنامه‌نویسی
BTN_PROGRAMMING = "👨‍💻 برنامه‌نویسی و افزونه"
BTN_PROG_CHROME = "🌐 افزونه کروم"
BTN_PROG_FIREFOX = "🦊 افزونه فایرفاکس"
BTN_PROG_VSCODE = "💻 افزونه VS Code"


# منو موسیقی
BTN_MUSIC = "🎵 دانلود موسیقی"
BTN_MUSIC_TRACK = "🔍 جستجوی آهنگ"
BTN_MUSIC_ALBUM = "💿 جستجوی آلبوم"
BTN_MUSIC_ARTIST = "🎤 جستجوی خواننده"
BTN_MUSIC_LYRICS = "📝 جستجوی آهنگ با متن"
BTN_MUSIC_IDENTIFY = "🎙 تشخیص آهنگ از صدا/ویدیو"

BTN_MUSIC_SEARCH = "🔍 جستجوی آهنگ (نام/خواننده)"


# پینترست
BTN_PINTEREST = "📌 پینترست (جستجوی عکس)"
BTN_MORE_PINS = "عکس‌های بیشتر ➕"

# منوی تیک تاک
BTN_DL_TIKTOK = "🎵 تیک‌تاک"
BTN_TT_LINK = "🔗 دانلود تیک‌تاک (با لینک)"
BTN_TT_SEARCH = "🔍 جستجو با موضوع"
BTN_TT_TREND = "🔥 ویدیوهای ترند تیک‌تاک"

# منوی گیت‌هاب
BTN_PROG_GITHUB = "🐙 گیت‌هاب"
BTN_GH_DL_REPO = "📥 دانلود ریپازیتوری"
BTN_GH_RELEASES = "📦 ریلیزها (Releases)"
BTN_GH_SEARCH = "🔍 جستجو در گیت‌هاب"
BTN_GH_USER = "👤 ریپازیتوری‌های کاربر"

# منوی فضای ابری
BTN_CLOUD_STORAGE = "☁️ ذخیره ابری"
BTN_BUY_CLOUD = "خرید حجم ابری 🌟"
BTN_BUY_CLOUD_SIZE1 = "خرید  5GB حجم ابری 🌟"
BTN_BUY_CLOUD_SIZE2 = "خرید  10GB حجم ابری 🌟"
BTN_BUY_CLOUD_SIZE3 = "خرید  20GB حجم ابری 🌟"
BTN_BUY_CLOUD_SIZE4 = "خرید 50GB حجم ابری 🌟"
BTN_UPLOAD_TO_CLOUD = "📤 آپلود فایل"
BTN_CLOUD_FILES = "📂 فایل‌های من"

# منوی پردازش تصویر
BTN_IMAGE_PROCESSING = "🖼 پردازش تصویر"
BTN_IMG_CREATE_PDF = "📄 ساخت PDF از عکس‌ها"
BTN_IMG_CONVERT_FORMAT = "🔄 تبدیل فرمت عکس"
BTN_IMG_RESIZE = "📏 تغییر اندازه عکس"
BTN_IMG_REMOVE_BG = "✂️ حذف پس‌زمینه عکس"
BTN_MEDIA_VIDEO_TO_GIF = "🎬 تبدیل ویدیو به GIF"
BTN_MEDIA_EXTRACT_AUDIO = "🎵 استخراج صدا از ویدیو"

# منوی مقاله و تحقیقات
BTN_RESEARCH = "📚 مقاله و تحقیقات"
BTN_KAGGLE = "🗂 کاگل (دیتاست)"
BTN_KAGGLE_SEARCH = "🔍 جستجوی دیتاست"
BTN_KAGGLE_POPULAR = "🔥 دیتاست‌های محبوب"
BTN_KAGGLE_DL_LINK = "🔗 دانلود با لینک کاگل"
BTN_BOOK_DOWNLOAD = "📖 دانلود کتاب"
BTN_BOOK_SEARCH = "🔍 جستجوی کتاب"

# منوی دانلود نرم‌افزار
BTN_SOFTWARE = "📦 دانلود نرم‌افزار"
BTN_SOFTWARE_ANDROID = "📱 دانلود نرم‌افزار اندروید"
BTN_SOFTWARE_WINDOWS = "💻 دانلود نرم‌افزار ویندوز"

# منوی توییتر / X
BTN_TWITTER = "𝕏 توییتر / X"
BTN_X_USER_TWEETS = "👤 آخرین توییت‌های یک کاربر"
BTN_X_SEARCH = "🔍 جستجو در X"
BTN_X_THREAD = "🧵 خواندن رشته توییت"

# منوی ردیت / Reddit
BTN_REDDIT = "🟠 ردیت"
BTN_RD_POST_LINK = "🔗 دانلود و خواندن پست (با لینک)"
BTN_RD_SUBREDDIT = "🔥 پست‌های داغ ساب‌ردیت"
BTN_RD_SEARCH = "🔍 جستجو در ردیت"

# منوی ساندکلاد / SoundCloud
BTN_SOUNDCLOUD = "🎧 ساندکلاد"
BTN_SC_LINK = "🔗 دانلود با لینک (آهنگ/پلی‌لیست/آلبوم)"
BTN_SC_SEARCH_TRACK = "🔍 جستجوی آهنگ و ریمیکس"
BTN_SC_SEARCH_SET = "💿 جستجوی پلی‌لیست و آلبوم"

# منوی اسپاتیفای / Spotify
BTN_SPOTIFY = "🟢 اسپاتیفای"
BTN_SP_LINK = "🔗 دانلود با لینک (آهنگ/آلبوم/پلی‌لیست)"
BTN_SP_SEARCH_TRACK = "🔍 جستجوی آهنگ در اسپاتیفای"
BTN_SP_SEARCH_PLAYLIST = "🎧 جستجوی پلی‌لیست در اسپاتیفای"


