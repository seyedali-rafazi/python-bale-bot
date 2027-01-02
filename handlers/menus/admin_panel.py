# handlers/menus/admin_panel.py
"""Interactive Admin Panel — strictly restricted to ADMIN_ID."""

from __future__ import annotations

import asyncio
from datetime import datetime
import html
import logging
import math

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from core.admin import (
    clear_broadcast_checkpoint,
    get_broadcast_checkpoint,
    get_broadcast_status,
    is_admin_id,
    is_broadcast_running,
    is_yt_fix_running,
    resume_broadcast_job,
    start_broadcast_job,
    start_fix_yt_cache_job,
    stop_broadcast,
)
from core.database import (
    add_cloud_storage,
    add_vip_time,
    add_vip_time_to_all,
    count_blocked_users,
    count_users_by_filter,
    get_admin_user_detail,
    get_monitoring_report_data,
    get_revenue_summary,
    get_setting,
    get_total_users,
    get_total_vip_users,
    get_vip_users_page,
    give_5gb_to_existing_vips,
    reset_all_user_limits,
    reset_user_limits,
    revoke_vip,
    set_setting,
    set_vip,
    set_vip_expire_date,
)
from core.database.monitoring import ALL_SECTIONS, SECTION_LABELS
from core.database.youtube import (
    count_cache_needing_metadata,
    count_incomplete_cache_rows,
    drop_legacy_user_youtube_archive_table,
    purge_all_youtube_cache,
    purge_incomplete_youtube_cache,
)
from core.database.yt_blacklist import (
    add_blocked_word,
    add_channel_blacklist,
    list_blocked_words,
    list_channel_blacklist,
    remove_blocked_word,
    remove_channel_blacklist,
)
from core.limits import (
    DEFAULT_FREE_LIMITS,
    DEFAULT_VIP_LIMITS,
    FREE_LIMITS,
    LIMIT_LABELS,
    VIP_LIMITS,
    get_all_limits_snapshot,
    reset_dynamic_limits,
    set_dynamic_limit,
)
from core.state_manager import clear_state, set_state
from core.disk_guard import (
    ACTIVE_FILE_MIN_AGE_SEC,
    DOWNLOAD_CLEANUP_DIRS,
    cleanup_downloads_sync,
    get_disk_usage_snapshot,
)
from core.task_utils import (
    cancel_tracked_task_by_id,
    disable_drain_mode,
    enable_drain_mode,
    get_active_tasks_snapshot,
    get_drain_status,
    is_draining,
)
from handlers.ensure_membership import (
    FORCE_JOIN_SETTING_KEY,
    get_membership_circuit_status,
    reset_membership_circuit,
)
from handlers.utils import safe_answer_query
from services.hourly_monitoring import send_hourly_monitoring_report

logger = logging.getLogger(__name__)

_VIP_PAGE_SIZE = 8
_BROADCAST_FILTER_LABELS = {
    "all": "👥 همه کاربران",
    "vip": "💎 فقط کاربران VIP",
    "free": "🆓 فقط کاربران عادی",
}
_TASK_CATEGORY_LABELS = {
    "youtube": "📺 یوتیوب",
    "instagram": "📸 اینستاگرام",
    "tiktok": "🎵 تیک‌تاک",
    "twitter": "𝕏 توییتر / X",
    "reddit": "🟠 ردیت",
    "soundcloud": "🎧 ساندکلاد",
    "spotify": "🟢 اسپاتیفای",
    "github": "🐙 گیت‌هاب",
    "kaggle": "🗂 کاگل",
    "music": "🎶 موسیقی",
    "web": "🌐 وب",
    "broadcast": "📢 پیام همگانی",
    "other": "⚙️ سایر",
}


def _check_admin_update(update: Update) -> bool:
    chat = update.effective_chat
    user = update.effective_user
    if chat is None or user is None:
        return False
    return is_admin_id(chat.id) and is_admin_id(user.id)


def _format_toman(amount_rial: int) -> str:
    toman = int(amount_rial // 10)
    return f"{toman:,}"


def _format_remaining(expire_str: str | None) -> str:
    if not expire_str:
        return "نامحدود"
    try:
        expire_dt = datetime.fromisoformat(expire_str)
        delta = expire_dt - datetime.now()
        if delta.total_seconds() <= 0:
            return "منقضی‌شده"
        days = delta.days
        hours = delta.seconds // 3600
        if days >= 1:
            return f"{days} روز"
        return f"{max(1, hours)} ساعت"
    except ValueError:
        return "نامشخص"


def _format_duration(seconds: float) -> str:
    sec = int(max(0, seconds))
    if sec < 60:
        return f"{sec}s"
    mins, rem = divmod(sec, 60)
    if mins < 60:
        return f"{mins}m {rem}s"
    hours, rem_m = divmod(mins, 60)
    return f"{hours}h {rem_m}m"


async def _edit_or_send(query, text: str, reply_markup: InlineKeyboardMarkup | None = None):
    try:
        await query.edit_message_text(
            text=text,
            reply_markup=reply_markup,
            parse_mode="HTML",
        )
    except Exception as exc:
        msg = str(exc).lower()
        if "not modified" in msg:
            return
        try:
            await query.message.reply_text(
                text=text,
                reply_markup=reply_markup,
                parse_mode="HTML",
            )
        except Exception:
            logger.debug("Admin panel edit/send fallback failed: %s", exc)


def _home_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📊 آمار و تحلیل", callback_data="adm_analytics"),
                InlineKeyboardButton("🚦 صف و دانلود زنده", callback_data="adm_queue"),
            ],
            [
                InlineKeyboardButton("💎 لیست کاربران VIP", callback_data="adm_vips_1"),
                InlineKeyboardButton("📢 پیام همگانی", callback_data="adm_bcast"),
            ],
            [
                InlineKeyboardButton("👤 اطلاعات کاربر", callback_data="adm_userinfo"),
                InlineKeyboardButton("💬 پیام به کاربر", callback_data="adm_dm_ask"),
            ],
            [
                InlineKeyboardButton("⭐ مدیریت VIP", callback_data="adm_vip_tools"),
                InlineKeyboardButton("☁️ فضای ابری", callback_data="adm_cloud_tools"),
            ],
            [
                InlineKeyboardButton("🔒 محدودیت و یوتیوب", callback_data="adm_limits_tools"),
                InlineKeyboardButton("🎬 کش و فیلتر یوتیوب", callback_data="adm_yt_tools"),
            ],
            [
                InlineKeyboardButton("📄 گزارش مانیتورینگ", callback_data="adm_monitor"),
                InlineKeyboardButton("🔄 بروزرسانی پنل", callback_data="adm_home"),
            ],
        ]
    )


def _back_home_row(extra: list[InlineKeyboardButton] | None = None) -> list[InlineKeyboardButton]:
    row = list(extra) if extra else []
    row.append(InlineKeyboardButton("🔙 بازگشت به پنل مدیریت", callback_data="adm_home"))
    return row


async def _render_home(query) -> None:
    total_users, vip_users, blocked_users, yt_enabled, fj_enabled = await asyncio.gather(
        get_total_users(),
        get_total_vip_users(),
        count_blocked_users(),
        get_setting("youtube_enabled", "1"),
        get_setting(FORCE_JOIN_SETTING_KEY, "1"),
    )
    snap = get_active_tasks_snapshot(limit=5)
    disk = get_disk_usage_snapshot()
    bcast = get_broadcast_status()
    cb = get_membership_circuit_status()
    yt_badge = "فعال ✅" if yt_enabled != "0" else "غیرفعال ❌"
    fj_badge = "فعال ✅" if fj_enabled != "0" else "غیرفعال ❌"
    if fj_enabled != "0" and cb["open"]:
        fj_badge += f" (بایپس اختلال {cb['remaining_sec']}s ⚡)"
    bcast_badge = (
        f"در حال ارسال ({bcast['processed']:,}/{bcast['total']:,})"
        if bcast["running"]
        else "آماده"
    )

    drain_line = (
        f"🚧 حالت آماده ری‌استارت (Drain): <b>فعال (در انتظار اتمام {snap['total']} کار)</b>\n"
        if is_draining()
        else ""
    )

    text = (
        "🛠 <b>پنل مدیریت ربات</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"👥 کل: <b>{total_users:,}</b> | 💎 VIP: <b>{vip_users:,}</b> | 🚫 بلاک: <b>{blocked_users:,}</b>\n"
        f"📺 دانلودر یوتیوب: <b>{yt_badge}</b>\n"
        f"📢 عضویت اجباری کانال: <b>{fj_badge}</b>\n"
        f"{drain_line}"
        f"💾 فضای SSD آزاد: <b>{disk['free_gb']:.1f} / {disk['total_gb']:.1f} GB</b> ({disk['used_pct']:.0f}% پر)\n"
        f"⚙️ کارهای زنده در صف: <b>{snap['total']}</b> "
        f"(آپلود حجیم: {snap['upload_slots_in_use']}/{snap['upload_slots_max']})\n"
        f"📢 ارسال همگانی: <b>{bcast_badge}</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "لطفاً بخش مورد نظر را انتخاب کنید:"
    )
    await _edit_or_send(query, text, _home_keyboard())


