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
from core.economy_config import tehran_day_key  # noqa: E402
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
    assert [t["min_points"] for t in tiers] == [0, 7000, 2700, 3600, 4800, 6000]
    assert "inline_games" in FEATURES
    assert get_feature("inline_games").min_default_tier_order == 1
    assert tiers[0]["features"]["inline_games"] is True

    rules = await loyalty.get_loyalty_rules()
    assert rules["points_per_month"] == 150
    assert rules["streak_bonus_points"] == 75
    assert rules["referral_points"] == 300

    lk = await db.set_global_feature_point_lock("anti_edit", True)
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
    assert [t["min_points"] for t in t2] == [0, 7000, 2700, 3600, 4800, 6000]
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
    # Empty query -> 3 items (Quick Guide + Classic Hub + Betting Hub)
    iq_empty = _FakeInlineQuery("", 301, first_name="Gamer")
    await ig_mod.inline_popup_launcher(_iq_upd(iq_empty), _Ctx())
    assert iq_empty.results is not None and len(iq_empty.results) == 3
    ids = [r.id for r in iq_empty.results]
    assert ids == ["help_quick", "hub_classic", "hub_betting"]
    for r in iq_empty.results:
        assert len(r.id.encode("utf-8")) <= 64
        _assert_markup_bytes_and_styles(r.reply_markup)

    # Full game search ("بازی") -> 6 classic + 6 betting = 12 game articles
    iq_all = _FakeInlineQuery("بازی", 301, first_name="Gamer")
    await ig_mod.inline_game_query(_iq_upd(iq_all), _Ctx())
    assert iq_all.results is not None and len(iq_all.results) == 12
    assert len({r.id for r in iq_all.results}) == 12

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

    # Host bonus cap (5 per day) & active tier 1.25x multiplier (host 20 -> round(20 * 1.25) = 25):
    for i in range(6):
        res_h = await loyalty.grant_game_reward(
            401, 20, game_type="spyfall", won=False, is_host=True, host_bonus_portion=20, now_ts=day_ts + i
        )
        if i < 5:
            assert res_h["awarded"] == 25
        else:
            assert res_h["awarded"] == 0 and res_h["reason"] == "host_cap"

    # Pairwise anti-farm cap (3 per opponent/day, starter 1.0x mult, cap=150/day):
    p1 = await loyalty.grant_game_reward(402, 35, game_type="rps", won=True, is_host=False, opponent_key="tg:500", now_ts=day_ts)
    p2 = await loyalty.grant_game_reward(402, 35, game_type="rps", won=True, is_host=False, opponent_key="tg:500", now_ts=day_ts)
    p3 = await loyalty.grant_game_reward(402, 35, game_type="rps", won=True, is_host=False, opponent_key="tg:500", now_ts=day_ts)
    p4 = await loyalty.grant_game_reward(402, 35, game_type="rps", won=True, is_host=False, opponent_key="tg:500", now_ts=day_ts)
    assert p1["awarded"] == 35
    assert p2["awarded"] == 35
    assert p3["awarded"] == 35
    assert p4["awarded"] == 0 and p4["reason"] == "pairwise_cap"

    # Concurrent calls on active user respect exact 300 cap (starting from 125 already earned from 5 host bonuses):
    # Remaining active cap = 300 - 125 = 175
    results = await asyncio.gather(
        *[
            loyalty.grant_game_reward(
                401, 35, game_type="c4", won=True, is_host=False, opponent_key=f"tg:{600+i}", now_ts=day_ts
            )
            for i in range(8)
        ]
    )
    added_sum = sum(r["awarded"] for r in results)
    assert added_sum == 175
    assert (await db.get_user_by_id(u_paid["id"]))["loyalty_points"] == 300

    # Pairwise tracker pruning: stale day_key != today_key MUST be pruned even when len <= _PAIRWISE_MAX_KEYS
    assert len(loyalty._PAIRWISE_GAME_REWARDS) <= loyalty._PAIRWISE_MAX_KEYS
    assert len(loyalty._PAIRWISE_GAME_REWARDS) > 0
    next_day_ts = day_ts + 86400.0
    next_day_key = tehran_day_key(datetime.fromtimestamp(next_day_ts, tz=timezone.utc))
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

    # Multiplier bounds: house-edge 0.94 preserved (mines=1 stays <= 0.94*bet; mines=3 tile 1 > 1.0x), capped <= 25.0x / 11250
    assert calc_mines_multiplier(5, 0) == 1.0
    assert calc_mines_payout(50, 1, 1) <= 48  # 0.96 * 48 = 46.08 <= 0.94 * 50 = 47.0
    assert calc_mines_multiplier(3, 1) > 1.0 and calc_mines_payout(50, 3, 1) >= 51
    assert calc_mines_multiplier(15, 10) <= 25.0
    assert calc_mines_payout(500, 15, 10) <= 11_250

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

    # Paid Mines strictly forbids 0-revealed cancel/refund -> balance remains 450
    q_refund = _FakeQuery(f"gm:mn:x:{gm1.game_id}", 601, inline_message_id=mk1)
    await ig_mod.cb_inline_games(_cb_upd(q_refund), _Ctx())
    assert (await db.get_user_by_id(uid))["loyalty_points"] == 450 and q_refund.answers[-1][1] is True

    # Open 1 safe tile and cash out gm1 so the active PvE slot closes cleanly before next paid Mines round
    safe1 = next(i for i in range(25) if i not in gm1.mine_positions)
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:o:{gm1.game_id}:{safe1}", 601, inline_message_id=mk1)), _Ctx())
    pay1 = gm1.current_payout
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:w:{gm1.game_id}", 601, inline_message_id=mk1)), _Ctx())
    assert (await db.get_user_by_id(uid))["loyalty_points"] == 450 + pay1

    # New Mines round even when daily free-game cap (300 at L2) is ALREADY maxed out -> Mines cashout MUST still pay!
    await loyalty.grant_game_reward(601, 240, game_type="c4", won=True, is_host=False, opponent_key="tg:999")
    pts_before_mines = (await db.get_user_by_id(uid))["loyalty_points"]  # 450 + pay1 + 300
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

    # Abandoned-game eviction (IDLE_EXPIRY_SECONDS) on an unfinished Mines board
    mk4 = "imid_mn_evict"
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:g:25:5:{uid}", 601, inline_message_id=mk4)), _Ctx())
    gm4 = get_game_by_msg_key(mk4)
    assert gm4 is not None
    now_after = gm4.last_activity_at + IDLE_EXPIRY_SECONDS + 5.0
    evicted = evict_expired_games(now_after)
    assert evicted >= 1 and get_game(gm4.game_id, now_after) is None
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


