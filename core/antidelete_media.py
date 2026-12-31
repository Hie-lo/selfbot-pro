"""
مدیریت سبک کش مدیای ضدحذف روی دیسک (سقف ۱۰۰ مگابایت LRU) و قالب‌بندی امن فرستنده (Phase 33A).
"""

from __future__ import annotations

import html
import logging
import os
from telethon.tl import types

from config import DOWNLOADS_DIR
from core.media import is_animation, is_sticker

logger = logging.getLogger("antidelete.media")

MEDIA_CACHE_MAX_BYTES: int = 100 * 1024 * 1024   # ۱۰۰ مگابایت سقف کل کش دیسک
MAX_VIDEO_DOC_BYTES: int = 8 * 1024 * 1024       # ۸ مگابایت سقف ویدیو و فایل
MAX_PHOTO_AUDIO_BYTES: int = 15 * 1024 * 1024    # ۱۵ مگابایت سقف عکس، ویس و صوت
DEFAULT_MEDIA_CACHE_DIR: str = os.path.join(DOWNLOADS_DIR, "antidelete_cache")


def _extract_media_size(msg, raw_media) -> int | None:
    file_obj = getattr(msg, "file", None)
    size = getattr(file_obj, "size", None) if file_obj is not None else None
    if size is not None:
        try:
            return int(size)
        except (TypeError, ValueError):
            pass
    doc = getattr(raw_media, "document", None) or (
        raw_media if isinstance(raw_media, types.Document) else None
    )
    if doc is not None and getattr(doc, "size", None) is not None:
        try:
            return int(doc.size)
        except (TypeError, ValueError):
            pass
    return None


def classify_and_check_media(msg, raw_media) -> tuple[str, str, int | None, bool]:
    """
    تشخیص نوع و مجوز دانلود مدیا پیش از فراخوانی `download_media()`:
      خروجی: `(category, marker_text, size_bytes, should_download)`
      • استیکر و گیف هیچ‌گاه روی دیسک دانلود نمی‌شوند (`should_download=False`).
      • ویدیو/سند > 8MB و عکس/ویس/صوت > 15MB پیش از دانلود رد می‌شوند.
    """
    if msg is None or raw_media is None:
        return "none", "", None, False

    size_bytes = _extract_media_size(msg, raw_media)

    if getattr(msg, "sticker", None) or is_sticker(raw_media):
        return "sticker", "[استیکر]", size_bytes, False

    if getattr(msg, "gif", None) or is_animation(raw_media):
        return "gif", "[گیف]", size_bytes, False

    doc = getattr(raw_media, "document", None) or (
        raw_media if isinstance(raw_media, types.Document) else None
    )
    attrs = list(getattr(doc, "attributes", None) or []) if doc is not None else []
    is_audio = any(isinstance(a, types.DocumentAttributeAudio) for a in attrs)
    is_photo = (
        isinstance(raw_media, types.MessageMediaPhoto)
        or getattr(msg, "photo", None) is not None
    )
    is_voice_or_audio = (
        is_audio
        or getattr(msg, "voice", None) is not None
        or getattr(msg, "audio", None) is not None
    )

    if is_photo or is_voice_or_audio:
        if size_bytes is not None and size_bytes > MAX_PHOTO_AUDIO_BYTES:
            return "photo_audio", "[مدیا حجیم — دانلود نشد]", size_bytes, False
        return "photo_audio", "", size_bytes, True

    if size_bytes is not None and size_bytes > MAX_VIDEO_DOC_BYTES:
        return "video_doc", "[فایل حجیم — دانلود نشد]", size_bytes, False
    return "video_doc", "", size_bytes, True


def enforce_media_cache_limit(
    cache_dir: str,
    max_bytes: int = MEDIA_CACHE_MAX_BYTES,
    *,
    in_flight: set[str] | frozenset[str] = frozenset(),
) -> int:
    """
    پاک‌سازی LRU بر اساس `mtime` (قدیمی‌ترین فایل‌ها اول حذف می‌شوند) تا حجم کل <= `max_bytes` بماند.
    فایل‌های در حال ارسال (`in_flight`) و فایل‌های مفقودشده ایمن رد می‌شوند.
    """
    if not cache_dir or not os.path.isdir(cache_dir):
        return 0

    protected = {os.path.abspath(p) for p in in_flight if p}
    entries: list[tuple[float, int, str]] = []
    total_size = 0

    try:
        with os.scandir(cache_dir) as it:
            for de in it:
                try:
                    if not de.is_file(follow_symlinks=False):
                        continue
                    st = de.stat(follow_symlinks=False)
                    abs_p = os.path.abspath(de.path)
                    entries.append((float(st.st_mtime), int(st.st_size), abs_p))
                    total_size += int(st.st_size)
                except (FileNotFoundError, OSError):
                    continue
    except (FileNotFoundError, OSError):
        return 0

    if total_size <= max_bytes:
        return 0

    entries.sort(key=lambda item: (item[0], item[2]))
    removed = 0
    for _mtime, fsize, fpath in entries:
        if total_size <= max_bytes:
            break
        if fpath in protected:
            continue
        try:
            os.unlink(fpath)
            total_size -= fsize
            removed += 1
        except (FileNotFoundError, OSError):
            continue
    return removed


def format_sender_html(sender_name: str, sender_id: int | str | None) -> str:
    """قالب‌بندی HTML امن و ایزوله‌شده BiDi برای نام و شناسه فرستنده."""
    clean_name = str(sender_name or "").strip() or (
        str(sender_id) if sender_id is not None else "نامشخص"
    )
    safe_name = html.escape(clean_name)
    if sender_id is not None and str(sender_id).strip():
        return f"\u2068{safe_name}\u2069 (<code>{html.escape(str(sender_id))}</code>)"
    return f"\u2068{safe_name}\u2069"


def clip_single_line(text: str | None, max_len: int = 30) -> str:
    """کوتاه‌سازی ایمن پیش‌نمایش تک‌خطی (برای ریپلای و اعلان پی‌وی)."""
    raw = " ".join(str(text or "").split())
    if not raw:
        return ""
    if len(raw) <= max_len:
        return raw
    return raw[: max(1, max_len - 1)].rstrip() + "…"
