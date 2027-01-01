"""
پنل اینلاین، دکمه‌ها و حلقه پس‌زمینه تایمر چالش کاپلی/رفاقتی (`.کارت`, Phase 35):
  • دعوت‌نامه اینلاین با انتخاب حالت (`💑 کاپلی` / `🤝 رفاقتی`) و دکمه‌های قبول/رد اختصاصی پارتنر
  • پنل آشتی زمان‌دار (`24h` / `12h` / `6h` + هشدار جدی در کارت ۳+) بدون افت تایمر به عدد منفی
  • دکمه‌های بستن پرونده (`🤝 آشتی کردیم` / `🕊 بخشیدم`) محدود به قربانی + آرشیو جمله‌ها با بازگشت
  • نوسازی خودکار پنل‌های باز با قدمت `>= 3h` هر ۳۰ دقیقه در پس‌زمینه بدون مصرف بیش‌ازحد Rate Limit
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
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
from telegram.error import BadRequest, Forbidden, RetryAfter
from telegram.ext import ContextTypes

from bot.ui_theme import styled_button
from core import runtime
from database import db

logger = logging.getLogger("bot.card_challenge_panel")

_NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
_BIDI_TRANS = str.maketrans(
    "", "", "\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
)

CARD_INLINE_PATTERN = re.compile(r"^card:(?:inv|pnl):(\d+)$")
_POLL_INTERVAL_SECONDS = 1800
_STALE_REFRESH_AGE = timedelta(hours=3)


def _clean_plain_text(val: str | None, fallback: str = "کاربر", max_len: int = 48) -> str:
    txt = str(val or "").translate(_BIDI_TRANS)
    txt = " ".join(txt.split()).strip()
    return (txt[:max_len] or fallback)


def _h_bidi(val: str | None, fallback: str = "کاربر", max_len: int = 48) -> str:
    clean = _clean_plain_text(val, fallback=fallback, max_len=max_len)
    return f"\u2068{html.escape(clean)}\u2069"


def _h_body(val: str | None, max_len: int = 200) -> str:
    txt = str(val or "").translate(_BIDI_TRANS).strip()[:max_len]
    return html.escape(txt)


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def mode_meta(mode: str | None) -> tuple[str, str]:
    if str(mode or "couple").lower() == "couple":
        return "💑", "کاپلی"
    return "🤝", "رفاقتی"


def format_card_remaining_timer(
    deadline: datetime | None,
    *,
    now_utc: datetime | None = None,
) -> tuple[str, bool]:
    """برگرداندن متن تایمر همیشه غیرمنفی برای پرونده باز."""
    dl = _as_utc(deadline)
    if dl is None:
        return "⏳ زمان نامشخص", False
    now = datetime.now(timezone.utc) if now_utc is None else _as_utc(now_utc)
    secs = int((dl - now).total_seconds())
    if secs <= 0:
        return "⏰ مهلت تموم شد! هنوز پرونده بازه...", True
    hrs = secs // 3600
    mins = (secs % 3600) // 60
    if hrs > 0:
        return f"⏳ {hrs} ساعت و {mins} دقیقه مانده", False
    if mins > 0:
        return f"⏳ {mins} دقیقه مانده", False
    return f"⏳ {max(1, secs)} ثانیه مانده", False


def format_party_label(challenge: dict | None, target_user_id: int | None) -> str:
    """نمایش لقب سفارشی (بولد و ایزوله BiDi بدون پسوند «ـت») یا برچسب پیش‌فرض حالت چالش."""
    mode = str((challenge or {}).get("mode") or "couple").lower()
    default_label = "پارتنرت" if mode == "couple" else "رفیقت"
    if not challenge or target_user_id is None:
        return default_label
    t_id = int(target_user_id)
    oid = int(challenge.get("owner_id") or 0)
    pid = int(challenge.get("partner_id") or 0)
    raw_nick: str | None = None
    if t_id == oid:
        raw_nick = challenge.get("owner_nickname")
    elif t_id == pid:
        raw_nick = challenge.get("partner_nickname")
    clean = str(raw_nick or "").translate(_BIDI_TRANS)
    clean = " ".join(clean.split()).strip()[:25].strip()
    if clean:
        return f"<b>\u2068{html.escape(clean)}\u2069</b>"
    return default_label


def has_custom_nickname(challenge: dict | None, target_user_id: int | None) -> bool:
    if not challenge or target_user_id is None:
        return False
    t_id = int(target_user_id)
    raw = None
    if t_id == int(challenge.get("owner_id") or 0):
        raw = challenge.get("owner_nickname")
    elif t_id == int(challenge.get("partner_id") or 0):
        raw = challenge.get("partner_nickname")
    return bool(str(raw or "").translate(_BIDI_TRANS).strip())


def build_open_panel_lock_warning(challenge: dict | None, victim_id: int | None) -> str:
    """متن هشدار قفل پرونده باز با پشتیبانی از لقب سفارشی طرف مقابل."""
    label = format_party_label(challenge, victim_id)
    mode = str((challenge or {}).get("mode") or "couple").lower()
    if mode == "couple":
        return f"⚠️ هنوز از دل {label} درنیاوردی! اول پرونده‌ی بازِ خودت رو ببند، بعد کارت بده 😉"
    return f"⚠️ هنوز با {label} تصفیه نکردی! اول پرونده‌ی بازِ خودت رو ببند، بعد کارت بده 😉"


def _name_for_id(challenge: dict, uid: int | None) -> str:
    if uid is None:
        return _h_bidi("کاربر")
    if has_custom_nickname(challenge, uid):
        return format_party_label(challenge, uid)
    if int(uid) == int(challenge.get("owner_id") or 0):
        return _h_bidi(challenge.get("owner_name"), fallback=f"کاربر {uid}")
    if int(uid) == int(challenge.get("partner_id") or 0):
        return _h_bidi(challenge.get("partner_name"), fallback=f"کاربر {uid}")
    return _h_bidi(f"کاربر {uid}")


def _participant_names(challenge: dict) -> tuple[str, str]:
    owner_name = _name_for_id(challenge, challenge.get("owner_id"))
    partner_name = _name_for_id(challenge, challenge.get("partner_id"))
    return owner_name, partner_name


def build_invite_card(challenge: dict) -> tuple[str, InlineKeyboardMarkup]:
    """ساخت متن و دکمه‌های کارت دعوت‌نامه چالش کاپلی/رفاقتی."""
    cid = int(challenge["id"])
    mode = str(challenge.get("mode") or "couple")
    m_emoji, m_label = mode_meta(mode)
    owner_disp, partner_disp = _participant_names(challenge)

    text = (
        f"💌 <b>دعوت‌نامه چالش {m_emoji} {m_label}</b>\n\n"
        f"👤 <b>فرستنده:</b> {owner_disp}\n"
        f"🎯 <b>مخاطب:</b> {partner_disp}\n"
        f"🏷 <b>حالت فعلی:</b> {m_emoji} {m_label}\n\n"
        "📌 <b>قانون بازی دوطرفه:</b>\n"
        "• هر وقت یکی از طرفین سوتی داد یا دلخوری پیش اومد، روی پیامش ریپلای بزنید و "
        "<code>.کارت</code> (یا <code>.کارت یادداشت</code>) بفرستید.\n"
        "• اگر طرف مقابل تیکت داشت ۱ تیکت کم میشه؛ وگرنه پنل آشتی زمان‌دار باز میشه و "
        "تا بسته شدن پرونده، مقصر نمی‌تونه کارت بده.\n"
        "• ۱۴ روز بدون کارت جدید = ریست خودکار امتیازها!\n\n"
        "👇 برای شروع، مخاطب دعوت را تایید کند:"
    )

    c_lbl = "✓ 💑 کاپلی" if mode == "couple" else "💑 کاپلی"
    f_lbl = "✓ 🤝 رفاقتی" if mode == "friend" else "🤝 رفاقتی"
    kb = InlineKeyboardMarkup([
        [
            styled_button(c_lbl, callback_data=f"card:mode:{cid}:couple", style="primary" if mode == "couple" else None),
            styled_button(f_lbl, callback_data=f"card:mode:{cid}:friend", style="primary" if mode == "friend" else None),
        ],
        [
            styled_button("✅ قبول چالش", callback_data=f"card:acc:{cid}", style="success"),
            styled_button("❌ رد کردن", callback_data=f"card:dec:{cid}", style="danger"),
        ],
    ])
    return text, kb


def build_open_panel_card(
    challenge: dict,
    latest_quote: dict | None = None,
    *,
    now_utc: datetime | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """ساخت متن و دکمه‌های پنل آشتی زمان‌دار برای پرونده باز."""
    cid = int(challenge["id"])
    m_emoji, m_label = mode_meta(challenge.get("mode"))
    owner_disp, partner_disp = _participant_names(challenge)
    offender_id = challenge.get("open_panel_offender_id")
    victim_id = challenge.get("open_panel_victim_id")
    offender_disp = _name_for_id(challenge, offender_id)
    victim_disp = _name_for_id(challenge, victim_id)

    if offender_id is not None and int(offender_id) == int(challenge.get("owner_id") or 0):
        strike_count = int(challenge.get("owner_strikes") or 1)
    else:
        strike_count = int(challenge.get("partner_strikes") or 1)
    strike_count = max(1, strike_count)

    timer_text, _ = format_card_remaining_timer(challenge.get("open_panel_deadline"), now_utc=now_utc)
    warn_line = ""
    if strike_count >= 3:
        warn_line = "\n⚠️ <b>هشدار جدی:</b> کارت سوم به بالا! وقت آشتی خیلی محدوده و دلخوری بالاست!\n"

    quote_block = ""
    if latest_quote:
        replied = str(latest_quote.get("replied_text") or "").strip()
        note = str(latest_quote.get("note") or "").strip()
        if replied:
            quote_block += f"\n<blockquote>{_h_body(replied, max_len=200)}</blockquote>\n"
        if note:
            quote_block += f"📝 <b>یادداشت:</b> \u2068{_h_body(note, max_len=150)}\u2069\n"

    o_tk = int(challenge.get("owner_tickets") or 0)
    p_tk = int(challenge.get("partner_tickets") or 0)
    c_score = int(challenge.get("challenge_score") or 0)
    mode = str(challenge.get("mode") or "couple").lower()

    text = (
        f"💌 <b>پرونده باز چالش {m_emoji} {m_label}</b>\n\n"
        f"🚨 <b>کارت شماره {strike_count}</b> برای {offender_disp}\n"
        f"🛡 <b>شاکی:</b> {victim_disp}\n"
        f"{timer_text}"
        f"{warn_line}"
        f"{quote_block}\n"
        f"⭐ <b>امتیاز چالش:</b> <b>{c_score}</b>\n"
        f"🎟 <b>بلیط‌ها:</b> {owner_disp} ({o_tk}) — ({p_tk}) {partner_disp}\n"
        "🔒 <i>تا وقتی این پرونده باز است، طرف مقابل نمی‌تواند کارت جدید بدهد.</i>"
    )

    bonus_lbl = (
        "🎟 عالی از دلم درآورد (+۱ بلیط)"
        if mode == "couple"
        else "🎟 دمش گرم جبران کرد (+۱ بلیط)"
    )
    rec_lbl = "🤝 آشتی کردیم" if mode == "couple" else "🕊 بخشیدم"
    kb = InlineKeyboardMarkup([
        [styled_button(bonus_lbl, callback_data=f"card:res:{cid}:bonus", style="success")],
        [
            styled_button(rec_lbl, callback_data=f"card:res:{cid}:reconcile", style="primary"),
            styled_button("😶 بیخیالش", callback_data=f"card:res:{cid}:dismiss", style="danger"),
        ],
        [
            styled_button("⏳ آپدیت تایمر", callback_data=f"card:ref:{cid}"),
            styled_button("📜 آرشیو جمله‌ها", callback_data=f"card:arch:{cid}:0"),
        ],
    ])
    return text, kb


def build_ticket_reward_message(
    challenge: dict,
    recipient_id: int,
    new_balance: int,
    *,
    reason: str = "",
) -> str:
    """پیام تایید اعطای بلیط جایزه (`.بلیط`) به طرف مقابل همراه با امتیاز چالش."""
    recipient_lbl = format_party_label(challenge, recipient_id)
    c_score = int(challenge.get("challenge_score") or 0)
    text = (
        f"🎟 یک بلیط جایزه به {recipient_lbl} داده شد! "
        f"(موجودی بلیط: <b>{int(new_balance)}</b> | +۱۰ امتیاز چالش، ⭐ امتیاز فعلی: <b>{c_score}</b>)"
    )
    clean_reason = str(reason or "").translate(_BIDI_TRANS).strip()[:150]
    if clean_reason:
        text += f"\n<blockquote>{html.escape(clean_reason)}</blockquote>"
    return text


def build_close_outcome_banner(
    challenge: dict,
    *,
    outcome: str,
    offender_id: int | None = None,
) -> str:
    """ساخت متن نتیجه بستن پرونده برای چهار حالت `bonus` / `reconcile` / `dismiss` / `expired`."""
    mode = str(challenge.get("mode") or "couple").lower()
    if outcome == "bonus":
        off_lbl = format_party_label(challenge, offender_id)
        if offender_id is not None and int(offender_id) == int(challenge.get("owner_id") or 0):
            off_tk = int(challenge.get("owner_tickets") or 0)
        else:
            off_tk = int(challenge.get("partner_tickets") or 0)
        title = "عالی از دلت درآورد!" if mode == "couple" else "دمش گرم جبران کرد!"
        return (
            f"🎟 <b>{title}</b> (+۱۰ امتیاز چالش · +۱ بلیط به {off_lbl}، "
            f"موجودی بلیط: <b>{off_tk}</b>)"
        )
    if outcome == "dismiss":
        return "😶 <b>پرونده با بیخیالی بسته شد!</b> (-۱۰ امتیاز چالش)"
    if outcome == "expired":
        return "⏰ <b>مهلت تموم شد و پرونده خودکار بسته شد (-۱۰ امتیاز چالش)</b>"
    rec_title = "آشتی ثبت شد!" if mode == "couple" else "بخشش ثبت شد!"
    return f"🤝 <b>{rec_title}</b> (+۵ امتیاز چالش)"


def build_resolved_status_card(
    challenge: dict,
    *,
    resolution_banner: str = "",
) -> tuple[str, InlineKeyboardMarkup]:
    """کارت وضعیت پس از بسته شدن پرونده یا بازگشت از آرشیو بدون پرونده باز."""
    cid = int(challenge["id"])
    m_emoji, m_label = mode_meta(challenge.get("mode"))
    owner_disp, partner_disp = _participant_names(challenge)
    o_tk = int(challenge.get("owner_tickets") or 0)
    p_tk = int(challenge.get("partner_tickets") or 0)
    o_rec = int(challenge.get("owner_cards_received") or 0)
    p_rec = int(challenge.get("partner_cards_received") or 0)
    c_score = int(challenge.get("challenge_score") or 0)
    top = f"{resolution_banner}\n\n" if resolution_banner else ""
    status_fa = "فعال ✅" if challenge.get("status") == "active" else "پایان‌یافته 🏁"

    text = (
        f"{top}"
        f"💌 <b>وضعیت چالش {m_emoji} {m_label}</b> ({status_fa})\n\n"
        f"⭐ <b>امتیاز چالش:</b> <b>{c_score}</b>\n"
        f"• {owner_disp}: {o_tk} تیکت فعلی (کل کارت‌های دریافتی: {o_rec})\n"
        f"• {partner_disp}: {p_tk} تیکت فعلی (کل کارت‌های دریافتی: {p_rec})\n\n"
        "🔓 پرونده باز وجود ندارد و هر دو طرف مجاز به ارسال کارت هستند."
    )
    kb = InlineKeyboardMarkup([
        [styled_button("📜 آرشیو جمله‌ها", callback_data=f"card:arch:{cid}:0")],
    ])
    return text, kb


def build_deduct_card_text(challenge: dict, quote: dict, *, giver_id: int, offender_id: int) -> str:
    """متن کارت ثبت‌شده هنگام کسر تیکت دوطرفه (بدون باز کردن پرونده جدید)."""
    m_emoji, m_label = mode_meta(challenge.get("mode"))
    giver_disp = _name_for_id(challenge, giver_id)
    offender_disp = _name_for_id(challenge, offender_id)
    o_tk = int(challenge.get("owner_tickets") or 0)
    p_tk = int(challenge.get("partner_tickets") or 0)
    c_score = int(challenge.get("challenge_score") or 0)
    owner_disp, partner_disp = _participant_names(challenge)

    if int(offender_id) == int(challenge.get("owner_id") or 0):
        rem = o_tk
    else:
        rem = p_tk

    quote_block = ""
    replied = str(quote.get("replied_text") or "").strip()
    note = str(quote.get("note") or "").strip()
    if replied:
        quote_block += f"\n<blockquote>{_h_body(replied, max_len=200)}</blockquote>\n"
    if note:
        quote_block += f"📝 <b>یادداشت:</b> \u2068{_h_body(note, max_len=150)}\u2069\n"

    balance_note = (
        "⚖️ تیکت‌های باقیمانده صفر شد و حساب برابر شد!"
        if rem == 0
        else f"➖ ۱ تیکت از {offender_disp} کم شد (باقیمانده: {rem})."
    )
    return (
        f"💳 <b>کارت دوطرفه {m_emoji} {m_label}</b>\n\n"
        f"🛡 <b>ثبت توسط:</b> {giver_disp}\n"
        f"🎯 <b>مخاطب:</b> {offender_disp}\n"
        f"{balance_note}"
        f"{quote_block}\n"
        f"⭐ <b>امتیاز چالش:</b> <b>{c_score}</b> | 🎟 {owner_disp} ({o_tk}) — ({p_tk}) {partner_disp}"
    )


def build_archive_card(
    challenge: dict,
    quotes: list[dict],
    total: int,
    *,
    page: int = 0,
    per_page: int = 6,
) -> tuple[str, InlineKeyboardMarkup]:
    """نمای اینلاین آرشیو نقل‌قول‌ها و یادداشت‌های چالش با دکمه بازگشت."""
    cid = int(challenge["id"])
    m_emoji, m_label = mode_meta(challenge.get("mode"))
    total_pages = max(1, (total + per_page - 1) // per_page)
    cur_page = max(0, min(page, total_pages - 1))

    if not quotes:
        body = "📭 هنوز هیچ کارت یا نقل‌قولی در این چالش ثبت نشده است."
    else:
        chunks: list[str] = []
        start_idx = cur_page * per_page + 1
        for idx, q in enumerate(quotes, start=start_idx):
            giver_disp = _name_for_id(challenge, q.get("giver_id"))
            tag = "➖ کسر تیکت" if q.get("consumed_ticket") else "🚨 کارت"
            line = f"{idx}. {tag} توسط {giver_disp}"
            replied = str(q.get("replied_text") or "").strip()
            note = str(q.get("note") or "").strip()
            if replied:
                line += f"\n<blockquote>{_h_body(replied, max_len=140)}</blockquote>"
            if note:
                line += f"\n📝 \u2068{_h_body(note, max_len=120)}\u2069"
            chunks.append(line)
        body = "\n\n".join(chunks)

    text = (
        f"📜 <b>آرشیو جمله‌های چالش {m_emoji} {m_label}</b> "
        f"(صفحه {cur_page + 1} از {total_pages})\n\n"
        f"{body}"
    )

    rows: list[list] = []
    nav_row: list = []
    if cur_page > 0:
        nav_row.append(styled_button("◀️ قبلی", callback_data=f"card:arch:{cid}:{cur_page - 1}"))
    if cur_page + 1 < total_pages:
        nav_row.append(styled_button("▶️ بعدی", callback_data=f"card:arch:{cid}:{cur_page + 1}"))
    if nav_row:
        rows.append(nav_row)
    rows.append([styled_button("🔙 بازگشت به پنل", callback_data=f"card:back:{cid}")])
    return text, InlineKeyboardMarkup(rows)


async def edit_open_panel_in_place(
    bot,
    challenge: dict,
    latest_quote: dict | None = None,
    *,
    now_utc: datetime | None = None,
) -> bool:
    """ویرایش پیام پنل باز فعلی (اینلاین یا پیام ربات) بدون ساخت پیام تکراری."""
    if bot is None or not challenge:
        return False
    cid = int(challenge["id"])
    if latest_quote is None:
        qs, _ = await db.list_card_challenge_quotes(cid, limit=1, offset=0)
        latest_quote = qs[0] if qs else None

    text, kb = build_open_panel_card(challenge, latest_quote, now_utc=now_utc)
    imid = challenge.get("open_panel_inline_msg_id")
    chat_id = challenge.get("open_panel_chat_id")
    msg_id = challenge.get("open_panel_msg_id")

    try:
        if imid:
            await bot.edit_message_text(
                inline_message_id=str(imid),
                text=text,
                parse_mode="HTML",
                reply_markup=kb,
                link_preview_options=_NO_PREVIEW,
            )
            await db.touch_card_challenge_panel_refresh(cid, now_utc=now_utc)
            return True
        if chat_id is not None and msg_id is not None:
            await bot.edit_message_text(
                chat_id=int(chat_id),
                message_id=int(msg_id),
                text=text,
                parse_mode="HTML",
                reply_markup=kb,
                link_preview_options=_NO_PREVIEW,
            )
            await db.touch_card_challenge_panel_refresh(cid, now_utc=now_utc)
            return True
    except BadRequest as exc:
        msg_l = str(exc).lower()
        if "message is not modified" in msg_l:
            await db.touch_card_challenge_panel_refresh(cid, now_utc=now_utc)
            return True
        if "not found" in msg_l or "message_id_invalid" in msg_l or "chat not found" in msg_l:
            await db.touch_card_challenge_panel_refresh(cid, now_utc=now_utc)
            return False
        logger.debug("card panel edit BadRequest cid=%s: %s", cid, exc)
    except RetryAfter:
        raise
    except Forbidden:
        await db.touch_card_challenge_panel_refresh(cid, now_utc=now_utc)
    except Exception as exc:
        logger.debug("card panel edit failed cid=%s: %s: %s", cid, type(exc).__name__, exc)
    return False


# ═══════════════════════════════════════════════════════════════════
# هندلرهای InlineQuery / ChosenInlineResult / CallbackQuery
# ═══════════════════════════════════════════════════════════════════


async def on_card_inline_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """ساخت کارت اینلاین دعوت (`card:inv:<id>`) یا پنل باز (`card:pnl:<id>`)."""
    iq = update.inline_query
    if not iq or not iq.from_user:
        return
    q_text = (iq.query or "").strip()
    m = CARD_INLINE_PATTERN.match(q_text)
    if not m:
        await iq.answer([], cache_time=0, is_personal=True)
        return

    kind = q_text.split(":", 2)[1]
    cid = int(m.group(1))
    uid = int(iq.from_user.id)

    ch = await db.get_card_challenge_by_id(cid)
    if not ch or uid not in (int(ch["owner_id"]), int(ch["partner_id"])):
        await iq.answer([], cache_time=0, is_personal=True)
        return

    if kind == "inv":
        if ch.get("status") != "pending":
            await iq.answer([], cache_time=0, is_personal=True)
            return
        text, kb = build_invite_card(ch)
        m_emoji, m_label = mode_meta(ch.get("mode"))
        article = InlineQueryResultArticle(
            id=f"card:inv:{cid}",
            title=f"💌 دعوت‌نامه چالش {m_emoji} {m_label}",
            description=f"ارسال دعوت‌نامه برای {_clean_plain_text(ch.get('partner_name'))}",
            input_message_content=InputTextMessageContent(
                message_text=text,
                parse_mode="HTML",
                link_preview_options=_NO_PREVIEW,
            ),
            reply_markup=kb,
        )
        await iq.answer([article], cache_time=0, is_personal=True)
        return

    # kind == "pnl"
    if ch.get("status") != "active" or ch.get("open_panel_offender_id") is None:
        await iq.answer([], cache_time=0, is_personal=True)
        return

    qs, _ = await db.list_card_challenge_quotes(cid, limit=1, offset=0)
    latest_q = qs[0] if qs else None
    text, kb = build_open_panel_card(ch, latest_q)
    article = InlineQueryResultArticle(
        id=f"card:pnl:{cid}",
        title="💌 کارت چالش — پرونده باز آشتی",
        description=f"مقصر: {_clean_plain_text(ch.get('partner_name') if ch.get('open_panel_offender_id') == ch.get('partner_id') else ch.get('owner_name'))}",
        input_message_content=InputTextMessageContent(
            message_text=text,
            parse_mode="HTML",
            link_preview_options=_NO_PREVIEW,
        ),
        reply_markup=kb,
    )
    await iq.answer([article], cache_time=0, is_personal=True)


async def on_card_chosen_inline_result(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """ثبت `inline_message_id` پس از ارسال کارت پنل باز برای آپدیت‌های بعدی تایمر."""
    res = update.chosen_inline_result
    if not res or not res.from_user:
        return
    rid = str(res.result_id or "").strip()
    imid = str(res.inline_message_id or "").strip()
    if not rid.startswith("card:pnl:") or not imid:
        return
    try:
        cid = int(rid.split(":", 2)[2])
    except ValueError:
        return
    ch = await db.get_card_challenge_by_id(cid)
    if not ch or int(res.from_user.id) not in (int(ch["owner_id"]), int(ch["partner_id"])):
        return
    if ch.get("open_panel_offender_id") is None:
        return
    await db.set_card_challenge_panel_message(cid, inline_msg_id=imid)


async def _safe_edit_cb_message(
    query,
    text: str,
    kb: InlineKeyboardMarkup | None = None,
    *,
    toast: str = "",
) -> None:
    try:
        await query.edit_message_text(
            text=text,
            parse_mode="HTML",
            reply_markup=kb,
            link_preview_options=_NO_PREVIEW,
        )
    except BadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            logger.debug("card cb edit BadRequest: %s", exc)
    except Exception as exc:
        logger.debug("card cb edit error: %s: %s", type(exc).__name__, exc)
    if toast:
        try:
            await query.answer(toast)
        except Exception:
            pass


async def cb_card_challenge(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """مسیریاب دکمه‌های شیشه‌ای `card:*` (حالت دعوت، قبول/رد، حل پرونده، تایمر، آرشیو)."""
    q = update.callback_query
    if not q or not q.from_user or not q.data:
        return
    data = q.data.strip()
    parts = data.split(":")
    if len(parts) < 3 or parts[0] != "card":
        return

    action = parts[1]
    try:
        cid = int(parts[2])
    except ValueError:
        await q.answer("⚠️ شناسه چالش نامعتبر است.", show_alert=True)
        return

    uid = int(q.from_user.id)
    ch = await db.get_card_challenge_by_id(cid, expire_due=False)
    if not ch:
        await q.answer("⚠️ این چالش یافت نشد یا حذف شده است.", show_alert=True)
        return

    if uid not in (int(ch["owner_id"]), int(ch["partner_id"])):
        await q.answer("⛔ این کارت مربوط به چالش شما نیست!", show_alert=True)
        return

    if action == "mode" and len(parts) >= 4:
        mode = parts[3]
        if uid != int(ch["owner_id"]):
            await q.answer("⚠️ فقط فرستنده دعوت‌نامه می‌تواند حالت را تغییر دهد.", show_alert=True)
            return
        if ch.get("status") != "pending":
            await q.answer("⚠️ چالش قبلاً تایید یا بسته شده است.", show_alert=True)
            return
        updated = await db.update_card_challenge_mode(cid, uid, mode)
        if not updated:
            await q.answer("⚠️ تغییر حالت ممکن نبود.", show_alert=True)
            return
        text, kb = build_invite_card(updated)
        await _safe_edit_cb_message(q, text, kb, toast="✅ حالت چالش به‌روزرسانی شد.")
        return

    if action in ("acc", "dec"):
        if uid != int(ch["partner_id"]):
            await q.answer("⛔ فقط طرف دعوت‌شده می‌تواند این دعوت‌نامه را تایید یا رد کند.", show_alert=True)
            return
        responder_name = _clean_plain_text(
            f"{q.from_user.first_name or ''} {q.from_user.last_name or ''}".strip() or ch.get("partner_name"),
            fallback="کاربر",
        )
        res = await db.respond_card_challenge_invite(
            cid, uid, accept=(action == "acc"), responder_name=responder_name
        )
        if not res.get("ok"):
            err = res.get("error")
            if err == "not_pending":
                await q.answer("⚠️ این دعوت‌نامه قبلاً تعیین تکلیف شده است.", show_alert=True)
                return
            if err == "reverse_exists":
                await q.answer("⚠️ بین شما دو نفر چالش فعال دیگری ثبت شده است.", show_alert=True)
                return
            await q.answer("⚠️ ثبت پاسخ دعوت‌نامه ممکن نشد.", show_alert=True)
            return

        updated = res["challenge"]
        m_emoji, m_label = mode_meta(updated.get("mode"))
        owner_disp, partner_disp = _participant_names(updated)
        if action == "acc":
            txt = (
                f"✅ <b>چالش {m_emoji} {m_label} رسماً شروع شد!</b>\n\n"
                f"👥 بین {owner_disp} و {partner_disp}\n\n"
                "💬 از الان هر کدوم روی پیام طرف مقابل ریپلای بزنید و <code>.کارت</code> "
                "(یا <code>.کارت یادداشت</code>) رو بفرستید، کارت ثبت میشه!"
            )
            await _safe_edit_cb_message(q, txt, None, toast="🎉 چالش فعال شد!")
        else:
            txt = (
                f"❌ <b>دعوت‌نامه چالش {m_emoji} {m_label} رد شد.</b>\n\n"
                f"👤 دعوت از طرف {owner_disp} برای {partner_disp} لغو گردید."
            )
            await _safe_edit_cb_message(q, txt, None, toast="دعوت‌نامه رد شد.")
        return

    if action == "res" and len(parts) >= 4:
        outcome = parts[3] if parts[3] in ("bonus", "reconcile", "dismiss", "keep", "forgive") else "reconcile"
        if ch.get("open_panel_offender_id") is None:
            text, kb = build_resolved_status_card(ch)
            await _safe_edit_cb_message(q, text, kb, toast="✅ این پرونده قبلاً بسته شده است.")
            return
        res = await db.resolve_card_challenge_panel(cid, uid, outcome=outcome)
        if not res.get("ok"):
            err = res.get("error")
            if err == "not_victim":
                await q.answer(
                    "🔒 فقط کسی که کارت را داده می‌تواند این پرونده را ببندد!",
                    show_alert=True,
                )
                return
            if err == "expired":
                banner = build_close_outcome_banner(res["challenge"], outcome="expired")
                text, kb = build_resolved_status_card(res["challenge"], resolution_banner=banner)
                await _safe_edit_cb_message(q, text, kb)
                await q.answer(
                    "⏰ مهلت تموم شد و پرونده خودکار بسته شد (-۱۰ امتیاز چالش)",
                    show_alert=True,
                )
                return
            if err == "no_open_panel":
                text, kb = build_resolved_status_card(res.get("challenge") or ch)
                await _safe_edit_cb_message(q, text, kb, toast="✅ این پرونده قبلاً بسته شده است.")
                return
            await q.answer("⚠️ بستن پرونده ممکن نبود.", show_alert=True)
            return
        updated = res["challenge"]
        banner = build_close_outcome_banner(
            updated,
            outcome=res["outcome"],
            offender_id=res.get("offender_id"),
        )
        text, kb = build_resolved_status_card(updated, resolution_banner=banner)
        await _safe_edit_cb_message(q, text, kb, toast="✅ پرونده بسته شد.")
        return

    if action == "ref":
        expired_info = await db.expire_card_challenge_panel_if_due(cid)
        if expired_info is not None:
            exp_ch = expired_info["challenge"]
            banner = build_close_outcome_banner(exp_ch, outcome="expired")
            text, kb = build_resolved_status_card(exp_ch, resolution_banner=banner)
            await _safe_edit_cb_message(q, text, kb)
            await q.answer(
                "⏰ مهلت تموم شد و پرونده خودکار بسته شد (-۱۰ امتیاز چالش)",
                show_alert=True,
            )
            return
        fresh_ch = await db.get_card_challenge_by_id(cid) or ch
        if fresh_ch.get("open_panel_offender_id") is None:
            text, kb = build_resolved_status_card(fresh_ch)
            await _safe_edit_cb_message(q, text, kb, toast="✅ پرونده باز نیست.")
            return
        updated = await db.touch_card_challenge_panel_refresh(cid) or fresh_ch
        qs, _ = await db.list_card_challenge_quotes(cid, limit=1, offset=0)
        latest_q = qs[0] if qs else None
        text, kb = build_open_panel_card(updated, latest_q)
        await _safe_edit_cb_message(q, text, kb, toast="⏳ تایمر به‌روزرسانی شد.")
        return

    if action == "arch":
        page = 0
        if len(parts) >= 4:
            try:
                page = max(0, int(parts[3]))
            except ValueError:
                page = 0
        per_page = 6
        quotes, total = await db.list_card_challenge_quotes(
            cid, limit=per_page, offset=page * per_page
        )
        if total > 0 and page * per_page >= total:
            page = max(0, (total - 1) // per_page)
            quotes, total = await db.list_card_challenge_quotes(
                cid, limit=per_page, offset=page * per_page
            )
        text, kb = build_archive_card(ch, quotes, total, page=page, per_page=per_page)
        await _safe_edit_cb_message(q, text, kb, toast="")
        try:
            await q.answer()
        except Exception:
            pass
        return

    if action == "back":
        if ch.get("open_panel_offender_id") is not None:
            qs, _ = await db.list_card_challenge_quotes(cid, limit=1, offset=0)
            latest_q = qs[0] if qs else None
            text, kb = build_open_panel_card(ch, latest_q)
        else:
            text, kb = build_resolved_status_card(ch)
        await _safe_edit_cb_message(q, text, kb, toast="")
        try:
            await q.answer()
        except Exception:
            pass
        return

    try:
        await q.answer()
    except Exception:
        pass


# ═══════════════════════════════════════════════════════════════════
# حلقه پس‌زمینه ۳۰ دقیقه‌ای نوسازی تایمر پنل‌های باز (ساعت ۳+ قبل)
# ═══════════════════════════════════════════════════════════════════

_timer_task: asyncio.Task | None = None
_timer_stop_event: asyncio.Event | None = None


async def _edit_expired_panel_card(bot, exp_info: dict) -> bool:
    """ویرایش پیام پنل باز منقضی‌شده به وضعیت بسته با پیام سررسید مهلت."""
    if bot is None or not exp_info:
        return False
    imid = exp_info.get("inline_msg_id")
    chat_id = exp_info.get("chat_id")
    msg_id = exp_info.get("msg_id")
    if not imid and (chat_id is None or msg_id is None):
        return False
    exp_ch = exp_info["challenge"]
    banner = build_close_outcome_banner(exp_ch, outcome="expired")
    text, kb = build_resolved_status_card(exp_ch, resolution_banner=banner)
    try:
        if imid:
            await bot.edit_message_text(
                inline_message_id=str(imid),
                text=text,
                parse_mode="HTML",
                reply_markup=kb,
                link_preview_options=_NO_PREVIEW,
            )
            return True
        await bot.edit_message_text(
            chat_id=int(chat_id),
            message_id=int(msg_id),
            text=text,
            parse_mode="HTML",
            reply_markup=kb,
            link_preview_options=_NO_PREVIEW,
        )
        return True
    except BadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return True
        logger.debug("expired card edit BadRequest cid=%s: %s", exp_info.get("challenge_id"), exc)
    except RetryAfter:
        raise
    except Exception as exc:
        logger.debug("expired card edit failed cid=%s: %s", exp_info.get("challenge_id"), exc)
    return False


async def refresh_stale_open_panels_once(
    bot=None,
    *,
    now_utc: datetime | None = None,
    limit: int = 20,
) -> int:
    """ابتدا پنل‌های سررسیدشده را منقضی و آپدیت می‌کند، سپس پنل‌های باز با قدمت >= 3h را نوسازی می‌کند."""
    active_bot = bot if bot is not None else getattr(runtime, "bot", None)
    now = datetime.now(timezone.utc) if now_utc is None else _as_utc(now_utc)
    processed = 0

    due_expired = await db.expire_due_card_challenge_panels(now_utc=now, limit=50)
    for exp_info in due_expired:
        processed += 1
        if active_bot is not None:
            try:
                await _edit_expired_panel_card(active_bot, exp_info)
            except RetryAfter as exc:
                wait_s = max(1.0, float(getattr(exc, "retry_after", 5)))
                logger.warning("card timer expire edit hit RetryAfter=%ss; pausing edits", wait_s)
                active_bot = None
            except Exception as exc:
                logger.debug("card timer expire edit failed: %s", exc)

    if active_bot is None:
        return processed

    cutoff = now - _STALE_REFRESH_AGE
    stale_rows = await db.list_stale_open_card_panels(cutoff, limit=limit)
    for ch in stale_rows:
        try:
            ok = await edit_open_panel_in_place(active_bot, ch, now_utc=now)
            if ok:
                processed += 1
        except RetryAfter as exc:
            wait_s = max(1.0, float(getattr(exc, "retry_after", 5)))
            logger.warning("card timer refresher hit RetryAfter=%ss; pausing batch", wait_s)
            break
        except Exception as exc:
            logger.debug("card timer refresh failed cid=%s: %s", ch.get("id"), exc)
    return processed


async def _card_timer_loop() -> None:
    stop_ev = _timer_stop_event
    logger.info("Card challenge timer refresher started (interval=%ss)", _POLL_INTERVAL_SECONDS)
    while stop_ev is not None and not stop_ev.is_set():
        try:
            await asyncio.wait_for(stop_ev.wait(), timeout=_POLL_INTERVAL_SECONDS)
            break
        except asyncio.TimeoutError:
            pass
        try:
            await refresh_stale_open_panels_once()
        except Exception as exc:
            logger.debug("card_timer_loop tick error: %s: %s", type(exc).__name__, exc)
    logger.info("Card challenge timer refresher stopped")


def start() -> None:
    global _timer_task, _timer_stop_event
    if _timer_task is not None and not _timer_task.done():
        return
    _timer_stop_event = asyncio.Event()
    _timer_task = asyncio.create_task(_card_timer_loop(), name="card_challenge_timer")


async def stop() -> None:
    global _timer_task, _timer_stop_event
    if _timer_stop_event is not None:
        _timer_stop_event.set()
    if _timer_task is not None:
        _timer_task.cancel()
        try:
            await _timer_task
        except (asyncio.CancelledError, Exception):
            pass
        _timer_task = None
    _timer_stop_event = None


# ═══════════════════════════════════════════════════════════════════
# راهنما و بخش رایگان «🎟 چالش کارت» در «⭐ قابلیت‌های ویژه» (Phase 35D)
# ═══════════════════════════════════════════════════════════════════


def build_card_challenge_guide_text() -> str:
    """متن راهنمای کامل و خوانای سیستم چالش `.کارت` و `.بلیط`."""
    return (
        "🎟 <b>راهنمای چالش کارت کاپلی و رفاقتی (.کارت / .بلیط)</b>\n\n"
        "یک بازی دوطرفه و کاملاً رایگان بین شما و پارتنر یا رفیق صمیمی‌تان؛ حتی اگر طرف مقابل سلف‌بات نداشته باشد!\n\n"
        "<b>۱. مدیریت چالش (مالک):</b>\n"
        "• <code>.کارت دعوت</code> یا <code>.کارت دعوت رفاقتی</code> — روی پیام مخاطب ریپلای بزن یا در پی‌وی بفرست.\n"
        "• <code>.کارت لیست</code> — ارسال خصوصی فهرست تمام چالش‌های شما فقط به پی‌وی @selfer_pro_bot.\n"
        "• <code>.کارت ریست</code> — ریست امتیازها، استرایک‌ها و آرشیو (با حفظ لقب‌ها؛ فقط سازنده).\n"
        "• <code>.کارت پایان [شناسه]</code> — اتمام کامل چالش.\n\n"
        "<b>۲. کارت، بلیط جایزه و وضعیت (دوطرفه: مالک و پارتنر):</b>\n"
        "• <code>.کارت [یادداشت]</code> — با ریپلای روی پیام طرف مقابل (پنل آشتی ۲۴س / ۱۲س / ۶س؛ بستن پنل: +۱۰ و بلیط / +۵ آشتی / -۱۰ بیخیالی یا انقضای خودکار).\n"
        "• <code>.بلیط [دلیل]</code> — هدیه +۱ بلیط و +۱۰ امتیاز چالش به طرف مقابل (در پی‌وی یا ریپلای گروه؛ کول‌داون ۶۰ث).\n"
        "• <code>.کارت وضعیت</code> — مشاهده وضعیت همین چالش (امتیاز، بلیط‌ها و آخرین نقل‌قول‌ها؛ در پی‌وی یا با ریپلای).\n"
        "• <code>.کارت لقب ‹نام›</code> / <code>.کارت اسم ‹نام›</code> و <code>.کارت لقب حذف</code> — تنظیم لقب سفارشی.\n"
        "• <code>.کارت راهنما</code> — نمایش سریع همین راهنما در چت.\n\n"
        "🛡 ۱۴ روز بدون کارت جدید = ریست خودکار استرایک‌ها!"
    )


def build_single_challenge_status_text(
    ch: dict,
    viewer_id: int,
    quotes: list[dict] | None = None,
) -> str:
    """نمایش وضعیت دقیق و اختصاصی فقط یک چالش بدون افشای سایر چالش‌ها (< 4096 کاراکتر)."""
    cid = int(ch["id"])
    m_emoji, m_label = mode_meta(ch.get("mode"))
    is_owner, other_id, tg_name, my_tk, their_tk = _challenge_other_side(ch, int(viewer_id))
    party_lbl = format_party_label(ch, other_id)
    tg_hint = "" if has_custom_nickname(ch, other_id) else f" (\u2068{html.escape(tg_name)}\u2069)"
    st_fa = "فعال ✅" if ch.get("status") == "active" else "در انتظار تایید ⏳"
    c_score = int(ch.get("challenge_score") or 0)
    my_st = int(ch.get("owner_strikes" if is_owner else "partner_strikes") or 0)
    their_st = int(ch.get("partner_strikes" if is_owner else "owner_strikes") or 0)

    if ch.get("open_panel_offender_id") is not None:
        timer_txt, _ = format_card_remaining_timer(ch.get("open_panel_deadline"))
        who_locked = "شما" if int(ch["open_panel_offender_id"]) == int(viewer_id) else party_lbl
        panel_line = f"🔒 <b>پرونده باز:</b> علیه {who_locked} ({timer_txt})"
    else:
        panel_line = "🔓 <b>پرونده باز:</b> ندارد"

    header = (
        f"📊 <b>وضعیت چالش {m_emoji} {m_label}</b> (<code>#{cid}</code>)\n\n"
        f"👤 <b>مخاطب:</b> {party_lbl}{tg_hint} ({st_fa})\n"
        f"⭐ <b>امتیاز چالش:</b> <b>{c_score}</b>\n"
        f"🎟 <b>بلیط‌ها:</b> شما <b>{my_tk}</b> — <b>{their_tk}</b> {party_lbl}\n"
        f"⚡ <b>استرایک‌ها:</b> شما <b>{my_st}</b> — <b>{their_st}</b> {party_lbl}\n"
        f"{panel_line}"
    )

    q_list = list(quotes or [])[:10]
    if not q_list:
        return f"{header}\n\n📭 هنوز هیچ کارتی در این چالش ثبت نشده است."

    lines = [header, "\n📜 <b>آخرین نقل‌قول‌ها:</b>"]
    total_len = sum(len(x) for x in lines) + 20
    for idx, q in enumerate(q_list, start=1):
        giver_id = int(q.get("giver_id") or 0)
        giver_lbl = "شما" if giver_id == int(viewer_id) else party_lbl
        tag = "➖ کسر بلیط" if q.get("consumed_ticket") else "🚨 کارت"
        replied = str(q.get("replied_text") or "").strip()
        note = str(q.get("note") or "").strip()
        item = f"{idx}. {tag} توسط {giver_lbl}"
        if replied:
            item += f"\n<blockquote>{_h_body(replied, max_len=100)}</blockquote>"
        if note:
            item += f"\n📝 \u2068{_h_body(note, max_len=90)}\u2069"
        if total_len + len(item) + 2 > 3900:
            break
        lines.append(item)
        total_len += len(item) + 2

    return "\n".join(lines)


def build_private_challenges_list_message(
    tg_id: int,
    challenges: list[dict],
) -> tuple[str, InlineKeyboardMarkup]:
    """ساخت پیام خصوصی فهرست چالش‌ها فقط برای پی‌وی ربات مالک (هرگز برای چت‌های دیگر)."""
    kb = InlineKeyboardMarkup([[styled_button("🎟 مدیریت در پنل", callback_data="sp:cc:home", style="primary")]])
    if not challenges:
        return (
            "📭 <b>فهرست چالش‌های کارت شما</b>\n\n"
            "هنوز هیچ چالش فعال یا در انتظاری نداری.\n"
            "برای شروع روی پیام طرف مقابل ریپلای بزن و بفرست: <code>.کارت دعوت</code>",
            kb,
        )

    lines = ["💌 <b>فهرست خصوصی چالش‌های کارت شما</b>\n"]
    total_len = len(lines[0]) + 80
    for ch in challenges:
        cid = int(ch["id"])
        m_emoji, m_label = mode_meta(ch.get("mode"))
        is_owner, other_id, tg_name, my_tk, their_tk = _challenge_other_side(ch, int(tg_id))
        party_lbl = format_party_label(ch, other_id)
        tg_hint = "" if has_custom_nickname(ch, other_id) else f" (\u2068{html.escape(tg_name)}\u2069)"
        c_score = int(ch.get("challenge_score") or 0)
        st = "فعال ✅" if ch.get("status") == "active" else "در انتظار تایید ⏳"
        open_mark = ""
        if ch.get("open_panel_offender_id") is not None:
            if int(ch["open_panel_offender_id"]) == int(tg_id):
                open_mark = " | 🔒 پرونده باز علیه شما"
            else:
                open_mark = f" | 🛡 پرونده باز علیه {party_lbl}"
        row_txt = (
            f"• <code>#{cid}</code> | {m_emoji} {m_label} با {party_lbl}{tg_hint} ({st})\n"
            f"  ⭐ امتیاز چالش: <b>{c_score}</b> | 🎟 بلیط: شما {my_tk} — {their_tk} {party_lbl}{open_mark}"
        )
        if total_len + len(row_txt) + 2 > 3900:
            break
        lines.append(row_txt)
        total_len += len(row_txt) + 2

    lines.append("\nبرای پایان چالش: <code>.کارت پایان شناسه</code>")
    return "\n".join(lines), kb


def _challenge_other_side(ch: dict, viewer_tg_id: int) -> tuple[bool, int, str, int, int]:
    is_owner = int(ch["owner_id"]) == int(viewer_tg_id)
    other_id = int(ch["partner_id"] if is_owner else ch["owner_id"])
    raw_name = ch.get("partner_name") if is_owner else ch.get("owner_name")
    tg_name = _clean_plain_text(raw_name, fallback=f"کاربر {other_id}", max_len=24)
    my_tk = int(ch.get("owner_tickets" if is_owner else "partner_tickets") or 0)
    their_tk = int(ch.get("partner_tickets" if is_owner else "owner_tickets") or 0)
    return is_owner, other_id, tg_name, my_tk, their_tk


def build_special_card_home(tg_id: int, challenges: list[dict]) -> tuple[str, InlineKeyboardMarkup]:
    """داشبورد «🎟 چالش کارت» در پی‌وی ربات برای همه کاربران بدون قفل."""
    if not challenges:
        text = (
            "🎟 <b>چالش کارت کاپلی و رفاقتی</b>\n\n"
            "📭 هنوز چالش فعال یا در انتظاری نداری!\n\n"
            "برای شروع، در گروه یا پی‌وی روی پیام پارتنر یا رفیقت ریپلای بزن و بفرست:\n"
            "<code>.کارت دعوت</code> یا <code>.کارت دعوت رفاقتی</code>"
        )
        kb = InlineKeyboardMarkup([
            [styled_button("❓ راهنمای .کارت", callback_data="sp:cc:help", style="primary")],
            [styled_button("🔙 بازگشت", callback_data="sp:menu")],
        ])
        return text, kb

    lines = ["🎟 <b>داشبورد چالش کارت (.کارت / .بلیط)</b>\n"]
    rows: list[list] = []
    for ch in challenges:
        cid = int(ch["id"])
        m_emoji, m_label = mode_meta(ch.get("mode"))
        is_owner, other_id, tg_name, my_tk, their_tk = _challenge_other_side(ch, tg_id)
        party_lbl = format_party_label(ch, other_id)
        tg_hint = "" if has_custom_nickname(ch, other_id) else f" (\u2068{html.escape(tg_name)}\u2069)"
        st_fa = "فعال ✅" if ch.get("status") == "active" else "در انتظار تایید ⏳"
        open_txt = "🔓 آزاد"
        if ch.get("open_panel_offender_id") is not None:
            if int(ch["open_panel_offender_id"]) == int(tg_id):
                open_txt = "🔒 پرونده باز علیه شما"
            else:
                open_txt = "🛡 پرونده باز علیه طرف مقابل"
        c_score = int(ch.get("challenge_score") or 0)
        lines.append(
            f"• <code>#{cid}</code> | {m_emoji} {m_label} با {party_lbl}{tg_hint} ({st_fa})\n"
            f"  ⭐ امتیاز چالش: <b>{c_score}</b> | 🎟 بلیط: شما <b>{my_tk}</b> — <b>{their_tk}</b> طرف مقابل | {open_txt}"
        )
        btn_nick = (
            _clean_plain_text(
                ch.get("partner_nickname") if is_owner else ch.get("owner_nickname"),
                fallback=tg_name,
                max_len=18,
            )
            if has_custom_nickname(ch, other_id)
            else tg_name
        )
        rows.append([
            styled_button(
                f"{m_emoji} #{cid} · {btn_nick} ({my_tk}/{their_tk})",
                callback_data=f"sp:cc:det:{cid}",
            )
        ])

    rows.append([styled_button("❓ راهنمای .کارت", callback_data="sp:cc:help", style="primary")])
    rows.append([styled_button("🔙 بازگشت", callback_data="sp:menu")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def build_special_card_detail(ch: dict, tg_id: int) -> tuple[str, InlineKeyboardMarkup]:
    """صفحه جزئیات و مدیریت یک چالش کارت در پی‌وی ربات."""
    cid = int(ch["id"])
    m_emoji, m_label = mode_meta(ch.get("mode"))
    is_owner, other_id, tg_name, my_tk, their_tk = _challenge_other_side(ch, tg_id)
    party_lbl = format_party_label(ch, other_id)
    my_st = int(ch.get("owner_strikes" if is_owner else "partner_strikes") or 0)
    their_st = int(ch.get("partner_strikes" if is_owner else "owner_strikes") or 0)
    st_fa = "فعال ✅" if ch.get("status") == "active" else "در انتظار تایید ⏳"

    if ch.get("open_panel_offender_id") is not None:
        timer_txt, _ = format_card_remaining_timer(ch.get("open_panel_deadline"))
        who_locked = "شما" if int(ch["open_panel_offender_id"]) == int(tg_id) else party_lbl
        panel_line = f"🔒 <b>پرونده باز:</b> علیه {who_locked} ({timer_txt})"
    else:
        panel_line = "🔓 <b>پرونده باز:</b> ندارد"

    c_score = int(ch.get("challenge_score") or 0)
    text = (
        f"🎟 <b>مدیریت چالش {m_emoji} {m_label}</b> (<code>#{cid}</code>)\n\n"
        f"👤 <b>طرف مقابل:</b> {party_lbl} (\u2068{html.escape(tg_name)}\u2069)\n"
        f"📌 <b>وضعیت:</b> {st_fa}\n"
        f"⭐ <b>امتیاز چالش:</b> <b>{c_score}</b>\n"
        f"🎟 <b>بلیط جایزه:</b> شما <b>{my_tk}</b> — <b>{their_tk}</b> {party_lbl}\n"
        f"⚡ <b>استرایک‌ها:</b> شما <b>{my_st}</b> — <b>{their_st}</b> {party_lbl}\n"
        f"{panel_line}"
    )

    rows: list[list] = []
    if is_owner and ch.get("status") == "active":
        rows.append([styled_button("🔄 ریست چالش", callback_data=f"sp:cc:rst:{cid}", style="danger")])
    if ch.get("status") in ("active", "pending"):
        rows.append([styled_button("🛑 پایان چالش", callback_data=f"sp:cc:end:{cid}", style="danger")])
    rows.append([styled_button("🔙 بازگشت", callback_data="sp:cc:home")])
    return text, InlineKeyboardMarkup(rows)


async def handle_special_card_challenge_cb(query, tg_id: int, parts: list[str]) -> None:
    """مسیریاب کاملاً رایگان بخش «🎟 چالش کارت» (`sp:cc:*`) درون قابلیت‌های ویژه."""
    sub = parts[2] if len(parts) > 2 else "home"

    if sub == "home":
        await query.answer()
        rows = await db.list_user_card_challenges(int(tg_id))
        txt, kb = build_special_card_home(int(tg_id), rows)
        await _safe_edit_cb_message(query, txt, kb)
        return

    if sub == "help":
        await query.answer()
        txt = build_card_challenge_guide_text()
        kb = InlineKeyboardMarkup([[styled_button("🔙 بازگشت", callback_data="sp:cc:home")]])
        await _safe_edit_cb_message(query, txt, kb)
        return

    if len(parts) < 4:
        await query.answer("⚠️ درخواست نامعتبر است.", show_alert=True)
        return
    try:
        cid = int(parts[3])
    except ValueError:
        await query.answer("⚠️ شناسه چالش نامعتبر است.", show_alert=True)
        return

    ch = await db.get_card_challenge_by_id(cid)
    if not ch or int(tg_id) not in (int(ch["owner_id"]), int(ch["partner_id"])):
        await query.answer("⛔ این چالش در دسترس نیست.", show_alert=True)
        return

    if sub == "det":
        await query.answer()
        txt, kb = build_special_card_detail(ch, int(tg_id))
        await _safe_edit_cb_message(query, txt, kb)
        return

    if sub == "rst":
        if int(ch["owner_id"]) != int(tg_id):
            await query.answer("⛔ ریست چالش فقط توسط سازنده‌ی چالش مجاز است.", show_alert=True)
            return
        await query.answer()
        party_lbl = format_party_label(ch, ch["partner_id"])
        txt = (
            f"⚠️ <b>تایید ریست چالش</b> (<code>#{cid}</code>)\n\n"
            f"آیا مطمئنی می‌خواهی چالش با {party_lbl} ریست شود؟\n"
            "• تمام بلیط‌ها، استرایک‌ها، پنل باز و آرشیو جمله‌ها پاک می‌شوند.\n"
            "• چالش همچنان فعال می‌ماند و لقب‌های سفارشی حفظ می‌شوند."
        )
        kb = InlineKeyboardMarkup([
            [
                styled_button("✅ تایید ریست", callback_data=f"sp:cc:rstc:{cid}", style="danger"),
                styled_button("❌ انصراف", callback_data=f"sp:cc:det:{cid}"),
            ]
        ])
        await _safe_edit_cb_message(query, txt, kb)
        return

    if sub == "rstc":
        res = await db.reset_card_challenge(cid, int(tg_id))
        if not res.get("ok"):
            err = res.get("error")
            if err == "not_owner":
                await query.answer("⛔ فقط سازنده‌ی چالش مجاز به ریست است.", show_alert=True)
            else:
                await query.answer("⚠️ ریست چالش ممکن نبود.", show_alert=True)
            return
        party_lbl = format_party_label(res["challenge"], res["challenge"]["partner_id"])
        txt = f"🔄 چالش با {party_lbl} ریست شد (بلیط‌ها، استرایک‌ها، پنل باز و آرشیو پاک شدند؛ لقب‌ها حفظ شدند)."
        kb = InlineKeyboardMarkup([[styled_button("🔙 بازگشت به لیست", callback_data="sp:cc:home")]])
        await _safe_edit_cb_message(query, txt, kb, toast="🔄 چالش ریست شد.")
        return

    if sub == "end":
        await query.answer()
        _, other_id, _, _, _ = _challenge_other_side(ch, int(tg_id))
        party_lbl = format_party_label(ch, other_id)
        txt = (
            f"⚠️ <b>تایید پایان چالش</b> (<code>#{cid}</code>)\n\n"
            f"آیا مطمئنی می‌خواهی چالش با {party_lbl} را ببندی؟\n"
            "پس از پایان، امکان ثبت کارت یا بلیط تا دعوت مجدد وجود ندارد."
        )
        kb = InlineKeyboardMarkup([
            [
                styled_button("✅ تایید پایان", callback_data=f"sp:cc:endc:{cid}", style="danger"),
                styled_button("❌ انصراف", callback_data=f"sp:cc:det:{cid}"),
            ]
        ])
        await _safe_edit_cb_message(query, txt, kb)
        return

    if sub == "endc":
        res = await db.end_card_challenge(cid, int(tg_id))
        if not res.get("ok"):
            await query.answer("⚠️ بستن چالش ممکن نبود.", show_alert=True)
            return
        txt = f"🏁 چالش <code>#{cid}</code> با موفقیت بسته شد."
        kb = InlineKeyboardMarkup([[styled_button("🔙 بازگشت به لیست", callback_data="sp:cc:home")]])
        await _safe_edit_cb_message(query, txt, kb, toast="🏁 چالش بسته شد.")
        return

    await query.answer()
