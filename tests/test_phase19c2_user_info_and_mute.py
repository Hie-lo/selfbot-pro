"""
تست‌های جامع Phase 19C-2:
  1. `.کاربر` با ریپلای در گروه و پی‌وی + پشتیبانی فوروارد در Saved Messages + استثنای تحویل درجا در Saved Messages
  2. رجیستری `mute_user` (قفل سکه‌ای ۴۵۰ در سطح ۲+، پنهان برای سطح ۱، قابل خرید در `up:shop`، سید تازه + مایگریشن idempotent)
  3. `.سکوت` / `.سکوت حذف` / `.سکوت لیست` E2E:
     - تحویل بی‌صدا به پی‌وی ربات
     - سکوت پی‌وی (ریپلای، خالی در پی‌وی، @یوزرنیم، عدد فارسی، `.سکوت @bob` از Saved Messages)
     - کش O(1) بدون کوئری اضافه در پیام‌های عادی
     - پیش‌بررسی سخت‌گیرانه دسترسی ادمین در گروه قبل از هر نوشتن DB یا حذف پیام
     - تفکیک کامل هر چت (گروه A vs گروه B vs پی‌وی) + لغو خودکار روی ChatAdminRequiredError
     - جلوگیری از سکوت خود/ربات + بهداشت Phase 17 HTML و RTL BiDi
"""

from __future__ import annotations

import asyncio
import os
import re
import sqlite3
import sys
import tempfile
import unicodedata
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from telethon.errors import ChatAdminRequiredError

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

for _k, _v in (
    ("BOT_TOKEN", "1:x"),
    ("ADMIN_TELEGRAM_ID", "42"),
    ("TELEGRAM_API_ID", "1"),
    ("TELEGRAM_API_HASH", "x"),
    ("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A="),
):
    os.environ.setdefault(_k, _v)

from bot import help_content as H  # noqa: E402
from bot import user_profile as up_mod  # noqa: E402
from core import economy_config as eco, entitlements as ent, loyalty, runtime  # noqa: E402
from core.feature_registry import FEATURES, get_feature  # noqa: E402
from database import db  # noqa: E402
from database.models import SystemSetting  # noqa: E402
from plugins.base import _reset_entitlement_warning_state  # noqa: E402
from plugins.mute_user import MuteUserPlugin  # noqa: E402
from plugins.user_info import UserInfoPlugin  # noqa: E402


class _TagBalance(HTMLParser):
    _ALLOWED = {"b", "strong", "i", "em", "u", "ins", "s", "strike", "del", "span", "tg-spoiler", "a", "code", "pre", "blockquote"}

    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.stack: list[str] = []
        self.errs: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag not in self._ALLOWED:
            self.errs.append(f"disallowed<{tag}>")
        self.stack.append(tag)

    def handle_endtag(self, tag):
        if not self.stack or self.stack[-1] != tag:
            self.errs.append(f"mismatch</{tag}>")
        elif self.stack:
            self.stack.pop()


def _line_bidi_dir(line: str) -> str | None:
    for ch in line:
        bd = unicodedata.bidirectional(ch)
        if bd in ("L", "R", "AL"):
            return bd
    return None


def _assert_html_rtl_clean(text: str, label: str = "") -> None:
    low = text.lower()
    for bad in ("<br", "</br", "<p>", "</p>", "<div", "<ul", "<li", "<hr", "&nbsp;", "&mdash;"):
        assert bad not in low, f"[{label}] bad HTML tag {bad}"
    for em in ("ℹ️", "ℹ", "🆔", "🆘", "🆓", "🅰️", "🅰"):
        assert em not in text, f"[{label}] banned BiDi-L emoji {em}"
    p = _TagBalance()
    p.feed(text)
    assert not p.errs and not p.stack, f"[{label}] unbalanced HTML {p.errs} stack={p.stack}"
    for idx, ln in enumerate(text.splitlines(), start=1):
        clean_ln = re.sub(r"<[^>]+>", "", ln).strip()
        if not clean_ln:
            continue
        assert _line_bidi_dir(clean_ln) != "L", f"[{label}] line {idx} LTR flip: {clean_ln!r}"


