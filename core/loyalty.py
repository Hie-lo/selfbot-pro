"""
Phase 1B Loyalty Progression, Anti-Farming Activity Points, Atomic Prompt Token Economy,
Atomic Upgrade Approvals, Game Stats & Profile Summary.

Canonical user identifier everywhere in this module is `user_id: int` = `users.id`
(SQLite primary key), NEVER `telegram_id`.
"""

from __future__ import annotations

import asyncio
import json
import time
import weakref
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from sqlalchemy import func, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from config import ADMIN_TELEGRAM_ID
from core import entitlements
from database import db
from database.models import (
    LoyaltyTier,
    LoyaltyUpgradeRequest,
    User,
    UserGameStat,
    row_to_dict,
)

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

_USER_LOCKS: weakref.WeakValueDictionary[int, asyncio.Lock] = weakref.WeakValueDictionary()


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


async def _apply_tier_transition_in_tx(
    session,
    user: User,
    target_tier: LoyaltyTier,
    all_tiers: list[LoyaltyTier],
    *,
    now_ts_f: float,
    exclude_request_id: int | None = None,
) -> int:
    """Move `user` to `target_tier`, grant one-time tier reward tokens, and supersede covered pending requests."""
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

    covered_slugs = [
        t.slug for t in all_tiers if int(t.sort_order) <= int(target_tier.sort_order)
    ]
    if covered_slugs:
        sup_stmt = (
            update(LoyaltyUpgradeRequest)
            .where(
                LoyaltyUpgradeRequest.user_id == user.id,
                LoyaltyUpgradeRequest.status == "pending",
                LoyaltyUpgradeRequest.to_tier.in_(covered_slugs),
            )
            .values(status="superseded", reviewed_at=now_ts_f)
        )
        if exclude_request_id is not None:
            sup_stmt = sup_stmt.where(LoyaltyUpgradeRequest.id != exclude_request_id)
        await session.execute(sup_stmt)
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
        points = int(user.loyalty_points or 0)
        act_points = int(user.activity_points_total or 0)
        eligible = [
            t
            for t in tiers
            if int(t.min_points) <= points and int(t.sort_order) > int(current_tier.sort_order)
        ]
        if not eligible:
            return None
        target_tier = eligible[-1]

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
    now_ts: float | int | datetime | None = None,
) -> dict:
    """Award loyalty points and streak bonus for subscription purchase/renewal."""
    if isinstance(months, bool) or int(months) <= 0:
        raise ValueError(f"months must be > 0, got {months!r}")
    uid = int(user_id)
    m_int = int(months)
    now_f = _to_utc_ts(now_ts)
    prev_f = _to_utc_ts(previous_expiry_ts) if previous_expiry_ts is not None else None
    rules = await get_loyalty_rules()

    async with _get_user_lock(uid):
        async with _tx() as s:
            user = await s.get(User, uid)
            if user is None:
                raise ValueError(f"User {uid} not found")

            user.loyalty_months = int(user.loyalty_months or 0) + m_int
            grace_secs = int(rules["streak_grace_days"]) * 86400.0
            if prev_f is not None and now_f <= (prev_f + grace_secs):
                user.renewal_streak = max(1, int(user.renewal_streak or 0)) + 1
                bonus_applied = int(rules["streak_bonus_points"])
            else:
                user.renewal_streak = 1
                bonus_applied = 0

            points_added = m_int * int(rules["points_per_month"]) + bonus_applied
            user.loyalty_points = int(user.loyalty_points or 0) + points_added
            user.last_renewal_at = now_f
            await s.flush()

            total_points = int(user.loyalty_points)
            streak = int(user.renewal_streak)

        upgrade_result = await _check_and_create_upgrade_request_unlocked(
            uid, allow_reopen_rejected=True, now_ts=now_f
        )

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
    """Award anti-farming activity points capped daily (UTC) and check upgrade eligibility."""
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
                user.loyalty_points = int(user.loyalty_points or 0) + granted
            await s.flush()

            remaining_today = max(0, cap - int(user.activity_points_today))
            total_points = int(user.loyalty_points or 0)

        if granted == 0:
            return {
                "points_added": 0,
                "capped": True,
                "remaining_today": 0,
                "total_points": total_points,
                "upgrade_result": None,
            }

        upgrade_result = await _check_and_create_upgrade_request_unlocked(
            uid, allow_reopen_rejected=False, now_ts=now_f
        )

    return {
        "points_added": granted,
        "capped": granted < req_pts,
        "remaining_today": remaining_today,
        "total_points": total_points,
        "upgrade_result": upgrade_result,
    }


async def adjust_user_loyalty_points(
    user_id: int,
    delta: int,
    *,
    now_ts: float | int | datetime | None = None,
) -> dict:
    """Admin manual adjustment of loyalty_points (floored at 0, bypasses daily cap)."""
    if isinstance(delta, bool):
        raise ValueError(f"Invalid delta: {delta!r}")
    uid = int(user_id)
    d = int(delta)
    now_f = _to_utc_ts(now_ts)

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

        upgrade_result = None
        if d > 0:
            upgrade_result = await _check_and_create_upgrade_request_unlocked(
                uid, allow_reopen_rejected=True, now_ts=now_f
            )

    return {
        "total_points": total_points,
        "upgrade_result": upgrade_result,
    }


# ═══════ 4. Atomic Upgrade Approval Workflow ═══════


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
                await s.execute(
                    update(LoyaltyUpgradeRequest)
                    .where(
                        LoyaltyUpgradeRequest.id == rid,
                        LoyaltyUpgradeRequest.status == "pending",
                    )
                    .values(status="superseded", reviewed_at=now_f)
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
            return row_to_dict(updated) or {}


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

        pending_to = await s.scalar(
            select(LoyaltyUpgradeRequest.to_tier)
            .where(
                LoyaltyUpgradeRequest.user_id == uid,
                LoyaltyUpgradeRequest.status == "pending",
            )
            .order_by(LoyaltyUpgradeRequest.id.desc())
            .limit(1)
        )

        game_rows = (
            await s.execute(
                select(UserGameStat)
                .where(UserGameStat.user_id == uid)
                .order_by(UserGameStat.plays_count.desc(), UserGameStat.game_key.asc())
            )
        ).scalars().all()

    lp = int(user.loyalty_points or 0)
    if next_tier is None:
        points_needed_for_next = 0
        progress_percent = 100
    else:
        nxt_min = int(next_tier.min_points)
        points_needed_for_next = max(0, nxt_min - lp)
        progress_percent = (
            min(100, max(0, round(lp * 100 / nxt_min))) if nxt_min > 0 else 100
        )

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
    }
