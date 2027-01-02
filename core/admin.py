# core/admin.py


from telegram import Update
from telegram.error import Forbidden, RetryAfter
from telegram.ext import ContextTypes
from core.database import (
    get_total_users,
    set_vip,
    get_users_batch,
    count_users_by_filter,
    mark_users_blocked,
    count_blocked_users,
    get_total_vip_users,
    reset_user_limits,
    reset_all_user_limits,
    add_vip_time_to_all,
    set_vip_expire_date,
    get_full_user_info,
    give_5gb_to_existing_vips,
    add_cloud_storage,
    get_user_cloud_info,
)
import json
import os
import logging
import time
from dotenv import load_dotenv
import asyncio
from core.database import get_setting, set_setting
from core.database.yt_blacklist import (
    add_channel_blacklist,
    remove_channel_blacklist,
    list_channel_blacklist,
    add_blocked_word,
    remove_blocked_word,
    list_blocked_words,
)
from core.database.youtube import (
    count_cache_needing_metadata,
    backfill_youtube_cache_metadata,
    count_incomplete_cache_rows,
    purge_incomplete_youtube_cache,
    purge_all_youtube_cache,
    drop_legacy_user_youtube_archive_table,
)
from datetime import datetime
from core.task_utils import track_task


load_dotenv()
logger = logging.getLogger(__name__)
# آیدی عددی ادمین را در فایل .env قرار دهید
ADMIN_ID = os.getenv("ADMIN_ID")


def is_admin_id(user_id) -> bool:
    """Strictly verify whether user_id matches the configured ADMIN_ID."""
    raw = ADMIN_ID if ADMIN_ID is not None else os.getenv("ADMIN_ID")
    admin_id = (str(raw) if raw is not None else "").strip()
    if not admin_id or user_id is None:
        return False
    return str(user_id).strip() == admin_id


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)
    if not is_admin_id(chat_id):
        return

    total_users, vip_users, blocked_users = await asyncio.gather(
        get_total_users(),
        get_total_vip_users(),
        count_blocked_users(),
    )
    normal_users = total_users - vip_users

    await update.message.reply_text(
        f"📊 **آمار ربات:**\n\n"
        f"تعداد کل کاربران: $ {total_users} $ نفر\n"
        f"کاربران عادی: $ {normal_users} $ نفر\n"
        f"کاربران VIP: $ {vip_users} $ نفر\n"
        f"کاربران بلاک‌شده: $ {blocked_users} $ نفر"
    )


async def cmd_setvip(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)
    if not is_admin_id(chat_id):
        return

    if len(context.args) < 2:
        await update.message.reply_text(
            "❌ فرمت اشتباه است. مثال:\n`/setvip 123456789 1` برای فعال کردن\n`/setvip 123456789 0` برای غیرفعال کردن"
        )
        return

    target_user = context.args[0]
    try:
        status = int(context.args[1])
        if status not in (0, 1):
            raise ValueError("status must be 0 or 1")
    except ValueError:
        await update.message.reply_text("❌ مقدار وضعیت باید `0` یا `1` باشد.")
        return

    await set_vip(target_user, status)
    status_text = "VIP شد 🌟" if status == 1 else "از VIP خارج شد ❌"

    await update.message.reply_text(f"✅ کاربر {target_user} {status_text}")


async def cmd_setexpire(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)
    if not is_admin_id(chat_id):
        return

    if len(context.args) < 2:
        await update.message.reply_text(
            "❌ فرمت اشتباه است. مثال:\n"
            "`/setexpire 123456789 27` - مجوز VIP برای 27 روز دیگر"
        )
        return

    target_user = context.args[0]
    try:
        days = int(context.args[1])
        if days < 1:
            await update.message.reply_text("❌ تعداد روز باید بیشتر از صفر باشد.")
            return
    except ValueError:
        await update.message.reply_text("❌ لطفاً یک عدد صحیح برای روز‌ها وارد کنید.")
        return

    success, expire_dt = await set_vip_expire_date(target_user, days)

    if success:
        await update.message.reply_text(
            f"✅ کاربر {target_user} VIP برای {days} روز دیگر شد.\n"
            f"تاریخ انقضا: {expire_dt.strftime('%Y-%m-%d %H:%M:%S')}"
        )
    else:
        await update.message.reply_text("❌ خطا در تنظیم VIP.")


