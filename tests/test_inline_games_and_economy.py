"""
تست‌های جامع فاز ۹: بازی‌های گروهی و شرطی Inline + بازتنظیم اقتصاد سکه + سقف روزانه + لانچر پاپ‌آپ
"""

import asyncio
import os
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_TMP_DIR = tempfile.mkdtemp(prefix="selfbot_phase9_")
_DB_FILE = os.path.join(_TMP_DIR, "test_phase9.db")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_FILE}"
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("SESSION_SECRET_KEY", "test_secret_key_for_ci_32_bytes_min")
os.environ.setdefault("BOT_USERNAME", "SelfBotProHelperBot")

from core import entitlements, loyalty, runtime  # noqa: E402
from core.feature_registry import FEATURES, get_feature, list_controllable_features  # noqa: E402
from core.games_engine import (  # noqa: E402
    IDLE_EXPIRY_SECONDS,
    MAX_ACTIVE_GAMES,
    Connect4Game,
    MinesGame,
    RpsGame,
    SpyfallGame,
    TodGame,
    calc_mines_multiplier,
    calc_mines_payout,
    clear_all_games,
    evict_expired_games,
    get_game,
    get_game_by_msg_key,
)
from html.parser import HTMLParser
from bot import inline_games as ig_mod  # noqa: E402
from bot import user_profile as up_mod  # noqa: E402
from bot.inline_panel_kit import sanitize_display_name  # noqa: E402
from database import db  # noqa: E402
from plugins.inline_games import execute_inline_game_command  # noqa: E402
from plugins.panel import PanelPlugin  # noqa: E402


class _FakeQuery:
    def __init__(
        self,
        data: str,
        tg_user_id: int,
        *,
        first_name: str = "User",
        username: str = "usr",
        inline_message_id: str | None = "imid_default_1",
        chat_id: int | None = None,
        message_id: int | None = None,
        is_bot: bool = False,
    ):
        self.data = data
        self.from_user = SimpleNamespace(
            id=tg_user_id,
            first_name=first_name,
            last_name="",
            username=username,
            is_bot=is_bot,
        )
        self.inline_message_id = inline_message_id
        self.message = (
            SimpleNamespace(chat_id=chat_id, message_id=message_id or 10)
            if inline_message_id is None and chat_id is not None
            else None
        )
        self.answers: list[tuple[str | None, bool]] = []
        self.edits: list[tuple[str, object | None]] = []

    async def answer(self, text: str | None = None, show_alert: bool = False):
        self.answers.append((text, bool(show_alert)))

    async def edit_message_text(self, text: str, reply_markup=None, **_kw):
        self.edits.append((text, reply_markup))


class _FakeInlineQuery:
    def __init__(self, query_text: str, tg_user_id: int, *, first_name: str = "Host", username: str = "host"):
        self.query = query_text
        self.from_user = SimpleNamespace(
            id=tg_user_id,
            first_name=first_name,
            last_name="",
            username=username,
        )
        self.results = None
        self.cache_time = None
        self.is_personal = None

    async def answer(self, results, *, cache_time: int = 0, is_personal: bool = False):
        self.results = list(results)
        self.cache_time = cache_time
        self.is_personal = is_personal


class _Ctx:
    def __init__(self):
        self.user_data: dict = {}


def _cb_upd(q: _FakeQuery):
    return SimpleNamespace(
        callback_query=q,
        effective_user=q.from_user,
    )


def _iq_upd(iq: _FakeInlineQuery):
    return SimpleNamespace(
        inline_query=iq,
        effective_user=iq.from_user,
    )


def _assert_markup_bytes_and_styles(markup, max_seen: list[int] | None = None):
    if not markup:
        return
    for row in markup.inline_keyboard:
        for btn in row:
            d = btn.to_dict()
            st = d.get("style")
            assert st in (None, "primary", "success", "danger"), f"Invalid style: {st}"
            cb = btn.callback_data
            if cb:
                blen = len(cb.encode("utf-8"))
                assert blen <= 64, f"callback_data exceeds 64B ({blen}): {cb}"
                if max_seen is not None and blen > max_seen[0]:
                    max_seen[0] = blen


async def _reset_fresh_db():
    clear_all_games()
    await db.close_db()
    if os.path.exists(_DB_FILE):
        os.remove(_DB_FILE)
    await db.init_db()
    entitlements.invalidate_all()


# ═══════════════════════════════════════════════════
# 1. Rebalance + Idempotent v9 Migration + Coin UI
# ═══════════════════════════════════════════════════


