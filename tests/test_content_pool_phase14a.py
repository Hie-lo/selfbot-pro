"""
Phase 14A Tests: Admin Content Pool Schema, Quiet-Hours Planner & Crash-Safe PV Scheduler.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import os
import sys
import tempfile

import pytest
from sqlalchemy import text as sa_text, update
from telegram.error import BadRequest, Forbidden, RetryAfter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.TemporaryDirectory()
_DB_FILE = os.path.join(_TMP.name, "test_phase14a_cp.db")

os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_FILE.replace(os.sep, '/')}"

from core import content_pool_scheduler as cps  # noqa: E402
from core.reminder_parser import TEHRAN_TZ  # noqa: E402
from database import db  # noqa: E402
from database.models import User, UserDailyGameStat  # noqa: E402


async def _reset_db():
    cps.reset_scheduler_state()
    await db.close_db()
    if os.path.exists(_DB_FILE):
        os.remove(_DB_FILE)
    await db.init_db()


def _teh_to_utc(y: int, m: int, d: int, hh: int, mm: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, 0, tzinfo=TEHRAN_TZ).astimezone(timezone.utc)


def test_migration_wal_and_existing_models_intact():
    async def run():
        await _reset_db()
        # Idempotent second init_db()
        await db.init_db()

        async with db._session() as s:
            jm = (await s.execute(sa_text("PRAGMA journal_mode"))).scalar()
            bt = (await s.execute(sa_text("PRAGMA busy_timeout"))).scalar()
            assert str(jm).lower() == "wal"
            assert int(bt) >= 5000

            cols = {
                row[1]
                for row in (
                    await s.execute(sa_text("PRAGMA table_info(user_daily_game_stats)"))
                ).fetchall()
            }
            assert {"points_earned", "games_rewarded", "host_bonuses_count"} <= cols
            assert hasattr(UserDailyGameStat, "points_earned")
            assert hasattr(UserDailyGameStat, "games_rewarded")
            assert hasattr(UserDailyGameStat, "host_bonuses_count")

        cfg = await db.get_content_pool_config()
        assert cfg["enabled"] is False
        assert cfg["schedule_mode"] == "fixed"
        assert cfg["quiet_start_hour"] == 23 and cfg["quiet_end_hour"] == 9
        assert cfg["daily_cap"] == 1

    asyncio.run(run())


def test_config_cross_clamping_and_reenable_future_slot():
    async def run():
        await _reset_db()
        now = _teh_to_utc(2025, 4, 1, 14, 0)

        # Partial update pushing random_min above existing max (36 -> min=48 -> max=48)
        c1 = await db.update_content_pool_config(random_min_hours=48, now_utc=now)
        assert c1["random_min_hours"] == 48 and c1["random_max_hours"] == 48

        # Partial update lowering random_max below existing min (48 -> max=6 -> min=6)
        c2 = await db.update_content_pool_config(random_max_hours=6, now_utc=now)
        assert c2["random_min_hours"] == 6 and c2["random_max_hours"] == 6

        # Out-of-bounds clamp without exceptions
        c3 = await db.update_content_pool_config(
            interval_hours=999, daily_cap=99, quiet_start_hour=99, now_utc=now
        )
        assert c3["interval_hours"] == 168 and c3["daily_cap"] == 3 and c3["quiet_start_hour"] == 23

        # Re-enable with stale past next_send_at_utc schedules strictly in the future (no instant burst)
        stale_past = now - timedelta(hours=5)
        await db.update_content_pool_config(
            enabled=False, next_send_at_utc=stale_past, quiet_start_hour=23, quiet_end_hour=9, now_utc=now
        )
        c_on = await db.update_content_pool_config(enabled=True, interval_hours=6, now_utc=now)
        assert c_on["enabled"] is True
        assert c_on["next_send_at_utc"] > now

    asyncio.run(run())


def test_quiet_hours_wrap_same_day_and_disabled():
    # Wrap-around 23..09 Tehran
    dt_2330 = _teh_to_utc(2025, 4, 1, 23, 30)
    dt_0315 = _teh_to_utc(2025, 4, 2, 3, 15)
    dt_0900 = _teh_to_utc(2025, 4, 2, 9, 0)
    cfg_wrap = {"quiet_start_hour": 23, "quiet_end_hour": 9}
    assert cps.is_in_quiet_hours(dt_2330, 23, 9) is True
    assert cps.is_in_quiet_hours(dt_0315, 23, 9) is True
    assert cps.is_in_quiet_hours(dt_0900, 23, 9) is False
    assert cps.shift_out_of_quiet_hours(dt_2330, cfg_wrap) == dt_0900
    assert cps.shift_out_of_quiet_hours(dt_0315, cfg_wrap) == dt_0900
    assert cps.shift_out_of_quiet_hours(dt_0900, cfg_wrap) == dt_0900

    # Same-day 01..06 Tehran
    dt_0230 = _teh_to_utc(2025, 4, 2, 2, 30)
    dt_0600 = _teh_to_utc(2025, 4, 2, 6, 0)
    cfg_same = {"quiet_start_hour": 1, "quiet_end_hour": 6}
    assert cps.is_in_quiet_hours(dt_0230, 1, 6) is True
    assert cps.is_in_quiet_hours(dt_0600, 1, 6) is False
    assert cps.shift_out_of_quiet_hours(dt_0230, cfg_same) == dt_0600

    # Disabled start == end
    cfg_off = {"quiet_start_hour": 10, "quiet_end_hour": 10}
    assert cps.is_in_quiet_hours(dt_2330, 10, 10) is False
    assert cps.shift_out_of_quiet_hours(dt_2330, cfg_off) == dt_2330


def test_grace_window_ai_draft_isolation_backoff_and_crash_recovery():
    async def run():
        await _reset_db()
        t0 = _teh_to_utc(2025, 4, 1, 12, 0)

        # Validation checks
        with pytest.raises(ValueError):
            await db.create_content_pool_item("text", "", None, "all", 42)
        with pytest.raises(ValueError):
            await db.create_content_pool_item("text", "hi", "fid_bad", "all", 42)
        with pytest.raises(ValueError):
            await db.create_content_pool_item("photo", None, "", "all", 42)

        # Approved draft starts 5-minute review window from approval time
        draft = await db.create_content_pool_item("text", "<b>AI</b>", None, "all", 42, status="ai_draft", now_utc=t0)
        assert draft["queued_at_utc"] is None
        assert await db.claim_next_queued_content_item(300, now_utc=t0 + timedelta(hours=1)) is None

        # Empty queue triggers 15m in-memory backoff; subsequent run_tick skips DB lookup until cleared
        orig_pacing = cps.SEND_PACING_SECONDS
        cps.SEND_PACING_SECONDS = 0.0
        try:
            await db.update_content_pool_config(enabled=True, now_utc=t0)
            due = _teh_to_utc(2025, 4, 1, 13, 0)
            await db.update_content_pool_config(next_send_at_utc=due, now_utc=due)

            st_empty = await cps.run_tick(now_utc=due, now_mono=100.0)
            assert st_empty == "empty"

            # Verify empty_backoff performs ZERO claim/has_any/config DB writes
            orig_claim = db.claim_next_queued_content_item
            orig_has_any = db.has_any_queued_content_item
            orig_upd_cfg = db.update_content_pool_config
            write_calls = [0]

            async def _spy_claim(*a, **kw):
                write_calls[0] += 1
                return await orig_claim(*a, **kw)

            async def _spy_has_any(*a, **kw):
                write_calls[0] += 1
                return await orig_has_any(*a, **kw)

            async def _spy_upd_cfg(*a, **kw):
                write_calls[0] += 1
                return await orig_upd_cfg(*a, **kw)

            db.claim_next_queued_content_item = _spy_claim
            db.has_any_queued_content_item = _spy_has_any
            db.update_content_pool_config = _spy_upd_cfg
            try:
                st_bo = await cps.run_tick(now_utc=due + timedelta(minutes=2), now_mono=200.0)
                assert st_bo == "empty_backoff"
                assert write_calls[0] == 0
            finally:
                db.claim_next_queued_content_item = orig_claim
                db.has_any_queued_content_item = orig_has_any
                db.update_content_pool_config = orig_upd_cfg

            # Approve draft -> grace window prevents instant auto-send at +2m, allows at +6m
            cps.clear_empty_backoff()
            assert await db.approve_content_pool_draft(draft["id"], now_utc=due) is True
            st_grace = await cps.run_tick(now_utc=due + timedelta(minutes=2), now_mono=300.0)
            assert st_grace == "grace_wait"

            # Simulate crash while sending -> startup recovery marks failed (NEVER re-queued)
            claimed = await db.claim_next_queued_content_item(300, now_utc=due + timedelta(minutes=6))
            assert claimed is not None and claimed["id"] == draft["id"] and claimed["status"] == "sending"
            rec_cnt = await db.recover_interrupted_content_pool_items()
            assert rec_cnt == 1
            after_rec = await db.get_content_pool_item(draft["id"])
            assert after_rec["status"] == "failed" and after_rec["last_error"] == "interrupted_by_restart"
        finally:
            cps.SEND_PACING_SECONDS = orig_pacing

    asyncio.run(run())


def test_segments_daily_cap_circuit_breakers_zero_delivery_and_manual_send():
    async def run():
        await _reset_db()
        now = _teh_to_utc(2025, 4, 1, 15, 0)

        u_all_sub = await db.create_user(101, "Sub", "sub")
        u_free = await db.create_user(102, "Free", "free")
        u_exp = await db.create_user(103, "Expired", "exp")
        u_ban = await db.create_user(104, "Banned", "ban")

        async with db._session() as s:
            await s.execute(
                update(User)
                .where(User.id == u_all_sub["id"])
                .values(plan="1m", plan_expires_at=now + timedelta(days=10))
            )
            await s.execute(
                update(User)
                .where(User.id == u_exp["id"])
                .values(plan="1m", plan_expires_at=now - timedelta(days=1))
            )
            await s.execute(update(User).where(User.id == u_ban["id"]).values(is_banned=True))

        assert set(await db.get_content_pool_recipients("all", now_utc=now)) == {101, 102, 103}
        assert await db.get_content_pool_recipients("subscribers", now_utc=now) == [101]
        assert set(await db.get_content_pool_recipients("free", now_utc=now)) == {102, 103}

        orig_pacing = cps.SEND_PACING_SECONDS
        orig_sleep = cps.asyncio.sleep
        cps.SEND_PACING_SECONDS = 0.0

        async def _fast_sleep(_sec):
            return None

        cps.asyncio.sleep = _fast_sleep
        try:
            # 1) RetryAfter <= 60 retries once & succeeds + Forbidden increments failed & continues
            delivered: list[tuple[str, int, str | None]] = []
            ra_once_done = set()

            class _BotMixed:
                async def send_photo(self, *, chat_id, photo, caption=None, parse_mode=None):
                    if chat_id == 101 and chat_id not in ra_once_done:
                        ra_once_done.add(chat_id)
                        raise RetryAfter(2)
                    if chat_id == 102:
                        raise Forbidden("bot was blocked by the user")
                    delivered.append(("photo", chat_id, photo))

                async def send_message(self, *, chat_id, text, parse_mode=None):
                    delivered.append(("text", chat_id, text))

            item1 = await db.create_content_pool_item(
                "photo", "<b>سلام</b>", "fid_photo_1", "all", 42, now_utc=now - timedelta(minutes=10)
            )
            await db.update_content_pool_config(
                enabled=True, daily_cap=1, quiet_start_hour=23, quiet_end_hour=9, next_send_at_utc=now, now_utc=now
            )
            st1 = await cps.run_tick(bot=_BotMixed(), now_utc=now, now_mono=10.0)
            assert st1 == "sent"
            r1 = await db.get_content_pool_item(item1["id"])
            assert r1["status"] == "sent" and r1["sent_count"] == 2 and r1["failed_count"] == 1
            assert set(delivered) == {("photo", 101, "fid_photo_1"), ("photo", 103, "fid_photo_1")}

            # 2) Daily cap reached -> defers to next Tehran day's allowed time (09:00 Tehran)
            item2 = await db.create_content_pool_item(
                "text", "<b>دوم</b>", None, "all", 42, now_utc=now - timedelta(minutes=10)
            )
            await db.update_content_pool_config(next_send_at_utc=now, now_utc=now)
            st_cap = await cps.run_tick(bot=_BotMixed(), now_utc=now, now_mono=11.0)
            assert st_cap == "daily_cap"
            cfg_after_cap = await db.get_content_pool_config()
            assert cfg_after_cap["next_send_at_utc"] == _teh_to_utc(2025, 4, 2, 9, 0)

            # 3) Circuit breaker: global BadRequest ("can't find end of the entity") aborts
            class _BotBadHtml:
                async def send_message(self, **_kw):
                    raise BadRequest("Can't parse entities: can't find end of the entity starting at byte offset 5")

            res_bad = await cps.send_content_pool_item_now(_BotBadHtml(), item2["id"])
            assert res_bad["status"] == "failed"
            assert "can't find end of the entity" in (res_bad["error"] or "").lower()
            # Sending again returns not_queued (since item2 failed)
            res_again = await cps.send_content_pool_item_now(_BotMixed(), item2["id"])
            assert res_again["status"] == "not_queued"

            # 4) Zero delivery (all recipients fail) -> failed & does NOT consume daily_cap
            # Update u_all_sub expiry relative to real wall clock for send_content_pool_item_now()
            real_future = datetime.now(timezone.utc) + timedelta(days=30)
            async with db._session() as s:
                await s.execute(
                    update(User)
                    .where(User.id == u_all_sub["id"])
                    .values(plan_expires_at=real_future)
                )

            class _BotAllFail:
                async def send_message(self, **_kw):
                    raise Forbidden("blocked")

            item3 = await db.create_content_pool_item(
                "text", "<b>سوم</b>", None, "subscribers", 42, now_utc=now
            )
            res_zero = await cps.send_content_pool_item_now(_BotAllFail(), item3["id"])
            assert res_zero["status"] == "failed" and res_zero["error"] == "all_recipients_failed"

            # 4b) Empty recipient list (0 targets) -> sent cleanly with sent_count == 0
            async with db._session() as s:
                await s.execute(
                    update(User)
                    .where(User.id == u_all_sub["id"])
                    .values(plan_expires_at=now - timedelta(days=1))
                )
            item3b = await db.create_content_pool_item(
                "text", "<b>خالی</b>", None, "subscribers", 42, now_utc=now
            )
            res_empty_rec = await cps.send_content_pool_item_now(_BotAllFail(), item3b["id"])
            assert res_empty_rec["status"] == "sent" and res_empty_rec["sent_count"] == 0

            # 5) RetryAfter > 60 circuit breaker
            class _BotLongFlood:
                async def send_message(self, **_kw):
                    raise RetryAfter(120)

            item4 = await db.create_content_pool_item(
                "text", "<b>چهارم</b>", None, "all", 42, now_utc=now
            )
            res_fl = await cps.send_content_pool_item_now(_BotLongFlood(), item4["id"])
            assert res_fl["status"] == "failed" and res_fl["error"] == "flood_wait:120"

            # 6) 3 consecutive RetryAfter <= 60 aborts without sleeping forever
            class _Bot3RA:
                async def send_message(self, **_kw):
                    raise RetryAfter(5)

            item5 = await db.create_content_pool_item(
                "text", "<b>پنجم</b>", None, "all", 42, now_utc=now
            )
            res_3ra = await cps.send_content_pool_item_now(_Bot3RA(), item5["id"])
            assert res_3ra["status"] == "failed" and (res_3ra["error"] or "").startswith("flood_wait:")

            # 7) Busy lock guard
            lk = cps._get_tick_lock()
            await lk.acquire()
            try:
                res_busy = await cps.send_content_pool_item_now(_BotMixed(), item5["id"])
                assert res_busy["status"] == "busy"
            finally:
                lk.release()
        finally:
            cps.SEND_PACING_SECONDS = orig_pacing
            cps.asyncio.sleep = orig_sleep

    asyncio.run(run())
