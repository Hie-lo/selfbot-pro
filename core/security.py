"""
اعتبارسنجی ورودی‌ها، rate limiting، امنیت فایل
"""

import re
import os
import time
import hashlib
import logging
from collections import defaultdict
from datetime import datetime, timedelta, timezone

logger = logging.getLogger("security")

# ── Rate Limiter ──

_rate_limits: dict[str, list[float]] = defaultdict(list)


def check_rate_limit(
    user_id: int,
    action: str,
    max_calls: int,
    window_seconds: int,
) -> bool:
    key = f"{user_id}:{action}"
    now = time.time()
    _rate_limits[key] = [
        t for t in _rate_limits[key] if now - t < window_seconds
    ]
    if len(_rate_limits[key]) >= max_calls:
        logger.warning(f"Rate limit hit: user={user_id} action={action}")
        return False
    _rate_limits[key].append(now)
    return True


def prune_rate_limits(max_age_seconds: int = 3600) -> int:
    """
    حذف کلیدهای قدیمی rate limiter — بدون این، دیکشنری با هر کاربر/اکشن
    جدید برای همیشه بزرگ می‌شد (نشت حافظه).
    """
    now = time.time()
    dead = [
        k for k, calls in _rate_limits.items()
        if not calls or now - calls[-1] > max_age_seconds
    ]
    for k in dead:
        _rate_limits.pop(k, None)
    return len(dead)


# ── Subscription ──


def is_subscription_active(user: dict | None) -> bool:
    """
    آیا کاربر اشتراک معتبر دارد؟ (مرجع واحد — ربات و موتور هر دو از این
    استفاده می‌کنند تا منطق انقضا در یک جا باشد)
    """
    if not user:
        return False
    if user.get("is_banned"):
        return False
    # مالک ربات برای استفاده از سلف‌بات خودش نیازی به خرید اشتراک ندارد
    from config import ADMIN_TELEGRAM_ID
    if ADMIN_TELEGRAM_ID and user.get("telegram_id") == ADMIN_TELEGRAM_ID:
        return True
    if (user.get("plan") or "free") == "free":
        return False
    expires = user.get("plan_expires_at")
    if not expires:
        return False
    if getattr(expires, "tzinfo", None) is None:
        expires = expires.replace(tzinfo=timezone.utc)
    return expires > datetime.now(timezone.utc)


# ── Validators ──

_OTP_DIGIT_TRANS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def _normalize_digits(text: str) -> str:
    return (text or "").translate(_OTP_DIGIT_TRANS)


def validate_phone(phone: str) -> str | None:
    cleaned = re.sub(r"[\s\-\(\)]+", "", _normalize_digits(phone).strip())
    if re.match(r"^\+\d{10,15}$", cleaned):
        return cleaned
    return None


def validate_telegram_code(code: str) -> str | None:
    cleaned = re.sub(r"[\s\-\.\u200c]+", "", _normalize_digits(code).strip())
    if re.match(r"^\d{5,6}$", cleaned):
        return cleaned
    return None


def validate_2fa_password(password: str) -> str | None:
    if password and 0 < len(password) <= 128:
        return password
    return None


def validate_url(url: str) -> str | None:
    cleaned = url.strip()
    if re.match(r"^https?://[^\s<>\"']+$", cleaned):
        return cleaned
    return None


def _strip_url_query_and_fragment(url: str) -> str:
    """حذف پارامترهای کوئری (?...)، فرگمنت (#...) و اسلش‌های انتهایی لینک."""
    cleaned = (url or "").strip()
    cleaned = re.split(r"[?#]", cleaned, maxsplit=1)[0]
    return cleaned.rstrip("/")


def validate_telegram_link(url: str):
    cleaned = _strip_url_query_and_fragment(url)
    # https://t.me/channel/123  یا  https://t.me/channel/topic/123
    m = re.match(
        r"^(?:https?://)?(?:t|telegram)\.me/([a-zA-Z]\w{3,})(?:/\d+)?/(\d+)$",
        cleaned,
    )
    if m and m.group(1).lower() != "joinchat":
        return m.group(1), int(m.group(2))
    # https://t.me/c/123456/789  یا  https://t.me/c/123456/topic/789
    m = re.match(
        r"^(?:https?://)?(?:t|telegram)\.me/c/(\d+)(?:/\d+)?/(\d+)$",
        cleaned,
    )
    if m:
        return m.group(1), int(m.group(2))
    return None


def extract_invite_hash(text: str) -> str | None:
    """
    هش لینک دعوت گروه/کانال خصوصی.

    پشتیبانی: t.me/+AbCdEf، t.me/joinchat/AbCdEf و خودِ هش خام.
    """
    cleaned = _strip_url_query_and_fragment(text)

    m = re.match(r"^(?:https?://)?(?:t|telegram)\.me/(?:\+|joinchat/)([A-Za-z0-9_-]{8,})$", cleaned)
    if m:
        return m.group(1)

    # اگر خود هش را فرستاده باشد (+AbCdEf)
    m = re.match(r"^\+([A-Za-z0-9_-]{8,})$", cleaned)
    if m:
        return m.group(1)

    return None


def validate_telegram_chat_link(url: str) -> str | None:
    """
    اعتبارسنجی لینک کانال/گروه/دعوت برای resolve کردن entity تلگرام.

    خروجی چیزی است که `client.get_entity()` می‌فهمد:
      `name` (یوزرنیم) | `1234567890` (فرم c/) | `+AbCdEf` (لینک دعوت)

    پشتیبانی: t.me/name · t.me/name/123 · t.me/c/123/456 ·
              t.me/+hash · t.me/joinchat/hash
    """
    cleaned = _strip_url_query_and_fragment(url)

    invite = extract_invite_hash(cleaned)
    if invite:
        return f"+{invite}"

    # https://t.me/channel  یا  https://t.me/channel/123
    m = re.match(r"^(?:https?://)?(?:t|telegram)\.me/([a-zA-Z]\w{3,})(?:/\d+)*$", cleaned)
    if m:
        return m.group(1)

    # https://t.me/c/123456  یا  https://t.me/c/123456/789
    m = re.match(r"^(?:https?://)?(?:t|telegram)\.me/c/(\d+)(?:/\d+)*$", cleaned)
    if m:
        return m.group(1)

    return None


