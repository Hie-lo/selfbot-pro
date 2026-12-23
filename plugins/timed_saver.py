"""
پلاگین ذخیره پیام‌های تایم‌دار
- فقط PV
- فقط پیام طرف مقابل (پیام‌های خودی ذخیره نمی‌شوند)
- جلوگیری قطعی از تکرار با DB (Unique Index + ON CONFLICT)
"""

import os
from datetime import datetime, timezone
from telethon import events
from telethon.errors import MediaInvalidError
from plugins.base import (
    BasePlugin,
    resolve_display_name,
    resolve_storage_peer,
    send_with_peer_fallback,
)
from core.error_messages import humanize_error
from core.media import cleanup_recents, fast_download_media, fast_send_file, sanitize_media
from database import db
from config import CLEAN_RECENTS_MODE, DOWNLOADS_DIR


class TimedSaverPlugin(BasePlugin):
    name = "timed_saver"
    description = "ذخیره تایم‌دار"
    always_on = False

    async def start(self):
        me = await self.client.get_me()
        my_id = me.id

        async def on_message(event):
            if not event.is_private:
                return
            if not event.message or not event.message.media:
                return

            ttl = getattr(event.message.media, "ttl_seconds", None)
            if ttl is None:
                return

            if event.message.sender_id == my_id or event.message.forward:
                return
            if not await self._is_entitled("timed_saver"):
                return

            chat_id = event.chat_id
            msg_id = event.message.id
            text = event.message.text or ""
            media_type = type(event.message.media).__name__

            try:
                chat_entity = await self.client.get_entity(chat_id)
                chat_title = resolve_display_name(chat_entity, str(chat_id))
            except Exception:
                chat_title = str(chat_id)

            sender_id = event.message.sender_id
            if sender_id == chat_id or not sender_id:
                sender_name = chat_title if sender_id else "نامشخص"
            else:
                try:
                    sender = await self.client.get_entity(sender_id)
                    sender_name = resolve_display_name(sender, str(sender_id))
                except Exception:
                    sender_name = str(sender_id)

            safe_title = (
                "".join(c for c in chat_title if c.isalnum() or c in " -_").strip()
                or str(chat_id)
            )
            folder = os.path.join(DOWNLOADS_DIR, "timed", safe_title)
            os.makedirs(folder, exist_ok=True)

            media_path = None
            if sanitize_media(event.message.media) is not None:
                try:
                    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
                    fp = await fast_download_media(self.client, event.message, folder)
                    if fp:
                        ext = os.path.splitext(fp)[1]
                        new_path = os.path.join(folder, f"{ts}_{msg_id}{ext}")
                        os.replace(fp, new_path)
                        media_path = new_path
                except Exception as e:
                    self.logger.error(f"Timed download failed: {e}")

            try:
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
            except Exception as e:
                self.logger.error(
                    f"Timed DB insert failed (chat={chat_id} msg={msg_id}): {e}",
                    exc_info=True,
                )
                if media_path and os.path.exists(media_path):
                    try:
                        os.remove(media_path)
                    except OSError as rm_err:
                        self.logger.debug(f"Timed cleanup failed ({media_path}): {rm_err}")
                try:
                    await self.client.send_message(
                        my_id,
                        f"⚠️ {humanize_error(e, action='ذخیره پیام تایم‌دار')}",
                    )
                except Exception as notify_err:
                    self.logger.debug(f"Timed error notice failed: {notify_err}")
                return

            if not inserted:
                if media_path and os.path.exists(media_path):
                    try:
                        os.remove(media_path)
                    except OSError as rm_err:
                        self.logger.debug(f"Timed dup cleanup failed ({media_path}): {rm_err}")
                self.logger.info(f"Duplicate timed msg skipped: chat={chat_id} msg={msg_id}")
                return

            dest_peer = await resolve_storage_peer(
                self.client,
                self.user_id,
                "timed_saver",
                my_id,
                self.logger,
                cache=self._storage_cache,
            )

            caption = f"⏳ تایم‌دار از {sender_name}"
            if text:
                caption += f"\n{text}"

            try:
                async def _do_send(peer):
                    if media_path and os.path.exists(media_path):
                        try:
                            return await fast_send_file(
                                self.client,
                                peer,
                                media_path,
                                caption=caption,
                                supports_streaming=True,
                            )
                        except MediaInvalidError as me:
                            self.logger.warning(f"Timed media invalid ({me}); falling back to text")
                            return await self.client.send_message(peer, caption)
                    return await self.client.send_message(peer, caption)

                sent = await send_with_peer_fallback(
                    dest_peer,
                    my_id,
                    self.logger,
                    _do_send,
                    cache=self._storage_cache,
                    feature_name="timed_saver",
                )
                await cleanup_recents(self.client, getattr(sent, "media", None))
            except Exception as e:
                self.logger.error(f"Timed forward failed: {e}")
                return

            if media_path and os.path.exists(media_path):
                try:
                    os.remove(media_path)
                except Exception as e:
                    self.logger.debug(f"Timed temp cleanup failed: {e}")

        self._add_handler(on_message, events.NewMessage)
        self.logger.info("TimedSaver loaded")
