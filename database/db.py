"""
Async SQLite database operations via SQLAlchemy 2.x + aiosqlite.
Configured with WAL mode, busy_timeout, and minimal memory overhead.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Callable

from sqlalchemy import (
    String,
    and_,
    case,
    cast,
    delete,
    distinct,
    event,
    func,
    not_,
    or_,
    select,
    text as sa_text,
    update,
)
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from config import ADMIN_TELEGRAM_ID, DB_DSN
from core.economy_config import (
    DEFAULT_FEATURE_POINT_LOCKS,
    TIER_ECONOMY,
    calc_pvp_rake_and_payout,
)
from core.feature_registry import (
    default_features_for_tier_order,
    get_feature,
    is_core_feature,
    list_controllable_features,
)
from database.models import (
    AccountSession,
    AiMemory,
    AiProfile,
    AuditLog,
    AutoBackupSchedule,
    AutoResponseRule,
    Banner,
    Base,
    BettingEntry,
    BettingSession,
    CardChallenge,
    CardQuote,
    ChannelMissionClaim,
    ChannelMonitorRoute,
    ContentPoolConfig,
    ContentPoolItem,
    FeatureToggle,
    ForwardCache,
    ForwardJob,
    GlobalFeatureFlag,
    JoinerScheduledLeave,
    LoyaltyTier,
    LoyaltyUpgradeRequest,
    MutedUser,
    Reminder,
    SavedMessage,
    StorageTarget,
    SubscriptionRequest,
    SystemSetting,
    User,
    UserDailyGameStat,
    UserDailyBetStat,
    UserDirectory,
    UserFeatureOverride,
    UserGameStat,
    UserMissionProgress,
    UserPurchasedFeature,
    WhisperMessage,
    WhisperRecentRecipient,
    row_to_dict,
    utcnow,
)

_ADMIN_ONLY_FEATURE_KEYS: frozenset[str] = frozenset({"emoji_id"})

logger = logging.getLogger("database")

_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None

_ENTITLEMENT_INVALIDATORS: list[Callable[[int | None], None]] = []


def register_entitlement_invalidator(fn: Callable[[int | None], None]) -> None:
    """ثبت شنونده‌ی ابطال کش دسترسی‌ها (برای جلوگیری از circular import با core.entitlements)."""
    if fn not in _ENTITLEMENT_INVALIDATORS:
        _ENTITLEMENT_INVALIDATORS.append(fn)


def _notify_entitlement_change(user_id: int | None = None) -> None:
    """اطلاع‌رسانی ابطال کش برای یک user_id (User.id) یا همه (None)."""
    for fn in list(_ENTITLEMENT_INVALIDATORS):
        try:
            fn(user_id)
        except Exception as e:
            logger.debug(f"entitlement invalidator error: {e}")


_ECONOMY_INVALIDATORS: list[Callable[[], None]] = []
_FREE_GAMES_WITHOUT_SESSION_CACHE: bool | None = None
FREE_GAMES_WITHOUT_SESSION_KEY = "free_games_without_session"


def register_economy_invalidator(fn: Callable[[], None]) -> None:
    """ثبت شنونده‌ی ابطال کش تنظیمات اقتصاد (بدون circular import با core.economy_settings)."""
    if fn not in _ECONOMY_INVALIDATORS:
        _ECONOMY_INVALIDATORS.append(fn)


def _notify_economy_change() -> None:
    """اطلاع‌رسانی فوری ابطال کش تنظیمات اقتصاد پس از هر تغییر روی system_settings."""
    global _FREE_GAMES_WITHOUT_SESSION_CACHE
    _FREE_GAMES_WITHOUT_SESSION_CACHE = None
    for fn in list(_ECONOMY_INVALIDATORS):
        try:
            fn()
        except Exception as e:
            logger.debug(f"economy invalidator error: {e}")


_USER_MIGRATION_COLS: tuple[tuple[str, str], ...] = (
    ("has_ai_access", "BOOLEAN DEFAULT 0"),
    ("has_ai_prompt_access", "BOOLEAN DEFAULT 0"),
    ("tier_slug", "VARCHAR(16) DEFAULT 'starter'"),
    ("loyalty_points", "INTEGER DEFAULT 0"),
    ("activity_points_total", "INTEGER DEFAULT 0"),
    ("activity_points_today", "INTEGER DEFAULT 0"),
    ("activity_points_day", "VARCHAR(10)"),
    ("loyalty_months", "INTEGER DEFAULT 0"),
    ("renewal_streak", "INTEGER DEFAULT 0"),
    ("referral_count", "INTEGER DEFAULT 0"),
    ("last_renewal_at", "FLOAT"),
    ("ai_tokens", "INTEGER DEFAULT 0"),
    ("activity_tokens_today", "INTEGER DEFAULT 0"),
    ("activity_tokens_day", "VARCHAR(10)"),
    ("highest_rewarded_tier_order", "INTEGER DEFAULT 1"),
    ("has_seen_onboarding", "BOOLEAN DEFAULT 0"),
    ("trial_used", "BOOLEAN DEFAULT 0"),
    ("referred_by_user_id", "INTEGER"),
    ("referral_rewarded", "BOOLEAN DEFAULT 0"),
    ("public_id", "VARCHAR(16)"),
    ("nickname", "VARCHAR(32)"),
    ("gender", "VARCHAR(10)"),
    ("gender_changes_used", "INTEGER DEFAULT 0"),
    ("gender_changed_at", "TEXT"),
    ("age", "INTEGER"),
    ("province", "VARCHAR(40)"),
    ("bio", "VARCHAR(140)"),
    ("photo_file_id", "VARCHAR(256)"),
    ("profile_bonus_claimed", "BOOLEAN DEFAULT 0"),
    ("referral_profile_rewarded", "BOOLEAN DEFAULT 0"),
    ("referral_profile_month", "VARCHAR(7)"),
    ("referral_profile_month_count", "INTEGER DEFAULT 0"),
    ("renewal_notified_expiry_utc", "TEXT"),
    ("ai_token_shop_day", "VARCHAR(10) DEFAULT ''"),
    ("ai_token_shop_count", "INTEGER DEFAULT 0"),
    ("antidelete_pv_notify", "BOOLEAN DEFAULT 0"),
)

_TIER_MIGRATION_COLS: tuple[tuple[str, str], ...] = (
    ("price_toman", "INTEGER DEFAULT 0"),
    ("token_reward", "INTEGER DEFAULT 0"),
    ("requires_admin_approval", "BOOLEAN DEFAULT 1"),
    ("features_json", "TEXT DEFAULT '{}'"),
)

_GLOBAL_FLAG_MIGRATION_COLS: tuple[tuple[str, str], ...] = (
    ("is_point_locked", "BOOLEAN DEFAULT 0"),
    ("unlock_point_cost", "INTEGER DEFAULT 0"),
)

_LUR_MIGRATION_COLS: tuple[tuple[str, str], ...] = (
    ("points_reserved", "INTEGER DEFAULT 0"),
)

_USER_DIRECTORY_MIGRATION_COLS: tuple[tuple[str, str], ...] = (
    ("name_history_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("username_history_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("last_interaction_type", "VARCHAR(24)"),
    ("last_chat_title", "VARCHAR(160)"),
)

_WHISPER_MIGRATION_COLS: tuple[tuple[str, str], ...] = (
    ("public_key", "VARCHAR(24)"),
    ("sender_username", "VARCHAR(64)"),
    ("target_telegram_id", "BIGINT"),
    ("target_username", "VARCHAR(64)"),
    ("target_name", "VARCHAR(64) NOT NULL DEFAULT ''"),
    ("chat_id", "BIGINT"),
    ("message_id", "BIGINT"),
    ("inline_message_id", "VARCHAR(128)"),
    ("status", "VARCHAR(16) NOT NULL DEFAULT 'active'"),
    ("read_at", "TEXT"),
    ("snoopers_json", "TEXT NOT NULL DEFAULT '[]'"),
)

DEFAULT_SYSTEM_SETTINGS: dict[str, str] = {
    "points_per_month": "150",
    "streak_bonus_points": "75",
    "streak_grace_days": "3",
    "referral_points": "300",
    "daily_activity_points_cap": "10",
    "daily_activity_tokens_cap": "2",
    "prompt_cost_text": "1",
    "prompt_cost_image": "2",
    "prompt_cost_voice": "2",
    "prompt_cost_video": "3",
}

DEFAULT_LOYALTY_TIERS: tuple[tuple[str, str, int, int, int], ...] = tuple(
    (p.slug, p.title_fa, p.tier_order, p.upgrade_cost, p.token_reward)
    for p in (TIER_ECONOMY[o] for o in sorted(TIER_ECONOMY))
)

_V9_TIERS_BY_ORDER: dict[int, int] = {
    1: 0,
    2: 1200,
    3: 1800,
    4: 2500,
    5: 3300,
    6: 4200,
}


def _configure_sqlite_connection(dbapi_conn, connection_record) -> None:
    """Apply SQLite PRAGMAs for durability, concurrency, and tight RAM usage."""
    cursor = dbapi_conn.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys = ON")
        cursor.execute("PRAGMA journal_mode = WAL")
        cursor.execute("PRAGMA synchronous = NORMAL")
        cursor.execute("PRAGMA busy_timeout = 5000")
        cursor.execute("PRAGMA temp_store = MEMORY")
        cursor.execute("PRAGMA cache_size = -4000")  # ~4 MB page cache
    finally:
        cursor.close()


async def init_db() -> None:
    """Initialize SQLite async engine, PRAGMAs, and create tables/indexes."""
    global _engine, _session_factory, _FREE_GAMES_WITHOUT_SESSION_CACHE
    _FREE_GAMES_WITHOUT_SESSION_CACHE = None
    logger.info("Connecting to SQLite database...")
    _engine = create_async_engine(
        DB_DSN,
        echo=False,
        connect_args={"timeout": 15},
    )
    event.listen(_engine.sync_engine, "connect", _configure_sqlite_connection)
    _session_factory = async_sessionmaker(
        _engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    async with _engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

        # مهاجرت ایمن ستون‌های جدید با بررسی PRAGMA table_info
        u_info = await conn.execute(sa_text("PRAGMA table_info(users)"))
        existing_u_cols = {row[1] for row in u_info.fetchall()}
        for col_name, col_def in _USER_MIGRATION_COLS:
            if col_name not in existing_u_cols:
                await conn.execute(
                    sa_text(f"ALTER TABLE users ADD COLUMN {col_name} {col_def}")
                )

        t_info = await conn.execute(sa_text("PRAGMA table_info(loyalty_tiers)"))
        existing_t_cols = {row[1] for row in t_info.fetchall()}
        for col_name, col_def in _TIER_MIGRATION_COLS:
            if col_name not in existing_t_cols:
                await conn.execute(
                    sa_text(f"ALTER TABLE loyalty_tiers ADD COLUMN {col_name} {col_def}")
                )

        gf_info = await conn.execute(sa_text("PRAGMA table_info(global_feature_flags)"))
        existing_gf_cols = {row[1] for row in gf_info.fetchall()}
        for col_name, col_def in _GLOBAL_FLAG_MIGRATION_COLS:
            if col_name not in existing_gf_cols:
                await conn.execute(
                    sa_text(
                        f"ALTER TABLE global_feature_flags ADD COLUMN {col_name} {col_def}"
                    )
                )

        lur_info = await conn.execute(sa_text("PRAGMA table_info(loyalty_upgrade_requests)"))
        existing_lur_cols = {row[1] for row in lur_info.fetchall()}
        for col_name, col_def in _LUR_MIGRATION_COLS:
            if col_name not in existing_lur_cols:
                await conn.execute(
                    sa_text(
                        f"ALTER TABLE loyalty_upgrade_requests ADD COLUMN {col_name} {col_def}"
                    )
                )

        await conn.execute(
            sa_text("CREATE INDEX IF NOT EXISTS idx_users_tier ON users(tier_slug)")
        )
        await conn.execute(
            sa_text("CREATE INDEX IF NOT EXISTS idx_users_ref ON users(referred_by_user_id)")
        )

        r_info = await conn.execute(sa_text("PRAGMA table_info(reminders)"))
        existing_r_cols = {row[1] for row in r_info.fetchall()}
        if "local_id" not in existing_r_cols:
            await conn.execute(
                sa_text("ALTER TABLE reminders ADD COLUMN local_id INTEGER")
            )
        await conn.execute(
            sa_text(
                "CREATE INDEX IF NOT EXISTS idx_reminders_user_local_id "
                "ON reminders(user_id, local_id)"
            )
        )

        udgs_info = await conn.execute(sa_text("PRAGMA table_info(user_daily_game_stats)"))
        existing_udgs_cols = {row[1] for row in udgs_info.fetchall()}
        if "bonus_cap" not in existing_udgs_cols:
            await conn.execute(
                sa_text(
                    "ALTER TABLE user_daily_game_stats ADD COLUMN bonus_cap INTEGER NOT NULL DEFAULT 0"
                )
            )

        wh_info = await conn.execute(sa_text("PRAGMA table_info(whisper_messages)"))
        existing_wh_cols = {row[1] for row in wh_info.fetchall()}
        for col_name, col_def in _WHISPER_MIGRATION_COLS:
            if col_name not in existing_wh_cols:
                await conn.execute(
                    sa_text(f"ALTER TABLE whisper_messages ADD COLUMN {col_name} {col_def}")
                )
        await conn.execute(
            sa_text(
                "UPDATE whisper_messages SET public_key = token "
                "WHERE public_key IS NULL AND token IS NOT NULL"
            )
        )
        await conn.execute(
            sa_text(
                "UPDATE whisper_messages SET target_telegram_id = target_tg_id "
                "WHERE target_telegram_id IS NULL AND target_tg_id > 0"
            )
        )
        await conn.execute(
            sa_text(
                "UPDATE whisper_messages SET target_name = target_label "
                "WHERE (target_name IS NULL OR target_name = '') "
                "AND target_label IS NOT NULL AND target_label != ''"
            )
        )
        await conn.execute(
            sa_text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_whisper_messages_public_key "
                "ON whisper_messages(public_key)"
            )
        )
        await conn.execute(
            sa_text(
                "CREATE INDEX IF NOT EXISTS idx_whisper_messages_target_tg "
                "ON whisper_messages(target_telegram_id)"
            )
        )
        await conn.execute(
            sa_text(
                "CREATE INDEX IF NOT EXISTS idx_whisper_messages_status_cat "
                "ON whisper_messages(status, read_at, created_at)"
            )
        )
        await conn.execute(
            sa_text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_auto_backup_owner_src "
                "ON auto_backup_schedules(owner_id, source_chat_id)"
            )
        )
        await conn.execute(
            sa_text(
                "CREATE INDEX IF NOT EXISTS idx_auto_backup_due "
                "ON auto_backup_schedules(is_active, next_run_at)"
            )
        )

        ud_info = await conn.execute(sa_text("PRAGMA table_info(user_directory)"))
        existing_ud_cols = {row[1] for row in ud_info.fetchall()}
        for col_name, col_def in _USER_DIRECTORY_MIGRATION_COLS:
            if col_name not in existing_ud_cols:
                await conn.execute(
                    sa_text(f"ALTER TABLE user_directory ADD COLUMN {col_name} {col_def}")
                )
        await conn.execute(
            sa_text(
                "CREATE INDEX IF NOT EXISTS idx_user_directory_user "
                "ON user_directory(user_id, last_seen DESC)"
            )
        )
        await conn.execute(
            sa_text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_card_challenge_owner_partner "
                "ON card_challenges(owner_id, partner_id)"
            )
        )
        await conn.execute(
            sa_text(
                "CREATE INDEX IF NOT EXISTS idx_card_challenge_owner_status "
                "ON card_challenges(owner_id, status)"
            )
        )
        await conn.execute(
            sa_text(
                "CREATE INDEX IF NOT EXISTS idx_card_challenge_partner_status "
                "ON card_challenges(partner_id, status)"
            )
        )
        await conn.execute(
            sa_text(
                "CREATE INDEX IF NOT EXISTS idx_card_challenge_open_timer "
                "ON card_challenges(open_panel_last_updated_at)"
            )
        )
        await conn.execute(
            sa_text(
                "CREATE INDEX IF NOT EXISTS idx_card_quote_challenge_created "
                "ON card_quotes(challenge_id, created_at)"
            )
        )
        cc_info = await conn.execute(sa_text("PRAGMA table_info(card_challenges)"))
        existing_cc_cols = {row[1] for row in cc_info.fetchall()}
        for col_name, col_def in (
            ("owner_nickname", "VARCHAR(32)"),
            ("partner_nickname", "VARCHAR(32)"),
            ("owner_strikes", "INTEGER NOT NULL DEFAULT 0"),
            ("partner_strikes", "INTEGER NOT NULL DEFAULT 0"),
            ("owner_last_ticket_at", "DATETIME"),
            ("partner_last_ticket_at", "DATETIME"),
            ("challenge_score", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if col_name not in existing_cc_cols:
                await conn.execute(
                    sa_text(f"ALTER TABLE card_challenges ADD COLUMN {col_name} {col_def}")
                )

    if ADMIN_TELEGRAM_ID:
        try:
            async with _engine.begin() as conn:
                await conn.execute(
                    update(User)
                    .where(User.telegram_id == int(ADMIN_TELEGRAM_ID))
                    .values(has_ai_prompt_access=True)
                )
        except Exception:
            pass

    await _seed_defaults_and_migrate_legacy()
    _notify_entitlement_change(None)
    logger.info("Database ready")


async def _seed_defaults_and_migrate_legacy() -> None:
    """بذرگذاری idempotent تنظیمات سیستم، پرچم‌های سراسری، ۶ سطح وفاداری و مهاجرت یک‌باره‌ی پرچم‌های قدیمی AI."""
    async with _session() as s:
        # ۱) سطوح وفاداری (فقط اگر slug وجود نداشته باشد)
        for slug, title_fa, sort_order, min_points, token_reward in DEFAULT_LOYALTY_TIERS:
            fjson = json.dumps(default_features_for_tier_order(sort_order), ensure_ascii=False)
            await s.execute(
                sqlite_insert(LoyaltyTier)
                .values(
                    slug=slug,
                    title_fa=title_fa,
                    sort_order=sort_order,
                    min_points=min_points,
                    price_toman=0,
                    token_reward=token_reward,
                    requires_admin_approval=True,
                    features_json=fjson,
                )
                .on_conflict_do_nothing(index_elements=["slug"])
            )

        # ۲) پرچم‌های سراسری قابلیت‌ها (پیش‌فرض فعال + قفل سکه‌ای پایه)
        for feat in list_controllable_features():
            lock_cost = int(DEFAULT_FEATURE_POINT_LOCKS.get(feat.key, 0))
            await s.execute(
                sqlite_insert(GlobalFeatureFlag)
                .values(
                    feature_key=feat.key,
                    enabled=True,
                    is_point_locked=lock_cost > 0,
                    unlock_point_cost=lock_cost,
                )
                .on_conflict_do_nothing(index_elements=["feature_key"])
            )

        # ۳) تنظیمات پایه سیستم
        for skey, sval in DEFAULT_SYSTEM_SETTINGS.items():
            await s.execute(
                sqlite_insert(SystemSetting)
                .values(key=skey, value=sval)
                .on_conflict_do_nothing(index_elements=["key"])
            )

        # ۴) مهاجرت یک‌باره‌ی has_ai_access / has_ai_prompt_access کاربران غیرادمین
        migrated = await s.scalar(
            select(SystemSetting.value).where(
                SystemSetting.key == "migrated_legacy_ai_flags_v1"
            )
        )
        if migrated != "1":
            stmt = select(
                User.id, User.has_ai_access, User.has_ai_prompt_access
            ).where(
                or_(User.has_ai_access.is_(True), User.has_ai_prompt_access.is_(True))
            )
            if ADMIN_TELEGRAM_ID:
                stmt = stmt.where(User.telegram_id != int(ADMIN_TELEGRAM_ID))
            legacy_users = (await s.execute(stmt)).all()
            for uid, ai_acc, ai_prompt_acc in legacy_users:
                if ai_acc:
                    await s.execute(
                        sqlite_insert(UserFeatureOverride)
                        .values(user_id=uid, feature_key="ai_reply", mode="allow")
                        .on_conflict_do_nothing(index_elements=["user_id", "feature_key"])
                    )
                if ai_prompt_acc:
                    await s.execute(
                        sqlite_insert(UserFeatureOverride)
                        .values(user_id=uid, feature_key="ai_prompt", mode="allow")
                        .on_conflict_do_nothing(index_elements=["user_id", "feature_key"])
                    )
            await s.execute(
                sqlite_insert(SystemSetting)
                .values(key="migrated_legacy_ai_flags_v1", value="1")
                .on_conflict_do_update(index_elements=["key"], set_={"value": "1"})
            )

        # ۵) مهاجرت یک‌باره‌ی Phase 6A (ترجمه در سطح ۱، آستانه‌ی یکنواخت، و trial_used کاربران قدیمی)
        migrated_v6a = await s.scalar(
            select(SystemSetting.value).where(
                SystemSetting.key == "migration_v6a_applied"
            )
        )
        if migrated_v6a != "1":
            tiers_all = list(
                (await s.execute(select(LoyaltyTier).order_by(LoyaltyTier.sort_order.asc())))
                .scalars()
                .all()
            )
            v6a_by_order = {1: 0, 2: 100, 3: 180, 4: 300, 5: 450, 6: 650}
            for tr in tiers_all:
                if tr.slug == "starter":
                    feats = _parse_tier_features(tr.features_json)
                    if not feats.get("translate"):
                        feats["translate"] = True
                        tr.features_json = json.dumps(feats, sort_keys=True, ensure_ascii=False)
                    break

            if len(tiers_all) >= 2 and int(tiers_all[1].min_points) <= 30:
                tiers_all[1].min_points = 100
                for idx in range(2, len(tiers_all)):
                    prev_mp = int(tiers_all[idx - 1].min_points)
                    if int(tiers_all[idx].min_points) <= prev_mp:
                        def_mp = v6a_by_order.get(
                            int(tiers_all[idx].sort_order), prev_mp + 80
                        )
                        tiers_all[idx].min_points = max(def_mp, prev_mp + 80)

            await s.execute(
                update(User)
                .where(
                    or_(
                        User.id.in_(select(AccountSession.user_id)),
                        and_(
                            User.plan.is_not(None),
                            User.plan != "",
                            User.plan != "free",
                        ),
                        User.loyalty_points > 0,
                    )
                )
                .values(trial_used=True)
            )
            await s.execute(
                sqlite_insert(SystemSetting)
                .values(key="migration_v6a_applied", value="1")
                .on_conflict_do_update(index_elements=["key"], set_={"value": "1"})
            )

        # ۶) مهاجرت یک‌باره‌ی Phase 7 (فعال‌سازی name_clock از سطح ۲ به بالا)
        migrated_v7 = await s.scalar(
            select(SystemSetting.value).where(
                SystemSetting.key == "migration_v7_name_clock"
            )
        )
        if migrated_v7 != "1":
            tiers_v7 = list(
                (await s.execute(select(LoyaltyTier).order_by(LoyaltyTier.sort_order.asc())))
                .scalars()
                .all()
            )
            for tr in tiers_v7:
                feats = _parse_tier_features(tr.features_json)
                if int(tr.sort_order) >= 2:
                    if not feats.get("name_clock"):
                        feats["name_clock"] = True
                        tr.features_json = json.dumps(feats, sort_keys=True, ensure_ascii=False)
                elif "name_clock" not in feats:
                    feats["name_clock"] = False
                    tr.features_json = json.dumps(feats, sort_keys=True, ensure_ascii=False)
            await s.execute(
                sqlite_insert(SystemSetting)
                .values(key="migration_v7_name_clock", value="1")
                .on_conflict_do_update(index_elements=["key"], set_={"value": "1"})
            )

        # ۷) مهاجرت یک‌باره‌ی Phase 9 (بازی‌های inline در همه‌ی سطوح + بازتنظیم اقتصاد سکه)
        migrated_v9 = await s.scalar(
            select(SystemSetting.value).where(
                SystemSetting.key == "migration_v9_games_and_economy"
            )
        )
        if migrated_v9 != "1":
            await s.execute(
                sqlite_insert(GlobalFeatureFlag)
                .values(feature_key="inline_games", enabled=True)
                .on_conflict_do_nothing(index_elements=["feature_key"])
            )

            tiers_v9 = list(
                (await s.execute(select(LoyaltyTier).order_by(LoyaltyTier.sort_order.asc())))
                .scalars()
                .all()
            )
            rebalance_by_order = _V9_TIERS_BY_ORDER
            should_scale_tiers = len(tiers_v9) >= 2 and int(tiers_v9[1].min_points) <= 200

            for idx, tr in enumerate(tiers_v9):
                feats = _parse_tier_features(tr.features_json)
                if int(tr.sort_order) >= 1 and not feats.get("inline_games"):
                    feats["inline_games"] = True
                    tr.features_json = json.dumps(feats, sort_keys=True, ensure_ascii=False)

                if should_scale_tiers:
                    so = int(tr.sort_order)
                    if so == 1:
                        tr.min_points = 0
                    else:
                        target_mp = rebalance_by_order.get(so, int(tiers_v9[idx - 1].min_points) + 900)
                        prev_mp = int(tiers_v9[idx - 1].min_points) if idx > 0 else 0
                        tr.min_points = max(target_mp, prev_mp + 1)

            # مهاجرت نرخ‌های قدیمی سیستم وفاداری به مقیاس سکه
            rules_rows = list(
                (await s.execute(
                    select(SystemSetting).where(
                        SystemSetting.key.in_([
                            "points_per_month",
                            "streak_bonus_points",
                            "referral_points",
                            "daily_message_points",
                            "command_usage_points",
                        ])
                    )
                )).scalars().all()
            )
            for row_s in rules_rows:
                try:
                    cur_v = int(row_s.value)
                except (TypeError, ValueError):
                    continue
                if row_s.key == "points_per_month" and cur_v == 10:
                    row_s.value = "150"
                elif row_s.key == "streak_bonus_points" and cur_v == 5:
                    row_s.value = "75"
                elif row_s.key == "referral_points" and cur_v <= 50:
                    row_s.value = "300"
                elif row_s.key == "daily_message_points" and cur_v <= 2:
                    row_s.value = "10"
                elif row_s.key == "command_usage_points" and cur_v <= 2:
                    row_s.value = "5"

            await s.execute(
                sqlite_insert(SystemSetting)
                .values(key="migration_v9_games_and_economy", value="1")
                .on_conflict_do_update(index_elements=["key"], set_={"value": "1"})
            )

        # ۸) مهاجرت یک‌باره‌ی Phase 10 (ستون‌های پروفایل کاربری + backfill شناسه عمومی + ایندکس یکتا)
        migrated_v10 = await s.scalar(
            select(SystemSetting.value).where(
                SystemSetting.key == "migration_v10_user_profile"
            )
        )
        if migrated_v10 != "1":
            await s.execute(
                sa_text("UPDATE users SET gender_changes_used = 0 WHERE gender_changes_used IS NULL")
            )
            await s.execute(
                sa_text("UPDATE users SET profile_bonus_claimed = 0 WHERE profile_bonus_claimed IS NULL")
            )
            existing_pids_res = await s.execute(
                select(User.public_id).where(User.public_id.is_not(None), User.public_id != "")
            )
            used_pids = {str(r[0]) for r in existing_pids_res.all() if r[0]}
            missing_users = list(
                (
                    await s.execute(
                        select(User).where(or_(User.public_id.is_(None), User.public_id == ""))
                    )
                )
                .scalars()
                .all()
            )
            for mu in missing_users:
                cand = _next_public_id_candidate(used_pids)
                used_pids.add(cand)
                mu.public_id = cand
            await s.flush()
            await s.execute(
                sa_text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_public_id ON users(public_id)")
            )
            await s.execute(
                sqlite_insert(SystemSetting)
                .values(key="migration_v10_user_profile", value="1")
                .on_conflict_do_update(index_elements=["key"], set_={"value": "1"})
            )

        # ۹) مهاجرت یک‌باره‌ی Phase 10.5 (دعوت دوطرفه تکمیل پروفایل و سقف ماهانه)
        migrated_v10_5 = await s.scalar(
            select(SystemSetting.value).where(
                SystemSetting.key == "migration_v10_5_referral_dual"
            )
        )
        if migrated_v10_5 != "1":
            await s.execute(
                sa_text(
                    "UPDATE users SET referral_profile_rewarded = 0 "
                    "WHERE referral_profile_rewarded IS NULL"
                )
            )
            await s.execute(
                sa_text(
                    "UPDATE users SET referral_profile_month_count = 0 "
                    "WHERE referral_profile_month_count IS NULL"
                )
            )
            await s.execute(
                sqlite_insert(SystemSetting)
                .values(key="migration_v10_5_referral_dual", value="1")
                .on_conflict_do_update(index_elements=["key"], set_={"value": "1"})
            )

        # ۱۰) مهاجرت یک‌باره‌ی Phase 13 (جدول و ایندکس‌های یادآور هوشمند)
        migrated_v13 = await s.scalar(
            select(SystemSetting.value).where(
                SystemSetting.key == "migration_v13_reminders"
            )
        )
        if migrated_v13 != "1":
            await s.execute(
                sa_text(
                    "CREATE INDEX IF NOT EXISTS idx_reminders_status_next_fire "
                    "ON reminders(status, next_fire_at_utc)"
                )
            )
            await s.execute(
                sa_text(
                    "CREATE INDEX IF NOT EXISTS idx_reminders_user_status "
                    "ON reminders(user_id, status)"
                )
            )
            await s.execute(
                sa_text("UPDATE reminders SET pre_alert_sent = 0 WHERE pre_alert_sent IS NULL")
            )
            await s.execute(
                sqlite_insert(SystemSetting)
                .values(key="migration_v13_reminders", value="1")
                .on_conflict_do_update(index_elements=["key"], set_={"value": "1"})
            )

        # ۱۰.۵) backfill شناسه اختصاصی هر کاربر (`reminders.local_id`) برای ردیف‌های NULL قدیمی
        null_rems = (
            await s.execute(
                select(Reminder.id, Reminder.user_id)
                .where(Reminder.local_id.is_(None))
                .order_by(Reminder.user_id.asc(), Reminder.id.asc())
            )
        ).all()
        if null_rems:
            affected_uids = sorted({int(uid) for _rid, uid in null_rems})
            max_rows = (
                await s.execute(
                    select(
                        Reminder.user_id,
                        func.coalesce(func.max(Reminder.local_id), 0),
                    )
                    .where(Reminder.user_id.in_(affected_uids))
                    .group_by(Reminder.user_id)
                )
            ).all()
            next_map: dict[int, int] = {int(uid): int(mx or 0) for uid, mx in max_rows}
            for rid, uid in null_rems:
                u_key = int(uid)
                val = next_map.get(u_key, 0) + 1
                next_map[u_key] = val
                await s.execute(
                    update(Reminder)
                    .where(Reminder.id == int(rid), Reminder.local_id.is_(None))
                    .values(local_id=val)
                )

        # ۱۱) مهاجرت یک‌باره‌ی Phase 14A (صف ارسال خودکار ادمین و تنظیمات زمان‌بندی)
        migrated_v14 = await s.scalar(
            select(SystemSetting.value).where(
                SystemSetting.key == "migration_v14_content_pool"
            )
        )
        if migrated_v14 != "1":
            await s.execute(
                sa_text(
                    "CREATE INDEX IF NOT EXISTS idx_cp_items_status_id "
                    "ON content_pool_items(status, id)"
                )
            )
            await s.execute(
                sqlite_insert(ContentPoolConfig)
                .values(
                    id=1,
                    enabled=False,
                    schedule_mode="fixed",
                    interval_hours=24,
                    random_min_hours=12,
                    random_max_hours=36,
                    quiet_start_hour=23,
                    quiet_end_hour=9,
                    daily_cap=1,
                    default_segment="all",
                    next_send_at_utc=None,
                    updated_at_utc=utcnow(),
                )
                .on_conflict_do_nothing(index_elements=["id"])
            )
            await s.execute(
                sqlite_insert(SystemSetting)
                .values(key="migration_v14_content_pool", value="1")
                .on_conflict_do_update(index_elements=["key"], set_={"value": "1"})
            )

        # ۱۲) مهاجرت یک‌باره‌ی Phase 16A (ایندکس‌های جزئی شرط‌بندی و بازتنظیم هزینه سطوح)
        migrated_v16 = await s.scalar(
            select(SystemSetting.value).where(
                SystemSetting.key == "migration_v16_betting_escrow"
            )
        )
        if migrated_v16 != "1":
            await s.execute(
                sa_text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_active_pve_per_user "
                    "ON betting_sessions(host_user_id) "
                    "WHERE mode = 'pve' AND status = 'active'"
                )
            )
            await s.execute(
                sa_text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_open_pvp_lobby_per_host "
                    "ON betting_sessions(host_user_id) "
                    "WHERE mode = 'pvp' AND status = 'lobby'"
                )
            )
            v16_by_order = {so: mp for _, _, so, mp, _ in DEFAULT_LOYALTY_TIERS}
            tiers_v16 = list(
                (await s.execute(select(LoyaltyTier).order_by(LoyaltyTier.sort_order.asc())))
                .scalars()
                .all()
            )
            for tr in tiers_v16:
                so = int(tr.sort_order)
                target_mp = v16_by_order.get(so)
                if target_mp is None:
                    continue
                if so == 1:
                    tr.min_points = 0
                else:
                    tr.min_points = max(int(tr.min_points or 0), target_mp)
            await s.execute(
                sqlite_insert(SystemSetting)
                .values(key="migration_v16_betting_escrow", value="1")
                .on_conflict_do_update(index_elements=["key"], set_={"value": "1"})
            )

        # ۱۳) مهاجرت یک‌باره‌ی Phase 18A (قفل سکه‌ای ۱۰ قابلیت پیش‌فرض بدون دست‌زدن به قیمت‌های سفارشی و AI)
        migrated_v18a = await s.scalar(
            select(SystemSetting.value).where(
                SystemSetting.key == "migration_v18a_economy_and_locks"
            )
        )
        if migrated_v18a != "1":
            for fkey, lock_cost in DEFAULT_FEATURE_POINT_LOCKS.items():
                await s.execute(
                    update(GlobalFeatureFlag)
                    .where(
                        GlobalFeatureFlag.feature_key == fkey,
                        GlobalFeatureFlag.is_point_locked.is_(False),
                        GlobalFeatureFlag.unlock_point_cost == 0,
                    )
                    .values(
                        is_point_locked=True,
                        unlock_point_cost=int(lock_cost),
                    )
                )
            await s.execute(
                sqlite_insert(SystemSetting)
                .values(key="migration_v18a_economy_and_locks", value="1")
                .on_conflict_do_update(index_elements=["key"], set_={"value": "1"})
            )

        # ۱۴) مهاجرت یک‌باره‌ی Phase 18B-1 (ساخت ایندکس ماموریت‌ها و بک‌فیل یک‌باره‌ی دستاوردهای تاریخی)
        migrated_v18b = await s.scalar(
            select(SystemSetting.value).where(
                SystemSetting.key == "migration_v18b_missions"
            )
        )
        if migrated_v18b != "1":
            await s.execute(
                sa_text(
                    "CREATE INDEX IF NOT EXISTS idx_user_missions_user_period "
                    "ON user_missions(user_id, period_key)"
                )
            )
            now_v18b = utcnow()

            async def _backfill_ms(uid: int, mkey: str, prog: int, targ: int) -> None:
                await s.execute(
                    sqlite_insert(UserMissionProgress)
                    .values(
                        user_id=int(uid),
                        mission_key=mkey,
                        period_key="once",
                        progress=min(int(targ), max(0, int(prog))),
                        target=int(targ),
                        coins_awarded=0,
                        bonus_cap_awarded=0,
                        claimed_at_utc=None,
                        updated_at_utc=now_v18b,
                    )
                    .on_conflict_do_nothing(
                        index_elements=["user_id", "mission_key", "period_key"]
                    )
                )

            gs_rows = (
                await s.execute(
                    select(
                        UserGameStat.user_id,
                        func.coalesce(func.sum(UserGameStat.plays_count), 0),
                        func.coalesce(func.sum(UserGameStat.wins_count), 0),
                    )
                    .where(UserGameStat.user_id.in_(select(User.id)))
                    .group_by(UserGameStat.user_id)
                )
            ).all()
            for g_uid, plays_sum, wins_sum in gs_rows:
                p_cnt = int(plays_sum or 0)
                w_cnt = int(wins_sum or 0)
                if p_cnt > 0:
                    await _backfill_ms(int(g_uid), "ms_first_game", 1, 1)
                    await _backfill_ms(int(g_uid), "ms_ten_games", min(10, p_cnt), 10)
                if w_cnt > 0:
                    await _backfill_ms(int(g_uid), "ms_five_wins", min(5, w_cnt), 5)

            shop_feat_uids = {
                int(r[0])
                for r in (
                    await s.execute(
                        select(distinct(UserPurchasedFeature.user_id)).where(
                            UserPurchasedFeature.user_id.in_(select(User.id))
                        )
                    )
                ).all()
                if r[0] is not None
            }
            shop_tok_uids = {
                int(r[0])
                for r in (
                    await s.execute(
                        select(User.id).where(
                            func.coalesce(User.ai_token_shop_count, 0) > 0
                        )
                    )
                ).all()
                if r[0] is not None
            }
            for s_uid in sorted(shop_feat_uids | shop_tok_uids):
                await _backfill_ms(s_uid, "ms_first_shop", 1, 1)

            rem_uids = [
                int(r[0])
                for r in (
                    await s.execute(
                        select(distinct(Reminder.user_id)).where(
                            Reminder.user_id.in_(select(User.id))
                        )
                    )
                ).all()
                if r[0] is not None
            ]
            for r_uid in rem_uids:
                await _backfill_ms(r_uid, "ms_first_reminder", 1, 1)

            ref_uids = [
                int(r[0])
                for r in (
                    await s.execute(
                        select(distinct(User.referred_by_user_id)).where(
                            User.referred_by_user_id.is_not(None),
                            User.referred_by_user_id.in_(select(User.id)),
                            or_(
                                User.referral_profile_rewarded.is_(True),
                                User.referral_rewarded.is_(True),
                            ),
                        )
                    )
                ).all()
                if r[0] is not None
            ]
            for rf_uid in ref_uids:
                await _backfill_ms(rf_uid, "ms_first_referral", 1, 1)

            await s.execute(
                sqlite_insert(SystemSetting)
                .values(key="migration_v18b_missions", value="1")
                .on_conflict_do_update(index_elements=["key"], set_={"value": "1"})
            )

        # ۱۵) مهاجرت یک‌باره‌ی Phase 19C-2 (قابلیت سکوت کاربر: قفل سکه‌ای ۴۵۰ در سطح ۲ به بالا)
        migrated_v10_mute = await s.scalar(
            select(SystemSetting.value).where(
                SystemSetting.key == "migration_v10_mute_user"
            )
        )
        if migrated_v10_mute != "1":
            mute_cost = int(DEFAULT_FEATURE_POINT_LOCKS.get("mute_user", 450))
            await s.execute(
                sqlite_insert(GlobalFeatureFlag)
                .values(
                    feature_key="mute_user",
                    enabled=True,
                    is_point_locked=True,
                    unlock_point_cost=mute_cost,
                )
                .on_conflict_do_nothing(index_elements=["feature_key"])
            )
            tiers_mute = list(
                (await s.execute(select(LoyaltyTier).order_by(LoyaltyTier.sort_order.asc())))
                .scalars()
                .all()
            )
            for tr in tiers_mute:
                feats = _parse_tier_features(tr.features_json)
                if "mute_user" not in feats:
                    feats["mute_user"] = int(tr.sort_order) >= 2
                    tr.features_json = json.dumps(feats, sort_keys=True, ensure_ascii=False)
            await s.execute(
                sqlite_insert(SystemSetting)
                .values(key="migration_v10_mute_user", value="1")
                .on_conflict_do_update(index_elements=["key"], set_={"value": "1"})
            )

        # ۱۶) مهاجرت یک‌باره‌ی Phase 23 (قابلیت پیام ناشناس .ناشناس: قفل سکه‌ای ۳۵۰ در سطح ۲ به بالا)
        migrated_v11_whisper = await s.scalar(
            select(SystemSetting.value).where(
                SystemSetting.key == "migration_v11_whisper"
            )
        )
        if migrated_v11_whisper != "1":
            whisper_cost = int(DEFAULT_FEATURE_POINT_LOCKS.get("whisper", 350))
            await s.execute(
                sqlite_insert(GlobalFeatureFlag)
                .values(
                    feature_key="whisper",
                    enabled=True,
                    is_point_locked=True,
                    unlock_point_cost=whisper_cost,
                )
                .on_conflict_do_nothing(index_elements=["feature_key"])
            )
            tiers_wh = list(
                (await s.execute(select(LoyaltyTier).order_by(LoyaltyTier.sort_order.asc())))
                .scalars()
                .all()
            )
            for tr in tiers_wh:
                feats = _parse_tier_features(tr.features_json)
                if "whisper" not in feats:
                    feats["whisper"] = int(tr.sort_order) >= 2
                    tr.features_json = json.dumps(feats, sort_keys=True, ensure_ascii=False)
            await s.execute(
                sqlite_insert(SystemSetting)
                .values(key="migration_v11_whisper", value="1")
                .on_conflict_do_update(index_elements=["key"], set_={"value": "1"})
            )

        # ۱۷) مهاجرت یک‌باره‌ی Phase 25 (قابلیت جوینر خودکار .جوینر: قفل سکه‌ای ۴۵۰ در سطح ۲ به بالا)
        migrated_v12_joiner = await s.scalar(
            select(SystemSetting.value).where(
                SystemSetting.key == "migration_v12_joiner"
            )
        )
        if migrated_v12_joiner != "1":
            joiner_cost = int(DEFAULT_FEATURE_POINT_LOCKS.get("joiner", 450))
            await s.execute(
                sqlite_insert(GlobalFeatureFlag)
                .values(
                    feature_key="joiner",
                    enabled=True,
                    is_point_locked=True,
                    unlock_point_cost=joiner_cost,
                )
                .on_conflict_do_nothing(index_elements=["feature_key"])
            )
            tiers_jn = list(
                (await s.execute(select(LoyaltyTier).order_by(LoyaltyTier.sort_order.asc())))
                .scalars()
                .all()
            )
            for tr in tiers_jn:
                feats = _parse_tier_features(tr.features_json)
                if "joiner" not in feats:
                    feats["joiner"] = int(tr.sort_order) >= 2
                    tr.features_json = json.dumps(feats, sort_keys=True, ensure_ascii=False)
            await s.execute(
                sqlite_insert(SystemSetting)
                .values(key="migration_v12_joiner", value="1")
                .on_conflict_do_update(index_elements=["key"], set_={"value": "1"})
            )


async def close_db() -> None:
    """Dispose SQLAlchemy engine cleanly."""
    global _engine, _session_factory, _FREE_GAMES_WITHOUT_SESSION_CACHE
    _FREE_GAMES_WITHOUT_SESSION_CACHE = None
    if _engine is not None:
        await _engine.dispose()
        _engine = None
        _session_factory = None
        _notify_entitlement_change(None)
        logger.info("Database closed")


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    if _session_factory is None:
        raise RuntimeError("Database not initialized")
    return _session_factory


def get_engine() -> AsyncEngine:
    if _engine is None:
        raise RuntimeError("Database not initialized")
    return _engine


@asynccontextmanager
async def _session():
    factory = get_session_factory()
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


# ═══════ Users ═══════


_PUBLIC_ID_RNG = secrets.SystemRandom()


def _next_public_id_candidate(existing: set[str] | None = None) -> str:
    taken = existing or set()
    for _ in range(32):
        cand = f"U{_PUBLIC_ID_RNG.randint(100000, 999999)}"
        if cand not in taken:
            return cand
    while True:
        cand = f"U{secrets.token_hex(4).upper()}"
        if cand not in taken:
            return cand


async def _generate_unique_public_id(s: AsyncSession) -> str:
    for _ in range(32):
        cand = f"U{_PUBLIC_ID_RNG.randint(100000, 999999)}"
        hit = await s.scalar(select(User.id).where(User.public_id == cand).limit(1))
        if hit is None:
            return cand
    while True:
        cand = f"U{secrets.token_hex(4).upper()}"
        hit = await s.scalar(select(User.id).where(User.public_id == cand).limit(1))
        if hit is None:
            return cand


def _user_to_dict(obj) -> dict | None:
    d = row_to_dict(obj)
    if d is None:
        return None
    d["has_seen_onboarding"] = bool(d.get("has_seen_onboarding", False))
    d["trial_used"] = bool(d.get("trial_used", False))
    d["referral_rewarded"] = bool(d.get("referral_rewarded", False))
    d["referral_profile_rewarded"] = bool(d.get("referral_profile_rewarded", False))
    d["referral_profile_month_count"] = int(d.get("referral_profile_month_count") or 0)
    d["profile_bonus_claimed"] = bool(d.get("profile_bonus_claimed", False))
    d["gender_changes_used"] = int(d.get("gender_changes_used") or 0)
    return d


async def create_user(
    telegram_id: int, first_name: str = "", username: str = ""
) -> dict:
    now = utcnow()
    default_ai = bool(ADMIN_TELEGRAM_ID and int(telegram_id) == int(ADMIN_TELEGRAM_ID))
    async with _session() as s:
        pub_id = await _generate_unique_public_id(s)
        stmt = (
            sqlite_insert(User)
            .values(
                telegram_id=telegram_id,
                first_name=first_name,
                username=username,
                has_ai_access=default_ai,
                has_ai_prompt_access=default_ai,
                public_id=pub_id,
                created_at=now,
                last_seen_at=now,
            )
            .on_conflict_do_update(
                index_elements=["telegram_id"],
                set_={
                    "first_name": first_name,
                    "username": username,
                    "last_seen_at": now,
                },
            )
            .returning(User)
        )
        res = await s.execute(stmt)
        user_obj = res.scalar_one()
        if not user_obj.public_id:
            user_obj.public_id = pub_id
            await s.flush()
        return _user_to_dict(user_obj)


ALLOWED_PROFILE_FIELDS: frozenset[str] = frozenset(
    {"nickname", "age", "province", "bio", "photo_file_id"}
)


async def update_user_profile(user_id: int, **fields) -> dict | None:
    """به‌روزرسانی ایمن فیلدهای مجاز پروفایل کاربری با allowlist سخت‌گیرانه (بر اساس users.id)."""
    if not fields:
        return await get_user_by_db_id(int(user_id))
    bad_keys = set(fields.keys()) - ALLOWED_PROFILE_FIELDS
    if bad_keys:
        raise ValueError(f"Disallowed profile fields: {sorted(bad_keys)}")
    async with _session() as s:
        res = await s.execute(
            update(User)
            .where(User.id == int(user_id))
            .values(**fields)
            .returning(User)
        )
        return _user_to_dict(res.scalar_one_or_none())


async def get_user_by_public_id(public_id: str) -> dict | None:
    norm = (public_id or "").strip().upper()
    if not norm:
        return None
    async with _session() as s:
        res = await s.execute(select(User).where(User.public_id == norm))
        return _user_to_dict(res.scalar_one_or_none())


_REF_PUBLIC_TOKEN_RE = re.compile(r"^[Uu]\d{6}$")
_REF_LEGACY_TOKEN_RE = re.compile(r"^[1-9]\d{0,9}$")


async def resolve_referrer_id_from_arg(arg: str | None) -> int | None:
    """تبدیل توکن لینک دعوت (`Uxxxxxx`/`uxxxxxx` یا شناسه عددی قدیمی) به `users.id`."""
    raw = str(arg or "").strip()
    if raw.startswith("ref_"):
        raw = raw[4:]
    if _REF_PUBLIC_TOKEN_RE.match(raw):
        ref_user = await get_user_by_public_id(raw.upper())
        return int(ref_user["id"]) if ref_user else None
    if _REF_LEGACY_TOKEN_RE.match(raw):
        return int(raw)
    return None


async def get_referral_stats(db_user_id: int, month_key: str) -> dict:
    """آمار تجمیعی دعوت (کل، تکمیل‌پروفایل، خریدار و سهمیه ماهانه) با یک کوئری ایندکس‌شده."""
    uid = int(db_user_id)
    async with _session() as s:
        row = (
            await s.execute(
                sa_text(
                    "SELECT "
                    "COALESCE(u.referral_count, 0), "
                    "u.referral_profile_month, "
                    "COALESCE(u.referral_profile_month_count, 0), "
                    "COUNT(i.id), "
                    "COALESCE(SUM(CASE WHEN COALESCE(i.referral_profile_rewarded, 0) = 1 THEN 1 ELSE 0 END), 0), "
                    "COALESCE(SUM(CASE WHEN COALESCE(i.referral_rewarded, 0) = 1 THEN 1 ELSE 0 END), 0) "
                    "FROM users AS u "
                    "LEFT JOIN users AS i ON i.referred_by_user_id = u.id "
                    "WHERE u.id = :uid "
                    "GROUP BY u.id"
                ),
                {"uid": uid},
            )
        ).first()
    if row is None:
        return {
            "total_invited": 0,
            "profile_completed_count": 0,
            "paid_converted_count": 0,
            "monthly_profile_used": 0,
        }
    paid_cnt = max(int(row[0] or 0), int(row[5] or 0))
    monthly_used = int(row[2] or 0) if str(row[1] or "") == str(month_key) else 0
    return {
        "total_invited": int(row[3] or 0),
        "profile_completed_count": int(row[4] or 0),
        "paid_converted_count": paid_cnt,
        "monthly_profile_used": monthly_used,
    }


async def get_user_gender(telegram_id: int) -> str | None:
    async with _session() as s:
        val = await s.scalar(
            select(User.gender).where(User.telegram_id == int(telegram_id))
        )
        return val if val in ("male", "female") else None


async def get_user_genders(
    telegram_ids: list[int] | set[int] | tuple[int, ...],
) -> dict[int, str | None]:
    clean_ids = list({int(x) for x in telegram_ids if x is not None})
    if not clean_ids:
        return {}
    async with _session() as s:
        rows = (
            await s.execute(
                select(User.telegram_id, User.gender).where(User.telegram_id.in_(clean_ids))
            )
        ).all()
    return {
        int(tg): (g if g in ("male", "female") else None)
        for tg, g in rows
    }


async def get_user(telegram_id: int) -> dict | None:
    async with _session() as s:
        res = await s.execute(select(User).where(User.telegram_id == telegram_id))
        return _user_to_dict(res.scalar_one_or_none())


_USER_COLUMNS = {
    "first_name", "username", "plan", "plan_expires_at",
    "is_active", "is_banned", "has_ai_access", "has_ai_prompt_access",
    "language", "last_seen_at", "phone_hash",
    "tier_slug", "loyalty_points", "activity_points_total",
    "activity_points_today", "activity_points_day", "loyalty_months",
    "renewal_streak", "referral_count", "last_renewal_at",
    "ai_tokens", "activity_tokens_today", "activity_tokens_day",
    "highest_rewarded_tier_order", "has_seen_onboarding",
    "trial_used", "referred_by_user_id", "referral_rewarded",
    "referral_profile_rewarded", "referral_profile_month",
    "referral_profile_month_count", "profile_bonus_claimed",
    "antidelete_pv_notify",
}

_ENTITLEMENT_USER_FIELDS = {
    "tier_slug", "is_banned", "has_ai_access", "has_ai_prompt_access",
}


async def update_user(telegram_id: int, **kwargs) -> None:
    if not kwargs:
        return
    values = {k: v for k, v in kwargs.items() if k in _USER_COLUMNS}
    if not values:
        return
    affected_uid: int | None = None
    async with _session() as s:
        res = await s.execute(
            update(User)
            .where(User.telegram_id == telegram_id)
            .values(**values)
            .returning(User.id)
        )
        affected_uid = res.scalar_one_or_none()
    if affected_uid is not None and any(k in _ENTITLEMENT_USER_FIELDS for k in values):
        _notify_entitlement_change(affected_uid)


async def delete_user_by_telegram_id(telegram_id: int) -> None:
    """Remove a user row cleanly by Telegram ID (primarily for test cleanup)."""
    async with _session() as s:
        await s.execute(delete(User).where(User.telegram_id == telegram_id))


async def get_all_active_users() -> list[dict]:
    async with _session() as s:
        res = await s.execute(
            select(User).where(User.is_active.is_(True), User.is_banned.is_(False))
        )
        return [row_to_dict(u) for u in res.scalars().all()]


async def get_all_users(limit: int = 500) -> list[dict]:
    """لیست همه کاربران برای پنل مدیریت مشتریان"""
    async with _session() as s:
        res = await s.execute(
            select(User).order_by(User.created_at.desc()).limit(limit)
        )
        return [row_to_dict(u) for u in res.scalars().all()]


async def get_user_by_db_id(user_id: int) -> dict | None:
    async with _session() as s:
        res = await s.execute(select(User).where(User.id == user_id))
        return _user_to_dict(res.scalar_one_or_none())


async def get_user_by_id(user_id: int) -> dict | None:
    """دریافت اطلاعات کاربر با کلید اصلی دیتابیس (users.id)."""
    return await get_user_by_db_id(user_id)


async def set_user_onboarding_seen(user_id: int, seen: bool = True) -> None:
    """به‌روزرسانی وضعیت مشاهده راهنمای شروع با کلید اصلی users.id."""
    async with _session() as s:
        await s.execute(
            update(User)
            .where(User.id == int(user_id))
            .values(has_seen_onboarding=bool(seen))
        )


async def has_any_session(user_id: int) -> bool:
    """بررسی وجود هرگونه سشن ثبت‌شده برای کاربر (بر اساس users.id)."""
    async with _session() as s:
        sid = await s.scalar(
            select(AccountSession.id)
            .where(AccountSession.user_id == int(user_id))
            .limit(1)
        )
        return sid is not None


async def claim_renewal_notice(user_id: int, expires_at_utc: datetime) -> bool:
    """ثبت اتمیک هشدار تمدید برای تاریخ انقضای فعلی (حداکثر یک بار در هر چرخه)."""
    uid = int(user_id)
    exp = _cp_as_utc(expires_at_utc)
    async with _session() as s:
        prev = await s.scalar(
            select(User.renewal_notified_expiry_utc).where(User.id == uid)
        )
        if prev is not None:
            prev_u = _cp_as_utc(prev)
            if abs((exp - prev_u).total_seconds()) <= 1.0:
                return False
            cond = User.renewal_notified_expiry_utc == prev
        else:
            # Verify user row exists before claiming
            exists = await s.scalar(select(User.id).where(User.id == uid).limit(1))
            if exists is None:
                return False
            cond = User.renewal_notified_expiry_utc.is_(None)

        res = await s.execute(
            update(User)
            .where(User.id == uid, cond)
            .values(renewal_notified_expiry_utc=exp)
        )
        return (res.rowcount or 0) == 1


async def count_users() -> dict:
    """آمار کلی برای پنل مدیریت"""
    now = utcnow()
    async with _session() as s:
        row = (
            await s.execute(
                select(
                    func.count(User.id).label("total"),
                    func.coalesce(
                        func.sum(case((User.is_banned.is_(True), 1), else_=0)), 0
                    ).label("banned"),
                    func.coalesce(
                        func.sum(
                            case(
                                (
                                    and_(User.plan != "free", User.plan_expires_at > now),
                                    1,
                                ),
                                else_=0,
                            )
                        ),
                        0,
                    ).label("premium"),
                )
            )
        ).one()
        sessions = await s.scalar(
            select(func.count(AccountSession.id)).where(
                AccountSession.status.in_(["active", "connected"])
            )
        )
        pending = await s.scalar(
            select(func.count(SubscriptionRequest.id)).where(
                SubscriptionRequest.status == "pending"
            )
        )
        return {
            "total": int(row.total or 0),
            "banned": int(row.banned or 0),
            "premium": int(row.premium or 0),
            "sessions": int(sessions or 0),
            "pending": int(pending or 0),
        }


async def set_user_banned(telegram_id: int, banned: bool) -> None:
    affected_uid: int | None = None
    async with _session() as s:
        res = await s.execute(
            update(User)
            .where(User.telegram_id == telegram_id)
            .values(is_banned=banned)
            .returning(User.id)
        )
        affected_uid = res.scalar_one_or_none()
    if affected_uid is not None:
        _notify_entitlement_change(affected_uid)


async def _toggle_user_flag(
    user_id: int, attr: str, *, override_feature_key: str | None = None
) -> bool:
    """تغییر وضعیت یک فیلد بولی کاربر بر اساس شناسه دیتابیس و برگرداندن مقدار جدید."""
    found = False
    new_val = False
    async with _session() as s:
        res = await s.execute(select(User).where(User.id == user_id))
        user = res.scalar_one_or_none()
        if user is None:
            return False
        found = True
        new_val = not bool(getattr(user, attr))
        setattr(user, attr, new_val)
        if override_feature_key is not None:
            mode = "allow" if new_val else "deny"
            stmt = (
                sqlite_insert(UserFeatureOverride)
                .values(user_id=user_id, feature_key=override_feature_key, mode=mode)
                .on_conflict_do_update(
                    index_elements=["user_id", "feature_key"],
                    set_={"mode": mode},
                )
            )
            await s.execute(stmt)
        await s.flush()
    if found:
        _notify_entitlement_change(user_id)
    return new_val


async def toggle_user_antidelete_pv_notify(user_id: int) -> bool:
    """تغییر وضعیت اعلان پی‌وی ضدحذف برای یک کاربر (فقط پنل ادمین)."""
    return await _toggle_user_flag(int(user_id), "antidelete_pv_notify")


async def toggle_ai_access(user_id: int) -> bool:
    """تغییر وضعیت دسترسی AI کاربر بر اساس شناسه دیتابیس و همگام‌سازی override."""
    return await _toggle_user_flag(
        user_id, "has_ai_access", override_feature_key="ai_reply"
    )


async def toggle_ai_prompt_access(user_id: int) -> bool:
    """تغییر وضعیت دسترسی پرامپت مستقیم AI کاربر بر اساس شناسه دیتابیس و همگام‌سازی override."""
    return await _toggle_user_flag(
        user_id, "has_ai_prompt_access", override_feature_key="ai_prompt"
    )


async def set_user_plan(
    telegram_id: int,
    plan: str,
    expires_at=None,
) -> None:
    values: dict = {"plan": plan, "plan_expires_at": expires_at}
    if plan not in (None, "", "free"):
        values["trial_used"] = True
    async with _session() as s:
        await s.execute(
            update(User)
            .where(User.telegram_id == telegram_id)
            .values(**values)
        )


async def activate_free_trial(user_id: int, days: int = 7) -> dict:
    """فعالسازی اتمیک تست رایگان یک‌باره بر اساس users.id (فقط پس از اتصال موفق)."""
    if isinstance(days, bool) or int(days) <= 0:
        raise ValueError(f"days must be > 0, got {days!r}")
    now = utcnow()
    exp = now + timedelta(days=int(days))
    async with _session() as s:
        res = await s.execute(
            update(User)
            .where(
                User.id == int(user_id),
                User.trial_used.is_(False),
                or_(
                    User.plan.is_(None),
                    User.plan == "",
                    User.plan == "free",
                    User.plan_expires_at.is_(None),
                    User.plan_expires_at <= now,
                ),
            )
            .values(plan="trial", plan_expires_at=exp, trial_used=True)
            .returning(User.plan_expires_at)
        )
        new_exp = res.scalar_one_or_none()
        if new_exp is None:
            return {"activated": False}
        return {"activated": True, "plan_expires_at": new_exp}


async def bind_user_referrer(invitee_user_id: int, referrer_user_id: int) -> bool:
    """اتصال ضدتقلب معرف به کاربر کاملاً جدید (بر اساس users.id)."""
    uid = int(invitee_user_id)
    ref_id = int(referrer_user_id)
    if uid == ref_id or uid <= 0 or ref_id <= 0:
        return False
    async with _session() as s:
        ref_row = (
            await s.execute(
                select(User.id, User.is_banned, User.referred_by_user_id).where(
                    User.id == ref_id
                )
            )
        ).one_or_none()
        if (
            ref_row is None
            or bool(ref_row[1])
            or (ref_row[2] is not None and int(ref_row[2]) == uid)
        ):
            return False

        has_sess = await s.scalar(
            select(AccountSession.id).where(AccountSession.user_id == uid).limit(1)
        )
        if has_sess is not None:
            return False

        conditions = [
            User.id == uid,
            User.is_banned.is_(False),
            User.referred_by_user_id.is_(None),
            User.referral_rewarded.is_(False),
            User.has_seen_onboarding.is_(False),
            User.trial_used.is_(False),
            User.loyalty_points == 0,
            sa_text("COALESCE(profile_bonus_claimed, 0) = 0"),
            sa_text("COALESCE(referral_profile_rewarded, 0) = 0"),
            or_(User.plan.is_(None), User.plan == "", User.plan == "free"),
        ]
        if ADMIN_TELEGRAM_ID:
            conditions.append(User.telegram_id != int(ADMIN_TELEGRAM_ID))
        res = await s.execute(
            update(User)
            .where(*conditions)
            .values(referred_by_user_id=ref_id)
        )
        return res.rowcount == 1


# ═══════ Sessions ═══════


async def save_session(
    user_id: int,
    phone_hash: str,
    session_data_enc: str,
    api_id_enc: str,
    api_hash_enc: str,
) -> dict:
    async with _session() as s:
        await s.execute(
            delete(AccountSession).where(AccountSession.user_id == user_id)
        )
        obj = AccountSession(
            user_id=user_id,
            phone_hash=phone_hash,
            session_data_enc=session_data_enc,
            api_id_enc=api_id_enc,
            api_hash_enc=api_hash_enc,
            status="active",
        )
        s.add(obj)
        await s.flush()
        return row_to_dict(obj) or {}


async def get_session(user_id: int) -> dict | None:
    async with _session() as s:
        res = await s.execute(
            select(AccountSession).where(AccountSession.user_id == user_id)
        )
        return row_to_dict(res.scalar_one_or_none())


async def update_session_status(
    user_id: int, status: str, error_msg: str | None = None
) -> None:
    values: dict = {
        "status": status,
        "error_message": error_msg,
        "is_connected": status == "connected",
    }
    if status == "connected":
        values["last_connected_at"] = utcnow()
    async with _session() as s:
        await s.execute(
            update(AccountSession)
            .where(AccountSession.user_id == user_id)
            .values(**values)
        )


async def delete_session(user_id: int) -> None:
    async with _session() as s:
        await s.execute(
            delete(AccountSession).where(AccountSession.user_id == user_id)
        )


async def get_all_active_sessions() -> list[dict]:
    async with _session() as s:
        res = await s.execute(
            select(
                AccountSession,
                User.telegram_id,
                User.plan,
                User.plan_expires_at,
                User.is_banned,
                User.is_active,
            )
            .join(User, AccountSession.user_id == User.id)
            .where(AccountSession.status.in_(["active", "connected"]))
        )
        out = []
        for sess, tg_id, plan, exp, banned, active in res.all():
            d = row_to_dict(sess)
            d.update(
                {
                    "telegram_id": tg_id,
                    "plan": plan,
                    "plan_expires_at": exp,
                    "is_banned": banned,
                    "is_active": active,
                }
            )
            out.append(d)
        return out


async def get_suspended_sessions() -> list[dict]:
    """session‌های معلق + وضعیت اشتراک صاحبشان (برای watchdog)"""
    async with _session() as s:
        res = await s.execute(
            select(
                AccountSession.user_id,
                AccountSession.error_message,
                User.telegram_id,
                User.plan,
                User.plan_expires_at,
                User.is_banned,
                User.is_active,
            )
            .join(User, AccountSession.user_id == User.id)
            .where(AccountSession.status == "suspended")
        )
        return [
            {
                "user_id": r.user_id,
                "error_message": r.error_message,
                "telegram_id": r.telegram_id,
                "plan": r.plan,
                "plan_expires_at": r.plan_expires_at,
                "is_banned": r.is_banned,
                "is_active": r.is_active,
            }
            for r in res.all()
        ]


async def get_users_by_db_ids(ids: list[int]) -> list[dict]:
    if not ids:
        return []
    async with _session() as s:
        res = await s.execute(select(User).where(User.id.in_(list(ids))))
        return [_user_to_dict(u) for u in res.scalars().all()]


# ═══════ Features ═══════


async def set_feature(
    user_id: int,
    feature_name: str,
    is_enabled: bool,
    config_json: dict | None = None,
) -> None:
    """
    روشن/خاموش کردن قابلیت + (اختیاری) ذخیره‌ی تنظیماتش.
    اگر config_json داده نشود، تنظیمات ذخیره‌شده دست‌نخورده می‌مانند.
    """
    now = utcnow()
    async with _session() as s:
        if config_json is None:
            stmt = (
                sqlite_insert(FeatureToggle)
                .values(
                    user_id=user_id,
                    feature_name=feature_name,
                    is_enabled=is_enabled,
                    config_json={},
                    updated_at=now,
                )
                .on_conflict_do_update(
                    index_elements=["user_id", "feature_name"],
                    set_={"is_enabled": is_enabled, "updated_at": now},
                )
            )
        else:
            stmt = (
                sqlite_insert(FeatureToggle)
                .values(
                    user_id=user_id,
                    feature_name=feature_name,
                    is_enabled=is_enabled,
                    config_json=config_json,
                    updated_at=now,
                )
                .on_conflict_do_update(
                    index_elements=["user_id", "feature_name"],
                    set_={
                        "is_enabled": is_enabled,
                        "config_json": config_json,
                        "updated_at": now,
                    },
                )
            )
        await s.execute(stmt)


async def get_features(user_id: int) -> list[dict]:
    async with _session() as s:
        res = await s.execute(
            select(FeatureToggle).where(FeatureToggle.user_id == user_id)
        )
        return [row_to_dict(f) for f in res.scalars().all()]


async def is_feature_enabled(user_id: int, feature_name: str) -> bool:
    async with _session() as s:
        val = await s.scalar(
            select(FeatureToggle.is_enabled).where(
                FeatureToggle.user_id == user_id,
                FeatureToggle.feature_name == feature_name,
            )
        )
        return bool(val)


async def get_feature_entry(user_id: int, feature_name: str) -> dict | None:
    """خواندن ردیف FeatureToggle یک قابلیت مشخص برای کاربر (یا None)."""
    async with _session() as s:
        obj = await s.scalar(
            select(FeatureToggle).where(
                FeatureToggle.user_id == user_id,
                FeatureToggle.feature_name == feature_name,
            )
        )
        return row_to_dict(obj)


async def update_feature_config(
    user_id: int,
    feature_name: str,
    patch: dict,
    *,
    is_enabled: bool | None = None,
) -> dict:
    """ادغام اتمیک `patch` درون `FeatureToggle.config_json` بدون از دست رفتن فیلدهای هم‌زمان."""
    now = utcnow()
    async with _session() as s:
        obj = await s.scalar(
            select(FeatureToggle).where(
                FeatureToggle.user_id == user_id,
                FeatureToggle.feature_name == feature_name,
            )
        )
        if obj is None:
            merged = dict(patch or {})
            enabled_val = bool(is_enabled) if is_enabled is not None else False
            obj = FeatureToggle(
                user_id=user_id,
                feature_name=feature_name,
                is_enabled=enabled_val,
                config_json=merged,
                updated_at=now,
            )
            s.add(obj)
            await s.flush()
            return row_to_dict(obj) or {}

        base_cfg = dict(obj.config_json) if isinstance(obj.config_json, dict) else {}
        base_cfg.update(patch or {})
        obj.config_json = base_cfg
        if is_enabled is not None:
            obj.is_enabled = bool(is_enabled)
        obj.updated_at = now
        await s.flush()
        return row_to_dict(obj) or {}


_GLOBAL_TRANS_FEATURE = "global_trans_engine"


async def get_translation_engine() -> str:
    """دریافت موتور ترجمه‌ی سراسری ('library' پیش‌فرض یا 'ai')."""
    if _session_factory is None or not ADMIN_TELEGRAM_ID:
        return "library"
    try:
        async with _session() as s:
            admin_id = await s.scalar(
                select(User.id).where(User.telegram_id == int(ADMIN_TELEGRAM_ID))
            )
            if not admin_id:
                return "library"
            cfg = await s.scalar(
                select(FeatureToggle.config_json).where(
                    FeatureToggle.user_id == admin_id,
                    FeatureToggle.feature_name == _GLOBAL_TRANS_FEATURE,
                )
            )
            if isinstance(cfg, dict) and cfg.get("engine") == "ai":
                return "ai"
            return "library"
    except Exception:
        return "library"


async def toggle_translation_engine() -> str:
    """تغییر موتور ترجمه‌ی سراسری بین 'library' و 'ai' و ذخیره در FeatureToggle."""
    current = await get_translation_engine()
    new_engine = "ai" if current != "ai" else "library"
    admin_user = await get_user(int(ADMIN_TELEGRAM_ID))
    if not admin_user:
        admin_user = await create_user(int(ADMIN_TELEGRAM_ID), "Admin")
    await set_feature(
        admin_user["id"],
        _GLOBAL_TRANS_FEATURE,
        is_enabled=(new_engine == "ai"),
        config_json={"engine": new_engine},
    )
    return new_engine


# ═══════ Storage Targets ═══════


async def set_storage_target(
    user_id: int,
    feature_name: str,
    target_type: str,
    target_id: int | None = None,
    target_title: str = "",
) -> None:
    if target_type == "saved" and not target_title:
        target_title = "Saved Messages"
    now = utcnow()
    async with _session() as s:
        stmt = (
            sqlite_insert(StorageTarget)
            .values(
                user_id=user_id,
                feature_name=feature_name,
                target_type=target_type,
                target_id=target_id,
                target_title=target_title,
                updated_at=now,
            )
            .on_conflict_do_update(
                index_elements=["user_id", "feature_name"],
                set_={
                    "target_type": target_type,
                    "target_id": target_id,
                    "target_title": target_title,
                    "updated_at": now,
                },
            )
        )
        await s.execute(stmt)


async def get_storage_target(user_id: int, feature_name: str) -> dict | None:
    async with _session() as s:
        res = await s.execute(
            select(StorageTarget).where(
                StorageTarget.user_id == user_id,
                StorageTarget.feature_name == feature_name,
            )
        )
        return row_to_dict(res.scalar_one_or_none())


# ═══════ Audit ═══════


async def audit_log(user_id: int | None, action: str, detail: str = "") -> None:
    async with _session() as s:
        s.add(AuditLog(user_id=user_id, action=action, detail=detail))


# ═══════ Channel Monitor Routes ═══════


async def set_channel_route(
    user_id: int,
    source_channel_id: int,
    source_title: str,
    dest_type: str,
    dest_id: int,
    dest_title: str = "",
    filter_type: str = "all",
) -> None:
    async with _session() as s:
        stmt = (
            sqlite_insert(ChannelMonitorRoute)
            .values(
                user_id=user_id,
                source_channel_id=source_channel_id,
                source_channel_title=source_title,
                destination_type=dest_type,
                destination_id=dest_id,
                destination_title=dest_title,
                filter_type=filter_type,
            )
            .on_conflict_do_update(
                index_elements=["user_id", "source_channel_id"],
                set_={
                    "destination_type": dest_type,
                    "destination_id": dest_id,
                    "destination_title": dest_title,
                    "filter_type": filter_type,
                    "source_channel_title": source_title,
                },
            )
        )
        await s.execute(stmt)


async def get_channel_routes(user_id: int) -> list[dict]:
    async with _session() as s:
        res = await s.execute(
            select(ChannelMonitorRoute).where(
                ChannelMonitorRoute.user_id == user_id,
                ChannelMonitorRoute.is_active.is_(True),
            )
        )
        return [row_to_dict(r) for r in res.scalars().all()]


async def delete_channel_route(user_id: int, source_channel_id: int) -> None:
    async with _session() as s:
        await s.execute(
            delete(ChannelMonitorRoute).where(
                ChannelMonitorRoute.user_id == user_id,
                ChannelMonitorRoute.source_channel_id == source_channel_id,
            )
        )


async def get_all_channel_routes(user_id: int) -> list[dict]:
    """همه مسیرها شامل غیرفعال‌ها"""
    async with _session() as s:
        res = await s.execute(
            select(ChannelMonitorRoute)
            .where(ChannelMonitorRoute.user_id == user_id)
            .order_by(ChannelMonitorRoute.created_at)
        )
        return [row_to_dict(r) for r in res.scalars().all()]


async def toggle_channel_route(user_id: int, source_channel_id: int) -> bool:
    """تغییر وضعیت فعال/غیرفعال — خروجی: وضعیت جدید"""
    async with _session() as s:
        res = await s.execute(
            update(ChannelMonitorRoute)
            .where(
                ChannelMonitorRoute.user_id == user_id,
                ChannelMonitorRoute.source_channel_id == source_channel_id,
            )
            .values(is_active=not_(ChannelMonitorRoute.is_active))
            .returning(ChannelMonitorRoute.is_active)
        )
        val = res.scalar_one_or_none()
        return bool(val) if val is not None else False


# ═══════ Banners ═══════


async def save_banner(user_id: int, chat_id: int, msg_id: int, interval: int) -> None:
    async with _session() as s:
        stmt = (
            sqlite_insert(Banner)
            .values(
                user_id=user_id,
                chat_id=chat_id,
                source_msg_id=msg_id,
                interval_seconds=interval,
                is_active=True,
            )
            .on_conflict_do_update(
                index_elements=["user_id", "chat_id", "source_msg_id"],
                set_={"interval_seconds": interval, "is_active": True},
            )
        )
        await s.execute(stmt)


async def get_banners_for_chat(user_id: int, chat_id: int) -> list[dict]:
    async with _session() as s:
        res = await s.execute(
            select(Banner).where(
                Banner.user_id == user_id,
                Banner.chat_id == chat_id,
                Banner.is_active.is_(True),
            )
        )
        return [row_to_dict(b) for b in res.scalars().all()]


async def get_all_banners(user_id: int) -> list[dict]:
    async with _session() as s:
        res = await s.execute(
            select(Banner).where(Banner.user_id == user_id, Banner.is_active.is_(True))
        )
        return [row_to_dict(b) for b in res.scalars().all()]


async def clear_banners(user_id: int, chat_id: int) -> None:
    async with _session() as s:
        await s.execute(
            delete(Banner).where(Banner.user_id == user_id, Banner.chat_id == chat_id)
        )


async def deactivate_banner(banner_id: int) -> None:
    """Disable a banner row when its source message is no longer accessible."""
    async with _session() as s:
        await s.execute(
            update(Banner).where(Banner.id == banner_id).values(is_active=False)
        )


# ═══════ Saved Messages Record ═══════


async def save_message_record(
    user_id: int,
    source_type: str,
    chat_id: int,
    chat_title: str,
    msg_id: int,
    text: str,
    media_type: str | None = None,
    media_path: str | None = None,
) -> bool:
    """
    ذخیره پیام با جلوگیری قطعی از تکراری‌ها.
    خروجی: True اگر رکورد جدید اضافه شد، False اگر تکراری بود.
    """
    now = utcnow()
    async with _session() as s:
        stmt = (
            sqlite_insert(SavedMessage)
            .values(
                user_id=user_id,
                source_type=source_type,
                source_chat_id=chat_id,
                source_chat_title=chat_title,
                source_msg_id=msg_id,
                original_text=text,
                media_type=media_type,
                media_path_enc=media_path or "",
                timestamp=now,
                created_at=now,
            )
            .on_conflict_do_nothing(
                index_elements=[
                    "user_id",
                    "source_type",
                    "source_chat_id",
                    "source_msg_id",
                ]
            )
            .returning(SavedMessage.id)
        )
        inserted_id = await s.scalar(stmt)
        return inserted_id is not None


# ═══════ Auto Response Rules ═══════


async def save_auto_response_rule(
    user_id: int,
    target_user_id: int,
    response_list: list,
    target_name: str | None = None,
) -> None:
    async with _session() as s:
        stmt = sqlite_insert(AutoResponseRule).values(
            user_id=user_id,
            target_user_id=target_user_id,
            response_list=response_list,
            trigger_value=target_name,
            is_active=True,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["user_id", "target_user_id"],
            set_={
                "response_list": stmt.excluded.response_list,
                "trigger_value": func.coalesce(
                    stmt.excluded.trigger_value, AutoResponseRule.trigger_value
                ),
                "is_active": True,
            },
        )
        await s.execute(stmt)


async def get_auto_response_rules(user_id: int) -> list[dict]:
    async with _session() as s:
        res = await s.execute(
            select(AutoResponseRule).where(
                AutoResponseRule.user_id == user_id,
                AutoResponseRule.is_active.is_(True),
            )
        )
        return [row_to_dict(r) for r in res.scalars().all()]


async def delete_auto_response_rule(user_id: int, target_user_id: int) -> None:
    async with _session() as s:
        await s.execute(
            delete(AutoResponseRule).where(
                AutoResponseRule.user_id == user_id,
                AutoResponseRule.target_user_id == target_user_id,
            )
        )


# ═══════ Subscription Requests ═══════


async def create_subscription_request(
    user_id: int,
    plan_key: str,
    plan_title: str,
    price: int,
    days: int,
    receipt_chat_id: int,
    receipt_msg_id: int,
    receipt_file_id: str | None = None,
) -> dict | None:
    """ثبت درخواست خرید اشتراک؛ اگر درخواست pending وجود دارد None برمی‌گرداند."""
    async with _session() as s:
        stmt = (
            sqlite_insert(SubscriptionRequest)
            .values(
                user_id=user_id,
                plan_key=plan_key,
                plan_title=plan_title,
                price=price,
                days=days,
                receipt_chat_id=receipt_chat_id,
                receipt_msg_id=receipt_msg_id,
                receipt_file_id=receipt_file_id,
                status="pending",
            )
            .on_conflict_do_nothing(
                index_elements=["user_id"],
                index_where=SubscriptionRequest.status == "pending",
            )
            .returning(SubscriptionRequest)
        )
        row = (await s.execute(stmt)).scalar_one_or_none()
        return row_to_dict(row)


async def get_subscription_request(req_id: int) -> dict | None:
    async with _session() as s:
        res = await s.execute(
            select(
                SubscriptionRequest,
                User.telegram_id,
                User.first_name,
                User.username,
                User.plan,
                User.plan_expires_at,
            )
            .join(User, SubscriptionRequest.user_id == User.id)
            .where(SubscriptionRequest.id == req_id)
        )
        row = res.one_or_none()
        if not row:
            return None
        req, tg_id, first_name, username, plan, exp = row
        d = row_to_dict(req)
        d.update(
            {
                "telegram_id": tg_id,
                "first_name": first_name,
                "username": username,
                "plan": plan,
                "plan_expires_at": exp,
            }
        )
        return d


async def get_pending_requests(limit: int = 20) -> list[dict]:
    async with _session() as s:
        res = await s.execute(
            select(
                SubscriptionRequest,
                User.telegram_id,
                User.first_name,
                User.username,
            )
            .join(User, SubscriptionRequest.user_id == User.id)
            .where(SubscriptionRequest.status == "pending")
            .order_by(SubscriptionRequest.created_at)
            .limit(limit)
        )
        out = []
        for req, tg_id, first_name, username in res.all():
            d = row_to_dict(req)
            d.update(
                {
                    "telegram_id": tg_id,
                    "first_name": first_name,
                    "username": username,
                }
            )
            out.append(d)
        return out


async def get_last_request(user_id: int) -> dict | None:
    async with _session() as s:
        res = await s.execute(
            select(SubscriptionRequest)
            .where(SubscriptionRequest.user_id == user_id)
            .order_by(SubscriptionRequest.created_at.desc())
            .limit(1)
        )
        return row_to_dict(res.scalar_one_or_none())


async def count_pending_requests() -> int:
    async with _session() as s:
        val = await s.scalar(
            select(func.count(SubscriptionRequest.id)).where(
                SubscriptionRequest.status == "pending"
            )
        )
        return int(val or 0)


async def set_request_message_id(req_id: int, admin_msg_id: int) -> None:
    async with _session() as s:
        await s.execute(
            update(SubscriptionRequest)
            .where(SubscriptionRequest.id == req_id)
            .values(admin_msg_id=admin_msg_id)
        )


async def resolve_subscription_request(
    req_id: int,
    status: str,
    reviewed_by: int,
    reject_reason: str | None = None,
) -> bool:
    async with _session() as s:
        res = await s.execute(
            update(SubscriptionRequest)
            .where(
                SubscriptionRequest.id == req_id,
                SubscriptionRequest.status == "pending",
            )
            .values(
                status=status,
                reviewed_by=reviewed_by,
                reject_reason=reject_reason,
                reviewed_at=utcnow(),
            )
            .returning(SubscriptionRequest.id)
        )
        return res.scalar_one_or_none() is not None


# ═══════ Forward Jobs ═══════


async def create_forward_job(
    user_id: int,
    src: dict,
    dst: dict,
    mode: str,
    attributed: bool,
    media_only: bool,
    limit_count: int,
    chat_id: int | None = None,
    message_id: int | None = None,
    cache_mode: bool = False,
    capture_media: bool = False,
    speed: str | None = None,
) -> dict | None:
    now = utcnow()
    async with _session() as s:
        stmt = (
            sqlite_insert(ForwardJob)
            .values(
                user_id=user_id,
                src_kind=src.get("kind"),
                src_id=src.get("id"),
                src_hash=src.get("hash"),
                src_name=src.get("name", ""),
                dst_kind=dst.get("kind"),
                dst_id=dst.get("id"),
                dst_hash=dst.get("hash"),
                dst_name=dst.get("name", ""),
                mode=mode,
                attributed=attributed,
                media_only=media_only,
                limit_count=limit_count,
                chat_id=chat_id,
                message_id=message_id,
                cache_mode=cache_mode,
                capture_media=capture_media,
                speed=speed or "balanced",
                phase="capture" if cache_mode else "send",
                status="running",
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing(
                index_elements=["user_id"],
                index_where=ForwardJob.status.in_(["running", "paused"]),
            )
            .returning(ForwardJob)
        )
        row = (await s.execute(stmt)).scalar_one_or_none()
        return row_to_dict(row)


async def update_forward_job(
    job_id: int,
    *,
    last_msg_id: int | None = None,
    sent: int | None = None,
    skipped: int | None = None,
    failed: int | None = None,
    copied: int | None = None,
    total: int | None = None,
    status: str | None = None,
    error: str | None = None,
) -> None:
    pairs = {
        "last_msg_id": last_msg_id,
        "sent": sent,
        "skipped": skipped,
        "failed": failed,
        "copied": copied,
        "total": total,
        "status": status,
        "error": error,
    }
    values = {col: val for col, val in pairs.items() if val is not None}
    if not values:
        return
    values["updated_at"] = utcnow()
    async with _session() as s:
        await s.execute(
            update(ForwardJob).where(ForwardJob.id == job_id).values(**values)
        )


async def get_forward_job(job_id: int) -> dict | None:
    async with _session() as s:
        res = await s.execute(select(ForwardJob).where(ForwardJob.id == job_id))
        return row_to_dict(res.scalar_one_or_none())


async def get_resumable_jobs(limit: int = 20) -> list[dict]:
    async with _session() as s:
        res = await s.execute(
            select(ForwardJob)
            .where(ForwardJob.status.in_(["running", "paused"]))
            .order_by(ForwardJob.updated_at)
            .limit(limit)
        )
        return [row_to_dict(j) for j in res.scalars().all()]


async def get_user_forward_job(user_id: int) -> dict | None:
    async with _session() as s:
        res = await s.execute(
            select(ForwardJob)
            .where(ForwardJob.user_id == user_id)
            .order_by(
                case((ForwardJob.status.in_(["running", "paused"]), 1), else_=0).desc(),
                ForwardJob.updated_at.desc(),
            )
            .limit(1)
        )
        return row_to_dict(res.scalar_one_or_none())


async def get_blocking_forward_job(user_id: int) -> dict | None:
    async with _session() as s:
        res = await s.execute(
            select(ForwardJob)
            .where(
                ForwardJob.user_id == user_id,
                ForwardJob.status.in_(["running", "paused"]),
            )
            .order_by(ForwardJob.updated_at.desc())
            .limit(1)
        )
        return row_to_dict(res.scalar_one_or_none())


async def release_unfinished_jobs(
    user_id: int, note: str | None = None, status: str = "cancelled"
) -> list[dict]:
    async with _session() as s:
        res = await s.execute(
            update(ForwardJob)
            .where(
                ForwardJob.user_id == user_id,
                ForwardJob.status.in_(["running", "paused"]),
            )
            .values(
                status=status,
                error=func.coalesce(note, ForwardJob.error),
                updated_at=utcnow(),
            )
            .returning(
                ForwardJob.id,
                ForwardJob.src_name,
                ForwardJob.dst_name,
                ForwardJob.sent,
                ForwardJob.total,
                ForwardJob.cache_mode,
                ForwardJob.status,
            )
        )
        return [
            {
                "id": r.id,
                "src_name": r.src_name,
                "dst_name": r.dst_name,
                "sent": r.sent,
                "total": r.total,
                "cache_mode": r.cache_mode,
                "status": r.status,
            }
            for r in res.all()
        ]


async def cancel_all_user_jobs(
    user_id: int, note: str = "حذف کامل توسط کاربر"
) -> None:
    """Cancel any remaining error/paused/running jobs for a user."""
    async with _session() as s:
        await s.execute(
            update(ForwardJob)
            .where(
                ForwardJob.user_id == user_id,
                ForwardJob.status.in_(["error", "paused", "running"]),
            )
            .values(status="cancelled", error=note, updated_at=utcnow())
        )


async def finish_forward_job(
    job_id: int, status: str, error: str | None = None
) -> None:
    async with _session() as s:
        await s.execute(
            update(ForwardJob)
            .where(ForwardJob.id == job_id)
            .values(status=status, error=error, updated_at=utcnow())
        )


async def count_forward_jobs(user_id: int) -> int:
    async with _session() as s:
        val = await s.scalar(
            select(func.count(ForwardJob.id)).where(ForwardJob.user_id == user_id)
        )
        return int(val or 0)


# ═══════ Forward Cache ═══════


async def add_cached_messages(job_id: int, user_id: int, rows: list[dict]) -> int:
    if not rows:
        return 0
    inserted = 0
    async with _session() as s:
        for r in rows:
            stmt = (
                sqlite_insert(ForwardCache)
                .values(
                    job_id=job_id,
                    user_id=user_id,
                    src_msg_id=r.get("src_msg_id"),
                    msg_date=r.get("msg_date"),
                    text=r.get("text"),
                    media_kind=r.get("media_kind") or "",
                    media_path=r.get("media_path"),
                    media_size=r.get("media_size") or 0,
                    doc_id=r.get("doc_id"),
                    doc_hash=r.get("doc_hash"),
                    file_ref=r.get("file_ref"),
                    sender_name=r.get("sender_name") or "",
                    sender_label=r.get("sender_label") or "",
                    msg_link=r.get("msg_link"),
                )
                .on_conflict_do_nothing(index_elements=["job_id", "src_msg_id"])
                .returning(ForwardCache.id)
            )
            res = await s.scalar(stmt)
            if res is not None:
                inserted += 1
    return inserted


async def get_pending_cache(
    job_id: int, limit: int = 20, include_failed: bool = False
) -> list[dict]:
    conditions = [ForwardCache.job_id == job_id, ForwardCache.sent_at.is_(None)]
    if not include_failed:
        conditions.append(ForwardCache.send_error.is_(None))
    async with _session() as s:
        res = await s.execute(
            select(ForwardCache)
            .where(*conditions)
            .order_by(ForwardCache.src_msg_id)
            .limit(limit)
        )
        return [row_to_dict(c) for c in res.scalars().all()]


async def mark_cache_sent(cache_ids: list[int]) -> None:
    if not cache_ids:
        return
    async with _session() as s:
        await s.execute(
            update(ForwardCache)
            .where(ForwardCache.id.in_(list(cache_ids)))
            .values(sent_at=utcnow(), send_error=None)
        )


async def mark_cache_failed(cache_id: int, error: str) -> None:
    async with _session() as s:
        await s.execute(
            update(ForwardCache)
            .where(ForwardCache.id == cache_id, ForwardCache.sent_at.is_(None))
            .values(send_error=(error or "")[:300])
        )


async def cache_stats(job_id: int) -> dict:
    async with _session() as s:
        row = (
            await s.execute(
                select(
                    func.count(ForwardCache.id).label("total"),
                    func.coalesce(
                        func.sum(
                            case((ForwardCache.sent_at.is_not(None), 1), else_=0)
                        ),
                        0,
                    ).label("sent"),
                    func.coalesce(
                        func.sum(case((ForwardCache.sent_at.is_(None), 1), else_=0)),
                        0,
                    ).label("pending"),
                    func.coalesce(
                        func.sum(
                            case(
                                (
                                    ForwardCache.sent_at.is_(None),
                                    ForwardCache.media_size,
                                ),
                                else_=0,
                            )
                        ),
                        0,
                    ).label("pending_bytes"),
                ).where(ForwardCache.job_id == job_id)
            )
        ).one()
        return {
            "total": int(row.total or 0),
            "sent": int(row.sent or 0),
            "pending": int(row.pending or 0),
            "pending_bytes": int(row.pending_bytes or 0),
        }


async def clear_job_cache(job_id: int) -> list[str]:
    async with _session() as s:
        res = await s.execute(
            select(ForwardCache.media_path).where(
                ForwardCache.job_id == job_id,
                ForwardCache.media_path.is_not(None),
            )
        )
        paths = [p for p in res.scalars().all() if p]
        await s.execute(delete(ForwardCache).where(ForwardCache.job_id == job_id))
        return paths


async def update_forward_job_phase(
    job_id: int,
    *,
    phase: str | None = None,
    captured: int | None = None,
    cache_bytes: int | None = None,
    capture_cursor: int | None = None,
    status: str | None = None,
) -> None:
    values = {
        col: val
        for col, val in (
            ("phase", phase),
            ("captured", captured),
            ("cache_bytes", cache_bytes),
            ("capture_cursor", capture_cursor),
            ("status", status),
        )
        if val is not None
    }
    if not values:
        return
    values["updated_at"] = utcnow()
    async with _session() as s:
        await s.execute(
            update(ForwardJob).where(ForwardJob.id == job_id).values(**values)
        )


# ═══════ User Directory ═══════


def _append_distinct_capped(
    existing_list: list | None, *values: str | None, limit: int = 5
) -> list[str]:
    out = [str(x).strip() for x in (existing_list or []) if str(x or "").strip()]
    for raw in values:
        val = str(raw or "").strip()
        if not val:
            continue
        if val in out:
            if out[-1] == val:
                continue
            out = [x for x in out if x != val]
        out.append(val)
    if len(out) > limit:
        out = out[-limit:]
    return out


async def remember_user(
    user_id: int,
    tg_id: int,
    *,
    access_hash: int | None = None,
    first_name: str | None = None,
    last_name: str | None = None,
    username: str | None = None,
    phone: str | None = None,
    is_bot: bool | None = None,
    chat_id: int | None = None,
    source: str | None = None,
    kind: str | None = None,
    last_text: str | None = None,
    last_msg_id: int | None = None,
    last_interaction_type: str | None = None,
    last_chat_title: str | None = None,
    count_msg: bool = False,
) -> None:
    if not user_id or not tg_id:
        return
    clean_ah: int | None = None
    if access_hash is not None:
        try:
            ah_int = int(access_hash)
            if ah_int != 0:
                clean_ah = ah_int
        except (TypeError, ValueError):
            clean_ah = None
    clean_un = (username or "").strip().lstrip("@") or None
    new_full = " ".join(p for p in (first_name, last_name) if p).strip() or None
    now = utcnow()

    async with _session() as s:
        existing = (
            await s.execute(
                select(UserDirectory).where(
                    UserDirectory.user_id == int(user_id),
                    UserDirectory.tg_id == int(tg_id),
                )
            )
        ).scalar_one_or_none()

        if existing is None:
            name_hist = _append_distinct_capped(None, new_full, limit=5)
            un_hist = _append_distinct_capped(None, clean_un, limit=5)
            row = UserDirectory(
                user_id=int(user_id),
                tg_id=int(tg_id),
                access_hash=clean_ah,
                first_name=first_name,
                last_name=last_name,
                username=clean_un,
                phone=phone,
                is_bot=bool(is_bot) if is_bot is not None else False,
                chat_id=chat_id,
                source=source,
                kind=kind or "pv",
                last_text=(last_text or None),
                last_msg_id=last_msg_id,
                name_history_json=name_hist,
                username_history_json=un_hist,
                last_interaction_type=last_interaction_type,
                last_chat_title=(str(last_chat_title)[:160] if last_chat_title else None),
                msgs=1 if count_msg else 0,
                first_seen=now,
                last_seen=now,
            )
            s.add(row)
        else:
            prev_full = " ".join(
                p for p in (existing.first_name, existing.last_name) if p
            ).strip() or None
            prev_un = (existing.username or "").strip().lstrip("@") or None

            if clean_ah is not None:
                existing.access_hash = clean_ah
            if first_name is not None:
                existing.first_name = first_name
            if last_name is not None:
                existing.last_name = last_name
            elif first_name is not None and new_full:
                # اگر کاربر نام‌خانوادگی را حذف کرد ولی نام اول جدید ثبت شد
                existing.last_name = None
            if username is not None:
                existing.username = clean_un
            if phone is not None:
                existing.phone = phone
            if is_bot is not None:
                existing.is_bot = bool(is_bot)
            if chat_id is not None:
                existing.chat_id = chat_id
            if kind == "pv":
                existing.kind = "pv"
                if source is not None:
                    existing.source = source
            elif kind == "group_reply":
                if existing.kind != "pv":
                    existing.kind = "group_reply"
                if source is not None and existing.kind != "pv":
                    existing.source = source
            elif existing.kind is None and kind is not None:
                existing.kind = kind
                if source is not None and existing.source is None:
                    existing.source = source
            elif existing.source is None and source is not None:
                existing.source = source

            if last_text is not None:
                existing.last_text = last_text
            if last_msg_id is not None:
                existing.last_msg_id = int(last_msg_id)
            if last_interaction_type is not None:
                existing.last_interaction_type = str(last_interaction_type)[:24]
                if last_interaction_type == "pv":
                    existing.last_chat_title = None
                elif last_chat_title is not None:
                    existing.last_chat_title = str(last_chat_title)[:160]
            elif last_chat_title is not None:
                existing.last_chat_title = str(last_chat_title)[:160]

            existing.name_history_json = _append_distinct_capped(
                existing.name_history_json, prev_full, new_full, limit=5
            )
            existing.username_history_json = _append_distinct_capped(
                existing.username_history_json, prev_un, clean_un, limit=5
            )
            if count_msg:
                existing.msgs = int(existing.msgs or 0) + 1
            existing.last_seen = now


async def get_user_record(user_id: int, tg_id: int) -> dict | None:
    async with _session() as s:
        res = await s.execute(
            select(UserDirectory).where(
                UserDirectory.user_id == user_id,
                UserDirectory.tg_id == tg_id,
            )
        )
        return row_to_dict(res.scalar_one_or_none())


async def find_user_record(
    user_id: int, *, username: str | None = None, phone: str | None = None
) -> dict | None:
    async with _session() as s:
        if username:
            clean = username.lstrip("@").lower()
            res = await s.execute(
                select(UserDirectory).where(
                    UserDirectory.user_id == user_id,
                    func.lower(UserDirectory.username) == clean,
                )
            )
            row = res.scalar_one_or_none()
            if row:
                return row_to_dict(row)
        if phone:
            res = await s.execute(
                select(UserDirectory).where(
                    UserDirectory.user_id == user_id,
                    UserDirectory.phone == phone,
                )
            )
            row = res.scalar_one_or_none()
            if row:
                return row_to_dict(row)
    return None


def _directory_kind_filters(kind: str | None, exclude_kind: str | None) -> list:
    clauses = []
    if kind is not None:
        clauses.append(UserDirectory.kind == kind)
    if exclude_kind is not None:
        clauses.append(
            or_(UserDirectory.kind.is_(None), UserDirectory.kind != exclude_kind)
        )
    return clauses


async def search_directory(
    user_id: int,
    query: str,
    limit: int = 20,
    kind: str | None = None,
    exclude_kind: str | None = None,
) -> list[dict]:
    clean_q = (query or "").strip().lstrip("@")
    q = f"%{clean_q}%"
    filters = [
        UserDirectory.user_id == user_id,
        or_(
            UserDirectory.first_name.ilike(q),
            UserDirectory.last_name.ilike(q),
            UserDirectory.username.ilike(q),
            UserDirectory.name_history_json.ilike(q),
            UserDirectory.username_history_json.ilike(q),
            cast(UserDirectory.tg_id, String).like(q),
        ),
        *_directory_kind_filters(kind, exclude_kind),
    ]
    async with _session() as s:
        res = await s.execute(
            select(UserDirectory)
            .where(*filters)
            .order_by(UserDirectory.last_seen.desc())
            .limit(int(limit))
        )
        return [row_to_dict(r) for r in res.scalars().all()]


async def list_directory(
    user_id: int,
    limit: int = 30,
    kind: str | None = None,
    exclude_kind: str | None = None,
    offset: int = 0,
) -> list[dict]:
    filters = [
        UserDirectory.user_id == user_id,
        *_directory_kind_filters(kind, exclude_kind),
    ]
    async with _session() as s:
        res = await s.execute(
            select(UserDirectory)
            .where(*filters)
            .order_by(UserDirectory.last_seen.desc())
            .limit(int(limit))
            .offset(int(offset))
        )
        return [row_to_dict(r) for r in res.scalars().all()]


async def purge_group_rows(user_id: int) -> int:
    async with _session() as s:
        res = await s.execute(
            delete(UserDirectory).where(
                UserDirectory.user_id == user_id,
                UserDirectory.kind == "group",
            )
        )
        return int(res.rowcount or 0)


async def set_directory_link(user_id: int, tg_id: int, last_msg_id: int) -> None:
    if not user_id or not tg_id or not last_msg_id:
        return
    async with _session() as s:
        await s.execute(
            update(UserDirectory)
            .where(UserDirectory.user_id == user_id, UserDirectory.tg_id == tg_id)
            .values(last_msg_id=int(last_msg_id))
        )


async def directory_count(
    user_id: int, kind: str | None = None, exclude_kind: str | None = None
) -> int:
    filters = [
        UserDirectory.user_id == user_id,
        *_directory_kind_filters(kind, exclude_kind),
    ]
    async with _session() as s:
        val = await s.scalar(select(func.count()).select_from(UserDirectory).where(*filters))
        return int(val or 0)


async def prune_directory(
    user_id: int, *, group_keep_days: int = 7, max_rows: int = 1500
) -> dict:
    out = {"groups": 0, "capped": 0, "total": 0}
    cutoff = utcnow() - timedelta(days=int(group_keep_days))
    async with _session() as s:
        res1 = await s.execute(
            delete(UserDirectory).where(
                UserDirectory.user_id == user_id,
                UserDirectory.kind == "group",
                UserDirectory.last_seen < cutoff,
            )
        )
        out["groups"] = int(res1.rowcount or 0)

        total = int(
            await s.scalar(
                select(func.count())
                .select_from(UserDirectory)
                .where(UserDirectory.user_id == user_id)
            )
            or 0
        )
        over = total - int(max_rows)
        if over > 0:
            victim_subq = (
                select(UserDirectory.tg_id)
                .where(UserDirectory.user_id == user_id)
                .order_by(
                    case((UserDirectory.kind == "group", 1), else_=0).desc(),
                    UserDirectory.last_seen.asc(),
                )
                .limit(over)
            )
            res2 = await s.execute(
                delete(UserDirectory).where(
                    UserDirectory.user_id == user_id,
                    UserDirectory.tg_id.in_(victim_subq),
                )
            )
            out["capped"] = int(res2.rowcount or 0)

        out["total"] = int(
            await s.scalar(
                select(func.count())
                .select_from(UserDirectory)
                .where(UserDirectory.user_id == user_id)
            )
            or 0
        )
    return out


# ═══════ AI Profiles & Memory ═══════


async def get_ai_profile(user_id: int, target_id: int) -> dict | None:
    async with _session() as s:
        res = await s.execute(
            select(AiProfile).where(
                AiProfile.user_id == user_id, AiProfile.target_id == target_id
            )
        )
        return row_to_dict(res.scalar_one_or_none())


async def list_ai_profiles(user_id: int, limit: int = 200) -> list[dict]:
    async with _session() as s:
        res = await s.execute(
            select(AiProfile)
            .where(AiProfile.user_id == user_id)
            .order_by(AiProfile.updated_at.desc())
            .limit(limit)
        )
        return [row_to_dict(p) for p in res.scalars().all()]


_AI_PROFILE_ALLOWED = {
    "target_name", "relationship", "intimacy", "tone_level", "reply_length",
    "emoji_level", "nickname", "red_lines", "notes", "auto_mode", "enabled",
    "idle_seconds",
}


async def upsert_ai_profile(user_id: int, target_id: int, **fields) -> None:
    clean = {k: v for k, v in fields.items() if k in _AI_PROFILE_ALLOWED and v is not None}
    now = utcnow()
    async with _session() as s:
        if not clean:
            stmt = (
                sqlite_insert(AiProfile)
                .values(user_id=user_id, target_id=target_id, created_at=now, updated_at=now)
                .on_conflict_do_nothing(index_elements=["user_id", "target_id"])
            )
        else:
            stmt = (
                sqlite_insert(AiProfile)
                .values(
                    user_id=user_id,
                    target_id=target_id,
                    created_at=now,
                    updated_at=now,
                    **clean,
                )
                .on_conflict_do_update(
                    index_elements=["user_id", "target_id"],
                    set_={**clean, "updated_at": now},
                )
            )
        await s.execute(stmt)


async def set_ai_auto_mode_all(user_id: int, auto: bool) -> int:
    async with _session() as s:
        res = await s.execute(
            update(AiProfile)
            .where(AiProfile.user_id == user_id, AiProfile.auto_mode != auto)
            .values(auto_mode=auto, updated_at=utcnow())
            .returning(AiProfile.target_id)
        )
        return len(res.all())


async def set_ai_auto_mode(user_id: int, target_id: int, auto: bool) -> None:
    now = utcnow()
    async with _session() as s:
        stmt = (
            sqlite_insert(AiProfile)
            .values(
                user_id=user_id,
                target_id=target_id,
                auto_mode=auto,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_update(
                index_elements=["user_id", "target_id"],
                set_={"auto_mode": auto, "updated_at": now},
            )
        )
        await s.execute(stmt)


async def delete_ai_profile(user_id: int, target_id: int) -> None:
    async with _session() as s:
        await s.execute(
            delete(AiProfile).where(
                AiProfile.user_id == user_id, AiProfile.target_id == target_id
            )
        )


async def add_ai_message(
    user_id: int,
    target_id: int,
    content: str,
    is_out: bool,
    msg_id: int | None = None,
) -> None:
    async with _session() as s:
        stmt = (
            sqlite_insert(AiMemory)
            .values(
                user_id=user_id,
                target_id=target_id,
                kind="msg",
                content=content[:4000],
                is_out=is_out,
                msg_id=msg_id,
            )
            .on_conflict_do_nothing(
                index_elements=["user_id", "target_id", "msg_id"],
                index_where=and_(AiMemory.kind == "msg", AiMemory.msg_id.is_not(None)),
            )
        )
        await s.execute(stmt)


async def get_ai_messages(
    user_id: int,
    target_id: int,
    limit: int = 20,
    before_id: int | None = None,
) -> list[dict]:
    conditions = [
        AiMemory.user_id == user_id,
        AiMemory.target_id == target_id,
        AiMemory.kind == "msg",
    ]
    if before_id:
        conditions.append(AiMemory.id < before_id)
    async with _session() as s:
        res = await s.execute(
            select(AiMemory)
            .where(*conditions)
            .order_by(AiMemory.id.desc())
            .limit(limit)
        )
        rows = list(reversed(res.scalars().all()))
        return [row_to_dict(r) for r in rows]


async def count_ai_memory(user_id: int, target_id: int) -> dict:
    async with _session() as s:
        res = await s.execute(
            select(AiMemory.kind, func.count(AiMemory.id))
            .where(AiMemory.user_id == user_id, AiMemory.target_id == target_id)
            .group_by(AiMemory.kind)
        )
        out = {kind: int(n) for kind, n in res.all()}
        out.setdefault("msg", 0)
        out.setdefault("note", 0)
        out.setdefault("fact", 0)
        return out


async def add_ai_note(
    user_id: int, target_id: int, content: str, source: str = "", importance: int = 1
) -> None:
    async with _session() as s:
        s.add(
            AiMemory(
                user_id=user_id,
                target_id=target_id,
                kind="note",
                content=content[:4000],
                source=source[:120],
                importance=importance,
            )
        )


async def add_ai_fact(
    user_id: int,
    target_id: int,
    content: str,
    source: str = "",
    status: str = "approved",
    importance: int = 1,
) -> None:
    async with _session() as s:
        s.add(
            AiMemory(
                user_id=user_id,
                target_id=target_id,
                kind="fact",
                content=content[:1000],
                source=source[:120],
                status=status,
                importance=importance,
            )
        )


async def get_ai_notes(user_id: int, target_id: int, limit: int = 12) -> list[dict]:
    async with _session() as s:
        res = await s.execute(
            select(AiMemory)
            .where(
                AiMemory.user_id == user_id,
                AiMemory.target_id == target_id,
                AiMemory.kind == "note",
            )
            .order_by(AiMemory.id.desc())
            .limit(limit)
        )
        return [row_to_dict(r) for r in res.scalars().all()]


async def get_ai_facts(
    user_id: int,
    target_id: int,
    limit: int = 40,
    statuses: tuple = ("approved",),
) -> list[dict]:
    async with _session() as s:
        res = await s.execute(
            select(AiMemory)
            .where(
                AiMemory.user_id == user_id,
                AiMemory.target_id == target_id,
                AiMemory.kind == "fact",
                AiMemory.status.in_(list(statuses)),
            )
            .order_by(
                AiMemory.pinned.desc(),
                AiMemory.importance.desc(),
                AiMemory.id.desc(),
            )
            .limit(limit)
        )
        return [row_to_dict(r) for r in res.scalars().all()]


async def update_ai_memory(mem_id: int, user_id: int, **fields) -> bool:
    allowed = {"content", "status", "pinned", "importance"}
    values = {k: v for k, v in fields.items() if k in allowed and v is not None}
    if not values:
        return False
    async with _session() as s:
        res = await s.execute(
            update(AiMemory)
            .where(AiMemory.id == mem_id, AiMemory.user_id == user_id)
            .values(**values)
        )
        return (res.rowcount or 0) == 1


async def delete_ai_memory(
    user_id: int,
    target_id: int,
    kind: str | None = None,
    mem_id: int | None = None,
) -> int:
    async with _session() as s:
        if mem_id:
            stmt = delete(AiMemory).where(
                AiMemory.id == mem_id, AiMemory.user_id == user_id
            )
        elif kind:
            stmt = delete(AiMemory).where(
                AiMemory.user_id == user_id,
                AiMemory.target_id == target_id,
                AiMemory.kind == kind,
            )
        else:
            stmt = delete(AiMemory).where(
                AiMemory.user_id == user_id, AiMemory.target_id == target_id
            )
        res = await s.execute(stmt)
        return int(res.rowcount or 0)


async def get_ai_msgs_older_than(
    user_id: int, target_id: int, keep: int
) -> tuple[list[dict], int]:
    async with _session() as s:
        cutoff = await s.scalar(
            select(AiMemory.id)
            .where(
                AiMemory.user_id == user_id,
                AiMemory.target_id == target_id,
                AiMemory.kind == "msg",
            )
            .order_by(AiMemory.id.desc())
            .offset(keep)
            .limit(1)
        )
        if not cutoff:
            return [], 0
        res = await s.execute(
            select(AiMemory)
            .where(
                AiMemory.user_id == user_id,
                AiMemory.target_id == target_id,
                AiMemory.kind == "msg",
                AiMemory.id <= cutoff,
            )
            .order_by(AiMemory.id.asc())
        )
        return [row_to_dict(r) for r in res.scalars().all()], int(cutoff)


async def delete_ai_msgs_upto(user_id: int, target_id: int, upto_id: int) -> int:
    async with _session() as s:
        res = await s.execute(
            delete(AiMemory).where(
                AiMemory.user_id == user_id,
                AiMemory.target_id == target_id,
                AiMemory.kind == "msg",
                AiMemory.id <= upto_id,
            )
        )
        return int(res.rowcount or 0)


async def search_ai_memory(
    user_id: int,
    target_id: int,
    query: str,
    limit: int = 8,
    exclude_id: int | None = None,
    kinds: tuple = ("msg", "note", "fact"),
) -> list[dict]:
    words = [w for w in query.replace("؟", " ").replace("!", " ").split() if len(w) > 1][:6]
    if not words:
        return []
    patterns = [f"%{w}%" for w in words]
    conditions = [
        AiMemory.user_id == user_id,
        AiMemory.target_id == target_id,
        AiMemory.kind.in_(list(kinds)),
        or_(AiMemory.kind == "note", AiMemory.status != "rejected"),
        or_(*(AiMemory.content.ilike(p) for p in patterns)),
    ]
    if exclude_id is not None:
        conditions.append(AiMemory.id != exclude_id)
    async with _session() as s:
        res = await s.execute(
            select(AiMemory)
            .where(*conditions)
            .order_by(
                case((AiMemory.kind == "fact", 1), else_=0).desc(),
                AiMemory.pinned.desc(),
                AiMemory.id.desc(),
            )
            .limit(limit)
        )
        return [row_to_dict(r) for r in res.scalars().all()]


async def list_ai_chats(user_id: int) -> list[dict]:
    """
    همه‌ی مخاطبین هوش مصنوعی (ترکیب پروفایل‌ها و حافظه‌ها بدون نیاز به FULL OUTER JOIN).
    """
    epoch = datetime.fromtimestamp(0, tz=timezone.utc)
    async with _session() as s:
        mem_rows = (
            await s.execute(
                select(
                    AiMemory.target_id,
                    func.coalesce(
                        func.sum(case((AiMemory.kind == "msg", 1), else_=0)), 0
                    ).label("msgs"),
                    func.coalesce(
                        func.sum(case((AiMemory.kind == "note", 1), else_=0)), 0
                    ).label("notes"),
                    func.coalesce(
                        func.sum(case((AiMemory.kind == "fact", 1), else_=0)), 0
                    ).label("facts"),
                    func.max(AiMemory.created_at).label("last_seen"),
                )
                .where(AiMemory.user_id == user_id)
                .group_by(AiMemory.target_id)
            )
        ).all()

        prof_rows = (
            await s.execute(select(AiProfile).where(AiProfile.user_id == user_id))
        ).scalars().all()

    merged: dict[int, dict] = {}
    for m in mem_rows:
        last_seen = m.last_seen
        if isinstance(last_seen, str):
            last_seen = datetime.fromisoformat(last_seen)
        if last_seen and last_seen.tzinfo is None:
            last_seen = last_seen.replace(tzinfo=timezone.utc)
        merged[m.target_id] = {
            "target_id": m.target_id,
            "msgs": int(m.msgs or 0),
            "notes": int(m.notes or 0),
            "facts": int(m.facts or 0),
            "name": "",
            "enabled": True,
            "auto_mode": False,
            "relationship": "",
            "idle_seconds": -1,
            "last_active": last_seen or epoch,
        }

    for p in prof_rows:
        updated = p.updated_at or epoch
        if updated.tzinfo is None:
            updated = updated.replace(tzinfo=timezone.utc)
        entry = merged.get(p.target_id)
        if entry is None:
            entry = {
                "target_id": p.target_id,
                "msgs": 0,
                "notes": 0,
                "facts": 0,
                "last_active": updated,
            }
            merged[p.target_id] = entry
        entry.update(
            {
                "name": p.target_name or "",
                "enabled": bool(p.enabled),
                "auto_mode": bool(p.auto_mode),
                "relationship": p.relationship or "",
                "idle_seconds": int(p.idle_seconds if p.idle_seconds is not None else -1),
                "last_active": max(entry["last_active"], updated),
            }
        )

    items = sorted(merged.values(), key=lambda x: x["last_active"], reverse=True)
    return items[:200]


# ═══════ Entitlements, Tiers, Overrides & System Settings (Phase 1A) ═══════


def _parse_tier_features(raw: str | None) -> dict[str, bool]:
    """Safely decode features_json into {feature_key: bool}, failing closed on corruption."""
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {str(k): bool(v) for k, v in parsed.items()}


def _tier_to_dict(tier: LoyaltyTier) -> dict:
    data = row_to_dict(tier) or {}
    data["features"] = _parse_tier_features(data.get("features_json"))
    return data


async def get_global_feature_flags() -> dict[str, bool]:
    """Return {feature_key: enabled} for all rows in global_feature_flags."""
    async with _session() as s:
        res = await s.execute(select(GlobalFeatureFlag))
        return {r.feature_key: bool(r.enabled) for r in res.scalars().all()}


async def list_global_feature_flags_full() -> dict[str, dict]:
    """Return full global flag payloads including point-lock metadata."""
    async with _session() as s:
        res = await s.execute(select(GlobalFeatureFlag))
        return {
            r.feature_key: {
                "enabled": bool(r.enabled),
                "is_point_locked": bool(r.is_point_locked),
                "unlock_point_cost": int(r.unlock_point_cost or 0),
            }
            for r in res.scalars().all()
        }


async def get_global_feature_flag_details() -> dict[str, dict]:
    """Alias for `list_global_feature_flags_full`."""
    return await list_global_feature_flags_full()


async def set_global_feature_point_lock(
    feature_key: str,
    is_point_locked: bool,
    unlock_point_cost: int | None = None,
) -> dict:
    """Configure point-lock toggle and cost on a non-core, non-admin global feature flag."""
    meta = get_feature(feature_key)
    if (
        meta is None
        or is_core_feature(feature_key)
        or feature_key in _ADMIN_ONLY_FEATURE_KEYS
    ):
        raise ValueError(
            f"Cannot configure point-lock for core, admin-only, or unknown feature: {feature_key}"
        )

    locked = bool(is_point_locked)
    if unlock_point_cost is not None:
        if isinstance(unlock_point_cost, bool):
            raise ValueError(f"Invalid unlock_point_cost: {unlock_point_cost!r}")
        cost_val = int(unlock_point_cost)
        if locked and not (1 <= cost_val <= 1_000_000):
            raise ValueError("Point-locked feature unlock_point_cost must be between 1 and 1,000,000")
        if not locked and not (0 <= cost_val <= 1_000_000):
            raise ValueError("unlock_point_cost must be between 0 and 1,000,000")

    async with _session() as s:
        existing = await s.get(GlobalFeatureFlag, feature_key)
        existing_enabled = bool(existing.enabled) if existing is not None else True
        existing_cost = int(existing.unlock_point_cost or 0) if existing is not None else 0

        if unlock_point_cost is not None:
            new_cost = int(unlock_point_cost)
        elif locked and existing_cost <= 0:
            new_cost = 250
        else:
            new_cost = existing_cost

        stmt = (
            sqlite_insert(GlobalFeatureFlag)
            .values(
                feature_key=feature_key,
                enabled=existing_enabled,
                is_point_locked=locked,
                unlock_point_cost=new_cost,
            )
            .on_conflict_do_update(
                index_elements=["feature_key"],
                set_={
                    "is_point_locked": locked,
                    "unlock_point_cost": new_cost,
                },
            )
        )
        await s.execute(stmt)

    _notify_entitlement_change(None)
    return {
        "feature_key": feature_key,
        "enabled": existing_enabled,
        "is_point_locked": locked,
        "unlock_point_cost": new_cost,
    }


async def get_user_purchased_features(user_id: int) -> set[str]:
    """Return feature keys unlocked permanently with loyalty points for `users.id`."""
    async with _session() as s:
        res = await s.execute(
            select(UserPurchasedFeature.feature_key).where(
                UserPurchasedFeature.user_id == int(user_id)
            )
        )
        return {str(fk) for fk in res.scalars().all()}


async def set_global_feature_flag(feature_key: str, enabled: bool) -> bool:
    """Enable/disable a controllable feature globally; rejects core or unknown keys."""
    meta = get_feature(feature_key)
    if meta is None or is_core_feature(feature_key):
        raise ValueError(f"Cannot modify global flag for core or unknown feature: {feature_key}")
    val = bool(enabled)
    async with _session() as s:
        stmt = (
            sqlite_insert(GlobalFeatureFlag)
            .values(feature_key=feature_key, enabled=val)
            .on_conflict_do_update(
                index_elements=["feature_key"],
                set_={"enabled": val},
            )
        )
        await s.execute(stmt)
    _notify_entitlement_change(None)
    return val


async def list_tiers() -> list[dict]:
    """Return all loyalty tiers ordered dynamically by sort_order ASC."""
    async with _session() as s:
        res = await s.execute(
            select(LoyaltyTier).order_by(LoyaltyTier.sort_order.asc())
        )
        return [_tier_to_dict(t) for t in res.scalars().all()]


async def get_tier(slug: str) -> dict | None:
    """Return a single loyalty tier by slug or None if not found."""
    async with _session() as s:
        res = await s.execute(select(LoyaltyTier).where(LoyaltyTier.slug == slug))
        tier = res.scalar_one_or_none()
        return _tier_to_dict(tier) if tier is not None else None


async def update_tier_config(
    slug: str,
    *,
    price_toman: int | None = None,
    min_points: int | None = None,
    token_reward: int | None = None,
    title_fa: str | None = None,
    requires_admin_approval: bool | None = None,
) -> dict:
    """Update tier metadata with strict monotonic min_points & non-negative validation."""
    if price_toman is not None and int(price_toman) < 0:
        raise ValueError("price_toman cannot be negative")
    if token_reward is not None and int(token_reward) < 0:
        raise ValueError("token_reward cannot be negative")
    if title_fa is not None and not title_fa.strip():
        raise ValueError("title_fa cannot be empty")

    updated_dict: dict = {}
    async with _session() as s:
        res = await s.execute(
            select(LoyaltyTier).order_by(LoyaltyTier.sort_order.asc())
        )
        tiers = list(res.scalars().all())
        idx = next((i for i, t in enumerate(tiers) if t.slug == slug), -1)
        if idx < 0:
            raise ValueError(f"Unknown tier slug: {slug}")
        target = tiers[idx]

        if min_points is not None:
            pts = int(min_points)
            if pts < 0:
                raise ValueError("min_points cannot be negative")
            if target.sort_order == 1 and pts != 0:
                raise ValueError("Tier with sort_order == 1 must keep min_points == 0")
            if target.sort_order >= 2 and pts <= 0:
                raise ValueError("min_points must be strictly positive for tiers >= 2")
            if target.sort_order >= 3:
                if idx > 0 and int(tiers[idx - 1].sort_order) >= 3 and pts <= tiers[idx - 1].min_points:
                    raise ValueError(
                        f"min_points ({pts}) must be strictly greater than previous tier ({tiers[idx - 1].min_points})"
                    )
                if idx < len(tiers) - 1 and pts >= tiers[idx + 1].min_points:
                    raise ValueError(
                        f"min_points ({pts}) must be strictly less than next tier ({tiers[idx + 1].min_points})"
                    )
            target.min_points = pts

        if price_toman is not None:
            target.price_toman = int(price_toman)
        if token_reward is not None:
            target.token_reward = int(token_reward)
        if title_fa is not None:
            target.title_fa = title_fa.strip()
        if requires_admin_approval is not None:
            target.requires_admin_approval = bool(requires_admin_approval)

        await s.flush()
        updated_dict = _tier_to_dict(target)

    _notify_entitlement_change(None)
    return updated_dict


async def set_tier_feature(slug: str, feature_key: str, enabled: bool) -> dict:
    """Toggle a controllable feature inside a tier's features_json template."""
    meta = get_feature(feature_key)
    if meta is None or is_core_feature(feature_key):
        raise ValueError(f"Cannot configure core or unknown feature on tier: {feature_key}")

    updated_dict: dict = {}
    async with _session() as s:
        res = await s.execute(select(LoyaltyTier).where(LoyaltyTier.slug == slug))
        tier = res.scalar_one_or_none()
        if tier is None:
            raise ValueError(f"Unknown tier slug: {slug}")
        features = _parse_tier_features(tier.features_json)
        features[feature_key] = bool(enabled)
        tier.features_json = json.dumps(features, sort_keys=True)
        await s.flush()
        updated_dict = _tier_to_dict(tier)

    _notify_entitlement_change(None)
    return updated_dict


