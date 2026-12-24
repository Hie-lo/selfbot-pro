"""
Phase 24B — Global Audit Fixes Tests:
  1. Admin & .env isolation across plugins/panel.py, bot/ai_panel.py, and plugins/ai_reply.py
  2. Complete FSM user_data cleanup on cmd_start (incl. deep-links), cb_back_main, cmd_cancel, ban_gate
  3. Safe error humanization (safe_user_error_text), /activate Persian usage, zero 🆓 & updated Xp/مسیر ذخیره copy
  4. All 9 high-risk user & admin 2-step (تایید / انصراف) confirmation flows + live dispatcher registration
"""

from __future__ import annotations

import asyncio
import os
import pathlib
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.TemporaryDirectory()
_DB_FILE = os.path.join(_TMP.name, "test_phase24_audit.db")

os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_FILE.replace(os.sep, '/')}"

from telegram import CallbackQuery, Chat, Message, Update, User as TgUser  # noqa: E402
from telegram.ext import Application  # noqa: E402

from bot import admin as admin_mod  # noqa: E402
from bot import admin_content_pool as cp_mod  # noqa: E402
from bot import admin_entitlements as ae_mod  # noqa: E402
from bot import ai_panel as ai_panel_mod  # noqa: E402
from bot import handlers as handlers_mod  # noqa: E402
from bot import inline_games as games_mod  # noqa: E402
from bot import profile_editor as pe_mod  # noqa: E402
from bot import special as special_mod  # noqa: E402
from bot import user_profile as up_mod  # noqa: E402
from core import ai_providers, entitlements, loyalty  # noqa: E402
from core.error_messages import safe_user_error_text  # noqa: E402
from database import db  # noqa: E402
from i18n.en import TEXTS as EN_TEXTS  # noqa: E402
from i18n.fa import TEXTS as FA_TEXTS  # noqa: E402
from plugins.ai_reply import AiReplyPlugin  # noqa: E402
from plugins.panel import PanelPlugin  # noqa: E402


async def _reset_db() -> None:
    await db.close_db()
    if os.path.exists(_DB_FILE):
        os.remove(_DB_FILE)
    await db.init_db()
    entitlements.invalidate_all()


class _FakeBot:
    def __init__(self):
        self.sent: list[dict] = []

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append({"chat_id": chat_id, "text": text, **kwargs})
        return SimpleNamespace(message_id=700 + len(self.sent), chat_id=chat_id)


class _FakeQuery:
    def __init__(self, data: str, tg_user_id: int, *, caption: str | None = None):
        self.data = data
        self.from_user = SimpleNamespace(id=tg_user_id, first_name="Test", username="tst")
        self.message = SimpleNamespace(
            message_id=55,
            chat_id=tg_user_id,
            caption=caption,
            text_html="old" if caption is None else None,
            caption_html=caption,
        )
        self.answers: list[tuple] = []
        self.edits: list[dict] = []

    async def answer(self, text=None, show_alert=False):
        self.answers.append((text, show_alert))

    async def edit_message_text(self, text, reply_markup=None, parse_mode=None, **_kwargs):
        self.edits.append({"kind": "text", "text": text, "reply_markup": reply_markup, "parse_mode": parse_mode})

    async def edit_message_caption(self, caption=None, reply_markup=None, parse_mode=None, **_kwargs):
        self.edits.append({"kind": "caption", "text": caption, "reply_markup": reply_markup, "parse_mode": parse_mode})


class _FakeMsg:
    def __init__(self, text: str, tg_user_id: int, chat_id: int | None = None):
        self.text = text
        self.chat_id = chat_id or tg_user_id
        self.replies: list[tuple[str, dict]] = []

    async def reply_text(self, text: str, **kwargs):
        self.replies.append((text, kwargs))
        return SimpleNamespace(message_id=800 + len(self.replies))


def _cb_upd(q: _FakeQuery) -> SimpleNamespace:
    return SimpleNamespace(
        callback_query=q,
        effective_user=q.from_user,
        effective_chat=SimpleNamespace(id=q.message.chat_id, type="private"),
        effective_message=q.message,
        message=None,
    )


