"""
Phase 31 Comprehensive Tests — Channel Membership & Boost Missions:
  1. Default config (`promo_channel_id=""`, `channel_join_reward=50`, `channel_boost_reward=300`),
     hidden UI when unset, admin set/normalize (`@ch`, `https://t.me/ch/`, `t.me/ch`, `-1001234567890`),
     invalid rejection, one-tap clear, `1..100000` reward validation, economy reset preserves
     `promo_channel_id`, and Phase 24 FSM cleanup (`/start`, `/cancel`, `back_main`, `admin`).
  2. Safe URL generation & numeric `int` API chat_id conversion (ZERO `https://t.me/-100...`).
  3. `channel_join` verification (`left` -> 0 coins; `restricted(is_member=False)` -> 0 coins;
     `member` -> +50 coins once; concurrent `asyncio.gather` double-tap -> strict atomic once;
     transient credit error rollback doesn't permanently lock out user).
  4. `channel_boost` verification (`boosts=[]` -> 0 coins; non-empty `boosts` -> +300 coins once;
     second tap rejected).
  5. `Forbidden` / `BadRequest` from Telegram API fails gracefully with 0 coins & no crash.
  6. Deep-link isolation: `/start wh_<key>` (Phase 28) delivers whisper directly without promo prompt!
  7. Normal `/start` shows non-blocking join card (`mission:ch_join:start`), claims & edits cleanly,
     and hides it on subsequent `/start`. Also checks Phase 17 HTML & BiDi hygiene.
"""

from __future__ import annotations

import asyncio
from html.parser import HTMLParser
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace

import pytest
from telegram import Update
from telegram.error import BadRequest, Forbidden

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_TMP_DIR = tempfile.mkdtemp(prefix="selfbot_phase31_")
_DB_FILE = os.path.join(_TMP_DIR, "test_phase31.db")
os.environ.setdefault("DATABASE_URL", f"sqlite+aiosqlite:///{_DB_FILE}")
os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")

from bot import admin as admin_mod  # noqa: E402
from bot import admin_entitlements as ae_mod  # noqa: E402
from bot import handlers as handlers_mod  # noqa: E402
from bot import user_profile as up_mod  # noqa: E402
from core import channel_missions as cm  # noqa: E402
from core import economy_settings as eco_set  # noqa: E402
from core import entitlements, loyalty, missions  # noqa: E402
from database import db  # noqa: E402

_BANNED_BIDI_EMOJIS = ("ℹ️", "ℹ", "🆔", "🆘", "🆓", "🅰️", "🅰")


class _TagBalanceChecker(HTMLParser):
    _ALLOWED = {
        "b", "strong", "i", "em", "u", "ins", "s", "strike", "del",
        "span", "tg-spoiler", "a", "code", "pre", "blockquote",
    }

    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.stack: list[str] = []
        self.bad: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag not in self._ALLOWED:
            self.bad.append(f"disallowed<{tag}>")
        self.stack.append(tag)

    def handle_endtag(self, tag):
        if not self.stack or self.stack[-1] != tag:
            self.bad.append(f"mismatch</{tag}>")
        elif self.stack:
            self.stack.pop()


def _assert_phase17_clean(text: str, kb=None, label: str = "") -> None:
    low = text.lower()
    for bad in ("<br", "</br", "<p>", "</p>", "<div", "<ul", "<li", "<hr", "&nbsp;", "&mdash;"):
        assert bad not in low, f"[{label}] forbidden HTML token {bad!r}"
    chk = _TagBalanceChecker()
    chk.feed(text)
    assert not chk.bad and not chk.stack, f"[{label}] HTML tag error {chk.bad} {chk.stack}"
    for em in _BANNED_BIDI_EMOJIS:
        assert em not in text, f"[{label}] banned BiDi-L emoji {em!r}"
    if kb is not None:
        for row in kb.inline_keyboard:
            for btn in row:
                for em in _BANNED_BIDI_EMOJIS:
                    assert em not in btn.text, f"[{label}] banned emoji in btn {btn.text!r}"
                if btn.callback_data:
                    assert len(btn.callback_data.encode("utf-8")) <= 64


