"""
پلاگین ضد حذف پیام — فقط PV (بهینه‌شده با LRUMessageCache و مرجع سبک مدیا)
"""

import html as _h
import time
from datetime import datetime, timezone
from telethon import events, utils
from config import CLEAN_RECENTS_MODE
from plugins.base import (
    BasePlugin,
    LRUMessageCache,
    resolve_display_name,
    resolve_storage_peer,
    send_with_peer_fallback,
)
from core import runtime
from core.media import media_kind, sanitize_media, send_media_clean, unsave_by_reference
from database import db


CARD_WINDOW = 180.0        # ثانیه؛ حذف‌های یک نفر در این بازه روی یک کارت جمع می‌شوند
CARD_EDIT_GAP = 10.0       # ثانیه؛ حداقل فاصله‌ی دو ویرایش روی همان کارت
CARD_MAX_AGE = 48 * 3600   # حذف قدیمی‌تر از این، کارت دکمه‌دار نمی‌گیرد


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

    def __init__(self, client, user_id: int):
        super().__init__(client, user_id)
        self._cache = LRUMessageCache(max_chats=50, max_msgs_per_chat=500)
        self._max_cache_per_chat = 500
        self._max_chats = 50
        self._my_id = None
        self._card_state: dict[int, dict] = {}   # uid → {msg_id, ts, count}
        self._chat_meta: dict[int, dict] = {}    # chat_id → اطلاعات نام/یوزرنیم

    async def _build_chat_meta(self, chat_id: int, sender_id, is_me: bool) -> dict:
        """
        اطلاعات نام/یوزرنیمِ یک چت را یک‌بار می‌گیرد و کش می‌کند.
        در پیوی، «چت» و «فرستنده» یک نفرند، پس یک درخواست کافی است.
        """
        meta = {
            "sender_name": "شما" if is_me else "نامشخص",
            "sender_username": None,
            "sender_label": str(sender_id or ""),
            "chat_name": str(chat_id),
            "chat_username": None,
            "chat_label": str(chat_id),
        }
        if is_me:
            try:
                me = await self.client.get_me()
                uname = getattr(me, "username", None)
                meta["sender_username"] = uname
                meta["sender_label"] = (
                    f"@{uname} ({self._my_id})" if uname else str(self._my_id)
                )
            except Exception:
                pass
            return meta

        try:
            ent = await self.client.get_entity(chat_id)
        except Exception as e:
            self.logger.debug(f"Get chat entity failed: {e}")
            return meta

        name = resolve_display_name(ent, str(chat_id))
        uname = getattr(ent, "username", None)
        label = f"@{uname}" if uname else str(chat_id)
        if not uname:
            try:
                label = str(utils.get_peer_id(ent))
            except Exception:
                pass
        meta.update(
            sender_name=name,
            sender_username=uname,
            sender_label=(f"@{uname} ({sender_id})" if uname else str(sender_id)),
            chat_name=name,
            chat_username=uname,
            chat_label=label,
        )
        return meta

    async def start(self):
        me = await self.client.get_me()
        self._my_id = me.id

        self.logger.info(f"AntiDelete started for user {self.user_id}, my_id={self._my_id}")

        async def cache_message(event):
            # فقط PV کش کن
            if not event.is_private or not event.message:
                return
            if not await self._is_entitled("anti_delete"):
                return

            chat_id = event.chat_id
            msg = event.message
            sender_id = msg.sender_id
            is_me = sender_id == self._my_id

            meta = self._chat_meta.get(chat_id)
            now_mono = time.monotonic()
            if meta is None or (now_mono - meta.get("ts", 0.0)) > 600:
                meta = await self._build_chat_meta(chat_id, sender_id, is_me)
                meta["ts"] = now_mono
                self._chat_meta[chat_id] = meta
                if len(self._chat_meta) > 200:
                    for old_cid in sorted(
                        self._chat_meta,
                        key=lambda k: self._chat_meta[k].get("ts", 0),
                    )[:100]:
                        self._chat_meta.pop(old_cid, None)

            chat_username = meta["chat_username"]
            now = datetime.now(timezone.utc)
            time_str = now.strftime("%Y/%m/%d %H:%M:%S")

            if chat_username:
                msg_link = f"https://t.me/{chat_username}/{msg.id}"
            else:
                uid_for_link = abs(sender_id) if sender_id else abs(chat_id)
                msg_link = f"tg://openmessage?user_id={uid_for_link}&message_id={msg.id}"

            light_media, orig_kind, doc_ref = _extract_light_media(msg.media)

            self._cache.put_msg(
                chat_id,
                msg.id,
                {
                    "text": msg.text or "",
                    "media": light_media,
                    "orig_kind": orig_kind,
                    "doc_ref": doc_ref,
                    "sender_name": meta["sender_name"],
                    "sender_username": meta["sender_username"],
                    "sender_label": meta["sender_label"],
                    "sender_id": sender_id,
                    "is_me": is_me,
                    "chat_name": meta["chat_name"],
                    "chat_username": chat_username,
                    "chat_label": meta["chat_label"],
                    "chat_id": chat_id,
                    "time_str": time_str,
                    "date": msg.date,
                    "msg_id": msg.id,
                    "grouped_id": getattr(msg, "grouped_id", None),
                    "msg_link": msg_link,
                },
            )

            self.logger.debug(f"Cached msg {msg.id} in chat {chat_id} ({meta['chat_name']})")

        self._add_handler(cache_message, events.NewMessage)

        async def on_delete(event):
            if not await self._is_entitled("anti_delete"):
                return
            self.logger.info(
                f"Delete event: chat={event.chat_id}, ids={event.deleted_ids}, "
                f"is_private={event.is_private}"
            )

            batch = []  # list of (msg_id, cached, found_chat_id)
            now = datetime.now(timezone.utc)
            for msg_id in event.deleted_ids:
                cached = None
                found_chat_id = None
                for chat_id, msgs in self._cache.items():
                    if msg_id in msgs:
                        cached = msgs.pop(msg_id)
                        found_chat_id = chat_id
                        break
                if not cached:
                    self.logger.debug(f"Msg {msg_id} not found in any cache")
                    continue
                if cached.get("date"):
                    msg_date = cached["date"]
                    if hasattr(msg_date, "tzinfo") and msg_date.tzinfo is None:
                        msg_date = msg_date.replace(tzinfo=timezone.utc)
                    diff = (now - msg_date).total_seconds()
                    if diff > 86400 * 7:
                        self.logger.info(f"Skipped old msg {msg_id} ({diff:.0f}s)")
                        continue
                batch.append((msg_id, cached, found_chat_id))

            if not batch:
                return

            batch.sort(key=lambda x: x[0])
            self.logger.info(f"Delete batch: {len(batch)} پیام مرتب شد")

            # گروه‌بندی آیتم‌های آلبوم حذف‌شده (دارای grouped_id مشترک) برای ارسال به‌صورت اسلاید
            groups: list[list[tuple]] = []
            by_gid: dict[tuple, list[tuple]] = {}
            for item in batch:
                _, c_data, cid = item
                gid = c_data.get("grouped_id")
                if gid is not None and c_data.get("media") is not None:
                    key = (cid, gid)
                    if key not in by_gid:
                        by_gid[key] = []
                        groups.append(by_gid[key])
                    by_gid[key].append(item)
                else:
                    groups.append([item])

            for grp in groups:
                if len(grp) > 1:
                    await self._send_deleted_album([c for _, c, _ in grp])
                else:
                    _, cached, found_chat_id = grp[0]
                    self.logger.info(
                        f"Found cached deleted msg {cached.get('msg_id')} from "
                        f"{cached.get('sender_name')} in chat {found_chat_id}"
                    )
                    await self._send_deleted(cached)

        self._add_handler(on_delete, events.MessageDeleted)
        self.logger.info("AntiDelete loaded")

    async def _get_dest_peer(self):
        return await resolve_storage_peer(
            self.client,
            self.user_id,
            "anti_delete",
            self._my_id,
            self.logger,
            cache=self._storage_cache,
        )

    def _build_delete_header(self, cached: dict, *, album_count: int = 0) -> str:
        sender = cached.get("sender_name", "نامشخص")
        sender_label = cached.get("sender_label") or str(cached.get("sender_id") or "")
        sender_id = cached.get("sender_id")
        is_me = cached.get("is_me", False)
        chat_name = cached.get("chat_name", "نامشخص")
        chat_label = cached.get("chat_label") or str(cached.get("chat_id") or "")
        chat_username = cached.get("chat_username")
        time_str = cached.get("time_str", "")
        orig_date = cached.get("date")
        msg_id = cached.get("msg_id")

        if orig_date:
            try:
                date_str = orig_date.strftime("%Y-%m-%d %H:%M:%S")
            except Exception:
                date_str = str(orig_date)
        else:
            date_str = time_str

        link_line = ""
        if msg_id and cached.get("chat_id"):
            if chat_username:
                link_line = f"🔗 https://t.me/{chat_username}/{msg_id}"
            else:
                link_line = f"tg://openmessage?user_id={cached.get('chat_id')}&message_id={msg_id}"
        elif msg_id:
            link_line = f"🆔 پیام: {msg_id}"

        title = (
            f"🗑 **آلبوم حذف شده ({album_count} آیتم — ضدحذف)**"
            if album_count > 1
            else "🗑 **پیام حذف شده (ضدحذف)**"
        )
        header_parts = [title]
        if chat_username:
            header_parts.append(f"📥 از: {chat_name} (@{chat_username})")
        else:
            header_parts.append(f"📥 از: {chat_name} ({chat_label})")
        if sender_label and sender_label != sender:
            header_parts.append(f"👤 فرستنده: {sender} — {sender_label}")
        elif sender_id:
            header_parts.append(f"👤 فرستنده: {sender} ({sender_id})")
        else:
            header_parts.append(f"👤 فرستنده: {sender}")
        header_parts.append(f"🕒 {date_str} (UTC)")
        if link_line:
            header_parts.append(link_line)
        header_parts.append(
            "📌 پیامِ خودت حذف شد" if is_me else "📌 پیامِ طرف مقابل حذف شد"
        )
        header_parts.append("──────────────")
        return "\n".join(header_parts)

    async def _send_deleted_album(self, items: list[dict]):
        dest_peer = await self._get_dest_peer()
        first = items[0]
        header = self._build_delete_header(first, album_count=len(items))
        texts = [c.get("text", "") for c in items if c.get("text")]
        from core.forwarder import clip as _clip, CAPTION_LIMIT

        combined_text = "\n\n".join(texts)
        body = _clip(f"{header}\n\n📝 متن:\n{combined_text}", CAPTION_LIMIT) if combined_text else header
        media_list = [c["media"] for c in items if c.get("media") is not None]
        captions = [body] + [""] * max(0, len(media_list) - 1)

        try:
            await send_with_peer_fallback(
                dest_peer,
                self._my_id,
                self.logger,
                lambda peer: send_media_clean(self.client, peer, media_list, caption=captions),
                cache=self._storage_cache,
                feature_name="anti_delete",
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

        await self._quick_actions(items[-1])

    async def _send_deleted(self, cached):
        self.logger.info("Sending deleted message to storage")

        dest_peer = await self._get_dest_peer()
        sender = cached.get("sender_name", "نامشخص")
        chat_name = cached.get("chat_name", "نامشخص")
        text = cached.get("text", "")
        msg_id = cached.get("msg_id")
        header = self._build_delete_header(cached)

        try:
            media = cached.get("media")
            if media:
                from core.forwarder import clip as _clip, CAPTION_LIMIT

                orig_kind = cached.get("orig_kind") or ""
                doc_ref = cached.get("doc_ref")
                body = _clip(f"{header}\n\n📝 متن:\n{text}", CAPTION_LIMIT) if text else header
                await send_with_peer_fallback(
                    dest_peer,
                    self._my_id,
                    self.logger,
                    lambda peer: send_media_clean(
                        self.client, peer, media, caption=body, orig_kind=orig_kind
                    ),
                    cache=self._storage_cache,
                    feature_name="anti_delete",
                )
                if orig_kind and doc_ref:
                    await unsave_by_reference(
                        self.client, *doc_ref, orig_kind, raise_on_flood=False
                    )
            else:
                from core.forwarder import clip as _clip, TEXT_LIMIT

                body = _clip(f"{header}\n\n📝 متن:\n{text}", TEXT_LIMIT) if text else header
                await send_with_peer_fallback(
                    dest_peer,
                    self._my_id,
                    self.logger,
                    lambda peer: self.client.send_message(peer, body),
                    cache=self._storage_cache,
                    feature_name="anti_delete",
                )
            self.logger.info(f"✅ Deleted msg saved | {sender} | {chat_name} | id={msg_id}")
        except Exception as e:
            self.logger.error(f"❌ Send failed: {type(e).__name__}: {e}", exc_info=True)

        await self._quick_actions(cached)

    async def _quick_actions(self, cached: dict) -> None:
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
                    if d.tzinfo is None:
                        d = d.replace(tzinfo=timezone.utc)
                    if (datetime.now(timezone.utc) - d).total_seconds() > CARD_MAX_AGE:
                        return
                except Exception as e:
                    self.logger.debug(f"Date age calc skipped: {e}")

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

            owner = await db.get_user_by_db_id(self.user_id)
            owner_tg = (owner or {}).get("telegram_id")
            if not owner_tg:
                return

            def _esc(value):
                return _h.escape(str(value or ""))

            name = cached.get("chat_name") or ""
            if not name or name.isdigit():
                name = cached.get("sender_name") or ""
            if not name or name.isdigit():
                try:
                    from core.plugin_manager import get_active_plugins

                    plugin = get_active_plugins(self.user_id).get("user_info")
                    if plugin is not None:
                        name = await plugin.display_name(uid)
                except Exception as e:
                    self.logger.debug(f"Display name lookup failed ({uid}): {e}")
            if not name:
                name = str(uid)

            now = time.monotonic()
            state = self._card_state.get(uid)
            fresh = state and (now - state.get("ts", 0) < CARD_WINDOW)
            count = (state.get("count", 0) + 1) if fresh else 1
            head = (
                "🗑 <b>یک پیام حذف شد</b>"
                if count == 1
                else f"🗑 <b>{count} پیام حذف شد</b>"
            )
            link = cached.get("msg_link") or ""
            text = (
                f"{head}\n"
                f"👤 {_esc(name)} · <code>{uid}</code>\n"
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
        self._cache.clear()
        self._card_state.clear()
        self._chat_meta.clear()
        await super().stop()