class _FakeBot:
    def __init__(self, bot_id: int = 888000, username: str = "selfer_pro_bot"):
        self.id = bot_id
        self.username = username
        self.sent: list[dict] = []
        self.photos: list[dict] = []

    async def send_message(self, chat_id: int, text: str, **kwargs):
        self.sent.append({"chat_id": chat_id, "text": text, **kwargs})
        return SimpleNamespace(message_id=100 + len(self.sent))

    async def send_photo(self, chat_id: int, photo, caption: str = "", **kwargs):
        self.photos.append({"chat_id": chat_id, "photo": photo, "caption": caption, **kwargs})
        return SimpleNamespace(message_id=200 + len(self.photos))


class _FakeTelethonClient:
    def __init__(self, me_id: int = 1001):
        self.me_id = me_id
        self.handlers: list[tuple] = []
        self.sent_msgs: list[dict] = []
        self.sent_files: list[dict] = []
        self.deleted_msgs: list[tuple[int, list[int], bool]] = []
        self.entities: dict[object, object] = {}
        self.permissions: dict[int, object] = {}
        self.perms_raise: set[int] = set()
        self.delete_raises: dict[int, Exception] = {}
        self.inline_queries: list[tuple] = []

    def add_event_handler(self, fn, ev):
        self.handlers.append((fn, ev))

    def remove_event_handler(self, fn, ev):
        pass

    async def get_me(self):
        return SimpleNamespace(id=self.me_id, username="owner_u", first_name="Owner")

    async def get_input_entity(self, ent_obj):
        return ent_obj

    async def get_entity(self, target):
        key = str(target).lstrip("@") if isinstance(target, str) else target
        if key in self.entities:
            return self.entities[key]
        if target in self.entities:
            return self.entities[target]
        raise ValueError(f"Cannot find entity {target}")

    async def get_permissions(self, chat_id: int, who="me"):
        if chat_id in self.perms_raise:
            raise RuntimeError("CHAT_ADMIN_REQUIRED")
        return self.permissions.get(chat_id)

    async def inline_query(self, peer, query: str, entity=None):
        self.inline_queries.append((peer, query, entity))
        raise RuntimeError("inline disabled in unit test")

    async def send_message(self, peer, text: str, **kwargs):
        self.sent_msgs.append({"peer": peer, "text": text, **kwargs})
        return SimpleNamespace(message_id=300 + len(self.sent_msgs))

    async def send_file(self, peer, file_obj, **kwargs):
        self.sent_files.append({"peer": peer, "file": file_obj, **kwargs})
        return SimpleNamespace(message_id=400 + len(self.sent_files))

    async def delete_messages(self, chat_id: int, msg_ids: list[int], revoke: bool = True):
        if chat_id in self.delete_raises:
            raise self.delete_raises[chat_id]
        self.deleted_msgs.append((chat_id, list(msg_ids), revoke))

    async def download_profile_photo(self, ent_obj, file=None):
        if file is not None:
            file.write(b"\x89PNG-fake")
        return b"\x89PNG-fake"

    async def __call__(self, req):
        return SimpleNamespace(dialogs=[], users=[], chats=[], full_user=None)


class _FakeCmdEvent:
    def __init__(
        self,
        raw_text: str,
        *,
        chat_id: int,
        pattern: str,
        is_private: bool = False,
        reply_msg=None,
        chat_obj=None,
    ):
        self.raw_text = raw_text
        self.text = raw_text
        self.out = True
        self.chat_id = chat_id
        self.is_private = is_private
        self.is_reply = reply_msg is not None
        self._reply_msg = reply_msg
        self._chat_obj = chat_obj
        self.pattern_match = re.match(pattern, raw_text)
        self.deleted = False
        self.edits: list[tuple[str, dict]] = []
        self.replies: list[tuple[str, dict]] = []
        self.id = 55

    async def get_reply_message(self):
        return self._reply_msg

    async def get_chat(self):
        return self._chat_obj

    async def delete(self):
        self.deleted = True

    async def edit(self, text: str, **kwargs):
        self.edits.append((text, kwargs))
        return self

    async def reply(self, text: str, **kwargs):
        self.replies.append((text, kwargs))
        return self


