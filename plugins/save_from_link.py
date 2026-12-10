"""
پلاگین ذخیره از لینک پیام تلگرام
کامند: .ذخیره https://t.me/channel/123
مقصد: همان چتی که دستور در آن زده شده
"""

import os
from telethon import events
from telethon.errors import MediaInvalidError
from plugins.base import BasePlugin
from config import CLEAN_RECENTS_MODE, DOWNLOADS_DIR
from core.media import (
    cleanup_recents,
    fast_download_media,
    fast_send_file,
    sanitize_media,
    send_media_clean,
)
from core.security import validate_telegram_link


class SaveFromLinkPlugin(BasePlugin):
    name = "save_from_link"
    description = "ذخیره از لینک"
    always_on = True

    async def start(self):

        async def save_cmd(event):
            if not event.out:
                return

            url = event.pattern_match.group(1).strip()
            result = validate_telegram_link(url)

            if not result:
                await event.delete()
                await self.client.send_message(event.chat_id, "❌ لینک نامعتبر.")
                return

            channel_ref, msg_id = result

            # مقصد = همان چتی که کاربر دستور را زده
            dest_id = event.chat_id

            await event.delete()

            try:
                if channel_ref.isdigit():
                    real_id = int(f"-100{channel_ref}")
                    entity = await self.client.get_entity(real_id)
                else:
                    entity = await self.client.get_entity(channel_ref)

                msg = await self.client.get_messages(entity, ids=msg_id)
                if not msg:
                    await self.client.send_message(dest_id, "❌ پیام پیدا نشد.")
                    return

                caption = f"🔗 ذخیره از: {url}"
                if msg.text:
                    caption += f"\n\n{msg.text}"

                if msg.media:
                    await self._send_media_safely(dest_id, msg, caption)
                else:
                    await self.client.send_message(dest_id, caption)

                # آلبوم
                if msg.grouped_id:
                    around = list(range(max(1, msg_id - 10), msg_id + 11))
                    messages = await self.client.get_messages(entity, ids=around)
                    album = [
                        m for m in messages
                        if m and m.grouped_id == msg.grouped_id and m.id != msg_id
                    ]
                    for m in album:
                        if m.media:
                            await self._send_media_safely(dest_id, m, None)

                self.logger.info(f"Saved from link: {url} -> chat {dest_id}")

            except Exception as e:
                self.logger.error(f"Save from link error: {e}")
                await self.client.send_message(dest_id, f"❌ خطا: {str(e)[:150]}")

        self._add_handler(
            save_cmd,
            events.NewMessage(pattern=r"^\.ذخیره\s+(https?://t\.me/.+)$", outgoing=True),
        )

        self.logger.info("loaded")

    async def _send_media_safely(self, dest_id, msg, caption=None):
        """ارسال با حذف مدیای غیرقابل‌ارسال، دور زدن کانال‌های محافظت‌شده و fallback متنی."""
        fallback_text = caption or (getattr(msg, "text", None) or "")
        clean_media = sanitize_media(getattr(msg, "media", None))
        if clean_media is None:
            if fallback_text:
                await self.client.send_message(dest_id, fallback_text)
            return

        try:
            await send_media_clean(self.client, dest_id, clean_media, caption=caption)
        except MediaInvalidError as e:
            self.logger.warning(f"MediaInvalidError msg_id={getattr(msg, 'id', '?')}: {e}")
            if fallback_text:
                await self.client.send_message(dest_id, fallback_text)
        except Exception as e:
            err_msg = str(e).lower()
            if any(kw in err_msg for kw in ("protected", "forward", "restrict", "copy")):
                self.logger.info(f"Protected chat, downloading msg_id={msg.id}")

                temp_dir = os.path.join(DOWNLOADS_DIR, "temp")
                os.makedirs(temp_dir, exist_ok=True)

                file_path = await fast_download_media(self.client, msg, temp_dir)
                if file_path:
                    try:
                        sent = await fast_send_file(
                            self.client,
                            dest_id,
                            file_path,
                            caption=caption,
                            force_document=False,
                            supports_streaming=True,
                        )
                        if CLEAN_RECENTS_MODE != "off":
                            await cleanup_recents(self.client, getattr(sent, "media", None))
                    except MediaInvalidError as me:
                        self.logger.warning(f"Downloaded media invalid msg_id={msg.id}: {me}")
                        if fallback_text:
                            await self.client.send_message(dest_id, fallback_text)
                    finally:
                        if os.path.exists(file_path):
                            os.remove(file_path)
                else:
                    raise ValueError("دانلود ناموفق")
            elif fallback_text:
                self.logger.warning(f"Media send failed ({type(e).__name__}: {e}); falling back to text")
                await self.client.send_message(dest_id, fallback_text)
            else:
                raise