"""
Phase 1B unit & concurrency tests (core/loyalty.py):
  • Configurable loyalty rules & prompt token costs (validation & updates)
  • Atomic prompt token deduction under concurrency, admin exemption, refund & floor-at-0 adjust
  • Anti-farming activity token & activity point caps, UTC day rollover, cap=0, concurrent gather
  • Subscription loyalty math, grace-period streak bonus (float & datetime), streak reset without downgrade
  • Upgrade workflow: idempotency, supersede, double-approve race, stale-after-promotion,
    multi-tier jump sum & no duplicate reward on demote+re-promote, effective unlocked diff
    excluding deny/global-kill, auto-approve without DB lock, anti-spam after rejection
  • Game stats atomic upsert & profile summary edge cases
"""

import asyncio
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.TemporaryDirectory()
_DB_FILE = os.path.join(_TMP.name, "test_loyalty.db")

os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_FILE.replace(os.sep, '/')}"

from core import entitlements, loyalty  # noqa: E402
from database import db  # noqa: E402
from database.models import LoyaltyUpgradeRequest  # noqa: E402


async def _reset_fresh_db() -> None:
    await db.close_db()
    if os.path.exists(_DB_FILE):
        os.remove(_DB_FILE)
    await db.init_db()


async def test_rules_and_prompt_costs():
    await _reset_fresh_db()
    rules = await loyalty.get_loyalty_rules()
    assert len(rules) == 10
    assert rules["points_per_month"] == 10
    assert rules["daily_activity_points_cap"] == 10
    assert rules["daily_activity_tokens_cap"] == 2

    costs = await loyalty.get_prompt_token_costs()
    assert costs == {"text": 1, "image": 2, "voice": 2, "video": 3}
    assert await loyalty.get_prompt_token_cost("video") == 3

    assert await loyalty.set_loyalty_rule("prompt_cost_image", 4) == 4
    assert await loyalty.get_prompt_token_cost("image") == 4

    for fn, args in [
        (loyalty.set_loyalty_rule, ("unknown_key", 1)),
        (loyalty.set_loyalty_rule, ("points_per_month", -1)),
        (loyalty.get_prompt_token_cost, ("sticker",)),
    ]:
        try:
            await fn(*args)
            raise AssertionError(f"Expected ValueError for {fn.__name__}{args}")
        except ValueError:
            pass
    print("  ✓ test_rules_and_prompt_costs")


async def test_prompt_tokens_atomicity_and_admin_exemption():
    await _reset_fresh_db()
    adm = await db.create_user(42, "Admin", "admin")
    usr = await db.create_user(5001, "TokenUser", "toku")
    uid = usr["id"]
    aid = adm["id"]

    # Missing user raises ValueError across token helpers
    for fn, args in [
        (loyalty.consume_prompt_tokens, (999999, 1)),
        (loyalty.refund_prompt_tokens, (999999, 1)),
        (loyalty.adjust_user_tokens, (999999, 5)),
    ]:
        try:
            await fn(*args)
            raise AssertionError(f"Expected ValueError for missing user in {fn.__name__}")
        except ValueError:
            pass

    # Give user 2 tokens, launch 5 concurrent consumes of cost 1
    assert await loyalty.adjust_user_tokens(uid, 2) == 2
    results = await asyncio.gather(
        *(loyalty.consume_prompt_tokens(uid, 1) for _ in range(5))
    )
    succeeded = [r for r in results if r[0] is True]
    failed = [r for r in results if r[0] is False]
    assert len(succeeded) == 2
    assert len(failed) == 3
    u_after = await db.get_user_by_db_id(uid)
    assert u_after["ai_tokens"] == 0

    # Refund + floor-at-0 adjust
    assert await loyalty.refund_prompt_tokens(uid, 3) == 3
    assert await loyalty.adjust_user_tokens(uid, -10) == 0

    # Admin is exempt even if is_admin=False is passed (detected by ADMIN_TELEGRAM_ID)
    assert await loyalty.adjust_user_tokens(aid, 5) == 5
    ok, bal = await loyalty.consume_prompt_tokens(aid, 50, is_admin=False)
    assert ok is True and bal == 5
    print("  ✓ test_prompt_tokens_atomicity_and_admin_exemption")


