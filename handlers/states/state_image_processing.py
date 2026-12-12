# handlers/states/state_image_processing.py

import os
import io
import uuid
from telegram import Update
from telegram.ext import ContextTypes
try:
    from PIL import Image
    PIL_AVAILABLE = True
except ImportError:
    Image = None
    PIL_AVAILABLE = False

import asyncio
from core.state_manager import StateCache, get_state, clear_state
from core.keyboards import get_main_menu_keyboard
from core.database import log_upload_success
from core.task_utils import bounded_large_upload, load_input_file, remove_file_async, remove_files_async, track_task
from services.media_splitter import send_media_with_split
from services.rate_limiter import user_action_lock
import time

# Try to import rembg, but make it optional
try:
    from rembg import remove

    REMBG_AVAILABLE = True
except ImportError:
    REMBG_AVAILABLE = False


# Semaphore to limit concurrent heavy media operations (video-to-gif, audio extraction)
MEDIA_MAX_CONCURRENT = 2
media_processing_semaphore = asyncio.Semaphore(MEDIA_MAX_CONCURRENT)
_IMAGE_OP_SEMAPHORE = asyncio.Semaphore(max(2, int(os.getenv("IMAGE_OP_CONCURRENT", "3"))))
_rembg_semaphore = asyncio.Semaphore(1)
_MAX_IMAGE_PIXELS = 50_000_000
_MAX_INPUT_FILE_BYTES = 50 * 1024 * 1024

if PIL_AVAILABLE and Image is not None:
    try:
        Image.MAX_IMAGE_PIXELS = _MAX_IMAGE_PIXELS
    except Exception:
        pass

_IMG_TMP_DIR = os.path.join("downloads", "img_tmp")


def _cleanup_evicted_paths(_key, value) -> None:
    if not value:
        return
    paths = [p for p in (value if isinstance(value, (list, tuple, set)) else [value]) if isinstance(p, str) and p]
    if not paths:
        return
    try:
        asyncio.get_running_loop()
        track_task(remove_files_async(paths), name="img_cache_evict_cleanup")
        return
    except RuntimeError:
        pass
    for p in paths:
        try:
            if os.path.exists(p):
                os.remove(p)
        except OSError:
            pass


def cleanup_user_image_caches(chat_id: str) -> None:
    """Remove any abandoned temp image files for a chat when leaving image states."""
    key = str(chat_id)
    for cache in (_pdf_images_cache, _convert_images_cache, _resize_images_cache):
        val = cache.pop(key, None)
        if val:
            _cleanup_evicted_paths(key, val)
    _pdf_append_locks.pop(key, None)


# Bounded TTL caches storing temp disk paths (never raw image bytes in RAM)
_pdf_images_cache = StateCache(max_capacity=400, default_ttl=1800.0, on_evict=_cleanup_evicted_paths)
_convert_images_cache = StateCache(max_capacity=400, default_ttl=1800.0, on_evict=_cleanup_evicted_paths)
_resize_images_cache = StateCache(max_capacity=400, default_ttl=1800.0, on_evict=_cleanup_evicted_paths)
_pdf_append_locks: StateCache = StateCache(max_capacity=400, default_ttl=1800.0)


def _get_pdf_append_lock(chat_id: str) -> asyncio.Lock:
    lock = _pdf_append_locks.get(chat_id)
    if lock is None:
        lock = asyncio.Lock()
        _pdf_append_locks[chat_id] = lock
    return lock


def _remove_files_quietly(paths) -> None:
    if not paths:
        return
    if isinstance(paths, (str, os.PathLike)):
        paths = [paths]
    for p in paths:
        if p and isinstance(p, (str, os.PathLike)) and os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass


async def _download_image_to_disk(bot, file_id: str, prefix: str) -> str:
    await asyncio.to_thread(os.makedirs, _IMG_TMP_DIR, exist_ok=True)
    dest_path = os.path.join(_IMG_TMP_DIR, f"{prefix}_{uuid.uuid4().hex[:10]}.img")
    tg_file = await bot.get_file(file_id)
    await asyncio.wait_for(tg_file.download_to_drive(dest_path), timeout=45.0)
    return dest_path