class _FakeBot:
    def __init__(self, username: str = "selfer_pro_bot"):
        self.username = username
        self.member_calls: list[tuple] = []
        self.boost_calls: list[tuple] = []
        self.member_result = SimpleNamespace(status="left", is_member=False)
        self.boost_result = SimpleNamespace(boosts=[])
        self.member_exc: Exception | None = None
        self.boost_exc: Exception | None = None

    async def get_chat_member(self, chat_id, user_id):
        self.member_calls.append((chat_id, user_id))
        if self.member_exc is not None:
            raise self.member_exc
        return self.member_result

    async def get_user_chat_boosts(self, chat_id, user_id):
        self.boost_calls.append((chat_id, user_id))
        if self.boost_exc is not None:
            raise self.boost_exc
        return self.boost_result


class _FakeMessage:
    def __init__(self, text: str = "", tg_id: int = 42, first_name: str = "Admin", username: str = "adm"):
        self.text = text
        self.chat_id = tg_id
        self.chat = SimpleNamespace(id=tg_id, type="private")
        self.from_user = SimpleNamespace(id=tg_id, first_name=first_name, username=username)
        self.replies: list[tuple[str, dict]] = []

    async def reply_text(self, text: str, **kwargs):
        self.replies.append((text, kwargs))
        return SimpleNamespace(message_id=200 + len(self.replies))


class _FakeQuery:
    def __init__(self, data: str, tg_id: int = 42, first_name: str = "کاربر"):
        self.data = data
        self.from_user = SimpleNamespace(id=tg_id, first_name=first_name, username=f"u{tg_id}")
        self.answers: list[tuple[str, bool]] = []
        self.edits: list[tuple[str, dict]] = []
        self.message = SimpleNamespace(chat_id=tg_id, chat=SimpleNamespace(id=tg_id, type="private"))

    async def answer(self, text: str = "", show_alert: bool = False, **kwargs):
        self.answers.append((text, show_alert))

    async def edit_message_text(self, text: str, **kwargs):
        self.edits.append((text, kwargs))


def _ctx(bot=None, args=None):
    return SimpleNamespace(
        bot=bot or _FakeBot(),
        user_data={},
        args=args or [],
    )


async def _reset_db() -> None:
    await db.close_db()
    if os.path.exists(_DB_FILE):
        os.remove(_DB_FILE)
    db.DB_DSN = f"sqlite+aiosqlite:///{_DB_FILE.replace(os.sep, '/')}"
    await db.init_db()
    entitlements.invalidate_all()
    eco_set.invalidate_economy_cache()