async def cmd_userinfo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)
    if not is_admin_id(chat_id):
        return

    if len(context.args) < 1:
        await update.message.reply_text(
            "❌ فرمت اشتباه است. مثال:\n`/userinfo 123456789`"
        )
        return

    target_user = context.args[0]
    user_data = await get_full_user_info(target_user)

    if not user_data:
        await update.message.reply_text(f"❌ کاربر {target_user} یافت نشد.")
        return

    # Parse the data
    (
        user_id,
        username,
        is_vip,
        join_date,
        vip_expire_date,
        yt_count,
        yt_date,
        music_count,
        music_date,
        pinterest_count,
        pinterest_date,
        tt_dl_count,
        tt_dl_date,
        gh_count,
        gh_date,
    ) = user_data

    # Format VIP status
    vip_status = "✅ VIP" if is_vip == 1 else "❌ عادی"

    # Format expire date
    if vip_expire_date:
        try:
            expire_dt = datetime.fromisoformat(vip_expire_date)
            now = datetime.now()
            if expire_dt > now:
                remaining = (expire_dt - now).days
                expire_text = f"{expire_dt.strftime('%Y-%m-%d %H:%M:%S')}\n({remaining} روز باقی مانده)"
            else:
                expire_text = f"{expire_dt.strftime('%Y-%m-%d %H:%M:%S')}\n(منقضی شده)"
        except ValueError:
            expire_text = vip_expire_date
    else:
        expire_text = "بدون تاریخ انقضا"

    info_text = f"""
📋 **اطلاعات کاربر {target_user}**

👤 نام کاربری: {username if username else "تعیین نشده"}
📱 شناسه: {user_id}
🎯 وضعیت: {vip_status}
📅 تاریخ انقضای VIP: {expire_text}
📝 تاریخ عضویت: {join_date if join_date else "نامشخص"}

📊 **آمار استفاده:**

🎬 یوتیوب:
   ├─ دانلود‌ها: {yt_count}
   └─ آخرین استفاده: {yt_date if yt_date else "هرگز"}

🎵 موسیقی:
   ├─ دانلود‌ها: {music_count}
   └─ آخرین استفاده: {music_date if music_date else "هرگز"}

📌 Pinterest:
   ├─ دانلود‌ها: {pinterest_count}
   └─ آخرین استفاده: {pinterest_date if pinterest_date else "هرگز"}

🎭 TikTok:
   ├─ دانلود‌ها: {tt_dl_count}
   └─ آخرین استفاده: {tt_dl_date if tt_dl_date else "هرگز"}

💻 GitHub:
   ├─ دانلود‌ها: {gh_count}
   └─ آخرین استفاده: {gh_date if gh_date else "هرگز"}
"""

    await update.message.reply_text(info_text)


_BROADCAST_CHECKPOINT_KEY = "broadcast_checkpoint"
_BROADCAST_BATCH_SIZE = 200
_BROADCAST_BLOCKED_FLUSH_SIZE = 50
_BROADCAST_CHECKPOINT_EVERY = 100
_BROADCAST_MSG_TIMEOUT_SEC = 15.0
_BROADCAST_MAX_RETRIES = 2
_BLOCKED_ERROR_MARKERS = (
    "bot was blocked",
    "blocked by the user",
    "user is deactivated",
    "chat not found",
    "forbidden",
    "kicked",
    "user not found",
    "can't initiate conversation",
)

_broadcast_task: asyncio.Task | None = None
_broadcast_lock = asyncio.Lock()
_broadcast_state: dict = {
    "running": False,
    "target_filter": "all",
    "total": 0,
    "processed": 0,
    "sent": 0,
    "success": 0,
    "blocked": 0,
    "rate_limited": 0,
    "other_fail": 0,
    "fail": 0,
    "current_rps": 0.0,
    "last_user_id": None,
}


def _get_broadcast_rps() -> float:
    try:
        val = float(os.getenv("BROADCAST_RPS", "12"))
    except ValueError:
        val = 12.0
    return max(1.0, min(40.0, val))


def _get_broadcast_workers() -> int:
    try:
        val = int(os.getenv("BROADCAST_WORKERS", "6"))
    except ValueError:
        val = 6
    return max(2, min(12, val))


def _is_blocked_error(exc: Exception) -> bool:
    if isinstance(exc, Forbidden):
        return True
    msg = str(exc).lower()
    return any(marker in msg for marker in _BLOCKED_ERROR_MARKERS)


class _AdaptiveRateLimiter:
    """Global token-spacing rate limiter with shared RetryAfter cooldown."""

    def __init__(self, target_rps: float, min_rps: float = 2.0):
        self.target_rps = max(min_rps, float(target_rps))
        self.min_rps = min(min_rps, self.target_rps)
        self.current_rps = self.target_rps
        self._lock = asyncio.Lock()
        self._next_allowed = 0.0
        self._pause_until = 0.0
        self._ok_streak = 0

    async def acquire(self) -> None:
        while True:
            async with self._lock:
                now = time.monotonic()
                wait_until = max(self._next_allowed, self._pause_until)
                if now >= wait_until:
                    self._next_allowed = now + (1.0 / max(self.min_rps, self.current_rps))
                    return
                delay = wait_until - now
            await asyncio.sleep(min(delay, 5.0))

    async def on_rate_limit(self, retry_after: float) -> None:
        cooldown = max(1.0, float(retry_after)) + 0.5
        async with self._lock:
            now = time.monotonic()
            self._pause_until = max(self._pause_until, now + cooldown)
            self._next_allowed = max(self._next_allowed, self._pause_until)
            self.current_rps = max(self.min_rps, self.current_rps * 0.5)
            self._ok_streak = 0

    async def on_success(self) -> None:
        async with self._lock:
            self._ok_streak += 1
            if self._ok_streak >= 80 and self.current_rps < self.target_rps:
                self.current_rps = min(self.target_rps, self.current_rps * 1.1)
                self._ok_streak = 0


def is_broadcast_running() -> bool:
    return _broadcast_task is not None and not _broadcast_task.done()


def get_broadcast_status() -> dict:
    return dict(_broadcast_state, running=is_broadcast_running())


async def get_broadcast_checkpoint() -> dict | None:
    raw = await get_setting(_BROADCAST_CHECKPOINT_KEY, "")
    if not raw:
        return None
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or not data.get("message_text"):
            return None
        return data
    except (ValueError, TypeError):
        return None


async def _save_broadcast_checkpoint(payload: dict) -> None:
    try:
        await set_setting(_BROADCAST_CHECKPOINT_KEY, json.dumps(payload, ensure_ascii=False))
    except Exception as exc:
        logger.warning("Failed to save broadcast checkpoint: %s", exc)


async def clear_broadcast_checkpoint() -> None:
    try:
        await set_setting(_BROADCAST_CHECKPOINT_KEY, "")
    except Exception as exc:
        logger.warning("Failed to clear broadcast checkpoint: %s", exc)


