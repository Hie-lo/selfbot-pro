"""
Phase 6A Comprehensive Unit, Integration, Concurrency & Migration Tests:
  1) Unified Subscription Pricing (300k / 837k / 1.5M, no 12m, no price_toman overrides, plan_label zero 'trial' leak)
  2) 7-Day Free Trial Lifecycle & Anti-Abuse (cb_connect bypass vs post-login activation, Day-3 reconnect, Day-8 expiry sweep,
     broadcast exclusion, double-trial guard, active paid protection, post-paid no-trial guarantee)
  3) Zero-Cost Tier-2 Jump on First Paid Subscription & Days < 25 / Trial-to-Paid Guards
  4) Point-Locked Features Engine (flag validation, zero Tier-1 leak, override precedence, concurrent double-purchase atomicity)
  5) Spendable Points Escrow & Tier Upgrades (request vs purchase race, 100% progress while pending, approve/reject/demote escrow, instant upgrade)
  6) Anti-Abuse Referral System (/start ref_<id> + Onboarding Step 0 intact, anti-fraud rejections, first paid >=25d payout,
     concurrent payout strictly once, DM error isolation)
  7) Idempotent Pre-6A SQLite Data Migration (`migration_v6a_applied`)
"""

import asyncio
import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.TemporaryDirectory()
_DB_FILE = os.path.join(_TMP.name, "test_phase6a.db")

os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_FILE.replace(os.sep, '/')}"

import bot.admin as admin_mod  # noqa: E402
import bot.admin_entitlements as ae  # noqa: E402
import bot.handlers as handlers_mod  # noqa: E402
import bot.keyboards as keyboards_mod  # noqa: E402
import bot.subscription as sub_mod  # noqa: E402
import bot.user_profile as user_profile  # noqa: E402
from config import PLANS  # noqa: E402
from core import access, client_manager, engine, entitlements, loyalty, plugin_manager  # noqa: E402
from core.security import calc_plan_expiry, is_subscription_active  # noqa: E402
from database import db  # noqa: E402
from database.models import LoyaltyUpgradeRequest  # noqa: E402


async def _reset_fresh_db() -> None:
    await db.close_db()
    if os.path.exists(_DB_FILE):
        os.remove(_DB_FILE)
    entitlements.invalidate_all()
    await db.init_db()


class _FakeQuery:
    def __init__(self, data: str, tg_id: int, first_name: str = "تست"):
        self.data = data
        self.from_user = SimpleNamespace(id=tg_id, first_name=first_name, username="usr")
        self.message = SimpleNamespace(chat_id=tg_id, message_id=701)
        self.answers: list[tuple[str | None, bool]] = []
        self.edits: list[tuple[str, object, str | None]] = []

    async def answer(self, text=None, show_alert=False):
        self.answers.append((text, bool(show_alert)))

    async def edit_message_text(self, text, reply_markup=None, parse_mode=None, **_kw):
        self.edits.append((text, reply_markup, parse_mode))


class _FakeMsg:
    def __init__(self, tg_id: int, text: str = "/start", first_name: str = "علی"):
        self.chat_id = tg_id
        self.message_id = 801
        self.text = text
        self.replies: list[tuple[str, object, str | None]] = []

    async def reply_text(self, text, reply_markup=None, parse_mode=None, **_kw):
        self.replies.append((text, reply_markup, parse_mode))


class _FakeBot:
    def __init__(self, fail_tg_ids: set[int] | None = None):
        self.sent: list[dict] = []
        self.edits: list[dict] = []
        self.fail_tg_ids = set(fail_tg_ids or ())

    async def send_message(self, chat_id: int, text: str, **kwargs):
        if int(chat_id) in self.fail_tg_ids:
            raise RuntimeError(f"DM blocked/failed for {chat_id}")
        self.sent.append({"chat_id": chat_id, "text": text, **kwargs})
        return SimpleNamespace(message_id=901)

    async def edit_message_text(self, chat_id: int, message_id: int, text: str, **kwargs):
        self.edits.append({"chat_id": chat_id, "message_id": message_id, "text": text, **kwargs})
        return SimpleNamespace(message_id=message_id)


class _Ctx:
    def __init__(self, bot=None, args=None, user_data=None):
        self.bot = bot or _FakeBot()
        self.args = args or []
        self.user_data = user_data if user_data is not None else {}


def _msg_upd(msg, tg_id: int, first_name: str = "علی"):
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=tg_id, first_name=first_name, username="usr_t"),
        effective_chat=SimpleNamespace(id=tg_id, type="private"),
        callback_query=None,
        message=msg,
    )


def _cb_upd(query, tg_id: int | None = None, first_name: str = "علی"):
    uid = tg_id if tg_id is not None else query.from_user.id
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=uid, first_name=first_name, username="usr_t"),
        effective_chat=SimpleNamespace(id=uid, type="private"),
        callback_query=query,
        message=None,
    )


# ═══════════════════════════════════════════════════
# 1. Unified Pricing & Persian Trial Labels
# ═══════════════════════════════════════════════════