async def _render_analytics(query) -> None:
    total_users, vip_users, blocked_users, mon_data, rev, yt_enabled = await asyncio.gather(
        get_total_users(),
        get_total_vip_users(),
        count_blocked_users(),
        get_monitoring_report_data(),
        get_revenue_summary(),
        get_setting("youtube_enabled", "1"),
    )
    normal_users = max(0, total_users - vip_users)
    reachable_users = max(0, total_users - blocked_users)
    blocked_pct = (blocked_users / total_users * 100.0) if total_users > 0 else 0.0
    day_ok = mon_data["today_section_counts"]
    day_fail = mon_data["today_section_fails"]

    total_today = mon_data["today_responses"] + mon_data["today_failures"]
    success_rate = (
        (mon_data["today_responses"] / total_today * 100.0) if total_today > 0 else 100.0
    )

    # Top active sections today
    active_sections = []
    for sec in ALL_SECTIONS:
        ok = day_ok.get(sec, 0)
        fail = day_fail.get(sec, 0)
        if ok or fail:
            active_sections.append((ok + fail, sec, ok, fail))
    active_sections.sort(reverse=True)

    sec_lines = []
    for _, sec, ok, fail in active_sections[:12]:
        label = SECTION_LABELS.get(sec, sec)
        sec_lines.append(f"  • {label}: ✅ {ok} | ❌ {fail}")
    if not sec_lines:
        sec_lines.append("  — هنوز فعالیتی امروز ثبت نشده")

    yt_badge = "فعال ✅" if yt_enabled != "0" else "غیرفعال ❌"
    snap = get_active_tasks_snapshot(limit=3)

    text = (
        "📊 <b>گزارش تحلیلی ربات</b>\n"
        f"📅 تاریخ: <code>{html.escape(mon_data['report_date'])}</code>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "👥 <b>کاربران:</b>\n"
        f"  • کل: <b>{total_users:,}</b> | 💎 VIP: <b>{vip_users:,}</b> | 🆓 عادی: <b>{normal_users:,}</b>\n"
        f"  • 🚫 بلاک‌شده: <b>{blocked_users:,}</b> ({blocked_pct:.1f}%) | قابل ارسال: <b>{reachable_users:,}</b>\n"
        f"  • فعال امروز: <b>{mon_data['today_active_users']:,}</b> نفر\n"
        f"  • فعال ساعت قبل: <b>{mon_data['hour_active_users']:,}</b> نفر\n\n"
        "💰 <b>درآمد (تراکنش‌های ثبت‌شده):</b>\n"
        f"  • امروز ({rev['today_count']} تراکنش): <b>{_format_toman(rev['today_amount_rial'])}</b> تومان\n"
        f"  • ۳۰ روز اخیر ({rev['last30d_count']}): <b>{_format_toman(rev['last30d_amount_rial'])}</b> تومان\n"
        f"  • کل ({rev['total_count']}): <b>{_format_toman(rev['total_amount_rial'])}</b> تومان\n"
        f"  • تفکیک: VIP ({rev['vip_count']}) = {_format_toman(rev['vip_amount_rial'])} ت | "
        f"ابری ({rev['cloud_count']}) = {_format_toman(rev['cloud_amount_rial'])} ت\n\n"
        f"📈 <b>عملکرد امروز</b> (نرخ موفقیت: <b>{success_rate:.1f}%</b>)\n"
        f"  • کل امروز: ✅ {mon_data['today_responses']} | ❌ {mon_data['today_failures']}\n"
        f"  • ساعت قبل ({html.escape(mon_data['hour_label'])}): "
        f"✅ {mon_data['hour_responses']} | ❌ {mon_data['hour_failures']}\n"
        + "\n".join(sec_lines)
        + "\n\n"
        f"⚙️ وضعیت یوتیوب: <b>{yt_badge}</b> | تسک‌های فعال: <b>{snap['total']}</b>"
    )
    markup = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔄 بروزرسانی آمار", callback_data="adm_analytics"),
                InlineKeyboardButton("📄 ارسال گزارش کامل", callback_data="adm_monitor"),
            ],
            _back_home_row(),
        ]
    )
    await _edit_or_send(query, text, markup)


async def _render_queue(query) -> None:
    snap = get_active_tasks_snapshot(limit=10)
    bcast = get_broadcast_status()
    yt_fix_active = is_yt_fix_running()

    cat_lines = []
    for cat, count in sorted(snap["by_category"].items(), key=lambda x: -x[1]):
        cat_lines.append(f"  • {_TASK_CATEGORY_LABELS.get(cat, cat)}: <b>{count}</b>")
    if not cat_lines:
        cat_lines.append("  — هیچ دانلود/تسک پس‌زمینه‌ای در حال اجرا نیست")

    task_lines = []
    cancel_rows: list[list[InlineKeyboardButton]] = []
    for item in snap["tasks"][:6]:
        short_name = html.escape(item["name"][:32])
        task_lines.append(
            f"  • <code>{short_name}</code> — ⏱ {_format_duration(item['elapsed_sec'])}"
        )
        if item["id"]:
            cancel_rows.append(
                [
                    InlineKeyboardButton(
                        f"🛑 لغو: {item['name'][:22]} ({_format_duration(item['elapsed_sec'])})",
                        callback_data=f"adm_qcancel_{item['id']}",
                    )
                ]
            )

    bcast_text = (
        f"در حال اجرا ({bcast['processed']:,}/{bcast['total']:,} | "
        f"✅ {bcast.get('sent', bcast['success']):,} | 🚫 {bcast.get('blocked', 0):,} | "
        f"⏳429: {bcast.get('rate_limited', 0)} | ❌ {bcast.get('other_fail', 0)} | "
        f"⚡ {bcast.get('current_rps', 0):.1f}/s)"
        if bcast["running"]
        else "بیکار"
    )

    text = (
        "🚦 <b>صف کارها و وضعیت دانلود زنده</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"📦 کل تسک‌های فعال: <b>{snap['total']}</b>\n"
        f"⬆️ اسلات آپلود فایل حجیم: <b>{snap['upload_slots_in_use']} / {snap['upload_slots_max']}</b> "
        f"(آزاد: {snap['upload_slots_available']})\n"
        f"📢 ارسال همگانی: <b>{bcast_text}</b>\n"
        f"🎬 بروزرسانی کش یوتیوب: <b>{'در حال اجرا' if yt_fix_active else 'بیکار'}</b>\n\n"
        "📂 <b>تفکیک دسته‌بندی:</b>\n"
        + "\n".join(cat_lines)
        + ("\n\n⏱ <b>طولانی‌ترین تسک‌های در حال اجرا:</b>\n" + "\n".join(task_lines) if task_lines else "")
    )

    rows: list[list[InlineKeyboardButton]] = []
    if bcast["running"]:
        rows.append([InlineKeyboardButton("🛑 توقف ارسال همگانی", callback_data="adm_bcast_stop")])
    rows.extend(cancel_rows)
    rows.append(
        [
            InlineKeyboardButton("🔄 بروزرسانی زنده", callback_data="adm_queue"),
            InlineKeyboardButton("🔙 پنل مدیریت", callback_data="adm_home"),
        ]
    )
    await _edit_or_send(query, text, InlineKeyboardMarkup(rows))


async def _render_vip_list(query, page: int = 1) -> None:
    items, total = await get_vip_users_page(page=page, page_size=_VIP_PAGE_SIZE)
    total_pages = max(1, math.ceil(total / _VIP_PAGE_SIZE))
    safe_page = max(1, min(page, total_pages))
    if safe_page != page:
        items, total = await get_vip_users_page(page=safe_page, page_size=_VIP_PAGE_SIZE)

    lines = [
        f"💎 <b>لیست کاربران VIP فعال</b> ({total} نفر)",
        f"📄 صفحه {safe_page} از {total_pages}",
        "━━━━━━━━━━━━━━━━━━",
    ]
    rows: list[list[InlineKeyboardButton]] = []

    if not items:
        lines.append("📭 در حال حاضر هیچ کاربر VIP فعالی ثبت نشده است.")
    else:
        for idx, item in enumerate(items, start=(safe_page - 1) * _VIP_PAGE_SIZE + 1):
            uid = item["user_id"]
            uname = f"@{item['username']}" if item["username"] else "بدون یوزرنیم"
            rem = _format_remaining(item["vip_expire_date"])
            lines.append(
                f"{idx}. <code>{uid}</code> | {html.escape(uname)} | ⏳ {rem}"
            )
            btn_label = f"💎 {item['username'] or uid} • {rem}"
            rows.append(
                [InlineKeyboardButton(btn_label[:40], callback_data=f"adm_uview_{uid}")]
            )

        nav = []
        if safe_page > 1:
            nav.append(InlineKeyboardButton("⬅️ قبلی", callback_data=f"adm_vips_{safe_page - 1}"))
        nav.append(InlineKeyboardButton(f"{safe_page}/{total_pages}", callback_data=f"adm_vips_{safe_page}"))
        if safe_page < total_pages:
            nav.append(InlineKeyboardButton("➡️ بعدی", callback_data=f"adm_vips_{safe_page + 1}"))
        rows.append(nav)

    lines.append("\nبرای تمدید، حذف از VIP یا ارسال پیام، روی کاربر کلیک کنید:")
    rows.append(_back_home_row())
    await _edit_or_send(query, "\n".join(lines), InlineKeyboardMarkup(rows))