def _msg_upd(m: _FakeMsg, tg_id: int) -> SimpleNamespace:
    u = SimpleNamespace(id=tg_id, first_name="U", username="u")
    return SimpleNamespace(
        message=m,
        effective_message=m,
        effective_user=u,
        effective_chat=SimpleNamespace(id=m.chat_id, type="private"),
        callback_query=None,
    )


def _ctx(user_data=None, bot=None, args=None):
    return SimpleNamespace(
        user_data={} if user_data is None else user_data,
        bot=bot or _FakeBot(),
        args=[] if args is None else args,
    )


def _assert_kb_bytes_ok(kb, label: str) -> None:
    if not kb:
        return
    for row in kb.inline_keyboard:
        for btn in row:
            cb = btn.callback_data
            if cb is not None:
                assert len(cb.encode("utf-8")) <= 64, f"{label}: callback_data > 64B: {cb!r}"


def test_admin_and_env_isolation():
    async def run():
        await _reset_db()
        adm = await db.create_user(42, "Admin", "adm")
        usr = await db.create_user(5001, "Regular", "reg")
        await db.set_user_feature_override(usr["id"], "ai_reply", "allow")

        # 1) plugins/panel.py: failed enable does NOT mention .وضعیت
        registered: list = []

        class _FakePanelClient:
            async def get_me(self):
                return SimpleNamespace(id=5001)

            def add_event_handler(self, fn, ev):
                registered.append((fn, ev))

        panel = PanelPlugin(_FakePanelClient(), usr["id"])
        panel._panel_access = AsyncMock(return_value=({"anti_delete"}, False))
        await panel.start()
        enable_fn = next(fn for fn, _ in registered if fn.__name__ == "enable_cmd")
        edits: list[str] = []

        class _Match:
            def group(self, _idx: int) -> str:
                return "anti_delete"

        class _Ev:
            out = True
            pattern_match = _Match()
            raw_text = ".روشن anti_delete"
            text = ".روشن anti_delete"

            async def edit(self, txt, **_kw):
                edits.append(txt)

            async def delete(self):
                pass

        with (
            patch.object(db, "get_user_by_db_id", new=AsyncMock(return_value={"id": usr["id"], "plan": "premium", "plan_expires_at": None, "is_banned": False})),
            patch("core.access.eligible", return_value=(True, "ok")),
            patch("core.plugin_manager.enable_plugin", new=AsyncMock(return_value=False)),
        ):
            await enable_fn(_Ev())
        assert edits and "الان روشن نشد" in edits[-1] and ".وضعیت" not in edits[-1]

        # 2) bot/ai_panel.py: ai_menu_kb & callbacks hide admin/env/diag tools from non-admin
        kb_user = str(ai_panel_mod.ai_menu_kb(is_admin=False))
        kb_admin = str(ai_panel_mod.ai_menu_kb(is_admin=True))
        assert "ai:providers" not in kb_user and "ai:diag" not in kb_user
        assert "ai:providers" in kb_admin and "ai:diag" in kb_admin

        for act in ("ai:providers", "ai:diag"):
            q_bad = _FakeQuery(act, 5001)
            await ai_panel_mod.cb_ai(_cb_upd(q_bad), _ctx(), usr["id"])
            assert q_bad.answers and q_bad.answers[-1][1] is True
            assert not q_bad.edits

            q_ok = _FakeQuery(act, 42)
            await ai_panel_mod.cb_ai(_cb_upd(q_ok), _ctx(), adm["id"])
            assert q_ok.edits and ("AI" in q_ok.edits[-1]["text"] or "سرویس" in q_ok.edits[-1]["text"])

        # ai:test fallback for non-admin hides .env, error details, and عیب‌یابی
        orig_load = ai_providers.load_providers
        orig_chat = ai_providers.chat
        try:
            ai_providers.load_providers = lambda _cfg=None: []
            q_np = _FakeQuery("ai:test", 5001)
            await ai_panel_mod.cb_ai(_cb_upd(q_np), _ctx(), usr["id"])
            assert ".env" not in (q_np.answers[-1][0] or "")

            ai_providers.load_providers = lambda _cfg=None: [object()]
            ai_providers.chat = AsyncMock(return_value=(None, None))
            ai_providers.set_last_error("secret_prov", "HTTP 401 sk-secret")
            q_fail = _FakeQuery("ai:test", 5001)
            await ai_panel_mod.cb_ai(_cb_upd(q_fail), _ctx(), usr["id"])
            fail_txt = q_fail.edits[-1]["text"]
            assert "secret_prov" not in fail_txt and "عیب‌یابی" not in fail_txt and ".env" not in fail_txt
        finally:
            ai_providers.load_providers = orig_load
            ai_providers.chat = orig_chat

        # 3) plugins/ai_reply.py: .ai سرویس / .ai کلید / .ai چرا / .ai وضعیت hide internals for non-admin
        ar_user = AiReplyPlugin(SimpleNamespace(), usr["id"])
        ar_user._owner_tg = 5001
        ar_user._cfg = {"mode": "عادی", "tone_level": 2, "timezone": "Asia/Tehran"}
        user_notifs: list[str] = []
        ar_user._reply_notify = lambda msg, **_kw: _append_async(user_notifs, msg)
        await ar_user._cmd_providers(SimpleNamespace())
        assert user_notifs[-1] == "🤖 سرویس هوش مصنوعی به‌صورت خودکار توسط Xp مدیریت می‌شود."
        assert ".env" not in user_notifs[-1] and "AI_PROVIDERS" not in user_notifs[-1]

        user_notifs.clear()
        await ar_user._cmd_why(SimpleNamespace(), {"enabled": True}, 9001)
        assert "نسخه‌ی کد" not in user_notifs[-1] and "HTTP 401" not in user_notifs[-1]

        ar_adm = AiReplyPlugin(SimpleNamespace(), adm["id"])
        ar_adm._owner_tg = 42
        adm_notifs: list[str] = []
        ar_adm._reply_notify = lambda msg, **_kw: _append_async(adm_notifs, msg)
        await ar_adm._cmd_providers(SimpleNamespace())
        assert ".env" in adm_notifs[-1]

    asyncio.run(run())


