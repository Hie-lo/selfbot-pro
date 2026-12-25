"""
سیستم پروفایل کاربری یکپارچه و مقاوم در برابر تزریق (Phase 10):
  • ویرایش کم‌اصطکاک Inline (جنسیت با قفل تغییر، گرید ۲ مرحله‌ای سن، ۳۱ استان صفحه‌بندی‌شده)
  • ایمپورت یک‌کلیکی عکس پروفایل تلگرام یا آپلود مستقیم فقط-عکس (بدون ذخیره روی دیسک)
  • فیلتر ضد تبلیغ/لینک/شماره (اعداد فارسی و عربی)، ضد کاراکتر نامرئی/Zalgo/BiDi، ضد XSS/SQLi/Format-String
  • پاداش اتمیک و یک‌باره‌ی ۱۰۰ سکه هنگام تکمیل ۵ فیلد اصلی (بیوگرافی اختیاری)
"""

from __future__ import annotations

import html
import logging
import re
import time
import unicodedata

from telegram import InlineKeyboardMarkup, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from config import ADMIN_TELEGRAM_ID
from bot.ui_theme import styled_button
from core import loyalty
from core.economy_settings import effective_int, get_economy_state
from core.error_messages import safe_user_error_text
from core.loyalty import (
    GENDER_CHANGE_COST,
    IRAN_PROVINCES,
    PROFILE_COMPLETION_BONUS,
    profile_completion_progress,
)
from database import db

logger = logging.getLogger("bot.profile_editor")

PROFILE_INPUT_TTL_SECONDS = 300.0
_PROVINCES_PER_PAGE = 12
_FILE_ID_RE = re.compile(r"^[A-Za-z0-9_=-]{10,256}$")
_REJECT_ENTITY_TYPES: frozenset[str] = frozenset(
    {"url", "text_link", "mention", "text_mention", "phone_number", "email"}
)
_INVISIBLE_BLANK_CHARS: frozenset[str] = frozenset(
    {"\u2800", "\u3164", "\u115f", "\u1160", "\uffa0", "\u200b", "\u200d", "\ufeff"}
)
_DIGIT_TRANS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")

_AGE_BUCKETS: tuple[tuple[int, int, str], ...] = (
    (13, 19, "۱۳ تا ۱۹ سال"),
    (20, 25, "۲۰ تا ۲۵ سال"),
    (26, 35, "۲۶ تا ۳۵ سال"),
    (36, 70, "۳۶ تا ۷۰ سال"),
)

_HIGHER_PRIORITY_STATES: tuple[str, ...] = (
    "awaiting_reject_req",
    "ae_input",
    "bc_draft",
    "awaiting_fwd_search",
    "awaiting_fwd_manual",
    "awaiting_storage_target",
    "awaiting_mon_source",
    "awaiting_mon_dest",
    "awaiting_phone",
    "awaiting_2fa",
    "awaiting_receipt",
    "awaiting_user_msg",
    "awaiting_ai_persona",
    "awaiting_ai_draft_edit",
    "awaiting_ai_fact_edit",
    "awaiting_ai_contact_name",
)


# ═══════════════════════════════════════════════════
# اعتبارسنجی و پاک‌سازی سخت‌گیرانه‌ی ورودی‌ها
# ═══════════════════════════════════════════════════


def sanitize_log_value(val: str | None) -> str:
    return (val or "").replace("\r", " ").replace("\n", " ")[:120]


def validate_telegram_photo_file_id(file_id: str | None) -> str | None:
    raw = (file_id or "").strip()
    if _FILE_ID_RE.match(raw):
        return raw
    return None


def has_forbidden_entities(msg) -> bool:
    entities = getattr(msg, "entities", None) or ()
    for ent in entities:
        etype = getattr(ent, "type", None)
        if isinstance(ent, dict):
            etype = ent.get("type")
        if str(etype or "") in _REJECT_ENTITY_TYPES:
            return True
    return False


def _normalize_ascii_digits(text: str) -> str:
    return text.translate(_DIGIT_TRANS)


def _has_ad_or_phone(text: str) -> bool:
    ascii_txt = _normalize_ascii_digits(text).lower()
    for bad in ("@", "tg://", "t.me", "telegram.me", "http://", "https://", "www."):
        if bad in ascii_txt:
            return True
    if re.search(r"t\s*\.\s*m\s*e\b", ascii_txt):
        return True
    if re.search(r"telegram\s*\.\s*(?:me|dog)\b", ascii_txt):
        return True
    if re.search(r"\b[a-z0-9-]{2,}\.(?:ir|com|net|org|me|io|xyz|info|co|app)\b", ascii_txt):
        return True
    digits_only = re.sub(r"[\s\-_.\(\)\+/]+", "", ascii_txt)
    if re.search(r"\d{8,}", digits_only):
        return True
    return False