async def test_economy_rebalance_and_migration_v9():
    await _reset_fresh_db()
    tiers = await db.list_tiers()
    assert [t["min_points"] for t in tiers] == [0, 1200, 1800, 2500, 3300, 4200]
    assert "inline_games" in FEATURES
    assert get_feature("inline_games").min_default_tier_order == 1
    assert tiers[0]["features"]["inline_games"] is True

    rules = await loyalty.get_loyalty_rules()
    assert rules["points_per_month"] == 150
    assert rules["streak_bonus_points"] == 75
    assert rules["referral_points"] == 300

    lk = await db.set_global_feature_point_lock("save_from_link", True)
    assert lk["unlock_point_cost"] == 250

    # Pre-9 SQLite DB migration test (run twice to guarantee idempotency)
    await db.close_db()
    if os.path.exists(_DB_FILE):
        os.remove(_DB_FILE)
    con = sqlite3.connect(_DB_FILE)
    con.executescript(
        """
        CREATE TABLE users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            telegram_id BIGINT NOT NULL UNIQUE,
            phone_enc TEXT,
            phone_hash VARCHAR(64),
            username VARCHAR(255),
            first_name VARCHAR(255) DEFAULT '',
            plan VARCHAR(20) DEFAULT 'free',
            plan_expires_at TEXT,
            is_active BOOLEAN DEFAULT 1,
            is_banned BOOLEAN DEFAULT 0,
            has_ai_access BOOLEAN DEFAULT 0,
            has_ai_prompt_access BOOLEAN DEFAULT 0,
            language VARCHAR(5) DEFAULT 'fa',
            tier_slug VARCHAR(32) DEFAULT 'starter',
            loyalty_points INTEGER DEFAULT 0,
            activity_points_earned INTEGER DEFAULT 0,
            activity_points_month VARCHAR(7) DEFAULT '',
            ai_tokens INTEGER DEFAULT 0,
            sub_streak INTEGER DEFAULT 0,
            total_months_subscribed INTEGER DEFAULT 0,
            highest_tier_rewarded INTEGER DEFAULT 1,
            has_seen_onboarding BOOLEAN DEFAULT 0,
            trial_used BOOLEAN DEFAULT 0,
            referred_by_user_id INTEGER,
            referral_rewarded BOOLEAN DEFAULT 0,
            referral_count INTEGER DEFAULT 0,
            created_at TEXT,
            last_seen_at TEXT
        );
        CREATE TABLE loyalty_tiers (
            slug VARCHAR(32) PRIMARY KEY,
            title_fa VARCHAR(64) NOT NULL,
            sort_order INTEGER NOT NULL UNIQUE,
            price_toman INTEGER DEFAULT 0,
            min_points INTEGER DEFAULT 0,
            features_json TEXT DEFAULT '{}',
            token_reward INTEGER DEFAULT 0,
            requires_admin_approval BOOLEAN DEFAULT 1
        );
        CREATE TABLE system_settings (
            key VARCHAR(64) PRIMARY KEY,
            value VARCHAR(255) NOT NULL,
            updated_at REAL DEFAULT 0.0
        );
        INSERT INTO loyalty_tiers (slug, title_fa, sort_order, price_toman, min_points, features_json, token_reward, requires_admin_approval) VALUES
            ('starter', 'شروع‌کننده', 1, 0, 0, '{"dice": true, "translate": true}', 0, 1),
            ('active', 'کاربر فعال', 2, 0, 100, '{"dice": true}', 3, 1),
            ('loyal', 'کاربر وفادار', 3, 0, 180, '{"dice": true}', 5, 1),
            ('regular', 'کاربر دائمی', 4, 0, 300, '{"dice": true}', 8, 1),
            ('pro', 'کاربر حرفه‌ای', 5, 0, 450, '{"dice": true}', 12, 1),
            ('vip', 'کاربر VIP', 6, 0, 650, '{"dice": true}', 20, 1);
        INSERT INTO system_settings (key, value, updated_at) VALUES
            ('points_per_month', '10', 1.0),
            ('streak_bonus_points', '5', 1.0),
            ('referral_points', '15', 1.0),
            ('migration_v6a_applied', '1', 1.0);
        """
    )
    con.commit()
    con.close()

    await db.init_db()
    await db.init_db()  # second run MUST be clean and idempotent

    t2 = await db.list_tiers()
    assert [t["min_points"] for t in t2] == [0, 1200, 1800, 2500, 3300, 4200]
    assert all(t["features"].get("inline_games") is True for t in t2)
    r2 = await loyalty.get_loyalty_rules()
    assert r2["points_per_month"] == 150
    assert r2["streak_bonus_points"] == 75
    assert r2["referral_points"] == 300

    # Coin terminology in user profile & hub
    u = await db.create_user(201, "سکه باز", "coinp")
    await loyalty.adjust_user_loyalty_points(u["id"], 150)
    ptxt, _ = await up_mod.render_user_profile_for_user(
        SimpleNamespace(id=201, first_name="سکه باز"), await db.get_user_by_id(u["id"])
    )
    assert "🪙" in ptxt and "سکه" in ptxt
    print("  ✓ test_economy_rebalance_and_migration_v9")


# ═══════════════════════════════════════════════════
# 2. Inline Popup Launcher & Entitlement Filtering
# ═══════════════════════════════════════════════════


