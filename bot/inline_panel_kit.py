"""
ابزارهای مشترک و سبک برای پنل‌های تنظیمات دوحالته (Bot PV + Inline Chat) — Phase 7.
بدون ایمپورت سطح بالا از `bot.handlers` یا `plugins/` تا هیچ چرخه‌ی وابستگی ایجاد نشود.
"""

from __future__ import annotations

import logging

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