def _clean_unicode_text(raw: str | None, *, allow_newlines: bool) -> str:
    text = unicodedata.normalize("NFC", raw or "")
    if allow_newlines:
        text = text.replace("\r\n", "\n").replace("\r", "\n")

    cleaned: list[str] = []
    for ch in text:
        if ch == "\x00":
            continue
        code = ord(ch)
        if code < 32 or code == 127:
            if allow_newlines and ch == "\n":
                cleaned.append("\n")
            elif ch in ("\t", "\n", "\r"):
                cleaned.append(" ")
            continue
        cat = unicodedata.category(ch)
        if cat in ("Mn", "Me"):
            continue
        if cat == "Cf" and ch != "\u200c":
            continue
        if ch in _INVISIBLE_BLANK_CHARS or cat in ("Zl", "Zp"):
            continue
        cleaned.append(ch)

    joined = re.sub(r"\u200c+", "\u200c", "".join(cleaned))
    if not allow_newlines:
        joined = re.sub(r"[ \t\f\v]+", " ", joined)
        return joined.strip(" \t\n\r\u200c")

    lines_out: list[str] = []
    for ln in joined.split("\n"):
        ln_clean = re.sub(r"[ \t\f\v]+", " ", ln).strip(" \t\u200c")
        if ln_clean:
            lines_out.append(ln_clean)
        elif lines_out and lines_out[-1] != "" and len(lines_out) < 2:
            lines_out.append("")
        if len(lines_out) >= 3:
            break
    while lines_out and lines_out[-1] == "":
        lines_out.pop()
    return "\n".join(lines_out[:3]).strip(" \t\n\r\u200c")


def validate_nickname(raw: str | None) -> tuple[str | None, str | None]:
    cleaned = _clean_unicode_text(raw, allow_newlines=False)
    if _has_ad_or_phone(cleaned):
        return None, "❌ درج آیدی (@)، لینک یا شماره تماس در نام نمایشی مجاز نیست."
    if len(cleaned) < 2 or len(cleaned) > 24:
        return None, "❌ نام نمایشی باید بین ۲ تا ۲۴ کاراکتر باشد."
    visible_alnum = sum(1 for ch in cleaned if unicodedata.category(ch)[0] in ("L", "N"))
    if visible_alnum < 2:
        return None, "❌ نام نمایشی باید حداقل شامل ۲ حرف یا عدد خوانا باشد."
    return cleaned, None


def validate_bio(raw: str | None) -> tuple[str | None, str | None]:
    cleaned = _clean_unicode_text(raw, allow_newlines=True)
    if _has_ad_or_phone(cleaned):
        return None, "❌ درج آیدی (@)، لینک یا شماره تماس در بیوگرافی مجاز نیست."
    if len(cleaned) < 1 or len(cleaned) > 120:
        return None, "❌ بیوگرافی باید بین ۱ تا ۱۲۰ کاراکتر باشد."
    visible_alnum = sum(1 for ch in cleaned if unicodedata.category(ch)[0] in ("L", "N"))
    if visible_alnum < 1:
        return None, "❌ بیوگرافی باید حداقل شامل یک حرف یا عدد خوانا باشد."
    return cleaned, None


def seed_safe_nickname(first_name: str | None) -> str | None:
    nick, _err = validate_nickname(first_name)
    return nick


async def ensure_seeded_nickname(tg_user, user: dict) -> dict:
    """در صورت خالی بودن nickname، تنها در صورت عبور از اعتبارسنجی امن، از نام تلگرام مقداردهی می‌کند."""
    if user.get("nickname"):
        return user
    fn = getattr(tg_user, "first_name", None) or user.get("first_name")
    safe_nick = seed_safe_nickname(fn)
    if not safe_nick:
        return user
    updated = await db.update_user_profile(int(user["id"]), nickname=safe_nick)
    return updated or user


# ═══════════════════════════════════════════════════
# ساخت متن و کیبورد کارت پروفایل و منوها
# ═══════════════════════════════════════════════════


def _gender_label(gender: str | None) -> str:
    if gender == "male":
        return "👨 آقا"
    if gender == "female":
        return "👩 خانم"
    return "<i>انتخاب نشده</i>"


