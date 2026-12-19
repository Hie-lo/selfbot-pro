"""
تست‌های Phase 16A — بازتنظیم اقتصاد سطوح (L2 بالاترین دروازه) + هسته اتمیک شرط‌بندی و انتخاب‌گر stateless.
تمامی تست‌های دیتابیس روی فایل واقعی SQLite موقت اجرا می‌شوند.
"""

from __future__ import annotations

import asyncio
import html
import os
import re
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = str(Path(__file__).resolve().parent.parent)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

_TMP_DIR = tempfile.mkdtemp(prefix="selfbot_p16a_")
_DB_PATH = os.path.join(_TMP_DIR, "test_p16a.db")
os.environ["DB_PATH"] = _DB_PATH
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_PATH.replace(os.sep, '/')}"
os.environ.setdefault("BOT_TOKEN", "0:TEST_TOKEN")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")

import main as main_mod  # noqa: E402
from core import betting_engine as be  # noqa: E402
from core import loyalty  # noqa: E402
from database import db  # noqa: E402
from database.models import (  # noqa: E402
    BettingEntry,
    BettingSession,
    User,
    UserDailyBetStat,
)
from sqlalchemy import text as sa_text, update  # noqa: E402


async def _reset_db(db_file: str = _DB_PATH) -> None:
    await db.close_db()
    if os.path.exists(db_file):
        os.remove(db_file)
    await db.init_db()