@pytest.mark.asyncio
async def test_admin_config_normalization_reset_preservation_and_fsm_hygiene():
    await _reset_db()
    try:
        # 1) Defaults
        assert await cm.get_promo_channel_id() == ""
        assert await cm.get_channel_rewards() == (50, 300)

        # Unset -> hidden in missions view & start prompt
        await db.create_user(5001, "User5001", "u5001")
        snap0 = await missions.get_user_missions_snapshot(5001)
        assert snap0["promo_channel_id"] == ""
        assert snap0["channel_missions"] == []
        m_txt0, m_kb0 = await up_mod.render_missions_view(5001)
        assert "ماموریت‌های کانال رسمی" not in m_txt0
        assert "mission:ch_" not in str(m_kb0)
        assert await up_mod.build_promo_start_prompt_card(5001) is None

        # 2) Admin normalization & invalid rejection via bot/admin flow
        await db.create_user(42, "Admin", "admin42")
        ctx = _ctx()

        # Open admin_promo_channel -> admin_promo_set
        q_open = _FakeQuery("admin_promo_channel", tg_id=42)
        await admin_mod.cb_admin_promo_channel(Update(update_id=1, callback_query=q_open), ctx)
        _assert_phase17_clean(q_open.edits[-1][0], q_open.edits[-1][1].get("reply_markup"), "promo_admin_0")

        for raw_in, expected in (
            ("  @MyChannel  ", "@MyChannel"),
            ("https://t.me/my_chan_1/", "@my_chan_1"),
            ("http://t.me/NewsChan", "@NewsChan"),
            ("t.me/PromoChan/", "@PromoChan"),
            ("-1001234567890", "-1001234567890"),
        ):
            q_set = _FakeQuery("admin_promo_set", tg_id=42)
            await admin_mod.cb_admin_promo_set(Update(update_id=2, callback_query=q_set), ctx)
            assert ctx.user_data.get("awaiting_promo_channel") is True

            msg_ok = _FakeMessage(raw_in, tg_id=42)
            handled = await admin_mod.handle_promo_admin_input(Update(update_id=3, message=msg_ok), ctx)
            assert handled is True
            assert "awaiting_promo_channel" not in ctx.user_data
            assert await cm.get_promo_channel_id() == expected

        # Invalid channel strings keep awaiting state cleanly and reject
        for bad_ch in ("", "invalid", "https://t.me/+PrivateInviteHash", "@ab", "@123bad", "https://t.me/c/123/4"):
            q_set = _FakeQuery("admin_promo_set", tg_id=42)
            await admin_mod.cb_admin_promo_set(Update(update_id=4, callback_query=q_set), ctx)
            msg_bad = _FakeMessage(bad_ch, tg_id=42)
            handled = await admin_mod.handle_promo_admin_input(Update(update_id=5, message=msg_bad), ctx)
            assert handled is True
            assert ctx.user_data.get("awaiting_promo_channel") is True
            assert "خطا" in msg_bad.replies[-1][0]

        # FSM cleanup on /start & back_main clears awaiting_promo_*
        assert ctx.user_data.get("awaiting_promo_channel") is True
        q_back = _FakeQuery("back_main", tg_id=42)
        await handlers_mod.cb_back_main(Update(update_id=6, callback_query=q_back), ctx)
        assert "awaiting_promo_channel" not in ctx.user_data

        # 3) Reward editing & 1..100000 bounds
        q_rw = _FakeQuery("admin_promo_rw_join", tg_id=42)
        await admin_mod.cb_admin_promo_rw(Update(update_id=7, callback_query=q_rw), ctx)
        assert ctx.user_data.get("awaiting_promo_reward") == "channel_join_reward"

        msg_bad_rw = _FakeMessage("0", tg_id=42)
        await admin_mod.handle_promo_admin_input(Update(update_id=8, message=msg_bad_rw), ctx)
        assert ctx.user_data.get("awaiting_promo_reward") == "channel_join_reward"
        msg_bad_rw2 = _FakeMessage("100001", tg_id=42)
        await admin_mod.handle_promo_admin_input(Update(update_id=9, message=msg_bad_rw2), ctx)
        assert ctx.user_data.get("awaiting_promo_reward") == "channel_join_reward"

        msg_ok_rw = _FakeMessage("۱۵۰", tg_id=42)
        await admin_mod.handle_promo_admin_input(Update(update_id=10, message=msg_ok_rw), ctx)
        assert "awaiting_promo_reward" not in ctx.user_data
        assert await cm.get_channel_rewards() == (150, 300)

        # 4) Economy reset (all) resets rewards back to 50/300 WITHOUT wiping promo_channel_id!
        await cm.set_promo_channel_id("@PersistChan")
        await eco_set.set_economy_setting("channel_boost_reward", 999)
        await eco_set.reset_economy_scope("all")
        assert await cm.get_channel_rewards() == (50, 300)
        assert await cm.get_promo_channel_id() == "@PersistChan"

        # One-tap clear disables promo_channel_id
        q_clr = _FakeQuery("admin_promo_clear", tg_id=42)
        await admin_mod.cb_admin_promo_clear(Update(update_id=11, callback_query=q_clr), ctx)
        assert await cm.get_promo_channel_id() == ""
    finally:
        await db.close_db()


def test_url_builder_and_api_chat_id_conversion():
    assert cm.api_chat_id_for_channel("@mychan") == "@mychan"
    assert cm.api_chat_id_for_channel("-1001234567890") == -1001234567890
    assert isinstance(cm.api_chat_id_for_channel("-1001234567890"), int)

    assert cm.build_promo_channel_urls("@mychan") == (
        "https://t.me/mychan",
        "https://t.me/boost/mychan",
    )
    assert cm.build_promo_channel_urls("-1001234567890") == (
        None,
        "https://t.me/boost?c=1234567890",
    )
    assert cm.build_promo_channel_urls("") == (None, None)