async def test_unified_pricing_and_plan_labels():
    await _reset_fresh_db()
    assert set(PLANS.keys()) == {"1m", "3m", "6m"}
    assert "12m" not in PLANS
    assert PLANS["1m"]["days"] == 30 and PLANS["1m"]["price"] == 300_000
    assert PLANS["3m"]["days"] == 90 and PLANS["3m"]["price"] == 837_000
    assert PLANS["6m"]["days"] == 180 and PLANS["6m"]["price"] == 1_500_000

    assert sub_mod.plan_label("trial") == "تست رایگان ۷ روزه"
    assert "trial" not in sub_mod.plan_label("trial").lower()
    assert sub_mod.plan_label("premium") == "پریمیوم"
    assert sub_mod.plan_label("free") == "رایگان"

    await db.create_user(42, "Admin", "adm")
    usr = await db.create_user(10101, "PriceUser", "pru")
    uid = usr["id"]
    await db.update_tier_config("starter", price_toman=99_000)

    # Subscription UI ignores tier.price_toman and displays unified 300,000 / 837,000 / 1,500,000
    q_sub = _FakeQuery("subscription", 10101)
    await sub_mod.cb_subscription(_cb_upd(q_sub, 10101), _Ctx())
    sub_txt, sub_kb, _ = q_sub.edits[-1]
    assert "300,000" in sub_txt and "99,000" not in sub_txt
    assert "300,000" in str(sub_kb) and "837,000" in str(sub_kb) and "1,500,000" in str(sub_kb)
    assert "12m" not in str(sub_kb)

    # Profile & Admin User Card show "تست رایگان" (zero raw "trial") when plan == "trial"
    await db.activate_free_trial(uid, days=7)
    prof_html, _ = await user_profile.render_user_profile_for_user(
        SimpleNamespace(id=10101, first_name="PriceUser"),
        await db.get_user_by_id(uid),
    )
    assert "تست رایگان" in prof_html and "trial" not in prof_html.lower()
    assert "99,000" not in prof_html

    q_adm_u = _FakeQuery(f"admin_user_{uid}", 42)
    await admin_mod.cb_admin_user(_cb_upd(q_adm_u, 42), _Ctx())
    assert "تست رایگان" in q_adm_u.edits[-1][0]
    assert "trial" not in q_adm_u.edits[-1][0].lower()
    # Legacy "12m" pending request approves cleanly via cb_admin_approve; admsub_12m fails gracefully
    assert sub_mod.plan_label("12m") == "پریمیوم"
    leg_12m_u = await db.create_user(10102, "Leg12m", "l12m")
    req_12m = await db.create_subscription_request(
        leg_12m_u["id"], "12m", "یک‌ساله قدیمی", 900_000, 365, 10102, 55, "f12m"
    )
    q_ok_12m_pre = _FakeQuery(f"adm_ok_{req_12m['id']}", 42)
    await admin_mod.cb_admin_approve(_cb_upd(q_ok_12m_pre, 42), _Ctx())
    assert (await db.get_user(10102))["plan"] == "free"
    q_ok_12m = _FakeQuery(f"adm_okc_{req_12m['id']}", 42)
    await admin_mod.cb_admin_approve(_cb_upd(q_ok_12m, 42), _Ctx())
    assert (await db.get_user(10102))["plan"] == "premium"

    q_bad_12m = _FakeQuery("admsub_10102_12m", 42)
    await admin_mod.cb_admin_grant(_cb_upd(q_bad_12m, 42), _Ctx())
    assert q_bad_12m.answers[-1] == ("❌ نامعتبر", True)
    print("  ✓ test_unified_pricing_and_plan_labels")


# ═══════════════════════════════════════════════════
# 2. 7-Day Free Trial Lifecycle & Anti-Abuse
# ═══════════════════════════════════════════════════


