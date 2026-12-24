"""
هندلرهای ربات کنترلی برای پیام ناشناس (`.ناشناس`, Phase 23):
  • ساخت کارت عمومی پاکت (`build_whisper_envelope`) بدون هیچ‌گونه افشای متن محرمانه
  • پاسخ‌گویی به `wh:<token>` در InlineQueryHandler (صرفاً برای فرستنده اصلی و بدون کش)
  • خواندن پیام (`wh:r:<token>`) منحصراً برای گیرنده هدف (بدون نیاز به ثبت‌نام قبلی در ربات)
    با رعایت محدودیت ۱۹۰ واحدی UTF-16 پاپ‌آپ و فالبک امن ارسال به پی‌وی ربات
"""

from __future__ import annotations

import html
import logging
import re

from telegram import (
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputTextMessageContent,
    LinkPreviewOptions,
    Update,
)
from telegram.error import BadRequest, Forbidden
from telegram.ext import ContextTypes

from bot.ui_theme import styled_button
from core import runtime
from database import db

logger = logging.getLogger("bot.whisper_panel")

_NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
_WHISPER_TOKEN_RE = re.compile(r"^[0-9a-f]{8,16}$")
_WHISPER_INLINE_RE = re.compile(r"^wh:([0-9a-f]{8,16})$")
_BIDI_CONTROL_TRANS = str.maketrans("", "", "\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
_MAX_POPUP_UTF16 = 190


def _resolve_bot_username(context: ContextTypes.DEFAULT_TYPE | None = None) -> str:
    bot = getattr(context, "bot", None) if context else None
    uname = getattr(bot, "username", None) if bot is not None else None
    raw = str(uname or getattr(runtime, "bot_username", None) or "selfer_pro_bot")
    return raw.strip().lstrip("@") or "selfer_pro_bot"


def _isolate_name(name: str, fallback: str = "کاربر") -> str:
    cleaned = str(name or fallback).translate(_BIDI_CONTROL_TRANS).strip() or fallback
    return f"\u2068{html.escape(cleaned[:64])}\u2069"


def _rtl_safe_body(body: str) -> str:
    escaped = html.escape(str(body or ""))
    return "\n".join(f"\u200f{ln}" if ln else "" for ln in escaped.splitlines())


def build_whisper_envelope(
    sender_name: str,
    target_label: str,
    token: str,
) -> tuple[str, InlineKeyboardMarkup]:
    """ساخت کارت عمومی پاکت پیام ناشناس بدون افشای متن محرمانه."""
    s_iso = _isolate_name(sender_name, "کاربر")
    t_iso = _isolate_name(target_label, "مخاطب")
    text = (
        "💌 <b>پیام ناشناس</b>\n"
        f"کاربر <b>{s_iso}</b> برای <b>{t_iso}</b> یک پیام ناشناس ارسال کرد."
    )
    kb = InlineKeyboardMarkup([
        [styled_button("🔓 خواندن پیام", callback_data=f"wh:r:{token}", style="primary")],
    ])
    return text, kb


async def inline_whisper(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """ارائه کارت عمومی پیام ناشناس صرفاً به فرستنده اصلی هنگام fallback inline."""
    iq = update.inline_query
    if not iq or not iq.from_user:
        return
    raw_q = (iq.query or "").strip().lower()
    m = _WHISPER_INLINE_RE.match(raw_q)
    if not m:
        await iq.answer([], cache_time=0, is_personal=True)
        return

    token = m.group(1)
    whisper = await db.get_whisper_by_token(token)
    if whisper is None or int(iq.from_user.id) != int(whisper.sender_tg_id):
        await iq.answer([], cache_time=0, is_personal=True)
        return

    card_text, card_kb = build_whisper_envelope(
        whisper.sender_name,
        whisper.target_label,
        whisper.token,
    )
    target_lbl = str(whisper.target_label or "مخاطب").translate(_BIDI_CONTROL_TRANS).strip()[:48] or "مخاطب"
    art = InlineQueryResultArticle(
        id=f"wh-{whisper.token}",
        title=f"💌 پیام ناشناس برای {target_lbl}",
        description="فقط گیرنده‌ی پیام می‌تواند آن را باز کند",
        input_message_content=InputTextMessageContent(
            card_text,
            parse_mode="HTML",
            link_preview_options=_NO_PREVIEW,
        ),
        reply_markup=card_kb,
    )
    await iq.answer([art], cache_time=0, is_personal=True)


async def cb_whisper_read(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """نمایش متن پیام ناشناس منحصراً برای گیرنده هدف (بدون نیاز به ثبت‌نام قبلی)."""
    query = update.callback_query
    if not query or not query.from_user or not query.data:
        return

    parts = query.data.split(":", 2)
    if len(parts) != 3 or parts[0] != "wh" or parts[1] != "r":
        await query.answer("❌ دستور نامعتبر است.", show_alert=True)
        return

    token = parts[2].strip().lower()
    if not _WHISPER_TOKEN_RE.fullmatch(token):
        await query.answer("⏳ این پیام ناشناس دیگر در دسترس نیست.", show_alert=True)
        return

    whisper = await db.get_whisper_by_token(token)
    if whisper is None:
        await query.answer("⏳ این پیام ناشناس دیگر در دسترس نیست.", show_alert=True)
        return

    if int(query.from_user.id) != int(whisper.target_tg_id):
        await query.answer("🔒 این پیام فقط برای گیرنده قابل خواندن است!", show_alert=True)
        return

    await db.increment_whisper_read_count(token)

    utf16_len = len(str(whisper.body or "").encode("utf-16-le")) // 2
    if utf16_len <= _MAX_POPUP_UTF16:
        try:
            await query.answer(whisper.body, show_alert=True)
            return
        except BadRequest as exc:
            logger.debug(f"Whisper popup fallback to PV (token={token}): {type(exc).__name__}")

    # ارسال پیام طولانی یا ردشده توسط پاپ‌آپ به پی‌وی ربات
    pv_text = (
        "💌 <b>پیام ناشناس برای شما</b>\n"
        f"👤 فرستنده: <b>{_isolate_name(whisper.sender_name, 'کاربر')}</b>\n"
        "┄┄┄┄┄┄┄┄┄┄\n"
        f"<blockquote>{_rtl_safe_body(whisper.body)}</blockquote>"
    )
    try:
        await context.bot.send_message(
            chat_id=int(whisper.target_tg_id),
            text=pv_text,
            parse_mode="HTML",
            link_preview_options=_NO_PREVIEW,
        )
        await query.answer("📩 متن پیام طولانی است و به پی‌وی ربات ارسال شد.", show_alert=True)
    except (Forbidden, BadRequest):
        uname = _resolve_bot_username(context)
        await query.answer(
            f"📩 متن پیام طولانی است؛ اول @{uname} را استارت کن و دوباره روی «خواندن پیام» بزن.",
            show_alert=True,
        )
