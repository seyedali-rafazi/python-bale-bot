# core/task_utils.py
"""Shared helpers for tracked background asyncio tasks and non-blocking file cleanup."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import logging
import os
import shutil
import tempfile
import time
from typing import AsyncIterator, Coroutine, Optional, Set

logger = logging.getLogger(__name__)

_tracked_tasks: Set[asyncio.Task] = set()
_task_meta: dict[asyncio.Task, tuple[int, float]] = {}
_task_by_seq: dict[int, asyncio.Task] = {}
_task_seq_counter = 0
MAX_CONCURRENT_LARGE_UPLOADS = max(
    2, int(os.getenv("MAX_CONCURRENT_LARGE_UPLOADS", "4"))
)
_large_upload_semaphore = asyncio.Semaphore(MAX_CONCURRENT_LARGE_UPLOADS)

# Graceful shutdown & admin Drain Mode state
GRACEFUL_SHUTDOWN_DRAIN_SEC = max(
    0.0, float(os.getenv("GRACEFUL_SHUTDOWN_DRAIN_SEC", "120"))
)
_draining: bool = False
_drain_started_at: float = 0.0
_drain_watcher_task: Optional[asyncio.Task] = None
_drain_notified_chats: dict[str, float] = {}
_DRAIN_USER_NOTICE_COOLDOWN_SEC = 20.0


@asynccontextmanager
async def bounded_large_upload():
    """Limit concurrent in-memory InputFile buffers for large media uploads."""
    async with _large_upload_semaphore:
        yield


def _on_task_done(task: asyncio.Task) -> None:
    _tracked_tasks.discard(task)
    meta = _task_meta.pop(task, None)
    if meta is not None:
        _task_by_seq.pop(meta[0], None)
    if task.cancelled():
        return
    try:
        exc = task.exception()
    except asyncio.CancelledError:
        return
    if exc is not None:
        logger.error(
            "Unhandled exception in tracked background task %s: %s",
            task.get_name(),
            exc,
            exc_info=exc,
        )


def track_task(coro: Coroutine, *, name: Optional[str] = None) -> asyncio.Task:
    """
    Create an asyncio.Task and retain a strong reference until completion.
    Prevents tasks from being garbage-collected mid-flight and allows clean shutdown.
    """
    global _task_seq_counter
    task = asyncio.create_task(coro, name=name) if name else asyncio.create_task(coro)
    _task_seq_counter += 1
    seq = _task_seq_counter
    _tracked_tasks.add(task)
    _task_meta[task] = (seq, time.monotonic())
    _task_by_seq[seq] = task
    task.add_done_callback(_on_task_done)
    return task


def _classify_task_category(name: str) -> str:
    n = (name or "").lower()
    if n.startswith("admin_broadcast"):
        return "broadcast"
    if "yt" in n or "youtube" in n:
        return "youtube"
    if "insta" in n or n.startswith("ig_"):
        return "instagram"
    if "tiktok" in n or n.startswith("tt_"):
        return "tiktok"
    if "twitter" in n or n.startswith("x_"):
        return "twitter"
    if "reddit" in n or n.startswith("rd_"):
        return "reddit"
    if "soundcloud" in n or n.startswith("sc_"):
        return "soundcloud"
    if "spotify" in n or n.startswith("sp_"):
        return "spotify"
    if "github" in n or n.startswith("gh_"):
        return "github"
    if "kaggle" in n:
        return "kaggle"
    if "music" in n:
        return "music"
    if "smart_web" in n or "web" in n:
        return "web"
    return "other"


def get_active_tasks_snapshot(limit: int = 15) -> dict:
    """Return a lightweight snapshot of live background tasks and upload slots."""
    now = time.monotonic()
    items = []
    by_category: dict[str, int] = {}

    for task in list(_tracked_tasks):
        if task.done():
            continue
        seq, started_at = _task_meta.get(task, (0, now))
        name = task.get_name() or "unnamed"
        elapsed = max(0.0, now - started_at)
        cat = _classify_task_category(name)
        by_category[cat] = by_category.get(cat, 0) + 1
        items.append({"id": seq, "name": name, "category": cat, "elapsed_sec": elapsed})

    items.sort(key=lambda x: x["elapsed_sec"], reverse=True)
    sem_val = getattr(_large_upload_semaphore, "_value", MAX_CONCURRENT_LARGE_UPLOADS)
    available = max(0, min(MAX_CONCURRENT_LARGE_UPLOADS, int(sem_val)))
    in_use = max(0, MAX_CONCURRENT_LARGE_UPLOADS - available)

    return {
        "total": len(items),
        "upload_slots_max": MAX_CONCURRENT_LARGE_UPLOADS,
        "upload_slots_available": available,
        "upload_slots_in_use": in_use,
        "by_category": by_category,
        "tasks": items[: max(1, limit)],
    }


def cancel_tracked_task_by_id(task_seq: int) -> bool:
    """Cancel a single live tracked task by its snapshot sequence id."""
    task = _task_by_seq.get(int(task_seq))
    if task is None or task.done():
        return False
    task.cancel()
    return True


def is_draining() -> bool:
    """Return True when admin Drain Mode (maintenance/pre-restart) is active."""
    return _draining


def should_send_drain_notice(user_id: str | int) -> bool:
    """Rate-limit maintenance notices per user while Drain Mode is active."""
    now = time.monotonic()
    uid = str(user_id)
    last = _drain_notified_chats.get(uid, 0.0)
    if now - last < _DRAIN_USER_NOTICE_COOLDOWN_SEC:
        return False
    _drain_notified_chats[uid] = now
    if len(_drain_notified_chats) > 5000:
        cutoff = now - _DRAIN_USER_NOTICE_COOLDOWN_SEC
        stale = [k for k, ts in _drain_notified_chats.items() if ts < cutoff]
        for k in stale:
            _drain_notified_chats.pop(k, None)
    return True


def get_in_flight_work_count() -> int:
    """Count all live tracked background tasks plus active upload slots."""
    snap = get_active_tasks_snapshot(limit=1)
    pending = snap["total"]
    uploads = snap["upload_slots_in_use"]
    return max(pending, uploads)


def get_drain_status() -> dict:
    """Return current Drain Mode status and live task count."""
    elapsed = max(0.0, time.monotonic() - _drain_started_at) if _draining and _drain_started_at else 0.0
    snap = get_active_tasks_snapshot(limit=10)
    return {
        "draining": _draining,
        "elapsed_sec": int(elapsed),
        "active_tasks": snap["total"],
        "upload_slots_in_use": snap["upload_slots_in_use"],
        "in_flight": max(snap["total"], snap["upload_slots_in_use"]),
        "tasks": snap["tasks"],
    }


async def _watch_drain_completion(bot, notify_chat_id: str | int) -> None:
    """Wait until all in-flight tasks finish, then notify admin it's safe to restart."""
    global _drain_watcher_task
    try:
        while _draining:
            if get_in_flight_work_count() == 0:
                if bot is not None and notify_chat_id:
                    try:
                        await bot.send_message(
                            chat_id=notify_chat_id,
                            text=(
                                "✅ تمام پروسه‌ها و آپلودهای در حال اجرا با موفقیت تمام شدند! (کارهای زنده: 0)\n"
                                "اکنون می‌توانید با خیال راحت ربات را ری‌استارت کنید.\n"
                                "(برای بازگشت به حالت عادی بدون ری‌استارت: /drain off)"
                            ),
                        )
                    except Exception as exc:
                        logger.warning("Failed to send drain-complete notice to admin: %s", exc)
                return
            await asyncio.sleep(2.0)
    except asyncio.CancelledError:
        return
    finally:
        if _drain_watcher_task is asyncio.current_task():
            _drain_watcher_task = None