def validate_interval(
    value: int, min_val: int = 10, max_val: int = 86400
) -> bool:
    return min_val <= value <= max_val


def calc_plan_expiry(days: int, current_expiry=None):
    """
    محاسبه انقضای پلن.
    اگر اشتراک فعلی هنوز تمام نشده باشد، روزها به آن اضافه می‌شود.
    """
    now = datetime.now(timezone.utc)
    base = now
    if current_expiry is not None:
        if hasattr(current_expiry, "tzinfo") and current_expiry.tzinfo is None:
            current_expiry = current_expiry.replace(tzinfo=timezone.utc)
        if current_expiry > now:
            base = current_expiry
    return base + timedelta(days=days)


# ── Sanitizers ──


def sanitize_text(text: str, max_length: int = 4096) -> str:
    if not text:
        return ""
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)
    return cleaned[:max_length]


def sanitize_filename(name: str) -> str:
    if not name:
        return "unnamed"
    cleaned = re.sub(r"[^\w\-.]", "_", name)
    cleaned = cleaned.replace("..", "_")
    return cleaned[:255]


# ── Hashing ──


def hash_phone(phone: str) -> str:
    """
    هش کلیددار (HMAC-SHA256) شماره تلفن.

    قبلاً SHA-256 ساده بود؛ فضای شماره‌تلفن‌ها کوچک است و با نشت دیتابیس
    در چند دقیقه brute-force می‌شد. حالا بدون ENCRYPTION_KEY قابل برگشت نیست.
    """
    import hmac
    from config import ENCRYPTION_KEY
    key = hashlib.sha256(b"phone-hash:" + ENCRYPTION_KEY.encode("utf-8")).digest()
    return hmac.new(key, phone.encode("utf-8"), hashlib.sha256).hexdigest()


# ── File Validation ──

ALLOWED_MAGIC = {
    b"\xff\xd8\xff": "image/jpeg",
    b"\x89PNG": "image/png",
    b"GIF8": "image/gif",
    b"RIFF": "image/webp",
}

ALLOWED_VIDEO_SIGNATURES = [
    (b"\x00\x00\x00", b"ftyp"),
    (b"\x1a\x45\xdf\xa3", None),
]


def validate_file_type(file_path: str) -> str | None:
    try:
        with open(file_path, "rb") as f:
            header = f.read(32)

        for magic, mime in ALLOWED_MAGIC.items():
            if header.startswith(magic):
                return mime

        if b"ftyp" in header[:12]:
            return "video/mp4"

        if header.startswith(b"\x1a\x45\xdf\xa3"):
            return "video/webm"

        return None
    except Exception:
        return None


def validate_file_size(
    file_path: str, max_mb: int = 50
) -> bool:
    try:
        size = os.path.getsize(file_path)
        return size <= max_mb * 1024 * 1024
    except Exception:
        return False


OWN_BOT_LOOP_ERROR_FA = "⚠️ نمی‌توانی خود ربات Xp را به‌عنوان مبدأ یا مقصد انتخاب کنی."


def is_own_management_bot(
    entity_or_id,
    *,
    bot_id: int | None = None,
    bot_username: str | None = None,
) -> bool:
    """تشخیص همسان‌بودن مبدأ/مقصد با ربات مدیریتی (`@selfer_pro_bot`) برای جلوگیری از حلقه."""
    if entity_or_id is None:
        return False

    target_bot_id = bot_id
    if target_bot_id is None:
        try:
            from config import BOT_TOKEN

            tok_prefix = str(BOT_TOKEN or "").split(":", 1)[0].strip()
            if tok_prefix.isdigit():
                target_bot_id = int(tok_prefix)
        except Exception:
            target_bot_id = None

    expected_unames = {"selfer_pro_bot"}
    if bot_username:
        cleaned = str(bot_username).strip().lstrip("@").lower()
        if cleaned:
            expected_unames.add(cleaned)

    try:
        from core import runtime

        rt_bot = getattr(runtime, "bot", None)
        rt_uname = getattr(rt_bot, "username", None)
        if rt_uname:
            expected_unames.add(str(rt_uname).strip().lstrip("@").lower())
        rt_id = getattr(rt_bot, "id", None)
        if target_bot_id is None and rt_id is not None:
            target_bot_id = int(rt_id)
    except Exception:
        pass

    if isinstance(entity_or_id, int):
        return bool(target_bot_id is not None and int(entity_or_id) == int(target_bot_id))

    if isinstance(entity_or_id, str):
        raw = entity_or_id.strip()
        if not raw:
            return False
        if raw.lstrip("-").isdigit():
            return bool(target_bot_id is not None and int(raw) == int(target_bot_id))
        uname = raw.lstrip("@").lower()
        return bool(uname and uname in expected_unames)

    uname = getattr(entity_or_id, "username", None)
    if uname and str(uname).strip().lstrip("@").lower() in expected_unames:
        return True

    raw_uid = getattr(entity_or_id, "id", None)
    if raw_uid is None:
        raw_uid = getattr(entity_or_id, "user_id", None)
    if raw_uid is not None and target_bot_id is not None:
        try:
            if int(raw_uid) == int(target_bot_id):
                return True
        except Exception:
            pass
    return False