@pytest.fixture
def _isolated_db(monkeypatch):
    old_dsn = db.DB_DSN
    old_bot = runtime.bot
    old_uname = runtime.bot_username
    tmpdir = tempfile.TemporaryDirectory(prefix="p19c2_")
    db_file = Path(tmpdir.name) / "test_19c2.db"
    db.DB_DSN = f"sqlite+aiosqlite:///{db_file.as_posix()}"

    async def _setup():
        _reset_entitlement_warning_state()
        await db.close_db()
        await db.init_db()
        ent.invalidate_all()

    asyncio.run(_setup())
    yield db_file
    _reset_entitlement_warning_state()
    asyncio.run(db.close_db())
    db.DB_DSN = old_dsn
    runtime.bot = old_bot
    runtime.bot_username = old_uname
    ent.invalidate_all()
    tmpdir.cleanup()


def test_user_info_reply_forwarded_and_saved_messages(_isolated_db):
    async def run():
        owner = await db.create_user(1001, "Owner", "owner")
        await db.update_user(1001, tier_slug="vip")
        ent.invalidate_all()
        bot = _FakeBot()
        runtime.bot = bot
        runtime.bot_username = "selfer_pro_bot"

        client = _FakeTelethonClient(me_id=1001)
        bob = SimpleNamespace(
            id=2002, first_name="باب", last_name="رضایی", username="bob",
            bot=False, verified=False, premium=False, scam=False, fake=False, status=None,
        )
        carol = SimpleNamespace(
            id=3003, first_name="کارول", last_name="", username="carol",
            bot=False, verified=False, premium=False, scam=False, fake=False, status=None,
        )
        client.entities[2002] = bob
        client.entities["2002"] = bob
        client.entities[3003] = carol
        client.entities["3003"] = carol

        plugin = UserInfoPlugin(client, owner["id"])
        await plugin.start()

        # 1) Bare `.کاربر` reply in Group -> deletes command silently, sends card ONLY to Bot PV
        rep_grp = SimpleNamespace(sender_id=2002, fwd_from=None)
        ev_grp = _FakeCmdEvent(".کاربر", chat_id=-100555, pattern=r"^\.(کاربر|مالک)(?:\s.*)?$", reply_msg=rep_grp)
        await plugin._on_command(ev_grp)
        assert ev_grp.deleted is True
        assert ev_grp.edits == [] and ev_grp.replies == []
        assert client.sent_msgs == [] and client.sent_files == []
        assert len(bot.photos) == 1 and bot.photos[0]["chat_id"] == 1001
        assert bot.photos[0].get("reply_markup") is not None

        # 2) Bare `.کاربر` in Saved Messages replying to forwarded msg -> sends card directly in Saved Messages (no inline kb)
        bot.photos.clear()
        bot.sent.clear()
        fwd_rep = SimpleNamespace(
            sender_id=1001,
            fwd_from=SimpleNamespace(from_id=SimpleNamespace(user_id=3003)),
        )
        ev_saved_fwd = _FakeCmdEvent(
            ".کاربر",
            chat_id=1001,
            pattern=r"^\.(کاربر|مالک)(?:\s.*)?$",
            is_private=True,
            reply_msg=fwd_rep,
        )
        await plugin._on_command(ev_saved_fwd)
        assert ev_saved_fwd.deleted is True
        assert bot.photos == [] and bot.sent == []  # NO Bot PV jump from Saved Messages!
        assert len(client.sent_files) == 1 and client.sent_files[0]["peer"] == "me"
        assert "کارول" in client.sent_files[0]["caption"]
        assert "reply_markup" not in client.sent_files[0]

        # 3) Hidden forward privacy in Saved Messages -> clean Persian explanation in Saved Messages
        client.sent_msgs.clear()
        hidden_rep = SimpleNamespace(sender_id=1001, fwd_from=SimpleNamespace(from_id=None))
        ev_hidden = _FakeCmdEvent(
            ".کاربر",
            chat_id=1001,
            pattern=r"^\.(کاربر|مالک)(?:\s.*)?$",
            is_private=True,
            reply_msg=hidden_rep,
        )
        await plugin._on_command(ev_hidden)
        assert len(client.sent_msgs) == 1 and client.sent_msgs[0]["peer"] == "me"
        assert "حریم خصوصی" in client.sent_msgs[0]["text"]

        # 4) Bare `.کاربر` in another PV -> targets PV peer, delivers to Bot PV
        plugin._last_ok.clear()
        ev_pv = _FakeCmdEvent(".کاربر", chat_id=2002, pattern=r"^\.(کاربر|مالک)(?:\s.*)?$", is_private=True)
        await plugin._on_command(ev_pv)
        assert len(bot.photos) == 1 and "باب رضایی" in bot.photos[0]["caption"]

    asyncio.run(run())