async def _append_async(lst: list, val: str) -> None:
    lst.append(val)


def test_complete_fsm_cleanup():
    async def run():
        await _reset_db()
        await db.create_user(6001, "Fsm", "fsm")

        dirty = {
            "ae_input": {"kind": "x"},
            "bc_draft": {"stage": "x"},
            "profile_input": {"field": "bio"},
            "ef_input": {"gid": "1"},
            "cp_input": {"mode": "add"},
            "awaiting_phone": True,
            "awaiting_2fa": True,
            "awaiting_storage_target": "anti_delete",
            "awaiting_mon_source": True,
            "awaiting_mon_dest": True,
            "awaiting_fwd_search": True,
            "awaiting_fwd_manual": "dst",
            "awaiting_user_msg": 10,
            "awaiting_ai_persona": True,
            "awaiting_reject_req": 5,
            "entered_code": "123",
            "phone_code_hash": "h",
            "login_phone": "+98912",
            "login_phone_hash": "ph",
            "mon_source_ref": "@ch",
            "receipt_plan_title": "1m",
            "user_msg_target": 10,
            "user_msg_text": "hi",
            "keep_other": "safe",
        }

        # 1) cmd_start clears ALL transient keys BEFORE deep-link (shop / start)
        ctx1 = _ctx(user_data=dict(dirty), args=["shop"])
        await handlers_mod.cmd_start(_msg_upd(_FakeMsg("/start shop", 6001), 6001), ctx1)
        for k in dirty:
            if k != "keep_other":
                assert k not in ctx1.user_data, f"cmd_start leaked key: {k}"
        assert ctx1.user_data["keep_other"] == "safe"

        # 2) cb_back_main clears ALL transient keys
        ctx2 = _ctx(user_data=dict(dirty))
        await handlers_mod.cb_back_main(_cb_upd(_FakeQuery("back_main", 6001)), ctx2)
        for k in dirty:
            if k != "keep_other":
                assert k not in ctx2.user_data, f"cb_back_main leaked key: {k}"

        # 3) cmd_cancel clears everything + cleans pending login
        ctx3 = _ctx(user_data=dict(dirty))
        with patch.object(handlers_mod.client_manager, "cleanup_pending", new=AsyncMock()) as cp_mock:
            await handlers_mod.cmd_cancel(_msg_upd(_FakeMsg("/cancel", 6001), 6001), ctx3)
            cp_mock.assert_awaited_once()
        assert ctx3.user_data == {}

        # 4) ban_gate: slash command clears transient keys, normal text preserves awaiting_phone
        ctx4 = _ctx(user_data=dict(dirty))
        await handlers_mod.ban_gate(_msg_upd(_FakeMsg("+989121234567", 6001), 6001), ctx4)
        assert ctx4.user_data.get("awaiting_phone") is True

        await handlers_mod.ban_gate(_msg_upd(_FakeMsg("/help", 6001), 6001), ctx4)
        assert "awaiting_phone" not in ctx4.user_data and "entered_code" not in ctx4.user_data

    asyncio.run(run())


