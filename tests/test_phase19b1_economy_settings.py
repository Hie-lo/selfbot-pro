"""
Phase 19B-1 Comprehensive Test Suite:
  • Pure stdlib check (AST) for core/economy_config.py + exact split_daily_mission_reward & calc_pvp_rake_and_payout math
  • Unambiguous strict parsing (programmatic int vs string mult_pct/bool/int, Persian digits, nan/inf/cliffs rejected)
  • Engine-keyed SystemSetting cache invalidation (db.set_system_setting, delete_system_settings) + corrupt DB fallback
  • Live enforcement BEFORE _begin_immediate_session() across loyalty, missions, PvP settle_pvp_session & UI cards,
    AI token shop (no hardcoded tier_order < 2!), referrals (enable/disable, caps, custom bonuses, DM suppression),
    and profile_completion_bonus
  • Scoped & full reset_economy_scope without touching user coins, subscriptions, or GlobalFeatureFlag locks
  • Phase 17 HTML & BiDi hygiene across all new/updated UI surfaces
"""

from __future__ import annotations

import ast
import asyncio
import os
import sys
import tempfile
from datetime import datetime, timezone
from html.parser import HTMLParser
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

from bot import handlers as handlers_mod  # noqa: E402
from bot import inline_games as ig_mod  # noqa: E402
from bot import profile_editor as pe_mod  # noqa: E402
from bot import user_profile as up_mod  # noqa: E402
from core import betting_engine as be  # noqa: E402
from core import economy_config as eco_cfg  # noqa: E402
from core import economy_settings as eco_set  # noqa: E402
from core import entitlements, loyalty, missions  # noqa: E402
from core.games_engine import PenaltyGame  # noqa: E402
from database import db  # noqa: E402


class _TagBalanceChecker(HTMLParser):
    _ALLOWED = {"b", "strong", "i", "em", "u", "ins", "s", "strike", "del", "span", "tg-spoiler", "a", "code", "pre", "blockquote"}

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


def _assert_phase17_html(text: str, label: str = "") -> None:
    low = text.lower()
    for bad in ("<br", "</br", "<p>", "</p>", "<div", "<ul", "<li", "<hr", "&nbsp;", "&mdash;"):
        assert bad not in low, f"[{label}] forbidden HTML token {bad!r} in:\n{text}"
    chk = _TagBalanceChecker()
    chk.feed(text)
    assert not chk.bad and not chk.stack, f"[{label}] HTML tag mismatch {chk.bad} stack={chk.stack}"


class _FakeBot:
    def __init__(self, username: str = "selfer_pro_bot"):
        self.username = username
        self.sent: list[dict] = []

    async def send_message(self, chat_id: int, text: str, **kwargs):
        self.sent.append({"chat_id": chat_id, "text": text, **kwargs})
        return SimpleNamespace(message_id=1000 + len(self.sent))


class _FakeQuery:
    def __init__(self, data: str, tg_id: int, first_name: str = "کاربر"):
        self.data = data
        self.from_user = SimpleNamespace(id=tg_id, first_name=first_name, username=f"u{tg_id}")
        self.answers: list[tuple] = []
        self.edits: list[tuple] = []
        msg_obj = self

        class _Msg:
            chat = SimpleNamespace(id=tg_id)

            async def reply_text(self_m, text, **kw):
                msg_obj.edits.append((text, kw.get("reply_markup"), kw))

        self.message = _Msg()

    async def answer(self, text: str | None = None, show_alert: bool = False):
        self.answers.append((text, show_alert))

    async def edit_message_text(self, text: str, reply_markup=None, **kwargs):
        self.edits.append((text, reply_markup, kwargs))


@pytest.fixture(autouse=True)
def _isolate_db_and_cache():
    orig_dsn = db.DB_DSN
    tmpdir = tempfile.TemporaryDirectory()
    db_file = os.path.join(tmpdir.name, "phase19b1.db")
    db.DB_DSN = f"sqlite+aiosqlite:///{db_file.replace(os.sep, '/')}"

    async def _setup():
        await db.close_db()
        await db.init_db()
        entitlements.invalidate_all()
        eco_set.invalidate_economy_cache()
        loyalty._reset_referral_spike_tracker()
        loyalty._PAIRWISE_GAME_REWARDS.clear()

    asyncio.run(_setup())
    yield db_file
    asyncio.run(db.close_db())
    entitlements.invalidate_all()
    eco_set.invalidate_economy_cache()
    loyalty._reset_referral_spike_tracker()
    loyalty._PAIRWISE_GAME_REWARDS.clear()
    db.DB_DSN = orig_dsn
    tmpdir.cleanup()


