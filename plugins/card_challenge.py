"""
پلاگین چالش دوطرفه و رایگان کارت کاپلی/رفاقتی (`.کارت` / `.بلیط`, Phase 35–35F):
  • .کارت دعوت [کاپلی|رفاقتی]  — ارسال دعوت‌نامه اینلاین (با انتخاب حالت و تایید پارتنر)
  • .کارت وضعیت                  — وضعیت اختصاصی چالش فعلی با طرف مقابل (فقط همان جفت، دوطرفه)
  • .کارت لیست                   — تحویل خصوصی تمام چالش‌ها فقط به پی‌وی ربات `@selfer_pro_bot`
  • .کارت ریست                   — ریست امتیازها، استرایک‌ها و آرشیو (فقط سازنده، با حفظ لقب‌ها)
  • .کارت پایان [شناسه]          — بستن چالش (با شناسه، ریپلای یا تنها چالش فعال)
  • .کارت لقب ‹نام› / حذف       — تنظیم لقب سفارشی طرف مقابل (دوطرفه)
  • .بلیط [دلیل]                 — هدیه +۱ بلیط جایزه و +۱۰ امتیاز چالش (دوطرفه، کول‌داون ۶۰ث)
  • .کارت [یادداشت]              — ثبت کارت روی پیام ریپلای‌شده (دوطرفه)

قواعد ضدتداخل و حریم خصوصی (Phase 35F):
  • قانون تک‌مجری (Single-Executor): اگر فرستنده پیام ورودی خودش سلف‌بات متصل دارد، پیام ورودی
    بلافاصله و بی‌صدا نادیده گرفته می‌شود تا هرگز پاسخ/هشدار تکراری یا متقابل ارسال نشود.
  • دستورات مالک (`دعوت`، `لیست`، `ریست`، `پایان`) در حالت ورودی (`not event.out`) کاملاً بی‌صدا
    نادیده گرفته می‌شوند و در گروه‌ها نیز پاسخ ورودی فقط با ریپلای مستقیم به پیام خودم فعال است.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import html
import logging
import re
import time

from telegram import LinkPreviewOptions, ReplyParameters
from telethon import events
from telethon.errors import ChatSendInlineForbiddenError, ChatWriteForbiddenError
from telethon.tl import types as tl_types

from bot.card_challenge_panel import (
    build_card_challenge_guide_text,
    build_deduct_card_text,
    build_invite_card,
    build_open_panel_card,
    build_open_panel_lock_warning,
    build_private_challenges_list_message,
    build_single_challenge_status_text,
    build_ticket_reward_message,
    edit_open_panel_in_place,
    format_party_label,
    mode_meta,
)
from core import runtime
from core.error_messages import humanize_error
from database import db
from plugins.base import BasePlugin, resolve_display_name

logger = logging.getLogger("plugin.card_challenge")

_CMD_ALL_RE = re.compile(r"^\.(?:کارت|بلیط)(?:\s|$)")
_CARD_PREFIX_RE = re.compile(r"^\.کارت(?:\s+([\s\S]+))?$")
_TICKET_RE = re.compile(r"^\.بلیط(?:\s+([\s\S]*))?$")
_INVITE_RE = re.compile(r"^\.کارت\s+دعوت(?:\s+([\s\S]+))?$")
_LIST_RE = re.compile(r"^\.کارت\s+لیست(?:\s+.*)?$")
_END_RE = re.compile(r"^\.کارت\s+پایان(?:\s+([\s\S]+))?$")
_NICK_RE = re.compile(r"^\.کارت\s+(?:لقب|اسم)(?:\s+([\s\S]*))?$")
_RESET_RE = re.compile(r"^\.کارت\s+ریست(?:\s|$)")
_STATUS_RE = re.compile(r"^\.کارت\s+وضعیت(?:\s|$)")
_HELP_RE = re.compile(r"^\.کارت\s+راهنما(?:\s|$)")

_INLINE_TIMEOUT_SECONDS = 10.0
_DEDUPE_MAX = 512
_DEDUPE_TTL = 120.0
_PROCESSED_MSG_KEYS: OrderedDict[tuple, float] = OrderedDict()
_PAIR_LOCKS: OrderedDict[tuple[int, int], asyncio.Lock] = OrderedDict()
_MAX_LOCKS = 512

# رجیستری زنده کلاینت‌های متصل پلاگین (برای تشخیص قطعی دو سلف‌بات هم‌زمان)
_ACTIVE_SELFBOT_PLUGINS: dict[int, CardChallengePlugin] = {}


def is_active_selfbot_tg_id(tg_id: int | None) -> bool:
    """بررسی آیا `tg_id` هم‌اکنون دارای سلف‌بات متصل و فعال روی این سرور است."""
    if not tg_id or int(tg_id) <= 0:
        return False
    uid = int(tg_id)

    plug = _ACTIVE_SELFBOT_PLUGINS.get(uid)
    if plug is not None:
        cli = getattr(plug, "client", None)
        if cli is not None:
            is_conn = getattr(cli, "is_connected", None)
            if not callable(is_conn) or bool(is_conn()):
                return True

    try:
        db_uid = getattr(runtime, "selfbot_accounts", {}).get(uid)
        if db_uid is not None:
            from core import client_manager
            cli = client_manager.active_clients.get(int(db_uid))
            if cli is not None:
                is_conn = getattr(cli, "is_connected", None)
                if not callable(is_conn) or bool(is_conn()):
                    return True
    except Exception:
        pass
    return False


def _get_pair_lock(u1: int, u2: int) -> asyncio.Lock:
    a, b = int(u1), int(u2)
    key = (a, b) if a <= b else (b, a)
    if key in _PAIR_LOCKS:
        _PAIR_LOCKS.move_to_end(key)
        return _PAIR_LOCKS[key]
    while len(_PAIR_LOCKS) >= _MAX_LOCKS:
        _PAIR_LOCKS.popitem(last=False)
    lock = asyncio.Lock()
    _PAIR_LOCKS[key] = lock
    return lock


def _event_ts_bucket(event) -> int:
    dt = getattr(event, "date", None) or getattr(getattr(event, "message", None), "date", None)
    if dt is not None and hasattr(dt, "timestamp"):
        try:
            return int(dt.timestamp()) // 5
        except Exception:
            pass
    return int(time.time()) // 5


def _mark_card_event_seen(
    event,
    *,
    sender_id: int,
    peer_id: int,
    raw_text: str,
) -> bool:
    """ضدتکرار ایمن در گروه (`chat_id, msg_id`) و PV دوطرفه (`sender, peer, text, ts//5`)."""
    chat_id = int(getattr(event, "chat_id", 0) or 0)
    is_private = bool(getattr(event, "is_private", False)) and chat_id > 0
    msg_id = int(getattr(getattr(event, "message", None), "id", None) or getattr(event, "id", 0) or 0)

    if is_private:
        u1, u2 = (sender_id, peer_id) if sender_id <= peer_id else (peer_id, sender_id)
        norm_txt = " ".join(str(raw_text or "").split()).strip().lower()
        key: tuple = ("pv", int(u1), int(u2), int(sender_id), norm_txt, _event_ts_bucket(event))
    elif msg_id > 0:
        key = ("grp", chat_id, msg_id)
    else:
        return False

    now = time.monotonic()
    while _PROCESSED_MSG_KEYS:
        oldest_k, oldest_t = next(iter(_PROCESSED_MSG_KEYS.items()))
        if now - oldest_t > _DEDUPE_TTL or len(_PROCESSED_MSG_KEYS) >= _DEDUPE_MAX:
            _PROCESSED_MSG_KEYS.pop(oldest_k, None)
        else:
            break
    if key in _PROCESSED_MSG_KEYS:
        return True
    _PROCESSED_MSG_KEYS[key] = now
    return False


def _is_non_user_entity(ent) -> bool:
    if ent is None:
        return False
    if isinstance(ent, (tl_types.Channel, tl_types.Chat, tl_types.ChannelForbidden, tl_types.ChatForbidden)):
        return True
    if bool(getattr(ent, "broadcast", False) or getattr(ent, "megagroup", False) or hasattr(ent, "participants_count")):
        return True
    return False


def _entity_label(ent, fallback: str = "کاربر") -> str:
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


def extract_replied_preview(reply_msg) -> str:
    """استخراج خلاصه متن و برچسب رسانه از پیام ریپلای‌شده (حداکثر ۲۰۰ کاراکتر)."""
    if reply_msg is None:
        return ""
    media_label = ""
    if getattr(reply_msg, "sticker", None) is not None:
        media_label = "[استیکر]"
    elif getattr(reply_msg, "gif", None) is not None:
        media_label = "[گیف]"
    elif getattr(reply_msg, "voice", None) is not None:
        media_label = "[ویس]"
    elif getattr(reply_msg, "video_note", None) is not None or getattr(reply_msg, "video", None) is not None:
        media_label = "[ویدیو]"
    elif getattr(reply_msg, "photo", None) is not None:
        media_label = "[عکس]"
    elif getattr(reply_msg, "audio", None) is not None:
        media_label = "[آهنگ]"
    elif getattr(reply_msg, "document", None) is not None:
        media_label = "[فایل]"

    raw_body = (
        getattr(reply_msg, "raw_text", None)
        or getattr(reply_msg, "message", None)
        or getattr(reply_msg, "text", None)
        or ""
    )
    clean_body = " ".join(str(raw_body).split()).strip()
    if media_label and clean_body:
        combined = f"{media_label} {clean_body}"
    else:
        combined = media_label or clean_body
    return combined[:200]


def _normalize_digits(s: str) -> str:
    return (
        str(s or "")
        .translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
    )


class CardChallengePlugin(BasePlugin):
    name = "card_challenge"
    description = "چالش دوطرفه کارت کاپلی و رفاقتی"
    always_on = True

    async def start(self) -> None:
        self._owner_tg: int | None = None
        self._owner_name: str = ""
        self._bot_peer_cache: list = [None]
        await self._ensure_owner_info()
        self._add_handler(
            self._on_outgoing_card_cmd,
            events.NewMessage(outgoing=True, pattern=_CMD_ALL_RE),
        )
        self._add_handler(
            self._on_incoming_card_cmd,
            events.NewMessage(incoming=True, pattern=_CMD_ALL_RE),
        )
        self.logger.info("loaded")

    async def stop(self) -> None:
        if self._owner_tg and _ACTIVE_SELFBOT_PLUGINS.get(int(self._owner_tg)) is self:
            _ACTIVE_SELFBOT_PLUGINS.pop(int(self._owner_tg), None)
        await super().stop()

    async def _ensure_owner_info(self) -> tuple[int, str]:
        if self._owner_tg is not None and self._owner_tg > 0:
            _ACTIVE_SELFBOT_PLUGINS[int(self._owner_tg)] = self
            return self._owner_tg, self._owner_name
        try:
            me = await self.client.get_me()
        except Exception:
            me = None
        if me is not None and getattr(me, "id", None):
            self._owner_tg = int(me.id)
            self._owner_name = _entity_label(me, "کاربر")
            _ACTIVE_SELFBOT_PLUGINS[self._owner_tg] = self
            return self._owner_tg, self._owner_name
        u = await db.get_user_by_db_id(self.user_id)
        tg_id = int((u or {}).get("telegram_id") or 0)
        name = str((u or {}).get("first_name") or (u or {}).get("nickname") or "کاربر").strip() or "کاربر"
        self._owner_tg = tg_id
        self._owner_name = name[:64]
        if tg_id > 0:
            _ACTIVE_SELFBOT_PLUGINS[tg_id] = self
        return self._owner_tg, self._owner_name

    async def _get_bot_peer(self):
        if self._bot_peer_cache[0] is not None:
            return self._bot_peer_cache[0]
        uname = (getattr(runtime, "bot_username", None) or "").strip().lstrip("@")
        if not uname:
            return None
        try:
            peer = await self.client.get_input_entity(uname)
            self._bot_peer_cache[0] = peer
            return peer
        except Exception:
            return None

    async def _reply_or_edit(self, event, text: str, *, delete_cmd: bool = False) -> None:
        if getattr(event, "out", False) and not delete_cmd:
            try:
                await event.edit(text, parse_mode="html")
                return
            except Exception:
                pass
        try:
            await event.reply(text, parse_mode="html")
        except Exception:
            try:
                await self.client.send_message(event.chat_id, text, parse_mode="html")
            except Exception:
                pass

    async def _delete_outgoing_safely(self, event) -> None:
        if not getattr(event, "out", False):
            return
        try:
            await event.delete()
        except Exception:
            pass

    async def _send_inline_or_fallback(
        self,
        event,
        *,
        inline_query_text: str,
        fallback_html: str,
        fallback_kb=None,
        reply_to_id: int | None = None,
        delete_outgoing: bool = True,
    ) -> dict:
        """ارسال کارت اینلاین با فال‌بک ارسال ربات مستقیم و سپس HTML متنی ساده."""
        chat_id = int(event.chat_id)
        peer = await self._get_bot_peer()
        if peer is not None:
            try:
                results = await asyncio.wait_for(
                    self.client.inline_query(peer, inline_query_text, entity=chat_id),
                    timeout=_INLINE_TIMEOUT_SECONDS,
                )
                if results:
                    click_kwargs: dict = {}
                    if reply_to_id is not None:
                        click_kwargs["reply_to"] = int(reply_to_id)
                    await results[0].click(chat_id, **click_kwargs)
                    if delete_outgoing:
                        await self._delete_outgoing_safely(event)
                    return {"via": "inline"}
            except (ChatSendInlineForbiddenError, ChatWriteForbiddenError):
                pass
            except Exception as exc:
                logger.debug("card inline send skipped (%s): %s", type(exc).__name__, exc)

        # فال‌بک ۱: ارسال مستقیم از طرف ربات کنترلی در گروه (اگر ربات عضو گروه باشد)
        bot_obj = getattr(runtime, "bot", None)
        if not getattr(event, "is_private", False) and bot_obj is not None:
            try:
                kwargs: dict = {
                    "chat_id": chat_id,
                    "text": fallback_html,
                    "parse_mode": "HTML",
                    "link_preview_options": LinkPreviewOptions(is_disabled=True),
                }
                if fallback_kb is not None:
                    kwargs["reply_markup"] = fallback_kb
                if reply_to_id is not None:
                    kwargs["reply_parameters"] = ReplyParameters(
                        message_id=int(reply_to_id),
                        allow_sending_without_reply=True,
                    )
                sent = await bot_obj.send_message(**kwargs)
                if delete_outgoing:
                    await self._delete_outgoing_safely(event)
                return {"via": "bot", "chat_id": chat_id, "msg_id": int(sent.message_id)}
            except Exception:
                pass

        # فال‌بک ۲: پیام HTML ساده بدون دکمه در چت (برای چت‌هایی با محدودیت اینلاین/ربات)
        try:
            sent_plain = await self.client.send_message(
                chat_id,
                fallback_html,
                parse_mode="html",
                reply_to=reply_to_id,
            )
            if delete_outgoing:
                await self._delete_outgoing_safely(event)
            return {"via": "plain", "chat_id": chat_id, "msg_id": int(getattr(sent_plain, "id", 0) or 0)}
        except Exception as exc:
            logger.debug("card plain fallback failed: %s", humanize_error(exc))
            return {"via": "failed"}

    async def _on_outgoing_card_cmd(self, event) -> None:
        if not getattr(event, "out", False):
            return
        raw = (getattr(event, "raw_text", None) or getattr(event, "text", None) or "").strip()
        if not (raw.startswith(".کارت") or raw.startswith(".بلیط")):
            return

        owner_tg, owner_name = await self._ensure_owner_info()
        if owner_tg <= 0:
            return

        if _TICKET_RE.match(raw):
            await self._handle_ticket(event, raw, owner_tg, owner_name, outgoing=True)
            return

        # ۱) مسیریابی دقیق زیردستورها پیش از دستور عمومی `.کارت`
        if _INVITE_RE.match(raw):
            await self._handle_invite(event, raw, owner_tg, owner_name)
            return
        if _LIST_RE.match(raw):
            await self._handle_list(event, owner_tg)
            return
        if _END_RE.match(raw):
            await self._handle_end(event, raw, owner_tg)
            return
        if _NICK_RE.match(raw):
            await self._handle_nickname(event, raw, owner_tg, owner_name, outgoing=True)
            return
        if _RESET_RE.match(raw):
            await self._handle_reset(event, raw, owner_tg, owner_name)
            return
        if _STATUS_RE.match(raw):
            await self._handle_status(event, raw, owner_tg, owner_name, outgoing=True)
            return
        if _HELP_RE.match(raw):
            await self._handle_help(event, raw, owner_tg, outgoing=True)
            return

        m = _CARD_PREFIX_RE.match(raw)
        note = (m.group(1) or "").strip() if m else ""
        await self._handle_strike(event, raw, owner_tg, owner_name, note=note, outgoing=True)

    async def _on_incoming_card_cmd(self, event) -> None:
        if getattr(event, "out", False):
            return
        raw = (getattr(event, "raw_text", None) or getattr(event, "text", None) or "").strip()
        if not (raw.startswith(".کارت") or raw.startswith(".بلیط")):
            return

        # قانون تک‌مجری (Single-Executor): اگر فرستنده خودش سلف‌بات فعال دارد، بی‌صدا رد شود
        sender_id = getattr(event, "sender_id", None)
        sender_ent = None
        if sender_id is None:
            try:
                sender_ent = await event.get_sender()
                sender_id = getattr(sender_ent, "id", None)
            except Exception:
                sender_id = None
        if not sender_id or int(sender_id) <= 0:
            return
        sender_id = int(sender_id)
        if is_active_selfbot_tg_id(sender_id):
            return

        owner_tg, owner_name = await self._ensure_owner_info()
        if owner_tg <= 0 or sender_id == int(owner_tg):
            return

        # دستورات انحصاری مالک در حالت ورودی کاملاً بی‌صدا نادیده گرفته می‌شوند
        if (
            _INVITE_RE.match(raw)
            or _LIST_RE.match(raw)
            or _END_RE.match(raw)
            or _RESET_RE.match(raw)
        ):
            return

        if _TICKET_RE.match(raw):
            await self._handle_ticket(event, raw, owner_tg, owner_name, outgoing=False)
            return
        if _NICK_RE.match(raw):
            await self._handle_nickname(event, raw, owner_tg, owner_name, outgoing=False)
            return
        if _STATUS_RE.match(raw):
            await self._handle_status(event, raw, owner_tg, owner_name, outgoing=False)
            return
        if _HELP_RE.match(raw):
            await self._handle_help(event, raw, owner_tg, outgoing=False)
            return

        if not getattr(event, "is_reply", False):
            return

        m = _CARD_PREFIX_RE.match(raw)
        note = (m.group(1) or "").strip() if m else ""
        await self._handle_strike(event, raw, owner_tg, owner_name, note=note, outgoing=False)

    async def _handle_invite(self, event, raw: str, owner_tg: int, owner_name: str) -> None:
        m = _INVITE_RE.match(raw)
        arg_txt = (m.group(1) or "").strip() if m else ""
        mode = "couple"
        tokens = arg_txt.split()
        target_username: str | None = None
        for tok in tokens:
            if tok in ("کاپلی", "عاشقانه"):
                mode = "couple"
            elif tok in ("رفاقتی", "دوستانه"):
                mode = "friend"
            elif tok.startswith("@") and len(tok) >= 5:
                target_username = tok.lstrip("@")

        target_ent = None
        target_id: int | None = None
        reply_to_id: int | None = None

        if target_username:
            try:
                target_ent = await self.client.get_entity(target_username)
                target_id = getattr(target_ent, "id", None)
            except Exception:
                target_ent = None
        elif getattr(event, "is_reply", False):
            try:
                rmsg = await event.get_reply_message()
            except Exception:
                rmsg = None
            if rmsg is not None:
                reply_to_id = getattr(rmsg, "id", None)
                try:
                    target_ent = await rmsg.get_sender()
                except Exception:
                    target_ent = None
                target_id = getattr(rmsg, "sender_id", None) or getattr(target_ent, "id", None)
        elif getattr(event, "is_private", False) and int(event.chat_id) > 0 and int(event.chat_id) != owner_tg:
            target_id = int(event.chat_id)
            try:
                target_ent = await event.get_chat()
            except Exception:
                target_ent = None
        else:
            await self._reply_or_edit(
                event,
                "💡 برای ارسال دعوت‌نامه، روی پیام طرف مقابل ریپلای بزن و بفرست:\n"
                "<code>.کارت دعوت</code> یا <code>.کارت دعوت رفاقتی</code>",
            )
            return

        if target_id is None or int(target_id) <= 0 or _is_non_user_entity(target_ent):
            await self._reply_or_edit(
                event,
                "⚠️ دعوت چالش فقط برای کاربران واقعی قابل ارسال است (کانال/گروه/ادمین ناشناس مجاز نیست).",
            )
            return
        if target_ent is not None and bool(getattr(target_ent, "bot", False)):
            await self._reply_or_edit(event, "⚠️ نمی‌تونی ربات را به چالش کارت دعوت کنی.")
            return
        if target_ent is not None and bool(getattr(target_ent, "deleted", False)):
            await self._reply_or_edit(event, "⚠️ اکانت مقابل حذف شده است.")
            return

        target_id = int(target_id)
        partner_name = _entity_label(target_ent, f"کاربر {target_id}")
        res = await db.create_or_reinvite_card_challenge(
            owner_tg,
            target_id,
            owner_name=owner_name,
            partner_name=partner_name,
            mode=mode,
        )
        if not res.get("ok"):
            err = res.get("error")
            if err == "self_invite":
                await self._reply_or_edit(event, "⚠️ نمی‌تونی خودت رو به چالش کارت دعوت کنی!")
                return
            if err == "max_challenges":
                await self._reply_or_edit(
                    event,
                    "⚠️ سقف ۵ چالش فعال یا در انتظار پُر شده! ابتدا یکی را با <code>.کارت پایان</code> ببند.",
                )
                return
            if err == "already_exists":
                ex = res.get("challenge") or {}
                st_txt = "فعال" if ex.get("status") == "active" else "در انتظار تایید"
                await self._reply_or_edit(
                    event,
                    f"⚠️ با این کاربر از قبل چالش <b>{st_txt}</b> داری (شناسه: <code>{ex.get('id')}</code>).",
                )
                return
            if err == "reverse_exists":
                ex = res.get("challenge") or {}
                await self._reply_or_edit(
                    event,
                    f"⚠️ این کاربر قبلاً با تو چالش ثبت کرده (شناسه: <code>{ex.get('id')}</code>).",
                )
                return
            await self._reply_or_edit(event, "⚠️ امکان ساخت دعوت‌نامه وجود نداشت.")
            return

        ch = res["challenge"]
        cid = int(ch["id"])
        fallback_text, fallback_kb = build_invite_card(ch)
        if getattr(event, "is_private", False):
            peer = await self._get_bot_peer()
            if peer is None:
                await self._reply_or_edit(
                    event,
                    "❌ برای ارسال دعوت‌نامه دکمه‌دار در این چت، ربات کنترلی در دسترس نیست.",
                )
                return
        sent_res = await self._send_inline_or_fallback(
            event,
            inline_query_text=f"card:inv:{cid}",
            fallback_html=fallback_text,
            fallback_kb=fallback_kb,
            reply_to_id=reply_to_id,
            delete_outgoing=True,
        )
        if sent_res.get("via") == "plain":
            await self.client.send_message(
                event.chat_id,
                "💡 ارسال کارت شیشه‌ای در این چت محدود است؛ برای قبول دعوت از طریق گروهی که اینلاین آزاد است بفرستید.",
                parse_mode="html",
            )

    async def _handle_list(self, event, owner_tg: int) -> None:
        """ارسال خصوصی فهرست تمام چالش‌های کاربر منحصراً به پی‌وی ربات کنترلی."""
        raw_cid = getattr(event, "chat_id", None)
        in_saved = (raw_cid == "me") or (raw_cid is not None and int(raw_cid) == int(owner_tg))
        if not in_saved:
            await self._delete_outgoing_safely(event)

        rows = await db.list_user_card_challenges(owner_tg)
        list_text, list_kb = build_private_challenges_list_message(owner_tg, rows)
        delivered = await runtime.notify_user(owner_tg, list_text, reply_markup=list_kb)

        if in_saved:
            if delivered:
                await self._reply_or_edit(
                    event,
                    "✅ فهرست خصوصی چالش‌های شما به پی‌وی @selfer_pro_bot ارسال شد.",
                )
            else:
                await self._reply_or_edit(
                    event,
                    "⚠️ ابتدا ربات @selfer_pro_bot را استارت (/start) کنید تا لیست خصوصی برایتان ارسال شود.",
                )
            return

        if not delivered:
            logger.warning("card_challenge list Bot PV delivery failed user_tg=%s", owner_tg)

    async def _resolve_pair_participants(
        self,
        event,
        owner_tg: int,
        owner_name: str,
        *,
        outgoing: bool,
        group_usage_hint: str,
    ) -> tuple[int, int, str, str] | None:
        """تشخیص ایمن فرستنده و مخاطب (شخص واقعی) در دستورات دوطرفه چالش."""
        raw_cid = getattr(event, "chat_id", None)
        in_saved = (raw_cid == "me") or (raw_cid is not None and int(raw_cid) == int(owner_tg))
        is_private = bool(getattr(event, "is_private", False))
        is_reply = bool(getattr(event, "is_reply", False))

        if outgoing:
            actor_id = int(owner_tg)
            actor_name = owner_name
            target_id: int | None = None
            target_ent = None
            if is_reply:
                try:
                    rmsg = await event.get_reply_message()
                except Exception:
                    rmsg = None
                if rmsg is not None:
                    try:
                        target_ent = await rmsg.get_sender()
                    except Exception:
                        target_ent = None
                    target_id = getattr(rmsg, "sender_id", None) or getattr(target_ent, "id", None)
            elif is_private and not in_saved and raw_cid is not None and int(raw_cid) > 0:
                target_id = int(raw_cid)
                try:
                    target_ent = await event.get_chat()
                except Exception:
                    target_ent = None
            else:
                await self._reply_or_edit(event, group_usage_hint)
                return None

            if (
                target_id is None
                or int(target_id) <= 0
                or int(target_id) == actor_id
                or _is_non_user_entity(target_ent)
                or (target_ent is not None and (bool(getattr(target_ent, "bot", False)) or bool(getattr(target_ent, "deleted", False))))
            ):
                if is_reply or in_saved:
                    await self._reply_or_edit(event, group_usage_hint)
                return None

            target_id = int(target_id)
            target_name = _entity_label(target_ent, f"کاربر {target_id}")
            return actor_id, target_id, actor_name, target_name

        # incoming: فقط برای کاربر غیردارای سلف‌بات و در گروه فقط با ریپلای روی پیام خودم
        sender_ent = None
        try:
            sender_ent = await event.get_sender()
        except Exception:
            sender_ent = None
        sender_id = getattr(event, "sender_id", None) or getattr(sender_ent, "id", None)
        if not sender_id or int(sender_id) <= 0 or int(sender_id) == int(owner_tg):
            return None
        if is_active_selfbot_tg_id(int(sender_id)):
            return None
        if sender_ent is not None and (
            bool(getattr(sender_ent, "bot", False))
            or bool(getattr(sender_ent, "deleted", False))
            or _is_non_user_entity(sender_ent)
        ):
            return None

        if is_reply:
            try:
                rmsg = await event.get_reply_message()
            except Exception:
                rmsg = None
            if rmsg is None:
                return None
            r_id = getattr(rmsg, "sender_id", None)
            if r_id is None:
                try:
                    r_ent = await rmsg.get_sender()
                    r_id = getattr(r_ent, "id", None)
                except Exception:
                    r_id = None
            if r_id is None or int(r_id) != int(owner_tg):
                return None
        elif not is_private:
            return None

        actor_id = int(sender_id)
        actor_name = _entity_label(sender_ent, f"کاربر {actor_id}")
        return actor_id, int(owner_tg), actor_name, owner_name

    async def _handle_nickname(
        self,
        event,
        raw: str,
        owner_tg: int,
        owner_name: str,
        *,
        outgoing: bool,
    ) -> None:
        m = _NICK_RE.match(raw)
        arg = (m.group(1) or "").strip() if m else ""
        if not arg:
            if outgoing:
                await self._reply_or_edit(
                    event,
                    "💡 برای تنظیم لقب طرف مقابل: <code>.کارت لقب پیشی کوچولو</code>\n"
                    "برای بازگردانی به حالت پیش‌فرض: <code>.کارت لقب حذف</code>",
                )
            return

        resolved = await self._resolve_pair_participants(
            event,
            owner_tg,
            owner_name,
            outgoing=outgoing,
            group_usage_hint="💡 در گروه روی پیام طرف مقابل ریپلای بزن و بفرست: <code>.کارت لقب نام</code>",
        )
        if resolved is None:
            return
        setter_id, target_id, _, _ = resolved

        async with _get_pair_lock(setter_id, target_id):
            if _mark_card_event_seen(event, sender_id=setter_id, peer_id=target_id, raw_text=raw):
                return
            ch = await db.get_active_card_challenge_between(setter_id, target_id)
            if ch is None:
                if outgoing:
                    await self._reply_or_edit(event, "💡 با این کاربر هنوز چالش فعالی نداری.")
                return
            is_clear = arg in ("حذف", "پاک")
            nick_val = None if is_clear else arg
            res = await db.set_card_challenge_nickname(int(ch["id"]), setter_id, nick_val)

        if not res.get("ok"):
            if res.get("error") == "empty_nickname" and outgoing:
                await self._reply_or_edit(event, "⚠️ لقب انتخاب‌شده معتبر نیست.")
            return

        updated = res["challenge"]
        label = format_party_label(updated, target_id)
        if nick_val is None:
            await self._reply_or_edit(
                event,
                f"🗑 لقب سفارشی حذف شد و از الان با عنوان «{label}» نمایش داده می‌شود.",
            )
        else:
            await self._reply_or_edit(
                event,
                f"✅ لقب جدید ثبت شد: {label}",
            )

    async def _handle_ticket(
        self,
        event,
        raw: str,
        owner_tg: int,
        owner_name: str,
        *,
        outgoing: bool,
    ) -> None:
        m = _TICKET_RE.match(raw)
        reason = (m.group(1) or "").strip() if m else ""

        resolved = await self._resolve_pair_participants(
            event,
            owner_tg,
            owner_name,
            outgoing=outgoing,
            group_usage_hint="💡 برای دادن بلیط جایزه در گروه، روی پیام طرف مقابل ریپلای بزن و بفرست: <code>.بلیط [دلیل]</code>",
        )
        if resolved is None:
            return
        giver_id, recipient_id, giver_name, recipient_name = resolved

        async with _get_pair_lock(giver_id, recipient_id):
            if _mark_card_event_seen(event, sender_id=giver_id, peer_id=recipient_id, raw_text=raw):
                return
            ch = await db.get_active_card_challenge_between(giver_id, recipient_id)
            if ch is None:
                if outgoing:
                    await self._reply_or_edit(
                        event,
                        "💡 با این کاربر هنوز چالش فعالی نداری. برای شروع روی پیامش ریپلای بزن و بفرست:\n"
                        "<code>.کارت دعوت</code>",
                    )
                return
            res = await db.grant_card_challenge_ticket(
                int(ch["id"]),
                giver_id,
                recipient_id,
                reason=reason,
                giver_name=giver_name,
                recipient_name=recipient_name,
            )

        if not res.get("ok"):
            if res.get("error") == "cooldown":
                rem = int(res.get("remaining_seconds") or 1)
                await self._reply_or_edit(
                    event,
                    f"⏳ لطفاً {rem} ثانیه دیگه صبر کن و بعد بلیط بعدی رو بفرست.",
                )
            return

        msg = build_ticket_reward_message(
            res["challenge"],
            recipient_id,
            res["new_balance"],
            reason=res.get("reason", ""),
        )
        await self._reply_or_edit(event, msg)

    async def _handle_status(
        self,
        event,
        raw: str,
        owner_tg: int,
        owner_name: str,
        *,
        outgoing: bool,
    ) -> None:
        """نمایش وضعیت دقیق فقط یک چالش بدون افشای سایر چالش‌ها."""
        resolved = await self._resolve_pair_participants(
            event,
            owner_tg,
            owner_name,
            outgoing=outgoing,
            group_usage_hint="⚠️ برای دیدن وضعیت چالش، باید روی پیام طرف مقابل ریپلای کنی یا این دستور رو توی پی‌وی خودش بفرستی.",
        )
        if resolved is None:
            return
        actor_id, target_id, _, _ = resolved

        async with _get_pair_lock(actor_id, target_id):
            if _mark_card_event_seen(event, sender_id=actor_id, peer_id=target_id, raw_text=raw):
                return
            ch = await db.get_current_card_challenge_between(actor_id, target_id)
            if ch is None:
                if outgoing:
                    await self._reply_or_edit(event, "❌ چالش فعالی با این کاربر نداری.")
                return
            quotes, _ = await db.list_card_challenge_quotes(int(ch["id"]), limit=10, offset=0)

        txt = build_single_challenge_status_text(ch, viewer_id=actor_id, quotes=quotes)
        await self._reply_or_edit(event, txt)

    async def _handle_reset(
        self,
        event,
        raw: str,
        owner_tg: int,
        owner_name: str,
    ) -> None:
        """ریست چالش صرفاً در حالت خروجی (`outgoing=True`) و فقط توسط سازنده."""
        resolved = await self._resolve_pair_participants(
            event,
            owner_tg,
            owner_name,
            outgoing=True,
            group_usage_hint="💡 برای ریست چالش در گروه، روی پیام طرف مقابل ریپلای بزن و بفرست: <code>.کارت ریست</code>",
        )
        if resolved is None:
            return
        actor_id, target_id, _, _ = resolved

        async with _get_pair_lock(actor_id, target_id):
            if _mark_card_event_seen(event, sender_id=actor_id, peer_id=target_id, raw_text=raw):
                return
            ch = await db.get_active_card_challenge_between(actor_id, target_id)
            if ch is None:
                await self._reply_or_edit(event, "💡 با این کاربر چالش فعالی نداری.")
                return
            if int(actor_id) != int(ch["owner_id"]):
                await self._reply_or_edit(
                    event,
                    "⛔ ریست چالش فقط توسط سازنده‌ی چالش امکان‌پذیر است!",
                )
                return
            res = await db.reset_card_challenge(int(ch["id"]), actor_id)

        if not res.get("ok"):
            await self._reply_or_edit(event, "⚠️ ریست چالش ممکن نبود.")
            return

        partner_label = format_party_label(res["challenge"], target_id)
        await self._reply_or_edit(
            event,
            f"🔄 چالش با {partner_label} ریست شد (بلیط‌ها، استرایک‌ها، پنل باز و آرشیو پاک شدند؛ لقب‌ها حفظ شدند).",
        )

    async def _handle_help(self, event, raw: str, owner_tg: int, *, outgoing: bool) -> None:
        if outgoing:
            chat_id = int(getattr(event, "chat_id", 0) or 0)
            peer_id = chat_id if (bool(getattr(event, "is_private", False)) and chat_id > 0 and chat_id != owner_tg) else owner_tg
            if _mark_card_event_seen(event, sender_id=owner_tg, peer_id=peer_id, raw_text=raw):
                return
            await self._reply_or_edit(event, build_card_challenge_guide_text())
            return

        # incoming از طرف کاربر غیردارای سلف‌بات: در گروه فقط با ریپلای روی پیام خودم، در PV آزاد
        is_private = bool(getattr(event, "is_private", False))
        is_reply = bool(getattr(event, "is_reply", False))
        sender_ent = None
        try:
            sender_ent = await event.get_sender()
        except Exception:
            sender_ent = None
        sender_id = getattr(event, "sender_id", None) or getattr(sender_ent, "id", None)
        if not sender_id or int(sender_id) <= 0 or int(sender_id) == int(owner_tg):
            return
        sender_id = int(sender_id)
        if is_active_selfbot_tg_id(sender_id):
            return
        if sender_ent is not None and (
            bool(getattr(sender_ent, "bot", False))
            or bool(getattr(sender_ent, "deleted", False))
            or _is_non_user_entity(sender_ent)
        ):
            return
        if is_reply:
            try:
                rmsg = await event.get_reply_message()
            except Exception:
                rmsg = None
            r_id = getattr(rmsg, "sender_id", None)
            if r_id is None and rmsg is not None:
                try:
                    r_ent = await rmsg.get_sender()
                    r_id = getattr(r_ent, "id", None)
                except Exception:
                    r_id = None
            if r_id is None or int(r_id) != int(owner_tg):
                return
        elif not is_private:
            return

        if _mark_card_event_seen(event, sender_id=sender_id, peer_id=owner_tg, raw_text=raw):
            return
        await self._reply_or_edit(event, build_card_challenge_guide_text())

    async def _handle_end(self, event, raw: str, owner_tg: int) -> None:
        m = _END_RE.match(raw)
        arg = _normalize_digits((m.group(1) or "").strip() if m else "")
        cid: int | None = None

        if arg.isdigit():
            cid = int(arg)
        elif getattr(event, "is_reply", False):
            try:
                rmsg = await event.get_reply_message()
            except Exception:
                rmsg = None
            target_id = getattr(rmsg, "sender_id", None)
            if target_id is None and rmsg is not None:
                try:
                    s_ent = await rmsg.get_sender()
                    target_id = getattr(s_ent, "id", None)
                except Exception:
                    target_id = None
            if target_id:
                rows = await db.list_user_card_challenges(owner_tg)
                for row in rows:
                    if {int(row["owner_id"]), int(row["partner_id"])} == {int(owner_tg), int(target_id)}:
                        cid = int(row["id"])
                        break
        elif bool(getattr(event, "is_private", False)) and int(getattr(event, "chat_id", 0) or 0) > 0 and int(event.chat_id) != int(owner_tg):
            rows = await db.list_user_card_challenges(owner_tg)
            for row in rows:
                if {int(row["owner_id"]), int(row["partner_id"])} == {int(owner_tg), int(event.chat_id)}:
                    cid = int(row["id"])
                    break
        else:
            rows = await db.list_user_card_challenges(owner_tg)
            if len(rows) == 1:
                cid = int(rows[0]["id"])
            elif len(rows) > 1:
                ids_txt = "، ".join(f"<code>{r['id']}</code>" for r in rows)
                await self._reply_or_edit(
                    event,
                    f"⚠️ چند چالش فعال/در انتظار داری ({ids_txt}). لطفاً بنویس: <code>.کارت پایان شناسه</code>",
                )
                return

        if cid is None:
            await self._reply_or_edit(event, "⚠️ چالش فعالی برای بستن پیدا نشد.")
            return

        res = await db.end_card_challenge(cid, owner_tg)
        if not res.get("ok"):
            await self._reply_or_edit(event, "⚠️ چالش با این شناسه پیدا نشد یا قبلاً بسته شده است.")
            return
        ch = res["challenge"]
        m_emoji, m_label = mode_meta(ch.get("mode"))
        await self._reply_or_edit(
            event,
            f"🏁 چالش <code>#{cid}</code> ({m_emoji} {m_label}) با موفقیت به پایان رسید.",
        )

    async def _handle_strike(
        self,
        event,
        raw: str,
        owner_tg: int,
        owner_name: str,
        *,
        note: str,
        outgoing: bool,
    ) -> None:
        if not getattr(event, "is_reply", False):
            if outgoing:
                await self._reply_or_edit(
                    event,
                    "💡 برای ثبت کارت، روی پیام مخاطبت ریپلای بزن و بفرست:\n"
                    "<code>.کارت</code> یا <code>.کارت یادداشت دلخواه</code>",
                )
            return

        try:
            rmsg = await event.get_reply_message()
        except Exception:
            rmsg = None
        if rmsg is None:
            return

        offender_ent = None
        try:
            offender_ent = await rmsg.get_sender()
        except Exception:
            offender_ent = None
        offender_id = getattr(rmsg, "sender_id", None) or getattr(offender_ent, "id", None)
        if not offender_id or int(offender_id) <= 0 or _is_non_user_entity(offender_ent):
            return
        offender_id = int(offender_id)

        if outgoing:
            giver_id = int(owner_tg)
            giver_name = owner_name
        else:
            if offender_id != int(owner_tg):
                return
            sender_ent = None
            try:
                sender_ent = await event.get_sender()
            except Exception:
                sender_ent = None
            sender_id = getattr(event, "sender_id", None) or getattr(sender_ent, "id", None)
            if not sender_id or int(sender_id) <= 0 or int(sender_id) == int(owner_tg):
                return
            if is_active_selfbot_tg_id(int(sender_id)):
                return
            if sender_ent is not None and (
                bool(getattr(sender_ent, "bot", False))
                or bool(getattr(sender_ent, "deleted", False))
                or _is_non_user_entity(sender_ent)
            ):
                return
            giver_id = int(sender_id)
            giver_name = _entity_label(sender_ent, f"کاربر {giver_id}")

        if giver_id == offender_id:
            if outgoing:
                await self._reply_or_edit(event, "⚠️ نمی‌تونی به خودت کارت بدی!")
            return

        offender_name = _entity_label(
            offender_ent, owner_name if offender_id == owner_tg else f"کاربر {offender_id}"
        )
        chat_id = int(event.chat_id)

        async with _get_pair_lock(giver_id, offender_id):
            if _mark_card_event_seen(event, sender_id=giver_id, peer_id=offender_id, raw_text=raw):
                return

            ch_pre = await db.get_active_card_challenge_between(giver_id, offender_id)
            if ch_pre is None:
                if outgoing:
                    await self._reply_or_edit(
                        event,
                        "💡 با این کاربر هنوز چالش فعالی نداری. برای شروع روی پیامش ریپلای بزن و بفرست:\n"
                        "<code>.کارت دعوت</code>",
                    )
                return

            cid = int(ch_pre["id"])
            replied_text = extract_replied_preview(rmsg)
            res = await db.apply_card_challenge_strike(
                cid,
                giver_id,
                offender_id,
                note=note,
                replied_text=replied_text,
                giver_name=giver_name,
                offender_name=offender_name,
            )

        if not res.get("ok"):
            err = res.get("error")
            ch_err = res.get("challenge") or ch_pre
            if err == "open_panel_locked":
                await self._reply_or_edit(
                    event,
                    build_open_panel_lock_warning(
                        ch_err, ch_err.get("open_panel_victim_id") or offender_id
                    ),
                )
                return
            if err == "cooldown":
                rem = int(res.get("remaining_seconds") or 1)
                await self._reply_or_edit(
                    event,
                    f"⏳ لطفاً {rem} ثانیه دیگه صبر کن و بعد کارت بعدی رو بفرست.",
                )
                return
            return

        ch = res["challenge"]
        quote = res["quote"]
        action = res["action"]
        reply_to_id = getattr(rmsg, "id", None)

        if action == "deduct_ticket":
            txt = build_deduct_card_text(ch, quote, giver_id=giver_id, offender_id=offender_id)
            if outgoing:
                await self._delete_outgoing_safely(event)
            try:
                await self.client.send_message(
                    chat_id,
                    txt,
                    parse_mode="html",
                    reply_to=reply_to_id,
                )
            except Exception as exc:
                logger.debug("card deduct send failed: %s", humanize_error(exc))
            return

        if action == "update_panel":
            bot_obj = getattr(runtime, "bot", None)
            edited = False
            if bot_obj is not None:
                try:
                    edited = await edit_open_panel_in_place(bot_obj, ch, quote)
                except Exception as exc:
                    logger.debug("card update_panel edit failed: %s", exc)
            if edited:
                if outgoing:
                    await self._delete_outgoing_safely(event)
                strike_lv = int(res.get("strike_level") or 1)
                try:
                    await self.client.send_message(
                        chat_id,
                        f"🚨 <b>کارت شماره {strike_lv} روی پرونده باز ثبت شد و مهلت آشتی کوتاه‌تر شد!</b>",
                        parse_mode="html",
                        reply_to=reply_to_id,
                    )
                except Exception:
                    pass
                return

        panel_text, panel_kb = build_open_panel_card(ch, quote)
        sent_res = await self._send_inline_or_fallback(
            event,
            inline_query_text=f"card:pnl:{cid}",
            fallback_html=panel_text,
            fallback_kb=panel_kb,
            reply_to_id=reply_to_id,
            delete_outgoing=outgoing,
        )
        if sent_res.get("via") == "bot" and sent_res.get("msg_id"):
            await db.set_card_challenge_panel_message(
                cid,
                chat_id=sent_res["chat_id"],
                msg_id=sent_res["msg_id"],
            )