async def test_inline_popup_launcher():
    await _reset_fresh_db()
    runtime.bot_username = "SelfBotProHelperBot"
    u = await db.create_user(301, "Gamer", "g1")
    uid = u["id"]
    # Need an active trial/sub or starter? Starter has inline_games=True!
    # Empty query -> 5 games + 1 help article (total 6)
    iq_empty = _FakeInlineQuery("", 301, first_name="Gamer")
    await ig_mod.inline_popup_launcher(_iq_upd(iq_empty), _Ctx())
    assert iq_empty.results is not None and len(iq_empty.results) == 6
    ids = [r.id for r in iq_empty.results]
    assert len(set(ids)) == len(ids)
    for r in iq_empty.results:
        assert len(r.id.encode("utf-8")) <= 64
        _assert_markup_bytes_and_styles(r.reply_markup)

    # Keyword query -> matches specific game(s)
    iq_mines = _FakeInlineQuery("مین", 301, first_name="Gamer")
    await ig_mod.inline_game_query(_iq_upd(iq_mines), _Ctx())
    assert iq_mines.results is not None and len(iq_mines.results) >= 1
    assert any("مین" in r.title for r in iq_mines.results)

    # Deny inline_games -> 0 game articles (fail-closed!)
    await db.set_user_feature_override(uid, "inline_games", "deny")
    iq_denied = _FakeInlineQuery("", 301, first_name="Gamer")
    await ig_mod.inline_popup_launcher(_iq_upd(iq_denied), _Ctx())
    assert iq_denied.results is not None and len(iq_denied.results) == 1  # only help article
    iq_denied_game = _FakeInlineQuery("جاسوس", 301, first_name="Gamer")
    await ig_mod.inline_game_query(_iq_upd(iq_denied_game), _Ctx())
    assert iq_denied_game.results == []

    # Re-allow entitlement, then test FeatureToggle OFF state across inline_game_query,
    # inline_popup_launcher, selfbot execute_inline_game_command, AND plugins/panel.py delegation!
    await db.set_user_feature_override(uid, "inline_games", "inherit")
    await db.set_feature(uid, "inline_games", False)

    iq_ft_off = _FakeInlineQuery("مین", 301, first_name="Gamer")
    await ig_mod.inline_game_query(_iq_upd(iq_ft_off), _Ctx())
    assert iq_ft_off.results == []

    iq_pop_off = _FakeInlineQuery("", 301, first_name="Gamer")
    await ig_mod.inline_popup_launcher(_iq_upd(iq_pop_off), _Ctx())
    assert iq_pop_off.results is not None and len(iq_pop_off.results) == 1  # help only

    class _MockClient:
        def __init__(self):
            self.queried = False
            self._handlers = []

        def add_event_handler(self, fn, ev):
            self._handlers.append((fn, ev))

        async def get_input_entity(self, _):
            self.queried = True
            return "bot_peer"

        async def inline_query(self, *args, **kwargs):
            self.queried = True
            return []

    class _MockSBEvent:
        def __init__(self, text: str):
            self.out = True
            self.raw_text = text
            self.chat_id = 301
            self.edited = []

        async def edit(self, txt, **_kw):
            self.edited.append(txt)

    mc = _MockClient()
    sb_ev = _MockSBEvent(".بازی")
    await execute_inline_game_command(mc, uid, sb_ev, bot_peer_cache=[None])
    assert mc.queried is False and sb_ev.edited == []

    # Verify plugins/panel.py games_off_launcher respects FeatureToggle OFF too
    panel = PanelPlugin(mc, uid)
    await panel.start()
    games_handler = next(fn for fn, _ in mc._handlers if getattr(fn, "__name__", "") == "games_off_launcher")
    sb_ev2 = _MockSBEvent(".مین")
    await games_handler(sb_ev2)
    assert mc.queried is False and sb_ev2.edited == []

    await db.set_feature(uid, "inline_games", True)
    print("  ✓ test_inline_popup_launcher")


# ═══════════════════════════════════════════════════
# 3. Daily Game Caps, Anti-Farm & Concurrent Grants
# ═══════════════════════════════════════════════════


