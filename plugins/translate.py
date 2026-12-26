"""
پلاگین ترجمه فوری (`.ترجمه` / `.tr`, Phase 29 — بدون AI و بدون مصرف توکن):
کامندها:
  .ترجمه ‹متن›              — ارسال پنل انتخاب زبان ترجمه
  .ترجمه (روی پیام/کپشن)     — ارسال پنل انتخاب زبان با پشتیبانی از ترجمه مستقیم تلگرام
  .ترجمه ‹زبان› ‹متن›        — ترجمه مستقیم و فوری به زبان انتخابی (مثلاً .ترجمه en سلام)
  .ترجمه ‹زبان› (روی پیام)   — ترجمه مستقیم پیام/کپشن ریپلای‌شده با لایه ۱ تلگرام + فالبک HTTP
  .tr ...                    — معادل انگلیسی دستور
"""

from __future__ import annotations

import asyncio
import re

from telethon import events

from bot.translate_panel import (
    DEFAULT_LANG_CODES,
    cache_translation,
    format_translation_output,
    normalize_lang_codes,
)
from core import runtime
from core.error_messages import humanize_inline_error
from core.translator import (
    MAX_INPUT_CHARS,
    TranslationError,
    resolve_language_alias,
    translate_text,
)
from database import db
from plugins.base import BasePlugin

_FIRST_TOKEN_RE = re.compile(r"^(\S+)(?:\s+([\s\S]+))?$")

_USAGE_HINT_EMPTY = (
    "❌ متنی برای ترجمه نیست.\n"
    "روی یک پیام ریپلای کن یا بنویس: <code>.ترجمه Hello world</code>\n"
    "ترجمه مستقیم با زبان مقصد: <code>.ترجمه en سلام دنیا</code>"
)

_USAGE_HINT_LANG_ONLY = (
    "❌ بعد از نام زبان، متنی برای ترجمه بنویس یا روی یک پیام ریپلای کن.\n"
    "مثال: <code>.ترجمه en سلام دنیا</code>"
)


class TranslatePlugin(BasePlugin):
    name = "translate"
    description = "ترجمه فوری"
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

            arg = (event.pattern_match.group(1) or "").strip()
            reply = None
            if getattr(event, "is_reply", False):
                try:
                    reply = await event.get_reply_message()
                except Exception:
                    reply = None
            reply_text = (
                (getattr(reply, "raw_text", None) or getattr(reply, "message", None) or "").strip()
                if reply is not None
                else ""
            )

            explicit_lang: str | None = None
            trailing_text = ""
            if arg:
                m_tok = _FIRST_TOKEN_RE.match(arg)
                first_tok = m_tok.group(1) if m_tok else ""
                trailing_text = (m_tok.group(2) or "").strip() if m_tok else ""
                explicit_lang = resolve_language_alias(first_tok)

            # محافظ ورودی: اگر فقط نام زبان بدون متن و بدون ریپلای ارسال شود (مثلاً `.ترجمه en`)
            if explicit_lang is not None and not trailing_text and not reply_text:
                await self._reply_html_or_text(event, _USAGE_HINT_LANG_ONLY, html_mode=True)
                return

            # مسیر ۱: زبان مقصد صریح مشخص شده (`.ترجمه en متن` یا `.ترجمه انگلیسی` روی ریپلای) ← ترجمه مستقیم ۳لایه
            if explicit_lang is not None:
                src_text = trailing_text or reply_text
                if len(src_text) > MAX_INPUT_CHARS:
                    await self._reply_error(
                        event,
                        f"❌ متن بیش از حد طولانی است (حداکثر {MAX_INPUT_CHARS} کاراکتر مجاز است).",
                    )
                    return

                use_reply = (not trailing_text) and (reply is not None)
                input_peer = await self._safe_input_chat(event) if use_reply else None
                reply_msg_id = getattr(reply, "id", None) if use_reply else None

                try:
                    res = await translate_text(
                        src_text,
                        target_lang=explicit_lang,
                        client=self.client if (input_peer is not None and reply_msg_id is not None) else None,
                        input_peer=input_peer,
                        msg_id=reply_msg_id,
                    )
                except TranslationError as exc:
                    await self._reply_error(event, exc.user_message)
                    return
                except Exception:
                    await self._reply_error(
                        event,
                        "❌ سرویس ترجمه موقتاً در دسترس نیست. لطفاً چند لحظه بعد دوباره امتحان کنید.",
                    )
                    return

                formatted = format_translation_output(src_text, res.text)
                await self._reply_html_or_text(
                    event,
                    formatted,
                    html_mode=True,
                    reply_to_id=getattr(event, "reply_to_msg_id", None),
                )
                return

            # مسیر ۲: بدون نام زبان صریح ← پنل اینلاین انتخاب زبان (غیرAI)
            text = arg or reply_text
            if not text:
                await self._reply_html_or_text(event, _USAGE_HINT_EMPTY, html_mode=True)
                return

            if len(text) > MAX_INPUT_CHARS:
                await self._reply_error(
                    event,
                    f"❌ متن بیش از حد طولانی است (حداکثر {MAX_INPUT_CHARS} کاراکتر مجاز است).",
                )
                return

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
            if not arg and reply is not None:
                reply_peer = await self._safe_input_chat(event)
                reply_msg_id = getattr(reply, "id", None)

            langs = await self._load_active_languages()
            token = cache_translation(
                owner_id,
                self.user_id,
                text,
                langs,
                reply_client=self.client if (reply_peer is not None and reply_msg_id is not None) else None,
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

    async def _safe_input_chat(self, event):
        getter = getattr(event, "get_input_chat", None)
        if getter is None:
            return None
        try:
            peer = await getter()
            if isinstance(peer, (int, bool)):
                return None
            return peer
        except Exception:
            return None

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

    async def _reply_html_or_text(
        self,
        event,
        message: str,
        *,
        html_mode: bool = False,
        reply_to_id: int | None = None,
    ) -> None:
        edit_kwargs = {"parse_mode": "html"} if html_mode else {}
        send_kwargs = {"parse_mode": "html"} if html_mode else {}
        try:
            await event.edit(message, **edit_kwargs)
        except TypeError:
            # سازگاری با موک‌های ساده تست که parse_mode نمی‌گیرند
            try:
                await event.edit(message)
            except Exception:
                pass
        except Exception:
            try:
                await self.client.send_message(
                    event.chat_id,
                    message,
                    reply_to=reply_to_id if reply_to_id is not None else getattr(event, "reply_to_msg_id", None),
                    **send_kwargs,
                )
            except Exception as e:
                self.logger.warning(f"translate send failed: {e}")

    async def _reply_error(self, event, message: str) -> None:
        await self._reply_html_or_text(event, message, html_mode=False)

    async def _send_inline_translate(self, event, token: str) -> str | None:
        """ارسال پنل ترجمه با همان سازوکار inline mode ربات کنترلی در `.راهنما`."""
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
