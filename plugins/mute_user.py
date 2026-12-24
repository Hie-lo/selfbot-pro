"""
پلاگین سکوت کاربر (`.سکوت`، `.سکوت حذف`، `.سکوت لیست`) — Phase 19C-2:
  • تفکیک کامل به ازای هر چت `(chat_id, target_tg_id)` با کش O(1) قفل‌دار در RAM (صفر کوئری DB روی پیام‌های عادی)
  • تحویل بی‌صدا به پی‌وی ربات (با فالبک پیام‌های ذخیره‌شده) و استثنای داخلی در Saved Messages
  • پیش‌بررسی اجباری دسترسی ادمین در گروه‌ها پیش از ثبت در دیتابیس یا حذف پیام
  • لغو خودکار سکوت و اطلاع‌رسانی خصوصی در صورت از دست‌رفتن دسترسی حذف پیام در زمان اجرا
"""

from __future__ import annotations

import asyncio
import html
import re
import time

from telethon import events
from telethon.errors import FloodWaitError
from telethon.tl import types as tl

from core import runtime
from core.digits import to_ascii
from core.error_messages import humanize_error
from database import db
from plugins.base import BasePlugin

_INVITE_LINK_RE = re.compile(r"(?:t\.me/\+|joinchat/)", re.I)