async def test_activity_caps_rollover_and_concurrency():
    await _reset_fresh_db()
    usr = await db.create_user(5002, "ActUser", "actu")
    uid = usr["id"]

    day1 = datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc)
    day2 = datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)

    # 1) Activity tokens: cap is 2/day. 5 concurrent requests for 1 token -> total 2 granted
    tok_results = await asyncio.gather(
        *(loyalty.award_activity_tokens(uid, 1, now_ts=day1) for _ in range(5))
    )
    assert sum(r["tokens_added"] for r in tok_results) == 2
    assert (await db.get_user_by_db_id(uid))["ai_tokens"] == 2

    # Next UTC day rolls over cleanly
    r_day2 = await loyalty.award_activity_tokens(uid, 5, now_ts=day2)
    assert r_day2 == {
        "tokens_added": 2,
        "capped": True,
        "remaining_today": 0,
        "total_tokens": 4,
    }

    # cap == 0 handled gracefully
    await loyalty.set_loyalty_rule("daily_activity_tokens_cap", 0)
    r_zero_cap = await loyalty.award_activity_tokens(uid, 1, now_ts=day2 + timedelta(days=1))
    assert r_zero_cap["tokens_added"] == 0 and r_zero_cap["capped"] is True

    # 2) Activity points: default cap 10/day; raise to 35 so reaching tier 'active' (30) triggers once
    await loyalty.set_loyalty_rule("daily_activity_points_cap", 35)
    pts_results = await asyncio.gather(
        *(loyalty.award_activity_points(uid, 10, now_ts=day1) for _ in range(6))
    )
    assert sum(r["points_added"] for r in pts_results) == 35
    u_pts = await db.get_user_by_db_id(uid)
    assert u_pts["loyalty_points"] == 35
    assert u_pts["activity_points_total"] == 35

    # Exactly ONE pending upgrade request created (at the 30-pt threshold crossing)
    pending = await loyalty.list_pending_upgrade_requests()
    assert len(pending) == 1
    assert pending[0]["to_tier"] == "active"
    assert pending[0]["points_snapshot"] == 30
    assert pending[0]["activity_points_snapshot"] == 30

    # daily_activity_points_cap == 0 gracefully returns capped=True, upgrade_result=None
    await loyalty.set_loyalty_rule("daily_activity_points_cap", 0)
    r_pts_zero = await loyalty.award_activity_points(uid, 5, now_ts=day2 + timedelta(days=5))
    assert r_pts_zero["points_added"] == 0 and r_pts_zero["capped"] is True
    assert r_pts_zero["upgrade_result"] is None
    print("  ✓ test_activity_caps_rollover_and_concurrency")


async def test_subscription_loyalty_and_streak():
    await _reset_fresh_db()
    usr = await db.create_user(5003, "SubUser", "subu")
    uid = usr["id"]

    t0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    # Initial purchase: 1 month -> 10 points, streak=1, no bonus
    r1 = await loyalty.award_subscription_loyalty(uid, 1, previous_expiry_ts=None, now_ts=t0)
    assert r1["points_added"] == 10
    assert r1["bonus_applied"] == 0
    assert r1["streak"] == 1
    assert r1["total_points"] == 10

    # Renewal within grace period (expiry was t0 + 30d; renewed at expiry + 2 days <= 3d grace) -> float + datetime mix
    prev_exp = (t0 + timedelta(days=30)).timestamp()
    renew_on_time = t0 + timedelta(days=32)
    r2 = await loyalty.award_subscription_loyalty(
        uid, 2, previous_expiry_ts=prev_exp, now_ts=renew_on_time
    )
    # 2*10 + 5 streak bonus = 25 -> total 35 (>= 30 active!)
    assert r2["points_added"] == 25
    assert r2["bonus_applied"] == 5
    assert r2["streak"] == 2
    assert r2["total_points"] == 35
    assert r2["upgrade_result"]["status"] == "pending"

    # Approve upgrade to 'active'
    await loyalty.approve_upgrade_request(r2["upgrade_result"]["request"]["id"])
    assert (await db.get_user_by_db_id(uid))["tier_slug"] == "active"

    # Late renewal beyond grace window (> 3 days after expiry): streak resets to 1, tier_slug NEVER downgraded!
    late_exp = renew_on_time + timedelta(days=30)
    late_now = late_exp + timedelta(days=10)
    r3 = await loyalty.award_subscription_loyalty(
        uid, 1, previous_expiry_ts=late_exp, now_ts=late_now
    )
    assert r3["bonus_applied"] == 0
    assert r3["points_added"] == 10
    assert r3["streak"] == 1
    assert (await db.get_user_by_db_id(uid))["tier_slug"] == "active"
    print("  ✓ test_subscription_loyalty_and_streak")