def test_error_humanization_activate_and_copy_hygiene():
    # safe_user_error_text
    assert safe_user_error_text(ValueError("موجودی سکه کافی نیست.")) == "موجودی سکه کافی نیست."
    assert "sqlite" not in safe_user_error_text(ValueError("sqlite3 error: SELECT * FROM users")).lower()
    assert "Traceback" not in safe_user_error_text(ValueError("Traceback\nخطا"))
    assert "telethon" not in safe_user_error_text(RuntimeError("telethon BadFd at 0x7f12")).lower()

    # Copy & zero 🆓 checks
    assert "Xp" in FA_TEXTS["welcome"] and "سلف‌بات پرو" not in FA_TEXTS["welcome"]
    assert "Xp" in EN_TEXTS["welcome"] and "SelfBot Pro" not in EN_TEXTS["welcome"]
    assert FA_TEXTS["btn_storage"] == "📂 مسیر ذخیره"
    assert ai_providers._openai_headers(
        ai_providers.Provider("or", "openai", "https://openrouter.ai/api/v1", "m", ["k"]),
        "k",
    )["X-Title"] == "Xp"

    # Source hygiene scan (excluding *backup*)
    for folder in ("bot", "core", "plugins", "i18n"):
        for p in pathlib.Path(ROOT, folder).rglob("*.py"):
            if "backup" in p.name.lower() or p.name == "error_messages.py":
                continue
            src = p.read_text(encoding="utf-8")
            assert "🆓" not in src, f"Found 🆓 in {p}"

    # /activate Persian usage
    async def _act():
        m = _FakeMsg("/activate", 42)
        await handlers_mod.cmd_activate(_msg_upd(m, 42), _ctx(args=[]))
        assert "فرمت صحیح: /activate" in m.replies[-1][0]
        m2 = _FakeMsg("/activate abc 10", 42)
        await handlers_mod.cmd_activate(_msg_upd(m2, 42), _ctx(args=["abc", "10"]))
        assert "معتبر نیست" in m2.replies[-1][0]

    asyncio.run(_act())


