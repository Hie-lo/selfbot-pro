"""
Phase 32 Comprehensive Tests — Native Telegram Chat & User Picker:
  1. `native_picker_kb` builds `KeyboardButtonRequestChat` / `KeyboardButtonRequestUsers`
     (`resize_keyboard=True`, `one_time_keyboard=True`) with `❌ انصراف`; all flow
     `request_id`s are distinct; inline callbacks never pass `ReplyKeyboardMarkup` to
     `edit_message_text` and send a new message with `ReplyKeyboardMarkup`.
  2. `chat_shared` saves exact peer IDs & escaped titles without `bot.get_chat` for:
     Joiner destination, Save path (`📂 مسیر ذخیره`), Forward source/target, and Monitor.
  3. `users_shared` (`PICK_MON_SRC_USER`) saves regular user source for Monitor, transitions
     to destination picker keyboard, and completes the route cleanly.
  4. Mismatched `request_id`, missing FSM state, or banned users fail safely without DB writes.
  5. `❌ انصراف` and `/start` clear picker FSM & restore `main_menu_kb` (with admin button
     preserved); manual ID/username text input continues working alongside native picker.
"""

from __future__ import annotations

import os
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from telegram import (
    ChatShared,
    KeyboardButtonRequestChat,
    KeyboardButtonRequestUsers,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    SharedUser,
    Update,
    UsersShared,
)
from telegram.ext import ApplicationHandlerStop
from telethon.tl import types as tl_types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

_TMP_DIR = tempfile.mkdtemp(prefix="selfbot_phase32_")
_DB_FILE = os.path.join(_TMP_DIR, "test_phase32.db")
os.environ.setdefault("DATABASE_URL", f"sqlite+aiosqlite:///{_DB_FILE}")
os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")

from bot import chat_picker  # noqa: E402
from bot import forward as fwd_mod  # noqa: E402
from bot import handlers as handlers_mod  # noqa: E402
from bot import keyboards as kb_mod  # noqa: E402
from bot import special as special_mod  # noqa: E402
from core import client_manager, entitlements, forwarder  # noqa: E402
from database import db  # noqa: E402


def _mk_channel(cid: int, title: str):
    return tl_types.Channel(
        id=cid,
        title=title,
        photo=tl_types.ChatPhotoEmpty(),
        date=None,
        access_hash=111,
        left=False,
    )


def _mk_user(uid: int, first_name: str, username: str | None = None, *, bot: bool = False):
    return tl_types.User(
        id=uid,
        first_name=first_name,
        username=username,
        access_hash=222,
        bot=bot,
    )


class _FakeQuery:
    def __init__(self, data: str, tg_id: int, first_name: str = "User"):
        self.data = data
        self.from_user = SimpleNamespace(id=tg_id, first_name=first_name, username=f"u{tg_id}")
        self.answers: list[tuple[str, bool]] = []
        self.edits: list[tuple[str, dict]] = []
        self.message = SimpleNamespace(
            chat_id=tg_id,
            message_id=50,
            chat=SimpleNamespace(id=tg_id, type="private"),
        )

    async def answer(self, text: str = "", show_alert: bool = False, **kwargs):
        self.answers.append((text, show_alert))

    async def edit_message_text(self, text: str, **kwargs):
        # Telegram strictly forbids ReplyKeyboardMarkup inside edit_message_text
        assert not isinstance(kwargs.get("reply_markup"), ReplyKeyboardMarkup)
        self.edits.append((text, kwargs))


class _FakeMessage:
    def __init__(
        self,
        text: str = "",
        tg_id: int = 8001,
        *,
        chat_shared=None,
        users_shared=None,
    ):
        self.text = text
        self.chat_id = tg_id
        self.chat = SimpleNamespace(id=tg_id, type="private")
        self.from_user = SimpleNamespace(id=tg_id, first_name="کاربر", username=f"u{tg_id}")
        self.chat_shared = chat_shared
        self.users_shared = users_shared
        self.replies: list[tuple[str, dict]] = []

    async def reply_text(self, text: str, **kwargs):
        self.replies.append((text, kwargs))
        return SimpleNamespace(message_id=300 + len(self.replies))

    async def delete(self):
        return None


def _mk_bot():
    sent: list[dict] = []

    async def _send_message(chat_id, text="", **kwargs):
        sent.append({"chat_id": chat_id, "text": text, **kwargs})
        return SimpleNamespace(message_id=400 + len(sent))

    async def _get_chat(*args, **kwargs):
        raise AssertionError("bot.get_chat MUST NOT be called for native picker results")

    return SimpleNamespace(
        send_message=_send_message,
        edit_message_text=AsyncMock(),
        get_chat=_get_chat,
        sent=sent,
    )