async def get_user_feature_overrides(user_id: int) -> dict[str, str]:
    """Return {feature_key: 'allow'|'deny'} keyed by canonical users.id."""
    async with _session() as s:
        res = await s.execute(
            select(UserFeatureOverride).where(UserFeatureOverride.user_id == user_id)
        )
        return {
            r.feature_key: r.mode
            for r in res.scalars().all()
            if r.mode in ("allow", "deny")
        }


async def set_user_feature_override(
    user_id: int, feature_key: str, mode: str
) -> str | None:
    """Set per-user feature override ('inherit'|'allow'|'deny') by canonical users.id."""
    meta = get_feature(feature_key)
    if meta is None or is_core_feature(feature_key):
        raise ValueError(f"Cannot override core or unknown feature: {feature_key}")
    if mode not in ("inherit", "allow", "deny"):
        raise ValueError(f"Invalid override mode: {mode}")

    async with _session() as s:
        uid = await s.scalar(select(User.id).where(User.id == user_id))
        if uid is None:
            raise ValueError(f"Unknown user_id: {user_id}")
        if mode == "inherit":
            await s.execute(
                delete(UserFeatureOverride).where(
                    UserFeatureOverride.user_id == user_id,
                    UserFeatureOverride.feature_key == feature_key,
                )
            )
        else:
            stmt = (
                sqlite_insert(UserFeatureOverride)
                .values(user_id=user_id, feature_key=feature_key, mode=mode)
                .on_conflict_do_update(
                    index_elements=["user_id", "feature_key"],
                    set_={"mode": mode},
                )
            )
            await s.execute(stmt)

    _notify_entitlement_change(user_id)
    return None if mode == "inherit" else mode


