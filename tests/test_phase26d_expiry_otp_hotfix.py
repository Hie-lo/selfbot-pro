"""
Phase 26D Urgent Hotfix Tests:
  1) Subscription expiry preserves session_string in SQLite & never calls log_out()
  2) Renewal auto-reconnects via start_client & gracefully clears/notifies on revoked session
  3) Manual cb_connect reconnects suspended valid sessions after renewal
  4) 5-digit & 6-digit OTP verification (Persian/Arabic digits, separators, no 5-digit auto-submit)
"""

import asyncio
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telethon.errors import AuthKeyUnregisteredError

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.TemporaryDirectory()
_DB_FILE = os.path.join(_TMP.name, "test_phase26d.db")

os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_FILE.replace(os.sep, '/')}"

import bot.admin as admin_mod  # noqa: E402
import bot.handlers as handlers_mod  # noqa: E402
import bot.keyboards as kb_mod  # noqa: E402
from core import access, client_manager, plugin_manager, runtime  # noqa: E402
from core.crypto import decrypt, encrypt  # noqa: E402
from core.security import validate_telegram_code  # noqa: E402
from database import db  # noqa: E402


async def _reset_db() -> None:
    await db.init_db()
    async with db._session() as s:
        from database.models import (
            AccountSession,
            AuditLog,
            FeatureToggle,
            SubscriptionRequest,
            User,
        )
        from sqlalchemy import delete

        for tbl in (SubscriptionRequest, AccountSession, FeatureToggle, AuditLog, User):
            await s.execute(delete(tbl))


class _FakeTeleClient:
    def __init__(self, *, authorized: bool = True, log_out_counter: list[int] | None = None):
        self.connected = True
        self.authorized = authorized
        self.log_out_counter = log_out_counter if log_out_counter is not None else [0]
        self.sign_in_calls: list[dict] = []

    def is_connected(self) -> bool:
        return self.connected

    async def connect(self) -> None:
        self.connected = True

    async def disconnect(self) -> None:
        self.connected = False

    async def is_user_authorized(self) -> bool:
        return self.authorized

    async def log_out(self) -> bool:
        self.log_out_counter[0] += 1
        return True


class _FakeQuery:
    def __init__(self, data: str, uid: int = 8001):
        self.data = data
        self.from_user = SimpleNamespace(id=uid, first_name="Test", username="tst")
        self.message = SimpleNamespace(
            chat_id=uid,
            message_id=501,
            caption=None,
            text_html="<b>req</b>",
        )
        self.answers: list[tuple[str | None, bool]] = []
        self.edits: list[tuple[str, dict]] = []

    async def answer(self, text: str | None = None, show_alert: bool = False):
        self.answers.append((text, bool(show_alert)))

    async def edit_message_text(self, text: str, **kwargs):
        self.edits.append((text, kwargs))


class _FakeMsg:
    def __init__(self, text: str, uid: int = 8001):
        self.text = text
        self.chat_id = uid
        self.deleted = False
        self.replies: list[tuple[str, dict]] = []

    async def delete(self):
        self.deleted = True

    async def reply_text(self, text: str, **kwargs):
        self.replies.append((text, kwargs))
        return SimpleNamespace(message_id=600 + len(self.replies))