def enable_drain_mode(bot=None, notify_chat_id: str | int | None = None) -> dict:
    """Enable Drain Mode: block new user requests, let active tasks finish, notify admin when 0."""
    global _draining, _drain_started_at, _drain_watcher_task
    _draining = True
    if not _drain_started_at:
        _drain_started_at = time.monotonic()
    _drain_notified_chats.clear()

    if _drain_watcher_task is not None and not _drain_watcher_task.done():
        _drain_watcher_task.cancel()

    status = get_drain_status()
    if bot is not None and notify_chat_id and status["in_flight"] > 0:
        try:
            loop = asyncio.get_running_loop()
            _drain_watcher_task = loop.create_task(
                _watch_drain_completion(bot, notify_chat_id),
                name="drain_mode_watcher",
            )
        except RuntimeError:
            _drain_watcher_task = None
    return status


def disable_drain_mode() -> dict:
    """Disable Drain Mode and resume accepting user requests."""
    global _draining, _drain_started_at, _drain_watcher_task
    _draining = False
    _drain_started_at = 0.0
    _drain_notified_chats.clear()
    if _drain_watcher_task is not None and not _drain_watcher_task.done():
        _drain_watcher_task.cancel()
    _drain_watcher_task = None
    return get_drain_status()


async def cancel_tracked_tasks(
    timeout: float = 10.0,
    drain_timeout: float | None = None,
) -> None:
    """
    Gracefully wait for active tracked background tasks to finish (up to drain_timeout),
    then cancel any remaining tasks during shutdown.
    """
    if _drain_watcher_task is not None and not _drain_watcher_task.done():
        _drain_watcher_task.cancel()

    pending = [t for t in list(_tracked_tasks) if not t.done()]
    if not pending:
        return

    wait_sec = GRACEFUL_SHUTDOWN_DRAIN_SEC if drain_timeout is None else max(0.0, drain_timeout)
    if wait_sec > 0:
        logger.info(
            "⏳ Graceful shutdown: waiting up to %.0fs for %d active task(s) to finish...",
            wait_sec,
            len(pending),
        )
        _done, still_pending = await asyncio.wait(pending, timeout=wait_sec)
        pending = [t for t in still_pending if not t.done()]
        if not pending:
            logger.info("✅ All active background tasks finished cleanly before shutdown.")
            return

    logger.info("Cancelling %d remaining tracked background task(s) on shutdown...", len(pending))
    for task in pending:
        task.cancel()

    try:
        await asyncio.wait_for(
            asyncio.gather(*pending, return_exceptions=True),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        logger.warning(
            "Timed out waiting for %d background task(s) to cancel",
            sum(1 for t in pending if not t.done()),
        )


def _remove_sync(path: str) -> None:
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass


async def remove_file_async(path: Optional[str]) -> None:
    """Remove a single file off the asyncio event loop."""
    if not path:
        return
    await asyncio.to_thread(_remove_sync, path)


async def remove_files_async(paths) -> None:
    """Remove multiple files off the asyncio event loop."""
    if not paths:
        return
    if isinstance(paths, (str, os.PathLike)):
        paths = [paths]
    path_list = [str(p) for p in paths if p]
    if not path_list:
        return

    def _remove_many():
        for p in path_list:
            _remove_sync(p)

    await asyncio.to_thread(_remove_many)


@asynccontextmanager
async def async_temp_dir(prefix: str = "bot_tmp_") -> AsyncIterator[str]:
    """Create and clean up a TemporaryDirectory off the asyncio event loop."""
    tmp_dir = await asyncio.to_thread(tempfile.mkdtemp, prefix=prefix)
    try:
        yield tmp_dir
    finally:
        await asyncio.to_thread(shutil.rmtree, tmp_dir, True)


async def load_input_file(file_path: str, filename: Optional[str] = None):
    """Read a local file off the event loop and wrap it in telegram.InputFile."""
    from telegram import InputFile

    resolved_name = filename or os.path.basename(file_path)

    def _read_bytes() -> bytes:
        with open(file_path, "rb") as fh:
            return fh.read()

    data = await asyncio.to_thread(_read_bytes)
    return InputFile(data, filename=resolved_name)


async def get_file_size_async(path: str) -> int:
    """Return file size in bytes off the event loop (0 if missing)."""
    def _stat() -> int:
        try:
            return os.path.getsize(path)
        except OSError:
            return 0

    return await asyncio.to_thread(_stat)


class FileTooLargeError(ValueError):
    """Raised when a streamed download exceeds max_bytes."""


async def stream_aiohttp_to_file(
    resp,
    dest_path: str,
    *,
    chunk_size: int = 512 * 1024,
    max_bytes: Optional[int] = None,
) -> int:
    """Stream an aiohttp response body to disk with buffered writes off the event loop."""
    parent_dir = os.path.dirname(dest_path)
    if parent_dir:
        await asyncio.to_thread(os.makedirs, parent_dir, exist_ok=True)

    write_threshold = max(chunk_size, 512 * 1024)
    f = await asyncio.to_thread(open, dest_path, "wb")
    downloaded = 0
    buf = bytearray()
    failed = False

    def _close_and_cleanup(fh, path: str, remove_file: bool) -> None:
        if fh is not None:
            try:
                fh.close()
            except OSError:
                pass
        if remove_file:
            _remove_sync(path)

    try:
        async for chunk in resp.content.iter_chunked(chunk_size):
            if not chunk:
                continue
            downloaded += len(chunk)
            if max_bytes is not None and downloaded > max_bytes:
                raise FileTooLargeError(f"Stream exceeded limit ({max_bytes} bytes)")
            buf.extend(chunk)
            if len(buf) >= write_threshold:
                payload = bytes(buf)
                buf.clear()
                await asyncio.to_thread(f.write, payload)
        if buf:
            payload = bytes(buf)
            buf.clear()
            await asyncio.to_thread(f.write, payload)
        return downloaded
    except BaseException:
        failed = True
        raise
    finally:
        fh_to_close = f
        f = None
        await asyncio.shield(
            asyncio.to_thread(_close_and_cleanup, fh_to_close, dest_path, failed)
        )