async def _reset_db():
    await db.close_db()
    if os.path.exists(_DB_FILE):
        os.remove(_DB_FILE)
    db.DB_DSN = f"sqlite+aiosqlite:///{_DB_FILE.replace(os.sep, '/')}"
    await db.init_db()
    entitlements.invalidate_all()


def test_native_picker_kb_structure_and_unique_request_ids():
    kb = kb_mod.native_picker_kb(channel_req_id=3201, group_req_id=3202, user_req_id=3211)
    assert isinstance(kb, ReplyKeyboardMarkup)
    assert kb.resize_keyboard is True
    assert kb.one_time_keyboard is True

    btns = [b for row in kb.keyboard for b in row]
    assert any(
        b.text == "📢 انتخاب کانال"
        and isinstance(b.request_chat, KeyboardButtonRequestChat)
        and b.request_chat.request_id == 3201
        and b.request_chat.chat_is_channel is True
        and b.request_chat.request_title is True
        and b.request_chat.request_username is True
        for b in btns
    )
    assert any(
        b.text == "👥 انتخاب گروه"
        and isinstance(b.request_chat, KeyboardButtonRequestChat)
        and b.request_chat.request_id == 3202
        and b.request_chat.chat_is_channel is False
        for b in btns
    )
    assert any(
        b.text == "👤 انتخاب کاربر"
        and isinstance(b.request_users, KeyboardButtonRequestUsers)
        and b.request_users.request_id == 3211
        and b.request_users.max_quantity == 1
        for b in btns
    )
    assert any(b.text == "❌ انصراف" for b in btns)

    # Storage keyboard has only channel + group + cancel (no user button)
    kb_st = chat_picker.build_storage_dest_picker_keyboard()
    st_btns = [b for row in kb_st.keyboard for b in row]
    assert any(getattr(b, "request_chat", None) and b.request_chat.request_id == chat_picker.PICK_STORAGE_CHANNEL_REQ_ID for b in st_btns)
    assert any(getattr(b, "request_chat", None) and b.request_chat.request_id == chat_picker.PICK_STORAGE_GROUP_REQ_ID for b in st_btns)
    assert not any(getattr(b, "request_users", None) for b in st_btns)

    # Distinct request_ids across all flows
    all_groups = (
        chat_picker.JOINER_PICKER_REQUEST_IDS,
        chat_picker.STORAGE_PICKER_REQUEST_IDS,
        chat_picker.MON_SRC_PICKER_REQUEST_IDS,
        chat_picker.MON_DST_PICKER_REQUEST_IDS,
        chat_picker.FWD_SRC_PICKER_REQUEST_IDS,
        chat_picker.FWD_DST_PICKER_REQUEST_IDS,
        chat_picker.AB_SRC_PICKER_REQUEST_IDS,
        chat_picker.AB_DST_PICKER_REQUEST_IDS,
    )
    flat = [rid for grp in all_groups for rid in grp]
    assert len(flat) == len(set(flat))
    assert set(flat) == chat_picker.ALL_PICKER_REQUEST_IDS


