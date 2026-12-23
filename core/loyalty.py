"""
Phase 1B Loyalty Progression, Anti-Farming Activity Points, Atomic Prompt Token Economy,
Atomic Upgrade Approvals, Game Stats & Profile Summary.

Canonical user identifier everywhere in this module is `user_id: int` = `users.id`
(SQLite primary key), NEVER `telegram_id`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
import weakref
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from sqlalchemy import func, select, text as sa_text, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from config import ADMIN_TELEGRAM_ID
from core import entitlements
from core.betting_engine import get_bet_tier_policy
from core.economy_config import (
    AI_TOKEN_COIN_PRICE,
    MAX_DAILY_HOST_BONUSES as _ECO_MAX_HOST_BONUSES,
    MAX_PAIRWISE_DAILY_REWARDS as _ECO_MAX_PAIRWISE,
    MINES_PAID_STAKES,
    get_tier_economy,
    tehran_day_key,
    tier_order_from_slug,
)
from core.economy_settings import (
    effective_int,
    get_economy_state,
    get_setting_bool,
    tier_economy_from_snapshot,
)
from core.feature_registry import get_feature, is_core_feature
from database import db
from database.models import (
    GlobalFeatureFlag,
    LoyaltyTier,
    LoyaltyUpgradeRequest,
    User,
    UserDailyBetStat,
    UserDailyGameStat,
    UserGameStat,
    UserPurchasedFeature,
    row_to_dict,
)

_ADMIN_ONLY_FEATURES: frozenset[str] = frozenset({"emoji_id"})
logger = logging.getLogger("loyalty")


async def _fire_mission_event(
    user_id_or_tg: int,
    event_type: str,
    *,
    by_telegram_id: bool = False,
) -> None:
    try:
        from core.missions import record_mission_event

        await record_mission_event(
            int(user_id_or_tg),
            event_type,
            by_telegram_id=by_telegram_id,
        )
    except Exception as exc:
        logger.warning(f"Post-commit mission hook failed ({event_type}, u={user_id_or_tg}): {exc}")

ALLOWED_LOYALTY_RULE_KEYS: tuple[str, ...] = (
    "points_per_month",
    "streak_bonus_points",
    "streak_grace_days",
    "referral_points",
    "daily_activity_points_cap",
    "daily_activity_tokens_cap",
    "prompt_cost_text",
    "prompt_cost_image",
    "prompt_cost_voice",
    "prompt_cost_video",
)

_MEDIA_COST_KEYS: dict[str, str] = {
    "text": "prompt_cost_text",
    "image": "prompt_cost_image",
    "voice": "prompt_cost_voice",
    "video": "prompt_cost_video",
}

GAME_REWARD_COMPETITIVE_WIN = 35
GAME_REWARD_HOST_COMPLETION = 20
GAME_REWARD_TOD_HOST = 30
GAME_REWARD_TOD_PLAYER = 20
GAME_REWARD_C4_DRAW = 10

DAILY_GAME_CAP_PAID = get_tier_economy(2).base_game_daily_cap
DAILY_GAME_CAP_TRIAL = get_tier_economy(1).base_game_daily_cap
MAX_DAILY_HOST_BONUSES = _ECO_MAX_HOST_BONUSES
MAX_PAIRWISE_DAILY_REWARDS = _ECO_MAX_PAIRWISE

MINES_ALLOWED_BETS: frozenset[int] = frozenset(MINES_PAID_STAKES)
MINES_MAX_PAYOUT = get_tier_economy(6).bet_max_payout

_USER_LOCKS: weakref.WeakValueDictionary[int, asyncio.Lock] = weakref.WeakValueDictionary()
_PAIRWISE_GAME_REWARDS: dict[tuple[int, str, str], int] = {}
_PAIRWISE_MAX_KEYS = 4096


def _get_user_lock(user_id: int) -> asyncio.Lock:
    uid = int(user_id)
    lock = _USER_LOCKS.get(uid)
    if lock is None:
        lock = asyncio.Lock()
        _USER_LOCKS[uid] = lock
    return lock


@asynccontextmanager
async def _tx():
    factory = db.get_session_factory()
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


def _to_utc_ts(value: float | int | datetime | None) -> float:
    """Normalize None, float/int epoch seconds, or naive/aware datetime into UTC float timestamp."""
    if value is None:
        return time.time()
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return float(dt.astimezone(timezone.utc).timestamp())
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    raise TypeError(f"Unsupported timestamp type: {type(value).__name__}")


def _utc_day_str(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


def _is_project_admin(telegram_id: int | None) -> bool:
    return bool(
        ADMIN_TELEGRAM_ID
        and telegram_id is not None
        and int(telegram_id) == int(ADMIN_TELEGRAM_ID)
    )


def _tier_dict(tier: LoyaltyTier) -> dict:
    data = row_to_dict(tier) or {}
    try:
        parsed = json.loads(data.get("features_json") or "{}")
        data["features"] = {str(k): bool(v) for k, v in parsed.items()} if isinstance(parsed, dict) else {}
    except (ValueError, TypeError):
        data["features"] = {}
    return data


def _resolve_tier(tiers: list[LoyaltyTier], slug: str | None) -> LoyaltyTier:
    if not tiers:
        raise RuntimeError("No loyalty tiers found in database")
    for t in tiers:
        if t.slug == slug:
            return t
    return tiers[0]


# ═══════ 1. Configurable Rules & Prompt Token Costs ═══════


async def get_loyalty_rules() -> dict[str, int]:
    """Return all configurable loyalty and prompt token cost integers."""
    stored = await db.get_system_settings_int(ALLOWED_LOYALTY_RULE_KEYS)
    out: dict[str, int] = {}
    for k in ALLOWED_LOYALTY_RULE_KEYS:
        if k in stored:
            out[k] = stored[k]
        else:
            out[k] = int(db.DEFAULT_SYSTEM_SETTINGS.get(k, "0"))
    return out


async def set_loyalty_rule(key: str, value: int) -> int:
    """Update a configurable loyalty rule or prompt cost (must be non-negative)."""
    if key not in ALLOWED_LOYALTY_RULE_KEYS:
        raise ValueError(f"Unknown loyalty rule key: {key}")
    if isinstance(value, bool):
        raise ValueError(f"Invalid integer value for {key}: {value!r}")
    iv = int(value)
    if iv < 0:
        raise ValueError(f"Rule {key} cannot be negative")
    return await db.set_system_setting_int(key, iv)


async def get_prompt_token_costs() -> dict[str, int]:
    """Return {'text': ..., 'image': ..., 'voice': ..., 'video': ...} prompt token costs."""
    rules = await get_loyalty_rules()
    return {media: int(rules[setting_key]) for media, setting_key in _MEDIA_COST_KEYS.items()}


async def get_prompt_token_cost(media_type: str = "text") -> int:
    """Return token cost for a single direct AI prompt media type."""
    if media_type not in _MEDIA_COST_KEYS:
        raise ValueError(f"Unsupported media_type: {media_type}")
    costs = await get_prompt_token_costs()
    return costs[media_type]


# ═══════ 2. Prompt Token Economy (strictly .ai / .پرامپت) ═══════


async def consume_prompt_tokens(
    user_id: int, cost: int, *, is_admin: bool = False
) -> tuple[bool, int]:
    """Atomically deduct prompt tokens for `users.id`. Admins & zero cost are exempt."""
    if isinstance(cost, bool) or int(cost) < 0:
        raise ValueError(f"Token cost must be >= 0, got {cost!r}")
    cost_int = int(cost)
    uid = int(user_id)

    factory = db.get_session_factory()
    async with factory() as s:
        row = (
            await s.execute(
                select(User.telegram_id, User.ai_tokens).where(User.id == uid)
            )
        ).one_or_none()
    if row is None:
        raise ValueError(f"User {uid} not found")

    tg_id, current_balance = row[0], int(row[1] or 0)
    if is_admin or _is_project_admin(tg_id) or cost_int == 0:
        return True, current_balance

    async with _tx() as s:
        res = await s.execute(
            update(User)
            .where(User.id == uid, User.ai_tokens >= cost_int)
            .values(ai_tokens=User.ai_tokens - cost_int)
            .returning(User.ai_tokens)
        )
        new_bal = res.scalar_one_or_none()

    if new_bal is not None:
        return True, int(new_bal)

    async with factory() as s:
        cur = await s.scalar(select(User.ai_tokens).where(User.id == uid))
    return False, int(cur or 0)


async def refund_prompt_tokens(user_id: int, amount: int) -> int:
    """Atomically refund `amount` prompt tokens (> 0) back to `users.id`."""
    if isinstance(amount, bool) or int(amount) <= 0:
        raise ValueError(f"Refund amount must be > 0, got {amount!r}")
    uid = int(user_id)
    amt = int(amount)

    async with _tx() as s:
        res = await s.execute(
            update(User)
            .where(User.id == uid)
            .values(ai_tokens=User.ai_tokens + amt)
            .returning(User.ai_tokens)
        )
        new_bal = res.scalar_one_or_none()
    if new_bal is None:
        raise ValueError(f"User {uid} not found")
    return int(new_bal)


async def adjust_user_tokens(user_id: int, delta: int) -> int:
    """Atomically adjust `ai_tokens` by `delta`, floored at 0."""
    if isinstance(delta, bool):
        raise ValueError(f"Invalid delta: {delta!r}")
    uid = int(user_id)
    d = int(delta)

    async with _tx() as s:
        res = await s.execute(
            update(User)
            .where(User.id == uid)
            .values(ai_tokens=func.max(0, User.ai_tokens + d))
            .returning(User.ai_tokens)
        )
        new_bal = res.scalar_one_or_none()
    if new_bal is None:
        raise ValueError(f"User {uid} not found")
    return int(new_bal)


async def award_activity_tokens(
    user_id: int,
    tokens: int,
    *,
    now_ts: float | int | datetime | None = None,
) -> dict:
    """Award free prompt tokens from daily activity, strictly clamped to daily UTC cap."""
    if isinstance(tokens, bool) or int(tokens) <= 0:
        raise ValueError(f"tokens must be > 0, got {tokens!r}")
    uid = int(user_id)
    req_tokens = int(tokens)
    ts_f = _to_utc_ts(now_ts)
    today = _utc_day_str(ts_f)
    rules = await get_loyalty_rules()
    cap = int(rules["daily_activity_tokens_cap"])

    async with _get_user_lock(uid):
        async with _tx() as s:
            user = await s.get(User, uid)
            if user is None:
                raise ValueError(f"User {uid} not found")
            used_today = (
                int(user.activity_tokens_today or 0)
                if user.activity_tokens_day == today
                else 0
            )
            remaining_before = max(0, cap - used_today)
            granted = min(req_tokens, remaining_before)

            user.activity_tokens_day = today
            user.activity_tokens_today = used_today + granted
            if granted > 0:
                user.ai_tokens = int(user.ai_tokens or 0) + granted
            await s.flush()

            total_tokens = int(user.ai_tokens or 0)
            remaining_today = max(0, cap - int(user.activity_tokens_today))

    return {
        "tokens_added": granted,
        "capped": granted < req_tokens,
        "remaining_today": remaining_today,
        "total_tokens": total_tokens,
    }


# ═══════ 3. Loyalty & Activity Points ═══════


async def _supersede_and_refund_pending_in_tx(
    session,
    user: User,
    *,
    now_ts_f: float,
    exclude_request_id: int | None = None,
) -> int:
    """Supersede pending requests (except `exclude_request_id`) and refund their escrowed points."""
    sup_stmt = (
        update(LoyaltyUpgradeRequest)
        .where(
            LoyaltyUpgradeRequest.user_id == user.id,
            LoyaltyUpgradeRequest.status == "pending",
        )
        .values(status="superseded", reviewed_at=now_ts_f)
    )
    if exclude_request_id is not None:
        sup_stmt = sup_stmt.where(LoyaltyUpgradeRequest.id != int(exclude_request_id))
    sup_stmt = sup_stmt.returning(LoyaltyUpgradeRequest.points_reserved)
    reserved_rows = (await session.execute(sup_stmt)).scalars().all()
    refund_total = sum(max(0, int(r or 0)) for r in reserved_rows)
    if refund_total > 0:
        await session.execute(
            update(User)
            .where(User.id == user.id)
            .values(loyalty_points=User.loyalty_points + refund_total)
        )
        await session.refresh(user)
    return refund_total


async def _apply_tier_transition_in_tx(
    session,
    user: User,
    target_tier: LoyaltyTier,
    all_tiers: list[LoyaltyTier],
    *,
    now_ts_f: float,
    exclude_request_id: int | None = None,
) -> int:
    """Move `user` to `target_tier`, grant one-time tier reward tokens, and supersede+refund pending requests."""
    user.tier_slug = target_tier.slug
    highest = int(user.highest_rewarded_tier_order or 1)
    tokens_awarded = sum(
        int(t.token_reward or 0)
        for t in all_tiers
        if highest < int(t.sort_order) <= int(target_tier.sort_order)
    )
    if tokens_awarded > 0:
        user.ai_tokens = int(user.ai_tokens or 0) + tokens_awarded
    user.highest_rewarded_tier_order = max(highest, int(target_tier.sort_order))

    await _supersede_and_refund_pending_in_tx(
        session,
        user,
        now_ts_f=now_ts_f,
        exclude_request_id=exclude_request_id,
    )
    return tokens_awarded


async def _check_and_create_upgrade_request_unlocked(
    user_id: int,
    *,
    allow_reopen_rejected: bool = True,
    now_ts: float | int | datetime | None = None,
) -> dict | None:
    """
    Evaluate tier eligibility and either create a pending upgrade request or auto-approve.
    MUST only be called while holding `_get_user_lock(user_id)` and OUTSIDE open write transactions.
    """
    uid = int(user_id)
    now_f = _to_utc_ts(now_ts)

    factory = db.get_session_factory()
    async with factory() as s:
        user = await s.get(User, uid)
        if user is None:
            raise ValueError(f"User {uid} not found")
        tiers = list(
            (await s.execute(select(LoyaltyTier).order_by(LoyaltyTier.sort_order.asc())))
            .scalars()
            .all()
        )
        current_tier = _resolve_tier(tiers, user.tier_slug)
        cur_idx = next(i for i, t in enumerate(tiers) if t.slug == current_tier.slug)
        if cur_idx + 1 >= len(tiers):
            return None
        next_tier = tiers[cur_idx + 1]
        points = int(user.loyalty_points or 0)
        act_points = int(user.activity_points_total or 0)
        if points < int(next_tier.min_points):
            return None
        target_tier = next_tier

    if bool(target_tier.requires_admin_approval):
        created_req: dict | None = None
        async with _tx() as s:
            existing_pending = await s.scalar(
                select(LoyaltyUpgradeRequest.id).where(
                    LoyaltyUpgradeRequest.user_id == uid,
                    LoyaltyUpgradeRequest.to_tier == target_tier.slug,
                    LoyaltyUpgradeRequest.status == "pending",
                )
            )
            if existing_pending is not None:
                return None

            if not allow_reopen_rejected:
                existing_rejected = await s.scalar(
                    select(LoyaltyUpgradeRequest.id).where(
                        LoyaltyUpgradeRequest.user_id == uid,
                        LoyaltyUpgradeRequest.to_tier == target_tier.slug,
                        LoyaltyUpgradeRequest.status == "rejected",
                    )
                )
                if existing_rejected is not None:
                    return None

            lower_slugs = [
                t.slug
                for t in tiers
                if int(t.sort_order) < int(target_tier.sort_order)
            ]
            if lower_slugs:
                await s.execute(
                    update(LoyaltyUpgradeRequest)
                    .where(
                        LoyaltyUpgradeRequest.user_id == uid,
                        LoyaltyUpgradeRequest.status == "pending",
                        LoyaltyUpgradeRequest.to_tier.in_(lower_slugs),
                    )
                    .values(status="superseded", reviewed_at=now_f)
                )

            req_obj = LoyaltyUpgradeRequest(
                user_id=uid,
                from_tier=current_tier.slug,
                to_tier=target_tier.slug,
                points_snapshot=points,
                activity_points_snapshot=act_points,
                status="pending",
                created_at=now_f,
            )
            s.add(req_obj)
            await s.flush()
            created_req = row_to_dict(req_obj)

        return {"status": "pending", "request": created_req}

    # Auto-approve path: NEVER call get_effective_features inside an open write tx
    before = await entitlements.get_effective_features(uid)
    tokens_awarded = 0
    async with _tx() as s:
        u_tx = await s.get(User, uid)
        if u_tx is None:
            raise ValueError(f"User {uid} not found")
        tiers_tx = list(
            (await s.execute(select(LoyaltyTier).order_by(LoyaltyTier.sort_order.asc())))
            .scalars()
            .all()
        )
        t_target = next((t for t in tiers_tx if t.slug == target_tier.slug), None)
        if t_target is None:
            return None
        tokens_awarded = await _apply_tier_transition_in_tx(
            s, u_tx, t_target, tiers_tx, now_ts_f=now_f
        )

    entitlements.invalidate_user(uid)
    after = await entitlements.get_effective_features(uid)
    return {
        "status": "auto_approved",
        "from_tier": current_tier.slug,
        "to_tier": target_tier.slug,
        "newly_unlocked": sorted(after - before),
        "tokens_awarded": tokens_awarded,
    }


async def check_and_create_upgrade_request(
    user_id: int,
    *,
    allow_reopen_rejected: bool = True,
    now_ts: float | int | datetime | None = None,
) -> dict | None:
    """Public entrypoint: check tier progression and create/auto-approve upgrade safely under user lock."""
    uid = int(user_id)
    async with _get_user_lock(uid):
        return await _check_and_create_upgrade_request_unlocked(
            uid, allow_reopen_rejected=allow_reopen_rejected, now_ts=now_ts
        )


async def award_subscription_loyalty(
    user_id: int,
    months: int,
    *,
    previous_expiry_ts: float | int | datetime | None = None,
    previous_plan: str | None = None,
    now_ts: float | int | datetime | None = None,
) -> dict:
    """Award loyalty points, renewal streak, and zero-cost Tier-2 jump on first paid sub."""
    if isinstance(months, bool) or int(months) <= 0:
        raise ValueError(f"months must be > 0, got {months!r}")
    uid = int(user_id)
    m_int = int(months)
    now_f = _to_utc_ts(now_ts)
    prev_f = _to_utc_ts(previous_expiry_ts) if previous_expiry_ts is not None else None
    rules = await get_loyalty_rules()

    async with _get_user_lock(uid):
        tiers_snapshot: list[tuple[str, int]] = []
        cur_tier_slug = ""
        async with _tx() as s:
            user = await s.get(User, uid)
            if user is None:
                raise ValueError(f"User {uid} not found")

            had_paid_months = int(user.loyalty_months or 0) > 0
            not_from_trial = (previous_plan or "") != "trial"
            grace_secs = int(rules["streak_grace_days"]) * 86400.0
            if (
                had_paid_months
                and not_from_trial
                and prev_f is not None
                and now_f <= (prev_f + grace_secs)
            ):
                user.renewal_streak = max(1, int(user.renewal_streak or 0)) + 1
                bonus_applied = int(rules["streak_bonus_points"])
            else:
                user.renewal_streak = 1
                bonus_applied = 0

            user.loyalty_months = int(user.loyalty_months or 0) + m_int
            points_added = m_int * int(rules["points_per_month"]) + bonus_applied
            user.last_renewal_at = now_f
            await s.flush()

            res_lp = await s.execute(
                update(User)
                .where(User.id == uid)
                .values(loyalty_points=User.loyalty_points + points_added)
                .returning(User.loyalty_points)
            )
            total_points = int(res_lp.scalar_one())
            await s.refresh(user)
            streak = int(user.renewal_streak)
            cur_tier_slug = str(user.tier_slug or "")

            tiers_all = list(
                (await s.execute(select(LoyaltyTier).order_by(LoyaltyTier.sort_order.asc())))
                .scalars()
                .all()
            )
            tiers_snapshot = [(t.slug, int(t.sort_order)) for t in tiers_all]

        upgrade_result: dict | None = None
        cur_order = next((so for sl, so in tiers_snapshot if sl == cur_tier_slug), None)
        if cur_order is None and tiers_snapshot:
            cur_tier_slug, cur_order = tiers_snapshot[0]
        tier2_slug = next((sl for sl, so in tiers_snapshot if so == 2), None)

        if cur_order == 1 and tier2_slug is not None:
            before = await entitlements.get_effective_features(uid)
            tokens_awarded = 0
            async with _tx() as s:
                u_tx = await s.get(User, uid)
                if u_tx is None:
                    raise ValueError(f"User {uid} not found")
                tiers_tx = list(
                    (await s.execute(select(LoyaltyTier).order_by(LoyaltyTier.sort_order.asc())))
                    .scalars()
                    .all()
                )
                t2 = next((t for t in tiers_tx if int(t.sort_order) == 2), None)
                if t2 is not None:
                    tokens_awarded = await _apply_tier_transition_in_tx(
                        s, u_tx, t2, tiers_tx, now_ts_f=now_f
                    )
            entitlements.invalidate_user(uid)
            after = await entitlements.get_effective_features(uid)
            upgrade_result = {
                "status": "auto_approved",
                "from_tier": cur_tier_slug,
                "to_tier": tier2_slug,
                "newly_unlocked": sorted(after - before),
                "tokens_awarded": tokens_awarded,
            }

    return {
        "points_added": points_added,
        "bonus_applied": bonus_applied,
        "total_points": total_points,
        "streak": streak,
        "upgrade_result": upgrade_result,
    }


async def award_activity_points(
    user_id: int,
    points: int,
    *,
    source: str = "activity",
    now_ts: float | int | datetime | None = None,
) -> dict:
    """Award anti-farming activity points capped daily (UTC) without auto-creating upgrade requests."""
    del source
    if isinstance(points, bool) or int(points) <= 0:
        raise ValueError(f"points must be > 0, got {points!r}")
    uid = int(user_id)
    req_pts = int(points)
    now_f = _to_utc_ts(now_ts)
    today = _utc_day_str(now_f)
    rules = await get_loyalty_rules()
    cap = int(rules["daily_activity_points_cap"])

    async with _get_user_lock(uid):
        async with _tx() as s:
            user = await s.get(User, uid)
            if user is None:
                raise ValueError(f"User {uid} not found")

            used_today = (
                int(user.activity_points_today or 0)
                if user.activity_points_day == today
                else 0
            )
            remaining_before = max(0, cap - used_today)
            granted = min(req_pts, remaining_before)

            user.activity_points_day = today
            user.activity_points_today = used_today + granted
            if granted > 0:
                user.activity_points_total = int(user.activity_points_total or 0) + granted
            await s.flush()

            if granted > 0:
                res_lp = await s.execute(
                    update(User)
                    .where(User.id == uid)
                    .values(loyalty_points=User.loyalty_points + granted)
                    .returning(User.loyalty_points)
                )
                total_points = int(res_lp.scalar_one())
                await s.refresh(user)
            else:
                total_points = int(user.loyalty_points or 0)

            remaining_today = max(0, cap - int(user.activity_points_today))

    return {
        "points_added": granted,
        "capped": granted < req_pts,
        "remaining_today": remaining_today,
        "total_points": total_points,
        "upgrade_result": None,
    }


async def adjust_user_loyalty_points(
    user_id: int,
    delta: int,
    *,
    now_ts: float | int | datetime | None = None,
) -> dict:
    """Admin manual adjustment of loyalty_points (floored at 0, bypasses daily cap, never auto-upgrades)."""
    del now_ts
    if isinstance(delta, bool):
        raise ValueError(f"Invalid delta: {delta!r}")
    uid = int(user_id)
    d = int(delta)

    async with _get_user_lock(uid):
        async with _tx() as s:
            res = await s.execute(
                update(User)
                .where(User.id == uid)
                .values(loyalty_points=func.max(0, User.loyalty_points + d))
                .returning(User.loyalty_points)
            )
            new_pts = res.scalar_one_or_none()
            if new_pts is None:
                raise ValueError(f"User {uid} not found")
            total_points = int(new_pts)

    return {
        "total_points": total_points,
        "upgrade_result": None,
    }


# ═══════ 4. Spendable Points Escrow Upgrade, Point-Locks & Referrals ═══════


async def request_tier_upgrade(
    user_id: int,
    *,
    now_ts: float | int | datetime | None = None,
) -> dict:
    """Spend loyalty points from wallet to upgrade to next tier (or escrow while pending admin approval)."""
    uid = int(user_id)
    now_f = _to_utc_ts(now_ts)

    async with _get_user_lock(uid):
        factory = db.get_session_factory()
        async with factory() as s:
            user = await s.get(User, uid)
            if user is None:
                raise ValueError(f"User {uid} not found")
            tiers = list(
                (await s.execute(select(LoyaltyTier).order_by(LoyaltyTier.sort_order.asc())))
                .scalars()
                .all()
            )
            current_tier = _resolve_tier(tiers, user.tier_slug)
            idx = next(i for i, t in enumerate(tiers) if t.slug == current_tier.slug)
            if idx + 1 >= len(tiers):
                raise ValueError("شما هم‌اکنون در بالاترین سطح وفاداری هستید.")
            next_tier = tiers[idx + 1]

            has_pending = await s.scalar(
                select(LoyaltyUpgradeRequest.id)
                .where(
                    LoyaltyUpgradeRequest.user_id == uid,
                    LoyaltyUpgradeRequest.status == "pending",
                )
                .limit(1)
            )
            if has_pending is not None:
                raise ValueError("شما هم‌اکنون یک درخواست ارتقای در انتظار تایید دارید.")

        cost = max(0, int(next_tier.min_points))

        if not bool(next_tier.requires_admin_approval):
            before = await entitlements.get_effective_features(uid)
            tokens_awarded = 0
            final_points = 0
            async with _tx() as s:
                u_tx = await s.get(User, uid)
                if u_tx is None:
                    raise ValueError(f"User {uid} not found")
                has_pend_tx = await s.scalar(
                    select(LoyaltyUpgradeRequest.id)
                    .where(
                        LoyaltyUpgradeRequest.user_id == uid,
                        LoyaltyUpgradeRequest.status == "pending",
                    )
                    .limit(1)
                )
                if has_pend_tx is not None:
                    raise ValueError("شما هم‌اکنون یک درخواست ارتقای در انتظار تایید دارید.")

                tiers_tx = list(
                    (await s.execute(select(LoyaltyTier).order_by(LoyaltyTier.sort_order.asc())))
                    .scalars()
                    .all()
                )
                target_tx = next((t for t in tiers_tx if t.slug == next_tier.slug), None)
                if target_tx is None:
                    raise ValueError(f"Unknown target tier: {next_tier.slug}")

                if cost > 0:
                    res_ded = await s.execute(
                        update(User)
                        .where(User.id == uid, User.loyalty_points >= cost)
                        .values(loyalty_points=User.loyalty_points - cost)
                        .returning(User.loyalty_points)
                    )
                    if res_ded.scalar_one_or_none() is None:
                        raise ValueError("سکه کافی برای ارتقای سطح ندارید.")
                    await s.refresh(u_tx)

                tokens_awarded = await _apply_tier_transition_in_tx(
                    s, u_tx, target_tx, tiers_tx, now_ts_f=now_f
                )
                final_points = int(u_tx.loyalty_points or 0)

            entitlements.invalidate_user(uid)
            after = await entitlements.get_effective_features(uid)
            return {
                "status": "auto_approved",
                "from_tier": current_tier.slug,
                "to_tier": next_tier.slug,
                "points_spent": cost,
                "remaining_points": final_points,
                "tokens_awarded": tokens_awarded,
                "newly_unlocked": sorted(after - before),
            }

        created_req: dict = {}
        remaining_points = 0
        async with _tx() as s:
            u_tx = await s.get(User, uid)
            if u_tx is None:
                raise ValueError(f"User {uid} not found")
            has_pend_tx = await s.scalar(
                select(LoyaltyUpgradeRequest.id)
                .where(
                    LoyaltyUpgradeRequest.user_id == uid,
                    LoyaltyUpgradeRequest.status == "pending",
                )
                .limit(1)
            )
            if has_pend_tx is not None:
                raise ValueError("شما هم‌اکنون یک درخواست ارتقای در انتظار تایید دارید.")

            pre_pts = int(u_tx.loyalty_points or 0)
            act_snap = int(u_tx.activity_points_total or 0)
            if cost > 0:
                res_ded = await s.execute(
                    update(User)
                    .where(User.id == uid, User.loyalty_points >= cost)
                    .values(loyalty_points=User.loyalty_points - cost)
                    .returning(User.loyalty_points)
                )
                rem = res_ded.scalar_one_or_none()
                if rem is None:
                    raise ValueError("سکه کافی برای ارتقای سطح ندارید.")
                remaining_points = int(rem)
            else:
                remaining_points = pre_pts

            req_obj = LoyaltyUpgradeRequest(
                user_id=uid,
                from_tier=current_tier.slug,
                to_tier=next_tier.slug,
                points_snapshot=pre_pts,
                activity_points_snapshot=act_snap,
                points_reserved=cost,
                status="pending",
                created_at=now_f,
            )
            s.add(req_obj)
            await s.flush()
            created_req = row_to_dict(req_obj) or {}

        return {
            "status": "pending",
            "request": created_req,
            "points_reserved": cost,
            "remaining_points": remaining_points,
        }


async def purchase_locked_feature(
    user_id: int,
    feature_key: str,
    *,
    now_ts: float | int | datetime | None = None,
) -> dict:
    """Atomically spend `User.loyalty_points` to unlock a tier-available `point_locked` feature."""
    uid = int(user_id)
    fkey = (feature_key or "").strip()
    meta = get_feature(fkey)
    if (
        meta is None
        or is_core_feature(fkey)
        or fkey in _ADMIN_ONLY_FEATURES
    ):
        raise ValueError("این قابلیت قابل خرید نیست.")
    now_f = _to_utc_ts(now_ts)

    async with _get_user_lock(uid):
        detail = await entitlements.get_feature_resolution_detail(uid, fkey)
        src = detail.get("source")
        if src == "missing_user":
            raise ValueError(f"User {uid} not found")
        if detail.get("allowed"):
            raise ValueError("این قابلیت هم‌اکنون برای شما فعال است.")
        if src != "point_locked":
            raise ValueError("این قابلیت در سطح فعلی شما قابل خرید نیست.")

        async with _tx() as s:
            u_exists = await s.scalar(select(User.id).where(User.id == uid))
            if u_exists is None:
                raise ValueError(f"User {uid} not found")

            flag = await s.get(GlobalFeatureFlag, fkey)
            if (
                flag is None
                or not bool(flag.enabled)
                or not bool(flag.is_point_locked)
            ):
                raise ValueError("این قابلیت در سطح فعلی شما قابل خرید نیست.")

            already = await s.scalar(
                select(UserPurchasedFeature.id).where(
                    UserPurchasedFeature.user_id == uid,
                    UserPurchasedFeature.feature_key == fkey,
                )
            )
            if already is not None:
                raise ValueError("این قابلیت هم‌اکنون برای شما فعال است.")

            cost = int(flag.unlock_point_cost or 0)
            if cost <= 0:
                raise ValueError("قیمت سکه‌ای این قابلیت هنوز تنظیم نشده است.")

            res_ded = await s.execute(
                update(User)
                .where(User.id == uid, User.loyalty_points >= cost)
                .values(loyalty_points=User.loyalty_points - cost)
                .returning(User.loyalty_points)
            )
            rem = res_ded.scalar_one_or_none()
            if rem is None:
                raise ValueError("سکه کافی برای خرید این قابلیت ندارید.")

            s.add(
                UserPurchasedFeature(
                    user_id=uid,
                    feature_key=fkey,
                    points_spent=cost,
                    purchased_at=now_f,
                )
            )
            remaining_points = int(rem)

        entitlements.invalidate_user(uid)

    await _fire_mission_event(uid, "shop_purchase")
    return {
        "feature_key": fkey,
        "points_spent": cost,
        "remaining_points": remaining_points,
    }


async def award_referral_loyalty(invitee_user_id: int) -> dict | None:
    """Atomically pay one-time referral reward to referrer on invitee's first paid subscription."""
    if not await get_setting_bool("referral_enabled"):
        return None
    uid = int(invitee_user_id)
    rules = await get_loyalty_rules()
    pts = max(0, int(rules["referral_points"]))

    ref_payload: dict | None = None
    ref_credited_uid: int | None = None
    async with _tx() as s:
        res_inv = await s.execute(
            update(User)
            .where(
                User.id == uid,
                User.referred_by_user_id.is_not(None),
                User.referral_rewarded.is_(False),
            )
            .values(referral_rewarded=True)
            .returning(User.referred_by_user_id)
        )
        ref_id = res_inv.scalar_one_or_none()
        if ref_id is None:
            return None

        res_ref = await s.execute(
            update(User)
            .where(User.id == int(ref_id), User.is_banned.is_(False))
            .values(
                loyalty_points=User.loyalty_points + pts,
                referral_count=User.referral_count + 1,
            )
            .returning(User.telegram_id, User.loyalty_points, User.referral_count)
        )
        ref_row = res_ref.one_or_none()
        if ref_row is None:
            return None

        ref_credited_uid = int(ref_id)
        ref_payload = {
            "referrer_user_id": ref_credited_uid,
            "referrer_telegram_id": int(ref_row[0]),
            "points_awarded": pts,
            "referral_count": int(ref_row[2]),
            "new_points": int(ref_row[1]),
        }

    if ref_credited_uid is not None:
        await _fire_mission_event(ref_credited_uid, "referral_completed")
    return ref_payload