def render_profile_editor_view(
    user: dict,
    *,
    bonus_banner: str | None = None,
    profile_bonus: int | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    pid = html.escape(str(user.get("public_id") or "---"), quote=True)
    nick = user.get("nickname")
    nick_str = f"<b>{html.escape(str(nick), quote=True)}</b>" if nick else "<i>تنظیم نشده</i>"
    gender_str = _gender_label(user.get("gender"))
    age_val = user.get("age")
    age_str = f"<b>{int(age_val)} سال</b>" if age_val is not None else "<i>انتخاب نشده</i>"
    prov_val = user.get("province")
    prov_str = f"<b>{html.escape(str(prov_val), quote=True)}</b>" if prov_val else "<i>انتخاب نشده</i>"
    has_photo = bool(user.get("photo_file_id"))
    photo_str = "<b>✅ ثبت شده</b>" if has_photo else "<i>ثبت نشده</i>"
    bio_val = user.get("bio")
    bio_str = html.escape(str(bio_val), quote=True) if bio_val else "<i>خالی (اختیاری)</i>"

    done_cnt, _missing = profile_completion_progress(user)
    claimed = bool(user.get("profile_bonus_claimed", False))
    coins = int(user.get("loyalty_points") or 0)

    lines = ["🪪 <b>اطلاعات کاربری و پروفایل چت</b>"]
    if bonus_banner:
        lines.append(bonus_banner)

    lines.append(
        "<blockquote>"
        f"🔖 شناسه عمومی: <code>{pid}</code>\n"
        f"✏️ نام نمایشی: {nick_str}\n"
        f"⚧ جنسیت: {gender_str}\n"
        f"🎂 سن: {age_str}\n"
        f"📍 استان: {prov_str}\n"
        f"🖼 عکس پروفایل: {photo_str}\n"
        f"📝 بیوگرافی: {bio_str}"
        "</blockquote>"
    )

    pf_bonus = PROFILE_COMPLETION_BONUS if profile_bonus is None else max(0, int(profile_bonus))
    if claimed:
        lines.append(
            f"🎁 تکمیل پروفایل: <code>{done_cnt}/5</code> • ✅ پاداش {pf_bonus:,} سکه دریافت شده\n"
            f"🪙 موجودی سکه: <b>{coins:,}</b>"
        )
    elif pf_bonus > 0:
        lines.append(
            f"🎁 پیشرفت تکمیل: <code>{done_cnt}/5</code> مورد\n"
            f"▫️ با تکمیل ۵ مورد اصلی (بدون نیاز به بیوگرافی)، <b>🪙 +{pf_bonus:,} سکه</b> هدیه بگیرید!"
        )
    else:
        lines.append(f"🎁 پیشرفت تکمیل پروفایل: <code>{done_cnt}/5</code> مورد")

    rows: list[list] = [
        [
            styled_button("👨 آقا" if user.get("gender") != "male" else "✅ 👨 آقا", callback_data="pf:g:m", style="primary" if user.get("gender") == "male" else None),
            styled_button("👩 خانم" if user.get("gender") != "female" else "✅ 👩 خانم", callback_data="pf:g:f", style="primary" if user.get("gender") == "female" else None),
        ],
        [
            styled_button("🎂 تنظیم سن", callback_data="pf:am"),
            styled_button("📍 تنظیم استان", callback_data="pf:pp:0"),
        ],
        [
            styled_button("✏️ تغییر نام", callback_data="pf:nick"),
            styled_button("📝 بیوگرافی (اختیاری)", callback_data="pf:bio"),
        ],
        [styled_button("🖼 تنظیم / تغییر عکس پروفایل", callback_data="pf:ph", style="primary")],
    ]
    if has_photo:
        rows.append([styled_button("👁 مشاهده عکس", callback_data="pf:preview", style="success")])
    rows.append([
        styled_button("🔙 بازگشت به پروفایل", callback_data="up:home"),
        styled_button("🏠 منوی اصلی", callback_data="back_main"),
    ])
    return "\n\n".join(lines), InlineKeyboardMarkup(rows)


def _age_buckets_view() -> tuple[str, InlineKeyboardMarkup]:
    rows = [
        [styled_button(_AGE_BUCKETS[0][2], callback_data="pf:ab:0"), styled_button(_AGE_BUCKETS[1][2], callback_data="pf:ab:1")],
        [styled_button(_AGE_BUCKETS[2][2], callback_data="pf:ab:2"), styled_button(_AGE_BUCKETS[3][2], callback_data="pf:ab:3")],
        [styled_button("🔙 بازگشت", callback_data="pf:open")],
    ]
    return "🎂 <b>انتخاب بازه سنی</b>\n\nبازه سنی خود را انتخاب کنید:", InlineKeyboardMarkup(rows)


def _age_grid_view(bucket_idx: int) -> tuple[str, InlineKeyboardMarkup]:
    lo, hi, label = _AGE_BUCKETS[bucket_idx]
    rows: list[list] = []
    row: list = []
    for age_v in range(lo, hi + 1):
        row.append(styled_button(str(age_v), callback_data=f"pf:as:{age_v}"))
        if len(row) == 5:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([
        styled_button("🔙 بازه‌های سنی", callback_data="pf:am"),
        styled_button("👤 پروفایل", callback_data="pf:open"),
    ])
    return f"🎂 <b>انتخاب سن دقیق ({label})</b>", InlineKeyboardMarkup(rows)


def _province_page_view(page: int) -> tuple[str, InlineKeyboardMarkup]:
    total_pages = (len(IRAN_PROVINCES) + _PROVINCES_PER_PAGE - 1) // _PROVINCES_PER_PAGE
    p = max(0, min(page, total_pages - 1))
    start = p * _PROVINCES_PER_PAGE
    end = min(len(IRAN_PROVINCES), start + _PROVINCES_PER_PAGE)
    rows: list[list] = []
    row: list = []
    for idx in range(start, end):
        row.append(styled_button(IRAN_PROVINCES[idx], callback_data=f"pf:pv:{idx}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)

    nav: list = []
    if p > 0:
        nav.append(styled_button("⬅️ صفحه قبل", callback_data=f"pf:pp:{p - 1}"))
    if p < total_pages - 1:
        nav.append(styled_button("صفحه بعد ➡️", callback_data=f"pf:pp:{p + 1}"))
    if nav:
        rows.append(nav)
    rows.append([styled_button("🔙 بازگشت", callback_data="pf:open")])
    return f"📍 <b>انتخاب استان (صفحه {p + 1} از {total_pages})</b>", InlineKeyboardMarkup(rows)


def _photo_menu_view(user: dict) -> tuple[str, InlineKeyboardMarkup]:
    has_photo = bool(user.get("photo_file_id"))
    rows = [
        [styled_button("🖼 استفاده از عکس فعلی تلگرامم", callback_data="pf:phtg", style="success")],
        [styled_button("📤 ارسال عکس دلخواه", callback_data="pf:phup", style="primary")],
    ]
    if has_photo:
        rows.append([
            styled_button("👁 مشاهده عکس", callback_data="pf:preview"),
            styled_button("🗑 حذف عکس", callback_data="pf:phdel", style="danger"),
        ])
    rows.append([styled_button("🔙 بازگشت", callback_data="pf:open")])
    text = (
        "🖼 <b>عکس پروفایل</b>\n\n"
        "<blockquote>▫️ می‌توانید عکس فعلی تلگرام خود را با یک کلیک وارد کنید یا یک عکس جدید بفرستید.\n"
        "▫️ عکس فقط به‌صورت شناسه ایمن تلگرام نگهداری می‌شود و روی سرور ذخیره نمی‌گردد.</blockquote>"
    )
    return text, InlineKeyboardMarkup(rows)


async def _safe_edit(
    query,
    text: str,
    reply_markup: InlineKeyboardMarkup | None,
    *,
    context: ContextTypes.DEFAULT_TYPE | None = None,
    answer_not_modified: str | None = None,
) -> bool:
    try:
        await query.edit_message_text(
            text,
            parse_mode="HTML",
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )
        return True
    except BadRequest as exc:
        low = str(exc).lower()
        if "not modified" in low:
            if answer_not_modified:
                try:
                    await query.answer(answer_not_modified)
                except Exception:
                    pass
            return False
        if "message to edit not found" in low:
            return False
        if "no text in the message" in low or "there is no text" in low or "message can't be edited" in low:
            msg = getattr(query, "message", None)
            chat_id = getattr(getattr(msg, "chat", None), "id", None) or getattr(getattr(query, "from_user", None), "id", None)
            if msg is not None:
                try:
                    await msg.delete()
                except Exception:
                    pass
            bot = getattr(context, "bot", None) if context else None
            if bot is not None and chat_id is not None:
                await bot.send_message(
                    chat_id=chat_id,
                    text=text,
                    parse_mode="HTML",
                    reply_markup=reply_markup,
                    disable_web_page_preview=True,
                )
            elif msg is not None:
                await msg.reply_text(
                    text,
                    parse_mode="HTML",
                    reply_markup=reply_markup,
                    disable_web_page_preview=True,
                )
            return True
        raise


async def _render_live_profile_editor(
    user: dict,
    *,
    bonus_banner: str | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    _, overrides = await get_economy_state()
    pf_bonus = effective_int(overrides, "profile_completion_bonus", PROFILE_COMPLETION_BONUS)
    return render_profile_editor_view(
        user,
        bonus_banner=bonus_banner,
        profile_bonus=pf_bonus,
    )


async def _maybe_claim_bonus_banner(db_uid: int, *, bot=None) -> tuple[str | None, dict]:
    try:
        res = await loyalty.claim_profile_completion_bonus(db_uid)
    except Exception as exc:
        logger.debug(f"profile bonus claim skipped: {exc}")
        res = {"awarded": 0}
    u_fresh = await db.get_user_by_id(db_uid)
    if res.get("reason") == "claimed":
        awarded_val = int(res.get("awarded") or 0)
        banner: str | None = None
        if awarded_val > 0:
            inv_bonus = int(res.get("invitee_referral_bonus") or 0)
            if inv_bonus > 0:
                base_bonus = int(res.get("profile_bonus") or 0)
                banner = (
                    f"🎉 <b>تبریک!</b> پروفایل شما کامل شد و "
                    f"<b>🪙 +{awarded_val:,} سکه</b> جایزه به حساب شما اضافه شد "
                    f"({base_bonus:,} تکمیل پروفایل + {inv_bonus:,} هدیه دعوت)!"
                )
            else:
                banner = (
                    f"🎉 <b>تبریک!</b> پروفایل شما کامل شد و "
                    f"<b>🪙 +{awarded_val:,} سکه</b> جایزه به حساب شما اضافه شد!"
                )

        if (
            int(res.get("referrer_awarded") or 0) > 0
            and not res.get("referral_disabled")
            and res.get("referrer_telegram_id")
            and bot is not None
        ):
            raw_nick = str((u_fresh or {}).get("nickname") or "").strip()
            safe_nick = html.escape(raw_nick) if raw_nick else "یک کاربر جدید"
            used_m = int(res.get("referrer_month_used") or 0)
            raw_cap = res.get("referrer_month_cap")
            cap_m = int(loyalty.REFERRAL_PROFILE_MONTHLY_CAP if raw_cap is None else raw_cap)
            quota_line = (
                f"📊 سهمیه این ماه شما: <b>{used_m}/{cap_m}</b>"
                if cap_m > 0
                else f"📊 دعوت‌های موفق این ماه شما: <b>{used_m:,}</b> (نامحدود)"
            )
            bal_seg = (
                f"\n🪙 موجودی فعلی سکه شما: <b>{int(res['referrer_new_balance']):,}</b>"
                if res.get("referrer_new_balance") is not None
                else ""
            )
            try:
                await bot.send_message(
                    chat_id=int(res["referrer_telegram_id"]),
                    text=(
                        "🤝 <b>پاداش تکمیل پروفایل دعوت!</b>\n\n"
                        f"کاربر «<b>{safe_nick}</b>» که با لینک دعوت شما عضو شده بود، پروفایلش را کامل کرد و "
                        f"<b>+{int(res['referrer_awarded']):,} سکه</b> دریافت کردید.\n"
                        f"{quota_line}{bal_seg}"
                    ),
                    parse_mode="HTML",
                )
            except Exception as exc:
                logger.warning(f"Referrer profile bonus DM failed: {exc}")

            if res.get("admin_spike_alert") and ADMIN_TELEGRAM_ID:
                ref_day_cnt = int(res.get("referrer_day_count") or 0)
                ref_tg = int(res["referrer_telegram_id"])
                try:
                    await bot.send_message(
                        chat_id=int(ADMIN_TELEGRAM_ID),
                        text=(
                            "⚠️ <b>هشدار رشد ناگهانی دعوت پروفایل</b>\n\n"
                            f"کاربر <code>{ref_tg}</code> امروز <b>{ref_day_cnt:,}</b> دعوت تکمیل‌شده داشته است."
                        ),
                        parse_mode="HTML",
                    )
                except Exception as exc:
                    logger.warning(f"Referral spike admin alert failed: {exc}")

        return banner, u_fresh or {}
    return None, u_fresh or {}


# ═══════════════════════════════════════════════════
# هندلرهای Callback (`pf:*`) و ورودی پیام خصوصی
# ═══════════════════════════════════════════════════


async def cb_profile_editor(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """مسیریاب مرکزی کال‌بک‌های `pf:*` بدون اعتماد به آیدی داخل callback_data."""
    query = update.callback_query
    if not query:
        return
    if context and getattr(context, "user_data", None) is not None:
        context.user_data.pop("ae_input", None)
        context.user_data.pop("bc_draft", None)

    from_user = query.from_user
    if not from_user:
        await query.answer("❌ کاربر نامعتبر است.", show_alert=True)
        return

    user = await db.get_user(int(from_user.id))
    if user is None:
        await query.answer("ابتدا ربات را با /start راه‌اندازی کنید.", show_alert=True)
        return
    if bool(user.get("is_banned")):
        if context and getattr(context, "user_data", None) is not None:
            context.user_data.pop("profile_input", None)
        await query.answer("⛔ حساب شما مسدود است.", show_alert=True)
        return

    uid = int(user["id"])
    data = query.data or ""
    parts = data.split(":")
    if len(parts) < 2 or parts[0] != "pf":
        await query.answer("❌ دستور نامعتبر", show_alert=True)
        return
    act = parts[1]

    # ── نمایش کارت پروفایل یا لغو ورودی ──
    if act in ("open", "cancel_in"):
        if context and getattr(context, "user_data", None) is not None:
            context.user_data.pop("profile_input", None)
        user = await ensure_seeded_nickname(from_user, user)
        banner, u_fresh = await _maybe_claim_bonus_banner(uid, bot=getattr(context, "bot", None))
        txt, kb = await _render_live_profile_editor(u_fresh or user, bonus_banner=banner)
        edited = await _safe_edit(
            query,
            txt,
            kb,
            context=context,
            answer_not_modified="✅ اطلاعات به‌روز است.",
        )
        if edited:
            await query.answer()
        return

    # ── انتخاب جنسیت سریع پس از /start (`pf:sg:m|f|skip`) ──
    if act == "sg" and len(parts) == 3:
        choice = parts[2]
        if choice in ("m", "f"):
            target_g = "male" if choice == "m" else "female"
            try:
                res = await loyalty.change_user_gender(uid, target_g)
            except ValueError as exc:
                await query.answer(safe_user_error_text(exc), show_alert=True)
                return
            if res.get("status") in ("cooldown", "confirm_required", "insufficient_coins"):
                await query.answer("برای تغییر جنسیت از «پروفایل من ← اطلاعات کاربری» اقدام کنید.", show_alert=True)
                return
            await query.answer("✅ جنسیت ثبت شد!")
        elif choice == "skip":
            await query.answer("بعداً از «پروفایل من ← اطلاعات کاربری» انتخاب کنید.")
        else:
            await query.answer("❌ گزینه نامعتبر", show_alert=True)
            return

        u_cur = await db.get_user_by_id(uid) or user
        from bot.onboarding import _render_main_menu, render_onboarding_step
        if not bool(u_cur.get("has_seen_onboarding", False)):
            txt, kb = await render_onboarding_step(from_user, u_cur, 1)
        else:
            txt, kb = await _render_main_menu(from_user, u_cur)
            if not bool(u_cur.get("profile_bonus_claimed", False)):
                _, ov_sg = await get_economy_state()
                pf_b = effective_int(ov_sg, "profile_completion_bonus", PROFILE_COMPLETION_BONUS)
                if pf_b > 0:
                    txt = (
                        f"{txt}\n\n"
                        f"🎁 با تکمیل «پروفایل من ← اطلاعات کاربری»، +{pf_b:,} 🪙 سکه هدیه بگیرید!"
                    )
        await _safe_edit(query, txt, kb)
        return

    # ── تغییر جنسیت داخل پروفایل (`pf:g:m|f`, `pf:gc:m|f`) ──
    if act in ("g", "gc") and len(parts) == 3 and parts[2] in ("m", "f"):
        target_g = "male" if parts[2] == "m" else "female"
        confirm_paid = (act == "gc")
        try:
            res = await loyalty.change_user_gender(uid, target_g, confirm_paid=confirm_paid)
        except ValueError as exc:
            await query.answer(safe_user_error_text(exc), show_alert=True)
            return

        st = res.get("status")
        if st == "unchanged":
            await query.answer("جنسیت شما همین است.")
            return
        if st == "cooldown":
            days = int(res.get("days_left") or 1)
            await query.answer(
                f"⏳ تغییر بعدی جنسیت تا {days} روز دیگر قفل است.",
                show_alert=True,
            )
            return
        if st == "confirm_required":
            g_lbl = "👨 آقا" if target_g == "male" else "👩 خانم"
            kb = InlineKeyboardMarkup([
                [styled_button(f"✅ تایید تغییر ({GENDER_CHANGE_COST} سکه)", callback_data=f"pf:gc:{parts[2]}", style="danger")],
                [styled_button("❌ انصراف", callback_data="pf:open")],
            ])
            await query.answer()
            await _safe_edit(
                query,
                f"⚠️ <b>تایید تغییر جنسیت به {g_lbl}</b>\n\n"
                f"<blockquote>▫️ اصلاح رایگان شما قبلاً استفاده شده است.\n"
                f"▫️ تغییر جدید هزینه‌ی <b>🪙 {GENDER_CHANGE_COST} سکه</b> و قفل ۳۰ روزه دارد.</blockquote>",
                kb,
            )
            return
        if st == "insufficient_coins":
            await query.answer(
                f"❌ برای تغییر جنسیت به {GENDER_CHANGE_COST} سکه نیاز دارید.",
                show_alert=True,
            )
            return

        toast = "✅ جنسیت ثبت شد!" if st == "set_initial" else (
            "✅ جنسیت با اصلاح رایگان تغییر کرد!" if st == "changed_free"
            else f"✅ جنسیت تغییر کرد (-{GENDER_CHANGE_COST} سکه)"
        )
        banner, u_fresh = await _maybe_claim_bonus_banner(uid, bot=getattr(context, "bot", None))
        txt, kb = await _render_live_profile_editor(u_fresh or user, bonus_banner=banner)
        await query.answer(toast, show_alert=(st == "changed_paid"))
        await _safe_edit(query, txt, kb)
        return

    # ── انتخاب ۲ مرحله‌ای سن ──
    if act == "am" and len(parts) == 2:
        await query.answer()
        txt, kb = _age_buckets_view()
        await _safe_edit(query, txt, kb)
        return

    if act == "ab" and len(parts) == 3:
        try:
            b_idx = int(parts[2])
        except ValueError:
            await query.answer("❌ بازه نامعتبر", show_alert=True)
            return
        if not (0 <= b_idx < len(_AGE_BUCKETS)):
            await query.answer("❌ بازه نامعتبر", show_alert=True)
            return
        await query.answer()
        txt, kb = _age_grid_view(b_idx)
        await _safe_edit(query, txt, kb)
        return

    if act == "as" and len(parts) == 3:
        try:
            age_v = int(parts[2])
        except ValueError:
            await query.answer("❌ سن نامعتبر", show_alert=True)
            return
        if not (13 <= age_v <= 70):
            await query.answer("❌ سن باید بین ۱۳ تا ۷۰ باشد.", show_alert=True)
            return
        await db.update_user_profile(uid, age=age_v)
        banner, u_fresh = await _maybe_claim_bonus_banner(uid, bot=getattr(context, "bot", None))
        txt, kb = await _render_live_profile_editor(u_fresh or user, bonus_banner=banner)
        await query.answer(f"✅ سن روی {age_v} سال تنظیم شد.")
        await _safe_edit(query, txt, kb)
        return

    # ── انتخاب صفحه‌بندی‌شده استان ──
    if act == "pp" and len(parts) == 3:
        try:
            page = int(parts[2])
        except ValueError:
            await query.answer("❌ صفحه نامعتبر", show_alert=True)
            return
        total_pages = (len(IRAN_PROVINCES) + _PROVINCES_PER_PAGE - 1) // _PROVINCES_PER_PAGE
        if not (0 <= page < total_pages):
            await query.answer("❌ صفحه نامعتبر", show_alert=True)
            return
        await query.answer()
        txt, kb = _province_page_view(page)
        await _safe_edit(query, txt, kb)
        return

    if act == "pv" and len(parts) == 3:
        try:
            p_idx = int(parts[2])
        except ValueError:
            await query.answer("❌ استان نامعتبر", show_alert=True)
            return
        if not (0 <= p_idx < len(IRAN_PROVINCES)):
            await query.answer("❌ استان نامعتبر", show_alert=True)
            return
        prov_name = IRAN_PROVINCES[p_idx]
        await db.update_user_profile(uid, province=prov_name)
        banner, u_fresh = await _maybe_claim_bonus_banner(uid, bot=getattr(context, "bot", None))
        txt, kb = await _render_live_profile_editor(u_fresh or user, bonus_banner=banner)
        await query.answer(f"✅ استان: {prov_name}")
        await _safe_edit(query, txt, kb)
        return

    # ── منوی عکس و ایمپورت یک‌کلیکی تلگرام ──
    if act == "ph" and len(parts) == 2:
        await query.answer()
        txt, kb = _photo_menu_view(user)
        await _safe_edit(query, txt, kb)
        return

    if act == "phtg" and len(parts) == 2:
        bot = getattr(context, "bot", None)
        if bot is None:
            await query.answer("❌ دسترسی به ربات موقتاً در دسترس نیست.", show_alert=True)
            return
        try:
            photos = await bot.get_user_profile_photos(int(from_user.id), limit=1)
        except TelegramError as exc:
            logger.debug(f"get_user_profile_photos failed: {type(exc).__name__}")
            await query.answer("❌ دریافت عکس از تلگرام ناموفق بود؛ از ارسال دستی استفاده کنید.", show_alert=True)
            return
        if not photos or int(getattr(photos, "total_count", 0) or 0) == 0 or not getattr(photos, "photos", None):
            await query.answer("📭 عکس پروفایل تلگرام شما عمومی نیست یا تنظیم نشده است؛ از «📤 ارسال عکس دلخواه» استفاده کنید.", show_alert=True)
            return
        raw_fid = getattr(photos.photos[0][-1], "file_id", None)
        fid = validate_telegram_photo_file_id(raw_fid)
        if not fid:
            await query.answer("❌ شناسه عکس دریافتی معتبر نبود.", show_alert=True)
            return
        await db.update_user_profile(uid, photo_file_id=fid)
        banner, u_fresh = await _maybe_claim_bonus_banner(uid, bot=getattr(context, "bot", None))
        txt, kb = await _render_live_profile_editor(u_fresh or user, bonus_banner=banner)
        await query.answer("✅ عکس پروفایل تلگرام ذخیره شد!")
        await _safe_edit(query, txt, kb)
        return

    if act == "phdel" and len(parts) == 2:
        if not validate_telegram_photo_file_id(user.get("photo_file_id")):
            await query.answer("عکسی برای حذف ثبت نشده است.", show_alert=True)
            return
        await query.answer()
        await _safe_edit(
            query,
            "⚠️ <b>تایید حذف عکس پروفایل</b>\n\n"
            "آیا مطمئن هستید که می‌خواهید عکس پروفایل خود را حذف کنید؟",
            InlineKeyboardMarkup([
                [
                    styled_button("✅ تایید حذف", callback_data="pf:phdelc", style="danger"),
                    styled_button("❌ انصراف", callback_data="pf:open", style="primary"),
                ]
            ]),
        )
        return

    if act == "phdelc" and len(parts) == 2:
        await db.update_user_profile(uid, photo_file_id=None)
        u_fresh = await db.get_user_by_id(uid) or user
        txt, kb = await _render_live_profile_editor(u_fresh)
        await query.answer("🗑 عکس پروفایل حذف شد.")
        await _safe_edit(query, txt, kb)
        return

    if act == "preview" and len(parts) == 2:
        fid = validate_telegram_photo_file_id(user.get("photo_file_id"))
        if not fid:
            await query.answer("عکسی برای نمایش ثبت نشده است.", show_alert=True)
            return
        bot = getattr(context, "bot", None)
        chat_id = getattr(getattr(query, "message", None), "chat_id", None) or int(from_user.id)
        if bot is None:
            await query.answer("❌ ربات در دسترس نیست.", show_alert=True)
            return
        prev_kb = InlineKeyboardMarkup([
            [styled_button("🗑 بستن پیش‌نمایش", callback_data="pf:delprev", style="danger")]
        ])
        try:
            await bot.send_photo(chat_id=chat_id, photo=fid, reply_markup=prev_kb)
        except (BadRequest, TelegramError) as exc:
            logger.debug(f"profile preview send_photo failed: {type(exc).__name__}")
            await query.answer("❌ این عکس دیگر در تلگرام معتبر نیست؛ لطفاً عکس جدید ثبت کنید.", show_alert=True)
            return
        await query.answer()
        return

    if act == "delprev" and len(parts) == 2:
        msg = getattr(query, "message", None)
        if msg is not None and hasattr(msg, "delete"):
            try:
                await msg.delete()
            except Exception:
                pass
        await query.answer()
        return

    # ── پاک کردن بیوگرافی ──
    if act == "biodel" and len(parts) == 2:
        if not (user.get("bio") or "").strip():
            await query.answer("بیوگرافی‌ای برای حذف ثبت نشده است.", show_alert=True)
            return
        if context and getattr(context, "user_data", None) is not None:
            context.user_data.pop("profile_input", None)
        await query.answer()
        await _safe_edit(
            query,
            "⚠️ <b>تایید حذف بیوگرافی</b>\n\n"
            "آیا مطمئن هستید که می‌خواهید بیوگرافی خود را پاک کنید؟",
            InlineKeyboardMarkup([
                [
                    styled_button("✅ تایید حذف", callback_data="pf:biodelc", style="danger"),
                    styled_button("❌ انصراف", callback_data="pf:open", style="primary"),
                ]
            ]),
        )
        return

    if act == "biodelc" and len(parts) == 2:
        await db.update_user_profile(uid, bio=None)
        u_fresh = await db.get_user_by_id(uid) or user
        txt, kb = await _render_live_profile_editor(u_fresh)
        await query.answer("🗑 بیوگرافی پاک شد.")
        await _safe_edit(query, txt, kb)
        return

    # ── ورود به حالت دریافت ورودی (`nickname`, `bio`, `photo`) ──
    if act in ("nick", "bio", "phup") and len(parts) == 2:
        if context and getattr(context, "user_data", None) is not None:
            field_map = {"nick": "nickname", "bio": "bio", "phup": "photo"}
            context.user_data["profile_input"] = {
                "field": field_map[act],
                "expires_at": time.monotonic() + PROFILE_INPUT_TTL_SECONDS,
            }
        cancel_rows = []
        if act == "bio" and user.get("bio"):
            cancel_rows.append([styled_button("🗑 حذف بیوگرافی", callback_data="pf:biodel", style="danger")])
        cancel_rows.append([styled_button("❌ انصراف", callback_data="pf:cancel_in", style="danger")])
        prompts = {
            "nick": (
                "✏️ <b>تغییر نام نمایشی</b>\n\n"
                "نام جدید را ارسال کنید (۲ تا ۲۴ کاراکتر، بدون @، لینک یا شماره):"
            ),
            "bio": (
                "📝 <b>بیوگرافی کوتاه (اختیاری)</b>\n\n"
                "متن بیوگرافی را بفرستید (حداکثر ۱۲۰ کاراکتر، بدون @، لینک یا شماره):"
            ),
            "phup": (
                "📤 <b>ارسال عکس پروفایل</b>\n\n"
                "لطفاً عکس خود را به‌صورت <b>عکس معمولی تلگرام</b> بفرستید (فایل/ویدیو/استیکر پذیرفته نمی‌شود):"
            ),
        }
        await query.answer()
        await _safe_edit(query, prompts[act], InlineKeyboardMarkup(cancel_rows))
        return

    await query.answer("❌ دستور نامعتبر", show_alert=True)


async def handle_profile_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """
    دریافت و اعتبارسنجی امن ورودی‌های متنی/عکسی پروفایل در چت خصوصی.
    خروجی True یعنی پیام مصرف شده است؛ False یعنی نباید تداخلی با سایر هندلرها ایجاد کند.
    """
    chat = getattr(update, "effective_chat", None)
    if not chat or getattr(chat, "type", None) != "private":
        return False
    user_data = getattr(context, "user_data", None)
    if not isinstance(user_data, dict):
        return False

    state = user_data.get("profile_input")
    if not isinstance(state, dict):
        return False

    if any(user_data.get(k) for k in _HIGHER_PRIORITY_STATES):
        user_data.pop("profile_input", None)
        return False

    exp = float(state.get("expires_at") or 0.0)
    if time.monotonic() > exp:
        user_data.pop("profile_input", None)
        return False

    msg = getattr(update, "message", None)
    tg_user = getattr(update, "effective_user", None)
    if msg is None or tg_user is None:
        return False

    user = await db.get_user(int(tg_user.id))
    if user is None or bool(user.get("is_banned")):
        user_data.pop("profile_input", None)
        if user and bool(user.get("is_banned")):
            await msg.reply_text("⛔ حساب شما مسدود است.")
            return True
        return False

    uid = int(user["id"])
    field = str(state.get("field") or "")

    # ── ورودی عکس (فقط PhotoSize فشرده تلگرام، صفر اعتماد به caption، صفر ذخیره دیسک) ──
    if field == "photo":
        has_bad_media = any([
            getattr(msg, "document", None),
            getattr(msg, "video", None),
            getattr(msg, "animation", None),
            getattr(msg, "sticker", None),
            getattr(msg, "audio", None),
            getattr(msg, "voice", None),
        ])
        photos = getattr(msg, "photo", None)
        if not photos or has_bad_media:
            await msg.reply_text(
                "❌ فقط ارسال عکس معمولی تلگرام مجاز است (ارسال فایل، ویدیو، استیکر یا متن پذیرفته نمی‌شود)."
            )
            return True

        fid = validate_telegram_photo_file_id(getattr(photos[-1], "file_id", None))
        if not fid:
            await msg.reply_text("❌ شناسه عکس نامعتبر است. لطفاً عکس دیگری ارسال کنید.")
            return True

        # پاک‌سازی هم‌زمان قبل از DB write برای مقابله با race آلبوم‌های چندعکسی
        user_data.pop("profile_input", None)
        await db.update_user_profile(uid, photo_file_id=fid)
        banner, u_fresh = await _maybe_claim_bonus_banner(uid, bot=getattr(context, "bot", None))
        txt, kb = await _render_live_profile_editor(u_fresh or user, bonus_banner=banner)
        await msg.reply_text(txt, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
        return True

    # ── ورودی متنی (nickname / bio) ──
    if field in ("nickname", "bio"):
        raw_txt = getattr(msg, "text", None)
        if not isinstance(raw_txt, str):
            await msg.reply_text("❌ لطفاً فقط پیام متنی ارسال کنید.")
            return True
        if has_forbidden_entities(msg):
            await msg.reply_text("❌ استفاده از لینک، منشن، شماره یا ایمیل مخفی در متن مجاز نیست.")
            return True

        clean_val, err = (
            validate_nickname(raw_txt) if field == "nickname" else validate_bio(raw_txt)
        )
        if err or clean_val is None:
            logger.debug(
                "profile %s rejected user=%s sample=%s",
                field,
                uid,
                sanitize_log_value(raw_txt),
            )
            await msg.reply_text(err or "❌ مقدار واردشده نامعتبر است.")
            return True

        user_data.pop("profile_input", None)
        await db.update_user_profile(uid, **{field: clean_val})
        banner, u_fresh = await _maybe_claim_bonus_banner(uid, bot=getattr(context, "bot", None))
        txt, kb = await _render_live_profile_editor(u_fresh or user, bonus_banner=banner)
        await msg.reply_text(txt, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
        return True

    user_data.pop("profile_input", None)
    return False
