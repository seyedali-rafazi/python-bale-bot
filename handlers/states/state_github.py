import asyncio
import hashlib
import logging
import re
import shutil
import zipfile
from urllib.parse import quote
import aiohttp
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from services.cache_service import cache_get, cache_set
from services.http_client import get_http_session
from services.rate_limiter import user_action_lock
from services.zip_utils import build_zip_and_split
from telegram.ext import ContextTypes
from core.database import get_gh_downloads, increment_gh_downloads, is_vip, log_upload_failed
from core.disk_guard import ensure_disk_space_for_download, protect_active_paths
from core.limits import get_limit
from core.state_manager import StateCache, clear_state, set_state
from handlers.utils import safe_answer_query
from core.task_utils import (
    FileTooLargeError,
    bounded_large_upload,
    load_input_file,
    remove_file_async,
    stream_aiohttp_to_file,
    track_task,
)
import uuid
import os

logger = logging.getLogger(__name__)

# ==================== سیستم صف ====================
GITHUB_WORKERS = max(1, int(os.getenv("GITHUB_WORKERS", "3")))
GITHUB_QUEUE_MAXSIZE = max(10, int(os.getenv("GITHUB_QUEUE_MAXSIZE", "100")))
GITHUB_TEMP_DIR = os.path.join("downloads", "github")
GITHUB_RELEASE_PART_LIMIT_BYTES = 49 * 1024 * 1024  # 49 MB safe margin under Bale's 50 MB limit
GITHUB_RELEASE_MAX_ASSET_BYTES = int(
    os.getenv("GITHUB_RELEASE_MAX_ASSET_BYTES", str(250 * 1024 * 1024))
)
_GH_REL_FILE_ID_CACHE_TTL_SEC = 604800  # 7 days
_GH_RELEASES_CACHE_TTL_SEC = 600  # 10 minutes
_APK_EXTENSIONS = (".apk", ".apks", ".xapk")

download_queue: asyncio.Queue = asyncio.Queue(maxsize=GITHUB_QUEUE_MAXSIZE)
_worker_tasks: list[asyncio.Task] = []
_gh_repo_cache = StateCache(max_capacity=2000, default_ttl=3600.0)
_gh_release_sessions = StateCache(max_capacity=2000, default_ttl=3600.0)
_inflight_gh_queries: dict[str, asyncio.Task] = {}
_pending_gh_downloads: dict[str, int] = {}
_GH_API_CACHE_TTL_SEC = 300


def _github_api_headers() -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "BaleDownloaderBot/1.0",
    }
    token = (os.getenv("GITHUB_TOKEN") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _format_gh_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes / (1024 * 1024):.1f} MB"


def _is_apk_filename(name: str) -> bool:
    return (name or "").strip().lower().endswith(_APK_EXTENSIONS)


def _wrap_apk_to_zip_sync(apk_path: str, zip_path: str, arcname: str) -> str:
    """Wrap an APK into a .zip using ZIP_STORED (zero CPU compression burn since APK is already ZIP)."""
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.write(apk_path, arcname=arcname)
    return zip_path


async def _fetch_github_json_cached(
    cache_key: str,
    url: str,
    *,
    ttl_sec: int = _GH_API_CACHE_TTL_SEC,
) -> tuple[int, object]:
    cached = await cache_get(cache_key)
    if isinstance(cached, dict) and "status" in cached and "data" in cached:
        return int(cached["status"]), cached["data"]

    existing = _inflight_gh_queries.get(cache_key)
    if existing is not None and not existing.done():
        return await asyncio.shield(existing)

    async def _fetch() -> tuple[int, object]:
        session = await get_http_session()
        async with session.get(
            url,
            headers=_github_api_headers(),
            timeout=aiohttp.ClientTimeout(total=30),
        ) as resp:
            status = resp.status
            data = await resp.json() if status == 200 else None
        if status == 200 and data is not None:
            await cache_set(cache_key, {"status": status, "data": data}, ttl_sec=ttl_sec)
        return status, data

    task = asyncio.create_task(_fetch())
    _inflight_gh_queries[cache_key] = task

    def _cleanup(done_task: asyncio.Task) -> None:
        if _inflight_gh_queries.get(cache_key) is done_task:
            _inflight_gh_queries.pop(cache_key, None)
        if not done_task.cancelled():
            try:
                done_task.exception()
            except Exception:
                pass

    task.add_done_callback(_cleanup)
    return await asyncio.shield(task)


