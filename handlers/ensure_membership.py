import asyncio
import logging
import os
import time
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest
from dotenv import load_dotenv

from core.database.settings import get_setting
from services.cache_service import cache_get, cache_set

load_dotenv()
logger = logging.getLogger(__name__)

CHANNEL_ID = os.getenv("CHANNEL_ID")
CHANNEL_URL = os.getenv("CHANNEL_URL")

# Positive membership cache TTL (default: 30 minutes to minimize Bale API calls)
MEMBERSHIP_CACHE_TTL_SEC = max(60, int(os.getenv("MEMBERSHIP_CACHE_TTL_SEC", "1800")))
# Secondary long-lived cache for previously verified members (default: 24 hours)
MEMBERSHIP_VERIFIED_GRACE_TTL_SEC = max(
    3600, int(os.getenv("MEMBERSHIP_VERIFIED_GRACE_TTL_SEC", "86400"))
)
# Short grace cache on transient API errors so a user isn't delayed repeatedly
MEMBERSHIP_ERROR_GRACE_TTL_SEC = max(
    15, int(os.getenv("MEMBERSHIP_ERROR_GRACE_TTL_SEC", "90"))
)
# Bound get_chat_member wait time so Bale disruptions don't stall handlers
MEMBERSHIP_API_TIMEOUT_SEC = max(
    2.0, float(os.getenv("MEMBERSHIP_API_TIMEOUT_SEC", "6.0"))
)
# Circuit breaker: temporarily bypass checks after consecutive transient API errors
MEMBERSHIP_CB_THRESHOLD = max(2, int(os.getenv("MEMBERSHIP_CB_THRESHOLD", "3")))
MEMBERSHIP_CB_OPEN_SEC = max(30, int(os.getenv("MEMBERSHIP_CB_OPEN_SEC", "180")))
# Fail-open on Bale API/network disruptions (default: enabled)
MEMBERSHIP_FAIL_OPEN = os.getenv("MEMBERSHIP_FAIL_OPEN", "1").strip().lower() not in (
    "0",
    "false",
    "no",
    "off",
)

FORCE_JOIN_SETTING_KEY = "force_join_enabled"
RECHECK_MEMBERSHIP_CALLBACK = "check_membership_again"

_VALID_MEMBER_STATUSES = frozenset({"member", "administrator", "creator", "owner"})
_DEFINITE_NON_MEMBER_STATUSES = frozenset({"left", "kicked"})
_DEFINITE_NON_MEMBER_ERR_MARKERS = (
    "user not found",
    "user_not_participant",
    "participant_id_invalid",
)

# In-memory circuit breaker state for Bale get_chat_member disruptions
_cb_consecutive_failures: int = 0
_cb_open_until: float = 0.0


def is_membership_circuit_open() -> bool:
    """Return True while the Bale API disruption circuit breaker is open."""
    return time.monotonic() < _cb_open_until


def get_membership_circuit_status() -> dict:
    """Snapshot of the circuit breaker state for diagnostics/admin panel."""
    remaining = max(0.0, _cb_open_until - time.monotonic())
    return {
        "open": remaining > 0.0,
        "remaining_sec": int(remaining),
        "consecutive_failures": _cb_consecutive_failures,
        "threshold": MEMBERSHIP_CB_THRESHOLD,
    }


def reset_membership_circuit() -> None:
    """Reset the membership circuit breaker state."""
    global _cb_consecutive_failures, _cb_open_until
    _cb_consecutive_failures = 0
    _cb_open_until = 0.0


def _record_api_success() -> None:
    global _cb_consecutive_failures, _cb_open_until
    _cb_consecutive_failures = 0
    _cb_open_until = 0.0


def _record_api_failure(exc: Exception) -> None:
    global _cb_consecutive_failures, _cb_open_until
    _cb_consecutive_failures += 1
    if _cb_consecutive_failures >= MEMBERSHIP_CB_THRESHOLD:
        _cb_open_until = time.monotonic() + MEMBERSHIP_CB_OPEN_SEC
        logger.warning(
            "[membership] Bale API circuit breaker OPEN for %ds after %d consecutive failures (%s: %s)",
            MEMBERSHIP_CB_OPEN_SEC,
            _cb_consecutive_failures,
            type(exc).__name__,
            exc,
        )


def _is_definite_non_member_error(exc: Exception) -> bool:
    if not isinstance(exc, BadRequest):
        return False
    msg = str(exc).lower()
    return any(marker in msg for marker in _DEFINITE_NON_MEMBER_ERR_MARKERS)


async def is_force_join_enabled() -> bool:
    """Check dynamic admin toggle for mandatory channel membership (defaults to True)."""
    try:
        val = await get_setting(FORCE_JOIN_SETTING_KEY, "1")
        return str(val).strip() != "0"
    except Exception as exc:
        logger.debug("[membership] get_setting fallback to enabled: %s", exc)
        return True