def test_mute_user_registry_shop_and_idempotent_migration(_isolated_db):
    assert len(H.SECTIONS["commands"]["text"]) < 4000
    meta = get_feature("mute_user")
    assert meta is not None and len(meta.key) <= 16 and meta.min_default_tier_order == 2
    assert eco.DEFAULT_FEATURE_POINT_LOCKS["mute_user"] == 450

    async def run():
        # Fresh DB checks
        u1 = await db.create_user(7001, "L1", "l1")
        u2 = await db.create_user(7002, "L2", "l2")
        await db.update_user(7002, tier_slug="active")
        await loyalty.adjust_user_loyalty_points(u2["id"], 1000)

        d1 = await ent.get_feature_resolution_detail(u1["id"], "mute_user")
        assert d1["allowed"] is False and d1["source"] == "tier"
        shop1 = {x["feature_key"] for x in await ent.list_purchasable_features(u1["id"])}
        assert "mute_user" not in shop1  # L1 never sees L2 feature!

        d2 = await ent.get_feature_resolution_detail(u2["id"], "mute_user")
        assert d2["allowed"] is False and d2["source"] == "point_locked"
        shop2 = {x["feature_key"]: x["unlock_point_cost"] for x in await ent.list_purchasable_features(u2["id"])}
        assert shop2.get("mute_user") == 450

        res_buy = await loyalty.purchase_locked_feature(u2["id"], "mute_user")
        assert res_buy.get("remaining_points") == 550
        assert await ent.is_feature_allowed(u2["id"], "mute_user") is True

        # Idempotent migration on pre-19c2 DB (missing mute_user flag/tier key + flag cleared)
        await db.close_db()
        con = sqlite3.connect(_isolated_db)
        con.execute("DELETE FROM global_feature_flags WHERE feature_key = 'mute_user'")
        con.execute("DELETE FROM system_settings WHERE key = 'migration_v10_mute_user'")
        con.commit()
        con.close()

        await db.init_db()
        await db.init_db()
        flags = await db.list_global_feature_flags_full()
        assert flags["mute_user"]["is_point_locked"] is True and flags["mute_user"]["unlock_point_cost"] == 450
        tiers = await db.list_tiers()
        by_order = {int(t["sort_order"]): t["features"] for t in tiers}
        assert by_order[1]["mute_user"] is False
        assert all(by_order[o]["mute_user"] is True for o in range(2, 7))
        async with db.get_session_factory()() as s:
            m = await s.get(SystemSetting, "migration_v10_mute_user")
            assert m is not None and m.value == "1"

    asyncio.run(run())


