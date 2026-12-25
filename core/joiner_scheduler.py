"""
زمان‌بند پس‌زمینه‌ی خروج خودکار جوینر (Phase 25):
  • حلقه‌ی پس‌زمینه‌ی تکی هر ۳۰ ثانیه با دسته‌بندی به ازای هر کاربر (`LIMIT 15`)
  • تاخیر تصادفی ۱.۲ تا ۲.۸ ثانیه بین خروج‌های متوالی همان کاربر برای جلوگیری از Flood/Ban
  • محافظ سه‌گانه پیش از خروج: آیدی عددی ثبت‌شده، محافظت از `StorageTarget` (هم علامت‌دار `-100...` هم بی‌علامت)، و لغو خروج در صورت مالک/ادمین بودن
  • بازگردانی ردیف‌های معلق `leaving` در startup و به تعویق انداختن همه‌ی ردیف‌های باقی‌مانده‌ی کاربر هنگام `FloodWaitError`
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import html
import logging
import random
import time
import weakref

from telethon.errors import ChannelPrivateError, FloodWaitError, UserNotParticipantError
from telethon.tl import types as tl_types
from telethon.tl.functions.channels import GetChannelsRequest, LeaveChannelRequest
from telethon.tl.functions.messages import DeleteChatUserRequest

from core import client_manager, runtime
from database import db

logger = logging.getLogger("core.joiner_scheduler")

LEAVE_DELAY_MIN: float = 1.2
LEAVE_DELAY_MAX: float = 2.8
POLL_INTERVAL_SECONDS: float = 30.0
BATCH_LIMIT: int = 15
PURGE_INTERVAL_SECONDS: float = 3600.0
PURGE_RETENTION_DAYS: int = 7

_LOOP_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)
_task: asyncio.Task | None = None
_last_purge_mono: float = 0.0


def _get_tick_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lk = _LOOP_LOCKS.get(loop)
    if lk is None:
        lk = asyncio.Lock()
        _LOOP_LOCKS[loop] = lk
    return lk


def _as_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _peer_id_variants(peer_id: int) -> set[int]:
    """تبدیل شناسه خام به هر سه حالت مثبت، منفی گروه و -100 برای تطابق دقیق با StorageTarget."""
    canon = db._normalize_raw_peer_id(int(peer_id))
    if canon <= 0:
        return {0}
    return {canon, -canon, int(f"-100{canon}")}


async def _notify_pv(telegram_id: int, text_html: str) -> None:
    if not telegram_id:
        return
    try:
        await runtime.notify_user(int(telegram_id), text_html, parse_mode="HTML")
    except Exception as exc:
        logger.debug(f"Joiner leave PV notify skipped tg={telegram_id}: {type(exc).__name__}")


async def _is_channel_owner_or_admin(client, inp_ch: tl_types.InputChannel) -> bool:
    """بررسی زنده برای این‌که کاربر سازنده یا ادمین کانال نباشد."""
    try:
        res = await client(GetChannelsRequest([inp_ch]))
    except (ChannelPrivateError, UserNotParticipantError):
        return False
    except Exception as exc:
        logger.debug(f"GetChannelsRequest on leave check skipped: {type(exc).__name__}")
        return False
    chats = getattr(res, "chats", None) or []
    for ch in chats:
        if getattr(ch, "creator", False) or getattr(ch, "admin_rights", None) is not None:
            return True
    return False


async def tick_once(
    *,
    now_utc: datetime | None = None,
    active_clients: dict | None = None,
    force_purge: bool = False,
) -> int:
    """اجرای یک تیک زمان‌بند خروج خودکار."""
    global _last_purge_mono
    now = _as_utc(now_utc)
    processed = 0

    async with _get_tick_lock():
        due_rows = await db.claim_due_joiner_leaves(now, limit=BATCH_LIMIT)
        by_user: dict[int, list] = {}
        for row in due_rows:
            by_user.setdefault(int(row.user_id), []).append(row)

        clients_map = active_clients if active_clients is not None else client_manager.active_clients

        for user_id, rows in by_user.items():
            client = clients_map.get(user_id) if isinstance(clients_map, dict) else None
            is_conn = True
            if client is None:
                is_conn = False
            elif hasattr(client, "is_connected") and callable(client.is_connected):
                try:
                    is_conn = bool(client.is_connected())
                except Exception:
                    is_conn = False

            if not is_conn:
                for row in rows:
                    next_attempts = int(row.attempts or 0) + 1
                    if next_attempts >= 12:
                        await db.mark_joiner_leave_result(
                            int(row.id),
                            "failed",
                            last_error="client_offline",
                            increment_attempts=True,
                        )
                    else:
                        await db.mark_joiner_leave_result(
                            int(row.id),
                            "pending",
                            leave_at=now + timedelta(seconds=120),
                            last_error="client_offline",
                            increment_attempts=True,
                        )
                continue

            storage_ids = await db.list_user_storage_target_ids(user_id)
            owner_tg_id = int(rows[0].telegram_id)
            left_titles: list[str] = []

            for idx, row in enumerate(rows):
                if idx > 0 and LEAVE_DELAY_MAX > 0:
                    lo = max(0.0, min(float(LEAVE_DELAY_MIN), float(LEAVE_DELAY_MAX)))
                    hi = max(lo, float(LEAVE_DELAY_MAX))
                    await asyncio.sleep(random.uniform(lo, hi))

                rid = int(row.id)
                try:
                    if _peer_id_variants(int(row.peer_id)) & storage_ids:
                        await db.mark_joiner_leave_result(
                            rid,
                            "cancelled",
                            last_error="protected_storage_target",
                        )
                        processed += 1
                        continue

                    ptype = str(row.peer_type or "channel")
                    if ptype == "channel":
                        if row.access_hash is None:
                            await db.mark_joiner_leave_result(
                                rid,
                                "failed",
                                last_error="missing_access_hash",
                            )
                            processed += 1
                            continue
                        inp_ch = tl_types.InputChannel(
                            channel_id=int(row.peer_id),
                            access_hash=int(row.access_hash),
                        )
                        if await _is_channel_owner_or_admin(client, inp_ch):
                            await db.mark_joiner_leave_result(
                                rid,
                                "cancelled",
                                last_error="owner_or_admin",
                            )
                            processed += 1
                            continue
                        await client(LeaveChannelRequest(inp_ch))
                    else:
                        await client(
                            DeleteChatUserRequest(
                                chat_id=int(row.peer_id),
                                user_id=tl_types.InputUserSelf(),
                            )
                        )

                    await db.mark_joiner_leave_result(rid, "left")
                    title = str(row.chat_title or "").strip() or str(row.peer_id)
                    left_titles.append(title)
                    processed += 1

                except (UserNotParticipantError, ChannelPrivateError):
                    await db.mark_joiner_leave_result(rid, "left")
                    processed += 1

                except FloodWaitError as fw:
                    wait_sec = int(getattr(fw, "seconds", 0) or 1)
                    retry_at = now + timedelta(seconds=wait_sec + 10)
                    for rem_row in rows[idx:]:
                        await db.mark_joiner_leave_result(
                            int(rem_row.id),
                            "pending",
                            leave_at=retry_at,
                            last_error="FloodWaitError",
                        )
                    mins = max(1, (wait_sec + 59) // 60)
                    await _notify_pv(
                        owner_tg_id,
                        f"⏳ تلگرام خروج خودکار را موقتاً محدود کرد؛ ادامه‌ی خروج حدود <b>{mins} دقیقه</b> دیگر انجام می‌شود.",
                    )
                    break

                except Exception as exc:
                    err_name = type(exc).__name__
                    logger.warning(
                        f"Joiner auto-leave error id={rid} user={user_id}: {err_name}: {exc}"
                    )
                    next_attempts = int(row.attempts or 0) + 1
                    if next_attempts >= 3:
                        await db.mark_joiner_leave_result(
                            rid,
                            "failed",
                            last_error=err_name,
                            increment_attempts=True,
                        )
                    else:
                        await db.mark_joiner_leave_result(
                            rid,
                            "pending",
                            leave_at=now + timedelta(seconds=120),
                            last_error=err_name,
                            increment_attempts=True,
                        )
                    processed += 1

            if left_titles:
                shown = "، ".join(html.escape(t) for t in left_titles[:4])
                extra = f" و {len(left_titles) - 4} مورد دیگر" if len(left_titles) > 4 else ""
                await _notify_pv(
                    owner_tg_id,
                    f"🚪 <b>خروج خودکار جوینر</b>\nاز <b>{len(left_titles)}</b> چت خارج شدم ({shown}{extra}).",
                )

        mono_now = time.monotonic()
        if (
            force_purge
            or _last_purge_mono == 0.0
            or (mono_now - _last_purge_mono) >= PURGE_INTERVAL_SECONDS
        ):
            _last_purge_mono = mono_now
            try:
                await db.purge_old_joiner_leaves(days=PURGE_RETENTION_DAYS, now_utc=now)
            except Exception as exc:
                logger.debug(f"Joiner purge skipped: {exc}")

    return processed


async def _loop() -> None:
    try:
        recovered = await db.recover_leaving_joiner_tasks()
        if recovered:
            logger.info(f"Recovered {recovered} interrupted joiner leaving rows")
    except Exception as exc:
        logger.warning(f"Joiner startup recovery failed: {exc}")

    while True:
        try:
            await tick_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(f"Joiner tick failed: {type(exc).__name__}: {exc}")
        await asyncio.sleep(POLL_INTERVAL_SECONDS)


def start() -> None:
    """شروع تسک پس‌زمینه‌ی خروج خودکار جوینر."""
    global _task
    if _task is not None and not _task.done():
        return
    _task = asyncio.create_task(_loop(), name="joiner_scheduler")
    logger.info("Joiner scheduler started (30s interval)")


async def stop() -> None:
    """توقف تمیز زمان‌بند خروج خودکار."""
    global _task
    task = _task
    _task = None
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception:
        pass
    logger.info("Joiner scheduler stopped")