async def _build_user_card(user_id: str) -> tuple[str, InlineKeyboardMarkup | None]:
    detail = await get_admin_user_detail(user_id)
    if not detail:
        return (
            f"❌ کاربر با شناسه <code>{html.escape(str(user_id))}</code> در دیتابیس یافت نشد.",
            InlineKeyboardMarkup([_back_home_row()]),
        )

    uid = detail["user_id"]
    uname = f"@{detail['username']}" if detail["username"] else "تعیین نشده"
    is_vip_active = detail["is_vip"] == 1
    vip_badge = "💎 ویژه (VIP)" if is_vip_active else "🆓 عادی"
    expire_raw = detail["vip_expire_date"]
    if is_vip_active:
        rem = _format_remaining(expire_raw)
        expire_line = f"{html.escape(expire_raw[:19].replace('T', ' '))} ({rem})" if expire_raw else "نامحدود"
    else:
        expire_line = "ندارد"

    u = detail["usage"]
    used_mb = round(detail["cloud_used_mb"], 1)
    total_mb = round(detail["cloud_total_mb"], 1)

    text = (
        f"👤 <b>پروفایل مدیریتی کاربر</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"🆔 شناسه: <code>{uid}</code>\n"
        f"👤 یوزرنیم: {html.escape(uname)}\n"
        f"⭐ وضعیت: <b>{vip_badge}</b>\n"
        f"📅 انقضای VIP: {expire_line}\n"
        f"📆 عضویت: {html.escape(str(detail['join_date'] or 'نامشخص'))}\n"
        f"☁️ فضای ابری: <b>{used_mb} / {total_mb} MB</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "📊 <b>مصرف امروز:</b>\n"
        f"• یوتیوب: {u['youtube']} | آرشیو: {u['yt_archive']} | موسیقی: {u['music']}\n"
        f"• اینستا: {u['instagram']} | تیک‌تاک: {u['tiktok']} | پینترست: {u['pinterest']}\n"
        f"• توییتر: {u['twitter']} | ردیت: {u['reddit']} | ساندکلاد: {u['soundcloud']}\n"
        f"• اسپاتیفای: {u['spotify']} | گیت‌هاب: {u['github']} | تلگرام: {u['telegram']}\n"
        f"• کاگل: {u['kaggle']} | وب: {u['web_search']} | هوش مصنوعی: {u['ai_chat']}"
    )

    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton("➕ تمدید 7 روز", callback_data=f"adm_vext_{uid}_7"),
            InlineKeyboardButton("➕ تمدید 30 روز", callback_data=f"adm_vext_{uid}_30"),
        ],
        [
            InlineKeyboardButton("📆 تمدید دلخواه", callback_data=f"adm_vextc_{uid}"),
            InlineKeyboardButton(
                "❌ حذف از VIP" if is_vip_active else "🌟 فعال‌سازی VIP (30 روز)",
                callback_data=f"adm_vrev_{uid}" if is_vip_active else f"adm_vact_{uid}",
            ),
        ],
        [
            InlineKeyboardButton("💬 ارسال پیام", callback_data=f"adm_udm_{uid}"),
            InlineKeyboardButton("🔄 ریست محدودیت", callback_data=f"adm_urst_{uid}"),
        ],
        [
            InlineKeyboardButton("☁️ افزودن حجم ابری", callback_data=f"adm_ucld_{uid}"),
            InlineKeyboardButton("💎 لیست VIP", callback_data="adm_vips_1"),
        ],
        _back_home_row(),
    ]
    return text, InlineKeyboardMarkup(rows)


async def _render_broadcast_menu(query) -> None:
    bcast = get_broadcast_status()
    if bcast["running"]:
        flt_label = _BROADCAST_FILTER_LABELS.get(bcast["target_filter"], bcast["target_filter"])
        text = (
            "📢 <b>ارسال همگانی در حال اجراست</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"🎯 مخاطبان: {flt_label}\n"
            f"📨 پیشرفت: <b>{bcast['processed']:,} / {bcast['total']:,}</b>\n"
            f"⚡ سرعت تطبیقی فعلی: <b>{bcast.get('current_rps', 0):.1f} پیام/ثانیه</b>\n"
            f"✅ موفق: <b>{bcast.get('sent', bcast['success']):,}</b>\n"
            f"🚫 بلاک‌شده / دیلیت‌اکانت: <b>{bcast.get('blocked', 0):,}</b>\n"
            f"⏳ محدودیت سرعت (429): <b>{bcast.get('rate_limited', 0):,}</b>\n"
            f"❌ سایر خطاها: <b>{bcast.get('other_fail', 0):,}</b>"
        )
        markup = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("🛑 توقف و ذخیره چک‌پوینت", callback_data="adm_bcast_stop")],
                [InlineKeyboardButton("🔄 بروزرسانی وضعیت", callback_data="adm_bcast")],
                _back_home_row(),
            ]
        )
        await _edit_or_send(query, text, markup)
        return

    total_all, total_vip, total_free, blocked_total, cp = await asyncio.gather(
        count_users_by_filter("all", exclude_blocked=True),
        count_users_by_filter("vip", exclude_blocked=True),
        count_users_by_filter("free", exclude_blocked=True),
        count_blocked_users(),
        get_broadcast_checkpoint(),
    )
    cp_block = ""
    rows: list[list[InlineKeyboardButton]] = []
    if cp:
        cp_flt = _BROADCAST_FILTER_LABELS.get(cp.get("target_filter", "all"), "همه کاربران")
        cp_done = int(cp.get("processed", 0))
        cp_total = int(cp.get("total", 0))
        cp_block = (
            "\n\n⏸ <b>یک ارسال نیمه‌تمام ذخیره شده است:</b>\n"
            f"• گروه: {cp_flt}\n"
            f"• پیشرفت: <b>{cp_done:,} / {cp_total:,}</b> "
            f"(✅ {int(cp.get('sent', 0)):,} | 🚫 {int(cp.get('blocked', 0)):,})\n"
            "می‌توانید از همان‌جا (بدون پیام تکراری) ادامه دهید:"
        )
        rows.append(
            [
                InlineKeyboardButton(
                    f"▶️ ادامه ارسال قبلی ({cp_done:,}/{cp_total:,})",
                    callback_data="adm_bcast_resume",
                ),
            ]
        )
        rows.append([InlineKeyboardButton("🗑 حذف چک‌پوینت قبلی", callback_data="adm_bcast_clrcp")])

    rows.append([InlineKeyboardButton(f"👥 همه کاربران ({total_all:,})", callback_data="adm_bcast_t_all")])
    rows.append(
        [
            InlineKeyboardButton(f"💎 فقط VIP ({total_vip:,})", callback_data="adm_bcast_t_vip"),
            InlineKeyboardButton(f"🆓 فقط عادی ({total_free:,})", callback_data="adm_bcast_t_free"),
        ]
    )
    rows.append(_back_home_row())

    text = (
        "📢 <b>ارسال پیام همگانی (بهینه برای 20K+)</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "تعداد کاربران <b>قابل ارسال</b> (بلاک‌شده‌ها خودکار رد می‌شوند):\n"
        f"• همه کاربران: <b>{total_all:,}</b> نفر\n"
        f"• فقط کاربران VIP: <b>{total_vip:,}</b> نفر\n"
        f"• فقط کاربران عادی: <b>{total_free:,}</b> نفر\n"
        f"• 🚫 بلاک‌شده‌های شناسایی‌شده: <b>{blocked_total:,}</b> نفر\n\n"
        "پس از وارد کردن متن، پیش‌نمایش نمایش داده می‌شود و با تایید شما ارسال آغاز می‌شود."
        f"{cp_block}"
    )
    await _edit_or_send(query, text, InlineKeyboardMarkup(rows))


async def _render_vip_tools(query) -> None:
    vip_users = await get_total_vip_users()
    text = (
        "⭐ <b>مدیریت اشتراک VIP</b>\n"
        f"کاربران VIP فعال فعلی: <b>{vip_users:,}</b> نفر\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "عملیات مورد نظر را انتخاب کنید:"
    )
    markup = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("💎 مشاهده و مدیریت لیست VIP", callback_data="adm_vips_1")],
            [
                InlineKeyboardButton("⚙️ تنظیم وضعیت (/setvip)", callback_data="adm_setvip_ask"),
                InlineKeyboardButton("📅 تنظیم انقضا (/setexpire)", callback_data="adm_setexp_ask"),
            ],
            [InlineKeyboardButton("🎁 افزودن روز به همه VIPها (/addvipall)", callback_data="adm_addvipall_ask")],
            _back_home_row(),
        ]
    )
    await _edit_or_send(query, text, markup)


async def _render_cloud_tools(query) -> None:
    text = (
        "☁️ <b>مدیریت فضای ابری</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "عملیات مورد نظر را انتخاب کنید:"
    )
    markup = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("➕ افزودن حجم به کاربر (/addcloud)", callback_data="adm_addcloud_ask")],
            [InlineKeyboardButton("🎁 هدیه 5GB به VIPهای قدیمی (/give5gbvips)", callback_data="adm_give5gb_ask")],
            _back_home_row(),
        ]
    )
    await _edit_or_send(query, text, markup)