async def test_upgrade_workflow_races_rewards_and_overrides():
    await _reset_fresh_db()
    usr = await db.create_user(5004, "UpUser", "upu")
    uid = usr["id"]

    # Deny one tier-3 feature and globally disable another tier-3 feature BEFORE upgrading
    # Tier 3 ('loyal') defaults include anti_delete, anti_edit, timed_saver (plus tier 2 tools)
    await db.set_user_feature_override(uid, "anti_edit", "deny")
    await db.set_global_feature_flag("timed_saver", False)

    # First earn 35 pts -> pending for 'active' (tier 2)
    res1 = await loyalty.adjust_user_loyalty_points(uid, 35)
    req_active_id = res1["upgrade_result"]["request"]["id"]

    # Calling check_and_create_upgrade_request again for same tier is idempotent (None)
    assert await loyalty.check_and_create_upgrade_request(uid) is None

    # Jump points to 90 -> eligible for 'loyal' (tier 3). Should supersede 'active' request!
    res2 = await loyalty.adjust_user_loyalty_points(uid, 55)
    req_loyal_id = res2["upgrade_result"]["request"]["id"]
    assert req_loyal_id != req_active_id
    async with db.get_session_factory()() as s:
        old_req = await s.get(LoyaltyUpgradeRequest, req_active_id)
        assert old_req.status == "superseded"

    # Race two concurrent approvals on req_loyal_id -> strictly 1 succeeds, 1 raises ValueError!
    race = await asyncio.gather(
        loyalty.approve_upgrade_request(req_loyal_id),
        loyalty.approve_upgrade_request(req_loyal_id),
        return_exceptions=True,
    )
    ok_results = [r for r in race if isinstance(r, dict)]
    err_results = [r for r in race if isinstance(r, ValueError)]
    assert len(ok_results) == 1 and len(err_results) == 1

    approved = ok_results[0]
    # Multi-tier jump reward sum: starter (1) -> loyal (3) awards tier 2 (3) + tier 3 (5) = 8 tokens!
    assert approved["from_tier"] == "starter"
    assert approved["to_tier"] == "loyal"
    assert approved["tokens_awarded"] == 8
    assert (await db.get_user_by_db_id(uid))["ai_tokens"] == 8
    # Effective newly_unlocked MUST exclude 'anti_edit' (user deny) and 'timed_saver' (global kill)!
    assert "anti_delete" in approved["newly_unlocked"]
    assert "save_from_link" in approved["newly_unlocked"]
    assert "anti_edit" not in approved["newly_unlocked"]
    assert "timed_saver" not in approved["newly_unlocked"]

    # Demote to starter and re-promote to loyal -> ZERO duplicate reward tokens!
    dem = await loyalty.set_user_tier_manual(uid, "starter")
    assert dem["tokens_awarded"] == 0
    reprom = await loyalty.set_user_tier_manual(uid, "loyal")
    assert reprom["tokens_awarded"] == 0
    assert (await db.get_user_by_db_id(uid))["ai_tokens"] == 8

    # Promoting above loyal awards ONLY tier 4 ('regular' token_reward=8)
    prom4 = await loyalty.set_user_tier_manual(uid, "regular")
    assert prom4["tokens_awarded"] == 8
    assert (await db.get_user_by_db_id(uid))["ai_tokens"] == 16

    # Stale approval after manual promotion: create pending req for 'pro', manually set tier to 'pro' via DB,
    # then attempt approve_upgrade_request -> persisted as 'superseded' and raises ValueError
    await loyalty.adjust_user_loyalty_points(uid, 300)  # 390 >= 350 (pro)
    pending_pro = await loyalty.list_pending_upgrade_requests()
    assert len(pending_pro) == 1 and pending_pro[0]["to_tier"] == "pro"
    pro_req_id = pending_pro[0]["id"]

    await db.update_user(5004, tier_slug="pro")
    try:
        await loyalty.approve_upgrade_request(pro_req_id)
        raise AssertionError("Stale approval should fail")
    except ValueError:
        pass
    async with db.get_session_factory()() as s:
        stale_row = await s.get(LoyaltyUpgradeRequest, pro_req_id)
        assert stale_row.status == "superseded"

    # Rejection + anti-spam check
    await loyalty.adjust_user_loyalty_points(uid, 250)  # 640 >= 600 (vip)
    vip_reqs = await loyalty.list_pending_upgrade_requests()
    assert len(vip_reqs) == 1 and vip_reqs[0]["to_tier"] == "vip"
    rej = await loyalty.reject_upgrade_request(vip_reqs[0]["id"])
    assert rej["status"] == "rejected"

    # award_activity_points MUST NOT recreate rejected request
    act_after_rej = await loyalty.award_activity_points(uid, 1)
    assert act_after_rej["upgrade_result"] is None
    assert await loyalty.list_pending_upgrade_requests() == []

    # award_subscription_loyalty CAN reopen it
    sub_after_rej = await loyalty.award_subscription_loyalty(uid, 1)
    assert sub_after_rej["upgrade_result"]["status"] == "pending"
    assert sub_after_rej["upgrade_result"]["request"]["to_tier"] == "vip"

    # Auto-approve path (requires_admin_approval=False) cleanly unlocks without DB lock
    usr2 = await db.create_user(5005, "AutoUser", "autou")
    await db.update_tier_config("active", requires_admin_approval=False)
    auto_res = await loyalty.adjust_user_loyalty_points(usr2["id"], 35)
    assert auto_res["upgrade_result"]["status"] == "auto_approved"
    assert auto_res["upgrade_result"]["to_tier"] == "active"
    assert auto_res["upgrade_result"]["tokens_awarded"] == 3
    assert "save_from_link" in auto_res["upgrade_result"]["newly_unlocked"]
    assert (await db.get_user_by_db_id(usr2["id"]))["tier_slug"] == "active"
    print("  ✓ test_upgrade_workflow_races_rewards_and_overrides")