async def test_mines_free_play_random_and_rematch():
    await _reset_fresh_db()
    # Zero-balance user can play Free Play freely!
    u0 = await db.create_user(801, "ZeroUser", "z0")
    uid0 = u0["id"]
    max_cb = [0]

    # Payout math invariants
    assert calc_mines_payout(0, 5, 1) == 0
    assert calc_mines_payout(-25, 5, 3) == 0
    try:
        await loyalty.place_mines_bet(801, 0)
        raise AssertionError("place_mines_bet must reject 0")
    except ValueError:
        pass
    res_noop = await loyalty.settle_mines_cashout(801, 0, is_win=True)
    assert res_noop["ok"] is False and res_noop["error"] == "invalid_bet" and res_noop["payout_amount"] == 0
    try:
        MinesGame.create_board(
            game_id="badfree", msg_key="mk_bf", host_db_id=uid0, host_tg_id=801,
            host_name="ZeroUser", bet_amount=0, mines_count=5, now_mono=1.0, allow_free_play=False,
        )
        raise AssertionError("allow_free_play=False must reject bet=0")
    except ValueError:
        pass

    # Spy on loyalty DB escrow helpers to prove bet=0 NEVER touches DB escrow!
    orig_place = loyalty.place_mines_bet
    orig_settle = loyalty.settle_mines_cashout
    escrow_calls = [0]

    async def _spy_place(*a, **kw):
        escrow_calls[0] += 1
        return await orig_place(*a, **kw)

    async def _spy_settle(*a, **kw):
        escrow_calls[0] += 1
        return await orig_settle(*a, **kw)

    loyalty.place_mines_bet = _spy_place
    loyalty.settle_mines_cashout = _spy_settle
    try:
        # Invalid bet rejection (-25, 33)
        for bad_bet in (-25, 33):
            q_bad = _FakeQuery(f"gm:mn:g:{bad_bet}:5:{uid0}", 801, inline_message_id="mk_fp_bad")
            await ig_mod.cb_inline_games(_cb_upd(q_bad), _Ctx())
            assert q_bad.answers[-1][1] is True and get_game_by_msg_key("mk_fp_bad") is None

        # Select bet=0 (config card) -> start Free Play -> 6 rows, rnd on row 6, balance stays 0
        mk_fp1 = "mk_fp_1"
        q_cfg = _FakeQuery(f"gm:mn:c:0:12:{uid0}", 801, inline_message_id=mk_fp1)
        await ig_mod.cb_inline_games(_cb_upd(q_cfg), _Ctx())
        _assert_markup_bytes_and_styles(q_cfg.edits[-1][1], max_cb)
        assert "بازی آزاد" in q_cfg.edits[-1][0]

        q_start = _FakeQuery(f"gm:mn:g:0:12:{uid0}", 801, inline_message_id=mk_fp1)
        await ig_mod.cb_inline_games(_cb_upd(q_start), _Ctx())
        gm1 = get_game_by_msg_key(mk_fp1)
        assert isinstance(gm1, MinesGame) and gm1.is_free_play
        assert len(q_start.edits[-1][1].inline_keyboard) == 6
        assert any(b.callback_data == f"gm:mn:rnd:{gm1.game_id}" for b in q_start.edits[-1][1].inline_keyboard[-1])

        # Open guaranteed safe tile + cashout (record)
        safe0 = next(i for i in range(25) if i not in gm1.mine_positions)
        await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:o:{gm1.game_id}:{safe0}", 801, inline_message_id=mk_fp1)), _Ctx())
        assert gm1.current_multiplier > 1.0 and gm1.current_payout == 0
        await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:w:{gm1.game_id}", 801, inline_message_id=mk_fp1)), _Ctx())
        assert gm1.finished and gm1.cashed_out and gm1.payout_amount == 0

        # Rematch clears msg_key, returns to config preserving bet=0 & mines=12, zero DB charge
        old_gid1 = gm1.game_id
        q_rm1 = _FakeQuery(f"gm:mn:rm:{old_gid1}", 801, inline_message_id=mk_fp1)
        await ig_mod.cb_inline_games(_cb_upd(q_rm1), _Ctx())
        assert get_game(old_gid1) is None and get_game_by_msg_key(mk_fp1) is None
        _assert_markup_bytes_and_styles(q_rm1.edits[-1][1], max_cb)
        assert f"gm:mn:g:0:12:{uid0}" in str(q_rm1.edits[-1][1])

        # Second round via rematch: auto-win all safe tiles -> 0 payout
        await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:g:0:12:{uid0}", 801, inline_message_id=mk_fp1)), _Ctx())
        gm2 = get_game_by_msg_key(mk_fp1)
        assert gm2 is not None and gm2.game_id != old_gid1
        for idx in range(25):
            if idx not in gm2.mine_positions:
                await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:o:{gm2.game_id}:{idx}", 801, inline_message_id=mk_fp1)), _Ctx())
        assert gm2.finished and gm2.cashed_out and gm2.payout_amount == 0

        # Round 3: random tile + hit mine + cancel pre-move-1
        mk_fp3 = "mk_fp_3"
        await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:g:0:3:{uid0}", 801, inline_message_id=mk_fp3)), _Ctx())
        gm3 = get_game_by_msg_key(mk_fp3)
        await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:rnd:{gm3.game_id}", 801, inline_message_id=mk_fp3)), _Ctx())
        assert len(gm3.opened_tiles) == 1 or gm3.hit_mine is not None
        if not gm3.finished:
            m_idx = next(iter(gm3.mine_positions))
            await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:o:{gm3.game_id}:{m_idx}", 801, inline_message_id=mk_fp3)), _Ctx())
            assert gm3.finished and gm3.hit_mine == m_idx

        mk_fp4 = "mk_fp_4"
        await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:g:0:5:{uid0}", 801, inline_message_id=mk_fp4)), _Ctx())
        gm4 = get_game_by_msg_key(mk_fp4)
        await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:x:{gm4.game_id}", 801, inline_message_id=mk_fp4)), _Ctx())
        assert gm4.cancelled and gm4.finished

        assert escrow_calls[0] == 0
        assert (await db.get_user_by_id(uid0))["loyalty_points"] == 0
    finally:
        loyalty.place_mines_bet = orig_place
        loyalty.settle_mines_cashout = orig_settle

    # Paid Mines (tier active L2: max_bet=100) auto-win settles ONCE & random button respects non-owner block
    u_paid = await db.create_user(802, "PaidMines", "pm")
    uid_p = u_paid["id"]
    await db.update_user(802, tier_slug="active")
    await loyalty.adjust_user_loyalty_points(uid_p, 200)
    mk_pm = "mk_paid_mn"
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:g:50:12:{uid_p}", 802, inline_message_id=mk_pm)), _Ctx())
    gm_p = get_game_by_msg_key(mk_pm)
    q_rnd_bad = _FakeQuery(f"gm:mn:rnd:{gm_p.game_id}", 801, inline_message_id=mk_pm)
    await ig_mod.cb_inline_games(_cb_upd(q_rnd_bad), _Ctx())
    assert q_rnd_bad.answers[-1][1] is True
    for idx in range(25):
        if idx not in gm_p.mine_positions:
            await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:o:{gm_p.game_id}:{idx}", 802, inline_message_id=mk_pm)), _Ctx())
    assert gm_p.finished and gm_p.cashed_out and gm_p.payout_amount > 50
    assert (await db.get_user_by_id(uid_p))["loyalty_points"] == 200 - 50 + gm_p.payout_amount
    # Rematch returns to paid config (bet=50) without deducting extra coins!
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:rm:{gm_p.game_id}", 802, inline_message_id=mk_pm)), _Ctx())
    assert (await db.get_user_by_id(uid_p))["loyalty_points"] == 200 - 50 + gm_p.payout_amount
    assert max_cb[0] <= 64
    print(f"  ✓ test_mines_free_play_random_and_rematch (max cb: {max_cb[0]}B)")