async def approve_upgrade_request(
    request_id: int,
    *,
    now_ts: float | int | datetime | None = None,
) -> dict:
    """Atomically approve a pending upgrade request, grant tier tokens once, and compute unlocked diff."""
    rid = int(request_id)
    now_f = _to_utc_ts(now_ts)

    factory = db.get_session_factory()
    async with factory() as s:
        req = await s.get(LoyaltyUpgradeRequest, rid)
        if req is None or req.status != "pending":
            raise ValueError(f"Upgrade request {rid} is not pending")
        target_uid = int(req.user_id)

    async with _get_user_lock(target_uid):
        before = await entitlements.get_effective_features(target_uid)

        stale = False
        from_tier_slug = ""
        to_tier_slug = ""
        tokens_awarded = 0

        async with _tx() as s:
            fresh_req = await s.get(LoyaltyUpgradeRequest, rid)
            if fresh_req is None or fresh_req.status != "pending":
                raise ValueError(f"Upgrade request {rid} is not pending")

            user = await s.get(User, target_uid)
            if user is None:
                raise ValueError(f"User {target_uid} not found")

            tiers = list(
                (await s.execute(select(LoyaltyTier).order_by(LoyaltyTier.sort_order.asc())))
                .scalars()
                .all()
            )
            current_tier = _resolve_tier(tiers, user.tier_slug)
            target_tier = next((t for t in tiers if t.slug == fresh_req.to_tier), None)
            if target_tier is None:
                raise ValueError(f"Unknown target tier: {fresh_req.to_tier}")

            from_tier_slug = current_tier.slug
            to_tier_slug = target_tier.slug

            if int(current_tier.sort_order) >= int(target_tier.sort_order):
                res_sup = await s.execute(
                    update(LoyaltyUpgradeRequest)
                    .where(
                        LoyaltyUpgradeRequest.id == rid,
                        LoyaltyUpgradeRequest.status == "pending",
                    )
                    .values(status="superseded", reviewed_at=now_f)
                    .returning(LoyaltyUpgradeRequest.points_reserved)
                )
                pts_res = max(0, int(res_sup.scalar_one_or_none() or 0))
                if pts_res > 0:
                    await s.execute(
                        update(User)
                        .where(User.id == target_uid)
                        .values(loyalty_points=User.loyalty_points + pts_res)
                    )
                stale = True
            else:
                res = await s.execute(
                    update(LoyaltyUpgradeRequest)
                    .where(
                        LoyaltyUpgradeRequest.id == rid,
                        LoyaltyUpgradeRequest.status == "pending",
                    )
                    .values(status="approved", reviewed_at=now_f)
                )
                if res.rowcount != 1:
                    raise ValueError(f"Upgrade request {rid} is not pending")

                tokens_awarded = await _apply_tier_transition_in_tx(
                    s,
                    user,
                    target_tier,
                    tiers,
                    now_ts_f=now_f,
                    exclude_request_id=rid,
                )

        if stale:
            raise ValueError("User is already at or above target tier")

        entitlements.invalidate_user(target_uid)
        after = await entitlements.get_effective_features(target_uid)

    return {
        "request_id": rid,
        "user_id": target_uid,
        "from_tier": from_tier_slug,
        "to_tier": to_tier_slug,
        "tokens_awarded": tokens_awarded,
        "newly_unlocked": sorted(after - before),
    }


