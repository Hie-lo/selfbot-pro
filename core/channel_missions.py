"""
موتور ماموریت‌های عضویت و بوست کانال رسمی (Phase 31):
  • پیکربندی پویا (`promo_channel_id`, `channel_join_reward`, `channel_boost_reward`)
  • اعتبارسنجی دقیق شناسه/لینک کانال و ساخت امن URL (بدون `Button_url_invalid`)
  • بررسی خودکار از طریق Bot API (`get_chat_member`, `get_user_chat_boosts`)
  • ثبت اتمیک یک‌باره (`UNIQUE(user_id, mission_key)`) + واریز سکه با حفاظت در برابر اسپم کلیک
"""

from __future__ import annotations

import logging
import re

from sqlalchemy import select, text as sa_text
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from telegram.error import TelegramError

from core.economy_settings import (
    get_economy_snapshot,
    get_raw_system_setting_cached,
    invalidate_economy_cache,
)
from database import db
from database.models import ChannelMissionClaim, User, utcnow

logger = logging.getLogger("channel_missions")

PROMO_CHANNEL_KEY = "promo_channel_id"
CHANNEL_JOIN_KEY = "channel_join"
CHANNEL_BOOST_KEY = "channel_boost"
DEFAULT_JOIN_REWARD = 50
DEFAULT_BOOST_REWARD = 300

_TRANSIENT_VERIFY_ERROR = (
    "⚠️ بررسی عضویت/بوست موقتاً ممکن نیست. لطفاً کمی بعد دوباره تلاش کنید."
)
_DIGIT_TRANS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
_NUMERIC_CHANNEL_RE = re.compile(r"^-100\d{5,20}$")
_TG_URL_PREFIX_RE = re.compile(r"^(?:https?://)?(?:t|telegram)\.me/(.+)$", re.IGNORECASE)


def normalize_promo_channel_input(raw: str) -> tuple[bool, str]:
    """
    نرمال‌سازی و اعتبارسنجی آیدی/لینک کانال تبلیغاتی:
      • `@username`, `https://t.me/username`, `http://t.me/username`, `t.me/username` -> `@username`
      • شناسه عددی `-100<digits>` -> `-100<digits>`
      • رد مقادیر خالی، لینک خصوصی `+...` یا رشته‌های نامعتبر
    """
    s = str(raw or "").strip().rstrip("/")
    if not s or any(ch.isspace() for ch in s):
        return (
            False,
            "آیدی یا لینک کانال نامعتبر است. نمونه مجاز: @ChannelName یا t.me/ChannelName یا -1001234567890",
        )

    digits_norm = s.translate(_DIGIT_TRANS)
    if _NUMERIC_CHANNEL_RE.fullmatch(digits_norm):
        return True, digits_norm

    url_match = _TG_URL_PREFIX_RE.match(s)
    if url_match:
        tail = url_match.group(1).strip().rstrip("/")
        if any(ch in tail for ch in ("/", "?", "#", "+", "@")):
            return (
                False,
                "فقط آیدی عمومی کانال (@username یا t.me/username) یا شناسه عددی -100... مجاز است.",
            )
        if _USERNAME_RE.fullmatch(tail):
            return True, f"@{tail}"
        return (
            False,
            "نام کاربری کانال در لینک نامعتبر است (۴ تا ۳۲ کاراکتر انگلیسی، شروع با حرف).",
        )

    if s.startswith("@"):
        uname = s[1:]
        if _USERNAME_RE.fullmatch(uname):
            return True, f"@{uname}"
        return (
            False,
            "آیدی کانال نامعتبر است (۴ تا ۳۲ کاراکتر انگلیسی/عدد/_ و شروع با حرف).",
        )

    return (
        False,
        "فرمت کانال نامعتبر است. از @username، لینک t.me/username یا شناسه عددی -100... استفاده کنید.",
    )


def api_chat_id_for_channel(channel_id: str | int) -> int | str:
    """تبدیل شناسه کانال برای فراخوانی Bot API (`int` برای `-100...` و `@username` برای متنی)."""
    if isinstance(channel_id, int) and not isinstance(channel_id, bool):
        return channel_id
    s = str(channel_id or "").strip()
    if _NUMERIC_CHANNEL_RE.fullmatch(s):
        return int(s)
    return s


def build_promo_channel_urls(channel_id: str) -> tuple[str | None, str | None]:
    """
    ساخت امن لینک عضویت و لینک بوست کانال:
      • `@username` -> (`https://t.me/username`, `https://t.me/boost/username`)
      • `-100<digits>` -> (`None`, `https://t.me/boost?c=<digits>`) — هرگز لینک نامعتبر `-100` نمی‌سازد.
    """
    ch = str(channel_id or "").strip()
    if not ch:
        return None, None
    if ch.startswith("@"):
        uname = ch[1:].strip()
        if _USERNAME_RE.fullmatch(uname):
            return f"https://t.me/{uname}", f"https://t.me/boost/{uname}"
        return None, None
    if _NUMERIC_CHANNEL_RE.fullmatch(ch):
        digits = ch[4:]
        return None, f"https://t.me/boost?c={digits}"
    return None, None