def test_all_9_two_step_confirmations_and_dispatch():
    async def run():
        await _reset_db()
        await db.create_user(42, "Admin", "adm")
        usr = await db.create_user(7100, "User71", "u71")
        uid = usr["id"]
        await loyalty.set_user_tier_manual(uid, "active")
        await loyalty.adjust_user_loyalty_points(uid, 1000)

        # Verify dispatcher routes all new confirmation callbacks
        app = Application.builder().token("1:x").build()
        handlers_mod.register_handlers(app)

        def _first_cb(cb_data: str) -> str | None:
            upd = Update(
                1,
                callback_query=CallbackQuery(
                    id="1",
                    from_user=TgUser(42, "A", False),
                    chat_instance="c",
                    data=cb_data,
                    message=Message(1, None, Chat(42, Chat.PRIVATE)),
                ),
            )
            for grp in sorted(k for k in app.handlers if k >= 0):
                for h in app.handlers[grp]:
                    chk = h.check_update(upd)
                    if chk is not None and chk is not False:
                        return getattr(h.callback, "__name__", None)
            return None

        assert _first_cb("adm_okc_1") == "cb_admin_approve"
        assert _first_cb("adm_rev_1") == "cb_admin_review_restore"
        assert _first_cb("admsubc_7100_1m") == "cb_admin_grant"
        assert _first_cb("admcancelc_7100") == "cb_admin_cancel_sub"
        assert _first_cb("admbanc_7100") == "cb_admin_ban"

        # 1) up:buy_tok -> up:buy_tokc
        before_tok = int((await db.get_user_by_id(uid))["ai_tokens"])
        q1 = _FakeQuery("up:buy_tok:1", 7100)
        await up_mod.cb_user_profile_actions(_cb_upd(q1), _ctx())
        assert "up:buy_tokc:1" in str(q1.edits[-1]["reply_markup"])
        _assert_kb_bytes_ok(q1.edits[-1]["reply_markup"], "up:buy_tok")
        assert (await db.get_user_by_id(uid))["ai_tokens"] == before_tok
        q1c = _FakeQuery("up:buy_tokc:1", 7100)
        await up_mod.cb_user_profile_actions(_cb_upd(q1c), _ctx())
        assert (await db.get_user_by_id(uid))["ai_tokens"] == before_tok + 1

        # 2) ai:wipe -> ai:wipec
        await db.set_user_feature_override(uid, "ai_reply", "allow")
        await db.add_ai_message(uid, 901, "hello", is_out=False)
        q2 = _FakeQuery("ai:wipe:901", 7100)
        await ai_panel_mod.cb_ai(_cb_upd(q2), _ctx(), uid)
        assert "ai:wipec:901" in str(q2.edits[-1]["reply_markup"])
        assert (await db.count_ai_memory(uid, 901))["msg"] == 1
        q2c = _FakeQuery("ai:wipec:901", 7100)
        await ai_panel_mod.cb_ai(_cb_upd(q2c), _ctx(), uid)
        assert (await db.count_ai_memory(uid, 901))["msg"] == 0

        # 3 & 4) pf:phdel -> pf:phdelc & pf:biodel -> pf:biodelc
        await db.update_user_profile(uid, photo_file_id="AgACAgIAAxkBAAIBZ2aValidPhotoId123", bio="سلام من کاربرم")
        q3 = _FakeQuery("pf:phdel", 7100)
        await pe_mod.cb_profile_editor(_cb_upd(q3), _ctx())
        assert "pf:phdelc" in str(q3.edits[-1]["reply_markup"])
        assert (await db.get_user_by_id(uid))["photo_file_id"] is not None
        await pe_mod.cb_profile_editor(_cb_upd(_FakeQuery("pf:phdelc", 7100)), _ctx())
        assert (await db.get_user_by_id(uid))["photo_file_id"] is None

        q4 = _FakeQuery("pf:biodel", 7100)
        await pe_mod.cb_profile_editor(_cb_upd(q4), _ctx())
        assert "pf:biodelc" in str(q4.edits[-1]["reply_markup"])
        assert (await db.get_user_by_id(uid))["bio"] == "سلام من کاربرم"
        await pe_mod.cb_profile_editor(_cb_upd(_FakeQuery("pf:biodelc", 7100)), _ctx())
        assert (await db.get_user_by_id(uid))["bio"] is None

        # 5, 6, 7) admban_ / admsub_ / admcancel_ (+ non-admin guard)
        for bad_cb, fn in (
            ("admbanc_7100", admin_mod.cb_admin_ban),
            ("admcancelc_7100", admin_mod.cb_admin_cancel_sub),
            ("admsubc_7100_1m", admin_mod.cb_admin_grant),
            ("adm_okc_1", admin_mod.cb_admin_approve),
        ):
            qb = _FakeQuery(bad_cb, 7100)
            await fn(_cb_upd(qb), _ctx())
            assert qb.answers[-1][1] is True

        q5 = _FakeQuery("admban_7100", 42)
        await admin_mod.cb_admin_ban(_cb_upd(q5), _ctx())
        assert "admbanc_7100" in str(q5.edits[-1]["reply_markup"])
        assert not (await db.get_user_by_id(uid))["is_banned"]
        await admin_mod.cb_admin_ban(_cb_upd(_FakeQuery("admbanc_7100", 42)), _ctx())
        assert (await db.get_user_by_id(uid))["is_banned"] is True

        q6 = _FakeQuery("admsub_7100_1m", 42)
        await admin_mod.cb_admin_grant(_cb_upd(q6), _ctx())
        assert "admsubc_7100_1m" in str(q6.edits[-1]["reply_markup"])
        assert (await db.get_user_by_id(uid))["plan"] == "free"
        await admin_mod.cb_admin_grant(_cb_upd(_FakeQuery("admsubc_7100_1m", 42)), _ctx())
        assert (await db.get_user_by_id(uid))["plan"] == "premium"

        q7 = _FakeQuery("admcancel_7100", 42)
        await admin_mod.cb_admin_cancel_sub(_cb_upd(q7), _ctx())
        assert "admcancelc_7100" in str(q7.edits[-1]["reply_markup"])
        assert (await db.get_user_by_id(uid))["plan"] == "premium"
        await admin_mod.cb_admin_cancel_sub(_cb_upd(_FakeQuery("admcancelc_7100", 42)), _ctx())
        assert (await db.get_user_by_id(uid))["plan"] == "free"

        # 8) adm_ok_ on photo receipt + adm_rev_ cancel + adm_okc_ execute + double click
        req_sub = await db.create_subscription_request(uid, "1m", "۱ ماهه", 300_000, 30, 7100, 10, "fid_r")
        q8 = _FakeQuery(f"adm_ok_{req_sub['id']}", 42, caption="رسید")
        await admin_mod.cb_admin_approve(_cb_upd(q8), _ctx())
        assert q8.edits[-1]["kind"] == "caption" and f"adm_okc_{req_sub['id']}" in str(q8.edits[-1]["reply_markup"])
        q8_rev = _FakeQuery(f"adm_rev_{req_sub['id']}", 42, caption="تایید؟")
        await admin_mod.cb_admin_review_restore(_cb_upd(q8_rev), _ctx())
        assert f"adm_ok_{req_sub['id']}" in str(q8_rev.edits[-1]["reply_markup"])
        assert (await db.get_user_by_id(uid))["plan"] == "free"
        q8c = _FakeQuery(f"adm_okc_{req_sub['id']}", 42, caption="تایید؟")
        await admin_mod.cb_admin_approve(_cb_upd(q8c), _ctx())
        assert (await db.get_user_by_id(uid))["plan"] == "premium"

        # 9) cp:del -> cp:delc
        item = await db.create_content_pool_item("text", "پست آزمایشی", None, "all", 42)
        q9 = _FakeQuery(f"cp:del:{item['id']}", 42)
        await cp_mod.cb_admin_content_pool(_cb_upd(q9), _ctx())
        assert f"cp:delc:{item['id']}" in str(q9.edits[-1]["reply_markup"])
        assert (await db.get_content_pool_item(item["id"]))["status"] == "queued"
        q9c = _FakeQuery(f"cp:delc:{item['id']}", 42)
        await cp_mod.cb_admin_content_pool(_cb_upd(q9c), _ctx())
        assert (await db.get_content_pool_item(item["id"]))["status"] != "queued"

        # 10) ae:upga / ae:upgr 2-step confirm + non-admin rejection
        await loyalty.adjust_user_loyalty_points(uid, 5000)
        u_req = await loyalty.request_tier_upgrade(uid)
        req_id = u_req["request"]["id"]
        q10_bad = _FakeQuery(f"ae:upgac:{req_id}:n", 7100)
        await ae_mod.cb_admin_entitlements(_cb_upd(q10_bad), _ctx())
        assert q10_bad.answers[-1][1] is True
        q10 = _FakeQuery(f"ae:upga:{req_id}:n", 42)
        await ae_mod.cb_admin_entitlements(_cb_upd(q10), _ctx())
        assert f"ae:upgac:{req_id}:n" in str(q10.edits[-1]["reply_markup"])
        q10c = _FakeQuery(f"ae:upgac:{req_id}:n", 42)
        await ae_mod.cb_admin_entitlements(_cb_upd(q10c), _ctx())
        assert (await db.get_user_by_id(uid))["tier_slug"] == "loyal"

    asyncio.run(run())
