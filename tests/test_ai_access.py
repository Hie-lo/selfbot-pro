"""
تست کنترل دسترسی AI (has_ai_access) در دیتابیس، پنل ادمین و گارد ai_reply.
از دیتابیس موقت SQLite استفاده می‌کند و به دیتابیس اصلی دست نمی‌زند.
"""

import asyncio
import os
import sqlite3
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.TemporaryDirectory()
_DB_FILE = os.path.join(_TMP.name, "test_ai_access.db")

os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_FILE.replace(os.sep, '/')}"

from database import db                                        # noqa: E402
from bot import admin as admin_mod                             # noqa: E402
from bot.keyboards import admin_user_kb                        # noqa: E402
from plugins.ai_reply import AiReplyPlugin                     # noqa: E402


class _FakeQuery:
    def __init__(self, data: str, user_id: int):
        self.data = data
        self.from_user = type("U", (), {"id": user_id})()
        self.answers = []
        self.edits = []

    async def answer(self, text=None, show_alert=False):
        self.answers.append((text, show_alert))

    async def edit_message_text(self, text, reply_markup=None, parse_mode=None):
        self.edits.append((text, reply_markup, parse_mode))


class _FakeBotClient:
    def add_event_handler(self, *args, **kwargs):
        pass

    def remove_event_handler(self, *args, **kwargs):
        pass


async def main():
    # 1) شبیه‌سازی جدول users قدیمی بدون ستون has_ai_access → مهاجرت امن init_db
    con = sqlite3.connect(_DB_FILE)
    con.execute(
        "CREATE TABLE users ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "telegram_id BIGINT UNIQUE NOT NULL, "
        "phone_enc TEXT, "
        "phone_hash VARCHAR(64), "
        "first_name VARCHAR(255) DEFAULT '', "
        "username VARCHAR(255) DEFAULT '', "
        "plan VARCHAR(20) DEFAULT 'free', "
        "plan_expires_at TEXT, "
        "is_active BOOLEAN DEFAULT 1, "
        "is_banned BOOLEAN DEFAULT 0, "
        "language VARCHAR(5) DEFAULT 'fa', "
        "created_at TEXT, "
        "last_seen_at TEXT)"
    )
    con.execute("INSERT INTO users (telegram_id, first_name) VALUES (100, 'OldUser')")
    con.commit()
    con.close()

    await db.init_db()
    # اجرای مجدد init_db نباید با خطای ستون تکراری کرش کند
    await db.init_db()

    try:
        old = await db.get_user(100)
        assert old is not None and old["first_name"] == "OldUser"
        assert not bool(old["has_ai_access"])

        # 2) کاربر عادی → پیش‌فرض False؛ کاربر ادمین → پیش‌فرض True
        regular = await db.create_user(777, "User", "u777")
        assert regular["has_ai_access"] is False

        admin_u = await db.create_user(42, "Admin", "adm")
        assert admin_u["has_ai_access"] is True

        # 3) toggle_ai_access مقدار را تغییر می‌دهد و commit می‌کند
        flipped_on = await db.toggle_ai_access(regular["id"])
        assert flipped_on is True
        assert (await db.get_user_by_db_id(regular["id"]))["has_ai_access"] is True

        # آپدیت پروفایل نباید مقدار تغییریافته را بازنویسی کند
        refreshed = await db.create_user(777, "User New", "u777")
        assert refreshed["has_ai_access"] is True

        flipped_off = await db.toggle_ai_access(regular["id"])
        assert flipped_off is False
        assert (await db.get_user_by_db_id(regular["id"]))["has_ai_access"] is False

        assert await db.toggle_ai_access(999999) is False

        # 4) دکمه‌های پنل ادمین و هندلر cb_admin_ai_access
        kb_off = str(admin_user_kb(777, False, {"1m": {"title": "ماه", "days": 30}}, has_ai_access=False, user_id=regular["id"]))
        kb_on = str(admin_user_kb(777, False, {"1m": {"title": "ماه", "days": 30}}, has_ai_access=True, user_id=regular["id"]))
        assert "🔴 AI Access: OFF" in kb_off and "🟢 AI Access: ON" in kb_on

        # کاربر غیر ادمین رد می‌شود
        q_denied = _FakeQuery(f"admai_{regular['id']}", 777)
        upd_denied = type("Upd", (), {"callback_query": q_denied, "effective_user": q_denied.from_user})()
        await admin_mod.cb_admin_ai_access(upd_denied, None)
        assert q_denied.answers[0][1] is True and not q_denied.edits

        # کلیک ادمین → تاگل به ON و رفرش پنل کاربر
        q_ok = _FakeQuery(f"admai_{regular['id']}", 42)
        upd_ok = type("Upd", (), {"callback_query": q_ok, "effective_user": q_ok.from_user})()
        await admin_mod.cb_admin_ai_access(upd_ok, None)
        assert q_ok.answers[0][1] is True
        assert (await db.get_user_by_db_id(regular["id"]))["has_ai_access"] is True
        assert len(q_ok.edits) == 1
        assert "🟢 AI Access: ON" in str(q_ok.edits[0][1])

        # تاگل دوباره به OFF
        q_ok2 = _FakeQuery(f"admai_{regular['id']}", 42)
        upd_ok2 = type("Upd", (), {"callback_query": q_ok2, "effective_user": q_ok2.from_user})()
        await admin_mod.cb_admin_ai_access(upd_ok2, None)
        assert (await db.get_user_by_db_id(regular["id"]))["has_ai_access"] is False
        assert "🔴 AI Access: OFF" in str(q_ok2.edits[0][1])

        # 5) گارد AiReplyPlugin._handle_incoming روی کاربر بدون دسترسی
        plugin = AiReplyPlugin(_FakeBotClient(), regular["id"])
        plugin._my_id = 999
        orig_get_prof = db.get_ai_profile
        prof_calls = []

        async def _spy_profile(*_a, **_kw):
            prof_calls.append(True)
            return None

        db.get_ai_profile = _spy_profile
        try:
            fake_ev = type(
                "Ev",
                (),
                {
                    "out": False,
                    "message": object(),
                    "raw_text": "hello ai",
                    "sender_id": 555,
                    "chat_id": 555,
                },
            )()
            await plugin._handle_incoming(fake_ev)
            assert prof_calls == []
        finally:
            db.get_ai_profile = orig_get_prof

        # 6) موتور ترجمه‌ی سراسری در FeatureToggle و تاگل پنل ادمین
        assert await db.get_translation_engine() == "library"
        assert await db.toggle_translation_engine() == "ai"
        assert await db.get_translation_engine() == "ai"

        q_eng = _FakeQuery("admin_toggle_trans_engine", 42)
        upd_eng = type("Upd", (), {"callback_query": q_eng, "effective_user": q_eng.from_user})()
        await admin_mod.cb_admin_toggle_trans_engine(upd_eng, None)
        assert await db.get_translation_engine() == "library"
        assert "🔄 موتور ترجمه: Library" in str(q_eng.edits[0][1])

        q_eng2 = _FakeQuery("admin_toggle_trans_engine", 42)
        upd_eng2 = type("Upd", (), {"callback_query": q_eng2, "effective_user": q_eng2.from_user})()
        await admin_mod.cb_admin_toggle_trans_engine(upd_eng2, None)
        assert await db.get_translation_engine() == "ai"
        assert "🔄 موتور ترجمه: AI" in str(q_eng2.edits[0][1])
    finally:
        await db.close_db()
        try:
            _TMP.cleanup()
        except OSError:
            pass

    print("AI access control unit tests passed OK")


if __name__ == "__main__":
    asyncio.run(main())
