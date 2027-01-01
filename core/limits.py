# limits.py

FREE_LIMITS = {
    "youtube_download": 1,
    "music_download": 6,
    "pinterest_search": 10,
    "tiktok_download": 5,
    "instagram_usage": 5,
    "twitter_usage": 5,
    "reddit_usage": 5,
    "soundcloud_usage": 8,
    "spotify_usage": 8,
    "github_download": 2,
    "smart_abstract": 2,
    "citation": 2,
    "web_search": 1,
    "yt_archive": 2,
    "ai_chat": 2,
    "telegram_download": 1,
    "kaggle_download": 1,
}

VIP_LIMITS = {
    "youtube_download": 20,
    "music_download": 20,
    "pinterest_search": 40,
    "tiktok_download": 30,
    "instagram_usage": 30,
    "twitter_usage": 30,
    "reddit_usage": 30,
    "soundcloud_usage": 35,
    "spotify_usage": 35,
    "github_download": 20,
    "smart_abstract": 20,
    "citation": 20,
    "web_search": 30,
    "yt_archive": 20,
    "ai_chat": 20,
    "telegram_download": 10,
    "kaggle_download": 5,
}


def get_limit(key: str, is_vip: int) -> int:
    limits = VIP_LIMITS if is_vip == 1 else FREE_LIMITS
    if key not in limits:
        raise KeyError(f"Unknown limit key: {key!r}")
    return limits[key]
