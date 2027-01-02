# core/disk_guard.py
"""Disk space guard and active-process-safe temporary download cleanup."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import threading
import time
from contextlib import contextmanager
from typing import Iterable

from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger(__name__)

DOWNLOAD_CLEANUP_DIRS = [
    "downloads",
    "ig_downloads",
    "tg_downloads",
    "kaggle_temp",
    "x_downloads",
    "reddit_downloads",
    "sc_downloads",
    "sp_downloads",
]

# Default: run cleanup every 1 hour and expire inactive files older than 1 hour
DOWNLOAD_CLEANUP_INTERVAL_SEC = max(
    300, int(os.getenv("DOWNLOAD_CLEANUP_INTERVAL_SEC", "3600"))
)
DOWNLOAD_MAX_AGE_SEC = max(
    300, int(os.getenv("DOWNLOAD_MAX_AGE_SEC", "3600"))
)
# Emergency cleanup & hard floor thresholds (GB)
DISK_WARN_FREE_GB = max(1.0, float(os.getenv("DISK_WARN_FREE_GB", "5.0")))
DISK_MIN_FREE_GB = max(0.5, float(os.getenv("DISK_MIN_FREE_GB", "2.0")))
# Safety window so files actively written by yt-dlp/ffmpeg are never deleted
ACTIVE_FILE_MIN_AGE_SEC = max(
    60, int(os.getenv("ACTIVE_FILE_MIN_AGE_SEC", "300"))
)

_active_paths_lock = threading.Lock()
_active_paths: dict[str, int] = {}

_last_disk_alert_ts: float = 0.0
_DISK_ALERT_COOLDOWN_SEC = 900.0  # 15 minutes
_emergency_cleanup_lock = asyncio.Lock()
_last_emergency_cleanup_ts: float = 0.0
_EMERGENCY_CLEANUP_COOLDOWN_SEC = 60.0


def _norm_real(path: str) -> str | None:
    if not path:
        return None
    try:
        return os.path.realpath(path)
    except Exception:
        return None


def register_active_paths(paths: Iterable[str | None]) -> list[str]:
    """Mark file/directory paths as in-use by a running task so cleanup skips them."""
    registered: list[str] = []
    with _active_paths_lock:
        for p in paths:
            rp = _norm_real(p) if p else None
            if not rp:
                continue
            _active_paths[rp] = _active_paths.get(rp, 0) + 1
            registered.append(rp)
    return registered


def unregister_active_paths(paths: Iterable[str | None]) -> None:
    """Release previously registered active paths."""
    with _active_paths_lock:
        for p in paths:
            rp = _norm_real(p) if p else None
            if not rp:
                continue
            cur = _active_paths.get(rp, 0)
            if cur <= 1:
                _active_paths.pop(rp, None)
            else:
                _active_paths[rp] = cur - 1


@contextmanager
def protect_active_paths(paths: Iterable[str | None]):
    """Context manager protecting paths from cleanup while a task is using them."""
    reg = register_active_paths(paths)
    try:
        yield
    finally:
        unregister_active_paths(reg)


def _snapshot_active_paths() -> set[str]:
    with _active_paths_lock:
        return set(_active_paths.keys())


def _get_process_open_files() -> set[str]:
    """On Linux, inspect /proc/self/fd to avoid deleting any file currently open by this process."""
    open_files: set[str] = set()
    fd_dir = "/proc/self/fd"
    if not os.path.isdir(fd_dir):
        return open_files
    try:
        for entry in os.listdir(fd_dir):
            link_path = os.path.join(fd_dir, entry)
            try:
                target = os.readlink(link_path)
                if target and target.startswith("/"):
                    open_files.add(os.path.realpath(target))
            except OSError:
                continue
    except OSError:
        pass
    return open_files


def _is_path_protected(
    file_real: str,
    active_paths: set[str],
    open_fds: set[str],
) -> bool:
    if file_real in open_fds or file_real in active_paths:
        return True
    for active in active_paths:
        if file_real.startswith(active + os.sep):
            return True
    return False


def get_disk_usage_snapshot(path: str = ".") -> dict:
    """Return SSD usage stats in GB."""
    usage = shutil.disk_usage(path)
    total_gb = usage.total / (1024 ** 3)
    used_gb = usage.used / (1024 ** 3)
    free_gb = usage.free / (1024 ** 3)
    used_pct = (usage.used / usage.total * 100.0) if usage.total > 0 else 0.0
    return {
        "total_gb": round(total_gb, 2),
        "used_gb": round(used_gb, 2),
        "free_gb": round(free_gb, 2),
        "used_pct": round(used_pct, 1),
    }


def cleanup_downloads_sync(
    target_dirs: list[str] | None = None,
    max_age_sec: int = DOWNLOAD_MAX_AGE_SEC,
    *,
    protect_active: bool = True,
) -> tuple[int, int, int, int, int]:
    """
    Remove expired files in download directories while protecting active/in-use files.

    Returns: (scanned, deleted, errors, freed_bytes, skipped_active)
    """
    dirs_to_scan = target_dirs if target_dirs is not None else DOWNLOAD_CLEANUP_DIRS
    now = time.time()
    total_scanned = 0
    total_deleted = 0
    total_errors = 0
    total_freed_bytes = 0
    total_skipped_active = 0

    active_paths = _snapshot_active_paths() if protect_active else set()
    open_fds = _get_process_open_files() if protect_active else set()

    for directory in dirs_to_scan:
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

        for root, _dirs, files in os.walk(directory, topdown=False):
            orig_root_mtime = dir_mtimes.get(root, now)

            for f in files:
                file_path = os.path.join(root, f)
                total_scanned += 1

                try:
                    file_real = os.path.realpath(file_path)
                    if not (file_real == base_real or file_real.startswith(base_real + os.sep)):
                        logger.warning("Skipping file outside allowed directory root: %s", file_path)
                        continue

                    if protect_active and _is_path_protected(file_real, active_paths, open_fds):
                        total_skipped_active += 1
                        continue

                    st = os.stat(file_path, follow_symlinks=False)
                    if max_age_sec <= 0 or st.st_mtime < now - max_age_sec:
                        file_size = st.st_size
                        os.remove(file_path)
                        total_deleted += 1
                        total_freed_bytes += file_size
                except FileNotFoundError:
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
                    if protect_active and _is_path_protected(root_real, active_paths, open_fds):
                        continue
                    try:
                        if not os.listdir(root) and (
                            max_age_sec <= 0 or orig_root_mtime < now - max_age_sec
                        ):
                            os.rmdir(root)
                    except OSError:
                        pass

    return (
        total_scanned,
        total_deleted,
        total_errors,
        total_freed_bytes,
        total_skipped_active,
    )


async def _notify_admin_low_disk(bot, free_gb: float, total_gb: float) -> None:
    global _last_disk_alert_ts
    if bot is None:
        return
    now = time.monotonic()
    if now - _last_disk_alert_ts < _DISK_ALERT_COOLDOWN_SEC:
        return
    admin_id = (os.getenv("ADMIN_ID") or "").strip()
    if not admin_id:
        return
    _last_disk_alert_ts = now
    try:
        await bot.send_message(
            chat_id=admin_id,
            text=(
                f"⚠️ **هشدار پر شدن فضای SSD سرور!**\n\n"
                f"💾 فضای آزاد فعلی: `{free_gb:.2f} GB` از `{total_gb:.1f} GB`\n"
                f"پاک‌سازی اضطراری فایل‌های غیرفعال انجام شد، اما فضا هنوز زیر حداقل مجاز ({DISK_MIN_FREE_GB:.1f} GB) است.\n"
                f"دانلودهای سنگین موقتاً متوقف شدند تا سرور کرش نکند.\n"
                f"برای پاک‌سازی دستی: `/cleandisk`"
            ),
            parse_mode="Markdown",
        )
    except Exception as exc:
        logger.warning("Failed sending low-disk alert to admin: %s", exc)


async def ensure_disk_space_for_download(
    bot=None,
    *,
    min_free_gb: float = DISK_MIN_FREE_GB,
    warn_free_gb: float = DISK_WARN_FREE_GB,
) -> tuple[bool, float]:
    """
    Verify SSD free space before heavy downloads.
    If free space < warn_free_gb, triggers safe emergency cleanup (never touches active files).
    Returns (allowed_to_download, current_free_gb).
    """
    global _last_emergency_cleanup_ts
    snap = get_disk_usage_snapshot()
    free_gb = snap["free_gb"]
    if free_gb >= warn_free_gb:
        return True, free_gb

    async with _emergency_cleanup_lock:
        now_m = time.monotonic()
        if now_m - _last_emergency_cleanup_ts >= _EMERGENCY_CLEANUP_COOLDOWN_SEC:
            _last_emergency_cleanup_ts = now_m
            logger.warning(
                "⚠️ Low SSD space detected (%.2f GB free < %.1f GB); running safe emergency cleanup",
                free_gb,
                warn_free_gb,
            )
            _scanned, deleted, errors, freed_bytes, skipped = await asyncio.to_thread(
                cleanup_downloads_sync,
                DOWNLOAD_CLEANUP_DIRS,
                ACTIVE_FILE_MIN_AGE_SEC,
                protect_active=True,
            )
            freed_mb = freed_bytes / (1024 * 1024)
            logger.warning(
                "🧹 Emergency cleanup done: deleted=%d (%.1f MB freed), skipped_active=%d, errors=%d",
                deleted,
                freed_mb,
                skipped,
                errors,
            )

    snap_after = get_disk_usage_snapshot()
    free_after = snap_after["free_gb"]
    if free_after < min_free_gb:
        await _notify_admin_low_disk(bot, free_after, snap_after["total_gb"])
        return False, free_after
    return True, free_after
