"""
پلاگین جوینر خودکار (`.جوینر`, Phase 25):
  • عضویت خودکار در کانال‌ها و گروه‌های قفل جوین اجباری ربات‌ها با تاخیر انسانی ۲.۵ تا ۴.۰ ثانیه
  • فراخوانی مستقیم `ImportChatInviteRequest` برای لینک دعوت و بررسی زنده `GetChannelsRequest` برای کانال عمومی
  • زمان‌بندی لفت خودکار ماندگار در SQLite با دستور `.جوینر لفت` / `.جوینر لفت <دقیقه>` و لغو با `.جوینر لغو`
  • اختیاری: دریافت و ذخیره‌سازی خودکار محتوای ارسالی ربات پس از کلیک تایید (همراه با دور زدن امن `noforwards` با کنترل سقف دیسک و فایل)
  • کنترل دسترسی fail-closed تحت ویژگی `"joiner"`
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import html
import logging
import os
import random
import re
import shutil
import time
from urllib.parse import parse_qs, urlparse

from telethon import events
from telethon.errors import (
    BotResponseTimeoutError,
    ChannelPrivateError,
    ChannelsTooMuchError,
    ChatForwardsRestrictedError,
    FloodWaitError,
    InviteHashExpiredError,
    InviteHashInvalidError,
    InviteRequestSentError,
    UserAlreadyParticipantError,
    UsernameInvalidError,
    UsernameNotOccupiedError,
)
from telethon.tl import types as tl_types
from telethon.tl.functions.channels import GetChannelsRequest, JoinChannelRequest
from telethon.tl.functions.messages import ImportChatInviteRequest

from config import DOWNLOADS_DIR
from core import runtime
from core.error_messages import humanize_error
from core.media import (
    cleanup_recents,
    fast_download_media,
    fast_send_file,
    is_sticker,
    sanitize_media,
    send_media_clean,
)
from database import db
from plugins.base import BasePlugin, resolve_storage_peer

logger = logging.getLogger("plugin.joiner")

JOIN_DELAY_MIN: float = 2.5
JOIN_DELAY_MAX: float = 4.5
MAX_AUTO_WAIT_FLOOD_SECONDS: int = 600
MAX_TOTAL_FLOOD_WAIT_SECONDS: int = 900
MAX_FLOOD_RETRIES_PER_TARGET: int = 3
MAX_VERIFY_ROUNDS: int = 3
POST_VERIFY_CHECK_SECONDS: float = 4.0
MAX_JOIN_LINKS_PER_RUN: int = 10
DEFAULT_LEAVE_MINUTES: int = 4
MIN_LEAVE_MINUTES: int = 1
MAX_LEAVE_MINUTES: int = 999
JOINER_COOLDOWN_SECONDS: float = 20.0
CAPTURE_WINDOW_SECONDS: float = 25.0
CAPTURE_IDLE_SECONDS: float = 6.0
CAPTURE_MAX_MEDIA: int = 10

JOINER_MAX_FILE_BYTES: int = 200 * 1024 * 1024
JOINER_MAX_RUN_BYTES: int = 300 * 1024 * 1024
JOINER_MIN_FREE_DISK_BYTES: int = int(1.5 * 1024 * 1024 * 1024)
JOINER_FILE_TRANSFER_TIMEOUT: float = 300.0

_GLOBAL_PROTECTED_DL_SEM = asyncio.Semaphore(2)

_DIGIT_TRANS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_CMD_RE = re.compile(r"^\.جوینر(?:\s+([\s\S]+))?$")
_INT_STRICT_RE = re.compile(r"^\d+$")

_INVITE_URL_RE = re.compile(
    r"^https?://(?:t\.me|telegram\.me)/(?:\+|joinchat/)([A-Za-z0-9_-]{8,64})(?:[/?#].*)?$",
    re.IGNORECASE,
)
_TG_INVITE_RE = re.compile(
    r"^tg://join\?invite=([A-Za-z0-9_-]{8,64})(?:&.*)?$",
    re.IGNORECASE,
)
_PUBLIC_URL_RE = re.compile(
    r"^https?://(?:t\.me|telegram\.me)/([A-Za-z][A-Za-z0-9_]{3,31})/?(?:\?(?!start(?:group|channel|app)?=|boost)[^#]*)?(?:#.*)?$",
    re.IGNORECASE,
)
_TG_RESOLVE_RE = re.compile(
    r"^tg://resolve\?domain=([A-Za-z][A-Za-z0-9_]{3,31})(?:&(?!start(?:group|channel|app)?=|boost)[^#]*)?$",
    re.IGNORECASE,
)

_RESERVED_TG_PATHS: frozenset[str] = frozenset({
    "joinchat",
    "addstickers",
    "addemoji",
    "addtheme",
    "addlist",
    "addfolder",
    "boost",
    "giftcode",
    "invoice",
    "share",
    "proxy",
    "socks",
    "bg",
    "setlanguage",
    "confirmphone",
    "iv",
    "c",
    "s",
    "m",
    "login",
    "contact",
    "nft",
})

_VERIFY_KW_RE = re.compile(
    r"(?:تایید|تأیید|بررسی|عضو\s*شدم|جوین\s*شدم|چک|دریافت|ادامه|تکمیل|check|verify|joined|confirm|done|✅)",
    re.IGNORECASE,
)

_NON_VERIFY_KEYWORDS: tuple[str, ...] = (
    "گزارش",
    "report",
    "پشتیبانی",
    "support",
    "انصراف",
    "لغو",
    "cancel",
    "بازگشت",
    "back",
    "بستن",
    "close",
    "تبلیغ",
    "راهنما",
    "help",
)


def _is_non_verify_label(label: str) -> bool:
    norm = " ".join(str(label or "").lower().split())
    return any(kw in norm for kw in _NON_VERIFY_KEYWORDS)


_INCOMPLETE_ANSWER_KWS: tuple[str, ...] = (
    "هنوز",
    "عضو",
    "نشده",
    "باقی",
    "کامل",
    "not joined",
    "must join",
    "subscribe",
)

_USAGE_HINT = (
    "💡 <b>راهنمای جوینر خودکار:</b>\n"
    "• <code>.جوینر</code> — عضویت و زدن دکمه تایید در پی‌وی ربات\n"
    "• <code>.جوینر لفت</code> — عضویت + خروج خودکار بعد از ۴ دقیقه\n"
    "• <code>.جوینر لفت 10</code> — عضویت + خروج خودکار بعد از ۱۰ دقیقه\n"
    "• <code>.جوینر لغو</code> — لغو تمام خروج‌های زمان‌بندی‌شده"
)


def parse_joiner_args(raw_arg: str | None) -> tuple[str, int | None, str | None]:
    """تجزیه‌ی سخت‌گیرانه‌ی آرگومان‌های `.جوینر` به `(mode, leave_minutes, error_msg)`."""
    norm = " ".join(str(raw_arg or "").translate(_DIGIT_TRANS).strip().split())
    if not norm:
        return "join", None, None

    tokens = norm.split()
    head = tokens[0].lower()

    if head in ("لغو", "کنسل", "cancel") and len(tokens) == 1:
        return "cancel", None, None

    if head in ("لفت", "leave"):
        if len(tokens) == 1:
            return "join", DEFAULT_LEAVE_MINUTES, None
        if len(tokens) == 2 and _INT_STRICT_RE.match(tokens[1]):
            val = int(tokens[1])
            if MIN_LEAVE_MINUTES <= val <= MAX_LEAVE_MINUTES:
                return "join", val, None
        return "error", None, "⏱ زمان لفت خودکار باید عددی بین 1 تا 999 دقیقه باشد."

    return "error", None, _USAGE_HINT


def _extract_same_bot_start(url: str, bot_uname_lower: str) -> str | None:
    """استخراج payload فقط اگر لینک دکمه دقیقاً دیپ‌لینک `start` همین ربات باشد."""
    if not bot_uname_lower:
        return None
    low = url.strip()
    try:
        parsed = urlparse(low)
    except Exception:
        return None

    scheme = (parsed.scheme or "").lower()
    if scheme in ("http", "https"):
        host = (parsed.netloc or "").lower()
        if host not in ("t.me", "telegram.me", "www.t.me"):
            return None
        path_parts = [p for p in (parsed.path or "").split("/") if p]
        if len(path_parts) != 1 or path_parts[0].lower() != bot_uname_lower:
            return None
        qs = parse_qs(parsed.query or "")
        starts = qs.get("start")
        if starts and starts[0]:
            return str(starts[0])
        return None

    if scheme == "tg" and (parsed.netloc or "").lower() == "resolve":
        qs = parse_qs(parsed.query or "")
        dom = (qs.get("domain") or [""])[0].strip().lstrip("@").lower()
        if dom != bot_uname_lower:
            return None
        starts = qs.get("start")
        if starts and starts[0]:
            return str(starts[0])
    return None


def _has_inline_rows(msg) -> bool:
    """بررسی وجود دکمه‌های شیشه‌ای (Inline) روی پیام — کیبورد پایین صفحه (`ReplyKeyboardMarkup`) را رد می‌کند."""
    rm = getattr(msg, "reply_markup", None)
    if rm is None:
        return False
    if isinstance(rm, tl_types.ReplyKeyboardMarkup):
        return False
    return bool(getattr(rm, "rows", None))


def _classify_join_url(url: str, bot_uname_lower: str = "") -> tuple[str, str] | None:
    """طبقه‌بندی لینک تلگرام به `invite` / `start` / `public` یا `None` در صورت غیرمجازبودن."""
    u = str(url or "").strip()
    if not u:
        return None
    if u.lower().startswith(("t.me/", "telegram.me/")):
        u = "https://" + u

    m_inv = _INVITE_URL_RE.match(u) or _TG_INVITE_RE.match(u)
    if m_inv:
        return ("invite", m_inv.group(1))

    same_start = _extract_same_bot_start(u, bot_uname_lower)
    if same_start is not None:
        return ("start", same_start)

    m_pub = _PUBLIC_URL_RE.match(u) or _TG_RESOLVE_RE.match(u)
    if m_pub:
        uname = m_pub.group(1)
        low = uname.lower()
        if low in _RESERVED_TG_PATHS or (bot_uname_lower and low == bot_uname_lower):
            return None
        return ("public", uname)

    return None


def parse_joiner_buttons(
    msg,
    bot_username: str | None = None,
) -> tuple[list[tuple[str, str]], dict | None]:
    """استخراج امن لینک‌های عضویت (دکمه‌ها + لینک‌های متنی پیام) و دکمه‌ی تایید."""
    bot_uname_lower = (bot_username or "").strip().lstrip("@").lower()
    rm = getattr(msg, "reply_markup", None)
    if isinstance(rm, tl_types.ReplyKeyboardMarkup):
        return [], None
    rows = getattr(rm, "rows", None) or []

    join_targets: list[tuple[str, str]] = []
    seen_invites: set[str] = set()
    seen_public: set[str] = set()
    verify_candidates: list[dict] = []

    def _append_join_target(kind: str, ref: str) -> None:
        if len(join_targets) >= MAX_JOIN_LINKS_PER_RUN:
            return
        if kind == "invite":
            if ref not in seen_invites:
                seen_invites.add(ref)
                join_targets.append(("invite", ref))
        elif kind == "public":
            low = ref.lower()
            if low not in seen_public:
                seen_public.add(low)
                join_targets.append(("public", ref))

    for r_idx, row in enumerate(rows):
        btns = getattr(row, "buttons", None) or []
        for b_idx, btn in enumerate(btns):
            label = str(getattr(btn, "text", "") or "").strip()
            url = getattr(btn, "url", None)
            data = getattr(btn, "data", None)

            if isinstance(url, str) and url.strip():
                classified = _classify_join_url(url, bot_uname_lower)
                if classified is None:
                    continue
                ckind, cval = classified
                if ckind == "start":
                    verify_candidates.append({
                        "kind": "start",
                        "row": r_idx,
                        "col": b_idx,
                        "label": label,
                        "payload": cval,
                    })
                else:
                    _append_join_target(ckind, cval)

            elif data is not None:
                verify_candidates.append({
                    "kind": "callback",
                    "row": r_idx,
                    "col": b_idx,
                    "label": label,
                })

    # استخراج مکمل از لینک‌های داخل متن پیام (MessageEntityTextUrl / MessageEntityUrl)
    entities = getattr(msg, "entities", None) or []
    if entities and len(join_targets) < MAX_JOIN_LINKS_PER_RUN:
        msg_text = str(
            getattr(msg, "message", None)
            or getattr(msg, "raw_text", None)
            or getattr(msg, "text", None)
            or ""
        )
        raw_u16 = msg_text.encode("utf-16-le") if msg_text else b""
        for ent in entities:
            if len(join_targets) >= MAX_JOIN_LINKS_PER_RUN:
                break
            ent_url = getattr(ent, "url", None)
            if not isinstance(ent_url, str) or not ent_url.strip():
                if isinstance(ent, tl_types.MessageEntityUrl) and raw_u16:
                    off = int(getattr(ent, "offset", 0) or 0)
                    ln = int(getattr(ent, "length", 0) or 0)
                    if off >= 0 and ln > 0:
                        ent_url = raw_u16[off * 2 : (off + ln) * 2].decode("utf-16-le", errors="ignore").strip()
            if not isinstance(ent_url, str) or not ent_url.strip():
                continue
            classified = _classify_join_url(ent_url, bot_uname_lower)
            if classified and classified[0] in ("invite", "public"):
                _append_join_target(classified[0], classified[1])

    filtered_candidates = [
        cand for cand in verify_candidates if not _is_non_verify_label(cand["label"])
    ]
    verify_btn: dict | None = None
    for cand in filtered_candidates:
        if _VERIFY_KW_RE.search(cand["label"]):
            verify_btn = cand
            break

    if verify_btn is None and filtered_candidates:
        verify_btn = filtered_candidates[-1]

    return join_targets, verify_btn


def _is_valid_capturable_media(msg) -> bool:
    """فقط مدیای واقعی قابل‌ذخیره (نه متن، استیکر، وب‌پیج، دایس یا مدیای خالی)."""
    if msg is None or getattr(msg, "media", None) is None:
        return False
    if getattr(msg, "sticker", None) is not None or is_sticker(msg):
        return False
    media = msg.media
    if isinstance(
        media,
        (
            tl_types.MessageMediaWebPage,
            tl_types.MessageMediaDice,
            tl_types.MessageMediaEmpty,
            tl_types.MessageMediaUnsupported,
        ),
    ):
        return False
    return sanitize_media(media) is not None


def _media_byte_size(msg) -> int:
    """تخمین حجم فایل مدیا روی سرور تلگرام پیش از دانلود."""
    doc = getattr(msg, "document", None)
    if doc is None and isinstance(getattr(msg, "media", None), tl_types.MessageMediaDocument):
        doc = getattr(msg.media, "document", None)
    if doc is not None:
        return max(0, int(getattr(doc, "size", 0) or 0))
    return 0


def _format_wait_duration_fa(seconds: int) -> str:
    sec = max(1, int(seconds))
    if sec < 60:
        return f"{sec} ثانیه"
    mins = max(1, round(sec / 60))
    return f"{mins} دقیقه"


class JoinerPlugin(BasePlugin):
    name = "joiner"
    description = "جوینر خودکار کانال‌های قفل ربات + لفت زمان‌بندی‌شده"
    always_on = True

    async def start(self) -> None:
        self._owner_tg: int | None = None
        self._busy_lock = asyncio.Lock()
        self._last_run_monotonic: float = -1e9
        self._active_cancel_event: asyncio.Event | None = None
        self._add_handler(
            self._on_joiner_command,
            events.NewMessage(outgoing=True, pattern=_CMD_RE),
        )
        self.logger.info("loaded")

    async def _wait_or_cancel(self, seconds: float) -> bool:
        """صبر قابل‌توقف برای FloodWait؛ در صورت لغو توسط کاربر `True` برمی‌گرداند."""
        ev = getattr(self, "_active_cancel_event", None)
        if seconds <= 0:
            return bool(ev and ev.is_set())
        if ev is None:
            await asyncio.sleep(seconds)
            return False
        try:
            await asyncio.wait_for(ev.wait(), timeout=float(seconds))
            return True
        except (asyncio.TimeoutError, TimeoutError):
            return bool(ev.is_set())

    async def _resolve_owner_tg(self) -> int:
        if self._owner_tg:
            return self._owner_tg
        try:
            me = await self.client.get_me()
            if me and getattr(me, "id", None):
                self._owner_tg = int(me.id)
                return self._owner_tg
        except Exception:
            pass
        u = await db.get_user_by_id(self.user_id)
        if u and u.get("telegram_id"):
            self._owner_tg = int(u["telegram_id"])
            return self._owner_tg
        return 0

    async def _notify_owner_private(self, text_html: str) -> None:
        owner_tg = await self._resolve_owner_tg()
        if owner_tg:
            try:
                ok = await runtime.notify_user(owner_tg, text_html, parse_mode="HTML")
                if ok:
                    return
            except Exception as exc:
                self.logger.debug(f"Bot PV notify failed: {type(exc).__name__}")
        try:
            await self.client.send_message("me", text_html, parse_mode="html")
        except Exception as exc:
            self.logger.debug(f"Saved Messages fallback failed: {type(exc).__name__}")

    async def _find_target_message(self, chat, reply_msg):
        """انتخاب دقیق پیام هدف: در حالت ریپلای فقط همان پیام؛ وگرنه آخرین پیام اینلاین ربات."""
        if reply_msg is not None:
            if getattr(reply_msg, "out", False):
                return None
            return reply_msg if _has_inline_rows(reply_msg) else None

        try:
            recent = await self.client.get_messages(chat, limit=15)
        except Exception:
            recent = []
        if not recent:
            return None
        checked = 0
        for m in recent:
            if m is None or getattr(m, "out", False):
                continue
            checked += 1
            if _has_inline_rows(m):
                return m
            if checked >= 8:
                break
        return None

    async def _join_targets_safely(
        self,
        join_targets: list[tuple[str, str]],
        status_cb=None,
        *,
        initial_flood_slept: int = 0,
    ) -> dict:
        """اجرای عضویت‌ها با تاخیر انسانی، صبر خودکار قابل‌لغو در FloodWait و ضدتکرار."""
        newly_joined: list[dict] = []
        seen_joined_ids: set[int] = set()
        already_member_count = 0
        already_titles: list[str] = []
        already_peer_ids: list[int] = []
        requested_count = 0
        skipped_count = 0
        flood_wait_sec: int | None = None
        total_flood_slept = int(initial_flood_slept)
        channels_full = False
        cancelled_by_user = False

        def _append_newly_joined(item: dict) -> bool:
            pid = abs(int(item.get("peer_id") or 0))
            if pid <= 0 or pid in seen_joined_ids:
                return False
            seen_joined_ids.add(pid)
            newly_joined.append(item)
            return True

        def _record_already(obj) -> None:
            if obj is None:
                return
            raw_id = getattr(obj, "id", None)
            if raw_id is not None:
                try:
                    pid = abs(int(raw_id))
                    if pid > 0 and pid not in already_peer_ids:
                        already_peer_ids.append(pid)
                except Exception:
                    pass
            if len(already_titles) >= 5:
                return
            t_raw = str(getattr(obj, "title", None) or "").strip()
            if t_raw and t_raw[:48] not in already_titles:
                already_titles.append(t_raw[:48])

        for idx, (kind, ref) in enumerate(join_targets):
            cancel_ev = getattr(self, "_active_cancel_event", None)
            if cancel_ev is not None and cancel_ev.is_set():
                cancelled_by_user = True
                break

            if idx > 0 and JOIN_DELAY_MAX > 0:
                lo = max(0.0, min(float(JOIN_DELAY_MIN), float(JOIN_DELAY_MAX)))
                hi = max(lo, float(JOIN_DELAY_MAX))
                if await self._wait_or_cancel(random.uniform(lo, hi)):
                    cancelled_by_user = True
                    break

            retries_for_target = 0
            abort_outer = False

            while True:
                cur_chat = None
                try:
                    if kind == "invite":
                        updates = await self.client(ImportChatInviteRequest(ref))
                        chats = getattr(updates, "chats", None) or []
                        valid_chats = [
                            ch for ch in chats
                            if not isinstance(ch, (tl_types.ChannelForbidden, tl_types.ChatForbidden))
                            and getattr(ch, "id", None) is not None
                            and getattr(ch, "left", None) is not True
                        ]
                        picked = valid_chats[0] if valid_chats else None

                        if picked is not None:
                            ah = getattr(picked, "access_hash", None)
                            ptype = "channel" if ah is not None else "chat"
                            picked_title = str(getattr(picked, "title", "") or "")[:128]
                            added = _append_newly_joined({
                                "peer_id": abs(int(picked.id)),
                                "access_hash": int(ah) if ah is not None else None,
                                "peer_type": ptype,
                                "title": picked_title,
                            })
                            self.logger.info(
                                f"Joiner target kind={kind} chat_id={getattr(picked, 'id', None)} "
                                f"title={picked_title[:48]!r} left={getattr(picked, 'left', None)} "
                                f"outcome={'joined' if added else 'joined_dup'}"
                            )
                        else:
                            self.logger.info(
                                f"Joiner target kind={kind} chat_id=None title='' left=None outcome=joined_no_valid_chat"
                            )
                        break

                    ent = await self.client.get_entity(ref)
                    if not isinstance(ent, tl_types.Channel):
                        self.logger.info(
                            f"Joiner target kind={kind} chat_id={getattr(ent, 'id', None)} "
                            f"title={str(getattr(ent, 'title', '') or '')[:48]!r} left=None outcome=skipped_non_channel"
                        )
                        skipped_count += 1
                        break

                    fresh = ent
                    ah = getattr(ent, "access_hash", None)
                    if ah is not None:
                        try:
                            ch_res = await self.client(
                                GetChannelsRequest(
                                    [tl_types.InputChannel(int(ent.id), int(ah))]
                                )
                            )
                            ch_list = getattr(ch_res, "chats", None) or []
                            if ch_list:
                                fresh = ch_list[0]
                        except FloodWaitError:
                            raise
                        except Exception:
                            fresh = ent

                    cur_chat = fresh
                    fresh_left = getattr(fresh, "left", None)
                    fresh_title = str(getattr(fresh, "title", "") or ref)[:48]
                    if (
                        getattr(fresh, "creator", False)
                        or getattr(fresh, "admin_rights", None) is not None
                        or fresh_left is False
                    ):
                        self.logger.info(
                            f"Joiner target kind={kind} chat_id={getattr(fresh, 'id', None)} "
                            f"title={fresh_title!r} left={fresh_left} outcome=already_member"
                        )
                        _record_already(fresh)
                        already_member_count += 1
                        break

                    await self.client(JoinChannelRequest(fresh))
                    fresh_ah = getattr(fresh, "access_hash", None)
                    _append_newly_joined({
                        "peer_id": abs(int(fresh.id)),
                        "access_hash": int(fresh_ah) if fresh_ah is not None else None,
                        "peer_type": "channel",
                        "title": str(getattr(fresh, "title", "") or ref)[:128],
                    })
                    self.logger.info(
                        f"Joiner target kind={kind} chat_id={getattr(fresh, 'id', None)} "
                        f"title={fresh_title!r} left={fresh_left} outcome=joined"
                    )
                    break

                except UserAlreadyParticipantError:
                    _record_already(cur_chat)
                    self.logger.info(
                        f"Joiner target kind={kind} chat_id={getattr(cur_chat, 'id', None)} "
                        f"title={str(getattr(cur_chat, 'title', '') or '')[:48]!r} "
                        f"left={getattr(cur_chat, 'left', None)} outcome=already_participant_error"
                    )
                    already_member_count += 1
                    break
                except InviteRequestSentError:
                    self.logger.info(
                        f"Joiner target kind={kind} chat_id={getattr(cur_chat, 'id', None)} "
                        f"title={str(getattr(cur_chat, 'title', '') or '')[:48]!r} "
                        f"left={getattr(cur_chat, 'left', None)} outcome=requested"
                    )
                    requested_count += 1
                    break
                except (
                    InviteHashExpiredError,
                    InviteHashInvalidError,
                    UsernameNotOccupiedError,
                    UsernameInvalidError,
                    ChannelPrivateError,
                    ValueError,
                ) as exc:
                    self.logger.info(
                        f"Joiner target kind={kind} chat_id={getattr(cur_chat, 'id', None)} "
                        f"title='' left=None outcome=skipped:{type(exc).__name__}"
                    )
                    skipped_count += 1
                    break
                except ChannelsTooMuchError:
                    channels_full = True
                    abort_outer = True
                    break
                except FloodWaitError as fw:
                    wait_sec = int(getattr(fw, "seconds", 0) or 1)
                    self.logger.warning(
                        "joiner flood_wait user_id=%s kind=%s seconds=%s total_slept=%s",
                        self.user_id,
                        kind,
                        wait_sec,
                        total_flood_slept,
                    )
                    if (
                        wait_sec <= MAX_AUTO_WAIT_FLOOD_SECONDS
                        and (total_flood_slept + wait_sec + 1) <= MAX_TOTAL_FLOOD_WAIT_SECONDS
                        and retries_for_target < MAX_FLOOD_RETRIES_PER_TARGET
                    ):
                        sleep_sec = max(1, wait_sec + 1)
                        self.logger.info(
                            f"Joiner target kind={kind} wait={wait_sec}s sleep={sleep_sec}s "
                            f"retry={retries_for_target + 1}/{MAX_FLOOD_RETRIES_PER_TARGET} outcome=flood_retry"
                        )
                        if status_cb is not None:
                            await status_cb(
                                f"⏳ محدودیت تلگرام ({_format_wait_duration_fa(wait_sec)} صبر کن — بعدش خودکار ادامه می‌دم)..."
                            )
                        if await self._wait_or_cancel(sleep_sec):
                            cancelled_by_user = True
                            abort_outer = True
                            break
                        total_flood_slept += sleep_sec
                        retries_for_target += 1
                        if status_cb is not None:
                            await status_cb("⏳ در حال ادامه عملیات جوینر...")
                        continue
                    self.logger.warning(
                        "joiner flood_abort user_id=%s kind=%s wait=%ss total_slept=%ss retries=%s",
                        self.user_id,
                        kind,
                        wait_sec,
                        total_flood_slept,
                        retries_for_target,
                    )
                    flood_wait_sec = wait_sec
                    abort_outer = True
                    break
                except Exception as exc:
                    self.logger.warning(
                        f"Joiner target failed kind={kind}: {type(exc).__name__}: {exc}"
                    )
                    skipped_count += 1
                    break

            if abort_outer:
                break

        return {
            "newly_joined": newly_joined,
            "already_member_count": already_member_count,
            "already_titles": already_titles,
            "already_peer_ids": already_peer_ids,
            "requested_count": requested_count,
            "skipped_count": skipped_count,
            "flood_wait_sec": flood_wait_sec,
            "total_flood_slept": total_flood_slept,
            "channels_full": channels_full,
            "cancelled_by_user": cancelled_by_user,
        }

    async def _save_captured_media(self, source_chat, media_msgs: list) -> tuple[int, int]:
        """ارسال تمیز یا دانلود امن مدیای `noforwards` به مقصد ذخیره‌ی کاربر."""
        if not media_msgs:
            return 0, 0
        try:
            me = await self.client.get_me()
            my_id = getattr(me, "id", None)
        except Exception:
            my_id = None
        dest = await resolve_storage_peer(self.client, self.user_id, "joiner", my_id, self.logger)

        saved_count = 0
        skipped_count = 0
        run_downloaded = 0

        for m in media_msgs[:CAPTURE_MAX_MEDIA]:
            cap = getattr(m, "text", None) or None
            clean_media = sanitize_media(getattr(m, "media", None))
            if clean_media is None:
                skipped_count += 1
                continue
            try:
                await send_media_clean(
                    self.client,
                    dest,
                    clean_media,
                    caption=cap,
                    source_msg=m,
                    source_chat=source_chat,
                )
                saved_count += 1
                continue
            except ChatForwardsRestrictedError:
                pass
            except Exception as exc:
                err_low = str(exc).lower()
                if not any(kw in err_low for kw in ("protected", "forward", "restrict", "copy")):
                    self.logger.warning(
                        f"Joiner clean save failed msg_id={getattr(m, 'id', '?')}: {type(exc).__name__}: {exc}"
                    )
                    skipped_count += 1
                    continue

            # مسیر دانلود محافظت‌شده (`noforwards`) با قفل همزمانی، سقف حجم و فضای دیسک
            file_bytes = _media_byte_size(m)
            if file_bytes > JOINER_MAX_FILE_BYTES:
                skipped_count += 1
                continue
            if (run_downloaded + file_bytes) > JOINER_MAX_RUN_BYTES:
                skipped_count += 1
                continue

            temp_dir = os.path.join(DOWNLOADS_DIR, "temp")
            os.makedirs(temp_dir, exist_ok=True)
            try:
                free_bytes = shutil.disk_usage(temp_dir).free
            except Exception:
                free_bytes = JOINER_MIN_FREE_DISK_BYTES
            if free_bytes < JOINER_MIN_FREE_DISK_BYTES:
                skipped_count += 1
                continue

            fp = None
            async with _GLOBAL_PROTECTED_DL_SEM:
                try:
                    fp = await asyncio.wait_for(
                        fast_download_media(self.client, m, temp_dir),
                        timeout=JOINER_FILE_TRANSFER_TIMEOUT,
                    )
                    if not fp:
                        skipped_count += 1
                        continue
                    actual_sz = os.path.getsize(fp) if os.path.exists(fp) else file_bytes
                    if actual_sz > JOINER_MAX_FILE_BYTES or (run_downloaded + actual_sz) > JOINER_MAX_RUN_BYTES:
                        skipped_count += 1
                        continue
                    run_downloaded += actual_sz
                    sent = await asyncio.wait_for(
                        fast_send_file(
                            self.client,
                            dest,
                            fp,
                            caption=cap,
                            force_document=False,
                            supports_streaming=True,
                        ),
                        timeout=JOINER_FILE_TRANSFER_TIMEOUT,
                    )
                    await cleanup_recents(self.client, getattr(sent, "media", None))
                    saved_count += 1
                except Exception as exc:
                    self.logger.warning(
                        f"Joiner protected transfer failed msg_id={getattr(m, 'id', '?')}: {type(exc).__name__}: {exc}"
                    )
                    skipped_count += 1
                finally:
                    if fp and os.path.exists(fp):
                        try:
                            os.remove(fp)
                        except OSError:
                            pass

        return saved_count, skipped_count

    async def _on_joiner_command(self, event) -> None:
        if not event.out:
            return
        if not await self._require_entitlement(event, "joiner"):
            return

        raw_arg = event.pattern_match.group(1) if event.pattern_match else ""
        mode, leave_minutes, err_msg = parse_joiner_args(raw_arg)

        if mode == "cancel":
            try:
                await event.delete()
            except Exception:
                pass
            active_ev = getattr(self, "_active_cancel_event", None)
            had_active_run = False
            if active_ev is not None and not active_ev.is_set():
                active_ev.set()
                had_active_run = True
            cancelled = await db.cancel_pending_joiner_leaves(self.user_id)
            if cancelled > 0:
                await self._notify_owner_private(
                    f"🛑 <b>لفت خودکار جوینر لغو شد</b>\n<b>{cancelled}</b> خروج زمان‌بندی‌شده کنسل گردید."
                )
            elif not had_active_run:
                await self._notify_owner_private("🛑 خروج زمان‌بندی‌شده‌ی فعالی برای لغو وجود ندارد.")
            return

        if mode == "error":
            try:
                await event.delete()
            except Exception:
                pass
            await self._notify_owner_private(err_msg or _USAGE_HINT)
            return

        # حالت join: فقط پی‌وی ربات‌ها
        chat = await event.get_chat()
        is_bot_pv = bool(getattr(event, "is_private", False) and getattr(chat, "bot", False))
        if not is_bot_pv:
            try:
                await event.delete()
            except Exception:
                pass
            await self._notify_owner_private("🤖 دستور .جوینر فقط در پی‌وی ربات‌ها قابل اجراست.")
            return

        cmd_msg_id = int(getattr(event, "id", 0) or 0)
        reply_msg = await event.get_reply_message() if getattr(event, "is_reply", False) else None

        async def _safe_delete_event() -> None:
            try:
                await event.delete()
            except Exception:
                pass

        if self._busy_lock.locked():
            await _safe_delete_event()
            await self._notify_owner_private("⏳ یک عملیات جوینر هم‌اکنون در حال اجراست؛ چند لحظه صبر کن.")
            return

        async with self._busy_lock:
            now_mono = time.monotonic()
            if (now_mono - self._last_run_monotonic) < JOINER_COOLDOWN_SECONDS:
                await _safe_delete_event()
                left_sec = max(1, int(JOINER_COOLDOWN_SECONDS - (now_mono - self._last_run_monotonic) + 0.99))
                await self._notify_owner_private(
                    f"⏳ برای جلوگیری از محدودیت تلگرام، حدود {left_sec} ثانیه دیگر دوباره امتحان کن."
                )
                return

            target_msg = await self._find_target_message(chat, reply_msg)
            if target_msg is None:
                await _safe_delete_event()
                await self._notify_owner_private(
                    "⚠️ پیام دکمه‌داری برای بررسی پیدا نشد؛ روی پیام لینک‌های ربات ریپلای بزن و <code>.جوینر</code> بفرست."
                )
                return

            bot_uname = getattr(chat, "username", None)
            join_targets, verify_btn = parse_joiner_buttons(target_msg, bot_uname)
            if not join_targets and verify_btn is None:
                await _safe_delete_event()
                await self._notify_owner_private(
                    "⚠️ لینک عضویت یا دکمه تایید معتبری روی این پیام پیدا نشد."
                )
                return

            self._last_run_monotonic = time.monotonic()
            self._active_cancel_event = asyncio.Event()

            async def _set_status_msg(status_text: str) -> None:
                try:
                    await event.edit(status_text)
                except Exception:
                    pass

            try:
                bot_chat_id = int(getattr(chat, "id", 0) or getattr(event, "chat_id", 0) or 0)
                owner_tg = await self._resolve_owner_tg()
                if bot_chat_id:
                    try:
                        cancelled_stale = await db.cancel_pending_joiner_leaves_for_bot(
                            self.user_id, bot_chat_id
                        )
                        if cancelled_stale:
                            self.logger.warning(
                                "joiner cancelled_stale_leaves user_id=%s bot_id=%s count=%s",
                                self.user_id,
                                bot_chat_id,
                                cancelled_stale,
                            )
                    except Exception:
                        pass

                feat_entry = await db.get_feature_entry(self.user_id, "joiner")
                auto_save = bool(((feat_entry or {}).get("config_json") or {}).get("auto_save", False))

                all_newly_joined: list[dict] = []
                seen_all_pids: set[int] = set()
                all_already_cnt = 0
                all_already_titles: list[str] = []
                all_req_cnt = 0
                all_skipped_cnt = 0
                total_flood_slept = 0
                flood_wait_sec: int | None = None
                channels_full = False
                cancelled_by_user = False

                verify_status = ""
                verify_answer = ""
                verify_executed = False
                captured_media: list = []
                saved_media = 0
                skipped_media = 0
                rounds_completed = 0

                current_links = list(join_targets)
                current_verify = verify_btn
                current_target_msg = target_msg
                prev_links_key: tuple[tuple[str, str], ...] | None = None
                round_num = 1

                await _set_status_msg(f"⏳ در حال انجام عملیات جوینر ({len(current_links)} لینک)...")

                while True:
                    rounds_completed = round_num
                    round_newly_count = 0

                    if current_links:
                        join_res = await self._join_targets_safely(
                            current_links,
                            status_cb=_set_status_msg,
                            initial_flood_slept=total_flood_slept,
                        )
                        for item in join_res["newly_joined"]:
                            pid = abs(int(item.get("peer_id") or 0))
                            if pid > 0 and pid not in seen_all_pids:
                                seen_all_pids.add(pid)
                                all_newly_joined.append(item)
                                round_newly_count += 1
                        all_already_cnt += int(join_res["already_member_count"] or 0)
                        for t_item in (join_res.get("already_titles") or []):
                            if len(all_already_titles) < 5 and t_item not in all_already_titles:
                                all_already_titles.append(t_item)
                        all_req_cnt += int(join_res["requested_count"] or 0)
                        all_skipped_cnt += int(join_res["skipped_count"] or 0)
                        flood_wait_sec = join_res["flood_wait_sec"]
                        total_flood_slept = int(join_res.get("total_flood_slept") or total_flood_slept)
                        channels_full = channels_full or bool(join_res["channels_full"])
                        cancelled_by_user = bool(join_res.get("cancelled_by_user", False))

                        known_pids = [item["peer_id"] for item in join_res["newly_joined"]] + list(
                            join_res.get("already_peer_ids") or []
                        )
                        if known_pids:
                            try:
                                await db.cancel_pending_joiner_leaves_for_peers(self.user_id, known_pids)
                            except Exception:
                                pass

                    if cancelled_by_user:
                        await self._notify_owner_private("🛑 عملیات در حال انتظار جوینر لغو شد.")
                        return

                    if flood_wait_sec is not None or current_verify is None:
                        break

                    if JOIN_DELAY_MAX > 0:
                        lo = max(0.0, min(float(JOIN_DELAY_MIN), float(JOIN_DELAY_MAX)))
                        hi = max(lo, float(JOIN_DELAY_MAX))
                        if await self._wait_or_cancel(random.uniform(lo, hi)):
                            await self._notify_owner_private("🛑 عملیات در حال انتظار جوینر لغو شد.")
                            return

                    after_msg_id = max(cmd_msg_id, int(getattr(current_target_msg, "id", 0) or 0))
                    round_media: list = []
                    round_new_inline_msgs: list = []
                    last_arrival = [time.monotonic()]
                    listener = None

                    async def _on_bot_incoming(ev_in) -> None:
                        m_in = getattr(ev_in, "message", None)
                        if m_in is None:
                            return
                        if int(getattr(m_in, "id", 0) or 0) <= after_msg_id:
                            return
                        if _has_inline_rows(m_in):
                            round_new_inline_msgs.append(m_in)
                        if len(round_media) < CAPTURE_MAX_MEDIA and _is_valid_capturable_media(m_in):
                            round_media.append(m_in)
                            last_arrival[0] = time.monotonic()

                    if callable(getattr(self.client, "add_event_handler", None)):
                        listener = _on_bot_incoming
                        self.client.add_event_handler(
                            listener,
                            events.NewMessage(chats=bot_chat_id, incoming=True),
                        )

                    round_verify_ok = False
                    round_answer = ""
                    try:
                        verify_retried = False
                        while True:
                            try:
                                if current_verify["kind"] == "callback":
                                    click_res = await current_target_msg.click(
                                        current_verify["row"], current_verify["col"]
                                    )
                                    verify_status = "✅ دکمه تایید زده شد"
                                    raw_ans = str(getattr(click_res, "message", None) or "").strip()
                                    if raw_ans:
                                        round_answer = raw_ans[:180]
                                        verify_answer = round_answer
                                else:
                                    payload = current_verify["payload"]
                                    await self.client.send_message(chat, f"/start {payload}")
                                    verify_status = "✅ تایید مجدد ارسال شد"
                                verify_executed = True
                                round_verify_ok = True
                                break
                            except (asyncio.TimeoutError, TimeoutError, BotResponseTimeoutError):
                                verify_status = "✅ دکمه تایید زده شد"
                                verify_executed = True
                                round_verify_ok = True
                                break
                            except FloodWaitError as fw:
                                wait_sec = int(getattr(fw, "seconds", 0) or 1)
                                self.logger.warning(
                                    "joiner flood_wait user_id=%s kind=%s seconds=%s total_slept=%s",
                                    self.user_id,
                                    f"verify_{current_verify['kind']}",
                                    wait_sec,
                                    total_flood_slept,
                                )
                                if (
                                    not verify_retried
                                    and wait_sec <= MAX_AUTO_WAIT_FLOOD_SECONDS
                                    and (total_flood_slept + wait_sec + 1) <= MAX_TOTAL_FLOOD_WAIT_SECONDS
                                ):
                                    sleep_sec = max(1, wait_sec + 1)
                                    self.logger.info(
                                        f"Joiner verify kind={current_verify['kind']} wait={wait_sec}s sleep={sleep_sec}s "
                                        "retry=1/1 outcome=flood_retry"
                                    )
                                    await _set_status_msg(
                                        f"⏳ محدودیت تلگرام ({_format_wait_duration_fa(wait_sec)} صبر کن — بعدش خودکار ادامه می‌دم)..."
                                    )
                                    if await self._wait_or_cancel(sleep_sec):
                                        cancelled_by_user = True
                                        break
                                    total_flood_slept += sleep_sec
                                    verify_retried = True
                                    await _set_status_msg("⏳ در حال ادامه عملیات جوینر...")
                                    continue
                                flood_wait_sec = wait_sec
                                break
                            except Exception as exc:
                                act = "کلیک دکمه تایید" if current_verify["kind"] == "callback" else "ارسال تایید"
                                verify_status = f"⚠️ تایید: {html.escape(humanize_error(exc, action=act))}"
                                break

                        if cancelled_by_user:
                            await self._notify_owner_private("🛑 عملیات در حال انتظار جوینر لغو شد.")
                            return

                        if round_verify_ok and flood_wait_sec is None:
                            check_budget = float(POST_VERIFY_CHECK_SECONDS)
                            if auto_save:
                                check_budget = max(check_budget, float(CAPTURE_WINDOW_SECONDS))
                            start_wait = time.monotonic()
                            while (time.monotonic() - start_wait) < check_budget:
                                if len(round_media) >= CAPTURE_MAX_MEDIA:
                                    break
                                if round_media:
                                    if auto_save:
                                        if (time.monotonic() - last_arrival[0]) >= CAPTURE_IDLE_SECONDS:
                                            break
                                    else:
                                        break
                                elif (time.monotonic() - start_wait) >= float(POST_VERIFY_CHECK_SECONDS):
                                    if not auto_save or round_new_inline_msgs:
                                        break
                                rem = check_budget - (time.monotonic() - start_wait)
                                if rem <= 0:
                                    break
                                await asyncio.sleep(min(0.25, rem))
                    finally:
                        if listener is not None and callable(getattr(self.client, "remove_event_handler", None)):
                            try:
                                self.client.remove_event_handler(listener)
                            except Exception:
                                pass

                    if round_media:
                        captured_media.extend(round_media[:CAPTURE_MAX_MEDIA])
                        if auto_save:
                            saved_media, skipped_media = await self._save_captured_media(
                                chat, captured_media
                            )
                        break

                    if round_num >= MAX_VERIFY_ROUNDS or not round_verify_ok or flood_wait_sec is not None:
                        break

                    # بررسی نیاز به مرحله‌ی بعدی (ویرایش پیام دکمه‌دار یا پیام جدید با لینک‌های باقی‌مانده)
                    fresh_msg = None
                    cur_mid = int(getattr(current_target_msg, "id", 0) or 0)
                    if cur_mid > 0 and callable(getattr(self.client, "get_messages", None)):
                        try:
                            res_m = await self.client.get_messages(bot_chat_id, ids=cur_mid)
                            fresh_msg = res_m[0] if isinstance(res_m, list) else res_m
                        except Exception:
                            fresh_msg = None

                    picked_msg = None
                    next_links: list[tuple[str, str]] = []
                    next_verify: dict | None = None
                    picked_from_new_inline = False

                    for cand_msg in reversed(round_new_inline_msgs):
                        nl, nv = parse_joiner_buttons(cand_msg, bot_uname)
                        if nl:
                            picked_msg = cand_msg
                            next_links = nl
                            next_verify = nv
                            picked_from_new_inline = True
                            break

                    if picked_msg is None and fresh_msg is not None:
                        nl, nv = parse_joiner_buttons(fresh_msg, bot_uname)
                        if nl:
                            picked_msg = fresh_msg
                            next_links = nl
                            next_verify = nv

                    if picked_msg is None or not next_links:
                        break

                    links_changed = tuple(next_links) != tuple(current_links)
                    ans_low = round_answer.lower()
                    ans_incomplete = any(kw in ans_low for kw in _INCOMPLETE_ANSWER_KWS)
                    if not (links_changed or picked_from_new_inline or ans_incomplete):
                        break

                    next_key = tuple(next_links)
                    cur_key = tuple(current_links)
                    if round_num >= 2 and round_newly_count == 0 and (
                        next_key == cur_key or next_key == prev_links_key
                    ):
                        self.logger.warning(
                            "joiner verify_loop_break_no_progress user_id=%s round=%s remaining=%s",
                            self.user_id,
                            round_num,
                            len(next_links),
                        )
                        break

                    prev_links_key = cur_key
                    current_target_msg = picked_msg
                    current_links = next_links
                    current_verify = next_verify or current_verify
                    round_num += 1
                    self.logger.warning(
                        "joiner multi_round user_id=%s next_round=%s remaining_links=%s",
                        self.user_id,
                        round_num,
                        len(current_links),
                    )
                    await _set_status_msg(
                        f"🔄 {len(current_links)} لینک باقی‌مانده پیدا شد؛ ادامه عضویت (مرحله {round_num})..."
                    )

                scheduled_cnt = 0
                if leave_minutes is not None and all_newly_joined and not cancelled_by_user:
                    leave_at = datetime.now(timezone.utc) + timedelta(minutes=int(leave_minutes))
                    created = await db.create_joiner_scheduled_leaves(
                        self.user_id,
                        owner_tg,
                        all_newly_joined,
                        leave_at,
                        source_bot_id=bot_chat_id or None,
                    )
                    scheduled_cnt = len(created)

                bot_label = html.escape(
                    str(
                        getattr(chat, "first_name", None)
                        or (f"@{bot_uname}" if bot_uname else str(bot_chat_id))
                    )[:64]
                )
                lines = [f"🔗 <b>گزارش جوینر خودکار</b> — {bot_label}\n"]
                joined_titles = [
                    str(item.get("title") or "").strip()[:48]
                    for item in all_newly_joined
                    if str(item.get("title") or "").strip()
                ]
                if joined_titles:
                    shown_titles = joined_titles[:5]
                    j_str = "، ".join(f"\u2068{html.escape(t)}\u2069" for t in shown_titles)
                    extra_cnt = len(all_newly_joined) - len(shown_titles)
                    extra_str = f" و {extra_cnt} مورد دیگر" if extra_cnt > 0 else ""
                    lines.append(f"• عضویت جدید: <b>{len(all_newly_joined)}</b> ({j_str}{extra_str})")
                else:
                    lines.append(f"• عضویت جدید: <b>{len(all_newly_joined)}</b>")
                if all_already_cnt:
                    if all_already_titles:
                        titles_str = "، ".join(
                            f"\u2068{html.escape(t)}\u2069" for t in all_already_titles[:5]
                        )
                        lines.append(f"• عضو قبلی (دست‌نخورده): <b>{all_already_cnt}</b> ({titles_str})")
                    else:
                        lines.append(f"• عضو قبلی (دست‌نخورده): <b>{all_already_cnt}</b>")
                if all_req_cnt:
                    lines.append(f"• درخواست عضویت ارسال‌شده: <b>{all_req_cnt}</b>")
                if all_skipped_cnt:
                    lines.append(f"• ردشده/منقضی: <b>{all_skipped_cnt}</b>")
                if rounds_completed > 1:
                    lines.append(f"• 🔄 تکمیل عضویت در {rounds_completed} مرحله انجام شد.")
                if verify_status:
                    lines.append(f"• {verify_status}")
                if verify_answer:
                    lines.append(f"• 💬 پاسخ دکمه تایید: \u2068{html.escape(verify_answer)}\u2069")
                if scheduled_cnt > 0:
                    lines.append(
                        f"• ⏱ خروج خودکار تا <b>{int(leave_minutes)} دقیقه</b> دیگر برای <b>{scheduled_cnt}</b> چت ثبت شد "
                        "(لغو: <code>.جوینر لغو</code>)"
                    )
                elif leave_minutes is not None and not all_newly_joined:
                    lines.append("• خروج خودکار ثبت نشد (عضویت جدیدی انجام نشد).")
                if auto_save and verify_executed:
                    if saved_media or skipped_media:
                        lines.append(
                            f"• 📥 ذخیره‌ی خودکار محتوا: <b>{saved_media}</b> ذخیره شد"
                            + (f" ({skipped_media} مورد رد شد)" if skipped_media else "")
                        )
                    else:
                        lines.append("• 📥 ذخیره‌ی خودکار فعال بود؛ مدیایی از ربات دریافت نشد.")
                elif not auto_save and captured_media:
                    lines.append(f"• 📥 {len(captured_media)} مدیا از ربات دریافت شد.")
                if channels_full:
                    lines.append("• ⚠️ ظرفیت کانال‌های اکانت پر شده است (مابقی متوقف شد).")
                if flood_wait_sec is not None:
                    lines.append(
                        f"• ⏳ محدودیت موقت تلگرام: حدود <b>{_format_wait_duration_fa(flood_wait_sec)}</b> صبر کن."
                    )

                await self._notify_owner_private("\n".join(lines))
            finally:
                self._active_cancel_event = None
                await _safe_delete_event()
