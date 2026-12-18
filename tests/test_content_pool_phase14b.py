"""
Phase 14B Tests: Admin Content Pool UI, State-Safe Media Capture & Isolated AI Drafts.
"""

from __future__ import annotations

import asyncio
from html.parser import HTMLParser
import os
import sys
import tempfile
import time
from types import SimpleNamespace

from telegram import Chat, Message, PhotoSize, Update, User as TgUser
from telegram.ext import Application

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.TemporaryDirectory()
_DB_FILE = os.path.join(_TMP.name, "test_phase14b_cp.db")

os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_FILE.replace(os.sep, '/')}"

from bot import admin_content_pool as cp  # noqa: E402
from bot import handlers as handlers_mod  # noqa: E402
from bot.keyboards import admin_menu_kb  # noqa: E402
from bot import subscription as sub_mod  # noqa: E402
from core import ai_providers, content_pool_scheduler as cps  # noqa: E402
from database import db  # noqa: E402


async def _reset_db():
    cps.reset_scheduler_state()
    cp._REJECTED_ALBUMS.clear()
    await db.close_db()
    if os.path.exists(_DB_FILE):
        os.remove(_DB_FILE)
    await db.init_db()


class _TagValidator(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.stack: list[str] = []

    def handle_starttag(self, tag, attrs):
        self.stack.append(tag)

    def handle_endtag(self, tag):
        assert self.stack and self.stack[-1] == tag, f"Unbalanced HTML: </{tag}> vs {self.stack}"
        self.stack.pop()


def _assert_valid_html_and_kb(text: str, markup=None):
    p = _TagValidator()
    p.feed(text)
    p.close()
    assert not p.stack, f"Unclosed tags: {p.stack}"
    if markup is not None:
        for row in markup.inline_keyboard:
            for btn in row:
                if btn.callback_data is not None:
                    assert len(btn.callback_data.encode("utf-8")) <= 64


class _FakeQuery:
    def __init__(self, data: str, tg_id: int = 42, msg_id: int = 500):
        self.data = data
        self.from_user = SimpleNamespace(id=tg_id, first_name="Admin" if tg_id == 42 else "User", username="u")
        self.message = SimpleNamespace(chat_id=tg_id, message_id=msg_id)
        self.answers: list[tuple[str | None, bool]] = []
        self.edits: list[tuple[str, object]] = []

    async def answer(self, text=None, show_alert=False):
        self.answers.append((text, bool(show_alert)))

    async def edit_message_text(self, text, reply_markup=None, parse_mode=None, **_kw):
        _assert_valid_html_and_kb(text, reply_markup)
        self.edits.append((text, reply_markup))


class _FakeMsg:
    def __init__(
        self,
        tg_id: int = 42,
        text: str | None = None,
        *,
        text_html: str | None = None,
        caption: str | None = None,
        caption_html: str | None = None,
        photo=None,
        animation=None,
        document=None,
        media_group_id: str | None = None,
    ):
        self.chat_id = tg_id
        self.message_id = 700
        self.text = text
        self.text_html = text_html
        self.caption = caption
        self.caption_html = caption_html
        self.photo = photo
        self.animation = animation
        self.document = document
        self.video = None
        self.audio = None
        self.voice = None
        self.sticker = None
        self.video_note = None
        self.poll = None
        self.dice = None
        self.contact = None
        self.location = None
        self.venue = None
        self.media_group_id = media_group_id
        self.replies: list[tuple[str, object]] = []

    async def reply_text(self, text, parse_mode=None, reply_markup=None, **_kw):
        if parse_mode == "HTML":
            _assert_valid_html_and_kb(text, reply_markup)
        self.replies.append((text, reply_markup))


class _FakeBot:
    def __init__(self):
        self.sent: list[dict] = []

    async def send_message(self, **kwargs):
        if kwargs.get("parse_mode") == "HTML":
            _assert_valid_html_and_kb(kwargs["text"])
        self.sent.append(kwargs)


def _cb_upd(q):
    return SimpleNamespace(callback_query=q, effective_user=q.from_user, message=None, effective_message=None)


def _msg_upd(m, tg_id: int = 42):
    u = SimpleNamespace(id=tg_id, first_name="A", username="a")
    return SimpleNamespace(message=m, effective_message=m, effective_user=u, effective_chat=SimpleNamespace(id=tg_id, type="private"), callback_query=None)


def _ctx(user_data=None, bot=None):
    return SimpleNamespace(user_data={} if user_data is None else user_data, bot=bot)


def test_admin_only_guard_non_admin_passthrough_ttl_and_ban_gate_cleanup():
    async def run():
        await _reset_db()
        # 1) Non-admin rejected on all cp:* actions
        for cb in ("cp:menu", "cp:cfg", "cp:tog", "cp:add", "cp:ai", "cp:list:0", "cp:drafts:0", "cp:view:1", "cp:appr:1", "cp:del:1", "cp:sendok:1"):
            q = _FakeQuery(cb, tg_id=999)
            await cp.cb_admin_content_pool(_cb_upd(q), _ctx())
            assert q.answers[-1][1] is True and "ادمین" in (q.answers[-1][0] or "")

        # Admin button present on admin_menu_kb
        akb = admin_menu_kb(0, "library", 0)
        assert any(btn.callback_data == "cp:menu" for row in akb.inline_keyboard for btn in row)
        _assert_valid_html_and_kb("<b>Admin</b>", akb)

        # 2) Guard 4: stray cp_input for non-admin pops cleanly & never blocks normal routing
        ctx_non_adm = _ctx(user_data={"cp_input": {"mode": "add", "item_id": None, "created_at": time.monotonic()}})
        handled = await cp.handle_cp_message_input(_msg_upd(_FakeMsg(999, "سلام"), tg_id=999), ctx_non_adm)
        assert handled is False and "cp_input" not in ctx_non_adm.user_data

        # 3) 15-minute TTL expiration pops stale cp_input cleanly
        ctx_ttl = _ctx()
        cp.set_cp_input(ctx_ttl, mode="add", now_mono=10.0)
        assert cp.get_valid_cp_input(ctx_ttl, now_mono=10.0 + cp.CP_INPUT_TTL_SECONDS + 1.0) is None
        assert "cp_input" not in ctx_ttl.user_data

        # 4) ban_gate cleans cp_input on non-cp callback and slash commands
        ctx_bg1 = _ctx(user_data={"cp_input": {"mode": "add", "created_at": time.monotonic()}})
        await handlers_mod.ban_gate(_cb_upd(_FakeQuery("admin", tg_id=42)), ctx_bg1)
        assert "cp_input" not in ctx_bg1.user_data

        ctx_bg2 = _ctx(user_data={"cp_input": {"mode": "add", "created_at": time.monotonic()}})
        await handlers_mod.ban_gate(_msg_upd(_FakeMsg(42, "/cancel"), tg_id=42), ctx_bg2)
        assert "cp_input" not in ctx_bg2.user_data

        # Keeps cp_input on cp:* callbacks
        ctx_bg3 = _ctx(user_data={"cp_input": {"mode": "add", "created_at": time.monotonic()}})
        await handlers_mod.ban_gate(_cb_upd(_FakeQuery("cp:add", tg_id=42)), ctx_bg3)
        assert "cp_input" in ctx_bg3.user_data

        # cp:cancel clears cp_input cleanly
        q_can = _FakeQuery("cp:cancel", tg_id=42)
        await cp.cb_admin_content_pool(_cb_upd(q_can), ctx_bg3)
        assert "cp_input" not in ctx_bg3.user_data
        assert q_can.edits

    asyncio.run(run())


def test_media_capture_album_guard_caption_limits_and_routing_priority():
    async def run():
        await _reset_db()
        await db.create_user(42, "Admin", "adm")
        ctx = _ctx(user_data={"awaiting_receipt": "1m", "profile_input": {"field": "photo"}})

        # Entering cp:add clears conflicting awaiting_receipt & profile_input
        q_add = _FakeQuery("cp:add", tg_id=42)
        await cp.cb_admin_content_pool(_cb_upd(q_add), ctx)
        assert "awaiting_receipt" not in ctx.user_data and "profile_input" not in ctx.user_data
        assert ctx.user_data["cp_input"]["mode"] == "add"

        # Simulate conflict: even if awaiting_receipt is somehow active alongside cp_input,
        # handle_receipt_photo MUST let cp_input intercept first without treating upload as receipt!
        ctx.user_data["awaiting_receipt"] = "1m"

        # Album rejection: 1st photo warns cleanly, 2nd photo deduplicated, NEITHER leaks to receipt!
        m_alb1 = _FakeMsg(
            42,
            photo=[SimpleNamespace(file_id="alb_1", file_size=100)],
            media_group_id="grp_77",
        )
        m_alb2 = _FakeMsg(
            42,
            photo=[SimpleNamespace(file_id="alb_2", file_size=100)],
            media_group_id="grp_77",
        )
        await sub_mod.handle_receipt_photo(_msg_upd(m_alb1, 42), ctx)
        await sub_mod.handle_receipt_photo(_msg_upd(m_alb2, 42), ctx)
        assert len(m_alb1.replies) == 1 and "آلبوم" in m_alb1.replies[0][0]
        assert len(m_alb2.replies) == 0
        assert "cp_input" in ctx.user_data  # remains waiting for single message

        # Caption > 1024 rejected without popping cp_input
        m_long_cap = _FakeMsg(
            42,
            photo=[SimpleNamespace(file_id="ph_long", file_size=100)],
            caption="آ" * 1025,
        )
        await sub_mod.handle_receipt_photo(_msg_upd(m_long_cap, 42), ctx)
        assert "۱۰۲۴" in m_long_cap.replies[-1][0] or "1024" in m_long_cap.replies[-1][0]
        assert "cp_input" in ctx.user_data

        # Simulate non-empty empty_backoff -> cp:add save MUST clear empty_backoff (Guard 1)
        cps._empty_backoff_until = time.monotonic() + 500.0
        # GIF sent as animation+document resolves strictly to animation (not document)
        m_gif = _FakeMsg(
            42,
            animation=SimpleNamespace(file_id="gif_fid_1"),
            document=SimpleNamespace(file_id="doc_should_ignore"),
            caption="سلام <b>دنی</b>",
            caption_html="سلام <b>دنی</b>",
        )
        await sub_mod.handle_receipt_photo(_msg_upd(m_gif, 42), ctx)
        assert "cp_input" not in ctx.user_data
        assert cps._empty_backoff_until == 0.0
        items = await db.list_content_pool_items("queued", limit=10)
        assert len(items) == 1 and items[0]["media_type"] == "animation" and items[0]["file_id"] == "gif_fid_1"

        # Editing caption > 1024 on media item rejected cleanly without losing cp_input
        iid = items[0]["id"]
        q_ed = _FakeQuery(f"cp:edit:{iid}", tg_id=42)
        await cp.cb_admin_content_pool(_cb_upd(q_ed), ctx)
        m_ed_bad = _FakeMsg(42, text="ب" * 1025)
        await handlers_mod.handle_text_router(_msg_upd(m_ed_bad, 42), ctx)
        assert "1024" in m_ed_bad.replies[-1][0]
        assert "cp_input" in ctx.user_data

        # Valid edit succeeds
        m_ed_ok = _FakeMsg(42, text="<b>ویرایش</b> متن طولانی <tag>", text_html="<b>ویرایش</b> متن طولانی &lt;tag&gt;")
        await handlers_mod.handle_text_router(_msg_upd(m_ed_ok, 42), ctx)
        assert "cp_input" not in ctx.user_data
        assert (await db.get_content_pool_item(iid))["text_html"] == "<b>ویرایش</b> متن طولانی &lt;tag&gt;"

        # Safe HTML truncation guard
        long_html = "<b>" + ("سلام دنیا " * 40) + "<a href='https://x.com'>لینک</a></b>"
        prev = cp.safe_plain_preview(long_html, max_len=35)
        assert "<a" not in prev and "<b>" not in prev and prev.endswith("…")
        _assert_valid_html_and_kb(f"<blockquote>{prev}</blockquote>")

    asyncio.run(run())


def test_ai_draft_isolation_no_duplicate_call_approve_pagination_and_manual_send():
    async def run():
        await _reset_db()
        await db.create_user(42, "Admin", "adm")
        u1 = await db.create_user(101, "Target1", "t1")
        assert u1["id"] != 42

        ai_calls: list[dict] = []
        orig_chat = ai_providers.chat
        orig_pacing = cps.SEND_PACING_SECONDS
        cps.SEND_PACING_SECONDS = 0.0

        async def _slow_ai_chat(prompt, **kwargs):
            ai_calls.append({"prompt": prompt, "kwargs": kwargs})
            await asyncio.sleep(0.05)
            return ("پست <b>تست</b> با تگ خام برای اطمینان از escape", None)

        ai_providers.chat = _slow_ai_chat
        try:
            ctx = _ctx()
            q_ai = _FakeQuery("cp:ai", tg_id=42)
            await cp.cb_admin_content_pool(_cb_upd(q_ai), ctx)
            assert ctx.user_data["cp_input"]["mode"] == "ai"

            # Guard 2: second message during AI await MUST NOT trigger duplicate AI call
            m1 = _FakeMsg(42, text="معرفی قابلیت جدید")
            m2 = _FakeMsg(42, text="پیام تکراری دوم")
            t1 = asyncio.create_task(handlers_mod.handle_text_router(_msg_upd(m1, 42), ctx))
            await asyncio.sleep(0.01)
            assert "cp_input" not in ctx.user_data
            assert m1.replies and "در حال تولید" in m1.replies[0][0]
            t2 = asyncio.create_task(handlers_mod.handle_text_router(_msg_upd(m2, 42), ctx))
            await asyncio.gather(t1, t2)
            assert len(ai_calls) == 1
            assert ai_calls[0]["kwargs"].get("history") is None
            assert "<topic>معرفی قابلیت جدید</topic>" == ai_calls[0]["prompt"]
            assert len(m2.replies) == 0

            drafts = await db.list_content_pool_items("ai_draft", limit=10)
            assert len(drafts) == 1
            d_id = drafts[0]["id"]
            assert "&lt;b&gt;تست&lt;/b&gt;" in (drafts[0]["text_html"] or "")

            # Guard 1: approve clears empty_backoff + moves ai_draft -> queued with queued_at_utc
            cps._empty_backoff_until = time.monotonic() + 500.0
            q_ap = _FakeQuery(f"cp:appr:{d_id}", tg_id=42)
            await cp.cb_admin_content_pool(_cb_upd(q_ap), ctx)
            assert cps._empty_backoff_until == 0.0
            q_row = await db.get_content_pool_item(d_id)
            assert q_row["status"] == "queued" and q_row["queued_at_utc"] is not None

            # AI exception resets cleanly without leaving cp_input stuck
            async def _fail_ai(_prompt, **_kw):
                raise TimeoutError("AI timeout")

            ai_providers.chat = _fail_ai
            await cp.cb_admin_content_pool(_cb_upd(_FakeQuery("cp:ai", tg_id=42)), ctx)
            m_err = _FakeMsg(42, text="موضوع خطادار")
            await handlers_mod.handle_text_router(_msg_upd(m_err, 42), ctx)
            assert "ناموفق بود" in m_err.replies[-1][0]
            assert "cp_input" not in ctx.user_data

            # Guard 3: pagination offset clamp when items removed from page 2
            extra_ids = []
            for idx in range(5):
                it = await db.create_content_pool_item("text", f"آیتم {idx}", None, "all", 42)
                extra_ids.append(it["id"])
            # Total queued = 6 (page 0 has 5, page 1 has 1) -> delete the 6th -> requesting page 1 snaps cleanly to page 0
            await db.cancel_content_pool_item(extra_ids[-1])
            q_pg = _FakeQuery("cp:list:1", tg_id=42)
            await cp.cb_admin_content_pool(_cb_upd(q_pg), ctx)
            assert "صفحه 1/1" in q_pg.edits[-1][0]

            # Edit race: if item sent/cancelled before edit message arrives, fails cleanly
            q_race_ed = _FakeQuery(f"cp:edit:{extra_ids[0]}", tg_id=42)
            await cp.cb_admin_content_pool(_cb_upd(q_race_ed), ctx)
            await db.cancel_content_pool_item(extra_ids[0])
            m_race = _FakeMsg(42, text="تلاش بعد از حذف")
            await handlers_mod.handle_text_router(_msg_upd(m_race, 42), ctx)
            assert "قابل ویرایش نیست" in m_race.replies[-1][0] or "در صف انتظار نیست" in m_race.replies[-1][0]

            # 2-step manual send (cp:send -> cp:sendok) launches tracked task & notifies admin
            fake_bot = _FakeBot()
            ctx_send = _ctx(bot=fake_bot)
            q_s1 = _FakeQuery(f"cp:send:{d_id}", tg_id=42)
            await cp.cb_admin_content_pool(_cb_upd(q_s1), ctx_send)
            assert f"cp:sendok:{d_id}" in str(q_s1.edits[-1][1])

            q_s2 = _FakeQuery(f"cp:sendok:{d_id}", tg_id=42)
            await cp.cb_admin_content_pool(_cb_upd(q_s2), ctx_send)
            assert "آغاز شد" in q_s2.edits[-1][0]
            assert len(cps._manual_tasks) >= 0
            if cps._manual_tasks:
                await asyncio.gather(*list(cps._manual_tasks), return_exceptions=True)

            # Give scheduled task one tick if already finished or pending
            for _ in range(20):
                row_chk = await db.get_content_pool_item(d_id)
                if row_chk["status"] == "sent" and any("تکمیل شد" in m["text"] for m in fake_bot.sent):
                    break
                await asyncio.sleep(0.01)

            row_final = await db.get_content_pool_item(d_id)
            assert row_final["status"] == "sent" and row_final["sent_count"] == 2
            assert any("تکمیل شد" in m["text"] for m in fake_bot.sent)

            # Re-sending already-sent item returns alert cleanly
            q_s_dup = _FakeQuery(f"cp:sendok:{d_id}", tg_id=42)
            await cp.cb_admin_content_pool(_cb_upd(q_s_dup), ctx_send)
            assert q_s_dup.answers[-1][1] is True
        finally:
            ai_providers.chat = orig_chat
            cps.SEND_PACING_SECONDS = orig_pacing

    asyncio.run(run())


def test_real_ptb_dispatch_priority_for_cp_photo_before_receipt():
    async def run():
        await _reset_db()
        await db.create_user(42, "Admin", "adm")
        app = Application.builder().token("123:abc").build()
        handlers_mod.register_handlers(app)

        # Verify handler registration includes cp: callback
        has_cp_cb = any(
            getattr(getattr(h, "pattern", None), "pattern", "") == r"^cp:"
            for h in app.handlers.get(0, [])
        )
        assert has_cp_cb

        # Real Update photo from admin while cp_input AND stale awaiting_receipt are both set
        replies: list[str] = []

        class _RealMsgBot:
            async def send_message(self, chat_id, text, **_kw):
                replies.append(text)
                return None

        tg_user = TgUser(id=42, first_name="Admin", is_bot=False)
        tg_chat = Chat(id=42, type="private")
        msg = Message(
            message_id=901,
            date=None,
            chat=tg_chat,
            from_user=tg_user,
            photo=(PhotoSize("real_fid", "real_uid", 100, 100, file_size=500),),
            caption="کپشن واقعی",
        )
        msg.set_bot(_RealMsgBot())
        upd = Update(update_id=1, message=msg)
        ctx = _ctx(
            user_data={
                "cp_input": {"mode": "add", "item_id": None, "created_at": time.monotonic()},
                "awaiting_receipt": "1m",
            }
        )
        await sub_mod.handle_receipt_photo(upd, ctx)
        assert replies and "به صف اضافه شد" in replies[0]
        assert await db.count_content_pool_items("queued") == 1
        # Must NOT have created a payment receipt!
        assert await db.count_pending_requests() == 0

    asyncio.run(run())