async def get_system_setting(key: str) -> str | None:
    """خواندن مقدار رشته‌ای یک تنظیم سیستمی."""
    k = str(key or "").strip()
    if not k:
        return None
    async with _session() as s:
        val = await s.scalar(select(SystemSetting.value).where(SystemSetting.key == k))
        return None if val is None else str(val)


async def get_all_system_settings() -> dict[str, str]:
    """خواندن یک‌جای تمام کلیدهای system_settings."""
    async with _session() as s:
        rows = (await s.execute(select(SystemSetting.key, SystemSetting.value))).all()
        return {str(k): str(v) for k, v in rows if k is not None and v is not None}


async def set_system_setting(key: str, value: str) -> str:
    """درج یا بروزرسانی یک تنظیم متنی در system_settings همراه با ابطال فوری کش اقتصاد."""
    k = str(key or "").strip()
    if not k:
        raise ValueError("Setting key must be a non-empty string")
    sv = str(value)
    async with _session() as s:
        stmt = (
            sqlite_insert(SystemSetting)
            .values(key=k, value=sv)
            .on_conflict_do_update(
                index_elements=["key"],
                set_={"value": sv},
            )
        )
        await s.execute(stmt)
    _notify_economy_change()
    return sv


async def delete_system_settings(keys: list[str] | tuple[str, ...] | set[str]) -> int:
    """حذف اتمیک لیستی از کلیدهای system_settings و ابطال فوری کش اقتصاد."""
    clean_keys = [str(k).strip() for k in keys if str(k or "").strip()]
    if not clean_keys:
        return 0
    async with _session() as s:
        res = await s.execute(delete(SystemSetting).where(SystemSetting.key.in_(clean_keys)))
        deleted = int(res.rowcount or 0)
    _notify_economy_change()
    return deleted