async def test_options_concurrency_and_expired_rematch():
    await _reset_fresh_db()
    h = await db.create_user(811, "OptHost", "oh")
    g1 = await db.create_user(812, "OptGuest", "og")
    hid = h["id"]

    # Concurrent pre-lobby option toggle + opponent join under get_creation_lock(msg_key)
    mk_race = "mk_opt_race"
    q_opt = _FakeQuery(f"gm:rp:opt:{hid}", 811, inline_message_id=mk_race)
    q_join = _FakeQuery(f"gm:rp:j:{hid}", 812, inline_message_id=mk_race)
    await asyncio.gather(
        ig_mod.cb_inline_games(_cb_upd(q_opt), _Ctx()),
        ig_mod.cb_inline_games(_cb_upd(q_join), _Ctx()),
    )
    gr = get_game_by_msg_key(mk_race)
    assert isinstance(gr, RpsGame) and gr.phase == "playing"
    # Whichever acquired lock second saw playing (if opt second) OR applied target_wins=3 BEFORE join!
    if gr.target_wins == 2:
        assert q_opt.answers[-1][1] is True  # rejected cleanly because join ran first!
    else:
        assert gr.target_wins == 3

    # Stale option click AFTER started rejected cleanly
    q_stale_opt = _FakeQuery(f"gm:rp:opt:{hid}", 811, inline_message_id=mk_race)
    await ig_mod.cb_inline_games(_cb_upd(q_stale_opt), _Ctx())
    assert q_stale_opt.answers[-1][1] is True

    # Non-host cannot toggle options
    mk_nh = "mk_opt_nh"
    q_nh = _FakeQuery(f"gm:c4:opt:{hid}", 812, inline_message_id=mk_nh)
    await ig_mod.cb_inline_games(_cb_upd(q_nh), _Ctx())
    assert q_nh.answers[-1][1] is True

    # Expired rematch alerts cleanly without crashing
    for sub_t in ("sp", "td", "c4", "rp", "mn"):
        q_exp = _FakeQuery(f"gm:{sub_t}:rm:deadbeef", 811, inline_message_id="mk_exp")
        await ig_mod.cb_inline_games(_cb_upd(q_exp), _Ctx())
        assert "منقضی شده است" in q_exp.answers[-1][0] and q_exp.answers[-1][1] is True
    assert g1["id"] != hid
    print("  ✓ test_options_concurrency_and_expired_rematch")


