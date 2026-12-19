"""
Phase 1A unit & integration tests:
  • Feature registry integrity, <=16-char keys, read-only help_content mapping, AI default OFF
  • 6 loyalty tiers seeding, monotonic min_points & non-negative validation
  • Safe migration from legacy SQLite DB & strict idempotency of migrated_legacy_ai_flags_v1
  • Fail-closed precedence matrix (unknown, core, admin, global, override, tier, corrupt JSON)
  • Bounded LRU+TTL cache hit verification & invalidation across all write paths + legacy bridges
"""

import asyncio
import os
import sqlite3
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.TemporaryDirectory()
_DB_FILE = os.path.join(_TMP.name, "test_entitlements.db")

os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_FILE.replace(os.sep, '/')}"

from sqlalchemy import update as sa_update  # noqa: E402

from bot.help_content import COMMANDS as HELP_COMMANDS  # noqa: E402
from core import entitlements as ent  # noqa: E402
from core.feature_registry import (  # noqa: E402
    FEATURES,
    feature_for_command,
    get_feature,
    is_core_feature,
    list_controllable_features,
)
from database import db  # noqa: E402
from database.models import LoyaltyTier, SystemSetting  # noqa: E402


async def _reset_fresh_db() -> None:
    await db.close_db()
    if os.path.exists(_DB_FILE):
        os.remove(_DB_FILE)
    await db.init_db()


def test_registry_integrity():
    assert len(FEATURES) == 22
    command_corpus = "\n".join(c[0] for c in HELP_COMMANDS if c[1])

    for key, meta in FEATURES.items():
        assert len(key) <= 16, f"Feature key exceeds 16 chars: {key}"
        assert meta.key == key
        for cmd in meta.help_commands:
            assert cmd in command_corpus, f"Missing help_content command {cmd!r} for {key}"
            assert feature_for_command(cmd) == key

    assert feature_for_command(".ai سرچ تست") == "ai_reply"
    assert feature_for_command(".ai سلام دنیا") == "ai_prompt"
    assert is_core_feature("panel") is True
    assert is_core_feature("help") is True
    assert get_feature("ai_reply").min_default_tier_order is None
    assert get_feature("ai_prompt").min_default_tier_order is None
    assert all(not f.is_core for f in list_controllable_features())
    print("  ✓ test_registry_integrity")


async def test_tiers_seeding_and_validation():
    await _reset_fresh_db()
    tiers = await db.list_tiers()
    assert [(t["slug"], t["sort_order"], t["min_points"], t["token_reward"]) for t in tiers] == [
        ("starter", 1, 0, 0),
        ("active", 2, 7000, 3),
        ("loyal", 3, 2700, 5),
        ("regular", 4, 3600, 8),
        ("pro", 5, 4800, 12),
        ("vip", 6, 6000, 20),
    ]

    # AI features must start OFF on every single tier
    for t in tiers:
        assert t["features"].get("ai_reply") is False
        assert t["features"].get("ai_prompt") is False
        assert len(t["slug"]) <= 16

    # Core features cannot be disabled globally, on tiers, or via overrides
    for fn, args in [
        (db.set_global_feature_flag, ("panel", False)),
        (db.set_global_feature_flag, ("nonexistent_feat", False)),
        (db.set_tier_feature, ("starter", "help", False)),
        (db.set_tier_feature, ("starter", "nonexistent_feat", True)),
        (db.set_user_feature_override, (1, "panel", "deny")),
    ]:
        try:
            await fn(*args)
            raise AssertionError(f"Expected ValueError for {fn.__name__}{args}")
        except ValueError:
            pass

    # Monotonic min_points & non-negative validation
    for kwargs in [
        {"min_points": 5},          # starter (sort_order=1) must keep min_points == 0
    ]:
        try:
            await db.update_tier_config("starter", **kwargs)
            raise AssertionError("Starter min_points != 0 must fail")
        except ValueError:
            pass

    for kwargs in [
        {"min_points": 0},          # active cannot be <= 0
        {"min_points": -10},        # active cannot be negative
        {"price_toman": -1000},     # negative price
        {"token_reward": -1},       # negative tokens
    ]:
        try:
            await db.update_tier_config("active", **kwargs)
            raise AssertionError(f"Expected ValueError for active {kwargs}")
        except ValueError:
            pass

    for kwargs in [
        {"min_points": 3600},       # loyal cannot be >= regular (3600)
        {"min_points": 4000},       # loyal cannot be > regular (3600)
    ]:
        try:
            await db.update_tier_config("loyal", **kwargs)
            raise AssertionError(f"Expected ValueError for loyal {kwargs}")
        except ValueError:
            pass

    # Valid update succeeds (L2 gate allowed to exceed L3)
    updated = await db.update_tier_config(
        "active",
        price_toman=120000,
        min_points=7250,
        token_reward=4,
        requires_admin_approval=False,
    )
    assert updated["price_toman"] == 120000
    assert updated["min_points"] == 7250
    assert updated["token_reward"] == 4
    assert updated["requires_admin_approval"] is False

    # System settings integer validation
    try:
        await db.set_system_setting_int("referral_points", -5)
        raise AssertionError("Negative system setting must fail")
    except ValueError:
        pass
    assert await db.set_system_setting_int("referral_points", 25) == 25
    settings = await db.get_system_settings_int(["referral_points", "prompt_cost_video"])
    assert settings == {"referral_points": 25, "prompt_cost_video": 3}
    print("  ✓ test_tiers_seeding_and_validation")