def test_expiry_preserves_session_and_renewal_reconnects():
    async def run():
        await _reset_db()
        client_manager.active_clients.clear()
        plugin_manager._active_plugins.clear()
        access._warned.clear()

        u = await db.create_user(8101, "ExpUser", "expu")
        past = datetime.now(timezone.utc) - timedelta(hours=2)
        await db.set_user_plan(u["telegram_id"], "trial", past)
        await db.save_session(
            user_id=u["id"],
            phone_hash="h1",
            session_data_enc=encrypt("SAVED_STR_SESSION_26D"),
            api_id_enc="",
            api_hash_enc="",
        )
        await db.update_session_status(u["id"], "connected")

        logout_calls = [0]
        live_client = _FakeTeleClient(log_out_counter=logout_calls)
        client_manager.active_clients[u["id"]] = live_client

        notifications: list[tuple[int, str]] = []

        async def _fake_notify(tg_id, text, **_kw):
            notifications.append((tg_id, text))
            return True

        fake_bot = SimpleNamespace(
            send_message=AsyncMock(),
            edit_message_text=AsyncMock(),
        )

        with patch.object(runtime, "notify_user", side_effect=_fake_notify), \
             patch.object(plugin_manager, "unload_all_for_user", new=AsyncMock()), \
             patch.object(plugin_manager, "load_plugins_for_user", new=AsyncMock()):
            # 1) Expiry checker stops live client WITHOUT calling log_out and preserves session_string in SQLite
            await access.run_checks()
            assert u["id"] not in client_manager.active_clients
            assert logout_calls[0] == 0
            assert live_client.connected is False

            sess_after_exp = await db.get_session(u["id"])
            assert sess_after_exp is not None
            assert sess_after_exp["status"] == access.ST_SUSPENDED
            assert sess_after_exp["error_message"] == access.R_SUB_EXPIRED
            assert decrypt(sess_after_exp["session_data_enc"]) == "SAVED_STR_SESSION_26D"

            # 2) Admin approves renewal -> sync_user automatically calls start_client & brings user back online
            req_row = await db.create_subscription_request(
                u["id"], "1m", "۱ ماهه", 100000, 30, 8101, 101, "file_x"
            )
            req_id = int(req_row["id"])
            restarted_client = _FakeTeleClient()

            def _make_restarted(_s: str = ""):
                return restarted_client

            with patch.object(client_manager, "_make_client", side_effect=_make_restarted):
                adm_id = int(admin_mod.ADMIN_TELEGRAM_ID or 42)
                q_adm = _FakeQuery(f"adm_okc_{req_id}", adm_id)
                upd_adm = SimpleNamespace(
                    callback_query=q_adm,
                    effective_user=SimpleNamespace(id=adm_id, first_name="Admin", username="adm"),
                )
                ctx_adm = SimpleNamespace(bot=fake_bot, user_data={})
                await admin_mod.cb_admin_approve(upd_adm, ctx_adm)

            assert u["id"] in client_manager.active_clients
            sess_renewed = await db.get_session(u["id"])
            assert sess_renewed["status"] == access.ST_CONNECTED
            assert any("دوباره فعال شد" in msg for _, msg in notifications)

            # 3) Stop via client_manager.stop_client (no log_out) -> manual cb_connect reconnects cleanly
            await client_manager.stop_client(u["id"])
            assert u["id"] not in client_manager.active_clients
            assert logout_calls[0] == 0

            with patch.object(client_manager, "_make_client", side_effect=lambda _s="": _FakeTeleClient()):
                q_conn = _FakeQuery("connect", 8101)
                await handlers_mod.cb_connect(
                    SimpleNamespace(callback_query=q_conn, effective_user=q_conn.from_user),
                    SimpleNamespace(user_data={}, bot=fake_bot),
                )
            assert u["id"] in client_manager.active_clients
            assert "مجدداً متصل" in q_conn.edits[-1][0]

            # 4) Revoked session (AuthKeyUnregisteredError) degrades gracefully, clears dead session & prompts reconnect
            await client_manager.stop_client(u["id"])
            await db.update_session_status(u["id"], access.ST_SUSPENDED, access.R_SUB_EXPIRED)
            notifications.clear()

            with patch.object(
                client_manager,
                "start_client",
                new=AsyncMock(side_effect=AuthKeyUnregisteredError(request=None)),
            ):
                state = await access.sync_user(u["id"], notify=True)
            assert state == "suspended"
            assert u["id"] not in client_manager.active_clients
            assert await db.get_session(u["id"]) is None
            assert any("اتصال اکانت" in msg for _, msg in notifications)
            assert all("AuthKey" not in msg and "Traceback" not in msg for _, msg in notifications)

            # Main menu shows 🔗 اتصال اکانت again cleanly after dead session cleanup
            _txt, main_kb = await handlers_mod.render_main_menu_for_user(
                SimpleNamespace(id=8101, first_name="ExpUser", username="expu"),
                await db.get_user(8101),
            )
            assert "connect" in str(main_kb)

    asyncio.run(run())