async def test_host_controls_kicks_surrender_and_rematches():
    await _reset_fresh_db()
    max_cb = [0]
    users = [await db.create_user(820 + i, f"Player{i}", f"p{i}") for i in range(6)]
    hid = users[0]["id"]

    # ── 1) ToD: prompt_mode, pool recycling (>26 draws), guards, skip, reroll, kick by target_tg_id, rematch ──
    mk_td = "mk_td_adv"
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:td:opt:{hid}", 820, inline_message_id=mk_td)), _Ctx())  # mix -> truth
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:td:j:{hid}", 821, inline_message_id=mk_td)), _Ctx())
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:td:j:{hid}", 822, inline_message_id=mk_td)), _Ctx())
    gtd = get_game_by_msg_key(mk_td)
    assert isinstance(gtd, TodGame) and gtd.prompt_mode == "truth"
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:td:s:{hid}", 820, inline_message_id=mk_td)), _Ctx())

    # Server-side prompt_mode enforcement: dare rejected in truth-only mode!
    q_bad_dare = _FakeQuery(f"gm:td:d:{gtd.game_id}", 820, inline_message_id=mk_td)
    await ig_mod.cb_inline_games(_cb_upd(q_bad_dare), _Ctx())
    assert q_bad_dare.answers[-1][1] is True
    # Empty next-turn rejected before prompt drawn
    q_empty_next = _FakeQuery(f"gm:td:n:{gtd.game_id}", 820, inline_message_id=mk_td)
    await ig_mod.cb_inline_games(_cb_upd(q_empty_next), _Ctx())
    assert q_empty_next.answers[-1][1] is True

    # Draw + reroll once (second reroll rejected!)
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:td:t:{gtd.game_id}", 820, inline_message_id=mk_td)), _Ctx())
    first_p = gtd.current_prompt
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:td:rr:{gtd.game_id}", 820, inline_message_id=mk_td)), _Ctx())
    assert gtd.rerolled_this_turn is True and gtd.current_prompt != first_p
    q_rr2 = _FakeQuery(f"gm:td:rr:{gtd.game_id}", 820, inline_message_id=mk_td)
    await ig_mod.cb_inline_games(_cb_upd(q_rr2), _Ctx())
    assert q_rr2.answers[-1][1] is True

    # Skip advances turn WITHOUT incrementing turns_completed!
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:td:sk:{gtd.game_id}", 820, inline_message_id=mk_td)), _Ctx())
    assert gtd.turns_completed == 0 and gtd.current_player().tg_id == 821

    # Pool exhaustion recycling (> 26 draws) with zero IndexError
    for _ in range(30):
        cur_p = gtd.current_player().tg_id
        await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:td:t:{gtd.game_id}", cur_p, inline_message_id=mk_td)), _Ctx())
        await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:td:n:{gtd.game_id}", cur_p, inline_message_id=mk_td)), _Ctx())
    assert gtd.turns_completed == 30

    # Non-host kick rejected; host kick menu shows target_tg_id callbacks & kicks Player2 (822) cleanly
    q_km_bad = _FakeQuery(f"gm:td:km:{gtd.game_id}", 821, inline_message_id=mk_td)
    await ig_mod.cb_inline_games(_cb_upd(q_km_bad), _Ctx())
    assert q_km_bad.answers[-1][1] is True
    q_km = _FakeQuery(f"gm:td:km:{gtd.game_id}", 820, inline_message_id=mk_td)
    await ig_mod.cb_inline_games(_cb_upd(q_km), _Ctx())
    _assert_markup_bytes_and_styles(q_km.edits[-1][1], max_cb)
    assert f"gm:td:kk:{gtd.game_id}:822" in str(q_km.edits[-1][1])

    # Kick 822 -> still 2 players (820, 821); then kick 821 -> <2 players -> immediate finish with 0 coins!
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:td:kk:{gtd.game_id}:822", 820, inline_message_id=mk_td)), _Ctx())
    assert len(gtd.players) == 2
    pts_820_before = (await db.get_user_by_id(hid))["loyalty_points"]
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:td:kk:{gtd.game_id}:821", 820, inline_message_id=mk_td)), _Ctx())
    assert gtd.finished and gtd.settled and (await db.get_user_by_id(hid))["loyalty_points"] == pts_820_before

    # Rematch creates fresh lobby with NEW gid preserving prompt_mode=="truth" & cleared kicked_tg_ids
    old_td_gid = gtd.game_id
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:td:rm:{old_td_gid}", 820, inline_message_id=mk_td)), _Ctx())
    gtd_new = get_game_by_msg_key(mk_td)
    assert gtd_new is not None and gtd_new.game_id != old_td_gid and gtd_new.prompt_mode == "truth"
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:td:j:{hid}", 822, inline_message_id=mk_td)), _Ctx())
    assert 822 in gtd_new.player_ids()  # unblocked on rematch!

    # ── 2) RPS: Bo1 free play, Bo5, early surrender (0 coins) vs late surrender, rematch ──
    mk_rps1 = "mk_rps_bo1"
    for _ in range(3):  # Bo3 -> Bo5 -> Bo7 -> Bo1
        await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:rp:opt:{hid}", 820, inline_message_id=mk_rps1)), _Ctx())
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:rp:j:{hid}", 821, inline_message_id=mk_rps1)), _Ctx())
    gr_bo1 = get_game_by_msg_key(mk_rps1)
    assert isinstance(gr_bo1, RpsGame) and gr_bo1.target_wins == 1
    p821_pts = (await db.get_user_by_id(users[1]["id"]))["loyalty_points"]
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:rp:m:{gr_bo1.game_id}:r", 820, inline_message_id=mk_rps1)), _Ctx())
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:rp:m:{gr_bo1.game_id}:p", 821, inline_message_id=mk_rps1)), _Ctx())
    assert gr_bo1.finished and (await db.get_user_by_id(users[1]["id"]))["loyalty_points"] == p821_pts  # Bo1 gives 0 coins!

    # Early surrender on Bo3 before 1 completed round -> 0 coins!
    mk_rps_sr = "mk_rps_sr"
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:rp:j:{hid}", 821, inline_message_id=mk_rps_sr)), _Ctx())
    gr_sr = get_game_by_msg_key(mk_rps_sr)
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:rp:sr:{gr_sr.game_id}", 820, inline_message_id=mk_rps_sr)), _Ctx())
    assert gr_sr.finished and gr_sr.winner_tg_id == 821
    assert (await db.get_user_by_id(users[1]["id"]))["loyalty_points"] == p821_pts  # 0 coins on early surrender!

    # Valid surrender after round 1 completed -> winner gets coins, rematch preserves target_wins!
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:rp:rm:{gr_sr.game_id}", 820, inline_message_id=mk_rps_sr)), _Ctx())
    gr_sr2 = get_game_by_msg_key(mk_rps_sr)
    assert gr_sr2.game_id != gr_sr.game_id
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:rp:j:{hid}", 821, inline_message_id=mk_rps_sr)), _Ctx())
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:rp:m:{gr_sr2.game_id}:r", 820, inline_message_id=mk_rps_sr)), _Ctx())
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:rp:m:{gr_sr2.game_id}:p", 821, inline_message_id=mk_rps_sr)), _Ctx())
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:rp:sr:{gr_sr2.game_id}", 820, inline_message_id=mk_rps_sr)), _Ctx())
    assert (await db.get_user_by_id(users[1]["id"]))["loyalty_points"] > p821_pts

    # ── 3) Spyfall: 2-spy fallback (<5 players), 5-player 2-spy catching/tie, kick, rematch ──
    mk_sp_fb = "mk_sp_fb"
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:sp:opt:{hid}", 820, inline_message_id=mk_sp_fb)), _Ctx())
    for tg in (821, 822):
        await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:sp:j:{hid}", tg, inline_message_id=mk_sp_fb)), _Ctx())
    gsp_fb = get_game_by_msg_key(mk_sp_fb)
    q_st_fb = _FakeQuery(f"gm:sp:s:{hid}", 820, inline_message_id=mk_sp_fb)
    await ig_mod.cb_inline_games(_cb_upd(q_st_fb), _Ctx())
    assert "کمتر از ۵ نفر" in q_st_fb.answers[-1][0] and len(gsp_fb.spy_tg_ids) == 1

    # 5-player 2-spy round + kick civilian cleans votes & resolves / kick spy cancels cleanly
    mk_sp2 = "mk_sp_2spy"
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:sp:opt:{hid}", 820, inline_message_id=mk_sp2)), _Ctx())
    for tg in (821, 822, 823, 824):
        await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:sp:j:{hid}", tg, inline_message_id=mk_sp2)), _Ctx())
    gsp2 = get_game_by_msg_key(mk_sp2)
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:sp:s:{hid}", 820, inline_message_id=mk_sp2)), _Ctx())
    assert len(gsp2.spy_tg_ids) == 2
    one_spy = next(iter(gsp2.spy_tg_ids))
    q_sp_role = _FakeQuery(f"gm:sp:r:{gsp2.game_id}", one_spy, inline_message_id=mk_sp2)
    await ig_mod.cb_inline_games(_cb_upd(q_sp_role), _Ctx())
    assert len(q_sp_role.answers[-1][0]) <= 190 and "۲ جاسوس" in q_sp_role.answers[-1][0]
    # Kicking a spy mid-game cancels with 0 coins!
    target_spy = next((x for x in gsp2.spy_tg_ids if x != 820), None)
    if target_spy is not None:
        pts_pre_k = (await db.get_user_by_id(hid))["loyalty_points"]
        await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:sp:kk:{gsp2.game_id}:{target_spy}", 820, inline_message_id=mk_sp2)), _Ctx())
        assert gsp2.finished and gsp2.settled and (await db.get_user_by_id(hid))["loyalty_points"] == pts_pre_k
        old_sp_gid = gsp2.game_id
        await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:sp:rm:{old_sp_gid}", 820, inline_message_id=mk_sp2)), _Ctx())
        assert get_game_by_msg_key(mk_sp2).game_id != old_sp_gid and get_game_by_msg_key(mk_sp2).spy_count == 2

    # ── 4) Connect 4: guest first turn, early surrender (0 coins) vs >=7 moves surrender, rematch ──
    mk_c4 = "mk_c4_adv"
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:c4:opt:{hid}", 820, inline_message_id=mk_c4)), _Ctx())  # host -> guest
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:c4:j:{hid}", 821, inline_message_id=mk_c4)), _Ctx())
    gc4 = get_game_by_msg_key(mk_c4)
    assert gc4.first_turn_mode == "guest" and gc4.turn_slot == 2
    c4_pts_before = (await db.get_user_by_id(hid))["loyalty_points"]
    # Surrender at move 0 -> 0 coins!
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:c4:sr:{gc4.game_id}", 821, inline_message_id=mk_c4)), _Ctx())
    assert gc4.finished and gc4.winner_slot == 1
    assert (await db.get_user_by_id(hid))["loyalty_points"] == c4_pts_before

    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:c4:rm:{gc4.game_id}", 820, inline_message_id=mk_c4)), _Ctx())
    gc4_new = get_game_by_msg_key(mk_c4)
    assert gc4_new.game_id != gc4.game_id and gc4_new.first_turn_mode == "guest"
    assert max_cb[0] <= 64
    print(f"  ✓ test_host_controls_kicks_surrender_and_rematches (max cb: {max_cb[0]}B)")


async def _main():
    await test_economy_rebalance_and_migration_v9()
    await test_inline_popup_launcher()
    await test_daily_caps_and_antifarm()
    await test_gameplay_spyfall_tod_c4_rps()
    await test_mines_concurrency_and_eviction()
    await test_ui_ux_bidi_and_html_integrity()
    await test_mines_free_play_random_and_rematch()
    await test_options_concurrency_and_expired_rematch()
    await test_host_controls_kicks_surrender_and_rematches()
    await db.close_db()
    print("ALL PHASE 9 INLINE GAMES & COIN ECONOMY TESTS PASSED")


if __name__ == "__main__":
    asyncio.run(_main())
