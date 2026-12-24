"""
لایه‌ی متمرکز پیام‌های خطا و هشدار انسانی و قابل‌اقدام به زبان فارسی (Phase 19C-1).

اصول معماری و ایمنی:
  • ۱۰۰٪ کتابخانه استاندارد پایتون (بدون وابستگی به bot/، core/ یا database/).
  • هرگز متن خام exception، نام کلاس خطای انگلیسی، جزئیات SQL/HTTP، دستور توسعه‌دهنده
    (مثل BotFather / pip install / .env)، کاراکترهای `<` `>` `&` یا ایموجی‌های
    BiDi-L (`ℹ️`, `🆔`, `🆘`, `🆓`, `🅰️`) را در خروجی کاربری برنمی‌گرداند.
"""

from __future__ import annotations

import re

_HAS_PERSIAN_RE = re.compile(r"[\u0600-\u06FF]")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MULTI_WS_RE = re.compile(r"\s+")
_WAIT_SECONDS_RE = re.compile(
    r"(?:wait(?:\s+of)?|retry[\s_-]*after|floodwait\w*\D+|صبر\D*?)(\d+)\s*(?:seconds?|secs?|s\b|ثانیه)?",
    re.I,
)
_BANNED_BIDI_EMOJIS: tuple[str, ...] = ("ℹ️", "ℹ", "🆔", "🆘", "🆓", "🅰️", "🅰")

_TECH_LEAK_RE = re.compile(
    r"(?:traceback|exception|errno|sqlite|sqlalchemy|httpx|aiohttp|telethon|pyrogram|"
    r"botfather|pip\s+install|nonetype|attributeerror|typeerror|valueerror|keyerror|"
    r"runtimeerror|rpcerror|\brpc\b|\berror\b|\b(?:4\d\d|5\d\d)\b)",
    re.I,
)

# کدهای خطای داخلی دیده‌شده در بخش‌های مختلف پروژه
_KNOWN_INTERNAL_CODES: dict[str, str] = {
    "account_not_connected": "اکانت تلگرام متصل نیست؛ اول از ربات اکانت را وصل کن.",
    "job_running": "یک فوروارد دیگر همین حالا در حال اجراست؛ صبر کن تا تمام شود.",
    "user_banned": "حساب کاربری شما در حال حاضر مسدود است.",
    "user_not_found": "حساب کاربری پیدا نشد؛ لطفاً /start را در ربات بزن.",
    "missions_disabled": "بخش ماموریت‌ها موقتاً توسط مدیریت غیرفعال شده است.",
    "already_claimed": "جایزه این ماموریت قبلاً دریافت شده است.",
    "not_completed": "این ماموریت هنوز تکمیل نشده است.",
    "invalid_mission": "ماموریت انتخاب‌شده معتبر نیست.",
    "insufficient_balance": "موجودی سکه کافی نیست.",
    "daily_cap_reached": "سقف سود روزانه این سطح تکمیل شده است؛ ریست در ۰۰:۰۰ تهران انجام می‌شود.",
    "daily_token_cap_reached": "سهمیه خرید امروزت تکمیل شده؛ ریست در ۰۰:۰۰ تهران انجام می‌شود.",
    "tier_locked": "این بخش در سطح فعلی فعال نیست.",
    "referral_disabled": "سیستم دعوت دوستان موقتاً توسط مدیریت غیرفعال شده است.",
    "active_pve_exists": "یک بازی شرطی فعال دیگر داری؛ اول همان را تمام کن.",
    "active_lobby_exists": "یک میز باز دیگر داری؛ اول همان را تمام یا لغو کن.",
    "open_lobby_exists": "یک میز باز دیگر داری؛ اول همان را تمام یا لغو کن.",
    "max_pvp_reached": "سقف میزهای هم‌زمان شرطی پر شده است.",
    "duplicate_session": "این درخواست قبلاً ثبت شده است؛ یک کارت جدید باز کن.",
    "stake_out_of_range": "مبلغ شرط در محدوده مجاز سطح فعلی شما نیست.",
    "invalid_stake": "مبلغ شرط انتخاب‌شده معتبر نیست.",
    "invalid_amount": "مقدار واردشده معتبر نیست.",
    "lobby_full": "ظرفیت این میز تکمیل شده است.",
    "already_joined": "قبلاً وارد این میز شده‌اید.",
}


