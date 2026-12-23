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
from core.error_messages import humanize_error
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
            if not await self._require_entitlement(event, "save_from_link"):
                return

            url = event.pattern_match.group(1).strip()
            result = validate_telegram_link(url)

            if not result:
                await event.delete()
                await self.client.send_message(
                    event.chat_id,
                    "❌ لینک معتبر نیست؛ نمونه: .ذخیره https://t.me/channel/123",
                )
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
                    await self.client.send_message(
                        dest_id,
                        "❌ پیام پیدا نشد؛ مطمئن شو لینک درست است و در کانال خصوصی عضو هستی.",
                    )
                    return

                caption = f"🔗 ذخیره از: {url}"
                if msg.text:
                    caption += f"\n\n{msg.text}"

                if msg.grouped_id:
                    around = list(range(max(1, msg_id - 10), msg_id + 11))
                    messages = await self.client.get_messages(entity, ids=around)
                    album = sorted(
                        (
                            m for m in messages
                            if m and getattr(m, "grouped_id", None) == msg.grouped_id
                        ),
                        key=lambda m: m.id,
                    )
                    if len(album) > 1:
                        await self._send_album_safely(
                            dest_id, album, header=f"🔗 ذخیره از: {url}", source_chat=entity
                        )
                    elif msg.media:
                        await self._send_media_safely(dest_id, msg, caption, source_chat=entity)
                    else:
                        await self.client.send_message(dest_id, caption)
                elif msg.media:
                    await self._send_media_safely(dest_id, msg, caption, source_chat=entity)
                else:
                    await self.client.send_message(dest_id, caption)

                self.logger.info(f"Saved from link: {url} -> chat {dest_id}")

            except Exception as e:
                self.logger.error(f"Save from link error: {e}")
                await self.client.send_message(
                    dest_id, f"❌ {humanize_error(e, action='ذخیره پیام از لینک')}"
                )

        self._add_handler(
            save_cmd,
            events.NewMessage(
                pattern=r"^\.ذخیره\s+((?:https?://)?(?:t|telegram)\.me/\S+)\s*$",
                outgoing=True,
            ),
        )

        self.logger.info("loaded")

    async def _send_album_safely(self, dest_id, album: list, header: str, source_chat=None):
        """ارسال یک آلبوم/اسلاید به‌صورت یکجا (همراه با دور زدن کانال‌های محافظت‌شده)."""
        media_msgs = [m for m in album if getattr(m, "media", None)]
        if not media_msgs:
            texts = [m.text for m in album if getattr(m, "text", None)]
            body = f"{header}\n\n" + "\n\n".join(texts) if texts else header
            await self.client.send_message(dest_id, body)
            return

        captions = []
        for idx, m in enumerate(media_msgs):
            t_txt = getattr(m, "text", None) or ""
            if idx == 0:
                captions.append(f"{header}\n\n{t_txt}" if t_txt else header)
            else:
                captions.append(t_txt)

        media_list = [m.media for m in media_msgs]
        try:
            await send_media_clean(
                self.client,
                dest_id,
                media_list,
                caption=captions,
                source_msg=media_msgs,
                source_chat=source_chat,
            )
        except Exception as e:
            err_msg = str(e).lower()
            if any(kw in err_msg for kw in ("protected", "forward", "restrict", "copy")):
                self.logger.info(f"Protected album, downloading {len(media_msgs)} items")
                temp_dir = os.path.join(DOWNLOADS_DIR, "temp")
                os.makedirs(temp_dir, exist_ok=True)
                temp_files: list[str] = []
                valid_caps: list[str] = []
                try:
                    for m, cap in zip(media_msgs, captions):
                        fp = await fast_download_media(self.client, m, temp_dir)
                        if fp:
                            temp_files.append(fp)
                            valid_caps.append(cap)
                    if not temp_files:
                        raise ValueError("دانلود آلبوم ناموفق")
                    sent = await fast_send_file(
                        self.client,
                        dest_id,
                        temp_files,
                        caption=valid_caps,
                        supports_streaming=True,
                    )
                    if sent:
                        sent_items = sent if isinstance(sent, list) else [sent]
                        for s_msg in sent_items:
                            await cleanup_recents(self.client, getattr(s_msg, "media", None))
                except MediaInvalidError as me:
                    self.logger.warning(f"Downloaded album media invalid: {me}")
                    fallback_text = "\n\n".join(c for c in captions if c)
                    if fallback_text:
                        await self.client.send_message(dest_id, fallback_text)
                finally:
                    for fp in temp_files:
                        if fp and os.path.exists(fp):
                            try:
                                os.remove(fp)
                            except OSError:
                                pass
            else:
                fallback_text = "\n\n".join(c for c in captions if c)
                if fallback_text:
                    self.logger.warning(f"Album send failed ({type(e).__name__}: {e}); falling back to text")
                    await self.client.send_message(dest_id, fallback_text)
                else:
                    raise

    async def _send_media_safely(self, dest_id, msg, caption=None, source_chat=None):
        """ارسال با حذف مدیای غیرقابل‌ارسال، دور زدن کانال‌های محافظت‌شده و fallback فوروارد/متنی."""
        fallback_text = caption or (getattr(msg, "text", None) or "")
        clean_media = sanitize_media(getattr(msg, "media", None))
        if clean_media is None:
            if fallback_text:
                await self.client.send_message(dest_id, fallback_text)
            return

        try:
            await send_media_clean(
                self.client,
                dest_id,
                clean_media,
                caption=caption,
                source_msg=msg,
                source_chat=source_chat,
            )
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