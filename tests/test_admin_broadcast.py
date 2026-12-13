"""
Phase 4 unit & integration tests (bot/admin_broadcast.py + DB segmentation + wiring):
  • Strict admin-only guard on all bc:* callbacks and message capture
  • callback_data <= 64 UTF-8 bytes & valid bot/ui_theme.py styles on all keyboards
  • Deduplicated DB segmentation (all, active_sub, connected with multi-sessions, tier:<slug>)
  • Exact message capture (text + photo, album guard, service guard, preview BadRequest revert)
  • Real PTB Application dispatch priority (never intercepts regular users or idle admin)
  • Stale bc_draft cleanup + expired button safety
  • End-to-end worker (RetryAfter retry, Forbidden, BadRequest, double-click TOCTOU lock,
    instant cancel during FloodWait, deleted-source abort)
"""

import asyncio
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.TemporaryDirectory()
_DB_FILE = os.path.join(_TMP.name, "test_admin_broadcast.db")

os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_FILE.replace(os.sep, '/')}"

from sqlalchemy import insert  # noqa: E402
from telegram import Chat, Message, PhotoSize, Update, User as TgUser  # noqa: E402
from telegram.error import BadRequest, Forbidden, RetryAfter  # noqa: E402
from telegram.ext import Application, ApplicationHandlerStop  # noqa: E402

import bot.admin as admin_mod  # noqa: E402
import bot.admin_broadcast as bc  # noqa: E402
import bot.handlers as handlers_mod  # noqa: E402
from bot.keyboards import admin_menu_kb  # noqa: E402
from core.security import calc_plan_expiry  # noqa: E402
from database import db  # noqa: E402
from database.models import AccountSession  # noqa: E402


class _FakeQuery:
    def __init__(self, data: str, tg_id: int, msg_id: int = 500):
        self.data = data
        self.from_user = SimpleNamespace(id=tg_id, first_name="A", username="a")
        self.message = SimpleNamespace(chat_id=tg_id, message_id=msg_id)
        self.answers: list[tuple[str | None, bool]] = []
        self.edits: list[tuple[str, object]] = []

    async def answer(self, text=None, show_alert=False):
        self.answers.append((text, bool(show_alert)))

    async def edit_message_text(self, text, reply_markup=None, parse_mode=None, **_kw):
        self.edits.append((text, reply_markup))


class _FakeMsg:
    def __init__(
        self,
        tg_id: int,
        text: str | None = None,
        *,
        photo=None,
        media_group_id: str | None = None,
        msg_id: int = 601,
    ):
        self.chat_id = tg_id
        self.message_id = msg_id
        self.text = text
        self.caption = None
        self.photo = photo
        self.video = None
        self.document = None
        self.voice = None
        self.audio = None
        self.animation = None
        self.sticker = None
        self.video_note = None
        self.poll = None
        self.dice = None
        self.location = None
        self.venue = None
        self.contact = None
        self.media_group_id = media_group_id
        self.replies: list[tuple[str, object]] = []

    async def reply_text(self, text, reply_markup=None, parse_mode=None, **_kw):
        self.replies.append((text, reply_markup))


class _FakeBot:
    def __init__(self):
        self.copies: list[tuple[int, int, int]] = []
        self.sent: list[dict] = []
        self.edits: list[dict] = []
        self.copy_behavior = {}  # chat_id -> list[str | Exception] or callable
        self.preview_error: Exception | None = None

    async def copy_message(self, chat_id: int, from_chat_id: int, message_id: int):
        self.copies.append((chat_id, from_chat_id, message_id))
        if chat_id == from_chat_id and self.preview_error is not None:
            raise self.preview_error
        beh = self.copy_behavior.get(chat_id)
        if callable(beh):
            res = beh(chat_id, from_chat_id, message_id)
            if isinstance(res, Exception):
                raise res
            return SimpleNamespace(message_id=900)
        if isinstance(beh, list) and beh:
            nxt = beh.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
        return SimpleNamespace(message_id=900)

    async def send_message(self, chat_id: int, text: str, **kwargs):
        self.sent.append({"chat_id": chat_id, "text": text, **kwargs})
        return SimpleNamespace(message_id=901)

    async def edit_message_text(self, chat_id: int, message_id: int, text: str, **kwargs):
        self.edits.append({"chat_id": chat_id, "message_id": message_id, "text": text, **kwargs})
        return SimpleNamespace(message_id=message_id)


