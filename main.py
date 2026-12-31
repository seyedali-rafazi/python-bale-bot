import asyncio
import logging
import os
import time
from datetime import datetime, timezone

from dotenv import load_dotenv

from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    ContextTypes,
    TypeHandler,
    ApplicationHandlerStop,
)

from core.database import init_db, close_db
from core.admin import stop_broadcast
from core.task_utils import cancel_tracked_tasks

from services.http_client import (
    init_http_session,
    close_http_session,
)

from services.pinterest_queue import (
    start_pinterest_workers,
    stop_pinterest_workers,
)
from services.playwright_browser_manager import get_browser_manager
from services.chromium_maintenance import chromium_maintenance_loop
from services.hourly_monitoring import (
    send_hourly_monitoring_report,
    seconds_until_next_hour_tehran,
)

from services.ai import (
    init_ai_client,
    close_ai_client,
)
from services.redis_client import (
    init_redis,
    close_redis,
)
from services.rate_limiter import check_anti_flood

load_dotenv()

BALE_TOKEN = os.getenv("BALE_TOKEN")

BALE_URL = os.getenv("BALE_URL")

BALE_LISTENING_PORT = os.getenv("BALE_LISTENING_PORT")

_LOG_LEVEL_NAME = os.getenv("LOG_LEVEL", "ERROR").upper()
_LOG_LEVEL = getattr(logging, _LOG_LEVEL_NAME, logging.ERROR)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=_LOG_LEVEL,
)

for _noisy_logger in (
    "httpx",
    "httpcore",
    "apscheduler",
    "urllib3",
    "aiohttp",
    "telethon",
    "telegram",
    "telegram.ext",
    "asyncio",
):
    logging.getLogger(_noisy_logger).setLevel(logging.ERROR)

logger = logging.getLogger(__name__)

_chromium_maintenance_task: asyncio.Task | None = None


# =========================================================
# ANTI-SPAM FILTER (نسخه پیشرفته ۳ لایه با محافظت فلود)
# =========================================================

BOT_START_TIME_UTC = datetime.now(timezone.utc)
PROCESS_START_TIME = time.time()