async def stop_broadcast():
    global _broadcast_task
    if _broadcast_task is not None and not _broadcast_task.done():
        logger.info("Cancelling ongoing admin broadcast...")
        _broadcast_task.cancel()
        try:
            await _broadcast_task
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.warning("Error awaiting broadcast cancellation: %s", e)
    _broadcast_task = None
    _broadcast_state["running"] = False


async def _flush_blocked_buffer(blocked_buffer: list[str]) -> None:
    if not blocked_buffer:
        return
    to_mark = blocked_buffer[:]
    blocked_buffer.clear()
    try:
        await mark_users_blocked(to_mark)
    except Exception as exc:
        logger.warning("Failed to bulk-mark %d blocked users: %s", len(to_mark), exc)


async def _run_broadcast_job(
    bot,
    admin_chat_id: str,
    message_text: str,
    total_users: int,
    target_filter: str = "all",
    resume_checkpoint: dict | None = None,
):
    sent = int(resume_checkpoint.get("sent", 0)) if resume_checkpoint else 0
    blocked = int(resume_checkpoint.get("blocked", 0)) if resume_checkpoint else 0
    rate_limited = int(resume_checkpoint.get("rate_limited", 0)) if resume_checkpoint else 0
    other_fail = int(resume_checkpoint.get("other_fail", 0)) if resume_checkpoint else 0
    processed = int(resume_checkpoint.get("processed", 0)) if resume_checkpoint else 0
    cursor = resume_checkpoint.get("last_user_id") if resume_checkpoint else None
    last_safe_cursor = cursor

    filter_labels = {"all": "همه کاربران", "vip": "کاربران VIP", "free": "کاربران عادی"}
    filter_label = filter_labels.get(target_filter, "همه کاربران")

    target_rps = _get_broadcast_rps()
    num_workers = _get_broadcast_workers()
    limiter = _AdaptiveRateLimiter(target_rps=target_rps)
    # Unbounded queue prevents deadlock on worker requeue; producer enforces soft backpressure.
    queue: asyncio.Queue[tuple[str, int] | None] = asyncio.Queue()
    blocked_buffer: list[str] = []
    in_flight: set[str] = set()
    completed_since_cp = 0
    producer_done = False
    last_fetched_uid: str | None = cursor
    done_cursor_lock = asyncio.Lock()
    sent_order_done: set[str] = set()
    fetched_order: list[str] = []

    def _sync_state() -> None:
        _broadcast_state.update(
            {
                "running": True,
                "target_filter": target_filter,
                "total": total_users,
                "processed": processed,
                "sent": sent,
                "success": sent,
                "blocked": blocked,
                "rate_limited": rate_limited,
                "other_fail": other_fail,
                "fail": blocked + other_fail,
                "current_rps": round(limiter.current_rps, 1),
                "last_user_id": last_safe_cursor,
            }
        )

    def _build_checkpoint() -> dict:
        return {
            "target_filter": target_filter,
            "message_text": message_text,
            "last_user_id": last_safe_cursor,
            "total": total_users,
            "processed": processed,
            "sent": sent,
            "blocked": blocked,
            "rate_limited": rate_limited,
            "other_fail": other_fail,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        }

    def _advance_safe_cursor_locked() -> None:
        nonlocal last_safe_cursor
        # Advance cursor monotonically only through contiguous completed user IDs.
        idx = 0
        while idx < len(fetched_order) and fetched_order[idx] in sent_order_done:
            last_safe_cursor = fetched_order[idx]
            sent_order_done.discard(fetched_order[idx])
            idx += 1
        if idx > 0:
            del fetched_order[:idx]

    _sync_state()
    await _save_broadcast_checkpoint(_build_checkpoint())

    async def _producer() -> None:
        nonlocal last_fetched_uid, producer_done
        fetch_cursor = cursor
        while True:
            users_batch = await get_users_batch(
                after_user_id=fetch_cursor,
                limit=_BROADCAST_BATCH_SIZE,
                target_filter=target_filter,
                exclude_blocked=True,
            )
            if not users_batch:
                break
            fetch_cursor = users_batch[-1]
            last_fetched_uid = fetch_cursor
            async with done_cursor_lock:
                fetched_order.extend(users_batch)
            for uid in users_batch:
                while queue.qsize() >= _BROADCAST_BATCH_SIZE * 2:
                    await asyncio.sleep(0.05)
                queue.put_nowait((uid, 0))
        producer_done = True

    async def _worker() -> None:
        nonlocal sent, blocked, rate_limited, other_fail, processed, completed_since_cp
        while True:
            item = await queue.get()
            if item is None:
                queue.task_done()
                return

            uid, attempt = item
            in_flight.add(uid)
            requeue = False
            try:
                await limiter.acquire()
                await asyncio.wait_for(
                    bot.send_message(chat_id=uid, text=message_text),
                    timeout=_BROADCAST_MSG_TIMEOUT_SEC,
                )
                sent += 1
                await limiter.on_success()
            except RetryAfter as exc:
                rate_limited += 1
                retry_wait = max(1.0, float(exc.retry_after))
                logger.warning("Broadcast RetryAfter %ss (global cooldown)", retry_wait)
                await limiter.on_rate_limit(retry_wait)
                if attempt < _BROADCAST_MAX_RETRIES:
                    requeue = True
                else:
                    other_fail += 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if _is_blocked_error(exc):
                    blocked += 1
                    blocked_buffer.append(uid)
                    if len(blocked_buffer) >= _BROADCAST_BLOCKED_FLUSH_SIZE:
                        await _flush_blocked_buffer(blocked_buffer)
                else:
                    other_fail += 1
                    logger.debug("Broadcast send error for %s: %s", uid, exc)
            finally:
                in_flight.discard(uid)
                if requeue:
                    queue.put_nowait((uid, attempt + 1))
                queue.task_done()

            if requeue:
                continue

            processed += 1
            completed_since_cp += 1
            async with done_cursor_lock:
                sent_order_done.add(uid)
                _advance_safe_cursor_locked()
            _sync_state()

            if completed_since_cp >= _BROADCAST_CHECKPOINT_EVERY:
                completed_since_cp = 0
                await _save_broadcast_checkpoint(_build_checkpoint())

    logger.info(
        "Admin broadcast (%s) started: total=%s, rps=%.1f, workers=%d, resumed=%s",
        target_filter,
        total_users,
        target_rps,
        num_workers,
        bool(resume_checkpoint),
    )

    worker_tasks: list[asyncio.Task] = []
    producer_task: asyncio.Task | None = None
    finished_cleanly = False

    try:
        producer_task = asyncio.create_task(_producer(), name="bcast_producer")
        worker_tasks = [
            asyncio.create_task(_worker(), name=f"bcast_worker_{i}")
            for i in range(num_workers)
        ]
        await producer_task
        await queue.join()
        for _ in range(num_workers):
            queue.put_nowait(None)
        await asyncio.gather(*worker_tasks)
        await _flush_blocked_buffer(blocked_buffer)
        await clear_broadcast_checkpoint()
        finished_cleanly = True

        summary_text = (
            f"✅ ارسال همگانی به پایان رسید!\n\n"
            f"🎯 مخاطبان: {filter_label}\n"
            f"👥 کل مخاطبان هدف: {total_users:,}\n"
            f"📨 پردازش شده: {processed:,}\n"
            f"✅ ارسال موفق: {sent:,}\n"
            f"🚫 بلاک‌شده / دیلیت‌اکانت: {blocked:,}\n"
            f"⏳ رخداد محدودیت سرعت (429): {rate_limited:,}\n"
            f"❌ سایر خطاها: {other_fail:,}"
        )
        try:
            await bot.send_message(chat_id=admin_chat_id, text=summary_text)
        except Exception:
            pass

    except asyncio.CancelledError:
        for t in worker_tasks:
            t.cancel()
        if producer_task and not producer_task.done():
            producer_task.cancel()
        await asyncio.gather(
            *(t for t in ([producer_task] + worker_tasks) if t is not None),
            return_exceptions=True,
        )
        await _flush_blocked_buffer(blocked_buffer)
        _sync_state()
        await _save_broadcast_checkpoint(_build_checkpoint())
        logger.info(
            "Broadcast paused/cancelled: processed=%d, sent=%d, blocked=%d, other_fail=%d",
            processed,
            sent,
            blocked,
            other_fail,
        )
        try:
            await bot.send_message(
                chat_id=admin_chat_id,
                text=(
                    f"⚠️ ارسال همگانی متوقف شد (چک‌پوینت ذخیره شد).\n"
                    f"📨 پردازش شده: {processed:,} / {total_users:,}\n"
                    f"✅ موفق: {sent:,} | 🚫 بلاک: {blocked:,} | ❌ سایر: {other_fail:,}\n\n"
                    "می‌توانید از پنل مدیریت → پیام همگانی، ادامه ارسال را بزنید."
                ),
            )
        except Exception:
            pass
        raise
    except Exception as e:
        for t in worker_tasks:
            t.cancel()
        if producer_task and not producer_task.done():
            producer_task.cancel()
        await asyncio.gather(
            *(t for t in ([producer_task] + worker_tasks) if t is not None),
            return_exceptions=True,
        )
        await _flush_blocked_buffer(blocked_buffer)
        _sync_state()
        await _save_broadcast_checkpoint(_build_checkpoint())
        logger.exception("Unexpected error in broadcast task: %s", e)
        try:
            await bot.send_message(
                chat_id=admin_chat_id,
                text=f"❌ خطا در ارسال همگانی (چک‌پوینت ذخیره شد): {e}",
            )
        except Exception:
            pass
    finally:
        _broadcast_state["running"] = False
        if finished_cleanly:
            _broadcast_state["last_user_id"] = None


