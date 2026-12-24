"""
Phase 18A Tests:
  1) Stdlib-only core/economy_config.py + 6-tier wiring (DB + Betting + Loyalty)
  2) Pre-18A legacy SQLite early schema-column sync + idempotent migration_v18a_economy_and_locks
  3) Tehran daily game cap + tier multiplier order + bonus_cap + unified tehran_day_key readers/writers
  4) Legacy Mines exploit closure (L1..L6 bet/payout/net caps, auto-cashout ceiling, bomb loss stat, free-play bypass)
  5) Atomic AI Token coin-shop sink + up:shop rendering at L6 + up:buy_tok dispatch + Phase 17 HTML/BiDi checks
"""

from __future__ import annotations

import ast
import asyncio
import os
import pathlib
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
import re
from types import SimpleNamespace
import unicodedata

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_TMP = tempfile.TemporaryDirectory()
_DB_FILE = os.path.join(_TMP.name, "test_phase18a.db")

os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")
os.environ["DB_PATH"] = _DB_FILE
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_FILE.replace(os.sep, '/')}"

from sqlalchemy import select  # noqa: E402

from bot import inline_games as ig_mod  # noqa: E402
from bot import user_profile as up_mod  # noqa: E402
from core import betting_engine as be  # noqa: E402
from core import economy_config as eco  # noqa: E402
from core import entitlements as ent  # noqa: E402
from core import games_engine as ge  # noqa: E402
from core import loyalty  # noqa: E402
from database import db  # noqa: E402
from database.models import (  # noqa: E402
    GlobalFeatureFlag,
    SystemSetting,
    UserDailyBetStat,
    UserDailyGameStat,
)


async def _reset_fresh_db() -> None:
    await db.close_db()
    if os.path.exists(_DB_FILE):
        os.remove(_DB_FILE)
    await db.init_db()


def _assert_html_and_rtl(text: str, label: str) -> None:
    allowed = {"b", "strong", "i", "em", "u", "ins", "s", "strike", "del", "code", "pre", "a", "blockquote", "tg-spoiler", "tg-emoji"}

    class _P(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=False)
            self.stack: list[str] = []
            self.errs: list[str] = []

        def handle_starttag(self, tag, attrs):
            tl = tag.lower()
            if tl not in allowed:
                self.errs.append(f"bad tag <{tag}>")
            self.stack.append(tl)

        def handle_endtag(self, tag):
            tl = tag.lower()
            if not self.stack or self.stack.pop() != tl:
                self.errs.append(f"mismatch </{tag}>")

        def handle_data(self, data):
            if "<" in data:
                self.errs.append(f"raw < in {data[:30]!r}")

    p = _P()
    p.feed(text)
    p.close()
    assert not p.stack and not p.errs, f"{label}: {p.stack} / {p.errs}"

    fa_re = re.compile(r"[\u0600-\u06FF]")
    tag_re = re.compile(r"</?[a-zA-Z][^>]*>")
    for i, ln in enumerate(text.splitlines(), 1):
        if fa_re.search(ln):
            clean = tag_re.sub("", ln)
            b = next((unicodedata.bidirectional(c) for c in clean if unicodedata.bidirectional(c) in ("L", "R", "AL")), None)
            assert b != "L", f"{label} line {i} LTR flip: {ln!r}"


class _FakeQuery:
    def __init__(self, data: str, tg_id: int, *, first_name: str = "User", inline_message_id: str | None = None):
        self.data = data
        self.from_user = SimpleNamespace(id=tg_id, first_name=first_name, username=f"u{tg_id}")
        self.inline_message_id = inline_message_id
        self.message = SimpleNamespace(chat_id=tg_id, message_id=101)
        self.answers: list[tuple[str | None, bool]] = []
        self.edits: list[tuple[str, object]] = []

    async def answer(self, text: str | None = None, show_alert: bool = False):
        self.answers.append((text, show_alert))

    async def edit_message_text(self, text: str, reply_markup=None, **_kw):
        self.edits.append((text, reply_markup))


class _Ctx:
    def __init__(self):
        self.user_data: dict = {}
        self.bot = SimpleNamespace(username="selfer_pro_bot")


def _cb_upd(q: _FakeQuery):
    return SimpleNamespace(effective_user=q.from_user, callback_query=q)


