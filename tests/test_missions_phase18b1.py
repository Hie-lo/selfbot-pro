"""
تست‌های جامع فاز 18B-1:
  • حفظ stdlib-only بودن core/economy_config.py و تقسیم دقیق پاداش ۶ سطح + ۶۰۰ سکه دستاوردها
  • بسته شدن باگ EV مثبت ۵ سکه‌ای Mines و کفِ مصنوعی ضرب/برد
  • جدول user_missions، مهاجرت یک‌باره‌ی migration_v18b_missions و بک‌فیل تاریخی دقیق
  • عملیات اتمیک checkin_daily_mission، claim_mission_reward، snapshot فقط-خواندنی و ریست روزانه تهران
  • قلاب‌های تماماً post-commit ضد-فارم روی بازی رایگان، مین‌روب، PvE/PvP، خرید، یادآور و رفرال
"""

from __future__ import annotations

import ast
import asyncio
import math
import os
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone

import pytest

_TMP_DIR = tempfile.mkdtemp(prefix="selfbot_phase18b1_")
_DB_FILE = os.path.join(_TMP_DIR, "test_phase18b1.db")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_FILE}"
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("SESSION_SECRET_KEY", "test_secret_key_for_ci_32_bytes_min")

from sqlalchemy import func, select  # noqa: E402

from bot import inline_games as ig_mod  # noqa: E402
from core import economy_config as eco_cfg  # noqa: E402
from core import entitlements, games_engine as ge, loyalty, missions  # noqa: E402
from core.betting_engine import get_bet_tier_policy  # noqa: E402
from core.games_engine import Connect4Game, MinesGame, TodGame  # noqa: E402
from database import db  # noqa: E402
from database.models import (  # noqa: E402
    Reminder,
    UserDailyGameStat,
    UserGameStat,
    UserMissionProgress,
    UserPurchasedFeature,
    utcnow,
)


async def _reset_fresh_db() -> None:
    await db.close_db()
    for p in (_DB_FILE, f"{_DB_FILE}-wal", f"{_DB_FILE}-shm"):
        if os.path.exists(p):
            os.remove(p)
    entitlements.invalidate_all()
    loyalty._PAIRWISE_GAME_REWARDS.clear()
    await db.init_db()