async def _render_limits_tools(query) -> None:
    yt_enabled, fj_enabled = await asyncio.gather(
        get_setting("youtube_enabled", "1"),
        get_setting(FORCE_JOIN_SETTING_KEY, "1"),
    )
    cb = get_membership_circuit_status()
    drain = get_drain_status()
    yt_label = "فعال ✅ (کلیک برای غیرفعال‌سازی)" if yt_enabled != "0" else "غیرفعال ❌ (کلیک برای فعال‌سازی)"
    fj_label = "فعال ✅ (کلیک برای غیرفعال‌سازی)" if fj_enabled != "0" else "غیرفعال ❌ (کلیک برای فعال‌سازی)"
    drain_label = (
        f"فعال 🚧 (کار زنده: {drain['in_flight']} — کلیک برای لغو)"
        if drain["draining"]
        else "غیرفعال (کلیک برای آماده ری‌استارت)"
    )
    cb_line = (
        f"\n⚡ مدار اختلال بله: <b>باز ({cb['remaining_sec']} ثانیه)</b>"
        if cb["open"]
        else ""
    )
    text = (
        "🔒 <b>محدودیت‌ها، یوتیوب و عضویت اجباری</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"📺 دانلودر یوتیوب: <b>{'فعال ✅' if yt_enabled != '0' else 'غیرفعال ❌'}</b>\n"
        f"📢 عضویت اجباری کانال: <b>{'فعال ✅' if fj_enabled != '0' else 'غیرفعال ❌'}</b>\n"
        f"🚧 حالت آماده ری‌استارت (Drain): <b>{'فعال 🚧' if drain['draining'] else 'غیرفعال ✅'}</b>"
        f"{cb_line}"
    )
    markup = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🎛 تنظیم لیمیت بخش‌ها (رایگان / VIP)", callback_data="adm_dyn_limits")],
            [InlineKeyboardButton(f"📺 یوتیوب: {yt_label}", callback_data="adm_toggle_yt")],
            [InlineKeyboardButton(f"📢 عضویت اجباری: {fj_label}", callback_data="adm_toggle_force_join")],
            [InlineKeyboardButton(f"🚧 Drain: {drain_label}", callback_data="adm_toggle_drain")],
            [InlineKeyboardButton("🧹 پاک‌سازی ایمن فایل‌های موقت SSD", callback_data="adm_clean_disk")],
            [InlineKeyboardButton("🔄 ریست محدودیت یک کاربر (/resetuser)", callback_data="adm_resetuser_ask")],
            [InlineKeyboardButton("♻️ ریست محدودیت همه کاربران (/resetlimits)", callback_data="adm_resetall_ask")],
            _back_home_row(),
        ]
    )
    await _edit_or_send(query, text, markup)


async def _render_dynamic_limits_menu(query) -> None:
    items = get_all_limits_snapshot()
    lines = [
        "🎛 <b>تنظیم پویا لیمیت بخش‌ها (رایگان / VIP)</b>",
        "━━━━━━━━━━━━━━━━━━",
        "برای تغییر سقف هر بخش (مثلاً صفر کردن یوتیوب رایگان) روی آن کلیک کنید:",
        "",
    ]
    rows: list[list[InlineKeyboardButton]] = []
    pair: list[InlineKeyboardButton] = []
    for it in items:
        mark = " ✏️" if it["modified"] else ""
        lines.append(
            f"• {it['label']}: 🆓 <b>{it['free']}</b> | 💎 <b>{it['vip']}</b>{mark}"
        )
        pair.append(
            InlineKeyboardButton(
                f"{it['label']} ({it['free']}/{it['vip']})",
                callback_data=f"adm_lim_edit_{it['key']}",
            )
        )
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)

    rows.append(
        [InlineKeyboardButton("♻️ بازگردانی همه به پیش‌فرض", callback_data="adm_lim_reset_all")]
    )
    rows.append(
        [
            InlineKeyboardButton("🔙 محدودیت‌ها", callback_data="adm_limits_tools"),
            InlineKeyboardButton("🏠 پنل مدیریت", callback_data="adm_home"),
        ]
    )
    await _edit_or_send(query, "\n".join(lines), InlineKeyboardMarkup(rows))


async def _render_single_limit_editor(query, key: str) -> None:
    if key not in DEFAULT_FREE_LIMITS:
        await _render_dynamic_limits_menu(query)
        return
    label = LIMIT_LABELS.get(key, key)
    cur_f = FREE_LIMITS[key]
    cur_v = VIP_LIMITS[key]
    def_f = DEFAULT_FREE_LIMITS[key]
    def_v = DEFAULT_VIP_LIMITS[key]
    text = (
        f"🎛 <b>تنظیم لیمیت {label}</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"🆓 رایگان فعلی: <b>{cur_f}</b> (پیش‌فرض: {def_f})\n"
        f"💎 VIP فعلی: <b>{cur_v}</b> (پیش‌فرض: {def_v})\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "مقدار <b>0</b> باعث غیرفعال شدن این بخش برای آن سطح کاربری می‌شود."
    )
    markup = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🆓 رایگان = 0 (خاموش)", callback_data=f"adm_lim_set_free_{key}_0"),
                InlineKeyboardButton(f"🆓 پیش‌فرض ({def_f})", callback_data=f"adm_lim_set_free_{key}_{def_f}"),
            ],
            [
                InlineKeyboardButton("🆓 رایگان -1", callback_data=f"adm_lim_step_free_{key}_-1"),
                InlineKeyboardButton("🆓 رایگان +1", callback_data=f"adm_lim_step_free_{key}_1"),
                InlineKeyboardButton("✏️ عدد دلخواه رایگان", callback_data=f"adm_lim_ask_free_{key}"),
            ],
            [
                InlineKeyboardButton("💎 VIP = 0 (خاموش)", callback_data=f"adm_lim_set_vip_{key}_0"),
                InlineKeyboardButton(f"💎 پیش‌فرض ({def_v})", callback_data=f"adm_lim_set_vip_{key}_{def_v}"),
            ],
            [
                InlineKeyboardButton("💎 VIP -5", callback_data=f"adm_lim_step_vip_{key}_-5"),
                InlineKeyboardButton("💎 VIP +5", callback_data=f"adm_lim_step_vip_{key}_5"),
                InlineKeyboardButton("✏️ عدد دلخواه VIP", callback_data=f"adm_lim_ask_vip_{key}"),
            ],
            [
                InlineKeyboardButton("🔙 لیست لیمیت‌ها", callback_data="adm_dyn_limits"),
                InlineKeyboardButton("🏠 پنل مدیریت", callback_data="adm_home"),
            ],
        ]
    )
    await _edit_or_send(query, text, markup)


async def _render_yt_tools(query) -> None:
    pending_fix, incomplete = await asyncio.gather(
        count_cache_needing_metadata(),
        count_incomplete_cache_rows(),
    )
    text = (
        "🎬 <b>کش و فیلتر یوتیوب</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"• نیازمند بروزرسانی متادیتا: <b>{pending_fix}</b>\n"
        f"• ردیف‌های ناقص کش: <b>{incomplete}</b>\n"
        f"• وضعیت آپدیت خودکار: <b>{'در حال اجرا' if is_yt_fix_running() else 'بیکار'}</b>"
    )
    markup = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🛠 تعمیر کش (/fixytcache)", callback_data="adm_fixyt_menu"),
                InlineKeyboardButton("🧹 پاکسازی ناقص", callback_data="adm_cleanyt_inc"),
            ],
            [InlineKeyboardButton("🗑 پاکسازی کل کش یوتیوب", callback_data="adm_cleanyt_all_ask")],
            [
                InlineKeyboardButton("🚫 بلک‌لیست کانال", callback_data="adm_bl_menu"),
                InlineKeyboardButton("🔤 کلمات ممنوع", callback_data="adm_bw_menu"),
            ],
            _back_home_row(),
        ]
    )
    await _edit_or_send(query, text, markup)


async def _render_blacklist_menu(query) -> None:
    text = (
        "🚫 <b>بلک‌لیست کانال یوتیوب</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "معادل دستور <code>/channelblacklist</code>:"
    )
    markup = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📋 نمایش لیست", callback_data="adm_bl_list")],
            [
                InlineKeyboardButton("➕ افزودن کانال", callback_data="adm_bl_add"),
                InlineKeyboardButton("➖ حذف کانال", callback_data="adm_bl_rem"),
            ],
            [InlineKeyboardButton("🔙 کش و فیلتر یوتیوب", callback_data="adm_yt_tools")],
        ]
    )
    await _edit_or_send(query, text, markup)


async def _render_blockword_menu(query) -> None:
    text = (
        "🔤 <b>کلمات ممنوع جستجو</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "معادل دستور <code>/blockword</code>:"
    )
    markup = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📋 نمایش لیست", callback_data="adm_bw_list")],
            [
                InlineKeyboardButton("➕ افزودن کلمه", callback_data="adm_bw_add"),
                InlineKeyboardButton("➖ حذف کلمه", callback_data="adm_bw_rem"),
            ],
            [InlineKeyboardButton("🔙 کش و فیلتر یوتیوب", callback_data="adm_yt_tools")],
        ]
    )
    await _edit_or_send(query, text, markup)


