"""
Tests proving subscription expiry/renewal warnings fire AT MOST ONCE per expiry cycle:
  1. Legacy SQLite ALTER TABLE migration adds `renewal_notified_expiry_utc` idempotently.
  2. Multiple watchdog ticks + simulated restart (`access._warned.clear()`) send strictly 1 notice.
  3. Concurrent `_warn_expiry` calls send strictly 1 notice (atomic SQLite CAS).
  4. `Forbidden` / unreachable PV does not cause retry spam across ticks or restarts.
  5. Renewing to a new `plan_expires_at` automatically permits 1 fresh notice in the next cycle.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import os
import sqlite3
import sys
import tempfile

from sqlalchemy import text as sa_text
from telegram.error import Forbidden

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.TemporaryDirectory()
_DB_FILE = os.path.join(_TMP.name, "test_renewal_notice.db")

os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_FILE.replace(os.sep, '/')}"

from core import access, client_manager, runtime  # noqa: E402
from database import db  # noqa: E402


async def _reset_db():
    access._warned.clear()
    client_manager.active_clients.clear()
    await db.close_db()
    if os.path.exists(_DB_FILE):
        os.remove(_DB_FILE)
    await db.init_db()


def test_legacy_sqlite_migration_adds_renewal_notified_expiry_utc():
    async def run():
        await db.close_db()
        if os.path.exists(_DB_FILE):
            os.remove(_DB_FILE)

        # Build an authentic existing DB via Base schema, then rebuild `users` without `renewal_notified_expiry_utc`
        await db.init_db()
        await db.close_db()

        con = sqlite3.connect(_DB_FILE)
        try:
            cols_before = [r[1] for r in con.execute("PRAGMA table_info(users)").fetchall()]
            keep_cols = [c for c in cols_before if c != "renewal_notified_expiry_utc"]
            cols_sql = ", ".join(keep_cols)
            con.execute(f"CREATE TABLE users_legacy AS SELECT {cols_sql} FROM users")
            con.execute("DROP TABLE users")
            con.execute("ALTER TABLE users_legacy RENAME TO users")
            con.execute(
                "INSERT INTO users (telegram_id, first_name, plan, is_active, is_banned) VALUES (9001, 'Old', '1m', 1, 0)"
            )
            con.commit()
        finally:
            con.close()

        await db.init_db()
        await db.init_db()  # idempotent

        async with db._session() as s:
            cols = {
                row[1]
                for row in (await s.execute(sa_text("PRAGMA table_info(users)"))).fetchall()
            }
        assert "renewal_notified_expiry_utc" in cols

    asyncio.run(run())


def test_renewal_notice_strictly_once_across_ticks_restarts_forbidden_and_renewal():
    async def run():
        await _reset_db()
        now = datetime.now(timezone.utc)
        exp1 = now + timedelta(days=2)

        u1 = await db.create_user(7001, "Alice", "alice")
        u2 = await db.create_user(7002, "Bob", "bob")
        await db.set_user_plan(u1["telegram_id"], "1m", exp1)
        await db.set_user_plan(u2["telegram_id"], "1m", exp1)

        sent_calls: list[tuple[int, str]] = []
        orig_bot = runtime.bot

        class _FakeBot:
            async def send_message(self, *, chat_id, text, **_kw):
                sent_calls.append((int(chat_id), text))
                if int(chat_id) == u2["telegram_id"]:
                    raise Forbidden("bot was blocked by the user")

        class _StubClient:
            def is_connected(self):
                return True

        orig_health = client_manager.check_client_health
        orig_susp = db.get_suspended_sessions

        async def _healthy(_uid, deep=False):
            return "ok"

        async def _no_susp():
            return []

        runtime.bot = _FakeBot()
        client_manager.check_client_health = _healthy
        db.get_suspended_sessions = _no_susp
        try:
            client_manager.active_clients[u1["id"]] = _StubClient()
            client_manager.active_clients[u2["id"]] = _StubClient()

            # Tick 1..3: Alice receives 1 notice; Bob gets 1 Forbidden attempt -> persisted, no retry
            await access.run_checks()
            await access.run_checks()
            await access.run_checks()
            assert [c[0] for c in sent_calls].count(u1["telegram_id"]) == 1
            assert [c[0] for c in sent_calls].count(u2["telegram_id"]) == 1

            # Verify DB persistence & simulate restart (wipe in-memory `_warned`)
            u1_db = await db.get_user_by_db_id(u1["id"])
            u2_db = await db.get_user_by_db_id(u2["id"])
            assert u1_db["renewal_notified_expiry_utc"] is not None
            assert u2_db["renewal_notified_expiry_utc"] is not None

            access._warned.clear()
            await access.run_checks()
            await access.run_checks()
            assert len(sent_calls) == 2

            # Concurrent race on a fresh user also triggers strictly 1 notice
            u3 = await db.create_user(7003, "Carol", "carol")
            await db.set_user_plan(u3["telegram_id"], "1m", exp1)
            u3_row_a = await db.get_user_by_db_id(u3["id"])
            u3_row_b = await db.get_user_by_db_id(u3["id"])
            await asyncio.gather(access._warn_expiry(u3_row_a), access._warn_expiry(u3_row_b))
            assert [c[0] for c in sent_calls].count(u3["telegram_id"]) == 1

            # Renew Alice to 30 days out (> EXPIRY_WARN_DAYS) -> 0 notices;
            # then advance to 1 day before new expiry -> strictly 1 notice for new cycle!
            await db.set_user_plan(u1["telegram_id"], "1m", now + timedelta(days=30))
            await access.run_checks()
            assert [c[0] for c in sent_calls].count(u1["telegram_id"]) == 1

            exp2 = now + timedelta(days=1, hours=5)
            await db.set_user_plan(u1["telegram_id"], "1m", exp2)
            access._warned.clear()
            await access.run_checks()
            await access.run_checks()
            access._warned.clear()
            await access.run_checks()
            assert [c[0] for c in sent_calls].count(u1["telegram_id"]) == 2
        finally:
            runtime.bot = orig_bot
            client_manager.check_client_health = orig_health
            db.get_suspended_sessions = orig_susp
            client_manager.active_clients.clear()

    asyncio.run(run())
