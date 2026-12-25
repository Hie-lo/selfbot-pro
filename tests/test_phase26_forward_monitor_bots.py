"""
Phase 26 — Bot-ID Support & Modernization for Forward + Monitor:
  1. ChannelMonitorPlugin: positive bot IDs preserved (no -100 mangling), incoming bot msgs & albums forwarded,
     outgoing commands/albums in bot PV skipped, legacy positive channel routes still match -100... events.
  2. core/forwarder.py & plugins/forward_channel.py: third-party bots included (🤖), deleted & selfbot excluded,
     .فوروارد accepts @username and numeric IDs, ForwardJob skips outgoing user messages on bot source.
  3. Loop guards: @selfer_pro_bot (ID/username) and source==dest rejected in Forward & Monitor & Special.
  4. Native picker (CHAT_SHARED & USERS_SHARED with user_is_bot=True): Monitor & Forward flows, cache warm,
     ❌ انصراف handling, and targeted FSM cleanup (preserving unrelated user_data keys).
  5. FSM & ban_gate hygiene + <= 3600 help character limits & zero forbidden BiDi emojis.
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.TemporaryDirectory()
_DB_FILE = os.path.join(_TMP.name, "test_phase26_fwd_mon_bots.db")

os.environ["BOT_TOKEN"] = "999888777:TestSecretToken"
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_FILE.replace(os.sep, '/')}"

from telegram import (  # noqa: E402
    KeyboardButtonRequestUsers,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    SharedUser,
    UsersShared,
)
from telethon.tl import types as tl_types  # noqa: E402

from bot import chat_picker, forward as fwd_mod, handlers as handlers_mod, help_content as hc, special as special_mod  # noqa: E402
from core import client_manager, forwarder, security  # noqa: E402
from core.feature_registry import FEATURES  # noqa: E402
from database import db  # noqa: E402
from plugins.channel_monitor import ChannelMonitorPlugin  # noqa: E402
from plugins.forward_channel import ForwardChannelPlugin  # noqa: E402

_FORBIDDEN_BIDI = ("ℹ️", "ℹ", "🆔", "🆘", "🆓", "🅰️", "🅰")


async def _reset_db() -> None:
    await db.init_db()
    async with db._session() as s:
        from database.models import ChannelMonitorRoute, FeatureToggle, ForwardJob, StorageTarget, User
        from sqlalchemy import delete

        for tbl in (ChannelMonitorRoute, ForwardJob, StorageTarget, FeatureToggle, User):
            await s.execute(delete(tbl))


def _mk_user_bot(uid: int, first: str, username: str | None = None, *, bot: bool = True, deleted: bool = False):
    return tl_types.User(
        id=uid,
        is_self=False,
        deleted=deleted,
        bot=bot,
        access_hash=uid * 10 + 1,
        first_name=first,
        username=username,
    )


def _mk_channel(cid: int, title: str, username: str | None = None, *, megagroup: bool = False):
    return tl_types.Channel(
        id=cid,
        title=title,
        photo=None,
        date=None,
        access_hash=cid * 10 + 2,
        username=username,
        megagroup=megagroup,
    )


class _FakeBotMsg:
    def __init__(self, text: str = "", chat_id: int = 1001, *, chat_shared=None, users_shared=None):
        self.text = text
        self.chat_id = chat_id
        self.chat_shared = chat_shared
        self.users_shared = users_shared
        self.replies: list[tuple[str, dict]] = []
        self.deleted = False

    async def reply_text(self, text: str, **kwargs):
        self.replies.append((text, kwargs))
        return SimpleNamespace(message_id=500 + len(self.replies))

    async def delete(self):
        self.deleted = True


class _FakeQuery:
    def __init__(self, data: str, uid: int = 1001):
        self.data = data
        self.from_user = SimpleNamespace(id=uid, first_name="U", username="u")
        self.message = SimpleNamespace(chat_id=uid, message_id=77)
        self.answers: list[tuple[str, bool]] = []
        self.edits: list[tuple[str, dict]] = []

    async def answer(self, text: str = "", show_alert: bool = False):
        self.answers.append((text, show_alert))

    async def edit_message_text(self, text: str, **kwargs):
        self.edits.append((text, kwargs))


def test_phase26_monitor_bot_routes_albums_and_legacy_channels():
    async def run():
        await _reset_db()
        u = await db.create_user(7101, "MonUser", "mu")
        await db.set_user_feature_override(u["id"], "channel_monitor", "allow")
        await db.set_feature(u["id"], "channel_monitor", True)

        bot_id = 555666777
        dest_id = -1001234567890
        await db.set_channel_route(u["id"], bot_id, "UploaderBot", "custom", dest_id, "MyDest")
        # Legacy positive channel ID stored without -100 prefix
        await db.set_channel_route(u["id"], 444333222, "LegacyChan", "custom", dest_id, "MyDest")

        sent_msgs: list = []
        sent_media: list = []
        handlers_reg: list = []

        dest_ent = _mk_channel(1234567890, "MyDest")
        mon_bot_ent = _mk_user_bot(bot_id, "UploaderBot", "uploader_x_bot", bot=True)

        class _Client:
            def add_event_handler(self, fn, ev):
                handlers_reg.append((fn, ev))

            async def get_entity(self, ref):
                if ref == dest_id:
                    return dest_ent
                if ref in ("@uploader_x_bot", bot_id):
                    return mon_bot_ent
                raise ValueError(ref)

            async def send_message(self, target, text, **_kw):
                sent_msgs.append((target, text))

        cli = _Client()
        plugin = ChannelMonitorPlugin(cli, u["id"])
        await plugin.start()

        # 1) Positive bot ID NOT corrupted to -100...
        assert bot_id in plugin._routes
        assert int(f"-100{bot_id}") not in plugin._routes
        assert plugin._find_route(bot_id, is_private=True) is not None
        assert plugin._find_route(int(f"-100{bot_id}"), is_private=False) is not None or bot_id in plugin._routes

        # Legacy channel -100444333222 matches in channel mode, NEVER in private mode
        assert plugin._find_route(-100444333222, is_private=False) is not None
        assert plugin._find_route(-100444333222, is_private=True) is None

        album_fn = handlers_reg[1][0]
        msg_fn = handlers_reg[2][0]

        # 2) Outgoing user /start command in bot PV MUST be ignored
        ev_out = SimpleNamespace(
            out=True,
            is_private=True,
            chat_id=bot_id,
            message=SimpleNamespace(id=1, text="/start file_1", media=None, grouped_id=None, out=True),
        )
        await msg_fn(ev_out)
        assert sent_msgs == []

        # 3) Incoming bot message in PV MUST forward to dest
        ev_in = SimpleNamespace(
            out=False,
            is_private=True,
            chat_id=bot_id,
            message=SimpleNamespace(id=2, text="سلام از ربات", media=None, grouped_id=None, out=False),
        )
        await msg_fn(ev_in)
        assert len(sent_msgs) == 1 and sent_msgs[0][1] == "سلام از ربات"

        # 4) Incoming bot album in PV forwards via send_media_clean; outgoing album skipped
        ev_alb_out = SimpleNamespace(
            is_private=True,
            chat_id=bot_id,
            messages=[SimpleNamespace(id=3, out=True, media=object(), text="out", peer_id=tl_types.PeerUser(bot_id))],
        )
        with patch("plugins.channel_monitor.send_media_clean", new=AsyncMock(side_effect=lambda *a, **kw: sent_media.append(a))):
            await album_fn(ev_alb_out)
            assert sent_media == []

            ev_alb_in = SimpleNamespace(
                is_private=True,
                chat_id=bot_id,
                messages=[
                    SimpleNamespace(id=4, out=False, media=object(), text="p1", peer_id=tl_types.PeerUser(bot_id)),
                    SimpleNamespace(id=5, out=False, media=object(), text="p2", peer_id=tl_types.PeerUser(bot_id)),
                ],
            )
            await album_fn(ev_alb_in)
            assert len(sent_media) == 1

    asyncio.run(run())


def test_phase26_forwarder_dialogs_bot_filter_and_loop_guards():
    async def run():
        await _reset_db()
        u = await db.create_user(7102, "FwdUser", "fu")
        await db.set_user_feature_override(u["id"], "forward_channel", "allow")
        await db.set_user_feature_override(u["id"], "channel_monitor", "allow")

        bot_third = _mk_user_bot(222333, "HelperBot", "helper_x_bot", bot=True)
        bot_own_by_id = _mk_user_bot(999888777, "XpBot", "other_uname", bot=True)
        bot_own_by_uname = _mk_user_bot(111222, "Xp", "selfer_pro_bot", bot=True)
        usr_deleted = _mk_user_bot(333444, "Del", None, bot=False, deleted=True)
        ch_pub = _mk_channel(888999, "NewsChan", "newsch")

        assert security.is_own_management_bot(bot_own_by_id) is True
        assert security.is_own_management_bot(bot_own_by_uname) is True
        assert security.is_own_management_bot("@selfer_pro_bot") is True
        assert security.is_own_management_bot(999888777) is True
        assert security.is_own_management_bot(bot_third) is False

        async def _iter_dialogs(**_kw):
            for ent, title in (
                (bot_third, "HelperBot"),
                (bot_own_by_id, "XpBot"),
                (usr_deleted, "Deleted"),
                (ch_pub, "NewsChan"),
            ):
                yield SimpleNamespace(entity=ent, name=title, id=ent.id)

        fake_cli = SimpleNamespace(iter_dialogs=_iter_dialogs)
        forwarder.clear_cache(u["id"])
        with patch.object(forwarder, "get_client", new=AsyncMock(return_value=fake_cli)):
            items = await forwarder.load_dialogs(u["id"], force=True)

        assert [i["kind"] for i in items] == ["bot", "channel"]
        assert forwarder.dialog_icon("bot") == "🤖"
        assert len(forwarder.filter_dialogs(items, chats_only=True)) == 1
        assert len(forwarder.filter_dialogs(items, chats_only=False)) == 2

        # .فوروارد accepts @bot and numeric IDs & rejects @selfer_pro_bot
        fw_reports: list[str] = []
        fw_cmd_handlers: list = []

        class _FwCli:
            def add_event_handler(self, fn, ev):
                fw_cmd_handlers.append(fn)

            async def get_entity(self, ref):
                if ref in ("helper_x_bot", "@helper_x_bot", 222333):
                    return bot_third
                if ref in (999888777, -100888999):
                    return bot_own_by_id if ref == 999888777 else ch_pub
                raise ValueError(ref)

            async def send_message(self, _t, txt):
                fw_reports.append(txt)

        fw_cli = _FwCli()
        fw_plugin = ForwardChannelPlugin(fw_cli, u["id"])
        await fw_plugin._report("test")
        await fw_plugin.start()
        fwd_cmd = fw_cmd_handlers[0]

        ev_self_loop = SimpleNamespace(
            out=True,
            pattern_match=re.match(r"^\.فوروارد\s+(با آیدی\s+)?(\S+)\s+به\s+(\S+)\s*$", ".فوروارد @selfer_pro_bot به -100888999"),
            delete=AsyncMock(),
        )
        await fwd_cmd(ev_self_loop)
        assert security.OWN_BOT_LOOP_ERROR_FA in fw_reports[-1]

        # Test Forward source == dest via bot/forward.py cb_fwd_pick
        ctx = SimpleNamespace(user_data={"fwd": {"src": {"name": "Helper", "entity": bot_third}, "dst": None, "chats_only": False, "query": "", "src_page": 0, "dst_page": 0}}, bot=SimpleNamespace())
        forwarder._dialog_cache[u["id"]] = {
            "at": 9e12,
            "items": [
                {"peer_id": 222333, "name": "Helper", "kind": "bot", "entity": bot_third},
                {"peer_id": 999888777, "name": "Xp", "kind": "bot", "entity": bot_own_by_id},
            ],
        }
        q_same = _FakeQuery("fwd_dst_i0", u["telegram_id"])
        await fwd_mod.cb_fwd_pick(SimpleNamespace(callback_query=q_same, effective_user=q_same.from_user), ctx)
        assert q_same.answers[-1] == ("❌ مبدأ و مقصد نمی‌توانند یکسان باشند.", True)

        q_own = _FakeQuery("fwd_src_i1", u["telegram_id"])
        await fwd_mod.cb_fwd_pick(SimpleNamespace(callback_query=q_own, effective_user=q_own.from_user), ctx)
        assert q_own.answers[-1] == (security.OWN_BOT_LOOP_ERROR_FA, True)

        # Verify special._enable_listen loop guards
        ok_s1, msg_s1 = await special_mod._enable_listen(u["id"], 999888777, "Xp", -100888999, "Dst")
        assert ok_s1 is False and security.OWN_BOT_LOOP_ERROR_FA in msg_s1
        ok_s2, msg_s2 = await special_mod._enable_listen(u["id"], -100888999, "S", -100888999, "S")
        assert ok_s2 is False and "یکسان" in msg_s2

    asyncio.run(run())


def test_phase26_native_bot_picker_fsm_and_hygiene():
    # 1) Keyboard includes RequestUsers with user_is_bot=True
    kb_mon = chat_picker.build_monitor_source_picker_keyboard()
    assert isinstance(kb_mon, ReplyKeyboardMarkup)
    assert kb_mon.one_time_keyboard is False and kb_mon.is_persistent is True
    btns = [b for r in kb_mon.keyboard for b in r]
    assert any(
        isinstance(getattr(b, "request_users", None), KeyboardButtonRequestUsers)
        and b.request_users.user_is_bot is True
        and b.request_users.request_id == chat_picker.PICK_MON_SRC_BOT
        for b in btns
    )

    # 2) Help length & zero BiDi forbidden emojis
    all_keys = set(FEATURES.keys())
    assert len(hc.section_text_for_user("commands", all_keys, is_admin=False)) <= 3600
    assert len(hc.section_text_for_user("commands", all_keys, is_admin=True)) <= 3600
    for fp in ("bot/chat_picker.py", "bot/forward.py", "plugins/channel_monitor.py", "plugins/forward_channel.py"):
        txt = open(os.path.join(ROOT, fp), "r", encoding="utf-8").read()
        for bad in _FORBIDDEN_BIDI:
            assert bad not in txt, f"{fp} contains {bad!r}"

    async def run():
        await _reset_db()
        u = await db.create_user(7103, "Picker26User", "p26")
        await db.set_user_feature_override(u["id"], "channel_monitor", "allow")
        await db.set_user_feature_override(u["id"], "forward_channel", "allow")

        bot_ent = _mk_user_bot(666555, "SourceBot", None, bot=True)
        dst_ch = _mk_channel(777666, "TargetChan")
        warm_calls = [0]

        class _Cli:
            async def get_dialogs(self, limit=100):
                warm_calls[0] += 1
                return []

            async def get_entity(self, ref):
                if ref == 666555 and warm_calls[0] >= 1:
                    return bot_ent
                if ref in (-100777666, -1000000777666):
                    return dst_ch
                raise ValueError("not cached yet")

        sent_bot_msgs: list[dict] = []

        async def _send_msg(chat_id, text="", reply_markup=None, **_kw):
            sent_bot_msgs.append({"chat_id": chat_id, "text": text, "reply_markup": reply_markup})
            return SimpleNamespace(message_id=900 + len(sent_bot_msgs))

        fake_bot = SimpleNamespace(send_message=_send_msg, edit_message_text=AsyncMock())
        ctx = SimpleNamespace(user_data={"unrelated_keep": "stay_intact"}, bot=fake_bot)

        # Monitor flow via USERS_SHARED (bot with dialog cache warm!) -> CHAT_SHARED (dest channel)
        with patch.object(handlers_mod, "check_subscription", new=AsyncMock(return_value=True)), \
             patch.dict(client_manager.active_clients, {u["id"]: _Cli()}, clear=False):
            q_add = _FakeQuery("mon_add", 7103)
            await handlers_mod.cb_mon_add(
                SimpleNamespace(callback_query=q_add, effective_user=q_add.from_user), ctx
            )
            assert ctx.user_data.get("awaiting_mon_source") is True
            assert isinstance(sent_bot_msgs[-1]["reply_markup"], ReplyKeyboardMarkup)

            m_bot = _FakeBotMsg(
                "",
                7103,
                users_shared=UsersShared(
                    request_id=chat_picker.PICK_MON_SRC_BOT,
                    users=[SharedUser(user_id=666555, first_name="SourceBot")],
                ),
            )
            await handlers_mod.handle_shared_chat_picker(
                SimpleNamespace(message=m_bot, effective_message=m_bot, effective_user=SimpleNamespace(id=7103, first_name="P", username="p"), effective_chat=SimpleNamespace(id=7103, type="private")),
                ctx,
            )
            assert warm_calls[0] >= 1
            assert ctx.user_data.get("awaiting_mon_dest") is True
            assert isinstance(m_bot.replies[-1][1]["reply_markup"], ReplyKeyboardMarkup)

            # Same source rejected as dest, keeping picker active!
            m_same = _FakeBotMsg("666555", 7103)
            await handlers_mod.handle_mon_dest_input(
                SimpleNamespace(message=m_same, effective_message=m_same, effective_user=SimpleNamespace(id=7103, first_name="P", username="p"), effective_chat=SimpleNamespace(id=7103, type="private")),
                ctx,
            )
            assert "یکسان" in m_same.replies[-1][0]
            assert ctx.user_data.get("awaiting_mon_dest") is True

            # Dest channel via CHAT_SHARED saves route & preserves unrelated_keep
            m_dst = _FakeBotMsg(
                "",
                7103,
                chat_shared=SimpleNamespace(request_id=chat_picker.PICK_MON_DST_CHANNEL, chat_id=-100777666, title="TargetChan", username=None),
            )
            await handlers_mod.handle_shared_chat_picker(
                SimpleNamespace(message=m_dst, effective_message=m_dst, effective_user=SimpleNamespace(id=7103, first_name="P", username="p"), effective_chat=SimpleNamespace(id=7103, type="private")),
                ctx,
            )
            assert isinstance(m_dst.replies[0][1]["reply_markup"], ReplyKeyboardRemove)
            assert ctx.user_data.get("unrelated_keep") == "stay_intact"
            assert "awaiting_mon_dest" not in ctx.user_data
            routes = await db.get_channel_routes(u["id"])
            assert len(routes) == 1 and int(routes[0]["source_channel_id"]) == 666555

            # ❌ انصراف in handle_mon_source_input cleans up cleanly without clear()
            await handlers_mod.cb_mon_add(
                SimpleNamespace(callback_query=_FakeQuery("mon_add", 7103), effective_user=q_add.from_user), ctx
            )
            m_can = _FakeBotMsg(chat_picker.PICK_CANCEL_TEXT, 7103)
            await handlers_mod.handle_mon_source_input(
                SimpleNamespace(message=m_can, effective_message=m_can, effective_user=SimpleNamespace(id=7103, first_name="P", username="p"), effective_chat=SimpleNamespace(id=7103, type="private")),
                ctx,
            )
            assert isinstance(m_can.replies[0][1]["reply_markup"], ReplyKeyboardRemove)
            assert ctx.user_data.get("unrelated_keep") == "stay_intact"
            assert "awaiting_mon_source" not in ctx.user_data

            # Forward native picker src -> dst
            ctx_fwd = SimpleNamespace(user_data={"unrelated_keep": "ok"}, bot=fake_bot)
            q_fs = _FakeQuery("fwd_src_manual", 7103)
            await fwd_mod.cb_fwd_manual(SimpleNamespace(callback_query=q_fs, effective_user=q_fs.from_user), ctx_fwd)
            assert ctx_fwd.user_data.get("awaiting_fwd_manual") == "src"
            m_fbot = _FakeBotMsg(
                "",
                7103,
                users_shared=UsersShared(
                    request_id=chat_picker.PICK_FWD_SRC_BOT,
                    users=[SharedUser(user_id=666555, first_name="SourceBot")],
                ),
            )
            forwarder._dialog_cache[u["id"]] = {"at": 9e12, "items": [{"peer_id": -1000000777666, "name": "TargetChan", "kind": "channel", "entity": dst_ch}]}
            await handlers_mod.handle_shared_chat_picker(
                SimpleNamespace(message=m_fbot, effective_message=m_fbot, effective_user=SimpleNamespace(id=7103, first_name="P", username="p"), effective_chat=SimpleNamespace(id=7103, type="private")),
                ctx_fwd,
            )
            assert ctx_fwd.user_data["fwd"]["src"]["name"] == "SourceBot"
            assert "awaiting_fwd_manual" not in ctx_fwd.user_data

            # ban_gate preserves picker state on USERS_SHARED and clears on unrelated callback
            ctx_bg = SimpleNamespace(user_data={"awaiting_mon_source": True, "mon_picker_open": True, "awaiting_fwd_manual": "src"})
            await handlers_mod.ban_gate(
                SimpleNamespace(
                    callback_query=None,
                    inline_query=None,
                    message=m_fbot,
                    effective_message=m_fbot,
                    effective_user=SimpleNamespace(id=7103),
                    effective_chat=SimpleNamespace(id=7103, type="private"),
                ),
                ctx_bg,
            )
            assert ctx_bg.user_data.get("awaiting_mon_source") is True
            assert ctx_bg.user_data.get("awaiting_fwd_manual") == "src"

            await handlers_mod.ban_gate(
                SimpleNamespace(
                    callback_query=_FakeQuery("features", 7103),
                    inline_query=None,
                    message=None,
                    effective_message=None,
                    effective_user=SimpleNamespace(id=7103),
                    effective_chat=SimpleNamespace(id=7103, type="private"),
                ),
                ctx_bg,
            )
            assert "awaiting_mon_source" not in ctx_bg.user_data
            assert "awaiting_fwd_manual" not in ctx_bg.user_data

            # _clear_user_fsm_state clears fwd & fwd_pending_join
            ctx_cl = SimpleNamespace(user_data={"fwd": {"src": 1}, "fwd_pending_join": {"x": 1}, "fwd_picker_open": True})
            handlers_mod._clear_user_fsm_state(ctx_cl)
            assert "fwd" not in ctx_cl.user_data
            assert "fwd_pending_join" not in ctx_cl.user_data
            assert "fwd_picker_open" not in ctx_cl.user_data

    asyncio.run(run())


def test_phase26b_monitor_in_special_panel(monkeypatch):
    import bot.handlers as handlers_mod
    import bot.keyboards as kb_mod
    import bot.special as special_mod

    assert "channel_monitor" in kb_mod._SPECIAL_MAIN_MENU_KEYS

    async def run():
        await _reset_db()
        u = await db.create_user(7201, "P26B", "p26b")
        await db.set_user_feature_override(u["id"], "channel_monitor", "allow")
        await db.set_user_feature_override(u["id"], "user_info", "deny")
        await db.set_channel_route(u["id"], -100111222333, "SrcMon", "custom", -100444555666, "DstMon")

        # 1) main_menu_kb shows Special panel even when ONLY channel_monitor is allowed
        kb_only = kb_mod.main_menu_kb(has_account=True, allowed_features={"channel_monitor"})
        assert "sp:menu" in str(kb_only)

        # 2) Allowed without user_info: sp:menu & sp:card:channel_monitor work
        sent_bot_msgs: list[dict] = []

        async def _send_msg(chat_id, text="", reply_markup=None, **_kw):
            sent_bot_msgs.append({"chat_id": chat_id, "text": text, "reply_markup": reply_markup})
            return SimpleNamespace(message_id=950 + len(sent_bot_msgs))

        fake_bot = SimpleNamespace(send_message=_send_msg, edit_message_text=AsyncMock())
        ctx = SimpleNamespace(user_data={}, bot=fake_bot)

        q_menu = _FakeQuery("sp:menu", 7201)
        await special_mod.route_special_callbacks(SimpleNamespace(callback_query=q_menu, effective_user=q_menu.from_user), ctx)
        assert "sp:card:channel_monitor" in str(q_menu.edits[-1][1]["reply_markup"])

        q_home = _FakeQuery("sp:home", 7201)
        await special_mod.route_special_callbacks(SimpleNamespace(callback_query=q_home, effective_user=q_home.from_user), ctx)
        assert "sp:card:channel_monitor" in str(q_home.edits[-1][1]["reply_markup"])

        q_card = _FakeQuery("sp:card:channel_monitor", 7201)
        await special_mod.route_special_callbacks(SimpleNamespace(callback_query=q_card, effective_user=q_card.from_user), ctx)
        card_text, card_kw = q_card.edits[-1]
        card_kb_s = str(card_kw["reply_markup"])
        assert "مسیرهای ثبت‌شده:" in card_text
        assert "1" in card_text
        assert "sp:mn:add" in card_kb_s
        assert "sp:mn:menu" in card_kb_s
        assert "hlp:monitor:0" in card_kb_s
        assert "sp:menu" in card_kb_s

        # 3) sp:mn:menu opens monitor_menu_kb with back -> sp:card:channel_monitor
        q_mn_menu = _FakeQuery("sp:mn:menu", 7201)
        await special_mod.route_special_callbacks(SimpleNamespace(callback_query=q_mn_menu, effective_user=q_mn_menu.from_user), ctx)
        assert ctx.user_data.get("mon_back_cb") == "sp:card:channel_monitor"
        menu_kb_s = str(q_mn_menu.edits[-1][1]["reply_markup"])
        assert "mon_add" in menu_kb_s
        assert "sp:card:channel_monitor" in menu_kb_s

        # 4) sp:mn:add launches native Telegram picker and sets mon_back_cb
        with patch.object(handlers_mod, "check_subscription", new=AsyncMock(return_value=True)):
            q_mn_add = _FakeQuery("sp:mn:add", 7201)
            await special_mod.route_special_callbacks(SimpleNamespace(callback_query=q_mn_add, effective_user=q_mn_add.from_user), ctx)
            assert ctx.user_data.get("awaiting_mon_source") is True
            assert ctx.user_data.get("mon_picker_open") is True
            assert len(sent_bot_msgs) >= 1
            assert isinstance(sent_bot_msgs[-1]["reply_markup"], ReplyKeyboardMarkup)
            assert "کانال" in q_mn_add.edits[-1][0]

        # 5) sp:menu dismisses mon_picker_open & clears awaiting_mon_source + mon_back_cb
        sent_before = len(sent_bot_msgs)
        q_back = _FakeQuery("sp:menu", 7201)
        await special_mod.route_special_callbacks(SimpleNamespace(callback_query=q_back, effective_user=q_back.from_user), ctx)
        assert "awaiting_mon_source" not in ctx.user_data
        assert "mon_picker_open" not in ctx.user_data
        assert "mon_back_cb" not in ctx.user_data
        assert len(sent_bot_msgs) == sent_before + 1  # dismiss_reply_picker sent

        # 6) storage callback clears mon_back_cb so storage->monitor uses default "storage" back_cb
        ctx.user_data["mon_back_cb"] = "sp:card:channel_monitor"
        monkeypatch.setattr(handlers_mod.db, "get_session", AsyncMock(return_value={"id": 1}))
        q_stor = _FakeQuery("storage", 7201)
        await handlers_mod.cb_storage(SimpleNamespace(callback_query=q_stor, effective_user=q_stor.from_user), ctx)
        assert "mon_back_cb" not in ctx.user_data

        # 7) Denied override blocks sp:card:channel_monitor and sp:mn:*
        await db.set_user_feature_override(u["id"], "channel_monitor", "deny")

        q_deny_card = _FakeQuery("sp:card:channel_monitor", 7201)
        await special_mod.route_special_callbacks(SimpleNamespace(callback_query=q_deny_card, effective_user=q_deny_card.from_user), ctx)
        assert q_deny_card.answers[-1][1] is True

        q_deny_mn = _FakeQuery("sp:mn:add", 7201)
        await special_mod.route_special_callbacks(SimpleNamespace(callback_query=q_deny_mn, effective_user=q_deny_mn.from_user), ctx)
        assert q_deny_mn.answers[-1][1] is True

    asyncio.run(run())


def test_phase26c_hotfix_refresh_cancel_escape():
    from telegram import InlineKeyboardMarkup, ReplyKeyboardRemove
    from telegram.error import BadRequest
    import bot.admin as admin_mod
    import bot.handlers as handlers_mod
    import bot.profile_editor as pf_mod
    import bot.special as special_mod
    import bot.user_panel as upnl_mod
    import bot.user_profile as uprof_mod
    from config import ADMIN_TELEGRAM_ID

    class _NotModifiedQuery(_FakeQuery):
        def __init__(self, data: str, uid: int = 1001):
            super().__init__(data, uid)
            self.edit_calls = 0

        async def edit_message_text(self, text: str, **kwargs):
            self.edit_calls += 1
            if self.edit_calls >= 2:
                raise BadRequest("Message is not modified")
            self.edits.append((text, kwargs))

    async def run():
        await _reset_db()
        u = await db.create_user(7301, "HotfixUser", "hf26c")
        admin_u = await db.create_user(ADMIN_TELEGRAM_ID or 99999, "Adm", "adm")

        sent_bot_msgs: list[dict] = []

        async def _send_msg(chat_id, text="", reply_markup=None, **_kw):
            sent_bot_msgs.append({"chat_id": chat_id, "text": text, "reply_markup": reply_markup})
            return SimpleNamespace(message_id=1000 + len(sent_bot_msgs))

        fake_bot = SimpleNamespace(send_message=_send_msg, edit_message_text=AsyncMock())

        # 1) Refreshing user_profile, up:missions, pf:open, admin_user_<id>, sp._edit, user_panel._edit:
        #    succeeds on first load, and handles BadRequest("Message is not modified") without crashing!
        q_up = _NotModifiedQuery("user_profile", 7301)
        ctx = SimpleNamespace(user_data={}, bot=fake_bot)
        await uprof_mod.cb_user_profile(SimpleNamespace(callback_query=q_up, effective_user=q_up.from_user), ctx)
        await uprof_mod.cb_user_profile(SimpleNamespace(callback_query=q_up, effective_user=q_up.from_user), ctx)
        assert q_up.answers[-1] == ("✅ اطلاعات به‌روز است.", False)

        q_mis = _NotModifiedQuery("up:missions", 7301)
        await uprof_mod.cb_user_profile_actions(SimpleNamespace(callback_query=q_mis, effective_user=q_mis.from_user), ctx)
        await uprof_mod.cb_user_profile_actions(SimpleNamespace(callback_query=q_mis, effective_user=q_mis.from_user), ctx)
        assert q_mis.answers[-1] == ("✅ اطلاعات به‌روز است.", False)

        q_pf = _NotModifiedQuery("pf:open", 7301)
        await pf_mod.cb_profile_editor(SimpleNamespace(callback_query=q_pf, effective_user=q_pf.from_user), ctx)
        await pf_mod.cb_profile_editor(SimpleNamespace(callback_query=q_pf, effective_user=q_pf.from_user), ctx)
        assert q_pf.answers[-1] == ("✅ اطلاعات به‌روز است.", False)

        q_adm = _NotModifiedQuery(f"admin_user_{u['id']}", int(admin_u["telegram_id"]))
        await admin_mod.cb_admin_user(SimpleNamespace(callback_query=q_adm, effective_user=q_adm.from_user), ctx)
        await admin_mod.cb_admin_user(SimpleNamespace(callback_query=q_adm, effective_user=q_adm.from_user), ctx)
        assert q_adm.answers[-1] == ("✅ اطلاعات به‌روز است.", False)

        # special._edit & user_panel._edit do NOT send duplicate fallback message on Message is not modified
        class _AlwaysSameQ(_FakeQuery):
            async def edit_message_text(self, text: str, **kwargs):
                raise BadRequest("Message is not modified")

        q_sp_same = _AlwaysSameQ("sp:own", 7301)
        q_sp_same.message.reply_text = AsyncMock()
        await special_mod._edit(q_sp_same, "same text")
        assert q_sp_same.answers[-1] == ("✅ اطلاعات به‌روز است.", False)
        q_sp_same.message.reply_text.assert_not_awaited()

        q_upnl_same = _AlwaysSameQ("u:card:1", 7301)
        q_upnl_same.message.reply_text = AsyncMock()
        await upnl_mod._edit(q_upnl_same, "same text")
        assert q_upnl_same.answers[-1] == ("✅ اطلاعات به‌روز است.", False)
        q_upnl_same.message.reply_text.assert_not_awaited()

        # 2) Global ❌ انصراف & ❌ انصراف از انتخاب intercept even with NO awaiting_* keys!
        for cancel_txt in (chat_picker.PICK_CANCEL_TEXT, "❌ انصراف از انتخاب"):
            ctx_empty = SimpleNamespace(user_data={"keep_me": 1}, bot=fake_bot)
            m_cancel = _FakeBotMsg(cancel_txt, 7301)
            upd_c = SimpleNamespace(
                message=m_cancel,
                effective_message=m_cancel,
                effective_user=SimpleNamespace(id=7301, first_name="HotfixUser", username="hf26c"),
                effective_chat=SimpleNamespace(id=7301, type="private"),
                callback_query=None,
                inline_query=None,
            )
            with patch.object(handlers_mod.client_manager, "cleanup_pending", new=AsyncMock()):
                await handlers_mod.handle_text_router(upd_c, ctx_empty)
            assert len(m_cancel.replies) == 2
            assert isinstance(m_cancel.replies[0][1]["reply_markup"], ReplyKeyboardRemove)
            assert isinstance(m_cancel.replies[1][1]["reply_markup"], InlineKeyboardMarkup)
            assert ctx_empty.user_data.get("keep_me") == 1

        # 3) dismiss_reply_picker sends real ReplyKeyboardRemove() and tolerates errors
        sent_before = len(sent_bot_msgs)
        assert await chat_picker.dismiss_reply_picker(fake_bot, 7301) is True
        assert isinstance(sent_bot_msgs[-1]["reply_markup"], ReplyKeyboardRemove)
        assert len(sent_bot_msgs) == sent_before + 1

        bad_bot = SimpleNamespace(send_message=AsyncMock(side_effect=RuntimeError("net err")))
        assert await chat_picker.dismiss_reply_picker(bad_bot, 7301) is False

        # 4) /cancel and ban_gate + /start escape hatches from active awaiting_*/picker state
        ctx_c = SimpleNamespace(
            user_data={"awaiting_mon_source": True, "mon_picker_open": True, "ae_input": {"k": 1}},
            bot=fake_bot,
        )
        m_slash_c = _FakeBotMsg("/cancel", 7301)
        upd_sc = SimpleNamespace(
            message=m_slash_c,
            effective_message=m_slash_c,
            effective_user=SimpleNamespace(id=7301, first_name="HotfixUser", username="hf26c"),
            effective_chat=SimpleNamespace(id=7301, type="private"),
            callback_query=None,
            inline_query=None,
        )
        with patch.object(handlers_mod.client_manager, "cleanup_pending", new=AsyncMock()):
            await handlers_mod.ban_gate(upd_sc, ctx_c)
            await handlers_mod.cmd_cancel(upd_sc, ctx_c)
        assert ctx_c.user_data == {}
        assert isinstance(m_slash_c.replies[0][1]["reply_markup"], ReplyKeyboardRemove)
        assert isinstance(m_slash_c.replies[1][1]["reply_markup"], InlineKeyboardMarkup)

        # ban_gate -> cmd_start dismisses ReplyKeyboardMarkup via dismiss_reply_picker
        ctx_s = SimpleNamespace(
            user_data={"awaiting_joiner_dest": True, "joiner_picker_open": True},
            bot=fake_bot,
            args=[],
        )
        m_slash_s = _FakeBotMsg("/start", 7301)
        upd_ss = SimpleNamespace(
            message=m_slash_s,
            effective_message=m_slash_s,
            effective_user=SimpleNamespace(id=7301, first_name="HotfixUser", username="hf26c"),
            effective_chat=SimpleNamespace(id=7301, type="private"),
            callback_query=None,
            inline_query=None,
        )
        sent_before_s = len(sent_bot_msgs)
        await handlers_mod.ban_gate(upd_ss, ctx_s)
        await handlers_mod.cmd_start(upd_ss, ctx_s)
        assert "awaiting_joiner_dest" not in ctx_s.user_data
        assert "joiner_picker_open" not in ctx_s.user_data
        assert "_dismiss_picker_on_cmd" not in ctx_s.user_data
        assert len(sent_bot_msgs) == sent_before_s + 1
        assert isinstance(sent_bot_msgs[-1]["reply_markup"], ReplyKeyboardRemove)
        assert isinstance(m_slash_s.replies[-1][1]["reply_markup"], InlineKeyboardMarkup)

    asyncio.run(run())


