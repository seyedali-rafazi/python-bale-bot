"""Reusable ffmpeg-based media splitter for Bale's 50MB upload limit.

Splits large video and audio files (>45MB) into playable parts using
stream-copy segmentation (same approach as YouTube), so every part stays
safely under Bale's 50MB limit.
"""

from __future__ import annotations

import asyncio
import glob
import logging
import math
import os
from typing import Awaitable, Callable, Literal

from telegram.error import RetryAfter

from core.task_utils import (
    bounded_large_upload,
    get_file_size_async,
    load_input_file,
    remove_file_async,
)
from services.youtube import async_get_video_duration

logger = logging.getLogger(__name__)

BALE_MEDIA_SPLIT_LIMIT_BYTES = 45 * 1024 * 1024
BALE_HARD_UPLOAD_LIMIT_BYTES = 50 * 1024 * 1024
MAX_SPLITTABLE_MEDIA_BYTES = int(
    os.getenv("MAX_SPLITTABLE_MEDIA_BYTES", str(250 * 1024 * 1024))
)
PART_SEND_DELAY_SEC = max(1.0, float(os.getenv("BALE_PART_SEND_DELAY_SEC", "2.0")))

_MEDIA_SPLIT_SEMAPHORE = asyncio.Semaphore(
    max(1, int(os.getenv("MEDIA_FFMPEG_SPLIT_CONCURRENT", "2")))
)

VIDEO_EXTENSIONS = frozenset({".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v", ".flv", ".3gp"})
AUDIO_EXTENSIONS = frozenset({".mp3", ".m4a", ".ogg", ".opus", ".wav", ".flac", ".aac", ".oga"})

MediaType = Literal["video", "audio", "voice"]


def is_splittable_media_path(file_path: str) -> bool:
    ext = os.path.splitext(file_path or "")[1].lower()
    return ext in VIDEO_EXTENSIONS or ext in AUDIO_EXTENSIONS


def is_audio_path(file_path: str) -> bool:
    ext = os.path.splitext(file_path or "")[1].lower()
    return ext in AUDIO_EXTENSIONS


async def split_media_if_needed(
    original_file_path: str,
    *,
    hard_limit_bytes: int | None = None,
    is_audio: bool | None = None,
) -> list[str]:
    """Split a video or audio file into playable parts <= hard_limit_bytes.

    Returns a list of file paths. If the file is already <= hard_limit_bytes,
    returns ``[original_file_path]`` untouched. Otherwise creates temporary
    segment files alongside ``original_file_path`` and returns them in order.
    """
    limit_bytes = (
        BALE_MEDIA_SPLIT_LIMIT_BYTES
        if hard_limit_bytes is None
        else hard_limit_bytes
    )
    orig_size = await get_file_size_async(original_file_path)
    if orig_size <= limit_bytes:
        return [original_file_path]

    base_name, ext = os.path.splitext(original_file_path)
    if ext.lower() == ".part":
        base_name, ext = os.path.splitext(base_name)
    if not ext:
        ext = ".mp3" if is_audio else ".mp4"

    audio_mode = is_audio if is_audio is not None else (ext.lower() in AUDIO_EXTENSIONS)

    files_to_process = [original_file_path]
    final_valid_parts: list[str] = []
    part_counter = 1

    def _cleanup_glob(pattern: str) -> None:
        for p in glob.glob(pattern):
            if p != original_file_path:
                try:
                    os.remove(p)
                except OSError:
                    pass

    while files_to_process:
        current_file = files_to_process.pop(0)
        file_size = await get_file_size_async(current_file)
        if file_size <= limit_bytes:
            final_valid_parts.append(current_file)
            continue

        duration = await async_get_video_duration(current_file)
        if not duration or duration <= 0:
            final_valid_parts.append(current_file)
            continue

        num_chunks = max(2, math.ceil(file_size / limit_bytes))
        segment_time = duration / num_chunks

        output_pattern = f"{base_name}_split_{part_counter}_%03d{ext}"
        part_glob = f"{base_name}_split_{part_counter}_*{ext}"
        part_counter += 1

        cmd = ["ffmpeg", "-y", "-i", current_file]
        if audio_mode:
            # Strip attached album-art image streams so -f segment -c copy succeeds cleanly.
            cmd.append("-vn")
        cmd.extend(
            [
                "-c",
                "copy",
                "-f",
                "segment",
                "-segment_time",
                str(segment_time),
                "-reset_timestamps",
                "1",
                output_pattern,
            ]
        )

        try:
            async with _MEDIA_SPLIT_SEMAPHORE:
                process = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                try:
                    await asyncio.wait_for(process.communicate(), timeout=300)
                except asyncio.TimeoutError:
                    try:
                        process.kill()
                        await process.wait()
                    except Exception:
                        pass
                    await asyncio.to_thread(_cleanup_glob, part_glob)
                    raise RuntimeError("ffmpeg media split timed out")
                except asyncio.CancelledError:
                    try:
                        process.kill()
                        await process.wait()
                    except Exception:
                        pass
                    await asyncio.to_thread(_cleanup_glob, part_glob)
                    raise

            if process.returncode == 0:
                new_parts = await asyncio.to_thread(
                    lambda p=part_glob: sorted(glob.glob(p))
                )
                if not new_parts:
                    final_valid_parts.append(current_file)
                    continue
                if len(new_parts) == 1:
                    only_size = await get_file_size_async(new_parts[0])
                    if only_size >= file_size * 0.95:
                        if new_parts[0] != current_file:
                            await remove_file_async(new_parts[0])
                        final_valid_parts.append(current_file)
                        continue

                files_to_process = new_parts + files_to_process
                if current_file != original_file_path:
                    await remove_file_async(current_file)
            else:
                await asyncio.to_thread(_cleanup_glob, part_glob)
                final_valid_parts.append(current_file)
        except asyncio.CancelledError:
            await asyncio.to_thread(_cleanup_glob, f"{base_name}_split_*{ext}")
            raise
        except Exception as exc:
            logger.error("Media ffmpeg split failed for %s: %s", current_file, exc)
            await asyncio.to_thread(_cleanup_glob, part_glob)
            final_valid_parts.append(current_file)

    return final_valid_parts


