"""
موتور خالص فونت، منطقه‌ی زمانی تهران و برش امن UTF-16 برای قابلیت ساعت کنار اسم (`name_clock`).
بدون وابستگی به `bot/` یا `plugins/` تا توسط هر دو لایه مشترک استفاده شود.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]
    ZoneInfoNotFoundError = Exception  # type: ignore[assignment]

_TEHRAN_FIXED_TZ = timezone(timedelta(hours=3, minutes=30))
_ASCII_DIGITS = "0123456789"


@dataclass(frozen=True, slots=True)
class ClockFontStyle:
    font_id: str
    title_fa: str
    digits: str
    prefix: str = ""
    suffix: str = ""


FONT_STYLES: tuple[ClockFontStyle, ...] = (
    ClockFontStyle("normal", "ساده", "0123456789"),
    ClockFontStyle("persian", "فارسی", "۰۱۲۳۴۵۶۷۸۹"),
    ClockFontStyle("bold", "ضخیم", "𝟎𝟏𝟐𝟑𝟒𝟓𝟔𝟕𝟖𝟗"),
    ClockFontStyle("sans_bold", "مدرن ضخیم", "𝟬𝟭𝟮𝟯𝟰𝟱𝟲𝟳𝟴𝟵"),
    ClockFontStyle("mono", "تایپ‌رایتری", "𝟶𝟷𝟸𝟹𝟺𝟻𝟼𝟽𝟾𝟿"),
    ClockFontStyle("double", "توخالی", "𝟘𝟙𝟚𝟛𝟜𝟝𝟞𝟟𝟠𝟡"),
    ClockFontStyle("circled", "دایره‌ای", "⓪①②③④⑤⑥⑦⑧⑨"),
    ClockFontStyle("bracket", "کادردار", "𝟎𝟏𝟐𝟑𝟒𝟓𝟔𝟕𝟖𝟗", prefix="【", suffix="】"),
)

FONT_MAP: dict[str, ClockFontStyle] = {f.font_id: f for f in FONT_STYLES}
DEFAULT_FONT_ID = "bold"

_TRANS_TABLES: dict[str, dict[int, str]] = {
    f.font_id: str.maketrans(_ASCII_DIGITS, f.digits) for f in FONT_STYLES
}


def tehran_now(now_dt: datetime | None = None) -> datetime:
    """زمان فعلی تهران با fallback امن در صورت نبود tzdata (مثل ویندوز)."""
    tz = _TEHRAN_FIXED_TZ
    if ZoneInfo is not None:
        try:
            tz = ZoneInfo("Asia/Tehran")
        except (ZoneInfoNotFoundError, Exception):
            tz = _TEHRAN_FIXED_TZ

    if now_dt is None:
        return datetime.now(tz)
    if now_dt.tzinfo is None:
        return now_dt.replace(tzinfo=timezone.utc).astimezone(tz)
    return now_dt.astimezone(tz)


def normalize_font_id(font_id: str | None) -> str:
    fid = (font_id or "").strip().lower()
    if fid in FONT_MAP:
        return fid
    return DEFAULT_FONT_ID


def resolve_font_selector(raw: str | None) -> str | None:
    """تبدیل شماره (۱..۸ / 1..8) یا شناسه فونت به font_id معتبر، یا None."""
    s = (raw or "").strip().lower().translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
    if not s:
        return None
    if s in FONT_MAP:
        return s
    if s.isdigit():
        idx = int(s)
        if 1 <= idx <= len(FONT_STYLES):
            return FONT_STYLES[idx - 1].font_id
    for f in FONT_STYLES:
        if f.title_fa == s:
            return f.font_id
    return None


def format_clock_time(font_id: str | None, now_dt: datetime | None = None) -> str:
    """تبدیل زمان فعلی تهران به ساعت HH:MM با فونت انتخابی."""
    fid = normalize_font_id(font_id)
    style = FONT_MAP[fid]
    hhmm = tehran_now(now_dt).strftime("%H:%M")
    styled = hhmm.translate(_TRANS_TABLES[fid])
    return f"{style.prefix}{styled}{style.suffix}"


def utf16_len(text: str) -> int:
    """طول دقیق رشته بر حسب واحدهای UTF-16 (معیار محدودیت ۶۴ تایی تلگرام)."""
    if not text:
        return 0
    return len(text.encode("utf-16-le")) // 2


def clamp_utf16(text: str, max_utf16: int = 64) -> str:
    """کوتاه‌سازی رشته بر حسب واحدهای UTF-16 بدون بریدن جفت‌های surrogate."""
    s = text or ""
    if max_utf16 <= 0:
        return ""
    while s and utf16_len(s) > max_utf16:
        s = s[:-1]
    return s


def build_clock_last_name(
    original_last_name: str | None,
    styled_time: str,
    max_utf16: int = 64,
) -> str:
    """
    ساخت `last_name` حاوی نام خانوادگی اصلی + ساعت، کاملاً محدود به ≤ 64 واحد UTF-16.
    هرگز به `first_name` دست نمی‌زند و جفت‌های surrogate ایموجی/فونت را نمی‌شکند.
    """
    time_part = clamp_utf16((styled_time or "").strip(), max_utf16)
    orig = (original_last_name or "").strip()
    if not orig:
        return time_part

    candidate = f"{orig} {time_part}"
    if utf16_len(candidate) <= max_utf16:
        return candidate

    while orig:
        orig = orig[:-1].rstrip()
        if not orig:
            break
        candidate = f"{orig} {time_part}"
        if utf16_len(candidate) <= max_utf16:
            return candidate
    return time_part


def format_live_name_preview(
    first_name: str | None,
    original_last_name: str | None,
    font_id: str | None,
    now_dt: datetime | None = None,
) -> str:
    """پیش‌نمایش واقعی نمایش اسم کامل کاربر در تلگرام."""
    first = (first_name or "").strip() or "کاربر"
    styled = format_clock_time(font_id, now_dt=now_dt)
    last_with_clock = build_clock_last_name(original_last_name, styled)
    return f"{first} {last_with_clock}".strip()