@pytest.mark.asyncio
async def test_storage_joiner_forward_and_monitor_native_picker_flows():
    await _reset_db()
    try:
        u = await db.create_user(8001, "PickerUser", "u8001")
        uid = int(u["id"])
        for feat in ("anti_delete", "joiner", "forward_channel", "channel_monitor"):
            await db.set_user_feature_override(uid, feat, "allow")

        ch_store = _mk_channel(900111, "Store<Dest>")
        ch_join = _mk_channel(900222, "JoinDest")
        ch_fwd_dst = _mk_channel(900333, "FwdDest")
        usr_mon_src = _mk_user(777888, "MonUser", "mon_u")

        class _Cli:
            async def get_entity(self, ref):
                if ref in (-100900111, -1000000900111):
                    return ch_store
                if ref in (-100900222, -1000000900222):
                    return ch_join
                if ref in (-100900333, -1000000900333):
                    return ch_fwd_dst
                if ref in (777888, "@mon_u", "mon_u"):
                    return usr_mon_src
                raise ValueError(f"unknown {ref!r}")

        bot = _mk_bot()
        with patch.object(handlers_mod, "check_subscription", new=AsyncMock(return_value=True)), \
             patch.object(fwd_mod, "check_subscription", new=AsyncMock(return_value=True)), \
             patch.dict(client_manager.active_clients, {uid: _Cli()}, clear=False):

            # 1) Save Path (📂 مسیر ذخیره -> starget_anti_delete_custom -> chat_shared)
            ctx_st = SimpleNamespace(user_data={}, bot=bot)
            q_st = _FakeQuery("starget_anti_delete_custom", 8001)
            await handlers_mod.cb_storage_target_custom(
                SimpleNamespace(callback_query=q_st, effective_user=q_st.from_user), ctx_st
            )
            assert ctx_st.user_data.get("awaiting_storage_target") == "anti_delete"
            assert ctx_st.user_data.get("storage_picker_open") is True
            assert isinstance(bot.sent[-1]["reply_markup"], ReplyKeyboardMarkup)

            m_st = _FakeMessage(
                "",
                8001,
                chat_shared=ChatShared(
                    request_id=chat_picker.PICK_STORAGE_CHANNEL_REQ_ID,
                    chat_id=-100900111,
                    title="Store<Dest>",
                ),
            )
            await handlers_mod.handle_shared_chat_picker(
                SimpleNamespace(message=m_st, effective_message=m_st, effective_user=m_st.from_user, effective_chat=m_st.chat),
                ctx_st,
            )
            assert "awaiting_storage_target" not in ctx_st.user_data
            assert "storage_picker_open" not in ctx_st.user_data
            assert "Store&lt;Dest&gt;" in m_st.replies[0][0]
            assert isinstance(m_st.replies[0][1]["reply_markup"], ReplyKeyboardRemove)
            assert "user_profile" in str(m_st.replies[1][1]["reply_markup"])
            st_row = await db.get_storage_target(uid, "anti_delete")
            assert st_row is not None and int(st_row["target_id"]) == -1000000900111

            # 2) Joiner destination (sp:jn:dst_custom -> chat_shared)
            ctx_jn = SimpleNamespace(user_data={}, bot=bot)
            q_jn = _FakeQuery("sp:jn:dst_custom", 8001)
            await special_mod.route_special_callbacks(
                SimpleNamespace(callback_query=q_jn, effective_user=q_jn.from_user), ctx_jn
            )
            assert isinstance(bot.sent[-1]["reply_markup"], ReplyKeyboardMarkup)
            m_jn = _FakeMessage(
                "",
                8001,
                chat_shared=ChatShared(
                    request_id=chat_picker.PICK_JOINER_GROUP_REQ_ID,
                    chat_id=-100900222,
                    title="JoinDest",
                ),
            )
            await handlers_mod.handle_shared_chat_picker(
                SimpleNamespace(message=m_jn, effective_message=m_jn, effective_user=m_jn.from_user, effective_chat=m_jn.chat),
                ctx_jn,
            )
            jn_row = await db.get_storage_target(uid, "joiner")
            assert jn_row is not None and int(jn_row["target_id"]) == -1000000900222

            # 3) Forward source (manual text still works!) -> dst via native picker
            ctx_fw = SimpleNamespace(user_data={}, bot=bot)
            q_fsrc = _FakeQuery("fwd_src_manual", 8001)
            await fwd_mod.cb_fwd_manual(
                SimpleNamespace(callback_query=q_fsrc, effective_user=q_fsrc.from_user), ctx_fw
            )
            assert isinstance(bot.sent[-1]["reply_markup"], ReplyKeyboardMarkup)
            forwarder._dialog_cache[uid] = {
                "at": 9e12,
                "items": [{"peer_id": -1000000900333, "name": "FwdDest", "kind": "channel", "entity": ch_fwd_dst}],
            }
            m_fw_txt = _FakeMessage("@mon_u", 8001)
            await handlers_mod.handle_text_router(
                SimpleNamespace(message=m_fw_txt, effective_message=m_fw_txt, effective_user=m_fw_txt.from_user, effective_chat=m_fw_txt.chat),
                ctx_fw,
            )
            assert ctx_fw.user_data["fwd"]["src"]["name"] == "MonUser"

            q_fdst = _FakeQuery("fwd_dst_manual", 8001)
            await fwd_mod.cb_fwd_manual(
                SimpleNamespace(callback_query=q_fdst, effective_user=q_fdst.from_user), ctx_fw
            )
            assert ctx_fw.user_data.get("awaiting_fwd_manual") == "dst"
            assert isinstance(bot.sent[-1]["reply_markup"], ReplyKeyboardMarkup)
            m_fdst = _FakeMessage(
                "",
                8001,
                chat_shared=ChatShared(
                    request_id=chat_picker.PICK_FWD_DST_CHANNEL,
                    chat_id=-100900333,
                    title="FwdDest",
                ),
            )
            await handlers_mod.handle_shared_chat_picker(
                SimpleNamespace(message=m_fdst, effective_message=m_fdst, effective_user=m_fdst.from_user, effective_chat=m_fdst.chat),
                ctx_fw,
            )
            assert ctx_fw.user_data["fwd"]["dst"]["name"] == "FwdDest"
            assert "awaiting_fwd_manual" not in ctx_fw.user_data

            # 4) Monitor source via USERS_SHARED (user picker!) -> dst via CHAT_SHARED
            ctx_mn = SimpleNamespace(user_data={}, bot=bot)
            q_mon = _FakeQuery("mon_add", 8001)
            await handlers_mod.cb_mon_add(
                SimpleNamespace(callback_query=q_mon, effective_user=q_mon.from_user), ctx_mn
            )
            mon_kb = bot.sent[-1]["reply_markup"]
            assert isinstance(mon_kb, ReplyKeyboardMarkup)
            assert any(
                getattr(b, "request_users", None) and b.request_users.request_id == chat_picker.PICK_MON_SRC_USER
                for row in mon_kb.keyboard
                for b in row
            )

            m_msrc = _FakeMessage(
                "",
                8001,
                users_shared=UsersShared(
                    request_id=chat_picker.PICK_MON_SRC_USER,
                    users=[SharedUser(user_id=777888, first_name="MonUser", username="mon_u")],
                ),
            )
            await handlers_mod.handle_shared_chat_picker(
                SimpleNamespace(message=m_msrc, effective_message=m_msrc, effective_user=m_msrc.from_user, effective_chat=m_msrc.chat),
                ctx_mn,
            )
            assert ctx_mn.user_data.get("awaiting_mon_dest") is True
            assert isinstance(m_msrc.replies[-1][1]["reply_markup"], ReplyKeyboardMarkup)

            m_mdst = _FakeMessage(
                "",
                8001,
                chat_shared=ChatShared(
                    request_id=chat_picker.PICK_MON_DST_GROUP,
                    chat_id=-100900222,
                    title="JoinDest",
                ),
            )
            await handlers_mod.handle_shared_chat_picker(
                SimpleNamespace(message=m_mdst, effective_message=m_mdst, effective_user=m_mdst.from_user, effective_chat=m_mdst.chat),
                ctx_mn,
            )
            routes = await db.get_all_channel_routes(uid)
            assert any(
                int(r["source_channel_id"]) == 777888 and int(r["destination_id"]) == -1000000900222
                for r in routes
            )
    finally:
        await db.close_db()


