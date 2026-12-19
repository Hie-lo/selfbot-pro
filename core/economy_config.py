"""
منبع واحد (Single Source of Truth) برای پیکربندی اقتصاد ۶ سطحی، قفل قابلیت‌ها،
فروشگاه توکن AI، قوانین بازی‌ها و کلید روز تهران (UTC+03:30).

قانون معماری: این ماژول فقط از کتابخانه استاندارد پایتون استفاده می‌کند تا
هیچ ایمپورت چرخشی با database/، core/ یا bot/ ایجاد نشود.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30))

MAX_DAILY_HOST_BONUSES: int = 5
MAX_PAIRWISE_DAILY_REWARDS: int = 3
AI_TOKEN_COIN_PRICE: int = 200

MINES_VALID_STAKES: tuple[int, ...] = (
    0, 5, 10, 15, 25, 50, 100, 150, 200, 250, 350, 500, 750,
)
MINES_PAID_STAKES: tuple[int, ...] = tuple(x for x in MINES_VALID_STAKES if x > 0)

DEFAULT_FEATURE_POINT_LOCKS: dict[str, int] = {
    "typing_animation": 350,
    "translate": 750,
    "sticker_convert": 900,
    "save_from_link": 1600,
    "anti_delete": 1800,
    "timed_saver": 2200,
    "banner": 2600,
    "forward_channel": 3200,
    "channel_monitor": 3800,
    "spam": 4500,
}


@dataclass(frozen=True, slots=True)
class TierEconomyProfile:
    tier_order: int
    slug: str
    title_fa: str
    upgrade_cost: int
    token_reward: int
    base_game_daily_cap: int
    mission_direct_daily: int
    mission_boost_cap: int
    game_reward_mult: float
    bet_min: int
    bet_max: int
    bet_presets: tuple[int, ...]
    bet_max_payout: int
    bet_daily_net_cap: int
    ai_token_daily_buy_cap: int


TIER_ECONOMY: dict[int, TierEconomyProfile] = {
    1: TierEconomyProfile(
        tier_order=1,
        slug="starter",
        title_fa="ساده",
        upgrade_cost=0,
        token_reward=0,
        base_game_daily_cap=150,
        mission_direct_daily=60,
        mission_boost_cap=90,
        game_reward_mult=1.00,
        bet_min=5,
        bet_max=25,
        bet_presets=(5, 10, 15, 25),
        bet_max_payout=150,
        bet_daily_net_cap=150,
        ai_token_daily_buy_cap=0,
    ),
    2: TierEconomyProfile(
        tier_order=2,
        slug="active",
        title_fa="فعال",
        upgrade_cost=7000,
        token_reward=3,
        base_game_daily_cap=300,
        mission_direct_daily=100,
        mission_boost_cap=150,
        game_reward_mult=1.25,
        bet_min=5,
        bet_max=100,
        bet_presets=(10, 25, 50, 100),
        bet_max_payout=1500,
        bet_daily_net_cap=800,
        ai_token_daily_buy_cap=1,
    ),
    3: TierEconomyProfile(
        tier_order=3,
        slug="loyal",
        title_fa="وفادار",
        upgrade_cost=2700,
        token_reward=5,
        base_game_daily_cap=420,
        mission_direct_daily=140,
        mission_boost_cap=210,
        game_reward_mult=1.50,
        bet_min=5,
        bet_max=200,
        bet_presets=(25, 50, 100, 200),
        bet_max_payout=3000,
        bet_daily_net_cap=1600,
        ai_token_daily_buy_cap=2,
    ),
    4: TierEconomyProfile(
        tier_order=4,
        slug="regular",
        title_fa="مشتری ثابت",
        upgrade_cost=3600,
        token_reward=8,
        base_game_daily_cap=560,
        mission_direct_daily=180,
        mission_boost_cap=260,
        game_reward_mult=1.75,
        bet_min=5,
        bet_max=350,
        bet_presets=(25, 100, 200, 350),
        bet_max_payout=5250,
        bet_daily_net_cap=2800,
        ai_token_daily_buy_cap=3,
    ),
    5: TierEconomyProfile(
        tier_order=5,
        slug="pro",
        title_fa="حرفه‌ای",
        upgrade_cost=4800,
        token_reward=12,
        base_game_daily_cap=720,
        mission_direct_daily=220,
        mission_boost_cap=340,
        game_reward_mult=2.00,
        bet_min=5,
        bet_max=500,
        bet_presets=(50, 100, 250, 500),
        bet_max_payout=7500,
        bet_daily_net_cap=4500,
        ai_token_daily_buy_cap=4,
    ),
    6: TierEconomyProfile(
        tier_order=6,
        slug="vip",
        title_fa="ویژه",
        upgrade_cost=6000,
        token_reward=20,
        base_game_daily_cap=900,
        mission_direct_daily=280,
        mission_boost_cap=420,
        game_reward_mult=2.25,
        bet_min=5,
        bet_max=750,
        bet_presets=(50, 150, 350, 750),
        bet_max_payout=11250,
        bet_daily_net_cap=6500,
        ai_token_daily_buy_cap=6,
    ),
}

TIER_ORDER_BY_SLUG: dict[str, int] = {
    p.slug: p.tier_order for p in TIER_ECONOMY.values()
}


def get_tier_economy(tier_order: int) -> TierEconomyProfile:
    """دریافت پروفایل اقتصاد سطح (کلمپ ایمن بین L1 تا L6)."""
    order = max(1, min(6, int(tier_order)))
    return TIER_ECONOMY[order]


def tier_order_from_slug(slug: str | None) -> int:
    """تبدیل slug سطح به عدد ترتیب L1..L6 (پیش‌فرض امن L1)."""
    return TIER_ORDER_BY_SLUG.get(str(slug or "").strip().lower(), 1)


def tehran_day_key(now_utc: datetime | None = None) -> str:
    """کلید روز به وقت تهران (`YYYY-MM-DD`)."""
    dt = now_utc or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(TEHRAN_TZ).strftime("%Y-%m-%d")