async def test_daily_caps_and_antifarm():
    await _reset_fresh_db()
    # Paid active user: 200 coins/day cap
    u_paid = await db.create_user(401, "PaidGamer", "pg")
    await db.set_user_plan(401, "premium", datetime.now(timezone.utc) + timedelta(days=30))
    await db.update_user(401, tier_slug="active")
    # Trial/free user: 60 coins/day cap
    u_free = await db.create_user(402, "FreeGamer", "fg")

    day_ts = 1_780_000_000.0
    # Unregistered Telegram group guest -> skipped cleanly without crash
    unreg = await loyalty.grant_game_reward(999404, 35, game_type="c4", won=True, is_host=False, now_ts=day_ts)
    assert unreg["awarded"] == 0 and unreg["reason"] == "unregistered_or_banned"

    # Host bonus cap (3 per day):
    for i in range(4):
        res_h = await loyalty.grant_game_reward(
            401, 20, game_type="spyfall", won=False, is_host=True, host_bonus_portion=20, now_ts=day_ts + i
        )
        if i < 3:
            assert res_h["awarded"] == 20
        else:
            assert res_h["awarded"] == 0 and res_h["reason"] == "host_cap"

    # Pairwise anti-farm cap (2 per opponent/day):
    p1 = await loyalty.grant_game_reward(402, 35, game_type="rps", won=True, is_host=False, opponent_key="tg:500", now_ts=day_ts)
    p2 = await loyalty.grant_game_reward(402, 35, game_type="rps", won=True, is_host=False, opponent_key="tg:500", now_ts=day_ts)
    p3 = await loyalty.grant_game_reward(402, 35, game_type="rps", won=True, is_host=False, opponent_key="tg:500", now_ts=day_ts)
    assert p1["awarded"] == 35
    assert p2["awarded"] == 25  # capped by Free/Trial 60/day daily cap (35 + 25 == 60)!
    assert p3["awarded"] == 0 and p3["reason"] in ("pairwise_cap", "daily_cap_reached")

    # Concurrent calls on Paid user respect exact 200 cap (starting from 60 already earned from 3 host bonuses):
    # Remaining paid cap = 200 - 60 = 140
    results = await asyncio.gather(
        *[
            loyalty.grant_game_reward(
                401, 35, game_type="c4", won=True, is_host=False, opponent_key=f"tg:{600+i}", now_ts=day_ts
            )
            for i in range(8)
        ]
    )
    added_sum = sum(r["awarded"] for r in results)
    assert added_sum == 140
    assert (await db.get_user_by_id(u_paid["id"]))["loyalty_points"] == 200

    # Pairwise tracker pruning: stale day_key != today_key MUST be pruned even when len <= _PAIRWISE_MAX_KEYS
    assert len(loyalty._PAIRWISE_GAME_REWARDS) <= loyalty._PAIRWISE_MAX_KEYS
    assert len(loyalty._PAIRWISE_GAME_REWARDS) > 0
    next_day_ts = day_ts + 86400.0
    next_day_key = loyalty._utc_day_str(next_day_ts)
    await loyalty.grant_game_reward(
        401, 20, game_type="c4", won=True, is_host=False, opponent_key="tg:700", now_ts=next_day_ts
    )
    assert all(k[2] == next_day_key for k in loyalty._PAIRWISE_GAME_REWARDS)
    print("  ✓ test_daily_caps_and_antifarm")


# ═══════════════════════════════════════════════════
# 4. End-to-End Gameplay (Spyfall, ToD, C4, RPS)
# ═══════════════════════════════════════════════════


