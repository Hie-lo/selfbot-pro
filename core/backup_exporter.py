"""
موتور خروجی چت سبک Telegram Desktop HTML با استریم تکه‌ای (Chunked ZIP) و پاک‌سازی فوری دیسک.

طراحی ویژه برای سرور با منابع محدود (1 CPU / 2 GB RAM / 20 GB SSD):
  • قفل سراسری تک‌اجرایی (`EXPORT_SEMAPHORE = asyncio.Semaphore(1)`)
  • رندر کامل HTML با تم تیره و escape کردن تمام متون کاربر (ضد XSS)
  • استیکر سبک خودکار (WebP یا thumbnail برای TGS/WebM) + تاگل اختیاری عکس / گیف / ویدیو
  • برش خودکار فایل‌های ZIP روی سقف 35MB یا سقف تعداد پیام و ارسال + حذف فوری از دیسک
"""

from __future__ import annotations

import asyncio
import html
import logging
import os
import shutil
import tempfile
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Awaitable, Callable

from telethon.errors import FloodWaitError
from telethon.tl import types

from config import DOWNLOADS_DIR

logger = logging.getLogger("backup_exporter")

DEFAULT_CHUNK_BYTES = 35 * 1024 * 1024        # ۳۵ مگابایت پیش از فشرده‌سازی (ضامن <50MB Bot API)
CHUNK_MSG_LIMIT_WITH_MEDIA = 400
CHUNK_MSG_LIMIT_TEXT_ONLY = 2500
MAX_ALL_MESSAGES = 20_000

MAX_STICKER_WEBP_BYTES = 1 * 1024 * 1024      # ۱ مگابایت
MAX_PHOTO_BYTES = 10 * 1024 * 1024            # ۱۰ مگابایت
MAX_GIF_BYTES = 15 * 1024 * 1024              # ۱۵ مگابایت
MAX_SINGLE_VIDEO_BYTES = 35 * 1024 * 1024     # ۳۵ مگابایت

MSG_PACING_EVERY = 25
MSG_PACING_SLEEP = 0.08
MEDIA_DOWNLOAD_SLEEP = 0.35
MAX_FLOODWAIT_ABORT_SECONDS = 120

EXPORT_SEMAPHORE = asyncio.Semaphore(1)


@dataclass
class BackupOptions:
    msg_limit: int | None = 1000
    include_photos: bool = False
    include_gifs: bool = False
    include_videos: bool = False


@dataclass
class ExportStats:
    chats_done: int = 0
    messages_exported: int = 0
    parts_sent: int = 0
    media_downloaded: int = 0
    skipped_oversized: int = 0
    aborted_reason: str | None = None


@dataclass
class RenderedMessage:
    msg_id: int
    date_str: str
    time_str: str
    sender_name: str
    outgoing: bool
    text_html: str = ""
    reply_sender: str = ""
    reply_snippet: str = ""
    forward_from: str = ""
    edited: bool = False
    media_kind: str = ""       # "photo" | "gif" | "sticker" | "video" | "note"
    media_rel_path: str = ""   # e.g. "media/photo_123.jpg"
    media_note: str = ""
    approx_bytes: int = 0