def _gh_callback_data(full_name: str) -> str:
    direct = f"ghdl_{full_name}"
    if len(direct.encode("utf-8")) <= 64:
        return direct
    token = uuid.uuid4().hex[:12]
    _gh_repo_cache[token] = full_name
    return f"ghdl_tok_{token}"


async def download_worker():
    """ورکری که درخواست‌های درون صف را پردازش می‌کند"""
    while True:
        func, args = await download_queue.get()
        try:
            await func(*args)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"Queue Worker Error: {e}")
        finally:
            download_queue.task_done()


async def stop_github_workers() -> None:
    for task in _worker_tasks:
        if not task.done():
            task.cancel()
    if _worker_tasks:
        await asyncio.gather(*_worker_tasks, return_exceptions=True)
    _worker_tasks.clear()


def _normalize_github_repo(raw: str) -> str | None:
    s = (raw or "").strip()
    m = re.match(r"^(?:https?://)?(?:www\.)?github\.com/([^/\s]+/[^/\s?#]+)", s, re.IGNORECASE)
    repo = m.group(1) if m else s
    repo = repo.strip("/")
    if repo.endswith(".git"):
        repo = repo[:-4]
    parts = [p for p in repo.split("/") if p]
    if len(parts) < 2:
        return None
    owner, name = parts[0], parts[1]
    if not re.fullmatch(r"[A-Za-z0-9._-]+", owner) or not re.fullmatch(r"[A-Za-z0-9._-]+", name):
        return None
    return f"{owner}/{name}"


async def enqueue_download(
    update: Update, context: ContextTypes.DEFAULT_TYPE, chat_id, repo_path, user_id
):
    """اضافه کردن درخواست به صف"""
    _worker_tasks[:] = [t for t in _worker_tasks if not t.done()]
    while len(_worker_tasks) < GITHUB_WORKERS:
        _worker_tasks.append(asyncio.create_task(download_worker()))

    if download_queue.full():
        await context.bot.send_message(
            chat_id,
            "🔴 صف دانلود گیت‌هاب در حال حاضر پر است. لطفاً چند لحظه دیگر تلاش کنید.",
        )
        return

    position = download_queue.qsize()
    await context.bot.send_message(
        chat_id, f"⏳ درخواست شما در صف قرار گرفت. (نفرات قبل از شما: $ {position} $)"
    )

    try:
        download_queue.put_nowait(
            (process_github_download, (context, chat_id, repo_path, user_id))
        )
    except asyncio.QueueFull:
        await context.bot.send_message(
            chat_id,
            "🔴 صف دانلود گیت‌هاب در حال حاضر پر است. لطفاً چند لحظه دیگر تلاش کنید.",
        )


# ==================================================


async def start_github_repo_download(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    chat_id: str,
    *,
    keep_state: bool = True,
) -> None:
    user_id = str(update.effective_user.id)
    repo_path = _normalize_github_repo(text)
    if not repo_path:
        await update.message.reply_text(
            "❌ فرمت ریپازیتوری نامعتبر است. مثال:\n`owner/repo` یا `https://github.com/owner/repo`"
        )
        return

    async with user_action_lock(user_id, "gh_dl", timeout_sec=10) as acquired:
        if not acquired:
            await update.message.reply_text("⏳ درخواست قبلی شما در حال ثبت است. لطفاً صبر کنید.")
            return
        vip_status, downloads_count = await asyncio.gather(
            is_vip(user_id),
            get_gh_downloads(user_id),
        )
        max_dl = get_limit("github_download", vip_status)
        pending = _pending_gh_downloads.get(user_id, 0)

        if downloads_count + pending >= max_dl:
            await update.message.reply_text(
                "❌ محدودیت دانلود روزانه شما به اتمام رسیده است."
            )
            return

        _pending_gh_downloads[user_id] = pending + 1
        if keep_state:
            set_state(chat_id, "waiting_gh_dl")
        try:
            await enqueue_download(update, context, chat_id, repo_path, user_id)
        except BaseException:
            cur = _pending_gh_downloads.get(user_id, 0)
            if cur <= 1:
                _pending_gh_downloads.pop(user_id, None)
            else:
                _pending_gh_downloads[user_id] = cur - 1
            raise