async def get_system_settings_int(keys: list[str] | tuple[str, ...]) -> dict[str, int]:
    """Fetch integer system settings for requested keys."""
    if not keys:
        return {}
    async with _session() as s:
        res = await s.execute(
            select(SystemSetting).where(SystemSetting.key.in_(list(keys)))
        )
        out: dict[str, int] = {}
        for row in res.scalars().all():
            try:
                out[row.key] = int(row.value)
            except (ValueError, TypeError):
                continue
        return out


async def set_system_setting_int(key: str, value: int) -> int:
    """Upsert a non-negative integer system setting."""
    if not key or not isinstance(key, str):
        raise ValueError("Setting key must be a non-empty string")
    iv = int(value)
    if iv < 0:
        raise ValueError(f"System setting {key} cannot be negative")
    async with _session() as s:
        stmt = (
            sqlite_insert(SystemSetting)
            .values(key=key, value=str(iv))
            .on_conflict_do_update(
                index_elements=["key"],
                set_={"value": str(iv)},
            )
        )
        await s.execute(stmt)
    _notify_economy_change()
    return iv


def _parse_bool_setting(val: str | None, default: bool = False) -> bool:
    if val is None:
        return default
    return str(val).strip().lower() in ("1", "true", "yes", "on")


async def is_free_games_without_session_enabled() -> bool:
    """آیا دسترسی رایگان بازی‌ها بدون سشن و اشتراک فعال است (پیش‌فرض False)."""
    global _FREE_GAMES_WITHOUT_SESSION_CACHE
    if _FREE_GAMES_WITHOUT_SESSION_CACHE is not None:
        return _FREE_GAMES_WITHOUT_SESSION_CACHE
    if _session_factory is None:
        return False
    try:
        raw = await get_system_setting(FREE_GAMES_WITHOUT_SESSION_KEY)
    except Exception as e:
        logger.debug(f"free_games_without_session read skipped: {e}")
        return False
    enabled = _parse_bool_setting(raw, default=False)
    _FREE_GAMES_WITHOUT_SESSION_CACHE = enabled
    return enabled


async def set_free_games_without_session(enabled: bool) -> bool:
    """تنظیم و ذخیره فوری حالت بازی رایگان بدون سشن در system_settings."""
    global _FREE_GAMES_WITHOUT_SESSION_CACHE
    flag = bool(enabled)
    await set_system_setting(FREE_GAMES_WITHOUT_SESSION_KEY, "1" if flag else "0")
    _FREE_GAMES_WITHOUT_SESSION_CACHE = flag
    return flag


async def toggle_free_games_without_session() -> bool:
    """تغییر وضعیت روشن/خاموش دسترسی رایگان بازی‌ها بدون سشن."""
    raw = await get_system_setting(FREE_GAMES_WITHOUT_SESSION_KEY)
    current = _parse_bool_setting(raw, default=False)
    return await set_free_games_without_session(not current)


def _build_broadcast_conditions(
    audience_kind: str,
    *,
    tier_slug: str | None = None,
    exclude_telegram_id: int | None = None,
):
    kind = (audience_kind or "").strip()
    if kind not in ("all", "active_sub", "connected", "tier"):
        raise ValueError(f"Unknown audience_kind: {audience_kind!r}")
    if kind == "tier" and not (tier_slug and str(tier_slug).strip()):
        raise ValueError("tier_slug is required when audience_kind == 'tier'")

    conditions = [
        User.is_banned.is_(False),
        User.telegram_id.is_not(None),
    ]
    if exclude_telegram_id is not None:
        conditions.append(User.telegram_id != int(exclude_telegram_id))

    need_session_join = False
    if kind == "active_sub":
        now = utcnow()
        conditions.extend([
            User.plan.is_not(None),
            User.plan != "",
            User.plan.notin_(["free", "trial"]),
            User.plan_expires_at.is_not(None),
            User.plan_expires_at > now,
        ])
    elif kind == "connected":
        need_session_join = True
        conditions.append(
            or_(
                AccountSession.status.in_(["active", "connected"]),
                AccountSession.is_connected.is_(True),
            )
        )
    elif kind == "tier":
        conditions.append(User.tier_slug == str(tier_slug).strip())

    return conditions, need_session_join


async def list_broadcast_recipient_ids(
    audience_kind: str,
    *,
    tier_slug: str | None = None,
    exclude_telegram_id: int | None = None,
) -> list[int]:
    """Return deduplicated, ordered Telegram IDs for broadcast segmentation."""
    conditions, need_session_join = _build_broadcast_conditions(
        audience_kind,
        tier_slug=tier_slug,
        exclude_telegram_id=exclude_telegram_id,
    )
    stmt = select(distinct(User.telegram_id))
    if need_session_join:
        stmt = stmt.join(AccountSession, AccountSession.user_id == User.id)
    stmt = stmt.where(*conditions).order_by(User.telegram_id.asc())
    async with _session() as s:
        res = await s.execute(stmt)
        return [int(tid) for tid in res.scalars().all() if tid is not None]


async def count_broadcast_recipients(
    audience_kind: str,
    *,
    tier_slug: str | None = None,
    exclude_telegram_id: int | None = None,
) -> int:
    """Count distinct non-banned recipient Telegram IDs for a broadcast segment."""
    conditions, need_session_join = _build_broadcast_conditions(
        audience_kind,
        tier_slug=tier_slug,
        exclude_telegram_id=exclude_telegram_id,
    )
    stmt = select(func.count(distinct(User.telegram_id)))
    if need_session_join:
        stmt = stmt.join(AccountSession, AccountSession.user_id == User.id)
    stmt = stmt.where(*conditions)
    async with _session() as s:
        res = await s.scalar(stmt)
        return int(res or 0)


# ═══════ Phase 13: Smart Reminders ═══════

REMINDER_FREE_LIMIT = 5
REMINDER_SUB_LIMIT = 20
REMINDER_FREE_HORIZON_DAYS = 30
REMINDER_SUB_HORIZON_DAYS = 180
REMINDER_PRE_ALERT_MIN_LEAD_HOURS = 4
REMINDER_PRE_ALERT_OFFSET_MINUTES = 30


def is_paid_subscriber(
    user: dict | None,
    *,
    now_utc: datetime | None = None,
) -> bool:
    """آیا کاربر اشتراک پولی فعال (غیر از free و trial) دارد؟"""
    if not user or bool(user.get("is_banned")):
        return False
    if ADMIN_TELEGRAM_ID and int(user.get("telegram_id") or 0) == int(ADMIN_TELEGRAM_ID):
        return True
    plan = str(user.get("plan") or "free").strip().lower()
    if plan in ("", "free", "trial"):
        return False
    exp = user.get("plan_expires_at")
    if not exp:
        return False
    if isinstance(exp, str):
        try:
            exp = datetime.fromisoformat(exp)
        except ValueError:
            return False
    if getattr(exp, "tzinfo", None) is None:
        exp = exp.replace(tzinfo=timezone.utc)
    else:
        exp = exp.astimezone(timezone.utc)
    now = utcnow() if now_utc is None else now_utc
    return exp > now


def _reminder_to_dict(obj: Reminder | None) -> dict | None:
    d = row_to_dict(obj)
    if d is None:
        return None
    d["pre_alert_sent"] = bool(d.get("pre_alert_sent", False))
    return d


async def count_active_reminders(user_id: int) -> int:
    uid = int(user_id)
    async with _session() as s:
        val = await s.scalar(
            select(func.count(Reminder.id)).where(
                Reminder.user_id == uid,
                Reminder.status.in_(("pending", "sending")),
            )
        )
        return int(val or 0)


async def list_active_reminders(user_id: int) -> list[dict]:
    uid = int(user_id)
    async with _session() as s:
        res = await s.execute(
            select(Reminder)
            .where(
                Reminder.user_id == uid,
                Reminder.status.in_(("pending", "sending")),
            )
            .order_by(Reminder.next_fire_at_utc.asc(), Reminder.id.asc())
        )
        return [_reminder_to_dict(r) for r in res.scalars().all()]


async def create_reminder_atomic(
    user_id: int,
    telegram_id: int,
    task_text: str,
    trigger_at_utc: datetime,
    *,
    is_subscriber: bool,
    now_utc: datetime | None = None,
) -> dict:
    """ایجاد اتمیک یادآور با بررسی سهمیه فعال، افق زمانی مجاز و پیش‌هشدار ۳۰ دقیقه‌ای برای مشترکین ویژه."""
    uid = int(user_id)
    tg_id = int(telegram_id)
    now = utcnow() if now_utc is None else now_utc
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)

    trig = trigger_at_utc
    if trig.tzinfo is None:
        trig = trig.replace(tzinfo=timezone.utc)
    else:
        trig = trig.astimezone(timezone.utc)

    lead_secs = (trig - now).total_seconds()
    if lead_secs < 60:
        raise ValueError("PAST_OR_TOO_SOON")

    max_days = REMINDER_SUB_HORIZON_DAYS if is_subscriber else REMINDER_FREE_HORIZON_DAYS
    if (trig - now) > timedelta(days=max_days):
        raise ValueError(f"HORIZON_EXCEEDED:{max_days}")

    limit = REMINDER_SUB_LIMIT if is_subscriber else REMINDER_FREE_LIMIT
    clean_task = " ".join((task_text or "").strip().split())[:300] or "یادآوری"

    pre_alert_at: datetime | None = None
    if is_subscriber and (trig - now) >= timedelta(hours=REMINDER_PRE_ALERT_MIN_LEAD_HOURS):
        pre_alert_at = trig - timedelta(minutes=REMINDER_PRE_ALERT_OFFSET_MINUTES)
    next_fire = pre_alert_at or trig

    async with _session() as s:
        active_cnt = int(
            (
                await s.scalar(
                    select(func.count(Reminder.id)).where(
                        Reminder.user_id == uid,
                        Reminder.status.in_(("pending", "sending")),
                    )
                )
            )
            or 0
        )
        if active_cnt >= limit:
            raise ValueError(f"QUOTA_EXCEEDED:{active_cnt}:{limit}")

        next_local = (
            int(
                (
                    await s.scalar(
                        select(func.coalesce(func.max(Reminder.local_id), 0)).where(
                            Reminder.user_id == uid
                        )
                    )
                )
                or 0
            )
            + 1
        )

        rem = Reminder(
            user_id=uid,
            local_id=next_local,
            telegram_id=tg_id,
            task_text=clean_task,
            trigger_at_utc=trig,
            pre_alert_at_utc=pre_alert_at,
            pre_alert_sent=False,
            next_fire_at_utc=next_fire,
            status="pending",
            created_at_utc=now,
        )
        s.add(rem)
        await s.flush()
        rem_dict = _reminder_to_dict(rem)

    try:
        from core.missions import record_mission_event

        await record_mission_event(uid, "reminder_created", by_telegram_id=False)
    except Exception as exc:
        logger.warning(f"Post-commit reminder mission hook failed (user={uid}): {exc}")

    return rem_dict


async def cancel_reminder(reminder_id: int, user_id: int) -> bool:
    """لغو اتمیک یادآور فعال متعلق به کاربر (بر اساس PK داخلی)."""
    rid = int(reminder_id)
    uid = int(user_id)
    async with _session() as s:
        res = await s.execute(
            update(Reminder)
            .where(
                Reminder.id == rid,
                Reminder.user_id == uid,
                Reminder.status.in_(("pending", "sending")),
            )
            .values(status="cancelled")
        )
        return (res.rowcount or 0) == 1


async def cancel_reminder_by_local_id(local_id: int, user_id: int) -> bool:
    """لغو اتمیک یادآور فعال بر اساس شماره‌ی اختصاصی کاربر (`local_id`)."""
    lid = int(local_id)
    uid = int(user_id)
    async with _session() as s:
        res = await s.execute(
            update(Reminder)
            .where(
                Reminder.local_id == lid,
                Reminder.user_id == uid,
                Reminder.status.in_(("pending", "sending")),
            )
            .values(status="cancelled")
        )
        return (res.rowcount or 0) == 1


async def recover_sending_reminders() -> int:
    """بازگردانی ردیف‌های نیمه‌تمام `sending` به `pending` هنگام راه‌اندازی مجدد."""
    async with _session() as s:
        res = await s.execute(
            update(Reminder)
            .where(Reminder.status == "sending")
            .values(status="pending")
        )
        return int(res.rowcount or 0)