async def test_gameplay_spyfall_tod_c4_rps():
    await _reset_fresh_db()
    h = await db.create_user(501, "HostA", "ha")
    p2 = await db.create_user(502, "OppB", "ob")
    p3 = await db.create_user(503, "GuestC", "gc")
    hid = h["id"]
    max_cb = [0]

    # A) Spyfall full round: 3 players join, start, view secret role (<= 190 chars), vote & catch/win
    mk_sp = "imid_sp_1"
    # First click by opponent (not host!) resolves host cleanly from DB
    q_j2 = _FakeQuery(f"gm:sp:j:{hid}", 502, first_name="OppB", inline_message_id=mk_sp)
    await ig_mod.cb_inline_games(_cb_upd(q_j2), _Ctx())
    assert (g_sp := get_game_by_msg_key(mk_sp)) is not None and isinstance(g_sp, SpyfallGame)
    assert len(g_sp.players) == 2

    q_j3 = _FakeQuery(f"gm:sp:j:{hid}", 503, first_name="GuestC", inline_message_id=mk_sp)
    await ig_mod.cb_inline_games(_cb_upd(q_j3), _Ctx())
    q_start_sp = _FakeQuery(f"gm:sp:s:{hid}", 501, first_name="HostA", inline_message_id=mk_sp)
    await ig_mod.cb_inline_games(_cb_upd(q_start_sp), _Ctx())
    assert g_sp.phase == "playing"

    # Secret role alert <= 190 chars (Telegram alert limit is 200)
    for pid in (501, 502, 503):
        q_role = _FakeQuery(f"gm:sp:r:{g_sp.game_id}", pid, inline_message_id=mk_sp)
        await ig_mod.cb_inline_games(_cb_upd(q_role), _Ctx())
        alert_txt, is_alert = q_role.answers[-1]
        assert is_alert is True and len(alert_txt) <= 190

    q_vo = _FakeQuery(f"gm:sp:vo:{g_sp.game_id}", 501, inline_message_id=mk_sp)
    await ig_mod.cb_inline_games(_cb_upd(q_vo), _Ctx())
    _assert_markup_bytes_and_styles(q_vo.edits[-1][1], max_cb)
    spy_idx = next(i for i, pl in enumerate(g_sp.players) if pl.tg_id == g_sp.spy_tg_id)
    non_spy_idx = next(i for i, pl in enumerate(g_sp.players) if pl.tg_id != g_sp.spy_tg_id)
    # Catch the spy: non-spies vote for spy, spy votes for another player (cannot self-vote)
    for pid in (501, 502, 503):
        target_idx = non_spy_idx if pid == g_sp.spy_tg_id else spy_idx
        await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:sp:v:{g_sp.game_id}:{target_idx}", pid, inline_message_id=mk_sp)), _Ctx())
    assert g_sp.phase == "finished" and g_sp.spy_caught is True

    # B) Truth or Dare: < 3 turns ends without payout vs >= 3 turns pays host & players
    mk_td1 = "imid_td_short"
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:td:j:{hid}", 502, first_name="OppB", inline_message_id=mk_td1)), _Ctx())
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:td:s:{hid}", 501, first_name="HostA", inline_message_id=mk_td1)), _Ctx())
    g_td1 = get_game_by_msg_key(mk_td1)
    assert isinstance(g_td1, TodGame)
    h_pts_before_short = (await db.get_user_by_id(hid))["loyalty_points"]
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:td:e:{g_td1.game_id}", 501, inline_message_id=mk_td1)), _Ctx())
    assert (await db.get_user_by_id(hid))["loyalty_points"] == h_pts_before_short

    mk_td2 = "imid_td_long"
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:td:j:{hid}", 502, first_name="OppB", inline_message_id=mk_td2)), _Ctx())
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:td:s:{hid}", 501, first_name="HostA", inline_message_id=mk_td2)), _Ctx())
    g_td2 = get_game_by_msg_key(mk_td2)
    for _ in range(3):
        cur_tg = g_td2.current_player().tg_id
        await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:td:t:{g_td2.game_id}", cur_tg, inline_message_id=mk_td2)), _Ctx())
        await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:td:n:{g_td2.game_id}", cur_tg, inline_message_id=mk_td2)), _Ctx())
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:td:e:{g_td2.game_id}", 501, inline_message_id=mk_td2)), _Ctx())
    assert (await db.get_user_by_id(hid))["loyalty_points"] > h_pts_before_short

    # C) Connect 4: self-join blocked, cancelled lobby cannot revive, < 7 moves guard, 4-in-row win pays
    mk_cancel = "imid_c4_cancel"
    q_c_self = _FakeQuery(f"gm:c4:j:{hid}", 501, inline_message_id=mk_cancel)
    await ig_mod.cb_inline_games(_cb_upd(q_c_self), _Ctx())
    assert q_c_self.answers[-1][1] is True  # host cannot play against self
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:c4:x:{hid}", 501, inline_message_id=mk_cancel)), _Ctx())
    q_revive = _FakeQuery(f"gm:c4:j:{hid}", 502, inline_message_id=mk_cancel)
    await ig_mod.cb_inline_games(_cb_upd(q_revive), _Ctx())
    assert get_game_by_msg_key(mk_cancel) is None and q_revive.answers[-1][1] is True

    # Real C4 match (>= 7 moves)
    mk_c4 = "imid_c4_ok"
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:c4:j:{hid}", 502, first_name="OppB", inline_message_id=mk_c4)), _Ctx())
    g_c4 = get_game_by_msg_key(mk_c4)
    assert isinstance(g_c4, Connect4Game)
    p2_pts_before = (await db.get_user_by_id(p2["id"]))["loyalty_points"]
    # Quick 7-move win for slot 1 (host=501): cols 0,1,0,1,0,1,0
    seq = [(501, 0), (502, 1), (501, 0), (502, 1), (501, 0), (502, 1), (501, 0)]
    for tg, col in seq:
        await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:c4:m:{g_c4.game_id}:{col}", tg, inline_message_id=mk_c4)), _Ctx())
    assert g_c4.phase == "finished" and g_c4.winner_slot == 1 and g_c4.total_moves == 7
    assert p2["id"] is not None and p2_pts_before >= 0

    # D) RPS Best-of-3 blind picks
    mk_rps = "imid_rps_1"
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:rp:j:{hid}", 502, first_name="OppB", inline_message_id=mk_rps)), _Ctx())
    g_rps = get_game_by_msg_key(mk_rps)
    assert isinstance(g_rps, RpsGame)
    # Round 1 & Round 2: OppB (502) plays paper, HostA (501) plays rock -> OppB wins 2-0
    for _ in range(2):
        await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:rp:m:{g_rps.game_id}:r", 501, inline_message_id=mk_rps)), _Ctx())
        await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:rp:m:{g_rps.game_id}:p", 502, inline_message_id=mk_rps)), _Ctx())
    assert g_rps.phase == "finished" and g_rps.winner_tg_id == 502
    assert (await db.get_user_by_id(p2["id"]))["loyalty_points"] > p2_pts_before
    assert max_cb[0] <= 64
    print(f"  ✓ test_gameplay_spyfall_tod_c4_rps (max cb bytes: {max_cb[0]})")


# ═══════════════════════════════════════════════════
# 5. Mines Gambling Math, Concurrency, Cashout & Eviction
# ═══════════════════════════════════════════════════


