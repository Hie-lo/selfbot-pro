"""
پلاگین استخراج شناسه‌ی ایموجی پرمیوم (فقط برای ادمین‌ها):
  .ایموجی <custom emojis>   یا ریپلای با .ایموجی / .emojiid
"""

import html
import re

from telethon import events

from config import ADMIN_TELEGRAM_ID
from core.custom_emojis import extract_custom_emojis
from database import db
from plugins.base import BasePlugin

_EMOJI_ID_RE = re.compile(r"^\.(?:ایموجی|emojiid)(?:\s+([\s\S]+))?$", re.IGNORECASE)
_NO_CUSTOM_EMOJI_MSG = (
    "❌ ایموجی پرمیوم (Custom Emoji) در این پیام پیدا نشد. "
    "فقط ایموجی‌های پک‌های پرمیوم دارای document_id هستند."
)


class EmojiIdPlugin(BasePlugin):
    name = "emoji_id"
    description = "استخراج آیدی ایموجی پرمیوم (ادمین)"
    always_on = True

    async def _is_admin(self) -> bool:
        try:
            user = await db.get_user_by_db_id(self.user_id)
        except Exception:
            return False
        return bool(
            user and ADMIN_TELEGRAM_ID and user.get("telegram_id") == ADMIN_TELEGRAM_ID
        )

    async def start(self):

        async def emojiid_cmd(event):
            if not event.out:
                return
            if not await self._is_admin():
                return
            if not await self._require_entitlement(event, "emoji_id"):
                return

            items = extract_custom_emojis(getattr(event, "message", None))
            if not items and getattr(event, "is_reply", False):
                try:
                    reply = await event.get_reply_message()
                except Exception:
                    reply = None
                items = extract_custom_emojis(reply)

            if not items:
                try:
                    await event.edit(_NO_CUSTOM_EMOJI_MSG)
                except Exception:
                    await self.client.send_message(event.chat_id, _NO_CUSTOM_EMOJI_MSG)
                return

            lines = ["✨ <b>ایموجی‌های پرمیوم یافت‌شده:</b>\n"]
            for doc_id, fallback in items:
                fb_esc = html.escape(fallback)
                tag_code = f'&lt;tg-emoji emoji-id=&quot;{doc_id}&quot;&gt;{fb_esc}&lt;/tg-emoji&gt;'
                lines.append(f"{fb_esc} — <code>{doc_id}</code>\n<code>{tag_code}</code>")

            out_html = "\n".join(lines)
            try:
                await event.edit(out_html, parse_mode="html")
            except Exception:
                await self.client.send_message(event.chat_id, out_html, parse_mode="html")

        self._add_handler(emojiid_cmd, events.NewMessage(pattern=_EMOJI_ID_RE, outgoing=True))
        self.logger.info("loaded")