def test_mute_user_plugin_e2e_pv_group_precheck_ram_and_autounmute(_isolated_db, monkeypatch):
    async def run():
        owner = await db.create_user(8001, "Owner", "owner")
        uid = owner["id"]
        await db.update_user(8001, tier_slug="vip")
        await db.set_global_feature_point_lock("mute_user", False, 0)
        ent.invalidate_all()

        bot = _FakeBot(bot_id=888000, username="selfer_pro_bot")
        runtime.bot = bot
        runtime.bot_username = "selfer_pro_bot"

        client = _FakeTelethonClient(me_id=8001)
        bob = SimpleNamespace(id=12345, first_name="باب", last_name="", username="bob")
        alice = SimpleNamespace(id=23456, first_name="آلیس", last_name="", username="alice")
        bot_peer = SimpleNamespace(id=888000, first_name="XpBot", last_name="", username="selfer_pro_bot")
        client.entities.update({
            "bob": bob, 12345: bob,
            "alice": alice, 23456: alice,
            "selfer_pro_bot": bot_peer, 888000: bot_peer,
        })

        plugin = MuteUserPlugin(client, uid)
        await plugin.start()

        # 1) Locked user warning path when denied
        await db.set_global_feature_point_lock("mute_user", True, 450)
        ev_locked = _FakeCmdEvent(".سکوت @bob", chat_id=12345, pattern=r"^\.سکوت(?:\s+([\s\S]+))?$", is_private=True)
        await plugin._on_command(ev_locked)
        assert len(client.inline_queries) == 1 and client.inline_queries[0][1] == "lock:mute_user"

        # Unlock for active testing
        await db.set_global_feature_point_lock("mute_user", False, 0)
        ent.invalidate_all()
        _reset_entitlement_warning_state()

        # 2) Self-mute & Bot-mute rejected cleanly
        ev_self = _FakeCmdEvent(".سکوت 8001", chat_id=8001, pattern=r"^\.سکوت(?:\s+([\s\S]+))?$", is_private=True)
        client.entities[8001] = await client.get_me()
        await plugin._on_command(ev_self)
        assert "نمی‌توانی خودت" in ev_self.edits[-1][0]

        ev_bot = _FakeCmdEvent(".سکوت @selfer_pro_bot", chat_id=8001, pattern=r"^\.سکوت(?:\s+([\s\S]+))?$", is_private=True)
        await plugin._on_command(ev_bot)
        assert "ربات مدیریت" in ev_bot.edits[-1][0]

        # 3) PV mute from Saved Messages `.سکوت @bob` -> mute_chat_id == 12345
        bot.sent.clear()
        ev_saved_bob = _FakeCmdEvent(".سکوت @bob", chat_id=8001, pattern=r"^\.سکوت(?:\s+([\s\S]+))?$", is_private=True)
        await plugin._on_command(ev_saved_bob)
        assert (12345, 12345) in plugin._muted_pairs
        assert "سکوت فعال شد" in ev_saved_bob.edits[-1][0]
        _assert_html_rtl_clean(ev_saved_bob.edits[-1][0], "saved_mute_bob")

        # Count DB list_muted_users calls during incoming traffic (MUST stay ZERO after lazy load!)
        db_list_calls = 0
        orig_list = db.list_muted_users

        async def _counted_list(*a, **kw):
            nonlocal db_list_calls
            db_list_calls += 1
            return await orig_list(*a, **kw)

        monkeypatch.setattr(db, "list_muted_users", _counted_list)

        # Incoming from muted user bob in PV -> deleted with revoke=True
        await plugin._on_incoming(SimpleNamespace(chat_id=12345, sender_id=12345, id=901))
        # Normal message from alice in PV -> ignored with ZERO DB queries & ZERO delete calls
        await plugin._on_incoming(SimpleNamespace(chat_id=23456, sender_id=23456, id=902))
        assert db_list_calls == 0
        assert client.deleted_msgs == [(12345, [901], True)]

        # Bare `.سکوت` in Alice's PV -> mutes Alice privately, confirms via Bot PV
        bot.sent.clear()
        ev_pv_alice = _FakeCmdEvent(
            ".سکوت",
            chat_id=23456,
            pattern=r"^\.سکوت(?:\s+([\s\S]+))?$",
            is_private=True,
            chat_obj=alice,
        )
        await plugin._on_command(ev_pv_alice)
        assert ev_pv_alice.deleted is True
        assert (23456, 23456) in plugin._muted_pairs
        assert len(bot.sent) == 1 and bot.sent[0]["chat_id"] == 8001
        _assert_html_rtl_clean(bot.sent[0]["text"], "pv_mute_alice_bot")

        # Persian digits `.سکوت حذف ۱۲۳۴۵` in Bob PV -> unmutes Bob
        ev_unmute_bob = _FakeCmdEvent(".سکوت حذف ۱۲۳۴۵", chat_id=12345, pattern=r"^\.سکوت(?:\s+([\s\S]+))?$", is_private=True)
        await plugin._on_command(ev_unmute_bob)
        assert (12345, 12345) not in plugin._muted_pairs

        # 4) Group Admin Pre-Check: Group lacking delete_messages -> ZERO DB writes, private warning
        grp_no_perm = -100777
        client.permissions[grp_no_perm] = SimpleNamespace(is_creator=False, delete_messages=False)
        bot.sent.clear()
        ev_grp_fail = _FakeCmdEvent(
            ".سکوت",
            chat_id=grp_no_perm,
            pattern=r"^\.سکوت(?:\s+([\s\S]+))?$",
            reply_msg=SimpleNamespace(sender_id=12345, fwd_from=None),
            chat_obj=SimpleNamespace(title="گروه عمومی"),
        )
        await plugin._on_command(ev_grp_fail)
        assert ev_grp_fail.deleted is True
        assert (grp_no_perm, 12345) not in plugin._muted_pairs
        assert await orig_list(uid, chat_id=grp_no_perm) == []
        assert len(bot.sent) == 1 and "عدم دسترسی حذف پیام" in bot.sent[0]["text"] and "گروه عمومی" in bot.sent[0]["text"]
        _assert_html_rtl_clean(bot.sent[0]["text"], "grp_no_perm_warn")

        # Also when get_permissions raises -> treated as no permission
        grp_raise_perm = -100778
        client.perms_raise.add(grp_raise_perm)
        bot.sent.clear()
        ev_grp_raise = _FakeCmdEvent(
            ".سکوت",
            chat_id=grp_raise_perm,
            pattern=r"^\.سکوت(?:\s+([\s\S]+))?$",
            reply_msg=SimpleNamespace(sender_id=12345, fwd_from=None),
            chat_obj=SimpleNamespace(title="گروه بسته"),
        )
        await plugin._on_command(ev_grp_raise)
        assert (grp_raise_perm, 12345) not in plugin._muted_pairs
        assert len(bot.sent) == 1 and "عدم دسترسی حذف پیام" in bot.sent[0]["text"]

        # 5) Group A with permission -> mutes ONLY in Group A, NOT Group B or Bob's PV
        grp_a = -100888
        grp_b = -100889
        client.permissions[grp_a] = SimpleNamespace(is_creator=False, delete_messages=True)
        client.deleted_msgs.clear()
        ev_grp_ok = _FakeCmdEvent(
            ".سکوت",
            chat_id=grp_a,
            pattern=r"^\.سکوت(?:\s+([\s\S]+))?$",
            reply_msg=SimpleNamespace(sender_id=12345, fwd_from=None),
            chat_obj=SimpleNamespace(title="گروه الف"),
        )
        await plugin._on_command(ev_grp_ok)
        assert (grp_a, 12345) in plugin._muted_pairs

        # Incoming from 12345 in Group A -> deleted; Group B & PV -> untouched
        await plugin._on_incoming(SimpleNamespace(chat_id=grp_a, sender_id=12345, id=910))
        await plugin._on_incoming(SimpleNamespace(chat_id=grp_b, sender_id=12345, id=911))
        await plugin._on_incoming(SimpleNamespace(chat_id=12345, sender_id=12345, id=912))
        assert client.deleted_msgs == [(grp_a, [910], True)]

        # `.سکوت لیست` in Saved Messages -> lists active mutes privately
        ev_list = _FakeCmdEvent(".سکوت لیست", chat_id=8001, pattern=r"^\.سکوت(?:\s+([\s\S]+))?$", is_private=True)
        await plugin._on_command(ev_list)
        list_txt = ev_list.edits[-1][0]
        assert "گروه الف" in list_txt and "12345" in list_txt
        _assert_html_rtl_clean(list_txt, "mute_list")

        # 6) Runtime permission loss on delete_messages -> auto-unmutes RAM+DB + single private warning
        bot.sent.clear()
        client.delete_raises[grp_a] = ChatAdminRequiredError(None)
        await plugin._on_incoming(SimpleNamespace(chat_id=grp_a, sender_id=12345, id=913))
        assert (grp_a, 12345) not in plugin._muted_pairs
        assert await orig_list(uid, chat_id=grp_a) == []
        assert len(bot.sent) == 1 and "به‌صورت خودکار لغو شد" in bot.sent[0]["text"]
        _assert_html_rtl_clean(bot.sent[0]["text"], "auto_unmute_warn")

        # 2nd message in Group A after auto-unmute triggers ZERO DB or Telegram delete calls
        bot.sent.clear()
        client.delete_raises.pop(grp_a, None)
        client.deleted_msgs.clear()
        await plugin._on_incoming(SimpleNamespace(chat_id=grp_a, sender_id=12345, id=914))
        assert client.deleted_msgs == [] and bot.sent == []

    asyncio.run(run())