async def start_broadcast_job(
    bot,
    admin_chat_id: str,
    message_text: str,
    target_filter: str = "all",
) -> tuple[bool, str, int]:
    """Start a background broadcast job safely under lock."""
    global _broadcast_task
    flt = (target_filter or "all").lower()
    if flt not in ("all", "vip", "free"):
        flt = "all"

    async with _broadcast_lock:
        if is_broadcast_running():
            return (
                False,
                "⚠️ یک ارسال همگانی در حال حاضر در حال اجرا است. لطفاً تا اتمام یا توقف آن منتظر بمانید.",
                0,
            )

        total_users = await count_users_by_filter(flt, exclude_blocked=True)
        if total_users == 0:
            return False, "❌ هیچ کاربر قابل ارسالی در این گروه یافت نشد.", 0

        _broadcast_task = track_task(
            _run_broadcast_job(
                bot=bot,
                admin_chat_id=admin_chat_id,
                message_text=message_text,
                total_users=total_users,
                target_filter=flt,
                resume_checkpoint=None,
            ),
            name="admin_broadcast",
        )
        return True, "", total_users


async def resume_broadcast_job(bot, admin_chat_id: str) -> tuple[bool, str, int]:
    """Resume the last paused/interrupted broadcast from its saved DB checkpoint."""
    global _broadcast_task
    async with _broadcast_lock:
        if is_broadcast_running():
            return False, "⚠️ یک ارسال همگانی در حال حاضر در حال اجرا است.", 0

        cp = await get_broadcast_checkpoint()
        if not cp:
            return False, "❌ چک‌پوینت ذخیره‌شده‌ای برای ادامه یافت نشد.", 0

        flt = str(cp.get("target_filter") or "all").lower()
        if flt not in ("all", "vip", "free"):
            flt = "all"
        total_users = int(cp.get("total") or 0) or await count_users_by_filter(flt, exclude_blocked=True)

        _broadcast_task = track_task(
            _run_broadcast_job(
                bot=bot,
                admin_chat_id=admin_chat_id,
                message_text=str(cp["message_text"]),
                total_users=total_users,
                target_filter=flt,
                resume_checkpoint=cp,
            ),
            name="admin_broadcast",
        )
        remaining = max(0, total_users - int(cp.get("processed", 0)))
        return True, "", remaining