def _strip_unsafe_chars(text: str) -> str:
    s = _HTML_TAG_RE.sub(" ", str(text or ""))
    s = s.replace("<", " ").replace(">", " ").replace("&", " ")
    for em in _BANNED_BIDI_EMOJIS:
        s = s.replace(em, "")
    return _MULTI_WS_RE.sub(" ", s).strip()


def _format_wait_duration_fa(seconds: int | float | None) -> str:
    if seconds is None:
        return "چند لحظه"
    try:
        sec = int(round(float(seconds)))
    except (TypeError, ValueError, OverflowError):
        return "چند لحظه"
    if sec <= 0:
        return "چند لحظه"
    if sec < 60:
        return f"{sec} ثانیه"
    if sec < 3600:
        return f"{max(1, round(sec / 60))} دقیقه"
    return f"{max(1, round(sec / 3600))} ساعت"


def _extract_wait_seconds(exc: BaseException | str | None, text: str) -> int | None:
    if isinstance(exc, BaseException):
        for attr in ("seconds", "retry_after"):
            val = getattr(exc, attr, None)
            if isinstance(val, (int, float)) and val > 0:
                return int(val)
    m = _WAIT_SECONDS_RE.search(text or "")
    if m:
        try:
            v = int(m.group(1))
            if v > 0:
                return v
        except ValueError:
            pass
    return None


def _exc_chain_text(exc: BaseException | str | None) -> tuple[str, str]:
    """برگرداندن (اسامی کلاس‌ها در MRO، متن ترکیبی خام) فقط برای تطبیق داخلی."""
    if exc is None:
        return "", ""
    if isinstance(exc, BaseException):
        cls_names = " ".join(c.__name__ for c in type(exc).__mro__ if c is not object)
        return cls_names.lower(), str(exc)
    raw = str(exc)
    return raw.lower(), raw


def _match_common_error(exc: BaseException | str | None, cls_low: str, raw: str) -> str | None:
    combined = f"{cls_low} {raw.lower()}"

    if any(
        tok in combined
        for tok in ("floodwait", "slowmodewait", "phonenumberflood", "retryafter", "wait of ", "too many requests")
    ):
        sec = _extract_wait_seconds(exc, raw)
        dur = _format_wait_duration_fa(sec) if sec else "چند لحظه"
        return f"محدودیت موقت تلگرام فعال شده؛ لطفاً حدود {dur} صبر کن و دوباره تلاش کن."

    if any(tok in combined for tok in ("chatwriteforbidden", "chatadminrequired", "chatsendmediaforbidden", "write forbidden")):
        return "در این چت اجازه ارسال پیام یا فایل نداری."

    if any(tok in combined for tok in ("chatsendinlineforbidden", "botinlinedisabled", "inlinebotrequired", "inline forbidden")):
        return "ارسال پنل دکمه‌ای در این چت محدود است."

    if any(tok in combined for tok in ("channelprivate", "channelinvalid", "chatforbidden", "channel_private")):
        return "به این کانال یا گروه دسترسی نداری (یا لینک خصوصی و نامعتبر است)."

    if "usernotparticipant" in combined or "not a participant" in combined:
        return "برای این کار باید اول عضو کانال یا گروه مورد نظر باشی."

    if any(
        tok in combined
        for tok in (
            "usernameinvalid",
            "usernamenotoccupied",
            "peeridinvalid",
            "could not find the input entity",
            "cannot find any entity",
            "no user has",
            "invalid peer",
        )
    ):
        return "آیدی یا لینک واردشده پیدا نشد؛ لطفاً درستی آن را چک کن."

    if any(tok in combined for tok in ("messageidinvalid", "messagenotmodified", "messagedeleteforbidden")):
        return "این پیام دیگر در دسترس نیست یا قابل تغییر نیست."

    if any(
        tok in combined
        for tok in (
            "userprivacyrestricted",
            "userisblocked",
            "peerflood",
            "bot was blocked",
            "user is deactivated",
            "privacy restricted",
        )
    ):
        return "به‌دلیل تنظیمات حریم خصوصی یا محدودیت تلگرام، ارسال پیام به این کاربر ممکن نیست."

    if any(tok in combined for tok in ("timeouterror", "timedout", "readtimeout", "connecttimeout", "timed out", "timeout")):
        return "پاسخ‌دهی طول کشید؛ لطفاً چند لحظه بعد دوباره امتحان کن."

    if any(tok in combined for tok in ("connectionerror", "connecterror", "networkerror", "connection refused", "connection reset", "errno")):
        return "اختلال موقتی در ارتباط پیش آمد؛ لطفاً کمی بعد دوباره تلاش کن."

    if any(tok in combined for tok in ("ratelimit", "rate limit", "quota", "429")):
        return "سرویس موقتاً شلوغ است؛ لطفاً چند ثانیه بعد دوباره امتحان کن."

    if any(tok in combined for tok in ("operationalerror", "integrityerror", "sqlalchemy", "sqlite", "database is locked")):
        return "خطای موقتی در ذخیره‌سازی اطلاعات پیش آمد؛ لطفاً چند لحظه بعد دوباره امتحان کن."

    return None