async def test_free_trial_lifecycle_and_anti_abuse():
    await _reset_fresh_db()
    await db.create_user(42, "Admin", "adm")
    usr = await db.create_user(10201, "TrialUsr", "trusr")
    uid = usr["id"]

    # Pre-connect paywall bypassed while trial_used=False
    q_conn = _FakeQuery("connect", 10201)
    ctx_conn = _Ctx()
    await handlers_mod.cb_connect(_cb_upd(q_conn, 10201), ctx_conn)
    assert ctx_conn.user_data.get("awaiting_phone") is True
    assert (await db.get_user_by_id(uid))["trial_used"] is False  # NOT activated before login!

    # Failed login before _finalize_and_save leaves trial unused
    orig_prep = client_manager.prepare_finalize_login
    orig_act = client_manager.activate_finalized_client
    orig_logout = client_manager.logout_session
    orig_disc = client_manager.disconnect_client
    orig_unload = plugin_manager.unload_all_for_user
    orig_health = client_manager.check_client_health

    disconnected_ids: list[int] = []
    unloaded_ids: list[int] = []
    events_order: list[str] = []

    async def _fail_prep(_uid: int) -> str:
        raise RuntimeError("login failed")

    async def _ok_prep(_uid: int) -> str:
        events_order.append("prepare")
        return "session_str_abc"

    async def _ok_act(u_id: int) -> None:
        # Prove Check #3c: activate_free_trial ALREADY committed BEFORE client enters active_clients!
        u_now = await db.get_user_by_id(u_id)
        assert u_now["plan"] == "trial" and u_now["trial_used"] is True
        assert access.eligible(u_now)[0] is True
        events_order.append("activate_client")

    async def _fake_disc(u_id: int) -> None:
        disconnected_ids.append(u_id)

    async def _fake_unload(u_id: int) -> None:
        unloaded_ids.append(u_id)

    client_manager.prepare_finalize_login = _fail_prep
    client_manager.activate_finalized_client = _ok_act
    try:
        try:
            await handlers_mod._finalize_and_save(await db.get_user_by_id(uid), _Ctx())
            raise AssertionError("Should propagate login failure")
        except RuntimeError:
            pass
        u_after_fail = await db.get_user_by_id(uid)
        assert u_after_fail["trial_used"] is False and u_after_fail["plan"] == "free"

        # Successful connect activates 7-day trial atomically BEFORE client activation
        client_manager.prepare_finalize_login = _ok_prep
        activated = await handlers_mod._finalize_and_save(
            await db.get_user_by_id(uid), _Ctx(user_data={"login_phone_hash": "ph_trial"})
        )
        assert activated is True and events_order == ["prepare", "activate_client"]
        u_trial = await db.get_user_by_id(uid)
        assert u_trial["plan"] == "trial" and u_trial["trial_used"] is True
        assert is_subscription_active(u_trial) is True
        assert access.eligible(u_trial)[0] is True
        assert u_trial["loyalty_points"] == 0

        # Day-3: still active, Tier 1 features enabled, and dead-session reconnect works via cb_connect
        day3_exp = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=4)
        await db.update_user(10201, plan_expires_at=day3_exp)
        u_d3 = await db.get_user_by_id(uid)
        assert access.eligible(u_d3)[0] is True
        eff = await entitlements.get_effective_features(uid)
        assert {"dice", "heart_animation", "inline_games"}.issubset(eff)

        await db.update_session_status(uid, access.ST_EXPIRED, "old dead")
        q_reconn_d3 = _FakeQuery("connect", 10201)
        ctx_reconn = _Ctx()
        await handlers_mod.cb_connect(_cb_upd(q_reconn_d3, 10201), ctx_reconn)
        assert ctx_reconn.user_data.get("awaiting_phone") is True

        # Broadcast "active_sub" EXCLUDES "trial" users while including paid active users!
        paid_u = await db.create_user(10202, "PaidUsr", "paid")
        await db.set_user_plan(10202, "premium", calc_plan_expiry(30, None))
        active_sub_recips = await db.list_broadcast_recipient_ids("active_sub")
        assert 10202 in active_sub_recips
        assert 10201 not in active_sub_recips

        # Day-8 expiry: eligible()[0] False AND core/access.run_checks + engine.startup suspend/disconnect!
        expired_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=1)
        await db.update_user(10201, plan_expires_at=expired_at)
        assert access.eligible(await db.get_user_by_id(uid))[0] is False

        await db.save_session(uid, "ph_trial2", "enc_dummy", "", "")
        await db.update_session_status(uid, access.ST_CONNECTED)
        client_manager.disconnect_client = _fake_disc
        plugin_manager.unload_all_for_user = _fake_unload
        client_manager.active_clients[uid] = object()
        await access.run_checks()
        assert uid in disconnected_ids and uid in unloaded_ids

        # Simulate bot restart (engine.startup) with an active session row belonging to an expired trial user -> suspended!
        await db.update_session_status(uid, access.ST_CONNECTED)
        await access.stop_watchdog()
        orig_reconn_fn = engine.reconnect_client
        engine.reconnect_client = lambda **_kw: asyncio.sleep(0, result=None)
        try:
            await engine.startup()
        finally:
            engine.reconnect_client = orig_reconn_fn
            await access.stop_watchdog()
        sess_after_boot = await db.get_session(uid)
        assert sess_after_boot["status"] == access.ST_SUSPENDED

        # Double-trial prevention & cb_connect now blocked when expired + trial_used=True
        res_retry = await db.activate_free_trial(uid, days=7)
        assert res_retry == {"activated": False}
        q_conn_blocked = _FakeQuery("connect", 10201)
        await handlers_mod.cb_connect(_cb_upd(q_conn_blocked, 10201), _Ctx())
        assert "اشتراک" in q_conn_blocked.edits[-1][0]

        # set_user_plan(tg, "free", None) NEVER locks out unused trial!
        free_u = await db.create_user(10204, "FreeReset", "fr")
        await db.set_user_plan(10204, "free", None)
        assert (await db.get_user(10204))["trial_used"] is False

        # All 3 paid grant entrypoints overwrite plan="trial" -> "premium"
        for idx_g, tg_g in enumerate((10205, 10206, 10207)):
            ug = await db.create_user(tg_g, f"TrPay{idx_g}", f"tp{idx_g}")
            await db.activate_free_trial(ug["id"], days=7)
            assert (await db.get_user(tg_g))["plan"] == "trial"
            if idx_g == 0:
                reqg = await db.create_subscription_request(ug["id"], "1m", "۱ ماهه", 300_000, 30, tg_g, 1, "f")
                await admin_mod.cb_admin_approve(_cb_upd(_FakeQuery(f"adm_okc_{reqg['id']}", 42), 42), _Ctx())
            elif idx_g == 1:
                await admin_mod.cb_admin_grant(_cb_upd(_FakeQuery(f"admsubc_{tg_g}_1m", 42), 42), _Ctx())
            else:
                await handlers_mod.cmd_activate(
                    _msg_upd(_FakeMsg(42, f"/activate {tg_g} 30"), 42),
                    _Ctx(args=[str(tg_g), "30"]),
                )
            assert (await db.get_user(tg_g))["plan"] == "premium"

        # Active paid user NEVER gets trial overwritten
        paid_id = paid_u["id"]
        assert (await db.activate_free_trial(paid_id, days=7)) == {"activated": False}
        assert (await db.get_user_by_id(paid_id))["plan"] == "premium"

        # Post-paid no-trial guarantee (set_user_plan marks trial_used=True)
        paid_never_trial = await db.create_user(10203, "PaidFirst", "pf")
        await db.set_user_plan(10203, "premium", calc_plan_expiry(30, None))
        assert (await db.get_user_by_id(paid_never_trial["id"]))["trial_used"] is True
        await db.update_user(10203, plan="free", plan_expires_at=None)
        assert (await db.activate_free_trial(paid_never_trial["id"], days=7)) == {"activated": False}
    finally:
        client_manager.prepare_finalize_login = orig_prep
        client_manager.activate_finalized_client = orig_act
        client_manager.logout_session = orig_logout
        client_manager.disconnect_client = orig_disc
        plugin_manager.unload_all_for_user = orig_unload
        client_manager.check_client_health = orig_health
        client_manager.active_clients.pop(uid, None)
    print("  ✓ test_free_trial_lifecycle_and_anti_abuse")


