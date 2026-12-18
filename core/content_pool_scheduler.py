"""
زمان‌بند ارسال خودکار و ضدبلاک صف محتوای ادمین (Phase 14A):
  • بررسی هر ۶۰ ثانیه با قفل `asyncio.Lock` per-loop و پاک‌سازی کرش (`sending -> failed`)
  • رعایت ساعت سکوت تهران (`Asia/Tehran` / `UTC+03:30`) و سقف روزانه (`daily_cap`)
  • مهلت ۵ دقیقه‌ای پیش از ارسال خودکار (`queued_at_utc`) + backoff پانزده‌دقیقه‌ای در صف خالی بدون نوشتن در SSD
  • تراکنش‌های کوتاه (بستن نشست DB پیش از حلقه ارسال تلگرام) + circuit breaker روی FloodWait و خطاهای سراسری
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging
import time
import weakref

from telegram.error import BadRequest, Forbidden, RetryAfter

from core import runtime
from core.reminder_parser import TEHRAN_TZ
from database import db
from database.db import (
    compute_next_send_at_utc,
    is_in_quiet_hours,
    shift_out_of_quiet_hours,
)

logger = logging.getLogger("core.content_pool_scheduler")

POLL_INTERVAL_SECONDS = 60.0
MIN_QUEUED_AGE_SECONDS = 300
EMPTY_BACKOFF_SECONDS = 900.0
SEND_PACING_SECONDS = 0.06
MAX_SINGLE_RETRY_AFTER = 60.0
MAX_CONSECUTIVE_RETRY_AFTER = 3

_GLOBAL_BAD_REQUEST_SUBSTRINGS: tuple[str, ...] = (
    "parse entities",
    "wrong file identifier",
    "too long",
    "can't find end of the entity",
)

_LOOP_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)
_task: asyncio.Task | None = None
_manual_tasks: set[asyncio.Task] = set()
_empty_backoff_until: float = 0.0

__all__ = [
    "POLL_INTERVAL_SECONDS",
    "MIN_QUEUED_AGE_SECONDS",
    "EMPTY_BACKOFF_SECONDS",
    "SEND_PACING_SECONDS",
    "MAX_SINGLE_RETRY_AFTER",
    "MAX_CONSECUTIVE_RETRY_AFTER",
    "is_in_quiet_hours",
    "shift_out_of_quiet_hours",
    "compute_next_send_at_utc",
    "clear_empty_backoff",
    "reset_scheduler_state",
    "register_manual_task",
    "run_tick",
    "send_content_pool_item_now",
    "start",
    "stop",
]


def _get_tick_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lk = _LOOP_LOCKS.get(loop)
    if lk is None:
        lk = asyncio.Lock()
        _LOOP_LOCKS[loop] = lk
    return lk


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _tehran_day_bounds_utc(now_utc: datetime) -> tuple[datetime, datetime]:
    now_t = _as_utc(now_utc).astimezone(TEHRAN_TZ)
    start_t = datetime(now_t.year, now_t.month, now_t.day, 0, 0, 0, tzinfo=TEHRAN_TZ)
    end_t = start_t + timedelta(days=1)
    return start_t.astimezone(timezone.utc), end_t.astimezone(timezone.utc)


def clear_empty_backoff() -> None:
    """لغو backoff صف خالی هنگام افزودن یا تایید محتوای جدید."""
    global _empty_backoff_until
    _empty_backoff_until = 0.0


def reset_scheduler_state() -> None:
    """بازنشانی وضعیت حافظه موقت زمان‌بند (مناسب تست‌ها)."""
    clear_empty_backoff()


def register_manual_task(task: asyncio.Task) -> asyncio.Task:
    """ثبت تسک ارسال دستی برای لغو تمیز هنگام خاموشی سرور."""
    _manual_tasks.add(task)
    task.add_done_callback(_manual_tasks.discard)
    return task


def _is_global_bad_request(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(sub in msg for sub in _GLOBAL_BAD_REQUEST_SUBSTRINGS)


async def _deliver_item_payload(bot, tg_id: int, item: dict) -> None:
    mtype = str(item.get("media_type") or "text")
    fid = item.get("file_id")
    txt = item.get("text_html")
    pm = "HTML" if txt else None

    if mtype == "text":
        await bot.send_message(chat_id=tg_id, text=txt or "", parse_mode="HTML")
    elif mtype == "photo":
        await bot.send_photo(chat_id=tg_id, photo=fid, caption=txt, parse_mode=pm)
    elif mtype == "video":
        await bot.send_video(chat_id=tg_id, video=fid, caption=txt, parse_mode=pm)
    elif mtype == "animation":
        await bot.send_animation(chat_id=tg_id, animation=fid, caption=txt, parse_mode=pm)
    elif mtype == "document":
        await bot.send_document(chat_id=tg_id, document=fid, caption=txt, parse_mode=pm)
    elif mtype == "audio":
        await bot.send_audio(chat_id=tg_id, audio=fid, caption=txt, parse_mode=pm)
    elif mtype == "voice":
        await bot.send_voice(chat_id=tg_id, voice=fid, caption=txt, parse_mode=pm)
    else:
        raise ValueError(f"Unsupported media_type: {mtype!r}")


async def _broadcast_claimed_item(
    bot,
    item: dict,
    recipients: list[int],
) -> tuple[str, int, int, str | None]:
    sent_count = 0
    failed_count = 0
    consecutive_ra = 0
    total = len(recipients)

    for idx, tg_id in enumerate(recipients):
        try:
            await _deliver_item_payload(bot, tg_id, item)
            sent_count += 1
            consecutive_ra = 0
        except RetryAfter as exc:
            ra = float(getattr(exc, "retry_after", 0) or 0)
            consecutive_ra += 1
            if ra > MAX_SINGLE_RETRY_AFTER or consecutive_ra >= MAX_CONSECUTIVE_RETRY_AFTER:
                return "failed", sent_count, failed_count, f"flood_wait:{int(ra)}"
            await asyncio.sleep(max(0.0, ra) + 1.0)
            try:
                await _deliver_item_payload(bot, tg_id, item)
                sent_count += 1
                consecutive_ra = 0
            except RetryAfter as exc2:
                ra2 = float(getattr(exc2, "retry_after", 0) or 0)
                consecutive_ra += 1
                if ra2 > MAX_SINGLE_RETRY_AFTER or consecutive_ra >= MAX_CONSECUTIVE_RETRY_AFTER:
                    return "failed", sent_count, failed_count, f"flood_wait:{int(ra2)}"
                failed_count += 1
            except BadRequest as exc2:
                if _is_global_bad_request(exc2):
                    return "failed", sent_count, failed_count, str(exc2)[:200]
                failed_count += 1
            except Exception:
                failed_count += 1
        except BadRequest as exc:
            if _is_global_bad_request(exc):
                return "failed", sent_count, failed_count, str(exc)[:200]
            failed_count += 1
        except Forbidden:
            failed_count += 1
        except Exception:
            failed_count += 1

        if idx + 1 < total and SEND_PACING_SECONDS > 0:
            await asyncio.sleep(SEND_PACING_SECONDS)

    if total > 0 and sent_count == 0:
        return "failed", 0, failed_count, "all_recipients_failed"
    return "sent", sent_count, failed_count, None


async def run_tick(
    *,
    bot=None,
    now_utc: datetime | None = None,
    now_mono: float | None = None,
) -> str:
    """اجرای یک تیک زمان‌بند صف محتوا؛ وضعیت نتیجه تیک را برمی‌گرداند."""
    global _empty_backoff_until

    now = _as_utc(datetime.now(timezone.utc) if now_utc is None else now_utc)
    mono = time.monotonic() if now_mono is None else float(now_mono)

    async with _get_tick_lock():
        cfg = await db.get_content_pool_config()
        if not bool(cfg.get("enabled")):
            return "disabled"

        nxt = cfg.get("next_send_at_utc")
        if nxt is None:
            future_slot = compute_next_send_at_utc(cfg, now)
            await db.update_content_pool_config(next_send_at_utc=future_slot, now_utc=now)
            return "initialized_next"

        nxt_u = _as_utc(nxt)
        if now < nxt_u:
            return "waiting"

        if is_in_quiet_hours(now, cfg["quiet_start_hour"], cfg["quiet_end_hour"]):
            shifted = shift_out_of_quiet_hours(now, cfg)
            await db.update_content_pool_config(next_send_at_utc=shifted, now_utc=now)
            return "quiet_shifted"

        day_start, day_end = _tehran_day_bounds_utc(now)
        sent_today = await db.count_content_pool_sent_between(day_start, day_end)
        if sent_today >= int(cfg.get("daily_cap") or 1):
            deferred = shift_out_of_quiet_hours(day_end, cfg)
            await db.update_content_pool_config(next_send_at_utc=deferred, now_utc=now)
            return "daily_cap"

        if mono < _empty_backoff_until:
            return "empty_backoff"

        item = await db.claim_next_queued_content_item(
            min_age_seconds=MIN_QUEUED_AGE_SECONDS, now_utc=now
        )
        if item is None:
            if not await db.has_any_queued_content_item():
                _empty_backoff_until = mono + EMPTY_BACKOFF_SECONDS
                return "empty"
            return "grace_wait"

        bot_obj = bot if bot is not None else runtime.bot
        if bot_obj is None:
            await db.finalize_content_pool_item(
                item["id"], "failed", 0, 0, last_error="bot_unavailable"
            )
            return "failed"

        try:
            recipients = await db.get_content_pool_recipients(
                item["target_segment"], now_utc=now
            )
            status, sent_cnt, fail_cnt, err = await _broadcast_claimed_item(
                bot_obj, item, recipients
            )
            done_utc = now if now_utc is not None else _as_utc(datetime.now(timezone.utc))
            await db.finalize_content_pool_item(
                item["id"],
                status,
                sent_cnt,
                fail_cnt,
                sent_at_utc=(done_utc if status == "sent" else None),
                last_error=err,
            )
            if status == "sent":
                nxt_slot = compute_next_send_at_utc(cfg, done_utc)
                await db.update_content_pool_config(
                    next_send_at_utc=nxt_slot, now_utc=done_utc
                )
            return status
        except asyncio.CancelledError:
            await db.finalize_content_pool_item(
                item["id"], "failed", 0, 0, last_error="interrupted_by_restart"
            )
            raise
        except Exception as exc:
            logger.warning(f"Content pool broadcast error item={item['id']}: {exc}")
            await db.finalize_content_pool_item(
                item["id"],
                "failed",
                0,
                0,
                last_error=f"{type(exc).__name__}:{exc}"[:250],
            )
            return "failed"


async def send_content_pool_item_now(bot, item_id: int) -> dict:
    """ارسال فوری یک آیتم مشخص بدون تغییر `next_send_at_utc` (تحت قفل تکی)."""
    lock = _get_tick_lock()
    if lock.locked():
        return {"status": "busy", "sent_count": 0, "failed_count": 0, "error": None}

    async with lock:
        item = await db.claim_specific_content_item(item_id)
        if item is None:
            return {"status": "not_queued", "sent_count": 0, "failed_count": 0, "error": None}

        bot_obj = bot if bot is not None else runtime.bot
        if bot_obj is None:
            await db.finalize_content_pool_item(
                item["id"], "failed", 0, 0, last_error="bot_unavailable"
            )
            return {
                "status": "failed",
                "sent_count": 0,
                "failed_count": 0,
                "error": "bot_unavailable",
            }

        try:
            recipients = await db.get_content_pool_recipients(item["target_segment"])
            status, sent_cnt, fail_cnt, err = await _broadcast_claimed_item(
                bot_obj, item, recipients
            )
            await db.finalize_content_pool_item(
                item["id"],
                status,
                sent_cnt,
                fail_cnt,
                sent_at_utc=(_as_utc(datetime.now(timezone.utc)) if status == "sent" else None),
                last_error=err,
            )
            return {
                "status": status,
                "sent_count": sent_cnt,
                "failed_count": fail_cnt,
                "error": err,
            }
        except asyncio.CancelledError:
            await db.finalize_content_pool_item(
                item["id"], "failed", 0, 0, last_error="interrupted_by_restart"
            )
            raise
        except Exception as exc:
            err_str = f"{type(exc).__name__}:{exc}"[:250]
            await db.finalize_content_pool_item(
                item["id"], "failed", 0, 0, last_error=err_str
            )
            return {
                "status": "failed",
                "sent_count": 0,
                "failed_count": 0,
                "error": err_str,
            }


async def _loop() -> None:
    try:
        recovered = await db.recover_interrupted_content_pool_items()
        if recovered:
            logger.warning(
                f"Recovered {recovered} interrupted content pool broadcasts -> failed"
            )
    except Exception as exc:
        logger.warning(f"Content pool startup recovery failed: {exc}")

    while True:
        try:
            await run_tick()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(f"Content pool tick failed: {type(exc).__name__}: {exc}")
        await asyncio.sleep(POLL_INTERVAL_SECONDS)


def start() -> None:
    """راه‌اندازی تسک پس‌زمینه صف محتوای ادمین."""
    global _task
    if _task is not None and not _task.done():
        return
    _task = asyncio.create_task(_loop(), name="content_pool_scheduler")
    logger.info("Content pool scheduler started (60s interval)")


async def stop() -> None:
    """توقف تمیز زمان‌بند و تسک‌های ارسال فوری هنگام خاموشی ربات."""
    global _task
    tasks_to_stop: list[asyncio.Task] = []
    if _task is not None:
        tasks_to_stop.append(_task)
        _task = None
    for mt in list(_manual_tasks):
        if not mt.done():
            tasks_to_stop.append(mt)

    for t in tasks_to_stop:
        t.cancel()
    for t in tasks_to_stop:
        try:
            await t
        except asyncio.CancelledError:
            pass
        except Exception:
            pass
    _manual_tasks.clear()
    logger.info("Content pool scheduler stopped")
