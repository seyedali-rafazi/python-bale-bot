# core/database/user_ai.py
# Per-user daily limits for AI chat questions.

import asyncio

from core.limits import FREE_LIMITS, VIP_LIMITS, get_limit
from .counters import decrement_period_usage, get_period_usage, increment_period_usage
from .utils import get_tehran_today
from .vip import is_vip

AI_LIMIT_FREE = FREE_LIMITS["ai_chat"]
AI_LIMIT_VIP = VIP_LIMITS["ai_chat"]


async def get_user_ai_limit(user_id: str) -> int:
    vip = await is_vip(user_id)
    return get_limit("ai_chat", 1 if vip else 0)


async def get_ai_questions_today(user_id: str) -> int:
    return await get_period_usage(
        user_id,
        "ai_chat_count",
        "ai_chat_date",
        get_tehran_today(),
        cache_service="ai_chat",
    )


async def can_user_ask_ai(user_id: str) -> tuple[bool, int, int]:
    """Returns (allowed, used_today, limit)."""
    vip, used = await asyncio.gather(
        is_vip(user_id),
        get_ai_questions_today(user_id),
    )
    limit = get_limit("ai_chat", 1 if vip else 0)
    return used < limit, used, limit


async def increment_ai_question(user_id: str) -> int:
    # Do NOT pass monitor_section here: quota is reserved before calling the AI API,
    # and monitoring success/failure is logged in handlers/states/state_ai.py once the
    # AI response actually succeeds or fails.
    return await increment_period_usage(
        user_id,
        "ai_chat_count",
        "ai_chat_date",
        get_tehran_today(),
        cache_service="ai_chat",
    )


async def decrement_ai_question(user_id: str) -> None:
    await decrement_period_usage(
        user_id,
        "ai_chat_count",
        "ai_chat_date",
        get_tehran_today(),
        cache_service="ai_chat",
    )
