"""
جاروبگر سبک ۶۰ ثانیه‌ای برای لابی‌ها و مسابقات PvP منقضی‌/رهاشده (Phase 16D):
  • تنها در چرخه‌ی استارت‌آپ ربات فعال می‌شود (هرگز در زمان ایمپورت اجرا نمی‌شود).
  • بازپرداخت لابی‌های >= ۵ دقیقه و بازی‌های PvP فعال >= ۱۵ دقیقه در SQLite + پاک‌سازی RAM و قفل‌ها.
"""

from __future__ import annotations

import asyncio
import logging

from core.betting_engine import (
    PVP_STALE_ACTIVE_SECONDS,
    PVP_STALE_LOBBY_SECONDS,
    release_session_lock,
)
from core.games_engine import evict_pvp_sessions
from database import db

logger = logging.getLogger("core.pvp_sweeper")

SWEEP_INTERVAL_SECONDS = 60.0
_task: asyncio.Task | None = None


async def run_sweep_tick(
    *,
    lobby_max_age: int = PVP_STALE_LOBBY_SECONDS,
    active_max_age: int = PVP_STALE_ACTIVE_SECONDS,
) -> dict[str, int]:
    """یک نوبت بررسی و بازپرداخت جلسات PvP منقضی + آزادسازی قفل و حافظه‌ی رجیستری."""
    lobby_ids: list[int] = []
    active_ids: list[int] = []
    try:
        raw_lob = await db.refund_stale_pvp_lobbies(lobby_max_age, return_ids=True)
        lobby_ids = list(raw_lob) if isinstance(raw_lob, (list, tuple, set)) else []
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(f"PvP stale lobby sweep failed: {type(exc).__name__}: {exc}")

    try:
        raw_act = await db.refund_stale_active_pvp_sessions(active_max_age, return_ids=True)
        active_ids = list(raw_act) if isinstance(raw_act, (list, tuple, set)) else []
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(f"PvP stale active sweep failed: {type(exc).__name__}: {exc}")

    all_ids = list(dict.fromkeys(lobby_ids + active_ids))
    evicted = 0
    if all_ids:
        try:
            evicted = evict_pvp_sessions(all_ids)
        except Exception as exc:
            logger.warning(f"PvP RAM eviction failed: {type(exc).__name__}: {exc}")
        for sid in all_ids:
            release_session_lock(f"pvp:{sid}")
        logger.info(
            f"PvP sweeper refunded lobbies={len(lobby_ids)} active={len(active_ids)} evicted={evicted}"
        )

    return {
        "lobbies_refunded": len(lobby_ids),
        "active_refunded": len(active_ids),
        "ram_evicted": evicted,
    }


async def _loop() -> None:
    while True:
        await asyncio.sleep(SWEEP_INTERVAL_SECONDS)
        try:
            await run_sweep_tick()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(f"PvP sweeper loop error: {type(exc).__name__}: {exc}")


def start() -> None:
    """شروع تسک پس‌زمینه‌ی جاروبگر PvP در استارت ربات (هرگز در import اجرا نمی‌شود)."""
    global _task
    if _task is not None and not _task.done():
        return
    _task = asyncio.create_task(_loop(), name="pvp_sweeper")
    logger.info("PvP stale sweeper started (60s interval)")


async def stop() -> None:
    """توقف تمیز جاروبگر هنگام خاموش‌شدن ربات."""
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
    logger.info("PvP stale sweeper stopped")
