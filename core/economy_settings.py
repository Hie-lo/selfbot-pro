"""
لایه‌ی تنظیمات پویای اقتصاد مبتنی بر جدول `system_settings` (Phase 19B-1).

قوانین معماری:
  • بدون هیچ تغییر اسکیما یا migration جدید در SQLite — ذخیره در `system_settings`.
  • کش سبکِ مقید به کلید `(DB_DSN/DATABASE_URL, id(_engine))` با ابطال خودکار در نوشتن/حذف DB.
  • هر ماژول مصرف‌کننده، snapshot را یک‌بار **پیش از** `_begin_immediate_session()` می‌خواند و
    درون تراکنش فقط از تابع‌های خالص همگام (`tier_economy_from_snapshot`, `effective_int`) استفاده می‌کند.
  • بدون هیچ ایمپورت چرخشی از `core.loyalty`، `core.missions` یا `bot/*`.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import logging
import math
import time

from core.economy_config import (
    AI_TOKEN_COIN_PRICE,
    MAX_DAILY_HOST_BONUSES,
    MAX_PAIRWISE_DAILY_REWARDS,
    TIER_ECONOMY,
    TierEconomyProfile,
    get_tier_economy,
)
from database import db

logger = logging.getLogger("economy_settings")

_CACHE_TTL_SECONDS = 15.0
_DIGIT_TRANS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


@dataclass(frozen=True, slots=True)
class EconomySettingSpec:
    key: str
    scope: str
    value_type: str  # "int" | "bool" | "mult_pct"
    default_value: int
    min_val: int
    max_val: int
    title_fa: str
    tier_order: int | None = None


def _build_specs() -> tuple[EconomySettingSpec, ...]:
    specs: list[EconomySettingSpec] = [
        # ── Games & Anti-Farm ──
        EconomySettingSpec(
            key="max_daily_host_bonuses",
            scope="games",
            value_type="int",
            default_value=int(MAX_DAILY_HOST_BONUSES),
            min_val=0,
            max_val=50,
            title_fa="سقف پاداش روزانه میزبانی بازی",
        ),
        EconomySettingSpec(
            key="max_pairwise_daily_rewards",
            scope="games",
            value_type="int",
            default_value=int(MAX_PAIRWISE_DAILY_REWARDS),
            min_val=1,
            max_val=50,
            title_fa="سقف پاداش روزانه با یک حریف",
        ),
        # ── Referrals & Profile Completion ──
        EconomySettingSpec(
            key="referral_enabled",
            scope="referrals",
            value_type="bool",
            default_value=1,
            min_val=0,
            max_val=1,
            title_fa="وضعیت سیستم دعوت دوستان",
        ),
        EconomySettingSpec(
            key="referral_profile_monthly_cap",
            scope="referrals",
            value_type="int",
            default_value=0,
            min_val=0,
            max_val=1000,
            title_fa="سقف ماهانه دعوت پروفایل (۰ = نامحدود)",
        ),
        EconomySettingSpec(
            key="referral_profile_referrer_bonus",
            scope="referrals",
            value_type="int",
            default_value=50,
            min_val=0,
            max_val=5000,
            title_fa="پاداش معرف هنگام تکمیل پروفایل",
        ),
        EconomySettingSpec(
            key="referral_profile_invitee_bonus",
            scope="referrals",
            value_type="int",
            default_value=50,
            min_val=0,
            max_val=5000,
            title_fa="هدیه دعوت‌شونده هنگام تکمیل پروفایل",
        ),
        EconomySettingSpec(
            key="profile_completion_bonus",
            scope="referrals",
            value_type="int",
            default_value=100,
            min_val=0,
            max_val=5000,
            title_fa="پاداش پایه تکمیل پروفایل",
        ),
        EconomySettingSpec(
            key="referral_points",
            scope="referrals",
            value_type="int",
            default_value=int(db.DEFAULT_SYSTEM_SETTINGS.get("referral_points", "300")),
            min_val=0,
            max_val=20000,
            title_fa="پاداش خرید اولین اشتراک توسط دعوت‌شده",
        ),
        # ── AI Token Shop ──
        EconomySettingSpec(
            key="ai_token_coin_price",
            scope="ai_tokens",
            value_type="int",
            default_value=int(AI_TOKEN_COIN_PRICE),
            min_val=1,
            max_val=50000,
            title_fa="قیمت خرید هر توکن هوش مصنوعی (سکه)",
        ),
        # ── Missions ──
        EconomySettingSpec(
            key="missions_enabled",
            scope="missions",
            value_type="bool",
            default_value=1,
            min_val=0,
            max_val=1,
            title_fa="وضعیت سیستم ماموریت‌ها",
        ),
        EconomySettingSpec(
            key="channel_join_reward",
            scope="missions",
            value_type="int",
            default_value=50,
            min_val=1,
            max_val=100000,
            title_fa="پاداش عضویت در کانال",
        ),
        EconomySettingSpec(
            key="channel_boost_reward",
            scope="missions",
            value_type="int",
            default_value=300,
            min_val=1,
            max_val=100000,
            title_fa="پاداش بوست کانال",
        ),
        # ── Betting ──
        EconomySettingSpec(
            key="pvp_rake_percent",
            scope="betting",
            value_type="int",
            default_value=10,
            min_val=0,
            max_val=50,
            title_fa="درصد کارمزد میزهای PvP",
        ),
        EconomySettingSpec(
            key="max_concurrent_pvp_per_user",
            scope="betting",
            value_type="int",
            default_value=2,
            min_val=1,
            max_val=10,
            title_fa="سقف میز PvP هم‌زمان",
        ),
        EconomySettingSpec(
            key="bet_game_mines_enabled",
            scope="betting",
            value_type="bool",
            default_value=1,
            min_val=0,
            max_val=1,
            title_fa="مین‌روب شرطی",
        ),
        EconomySettingSpec(
            key="bet_game_blackjack_enabled",
            scope="betting",
            value_type="bool",
            default_value=1,
            min_val=0,
            max_val=1,
            title_fa="بلک‌جک شرطی",
        ),
        EconomySettingSpec(
            key="bet_game_hilo_enabled",
            scope="betting",
            value_type="bool",
            default_value=1,
            min_val=0,
            max_val=1,
            title_fa="بالا یا پایین شرطی",
        ),
        EconomySettingSpec(
            key="bet_game_bridge_enabled",
            scope="betting",
            value_type="bool",
            default_value=1,
            min_val=0,
            max_val=1,
            title_fa="پل شیشه‌ای شرطی",
        ),
        EconomySettingSpec(
            key="bet_game_penalty_enabled",
            scope="betting",
            value_type="bool",
            default_value=1,
            min_val=0,
            max_val=1,
            title_fa="پنالتی شرطی",
        ),
        EconomySettingSpec(
            key="bet_game_roulette_enabled",
            scope="betting",
            value_type="bool",
            default_value=1,
            min_val=0,
            max_val=1,
            title_fa="رولت روسی شرطی",
        ),
        EconomySettingSpec(
            key="bet_game_dice_enabled",
            scope="betting",
            value_type="bool",
            default_value=1,
            min_val=0,
            max_val=1,
            title_fa="بازی‌های انیمیشنی",
        ),
        # ── Core Loyalty & Prompt Costs (sync with DEFAULT_SYSTEM_SETTINGS) ──
        EconomySettingSpec(
            key="points_per_month",
            scope="loyalty_core",
            value_type="int",
            default_value=int(db.DEFAULT_SYSTEM_SETTINGS.get("points_per_month", "150")),
            min_val=0,
            max_val=50000,
            title_fa="سکه وفاداری هر ماه اشتراک",
        ),
        EconomySettingSpec(
            key="streak_bonus_points",
            scope="loyalty_core",
            value_type="int",
            default_value=int(db.DEFAULT_SYSTEM_SETTINGS.get("streak_bonus_points", "75")),
            min_val=0,
            max_val=50000,
            title_fa="پاداش استریک تمدید متوالی",
        ),
        EconomySettingSpec(
            key="streak_grace_days",
            scope="loyalty_core",
            value_type="int",
            default_value=int(db.DEFAULT_SYSTEM_SETTINGS.get("streak_grace_days", "3")),
            min_val=0,
            max_val=365,
            title_fa="مهلت حفظ استریک تمدید (روز)",
        ),
        EconomySettingSpec(
            key="daily_activity_points_cap",
            scope="loyalty_core",
            value_type="int",
            default_value=int(db.DEFAULT_SYSTEM_SETTINGS.get("daily_activity_points_cap", "10")),
            min_val=0,
            max_val=5000,
            title_fa="سقف روزانه سکه فعالیت پیام",
        ),
        EconomySettingSpec(
            key="daily_activity_tokens_cap",
            scope="loyalty_core",
            value_type="int",
            default_value=int(db.DEFAULT_SYSTEM_SETTINGS.get("daily_activity_tokens_cap", "2")),
            min_val=0,
            max_val=500,
            title_fa="سقف روزانه توکن فعالیت پیام",
        ),
        EconomySettingSpec(
            key="prompt_cost_text",
            scope="loyalty_core",
            value_type="int",
            default_value=int(db.DEFAULT_SYSTEM_SETTINGS.get("prompt_cost_text", "1")),
            min_val=0,
            max_val=1000,
            title_fa="هزینه توکن پرامپت متنی",
        ),
        EconomySettingSpec(
            key="prompt_cost_image",
            scope="loyalty_core",
            value_type="int",
            default_value=int(db.DEFAULT_SYSTEM_SETTINGS.get("prompt_cost_image", "2")),
            min_val=0,
            max_val=1000,
            title_fa="هزینه توکن پرامپت تصویری",
        ),
        EconomySettingSpec(
            key="prompt_cost_voice",
            scope="loyalty_core",
            value_type="int",
            default_value=int(db.DEFAULT_SYSTEM_SETTINGS.get("prompt_cost_voice", "2")),
            min_val=0,
            max_val=1000,
            title_fa="هزینه توکن پرامپت صوتی",
        ),
        EconomySettingSpec(
            key="prompt_cost_video",
            scope="loyalty_core",
            value_type="int",
            default_value=int(db.DEFAULT_SYSTEM_SETTINGS.get("prompt_cost_video", "3")),
            min_val=0,
            max_val=1000,
            title_fa="هزینه توکن پرامپت ویدیویی",
        ),
    ]

    for n in sorted(TIER_ECONOMY):
        eco = TIER_ECONOMY[n]
        specs.extend([
            EconomySettingSpec(
                key=f"tier_l{n}_game_daily_cap",
                scope="games",
                value_type="int",
                default_value=int(eco.base_game_daily_cap),
                min_val=0,
                max_val=50000,
                title_fa=f"سقف سکه بازی روزانه سطح {n} ({eco.title_fa})",
                tier_order=n,
            ),
            EconomySettingSpec(
                key=f"tier_l{n}_game_reward_mult_pct",
                scope="games",
                value_type="mult_pct",
                default_value=int(round(eco.game_reward_mult * 100)),
                min_val=10,
                max_val=1000,
                title_fa=f"ضریب پاداش بازی سطح {n} ({eco.title_fa})",
                tier_order=n,
            ),
            EconomySettingSpec(
                key=f"tier_l{n}_ai_token_daily_cap",
                scope="ai_tokens",
                value_type="int",
                default_value=int(eco.ai_token_daily_buy_cap),
                min_val=0,
                max_val=100,
                title_fa=f"سقف خرید روزانه توکن AI سطح {n} ({eco.title_fa})",
                tier_order=n,
            ),
            EconomySettingSpec(
                key=f"tier_l{n}_mission_direct_daily",
                scope="missions",
                value_type="int",
                default_value=int(eco.mission_direct_daily),
                min_val=0,
                max_val=10000,
                title_fa=f"سکه ماموریت روزانه سطح {n} ({eco.title_fa})",
                tier_order=n,
            ),
            EconomySettingSpec(
                key=f"tier_l{n}_mission_boost_cap",
                scope="missions",
                value_type="int",
                default_value=int(eco.mission_boost_cap),
                min_val=0,
                max_val=10000,
                title_fa=f"بوست سقف بازی ماموریت روزانه سطح {n} ({eco.title_fa})",
                tier_order=n,
            ),
            EconomySettingSpec(
                key=f"tier_l{n}_bet_min",
                scope="betting",
                value_type="int",
                default_value=int(eco.bet_min),
                min_val=1,
                max_val=50000,
                title_fa=f"حداقل شرط سطح {n} ({eco.title_fa})",
                tier_order=n,
            ),
            EconomySettingSpec(
                key=f"tier_l{n}_bet_max",
                scope="betting",
                value_type="int",
                default_value=int(eco.bet_max),
                min_val=1,
                max_val=50000,
                title_fa=f"حداکثر شرط سطح {n} ({eco.title_fa})",
                tier_order=n,
            ),
            EconomySettingSpec(
                key=f"tier_l{n}_bet_max_payout",
                scope="betting",
                value_type="int",
                default_value=int(eco.bet_max_payout),
                min_val=1,
                max_val=500000,
                title_fa=f"سقف برد یک دست سطح {n} ({eco.title_fa})",
                tier_order=n,
            ),
            EconomySettingSpec(
                key=f"tier_l{n}_bet_daily_profit_cap",
                scope="betting",
                value_type="int",
                default_value=int(eco.bet_daily_net_cap),
                min_val=0,
                max_val=500000,
                title_fa=f"سقف سود خالص روزانه شرط سطح {n} ({eco.title_fa})",
                tier_order=n,
            ),
        ])
    return tuple(specs)


ECONOMY_SETTING_SPECS: tuple[EconomySettingSpec, ...] = _build_specs()
ECONOMY_SPECS_BY_KEY: dict[str, EconomySettingSpec] = {s.key: s for s in ECONOMY_SETTING_SPECS}
VALID_RESET_SCOPES: frozenset[str] = frozenset(
    {"games", "referrals", "ai_tokens", "missions", "betting", "loyalty_core", "all"}
    | {f"tier:{n}" for n in range(1, 7)}
    | {f"btier:{n}" for n in range(1, 7)}
)

_BET_GAME_ENABLED_KEYS: dict[str, str] = {
    "mines": "bet_game_mines_enabled",
    "blackjack": "bet_game_blackjack_enabled",
    "hilo": "bet_game_hilo_enabled",
    "bridge": "bet_game_bridge_enabled",
    "penalty": "bet_game_penalty_enabled",
    "roulette": "bet_game_roulette_enabled",
    "dice_slot": "bet_game_dice_enabled",
    "dice_roll": "bet_game_dice_enabled",
    "dice_basket": "bet_game_dice_enabled",
    "dice_dart": "bet_game_dice_enabled",
    "dice_bowl": "bet_game_dice_enabled",
}


def bet_game_enabled_key(game_type: str) -> str | None:
    """بازگشت کلید فعال/غیرفعال‌سازی بازی شرطی متناظر با `GAME_CODE_MAP`."""
    return _BET_GAME_ENABLED_KEYS.get(str(game_type or "").strip().lower())


def is_bet_game_enabled_in_snapshot(snapshot: dict[str, int], game_type: str) -> bool:
    """بررسی همگام فعال‌بودن بازی شرطی از روی snapshot."""
    key = bet_game_enabled_key(game_type)
    if key is None:
        return False
    return bool(int(snapshot.get(key, 1)))

_RAW_CACHE: tuple[str, int, float, dict[str, str]] | None = None


def invalidate_economy_cache() -> None:
    """پاک‌سازی فوری کش تنظیمات پویای اقتصاد."""
    global _RAW_CACHE
    _RAW_CACHE = None


db.register_economy_invalidator(invalidate_economy_cache)


def _current_cache_identity() -> tuple[str, int]:
    dsn = str(getattr(db, "DATABASE_URL", None) or getattr(db, "DB_DSN", "") or "")
    eng_id = id(getattr(db, "_engine", None))
    return dsn, eng_id


async def _load_raw_settings_cached() -> dict[str, str]:
    global _RAW_CACHE
    dsn, eng_id = _current_cache_identity()
    now_mono = time.monotonic()
    if _RAW_CACHE is not None:
        c_dsn, c_eng_id, loaded_at, c_data = _RAW_CACHE
        if c_dsn == dsn and c_eng_id == eng_id and (now_mono - loaded_at) < _CACHE_TTL_SECONDS:
            return dict(c_data)

    raw = await db.get_all_system_settings()
    _RAW_CACHE = (dsn, eng_id, time.monotonic(), dict(raw))
    return dict(raw)


def _normalize_numeric_text(text: str) -> str:
    return str(text or "").translate(_DIGIT_TRANS).replace("٫", ".").strip()


def _parse_int_literal(text: str) -> int | None:
    s = _normalize_numeric_text(text).replace("_", "").replace(",", "")
    if not s:
        return None
    if s[0] in "+-":
        if len(s) == 1 or not s[1:].isdigit():
            return None
    elif not s.isdigit():
        return None
    return int(s)


def parse_setting_value(key: str, raw: str | int | bool) -> tuple[bool, int | str]:
    """
    اعتبارسنجی و تبدیل سخت‌گیرانه مقدار تنظیم اقتصاد (ورودی برنامه‌نویسی یا متن کاربر با ارقام فارسی).
    خروجی: (True, int_value) یا (False, persian_error_message).
    """
    spec = ECONOMY_SPECS_BY_KEY.get(str(key or "").strip())
    if spec is None:
        return False, "کلید تنظیم اقتصاد نامعتبر است."

    if isinstance(raw, bool):
        if spec.value_type == "bool":
            return True, 1 if raw else 0
        return False, f"برای «{spec.title_fa}» باید عدد معتبر وارد کنید."

    if isinstance(raw, int):
        if spec.value_type == "bool":
            if raw in (0, 1):
                return True, int(raw)
            return False, "فقط مقدار ۰ (خاموش) یا ۱ (روشن) مجاز است."
        if spec.min_val <= raw <= spec.max_val:
            return True, int(raw)
        return False, f"مقدار «{spec.title_fa}» باید بین {spec.min_val:,} تا {spec.max_val:,} باشد."

    if not isinstance(raw, str):
        return False, "فرمت ورودی نامعتبر است."

    norm = _normalize_numeric_text(raw)
    if not norm:
        return False, "لطفاً یک مقدار معتبر وارد کنید."

    if spec.value_type == "bool":
        low = norm.lower()
        if low in ("1", "true", "on", "yes", "روشن", "فعال"):
            return True, 1
        if low in ("0", "false", "off", "no", "خاموش", "غیرفعال"):
            return True, 0
        return False, "فقط «روشن / ۱» یا «خاموش / ۰» مجاز است."

    if spec.value_type == "mult_pct":
        cleaned = norm.replace(" ", "")
        if cleaned.endswith("%") or cleaned.endswith("٪"):
            pct_str = cleaned[:-1]
            pct_val = _parse_int_literal(pct_str)
            if pct_val is None:
                return False, "درصد ضریب را به‌صورت عدد صحیح بین 10% تا 1000% وارد کنید (مثلاً 125%)."
            if not (spec.min_val <= pct_val <= spec.max_val):
                return False, "درصد ضریب باید بین 10% تا 1000% باشد."
            return True, pct_val

        mult_str = cleaned
        if mult_str.lower().endswith(("x", "×")):
            mult_str = mult_str[:-1]
        if not mult_str or any(ch not in "+-0123456789." for ch in mult_str):
            return False, "ضریب را به‌صورت 1.25 یا با درصد 125% وارد کنید."
        try:
            fval = float(mult_str)
        except ValueError:
            return False, "ضریب را به‌صورت 1.25 یا با درصد 125% وارد کنید."
        if not math.isfinite(fval):
            return False, "ضریب عددی نامعتبر است."
        if not (0.1 <= fval <= 10.0):
            return False, "ضریب را به‌صورت 1.25 (بین 0.1 تا 10.0) یا با درصد 125% وارد کنید."
        pct = int(round(fval * 100))
        pct = max(spec.min_val, min(spec.max_val, pct))
        return True, pct

    # Standard bounded integer
    iv = _parse_int_literal(norm)
    if iv is None:
        return False, f"برای «{spec.title_fa}» یک عدد صحیح معتبر وارد کنید."
    if not (spec.min_val <= iv <= spec.max_val):
        return False, f"مقدار «{spec.title_fa}» باید بین {spec.min_val:,} تا {spec.max_val:,} باشد."
    return True, iv


def _parse_stored_db_int(spec: EconomySettingSpec, raw_val: str | None) -> int | None:
    if raw_val is None:
        return None
    s = _normalize_numeric_text(str(raw_val))
    iv = _parse_int_literal(s)
    if iv is None:
        logger.warning(f"Ignoring non-integer DB setting {spec.key}={raw_val!r}; using fallback.")
        return None
    if not (spec.min_val <= iv <= spec.max_val):
        logger.warning(
            f"Ignoring out-of-range DB setting {spec.key}={iv} (expected {spec.min_val}..{spec.max_val})."
        )
        return None
    return iv


async def get_economy_state() -> tuple[dict[str, int], dict[str, int]]:
    """
    بارگذاری یک‌جای وضعیت کامل تنظیمات اقتصاد از کش:
      • effective: تمام کلیدهای شناخته‌شده با مقدار واقعی یا پیش‌فرض
      • overrides: فقط کلیدهایی که در `system_settings` ذخیره معتبر دارند
    """
    raw = await _load_raw_settings_cached()
    effective: dict[str, int] = {}
    overrides: dict[str, int] = {}
    for spec in ECONOMY_SETTING_SPECS:
        parsed = _parse_stored_db_int(spec, raw.get(spec.key))
        if parsed is not None:
            effective[spec.key] = parsed
            overrides[spec.key] = parsed
        else:
            effective[spec.key] = int(spec.default_value)
    return effective, overrides


async def get_economy_snapshot() -> dict[str, int]:
    """دریافت نقشه کامل مقادیر موثر تنظیمات اقتصاد."""
    effective, _ = await get_economy_state()
    return effective


async def get_raw_system_setting_cached(key: str, default: str = "") -> str:
    """خواندن رشته‌ی یک تنظیم غیر-عددی (مثل promo_channel_id) با استفاده از کش هم‌گام موتور DB."""
    raw = await _load_raw_settings_cached()
    val = raw.get(str(key))
    return str(val) if val is not None else str(default)


async def get_setting_int(key: str) -> int:
    """خواندن مقدار صحیح موثر یک کلید تنظیم اقتصاد."""
    spec = ECONOMY_SPECS_BY_KEY.get(key)
    if spec is None:
        raise ValueError(f"Unknown economy setting key: {key!r}")
    snap = await get_economy_snapshot()
    return int(snap.get(key, spec.default_value))


async def get_setting_bool(key: str) -> bool:
    """خواندن مقدار بولی موثر یک کلید تنظیم اقتصاد."""
    return bool(await get_setting_int(key))


def tier_economy_from_snapshot(snapshot: dict[str, int], tier_order: int) -> TierEconomyProfile:
    """
    سازنده خالص همگام `TierEconomyProfile` از روی snapshot (بدون هیچ query درون تراکنش).
    """
    base = get_tier_economy(tier_order)
    n = base.tier_order
    mult_pct = int(snapshot.get(f"tier_l{n}_game_reward_mult_pct", int(round(base.game_reward_mult * 100))))
    return replace(
        base,
        base_game_daily_cap=int(snapshot.get(f"tier_l{n}_game_daily_cap", base.base_game_daily_cap)),
        game_reward_mult=mult_pct / 100.0,
        ai_token_daily_buy_cap=int(snapshot.get(f"tier_l{n}_ai_token_daily_cap", base.ai_token_daily_buy_cap)),
        mission_direct_daily=int(snapshot.get(f"tier_l{n}_mission_direct_daily", base.mission_direct_daily)),
        mission_boost_cap=int(snapshot.get(f"tier_l{n}_mission_boost_cap", base.mission_boost_cap)),
    )


async def get_live_tier_economy(tier_order: int) -> TierEconomyProfile:
    """دریافت پروفایل پویای یک سطح (L1..L6) بر اساس تنظیمات جاری."""
    snap = await get_economy_snapshot()
    return tier_economy_from_snapshot(snap, tier_order)


def effective_int(overrides: dict[str, int], key: str, module_fallback: int) -> int:
    """
    اگر کلید صراحتاً در `system_settings` ذخیره شده باشد مقدار آن را برمی‌گرداند،
    در غیر این صورت مقدار پیش‌فرض ماژول (برای حفظ سازگاری با monkeypatch تست‌ها).
    """
    if key in overrides:
        return int(overrides[key])
    return int(module_fallback)


async def set_economy_setting(key: str, raw_or_int: str | int | bool) -> dict:
    """اعتبارسنجی و ذخیره یک تنظیم اقتصاد در `system_settings` همراه با ابطال فوری کش."""
    ok, parsed = parse_setting_value(key, raw_or_int)
    if not ok:
        return {"ok": False, "error": str(parsed), "key": key}
    val = int(parsed)
    spec = ECONOMY_SPECS_BY_KEY.get(key)
    if spec is not None and spec.scope == "betting" and spec.tier_order is not None:
        n = spec.tier_order
        snap = await get_economy_snapshot()
        eco = get_tier_economy(n)
        cur_min = int(snap.get(f"tier_l{n}_bet_min", eco.bet_min))
        cur_max = int(snap.get(f"tier_l{n}_bet_max", eco.bet_max))
        cur_max_payout = int(snap.get(f"tier_l{n}_bet_max_payout", eco.bet_max_payout))
        if key == f"tier_l{n}_bet_min" and val > cur_max:
            return {
                "ok": False,
                "key": key,
                "error": f"حداقل شرط نمی‌تواند از حداکثر شرط فعلی ({cur_max:,}) بیشتر باشد؛ ابتدا حداکثر شرط را افزایش دهید.",
            }
        if key == f"tier_l{n}_bet_max":
            if val < cur_min:
                return {
                    "ok": False,
                    "key": key,
                    "error": f"حداکثر شرط نمی‌تواند از حداقل شرط فعلی ({cur_min:,}) کمتر باشد؛ ابتدا حداقل شرط را کاهش دهید.",
                }
            if val > cur_max_payout:
                return {
                    "ok": False,
                    "key": key,
                    "error": f"حداکثر شرط نمی‌تواند از سقف برد یک دست ({cur_max_payout:,}) بیشتر باشد؛ ابتدا سقف برد را افزایش دهید.",
                }
        if key == f"tier_l{n}_bet_max_payout" and val < cur_max:
            return {
                "ok": False,
                "key": key,
                "error": f"سقف برد یک دست نمی‌تواند از حداکثر شرط فعلی ({cur_max:,}) کمتر باشد.",
            }
    await db.set_system_setting(key, str(val))
    invalidate_economy_cache()
    return {"ok": True, "key": key, "value": val}


async def toggle_economy_setting(key: str) -> dict:
    """تغییر وضعیت یک کلید بولی (`referral_enabled`, `missions_enabled`)."""
    spec = ECONOMY_SPECS_BY_KEY.get(key)
    if spec is None or spec.value_type != "bool":
        return {"ok": False, "error": "این کلید از نوع کلید دوحالته نیست.", "key": key}
    cur = await get_setting_bool(key)
    new_val = 0 if cur else 1
    await db.set_system_setting(key, str(new_val))
    invalidate_economy_cache()
    return {"ok": True, "key": key, "value": new_val, "enabled": bool(new_val)}


async def reset_economy_key(key: str) -> dict:
    """بازگردانی یک کلید به مقدار پیش‌فرض کارخانه."""
    spec = ECONOMY_SPECS_BY_KEY.get(key)
    if spec is None:
        return {"ok": False, "error": "کلید تنظیم اقتصاد نامعتبر است.", "key": key}
    if key in db.DEFAULT_SYSTEM_SETTINGS:
        default_str = db.DEFAULT_SYSTEM_SETTINGS[key]
        await db.set_system_setting(key, default_str)
        restored = int(default_str)
    else:
        await db.delete_system_settings([key])
        restored = int(spec.default_value)
    invalidate_economy_cache()
    return {"ok": True, "key": key, "value": restored}


def _keys_for_scope(scope: str) -> list[str] | None:
    sc = str(scope or "").strip().lower()
    if sc not in VALID_RESET_SCOPES:
        return None
    if sc == "all":
        return [s.key for s in ECONOMY_SETTING_SPECS]
    if sc.startswith("btier:"):
        t_ord = int(sc.split(":", 1)[1])
        return [s.key for s in ECONOMY_SETTING_SPECS if s.scope == "betting" and s.tier_order == t_ord]
    if sc.startswith("tier:"):
        t_ord = int(sc.split(":", 1)[1])
        return [s.key for s in ECONOMY_SETTING_SPECS if s.tier_order == t_ord]
    return [s.key for s in ECONOMY_SETTING_SPECS if s.scope == sc]


async def reset_economy_scope(scope: str) -> dict:
    """
    بازگردانی دسته‌ای یا کامل تنظیمات اقتصاد به پیش‌فرض کارخانه:
      • scopes: games, referrals, ai_tokens, missions, betting, loyalty_core, tier:1..tier:6, all
      • هرگز به سکه کاربران، اشتراک‌ها، قفل قابلیت‌ها یا سطوح وفاداری دست نمی‌زند.
    """
    target_keys = _keys_for_scope(scope)
    if target_keys is None:
        return {"ok": False, "error": "invalid_scope", "scope": scope}

    default_keys = [k for k in target_keys if k in db.DEFAULT_SYSTEM_SETTINGS]
    override_keys = [k for k in target_keys if k not in db.DEFAULT_SYSTEM_SETTINGS]

    for k in default_keys:
        await db.set_system_setting(k, db.DEFAULT_SYSTEM_SETTINGS[k])
    if override_keys:
        await db.delete_system_settings(override_keys)

    invalidate_economy_cache()
    return {"ok": True, "scope": scope.strip().lower(), "reset_keys": target_keys}
