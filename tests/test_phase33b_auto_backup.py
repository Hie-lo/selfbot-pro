"""
Phase 33B Comprehensive Tests — VIP-Only Scheduled Auto-Backup (`core/auto_backup.py`,
`bot/auto_backup_panel.py`, `bot/chat_picker.py`, `bot/special.py`, `bot/handlers.py`):
  1. Strict VIP-only gate: non-VIP users (even paid pro/trial or expired VIP) cannot see
     `💾 بکاپ خودکار` in `⭐ قابلیت‌های ویژه`, and all `ab:*` callbacks reject non-VIP.
  2. Native picker flow: source picker has ONLY User (PV) + Channel + Cancel (ZERO Group
     button); validates FSM, request_id, ban_gate, ChatType.PRIVATE, VIP status,
     no-group enforcement, duplicate source, and source == dest loop protection; restores
     main_menu_kb on cancel & /start; never sends ReplyKeyboardMarkup to edit_message_text.
  3. Max 3 active schedules per VIP user, interval/filter persistence, and 2-step delete.
  4. Incremental export (`last_msg_id`): HTML-escaped standalone `.html` for text-only,
     `.zip` with `chat.html` + `media/` for media, 15MB single & 45MB total caps enforced
     BEFORE downloading, 0-new-messages silent advance, temp dir deleted in `finally`,
     manual 5-min cooldown, and concurrent `in_flight` lock.
  5. Auto-pause on VIP expiry (silent) and after 3 consecutive failures (including
     `ValueError` on `get_entity`, with single humanized PV notification).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import os
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import zipfile

import pytest
from telegram import (
    ChatShared,
    KeyboardButtonRequestChat,
    KeyboardButtonRequestUsers,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    SharedUser,
    UsersShared,
)
from telegram.ext import ApplicationHandlerStop
from telethon.tl import types as tl_types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

_TMP_DIR = tempfile.mkdtemp(prefix="selfbot_phase33b_")
_DB_FILE = os.path.join(_TMP_DIR, "test_phase33b.db")
os.environ.setdefault("DATABASE_URL", f"sqlite+aiosqlite:///{_DB_FILE}")
os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")

from bot import auto_backup_panel as ab_panel  # noqa: E402
from bot import chat_picker  # noqa: E402
from bot import handlers as handlers_mod  # noqa: E402
from bot import special as special_mod  # noqa: E402
from core import auto_backup, client_manager, entitlements  # noqa: E402
from database import db  # noqa: E402


async def _reset_db() -> None:
    await db.close_db()
    if os.path.exists(_DB_FILE):
        os.remove(_DB_FILE)
    db.DB_DSN = f"sqlite+aiosqlite:///{_DB_FILE.replace(os.sep, '/')}"
    await db.init_db()
    entitlements.invalidate_all()
    auto_backup.in_flight_schedule_ids.clear()
    auto_backup._MANUAL_RUN_MONO.clear()


def _mk_channel(cid: int, title: str, *, megagroup: bool = False):
    return tl_types.Channel(
        id=cid,
        title=title,
        photo=tl_types.ChatPhotoEmpty(),
        date=None,
        access_hash=111,
        megagroup=megagroup,
        left=False,
    )


def _mk_user_entity(uid: int, first_name: str, username: str | None = None):
    return tl_types.User(
        id=uid,
        first_name=first_name,
        username=username,
        access_hash=222,
        bot=False,
    )


class _FakeQuery:
    def __init__(self, data: str, tg_id: int, *, chat_type: str = "private"):
        self.data = data
        self.from_user = SimpleNamespace(id=tg_id, first_name=f"U{tg_id}", username=f"u{tg_id}")
        self.answers: list[tuple[str, bool]] = []
        self.edits: list[tuple[str, dict]] = []
        self.message = _FakeBotMsg("", tg_id, chat_type=chat_type)

    async def answer(self, text: str = "", show_alert: bool = False, **kwargs):
        self.answers.append((text, show_alert))

    async def edit_message_text(self, text: str, **kwargs):
        assert not isinstance(kwargs.get("reply_markup"), ReplyKeyboardMarkup)
        self.edits.append((text, kwargs))


class _FakeBotMsg:
    def __init__(
        self,
        text: str = "",
        tg_id: int = 9001,
        *,
        chat_type: str = "private",
        chat_shared=None,
        users_shared=None,
    ):
        self.text = text
        self.chat_id = tg_id
        self.message_id = 70
        self.chat = SimpleNamespace(id=tg_id, type=chat_type)
        self.from_user = SimpleNamespace(id=tg_id, first_name=f"U{tg_id}", username=f"u{tg_id}")
        self.chat_shared = chat_shared
        self.users_shared = users_shared
        self.replies: list[tuple[str, dict]] = []

    async def reply_text(self, text: str, **kwargs):
        self.replies.append((text, kwargs))
        return SimpleNamespace(message_id=200 + len(self.replies))


def _mk_bot():
    sent: list[dict] = []

    async def _send_message(chat_id, text="", **kwargs):
        sent.append({"chat_id": chat_id, "text": text, **kwargs})
        return SimpleNamespace(message_id=300 + len(sent))

    return SimpleNamespace(send_message=_send_message, sent=sent)


async def _make_vip_user(tg_id: int, *, tier: str = "vip", plan: str = "premium", days: int = 30) -> dict:
    u = await db.create_user(tg_id, f"User{tg_id}", f"u{tg_id}")
    exp = datetime.now(timezone.utc) + timedelta(days=days)
    await db.update_user(tg_id, tier_slug=tier, plan=plan, plan_expires_at=exp)
    fresh = await db.get_user(tg_id)
    assert fresh is not None
    return fresh


@pytest.mark.asyncio
async def test_vip_only_gate_visibility_and_callbacks():
    await _reset_db()
    try:
        u_pro = await _make_vip_user(9101, tier="pro", plan="premium", days=30)
        u_exp = await _make_vip_user(9102, tier="vip", plan="premium", days=-2)
        u_ban = await _make_vip_user(9103, tier="vip", plan="premium", days=30)
        await db.update_user(9103, is_banned=True)
        u_ban = await db.get_user(9103)
        u_vip = await _make_vip_user(9104, tier="vip", plan="premium", days=30)
        u_adm = await db.create_user(42, "Admin", "adm42")

        assert db.is_active_vip(u_pro) is False
        assert db.is_active_vip(u_exp) is False
        assert db.is_active_vip(u_ban) is False
        assert db.is_active_vip(u_vip) is True
        assert db.is_active_vip(u_adm) is True

        # Non-VIP (pro) does NOT see `💾 بکاپ خودکار` in `⭐ قابلیت‌های ویژه`
        q_pro = _FakeQuery("sp:menu", 9101)
        await special_mod.route_special_callbacks(
            SimpleNamespace(callback_query=q_pro, effective_user=q_pro.from_user),
            SimpleNamespace(user_data={}),
        )
        assert "ab:list" not in str(q_pro.edits[-1][1]["reply_markup"])

        # Expired VIP does NOT see `💾 بکاپ خودکار`
        q_exp = _FakeQuery("sp:menu", 9102)
        await special_mod.route_special_callbacks(
            SimpleNamespace(callback_query=q_exp, effective_user=q_exp.from_user),
            SimpleNamespace(user_data={}),
        )
        assert "ab:list" not in str(q_exp.edits[-1][1]["reply_markup"])

        # Active VIP & Admin DO see `💾 بکاپ خودکار` (`ab:list`)
        q_vip = _FakeQuery("sp:menu", 9104)
        await special_mod.route_special_callbacks(
            SimpleNamespace(callback_query=q_vip, effective_user=q_vip.from_user),
            SimpleNamespace(user_data={}),
        )
        assert "ab:list" in str(q_vip.edits[-1][1]["reply_markup"])

        q_adm = _FakeQuery("sp:menu", 42)
        await special_mod.route_special_callbacks(
            SimpleNamespace(callback_query=q_adm, effective_user=q_adm.from_user),
            SimpleNamespace(user_data={}),
        )
        assert "ab:list" in str(q_adm.edits[-1][1]["reply_markup"])

        # All ab:* callbacks strictly reject non-VIP & expired VIP with alert
        sched = await db.create_auto_backup_schedule(
            int(u_vip["id"]),
            source_chat_id=-100555,
            source_title="VipSource",
            dest_chat_id=None,
            dest_title="مسیر ذخیره پیش‌فرض",
        )
        for bad_tg in (9101, 9102):
            for cdata in ("ab:list", "ab:add", f"ab:det:{sched['id']}", f"ab:delc:{sched['id']}"):
                q_bad = _FakeQuery(cdata, bad_tg)
                await ab_panel.cb_auto_backup(
                    SimpleNamespace(
                        callback_query=q_bad,
                        effective_user=q_bad.from_user,
                        effective_chat=SimpleNamespace(id=bad_tg, type="private"),
                    ),
                    SimpleNamespace(user_data={}, bot=_mk_bot()),
                )
                assert q_bad.answers and q_bad.answers[-1][1] is True
                assert "VIP" in q_bad.answers[-1][0]
                assert not q_bad.edits

        # VIP still owns their schedule (pro/other cannot delete it)
        assert await db.get_auto_backup_schedule(int(sched["id"])) is not None
    finally:
        await db.close_db()


@pytest.mark.asyncio
async def test_native_picker_source_dest_guards_and_wizard():
    await _reset_db()
    try:
        kb_src = chat_picker.build_auto_backup_source_picker_keyboard()
        assert isinstance(kb_src, ReplyKeyboardMarkup)
        src_btns = [b for row in kb_src.keyboard for b in row]
        # Must have ONLY User (PV) + Channel + Cancel — STRICTLY NO GROUP button!
        assert any(
            b.text == "👤 انتخاب کاربر (پی‌وی)"
            and isinstance(b.request_users, KeyboardButtonRequestUsers)
            and b.request_users.max_quantity == 1
            and b.request_users.request_id == chat_picker.PICK_AUTO_BACKUP_SRC_USER
            for b in src_btns
        )
        assert any(
            b.text == "📢 انتخاب کانال"
            and isinstance(b.request_chat, KeyboardButtonRequestChat)
            and b.request_chat.chat_is_channel is True
            and b.request_chat.request_id == chat_picker.PICK_AUTO_BACKUP_SRC_CHANNEL
            for b in src_btns
        )
        assert not any(
            isinstance(getattr(b, "request_chat", None), KeyboardButtonRequestChat)
            and b.request_chat.chat_is_channel is False
            for b in src_btns
        )
        assert any(b.text == chat_picker.PICK_CANCEL_TEXT for b in src_btns)

        kb_dst = chat_picker.build_auto_backup_dest_picker_keyboard()
        dst_btns = [b for row in kb_dst.keyboard for b in row]
        assert any(getattr(b, "request_chat", None) and b.request_chat.chat_is_channel is True for b in dst_btns)
        assert any(getattr(b, "request_chat", None) and b.request_chat.chat_is_channel is False for b in dst_btns)
        assert any(b.text == chat_picker.AB_DEFAULT_DEST_TEXT for b in dst_btns)
        assert any(b.text == chat_picker.PICK_CANCEL_TEXT for b in dst_btns)

        u_vip = await _make_vip_user(9201, tier="vip", plan="premium", days=30)
        uid = int(u_vip["id"])
        u_non_vip = await _make_vip_user(9202, tier="starter", plan="premium", days=30)
        u_ban = await _make_vip_user(9203, tier="vip", plan="premium", days=30)
        await db.update_user(9203, is_banned=True)

        pv_target = _mk_user_entity(700111, "Sara", "sara_pv")
        ch_src = _mk_channel(800222, "News<VIP>", megagroup=False)
        gr_blocked = _mk_channel(800333, "SomeGroup", megagroup=True)
        ch_dst = _mk_channel(800444, "ArchiveChan", megagroup=False)

        class _Cli:
            async def get_entity(self, ref):
                if ref in (700111, "@sara_pv", "sara_pv"):
                    return pv_target
                if ref in (-100800222, -1000000800222):
                    return ch_src
                if ref in (-100800333, -1000000800333):
                    return gr_blocked
                if ref in (-100800444, -1000000800444):
                    return ch_dst
                raise ValueError(f"unknown {ref!r}")

        bot = _mk_bot()
        with patch.dict(
            client_manager.active_clients,
            {uid: _Cli(), int(u_non_vip["id"]): _Cli(), int(u_ban["id"]): _Cli()},
            clear=False,
        ):
            # 1) Start wizard via ab:add -> sends NEW ReplyKeyboardMarkup message
            ctx = SimpleNamespace(user_data={}, bot=bot)
            q_add = _FakeQuery("ab:add", 9201)
            await ab_panel.cb_auto_backup(
                SimpleNamespace(
                    callback_query=q_add,
                    effective_user=q_add.from_user,
                    effective_chat=SimpleNamespace(id=9201, type="private"),
                ),
                ctx,
            )
            assert ctx.user_data.get("awaiting_ab_src") is True
            assert ctx.user_data.get("ab_picker_open") is True
            assert isinstance(bot.sent[-1]["reply_markup"], ReplyKeyboardMarkup)

            # 2) Security checks: group chat rejected, missing FSM rejected, bad request_id ignored, non-VIP rejected, banned stopped
            m_grp_chat = _FakeBotMsg(
                "",
                9201,
                chat_type="group",
                chat_shared=ChatShared(
                    request_id=chat_picker.PICK_AUTO_BACKUP_SRC_CHANNEL,
                    chat_id=-100800222,
                    title="Ch",
                ),
            )
            await handlers_mod.handle_shared_chat_picker(
                SimpleNamespace(
                    message=m_grp_chat,
                    effective_message=m_grp_chat,
                    effective_user=m_grp_chat.from_user,
                    effective_chat=m_grp_chat.chat,
                ),
                ctx,
            )
            assert await db.list_auto_backup_schedules(uid) == []

            m_nofsm = _FakeBotMsg(
                "",
                9201,
                chat_shared=ChatShared(
                    request_id=chat_picker.PICK_AUTO_BACKUP_SRC_CHANNEL,
                    chat_id=-100800222,
                    title="Ch",
                ),
            )
            await handlers_mod.handle_shared_chat_picker(
                SimpleNamespace(
                    message=m_nofsm,
                    effective_message=m_nofsm,
                    effective_user=m_nofsm.from_user,
                    effective_chat=m_nofsm.chat,
                ),
                SimpleNamespace(user_data={}, bot=bot),
            )
            assert "منقضی" in m_nofsm.replies[-1][0]
            assert isinstance(m_nofsm.replies[-1][1]["reply_markup"], ReplyKeyboardRemove)

            ctx_nv = SimpleNamespace(user_data={"awaiting_ab_src": True, "ab_picker_open": True}, bot=bot)
            m_nv = _FakeBotMsg(
                "",
                9202,
                chat_shared=ChatShared(
                    request_id=chat_picker.PICK_AUTO_BACKUP_SRC_CHANNEL,
                    chat_id=-100800222,
                    title="Ch",
                ),
            )
            await handlers_mod.handle_shared_chat_picker(
                SimpleNamespace(
                    message=m_nv,
                    effective_message=m_nv,
                    effective_user=m_nv.from_user,
                    effective_chat=m_nv.chat,
                ),
                ctx_nv,
            )
            assert "VIP" in m_nv.replies[0][0]
            assert "awaiting_ab_src" not in ctx_nv.user_data

            m_ban = _FakeBotMsg(
                "",
                9203,
                chat_shared=ChatShared(
                    request_id=chat_picker.PICK_AUTO_BACKUP_SRC_CHANNEL,
                    chat_id=-100800222,
                    title="Ch",
                ),
            )
            upd_ban = SimpleNamespace(
                callback_query=None,
                inline_query=None,
                message=m_ban,
                effective_message=m_ban,
                effective_user=m_ban.from_user,
                effective_chat=m_ban.chat,
            )
            with pytest.raises(ApplicationHandlerStop):
                await handlers_mod.ban_gate(upd_ban, SimpleNamespace(user_data={"awaiting_ab_src": True}))

            # 3) If a group entity is somehow returned for ab_src, reject cleanly
            m_megagrp = _FakeBotMsg(
                "",
                9201,
                chat_shared=ChatShared(
                    request_id=chat_picker.PICK_AUTO_BACKUP_SRC_CHANNEL,
                    chat_id=-100800333,
                    title="Grp",
                ),
            )
            await handlers_mod.handle_shared_chat_picker(
                SimpleNamespace(
                    message=m_megagrp,
                    effective_message=m_megagrp,
                    effective_user=m_megagrp.from_user,
                    effective_chat=m_megagrp.chat,
                ),
                ctx,
            )
            assert "گروه‌ها پشتیبانی نمی‌شوند" in m_megagrp.replies[-1][0]
            assert ctx.user_data.get("awaiting_ab_src") is True

            # 4) Pick PV source via USERS_SHARED -> dismisses ReplyKeyboard, opens Interval Picker
            m_pv = _FakeBotMsg(
                "",
                9201,
                users_shared=UsersShared(
                    request_id=chat_picker.PICK_AUTO_BACKUP_SRC_USER,
                    users=[SharedUser(user_id=700111, first_name="Sara", username="sara_pv")],
                ),
            )
            await handlers_mod.handle_shared_chat_picker(
                SimpleNamespace(
                    message=m_pv,
                    effective_message=m_pv,
                    effective_user=m_pv.from_user,
                    effective_chat=m_pv.chat,
                ),
                ctx,
            )
            assert isinstance(m_pv.replies[0][1]["reply_markup"], ReplyKeyboardRemove)
            assert "ab:int:24" in str(m_pv.replies[1][1]["reply_markup"])

            # 5) Pick 72h interval -> toggles photos filter -> confirm -> opens Dest Picker
            q_int = _FakeQuery("ab:int:72", 9201)
            await ab_panel.cb_auto_backup(
                SimpleNamespace(callback_query=q_int, effective_user=q_int.from_user, effective_chat=q_int.message.chat),
                ctx,
            )
            assert ctx.user_data["ab_wizard"]["interval_hours"] == 72

            q_flt = _FakeQuery("ab:flt:photos", 9201)
            await ab_panel.cb_auto_backup(
                SimpleNamespace(callback_query=q_flt, effective_user=q_flt.from_user, effective_chat=q_flt.message.chat),
                ctx,
            )
            assert ctx.user_data["ab_wizard"]["filters"]["photos"] is True

            q_ok = _FakeQuery("ab:flt_ok", 9201)
            await ab_panel.cb_auto_backup(
                SimpleNamespace(callback_query=q_ok, effective_user=q_ok.from_user, effective_chat=q_ok.message.chat),
                ctx,
            )
            assert ctx.user_data.get("awaiting_ab_dest") is True
            assert isinstance(bot.sent[-1]["reply_markup"], ReplyKeyboardMarkup)

            # 6) Tap `💾 مسیر ذخیره پیش‌فرض` -> creates schedule cleanly with dest_chat_id=None
            m_def = _FakeBotMsg(chat_picker.AB_DEFAULT_DEST_TEXT, 9201)
            await handlers_mod.handle_text_router(
                SimpleNamespace(message=m_def, effective_message=m_def, effective_user=m_def.from_user, effective_chat=m_def.chat),
                ctx,
            )
            assert "awaiting_ab_dest" not in ctx.user_data
            assert isinstance(m_def.replies[0][1]["reply_markup"], ReplyKeyboardRemove)
            scheds = await db.list_auto_backup_schedules(uid)
            assert len(scheds) == 1
            assert scheds[0]["source_chat_id"] == 700111
            assert scheds[0]["dest_chat_id"] is None
            assert scheds[0]["interval_hours"] == 72
            assert scheds[0]["filters_json"]["photos"] is True

            # 7) Second schedule: Channel source + custom Channel dest, plus source == dest & duplicate checks
            q_add2 = _FakeQuery("ab:add", 9201)
            await ab_panel.cb_auto_backup(
                SimpleNamespace(callback_query=q_add2, effective_user=q_add2.from_user, effective_chat=q_add2.message.chat),
                ctx,
            )
            # Duplicate PV source rejected cleanly
            m_dup = _FakeBotMsg(
                "",
                9201,
                users_shared=UsersShared(
                    request_id=chat_picker.PICK_AUTO_BACKUP_SRC_USER,
                    users=[SharedUser(user_id=700111, first_name="Sara", username="sara_pv")],
                ),
            )
            await handlers_mod.handle_shared_chat_picker(
                SimpleNamespace(message=m_dup, effective_message=m_dup, effective_user=m_dup.from_user, effective_chat=m_dup.chat),
                ctx,
            )
            assert "قبلاً بکاپ خودکار ثبت شده" in m_dup.replies[-1][0]

            # Valid Channel source
            m_ch_src = _FakeBotMsg(
                "",
                9201,
                chat_shared=ChatShared(
                    request_id=chat_picker.PICK_AUTO_BACKUP_SRC_CHANNEL,
                    chat_id=-100800222,
                    title="News",
                ),
            )
            await handlers_mod.handle_shared_chat_picker(
                SimpleNamespace(message=m_ch_src, effective_message=m_ch_src, effective_user=m_ch_src.from_user, effective_chat=m_ch_src.chat),
                ctx,
            )
            await ab_panel.cb_auto_backup(
                SimpleNamespace(callback_query=_FakeQuery("ab:int:24", 9201), effective_user=q_add2.from_user, effective_chat=q_add2.message.chat),
                ctx,
            )
            await ab_panel.cb_auto_backup(
                SimpleNamespace(callback_query=_FakeQuery("ab:flt_ok", 9201), effective_user=q_add2.from_user, effective_chat=q_add2.message.chat),
                ctx,
            )
            # Same source == dest rejected without saving
            m_same = _FakeBotMsg(
                "",
                9201,
                chat_shared=ChatShared(
                    request_id=chat_picker.PICK_AUTO_BACKUP_DST_CHANNEL,
                    chat_id=-100800222,
                    title="News",
                ),
            )
            await handlers_mod.handle_shared_chat_picker(
                SimpleNamespace(message=m_same, effective_message=m_same, effective_user=m_same.from_user, effective_chat=m_same.chat),
                ctx,
            )
            assert "یکسان" in m_same.replies[-1][0]
            assert len(await db.list_auto_backup_schedules(uid)) == 1

            # Different channel dest saves schedule #2
            m_ch_dst = _FakeBotMsg(
                "",
                9201,
                chat_shared=ChatShared(
                    request_id=chat_picker.PICK_AUTO_BACKUP_DST_CHANNEL,
                    chat_id=-100800444,
                    title="ArchiveChan",
                ),
            )
            await handlers_mod.handle_shared_chat_picker(
                SimpleNamespace(message=m_ch_dst, effective_message=m_ch_dst, effective_user=m_ch_dst.from_user, effective_chat=m_ch_dst.chat),
                ctx,
            )
            assert len(await db.list_auto_backup_schedules(uid)) == 2

            # 8) Cancel (`❌ انصراف`) and `/start` clear FSM and restore main_menu_kb
            ctx_can = SimpleNamespace(
                user_data={"awaiting_ab_src": True, "ab_picker_open": True, "ab_wizard": {"mode": "create"}},
                bot=bot,
            )
            m_can = _FakeBotMsg(chat_picker.PICK_CANCEL_TEXT, 9201)
            await handlers_mod.handle_text_router(
                SimpleNamespace(message=m_can, effective_message=m_can, effective_user=m_can.from_user, effective_chat=m_can.chat),
                ctx_can,
            )
            assert "awaiting_ab_src" not in ctx_can.user_data
            assert "ab_wizard" not in ctx_can.user_data
            assert isinstance(m_can.replies[0][1]["reply_markup"], ReplyKeyboardRemove)
            assert "user_profile" in str(m_can.replies[1][1]["reply_markup"])

            ctx_st = SimpleNamespace(
                user_data={"awaiting_ab_dest": True, "ab_picker_open": True, "ab_wizard": {"mode": "create"}},
                bot=bot,
                args=[],
            )
            m_st = _FakeBotMsg("/start", 9201)
            upd_st = SimpleNamespace(
                callback_query=None,
                inline_query=None,
                message=m_st,
                effective_message=m_st,
                effective_user=m_st.from_user,
                effective_chat=m_st.chat,
            )
            await handlers_mod.ban_gate(upd_st, ctx_st)
            await handlers_mod.cmd_start(upd_st, ctx_st)
            assert "awaiting_ab_dest" not in ctx_st.user_data
            assert "ab_picker_open" not in ctx_st.user_data
    finally:
        await db.close_db()


@pytest.mark.asyncio
async def test_max_3_schedules_edit_toggle_and_2step_delete():
    await _reset_db()
    try:
        u_vip = await _make_vip_user(9301, tier="vip", plan="premium", days=30)
        uid = int(u_vip["id"])

        for cid in (-1001, -1002, -1003):
            await db.create_auto_backup_schedule(
                uid, source_chat_id=cid, source_title=f"Ch{cid}", interval_hours=24
            )

        with pytest.raises(ValueError, match="max_active_schedules"):
            await db.create_auto_backup_schedule(
                uid, source_chat_id=-1004, source_title="Ch4", interval_hours=24
            )

        ctx = SimpleNamespace(user_data={}, bot=_mk_bot())
        q_add = _FakeQuery("ab:add", 9301)
        await ab_panel.cb_auto_backup(
            SimpleNamespace(callback_query=q_add, effective_user=q_add.from_user, effective_chat=q_add.message.chat),
            ctx,
        )
        assert q_add.answers[-1][1] is True
        assert "حداکثر 3" in q_add.answers[-1][0]

        scheds = await db.list_auto_backup_schedules(uid)
        s1_id = int(scheds[0]["id"])

        # Pause schedule 1 -> allows creating a 4th active schedule
        q_tog = _FakeQuery(f"ab:tog:{s1_id}", 9301)
        await ab_panel.cb_auto_backup(
            SimpleNamespace(callback_query=q_tog, effective_user=q_tog.from_user, effective_chat=q_tog.message.chat),
            ctx,
        )
        assert (await db.get_auto_backup_schedule(s1_id))["is_active"] is False

        s4 = await db.create_auto_backup_schedule(
            uid, source_chat_id=-1004, source_title="Ch4", interval_hours=168
        )
        assert s4["interval_hours"] == 168

        # Cannot re-activate s1 while 3 others are active
        q_tog2 = _FakeQuery(f"ab:tog:{s1_id}", 9301)
        await ab_panel.cb_auto_backup(
            SimpleNamespace(callback_query=q_tog2, effective_user=q_tog2.from_user, effective_chat=q_tog2.message.chat),
            ctx,
        )
        assert q_tog2.answers[-1][1] is True
        assert (await db.get_auto_backup_schedule(s1_id))["is_active"] is False

        # Edit interval & filters on s4
        s4_id = int(s4["id"])
        await ab_panel.cb_auto_backup(
            SimpleNamespace(callback_query=_FakeQuery(f"ab:eint:{s4_id}:72", 9301), effective_user=q_tog.from_user, effective_chat=q_tog.message.chat),
            ctx,
        )
        await ab_panel.cb_auto_backup(
            SimpleNamespace(callback_query=_FakeQuery(f"ab:eft:{s4_id}:videos", 9301), effective_user=q_tog.from_user, effective_chat=q_tog.message.chat),
            ctx,
        )
        s4_fresh = await db.get_auto_backup_schedule(s4_id)
        assert s4_fresh["interval_hours"] == 72
        assert s4_fresh["filters_json"]["videos"] is True

        # 2-step delete: ab:del shows confirm, does NOT delete; ab:delc deletes
        q_del = _FakeQuery(f"ab:del:{s1_id}", 9301)
        await ab_panel.cb_auto_backup(
            SimpleNamespace(callback_query=q_del, effective_user=q_del.from_user, effective_chat=q_del.message.chat),
            ctx,
        )
        assert f"ab:delc:{s1_id}" in str(q_del.edits[-1][1]["reply_markup"])
        assert await db.get_auto_backup_schedule(s1_id) is not None

        q_delc = _FakeQuery(f"ab:delc:{s1_id}", 9301)
        await ab_panel.cb_auto_backup(
            SimpleNamespace(callback_query=q_delc, effective_user=q_delc.from_user, effective_chat=q_delc.message.chat),
            ctx,
        )
        assert await db.get_auto_backup_schedule(s1_id) is None
    finally:
        await db.close_db()


@pytest.mark.asyncio
async def test_incremental_export_html_zip_size_caps_cleanup_and_concurrency():
    await _reset_db()
    try:
        u_vip = await _make_vip_user(9401, tier="vip", plan="premium", days=30)
        uid = int(u_vip["id"])
        src_ch = _mk_channel(77001, "VIP<Chan> & Backup", megagroup=False)
        dst_ch = _mk_channel(77002, "ArchiveTarget", megagroup=False)

        now = datetime.now(timezone.utc)
        sched = await db.create_auto_backup_schedule(
            uid,
            source_chat_id=-10077001,
            source_title="VIP<Chan> & Backup",
            dest_chat_id=None,
            dest_title="مسیر ذخیره پیش‌فرض",
            interval_hours=24,
            filters={"text": True, "photos": False, "videos": False, "gifs": False, "stickers": False},
            now_utc=now - timedelta(hours=72),
        )
        sid = int(sched["id"])

        def _mk_msg(mid: int, text: str = "", *, sender_name: str = "Ali", photo: bool = False, video: bool = False, size: int | None = None):
            fobj = SimpleNamespace(size=size, ext=".jpg" if photo else (".mp4" if video else ".bin"), mime_type="") if size is not None else None
            return SimpleNamespace(
                id=mid,
                date=now - timedelta(minutes=10 - mid % 5),
                raw_text=text,
                message=text,
                sender=SimpleNamespace(first_name=sender_name, last_name=""),
                sender_id=501,
                photo=SimpleNamespace(id=mid) if photo else None,
                video=SimpleNamespace(id=mid) if video else None,
                video_note=None,
                gif=None,
                sticker=None,
                document=None,
                file=fobj,
            )

        class _FakeClient:
            def __init__(self):
                self.batches: list[list] = []
                self.sent_payloads: list[dict] = []
                self.downloads: list[int] = []

            def is_connected(self):
                return True

            async def get_entity(self, ref):
                if ref in (-10077001, -1000000077001):
                    return src_ch
                if ref in (-10077002, -1000000077002):
                    return dst_ch
                raise ValueError(f"unknown {ref!r}")

            async def iter_messages(self, entity, **kwargs):
                min_id = int(kwargs.get("min_id") or 0)
                for m in (self.batches[-1] if self.batches else []):
                    if min_id <= 0 or m.id > min_id:
                        yield m

            async def download_media(self, msg, file=None):
                self.downloads.append(int(msg.id))
                size = int(getattr(getattr(msg, "file", None), "size", 64) or 64)
                if isinstance(file, str):
                    with open(file, "wb") as fh:
                        if size > 0:
                            fh.seek(size - 1)
                            fh.write(b"\0")
                    return file
                return None

            async def send_file(self, dest, file_path, caption="", **kwargs):
                assert os.path.isfile(file_path)
                with open(file_path, "rb") as fh:
                    blob = fh.read()
                self.sent_payloads.append({
                    "dest": dest,
                    "filename": os.path.basename(file_path),
                    "caption": caption,
                    "blob": blob,
                    "temp_dir": os.path.dirname(file_path),
                })

        cli = _FakeClient()
        # Run 1 (text-only with XSS attempt -> descending batch reversed cleanly into chronological HTML)
        cli.batches.append([
            _mk_msg(102, "<script>alert(1)</script> سلام", sender_name="Bob<X>"),
            _mk_msg(101, "پیام اول", sender_name="Ali"),
        ])

        res1 = await auto_backup.run_schedule(
            sid, manual=False, active_clients={uid: cli}, now_utc=now - timedelta(hours=25)
        )
        assert res1["status"] == "exported"
        assert res1["format"] == "html"
        assert res1["last_msg_id"] == 102
        assert len(cli.sent_payloads) == 1
        sent1 = cli.sent_payloads[-1]
        assert sent1["dest"] == "me"
        assert sent1["filename"].endswith(".html")
        assert not os.path.exists(sent1["temp_dir"])  # Guaranteed temp cleanup!
        html_str = sent1["blob"].decode("utf-8")
        assert "<script>alert(1)</script>" not in html_str
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_str
        assert html_str.index("#101") < html_str.index("#102")

        # Run 2: 0 matching new messages -> advances next_run_at silently without sending a file
        cli.batches.append([])
        res2 = await auto_backup.run_schedule(
            sid, manual=False, active_clients={uid: cli}, now_utc=now
        )
        assert res2["status"] == "no_new_messages"
        assert len(cli.sent_payloads) == 1

        # Verify 5-min manual cooldown blocks immediate `ab:run`
        q_cd = _FakeQuery(f"ab:run:{sid}", 9401)
        await ab_panel.cb_auto_backup(
            SimpleNamespace(callback_query=q_cd, effective_user=q_cd.from_user, effective_chat=q_cd.message.chat),
            SimpleNamespace(user_data={}, bot=_mk_bot()),
        )
        assert q_cd.answers and q_cd.answers[-1][1] is True
        assert "۵ دقیقه" in q_cd.answers[-1][0]

        # Run 3: media enabled + custom StorageTarget + 15MB single limit + 45MB ZIP limit
        await db.set_storage_target(uid, "auto_backup", "custom", -10077002, "ArchiveTarget")
        await db.update_auto_backup_schedule(
            sid,
            uid,
            filters={"text": True, "photos": True, "videos": True, "gifs": False, "stickers": False},
        )
        cli.batches.append([
            _mk_msg(103, "عکس ۱", photo=True, size=20 * 1024 * 1024),   # > 15MB -> SKIPPED before download!
            _mk_msg(104, "ویدیو ۱", video=True, size=14 * 1024 * 1024),  # <= 15MB -> OK (total 14MB)
            _mk_msg(105, "ویدیو ۲", video=True, size=14 * 1024 * 1024),  # total 28MB -> OK
            _mk_msg(106, "ویدیو ۳", video=True, size=14 * 1024 * 1024),  # total 42MB -> OK
            _mk_msg(107, "ویدیو ۴", video=True, size=5 * 1024 * 1024),   # 42+5=47MB > 45MB -> SKIPPED before download!
        ])
        cli.downloads.clear()
        res3 = await auto_backup.run_schedule(
            sid, manual=False, active_clients={uid: cli}, now_utc=now + timedelta(hours=50)
        )
        assert res3["status"] == "exported"
        assert res3["format"] == "zip"
        assert cli.downloads == [104, 105, 106]  # 103 (>15MB) and 107 (>45MB total) were NEVER downloaded!
        sent3 = cli.sent_payloads[-1]
        assert sent3["dest"] == dst_ch
        assert sent3["filename"].endswith(".zip")
        assert not os.path.exists(sent3["temp_dir"])

        zip_tmp = os.path.join(_TMP_DIR, "check_out.zip")
        with open(zip_tmp, "wb") as fh:
            fh.write(sent3["blob"])
        with zipfile.ZipFile(zip_tmp, "r") as zf:
            names = zf.namelist()
            assert "chat.html" in names
            assert any(n.startswith("media/msg_104") for n in names)
            assert any(n.startswith("media/msg_106") for n in names)
            assert not any("msg_103" in n or "msg_107" in n for n in names)
            z_html = zf.read("chat.html").decode("utf-8")
            assert "۱۵ مگابایت" in z_html
            assert "۴۵ مگابایت" in z_html

        # Concurrent execution guard via in_flight_schedule_ids
        auto_backup.in_flight_schedule_ids.add(sid)
        try:
            res_inf = await auto_backup.run_schedule(sid, manual=True, active_clients={uid: cli}, now_utc=now)
            assert res_inf["status"] == "in_flight"
        finally:
            auto_backup.in_flight_schedule_ids.discard(sid)
    finally:
        await db.close_db()


@pytest.mark.asyncio
async def test_auto_pause_on_vip_expiry_and_three_failures():
    await _reset_db()
    try:
        from tests.test_ui_hygiene_phase17 import _assert_rtl_safe, _assert_valid_telegram_html

        now = datetime(2027, 1, 1, 10, 0, tzinfo=timezone.utc)
        u_exp = await _make_vip_user(9501, tier="vip", plan="premium", days=5)
        s_exp = await db.create_auto_backup_schedule(
            int(u_exp["id"]),
            source_chat_id=-100111,
            source_title="ExpiredVIP",
            next_run_at=now - timedelta(minutes=5),
            now_utc=now - timedelta(hours=25),
        )
        # Expire VIP
        await db.update_user(9501, plan_expires_at=now - timedelta(minutes=1))
        bot = _mk_bot()
        processed = await auto_backup.tick_once(now_utc=now, active_clients={}, bot=bot)
        assert processed == 1
        fresh_exp = await db.get_auto_backup_schedule(int(s_exp["id"]))
        assert fresh_exp["is_active"] is False
        assert bot.sent == []  # Silently paused

        # 3 consecutive failures (ValueError on get_entity) -> pauses & notifies once cleanly
        u_fail = await _make_vip_user(9502, tier="vip", plan="premium", days=30)
        uid_f = int(u_fail["id"])
        s_fail = await db.create_auto_backup_schedule(
            uid_f,
            source_chat_id=-100222,
            source_title="MissingChan<1>",
            next_run_at=now - timedelta(minutes=5),
            now_utc=now - timedelta(hours=25),
        )
        fid = int(s_fail["id"])

        class _BadCli:
            def is_connected(self):
                return True

            async def get_entity(self, ref):
                raise ValueError("Cannot find any entity corresponding to -100222")

        for attempt in range(1, 4):
            res = await auto_backup.run_schedule(
                fid,
                manual=False,
                active_clients={uid_f: _BadCli()},
                bot=bot,
                now_utc=now + timedelta(minutes=attempt * 20),
            )
            assert res["status"] == "failed"
            assert res["fail_count"] == attempt
            assert res["paused"] is (attempt == 3)

        fresh_fail = await db.get_auto_backup_schedule(fid)
        assert fresh_fail["is_active"] is False
        assert fresh_fail["fail_count"] == 3
        assert len(bot.sent) == 1
        pv_notice = bot.sent[0]["text"]
        assert "ValueError" not in pv_notice
        assert "Cannot find any entity" not in pv_notice
        _assert_valid_telegram_html(pv_notice, "auto_backup_fail_pv")
        _assert_rtl_safe(pv_notice, "auto_backup_fail_pv")

        # Validate panel HTML & RTL hygiene
        sample_detail, _ = ab_panel.render_schedule_detail(fresh_fail, banner="✅ <b>آماده</b>")
        _assert_valid_telegram_html(sample_detail, "ab_detail")
        _assert_rtl_safe(sample_detail, "ab_detail")
        for bad_emo in ("ℹ️", "🆔", "🆘", "🆓", "🅰️"):
            assert bad_emo not in sample_detail
            assert bad_emo not in pv_notice
    finally:
        await db.close_db()