async def get_promo_channel_id() -> str:
    """خواندن آیدی نرمال‌سازی‌شده کانال ماموریت از کش تنظیمات (رشته خالی = غیرفعال)."""
    raw = (await get_raw_system_setting_cached(PROMO_CHANNEL_KEY, "")).strip()
    if not raw:
        return ""
    ok, norm = normalize_promo_channel_input(raw)
    return norm if ok else ""


async def set_promo_channel_id(raw: str) -> dict:
    """اعتبارسنجی و ذخیره آیدی کانال ماموریت در `system_settings` با ابطال فوری کش."""
    ok, norm_or_err = normalize_promo_channel_input(str(raw or "").strip())
    if not ok:
        return {"ok": False, "error": norm_or_err}
    await db.set_system_setting(PROMO_CHANNEL_KEY, norm_or_err)
    invalidate_economy_cache()
    return {"ok": True, "channel_id": norm_or_err}


async def clear_promo_channel_id() -> None:
    """حذف و غیرفعال‌سازی یک‌کلیکی کانال ماموریت."""
    await db.set_system_setting(PROMO_CHANNEL_KEY, "")
    invalidate_economy_cache()


async def get_channel_rewards() -> tuple[int, int]:
    """دریافت پاداش‌های زنده `(channel_join_reward, channel_boost_reward)`."""
    snap = await get_economy_snapshot()
    return (
        int(snap.get("channel_join_reward", DEFAULT_JOIN_REWARD)),
        int(snap.get("channel_boost_reward", DEFAULT_BOOST_REWARD)),
    )


async def get_user_channel_claims_by_uid(uid: int) -> set[str]:
    """خواندن کلید ماموریت‌های کانال دریافت‌شده برای `User.id`."""
    async with db.get_session_factory()() as s:
        res = await s.execute(
            select(ChannelMissionClaim.mission_key).where(
                ChannelMissionClaim.user_id == int(uid)
            )
        )
        return {str(k) for k in res.scalars().all()}