def _open_pil_image(source):
    if isinstance(source, (bytes, bytearray)):
        img = Image.open(io.BytesIO(source))
    else:
        img = Image.open(source)
    if img.width * img.height > _MAX_IMAGE_PIXELS:
        img.close()
        raise ValueError("ابعاد عکس بیش از حد مجاز است.")
    return img


async def create_pdf_from_images(images_sources, chat_id):
    """Create PDF from list of image paths or raw image bytes without keeping 20 bitmaps in RAM."""

    def _create_pdf():
        os.makedirs("downloads", exist_ok=True)
        pdf_path = f"downloads/pdf_{chat_id}_{uuid.uuid4().hex[:8]}.pdf"
        temp_jpegs: list[str] = []
        lazy_pages: list = []
        try:
            for src in images_sources:
                with _open_pil_image(src) as img:
                    if max(img.size) > 2400:
                        img.thumbnail((2400, 2400), Image.Resampling.LANCZOS)
                    if img.mode in ("RGBA", "LA", "P"):
                        rgb = Image.new("RGB", img.size, (255, 255, 255))
                        rgba = img.convert("RGBA") if img.mode == "P" else img
                        try:
                            rgb.paste(rgba, mask=rgba.split()[-1] if rgba.mode in ("RGBA", "LA") else None)
                        finally:
                            if rgba is not img:
                                rgba.close()
                        out_img = rgb
                    elif img.mode != "RGB":
                        out_img = img.convert("RGB")
                    else:
                        out_img = img
                    tmp_jpg = f"downloads/pdf_pg_{chat_id}_{uuid.uuid4().hex[:8]}.jpg"
                    try:
                        out_img.save(tmp_jpg, format="JPEG", quality=90)
                        temp_jpegs.append(tmp_jpg)
                    finally:
                        if out_img is not img:
                            out_img.close()

            for tmp_jpg in temp_jpegs:
                lazy_pages.append(Image.open(tmp_jpg))

            lazy_pages[0].save(pdf_path, save_all=True, append_images=lazy_pages[1:])
            return pdf_path
        finally:
            for im in lazy_pages:
                try:
                    im.close()
                except Exception:
                    pass
            _remove_files_quietly(temp_jpegs)

    async with _IMAGE_OP_SEMAPHORE:
        return await asyncio.to_thread(_create_pdf)


async def convert_image_format(image_source, target_format, chat_id):
    """Convert image (disk path or bytes) to target format."""

    def _convert():
        with _open_pil_image(image_source) as img:
            # Determine the save format (PIL uses JPEG not JPG)
            save_format = "JPEG" if target_format == "JPG" else target_format

            # Handle transparency for formats that don't support it
            if save_format in ["JPEG", "BMP"] and img.mode in ["RGBA", "LA"]:
                background = Image.new("RGB", img.size, (255, 255, 255))
                try:
                    if img.mode == "RGBA":
                        background.paste(img, mask=img.split()[3])
                    else:
                        background.paste(img, mask=img.split()[1])
                    out_img = background
                except Exception:
                    background.close()
                    raise
            else:
                out_img = img

            os.makedirs("downloads", exist_ok=True)
            output_path = (
                f"downloads/converted_{chat_id}_{uuid.uuid4().hex[:8]}.{target_format.lower()}"
            )
            try:
                out_img.save(output_path, format=save_format)
            finally:
                if out_img is not img:
                    out_img.close()
            return output_path

    async with _IMAGE_OP_SEMAPHORE:
        return await asyncio.to_thread(_convert)


async def resize_image(image_source, size_text, chat_id):
    """Resize image (disk path or bytes) based on size text."""

    def _resize():
        with _open_pil_image(image_source) as img:
            if "%" in size_text:
                percent = int(size_text.replace("%", ""))
                new_width = int(img.width * percent / 100)
                new_height = int(img.height * percent / 100)
            elif "x" in size_text.lower():
                width, height = size_text.lower().split("x")
                new_width = int(width)
                new_height = int(height)
            else:
                raise ValueError("Invalid size format")

            if new_width <= 0 or new_height <= 0 or new_width > 10000 or new_height > 10000:
                raise ValueError("Invalid dimensions")

            resized_img = img.resize((new_width, new_height), Image.Resampling.LANCZOS)
            os.makedirs("downloads", exist_ok=True)
            output_path = f"downloads/resized_{chat_id}_{uuid.uuid4().hex[:8]}.png"
            try:
                resized_img.save(output_path)
            finally:
                resized_img.close()
            return output_path

    async with _IMAGE_OP_SEMAPHORE:
        return await asyncio.to_thread(_resize)


