# core/keyboards.py

from functools import lru_cache
from telegram import (
    ReplyKeyboardMarkup,
    KeyboardButton,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from .constants import *


@lru_cache(maxsize=1)
def get_main_menu_keyboard():
    keyboard = [
        [
            KeyboardButton(BTN_PROFILE),
            KeyboardButton(BTN_CLOUD_STORAGE),
            KeyboardButton(BTN_BUY_VIP),
        ],
        [KeyboardButton(BTN_DL_YOUTUBE)],
        [KeyboardButton(BTN_DL_TIKTOK), KeyboardButton(BTN_SOUNDCLOUD), KeyboardButton(BTN_SPOTIFY)],
        [KeyboardButton(BTN_TWITTER), KeyboardButton(BTN_REDDIT), KeyboardButton(BTN_DL_INSTA)],
        [
            KeyboardButton(BTN_PINTEREST),
            KeyboardButton(BTN_TELEGRAM)
        ],
        [KeyboardButton(BTN_RESEARCH), KeyboardButton(BTN_YT_MY_CACHE)],
        [KeyboardButton(BTN_SOFTWARE)],
        [
            KeyboardButton(BTN_PROGRAMMING),
            KeyboardButton(BTN_GOOGLE_SEARCH),
        ],
        [KeyboardButton(BTN_TRANSLATE), KeyboardButton(BTN_WEATHER)],
        [KeyboardButton(BTN_AI), KeyboardButton(BTN_IMAGE_PROCESSING)],
        [KeyboardButton(BTN_MUSIC)],
        [KeyboardButton(BTN_SUPPORT)],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


@lru_cache(maxsize=1)
def get_software_menu_keyboard():
    keyboard = [
        [
            KeyboardButton(BTN_SOFTWARE_ANDROID),
            KeyboardButton(BTN_SOFTWARE_WINDOWS),
        ],
        [KeyboardButton(BTN_BACK)],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)



@lru_cache(maxsize=1)
def get_yt_format_keyboard():
    keyboard = [
        [KeyboardButton(BTN_YT_VIDEO)],
        [KeyboardButton(BTN_YT_AUDIO)],
        [KeyboardButton(BTN_YT_SUBTITLE)],
        [KeyboardButton(BTN_BACK)],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


@lru_cache(maxsize=1)
def get_ai_menu_keyboard():
    keyboard = [
        [KeyboardButton(BTN_AI_CHAT), KeyboardButton(BTN_AI_OCR)],
        [KeyboardButton(BTN_AI_TTS), KeyboardButton(BTN_AI_IMAGE)],
        [KeyboardButton(BTN_BACK)],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


@lru_cache(maxsize=1)
def get_music_menu_keyboard():
    keyboard = [
        [KeyboardButton(BTN_MUSIC_TRACK), KeyboardButton(BTN_MUSIC_ALBUM)],
        [KeyboardButton(BTN_MUSIC_ARTIST), KeyboardButton(BTN_MUSIC_LYRICS)],
        [KeyboardButton(BTN_MUSIC_IDENTIFY)],
        [KeyboardButton(BTN_BACK)],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


@lru_cache(maxsize=1)
def get_telegram_menu_keyboard():
    keyboard = [
        [KeyboardButton(BTN_TG_SINGLE)],
        [KeyboardButton(BTN_TG_LATEST)],
        [KeyboardButton(BTN_BACK)],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


@lru_cache(maxsize=1)
def get_youtube_menu_keyboard():
    keyboard = [
        [KeyboardButton(BTN_YT_LAST5), KeyboardButton(BTN_YT_CH_SEARCH)],
        [KeyboardButton(BTN_YT_GLOBAL)],
        [KeyboardButton(BTN_YT_MY_CACHE)],
        [KeyboardButton(BTN_YT_LINK_VID), KeyboardButton(BTN_YT_LINK_MP3)],
        [KeyboardButton(BTN_YT_SUBTITLE)],
        [KeyboardButton(BTN_BACK)],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


@lru_cache(maxsize=1)
def get_yt_archive_menu_keyboard():
    keyboard = [
        [KeyboardButton(BTN_YT_CACHE_SEARCH_TITLE)],
        [KeyboardButton(BTN_YT_CACHE_SEARCH_CHANNEL)],
        [KeyboardButton(BTN_BACK)],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


@lru_cache(maxsize=1)
def get_insta_menu_keyboard():
    keyboard = [
        [KeyboardButton(BTN_IG_LINK_DL)],
        [KeyboardButton(BTN_IG_USER_SEARCH), KeyboardButton(BTN_IG_GLOBAL_SEARCH)],
        [KeyboardButton(BTN_BACK)],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


@lru_cache(maxsize=1)
def get_translation_menu_keyboard():
    keyboard = [
        [KeyboardButton(BTN_TR_FA_EN)],
        [KeyboardButton(BTN_TR_EN_FA)],
        [KeyboardButton(BTN_BACK)],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


@lru_cache(maxsize=1)
def get_programming_menu_keyboard():
    keyboard = [
        [KeyboardButton(BTN_PROG_GITHUB)],
        [KeyboardButton(BTN_PROG_CHROME), KeyboardButton(BTN_PROG_FIREFOX)],
        [KeyboardButton(BTN_PROG_VSCODE)],
        [KeyboardButton(BTN_BACK)],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


@lru_cache(maxsize=1)
def get_tiktok_menu_keyboard():
    keyboard = [
        [KeyboardButton(BTN_TT_LINK)],
        [KeyboardButton(BTN_TT_SEARCH), KeyboardButton(BTN_TT_TREND)],
        [KeyboardButton(BTN_BACK)],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


@lru_cache(maxsize=1)
def get_github_menu_keyboard():
    keyboard = [
        [KeyboardButton(BTN_GH_DL_REPO), KeyboardButton(BTN_GH_RELEASES)],
        [KeyboardButton(BTN_GH_SEARCH), KeyboardButton(BTN_GH_USER)],
        [KeyboardButton(BTN_BACK)],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


@lru_cache(maxsize=1)
def _get_yt_delivery_keyboard_default():
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "📦 ارسال به صورت ZIP",
                    callback_data="ytdel_zip",
                )
            ],
            [
                InlineKeyboardButton(
                    "🎬 ارسال به صورت ویدیو (MP4)",
                    callback_data="ytdel_video",
                )
            ],
        ]
    )


def get_yt_delivery_keyboard(token: str | None = None):
    if not token:
        return _get_yt_delivery_keyboard_default()
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "📦 ارسال به صورت ZIP",
                    callback_data=f"ytdel_zip_{token}",
                )
            ],
            [
                InlineKeyboardButton(
                    "🎬 ارسال به صورت ویدیو (MP4)",
                    callback_data=f"ytdel_video_{token}",
                )
            ],
        ]
    )


@lru_cache(maxsize=1)
def _get_yt_quality_telegram_keyboard_default():
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("144p", callback_data="ytqual_144")],
            [InlineKeyboardButton("240p", callback_data="ytqual_240")],
            [InlineKeyboardButton("360p", callback_data="ytqual_360")],
            [InlineKeyboardButton("480p", callback_data="ytqual_480")],
            [InlineKeyboardButton("720p", callback_data="ytqual_720")],
        ]
    )


def get_yt_quality_telegram_keyboard(token: str | None = None):
    if not token:
        return _get_yt_quality_telegram_keyboard_default()
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("144p", callback_data=f"ytqual_144_{token}")],
            [InlineKeyboardButton("240p", callback_data=f"ytqual_240_{token}")],
            [InlineKeyboardButton("360p", callback_data=f"ytqual_360_{token}")],
            [InlineKeyboardButton("480p", callback_data=f"ytqual_480_{token}")],
            [InlineKeyboardButton("720p", callback_data=f"ytqual_720_{token}")],
        ]
    )