async def reject_upgrade_request(
    request_id: int,
    *,
    now_ts: float | int | datetime | None = None,
) -> dict:
    """Atomically reject a pending upgrade request."""
    rid = int(request_id)
    now_f = _to_utc_ts(now_ts)

    factory = db.get_session_factory()
    async with factory() as s:
        req = await s.get(LoyaltyUpgradeRequest, rid)
        if req is None or req.status != "pending":
            raise ValueError(f"Upgrade request {rid} is not pending")
        target_uid = int(req.user_id)

    async with _get_user_lock(target_uid):
        async with _tx() as s:
            res = await s.execute(
                update(LoyaltyUpgradeRequest)
                .where(
                    LoyaltyUpgradeRequest.id == rid,
                    LoyaltyUpgradeRequest.status == "pending",
                )
                .values(status="rejected", reviewed_at=now_f)
                .returning(LoyaltyUpgradeRequest)
            )
            updated = res.scalar_one_or_none()
            if updated is None:
                raise ValueError(f"Upgrade request {rid} is not pending")
            pts_refund = max(0, int(updated.points_reserved or 0))
            if pts_refund > 0:
                await s.execute(
                    update(User)
                    .where(User.id == target_uid)
                    .values(loyalty_points=User.loyalty_points + pts_refund)
                )
            out = row_to_dict(updated) or {}
            out["points_refunded"] = pts_refund
            return out


