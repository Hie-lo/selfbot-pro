"""
پلاگین ضد ویرایش — فقط PV
"""

from datetime import datetime, timezone
from telethon import events
from plugins.base import BasePlugin, LRUMessageCache


class AntiEditPlugin(BasePlugin):
    name = "anti_edit"
    description = "ضد ویرایش"
    always_on = False

    def __init__(self, client, user_id: int):
        super().__init__(client, user_id)
        self._originals = LRUMessageCache(max_chats=100, max_msgs_per_chat=200)
        self._my_id = None

    async def start(self):
        me = await self.client.get_me()
        self._my_id = me.id

        self.logger.info(f"AntiEdit started for user {self.user_id}, my_id={self._my_id}")

        async def cache_original(event):
            msg = event.message
            if not msg:
                return
            # Skip service/empty messages; keep media captions (even empty initial caption)
            if not msg.text and not msg.media:
                return

            chat_id = event.chat_id
            if chat_id is None:
                return

            sender_id = msg.sender_id
            is_me = sender_id == self._my_id

            if is_me:
                sender_name = "شما"
            else:
                sender_entity = getattr(event, "sender", None)
                sender_name = await self.resolve_display_name(sender_id, entity=sender_entity)

            self._originals.put(
                chat_id,
                msg.id,
                {
                    "text": msg.text or "",
                    "sender_name": sender_name,
                    "sender_id": sender_id,
                    "is_me": is_me,
                },
            )

        self._add_handler(
            cache_original,
            events.NewMessage(func=lambda e: e.is_private),
        )

        async def on_edit(event):
            msg = event.message
            if not msg:
                msg = await event.get_message()
            if not msg:
                return

            new_text = msg.text or ""
            found_chat_id, original_data = self._originals.get(msg.id, chat_id=event.chat_id)
            if not original_data:
                return

            original_text = original_data.get("text", "")
            if original_text == new_text:
                return

            original_data["text"] = new_text

            sender_name = original_data.get("sender_name", "نامشخص")
            sender_id = original_data.get("sender_id")
            is_me = original_data.get("is_me", False)

            chat_entity = getattr(event, "chat", None)
            chat_name = await self.resolve_display_name(found_chat_id, entity=chat_entity)
            dest_peer = await self.resolve_storage_peer("anti_edit", self._my_id)
            now = datetime.now(timezone.utc).strftime("%Y/%m/%d %H:%M:%S")

            text = (
                f"✏️ **پیام ویرایش شده**\n"
                f"💬 چت: {chat_name}\n"
                f"👤 ویرایش‌کننده: {sender_name}"
            )
            if sender_id and not is_me:
                text += f" (`{sender_id}`)"
            text += (
                f"\n📅 زمان: {now}\n\n"
                f"📝 **متن قبلی:**\n{original_text or '(بدون متن)'}\n\n"
                f"📝 **متن جدید:**\n{new_text or '(بدون متن)'}"
            )

            try:
                await self.client.send_message(dest_peer, text)
            except Exception as e:
                self.logger.error(f"Send edit failed: {type(e).__name__}: {e}")

        self._add_handler(
            on_edit,
            events.MessageEdited(func=lambda e: e.is_private),
        )
        self.logger.info("AntiEdit loaded")

    async def stop(self):
        self._originals.clear()
        await super().stop()