def get_yt_quality_server_keyboard(token: str | None = None):
    return get_yt_quality_telegram_keyboard(token=token)


@lru_cache(maxsize=1)
def get_cloud_menu_keyboard():
    keyboard = [
        [KeyboardButton(BTN_UPLOAD_TO_CLOUD)],
        [KeyboardButton(BTN_CLOUD_FILES)],
        [KeyboardButton(BTN_BUY_CLOUD)],
        [KeyboardButton(BTN_BACK)],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


@lru_cache(maxsize=1)
def get_cloud_buy_keyboard():
    keyboard = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("5 GB", callback_data="cloud_buy_5gb")],
            [InlineKeyboardButton("10 GB", callback_data="cloud_buy_10gb")],
            [InlineKeyboardButton("20 GB", callback_data="cloud_buy_20gb")],
            [InlineKeyboardButton("50 GB", callback_data="cloud_buy_50gb")],
        ]
    )
    return keyboard


@lru_cache(maxsize=1)
def get_google_search_menu_keyboard():
    keyboard = [
        [KeyboardButton(BTN_GOOGLE_SEARCH_SUBJECT)],
        [KeyboardButton(BTN_GOOGLE_SEARCH_LINK)],
        [KeyboardButton(BTN_BACK)],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


@lru_cache(maxsize=1)
def get_image_processing_menu_keyboard():
    keyboard = [
        [KeyboardButton(BTN_IMG_CREATE_PDF), KeyboardButton(BTN_IMG_CONVERT_FORMAT)],
        [KeyboardButton(BTN_IMG_RESIZE), KeyboardButton(BTN_IMG_REMOVE_BG)],
        [KeyboardButton(BTN_MEDIA_VIDEO_TO_GIF), KeyboardButton(BTN_MEDIA_EXTRACT_AUDIO)],
        [KeyboardButton(BTN_BACK)],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


@lru_cache(maxsize=1)
def get_research_menu_keyboard():
    keyboard = [
        [KeyboardButton(BTN_KAGGLE)],
        [KeyboardButton(BTN_BOOK_DOWNLOAD)],
        [KeyboardButton(BTN_BACK)],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


@lru_cache(maxsize=1)
def get_book_menu_keyboard():
    keyboard = [
        [KeyboardButton(BTN_BOOK_SEARCH)],
        [KeyboardButton(BTN_BACK)],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


@lru_cache(maxsize=1)
def get_kaggle_menu_keyboard():
    keyboard = [
        [KeyboardButton(BTN_KAGGLE_SEARCH)],
        [KeyboardButton(BTN_KAGGLE_POPULAR)],
        [KeyboardButton(BTN_KAGGLE_DL_LINK)],
        [KeyboardButton(BTN_BACK)],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


@lru_cache(maxsize=1)
def get_twitter_menu_keyboard():
    keyboard = [
        [KeyboardButton(BTN_X_USER_TWEETS)],
        [KeyboardButton(BTN_X_SEARCH), KeyboardButton(BTN_X_THREAD)],
        [KeyboardButton(BTN_BACK)],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


@lru_cache(maxsize=1)
def get_reddit_menu_keyboard():
    keyboard = [
        [KeyboardButton(BTN_RD_POST_LINK)],
        [KeyboardButton(BTN_RD_SUBREDDIT), KeyboardButton(BTN_RD_SEARCH)],
        [KeyboardButton(BTN_BACK)],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


@lru_cache(maxsize=1)
def get_soundcloud_menu_keyboard():
    keyboard = [
        [KeyboardButton(BTN_SC_LINK)],
        [KeyboardButton(BTN_SC_SEARCH_TRACK), KeyboardButton(BTN_SC_SEARCH_SET)],
        [KeyboardButton(BTN_BACK)],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


@lru_cache(maxsize=1)
def get_spotify_menu_keyboard():
    keyboard = [
        [KeyboardButton(BTN_SP_LINK)],
        [KeyboardButton(BTN_SP_SEARCH_TRACK), KeyboardButton(BTN_SP_SEARCH_PLAYLIST)],
        [KeyboardButton(BTN_BACK)],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


@lru_cache(maxsize=1)
def get_back_only_keyboard():
    return ReplyKeyboardMarkup([[KeyboardButton(BTN_BACK)]], resize_keyboard=True)
