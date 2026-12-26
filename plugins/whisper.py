"""
پلاگین نجوا (`.نجوا`, Phase 28):
  • جایگزین `.ناشناس` با پشتیبانی از ریپلای روی کاربر واقعی یا `@username` انتهایی (با اولویت مطلق `@username` روی ریپلای).
  • حذف فوری دستور خروجی `.نجوا` پیش از هر عملیات lookup، ذخیره DB یا ارسال برای جلوگیری از نشت متن محرمانه.
  • تحویل دوگانه: در گروه‌های دارای ربات ابتدا ارسال مستقیم توسط ربات با حفظ تاپیک فروم و ثبت `(chat_id, message_id)`؛
    در PV یا در صورت عدم عضویت ربات در گروه، ارسال از طریق inline (`wh:<public_key>`).
  • به‌روزرسانی لیست ۸ مخاطب اخیر فرستنده + اعلان پی‌وی به گیرنده پس از ارسال موفق.
  • کنترل دسترسی fail-closed تحت ویژگی `"whisper"`.
"""

from __future__ import annotations

import asyncio
import logging
import re

from telegram import LinkPreviewOptions, ReplyParameters
from telethon import events
from telethon.tl import types as tl_types

from bot.whisper_panel import (
    MAX_WHISPER_BODY_CHARS,
    build_whisper_card_from_row,
    send_whisper_pv_notification,
    strip_trailing_whisper_target,
)
from core import runtime
from core.error_messages import humanize_error, humanize_inline_error
from database import db
from plugins.base import BasePlugin, resolve_display_name

logger = logging.getLogger("plugin.whisper")

_CMD_RE = re.compile(r"^\.نجوا(?:\s+([\s\S]+))?$")
_INLINE_TIMEOUT_SECONDS = 10.0