async def handle_img_create_pdf(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle PDF creation from images"""
    chat_id = str(update.effective_chat.id)

    # Check if user sent "done" or "تمام"
    if update.message.text and update.message.text.lower() in [
        "done",
        "تمام",
        "finish",
    ]:
        pending_images = _pdf_images_cache.get(chat_id) or []
        if len(pending_images) == 0:
            await update.message.reply_text("❌ هیچ عکسی ارسال نشده است!")
            return

        await update.message.reply_text("⏳ در حال ساخت PDF...")

        pdf_path = None
        try:
            # Create PDF from images
            pdf_path = await create_pdf_from_images(pending_images, chat_id)

            # Send PDF to user
            pdf_name = f"images_{chat_id}.pdf"
            async with bounded_large_upload():
                pdf_input = await load_input_file(pdf_path, filename=pdf_name)
                try:
                    await update.message.reply_document(
                        document=pdf_input,
                        filename=pdf_name,
                        caption="✅ PDF شما آماده است!",
                    )
                finally:
                    del pdf_input
            await log_upload_success("image_processing", chat_id)

            clear_state(chat_id)

            await update.message.reply_text(
                "✅ عملیات با موفقیت انجام شد!", reply_markup=get_main_menu_keyboard()
            )

        except Exception:
            await update.message.reply_text("❌ خطا در ساخت PDF. لطفاً دوباره تلاش کنید.")
            clear_state(chat_id)
        finally:
            _pdf_images_cache.pop(chat_id, None)
            await remove_files_async(pending_images)
            await remove_file_async(pdf_path)

        return

    # Handle image upload (photo or uncompressed image document)
    is_img_doc = bool(
        update.message.document
        and (update.message.document.mime_type or "").startswith("image/")
    )
    if update.message.photo or is_img_doc:
        # Fast pre-check before downloading from Bale; authoritative check remains under lock
        if len(_pdf_images_cache.get(chat_id) or []) >= 20:
            await update.message.reply_text("❌ حداکثر 20 عکس می‌توانید ارسال کنید!")
            return

        # Download image to temp file on disk first, then append under per-chat lock
        # so concurrent album uploads never drop photos or leak temp files.
        file_id = (
            update.message.photo[-1].file_id
            if update.message.photo
            else update.message.document.file_id
        )
        img_path = await _download_image_to_disk(context.bot, file_id, f"pdf_{chat_id}")

        async with _get_pdf_append_lock(chat_id):
            pending_images = list(_pdf_images_cache.get(chat_id) or [])
            if len(pending_images) >= 20:
                await remove_file_async(img_path)
                await update.message.reply_text("❌ حداکثر 20 عکس می‌توانید ارسال کنید!")
                return
            pending_images.append(img_path)
            _pdf_images_cache[chat_id] = pending_images
            count = len(pending_images)

        await update.message.reply_text(
            f"✅ عکس {count} دریافت شد.\n"
            f"برای ادامه عکس بعدی را ارسال کنید یا 'تمام' را بنویسید."
        )
    else:
        await update.message.reply_text(
            "❌ لطفاً یک عکس ارسال کنید یا 'تمام' را بنویسید."
        )


async def handle_img_convert_format(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle image format conversion"""
    chat_id = str(update.effective_chat.id)

    # Check if user sent format choice
    if update.message.text:
        format_text = update.message.text.upper().strip()

        if format_text in ["PNG", "JPG", "JPEG", "WEBP", "BMP", "GIF"]:
            raw_img = _convert_images_cache.get(chat_id)
            if raw_img is None:
                await update.message.reply_text("❌ ابتدا یک عکس ارسال کنید!")
                return

            await update.message.reply_text(f"⏳ در حال تبدیل به {format_text}...")

            converted_path = None
            try:
                # Convert image
                converted_path = await convert_image_format(
                    raw_img, format_text, chat_id
                )

                # Send converted image
                conv_name = f"converted.{format_text.lower()}"
                async with bounded_large_upload():
                    conv_input = await load_input_file(converted_path, filename=conv_name)
                    try:
                        await update.message.reply_document(
                            document=conv_input,
                            filename=conv_name,
                            caption=f"✅ عکس به فرمت {format_text} تبدیل شد!",
                        )
                    finally:
                        del conv_input
                await log_upload_success("image_processing", chat_id)

                clear_state(chat_id)

                await update.message.reply_text(
                    "✅ عملیات با موفقیت انجام شد!",
                    reply_markup=get_main_menu_keyboard(),
                )

            except Exception:
                await update.message.reply_text("❌ خطا در تبدیل فرمت عکس. لطفاً دوباره تلاش کنید.")
                clear_state(chat_id)
            finally:
                _convert_images_cache.pop(chat_id, None)
                await remove_file_async(raw_img)
                await remove_file_async(converted_path)

            return

    # Handle image upload
    if update.message.photo or (
        update.message.document
        and (update.message.document.mime_type or "").startswith("image/")
    ):
        await update.message.reply_text("⏳ در حال دریافت عکس...")

        try:
            if update.message.photo:
                file_id = update.message.photo[-1].file_id
            else:
                file_id = update.message.document.file_id

            old_path = _convert_images_cache.pop(chat_id, None)
            await remove_file_async(old_path)
            img_path = await _download_image_to_disk(context.bot, file_id, f"conv_{chat_id}")
            _convert_images_cache[chat_id] = img_path

            await update.message.reply_text(
                "✅ عکس دریافت شد!\n\n"
                "حالا فرمت مورد نظر را ارسال کنید:\n"
                "PNG | JPG | JPEG | WEBP | BMP | GIF"
            )

        except Exception:
            await update.message.reply_text("❌ خطا در دریافت عکس. لطفاً دوباره تلاش کنید.")
    else:
        await update.message.reply_text("❌ لطفاً یک عکس ارسال کنید!")


async def handle_img_resize(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle image resizing"""
    chat_id = str(update.effective_chat.id)

    # Check if user sent size
    if update.message.text:
        size_text = update.message.text.strip()

        raw_img = _resize_images_cache.get(chat_id)
        if raw_img is None:
            await update.message.reply_text("❌ ابتدا یک عکس ارسال کنید!")
            return

        await update.message.reply_text("⏳ در حال تغییر اندازه...")

        resized_path = None
        try:
            # Resize image
            resized_path = await resize_image(raw_img, size_text, chat_id)

            # Send resized image
            async with bounded_large_upload():
                resized_input = await load_input_file(resized_path, filename="resized.png")
                try:
                    await update.message.reply_document(
                        document=resized_input,
                        filename="resized.png",
                        caption="✅ اندازه عکس تغییر کرد!",
                    )
                finally:
                    del resized_input
            await log_upload_success("image_processing", chat_id)

            _resize_images_cache.pop(chat_id, None)
            await remove_file_async(raw_img)
            clear_state(chat_id)

            await update.message.reply_text(
                "✅ عملیات با موفقیت انجام شد!", reply_markup=get_main_menu_keyboard()
            )

        except ValueError as ve:
            await update.message.reply_text(
                f"❌ {ve}\n\nفرمت صحیح: 800x600 یا 50%"
            )
        except Exception:
            await update.message.reply_text(
                "❌ خطا در تغییر اندازه.\n\nفرمت صحیح: 800x600 یا 50%"
            )
        finally:
            await remove_file_async(resized_path)

        return

    # Handle image upload
    if update.message.photo or (
        update.message.document
        and (update.message.document.mime_type or "").startswith("image/")
    ):
        await update.message.reply_text("⏳ در حال دریافت عکس...")

        try:
            if update.message.photo:
                file_id = update.message.photo[-1].file_id
            else:
                file_id = update.message.document.file_id

            old_path = _resize_images_cache.pop(chat_id, None)
            await remove_file_async(old_path)
            img_path = await _download_image_to_disk(context.bot, file_id, f"resize_{chat_id}")
            _resize_images_cache[chat_id] = img_path

            await update.message.reply_text(
                "✅ عکس دریافت شد!\n\n"
                "حالا ابعاد جدید را وارد کنید:\n"
                "مثال: 800x600 یا 50%"
            )

        except Exception:
            await update.message.reply_text("❌ خطا در دریافت عکس. لطفاً دوباره تلاش کنید.")
    else:
        await update.message.reply_text("❌ لطفاً یک عکس ارسال کنید!")


async def handle_img_remove_bg(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle background removal"""
    chat_id = str(update.effective_chat.id)

    # Check if rembg is available
    if not REMBG_AVAILABLE:
        await update.message.reply_text(
            "❌ قابلیت حذف پس‌زمینه در حال حاضر غیرفعال است.\n\n"
            "برای فعال‌سازی این قابلیت، نیاز به نصب کتابخانه rembg است:\n"
            "`pip install rembg[cpu]`"
        )
        clear_state(chat_id)
        await update.message.reply_text(
            "لطفاً از سایر قابلیت‌های پردازش تصویر استفاده کنید.",
            reply_markup=get_main_menu_keyboard(),
        )
        return

    # Handle image upload
    if update.message.photo or (
        update.message.document
        and (update.message.document.mime_type or "").startswith("image/")
    ):
        await update.message.reply_text(
            "⏳ در حال حذف پس‌زمینه... (ممکن است چند ثانیه طول بکشد)"
        )

        input_path = None
        output_path = None
        try:
            if update.message.photo:
                file_id = update.message.photo[-1].file_id
            else:
                file_id = update.message.document.file_id

            input_path = await _download_image_to_disk(context.bot, file_id, f"rmbg_{chat_id}")

            # Remove background under concurrency guard to prevent OOM
            async with _rembg_semaphore:
                output_path = await asyncio.wait_for(
                    remove_background(input_path, chat_id),
                    timeout=120.0,
                )

            # Send result
            async with bounded_large_upload():
                nobg_input = await load_input_file(output_path, filename="no_background.png")
                try:
                    await update.message.reply_document(
                        document=nobg_input,
                        filename="no_background.png",
                        caption="✅ پس‌زمینه عکس حذف شد!",
                    )
                finally:
                    del nobg_input
            await log_upload_success("image_processing", chat_id)

            clear_state(chat_id)

            await update.message.reply_text(
                "✅ عملیات با موفقیت انجام شد!", reply_markup=get_main_menu_keyboard()
            )

        except Exception:
            await update.message.reply_text("❌ خطا در حذف پس‌زمینه. لطفاً دوباره تلاش کنید.")
            clear_state(chat_id)
        finally:
            await remove_file_async(input_path)
            await remove_file_async(output_path)
    else:
        await update.message.reply_text("❌ لطفاً یک عکس ارسال کنید!")


# Helper functions


async def remove_background(image_source, chat_id):
    """Remove background from image (disk path or bytes)."""
    if not REMBG_AVAILABLE:
        raise ImportError("rembg library is not installed")

    def _remove_bg():
        with _open_pil_image(image_source) as input_img:
            output_img = remove(input_img)
            os.makedirs("downloads", exist_ok=True)
            output_path = f"downloads/no_bg_{chat_id}_{uuid.uuid4().hex[:8]}.png"
            try:
                output_img.save(output_path)
            finally:
                try:
                    output_img.close()
                except Exception:
                    pass
            return output_path

    return await asyncio.to_thread(_remove_bg)


async def handle_img_video_to_gif(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle video to GIF conversion"""
    chat_id = str(update.effective_chat.id)

    # Check if user sent a video, video note, or document containing a video
    video_file = None
    if update.message.video:
        video_file = update.message.video
    elif update.message.video_note:
        video_file = update.message.video_note
    elif update.message.document and (update.message.document.mime_type or "").startswith("video/"):
        video_file = update.message.document

    if not video_file:
        if update.message.text:
            await update.message.reply_text("❌ لطفاً یک ویدیو ارسال کنید.")
        return

    file_size = getattr(video_file, "file_size", None)
    if file_size and file_size > _MAX_INPUT_FILE_BYTES:
        await update.message.reply_text("❌ حجم فایل ویدیو بیش از حد مجاز (۵۰ مگابایت) است.")
        return

    async with user_action_lock(chat_id, "img_media_job", timeout_sec=10) as acquired:
        if not acquired:
            await update.message.reply_text("⏳ درخواست قبلی شما هنوز در حال ثبت است. لطفاً صبر کنید.")
            return

        # Check queue status
        waiters = (
            len(media_processing_semaphore._waiters)
            if hasattr(media_processing_semaphore, "_waiters") and media_processing_semaphore._waiters
            else 0
        )

        in_queue = media_processing_semaphore.locked()
        if in_queue:
            status_msg = await update.message.reply_text(
                f"⏳ ربات در حال پردازش درخواست‌های دیگر است. شما در صف قرار گرفتید (نفر {waiters + 1} در صف). لطفاً صبور باشید..."
            )
        else:
            status_msg = await update.message.reply_text("⏳ درخواست شما ثبت شد. در حال اتصال به صف پردازش...")

        # Clear user state immediately so they are free to use the bot
        clear_state(chat_id)

        req_uid = f"{int(time.time())}_{uuid.uuid4().hex[:6]}"
        await asyncio.to_thread(os.makedirs, "downloads", exist_ok=True)
        temp_video_path = f"downloads/temp_video_{chat_id}_{req_uid}"

        ext = ".mp4"
        if hasattr(video_file, "file_name") and video_file.file_name:
            _, file_ext = os.path.splitext(video_file.file_name)
            if file_ext:
                ext = file_ext
        temp_video_path += ext

        # Launch background task tracked for clean shutdown
        track_task(
            background_video_to_gif(
                context,
                chat_id,
                video_file,
                status_msg,
                req_uid,
                temp_video_path,
                in_queue
            ),
            name=f"img_gif_{chat_id}",
        )


async def background_video_to_gif(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: str,
    video_file,
    status_msg,
    timestamp,
    temp_video_path: str,
    in_queue: bool,
):
    gif_path = ""
    try:
        async with media_processing_semaphore:
            if in_queue:
                await status_msg.edit_text("⏳ نوبت شما رسید! در حال دریافت ویدیو...")
            else:
                await status_msg.edit_text("⏳ در حال دریافت ویدیو...")
                
            file = await context.bot.get_file(video_file.file_id)
            await asyncio.wait_for(file.download_to_drive(temp_video_path), timeout=60.0)

            await status_msg.edit_text("⏳ در حال تبدیل ویدیو به GIF (حداکثر ۷ ثانیه اول)...")

            # Detect if it's a video note to use square scale
            is_video_note = hasattr(video_file, "length") and video_file.length is not None
            gif_path = await convert_video_to_gif(temp_video_path, chat_id, timestamp, is_video_note)

            if gif_path and await asyncio.to_thread(os.path.exists, gif_path):
                await status_msg.edit_text("📤 تبدیل با موفقیت انجام شد! در حال ارسال...")
                gif_name = f"video_{timestamp}.gif"
                async with bounded_large_upload():
                    gif_input = await load_input_file(gif_path, filename=gif_name)
                    try:
                        await context.bot.send_document(
                            chat_id=chat_id,
                            document=gif_input,
                            filename=gif_name,
                            caption="✅ ویدیوی شما به GIF تبدیل شد!",
                        )
                    finally:
                        del gif_input
                
                await log_upload_success("image_processing", chat_id)
                
                try:
                    await status_msg.delete()
                except Exception:
                    pass
            else:
                await status_msg.edit_text("❌ خطا در تبدیل ویدیو به GIF. لطفاً ویدیوی دیگری را امتحان کنید.")
                await context.bot.send_message(
                    chat_id=chat_id,
                    text="بازگشت به منوی اصلی:",
                    reply_markup=get_main_menu_keyboard(),
                )

    except Exception as e:
        print(f"Error converting video to GIF in background: {e}")
        try:
            await status_msg.edit_text("❌ خطا در پردازش ویدیو.")
        except Exception:
            await context.bot.send_message(chat_id=chat_id, text="❌ خطا در پردازش ویدیو.")
        await context.bot.send_message(
            chat_id=chat_id,
            text="بازگشت به منوی اصلی:",
            reply_markup=get_main_menu_keyboard(),
        )
    finally:
        await remove_files_async([temp_video_path, gif_path])


async def _run_ffmpeg(cmd: list[str], timeout_sec: float = 180.0) -> bool:
    """Run an ffmpeg command asynchronously with timeout and forced termination on hang."""
    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        await asyncio.wait_for(process.communicate(), timeout=timeout_sec)
        return process.returncode == 0
    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
        try:
            process.kill()
            await process.wait()
        except Exception:
            pass
        if isinstance(exc, asyncio.CancelledError):
            raise
        return False


async def convert_video_to_gif(video_path: str, chat_id: str, timestamp: int, is_video_note: bool = False) -> str:
    """Convert video to GIF using ffmpeg with optimization"""
    gif_path = f"downloads/gif_{chat_id}_{timestamp}.gif"
    
    # 280px for standard, 240x240 for circular video notes
    scale_filter = "scale=240:240" if is_video_note else "scale=280:-1"
    
    # Optimize GIF generation:
    # 1. Limit output duration to max 7 seconds (-t 7) to keep size extremely small.
    # 2. Use 20 fps for smooth animation.
    # 3. Limit color palette to 128 colors.
    # 4. Use Bayer dithering with rectangle diff mode for optimal GIF compression.
    cmd = [
        "ffmpeg",
        "-y",
        "-t", "7",
        "-i", video_path,
        "-vf", f"fps=20,{scale_filter}:flags=lanczos,split[s0][s1];[s0]palettegen=max_colors=128:stats_mode=diff[p];[s1][p]paletteuse=dither=bayer:bayer_scale=3:diff_mode=rectangle",
        gif_path,
    ]
    
    try:
        if await _run_ffmpeg(cmd, timeout_sec=180.0) and await asyncio.to_thread(os.path.exists, gif_path):
            return gif_path
    except Exception as e:
        print(f"ffmpeg gif conversion error: {e}")
    return ""


async def handle_img_extract_audio(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle audio extraction from video"""
    chat_id = str(update.effective_chat.id)

    video_file = None
    if update.message.video:
        video_file = update.message.video
    elif update.message.video_note:
        video_file = update.message.video_note
    elif update.message.audio:
        video_file = update.message.audio
    elif update.message.voice:
        video_file = update.message.voice
    elif update.message.document and (
        (update.message.document.mime_type or "").startswith("video/") 
        or (update.message.document.mime_type or "").startswith("audio/")
    ):
        video_file = update.message.document

    if not video_file:
        if update.message.text:
            await update.message.reply_text("❌ لطفاً یک ویدیو یا فایل رسانه‌ای ارسال کنید.")
        return

    file_size = getattr(video_file, "file_size", None)
    if file_size and file_size > _MAX_INPUT_FILE_BYTES:
        await update.message.reply_text("❌ حجم فایل بیش از حد مجاز (۵۰ مگابایت) است.")
        return

    async with user_action_lock(chat_id, "img_media_job", timeout_sec=10) as acquired:
        if not acquired:
            await update.message.reply_text("⏳ درخواست قبلی شما هنوز در حال ثبت است. لطفاً صبر کنید.")
            return

        # Check queue status
        waiters = (
            len(media_processing_semaphore._waiters)
            if hasattr(media_processing_semaphore, "_waiters") and media_processing_semaphore._waiters
            else 0
        )

        in_queue = media_processing_semaphore.locked()
        if in_queue:
            status_msg = await update.message.reply_text(
                f"⏳ ربات در حال پردازش درخواست‌های دیگر است. شما در صف قرار گرفتید (نفر {waiters + 1} در صف). لطفاً صبور باشید..."
            )
        else:
            status_msg = await update.message.reply_text("⏳ درخواست شما ثبت شد. در حال اتصال به صف پردازش...")

        # Clear user state immediately so they are free to use the bot
        clear_state(chat_id)

        req_uid = f"{int(time.time())}_{uuid.uuid4().hex[:6]}"
        await asyncio.to_thread(os.makedirs, "downloads", exist_ok=True)
        temp_media_path = f"downloads/temp_media_{chat_id}_{req_uid}"

        ext = ".mp4"
        if hasattr(video_file, "file_name") and video_file.file_name:
            _, file_ext = os.path.splitext(video_file.file_name)
            if file_ext:
                ext = file_ext
        temp_media_path += ext

        # Launch background task tracked for clean shutdown
        track_task(
            background_extract_audio(
                context,
                chat_id,
                video_file,
                status_msg,
                req_uid,
                temp_media_path,
                in_queue
            ),
            name=f"img_audio_{chat_id}",
        )


async def background_extract_audio(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: str,
    video_file,
    status_msg,
    timestamp,
    temp_media_path: str,
    in_queue: bool,
):
    mp3_path = ""
    try:
        async with media_processing_semaphore:
            if in_queue:
                await status_msg.edit_text("⏳ نوبت شما رسید! در حال دریافت رسانه...")
            else:
                await status_msg.edit_text("⏳ در حال دریافت رسانه...")
                
            file = await context.bot.get_file(video_file.file_id)
            await asyncio.wait_for(file.download_to_drive(temp_media_path), timeout=60.0)

            await status_msg.edit_text("⏳ در حال استخراج صدا...")

            mp3_path = await extract_audio_from_video(temp_media_path, chat_id, timestamp)

            if mp3_path and await asyncio.to_thread(os.path.exists, mp3_path):
                await status_msg.edit_text("📤 استخراج صوتی تکمیل شد! در حال ارسال...")
                mp3_name = f"audio_{timestamp}.mp3"

                async def _on_splitting(size_mb: float):
                    try:
                        await status_msg.edit_text(
                            f"✂️ حجم فایل صوتی ({size_mb} مگابایت) بالای سقف مجاز بله است. در حال تقسیم به پارت‌های کوچک‌تر..."
                        )
                    except Exception:
                        pass

                async def _on_part(idx: int, total: int):
                    try:
                        await status_msg.edit_text(
                            f"📤 در حال ارسال پارت {idx} از {total}..."
                        )
                    except Exception:
                        pass

                await send_media_with_split(
                    context.bot,
                    chat_id,
                    mp3_path,
                    media_type="audio",
                    filename=mp3_name,
                    title="استخراج شده از ویدیو",
                    performer="ربات پردازش رسانه",
                    caption="✅ صدای استخراج شده با موفقیت آماده شد!",
                    on_splitting=_on_splitting,
                    on_sending_part=_on_part,
                )
                
                await log_upload_success("image_processing", chat_id)
                
                try:
                    await status_msg.delete()
                except Exception:
                    pass
            else:
                await status_msg.edit_text("❌ خطا در استخراج صدا از ویدیو.")
                await context.bot.send_message(
                    chat_id=chat_id,
                    text="بازگشت به منوی اصلی:",
                    reply_markup=get_main_menu_keyboard(),
                )

    except Exception as e:
        print(f"Error extracting audio in background: {e}")
        try:
            await status_msg.edit_text("❌ خطا در پردازش رسانه.")
        except Exception:
            await context.bot.send_message(chat_id=chat_id, text="❌ خطا در پردازش رسانه.")
        await context.bot.send_message(
            chat_id=chat_id,
            text="بازگشت به منوی اصلی:",
            reply_markup=get_main_menu_keyboard(),
        )
    finally:
        await remove_files_async([temp_media_path, mp3_path])


async def extract_audio_from_video(media_path: str, chat_id: str, timestamp: int) -> str:
    """Extract audio to MP3 using ffmpeg"""
    mp3_path = f"downloads/audio_{chat_id}_{timestamp}.mp3"
    
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        media_path,
        "-vn",
        "-acodec",
        "libmp3lame",
        "-q:a",
        "2",
        mp3_path,
    ]
    
    try:
        if await _run_ffmpeg(cmd, timeout_sec=180.0) and await asyncio.to_thread(os.path.exists, mp3_path):
            return mp3_path
    except Exception as e:
        print(f"ffmpeg audio extraction error: {e}")
    return ""


# Made with Bob
