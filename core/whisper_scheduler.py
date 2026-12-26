"""
زمان‌بند سبک ساعتی برای انقضای خودکار نجواها (Phase 28):
  • تنها در چرخه‌ی استارت‌آپ ربات فعال می‌شود (هرگز در زمان ایمپورت اجرا نمی‌شود).
  • نجواهای خوانده‌شده (>= ۱۲ ساعت) و نخوانده (>= ۳ روز) را دسته‌ای منقضی کرده و کارت اصلی را قفل می‌کند.
  • در خطای دائمی (BadRequest / Forbidden) یا نداشتن مختصات پیام، وضعیت را در DB منقضی ثبت می‌کند
    و در RetryAfter حلقه را متوقف کرده تا در نوبت بعدی مجدداً تلاش شود.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
import logging

from bot.whisper_panel import expire_whisper_card_in_telegram
from core import runtime
from database import db

logger = logging.getLogger("core.whisper_scheduler")

SWEEP_INTERVAL_SECONDS = 3600.0
BATCH_LIMIT = 50
PACE_SECONDS = 0.05
_task: asyncio.Task | None = None


async def run_expiry_tick(
    *,
    now_utc: datetime | None = None,
    bot=None,
    limit: int = BATCH_LIMIT,
    pace_seconds: float = PACE_SECONDS,
) -> dict[str, int]:
    """اجرای یک نوبت پاک‌سازی و منقضی‌کردن نجواهای منقضی‌شده."""
    target_bot = bot if bot is not None else getattr(runtime, "bot", None)
    expired_rows = await db.list_expired_active_whispers(now_utc=now_utc, limit=limit)
    stats = {
        "scanned": len(expired_rows),
        "expired_edited": 0,
        "expired_no_locator": 0,
        "expired_permanent_error": 0,
        "deferred_retry_after": 0,
    }
    if not expired_rows:
        return stats

    for w in expired_rows:
        pk = str(getattr(w, "public_key", None) or getattr(w, "token", "") or "")
        if not pk:
            continue
        has_inline = bool(getattr(w, "inline_message_id", None))
        has_msg = (
            getattr(w, "chat_id", None) is not None
            and getattr(w, "message_id", None) is not None
        )
        if not has_inline and not has_msg:
            await db.mark_whisper_expired(pk)
            stats["expired_no_locator"] += 1
            continue

        if target_bot is None:
            continue

        outcome = await expire_whisper_card_in_telegram(target_bot, w)
        if outcome == "ok":
            await db.mark_whisper_expired(pk)
            stats["expired_edited"] += 1
        elif outcome in ("permanent_error", "no_locator"):
            await db.mark_whisper_expired(pk)
            stats["expired_permanent_error"] += 1
        elif outcome == "retry_after":
            stats["deferred_retry_after"] += 1
            break

        if pace_seconds > 0:
            await asyncio.sleep(pace_seconds)

    return stats


async def _loop() -> None:
    while True:
        await asyncio.sleep(SWEEP_INTERVAL_SECONDS)
        try:
            await run_expiry_tick()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(f"Whisper expiry loop error: {type(exc).__name__}: {exc}")


def start() -> None:
    """شروع تسک پس‌زمینه‌ی ساعتی انقضای نجواها در استارت ربات."""
    global _task
    if _task is not None and not _task.done():
        return
    _task = asyncio.create_task(_loop(), name="whisper_scheduler")
    logger.info("Whisper expiry scheduler started (3600s interval)")


async def stop() -> None:
    """توقف تمیز زمان‌بند نجوا هنگام خاموش‌شدن ربات."""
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
    logger.info("Whisper expiry scheduler stopped")