async def ignore_old_updates(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    فیلتر پیشرفته برای جلوگیری از اجرای پیام‌ها و کلیک‌های قدیمی بله و محافظت در برابر اسپم
    """
    uptime = time.time() - PROCESS_START_TIME

    # لایه ۱: گارد استارت‌آپ (Blackhole)
    # در ۱۵ ثانیه اول راه‌اندازی ربات، برای تخلیه صف سرور بله، تمام آپدیت‌ها مستقیماً دور ریخته می‌شوند
    if uptime < 15:
        raise ApplicationHandlerStop()

    # لایه ۲: بررسی دقیق تاریخ برای تمام انواع پیام‌ها
    # این بار کلیک روی دکمه‌ها و پیام‌های کانال را هم بررسی می‌کنیم
    msg_date = None
    if update.message:
        msg_date = update.message.date
    elif update.edited_message:
        msg_date = update.edited_message.date
    elif update.callback_query and update.callback_query.message:
        msg_date = update.callback_query.message.date
    elif update.channel_post:
        msg_date = update.channel_post.date
    elif update.edited_channel_post:
        msg_date = update.edited_channel_post.date

    # اگر تاریخ پیام متعلق به قبل از لحظه استارت ربات باشد، پردازش متوقف می‌شود
    if msg_date and msg_date < BOT_START_TIME_UTC:
        raise ApplicationHandlerStop()

    # لایه ۳: ضداسپم و محافظت آنتی‌فلود ردیس (حداکثر ۱۰ درخواست در ۳ ثانیه)
    user = update.effective_user
    if user and not user.is_bot:
        if not await check_anti_flood(user.id, max_messages=10, window_sec=3):
            logger.warning("🚫 Anti-flood triggered for user %s, dropping update.", user.id)
            raise ApplicationHandlerStop()


# =========================================================
# CLEANUP
# =========================================================

DOWNLOAD_CLEANUP_DIRS = [
    "downloads",
    "ig_downloads",
    "tg_downloads",
    "kaggle_temp",
    "x_downloads",
    "reddit_downloads",
    "sc_downloads",
]


def _cleanup_old_downloads_sync(
    target_dirs: list[str],
    max_age_sec: int = 7200,
) -> tuple[int, int, int]:
    now = time.time()
    total_scanned = 0
    total_deleted = 0
    total_errors = 0

    for directory in target_dirs:
        if not os.path.exists(directory):
            continue

        try:
            base_real = os.path.realpath(directory)
        except Exception as e:
            logger.warning("Could not resolve base path %s: %s", directory, e)
            continue

        is_kaggle_temp = os.path.basename(base_real) == "kaggle_temp"
        dir_mtimes: dict[str, float] = {}
        if is_kaggle_temp:
            for r, _dirs, _files in os.walk(directory):
                if os.path.realpath(r) != base_real:
                    try:
                        dir_mtimes[r] = os.stat(r, follow_symlinks=False).st_mtime
                    except OSError:
                        pass

        for root, dirs, files in os.walk(directory, topdown=False):
            orig_root_mtime = dir_mtimes.get(root, now)

            for f in files:
                file_path = os.path.join(root, f)
                total_scanned += 1

                try:
                    # Guard against symlink path traversal outside allowed root
                    file_real = os.path.realpath(file_path)
                    if not (file_real == base_real or file_real.startswith(base_real + os.sep)):
                        logger.warning("Skipping file outside allowed directory root: %s", file_path)
                        continue

                    # Protect newly created or active downloads
                    st = os.stat(file_path, follow_symlinks=False)
                    if st.st_mtime < now - max_age_sec:
                        os.remove(file_path)
                        total_deleted += 1
                except FileNotFoundError:
                    # Concurrently removed by another process or handler
                    pass
                except PermissionError:
                    total_errors += 1
                    logger.debug("Permission error when removing expired file: %s", file_path)
                except Exception as e:
                    total_errors += 1
                    logger.debug("Failed to remove file %s: %s", file_path, e)

            if is_kaggle_temp:
                root_real = os.path.realpath(root)
                if root_real != base_real:
                    try:
                        if not os.listdir(root) and orig_root_mtime < now - max_age_sec:
                            os.rmdir(root)
                    except OSError:
                        pass

    return total_scanned, total_deleted, total_errors


async def cleanup_old_downloads(
    context: ContextTypes.DEFAULT_TYPE = None,
    directories: list[str] | None = None,
):
    target_dirs = directories or DOWNLOAD_CLEANUP_DIRS
    total_scanned, total_deleted, total_errors = await asyncio.to_thread(
        _cleanup_old_downloads_sync, target_dirs, 7200
    )

    logger.info(
        "🧹 Download cleanup finished: scanned=%d, deleted=%d, errors=%d",
        total_scanned,
        total_deleted,
        total_errors,
    )


# =========================================================
# STARTUP
# =========================================================

async def on_startup(app):
    global _chromium_maintenance_task, BOT_START_TIME_UTC, PROCESS_START_TIME

    BOT_START_TIME_UTC = datetime.now(timezone.utc)
    PROCESS_START_TIME = time.time()

    await init_redis()

    await init_http_session()

    await init_db()

    await start_pinterest_workers()

    _chromium_maintenance_task = asyncio.create_task(chromium_maintenance_loop())

    await init_ai_client()

    from core.database.youtube import purge_incomplete_youtube_cache

    removed = await purge_incomplete_youtube_cache()
    if removed > 0:
        logger.info("YT cache: removed %s incomplete/ناشناس rows", removed)

    logger.info("✅ HTTP Session initialized")
    logger.info("✅ Database initialized")
    logger.info("✅ Pinterest workers initialized")
    logger.info("✅ Chromium periodic maintenance started")
    logger.info("✅ AI Client initialized")


async def on_shutdown(app):
    global _chromium_maintenance_task

    # 1. Stop background maintenance loop
    if _chromium_maintenance_task is not None and not _chromium_maintenance_task.done():
        _chromium_maintenance_task.cancel()
        try:
            await _chromium_maintenance_task
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("Error cancelling chromium maintenance task on shutdown")

    # 2. Stop running broadcast tasks
    try:
        await stop_broadcast()
    except Exception:
        logger.exception("Error stopping broadcast task on shutdown")

    # 3. Stop queue worker tasks & tracked background tasks
    try:
        from handlers.states.state_github import stop_github_workers
        from handlers.states.state_kaggle import stop_kaggle_workers

        await asyncio.gather(
            stop_pinterest_workers(),
            stop_github_workers(),
            stop_kaggle_workers(),
            return_exceptions=True,
        )
        await cancel_tracked_tasks(timeout=10.0)
        logger.info("✅ Queue workers and background tasks stopped on shutdown")
    except Exception:
        logger.exception("Error stopping queue workers/tasks on shutdown")

    # 4. Clean up Playwright browser instances
    try:
        await get_browser_manager().cleanup()
        logger.info("✅ Playwright browser cleaned up on shutdown")
    except Exception:
        logger.exception("Playwright cleanup on shutdown failed")

    # 5. Close HTTP client sessions
    try:
        from services.software_service import close_software_httpx_client
        from services.book import close_book_clients

        await asyncio.gather(
            close_http_session(),
            close_software_httpx_client(),
            close_book_clients(),
            return_exceptions=True,
        )
        logger.info("✅ HTTP session closed on shutdown")
    except Exception:
        logger.exception("HTTP session cleanup on shutdown failed")

    # 6. Disconnect AI client
    try:
        await close_ai_client()
        logger.info("✅ AI client disconnected on shutdown")
    except Exception:
        logger.exception("AI client cleanup on shutdown failed")

    # 6.5 Flush buffered YouTube views and monitoring events before closing PostgreSQL/Redis
    try:
        from core.database import flush_pending_yt_views, flush_pending_monitoring_events

        flushed, mon_flushed = await asyncio.gather(
            flush_pending_yt_views(),
            flush_pending_monitoring_events(),
        )
        if flushed:
            logger.info("✅ Flushed %d pending YouTube view updates", flushed)
        if mon_flushed:
            logger.info("✅ Flushed %d pending monitoring events", mon_flushed)
    except Exception:
        logger.exception("Failed flushing pending buffers on shutdown")

    # 7. Close PostgreSQL pool (after in-flight tasks and clients are done)
    try:
        await close_db()
    except Exception:
        logger.exception("PostgreSQL close_db on shutdown failed")

    # 8. Flush fire-and-forget Redis state tasks & close Redis client
    try:
        from core.state_manager import flush_pending_state_tasks

        await flush_pending_state_tasks(timeout=3.0)
        await close_redis()
    except Exception:
        logger.exception("Redis cleanup on shutdown failed")


# =========================================================
# MAIN
# =========================================================

async def _flush_yt_views_job(context: ContextTypes.DEFAULT_TYPE = None):
    try:
        from core.database import flush_pending_yt_views, flush_pending_monitoring_events

        await asyncio.gather(
            flush_pending_yt_views(),
            flush_pending_monitoring_events(),
        )
    except Exception:
        logger.exception("Periodic view/monitoring flush failed")


async def global_error_handler(
    update: object, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Log only errors encountered by users with user/chat context."""
    err = context.error
    if err is None:
        return

    if isinstance(update, Update):
        user = update.effective_user
        chat = update.effective_chat
        user_id = user.id if user else None
        chat_id = chat.id if chat else None
        action = None
        if update.callback_query:
            action = f"callback:{update.callback_query.data}"
        elif update.message:
            action = (update.message.text or update.message.caption or "<media>")[:120]
        logger.error(
            "User error | user_id=%s | chat_id=%s | action=%r | error=%s",
            user_id,
            chat_id,
            action,
            err,
            exc_info=err,
        )


def main():
    if not BALE_TOKEN:
        raise RuntimeError(
            "BALE_TOKEN is not set in the environment. Please set it in your .env file."
        )

    application = (
        ApplicationBuilder()
        .token(BALE_TOKEN)
        .base_url("https://tapi.bale.ai/bot")
        .base_file_url("https://tapi.bale.ai/file/bot")
        .connection_pool_size(int(os.getenv("BALE_HTTP_POOL_SIZE", "64")))
        .get_updates_connection_pool_size(8)
        .pool_timeout(30.0)
        .concurrent_updates(int(os.getenv("BALE_CONCURRENT_UPDATES", "64")))
        .post_init(on_startup)
        .post_shutdown(on_shutdown)
        .build()
    )

    if application.job_queue:
        application.job_queue.run_repeating(
            cleanup_old_downloads,
            interval=7200,
            first=30,
        )
        application.job_queue.run_repeating(
            send_hourly_monitoring_report,
            interval=3600,
            first=seconds_until_next_hour_tehran(),
            name="hourly_monitoring_report",
        )
        application.job_queue.run_repeating(
            _flush_yt_views_job,
            interval=300,
            first=300,
            name="flush_yt_views",
        )
        logger.info("✅ Hourly monitoring report scheduled")

    # +++ اعمال فیلتر زمانی قبل از سایر هندلرها در گروه ۱- +++
    application.add_handler(TypeHandler(Update, ignore_old_updates), group=-1)

    from handlers import register_all_handlers
    register_all_handlers(application)
    application.add_error_handler(global_error_handler)

    logger.info("✅ Bot Started")

    allowed_updates = [
        "message",
        "edited_message",
        "callback_query",
        "pre_checkout_query",
        "shipping_query",
    ]

    if BALE_URL and BALE_TOKEN:
        PORT = int(
            os.getenv(
                "PORT",
                BALE_LISTENING_PORT or "8443",
            )
        )

        WEBHOOK_URL = f"{BALE_URL}/{BALE_TOKEN}"

        try:
            logger.info("🌐 Attempting to start in WEBHOOK mode...")
            logger.info("   Webhook URL: %s/<TOKEN>", BALE_URL)
            logger.info(f"   Listening on port: {PORT}")

            application.run_webhook(
                listen="0.0.0.0",
                port=PORT,
                url_path=BALE_TOKEN,
                webhook_url=WEBHOOK_URL,
                drop_pending_updates=True,
                allowed_updates=allowed_updates,
            )
        except Exception as e:
            logger.error(f"❌ Webhook mode failed: {e}")
            logger.info("🔄 Falling back to POLLING mode...")

            application.run_polling(
                drop_pending_updates=True,
                allowed_updates=allowed_updates,
            )
    else:
        logger.warning("⚠️  BALE_URL or BALE_TOKEN not set — running in POLLING mode")

        application.run_polling(
            drop_pending_updates=True,
            allowed_updates=allowed_updates,
        )


if __name__ == "__main__":
    main()