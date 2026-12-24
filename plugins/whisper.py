"""
پلاگین پیام ناشناس / نجوا (`.ناشناس`, Phase 23):
  • پشتیبانی از ریپلای روی پیام مخاطب، فوروارد در Saved Messages، آیدی/یوزرنیم صریح، یا چت خصوصی (PV).
  • حذف فوری دستور خروجی `.ناشناس` پیش از هر عملیات lookup، ذخیره DB یا ارسال برای جلوگیری از دیده‌شدن متن محرمانه.
  • تحویل دوگانه: در گروه‌های دارای ربات ابتدا ارسال مستقیم توسط ربات با حفظ تاپیک فروم؛
    در PV یا در صورت عدم عضویت ربات در گروه، ارسال از طریق inline (`wh:<token>`).
  • کنترل دسترسی fail-closed تحت ویژگی `"whisper"`.
"""

from __future__ import annotations

import asyncio
import logging
import re

from telegram import LinkPreviewOptions, ReplyParameters
from telethon import events
from telethon.tl import types as tl_types

from bot.whisper_panel import build_whisper_envelope
from core import runtime
from core.error_messages import humanize_error, humanize_inline_error
from database import db
from plugins.base import BasePlugin, resolve_display_name

logger = logging.getLogger("plugin.whisper")

_CMD_RE = re.compile(r"^\.ناشناس(?:\s+([\s\S]+))?$")
_FIRST_TOK_RE = re.compile(r"^\s*(\S+)(?:\s+([\s\S]+))?$")
_EXPLICIT_USERNAME_RE = re.compile(r"^@([A-Za-z][A-Za-z0-9_]{3,31})$")
_EXPLICIT_TME_RE = re.compile(r"^(?:https?://)?t\.me/([A-Za-z][A-Za-z0-9_]{3,31})/?$", re.IGNORECASE)
_EXPLICIT_NUM_RE = re.compile(r"^([0-9۰-۹٠-٩]{5,15})$")
_DIGIT_TRANS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")

_MAX_WHISPER_BODY_CHARS = 1000
_INLINE_TIMEOUT_SECONDS = 10.0

_USAGE_HINT = (
    "💡 راهنمای دستور پیام ناشناس:\n"
    "• روی پیام کاربر ریپلای بزن و بفرست: .ناشناس متن پیام\n"
    "• یا مخاطب را مشخص کن: .ناشناس @username متن پیام"
)


def _is_non_user_entity(ent) -> bool:
    if ent is None:
        return False
    if isinstance(ent, (tl_types.Channel, tl_types.Chat, tl_types.ChannelForbidden, tl_types.ChatForbidden)):
        return True
    if bool(getattr(ent, "broadcast", False) or getattr(ent, "megagroup", False) or hasattr(ent, "participants_count")):
        return True
    return False


def _format_entity_label(ent, fallback: str = "مخاطب") -> str:
    if ent is None:
        return fallback
    name = resolve_display_name(ent, "")
    if name:
        return name[:64]
    un = (getattr(ent, "username", None) or "").strip()
    if un:
        return f"@{un[:48]}"
    eid = getattr(ent, "id", None)
    return str(eid) if eid else fallback