async def list_pending_upgrade_requests() -> list[dict]:
    """List pending upgrade requests joined with user metadata (ordered oldest first)."""
    factory = db.get_session_factory()
    async with factory() as s:
        rows = (
            await s.execute(
                select(
                    LoyaltyUpgradeRequest,
                    User.telegram_id,
                    User.first_name,
                    User.username,
                    User.tier_slug,
                    User.loyalty_points,
                )
                .join(User, User.id == LoyaltyUpgradeRequest.user_id)
                .where(LoyaltyUpgradeRequest.status == "pending")
                .order_by(LoyaltyUpgradeRequest.created_at.asc())
            )
        ).all()

    out: list[dict] = []
    for req_obj, tg_id, first_name, username, current_tier_slug, lp in rows:
        item = row_to_dict(req_obj) or {}
        item.update(
            {
                "telegram_id": tg_id,
                "first_name": first_name or "",
                "username": username or "",
                "current_tier_slug": current_tier_slug,
                "current_loyalty_points": int(lp or 0),
            }
        )
        out.append(item)
    return out


async def set_user_tier_manual(
    user_id: int,
    target_tier_slug: str,
    *,
    now_ts: float | int | datetime | None = None,
) -> dict:
    """Admin manual tier change (promotion or demotion), deduplicating tier rewards."""
    uid = int(user_id)
    now_f = _to_utc_ts(now_ts)

    async with _get_user_lock(uid):
        factory = db.get_session_factory()
        async with factory() as s:
            user = await s.get(User, uid)
            if user is None:
                raise ValueError(f"User {uid} not found")
            tiers = list(
                (await s.execute(select(LoyaltyTier).order_by(LoyaltyTier.sort_order.asc())))
                .scalars()
                .all()
            )
            target_tier = next((t for t in tiers if t.slug == target_tier_slug), None)
            if target_tier is None:
                raise ValueError(f"Unknown tier slug: {target_tier_slug}")
            from_tier_slug = user.tier_slug

        before = await entitlements.get_effective_features(uid)

        tokens_awarded = 0
        changed = False
        async with _tx() as s:
            u_tx = await s.get(User, uid)
            if u_tx is None:
                raise ValueError(f"User {uid} not found")
            tiers_tx = list(
                (await s.execute(select(LoyaltyTier).order_by(LoyaltyTier.sort_order.asc())))
                .scalars()
                .all()
            )
            t_target = next((t for t in tiers_tx if t.slug == target_tier_slug), None)
            if t_target is None:
                raise ValueError(f"Unknown tier slug: {target_tier_slug}")

            if u_tx.tier_slug != t_target.slug:
                changed = True
                tokens_awarded = await _apply_tier_transition_in_tx(
                    s, u_tx, t_target, tiers_tx, now_ts_f=now_f
                )

        if changed:
            entitlements.invalidate_user(uid)
        after = await entitlements.get_effective_features(uid)

    return {
        "user_id": uid,
        "from_tier": from_tier_slug,
        "to_tier": target_tier_slug,
        "tokens_awarded": tokens_awarded,
        "newly_unlocked": sorted(after - before),
    }