_USAGE_HINT = (
    "💡 راهنمای دستور نجوا:\n"
    "• روی پیام کاربر ریپلای بزن و بفرست: .نجوا متن پیام\n"
    "• یا یوزرنیم را در انتهای پیام بگذار: .نجوا متن پیام @username"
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
    description = "ارسال نجوای محرمانه برای کاربر هدف"
    always_on = True

    async def start(self) -> None:
        self._owner_tg: int | None = None
        self._owner_name: str = ""
        self._owner_username: str | None = None
        self._bot_peer_cache: list = [None]
        self._add_handler(
            self._on_whisper_command,
            events.NewMessage(outgoing=True, pattern=_CMD_RE),
        )
        self.logger.info("loaded")

    async def _ensure_owner_info(self) -> tuple[int, str, str | None]:
        if self._owner_tg is not None:
            return self._owner_tg, self._owner_name, self._owner_username
        try:
            me = await self.client.get_me()
        except Exception:
            me = None
        if me is not None and getattr(me, "id", None):
            self._owner_tg = int(me.id)
            self._owner_name = _format_entity_label(me, "کاربر")
            self._owner_username = (getattr(me, "username", None) or "").strip().lstrip("@") or None
            return self._owner_tg, self._owner_name, self._owner_username
        u = await db.get_user_by_id(self.user_id)
        owner_tg = int((u or {}).get("telegram_id") or 0)
        owner_name = str((u or {}).get("first_name") or (u or {}).get("nickname") or "کاربر").strip() or "کاربر"
        self._owner_tg = owner_tg
        self._owner_name = owner_name[:64]
        self._owner_username = ((u or {}).get("username") or "").strip().lstrip("@") or None
        return self._owner_tg, self._owner_name, self._owner_username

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

        owner_tg, owner_name, owner_username = await self._ensure_owner_info()
        rest = (event.pattern_match.group(1) or "") if event.pattern_match else ""

        # ۱) بررسی اولیه @username انتهایی (اولویت قطعی بر ریپلای) و خواندن هدر تاپیک پیش از حذف پیام
        parsed_body, trailing_username = strip_trailing_whisper_target(rest)

        reply_to_id = getattr(event, "reply_to_msg_id", None)
        reply_to_hdr = getattr(getattr(event, "message", None), "reply_to", None)
        is_forum = bool(getattr(reply_to_hdr, "forum_topic", False))
        top_id = getattr(reply_to_hdr, "reply_to_top_id", None)
        is_topic_root_only = is_forum and top_id is None
        forum_thread_id = (top_id or reply_to_id) if is_forum else None

        reply_msg = None
        if trailing_username is None and getattr(event, "is_reply", False) and not is_topic_root_only:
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

        if not rest.strip():
            await self._notify_owner(owner_tg, _USAGE_HINT)
            return

        target_tg_id: int | None = None
        target_ent = None
        target_username: str | None = None
        target_name: str = "مخاطب"
        body: str = ""

        # ۳) استخراج گیرنده بر اساس اولویت: @username انتهایی > ریپلای > چت PV طرف مقابل
        if trailing_username is not None:
            if not parsed_body:
                await self._notify_owner(owner_tg, _USAGE_HINT)
                return
            try:
                target_ent = await self.client.get_entity(f"@{trailing_username}")
            except Exception as exc:
                await self._notify_owner(
                    owner_tg,
                    f"⚠️ {humanize_error(exc, context='یافتن گیرنده نجوا')}",
                )
                return
            if _is_non_user_entity(target_ent):
                await self._notify_owner(
                    owner_tg,
                    "⚠️ نجوا فقط برای کاربران واقعی قابل ارسال است (کانال، گروه و ادمین ناشناس پشتیبانی نمی‌شود).",
                )
                return
            if target_ent is not None and bool(getattr(target_ent, "deleted", False)):
                await self._notify_owner(owner_tg, "⚠️ ارسال نجوا به اکانت حذف‌شده ممکن نیست.")
                return
            if target_ent is not None and bool(getattr(target_ent, "bot", False)):
                await self._notify_owner(owner_tg, "⚠️ ارسال نجوا به ربات ممکن نیست.")
                return
            raw_eid = getattr(target_ent, "id", None)
            target_tg_id = int(raw_eid) if raw_eid is not None else None
            target_username = (getattr(target_ent, "username", None) or trailing_username).strip().lstrip("@") or None
            target_name = _format_entity_label(target_ent, f"@{target_username}" if target_username else "مخاطب")
            body = parsed_body
        elif reply_msg is not None:
            # تشخیص صریح پست کانال یا ادمین ناشناس
            msg_from_id = getattr(reply_msg, "from_id", None)
            if isinstance(msg_from_id, (tl_types.PeerChannel, tl_types.PeerChat)) or bool(getattr(reply_msg, "post", False)):
                await self._notify_owner(
                    owner_tg,
                    "⚠️ نجوا فقط برای کاربران واقعی قابل ارسال است (کانال، گروه و ادمین ناشناس پشتیبانی نمی‌شود).",
                )
                return

            r_sender_id = getattr(reply_msg, "sender_id", None)
            fwd_from = getattr(reply_msg, "fwd_from", None)
            if r_sender_id is not None and int(r_sender_id) == owner_tg and fwd_from is not None:
                from_id = getattr(fwd_from, "from_id", None)
                if isinstance(from_id, (tl_types.PeerChannel, tl_types.PeerChat)):
                    await self._notify_owner(
                        owner_tg,
                        "⚠️ نجوا فقط برای کاربران واقعی قابل ارسال است (کانال، گروه و ادمین ناشناس پشتیبانی نمی‌شود).",
                    )
                    return
                fwd_uid = getattr(from_id, "user_id", None)
                if fwd_uid is None:
                    await self._notify_owner(
                        owner_tg,
                        "⚠️ این پیام فورواردی حریم خصوصی دارد و گیرنده‌اش قابل تشخیص نیست؛ از @یوزرنیم در انتهای متن استفاده کن.",
                    )
                    return
                target_tg_id = int(fwd_uid)
                try:
                    target_ent = await self.client.get_entity(target_tg_id)
                except Exception:
                    target_ent = None
                fwd_name = (getattr(fwd_from, "from_name", None) or "").strip()
                target_name = _format_entity_label(target_ent, fwd_name or str(target_tg_id))
            else:
                try:
                    target_ent = await reply_msg.get_sender()
                except Exception:
                    target_ent = None
                if r_sender_id is not None:
                    target_tg_id = int(r_sender_id)
                elif target_ent is not None and getattr(target_ent, "id", None):
                    target_tg_id = int(target_ent.id)
                target_name = _format_entity_label(target_ent, str(target_tg_id or "مخاطب"))

            target_username = (getattr(target_ent, "username", None) or "").strip().lstrip("@") or None if target_ent is not None else None
            body = rest.strip()
        elif getattr(event, "is_private", False) and int(event.chat_id) > 0 and int(event.chat_id) != owner_tg:
            target_tg_id = int(event.chat_id)
            try:
                target_ent = await event.get_chat()
            except Exception:
                target_ent = None
            target_username = (getattr(target_ent, "username", None) or "").strip().lstrip("@") or None if target_ent is not None else None
            target_name = _format_entity_label(target_ent, str(target_tg_id))
            body = rest.strip()
        else:
            await self._notify_owner(owner_tg, _USAGE_HINT)
            return

        # ۴) اعتبارسنجی قطعی گیرنده انسانی و متن
        if target_tg_id is None or int(target_tg_id) <= 0 or _is_non_user_entity(target_ent):
            await self._notify_owner(
                owner_tg,
                "⚠️ نجوا فقط برای کاربران واقعی قابل ارسال است (کانال، گروه و ادمین ناشناس پشتیبانی نمی‌شود).",
            )
            return

        if target_ent is not None and bool(getattr(target_ent, "deleted", False)):
            await self._notify_owner(owner_tg, "⚠️ ارسال نجوا به اکانت حذف‌شده ممکن نیست.")
            return

        if target_ent is not None and bool(getattr(target_ent, "bot", False)):
            await self._notify_owner(owner_tg, "⚠️ ارسال نجوا به ربات ممکن نیست.")
            return

        if not body:
            await self._notify_owner(owner_tg, _USAGE_HINT)
            return

        if len(body) > MAX_WHISPER_BODY_CHARS:
            await self._notify_owner(
                owner_tg,
                f"⚠️ متن نجوا نباید بیشتر از {MAX_WHISPER_BODY_CHARS} کاراکتر باشد.",
            )
            return

        # ۵) ذخیره در دیتابیس و ارسال دوگانه
        whisper = await db.create_whisper_message(
            sender_user_id=self.user_id,
            sender_tg_id=owner_tg,
            sender_name=owner_name,
            sender_username=owner_username,
            target_tg_id=int(target_tg_id),
            target_label=target_name,
            target_username=target_username,
            target_name=target_name,
            body=body,
        )
        pk = whisper.public_key or whisper.token
        card_text, card_kb = build_whisper_card_from_row(whisper)

        last_err: Exception | str | None = None
        is_private = bool(getattr(event, "is_private", False))
        # اگر @username صریح بر ریپلای اولویت داشته باشد، پیام به پیام کاربر ریپلای شده نمی‌چسبد
        direct_reply_id = None if (is_topic_root_only or trailing_username is not None) else reply_to_id

        # مسیر الف: در گروه‌ها ابتدا ارسال مستقیم از طرف ربات (حفظ تاپیک فروم + ثبت chat_id/message_id)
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
                sent_msg = await runtime.bot.send_message(**send_kwargs)
                sent_cid = int(getattr(sent_msg, "chat_id", None) or event.chat_id)
                sent_mid = getattr(sent_msg, "message_id", None)
                if sent_mid is not None:
                    whisper = await db.set_whisper_message_coords(
                        pk,
                        chat_id=sent_cid,
                        message_id=int(sent_mid),
                    ) or whisper
                await db.upsert_whisper_recent_recipient(
                    owner_tg,
                    target_telegram_id=int(target_tg_id),
                    target_username=target_username,
                    target_name=target_name,
                )
                await send_whisper_pv_notification(runtime.bot, whisper)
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
                    self.client.inline_query(peer, f"wh:{pk}", entity=event.chat_id),
                    timeout=_INLINE_TIMEOUT_SECONDS,
                )
                if results:
                    await results[0].click(
                        event.chat_id,
                        reply_to=None if trailing_username is not None else reply_to_id,
                    )
                    await db.upsert_whisper_recent_recipient(
                        owner_tg,
                        target_telegram_id=int(target_tg_id),
                        target_username=target_username,
                        target_name=target_name,
                    )
                    await send_whisper_pv_notification(getattr(runtime, "bot", None), whisper)
                    return
                last_err = "نتیجه‌ای از ربات دریافت نشد"
            except Exception as exc:
                self._bot_peer_cache[0] = None
                last_err = exc
        elif last_err is None:
            last_err = "یوزرنیم ربات هنوز در دسترس نیست"

        # ۶) rollback کامل در صورت شکست هر دو مسیر
        await db.delete_whisper_by_token(pk)
        err_msg = (
            humanize_inline_error(last_err)
            if isinstance(last_err, BaseException)
            else str(last_err or "خطا در ارسال نجوا")
        )
        await self._notify_owner(owner_tg, f"⚠️ ارسال نجوا انجام نشد: {err_msg}")