@pytest.mark.asyncio
async def test_security_guards_cancel_start_and_manual_storage_fallback():
    await _reset_db()
    try:
        adm = await db.create_user(42, "Admin", "adm42")
        u_ban = await db.create_user(8002, "Banned", "ban8002")
        await db.set_user_banned(8002, True)
        await db.set_user_feature_override(int(adm["id"]), "anti_delete", "allow")
        await db.set_user_feature_override(int(u_ban["id"]), "anti_delete", "allow")

        bot = _mk_bot()

        # 1) Mismatched request_id (e.g. JOINER id sent while awaiting_storage_target) -> rejected, no DB write
        ctx_mis = SimpleNamespace(
            user_data={"awaiting_storage_target": "anti_delete", "storage_picker_open": True},
            bot=bot,
        )
        m_mis = _FakeMessage(
            "",
            42,
            chat_shared=ChatShared(
                request_id=chat_picker.PICK_MON_DST_CHANNEL,
                chat_id=-100900111,
                title="WrongFlow",
            ),
        )
        await handlers_mod.handle_shared_chat_picker(
            SimpleNamespace(message=m_mis, effective_message=m_mis, effective_user=SimpleNamespace(id=42, first_name="Admin", username="adm42"), effective_chat=SimpleNamespace(id=42, type="private")),
            ctx_mis,
        )
        assert await db.get_storage_target(int(adm["id"]), "anti_delete") is None

        # 2) Missing FSM state -> ignored safely without DB write
        ctx_no_fsm = SimpleNamespace(user_data={}, bot=bot)
        m_nofsm = _FakeMessage(
            "",
            42,
            chat_shared=ChatShared(
                request_id=chat_picker.PICK_STORAGE_CHANNEL_REQ_ID,
                chat_id=-100900111,
                title="NoFSM",
            ),
        )
        await handlers_mod.handle_shared_chat_picker(
            SimpleNamespace(message=m_nofsm, effective_message=m_nofsm, effective_user=SimpleNamespace(id=42, first_name="Admin", username="adm42"), effective_chat=SimpleNamespace(id=42, type="private")),
            ctx_no_fsm,
        )
        assert await db.get_storage_target(int(adm["id"]), "anti_delete") is None

        # 3) Banned user blocked by both ban_gate & handle_shared_chat_picker
        ctx_ban = SimpleNamespace(user_data={"awaiting_storage_target": "anti_delete"}, bot=bot)
        m_ban = _FakeMessage(
            "",
            8002,
            chat_shared=ChatShared(
                request_id=chat_picker.PICK_STORAGE_CHANNEL_REQ_ID,
                chat_id=-100900111,
                title="BanTest",
            ),
        )
        upd_ban = SimpleNamespace(
            callback_query=None,
            inline_query=None,
            message=m_ban,
            effective_message=m_ban,
            effective_user=SimpleNamespace(id=8002, first_name="Banned", username="ban8002"),
            effective_chat=SimpleNamespace(id=8002, type="private"),
        )
        with pytest.raises(ApplicationHandlerStop):
            await handlers_mod.ban_gate(upd_ban, ctx_ban)
        await handlers_mod.handle_shared_chat_picker(upd_ban, SimpleNamespace(user_data={"awaiting_storage_target": "anti_delete"}, bot=bot))
        assert await db.get_storage_target(int(u_ban["id"]), "anti_delete") is None

        # 4) "❌ انصراف" intercepts before manual parser, clears FSM, and restores admin main_menu_kb
        ctx_can = SimpleNamespace(
            user_data={"awaiting_storage_target": "anti_delete", "storage_picker_open": True},
            bot=bot,
        )
        m_can = _FakeMessage("❌ انصراف", 42)
        await handlers_mod.handle_text_router(
            SimpleNamespace(message=m_can, effective_message=m_can, effective_user=SimpleNamespace(id=42, first_name="Admin", username="adm42"), effective_chat=SimpleNamespace(id=42, type="private")),
            ctx_can,
        )
        assert "awaiting_storage_target" not in ctx_can.user_data
        assert "storage_picker_open" not in ctx_can.user_data
        assert isinstance(m_can.replies[0][1]["reply_markup"], ReplyKeyboardRemove)
        assert "🛠 پنل ادمین" in str(m_can.replies[1][1]["reply_markup"])
        assert await db.get_storage_target(int(adm["id"]), "anti_delete") is None

        # 5) /start also clears active storage picker FSM cleanly
        ctx_start = SimpleNamespace(
            user_data={"awaiting_storage_target": "anti_delete", "storage_picker_open": True},
            bot=bot,
            args=[],
        )
        m_st = _FakeMessage("/start", 42)
        await handlers_mod.cmd_start(
            SimpleNamespace(message=m_st, effective_message=m_st, effective_user=SimpleNamespace(id=42, first_name="Admin", username="adm42"), effective_chat=SimpleNamespace(id=42, type="private")),
            ctx_start,
        )
        assert "awaiting_storage_target" not in ctx_start.user_data
        assert "storage_picker_open" not in ctx_start.user_data

        # 6) Manual text ID input still works for storage_target alongside native picker
        ch_manual = _mk_channel(900444, "ManualStorage")
        fake_cli_m = SimpleNamespace(get_entity=AsyncMock(return_value=ch_manual))
        with patch.dict(client_manager.active_clients, {int(adm["id"]): fake_cli_m}, clear=False):
            ctx_man = SimpleNamespace(
                user_data={"awaiting_storage_target": "anti_delete", "storage_picker_open": True},
                bot=bot,
            )
            m_man = _FakeMessage("-100900444", 42)
            await handlers_mod.handle_text_router(
                SimpleNamespace(message=m_man, effective_message=m_man, effective_user=SimpleNamespace(id=42, first_name="Admin", username="adm42"), effective_chat=SimpleNamespace(id=42, type="private")),
                ctx_man,
            )
            assert "awaiting_storage_target" not in ctx_man.user_data
            assert "storage_picker_open" not in ctx_man.user_data
            tgt = await db.get_storage_target(int(adm["id"]), "anti_delete")
            assert tgt is not None and int(tgt["target_id"]) == -1000000900444
    finally:
        await db.close_db()