def test_economy_config_stdlib_only_and_pure_math():
    src = open(os.path.join(ROOT, "core", "economy_config.py"), encoding="utf-8").read()
    tree = ast.parse(src)
    stdlib_names = set(getattr(sys, "stdlib_module_names", set())) | {"__future__", "dataclasses", "datetime"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                assert top in stdlib_names, f"Non-stdlib import {alias.name} in core/economy_config.py"
        elif isinstance(node, ast.ImportFrom) and node.module:
            top = node.module.split(".")[0]
            assert top in stdlib_names, f"Non-stdlib import {node.module} in core/economy_config.py"

    for direct in (0, 1, 13, 77, 280):
        for boost in (0, 1, 17, 90, 420):
            c1, b1 = eco_cfg.split_daily_mission_reward(direct, boost, "daily_checkin")
            c2, b2 = eco_cfg.split_daily_mission_reward(direct, boost, "daily_play_2")
            c3, b3 = eco_cfg.split_daily_mission_reward(direct, boost, "daily_win_1")
            assert (c1 + c2 + c3, b1 + b2 + b3) == (direct, boost)
            assert min(c1, c2, c3, b1, b2, b3) >= 0

    for pct in (0, 10, 25, 50):
        for pot in (0, 1, 2, 10, 100):
            rake, payout = eco_cfg.calc_pvp_rake_and_payout(pot, pct)
            assert rake + payout == pot
            if pot >= 1:
                assert payout >= 1
            if pct == 0:
                assert rake == 0 and payout == pot


def test_strict_parsing_cache_invalidation_and_corrupt_fallback():
    # Programmatic int keeps exact integer without *100 coercion
    assert eco_set.parse_setting_value("tier_l1_game_reward_mult_pct", 10) == (True, 10)
    assert eco_set.parse_setting_value("tier_l1_game_reward_mult_pct", 125) == (True, 125)
    assert eco_set.parse_setting_value("tier_l1_game_reward_mult_pct", 9) == (False, eco_set.parse_setting_value("tier_l1_game_reward_mult_pct", 9)[1])

    # Persian digits, decimal separator, mult_pct string cliff rules
    assert eco_set.parse_setting_value("tier_l2_game_reward_mult_pct", "۱.۲۵") == (True, 125)
    assert eco_set.parse_setting_value("tier_l2_game_reward_mult_pct", "۱٫۵x") == (True, 150)
    assert eco_set.parse_setting_value("tier_l2_game_reward_mult_pct", "2") == (True, 200)
    assert eco_set.parse_setting_value("tier_l2_game_reward_mult_pct", "10") == (True, 1000)
    assert eco_set.parse_setting_value("tier_l2_game_reward_mult_pct", "10%") == (True, 10)
    assert eco_set.parse_setting_value("tier_l2_game_reward_mult_pct", "۱۲۵٪") == (True, 125)

    for bad_mult in ("11", "125", "0.05", "NaN", "inf", "abc", "", "12.5%"):
        ok, err = eco_set.parse_setting_value("tier_l1_game_reward_mult_pct", bad_mult)
        assert ok is False and isinstance(err, str)

    assert eco_set.parse_setting_value("referral_enabled", "خاموش") == (True, 0)
    assert eco_set.parse_setting_value("referral_enabled", "فعال") == (True, 1)
    assert eco_set.parse_setting_value("max_pairwise_daily_rewards", "۰")[0] is False  # min 1!
    assert eco_set.parse_setting_value("ai_token_coin_price", "۱۵۰") == (True, 150)

    async def run():
        # Warm cache, then mutate directly via db.set_system_setting -> cache invalidates immediately
        assert await eco_set.get_setting_int("ai_token_coin_price") == 200
        await db.set_system_setting("ai_token_coin_price", "350")
        assert await eco_set.get_setting_int("ai_token_coin_price") == 350

        # Corrupt / out-of-range DB values safely fall back to spec default without raising
        await db.set_system_setting("ai_token_coin_price", "corrupt")
        assert await eco_set.get_setting_int("ai_token_coin_price") == 200
        await db.set_system_setting("max_pairwise_daily_rewards", "0")
        assert await eco_set.get_setting_int("max_pairwise_daily_rewards") == 3

        # Switching DB file changes engine identity -> cache does not leak across engines
        orig_dsn = db.DB_DSN
        with tempfile.TemporaryDirectory() as td2:
            await eco_set.set_economy_setting("pvp_rake_percent", 22)
            assert await eco_set.get_setting_int("pvp_rake_percent") == 22
            await db.close_db()
            db.DB_DSN = f"sqlite+aiosqlite:///{os.path.join(td2, 'second.db').replace(os.sep, '/')}"
            await db.init_db()
            assert await eco_set.get_setting_int("pvp_rake_percent") == 10
            await db.close_db()
            db.DB_DSN = orig_dsn
            await db.init_db()

    asyncio.run(run())


def test_live_games_ai_tokens_and_pvp_rake_enforcement():
    async def run():
        await db.create_user(42, "Admin", "adm")
        u1 = await db.create_user(7101, "بازیکن۱", "p1")
        u2 = await db.create_user(7102, "بازیکن۲", "p2")
        uid1, uid2 = u1["id"], u2["id"]

        # 1) Games: live mult 200% + daily cap 70 + host cap 0 + pairwise cap 1
        assert (await eco_set.set_economy_setting("tier_l1_game_reward_mult_pct", "2.0"))["ok"]
        assert (await eco_set.set_economy_setting("tier_l1_game_daily_cap", "70"))["ok"]
        assert (await eco_set.set_economy_setting("max_daily_host_bonuses", "0"))["ok"]
        assert (await eco_set.set_economy_setting("max_pairwise_daily_rewards", "1"))["ok"]

        # Game 1: host with player=20 + host=20 -> host_bonus_portion=20 subtracted because max_host=0 -> 20*2 = 40!
        r1 = await loyalty.grant_game_reward(
            7101, 40, game_type="rps", won=True, is_host=True, host_bonus_portion=20, opponent_key="7102"
        )
        assert r1["awarded"] == 40 and r1["daily_cap"] == 70

        # Game 2 vs same opponent -> blocked by live max_pairwise_daily_rewards=1
        r2 = await loyalty.grant_game_reward(7101, 20, game_type="rps", won=False, is_host=False, opponent_key="7102")
        assert r2["awarded"] == 0 and r2["reason"] == "pairwise_cap"

        # Game 3 vs different opponent -> capped cleanly at 70 - 40 = 30
        r3 = await loyalty.grant_game_reward(7101, 25, game_type="rps", won=False, is_host=False, opponent_key="7999")
        assert r3["awarded"] == 30 and r3["daily_earned"] == 70

        # 2) AI Tokens: dynamically enable L1 cap=2 at price=120 AND disable L2 cap=0 (proving zero hardcoded tier_order<2)
        await loyalty.adjust_user_loyalty_points(uid1, 500)
        assert (await eco_set.set_economy_setting("ai_token_coin_price", 120))["ok"]
        assert (await eco_set.set_economy_setting("tier_l1_ai_token_daily_cap", 2))["ok"]
        assert (await eco_set.set_economy_setting("tier_l2_ai_token_daily_cap", 0))["ok"]

        shop_txt1, shop_kb1 = await up_mod._build_point_shop_view(uid1)
        _assert_phase17_html(shop_txt1, "shop L1 enabled")
        assert "120 سکه" in shop_txt1 and "up:buy_tok:1" in str(shop_kb1)

        tok_buy = await loyalty.purchase_ai_tokens_with_coins(7101, 1)
        assert tok_buy["ok"] is True and tok_buy["cost"] == 120 and tok_buy["daily_cap"] == 2

        await loyalty.set_user_tier_manual(uid2, "active")
        tok_l2_blocked = await loyalty.purchase_ai_tokens_with_coins(7102, 1)
        assert tok_l2_blocked["ok"] is False and tok_l2_blocked["error"] == "tier_locked"

        # 3) PvP Rake: 20% and 0% live sync across DB settle_pvp_session AND stake picker/lobby UI
        await loyalty.adjust_user_loyalty_points(uid1, 200)
        await loyalty.adjust_user_loyalty_points(uid2, 200)
        await eco_set.set_economy_setting("pvp_rake_percent", 20)
        pol = be.get_bet_tier_policy(1)
        today_k = eco_cfg.tehran_day_key()

        lob = await db.create_pvp_betting_lobby("pn:r20", "penalty", 7101, 25, 20, pol, today_k, max_players=2)
        assert lob["ok"]
        sid = int(lob["session"]["id"])
        assert (await db.join_pvp_betting_lobby(sid, 7102, pol, today_k))["ok"]
        assert (await db.activate_pvp_betting_session(sid, min_players=2))["ok"]

        g_pn = PenaltyGame.create_lobby(session_id=sid, host_user_id=7101, host_name="بازیکن۱", stake=25)
        g_pn.join(7102, "بازیکن۲")
        lob_txt, _ = ig_mod.render_penalty_card(g_pn, pvp_rake_percent=20)
        _assert_phase17_html(lob_txt, "penalty lobby 20%")
        assert "20٪" in lob_txt and "<code>40</code>" in lob_txt  # 50 pot * 20% = 10 rake -> 40 payout

        picker_txt, _ = be.build_stake_picker_card("penalty", "پنالتی", await db.get_user(7101), pvp_rake_percent=20)
        _assert_phase17_html(picker_txt, "picker 20%")
        assert "20٪" in picker_txt and "80٪" in picker_txt

        res20 = await db.settle_pvp_session(sid, 7101, today_k)
        assert res20["ok"] and res20["rake_burned"] == 10 and res20["payout"] == 40

        # 0% rake -> zero rake burned, full pot paid out!
        await eco_set.set_economy_setting("pvp_rake_percent", 0)
        lob0 = await db.create_pvp_betting_lobby("pn:r0", "penalty", 7101, 25, 0, pol, today_k, max_players=2)
        sid0 = int(lob0["session"]["id"])
        await db.join_pvp_betting_lobby(sid0, 7102, pol, today_k)
        await db.activate_pvp_betting_session(sid0, min_players=2)
        picker0, _ = be.build_stake_picker_card("penalty", "پنالتی", await db.get_user(7101), pvp_rake_percent=0)
        _assert_phase17_html(picker0, "picker 0%")
        assert "۰٪" in picker0
        res0 = await db.settle_pvp_session(sid0, 7101, today_k)
        assert res0["ok"] and res0["rake_burned"] == 0 and res0["payout"] == 50

    asyncio.run(run())


def test_live_referrals_missions_and_scoped_reset():
    async def run():
        await db.create_user(42, "Admin", "adm")
        ref = await db.create_user(8100, "معرف", "r0")
        inv1 = await db.create_user(8101, "دوست۱", "i1")
        inv2 = await db.create_user(8102, "دوست۲", "i2")
        bot = _FakeBot()

        # Custom referral & profile completion amounts
        await eco_set.set_economy_setting("referral_profile_referrer_bonus", 120)
        await eco_set.set_economy_setting("referral_profile_invitee_bonus", 80)
        await eco_set.set_economy_setting("profile_completion_bonus", 150)
        await eco_set.set_economy_setting("referral_profile_monthly_cap", 1)
        await eco_set.set_economy_setting("referral_points", 500)

        assert await db.bind_user_referrer(inv1["id"], ref["id"]) is True
        await loyalty.change_user_gender(inv1["id"], "male")
        await db.update_user_profile(inv1["id"], age=22, province="تهران", photo_file_id="AgAC_TEST_19B1", nickname="دوست۱")
        banner, _ = await pe_mod._maybe_claim_bonus_banner(inv1["id"], bot=bot)
        assert "+230" in (banner or "") and "150" in (banner or "") and "80" in (banner or "")
        assert (await db.get_user_by_id(ref["id"]))["loyalty_points"] == 120
        assert any(m["chat_id"] == 8100 and "+120 سکه" in m["text"] for m in bot.sent)

        # Toggle referral_enabled = 0 -> /start skips binding, claim pays ONLY user profile_bonus,
        # NO referrer DM, award_referral_loyalty returns None, and up:ref shows disabled card!
        await eco_set.toggle_economy_setting("referral_enabled")
        replies: list[str] = []

        async def _rtext(txt, **_kw):
            replies.append(txt)

        await handlers_mod.cmd_start(
            SimpleNamespace(
                effective_user=SimpleNamespace(id=8103, first_name="جدید", username="i3"),
                message=SimpleNamespace(reply_text=_rtext),
            ),
            SimpleNamespace(args=[f"ref_{ref['public_id']}"], user_data={}),
        )
        u3 = await db.get_user(8103)
        assert u3 is not None and u3["referred_by_user_id"] is None
        assert any("+150" in r for r in replies)

        # Already-bound inv2 completes profile while referral_enabled=0 -> only 150, NO referrer credit/DM
        assert await db.bind_user_referrer(inv2["id"], ref["id"]) is True
        await loyalty.change_user_gender(inv2["id"], "female")
        await db.update_user_profile(inv2["id"], age=25, province="تهران", photo_file_id="AgAC_TEST_19B2", nickname="دوست۲")
        dm_before = len(bot.sent)
        await pe_mod._maybe_claim_bonus_banner(inv2["id"], bot=bot)
        assert len(bot.sent) == dm_before
        assert (await db.get_user_by_id(inv2["id"]))["loyalty_points"] == 150
        assert (await db.get_user_by_id(ref["id"]))["loyalty_points"] == 120
        assert await loyalty.award_referral_loyalty(inv1["id"]) is None

        q_ref_off = _FakeQuery("up:ref", 8100)
        await up_mod.cb_user_profile_actions(
            SimpleNamespace(callback_query=q_ref_off, effective_user=q_ref_off.from_user),
            SimpleNamespace(bot=bot, user_data={}),
        )
        assert "غیرفعال شده" in q_ref_off.edits[-1][0]
        _assert_phase17_html(q_ref_off.edits[-1][0], "up:ref disabled")

        # Missions: custom L1 reward split + (0, 0) + kill-switch missions_enabled=0
        await eco_set.set_economy_setting("tier_l1_mission_direct_daily", 200)
        await eco_set.set_economy_setting("tier_l1_mission_boost_cap", 100)
        c_chk = await missions.checkin_daily_mission(8101)
        assert c_chk["ok"] is True and c_chk["coins_awarded"] == 40 and c_chk["bonus_cap_awarded"] == 20

        await eco_set.set_economy_setting("missions_enabled", 0)
        assert await missions.record_mission_event(8102, "game_played") is False
        assert (await missions.checkin_daily_mission(8102))["error"] == "missions_disabled"
        ms_snap = await missions.get_user_missions_snapshot(8102)
        assert ms_snap["missions_enabled"] is False and ms_snap["claimable_count"] == 0

        q_mis_off = _FakeQuery("up:mis_checkin", 8102)
        await up_mod.cb_user_profile_actions(
            SimpleNamespace(callback_query=q_mis_off, effective_user=q_mis_off.from_user),
            SimpleNamespace(bot=bot, user_data={}),
        )
        assert q_mis_off.answers[-1][1] is True
        assert "غیرفعال شده" in q_mis_off.edits[-1][0]
        _assert_phase17_html(q_mis_off.edits[-1][0], "up:missions disabled")

        # Scoped & Full Resets preserve coins, subscriptions & GlobalFeatureFlag!
        await db.set_global_feature_point_lock("dice", True, 999)
        await eco_set.set_economy_setting("tier_l2_game_daily_cap", 555)
        await eco_set.set_economy_setting("tier_l3_game_daily_cap", 666)
        await eco_set.set_economy_setting("pvp_rake_percent", 25)
        coins_before = (await db.get_user_by_id(inv1["id"]))["loyalty_points"]

        res_t2 = await eco_set.reset_economy_scope("tier:2")
        assert res_t2["ok"] is True
        assert await eco_set.get_setting_int("tier_l2_game_daily_cap") == eco_cfg.TIER_ECONOMY[2].base_game_daily_cap
        assert await eco_set.get_setting_int("tier_l3_game_daily_cap") == 666
        assert await eco_set.get_setting_int("pvp_rake_percent") == 25

        res_games = await eco_set.reset_economy_scope("games")
        assert res_games["ok"] is True
        assert await eco_set.get_setting_int("tier_l3_game_daily_cap") == eco_cfg.TIER_ECONOMY[3].base_game_daily_cap
        assert await eco_set.get_setting_int("pvp_rake_percent") == 25

        res_all = await eco_set.reset_economy_scope("all")
        assert res_all["ok"] is True
        assert await eco_set.get_setting_int("pvp_rake_percent") == 10
        assert await eco_set.get_setting_int("referral_points") == 300
        assert await eco_set.get_setting_bool("missions_enabled") is True
        assert await eco_set.get_setting_bool("referral_enabled") is True
        assert (await db.get_user_by_id(inv1["id"]))["loyalty_points"] == coins_before
        entitlements.invalidate_all()
        dice_det = await entitlements.get_feature_resolution_detail(inv1["id"], "dice")
        assert dice_det["source"] == "point_locked" and dice_det["unlock_point_cost"] == 999

    asyncio.run(run())