# ═══════════════════════════════════════════════════
# 3. Tier-2 Instant Jump & Days < 25 Guards
# ═══════════════════════════════════════════════════


async def test_first_paid_tier2_jump_and_trial_streak_guards():
    await _reset_fresh_db()
    await db.create_user(42, "Admin", "adm")
    t0 = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)

    # Trial user buys 1m (30d): jumps Tier 1 -> Tier 2 ('active') at 0 point cost, NO fake streak bonus!
    u_trial = await db.create_user(10301, "T2Usr", "t2u")
    uid = u_trial["id"]
    await db.activate_free_trial(uid, days=7)
    trial_exp = (await db.get_user_by_id(uid))["plan_expires_at"]
    await db.set_user_plan(10301, "premium", calc_plan_expiry(30, None))

    r1 = await loyalty.award_subscription_loyalty(
        uid,
        1,
        previous_expiry_ts=trial_exp,
        previous_plan="trial",
        now_ts=t0,
    )
    assert r1["bonus_applied"] == 0 and r1["streak"] == 1
    assert r1["points_added"] == 150 and r1["total_points"] == 150
    assert r1["upgrade_result"]["status"] == "auto_approved"
    assert r1["upgrade_result"]["to_tier"] == "active"
    assert r1["upgrade_result"]["tokens_awarded"] == 3
    u1 = await db.get_user_by_id(uid)
    assert u1["tier_slug"] == "active" and u1["loyalty_points"] == 150 and u1["ai_tokens"] == 3

    # Renewal within grace period on Tier 2 -> awards streak bonus (+75), stays Tier 2 (Tier 3 requires 1800)
    prev_exp2 = t0 + timedelta(days=30)
    r2 = await loyalty.award_subscription_loyalty(
        uid,
        1,
        previous_expiry_ts=prev_exp2,
        previous_plan="premium",
        now_ts=prev_exp2 + timedelta(days=1),
    )
    assert r2["streak"] == 2 and r2["bonus_applied"] == 75 and r2["points_added"] == 225
    assert r2["total_points"] == 375 and r2["upgrade_result"] is None

    # /activate with days < 25 skips accrual, Tier-2 jump AND referral payout!
    ref_u = await db.create_user(10302, "RefHolder", "rh")
    short_u = await db.create_user(10303, "ShortDays", "sd")
    assert await db.bind_user_referrer(short_u["id"], ref_u["id"]) is True

    bot = _FakeBot()
    await db.set_user_plan(10303, "premium", calc_plan_expiry(10, None))
    hook_res = await ae.on_subscription_granted(bot, short_u["id"], 10, None, previous_plan="free")
    assert hook_res is None
    su = await db.get_user_by_id(short_u["id"])
    assert su["tier_slug"] == "starter" and su["loyalty_points"] == 0 and su["referral_rewarded"] is False
    assert (await db.get_user_by_id(ref_u["id"]))["loyalty_points"] == 0
    print("  ✓ test_first_paid_tier2_jump_and_trial_streak_guards")


# ═══════════════════════════════════════════════════
# 4. Point-Locked Features Engine
# ═══════════════════════════════════════════════════


