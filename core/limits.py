# core/limits.py
"""Default and dynamically overridable per-tier usage limits (persisted in DB settings)."""

from __future__ import annotations

import json
import logging

logger = logging.getLogger(__name__)

CUSTOM_LIMITS_SETTING_KEY = "custom_limits"

DEFAULT_FREE_LIMITS: dict[str, int] = {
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

DEFAULT_VIP_LIMITS: dict[str, int] = {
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

# Live mutable dicts (updated in-place when admin changes limits or on startup)
FREE_LIMITS: dict[str, int] = dict(DEFAULT_FREE_LIMITS)
VIP_LIMITS: dict[str, int] = dict(DEFAULT_VIP_LIMITS)

LIMIT_LABELS: dict[str, str] = {
    "youtube_download": "🎬 یوتیوب",
    "yt_archive": "📚 آرشیو یوتیوب",
    "instagram_usage": "📸 اینستاگرام",
    "tiktok_download": "🎭 تیک‌تاک",
    "music_download": "🎵 موسیقی",
    "spotify_usage": "🟢 اسپاتیفای",
    "soundcloud_usage": "🎧 ساندکلاد",
    "twitter_usage": "𝕏 توییتر / X",
    "reddit_usage": "🟠 ردیت",
    "pinterest_search": "📌 پینترست",
    "telegram_download": "✈️ تلگرام",
    "github_download": "💻 گیت‌هاب",
    "kaggle_download": "🗂 کاگل",
    "ai_chat": "🤖 هوش مصنوعی",
    "web_search": "🔍 جستجوی وب",
    "smart_abstract": "📝 خلاصه‌ساز هوشمند",
    "citation": "📚 استناد علمی",
}

LIMIT_ALIASES: dict[str, str] = {
    "yt": "youtube_download",
    "youtube": "youtube_download",
    "arc": "yt_archive",
    "archive": "yt_archive",
    "ig": "instagram_usage",
    "insta": "instagram_usage",
    "instagram": "instagram_usage",
    "tt": "tiktok_download",
    "tiktok": "tiktok_download",
    "music": "music_download",
    "sp": "spotify_usage",
    "spotify": "spotify_usage",
    "sc": "soundcloud_usage",
    "soundcloud": "soundcloud_usage",
    "x": "twitter_usage",
    "twitter": "twitter_usage",
    "rd": "reddit_usage",
    "reddit": "reddit_usage",
    "pin": "pinterest_search",
    "pinterest": "pinterest_search",
    "tg": "telegram_download",
    "telegram": "telegram_download",
    "gh": "github_download",
    "github": "github_download",
    "kg": "kaggle_download",
    "kaggle": "kaggle_download",
    "ai": "ai_chat",
    "web": "web_search",
    "abstract": "smart_abstract",
    "cite": "citation",
}


def resolve_limit_key(name: str) -> str | None:
    """Resolve a full limit key or short alias (e.g. 'yt' -> 'youtube_download')."""
    raw = (name or "").strip().lower()
    if raw in DEFAULT_FREE_LIMITS:
        return raw
    return LIMIT_ALIASES.get(raw)


def get_limit(key: str, is_vip: int) -> int:
    limits = VIP_LIMITS if is_vip == 1 else FREE_LIMITS
    if key not in limits:
        raise KeyError(f"Unknown limit key: {key!r}")
    return limits[key]


def _serialize_overrides() -> str:
    free_ov = {
        k: v for k, v in FREE_LIMITS.items() if v != DEFAULT_FREE_LIMITS.get(k)
    }
    vip_ov = {
        k: v for k, v in VIP_LIMITS.items() if v != DEFAULT_VIP_LIMITS.get(k)
    }
    return json.dumps({"free": free_ov, "vip": vip_ov}, ensure_ascii=False)


def apply_limit_overrides_dict(data: dict | None) -> None:
    """Apply an overrides dict {'free': {...}, 'vip': {...}} to live FREE_LIMITS/VIP_LIMITS."""
    FREE_LIMITS.clear()
    FREE_LIMITS.update(DEFAULT_FREE_LIMITS)
    VIP_LIMITS.clear()
    VIP_LIMITS.update(DEFAULT_VIP_LIMITS)

    if not isinstance(data, dict):
        return

    for tier_name, target in (("free", FREE_LIMITS), ("vip", VIP_LIMITS)):
        tier_map = data.get(tier_name)
        if not isinstance(tier_map, dict):
            continue
        for k, raw_val in tier_map.items():
            if k not in target:
                continue
            try:
                val = max(0, int(raw_val))
            except (TypeError, ValueError):
                continue
            target[k] = val


async def load_limit_overrides() -> None:
    """Load persisted dynamic limit overrides from PostgreSQL settings table."""
    try:
        from core.database.settings import get_setting

        raw = await get_setting(CUSTOM_LIMITS_SETTING_KEY, "")
        if not raw:
            return
        parsed = json.loads(raw) if isinstance(raw, str) else raw
        apply_limit_overrides_dict(parsed)
        logger.info("✅ Loaded custom limit overrides from database")
    except Exception as exc:
        logger.warning("Could not load custom limit overrides (using defaults): %s", exc)


async def set_dynamic_limit(tier: str, key: str, value: int) -> int:
    """Update a limit at runtime for tier ('free' or 'vip') and persist to DB settings."""
    norm_tier = (tier or "").strip().lower()
    if norm_tier not in ("free", "vip"):
        raise ValueError("tier must be 'free' or 'vip'")
    resolved = resolve_limit_key(key)
    if not resolved:
        raise KeyError(f"Unknown limit key: {key!r}")
    val = max(0, int(value))

    target = VIP_LIMITS if norm_tier == "vip" else FREE_LIMITS
    target[resolved] = val

    from core.database.settings import set_setting

    await set_setting(CUSTOM_LIMITS_SETTING_KEY, _serialize_overrides())
    return val


async def reset_dynamic_limits(
    tier: str | None = None,
    key: str | None = None,
) -> None:
    """Reset one or all limits back to their defaults and persist to DB settings."""
    resolved = resolve_limit_key(key) if key else None
    tiers = [tier.strip().lower()] if tier else ["free", "vip"]

    for t in tiers:
        if t == "free":
            if resolved:
                FREE_LIMITS[resolved] = DEFAULT_FREE_LIMITS[resolved]
            else:
                FREE_LIMITS.clear()
                FREE_LIMITS.update(DEFAULT_FREE_LIMITS)
        elif t == "vip":
            if resolved:
                VIP_LIMITS[resolved] = DEFAULT_VIP_LIMITS[resolved]
            else:
                VIP_LIMITS.clear()
                VIP_LIMITS.update(DEFAULT_VIP_LIMITS)

    from core.database.settings import set_setting

    await set_setting(CUSTOM_LIMITS_SETTING_KEY, _serialize_overrides())


def get_all_limits_snapshot() -> list[dict]:
    """Return ordered list of all limits with current/default values for admin display."""
    out = []
    for key, label in LIMIT_LABELS.items():
        if key not in DEFAULT_FREE_LIMITS:
            continue
        cur_f = FREE_LIMITS[key]
        cur_v = VIP_LIMITS[key]
        def_f = DEFAULT_FREE_LIMITS[key]
        def_v = DEFAULT_VIP_LIMITS[key]
        out.append(
            {
                "key": key,
                "label": label,
                "free": cur_f,
                "vip": cur_v,
                "default_free": def_f,
                "default_vip": def_v,
                "modified": (cur_f != def_f) or (cur_v != def_v),
            }
        )
    return out