async def cmd_messageuser(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)
    if not is_admin_id(chat_id):
        return

    text = update.message.text
    parts = text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await update.message.reply_text(
            "❌ متن پیام را وارد کنید.\nمثال:\n`/messageuser سلام کاربران عزیز`"
        )
        return

    message_text = parts[1]
    ok, err, total_users = await start_broadcast_job(
        bot=context.bot,
        admin_chat_id=chat_id,
        message_text=message_text,
        target_filter="all",
    )
    if not ok:
        await update.message.reply_text(err)
        return

    await update.message.reply_text(
        f"⏳ ارسال همگانی در پس‌زمینه آغاز شد.\nتعداد کل کاربران: {total_users}\nگزارش پایان ارسال برای شما ارسال خواهد شد."
    )


async def cmd_reset_limits(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)
    if not is_admin_id(chat_id):
        return

    await reset_all_user_limits()

    await update.message.reply_text("✅ محدودیت‌های تمامی کاربران با موفقیت ریست شد.")


async def cmd_toggle_yt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)
    if not is_admin_id(chat_id):
        return

    # دریافت وضعیت فعلی
    current_status = await get_setting("youtube_enabled", "1")

    # تغییر وضعیت
    new_status = "0" if current_status == "1" else "1"
    await set_setting("youtube_enabled", new_status)

    status_text = "فعال ✅" if new_status == "1" else "غیرفعال ❌"
    await update.message.reply_text(f"وضعیت دانلودر یوتیوب: {status_text}")


async def cmd_toggle_force_join(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)
    if not is_admin_id(chat_id):
        return

    from handlers.ensure_membership import (
        FORCE_JOIN_SETTING_KEY,
        get_membership_circuit_status,
        reset_membership_circuit,
    )

    current_status = str(await get_setting(FORCE_JOIN_SETTING_KEY, "1")).strip()
    arg = (context.args[0].strip().lower() if context.args else "")

    if arg in ("status", "info"):
        new_status = current_status
    elif arg in ("on", "1", "enable", "true"):
        new_status = "1"
        await set_setting(FORCE_JOIN_SETTING_KEY, new_status)
        reset_membership_circuit()
    elif arg in ("off", "0", "disable", "false"):
        new_status = "0"
        await set_setting(FORCE_JOIN_SETTING_KEY, new_status)
    else:
        new_status = "0" if current_status != "0" else "1"
        await set_setting(FORCE_JOIN_SETTING_KEY, new_status)
        if new_status == "1":
            reset_membership_circuit()

    cb = get_membership_circuit_status()
    status_text = "فعال ✅" if new_status != "0" else "غیرفعال ❌"
    cb_note = (
        f"\n⚡ مدار اختلال بله فعلاً باز است ({cb['remaining_sec']} ثانیه باقی‌مانده)."
        if cb["open"]
        else ""
    )
    await update.message.reply_text(
        f"📢 وضعیت عضویت اجباری کانال: {status_text}{cb_note}\n"
        f"(استفاده: `/forcejoin` یا `/forcejoin on|off|status`)"
    )


async def cmd_clean_disk(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)
    if not is_admin_id(chat_id):
        return

    from core.disk_guard import (
        ACTIVE_FILE_MIN_AGE_SEC,
        DOWNLOAD_CLEANUP_DIRS,
        cleanup_downloads_sync,
        get_disk_usage_snapshot,
    )

    # Default: delete inactive temp files older than 5 minutes; optional arg: minutes (e.g. /cleandisk 0)
    max_age_sec = ACTIVE_FILE_MIN_AGE_SEC
    if context.args:
        try:
            mins = max(0, int(context.args[0]))
            max_age_sec = mins * 60
        except ValueError:
            pass

    scanned, deleted, errors, freed_bytes, skipped_active = await asyncio.to_thread(
        cleanup_downloads_sync,
        DOWNLOAD_CLEANUP_DIRS,
        max_age_sec,
        protect_active=True,
    )
    snap = get_disk_usage_snapshot()
    freed_mb = freed_bytes / (1024 * 1024)
    await update.message.reply_text(
        f"🧹 **پاک‌سازی فایل‌های موقت انجام شد**\n\n"
        f"🗑 حذف‌شده: {deleted} فایل ({freed_mb:.1f} MB آزاد شد)\n"
        f"🛡 محافظت‌شده (در حال اجرا): {skipped_active} فایل\n"
        f"📂 بررسی‌شده: {scanned} فایل | خطا: {errors}\n"
        f"💾 فضای آزاد SSD: {snap['free_gb']:.2f} / {snap['total_gb']:.1f} GB ({100 - snap['used_pct']:.1f}% آزاد)"
    )


