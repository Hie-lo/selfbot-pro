"""
هندلرهای ربات کنترلی برای نجوا (`.نجوا`, Phase 28):
  • کارت پاکت نجوا (`🤫 نجوا از طرف <sender> برای <recipient>`) با حفظ دکمه‌های «📩 خواندن پیام» و «👀 فضول‌ها (N)» تا زمان انقضا
  • پشتیبانی کامل از اینلاین مستقیم (`@selfer_pro_bot <text> [@username]`) با لیست ۸ مخاطب اخیر در SQLite
  • ذخیره‌سازی بدون مصرف DB روی تایپ اینلاین (کش LRU محدودبا payload مشترک + materialization ایمن در ChosenInlineResult/اولین کلیک)
  • هدایت هوشمند `/start wh_<key>` برای کاربران استارت‌نکرده، نوتیف پی‌وی هنگام ارسال، لیست فضول‌ها، و انقضای ۱۲ساعته/۳روزه
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import html
import json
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
from core import entitlements, runtime
from database import db

logger = logging.getLogger("bot.whisper_panel")

_NO_PREVIEW = LinkPreviewOptions(is_disabled=True)

_BIDI_CONTROL_TRANS = str.maketrans(
    "", "", "\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
)
_TRAILING_INVIS_RE = re.compile(r"[\s\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]+$")
_TRAILING_INVIS_STR = r"[\s\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]*"

WHISPER_TARGETED_INLINE_PATTERN = re.compile(
    rf"^[\s\S]*?(?:\s|^)@([A-Za-z][A-Za-z0-9_]{{3,31}}){_TRAILING_INVIS_STR}$"
)
_WHISPER_TAIL_TARGET_RE = re.compile(r"(?:\s|^)@([A-Za-z][A-Za-z0-9_]{3,31})$")
_WHISPER_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{8,24}$")
_WHISPER_INLINE_HANDOFF_RE = re.compile(r"^wh:([A-Za-z0-9_-]{8,24})$")

MAX_WHISPER_BODY_CHARS = 3500
_MAX_POPUP_UTF16 = 195
_SHORT_READ_MAX_CHARS = 180
_READ_EXPIRY = timedelta(hours=12)
_UNREAD_EXPIRY = timedelta(days=3)

_DRAFT_GLOBAL_CAP = 10_000
_DRAFT_PER_SENDER_CAP = 20
_DRAFT_TTL_SECONDS = 3600.0
_MAX_KEY_LOCKS = 2000


def _utf16_len(text: str) -> int:
    return len(str(text or "").encode("utf-16-le")) // 2


def _truncate_utf16(text: str, max_units: int = _MAX_POPUP_UTF16) -> str:
    """کوتاه‌سازی دقیق متن بر اساس واحدهای UTF-16 بدون برش وسط جفت‌های ایموجی (سروگیت)."""
    s = str(text or "")
    if max_units <= 0:
        return ""
    if _utf16_len(s) <= max_units:
        return s
    out: list[str] = []
    used = 0
    for ch in s:
        units = len(ch.encode("utf-16-le")) // 2
        if used + units > max_units:
            break
        out.append(ch)
        used += units
    return "".join(out)


def strip_trailing_whisper_target(raw_text: str) -> tuple[str, str | None]:
    """جداکردن @username انتهایی معتبر (پس از فاصله یا ابتدای متن) با حفظ متن چندخطی."""
    cleaned = _TRAILING_INVIS_RE.sub("", str(raw_text or "")).lstrip()
    if not cleaned:
        return "", None
    m = _WHISPER_TAIL_TARGET_RE.search(cleaned)
    if not m:
        return cleaned.strip(), None
    body = cleaned[: m.start()].strip()
    username = m.group(1).strip()
    return body, username


def _resolve_bot_username(context: ContextTypes.DEFAULT_TYPE | None = None) -> str:
    bot = getattr(context, "bot", None) if context else None
    uname = getattr(bot, "username", None) if bot is not None else None
    raw = str(uname or getattr(runtime, "bot_username", None) or "selfer_pro_bot")
    return raw.strip().lstrip("@") or "selfer_pro_bot"


def _clean_plain_name(name: str, fallback: str = "کاربر", limit: int = 48) -> str:
    cleaned = str(name or fallback).translate(_BIDI_CONTROL_TRANS).strip()
    return (cleaned[:limit] if cleaned else fallback)


def _format_user_display_name(user_obj, fallback: str = "کاربر") -> str:
    if user_obj is None:
        return fallback
    fn = str(getattr(user_obj, "first_name", None) or "").strip()
    ln = str(getattr(user_obj, "last_name", None) or "").strip()
    full = " ".join(p for p in (fn, ln) if p).strip()
    if full:
        return full[:64]
    un = str(getattr(user_obj, "username", None) or "").strip().lstrip("@")
    if un:
        return f"@{un[:48]}"
    uid = getattr(user_obj, "id", None)
    return str(uid) if uid else fallback


def _isolate_name(name: str, fallback: str = "کاربر") -> str:
    cleaned = _clean_plain_name(name, fallback, limit=64)
    return f"\u2068{html.escape(cleaned)}\u2069"


def _rtl_safe_body(body: str) -> str:
    escaped = html.escape(str(body or ""))
    return "\n".join(f"\u200f{ln}" if ln else "" for ln in escaped.splitlines())


def _format_recipient_html(
    target_telegram_id: int | None,
    target_username: str | None,
    target_name: str = "",
) -> str:
    """قالب‌بندی امن HTML گیرنده: فقط نام نمایشی (یا tg://user?id= بدون یوزرنیم) و فالبک @username فقط در نبود نام."""
    uname = (target_username or "").strip().lstrip("@")[:64]
    clean_name = _clean_plain_name(target_name, "", limit=48)
    has_real_name = bool(clean_name and not clean_name.startswith("@"))
    if has_real_name:
        if not uname and target_telegram_id is not None and int(target_telegram_id) > 0:
            return f'<a href="tg://user?id={int(target_telegram_id)}">\u2068{html.escape(clean_name)}\u2069</a>'
        return f"<b>\u2068{html.escape(clean_name)}\u2069</b>"
    if uname:
        return f"@{html.escape(uname)}"
    if target_telegram_id is not None and int(target_telegram_id) > 0:
        return f'<a href="tg://user?id={int(target_telegram_id)}">\u2068مخاطب\u2069</a>'
    return "\u2068مخاطب\u2069"


def _as_utc(dt: datetime) -> datetime:
    if isinstance(dt, str):
        dt = datetime.fromisoformat(dt)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _whisper_key(whisper) -> str:
    return str(getattr(whisper, "public_key", None) or getattr(whisper, "token", "") or "")


def _effective_target_id(whisper) -> int | None:
    tid = getattr(whisper, "target_telegram_id", None)
    if tid is not None and int(tid) > 0:
        return int(tid)
    legacy_tid = getattr(whisper, "target_tg_id", None)
    if legacy_tid is not None and int(legacy_tid) > 0:
        return int(legacy_tid)
    return None


def _parse_snoopers(raw_json: str | None) -> list[dict]:
    if not raw_json:
        return []
    try:
        data = json.loads(raw_json)
        if not isinstance(data, list):
            return []
    except (ValueError, TypeError):
        return []
    out: list[dict] = []
    for item in data:
        if isinstance(item, dict) and item.get("uid") is not None:
            out.append({"uid": int(item["uid"]), "name": str(item.get("name") or "کاربر")})
    return out


def is_whisper_expired(whisper, *, now_utc: datetime | None = None) -> bool:
    """بررسی انقضای نجوا (۱۲ ساعت پس از اولین خوانده‌شدن، یا ۳ روز در صورت نخواندن)."""
    if whisper is None:
        return True
    if str(getattr(whisper, "status", "active") or "active") == "expired":
        return True
    now = _as_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    read_at = getattr(whisper, "read_at", None)
    if read_at is not None:
        return (now - _as_utc(read_at)) >= _READ_EXPIRY
    created_at = getattr(whisper, "created_at", None)
    if created_at is None:
        return False
    return (now - _as_utc(created_at)) >= _UNREAD_EXPIRY


def build_whisper_envelope(
    sender_name: str,
    target_label: str = "",
    public_key: str = "",
    *,
    target_telegram_id: int | None = None,
    target_username: str | None = None,
    target_name: str | None = None,
    is_read: bool = False,
    snooper_count: int = 0,
) -> tuple[str, InlineKeyboardMarkup]:
    """ساخت کارت عمومی پاکت نجوا بدون افشای متن محرمانه."""
    s_iso = f"<b>{_isolate_name(sender_name, 'کاربر')}</b>"
    r_html = _format_recipient_html(
        target_telegram_id,
        target_username,
        target_name if target_name is not None else target_label,
    )
    lines = [f"🤫 <b>نجوا</b> از طرف {s_iso} برای {r_html}"]
    if is_read:
        lines.append(f"✅ توسط {r_html} خوانده شد")
    scount = max(0, int(snooper_count))
    kb = InlineKeyboardMarkup([
        [styled_button("📩 خواندن پیام", callback_data=f"wh:read:{public_key}", style="primary")],
        [styled_button(f"👀 فضول‌ها ({scount})", callback_data=f"wh:snoop:{public_key}")],
    ])
    return "\n".join(lines), kb


def build_whisper_card_from_row(whisper) -> tuple[str, InlineKeyboardMarkup | None]:
    """ساخت متن و کیبورد کارت نجوا متناسب با وضعیت فعلی سطر DB."""
    if is_whisper_expired(whisper):
        return "🔒 این نجوا منقضی شد.", None
    snoopers = _parse_snoopers(getattr(whisper, "snoopers_json", "[]"))
    tname = getattr(whisper, "target_name", "") or getattr(whisper, "target_label", "")
    return build_whisper_envelope(
        getattr(whisper, "sender_name", "") or "کاربر",
        tname,
        _whisper_key(whisper),
        target_telegram_id=_effective_target_id(whisper),
        target_username=getattr(whisper, "target_username", None),
        target_name=tname,
        is_read=(getattr(whisper, "read_at", None) is not None),
        snooper_count=len(snoopers),
    )


# ═══════════════════════════════════════════════════
# کش پیش‌نویس‌های اینلاین در RAM (محدود، با اشتراک payload)
# ═══════════════════════════════════════════════════


@dataclass(frozen=True, slots=True)
class _WhisperDraftPayload:
    sender_user_id: int
    sender_tg_id: int
    sender_username: str | None
    sender_name: str
    body: str
    created_at_mono: float
    created_at_utc: datetime
    batch_id: str


@dataclass(frozen=True, slots=True)
class _WhisperDraftOption:
    public_key: str
    payload: _WhisperDraftPayload
    target_telegram_id: int | None
    target_username: str | None
    target_name: str


_DRAFTS: OrderedDict[str, _WhisperDraftOption] = OrderedDict()
_BATCH_KEYS: dict[str, list[str]] = {}
_SENDER_QUEUES: dict[int, deque[str]] = {}
_KEY_LOCKS: OrderedDict[str, asyncio.Lock] = OrderedDict()


def clear_pending_whisper_drafts() -> None:
    """پاک‌سازی کامل کش پیش‌نویس‌ها (مفید برای ایزولیشن تست‌ها)."""
    _DRAFTS.clear()
    _BATCH_KEYS.clear()
    _SENDER_QUEUES.clear()


def pending_whisper_draft_stats() -> dict[str, int]:
    """آمار فعلی کش پیش‌نویس‌های اینلاین در RAM برای پایش و تست."""
    return {
        "drafts": len(_DRAFTS),
        "batches": len(_BATCH_KEYS),
        "senders": len(_SENDER_QUEUES),
    }


def _get_key_lock(public_key: str) -> asyncio.Lock:
    lock = _KEY_LOCKS.get(public_key)
    if lock is None:
        lock = asyncio.Lock()
        _KEY_LOCKS[public_key] = lock
        if len(_KEY_LOCKS) > _MAX_KEY_LOCKS:
            for old_k in list(_KEY_LOCKS.keys()):
                if old_k != public_key and not _KEY_LOCKS[old_k].locked():
                    _KEY_LOCKS.pop(old_k, None)
                    if len(_KEY_LOCKS) <= _MAX_KEY_LOCKS:
                        break
    else:
        _KEY_LOCKS.move_to_end(public_key)
    return lock


def _remove_single_draft(public_key: str) -> _WhisperDraftOption | None:
    opt = _DRAFTS.pop(public_key, None)
    if opt is None:
        return None
    bkeys = _BATCH_KEYS.get(opt.payload.batch_id)
    if bkeys is not None:
        try:
            bkeys.remove(public_key)
        except ValueError:
            pass
        if not bkeys:
            _BATCH_KEYS.pop(opt.payload.batch_id, None)
    sq = _SENDER_QUEUES.get(opt.payload.sender_tg_id)
    if sq is not None:
        try:
            sq.remove(public_key)
        except ValueError:
            pass
        if not sq:
            _SENDER_QUEUES.pop(opt.payload.sender_tg_id, None)
    return opt


def _evict_expired_drafts(now_mono: float) -> None:
    while _DRAFTS:
        oldest_key, oldest_opt = next(iter(_DRAFTS.items()))
        if (now_mono - oldest_opt.payload.created_at_mono) < _DRAFT_TTL_SECONDS:
            break
        _remove_single_draft(oldest_key)


def _store_draft_batch(
    payload: _WhisperDraftPayload,
    options: list[_WhisperDraftOption],
) -> None:
    now_mono = payload.created_at_mono
    _evict_expired_drafts(now_mono)

    stg = payload.sender_tg_id
    sq = _SENDER_QUEUES.setdefault(stg, deque())
    bkeys = _BATCH_KEYS.setdefault(payload.batch_id, [])

    for opt in options:
        while len(sq) >= _DRAFT_PER_SENDER_CAP:
            old_pk = sq.popleft()
            _remove_single_draft(old_pk)
        while len(_DRAFTS) >= _DRAFT_GLOBAL_CAP:
            oldest_pk = next(iter(_DRAFTS))
            _remove_single_draft(oldest_pk)
        _DRAFTS[opt.public_key] = opt
        _DRAFTS.move_to_end(opt.public_key)
        sq.append(opt.public_key)
        bkeys.append(opt.public_key)


def _take_draft(public_key: str, *, evict_siblings: bool = True) -> _WhisperDraftOption | None:
    opt = _remove_single_draft(public_key)
    if opt is None:
        return None
    if evict_siblings:
        siblings = list(_BATCH_KEYS.pop(opt.payload.batch_id, ()))
        for sib_pk in siblings:
            if sib_pk != public_key:
                _remove_single_draft(sib_pk)
    return opt


# ═══════════════════════════════════════════════════
# ویرایش امن کارت اصلی + ارسال نوتیف پی‌وی
# ═══════════════════════════════════════════════════


async def _edit_whisper_card(
    bot,
    whisper,
    text: str,
    reply_markup: InlineKeyboardMarkup | None,
) -> str:
    """ویرایش کارت اصلی نجوا (چه گروهی چه اینلاین) بر اساس مختصات ذخیره‌شده؛ هرگز PV را ویرایش نمی‌کند."""
    if bot is None or whisper is None:
        return "no_locator"
    imid = getattr(whisper, "inline_message_id", None)
    cid = getattr(whisper, "chat_id", None)
    mid = getattr(whisper, "message_id", None)
    if not imid and (cid is None or mid is None):
        return "no_locator"
    try:
        if imid:
            await bot.edit_message_text(
                inline_message_id=str(imid),
                text=text,
                reply_markup=reply_markup,
                parse_mode="HTML",
                link_preview_options=_NO_PREVIEW,
            )
        else:
            await bot.edit_message_text(
                chat_id=int(cid),
                message_id=int(mid),
                text=text,
                reply_markup=reply_markup,
                parse_mode="HTML",
                link_preview_options=_NO_PREVIEW,
            )
        return "ok"
    except BadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return "ok"
        logger.debug(f"Whisper card edit BadRequest: {type(exc).__name__}: {exc}")
        return "permanent_error"
    except Forbidden as exc:
        logger.debug(f"Whisper card edit Forbidden: {type(exc).__name__}: {exc}")
        return "permanent_error"
    except RetryAfter as exc:
        logger.debug(f"Whisper card edit RetryAfter: {getattr(exc, 'retry_after', '?')}")
        return "retry_after"
    except Exception as exc:
        logger.debug(f"Whisper card edit unexpected error: {type(exc).__name__}: {exc}")
        return "permanent_error"


async def _edit_whisper_card_markup(
    bot,
    whisper,
    reply_markup: InlineKeyboardMarkup | None,
) -> str:
    """به‌روزرسانی فقط کیبورد کارت اصلی نجوا (مثلاً برای شمارنده فضول‌ها)."""
    if bot is None or whisper is None:
        return "no_locator"
    imid = getattr(whisper, "inline_message_id", None)
    cid = getattr(whisper, "chat_id", None)
    mid = getattr(whisper, "message_id", None)
    if not imid and (cid is None or mid is None):
        return "no_locator"
    try:
        if imid:
            await bot.edit_message_reply_markup(
                inline_message_id=str(imid),
                reply_markup=reply_markup,
            )
        else:
            await bot.edit_message_reply_markup(
                chat_id=int(cid),
                message_id=int(mid),
                reply_markup=reply_markup,
            )
        return "ok"
    except BadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return "ok"
        return "permanent_error"
    except Forbidden:
        return "permanent_error"
    except RetryAfter:
        return "retry_after"
    except Exception:
        return "permanent_error"


async def expire_whisper_card_in_telegram(bot, whisper) -> str:
    """تغییر کارت نجوا به حالت منقضی در تلگرام (مورد استفاده در انقضای تنبل و جاب ساعتی)."""
    return await _edit_whisper_card(bot, whisper, "🔒 این نجوا منقضی شد.", None)


async def send_whisper_pv_notification(bot, whisper) -> bool:
    """ارسال اعلان نجوای جدید در پی‌وی گیرنده (فقط وقتی کاربر ربات را استارت کرده باشد)."""
    if bot is None or whisper is None:
        return False
    pk = _whisper_key(whisper)
    if not pk:
        return False

    target_tid = _effective_target_id(whisper)
    if target_tid is None:
        tuname = getattr(whisper, "target_username", None)
        if tuname:
            target_tid = await db.resolve_whisper_recipient_tg_id_by_username(
                tuname,
                sender_telegram_id=int(getattr(whisper, "sender_tg_id", 0) or 0),
            )
    if target_tid is None or int(target_tid) <= 0:
        return False
    if int(target_tid) == int(getattr(whisper, "sender_tg_id", 0) or 0):
        return False

    started_user = await db.get_user(int(target_tid))
    if started_user is None or bool(started_user.get("is_banned")):
        return False

    sender_iso = _isolate_name(getattr(whisper, "sender_name", "") or "کاربر", "کاربر")
    text = f"🤫 یک نجوا جدید از طرف <b>{sender_iso}</b> داری!"

    rows = [
        [styled_button("📩 خواندن پیام", callback_data=f"wh:read:{pk}", style="primary")],
    ]
    cid = getattr(whisper, "chat_id", None)
    mid = getattr(whisper, "message_id", None)
    if cid is not None and mid is not None and int(mid) > 0:
        cid_s = str(int(cid))
        if cid_s.startswith("-100") and len(cid_s) > 4 and cid_s[4:].isdigit():
            rows.append([
                styled_button("🔗 هدایت به پیام", url=f"https://t.me/c/{cid_s[4:]}/{int(mid)}")
            ])

    try:
        await bot.send_message(
            chat_id=int(target_tid),
            text=text,
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(rows),
            link_preview_options=_NO_PREVIEW,
        )
        return True
    except (Forbidden, BadRequest):
        return False
    except Exception as exc:
        logger.debug(f"Whisper PV notify failed: {type(exc).__name__}")
        return False


# ═══════════════════════════════════════════════════
# Materialization و دسترسی
# ═══════════════════════════════════════════════════


async def _is_whisper_entitled(sender_tg_id: int) -> tuple[bool, dict | None]:
    """بررسی دسترسی نجوا؛ هرگز به مهمان‌های فاز ۲۷ اجازه نمی‌دهد."""
    user = await db.get_user(int(sender_tg_id))
    if user is None or bool(user.get("is_banned")):
        return False, user
    allowed = await entitlements.is_feature_allowed(int(user["id"]), "whisper")
    return bool(allowed), user


async def _materialize_pending_draft_if_any(
    public_key: str,
    *,
    inline_message_id: str | None = None,
) -> tuple[object | None, bool, _WhisperDraftOption | None]:
    """
    درج پیش‌نویس در SQLite اگر هنوز در کش RAM باشد؛ وگرنه خواندن از DB + backfill inline_message_id.
    خروجی: (whisper_row, newly_created_in_db, draft_opt)
    """
    opt = _take_draft(public_key, evict_siblings=True)
    if opt is not None:
        row, created_now = await db.materialize_whisper_message(
            public_key=opt.public_key,
            sender_user_id=opt.payload.sender_user_id,
            sender_tg_id=opt.payload.sender_tg_id,
            sender_username=opt.payload.sender_username,
            sender_name=opt.payload.sender_name,
            target_telegram_id=opt.target_telegram_id,
            target_username=opt.target_username,
            target_name=opt.target_name,
            body=opt.payload.body,
            inline_message_id=inline_message_id,
            created_at=opt.payload.created_at_utc,
        )
        return row, created_now, opt

    row = await db.get_whisper_by_key(public_key)
    if row is not None and inline_message_id and not getattr(row, "inline_message_id", None):
        row = await db.set_whisper_message_coords(
            public_key,
            inline_message_id=str(inline_message_id),
        ) or row
    return row, False, None


# ═══════════════════════════════════════════════════
# هندلرهای InlineQuery و ChosenInlineResult
# ═══════════════════════════════════════════════════


async def inline_whisper(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """مسیر ۱ اینلاین: تحویل داخلی کارت نجوا برای پلاگین `.نجوا` (`wh:<key>`)."""
    iq = update.inline_query
    if not iq or not iq.from_user:
        return
    raw_q = (iq.query or "").strip()
    m = _WHISPER_INLINE_HANDOFF_RE.match(raw_q)
    if not m:
        await iq.answer([], cache_time=0, is_personal=True)
        return

    pk = m.group(1)
    whisper = await db.get_whisper_by_key(pk)
    if whisper is None or int(iq.from_user.id) != int(whisper.sender_tg_id):
        await iq.answer([], cache_time=0, is_personal=True)
        return

    card_text, card_kb = build_whisper_card_from_row(whisper)
    tuname = getattr(whisper, "target_username", None)
    tname = getattr(whisper, "target_name", "") or getattr(whisper, "target_label", "")
    title_target = f"@{tuname}" if tuname else _clean_plain_name(tname, "مخاطب", limit=40)
    art = InlineQueryResultArticle(
        id=f"wh:{_whisper_key(whisper)}",
        title=f"🤫 نجوا برای {title_target}",
        description="فقط گیرنده می‌تواند این پیام را بخواند",
        input_message_content=InputTextMessageContent(
            card_text,
            parse_mode="HTML",
            link_preview_options=_NO_PREVIEW,
        ),
        reply_markup=card_kb,
    )
    await iq.answer([art], cache_time=0, is_personal=True)


def _whisper_instruction_article(article_id: str, title: str, desc: str, html_body: str) -> InlineQueryResultArticle:
    return InlineQueryResultArticle(
        id=article_id,
        title=title,
        description=desc,
        input_message_content=InputTextMessageContent(
            html_body,
            parse_mode="HTML",
            link_preview_options=_NO_PREVIEW,
        ),
    )


async def inline_whisper_targeted(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """مسیر ۳ اینلاین: ارسال نجوای مستقیم به @username انتهایی (`@bot متن @username`)."""
    iq = update.inline_query
    if not iq or not iq.from_user:
        return
    body, target_username = strip_trailing_whisper_target(iq.query or "")
    if not target_username:
        await iq.answer([], cache_time=0, is_personal=True)
        return

    allowed, sender_user = await _is_whisper_entitled(int(iq.from_user.id))
    if not allowed or sender_user is None:
        await iq.answer([], cache_time=0, is_personal=True)
        return

    if not body:
        art = _whisper_instruction_article(
            "wh:hint_target",
            f"🤫 نوشتن نجوا برای @{target_username}",
            "متن نجوا را قبل از @username بنویس",
            (
                "🤫 <b>ارسال نجوای خصوصی</b>\n"
                f"متن پیام را قبل از <code>@{html.escape(target_username)}</code> بنویس، مثلاً:\n"
                f"<code>@{html.escape(_resolve_bot_username(context))} سلام مخفی @{html.escape(target_username)}</code>"
            ),
        )
        await iq.answer([art], cache_time=0, is_personal=True)
        return

    if len(body) > MAX_WHISPER_BODY_CHARS:
        art = _whisper_instruction_article(
            "wh:hint_long",
            "⚠️ متن نجوا بیش از حد طولانی است",
            f"حداکثر {MAX_WHISPER_BODY_CHARS} کاراکتر مجاز است",
            f"⚠️ متن نجوا نباید بیشتر از {MAX_WHISPER_BODY_CHARS} کاراکتر باشد.",
        )
        await iq.answer([art], cache_time=0, is_personal=True)
        return

    import time as _time

    pk = db.generate_whisper_public_key()
    batch_id = db.generate_whisper_public_key()
    sender_name = _format_user_display_name(iq.from_user, str(sender_user.get("first_name") or "کاربر"))
    sender_uname = (getattr(iq.from_user, "username", None) or sender_user.get("username") or "").strip().lstrip("@") or None

    payload = _WhisperDraftPayload(
        sender_user_id=int(sender_user["id"]),
        sender_tg_id=int(iq.from_user.id),
        sender_username=sender_uname,
        sender_name=sender_name,
        body=body,
        created_at_mono=_time.monotonic(),
        created_at_utc=datetime.now(timezone.utc),
        batch_id=batch_id,
    )
    opt = _WhisperDraftOption(
        public_key=pk,
        payload=payload,
        target_telegram_id=None,
        target_username=target_username,
        target_name=f"@{target_username}",
    )
    _store_draft_batch(payload, [opt])

    card_text, card_kb = build_whisper_envelope(
        sender_name,
        f"@{target_username}",
        pk,
        target_telegram_id=None,
        target_username=target_username,
        target_name=f"@{target_username}",
        is_read=False,
        snooper_count=0,
    )
    art = InlineQueryResultArticle(
        id=f"wh:{pk}",
        title=f"🤫 نجوا برای @{target_username}",
        description="فقط گیرنده می‌تواند این پیام را بخواند",
        input_message_content=InputTextMessageContent(
            card_text,
            parse_mode="HTML",
            link_preview_options=_NO_PREVIEW,
        ),
        reply_markup=card_kb,
    )
    await iq.answer([art], cache_time=0, is_personal=True)


async def inline_whisper_quick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """مسیر ۵ اینلاین: پیشنهاد حداکثر ۸ مخاطب اخیر برای متن عادی غیربازی."""
    iq = update.inline_query
    if not iq or not iq.from_user:
        return
    body = (iq.query or "").strip()
    if not body:
        await iq.answer([], cache_time=0, is_personal=True)
        return

    allowed, sender_user = await _is_whisper_entitled(int(iq.from_user.id))
    if not allowed or sender_user is None:
        await iq.answer([], cache_time=0, is_personal=True)
        return

    recents = await db.list_whisper_recent_recipients(int(iq.from_user.id), limit=8)
    if not recents:
        bot_u = _resolve_bot_username(context)
        art = _whisper_instruction_article(
            "wh:hint_recents_empty",
            "🤫 راهنمای ارسال نجوا",
            "هنوز مخاطب اخیری نداری — انتهای پیام @username اضافه کن",
            (
                "🤫 <b>هنوز مخاطب اخیری نداری!</b>\n"
                "برای ارسال نجوا، یوزرنیم گیرنده را به انتهای پیام اضافه کن:\n"
                f"<code>@{html.escape(bot_u)} سلام @username</code>"
            ),
        )
        await iq.answer([art], cache_time=0, is_personal=True)
        return

    if len(body) > MAX_WHISPER_BODY_CHARS:
        art = _whisper_instruction_article(
            "wh:hint_long",
            "⚠️ متن نجوا بیش از حد طولانی است",
            f"حداکثر {MAX_WHISPER_BODY_CHARS} کاراکتر مجاز است",
            f"⚠️ متن نجوا نباید بیشتر از {MAX_WHISPER_BODY_CHARS} کاراکتر باشد.",
        )
        await iq.answer([art], cache_time=0, is_personal=True)
        return

    import time as _time

    batch_id = db.generate_whisper_public_key()
    sender_name = _format_user_display_name(iq.from_user, str(sender_user.get("first_name") or "کاربر"))
    sender_uname = (getattr(iq.from_user, "username", None) or sender_user.get("username") or "").strip().lstrip("@") or None
    payload = _WhisperDraftPayload(
        sender_user_id=int(sender_user["id"]),
        sender_tg_id=int(iq.from_user.id),
        sender_username=sender_uname,
        sender_name=sender_name,
        body=body,
        created_at_mono=_time.monotonic(),
        created_at_utc=datetime.now(timezone.utc),
        batch_id=batch_id,
    )

    options: list[_WhisperDraftOption] = []
    articles: list[InlineQueryResultArticle] = []
    for rec in recents:
        pk = db.generate_whisper_public_key()
        t_tid = rec.get("target_telegram_id")
        t_un = (rec.get("target_username") or "").strip().lstrip("@") or None
        t_nm = _clean_plain_name(rec.get("target_name") or "", f"@{t_un}" if t_un else "مخاطب", limit=48)
        opt = _WhisperDraftOption(
            public_key=pk,
            payload=payload,
            target_telegram_id=int(t_tid) if t_tid else None,
            target_username=t_un,
            target_name=t_nm,
        )
        options.append(opt)

        if t_un and t_nm and not t_nm.startswith("@"):
            title_lbl = f"🤫 نجوا برای {t_nm}"
            desc_lbl = f"@{t_un} • فقط گیرنده می‌تواند این پیام را بخواند"
        elif t_un:
            title_lbl = f"🤫 نجوا برای @{t_un}"
            desc_lbl = "فقط گیرنده می‌تواند این پیام را بخواند"
        else:
            title_lbl = f"🤫 نجوا برای {t_nm}"
            desc_lbl = "فقط گیرنده می‌تواند این پیام را بخواند"

        card_text, card_kb = build_whisper_envelope(
            sender_name,
            t_nm,
            pk,
            target_telegram_id=opt.target_telegram_id,
            target_username=t_un,
            target_name=t_nm,
            is_read=False,
            snooper_count=0,
        )
        articles.append(
            InlineQueryResultArticle(
                id=f"wh:{pk}",
                title=title_lbl,
                description=desc_lbl,
                input_message_content=InputTextMessageContent(
                    card_text,
                    parse_mode="HTML",
                    link_preview_options=_NO_PREVIEW,
                ),
                reply_markup=card_kb,
            )
        )

    _store_draft_batch(payload, options)
    await iq.answer(articles, cache_time=0, is_personal=True)


async def on_whisper_chosen_inline_result(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """ثبت قطعی پیش‌نویس انتخاب‌شده اینلاین در SQLite، به‌روزرسانی ۸ مخاطب اخیر و نوتیف پی‌وی."""
    cir = getattr(update, "chosen_inline_result", None)
    if cir is None or getattr(cir, "from_user", None) is None:
        return
    rid = str(getattr(cir, "result_id", "") or "").strip()
    if rid.startswith("wh:") or rid.startswith("wh-"):
        pk = rid[3:]
    else:
        pk = rid
    if not _WHISPER_KEY_RE.fullmatch(pk):
        return

    imid = str(getattr(cir, "inline_message_id", "") or "").strip() or None
    sender_tg_id = int(cir.from_user.id)

    lock = _get_key_lock(pk)
    async with lock:
        # پیش‌نویس باید از آنِ فرستنده باشد
        opt_peek = _DRAFTS.get(pk)
        if opt_peek is not None and int(opt_peek.payload.sender_tg_id) != sender_tg_id:
            return
        row, created_now, opt = await _materialize_pending_draft_if_any(
            pk,
            inline_message_id=imid,
        )
        if row is None or int(getattr(row, "sender_tg_id", 0) or 0) != sender_tg_id:
            return

    if created_now:
        await db.upsert_whisper_recent_recipient(
            sender_tg_id,
            target_telegram_id=_effective_target_id(row),
            target_username=getattr(row, "target_username", None),
            target_name=getattr(row, "target_name", "") or getattr(row, "target_label", ""),
        )
        await send_whisper_pv_notification(getattr(context, "bot", None), row)


# ═══════════════════════════════════════════════════
# تطبیق سخت‌گیرانه‌ی گیرنده و خواندن / لیست فضول‌ها / /start wh_<key>
# ═══════════════════════════════════════════════════


def _is_strict_recipient(whisper, clicker_tg_id: int, clicker_username: str | None) -> bool:
    """
    تطبیق اکید گیرنده: اگر target_telegram_id ثبت شده باشد، ONLY شناسه عددی معتبر است
    (هرگز به username برنمی‌گردد تا تعویض یوزرنیم باعث ربایش نجوا نشود).
    """
    eff_tid = _effective_target_id(whisper)
    if eff_tid is not None:
        return int(clicker_tg_id) == int(eff_tid)
    t_un = (getattr(whisper, "target_username", None) or "").strip().lstrip("@").lower()
    c_un = (clicker_username or "").strip().lstrip("@").lower()
    return bool(t_un and c_un and t_un == c_un)


def _build_pv_whisper_text(whisper) -> str:
    return (
        "🤫 <b>نجوا برای شما</b>\n"
        f"👤 از طرف: <b>{_isolate_name(getattr(whisper, 'sender_name', '') or 'کاربر', 'کاربر')}</b>\n"
        "┄┄┄┄┄┄┄┄┄┄\n"
        f"<blockquote>{_rtl_safe_body(getattr(whisper, 'body', ''))}</blockquote>"
    )


async def _deliver_whisper_to_recipient_pv(
    bot,
    whisper,
    recipient_tg_id: int,
    *,
    include_home_btn: bool = False,
) -> None:
    pv_text = _build_pv_whisper_text(whisper)
    kb = (
        InlineKeyboardMarkup([[styled_button("🏠 منوی اصلی", callback_data="back_main")]])
        if include_home_btn
        else None
    )
    await bot.send_message(
        chat_id=int(recipient_tg_id),
        text=pv_text,
        parse_mode="HTML",
        reply_markup=kb,
        link_preview_options=_NO_PREVIEW,
    )


async def cb_whisper_read(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """هندلر کلیک روی «📩 خواندن پیام» (`wh:read:<key>`)."""
    query = update.callback_query
    if not query or not query.from_user or not query.data:
        return

    parts = query.data.split(":", 2)
    if len(parts) != 3 or parts[0] != "wh" or parts[1] != "read":
        await query.answer("❌ دستور نامعتبر است.", show_alert=True)
        return

    pk = parts[2].strip()
    if not _WHISPER_KEY_RE.fullmatch(pk):
        await query.answer("🔒 این نجوا منقضی شده یا در دسترس نیست.", show_alert=True)
        return

    clicker_id = int(query.from_user.id)
    clicker_username = (getattr(query.from_user, "username", None) or "").strip().lstrip("@") or None
    clicker_name = _format_user_display_name(query.from_user, "کاربر")
    bot = getattr(context, "bot", None)
    imid = str(getattr(query, "inline_message_id", "") or "").strip() or None

    lock = _get_key_lock(pk)
    async with lock:
        whisper, created_now, _opt = await _materialize_pending_draft_if_any(
            pk,
            inline_message_id=imid,
        )
        if created_now and whisper is not None:
            await db.upsert_whisper_recent_recipient(
                int(whisper.sender_tg_id),
                target_telegram_id=_effective_target_id(whisper),
                target_username=getattr(whisper, "target_username", None),
                target_name=getattr(whisper, "target_name", "") or getattr(whisper, "target_label", ""),
            )

        if whisper is None:
            await query.answer("🔒 این نجوا منقضی شده یا در دسترس نیست.", show_alert=True)
            return

        if is_whisper_expired(whisper):
            if getattr(whisper, "status", "active") != "expired":
                await db.mark_whisper_expired(pk)
            await query.answer("🔒 این نجوا منقضی شده است.", show_alert=True)
            await expire_whisper_card_in_telegram(bot, whisper)
            return

        # بررسی گیرنده (حتماً پیش از بررسی فرستنده)
        if _is_strict_recipient(whisper, clicker_id, clicker_username):
            bot_uname = _resolve_bot_username(context)
            started_user = await db.get_user(clicker_id)
            if started_user is None:
                await query.answer(url=f"https://t.me/{bot_uname}?start=wh_{pk}")
                return

            body_text = str(getattr(whisper, "body", "") or "")
            was_missing_tid = _effective_target_id(whisper) is None
            old_tname = str(getattr(whisper, "target_name", "") or getattr(whisper, "target_label", "") or "")
            needs_name_backfill = bool(
                clicker_name
                and not clicker_name.startswith("@")
                and (not old_tname or old_tname.startswith("@") or old_tname.isdigit())
            )

            if len(body_text) <= _SHORT_READ_MAX_CHARS and _utf16_len(body_text) <= _MAX_POPUP_UTF16:
                try:
                    await query.answer(body_text, show_alert=True)
                    updated_w, was_first_read = await db.mark_whisper_read(
                        pk,
                        target_telegram_id=clicker_id,
                        target_username=clicker_username,
                        target_name=clicker_name,
                    )
                    if updated_w is not None:
                        if was_missing_tid or needs_name_backfill:
                            await db.backfill_whisper_recent_recipient_id(
                                int(updated_w.sender_tg_id),
                                target_telegram_id=clicker_id,
                                target_username=clicker_username,
                                target_name=clicker_name,
                            )
                        if was_first_read or needs_name_backfill:
                            card_txt, card_kb = build_whisper_card_from_row(updated_w)
                            await _edit_whisper_card(bot, updated_w, card_txt, card_kb)
                    return
                except BadRequest as exc:
                    logger.debug(f"Whisper popup fallback to PV (key={pk}): {type(exc).__name__}")

            # مسیر متن طولانی / ایموجی سنگین: ارسال کامل به پی‌وی
            if bot is None:
                await query.answer(url=f"https://t.me/{bot_uname}?start=wh_{pk}")
                return
            try:
                await _deliver_whisper_to_recipient_pv(bot, whisper, clicker_id)
            except (Forbidden, BadRequest):
                await query.answer(url=f"https://t.me/{bot_uname}?start=wh_{pk}")
                return

            preview = f"{_truncate_utf16(body_text, 155)}...\n(متن کامل در پی‌وی ارسال شد)"
            await query.answer(preview, show_alert=True)
            updated_w, was_first_read = await db.mark_whisper_read(
                pk,
                target_telegram_id=clicker_id,
                target_username=clicker_username,
                target_name=clicker_name,
            )
            if updated_w is not None:
                if was_missing_tid or needs_name_backfill:
                    await db.backfill_whisper_recent_recipient_id(
                        int(updated_w.sender_tg_id),
                        target_telegram_id=clicker_id,
                        target_username=clicker_username,
                        target_name=clicker_name,
                    )
                if was_first_read or needs_name_backfill:
                    card_txt, card_kb = build_whisper_card_from_row(updated_w)
                    await _edit_whisper_card(bot, updated_w, card_txt, card_kb)
            return

        # پیش‌نمایش برای فرستنده اصلی (بدون ثبت خواندن یا فضول)
        if clicker_id == int(getattr(whisper, "sender_tg_id", 0) or 0):
            await query.answer(
                _truncate_utf16(str(getattr(whisper, "body", "") or ""), _MAX_POPUP_UTF16),
                show_alert=True,
            )
            return

        # ثبت فضول و هشدار فوری
        updated_w, added_new, _scount = await db.record_whisper_snooper(
            pk,
            user_id=clicker_id,
            name=clicker_name,
        )
        await query.answer(
            "🚫 این نجوا برای تو نیست! اسمت تو لیست فضول‌ها ثبت شد 👀",
            show_alert=True,
        )
        if added_new and updated_w is not None:
            _card_txt, card_kb = build_whisper_card_from_row(updated_w)
            await _edit_whisper_card_markup(bot, updated_w, card_kb)


async def cb_whisper_snoop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """هندلر کلیک روی «👀 فضول‌ها (N)» (`wh:snoop:<key>`)."""
    query = update.callback_query
    if not query or not query.from_user or not query.data:
        return

    parts = query.data.split(":", 2)
    if len(parts) != 3 or parts[0] != "wh" or parts[1] != "snoop":
        await query.answer("❌ دستور نامعتبر است.", show_alert=True)
        return

    pk = parts[2].strip()
    if not _WHISPER_KEY_RE.fullmatch(pk):
        await query.answer("🔒 این نجوا منقضی شده یا در دسترس نیست.", show_alert=True)
        return

    bot = getattr(context, "bot", None)
    imid = str(getattr(query, "inline_message_id", "") or "").strip() or None

    lock = _get_key_lock(pk)
    async with lock:
        whisper, created_now, _opt = await _materialize_pending_draft_if_any(
            pk,
            inline_message_id=imid,
        )
        if created_now and whisper is not None:
            await db.upsert_whisper_recent_recipient(
                int(whisper.sender_tg_id),
                target_telegram_id=_effective_target_id(whisper),
                target_username=getattr(whisper, "target_username", None),
                target_name=getattr(whisper, "target_name", "") or getattr(whisper, "target_label", ""),
            )

        if whisper is None:
            await query.answer("🔒 این نجوا منقضی شده یا در دسترس نیست.", show_alert=True)
            return

        if is_whisper_expired(whisper):
            if getattr(whisper, "status", "active") != "expired":
                await db.mark_whisper_expired(pk)
            await query.answer("🔒 این نجوا منقضی شده است.", show_alert=True)
            await expire_whisper_card_in_telegram(bot, whisper)
            return

        snoopers = _parse_snoopers(getattr(whisper, "snoopers_json", "[]"))
        total = len(snoopers)
        if total == 0:
            await query.answer("👀 هنوز هیچ فضولی روی این نجوا کلیک نکرده!", show_alert=True)
            return

        shown = snoopers[:10]
        lines = [f"👀 لیست فضول‌ها ({total} نفر):"]
        for item in shown:
            nm = _clean_plain_name(item.get("name", "کاربر"), "کاربر", limit=28)
            lines.append(f"• {nm}")
        if total > len(shown):
            lines.append(f"… و {total - len(shown)} نفر دیگر")
        popup = _truncate_utf16("\n".join(lines), _MAX_POPUP_UTF16)
        await query.answer(popup, show_alert=True)


async def cb_whisper_legacy(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """فالبک تمیز برای دکمه‌های قدیمی `wh:r:<token>` از فاز ۲۳."""
    query = update.callback_query
    if query is not None:
        await query.answer("🔒 این پیام منقضی شده است.", show_alert=True)


async def handle_whisper_start_deeplink(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    raw_key: str,
) -> None:
    """مدیریت لینک هوشمند `/start wh_<key>` در پی‌وی ربات پیش از منوی خوش‌آمد."""
    msg = getattr(update, "effective_message", None) or getattr(update, "message", None)
    tg_user = getattr(update, "effective_user", None)
    if msg is None or tg_user is None:
        return

    pk = str(raw_key or "").strip()
    clicker_id = int(tg_user.id)
    clicker_username = (getattr(tg_user, "username", None) or "").strip().lstrip("@") or None
    clicker_name = _format_user_display_name(tg_user, "کاربر")

    # تضمین وجود رکورد حداقلی کاربر تا کلیک‌های بعدی او را استارت‌شده بشناسد
    if await db.get_user(clicker_id) is None:
        await db.create_user(
            telegram_id=clicker_id,
            first_name=getattr(tg_user, "first_name", "") or "",
            username=clicker_username or "",
        )

    if not _WHISPER_KEY_RE.fullmatch(pk):
        await msg.reply_text("🔒 این نجوا منقضی شده یا در دسترس نیست.")
        return

    bot = getattr(context, "bot", None)
    lock = _get_key_lock(pk)
    async with lock:
        whisper, created_now, _opt = await _materialize_pending_draft_if_any(pk)
        if created_now and whisper is not None:
            await db.upsert_whisper_recent_recipient(
                int(whisper.sender_tg_id),
                target_telegram_id=_effective_target_id(whisper),
                target_username=getattr(whisper, "target_username", None),
                target_name=getattr(whisper, "target_name", "") or getattr(whisper, "target_label", ""),
            )

        if whisper is None:
            await msg.reply_text("🔒 این نجوا منقضی شده یا در دسترس نیست.")
            return

        if is_whisper_expired(whisper):
            if getattr(whisper, "status", "active") != "expired":
                await db.mark_whisper_expired(pk)
            await expire_whisper_card_in_telegram(bot, whisper)
            await msg.reply_text("🔒 این نجوا منقضی شده است.")
            return

        if not _is_strict_recipient(whisper, clicker_id, clicker_username):
            await msg.reply_text("🚫 این نجوا برای تو نیست.")
            return

        was_missing_tid = _effective_target_id(whisper) is None
        old_tname = str(getattr(whisper, "target_name", "") or getattr(whisper, "target_label", "") or "")
        needs_name_backfill = bool(
            clicker_name
            and not clicker_name.startswith("@")
            and (not old_tname or old_tname.startswith("@") or old_tname.isdigit())
        )
        updated_w, was_first_read = await db.mark_whisper_read(
            pk,
            target_telegram_id=clicker_id,
            target_username=clicker_username,
            target_name=clicker_name,
        )
        target_w = updated_w or whisper
        if was_missing_tid or needs_name_backfill:
            await db.backfill_whisper_recent_recipient_id(
                int(target_w.sender_tg_id),
                target_telegram_id=clicker_id,
                target_username=clicker_username,
                target_name=clicker_name,
            )

        pv_text = _build_pv_whisper_text(target_w)
        kb = InlineKeyboardMarkup([[styled_button("🏠 منوی اصلی", callback_data="back_main")]])
        await msg.reply_text(
            pv_text,
            parse_mode="HTML",
            reply_markup=kb,
            link_preview_options=_NO_PREVIEW,
        )

        if was_first_read or needs_name_backfill:
            card_txt, card_kb = build_whisper_card_from_row(target_w)
            await _edit_whisper_card(bot, target_w, card_txt, card_kb)
