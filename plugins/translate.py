"""
پلاگین ترجمه هوشمند دکمه‌ای
کامندها:
  .ترجمه ‹متن›          — ارسال پنل انتخاب زبان ترجمه
  .ترجمه (روی پیام)     — ترجمه متن پیام ریپلای‌شده
  .tr ‹متن› / ریپلای    — معادل انگلیسی دستور
"""

import asyncio

from telethon import events

from bot.translate_panel import (
    DEFAULT_LANG_CODES,
    cache_translation,
    normalize_lang_codes,
)
from core import runtime
from core.error_messages import humanize_inline_error
from database import db
from plugins.base import BasePlugin


class TranslatePlugin(BasePlugin):
    name = "translate"
    description = "ترجمه هوشمند"
    always_on = True

    async def start(self):
        try:
            me = await self.client.get_me()
            self._account_id = me.id
            runtime.selfbot_accounts[me.id] = self.user_id
        except Exception:
            self._account_id = None

        async def translate_cmd(event):
            if not event.out:
                return
            if not await self._require_entitlement(event, "translate"):
                return

            text = (event.pattern_match.group(1) or "").strip()
            reply = None
            if not text and event.is_reply:
                try:
                    reply = await event.get_reply_message()
                except Exception:
                    reply = None
                if reply:
                    text = (getattr(reply, "raw_text", None) or getattr(reply, "message", None) or "").strip()

            if not text:
                await self._reply_error(
                    event,
                    "❌ متنی برای ترجمه نیست.\nروی یک پیام ریپلای کن یا بنویس: `.ترجمه Hello world`",
                )
                return

            if len(text) > 3500:
                text = text[:3500]

            owner_id = getattr(self, "_account_id", None)
            if not owner_id:
                try:
                    me = await self.client.get_me()
                    owner_id = me.id
                    self._account_id = owner_id
                    runtime.selfbot_accounts[owner_id] = self.user_id
                except Exception:
                    owner_id = 0

            reply_peer = None
            reply_msg_id = None
            if reply is not None:
                getter = getattr(event, "get_input_chat", None)
                if getter is not None:
                    try:
                        p = await getter()
                        if not isinstance(p, (int, bool)):
                            reply_peer = p
                    except Exception:
                        reply_peer = None
                reply_msg_id = getattr(reply, "id", None)

            langs = await self._load_active_languages()
            token = cache_translation(
                owner_id,
                self.user_id,
                text,
                langs,
                reply_peer=reply_peer,
                reply_msg_id=reply_msg_id,
            )
            err = await self._send_inline_translate(event, token)
            if err:
                await self._reply_error(event, f"⚠️ ارسال پنل ترجمه ناموفق بود ({err}).")

        self._add_handler(
            translate_cmd,
            events.NewMessage(pattern=r"^\.(?:ترجمه|tr)(?:\s+([\s\S]+))?$", outgoing=True),
        )
        self.logger.info("loaded")

    async def _load_active_languages(self) -> list[str]:
        try:
            rows = await db.get_features(self.user_id)
            for row in rows:
                if row.get("feature_name") == "translate":
                    cfg = row.get("config_json") or {}
                    return normalize_lang_codes(cfg.get("languages"))
        except Exception as e:
            self.logger.debug(f"load translate langs failed: {e}")
        return list(DEFAULT_LANG_CODES)

    async def _reply_error(self, event, message: str) -> None:
        try:
            await event.edit(message)
        except Exception:
            try:
                await self.client.send_message(
                    event.chat_id,
                    message,
                    reply_to=getattr(event, "reply_to_msg_id", None),
                )
            except Exception as e:
                self.logger.warning(f"translate error notify failed: {e}")

    async def _send_inline_translate(self, event, token: str) -> str | None:
        """
        ارسال پنل ترجمه با همان سازوکار inline mode ربات کنترلی در `.راهنما`.
        """
        bot_username = runtime.bot_username
        if not bot_username:
            return "یوزرنیم ربات کنترلی مشخص نیست"

        query = f"tr {token}"
        try:
            if getattr(self, "_bot_peer", None) is None:
                self._bot_peer = await self.client.get_input_entity(bot_username)
            results = await asyncio.wait_for(
                self.client.inline_query(self._bot_peer, query, entity=event.chat_id),
                timeout=10,
            )
        except asyncio.TimeoutError as e:
            return humanize_inline_error(e)
        except Exception as e:
            name = type(e).__name__
            self.logger.warning(f"inline translate query failed ({name}: {e})")
            return humanize_inline_error(e)
        if not results:
            return "ربات نتیجه‌ای برنگرداند؛ یک‌بار در پی‌وی ربات /start را بزن."

        reply_to = getattr(event, "reply_to_msg_id", None)
        try:
            await results[0].click(event.chat_id, reply_to=reply_to)
        except Exception as e:
            name = type(e).__name__
            self.logger.warning(f"inline translate send failed ({name}: {e})")
            return humanize_inline_error(e)

        try:
            await event.delete()
        except Exception:
            pass
        return None