async def claim_due_reminders(
    now_utc: datetime | None = None,
    *,
    limit: int = 25,
) -> list[dict]:
    """انتخاب و قفل دسته‌ای یادآورهای سررسید شده (`LIMIT 25`) با کمترین سربار."""
    now = utcnow() if now_utc is None else now_utc
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)
    lim = max(1, min(int(limit), 100))

    async with _session() as s:
        res = await s.execute(
            select(Reminder)
            .where(
                Reminder.status == "pending",
                Reminder.next_fire_at_utc <= now,
            )
            .order_by(Reminder.next_fire_at_utc.asc(), Reminder.id.asc())
            .limit(lim)
        )
        rows = list(res.scalars().all())
        if not rows:
            return []
        ids = [int(r.id) for r in rows]
        await s.execute(
            update(Reminder)
            .where(Reminder.id.in_(ids), Reminder.status == "pending")
            .values(status="sending")
        )
        await s.flush()
        out: list[dict] = []
        for r in rows:
            d = _reminder_to_dict(r)
            if d is not None:
                d["status"] = "sending"
                out.append(d)
        return out


async def complete_reminder_delivery(reminder_id: int, *, outcome: str) -> None:
    """ثبت وضعیت نهایی یا جابه‌جایی از پیش‌هشدار به هشدار اصلی بدون بازنویسی لغو هم‌زمان."""
    rid = int(reminder_id)
    async with _session() as s:
        if outcome == "pre_alert_done":
            rem = await s.get(Reminder, rid)
            if rem is not None and rem.status != "cancelled":
                rem.pre_alert_sent = True
                rem.next_fire_at_utc = rem.trigger_at_utc
                rem.status = "pending"
                await s.flush()
        elif outcome in ("sent", "failed"):
            await s.execute(
                update(Reminder)
                .where(Reminder.id == rid, Reminder.status != "cancelled")
                .values(status=outcome)
            )
        else:
            raise ValueError(f"Unknown delivery outcome: {outcome!r}")


async def purge_old_reminders(
    older_than_days: int = 14,
    *,
    now_utc: datetime | None = None,
) -> int:
    """پاک‌سازی ردیف‌های پایانی (`sent`/`cancelled`/`failed`) قدیمی‌تر از ۱۴ روز."""
    now = utcnow() if now_utc is None else now_utc
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)
    cutoff = now - timedelta(days=max(1, int(older_than_days)))
    async with _session() as s:
        res = await s.execute(
            delete(Reminder).where(
                Reminder.status.in_(("sent", "cancelled", "failed")),
                Reminder.trigger_at_utc < cutoff,
                Reminder.created_at_utc < cutoff,
            )
        )
        return int(res.rowcount or 0)


# ═══════ Phase 14A: Admin Content Pool ═══════

_CP_TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30))
_CP_RNG = secrets.SystemRandom()

CP_MEDIA_TYPES: frozenset[str] = frozenset(
    {"text", "photo", "video", "animation", "document", "audio", "voice"}
)
CP_STATUSES: frozenset[str] = frozenset(
    {"ai_draft", "queued", "sending", "sent", "failed", "cancelled"}
)
CP_SEGMENTS: frozenset[str] = frozenset({"all", "subscribers", "free"})
CP_MODES: frozenset[str] = frozenset({"fixed", "random"})


def _cp_as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def is_in_quiet_hours(dt_utc: datetime, start_hour: int, end_hour: int) -> bool:
    """بررسی قرار گرفتن زمان داده‌شده در بازه سکوت به وقت تهران."""
    s = int(start_hour) % 24
    e = int(end_hour) % 24
    if s == e:
        return False
    h = _cp_as_utc(dt_utc).astimezone(_CP_TEHRAN_TZ).hour
    if s < e:
        return s <= h < e
    return h >= s or h < e


def shift_out_of_quiet_hours(dt_utc: datetime, cfg: dict | object) -> datetime:
    """انتقال زمان داخل بازه سکوت به ابتدای اولین ساعت مجاز تهران و برگرداندن UTC."""
    s_raw = cfg["quiet_start_hour"] if isinstance(cfg, dict) else cfg.quiet_start_hour
    e_raw = cfg["quiet_end_hour"] if isinstance(cfg, dict) else cfg.quiet_end_hour
    s = int(s_raw) % 24
    e = int(e_raw) % 24
    dt_u = _cp_as_utc(dt_utc)
    if s == e or not is_in_quiet_hours(dt_u, s, e):
        return dt_u
    dt_t = dt_u.astimezone(_CP_TEHRAN_TZ)
    target_date = dt_t.date()
    if s > e and dt_t.hour >= s:
        target_date = target_date + timedelta(days=1)
    shifted_t = datetime(
        target_date.year, target_date.month, target_date.day, e, 0, 0, tzinfo=_CP_TEHRAN_TZ
    )
    return shifted_t.astimezone(timezone.utc)


def compute_next_send_at_utc(
    cfg: dict | object, now_utc: datetime | None = None
) -> datetime:
    """محاسبه زمان ارسال بعدی بر اساس حالت ثابت یا رندوم با رعایت ساعت سکوت تهران."""
    base = _cp_as_utc(utcnow() if now_utc is None else now_utc)
    mode = str(cfg["schedule_mode"] if isinstance(cfg, dict) else cfg.schedule_mode or "fixed")
    if mode == "random":
        min_h = int(cfg["random_min_hours"] if isinstance(cfg, dict) else cfg.random_min_hours)
        max_h = int(cfg["random_max_hours"] if isinstance(cfg, dict) else cfg.random_max_hours)
        lo = max(1, min(168, min_h))
        hi = max(lo, min(168, max_h))
        mins = _CP_RNG.randint(lo * 60, hi * 60)
        cand = base + timedelta(minutes=mins)
    else:
        iv_h = int(cfg["interval_hours"] if isinstance(cfg, dict) else cfg.interval_hours)
        iv = max(1, min(168, iv_h))
        cand = base + timedelta(hours=iv)
    return shift_out_of_quiet_hours(cand, cfg)


def _cp_config_to_dict(obj: ContentPoolConfig) -> dict:
    d = row_to_dict(obj) or {}
    d["enabled"] = bool(d.get("enabled", False))
    return d


def _cp_item_to_dict(obj: ContentPoolItem | None) -> dict | None:
    return row_to_dict(obj)


async def _ensure_cp_config_row(s: AsyncSession) -> ContentPoolConfig:
    row = await s.get(ContentPoolConfig, 1)
    if row is None:
        await s.execute(
            sqlite_insert(ContentPoolConfig)
            .values(
                id=1,
                enabled=False,
                schedule_mode="fixed",
                interval_hours=24,
                random_min_hours=12,
                random_max_hours=36,
                quiet_start_hour=23,
                quiet_end_hour=9,
                daily_cap=1,
                default_segment="all",
                next_send_at_utc=None,
                updated_at_utc=utcnow(),
            )
            .on_conflict_do_nothing(index_elements=["id"])
        )
        row = await s.get(ContentPoolConfig, 1)
    return row


async def get_content_pool_config() -> dict:
    async with _session() as s:
        row = await _ensure_cp_config_row(s)
        return _cp_config_to_dict(row)


async def update_content_pool_config(
    *, now_utc: datetime | None = None, **kwargs
) -> dict:
    """به‌روزرسانی تنظیمات صف محتوا با گاردهای بازه و جلوگیری از ارسال فوری هنگام فعال‌سازی."""
    now = utcnow() if now_utc is None else _cp_as_utc(now_utc)
    allowed = {
        "enabled",
        "schedule_mode",
        "interval_hours",
        "random_min_hours",
        "random_max_hours",
        "quiet_start_hour",
        "quiet_end_hour",
        "daily_cap",
        "default_segment",
        "next_send_at_utc",
    }
    bad = set(kwargs) - allowed
    if bad:
        raise ValueError(f"Unsupported ContentPoolConfig fields: {sorted(bad)}")

    async with _session() as s:
        row = await _ensure_cp_config_row(s)
        was_enabled = bool(row.enabled)

        if "enabled" in kwargs:
            row.enabled = bool(kwargs["enabled"])
        if "schedule_mode" in kwargs:
            m = str(kwargs["schedule_mode"] or "fixed").strip()
            row.schedule_mode = m if m in CP_MODES else "fixed"
        if "interval_hours" in kwargs:
            row.interval_hours = max(1, min(168, int(kwargs["interval_hours"])))
        if "quiet_start_hour" in kwargs:
            row.quiet_start_hour = max(0, min(23, int(kwargs["quiet_start_hour"])))
        if "quiet_end_hour" in kwargs:
            row.quiet_end_hour = max(0, min(23, int(kwargs["quiet_end_hour"])))
        if "daily_cap" in kwargs:
            row.daily_cap = max(1, min(3, int(kwargs["daily_cap"])))
        if "default_segment" in kwargs:
            seg = str(kwargs["default_segment"] or "all").strip()
            row.default_segment = seg if seg in CP_SEGMENTS else "all"

        min_passed = "random_min_hours" in kwargs
        max_passed = "random_max_hours" in kwargs
        new_min = (
            max(1, min(168, int(kwargs["random_min_hours"])))
            if min_passed
            else int(row.random_min_hours)
        )
        new_max = (
            max(1, min(168, int(kwargs["random_max_hours"])))
            if max_passed
            else int(row.random_max_hours)
        )
        if max_passed and not min_passed and new_max < new_min:
            new_min = new_max
        elif new_max < new_min:
            new_max = new_min
        row.random_min_hours = max(1, min(168, new_min))
        row.random_max_hours = max(row.random_min_hours, min(168, new_max))

        explicit_next = "next_send_at_utc" in kwargs and kwargs["next_send_at_utc"] is not None
        if "next_send_at_utc" in kwargs:
            nxt_val = kwargs["next_send_at_utc"]
            row.next_send_at_utc = _cp_as_utc(nxt_val) if nxt_val is not None else None

        if not was_enabled and bool(row.enabled) and not explicit_next:
            cur_nxt = _cp_as_utc(row.next_send_at_utc) if row.next_send_at_utc is not None else None
            if cur_nxt is None or cur_nxt <= now:
                row.next_send_at_utc = compute_next_send_at_utc(row, now)

        row.updated_at_utc = now
        await s.flush()
        return _cp_config_to_dict(row)


async def create_content_pool_item(
    media_type: str,
    text_html: str | None,
    file_id: str | None,
    target_segment: str,
    created_by: int,
    status: str = "queued",
    *,
    now_utc: datetime | None = None,
) -> dict:
    mtype = str(media_type or "").strip()
    if mtype not in CP_MEDIA_TYPES:
        raise ValueError(f"Invalid media_type: {media_type!r}")
    st = str(status or "queued").strip()
    if st not in ("queued", "ai_draft"):
        raise ValueError(f"Initial status must be 'queued' or 'ai_draft', got {status!r}")
    seg = str(target_segment or "all").strip()
    if seg not in CP_SEGMENTS:
        raise ValueError(f"Invalid target_segment: {target_segment!r}")

    clean_fid = str(file_id).strip() if file_id is not None else None
    if clean_fid == "":
        clean_fid = None
    clean_txt = str(text_html) if text_html is not None else None
    if clean_txt is not None and not clean_txt.strip():
        clean_txt = None

    if mtype == "text":
        if not clean_txt:
            raise ValueError("text item requires non-empty text_html")
        if clean_fid is not None:
            raise ValueError("text item must not set file_id")
    else:
        if not clean_fid:
            raise ValueError(f"{mtype} item requires non-empty file_id")

    now = utcnow() if now_utc is None else _cp_as_utc(now_utc)
    queued_at = now if st == "queued" else None

    async with _session() as s:
        item = ContentPoolItem(
            media_type=mtype,
            file_id=clean_fid,
            text_html=clean_txt,
            status=st,
            target_segment=seg,
            created_by=int(created_by),
            created_at_utc=now,
            queued_at_utc=queued_at,
        )
        s.add(item)
        await s.flush()
        return _cp_item_to_dict(item)


async def get_content_pool_item(item_id: int) -> dict | None:
    async with _session() as s:
        item = await s.get(ContentPoolItem, int(item_id))
        return _cp_item_to_dict(item)


def _normalize_cp_statuses(statuses: str | tuple[str, ...] | list[str]) -> tuple[str, ...]:
    if isinstance(statuses, str):
        return (statuses,)
    return tuple(str(x) for x in statuses)


async def list_content_pool_items(
    statuses: str | tuple[str, ...] | list[str],
    limit: int = 5,
    offset: int = 0,
) -> list[dict]:
    st_tuple = _normalize_cp_statuses(statuses)
    if not st_tuple:
        return []
    lim = max(1, min(100, int(limit)))
    off = max(0, int(offset))
    async with _session() as s:
        res = await s.execute(
            select(ContentPoolItem)
            .where(ContentPoolItem.status.in_(st_tuple))
            .order_by(ContentPoolItem.id.asc())
            .limit(lim)
            .offset(off)
        )
        return [_cp_item_to_dict(r) for r in res.scalars().all()]


async def count_content_pool_items(
    statuses: str | tuple[str, ...] | list[str],
) -> int:
    st_tuple = _normalize_cp_statuses(statuses)
    if not st_tuple:
        return 0
    async with _session() as s:
        val = await s.scalar(
            select(func.count(ContentPoolItem.id)).where(
                ContentPoolItem.status.in_(st_tuple)
            )
        )
        return int(val or 0)


async def update_content_pool_item_text(item_id: int, text_html: str | None) -> bool:
    iid = int(item_id)
    clean_txt = str(text_html) if text_html is not None else None
    if clean_txt is not None and not clean_txt.strip():
        clean_txt = None
    async with _session() as s:
        row = await s.get(ContentPoolItem, iid)
        if row is None or row.status not in ("queued", "ai_draft"):
            return False
        if row.media_type == "text" and not clean_txt:
            raise ValueError("text item requires non-empty text_html")
        res = await s.execute(
            update(ContentPoolItem)
            .where(
                ContentPoolItem.id == iid,
                ContentPoolItem.status.in_(("queued", "ai_draft")),
            )
            .values(text_html=clean_txt)
        )
        return (res.rowcount or 0) == 1


async def approve_content_pool_draft(
    item_id: int, *, now_utc: datetime | None = None
) -> bool:
    now = utcnow() if now_utc is None else _cp_as_utc(now_utc)
    async with _session() as s:
        res = await s.execute(
            update(ContentPoolItem)
            .where(
                ContentPoolItem.id == int(item_id),
                ContentPoolItem.status == "ai_draft",
            )
            .values(status="queued", queued_at_utc=now)
        )
        return (res.rowcount or 0) == 1


async def cancel_content_pool_item(item_id: int) -> bool:
    async with _session() as s:
        res = await s.execute(
            update(ContentPoolItem)
            .where(
                ContentPoolItem.id == int(item_id),
                ContentPoolItem.status.in_(("queued", "ai_draft")),
            )
            .values(status="cancelled")
        )
        return (res.rowcount or 0) == 1


async def has_any_queued_content_item() -> bool:
    async with _session() as s:
        val = await s.scalar(
            select(ContentPoolItem.id)
            .where(ContentPoolItem.status == "queued")
            .limit(1)
        )
        return val is not None


async def claim_next_queued_content_item(
    min_age_seconds: int = 300,
    *,
    now_utc: datetime | None = None,
) -> dict | None:
    """انتخاب و قفل اتمیک قدیمی‌ترین آیتم `queued` که بازه ۵ دقیقه‌ای بازبینی را گذرانده است."""
    now = utcnow() if now_utc is None else _cp_as_utc(now_utc)
    cutoff = now - timedelta(seconds=max(0, int(min_age_seconds)))
    async with _session() as s:
        cand = await s.scalar(
            select(ContentPoolItem)
            .where(
                ContentPoolItem.status == "queued",
                ContentPoolItem.queued_at_utc.is_not(None),
                ContentPoolItem.queued_at_utc <= cutoff,
            )
            .order_by(ContentPoolItem.queued_at_utc.asc(), ContentPoolItem.id.asc())
            .limit(1)
        )
        if cand is None:
            return None
        res = await s.execute(
            update(ContentPoolItem)
            .where(
                ContentPoolItem.id == cand.id,
                ContentPoolItem.status == "queued",
            )
            .values(status="sending")
        )
        if (res.rowcount or 0) != 1:
            return None
        d = _cp_item_to_dict(cand)
        if d is not None:
            d["status"] = "sending"
        return d


async def claim_specific_content_item(item_id: int) -> dict | None:
    """قفل اتمیک یک آیتم مشخص `queued` برای ارسال فوری (بدون انتظار ۵ دقیقه‌ای)."""
    iid = int(item_id)
    async with _session() as s:
        res = await s.execute(
            update(ContentPoolItem)
            .where(
                ContentPoolItem.id == iid,
                ContentPoolItem.status == "queued",
            )
            .values(status="sending")
        )
        if (res.rowcount or 0) != 1:
            return None
        row = await s.get(ContentPoolItem, iid)
        return _cp_item_to_dict(row)


async def finalize_content_pool_item(
    item_id: int,
    status: str,
    sent_count: int,
    failed_count: int,
    sent_at_utc: datetime | None = None,
    last_error: str | None = None,
) -> None:
    st = str(status or "").strip()
    if st not in ("sent", "failed"):
        raise ValueError(f"Final status must be 'sent' or 'failed', got {status!r}")
    err = str(last_error)[:255] if last_error else None
    sent_ts = (
        _cp_as_utc(sent_at_utc)
        if sent_at_utc is not None
        else (utcnow() if st == "sent" else None)
    )
    async with _session() as s:
        await s.execute(
            update(ContentPoolItem)
            .where(ContentPoolItem.id == int(item_id))
            .values(
                status=st,
                sent_count=max(0, int(sent_count)),
                failed_count=max(0, int(failed_count)),
                sent_at_utc=sent_ts,
                last_error=err,
            )
        )


async def count_content_pool_sent_between(
    start_utc: datetime, end_utc: datetime
) -> int:
    s_u = _cp_as_utc(start_utc)
    e_u = _cp_as_utc(end_utc)
    async with _session() as s:
        val = await s.scalar(
            select(func.count(ContentPoolItem.id)).where(
                ContentPoolItem.status == "sent",
                ContentPoolItem.sent_at_utc.is_not(None),
                ContentPoolItem.sent_at_utc >= s_u,
                ContentPoolItem.sent_at_utc < e_u,
            )
        )
        return int(val or 0)


async def recover_interrupted_content_pool_items() -> int:
    """در استارت‌آپ، آیتم‌های نیمه‌تمام `sending` را `failed` می‌کند تا ارسال تکراری رخ ندهد."""
    async with _session() as s:
        res = await s.execute(
            update(ContentPoolItem)
            .where(ContentPoolItem.status == "sending")
            .values(status="failed", last_error="interrupted_by_restart")
        )
        return int(res.rowcount or 0)


async def get_content_pool_recipients(
    segment: str, *, now_utc: datetime | None = None
) -> list[int]:
    """فهرست ساده `telegram_id`های غیرمسدود بر اساس سگمنت (all | subscribers | free)."""
    seg = str(segment or "all").strip()
    if seg not in CP_SEGMENTS:
        raise ValueError(f"Invalid segment: {segment!r}")
    now = utcnow() if now_utc is None else _cp_as_utc(now_utc)
    async with _session() as s:
        res = await s.execute(
            select(
                User.telegram_id,
                User.is_banned,
                User.plan,
                User.plan_expires_at,
            )
            .where(User.is_banned.is_(False), User.telegram_id.is_not(None))
            .order_by(User.telegram_id.asc())
        )
        rows = res.all()

    seen: set[int] = set()
    out: list[int] = []
    for tg_id, is_banned, plan, plan_exp in rows:
        if tg_id is None:
            continue
        tid = int(tg_id)
        if tid in seen:
            continue
        seen.add(tid)
        if seg == "all":
            out.append(tid)
            continue
        sub = is_paid_subscriber(
            {
                "telegram_id": tid,
                "is_banned": bool(is_banned),
                "plan": plan,
                "plan_expires_at": plan_exp,
            },
            now_utc=now,
        )
        if (seg == "subscribers" and sub) or (seg == "free" and not sub):
            out.append(tid)
    return out


# ═══════════════════════════════════════════════════
# Phase 16A: Atomic Betting Escrow & Daily Stats
# ═══════════════════════════════════════════════════

_BET_GLOBAL_MIN_STAKE = 5
_BET_MAX_CONCURRENT_PVP = 2
_TEHRAN_FIXED_TZ = timezone(timedelta(hours=3, minutes=30))


def _ensure_utc_dt(dt: datetime | None) -> datetime:
    if dt is None:
        return utcnow()
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _policy_val(policy, attr: str, default: int = 0) -> int:
    if isinstance(policy, dict):
        return int(policy.get(attr, default))
    return int(getattr(policy, attr, default))


@asynccontextmanager
async def _begin_immediate_session():
    """اجرای تراکنش SQLite با قفل فوری `BEGIN IMMEDIATE` بدون تداخل با autobegin."""
    engine = get_engine()
    async with engine.connect() as conn:
        ac = await conn.execution_options(isolation_level="AUTOCOMMIT")
        await ac.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            async with AsyncSession(bind=ac, expire_on_commit=False) as s:
                yield s
                await s.flush()
            await ac.exec_driver_sql("COMMIT")
        except Exception:
            try:
                await ac.exec_driver_sql("ROLLBACK")
            except Exception:
                pass
            raise


async def _upsert_daily_bet_stat_in_tx(
    s: AsyncSession,
    user_id: int,
    day_key: str,
    *,
    games_delta: int = 0,
    wagered_delta: int = 0,
    payout_delta: int = 0,
    net_profit_delta: int = 0,
    rake_delta: int = 0,
) -> None:
    stmt = (
        sqlite_insert(UserDailyBetStat)
        .values(
            user_id=int(user_id),
            day_key=str(day_key),
            games_played=int(games_delta),
            total_wagered=int(wagered_delta),
            total_payout=int(payout_delta),
            net_profit=int(net_profit_delta),
            rake_paid=int(rake_delta),
        )
        .on_conflict_do_update(
            index_elements=["user_id", "day_key"],
            set_={
                "games_played": UserDailyBetStat.games_played + int(games_delta),
                "total_wagered": UserDailyBetStat.total_wagered + int(wagered_delta),
                "total_payout": UserDailyBetStat.total_payout + int(payout_delta),
                "net_profit": UserDailyBetStat.net_profit + int(net_profit_delta),
                "rake_paid": UserDailyBetStat.rake_paid + int(rake_delta),
            },
        )
    )
    await s.execute(stmt)


async def _refund_session_entries_in_tx(
    s: AsyncSession,
    sess: BettingSession,
    *,
    status: str,
    now_utc: datetime,
) -> tuple[int, int]:
    entries = list(
        (
            await s.execute(
                select(BettingEntry).where(
                    BettingEntry.session_id == sess.id,
                    BettingEntry.status == "locked",
                )
            )
        )
        .scalars()
        .all()
    )
    total_ref = 0
    for ent in entries:
        amt = int(ent.stake_amount or 0)
        if amt > 0:
            await s.execute(
                update(User)
                .where(User.telegram_id == int(ent.user_id))
                .values(loyalty_points=User.loyalty_points + amt)
            )
            total_ref += amt
        ent.status = "refunded"
        ent.payout_amount = amt
        ent.settled_at_utc = now_utc

    sess.status = status
    sess.payout_total = total_ref
    sess.updated_at_utc = now_utc
    sess.settled_at_utc = now_utc
    return len(entries), total_ref


async def _forfeit_pve_session_in_tx(
    s: AsyncSession,
    sess: BettingSession,
    *,
    day_key: str,
    now_utc: datetime,
) -> None:
    entries = list(
        (
            await s.execute(
                select(BettingEntry).where(
                    BettingEntry.session_id == sess.id,
                    BettingEntry.status == "locked",
                )
            )
        )
        .scalars()
        .all()
    )
    for ent in entries:
        stake = int(ent.stake_amount or 0)
        ent.status = "settled"
        ent.payout_amount = 0
        ent.settled_at_utc = now_utc
        await _upsert_daily_bet_stat_in_tx(
            s,
            int(ent.user_id),
            day_key,
            games_delta=1,
            wagered_delta=stake,
            payout_delta=0,
            net_profit_delta=-stake,
            rake_delta=0,
        )
    sess.status = "settled"
    sess.winner_user_id = None
    sess.payout_total = 0
    sess.updated_at_utc = now_utc
    sess.settled_at_utc = now_utc


async def get_user_daily_bet_stat(user_id: int, day_key: str) -> dict:
    """دریافت آمار شرط‌بندی روزانه کاربر (بر اساس `telegram_id` و `day_key`)."""
    uid = int(user_id)
    dk = str(day_key)
    async with _session() as s:
        row = (
            await s.execute(
                select(UserDailyBetStat).where(
                    UserDailyBetStat.user_id == uid,
                    UserDailyBetStat.day_key == dk,
                )
            )
        ).scalar_one_or_none()
        if row is not None:
            return row_to_dict(row) or {}
    return {
        "user_id": uid,
        "day_key": dk,
        "games_played": 0,
        "total_wagered": 0,
        "total_payout": 0,
        "net_profit": 0,
        "rake_paid": 0,
    }