_CSS = """
:root {
  --bg: #0e1621;
  --surface: #17212b;
  --in-bg: #182533;
  --out-bg: #2b5278;
  --text: #f5f5f5;
  --muted: #8a9aa9;
  --accent: #6ab2f2;
  --border: #23303d;
}
* { box-sizing: border-box; }
body {
  margin: 0;
  background: var(--bg);
  color: var(--text);
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Tahoma, Arial, sans-serif;
  line-height: 1.5;
}
.header {
  position: sticky;
  top: 0;
  z-index: 10;
  background: var(--surface);
  border-bottom: 1px solid var(--border);
  padding: 12px 18px;
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
}
.header-title { font-size: 16px; font-weight: 700; }
.header-meta { font-size: 12px; color: var(--muted); }
.history {
  max-width: 820px;
  margin: 0 auto;
  padding: 16px 12px 48px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.date-sep {
  align-self: center;
  background: rgba(23, 33, 43, 0.92);
  color: var(--muted);
  border: 1px solid var(--border);
  border-radius: 14px;
  padding: 3px 12px;
  font-size: 12px;
  margin: 10px 0 4px;
}
.msg {
  max-width: 78%;
  padding: 8px 12px;
  border-radius: 12px;
  word-wrap: break-word;
  overflow-wrap: anywhere;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.25);
}
.msg.in { align-self: flex-start; background: var(--in-bg); border-bottom-left-radius: 4px; }
.msg.out { align-self: flex-end; background: var(--out-bg); border-bottom-right-radius: 4px; }
.sender { font-size: 12px; font-weight: 600; color: var(--accent); margin-bottom: 3px; }
.fwd { font-size: 11px; color: var(--muted); margin-bottom: 4px; font-style: italic; }
.reply {
  border-inline-start: 3px solid var(--accent);
  padding: 2px 8px;
  margin-bottom: 6px;
  background: rgba(0, 0, 0, 0.16);
  border-radius: 4px;
  font-size: 12px;
}
.reply-name { font-weight: 600; color: var(--accent); }
.reply-text { color: #d5dde5; }
.body { white-space: pre-wrap; font-size: 14px; }
.media { margin-top: 6px; }
.media img {
  max-width: 100%;
  max-height: 420px;
  border-radius: 8px;
  display: block;
}
.media.sticker img { max-width: 180px; max-height: 180px; background: transparent; }
.media video {
  max-width: 100%;
  max-height: 420px;
  border-radius: 8px;
  display: block;
}
.media-note {
  margin-top: 4px;
  padding: 5px 8px;
  border-radius: 6px;
  background: rgba(0, 0, 0, 0.22);
  color: var(--muted);
  font-size: 12px;
}
.meta {
  display: flex;
  justify-content: flex-end;
  gap: 6px;
  margin-top: 4px;
  font-size: 11px;
  color: #b7c4d0;
}
"""


def _format_utc(dt_obj) -> datetime:
    if isinstance(dt_obj, datetime):
        return dt_obj.astimezone(timezone.utc) if dt_obj.tzinfo else dt_obj.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc)


def render_messages_html(
    chat_title: str,
    part_num: int,
    messages: list[RenderedMessage],
    *,
    exported_at: datetime | None = None,
) -> str:
    """تولید صفحه‌ی HTML مستقل و ضد-XSS با ظاهر الهام‌گرفته از Telegram Desktop."""
    exp_dt = _format_utc(exported_at)
    first_date = messages[0].date_str if messages else "-"
    last_date = messages[-1].date_str if messages else "-"
    safe_title = html.escape(chat_title or "Private Chat", quote=True)

    chunks = [
        "<!DOCTYPE html>",
        '<html lang="fa" dir="auto">',
        "<head>",
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f"<title>{safe_title} — Part {int(part_num)}</title>",
        f"<style>{_CSS}</style>",
        "</head>",
        "<body>",
        '<header class="header">',
        f'  <div class="header-title">💬 {safe_title}</div>',
        (
            f'  <div class="header-meta">بخش {int(part_num)} • {len(messages)} پیام • '
            f'بازه: {html.escape(first_date)} تا {html.escape(last_date)} • '
            f'خروجی: {exp_dt.strftime("%Y-%m-%d %H:%M UTC")}</div>'
        ),
        "</header>",
        '<main class="history">',
    ]

    last_day = None
    for m in messages:
        if m.date_str != last_day:
            last_day = m.date_str
            chunks.append(f'  <div class="date-sep">{html.escape(m.date_str)}</div>')

        side_cls = "out" if m.outgoing else "in"
        chunks.append(f'  <article class="msg {side_cls}" id="msg-{int(m.msg_id)}">')
        chunks.append(f'    <div class="sender">{html.escape(m.sender_name or "کاربر")}</div>')

        if m.forward_from:
            chunks.append(
                f'    <div class="fwd">↪ فوروارد شده از {html.escape(m.forward_from)}</div>'
            )

        if m.reply_sender or m.reply_snippet:
            r_name = html.escape(m.reply_sender or "پیام")
            r_snip = html.escape(m.reply_snippet or "")
            chunks.append(
                '    <div class="reply">'
                f'<div class="reply-name">{r_name}</div>'
                f'<div class="reply-text">{r_snip}</div>'
                "</div>"
            )

        if m.media_rel_path:
            safe_src = html.escape(m.media_rel_path, quote=True)
            if m.media_kind == "video":
                chunks.append(
                    f'    <div class="media"><video controls preload="metadata" src="{safe_src}"></video></div>'
                )
            elif m.media_kind == "sticker":
                chunks.append(
                    f'    <div class="media sticker"><img src="{safe_src}" alt="sticker" loading="lazy"></div>'
                )
            elif m.media_kind == "gif" and m.media_rel_path.lower().endswith((".mp4", ".webm")):
                chunks.append(
                    f'    <div class="media"><video autoplay loop muted playsinline controls src="{safe_src}"></video></div>'
                )
            else:
                chunks.append(
                    f'    <div class="media"><img src="{safe_src}" alt="{html.escape(m.media_kind or "media", quote=True)}" loading="lazy"></div>'
                )

        if m.media_note:
            chunks.append(f'    <div class="media-note">{html.escape(m.media_note)}</div>')

        if m.text_html:
            chunks.append(f'    <div class="body">{m.text_html}</div>')

        edited_tag = "<span>ویرایش‌شده</span>" if m.edited else ""
        chunks.append(
            f'    <div class="meta">{edited_tag}<span>{html.escape(m.time_str)}</span></div>'
        )
        chunks.append("  </article>")

    chunks.extend(["</main>", "</body>", "</html>"])
    return "\n".join(chunks)


