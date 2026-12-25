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


def parse_joiner_buttons(
    msg,
    bot_username: str | None = None,
) -> tuple[list[tuple[str, str]], dict | None]:
    """استخراج امن لینک‌های عضویت کانال/گروه و دکمه‌ی تایید از پیام دکمه‌دار."""
    bot_uname_lower = (bot_username or "").strip().lstrip("@").lower()
    rm = getattr(msg, "reply_markup", None)
    if isinstance(rm, tl_types.ReplyKeyboardMarkup):
        return [], None
    rows = getattr(rm, "rows", None) or []

    join_targets: list[tuple[str, str]] = []
    seen_invites: set[str] = set()
    seen_public: set[str] = set()
    verify_candidates: list[dict] = []

    for r_idx, row in enumerate(rows):
        btns = getattr(row, "buttons", None) or []
        for b_idx, btn in enumerate(btns):
            label = str(getattr(btn, "text", "") or "").strip()
            url = getattr(btn, "url", None)
            data = getattr(btn, "data", None)

            if isinstance(url, str) and url.strip():
                u = url.strip()
                m_inv = _INVITE_URL_RE.match(u) or _TG_INVITE_RE.match(u)
                if m_inv:
                    inv_hash = m_inv.group(1)
                    if inv_hash not in seen_invites and len(join_targets) < MAX_JOIN_LINKS_PER_RUN:
                        seen_invites.add(inv_hash)
                        join_targets.append(("invite", inv_hash))
                    continue

                same_start = _extract_same_bot_start(u, bot_uname_lower)
                if same_start is not None:
                    verify_candidates.append({
                        "kind": "start",
                        "row": r_idx,
                        "col": b_idx,
                        "label": label,
                        "payload": same_start,
                    })
                    continue

                m_pub = _PUBLIC_URL_RE.match(u) or _TG_RESOLVE_RE.match(u)
                if m_pub:
                    uname = m_pub.group(1)
                    low = uname.lower()
                    if low in _RESERVED_TG_PATHS or (bot_uname_lower and low == bot_uname_lower):
                        continue
                    if low not in seen_public and len(join_targets) < MAX_JOIN_LINKS_PER_RUN:
                        seen_public.add(low)
                        join_targets.append(("public", uname))
                    continue

            elif data is not None:
                verify_candidates.append({
                    "kind": "callback",
                    "row": r_idx,
                    "col": b_idx,
                    "label": label,
                })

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
    ) -> dict:
        """اجرای عضویت‌ها با تاخیر انسانی، صبر خودکار قابل‌لغو در FloodWait و ضدتکرار."""
        newly_joined: list[dict] = []
        already_member_count = 0
        already_titles: list[str] = []
        requested_count = 0
        skipped_count = 0
        flood_wait_sec: int | None = None
        total_flood_slept = 0
        channels_full = False
        cancelled_by_user = False

        def _record_already_title(obj) -> None:
            if len(already_titles) >= 5 or obj is None:
                return
            t_raw = str(getattr(obj, "title", None) or "").strip()
            if t_raw:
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
                        ]
                        picked = next(
                            (ch for ch in valid_chats if getattr(ch, "left", None) is not True),
                            None,
                        )
                        if picked is None and valid_chats:
                            picked = valid_chats[0]

                        if picked is not None:
                            ah = getattr(picked, "access_hash", None)
                            ptype = "channel" if ah is not None else "chat"
                            picked_title = str(getattr(picked, "title", "") or "")[:128]
                            newly_joined.append({
                                "peer_id": abs(int(picked.id)),
                                "access_hash": int(ah) if ah is not None else None,
                                "peer_type": ptype,
                                "title": picked_title,
                            })
                            self.logger.info(
                                f"Joiner target kind={kind} chat_id={getattr(picked, 'id', None)} "
                                f"title={picked_title[:48]!r} left={getattr(picked, 'left', None)} outcome=joined"
                            )
                        else:
                            self.logger.info(
                                f"Joiner target kind={kind} chat_id=None title='' left=None outcome=joined_no_chat"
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
                        _record_already_title(fresh)
                        already_member_count += 1
                        break

                    await self.client(JoinChannelRequest(fresh))
                    fresh_ah = getattr(fresh, "access_hash", None)
                    newly_joined.append({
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
                    _record_already_title(cur_chat)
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
                    self.logger.info(
                        f"Joiner target kind={kind} wait={wait_sec}s total_slept={total_flood_slept}s "
                        f"retries={retries_for_target} outcome=flood_abort"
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
                await _set_status_msg(f"⏳ در حال انجام عملیات جوینر ({len(join_targets)} لینک)...")

                join_res = await self._join_targets_safely(join_targets, status_cb=_set_status_msg)
                newly_joined = join_res["newly_joined"]
                already_cnt = join_res["already_member_count"]
                already_titles = join_res.get("already_titles") or []
                req_cnt = join_res["requested_count"]
                skipped_cnt = join_res["skipped_count"]
                flood_wait_sec = join_res["flood_wait_sec"]
                total_flood_slept = int(join_res.get("total_flood_slept") or 0)
                channels_full = join_res["channels_full"]
                cancelled_by_user = bool(join_res.get("cancelled_by_user", False))

                if cancelled_by_user:
                    await self._notify_owner_private("🛑 عملیات در حال انتظار جوینر لغو شد.")
                    return

                bot_chat_id = int(getattr(chat, "id", 0) or getattr(event, "chat_id", 0) or 0)
                owner_tg = await self._resolve_owner_tg()

                # بررسی auto_save و اجرای دکمه‌ی تایید
                feat_entry = await db.get_feature_entry(self.user_id, "joiner")
                auto_save = bool(((feat_entry or {}).get("config_json") or {}).get("auto_save", False))

                verify_status = ""
                verify_answer = ""
                verify_executed = False
                saved_media = 0
                skipped_media = 0

                if flood_wait_sec is None and verify_btn is not None:
                    if JOIN_DELAY_MAX > 0:
                        lo = max(0.0, min(float(JOIN_DELAY_MIN), float(JOIN_DELAY_MAX)))
                        hi = max(lo, float(JOIN_DELAY_MAX))
                        if await self._wait_or_cancel(random.uniform(lo, hi)):
                            await self._notify_owner_private("🛑 عملیات در حال انتظار جوینر لغو شد.")
                            return

                    after_msg_id = max(cmd_msg_id, int(getattr(target_msg, "id", 0) or 0))
                    captured: list = []
                    last_arrival = [time.monotonic()]
                    listener = None

                    if auto_save:
                        async def _on_bot_media(ev_in) -> None:
                            m_in = getattr(ev_in, "message", None)
                            if m_in is None:
                                return
                            if int(getattr(m_in, "id", 0) or 0) <= after_msg_id:
                                return
                            if len(captured) >= CAPTURE_MAX_MEDIA:
                                return
                            if _is_valid_capturable_media(m_in):
                                captured.append(m_in)
                                last_arrival[0] = time.monotonic()

                        listener = _on_bot_media
                        self.client.add_event_handler(
                            listener,
                            events.NewMessage(chats=bot_chat_id, incoming=True),
                        )

                    try:
                        verify_retried = False
                        while True:
                            try:
                                if verify_btn["kind"] == "callback":
                                    click_res = await target_msg.click(verify_btn["row"], verify_btn["col"])
                                    verify_status = "✅ دکمه تایید زده شد"
                                    raw_ans = str(getattr(click_res, "message", None) or "").strip()
                                    if raw_ans:
                                        verify_answer = raw_ans[:180]
                                else:
                                    payload = verify_btn["payload"]
                                    await self.client.send_message(chat, f"/start {payload}")
                                    verify_status = "✅ تایید مجدد ارسال شد"
                                verify_executed = True
                                break
                            except (asyncio.TimeoutError, TimeoutError, BotResponseTimeoutError):
                                verify_status = "✅ دکمه تایید زده شد"
                                verify_executed = True
                                break
                            except FloodWaitError as fw:
                                wait_sec = int(getattr(fw, "seconds", 0) or 1)
                                self.logger.warning(
                                    "joiner flood_wait user_id=%s kind=%s seconds=%s total_slept=%s",
                                    self.user_id,
                                    f"verify_{verify_btn['kind']}",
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
                                        f"Joiner verify kind={verify_btn['kind']} wait={wait_sec}s sleep={sleep_sec}s "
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
                                act = "کلیک دکمه تایید" if verify_btn["kind"] == "callback" else "ارسال تایید"
                                verify_status = f"⚠️ تایید: {html.escape(humanize_error(exc, action=act))}"
                                break

                        if cancelled_by_user:
                            await self._notify_owner_private("🛑 عملیات در حال انتظار جوینر لغو شد.")
                            return

                        if auto_save and verify_executed and flood_wait_sec is None:
                            start_wait = time.monotonic()
                            while (time.monotonic() - start_wait) < CAPTURE_WINDOW_SECONDS:
                                if len(captured) >= CAPTURE_MAX_MEDIA:
                                    break
                                if captured and (time.monotonic() - last_arrival[0]) >= CAPTURE_IDLE_SECONDS:
                                    break
                                await asyncio.sleep(0.25)
                    finally:
                        if listener is not None:
                            try:
                                self.client.remove_event_handler(listener)
                            except Exception:
                                pass

                    if auto_save and verify_executed and captured:
                        saved_media, skipped_media = await self._save_captured_media(chat, captured)

                scheduled_cnt = 0
                if leave_minutes is not None and newly_joined:
                    leave_at = datetime.now(timezone.utc) + timedelta(minutes=int(leave_minutes))
                    created = await db.create_joiner_scheduled_leaves(
                        self.user_id,
                        owner_tg,
                        newly_joined,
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
                    for item in newly_joined
                    if str(item.get("title") or "").strip()
                ][:5]
                if joined_titles:
                    j_str = "، ".join(f"\u2068{html.escape(t)}\u2069" for t in joined_titles)
                    lines.append(f"• عضویت جدید: <b>{len(newly_joined)}</b> ({j_str})")
                else:
                    lines.append(f"• عضویت جدید: <b>{len(newly_joined)}</b>")
                if already_cnt:
                    if already_titles:
                        titles_str = "، ".join(f"\u2068{html.escape(t)}\u2069" for t in already_titles[:5])
                        lines.append(f"• عضو قبلی (دست‌نخورده): <b>{already_cnt}</b> ({titles_str})")
                    else:
                        lines.append(f"• عضو قبلی (دست‌نخورده): <b>{already_cnt}</b>")
                if req_cnt:
                    lines.append(f"• درخواست عضویت ارسال‌شده: <b>{req_cnt}</b>")
                if skipped_cnt:
                    lines.append(f"• ردشده/منقضی: <b>{skipped_cnt}</b>")
                if verify_status:
                    lines.append(f"• {verify_status}")
                if verify_answer:
                    lines.append(f"• 💬 پاسخ دکمه تایید: \u2068{html.escape(verify_answer)}\u2069")
                if scheduled_cnt > 0:
                    lines.append(
                        f"• ⏱ خروج خودکار تا <b>{int(leave_minutes)} دقیقه</b> دیگر برای <b>{scheduled_cnt}</b> چت ثبت شد "
                        "(لغو: <code>.جوینر لغو</code>)"
                    )
                elif leave_minutes is not None and not newly_joined:
                    lines.append("• خروج خودکار ثبت نشد (عضویت جدیدی انجام نشد).")
                if auto_save and verify_executed:
                    if saved_media or skipped_media:
                        lines.append(
                            f"• 📥 ذخیره‌ی خودکار محتوا: <b>{saved_media}</b> ذخیره شد"
                            + (f" ({skipped_media} مورد رد شد)" if skipped_media else "")
                        )
                    else:
                        lines.append("• 📥 ذخیره‌ی خودکار فعال بود؛ مدیایی از ربات دریافت نشد.")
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