def test_otp_5_and_6_digits_numpad_and_text():
    # Validator unit tests
    assert validate_telegram_code("12345") == "12345"
    assert validate_telegram_code("123456") == "123456"
    assert validate_telegram_code("۱۲۳ ۴۵۶") == "123456"
    assert validate_telegram_code("١٢-٣٤.٥٦") == "123456"
    assert validate_telegram_code("۱۲۳۴۵") == "12345"
    assert validate_telegram_code("1234") is None
    assert validate_telegram_code("1234567") is None
    assert validate_telegram_code("12ab5") is None

    async def run():
        await _reset_db()
        u = await db.create_user(8201, "OtpUser", "otpu")

        # 1) Inline numpad MUST NOT auto-submit on 5 digits; accepts up to 6 and submits via code_submit
        submitted_codes: list[str] = []

        async def _fake_complete_login(user_db_id: int, code: str) -> str:
            submitted_codes.append(code)
            return "success"

        ctx = SimpleNamespace(
            user_data={"entered_code": "", "awaiting_code": True},
            bot=SimpleNamespace(),
        )

        with patch.object(client_manager, "complete_login", side_effect=_fake_complete_login), \
             patch.object(handlers_mod, "_finalize_and_save", new=AsyncMock(return_value=True)):
            # Enter 5 digits -> NO auto-submit!
            for d in "12345":
                q_d = _FakeQuery(f"code_{d}", 8201)
                await handlers_mod.cb_code_digit(
                    SimpleNamespace(callback_query=q_d, effective_user=q_d.from_user),
                    ctx,
                )
            assert ctx.user_data["entered_code"] == "12345"
            assert submitted_codes == []
            assert "code_submit" in str(kb_mod.numpad_kb("12345"))
            assert "code_submit" not in str(kb_mod.numpad_kb("1234"))

            # Submit 5-digit code cleanly via button
            q_sub5 = _FakeQuery("code_submit", 8201)
            await handlers_mod.cb_code_submit(
                SimpleNamespace(callback_query=q_sub5, effective_user=q_sub5.from_user),
                ctx,
            )
            assert submitted_codes == ["12345"]

            # Enter 6-digit code + extra 7th tap ignored
            submitted_codes.clear()
            ctx.user_data = {"entered_code": "", "awaiting_code": True}
            for d in "6543217":
                q_d = _FakeQuery(f"code_{d}", 8201)
                await handlers_mod.cb_code_digit(
                    SimpleNamespace(callback_query=q_d, effective_user=q_d.from_user),
                    ctx,
                )
            assert ctx.user_data["entered_code"] == "654321"
            assert submitted_codes == []

            q_sub6 = _FakeQuery("code_submit", 8201)
            await handlers_mod.cb_code_submit(
                SimpleNamespace(callback_query=q_sub6, effective_user=q_sub6.from_user),
                ctx,
            )
            assert submitted_codes == ["654321"]

            # 2) Direct text OTP input supports Persian/spaced 6-digit & rejects 4-digit
            submitted_codes.clear()
            ctx_txt = SimpleNamespace(user_data={"awaiting_code": True}, bot=SimpleNamespace())
            sent_chats: list[str] = []

            class _FakeChat:
                id = 8201

                async def send_message(self, text: str, **_kw):
                    sent_chats.append(text)
                    return SimpleNamespace(message_id=700)

            bad_msg = _FakeMsg("1234", 8201)
            await handlers_mod.handle_text_router(
                SimpleNamespace(
                    message=bad_msg,
                    effective_message=bad_msg,
                    effective_user=SimpleNamespace(id=8201, first_name="OtpUser", username="otpu"),
                    effective_chat=_FakeChat(),
                ),
                ctx_txt,
            )
            assert bad_msg.deleted is True
            assert submitted_codes == []
            assert "۵ یا ۶ رقمی" in sent_chats[-1]

            good_msg = _FakeMsg("۱۲۳ ۴۵۶", 8201)
            await handlers_mod.handle_text_router(
                SimpleNamespace(
                    message=good_msg,
                    effective_message=good_msg,
                    effective_user=SimpleNamespace(id=8201, first_name="OtpUser", username="otpu"),
                    effective_chat=_FakeChat(),
                ),
                ctx_txt,
            )
            assert good_msg.deleted is True
            assert submitted_codes == ["123456"]

    asyncio.run(run())
