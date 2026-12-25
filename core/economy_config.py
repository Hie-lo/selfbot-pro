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
    "whisper": 350,
    "joiner": 450,
    "mute_user": 450,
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


@dataclass(frozen=True, slots=True)
class MissionSpec:
    key: str
    title_fa: str
    period: str
    target: int
    weight_pct: int = 0
    fixed_coins: int = 0


DAILY_MISSION_SPECS: tuple[MissionSpec, ...] = (
    MissionSpec(
        key="daily_checkin",
        title_fa="حضور روزانه",
        period="daily",
        target=1,
        weight_pct=20,
    ),
    MissionSpec(
        key="daily_play_2",
        title_fa="۲ دست بازی معتبر",
        period="daily",
        target=2,
        weight_pct=35,
    ),
    MissionSpec(
        key="daily_win_1",
        title_fa="۱ برد در بازی گروهی یا شرطی",
        period="daily",
        target=1,
        weight_pct=45,
    ),
)

MILESTONE_MISSION_SPECS: tuple[MissionSpec, ...] = (
    MissionSpec(
        key="ms_first_game",
        title_fa="اولین بازی کامل",
        period="once",
        target=1,
        fixed_coins=40,
    ),
    MissionSpec(
        key="ms_ten_games",
        title_fa="۱۰ دست بازی معتبر",
        period="once",
        target=10,
        fixed_coins=120,
    ),
    MissionSpec(
        key="ms_five_wins",
        title_fa="۵ برد در بازی‌ها",
        period="once",
        target=5,
        fixed_coins=150,
    ),
    MissionSpec(
        key="ms_first_shop",
        title_fa="اولین خرید از فروشگاه سکه",
        period="once",
        target=1,
        fixed_coins=80,
    ),
    MissionSpec(
        key="ms_first_reminder",
        title_fa="ثبت اولین یادآور",
        period="once",
        target=1,
        fixed_coins=60,
    ),
    MissionSpec(
        key="ms_first_referral",
        title_fa="دعوت اولین دوست",
        period="once",
        target=1,
        fixed_coins=150,
    ),
)

MISSION_SPECS_BY_KEY: dict[str, MissionSpec] = {
    spec.key: spec for spec in (*DAILY_MISSION_SPECS, *MILESTONE_MISSION_SPECS)
}

MISSION_EVENT_TARGETS: dict[str, tuple[tuple[str, str], ...]] = {
    "game_played": (
        ("daily_play_2", "daily"),
        ("ms_first_game", "once"),
        ("ms_ten_games", "once"),
    ),
    "game_won": (
        ("daily_win_1", "daily"),
        ("ms_five_wins", "once"),
    ),
    "shop_purchase": (("ms_first_shop", "once"),),
    "reminder_created": (("ms_first_reminder", "once"),),
    "referral_completed": (("ms_first_referral", "once"),),
}


def split_daily_mission_reward(
    direct_total: int,
    boost_total: int,
    mission_key: str,
) -> tuple[int, int]:
    """تقسیم دقیق جمع سکه و بوست روزانه بین ۳ ماموریت روزانه بدون خطای گرد کردن."""
    direct = max(0, int(direct_total))
    boost = max(0, int(boost_total))

    m1_c = (direct * 20) // 100
    m2_c = (direct * 35) // 100
    m3_c = direct - m1_c - m2_c

    m1_b = (boost * 20) // 100
    m2_b = (boost * 35) // 100
    m3_b = boost - m1_b - m2_b

    mapping = {
        "daily_checkin": (m1_c, m1_b),
        "daily_play_2": (m2_c, m2_b),
        "daily_win_1": (m3_c, m3_b),
    }
    if mission_key not in mapping:
        raise ValueError(f"Unknown daily mission key: {mission_key!r}")
    return mapping[mission_key]


def calc_pvp_rake_and_payout(total_pot: int, rake_percent: int) -> tuple[int, int]:
    """محاسبه‌ی قطعی کارمزد میز PvP و جایزه‌ی خالص برنده (تضمین rake + payout == pot)."""
    pot = max(0, int(total_pot))
    pct = max(0, min(50, int(rake_percent)))
    if pot <= 0 or pct <= 0:
        return (0, pot)
    rake = min(pot - 1, max(1, (pot * pct) // 100)) if pot > 1 else 0
    return (rake, pot - rake)


def get_daily_mission_reward(tier_order: int, mission_key: str) -> tuple[int, int]:
    """تقسیم دقیق پاداش روزانه و افزایش سقف بازی بین ۳ ماموریت بدون خطای گرد کردن."""
    eco = get_tier_economy(tier_order)
    return split_daily_mission_reward(
        eco.mission_direct_daily,
        eco.mission_boost_cap,
        mission_key,
    )


def get_mission_reward(tier_order: int, mission_key: str) -> tuple[int, int]:
    """دریافت `(coin_reward, cap_boost)` برای ماموریت روزانه یا دستاورد یک‌بارمصرف."""
    spec = MISSION_SPECS_BY_KEY.get(mission_key)
    if spec is None:
        raise ValueError(f"Unknown mission key: {mission_key!r}")
    if spec.period == "daily":
        return get_daily_mission_reward(tier_order, mission_key)
    return int(spec.fixed_coins), 0


def tehran_day_key(now_utc: datetime | None = None) -> str:
    """کلید روز به وقت تهران (`YYYY-MM-DD`)."""
    dt = now_utc or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(TEHRAN_TZ).strftime("%Y-%m-%d")
