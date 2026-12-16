"""
ابزارهای مشترک و سبک برای پنل‌های تنظیمات دوحالته (Bot PV + Inline Chat) — Phase 7.
بدون ایمپورت سطح بالا از `bot.handlers` یا `plugins/` تا هیچ چرخه‌ی وابستگی ایجاد نشود.
"""

from __future__ import annotations

import html
import logging
import re
import unicodedata

from telegram import InlineKeyboardMarkup
from telegram.error import BadRequest

from core import runtime
from database import db

logger = logging.getLogger("bot.inline_panel_kit")

VALID_PANEL_MODES: frozenset[str] = frozenset({"p", "i", "hp", "hi"})
INLINE_PANEL_MODES: frozenset[str] = frozenset({"i", "hi"})


def is_valid_panel_mode(mode: str | None) -> bool:
    return (mode or "") in VALID_PANEL_MODES


def is_inline_mode(mode: str | None, query=None) -> bool:
    """تشخیص حالت inline (چت/گروه) برای جلوگیری از نشت منوهای خصوصی."""
    if (mode or "") in INLINE_PANEL_MODES:
        return True
    if query is not None and getattr(query, "message", None) is None:
        return True
    return False


async def verify_panel_owner(query, owner_user_id: int) -> dict | None:
    """
    بررسی سخت‌گیرانه‌ی مالک پنل بر اساس `users.id`:
    در صورت عدم تطابق، هشدار نشان داده و None برمی‌گرداند (بدون هیچ تغییری در DB یا پیام).
    """
    if query is None:
        return None
    from_user = getattr(query, "from_user", None)
    if not from_user:
        await query.answer("⛔ این پنل متعلق به شما نیست.", show_alert=True)
        return None
    try:
        clicker = await db.get_user(from_user.id)
    except Exception:
        clicker = None
    if clicker is None or int(clicker["id"]) != int(owner_user_id):
        await query.answer("⛔ این پنل متعلق به شما نیست.", show_alert=True)
        return None
    return clicker


async def resolve_inline_actor(tg_id: int) -> dict | None:
    """
    یافتن کاربر دیتابیس برای InlineQuery (پشتیبانی از اکانت سلف‌بات متصل یا کاربر ربات).
    کاربر مسدود یا ناشناس -> None.
    """
    db_uid = runtime.selfbot_accounts.get(tg_id)
    user = None
    try:
        if db_uid is not None:
            user = await db.get_user_by_db_id(int(db_uid))
        if user is None:
            user = await db.get_user(int(tg_id))
    except Exception:
        return None
    if not user or bool(user.get("is_banned")):
        return None
    return user


async def safe_edit_panel(
    query,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    *,
    parse_mode: str | None = "HTML",
) -> None:
    """ویرایش ایمن پیام در هر دو حالت PV و Inline (`query.message is None`) بدون کرش روی NotModified."""
    try:
        await query.edit_message_text(
            text=text,
            reply_markup=reply_markup,
            parse_mode=parse_mode,
        )
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise


_SUPERSCRIPT_SUBSCRIPT_DIGITS = "\u2070\u00b9\u00b2\u00b3\u2074\u2075\u2076\u2077\u2078\u2079\u2080\u2081\u2082\u2083\u2084\u2085\u2086\u2087\u2088\u2089\uff10-\uff19"
_CLOCK_DIGIT = rf"(?:[\d{_SUPERSCRIPT_SUBSCRIPT_DIGITS}])"
_TRAILING_CLOCK_RE = re.compile(
    rf"(?:[\s|•\-–—·]*(?:🕒|🕐|🕑|🕓|🕔|🕕|🕖|🕗|🕘|🕙|🕚|🕛|⏰)?\s*(?:[【\[\(]\s*)?{_CLOCK_DIGIT}{{1,2}}\s*[:：\u2236]\s*{_CLOCK_DIGIT}{{2}}(?:\s*[】\]\)])?)+$"
)
_LEADING_BULLETS_STRIP = "-•▪▫‣⁃–—·*| "


def sanitize_plain_name(raw_name: str | None, *, max_len: int = 14) -> str:
    """پاک‌سازی نام کاربر از Zalgo، کنترل‌کاراکترهای BiDi، ساعت انتهای اسم و ایزوله‌سازی FSI/PDI."""
    text = unicodedata.normalize("NFC", raw_name or "")
    cleaned_chars: list[str] = []
    for ch in text:
        cat = unicodedata.category(ch)
        if cat in ("Mn", "Me"):
            continue
        if cat == "Cf" and ch != "\u200c":
            continue
        if cat == "Cc":
            if ch in ("\n", "\r", "\t"):
                cleaned_chars.append(" ")
            continue
        cleaned_chars.append(ch)

    name = "".join(cleaned_chars)
    without_clock = _TRAILING_CLOCK_RE.sub("", name).strip()
    if without_clock:
        name = without_clock

    name = re.sub(r"\s+", " ", name).strip()
    without_bullets = name.lstrip(_LEADING_BULLETS_STRIP).strip()
    if without_bullets:
        name = without_bullets

    if not name:
        name = "بازیکن"
    elif max_len > 0 and len(name) > max_len:
        cut = max(1, max_len - 1)
        name = f"{name[:cut].rstrip()}…"

    return f"\u2068{name}\u2069"


def sanitize_display_name(
    raw_name: str | None,
    *,
    gender: str | None = None,
    max_len: int = 14,
) -> str:
    """نسخه HTML-ایمن و ایزوله‌شده‌ی نام بازیکن (`\\u2068...\\u2069`) برای کارت‌های پیام."""
    plain = sanitize_plain_name(raw_name, max_len=max_len)
    inner = plain[1:-1] if plain.startswith("\u2068") and plain.endswith("\u2069") else plain
    core = f"\u2068{html.escape(inner)}\u2069"
    if gender == "male":
        return f"👨 {core}"
    if gender == "female":
        return f"👩 {core}"
    return core