class WhisperPlugin(BasePlugin):
    name = "whisper"
    description = "ارسال پیام ناشناس (مخفی) برای کاربر هدف"
    always_on = True

    async def start(self) -> None:
        self._owner_tg: int | None = None
        self._owner_name: str = ""
        self._bot_peer_cache: list = [None]
        self._add_handler(
            self._on_whisper_command,
            events.NewMessage(outgoing=True, pattern=_CMD_RE),
        )
        self.logger.info("loaded")

    async def _ensure_owner_info(self) -> tuple[int, str]:
        if self._owner_tg is not None:
            return self._owner_tg, self._owner_name
        try:
            me = await self.client.get_me()
        except Exception:
            me = None
        if me is not None and getattr(me, "id", None):
            self._owner_tg = int(me.id)
            self._owner_name = _format_entity_label(me, "کاربر")
            return self._owner_tg, self._owner_name
        u = await db.get_user_by_id(self.user_id)
        owner_tg = int((u or {}).get("telegram_id") or 0)
        owner_name = str((u or {}).get("first_name") or (u or {}).get("nickname") or "کاربر").strip() or "کاربر"
        self._owner_tg = owner_tg
        self._owner_name = owner_name[:64]
        return self._owner_tg, self._owner_name

    async def _notify_owner(self, owner_tg: int, text: str) -> None:
        sent_pv = False
        if owner_tg:
            try:
                sent_pv = bool(await runtime.notify_user(owner_tg, text))
            except Exception:
                sent_pv = False
        if not sent_pv:
            try:
                await self.client.send_message("me", text)
            except Exception as exc:
                self.logger.debug(f"whisper owner notify fallback failed: {type(exc).__name__}")

    async def _get_bot_peer(self, bot_username: str):
        cached = self._bot_peer_cache[0] if self._bot_peer_cache else None
        if cached is not None:
            return cached
        peer = await self.client.get_input_entity(bot_username)
        self._bot_peer_cache[0] = peer
        return peer

    async def _on_whisper_command(self, event) -> None:
        if not await self._require_entitlement(event, "whisper"):
            return

        owner_tg, owner_name = await self._ensure_owner_info()
        rest = (event.pattern_match.group(1) or "") if event.pattern_match else ""

        # ۱) بررسی هدر ریپلای و تاپیک فروم پیش از حذف پیام
        reply_to_id = getattr(event, "reply_to_msg_id", None)
        reply_to_hdr = getattr(getattr(event, "message", None), "reply_to", None)
        is_forum = bool(getattr(reply_to_hdr, "forum_topic", False))
        top_id = getattr(reply_to_hdr, "reply_to_top_id", None)
        is_topic_root_only = is_forum and top_id is None
        forum_thread_id = (top_id or reply_to_id) if is_forum else None

        reply_msg = None
        if getattr(event, "is_reply", False) and not is_topic_root_only:
            try:
                reply_msg = await event.get_reply_message()
            except Exception:
                reply_msg = None
            if reply_msg is not None and getattr(reply_msg, "action", None) is not None:
                reply_msg = None

        # ۲) حذف فوری دستور خروجی پیش از هر lookup/DB/ارسال (جلوگیری از نشت متن محرمانه در چت)
        try:
            await event.delete()
        except Exception:
            pass

        stripped_rest = rest.strip()
        if not stripped_rest:
            await self._notify_owner(owner_tg, _USAGE_HINT)
            return

        target_tg_id: int | None = None
        target_ent = None
        target_label: str = "مخاطب"
        body: str = ""

        # ۳) استخراج گیرنده و متن بر اساس اولویت امن
        if reply_msg is not None:
            r_sender_id = getattr(reply_msg, "sender_id", None)
            fwd_from = getattr(reply_msg, "fwd_from", None)
            if r_sender_id is not None and int(r_sender_id) == owner_tg and fwd_from is not None:
                from_id = getattr(fwd_from, "from_id", None)
                fwd_uid = getattr(from_id, "user_id", None)
                if fwd_uid is None:
                    await self._notify_owner(
                        owner_tg,
                        "⚠️ این پیام فورواردی حریم خصوصی دارد و گیرنده‌اش قابل تشخیص نیست؛ از @آیدی استفاده کن.",
                    )
                    return
                target_tg_id = int(fwd_uid)
                try:
                    target_ent = await self.client.get_entity(target_tg_id)
                except Exception:
                    target_ent = None
                fwd_name = (getattr(fwd_from, "from_name", None) or "").strip()
                target_label = _format_entity_label(target_ent, fwd_name or str(target_tg_id))
            else:
                try:
                    target_ent = await reply_msg.get_sender()
                except Exception:
                    target_ent = None
                if r_sender_id is not None:
                    target_tg_id = int(r_sender_id)
                elif target_ent is not None and getattr(target_ent, "id", None):
                    target_tg_id = int(target_ent.id)
                target_label = _format_entity_label(target_ent, str(target_tg_id or "مخاطب"))

            body = stripped_rest
            t_uname = (getattr(target_ent, "username", None) or "").strip() if target_ent is not None else ""
            if t_uname:
                m_dup = re.match(rf"^@{re.escape(t_uname)}\s+([\s\S]+)$", body, flags=re.IGNORECASE)
                if m_dup:
                    body = m_dup.group(1).strip()
        else:
            m_tok = _FIRST_TOK_RE.match(stripped_rest)
            first_tok = m_tok.group(1) if m_tok else ""
            remainder = (m_tok.group(2) or "").strip() if m_tok else ""

            explicit_ref: str | int | None = None
            m_un = _EXPLICIT_USERNAME_RE.match(first_tok)
            m_tm = _EXPLICIT_TME_RE.match(first_tok)
            m_num = _EXPLICIT_NUM_RE.match(first_tok)
            if m_un:
                explicit_ref = f"@{m_un.group(1)}"
            elif m_tm:
                explicit_ref = f"@{m_tm.group(1)}"
            elif m_num:
                explicit_ref = int(m_num.group(1).translate(_DIGIT_TRANS))

            if explicit_ref is not None:
                if not remainder:
                    await self._notify_owner(owner_tg, _USAGE_HINT)
                    return
                try:
                    target_ent = await self.client.get_entity(explicit_ref)
                except Exception as exc:
                    await self._notify_owner(
                        owner_tg,
                        f"⚠️ {humanize_error(exc, context='یافتن گیرنده پیام ناشناس')}",
                    )
                    return
                if _is_non_user_entity(target_ent):
                    await self._notify_owner(
                        owner_tg,
                        "⚠️ پیام ناشناس فقط برای کاربران واقعی قابل ارسال است (کانال و گروه پشتیبانی نمی‌شود).",
                    )
                    return
                raw_eid = getattr(target_ent, "id", None)
                target_tg_id = int(raw_eid) if raw_eid is not None else None
                target_label = _format_entity_label(target_ent, str(explicit_ref))
                body = remainder
            elif getattr(event, "is_private", False) and int(event.chat_id) != owner_tg:
                target_tg_id = int(event.chat_id)
                try:
                    target_ent = await event.get_chat()
                except Exception:
                    target_ent = None
                target_label = _format_entity_label(target_ent, str(target_tg_id))
                body = stripped_rest
            else:
                await self._notify_owner(owner_tg, _USAGE_HINT)
                return

        # ۴) اعتبارسنجی قطعی گیرنده انسانی و متن
        if target_tg_id is None or int(target_tg_id) <= 0 or _is_non_user_entity(target_ent):
            await self._notify_owner(
                owner_tg,
                "⚠️ پیام ناشناس فقط برای کاربران واقعی قابل ارسال است (کانال و گروه پشتیبانی نمی‌شود).",
            )
            return

        if target_ent is not None and bool(getattr(target_ent, "bot", False)):
            await self._notify_owner(owner_tg, "⚠️ ارسال پیام ناشناس به ربات ممکن نیست.")
            return

        if not body:
            await self._notify_owner(owner_tg, _USAGE_HINT)
            return

        if len(body) > _MAX_WHISPER_BODY_CHARS:
            await self._notify_owner(
                owner_tg,
                "⚠️ متن پیام ناشناس نباید بیشتر از 1000 کاراکتر باشد.",
            )
            return

        # ۵) ذخیره در دیتابیس و ارسال دوگانه
        whisper = await db.create_whisper_message(
            sender_user_id=self.user_id,
            sender_tg_id=owner_tg,
            sender_name=owner_name,
            target_tg_id=int(target_tg_id),
            target_label=target_label,
            body=body,
        )
        token = whisper.token
        card_text, card_kb = build_whisper_envelope(owner_name, target_label, token)

        last_err: Exception | str | None = None
        is_private = bool(getattr(event, "is_private", False))
        direct_reply_id = None if is_topic_root_only else reply_to_id

        # مسیر الف: در گروه‌ها ابتدا ارسال مستقیم از طرف ربات (حفظ تاپیک فروم و ظاهر تمیز)
        if not is_private and getattr(runtime, "bot", None) is not None:
            send_kwargs: dict = {
                "chat_id": int(event.chat_id),
                "text": card_text,
                "parse_mode": "HTML",
                "reply_markup": card_kb,
                "link_preview_options": LinkPreviewOptions(is_disabled=True),
            }
            if direct_reply_id is not None:
                send_kwargs["reply_parameters"] = ReplyParameters(
                    message_id=int(direct_reply_id),
                    allow_sending_without_reply=True,
                )
            if forum_thread_id is not None:
                send_kwargs["message_thread_id"] = int(forum_thread_id)
            try:
                await runtime.bot.send_message(**send_kwargs)
                return
            except Exception as exc:
                last_err = exc
                self.logger.debug(f"Whisper direct bot send fallback to inline: {type(exc).__name__}")

        # مسیر ب: ارسال اینلاین از طریق اکانت کاربر (PV یا فالبک عدم عضویت ربات در گروه)
        bot_username = getattr(runtime, "bot_username", None)
        if not bot_username and getattr(runtime, "bot", None) is not None:
            bot_username = getattr(runtime.bot, "username", None)

        if bot_username:
            try:
                peer = await self._get_bot_peer(str(bot_username).strip().lstrip("@"))
                results = await asyncio.wait_for(
                    self.client.inline_query(peer, f"wh:{token}", entity=event.chat_id),
                    timeout=_INLINE_TIMEOUT_SECONDS,
                )
                if results:
                    await results[0].click(
                        event.chat_id,
                        reply_to=reply_to_id,
                    )
                    return
                last_err = "نتیجه‌ای از ربات دریافت نشد"
            except Exception as exc:
                self._bot_peer_cache[0] = None
                last_err = exc
        elif last_err is None:
            last_err = "یوزرنیم ربات هنوز در دسترس نیست"

        # ۶) rollback کامل در صورت شکست هر دو مسیر
        await db.delete_whisper_by_token(token)
        err_msg = (
            humanize_inline_error(last_err)
            if isinstance(last_err, BaseException)
            else str(last_err or "خطا در ارسال پیام ناشناس")
        )
        await self._notify_owner(owner_tg, f"⚠️ ارسال پیام ناشناس انجام نشد: {err_msg}")