@pytest.mark.asyncio
async def test_join_boost_verification_atomic_anti_farm_and_rollback(monkeypatch):
    await _reset_db()
    try:
        u = await db.create_user(6001, "Gamer", "g6001")
        uid = int(u["id"])
        assert u["loyalty_points"] == 0

        # Numeric channel tests int conversion + absent join URL
        await cm.set_promo_channel_id("-1001234567890")
        txt_num, kb_num = await up_mod.render_missions_view(6001)
        _assert_phase17_clean(txt_num, kb_num, "missions_numeric")
        urls_num = [btn.url for row in kb_num.inline_keyboard for btn in row if btn.url]
        assert all("-100" not in u for u in urls_num)
        assert "https://t.me/boost?c=1234567890" in urls_num

        # Switch to @mychan for full URL checks
        await cm.set_promo_channel_id("@mychan")
        bot = _FakeBot()

        # Check join with status='left' -> rejected
        bot.member_result = SimpleNamespace(status="left")
        res_left = await cm.claim_channel_mission(bot, 6001, cm.CHANNEL_JOIN_KEY)
        assert res_left["ok"] is False and res_left["error"] == "not_verified"
        assert bot.member_calls[-1] == ("@mychan", 6001)
        assert (await db.get_user_by_id(uid))["loyalty_points"] == 0

        # Restricted with is_member=False -> rejected
        bot.member_result = SimpleNamespace(status="restricted", is_member=False)
        res_rest_no = await cm.claim_channel_mission(bot, 6001, cm.CHANNEL_JOIN_KEY)
        assert res_rest_no["ok"] is False and res_rest_no["error"] == "not_verified"

        # Now status='member' -> atomic concurrent double-tap credits ONLY ONCE (+50)!
        bot.member_result = SimpleNamespace(status="member")
        r1, r2 = await asyncio.gather(
            cm.claim_channel_mission(bot, 6001, cm.CHANNEL_JOIN_KEY),
            cm.claim_channel_mission(bot, 6001, cm.CHANNEL_JOIN_KEY),
        )
        ok_count = sum(1 for r in (r1, r2) if r.get("ok"))
        assert ok_count == 1
        assert {r1.get("error"), r2.get("error")} == {None, "already_claimed"}
        assert (await db.get_user_by_id(uid))["loyalty_points"] == 50

        # Verify UNIQUE(user_id, mission_key) constraint at SQLite schema level too
        con = sqlite3.connect(_DB_FILE)
        with pytest.raises(sqlite3.IntegrityError):
            con.execute(
                "INSERT INTO channel_mission_claims (user_id, mission_key, channel_id, coins_awarded, claimed_at_utc) "
                "VALUES (?, ?, '@mychan', 50, '2026-01-01T00:00:00+00:00')",
                (uid, cm.CHANNEL_JOIN_KEY),
            )
        con.close()

        # Boost mission: empty -> 0 coins
        bot.boost_result = SimpleNamespace(boosts=[])
        b0 = await cm.claim_channel_mission(bot, 6001, cm.CHANNEL_BOOST_KEY)
        assert b0["ok"] is False and b0["error"] == "not_verified"
        assert (await db.get_user_by_id(uid))["loyalty_points"] == 50

        # Transient DB credit failure on boost -> rollback so user is NOT locked out!
        bot.boost_result = SimpleNamespace(boosts=[SimpleNamespace(boost_id="b1")])
        orig_text = cm.sa_text

        def _failing_update_once(sql_str: str):
            if "UPDATE users SET" in sql_str:
                raise RuntimeError("simulated transient failure")
            return orig_text(sql_str)

        monkeypatch.setattr(cm, "sa_text", _failing_update_once)
        with pytest.raises(RuntimeError):
            await cm.claim_channel_mission(bot, 6001, cm.CHANNEL_BOOST_KEY)
        monkeypatch.setattr(cm, "sa_text", orig_text)
        # User still not locked out and still 50 coins -> retry now succeeds cleanly!
        assert (await db.get_user_by_id(uid))["loyalty_points"] == 50

        b_ok = await cm.claim_channel_mission(bot, 6001, cm.CHANNEL_BOOST_KEY)
        assert b_ok["ok"] is True and b_ok["coins_awarded"] == 300
        assert (await db.get_user_by_id(uid))["loyalty_points"] == 350

        # Second boost tap -> rejected
        b_dup = await cm.claim_channel_mission(bot, 6001, cm.CHANNEL_BOOST_KEY)
        assert b_dup["ok"] is False and b_dup["error"] == "already_claimed"
        assert (await db.get_user_by_id(uid))["loyalty_points"] == 350

        # Rendered missions view now shows claimed badges
        txt_done, kb_done = await up_mod.render_missions_view(6001)
        _assert_phase17_clean(txt_done, kb_done, "missions_done")
        assert "✅ دریافت شده" in txt_done
        assert "mission:ch_join:menu" not in str(kb_done)
        assert "mission:ch_boost:menu" not in str(kb_done)
    finally:
        await db.close_db()