def build_membership_keyboard() -> InlineKeyboardMarkup:
    """Build inline keyboard with channel join link and instant re-check button."""
    rows: list[list[InlineKeyboardButton]] = []
    if CHANNEL_URL:
        rows.append([InlineKeyboardButton("📢 عضویت در کانال", url=CHANNEL_URL)])
    rows.append(
        [
            InlineKeyboardButton(
                "🔄 عضو شدم / بررسی مجدد",
                callback_data=RECHECK_MEMBERSHIP_CALLBACK,
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


async def is_user_channel_member(bot, user_id: str | int) -> bool:
    """Check channel membership with caching, fail-open on Bale outages, and circuit breaker."""
    if not CHANNEL_ID:
        return True

    if not await is_force_join_enabled():
        return True

    uid = str(user_id)
    cache_key = f"channel_member:{CHANNEL_ID}:{uid}"
    verified_key = f"channel_member_verified:{CHANNEL_ID}:{uid}"

    cached = await cache_get(cache_key)
    if cached is not None and bool(cached):
        return True

    # If Bale get_chat_member is currently experiencing an outage, bypass immediately
    if is_membership_circuit_open():
        return True

    try:
        member = await asyncio.wait_for(
            bot.get_chat_member(
                chat_id=CHANNEL_ID,
                user_id=user_id,
            ),
            timeout=MEMBERSHIP_API_TIMEOUT_SEC,
        )
        _record_api_success()
        status = str(getattr(member, "status", "") or "").strip().lower()
        if status in _VALID_MEMBER_STATUSES:
            await cache_set(cache_key, 1, ttl_sec=MEMBERSHIP_CACHE_TTL_SEC)
            await cache_set(
                verified_key, 1, ttl_sec=MEMBERSHIP_VERIFIED_GRACE_TTL_SEC
            )
            return True
        if status in _DEFINITE_NON_MEMBER_STATUSES:
            return False

        # Unexpected/empty status from Bale API — honor grace cache or fail-open
        logger.warning(
            "[membership] Unexpected member status=%r for user=%s", status, uid
        )
        if MEMBERSHIP_FAIL_OPEN or bool(await cache_get(verified_key)):
            await cache_set(cache_key, 1, ttl_sec=MEMBERSHIP_ERROR_GRACE_TTL_SEC)
            return True
        return False

    except Exception as e:
        if _is_definite_non_member_error(e):
            _record_api_success()
            return False

        _record_api_failure(e)
        logger.warning("[membership] Transient API error (%s): %s", type(e).__name__, e)

        if MEMBERSHIP_FAIL_OPEN or bool(await cache_get(verified_key)):
            await cache_set(cache_key, 1, ttl_sec=MEMBERSHIP_ERROR_GRACE_TTL_SEC)
            return True

    return False


async def ensure_membership(update, context) -> bool:
    user = getattr(update, "effective_user", None)
    if not user:
        return True

    if await is_user_channel_member(context.bot, user.id):
        return True

    reply_markup = build_membership_keyboard()
    text = (
        "🛑 برای استفاده از این بخش، ابتدا در کانال عضو شوید.\n"
        "بعد از عضویت، دکمه «🔄 عضو شدم / بررسی مجدد» را بزنید یا دوباره امتحان کنید."
    )

    if update.callback_query:
        try:
            await update.callback_query.answer(
                "ابتدا باید عضو کانال شوید.",
                show_alert=True,
            )
        except Exception:
            pass

        try:
            await update.callback_query.message.reply_text(
                text,
                reply_markup=reply_markup,
            )
        except Exception as e:
            logger.warning("[membership reply callback] %s: %s", type(e).__name__, e)

    elif update.message:
        try:
            await update.message.reply_text(
                text,
                reply_markup=reply_markup,
            )
        except Exception as e:
            logger.warning("[membership reply message] %s: %s", type(e).__name__, e)

    return False


async def handle_recheck_membership_callback(update, context) -> None:
    """Handle '🔄 عضو شدم / بررسی مجدد' inline button presses."""
    query = getattr(update, "callback_query", None)
    user = getattr(update, "effective_user", None)
    if not query or not user:
        return

    is_member = await is_user_channel_member(context.bot, user.id)
    if is_member:
        try:
            await query.answer("✅ عضویت شما تایید شد!", show_alert=False)
        except Exception:
            pass
        try:
            await query.edit_message_text(
                "✅ عضویت شما در کانال تایید شد!\n"
                "اکنون می‌توانید گزینه مورد نظر خود را از منو انتخاب کنید یا لینک خود را ارسال کنید."
            )
        except Exception:
            pass
        return

    try:
        await query.answer(
            "❌ هنوز عضویت شما در کانال ثبت نشده است. ابتدا عضو شوید و دوباره تلاش کنید.",
            show_alert=True,
        )
    except Exception:
        pass
