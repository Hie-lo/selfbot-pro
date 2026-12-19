"""
پلاگین ضد ویرایش — فقط PV (بهینه‌شده با LRUMessageCache و کش نام چت)
"""

import html
import time
from datetime import datetime, timezone
from telethon import events
from plugins.base import (
    BasePlugin,
    LRUMessageCache,
    resolve_display_name,
    resolve_storage_peer,
    send_with_peer_fallback,
)


class AntiEditPlugin(BasePlugin):
    name = "anti_edit"
    description = "ضد ویرایش"
    always_on = False

    def __init__(self, client, user_id: int):
        super().__init__(client, user_id)
        self._originals = LRUMessageCache(max_chats=50, max_msgs_per_chat=500)
        self._name_cache: dict[int, tuple[str, float]] = {}
        self._my_id = None

    async def _resolve_name(self, entity_id: int) -> str:
        if entity_id == self._my_id:
            return "شما"
        now = time.monotonic()
        cached = self._name_cache.get(entity_id)
        if cached and (now - cached[1]) < 600:
            return cached[0]
        try:
            ent = await self.client.get_entity(entity_id)
            name = resolve_display_name(ent, str(entity_id))
        except Exception as e:
            self.logger.debug(f"Get entity failed ({entity_id}): {e}")
            name = str(entity_id) if entity_id else "نامشخص"
        if len(self._name_cache) > 200:
            self._name_cache.clear()
        self._name_cache[entity_id] = (name, now)
        return name

    async def start(self):
        me = await self.client.get_me()
        self._my_id = me.id

        self.logger.info(f"AntiEdit started for user {self.user_id}, my_id={self._my_id}")

        async def cache_original(event):
            if not event.is_private:
                return
            if not await self._is_entitled("anti_edit"):
                return

            msg = event.message or await event.get_message()
            if not msg or not msg.text:
                return

            chat_id = event.chat_id
            sender_id = msg.sender_id
            is_me = sender_id == self._my_id
            sender_name = "شما" if is_me else await self._resolve_name(sender_id or chat_id)

            self._originals.put_msg(
                chat_id,
                msg.id,
                {
                    "text": msg.text,
                    "sender_name": sender_name,
                    "sender_id": sender_id,
                    "is_me": is_me,
                },
            )
            self.logger.debug(f"Cached original msg {msg.id} in chat {chat_id}")

        self._add_handler(cache_original, events.NewMessage)

        async def on_edit(event):
            if not event.is_private:
                return
            if not await self._is_entitled("anti_edit"):
                return
            msg = event.message or await event.get_message()
            if not msg:
                self.logger.debug("Failed to fetch edited message object")
                return

            msg_id = msg.id
            new_text = msg.text or ""

            original_text = None
            sender_name = "نامشخص"
            sender_id = ""
            is_me = False
            found_chat_id = None

            for cid, msgs in self._originals.items():
                if msg_id in msgs:
                    entry = msgs[msg_id]
                    # ابتدا متن قبلی را بخوان، سپس کش را با متن جدید به‌روزرسانی کن
                    original_text = entry.get("text", "")
                    sender_name = entry.get("sender_name", "نامشخص")
                    sender_id = entry.get("sender_id", "")
                    is_me = entry.get("is_me", False)
                    entry["text"] = new_text
                    found_chat_id = cid
                    break

            if original_text is None or original_text == new_text:
                return

            chat_name = await self._resolve_name(found_chat_id)
            dest_peer = await self._get_dest_peer()
            now = datetime.now(timezone.utc).strftime("%Y/%m/%d %H:%M:%S")

            text = (
                f"✏️ <b>پیام ویرایش شده</b>\n"
                f"💬 چت: {html.escape(str(chat_name))}\n"
                f"👤 ویرایش‌کننده: {html.escape(str(sender_name))}"
            )
            if sender_id and not is_me:
                text += f" (<code>{sender_id}</code>)"
            text += (
                f"\n📅 زمان: {now}\n\n"
                f"📝 <b>متن قبلی:</b>\n{html.escape(str(original_text))}\n\n"
                f"📝 <b>متن جدید:</b>\n{html.escape(str(new_text))}"
            )

            try:
                await send_with_peer_fallback(
                    dest_peer,
                    self._my_id,
                    self.logger,
                    lambda peer: self.client.send_message(peer, text, parse_mode="html"),
                    cache=self._storage_cache,
                    feature_name="anti_edit",
                )
                self.logger.info(f"✅ Edited msg saved | {sender_name} | {chat_name}")
            except Exception as e:
                self.logger.error(f"❌ Send edit failed: {type(e).__name__}: {e}")

        self._add_handler(on_edit, events.MessageEdited)
        self.logger.info("AntiEdit loaded")

    async def _get_dest_peer(self):
        return await resolve_storage_peer(
            self.client,
            self.user_id,
            "anti_edit",
            self._my_id,
            self.logger,
            cache=self._storage_cache,
        )

    async def stop(self):
        self._originals.clear()
        self._name_cache.clear()
        await super().stop()