async def handle_github_state(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    step: str,
    text: str,
    chat_id: str,
    state_data: dict,
):

    user_id = str(update.effective_user.id)

    if step == "waiting_gh_dl":
        await start_github_repo_download(update, context, text, chat_id, keep_state=True)

    elif step == "waiting_gh_releases":
        await start_github_releases_browser(update, context, text, chat_id)

    elif step == "waiting_gh_user":
        async with user_action_lock(user_id, "gh_search", timeout_sec=15) as acquired:
            if not acquired:
                await update.message.reply_text("⏳ درخواست قبلی شما در حال انجام است. لطفاً صبر کنید.")
                return
            await update.message.reply_text("⏳ در حال دریافت اطلاعات کاربر...")
            clean_user = text.strip().lstrip("@")
            encoded_user = quote(clean_user, safe="")
            u_hash = hashlib.md5(clean_user.lower().encode("utf-8")).hexdigest()[:16]
            try:
                status, repos = await _fetch_github_json_cached(
                    f"gh:user:{u_hash}",
                    f"https://api.github.com/users/{encoded_user}/repos?sort=updated&per_page=10",
                )
                if status == 200 and isinstance(repos, list):
                    msg = f"📂 ۱۰ ریپازیتوری آخر {text}:\n\n"
                    keyboard = []
                    for i, repo in enumerate(repos):
                        msg += f"{i + 1}. {repo['name']}\n"
                        keyboard.append(
                            [
                                InlineKeyboardButton(
                                    f"📥 دانلود {repo['name']}",
                                    callback_data=_gh_callback_data(repo["full_name"]),
                                )
                            ]
                        )

                    await update.message.reply_text(
                        msg, reply_markup=InlineKeyboardMarkup(keyboard)
                    )
                else:
                    await update.message.reply_text("❌ کاربر یافت نشد.")
            except Exception:
                await update.message.reply_text("❌ خطا در ارتباط با گیت‌هاب. لطفاً دوباره تلاش کنید.")

    elif step == "waiting_gh_search":
        async with user_action_lock(user_id, "gh_search", timeout_sec=15) as acquired:
            if not acquired:
                await update.message.reply_text("⏳ جستجوی قبلی شما در حال انجام است. لطفاً صبر کنید.")
                return
            await update.message.reply_text("⏳ در حال جستجو در گیت‌هاب...")
            clean_query = text.strip()
            q_hash = hashlib.md5(clean_query.lower().encode("utf-8")).hexdigest()[:16]
            try:
                status, data = await _fetch_github_json_cached(
                    f"gh:search:{q_hash}",
                    f"https://api.github.com/search/repositories?q={quote(clean_query, safe='')}&per_page=10",
                )
                if status == 200 and isinstance(data, dict):
                    repos = data.get("items", [])
                    if not repos:
                        await update.message.reply_text("❌ نتیجه‌ای یافت نشد.")
                        return

                    msg = f"🔍 ۱۰ نتیجه برتر برای «{text}»:\n\n"
                    keyboard = []
                    for i, repo in enumerate(repos):
                        msg += f"{i + 1}. {repo['full_name']} (⭐ {repo['stargazers_count']})\n"
                        keyboard.append(
                            [
                                InlineKeyboardButton(
                                    f"📥 دانلود {repo['name']}",
                                    callback_data=_gh_callback_data(repo["full_name"]),
                                )
                            ]
                        )

                    await update.message.reply_text(
                        msg, reply_markup=InlineKeyboardMarkup(keyboard)
                    )
                else:
                    await update.message.reply_text("❌ خطا در ارتباط با گیت‌هاب.")
            except Exception:
                await update.message.reply_text("❌ خطا در ارتباط با گیت‌هاب. لطفاً دوباره تلاش کنید.")