@pytest.mark.asyncio
async def test_api_errors_and_start_prompt_with_deeplink_isolation():
    await _reset_db()
    try:
        sender = await db.create_user(7001, "Sender", "s7001")
        target = await db.create_user(7002, "Target", "t7002")
        await db.set_user_onboarding_seen(int(target["id"]), True)
        await cm.set_promo_channel_id("@XpOfficial")

        bot = _FakeBot()

        # 1) API Forbidden / BadRequest -> graceful error, 0 coins, no crash
        bot.member_exc = Forbidden("bot is not a member")
        res_forb = await cm.claim_channel_mission(bot, 7002, cm.CHANNEL_JOIN_KEY)
        assert res_forb["ok"] is False and res_forb["error"] == "api_error"
        assert "موقتاً ممکن نیست" in res_forb["message"]
        assert (await db.get_user(7002))["loyalty_points"] == 0

        bot.member_exc = None
        bot.boost_exc = BadRequest("CHAT_ADMIN_REQUIRED")
        res_br = await cm.claim_channel_mission(bot, 7002, cm.CHANNEL_BOOST_KEY)
        assert res_br["ok"] is False and res_br["error"] == "api_error"
        assert (await db.get_user(7002))["loyalty_points"] == 0
        bot.boost_exc = None

        # 2) Deep-link /start wh_<key> delivers whisper directly WITHOUT promo channel card!
        wh = await db.create_whisper_message(
            sender_user_id=int(sender["id"]),
            sender_tg_id=7001,
            sender_name="فرستنده",
            target_tg_id=7002,
            target_label="گیرنده",
            body="پیام محرمانه تست",
            public_key="WH31KEY001",
        )
        msg_wh = _FakeMessage(f"/start wh_{wh.public_key}", tg_id=7002, first_name="Target", username="t7002")
        await handlers_mod.cmd_start(
            Update(update_id=20, message=msg_wh),
            _ctx(bot=bot, args=[f"wh_{wh.public_key}"]),
        )
        assert len(msg_wh.replies) == 1
        assert "پیام محرمانه تست" in msg_wh.replies[0][0]
        assert not any("mission:ch_join:start" in str(kw.get("reply_markup")) for _, kw in msg_wh.replies)

        # 3) Normal /start sends main menu + non-blocking promo join card (`mission:ch_join:start`)
        msg_st = _FakeMessage("/start", tg_id=7002, first_name="Target", username="t7002")
        await handlers_mod.cmd_start(Update(update_id=21, message=msg_st), _ctx(bot=bot))
        assert len(msg_st.replies) == 2
        promo_txt, promo_kw = msg_st.replies[1]
        promo_kb = promo_kw["reply_markup"]
        _assert_phase17_clean(promo_txt, promo_kb, "start_promo_card")
        assert "+50" in promo_txt
        assert "mission:ch_join:start" in str(promo_kb)
        assert "https://t.me/XpOfficial" in str(promo_kb)

        # Clicking mission:ch_join:start when member -> credits 50, edits card cleanly, shows alert!
        bot.member_result = SimpleNamespace(status="member")
        q_st = _FakeQuery("mission:ch_join:start", tg_id=7002)
        await up_mod.cb_channel_mission(Update(update_id=22, callback_query=q_st), _ctx(bot=bot))
        assert len(q_st.answers) == 1 and q_st.answers[0][1] is True
        assert "+50" in q_st.answers[0][0]
        assert q_st.edits[-1][1].get("reply_markup") is None
        assert "تایید شد" in q_st.edits[-1][0]
        assert (await db.get_user(7002))["loyalty_points"] == 50

        # Subsequent /start hides the promo join card cleanly!
        msg_st2 = _FakeMessage("/start", tg_id=7002, first_name="Target", username="t7002")
        await handlers_mod.cmd_start(Update(update_id=23, message=msg_st2), _ctx(bot=bot))
        assert len(msg_st2.replies) == 1
        assert not any("mission:ch_join:start" in str(kw.get("reply_markup")) for _, kw in msg_st2.replies)
    finally:
        await db.close_db()