def _doc_from_msg(msg) -> types.Document | None:
    media = getattr(msg, "media", None)
    if isinstance(media, types.MessageMediaDocument):
        doc = getattr(media, "document", None)
        return doc if isinstance(doc, types.Document) else None
    doc = getattr(msg, "document", None)
    return doc if isinstance(doc, types.Document) else None


def _photo_size_bytes(msg) -> int:
    media = getattr(msg, "media", None)
    photo = getattr(media, "photo", None) if isinstance(media, types.MessageMediaPhoto) else getattr(msg, "photo", None)
    if photo is None:
        return 0
    sizes = getattr(photo, "sizes", None) or []
    best = 0
    for s in sizes:
        sz = getattr(s, "size", 0) or 0
        if not sz and getattr(s, "sizes", None):
            sz = max(s.sizes)
        if isinstance(sz, int) and sz > best:
            best = sz
    return best


def _classify_media(msg) -> tuple[str | None, int, str]:
    """
    تشخیص نوع مدیا پیام:
      خروجی: (kind, size_bytes, mime_type)
      kind یکی از: "sticker" | "gif" | "video" | "photo" | "other" | None
    """
    media = getattr(msg, "media", None)
    if media is None or isinstance(media, (types.MessageMediaEmpty, types.MessageMediaWebPage)):
        return None, 0, ""

    if isinstance(media, types.MessageMediaPhoto) or (getattr(msg, "photo", None) is not None and _doc_from_msg(msg) is None):
        return "photo", _photo_size_bytes(msg), "image/jpeg"

    doc = _doc_from_msg(msg)
    if doc is not None:
        attrs = list(getattr(doc, "attributes", None) or [])
        size = int(getattr(doc, "size", 0) or 0)
        mime = str(getattr(doc, "mime_type", "") or "").lower()
        is_stk = any(isinstance(a, types.DocumentAttributeSticker) for a in attrs)
        if is_stk:
            return "sticker", size, mime
        is_anim = any(isinstance(a, types.DocumentAttributeAnimated) for a in attrs)
        is_vid_attr = any(isinstance(a, types.DocumentAttributeVideo) for a in attrs)
        if is_anim or (is_vid_attr and any(bool(getattr(a, "nosound", False)) for a in attrs)):
            return "gif", size, mime
        if is_vid_attr or mime.startswith("video/"):
            return "video", size, mime
        if mime.startswith("image/"):
            return "photo", size, mime
        return "other", size, mime

    return "other", 0, ""


def _safe_sender_name(msg, chat_title: str, owner_name: str) -> str:
    if getattr(msg, "out", False):
        return owner_name or "من"
    sender = getattr(msg, "sender", None)
    if sender is not None:
        fn = (getattr(sender, "first_name", None) or "").strip()
        ln = (getattr(sender, "last_name", None) or "").strip()
        full = " ".join(p for p in (fn, ln) if p).strip()
        if full:
            return full
        un = (getattr(sender, "username", None) or "").strip()
        if un:
            return f"@{un}"
    return chat_title or "مخاطب"


