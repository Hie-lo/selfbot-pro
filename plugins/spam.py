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
from plugins.base import BasePlugin, schedule_auto_delete

MAX_SPAM_COUNT = 100
SEND_INTERVAL_SECONDS = 0.1


class SpamPlugin(BasePlugin):
    name = "spam"
    description = "ارسال چندباره‌ی متن"
    always_on = True

    async def _warn_invalid(self, event, text: str) -> None:
        try:
            await event.delete()
        except Exception:
            pass
        try:
            warn = await self.client.send_message(event.chat_id, text)
        except Exception:
            return
        me_id = None
        try:
            if hasattr(self.client, "get_me"):
                me = await self.client.get_me()
                me_id = getattr(me, "id", None)
        except Exception:
            me_id = None
        if me_id is None or event.chat_id != me_id:
            schedule_auto_delete(self.client, event.chat_id, warn, 10, self.logger)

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
                await self._warn_invalid(event, "❌ تعداد ارسال معتبر نیست؛ نمونه: .اسپم 5 سلام")
                return

            if count <= 0 or not text:
                await self._warn_invalid(
                    event,
                    "❌ تعداد باید بزرگ‌تر از ۰ و متن غیرخالی باشد؛ نمونه: .اسپم 5 سلام",
                )
                return

            try:
                await event.delete()
            except Exception:
                pass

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