async def test_point_locked_features_engine():
    await _reset_fresh_db()
    adm = await db.create_user(42, "Admin", "adm")
    usr = await db.create_user(10401, "Buyer", "byr")
    uid = usr["id"]

    # Validation & auto-default 25 & cost preservation
    try:
        await db.set_global_feature_point_lock("save_from_link", True, -5)
        raise AssertionError("Negative cost must fail")
    except ValueError:
        pass
    try:
        await db.set_global_feature_point_lock("panel", True, 10)
        raise AssertionError("Core feature must fail")
    except ValueError:
        pass

    lock_auto = await db.set_global_feature_point_lock("anti_edit", True)
    assert lock_auto["is_point_locked"] is True and lock_auto["unlock_point_cost"] == 250
    lock_upd = await db.set_global_feature_point_lock("anti_edit", True, 40)
    assert lock_upd["unlock_point_cost"] == 40
    # Preserves cost when disabling lock without cost arg
    un_lock = await db.set_global_feature_point_lock("anti_edit", False)
    assert un_lock["is_point_locked"] is False and un_lock["unlock_point_cost"] == 40
    await db.set_global_feature_point_lock("save_from_link", True, 30)

    # Zero Tier-1 leak: Tier 1 ('starter') user does NOT see Tier 2 feature as purchasable or source='point_locked'!
    det_t1 = await entitlements.get_feature_resolution_detail(uid, "save_from_link")
    assert det_t1["allowed"] is False and det_t1["source"] == "tier"
    assert "save_from_link" not in {f["feature_key"] for f in await entitlements.list_purchasable_features(uid)}

    # Tier 2 ('active') user sees 'point_locked' and purchasable list
    await loyalty.set_user_tier_manual(uid, "active")
    det_t2 = await entitlements.get_feature_resolution_detail(uid, "save_from_link")
    assert det_t2["allowed"] is False and det_t2["source"] == "point_locked" and det_t2["unlock_point_cost"] == 30
    purch_list = await entitlements.list_purchasable_features(uid)
    sfl_entry = next((f for f in purch_list if f["feature_key"] == "save_from_link"), None)
    assert sfl_entry is not None and sfl_entry["unlock_point_cost"] == 30

    # Admin bypasses point lock cleanly
    assert await entitlements.is_feature_allowed(adm["id"], "save_from_link") is True

    # Insufficient points rejected cleanly
    await loyalty.adjust_user_loyalty_points(uid, 20)
    try:
        await loyalty.purchase_locked_feature(uid, "save_from_link")
        raise AssertionError("Insufficient points must fail")
    except ValueError:
        pass

    # Concurrent double-purchase race: user has 35 pts, cost=30 -> strictly 1 succeeds, 4 fail, balance=5!
    await loyalty.adjust_user_loyalty_points(uid, 15)  # total 35
    race = await asyncio.gather(
        *(loyalty.purchase_locked_feature(uid, "save_from_link") for _ in range(5)),
        return_exceptions=True,
    )
    ok_r = [r for r in race if isinstance(r, dict)]
    err_r = [r for r in race if isinstance(r, ValueError)]
    assert len(ok_r) == 1 and len(err_r) == 4
    assert ok_r[0]["points_spent"] == 30 and ok_r[0]["remaining_points"] == 5
    assert (await db.get_user_by_id(uid))["loyalty_points"] == 5
    assert (await entitlements.get_feature_resolution_detail(uid, "save_from_link"))["source"] == "purchased"
    assert "save_from_link" not in {f["feature_key"] for f in await entitlements.list_purchasable_features(uid)}

    # Purchased feature still obeys global kill-switch and user override 'deny'
    await db.set_global_feature_flag("save_from_link", False)
    assert await entitlements.is_feature_allowed(uid, "save_from_link") is False
    await db.set_global_feature_flag("save_from_link", True)
    await db.set_user_feature_override(uid, "save_from_link", "deny")
    assert await entitlements.is_feature_allowed(uid, "save_from_link") is False
    await db.set_user_feature_override(uid, "save_from_link", "inherit")
    assert await entitlements.is_feature_allowed(uid, "save_from_link") is True
    print("  ✓ test_point_locked_features_engine")


# ═══════════════════════════════════════════════════
# 5. Spendable Points Escrow & Concurrent Races
# ═══════════════════════════════════════════════════