def test_economy_rebalance_and_no_retroactive_downgrade(tmp_path=None):
    async def run():
        # شبیه‌سازی دیتابیس واقعی pre-v16 با قیمت‌های قدیمی و کاربران L2+
        legacy_db = os.path.join(str(tmp_path or _TMP_DIR), "legacy_v16.db")
        if os.path.exists(legacy_db):
            os.remove(legacy_db)

        orig_dsn = db.DB_DSN
        db.DB_DSN = f"sqlite+aiosqlite:///{legacy_db}"
        await db.close_db()

        con = sqlite3.connect(legacy_db)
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
                language VARCHAR(5) DEFAULT 'fa',
                tier_slug VARCHAR(16) DEFAULT 'starter',
                loyalty_points INTEGER DEFAULT 0,
                created_at TEXT,
                last_seen_at TEXT
            );
            CREATE TABLE loyalty_tiers (
                slug VARCHAR(16) PRIMARY KEY,
                title_fa VARCHAR(32) NOT NULL,
                sort_order INTEGER NOT NULL UNIQUE,
                price_toman INTEGER DEFAULT 0,
                min_points INTEGER NOT NULL,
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
                ('starter', 'ساده', 1, 0, 0, '{"dice": true}', 0, 1),
                ('active', 'فعال', 2, 0, 1200, '{"dice": true}', 3, 1),
                ('loyal', 'وفادار', 3, 0, 1800, '{"dice": true}', 5, 1),
                ('regular', 'مشتری ثابت', 4, 0, 2500, '{"dice": true}', 8, 1),
                ('pro', 'حرفه‌ای', 5, 0, 3300, '{"dice": true}', 12, 1),
                ('vip', 'ویژه', 6, 0, 4200, '{"dice": true}', 20, 1);
            INSERT INTO system_settings (key, value, updated_at) VALUES
                ('migration_v6a_applied', '1', 1.0),
                ('migration_v7_name_clock', '1', 1.0),
                ('migration_v9_games_and_economy', '1', 1.0);
            INSERT INTO users (telegram_id, first_name, tier_slug, loyalty_points) VALUES
                (6101, 'OldActive', 'active', 200),
                (6102, 'OldLoyal', 'loyal', 400),
                (6103, 'OldStarterHigh', 'starter', 3500);
            """
        )
        con.commit()
        con.close()

        try:
            await db.init_db()
            await db.init_db()  # idempotent

            old_costs = [0, 1200, 1800, 2500, 3300, 4200]
            tiers = await db.list_tiers()
            new_costs = [t["min_points"] for t in tiers]
            assert new_costs == [0, 7000, 2700, 3600, 4800, 6000]
            # 1) هر سطح از L2 تا L6 اکیداً بیشتر از قیمت قبلی است
            for i in range(1, len(new_costs)):
                assert new_costs[i] > old_costs[i]
            # 2) L2 اکیداً گران‌ترین سطح است
            assert all(new_costs[1] > new_costs[k] for k in range(2, len(new_costs)))
            assert all(new_costs[k] < new_costs[k + 1] for k in range(2, len(new_costs) - 1))

            # 3) عدم تنزل کاربران L2+ موجود
            assert (await db.get_user(6101))["tier_slug"] == "active"
            assert (await db.get_user(6102))["tier_slug"] == "loyal"

            # 4) کاربر starter با 3500 سکه هرگز از L2 (7000) به L3 (2700) پرش نمی‌کند!
            u_st = await db.get_user(6103)
            assert await loyalty.check_and_create_upgrade_request(u_st["id"]) is None
            prof_st = await loyalty.get_user_profile_summary(u_st["id"])
            assert prof_st["next_tier"]["slug"] == "active"
            assert prof_st["points_needed_for_next"] == 3500
        finally:
            await db.close_db()
            db.DB_DSN = orig_dsn
            await db.init_db()

    asyncio.run(run())


def test_models_eof_partial_indexes_and_begin_immediate():
    async def run():
        models_src = Path(ROOT, "database", "models.py").read_text(encoding="utf-8")
        assert models_src.index("class ContentPoolConfig") < models_src.index("class BettingSession")
        assert models_src.index("class BettingSession") < models_src.index("class BettingEntry")
        assert models_src.index("class BettingEntry") < models_src.index("class UserDailyBetStat")

        await _reset_db()

        # بررسی وجود واقعی جدول‌ها و partial unique indexes در SQLite
        con = sqlite3.connect(_DB_PATH)
        idx_names = {
            r[0]
            for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        assert "uq_active_pve_per_user" in idx_names
        assert "uq_open_pvp_lobby_per_host" in idx_names

        # تست مستقیم enforce شدن partial unique index در SQLite
        con.execute(
            "INSERT INTO betting_sessions (session_key, game_type, mode, host_user_id, status, max_players, base_stake, total_pot, rake_percent, rake_burned, payout_total, created_at_utc, updated_at_utc) "
            "VALUES ('raw1', 'mines', 'pve', 9001, 'active', 1, 10, 10, 0, 0, 0, '2026-06-01T00:00:00+00:00', '2026-06-01T00:00:00+00:00')"
        )
        try:
            con.execute(
                "INSERT INTO betting_sessions (session_key, game_type, mode, host_user_id, status, max_players, base_stake, total_pot, rake_percent, rake_burned, payout_total, created_at_utc, updated_at_utc) "
                "VALUES ('raw2', 'mines', 'pve', 9001, 'active', 1, 10, 10, 0, 0, 0, '2026-06-01T00:00:00+00:00', '2026-06-01T00:00:00+00:00')"
            )
            raise AssertionError("Partial unique index uq_active_pve_per_user did not reject second active PvE")
        except sqlite3.IntegrityError:
            pass
        con.execute("DELETE FROM betting_sessions WHERE session_key = 'raw1'")
        con.commit()
        con.close()

        # تست هم‌زمانی BEGIN IMMEDIATE بدون خطای transaction-within-transaction
        u1 = await db.create_user(7101, "Conc1", "c1")
        u2 = await db.create_user(7102, "Conc2", "c2")
        await loyalty.adjust_user_loyalty_points(u1["id"], 500)
        await loyalty.adjust_user_loyalty_points(u2["id"], 500)
        pol2 = be.get_bet_tier_policy(2)
        day = be.tehran_day_key()
        r1, r2 = await asyncio.gather(
            db.start_pve_betting_session("c_s1", "mines", 7101, 50, pol2, day),
            db.start_pve_betting_session("c_s2", "blackjack", 7102, 50, pol2, day),
        )
        assert r1["ok"] is True and r2["ok"] is True

    asyncio.run(run())


def test_pve_escrow_stale_forfeit_double_down_and_races():
    async def run():
        await _reset_db()
        u = await db.create_user(7201, "PvEPlayer", "pve1")
        await loyalty.adjust_user_loyalty_points(u["id"], 200)
        pol1 = be.get_bet_tier_policy(1)  # max_bet=25, cap=120
        pol2 = be.get_bet_tier_policy(2)  # max_bet=100, cap=800
        day = be.tehran_day_key()

        # ورودی‌های نامعتبر رد شوند
        assert (await db.start_pve_betting_session("bad1", "mines", 7201, 0, pol1, day))["ok"] is False
        assert (await db.start_pve_betting_session("bad2", "mines", 7201, -10, pol1, day))["ok"] is False
        assert (await db.start_pve_betting_session("bad3", "mines", 7201, True, pol1, day))["ok"] is False
        assert (await db.start_pve_betting_session("l1over", "mines", 7201, 50, pol1, day))["error"] == "stake_out_of_range"

        # کمبود موجودی
        assert (await db.start_pve_betting_session("poor", "mines", 7201, 250, be.get_bet_tier_policy(3), day))["error"] in ("stake_out_of_range", "insufficient_balance")
        await db.create_user(7202, "Poor", "p2")
        assert (await db.start_pve_betting_session("poor2", "mines", 7202, 10, pol1, day))["error"] == "insufficient_balance"

        # شروع معتبر PvE
        s1 = await db.start_pve_betting_session("pve_1", "blackjack", 7201, 25, pol1, day)
        assert s1["ok"] is True and s1["balance"] == 175
        sid1 = s1["session"]["id"]

        # session_key تکراری و PvE فعال < 10m رد می‌شوند
        assert (await db.start_pve_betting_session("pve_1", "blackjack", 7201, 10, pol1, day))["error"] == "duplicate_session"
        assert (await db.start_pve_betting_session("pve_2", "mines", 7201, 10, pol1, day))["error"] == "active_pve_exists"

        # Double Down مجاز (فقط یک بار به اندازه base_stake)
        dd1 = await db.add_bet_stake(sid1, 7201, 25)
        assert dd1["ok"] is True and dd1["balance"] == 150
        assert dd1["entry"]["stake_amount"] == 50 and dd1["session"]["total_pot"] == 50
        dd2 = await db.add_bet_stake(sid1, 7201, 25)
        assert dd2["ok"] is False and dd2["error"] == "double_down_not_allowed"

        # رد بازپرداخت با وضعیت نامعتبر و رد تسویه PvP روی PvE
        assert (await db.refund_betting_session(sid1, status="hacked"))["ok"] is False
        assert (await db.settle_pvp_session(sid1, 7201, day))["ok"] is False
        assert (await db.settle_pve_session(sid1, -5, 150, day))["ok"] is False

        # مسابقه دو کلیک همزمان تسویه PvE -> دقیقاً یک برد و سود خالص بر مبنای 50 سکه شرط!
        res_race = await asyncio.gather(
            db.settle_pve_session(sid1, 120, pol1.max_payout_per_game, day),
            db.settle_pve_session(sid1, 120, pol1.max_payout_per_game, day),
        )
        ok_res = [r for r in res_race if r.get("ok")]
        fail_res = [r for r in res_race if not r.get("ok")]
        assert len(ok_res) == 1 and len(fail_res) == 1
        assert ok_res[0]["stake"] == 50 and ok_res[0]["net_profit"] == 70  # 120 - (25+25)
        assert (await db.get_user(7201))["loyalty_points"] == 270  # 150 + 120
        st1 = await db.get_user_daily_bet_stat(7201, day)
        assert st1["total_wagered"] == 50 and st1["total_payout"] == 120 and st1["net_profit"] == 70

        # شبیه‌سازی PvE رهاشده >= ۱۰ دقیقه -> هنگام شروع جدید forfeit + flush قبل از درج جدید!
        s_stale = await db.start_pve_betting_session("pve_stale", "mines", 7201, 20, pol2, day)
        assert s_stale["ok"] is True and s_stale["balance"] == 250
        stale_id = s_stale["session"]["id"]
        async with db.get_session_factory()() as s:
            await s.execute(
                update(BettingSession)
                .where(BettingSession.id == stale_id)
                .values(updated_at_utc=datetime.now(timezone.utc) - timedelta(seconds=605))
            )
            await s.commit()

        s_new = await db.start_pve_betting_session("pve_fresh", "mines", 7201, 25, pol2, day)
        assert s_new["ok"] is True and s_new["balance"] == 225
        st2 = await db.get_user_daily_bet_stat(7201, day)
        assert st2["net_profit"] == 50  # 70 - 20 (forfeit loss)

        # سقف سود روزانه (برای سطح ۱ = 150): رساندن سود روزانه به 150 -> رد شرط بعدی
        await db.settle_pve_session(s_new["session"]["id"], 125, pol2.max_payout_per_game, day)  # +100 net -> total 150
        assert (await db.start_pve_betting_session("pve_cap", "mines", 7201, 10, pol1, day))["error"] == "daily_cap_reached"

    asyncio.run(run())


def test_pvp_lobby_caps_rejoin_rake_and_sweepers():
    async def run():
        await _reset_db()
        for idx, tg in enumerate((7301, 7302, 7303, 7304), start=1):
            usr = await db.create_user(tg, f"P{idx}", f"p{idx}")
            await loyalty.adjust_user_loyalty_points(usr["id"], 1000)

        pol1 = be.get_bet_tier_policy(1)  # max_bet=25
        pol2 = be.get_bet_tier_policy(2)  # max_bet=100
        pol4 = be.get_bet_tier_policy(4)  # max_bet=500
        day = be.tehran_day_key()

        # رد max_players < 2
        assert (await db.create_pvp_betting_lobby("pvp_badm", "penalty", 7301, 25, 10, pol1, day, max_players=1))["error"] == "invalid_max_players"

        # میزبان L1 لابی ۵ سکه‌ای می‌سازد؛ L4 می‌تواند وارد شود
        l_small = await db.create_pvp_betting_lobby("pvp_l1", "penalty", 7301, 5, 10, pol1, day, max_players=2)
        assert l_small["ok"] is True
        sid_small = l_small["session"]["id"]
        assert (await db.join_pvp_betting_lobby(sid_small, 7304, pol4, day))["ok"] is True
        # ظرفیت ۲ نفره پر شده -> نفر سوم خطای lobby_full می‌گیرد
        assert (await db.join_pvp_betting_lobby(sid_small, 7303, pol4, day))["error"] == "lobby_full"
        # انصراف L4 غیرمیزبان -> سکه برمی‌گردد و ردیف entry حذف می‌شود تا دوباره join ممکن باشد؛ میزبان رد می‌شود
        assert (await db.refund_single_lobby_entry(sid_small, 7301))["error"] == "host_must_cancel_lobby"
        ref_l4 = await db.refund_single_lobby_entry(sid_small, 7304)
        assert ref_l4["ok"] is True and ref_l4["refunded_coins"] == 5
        assert (await db.get_user(7304))["loyalty_points"] == 1000
        rejoin_l4 = await db.join_pvp_betting_lobby(sid_small, 7304, pol4, day)
        assert rejoin_l4["ok"] is True and (await db.get_user(7304))["loyalty_points"] == 995

        # Double down روی PvP مجاز نیست؛ تبدیل لابی به active و تست همزمان settlement + رایک
        act_ok = await db.activate_pvp_betting_session(sid_small, min_players=2)
        assert act_ok["ok"] is True
        assert (await db.add_bet_stake(sid_small, 7301, 5))["ok"] is False
        assert (await db.settle_pve_session(sid_small, 10, 100, day))["ok"] is False

        # پات ۱۰ سکه‌ای با کارمزد ۱۰٪ -> رایک ۱ سکه، واریز برنده ۹ سکه
        race_pvp = await asyncio.gather(
            db.settle_pvp_session(sid_small, 7301, day),
            db.settle_pvp_session(sid_small, 7304, day),
        )
        ok_pvp = [r for r in race_pvp if r.get("ok")]
        assert len(ok_pvp) == 1
        win_uid = ok_pvp[0]["winner_user_id"]
        lose_uid = 7304 if win_uid == 7301 else 7301
        assert ok_pvp[0]["rake_burned"] == 1 and ok_pvp[0]["payout"] == 9
        st_win = await db.get_user_daily_bet_stat(win_uid, day)
        st_lose = await db.get_user_daily_bet_stat(lose_uid, day)
        assert st_win["rake_paid"] == 1 and st_lose["rake_paid"] == 0
        assert st_win["rake_paid"] + st_lose["rake_paid"] == 1

        # L2 لابی ۱۰۰ سکه‌ای می‌سازد؛ L1 نمی‌تواند وارد شود!
        l_big = await db.create_pvp_betting_lobby("pvp_l2", "roulette", 7302, 100, 10, pol2, day, max_players=4)
        assert l_big["ok"] is True
        sid_big = l_big["session"]["id"]
        assert (await db.join_pvp_betting_lobby(sid_big, 7301, pol1, day))["error"] == "stake_out_of_range"

        # تست MAX_CONCURRENT_PVP_PER_USER = 2 برای بازیکن 7303
        await db.join_pvp_betting_lobby(sid_big, 7303, pol4, day)
        l_another = await db.create_pvp_betting_lobby("pvp_l3", "penalty", 7304, 25, 10, pol4, day, max_players=3)
        await db.join_pvp_betting_lobby(l_another["session"]["id"], 7303, pol4, day)
        l_third = await db.create_pvp_betting_lobby("pvp_l4", "penalty", 7301, 25, 10, pol2, day, max_players=2)
        assert (await db.join_pvp_betting_lobby(l_third["session"]["id"], 7303, pol4, day))["error"] == "max_pvp_reached"

        # تست منقضی‌شدن لابی >= 5 دقیقه هنگام join -> بازپرداخت خودکار و برگرداندن lobby_expired
        async with db.get_session_factory()() as s:
            await s.execute(
                update(BettingSession)
                .where(BettingSession.id == l_third["session"]["id"])
                .values(updated_at_utc=datetime.now(timezone.utc) - timedelta(seconds=310))
            )
            await s.commit()
        exp_join = await db.join_pvp_betting_lobby(l_third["session"]["id"], 7304, pol4, day)
        assert exp_join["error"] == "lobby_expired"
        expected_7301_bal = 1004 if win_uid == 7301 else 995
        assert (await db.get_user(7301))["loyalty_points"] == expected_7301_bal

        # تست sweeperهای stale lobby و stale active pvp
        async with db.get_session_factory()() as s:
            await s.execute(
                update(BettingSession)
                .where(BettingSession.id == sid_big)
                .values(updated_at_utc=datetime.now(timezone.utc) - timedelta(seconds=320))
            )
            await s.commit()
        assert await db.refund_stale_pvp_lobbies(max_age_seconds=300) == 1

        await db.activate_pvp_betting_session(l_another["session"]["id"], min_players=2)
        async with db.get_session_factory()() as s:
            await s.execute(
                update(BettingSession)
                .where(BettingSession.id == l_another["session"]["id"])
                .values(updated_at_utc=datetime.now(timezone.utc) - timedelta(seconds=950))
            )
            await s.commit()
        assert await db.refund_stale_active_pvp_sessions(max_age_seconds=900) == 1

    asyncio.run(run())


def test_startup_recovery_and_stateless_stake_picker():
    async def run():
        await _reset_db()
        for idx, tg in enumerate((7401, 7402, 7403, 7404), start=1):
            usr = await db.create_user(tg, f"Rec{idx}", f"r{idx}")
            await loyalty.adjust_user_loyalty_points(usr["id"], 200)

        pol2 = be.get_bet_tier_policy(2)
        day = be.tehran_day_key()

        # 1) PvE تازه (< 10m) -> باید REFUND شود
        s_pve_fresh = await db.start_pve_betting_session("rec_pve_f", "mines", 7401, 50, pol2, day)
        # 2) PvE رهاشده قدیمی (>= 10m) -> باید FORFEIT شود (بدون بازپرداخت)
        s_pve_old = await db.start_pve_betting_session("rec_pve_o", "blackjack", 7402, 40, pol2, day)
        # 3) لابی باز و PvP فعال -> هر دو باید REFUND شوند
        s_lob = await db.create_pvp_betting_lobby("rec_lob", "penalty", 7403, 30, 10, pol2, day)
        s_pvp_act = await db.create_pvp_betting_lobby("rec_pvp", "roulette", 7404, 25, 10, pol2, day)
        await db.join_pvp_betting_lobby(s_pvp_act["session"]["id"], 7403, pol2, day)
        await db.activate_pvp_betting_session(s_pvp_act["session"]["id"], min_players=2)

        async with db.get_session_factory()() as s:
            await s.execute(
                update(BettingSession)
                .where(BettingSession.id == s_pve_old["session"]["id"])
                .values(updated_at_utc=datetime.now(timezone.utc) - timedelta(seconds=650))
            )
            await s.commit()

        rec = await db.recover_interrupted_betting_sessions(stale_pve_seconds=600, day_key=day)
        assert rec["refunded_sessions"] == 3
        assert rec["forfeited_stale_pve"] == 1
        assert rec["refunded_coins"] == 50 + 30 + 25 + 25

        assert (await db.get_user(7401))["loyalty_points"] == 200  # refunded
        assert (await db.get_user(7402))["loyalty_points"] == 160  # forfeited (200 - 40)
        assert (await db.get_user(7403))["loyalty_points"] == 200  # refunded
        assert (await db.get_user(7404))["loyalty_points"] == 200  # refunded
        st_old = await db.get_user_daily_bet_stat(7402, day)
        assert st_old["net_profit"] == -40

        # بررسی ترتیب init_db قبل از recovery در main.py
        main_src = Path(ROOT, "main.py").read_text(encoding="utf-8")
        assert main_src.index("await init_db()") < main_src.index("await recover_interrupted_betting_sessions()")

        # ── تست Stateless Stake-Picker بدون هیچ نوشتن DB ──
        con_check = sqlite3.connect(_DB_PATH)
        before_sessions = con_check.execute("SELECT COUNT(*) FROM betting_sessions").fetchone()[0]

        # user=None -> دکمه ثبت‌نام با هندل @selfer_pro_bot
        txt_none, kb_none = be.build_stake_picker_card("mines", "مین‌روب <X>", None, bot_username="@selfer_pro_bot")
        assert "&lt;X&gt;" in txt_none
        assert kb_none.inline_keyboard[0][0].url == "https://t.me/selfer_pro_bot?start=bet"

        # کاربر بن‌شده -> پیام مسدود بدون دکمه شرط
        txt_ban, kb_ban = be.build_stake_picker_card("mines", "مین‌روب", {"telegram_id": 1, "is_banned": True})
        assert "مسدود" in txt_ban and kb_ban.inline_keyboard == ()

        # تکمیل سقف سود روزانه -> بدون دکمه شرط
        txt_cap, kb_cap = be.build_stake_picker_card(
            "mines",
            "مین‌روب",
            {"telegram_id": 1, "tier_slug": "starter", "loyalty_points": 500},
            daily_net_profit=150,
        )
        assert "ریست در ۰۰:۰۰ تهران" in txt_cap and kb_cap.inline_keyboard == ()

        # موجودی کمتر از ۵ -> بدون دکمه شرط
        txt_low, kb_low = be.build_stake_picker_card(
            "mines",
            "مین‌روب",
            {"telegram_id": 1, "tier_slug": "starter", "loyalty_points": 4},
        )
        assert "حداقل" in txt_low and kb_low.inline_keyboard == ()

        # سطح ۳ با موجودی ۱۵ سکه (کمتر از کمترین preset=25) -> fallback دکمه‌های (5, 10, 15)!
        big_tg = 999888777666  # 12-digit Telegram ID
        txt_l3, kb_l3 = be.build_stake_picker_card(
            "blackjack",
            "بلک‌جک",
            {"telegram_id": big_tg, "tier_slug": "loyal", "loyalty_points": 15},
            nonce="AbCd1234",
        )
        cbs_l3 = [b.callback_data for row in kb_l3.inline_keyboard for b in row]
        assert [be.parse_stake_callback(c)["amount"] for c in cbs_l3] == [5, 10, 15]
        assert all(len(c.encode("utf-8")) <= 64 for c in cbs_l3)
        assert be.parse_stake_callback(cbs_l3[0])["host_user_id"] == big_tg

        # سطح ۱ -> نمایش انگیزه ارتقا و دکمه‌های تا سقف موجودی
        txt_l1, kb_l1 = be.build_stake_picker_card(
            "mines",
            "مین‌روب",
            {"telegram_id": big_tg, "tier_slug": "starter", "loyalty_points": 25},
        )
        assert "سقف شرط سطح ۱: 25 سکه" in txt_l1
        assert [be.parse_stake_callback(b.callback_data)["amount"] for row in kb_l1.inline_keyboard for b in row] == [5, 10, 15, 25]

        after_sessions = con_check.execute("SELECT COUNT(*) FROM betting_sessions").fetchone()[0]
        con_check.close()
        assert before_sessions == after_sessions

        # بررسی محدودیت LRU قفل جلسات
        be._SESSION_LOCKS.clear()
        for i in range(be._SESSION_LOCK_MAX + 50):
            be.get_session_lock(f"s_{i}")
        assert len(be._SESSION_LOCKS) == be._SESSION_LOCK_MAX
        be.release_session_lock(f"s_{be._SESSION_LOCK_MAX + 49}")
        assert f"s_{be._SESSION_LOCK_MAX + 49}" not in be._SESSION_LOCKS

    asyncio.run(run())


if __name__ == "__main__":
    test_economy_rebalance_and_no_retroactive_downgrade()
    test_models_eof_partial_indexes_and_begin_immediate()
    test_pve_escrow_stale_forfeit_double_down_and_races()
    test_pvp_lobby_caps_rejoin_rake_and_sweepers()
    test_startup_recovery_and_stateless_stake_picker()
    print("ALL PHASE 16A BETTING CORE TESTS PASSED")