def _format_part_filename(base_filename: str | None, part_idx: int, total: int, fallback_path: str) -> str:
    name = base_filename or os.path.basename(fallback_path)
    if total <= 1:
        return name
    stem, ext = os.path.splitext(name)
    if not ext:
        ext = os.path.splitext(fallback_path)[1]
    return f"{stem}_part{part_idx}{ext}"


def _format_part_caption(caption: str | None, part_idx: int, total: int) -> str | None:
    if total <= 1:
        return caption or None
    part_tag = f"🎬 پارت {part_idx} از {total}"
    if not caption:
        return part_tag
    combined = f"{caption}\n{part_tag}"
    return combined[:1024]


async def send_media_with_split(
    bot,
    chat_id: str,
    file_path: str,
    *,
    media_type: MediaType,
    filename: str | None = None,
    caption: str | None = None,
    title: str | None = None,
    performer: str | None = None,
    read_timeout: int = 180,
    write_timeout: int = 180,
    connect_timeout: int = 60,
    on_splitting: Callable[[float], Awaitable[None]] | None = None,
    on_sending_part: Callable[[int, int], Awaitable[None]] | None = None,
) -> int:
    """Send a video, audio, or voice file to Bale, splitting it into <=45MB parts if needed.

    Returns the number of parts sent. Cleans up any temporary split parts
    created (leaves ``file_path`` cleanup to the caller).
    """
    file_size = await get_file_size_async(file_path)
    parts = [file_path]

    if file_size > BALE_MEDIA_SPLIT_LIMIT_BYTES:
        size_mb = round(file_size / (1024 * 1024), 1)
        if on_splitting is not None:
            try:
                await on_splitting(size_mb)
            except Exception:
                pass
        parts = await split_media_if_needed(
            file_path,
            is_audio=(media_type in ("audio", "voice")),
        )

    total = len(parts)
    try:
        for idx, part_path in enumerate(parts, start=1):
            if on_sending_part is not None and total > 1:
                try:
                    await on_sending_part(idx, total)
                except Exception:
                    pass

            part_filename = _format_part_filename(filename, idx, total, part_path)
            part_caption = _format_part_caption(caption, idx, total)
            if total > 1 and media_type in ("audio", "voice") and part_caption:
                part_caption = part_caption.replace("🎬 پارت", "🎵 پارت")
            part_title = f"{title} (پارت {idx}/{total})" if (title and total > 1) else title

            async def _do_send(media_input):
                if media_type == "video":
                    await bot.send_video(
                        chat_id=chat_id,
                        video=media_input,
                        filename=part_filename,
                        caption=part_caption,
                        read_timeout=read_timeout,
                        write_timeout=write_timeout,
                        connect_timeout=connect_timeout,
                    )
                elif media_type == "voice":
                    await bot.send_voice(
                        chat_id=chat_id,
                        voice=media_input,
                        caption=part_caption,
                        read_timeout=read_timeout,
                        write_timeout=write_timeout,
                        connect_timeout=connect_timeout,
                    )
                else:
                    kwargs = {
                        "chat_id": chat_id,
                        "audio": media_input,
                        "filename": part_filename,
                        "read_timeout": read_timeout,
                        "write_timeout": write_timeout,
                        "connect_timeout": connect_timeout,
                    }
                    if part_title:
                        kwargs["title"] = part_title
                    if performer:
                        kwargs["performer"] = performer
                    if part_caption:
                        kwargs["caption"] = part_caption
                    await bot.send_audio(**kwargs)

            async with bounded_large_upload():
                media_input = await load_input_file(part_path, filename=part_filename)
                try:
                    try:
                        await _do_send(media_input)
                    except RetryAfter as exc:
                        wait = max(1.0, float(exc.retry_after)) + 1.0
                        await asyncio.sleep(wait)
                        await _do_send(media_input)
                finally:
                    del media_input

            if idx < total:
                await asyncio.sleep(PART_SEND_DELAY_SEC)

        return total
    finally:
        for p in parts:
            if p != file_path:
                await remove_file_async(p)