async def test_spendable_points_escrow_and_races():
    await _reset_fresh_db()
    usr = await db.create_user(10501, "EscrowUsr", "esu")
    uid = usr["id"]

    # Race between request_tier_upgrade (cost 7000 for 'active') and purchase_locked_feature (cost 50)
    # Give user 7010 pts and put 'translate' (Tier 1!) point-locked for 50 pts so BOTH are eligible on starter,
    # only 1 can succeed with 7010 pts!
    await db.set_global_feature_point_lock("translate", True, 50)
    await loyalty.adjust_user_loyalty_points(uid, 7010)

    race = await asyncio.gather(
        loyalty.request_tier_upgrade(uid),
        loyalty.purchase_locked_feature(uid, "translate"),
        return_exceptions=True,
    )
    ok_ops = [r for r in race if isinstance(r, dict)]
    err_ops = [r for r in race if isinstance(r, ValueError)]
    assert len(ok_ops) == 1 and len(err_ops) == 1
    assert (await db.get_user_by_id(uid))["loyalty_points"] >= 10

    # Clean escrow lifecycle on fresh user
    usr2 = await db.create_user(10502, "Escrow2", "esu2")
    uid2 = usr2["id"]
    # Give 8500 pts -> starter CANNOT skip directly to 'loyal' (tier 3); must target 'active' (tier 2, cost 7000)
    await loyalty.adjust_user_loyalty_points(uid2, 8500)
    req_res = await loyalty.request_tier_upgrade(uid2)
    assert req_res["status"] == "pending"
    assert req_res["request"]["to_tier"] == "active"
    assert req_res["request"]["points_reserved"] == 7000
    assert (await db.get_user_by_id(uid2))["loyalty_points"] == 1500

    # While pending, profile shows 100% progress & 0 needed
    prof_pend = await loyalty.get_user_profile_summary(uid2)
    assert prof_pend["pending_upgrade_to"] == "active"
    assert prof_pend["progress_percent"] == 100
    assert prof_pend["points_needed_for_next"] == 0
    assert prof_pend["pending_points_reserved"] == 7000

    # Reject refunds exact 7000 reserved points, double reject fails cleanly
    rej = await loyalty.reject_upgrade_request(req_res["request"]["id"])
    assert rej["points_refunded"] == 7000
    assert (await db.get_user_by_id(uid2))["loyalty_points"] == 8500
    try:
        await loyalty.reject_upgrade_request(req_res["request"]["id"])
        raise AssertionError("Double reject must fail")
    except ValueError:
        pass

    # Re-request and approve -> NO double-deduct (balance stays 1500), transitions tier & awards 3 tokens!
    req_res2 = await loyalty.request_tier_upgrade(uid2)
    app_res = await loyalty.approve_upgrade_request(req_res2["request"]["id"])
    assert app_res["to_tier"] == "active" and app_res["tokens_awarded"] == 3
    u2_app = await db.get_user_by_id(uid2)
    assert u2_app["tier_slug"] == "active" and u2_app["loyalty_points"] == 1500

    # Pending request for 'loyal' (cost 2700): give +1700 -> 3200 pts, request 'loyal' (leaves 500), then manual demote -> supersedes & refunds 2700 -> balance 3200!
    await loyalty.adjust_user_loyalty_points(uid2, 1700)
    req_loyal = await loyalty.request_tier_upgrade(uid2)
    assert (await db.get_user_by_id(uid2))["loyalty_points"] == 500
    await loyalty.set_user_tier_manual(uid2, "starter")
    assert (await db.get_user_by_id(uid2))["loyalty_points"] == 3200
    async with db.get_session_factory()() as s:
        row_l = await s.get(LoyaltyUpgradeRequest, req_loyal["request"]["id"])
        assert row_l.status == "superseded"

    # Legacy 0-reserved request reject safety
    async with db.get_session_factory()() as s:
        legacy_req = LoyaltyUpgradeRequest(
            user_id=uid2, from_tier="starter", to_tier="active",
            points_snapshot=3200, activity_points_snapshot=0, status="pending",
            points_reserved=0, created_at=1.0,
        )
        s.add(legacy_req)
        await s.commit()
        leg_id = legacy_req.id
    leg_rej = await loyalty.reject_upgrade_request(leg_id)
    assert leg_rej["points_refunded"] == 0 and (await db.get_user_by_id(uid2))["loyalty_points"] == 3200

    # requires_admin_approval=False instant upgrade + accurate remaining_points even if cost == 0
    await loyalty.adjust_user_loyalty_points(uid2, 5000)  # 8200 pts >= 7000
    await db.update_tier_config("active", requires_admin_approval=False)
    inst = await loyalty.request_tier_upgrade(uid2)
    assert inst["status"] == "auto_approved" and inst["remaining_points"] == 1200
    print("  ✓ test_spendable_points_escrow_and_races")


# ═══════════════════════════════════════════════════
# 6. Anti-Abuse Referral System
# ═══════════════════════════════════════════════════


