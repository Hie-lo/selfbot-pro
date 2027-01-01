"""
Phase 35 Comprehensive Tests — Public Free Two-Way `.کارت` Challenge:
  1. Core/Always-on free registration (zero VIP/shop gate) + help_content length <= 3600
  2. Invite lifecycle, mode toggle, partner-only accept/decline, max 5 limit, reverse duplicate block, reactivate ended
  3. Bidirectional `.کارت` (owner outgoing + partner incoming without selfbot), strict subcommand routing, dual-selfbot dedupe
  4. Open-panel offender lock (mode-specific warnings), 60s cooldown, 24h/12h/6h strike deadlines, non-negative expired timer, no duplicate panel
  5. Victim-only panel resolution (`keep` vs `forgive`), tug-of-war ticket deduction, 14-day clean streak reset
  6. Media fallback labels (`[عکس]`/`[ویس]`/`[ویدیو]`/`[استیکر]`/`[گیف]`), HTML escaping, `ChatSendInlineForbiddenError` fallback
  7. Inline query priority (`card:` before `inline_whisper_quick`), `ChosenInlineResult` tracking, archive + back button, 30m background refresher (`>= 3h`)
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from telegram import InlineQuery, Update, User as TgUser
from telegram.error import BadRequest
from telethon.errors import ChatSendInlineForbiddenError

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

_TMP_DIR = tempfile.mkdtemp(prefix="selfbot_phase35_")
_DB_FILE = os.path.join(_TMP_DIR, "test_phase35.db")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_FILE}"
os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("DB_NAME", "x")
os.environ.setdefault("DB_USER", "x")
os.environ.setdefault("DB_PASS", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")

from bot import card_challenge_panel as ccp  # noqa: E402
from bot.handlers import register_handlers  # noqa: E402
from bot.help_content import SECTIONS  # noqa: E402
from core import runtime  # noqa: E402
from core.feature_registry import get_feature, list_controllable_features  # noqa: E402
from core.plugin_manager import ALWAYS_ON_PLUGINS  # noqa: E402
from database import db  # noqa: E402
from plugins.card_challenge import (  # noqa: E402
    _PROCESSED_MSG_KEYS,
    CardChallengePlugin,
    extract_replied_preview,
)
from plugins.panel import ALWAYS_ON  # noqa: E402
from telegram.ext import Application  # noqa: E402


async def _fresh_db():
    await db.close_db()
    if os.path.exists(_DB_FILE):
        os.remove(_DB_FILE)
    await db.init_db()


class _FakeBot:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.edits: list[dict] = []
        self.next_mid = 500
        self.fail_not_modified = False

    async def send_message(self, **kwargs):
        self.next_mid += 1
        rec = dict(kwargs)
        rec["message_id"] = self.next_mid
        self.sent.append(rec)
        return SimpleNamespace(message_id=self.next_mid, id=self.next_mid)

    async def edit_message_text(self, **kwargs):
        if self.fail_not_modified:
            raise BadRequest("Message is not modified")
        self.edits.append(dict(kwargs))
        return SimpleNamespace(message_id=kwargs.get("message_id") or 1)


class _FakeInlineResult:
    def __init__(self, clicks: list):
        self._clicks = clicks

    async def click(self, chat_id, **kwargs):
        self._clicks.append({"chat_id": chat_id, **kwargs})
        return SimpleNamespace(id=999)


class _FakeTelethonClient:
    def __init__(self, me_id: int, me_name: str = "Owner") -> None:
        self.me_id = me_id
        self.me_name = me_name
        self.handlers = []
        self.sent_messages: list[dict] = []
        self.inline_queries: list[dict] = []
        self.clicks: list[dict] = []
        self.forbid_inline = False

    def add_event_handler(self, cb, ev):
        self.handlers.append((cb, ev))

    async def get_me(self):
        return SimpleNamespace(id=self.me_id, first_name=self.me_name, last_name="", username=f"u{self.me_id}")

    async def get_input_entity(self, ref):
        return SimpleNamespace(id=888888, username=str(ref))

    async def inline_query(self, peer, query, entity=None):
        self.inline_queries.append({"peer": peer, "query": query, "entity": entity})
        if self.forbid_inline:
            raise ChatSendInlineForbiddenError(request=None)
        return [_FakeInlineResult(self.clicks)]

    async def send_message(self, chat_id, text, **kwargs):
        self.sent_messages.append({"chat_id": chat_id, "text": text, **kwargs})
        return SimpleNamespace(id=777)


class _FakeEvent:
    def __init__(
        self,
        *,
        raw_text: str,
        out: bool,
        chat_id: int = -1001234,
        msg_id: int = 101,
        sender_id: int = 1001,
        sender_name: str = "Sender",
        reply_msg=None,
        is_private: bool = False,
    ) -> None:
        self.raw_text = raw_text
        self.text = raw_text
        self.out = out
        self.chat_id = chat_id
        self.id = msg_id
        self.message = SimpleNamespace(id=msg_id)
        self.sender_id = sender_id
        self._sender = SimpleNamespace(id=sender_id, first_name=sender_name, last_name="", bot=False, deleted=False)
        self._reply = reply_msg
        self.is_reply = reply_msg is not None
        self.is_private = is_private
        self.edits: list[str] = []
        self.replies: list[str] = []
        self.deleted = False

    async def get_reply_message(self):
        return self._reply

    async def get_sender(self):
        return self._sender

    async def get_chat(self):
        return self._sender

    async def edit(self, text, **kwargs):
        self.edits.append(text)

    async def reply(self, text, **kwargs):
        self.replies.append(text)

    async def delete(self):
        self.deleted = True


class _FakeReplyMsg:
    def __init__(
        self,
        *,
        msg_id: int = 55,
        sender_id: int = 2002,
        sender_name: str = "Partner",
        text: str = "",
        photo=None,
        voice=None,
        video=None,
        sticker=None,
        gif=None,
    ) -> None:
        self.id = msg_id
        self.sender_id = sender_id
        self._sender = SimpleNamespace(id=sender_id, first_name=sender_name, last_name="", bot=False, deleted=False)
        self.raw_text = text
        self.message = text
        self.text = text
        self.photo = photo
        self.voice = voice
        self.video = video
        self.video_note = None
        self.sticker = sticker
        self.gif = gif
        self.audio = None
        self.document = None

    async def get_sender(self):
        return self._sender


class _FakeCbQuery:
    def __init__(self, data: str, uid: int, first_name: str = "User") -> None:
        self.data = data
        self.from_user = TgUser(id=uid, first_name=first_name, is_bot=False)
        self.answers: list[tuple[str, bool]] = []
        self.edits: list[dict] = []

    async def answer(self, text: str = "", show_alert: bool = False):
        self.answers.append((text, show_alert))

    async def edit_message_text(self, **kwargs):
        self.edits.append(dict(kwargs))


def test_registration_core_free_and_help_limits():
    assert "card_challenge" in ALWAYS_ON_PLUGINS
    assert "card_challenge" in ALWAYS_ON
    feat = get_feature("card_challenge")
    assert feat is not None and feat.is_core is True
    assert all(f.key != "card_challenge" for f in list_controllable_features())
    assert len(SECTIONS["commands"]["text"]) <= 3600
    assert ".کارت" in SECTIONS["commands"]["text"]


def test_media_preview_labels_and_non_negative_timer():
    assert extract_replied_preview(_FakeReplyMsg(text="سلام خوبی؟", photo=object())) == "[عکس] سلام خوبی؟"
    assert extract_replied_preview(_FakeReplyMsg(voice=object())) == "[ویس]"
    assert extract_replied_preview(_FakeReplyMsg(video=object())) == "[ویدیو]"
    assert extract_replied_preview(_FakeReplyMsg(sticker=object())) == "[استیکر]"
    assert extract_replied_preview(_FakeReplyMsg(gif=object())) == "[گیف]"

    past = datetime.now(timezone.utc) - timedelta(hours=3)
    timer_str, expired = ccp.format_card_remaining_timer(past)
    assert expired is True
    assert "-" not in timer_str
    assert "مهلت تموم شد" in timer_str


@pytest.mark.asyncio
async def test_db_invite_limits_duplicates_strike_tiers_deduct_and_14d_reset():
    await _fresh_db()
    t0 = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)

    # Self invite rejected
    res_self = await db.create_or_reinvite_card_challenge(101, 101, now_utc=t0)
    assert res_self["ok"] is False and res_self["error"] == "self_invite"

    # Max 5 active/pending challenges per owner_id
    cids = []
    for i in range(5):
        r = await db.create_or_reinvite_card_challenge(101, 200 + i, owner_name="علی", partner_name=f"دوست{i}", mode="couple", now_utc=t0)
        assert r["ok"] is True
        cids.append(r["challenge"]["id"])

    r6 = await db.create_or_reinvite_card_challenge(101, 299, now_utc=t0)
    assert r6["ok"] is False and r6["error"] == "max_challenges"

    # Reverse duplicate blocked when (101, 200) is pending or active
    rev = await db.create_or_reinvite_card_challenge(200, 101, now_utc=t0)
    assert rev["ok"] is False and rev["error"] == "reverse_exists"

    # Non-partner cannot accept; partner accepts
    cid = cids[0]
    bad_acc = await db.respond_card_challenge_invite(cid, 999, accept=True)
    assert bad_acc["ok"] is False and bad_acc["error"] == "not_partner"
    ok_acc = await db.respond_card_challenge_invite(cid, 200, accept=True, responder_name="سارا")
    assert ok_acc["ok"] is True and ok_acc["challenge"]["status"] == "active"

    # Strike 1 by Alice (101) -> Bob (200) => 24h deadline
    s1 = await db.apply_card_challenge_strike(cid, 101, 200, note="دیر جواب دادی", replied_text="ببخشید", now_utc=t0)
    assert s1["ok"] is True and s1["action"] == "open_panel" and s1["strike_level"] == 1
    assert s1["deadline"] == t0 + timedelta(hours=24)

    # Offender (200) is locked while open panel against them
    locked = await db.apply_card_challenge_strike(cid, 200, 101, now_utc=t0 + timedelta(minutes=5))
    assert locked["ok"] is False and locked["error"] == "open_panel_locked"

    # Cooldown < 60s blocks giver (101)
    cool = await db.apply_card_challenge_strike(cid, 101, 200, now_utc=t0 + timedelta(seconds=30))
    assert cool["ok"] is False and cool["error"] == "cooldown"

    # Strike 2 (>60s later) updates panel without second panel & shortens deadline to 12h from t2
    t2 = t0 + timedelta(minutes=5)
    s2 = await db.apply_card_challenge_strike(cid, 101, 200, note="باز تکرار شد", now_utc=t2)
    assert s2["ok"] is True and s2["action"] == "update_panel" and s2["strike_level"] == 2
    assert s2["deadline"] == t2 + timedelta(hours=12)

    # Strike 3 (>60s later) -> 6h deadline + serious warning text in card
    t3 = t2 + timedelta(minutes=5)
    s3 = await db.apply_card_challenge_strike(cid, 101, 200, note="سومین بار!", now_utc=t3)
    assert s3["ok"] is True and s3["action"] == "update_panel" and s3["strike_level"] == 3
    assert s3["deadline"] == t3 + timedelta(hours=6)
    card_txt, _ = ccp.build_open_panel_card(s3["challenge"], s3["quote"], now_utc=t3)
    assert "هشدار جدی" in card_txt

    # Offender cannot resolve panel; only victim (101) can
    res_bad = await db.resolve_card_challenge_panel(cid, 200, resolution="keep")
    assert res_bad["ok"] is False and res_bad["error"] == "not_victim"

    res_keep = await db.resolve_card_challenge_panel(cid, 101, resolution="keep")
    assert res_keep["ok"] is True
    # Phase 35C: `.کارت` and closing panel NEVER auto-grant tickets; strikes stay tracked on offender
    assert res_keep["challenge"]["owner_tickets"] == 0
    assert res_keep["challenge"]["partner_tickets"] == 0
    assert res_keep["challenge"]["partner_strikes"] == 3
    assert res_keep["challenge"]["open_panel_offender_id"] is None

    # Grant 2 reward tickets to Alice (101) via `.بلیط`, then Bob (200) sends `.کارت` -> deducts 1 (2 -> 1), no panel
    t_tick1 = t3 + timedelta(minutes=2)
    gt1 = await db.grant_card_challenge_ticket(cid, 200, 101, reason="مرسی بابت هدیه", now_utc=t_tick1)
    assert gt1["ok"] is True and gt1["new_balance"] == 1
    gt2 = await db.grant_card_challenge_ticket(cid, 200, 101, now_utc=t_tick1 + timedelta(minutes=2))
    assert gt2["ok"] is True and gt2["new_balance"] == 2

    t4 = t3 + timedelta(minutes=5)
    d1 = await db.apply_card_challenge_strike(cid, 200, 101, note="نوبت تو", replied_text="باشه", now_utc=t4)
    assert d1["ok"] is True and d1["action"] == "deduct_ticket" and d1["consumed_ticket"] is True
    assert d1["challenge"]["owner_tickets"] == 1
    assert d1["challenge"]["open_panel_offender_id"] is None

    # 14 clean days reset strikes when no open panel (reward ticket stays preserved)
    t14 = t4 + timedelta(days=14, seconds=1)
    ch_reset = await db.get_card_challenge_by_id(cid, now_utc=t14)
    assert ch_reset["owner_strikes"] == 0 and ch_reset["partner_strikes"] == 0
    assert ch_reset["owner_tickets"] == 1

    # End one challenge & reactivate ended pair cleanly
    end_res = await db.end_card_challenge(cids[4], 101)
    assert end_res["ok"] is True and end_res["challenge"]["status"] == "ended"
    re_res = await db.create_or_reinvite_card_challenge(101, 204, mode="friend", now_utc=t14)
    assert re_res["ok"] is True and re_res["challenge"]["status"] == "pending" and re_res["challenge"]["mode"] == "friend"


@pytest.mark.asyncio
async def test_plugin_bidirectional_fallback_inline_chosen_archive_and_timer_loop():
    await _fresh_db()
    _PROCESSED_MSG_KEYS.clear()

    bot = _FakeBot()
    client_alice = _FakeTelethonClient(1001, "Alice <script>")
    client_bob = _FakeTelethonClient(2002, "Bob & Co")
    plug_alice = CardChallengePlugin(client_alice, user_id=1)
    plug_bob = CardChallengePlugin(client_bob, user_id=2)
    await plug_alice.start()
    await plug_bob.start()

    with patch.object(runtime, "bot", bot), patch.object(runtime, "bot_username", "selfer_pro_bot"):
        # 1) Invite via reply (Alice -> Bob)
        ev_inv = _FakeEvent(
            raw_text=".کارت دعوت رفاقتی",
            out=True,
            sender_id=1001,
            reply_msg=_FakeReplyMsg(sender_id=2002, sender_name="Bob & Co", text="سلام"),
        )
        await plug_alice._on_outgoing_card_cmd(ev_inv)
        assert ev_inv.deleted is True
        assert client_alice.inline_queries[0]["query"].startswith("card:inv:")

        challenges = await db.list_user_card_challenges(1001)
        cid = challenges[0]["id"]

        # Mode switch by owner, then partner accepts via callback
        q_mode = _FakeCbQuery(f"card:mode:{cid}:couple", 1001)
        await ccp.cb_card_challenge(SimpleNamespace(callback_query=q_mode), None)
        assert (await db.get_card_challenge_by_id(cid))["mode"] == "couple"

        q_acc = _FakeCbQuery(f"card:acc:{cid}", 2002, first_name="Bob & Co")
        await ccp.cb_card_challenge(SimpleNamespace(callback_query=q_acc), None)
        assert (await db.get_card_challenge_by_id(cid))["status"] == "active"

        # 2) Partner (incoming on Alice's client) replies `.کارت یادداشت تست` to Alice -> opens panel!
        # Also test dual-selfbot dedupe when same msg_id hits plug_bob outgoing!
        ev_partner_in = _FakeEvent(
            raw_text=".کارت <b>یادداشت</b>",
            out=False,
            chat_id=-1001234,
            msg_id=404,
            sender_id=2002,
            sender_name="Bob & Co",
            reply_msg=_FakeReplyMsg(msg_id=88, sender_id=1001, sender_name="Alice <script>", text="دیر اومدی <3", photo=object()),
        )
        await plug_alice._on_incoming_card_cmd(ev_partner_in)
        assert any(iq["query"] == f"card:pnl:{cid}" for iq in client_alice.inline_queries)

        # Duplicate outgoing event on Bob's client for same (cid, chat_id, msg_id=404) is ignored cleanly
        ev_bob_out_dup = _FakeEvent(
            raw_text=".کارت <b>یادداشت</b>",
            out=True,
            chat_id=-1001234,
            msg_id=404,
            sender_id=2002,
            reply_msg=_FakeReplyMsg(msg_id=88, sender_id=1001, sender_name="Alice <script>", text="دیر اومدی <3", photo=object()),
        )
        await plug_bob._on_outgoing_card_cmd(ev_bob_out_dup)
        assert len(client_bob.inline_queries) == 0

        # 3) Inline query routing order + ChosenInlineResult stores inline_message_id
        app = Application.builder().token("1:x").build()
        register_handlers(app)
        iq_update = Update(
            update_id=1,
            inline_query=InlineQuery(
                id="iq1",
                from_user=TgUser(id=1001, first_name="A", is_bot=False),
                query=f"card:pnl:{cid}",
                offset="",
            ),
        )
        matched_cb_name = None
        for h in app.handlers[0]:
            chk = h.check_update(iq_update)
            if chk is not None and chk is not False:
                matched_cb_name = getattr(h.callback, "__name__", None)
                break
        assert matched_cb_name == "on_card_inline_query"

        chosen_upd = SimpleNamespace(
            chosen_inline_result=SimpleNamespace(
                result_id=f"card:pnl:{cid}",
                inline_message_id="imid_test_35",
                from_user=TgUser(id=2002, first_name="Bob", is_bot=False),
            )
        )
        await ccp.on_card_chosen_inline_result(chosen_upd, None)
        ch_after = await db.get_card_challenge_by_id(cid)
        assert ch_after["open_panel_inline_msg_id"] == "imid_test_35"

        # 4) Offender (Alice) tries `.کارت` while couple panel open -> gets couple-mode lock warning
        ev_locked = _FakeEvent(
            raw_text=".کارت جوابی",
            out=True,
            chat_id=-1001234,
            msg_id=405,
            sender_id=1001,
            reply_msg=_FakeReplyMsg(msg_id=89, sender_id=2002, text="هوم"),
        )
        await plug_alice._on_outgoing_card_cmd(ev_locked)
        assert any("از دل " in t and "درنیاوردی" in t for t in ev_locked.edits)

        # 5) Archive view + back button
        q_arch = _FakeCbQuery(f"card:arch:{cid}:0", 1001)
        await ccp.cb_card_challenge(SimpleNamespace(callback_query=q_arch), None)
        arch_txt = q_arch.edits[-1]["text"]
        assert "<blockquote>" in arch_txt
        assert "&lt;b&gt;یادداشت&lt;/b&gt;" in arch_txt
        assert "[عکس]" in arch_txt

        q_back = _FakeCbQuery(f"card:back:{cid}", 1001)
        await ccp.cb_card_challenge(SimpleNamespace(callback_query=q_back), None)
        assert "پرونده باز چالش" in q_back.edits[-1]["text"]

        # 6) Background timer loop refreshes only >= 3h stale panels, skips fresh
        fresh_n = await ccp.refresh_stale_open_panels_once(bot, now_utc=datetime.now(timezone.utc))
        assert fresh_n == 0
        stale_n = await ccp.refresh_stale_open_panels_once(
            bot,
            now_utc=datetime.now(timezone.utc) + timedelta(hours=3, minutes=5),
        )
        assert stale_n == 1
        assert bot.edits[-1]["inline_message_id"] == "imid_test_35"

        # 7) Reconcile resolution closes panel with +5 challenge_score and unlocks Alice
        q_rec = _FakeCbQuery(f"card:res:{cid}:reconcile", 2002)
        await ccp.cb_card_challenge(SimpleNamespace(callback_query=q_rec), None)
        ch_done = await db.get_card_challenge_by_id(cid)
        assert ch_done["partner_tickets"] == 0
        assert ch_done["challenge_score"] == 5
        assert ch_done["open_panel_offender_id"] is None

        # 8) Cooldown hit right after previous card, then plain HTML fallback after cooldown passes
        client_alice.forbid_inline = True
        ev_cool = _FakeEvent(
            raw_text=".کارت خیلی سریع",
            out=True,
            chat_id=2002,
            msg_id=4059,
            sender_id=1001,
            is_private=True,
            reply_msg=_FakeReplyMsg(msg_id=90, sender_id=2002, text="سریع"),
        )
        await plug_alice._on_outgoing_card_cmd(ev_cool)
        assert any("ثانیه دیگه صبر کن" in t for t in ev_cool.edits)

        # Backdate last_card_at > 60s so next strike triggers ChatSendInlineForbiddenError fallback
        async with db._session() as s:
            from sqlalchemy import update
            from database.models import CardChallenge
            await s.execute(
                update(CardChallenge)
                .where(CardChallenge.id == cid)
                .values(last_card_at=datetime.now(timezone.utc) - timedelta(seconds=120))
            )

        ev_fallback = _FakeEvent(
            raw_text=".کارت خطا تست",
            out=True,
            chat_id=2002,
            msg_id=406,
            sender_id=1001,
            is_private=True,
            reply_msg=_FakeReplyMsg(msg_id=90, sender_id=2002, text="پیام تست <safe>"),
        )
        await plug_alice._on_outgoing_card_cmd(ev_fallback)
        assert any("پرونده باز چالش" in m["text"] and "&lt;safe&gt;" in m["text"] for m in client_alice.sent_messages)

        # 9) `.کارت لیست`
        ev_list = _FakeEvent(raw_text=".کارت لیست", out=True, chat_id=2002, msg_id=407, sender_id=1001)
        await plug_alice._on_outgoing_card_cmd(ev_list)
        assert any(f"#{cid}" in t for t in ev_list.edits)


@pytest.mark.asyncio
async def test_phase35b_custom_nicknames_migration_sanitization_and_routing():
    import sqlite3

    await db.close_db()
    if os.path.exists(_DB_FILE):
        os.remove(_DB_FILE)

    # Create pre-Phase-35B card_challenges table WITHOUT nickname columns
    con = sqlite3.connect(_DB_FILE)
    con.execute(
        """
        CREATE TABLE card_challenges (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            owner_id INTEGER NOT NULL,
            partner_id INTEGER NOT NULL,
            owner_name VARCHAR(128) NOT NULL DEFAULT '',
            partner_name VARCHAR(128) NOT NULL DEFAULT '',
            mode VARCHAR(16) NOT NULL DEFAULT 'couple',
            status VARCHAR(16) NOT NULL DEFAULT 'active',
            owner_tickets INTEGER NOT NULL DEFAULT 0,
            partner_tickets INTEGER NOT NULL DEFAULT 0,
            owner_cards_received INTEGER NOT NULL DEFAULT 0,
            partner_cards_received INTEGER NOT NULL DEFAULT 0,
            last_card_at DATETIME,
            open_panel_offender_id INTEGER,
            open_panel_victim_id INTEGER,
            open_panel_deadline DATETIME,
            open_panel_inline_msg_id VARCHAR(128),
            open_panel_chat_id INTEGER,
            open_panel_msg_id INTEGER,
            open_panel_last_updated_at DATETIME,
            created_at DATETIME NOT NULL
        )
        """
    )
    con.commit()
    con.close()

    # init_db must idempotently migrate owner_nickname & partner_nickname
    await db.init_db()
    await db.init_db()

    con2 = sqlite3.connect(_DB_FILE)
    cols = {r[1] for r in con2.execute("PRAGMA table_info(card_challenges)").fetchall()}
    con2.close()
    assert "owner_nickname" in cols and "partner_nickname" in cols

    _PROCESSED_MSG_KEYS.clear()
    bot = _FakeBot()
    client_alice = _FakeTelethonClient(3001, "Alice")
    plug_alice = CardChallengePlugin(client_alice, user_id=10)
    await plug_alice.start()

    # Create & accept challenge directly
    res_c = await db.create_or_reinvite_card_challenge(3001, 4002, owner_name="علی", partner_name="سارا", mode="couple")
    assert res_c["ok"] is True
    cid = res_c["challenge"]["id"]
    await db.respond_card_challenge_invite(cid, 4002, accept=True, responder_name="سارا")

    # Default format_party_label before nicknames
    ch0 = await db.get_card_challenge_by_id(cid)
    assert ccp.format_party_label(ch0, 4002) == "پارتنرت"
    assert ccp.format_party_label(ch0, 3001) == "پارتنرت"

    with patch.object(runtime, "bot", bot), patch.object(runtime, "bot_username", "selfer_pro_bot"):
        # 1) Owner sets partner_nickname via `.کارت لقب پیشی کوچولو` in PV
        ev_set_owner = _FakeEvent(
            raw_text=".کارت لقب پیشی کوچولو",
            out=True,
            chat_id=4002,
            msg_id=501,
            sender_id=3001,
            is_private=True,
        )
        await plug_alice._on_outgoing_card_cmd(ev_set_owner)
        ch1 = await db.get_card_challenge_by_id(cid)
        assert ch1["partner_nickname"] == "پیشی کوچولو"
        assert ch1["owner_nickname"] is None
        assert "پیشی کوچولو" in ev_set_owner.edits[-1]
        # Verify NOT misparsed as a card quote/strike
        quotes_0, total_0 = await db.list_card_challenge_quotes(cid)
        assert total_0 == 0 and quotes_0 == []

        # 2) Non-selfbot partner sets owner_nickname via `.کارت اسم آقاپسر` in PV
        ev_set_partner = _FakeEvent(
            raw_text=".کارت اسم آقاپسر",
            out=False,
            chat_id=4002,
            msg_id=502,
            sender_id=4002,
            sender_name="سارا",
            is_private=True,
        )
        await plug_alice._on_incoming_card_cmd(ev_set_partner)
        ch2 = await db.get_card_challenge_by_id(cid)
        assert ch2["owner_nickname"] == "آقاپسر"
        assert ch2["partner_nickname"] == "پیشی کوچولو"
        quotes_0b, total_0b = await db.list_card_challenge_quotes(cid)
        assert total_0b == 0

        # 3) Check format_party_label exact formatting (bold + BiDi isolation, NO 'ت' suffix)
        lbl_p = ccp.format_party_label(ch2, 4002)
        assert lbl_p == "<b>\u2068پیشی کوچولو\u2069</b>"
        assert "پارتنرت" not in lbl_p

        # 4) Open reconciliation panel + lock warning + deduct card + `.کارت لیست` all show custom nicknames
        t0 = datetime.now(timezone.utc) - timedelta(minutes=10)
        s1 = await db.apply_card_challenge_strike(cid, 4002, 3001, note="دیر اومدی", replied_text="ببخشید", now_utc=t0)
        assert s1["ok"] is True
        panel_txt, _ = ccp.build_open_panel_card(s1["challenge"], s1["quote"], now_utc=t0)
        assert "<b>\u2068آقاپسر\u2069</b>" in panel_txt
        assert "<b>\u2068پیشی کوچولو\u2069</b>" in panel_txt

        # Offender (Alice) tries `.کارت` -> lock warning shows partner's custom nickname!
        ev_locked_nick = _FakeEvent(
            raw_text=".کارت جوابی",
            out=True,
            chat_id=-100999,
            msg_id=503,
            sender_id=3001,
            reply_msg=_FakeReplyMsg(msg_id=77, sender_id=4002, text="هوم"),
        )
        await plug_alice._on_outgoing_card_cmd(ev_locked_nick)
        assert any("هنوز از دل <b>\u2068پیشی کوچولو\u2069</b> درنیاوردی" in t for t in ev_locked_nick.edits)

        # `.کارت لیست` shows custom nickname
        ev_list_nick = _FakeEvent(raw_text=".کارت لیست", out=True, chat_id=4002, msg_id=504, sender_id=3001, is_private=True)
        await plug_alice._on_outgoing_card_cmd(ev_list_nick)
        assert any("<b>\u2068پیشی کوچولو\u2069</b>" in t for t in ev_list_nick.edits)

        # Resolve panel and grant reward ticket, then check deduct card text with custom nickname
        await db.resolve_card_challenge_panel(cid, 4002, resolution="keep")
        await db.grant_card_challenge_ticket(cid, 3001, 4002, now_utc=datetime.now(timezone.utc) - timedelta(minutes=2))
        s_deduct = await db.apply_card_challenge_strike(cid, 3001, 4002, note="تلافی", now_utc=datetime.now(timezone.utc))
        assert s_deduct["ok"] is True and s_deduct["action"] == "deduct_ticket"
        deduct_txt = ccp.build_deduct_card_text(s_deduct["challenge"], s_deduct["quote"], giver_id=3001, offender_id=4002)
        assert "<b>\u2068آقاپسر\u2069</b>" in deduct_txt
        assert "<b>\u2068پیشی کوچولو\u2069</b>" in deduct_txt

        # 5) Sanitization: newlines collapsed, max 25 chars enforced, HTML escaped & BiDi-isolated
        ev_san = _FakeEvent(
            raw_text=".کارت لقب <tag>\n\n123456789012345678901234567890",
            out=True,
            chat_id=4002,
            msg_id=505,
            sender_id=3001,
            is_private=True,
        )
        await plug_alice._on_outgoing_card_cmd(ev_san)
        ch3 = await db.get_card_challenge_by_id(cid)
        assert "\n" not in (ch3["partner_nickname"] or "")
        assert len(ch3["partner_nickname"] or "") == 25
        lbl_esc = ccp.format_party_label(ch3, 4002)
        assert "&lt;tag&gt;" in lbl_esc and lbl_esc.startswith("<b>\u2068") and lbl_esc.endswith("\u2069</b>")

        # Empty / whitespace-only rejected in DB helper
        bad_empty = await db.set_card_challenge_nickname(cid, 3001, "   \n\t  ")
        assert bad_empty["ok"] is False and bad_empty["error"] == "empty_nickname"

        # 6) `.کارت لقب حذف` resets back to default mode label (`پارتنرت` / `رفیقت`)
        ev_del = _FakeEvent(
            raw_text=".کارت لقب حذف",
            out=True,
            chat_id=4002,
            msg_id=506,
            sender_id=3001,
            is_private=True,
        )
        await plug_alice._on_outgoing_card_cmd(ev_del)
        ch4 = await db.get_card_challenge_by_id(cid)
        assert ch4["partner_nickname"] is None
        assert ccp.format_party_label(ch4, 4002) == "پارتنرت"

        await db.update_card_challenge_mode(cid, 3001, "friend")
        # simulate friend mode reset label
        ch4_friend = dict(ch4, mode="friend")
        assert ccp.format_party_label(ch4_friend, 4002) == "رفیقت"


@pytest.mark.asyncio
async def test_phase35c_reward_ticket_command_and_no_auto_ticket():
    await _fresh_db()
    _PROCESSED_MSG_KEYS.clear()

    bot = _FakeBot()
    client_owner = _FakeTelethonClient(5001, "مهسا")
    client_partner = _FakeTelethonClient(6002, "رضا")
    plug_owner = CardChallengePlugin(client_owner, user_id=20)
    plug_partner = CardChallengePlugin(client_partner, user_id=21)
    await plug_owner.start()
    await plug_partner.start()

    res_c = await db.create_or_reinvite_card_challenge(5001, 6002, owner_name="مهسا", partner_name="رضا", mode="couple")
    cid = res_c["challenge"]["id"]
    await db.respond_card_challenge_invite(cid, 6002, accept=True, responder_name="رضا")
    await db.set_card_challenge_nickname(cid, 5001, "آقارضا")

    with patch.object(runtime, "bot", bot), patch.object(runtime, "bot_username", "selfer_pro_bot"):
        # 1) `.کارت` when offender has 0 tickets: giver stays at 0 tickets, panel opens
        ev_card = _FakeEvent(
            raw_text=".کارت یادت رفت",
            out=True,
            chat_id=-100777,
            msg_id=801,
            sender_id=5001,
            reply_msg=_FakeReplyMsg(msg_id=70, sender_id=6002, sender_name="رضا", text="وای"),
        )
        await plug_owner._on_outgoing_card_cmd(ev_card)
        ch1 = await db.get_card_challenge_by_id(cid)
        assert ch1["owner_tickets"] == 0
        assert ch1["partner_tickets"] == 0
        assert ch1["partner_strikes"] == 1
        assert ch1["open_panel_offender_id"] == 6002

        # Close open panel via button -> zero tickets granted
        q_res = _FakeCbQuery(f"card:res:{cid}:keep", 5001)
        await ccp.cb_card_challenge(SimpleNamespace(callback_query=q_res), None)
        ch_closed = await db.get_card_challenge_by_id(cid)
        assert ch_closed["open_panel_offender_id"] is None
        assert ch_closed["owner_tickets"] == 0 and ch_closed["partner_tickets"] == 0

        # 2) Owner sends `.بلیط شام خوشمزه پختی <heart>` in PV -> partner_tickets += 1
        ev_t_owner = _FakeEvent(
            raw_text=".بلیط شام خوشمزه پختی <heart>",
            out=True,
            chat_id=6002,
            msg_id=802,
            sender_id=5001,
            is_private=True,
        )
        await plug_owner._on_outgoing_card_cmd(ev_t_owner)
        ch2 = await db.get_card_challenge_by_id(cid)
        assert ch2["partner_tickets"] == 1
        assert ch2["owner_tickets"] == 0
        edit_txt = ev_t_owner.edits[-1]
        assert "🎟 یک بلیط جایزه به <b>\u2068آقارضا\u2069</b> داده شد!" in edit_txt
        assert "موجودی بلیط: <b>1</b>" in edit_txt
        assert "<blockquote>شام خوشمزه پختی &lt;heart&gt;</blockquote>" in edit_txt

        # 3) Owner hitting `.بلیط` immediately hits 60s cooldown
        ev_t_cool = _FakeEvent(
            raw_text=".بلیط دومی",
            out=True,
            chat_id=6002,
            msg_id=803,
            sender_id=5001,
            is_private=True,
        )
        await plug_owner._on_outgoing_card_cmd(ev_t_cool)
        assert any("ثانیه دیگه صبر کن" in t for t in ev_t_cool.edits)
        assert (await db.get_card_challenge_by_id(cid))["partner_tickets"] == 1

        # 4) Non-selfbot partner independently gives `.بلیط` replying in group (independent cooldown + dual dedupe)
        ev_t_partner = _FakeEvent(
            raw_text=".بلیط چون مهربونی",
            out=False,
            chat_id=-100777,
            msg_id=804,
            sender_id=6002,
            sender_name="رضا",
            reply_msg=_FakeReplyMsg(msg_id=91, sender_id=5001, sender_name="مهسا", text="سلام"),
        )
        await plug_owner._on_incoming_card_cmd(ev_t_partner)
        # Dual selfbot event with same msg_id ignored by dedupe
        ev_t_partner_dup = _FakeEvent(
            raw_text=".بلیط چون مهربونی",
            out=True,
            chat_id=-100777,
            msg_id=804,
            sender_id=6002,
            reply_msg=_FakeReplyMsg(msg_id=91, sender_id=5001, sender_name="مهسا", text="سلام"),
        )
        await plug_partner._on_outgoing_card_cmd(ev_t_partner_dup)

        ch3 = await db.get_card_challenge_by_id(cid)
        assert ch3["owner_tickets"] == 1
        assert ch3["partner_tickets"] == 1
        assert len(ev_t_partner.replies) == 1
        assert "<blockquote>چون مهربونی</blockquote>" in ev_t_partner.replies[0]
        assert ev_t_partner_dup.edits == []

        # 5) Owner backdates last_card_at and issues `.کارت` against partner who has 1 ticket -> deducts to 0, NO panel!
        async with db._session() as s:
            from sqlalchemy import update
            from database.models import CardChallenge
            await s.execute(
                update(CardChallenge)
                .where(CardChallenge.id == cid)
                .values(last_card_at=datetime.now(timezone.utc) - timedelta(seconds=120))
            )

        ev_deduct = _FakeEvent(
            raw_text=".کارت استفاده از بلیط",
            out=True,
            chat_id=-100777,
            msg_id=805,
            sender_id=5001,
            reply_msg=_FakeReplyMsg(msg_id=92, sender_id=6002, sender_name="رضا", text="ببخشید"),
        )
        await plug_owner._on_outgoing_card_cmd(ev_deduct)
        ch4 = await db.get_card_challenge_by_id(cid)
        assert ch4["partner_tickets"] == 0
        assert ch4["owner_tickets"] == 1
        assert ch4["open_panel_offender_id"] is None
        assert any("کارت دوطرفه" in m["text"] and "<b>\u2068آقارضا\u2069</b>" in m["text"] for m in client_owner.sent_messages)


@pytest.mark.asyncio
async def test_phase35d_reset_guide_main_help_and_special_panel_dashboard():
    await _fresh_db()
    _PROCESSED_MSG_KEYS.clear()

    from bot import handlers as bot_handlers
    from bot import keyboards as bot_kb
    from bot import special as sp_mod
    from bot.help_content import SECTIONS, resolve_section
    from telegram.ext import ApplicationHandlerStop

    # 1) Main help coverage & strict CMD_ADMIN_LEN <= 3600
    cmd_txt = SECTIONS["commands"]["text"]
    assert len(cmd_txt) <= 3600
    for kw in (".کارت", ".بلیط", "دعوت", "لقب", "لیست", "ریست", "پایان"):
        assert kw in cmd_txt
    assert resolve_section("کارت") == "card_challenge"
    assert resolve_section("بلیط") == "card_challenge"
    assert "ریست" in SECTIONS["card_challenge"]["text"]
    assert ".کارت" in SECTIONS["fun"]["text"]

    # Button is NOT on main /start keyboard; it IS inside Special Features menu for free users
    main_markup = str(bot_kb.main_menu_kb(has_account=True, allowed_features={"card_challenge"}))
    assert "sp:cc:home" not in main_markup
    assert "sp:menu" in main_markup

    # 2) Seed user + challenge with tickets, strikes, quotes, nicknames, and an open panel
    u_owner = await db.create_user(7001, first_name="نگار")
    cid = (await db.create_or_reinvite_card_challenge(7001, 8002, owner_name="نگار", partner_name="ماهان", mode="couple"))["challenge"]["id"]
    await db.respond_card_challenge_invite(cid, 8002, accept=True, responder_name="ماهان")
    await db.set_card_challenge_nickname(cid, 7001, "ماهانی")
    await db.set_card_challenge_nickname(cid, 8002, "نگاری")
    await db.grant_card_challenge_ticket(cid, 8002, 7001, now_utc=datetime.now(timezone.utc) - timedelta(minutes=5))
    await db.apply_card_challenge_strike(cid, 7001, 8002, note="تاخیر", replied_text="ببخشید", now_utc=datetime.now(timezone.utc) - timedelta(minutes=2))
    assert (await db.list_card_challenge_quotes(cid))[1] == 1

    bot = _FakeBot()
    client_owner = _FakeTelethonClient(7001, "نگار")
    plug_owner = CardChallengePlugin(client_owner, user_id=u_owner["id"])
    await plug_owner.start()

    with patch.object(runtime, "bot", bot), patch.object(runtime, "bot_username", "selfer_pro_bot"):
        # 3) Partner attempting `.کارت ریست` is strictly blocked without touching DB
        ev_partner_rst = _FakeEvent(
            raw_text=".کارت ریست",
            out=False,
            chat_id=8002,
            msg_id=901,
            sender_id=8002,
            sender_name="ماهان",
            is_private=True,
        )
        await plug_owner._on_incoming_card_cmd(ev_partner_rst)
        assert any("فقط توسط سازنده‌ی چالش" in r for r in ev_partner_rst.replies)
        ch_intact = await db.get_card_challenge_by_id(cid)
        assert ch_intact["owner_tickets"] == 1 and ch_intact["partner_strikes"] == 1
        assert ch_intact["open_panel_offender_id"] == 8002

        # 4) `.کارت راهنما` works for both partner and owner without creating any CardQuote
        ev_help_partner = _FakeEvent(
            raw_text=".کارت راهنما",
            out=False,
            chat_id=8002,
            msg_id=902,
            sender_id=8002,
            sender_name="ماهان",
            is_private=True,
        )
        await plug_owner._on_incoming_card_cmd(ev_help_partner)
        assert any("راهنمای چالش کارت" in r for r in ev_help_partner.replies)
        assert (await db.list_card_challenge_quotes(cid))[1] == 1

        # 5) Owner `.کارت ریست` in PV resets tickets, strikes, open panel & quotes, preserves status & nicknames
        ev_owner_rst = _FakeEvent(
            raw_text=".کارت ریست",
            out=True,
            chat_id=8002,
            msg_id=903,
            sender_id=7001,
            is_private=True,
        )
        await plug_owner._on_outgoing_card_cmd(ev_owner_rst)
        assert any("ریست شد" in t and "<b>\u2068ماهانی\u2069</b>" in t and "لقب‌ها حفظ شدند" in t for t in ev_owner_rst.edits)
        ch_rst = await db.get_card_challenge_by_id(cid)
        assert ch_rst["status"] == "active"
        assert ch_rst["owner_tickets"] == 0 and ch_rst["partner_tickets"] == 0
        assert ch_rst["owner_strikes"] == 0 and ch_rst["partner_strikes"] == 0
        assert ch_rst["open_panel_offender_id"] is None
        assert ch_rst["owner_nickname"] == "نگاری" and ch_rst["partner_nickname"] == "ماهانی"
        assert (await db.list_card_challenge_quotes(cid))[1] == 0

    # 6) Special Features dashboard (`sp:menu` -> `sp:cc:home` -> det -> 2-step reset & 2-step end)
    await db.grant_card_challenge_ticket(cid, 7001, 8002)

    class _SpecialFakeQuery:
        def __init__(self, data: str, uid: int) -> None:
            self.data = data
            self.from_user = TgUser(id=uid, first_name="نگار", is_bot=False)
            self.message = SimpleNamespace(chat_id=uid, reply_text=self._reply_text)
            self.answers: list[tuple[str, bool]] = []
            self.edits: list[dict] = []

        async def _reply_text(self, *args, **kwargs):
            return None

        async def answer(self, text: str = "", show_alert: bool = False):
            self.answers.append((text, show_alert))

        async def edit_message_text(self, text: str = "", **kwargs):
            self.edits.append({"text": text, **kwargs})

    # Regular free (non-VIP) user accesses sp:menu and sees `🎟 چالش کارت` (`sp:cc:home`)
    q_menu = _SpecialFakeQuery("sp:menu", 7001)
    await sp_mod.route_special_callbacks(SimpleNamespace(callback_query=q_menu, effective_user=q_menu.from_user), SimpleNamespace(user_data={}))
    assert "sp:cc:home" in str(q_menu.edits[-1]["reply_markup"])

    q_cc = _SpecialFakeQuery("sp:cc:home", 7001)
    await sp_mod.route_special_callbacks(SimpleNamespace(callback_query=q_cc, effective_user=q_cc.from_user), SimpleNamespace(user_data={}))
    assert "<b>\u2068ماهانی\u2069</b>" in q_cc.edits[-1]["text"]
    assert "sp:menu" in str(q_cc.edits[-1]["reply_markup"])
    assert "sp:cc:help" in str(q_cc.edits[-1]["reply_markup"])

    # Help screen inside dashboard + back
    q_cc_h = _SpecialFakeQuery("sp:cc:help", 7001)
    await sp_mod.route_special_callbacks(SimpleNamespace(callback_query=q_cc_h, effective_user=q_cc_h.from_user), SimpleNamespace(user_data={}))
    assert "راهنمای چالش کارت" in q_cc_h.edits[-1]["text"]
    assert "sp:cc:home" in str(q_cc_h.edits[-1]["reply_markup"])

    # Detail -> 2-step Reset confirm
    q_det = _SpecialFakeQuery(f"sp:cc:det:{cid}", 7001)
    await sp_mod.route_special_callbacks(SimpleNamespace(callback_query=q_det, effective_user=q_det.from_user), SimpleNamespace(user_data={}))
    assert f"sp:cc:rst:{cid}" in str(q_det.edits[-1]["reply_markup"])
    assert f"sp:cc:end:{cid}" in str(q_det.edits[-1]["reply_markup"])

    q_rst1 = _SpecialFakeQuery(f"sp:cc:rst:{cid}", 7001)
    await sp_mod.route_special_callbacks(SimpleNamespace(callback_query=q_rst1, effective_user=q_rst1.from_user), SimpleNamespace(user_data={}))
    assert f"sp:cc:rstc:{cid}" in str(q_rst1.edits[-1]["reply_markup"])
    assert (await db.get_card_challenge_by_id(cid))["partner_tickets"] == 1

    q_rst2 = _SpecialFakeQuery(f"sp:cc:rstc:{cid}", 7001)
    await sp_mod.route_special_callbacks(SimpleNamespace(callback_query=q_rst2, effective_user=q_rst2.from_user), SimpleNamespace(user_data={}))
    ch_after_ui_rst = await db.get_card_challenge_by_id(cid)
    assert ch_after_ui_rst["partner_tickets"] == 0 and ch_after_ui_rst["status"] == "active"

    # Detail -> 2-step End confirm
    q_end1 = _SpecialFakeQuery(f"sp:cc:end:{cid}", 7001)
    await sp_mod.route_special_callbacks(SimpleNamespace(callback_query=q_end1, effective_user=q_end1.from_user), SimpleNamespace(user_data={}))
    assert f"sp:cc:endc:{cid}" in str(q_end1.edits[-1]["reply_markup"])

    q_end2 = _SpecialFakeQuery(f"sp:cc:endc:{cid}", 7001)
    await sp_mod.route_special_callbacks(SimpleNamespace(callback_query=q_end2, effective_user=q_end2.from_user), SimpleNamespace(user_data={}))
    assert (await db.get_card_challenge_by_id(cid))["status"] == "ended"

    # Banned user is blocked by ban_gate before reaching sp:cc:home
    await db.set_user_banned(7001, True)
    q_banned = _SpecialFakeQuery("sp:cc:home", 7001)
    with pytest.raises(ApplicationHandlerStop):
        await bot_handlers.ban_gate(
            SimpleNamespace(callback_query=q_banned, inline_query=None, effective_message=None, effective_chat=None, effective_user=q_banned.from_user),
            SimpleNamespace(user_data={}),
        )


@pytest.mark.asyncio
async def test_phase35e_challenge_score_outcomes_and_option_b_auto_expire():
    import sqlite3

    await db.close_db()
    if os.path.exists(_DB_FILE):
        os.remove(_DB_FILE)

    # Pre-Phase-35E schema without challenge_score
    con = sqlite3.connect(_DB_FILE)
    con.execute(
        """
        CREATE TABLE card_challenges (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            owner_id INTEGER NOT NULL,
            partner_id INTEGER NOT NULL,
            owner_name VARCHAR(128) NOT NULL DEFAULT '',
            partner_name VARCHAR(128) NOT NULL DEFAULT '',
            owner_nickname VARCHAR(32),
            partner_nickname VARCHAR(32),
            mode VARCHAR(16) NOT NULL DEFAULT 'couple',
            status VARCHAR(16) NOT NULL DEFAULT 'active',
            owner_tickets INTEGER NOT NULL DEFAULT 0,
            partner_tickets INTEGER NOT NULL DEFAULT 0,
            owner_strikes INTEGER NOT NULL DEFAULT 0,
            partner_strikes INTEGER NOT NULL DEFAULT 0,
            owner_cards_received INTEGER NOT NULL DEFAULT 0,
            partner_cards_received INTEGER NOT NULL DEFAULT 0,
            last_card_at DATETIME,
            owner_last_ticket_at DATETIME,
            partner_last_ticket_at DATETIME,
            open_panel_offender_id INTEGER,
            open_panel_victim_id INTEGER,
            open_panel_deadline DATETIME,
            open_panel_inline_msg_id VARCHAR(128),
            open_panel_chat_id INTEGER,
            open_panel_msg_id INTEGER,
            open_panel_last_updated_at DATETIME,
            created_at DATETIME NOT NULL
        )
        """
    )
    con.commit()
    con.close()
    await db.init_db()

    con2 = sqlite3.connect(_DB_FILE)
    cols = {r[1] for r in con2.execute("PRAGMA table_info(card_challenges)").fetchall()}
    con2.close()
    assert "challenge_score" in cols

    _PROCESSED_MSG_KEYS.clear()
    bot = _FakeBot()
    client_owner = _FakeTelethonClient(9101, "پریسا")
    plug_owner = CardChallengePlugin(client_owner, user_id=50)
    await plug_owner.start()

    cid = (await db.create_or_reinvite_card_challenge(9101, 9202, owner_name="پریسا", partner_name="کیان", mode="couple"))["challenge"]["id"]
    await db.respond_card_challenge_invite(cid, 9202, accept=True, responder_name="کیان")
    await db.set_card_challenge_nickname(cid, 9101, "کیانی")

    # Use recent timestamps (within 24h) for unexpired panel tests; we'll reset/use >25h for Option-B expiry
    t0 = datetime.now(timezone.utc) - timedelta(minutes=20)

    # 1) `.بلیط` adds +1 ticket to recipient AND +10 to challenge_score
    with patch.object(runtime, "bot", bot), patch.object(runtime, "bot_username", "selfer_pro_bot"):
        ev_tick = _FakeEvent(
            raw_text=".بلیط سوپرایز قشنگ",
            out=True,
            chat_id=9202,
            msg_id=1001,
            sender_id=9101,
            is_private=True,
        )
        await plug_owner._on_outgoing_card_cmd(ev_tick)
        assert "+۱۰ امتیاز چالش" in ev_tick.edits[-1]
        assert "⭐ امتیاز فعلی: <b>10</b>" in ev_tick.edits[-1]
    ch1 = await db.get_card_challenge_by_id(cid)
    assert ch1["partner_tickets"] == 1 and ch1["challenge_score"] == 10

    # Consume partner's ticket first (score unchanged on deduct), then open Strike 1 panel against partner (9202)
    await db.apply_card_challenge_strike(cid, 9101, 9202, now_utc=t0)
    t1 = t0 + timedelta(minutes=5)
    s_open = await db.apply_card_challenge_strike(cid, 9101, 9202, note="تاخیر", replied_text="ببخشید", now_utc=t1)
    assert s_open["ok"] is True and s_open["action"] == "open_panel"
    open_txt, open_kb = ccp.build_open_panel_card(s_open["challenge"], s_open["quote"], now_utc=t1)
    assert "🎟 عالی از دلم درآورد (+۱ بلیط)" in str(open_kb)
    assert "🤝 آشتی کردیم" in str(open_kb)
    assert "😶 بیخیالش" in str(open_kb)
    assert "⭐ <b>امتیاز چالش:</b> <b>10</b>" in open_txt

    # 2) Offender & third party rejected on all 3 resolve outcomes
    for bad_uid in (9202, 99999):
        for outcome in ("bonus", "reconcile", "dismiss"):
            q_bad = _FakeCbQuery(f"card:res:{cid}:{outcome}", bad_uid)
            await ccp.cb_card_challenge(SimpleNamespace(callback_query=q_bad), None)
            assert (await db.get_card_challenge_by_id(cid))["open_panel_offender_id"] == 9202
    assert (await db.get_card_challenge_by_id(cid))["challenge_score"] == 10

    # 3) Victim clicks `bonus` -> +10 score (10 -> 20) & +1 offender ticket (0 -> 1); double-click is idempotent!
    q_bonus = _FakeCbQuery(f"card:res:{cid}:bonus", 9101)
    await ccp.cb_card_challenge(SimpleNamespace(callback_query=q_bonus), None)
    await ccp.cb_card_challenge(SimpleNamespace(callback_query=q_bonus), None)
    ch_bonus = await db.get_card_challenge_by_id(cid)
    assert ch_bonus["challenge_score"] == 20
    assert ch_bonus["partner_tickets"] == 1
    assert ch_bonus["partner_strikes"] == 1  # unchanged by resolve
    assert ch_bonus["open_panel_offender_id"] is None
    assert "عالی از دلت درآورد" in q_bonus.edits[0]["text"]

    # Consume ticket again & test `dismiss` (-10 score) and going negative from another dismiss
    t2 = t1 + timedelta(minutes=5)
    await db.apply_card_challenge_strike(cid, 9101, 9202, now_utc=t2)
    t3 = t2 + timedelta(minutes=5)
    await db.apply_card_challenge_strike(cid, 9101, 9202, now_utc=t3)
    q_dis = _FakeCbQuery(f"card:res:{cid}:dismiss", 9101)
    await ccp.cb_card_challenge(SimpleNamespace(callback_query=q_dis), None)
    assert (await db.get_card_challenge_by_id(cid))["challenge_score"] == 10

    # Open again, resolve via `reconcile` (+5 -> 15)
    t4 = t3 + timedelta(minutes=5)
    await db.apply_card_challenge_strike(cid, 9101, 9202, now_utc=t4)
    q_rec = _FakeCbQuery(f"card:res:{cid}:reconcile", 9101)
    await ccp.cb_card_challenge(SimpleNamespace(callback_query=q_rec), None)
    ch_rec = await db.get_card_challenge_by_id(cid)
    assert ch_rec["challenge_score"] == 15 and ch_rec["partner_tickets"] == 0

    # Drop score to 0 -> -10 by resetting and dismissing a fresh panel at t_base (-60h)
    await db.reset_card_challenge(cid, 9101)
    assert (await db.get_card_challenge_by_id(cid))["challenge_score"] == 0
    t_base = datetime.now(timezone.utc) - timedelta(hours=60)
    await db.apply_card_challenge_strike(cid, 9101, 9202, now_utc=t_base)
    q_dis_neg = _FakeCbQuery(f"card:res:{cid}:dismiss", 9101)
    await ccp.cb_card_challenge(SimpleNamespace(callback_query=q_dis_neg), None)
    assert (await db.get_card_challenge_by_id(cid))["challenge_score"] == -10

    # 4) Option-B Auto-Expire via background loop (timestamps advance monotonically from -30h)
    # 4a: NO inline_msg_id & past deadline -> expires in DB!
    t_past = datetime.now(timezone.utc) - timedelta(hours=30)
    s_exp1 = await db.apply_card_challenge_strike(cid, 9101, 9202, now_utc=t_past)
    assert s_exp1["ok"] is True
    processed_no_imid = await ccp.refresh_stale_open_panels_once(bot=None, now_utc=datetime.now(timezone.utc))
    assert processed_no_imid >= 1
    ch_exp1 = await db.get_card_challenge_by_id(cid)
    assert ch_exp1["open_panel_offender_id"] is None
    assert ch_exp1["challenge_score"] == -20

    # 4b: WITH inline_msg_id -> edits inline card to closed expired summary once
    t_past2 = t_past + timedelta(minutes=5)
    s_exp2 = await db.apply_card_challenge_strike(cid, 9101, 9202, now_utc=t_past2)
    assert s_exp2["ok"] is True
    await db.set_card_challenge_panel_message(cid, inline_msg_id="imid_exp_35e", now_utc=t_past2)
    bot.edits.clear()
    processed_with_imid = await ccp.refresh_stale_open_panels_once(bot, now_utc=datetime.now(timezone.utc))
    assert processed_with_imid == 1
    assert any(
        e.get("inline_message_id") == "imid_exp_35e" and "مهلت تموم شد و پرونده خودکار بسته شد" in e["text"]
        for e in bot.edits
    )
    assert (await db.get_card_challenge_by_id(cid))["challenge_score"] == -30
    # Second tick does NOT subtract -10 again
    assert await ccp.refresh_stale_open_panels_once(bot, now_utc=datetime.now(timezone.utc)) == 0
    assert (await db.get_card_challenge_by_id(cid))["challenge_score"] == -30

    # 5) Lazy expiration BEFORE background tick:
    # 5a: clicking `bonus` AFTER deadline expires panel (-10) instead of granting +10/+1 ticket
    t_past3 = t_past2 + timedelta(minutes=5)
    s_exp3 = await db.apply_card_challenge_strike(cid, 9101, 9202, now_utc=t_past3)
    assert s_exp3["ok"] is True
    q_late = _FakeCbQuery(f"card:res:{cid}:bonus", 9101)
    await ccp.cb_card_challenge(SimpleNamespace(callback_query=q_late), None)
    ch_late = await db.get_card_challenge_by_id(cid)
    assert ch_late["open_panel_offender_id"] is None
    assert ch_late["partner_tickets"] == 0
    assert ch_late["challenge_score"] == -40
    assert any("مهلت تموم شد" in ans[0] for ans in q_late.answers)

    # 5b: offender (9202) sending `.کارت` immediately after deadline unlocks via lazy expiration!
    t_past4 = t_past3 + timedelta(minutes=5)
    s_exp4 = await db.apply_card_challenge_strike(cid, 9101, 9202, now_utc=t_past4)
    assert s_exp4["ok"] is True
    unblock = await db.apply_card_challenge_strike(cid, 9202, 9101, note="نوبت منه", now_utc=datetime.now(timezone.utc))
    assert unblock["ok"] is True and unblock["challenge"]["open_panel_offender_id"] == 9101
    assert unblock["challenge"]["challenge_score"] == -50

    # Verify score appears in `.کارت لیست`, `sp:cc:home`, and `sp:cc:det`, and resets to 0 on `.کارت ریست`
    with patch.object(runtime, "bot", bot), patch.object(runtime, "bot_username", "selfer_pro_bot"):
        ev_lst = _FakeEvent(raw_text=".کارت لیست", out=True, chat_id=9202, msg_id=1009, sender_id=9101, is_private=True)
        await plug_owner._on_outgoing_card_cmd(ev_lst)
        assert "⭐ امتیاز چالش: <b>-50</b>" in ev_lst.edits[-1]

    home_txt, _ = ccp.build_special_card_home(9101, await db.list_user_card_challenges(9101))
    det_txt, _ = ccp.build_special_card_detail(await db.get_card_challenge_by_id(cid), 9101)
    assert "⭐ امتیاز چالش: <b>-50</b>" in home_txt
    assert "⭐ <b>امتیاز چالش:</b> <b>-50</b>" in det_txt

    await db.reset_card_challenge(cid, 9101)
    assert (await db.get_card_challenge_by_id(cid))["challenge_score"] == 0
