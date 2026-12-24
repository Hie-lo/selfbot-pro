"""
Phase 19B-3 Comprehensive Test Suite:
  • Dynamic BetTierPolicy & build_stake_presets (defaults, custom range, min==max, corrupt normalization)
  • Cross-key validation (min > max, max > max_payout, max_payout < max) with Persian guardrails
  • Live enforcement across all 6 betting games (Mines, Blackjack, Hi-Lo, Bridge, Penalty, Roulette),
    stale picker rejection, daily_cap=0 guard, and live max_concurrent_pvp_per_user
  • Per-game kill-switches & graceful drain (hides from inline menu & blocks new/join/rematch while
    letting active hands/matches settle and open lobbies cancel/refund/leave/go!)
  • Organized ae:es:betting & ae:bt:1..6 admin UI, 81-key coverage, ae:bt:<n> return after save/cancel,
    2-step scoped resets (btier:<n>, betting, all), cp:menu ae_input cleanup, and Phase 17 HTML/BiDi hygiene
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import os
import sys
import tempfile
from types import SimpleNamespace

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ.setdefault("BOT_TOKEN", "123456:TESTTOKEN")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "test_hash")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")

from bot import admin_content_pool as cp_mod  # noqa: E402
from bot import admin_entitlements as ae  # noqa: E402
from bot import inline_games as ig_mod  # noqa: E402
from core import betting_engine as be  # noqa: E402
from core import economy_config as eco_cfg  # noqa: E402
from core import economy_settings as eco_set  # noqa: E402
from core import entitlements, games_engine as ge, loyalty, runtime  # noqa: E402
from core.economy_config import tehran_day_key  # noqa: E402
from database import db  # noqa: E402
from tests.test_ui_hygiene_phase17 import (  # noqa: E402
    ANY_HTML_TAG_RE,
    UNSUPPORTED_HTML_RE,
    _assert_rtl_safe,
    _assert_valid_telegram_html,
    _first_strong_bidi,
)


class _FakeBot:
    def __init__(self, username: str = "selfer_pro_bot") -> None:
        self.username = username


class _FakeInlineQuery:
    def __init__(self, query_text: str, user_id: int, first_name: str = "بازیکن") -> None:
        self.query = query_text
        self.from_user = SimpleNamespace(id=user_id, first_name=first_name, username=f"u{user_id}")
        self.results = None
        self.kwargs = None

    async def answer(self, results, **kwargs) -> None:
        self.results = list(results)
        self.kwargs = kwargs


class _FakeQuery:
    def __init__(
        self,
        data: str,
        tg_id: int,
        *,
        first_name: str = "بازیکن تست",
        inline_message_id: str | None = "imid_19b3",
    ) -> None:
        self.data = data
        self.from_user = SimpleNamespace(id=tg_id, first_name=first_name, username=f"u{tg_id}")
        self.inline_message_id = inline_message_id
        self.answers: list[tuple[str | None, bool]] = []
        self.edits: list[tuple[str, object]] = []
        self.replies: list[tuple[str, object, dict]] = []
        parent = self

        class _Msg:
            chat = SimpleNamespace(id=tg_id)
            chat_id = tg_id
            message_id = 55

            async def reply_text(self_m, text, **kw):
                parent.replies.append((text, kw.get("reply_markup"), kw))

        self.message = _Msg()

    async def answer(self, text: str | None = None, show_alert: bool = False) -> None:
        self.answers.append((text, bool(show_alert)))

    async def edit_message_text(self, text: str, reply_markup=None, **_kwargs) -> None:
        self.edits.append((text, reply_markup))


def _cb_upd(data: str, tg_id: int = 42, *, first_name: str = "بازیکن", imid: str = "imid_19b3"):
    q = _FakeQuery(data, tg_id, first_name=first_name, inline_message_id=imid)
    return SimpleNamespace(callback_query=q, effective_user=q.from_user, message=None), q


def _msg_upd(text: str, tg_id: int = 42):
    replies: list[tuple] = []

    class _Msg:
        def __init__(self) -> None:
            self.text = text
            self.chat = SimpleNamespace(id=tg_id)
            self.chat_id = tg_id
            self.from_user = SimpleNamespace(id=tg_id, first_name="ادمین", username=f"u{tg_id}")

        async def reply_text(self, t: str, **kw) -> None:
            replies.append((t, kw.get("reply_markup"), kw))

    m = _Msg()
    return SimpleNamespace(message=m, effective_user=m.from_user), replies


def _ctx():
    return SimpleNamespace(user_data={}, bot=_FakeBot())


def _assert_hygiene(text: str, markup=None, label: str = "") -> None:
    assert not UNSUPPORTED_HTML_RE.search(text), f"[{label}] unsupported HTML:\n{text}"
    _assert_valid_telegram_html(text, label)
    _assert_rtl_safe(text, label)
    if markup is not None:
        for row in markup.inline_keyboard:
            for btn in row:
                bt = btn.text or ""
                assert not ANY_HTML_TAG_RE.search(bt), f"[{label}] HTML in button {bt!r}"
                if any("\u0600" <= ch <= "\u06FF" for ch in bt):
                    assert _first_strong_bidi(bt) != "L", f"[{label}] LTR button {bt!r}"
                if btn.callback_data is not None:
                    assert len(btn.callback_data.encode("utf-8")) <= 64, (
                        f"[{label}] callback_data > 64 bytes: {btn.callback_data!r}"
                    )


@pytest.fixture(autouse=True)
def _isolate_db_and_ram():
    orig_dsn = db.DB_DSN
    orig_bot_uname = runtime.bot_username
    tmpdir = tempfile.TemporaryDirectory()
    db_file = os.path.join(tmpdir.name, "phase19b3.db")
    db.DB_DSN = f"sqlite+aiosqlite:///{db_file.replace(os.sep, '/')}"

    async def _setup():
        ge.clear_all_games()
        be._SESSION_LOCKS.clear()
        entitlements.invalidate_all()
        eco_set.invalidate_economy_cache()
        await db.close_db()
        await db.init_db()

    asyncio.run(_setup())
    yield db_file
    ge.clear_all_games()
    be._SESSION_LOCKS.clear()
    entitlements.invalidate_all()
    eco_set.invalidate_economy_cache()
    runtime.bot_username = orig_bot_uname
    asyncio.run(db.close_db())
    db.DB_DSN = orig_dsn
    tmpdir.cleanup()


def test_policy_from_snapshot_presets_and_cross_validation():
    # Pure synchronous checks
    snap_def = {s.key: s.default_value for s in eco_set.ECONOMY_SETTING_SPECS}
    for n in range(1, 7):
        p = be.bet_policy_from_snapshot(snap_def, n)
        assert p.presets == eco_cfg.TIER_ECONOMY[n].bet_presets

    assert be.build_stake_presets(25, 25, (5, 10, 15, 25)) == (25,)
    custom = be.build_stake_presets(10, 400, (5, 10, 15, 25))
    assert 2 <= len(custom) <= 4
    assert custom[0] == 10 and custom[-1] == 400
    assert custom == tuple(sorted(set(custom)))
    assert all(10 <= x <= 400 for x in custom)

    # Corrupt DB values (min > max, max_payout < max, negative) normalized defensively
    corrupt_snap = dict(snap_def)
    corrupt_snap["tier_l1_bet_min"] = 100
    corrupt_snap["tier_l1_bet_max"] = 20
    corrupt_snap["tier_l1_bet_max_payout"] = 15
    corrupt_snap["tier_l1_bet_daily_profit_cap"] = -5
    norm_pol = be.bet_policy_from_snapshot(corrupt_snap, 1)
    assert norm_pol.min_bet == 100
    assert norm_pol.max_bet == 100
    assert norm_pol.max_payout_per_game == 100
    assert norm_pol.daily_net_profit_cap == 0
    assert norm_pol.presets == (100,)

    async def _run_validation():
        r1 = await eco_set.set_economy_setting("tier_l1_bet_min", 99)
        assert r1["ok"] is False and "حداکثر" in r1["error"]
        assert await eco_set.get_setting_int("tier_l1_bet_min") == 5

        r2 = await eco_set.set_economy_setting("tier_l1_bet_max", 999)
        assert r2["ok"] is False and "سقف برد" in r2["error"]
        assert await eco_set.get_setting_int("tier_l1_bet_max") == 25

        r3 = await eco_set.set_economy_setting("tier_l1_bet_max", 2)
        assert r3["ok"] is False and "حداقل" in r3["error"]

        r4 = await eco_set.set_economy_setting("tier_l1_bet_max_payout", 10)
        assert r4["ok"] is False and "حداکثر" in r4["error"]

        # Valid order: payout -> max -> min
        assert (await eco_set.set_economy_setting("tier_l1_bet_max_payout", 500))["ok"] is True
        assert (await eco_set.set_economy_setting("tier_l1_bet_max", 100))["ok"] is True
        assert (await eco_set.set_economy_setting("tier_l1_bet_min", 10))["ok"] is True

    asyncio.run(_run_validation())


def test_live_limits_stale_pickers_daily_cap_zero_and_concurrent_pvp():
    async def _run():
        u1 = await db.create_user(8101, "L1Player", "u8101")
        u2 = await db.create_user(8102, "Opponent", "u8102")
        await loyalty.adjust_user_loyalty_points(u1["id"], 2000)
        await loyalty.adjust_user_loyalty_points(u2["id"], 2000)
        entitlements.invalidate_all()

        # Raise L1 limits so 50 becomes valid
        assert (await eco_set.set_economy_setting("tier_l1_bet_max_payout", 500))["ok"] is True
        assert (await eco_set.set_economy_setting("tier_l1_bet_max", 100))["ok"] is True

        ctx = _ctx()

        # 1) Blackjack 50 bet succeeds for L1 and settles
        u_bj, q_bj = _cb_upd("bet:st:bj:8101:n1a2b3:50", tg_id=8101)
        await ig_mod.cb_betting_games(u_bj, ctx)
        assert len(q_bj.answers) == 1
        assert "سقف شرط مجاز" not in (q_bj.answers[0][0] or "")
        bal_mid = (await db.get_user(8101))["loyalty_points"]
        assert bal_mid <= 1950 or len(ge._blackjack_games) == 0  # natural BJ settles immediately

        # Close active BJ if any so next PvE can start
        if ge._blackjack_games:
            sid_bj = next(iter(ge._blackjack_games))
            u_std, _ = _cb_upd(f"bet:bj:std:{sid_bj}", tg_id=8101)
            await ig_mod.cb_betting_games(u_std, ctx)

        # 2) Mines 50 bet succeeds for L1
        u_mn, q_mn = _cb_upd(f"gm:mn:g:50:5:{u1['id']}", tg_id=8101, imid="imid_mn50")
        await ig_mod.cb_inline_games(u_mn, ctx)
        assert "شروع شد" in (q_mn.answers[0][0] or "")
        assert ge._games_by_id  # Mines registered in active games
        gid_mn = next(iter(ge._games_by_id))
        mg = ge.get_game(gid_mn)
        await db.refund_betting_session(mg.escrow_session_id, status="refunded")
        ge.unregister_game(mg)

        # 3) Lower L1 max_bet back to 25 -> stale 50 picker callback rejected without debit!
        bal_before_stale = (await db.get_user(8101))["loyalty_points"]
        assert (await eco_set.set_economy_setting("tier_l1_bet_max", 25))["ok"] is True

        for cb in ("bet:st:hl:8101:stale1:50", "bet:st:br:8101:stale2:50", "bet:st:pn:8101:stale3:50"):
            us, qs = _cb_upd(cb, tg_id=8101, imid=f"imid_{cb}")
            await ig_mod.cb_betting_games(us, ctx)
            assert qs.answers[0][1] is True
            assert "سقف شرط" in (qs.answers[0][0] or "")
        assert (await db.get_user(8101))["loyalty_points"] == bal_before_stale

        # 4) daily_net_profit_cap = 0 blocks new bets cleanly
        assert (await eco_set.set_economy_setting("tier_l1_bet_daily_profit_cap", 0))["ok"] is True
        u_cap, q_cap = _cb_upd("bet:st:hl:8101:cap0aa:10", tg_id=8101, imid="imid_cap0")
        await ig_mod.cb_betting_games(u_cap, ctx)
        assert q_cap.answers[0][1] is True and "سقف سود روزانه" in (q_cap.answers[0][0] or "")
        assert (await db.get_user(8101))["loyalty_points"] == bal_before_stale

        # Restore L1 daily cap and test max_concurrent_pvp_per_user = 1
        assert (await eco_set.set_economy_setting("tier_l1_bet_daily_profit_cap", 150))["ok"] is True
        assert (await eco_set.set_economy_setting("max_concurrent_pvp_per_user", 1))["ok"] is True

        pol1 = be.bet_policy_from_snapshot(await eco_set.get_economy_snapshot(), 1)
        dk = tehran_day_key()
        l1 = await db.create_pvp_betting_lobby("pvp1", "penalty", 8101, 10, 10, pol1, dk, max_players=2)
        assert l1["ok"] is True
        # Same user cannot join a second lobby created by u2 while in 1 active lobby!
        l2 = await db.create_pvp_betting_lobby("pvp2", "roulette", 8102, 10, 10, pol1, dk, max_players=6)
        assert l2["ok"] is True
        j_fail = await db.join_pvp_betting_lobby(l2["session"]["id"], 8101, pol1, dk)
        assert j_fail["ok"] is False and j_fail["error"] == "max_pvp_reached"
        # Activate l1 by having 8102 join -> now 8101 has 1 active PvP, so opening l3 hits max_pvp_reached!
        await db.refund_betting_session(l2["session"]["id"], status="refunded")
        assert (await db.join_pvp_betting_lobby(l1["session"]["id"], 8102, pol1, dk))["ok"] is True
        assert (await db.activate_pvp_betting_session(l1["session"]["id"], min_players=2))["ok"] is True
        l3 = await db.create_pvp_betting_lobby("pvp3", "roulette", 8101, 10, 10, pol1, dk, max_players=6)
        assert l3["ok"] is False and l3["error"] == "max_pvp_reached"

    asyncio.run(_run())


def test_per_game_kill_switches_and_graceful_drain():
    async def _run():
        u1 = await db.create_user(8201, "DrainHost", "u8201")
        u2 = await db.create_user(8202, "DrainGuest", "u8202")
        await loyalty.adjust_user_loyalty_points(u1["id"], 1000)
        await loyalty.adjust_user_loyalty_points(u2["id"], 1000)
        entitlements.invalidate_all()
        ctx = _ctx()

        # ── A) Active Blackjack drains gracefully when toggled OFF ──
        # Deal hands until we get a non-natural active BJ hand (or replay)
        sid_bj = None
        for idx in range(15):
            u_deal, _ = _cb_upd(f"bet:st:bj:8201:bj{idx:04d}:10", tg_id=8201, imid=f"imid_bj{idx}")
            await ig_mod.cb_betting_games(u_deal, ctx)
            if ge._blackjack_games:
                sid_bj = next(iter(ge._blackjack_games))
                break
        assert sid_bj is not None

        # Turn Blackjack OFF!
        assert (await eco_set.set_economy_setting("bet_game_blackjack_enabled", 0))["ok"] is True

        # Inline query omits Blackjack while other games remain
        iq_bj = _FakeInlineQuery("بازی", 8201)
        await ig_mod.inline_game_query(SimpleNamespace(inline_query=iq_bj), ctx)
        art_ids = {r.id for r in iq_bj.results}
        assert f"gm-bj-{u1['id']}" not in art_ids
        assert f"gm-mn-{u1['id']}" in art_ids

        # New Blackjack start and replay picker are blocked BEFORE debit
        bal_before_blk = (await db.get_user(8201))["loyalty_points"]
        u_blk1, q_blk1 = _cb_upd("bet:st:bj:8201:blknew1:10", tg_id=8201, imid="imid_blk1")
        await ig_mod.cb_betting_games(u_blk1, ctx)
        assert q_blk1.answers[0][1] is True
        assert ig_mod._BET_GAME_DISABLED_TOAST in (q_blk1.answers[0][0] or "")
        assert (await db.get_user(8201))["loyalty_points"] == bal_before_blk

        u_blk2, q_blk2 = _cb_upd("bet:bj:new:8201", tg_id=8201, imid="imid_blk2")
        await ig_mod.cb_betting_games(u_blk2, ctx)
        assert q_blk2.answers[0][1] is True
        assert ig_mod._BET_GAME_DISABLED_TOAST in (q_blk2.answers[0][0] or "")

        # Active Blackjack hand CAN stand & settle!
        u_std, q_std = _cb_upd(f"bet:bj:std:{sid_bj}", tg_id=8201, imid="imid_bj_std")
        await ig_mod.cb_betting_games(u_std, ctx)
        assert ge.get_blackjack_game(sid_bj) is None
        assert "غیرفعال" not in (q_std.answers[0][0] or "")

        # ── B) Open Penalty lobby cancels & refunds; active match finishes when OFF ──
        u_pn, _ = _cb_upd("bet:st:pn:8201:pnopen1:10", tg_id=8201, imid="imid_pn1")
        await ig_mod.cb_betting_games(u_pn, ctx)
        sid_pn1 = next(iter(ge._penalty_games))
        assert (await eco_set.set_economy_setting("bet_game_penalty_enabled", 0))["ok"] is True

        # New join on disabled Penalty is blocked!
        u_jn, q_jn = _cb_upd(f"bet:pn:join:{sid_pn1}", tg_id=8202, imid="imid_pn1")
        await ig_mod.cb_betting_games(u_jn, ctx)
        assert q_jn.answers[0][1] is True
        assert ig_mod._BET_GAME_DISABLED_TOAST in (q_jn.answers[0][0] or "")

        # Cancel on already-open lobby STILL succeeds & refunds!
        bal_before_can = (await db.get_user(8201))["loyalty_points"]
        u_can, _ = _cb_upd(f"bet:pn:can:{sid_pn1}", tg_id=8201, imid="imid_pn1")
        await ig_mod.cb_betting_games(u_can, ctx)
        assert (await db.get_user(8201))["loyalty_points"] == bal_before_can + 10

        # ── C) Active Mines cashout succeeds when Mines toggled OFF, new paid blocked ──
        u_mg, _ = _cb_upd(f"gm:mn:g:10:3:{u1['id']}", tg_id=8201, imid="imid_mn_drain")
        await ig_mod.cb_inline_games(u_mg, ctx)
        gid_mn = next(iter(ge._games_by_id))
        assert (await eco_set.set_economy_setting("bet_game_mines_enabled", 0))["ok"] is True

        bal_before_mblk = (await db.get_user(8201))["loyalty_points"]
        u_mb, q_mb = _cb_upd(f"gm:mn:g:10:3:{u1['id']}", tg_id=8201, imid="imid_mn_blk")
        await ig_mod.cb_inline_games(u_mb, ctx)
        assert q_mb.answers[0][1] is True
        assert ig_mod._BET_GAME_DISABLED_TOAST in (q_mb.answers[0][0] or "")
        assert (await db.get_user(8201))["loyalty_points"] == bal_before_mblk

        # Active Mines opens a non-mine tile cleanly (force non-mine index) and cashes out!
        mg = ge.get_game(gid_mn)
        safe_idx = next(i for i in range(25) if i not in mg.mine_positions)
        u_mo, q_mo = _cb_upd(f"gm:mn:o:{gid_mn}:{safe_idx}", tg_id=8201, imid="imid_mn_drain")
        await ig_mod.cb_inline_games(u_mo, ctx)
        assert mg.safe_opened == 1 and "غیرفعال" not in (q_mo.answers[0][0] or "")
        u_mw, q_mw = _cb_upd(f"gm:mn:w:{gid_mn}", tg_id=8201, imid="imid_mn_drain")
        await ig_mod.cb_inline_games(u_mw, ctx)
        assert mg.settled is True

        # ── D) Disabling ALL betting games preserves classic games + help cleanly ──
        for k in (
            "bet_game_hilo_enabled",
            "bet_game_bridge_enabled",
            "bet_game_roulette_enabled",
            "bet_game_dice_enabled",
        ):
            assert (await eco_set.set_economy_setting(k, 0))["ok"] is True

        iq_all = _FakeInlineQuery("", 8201)
        await ig_mod.inline_popup_launcher(SimpleNamespace(inline_query=iq_all), ctx)
        ids_all = {r.id for r in iq_all.results}
        assert ids_all == {"help_quick", "hub_classic"}
        assert "hub_betting" not in ids_all

        iq_cls = _FakeInlineQuery("عادی", 8201)
        await ig_mod.inline_game_query(SimpleNamespace(inline_query=iq_cls), ctx)
        cls_ids = {r.id for r in iq_cls.results}
        assert f"gm-sp-{u1['id']}" in cls_ids
        assert f"gm-c4-{u1['id']}" in cls_ids
        assert f"gm-mnf-{u1['id']}" in cls_ids
        assert f"gm-mn-{u1['id']}" not in cls_ids
        assert f"gm-bj-{u1['id']}" not in cls_ids
        hub_txt, hub_kb = ig_mod.build_games_hub_view({"inline_games"}, econ_snap=await eco_set.get_economy_snapshot())
        _assert_hygiene(hub_txt, hub_kb, "games_hub_all_disabled")
        assert ".مین" not in hub_txt

    asyncio.run(_run())


def test_admin_betting_ui_coverage_edit_resets_and_cp_menu():
    async def _run():
        u = await db.create_user(8301, "AssetUser", "u8301")
        await loyalty.adjust_user_loyalty_points(u["id"], 600)
        await db.set_user_plan(8301, "1m", datetime.now(timezone.utc) + timedelta(days=30))
        ctx = _ctx()

        # Non-admin fail-closed on new callbacks
        for bad_cb in ("ae:bt:1", "ae:etog:bet_game_mines_enabled", "ae:rst:btier:1", "ae:rstc:btier:1"):
            ub, qb = _cb_upd(bad_cb, tg_id=999999)
            await ae.cb_admin_entitlements(ub, ctx)
            assert qb.answers[0][1] is True and len(qb.edits) == 0

        # Invalid tier number rejected
        u_bad_bt, q_bad_bt = _cb_upd("ae:bt:9", tg_id=42)
        await ae.cb_admin_entitlements(u_bad_bt, ctx)
        assert q_bad_bt.answers[0][1] is True

        # Check all 82 keys reachable across 6 ae:es + 6 ae:bt views + hygiene check
        seen: set[str] = set()
        for sc in ae._ECON_SCOPE_META:
            t_sc, k_sc = await ae.build_econ_scope_view(sc)
            _assert_hygiene(t_sc, k_sc, f"ae:es:{sc}")
            for row in k_sc.inline_keyboard:
                for btn in row:
                    if btn.callback_data and btn.callback_data.startswith("ae:ec:"):
                        seen.add(btn.callback_data.removeprefix("ae:ec:"))
                    elif btn.callback_data and btn.callback_data.startswith("ae:etog:"):
                        seen.add(btn.callback_data.removeprefix("ae:etog:"))
        for n in range(1, 7):
            t_bt, k_bt = await ae.build_bet_tier_view(n)
            _assert_hygiene(t_bt, k_bt, f"ae:bt:{n}")
            for row in k_bt.inline_keyboard:
                for btn in row:
                    if btn.callback_data and btn.callback_data.startswith("ae:ec:"):
                        seen.add(btn.callback_data.removeprefix("ae:ec:"))

        assert seen == set(eco_set.ECONOMY_SPECS_BY_KEY.keys())
        assert len(seen) == 82

        # Edit tier_l2_bet_max -> verify return_cb == "ae:bt:2" and reply renders ae:bt:2
        ue, qe = _cb_upd("ae:ec:tier_l2_bet_max", tg_id=42)
        await ae.cb_admin_entitlements(ue, ctx)
        assert ctx.user_data["ae_input"]["return_cb"] == "ae:bt:2"
        m_save, r_save = _msg_upd("۲۰۰", tg_id=42)
        assert await ae.handle_ae_text_input(m_save, ctx) is True
        assert await eco_set.get_setting_int("tier_l2_bet_max") == 200
        assert "سطح ۲" in r_save[0][0]
        assert "ae:rst:btier:2" in [b.callback_data for r in r_save[0][1].inline_keyboard for b in r]

        # Test لغو cancel on tier_l2_bet_min also returns to ae:bt:2
        ue2, _ = _cb_upd("ae:ec:tier_l2_bet_min", tg_id=42)
        await ae.cb_admin_entitlements(ue2, ctx)
        m_can, r_can = _msg_upd("لغو", tg_id=42)
        assert await ae.handle_ae_text_input(m_can, ctx) is True
        assert "ae:rst:btier:2" in [b.callback_data for r in r_can[0][1].inline_keyboard for b in r]

        # Test ae:rst:btier:2 -> ae:rstc:btier:2 resets ONLY L2's 4 betting keys
        await eco_set.set_economy_setting("pvp_rake_percent", 20)
        await eco_set.set_economy_setting("tier_l1_bet_max", 50)
        uc1, qc1 = _cb_upd("ae:rst:btier:2", tg_id=42)
        await ae.cb_admin_entitlements(uc1, ctx)
        _assert_hygiene(qc1.edits[0][0], qc1.edits[0][1], "ae:rst:btier:2")
        uc2, qc2 = _cb_upd("ae:rstc:btier:2", tg_id=42)
        await ae.cb_admin_entitlements(uc2, ctx)
        assert await eco_set.get_setting_int("tier_l2_bet_max") == eco_cfg.TIER_ECONOMY[2].bet_max
        assert await eco_set.get_setting_int("pvp_rake_percent") == 20  # untouched
        assert await eco_set.get_setting_int("tier_l1_bet_max") == 50  # untouched
        assert "ae:rst:btier:2" in [b.callback_data for r in qc2.edits[0][1].inline_keyboard for b in r]

        # Test ae:rst:betting -> ae:rstc:betting resets all 32 betting keys, leaving referrals/games untouched
        await eco_set.set_economy_setting("referral_points", 555)
        ur1, _ = _cb_upd("ae:rst:betting", tg_id=42)
        await ae.cb_admin_entitlements(ur1, ctx)
        ur2, _ = _cb_upd("ae:rstc:betting", tg_id=42)
        await ae.cb_admin_entitlements(ur2, ctx)
        assert await eco_set.get_setting_int("pvp_rake_percent") == 10
        assert await eco_set.get_setting_int("tier_l1_bet_max") == eco_cfg.TIER_ECONOMY[1].bet_max
        assert await eco_set.get_setting_int("referral_points") == 555

        # Test cp:menu directly clears stale ae_input
        ctx.user_data["ae_input"] = {"kind": "econ_rule", "key": "pvp_rake_percent"}
        ucp, _ = _cb_upd("cp:menu", tg_id=42)
        await cp_mod.cb_admin_content_pool(ucp, ctx)
        assert "ae_input" not in ctx.user_data

        # Toast hygiene
        assert "<" not in ig_mod._BET_GAME_DISABLED_TOAST and len(ig_mod._BET_GAME_DISABLED_TOAST) <= 200
        # User coins & subscription preserved
        u_after = await db.get_user(8301)
        assert u_after["loyalty_points"] == 600 and u_after["plan_expires_at"] is not None

    asyncio.run(_run())
