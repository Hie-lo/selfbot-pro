"""
Phase 27 Tests:
  Admin-toggleable `free_games_without_session` (default False) for guest/non-session campaigns:
  1) Default False, SQLite persistence across cache clears, admin-only toggle UI & toast
  2) Toggle OFF preserves strict blocking for guests (`user is None`) & non-entitled users
  3) Toggle ON grants scoped GAME-ONLY access (`is_personal=True`, `cache_time <= 5`),
     allows `user is None` inline browse/play/finish without creating DB rows,
     shows `gm:hub` on main_menu_kb for non-connected users, keeps non-game features locked,
     and leaves wager games requiring DB account + coin balance
  4) Banned users remain strictly blocked even when toggle is ON
"""

import asyncio
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.TemporaryDirectory()
_DB_FILE = os.path.join(_TMP.name, "test_phase27.db")

os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_FILE.replace(os.sep, '/')}"

import bot.admin as admin_mod  # noqa: E402
import bot.handlers as handlers_mod  # noqa: E402
import bot.inline_games as ig_mod  # noqa: E402
import bot.keyboards as kb_mod  # noqa: E402
import core.entitlements as entitlements  # noqa: E402
import core.games_engine as ge  # noqa: E402
from database import db  # noqa: E402


async def _reset_db() -> None:
    await db.init_db()
    async with db._session() as s:
        from database.models import (
            AccountSession,
            FeatureToggle,
            SystemSetting,
            User,
            UserFeatureOverride,
        )
        from sqlalchemy import delete

        for tbl in (
            UserFeatureOverride,
            FeatureToggle,
            AccountSession,
            SystemSetting,
            User,
        ):
            await s.execute(delete(tbl))
    await db.set_free_games_without_session(False)


class _FakeQuery:
    def __init__(self, data: str, uid: int, *, first_name: str = "U", inline_message_id: str | None = None):
        self.data = data
        self.from_user = SimpleNamespace(id=uid, first_name=first_name, username=f"u{uid}", is_bot=False)
        self.inline_message_id = inline_message_id
        self.message = (
            None
            if inline_message_id
            else SimpleNamespace(chat_id=uid, message_id=901, chat=SimpleNamespace(id=uid, type="private"))
        )
        self.answers: list[tuple[str | None, bool]] = []
        self.edits: list[tuple[str, dict]] = []

    async def answer(self, text: str | None = None, show_alert: bool = False):
        self.answers.append((text, bool(show_alert)))

    async def edit_message_text(self, text: str, **kwargs):
        self.edits.append((text, kwargs))


class _FakeInlineQuery:
    def __init__(self, uid: int, query_text: str = "", *, first_name: str = "Guest"):
        self.from_user = SimpleNamespace(id=uid, first_name=first_name, username=None, is_bot=False)
        self.query = query_text
        self.answered: list[dict] = []

    async def answer(self, results, **kwargs):
        self.answered.append({"results": list(results), "kwargs": kwargs})


def test_phase27_admin_toggle_persistence_and_guard():
    async def run():
        await _reset_db()
        ge._games_by_id.clear()
        ge._game_id_by_msg_key.clear()
        ge._cancelled_msg_keys.clear()

        # 1) Default is False
        assert await db.is_free_games_without_session_enabled() is False
        adm_kb_off = str(kb_mod.admin_menu_kb(free_games_no_session=False))
        assert "admin_toggle_free_games" in adm_kb_off
        assert "🔴 خاموش" in adm_kb_off

        # Non-admin blocked cleanly
        q_non = _FakeQuery("admin_toggle_free_games", 9001)
        await admin_mod.cb_admin_toggle_free_games(
            SimpleNamespace(callback_query=q_non, effective_user=q_non.from_user),
            SimpleNamespace(user_data={}),
        )
        assert q_non.answers[-1][1] is True
        assert await db.is_free_games_without_session_enabled() is False

        # Admin toggles False -> True
        adm_id = int(admin_mod.ADMIN_TELEGRAM_ID or 42)
        q_on = _FakeQuery("admin_toggle_free_games", adm_id)
        await admin_mod.cb_admin_toggle_free_games(
            SimpleNamespace(callback_query=q_on, effective_user=q_on.from_user),
            SimpleNamespace(user_data={}),
        )
        assert "🟢 روشن" in (q_on.answers[-1][0] or "")
        assert await db.is_free_games_without_session_enabled() is True
        assert "🟢 روشن" in str(q_on.edits[-1][1]["reply_markup"])

        # Clear RAM cache -> persists in SQLite
        db._FREE_GAMES_WITHOUT_SESSION_CACHE = None
        assert await db.is_free_games_without_session_enabled() is True

        # Admin toggles True -> False
        q_off = _FakeQuery("admin_toggle_free_games", adm_id)
        await admin_mod.cb_admin_toggle_free_games(
            SimpleNamespace(callback_query=q_off, effective_user=q_off.from_user),
            SimpleNamespace(user_data={}),
        )
        assert "🔴 خاموش" in (q_off.answers[-1][0] or "")
        db._FREE_GAMES_WITHOUT_SESSION_CACHE = None
        assert await db.is_free_games_without_session_enabled() is False

    asyncio.run(run())


