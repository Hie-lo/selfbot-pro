"""
پلاگین ضد حذف پیام — فقط PV (Phase 33A):
  • فیلتر ربات‌ها و چت مسیر ذخیره برای جلوگیری از لوپ
  • کش جدیدترین پیام‌ها (Newest-first) و کش مدیا با سقف ۱۰۰ مگابایت LRU روی دیسک
  • رد کردن استیکر/گیف روی دیسک و کنترل حجم مدیا پیش از دانلود (8MB ویدیو/فایل، 15MB عکس/صوت)
  • تحویل دسته‌ای با بافر Debounce (1.5s تا سقف 4.0s)، مرتب‌سازی صعودی msg_id در هر چت
  • تفکیک پیام ارسالی/دریافتی، ساعت، پیش‌نمایش ریپلای و نام معتبر فرستنده
  • اعلان پی‌وی تجمیعی فقط با فعال‌سازی مخفی ادمین (`antidelete_pv_notify`) + حفظ «آماده‌کردن چت»
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import html as _h
import os
import time

from telethon import events, utils
from telethon.errors import FloodWaitError

from core import runtime
from core.antidelete_media import (
    DEFAULT_MEDIA_CACHE_DIR,
    MEDIA_CACHE_MAX_BYTES,
    classify_and_check_media,
    clip_single_line,
    enforce_media_cache_limit,
    format_sender_html,
)
from core.economy_config import TEHRAN_TZ
from core.media import media_kind, sanitize_media, send_media_clean, unsave_by_reference
from database import db
from plugins.base import (
    BasePlugin,
    LRUMessageCache,
    resolve_display_name,
    resolve_storage_peer,
    send_with_peer_fallback,
)

CARD_WINDOW = 180.0             # ثانیه؛ حذف‌های یک نفر در این بازه روی یک کارت جمع می‌شوند
CARD_EDIT_GAP = 10.0            # ثانیه؛ حداقل فاصله‌ی دو ویرایش روی همان کارت
CARD_MAX_AGE = 48 * 3600        # حذف قدیمی‌تر از این، کارت دکمه‌دار نمی‌گیرد
DELETE_DEBOUNCE_SECONDS = 1.5   # پنجره تجمیع رویدادهای حذف پشت‌سرهم (Clear Chat)
DELETE_MAX_WAIT_SECONDS = 4.0   # حداکثر صبر برای شروع تحویل دسته حذف
MAX_BATCH_TEXT_CHARS = 3800     # سقف کاراکتر هر بسته متنی منظم


def _extract_light_media(raw_media):
    """Extract minimal InputMedia + (kind, doc_ref) so full TL trees are not held in RAM."""
    raw_media = sanitize_media(raw_media)
    if raw_media is None:
        return None, "", None
    orig_kind = media_kind(raw_media)
    doc_ref = None
    if orig_kind:
        doc = getattr(raw_media, "document", None) or raw_media
        doc_id = getattr(doc, "id", None)
        doc_hash = getattr(doc, "access_hash", None)
        file_ref = getattr(doc, "file_reference", None)
        if doc_id and doc_hash and file_ref:
            doc_ref = (doc_id, doc_hash, file_ref)
    try:
        light = utils.get_input_media(raw_media)
    except Exception:
        light = raw_media
    return (light if light is not None else raw_media), orig_kind, doc_ref


class AntiDeletePlugin(BasePlugin):
    name = "anti_delete"
    description = "ضد حذف پیام"
    always_on = False

    def __init__(self, client, user_id: int, *, media_cache_dir: str | None = None):
        super().__init__(client, user_id)
        self._cache = LRUMessageCache(max_chats=50, max_msgs_per_chat=500)
        self._max_cache_per_chat = 500
        self._max_chats = 50
        self._my_id: int | None = None
        self._card_state: dict[int, dict] = {}
        self._chat_meta: dict[int, dict] = {}
        self._media_cache_dir: str = media_cache_dir or DEFAULT_MEDIA_CACHE_DIR
        self._max_media_cache_bytes: int = MEDIA_CACHE_MAX_BYTES
        self._delete_debounce_seconds: float = DELETE_DEBOUNCE_SECONDS
        self._delete_max_wait_seconds: float = DELETE_MAX_WAIT_SECONDS
        self._deliver_lock = asyncio.Lock()
        self._pending_deletes: dict[tuple[int, int | None], dict] = {}
        self._in_flight_files: set[str] = set()

    async def _get_storage_target_id(self) -> int | None:
        """شناسه عددی مقصد ذخیره‌سازی کاربر (برای پیشگیری از لوپ ذخیره)."""
        now = time.monotonic()
        cached_item = self._storage_cache.get("anti_delete")
        if cached_item is not None:
            dest_id, _, ts = cached_item
            if (now - ts) < 300.0:
                if dest_id is not None:
                    return int(dest_id)
                return self._my_id
        try:
            target = await db.get_storage_target(self.user_id, "anti_delete")
        except Exception:
            target = None
        if not target or target.get("target_type") == "saved" or not target.get("target_id"):
            return self._my_id
        try:
            return int(target["target_id"])
        except (TypeError, ValueError):
            return self._my_id

    async def _build_chat_meta(
        self,
        chat_id: int,
        sender_id,
        is_me: bool,
        *,
        sender_obj=None,
        chat_obj=None,
    ) -> dict:
        """استخراج یک‌باره‌ی نام و یوزرنیم چت/فرستنده از آبجکت‌های لوکال، DB یا entity."""
        uid_lookup = abs(int(chat_id or 0))
        meta = {
            "sender_name": "شما" if is_me else "",
            "sender_username": None,
            "sender_label": str(sender_id or ""),
            "chat_name": "",
            "chat_username": None,
            "chat_label": str(chat_id),
        }

        if chat_obj is not None:
            cname = resolve_display_name(chat_obj, "")
            cuname = getattr(chat_obj, "username", None)
            if cname:
                meta["chat_name"] = cname
            if cuname:
                meta["chat_username"] = cuname
                meta["chat_label"] = f"@{cuname}"

        if not is_me and sender_obj is not None:
            sname = resolve_display_name(sender_obj, "")
            suname = getattr(sender_obj, "username", None)
            if sname:
                meta["sender_name"] = sname
                if not meta["chat_name"]:
                    meta["chat_name"] = sname
            if suname:
                meta["sender_username"] = suname
                meta["sender_label"] = f"@{suname} ({sender_id})" if sender_id else f"@{suname}"
                if not meta["chat_username"]:
                    meta["chat_username"] = suname
                    meta["chat_label"] = f"@{suname}"

        if is_me:
            try:
                me = await self.client.get_me()
                uname = getattr(me, "username", None)
                meta["sender_username"] = uname
                meta["sender_label"] = f"@{uname} ({self._my_id})" if uname else str(self._my_id)
            except Exception:
                pass
            if not meta["chat_name"] and uid_lookup:
                meta["chat_name"] = await self._lookup_local_name(uid_lookup) or str(chat_id)
            if not meta["chat_name"]:
                meta["chat_name"] = str(chat_id)
            return meta

        if not meta["sender_name"] and uid_lookup:
            local_name = await self._lookup_local_name(uid_lookup)
            if local_name:
                meta["sender_name"] = local_name
                if not meta["chat_name"]:
                    meta["chat_name"] = local_name

        if not meta["sender_name"]:
            try:
                ent = await self.client.get_entity(chat_id)
                name = resolve_display_name(ent, str(chat_id))
                uname = getattr(ent, "username", None)
                meta["sender_name"] = name
                meta["sender_username"] = meta["sender_username"] or uname
                if uname:
                    meta["sender_label"] = f"@{uname} ({sender_id})"
                    meta["chat_username"] = meta["chat_username"] or uname
                    meta["chat_label"] = f"@{uname}"
                else:
                    try:
                        meta["chat_label"] = str(utils.get_peer_id(ent))
                    except Exception:
                        pass
                meta["chat_name"] = meta["chat_name"] or name
            except Exception as e:
                self.logger.debug(f"Get chat entity failed: {e}")

        if not meta["sender_name"] or str(meta["sender_name"]).isdigit():
            meta["sender_name"] = meta["chat_name"] or "نامشخص"
        if not meta["chat_name"]:
            meta["chat_name"] = meta["sender_name"] or str(chat_id)
        return meta

    async def _lookup_local_name(self, uid: int) -> str:
        """بررسی سریع نام کاربر در پلاگین user_info و جدول `user_directory` پیش از هر API."""
        if not uid:
            return ""
        try:
            from core.plugin_manager import get_active_plugins

            uinfo = get_active_plugins(self.user_id).get("user_info")
            if uinfo is not None and hasattr(uinfo, "display_name"):
                val = await uinfo.display_name(uid)
                if val and not str(val).isdigit():
                    return str(val).strip()
        except Exception:
            pass
        try:
            rec = await db.get_user_record(self.user_id, uid)
            if rec:
                full = " ".join(
                    x for x in (rec.get("first_name"), rec.get("last_name")) if x
                ).strip()
                if full:
                    return full
                if rec.get("username"):
                    return f"@{rec['username']}"
        except Exception:
            pass
        return ""

    async def _download_cached_media(self, msg, chat_id: int) -> str | None:
        """دانلود امن مدیا در کش دیسک و اعمال محدودیت LRU ۱۰۰ مگابایتی."""
        try:
            os.makedirs(self._media_cache_dir, exist_ok=True)
            prefix = os.path.join(
                self._media_cache_dir,
                f"u{self.user_id}_c{abs(int(chat_id))}_m{int(msg.id)}",
            )
            dl_path = None
            if callable(getattr(msg, "download_media", None)):
                dl_path = await msg.download_media(file=prefix)
            elif callable(getattr(self.client, "download_media", None)):
                dl_path = await self.client.download_media(msg, file=prefix)
            if isinstance(dl_path, str) and dl_path and os.path.isfile(dl_path):
                enforce_media_cache_limit(
                    self._media_cache_dir,
                    self._max_media_cache_bytes,
                    in_flight=self._in_flight_files,
                )
                return dl_path
        except Exception as e:
            self.logger.debug(f"Media cache download skipped (msg={getattr(msg, 'id', None)}): {e}")
        return None

    async def start(self):
        me = await self.client.get_me()
        self._my_id = getattr(me, "id", None)
        try:
            enforce_media_cache_limit(
                self._media_cache_dir,
                self._max_media_cache_bytes,
                in_flight=self._in_flight_files,
            )
        except Exception:
            pass

        self.logger.info(f"AntiDelete started for user {self.user_id}, my_id={self._my_id}")

        async def cache_message(event):
            if not getattr(event, "is_private", False) or not getattr(event, "message", None):
                return
            if not await self._is_entitled("anti_delete"):
                return

            chat_id = int(event.chat_id)
            dest_id = await self._get_storage_target_id()
            if dest_id is not None and chat_id == int(dest_id):
                return

            msg = event.message
            sender_obj = getattr(event, "sender", None) or getattr(msg, "sender", None)
            if sender_obj is None and callable(getattr(event, "get_sender", None)):
                try:
                    sender_obj = await event.get_sender()
                except Exception:
                    sender_obj = None
            chat_obj = getattr(event, "chat", None) or getattr(msg, "chat", None)
            if chat_obj is None and callable(getattr(event, "get_chat", None)):
                try:
                    chat_obj = await event.get_chat()
                except Exception:
                    chat_obj = None

            if getattr(sender_obj, "bot", False) or getattr(chat_obj, "bot", False):
                return

            sender_id = getattr(msg, "sender_id", None) or getattr(sender_obj, "id", None)
            ev_out = getattr(event, "out", None)
            msg_out = getattr(msg, "out", None)
            is_out = bool(
                (ev_out if ev_out is not None else msg_out)
                or (self._my_id is not None and sender_id == self._my_id)
            )
            if sender_id is None:
                sender_id = self._my_id if is_out else chat_id

            now_mono = time.monotonic()
            meta = self._chat_meta.get(chat_id)
            if meta is None or (now_mono - meta.get("ts", 0.0)) > 600:
                meta = await self._build_chat_meta(
                    chat_id,
                    sender_id,
                    is_out,
                    sender_obj=sender_obj,
                    chat_obj=chat_obj,
                )
                meta["ts"] = now_mono
                self._chat_meta[chat_id] = meta
                if len(self._chat_meta) > 200:
                    for old_cid in sorted(
                        self._chat_meta,
                        key=lambda k: self._chat_meta[k].get("ts", 0),
                    )[:100]:
                        self._chat_meta.pop(old_cid, None)

            # نام فرستنده را حتی در صورت کش‌بودن چت از sender_obj تازه نگه می‌داریم
            resolved_sender_name = "شما" if is_out else (
                resolve_display_name(sender_obj, "")
                or meta.get("sender_name")
                or meta.get("chat_name")
                or str(sender_id or "نامشخص")
            )
            resolved_chat_name = (
                resolve_display_name(chat_obj, "")
                or meta.get("chat_name")
                or (resolved_sender_name if not is_out else str(chat_id))
            )
            resolved_sender_username = (
                getattr(sender_obj, "username", None) or meta.get("sender_username")
            )
            chat_username = meta.get("chat_username")

            raw_date = getattr(msg, "date", None)
            msg_dt = raw_date if raw_date is not None else datetime.now(timezone.utc)
            if getattr(msg_dt, "tzinfo", None) is None:
                msg_dt = msg_dt.replace(tzinfo=timezone.utc)
            msg_time = msg_dt.astimezone(TEHRAN_TZ).strftime("%H:%M")
            time_str = msg_dt.strftime("%Y/%m/%d %H:%M:%S")

            if chat_username:
                msg_link = f"https://t.me/{chat_username}/{msg.id}"
            else:
                uid_for_link = abs(int(chat_id)) if chat_id else abs(int(sender_id or 0))
                msg_link = f"tg://openmessage?user_id={uid_for_link}&message_id={msg.id}"

            # پیش‌نمایش کوتاه ریپلای (در صورت وجود در کش)
            reply_preview = ""
            reply_mid = getattr(msg, "reply_to_msg_id", None) or getattr(
                getattr(msg, "reply_to", None), "reply_to_msg_id", None
            )
            if reply_mid is not None:
                orig = self._cache.get(chat_id, {}).get(int(reply_mid))
                if orig:
                    reply_preview = clip_single_line(
                        orig.get("text") or orig.get("media_marker") or "",
                        30,
                    )

            raw_media = getattr(msg, "media", None)
            local_path = None
            light_media = None
            orig_kind = ""
            doc_ref = None
            media_marker = ""

            if raw_media is not None:
                _cat, marker, _sz, should_dl = classify_and_check_media(msg, raw_media)
                media_marker = marker
                if should_dl:
                    local_path = await self._download_cached_media(msg, chat_id)
                    light_media, orig_kind, doc_ref = _extract_light_media(raw_media)

            self._cache.put_msg(
                chat_id,
                int(msg.id),
                {
                    "text": getattr(msg, "text", None) or "",
                    "media": light_media,
                    "local_path": local_path,
                    "media_marker": media_marker,
                    "orig_kind": orig_kind,
                    "doc_ref": doc_ref,
                    "sender_name": resolved_sender_name,
                    "sender_username": resolved_sender_username,
                    "sender_label": meta.get("sender_label") or str(sender_id or ""),
                    "sender_id": sender_id,
                    "is_out": is_out,
                    "is_me": is_out,
                    "chat_name": resolved_chat_name,
                    "chat_username": chat_username,
                    "chat_label": meta.get("chat_label") or str(chat_id),
                    "chat_id": chat_id,
                    "msg_time": msg_time,
                    "time_str": time_str,
                    "date": raw_date,
                    "msg_id": int(msg.id),
                    "grouped_id": getattr(msg, "grouped_id", None),
                    "reply_preview": reply_preview,
                    "msg_link": msg_link,
                },
            )

        self._add_handler(cache_message, events.NewMessage)

        async def on_delete(event):
            if not await self._is_entitled("anti_delete"):
                return
            raw_ids = [
                int(mid)
                for mid in (getattr(event, "deleted_ids", None) or [])
                if mid is not None
            ]
            if not raw_ids:
                return

            hint_cid = getattr(event, "chat_id", None)
            buf_key = (int(self.user_id), hint_cid)
            now = time.monotonic()
            buf = self._pending_deletes.get(buf_key)
            if buf is None:
                buf = {
                    "msg_ids": [],
                    "seen": set(),
                    "first_ts": now,
                    "last_ts": now,
                    "task": None,
                }
                self._pending_deletes[buf_key] = buf
            else:
                buf["last_ts"] = now

            for mid in raw_ids:
                if mid not in buf["seen"]:
                    buf["seen"].add(mid)
                    buf["msg_ids"].append(mid)

            if self._delete_debounce_seconds <= 0:
                task = buf.get("task")
                if task is not None and not task.done():
                    task.cancel()
                self._pending_deletes.pop(buf_key, None)
                if buf["msg_ids"]:
                    await self._process_deleted_ids(buf["msg_ids"], hint_cid)
                return

            if buf.get("task") is None or buf["task"].done():
                buf["task"] = asyncio.create_task(self._debounce_flush(buf_key))

        self._add_handler(on_delete, events.MessageDeleted)
        self.logger.info("AntiDelete loaded")

    async def flush_pending_deletes(self) -> None:
        """تخلیه فوری تمام حذف‌های بافرشده (مناسب تست‌ها و خاموش‌سازی)."""
        for key in list(self._pending_deletes.keys()):
            buf = self._pending_deletes.pop(key, None)
            if not buf:
                continue
            task = buf.get("task")
            if task is not None and not task.done():
                task.cancel()
            if buf.get("msg_ids"):
                await self._process_deleted_ids(buf["msg_ids"], key[1])

    async def _debounce_flush(self, buf_key: tuple[int, int | None]) -> None:
        try:
            while True:
                buf = self._pending_deletes.get(buf_key)
                if buf is None:
                    return
                now = time.monotonic()
                wait_deb = (buf["last_ts"] + self._delete_debounce_seconds) - now
                wait_cap = (buf["first_ts"] + self._delete_max_wait_seconds) - now
                sleep_for = min(wait_deb, wait_cap)
                if sleep_for <= 0:
                    break
                await asyncio.sleep(sleep_for)

            buf = self._pending_deletes.pop(buf_key, None)
            if buf and buf.get("msg_ids"):
                await self._process_deleted_ids(buf["msg_ids"], buf_key[1])
        except asyncio.CancelledError:
            return
        except Exception as exc:
            self._pending_deletes.pop(buf_key, None)
            self.logger.error(
                f"AntiDelete debounce flush failed: {type(exc).__name__}: {exc}",
                exc_info=True,
            )

    async def _resolve_entry_names(self, cached: dict) -> None:
        """تکمیل نام فرستنده/چت در زمان replay از کش محلی/DB تا فقط آیدی خام نماند."""
        chat_id = int(cached.get("chat_id") or 0)
        uid = abs(chat_id) or int(cached.get("sender_id") or 0)
        cname = str(cached.get("chat_name") or "").strip()
        if not cname or cname.isdigit() or cname == "نامشخص":
            found = await self._lookup_local_name(uid)
            if found:
                cached["chat_name"] = found
        sname = str(cached.get("sender_name") or "").strip()
        if not cached.get("is_out") and (not sname or sname.isdigit() or sname == "نامشخص"):
            found = cached.get("chat_name") or await self._lookup_local_name(uid)
            if found and not str(found).isdigit():
                cached["sender_name"] = found

    async def _process_deleted_ids(
        self,
        msg_ids: list[int],
        hint_chat_id: int | None,
    ) -> None:
        async with self._deliver_lock:
            if not await self._is_entitled("anti_delete"):
                return

            now = datetime.now(timezone.utc)
            by_chat: dict[int, list[dict]] = {}

            for msg_id in msg_ids:
                cached = None
                found_chat_id = None
                if hint_chat_id is not None and hint_chat_id in self._cache:
                    msgs = self._cache[hint_chat_id]
                    if msg_id in msgs:
                        cached = msgs.pop(msg_id)
                        found_chat_id = hint_chat_id
                if cached is None:
                    for cid, msgs in self._cache.items():
                        if msg_id in msgs:
                            cached = msgs.pop(msg_id)
                            found_chat_id = cid
                            break
                if not cached:
                    continue

                if cached.get("date") is not None:
                    msg_date = cached["date"]
                    if getattr(msg_date, "tzinfo", None) is None:
                        msg_date = msg_date.replace(tzinfo=timezone.utc)
                    if (now - msg_date).total_seconds() > 86400 * 7:
                        continue

                stored_cid = int(cached.get("chat_id") or found_chat_id or 0)
                cached.setdefault("msg_id", msg_id)
                by_chat.setdefault(stored_cid, []).append(cached)

            if not by_chat:
                return

            for stored_cid, entries in by_chat.items():
                entries.sort(key=lambda c: int(c.get("msg_id") or 0))
                await self._deliver_chat_entries(stored_cid, entries)

    async def _get_dest_peer(self):
        return await resolve_storage_peer(
            self.client,
            self.user_id,
            "anti_delete",
            self._my_id,
            self.logger,
            cache=self._storage_cache,
        )

    async def _deliver_chat_entries(self, chat_id: int, entries: list[dict]) -> None:
        for item in entries:
            await self._resolve_entry_names(item)

        dest_peer = await self._get_dest_peer()

        # گروه‌بندی ترتیبی بین دسته‌های متنی (<= 3800) و اسلات‌های مدیا (حفظ ترتیب زمانی دقیق)
        segments: list[tuple[str, list[dict]]] = []
        pending_text: list[dict] = []
        pending_albums: dict[int, list[dict]] = {}

        def _flush_text_buf() -> None:
            nonlocal pending_text
            if pending_text:
                segments.append(("text", pending_text))
                pending_text = []

        for item in entries:
            lpath = item.get("local_path")
            has_disk = bool(lpath and os.path.isfile(lpath))
            has_media = has_disk or (item.get("media") is not None)
            gid = item.get("grouped_id")

            if has_media and gid is not None and segments and segments[-1][0] == "media_album" and segments[-1][1][0].get("grouped_id") == gid and not pending_text:
                segments[-1][1].append(item)
            elif has_media:
                _flush_text_buf()
                segments.append(("media_album" if gid is not None else "media", [item]))
            else:
                pending_text.append(item)
        _flush_text_buf()
        del pending_albums

        for kind, seg_items in segments:
            if kind == "text":
                await self._send_text_batch(dest_peer, seg_items)
            elif kind == "media_album" and len(seg_items) > 1:
                await self._send_deleted_album(seg_items, call_notify=False)
            else:
                await self._send_deleted(seg_items[0], call_notify=False)

        last_entry = entries[-1]
        preview = ""
        for item in reversed(entries):
            snippet = clip_single_line(
                item.get("text") or item.get("media_marker") or "",
                60,
            )
            if snippet:
                preview = snippet
                break
        await self._quick_actions(
            last_entry,
            burst_count=len(entries),
            preview_text=preview,
        )

    def _format_text_entry_line(self, item: dict) -> str:
        t_clock = item.get("msg_time") or ""
        if not t_clock and item.get("date") is not None:
            try:
                dt = item["date"]
                if getattr(dt, "tzinfo", None) is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                t_clock = dt.astimezone(TEHRAN_TZ).strftime("%H:%M")
            except Exception:
                t_clock = ""

        is_out = bool(item.get("is_out") or item.get("is_me"))
        if is_out:
            who = "📤 <b>شما</b>"
        else:
            sname = item.get("sender_name") or item.get("chat_name") or "نامشخص"
            who = f"📥 {format_sender_html(sname, item.get('sender_id'))}"

        prefix = f"[{_h.escape(t_clock)}] " if t_clock else ""
        line = f"{prefix}{who}"
        if item.get("reply_preview"):
            line += f"\n   ↩️ پاسخ به: «{_h.escape(str(item['reply_preview']))}»"

        content_parts: list[str] = []
        if item.get("media_marker"):
            content_parts.append(str(item["media_marker"]))
        if item.get("text"):
            content_parts.append(str(item["text"]))
        content = "\n".join(content_parts).strip()
        if content:
            line += f"\n{_h.escape(content)}"
        return line

    async def _send_with_flood_retry(self, send_coro_factory) -> None:
        for attempt in range(2):
            try:
                await send_coro_factory()
                return
            except FloodWaitError as exc:
                if attempt == 0:
                    await asyncio.sleep(min(float(getattr(exc, "seconds", 1) or 1), 30.0))
                else:
                    raise

    async def _send_text_batch(self, dest_peer, items: list[dict]) -> None:
        if len(items) == 1:
            await self._send_deleted(items[0], call_notify=False)
            return

        first = items[0]
        partner_name = first.get("chat_name") or first.get("sender_name") or "نامشخص"
        partner_id = first.get("chat_id") or first.get("sender_id")
        header = (
            f"🗑 <b>گزارش حذف دسته‌ای ({len(items)} پیام — ضدحذف)</b>\n"
            f"💬 چت: {format_sender_html(partner_name, partner_id)}\n"
            "──────────────"
        )

        chunks: list[str] = []
        cur = header
        for item in items:
            block = self._format_text_entry_line(item)
            candidate = f"{cur}\n\n{block}"
            if len(candidate) > MAX_BATCH_TEXT_CHARS and cur != header:
                chunks.append(cur)
                cur = f"🗑 <b>ادامه پیام‌های حذف‌شده:</b>\n──────────────\n\n{block}"
            else:
                cur = candidate[:MAX_BATCH_TEXT_CHARS] if len(candidate) > MAX_BATCH_TEXT_CHARS else candidate
        if cur:
            chunks.append(cur)

        for body in chunks:
            try:
                await self._send_with_flood_retry(
                    lambda b=body: send_with_peer_fallback(
                        dest_peer,
                        self._my_id,
                        self.logger,
                        lambda peer, payload=b: self.client.send_message(
                            peer, payload, parse_mode="html"
                        ),
                        cache=self._storage_cache,
                        feature_name="anti_delete",
                    )
                )
            except Exception as e:
                self.logger.error(f"❌ Batch text send failed: {type(e).__name__}: {e}", exc_info=True)

    def _build_delete_header(self, cached: dict, *, album_count: int = 0) -> str:
        sender = cached.get("sender_name") or "نامشخص"
        sender_id = cached.get("sender_id")
        is_me = bool(cached.get("is_out") or cached.get("is_me"))
        chat_name = cached.get("chat_name") or "نامشخص"
        chat_username = cached.get("chat_username")
        time_str = cached.get("time_str", "")
        orig_date = cached.get("date")
        msg_id = cached.get("msg_id")

        if orig_date is not None:
            try:
                dt = orig_date
                if getattr(dt, "tzinfo", None) is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                date_str = dt.astimezone(TEHRAN_TZ).strftime("%Y-%m-%d %H:%M")
            except Exception:
                date_str = str(orig_date)
        else:
            date_str = time_str or cached.get("msg_time", "")

        link_line = ""
        if msg_id and cached.get("chat_id"):
            if chat_username:
                link_line = f"🔗 https://t.me/{_h.escape(str(chat_username))}/{msg_id}"
            else:
                link_line = f"tg://openmessage?user_id={cached.get('chat_id')}&message_id={msg_id}"
        elif msg_id:
            link_line = f"🔖 پیام: {msg_id}"

        title = (
            f"🗑 <b>آلبوم حذف شده ({album_count} آیتم — ضدحذف)</b>"
            if album_count > 1
            else "🗑 <b>پیام حذف شده (ضدحذف)</b>"
        )
        header_parts = [title]
        if chat_username:
            header_parts.append(
                f"📥 از: \u2068{_h.escape(str(chat_name))}\u2069 (@{_h.escape(str(chat_username))})"
            )
        else:
            header_parts.append(
                f"📥 از: {format_sender_html(chat_name, cached.get('chat_id'))}"
            )
        if not is_me:
            header_parts.append(f"👤 فرستنده: {format_sender_html(sender, sender_id)}")
        if date_str:
            header_parts.append(f"🕒 {_h.escape(str(date_str))}")
        if cached.get("reply_preview"):
            header_parts.append(
                f"↩️ پاسخ به: «{_h.escape(str(cached['reply_preview']))}»"
            )
        if link_line:
            header_parts.append(link_line)
        header_parts.append(
            "📤 پیامِ ارسالی خودت حذف شد" if is_me else "📥 پیامِ دریافتی حذف شد"
        )
        header_parts.append("──────────────")
        return "\n".join(header_parts)

    async def _send_deleted_album(self, items: list[dict], *, call_notify: bool = True):
        dest_peer = await self._get_dest_peer()
        first = items[0]
        header = self._build_delete_header(first, album_count=len(items))
        texts = [_h.escape(str(c["text"])) for c in items if c.get("text")]
        from core.forwarder import CAPTION_LIMIT, clip as _clip

        combined_text = "\n\n".join(texts)
        body = _clip(f"{header}\n\n📝 متن:\n{combined_text}", CAPTION_LIMIT) if combined_text else header

        media_list = []
        used_paths: list[str] = []
        for c in items:
            lp = c.get("local_path")
            if lp and os.path.isfile(lp):
                self._in_flight_files.add(lp)
                used_paths.append(lp)
                media_list.append(lp)
            elif c.get("media") is not None:
                media_list.append(c["media"])

        captions = [body] + [""] * max(0, len(media_list) - 1)
        try:
            await self._send_with_flood_retry(
                lambda: send_with_peer_fallback(
                    dest_peer,
                    self._my_id,
                    self.logger,
                    lambda peer: send_media_clean(
                        self.client,
                        peer,
                        media_list,
                        caption=captions,
                        parse_mode="html",
                    ),
                    cache=self._storage_cache,
                    feature_name="anti_delete",
                )
            )
            for c in items:
                okind, dref = c.get("orig_kind") or "", c.get("doc_ref")
                if okind and dref:
                    await unsave_by_reference(self.client, *dref, okind, raise_on_flood=False)
            self.logger.info(
                f"✅ Deleted album ({len(items)} items) saved | {first.get('sender_name')}"
            )
        except Exception as e:
            self.logger.error(f"❌ Album send failed: {type(e).__name__}: {e}", exc_info=True)
        finally:
            for p in used_paths:
                self._in_flight_files.discard(p)

        if call_notify:
            await self._quick_actions(items[-1], burst_count=len(items))

    async def _send_deleted(self, cached, *, call_notify: bool = True):
        self.logger.info("Sending deleted message to storage")
        await self._resolve_entry_names(cached)

        dest_peer = await self._get_dest_peer()
        sender = cached.get("sender_name", "نامشخص")
        chat_name = cached.get("chat_name", "نامشخص")
        text = cached.get("text") or ""
        marker = cached.get("media_marker") or ""
        msg_id = cached.get("msg_id")
        header = self._build_delete_header(cached)

        local_path = cached.get("local_path")
        media = local_path if (local_path and os.path.isfile(local_path)) else cached.get("media")
        in_flight_added = None
        if isinstance(media, str) and media == local_path:
            self._in_flight_files.add(local_path)
            in_flight_added = local_path

        try:
            text_parts = []
            if marker and media is None:
                text_parts.append(marker)
            if text:
                text_parts.append(text)
            rendered_text = _h.escape("\n".join(text_parts).strip())

            if media is not None:
                from core.forwarder import CAPTION_LIMIT, clip as _clip

                orig_kind = cached.get("orig_kind") or ""
                doc_ref = cached.get("doc_ref")
                body = (
                    _clip(f"{header}\n\n📝 متن:\n{rendered_text}", CAPTION_LIMIT)
                    if rendered_text
                    else header
                )
                await self._send_with_flood_retry(
                    lambda: send_with_peer_fallback(
                        dest_peer,
                        self._my_id,
                        self.logger,
                        lambda peer: send_media_clean(
                            self.client,
                            peer,
                            media,
                            caption=body,
                            orig_kind=orig_kind,
                            parse_mode="html",
                        ),
                        cache=self._storage_cache,
                        feature_name="anti_delete",
                    )
                )
                if orig_kind and doc_ref:
                    await unsave_by_reference(
                        self.client, *doc_ref, orig_kind, raise_on_flood=False
                    )
            else:
                from core.forwarder import TEXT_LIMIT, clip as _clip

                body = (
                    _clip(f"{header}\n\n📝 متن:\n{rendered_text}", TEXT_LIMIT)
                    if rendered_text
                    else header
                )
                await self._send_with_flood_retry(
                    lambda: send_with_peer_fallback(
                        dest_peer,
                        self._my_id,
                        self.logger,
                        lambda peer: self.client.send_message(
                            peer, body, parse_mode="html"
                        ),
                        cache=self._storage_cache,
                        feature_name="anti_delete",
                    )
                )
            self.logger.info(f"✅ Deleted msg saved | {sender} | {chat_name} | id={msg_id}")
        except Exception as e:
            self.logger.error(f"❌ Send failed: {type(e).__name__}: {e}", exc_info=True)
        finally:
            if in_flight_added:
                self._in_flight_files.discard(in_flight_added)

        if call_notify:
            await self._quick_actions(
                cached,
                burst_count=1,
                preview_text=clip_single_line(text or marker, 60),
            )

    async def _quick_actions(
        self,
        cached: dict,
        *,
        burst_count: int = 1,
        preview_text: str = "",
    ) -> None:
        try:
            if runtime.bot is None:
                return
            chat_id = int(cached.get("chat_id") or 0)
            if chat_id < 0:
                return
            uid = abs(chat_id)
            if not uid or uid == self._my_id:
                return

            d = cached.get("date")
            if d is not None:
                try:
                    if getattr(d, "tzinfo", None) is None:
                        d = d.replace(tzinfo=timezone.utc)
                    if (datetime.now(timezone.utc) - d).total_seconds() > CARD_MAX_AGE:
                        return
                except Exception as e:
                    self.logger.debug(f"Date age calc skipped: {e}")

            owner = await db.get_user_by_db_id(self.user_id)
            if not owner or not bool(owner.get("antidelete_pv_notify", False)):
                return
            owner_tg = owner.get("telegram_id")
            if not owner_tg:
                return

            try:
                rows = {f["feature_name"]: f for f in await db.get_features(self.user_id)}
                cfg = dict((rows.get("anti_delete") or {}).get("config_json") or {})
                if cfg.get("quick_buttons", True) is False:
                    return
            except Exception as e:
                self.logger.debug(f"Read anti_delete quick_buttons config failed: {e}")

            try:
                await db.remember_user(
                    self.user_id,
                    uid,
                    first_name=(
                        cached.get("sender_name")
                        if not str(cached.get("sender_name") or "").isdigit()
                        else None
                    ),
                    username=cached.get("sender_username"),
                    chat_id=chat_id,
                    source="ضدحذف",
                    kind="pv",
                    last_msg_id=cached.get("msg_id"),
                )
            except Exception as e:
                self.logger.debug(f"remember on delete skipped: {e}")

            def _esc(value):
                return _h.escape(str(value or ""))

            name = str(cached.get("chat_name") or "").strip()
            if not name or name.isdigit() or name == "نامشخص":
                name = str(cached.get("sender_name") or "").strip()
            if not name or name.isdigit() or name == "نامشخص":
                name = await self._lookup_local_name(uid)
            if not name:
                name = str(uid)

            step = max(1, int(burst_count))
            now = time.monotonic()
            state = self._card_state.get(uid)
            fresh = state and (now - state.get("ts", 0) < CARD_WINDOW)
            count = (state.get("count", 0) + step) if fresh else step
            head = (
                "🗑 <b>یک پیام حذف شد</b>"
                if count == 1
                else f"🗑 <b>{count} پیام حذف شد</b>"
            )
            link = cached.get("msg_link") or ""
            prev_line = f"💬 <i>آخرین پیام: «{_esc(preview_text)}»</i>\n" if preview_text else ""
            text = (
                f"{head}\n"
                f"👤 {format_sender_html(name, uid)}\n"
                + prev_line
                + (f'🔗 <a href="{_esc(link)}">باز کردن همان پیام</a>\n' if link else "")
                + "\nمی‌خواهی دوباره پیام بدهی یا چت را بی‌صدا باز کنی؟\n"
                "<i>«آماده‌کردن چت» فقط پیش‌نویس می‌سازد — طرف هیچ اطلاعی نمی‌گیرد.</i>"
            )

            from bot.user_panel import anti_delete_kb

            kb = anti_delete_kb(uid, link=cached.get("msg_link"))

            if fresh and state.get("msg_id"):
                if (now - state.get("edit_ts", 0.0)) < CARD_EDIT_GAP:
                    state.update(ts=now, count=count)
                    self._card_state[uid] = state
                    return
                ok = await runtime.edit_card(
                    owner_tg,
                    state["msg_id"],
                    text,
                    reply_markup=kb,
                    disable_web_page_preview=True,
                )
                if ok:
                    state.update(ts=now, count=count, edit_ts=now)
                    self._card_state[uid] = state
                    return

            sent = await runtime.send_card(
                owner_tg,
                text,
                reply_markup=kb,
                disable_web_page_preview=True,
            )
            mid = getattr(sent, "message_id", None)
            self._card_state[uid] = {
                "msg_id": mid,
                "ts": now,
                "count": count,
                "edit_ts": now,
            }
            if len(self._card_state) > 200:
                for old_uid in sorted(
                    self._card_state,
                    key=lambda k: self._card_state[k].get("ts", 0),
                )[:100]:
                    self._card_state.pop(old_uid, None)
        except Exception as e:
            self.logger.debug(f"quick_actions skipped: {type(e).__name__}: {e}")

    async def stop(self):
        for buf in list(self._pending_deletes.values()):
            task = buf.get("task")
            if task is not None and not task.done():
                task.cancel()
        self._pending_deletes.clear()
        self._in_flight_files.clear()
        self._cache.clear()
        self._card_state.clear()
        self._chat_meta.clear()
        await super().stop()
