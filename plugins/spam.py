"""
پلاگین ارسال چندباره‌ی متن (با محدودیت ضدبن و مدیریت FloodWait)
کامندها:
  .اسپم <تعداد> <متن>
  .spam <count> <text>
"""

import asyncio

from telethon import events
from telethon.errors import FloodWaitError

from core.digits import to_ascii
from plugins.base import BasePlugin

MAX_SPAM_COUNT = 100
SEND_INTERVAL_SECONDS = 0.1


class SpamPlugin(BasePlugin):
    name = "spam"
    description = "ارسال چندباره‌ی متن"
    always_on = True

    async def start(self):

        async def spam_cmd(event):
            if not event.out:
                return
            if not await self._require_entitlement(event, "spam"):
                return

            raw_count = to_ascii((event.pattern_match.group(1) or "").strip())
            text = (event.pattern_match.group(2) or "").strip()

            try:
                count = int(raw_count)
            except ValueError:
                return

            try:
                await event.delete()
            except Exception:
                pass

            if count <= 0 or not text:
                return

            count = min(count, MAX_SPAM_COUNT)
            reply_to = getattr(event, "reply_to_msg_id", None)

            for idx in range(count):
                try:
                    send_kw = {"reply_to": reply_to} if reply_to else {}
                    await self.client.send_message(event.chat_id, text, **send_kw)
                except FloodWaitError as e:
                    wait = int(getattr(e, "seconds", 0) or 0) + 1
                    if wait > 120:
                        self.logger.warning(f"Spam aborted due to large FloodWait {wait}s")
                        break
                    self.logger.warning(f"Spam FloodWait {wait}s; sleeping")
                    await asyncio.sleep(wait)
                    continue
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    self.logger.warning(f"Spam send stopped: {type(e).__name__}: {e}")
                    break

                if idx < count - 1:
                    await asyncio.sleep(SEND_INTERVAL_SECONDS)

        self._add_handler(
            spam_cmd,
            events.NewMessage(
                pattern=r"^\.(?:اسپم|spam)\s+(\d+)\s+([\s\S]+)$",
                outgoing=True,
            ),
        )
        self.logger.info("loaded")