def _forward_label(msg) -> str:
    fwd = getattr(msg, "fwd_from", None)
    if fwd is None:
        return ""
    name = (getattr(fwd, "from_name", None) or "").strip()
    if name:
        return name
    fid = getattr(fwd, "from_id", None)
    uid = getattr(fid, "user_id", None) or getattr(fid, "channel_id", None) or getattr(fid, "chat_id", None)
    return f"کاربر {uid}" if uid else "پیام فورواردی"


def _default_ext(kind: str, mime: str) -> str:
    if kind == "sticker":
        return ".webp"
    if kind == "gif":
        if "gif" in mime:
            return ".gif"
        if "mp4" in mime:
            return ".mp4"
        return ".gif"
    if kind == "video":
        return ".mp4"
    if "png" in mime:
        return ".png"
    if "webp" in mime:
        return ".webp"
    return ".jpg"


def _build_zip_sync(part_dir: str, zip_path: str) -> None:
    """فشرده‌سازی synchronous پوشه‌ی یک پارت در رشته جداگانه."""
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for root, _dirs, files in os.walk(part_dir):
            for fname in sorted(files):
                abs_p = os.path.join(root, fname)
                rel_p = os.path.relpath(abs_p, part_dir).replace(os.sep, "/")
                zf.write(abs_p, arcname=rel_p)


async def _sleep_interruptible(seconds: float, cancel_event: asyncio.Event | None) -> bool:
    """صبر قابل‌لغو؛ اگر در میانه لغو شود False برمی‌گرداند."""
    if seconds <= 0:
        return not (cancel_event and cancel_event.is_set())
    if cancel_event is None:
        await asyncio.sleep(seconds)
        return True
    if cancel_event.is_set():
        return False
    try:
        await asyncio.wait_for(cancel_event.wait(), timeout=seconds)
        return False
    except asyncio.TimeoutError:
        return True


async def _download_media_safe(
    client,
    msg,
    *,
    dest_no_ext: str,
    thumb: int | None = None,
    cancel_event: asyncio.Event | None = None,
) -> str | None:
    """دانلود مدیا با کنترل FloodWait (تا سقف 120s)."""
    for attempt in range(2):
        if cancel_event and cancel_event.is_set():
            return None
        try:
            kwargs = {"file": dest_no_ext}
            if thumb is not None:
                kwargs["thumb"] = thumb
            path = await client.download_media(msg, **kwargs)
            if path and os.path.isfile(path):
                return path
            return None
        except FloodWaitError as e:
            secs = max(1, int(getattr(e, "seconds", 1) or 1))
            if secs > MAX_FLOODWAIT_ABORT_SECONDS:
                raise
            ok = await _sleep_interruptible(secs + 1, cancel_event)
            if not ok:
                return None
            if attempt == 0:
                continue
        except Exception as e:
            logger.debug(f"backup media download skipped msg={getattr(msg, 'id', '?')}: {e}")
            return None
    return None


