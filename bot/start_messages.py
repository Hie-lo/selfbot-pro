"""
پیام خوش‌آمدگویی شخصی‌سازی‌شده و وفاداری‌محور برای کاربران ثبت‌نام‌شده در `/start` و بازگشت به منوی اصلی (Phase 15).

• بدون نیاز به هوش مصنوعی (۰ توکن، بدون هیچ نوشتن در دیتابیس)
• زمان‌بندی دقیق بر اساس ساعت تهران (`TEHRAN_TZ`)
• استخراج ایمن نام با حذف کاراکترهای کنترلی، برش <= ۲۴ کاراکتر و escape کامل HTML
"""

from __future__ import annotations

import html
import logging
import math
import random
import unicodedata
from datetime import datetime, timezone
from typing import Any

from config import ADMIN_TELEGRAM_ID
from core import client_manager
from core.reminder_parser import TEHRAN_TZ
from database import db

logger = logging.getLogger("bot.start_messages")

_MAX_NAME_CHARS = 24
_DEFAULT_NAME = "رفیق"

_FALLBACK_TIERS: tuple[dict[str, Any], ...] = tuple(
    {
        "slug": slug,
        "title_fa": title_fa,
        "sort_order": sort_order,
        "min_points": min_points,
        "token_reward": token_reward,
    }
    for slug, title_fa, sort_order, min_points, token_reward in db.DEFAULT_LOYALTY_TIERS
)

_BIDI_CONTROL_CHARS: frozenset[str] = frozenset(
    {
        "\u200b",
        "\u200c",
        "\u200d",
        "\u200e",
        "\u200f",
        "\u202a",
        "\u202b",
        "\u202c",
        "\u202d",
        "\u202e",
        "\u2066",
        "\u2067",
        "\u2068",
        "\u2069",
        "\ufeff",
    }
)

SEGMENT_COPY_POOLS: dict[str, tuple[str, ...]] = {
    "admin": (
        "همه‌چی تحت کنترله؛ Xp آماده‌ست، بگو چی تغییر بدیم.",
        "سیستم سر پاست و آمارها ردیفن؛ کنترل پنل در اختیاره.",
    ),
    "vip_expiring": (
        "اشتراکت رو به پایانه؛ قبل از اینکه محدودیت‌ها برگردن، از منوی پایین یه چک بکن.",
        "فقط چند روز از اشتراکت مونده؛ اگه میخوای Xp با همین سرعت برات کار کنه، تمدیدش رو یادت نره.",
    ),
    "veteran_loyal": (
        "جزو قدیمی‌ها و پایه‌ثابت‌های Xp هستی؛ دستیار همیشگیت رو فرمه و آماده کاره.",
        "سابقه‌ت اینجا خودش حرف میزنه؛ هر ابزاری لازم داری یه کلیک باهات فاصله داره.",
    ),
    "vip_active": (
        "کل امکانات Xp برات بازه؛ از هوش مصنوعی تا ابزارها و بازی‌ها، بگو امروز چیکار کنیم.",
        "همه‌چی رو حالت کامله؛ کارای تکراری با Xp، بقیش با خودت.",
    ),
    "expired_returning": (
        "تنظیمات و سابقه‌ت هنوز سر جاشه؛ هر وقت آماده بودی دوباره رو دور کامل برمی‌گردیم.",
        "خوش برگشتی به Xp؛ امکانات پایه فعاله و هر زمان خواستی میتونی اشتراکت رو برگردونی.",
    ),
    "rising_loyal": (
        "ریتم فعالیتت خوبه؛ فاصله‌ای تا ارتقای مقامت تو Xp نمونده.",
        "خوب داری پیش میری؛ هرچی بیشتر از ابزارها استفاده کنی، امتیاز و امکاناتت هم بالاتر میره.",
    ),
    "registered_starter": (
        "خوش اومدی به Xp؛ از این به بعد کارای تکراری تلگرام با من، تمرکزت برای خودت.",
        "شروع خوبیه؛ یه چرخی تو پنل بزن تا با ابزارها و قابلیت‌های Xp بیشتر آشنا بشی.",
    ),
}