# ═══════ 5. Game Stats & Profile Summary ═══════


async def record_game_result(
    user_id: int,
    game_key: str,
    *,
    won: bool = False,
    now_ts: float | int | datetime | None = None,
) -> dict:
    """Atomically increment game play/win counters for `users.id`."""
    uid = int(user_id)
    gkey = (game_key or "").strip()
    if (
        not gkey
        or len(gkey) > 32
        or not gkey.isascii()
        or not all(c.isalnum() or c in "_-" for c in gkey)
    ):
        raise ValueError(f"Invalid game_key: {game_key!r}")

    now_f = _to_utc_ts(now_ts)
    win_inc = 1 if won else 0

    async with _tx() as s:
        exists_id = await s.scalar(select(User.id).where(User.id == uid))
        if exists_id is None:
            raise ValueError(f"User {uid} not found")

        stmt = (
            sqlite_insert(UserGameStat)
            .values(
                user_id=uid,
                game_key=gkey,
                plays_count=1,
                wins_count=win_inc,
                last_played_at=now_f,
            )
            .on_conflict_do_update(
                index_elements=["user_id", "game_key"],
                set_={
                    "plays_count": UserGameStat.plays_count + 1,
                    "wins_count": UserGameStat.wins_count + win_inc,
                    "last_played_at": now_f,
                },
            )
            .returning(UserGameStat)
        )
        row = (await s.execute(stmt)).scalar_one()
        return {
            "game_key": row.game_key,
            "plays_count": int(row.plays_count),
            "wins_count": int(row.wins_count),
            "last_played_at": row.last_played_at,
        }


async def get_user_game_stats(user_id: int) -> list[dict]:
    """Return user's game stats sorted by plays DESC, game_key ASC."""
    uid = int(user_id)
    factory = db.get_session_factory()
    async with factory() as s:
        exists_id = await s.scalar(select(User.id).where(User.id == uid))
        if exists_id is None:
            raise ValueError(f"User {uid} not found")
        rows = (
            await s.execute(
                select(UserGameStat)
                .where(UserGameStat.user_id == uid)
                .order_by(UserGameStat.plays_count.desc(), UserGameStat.game_key.asc())
            )
        ).scalars().all()

    return [
        {
            "game_key": r.game_key,
            "plays_count": int(r.plays_count),
            "wins_count": int(r.wins_count),
            "last_played_at": r.last_played_at,
        }
        for r in rows
    ]


async def get_user_profile_summary(user_id: int) -> dict:
    """Build complete loyalty, token balance, progress & game statistics summary for `users.id`."""
    uid = int(user_id)
    snap, overrides = await get_economy_state()
    factory = db.get_session_factory()
    async with factory() as s:
        user = await s.get(User, uid)
        if user is None:
            raise ValueError(f"User {uid} not found")

        tiers = list(
            (await s.execute(select(LoyaltyTier).order_by(LoyaltyTier.sort_order.asc())))
            .scalars()
            .all()
        )
        current_tier = _resolve_tier(tiers, user.tier_slug)
        idx = next(i for i, t in enumerate(tiers) if t.slug == current_tier.slug)
        next_tier = tiers[idx + 1] if (idx + 1) < len(tiers) else None

        pend_row = (
            await s.execute(
                select(
                    LoyaltyUpgradeRequest.to_tier,
                    LoyaltyUpgradeRequest.points_reserved,
                )
                .where(
                    LoyaltyUpgradeRequest.user_id == uid,
                    LoyaltyUpgradeRequest.status == "pending",
                )
                .order_by(LoyaltyUpgradeRequest.id.desc())
                .limit(1)
            )
        ).one_or_none()
        pending_to = pend_row[0] if pend_row is not None else None
        pending_reserved = max(0, int(pend_row[1] or 0)) if pend_row is not None else 0

        game_rows = (
            await s.execute(
                select(UserGameStat)
                .where(UserGameStat.user_id == uid)
                .order_by(UserGameStat.plays_count.desc(), UserGameStat.game_key.asc())
            )
        ).scalars().all()

        today_key = tehran_day_key()
        daily_game_row = await s.scalar(
            select(UserDailyGameStat).where(
                UserDailyGameStat.user_id == uid,
                UserDailyGameStat.day_key == today_key,
            )
        )

    lp = int(user.loyalty_points or 0)
    tier_eco = tier_economy_from_snapshot(snap, int(current_tier.sort_order or 1))
    token_price = effective_int(overrides, "ai_token_coin_price", AI_TOKEN_COIN_PRICE)
    daily_game_earned = int(daily_game_row.points_earned or 0) if daily_game_row is not None else 0
    daily_game_bonus_cap = int(daily_game_row.bonus_cap or 0) if daily_game_row is not None else 0
    daily_game_cap = int(tier_eco.base_game_daily_cap) + daily_game_bonus_cap
    next_tier_cost = max(0, int(next_tier.min_points)) if next_tier is not None else 0
    if next_tier is None or pending_to is not None:
        points_needed_for_next = 0
        progress_percent = 100
    else:
        points_needed_for_next = max(0, next_tier_cost - lp)
        progress_percent = (
            min(100, max(0, round(lp * 100 / next_tier_cost))) if next_tier_cost > 0 else 100
        )

    can_request_upgrade = bool(
        next_tier is not None and pending_to is None and lp >= next_tier_cost
    )
    purchasable_features_count = len(await entitlements.list_purchasable_features(uid))

    games = [
        {
            "game_key": r.game_key,
            "plays_count": int(r.plays_count),
            "wins_count": int(r.wins_count),
            "last_played_at": r.last_played_at,
        }
        for r in game_rows
    ]

    return {
        "user_id": uid,
        "tier": _tier_dict(current_tier),
        "tier_index": idx + 1,
        "total_tiers": len(tiers),
        "next_tier": _tier_dict(next_tier) if next_tier is not None else None,
        "pending_upgrade_to": pending_to,
        "pending_points_reserved": pending_reserved if pending_to is not None else 0,
        "can_request_upgrade": can_request_upgrade,
        "next_tier_upgrade_cost": next_tier_cost,
        "purchasable_features_count": purchasable_features_count,
        "loyalty_points": lp,
        "activity_points_total": int(user.activity_points_total or 0),
        "points_needed_for_next": points_needed_for_next,
        "progress_percent": progress_percent,
        "ai_tokens": int(user.ai_tokens or 0),
        "loyalty_months": int(user.loyalty_months or 0),
        "renewal_streak": int(user.renewal_streak or 0),
        "referral_count": int(user.referral_count or 0),
        "total_games_played": sum(g["plays_count"] for g in games),
        "total_games_won": sum(g["wins_count"] for g in games),
        "games": games,
        "daily_game_earned": daily_game_earned,
        "daily_game_cap": daily_game_cap,
        "base_game_daily_cap": int(tier_eco.base_game_daily_cap),
        "daily_game_bonus_cap": daily_game_bonus_cap,
        "bonus_cap": daily_game_bonus_cap,
        "ai_token_coin_price": token_price,
        "ai_token_daily_buy_cap": int(tier_eco.ai_token_daily_buy_cap),
    }


# ═══════ 6. Phase 9 Daily-Capped Game Coins & Mines Betting ═══════


def _prune_pairwise_tracker(today: str) -> None:
    stale = [k for k in _PAIRWISE_GAME_REWARDS if k[2] != today]
    for k in stale:
        _PAIRWISE_GAME_REWARDS.pop(k, None)
    while len(_PAIRWISE_GAME_REWARDS) > _PAIRWISE_MAX_KEYS:
        _PAIRWISE_GAME_REWARDS.pop(next(iter(_PAIRWISE_GAME_REWARDS)))


async def _resolve_user_tier_order_in_tx(session, tier_slug: str | None) -> int:
    slug = str(tier_slug or "").strip()
    if slug:
        so = await session.scalar(
            select(LoyaltyTier.sort_order).where(LoyaltyTier.slug == slug).limit(1)
        )
        if so is not None:
            return max(1, min(6, int(so)))
    return tier_order_from_slug(slug)