def humanize_error(
    exc: BaseException | str | None,
    *,
    action: str = "",
    default: str = "",
) -> str:
    """تبدیل ایمن خطاهای فنی/کدهای داخلی به متن فارسی انسانی بدون هیچ نشت فنی یا تگ HTML."""
    fallback = (
        f"خطا در {action}؛ لطفاً کمی بعد دوباره تلاش کن."
        if action
        else (default or "خطای موقتی پیش آمد؛ لطفاً کمی بعد دوباره تلاش کن.")
    )
    fallback = _strip_unsafe_chars(fallback) or "خطای موقتی پیش آمد؛ لطفاً کمی بعد دوباره تلاش کن."

    if exc is None:
        return fallback

    if isinstance(exc, str):
        stripped = exc.strip()
        if not stripped:
            return fallback
        known = _KNOWN_INTERNAL_CODES.get(stripped.lower())
        if known:
            return _strip_unsafe_chars(known)

    cls_low, raw = _exc_chain_text(exc)
    matched = _match_common_error(exc, cls_low, raw)
    if matched:
        return _strip_unsafe_chars(matched)

    if isinstance(exc, BaseException):
        return fallback

    # رشته غیر-exception: اگر شامل واژه‌های فنی است یا هیچ حرف فارسی ندارد، نمایش نده
    if _TECH_LEAK_RE.search(raw) or not _HAS_PERSIAN_RE.search(raw):
        return fallback

    clean = _strip_unsafe_chars(raw)
    return clean if clean and _HAS_PERSIAN_RE.search(clean) else fallback


def humanize_inline_error(exc: BaseException | str | None) -> str:
    """نگاشت یکپارچه خطای ارسال پنل inline از سلف‌بات (بدون نام کلاس انگلیسی یا BotFather)."""
    cls_low, raw = _exc_chain_text(exc)
    combined = f"{cls_low} {raw.lower()}"

    if "botinlinedisabled" in combined or "bot inline disabled" in combined:
        return "حالت دکمه‌ای ربات موقتاً در دسترس نیست"
    if any(tok in combined for tok in ("chatsendinlineforbidden", "inlinebotrequired", "forbidden", "inline")):
        return "ارسال پنل دکمه‌ای در این چت مجاز نیست"
    if "floodwait" in combined or "slowmode" in combined:
        sec = _extract_wait_seconds(exc, raw)
        dur = _format_wait_duration_fa(sec) if sec else "چند لحظه"
        return f"محدودیت موقت تلگرام ({dur} صبر کن)"
    if any(tok in combined for tok in ("timeout", "timed out", "timedout")):
        return "ربات کنترلی به موقع پاسخ نداد"
    return "ارسال پنل دکمه‌ای موقتاً ناموفق بود"