def test_phase27_scoped_guest_and_non_session_game_access():
    async def run():
        await _reset_db()
        ge._games_by_id.clear()
        ge._game_id_by_msg_key.clear()
        ge._cancelled_msg_keys.clear()

        guest_tg = 99100
        # Registered user without session/sub & with inline_games denied in overrides
        u_nosess = await db.create_user(99101, "NoSess", "nosess")
        await db.set_user_feature_override(u_nosess["id"], "inline_games", "deny")
        u_banned = await db.create_user(99102, "Banned", "ban")
        await db.set_user_banned(99102, True)

        # ── A) Toggle OFF: strict gating preserved ──
        iq_off = _FakeInlineQuery(guest_tg, "عادی", first_name="NewGuest")
        await ig_mod.inline_game_query(SimpleNamespace(inline_query=iq_off), SimpleNamespace(bot=SimpleNamespace(username="selfer_pro_bot")))
        assert len(iq_off.answered) == 1
        assert [a.id for a in iq_off.answered[0]["results"]] == ["gm-bj-guest"]
        assert await db.get_user(guest_tg) is None  # no junk DB row

        q_hub_off = _FakeQuery("gm:hub", 99101)
        await ig_mod.cb_inline_games(SimpleNamespace(callback_query=q_hub_off), SimpleNamespace(user_data={}))
        assert q_hub_off.answers[-1][1] is True
        assert "فعال نیست" in (q_hub_off.answers[-1][0] or "")

        kb_off = await handlers_mod.main_kb_for_user(99101, has_account=False, db_user_id=u_nosess["id"])
        assert "gm:hub" not in str(kb_off)

        # ── B) Toggle ON: Scoped GAME-ONLY access ──
        await db.set_free_games_without_session(True)

        # B1) Main menu exposes `🎮 بازی‌ها` for non-connected user; non-game features remain LOCKED
        kb_on = await handlers_mod.main_kb_for_user(99101, has_account=False, db_user_id=u_nosess["id"])
        assert "gm:hub" in str(kb_on)
        assert await entitlements.is_feature_allowed(u_nosess["id"], "ai_reply") is False
        assert await entitlements.is_feature_allowed(u_nosess["id"], "forward_channel") is False
        assert await entitlements.is_feature_allowed(u_nosess["id"], "channel_monitor") is False
        assert await entitlements.is_feature_allowed(u_nosess["id"], "joiner") is False

        # B2) Non-connected user can open gm:hub cleanly
        q_hub_on = _FakeQuery("gm:hub", 99101)
        await ig_mod.cb_inline_games(SimpleNamespace(callback_query=q_hub_on), SimpleNamespace(user_data={}))
        assert len(q_hub_on.edits) == 1
        assert "بازی‌های گروهی" in q_hub_on.edits[-1][0]

        # B3) Brand-new guest (user is None) gets popup & inline games with is_personal=True, cache_time <= 5, ZERO DB row created!
        iq_pop = _FakeInlineQuery(guest_tg, "", first_name="NewGuest")
        await ig_mod.inline_popup_launcher(SimpleNamespace(inline_query=iq_pop), SimpleNamespace(bot=SimpleNamespace(username="selfer_pro_bot")))
        assert iq_pop.answered[0]["kwargs"]["is_personal"] is True
        assert iq_pop.answered[0]["kwargs"]["cache_time"] <= 5
        assert any(a.id == "hub_classic" for a in iq_pop.answered[0]["results"])
        assert await db.get_user(guest_tg) is None

        iq_cls = _FakeInlineQuery(guest_tg, "عادی", first_name="NewGuest")
        await ig_mod.inline_game_query(SimpleNamespace(inline_query=iq_cls), SimpleNamespace(bot=SimpleNamespace(username="selfer_pro_bot")))
        assert iq_cls.answered[0]["kwargs"]["is_personal"] is True
        assert iq_cls.answered[0]["kwargs"]["cache_time"] <= 5
        assert any(a.id == f"gm-sp--{guest_tg}" for a in iq_cls.answered[0]["results"])
        assert await db.get_user(guest_tg) is None

        # B4) Guest can navigate inline hub, launch Connect 4, opponent joins, and finish cleanly (no reward crash)
        q_hp_cls = _FakeQuery(f"gm:hp:cls:{guest_tg}", guest_tg, first_name="NewGuest", inline_message_id="im_p27_1")
        await ig_mod.cb_inline_games(SimpleNamespace(callback_query=q_hp_cls), SimpleNamespace(user_data={}))
        assert f"gm:hp:c4:{guest_tg}" in str(q_hp_cls.edits[-1][1]["reply_markup"])

        q_hp_c4 = _FakeQuery(f"gm:hp:c4:{guest_tg}", guest_tg, first_name="NewGuest", inline_message_id="im_p27_1")
        await ig_mod.cb_inline_games(SimpleNamespace(callback_query=q_hp_c4), SimpleNamespace(user_data={}))
        assert f"gm:c4:j:-{guest_tg}" in str(q_hp_c4.edits[-1][1]["reply_markup"])

        # Player 2 joins the guest-hosted Connect 4 lobby -> game starts cleanly!
        q_c4_j = _FakeQuery(f"gm:c4:j:-{guest_tg}", 99103, first_name="OppGuest", inline_message_id="im_p27_1")
        await ig_mod.cb_inline_games(SimpleNamespace(callback_query=q_c4_j), SimpleNamespace(user_data={}))
        assert len(q_c4_j.edits) >= 1
        assert "چهار در یک ردیف" in q_c4_j.edits[-1][0]

        # Guest launches Free Mines (bet=0) and opens a cell cleanly without DB user row
        q_mnf = _FakeQuery(f"gm:mn:g:0:5:-{guest_tg}", guest_tg, first_name="NewGuest", inline_message_id="im_p27_mn")
        await ig_mod.cb_inline_games(SimpleNamespace(callback_query=q_mnf), SimpleNamespace(user_data={}))
        assert "مین‌روب" in q_mnf.edits[-1][0]
        assert await db.get_user(guest_tg) is None

        # B5) Wager games for guest (`user is None`) / 0-coin user fail gracefully without crashing or granting coins
        q_bet_guest = _FakeQuery(f"bet:st:bj:{guest_tg}:abc12345:25", guest_tg, first_name="NewGuest", inline_message_id="im_p27_bet")
        await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_bet_guest), SimpleNamespace(user_data={}, bot=SimpleNamespace(username="selfer_pro_bot")))
        assert q_bet_guest.answers[-1][1] is True
        assert "/start" in (q_bet_guest.answers[-1][0] or "")

        q_hp_bj = _FakeQuery(f"gm:hp:bj:{guest_tg}", guest_tg, first_name="NewGuest", inline_message_id="im_p27_bj")
        await ig_mod.cb_inline_games(SimpleNamespace(callback_query=q_hp_bj), SimpleNamespace(user_data={}))
        assert q_hp_bj.answers[-1][1] is True

        # B6) BANNED user STILL blocked everywhere even when toggle is ON!
        iq_ban = _FakeInlineQuery(99102, "عادی", first_name="Banned")
        await ig_mod.inline_game_query(SimpleNamespace(inline_query=iq_ban), SimpleNamespace(bot=SimpleNamespace(username="selfer_pro_bot")))
        assert iq_ban.answered[0]["results"] == []

        iq_ban_pop = _FakeInlineQuery(99102, "", first_name="Banned")
        await ig_mod.inline_popup_launcher(SimpleNamespace(inline_query=iq_ban_pop), SimpleNamespace(bot=SimpleNamespace(username="selfer_pro_bot")))
        assert iq_ban_pop.answered[0]["results"] == []

        q_ban_hub = _FakeQuery("gm:hub", 99102)
        await ig_mod.cb_inline_games(SimpleNamespace(callback_query=q_ban_hub), SimpleNamespace(user_data={}))
        assert q_ban_hub.answers[-1][1] is True
        assert "مسدود" in (q_ban_hub.answers[-1][0] or "")

    asyncio.run(run())