async def grant_game_reward(
    telegram_user_id: int,
    base_points: int,
    *,
    game_type: str,
    won: bool | None,
    is_host: bool,
    is_win: bool = False,
    host_bonus_portion: int | None = None,
    opponent_key: str | None = None,
    now_ts: float | int | datetime | None = None,
) -> dict:
    """
    اعطای پاداش سکه‌ای بازی با سقف روزانه تهران، ضریب سطح (L1..L6)، سقف میزبانی و ضد-فارم.
    مهمان‌های ثبت‌نشده بدون خطا وضعیت `unregistered_or_banned` و `awarded=0` می‌گیرند.
    """
    user_dict = await db.get_user(int(telegram_user_id))
    if user_dict is None or bool(user_dict.get("is_banned")):
        return {"awarded": 0, "reason": "unregistered_or_banned"}

    db_uid = int(user_dict["id"])
    gkey = (game_type or "").strip()
    if (
        not gkey
        or len(gkey) > 32
        or not gkey.isascii()
        or not all(c.isalnum() or c in "_-" for c in gkey)
    ):
        raise ValueError(f"Invalid game_type: {game_type!r}")

    req_pts = max(0, int(base_points))
    ts_f = _to_utc_ts(now_ts)
    today = tehran_day_key(datetime.fromtimestamp(ts_f, tz=timezone.utc))
    opp_norm = str(opponent_key).strip() if opponent_key else None

    fire_play = False
    fire_win = False
    result_payload: dict

    snap, overrides = await get_economy_state()

    async with _get_user_lock(db_uid):
        async with _tx() as s:
            u_row = await s.get(User, db_uid)
            if u_row is None or bool(u_row.is_banned):
                return {"awarded": 0, "reason": "unregistered_or_banned"}

            if won is not None:
                win_inc = 1 if won else 0
                await s.execute(
                    sqlite_insert(UserGameStat)
                    .values(
                        user_id=db_uid,
                        game_key=gkey,
                        plays_count=1,
                        wins_count=win_inc,
                        last_played_at=ts_f,
                    )
                    .on_conflict_do_update(
                        index_elements=["user_id", "game_key"],
                        set_={
                            "plays_count": UserGameStat.plays_count + 1,
                            "wins_count": UserGameStat.wins_count + win_inc,
                            "last_played_at": ts_f,
                        },
                    )
                )

            tier_order = await _resolve_user_tier_order_in_tx(s, u_row.tier_slug)
            eco = tier_economy_from_snapshot(snap, tier_order)
            max_host = effective_int(overrides, "max_daily_host_bonuses", MAX_DAILY_HOST_BONUSES)
            max_pair = effective_int(overrides, "max_pairwise_daily_rewards", MAX_PAIRWISE_DAILY_REWARDS)

            daily_row = await s.scalar(
                select(UserDailyGameStat).where(
                    UserDailyGameStat.user_id == db_uid,
                    UserDailyGameStat.day_key == today,
                )
            )
            cur_earned = int(daily_row.points_earned or 0) if daily_row is not None else 0
            cur_host_cnt = int(daily_row.host_bonuses_count or 0) if daily_row is not None else 0
            bonus_cap = int(daily_row.bonus_cap or 0) if daily_row is not None else 0
            daily_cap = int(eco.base_game_daily_cap) + bonus_cap
            cur_bal = int(u_row.loyalty_points or 0)

            if req_pts == 0:
                return {
                    "awarded": 0,
                    "reason": "no_reward",
                    "daily_earned": cur_earned,
                    "daily_cap": daily_cap,
                    "balance": cur_bal,
                }

            if opp_norm:
                _prune_pairwise_tracker(today)
                if _PAIRWISE_GAME_REWARDS.get((db_uid, opp_norm, today), 0) >= max_pair:
                    return {
                        "awarded": 0,
                        "reason": "pairwise_cap",
                        "daily_earned": cur_earned,
                        "daily_cap": daily_cap,
                        "balance": cur_bal,
                    }

            # رویداد بازی پس از commit فقط برای بازی غیر-مسدود و با امتیاز پایه > ۰ ثبت می‌شود (حتی اگر سقف روزانه پر باشد).
            fire_play = True
            fire_win = bool(is_win)

            host_part = 0
            if is_host:
                default_host_part = GAME_REWARD_HOST_COMPLETION if host_bonus_portion is None else int(host_bonus_portion)
                host_part = max(0, min(req_pts, default_host_part))

            effective_raw = req_pts
            host_bonus_counted = False
            if is_host and host_part > 0:
                if cur_host_cnt >= max_host:
                    effective_raw = max(0, req_pts - host_part)
                    if effective_raw == 0:
                        result_payload = {
                            "awarded": 0,
                            "reason": "host_cap",
                            "daily_earned": cur_earned,
                            "daily_cap": daily_cap,
                            "balance": cur_bal,
                        }
                        effective_raw = -1
                else:
                    host_bonus_counted = True

            if effective_raw == 0:
                result_payload = {
                    "awarded": 0,
                    "reason": "no_reward",
                    "daily_earned": cur_earned,
                    "daily_cap": daily_cap,
                    "balance": cur_bal,
                }
            elif effective_raw > 0:
                scaled_pts = round(effective_raw * eco.game_reward_mult)
                if scaled_pts <= 0:
                    result_payload = {
                        "awarded": 0,
                        "reason": "no_reward",
                        "daily_earned": cur_earned,
                        "daily_cap": daily_cap,
                        "balance": cur_bal,
                    }
                else:
                    awarded = max(0, min(scaled_pts, daily_cap - cur_earned))
                    if awarded == 0:
                        result_payload = {
                            "awarded": 0,
                            "reason": "daily_cap_reached",
                            "daily_earned": cur_earned,
                            "daily_cap": daily_cap,
                            "balance": cur_bal,
                        }
                    else:
                        host_inc = 1 if host_bonus_counted else 0
                        await s.execute(
                            sqlite_insert(UserDailyGameStat)
                            .values(
                                user_id=db_uid,
                                day_key=today,
                                points_earned=awarded,
                                games_rewarded=1,
                                host_bonuses_count=host_inc,
                            )
                            .on_conflict_do_update(
                                index_elements=["user_id", "day_key"],
                                set_={
                                    "points_earned": UserDailyGameStat.points_earned + awarded,
                                    "games_rewarded": UserDailyGameStat.games_rewarded + 1,
                                    "host_bonuses_count": UserDailyGameStat.host_bonuses_count + host_inc,
                                },
                            )
                        )
                        res_bal = await s.execute(
                            update(User)
                            .where(User.id == db_uid)
                            .values(
                                loyalty_points=func.coalesce(User.loyalty_points, 0) + awarded,
                                activity_points_total=func.coalesce(User.activity_points_total, 0) + awarded,
                            )
                            .returning(User.loyalty_points)
                        )
                        new_bal = int(res_bal.scalar_one())

                        if opp_norm:
                            pkey = (db_uid, opp_norm, today)
                            _PAIRWISE_GAME_REWARDS[pkey] = _PAIRWISE_GAME_REWARDS.get(pkey, 0) + 1

                        result_payload = {
                            "awarded": awarded,
                            "reason": "ok",
                            "daily_earned": cur_earned + awarded,
                            "daily_cap": daily_cap,
                            "balance": new_bal,
                        }

    if fire_play:
        await _fire_mission_event(db_uid, "game_played")
    if fire_win:
        await _fire_mission_event(db_uid, "game_won")

    return result_payload


async def place_mines_bet(telegram_user_id: int, bet_amount: int) -> dict:
    """کسر اتمیک سکه برای شروع بازی مین‌روب پولی با رعایت سقف شرط و سقف سود خالص روزانه (تهران)."""
    if isinstance(bet_amount, bool):
        raise ValueError("مقدار شرط نامعتبر است.")
    bet = int(bet_amount)
    if bet <= 0 or bet not in MINES_ALLOWED_BETS:
        raise ValueError("مبلغ شرط نامعتبر است.")

    tg_uid = int(telegram_user_id)
    today = tehran_day_key()

    async with db._begin_immediate_session() as s:
        user = (
            await s.execute(select(User).where(User.telegram_id == tg_uid))
        ).scalar_one_or_none()
        if user is None or bool(user.is_banned):
            raise ValueError("برای شرط‌بندی در مین‌روب ابتدا ربات را با /start راه‌اندازی کنید.")

        tier_order = await _resolve_user_tier_order_in_tx(s, user.tier_slug)
        policy = get_bet_tier_policy(tier_order)
        if not (policy.min_bet <= bet <= policy.max_bet):
            raise ValueError(
                f"سقف شرط مجاز در سطح شما بین {policy.min_bet:,} تا {policy.max_bet:,} سکه است."
            )

        bet_stat = await s.scalar(
            select(UserDailyBetStat).where(
                UserDailyBetStat.user_id == tg_uid,
                UserDailyBetStat.day_key == today,
            )
        )
        if bet_stat is not None and int(bet_stat.net_profit or 0) >= policy.daily_net_profit_cap:
            raise ValueError(
                f"سقف سود خالص شرط‌بندی امروز ({policy.daily_net_profit_cap:,} سکه) تکمیل شده است (daily_cap_reached)."
            )

        db_uid = int(user.id)
        res = await s.execute(
            update(User)
            .where(User.id == db_uid, func.coalesce(User.loyalty_points, 0) >= bet)
            .values(loyalty_points=func.coalesce(User.loyalty_points, 0) - bet)
            .returning(User.loyalty_points)
        )
        new_bal = res.scalar_one_or_none()
        if new_bal is None:
            raise ValueError("سکه کافی برای این شرط ندارید.")

        ts_f = time.time()
        await s.execute(
            sqlite_insert(UserGameStat)
            .values(user_id=db_uid, game_key="mines", plays_count=1, wins_count=0, last_played_at=ts_f)
            .on_conflict_do_update(
                index_elements=["user_id", "game_key"],
                set_={"plays_count": UserGameStat.plays_count + 1, "last_played_at": ts_f},
            )
        )

    return {
        "user_id": db_uid,
        "bet_amount": bet,
        "balance": int(new_bal),
        "max_payout_per_game": policy.max_payout_per_game,
    }


async def settle_mines_cashout(
    telegram_user_id: int,
    payout_amount: int,
    *,
    bet: int = 0,
    is_win: bool = True,
) -> dict:
    """واریز اتمیک جایزه یا بازپرداخت انصراف مین‌روب با کلمپ سقف سطح و ثبت در آمار روزانه شرط‌بندی."""
    if isinstance(payout_amount, bool) or isinstance(bet, bool):
        raise ValueError("مبلغ واریز نامعتبر است.")
    bet_int = int(bet)
    raw_pay = int(payout_amount)
    if bet_int <= 0 or raw_pay <= 0:
        return {"ok": False, "error": "invalid_bet", "payout_amount": 0}

    tg_uid = int(telegram_user_id)
    today = tehran_day_key()

    async with db._begin_immediate_session() as s:
        user = (
            await s.execute(select(User).where(User.telegram_id == tg_uid))
        ).scalar_one_or_none()
        if user is None:
            raise ValueError("حساب کاربری پیدا نشد.")

        tier_order = await _resolve_user_tier_order_in_tx(s, user.tier_slug)
        policy = get_bet_tier_policy(tier_order)
        pay = (
            bet_int
            if not is_win
            else max(0, min(raw_pay, policy.max_payout_per_game))
        )

        db_uid = int(user.id)
        res = await s.execute(
            update(User)
            .where(User.id == db_uid)
            .values(loyalty_points=func.coalesce(User.loyalty_points, 0) + pay)
            .returning(User.loyalty_points)
        )
        new_bal = int(res.scalar_one())
        if is_win:
            await s.execute(
                sqlite_insert(UserDailyBetStat)
                .values(
                    user_id=tg_uid,
                    day_key=today,
                    games_played=1,
                    total_wagered=bet_int,
                    total_payout=pay,
                    net_profit=pay - bet_int,
                    rake_paid=0,
                )
                .on_conflict_do_update(
                    index_elements=["user_id", "day_key"],
                    set_={
                        "games_played": UserDailyBetStat.games_played + 1,
                        "total_wagered": UserDailyBetStat.total_wagered + bet_int,
                        "total_payout": UserDailyBetStat.total_payout + pay,
                        "net_profit": UserDailyBetStat.net_profit + (pay - bet_int),
                    },
                )
            )
            await s.execute(
                update(UserGameStat)
                .where(UserGameStat.user_id == db_uid, UserGameStat.game_key == "mines")
                .values(wins_count=UserGameStat.wins_count + 1)
            )

    if is_win:
        await _fire_mission_event(db_uid, "game_played")
        if pay > bet_int:
            await _fire_mission_event(db_uid, "game_won")

    return {"ok": True, "user_id": db_uid, "payout_amount": pay, "balance": new_bal}