async def cmd_drain(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Toggle/manage Drain Mode so admin can safely restart after active uploads finish."""
    chat_id = str(update.effective_chat.id)
    if not is_admin_id(chat_id):
        return

    from core.task_utils import (
        disable_drain_mode,
        enable_drain_mode,
        get_drain_status,
        is_draining,
    )

    arg = (context.args[0].strip().lower() if context.args else "")
    if arg in ("status", "info"):
        st = get_drain_status()
        state_txt = "فعال 🚧 (درخواست جدید مسدود)" if st["draining"] else "غیرفعال ✅ (حالت عادی)"
        await update.message.reply_text(
            f"🚧 **وضعیت حالت آماده ری‌استارت (Drain):** {state_txt}\n"
            f"⚙️ کارهای زنده در حال اجرا: {st['in_flight']} (آپلود حجیم: {st['upload_slots_in_use']})\n"
            f"(استفاده: `/drain` یا `/drain on|off|status`)"
        )
        return

    should_enable = (
        True
        if arg in ("on", "1", "start", "enable")
        else False
        if arg in ("off", "0", "stop", "disable")
        else (not is_draining())
    )

    if should_enable:
        st = enable_drain_mode(bot=context.bot, notify_chat_id=chat_id)
        if st["in_flight"] == 0:
            await update.message.reply_text(
                "🚧 **حالت آماده ری‌استارت (Drain) فعال شد.**\n\n"
                "✅ در حال حاضر هیچ پروسه یا آپلودی در حال اجرا نیست (کارهای زنده: 0).\n"
                "همین الان می‌توانید با خیال راحت ربات را ری‌استارت کنید.\n"
                "(برای بازگشت به حالت عادی: `/drain off`)"
            )
        else:
            await update.message.reply_text(
                "🚧 **حالت آماده ری‌استارت (Drain) فعال شد.**\n\n"
                f"⏳ تعداد کارهای زنده در حال اجرا: **{st['in_flight']}**\n"
                "درخواست‌های جدید کاربران موقتاً متوقف شد و کارهای فعلی بدون قطعی ادامه می‌دهند.\n"
                "به محض اینکه همه کارها تمام شوند، به شما پیام می‌دهم.\n"
                "(برای لغو: `/drain off`)"
            )
    else:
        st = disable_drain_mode()
        await update.message.reply_text(
            "✅ **حالت آماده ری‌استارت (Drain) غیرفعال شد.**\n"
            f"ربات مجدداً درخواست‌های کاربران را می‌پذیرد. (کارهای زنده: {st['in_flight']})"
        )


async def cmd_setlimit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Dynamically change or reset Free/VIP daily limits for any section."""
    chat_id = str(update.effective_chat.id)
    if not is_admin_id(chat_id):
        return

    from core.limits import (
        LIMIT_LABELS,
        get_all_limits_snapshot,
        reset_dynamic_limits,
        resolve_limit_key,
        set_dynamic_limit,
    )

    args = context.args or []
    if not args:
        lines = ["🎛 **محدودیت‌های فعلی بخش‌ها (رایگان / VIP):**\n"]
        for item in get_all_limits_snapshot():
            mark = " ✏️" if item["modified"] else ""
            lines.append(
                f"• {item['label']} (`{item['key']}`): رایگان **{item['free']}** | VIP **{item['vip']}**{mark}"
            )
        lines.append(
            "\n📌 **مثال‌ها:**\n"
            "• `/setlimit free yt 0` (خاموش کردن یوتیوب برای کاربران رایگان)\n"
            "• `/setlimit vip yt 50` (تغییر سقف یوتیوب VIP به ۵۰)\n"
            "• `/setlimit free ig 2` (تغییر اینستاگرام رایگان به ۲)\n"
            "• `/setlimit reset` (بازگردانی همه به پیش‌فرض)\n"
            "• `/setlimit reset yt` (بازگردانی فقط یوتیوب به پیش‌فرض)\n\n"
            "نام‌های کوتاه: `yt`, `arc`, `ig`, `tt`, `music`, `sp`, `sc`, `x`, `rd`, `pin`, `tg`, `gh`, `kg`, `ai`, `web`"
        )
        await update.message.reply_text("\n".join(lines), parse_mode="Markdown")
        return

    cmd = args[0].strip().lower()
    if cmd == "reset":
        if len(args) >= 2:
            key = resolve_limit_key(args[1])
            if not key:
                await update.message.reply_text(f"❌ بخش `{args[1]}` شناخته نشد.", parse_mode="Markdown")
                return
            await reset_dynamic_limits(key=key)
            await update.message.reply_text(
                f"♻️ محدودیت بخش **{LIMIT_LABELS.get(key, key)}** به مقدار پیش‌فرض بازگشت.",
                parse_mode="Markdown",
            )
        else:
            await reset_dynamic_limits()
            await update.message.reply_text("♻️ تمام محدودیت‌ها به مقادیر پیش‌فرض بازگردانده شدند.")
        return

    if len(args) < 3 or cmd not in ("free", "vip"):
        await update.message.reply_text(
            "❌ فرمت اشتباه است. مثال:\n"
            "`/setlimit free yt 0`\n"
            "`/setlimit vip yt 30`\n"
            "`/setlimit reset`",
            parse_mode="Markdown",
        )
        return

    key = resolve_limit_key(args[1])
    if not key:
        await update.message.reply_text(
            f"❌ بخش `{args[1]}` شناخته نشد. برای دیدن لیست بخش‌ها `/setlimit` را بزنید.",
            parse_mode="Markdown",
        )
        return

    try:
        val = int(args[2])
        if val < 0:
            raise ValueError("negative")
    except ValueError:
        await update.message.reply_text("❌ مقدار باید یک عدد صحیح ۰ یا بزرگ‌تر باشد.")
        return

    saved = await set_dynamic_limit(cmd, key, val)
    tier_label = "رایگان 🆓" if cmd == "free" else "VIP 💎"
    extra = " (غیرفعال برای این سطح 🚫)" if saved == 0 else ""
    await update.message.reply_text(
        f"✅ محدودیت **{LIMIT_LABELS.get(key, key)}** برای کاربران **{tier_label}** روی **{saved}** تنظیم شد.{extra}",
        parse_mode="Markdown",
    )


async def cmd_resetuser(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)
    if not is_admin_id(chat_id):
        return

    if len(context.args) < 1:
        await update.message.reply_text(
            "❌ فرمت اشتباه است. مثال:\n`/resetuser 123456789`"
        )
        return

    target_user = context.args[0]

    await reset_user_limits(target_user)

    await update.message.reply_text(
        f"✅ محدودیت‌های کاربر $ {target_user} $ با موفقیت ریست شد."
    )


async def cmd_addvip_all(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)
    if not is_admin_id(chat_id):
        return

    if len(context.args) < 1:
        await update.message.reply_text(
            "❌ فرمت اشتباه است. مثال برای اضافه کردن ۵ روز:\n`/addvipall 5`"
        )
        return

    try:
        days = int(context.args[0])
        if days < 1:
            await update.message.reply_text("❌ تعداد روز باید بیشتر از صفر باشد.")
            return
    except ValueError:
        await update.message.reply_text("❌ لطفاً یک عدد صحیح وارد کنید.")
        return

    updated_users = await add_vip_time_to_all(days)
    await update.message.reply_text(
        f"✅ با موفقیت $ {days} $ روز به اشتراک $ {updated_users} $ کاربر ویژه (پرو) اضافه شد."
    )


async def cmd_clean_yt_cache(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)
    if not is_admin_id(chat_id):
        return

    mode = (context.args[0] if context.args else "unknown").lower()

    if mode == "all":
        total = await purge_all_youtube_cache()
        await drop_legacy_user_youtube_archive_table()
        await update.message.reply_text(
            f"✅ کل کش یوتیوب پاک شد.\n"
            f"• حذف شده از `youtube_cache`: **{total}**\n"
            f"• جدول قدیمی `user_youtube_archive` هم حذف شد.\n\n"
            f"از این به بعد فقط ویدیوهای جدید با نام کانال واقعی ذخیره می‌شوند."
        )
        return

    await drop_legacy_user_youtube_archive_table()
    removed = await purge_incomplete_youtube_cache()
    left = await count_incomplete_cache_rows() if removed > 0 else 0
    await update.message.reply_text(
        f"✅ پاکسازی ردیف‌های ناشناس / ناقص:\n"
        f"• حذف شده: **{removed}**\n"
        f"• باقی‌مانده ناقص: **{left}**\n\n"
        f"برای پاک کردن **همه** کش: `/cleanytcache all`"
    )


_yt_fix_task: asyncio.Task | None = None
_yt_fix_lock = asyncio.Lock()


async def _run_fix_yt_cache_job(bot, admin_chat_id: str, limit: int) -> None:
    try:
        result = await backfill_youtube_cache_metadata(
            batch_size=40,
            max_total=limit,
            delay_sec=0.35,
        )
        still = await count_cache_needing_metadata()
        await bot.send_message(
            chat_id=admin_chat_id,
            text=(
                f"✅ پایان بروزرسانی کش یوتیوب:\n"
                f"• موفق: {result['fixed']}\n"
                f"• ناموفق: {result['failed']}\n"
                f"• پردازش‌شده: {result['processed']}\n"
                f"• باقی‌مانده در صف: {still}\n\n"
                f"اگر هنوز موردی مانده، دوباره `/fixytcache {limit}` بزنید."
            ),
        )
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.exception("Background fix_yt_cache job failed")
        try:
            await bot.send_message(chat_id=admin_chat_id, text=f"❌ خطا: {e}")
        except Exception:
            pass


def is_yt_fix_running() -> bool:
    return _yt_fix_task is not None and not _yt_fix_task.done()


async def start_fix_yt_cache_job(bot, admin_chat_id: str, limit: int = 500) -> tuple[bool, str, int]:
    """Start the background YouTube cache metadata backfill job safely under lock."""
    global _yt_fix_task
    async with _yt_fix_lock:
        if is_yt_fix_running():
            return False, "⚠️ یک عملیات بروزرسانی کش یوتیوب در حال اجراست.", 0

        pending = await count_cache_needing_metadata()
        _yt_fix_task = track_task(
            _run_fix_yt_cache_job(bot, admin_chat_id, limit),
            name="admin_fix_yt_cache",
        )
        return True, "", pending


async def cmd_fix_yt_cache(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)
    if not is_admin_id(chat_id):
        return

    limit = 500
    if context.args:
        try:
            limit = int(context.args[0])
            if limit < 1:
                await update.message.reply_text("❌ مقدار limit باید حداقل 1 باشد.")
                return
        except ValueError:
            await update.message.reply_text("❌ limit باید عدد باشد. مثال: `/fixytcache 1000`")
            return

    ok, err, pending = await start_fix_yt_cache_job(context.bot, chat_id, limit)
    if not ok:
        await update.message.reply_text(err)
        return

    await update.message.reply_text(
        f"⏳ بروزرسانی نام کانال و عنوان ویدیوها در پس‌زمینه آغاز شد...\n"
        f"در صف: **{pending}** — حداکثر **{limit}** مورد در این اجرا."
    )


async def cmd_addcloud(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)
    if not is_admin_id(chat_id):
        return

    if len(context.args) < 2:
        await update.message.reply_text(
            "❌ فرمت اشتباه است. مثال:\n`/addcloud 123456789 5000`"
        )
        return

    target_user = context.args[0]
    try:
        size_mb = int(context.args[1])
        if size_mb < 1:
            await update.message.reply_text("❌ حجم باید بیشتر از صفر باشد.")
            return
    except ValueError:
        await update.message.reply_text(
            "❌ لطفاً یک عدد صحیح برای حجم (مگابایت) وارد کنید."
        )
        return

    updated = await add_cloud_storage(target_user, size_mb)
    if not updated:
        await update.message.reply_text(f"❌ کاربر {target_user} یافت نشد.")
        return

    new_total = updated.get("total_mb") or 0
    old_used = updated.get("used_mb") or 0
    old_total = new_total - size_mb
    old_available = old_total - old_used
    new_available = new_total - old_used

    await update.message.reply_text(
        f"✅ {size_mb} مگابایت به کاربر {target_user} اضافه شد.\n\n"
        f"☁️ حجم کل: {old_total} → {new_total} MB\n"
        f"📦 مصرف شده: {old_used} MB\n"
        f"💾 فضای آزاد: {old_available} → {new_available} MB"
    )


async def cmd_give_5gb_vips(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)
    if not is_admin_id(chat_id):
        return

    await update.message.reply_text(
        "⏳ در حال بررسی و اعمال حجم ابری برای کاربران VIP..."
    )

    try:
        await give_5gb_to_existing_vips()
        await update.message.reply_text(
            "✅ ۵۰۰۰ مگابایت فضای ابری با موفقیت به کاربران VIP قدیمی که حجم نداشتند اضافه شد."
        )
    except Exception as e:
        await update.message.reply_text(f"❌ خطایی رخ داد:\n`{str(e)}`")


async def cmd_channel_blacklist(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)
    if not is_admin_id(chat_id):
        return

    args = context.args or []
    if not args:
        await update.message.reply_text(
            "📋 **بلک‌لیست کانال یوتیوب**\n\n"
            "`/channelblacklist نامکانال` — افزودن\n"
            "`/channelblacklist remove نامکانال` — حذف\n"
            "`/channelblacklist list` — لیست"
        )
        return

    action = args[0].lower()
    if action == "list":
        rows = await list_channel_blacklist(limit=81)
        if not rows:
            await update.message.reply_text("📭 بلک‌لیست کانال خالی است.")
            return
        lines = ["🚫 **کانال‌های بلک‌لیست:**\n"]
        for r in rows[:80]:
            lines.append(f"• `{r['display_name']}` (`{r['channel_key']}`)")
        if len(rows) > 80:
            lines.append("\n... و موارد بیشتر")
        await update.message.reply_text("\n".join(lines))
        return

    if action in ("remove", "del", "delete"):
        if len(args) < 2:
            await update.message.reply_text("❌ نام کانال را بنویسید.")
            return
        ok = await remove_channel_blacklist(" ".join(args[1:]))
        await update.message.reply_text(
            "✅ از بلک‌لیست حذف شد." if ok else "❌ در بلک‌لیست نبود."
        )
        return

    channel = " ".join(args)
    if await add_channel_blacklist(channel):
        await update.message.reply_text(f"✅ کانال `{channel}` به بلک‌لیست اضافه شد.")
    else:
        await update.message.reply_text("❌ نام کانال نامعتبر است.")


async def cmd_blockword(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)
    if not is_admin_id(chat_id):
        return

    args = context.args or []
    if not args:
        await update.message.reply_text(
            "📋 **کلمات ممنوع جستجو**\n\n"
            "`/blockword کلمه` — افزودن\n"
            "`/blockword remove کلمه` — حذف\n"
            "`/blockword list` — لیست"
        )
        return

    action = args[0].lower()
    if action == "list":
        rows = await list_blocked_words(limit=81)
        if not rows:
            await update.message.reply_text("📭 لیست خالی است.")
            return
        words = [f"• `{r['word']}`" for r in rows[:80]]
        extra = "\n\n... و موارد بیشتر" if len(rows) > 80 else ""
        await update.message.reply_text(
            "🚫 **کلمات ممنوع:**\n" + "\n".join(words) + extra
        )
        return

    if action in ("remove", "del", "delete"):
        if len(args) < 2:
            await update.message.reply_text("❌ کلمه را بنویسید.")
            return
        ok = await remove_blocked_word(" ".join(args[1:]))
        await update.message.reply_text(
            "✅ حذف شد." if ok else "❌ در لیست نبود."
        )
        return

    word = " ".join(args)
    if await add_blocked_word(word):
        await update.message.reply_text(f"✅ کلمه به لیست ممنوع اضافه شد.")
    else:
        await update.message.reply_text("❌ کلمه نامعتبر است (حداقل ۲ حرف).")


async def cmd_monitor_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)
    if not is_admin_id(chat_id):
        return

    from services.hourly_monitoring import send_hourly_monitoring_report

    await update.message.reply_text("⏳ در حال تهیه و ارسال گزارش...")
    try:
        await send_hourly_monitoring_report(context, also_send_to=chat_id)
        await update.message.reply_text("✅ گزارش (فایل) به کانال مانیتورینگ ارسال شد.")
    except Exception:
        logger.exception("Failed to build/send monitoring report")
        await update.message.reply_text("❌ خطا در تهیه گزارش مانیتورینگ.")
