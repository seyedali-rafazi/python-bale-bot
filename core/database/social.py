# core/database/social.py
"""Daily successful usage counters for Instagram, Twitter/X, and Reddit."""

from .counters import get_period_usage, increment_period_usage
from .utils import get_tehran_today


async def get_ig_usage(user_id) -> int:
    return await get_period_usage(
        user_id,
        "ig_dl_count",
        "ig_dl_date",
        get_tehran_today(),
        cache_service="instagram",
    )


async def increment_ig_usage(user_id) -> int:
    return await increment_period_usage(
        user_id,
        "ig_dl_count",
        "ig_dl_date",
        get_tehran_today(),
        monitor_section="instagram",
        cache_service="instagram",
    )


async def get_twitter_usage(user_id) -> int:
    return await get_period_usage(
        user_id,
        "twitter_count",
        "twitter_date",
        get_tehran_today(),
        cache_service="twitter",
    )


async def increment_twitter_usage(user_id) -> int:
    return await increment_period_usage(
        user_id,
        "twitter_count",
        "twitter_date",
        get_tehran_today(),
        monitor_section="twitter",
        cache_service="twitter",
    )


async def get_reddit_usage(user_id) -> int:
    return await get_period_usage(
        user_id,
        "reddit_count",
        "reddit_date",
        get_tehran_today(),
        cache_service="reddit",
    )


async def increment_reddit_usage(user_id) -> int:
    return await increment_period_usage(
        user_id,
        "reddit_count",
        "reddit_date",
        get_tehran_today(),
        monitor_section="reddit",
        cache_service="reddit",
    )


async def get_soundcloud_usage(user_id) -> int:
    return await get_period_usage(
        user_id,
        "soundcloud_count",
        "soundcloud_date",
        get_tehran_today(),
        cache_service="soundcloud",
    )


async def increment_soundcloud_usage(user_id) -> int:
    return await increment_period_usage(
        user_id,
        "soundcloud_count",
        "soundcloud_date",
        get_tehran_today(),
        monitor_section="soundcloud",
        cache_service="soundcloud",
    )


async def get_spotify_usage(user_id) -> int:
    return await get_period_usage(
        user_id,
        "spotify_count",
        "spotify_date",
        get_tehran_today(),
        cache_service="spotify",
    )


async def increment_spotify_usage(user_id) -> int:
    return await increment_period_usage(
        user_id,
        "spotify_count",
        "spotify_date",
        get_tehran_today(),
        monitor_section="spotify",
        cache_service="spotify",
    )