async def process_github_download(
    context: ContextTypes.DEFAULT_TYPE, chat_id, repo_path, user_id
):
    vip_status, downloads_count = await asyncio.gather(
        is_vip(user_id),
        get_gh_downloads(user_id),
    )
    if downloads_count >= get_limit("github_download", vip_status):
        await context.bot.send_message(
            chat_id, "❌ محدودیت دانلود روزانه شما به اتمام رسیده است."
        )
        return

    await context.bot.send_message(
        chat_id, "⏳ نوبت شما رسید! در حال آماده‌سازی فایل..."
    )

    zip_url = f"https://github.com/{repo_path}/archive/HEAD.zip"
    screenshot_url = (
        f"https://image.thum.io/get/width/1080/crop/800/https://github.com/{repo_path}"
    )

    await asyncio.to_thread(os.makedirs, GITHUB_TEMP_DIR, exist_ok=True)
    file_name = f"{repo_path.replace('/', '_')}.zip"
    temp_path = os.path.join(GITHUB_TEMP_DIR, f"temp_{uuid.uuid4().hex}_{file_name}")

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36"
    }

    try:
        session = await get_http_session()

        async def _send_preview_safe():
            try:
                await asyncio.wait_for(
                    context.bot.send_photo(
                        chat_id=chat_id,
                        photo=screenshot_url,
                        caption=f"📸 نمای کلی از ریپازیتوری: {repo_path}",
                    ),
                    timeout=5.0,
                )
            except Exception:
                pass

        preview_task = track_task(_send_preview_safe(), name=f"gh_preview_{chat_id}")

        async with session.get(
            zip_url, headers=headers, allow_redirects=True, timeout=aiohttp.ClientTimeout(total=120)
        ) as resp:
            if resp.status == 200:
                max_bytes = 50 * 1024 * 1024  # محدودیت 50 مگابایت
                try:
                    downloaded_size = await stream_aiohttp_to_file(
                        resp, temp_path, chunk_size=1024 * 1024, max_bytes=max_bytes
                    )
                except FileTooLargeError:
                    await context.bot.send_message(
                        chat_id,
                        "❌ بله پشتیبانی نمیشه (حجم فایل بالای ۵۰ مگابایت است).",
                    )
                    return

                file_size_mb = downloaded_size / (1024 * 1024)
                if file_size_mb < 0.001:
                    await context.bot.send_message(
                        chat_id,
                        "❌ فایل دریافتی نامعتبر است (احتمالاً ریپازیتوری وجود ندارد یا پرایوت است).",
                    )
                else:
                    async with bounded_large_upload():
                        doc_input = await load_input_file(temp_path, filename=file_name)
                        try:
                            await context.bot.send_document(
                                chat_id=chat_id, document=doc_input, filename=file_name
                            )
                        finally:
                            del doc_input
                    await increment_gh_downloads(user_id)
            else:
                await context.bot.send_message(
                    chat_id,
                    f"❌ خطایی در دریافت فایل رخ داد. (کد خطا: {resp.status})",
                )
    except Exception as e:
        await context.bot.send_message(chat_id, "❌ خطا در پردازش یا آپلود فایل.")
        print(f"GitHub Error: {e}")
    finally:
        await remove_file_async(temp_path)
        uid = str(user_id)
        cur = _pending_gh_downloads.get(uid, 0)
        if cur <= 1:
            _pending_gh_downloads.pop(uid, None)
        else:
            _pending_gh_downloads[uid] = cur - 1


async def github_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await safe_answer_query(query)
    data = query.data or ""
    chat_id = str(query.message.chat_id)
    user_id = str(query.from_user.id)

    if data.startswith("ghdl_"):
        raw_target = data.split("ghdl_", 1)[1]
        if raw_target.startswith("tok_"):
            repo_path = _gh_repo_cache.get(raw_target[4:])
            if not repo_path:
                await query.message.reply_text("❌ نشست منقضی شده است. لطفاً دوباره جستجو کنید.")
                return
        else:
            repo_path = raw_target

        async with user_action_lock(user_id, "gh_dl", timeout_sec=10) as acquired:
            if not acquired:
                await query.message.reply_text("⏳ درخواست قبلی شما در حال ثبت است. لطفاً صبر کنید.")
                return

            vip_status, downloads_count = await asyncio.gather(
                is_vip(user_id),
                get_gh_downloads(user_id),
            )
            max_dl = get_limit("github_download", vip_status)
            pending = _pending_gh_downloads.get(user_id, 0)

            if downloads_count + pending >= max_dl:
                await query.message.reply_text(
                    "❌ محدودیت دانلود روزانه شما به اتمام رسیده است."
                )
                return

            _pending_gh_downloads[user_id] = pending + 1
            clear_state(chat_id)
            try:
                await enqueue_download(update, context, chat_id, repo_path, user_id)
            except BaseException:
                cur = _pending_gh_downloads.get(user_id, 0)
                if cur <= 1:
                    _pending_gh_downloads.pop(user_id, None)
                else:
                    _pending_gh_downloads[user_id] = cur - 1
                raise
        return

    if data.startswith("ghrel_"):
        await _handle_github_release_callback(update, context, query, data, chat_id, user_id)


# ==================== RELEASES (OPTIMIZED FOR HIGH CONCURRENCY) ====================