# ═══════════════════════════════════════════════════
# 1) STDLIB-ONLY & 6-TIER CONFIG WIRING
# ═══════════════════════════════════════════════════


def test_economy_config_stdlib_only_and_wiring():
    src = (ROOT / "core" / "economy_config.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                assert top not in ("database", "core", "bot", "plugins", "i18n"), f"Forbidden import: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            mod = (node.module or "").split(".")[0]
            assert mod not in ("database", "core", "bot", "plugins", "i18n"), f"Forbidden importFrom: {node.module}"

    assert sorted(eco.TIER_ECONOMY.keys()) == [1, 2, 3, 4, 5, 6]
    assert eco.get_tier_economy(0).tier_order == 1
    assert eco.get_tier_economy(99).tier_order == 6
    assert len(eco.DEFAULT_FEATURE_POINT_LOCKS) == 12

    expected_costs = [0, 7000, 2700, 3600, 4800, 6000]
    assert [mp for _, _, _, mp, _ in db.DEFAULT_LOYALTY_TIERS] == expected_costs

    seen_caps = set()
    for order in range(1, 7):
        prof = eco.get_tier_economy(order)
        pol = be.get_bet_tier_policy(order)
        assert pol.level == order
        assert pol.min_bet == prof.bet_min
        assert pol.max_bet == prof.bet_max
        assert pol.presets == prof.bet_presets
        assert pol.max_payout_per_game == prof.bet_max_payout
        assert pol.daily_net_profit_cap == prof.bet_daily_net_cap
        seen_caps.add(pol.daily_net_profit_cap)
    assert len(seen_caps) == 6


# ═══════════════════════════════════════════════════
# 2) PRE-18A LEGACY SQLITE MIGRATION & CACHE INVALIDATION
# ═══════════════════════════════════════════════════


def test_legacy_pre18a_migration_idempotent_and_preserves_custom_prices():
    async def run():
        await db.close_db()
        if os.path.exists(_DB_FILE):
            os.remove(_DB_FILE)

        # Create authentic pre-18A SQLite DB WITHOUT ai_token_shop_day, ai_token_shop_count, bonus_cap
        con = sqlite3.connect(_DB_FILE)
        con.executescript(
            """
            CREATE TABLE users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id BIGINT NOT NULL UNIQUE,
                phone_enc TEXT,
                phone_hash VARCHAR(64),
                username VARCHAR(255) DEFAULT '',
                first_name VARCHAR(255) DEFAULT '',
                plan VARCHAR(20) DEFAULT 'free',
                plan_expires_at TEXT,
                is_active BOOLEAN DEFAULT 1,
                is_banned BOOLEAN DEFAULT 0,
                has_ai_access BOOLEAN DEFAULT 0,
                has_ai_prompt_access BOOLEAN DEFAULT 0,
                tier_slug VARCHAR(16) DEFAULT 'starter',
                loyalty_points INTEGER DEFAULT 0,
                activity_points_total INTEGER DEFAULT 0,
                activity_points_today INTEGER DEFAULT 0,
                activity_points_day VARCHAR(10),
                loyalty_months INTEGER DEFAULT 0,
                renewal_streak INTEGER DEFAULT 0,
                referral_count INTEGER DEFAULT 0,
                last_renewal_at FLOAT,
                ai_tokens INTEGER DEFAULT 0,
                activity_tokens_today INTEGER DEFAULT 0,
                activity_tokens_day VARCHAR(10),
                highest_rewarded_tier_order INTEGER DEFAULT 1,
                has_seen_onboarding BOOLEAN DEFAULT 0,
                trial_used BOOLEAN DEFAULT 0,
                referred_by_user_id INTEGER,
                referral_rewarded BOOLEAN DEFAULT 0,
                language VARCHAR(5) DEFAULT 'fa',
                created_at TEXT,
                last_seen_at TEXT
            );
            CREATE TABLE global_feature_flags (
                feature_key VARCHAR(32) PRIMARY KEY,
                enabled BOOLEAN DEFAULT 1,
                is_point_locked BOOLEAN DEFAULT 0 NOT NULL,
                unlock_point_cost INTEGER DEFAULT 0 NOT NULL
            );
            CREATE TABLE user_daily_game_stats (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                day_key VARCHAR(10) NOT NULL,
                points_earned INTEGER DEFAULT 0 NOT NULL,
                games_rewarded INTEGER DEFAULT 0 NOT NULL,
                host_bonuses_count INTEGER DEFAULT 0 NOT NULL,
                UNIQUE(user_id, day_key)
            );
            CREATE TABLE system_settings (
                key VARCHAR(64) PRIMARY KEY,
                value TEXT NOT NULL
            );
            INSERT INTO users (id, telegram_id, first_name, tier_slug, loyalty_points) VALUES (1, 1001, 'LegacyU', 'active', 500);
            INSERT INTO global_feature_flags (feature_key, enabled, is_point_locked, unlock_point_cost) VALUES
                ('translate', 1, 0, 0),
                ('anti_delete', 1, 1, 999),
                ('sticker_convert', 1, 0, 0),
                ('dice', 1, 0, 0),
                ('ai_reply', 1, 0, 0),
                ('ai_prompt', 1, 0, 0),
                ('emoji_id', 1, 0, 0);
            INSERT INTO system_settings (key, value) VALUES
                ('migration_v6a_applied', '1'),
                ('migration_v7_name_clock', '1'),
                ('migration_v9_games_and_economy', '1'),
                ('migration_v10_user_profile', '1'),
                ('migration_v10_5_referral_dual', '1'),
                ('migration_v14_content_pool', '1'),
                ('migration_v16_betting_escrow', '1');
            """
        )
        con.commit()
        con.close()

        # Populate stale cache entry before init_db()
        ent._put_cached_snapshot(
            1,
            ent._UserEntitlementSnapshot(
                loaded_at=999999999.0,
                exists=True,
                is_admin=False,
                tier_slug="active",
                global_flags={"translate": (True, False, 0)},
                tier_features={"translate": True},
                overrides={},
                purchased_features=frozenset(),
            ),
        )
        assert 1 in ent._CACHE

        await db.init_db()
        await db.init_db()  # idempotent 2nd run

        assert 1 not in ent._CACHE  # cache invalidated!
        flags = await db.list_global_feature_flags_full()
        # Exact 10 defaults locked (anti_delete custom price 999 preserved!)
        for fkey, expected_cost in eco.DEFAULT_FEATURE_POINT_LOCKS.items():
            assert flags[fkey]["is_point_locked"] is True
            expected = 999 if fkey == "anti_delete" else expected_cost
            assert flags[fkey]["unlock_point_cost"] == expected
        # Untouched features remain unlocked
        for untouched in ("dice", "heart_animation", "anti_edit", "ai_reply", "ai_prompt", "emoji_id"):
            assert flags[untouched]["is_point_locked"] is False
            assert flags[untouched]["unlock_point_cost"] == 0

        # Early ALTER TABLE columns usable immediately
        u = await db.get_user_by_id(1)
        assert u is not None and u["ai_token_shop_day"] == "" and u["ai_token_shop_count"] == 0
        async with db.get_session_factory()() as s:
            m = await s.get(SystemSetting, "migration_v18a_economy_and_locks")
            assert m is not None and m.value == "1"
        # Direct purchase with NULL ai_tokens (nullable on legacy migrated schema) verifies COALESCE
        async with loyalty._tx() as s:
            from sqlalchemy import text as sa_text
            await s.execute(sa_text("UPDATE users SET ai_tokens = NULL WHERE id = 1"))
        res_null = await loyalty.purchase_ai_tokens_with_coins(1001, 1)
        assert res_null["ok"] is True and res_null["ai_tokens"] == 1 and res_null["new_balance"] == 300

    asyncio.run(run())


# ═══════════════════════════════════════════════════
# 3) GAME CAPS, TIER MULTIPLIER & TEHRAN RESET UNIFICATION
# ═══════════════════════════════════════════════════


def test_tehran_game_caps_multiplier_order_and_bonus_cap():
    async def run():
        await _reset_fresh_db()
        # UTC 21:00 = 00:30 Tehran NEXT day!
        utc_21 = datetime(2026, 7, 10, 21, 0, tzinfo=timezone.utc)
        tehran_k = be.tehran_day_key(utc_21)
        assert tehran_k == "2026-07-11"

        u1 = await db.create_user(2001, "L1", "l1")
        u2 = await db.create_user(2002, "L2", "l2")
        await db.update_user(2002, tier_slug="active")
        u6 = await db.create_user(2006, "L6", "l6")
        await db.update_user(2006, tier_slug="vip")

        # L2 multiplier = 1.25x -> 35 * 1.25 = 43.75 -> round = 44
        r_l2 = await loyalty.grant_game_reward(
            2002, 35, game_type="c4", won=True, is_host=False, opponent_key="opp:1", now_ts=utc_21
        )
        assert r_l2["awarded"] == 44 and r_l2["daily_cap"] == 300

        # Profile summary reader uses identical tehran_day_key()
        summary = await loyalty.get_user_profile_summary(u2["id"])
        # Note: if local clock isn't 2026-07-11, verify DB row day_key directly + summary call on today
        async with db.get_session_factory()() as s:
            row = await s.scalar(
                select(UserDailyGameStat).where(
                    UserDailyGameStat.user_id == u2["id"],
                    UserDailyGameStat.day_key == tehran_k,
                )
            )
            assert row is not None and row.points_earned == 44
        assert "daily_game_earned" in summary and "daily_game_cap" in summary

        # Host cap = 5; after 5 host bonuses, strip host_bonus BEFORE applying 2.25x multiplier!
        for i in range(5):
            rh = await loyalty.grant_game_reward(
                2006, 20, game_type="spyfall", won=False, is_host=True,
                host_bonus_portion=20, opponent_key=f"o:{i}", now_ts=utc_21
            )
            assert rh["awarded"] == round(20 * 2.25)  # 45 each
        # 6th game: raw=55 (35 win + 20 host) -> host stripped to 35 -> round(35 * 2.25) = 79!
        r6 = await loyalty.grant_game_reward(
            2006, 55, game_type="spyfall", won=True, is_host=True,
            host_bonus_portion=20, opponent_key="o:6", now_ts=utc_21
        )
        assert r6["awarded"] == round(35 * 2.25)  # 79

        # bonus_cap extends base_game_daily_cap
        async with loyalty._tx() as s:
            from sqlalchemy import update as sa_upd
            await s.execute(
                sa_upd(UserDailyGameStat)
                .where(UserDailyGameStat.user_id == u2["id"], UserDailyGameStat.day_key == tehran_k)
                .values(bonus_cap=50, points_earned=290)
            )
        r_boost = await loyalty.grant_game_reward(
            2002, 55, game_type="rps", won=True, is_host=False, opponent_key="o:boost", now_ts=utc_21
        )
        assert r_boost["daily_cap"] == 350 and r_boost["awarded"] == 60

        # Pairwise cap = 3 (4th against same opponent blocked)
        for j in range(3):
            rj = await loyalty.grant_game_reward(
                2001, 20, game_type="c4", won=True, is_host=False, opponent_key="same:opp", now_ts=utc_21
            )
            assert rj["awarded"] == 20
        r4 = await loyalty.grant_game_reward(
            2001, 20, game_type="c4", won=True, is_host=False, opponent_key="same:opp", now_ts=utc_21
        )
        assert r4["awarded"] == 0 and r4["reason"] == "pairwise_cap"

    asyncio.run(run())


# ═══════════════════════════════════════════════════
# 4) LEGACY MINES EXPLOIT CLOSURE
# ═══════════════════════════════════════════════════


def test_mines_tier_caps_auto_cashout_loss_and_freeplay():
    async def run():
        await _reset_fresh_db()
        u1 = await db.create_user(3001, "L1Miner", "m1")
        u6 = await db.create_user(3006, "L6Miner", "m6")
        await db.update_user(3006, tier_slug="vip")
        await loyalty.adjust_user_loyalty_points(u1["id"], 1000)
        await loyalty.adjust_user_loyalty_points(u6["id"], 20_000)

        # L1 rejects bet > 25 (e.g. 50 / 500) and accepts 25
        for bad_bet in (50, 500):
            try:
                await loyalty.place_mines_bet(3001, bad_bet)
                raise AssertionError(f"L1 must reject bet {bad_bet}")
            except ValueError:
                pass
            q_bad = _FakeQuery(f"gm:mn:g:{bad_bet}:5:{u1['id']}", 3001, inline_message_id=f"mk_bad_{bad_bet}")
            await ig_mod.cb_inline_games(_cb_upd(q_bad), _Ctx())
            assert q_bad.answers[-1][1] is True and ge.get_game_by_msg_key(f"mk_bad_{bad_bet}") is None

        # Payout clamping: L1 capped at 150, L6 capped at 11250
        assert ge.calc_mines_payout(25, 12, 10, max_payout=150) == 150
        assert ge.calc_mines_payout(750, 12, 10, max_payout=11250) == 11250
        assert ge.calc_mines_payout(0, 12, 10, max_payout=150) == 0

        # settle_mines_cashout with bet=0 is clean no-op
        noop_res = await loyalty.settle_mines_cashout(3001, 100, bet=0, is_win=True)
        assert noop_res["ok"] is False and noop_res["payout_amount"] == 0
        assert (await db.get_user_by_id(u1["id"]))["loyalty_points"] == 1000

        # Auto-cashout on paid game when hitting tier ceiling (150) + double-click guard
        mk_l1 = "mk_l1_ceil"
        await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:g:25:12:{u1['id']}", 3001, inline_message_id=mk_l1)), _Ctx())
        gm1 = ge.get_game_by_msg_key(mk_l1)
        assert gm1 is not None and gm1.max_payout_cap == 150
        safe_tiles = [i for i in range(25) if i not in gm1.mine_positions]
        for idx in safe_tiles:
            if gm1.finished:
                break
            await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:o:{gm1.game_id}:{idx}", 3001, inline_message_id=mk_l1)), _Ctx())
        assert gm1.finished and gm1.settled and gm1.cashed_out and gm1.payout_amount == 150
        assert (await db.get_user_by_id(u1["id"]))["loyalty_points"] == 1000 - 25 + 150

        # Double cashout after auto-cashout never pays again
        await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:w:{gm1.game_id}", 3001, inline_message_id=mk_l1)), _Ctx())
        assert (await db.get_user_by_id(u1["id"]))["loyalty_points"] == 1000 - 25 + 150

        # Bomb loss calls record_mines_loss & writes UserDailyBetStat keyed by telegram_id!
        mk_boom = "mk_l1_boom"
        await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:g:25:5:{u1['id']}", 3001, inline_message_id=mk_boom)), _Ctx())
        g_boom = ge.get_game_by_msg_key(mk_boom)
        m_idx = next(iter(g_boom.mine_positions))
        await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:o:{g_boom.game_id}:{m_idx}", 3001, inline_message_id=mk_boom)), _Ctx())
        stat1 = await db.get_user_daily_bet_stat(3001, be.tehran_day_key())
        assert stat1["games_played"] == 2
        assert stat1["net_profit"] == (150 - 25) - 25  # +100

        # Once L1 reaches net_profit >= 150, next paid Mines bet is blocked!
        async with db.get_session_factory()() as s:
            from sqlalchemy import update as sa_upd
            await s.execute(
                sa_upd(UserDailyBetStat)
                .where(UserDailyBetStat.user_id == 3001, UserDailyBetStat.day_key == be.tehran_day_key())
                .values(net_profit=150)
            )
            await s.commit()
        try:
            await loyalty.place_mines_bet(3001, 25)
            raise AssertionError("Should reject bet once daily_net_profit_cap reached")
        except ValueError as e:
            assert "daily_cap_reached" in str(e) or "سقف" in str(e)

        # Free Play STILL works even when daily bet cap reached and balance is 0!
        mk_fp = "mk_l1_fp_after_cap"
        await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:g:0:12:{u1['id']}", 3001, inline_message_id=mk_fp)), _Ctx())
        g_fp = ge.get_game_by_msg_key(mk_fp)
        assert g_fp is not None and g_fp.is_free_play and g_fp.max_payout_cap is None
        for idx in [i for i in range(25) if i not in g_fp.mine_positions]:
            await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:o:{g_fp.game_id}:{idx}", 3001, inline_message_id=mk_fp)), _Ctx())
        assert g_fp.finished and g_fp.payout_amount == 0

        # L6 accepts 750 bet & settles clamped at 11,250
        p6 = await loyalty.place_mines_bet(3006, 750)
        assert p6["max_payout_per_game"] == 11250
        s6 = await loyalty.settle_mines_cashout(3006, 50_000, bet=750, is_win=True)
        assert s6["payout_amount"] == 11250

    asyncio.run(run())


# ═══════════════════════════════════════════════════
# 5) AI TOKEN SHOP & L6 UI HYGIENE
# ═══════════════════════════════════════════════════


def test_ai_token_shop_atomic_caps_rollover_and_l6_ui():
    async def run():
        await _reset_fresh_db()
        u1 = await db.create_user(4001, "L1Buyer", "b1")
        u2 = await db.create_user(4002, "L2Buyer", "b2")
        await db.update_user(4002, tier_slug="active")
        u6 = await db.create_user(4006, "L6Buyer", "b6")
        await db.update_user(4006, tier_slug="vip")

        await loyalty.adjust_user_loyalty_points(u1["id"], 1000)
        await loyalty.adjust_user_loyalty_points(u2["id"], 1000)
        await loyalty.adjust_user_loyalty_points(u6["id"], 5000)

        # L1 rejected
        res_l1 = await loyalty.purchase_ai_tokens_with_coins(4001, 1)
        assert res_l1["ok"] is False and res_l1["error"] == "tier_locked"

        # L2 cap = 1/day
        day_a = datetime(2026, 7, 10, 19, 0, tzinfo=timezone.utc)   # 22:30 Tehran Jul 10
        day_b = datetime(2026, 7, 10, 21, 0, tzinfo=timezone.utc)   # 00:30 Tehran Jul 11
        ok_a = await loyalty.purchase_ai_tokens_with_coins(4002, 1, now_utc=day_a)
        assert ok_a["ok"] is True and ok_a["new_balance"] == 800 and ok_a["ai_tokens"] == 1
        cap_a = await loyalty.purchase_ai_tokens_with_coins(4002, 1, now_utc=day_a)
        assert cap_a["ok"] is False and cap_a["error"] == "daily_token_cap_reached"
        # Tehran midnight rollover resets quota
        ok_b = await loyalty.purchase_ai_tokens_with_coins(4002, 1, now_utc=day_b)
        assert ok_b["ok"] is True and ok_b["new_balance"] == 600 and ok_b["ai_tokens"] == 2

        # Insufficient balance leaves coins & tokens untouched
        u_poor = await db.create_user(4009, "PoorL2", "pl2")
        await db.update_user(4009, tier_slug="active", loyalty_points=100)
        res_poor = await loyalty.purchase_ai_tokens_with_coins(4009, 1)
        assert res_poor["ok"] is False and res_poor["error"] == "insufficient_balance"
        assert (await db.get_user_by_id(u_poor["id"]))["loyalty_points"] == 100

        # L6 with 0 remaining locked features STILL renders AI Token Exchange in up:shop!
        for fkey in eco.DEFAULT_FEATURE_POINT_LOCKS:
            await db.set_global_feature_point_lock(fkey, False, 0)
        assert await ent.list_purchasable_features(u6["id"]) == []

        shop_txt6, shop_kb6 = await up_mod._build_point_shop_view(u6["id"])
        assert "تبدیل سکه به توکن هوش مصنوعی" in shop_txt6
        assert "up:buy_tok:1" in str(shop_kb6) and "up:buy_tok:3" in str(shop_kb6)
        _assert_html_and_rtl(shop_txt6, "up:shop L6")

        # L1 shop HTML/BiDi check & notice
        shop_txt1, shop_kb1 = await up_mod._build_point_shop_view(u1["id"])
        assert "خرید توکن هوش مصنوعی در سطح فعلی فعال نیست." in shop_txt1 and "up:buy_tok" not in str(shop_kb1)
        _assert_html_and_rtl(shop_txt1, "up:shop L1")

        # 2-step callback dispatch for up:buy_tok:1 -> confirm card -> up:buy_tokc:1 executes
        q_tok_pre = _FakeQuery("up:buy_tok:1", 4006)
        await up_mod.cb_user_profile_actions(_cb_upd(q_tok_pre), _Ctx())
        assert "up:buy_tokc:1" in str(q_tok_pre.edits[-1][1])
        assert (await db.get_user_by_id(u6["id"]))["ai_tokens"] == 0
        q_tok = _FakeQuery("up:buy_tokc:1", 4006)
        await up_mod.cb_user_profile_actions(_cb_upd(q_tok), _Ctx())
        assert q_tok.answers[-1][1] is False and "توکن" in q_tok.answers[-1][0]
        assert (await db.get_user_by_id(u6["id"]))["ai_tokens"] == 1
        assert (await db.get_user_by_id(u6["id"]))["loyalty_points"] == 4800

    asyncio.run(run())