async def start_pve_betting_session(
    session_key: str,
    game_type: str,
    user_id: int,
    amount: int,
    tier_policy,
    day_key: str,
    inline_message_id: str | None = None,
    stale_pve_seconds: int = 600,
) -> dict:
    """شروع اتمیک جلسه PvE با کسر شرط و جریمه خودکار جلسه رهاشده >= ۱۰ دقیقه."""
    if isinstance(amount, bool) or int(amount) <= 0:
        return {"ok": False, "error": "invalid_amount"}
    amt = int(amount)
    uid = int(user_id)
    skey = str(session_key or "").strip()
    gtype = str(game_type or "").strip()
    if not skey or not gtype:
        return {"ok": False, "error": "invalid_session"}

    min_bet = max(1, _policy_val(tier_policy, "min_bet", _BET_GLOBAL_MIN_STAKE))
    max_bet = _policy_val(tier_policy, "max_bet", 25)
    daily_cap = _policy_val(tier_policy, "daily_net_profit_cap", 120)
    if amt < min_bet or amt > max_bet:
        return {"ok": False, "error": "stake_out_of_range"}

    now_utc = utcnow()
    try:
        async with _begin_immediate_session() as s:
            user = (
                await s.execute(select(User).where(User.telegram_id == uid))
            ).scalar_one_or_none()
            if user is None:
                return {"ok": False, "error": "user_not_found"}
            if bool(user.is_banned):
                return {"ok": False, "error": "user_banned"}

            stat = (
                await s.execute(
                    select(UserDailyBetStat).where(
                        UserDailyBetStat.user_id == uid,
                        UserDailyBetStat.day_key == str(day_key),
                    )
                )
            ).scalar_one_or_none()
            if daily_cap <= 0 or (stat is not None and int(stat.net_profit or 0) >= daily_cap):
                return {"ok": False, "error": "daily_cap_reached"}

            dup = await s.scalar(
                select(BettingSession.id).where(BettingSession.session_key == skey).limit(1)
            )
            if dup is not None:
                return {"ok": False, "error": "duplicate_session"}

            if int(user.loyalty_points or 0) < amt:
                return {"ok": False, "error": "insufficient_balance"}

            existing = (
                await s.execute(
                    select(BettingSession).where(
                        BettingSession.host_user_id == uid,
                        BettingSession.mode == "pve",
                        BettingSession.status == "active",
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                age = (now_utc - _ensure_utc_dt(existing.updated_at_utc)).total_seconds()
                if age < stale_pve_seconds:
                    return {
                        "ok": False,
                        "error": "active_pve_exists",
                        "existing_session_id": existing.id,
                    }
                await _forfeit_pve_session_in_tx(
                    s, existing, day_key=str(day_key), now_utc=now_utc
                )
                await s.flush()

            res_deb = await s.execute(
                update(User)
                .where(User.telegram_id == uid, User.loyalty_points >= amt)
                .values(loyalty_points=User.loyalty_points - amt)
                .returning(User.loyalty_points)
            )
            new_bal = res_deb.scalar_one_or_none()
            if new_bal is None:
                return {"ok": False, "error": "insufficient_balance"}

            sess = BettingSession(
                session_key=skey,
                game_type=gtype,
                mode="pve",
                host_user_id=uid,
                inline_message_id=inline_message_id,
                status="active",
                max_players=1,
                base_stake=amt,
                total_pot=amt,
                rake_percent=0,
                rake_burned=0,
                payout_total=0,
                created_at_utc=now_utc,
                updated_at_utc=now_utc,
            )
            s.add(sess)
            await s.flush()

            entry = BettingEntry(
                session_id=sess.id,
                user_id=uid,
                stake_amount=amt,
                payout_amount=0,
                status="locked",
                created_at_utc=now_utc,
            )
            s.add(entry)
            await s.flush()
            return {
                "ok": True,
                "session": row_to_dict(sess),
                "entry": row_to_dict(entry),
                "balance": int(new_bal),
            }
    except IntegrityError:
        return {"ok": False, "error": "duplicate_session"}


async def _refund_expired_user_pvp_lobbies_in_tx(
    s: AsyncSession,
    uid: int,
    *,
    now_utc: datetime,
    stale_lobby_seconds: int = 300,
) -> int:
    """بازپرداخت لابی‌های منقضی‌شده‌ای که کاربر در آن‌ها سکه قفل‌شده دارد تا سهمیه هم‌زمان کاذب پر نماند."""
    cutoff = now_utc - timedelta(seconds=int(stale_lobby_seconds))
    expired_sessions = list(
        (
            await s.execute(
                select(BettingSession)
                .join(BettingEntry, BettingEntry.session_id == BettingSession.id)
                .where(
                    BettingEntry.user_id == int(uid),
                    BettingEntry.status == "locked",
                    BettingSession.mode == "pvp",
                    BettingSession.status == "lobby",
                    BettingSession.updated_at_utc <= cutoff,
                )
            )
        )
        .scalars()
        .all()
    )
    for exp_sess in expired_sessions:
        await _refund_session_entries_in_tx(s, exp_sess, status="refunded", now_utc=now_utc)
    if expired_sessions:
        await s.flush()
    return len(expired_sessions)


async def create_pvp_betting_lobby(
    session_key: str,
    game_type: str,
    host_user_id: int,
    base_stake: int,
    rake_percent: int,
    tier_policy,
    day_key: str,
    max_players: int = 2,
    inline_message_id: str | None = None,
    stale_lobby_seconds: int = 300,
    max_concurrent_pvp: int | None = None,
) -> dict:
    """ایجاد لابی PvP با قفل مبلغ شرط میزبان و بازپرداخت خودکار لابی منقضی میزبان."""
    if isinstance(base_stake, bool) or int(base_stake) <= 0:
        return {"ok": False, "error": "invalid_amount"}
    if isinstance(max_players, bool) or int(max_players) < 2:
        return {"ok": False, "error": "invalid_max_players"}
    if isinstance(rake_percent, bool) or not (0 <= int(rake_percent) <= 50):
        return {"ok": False, "error": "invalid_rake"}

    amt = int(base_stake)
    uid = int(host_user_id)
    mplayers = int(max_players)
    rake_pct = int(rake_percent)
    skey = str(session_key or "").strip()
    gtype = str(game_type or "").strip()
    if not skey or not gtype:
        return {"ok": False, "error": "invalid_session"}

    if max_concurrent_pvp is None:
        from core.economy_settings import get_setting_int as _eco_get_int

        max_pvp = max(1, int(await _eco_get_int("max_concurrent_pvp_per_user")))
    else:
        max_pvp = max(1, int(max_concurrent_pvp))

    min_bet = max(1, _policy_val(tier_policy, "min_bet", _BET_GLOBAL_MIN_STAKE))
    max_bet = _policy_val(tier_policy, "max_bet", 25)
    daily_cap = _policy_val(tier_policy, "daily_net_profit_cap", 120)
    if amt < min_bet or amt > max_bet:
        return {"ok": False, "error": "stake_out_of_range"}

    now_utc = utcnow()
    try:
        async with _begin_immediate_session() as s:
            user = (
                await s.execute(select(User).where(User.telegram_id == uid))
            ).scalar_one_or_none()
            if user is None:
                return {"ok": False, "error": "user_not_found"}
            if bool(user.is_banned):
                return {"ok": False, "error": "user_banned"}

            stat = (
                await s.execute(
                    select(UserDailyBetStat).where(
                        UserDailyBetStat.user_id == uid,
                        UserDailyBetStat.day_key == str(day_key),
                    )
                )
            ).scalar_one_or_none()
            if daily_cap <= 0 or (stat is not None and int(stat.net_profit or 0) >= daily_cap):
                return {"ok": False, "error": "daily_cap_reached"}

            dup = await s.scalar(
                select(BettingSession.id).where(BettingSession.session_key == skey).limit(1)
            )
            if dup is not None:
                return {"ok": False, "error": "duplicate_session"}

            open_lobby = (
                await s.execute(
                    select(BettingSession).where(
                        BettingSession.host_user_id == uid,
                        BettingSession.mode == "pvp",
                        BettingSession.status == "lobby",
                    )
                )
            ).scalar_one_or_none()
            if open_lobby is not None:
                age = (now_utc - _ensure_utc_dt(open_lobby.updated_at_utc)).total_seconds()
                if age < stale_lobby_seconds:
                    return {
                        "ok": False,
                        "error": "active_lobby_exists",
                        "existing_session_id": open_lobby.id,
                    }
                await _refund_session_entries_in_tx(
                    s, open_lobby, status="refunded", now_utc=now_utc
                )
                await s.flush()

            await _refund_expired_user_pvp_lobbies_in_tx(
                s, uid, now_utc=now_utc, stale_lobby_seconds=stale_lobby_seconds
            )

            pvp_count = await s.scalar(
                select(func.count(BettingEntry.id))
                .join(BettingSession, BettingEntry.session_id == BettingSession.id)
                .where(
                    BettingEntry.user_id == uid,
                    BettingEntry.status == "locked",
                    BettingSession.mode == "pvp",
                    BettingSession.status.in_(["lobby", "active"]),
                )
            )
            if int(pvp_count or 0) >= max_pvp:
                return {"ok": False, "error": "max_pvp_reached"}

            res_deb = await s.execute(
                update(User)
                .where(User.telegram_id == uid, User.loyalty_points >= amt)
                .values(loyalty_points=User.loyalty_points - amt)
                .returning(User.loyalty_points)
            )
            new_bal = res_deb.scalar_one_or_none()
            if new_bal is None:
                return {"ok": False, "error": "insufficient_balance"}

            sess = BettingSession(
                session_key=skey,
                game_type=gtype,
                mode="pvp",
                host_user_id=uid,
                inline_message_id=inline_message_id,
                status="lobby",
                max_players=mplayers,
                base_stake=amt,
                total_pot=amt,
                rake_percent=rake_pct,
                rake_burned=0,
                payout_total=0,
                created_at_utc=now_utc,
                updated_at_utc=now_utc,
            )
            s.add(sess)
            await s.flush()

            entry = BettingEntry(
                session_id=sess.id,
                user_id=uid,
                stake_amount=amt,
                payout_amount=0,
                status="locked",
                created_at_utc=now_utc,
            )
            s.add(entry)
            await s.flush()
            return {
                "ok": True,
                "session": row_to_dict(sess),
                "entry": row_to_dict(entry),
                "balance": int(new_bal),
            }
    except IntegrityError:
        return {"ok": False, "error": "duplicate_session"}


async def join_pvp_betting_lobby(
    session_id: int,
    user_id: int,
    tier_policy,
    day_key: str,
    stale_lobby_seconds: int = 300,
    max_concurrent_pvp: int | None = None,
) -> dict:
    """ورود بازیکن به لابی PvP با گارد منقضی‌شدن لابی، سقف ظرفیت و کسر اتمیک."""
    sid = int(session_id)
    uid = int(user_id)
    if max_concurrent_pvp is None:
        from core.economy_settings import get_setting_int as _eco_get_int

        max_pvp = max(1, int(await _eco_get_int("max_concurrent_pvp_per_user")))
    else:
        max_pvp = max(1, int(max_concurrent_pvp))
    min_bet = max(1, _policy_val(tier_policy, "min_bet", _BET_GLOBAL_MIN_STAKE))
    max_bet = _policy_val(tier_policy, "max_bet", 25)
    daily_cap = _policy_val(tier_policy, "daily_net_profit_cap", 120)
    now_utc = utcnow()

    try:
        async with _begin_immediate_session() as s:
            sess = await s.get(BettingSession, sid)
            if sess is None or sess.mode != "pvp" or sess.status != "lobby":
                return {"ok": False, "error": "lobby_not_open"}

            age = (now_utc - _ensure_utc_dt(sess.updated_at_utc)).total_seconds()
            if age >= stale_lobby_seconds:
                await _refund_session_entries_in_tx(
                    s, sess, status="refunded", now_utc=now_utc
                )
                return {"ok": False, "error": "lobby_expired"}

            stake = int(sess.base_stake)
            if stake < min_bet or stake > max_bet:
                return {"ok": False, "error": "stake_out_of_range"}

            user = (
                await s.execute(select(User).where(User.telegram_id == uid))
            ).scalar_one_or_none()
            if user is None:
                return {"ok": False, "error": "user_not_found"}
            if bool(user.is_banned):
                return {"ok": False, "error": "user_banned"}

            stat = (
                await s.execute(
                    select(UserDailyBetStat).where(
                        UserDailyBetStat.user_id == uid,
                        UserDailyBetStat.day_key == str(day_key),
                    )
                )
            ).scalar_one_or_none()
            if daily_cap <= 0 or (stat is not None and int(stat.net_profit or 0) >= daily_cap):
                return {"ok": False, "error": "daily_cap_reached"}

            existing_ent = await s.scalar(
                select(BettingEntry.id)
                .where(
                    BettingEntry.session_id == sid,
                    BettingEntry.user_id == uid,
                )
                .limit(1)
            )
            if existing_ent is not None:
                return {"ok": False, "error": "already_joined"}

            locked_count = int(
                (
                    await s.scalar(
                        select(func.count(BettingEntry.id)).where(
                            BettingEntry.session_id == sid,
                            BettingEntry.status == "locked",
                        )
                    )
                )
                or 0
            )
            if locked_count >= int(sess.max_players):
                return {"ok": False, "error": "lobby_full"}

            await _refund_expired_user_pvp_lobbies_in_tx(
                s, uid, now_utc=now_utc, stale_lobby_seconds=stale_lobby_seconds
            )

            pvp_count = int(
                (
                    await s.scalar(
                        select(func.count(BettingEntry.id))
                        .join(BettingSession, BettingEntry.session_id == BettingSession.id)
                        .where(
                            BettingEntry.user_id == uid,
                            BettingEntry.status == "locked",
                            BettingSession.mode == "pvp",
                            BettingSession.status.in_(["lobby", "active"]),
                        )
                    )
                )
                or 0
            )
            if pvp_count >= max_pvp:
                return {"ok": False, "error": "max_pvp_reached"}

            res_deb = await s.execute(
                update(User)
                .where(User.telegram_id == uid, User.loyalty_points >= stake)
                .values(loyalty_points=User.loyalty_points - stake)
                .returning(User.loyalty_points)
            )
            new_bal = res_deb.scalar_one_or_none()
            if new_bal is None:
                return {"ok": False, "error": "insufficient_balance"}

            entry = BettingEntry(
                session_id=sid,
                user_id=uid,
                stake_amount=stake,
                payout_amount=0,
                status="locked",
                created_at_utc=now_utc,
            )
            s.add(entry)
            sess.total_pot = int(sess.total_pot or 0) + stake
            sess.updated_at_utc = now_utc
            await s.flush()
            return {
                "ok": True,
                "session": row_to_dict(sess),
                "entry": row_to_dict(entry),
                "balance": int(new_bal),
                "players_count": locked_count + 1,
            }
    except IntegrityError:
        return {"ok": False, "error": "already_joined"}


async def touch_betting_session(session_id: int) -> bool:
    """به‌روزرسانی `updated_at_utc` منحصراً روی جلسه فعال (مسدودسازی بازی روی جلسه منقضی‌شده)."""
    async with _session() as s:
        res = await s.execute(
            update(BettingSession)
            .where(
                BettingSession.id == int(session_id),
                BettingSession.status == "active",
            )
            .values(updated_at_utc=utcnow())
        )
        return (res.rowcount or 0) == 1


async def add_bet_stake(session_id: int, user_id: int, extra_amount: int) -> dict:
    """دو برابر کردن شرط (Double Down) منحصراً در PvE فعال و دقیقاً یک بار به اندازه `base_stake`."""
    if isinstance(extra_amount, bool) or int(extra_amount) <= 0:
        return {"ok": False, "error": "invalid_amount"}
    sid = int(session_id)
    uid = int(user_id)
    extra = int(extra_amount)
    now_utc = utcnow()

    async with _begin_immediate_session() as s:
        sess = await s.get(BettingSession, sid)
        if sess is None or sess.mode != "pve" or sess.status != "active":
            return {"ok": False, "error": "invalid_session_state"}

        entry = (
            await s.execute(
                select(BettingEntry).where(
                    BettingEntry.session_id == sid,
                    BettingEntry.user_id == uid,
                    BettingEntry.status == "locked",
                )
            )
        ).scalar_one_or_none()
        if entry is None:
            return {"ok": False, "error": "entry_not_found"}

        if int(entry.stake_amount) != int(sess.base_stake) or extra != int(sess.base_stake):
            return {"ok": False, "error": "double_down_not_allowed"}

        res_deb = await s.execute(
            update(User)
            .where(User.telegram_id == uid, User.loyalty_points >= extra)
            .values(loyalty_points=User.loyalty_points - extra)
            .returning(User.loyalty_points)
        )
        new_bal = res_deb.scalar_one_or_none()
        if new_bal is None:
            return {"ok": False, "error": "insufficient_balance"}

        entry.stake_amount = int(entry.stake_amount) + extra
        sess.total_pot = int(sess.total_pot or 0) + extra
        sess.updated_at_utc = now_utc
        await s.flush()
        return {
            "ok": True,
            "session": row_to_dict(sess),
            "entry": row_to_dict(entry),
            "balance": int(new_bal),
        }


async def activate_pvp_betting_session(session_id: int, min_players: int = 2) -> dict:
    """تبدیل اتمیک لابی PvP به حالت active پس از حضور حداقل تعداد بازیکن."""
    if isinstance(min_players, bool) or int(min_players) < 2:
        return {"ok": False, "error": "invalid_min_players"}
    sid = int(session_id)
    now_utc = utcnow()

    async with _begin_immediate_session() as s:
        sess = await s.get(BettingSession, sid)
        if sess is None or sess.mode != "pvp" or sess.status != "lobby":
            return {"ok": False, "error": "not_in_lobby"}

        locked_count = int(
            (
                await s.scalar(
                    select(func.count(BettingEntry.id)).where(
                        BettingEntry.session_id == sid,
                        BettingEntry.status == "locked",
                    )
                )
            )
            or 0
        )
        if locked_count < int(min_players):
            return {"ok": False, "error": "not_enough_players"}

        res = await s.execute(
            update(BettingSession)
            .where(
                BettingSession.id == sid,
                BettingSession.mode == "pvp",
                BettingSession.status == "lobby",
            )
            .values(status="active", updated_at_utc=now_utc)
        )
        if res.rowcount != 1:
            return {"ok": False, "error": "not_in_lobby"}

        await s.refresh(sess)
        return {"ok": True, "session": row_to_dict(sess)}


async def settle_pve_session(
    session_id: int,
    raw_payout: int,
    max_payout_cap: int,
    day_key: str,
) -> dict:
    """تسویه اتمیک PvE با سقف پرداخت، محاسبه دقیق سود خالص (حتی پس از Double Down) و ضدپرداخت مضاعف."""
    if isinstance(raw_payout, bool) or int(raw_payout) < 0:
        return {"ok": False, "error": "invalid_payout"}
    sid = int(session_id)
    payout = max(0, min(int(raw_payout), max(0, int(max_payout_cap))))
    now_utc = utcnow()

    async with _begin_immediate_session() as s:
        res = await s.execute(
            update(BettingSession)
            .where(
                BettingSession.id == sid,
                BettingSession.mode == "pve",
                BettingSession.status == "active",
            )
            .values(
                status="settled",
                payout_total=payout,
                updated_at_utc=now_utc,
                settled_at_utc=now_utc,
            )
        )
        if res.rowcount != 1:
            return {"ok": False, "error": "already_settled_or_invalid"}

        sess = await s.get(BettingSession, sid)
        entry = (
            await s.execute(
                select(BettingEntry).where(
                    BettingEntry.session_id == sid,
                    BettingEntry.status == "locked",
                )
            )
        ).scalar_one_or_none()
        if sess is None or entry is None:
            raise RuntimeError(f"Corrupt PvE session {sid}: missing locked entry")

        stake = int(entry.stake_amount)
        uid = int(entry.user_id)
        sess.winner_user_id = uid if payout > 0 else None
        entry.status = "settled"
        entry.payout_amount = payout
        entry.settled_at_utc = now_utc

        final_bal: int | None = None
        if payout > 0:
            res_u = await s.execute(
                update(User)
                .where(User.telegram_id == uid)
                .values(loyalty_points=User.loyalty_points + payout)
                .returning(User.loyalty_points)
            )
            final_bal = res_u.scalar_one_or_none()
        if final_bal is None:
            final_bal = await s.scalar(
                select(User.loyalty_points).where(User.telegram_id == uid)
            )

        db_uid = await s.scalar(select(User.id).where(User.telegram_id == uid))
        if db_uid is not None:
            win_inc = 1 if payout > stake else 0
            ts_now = now_utc.timestamp()
            await s.execute(
                sqlite_insert(UserGameStat)
                .values(
                    user_id=int(db_uid),
                    game_key=str(sess.game_type),
                    plays_count=1,
                    wins_count=win_inc,
                    last_played_at=ts_now,
                )
                .on_conflict_do_update(
                    index_elements=["user_id", "game_key"],
                    set_={
                        "plays_count": UserGameStat.plays_count + 1,
                        "wins_count": UserGameStat.wins_count + win_inc,
                        "last_played_at": ts_now,
                    },
                )
            )

        await _upsert_daily_bet_stat_in_tx(
            s,
            uid,
            str(day_key),
            games_delta=1,
            wagered_delta=stake,
            payout_delta=payout,
            net_profit_delta=payout - stake,
            rake_delta=0,
        )
        await s.flush()
        pve_result = {
            "ok": True,
            "session": row_to_dict(sess),
            "payout": payout,
            "stake": stake,
            "net_profit": payout - stake,
            "balance": int(final_bal or 0),
        }

    try:
        from core.missions import record_mission_event

        await record_mission_event(uid, "game_played", by_telegram_id=True)
        if payout > stake:
            await record_mission_event(uid, "game_won", by_telegram_id=True)
    except Exception as exc:
        logger.warning(f"Post-commit PvE mission hook failed (tg={uid}): {exc}")

    return pve_result


async def settle_pvp_session(
    session_id: int,
    winner_user_id: int,
    day_key: str,
) -> dict:
    """تسویه اتمیک PvP با کسر کارمزد از پات کل و ثبت rake_paid روی برنده."""
    sid = int(session_id)
    win_uid = int(winner_user_id)
    now_utc = utcnow()

    from core.economy_settings import get_setting_int

    live_rake_pct = await get_setting_int("pvp_rake_percent")

    async with _begin_immediate_session() as s:
        sess = await s.get(BettingSession, sid)
        if sess is None or sess.mode != "pvp" or sess.status != "active":
            return {"ok": False, "error": "already_settled_or_invalid"}

        entries = list(
            (
                await s.execute(
                    select(BettingEntry).where(
                        BettingEntry.session_id == sid,
                        BettingEntry.status == "locked",
                    )
                )
            )
            .scalars()
            .all()
        )
        if not any(int(e.user_id) == win_uid for e in entries):
            return {"ok": False, "error": "winner_not_participant"}

        total_pot = int(sess.total_pot or 0)
        rake, net_payout = calc_pvp_rake_and_payout(total_pot, live_rake_pct)

        res = await s.execute(
            update(BettingSession)
            .where(
                BettingSession.id == sid,
                BettingSession.mode == "pvp",
                BettingSession.status == "active",
            )
            .values(
                status="settled",
                winner_user_id=win_uid,
                rake_percent=live_rake_pct,
                rake_burned=rake,
                payout_total=net_payout,
                updated_at_utc=now_utc,
                settled_at_utc=now_utc,
            )
        )
        if res.rowcount != 1:
            return {"ok": False, "error": "already_settled_or_invalid"}

        winner_bal: int | None = None
        if net_payout > 0:
            res_win_bal = await s.execute(
                update(User)
                .where(User.telegram_id == win_uid)
                .values(loyalty_points=User.loyalty_points + net_payout)
                .returning(User.loyalty_points)
            )
            winner_bal = res_win_bal.scalar_one_or_none()
        if winner_bal is None:
            winner_bal = await s.scalar(
                select(User.loyalty_points).where(User.telegram_id == win_uid)
            )

        participant_ids = [int(ent.user_id) for ent in entries]
        uid_map_rows = (
            await s.execute(
                select(User.telegram_id, User.id).where(User.telegram_id.in_(participant_ids))
            )
        ).all()
        tg_to_db_uid = {int(tg): int(db_id) for tg, db_id in uid_map_rows}
        ts_now = now_utc.timestamp()

        for ent in entries:
            ent_tg = int(ent.user_id)
            stake = int(ent.stake_amount or 0)
            is_win = ent_tg == win_uid
            pay_amt = net_payout if is_win else 0
            ent.status = "settled"
            ent.payout_amount = pay_amt
            ent.settled_at_utc = now_utc
            await _upsert_daily_bet_stat_in_tx(
                s,
                ent_tg,
                str(day_key),
                games_delta=1,
                wagered_delta=stake,
                payout_delta=pay_amt,
                net_profit_delta=pay_amt - stake,
                rake_delta=rake if is_win else 0,
            )
            db_uid = tg_to_db_uid.get(ent_tg)
            if db_uid is not None:
                win_inc = 1 if is_win else 0
                await s.execute(
                    sqlite_insert(UserGameStat)
                    .values(
                        user_id=db_uid,
                        game_key=str(sess.game_type),
                        plays_count=1,
                        wins_count=win_inc,
                        last_played_at=ts_now,
                    )
                    .on_conflict_do_update(
                        index_elements=["user_id", "game_key"],
                        set_={
                            "plays_count": UserGameStat.plays_count + 1,
                            "wins_count": UserGameStat.wins_count + win_inc,
                            "last_played_at": ts_now,
                        },
                    )
                )

        await s.flush()
        pvp_result = {
            "ok": True,
            "session_id": sid,
            "winner_user_id": win_uid,
            "total_pot": total_pot,
            "rake_burned": rake,
            "payout": net_payout,
            "winner_balance": int(winner_bal or 0),
        }

    try:
        from core.missions import record_mission_event

        for part_tg_id in participant_ids:
            await record_mission_event(part_tg_id, "game_played", by_telegram_id=True)
        await record_mission_event(win_uid, "game_won", by_telegram_id=True)
    except Exception as exc:
        logger.warning(f"Post-commit PvP mission hook failed (session={sid}): {exc}")

    return pvp_result


async def refund_betting_session(session_id: int, status: str = "refunded") -> dict:
    """بازپرداخت اتمیک کل جلسه (`refunded` یا `cancelled`) بدون دستکاری `net_profit`."""
    if status not in ("refunded", "cancelled"):
        return {"ok": False, "error": "invalid_refund_status"}
    sid = int(session_id)
    now_utc = utcnow()

    async with _begin_immediate_session() as s:
        res = await s.execute(
            update(BettingSession)
            .where(
                BettingSession.id == sid,
                BettingSession.status.in_(["lobby", "active"]),
            )
            .values(status=status, updated_at_utc=now_utc, settled_at_utc=now_utc)
        )
        if res.rowcount != 1:
            return {"ok": False, "error": "already_closed"}

        sess = await s.get(BettingSession, sid)
        if sess is None:
            return {"ok": False, "error": "not_found"}
        cnt, ref_coins = await _refund_session_entries_in_tx(
            s, sess, status=status, now_utc=now_utc
        )
        await s.flush()
        return {
            "ok": True,
            "session_id": sid,
            "status": status,
            "refunded_entries": cnt,
            "refunded_coins": ref_coins,
        }


async def refund_single_lobby_entry(session_id: int, user_id: int) -> dict:
    """خروج ایمن بازیکن غیرمیزبان از لابی باز و حذف رکورد entry برای امکان ورود مجدد."""
    sid = int(session_id)
    uid = int(user_id)
    now_utc = utcnow()

    async with _begin_immediate_session() as s:
        sess = await s.get(BettingSession, sid)
        if sess is None or sess.mode != "pvp" or sess.status != "lobby":
            return {"ok": False, "error": "lobby_not_open"}
        if uid == int(sess.host_user_id):
            return {"ok": False, "error": "host_must_cancel_lobby"}

        entry = (
            await s.execute(
                select(BettingEntry).where(
                    BettingEntry.session_id == sid,
                    BettingEntry.user_id == uid,
                    BettingEntry.status == "locked",
                )
            )
        ).scalar_one_or_none()
        if entry is None:
            return {"ok": False, "error": "entry_not_found"}

        amt = int(entry.stake_amount or 0)
        if amt > 0:
            await s.execute(
                update(User)
                .where(User.telegram_id == uid)
                .values(loyalty_points=User.loyalty_points + amt)
            )
        sess.total_pot = max(0, int(sess.total_pot or 0) - amt)
        sess.updated_at_utc = now_utc
        await s.delete(entry)
        await s.flush()
        return {"ok": True, "session_id": sid, "refunded_coins": amt}


async def refund_stale_pvp_lobbies(
    max_age_seconds: int = 300,
    *,
    return_ids: bool = False,
) -> int | list[int]:
    """بازپرداخت خودکار لابی‌های PvP منقضی‌شده و بازگرداندن تعداد یا شناسه‌های بازپرداخت‌شده."""
    now_utc = utcnow()
    cutoff = now_utc - timedelta(seconds=int(max_age_seconds))
    async with _begin_immediate_session() as s:
        rows = list(
            (
                await s.execute(
                    select(BettingSession).where(
                        BettingSession.mode == "pvp",
                        BettingSession.status == "lobby",
                        BettingSession.updated_at_utc <= cutoff,
                    )
                )
            )
            .scalars()
            .all()
        )
        refunded_ids: list[int] = []
        for sess in rows:
            await _refund_session_entries_in_tx(
                s, sess, status="refunded", now_utc=now_utc
            )
            refunded_ids.append(int(sess.id))
        return refunded_ids if return_ids else len(refunded_ids)


async def refund_stale_active_pvp_sessions(
    max_age_seconds: int = 900,
    *,
    return_ids: bool = False,
) -> int | list[int]:
    """بازپرداخت خودکار بازی‌های PvP فعال و رهاشده بیش از حد مجاز."""
    now_utc = utcnow()
    cutoff = now_utc - timedelta(seconds=int(max_age_seconds))
    async with _begin_immediate_session() as s:
        rows = list(
            (
                await s.execute(
                    select(BettingSession).where(
                        BettingSession.mode == "pvp",
                        BettingSession.status == "active",
                        BettingSession.updated_at_utc <= cutoff,
                    )
                )
            )
            .scalars()
            .all()
        )
        refunded_ids: list[int] = []
        for sess in rows:
            await _refund_session_entries_in_tx(
                s, sess, status="refunded", now_utc=now_utc
            )
            refunded_ids.append(int(sess.id))
        return refunded_ids if return_ids else len(refunded_ids)


async def recover_interrupted_betting_sessions(
    stale_pve_seconds: int = 600,
    day_key: str | None = None,
) -> dict:
    """
    بازیابی ایمن جلسات شرط‌بندی باز مانده پس از ری‌استارت سرور:
    • تمام لابی‌ها و PvPهای فعال -> بازپرداخت کامل
    • PvE فعال < ۱۰ دقیقه -> بازپرداخت (قطع ناگهانی وسط بازی)
    • PvE فعال >= ۱۰ دقیقه -> جریمه (از قبل رها شده بود)
    """
    now_utc = utcnow()
    dk = str(day_key or now_utc.astimezone(_TEHRAN_FIXED_TZ).strftime("%Y-%m-%d"))
    refunded_sessions = 0
    forfeited_stale_pve = 0
    refunded_coins = 0

    async with _begin_immediate_session() as s:
        rows = list(
            (
                await s.execute(
                    select(BettingSession).where(
                        BettingSession.status.in_(["lobby", "active"])
                    )
                )
            )
            .scalars()
            .all()
        )
        for sess in rows:
            if sess.status == "lobby" or sess.mode == "pvp":
                _, coins = await _refund_session_entries_in_tx(
                    s, sess, status="refunded", now_utc=now_utc
                )
                refunded_sessions += 1
                refunded_coins += coins
            elif sess.mode == "pve" and sess.status == "active":
                age = (now_utc - _ensure_utc_dt(sess.updated_at_utc)).total_seconds()
                if age < stale_pve_seconds:
                    _, coins = await _refund_session_entries_in_tx(
                        s, sess, status="refunded", now_utc=now_utc
                    )
                    refunded_sessions += 1
                    refunded_coins += coins
                else:
                    await _forfeit_pve_session_in_tx(
                        s, sess, day_key=dk, now_utc=now_utc
                    )
                    forfeited_stale_pve += 1

    logger.info(
        "Betting recovery: refunded_sessions=%d, forfeited_stale_pve=%d, refunded_coins=%d",
        refunded_sessions,
        forfeited_stale_pve,
        refunded_coins,
    )
    return {
        "refunded_sessions": refunded_sessions,
        "forfeited_stale_pve": forfeited_stale_pve,
        "refunded_coins": refunded_coins,
    }


async def add_muted_user(
    user_id: int,
    chat_id: int,
    target_tg_id: int,
    target_label: str = "",
    chat_title: str = "",
) -> bool:
    """ثبت یا به‌روزرسانی ایمن و idempotent سکوت کاربر در یک چت مشخص."""
    uid = int(user_id)
    cid = int(chat_id)
    tid = int(target_tg_id)
    lbl = str(target_label or "")[:128]
    ctitle = str(chat_title or "")[:128]
    async with _session() as s:
        stmt = (
            sqlite_insert(MutedUser)
            .values(
                user_id=uid,
                chat_id=cid,
                target_tg_id=tid,
                target_label=lbl,
                chat_title=ctitle,
                created_at=utcnow(),
            )
            .on_conflict_do_update(
                index_elements=["user_id", "chat_id", "target_tg_id"],
                set_={
                    "target_label": lbl,
                    "chat_title": ctitle,
                },
            )
        )
        await s.execute(stmt)
        return True


async def remove_muted_user(
    user_id: int,
    chat_id: int,
    target_tg_id: int,
) -> bool:
    """حذف سکوت کاربر در چت مشخص؛ اگر وجود داشت True برمی‌گرداند."""
    async with _session() as s:
        res = await s.execute(
            delete(MutedUser).where(
                MutedUser.user_id == int(user_id),
                MutedUser.chat_id == int(chat_id),
                MutedUser.target_tg_id == int(target_tg_id),
            )
        )
        return bool(res.rowcount and int(res.rowcount) > 0)


async def list_muted_users(
    user_id: int,
    chat_id: int | None = None,
) -> list[MutedUser]:
    """لیست کاربران سایلنت‌شده برای یک اکانت (اختیاری محدود به یک چت)."""
    async with _session() as s:
        stmt = select(MutedUser).where(MutedUser.user_id == int(user_id))
        if chat_id is not None:
            stmt = stmt.where(MutedUser.chat_id == int(chat_id))
        stmt = stmt.order_by(MutedUser.id.desc())
        res = await s.execute(stmt)
        return list(res.scalars().all())


_LAST_WHISPER_PURGE_MONO: float = 0.0
_WHISPER_RETENTION_DAYS: int = 14
_WHISPER_PURGE_INTERVAL_SECONDS: float = 3600.0
_WHISPER_RECENT_MAX: int = 8
_WHISPER_SNOOPER_MAX_STORED: int = 100


def generate_whisper_public_key() -> str:
    """تولید کلید عمومی کوتاه و غیرقابل‌حدس ۱۲کاراکتری امن برای URL و callback."""
    return secrets.token_urlsafe(9)[:12]


async def get_user_by_username(username: str) -> dict | None:
    """بازیابی کاربر بر اساس یوزرنیم تلگرام بدون حساسیت به حروف کوچک و بزرگ."""
    uname = str(username or "").strip().lstrip("@").lower()
    if not uname:
        return None
    async with _session() as s:
        res = await s.execute(
            select(User)
            .where(func.lower(User.username) == uname)
            .order_by(User.id.asc())
            .limit(1)
        )
        return row_to_dict(res.scalar_one_or_none())


async def resolve_whisper_recipient_tg_id_by_username(
    username: str,
    *,
    sender_telegram_id: int | None = None,
) -> int | None:
    """یافتن شناسه تلگرام گیرنده برای ارسال نوتیف پی‌وی از روی users یا مخاطبین اخیر."""
    uname = str(username or "").strip().lstrip("@").lower()
    if not uname:
        return None
    u = await get_user_by_username(uname)
    if u is not None and u.get("telegram_id"):
        return int(u["telegram_id"])
    async with _session() as s:
        conds = [
            func.lower(WhisperRecentRecipient.target_username) == uname,
            WhisperRecentRecipient.target_telegram_id.is_not(None),
        ]
        if sender_telegram_id is not None:
            tid = await s.scalar(
                select(WhisperRecentRecipient.target_telegram_id)
                .where(
                    *conds,
                    WhisperRecentRecipient.sender_telegram_id == int(sender_telegram_id),
                )
                .order_by(WhisperRecentRecipient.updated_at.desc(), WhisperRecentRecipient.id.desc())
                .limit(1)
            )
            if tid:
                return int(tid)
        tid = await s.scalar(
            select(WhisperRecentRecipient.target_telegram_id)
            .where(*conds)
            .order_by(WhisperRecentRecipient.updated_at.desc(), WhisperRecentRecipient.id.desc())
            .limit(1)
        )
        return int(tid) if tid else None


async def create_whisper_message(
    sender_user_id: int,
    sender_tg_id: int,
    sender_name: str,
    target_tg_id: int | None,
    target_label: str,
    body: str,
    *,
    public_key: str | None = None,
    sender_username: str | None = None,
    target_username: str | None = None,
    target_name: str | None = None,
    chat_id: int | None = None,
    message_id: int | None = None,
    inline_message_id: str | None = None,
) -> WhisperMessage:
    """ایجاد نجوا با کلید عمومی یکتای کوتاه و پاک‌سازی زمان‌بندی‌شده پیام‌های قدیمی‌تر از ۱۴ روز."""
    global _LAST_WHISPER_PURGE_MONO
    import time as _time

    now_mono = _time.monotonic()
    should_purge = (now_mono - _LAST_WHISPER_PURGE_MONO) >= _WHISPER_PURGE_INTERVAL_SECONDS
    cutoff_dt = utcnow() - timedelta(days=_WHISPER_RETENTION_DAYS)

    uid = int(sender_user_id)
    stg = int(sender_tg_id)
    ttg = int(target_tg_id) if (target_tg_id is not None and int(target_tg_id) > 0) else None
    ttg_legacy = ttg if ttg is not None else 0
    suname = (sender_username or "").strip().lstrip("@")[:64] or None
    sname = str(sender_name or "")[:64]
    tuname = (target_username or "").strip().lstrip("@")[:64] or None
    tname = str(target_name if target_name is not None else (target_label or ""))[:64]
    tlabel = str(target_label or tname or (f"@{tuname}" if tuname else ""))[:64]
    msg_body = str(body or "")
    cid = int(chat_id) if chat_id is not None else None
    mid = int(message_id) if message_id is not None else None
    imid = str(inline_message_id)[:128] if inline_message_id else None

    for _attempt in range(3):
        pk = str(public_key or "").strip()[:24] if (_attempt == 0 and public_key) else generate_whisper_public_key()
        try:
            async with _session() as s:
                if should_purge:
                    await s.execute(
                        delete(WhisperMessage).where(WhisperMessage.created_at < cutoff_dt)
                    )
                    _LAST_WHISPER_PURGE_MONO = now_mono
                    should_purge = False
                row = WhisperMessage(
                    token=pk[:16],
                    public_key=pk,
                    sender_user_id=uid,
                    sender_tg_id=stg,
                    sender_username=suname,
                    sender_name=sname,
                    target_tg_id=ttg_legacy,
                    target_telegram_id=ttg,
                    target_username=tuname,
                    target_name=tname,
                    target_label=tlabel,
                    body=msg_body,
                    read_count=0,
                    chat_id=cid,
                    message_id=mid,
                    inline_message_id=imid,
                    status="active",
                    read_at=None,
                    snoopers_json="[]",
                    created_at=utcnow(),
                )
                s.add(row)
                await s.flush()
                await s.refresh(row)
                return row
        except IntegrityError:
            if public_key:
                raise
            continue
    raise RuntimeError("Failed to allocate unique whisper public_key")


async def materialize_whisper_message(
    *,
    public_key: str,
    sender_user_id: int | None,
    sender_tg_id: int,
    sender_username: str | None,
    sender_name: str,
    target_telegram_id: int | None,
    target_username: str | None,
    target_name: str,
    body: str,
    inline_message_id: str | None = None,
    chat_id: int | None = None,
    message_id: int | None = None,
    created_at: datetime | None = None,
) -> tuple[WhisperMessage | None, bool]:
    """درج idempotent پیش‌نویس اینلاین نجوا در SQLite بدون خطای مسابقه (race-safe)."""
    pk = str(public_key or "").strip()[:24]
    if not pk:
        return None, False
    stg = int(sender_tg_id)
    ttg = int(target_telegram_id) if (target_telegram_id is not None and int(target_telegram_id) > 0) else None
    ttg_legacy = ttg if ttg is not None else 0
    suname = (sender_username or "").strip().lstrip("@")[:64] or None
    sname = str(sender_name or "")[:64]
    tuname = (target_username or "").strip().lstrip("@")[:64] or None
    tname = str(target_name or (f"@{tuname}" if tuname else "مخاطب"))[:64]
    imid = str(inline_message_id)[:128] if inline_message_id else None
    cid = int(chat_id) if chat_id is not None else None
    mid = int(message_id) if message_id is not None else None
    created_dt = created_at or utcnow()

    async with _session() as s:
        uid = int(sender_user_id) if sender_user_id is not None else None
        if uid is None:
            uid = await s.scalar(select(User.id).where(User.telegram_id == stg))
        if uid is None:
            return None, False

        stmt = (
            sqlite_insert(WhisperMessage)
            .values(
                token=pk[:16],
                public_key=pk,
                sender_user_id=uid,
                sender_tg_id=stg,
                sender_username=suname,
                sender_name=sname,
                target_tg_id=ttg_legacy,
                target_telegram_id=ttg,
                target_username=tuname,
                target_name=tname,
                target_label=tname,
                body=str(body or ""),
                read_count=0,
                chat_id=cid,
                message_id=mid,
                inline_message_id=imid,
                status="active",
                read_at=None,
                snoopers_json="[]",
                created_at=created_dt,
            )
            .on_conflict_do_nothing()
        )
        res = await s.execute(stmt)
        created_now = bool(res.rowcount and int(res.rowcount) > 0)
        row = await s.scalar(
            select(WhisperMessage).where(
                or_(WhisperMessage.public_key == pk, WhisperMessage.token == pk)
            )
        )
        if row is not None:
            changed = False
            if imid and not row.inline_message_id:
                row.inline_message_id = imid
                changed = True
            if cid is not None and mid is not None and row.chat_id is None and row.message_id is None:
                row.chat_id = cid
                row.message_id = mid
                changed = True
            if changed:
                await s.flush()
            await s.refresh(row)
        return row, created_now


async def get_whisper_by_key(key: str) -> WhisperMessage | None:
    """بازیابی نجوا بر اساس public_key یا token (با حفظ حساسیت حروف)."""
    k = str(key or "").strip()
    if not k:
        return None
    async with _session() as s:
        res = await s.execute(
            select(WhisperMessage).where(
                or_(
                    WhisperMessage.public_key == k,
                    WhisperMessage.token == k,
                    WhisperMessage.token == k.lower(),
                )
            )
        )
        return res.scalar_one_or_none()


async def get_whisper_by_token(token: str) -> WhisperMessage | None:
    """بازیابی نجوا بر اساس توکن/کلید (سازگاری با فاز ۲۳)."""
    return await get_whisper_by_key(token)


async def delete_whisper_by_token(token: str) -> bool:
    """حذف نجوا بر اساس توکن/کلید (برای rollback هنگام خطای تحویل)."""
    k = str(token or "").strip()
    if not k:
        return False
    async with _session() as s:
        res = await s.execute(
            delete(WhisperMessage).where(
                or_(
                    WhisperMessage.public_key == k,
                    WhisperMessage.token == k,
                    WhisperMessage.token == k.lower(),
                )
            )
        )
        return bool(res.rowcount and int(res.rowcount) > 0)


async def set_whisper_message_coords(
    key: str,
    *,
    chat_id: int | None = None,
    message_id: int | None = None,
    inline_message_id: str | None = None,
) -> WhisperMessage | None:
    """ثبت یا backfill مختصات پیام اصلی نجوا بدون بازنویسی روی پیام‌های دیگر."""
    k = str(key or "").strip()
    if not k:
        return None
    async with _session() as s:
        row = await s.scalar(
            select(WhisperMessage).where(
                or_(
                    WhisperMessage.public_key == k,
                    WhisperMessage.token == k,
                    WhisperMessage.token == k.lower(),
                )
            )
        )
        if row is None:
            return None
        changed = False
        if inline_message_id and not row.inline_message_id:
            row.inline_message_id = str(inline_message_id)[:128]
            changed = True
        if chat_id is not None and message_id is not None and row.chat_id is None and row.message_id is None:
            row.chat_id = int(chat_id)
            row.message_id = int(message_id)
            changed = True
        if changed:
            await s.flush()
        await s.refresh(row)
        return row


async def mark_whisper_read(
    key: str,
    *,
    target_telegram_id: int,
    target_username: str | None = None,
    target_name: str = "",
) -> tuple[WhisperMessage | None, bool]:
    """ثبت خوانده‌شدن نجوا (تنظیم read_at فقط در اولین خواندن + backfill شناسه گیرنده)."""
    k = str(key or "").strip()
    if not k:
        return None, False
    tid = int(target_telegram_id)
    clean_un = (target_username or "").strip().lstrip("@")[:64] or None
    clean_name = str(target_name or "").strip()[:64]
    async with _session() as s:
        row = await s.scalar(
            select(WhisperMessage).where(
                or_(
                    WhisperMessage.public_key == k,
                    WhisperMessage.token == k,
                    WhisperMessage.token == k.lower(),
                )
            )
        )
        if row is None or row.status == "expired":
            return row, False
        was_first_read = row.read_at is None
        if was_first_read:
            row.read_at = utcnow()
        if row.target_telegram_id is None:
            row.target_telegram_id = tid
            row.target_tg_id = tid
        if clean_un and (not row.target_username or row.target_username.lower() == clean_un.lower()):
            row.target_username = clean_un
        if clean_name and not clean_name.startswith("@") and (
            not row.target_name or row.target_name.startswith("@") or row.target_name.isdigit()
        ):
            row.target_name = clean_name
            if not row.target_label or row.target_label.startswith("@") or row.target_label.isdigit():
                row.target_label = clean_name
        row.read_count = int(row.read_count or 0) + 1
        await s.flush()
        await s.refresh(row)
        return row, was_first_read


async def increment_whisper_read_count(token: str) -> int:
    """افزایش اتمیک شمارنده خواندن نجوا (سازگاری با تست‌های پایه)."""
    k = str(token or "").strip()
    if not k:
        return 0
    async with _session() as s:
        res = await s.execute(
            update(WhisperMessage)
            .where(
                or_(
                    WhisperMessage.public_key == k,
                    WhisperMessage.token == k,
                    WhisperMessage.token == k.lower(),
                )
            )
            .values(read_count=WhisperMessage.read_count + 1)
            .returning(WhisperMessage.read_count)
        )
        return int(res.scalar_one_or_none() or 0)


async def record_whisper_snooper(
    key: str,
    *,
    user_id: int,
    name: str,
) -> tuple[WhisperMessage | None, bool, int]:
    """ثبت یکتای فضول (جدیدترین اول، با سقف امن JSON) و بازگرداندن (سطر، جدید_بود، تعداد)."""
    k = str(key or "").strip()
    if not k:
        return None, False, 0
    uid = int(user_id)
    clean_name = str(name or "کاربر").strip()[:48] or "کاربر"
    async with _session() as s:
        row = await s.scalar(
            select(WhisperMessage).where(
                or_(
                    WhisperMessage.public_key == k,
                    WhisperMessage.token == k,
                    WhisperMessage.token == k.lower(),
                )
            )
        )
        if row is None or row.status == "expired":
            return row, False, 0
        try:
            raw_list = json.loads(row.snoopers_json or "[]")
            if not isinstance(raw_list, list):
                raw_list = []
        except (ValueError, TypeError):
            raw_list = []

        cleaned: list[dict] = []
        seen_uids: set[int] = set()
        existed = False
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            try:
                item_uid = int(item.get("uid"))
            except (TypeError, ValueError):
                continue
            if item_uid == uid:
                existed = True
                continue
            if item_uid not in seen_uids:
                seen_uids.add(item_uid)
                cleaned.append({"uid": item_uid, "name": str(item.get("name") or "کاربر")[:48]})

        new_list = [{"uid": uid, "name": clean_name}] + cleaned
        new_list = new_list[:_WHISPER_SNOOPER_MAX_STORED]
        row.snoopers_json = json.dumps(new_list, ensure_ascii=False)
        await s.flush()
        await s.refresh(row)
        return row, (not existed), len(new_list)


async def mark_whisper_expired(key: str) -> bool:
    """علامت‌گذاری نجوا به عنوان منقضی‌شده در دیتابیس."""
    k = str(key or "").strip()
    if not k:
        return False
    async with _session() as s:
        res = await s.execute(
            update(WhisperMessage)
            .where(
                or_(
                    WhisperMessage.public_key == k,
                    WhisperMessage.token == k,
                    WhisperMessage.token == k.lower(),
                ),
                WhisperMessage.status != "expired",
            )
            .values(status="expired")
        )
        return bool(res.rowcount and int(res.rowcount) > 0)


async def list_expired_active_whispers(
    *,
    now_utc: datetime | None = None,
    limit: int = 50,
) -> list[WhisperMessage]:
    """فهرست نجواهای فعالی که مهلت ۱۲ساعته (خوانده‌شده) یا ۳روزه (نخوانده) آن‌ها گذشته است."""
    now = now_utc or utcnow()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)
    read_cutoff = now - timedelta(hours=12)
    unread_cutoff = now - timedelta(days=3)
    async with _session() as s:
        res = await s.execute(
            select(WhisperMessage)
            .where(
                WhisperMessage.status == "active",
                or_(
                    and_(
                        WhisperMessage.read_at.is_not(None),
                        WhisperMessage.read_at <= read_cutoff,
                    ),
                    and_(
                        WhisperMessage.read_at.is_(None),
                        WhisperMessage.created_at <= unread_cutoff,
                    ),
                ),
            )
            .order_by(WhisperMessage.created_at.asc())
            .limit(max(1, int(limit)))
        )
        return list(res.scalars().all())


async def list_whisper_recent_recipients(
    sender_telegram_id: int,
    *,
    limit: int = _WHISPER_RECENT_MAX,
) -> list[dict]:
    """فهرست حداکثر ۸ مخاطب اخیر نجوا برای یک فرستنده، مرتب از جدیدترین به قدیمی‌ترین."""
    stg = int(sender_telegram_id)
    async with _session() as s:
        res = await s.execute(
            select(WhisperRecentRecipient)
            .where(WhisperRecentRecipient.sender_telegram_id == stg)
            .order_by(
                WhisperRecentRecipient.updated_at.desc(),
                WhisperRecentRecipient.id.desc(),
            )
            .limit(max(1, int(limit)))
        )
        return [row_to_dict(r) for r in res.scalars().all()]


async def upsert_whisper_recent_recipient(
    sender_telegram_id: int,
    *,
    target_telegram_id: int | None = None,
    target_username: str | None = None,
    target_name: str = "",
) -> None:
    """ثبت یا به‌روزرسانی یک مخاطب در لیست ۸تایی اخیر فرستنده با زمان‌سنج یکنواخت و حذف قدیمی‌ترین."""
    stg = int(sender_telegram_id)
    tid = int(target_telegram_id) if (target_telegram_id is not None and int(target_telegram_id) > 0) else None
    uname = (target_username or "").strip().lstrip("@")[:64] or None
    uname_low = uname.lower() if uname else None
    tname = str(target_name or "").strip()[:64]
    if tid is None and uname_low is None:
        return

    match_clauses = []
    if tid is not None:
        match_clauses.append(WhisperRecentRecipient.target_telegram_id == tid)
    if uname_low is not None:
        match_clauses.append(func.lower(WhisperRecentRecipient.target_username) == uname_low)

    async with _session() as s:
        max_ts = await s.scalar(
            select(func.max(WhisperRecentRecipient.updated_at)).where(
                WhisperRecentRecipient.sender_telegram_id == stg
            )
        )
        now_dt = utcnow()
        if max_ts is not None:
            if isinstance(max_ts, str):
                max_ts = datetime.fromisoformat(max_ts)
            if max_ts.tzinfo is None:
                max_ts = max_ts.replace(tzinfo=timezone.utc)
            if now_dt <= max_ts:
                now_dt = max_ts + timedelta(microseconds=1)

        matches = list(
            (
                await s.execute(
                    select(WhisperRecentRecipient)
                    .where(
                        WhisperRecentRecipient.sender_telegram_id == stg,
                        or_(*match_clauses),
                    )
                    .order_by(
                        WhisperRecentRecipient.updated_at.desc(),
                        WhisperRecentRecipient.id.desc(),
                    )
                )
            )
            .scalars()
            .all()
        )

        if matches:
            primary = matches[0]
            best_tid = tid or primary.target_telegram_id
            if best_tid is None:
                for extra in matches[1:]:
                    if extra.target_telegram_id is not None:
                        best_tid = extra.target_telegram_id
                        break
            best_uname = uname or primary.target_username
            if best_uname is None:
                for extra in matches[1:]:
                    if extra.target_username:
                        best_uname = extra.target_username
                        break
            best_name = primary.target_name or ""
            for cand in [tname] + [m.target_name for m in matches]:
                c = str(cand or "").strip()[:64]
                if not c:
                    continue
                if not best_name or (best_name.startswith("@") and not c.startswith("@")):
                    best_name = c
            if not best_name:
                best_name = f"@{best_uname}" if best_uname else str(best_tid or "مخاطب")

            primary.target_telegram_id = best_tid
            primary.target_username = best_uname
            primary.target_name = best_name[:64]
            primary.updated_at = now_dt
            for dup in matches[1:]:
                await s.delete(dup)
        else:
            fallback_name = tname or (f"@{uname}" if uname else str(tid or "مخاطب"))
            s.add(
                WhisperRecentRecipient(
                    sender_telegram_id=stg,
                    target_telegram_id=tid,
                    target_username=uname,
                    target_name=fallback_name[:64],
                    updated_at=now_dt,
                )
            )
        await s.flush()

        top_ids = list(
            (
                await s.execute(
                    select(WhisperRecentRecipient.id)
                    .where(WhisperRecentRecipient.sender_telegram_id == stg)
                    .order_by(
                        WhisperRecentRecipient.updated_at.desc(),
                        WhisperRecentRecipient.id.desc(),
                    )
                    .limit(_WHISPER_RECENT_MAX)
                )
            )
            .scalars()
            .all()
        )
        if top_ids:
            await s.execute(
                delete(WhisperRecentRecipient).where(
                    WhisperRecentRecipient.sender_telegram_id == stg,
                    WhisperRecentRecipient.id.notin_(top_ids),
                )
            )


async def backfill_whisper_recent_recipient_id(
    sender_telegram_id: int,
    *,
    target_telegram_id: int,
    target_username: str | None = None,
    target_name: str = "",
) -> None:
    """تکمیل target_telegram_id در مخاطبین اخیر فرستنده هنگام اولین خواندن گیرنده (بدون به‌هم‌زدن ترتیب)."""
    stg = int(sender_telegram_id)
    tid = int(target_telegram_id)
    uname = (target_username or "").strip().lstrip("@")[:64] or None
    uname_low = uname.lower() if uname else None
    tname = str(target_name or "").strip()[:64]
    if tid <= 0:
        return
    match_clauses = [WhisperRecentRecipient.target_telegram_id == tid]
    if uname_low:
        match_clauses.append(
            and_(
                WhisperRecentRecipient.target_telegram_id.is_(None),
                func.lower(WhisperRecentRecipient.target_username) == uname_low,
            )
        )
    async with _session() as s:
        rows = list(
            (
                await s.execute(
                    select(WhisperRecentRecipient).where(
                        WhisperRecentRecipient.sender_telegram_id == stg,
                        or_(*match_clauses),
                    )
                )
            )
            .scalars()
            .all()
        )
        for r in rows:
            if r.target_telegram_id is None:
                r.target_telegram_id = tid
            if uname and not r.target_username:
                r.target_username = uname
            if tname and not tname.startswith("@") and (
                not r.target_name or r.target_name.startswith("@") or r.target_name.isdigit()
            ):
                r.target_name = tname
        await s.flush()


# ═══════ Auto-Joiner Scheduled Leaves (Phase 25) ═══════


def _normalize_raw_peer_id(raw_id: int) -> int:
    """نرمال‌سازی آیدی کانال/گروه به شناسه مثبت بدون پیشوند علامت‌دار (-100 یا -)."""
    val = int(raw_id)
    s = str(val)
    if s.startswith("-100") and len(s) > 4:
        return int(s[4:])
    return abs(val)


def _as_utc_dt(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


async def create_joiner_scheduled_leaves(
    user_id: int,
    telegram_id: int,
    entries: list[dict],
    leave_at: datetime,
    source_bot_id: int | None = None,
) -> list[JoinerScheduledLeave]:
    """ثبت زمان‌بندی لفت خودکار کانال‌ها/گروه‌های تازه‌عضوشده همراه deduplication ردیف pending."""
    if not entries:
        return []
    leave_utc = _as_utc_dt(leave_at)
    now = utcnow()
    saved_ids: list[int] = []

    async with _session() as s:
        for ent in entries:
            raw_pid = ent.get("peer_id")
            if raw_pid is None:
                continue
            canon_pid = _normalize_raw_peer_id(int(raw_pid))
            if canon_pid <= 0:
                continue
            ah_raw = ent.get("access_hash")
            ah = int(ah_raw) if ah_raw is not None else None
            ptype = "chat" if str(ent.get("peer_type") or "") == "chat" else "channel"
            title = str(ent.get("title") or "")[:128]
            src_bot = int(source_bot_id) if source_bot_id is not None else None

            existing = await s.scalar(
                select(JoinerScheduledLeave)
                .where(
                    JoinerScheduledLeave.user_id == int(user_id),
                    JoinerScheduledLeave.peer_id == canon_pid,
                    JoinerScheduledLeave.status == "pending",
                )
                .order_by(JoinerScheduledLeave.id.desc())
                .limit(1)
            )
            if existing is not None:
                if _as_utc_dt(existing.leave_at) < leave_utc:
                    existing.leave_at = leave_utc
                if ah is not None:
                    existing.access_hash = ah
                existing.peer_type = ptype
                if title:
                    existing.chat_title = title
                if src_bot is not None:
                    existing.source_bot_id = src_bot
                await s.flush()
                saved_ids.append(int(existing.id))
            else:
                obj = JoinerScheduledLeave(
                    user_id=int(user_id),
                    telegram_id=int(telegram_id),
                    peer_id=canon_pid,
                    access_hash=ah,
                    peer_type=ptype,
                    chat_title=title,
                    source_bot_id=src_bot,
                    leave_at=leave_utc,
                    status="pending",
                    attempts=0,
                    last_error=None,
                    created_at=now,
                )
                s.add(obj)
                await s.flush()
                saved_ids.append(int(obj.id))

        if not saved_ids:
            return []
        res = await s.execute(
            select(JoinerScheduledLeave)
            .where(JoinerScheduledLeave.id.in_(saved_ids))
            .order_by(JoinerScheduledLeave.id.asc())
        )
        rows = list(res.scalars().all())
        for r in rows:
            s.expunge(r)
        return rows


async def count_pending_joiner_leaves(user_id: int) -> int:
    """تعداد لفت‌های در انتظار برای یک کاربر."""
    async with _session() as s:
        cnt = await s.scalar(
            select(func.count(JoinerScheduledLeave.id)).where(
                JoinerScheduledLeave.user_id == int(user_id),
                JoinerScheduledLeave.status == "pending",
            )
        )
        return int(cnt or 0)


async def cancel_pending_joiner_leaves(user_id: int) -> int:
    """لغو همه‌ی لفت‌های زمان‌بندی‌شده‌ی در انتظار یک کاربر."""
    async with _session() as s:
        res = await s.execute(
            update(JoinerScheduledLeave)
            .where(
                JoinerScheduledLeave.user_id == int(user_id),
                JoinerScheduledLeave.status == "pending",
            )
            .values(status="cancelled")
        )
        return int(res.rowcount or 0)


async def cancel_pending_joiner_leaves_for_bot(user_id: int, source_bot_id: int) -> int:
    """لغو لفت‌های در انتظار مربوط به یک رباتِ مبدأ مشخص."""
    if not source_bot_id:
        return 0
    async with _session() as s:
        res = await s.execute(
            update(JoinerScheduledLeave)
            .where(
                JoinerScheduledLeave.user_id == int(user_id),
                JoinerScheduledLeave.source_bot_id == int(source_bot_id),
                JoinerScheduledLeave.status == "pending",
            )
            .values(status="cancelled")
        )
        return int(res.rowcount or 0)


async def cancel_pending_joiner_leaves_for_peers(user_id: int, peer_ids: list[int]) -> int:
    """لغو لفت‌های در انتظار برای فهرستی از شناسه‌های کانال/گروه."""
    norm_ids = sorted({
        _normalize_raw_peer_id(int(pid))
        for pid in (peer_ids or [])
        if pid is not None and _normalize_raw_peer_id(int(pid)) > 0
    })
    if not norm_ids:
        return 0
    async with _session() as s:
        res = await s.execute(
            update(JoinerScheduledLeave)
            .where(
                JoinerScheduledLeave.user_id == int(user_id),
                JoinerScheduledLeave.peer_id.in_(norm_ids),
                JoinerScheduledLeave.status == "pending",
            )
            .values(status="cancelled")
        )
        return int(res.rowcount or 0)


async def recover_leaving_joiner_tasks() -> int:
    """بازگردانی ردیف‌های نیمه‌تمام `leaving` به `pending` هنگام راه‌اندازی مجدد."""
    async with _session() as s:
        res = await s.execute(
            update(JoinerScheduledLeave)
            .where(JoinerScheduledLeave.status == "leaving")
            .values(status="pending")
        )
        return int(res.rowcount or 0)


async def claim_due_joiner_leaves(
    now_utc: datetime | None = None,
    *,
    limit: int = 15,
) -> list[JoinerScheduledLeave]:
    """انتخاب و قفل دسته‌ای ردیف‌های سررسید شده (`pending` -> `leaving`)."""
    now = utcnow() if now_utc is None else _as_utc_dt(now_utc)
    lim = max(1, min(int(limit), 100))

    async with _session() as s:
        res = await s.execute(
            select(JoinerScheduledLeave)
            .where(
                JoinerScheduledLeave.status == "pending",
                JoinerScheduledLeave.leave_at <= now,
            )
            .order_by(JoinerScheduledLeave.leave_at.asc(), JoinerScheduledLeave.id.asc())
            .limit(lim)
        )
        rows = list(res.scalars().all())
        if not rows:
            return []
        ids = [int(r.id) for r in rows]
        await s.execute(
            update(JoinerScheduledLeave)
            .where(
                JoinerScheduledLeave.id.in_(ids),
                JoinerScheduledLeave.status == "pending",
            )
            .values(status="leaving")
        )
        await s.flush()
        for r in rows:
            r.status = "leaving"
            s.expunge(r)
        return rows


async def mark_joiner_leave_result(
    leave_id: int,
    status: str,
    *,
    leave_at: datetime | None = None,
    last_error: str | None = None,
    increment_attempts: bool = False,
) -> None:
    """به‌روزرسانی وضعیت پس از اجرای لفت خودکار (همراه پشتیبانی از تاخیر FloodWait)."""
    vals: dict = {"status": str(status)}
    if leave_at is not None:
        vals["leave_at"] = _as_utc_dt(leave_at)
    if last_error is not None:
        vals["last_error"] = str(last_error)[:256]
    if increment_attempts:
        vals["attempts"] = JoinerScheduledLeave.attempts + 1
    async with _session() as s:
        await s.execute(
            update(JoinerScheduledLeave)
            .where(JoinerScheduledLeave.id == int(leave_id))
            .values(**vals)
        )


async def purge_old_joiner_leaves(
    days: int = 7,
    *,
    now_utc: datetime | None = None,
) -> int:
    """پاک‌سازی ردیف‌های پایانی (`left`/`cancelled`/`failed`) قدیمی‌تر از `days` روز."""
    now = utcnow() if now_utc is None else _as_utc_dt(now_utc)
    cutoff = now - timedelta(days=max(1, int(days)))
    async with _session() as s:
        res = await s.execute(
            delete(JoinerScheduledLeave).where(
                JoinerScheduledLeave.status.in_(("left", "cancelled", "failed")),
                JoinerScheduledLeave.created_at < cutoff,
            )
        )
        return int(res.rowcount or 0)


async def list_user_storage_target_ids(user_id: int) -> set[int]:
    """فهرست شناسه‌های عددی غیرخالی مسیرهای ذخیره‌سازی کاربر برای محافظت در برابر خروج اشتباهی."""
    async with _session() as s:
        res = await s.execute(
            select(StorageTarget.target_id).where(
                StorageTarget.user_id == int(user_id),
                StorageTarget.target_id.isnot(None),
            )
        )
        return {int(tid) for tid in res.scalars().all() if tid is not None}


# ═══════ VIP Scheduled Auto-Backup (Phase 33B) ═══════

AUTO_BACKUP_MAX_ACTIVE: int = 3
AUTO_BACKUP_VALID_INTERVALS: tuple[int, ...] = (24, 72, 168)
_AB_FILTER_KEYS: tuple[str, ...] = ("text", "photos", "videos", "gifs", "stickers")
_AB_UNSET = object()


def is_active_vip(user: dict | None, *, now_utc: datetime | None = None) -> bool:
    """آیا کاربر اشتراک فعال در سطح ویژه (VIP) یا دسترسی ادمین دارد؟"""
    if not user or bool(user.get("is_banned")) or not bool(user.get("is_active", True)):
        return False
    if ADMIN_TELEGRAM_ID and int(user.get("telegram_id") or 0) == int(ADMIN_TELEGRAM_ID):
        return True
    if not is_paid_subscriber(user, now_utc=now_utc):
        return False
    tier = str(user.get("tier_slug") or "").strip().lower()
    plan = str(user.get("plan") or "").strip().lower()
    return tier == "vip" or plan == "vip"


def normalize_auto_backup_filters(raw: dict | None) -> dict[str, bool]:
    """نرمال‌سازی امن فلگ‌های فیلتر بکاپ خودکار."""
    src = raw if isinstance(raw, dict) else {}
    out = {
        "text": bool(src.get("text", True)),
        "photos": bool(src.get("photos", False)),
        "videos": bool(src.get("videos", False)),
        "gifs": bool(src.get("gifs", False)),
        "stickers": bool(src.get("stickers", False)),
    }
    if not any(out.values()):
        out["text"] = True
    return out


def _auto_backup_to_dict(obj: AutoBackupSchedule | None) -> dict | None:
    d = row_to_dict(obj)
    if d is None:
        return None
    d["filters_json"] = normalize_auto_backup_filters(d.get("filters_json"))
    d["is_active"] = bool(d.get("is_active", True))
    d["fail_count"] = int(d.get("fail_count") or 0)
    d["last_msg_id"] = int(d.get("last_msg_id") or 0)
    d["interval_hours"] = int(d.get("interval_hours") or 24)
    return d


async def list_auto_backup_schedules(owner_id: int) -> list[dict]:
    """فهرست زمان‌بندی‌های بکاپ خودکار یک کاربر."""
    async with _session() as s:
        res = await s.execute(
            select(AutoBackupSchedule)
            .where(AutoBackupSchedule.owner_id == int(owner_id))
            .order_by(AutoBackupSchedule.id.asc())
        )
        return [_auto_backup_to_dict(row) for row in res.scalars().all()]


async def count_active_auto_backup_schedules(owner_id: int) -> int:
    """شمارش زمان‌بندی‌های فعال کاربر (سقف ۳ مورد)."""
    async with _session() as s:
        val = await s.scalar(
            select(func.count(AutoBackupSchedule.id)).where(
                AutoBackupSchedule.owner_id == int(owner_id),
                AutoBackupSchedule.is_active.is_(True),
            )
        )
        return int(val or 0)


async def get_auto_backup_schedule(
    schedule_id: int,
    *,
    owner_id: int | None = None,
) -> dict | None:
    """دریافت یک زمان‌بندی بکاپ خودکار (با بررسی اختیاری مالک)."""
    conds = [AutoBackupSchedule.id == int(schedule_id)]
    if owner_id is not None:
        conds.append(AutoBackupSchedule.owner_id == int(owner_id))
    async with _session() as s:
        res = await s.execute(select(AutoBackupSchedule).where(*conds))
        return _auto_backup_to_dict(res.scalar_one_or_none())


async def get_auto_backup_schedule_by_source(
    owner_id: int,
    source_chat_id: int,
) -> dict | None:
    """جست‌وجوی زمان‌بندی بکاپ براساس مبدأ برای جلوگیری از ثبت تکراری."""
    async with _session() as s:
        res = await s.execute(
            select(AutoBackupSchedule).where(
                AutoBackupSchedule.owner_id == int(owner_id),
                AutoBackupSchedule.source_chat_id == int(source_chat_id),
            )
        )
        return _auto_backup_to_dict(res.scalar_one_or_none())


async def create_auto_backup_schedule(
    owner_id: int,
    *,
    source_chat_id: int,
    source_title: str,
    dest_chat_id: int | None = None,
    dest_title: str = "",
    interval_hours: int = 24,
    filters: dict | None = None,
    next_run_at: datetime | None = None,
    now_utc: datetime | None = None,
) -> dict:
    """ایجاد زمان‌بندی جدید بکاپ خودکار با اعمال سقف ۳ تایی و جلوگیری از تکرار/حلقه."""
    uid = int(owner_id)
    src_id = int(source_chat_id)
    dst_id = int(dest_chat_id) if dest_chat_id is not None else None
    hrs = int(interval_hours)
    if hrs not in AUTO_BACKUP_VALID_INTERVALS:
        raise ValueError("invalid_interval")
    if dst_id is not None and dst_id == src_id:
        raise ValueError("same_source_and_dest")

    now = utcnow() if now_utc is None else _as_utc_dt(now_utc)
    nxt = (now + timedelta(hours=hrs)) if next_run_at is None else _as_utc_dt(next_run_at)
    norm_filters = normalize_auto_backup_filters(filters)

    try:
        async with _session() as s:
            existing = await s.scalar(
                select(AutoBackupSchedule.id).where(
                    AutoBackupSchedule.owner_id == uid,
                    AutoBackupSchedule.source_chat_id == src_id,
                )
            )
            if existing is not None:
                raise ValueError("duplicate_source")

            active_cnt = int(
                await s.scalar(
                    select(func.count(AutoBackupSchedule.id)).where(
                        AutoBackupSchedule.owner_id == uid,
                        AutoBackupSchedule.is_active.is_(True),
                    )
                )
                or 0
            )
            if active_cnt >= AUTO_BACKUP_MAX_ACTIVE:
                raise ValueError("max_active_schedules")

            row = AutoBackupSchedule(
                owner_id=uid,
                source_chat_id=src_id,
                source_title=str(source_title or src_id)[:255],
                dest_chat_id=dst_id,
                dest_title=str(dest_title or "")[:255],
                interval_hours=hrs,
                filters_json=norm_filters,
                last_msg_id=0,
                next_run_at=nxt,
                last_run_at=None,
                is_active=True,
                fail_count=0,
                last_error=None,
                created_at=now,
            )
            s.add(row)
            await s.flush()
            return _auto_backup_to_dict(row)
    except IntegrityError as exc:
        raise ValueError("duplicate_source") from exc


async def update_auto_backup_schedule(
    schedule_id: int,
    owner_id: int,
    *,
    dest_chat_id: int | None | object = _AB_UNSET,
    dest_title: str | object = _AB_UNSET,
    interval_hours: int | object = _AB_UNSET,
    filters: dict | object = _AB_UNSET,
    is_active: bool | object = _AB_UNSET,
    now_utc: datetime | None = None,
) -> dict | None:
    """به‌روزرسانی فیلدهای مجاز یک زمان‌بندی بکاپ خودکار با حفظ محدودیت‌ها."""
    uid = int(owner_id)
    sid = int(schedule_id)
    now = utcnow() if now_utc is None else _as_utc_dt(now_utc)
    async with _session() as s:
        res = await s.execute(
            select(AutoBackupSchedule).where(
                AutoBackupSchedule.id == sid,
                AutoBackupSchedule.owner_id == uid,
            )
        )
        row = res.scalar_one_or_none()
        if row is None:
            return None

        if dest_chat_id is not _AB_UNSET:
            new_dst = int(dest_chat_id) if dest_chat_id is not None else None
            if new_dst is not None and new_dst == int(row.source_chat_id):
                raise ValueError("same_source_and_dest")
            row.dest_chat_id = new_dst
        if dest_title is not _AB_UNSET:
            row.dest_title = str(dest_title or "")[:255]
        if interval_hours is not _AB_UNSET:
            hrs = int(interval_hours)
            if hrs not in AUTO_BACKUP_VALID_INTERVALS:
                raise ValueError("invalid_interval")
            row.interval_hours = hrs
            base_t = _as_utc_dt(row.last_run_at) if row.last_run_at else now
            cand_next = base_t + timedelta(hours=hrs)
            row.next_run_at = cand_next if cand_next > now else (now + timedelta(hours=hrs))
        if filters is not _AB_UNSET:
            row.filters_json = normalize_auto_backup_filters(
                filters if isinstance(filters, dict) else None
            )
        if is_active is not _AB_UNSET:
            want_active = bool(is_active)
            if want_active and not bool(row.is_active):
                active_cnt = int(
                    await s.scalar(
                        select(func.count(AutoBackupSchedule.id)).where(
                            AutoBackupSchedule.owner_id == uid,
                            AutoBackupSchedule.is_active.is_(True),
                        )
                    )
                    or 0
                )
                if active_cnt >= AUTO_BACKUP_MAX_ACTIVE:
                    raise ValueError("max_active_schedules")
                row.fail_count = 0
                row.last_error = None
                if _as_utc_dt(row.next_run_at) <= now:
                    row.next_run_at = now + timedelta(hours=int(row.interval_hours or 24))
            row.is_active = want_active
        await s.flush()
        return _auto_backup_to_dict(row)


async def delete_auto_backup_schedule(schedule_id: int, owner_id: int) -> bool:
    """حذف یک زمان‌بندی بکاپ خودکار."""
    async with _session() as s:
        res = await s.execute(
            delete(AutoBackupSchedule).where(
                AutoBackupSchedule.id == int(schedule_id),
                AutoBackupSchedule.owner_id == int(owner_id),
            )
        )
        return int(res.rowcount or 0) > 0


async def list_due_auto_backup_schedules(
    *,
    now_utc: datetime | None = None,
    limit: int = 20,
) -> list[dict]:
    """فهرست زمان‌بندی‌های فعال سررسیدشده برای اجرا توسط صف پس‌زمینه."""
    now = utcnow() if now_utc is None else _as_utc_dt(now_utc)
    async with _session() as s:
        res = await s.execute(
            select(AutoBackupSchedule)
            .where(
                AutoBackupSchedule.is_active.is_(True),
                AutoBackupSchedule.next_run_at <= now,
            )
            .order_by(AutoBackupSchedule.next_run_at.asc(), AutoBackupSchedule.id.asc())
            .limit(max(1, int(limit)))
        )
        return [_auto_backup_to_dict(row) for row in res.scalars().all()]


async def mark_auto_backup_run_success(
    schedule_id: int,
    *,
    last_msg_id: int,
    next_run_at: datetime,
    run_at: datetime | None = None,
) -> None:
    """ثبت اجرای موفق و پیش‌برد نشانگر پیام (`last_msg_id`) پس از تحویل کامل."""
    now = utcnow() if run_at is None else _as_utc_dt(run_at)
    nxt = _as_utc_dt(next_run_at)
    async with _session() as s:
        res = await s.execute(
            select(AutoBackupSchedule).where(AutoBackupSchedule.id == int(schedule_id))
        )
        row = res.scalar_one_or_none()
        if row is None:
            return
        row.last_msg_id = max(int(row.last_msg_id or 0), int(last_msg_id or 0))
        row.last_run_at = now
        row.next_run_at = nxt
        row.fail_count = 0
        row.last_error = None


async def mark_auto_backup_no_new_messages(
    schedule_id: int,
    *,
    next_run_at: datetime,
    last_msg_id: int | None = None,
    run_at: datetime | None = None,
) -> None:
    """پیش‌برد بی‌صدای نوبت بعدی در حالت بدون پیام جدید مطابق فیلترها."""
    now = utcnow() if run_at is None else _as_utc_dt(run_at)
    nxt = _as_utc_dt(next_run_at)
    async with _session() as s:
        res = await s.execute(
            select(AutoBackupSchedule).where(AutoBackupSchedule.id == int(schedule_id))
        )
        row = res.scalar_one_or_none()
        if row is None:
            return
        if last_msg_id is not None:
            row.last_msg_id = max(int(row.last_msg_id or 0), int(last_msg_id))
        row.last_run_at = now
        row.next_run_at = nxt
        row.fail_count = 0
        row.last_error = None


async def mark_auto_backup_run_failure(
    schedule_id: int,
    *,
    error_text: str,
    next_run_at: datetime | None = None,
    pause_on_threshold: int = 3,
    now_utc: datetime | None = None,
) -> dict:
    """ثبت خطا و توقف خودکار زمان‌بندی در رسیدن خطاهای متوالی به سقف مجاز."""
    now = utcnow() if now_utc is None else _as_utc_dt(now_utc)
    async with _session() as s:
        res = await s.execute(
            select(AutoBackupSchedule).where(AutoBackupSchedule.id == int(schedule_id))
        )
        row = res.scalar_one_or_none()
        if row is None:
            return {"fail_count": 0, "paused": False}
        new_cnt = int(row.fail_count or 0) + 1
        row.fail_count = new_cnt
        row.last_error = str(error_text or "error")[:250]
        paused = new_cnt >= int(pause_on_threshold)
        if paused:
            row.is_active = False
        elif next_run_at is not None:
            row.next_run_at = _as_utc_dt(next_run_at)
        else:
            row.next_run_at = now + timedelta(minutes=15)
        return {"fail_count": new_cnt, "paused": paused}


async def pause_auto_backup_schedule_vip_expired(schedule_id: int) -> None:
    """توقف بی‌صدای زمان‌بندی در صورت اتمام اشتراک VIP کاربر."""
    async with _session() as s:
        await s.execute(
            update(AutoBackupSchedule)
            .where(AutoBackupSchedule.id == int(schedule_id))
            .values(is_active=False)
        )


# ═══════════════════════════════════════════════════════════════════
# چالش رایگان و دوطرفه کارت کاپلی/رفاقتی (Phase 35 — `.کارت`)
# ═══════════════════════════════════════════════════════════════════

CARD_CHALLENGE_MAX_ACTIVE = 5
CARD_CHALLENGE_COOLDOWN_SECONDS = 60
CARD_CHALLENGE_RESET_DAYS = 14


def _card_strike_hours(strike_count: int) -> int:
    if strike_count <= 1:
        return 24
    if strike_count == 2:
        return 12
    return 6


def _card_challenge_to_dict(row: CardChallenge) -> dict:
    return {
        "id": int(row.id),
        "owner_id": int(row.owner_id),
        "partner_id": int(row.partner_id),
        "owner_name": str(row.owner_name or ""),
        "partner_name": str(row.partner_name or ""),
        "owner_nickname": row.owner_nickname,
        "partner_nickname": row.partner_nickname,
        "mode": str(row.mode or "couple"),
        "status": str(row.status or "pending"),
        "owner_tickets": int(row.owner_tickets or 0),
        "partner_tickets": int(row.partner_tickets or 0),
        "owner_strikes": int(row.owner_strikes or 0),
        "partner_strikes": int(row.partner_strikes or 0),
        "owner_cards_received": int(row.owner_cards_received or 0),
        "partner_cards_received": int(row.partner_cards_received or 0),
        "challenge_score": int(row.challenge_score or 0),
        "last_card_at": _as_utc_dt(row.last_card_at) if row.last_card_at else None,
        "owner_last_ticket_at": _as_utc_dt(row.owner_last_ticket_at) if row.owner_last_ticket_at else None,
        "partner_last_ticket_at": _as_utc_dt(row.partner_last_ticket_at) if row.partner_last_ticket_at else None,
        "open_panel_offender_id": int(row.open_panel_offender_id) if row.open_panel_offender_id is not None else None,
        "open_panel_victim_id": int(row.open_panel_victim_id) if row.open_panel_victim_id is not None else None,
        "open_panel_deadline": _as_utc_dt(row.open_panel_deadline) if row.open_panel_deadline else None,
        "open_panel_inline_msg_id": row.open_panel_inline_msg_id,
        "open_panel_chat_id": int(row.open_panel_chat_id) if row.open_panel_chat_id is not None else None,
        "open_panel_msg_id": int(row.open_panel_msg_id) if row.open_panel_msg_id is not None else None,
        "open_panel_last_updated_at": _as_utc_dt(row.open_panel_last_updated_at) if row.open_panel_last_updated_at else None,
        "created_at": _as_utc_dt(row.created_at) if row.created_at else None,
    }


def _card_quote_to_dict(row: CardQuote) -> dict:
    return {
        "id": int(row.id),
        "challenge_id": int(row.challenge_id),
        "giver_id": int(row.giver_id),
        "offender_id": int(row.offender_id),
        "note": str(row.note or ""),
        "replied_text": str(row.replied_text or ""),
        "consumed_ticket": bool(row.consumed_ticket),
        "created_at": _as_utc_dt(row.created_at) if row.created_at else None,
    }


def _maybe_apply_clean_reset(row: CardChallenge, now: datetime) -> bool:
    """بازنشانی استرایک‌ها پس از ۱۴ روز بدون کارت جدید و بدون پرونده باز."""
    if str(row.status or "") != "active":
        return False
    if row.open_panel_offender_id is not None:
        return False
    if row.last_card_at is None:
        return False
    if (now - _as_utc_dt(row.last_card_at)) < timedelta(days=CARD_CHALLENGE_RESET_DAYS):
        return False
    if int(row.owner_strikes or 0) == 0 and int(row.partner_strikes or 0) == 0:
        return False
    row.owner_strikes = 0
    row.partner_strikes = 0
    return True


def _expire_panel_row_if_due(row: CardChallenge, now: datetime) -> dict | None:
    """بستن اتمیک پرونده باز پس از سررسید مهلت و کسر ۱۰ امتیاز چالش (Option B)."""
    if str(row.status or "") != "active":
        return None
    if row.open_panel_offender_id is None or row.open_panel_deadline is None:
        return None
    dl = _as_utc_dt(row.open_panel_deadline)
    if dl is None or now < dl:
        return None
    captured = {
        "challenge_id": int(row.id),
        "offender_id": int(row.open_panel_offender_id),
        "victim_id": int(row.open_panel_victim_id) if row.open_panel_victim_id is not None else None,
        "deadline": dl,
        "inline_msg_id": row.open_panel_inline_msg_id,
        "chat_id": int(row.open_panel_chat_id) if row.open_panel_chat_id is not None else None,
        "msg_id": int(row.open_panel_msg_id) if row.open_panel_msg_id is not None else None,
        "mode": str(row.mode or "couple"),
    }
    row.challenge_score = int(row.challenge_score or 0) - 10
    row.open_panel_offender_id = None
    row.open_panel_victim_id = None
    row.open_panel_deadline = None
    row.open_panel_inline_msg_id = None
    row.open_panel_chat_id = None
    row.open_panel_msg_id = None
    row.open_panel_last_updated_at = now
    captured["challenge"] = _card_challenge_to_dict(row)
    return captured


async def create_or_reinvite_card_challenge(
    owner_id: int,
    partner_id: int,
    *,
    owner_name: str = "",
    partner_name: str = "",
    mode: str = "couple",
    now_utc: datetime | None = None,
) -> dict:
    """ساخت یا بازفعال‌سازی چالش `.کارت` با کنترل سقف ۵ تایی و جلوگیری از جفت معکوس."""
    o_id = int(owner_id)
    p_id = int(partner_id)
    if o_id <= 0 or p_id <= 0 or o_id == p_id:
        return {"ok": False, "error": "self_invite"}
    norm_mode = "couple" if str(mode or "couple").strip().lower() == "couple" else "friend"
    o_name = str(owner_name or "").strip()[:120]
    p_name = str(partner_name or "").strip()[:120]
    now = utcnow() if now_utc is None else _as_utc_dt(now_utc)

    async with _session() as s:
        rev_res = await s.execute(
            select(CardChallenge).where(
                CardChallenge.owner_id == p_id,
                CardChallenge.partner_id == o_id,
                CardChallenge.status.in_(("active", "pending")),
            )
        )
        rev = rev_res.scalar_one_or_none()
        if rev is not None:
            return {
                "ok": False,
                "error": "reverse_exists",
                "challenge": _card_challenge_to_dict(rev),
            }

        own_res = await s.execute(
            select(CardChallenge).where(
                CardChallenge.owner_id == o_id,
                CardChallenge.partner_id == p_id,
            )
        )
        existing = own_res.scalar_one_or_none()
        if existing is not None and str(existing.status) in ("active", "pending"):
            return {
                "ok": False,
                "error": "already_exists",
                "challenge": _card_challenge_to_dict(existing),
            }

        cnt_res = await s.execute(
            select(func.count(CardChallenge.id)).where(
                CardChallenge.owner_id == o_id,
                CardChallenge.status.in_(("active", "pending")),
            )
        )
        active_count = int(cnt_res.scalar_one() or 0)
        if active_count >= CARD_CHALLENGE_MAX_ACTIVE:
            return {"ok": False, "error": "max_challenges"}

        if existing is not None:
            existing.owner_name = o_name or existing.owner_name
            existing.partner_name = p_name or existing.partner_name
            existing.owner_nickname = None
            existing.partner_nickname = None
            existing.mode = norm_mode
            existing.status = "pending"
            existing.owner_tickets = 0
            existing.partner_tickets = 0
            existing.owner_strikes = 0
            existing.partner_strikes = 0
            existing.owner_cards_received = 0
            existing.partner_cards_received = 0
            existing.challenge_score = 0
            existing.last_card_at = None
            existing.owner_last_ticket_at = None
            existing.partner_last_ticket_at = None
            existing.open_panel_offender_id = None
            existing.open_panel_victim_id = None
            existing.open_panel_deadline = None
            existing.open_panel_inline_msg_id = None
            existing.open_panel_chat_id = None
            existing.open_panel_msg_id = None
            existing.open_panel_last_updated_at = None
            existing.created_at = now
            await s.flush()
            return {"ok": True, "challenge": _card_challenge_to_dict(existing)}

        row = CardChallenge(
            owner_id=o_id,
            partner_id=p_id,
            owner_name=o_name,
            partner_name=p_name,
            mode=norm_mode,
            status="pending",
            created_at=now,
        )
        s.add(row)
        await s.flush()
        return {"ok": True, "challenge": _card_challenge_to_dict(row)}


async def update_card_challenge_mode(
    challenge_id: int,
    owner_id: int,
    mode: str,
) -> dict | None:
    """تغییر حالت دعوت‌نامه (`couple`/`friend`) توسط فرستنده تا قبل از تایید طرف مقابل."""
    norm_mode = "couple" if str(mode or "").strip().lower() == "couple" else "friend"
    async with _session() as s:
        res = await s.execute(
            select(CardChallenge).where(CardChallenge.id == int(challenge_id))
        )
        row = res.scalar_one_or_none()
        if row is None or int(row.owner_id) != int(owner_id) or row.status != "pending":
            return None
        row.mode = norm_mode
        await s.flush()
        return _card_challenge_to_dict(row)


async def respond_card_challenge_invite(
    challenge_id: int,
    responder_tg_id: int,
    *,
    accept: bool,
    responder_name: str = "",
) -> dict:
    """قبول یا رد دعوت‌نامه چالش صرفاً توسط کاربر دعوت‌شده (`partner_id`)."""
    r_id = int(responder_tg_id)
    async with _session() as s:
        res = await s.execute(
            select(CardChallenge).where(CardChallenge.id == int(challenge_id))
        )
        row = res.scalar_one_or_none()
        if row is None:
            return {"ok": False, "error": "not_found"}
        if int(row.partner_id) != r_id:
            return {"ok": False, "error": "not_partner", "challenge": _card_challenge_to_dict(row)}
        if row.status != "pending":
            return {"ok": False, "error": "not_pending", "challenge": _card_challenge_to_dict(row)}
        if responder_name:
            row.partner_name = str(responder_name).strip()[:120]
        if accept:
            rev_res = await s.execute(
                select(CardChallenge).where(
                    CardChallenge.owner_id == int(row.partner_id),
                    CardChallenge.partner_id == int(row.owner_id),
                    CardChallenge.status.in_(("active", "pending")),
                )
            )
            if rev_res.scalar_one_or_none() is not None:
                row.status = "ended"
                await s.flush()
                return {"ok": False, "error": "reverse_exists", "challenge": _card_challenge_to_dict(row)}
            row.status = "active"
        else:
            row.status = "ended"
        await s.flush()
        return {"ok": True, "challenge": _card_challenge_to_dict(row)}


async def get_card_challenge_by_id(
    challenge_id: int,
    *,
    now_utc: datetime | None = None,
    expire_due: bool = True,
) -> dict | None:
    now = utcnow() if now_utc is None else _as_utc_dt(now_utc)
    async with _session() as s:
        res = await s.execute(
            select(CardChallenge).where(CardChallenge.id == int(challenge_id))
        )
        row = res.scalar_one_or_none()
        if row is None:
            return None
        if expire_due:
            _expire_panel_row_if_due(row, now)
        _maybe_apply_clean_reset(row, now)
        return _card_challenge_to_dict(row)


async def get_active_card_challenge_between(
    uid_a: int,
    uid_b: int,
    *,
    now_utc: datetime | None = None,
) -> dict | None:
    a = int(uid_a)
    b = int(uid_b)
    if a <= 0 or b <= 0 or a == b:
        return None
    now = utcnow() if now_utc is None else _as_utc_dt(now_utc)
    async with _session() as s:
        res = await s.execute(
            select(CardChallenge).where(
                CardChallenge.status == "active",
                or_(
                    and_(CardChallenge.owner_id == a, CardChallenge.partner_id == b),
                    and_(CardChallenge.owner_id == b, CardChallenge.partner_id == a),
                ),
            )
        )
        row = res.scalar_one_or_none()
        if row is None:
            return None
        _expire_panel_row_if_due(row, now)
        _maybe_apply_clean_reset(row, now)
        return _card_challenge_to_dict(row)


async def get_current_card_challenge_between(
    uid_a: int,
    uid_b: int,
    *,
    now_utc: datetime | None = None,
) -> dict | None:
    """دریافت چالش فعال یا در انتظار بین دو کاربر همراه با انقضای تنبل پنل منقضی‌شده."""
    a = int(uid_a)
    b = int(uid_b)
    if a <= 0 or b <= 0 or a == b:
        return None
    now = utcnow() if now_utc is None else _as_utc_dt(now_utc)
    async with _session() as s:
        res = await s.execute(
            select(CardChallenge).where(
                CardChallenge.status.in_(("active", "pending")),
                or_(
                    and_(CardChallenge.owner_id == a, CardChallenge.partner_id == b),
                    and_(CardChallenge.owner_id == b, CardChallenge.partner_id == a),
                ),
            )
        )
        row = res.scalar_one_or_none()
        if row is None:
            return None
        _expire_panel_row_if_due(row, now)
        _maybe_apply_clean_reset(row, now)
        return _card_challenge_to_dict(row)


async def list_user_card_challenges(
    tg_id: int,
    *,
    now_utc: datetime | None = None,
) -> list[dict]:
    uid = int(tg_id)
    now = utcnow() if now_utc is None else _as_utc_dt(now_utc)
    async with _session() as s:
        res = await s.execute(
            select(CardChallenge)
            .where(
                CardChallenge.status.in_(("active", "pending")),
                or_(
                    CardChallenge.owner_id == uid,
                    CardChallenge.partner_id == uid,
                ),
            )
            .order_by(CardChallenge.status.asc(), CardChallenge.id.desc())
        )
        rows = res.scalars().all()
        for row in rows:
            _expire_panel_row_if_due(row, now)
            _maybe_apply_clean_reset(row, now)
        return [_card_challenge_to_dict(row) for row in rows]


async def end_card_challenge(challenge_id: int, actor_tg_id: int) -> dict:
    """پایان دادن به چالش توسط مالک یا پارتنر و پاکسازی وضعیت پنل باز."""
    a_id = int(actor_tg_id)
    async with _session() as s:
        res = await s.execute(
            select(CardChallenge).where(CardChallenge.id == int(challenge_id))
        )
        row = res.scalar_one_or_none()
        if row is None:
            return {"ok": False, "error": "not_found"}
        if a_id not in (int(row.owner_id), int(row.partner_id)):
            return {"ok": False, "error": "not_participant"}
        if row.status == "ended":
            return {"ok": False, "error": "already_ended", "challenge": _card_challenge_to_dict(row)}
        row.status = "ended"
        row.open_panel_offender_id = None
        row.open_panel_victim_id = None
        row.open_panel_deadline = None
        row.open_panel_inline_msg_id = None
        row.open_panel_chat_id = None
        row.open_panel_msg_id = None
        row.open_panel_last_updated_at = None
        await s.flush()
        return {"ok": True, "challenge": _card_challenge_to_dict(row)}


async def apply_card_challenge_strike(
    challenge_id: int,
    giver_id: int,
    offender_id: int,
    *,
    note: str = "",
    replied_text: str = "",
    giver_name: str = "",
    offender_name: str = "",
    now_utc: datetime | None = None,
) -> dict:
    """
    ثبت کارت توسط `giver_id` برای `offender_id` با قفل پرونده باز، کول‌داون ۶۰ ثانیه،
    ریست خودکار ۱۴ روزه، کسر تیکت یا بازکردن/به‌روزرسانی پنل آشتی زمان‌دار، و ذخیره نقل‌قول.
    """
    g_id = int(giver_id)
    o_id = int(offender_id)
    now = utcnow() if now_utc is None else _as_utc_dt(now_utc)
    clean_note = str(note or "").strip()[:150]
    clean_reply = str(replied_text or "").strip()[:200]

    async with _session() as s:
        res = await s.execute(
            select(CardChallenge).where(CardChallenge.id == int(challenge_id))
        )
        row = res.scalar_one_or_none()
        if row is None:
            return {"ok": False, "error": "not_found"}
        if row.status != "active":
            return {"ok": False, "error": "not_active", "challenge": _card_challenge_to_dict(row)}
        if {g_id, o_id} != {int(row.owner_id), int(row.partner_id)}:
            return {"ok": False, "error": "not_participant"}

        giver_is_owner = g_id == int(row.owner_id)
        if giver_name:
            if giver_is_owner:
                row.owner_name = str(giver_name).strip()[:120]
            else:
                row.partner_name = str(giver_name).strip()[:120]
        if offender_name:
            if giver_is_owner:
                row.partner_name = str(offender_name).strip()[:120]
            else:
                row.owner_name = str(offender_name).strip()[:120]

        _expire_panel_row_if_due(row, now)

        if row.open_panel_offender_id is not None and int(row.open_panel_offender_id) == g_id:
            return {"ok": False, "error": "open_panel_locked", "challenge": _card_challenge_to_dict(row)}

        if row.last_card_at is not None:
            elapsed = (now - _as_utc_dt(row.last_card_at)).total_seconds()
            if elapsed < CARD_CHALLENGE_COOLDOWN_SECONDS:
                rem = max(1, int(CARD_CHALLENGE_COOLDOWN_SECONDS - elapsed))
                return {
                    "ok": False,
                    "error": "cooldown",
                    "remaining_seconds": rem,
                    "challenge": _card_challenge_to_dict(row),
                }

        _maybe_apply_clean_reset(row, now)

        if giver_is_owner:
            row.partner_cards_received = int(row.partner_cards_received or 0) + 1
            offender_tickets = int(row.partner_tickets or 0)
        else:
            row.owner_cards_received = int(row.owner_cards_received or 0) + 1
            offender_tickets = int(row.owner_tickets or 0)

        row.last_card_at = now

        if offender_tickets > 0:
            if giver_is_owner:
                row.partner_tickets = offender_tickets - 1
            else:
                row.owner_tickets = offender_tickets - 1
            consumed_ticket = True
            action = "deduct_ticket"
            strike_level = offender_tickets - 1
            deadline = None
        else:
            consumed_ticket = False
            if giver_is_owner:
                new_offender_strikes = int(row.partner_strikes or 0) + 1
                row.partner_strikes = new_offender_strikes
            else:
                new_offender_strikes = int(row.owner_strikes or 0) + 1
                row.owner_strikes = new_offender_strikes

            strike_level = new_offender_strikes
            candidate_deadline = now + timedelta(hours=_card_strike_hours(strike_level))
            already_open = (
                row.open_panel_offender_id is not None
                and int(row.open_panel_offender_id) == o_id
                and row.open_panel_victim_id is not None
                and int(row.open_panel_victim_id) == g_id
            )
            if already_open:
                action = "update_panel"
                existing_dl = _as_utc_dt(row.open_panel_deadline) if row.open_panel_deadline else None
                deadline = min(existing_dl, candidate_deadline) if existing_dl else candidate_deadline
            else:
                action = "open_panel"
                deadline = candidate_deadline
                row.open_panel_inline_msg_id = None
                row.open_panel_chat_id = None
                row.open_panel_msg_id = None

            row.open_panel_offender_id = o_id
            row.open_panel_victim_id = g_id
            row.open_panel_deadline = deadline
            row.open_panel_last_updated_at = now

        q_row = CardQuote(
            challenge_id=int(row.id),
            giver_id=g_id,
            offender_id=o_id,
            note=clean_note,
            replied_text=clean_reply,
            consumed_ticket=consumed_ticket,
            created_at=now,
        )
        s.add(q_row)
        await s.flush()
        return {
            "ok": True,
            "action": action,
            "consumed_ticket": consumed_ticket,
            "strike_level": int(strike_level),
            "deadline": deadline,
            "challenge": _card_challenge_to_dict(row),
            "quote": _card_quote_to_dict(q_row),
        }


async def set_card_challenge_panel_message(
    challenge_id: int,
    *,
    inline_msg_id: str | None = None,
    chat_id: int | None = None,
    msg_id: int | None = None,
    now_utc: datetime | None = None,
) -> dict | None:
    """ثبت شناسه پیام پنل باز (`inline_message_id` یا `(chat_id, msg_id)`) برای آپدیت‌های بعدی."""
    now = utcnow() if now_utc is None else _as_utc_dt(now_utc)
    async with _session() as s:
        res = await s.execute(
            select(CardChallenge).where(CardChallenge.id == int(challenge_id))
        )
        row = res.scalar_one_or_none()
        if row is None:
            return None
        if inline_msg_id:
            row.open_panel_inline_msg_id = str(inline_msg_id)[:128]
        if chat_id is not None and msg_id is not None:
            row.open_panel_chat_id = int(chat_id)
            row.open_panel_msg_id = int(msg_id)
        row.open_panel_last_updated_at = now
        await s.flush()
        return _card_challenge_to_dict(row)


async def expire_card_challenge_panel_if_due(
    challenge_id: int,
    *,
    now_utc: datetime | None = None,
) -> dict | None:
    """انقضای اتمیک پنل باز یک چالش در صورت سررسید مهلت و بازگرداندن اطلاعات برای آپدیت پیام."""
    now = utcnow() if now_utc is None else _as_utc_dt(now_utc)
    async with _session() as s:
        res = await s.execute(
            select(CardChallenge).where(CardChallenge.id == int(challenge_id))
        )
        row = res.scalar_one_or_none()
        if row is None:
            return None
        expired = _expire_panel_row_if_due(row, now)
        if expired is None:
            return None
        await s.flush()
        return expired


async def expire_due_card_challenge_panels(
    *,
    now_utc: datetime | None = None,
    limit: int = 50,
) -> list[dict]:
    """بستن اتمیک همه‌ی پرونده‌های باز منقضی‌شده و کسر ۱۰ امتیاز چالش."""
    now = utcnow() if now_utc is None else _as_utc_dt(now_utc)
    async with _session() as s:
        res = await s.execute(
            select(CardChallenge)
            .where(
                CardChallenge.status == "active",
                CardChallenge.open_panel_offender_id.is_not(None),
                CardChallenge.open_panel_deadline.is_not(None),
                CardChallenge.open_panel_deadline <= now,
            )
            .order_by(CardChallenge.open_panel_deadline.asc(), CardChallenge.id.asc())
            .limit(max(1, int(limit)))
        )
        out: list[dict] = []
        for row in res.scalars().all():
            exp = _expire_panel_row_if_due(row, now)
            if exp is not None:
                out.append(exp)
        if out:
            await s.flush()
        return out


async def resolve_card_challenge_panel(
    challenge_id: int,
    actor_tg_id: int,
    outcome: str = "reconcile",
    *,
    resolution: str | None = None,
    now_utc: datetime | None = None,
) -> dict:
    """بستن سه‌حالته پرونده باز فقط توسط شاکی (`open_panel_victim_id`) با کنترل سررسید."""
    a_id = int(actor_tg_id)
    now = utcnow() if now_utc is None else _as_utc_dt(now_utc)
    raw_out = str(resolution if resolution is not None else outcome or "reconcile").strip().lower()
    if raw_out == "bonus":
        norm_outcome = "bonus"
    elif raw_out == "dismiss":
        norm_outcome = "dismiss"
    else:
        norm_outcome = "reconcile"

    async with _session() as s:
        res = await s.execute(
            select(CardChallenge).where(CardChallenge.id == int(challenge_id))
        )
        row = res.scalar_one_or_none()
        if row is None:
            return {"ok": False, "error": "not_found"}
        if a_id not in (int(row.owner_id), int(row.partner_id)):
            return {"ok": False, "error": "not_participant"}
        if row.open_panel_offender_id is None or row.open_panel_victim_id is None:
            return {"ok": False, "error": "no_open_panel", "challenge": _card_challenge_to_dict(row)}
        if int(row.open_panel_victim_id) != a_id:
            return {"ok": False, "error": "not_victim", "challenge": _card_challenge_to_dict(row)}

        expired = _expire_panel_row_if_due(row, now)
        if expired is not None:
            await s.flush()
            return {
                "ok": False,
                "error": "expired",
                "expired_info": expired,
                "challenge": expired["challenge"],
            }

        offender_id = int(row.open_panel_offender_id)
        ticket_delta = 0
        if norm_outcome == "bonus":
            score_delta = 10
            ticket_delta = 1
            if offender_id == int(row.owner_id):
                row.owner_tickets = int(row.owner_tickets or 0) + 1
            else:
                row.partner_tickets = int(row.partner_tickets or 0) + 1
        elif norm_outcome == "dismiss":
            score_delta = -10
        else:
            score_delta = 5

        row.challenge_score = int(row.challenge_score or 0) + score_delta
        row.open_panel_offender_id = None
        row.open_panel_victim_id = None
        row.open_panel_deadline = None
        row.open_panel_inline_msg_id = None
        row.open_panel_chat_id = None
        row.open_panel_msg_id = None
        row.open_panel_last_updated_at = now
        await s.flush()
        return {
            "ok": True,
            "outcome": norm_outcome,
            "score_delta": score_delta,
            "ticket_delta": ticket_delta,
            "offender_id": offender_id,
            "challenge": _card_challenge_to_dict(row),
        }


async def touch_card_challenge_panel_refresh(
    challenge_id: int,
    *,
    now_utc: datetime | None = None,
) -> dict | None:
    now = utcnow() if now_utc is None else _as_utc_dt(now_utc)
    async with _session() as s:
        res = await s.execute(
            select(CardChallenge).where(CardChallenge.id == int(challenge_id))
        )
        row = res.scalar_one_or_none()
        if row is None:
            return None
        _expire_panel_row_if_due(row, now)
        row.open_panel_last_updated_at = now
        await s.flush()
        return _card_challenge_to_dict(row)


async def list_card_challenge_quotes(
    challenge_id: int,
    *,
    limit: int = 8,
    offset: int = 0,
) -> tuple[list[dict], int]:
    cid = int(challenge_id)
    lim = max(1, min(30, int(limit)))
    off = max(0, int(offset))
    async with _session() as s:
        total_res = await s.execute(
            select(func.count(CardQuote.id)).where(CardQuote.challenge_id == cid)
        )
        total = int(total_res.scalar_one() or 0)
        res = await s.execute(
            select(CardQuote)
            .where(CardQuote.challenge_id == cid)
            .order_by(CardQuote.id.desc())
            .offset(off)
            .limit(lim)
        )
        return [_card_quote_to_dict(q) for q in res.scalars().all()], total


async def list_stale_open_card_panels(
    stale_before: datetime,
    *,
    limit: int = 30,
) -> list[dict]:
    cutoff = _as_utc_dt(stale_before)
    async with _session() as s:
        res = await s.execute(
            select(CardChallenge)
            .where(
                CardChallenge.status == "active",
                CardChallenge.open_panel_offender_id.is_not(None),
                or_(
                    CardChallenge.open_panel_inline_msg_id.is_not(None),
                    and_(
                        CardChallenge.open_panel_chat_id.is_not(None),
                        CardChallenge.open_panel_msg_id.is_not(None),
                    ),
                ),
                or_(
                    CardChallenge.open_panel_last_updated_at.is_(None),
                    CardChallenge.open_panel_last_updated_at <= cutoff,
                ),
            )
            .order_by(CardChallenge.open_panel_last_updated_at.asc(), CardChallenge.id.asc())
            .limit(max(1, int(limit)))
        )
        return [_card_challenge_to_dict(row) for row in res.scalars().all()]


_CARD_NICK_BIDI_TRANS = str.maketrans(
    "", "", "\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
)
CARD_CHALLENGE_MAX_NICKNAME_CHARS = 25


def sanitize_card_challenge_nickname(nickname: str | None) -> str | None:
    """پاک‌سازی کاراکترهای کنترلی و سطر جدید و محدودسازی لقب به ۲۵ کاراکتر."""
    if nickname is None:
        return None
    cleaned = str(nickname).translate(_CARD_NICK_BIDI_TRANS)
    cleaned = " ".join(cleaned.split()).strip()
    if not cleaned:
        return ""
    return cleaned[:CARD_CHALLENGE_MAX_NICKNAME_CHARS].strip()


async def set_card_challenge_nickname(
    challenge_id: int,
    setter_user_id: int,
    nickname: str | None,
) -> dict:
    """ثبت یا حذف لقب سفارشی طرف مقابل توسط مالک یا پارتنر چالش."""
    s_id = int(setter_user_id)
    cleaned = sanitize_card_challenge_nickname(nickname)
    if nickname is not None and not cleaned:
        return {"ok": False, "error": "empty_nickname"}

    async with _session() as s:
        res = await s.execute(
            select(CardChallenge).where(CardChallenge.id == int(challenge_id))
        )
        row = res.scalar_one_or_none()
        if row is None:
            return {"ok": False, "error": "not_found"}
        if s_id == int(row.owner_id):
            row.partner_nickname = cleaned
            target_id = int(row.partner_id)
        elif s_id == int(row.partner_id):
            row.owner_nickname = cleaned
            target_id = int(row.owner_id)
        else:
            return {"ok": False, "error": "not_participant"}
        await s.flush()
        return {
            "ok": True,
            "target_user_id": target_id,
            "nickname": cleaned,
            "challenge": _card_challenge_to_dict(row),
        }


CARD_TICKET_COOLDOWN_SECONDS = 60


async def grant_card_challenge_ticket(
    challenge_id: int,
    giver_id: int,
    recipient_id: int,
    *,
    reason: str = "",
    giver_name: str = "",
    recipient_name: str = "",
    now_utc: datetime | None = None,
) -> dict:
    """اعطای +۱ بلیط جایزه (`.بلیط`) به طرف مقابل با کول‌داون ۶۰ ثانیه‌ای مستقل به ازای هر فرستنده."""
    g_id = int(giver_id)
    r_id = int(recipient_id)
    if g_id <= 0 or r_id <= 0 or g_id == r_id:
        return {"ok": False, "error": "self_ticket"}
    now = utcnow() if now_utc is None else _as_utc_dt(now_utc)
    clean_reason = " ".join(str(reason or "").translate(_CARD_NICK_BIDI_TRANS).split()).strip()[:150]

    async with _session() as s:
        res = await s.execute(
            select(CardChallenge).where(CardChallenge.id == int(challenge_id))
        )
        row = res.scalar_one_or_none()
        if row is None:
            return {"ok": False, "error": "not_found"}
        if row.status != "active":
            return {"ok": False, "error": "not_active", "challenge": _card_challenge_to_dict(row)}
        if {g_id, r_id} != {int(row.owner_id), int(row.partner_id)}:
            return {"ok": False, "error": "not_participant"}

        giver_is_owner = g_id == int(row.owner_id)
        if giver_name:
            if giver_is_owner:
                row.owner_name = str(giver_name).strip()[:120]
            else:
                row.partner_name = str(giver_name).strip()[:120]
        if recipient_name:
            if giver_is_owner:
                row.partner_name = str(recipient_name).strip()[:120]
            else:
                row.owner_name = str(recipient_name).strip()[:120]

        last_t_raw = row.owner_last_ticket_at if giver_is_owner else row.partner_last_ticket_at
        if last_t_raw is not None:
            elapsed = (now - _as_utc_dt(last_t_raw)).total_seconds()
            if elapsed < CARD_TICKET_COOLDOWN_SECONDS:
                rem = max(1, int(CARD_TICKET_COOLDOWN_SECONDS - elapsed))
                return {
                    "ok": False,
                    "error": "cooldown",
                    "remaining_seconds": rem,
                    "challenge": _card_challenge_to_dict(row),
                }

        if giver_is_owner:
            new_balance = int(row.partner_tickets or 0) + 1
            row.partner_tickets = new_balance
            row.owner_last_ticket_at = now
        else:
            new_balance = int(row.owner_tickets or 0) + 1
            row.owner_tickets = new_balance
            row.partner_last_ticket_at = now

        row.challenge_score = int(row.challenge_score or 0) + 10
        await s.flush()
        return {
            "ok": True,
            "recipient_id": r_id,
            "new_balance": int(new_balance),
            "challenge_score": int(row.challenge_score),
            "reason": clean_reason,
            "challenge": _card_challenge_to_dict(row),
        }


async def reset_card_challenge(challenge_id: int, owner_id: int) -> dict:
    """ریست کامل امتیازها، استرایک‌ها، پنل باز و آرشیو چالش فقط توسط سازنده (owner) با حفظ لقب‌ها."""
    o_id = int(owner_id)
    async with _session() as s:
        res = await s.execute(
            select(CardChallenge).where(CardChallenge.id == int(challenge_id))
        )
        row = res.scalar_one_or_none()
        if row is None:
            return {"ok": False, "error": "not_found"}
        if int(row.owner_id) != o_id:
            return {"ok": False, "error": "not_owner", "challenge": _card_challenge_to_dict(row)}
        if row.status != "active":
            return {"ok": False, "error": "not_active", "challenge": _card_challenge_to_dict(row)}

        row.owner_tickets = 0
        row.partner_tickets = 0
        row.owner_strikes = 0
        row.partner_strikes = 0
        row.owner_cards_received = 0
        row.partner_cards_received = 0
        row.challenge_score = 0
        row.last_card_at = None
        row.owner_last_ticket_at = None
        row.partner_last_ticket_at = None
        row.open_panel_offender_id = None
        row.open_panel_victim_id = None
        row.open_panel_deadline = None
        row.open_panel_inline_msg_id = None
        row.open_panel_chat_id = None
        row.open_panel_msg_id = None
        row.open_panel_last_updated_at = None

        await s.execute(delete(CardQuote).where(CardQuote.challenge_id == int(challenge_id)))
        await s.flush()
        return {"ok": True, "challenge": _card_challenge_to_dict(row)}