async def test_legacy_migration_and_idempotency():
    await db.close_db()
    if os.path.exists(_DB_FILE):
        os.remove(_DB_FILE)

    # Create a legacy pre-Phase-1A users table manually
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
            created_at TEXT,
            last_seen_at TEXT
        );
        INSERT INTO users (telegram_id, first_name, has_ai_access, has_ai_prompt_access)
        VALUES
            (42, 'Admin', 1, 0),
            (9001, 'LegacyAI', 1, 1),
            (9002, 'PlainUser', 0, 0);
        """
    )
    con.commit()
    con.close()

    await db.init_db()

    u_admin = await db.get_user(42)
    u_legacy = await db.get_user(9001)
    u_plain = await db.get_user(9002)
    assert u_admin["has_ai_prompt_access"] is True
    assert u_legacy["tier_slug"] == "starter"
    assert u_legacy["ai_tokens"] == 0

    ov_legacy = await db.get_user_feature_overrides(u_legacy["id"])
    assert ov_legacy == {"ai_reply": "allow", "ai_prompt": "allow"}
    assert await db.get_user_feature_overrides(u_plain["id"]) == {}

    # Marker must be persisted
    async with db.get_session_factory()() as s:
        marker = await s.get(SystemSetting, "migrated_legacy_ai_flags_v1")
        assert marker is not None and marker.value == "1"

    # Admin explicitly revokes ai_reply -> 'deny' after migration
    await db.set_user_feature_override(u_legacy["id"], "ai_reply", "deny")
    assert await ent.is_feature_allowed(u_legacy["id"], "ai_reply") is False

    # Re-running init_db() MUST NOT overwrite 'deny' back to 'allow'
    await db.init_db()
    ov_after = await db.get_user_feature_overrides(u_legacy["id"])
    assert ov_after["ai_reply"] == "deny"
    assert await ent.is_feature_allowed(u_legacy["id"], "ai_reply") is False
    print("  ✓ test_legacy_migration_and_idempotency")


async def test_precedence_and_fail_closed():
    await _reset_fresh_db()
    admin = await db.create_user(42, "Admin", "admin")
    usr = await db.create_user(10001, "StarterUser", "starter")
    uid = usr["id"]
    aid = admin["id"]

    # Unknown feature key -> fail closed even for admin
    assert await ent.is_feature_allowed(aid, "no_such_feature") is False
    assert (await ent.get_feature_resolution_detail(aid, "no_such_feature"))["source"] == "unknown"

    # Missing user -> core allowed, controllable denied
    assert await ent.is_feature_allowed(999999, "panel") is True
    assert await ent.is_feature_allowed(999999, "dice") is False
    assert (await ent.get_feature_resolution_detail(999999, "dice"))["source"] == "missing_user"

    # Starter tier defaults: core + tier-1 ON, higher tiers + AI OFF
    assert await ent.is_feature_allowed(uid, "panel") is True
    assert await ent.is_feature_allowed(uid, "help") is True
    assert await ent.is_feature_allowed(uid, "dice") is True
    assert await ent.is_feature_allowed(uid, "save_from_link") is False  # tier 2
    assert await ent.is_feature_allowed(uid, "spam") is False            # tier 6
    assert await ent.is_feature_allowed(uid, "ai_reply") is False        # default OFF
    assert await ent.is_feature_allowed(uid, "ai_prompt") is False       # default OFF

    # User override 'allow' unlocks higher tier feature
    await db.set_user_feature_override(uid, "spam", "allow")
    d_allow = await ent.get_feature_resolution_detail(uid, "spam")
    assert d_allow == {
        "allowed": True,
        "source": "override_allow",
        "override_mode": "allow",
        "unlock_point_cost": 0,
    }

    # Global kill-switch overrides user override 'allow' AND tier template
    await db.set_global_feature_flag("spam", False)
    d_global = await ent.get_feature_resolution_detail(uid, "spam")
    assert d_global == {
        "allowed": False,
        "source": "global_disabled",
        "override_mode": "allow",
        "unlock_point_cost": 0,
    }

    # Admin stays allowed even when global kill-switch is False
    assert await ent.is_feature_allowed(aid, "spam") is True

    # Re-enable global flag -> user's 'allow' override takes effect again
    await db.set_global_feature_flag("spam", True)
    assert await ent.is_feature_allowed(uid, "spam") is True

    # User override 'deny' blocks tier-allowed feature; 'inherit' removes override
    await db.set_user_feature_override(uid, "dice", "deny")
    assert await ent.is_feature_allowed(uid, "dice") is False
    await db.set_user_feature_override(uid, "dice", "inherit")
    assert await ent.is_feature_allowed(uid, "dice") is True
    assert "dice" not in await db.get_user_feature_overrides(uid)

    # Tier promotion unlocks tier features (without AI)
    await db.update_user(10001, tier_slug="vip")
    assert await ent.is_feature_allowed(uid, "channel_monitor") is True
    assert await ent.is_feature_allowed(uid, "ai_reply") is False

    # Unknown tier slug fails closed
    await db.update_user(10001, tier_slug="ghost_tier")
    assert await ent.is_feature_allowed(uid, "dice") is False

    # Corrupted features_json degrades safely to {} (fail closed, no crash)
    await db.update_user(10001, tier_slug="starter")
    async with db.get_session_factory()() as s:
        await s.execute(
            sa_update(LoyaltyTier)
            .where(LoyaltyTier.slug == "starter")
            .values(features_json="{broken json!!!")
        )
        await s.commit()
    ent.invalidate_all()
    assert await ent.is_feature_allowed(uid, "dice") is False
    assert await ent.is_feature_allowed(uid, "panel") is True
    print("  ✓ test_precedence_and_fail_closed")


async def test_cache_hits_and_invalidation_bridges():
    await _reset_fresh_db()
    usr = await db.create_user(20002, "CacheUser", "cacheu")
    uid = usr["id"]

    db_reads = 0
    orig_get_user_by_db_id = db.get_user_by_db_id

    async def spy_get_user_by_db_id(target_uid: int):
        nonlocal db_reads
        db_reads += 1
        return await orig_get_user_by_db_id(target_uid)

    db.get_user_by_db_id = spy_get_user_by_db_id
    try:
        assert await ent.is_feature_allowed(uid, "dice") is True
        assert db_reads == 1

        # Repeated calls must hit RAM cache with zero extra DB reads
        for _ in range(5):
            assert await ent.is_feature_allowed(uid, "dice") is True
            eff = await ent.get_effective_features(uid)
            assert "dice" in eff and "panel" in eff
            detail = await ent.get_feature_resolution_detail(uid, "save_from_link")
            assert detail["allowed"] is False
        assert db_reads == 1

        # Legacy toggle bridges must update UserFeatureOverride & invalidate cache immediately
        assert await db.toggle_ai_access(uid) is True
        assert (await db.get_user_feature_overrides(uid))["ai_reply"] == "allow"
        assert await ent.is_feature_allowed(uid, "ai_reply") is True
        assert db_reads == 2

        assert await db.toggle_ai_access(uid) is False
        assert (await db.get_user_feature_overrides(uid))["ai_reply"] == "deny"
        assert await ent.is_feature_allowed(uid, "ai_reply") is False
        assert db_reads == 3

        assert await db.toggle_ai_prompt_access(uid) is True
        assert (await db.get_user_feature_overrides(uid))["ai_prompt"] == "allow"
        assert await ent.is_feature_allowed(uid, "ai_prompt") is True
        assert db_reads == 4

        assert await db.toggle_ai_prompt_access(uid) is False
        assert (await db.get_user_feature_overrides(uid))["ai_prompt"] == "deny"
        assert await ent.is_feature_allowed(uid, "ai_prompt") is False
        assert db_reads == 5

        # Tier feature edit invalidates all cached users immediately
        await db.set_tier_feature("starter", "save_from_link", True)
        assert await ent.is_feature_allowed(uid, "save_from_link") is True
        assert db_reads == 6
    finally:
        db.get_user_by_db_id = orig_get_user_by_db_id

    print("  ✓ test_cache_hits_and_invalidation_bridges")


async def _main():
    test_registry_integrity()
    await test_tiers_seeding_and_validation()
    await test_legacy_migration_and_idempotency()
    await test_precedence_and_fail_closed()
    await test_cache_hits_and_invalidation_bridges()
    await db.close_db()
    print("ALL PHASE 1A ENTITLEMENT TESTS PASSED")


if __name__ == "__main__":
    asyncio.run(_main())
