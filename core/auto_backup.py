"""
Phase 33B: بکاپ خودکار زمان‌بندی‌شده ویژه کاربران VIP (فقط پی‌وی و کانال‌ها).

ویژگی‌های طراحی برای سرور ۱ هسته / ۲ گیگابایت رم:
  • صف اجرایی تک‌نخی سراسری (`asyncio.Semaphore(1)`) + مجموعه‌ی `in_flight_schedule_ids`
  • خروجی افزایشی با `last_msg_id` (در اجرای اول تا ۲۰۰۰ پیام اخیر، در اجراهای بعدی `min_id=last_msg_id`)
  • پیش‌بررسی حجم رسانه پیش از دانلود (سقف ۱۵ مگابایت هر فایل و ۴۵ مگابایت کل ZIP)
  • پاک‌سازی صددرصدی فایل‌های موقت داخل `finally` و اسکایپ کامل HTML با `html.escape()`
  • توقف بی‌صدا در صورت انقضای VIP و توقف + اطلاع‌رسانی پس از ۳ خطای متوالی
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import html
import logging
import os
import re
import shutil
import tempfile
import time
import weakref
import zipfile

from telethon.errors import FloodWaitError
from telethon.tl import types as tl_types

from core import client_manager, runtime
from core.economy_config import TEHRAN_TZ
from core.error_messages import humanize_error
from database import db

logger = logging.getLogger("core.auto_backup")

POLL_INTERVAL_SECONDS: float = 60.0
FETCH_LIMIT: int = 2000
MAX_SINGLE_MEDIA_BYTES: int = 15 * 1024 * 1024
MAX_ZIP_TOTAL_BYTES: int = 45 * 1024 * 1024
MANUAL_RUN_COOLDOWN_SECONDS: int = 300
MAX_CONSECUTIVE_FAILURES: int = 3
BATCH_LIMIT: int = 20

in_flight_schedule_ids: set[int] = set()
_MANUAL_RUN_MONO: dict[int, float] = {}
_WORKER_SEMS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    weakref.WeakKeyDictionary()
)
_task: asyncio.Task | None = None


def _get_worker_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _WORKER_SEMS.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(1)
        _WORKER_SEMS[loop] = sem
    return sem


def _as_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_tehran_dt(dt: datetime | None) -> str:
    """فرمت خوانای زمان به وقت تهران."""
    if dt is None:
        return "—"
    local = _as_utc(dt).astimezone(TEHRAN_TZ)
    return local.strftime("%Y-%m-%d %H:%M")


def format_interval_label(hours: int) -> str:
    h = int(hours or 24)
    if h == 24:
        return "روزانه (۲۴ ساعت)"
    if h == 72:
        return "هر ۳ روز"
    if h == 168:
        return "هفتگی (۷ روز)"
    return f"هر {h} ساعت"


def format_filters_summary(filters: dict | None) -> str:
    f = db.normalize_auto_backup_filters(filters)
    parts: list[str] = []
    if f.get("text"):
        parts.append("متن")
    if f.get("photos"):
        parts.append("عکس")
    if f.get("videos"):
        parts.append("ویدیو")
    if f.get("gifs"):
        parts.append("گیف")
    if f.get("stickers"):
        parts.append("استیکر")
    if parts == ["متن"]:
        return "فقط متن"
    return "، ".join(parts) if parts else "فقط متن"


def manual_run_cooldown_remaining(
    schedule: dict,
    *,
    now_mono: float | None = None,
    now_utc: datetime | None = None,
) -> int:
    """بررسی باقی‌مانده کول‌داون ۵ دقیقه‌ای برای اجرای دستی (`▶️ اجرای الان`)."""
    sid = int(schedule["id"])
    mono_now = time.monotonic() if now_mono is None else float(now_mono)
    if len(_MANUAL_RUN_MONO) > 1000:
        stale = [k for k, ts in _MANUAL_RUN_MONO.items() if (mono_now - ts) > MANUAL_RUN_COOLDOWN_SECONDS]
        for k in stale:
            _MANUAL_RUN_MONO.pop(k, None)
    last_mono = _MANUAL_RUN_MONO.get(sid)
    rem_mono = 0
    if last_mono is not None:
        elapsed = mono_now - last_mono
        if elapsed < MANUAL_RUN_COOLDOWN_SECONDS:
            rem_mono = int(MANUAL_RUN_COOLDOWN_SECONDS - elapsed + 0.999)

    rem_db = 0
    last_run = schedule.get("last_run_at")
    if last_run is not None:
        now = _as_utc(now_utc)
        delta = (now - _as_utc(last_run)).total_seconds()
        if -5 <= delta < MANUAL_RUN_COOLDOWN_SECONDS:
            rem_db = int(max(1, MANUAL_RUN_COOLDOWN_SECONDS - delta + 0.999))

    return max(rem_mono, rem_db)


def sanitize_export_basename(title: str | None, source_chat_id: int, now_utc: datetime) -> str:
    """ساخت نام فایل کاملاً امن (ASCII + تاریخ UTC) بدون کاراکترهای خطرناک مسیر."""
    raw = re.sub(r"[^A-Za-z0-9_-]+", "_", str(title or "")).strip("_-")
    if not raw:
        raw = f"chat_{abs(int(source_chat_id))}"
    raw = raw[:32].strip("_-") or f"chat_{abs(int(source_chat_id))}"
    stamp = _as_utc(now_utc).strftime("%Y%m%d_%H%MUTC")
    return f"backup_{raw}_{stamp}"


def _is_sticker(msg) -> bool:
    if getattr(msg, "sticker", None) is not None:
        return True
    f_obj = getattr(msg, "file", None)
    mime = str(getattr(f_obj, "mime_type", None) or "").lower()
    if mime == "image/webp":
        return True
    doc = getattr(msg, "document", None)
    for attr in (getattr(doc, "attributes", None) or ()):
        if isinstance(attr, tl_types.DocumentAttributeSticker):
            return True
    return False


def _is_gif(msg) -> bool:
    if getattr(msg, "gif", None) is not None:
        return True
    doc = getattr(msg, "document", None)
    for attr in (getattr(doc, "attributes", None) or ()):
        if isinstance(attr, tl_types.DocumentAttributeAnimated):
            return True
    return False


def _is_video(msg) -> bool:
    if _is_sticker(msg) or _is_gif(msg):
        return False
    if getattr(msg, "video", None) is not None or getattr(msg, "video_note", None) is not None:
        return True
    f_obj = getattr(msg, "file", None)
    mime = str(getattr(f_obj, "mime_type", None) or "").lower()
    return mime.startswith("video/")


def _is_photo(msg) -> bool:
    if _is_sticker(msg) or _is_gif(msg):
        return False
    if getattr(msg, "photo", None) is not None:
        return True
    f_obj = getattr(msg, "file", None)
    mime = str(getattr(f_obj, "mime_type", None) or "").lower()
    return mime.startswith("image/")


def _media_kind_label(msg) -> str | None:
    if _is_sticker(msg):
        return "stickers"
    if _is_gif(msg):
        return "gifs"
    if _is_video(msg):
        return "videos"
    if _is_photo(msg):
        return "photos"
    return None


def _media_size_bytes(msg) -> int | None:
    f_obj = getattr(msg, "file", None)
    if f_obj is not None and getattr(f_obj, "size", None) is not None:
        return int(f_obj.size)
    doc = getattr(msg, "document", None)
    if doc is not None and getattr(doc, "size", None) is not None:
        return int(doc.size)
    return None


def _media_ext(msg, kind: str) -> str:
    f_obj = getattr(msg, "file", None)
    ext = str(getattr(f_obj, "ext", None) or "").strip()
    if ext and re.fullmatch(r"\.[A-Za-z0-9]{1,8}", ext):
        return ext.lower()
    return {
        "photos": ".jpg",
        "videos": ".mp4",
        "gifs": ".mp4",
        "stickers": ".webp",
    }.get(kind, ".bin")


def _extract_msg_text(msg) -> str:
    raw = getattr(msg, "raw_text", None)
    if raw is None:
        raw = getattr(msg, "message", None)
    return str(raw or "").strip()


def _extract_sender_name(msg, source_title: str) -> str:
    sender = getattr(msg, "sender", None)
    if sender is not None:
        title = getattr(sender, "title", None)
        if title:
            return str(title)
        fn = str(getattr(sender, "first_name", None) or "").strip()
        ln = str(getattr(sender, "last_name", None) or "").strip()
        full = " ".join(p for p in (fn, ln) if p).strip()
        if full:
            return full
        uname = getattr(sender, "username", None)
        if uname:
            return f"@{uname}"
    sid = getattr(msg, "sender_id", None)
    if sid is not None:
        return f"کاربر {sid}"
    return source_title or "فرستنده"


def _render_html_document(
    *,
    source_title: str,
    interval_label: str,
    filters_summary: str,
    exported_at_fa: str,
    entries: list[dict],
) -> str:
    """تولید فایل HTML خودکفا، راست‌به‌چپ و قابل جست‌وجو با اسکایپ کامل همه ورودی‌ها."""
    safe_title = html.escape(source_title or "بکاپ")
    safe_interval = html.escape(interval_label)
    safe_filters = html.escape(filters_summary)
    safe_exported = html.escape(exported_at_fa)

    cards: list[str] = []
    for item in entries:
        sender_esc = html.escape(item["sender"])
        time_esc = html.escape(item["time_fa"])
        mid = int(item["id"])
        text_esc = html.escape(item["text"]) if item.get("text") else ""
        media_rel = item.get("media_rel")
        media_kind = item.get("media_kind")
        note_esc = html.escape(item["note"]) if item.get("note") else ""

        media_html = ""
        if media_rel:
            rel_esc = html.escape(media_rel, quote=True)
            name_esc = html.escape(os.path.basename(media_rel))
            if media_kind in ("photos", "stickers"):
                media_html = (
                    f'<figure class="media">'
                    f'<a href="{rel_esc}" target="_blank" rel="noopener">'
                    f'<img src="{rel_esc}" alt="{name_esc}" loading="lazy">'
                    f"</a></figure>"
                )
            elif media_kind in ("videos", "gifs"):
                media_html = (
                    f'<figure class="media">'
                    f'<video src="{rel_esc}" controls preload="metadata"></video>'
                    f'<figcaption><a href="{rel_esc}" target="_blank" rel="noopener">📎 {name_esc}</a></figcaption>'
                    f"</figure>"
                )
            else:
                media_html = (
                    f'<figure class="media">'
                    f'<a href="{rel_esc}" target="_blank" rel="noopener">📎 {name_esc}</a>'
                    f"</figure>"
                )
        note_html = f'<span class="note">{note_esc}</span>' if note_esc else ""
        body_html = f'<span class="text">{text_esc}</span>' if text_esc else ""

        cards.append(
            f'<article class="msg">'
            f'<header class="meta">'
            f'<span class="sender">{sender_esc}</span>'
            f'<span class="stamp">#{mid} · {time_esc}</span>'
            f"</header>"
            f"{media_html}{body_html}{note_html}"
            f"</article>"
        )

    cards_joined = "\n".join(cards)
    return f"""<!DOCTYPE html>
