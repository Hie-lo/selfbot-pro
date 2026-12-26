"""
موتور اتمیک ماموریت‌های روزانه و دستاوردهای یک‌بارمصرف (Phase 18B-1).

قوانین معماری:
  • هر تراکنش نوشتن از `db._begin_immediate_session()` استفاده می‌کند و از تداخل تراکنش پرهیز دارد.
  • ثبت رویدادها (`record_mission_event`) فقط به صورت post-commit از ماژول‌های دیگر صدا زده می‌شود.
  • Upsert ها تماماً ORM-bound از طریق `sqlite_insert` هستند تا `TZDateTime` و ستون‌های `NOT NULL` ایمن بمانند.
  • `get_user_missions_snapshot` کاملاً فقط-خواندنی است (صفر نوشتن، صفر اسکن تاریخی).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from sqlalchemy import func, select, text as sa_text, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from core.economy_config import (
    DAILY_MISSION_SPECS,
    MILESTONE_MISSION_SPECS,
    MISSION_EVENT_TARGETS,
    MISSION_SPECS_BY_KEY,
    get_mission_reward,
    split_daily_mission_reward,
    tehran_day_key,
    tier_order_from_slug,
)
from core.channel_missions import (
    CHANNEL_BOOST_KEY,
    CHANNEL_JOIN_KEY,
    DEFAULT_BOOST_REWARD,
    DEFAULT_JOIN_REWARD,
    build_promo_channel_urls,
    get_promo_channel_id,
)
from core.economy_settings import get_economy_snapshot, tier_economy_from_snapshot
from database import db
from database.models import (
    ChannelMissionClaim,
    LoyaltyTier,
    User,
    UserDailyGameStat,
    UserMissionProgress,
    utcnow,
)

logger = logging.getLogger("missions")


def _normalize_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return utcnow()
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


async def _resolve_tier_order_in_tx(session, tier_slug: str | None) -> int:
    slug = str(tier_slug or "").strip()
    if slug:
        so = await session.scalar(
            select(LoyaltyTier.sort_order).where(LoyaltyTier.slug == slug).limit(1)
        )
        if so is not None:
            return max(1, min(6, int(so)))
    return tier_order_from_slug(slug)


async def _apply_mission_payout_in_tx(
    session,
    *,
    uid: int,
    day_key: str,
    base_game_daily_cap: int,
    coin_reward: int,
    cap_boost: int,
) -> tuple[int, int, int]:
    """واریز اتمیک سکه و افزایش سقف بازی روزانه داخل همان تراکنش `BEGIN IMMEDIATE`."""
    if int(coin_reward) > 0:
        res_bal = await session.execute(
            sa_text(
                "UPDATE users SET "
                "loyalty_points = COALESCE(loyalty_points, 0) + :coins "
                "WHERE id = :uid RETURNING loyalty_points"
            ),
            {"coins": int(coin_reward), "uid": int(uid)},
        )
        new_balance = int(res_bal.scalar_one())
    else:
        bal_val = await session.scalar(
            select(func.coalesce(User.loyalty_points, 0)).where(User.id == int(uid))
        )
        new_balance = int(bal_val or 0)

    if cap_boost > 0:
        await session.execute(
            sqlite_insert(UserDailyGameStat)
            .values(
                user_id=int(uid),
                day_key=str(day_key),
                points_earned=0,
                games_rewarded=0,
                host_bonuses_count=0,
                bonus_cap=int(cap_boost),
            )
            .on_conflict_do_update(
                index_elements=["user_id", "day_key"],
                set_={
                    "bonus_cap": func.coalesce(UserDailyGameStat.bonus_cap, 0) + int(cap_boost)
                },
            )
        )

    bonus_cap_today = int(
        (
            await session.scalar(
                select(func.coalesce(UserDailyGameStat.bonus_cap, 0)).where(
                    UserDailyGameStat.user_id == int(uid),
                    UserDailyGameStat.day_key == str(day_key),
                )
            )
        )
        or 0
    )
    effective_daily_cap = int(base_game_daily_cap) + bonus_cap_today
    return new_balance, effective_daily_cap, bonus_cap_today


async def record_mission_event(
    user_id_or_telegram_id: int,
    event_type: str,
    amount: int = 1,
    *,
    by_telegram_id: bool = False,
    now_utc: datetime | None = None,
) -> bool:
    """
    ثبت افزایشی پیشرفت ماموریت‌ها پس از commit تراکنش اصلی.
    برای کاربران بن‌شده یا یافت‌نشده، مقدار نامعتبر یا ماموریت‌های claimشده هیچ تغییری نمی‌دهد.
    """
    ev = str(event_type or "").strip()
    targets = MISSION_EVENT_TARGETS.get(ev)
    if targets is None:
        return False
    if isinstance(amount, bool):
        return False
    try:
        amt = int(amount)
    except (TypeError, ValueError):
        return False
    if amt <= 0:
        return False

    snap = await get_economy_snapshot()
    if not bool(snap.get("missions_enabled", 1)):
        return False

    ident = int(user_id_or_telegram_id)
    now_dt = _normalize_utc(now_utc)
    day_key = tehran_day_key(now_dt)

    async with db._begin_immediate_session() as s:
        user_stmt = select(User.id, User.is_banned).where(
            User.telegram_id == ident if by_telegram_id else User.id == ident
        )
        u_row = (await s.execute(user_stmt)).first()
        if u_row is None or bool(u_row[1]):
            return False
        uid = int(u_row[0])

        for mkey, period_mode in targets:
            spec = MISSION_SPECS_BY_KEY[mkey]
            pkey = day_key if period_mode == "daily" else "once"
            targ = int(spec.target)
            init_prog = min(targ, amt)
            await s.execute(
                sqlite_insert(UserMissionProgress)
                .values(
                    user_id=uid,
                    mission_key=mkey,
                    period_key=pkey,
                    progress=init_prog,
                    target=targ,
                    coins_awarded=0,
                    bonus_cap_awarded=0,
                    claimed_at_utc=None,
                    updated_at_utc=now_dt,
                )
                .on_conflict_do_update(
                    index_elements=["user_id", "mission_key", "period_key"],
                    set_={
                        "progress": func.min(
                            UserMissionProgress.target,
                            UserMissionProgress.progress + amt,
                        ),
                        "updated_at_utc": now_dt,
                    },
                    where=UserMissionProgress.claimed_at_utc.is_(None),
                )
            )
    return True


async def checkin_daily_mission(
    telegram_id: int,
    *,
    now_utc: datetime | None = None,
) -> dict:
    """ثبت اتمیک حضور روزانه (`daily_checkin`) + واریز سکه و افزایش سقف بازی امروز."""
    snap = await get_economy_snapshot()
    if not bool(snap.get("missions_enabled", 1)):
        return {"ok": False, "error": "missions_disabled"}

    tg_id = int(telegram_id)
    now_dt = _normalize_utc(now_utc)
    day_key = tehran_day_key(now_dt)

    async with db._begin_immediate_session() as s:
        user = (
            await s.execute(select(User).where(User.telegram_id == tg_id))
        ).scalar_one_or_none()
        if user is None:
            return {"ok": False, "error": "user_not_found"}
        if bool(user.is_banned):
            return {"ok": False, "error": "user_banned"}

        uid = int(user.id)
        tier_order = await _resolve_tier_order_in_tx(s, user.tier_slug)
        eco = tier_economy_from_snapshot(snap, tier_order)
        coin_reward, cap_boost = split_daily_mission_reward(
            eco.mission_direct_daily, eco.mission_boost_cap, "daily_checkin"
        )

        await s.execute(
            sqlite_insert(UserMissionProgress)
            .values(
                user_id=uid,
                mission_key="daily_checkin",
                period_key=day_key,
                progress=1,
                target=1,
                coins_awarded=0,
                bonus_cap_awarded=0,
                claimed_at_utc=None,
                updated_at_utc=now_dt,
            )
            .on_conflict_do_nothing(
                index_elements=["user_id", "mission_key", "period_key"]
            )
        )

        upd = await s.execute(
            update(UserMissionProgress)
            .where(
                UserMissionProgress.user_id == uid,
                UserMissionProgress.mission_key == "daily_checkin",
                UserMissionProgress.period_key == day_key,
                UserMissionProgress.claimed_at_utc.is_(None),
            )
            .values(
                progress=1,
                claimed_at_utc=now_dt,
                coins_awarded=int(coin_reward),
                bonus_cap_awarded=int(cap_boost),
                updated_at_utc=now_dt,
            )
        )
        if (upd.rowcount or 0) != 1:
            return {
                "ok": False,
                "error": "already_claimed",
                "mission_key": "daily_checkin",
                "period_key": day_key,
            }

        new_balance, effective_daily_cap, bonus_cap_today = await _apply_mission_payout_in_tx(
            s,
            uid=uid,
            day_key=day_key,
            base_game_daily_cap=int(eco.base_game_daily_cap),
            coin_reward=coin_reward,
            cap_boost=cap_boost,
        )

    return {
        "ok": True,
        "mission_key": "daily_checkin",
        "period_key": day_key,
        "coins_awarded": int(coin_reward),
        "bonus_cap_awarded": int(cap_boost),
        "new_balance": new_balance,
        "effective_daily_cap": effective_daily_cap,
        "bonus_cap_today": bonus_cap_today,
    }


async def claim_mission_reward(
    telegram_id: int,
    mission_key: str,
    *,
    now_utc: datetime | None = None,
) -> dict:
    """دریافت اتمیک جایزه ماموریت تکمیل‌شده با قفل ضد دریافت تکراری و واریز هم‌زمان سقف روزانه."""
    mkey = str(mission_key or "").strip()
    spec = MISSION_SPECS_BY_KEY.get(mkey)
    if spec is None:
        return {"ok": False, "error": "invalid_mission", "mission_key": mkey}
    if mkey == "daily_checkin":
        return await checkin_daily_mission(telegram_id, now_utc=now_utc)

    snap = await get_economy_snapshot()
    if not bool(snap.get("missions_enabled", 1)):
        return {"ok": False, "error": "missions_disabled"}

    tg_id = int(telegram_id)
    now_dt = _normalize_utc(now_utc)
    day_key = tehran_day_key(now_dt)
    period_key = day_key if spec.period == "daily" else "once"

    async with db._begin_immediate_session() as s:
        user = (
            await s.execute(select(User).where(User.telegram_id == tg_id))
        ).scalar_one_or_none()
        if user is None:
            return {"ok": False, "error": "user_not_found"}
        if bool(user.is_banned):
            return {"ok": False, "error": "user_banned"}

        uid = int(user.id)
        tier_order = await _resolve_tier_order_in_tx(s, user.tier_slug)
        eco = tier_economy_from_snapshot(snap, tier_order)
        if spec.period == "daily":
            coin_reward, cap_boost = split_daily_mission_reward(
                eco.mission_direct_daily, eco.mission_boost_cap, mkey
            )
        else:
            coin_reward, cap_boost = get_mission_reward(tier_order, mkey)

        upd = await s.execute(
            update(UserMissionProgress)
            .where(
                UserMissionProgress.user_id == uid,
                UserMissionProgress.mission_key == mkey,
                UserMissionProgress.period_key == period_key,
                UserMissionProgress.claimed_at_utc.is_(None),
                UserMissionProgress.progress >= UserMissionProgress.target,
            )
            .values(
                claimed_at_utc=now_dt,
                coins_awarded=int(coin_reward),
                bonus_cap_awarded=int(cap_boost),
                updated_at_utc=now_dt,
            )
        )
        if (upd.rowcount or 0) != 1:
            existing = await s.scalar(
                select(UserMissionProgress).where(
                    UserMissionProgress.user_id == uid,
                    UserMissionProgress.mission_key == mkey,
                    UserMissionProgress.period_key == period_key,
                )
            )
            if existing is not None and existing.claimed_at_utc is not None:
                return {
                    "ok": False,
                    "error": "already_claimed",
                    "mission_key": mkey,
                    "period_key": period_key,
                }
            return {
                "ok": False,
                "error": "not_completed",
                "mission_key": mkey,
                "period_key": period_key,
            }

        new_balance, effective_daily_cap, bonus_cap_today = await _apply_mission_payout_in_tx(
            s,
            uid=uid,
            day_key=day_key,
            base_game_daily_cap=int(eco.base_game_daily_cap),
            coin_reward=coin_reward,
            cap_boost=cap_boost,
        )

    return {
        "ok": True,
        "mission_key": mkey,
        "period_key": period_key,
        "coins_awarded": int(coin_reward),
        "bonus_cap_awarded": int(cap_boost),
        "new_balance": new_balance,
        "effective_daily_cap": effective_daily_cap,
        "bonus_cap_today": bonus_cap_today,
    }


async def get_user_missions_snapshot(
    telegram_id: int,
    *,
    now_utc: datetime | None = None,
) -> dict:
    """دریافت نمای فقط-خواندنی ماموریت‌های روزانه، دستاوردها و شمارنده دکمه (`claimable_count`)."""
    snap = await get_economy_snapshot()
    missions_enabled = bool(snap.get("missions_enabled", 1))
    promo_channel_id = await get_promo_channel_id()
    join_url, boost_url = build_promo_channel_urls(promo_channel_id)
    join_reward = int(snap.get("channel_join_reward", DEFAULT_JOIN_REWARD))
    boost_reward = int(snap.get("channel_boost_reward", DEFAULT_BOOST_REWARD))
    tg_id = int(telegram_id)
    now_dt = _normalize_utc(now_utc)
    day_key = tehran_day_key(now_dt)

    async with db.get_session_factory()() as s:
        user = (
            await s.execute(select(User).where(User.telegram_id == tg_id))
        ).scalar_one_or_none()
        if user is None:
            return {"ok": False, "error": "user_not_found"}
        if bool(user.is_banned):
            return {"ok": False, "error": "user_banned"}

        uid = int(user.id)
        tier_order = await _resolve_tier_order_in_tx(s, user.tier_slug)
        eco = tier_economy_from_snapshot(snap, tier_order)
        tier_title_raw = await s.scalar(
            select(LoyaltyTier.title_fa).where(LoyaltyTier.slug == str(user.tier_slug or "").strip()).limit(1)
        )
        tier_title_fa = str(tier_title_raw or "").strip() or eco.title_fa or f"سطح {tier_order}"

        daily_stat = await s.scalar(
            select(UserDailyGameStat).where(
                UserDailyGameStat.user_id == uid,
                UserDailyGameStat.day_key == day_key,
            )
        )
        points_earned = int(daily_stat.points_earned or 0) if daily_stat is not None else 0
        bonus_cap = int(daily_stat.bonus_cap or 0) if daily_stat is not None else 0
        base_cap = int(eco.base_game_daily_cap)
        effective_daily_cap = base_cap + bonus_cap

        rows = list(
            (
                await s.execute(
                    select(UserMissionProgress).where(
                        UserMissionProgress.user_id == uid,
                        UserMissionProgress.period_key.in_((day_key, "once")),
                    )
                )
            )
            .scalars()
            .all()
        )
        claimed_channel_keys: set[str] = set()
        if promo_channel_id:
            claimed_channel_keys = set(
                (
                    await s.execute(
                        select(ChannelMissionClaim.mission_key).where(
                            ChannelMissionClaim.user_id == uid
                        )
                    )
                )
                .scalars()
                .all()
            )

    by_key = {(r.mission_key, r.period_key): r for r in rows}

    daily_items: list[dict] = []
    for spec in DAILY_MISSION_SPECS:
        row = by_key.get((spec.key, day_key))
        coin_r, boost_r = split_daily_mission_reward(
            eco.mission_direct_daily, eco.mission_boost_cap, spec.key
        )
        claimed = row is not None and row.claimed_at_utc is not None
        if spec.key == "daily_checkin":
            progress = 1 if claimed else 0
            can_checkin = not claimed
            claimable = not claimed
        else:
            progress = min(spec.target, int(row.progress or 0)) if row is not None else 0
            can_checkin = False
            claimable = (not claimed) and (progress >= spec.target)
        daily_items.append(
            {
                "key": spec.key,
                "title_fa": spec.title_fa,
                "period": "daily",
                "period_key": day_key,
                "progress": progress,
                "target": int(spec.target),
                "coins_reward": int(coin_r),
                "cap_boost": int(boost_r),
                "claimed": claimed,
                "claimable": claimable,
                "can_checkin": can_checkin,
            }
        )

    milestone_items: list[dict] = []
    for spec in MILESTONE_MISSION_SPECS:
        row = by_key.get((spec.key, "once"))
        claimed = row is not None and row.claimed_at_utc is not None
        progress = min(spec.target, int(row.progress or 0)) if row is not None else 0
        claimable = (not claimed) and (progress >= spec.target)
        milestone_items.append(
            {
                "key": spec.key,
                "title_fa": spec.title_fa,
                "period": "once",
                "period_key": "once",
                "progress": progress,
                "target": int(spec.target),
                "coins_reward": int(spec.fixed_coins),
                "cap_boost": 0,
                "claimed": claimed,
                "claimable": claimable,
                "can_checkin": False,
            }
        )

    channel_missions: list[dict] = []
    if promo_channel_id:
        channel_missions.extend([
            {
                "key": CHANNEL_JOIN_KEY,
                "title_fa": "عضویت در کانال رسمی",
                "coins_reward": join_reward,
                "url": join_url,
                "claimed": CHANNEL_JOIN_KEY in claimed_channel_keys,
            },
            {
                "key": CHANNEL_BOOST_KEY,
                "title_fa": "بوست کانال رسمی",
                "coins_reward": boost_reward,
                "url": boost_url,
                "claimed": CHANNEL_BOOST_KEY in claimed_channel_keys,
            },
        ])

    claimable_count = (
        sum(1 for item in daily_items if item["claimable"])
        + sum(1 for item in milestone_items if item["claimable"])
        + sum(1 for item in channel_missions if not item["claimed"])
        if missions_enabled
        else 0
    )
    return {
        "ok": True,
        "missions_enabled": missions_enabled,
        "tier_order": tier_order,
        "tier_title_fa": tier_title_fa,
        "day_key": day_key,
        "base_game_daily_cap": base_cap,
        "bonus_cap": bonus_cap,
        "effective_daily_cap": effective_daily_cap,
        "points_earned": points_earned,
        "daily": daily_items,
        "milestones": milestone_items,
        "promo_channel_id": promo_channel_id,
        "channel_missions": channel_missions,
        "claimable_count": claimable_count,
    }