def get_tehran_time_greeting(now_utc: datetime | None = None) -> str:
    """تعیین احوال‌پرسی متناسب با ساعت تهران (UTC+03:30)."""
    dt = now_utc or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    hour = dt.astimezone(TEHRAN_TZ).hour
    if 5 <= hour <= 11:
        return "صبح بخیر"
    if 12 <= hour <= 15:
        return "ظهرت بخیر"
    if 16 <= hour <= 19:
        return "عصرت بخیر"
    return "شبت بخیر"


def extract_safe_display_name(tg_user: Any = None, user: dict | None = None) -> str:
    """پاک‌سازی نام نمایشی کاربر بدون کاراکتر کنترلی، با برش <= ۲۴ و fallback «رفیق»."""
    candidates = (
        getattr(tg_user, "first_name", None) if tg_user is not None else None,
        (user or {}).get("first_name"),
    )
    raw = ""
    for cand in candidates:
        if isinstance(cand, str) and cand.strip():
            raw = cand
            break
    if not raw:
        return _DEFAULT_NAME

    cleaned_chars: list[str] = []
    for ch in raw:
        if ch in _BIDI_CONTROL_CHARS or unicodedata.category(ch).startswith("C"):
            cleaned_chars.append(" ")
        else:
            cleaned_chars.append(ch)
    norm = " ".join("".join(cleaned_chars).split())
    if not norm:
        return _DEFAULT_NAME
    if len(norm) > _MAX_NAME_CHARS:
        cut = norm[: _MAX_NAME_CHARS - 1].rstrip()
        norm = f"{cut}…" if cut else norm[:_MAX_NAME_CHARS]
    return norm


def _parse_utc_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        txt = value.strip()
        if not txt:
            return None
        try:
            dt = datetime.fromisoformat(txt)
        except ValueError:
            return None
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    return None


def _normalize_tiers(tiers: list[dict] | None) -> list[dict[str, Any]]:
    src = list(tiers) if tiers else list(_FALLBACK_TIERS)
    return sorted(src, key=lambda t: int(t.get("sort_order") or 0))


def _resolve_tier_progress(
    user: dict,
    tiers: list[dict[str, Any]],
) -> tuple[int, dict[str, Any], dict[str, Any] | None, str]:
    slug = str(user.get("tier_slug") or "").strip().lower()
    idx = 0
    for i, tier in enumerate(tiers):
        if str(tier.get("slug") or "").strip().lower() == slug:
            idx = i
            break
    current = tiers[idx]
    next_tier = tiers[idx + 1] if (idx + 1) < len(tiers) else None

    lp = max(0, int(user.get("loyalty_points") or 0))
    if next_tier is None:
        hint = "بالاترین سطح"
    else:
        nxt_cost = max(0, int(next_tier.get("min_points") or 0))
        nxt_title = html.escape(str(next_tier.get("title_fa") or next_tier.get("slug") or ""))
        needed = max(0, nxt_cost - lp)
        if needed > 0:
            hint = f"{needed:,} تا {nxt_title}"
        else:
            hint = f"آماده ارتقا به {nxt_title}"
    return idx, current, next_tier, hint


