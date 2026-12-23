"""
هسته سیاست‌های شرط‌بندی، قفل جلسات و انتخاب‌گر stateless مبلغ شرط (Phase 16A).

• صفر عملیات نوشتن در دیتابیس هنگام نمایش کارت انتخاب مبلغ
• محدودسازی سقف شرط و سقف سود خالص روزانه بر اساس سطح وفاداری کاربر (L1..L4+)
• دکمه‌های inline با budget ایمن <= ۶۴ بایت حتی برای آیدی‌های ۱۲ رقمی
"""

from __future__ import annotations

import asyncio
import html
import re
import secrets
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from core.economy_config import (
    TIER_ECONOMY,
    get_tier_economy,
    tehran_day_key,
    tier_order_from_slug,
)
from core.economy_settings import get_economy_snapshot

GLOBAL_MIN_BET = 5
PVP_RAKE_PERCENT = 10
PVE_TARGET_RTP = 0.93
PVE_STALE_FORFEIT_SECONDS = 600
PVP_STALE_LOBBY_SECONDS = 300
PVP_STALE_ACTIVE_SECONDS = 900
MAX_CONCURRENT_PVP_PER_USER = 2

GAME_CODE_MAP: dict[str, str] = {
    "mines": "mn",
    "blackjack": "bj",
    "hilo": "hl",
    "bridge": "br",
    "penalty": "pn",
    "roulette": "rr",
}
CODE_TO_GAME_MAP: dict[str, str] = {v: k for k, v in GAME_CODE_MAP.items()}

_TIER_SLUG_TO_LEVEL: dict[str, int] = {
    "starter": 1,
    "active": 2,
    "loyal": 3,
    "regular": 4,
    "pro": 5,
    "vip": 6,
}

_FALLBACK_LOW_STAKES: tuple[int, ...] = (5, 10, 15)
_STAKE_CB_RE = re.compile(
    r"^bet:st:([a-z]{2}):([1-9]\d{0,15}):([A-Za-z0-9_-]{4,16}):([1-9]\d{0,6})$"
)

_SESSION_LOCK_MAX = 2000
_SESSION_LOCKS: OrderedDict[str, asyncio.Lock] = OrderedDict()


@dataclass(frozen=True)
class BetTierPolicy:
    level: int
    min_bet: int
    max_bet: int
    presets: tuple[int, ...]
    max_payout_per_game: int
    daily_net_profit_cap: int


_POLICIES: dict[int, BetTierPolicy] = {
    order: BetTierPolicy(
        level=prof.tier_order,
        min_bet=prof.bet_min,
        max_bet=prof.bet_max,
        presets=prof.bet_presets,
        max_payout_per_game=prof.bet_max_payout,
        daily_net_profit_cap=prof.bet_daily_net_cap,
    )
    for order, prof in TIER_ECONOMY.items()
}


def user_level_from_tier_slug(tier_slug: str | None) -> int:
    """تبدیل slug سطح وفاداری به عدد سطح (پیش‌فرض ایمن ۱)."""
    return tier_order_from_slug(tier_slug)


def get_bet_tier_policy(user_level: int) -> BetTierPolicy:
    """سیاست شرط‌بندی بر اساس سطح کاربر (L1..L6)."""
    lvl = max(1, min(6, int(user_level)))
    return _POLICIES[lvl]


_CANONICAL_STAKE_STEPS: tuple[int, ...] = (
    1, 2, 5, 10, 15, 20, 25, 30, 50, 75, 100, 150, 200, 250, 300,
    400, 500, 750, 1000, 1500, 2000, 2500, 3000, 5000, 10000, 25000, 50000,
)