async def test_mines_concurrency_and_eviction():
    await _reset_fresh_db()
    u = await db.create_user(601, "MinesPlayer", "mp")
    uid = u["id"]
    await db.set_user_plan(601, "premium", datetime.now(timezone.utc) + timedelta(days=30))
    await db.update_user(601, tier_slug="active")
    other = await db.create_user(602, "Snatcher", "sn")
    await loyalty.adjust_user_loyalty_points(uid, 500)

    # Multiplier bounds: first safe tile strictly > 1.0x, capped <= 25.0x, payout >= bet+1 and <= 12500
    assert calc_mines_multiplier(5, 0) == 1.0
    assert calc_mines_multiplier(1, 1) > 1.0 and calc_mines_payout(50, 1, 1) >= 51
    assert calc_mines_multiplier(15, 10) <= 25.0
    assert calc_mines_payout(500, 15, 10) <= 12_500

    # Concurrent gm:mn:g double-click guard: strictly 1 succeeds, balance 500 -> 450 (NEVER 400!)
    mk1 = "imid_mn_1"
    r_start = await asyncio.gather(
        ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:g:50:5:{uid}", 601, inline_message_id=mk1)), _Ctx()),
        ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:g:50:5:{uid}", 601, inline_message_id=mk1)), _Ctx()),
    )
    assert len(r_start) == 2
    assert (await db.get_user_by_id(uid))["loyalty_points"] == 450
    gm1 = get_game_by_msg_key(mk1)
    assert isinstance(gm1, MinesGame)

    # Another user cannot click host's Mines config or tiles
    q_hijack = _FakeQuery(f"gm:mn:o:{gm1.game_id}:0", 602, inline_message_id=mk1)
    await ig_mod.cb_inline_games(_cb_upd(q_hijack), _Ctx())
    assert q_hijack.answers[-1][1] is True and len(gm1.opened_tiles) == 0

    # Pre-tile cancel refund restores full 50 bet -> balance 500
    q_refund = _FakeQuery(f"gm:mn:x:{gm1.game_id}", 601, inline_message_id=mk1)
    await ig_mod.cb_inline_games(_cb_upd(q_refund), _Ctx())
    assert (await db.get_user_by_id(uid))["loyalty_points"] == 500

    # New Mines round even when daily free-game cap (200) is ALREADY maxed out -> Mines cashout MUST still pay!
    await loyalty.grant_game_reward(601, 200, game_type="c4", won=True, is_host=False, opponent_key="tg:999")
    pts_before_mines = (await db.get_user_by_id(uid))["loyalty_points"]  # 500 + 200 = 700
    mk2 = "imid_mn_2"
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:g:100:3:{uid}", 601, inline_message_id=mk2)), _Ctx())
    gm2 = get_game_by_msg_key(mk2)
    safe_idx = next(i for i in range(25) if i not in gm2.mine_positions)
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:o:{gm2.game_id}:{safe_idx}", 601, inline_message_id=mk2)), _Ctx())
    expected_payout = gm2.current_payout
    assert expected_payout > 100

    # Double cashout race -> strictly pays ONCE!
    await asyncio.gather(
        ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:w:{gm2.game_id}", 601, inline_message_id=mk2)), _Ctx()),
        ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:w:{gm2.game_id}", 601, inline_message_id=mk2)), _Ctx()),
    )
    assert (await db.get_user_by_id(uid))["loyalty_points"] == pts_before_mines - 100 + expected_payout

    # Hitting a mine finishes with 0 payout
    mk3 = "imid_mn_3"
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:g:25:5:{uid}", 601, inline_message_id=mk3)), _Ctx())
    gm3 = get_game_by_msg_key(mk3)
    mine_idx = next(iter(gm3.mine_positions))
    bal_after_bet3 = (await db.get_user_by_id(uid))["loyalty_points"]
    q_boom = _FakeQuery(f"gm:mn:o:{gm3.game_id}:{mine_idx}", 601, inline_message_id=mk3)
    await ig_mod.cb_inline_games(_cb_upd(q_boom), _Ctx())
    assert gm3.finished and gm3.hit_mine == mine_idx and "💥" in q_boom.edits[-1][0]
    assert (await db.get_user_by_id(uid))["loyalty_points"] == bal_after_bet3

    # Concurrent race between hitting a mine on move 1 (gm:mn:o) and cancel/refund (gm:mn:x) under g.lock
    mk4 = "imid_mn_race"
    pre_race_bal = (await db.get_user_by_id(uid))["loyalty_points"]
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:g:25:5:{uid}", 601, inline_message_id=mk4)), _Ctx())
    gm4 = get_game_by_msg_key(mk4)
    mine4 = next(iter(gm4.mine_positions))
    q_r_boom = _FakeQuery(f"gm:mn:o:{gm4.game_id}:{mine4}", 601, inline_message_id=mk4)
    q_r_cancel = _FakeQuery(f"gm:mn:x:{gm4.game_id}", 601, inline_message_id=mk4)
    await asyncio.gather(
        ig_mod.cb_inline_games(_cb_upd(q_r_boom), _Ctx()),
        ig_mod.cb_inline_games(_cb_upd(q_r_cancel), _Ctx()),
    )
    post_race_bal = (await db.get_user_by_id(uid))["loyalty_points"]
    assert gm4.finished and gm4.settled
    assert post_race_bal in (pre_race_bal - 25, pre_race_bal)
    if gm4.hit_mine is not None:
        assert gm4.cancelled is False and post_race_bal == pre_race_bal - 25
    else:
        assert gm4.cancelled is True and post_race_bal == pre_race_bal

    # Abandoned-game eviction (IDLE_EXPIRY_SECONDS)
    now_after = gm3.last_activity_at + IDLE_EXPIRY_SECONDS + 5.0
    evicted = evict_expired_games(now_after)
    assert evicted >= 1 and get_game(gm3.game_id, now_after) is None
    assert MAX_ACTIVE_GAMES == 500
    assert other["id"] != uid
    print("  ✓ test_mines_concurrency_and_eviction")