def test_config_stdlib_only_reward_split_and_mines_ev_math() -> None:
    with open(eco_cfg.__file__, "r", encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.add(node.module.split(".")[0])
    forbidden = [m for m in imports if m in {"database", "core", "bot", "plugins", "config", "sqlalchemy", "telegram"}]
    assert forbidden == []

    # تقسیم دقیق پاداش روزانه و افزایش سقف در هر ۶ سطح بدون حتی ۱ سکه خطا
    for order in range(1, 7):
        eco = eco_cfg.get_tier_economy(order)
        parts = [eco_cfg.get_daily_mission_reward(order, m.key) for m in eco_cfg.DAILY_MISSION_SPECS]
        assert sum(c for c, _b in parts) == eco.mission_direct_daily
        assert sum(b for _c, b in parts) == eco.mission_boost_cap
        assert eco_cfg.get_mission_reward(order, eco_cfg.DAILY_MISSION_SPECS[0].key) == parts[0]

    assert sum(m.fixed_coins for m in eco_cfg.MILESTONE_MISSION_SPECS) == 600

    # قفل ریاضی EV منفی در مین‌روب across کل ترکیب‌های معتبر
    assert ge.calc_mines_payout(5, 3, 1) == 5
    assert ge.calc_mines_payout(5, 3, 0) == 0
    assert ge.calc_mines_payout(0, 3, 2) == 0
    for bet in (5, 10, 15, 25, 50, 100, 500, 750):
        for mines in (1, 3, 5, 10):
            for revealed in (1, 2, 3):
                p_win = math.comb(25 - mines, revealed) / math.comb(25, revealed)
                payout = ge.calc_mines_payout(bet, mines, revealed)
                assert p_win * payout <= 0.94 * bet + 1e-9, (bet, mines, revealed, payout, p_win * payout)


@pytest.mark.asyncio
async def test_migration_v18b_backfill_and_readonly_snapshot() -> None:
    await db.close_db()
    for p in (_DB_FILE, f"{_DB_FILE}-wal", f"{_DB_FILE}-shm"):
        if os.path.exists(p):
            os.remove(p)

    # شبیه‌سازی دیتابیس قبل از فاز 18B با تاریخچه معتبر + رفرال‌های تاییدنشده
    await db.init_db()
    u1 = await db.create_user(21001, "RefVerified", "rv")
    u2 = await db.create_user(21002, "InvVerified", "iv")
    u3 = await db.create_user(21003, "RefRawOnly", "rr")
    u4 = await db.create_user(21004, "InvRawUnverified", "ir")
    uid1, uid2, uid3, uid4 = u1["id"], u2["id"], u3["id"], u4["id"]

    await db.close_db()
    con = sqlite3.connect(_DB_FILE)
    try:
        con.execute("DELETE FROM user_missions")
        con.execute("DELETE FROM system_settings WHERE key = 'migration_v18b_missions'")
        con.execute(
            "INSERT INTO user_game_stats (user_id, game_key, plays_count, wins_count, last_played_at) "
            "VALUES (?, 'spyfall', 12, 6, 1780000000.0)",
            (uid1,),
        )
        con.execute(
            "INSERT INTO user_purchased_features (user_id, feature_key, points_spent, purchased_at) "
            "VALUES (?, 'translate', 750, 1780000000.0)",
            (uid1,),
        )
        con.execute(
            "INSERT INTO reminders (user_id, local_id, telegram_id, task_text, trigger_at_utc, pre_alert_sent, next_fire_at_utc, status, created_at_utc) "
            "VALUES (?, 1, 21001, 'تست', '2026-12-20T10:00:00+00:00', 0, '2026-12-20T10:00:00+00:00', 'pending', '2026-12-19T10:00:00+00:00')",
            (uid1,),
        )
        con.execute("UPDATE users SET ai_token_shop_count = 1 WHERE id = ?", (uid2,))
        con.execute(
            "UPDATE users SET referred_by_user_id = ?, referral_profile_rewarded = 1 WHERE id = ?",
            (uid1, uid2),
        )
        # رفرال تاییدنشده (بدون پاداش پروفایل یا اشتراک) نباید ms_first_referral بگیرد
        con.execute(
            "UPDATE users SET referred_by_user_id = ?, referral_profile_rewarded = 0, referral_rewarded = 0 WHERE id = ?",
            (uid3, uid4),
        )
        con.commit()
    finally:
        con.close()

    await db.init_db()
    # اجرای دوباره init_db برای اثبات idempotency
    await db.init_db()

    snap1 = await missions.get_user_missions_snapshot(21001)
    assert snap1["ok"] is True
    ms1 = {m["key"]: m for m in snap1["milestones"]}
    assert ms1["ms_first_game"]["progress"] == 1 and ms1["ms_first_game"]["claimable"] is True
    assert ms1["ms_ten_games"]["progress"] == 10 and ms1["ms_ten_games"]["claimable"] is True
    assert ms1["ms_five_wins"]["progress"] == 5 and ms1["ms_five_wins"]["claimable"] is True
    assert ms1["ms_first_shop"]["progress"] == 1 and ms1["ms_first_shop"]["claimable"] is True
    assert ms1["ms_first_reminder"]["progress"] == 1 and ms1["ms_first_reminder"]["claimable"] is True
    assert ms1["ms_first_referral"]["progress"] == 1 and ms1["ms_first_referral"]["claimable"] is True
    # 6 دستاورد تکمیل‌شده + 1 حضور روزانه آماده = 7
    assert snap1["claimable_count"] == 7

    snap2 = await missions.get_user_missions_snapshot(21002)
    ms2 = {m["key"]: m for m in snap2["milestones"]}
    assert ms2["ms_first_shop"]["progress"] == 1 and ms2["ms_first_shop"]["claimable"] is True

    snap3 = await missions.get_user_missions_snapshot(21003)
    ms3 = {m["key"]: m for m in snap3["milestones"]}
    assert ms3["ms_first_referral"]["progress"] == 0 and ms3["ms_first_referral"]["claimable"] is False
    # حضور روزانه روی کاربر تازه باعث می‌شود claimable_count >= 1 باشد
    assert snap3["claimable_count"] == 1

    # افزایش UserGameStat پس از مهاجرت (مثل بازی آزاد) نباید به snapshot نشت کند
    async with db.get_session_factory()() as s:
        s.add(
            UserGameStat(
                user_id=uid4,
                game_key="mines",
                plays_count=5,
                wins_count=3,
                last_played_at=1780000100.0,
            )
        )
        await s.commit()

    snap4_before = await missions.get_user_missions_snapshot(21004)
    ms4 = {m["key"]: m for m in snap4_before["milestones"]}
    assert ms4["ms_first_game"]["progress"] == 0
    assert ms4["ms_ten_games"]["progress"] == 0
    assert ms4["ms_five_wins"]["progress"] == 0


@pytest.mark.asyncio
async def test_atomic_checkin_claim_races_snapshot_readonly_and_reset() -> None:
    await _reset_fresh_db()
    u = await db.create_user(22001, "CheckinUser", "cu")
    uid = u["id"]
    day1 = datetime(2026, 6, 10, 12, 0, tzinfo=timezone.utc)
    day2 = datetime(2026, 6, 11, 12, 0, tzinfo=timezone.utc)

    # snapshot کاملاً فقط-خواندنی است (صفر سطر می‌سازد)
    async with db.get_session_factory()() as s:
        um_cnt0 = int(await s.scalar(select(func.count(UserMissionProgress.id))) or 0)
        ug_cnt0 = int(await s.scalar(select(func.count(UserDailyGameStat.id))) or 0)
    snap0 = await missions.get_user_missions_snapshot(22001, now_utc=day1)
    assert snap0["claimable_count"] == 1
    assert snap0["daily"][0]["can_checkin"] is True
    async with db.get_session_factory()() as s:
        assert int(await s.scalar(select(func.count(UserMissionProgress.id))) or 0) == um_cnt0
        assert int(await s.scalar(select(func.count(UserDailyGameStat.id))) or 0) == ug_cnt0

    # هم‌زمانی double-click روی checkin (در حالی که هیچ UserDailyGameStat وجود ندارد)
    r_ci = await asyncio.gather(
        missions.checkin_daily_mission(22001, now_utc=day1),
        missions.checkin_daily_mission(22001, now_utc=day1),
    )
    ok_ci = [r for r in r_ci if r.get("ok")]
    err_ci = [r for r in r_ci if not r.get("ok")]
    assert len(ok_ci) == 1 and len(err_ci) == 1
    assert err_ci[0]["error"] == "already_claimed"

    exp_c, exp_b = eco_cfg.get_daily_mission_reward(1, "daily_checkin")
    assert ok_ci[0]["coins_awarded"] == exp_c
    assert ok_ci[0]["bonus_cap_awarded"] == exp_b
    assert ok_ci[0]["effective_daily_cap"] == eco_cfg.get_tier_economy(1).base_game_daily_cap + exp_b

    snap1 = await missions.get_user_missions_snapshot(22001, now_utc=day1)
    assert snap1["claimable_count"] == 0
    assert snap1["bonus_cap"] == exp_b

    # ریست در روز بعدی تهران
    snap_next = await missions.get_user_missions_snapshot(22001, now_utc=day2)
    assert snap_next["claimable_count"] == 1
    ci2 = await missions.checkin_daily_mission(22001, now_utc=day2)
    assert ci2["ok"] is True

    # claim روی ماموریت ناقص رد می‌شود، روی تکمیل‌شده فقط یک‌بار واریز می‌شود و سقف بازی را بالا می‌برد
    not_done = await missions.claim_mission_reward(22001, "daily_play_2", now_utc=day1)
    assert not_done["ok"] is False and not_done["error"] == "not_completed"

    await missions.record_mission_event(uid, "game_played", amount=2, now_utc=day1)
    claims = await asyncio.gather(
        missions.claim_mission_reward(22001, "daily_play_2", now_utc=day1),
        missions.claim_mission_reward(22001, "daily_play_2", now_utc=day1),
    )
    ok_cl = [c for c in claims if c.get("ok")]
    err_cl = [c for c in claims if not c.get("ok")]
    assert len(ok_cl) == 1 and len(err_cl) == 1
    assert err_cl[0]["error"] == "already_claimed"

    _, exp_b2 = eco_cfg.get_daily_mission_reward(1, "daily_play_2")
    assert ok_cl[0]["bonus_cap_awarded"] == exp_b2

    # سقف موثر در grant_game_reward بلافاصله به اندازه مجموع bonus_cap افزایش یافته است!
    expected_total_cap = eco_cfg.get_tier_economy(1).base_game_daily_cap + exp_b + exp_b2
    ts_day1 = day1.timestamp()
    res_g = await loyalty.grant_game_reward(
        22001, 35, game_type="c4", won=True, is_host=False, is_win=True, opponent_key="tg:800", now_ts=ts_day1
    )
    assert res_g["daily_cap"] == expected_total_cap


@pytest.mark.asyncio
async def test_antifarm_post_commit_hooks_end_to_end() -> None:
    await _reset_fresh_db()
    u = await db.create_user(23001, "HookTester", "ht")
    uid = u["id"]
    ref = await db.create_user(23002, "ReferrerPaid", "rp")
    inv = await db.create_user(23003, "InviteePaid", "ip")
    await db.bind_user_referrer(inv["id"], ref["id"])

    # 1) Mines رایگان و انصراف صفر-خانه پیشرفت ماموریت نمی‌دهند
    noop_res = await loyalty.settle_mines_cashout(23001, 0, bet=0, is_win=True)
    assert noop_res["ok"] is False

    await loyalty.adjust_user_loyalty_points(uid, 500)
    await loyalty.place_mines_bet(23001, 5)
    # انصراف پیش از باز کردن خانه -> نباید بازی ثبت شود
    await loyalty.settle_mines_cashout(23001, 5, bet=5, is_win=False)
    snap_after_cancel = await missions.get_user_missions_snapshot(23001)
    assert {m["key"]: m["progress"] for m in snap_after_cancel["milestones"]}["ms_first_game"] == 0

    # شرط ۵ سکه‌ای، ۱ خانه امن (payout == 5 == bet): فقط بازی ثبت می‌شود نه برد!
    await loyalty.place_mines_bet(23001, 5)
    p5 = ge.calc_mines_payout(5, 3, 1)
    assert p5 == 5
    await loyalty.settle_mines_cashout(23001, p5, bet=5, is_win=True)
    snap_be = await missions.get_user_missions_snapshot(23001)
    d_be = {m["key"]: m["progress"] for m in snap_be["daily"]}
    assert d_be["daily_play_2"] == 1 and d_be["daily_win_1"] == 0

    # باخت مین پولی -> بازی ثبت می‌شود ولی برد نه
    await loyalty.place_mines_bet(23001, 10)
    await loyalty.record_mines_loss(23001, 10)
    snap_loss = await missions.get_user_missions_snapshot(23001)
    d_loss = {m["key"]: m["progress"] for m in snap_loss["daily"]}
    assert d_loss["daily_play_2"] == 2 and d_loss["daily_win_1"] == 0

    # 2) پر شدن سقف جایزه سکه بازی (awarded == 0) همچنان با برد معتبر ماموریت برد و بازی را پیش می‌برد،
    #    ولی بازی pairwise-blocked هیچ ماموریتی پیش نمی‌برد!
    await loyalty.grant_game_reward(
        23001, 200, game_type="c4", won=True, is_host=False, is_win=False, opponent_key="tg:901"
    )
    res_capped = await loyalty.grant_game_reward(
        23001, 35, game_type="c4", won=True, is_host=False, is_win=True, opponent_key="tg:902"
    )
    assert res_capped["awarded"] == 0 and res_capped["reason"] == "daily_cap_reached"
    snap_capped = await missions.get_user_missions_snapshot(23001)
    assert {m["key"]: m["progress"] for m in snap_capped["daily"]}["daily_win_1"] == 1

    # تست ToD (هیچ‌وقت برد حساب نمی‌شود) و C4 تساوی (is_win=False)
    ms_before_tod = {m["key"]: m["progress"] for m in (await missions.get_user_missions_snapshot(23001))["milestones"]}["ms_five_wins"]
    g_tod = TodGame(
        game_id="tod_m1",
        msg_key="mk_tod_m1",
        game_type="tod",
        host_db_id=uid,
        host_tg_id=23001,
        host_name="HookTester",
        created_at=1.0,
        last_activity_at=1.0,
        turns_completed=3,
    )
    g_tod.players = [ge.PlayerInfo(23001, "HookTester"), ge.PlayerInfo(23002, "ReferrerPaid")]
    await ig_mod._settle_tod_rewards(g_tod)

    g_c4_draw = Connect4Game(
        game_id="c4d_m1",
        msg_key="mk_c4d_m1",
        game_type="c4",
        host_db_id=uid,
        host_tg_id=23001,
        host_name="HookTester",
        created_at=1.0,
        last_activity_at=1.0,
        opp_tg_id=23002,
        opp_name="ReferrerPaid",
        total_moves=42,
        is_draw=True,
        winner_slot=None,
    )
    await ig_mod._settle_c4_rewards(g_c4_draw)
    ms_after_tod = {m["key"]: m["progress"] for m in (await missions.get_user_missions_snapshot(23001))["milestones"]}["ms_five_wins"]
    assert ms_after_tod == ms_before_tod

    # تست pairwise_blocked روی کاربر دارای ظرفیت روزانه (بار چهارم با یک حریف نباید هیچ ماموریتی پیش ببرد)
    await db.create_user(23009, "PWUser", "pwu")
    for _ in range(3):
        await loyalty.grant_game_reward(23009, 20, game_type="rps", won=True, is_host=False, is_win=True, opponent_key="tg:999")
    snap_pw_before = await missions.get_user_missions_snapshot(23009)
    wins_before_pw = {m["key"]: m["progress"] for m in snap_pw_before["milestones"]}["ms_five_wins"]
    games_before_pw = {m["key"]: m["progress"] for m in snap_pw_before["milestones"]}["ms_ten_games"]
    assert wins_before_pw == 3 and games_before_pw == 3
    pw_blocked = await loyalty.grant_game_reward(23009, 20, game_type="rps", won=True, is_host=False, is_win=True, opponent_key="tg:999")
    assert pw_blocked["reason"] == "pairwise_cap"
    snap_pw_after = await missions.get_user_missions_snapshot(23009)
    assert {m["key"]: m["progress"] for m in snap_pw_after["milestones"]}["ms_five_wins"] == 3
    assert {m["key"]: m["progress"] for m in snap_pw_after["milestones"]}["ms_ten_games"] == 3

    # 3) Phase 16A PvE / PvP (ثبت رویداد پس از تسویه واقعی؛ جریمه زمان‌انقضا رویدادی ثبت نمی‌کند)
    u_bet = await db.create_user(23004, "BetUser", "bu")
    await loyalty.adjust_user_loyalty_points(u_bet["id"], 200)
    pol = get_bet_tier_policy(1)
    day_s = eco_cfg.tehran_day_key()
    pve = await db.start_pve_betting_session("pve_ms_1", "blackjack", 23004, 10, pol, day_s)
    assert pve["ok"] is True
    settled_pve = await db.settle_pve_session(pve["session"]["id"], 20, pol.max_payout_per_game, day_s)
    assert settled_pve["ok"] is True
    snap_bet = await missions.get_user_missions_snapshot(23004)
    assert {m["key"]: m["progress"] for m in snap_bet["milestones"]}["ms_first_game"] == 1
    assert {m["key"]: m["progress"] for m in snap_bet["daily"]}["daily_win_1"] == 1

    # PvP: برنده play+win و بازنده فقط play
    u_bet2 = await db.create_user(23005, "BetLoser", "bl")
    await loyalty.adjust_user_loyalty_points(u_bet2["id"], 200)
    pvp = await db.create_pvp_betting_lobby("pvp_ms_1", "roulette", 23004, 10, 10, pol, day_s)
    assert pvp["ok"] is True
    await db.join_pvp_betting_lobby(pvp["session"]["id"], 23005, pol, day_s)
    await db.activate_pvp_betting_session(pvp["session"]["id"])
    res_pvp = await db.settle_pvp_session(pvp["session"]["id"], 23004, day_s)
    assert res_pvp["ok"] is True
    snap_loser = await missions.get_user_missions_snapshot(23005)
    assert {m["key"]: m["progress"] for m in snap_loser["daily"]}["daily_play_2"] == 1
    assert {m["key"]: m["progress"] for m in snap_loser["daily"]}["daily_win_1"] == 0

    # جریمه PvE رهاشده (stale forfeit / startup recovery) نباید ماموریت را پیش ببرد!
    u_forf = await db.create_user(23008, "ForfeitUser", "fu")
    await loyalty.adjust_user_loyalty_points(u_forf["id"], 100)
    pve_stale = await db.start_pve_betting_session("pve_stale_ms", "blackjack", 23008, 10, pol, day_s)
    assert pve_stale["ok"] is True
    rec = await db.recover_interrupted_betting_sessions(stale_pve_seconds=-1, day_key=day_s)
    assert rec["forfeited_stale_pve"] == 1
    snap_forf = await missions.get_user_missions_snapshot(23008)
    assert {m["key"]: m["progress"] for m in snap_forf["daily"]}["daily_play_2"] == 0
    assert {m["key"]: m["progress"] for m in snap_forf["milestones"]}["ms_first_game"] == 0

    # 4) خرید فروشگاه (قابلیت + توکن)، ساخت یادآور و رفرال (پروفایل و اشتراک پولی)
    await loyalty.adjust_user_loyalty_points(u_bet["id"], 500)
    await loyalty.purchase_locked_feature(u_bet["id"], "typing_animation")
    snap_shop = await missions.get_user_missions_snapshot(23004)
    assert {m["key"]: m["progress"] for m in snap_shop["milestones"]}["ms_first_shop"] == 1

    await db.update_user(23005, tier_slug="active")
    await loyalty.adjust_user_loyalty_points(u_bet2["id"], 500)
    tok_res = await loyalty.purchase_ai_tokens_with_coins(23005, 1)
    assert tok_res["ok"] is True
    snap_tok_shop = await missions.get_user_missions_snapshot(23005)
    assert {m["key"]: m["progress"] for m in snap_tok_shop["milestones"]}["ms_first_shop"] == 1

    await db.create_reminder_atomic(
        u_bet["id"], 23004, "یادآور تست ماموریت", utcnow() + timedelta(hours=2), is_subscriber=False
    )
    snap_rem = await missions.get_user_missions_snapshot(23004)
    assert {m["key"]: m["progress"] for m in snap_rem["milestones"]}["ms_first_reminder"] == 1

    # رفرال پروفایل + رفرال اشتراک پولی هر دو برای معرف (ref) ثبت می‌شوند و کاملاً idempotent هستند
    await db.update_user_profile(
        inv["id"],
        nickname="دعوت‌شده",
        age=22,
        province="تهران",
        photo_file_id="fid_1",
    )
    await loyalty.change_user_gender(inv["id"], "male")
    cb_res = await loyalty.claim_profile_completion_bonus(inv["id"])
    assert cb_res["referrer_awarded"] > 0
    snap_ref1 = await missions.get_user_missions_snapshot(23002)
    assert {m["key"]: m["progress"] for m in snap_ref1["milestones"]}["ms_first_referral"] == 1

    # رفرال اشتراک پولی روی کاربر سوم -> برای معرف جدید مساوی 1 می‌شود
    ref2 = await db.create_user(23006, "RefSub", "rs")
    inv2 = await db.create_user(23007, "InvSub", "is")
    await db.bind_user_referrer(inv2["id"], ref2["id"])
    await loyalty.award_referral_loyalty(inv2["id"])
    snap_ref2 = await missions.get_user_missions_snapshot(23006)
    assert {m["key"]: m["progress"] for m in snap_ref2["milestones"]}["ms_first_referral"] == 1