async def record_mines_loss(telegram_id: int, bet: int) -> dict:
    """ثبت اتمیک باخت مین‌روب در آمار شرط‌بندی روزانه (به وقت تهران)."""
    if isinstance(bet, bool) or int(bet) <= 0:
        return {"ok": True, "recorded": False}
    bet_int = int(bet)
    tg_uid = int(telegram_id)
    today = tehran_day_key()

    recorded_uid: int | None = None
    async with db._begin_immediate_session() as s:
        user = (
            await s.execute(select(User).where(User.telegram_id == tg_uid))
        ).scalar_one_or_none()
        if user is None:
            return {"ok": False, "recorded": False}
        recorded_uid = int(user.id)
        await s.execute(
            sqlite_insert(UserDailyBetStat)
            .values(
                user_id=tg_uid,
                day_key=today,
                games_played=1,
                total_wagered=bet_int,
                total_payout=0,
                net_profit=-bet_int,
                rake_paid=0,
            )
            .on_conflict_do_update(
                index_elements=["user_id", "day_key"],
                set_={
                    "games_played": UserDailyBetStat.games_played + 1,
                    "total_wagered": UserDailyBetStat.total_wagered + bet_int,
                    "net_profit": UserDailyBetStat.net_profit - bet_int,
                },
            )
        )

    await _fire_mission_event(recorded_uid, "game_played")
    return {"ok": True, "recorded": True, "bet": bet_int}


async def purchase_ai_tokens_with_coins(
    telegram_id: int,
    qty: int = 1,
    *,
    now_utc: datetime | None = None,
) -> dict:
    """خرید اتمیک توکن هوش مصنوعی با سکه تحت قفل سطح L2+ و سقف روزانه تهران."""
    if isinstance(qty, bool):
        return {"ok": False, "error": "invalid_quantity"}
    try:
        q_int = int(qty)
    except (TypeError, ValueError):
        return {"ok": False, "error": "invalid_quantity"}
    if q_int not in (1, 3):
        return {"ok": False, "error": "invalid_quantity"}

    snap, overrides = await get_economy_state()
    token_price = effective_int(overrides, "ai_token_coin_price", AI_TOKEN_COIN_PRICE)

    tg_uid = int(telegram_id)
    day_key = tehran_day_key(now_utc)
    total_cost = q_int * token_price

    async with db._begin_immediate_session() as s:
        user = (
            await s.execute(select(User).where(User.telegram_id == tg_uid))
        ).scalar_one_or_none()
        if user is None:
            return {"ok": False, "error": "user_not_found"}
        if bool(user.is_banned):
            return {"ok": False, "error": "user_banned"}

        tier_order = await _resolve_user_tier_order_in_tx(s, user.tier_slug)
        eco = tier_economy_from_snapshot(snap, tier_order)
        cap = int(eco.ai_token_daily_buy_cap)
        if cap <= 0:
            return {"ok": False, "error": "tier_locked"}

        used_today = (
            int(user.ai_token_shop_count or 0)
            if (user.ai_token_shop_day or "") == day_key
            else 0
        )
        if used_today + q_int > cap:
            return {
                "ok": False,
                "error": "daily_token_cap_reached",
                "remaining": max(0, cap - used_today),
                "daily_cap": cap,
            }

        new_count = used_today + q_int
        upd_res = await s.execute(
            sa_text(
                "UPDATE users SET "
                "loyalty_points = COALESCE(loyalty_points, 0) - :cost, "
                "ai_tokens = COALESCE(ai_tokens, 0) + :qty, "
                "ai_token_shop_day = :day, "
                "ai_token_shop_count = :new_count "
                "WHERE id = :uid AND COALESCE(loyalty_points, 0) >= :cost "
                "RETURNING loyalty_points, ai_tokens, ai_token_shop_count"
            ),
            {
                "cost": total_cost,
                "qty": q_int,
                "day": day_key,
                "new_count": new_count,
                "uid": int(user.id),
            },
        )
        row = upd_res.first()
        if row is None:
            return {
                "ok": False,
                "error": "insufficient_balance",
                "required": total_cost,
                "balance": int(user.loyalty_points or 0),
            }

        purchased_uid = int(user.id)
        tok_result = {
            "ok": True,
            "qty": q_int,
            "cost": total_cost,
            "price_per_token": token_price,
            "new_balance": int(row[0]),
            "ai_tokens": int(row[1]),
            "used_today": int(row[2]),
            "remaining_today": max(0, cap - int(row[2])),
            "daily_cap": cap,
        }

    await _fire_mission_event(purchased_uid, "shop_purchase")
    return tok_result


# ═══════ 7. Phase 10 User Profile Completion Bonus & Gender Lock ═══════

PROFILE_COMPLETION_BONUS = 100
REFERRAL_PROFILE_INVITEE_BONUS = 50
REFERRAL_PROFILE_REFERRER_BONUS = 50
REFERRAL_PROFILE_MONTHLY_CAP = 0
REFERRAL_SPIKE_ALERT_THRESHOLD = 10

# Bounded in-memory Tehran-day spike tracker for admin alert deduplication.
_REFERRAL_SPIKE_COUNTS: dict[tuple[int, str], int] = {}
_REFERRAL_SPIKE_ALERTED: set[tuple[int, str]] = set()
_MAX_SPIKE_TRACKER_ENTRIES = 5000


def _reset_referral_spike_tracker() -> None:
    """Clear in-memory referral spike state (used in unit tests)."""
    _REFERRAL_SPIKE_COUNTS.clear()
    _REFERRAL_SPIKE_ALERTED.clear()


def _record_referral_spike(referrer_id: int, day_key: str) -> tuple[int, bool]:
    """Increment Tehran-day referral completion count and emit at most 1 spike alert (>10/day)."""
    if len(_REFERRAL_SPIKE_COUNTS) > _MAX_SPIKE_TRACKER_ENTRIES:
        stale = [k for k in _REFERRAL_SPIKE_COUNTS if k[1] != day_key]
        for k in stale:
            _REFERRAL_SPIKE_COUNTS.pop(k, None)
            _REFERRAL_SPIKE_ALERTED.discard(k)
        while len(_REFERRAL_SPIKE_COUNTS) > _MAX_SPIKE_TRACKER_ENTRIES:
            oldest = next(iter(_REFERRAL_SPIKE_COUNTS))
            _REFERRAL_SPIKE_COUNTS.pop(oldest, None)
            _REFERRAL_SPIKE_ALERTED.discard(oldest)
    key = (int(referrer_id), str(day_key))
    count = _REFERRAL_SPIKE_COUNTS.get(key, 0) + 1
    _REFERRAL_SPIKE_COUNTS[key] = count
    should_alert = count > REFERRAL_SPIKE_ALERT_THRESHOLD and key not in _REFERRAL_SPIKE_ALERTED
    if should_alert:
        _REFERRAL_SPIKE_ALERTED.add(key)
    return count, should_alert
GENDER_CHANGE_COST = 200
GENDER_CHANGE_COOLDOWN_DAYS = 30

IRAN_PROVINCES: tuple[str, ...] = (
    "آذربایجان شرقی",
    "آذربایجان غربی",
    "اردبیل",
    "اصفهان",
    "البرز",
    "ایلام",
    "بوشهر",
    "تهران",
    "چهارمحال و بختیاری",
    "خراسان جنوبی",
    "خراسان رضوی",
    "خراسان شمالی",
    "خوزستان",
    "زنجان",
    "سمنان",
    "سیستان و بلوچستان",
    "فارس",
    "قزوین",
    "قم",
    "کردستان",
    "کرمان",
    "کرمانشاه",
    "کهگیلویه و بویراحمد",
    "گلستان",
    "گیلان",
    "لرستان",
    "مازندران",
    "مرکزی",
    "هرمزگان",
    "همدان",
    "یزد",
)
_IRAN_PROVINCES_SET: frozenset[str] = frozenset(IRAN_PROVINCES)


def profile_completion_progress(user: dict | User) -> tuple[int, list[str]]:
    """محاسبه پیشرفت تکمیل ۵ فیلد اجباری پروفایل (بیوگرافی اختیاری است)."""
    if isinstance(user, dict):
        nick = user.get("nickname")
        gen = user.get("gender")
        age = user.get("age")
        prov = user.get("province")
        photo = user.get("photo_file_id")
    else:
        nick = user.nickname
        gen = user.gender
        age = user.age
        prov = user.province
        photo = user.photo_file_id

    missing: list[str] = []
    if not (nick and str(nick).strip()):
        missing.append("nickname")
    if gen not in ("male", "female"):
        missing.append("gender")
    if age is None or not (13 <= int(age) <= 70):
        missing.append("age")
    if not (prov and str(prov) in _IRAN_PROVINCES_SET):
        missing.append("province")
    if not (photo and str(photo).strip()):
        missing.append("photo_file_id")
    return 5 - len(missing), missing