def humanize_login_error(exc: BaseException | str | None) -> str:
    """نگاشت خطاهای ورود تلگرام (شماره، کد، تایید دو مرحله‌ای) به فارسی روشن و قابل‌اقدام."""
    cls_low, raw = _exc_chain_text(exc)
    combined = f"{cls_low} {raw.lower()}"

    if "phonenumberinvalid" in combined or "phone number invalid" in combined:
        return "شماره موبایل معتبر نیست؛ لطفاً با کد کشور بنویس، مثلاً +989123456789 (بدون خط تیره و فاصله)."
    if "phonenumberbanned" in combined or "phone number banned" in combined:
        return "این شماره از طرف تلگرام مسدود شده و امکان اتصال ندارد."
    if any(tok in combined for tok in ("phonecodeinvalid", "phonecodeempty", "phone code invalid", "phone code empty")):
        return "کد تایید واردشده اشتباه است؛ کد ۵ رقمی داخل تلگرام را دوباره وارد کن."
    if "phonecodeexpired" in combined or "phone code expired" in combined:
        return "مهلت کد تایید تمام شده است؛ لطفاً دوباره روی «اتصال اکانت» بزن."
    if "sessionpasswordneeded" in combined:
        return "اکانت رمز تایید دو مرحله‌ای دارد؛ لطفاً رمز دومرحله‌ای را بفرست."
    if "passwordhashinvalid" in combined or "password hash invalid" in combined:
        return "رمز تایید دو مرحله‌ای اشتباه است؛ لطفاً دوباره وارد کن."
    if any(tok in combined for tok in ("phonenumberflood", "floodwait", "too many requests")):
        sec = _extract_wait_seconds(exc, raw)
        dur = _format_wait_duration_fa(sec) if sec else "چند لحظه"
        return f"تعداد تلاش‌ها زیاد بوده؛ لطفاً حدود {dur} صبر کن و دوباره امتحان کن."

    return humanize_error(exc, action="ورود به اکانت")


def humanize_toast(
    text: str | None,
    *,
    fallback: str = "خطای موقتی پیش آمد؛ دوباره تلاش کن.",
    max_len: int = 190,
) -> str:
    """آماده‌سازی پیام toast/alert امن برای `query.answer` (بدون None/HTML/BiDi-L و <= max_len)."""
    fb = _strip_unsafe_chars(fallback) or "خطای موقتی پیش آمد؛ دوباره تلاش کن."
    if text is None:
        cleaned = fb
    else:
        raw_s = str(text).strip()
        if not raw_s or raw_s.lower() == "none":
            cleaned = fb
        else:
            cleaned = _strip_unsafe_chars(raw_s)
            if not cleaned or _TECH_LEAK_RE.search(cleaned) or not _HAS_PERSIAN_RE.search(cleaned):
                cleaned = fb

    limit = max(20, int(max_len))
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


_SAFE_VAL_LEAK_RE = re.compile(
    r"(?:traceback|error|exception|sqlite|sqlalchemy|telethon|"
    r"select\s|invalid literal|\.py\b|https?://|0x|\n)",
    re.IGNORECASE,
)


def safe_user_error_text(
    exc: Exception,
    fallback: str = "خطای موقتی رخ داد؛ دوباره تلاش کن.",
) -> str:
    """نمایش امن خطا به کاربر: فقط ValueError فارسی کوتاه بدون نشت فنی، وگرنه humanize_error."""
    if isinstance(exc, ValueError):
        raw = _strip_unsafe_chars(str(exc or "").strip())
        if (
            raw
            and len(raw) <= 180
            and _HAS_PERSIAN_RE.search(raw)
            and not _SAFE_VAL_LEAK_RE.search(raw)
        ):
            return raw
    return humanize_error(exc, action=fallback)