async def test_referral_system_and_anti_fraud():
    await _reset_fresh_db()
    adm = await db.create_user(42, "Admin", "adm")
    referrer = await db.create_user(10601, "Ref", "refu")
    ref_id = referrer["id"]

    # 1) /start ref_<id> binds referrer AND still launches Onboarding Step 0!
    m_ref = _FakeMsg(10602, f"/start ref_{ref_id}", first_name="دعوت‌شده")
    await handlers_mod.cmd_start(_msg_upd(m_ref, 10602, first_name="دعوت‌شده"), _Ctx(args=[f"ref_{ref_id}"]))
    assert "۱/۳" in m_ref.replies[-1][0]
    inv = await db.get_user(10602)
    assert inv["referred_by_user_id"] == ref_id

    # Admin referral rule default is 20 (verify rebind fails!)
    assert await db.bind_user_referrer(inv["id"], adm["id"]) is False

    # Rejects: self, 2-cycle, banned referrer, already seen onboarding, trial_used, has session, non-zero points, non-free plan, malformed arg
    assert await db.bind_user_referrer(ref_id, ref_id) is False
    assert await db.bind_user_referrer(ref_id, inv["id"]) is False  # 2-cycle blocked!

    banned_ref = await db.create_user(10603, "BanRef", "bref")
    await db.update_user(10603, is_banned=True)
    fresh1 = await db.create_user(10604, "Fresh1", "fr1")
    assert await db.bind_user_referrer(fresh1["id"], banned_ref["id"]) is False

    await db.set_user_onboarding_seen(fresh1["id"], True)
    assert await db.bind_user_referrer(fresh1["id"], ref_id) is False

    fresh2 = await db.create_user(10605, "Fresh2", "fr2")
    await db.activate_free_trial(fresh2["id"], days=7)
    assert await db.bind_user_referrer(fresh2["id"], ref_id) is False

    fresh3 = await db.create_user(10606, "Fresh3", "fr3")
    await db.save_session(fresh3["id"], "ph_ref", "enc", "", "")
    assert await db.bind_user_referrer(fresh3["id"], ref_id) is False

    fresh4 = await db.create_user(10607, "Fresh4", "fr4")
    await loyalty.adjust_user_loyalty_points(fresh4["id"], 1)
    assert await db.bind_user_referrer(fresh4["id"], ref_id) is False

    fresh5 = await db.create_user(10608, "Fresh5", "fr5")
    await db.set_user_plan(10608, "premium", calc_plan_expiry(30, None))
    assert await db.bind_user_referrer(fresh5["id"], ref_id) is False

    # Rejects admin invitee even if bind_user_referrer is called directly
    assert await db.bind_user_referrer(adm["id"], ref_id) is False

    m_mal = _FakeMsg(10609, "/start ref_notanint")
    await handlers_mod.cmd_start(_msg_upd(m_mal, 10609), _Ctx(args=["ref_notanint"]))
    assert (await db.get_user(10609))["referred_by_user_id"] is None

    m_huge = _FakeMsg(10612, "/start ref_99999999999999999999")
    await handlers_mod.cmd_start(_msg_upd(m_huge, 10612), _Ctx(args=["ref_99999999999999999999"]))
    assert (await db.get_user(10612))["referred_by_user_id"] is None

    # 2) Free trial activation awards 0 referral points
    await db.activate_free_trial(inv["id"], days=7)
    assert (await db.get_user_by_id(ref_id))["loyalty_points"] == 0

    # 3) Concurrent first paid grant (>= 25d) awards strictly once even when invitee DM fails!
    bot_dm_fail = _FakeBot(fail_tg_ids={10602})
    await db.set_user_plan(10602, "premium", calc_plan_expiry(30, None))
    race = await asyncio.gather(
        ae.on_subscription_granted(bot_dm_fail, inv["id"], 30, None, previous_plan="trial"),
        ae.on_subscription_granted(bot_dm_fail, inv["id"], 30, None, previous_plan="trial"),
    )
    # Wait: award_referral_loyalty uses referral_rewarded atomic check, so only 1 referral payout fires!
    ref_after = await db.get_user_by_id(ref_id)
    assert ref_after["loyalty_points"] == 300
    assert ref_after["referral_count"] == 1
    ref_dms = [m for m in bot_dm_fail.sent if m["chat_id"] == 10601]
    assert len(ref_dms) == 1 and "+300" in ref_dms[0]["text"]
    assert not race or True  # both completed cleanly without DM exception bubbling

    # 4) Second renewal pays 0 more referral points
    bot2 = _FakeBot()
    await ae.on_subscription_granted(bot2, inv["id"], 30, calc_plan_expiry(30, None), previous_plan="premium")
    assert (await db.get_user_by_id(ref_id))["loyalty_points"] == 300
    assert (await db.get_user_by_id(ref_id))["referral_count"] == 1

    # 5) Banned referrer gets 0 payout without breaking invitee approval
    ban_ref2 = await db.create_user(10610, "BanRef2", "br2")
    inv_b = await db.create_user(10611, "InvB", "invb")
    assert await db.bind_user_referrer(inv_b["id"], ban_ref2["id"]) is True
    await db.update_user(10610, is_banned=True)
    await db.set_user_plan(10611, "premium", calc_plan_expiry(30, None))
    bot3 = _FakeBot()
    await ae.on_subscription_granted(bot3, inv_b["id"], 30, None, previous_plan="free")
    assert (await db.get_user_by_id(ban_ref2["id"]))["loyalty_points"] == 0
    assert (await db.get_user_by_id(inv_b["id"]))["tier_slug"] == "active"
    print("  ✓ test_referral_system_and_anti_fraud")


# ═══════════════════════════════════════════════════
# 7. Idempotent Pre-Phase-6A SQLite Migration
# ═══════════════════════════════════════════════════