def classify_user_segment(
    user: dict,
    *,
    tiers: list[dict] | None = None,
    now_utc: datetime | None = None,
) -> tuple[str, dict[str, Any]]:
    """
    تشخیص سگمنت کاربر با تقدم سخت‌گیرانه ۷ مرحله‌ای و بازگرداندن اطلاعات متناظر نوار وضعیت.
    """
    norm_tiers = _normalize_tiers(tiers)
    idx, current_tier, next_tier, rank_hint = _resolve_tier_progress(user, norm_tiers)

    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    tg_id = int(user.get("telegram_id") or 0)
    is_adm = bool(ADMIN_TELEGRAM_ID and tg_id == int(ADMIN_TELEGRAM_ID))
    is_banned = bool(user.get("is_banned", False))
    plan = str(user.get("plan") or "free").strip().lower()
    exp = _parse_utc_dt(user.get("plan_expires_at"))
    loyalty_months = max(0, int(user.get("loyalty_months") or 0))

    has_valid_exp = exp is not None and exp > now
    is_paid_active = (not is_banned) and plan not in ("", "free", "trial") and has_valid_exp
    is_trial_active = (not is_banned) and plan == "trial" and has_valid_exp
    rem_seconds = (exp - now).total_seconds() if has_valid_exp and exp is not None else 0.0
    days_left = max(1, math.ceil(rem_seconds / 86400)) if has_valid_exp else 0

    is_veteran = (
        str(current_tier.get("slug") or "").strip().lower() in ("pro", "vip")
        or (len(norm_tiers) >= 3 and idx >= len(norm_tiers) - 2)
    )
    is_rising = (idx > 0) and not is_veteran
    is_expired_paid = (
        (plan not in ("", "free", "trial") and not is_paid_active)
        or (loyalty_months > 0 and not is_paid_active)
    )

    if is_adm:
        segment = "admin"
    elif is_paid_active and rem_seconds <= 3 * 86400:
        segment = "vip_expiring"
    elif is_veteran:
        segment = "veteran_loyal"
    elif is_paid_active:
        segment = "vip_active"
    elif is_expired_paid:
        segment = "expired_returning"
    elif is_rising:
        segment = "rising_loyal"
    else:
        segment = "registered_starter"

    if is_paid_active:
        sub_label = f"فعال ({days_left} روز)"
    elif is_adm:
        sub_label = "مدیریت"
    elif is_trial_active:
        sub_label = f"تست ({days_left} روز)"
    elif is_expired_paid:
        sub_label = "منقضی"
    else:
        sub_label = "رایگان"

    meta = {
        "rank_title": str(current_tier.get("title_fa") or current_tier.get("slug") or "ساده"),
        "rank_hint": rank_hint,
        "next_tier": next_tier,
        "sub_label": sub_label,
        "coins": max(0, int(user.get("loyalty_points") or 0)),
        "is_admin": is_adm,
    }
    return segment, meta


def build_registered_start_text(
    tg_user: Any,
    user: dict,
    *,
    tiers: list[dict] | None = None,
    is_online: bool = False,
    now_utc: datetime | None = None,
    rng: random.Random | None = None,
) -> str:
    """ساخت متن کامل، فشرده و ایمن پنل `/start` برای کاربر ثبت‌نام‌شده."""
    greeting = get_tehran_time_greeting(now_utc)
    safe_name = html.escape(extract_safe_display_name(tg_user, user))
    segment, meta = classify_user_segment(user, tiers=tiers, now_utc=now_utc)

    pool = SEGMENT_COPY_POOLS[segment]
    picker = rng if rng is not None else random
    line_copy = picker.choice(pool)

    rank_title = html.escape(meta["rank_title"])
    rank_hint = meta["rank_hint"]
    conn_label = "🟢 آنلاین" if is_online else "🔴 آفلاین"
    sub_label = html.escape(meta["sub_label"])
    coins = int(meta["coins"])

    lines = [
        f"⚡ دستیار <b>Xp</b> | {greeting} {safe_name}",
        line_copy,
        "",
        f"🏆 مقام: {rank_title} ({rank_hint})",
        f"⚡ سلف‌بات: {conn_label}  |  💎 {sub_label}  |  🪙 {coins:,} سکه",
    ]
    if not is_online:
        lines.append("💡 سلف‌باتت الان متصل نیست؛ از منوی پایین می‌تونی وصلش کنی.")
    return "\n".join(lines)


async def render_registered_start_text(
    tg_user: Any,
    user: dict,
    *,
    now_utc: datetime | None = None,
    rng: random.Random | None = None,
) -> str:
    """خواندن فقط‌خواندنی سطوح وفاداری و وضعیت اتصال زنده برای رندر پیام `/start`."""
    uid = int(user["id"])
    try:
        tiers = await db.list_tiers()
    except Exception as exc:
        logger.debug(f"list_tiers fallback in start_messages: {exc}")
        tiers = None

    is_online = False
    try:
        client = await client_manager.get_client(uid)
        if client is not None:
            conn_fn = getattr(client, "is_connected", None)
            is_online = bool(conn_fn()) if callable(conn_fn) else True
    except Exception as exc:
        logger.debug(f"get_client check failed for user={uid}: {exc}")

    return build_registered_start_text(
        tg_user,
        user,
        tiers=tiers,
        is_online=is_online,
        now_utc=now_utc,
        rng=rng,
    )