<html lang="fa" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>بکاپ خودکار — {safe_title}</title>
<style>
:root {{
  color-scheme: light dark;
  --bg: #0f172a;
  --card: #1e293b;
  --fg: #f8fafc;
  --muted: #94a3b8;
  --accent: #38bdf8;
  --border: #334155;
}}
@media (prefers-color-scheme: light) {{
  :root {{
    --bg: #f1f5f9;
    --card: #ffffff;
    --fg: #0f172a;
    --muted: #475569;
    --accent: #0284c7;
    --border: #cbd5e1;
  }}
}}
* {{ box-sizing: border-box; }}
body {{
  margin: 0;
  padding: 16px;
  font-family: Vazirmatn, Tahoma, system-ui, -apple-system, sans-serif;
  background: var(--bg);
  color: var(--fg);
  line-height: 1.65;
}}
.wrap {{ display: block; max-width: 820px; margin: 0 auto; }}
.top {{
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 14px;
  padding: 16px;
  margin-bottom: 16px;
}}
.title {{ display: block; margin: 0 0 8px; font-size: 1.15rem; font-weight: 700; }}
.sub {{ display: block; color: var(--muted); font-size: .88rem; margin-bottom: 12px; }}
#q {{
  width: 100%;
  padding: 10px 12px;
  border-radius: 10px;
  border: 1px solid var(--border);
  background: var(--bg);
  color: var(--fg);
  font-size: .95rem;
}}
.msg {{
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 12px 14px;
  margin-bottom: 10px;
}}
.meta {{
  display: flex;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 6px;
  font-size: .85rem;
}}
.sender {{ font-weight: 700; color: var(--accent); }}
.stamp {{ color: var(--muted); direction: ltr; unicode-bidi: isolate; }}
.text {{ display: block; white-space: pre-wrap; word-break: break-word; }}
.media {{ margin: 6px 0 0; }}
.media img, .media video {{
  max-width: 100%;
  max-height: 360px;
  border-radius: 8px;
}}
.note {{
  display: block;
  margin-top: 6px;
  font-size: .82rem;
  color: var(--muted);
}}
</style>
</head>
<body>
<section class="wrap">
  <section class="top">
    <span class="title">💾 بکاپ خودکار — {safe_title}</span>
    <span class="sub">
      تعداد پیام: <strong>{len(entries)}</strong> ·
      بازه: {safe_interval} ·
      فیلتر: {safe_filters} ·
      زمان: {safe_exported}
    </span>
    <input id="q" type="search" placeholder="جست‌وجو در پیام‌ها و نام فرستنده..." oninput="filterMsgs(this.value)">
  </section>
  <main id="list">
{cards_joined}
  </main>