async def claim_profile_completion_bonus(
    db_user_id: int,
    *,
    now_utc: datetime | None = None,
) -> dict:
    """اعطای اتمیک سکه تکمیل پروفایل و پاداش دعوت دوطرفه بر اساس تنظیمات زنده اقتصاد."""
    uid = int(db_user_id)
    snap, overrides = await get_economy_state()
    profile_bonus = effective_int(overrides, "profile_completion_bonus", PROFILE_COMPLETION_BONUS)
    ref_enabled = bool(snap.get("referral_enabled", 1))
    inv_bonus_cfg = (
        effective_int(overrides, "referral_profile_invitee_bonus", REFERRAL_PROFILE_INVITEE_BONUS)
        if ref_enabled
        else 0
    )
    ref_bonus_cfg = (
        effective_int(overrides, "referral_profile_referrer_bonus", REFERRAL_PROFILE_REFERRER_BONUS)
        if ref_enabled
        else 0
    )
    monthly_cap_cfg = effective_int(overrides, "referral_profile_monthly_cap", REFERRAL_PROFILE_MONTHLY_CAP)

    new_balance = 0
    invitee_referral_bonus = 0
    referrer_id: int | None = None

    # گام ۱: فقط قفل دعوت‌شونده را می‌گیریم تا هرگز دو قفل هم‌زمان و بن‌بست A/B رخ ندهد
    async with _get_user_lock(uid):
        async with _tx() as s:
            user = await s.get(User, uid)
            if user is None:
                raise ValueError(f"User {uid} not found")
            if bool(user.is_banned):
                raise ValueError("حساب کاربر مسدود است.")

            done_cnt, missing = profile_completion_progress(user)
            if done_cnt < 5:
                return {"awarded": 0, "reason": "incomplete", "missing": missing}

            eligible_ref_flip = (
                ref_enabled
                and user.referred_by_user_id is not None
                and not bool(user.referral_profile_rewarded)
            )
            res = await s.execute(
                sa_text(
                    "UPDATE users SET profile_bonus_claimed = 1, "
                    "loyalty_points = COALESCE(loyalty_points, 0) + CASE "
                    "WHEN :ref_en = 1 AND referred_by_user_id IS NOT NULL AND COALESCE(referral_profile_rewarded, 0) = 0 "
                    "THEN :total_ref ELSE :base END, "
                    "activity_points_total = COALESCE(activity_points_total, 0) + CASE "
                    "WHEN :ref_en = 1 AND referred_by_user_id IS NOT NULL AND COALESCE(referral_profile_rewarded, 0) = 0 "
                    "THEN :total_ref ELSE :base END, "
                    "referral_profile_rewarded = CASE "
                    "WHEN :ref_en = 1 AND referred_by_user_id IS NOT NULL AND COALESCE(referral_profile_rewarded, 0) = 0 "
                    "THEN 1 ELSE COALESCE(referral_profile_rewarded, 0) END "
                    "WHERE id = :uid AND COALESCE(profile_bonus_claimed, 0) = 0 "
                    "RETURNING loyalty_points, referred_by_user_id, referral_profile_rewarded"
                ),
                {
                    "uid": uid,
                    "ref_en": 1 if ref_enabled else 0,
                    "base": profile_bonus,
                    "total_ref": profile_bonus + inv_bonus_cfg,
                },
            )
            row = res.first()
            if row is None:
                return {"awarded": 0, "reason": "already_claimed"}

            new_balance = int(row[0])
            raw_ref_id = row[1]
            ref_rewarded_now = bool(row[2])
            if eligible_ref_flip and raw_ref_id is not None and ref_rewarded_now:
                ref_cand = int(raw_ref_id)
                if ref_cand > 0 and ref_cand != uid:
                    invitee_referral_bonus = inv_bonus_cfg
                    referrer_id = ref_cand

    # گام ۲: پس از آزادسازی کامل قفل دعوت‌شونده، قفل معرف را برای پرداخت پاداش معرف می‌گیریم
    referrer_awarded = 0
    referrer_reason = "referral_disabled" if not ref_enabled else "none"
    referrer_telegram_id: int | None = None
    referrer_month_used = 0
    referrer_new_balance: int | None = None

    if ref_enabled and referrer_id is not None and ref_bonus_cfg <= 0:
        referrer_reason = "zero_bonus"
    elif ref_enabled and referrer_id is not None:
        dt_now = datetime.now(timezone.utc) if now_utc is None else now_utc
        if dt_now.tzinfo is None:
            dt_now = dt_now.replace(tzinfo=timezone.utc)
        else:
            dt_now = dt_now.astimezone(timezone.utc)
        month_key = dt_now.strftime("%Y-%m")

        async with _get_user_lock(referrer_id):
            async with _tx() as s:
                ref_u = await s.get(User, referrer_id)
                if ref_u is None or bool(ref_u.is_banned):
                    referrer_reason = "banned_or_missing"
                else:
                    used = (
                        int(ref_u.referral_profile_month_count or 0)
                        if ref_u.referral_profile_month == month_key
                        else 0
                    )
                    cap = int(monthly_cap_cfg)
                    if cap > 0 and used >= cap:
                        referrer_reason = "monthly_cap_reached"
                        referrer_month_used = used
                    else:
                        new_cnt = used + 1
                        rres = await s.execute(
                            sa_text(
                                "UPDATE users SET "
                                "loyalty_points = COALESCE(loyalty_points, 0) + :bonus, "
                                "activity_points_total = COALESCE(activity_points_total, 0) + :bonus, "
                                "referral_profile_month = :ym, "
                                "referral_profile_month_count = :cnt "
                                "WHERE id = :rid AND COALESCE(is_banned, 0) = 0 "
                                "RETURNING loyalty_points, telegram_id"
                            ),
                            {
                                "bonus": ref_bonus_cfg,
                                "ym": month_key,
                                "cnt": new_cnt,
                                "rid": referrer_id,
                            },
                        )
                        rrow = rres.first()
                        if rrow is None:
                            referrer_reason = "banned_or_missing"
                        else:
                            referrer_awarded = ref_bonus_cfg
                            referrer_reason = "awarded"
                            referrer_new_balance = int(rrow[0])
                            referrer_telegram_id = int(rrow[1])
                            referrer_month_used = new_cnt

    admin_spike_alert = False
    referrer_day_count = 0
    if ref_enabled and referrer_id is not None and referrer_awarded > 0:
        await _fire_mission_event(referrer_id, "referral_completed")
        day_k = tehran_day_key(now_utc)
        referrer_day_count, admin_spike_alert = _record_referral_spike(referrer_id, day_k)

    awarded_total = profile_bonus + invitee_referral_bonus
    return {
        "awarded": awarded_total,
        "profile_bonus": profile_bonus,
        "invitee_referral_bonus": invitee_referral_bonus,
        "new_balance": new_balance,
        "reason": "claimed",
        "referral_disabled": not ref_enabled,
        "referrer_awarded": referrer_awarded,
        "referrer_reason": referrer_reason,
        "referrer_telegram_id": referrer_telegram_id,
        "referrer_new_balance": referrer_new_balance,
        "referrer_month_used": referrer_month_used,
        "referrer_month_cap": monthly_cap_cfg,
        "admin_spike_alert": admin_spike_alert,
        "referrer_day_count": referrer_day_count,
    }


async def change_user_gender(
    db_user_id: int,
    new_gender: str,
    *,
    confirm_paid: bool = False,
    now_utc: datetime | None = None,
) -> dict:
    """تغییر جنسیت با قفل اتمیک: اولین بار رایگان، اصلاح اول رایگان، سپس هر ۳۰ روز و ۲۰۰ سکه."""
    if new_gender not in ("male", "female"):
        raise ValueError("جنسیت نامعتبر است.")

    uid = int(db_user_id)
    now_dt = datetime.now(timezone.utc) if now_utc is None else now_utc
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    else:
        now_dt = now_dt.astimezone(timezone.utc)

    async with _get_user_lock(uid):
        async with _tx() as s:
            user = await s.get(User, uid)
            if user is None:
                raise ValueError(f"User {uid} not found")
            if bool(user.is_banned):
                raise ValueError("حساب کاربر مسدود است.")

            cur_g = user.gender
            if cur_g == new_gender:
                return {"status": "unchanged", "gender": cur_g, "cost": 0}

            if cur_g is None:
                await s.execute(
                    update(User)
                    .where(User.id == uid)
                    .values(gender=new_gender)
                )
                return {"status": "set_initial", "gender": new_gender, "cost": 0}

            used = int(user.gender_changes_used or 0)
            if used == 0:
                await s.execute(
                    update(User)
                    .where(User.id == uid)
                    .values(
                        gender=new_gender,
                        gender_changes_used=1,
                        gender_changed_at=now_dt,
                    )
                )
                return {"status": "changed_free", "gender": new_gender, "cost": 0}

            if user.gender_changed_at is not None:
                last_dt = user.gender_changed_at
                if last_dt.tzinfo is None:
                    last_dt = last_dt.replace(tzinfo=timezone.utc)
                else:
                    last_dt = last_dt.astimezone(timezone.utc)
                elapsed = (now_dt - last_dt).total_seconds()
                cooldown_secs = GENDER_CHANGE_COOLDOWN_DAYS * 86400
                if elapsed < cooldown_secs:
                    days_left = max(1, math.ceil((cooldown_secs - elapsed) / 86400))
                    return {
                        "status": "cooldown",
                        "days_left": days_left,
                        "cost": GENDER_CHANGE_COST,
                    }

            if not confirm_paid:
                return {
                    "status": "confirm_required",
                    "cost": GENDER_CHANGE_COST,
                    "target_gender": new_gender,
                }

            res = await s.execute(
                update(User)
                .where(User.id == uid, User.loyalty_points >= GENDER_CHANGE_COST)
                .values(
                    loyalty_points=User.loyalty_points - GENDER_CHANGE_COST,
                    gender=new_gender,
                    gender_changes_used=func.coalesce(User.gender_changes_used, 0) + 1,
                    gender_changed_at=now_dt,
                )
                .returning(User.loyalty_points)
            )
            row = res.first()
            if row is None:
                return {
                    "status": "insufficient_coins",
                    "cost": GENDER_CHANGE_COST,
                }
            return {
                "status": "changed_paid",
                "gender": new_gender,
                "cost": GENDER_CHANGE_COST,
                "new_balance": int(row[0]),
            }
