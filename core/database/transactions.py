# core/database/transactions.py

from datetime import datetime, timedelta
from .connection import get_db
from .utils import TEHRAN_TZ, get_tehran_now_full, get_tehran_today


async def add_transaction(user_id, amount, payload, provider_charge_id):
    current_time = get_tehran_now_full()
    pool = await get_db()
    await pool.execute(
        """
        INSERT INTO transactions (user_id, amount, payload, provider_charge_id, date)
        VALUES ($1, $2, $3, $4, $5)
        """,
        str(user_id),
        int(amount),
        payload,
        provider_charge_id,
        current_time,
    )


async def get_revenue_summary() -> dict:
    """Aggregate transaction counts and revenue (stored in Rials)."""
    today = get_tehran_today()
    today_start = f"{today} 00:00:00"
    last30_start = (
        datetime.now(TEHRAN_TZ) - timedelta(days=30)
    ).strftime("%Y-%m-%d 00:00:00")
    pool = await get_db()
    row = await pool.fetchrow(
        """
        SELECT
            COUNT(*) AS total_count,
            COALESCE(SUM(amount), 0) AS total_amount,
            COUNT(*) FILTER (WHERE date >= $1) AS today_count,
            COALESCE(SUM(amount) FILTER (WHERE date >= $1), 0) AS today_amount,
            COUNT(*) FILTER (WHERE date >= $2) AS last30_count,
            COALESCE(SUM(amount) FILTER (WHERE date >= $2), 0) AS last30_amount,
            COUNT(*) FILTER (WHERE payload LIKE 'vip_charge_%') AS vip_count,
            COALESCE(SUM(amount) FILTER (WHERE payload LIKE 'vip_charge_%'), 0) AS vip_amount,
            COUNT(*) FILTER (WHERE payload LIKE 'cloud_charge_%') AS cloud_count,
            COALESCE(SUM(amount) FILTER (WHERE payload LIKE 'cloud_charge_%'), 0) AS cloud_amount
        FROM transactions
        """,
        today_start,
        last30_start,
    )
    if not row:
        return {
            "total_count": 0,
            "total_amount_rial": 0,
            "today_count": 0,
            "today_amount_rial": 0,
            "last30_count": 0,
            "last30_amount_rial": 0,
            "vip_count": 0,
            "vip_amount_rial": 0,
            "cloud_count": 0,
            "cloud_amount_rial": 0,
        }
    return {
        "total_count": int(row["total_count"] or 0),
        "total_amount_rial": int(row["total_amount"] or 0),
        "today_count": int(row["today_count"] or 0),
        "today_amount_rial": int(row["today_amount"] or 0),
        "last30_count": int(row["last30_count"] or 0),
        "last30_amount_rial": int(row["last30_amount"] or 0),
        "vip_count": int(row["vip_count"] or 0),
        "vip_amount_rial": int(row["vip_amount"] or 0),
        "cloud_count": int(row["cloud_count"] or 0),
        "cloud_amount_rial": int(row["cloud_amount"] or 0),
    }
