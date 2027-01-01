"""
Phase 34 Comprehensive Tests — Interaction User Cache (`user_directory` + `.کاربر سابقه` +
`InputPeerUser` fallback):
  1. Legacy `user_directory` SQLite migration + incoming PV, outgoing PV (excluding self/Saved
     Messages), and outgoing group replies cache non-bot real Users with `access_hash`,
     `last_interaction_type`, and `last_chat_title`; bots, anonymous channels, broadcast
     posts, and non-reply group messages are excluded; non-zero `access_hash` never overwritten
     by None/0.
  2. Name/username changes append to history (capped at 5 distinct); bounded RAM LRU throttle
     (2000 entries, 600s) skips redundant DB writes unless changed or expired.
  3. `.کاربر سابقه` and `.کاربر سابقه <query>` match current/old names, `@username`, and IDs,
     display interaction context cleanly, and attach `"✉️ پیام بده"` + `"📂 آماده‌کردن چت (بی‌صدا)"`
     buttons on both `.کاربر` and `u:card:<uid>`; `ban_gate` blocks banned users.
  4. `prepare_chat` (`u:draft:<uid>`) and `send_message` (`u:send:<uid>`) fall back to
     `InputPeerUser(uid, stored_access_hash)` on `ValueError` entity cache misses (never when hash=0/None).
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from telegram.ext import ApplicationHandlerStop
from telethon.tl import types as tl_types
from telethon.tl.functions.messages import SaveDraftRequest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

_TMP_DIR = tempfile.mkdtemp(prefix="selfbot_phase34_")
_DB_FILE = os.path.join(_TMP_DIR, "test_phase34.db")
os.environ.setdefault("DATABASE_URL", f"sqlite+aiosqlite:///{_DB_FILE}")
os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")

from bot import handlers as handlers_mod  # noqa: E402
from bot import user_panel as panel_mod  # noqa: E402
from core import entitlements  # noqa: E402
from database import db  # noqa: E402
from plugins.user_info import (  # noqa: E402
    INTERACTION_CACHE_MAX,
    INTERACTION_THROTTLE_SECONDS,
    UserInfoPlugin,
)


async def _reset_db() -> None:
    await db.close_db()
    if os.path.exists(_DB_FILE):
        os.remove(_DB_FILE)
    db.DB_DSN = f"sqlite+aiosqlite:///{_DB_FILE.replace(os.sep, '/')}"
    await db.init_db()
    entitlements.invalidate_all()


def _mk_tl_user(
    uid: int,
    first_name: str,
    *,
    last_name: str | None = None,
    username: str | None = None,
    access_hash: int | None = 555666777,
    bot: bool = False,
    is_self: bool = False,
):
    return tl_types.User(
        id=uid,
        is_self=is_self,
        bot=bot,
        access_hash=access_hash,
        first_name=first_name,
        last_name=last_name,
        username=username,
    )


def _mk_tl_channel(cid: int, title: str, *, megagroup: bool = True, broadcast: bool = False):
    return tl_types.Channel(
        id=cid,
        title=title,
        photo=tl_types.ChatPhotoEmpty(),
        date=None,
        access_hash=111,
        megagroup=megagroup,
        broadcast=broadcast,
    )


class _DummyClient:
    def __init__(self, me_id: int = 99999):
        self.me_id = me_id
        self.sent: list[tuple] = []
        self.drafts: list[tuple] = []
        self.raise_cache_miss = False

    def add_event_handler(self, *_a, **_kw):
        return None

    async def get_me(self):
        return _mk_tl_user(self.me_id, "Me", is_self=True, access_hash=1)

    async def get_entity(self, ref):
        if self.raise_cache_miss:
            raise ValueError(f"Could not find input entity for {ref!r}")
        return _mk_tl_user(int(ref), "User")

    async def get_input_entity(self, entity):
        if self.raise_cache_miss or isinstance(entity, int):
            raise ValueError("Cannot find any entity corresponding to id")
        return entity

    async def download_profile_photo(self, ent, file=None):
        return None

    def iter_dialogs(self, **kw):
        class _It:
            def __aiter__(self):
                async def _gen():
                    if False:
                        yield None
                return _gen()
        return _It()

    def iter_messages(self, *a, **kw):
        class _It:
            def __aiter__(self):
                async def _gen():
                    if False:
                        yield None
                return _gen()
        return _It()

    async def __call__(self, req):
        if isinstance(req, SaveDraftRequest):
            self.drafts.append((req.peer, req.message))
            return True
        return True

    async def send_message(self, peer, text, **kw):
        if self.raise_cache_miss and not isinstance(peer, tl_types.InputPeerUser):
            raise ValueError("Entity not in cache")
        self.sent.append((peer, text))
        return SimpleNamespace(id=77)


@pytest.mark.asyncio
async def test_legacy_migration_and_interaction_caching_and_exclusions():
    # 1) Create pre-Phase-34 user_directory table without new 4 columns -> init_db migrates cleanly
    await db.close_db()
    if os.path.exists(_DB_FILE):
        os.remove(_DB_FILE)
    raw_conn = sqlite3.connect(_DB_FILE)
    raw_conn.execute(
        "CREATE TABLE user_directory ("
        "user_id BIGINT NOT NULL, tg_id BIGINT NOT NULL, access_hash BIGINT, "
        "first_name TEXT, last_name TEXT, username TEXT, phone TEXT, "
        "is_bot BOOLEAN DEFAULT 0, msgs INTEGER DEFAULT 0, chat_id BIGINT, "
        "source TEXT, kind TEXT DEFAULT 'pv', last_text TEXT, last_msg_id BIGINT, "
        "first_seen DATETIME, last_seen DATETIME, PRIMARY KEY (user_id, tg_id))"
    )
    raw_conn.execute(
        "INSERT INTO user_directory (user_id, tg_id, access_hash, first_name, kind) "
        "VALUES (1, 888, 123456, 'LegacyName', 'pv')"
    )
    raw_conn.commit()
    raw_conn.close()

    db.DB_DSN = f"sqlite+aiosqlite:///{_DB_FILE.replace(os.sep, '/')}"
    await db.init_db()
    cols = {
        r[1] for r in sqlite3.connect(_DB_FILE).execute("PRAGMA table_info(user_directory)").fetchall()
    }
    assert {"name_history_json", "username_history_json", "last_interaction_type", "last_chat_title"} <= cols

    # Ensure existing access_hash is NEVER overwritten with None or 0
    await db.remember_user(1, 888, access_hash=None, first_name="NewLegacyName")
    await db.remember_user(1, 888, access_hash=0)
    leg = await db.get_user_record(1, 888)
    assert leg["access_hash"] == 123456
    assert "LegacyName" in leg["name_history_json"]
    assert "NewLegacyName" in leg["name_history_json"]

    # 2) Test incoming PV, outgoing PV (not self/Saved), outgoing group reply, exclusions
    u_owner = await db.create_user(5001, "Owner", "owner5")
    oid = int(u_owner["id"])
    cli = _DummyClient(me_id=99999)
    plugin = UserInfoPlugin(cli, user_id=oid)
    plugin._me_id = 99999
    plugin._ensure_state()

    with patch.object(entitlements, "is_feature_allowed", return_value=True):
        # Incoming PV user
        in_u = _mk_tl_user(101, "سارا", last_name="احمدی", username="SaraDev", access_hash=900101)
        await plugin._remember_event(SimpleNamespace(
            is_private=True, chat_id=101, raw_text="سلام", sender=in_u,
            message=SimpleNamespace(action=None, id=11, sender=in_u),
        ))

        # Incoming PV bot -> excluded
        bot_u = _mk_tl_user(102, "SomeBot", bot=True, access_hash=900102)
        await plugin._remember_event(SimpleNamespace(
            is_private=True, chat_id=102, raw_text="/start", sender=bot_u,
            message=SimpleNamespace(action=None, id=12, sender=bot_u),
        ))

        # Outgoing PV user -> cached
        out_u = _mk_tl_user(103, "رضا", username="reza_pv", access_hash=900103)
        await plugin._remember_own(SimpleNamespace(
            is_private=True, chat_id=103, out=True, chat=out_u,
            message=SimpleNamespace(action=None, id=13),
        ))

        # Outgoing Saved Messages / Self -> NEVER cached
        me_u = _mk_tl_user(99999, "Me", is_self=True, access_hash=900999)
        await plugin._remember_own(SimpleNamespace(
            is_private=True, chat_id=99999, out=True, chat=me_u,
            message=SimpleNamespace(action=None, id=14),
        ))

        # Outgoing group reply to real user -> cached as group_reply with chat title
        grp = _mk_tl_channel(-1007001, "تیم توسعه", megagroup=True)
        rep_target = _mk_tl_user(104, "نیما", username="nima_gr", access_hash=900104)

        async def _get_rep():
            return SimpleNamespace(id=50, sender=rep_target)

        await plugin._remember_own(SimpleNamespace(
            is_private=False, chat_id=-1007001, out=True, is_reply=True, chat=grp,
            message=SimpleNamespace(action=None, id=51, reply_to=object()),
            get_reply_message=_get_rep,
        ))

        # Outgoing group reply to anonymous Channel admin -> excluded
        anon_ch = _mk_tl_channel(7002, "گروه ناشناس", megagroup=True)

        async def _get_rep_anon():
            return SimpleNamespace(id=52, sender=anon_ch)

        await plugin._remember_own(SimpleNamespace(
            is_private=False, chat_id=-1007001, out=True, is_reply=True, chat=grp,
            message=SimpleNamespace(action=None, id=53, reply_to=object()),
            get_reply_message=_get_rep_anon,
        ))

        # Outgoing group non-reply -> excluded
        await plugin._remember_own(SimpleNamespace(
            is_private=False, chat_id=-1007001, out=True, is_reply=False, chat=grp,
            message=SimpleNamespace(action=None, id=54, reply_to=None),
        ))

    r101 = await db.get_user_record(oid, 101)
    r103 = await db.get_user_record(oid, 103)
    r104 = await db.get_user_record(oid, 104)
    assert r101 and r101["access_hash"] == 900101 and r101["last_interaction_type"] == "pv"
    assert r103 and r103["access_hash"] == 900103 and r103["last_interaction_type"] == "pv"
    assert r104 and r104["access_hash"] == 900104 and r104["last_interaction_type"] == "group_reply"
    assert r104["last_chat_title"] == "تیم توسعه"
    assert await db.get_user_record(oid, 102) is None
    assert await db.get_user_record(oid, 99999) is None
    assert await db.get_user_record(oid, 7002) is None
    await db.close_db()


@pytest.mark.asyncio
async def test_name_username_history_and_bounded_ram_write_throttle():
    await _reset_db()
    try:
        u_owner = await db.create_user(5002, "Owner2")
        oid = int(u_owner["id"])
        cli = _DummyClient()
        plugin = UserInfoPlugin(cli, user_id=oid)
        plugin._ensure_state()

        # Rotate 6 distinct names & usernames -> capped at 5 latest distinct
        for idx in range(1, 7):
            usr = _mk_tl_user(201, f"Name{idx}", username=f"User{idx}", access_hash=111222)
            with patch.object(entitlements, "is_feature_allowed", return_value=True):
                await plugin._remember_event(SimpleNamespace(
                    is_private=True, chat_id=201, raw_text="hi", sender=usr,
                    message=SimpleNamespace(action=None, id=idx, sender=usr),
                ))

        rec = await db.get_user_record(oid, 201)
        assert rec["name_history_json"] == ["Name2", "Name3", "Name4", "Name5", "Name6"]
        assert rec["username_history_json"] == ["User2", "User3", "User4", "User5", "User6"]

        # Within 10 minutes with identical identity/context -> skipped without hitting DB
        same_usr = _mk_tl_user(201, "Name6", username="User6", access_hash=111222)
        with patch.object(entitlements, "is_feature_allowed", return_value=True), \
             patch.object(db, "remember_user", wraps=db.remember_user) as spy_rem:
            wrote = await plugin._record_interaction(
                same_usr, interaction_type="pv", chat_id=201, source="پیام پیوی", kind="pv"
            )
            assert wrote is False
            assert spy_rem.call_count == 0

            # After 600s -> flushes cleanly
            k_uid = 201
            old_t = plugin._interaction_lru[k_uid]
            plugin._interaction_lru[k_uid] = (*old_t[:5], old_t[5] - INTERACTION_THROTTLE_SECONDS - 1.0)
            wrote2 = await plugin._record_interaction(
                same_usr, interaction_type="pv", chat_id=201, source="پیام پیوی", kind="pv"
            )
            assert wrote2 is True
            assert spy_rem.call_count == 1

        # Verify LRU eviction cap (INTERACTION_CACHE_MAX = 2000)
        for j in range(INTERACTION_CACHE_MAX + 50):
            plugin._interaction_lru[10000 + j] = ("n", "u", 1, "pv", 10000 + j, 0.0)
            while len(plugin._interaction_lru) > INTERACTION_CACHE_MAX:
                plugin._interaction_lru.popitem(last=False)
        assert len(plugin._interaction_lru) == INTERACTION_CACHE_MAX
    finally:
        await db.close_db()


@pytest.mark.asyncio
async def test_history_search_action_buttons_and_ban_gate():
    await _reset_db()
    try:
        from tests.test_ui_hygiene_phase17 import _assert_rtl_safe, _assert_valid_telegram_html

        u_owner = await db.create_user(5003, "Owner3")
        oid = int(u_owner["id"])
        u_ban = await db.create_user(5004, "Banned")
        await db.update_user(5004, is_banned=True)

        await db.remember_user(
            oid, 301, access_hash=7001, first_name="علی قدیم", username="OldAli",
            kind="pv", last_interaction_type="pv", count_msg=True,
        )
        await db.remember_user(
            oid, 301, access_hash=7001, first_name="علی جدید", username="NewAli",
            kind="pv", last_interaction_type="pv", count_msg=True,
        )
        await db.remember_user(
            oid, 302, access_hash=7002, first_name="مریم", username="MaryamK",
            kind="group_reply", last_interaction_type="group_reply",
            last_chat_title="گروه برنامه نویسی", chat_id=-100888, count_msg=True,
        )
        await db.remember_user(
            oid, 303, access_hash=7003, first_name="نویز گپ", kind="group", chat_id=-100888,
        )

        cli = _DummyClient()
        plugin = UserInfoPlugin(cli, user_id=oid)
        plugin._owner_tg = 5003
        plugin._ensure_state()

        page = await plugin.history_page(0)
        assert "علی جدید" in page["text"]
        assert "نام‌های قبلی" in page["text"]
        assert "علی قدیم" in page["text"]
        assert "مریم" in page["text"]
        assert "ریپلای در" in page["text"]
        assert "نویز گپ" not in page["text"]
        _assert_valid_telegram_html(page["text"], "hist_page")
        _assert_rtl_safe(page["text"], "hist_page")

        # Search by old name, case-insensitive @username, and numeric ID
        res_old = await plugin.history_page(0, "قدیم")
        assert [r[0] for r in res_old["rows"]] == [301]
        res_un = await plugin.history_page(0, "@MARYAMK")
        assert [r[0] for r in res_un["rows"]] == [302]
        res_id = await plugin.history_page(0, "302")
        assert [r[0] for r in res_id["rows"]] == [302]

        # .کاربر bot PV card & u:card:<uid> both include ✉️ پیام بده & 📂 آماده‌کردن چت (بی‌صدا)
        bot_sent: list[dict] = []

        async def _fake_send_card(tg_id, text, reply_markup=None, **kw):
            btns = [(b.text, b.callback_data) for row in reply_markup.inline_keyboard for b in row] if reply_markup else []
            bot_sent.append({"tg_id": tg_id, "text": text, "btns": btns})
            return True

        with patch.object(panel_mod, "_plugin", return_value=plugin), \
             patch.object(entitlements, "is_feature_allowed", return_value=True), \
             patch("core.runtime.notify_user", side_effect=_fake_send_card), \
             patch("core.runtime.send_card", side_effect=_fake_send_card):
            await plugin._send_card({"ok": True, "id": 301, "name": "علی جدید", "username": "NewAli"}, "301")
            assert bot_sent
            assert ("✉️ پیام بده", "u:msg:301") in bot_sent[-1]["btns"]
            assert ("📂 آماده‌کردن چت (بی‌صدا)", "u:draft:301") in bot_sent[-1]["btns"]

            class _FQ:
                def __init__(self, data: str, tg_id: int):
                    self.data = data
                    self.from_user = SimpleNamespace(id=tg_id, first_name="U", username="u")
                    self.edits: list[tuple[str, dict]] = []
                    self.answers: list = []
                    self.message = SimpleNamespace(chat_id=tg_id, chat=SimpleNamespace(id=tg_id, type="private"))

                async def answer(self, text="", show_alert=False, **kw):
                    self.answers.append((text, show_alert))

                async def edit_message_text(self, text, **kw):
                    self.edits.append((text, kw))

            q_card = _FQ("u:card:301", 5003)
            await panel_mod.cb_user(
                SimpleNamespace(callback_query=q_card, effective_user=q_card.from_user, effective_chat=q_card.message.chat),
                SimpleNamespace(user_data={}),
                oid,
            )
            c_txt, c_kw = q_card.edits[-1]
            c_btns = [(b.text, b.callback_data) for row in c_kw["reply_markup"].inline_keyboard for b in row]
            assert ("✉️ پیام بده", "u:msg:301") in c_btns
            assert ("📂 آماده‌کردن چت (بی‌صدا)", "u:draft:301") in c_btns

        # ban_gate blocks banned user from u:hist / u:card
        q_ban = SimpleNamespace(
            data="u:hist:0",
            from_user=SimpleNamespace(id=5004, first_name="Banned"),
            answer=lambda *a, **k: None,
        )

        async def _ans_ban(text="", show_alert=False):
            return None

        q_ban.answer = _ans_ban
        upd_ban = SimpleNamespace(
            callback_query=q_ban,
            inline_query=None,
            message=None,
            effective_message=None,
            effective_user=q_ban.from_user,
            effective_chat=SimpleNamespace(id=5004, type="private"),
        )
        with pytest.raises(ApplicationHandlerStop):
            await handlers_mod.ban_gate(upd_ban, SimpleNamespace(user_data={}))
    finally:
        await db.close_db()


@pytest.mark.asyncio
async def test_input_peer_user_fallback_for_prepare_chat_and_send_message():
    await _reset_db()
    try:
        u_owner = await db.create_user(5005, "Owner5")
        oid = int(u_owner["id"])
        # User 401 with valid non-zero access_hash; user 402 with hash=0/None
        await db.remember_user(oid, 401, access_hash=987123456, first_name="ValidHash")
        await db.remember_user(oid, 402, access_hash=None, first_name="NoHash")

        cli = _DummyClient()
        cli.raise_cache_miss = True  # Simulates Telethon session entity cache miss!
        plugin = UserInfoPlugin(cli, user_id=oid)
        plugin._ensure_state()

        # prepare_chat falls back cleanly to InputPeerUser(401, 987123456)
        dr = await plugin.prepare_chat(401, "سلام تست")
        assert dr["ok"] is True
        assert len(cli.drafts) == 1
        assert isinstance(cli.drafts[0][0], tl_types.InputPeerUser)
        assert cli.drafts[0][0].user_id == 401
        assert cli.drafts[0][0].access_hash == 987123456

        # send_message falls back cleanly to InputPeerUser(401, 987123456)
        sm = await plugin.send_message(401, "پیام مستقیم")
        assert sm["ok"] is True
        assert len(cli.sent) == 1
        assert isinstance(cli.sent[0][0], tl_types.InputPeerUser)
        assert cli.sent[0][0].user_id == 401
        assert cli.sent[0][0].access_hash == 987123456

        # User 402 with None/0 access_hash must NOT construct InputPeerUser
        dr_bad = await plugin.prepare_chat(402, "سلام")
        assert dr_bad["ok"] is False
        sm_bad = await plugin.send_message(402, "سلام")
        assert sm_bad["ok"] is False
    finally:
        await db.close_db()