class _Ctx:
    def __init__(self, bot=None, user_data=None):
        self.bot = bot or _FakeBot()
        self.user_data = user_data if user_data is not None else {}


def _cb_upd(query, tg_id: int | None = None):
    uid = tg_id if tg_id is not None else query.from_user.id
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=uid, first_name="U", username="u"),
        effective_chat=SimpleNamespace(id=uid, type="private"),
        effective_message=None,
        callback_query=query,
        message=None,
        inline_query=None,
    )


def _msg_upd(msg, tg_id: int):
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=tg_id, first_name="U", username="u"),
        effective_chat=SimpleNamespace(id=tg_id, type="private"),
        effective_message=msg,
        callback_query=None,
        message=msg,
        inline_query=None,
    )


def _validate_kb_styles_and_bytes(markup, seen_max: list[int]) -> None:
    if markup is None:
        return
    for row in markup.inline_keyboard:
        for btn in row:
            cb = btn.callback_data
            if cb is not None:
                b = len(cb.encode("utf-8"))
                seen_max[0] = max(seen_max[0], b)
                assert b <= 64, f"callback_data exceeds 64 bytes: {cb!r}"
            d = btn.to_dict()
            assert d.get("style") in (None, "primary", "success", "danger")


async def run_all():
    await db.init_db()
    orig_delay = bc.DEFAULT_SEND_DELAY
    bc.DEFAULT_SEND_DELAY = 0.0

    try:
        # ── Seed realistic users & sessions ──
        admin_u = await db.create_user(42, "Admin", "adm")
        u_sub_conn = await db.create_user(101, "SubConn", "u101")
        u_free_conn = await db.create_user(102, "FreeConn", "u102")
        u_expired_disc = await db.create_user(103, "ExpDisc", "u103")
        u_loyal = await db.create_user(104, "LoyalU", "u104")
        u_banned = await db.create_user(105, "BannedU", "u105")

        await db.update_user(101, plan="premium", plan_expires_at=calc_plan_expiry(20, None))
        await db.update_user(103, plan="premium", plan_expires_at=calc_plan_expiry(-5, None))
        await db.update_user(104, plan="premium", plan_expires_at=calc_plan_expiry(10, None), tier_slug="loyal")
        await db.update_user(105, plan="premium", plan_expires_at=calc_plan_expiry(10, None), is_banned=True)

        # Insert multiple AccountSession rows for u_sub_conn to test SELECT DISTINCT deduplication
        async with db._session() as s:
            await s.execute(insert(AccountSession).values(
                user_id=u_sub_conn["id"], phone_hash="h1", status="connected", is_connected=True
            ))
            await s.execute(insert(AccountSession).values(
                user_id=u_sub_conn["id"], phone_hash="h2", status="active", is_connected=False
            ))
            await s.execute(insert(AccountSession).values(
                user_id=u_free_conn["id"], phone_hash="h3", status="active", is_connected=False
            ))
            await s.execute(insert(AccountSession).values(
                user_id=u_expired_disc["id"], phone_hash="h4", status="suspended", is_connected=False
            ))
            await s.execute(insert(AccountSession).values(
                user_id=u_banned["id"], phone_hash="h5", status="connected", is_connected=True
            ))

        # ── 1) DB segmentation accuracy & zero-duplicate check ──
        ids_all = await db.list_broadcast_recipient_ids("all", exclude_telegram_id=42)
        assert ids_all == [101, 102, 103, 104], f"Unexpected all IDs: {ids_all}"

        ids_sub = await db.list_broadcast_recipient_ids("active_sub", exclude_telegram_id=42)
        assert ids_sub == [101, 104], f"Unexpected active_sub IDs: {ids_sub}"

        ids_conn = await db.list_broadcast_recipient_ids("connected", exclude_telegram_id=42)
        assert ids_conn == [101, 102], f"Expected deduplicated [101, 102], got: {ids_conn}"
        assert await db.count_broadcast_recipients("connected", exclude_telegram_id=42) == 2

        ids_loyal = await db.list_broadcast_recipient_ids("tier", tier_slug="loyal", exclude_telegram_id=42)
        assert ids_loyal == [104]
        ids_vip = await db.list_broadcast_recipient_ids("tier", tier_slug="vip", exclude_telegram_id=42)
        assert ids_vip == []

        try:
            await db.list_broadcast_recipient_ids("unknown_kind")
            raise AssertionError("Expected ValueError for unknown audience_kind")
        except ValueError:
            pass

        # ── 2) Non-admin rejection across all bc:* callbacks and capture ──
        non_adm_ctx = _Ctx(user_data={"bc_draft": {"stage": "awaiting_content", "audience_kind": "all"}})
        for cb_data in (
            "bc:home", "bc:aud:all", "bc:aud:tiers", "bc:tier:starter",
            "bc:confirm", "bc:cancel_draft", "bc:status", "bc:cancel_run",
        ):
            q_na = _FakeQuery(cb_data, 999)
            await bc.cb_admin_broadcast(_cb_upd(q_na, 999), non_adm_ctx)
            assert q_na.answers[-1][1] is True and bc._active_job is None

        m_na = _FakeMsg(999, "hack")
        await bc.handle_bc_message_input(_msg_upd(m_na, 999), non_adm_ctx)
        assert not m_na.replies and not non_adm_ctx.bot.copies

        # ── 3) Keyboards: max callback_data <= 64 bytes & valid styles ──
        max_bytes = [0]
        _validate_kb_styles_and_bytes(admin_menu_kb(1, "library", pending_upgrades=1), max_bytes)
        assert "bc:home" in str(admin_menu_kb())
        _validate_kb_styles_and_bytes(bc._home_kb({"all": 4, "active_sub": 2, "connected": 2}), max_bytes)
        _validate_kb_styles_and_bytes(bc._tiers_kb([("starter", "ساده", 3), ("vip", "ویژه", 0)]), max_bytes)
        _validate_kb_styles_and_bytes(bc._compose_kb(), max_bytes)
        _validate_kb_styles_and_bytes(bc._confirm_kb(), max_bytes)
        _validate_kb_styles_and_bytes(bc._running_kb(), max_bytes)
        _validate_kb_styles_and_bytes(bc._finished_kb(), max_bytes)
        assert max_bytes[0] <= 64

        # ── 4) 0-recipient guard on empty tier + expired button safety ──
        ctx = _Ctx()
        q_home = _FakeQuery("bc:home", 42)
        await bc.cb_admin_broadcast(_cb_upd(q_home, 42), ctx)
        assert "همه کاربران" in q_home.edits[-1][0]

        q_tiers = _FakeQuery("bc:aud:tiers", 42)
        await bc.cb_admin_broadcast(_cb_upd(q_tiers, 42), ctx)
        assert "bc:tier:vip" in str(q_tiers.edits[-1][1])

        q_empty_tier = _FakeQuery("bc:tier:vip", 42)
        await bc.cb_admin_broadcast(_cb_upd(q_empty_tier, 42), ctx)
        assert q_empty_tier.answers[-1] == ("⚠️ هیچ کاربری با این فیلتر پیدا نشد.", True)
        assert "bc_draft" not in ctx.user_data

        # Stale bc:confirm / idle bc:status / idle bc:cancel_run
        for stale_cb in ("bc:confirm", "bc:status", "bc:cancel_run"):
            q_st = _FakeQuery(stale_cb, 42)
            await bc.cb_admin_broadcast(_cb_upd(q_st, 42), _Ctx())
            assert q_st.answers[-1][1] is True

        # ── 5) Draft capture: album guard, service guard, preview BadRequest revert, text + photo ──
        q_sel = _FakeQuery("bc:aud:active_sub", 42)
        await bc.cb_admin_broadcast(_cb_upd(q_sel, 42), ctx)
        assert ctx.user_data["bc_draft"]["stage"] == "awaiting_content"

        # Album rejected, stage stays awaiting_content
        m_alb = _FakeMsg(42, photo=[SimpleNamespace(file_id="p1")], media_group_id="alb_1")
        try:
            await bc.handle_bc_message_input(_msg_upd(m_alb, 42), ctx)
            raise AssertionError("Expected ApplicationHandlerStop for album")
        except ApplicationHandlerStop:
            pass
        assert "آلبوم" in m_alb.replies[-1][0]
        assert ctx.user_data["bc_draft"]["stage"] == "awaiting_content"

        # Non-copyable service message rejected, stage stays awaiting_content
        m_srv = _FakeMsg(42, text=None)
        try:
            await bc.handle_bc_message_input(_msg_upd(m_srv, 42), ctx)
            raise AssertionError("Expected ApplicationHandlerStop for service msg")
        except ApplicationHandlerStop:
            pass
        assert "قابل ارسال همگانی نیست" in m_srv.replies[-1][0]
        assert ctx.user_data["bc_draft"]["stage"] == "awaiting_content"

        # Preview BadRequest reverts stage to awaiting_content
        ctx.bot.preview_error = BadRequest("Cannot copy")
        m_bad = _FakeMsg(42, text="hello")
        try:
            await bc.handle_bc_message_input(_msg_upd(m_bad, 42), ctx)
        except ApplicationHandlerStop:
            pass
        assert ctx.user_data["bc_draft"]["stage"] == "awaiting_content"
        assert "پیش‌نمایش ناموفق بود" in m_bad.replies[-1][0]
        ctx.bot.preview_error = None

        # Rapid double message when processing does not duplicate preview
        ctx_proc = _Ctx(user_data={"bc_draft": {"stage": "processing", "audience_kind": "all"}})
        m_dup = _FakeMsg(42, text="dup")
        try:
            await bc.handle_bc_message_input(_msg_upd(m_dup, 42), ctx_proc)
            raise AssertionError("Expected ApplicationHandlerStop")
        except ApplicationHandlerStop:
            pass
        assert not ctx_proc.bot.copies

        # Photo broadcast capture + exact preview + confirmation card
        m_photo = _FakeMsg(42, photo=[SimpleNamespace(file_id="pic_1")], msg_id=777)
        try:
            await bc.handle_bc_message_input(_msg_upd(m_photo, 42), ctx)
        except ApplicationHandlerStop:
            pass
        assert ctx.user_data["bc_draft"]["stage"] == "awaiting_confirm"
        assert ctx.bot.copies[-1] == (42, 42, 777)
        assert "bc:confirm" in str(ctx.bot.sent[-1]["reply_markup"])
        assert "2" in ctx.bot.sent[-1]["text"]

        # ── 6) Real PTB Application routing: regular user photo/text & idle admin NOT intercepted ──
        from telegram.ext import TypeHandler
        app = Application.builder().token("1:x").build()
        handlers_mod.register_handlers(app)

        group0_hits: list[tuple[int, str]] = []
        orig_receipt = handlers_mod.handle_receipt_photo
        orig_text_router = handlers_mod.handle_text_router

        async def _probe_receipt(upd, c):
            group0_hits.append((upd.effective_user.id, "receipt"))

        async def _probe_text(upd, c):
            group0_hits.append((upd.effective_user.id, "text"))

        # Replace callbacks inside registered group 0 handlers to verify end-to-end delivery
        for h in app.handlers[0]:
            if getattr(h, "callback", None) is orig_receipt:
                h.callback = _probe_receipt
            elif getattr(h, "callback", None) is orig_text_router:
                h.callback = _probe_text

        tg_user_reg = TgUser(id=101, first_name="U", is_bot=False)
        tg_admin = TgUser(id=42, first_name="Adm", is_bot=False)
        chat_reg = Chat(id=101, type=Chat.PRIVATE)
        chat_adm = Chat(id=42, type=Chat.PRIVATE)

        probe_bot = _FakeBot()
        app.bot = probe_bot
        app._initialized = True

        # Verify group layout: -2 (ban_gate), -1 (handle_bc_message_input), 0 (receipt & text)
        assert [getattr(h.callback, "__name__", "") for h in app.handlers[-2]] == ["ban_gate"]
        assert [getattr(h.callback, "__name__", "") for h in app.handlers[-1]] == ["handle_bc_message_input"]

        # Regular user sending photo + text -> reaches group 0 cleanly
        m_reg_photo = Message(
            message_id=310, date=None, chat=chat_reg, from_user=tg_user_reg,
            photo=[PhotoSize(file_id="f1", file_unique_id="u1", width=10, height=10)],
        )
        m_reg_photo._unfreeze()
        upd_rp = Update(update_id=5001, message=m_reg_photo)
        upd_rp._unfreeze()
        await app.process_update(upd_rp)

        m_reg_txt = _FakeMessage_ptb(tg_user_reg, chat_reg, "سلام کاربر")
        upd_rt = Update(update_id=5002, message=m_reg_txt)
        upd_rt._unfreeze()
        await app.process_update(upd_rt)

        # Idle admin (no bc_draft) sending text -> reaches group 0 cleanly
        m_adm_idle = _FakeMessage_ptb(tg_admin, chat_adm, "ادمین عادی")
        upd_ai = Update(update_id=5003, message=m_adm_idle)
        upd_ai._unfreeze()
        await app.process_update(upd_ai)

        assert (101, "receipt") in group0_hits
        assert (101, "text") in group0_hits
        assert (42, "text") in group0_hits

        # Active admin bc_draft stage="awaiting_content" -> intercepted BEFORE group 0
        group0_hits.clear()
        app.user_data[42]["bc_draft"] = {
            "stage": "awaiting_content",
            "audience_kind": "all",
            "tier_slug": None,
            "audience_label": "👥 همه کاربران",
        }
        m_adm_bc = _FakeMessage_ptb(tg_admin, chat_adm, "متن همگانی")
        m_adm_bc.set_bot(probe_bot)
        upd_abc = Update(update_id=5004, message=m_adm_bc)
        upd_abc._unfreeze()
        await app.process_update(upd_abc)
        assert (42, "text") not in group0_hits
        assert app.user_data[42]["bc_draft"]["stage"] == "awaiting_confirm"
        assert probe_bot.copies[-1] == (42, 42, 301)

        # Admin non-bc callback & slash command clear stale bc_draft
        stale_ctx = _Ctx(user_data={"bc_draft": {"stage": "awaiting_content", "audience_kind": "all"}})
        await handlers_mod.ban_gate(_cb_upd(_FakeQuery("features", 42), 42), stale_ctx)
        assert "bc_draft" not in stale_ctx.user_data

        stale_ctx2 = _Ctx(user_data={"bc_draft": {"stage": "awaiting_content", "audience_kind": "all"}})
        await handlers_mod.cmd_start(_msg_upd(_FakeMsg(42, "/start"), 42), stale_ctx2)
        assert "bc_draft" not in stale_ctx2.user_data

        stale_ctx_cancel = _Ctx(user_data={"bc_draft": {"stage": "awaiting_content", "audience_kind": "all"}})
        await handlers_mod.cmd_cancel(_msg_upd(_FakeMsg(42, "/cancel"), 42), stale_ctx_cancel)
        assert "bc_draft" not in stale_ctx_cancel.user_data

        # cb_admin also clears bc_draft without touching active job
        stale_ctx3 = _Ctx(user_data={"bc_draft": {"stage": "awaiting_content", "audience_kind": "all"}})
        await admin_mod.cb_admin(_cb_upd(_FakeQuery("admin", 42), 42), stale_ctx3)
        assert "bc_draft" not in stale_ctx3.user_data

        # ── 7) Worker execution: sent, Forbidden, BadRequest, RetryAfter retry, double-click TOCTOU ──
        bot_exec = _FakeBot()
        # Recipients for "all" excluding 42: [101, 102, 103, 104]
        # 101: RetryAfter(0.01) then succeed; 102: Forbidden; 103: BadRequest("chat not found"); 104: success
        bot_exec.copy_behavior[101] = [RetryAfter(0.01), "ok"]
        bot_exec.copy_behavior[102] = [Forbidden("bot was blocked by the user")]
        bot_exec.copy_behavior[103] = [BadRequest("Chat not found")]

        ctx_exec = _Ctx(
            bot=bot_exec,
            user_data={
                "bc_draft": {
                    "stage": "awaiting_confirm",
                    "audience_kind": "all",
                    "tier_slug": None,
                    "audience_label": "👥 همه کاربران",
                    "source_chat_id": 42,
                    "source_message_id": 888,
                }
            },
        )
        q_c1 = _FakeQuery("bc:confirm", 42, msg_id=950)
        q_c2 = _FakeQuery("bc:confirm", 42, msg_id=950)
        await asyncio.gather(
            bc.cb_admin_broadcast(_cb_upd(q_c1, 42), ctx_exec),
            bc.cb_admin_broadcast(_cb_upd(q_c2, 42), ctx_exec),
        )
        # Exactly one launch succeeded and reserved/ran a single job
        job = bc._active_job
        if job is not None and job.task is not None:
            await job.task
        assert bc._active_job is None
        # Each recipient tried cleanly: 101 tried twice (RetryAfter -> success), 102/103/104 once each
        copied_101 = [c for c in bot_exec.copies if c[0] == 101]
        copied_104 = [c for c in bot_exec.copies if c[0] == 104]
        assert len(copied_101) == 2 and len(copied_104) == 1
        final_txt = bot_exec.edits[-1]["text"]
        assert "تکمیل شد" in final_txt
        assert "ارسال موفق: <b>2</b>" in final_txt
        assert "مسدود/غیرفعال: <b>1</b>" in final_txt
        assert "خطا: <b>1</b>" in final_txt

        # ── 8) Instant cancel mid RetryAfter backoff ──
        bot_can = _FakeBot()
        bot_can.copy_behavior[101] = ["ok"]
        bot_can.copy_behavior[102] = [RetryAfter(30.0)]  # Long FloodWait must wake immediately!
        ctx_can = _Ctx(
            bot=bot_can,
            user_data={
                "bc_draft": {
                    "stage": "awaiting_confirm",
                    "audience_kind": "all",
                    "tier_slug": None,
                    "audience_label": "👥 همه کاربران",
                    "source_chat_id": 42,
                    "source_message_id": 889,
                }
            },
        )
        await bc.cb_admin_broadcast(_cb_upd(_FakeQuery("bc:confirm", 42, msg_id=960), 42), ctx_can)
        active = bc._active_job
        assert active is not None
        # Wait briefly until recipient 101 is sent and worker enters RetryAfter sleep on 102
        for _ in range(50):
            if active.processed >= 1 and any(c[0] == 102 for c in bot_can.copies):
                break
            await asyncio.sleep(0.01)

        t0 = asyncio.get_running_loop().time()
        await bc.cb_admin_broadcast(_cb_upd(_FakeQuery("bc:cancel_run", 42, msg_id=960), 42), ctx_can)
        await asyncio.wait_for(active.task, timeout=2.0)
        elapsed_cancel = asyncio.get_running_loop().time() - t0
        assert elapsed_cancel < 1.5, f"Cancel did not interrupt FloodWait immediately ({elapsed_cancel}s)"
        assert bc._active_job is None
        can_txt = bot_can.edits[-1]["text"]
        assert "متوقف شد" in can_txt
        assert "باقی‌مانده: <b>3</b>" in can_txt
        assert not any(c[0] in (103, 104) for c in bot_can.copies)

        # ── 9) Source message deleted mid-broadcast aborts remaining recipients ──
        bot_del = _FakeBot()
        bot_del.copy_behavior[101] = ["ok"]
        bot_del.copy_behavior[102] = [BadRequest("Message to copy not found")]
        ctx_del = _Ctx(
            bot=bot_del,
            user_data={
                "bc_draft": {
                    "stage": "awaiting_confirm",
                    "audience_kind": "all",
                    "tier_slug": None,
                    "audience_label": "👥 همه کاربران",
                    "source_chat_id": 42,
                    "source_message_id": 890,
                }
            },
        )
        await bc.cb_admin_broadcast(_cb_upd(_FakeQuery("bc:confirm", 42, msg_id=970), 42), ctx_del)
        await bc._active_job.task
        assert bc._active_job is None
        assert "پیام مبدا حذف شده بود" in bot_del.edits[-1]["text"]
        assert not any(c[0] in (103, 104) for c in bot_del.copies)

    finally:
        bc.DEFAULT_SEND_DELAY = orig_delay
        bc._active_job = None
        await db.close_db()

    print("Phase 4 admin broadcast tests passed OK")


def _FakeMessage_ptb(tg_user: TgUser, chat: Chat, text: str):
    m = Message(message_id=301, date=None, chat=chat, from_user=tg_user, text=text)
    m._unfreeze()
    return m


if __name__ == "__main__":
    asyncio.run(run_all())