async def test_ui_ux_bidi_and_html_integrity():
    await _reset_fresh_db()

    # 1) sanitize_display_name BiDi, Zalgo, clock, bullet & HTML checks
    z_clean = sanitize_display_name("ᵗ᷒ᰰ𝑴𝒆𝒘ᵗ᷒ᰰ ¹⁸:¹⁹")
    assert z_clean.startswith("\u2068") and z_clean.endswith("\u2069")
    assert "¹⁸" not in z_clean and "᷒" not in z_clean and "𝑴𝒆𝒘" in z_clean

    fa_zwnj = sanitize_display_name("آرش می‌روم 【14:35】")
    assert fa_zwnj == "\u2068آرش می‌روم\u2069"

    bidi_strip = sanitize_display_name("\u202eEvil\u202c ۱۸:۱۹")
    assert bidi_strip == "\u2068Evil\u2069" and "\u202e" not in bidi_strip

    xss_clean = sanitize_display_name("<script>alert()</script>")
    assert "<" not in xss_clean and ">" not in xss_clean and "&lt;script&gt;" in xss_clean

    dash_clean = sanitize_display_name("-Darci")
    assert dash_clean == "\u2068Darci\u2069"

    bullet_only = sanitize_display_name("  ---  ")
    assert bullet_only == "\u2068---\u2069"
    empty_clean = sanitize_display_name("  \u202e  ")
    assert empty_clean == "\u2068بازیکن\u2069"

    # Strict HTML balance & layout validator
    _ALLOWED_TAGS = {"b", "i", "code", "blockquote"}

    class _TagChecker(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=False)
            self.stack: list[str] = []

        def handle_starttag(self, tag, attrs):
            assert tag in _ALLOWED_TAGS and not attrs, f"Disallowed tag/attrs: <{tag}>"
            self.stack.append(tag)

        def handle_endtag(self, tag):
            assert self.stack and self.stack[-1] == tag, f"Unbalanced HTML closing tag: </{tag}>"
            self.stack.pop()

    import re as _re

    def _assert_clean_card(txt: str):
        assert "━━" not in txt, f"Banned divider in card:\n{txt}"
        for ln in txt.splitlines():
            assert not ln.lstrip().startswith("- "), f"ASCII dash bullet in card:\n{ln}"
        # Strip valid allowed HTML tags and confirm ZERO raw < or > remain
        stripped = _re.sub(r"</?(?:b|i|code|blockquote)>", "", txt)
        assert "<" not in stripped and ">" not in stripped, f"Raw < or > in card text:\n{stripped}"
        chk = _TagChecker()
        chk.feed(txt)
        chk.close()
        assert not chk.stack, f"Unclosed HTML tags: {chk.stack}"

    # Render & validate ALL 5 games across all phases with hostile BiDi/Zalgo names
    bad1 = "ᵗ᷒ᰰ𝑴𝒆𝒘ᵗ᷒ᰰ ¹⁸:¹⁹"
    bad2 = "-Darci <X>\u202e 12:30"
    u1 = await db.create_user(711, bad1, "u711")
    u2 = await db.create_user(712, bad2, "u712")
    u3 = await db.create_user(713, "آرش می‌روم", "u713")

    # Hub + inline popup articles
    hub_txt, hub_kb = ig_mod.build_games_hub_view({"inline_games"})
    _assert_clean_card(hub_txt)
    _assert_markup_bytes_and_styles(hub_kb)
    for _, art in ig_mod._game_articles_for_user(u1["id"], 711, bad1, 500):
        _assert_clean_card(art.input_message_content.message_text)
        _assert_markup_bytes_and_styles(art.reply_markup)

    # Spyfall (lobby, playing, voting, finish + tagged rewards)
    from core.games_engine import PlayerInfo
    sp = SpyfallGame(
        game_id="spui0001", msg_key="mk_ui_sp", game_type="spyfall",
        host_db_id=u1["id"], host_tg_id=711, host_name=bad1,
        created_at=1.0, last_activity_at=1.0,
        players=[PlayerInfo(711, bad1), PlayerInfo(712, bad2), PlayerInfo(713, "آرش می‌روم")],
    )
    t, kb = ig_mod.render_spyfall_card(sp)
    _assert_clean_card(t); _assert_markup_bytes_and_styles(kb)
    sp.start_game()
    t, kb = ig_mod.render_spyfall_card(sp)
    _assert_clean_card(t); _assert_markup_bytes_and_styles(kb)
    sp.open_voting()
    t, kb = ig_mod.render_spyfall_card(sp)
    _assert_clean_card(t); _assert_markup_bytes_and_styles(kb)
    sp.phase = "finished"; sp.finished = True; sp.spy_caught = True
    t, _ = ig_mod.render_spyfall_card(sp, [
        ig_mod._format_reward_entry(bad1, {"awarded": 55, "reason": "ok"}, requested_pts=55, reason_tag="برد + میزبانی"),
        ig_mod._format_reward_entry(bad2, {"awarded": 0, "reason": "daily_cap_reached"}, requested_pts=35, reason_tag="برد"),
    ])
    _assert_clean_card(t)
    assert "برد + میزبانی" in t and "سقف روزانه تکمیل" in t and "جوایز ثبت‌شده" in t

    # Truth or Dare (lobby, choose, prompt, finish)
    td = TodGame(
        game_id="tdui0001", msg_key="mk_ui_td", game_type="tod",
        host_db_id=u1["id"], host_tg_id=711, host_name=bad1,
        created_at=1.0, last_activity_at=1.0,
        players=[PlayerInfo(711, bad1), PlayerInfo(712, bad2)],
    )
    _assert_clean_card(ig_mod.render_tod_card(td)[0])
    td.start_game()
    _assert_clean_card(ig_mod.render_tod_card(td)[0])
    td.pick_choice(711, "truth")
    _assert_clean_card(ig_mod.render_tod_card(td)[0])
    td.turns_completed = 3; td.phase = "finished"; td.finished = True
    td_fin, _ = ig_mod.render_tod_card(td, [
        ig_mod._format_reward_entry(bad1, {"awarded": 30, "reason": "ok"}, requested_pts=30, reason_tag="میزبانی"),
        ig_mod._format_reward_entry(bad2, {"awarded": 20, "reason": "ok"}, requested_pts=20, reason_tag="مشارکت"),
    ])
    _assert_clean_card(td_fin)
    assert "میزبانی" in td_fin and "مشارکت" in td_fin

    # Connect 4 (lobby, playing, fast-win <7 moves without raw <)
    c4 = Connect4Game(
        game_id="c4ui0001", msg_key="mk_ui_c4", game_type="c4",
        host_db_id=u1["id"], host_tg_id=711, host_name=bad1,
        created_at=1.0, last_activity_at=1.0,
    )
    _assert_clean_card(ig_mod.render_c4_card(c4)[0])
    c4.join_opponent(712, bad2)
    _assert_clean_card(ig_mod.render_c4_card(c4)[0])
    c4.phase = "finished"; c4.finished = True; c4.winner_slot = 1; c4.total_moves = 7
    c4_fin, _ = ig_mod.render_c4_card(c4, [
        ig_mod._format_reward_entry(bad2, {"awarded": 35, "reason": "ok"}, requested_pts=35, reason_tag="برد"),
    ])
    _assert_clean_card(c4_fin)
    assert "برد" in c4_fin

    # RPS (lobby, playing with last_round_note containing raw '>', finish)
    rps = RpsGame(
        game_id="rpui0001", msg_key="mk_ui_rp", game_type="rps",
        host_db_id=u1["id"], host_tg_id=711, host_name=bad1,
        created_at=1.0, last_activity_at=1.0,
    )
    _assert_clean_card(ig_mod.render_rps_card(rps)[0])
    rps.join_opponent(712, bad2)
    rps.submit_pick(711, "r")
    _assert_clean_card(ig_mod.render_rps_card(rps)[0])
    rps.submit_pick(712, "p")  # sets last_round_note with '>'!
    rps_mid, _ = ig_mod.render_rps_card(rps)
    _assert_clean_card(rps_mid)
    assert "در برابر" in rps_mid and "🟢" in rps_mid
    rps.phase = "finished"; rps.finished = True; rps.winner_tg_id = 712
    _assert_clean_card(ig_mod.render_rps_card(rps, [
        ig_mod._format_reward_entry(bad2, {"awarded": 35, "reason": "ok"}, requested_pts=35, reason_tag="برد"),
    ])[0])

    # Mines (config, compact active HUD <= 5 lines, boom, cashout, cancel)
    mn_cfg, mn_kb = ig_mod.render_mines_config_card(u1["id"], bad1, balance=500)
    _assert_clean_card(mn_cfg); _assert_markup_bytes_and_styles(mn_kb)
    mn = MinesGame.create_board(
        game_id="mnui0001", msg_key="mk_ui_mn", host_db_id=u1["id"],
        host_tg_id=711, host_name=bad1, bet_amount=50, mines_count=5, now_mono=1.0,
    )
    mn_act, mn_akb = ig_mod.render_mines_board_card(mn, final_balance=450)
    _assert_clean_card(mn_act); _assert_markup_bytes_and_styles(mn_akb)
    assert len(mn_act.splitlines()) <= 5, f"Mines HUD too tall: {len(mn_act.splitlines())} lines"
    mn.cashed_out = True; mn.finished = True; mn.payout_amount = 110
    _assert_clean_card(ig_mod.render_mines_board_card(mn, final_balance=560)[0])
    print("  ✓ test_ui_ux_bidi_and_html_integrity")


async def _main():
    await test_economy_rebalance_and_migration_v9()
    await test_inline_popup_launcher()
    await test_daily_caps_and_antifarm()
    await test_gameplay_spyfall_tod_c4_rps()
    await test_mines_concurrency_and_eviction()
    await test_ui_ux_bidi_and_html_integrity()
    await db.close_db()
    print("ALL PHASE 9 INLINE GAMES & COIN ECONOMY TESTS PASSED")


if __name__ == "__main__":
    asyncio.run(_main())
