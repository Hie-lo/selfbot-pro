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
    if amount < GLOBAL_MIN_BET:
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
    policy = get_bet_tier_policy(level)
    coins = max(0, int(user.get("loyalty_points") or 0))
    net_prof = int(daily_net_profit or 0)

    if net_prof >= policy.daily_net_profit_cap:
        text = (
            f"🎮 بازی <b>{safe_title}</b>\n\n"
            f"🛑 سقف سود روزانه شما تکمیل شده است (<b>{policy.daily_net_profit_cap:,}</b> سکه).\n"
            "⏰ ریست در ۰۰:۰۰ تهران انجام می‌شود."
        )
        return text, InlineKeyboardMarkup([])

    if coins < GLOBAL_MIN_BET:
        text = (
            f"🎮 بازی <b>{safe_title}</b>\n\n"
            f"🪙 موجودی شما کافی نیست (حداقل <b>{GLOBAL_MIN_BET}</b> سکه لازم است).\n"
            f"موجودی فعلی: <b>{coins:,} سکه</b>"
        )
        return text, InlineKeyboardMarkup([])

    affordable = [p for p in policy.presets if p <= coins]
    if not affordable:
        affordable = [a for a in _FALLBACK_LOW_STAKES if a <= coins]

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
        eco1 = get_tier_economy(1)
        eco2 = get_tier_economy(2)
        lines.append(
            f"🔒 سقف شرط سطح ۱: {eco1.bet_max:,} سکه | با ارتقا به سطح ۲ سقف شرط تا "
            f"{eco2.bet_max:,} و سود روزانه تا {eco2.bet_daily_net_cap:,} سکه باز میشه"
        )

    return "\n".join(lines), InlineKeyboardMarkup(rows)