async def handle_admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return

    # Strict access control — non-admins get zero access and zero info leak.
    if not _check_admin_update(update):
        await safe_answer_query(query, text="⛔ دسترسی غیرمجاز.", show_alert=True)
        return

    data = (query.data or "").strip()
    admin_chat_id = str(update.effective_chat.id)

    await safe_answer_query(query)

    # Clear pending prompt when navigating menus
    if data in (
        "adm_home",
        "adm_analytics",
        "adm_queue",
        "adm_bcast",
        "adm_vip_tools",
        "adm_cloud_tools",
        "adm_limits_tools",
        "adm_yt_tools",
        "adm_bl_menu",
        "adm_bw_menu",
    ):
        clear_state(admin_chat_id)

    if data == "adm_home":
        await _render_home(query)
        return

    if data == "adm_analytics":
        await _render_analytics(query)
        return

    if data == "adm_queue":
        await _render_queue(query)
        return

    if data.startswith("adm_qcancel_"):
        seq_str = data.split("adm_qcancel_", 1)[1]
        if seq_str.isdigit():
            ok = cancel_tracked_task_by_id(int(seq_str))
            if ok:
                await query.message.reply_text("🛑 درخواست لغو تسک ارسال شد.")
            else:
                await query.message.reply_text("ℹ️ این تسک قبلاً به پایان رسیده است.")
        await _render_queue(query)
        return

    # VIP list pagination
    if data.startswith("adm_vips_"):
        page_str = data.split("adm_vips_", 1)[1]
        page = int(page_str) if page_str.isdigit() else 1
        await _render_vip_list(query, page=page)
        return

    # User detail card
    if data.startswith("adm_uview_"):
        uid = data.split("adm_uview_", 1)[1].strip()
        text, markup = await _build_user_card(uid)
        await _edit_or_send(query, text, markup)
        return

    # Quick extend VIP (+7 / +30)
    if data.startswith("adm_vext_"):
        parts = data.split("_")
        if len(parts) == 4 and parts[3].isdigit():
            uid = parts[2]
            days = int(parts[3])
            await add_vip_time(uid, days)
            try:
                await context.bot.send_message(
                    chat_id=uid,
                    text=f"💎 اشتراک ویژه (VIP) شما به مدت {days} روز توسط مدیریت تمدید شد!",
                )
            except Exception:
                pass
            await query.message.reply_text(
                f"✅ اشتراک کاربر <code>{html.escape(uid)}</code> به مدت <b>{days} روز</b> تمدید شد.",
                parse_mode="HTML",
            )
            text, markup = await _build_user_card(uid)
            await _edit_or_send(query, text, markup)
        return

    # Custom extend VIP prompt
    if data.startswith("adm_vextc_"):
        uid = data.split("adm_vextc_", 1)[1].strip()
        set_state(admin_chat_id, "waiting_adm_vext_days", target_uid=uid)
        await _edit_or_send(
            query,
            f"📆 تعداد روز برای تمدید اشتراک کاربر <code>{html.escape(uid)}</code> را ارسال کنید:\n"
            "(برای لغو، عدد <code>0</code> یا «لغو» را ارسال کنید.)",
            InlineKeyboardMarkup(
                [[InlineKeyboardButton("🔙 بازگشت به کاربر", callback_data=f"adm_uview_{uid}")]]
            ),
        )
        return

    # Activate VIP (+30 days) for non-VIP user from card
    if data.startswith("adm_vact_"):
        uid = data.split("adm_vact_", 1)[1].strip()
        await add_vip_time(uid, 30)
        try:
            await context.bot.send_message(
                chat_id=uid,
                text="🌟 اشتراک ویژه (VIP) شما به مدت 30 روز توسط مدیریت فعال شد!",
            )
        except Exception:
            pass
        await query.message.reply_text(
            f"✅ کاربر <code>{html.escape(uid)}</code> به مدت 30 روز VIP شد.",
            parse_mode="HTML",
        )
        text, markup = await _build_user_card(uid)
        await _edit_or_send(query, text, markup)
        return

    # Revoke VIP confirmation
    if data.startswith("adm_vrev_") and not data.startswith("adm_vrevok_"):
        uid = data.split("adm_vrev_", 1)[1].strip()
        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("✅ بله، حذف از VIP", callback_data=f"adm_vrevok_{uid}"),
                    InlineKeyboardButton("❌ انصراف", callback_data=f"adm_uview_{uid}"),
                ]
            ]
        )
        await _edit_or_send(
            query,
            f"⚠️ آیا از حذف اشتراک VIP کاربر <code>{html.escape(uid)}</code> مطمئن هستید؟",
            markup,
        )
        return

    if data.startswith("adm_vrevok_"):
        uid = data.split("adm_vrevok_", 1)[1].strip()
        await revoke_vip(uid)
        await query.message.reply_text(
            f"✅ کاربر <code>{html.escape(uid)}</code> از VIP خارج شد.",
            parse_mode="HTML",
        )
        text, markup = await _build_user_card(uid)
        await _edit_or_send(query, text, markup)
        return

    # Direct message from user card
    if data.startswith("adm_udm_"):
        uid = data.split("adm_udm_", 1)[1].strip()
        set_state(admin_chat_id, "waiting_adm_dm_text", target_uid=uid)
        await _edit_or_send(
            query,
            f"💬 متن پیام برای ارسال به کاربر <code>{html.escape(uid)}</code> را بفرستید:\n"
            "(برای لغو، «لغو» را ارسال کنید.)",
            InlineKeyboardMarkup(
                [[InlineKeyboardButton("🔙 بازگشت به کاربر", callback_data=f"adm_uview_{uid}")]]
            ),
        )
        return

    # Reset single user limits from card
    if data.startswith("adm_urst_"):
        uid = data.split("adm_urst_", 1)[1].strip()
        await reset_user_limits(uid)
        await query.message.reply_text(
            f"✅ محدودیت‌های روزانه کاربر <code>{html.escape(uid)}</code> ریست شد.",
            parse_mode="HTML",
        )
        text, markup = await _build_user_card(uid)
        await _edit_or_send(query, text, markup)
        return

    # Add cloud storage from user card
    if data.startswith("adm_ucld_"):
        uid = data.split("adm_ucld_", 1)[1].strip()
        set_state(admin_chat_id, "waiting_adm_addcloud_mb", target_uid=uid)
        await _edit_or_send(
            query,
            f"☁️ حجم ابری مورد نظر (به مگابایت) برای افزودن به کاربر <code>{html.escape(uid)}</code> را بفرستید:\n"
            "مثال: <code>5000</code>",
            InlineKeyboardMarkup(
                [[InlineKeyboardButton("🔙 بازگشت به کاربر", callback_data=f"adm_uview_{uid}")]]
            ),
        )
        return

    # Broadcast flow
    if data == "adm_bcast":
        await _render_broadcast_menu(query)
        return

    if data.startswith("adm_bcast_t_"):
        flt = data.split("adm_bcast_t_", 1)[1].strip()
        if flt not in ("all", "vip", "free"):
            flt = "all"
        cnt = await count_users_by_filter(flt)
        set_state(admin_chat_id, "waiting_adm_bcast_text", bcast_filter=flt)
        await _edit_or_send(
            query,
            f"📢 <b>ارسال همگانی — {_BROADCAST_FILTER_LABELS[flt]}</b>\n"
            f"تعداد مخاطبان: <b>{cnt:,}</b> نفر\n\n"
            "لطفاً متن پیام همگانی را ارسال کنید:\n"
            "(برای انصراف، «لغو» را ارسال کنید.)",
            InlineKeyboardMarkup([[InlineKeyboardButton("🔙 بازگشت", callback_data="adm_bcast")]]),
        )
        return

    if data == "adm_bcast_send":
        pending = context.user_data.pop("adm_bcast_pending", None)
        if not pending:
            await _render_broadcast_menu(query)
            return
        ok, err, total = await start_broadcast_job(
            bot=context.bot,
            admin_chat_id=admin_chat_id,
            message_text=pending["text"],
            target_filter=pending["filter"],
        )
        if not ok:
            await _edit_or_send(query, err, InlineKeyboardMarkup([_back_home_row()]))
            return
        await _edit_or_send(
            query,
            f"⏳ ارسال همگانی در پس‌زمینه آغاز شد!\n"
            f"🎯 مخاطبان: {_BROADCAST_FILTER_LABELS.get(pending['filter'], pending['filter'])}\n"
            f"👥 تعداد: <b>{total:,}</b> نفر\n\n"
            "گزارش پایان کار برایتان ارسال خواهد شد.",
            InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("🚦 مشاهده صف زنده", callback_data="adm_queue")],
                    [InlineKeyboardButton("🛑 توقف ارسال", callback_data="adm_bcast_stop")],
                    _back_home_row(),
                ]
            ),
        )
        return

    if data == "adm_bcast_cancel":
        context.user_data.pop("adm_bcast_pending", None)
        clear_state(admin_chat_id)
        await _render_broadcast_menu(query)
        return

    if data == "adm_bcast_stop":
        if is_broadcast_running():
            await stop_broadcast()
            await query.message.reply_text("🛑 عملیات ارسال همگانی متوقف و چک‌پوینت ذخیره شد.")
        else:
            await query.message.reply_text("ℹ️ ارسال همگانی فعالی وجود ندارد.")
        await _render_broadcast_menu(query)
        return

    if data == "adm_bcast_resume":
        ok, err, remaining = await resume_broadcast_job(context.bot, admin_chat_id)
        if not ok:
            await _edit_or_send(query, err, InlineKeyboardMarkup([_back_home_row()]))
            return
        await _edit_or_send(
            query,
            f"▶️ ادامه ارسال همگانی از چک‌پوینت آغاز شد!\n"
            f"👥 باقی‌مانده تقریبی: <b>{remaining:,}</b> نفر",
            InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("🚦 مشاهده صف زنده", callback_data="adm_queue")],
                    [InlineKeyboardButton("🛑 توقف و ذخیره چک‌پوینت", callback_data="adm_bcast_stop")],
                    _back_home_row(),
                ]
            ),
        )
        return

    if data == "adm_bcast_clrcp":
        await clear_broadcast_checkpoint()
        await query.message.reply_text("🗑 چک‌پوینت قبلی پاک شد.")
        await _render_broadcast_menu(query)
        return

    # User lookup & standalone DM
    if data == "adm_userinfo":
        set_state(admin_chat_id, "waiting_adm_userinfo")
        await _edit_or_send(
            query,
            "👤 شناسه عددی کاربر (<code>user_id</code>) را ارسال کنید:",
            InlineKeyboardMarkup([_back_home_row()]),
        )
        return

    if data == "adm_dm_ask":
        set_state(admin_chat_id, "waiting_adm_dm_uid")
        await _edit_or_send(
            query,
            "💬 شناسه عددی کاربر مقصد را ارسال کنید:",
            InlineKeyboardMarkup([_back_home_row()]),
        )
        return

    # VIP tools
    if data == "adm_vip_tools":
        await _render_vip_tools(query)
        return

    if data == "adm_setvip_ask":
        set_state(admin_chat_id, "waiting_adm_setvip")
        await _edit_or_send(
            query,
            "⚙️ شناسه کاربر و وضعیت را با فاصله ارسال کنید:\n"
            "مثال برای فعال‌سازی: <code>123456789 1</code>\n"
            "مثال برای غیرفعال‌سازی: <code>123456789 0</code>",
            InlineKeyboardMarkup([[InlineKeyboardButton("🔙 مدیریت VIP", callback_data="adm_vip_tools")]]),
        )
        return

    if data == "adm_setexp_ask":
        set_state(admin_chat_id, "waiting_adm_setexpire")
        await _edit_or_send(
            query,
            "📅 شناسه کاربر و تعداد روز انقضا از امروز را با فاصله ارسال کنید:\n"
            "مثال: <code>123456789 30</code>",
            InlineKeyboardMarkup([[InlineKeyboardButton("🔙 مدیریت VIP", callback_data="adm_vip_tools")]]),
        )
        return

    if data == "adm_addvipall_ask":
        set_state(admin_chat_id, "waiting_adm_addvipall")
        await _edit_or_send(
            query,
            "🎁 چند روز به اشتراک همه کاربران VIP فعال اضافه شود؟\n"
            "مثال: <code>5</code>",
            InlineKeyboardMarkup([[InlineKeyboardButton("🔙 مدیریت VIP", callback_data="adm_vip_tools")]]),
        )
        return

    if data.startswith("adm_addvipall_ok_"):
        days_str = data.split("adm_addvipall_ok_", 1)[1]
        if days_str.isdigit() and int(days_str) > 0:
            days = int(days_str)
            updated = await add_vip_time_to_all(days)
            await _edit_or_send(
                query,
                f"✅ با موفقیت <b>{days} روز</b> به اشتراک <b>{updated}</b> کاربر VIP اضافه شد.",
                InlineKeyboardMarkup([[InlineKeyboardButton("🔙 مدیریت VIP", callback_data="adm_vip_tools")]]),
            )
        return

    # Cloud tools
    if data == "adm_cloud_tools":
        await _render_cloud_tools(query)
        return

    if data == "adm_addcloud_ask":
        set_state(admin_chat_id, "waiting_adm_addcloud")
        await _edit_or_send(
            query,
            "➕ شناسه کاربر و حجم (به مگابایت) را با فاصله ارسال کنید:\n"
            "مثال: <code>123456789 5000</code>",
            InlineKeyboardMarkup([[InlineKeyboardButton("🔙 فضای ابری", callback_data="adm_cloud_tools")]]),
        )
        return

    if data == "adm_give5gb_ask":
        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("✅ بله، اعمال شود", callback_data="adm_give5gb_ok"),
                    InlineKeyboardButton("❌ انصراف", callback_data="adm_cloud_tools"),
                ]
            ]
        )
        await _edit_or_send(
            query,
            "⚠️ آیا مطمئن هستید که ۵۰۰۰ مگابایت به کاربران VIP قدیمی بدون حجم اضافه شود؟",
            markup,
        )
        return

    if data == "adm_give5gb_ok":
        await _edit_or_send(query, "⏳ در حال بررسی و اعمال حجم ابری...")
        try:
            await give_5gb_to_existing_vips()
            await _edit_or_send(
                query,
                "✅ ۵۰۰۰ مگابایت فضای ابری به کاربران VIP قدیمی که حجم نداشتند اضافه شد.",
                InlineKeyboardMarkup([[InlineKeyboardButton("🔙 فضای ابری", callback_data="adm_cloud_tools")]]),
            )
        except Exception as exc:
            await _edit_or_send(
                query,
                f"❌ خطا:\n<code>{html.escape(str(exc))}</code>",
                InlineKeyboardMarkup([[InlineKeyboardButton("🔙 فضای ابری", callback_data="adm_cloud_tools")]]),
            )
        return

    # Limits & YouTube toggle
    if data == "adm_limits_tools":
        await _render_limits_tools(query)
        return

    if data == "adm_dyn_limits":
        clear_state(admin_chat_id)
        await _render_dynamic_limits_menu(query)
        return

    if data == "adm_lim_reset_all":
        await reset_dynamic_limits()
        await _render_dynamic_limits_menu(query)
        return

    if data.startswith("adm_lim_edit_"):
        key = data[len("adm_lim_edit_"):]
        await _render_single_limit_editor(query, key)
        return

    if data.startswith("adm_lim_set_"):
        rest = data[len("adm_lim_set_"):]
        # format: <tier>_<key>_<val>
        tier, rem = rest.split("_", 1)
        key, val_str = rem.rsplit("_", 1)
        await set_dynamic_limit(tier, key, int(val_str))
        await _render_single_limit_editor(query, key)
        return

    if data.startswith("adm_lim_step_"):
        rest = data[len("adm_lim_step_"):]
        tier, rem = rest.split("_", 1)
        key, delta_str = rem.rsplit("_", 1)
        cur = VIP_LIMITS[key] if tier == "vip" else FREE_LIMITS[key]
        await set_dynamic_limit(tier, key, max(0, cur + int(delta_str)))
        await _render_single_limit_editor(query, key)
        return

    if data.startswith("adm_lim_ask_"):
        rest = data[len("adm_lim_ask_"):]
        tier, key = rest.split("_", 1)
        set_state(admin_chat_id, "waiting_adm_setlimit", tier=tier, key=key)
        tier_label = "رایگان 🆓" if tier == "free" else "VIP 💎"
        label = LIMIT_LABELS.get(key, key)
        await _edit_or_send(
            query,
            f"✏️ عدد جدید برای <b>{label}</b> ({tier_label}) را ارسال کنید (۰ برای غیرفعال کردن):",
            InlineKeyboardMarkup(
                [[InlineKeyboardButton("🔙 بازگشت", callback_data=f"adm_lim_edit_{key}")]]
            ),
        )
        return

    if data == "adm_toggle_yt":
        cur = await get_setting("youtube_enabled", "1")
        new_val = "0" if cur == "1" else "1"
        await set_setting("youtube_enabled", new_val)
        await _render_limits_tools(query)
        return

    if data == "adm_toggle_force_join":
        cur = str(await get_setting(FORCE_JOIN_SETTING_KEY, "1")).strip()
        new_val = "0" if cur != "0" else "1"
        await set_setting(FORCE_JOIN_SETTING_KEY, new_val)
        if new_val == "1":
            reset_membership_circuit()
        await _render_limits_tools(query)
        return

    if data == "adm_toggle_drain":
        if is_draining():
            disable_drain_mode()
        else:
            enable_drain_mode(bot=context.bot, notify_chat_id=admin_chat_id)
        await _render_limits_tools(query)
        return

    if data == "adm_clean_disk":
        scanned, deleted, errors, freed_bytes, skipped_active = await asyncio.to_thread(
            cleanup_downloads_sync,
            DOWNLOAD_CLEANUP_DIRS,
            ACTIVE_FILE_MIN_AGE_SEC,
            protect_active=True,
        )
        disk = get_disk_usage_snapshot()
        freed_mb = freed_bytes / (1024 * 1024)
        await _edit_or_send(
            query,
            (
                "🧹 <b>پاک‌سازی ایمن SSD انجام شد</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"🗑 حذف‌شده: <b>{deleted}</b> فایل (<b>{freed_mb:.1f} MB</b> آزاد شد)\n"
                f"🛡 محافظت‌شده (در حال اجرا): <b>{skipped_active}</b> فایل\n"
                f"📂 بررسی‌شده: {scanned} | خطا: {errors}\n"
                f"💾 فضای آزاد SSD: <b>{disk['free_gb']:.2f} / {disk['total_gb']:.1f} GB</b>"
            ),
            InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("🔙 محدودیت‌ها", callback_data="adm_limits_tools")],
                    _back_home_row(),
                ]
            ),
        )
        return

    if data == "adm_resetuser_ask":
        set_state(admin_chat_id, "waiting_adm_resetuser")
        await _edit_or_send(
            query,
            "🔄 شناسه عددی کاربری که محدودیت‌هایش ریست شود را ارسال کنید:",
            InlineKeyboardMarkup([[InlineKeyboardButton("🔙 محدودیت‌ها", callback_data="adm_limits_tools")]]),
        )
        return

    if data == "adm_resetall_ask":
        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("✅ بله، همه ریست شوند", callback_data="adm_resetall_ok"),
                    InlineKeyboardButton("❌ انصراف", callback_data="adm_limits_tools"),
                ]
            ]
        )
        await _edit_or_send(
            query,
            "⚠️ آیا مطمئن هستید که محدودیت‌های <b>همه کاربران</b> ریست شود؟",
            markup,
        )
        return

    if data == "adm_resetall_ok":
        await reset_all_user_limits()
        await _edit_or_send(
            query,
            "✅ محدودیت‌های تمامی کاربران با موفقیت ریست شد.",
            InlineKeyboardMarkup([[InlineKeyboardButton("🔙 محدودیت‌ها", callback_data="adm_limits_tools")]]),
        )
        return

    # YouTube cache & moderation tools
    if data == "adm_yt_tools":
        await _render_yt_tools(query)
        return

    if data == "adm_fixyt_menu":
        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("۵۰۰ مورد", callback_data="adm_fixyt_500"),
                    InlineKeyboardButton("۱۰۰۰ مورد", callback_data="adm_fixyt_1000"),
                ],
                [InlineKeyboardButton("🔢 تعداد دلخواه", callback_data="adm_fixyt_custom")],
                [InlineKeyboardButton("🔙 کش و فیلتر یوتیوب", callback_data="adm_yt_tools")],
            ]
        )
        await _edit_or_send(
            query,
            "🛠 تعداد آیتم‌های کش یوتیوب برای بروزرسانی متادیتا در پس‌زمینه را انتخاب کنید:",
            markup,
        )
        return

    if data in ("adm_fixyt_500", "adm_fixyt_1000"):
        limit = 500 if data == "adm_fixyt_500" else 1000
        ok, err, pending = await start_fix_yt_cache_job(context.bot, admin_chat_id, limit)
        msg = (
            f"⏳ بروزرسانی کش یوتیوب در پس‌زمینه آغاز شد (در صف: <b>{pending}</b>، سقف این اجرا: <b>{limit}</b>)."
            if ok
            else err
        )
        await _edit_or_send(
            query,
            msg,
            InlineKeyboardMarkup([[InlineKeyboardButton("🔙 کش و فیلتر یوتیوب", callback_data="adm_yt_tools")]]),
        )
        return

    if data == "adm_fixyt_custom":
        set_state(admin_chat_id, "waiting_adm_fixyt_limit")
        await _edit_or_send(
            query,
            "🔢 حداکثر تعداد آیتم برای بروزرسانی را بفرستید (مثلاً <code>2000</code>):",
            InlineKeyboardMarkup([[InlineKeyboardButton("🔙 بازگشت", callback_data="adm_fixyt_menu")]]),
        )
        return

    if data == "adm_cleanyt_inc":
        await drop_legacy_user_youtube_archive_table()
        removed = await purge_incomplete_youtube_cache()
        left = await count_incomplete_cache_rows() if removed > 0 else 0
        await _edit_or_send(
            query,
            f"✅ پاکسازی ردیف‌های ناقص کش انجام شد.\n• حذف شده: <b>{removed}</b>\n• باقی‌مانده: <b>{left}</b>",
            InlineKeyboardMarkup([[InlineKeyboardButton("🔙 کش و فیلتر یوتیوب", callback_data="adm_yt_tools")]]),
        )
        return

    if data == "adm_cleanyt_all_ask":
        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🗑 بله، کل کش پاک شود", callback_data="adm_cleanyt_all_ok"),
                    InlineKeyboardButton("❌ انصراف", callback_data="adm_yt_tools"),
                ]
            ]
        )
        await _edit_or_send(
            query,
            "🚨 <b>هشدار:</b> آیا مطمئن هستید که <b>تمام کش یوتیوب</b> به صورت کامل پاک شود؟ این کار غیرقابل بازگشت است.",
            markup,
        )
        return

    if data == "adm_cleanyt_all_ok":
        total = await purge_all_youtube_cache()
        await drop_legacy_user_youtube_archive_table()
        await _edit_or_send(
            query,
            f"✅ کل کش یوتیوب پاک شد.\n• حذف شده: <b>{total}</b>",
            InlineKeyboardMarkup([[InlineKeyboardButton("🔙 کش و فیلتر یوتیوب", callback_data="adm_yt_tools")]]),
        )
        return

    if data == "adm_bl_menu":
        await _render_blacklist_menu(query)
        return

    if data == "adm_bl_list":
        rows_bl = await list_channel_blacklist(limit=81)
        if not rows_bl:
            body = "📭 بلک‌لیست کانال خالی است."
        else:
            items = [f"• <code>{html.escape(r['display_name'])}</code>" for r in rows_bl[:80]]
            extra = "\n... و موارد بیشتر" if len(rows_bl) > 80 else ""
            body = "🚫 <b>کانال‌های بلک‌لیست:</b>\n" + "\n".join(items) + extra
        await _edit_or_send(
            query,
            body,
            InlineKeyboardMarkup([[InlineKeyboardButton("🔙 بلک‌لیست کانال", callback_data="adm_bl_menu")]]),
        )
        return

    if data == "adm_bl_add":
        set_state(admin_chat_id, "waiting_adm_bl_add")
        await _edit_or_send(
            query,
            "➕ نام کانال یوتیوب برای افزودن به بلک‌لیست را ارسال کنید:",
            InlineKeyboardMarkup([[InlineKeyboardButton("🔙 بلک‌لیست کانال", callback_data="adm_bl_menu")]]),
        )
        return

    if data == "adm_bl_rem":
        set_state(admin_chat_id, "waiting_adm_bl_rem")
        await _edit_or_send(
            query,
            "➖ نام کانال یوتیوب برای حذف از بلک‌لیست را ارسال کنید:",
            InlineKeyboardMarkup([[InlineKeyboardButton("🔙 بلک‌لیست کانال", callback_data="adm_bl_menu")]]),
        )
        return

    if data == "adm_bw_menu":
        await _render_blockword_menu(query)
        return

    if data == "adm_bw_list":
        rows_bw = await list_blocked_words(limit=81)
        if not rows_bw:
            body = "📭 لیست کلمات ممنوع خالی است."
        else:
            items = [f"• <code>{html.escape(r['word'])}</code>" for r in rows_bw[:80]]
            extra = "\n... و موارد بیشتر" if len(rows_bw) > 80 else ""
            body = "🔤 <b>کلمات ممنوع:</b>\n" + "\n".join(items) + extra
        await _edit_or_send(
            query,
            body,
            InlineKeyboardMarkup([[InlineKeyboardButton("🔙 کلمات ممنوع", callback_data="adm_bw_menu")]]),
        )
        return

    if data == "adm_bw_add":
        set_state(admin_chat_id, "waiting_adm_bw_add")
        await _edit_or_send(
            query,
            "➕ کلمه ممنوع (حداقل ۲ حرف) را ارسال کنید:",
            InlineKeyboardMarkup([[InlineKeyboardButton("🔙 کلمات ممنوع", callback_data="adm_bw_menu")]]),
        )
        return

    if data == "adm_bw_rem":
        set_state(admin_chat_id, "waiting_adm_bw_rem")
        await _edit_or_send(
            query,
            "➖ کلمه ممنوع برای حذف را ارسال کنید:",
            InlineKeyboardMarkup([[InlineKeyboardButton("🔙 کلمات ممنوع", callback_data="adm_bw_menu")]]),
        )
        return

    if data == "adm_monitor":
        await query.message.reply_text("⏳ در حال تهیه و ارسال گزارش مانیتورینگ...")
        try:
            await send_hourly_monitoring_report(context, also_send_to=admin_chat_id)
            await query.message.reply_text("✅ گزارش مانیتورینگ تهیه و ارسال شد.")
        except Exception:
            logger.exception("Admin panel monitor report failed")
            await query.message.reply_text("❌ خطا در تهیه گزارش مانیتورینگ.")
        return