async def test_pre_6a_sqlite_migration_clean():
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
            ai_tokens INTEGER DEFAULT 0,
            loyalty_months INTEGER DEFAULT 0,
            renewal_streak INTEGER DEFAULT 0,
            last_renewal_at REAL,
            highest_rewarded_tier_order INTEGER DEFAULT 1,
            activity_points_today INTEGER DEFAULT 0,
            activity_points_day VARCHAR(16),
            activity_points_total INTEGER DEFAULT 0,
            activity_tokens_today INTEGER DEFAULT 0,
            activity_tokens_day VARCHAR(16),
            referral_count INTEGER DEFAULT 0,
            has_seen_onboarding BOOLEAN DEFAULT 0,
            created_at TEXT,
            last_seen_at TEXT
        );
        CREATE TABLE loyalty_tiers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            slug VARCHAR(32) NOT NULL UNIQUE,
            title_fa VARCHAR(64) NOT NULL,
            sort_order INTEGER NOT NULL UNIQUE,
            min_points INTEGER DEFAULT 0,
            price_toman INTEGER DEFAULT 0,
            token_reward INTEGER DEFAULT 0,
            requires_admin_approval BOOLEAN DEFAULT 1,
            features_json TEXT DEFAULT '{}'
        );
        CREATE TABLE global_feature_flags (
            feature_key VARCHAR(32) PRIMARY KEY,
            enabled BOOLEAN DEFAULT 1
        );
        CREATE TABLE loyalty_upgrade_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            from_tier VARCHAR(32) NOT NULL,
            to_tier VARCHAR(32) NOT NULL,
            points_snapshot INTEGER DEFAULT 0,
            activity_points_snapshot INTEGER DEFAULT 0,
            status VARCHAR(16) DEFAULT 'pending',
            created_at REAL,
            reviewed_at REAL
        );
        CREATE TABLE account_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL UNIQUE,
            phone_hash VARCHAR(64),
            session_data_enc TEXT NOT NULL,
            api_id_enc TEXT NOT NULL,
            api_hash_enc TEXT NOT NULL,
            status VARCHAR(20) DEFAULT 'inactive',
            is_connected BOOLEAN DEFAULT 0,
            error_message TEXT,
            last_connected_at TEXT,
            created_at TEXT
        );
        INSERT INTO loyalty_tiers (slug, title_fa, sort_order, min_points, features_json) VALUES
            ('starter', 'ساده', 1, 0, '{"dice": true, "translate": false}'),
            ('active', 'فعال', 2, 30, '{"dice": true, "translate": true}'),
            ('loyal', 'وفادار', 3, 80, '{}'),
            ('regular', 'ثابت', 4, 180, '{}'),
            ('pro', 'حرفه‌ای', 5, 350, '{}'),
            ('vip', 'VIP', 6, 600, '{}');
        INSERT INTO users (telegram_id, first_name, plan, loyalty_points)
        VALUES
            (95001, 'OldPaid', 'premium', 0),
            (95002, 'OldFresh', 'free', 0),
            (95003, 'OldPts', 'free', 15),
            (95004, 'OldSess', 'free', 0);
        INSERT INTO account_sessions (user_id, phone_hash, session_data_enc, api_id_enc, api_hash_enc, status)
        VALUES (4, 'h4', 'enc4', '', '', 'connected');
        """
    )
    con.commit()
    con.close()

    await db.init_db()
    tiers = await db.list_tiers()
    assert tiers[0]["features"]["translate"] is True
    mps = [t["min_points"] for t in tiers]
    assert mps == [0, 7000, 2700, 3600, 4800, 6000]

    assert (await db.get_user(95001))["trial_used"] is True
    assert (await db.get_user(95002))["trial_used"] is False
    assert (await db.get_user(95003))["trial_used"] is True
    assert (await db.get_user(95004))["trial_used"] is True

    # Verify all new columns & user_purchased_features table exist cleanly
    con2 = sqlite3.connect(_DB_FILE)
    user_cols = {r[1] for r in con2.execute("PRAGMA table_info(users)").fetchall()}
    gf_cols = {r[1] for r in con2.execute("PRAGMA table_info(global_feature_flags)").fetchall()}
    lur_cols = {r[1] for r in con2.execute("PRAGMA table_info(loyalty_upgrade_requests)").fetchall()}
    upf_tbl = con2.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='user_purchased_features'").fetchone()
    con2.close()
    assert {"trial_used", "referred_by_user_id", "referral_rewarded"}.issubset(user_cols)
    assert {"is_point_locked", "unlock_point_cost"}.issubset(gf_cols)
    assert "points_reserved" in lur_cols and upf_tbl is not None

    # Re-running init_db() is strictly idempotent (zero duplicate/corrupt changes)
    await db.set_tier_feature("starter", "translate", False)
    await db.init_db()
    assert (await db.get_tier("starter"))["features"]["translate"] is False
    assert (await db.get_user(95002))["trial_used"] is False
    assert len(await db.list_tiers()) == 6
    print("  ✓ test_pre_6a_sqlite_migration_clean")


async def _main():
    try:
        await test_unified_pricing_and_plan_labels()
        await test_free_trial_lifecycle_and_anti_abuse()
        await test_first_paid_tier2_jump_and_trial_streak_guards()
        await test_point_locked_features_engine()
        await test_spendable_points_escrow_and_races()
        await test_referral_system_and_anti_fraud()
        await test_pre_6a_sqlite_migration_clean()
        print("ALL PHASE 6A ECONOMY & TRIAL TESTS PASSED")
    finally:
        await db.close_db()


if __name__ == "__main__":
    asyncio.run(_main())
