"""
پلاگین ضد حذف پیام — فقط PV
"""

from datetime import datetime, timezone
from telethon import events, utils
from plugins.base import BasePlugin, LRUMessageCache


def _extract_lightweight_media(media):
    """Extract minimal InputMedia reference (no thumbnails/attributes tree) or label."""
    if not media:
        return None, None
    label = type(media).__name__
    try:
        input_media = utils.get_input_media(media)
        # Skip non-resendable types like web previews or unsupported containers
        if type(input_media).__name__ in ("InputMediaWebPage", "InputMediaEmpty"):
            return None, label
        return input_media, label
    except Exception:
        return None, label


class AntiDeletePlugin(BasePlugin):
    name = "anti_delete"
    description = "ضد حذف پیام"
    always_on = False

    def __init__(self, client, user_id: int):
        super().__init__(client, user_id)
        self._cache = LRUMessageCache(max_chats=100, max_msgs_per_chat=200)
        self._my_id = None

    async def start(self):
        me = await self.client.get_me()
        self._my_id = me.id

        self.logger.info(f"AntiDelete started for user {self.user_id}, my_id={self._my_id}")

        async def cache_message(event):
            msg = event.message
            if not msg:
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

            if sender_id == chat_id and not is_me:
                chat_name = sender_name
            else:
                chat_entity = getattr(event, "chat", None)
                chat_name = await self.resolve_display_name(chat_id, entity=chat_entity)

            input_media, media_label = _extract_lightweight_media(msg.media)
            now = datetime.now(timezone.utc)

            self._cache.put(
                chat_id,
                msg.id,
                {
                    "text": msg.text or "",
                    "input_media": input_media,
                    "media_label": media_label,
                    "sender_name": sender_name,
                    "is_me": is_me,
                    "chat_name": chat_name,
                    "time_str": now.strftime("%Y/%m/%d %H:%M:%S"),
                    "date": msg.date,
                },
            )

        self._add_handler(
            cache_message,
            events.NewMessage(func=lambda e: e.is_private),
        )

        async def on_delete(event):
            # Telethon may send event.chat_id as None for PV deletes; search LRU cache safely
            for msg_id in event.deleted_ids:
                _, cached = self._cache.pop(msg_id, chat_id=event.chat_id)
                if not cached:
                    continue

                msg_date = cached.get("date")
                if msg_date:
                    if getattr(msg_date, "tzinfo", None) is None:
                        msg_date = msg_date.replace(tzinfo=timezone.utc)
                    if (datetime.now(timezone.utc) - msg_date).total_seconds() > 86400 * 7:
                        continue

                await self._send_deleted(cached)

        self._add_handler(on_delete, events.MessageDeleted)
        self.logger.info("AntiDelete loaded")

    async def _send_deleted(self, cached: dict):
        dest_peer = await self.resolve_storage_peer("anti_delete", self._my_id)

        sender = cached.get("sender_name", "نامشخص")
        is_me = cached.get("is_me", False)
        chat_name = cached.get("chat_name", "نامشخص")
        text = cached.get("text", "")
        time_str = cached.get("time_str", "")

        header = (
            f"🗑 **پیام حذف شده**\n"
            f"💬 چت: {chat_name}\n"
            f"📌 {'طرف مقابل حذف کرد' if is_me else f'{sender} حذف کرد'}\n"
            f"👤 فرستنده: {sender}\n"
            f"📅 زمان: {time_str}\n"
        )
        if text:
            header += f"\n📝 متن:\n{text}"

        input_media = cached.get("input_media")
        media_label = cached.get("media_label")

        if input_media is not None:
            try:
                await self.client.send_file(dest_peer, input_media, caption=header)
                return
            except Exception as e:
                self.logger.warning(f"Media send fallback ({media_label}): {type(e).__name__}: {e}")
                header += f"\n\n📎 رسانه ({media_label}) قابل ارسال مجدد نبود."
        elif media_label:
            header += f"\n\n📎 رسانه: {media_label}"

        try:
            await self.client.send_message(dest_peer, header)
        except Exception as e:
            self.logger.error(f"Send deleted failed: {type(e).__name__}: {e}")

    async def stop(self):
        self._cache.clear()
        await super().stop()