def build_stake_presets(
    min_bet: int,
    max_bet: int,
    default_stakes: tuple[int, ...],
) -> tuple[int, ...]:
    """تولید ۲ تا ۴ دکمه معتبر شرط سریع در بازه `[min_bet, max_bet]` (یا تک‌دکمه وقتی برابرند)."""
    lo = max(1, int(min_bet))
    hi = max(lo, int(max_bet))
    if lo == hi:
        return (lo,)
    if default_stakes and min(default_stakes) == lo and max(default_stakes) == hi:
        return tuple(default_stakes)

    nice_mid = [s for s in _CANONICAL_STAKE_STEPS if lo < s < hi]
    chosen: list[int] = [lo]
    if len(nice_mid) >= 2:
        idx1 = len(nice_mid) // 3
        idx2 = max(idx1 + 1, (2 * len(nice_mid)) // 3)
        idx2 = min(len(nice_mid) - 1, idx2)
        chosen.extend([nice_mid[idx1], nice_mid[idx2]])
    elif len(nice_mid) == 1:
        mid_val = nice_mid[0]
        chosen.append(mid_val)
        if (hi - mid_val) >= 4:
            extra = (mid_val + hi) // 2
            if mid_val < extra < hi:
                chosen.append(extra)
        elif (mid_val - lo) >= 4:
            extra = (lo + mid_val) // 2
            if lo < extra < mid_val:
                chosen.append(extra)
    else:
        span = hi - lo
        if span >= 3:
            m1 = lo + span // 3
            m2 = lo + (2 * span) // 3
            if lo < m1 < hi:
                chosen.append(m1)
            if lo < m2 < hi and m2 != m1:
                chosen.append(m2)
        elif span == 2:
            chosen.append(lo + 1)

    chosen.append(hi)
    return tuple(sorted(set(chosen)))


def bet_policy_from_snapshot(snapshot: dict[str, int], tier_order: int) -> BetTierPolicy:
    """ساخت همگام `BetTierPolicy` از روی snapshot تنظیمات اقتصاد (مقاوم در برابر مقادیر خراب DB)."""
    base = get_bet_tier_policy(tier_order)
    n = base.level
    raw_min = int(snapshot.get(f"tier_l{n}_bet_min", base.min_bet))
    raw_max = int(snapshot.get(f"tier_l{n}_bet_max", base.max_bet))
    raw_max_payout = int(snapshot.get(f"tier_l{n}_bet_max_payout", base.max_payout_per_game))
    raw_daily = int(snapshot.get(f"tier_l{n}_bet_daily_profit_cap", base.daily_net_profit_cap))

    eff_min = max(1, raw_min)
    eff_max = max(eff_min, raw_max)
    eff_max_payout = max(eff_max, raw_max_payout)
    eff_daily = max(0, raw_daily)
    stakes = (
        base.presets
        if (eff_min == base.min_bet and eff_max == base.max_bet)
        else build_stake_presets(eff_min, eff_max, base.presets)
    )
    return BetTierPolicy(
        level=n,
        min_bet=eff_min,
        max_bet=eff_max,
        presets=stakes,
        max_payout_per_game=eff_max_payout,
        daily_net_profit_cap=eff_daily,
    )


async def get_live_bet_tier_policy(tier_order: int) -> BetTierPolicy:
    """خواندن سیاست شرط‌بندی زنده یک سطح از `economy_settings`."""
    snap = await get_economy_snapshot()
    return bet_policy_from_snapshot(snap, tier_order)


def get_session_lock(key: str | int) -> asyncio.Lock:
    """دریافت قفل asyncio به ازای هر جلسه با حذف LRU قفل‌های آزاد در ظرفیت ۲۰۰۰."""
    k = str(key)
    lock = _SESSION_LOCKS.get(k)
    if lock is not None:
        _SESSION_LOCKS.move_to_end(k)
        return lock

    while len(_SESSION_LOCKS) >= _SESSION_LOCK_MAX:
        evicted = False
        for old_k, old_lock in list(_SESSION_LOCKS.items()):
            if not old_lock.locked():
                _SESSION_LOCKS.pop(old_k, None)
                evicted = True
                break
        if not evicted:
            _SESSION_LOCKS.popitem(last=False)

    lock = asyncio.Lock()
    _SESSION_LOCKS[k] = lock
    return lock


def release_session_lock(key: str | int) -> None:
    """آزادسازی ورودی قفل جلسه از رجیستری."""
    _SESSION_LOCKS.pop(str(key), None)


def parse_stake_callback(data: str | None) -> dict[str, Any] | None:
    """اعتبارسنجی callback انتخاب مبلغ: `bet:st:<code2>:<host_uid>:<nonce>:<amount>`."""
    m = _STAKE_CB_RE.match((data or "").strip())
    if not m:
        return None
    code2, raw_uid, nonce, raw_amt = m.groups()
    game_type = CODE_TO_GAME_MAP.get(code2)
    if game_type is None:
        return None
    amount = int(raw_amt)
    if amount < 1:
        return None
    return {
        "game_type": game_type,
        "code": code2,
        "host_user_id": int(raw_uid),
        "nonce": nonce,
        "amount": amount,
    }


def build_stake_picker_card(
    game_type: str,
    game_title: str,
    user: dict | None,
    *,
    daily_net_profit: int = 0,
    nonce: str | None = None,
    bot_username: str | None = "selfer_pro_bot",
    pvp_rake_percent: int | None = None,
    snapshot: dict[str, int] | None = None,
    policy: BetTierPolicy | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """ساخت کارت کاملاً stateless انتخاب مبلغ شرط (بدون هیچ نوشتن در دیتابیس)."""
    if game_type not in GAME_CODE_MAP:
        raise ValueError(f"Unsupported game_type: {game_type}")

    safe_title = html.escape(str(game_title or game_type))
    handle = (bot_username or "selfer_pro_bot").strip().lstrip("@") or "selfer_pro_bot"

    if user is None:
        text = (
            f"🎮 بازی <b>{safe_title}</b>\n\n"
            "برای شروع بازی شرطی در <b>Xp</b>، ابتدا حساب خودت را در ربات ثبت کن."
        )
        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("🚀 ثبت‌نام و شروع در Xp", url=f"https://t.me/{handle}?start=bet")]]
        )
        return text, kb

    if bool(user.get("is_banned", False)):
        text = (
            f"🎮 بازی <b>{safe_title}</b>\n\n"
            "⛔ حساب کاربری شما در حال حاضر مسدود است و امکان ثبت شرط وجود ندارد."
        )
        return text, InlineKeyboardMarkup([])

    level = user_level_from_tier_slug(user.get("tier_slug"))
    if policy is None:
        policy = bet_policy_from_snapshot(snapshot, level) if snapshot is not None else get_bet_tier_policy(level)
    coins = max(0, int(user.get("loyalty_points") or 0))
    net_prof = int(daily_net_profit or 0)

    if policy.daily_net_profit_cap <= 0 or net_prof >= policy.daily_net_profit_cap:
        text = (
            f"🎮 بازی <b>{safe_title}</b>\n\n"
            f"🛑 سقف سود روزانه شما تکمیل شده است (<b>{policy.daily_net_profit_cap:,}</b> سکه).\n"
            "⏰ ریست در ۰۰:۰۰ تهران انجام می‌شود."
        )
        return text, InlineKeyboardMarkup([])

    if coins < policy.min_bet:
        text = (
            f"🎮 بازی <b>{safe_title}</b>\n\n"
            f"🪙 موجودی شما کافی نیست (حداقل <b>{policy.min_bet:,}</b> سکه لازم است).\n"
            f"موجودی فعلی: <b>{coins:,} سکه</b>"
        )
        return text, InlineKeyboardMarkup([])

    affordable = [p for p in policy.presets if policy.min_bet <= p <= policy.max_bet and p <= coins]
    if not affordable:
        affordable = [
            a for a in (1, 2, *_FALLBACK_LOW_STAKES, 25)
            if policy.min_bet <= a <= policy.max_bet and a <= coins
        ]
        if not affordable and coins >= policy.min_bet:
            affordable = [policy.min_bet]

    code2 = GAME_CODE_MAP[game_type]
    host_uid = int(user["telegram_id"])
    nonce_str = (nonce or secrets.token_urlsafe(6))[:8]

    rows: list[list[InlineKeyboardButton]] = []
    cur_row: list[InlineKeyboardButton] = []
    for amt in affordable:
        cb = f"bet:st:{code2}:{host_uid}:{nonce_str}:{amt}"
        cur_row.append(InlineKeyboardButton(f"🪙 {amt:,}", callback_data=cb))
        if len(cur_row) == 2:
            rows.append(cur_row)
            cur_row = []
    if cur_row:
        rows.append(cur_row)

    lines = [
        f"🎮 بازی <b>{safe_title}</b> | <b>Xp</b>",
        f"🪙 موجودی: <b>{coins:,} سکه</b>  |  📈 سود امروز: <b>{net_prof:+,}/{policy.daily_net_profit_cap:,}</b>",
        "مبلغ شرط خود را انتخاب کنید:",
    ]
    if game_type in ("penalty", "roulette"):
        rake_pct = PVP_RAKE_PERCENT if pvp_rake_percent is None else max(0, min(50, int(pvp_rake_percent)))
        if rake_pct <= 0:
            lines.append("💸 کارمزد میز: <b>۰٪</b> (کل میز برای برنده)")
        else:
            lines.append(f"💸 کارمزد میز: <b>{rake_pct}٪</b> ({100 - rake_pct}٪ کل میز برای برنده)")
    if policy.level == 1:
        pol2 = bet_policy_from_snapshot(snapshot, 2) if snapshot is not None else get_bet_tier_policy(2)
        lines.append(
            f"🔒 سقف شرط سطح ۱: {policy.max_bet:,} سکه | با ارتقا به سطح ۲ سقف شرط تا "
            f"{pol2.max_bet:,} و سود روزانه تا {pol2.daily_net_profit_cap:,} سکه باز میشه"
        )

    return "\n".join(lines), InlineKeyboardMarkup(rows)