async def get_user_channel_mission_state(telegram_id: int) -> dict:
    """دریافت وضعیت یکپارچه ماموریت‌های کانال برای `/start` و رندر منو."""
    snap = await get_economy_snapshot()
    missions_enabled = bool(snap.get("missions_enabled", 1))
    channel_id = await get_promo_channel_id()
    join_url, boost_url = build_promo_channel_urls(channel_id)
    join_reward = int(snap.get("channel_join_reward", DEFAULT_JOIN_REWARD))
    boost_reward = int(snap.get("channel_boost_reward", DEFAULT_BOOST_REWARD))

    join_claimed = False
    boost_claimed = False
    async with db.get_session_factory()() as s:
        u_row = (
            await s.execute(
                select(User.id, User.is_banned).where(User.telegram_id == int(telegram_id))
            )
        ).first()
        if u_row is None or bool(u_row[1]):
            return {
                "ok": False,
                "missions_enabled": missions_enabled,
                "channel_id": channel_id,
                "join_url": join_url,
                "boost_url": boost_url,
                "join_reward": join_reward,
                "boost_reward": boost_reward,
                "join_claimed": False,
                "boost_claimed": False,
            }
        uid = int(u_row[0])
        claims = set(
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
        join_claimed = CHANNEL_JOIN_KEY in claims
        boost_claimed = CHANNEL_BOOST_KEY in claims

    return {
        "ok": True,
        "missions_enabled": missions_enabled,
        "channel_id": channel_id,
        "join_url": join_url,
        "boost_url": boost_url,
        "join_reward": join_reward,
        "boost_reward": boost_reward,
        "join_claimed": join_claimed,
        "boost_claimed": boost_claimed,
    }


async def verify_channel_membership(
    bot,
    channel_id: str | int,
    user_id: int,
) -> tuple[bool, str | None]:
    """بررسی عضویت فعال کاربر در کانال از طریق `bot.get_chat_member`."""
    if bot is None or not str(channel_id or "").strip():
        return False, _TRANSIENT_VERIFY_ERROR
    try:
        member = await bot.get_chat_member(
            api_chat_id_for_channel(channel_id),
            int(user_id),
        )
    except TelegramError as exc:
        logger.warning(f"get_chat_member failed for ch={channel_id!r} user={user_id}: {exc}")
        return False, _TRANSIENT_VERIFY_ERROR
    except Exception as exc:
        logger.warning(f"get_chat_member unexpected error: {exc}")
        return False, _TRANSIENT_VERIFY_ERROR

    status = str(getattr(member, "status", "") or "").lower()
    if status in ("member", "administrator", "creator"):
        return True, None
    if status == "restricted" and bool(getattr(member, "is_member", False)):
        return True, None
    return False, None


async def verify_channel_boost(
    bot,
    channel_id: str | int,
    user_id: int,
) -> tuple[bool, str | None]:
    """بررسی بوست فعال کاربر برای کانال از طریق `bot.get_user_chat_boosts`."""
    if bot is None or not str(channel_id or "").strip():
        return False, _TRANSIENT_VERIFY_ERROR
    try:
        res = await bot.get_user_chat_boosts(
            api_chat_id_for_channel(channel_id),
            int(user_id),
        )
    except TelegramError as exc:
        logger.warning(f"get_user_chat_boosts failed for ch={channel_id!r} user={user_id}: {exc}")
        return False, _TRANSIENT_VERIFY_ERROR
    except Exception as exc:
        logger.warning(f"get_user_chat_boosts unexpected error: {exc}")
        return False, _TRANSIENT_VERIFY_ERROR

    boosts = getattr(res, "boosts", None)
    return bool(boosts), None


async def claim_channel_mission(
    bot,
    telegram_id: int,
    mission_key: str,
) -> dict:
    """
    بررسی خودکار و ثبت اتمیک یک‌باره جایزه عضویت یا بوست کانال:
      • `INSERT OR IGNORE` (بررسی `rowcount == 1`) + واریز سکه داخل یک تراکنش `BEGIN IMMEDIATE`.
      • در صورت خطای اعتبار یا تراکنش، هر دو به صورت کامل rollback می‌شوند.
    """
    mkey = str(mission_key or "").strip()
    if mkey not in (CHANNEL_JOIN_KEY, CHANNEL_BOOST_KEY):
        return {"ok": False, "error": "invalid_mission"}

    snap = await get_economy_snapshot()
    if not bool(snap.get("missions_enabled", 1)):
        return {"ok": False, "error": "missions_disabled"}

    channel_id = await get_promo_channel_id()
    if not channel_id:
        return {"ok": False, "error": "channel_not_configured"}

    reward = int(
        snap.get("channel_join_reward", DEFAULT_JOIN_REWARD)
        if mkey == CHANNEL_JOIN_KEY
        else snap.get("channel_boost_reward", DEFAULT_BOOST_REWARD)
    )
    tg_id = int(telegram_id)

    async with db.get_session_factory()() as s:
        u_row = (
            await s.execute(
                select(User.id, User.is_banned).where(User.telegram_id == tg_id)
            )
        ).first()
        if u_row is None:
            return {"ok": False, "error": "user_not_found"}
        if bool(u_row[1]):
            return {"ok": False, "error": "user_banned"}
        uid = int(u_row[0])
        existing_id = await s.scalar(
            select(ChannelMissionClaim.id).where(
                ChannelMissionClaim.user_id == uid,
                ChannelMissionClaim.mission_key == mkey,
            )
        )
        if existing_id is not None:
            return {"ok": False, "error": "already_claimed", "mission_key": mkey}

    if mkey == CHANNEL_JOIN_KEY:
        verified, err_msg = await verify_channel_membership(bot, channel_id, tg_id)
    else:
        verified, err_msg = await verify_channel_boost(bot, channel_id, tg_id)

    if err_msg is not None:
        return {"ok": False, "error": "api_error", "message": err_msg, "mission_key": mkey}
    if not verified:
        return {"ok": False, "error": "not_verified", "mission_key": mkey}

    now_dt = utcnow()
    async with db._begin_immediate_session() as s:
        u_tx = (
            await s.execute(
                select(User.id, User.is_banned).where(User.telegram_id == tg_id)
            )
        ).first()
        if u_tx is None:
            return {"ok": False, "error": "user_not_found"}
        if bool(u_tx[1]):
            return {"ok": False, "error": "user_banned"}
        tx_uid = int(u_tx[0])

        res_ins = await s.execute(
            sqlite_insert(ChannelMissionClaim)
            .values(
                user_id=tx_uid,
                mission_key=mkey,
                channel_id=channel_id,
                coins_awarded=reward,
                claimed_at_utc=now_dt,
            )
            .on_conflict_do_nothing(index_elements=["user_id", "mission_key"])
        )
        if (res_ins.rowcount or 0) != 1:
            return {"ok": False, "error": "already_claimed", "mission_key": mkey}

        res_bal = await s.execute(
            sa_text(
                "UPDATE users SET "
                "loyalty_points = COALESCE(loyalty_points, 0) + :coins "
                "WHERE id = :uid RETURNING loyalty_points"
            ),
            {"coins": reward, "uid": tx_uid},
        )
        bal_row = res_bal.first()
        if bal_row is None:
            raise RuntimeError(f"User {tx_uid} missing during channel mission payout")
        new_balance = int(bal_row[0])

    return {
        "ok": True,
        "mission_key": mkey,
        "channel_id": channel_id,
        "coins_awarded": reward,
        "new_balance": new_balance,
    }
