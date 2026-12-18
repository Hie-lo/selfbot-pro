"""
زمان‌بند سبک یادآور هوشمند (Phase 13):
  • یک حلقه‌ی پس‌زمینه‌ی تکی هر ۳۰ ثانیه با کوئری دسته‌ای `LIMIT 25` و فاصله‌ی ۰.۰۵ ثانیه بین ارسال‌ها
  • ضدتکرار سه‌لایه: قفل تیک (`asyncio.Lock`) + `in_flight_ids` + تغییر اتمیک وضعیت به `sending` و بازیابی کرش در استارت‌آپ
  • ارسال به پی‌وی ربات اصلی با فال‌بک به Saved Messages (`"me"`) سلف‌بات متصل + پاک‌سازی خودکار ردیف‌های > ۱۴ روز
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import html
import logging
import time
import weakref

from core import client_manager, runtime
from core.reminder_parser import TEHRAN_TZ
from database import db

logger = logging.getLogger("core.reminder_scheduler")

POLL_INTERVAL_SECONDS = 30.0
BATCH_LIMIT = 25
SEND_PACING_SECONDS = 0.05
PURGE_INTERVAL_SECONDS = 3600.0
PURGE_RETENTION_DAYS = 14

_LOOP_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)
_in_flight_ids: set[int] = set()
_task: asyncio.Task | None = None
_last_purge_mono: float = 0.0


def _get_tick_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lk = _LOOP_LOCKS.get(loop)
    if lk is None:
        lk = asyncio.Lock()
        _LOOP_LOCKS[loop] = lk
    return lk


def _format_alert_message(rem: dict, *, is_pre_alert: bool) -> str:
    trig = rem["trigger_at_utc"]
    if trig.tzinfo is None:
        trig = trig.replace(tzinfo=timezone.utc)
    hhmm = trig.astimezone(TEHRAN_TZ).strftime("%H:%M")
    escaped_task = html.escape(str(rem.get("task_text") or "یادآوری"))
    if is_pre_alert:
        return f"⏳ <b>۳۰ دقیقه تا یادآوری (ساعت {hhmm})</b>\n<blockquote>{escaped_task}</blockquote>"
    return f"⏰ <b>یادآوری (ساعت {hhmm})</b>\nاومدم یادت بیارم:\n<blockquote>{escaped_task}</blockquote>"


async def _deliver_one(
    rem: dict,
    *,
    bot=None,
    active_clients: dict | None = None,
) -> bool:
    is_pre = rem.get("pre_alert_at_utc") is not None and not bool(rem.get("pre_alert_sent"))
    msg_html = _format_alert_message(rem, is_pre_alert=is_pre)
    tg_id = int(rem["telegram_id"])
    uid = int(rem["user_id"])

    bot_obj = bot if bot is not None else runtime.bot
    if bot_obj is not None and tg_id:
        try:
            await bot_obj.send_message(
                chat_id=tg_id,
                text=msg_html,
                parse_mode="HTML",
            )
            return True
        except Exception as exc:
            logger.debug(f"Reminder bot PV failed rid={rem['id']} tg={tg_id}: {type(exc).__name__}")

    clients_map = active_clients if active_clients is not None else client_manager.active_clients
    sb_client = clients_map.get(uid) if isinstance(clients_map, dict) else None
    if sb_client is not None:
        try:
            await sb_client.send_message("me", msg_html, parse_mode="html")
            return True
        except Exception as exc:
            logger.debug(f"Reminder Saved Messages failed rid={rem['id']} uid={uid}: {type(exc).__name__}")

    return False


async def run_tick(
    *,
    now_utc: datetime | None = None,
    bot=None,
    active_clients: dict | None = None,
    force_purge: bool = False,
) -> int:
    """اجرای یک تیک زمان‌بند (ایمن با قفل تیک و ضدتکرار برای هر ردیف)."""
    global _last_purge_mono
    now = datetime.now(timezone.utc) if now_utc is None else now_utc
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)

    processed = 0
    async with _get_tick_lock():
        due_rows = await db.claim_due_reminders(now, limit=BATCH_LIMIT)
        for idx, rem in enumerate(due_rows):
            rid = int(rem["id"])
            if rid in _in_flight_ids:
                continue
            _in_flight_ids.add(rid)
            try:
                is_pre = (
                    rem.get("pre_alert_at_utc") is not None
                    and not bool(rem.get("pre_alert_sent"))
                )
                delivered = await _deliver_one(
                    rem, bot=bot, active_clients=active_clients
                )
                if delivered:
                    outcome = "pre_alert_done" if is_pre else "sent"
                else:
                    outcome = "failed"
                await db.complete_reminder_delivery(rid, outcome=outcome)
                processed += 1
            except Exception as exc:
                logger.warning(f"Reminder delivery error rid={rid}: {type(exc).__name__}: {exc}")
                try:
                    await db.complete_reminder_delivery(rid, outcome="failed")
                except Exception:
                    pass
            finally:
                _in_flight_ids.discard(rid)

            if idx + 1 < len(due_rows) and SEND_PACING_SECONDS > 0:
                await asyncio.sleep(SEND_PACING_SECONDS)

        mono_now = time.monotonic()
        if force_purge or _last_purge_mono == 0.0 or (mono_now - _last_purge_mono) >= PURGE_INTERVAL_SECONDS:
            _last_purge_mono = mono_now
            try:
                await db.purge_old_reminders(PURGE_RETENTION_DAYS, now_utc=now)
            except Exception as exc:
                logger.debug(f"Reminder purge skipped: {exc}")

    return processed


async def _loop() -> None:
    try:
        recovered = await db.recover_sending_reminders()
        if recovered:
            logger.info(f"Recovered {recovered} orphaned sending reminders")
    except Exception as exc:
        logger.warning(f"Reminder startup recovery failed: {exc}")

    while True:
        try:
            await run_tick()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(f"Reminder tick failed: {type(exc).__name__}: {exc}")
        await asyncio.sleep(POLL_INTERVAL_SECONDS)


def start() -> None:
    """شروع تسک پس‌زمینه‌ی یادآور در استارت ربات."""
    global _task
    if _task is not None and not _task.done():
        return
    _task = asyncio.create_task(_loop(), name="reminder_scheduler")
    logger.info("Reminder scheduler started (30s interval)")


async def stop() -> None:
    """توقف تمیز زمان‌بند در خاموشی ربات."""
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
    logger.info("Reminder scheduler stopped")