</section>
<script>
function filterMsgs(v) {{
  var q = (v || '').trim().toLowerCase();
  var items = document.querySelectorAll('#list .msg');
  for (var i = 0; i < items.length; i++) {{
    var txt = (items[i].textContent || '').toLowerCase();
    items[i].style.display = (!q || txt.indexOf(q) !== -1) ? '' : 'none';
  }}
}}
</script>
</body>
</html>
"""


async def _collect_messages(client, entity, last_msg_id: int) -> list:
    """دریافت پیام‌ها به‌صورت افزایشی و مرتب‌شده صعودی بر اساس `id`."""
    raw: list = []
    if int(last_msg_id or 0) <= 0:
        it = client.iter_messages(entity, limit=FETCH_LIMIT)
        async for m in it:
            if getattr(m, "id", None) is not None:
                raw.append(m)
        raw.sort(key=lambda m: int(getattr(m, "id", 0) or 0))
        return raw

    it = client.iter_messages(entity, min_id=int(last_msg_id), reverse=True, limit=FETCH_LIMIT)
    async for m in it:
        mid = getattr(m, "id", None)
        if mid is not None and int(mid) > int(last_msg_id):
            raw.append(m)
    raw.sort(key=lambda m: int(getattr(m, "id", 0) or 0))
    return raw


async def _resolve_delivery_target(client, owner_id: int, sched: dict):
    """تعیین مقصد ارسال فایل (مقصد سفارشی یا مسیر ذخیره پیش‌فرض / Saved Messages)."""
    dest_id = sched.get("dest_chat_id")
    src_id = int(sched["source_chat_id"])
    if dest_id is not None:
        did = int(dest_id)
        if did == src_id:
            raise ValueError("same_source_and_dest")
        return await client.get_entity(did)

    for feat in ("auto_backup", "save_from_link"):
        tgt = await db.get_storage_target(int(owner_id), feat)
        if tgt and tgt.get("target_type") == "custom" and tgt.get("target_id") is not None:
            tid = int(tgt["target_id"])
            if tid != src_id:
                try:
                    return await client.get_entity(tid)
                except Exception:
                    return tid
    return "me"


async def _notify_pv_failure(bot, telegram_id: int, source_title: str) -> None:
    target_bot = bot if bot is not None else getattr(runtime, "bot", None)
    if target_bot is None or not telegram_id:
        return
    safe_title = html.escape(str(source_title or "چت انتخابی"))
    try:
        await target_bot.send_message(
            chat_id=int(telegram_id),
            text=(
                "⏸ <b>بکاپ خودکار موقتاً متوقف شد</b>\n\n"
                f"📌 مبدأ: <b>\u2068{safe_title}\u2069</b>\n"
                "به دلیل ۳ خطای متوالی در دریافت یا ارسال، این زمان‌بندی به‌صورت خودکار متوقف شد.\n"
                "برای بررسی یا فعال‌سازی دوباره به «⭐ قابلیت‌های ویژه ← 💾 بکاپ خودکار» برو."
            ),
            parse_mode="HTML",
        )
    except Exception as exc:
        logger.debug(f"Auto-backup failure PV notify skipped tg={telegram_id}: {type(exc).__name__}")


async def _record_failure(
    sched: dict,
    owner: dict | None,
    err_reason: str,
    *,
    next_run_at: datetime | None = None,
    bot=None,
    now_utc: datetime | None = None,
) -> dict:
    res = await db.mark_auto_backup_run_failure(
        int(sched["id"]),
        error_text=err_reason,
        next_run_at=next_run_at,
        pause_on_threshold=MAX_CONSECUTIVE_FAILURES,
        now_utc=now_utc,
    )
    if res.get("paused") and owner and owner.get("telegram_id"):
        await _notify_pv_failure(
            bot,
            int(owner["telegram_id"]),
            str(sched.get("source_title") or sched.get("source_chat_id") or ""),
        )
    return {
        "status": "failed",
        "error": err_reason,
        "fail_count": res.get("fail_count", 0),
        "paused": bool(res.get("paused")),
    }


async def run_schedule(
    schedule_id: int,
    *,
    manual: bool = False,
    active_clients: dict | None = None,
    bot=None,
    now_utc: datetime | None = None,
) -> dict:
    """اجرای امن و غیرهم‌زمان یک زمان‌بندی بکاپ خودکار."""
    sid = int(schedule_id)
    if sid in in_flight_schedule_ids:
        return {"status": "in_flight"}

    in_flight_schedule_ids.add(sid)
    try:
        sem = _get_worker_semaphore()
        async with sem:
            now = _as_utc(now_utc)
            sched = await db.get_auto_backup_schedule(sid)
            if sched is None:
                return {"status": "missing"}
            if not manual and not bool(sched.get("is_active", True)):
                return {"status": "inactive"}

            owner_id = int(sched["owner_id"])
            owner = await db.get_user_by_db_id(owner_id)
            if not db.is_active_vip(owner, now_utc=now):
                await db.pause_auto_backup_schedule_vip_expired(sid)
                return {"status": "vip_expired"}

            if manual:
                _MANUAL_RUN_MONO[sid] = time.monotonic()

            if isinstance(active_clients, dict):
                client = active_clients.get(owner_id)
            else:
                client = client_manager.active_clients.get(owner_id) or await client_manager.get_client(owner_id)

            is_conn = True
            if client is None:
                is_conn = False
            elif callable(getattr(client, "is_connected", None)):
                try:
                    is_conn = bool(client.is_connected())
                except Exception:
                    is_conn = False

            if not is_conn:
                return await _record_failure(
                    sched, owner, "client_offline", bot=bot, now_utc=now
                )

            try:
                source_entity = await client.get_entity(int(sched["source_chat_id"]))
            except FloodWaitError as fw:
                wait_sec = max(1, int(getattr(fw, "seconds", 60) or 60))
                return await _record_failure(
                    sched,
                    owner,
                    f"flood_wait:{wait_sec}",
                    next_run_at=now + timedelta(seconds=wait_sec + 15),
                    bot=bot,
                    now_utc=now,
                )
            except Exception as exc:
                logger.warning(f"AutoBackup get_entity failed sid={sid}: {type(exc).__name__}")
                return await _record_failure(
                    sched,
                    owner,
                    humanize_error(exc, action="خواندن چت مبدأ"),
                    bot=bot,
                    now_utc=now,
                )

            prev_last_id = int(sched.get("last_msg_id") or 0)
            try:
                fetched = await _collect_messages(client, source_entity, prev_last_id)
            except FloodWaitError as fw:
                wait_sec = max(1, int(getattr(fw, "seconds", 60) or 60))
                return await _record_failure(
                    sched,
                    owner,
                    f"flood_wait:{wait_sec}",
                    next_run_at=now + timedelta(seconds=wait_sec + 15),
                    bot=bot,
                    now_utc=now,
                )
            except Exception as exc:
                logger.warning(f"AutoBackup iter_messages failed sid={sid}: {type(exc).__name__}: {exc}")
                return await _record_failure(
                    sched,
                    owner,
                    humanize_error(exc, action="خواندن پیام‌ها"),
                    bot=bot,
                    now_utc=now,
                )

            filters = db.normalize_auto_backup_filters(sched.get("filters_json"))
            interval_hours = int(sched.get("interval_hours") or 24)
            next_run = now + timedelta(hours=interval_hours)
            max_seen_id = max((int(getattr(m, "id", 0) or 0) for m in fetched), default=prev_last_id)

            matched_items: list[tuple[object, str, str | None]] = []
            for m in fetched:
                txt = _extract_msg_text(m)
                mkind = _media_kind_label(m)
                has_matched_media = bool(mkind and filters.get(mkind, False))
                has_matched_text = bool(filters.get("text", True) and txt)
                if has_matched_media or has_matched_text:
                    matched_items.append((m, txt if filters.get("text", True) else "", mkind if has_matched_media else None))

            if not matched_items:
                await db.mark_auto_backup_no_new_messages(
                    sid,
                    next_run_at=next_run,
                    last_msg_id=max_seen_id,
                    run_at=now,
                )
                return {
                    "status": "no_new_messages",
                    "exported_count": 0,
                    "last_msg_id": max(prev_last_id, max_seen_id),
                }

            src_title = str(
                sched.get("source_title")
                or getattr(source_entity, "title", None)
                or getattr(source_entity, "first_name", None)
                or sched["source_chat_id"]
            )
            base_name = sanitize_export_basename(src_title, int(sched["source_chat_id"]), now)
            any_media_filter = any(filters.get(k, False) for k in ("photos", "videos", "gifs", "stickers"))

            tmpdir = tempfile.mkdtemp(prefix="xp_ab_")
            try:
                media_dir = os.path.join(tmpdir, "media")
                downloaded_paths: list[tuple[str, str]] = []
                total_media_bytes = 0
                zip_cap_reached = False
                entries: list[dict] = []

                for m, txt, mkind in matched_items:
                    mid = int(getattr(m, "id", 0) or 0)
                    msg_dt = getattr(m, "date", None)
                    time_fa = format_tehran_dt(msg_dt) if msg_dt else "—"
                    sender_name = _extract_sender_name(m, src_title)

                    media_rel: str | None = None
                    note = ""

                    if mkind and any_media_filter:
                        declared_size = _media_size_bytes(m)
                        if declared_size is not None and declared_size > MAX_SINGLE_MEDIA_BYTES:
                            note = "📎 رسانه بزرگ‌تر از ۱۵ مگابایت رد شد."
                        elif zip_cap_reached or (
                            declared_size is not None
                            and (total_media_bytes + declared_size) > MAX_ZIP_TOTAL_BYTES
                        ):
                            zip_cap_reached = True
                            note = "📦 سقف ۴۵ مگابایت ZIP پر شد؛ این رسانه رد شد."
                        else:
                            os.makedirs(media_dir, exist_ok=True)
                            ext = _media_ext(m, mkind)
                            target_file = os.path.join(media_dir, f"msg_{mid}{ext}")
                            try:
                                dl_res = await client.download_media(m, file=target_file)
                            except Exception as exc:
                                logger.debug(f"AutoBackup media download skipped mid={mid}: {type(exc).__name__}")
                                dl_res = None
                                note = "⚠️ دانلود این رسانه ناموفق بود."

                            actual_path = None
                            if isinstance(dl_res, str) and os.path.isfile(dl_res):
                                actual_path = dl_res
                            elif os.path.isfile(target_file):
                                actual_path = target_file

                            if actual_path is not None:
                                sz = os.path.getsize(actual_path)
                                if sz > MAX_SINGLE_MEDIA_BYTES:
                                    try:
                                        os.remove(actual_path)
                                    except OSError:
                                        pass
                                    note = "📎 رسانه بزرگ‌تر از ۱۵ مگابایت رد شد."
                                elif (total_media_bytes + sz) > MAX_ZIP_TOTAL_BYTES:
                                    try:
                                        os.remove(actual_path)
                                    except OSError:
                                        pass
                                    zip_cap_reached = True
                                    note = "📦 سقف ۴۵ مگابایت ZIP پر شد؛ این رسانه رد شد."
                                else:
                                    total_media_bytes += sz
                                    rel = f"media/{os.path.basename(actual_path)}"
                                    media_rel = rel
                                    downloaded_paths.append((actual_path, rel))

                    entries.append({
                        "id": mid,
                        "sender": sender_name,
                        "time_fa": time_fa,
                        "text": txt,
                        "media_rel": media_rel,
                        "media_kind": mkind,
                        "note": note,
                    })

                html_content = _render_html_document(
                    source_title=src_title,
                    interval_label=format_interval_label(interval_hours),
                    filters_summary=format_filters_summary(filters),
                    exported_at_fa=format_tehran_dt(now),
                    entries=entries,
                )

                if downloaded_paths:
                    chat_html_path = os.path.join(tmpdir, "chat.html")
                    with open(chat_html_path, "w", encoding="utf-8") as fh:
                        fh.write(html_content)
                    export_path = os.path.join(tmpdir, f"{base_name}.zip")
                    with zipfile.ZipFile(export_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                        zf.write(chat_html_path, arcname="chat.html")
                        for disk_p, arc_p in downloaded_paths:
                            if os.path.isfile(disk_p):
                                zf.write(disk_p, arcname=arc_p)
                    fmt_used = "zip"
                else:
                    export_path = os.path.join(tmpdir, f"{base_name}.html")
                    with open(export_path, "w", encoding="utf-8") as fh:
                        fh.write(html_content)
                    fmt_used = "html"

                first_dt = getattr(matched_items[0][0], "date", None)
                last_dt = getattr(matched_items[-1][0], "date", None)
                range_str = f"{format_tehran_dt(first_dt)} تا {format_tehran_dt(last_dt)}"
                caption = (
                    f"💾 بکاپ خودکار — {src_title}\n"
                    f"✉️ تعداد پیام: {len(entries)}\n"
                    f"📅 بازه زمانی: {range_str}"
                )

                try:
                    dest_target = await _resolve_delivery_target(client, owner_id, sched)
                    await client.send_file(
                        dest_target,
                        export_path,
                        caption=caption,
                        force_document=True,
                    )
                except FloodWaitError as fw:
                    wait_sec = max(1, int(getattr(fw, "seconds", 60) or 60))
                    return await _record_failure(
                        sched,
                        owner,
                        f"flood_wait:{wait_sec}",
                        next_run_at=now + timedelta(seconds=wait_sec + 15),
                        bot=bot,
                        now_utc=now,
                    )
                except Exception as exc:
                    logger.warning(f"AutoBackup send_file failed sid={sid}: {type(exc).__name__}: {exc}")
                    return await _record_failure(
                        sched,
                        owner,
                        humanize_error(exc, action="ارسال فایل بکاپ"),
                        bot=bot,
                        now_utc=now,
                    )

                exported_last_id = max(
                    prev_last_id,
                    max_seen_id,
                    max(int(e["id"]) for e in entries),
                )
                await db.mark_auto_backup_run_success(
                    sid,
                    last_msg_id=exported_last_id,
                    next_run_at=next_run,
                    run_at=now,
                )
                return {
                    "status": "exported",
                    "format": fmt_used,
                    "exported_count": len(entries),
                    "media_count": len(downloaded_paths),
                    "last_msg_id": exported_last_id,
                }
            finally:
                shutil.rmtree(tmpdir, ignore_errors=True)
    finally:
        in_flight_schedule_ids.discard(sid)


async def tick_once(
    *,
    now_utc: datetime | None = None,
    active_clients: dict | None = None,
    bot=None,
) -> int:
    """اجرای یک تیک زمان‌بند بکاپ خودکار برای زمان‌بندی‌های سررسیدشده."""
    due = await db.list_due_auto_backup_schedules(now_utc=now_utc, limit=BATCH_LIMIT)
    processed = 0
    for sched in due:
        await run_schedule(
            int(sched["id"]),
            manual=False,
            active_clients=active_clients,
            bot=bot,
            now_utc=now_utc,
        )
        processed += 1
    return processed


async def _loop() -> None:
    while True:
        await asyncio.sleep(POLL_INTERVAL_SECONDS)
        try:
            await tick_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(f"AutoBackup scheduler loop error: {type(exc).__name__}: {exc}")


def start() -> None:
    """شروع تسک پس‌زمینه‌ی بکاپ خودکار هنگام استارت ربات."""
    global _task
    if _task is not None and not _task.done():
        return
    _task = asyncio.create_task(_loop(), name="auto_backup_scheduler")
    logger.info("Auto-backup VIP scheduler started (60s interval)")


async def stop() -> None:
    """توقف تمیز تسک پس‌زمینه‌ی بکاپ خودکار هنگام خاموش‌شدن ربات."""
    global _task
    task = _task
    _task = None
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception:
        pass
    logger.info("Auto-backup VIP scheduler stopped")