def _build_releases_list_markup(token: str, releases: list[dict]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for idx, rel in enumerate(releases):
        tag = rel.get("tag") or f"v{idx + 1}"
        date = rel.get("date") or ""
        n_assets = len(rel.get("assets") or [])
        label = f"🏷 {tag} ({n_assets} فایل)" + (f" • {date}" if date else "")
        rows.append([InlineKeyboardButton(label[:60], callback_data=f"ghrel_v_{token}_{idx}")])
    return InlineKeyboardMarkup(rows)


def _build_release_assets_markup(token: str, rel_idx: int, rel: dict) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for a_idx, asset in enumerate(rel.get("assets") or []):
        name = asset["name"]
        size = int(asset.get("size") or 0)
        size_str = _format_gh_size(size)
        if size > GITHUB_RELEASE_MAX_ASSET_BYTES:
            label = f"⛔ {name[:28]} ({size_str} > مجاز)"
        elif _is_apk_filename(name):
            label = f"📦 {name[:28]} → ZIP ({size_str})"
        elif size > GITHUB_RELEASE_PART_LIMIT_BYTES:
            label = f"🗂 {name[:28]} (پارت ۵۰MB • {size_str})"
        else:
            label = f"⬇️ {name[:32]} ({size_str})"
        rows.append(
            [InlineKeyboardButton(label[:64], callback_data=f"ghrel_a_{token}_{rel_idx}_{a_idx}")]
        )
    rows.append([InlineKeyboardButton("🔙 بازگشت به لیست ریلیزها", callback_data=f"ghrel_back_{token}")])
    return InlineKeyboardMarkup(rows)


async def start_github_releases_browser(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    chat_id: str,
) -> None:
    """Fetch and display latest GitHub releases with Redis caching and singleflight dedup."""
    user_id = str(update.effective_user.id)
    repo_path = _normalize_github_repo(text)
    if not repo_path:
        await update.message.reply_text(
            "❌ فرمت ریپازیتوری نامعتبر است. مثال:\n`2dust/v2rayNG` یا `https://github.com/2dust/v2rayNG`",
            parse_mode="Markdown",
        )
        return

    async with user_action_lock(user_id, "gh_rel_list", timeout_sec=15) as acquired:
        if not acquired:
            await update.message.reply_text("⏳ درخواست قبلی شما در حال انجام است. لطفاً صبر کنید.")
            return

        status_msg = await update.message.reply_text(f"⏳ در حال دریافت ریلیزهای `{repo_path}`...", parse_mode="Markdown")
        owner, repo = repo_path.split("/", 1)
        rel_hash = hashlib.md5(repo_path.lower().encode("utf-8")).hexdigest()[:16]
        url = f"https://api.github.com/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/releases?per_page=10"

        try:
            status, raw_releases = await _fetch_github_json_cached(
                f"gh:releases:{rel_hash}",
                url,
                ttl_sec=_GH_RELEASES_CACHE_TTL_SEC,
            )
        except Exception as exc:
            logger.warning("GitHub releases fetch error for %s: %s", repo_path, exc)
            await status_msg.edit_text("❌ خطا در ارتباط با سرور گیت‌هاب. لطفاً دوباره تلاش کنید.")
            return

        if status == 404:
            await status_msg.edit_text("❌ ریپازیتوری یافت نشد.")
            return
        if status == 403:
            await status_msg.edit_text("⚠️ محدودیت موقت API گیت‌هاب. لطفاً چند دقیقه بعد دوباره تلاش کنید.")
            return
        if status != 200 or not isinstance(raw_releases, list):
            await status_msg.edit_text(f"❌ خطا در دریافت ریلیزها (کد: {status}).")
            return

        compact_releases: list[dict] = []
        for r in raw_releases:
            if not isinstance(r, dict) or r.get("draft"):
                continue
            assets_out = []
            for a in (r.get("assets") or [])[:25]:
                if not isinstance(a, dict):
                    continue
                dl_url = a.get("browser_download_url")
                if not dl_url:
                    continue
                assets_out.append(
                    {
                        "id": str(a.get("id") or hashlib.md5(dl_url.encode("utf-8")).hexdigest()[:12]),
                        "name": str(a.get("name") or "asset.bin"),
                        "size": int(a.get("size") or 0),
                        "url": dl_url,
                    }
                )
            if not assets_out:
                continue
            pub = str(r.get("published_at") or "")[:10]
            compact_releases.append(
                {
                    "tag": str(r.get("tag_name") or r.get("name") or "release"),
                    "name": str(r.get("name") or r.get("tag_name") or "Release")[:80],
                    "date": pub,
                    "assets": assets_out,
                }
            )

        if not compact_releases:
            await status_msg.edit_text(
                f"❌ برای ریپازیتوری `{repo_path}` هیچ ریلیز دارای فایل (Asset) یافت نشد.",
                parse_mode="Markdown",
            )
            return

        token = uuid.uuid4().hex[:10]
        _gh_release_sessions[token] = {
            "chat_id": str(chat_id),
            "repo": repo_path,
            "releases": compact_releases,
        }

        await status_msg.edit_text(
            f"📦 **ریلیزهای `{repo_path}`:**\n"
            "نسخه مورد نظر را برای مشاهده فایل‌ها انتخاب کنید 👇\n"
            "*(فایل‌های APK به صورت خودکار درون ZIP ارسال می‌شوند)*",
            reply_markup=_build_releases_list_markup(token, compact_releases),
            parse_mode="Markdown",
        )


async def _enqueue_release_asset_download(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: str,
    user_id: str,
    repo_path: str,
    tag: str,
    asset: dict,
) -> None:
    _worker_tasks[:] = [t for t in _worker_tasks if not t.done()]
    while len(_worker_tasks) < GITHUB_WORKERS:
        _worker_tasks.append(asyncio.create_task(download_worker()))

    if download_queue.full():
        await context.bot.send_message(
            chat_id,
            "🔴 صف دانلود گیت‌هاب در حال حاضر پر است. لطفاً چند لحظه دیگر تلاش کنید.",
        )
        raise RuntimeError("GitHub queue full")

    position = download_queue.qsize()
    if position > 0:
        await context.bot.send_message(
            chat_id,
            f"⏳ فایل `{asset['name']}` در صف دانلود قرار گرفت. (نفرات قبل از شما: {position})",
            parse_mode="Markdown",
        )
    else:
        await context.bot.send_message(
            chat_id,
            f"⏳ شروع دانلود `{asset['name']}` از ریلیز `{tag}`...",
            parse_mode="Markdown",
        )

    download_queue.put_nowait(
        (process_github_release_asset, (context, chat_id, user_id, repo_path, tag, asset))
    )


async def process_github_release_asset(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: str,
    user_id: str,
    repo_path: str,
    tag: str,
    asset: dict,
) -> None:
    """
    Download and deliver a GitHub Release asset:
      - Serves instantly from Bale file_id Redis cache when available (0 bytes downloaded).
      - Wraps .apk/.apks/.xapk into ZIP (ZIP_STORED, zero CPU).
      - Splits files > 49 MB into <=49 MB ZIP parts for Bale's 50 MB limit.
      - Protects temp files with Disk Guard and cleans up everything in finally.
    """
    asset_id = str(asset["id"])
    orig_name = str(asset["name"])
    dl_url = str(asset["url"])
    fid_cache_key = f"gh_rel_fid:{asset_id}"

    tmp_dir = os.path.join(GITHUB_TEMP_DIR, f"rel_{uuid.uuid4().hex[:12]}")
    files_to_clean: list[str] = []

    try:
        # 1. Fast path: serve from Bale file_id cache (instant, zero bandwidth/SSD)
        cached_fids = await cache_get(fid_cache_key)
        if isinstance(cached_fids, list) and cached_fids:
            try:
                total_parts = len(cached_fids)
                for idx, fid in enumerate(cached_fids, 1):
                    part_note = f" (قسمت {idx}/{total_parts})" if total_parts > 1 else ""
                    await context.bot.send_document(
                        chat_id=chat_id,
                        document=fid,
                        caption=f"📦 {repo_path} • {tag}\n📄 {orig_name}{part_note}",
                    )
                await increment_gh_downloads(user_id)
                return
            except Exception as cache_err:
                logger.warning("Cached GitHub release file_id failed (%s); falling back to download", cache_err)

        # 2. Disk Guard check before downloading
        disk_ok, _free_gb = await ensure_disk_space_for_download(bot=context.bot)
        if not disk_ok:
            await context.bot.send_message(
                chat_id,
                "⚠️ فضای موقت سرور در حال پاک‌سازی است. لطفاً چند دقیقه بعد دوباره تلاش کنید.",
            )
            await log_upload_failed("github", user_id)
            return

        await asyncio.to_thread(os.makedirs, tmp_dir, exist_ok=True)
        safe_orig = re.sub(r"[^A-Za-z0-9._-]", "_", orig_name) or "asset.bin"
        raw_path = os.path.join(tmp_dir, safe_orig)
        files_to_clean.append(raw_path)

        with protect_active_paths([tmp_dir]):
            session = await get_http_session()
            async with session.get(
                dl_url,
                headers={"User-Agent": "BaleDownloaderBot/1.0"},
                timeout=aiohttp.ClientTimeout(total=180),
            ) as resp:
                if resp.status != 200:
                    await context.bot.send_message(
                        chat_id, f"❌ خطا در دانلود فایل از گیت‌هاب (کد: {resp.status})."
                    )
                    await log_upload_failed("github", user_id)
                    return

                try:
                    file_size = await stream_aiohttp_to_file(
                        resp, raw_path, max_bytes=GITHUB_RELEASE_MAX_ASSET_BYTES
                    )
                except FileTooLargeError:
                    max_mb = GITHUB_RELEASE_MAX_ASSET_BYTES // (1024 * 1024)
                    await context.bot.send_message(
                        chat_id, f"❌ حجم فایل بیشتر از سقف مجاز ({max_mb} مگابایت) است."
                    )
                    await log_upload_failed("github", user_id)
                    return

            # 3. Package according to Bale's rules: NO .apk directly, and <= 49 MB per part
            upload_paths: list[str] = []
            stem = safe_orig.rsplit(".", 1)[0] if "." in safe_orig else safe_orig

            if file_size > GITHUB_RELEASE_PART_LIMIT_BYTES:
                await context.bot.send_message(
                    chat_id,
                    "📦 حجم فایل بیش از ۵۰ مگابایت است؛ در حال تقسیم به پارت‌های ZIP (زیر ۵۰MB)...",
                )
                zip_parts, archive_basename, split_method = await asyncio.to_thread(
                    build_zip_and_split,
                    raw_path,
                    tmp_dir,
                    stem,
                    GITHUB_RELEASE_PART_LIMIT_BYTES,
                )
                upload_paths = list(zip_parts)
                files_to_clean.extend(upload_paths)
                # Free raw file (and intermediate unsplit zip if any) before slow upload
                await remove_file_async(raw_path)
                if split_method == "concat":
                    full_zip = os.path.join(tmp_dir, f"{archive_basename}.zip")
                    if full_zip not in upload_paths:
                        await remove_file_async(full_zip)
            elif _is_apk_filename(safe_orig):
                zip_path = os.path.join(tmp_dir, f"{stem}.zip")
                await asyncio.to_thread(_wrap_apk_to_zip_sync, raw_path, zip_path, safe_orig)
                await remove_file_async(raw_path)
                upload_paths = [zip_path]
                files_to_clean.append(zip_path)
            else:
                upload_paths = [raw_path]

            # 4. Upload to Bale and cache returned file_ids for 7 days
            sent_file_ids: list[str] = []
            total_parts = len(upload_paths)
            for idx, up_path in enumerate(upload_paths, 1):
                up_name = os.path.basename(up_path)
                part_note = f" (قسمت {idx}/{total_parts})" if total_parts > 1 else ""
                apk_note = " (APK داخل ZIP)" if _is_apk_filename(orig_name) else ""
                caption = f"📦 {repo_path} • {tag}\n📄 {up_name}{apk_note}{part_note}"

                async with bounded_large_upload():
                    doc_input = await load_input_file(up_path, filename=up_name)
                    try:
                        sent_msg = await context.bot.send_document(
                            chat_id=chat_id,
                            document=doc_input,
                            filename=up_name,
                            caption=caption[:1024],
                        )
                        doc_obj = getattr(sent_msg, "document", None)
                        fid = getattr(doc_obj, "file_id", None)
                        if fid:
                            sent_file_ids.append(fid)
                    finally:
                        del doc_input
                # Free each part immediately after successful upload
                await remove_file_async(up_path)

            if sent_file_ids and len(sent_file_ids) == total_parts:
                await cache_set(fid_cache_key, sent_file_ids, ttl_sec=_GH_REL_FILE_ID_CACHE_TTL_SEC)

            await increment_gh_downloads(user_id)

    except Exception as exc:
        logger.exception("GitHub release asset download failed (%s %s): %s", repo_path, orig_name, exc)
        await log_upload_failed("github", user_id)
        try:
            await context.bot.send_message(chat_id, "❌ خطا در دانلود یا ارسال فایل ریلیز. لطفاً دوباره تلاش کنید.")
        except Exception:
            pass
    finally:
        await asyncio.to_thread(shutil.rmtree, tmp_dir, True)
        uid = str(user_id)
        cur = _pending_gh_downloads.get(uid, 0)
        if cur <= 1:
            _pending_gh_downloads.pop(uid, None)
        else:
            _pending_gh_downloads[uid] = cur - 1


async def _handle_github_release_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    query,
    data: str,
    chat_id: str,
    user_id: str,
) -> None:
    if data.startswith("ghrel_back_"):
        token = data[len("ghrel_back_"):]
        sess = _gh_release_sessions.get(token)
        if not sess or str(sess.get("chat_id")) != chat_id:
            await query.edit_message_text("❌ نشست منقضی شده است. لطفاً دوباره نام ریپازیتوری را ارسال کنید.")
            return
        await query.edit_message_text(
            f"📦 **ریلیزهای `{sess['repo']}`:**\nنسخه مورد نظر را انتخاب کنید 👇",
            reply_markup=_build_releases_list_markup(token, sess["releases"]),
            parse_mode="Markdown",
        )
        return

    if data.startswith("ghrel_v_"):
        rest = data[len("ghrel_v_"):]
        token, idx_str = rest.rsplit("_", 1)
        sess = _gh_release_sessions.get(token)
        if not sess or str(sess.get("chat_id")) != chat_id:
            await query.edit_message_text("❌ نشست منقضی شده است. لطفاً دوباره نام ریپازیتوری را ارسال کنید.")
            return
        idx = int(idx_str)
        releases = sess["releases"]
        if idx < 0 or idx >= len(releases):
            return
        rel = releases[idx]
        await query.edit_message_text(
            f"🏷 **{sess['repo']} — {rel['tag']}**\n"
            f"📅 تاریخ: `{rel.get('date') or 'نامشخص'}`\n\n"
            "فایل مورد نظر برای دانلود را انتخاب کنید 👇\n"
            "*(فایل‌های APK درون ZIP و فایل‌های بالای ۵۰MB به صورت پارت‌های ZIP ارسال می‌شوند)*",
            reply_markup=_build_release_assets_markup(token, idx, rel),
            parse_mode="Markdown",
        )
        return

    if data.startswith("ghrel_a_"):
        rest = data[len("ghrel_a_"):]
        token, rel_idx_s, a_idx_s = rest.rsplit("_", 2)
        sess = _gh_release_sessions.get(token)
        if not sess or str(sess.get("chat_id")) != chat_id:
            await query.edit_message_text("❌ نشست منقضی شده است. لطفاً دوباره نام ریپازیتوری را ارسال کنید.")
            return
        rel_idx, a_idx = int(rel_idx_s), int(a_idx_s)
        releases = sess["releases"]
        if rel_idx < 0 or rel_idx >= len(releases):
            return
        rel = releases[rel_idx]
        assets = rel.get("assets") or []
        if a_idx < 0 or a_idx >= len(assets):
            return
        asset = assets[a_idx]

        if int(asset.get("size") or 0) > GITHUB_RELEASE_MAX_ASSET_BYTES:
            max_mb = GITHUB_RELEASE_MAX_ASSET_BYTES // (1024 * 1024)
            await query.message.reply_text(
                f"❌ حجم فایل `{asset['name']}` ({_format_gh_size(asset['size'])}) بیشتر از سقف مجاز ({max_mb} MB) است.",
                parse_mode="Markdown",
            )
            return

        async with user_action_lock(user_id, "gh_dl", timeout_sec=10) as acquired:
            if not acquired:
                await query.message.reply_text("⏳ درخواست قبلی شما در حال ثبت است. لطفاً صبر کنید.")
                return

            vip_status, downloads_count = await asyncio.gather(
                is_vip(user_id),
                get_gh_downloads(user_id),
            )
            max_dl = get_limit("github_download", vip_status)
            pending = _pending_gh_downloads.get(user_id, 0)

            if downloads_count + pending >= max_dl:
                await query.message.reply_text("❌ محدودیت دانلود روزانه شما به اتمام رسیده است.")
                return

            _pending_gh_downloads[user_id] = pending + 1
            try:
                await _enqueue_release_asset_download(
                    context, chat_id, user_id, sess["repo"], rel["tag"], asset
                )
            except BaseException:
                cur = _pending_gh_downloads.get(user_id, 0)
                if cur <= 1:
                    _pending_gh_downloads.pop(user_id, None)
                else:
                    _pending_gh_downloads[user_id] = cur - 1
                return