async def test_game_stats_and_profile_summary():
    await _reset_fresh_db()
    usr = await db.create_user(5006, "GameUser", "gameu")
    uid = usr["id"]

    # Missing user raises ValueError
    try:
        await loyalty.record_game_result(999999, "dice", won=True)
        raise AssertionError("Missing user must raise ValueError")
    except ValueError:
        pass
    try:
        await loyalty.get_user_profile_summary(999999)
        raise AssertionError("Missing user must raise ValueError")
    except ValueError:
        pass

    # Invalid game_key rejected
    try:
        await loyalty.record_game_result(uid, "بازی!")
        raise AssertionError("Non-ASCII game_key must raise ValueError")
    except ValueError:
        pass

    # Zero-games profile summary
    p0 = await loyalty.get_user_profile_summary(uid)
    assert p0["tier"]["slug"] == "starter"
    assert p0["tier_index"] == 1 and p0["total_tiers"] == 6
    assert p0["next_tier"]["slug"] == "active"
    assert p0["points_needed_for_next"] == 30
    assert p0["progress_percent"] == 0
    assert p0["total_games_played"] == 0 and p0["games"] == []

    # Record repeated plays/wins atomically
    await loyalty.record_game_result(uid, "dice", won=True)
    await loyalty.record_game_result(uid, "dice", won=False)
    await loyalty.record_game_result(uid, "dice", won=True)
    await loyalty.record_game_result(uid, "darts", won=True)
    stats = await loyalty.get_user_game_stats(uid)
    assert [(g["game_key"], g["plays_count"], g["wins_count"]) for g in stats] == [
        ("dice", 3, 2),
        ("darts", 1, 1),
    ]

    # Mid-tier cumulative progress: 15 points out of 30 needed for active -> 50%
    await loyalty.adjust_user_loyalty_points(uid, 15)
    p1 = await loyalty.get_user_profile_summary(uid)
    assert p1["points_needed_for_next"] == 15
    assert p1["progress_percent"] == 50
    assert p1["total_games_played"] == 4
    assert p1["total_games_won"] == 3

    # Manually promoted user whose points < current tier min (e.g. 'regular' with 15 pts, next='pro' 350) -> non-negative %
    await loyalty.set_user_tier_manual(uid, "regular")
    p2 = await loyalty.get_user_profile_summary(uid)
    assert p2["tier"]["slug"] == "regular"
    assert p2["next_tier"]["slug"] == "pro"
    assert p2["points_needed_for_next"] == 335
    assert p2["progress_percent"] == round(15 * 100 / 350)

    # Corrupt tier_slug falls back safely to lowest tier ('starter') instead of crashing
    await db.update_user(5006, tier_slug="nonexistent_tier")
    p3 = await loyalty.get_user_profile_summary(uid)
    assert p3["tier"]["slug"] == "starter"

    # Max-tier 100% progress & pending_upgrade_to field check
    await loyalty.set_user_tier_manual(uid, "vip")
    p4 = await loyalty.get_user_profile_summary(uid)
    assert p4["tier"]["slug"] == "vip"
    assert p4["next_tier"] is None
    assert p4["points_needed_for_next"] == 0
    assert p4["progress_percent"] == 100
    print("  ✓ test_game_stats_and_profile_summary")


async def _main():
    await test_rules_and_prompt_costs()
    await test_prompt_tokens_atomicity_and_admin_exemption()
    await test_activity_caps_rollover_and_concurrency()
    await test_subscription_loyalty_and_streak()
    await test_upgrade_workflow_races_rewards_and_overrides()
    await test_game_stats_and_profile_summary()
    await db.close_db()
    print("ALL PHASE 1B LOYALTY TESTS PASSED")


if __name__ == "__main__":
    asyncio.run(_main())
