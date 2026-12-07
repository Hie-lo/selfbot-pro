"""
پلاگین ذخیره پیام‌های تایم‌دار
- فقط PV
- فقط پیام طرف مقابل (پیام‌های خودی ذخیره نمی‌شوند)
- جلوگیری قطعی از تکرار با DB (Unique Constraint + ON CONFLICT)
"""

import os
from datetime import datetime, timezone
from telethon import events
from plugins.base import BasePlugin
from database import db
from config import DOWNLOADS_DIR


class TimedSaverPlugin(BasePlugin):
    name = "timed_saver"
    description = "ذخیره تایم‌دار"
    always_on = False

    async def start(self):
        me = await self.client.get_me()
        my_id = me.id

        async def on_message(event):
            if not event.message or not event.message.media:
                return

            ttl = getattr(event.message.media, "ttl_seconds", None)
            if ttl is None:
                return

            if event.message.sender_id == my_id or event.message.forward:
                return

            chat_id = event.chat_id
            if chat_id is None:
                return

            msg_id = event.message.id
            text = event.message.text or ""
            media_type = type(event.message.media).__name__
            sender_id = event.message.sender_id

            sender_entity = getattr(event, "sender", None)
            sender_name = await self.resolve_display_name(sender_id, entity=sender_entity)

            if sender_id == chat_id:
                chat_title = sender_name
            else:
                chat_entity = getattr(event, "chat", None)
                chat_title = await self.resolve_display_name(chat_id, entity=chat_entity)

            safe_title = "".join(c for c in chat_title if c.isalnum() or c in " -_").strip()
            if not safe_title:
                safe_title = str(chat_id)
            folder = os.path.join(DOWNLOADS_DIR, "timed", safe_title)
            os.makedirs(folder, exist_ok=True)

            media_path = None
            try:
                ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
                fp = await event.message.download_media(file=folder)
                if fp:
                    ext = os.path.splitext(fp)[1]
                    new_path = os.path.join(folder, f"{ts}_{msg_id}{ext}")
                    os.replace(fp, new_path)
                    media_path = new_path
            except Exception as e:
                self.logger.error(f"Timed download failed: {e}")

            inserted = await db.save_message_record(
                self.user_id,
                "timed",
                chat_id,
                chat_title,
                msg_id,
                text,
                media_type=media_type,
                media_path=media_path or "",
            )

            if not inserted:
                if media_path and os.path.exists(media_path):
                    try:
                        os.remove(media_path)
                    except OSError:
                        pass
                return

            dest_peer = await self.resolve_storage_peer("timed_saver", my_id)

            caption = f"⏳ تایم‌دار از {sender_name}"
            if text:
                caption += f"\n{text}"

            try:
                if media_path and os.path.exists(media_path):
                    await self.client.send_file(dest_peer, media_path, caption=caption)
                else:
                    await self.client.send_message(dest_peer, caption)
            except Exception as e:
                self.logger.error(f"Timed forward failed: {e}")

        self._add_handler(
            on_message,
            events.NewMessage(func=lambda e: e.is_private),
        )
        self.logger.info("TimedSaver loaded")