async def export_chats_chunked(
    client,
    chats: list[dict],
    options: BackupOptions,
    on_part_ready: Callable[[str, dict], Awaitable[None]],
    *,
    owner_name: str = "من",
    on_progress: Callable[[str], Awaitable[None]] | None = None,
    cancel_event: asyncio.Event | None = None,
    cancel_check: Callable[[], bool] | None = None,
    temp_base_dir: str | None = None,
    chunk_byte_limit: int = DEFAULT_CHUNK_BYTES,
    chunk_msg_limit: int | None = None,
) -> ExportStats:
    """
    استریم تکه‌بندی‌شده چت‌های انتخاب‌شده در قالب ZIP حاوی HTML + media و پاکسازی فوری دیسک.

    `chats`: لیستی از دیکشنری‌های `{"peer_id": int, "title": str}`
    `on_part_ready(zip_path, info)`: کال‌بک ارسال پارت قبل از حذف فوری فایل از دیسک.
    """
    stats = ExportStats()
    any_media = bool(options.include_photos or options.include_gifs or options.include_videos)
    effective_msg_limit = chunk_msg_limit or (
        CHUNK_MSG_LIMIT_WITH_MEDIA if any_media else CHUNK_MSG_LIMIT_TEXT_ONLY
    )

    base_dir = temp_base_dir or DOWNLOADS_DIR
    os.makedirs(base_dir, exist_ok=True)
    job_root = tempfile.mkdtemp(prefix="backup_", dir=base_dir)

    def _is_cancelled() -> bool:
        return bool(
            (cancel_event and cancel_event.is_set())
            or (cancel_check and cancel_check())
        )

    try:
        for chat_idx, chat in enumerate(chats, 1):
            if _is_cancelled():
                stats.aborted_reason = "cancelled"
                break

            peer_id = int(chat["peer_id"])
            chat_title = str(chat.get("title") or f"Chat {peer_id}")

            if on_progress:
                try:
                    await on_progress(
                        f"📥 در حال دریافت پیام‌های <b>{html.escape(chat_title)}</b> "
                        f"({chat_idx}/{len(chats)})..."
                    )
                except Exception:
                    pass

            part_num = 1
            part_dir: str | None = None
            media_dir: str | None = None
            part_msgs: list[RenderedMessage] = []
            part_bytes = 0
            reply_cache: dict[int, tuple[str, str]] = {}

            def _ensure_part_dir() -> tuple[str, str]:
                nonlocal part_dir, media_dir
                if part_dir is None:
                    part_dir = os.path.join(job_root, f"chat_{peer_id}_p{part_num}")
                    media_dir = os.path.join(part_dir, "media")
                    os.makedirs(media_dir, exist_ok=True)
                return part_dir, media_dir

            async def _flush_part() -> None:
                nonlocal part_num, part_dir, media_dir, part_msgs, part_bytes
                if not part_msgs:
                    return
                pdir, _ = _ensure_part_dir()
                zip_path = os.path.join(job_root, f"backup_{peer_id}_part{part_num}.zip")
                try:
                    html_doc = render_messages_html(chat_title, part_num, part_msgs)
                    for fname in ("messages.html", "index.html"):
                        with open(os.path.join(pdir, fname), "w", encoding="utf-8") as f:
                            f.write(html_doc)
                    await asyncio.to_thread(_build_zip_sync, pdir, zip_path)
                    info = {
                        "peer_id": peer_id,
                        "chat_title": chat_title,
                        "part_num": part_num,
                        "message_count": len(part_msgs),
                        "part_bytes": part_bytes,
                        "zip_size": os.path.getsize(zip_path) if os.path.isfile(zip_path) else 0,
                    }
                    await on_part_ready(zip_path, info)
                    stats.parts_sent += 1
                    part_num += 1
                finally:
                    try:
                        if os.path.exists(zip_path):
                            os.remove(zip_path)
                    except OSError:
                        pass
                    if pdir and os.path.exists(pdir):
                        shutil.rmtree(pdir, ignore_errors=True)
                    part_dir = None
                    media_dir = None
                    part_msgs = []
                    part_bytes = 0

            async def _iter_chronological():
                if options.msg_limit is not None:
                    buf = []
                    lim = max(1, min(int(options.msg_limit), MAX_ALL_MESSAGES))
                    async for m in client.iter_messages(peer_id, limit=lim):
                        if _is_cancelled():
                            break
                        buf.append(m)
                        if len(buf) % MSG_PACING_EVERY == 0:
                            await asyncio.sleep(MSG_PACING_SLEEP)
                    buf.reverse()
                    for m in buf:
                        yield m
                    buf.clear()
                else:
                    cnt = 0
                    async for m in client.iter_messages(peer_id, limit=MAX_ALL_MESSAGES, reverse=True):
                        if _is_cancelled():
                            break
                        yield m
                        cnt += 1
                        if cnt % MSG_PACING_EVERY == 0:
                            await asyncio.sleep(MSG_PACING_SLEEP)

            try:
                processed_in_chat = 0
                async for msg in _iter_chronological():
                    if _is_cancelled():
                        stats.aborted_reason = "cancelled"
                        break

                    msg_id = int(getattr(msg, "id", 0) or 0)
                    dt_utc = _format_utc(getattr(msg, "date", None))
                    sender_name = _safe_sender_name(msg, chat_title, owner_name)
                    raw_text = str(getattr(msg, "raw_text", None) or getattr(msg, "message", None) or "")

                    reply_sender = ""
                    reply_snippet = ""
                    reply_id = getattr(msg, "reply_to_msg_id", None)
                    if reply_id is None and getattr(msg, "reply_to", None) is not None:
                        reply_id = getattr(msg.reply_to, "reply_to_msg_id", None)
                    if reply_id:
                        cached = reply_cache.get(int(reply_id))
                        if cached:
                            reply_sender, reply_snippet = cached
                        else:
                            reply_sender = "پاسخ به پیام"
                            reply_snippet = f"#{int(reply_id)}"

                    media_kind = ""
                    media_rel = ""
                    media_note = ""
                    added_bytes = len(raw_text.encode("utf-8")) + 512

                    kind, msize, mime = _classify_media(msg)
                    if kind == "sticker":
                        _, mdir = _ensure_part_dir()
                        if "webp" in mime and (msize == 0 or msize <= MAX_STICKER_WEBP_BYTES):
                            target = os.path.join(mdir, f"stk_{msg_id}.webp")
                            dl = await _download_media_safe(client, msg, dest_no_ext=target, cancel_event=cancel_event)
                            if dl:
                                media_kind = "sticker"
                                media_rel = f"media/{os.path.basename(dl)}"
                                sz = os.path.getsize(dl)
                                added_bytes += sz
                                stats.media_downloaded += 1
                                await asyncio.sleep(MEDIA_DOWNLOAD_SLEEP)
                            else:
                                media_note = "[استیکر]"
                        else:
                            # استیکر متحرک (TGS/WebM) ← فقط thumbnail سبک
                            target = os.path.join(mdir, f"stk_{msg_id}_thumb.webp")
                            dl = await _download_media_safe(client, msg, dest_no_ext=target, thumb=-1, cancel_event=cancel_event)
                            if dl:
                                media_kind = "sticker"
                                media_rel = f"media/{os.path.basename(dl)}"
                                sz = os.path.getsize(dl)
                                added_bytes += sz
                                stats.media_downloaded += 1
                                await asyncio.sleep(MEDIA_DOWNLOAD_SLEEP)
                            else:
                                media_note = "[استیکر متحرک]"

                    elif kind == "photo":
                        if options.include_photos:
                            if msize > MAX_PHOTO_BYTES:
                                stats.skipped_oversized += 1
                                media_note = "[عکس حجیم — بیشتر از ۱۰ مگابایت]"
                            else:
                                _, mdir = _ensure_part_dir()
                                target = os.path.join(mdir, f"ph_{msg_id}{_default_ext('photo', mime)}")
                                dl = await _download_media_safe(client, msg, dest_no_ext=target, cancel_event=cancel_event)
                                if dl:
                                    media_kind = "photo"
                                    media_rel = f"media/{os.path.basename(dl)}"
                                    added_bytes += os.path.getsize(dl)
                                    stats.media_downloaded += 1
                                    await asyncio.sleep(MEDIA_DOWNLOAD_SLEEP)
                                else:
                                    media_note = "[عکس]"
                        else:
                            media_note = "[عکس — ذخیره نشده]"

                    elif kind == "gif":
                        if options.include_gifs:
                            if msize > MAX_GIF_BYTES:
                                stats.skipped_oversized += 1
                                media_note = "[گیف حجیم — بیشتر از ۱۵ مگابایت]"
                            else:
                                _, mdir = _ensure_part_dir()
                                target = os.path.join(mdir, f"gif_{msg_id}{_default_ext('gif', mime)}")
                                dl = await _download_media_safe(client, msg, dest_no_ext=target, cancel_event=cancel_event)
                                if dl:
                                    media_kind = "gif"
                                    media_rel = f"media/{os.path.basename(dl)}"
                                    added_bytes += os.path.getsize(dl)
                                    stats.media_downloaded += 1
                                    await asyncio.sleep(MEDIA_DOWNLOAD_SLEEP)
                                else:
                                    media_note = "[گیف]"
                        else:
                            media_note = "[گیف — ذخیره نشده]"

                    elif kind == "video":
                        if options.include_videos:
                            if msize > MAX_SINGLE_VIDEO_BYTES:
                                stats.skipped_oversized += 1
                                media_note = "[ویدیو حجیم — بیشتر از ۳۵ مگابایت]"
                            else:
                                _, mdir = _ensure_part_dir()
                                target = os.path.join(mdir, f"vid_{msg_id}{_default_ext('video', mime)}")
                                dl = await _download_media_safe(client, msg, dest_no_ext=target, cancel_event=cancel_event)
                                if dl:
                                    actual_sz = os.path.getsize(dl)
                                    if actual_sz > MAX_SINGLE_VIDEO_BYTES:
                                        os.remove(dl)
                                        stats.skipped_oversized += 1
                                        media_note = "[ویدیو حجیم — بیشتر از ۳۵ مگابایت]"
                                    else:
                                        media_kind = "video"
                                        media_rel = f"media/{os.path.basename(dl)}"
                                        added_bytes += actual_sz
                                        stats.media_downloaded += 1
                                        await asyncio.sleep(MEDIA_DOWNLOAD_SLEEP)
                                else:
                                    media_note = "[ویدیو]"
                        else:
                            media_note = "[ویدیو — ذخیره نشده]"

                    elif kind == "other":
                        media_note = "[فایل / رسانه]"

                    if _is_cancelled():
                        stats.aborted_reason = "cancelled"
                        break

                    # اگر افزودن این مدیا از سقف پارت رد می‌شود (و پارت فعلی خالی نیست)، اول پارت قبلی را بفرست!
                    if part_msgs and (
                        (part_bytes + added_bytes) > chunk_byte_limit
                        or len(part_msgs) >= effective_msg_limit
                    ):
                        # اگر فایل مدیا داخل part_dir قبلی دانلود شده و هنوز اضافه نشده، آن را منتقل کن یا بعد از flush پاک نکن:
                        moved_media_tmp = None
                        if media_rel and part_dir:
                            src_abs = os.path.join(part_dir, media_rel)
                            if os.path.isfile(src_abs):
                                moved_media_tmp = os.path.join(job_root, os.path.basename(src_abs))
                                shutil.move(src_abs, moved_media_tmp)

                        await _flush_part()

                        if moved_media_tmp and os.path.isfile(moved_media_tmp):
                            _, new_mdir = _ensure_part_dir()
                            shutil.move(moved_media_tmp, os.path.join(new_mdir, os.path.basename(moved_media_tmp)))

                    _ensure_part_dir()
                    item = RenderedMessage(
                        msg_id=msg_id,
                        date_str=dt_utc.strftime("%Y-%m-%d"),
                        time_str=dt_utc.strftime("%H:%M"),
                        sender_name=sender_name,
                        outgoing=bool(getattr(msg, "out", False)),
                        text_html=html.escape(raw_text, quote=True) if raw_text else "",
                        reply_sender=reply_sender,
                        reply_snippet=reply_snippet,
                        forward_from=_forward_label(msg),
                        edited=bool(getattr(msg, "edit_date", None)),
                        media_kind=media_kind,
                        media_rel_path=media_rel,
                        media_note=media_note,
                        approx_bytes=added_bytes,
                    )
                    part_msgs.append(item)
                    part_bytes += added_bytes
                    stats.messages_exported += 1
                    processed_in_chat += 1

                    # کش کوچک پاسخ‌ها (حداکثر ۲۰۰۰ مورد اخیر برای صرفه‌جویی در RAM)
                    if msg_id:
                        snip = (raw_text or media_note or f"[{media_kind}]").replace("\n", " ")[:90]
                        reply_cache[msg_id] = (sender_name, snip)
                        if len(reply_cache) > 2000:
                            reply_cache.pop(next(iter(reply_cache)))

                    if part_bytes >= chunk_byte_limit or len(part_msgs) >= effective_msg_limit:
                        await _flush_part()

                    if processed_in_chat % MSG_PACING_EVERY == 0:
                        await asyncio.sleep(MSG_PACING_SLEEP)

                # ارسال باقی‌مانده پیام‌های چت در صورت لغو نشدن
                if part_msgs and not _is_cancelled():
                    await _flush_part()
                    stats.chats_done += 1
                elif not _is_cancelled() and processed_in_chat > 0:
                    stats.chats_done += 1
                elif not _is_cancelled() and processed_in_chat == 0:
                    stats.chats_done += 1

            except FloodWaitError as e:
                secs = int(getattr(e, "seconds", 0) or 0)
                stats.aborted_reason = f"flood_wait:{secs}"
                break
            finally:
                if part_dir and os.path.exists(part_dir):
                    shutil.rmtree(part_dir, ignore_errors=True)
                    part_dir = None

            if stats.aborted_reason:
                break
    finally:
        shutil.rmtree(job_root, ignore_errors=True)

    return stats