async def handle_admin_state(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    step: str,
    text: str,
    chat_id: str,
    state_data: dict,
):
    """Handle interactive text prompts started from the admin panel."""
    if not _check_admin_update(update):
        clear_state(chat_id)
        return

    back_kb = InlineKeyboardMarkup([_back_home_row()])

    if step == "waiting_adm_userinfo":
        uid = text.strip()
        clear_state(chat_id)
        body, markup = await _build_user_card(uid)
        await update.message.reply_text(body, reply_markup=markup, parse_mode="HTML")
        return

    if step == "waiting_adm_dm_uid":
        uid = text.strip()
        if not uid.isdigit():
            await update.message.reply_text("❌ شناسه کاربر باید عددی باشد. دوباره ارسال کنید:")
            return
        set_state(chat_id, "waiting_adm_dm_text", target_uid=uid)
        await update.message.reply_text(
            f"💬 متن پیام برای ارسال به کاربر <code>{uid}</code> را بفرستید:",
            reply_markup=back_kb,
            parse_mode="HTML",
        )
        return

    if step == "waiting_adm_dm_text":
        target_uid = str(state_data.get("target_uid") or "").strip()
        clear_state(chat_id)
        if not target_uid:
            await update.message.reply_text("❌ کاربر مقصد نامشخص است.", reply_markup=back_kb)
            return
        try:
            await context.bot.send_message(
                chat_id=target_uid,
                text=f"📩 پیام از طرف پشتیبانی ربات:\n\n{text}",
            )
            await update.message.reply_text(
                f"✅ پیام با موفقیت به کاربر <code>{html.escape(target_uid)}</code> ارسال شد.",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [InlineKeyboardButton("👤 مشاهده کاربر", callback_data=f"adm_uview_{target_uid}")],
                        _back_home_row(),
                    ]
                ),
                parse_mode="HTML",
            )
        except Exception as exc:
            await update.message.reply_text(
                f"❌ ارسال پیام ناموفق بود:\n<code>{html.escape(str(exc))}</code>",
                reply_markup=back_kb,
                parse_mode="HTML",
            )
        return

    if step == "waiting_adm_vext_days":
        target_uid = str(state_data.get("target_uid") or "").strip()
        if not text.strip().isdigit() or int(text.strip()) < 1:
            await update.message.reply_text("❌ لطفاً یک عدد صحیح بزرگ‌تر از صفر وارد کنید:")
            return
        days = int(text.strip())
        clear_state(chat_id)
        await add_vip_time(target_uid, days)
        try:
            await context.bot.send_message(
                chat_id=target_uid,
                text=f"💎 اشتراک ویژه (VIP) شما به مدت {days} روز توسط مدیریت تمدید شد!",
            )
        except Exception:
            pass
        await update.message.reply_text(
            f"✅ اشتراک کاربر <code>{html.escape(target_uid)}</code> به مدت <b>{days} روز</b> تمدید شد.",
            parse_mode="HTML",
        )
        body, markup = await _build_user_card(target_uid)
        await update.message.reply_text(body, reply_markup=markup, parse_mode="HTML")
        return

    if step == "waiting_adm_addcloud_mb":
        target_uid = str(state_data.get("target_uid") or "").strip()
        if not text.strip().isdigit() or int(text.strip()) < 1:
            await update.message.reply_text("❌ لطفاً یک عدد صحیح (مگابایت) وارد کنید:")
            return
        size_mb = int(text.strip())
        clear_state(chat_id)
        updated = await add_cloud_storage(target_uid, size_mb)
        if not updated:
            await update.message.reply_text("❌ کاربر یافت نشد.", reply_markup=back_kb)
            return
        await update.message.reply_text(
            f"✅ <b>{size_mb} MB</b> به فضای ابری کاربر <code>{html.escape(target_uid)}</code> اضافه شد.\n"
            f"حجم کل جدید: <b>{updated.get('total_mb') or 0} MB</b>",
            reply_markup=InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("👤 مشاهده کاربر", callback_data=f"adm_uview_{target_uid}")],
                    _back_home_row(),
                ]
            ),
            parse_mode="HTML",
        )
        return

    if step == "waiting_adm_bcast_text":
        flt = str(state_data.get("bcast_filter") or "all").lower()
        if flt not in ("all", "vip", "free"):
            flt = "all"
        clear_state(chat_id)
        cnt = await count_users_by_filter(flt)
        context.user_data["adm_bcast_pending"] = {"filter": flt, "text": text}
        preview = html.escape(text[:2500])
        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        f"✅ تایید و ارسال ({cnt:,} نفر)",
                        callback_data="adm_bcast_send",
                    )
                ],
                [InlineKeyboardButton("❌ انصراف", callback_data="adm_bcast_cancel")],
            ]
        )
        await update.message.reply_text(
            f"📝 <b>پیش‌نمایش پیام همگانی</b>\n"
            f"🎯 مخاطبان: {_BROADCAST_FILTER_LABELS[flt]} ({cnt:,} نفر)\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"{preview}\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "آیا پیام ارسال شود؟",
            reply_markup=markup,
            parse_mode="HTML",
        )
        return

    if step == "waiting_adm_setvip":
        parts = text.split()
        if len(parts) < 2 or parts[1] not in ("0", "1"):
            await update.message.reply_text("❌ فرمت اشتباه است. مثال: <code>123456789 1</code>", parse_mode="HTML")
            return
        uid, status = parts[0], int(parts[1])
        clear_state(chat_id)
        await set_vip(uid, status)
        st = "VIP شد 🌟" if status == 1 else "از VIP خارج شد ❌"
        await update.message.reply_text(
            f"✅ کاربر <code>{html.escape(uid)}</code> {st}",
            reply_markup=InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("👤 مشاهده کاربر", callback_data=f"adm_uview_{uid}")],
                    _back_home_row(),
                ]
            ),
            parse_mode="HTML",
        )
        return

    if step == "waiting_adm_setexpire":
        parts = text.split()
        if len(parts) < 2 or not parts[1].isdigit() or int(parts[1]) < 1:
            await update.message.reply_text("❌ فرمت اشتباه است. مثال: <code>123456789 30</code>", parse_mode="HTML")
            return
        uid, days = parts[0], int(parts[1])
        clear_state(chat_id)
        ok, exp_dt = await set_vip_expire_date(uid, days)
        if ok and exp_dt:
            await update.message.reply_text(
                f"✅ کاربر <code>{html.escape(uid)}</code> برای <b>{days} روز</b> VIP شد.\n"
                f"انقضا: <code>{exp_dt.strftime('%Y-%m-%d %H:%M:%S')}</code>",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [InlineKeyboardButton("👤 مشاهده کاربر", callback_data=f"adm_uview_{uid}")],
                        _back_home_row(),
                    ]
                ),
                parse_mode="HTML",
            )
        else:
            await update.message.reply_text("❌ خطا در تنظیم انقضا.", reply_markup=back_kb)
        return

    if step == "waiting_adm_addvipall":
        if not text.strip().isdigit() or int(text.strip()) < 1:
            await update.message.reply_text("❌ لطفاً یک عدد صحیح بزرگ‌تر از صفر وارد کنید:")
            return
        days = int(text.strip())
        clear_state(chat_id)
        vip_cnt = await get_total_vip_users()
        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        f"✅ تایید (+{days} روز برای {vip_cnt} نفر)",
                        callback_data=f"adm_addvipall_ok_{days}",
                    ),
                    InlineKeyboardButton("❌ انصراف", callback_data="adm_vip_tools"),
                ]
            ]
        )
        await update.message.reply_text(
            f"⚠️ آیا مطمئن هستید که <b>{days} روز</b> به اشتراک تمام کاربران VIP فعال ({vip_cnt} نفر) اضافه شود؟",
            reply_markup=markup,
            parse_mode="HTML",
        )
        return

    if step == "waiting_adm_addcloud":
        parts = text.split()
        if len(parts) < 2 or not parts[1].isdigit() or int(parts[1]) < 1:
            await update.message.reply_text("❌ فرمت اشتباه است. مثال: <code>123456789 5000</code>", parse_mode="HTML")
            return
        uid, size_mb = parts[0], int(parts[1])
        clear_state(chat_id)
        updated = await add_cloud_storage(uid, size_mb)
        if not updated:
            await update.message.reply_text("❌ کاربر یافت نشد.", reply_markup=back_kb)
            return
        await update.message.reply_text(
            f"✅ <b>{size_mb} MB</b> به کاربر <code>{html.escape(uid)}</code> اضافه شد.\n"
            f"حجم کل جدید: <b>{updated.get('total_mb') or 0} MB</b>",
            reply_markup=back_kb,
            parse_mode="HTML",
        )
        return

    if step == "waiting_adm_setlimit":
        tier = state_data.get("tier", "free")
        key = state_data.get("key", "")
        try:
            val = int(text.strip())
            if val < 0:
                raise ValueError("negative")
        except ValueError:
            await update.message.reply_text("❌ لطفاً یک عدد صحیح ۰ یا بزرگ‌تر وارد کنید.")
            return
        clear_state(chat_id)
        saved = await set_dynamic_limit(tier, key, val)
        tier_label = "رایگان 🆓" if tier == "free" else "VIP 💎"
        label = LIMIT_LABELS.get(key, key)
        await update.message.reply_text(
            f"✅ محدودیت <b>{html.escape(label)}</b> برای کاربران <b>{tier_label}</b> روی <b>{saved}</b> تنظیم شد.",
            reply_markup=InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("🎛 بازگشت به بخش", callback_data=f"adm_lim_edit_{key}")],
                    [InlineKeyboardButton("📋 لیست همه لیمیت‌ها", callback_data="adm_dyn_limits")],
                ]
            ),
            parse_mode="HTML",
        )
        return

    if step == "waiting_adm_resetuser":
        uid = text.strip()
        clear_state(chat_id)
        await reset_user_limits(uid)
        await update.message.reply_text(
            f"✅ محدودیت‌های کاربر <code>{html.escape(uid)}</code> با موفقیت ریست شد.",
            reply_markup=InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("👤 مشاهده کاربر", callback_data=f"adm_uview_{uid}")],
                    _back_home_row(),
                ]
            ),
            parse_mode="HTML",
        )
        return

    if step == "waiting_adm_fixyt_limit":
        if not text.strip().isdigit() or int(text.strip()) < 1:
            await update.message.reply_text("❌ لطفاً یک عدد صحیح بزرگ‌تر از صفر وارد کنید:")
            return
        limit = int(text.strip())
        clear_state(chat_id)
        ok, err, pending = await start_fix_yt_cache_job(context.bot, chat_id, limit)
        msg = (
            f"⏳ بروزرسانی کش یوتیوب آغاز شد (در صف: <b>{pending}</b>، سقف: <b>{limit}</b>)."
            if ok
            else err
        )
        await update.message.reply_text(msg, reply_markup=back_kb, parse_mode="HTML")
        return

    if step == "waiting_adm_bl_add":
        clear_state(chat_id)
        ok = await add_channel_blacklist(text.strip())
        await update.message.reply_text(
            f"✅ کانال <code>{html.escape(text.strip())}</code> به بلک‌لیست اضافه شد."
            if ok
            else "❌ نام کانال نامعتبر است.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 بلک‌لیست کانال", callback_data="adm_bl_menu")]]),
            parse_mode="HTML",
        )
        return

    if step == "waiting_adm_bl_rem":
        clear_state(chat_id)
        ok = await remove_channel_blacklist(text.strip())
        await update.message.reply_text(
            "✅ کانال از بلک‌لیست حذف شد." if ok else "❌ در بلک‌لیست نبود.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 بلک‌لیست کانال", callback_data="adm_bl_menu")]]),
            parse_mode="HTML",
        )
        return

    if step == "waiting_adm_bw_add":
        clear_state(chat_id)
        ok = await add_blocked_word(text.strip())
        await update.message.reply_text(
            "✅ کلمه به لیست ممنوع اضافه شد." if ok else "❌ کلمه نامعتبر است (حداقل ۲ حرف).",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 کلمات ممنوع", callback_data="adm_bw_menu")]]),
            parse_mode="HTML",
        )
        return

    if step == "waiting_adm_bw_rem":
        clear_state(chat_id)
        ok = await remove_blocked_word(text.strip())
        await update.message.reply_text(
            "✅ کلمه حذف شد." if ok else "❌ در لیست نبود.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 کلمات ممنوع", callback_data="adm_bw_menu")]]),
            parse_mode="HTML",
        )
        return