class MuteUserPlugin(BasePlugin):
    name = "mute_user"
    description = "سکوت کاربر (.سکوت)"
    always_on = True

    def __init__(self, client, user_id: int):
        super().__init__(client, user_id)
        self._muted_pairs: set[tuple[int, int]] = set()
        self._loaded: bool = False
        self._load_lock: asyncio.Lock = asyncio.Lock()
        self._flood_until: dict[tuple[int, int], float] = {}
        self._owner_tg: int | None = None
        self._me_id: int | None = None

    def _ensure_state(self) -> None:
        if not hasattr(self, "_muted_pairs"):
            self._muted_pairs = set()
        if not hasattr(self, "_loaded"):
            self._loaded = False
        if not hasattr(self, "_load_lock"):
            self._load_lock = asyncio.Lock()
        if not hasattr(self, "_flood_until"):
            self._flood_until = {}
        if not hasattr(self, "_owner_tg"):
            self._owner_tg = None
        if not hasattr(self, "_me_id"):
            self._me_id = None

    async def _resolve_owner_tg(self) -> int | None:
        self._ensure_state()
        if self._me_id is None and hasattr(self.client, "get_me"):
            try:
                me = await self.client.get_me()
                if me is not None and getattr(me, "id", None):
                    self._me_id = int(me.id)
            except Exception:
                pass
        if self._owner_tg is None:
            try:
                owner = await db.get_user_by_db_id(self.user_id)
                if owner and owner.get("telegram_id"):
                    self._owner_tg = int(owner["telegram_id"])
            except Exception:
                pass
        if self._owner_tg is None and self._me_id is not None:
            self._owner_tg = self._me_id
        return self._owner_tg

    async def _ensure_loaded(self) -> None:
        self._ensure_state()
        if self._loaded:
            return
        async with self._load_lock:
            if self._loaded:
                return
            try:
                rows = await db.list_muted_users(self.user_id)
                self._muted_pairs = {
                    (int(r.chat_id), int(r.target_tg_id))
                    for r in rows
                }
            except Exception as exc:
                self.logger.warning(f"mute_user lazy load failed: {type(exc).__name__}: {exc}")
                self._muted_pairs = set()
            self._loaded = True

    async def start(self):
        self._ensure_state()
        await self._resolve_owner_tg()
        self._add_handler(
            self._on_command,
            events.NewMessage(outgoing=True, pattern=r"^\.سکوت(?:\s+([\s\S]+))?$"),
        )
        self._add_handler(
            self._on_incoming,
            events.NewMessage(incoming=True),
        )
        self.logger.info("loaded")

    def _is_saved_messages(self, event, owner_tg: int | None) -> bool:
        chat_id = getattr(event, "chat_id", None)
        if chat_id is None:
            return False
        if owner_tg is not None and int(chat_id) == int(owner_tg):
            return True
        if self._me_id is not None and int(chat_id) == int(self._me_id):
            return True
        return False

    async def _deliver_notice(
        self,
        event,
        text: str,
        *,
        force_pv: bool = False,
        reply_markup=None,
    ) -> None:
        owner_tg = await self._resolve_owner_tg()
        in_saved = self._is_saved_messages(event, owner_tg)

        if in_saved and not force_pv:
            if hasattr(event, "edit"):
                try:
                    await event.edit(text, parse_mode="html", link_preview=False)
                    return
                except Exception:
                    pass
            try:
                await self.client.send_message(
                    "me", text, parse_mode="html", link_preview=False
                )
            except Exception as exc:
                self.logger.warning(f"Saved Messages mute notice failed: {exc}")
            return

        try:
            await event.delete()
        except Exception:
            pass

        if owner_tg and await runtime.notify_user(owner_tg, text, reply_markup=reply_markup):
            return
        try:
            await self.client.send_message(
                "me", text, parse_mode="html", link_preview=False
            )
        except Exception as exc:
            self.logger.warning(f"Owner mute notice fallback failed: {exc}")

    @staticmethod
    def _entity_display_label(ent, fallback_id: int) -> tuple[str, str | None]:
        if ent is None:
            return str(fallback_id), None
        uname = getattr(ent, "username", None)
        full = " ".join(
            x for x in (getattr(ent, "first_name", None), getattr(ent, "last_name", None)) if x
        ).strip()
        if full:
            return full, uname
        if uname:
            return f"@{uname}", uname
        title = getattr(ent, "title", None)
        if title:
            return str(title), uname
        return str(fallback_id), uname

    @staticmethod
    def _is_non_user_entity(ent) -> bool:
        if ent is None:
            return False
        if isinstance(ent, (tl.Channel, tl.Chat, tl.ChannelForbidden, tl.ChatForbidden)):
            return True
        if hasattr(ent, "title") and not (
            hasattr(ent, "first_name") or isinstance(ent, tl.User)
        ):
            return True
        return False

    def _is_self_or_bot_target(
        self,
        target_id: int,
        target_username: str | None,
        owner_tg: int | None,
    ) -> str | None:
        if (owner_tg is not None and target_id == int(owner_tg)) or (
            self._me_id is not None and target_id == int(self._me_id)
        ):
            return "❌ نمی‌توانی خودت را سکوت کنی."
        bot_obj = getattr(runtime, "bot", None)
        bot_id = getattr(bot_obj, "id", None)
        bot_uname = (
            getattr(runtime, "bot_username", None)
            or getattr(bot_obj, "username", None)
            or ""
        ).lstrip("@").lower()
        if bot_id is not None and target_id == int(bot_id):
            return "❌ نمی‌توانی ربات مدیریت را سکوت کنی."
        if bot_uname and target_username and target_username.lstrip("@").lower() == bot_uname:
            return "❌ نمی‌توانی ربات مدیریت را سکوت کنی."
        return None

    async def _resolve_target(
        self,
        event,
        target_arg: str,
        owner_tg: int | None,
        *,
        for_remove: bool = False,
    ) -> tuple[int | None, str, str | None, str | None]:
        """
        برگرداندن (target_id, target_label, target_username, error_text).
        """
        raw = to_ascii(target_arg or "").strip()
        if raw:
            if _INVITE_LINK_RE.search(raw):
                return (
                    None,
                    "",
                    None,
                    "❌ لینک دعوت قابل سکوت نیست؛ آیدی عددی، یوزرنیم (@user) یا ریپلای روی پیام کاربر بفرست.",
                )
            clean = raw
            for pref in ("https://t.me/", "http://t.me/", "t.me/"):
                if clean.lower().startswith(pref):
                    clean = clean[len(pref):]
                    break
            clean = clean.split("/", 1)[0].split("?", 1)[0].strip()
            lookup_val: str | int = clean.lstrip("@")
            if lookup_val.lstrip("-").isdigit():
                num_val = int(lookup_val)
                if num_val <= 0:
                    return (
                        None,
                        "",
                        None,
                        "❌ فقط کاربران قابل سکوت هستند (آیدی کانال یا گروه پشتیبانی نمی‌شود).",
                    )
                lookup_val = num_val

            ent = None
            try:
                ent = await self.client.get_entity(lookup_val)
            except Exception as exc:
                self.logger.warning(f"mute_user get_entity failed ({lookup_val}): {type(exc).__name__}: {exc}")
                return None, "", None, f"❌ {html.escape(humanize_error(exc, action='یافتن کاربر'))}"

            if self._is_non_user_entity(ent):
                return (
                    None,
                    "",
                    None,
                    "❌ فقط کاربران قابل سکوت هستند (نه کانال یا گروه).",
                )
            tid = getattr(ent, "id", None)
            if not isinstance(tid, int) or tid <= 0:
                return (
                    None,
                    "",
                    None,
                    "❌ کاربر مشخصی با این مشخصات پیدا نشد.",
                )
            label, uname = self._entity_display_label(ent, tid)
            return tid, label, uname, None

        # حالت ریپلای
        if getattr(event, "is_reply", False):
            reply_msg = None
            try:
                reply_msg = await event.get_reply_message()
            except Exception as exc:
                self.logger.debug(f"mute_user get_reply_message failed: {type(exc).__name__}")
            if reply_msg is None:
                return None, "", None, "❌ پیام ریپلای‌شده در دسترس نیست."

            rep_sender = getattr(reply_msg, "sender_id", None)
            fwd = getattr(reply_msg, "fwd_from", None)
            is_own_msg = bool(
                rep_sender is not None
                and (
                    (owner_tg is not None and int(rep_sender) == int(owner_tg))
                    or (self._me_id is not None and int(rep_sender) == int(self._me_id))
                )
            )
            tid: int | None = None
            if is_own_msg and fwd is not None:
                fwd_from_id = getattr(fwd, "from_id", None)
                fwd_uid = (
                    fwd_from_id
                    if isinstance(fwd_from_id, int)
                    else getattr(fwd_from_id, "user_id", None)
                )
                if not isinstance(fwd_uid, int) or fwd_uid <= 0:
                    return (
                        None,
                        "",
                        None,
                        "⚠️ فرستنده این پیام فورواردی حریم خصوصی را بسته و آیدی او در دسترس نیست.",
                    )
                tid = int(fwd_uid)
            else:
                if rep_sender is None:
                    rep_sender = getattr(getattr(reply_msg, "from_id", None), "user_id", None)
                if not isinstance(rep_sender, int) or rep_sender <= 0:
                    return (
                        None,
                        "",
                        None,
                        "❌ فرستنده این پیام کاربر مشخصی نیست (پست کانال یا ناشناس قابل سکوت نیست).",
                    )
                tid = int(rep_sender)

            label = str(tid)
            uname = None
            try:
                if hasattr(reply_msg, "get_sender") and not (is_own_msg and fwd is not None):
                    sender_obj = await reply_msg.get_sender()
                    if self._is_non_user_entity(sender_obj):
                        return None, "", None, "❌ فرستنده این پیام کانال یا گروه است و قابل سکوت نیست."
                    if sender_obj is not None:
                        label, uname = self._entity_display_label(sender_obj, tid)
                elif hasattr(self.client, "get_entity"):
                    ent = await self.client.get_entity(tid)
                    if ent is not None and not self._is_non_user_entity(ent):
                        label, uname = self._entity_display_label(ent, tid)
            except Exception:
                pass
            return tid, label, uname, None

        # حالت اجرای بدون آرگومان در PV غیر از Saved Messages
        chat_id = getattr(event, "chat_id", None)
        if (
            getattr(event, "is_private", False)
            and isinstance(chat_id, int)
            and chat_id > 0
            and not self._is_saved_messages(event, owner_tg)
        ):
            tid = int(chat_id)
            label = str(tid)
            uname = None
            try:
                if hasattr(event, "get_chat"):
                    ch = await event.get_chat()
                    if ch is not None and not self._is_non_user_entity(ch):
                        label, uname = self._entity_display_label(ch, tid)
            except Exception:
                pass
            return tid, label, uname, None

        if for_remove:
            return (
                None,
                "",
                None,
                "🔊 برای لغو سکوت، روی پیام کاربر ریپلای بزن و بفرست <code>.سکوت حذف</code> یا بزن: <code>.سکوت حذف @آیدی</code>",
            )
        return (
            None,
            "",
            None,
            "🔇 <b>راهنمای سکوت</b>\n\n"
            "• روی پیام کاربر ریپلای بزن و بفرست <code>.سکوت</code>\n"
            "• یا با آیدی/یوزرنیم بزن: <code>.سکوت @آیدی</code>\n"
            "• لغو سکوت: <code>.سکوت حذف</code> · لیست: <code>.سکوت لیست</code>",
        )

    async def _resolve_chat_title(self, event, chat_id: int) -> str:
        try:
            if hasattr(event, "get_chat"):
                ch = await event.get_chat()
                title = getattr(ch, "title", None)
                if title:
                    return str(title)
        except Exception:
            pass
        return str(chat_id)

    async def _on_command(self, event) -> None:
        self._ensure_state()
        if not getattr(event, "out", True):
            return
        if not await self._require_entitlement(event, "mute_user"):
            return

        await self._ensure_loaded()
        owner_tg = await self._resolve_owner_tg()
        in_saved = self._is_saved_messages(event, owner_tg)

        raw_arg = (event.pattern_match.group(1) or "").strip()
        norm_arg = " ".join(to_ascii(raw_arg).split())

        # ۱) لیست سکوت‌ها
        if norm_arg == "لیست":
            scope_chat = None if in_saved else getattr(event, "chat_id", None)
            rows = await db.list_muted_users(self.user_id, chat_id=scope_chat)
            if not rows:
                await self._deliver_notice(
                    event,
                    "📭 هیچ کاربری در لیست سکوت فعال نیست.",
                )
                return
            lines = ["🔇 <b>لیست سکوت‌های فعال</b>\n"]
            if in_saved:
                grouped: dict[int, tuple[str, list]] = {}
                for r in rows:
                    cid = int(r.chat_id)
                    ctitle = r.chat_title or str(cid)
                    bucket = grouped.setdefault(cid, (ctitle, []))[1]
                    bucket.append(r)
                for cid, (ctitle, items) in grouped.items():
                    lines.append(f"💬 <b>{html.escape(ctitle)}</b> (<code>{cid}</code>):")
                    for r in items[:20]:
                        lbl = html.escape(r.target_label or str(r.target_tg_id))
                        lines.append(f"  • {lbl} — <code>{int(r.target_tg_id)}</code>")
            else:
                for r in rows[:30]:
                    lbl = html.escape(r.target_label or str(r.target_tg_id))
                    lines.append(f"• {lbl} — <code>{int(r.target_tg_id)}</code>")
            await self._deliver_notice(event, "\n".join(lines))
            return

        # ۲) حذف سکوت
        if norm_arg == "حذف" or norm_arg.startswith("حذف "):
            target_part = norm_arg[3:].strip()
            target_id, target_label, _uname, err = await self._resolve_target(
                event, target_part, owner_tg, for_remove=True
            )
            if err or target_id is None:
                await self._deliver_notice(event, err or "❌ کاربر پیدا نشد.")
                return

            mute_chat_id = (
                int(target_id)
                if getattr(event, "is_private", False)
                else int(getattr(event, "chat_id", 0))
            )
            removed = await db.remove_muted_user(self.user_id, mute_chat_id, target_id)
            self._muted_pairs.discard((mute_chat_id, int(target_id)))
            self._flood_until.pop((mute_chat_id, int(target_id)), None)

            if removed:
                await self._deliver_notice(
                    event,
                    f"🔊 <b>سکوت لغو شد</b>\n👤 کاربر: {html.escape(target_label)} (<code>{target_id}</code>)",
                )
            else:
                await self._deliver_notice(
                    event,
                    f"⚠️ کاربر {html.escape(target_label)} (<code>{target_id}</code>) در لیست سکوت این چت نبود.",
                )
            return

        # ۳) فعال‌سازی سکوت
        target_id, target_label, target_uname, err = await self._resolve_target(
            event, norm_arg, owner_tg, for_remove=False
        )
        if err or target_id is None:
            await self._deliver_notice(event, err or "❌ کاربر مشخصی پیدا نشد.")
            return

        guard_err = self._is_self_or_bot_target(target_id, target_uname, owner_tg)
        if guard_err:
            await self._deliver_notice(event, guard_err)
            return

        is_pv = bool(getattr(event, "is_private", False))
        if is_pv:
            mute_chat_id = int(target_id)
            chat_title = f"چت خصوصی {target_label}"
        else:
            mute_chat_id = int(getattr(event, "chat_id", 0))
            chat_title = await self._resolve_chat_title(event, mute_chat_id)

            # پیش‌بررسی سخت‌گیرانه‌ی دسترسی ادمین پیش از نوشتن DB یا حذف پیام
            has_perm = False
            try:
                perms = await self.client.get_permissions(mute_chat_id, "me")
                has_perm = bool(
                    perms
                    and (
                        getattr(perms, "is_creator", False)
                        or getattr(perms, "delete_messages", False)
                    )
                )
            except Exception as exc:
                self.logger.debug(
                    f"mute_user get_permissions failed chat={mute_chat_id}: {type(exc).__name__}"
                )
                has_perm = False

            if not has_perm:
                await self._deliver_notice(
                    event,
                    f"⚠️ <b>عدم دسترسی حذف پیام</b>\n"
                    f"در گروه «{html.escape(chat_title)}» دسترسی ادمین برای حذف پیام نداری؛ بنابراین سکوت فعال نشد.",
                    force_pv=True,
                )
                return

        await db.add_muted_user(
            self.user_id,
            mute_chat_id,
            int(target_id),
            target_label=target_label,
            chat_title=chat_title,
        )
        self._muted_pairs.add((mute_chat_id, int(target_id)))
        self._flood_until.pop((mute_chat_id, int(target_id)), None)

        from telegram import InlineKeyboardMarkup
        from bot.ui_theme import styled_button

        unmute_kb = InlineKeyboardMarkup([[
            styled_button("🔊 حذف سکوت", callback_data=f"mute:del:{mute_chat_id}:{int(target_id)}")
        ]])
        await self._deliver_notice(
            event,
            f"🔇 <b>سکوت فعال شد</b>\n"
            f"👤 کاربر: {html.escape(target_label)} (<code>{target_id}</code>)\n"
            f"💬 محل: {html.escape(chat_title)}",
            reply_markup=unmute_kb,
        )

    async def _on_incoming(self, event) -> None:
        self._ensure_state()
        await self._ensure_loaded()

        chat_id = getattr(event, "chat_id", None)
        sender_id = getattr(event, "sender_id", None)
        if sender_id is None:
            msg_obj = getattr(event, "message", None)
            sender_id = getattr(msg_obj, "sender_id", None)
        if not chat_id or not isinstance(sender_id, int) or sender_id <= 0:
            return

        pair = (int(chat_id), int(sender_id))
        if pair not in self._muted_pairs:
            return

        if time.monotonic() < self._flood_until.get(pair, 0.0):
            return

        if not await self._is_entitled("mute_user"):
            return

        msg_id = getattr(event, "id", None) or getattr(getattr(event, "message", None), "id", None)
        if not msg_id:
            return

        try:
            await self.client.delete_messages(int(chat_id), [int(msg_id)], revoke=True)
        except Exception as exc:
            cls_name = type(exc).__name__
            if isinstance(exc, FloodWaitError) or "FloodWait" in cls_name:
                sec = min(max(5, int(getattr(exc, "seconds", 30) or 30)), 300)
                self._flood_until[pair] = time.monotonic() + sec
                self.logger.warning(f"MuteUser FloodWait {sec}s pair={pair}")
                return

            if any(
                tok in cls_name
                for tok in ("ChatAdminRequired", "MessageDeleteForbidden", "ChatWriteForbidden")
            ):
                self._muted_pairs.discard(pair)
                self._flood_until.pop(pair, None)

                chat_title = str(chat_id)
                try:
                    rows = await db.list_muted_users(self.user_id, chat_id=int(chat_id))
                    for r in rows:
                        if int(r.target_tg_id) == int(sender_id) and r.chat_title:
                            chat_title = r.chat_title
                            break
                except Exception:
                    pass
                try:
                    await db.remove_muted_user(self.user_id, int(chat_id), int(sender_id))
                except Exception as db_exc:
                    self.logger.warning(f"Auto-unmute DB cleanup failed: {db_exc}")

                owner_tg = await self._resolve_owner_tg()
                warn = (
                    f"⚠️ دسترسی حذف پیام در «{html.escape(chat_title)}» وجود ندارد یا امکان حذف پیام این کاربر نیست؛ "
                    "سکوت به‌صورت خودکار لغو شد."
                )
                if owner_tg and await runtime.notify_user(owner_tg, warn):
                    return
                try:
                    await self.client.send_message(
                        "me", warn, parse_mode="html", link_preview=False
                    )
                except Exception as send_exc:
                    self.logger.warning(f"MuteUser auto-unmute notice failed: {send_exc}")
                return

            self.logger.warning(f"MuteUser delete_messages failed pair={pair}: {cls_name}: {exc}")
