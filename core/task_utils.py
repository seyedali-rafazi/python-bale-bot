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


async def cancel_tracked_tasks(timeout: float = 10.0) -> None:
    """Cancel and await all active tracked background tasks during shutdown."""
    pending = [t for t in list(_tracked_tasks) if not t.done()]
    if not pending:
        return

    logger.info("Cancelling %d tracked background task(s) on shutdown...", len(pending))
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
