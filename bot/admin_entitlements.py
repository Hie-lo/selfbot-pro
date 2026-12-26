"""
پنل ادمین ساختاریافته‌ی سطوح وفاداری، کلید همگانی قابلیت‌ها، قوانین اقتصاد توکن،
دسترسی ۳ حالته‌ی هر کاربر و تایید درخواست‌های ارتقای سطح (Phase 2).
"""

from __future__ import annotations

import html
import logging
import re

from telegram import InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from bot.subscription import is_admin
from bot.texts import t
from bot.ui_theme import styled_button
from config import ADMIN_TELEGRAM_ID
from core import economy_settings, entitlements, loyalty
from core.betting_engine import bet_policy_from_snapshot
from core.economy_config import TIER_ECONOMY
from core.economy_settings import ECONOMY_SPECS_BY_KEY, ECONOMY_SETTING_SPECS, EconomySettingSpec
from core.error_messages import safe_user_error_text
from core.feature_registry import get_feature, list_controllable_features
from database import db

logger = logging.getLogger("bot.admin_entitlements")

PER_PAGE = 8
MAX_RULE_OR_DELTA = 1_000_000
_ADMIN_ONLY_FEATURE_KEYS: frozenset[str] = frozenset({"emoji_id"})

_PERSIAN_DIGIT_TRANS = str.maketrans(
    "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩−–",
    "01234567890123456789--",
)
_STRIP_NUM_CHARS_RE = re.compile(r"[,٬_\s\u200c\u200f]+")
_UNSIGNED_RE = re.compile(r"^\d+$")
_SIGNED_RE = re.compile(r"^[+-]?\d+$")

_RULE_LABELS: tuple[tuple[str, str], ...] = (
    ("points_per_month", "📅 سکه هر ماه اشتراک"),
    ("streak_bonus_points", "🔥 پاداش تمدید به‌موقع"),
    ("streak_grace_days", "⏳ مهلت ارفاق تمدید (روز)"),
    ("referral_points", "🤝 سکه معرفی کاربر"),
    ("daily_activity_points_cap", "🛡 سقف روزانه سکه فعالیت"),
    ("daily_activity_tokens_cap", "🎟 سقف روزانه توکن فعالیت"),
    ("prompt_cost_text", "💬 هزینه پرامپت متن"),
    ("prompt_cost_image", "🖼 هزینه پرامپت عکس"),
    ("prompt_cost_voice", "🎙 هزینه پرامپت ویس"),
    ("prompt_cost_video", "🎬 هزینه پرامپت ویدیو"),
)
_RULE_LABEL_MAP: dict[str, str] = dict(_RULE_LABELS)
_FA_ORDINAL_DIGITS = {1: "۱", 2: "۲", 3: "۳", 4: "۴", 5: "۵", 6: "۶"}

_ECON_SCOPE_META: dict[str, dict[str, str]] = {
    "games": {
        "title": "🎮 بازی‌ها و ضدفارم",
        "reset_btn": "♻️ بازگردانی پیش‌فرض بازی‌ها",
    },
    "referrals": {
        "title": "🤝 رفرال و پروفایل",
        "reset_btn": "♻️ بازگردانی پیش‌فرض رفرال",
    },
    "ai_tokens": {
        "title": "🪙 فروشگاه و توکن هوش مصنوعی",
        "reset_btn": "♻️ بازگردانی پیش‌فرض توکن",
    },
    "missions": {
        "title": "🎯 ماموریت‌ها و دستاوردها",
        "reset_btn": "♻️ بازگردانی پیش‌فرض ماموریت‌ها",
    },
    "betting": {
        "title": "🎲 شرط‌بندی گروهی",
        "reset_btn": "♻️ بازگردانی پیش‌فرض شرط‌بندی",
    },
    "loyalty_core": {
        "title": "⚙️ وفاداری و هزینه پرامپت",
        "reset_btn": "♻️ بازگردانی پیش‌فرض وفاداری",
    },
}


def format_mult_pct(pct: int) -> str:
    """نمایش تمیز ضریب امتیازی (مثلاً 100 -> 1x و 125 -> 1.25x)."""
    return f"{int(pct) / 100:.2f}".rstrip("0").rstrip(".") + "x"


def _format_setting_value_display(spec: EconomySettingSpec, val: int) -> str:
    if spec.value_type == "bool":
        return "🟢 روشن" if int(val) else "🔴 خاموش"
    if spec.value_type == "mult_pct":
        return format_mult_pct(int(val))
    if spec.key == "referral_profile_monthly_cap" and int(val) == 0:
        return "نامحدود (۰)"
    if spec.key == "pvp_rake_percent":
        return f"{int(val)}٪"
    return f"{int(val):,}"


def _is_admin_update(update: Update) -> bool:
    u = update.effective_user
    return bool(u and is_admin(u.id))


def _clamp_page(page: int, total_items: int, per_page: int = PER_PAGE) -> tuple[int, int]:
    max_page = max(0, (max(0, total_items) - 1) // per_page)
    return max(0, min(page, max_page)), max_page


def _parse_int(raw: str) -> int | None:
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def parse_admin_int_input(
    raw_text: str,
    *,
    allow_signed: bool = False,
    max_abs: int = MAX_RULE_OR_DELTA,
    reject_zero: bool = False,
) -> int:
    """نرمال‌سازی اعداد فارسی/عربی و اعتبارسنجی بازه."""
    norm = (raw_text or "").translate(_PERSIAN_DIGIT_TRANS)
    norm = _STRIP_NUM_CHARS_RE.sub("", norm.strip())
    if not norm:
        raise ValueError("لطفاً یک عدد معتبر وارد کنید.")
    pattern = _SIGNED_RE if allow_signed else _UNSIGNED_RE
    if not pattern.match(norm):
        if allow_signed:
            raise ValueError("فرمت نامعتبر! یک عدد صحیح (مثلاً +20 یا -10) بفرستید.")
        raise ValueError("فرمت نامعتبر! یک عدد صحیح غیرمنفی بفرستید.")
    val = int(norm)
    if not allow_signed and val < 0:
        raise ValueError("مقدار نمی‌تواند منفی باشد.")
    if reject_zero and val == 0:
        raise ValueError("مقدار تغییر نمی‌تواند صفر باشد.")
    if abs(val) > max_abs:
        raise ValueError(f"مقدار نباید بیشتر از {max_abs:,} باشد.")
    return val


async def _safe_edit(query, text: str, reply_markup: InlineKeyboardMarkup) -> None:
    try:
        await query.edit_message_text(
            text,
            parse_mode="HTML",
            reply_markup=reply_markup,
        )
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            raise


# ═══════════════════════════════════
# پیام تبریک و اطلاع‌رسانی ادمین
# ═══════════════════════════════════


def format_congratulation_message(
    tier_title_fa: str,
    newly_unlocked: list[str],
    tokens_awarded: int,
) -> str:
    """متن پیام تبریک HTML برای ارتقای سطح کاربر."""
    safe_title = html.escape(tier_title_fa)
    lines = [f"🎉 <b>تبریک! به سطح «{safe_title}» ارتقا یافتید.</b>"]

    if newly_unlocked:
        lines.append("")
        lines.append("🔓 <b>قابلیت‌های جدید بازشده برای شما:</b>")
        for key in newly_unlocked:
            meta = get_feature(key)
            label = meta.title_fa if meta else key
            lines.append(f"• {html.escape(label)}")

    if int(tokens_awarded or 0) > 0:
        lines.append("")
        lines.append(
            f"🪙 +{int(tokens_awarded)} توکن ویژه هدیه گرفتید! این توکن‌ها بعداً در قابلیت‌های ویژه به کارتان می‌آیند."
        )
    return "\n".join(lines)


async def notify_admins_upgrade_request(bot, req_info: dict) -> bool:
    """ارسال هشدار درخواست ارتقای سطح به ادمین با دکمه‌های تایید/رد فوری."""
    if not ADMIN_TELEGRAM_ID or bot is None:
        return False
    req_id = req_info.get("id")
    uid = req_info.get("user_id")
    if req_id is None:
        return False

    tg_id = req_info.get("telegram_id")
    first_name = req_info.get("first_name")
    username = req_info.get("username")
    if (tg_id is None or first_name is None) and uid is not None:
        u = await db.get_user_by_id(int(uid))
        if u:
            tg_id = u.get("telegram_id")
            first_name = u.get("first_name") or ""
            username = u.get("username") or ""

    tiers_map = {tier["slug"]: tier["title_fa"] for tier in await db.list_tiers()}
    from_slug = str(req_info.get("from_tier") or "starter")
    to_slug = str(req_info.get("to_tier") or "")
    from_title = html.escape(str(tiers_map.get(from_slug, from_slug)))
    to_title = html.escape(str(tiers_map.get(to_slug, to_slug)))

    disp = html.escape((first_name or "بدون نام").strip())
    uname_part = f" (@{html.escape(username)})" if username else ""
    pts = int(req_info.get("points_snapshot") or 0)
    act_pts = int(req_info.get("activity_points_snapshot") or 0)

    text = (
        f"🔔 <b>درخواست ارتقای سطح جدید</b>\n\n"
        f"👤 کاربر: <b>{disp}</b>{uname_part}\n"
        f"🔖 آیدی عددی: <code>{tg_id or uid}</code>\n"
        f"🏅 مسیر ارتقا: <b>{from_title}</b> ⬅️ <b>{to_title}</b>\n"
        f"🪙 کل سکه: <b>{pts:,}</b> (فعالیت: <b>{act_pts:,}</b>)"
    )
    kb = InlineKeyboardMarkup([
        [
            styled_button("✅ تایید ارتقا", callback_data=f"ae:upga:{req_id}:n", style="success"),
            styled_button("❌ رد فعلی", callback_data=f"ae:upgr:{req_id}:n", style="danger"),
        ]
    ])
    try:
        await bot.send_message(
            chat_id=ADMIN_TELEGRAM_ID,
            text=text,
            parse_mode="HTML",
            reply_markup=kb,
        )
        return True
    except Exception as e:
        logger.warning(f"notify_admins_upgrade_request failed: {e}")
        return False


async def _send_congratulation_dm(
    bot,
    telegram_id: int | None,
    tier_title_fa: str,
    newly_unlocked: list[str],
    tokens_awarded: int,
) -> bool:
    if not bot or not telegram_id:
        return False
    msg = format_congratulation_message(tier_title_fa, newly_unlocked, tokens_awarded)
    try:
        await bot.send_message(chat_id=int(telegram_id), text=msg, parse_mode="HTML")
        return True
    except Exception as e:
        logger.warning(f"Send congratulation DM to {telegram_id} failed: {e}")
        return False


async def on_subscription_granted(
    bot,
    user_id: int,
    days: int,
    previous_expiry_ts,
    previous_plan: str | None = None,
) -> dict | None:
    """هوک مشترک اعطای امتیاز وفاداری و پاداش دعوت هنگام تایید/تمدید اشتراک (فقط >= 25 روز)."""
    if int(days or 0) < 25:
        return None
    months = max(1, round(int(days) / 30))
    res = await loyalty.award_subscription_loyalty(
        int(user_id),
        months,
        previous_expiry_ts=previous_expiry_ts,
        previous_plan=previous_plan,
    )
    upg = res.get("upgrade_result")
    if upg and upg.get("status") == "pending":
        try:
            await notify_admins_upgrade_request(bot, upg["request"])
        except Exception as exc:
            logger.warning(f"notify_admins_upgrade_request failed: {exc}")
    elif upg and upg.get("status") == "auto_approved":
        try:
            u = await db.get_user_by_id(int(user_id))
            tiers_map = {tier["slug"]: tier["title_fa"] for tier in await db.list_tiers()}
            to_title = str(tiers_map.get(upg["to_tier"], upg["to_tier"]))
            if u:
                await _send_congratulation_dm(
                    bot,
                    u.get("telegram_id"),
                    to_title,
                    upg.get("newly_unlocked") or [],
                    int(upg.get("tokens_awarded") or 0),
                )
        except Exception as exc:
            logger.warning(f"invitee auto_approved DM failed: {exc}")

    ref_res: dict | None = None
    try:
        ref_res = await loyalty.award_referral_loyalty(int(user_id))
    except Exception as exc:
        logger.warning(f"award_referral_loyalty failed: {exc}")

    if ref_res and ref_res.get("referrer_telegram_id") and bot is not None:
        try:
            await bot.send_message(
                chat_id=int(ref_res["referrer_telegram_id"]),
                text=(
                    "🤝 <b>پاداش دعوت موفق!</b>\n\n"
                    "کاربری که با لینک شما عضو شده بود اولین اشتراک خود را فعال کرد و "
                    f"<b>+{int(ref_res['points_awarded']):,}</b> سکه دریافت کردید.\n"
                    f"🪙 موجودی فعلی سکه شما: <b>{int(ref_res['new_points']):,}</b>"
                ),
                parse_mode="HTML",
            )
        except Exception as exc:
            logger.warning(
                f"Referrer congratulation DM to {ref_res.get('referrer_telegram_id')} failed: {exc}"
            )

    res["referral_result"] = ref_res
    return res


# ═══════════════════════════════════
# سازنده‌های کیبورد و متن (Builders)
# ═══════════════════════════════════


async def build_ae_home() -> tuple[str, InlineKeyboardMarkup]:
    pending_cnt = len(await loyalty.list_pending_upgrade_requests())
    tiers = await db.list_tiers()
    text = (
        "👑 <b>مدیریت سطوح، دسترسی‌ها و اقتصاد توکن</b>\n\n"
        f"🏅 تعداد سطوح فعال: <b>{len(tiers)}</b>\n"
        f"📩 درخواست‌های ارتقای در انتظار: <b>{pending_cnt}</b>\n\n"
        "بخش مورد نظر را انتخاب کنید:"
    )
    kb = InlineKeyboardMarkup([
        [styled_button("🌐 کلید همگانی قابلیت‌ها", callback_data="ae:gf:0", style="primary")],
        [styled_button(f"🏅 مدیریت سطوح وفاداری ({len(tiers)} سطح)", callback_data="ae:tiers", style="primary")],
        [styled_button("⚙️ قوانین سکه و تعرفه توکن", callback_data="ae:econ", style="primary")],
        [styled_button(
            f"📩 درخواست‌های ارتقای سطح ({pending_cnt})",
            callback_data="ae:upg:0",
            style="primary" if pending_cnt else None,
        )],
        [styled_button("🔙 بازگشت به پنل ادمین", callback_data="admin")],
    ])
    return text, kb


async def build_global_flags_view(page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    del page
    features = list_controllable_features()
    flags = await db.list_global_feature_flags_full()

    off_count = sum(1 for f in features if not bool((flags.get(f.key) or {}).get("enabled", True)))
    locked_count = sum(1 for f in features if bool((flags.get(f.key) or {}).get("is_point_locked", False)))
    text = (
        "🌐 <b>کلید همگانی و قفل سکه‌ای قابلیت‌ها</b>\n\n"
        "• دکمه‌ی اول: روشن/خاموش همگانی قابلیت (برای همه جز ادمین)\n"
        "• دکمه‌ی 🔓/🔒: قفل سکه‌ای قابلیت برای خرید در «فروشگاه سکه»\n"
        "• دکمه‌ی 🪙: ویرایش قیمت سکه‌ای (حداقل ۱ سکه)\n\n"
        f"📊 خاموش همگانی: <b>{off_count}</b> از <b>{len(features)}</b>  |  "
        f"🔒 قفل سکه‌ای: <b>{locked_count}</b>"
    )
    rows: list[list] = []
    for feat in features:
        info = flags.get(feat.key) or {}
        is_on = bool(info.get("enabled", True))
        is_locked = bool(info.get("is_point_locked", False))
        cost = int(info.get("unlock_point_cost") or 0)

        label = f"{'🟢' if is_on else '🔴'} {feat.title_fa}"
        row = [
            styled_button(
                label,
                callback_data=f"ae:gft:{feat.key}:0",
                style="success" if is_on else "danger",
            )
        ]
        if feat.key not in _ADMIN_ONLY_FEATURE_KEYS:
            if is_locked:
                row.append(styled_button("🔒", callback_data=f"ae:pl:{feat.key}", style="danger"))
                row.append(styled_button(f"⚡ {cost:,}", callback_data=f"ae:pc:{feat.key}", style="primary"))
            else:
                row.append(styled_button("🔓", callback_data=f"ae:pl:{feat.key}"))
        rows.append(row)

    rows.append([styled_button("🔙 بازگشت", callback_data="ae:home")])
    return text, InlineKeyboardMarkup(rows)


async def build_tiers_list_view() -> tuple[str, InlineKeyboardMarkup]:
    tiers = await db.list_tiers()
    lines = ["🏅 <b>مدیریت سطوح وفاداری</b>\n"]
    rows: list[list] = []
    for tier in tiers:
        title = html.escape(str(tier["title_fa"]))
        lines.append(
            f"{tier['sort_order']}. <b>{title}</b> — حداقل <b>{tier['min_points']:,}</b> سکه · "
            f"🪙 {tier['token_reward']}"
        )
        rows.append([
            styled_button(
                f"{tier['sort_order']}. {tier['title_fa']} ({tier['min_points']}⚡ | {tier['token_reward']}🪙)",
                callback_data=f"ae:t:{tier['slug']}",
                style="primary",
            )
        ])
    rows.append([styled_button("🔙 بازگشت", callback_data="ae:home")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def build_tier_detail_view(slug: str) -> tuple[str, InlineKeyboardMarkup] | None:
    tier = await db.get_tier(slug)
    if not tier:
        return None
    controllable = list_controllable_features()
    feats = tier.get("features") or {}
    enabled_cnt = sum(1 for f in controllable if feats.get(f.key))
    appr = bool(tier.get("requires_admin_approval", True))
    appr_txt = "بله (نیازمند تایید ادمین)" if appr else "خیر (ارتقای خودکار)"
    t_ord = int(tier["sort_order"])

    lines = [
        f"🏅 <b>سطح «{html.escape(str(tier['title_fa']))}»</b> (<code>{html.escape(slug)}</code>)\n",
        f"🔢 ترتیب: <b>{t_ord}</b>",
        f"🪙 حداقل سکه: <b>{int(tier['min_points']):,}</b>",
        f"🎟 جایزه‌ی ارتقا: <b>{int(tier['token_reward']):,} توکن</b>",
        f"🛡 تایید ادمین: <b>{appr_txt}</b>",
        f"🎛 قابلیت‌های فعال: <b>{enabled_cnt} از {len(controllable)}</b>",
    ]
    rows: list[list] = [
        [styled_button("🎛 قابلیت‌های این سطح", callback_data=f"ae:tf:{slug}:0", style="primary")],
        [
            styled_button("🪙 ویرایش حداقل سکه", callback_data=f"ae:te:{slug}:minp"),
            styled_button("🎟 ویرایش جایزه توکن", callback_data=f"ae:te:{slug}:tok"),
        ],
        [
            styled_button(
                f"🛡 تایید ادمین: {'🟢 بله' if appr else '⚪ خودکار'}",
                callback_data=f"ae:te:{slug}:appr",
                style="success" if appr else None,
            ),
        ],
    ]
    if 1 <= t_ord <= 6:
        snap, _ = await economy_settings.get_economy_state()
        eco = economy_settings.tier_economy_from_snapshot(snap, t_ord)
        b_pol = bet_policy_from_snapshot(snap, t_ord)
        mult_pct = int(round(eco.game_reward_mult * 100))
        lines.extend([
            "",
            "📊 <b>تنظیمات اکونومی این سطح:</b>",
            f"• 🎮 سقف روزانه بازی: <b>{eco.base_game_daily_cap:,}</b> (ضریب: <b>{format_mult_pct(mult_pct)}</b>)",
            f"• 🪙 سقف خرید توکن روزانه: <b>{eco.ai_token_daily_buy_cap:,}</b>",
            f"• 🎯 ماموریت روزانه: <b>{eco.mission_direct_daily:,}</b> سکه + <b>{eco.mission_boost_cap:,}</b> بوست",
            f"• 🎲 شرط‌بندی: <b>{b_pol.min_bet:,}</b> تا <b>{b_pol.max_bet:,}</b> | برد <b>{b_pol.max_payout_per_game:,}</b> | سود روزانه <b>{b_pol.daily_net_profit_cap:,}</b>",
        ])
        rows.append([
            styled_button(
                "♻️ بازگردانی تنظیمات اکونومی این سطح",
                callback_data=f"ae:rst:tier:{t_ord}",
                style="danger",
            )
        ])
    rows.append([styled_button("🔙 بازگشت به سطوح", callback_data="ae:tiers")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def build_tier_features_view(slug: str, page: int = 0) -> tuple[str, InlineKeyboardMarkup] | None:
    tier = await db.get_tier(slug)
    if not tier:
        return None
    features = list_controllable_features()
    feats = tier.get("features") or {}
    page, max_page = _clamp_page(page, len(features))
    chunk = features[page * PER_PAGE : (page + 1) * PER_PAGE]
    enabled_cnt = sum(1 for f in features if feats.get(f.key))

    text = (
        f"🎛 <b>قابلیت‌های سطح «{html.escape(str(tier['title_fa']))}»</b>\n\n"
        f"فعال: <b>{enabled_cnt} از {len(features)}</b> — صفحه {page + 1}/{max_page + 1}"
    )
    rows: list[list] = []
    for feat in chunk:
        is_on = bool(feats.get(feat.key))
        rows.append([
            styled_button(
                f"{'🟢' if is_on else '⚪'} {feat.title_fa}",
                callback_data=f"ae:tft:{slug}:{feat.key}:{page}",
                style="success" if is_on else None,
            )
        ])

    nav = []
    if page > 0:
        nav.append(styled_button("◀️ قبلی", callback_data=f"ae:tf:{slug}:{page - 1}"))
    if page < max_page:
        nav.append(styled_button("بعدی ▶️", callback_data=f"ae:tf:{slug}:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([styled_button("🔙 بازگشت به سطح", callback_data=f"ae:t:{slug}")])
    return text, InlineKeyboardMarkup(rows)


def _is_customized(spec: EconomySettingSpec, val: int) -> bool:
    return int(val) != int(spec.default_value)


def _line_for_spec(spec: EconomySettingSpec, val: int) -> str:
    tag = " • <i>(سفارشی)</i>" if _is_customized(spec, val) else ""
    return f"• {html.escape(spec.title_fa)}: <b>{html.escape(_format_setting_value_display(spec, val))}</b>{tag}"


async def build_econ_view() -> tuple[str, InlineKeyboardMarkup]:
    snap, _ = await economy_settings.get_economy_state()
    customized_cnt = sum(1 for spec in ECONOMY_SETTING_SPECS if _is_customized(spec, snap[spec.key]))
    ref_state = "🟢 روشن" if snap["referral_enabled"] else "🔴 خاموش"
    mis_state = "🟢 روشن" if snap["missions_enabled"] else "🔴 خاموش"
    lines = [
        "⚙️ <b>تنظیمات و قوانین سکه و اقتصاد Xp</b>\n",
        f"🤝 سیستم دعوت: <b>{ref_state}</b>  |  🎯 ماموریت‌ها: <b>{mis_state}</b>",
        f"🪙 قیمت توکن هوش مصنوعی: <b>{snap['ai_token_coin_price']:,}</b> سکه  |  🎲 کارمزد شرط‌بندی: <b>{snap['pvp_rake_percent']}٪</b>",
        f"🎛 تنظیمات سفارشی فعال: <b>{customized_cnt:,} مورد</b> از {len(ECONOMY_SETTING_SPECS):,}\n",
        "بخش مورد نظر را برای مشاهده یا ویرایش انتخاب کنید:",
    ]
    kb = InlineKeyboardMarkup([
        [
            styled_button("🎮 بازی‌ها و ضدفارم", callback_data="ae:es:games", style="primary"),
            styled_button("🤝 رفرال و پروفایل", callback_data="ae:es:referrals", style="primary"),
        ],
        [
            styled_button("🪙 فروشگاه و توکن", callback_data="ae:es:ai_tokens", style="primary"),
            styled_button("🎯 ماموریت‌ها", callback_data="ae:es:missions", style="primary"),
        ],
        [
            styled_button("🎲 شرط‌بندی گروهی", callback_data="ae:es:betting", style="primary"),
            styled_button("⚙️ وفاداری و پرامپت", callback_data="ae:es:loyalty_core", style="primary"),
        ],
        [styled_button("♻️ ریست کل تنظیمات اکونومی", callback_data="ae:rst:all:ec", style="danger")],
        [styled_button("🔙 بازگشت", callback_data="ae:home")],
    ])
    return "\n".join(lines), kb


async def build_econ_scope_view(scope: str) -> tuple[str, InlineKeyboardMarkup] | None:
    sc = str(scope or "").strip().lower()
    meta = _ECON_SCOPE_META.get(sc)
    if meta is None:
        return None
    snap, _ = await economy_settings.get_economy_state()
    lines = [f"<b>{html.escape(meta['title'])}</b>\n"]
    rows: list[list] = []

    if sc == "games":
        for k in ("max_daily_host_bonuses", "max_pairwise_daily_rewards"):
            lines.append(_line_for_spec(ECONOMY_SPECS_BY_KEY[k], snap[k]))
        rows.append([
            styled_button(f"🏠 سقف میزبانی: {snap['max_daily_host_bonuses']:,}", callback_data="ae:ec:max_daily_host_bonuses"),
            styled_button(f"🛡 ضدفارم حریف: {snap['max_pairwise_daily_rewards']:,}", callback_data="ae:ec:max_pairwise_daily_rewards"),
        ])
        lines.append("\n<b>— سقف و ضریب سکه بازی سطوح —</b>")
        for n in range(1, 7):
            k_cap = f"tier_l{n}_game_daily_cap"
            k_mult = f"tier_l{n}_game_reward_mult_pct"
            fn = _FA_ORDINAL_DIGITS[n]
            t_title = TIER_ECONOMY[n].title_fa
            cap_v = snap[k_cap]
            mult_v = snap[k_mult]
            lines.append(
                f"• سطح {fn} ({html.escape(t_title)}): سقف <b>{cap_v:,}</b> · ضریب <b>{format_mult_pct(mult_v)}</b>"
                + (" • <i>(سفارشی)</i>" if _is_customized(ECONOMY_SPECS_BY_KEY[k_cap], cap_v) or _is_customized(ECONOMY_SPECS_BY_KEY[k_mult], mult_v) else "")
            )
            rows.append([
                styled_button(f"🎮 سقف سطح {fn}: {cap_v:,}", callback_data=f"ae:ec:{k_cap}"),
                styled_button(f"📈 ضریب سطح {fn}: {format_mult_pct(mult_v)}", callback_data=f"ae:ec:{k_mult}"),
            ])

    elif sc == "referrals":
        ref_on = bool(snap["referral_enabled"])
        for k in (
            "referral_enabled",
            "referral_profile_monthly_cap",
            "profile_completion_bonus",
            "referral_profile_referrer_bonus",
            "referral_profile_invitee_bonus",
            "referral_points",
        ):
            lines.append(_line_for_spec(ECONOMY_SPECS_BY_KEY[k], snap[k]))
        cap_lbl = "نامحدود" if snap["referral_profile_monthly_cap"] == 0 else f"{snap['referral_profile_monthly_cap']:,}"
        rows.append([
            styled_button(
                f"{'✅ سیستم دعوت: روشن' if ref_on else '🔴 سیستم دعوت: خاموش'}",
                callback_data="ae:etog:referral_enabled",
                style="success" if ref_on else "danger",
            )
        ])
        rows.append([
            styled_button(f"📊 سقف ماهانه: {cap_lbl}", callback_data="ae:ec:referral_profile_monthly_cap"),
            styled_button(f"🪪 تکمیل پروفایل: {snap['profile_completion_bonus']:,}", callback_data="ae:ec:profile_completion_bonus"),
        ])
        rows.append([
            styled_button(f"🎁 پاداش معرف: {snap['referral_profile_referrer_bonus']:,}", callback_data="ae:ec:referral_profile_referrer_bonus"),
            styled_button(f"🎁 پاداش مهمان: {snap['referral_profile_invitee_bonus']:,}", callback_data="ae:ec:referral_profile_invitee_bonus"),
        ])
        rows.append([
            styled_button(f"💎 پاداش خرید اشتراک: {snap['referral_points']:,}", callback_data="ae:ec:referral_points"),
        ])

    elif sc == "ai_tokens":
        lines.append(_line_for_spec(ECONOMY_SPECS_BY_KEY["ai_token_coin_price"], snap["ai_token_coin_price"]))
        rows.append([
            styled_button(f"🪙 قیمت هر توکن: {snap['ai_token_coin_price']:,} سکه", callback_data="ae:ec:ai_token_coin_price", style="primary"),
        ])
        lines.append("\n<b>— سقف خرید روزانه توکن به تفکیک سطح —</b>")
        pair: list = []
        for n in range(1, 7):
            k = f"tier_l{n}_ai_token_daily_cap"
            fn = _FA_ORDINAL_DIGITS[n]
            lines.append(_line_for_spec(ECONOMY_SPECS_BY_KEY[k], snap[k]))
            pair.append(styled_button(f"📦 سقف سطح {fn}: {snap[k]:,}", callback_data=f"ae:ec:{k}"))
            if len(pair) == 2:
                rows.append(pair)
                pair = []
        if pair:
            rows.append(pair)

    elif sc == "missions":
        mis_on = bool(snap["missions_enabled"])
        lines.append(_line_for_spec(ECONOMY_SPECS_BY_KEY["missions_enabled"], snap["missions_enabled"]))
        rows.append([
            styled_button(
                f"{'✅ ماموریت‌ها: روشن' if mis_on else '🔴 ماموریت‌ها: خاموش'}",
                callback_data="ae:etog:missions_enabled",
                style="success" if mis_on else "danger",
            )
        ])
        join_r = snap["channel_join_reward"]
        boost_r = snap["channel_boost_reward"]
        lines.append(_line_for_spec(ECONOMY_SPECS_BY_KEY["channel_join_reward"], join_r))
        lines.append(_line_for_spec(ECONOMY_SPECS_BY_KEY["channel_boost_reward"], boost_r))
        rows.append([
            styled_button(f"🎁 عضویت کانال: {join_r:,}", callback_data="ae:ec:channel_join_reward"),
            styled_button(f"🚀 بوست کانال: {boost_r:,}", callback_data="ae:ec:channel_boost_reward"),
        ])
        rows.append([
            styled_button("📢 تنظیم کانال ماموریت", callback_data="admin_promo_channel", style="primary"),
        ])
        lines.append("\n<b>— پاداش و بوست روزانه ماموریت سطوح —</b>")
        for n in range(1, 7):
            k_dir = f"tier_l{n}_mission_direct_daily"
            k_bst = f"tier_l{n}_mission_boost_cap"
            fn = _FA_ORDINAL_DIGITS[n]
            t_title = TIER_ECONOMY[n].title_fa
            d_v = snap[k_dir]
            b_v = snap[k_bst]
            lines.append(
                f"• سطح {fn} ({html.escape(t_title)}): سکه <b>{d_v:,}</b> · بوست سقف <b>{b_v:,}</b>"
                + (" • <i>(سفارشی)</i>" if _is_customized(ECONOMY_SPECS_BY_KEY[k_dir], d_v) or _is_customized(ECONOMY_SPECS_BY_KEY[k_bst], b_v) else "")
            )
            rows.append([
                styled_button(f"🪙 سکه سطح {fn}: {d_v:,}", callback_data=f"ae:ec:{k_dir}"),
                styled_button(f"🚀 بوست سطح {fn}: {b_v:,}", callback_data=f"ae:ec:{k_bst}"),
            ])

    elif sc == "betting":
        rake = snap["pvp_rake_percent"]
        max_pvp = snap["max_concurrent_pvp_per_user"]
        game_toggles = (
            ("bet_game_mines_enabled", "مین‌روب"),
            ("bet_game_blackjack_enabled", "بلک‌جک"),
            ("bet_game_hilo_enabled", "بالا/پایین"),
            ("bet_game_bridge_enabled", "پل شیشه‌ای"),
            ("bet_game_penalty_enabled", "پنالتی"),
            ("bet_game_roulette_enabled", "رولت روسی"),
            ("bet_game_dice_enabled", "بازی‌های انیمیشنی"),
        )
        on_cnt = sum(1 for gk, _ in game_toggles if snap[gk])
        lines.append(f"🔥 کارمزد میزهای PvP: <b>{rake}٪</b> (سهم برنده: <b>{100 - rake}٪</b>)")
        lines.append(f"🪑 سقف میز PvP هم‌زمان: <b>{max_pvp:,}</b> میز")
        lines.append(f"🎮 وضعیت بازی‌ها: <b>{on_cnt} از {len(game_toggles)} مورد فعال</b>")
        lines.append("\n<b>— محدودیت شرط‌بندی سطوح —</b>")
        for n in range(1, 7):
            fn = _FA_ORDINAL_DIGITS[n]
            b_pol = bet_policy_from_snapshot(snap, n)
            lines.append(
                f"• سطح {fn}: شرط <b>{b_pol.min_bet:,}</b> تا <b>{b_pol.max_bet:,}</b>"
                f" | برد <b>{b_pol.max_payout_per_game:,}</b> | سود روزانه <b>{b_pol.daily_net_profit_cap:,}</b>"
            )

        rows.append([
            styled_button(f"🔥 کارمزد PvP: {rake}٪", callback_data="ae:ec:pvp_rake_percent", style="primary"),
            styled_button(f"🪑 سقف میز PvP: {max_pvp:,}", callback_data="ae:ec:max_concurrent_pvp_per_user", style="primary"),
        ])
        for i in range(0, len(game_toggles), 2):
            pair_btns = []
            for gk, glbl in game_toggles[i : i + 2]:
                is_on = bool(snap[gk])
                pair_btns.append(
                    styled_button(
                        f"{'✅' if is_on else '🔴'} {glbl}",
                        callback_data=f"ae:etog:{gk}",
                        style="success" if is_on else "danger",
                    )
                )
            rows.append(pair_btns)
        for i in range(1, 7, 2):
            rows.append([
                styled_button(f"🎯 شرط‌بندی سطح {_FA_ORDINAL_DIGITS[i]}", callback_data=f"ae:bt:{i}"),
                styled_button(f"🎯 شرط‌بندی سطح {_FA_ORDINAL_DIGITS[i + 1]}", callback_data=f"ae:bt:{i + 1}"),
            ])

    elif sc == "loyalty_core":
        loy_btns = [
            ("points_per_month", "📅 ماهانه اشتراک"),
            ("streak_bonus_points", "🔥 پاداش استریک"),
            ("streak_grace_days", "⏳ مهلت استریک"),
            ("daily_activity_points_cap", "🛡 سکه فعالیت"),
            ("daily_activity_tokens_cap", "🎟 توکن فعالیت"),
            ("prompt_cost_text", "💬 پرامپت متن"),
            ("prompt_cost_image", "🖼 پرامپت عکس"),
            ("prompt_cost_voice", "🎙 پرامپت ویس"),
            ("prompt_cost_video", "🎬 پرامپت ویدیو"),
        ]
        row: list = []
        for idx, (k, short_lbl) in enumerate(loy_btns):
            if idx == 5:
                lines.append("\n<b>— هزینه توکن پرامپت هوشمند —</b>")
            lines.append(_line_for_spec(ECONOMY_SPECS_BY_KEY[k], snap[k]))
            row.append(styled_button(f"{short_lbl}: {snap[k]:,}", callback_data=f"ae:ec:{k}"))
            if len(row) == 2:
                rows.append(row)
                row = []
        if row:
            rows.append(row)

    rows.append([styled_button(meta["reset_btn"], callback_data=f"ae:rst:{sc}", style="danger")])
    rows.append([styled_button("🔙 بازگشت", callback_data="ae:econ")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def build_bet_tier_view(tier_order: int) -> tuple[str, InlineKeyboardMarkup] | None:
    """نمای اختصاصی تنظیمات شرط‌بندی یک سطح (`ae:bt:<1..6>`)."""
    try:
        n = int(tier_order)
    except (TypeError, ValueError):
        return None
    if not (1 <= n <= 6):
        return None
    eco = TIER_ECONOMY[n]
    fn = _FA_ORDINAL_DIGITS[n]
    snap, _ = await economy_settings.get_economy_state()
    b_pol = bet_policy_from_snapshot(snap, n)
    presets_txt = "، ".join(f"{p:,}" for p in b_pol.presets)

    text = (
        f"🎯 <b>تنظیمات شرط‌بندی سطح {fn} ({html.escape(eco.title_fa)})</b>\n\n"
        f"⬇️ حداقل شرط: <b>{b_pol.min_bet:,} سکه</b>\n"
        f"⬆️ حداکثر شرط: <b>{b_pol.max_bet:,} سکه</b>\n"
        f"🏆 سقف برد یک دست: <b>{b_pol.max_payout_per_game:,} سکه</b>\n"
        f"📈 سقف سود خالص روزانه: <b>{b_pol.daily_net_profit_cap:,} سکه</b>\n"
        f"🪙 دکمه‌های شرط سریع: <code>{presets_txt}</code>"
    )
    kb = InlineKeyboardMarkup([
        [
            styled_button(f"⬇️ حداقل شرط: {b_pol.min_bet:,}", callback_data=f"ae:ec:tier_l{n}_bet_min"),
            styled_button(f"⬆️ حداکثر شرط: {b_pol.max_bet:,}", callback_data=f"ae:ec:tier_l{n}_bet_max"),
        ],
        [
            styled_button(f"🏆 سقف برد: {b_pol.max_payout_per_game:,}", callback_data=f"ae:ec:tier_l{n}_bet_max_payout"),
            styled_button(f"📈 سود روزانه: {b_pol.daily_net_profit_cap:,}", callback_data=f"ae:ec:tier_l{n}_bet_daily_profit_cap"),
        ],
        [styled_button("♻️ بازگردانی پیش‌فرض شرط‌بندی این سطح", callback_data=f"ae:rst:btier:{n}", style="danger")],
        [styled_button("🔙 بازگشت به شرط‌بندی", callback_data="ae:es:betting")],
    ])
    return text, kb


async def _resolve_reset_target(target: str) -> tuple[str, str, str, int, str] | None:
    """بازگشت `(scope, back_cb, title_fa, key_count, safety_note)` برای اهداف مجاز ریست."""
    t_str = str(target or "").strip().lower()
    if t_str in _ECON_SCOPE_META:
        cnt = sum(1 for s in ECONOMY_SETTING_SPECS if s.scope == t_str)
        return (
            t_str,
            f"ae:es:{t_str}",
            _ECON_SCOPE_META[t_str]["title"],
            cnt,
            "فقط تنظیمات همین بخش به مقدار پیش‌فرض کارخانه برمی‌گردد.",
        )
    if t_str.startswith("btier:"):
        part_n = t_str.split(":", 1)[1]
        if not part_n.isdigit():
            return None
        n = int(part_n)
        if not (1 <= n <= 6):
            return None
        fn = _FA_ORDINAL_DIGITS[n]
        return (
            f"btier:{n}",
            f"ae:bt:{n}",
            f"تنظیمات شرط‌بندی سطح {fn} ({TIER_ECONOMY[n].title_fa})",
            4,
            "فقط ۴ تنظیم شرط‌بندی این سطح بازگردانی می‌شوند؛ سایر قوانین اقتصاد و دارایی کاربران تغییری نمی‌کند.",
        )
    if t_str.startswith("tier:"):
        part_n = t_str.split(":", 1)[1]
        if not part_n.isdigit():
            return None
        n = int(part_n)
        if not (1 <= n <= 6):
            return None
        tiers = await db.list_tiers()
        slug = next((str(tr["slug"]) for tr in tiers if int(tr["sort_order"]) == n), TIER_ECONOMY[n].slug)
        t_title = next((str(tr["title_fa"]) for tr in tiers if int(tr["sort_order"]) == n), TIER_ECONOMY[n].title_fa)
        back_cb = f"ae:t:{slug}" if any(str(tr["slug"]) == slug for tr in tiers) else "ae:tiers"
        tier_key_cnt = sum(1 for s in ECONOMY_SETTING_SPECS if s.tier_order == n)
        return (
            f"tier:{n}",
            back_cb,
            f"تنظیمات اکونومی سطح «{t_title}»",
            tier_key_cnt,
            f"فقط {tier_key_cnt} تنظیم اکونومی این سطح بازگردانی می‌شوند؛ حداقل امتیاز سطح، جایزه توکن و دسترسی قابلیت‌ها تغییری نمی‌کند.",
        )
    if t_str in ("all:adm", "all:ec"):
        back_cb = "admin" if t_str == "all:adm" else "ae:econ"
        return (
            "all",
            back_cb,
            "کل تنظیمات اکونومی ربات",
            len(ECONOMY_SETTING_SPECS),
            "شامل بخش‌های بازی‌ها، رفرال، توکن هوشمند، ماموریت‌ها، شرط‌بندی و وفاداری/پرامپت است.\n"
            "🛡 دارایی سکه، اشتراک‌ها، حداقل امتیاز سطوح، قفل قابلیت‌ها و وضعیت مسدودی کاربران تغییری نمی‌کند.",
        )
    return None


async def build_econ_reset_confirm_view(
    target: str,
) -> tuple[str, InlineKeyboardMarkup, str, str] | None:
    resolved = await _resolve_reset_target(target)
    if resolved is None:
        return None
    scope, back_cb, title_fa, key_cnt, safety_note = resolved
    text = (
        "⚠️ <b>تایید بازگردانی به پیش‌فرض</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"📂 محدوده: <b>{html.escape(title_fa)}</b>\n"
        f"🔢 تعداد تنظیمات متاثر: <b>{key_cnt:,} مورد</b>\n\n"
        f"{html.escape(safety_note)}\n\n"
        "آیا از بازگردانی مطمئن هستید؟"
    )
    kb = InlineKeyboardMarkup([
        [
            styled_button("✅ بله، بازگردانی کن", callback_data=f"ae:rstc:{target}", style="danger"),
            styled_button("❌ انصراف", callback_data=back_cb),
        ]
    ])
    return text, kb, scope, back_cb


def _build_econ_edit_prompt(
    spec: EconomySettingSpec,
    cur_val: int,
    return_cb: str | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    cur_disp = _format_setting_value_display(spec, cur_val)
    def_disp = _format_setting_value_display(spec, spec.default_value)
    if spec.value_type == "mult_pct":
        hint = "ضریب را به‌صورت اعشاری (مثلاً <code>1.25</code>) یا درصد (<code>125%</code>) بفرستید — بازه 0.1 تا 10 برابر"
    elif spec.key == "referral_profile_monthly_cap":
        hint = f"عدد صحیح بین {spec.min_val:,} تا {spec.max_val:,} (عدد ۰ یعنی نامحدود)"
    elif spec.value_type == "bool":
        hint = "یکی از مقادیر «روشن / ۱» یا «خاموش / ۰» را بفرستید"
    else:
        hint = f"عدد صحیح بین {spec.min_val:,} تا {spec.max_val:,}"
    cancel_cb = return_cb or (
        f"ae:bt:{spec.tier_order}"
        if spec.scope == "betting" and spec.tier_order is not None
        else f"ae:es:{spec.scope}"
    )
    text = (
        f"⚙️ مقدار جدید برای «<b>{html.escape(spec.title_fa)}</b>» را بفرستید:\n"
        f"• مقدار فعلی: <b>{html.escape(cur_disp)}</b>\n"
        f"• پیش‌فرض کارخانه: <b>{html.escape(def_disp)}</b>\n"
        f"• راهنمای ورودی: {hint}\n\n"
        "برای انصراف «<code>لغو</code>» بفرستید یا دکمه‌ی زیر را بزنید."
    )
    kb = InlineKeyboardMarkup([
        [styled_button("❌ انصراف", callback_data=cancel_cb, style="danger")]
    ])
    return text, kb


async def build_upgrades_list_view(page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    reqs = await loyalty.list_pending_upgrade_requests()
    tiers_map = {tier["slug"]: tier["title_fa"] for tier in await db.list_tiers()}

    if not reqs:
        return (
            "📩 <b>درخواست‌های ارتقای سطح</b>\n\n📭 درخواستی در انتظار بررسی نیست.",
            InlineKeyboardMarkup([[styled_button("🔙 بازگشت", callback_data="ae:home")]]),
        )

    page, max_page = _clamp_page(page, len(reqs), per_page=5)
    chunk = reqs[page * 5 : (page + 1) * 5]
    lines = [
        f"📩 <b>درخواست‌های ارتقای سطح ({len(reqs)} در انتظار)</b> — صفحه {page + 1}/{max_page + 1}\n"
    ]
    rows: list[list] = []
    for r in chunk:
        rid = r["id"]
        name = html.escape((r.get("first_name") or "بدون نام").strip())
        uname = f" @{html.escape(r['username'])}" if r.get("username") else ""
        from_t = html.escape(str(tiers_map.get(r["from_tier"], r["from_tier"])))
        to_t = html.escape(str(tiers_map.get(r["to_tier"], r["to_tier"])))
        lines.append(
            f"• <b>#{rid}</b> — <b>{name}</b>{uname} (<code>{r['telegram_id']}</code>)\n"
            f"  🏅 {from_t} ⬅️ <b>{to_t}</b> | ⚡ {r['points_snapshot']:,} (فعالیت: {r['activity_points_snapshot']:,})"
        )
        rows.append([
            styled_button(f"✅ تایید #{rid}", callback_data=f"ae:upga:{rid}:l:{page}", style="success"),
            styled_button(f"❌ رد #{rid}", callback_data=f"ae:upgr:{rid}:l:{page}", style="danger"),
        ])

    nav = []
    if page > 0:
        nav.append(styled_button("◀️ قبلی", callback_data=f"ae:upg:{page - 1}"))
    if page < max_page:
        nav.append(styled_button("بعدی ▶️", callback_data=f"ae:upg:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([styled_button("🔙 بازگشت", callback_data="ae:home")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def build_user_hub_view(uid: int) -> tuple[str, InlineKeyboardMarkup] | None:
    user = await db.get_user_by_id(uid)
    if not user:
        return None
    summary = await loyalty.get_user_profile_summary(uid)
    overrides = await db.get_user_feature_overrides(uid)
    name = html.escape((user.get("first_name") or "بدون نام").strip())
    uname = f" (@{html.escape(user['username'])})" if user.get("username") else ""
    tier_title = html.escape(str(summary["tier"]["title_fa"]))

    text = (
        f"👑 <b>سطح و قابلیت‌های کاربر: {name}</b>{uname}\n\n"
        f"🏅 سطح فعلی: <b>{tier_title}</b> ({summary['tier_index']}/{summary['total_tiers']})\n"
        f"🪙 سکه کل: <b>{summary['loyalty_points']:,}</b> (فعالیت: <b>{summary['activity_points_total']:,}</b>)\n"
        f"📅 ماه‌های وفاداری: <b>{summary['loyalty_months']}</b> · 🔥 استریک: <b>{summary['renewal_streak']}</b>\n"
        f"🪙 موجودی توکن پرامپت: <b>{summary['ai_tokens']:,}</b>\n"
        f"🎛 استثناهای دستی فعال: <b>{len(overrides)}</b>"
    )
    if summary.get("pending_upgrade_to"):
        pending_tier = await db.get_tier(summary["pending_upgrade_to"])
        p_title = pending_tier["title_fa"] if pending_tier else summary["pending_upgrade_to"]
        text += f"\n📩 ارتقای در انتظار: <b>{html.escape(str(p_title))}</b>"

    kb = InlineKeyboardMarkup([
        [styled_button("🎛 قابلیت‌های اختصاصی (۳ حالته)", callback_data=f"ae:uf:{uid}:0", style="primary")],
        [styled_button("🏅 تغییر دستی سطح", callback_data=f"ae:ut:{uid}", style="primary")],
        [
            styled_button("🪙 تغییر سکه (+/-)", callback_data=f"ae:up:{uid}"),
            styled_button("🎟 تغییر توکن (+/-)", callback_data=f"ae:utk:{uid}"),
        ],
        [styled_button("🔙 بازگشت به مشخصات کاربر", callback_data=f"admin_user_{uid}")],
    ])
    return text, kb


async def build_user_features_view(
    uid: int, page: int = 0
) -> tuple[str, InlineKeyboardMarkup] | None:
    user = await db.get_user_by_id(uid)
    if not user:
        return None
    features = list_controllable_features()
    page, max_page = _clamp_page(page, len(features))
    chunk = features[page * PER_PAGE : (page + 1) * PER_PAGE]

    name = html.escape((user.get("first_name") or "بدون نام").strip())
    is_target_admin = bool(
        ADMIN_TELEGRAM_ID and user.get("telegram_id") is not None
        and int(user["telegram_id"]) == int(ADMIN_TELEGRAM_ID)
    )
    lines = [
        f"🎛 <b>قابلیت‌های اختصاصی (۳ حالته) — {name}</b>",
        "کلیک روی هر مورد: <code>پیش‌فرض ← مجاز ← مسدود ← پیش‌فرض</code>",
    ]
    if is_target_admin:
        lines.append("👑 <b>این کاربر ادمین است و همیشه دسترسی کامل دارد.</b>")
    lines.append(f"صفحه {page + 1}/{max_page + 1}")

    rows: list[list] = []
    for feat in chunk:
        detail = await entitlements.get_feature_resolution_detail(uid, feat.key)
        src = detail.get("source")
        ov = detail.get("override_mode")
        allowed = bool(detail.get("allowed"))
        if src == "global_disabled":
            label = f"⛔ {feat.title_fa} — خاموش همگانی"
            style = "danger" if ov == "deny" else None
        elif ov == "allow":
            label = f"🟢 {feat.title_fa} — مجاز (دستی)"
            style = "success"
        elif ov == "deny":
            label = f"🔴 {feat.title_fa} — مسدود (دستی)"
            style = "danger"
        else:
            mark = "✅" if allowed else "❌"
            label = f"⚪ {feat.title_fa} — پیش‌فرض ({mark})"
            style = None
        rows.append([
            styled_button(
                label,
                callback_data=f"ae:ufo:{uid}:{feat.key}:{page}",
                style=style,
            )
        ])

    nav = []
    if page > 0:
        nav.append(styled_button("◀️ قبلی", callback_data=f"ae:uf:{uid}:{page - 1}"))
    if page < max_page:
        nav.append(styled_button("بعدی ▶️", callback_data=f"ae:uf:{uid}:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([styled_button("🔙 بازگشت", callback_data=f"ae:u:{uid}")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def build_user_tier_picker_view(uid: int) -> tuple[str, InlineKeyboardMarkup] | None:
    user = await db.get_user_by_id(uid)
    if not user:
        return None
    tiers = await db.list_tiers()
    current_slug = user.get("tier_slug") or "starter"
    name = html.escape((user.get("first_name") or "بدون نام").strip())

    text = (
        f"🏅 <b>انتخاب دستی سطح برای {name}</b>\n\n"
        f"سطح فعلی: <code>{html.escape(str(current_slug))}</code>\n"
        "توجه: ارتقای دستی، پیام تبریک (در صورت افزایش سطح) می‌فرستد و جایزه توکن تکراری نمی‌دهد."
    )
    rows: list[list] = []
    for tier in tiers:
        is_cur = tier["slug"] == current_slug
        prefix = "✅ " if is_cur else ""
        rows.append([
            styled_button(
                f"{prefix}{tier['sort_order']}. {tier['title_fa']} ({tier['min_points']}⚡)",
                callback_data=f"ae:uts:{uid}:{tier['slug']}",
                style="success" if is_cur else None,
            )
        ])
    rows.append([styled_button("🔙 بازگشت", callback_data=f"ae:u:{uid}")])
    return text, InlineKeyboardMarkup(rows)


async def _render_return_cb(return_cb: str) -> tuple[str, InlineKeyboardMarkup]:
    parts = (return_cb or "ae:home").split(":")
    if len(parts) >= 2 and parts[1] == "gf":
        return await build_global_flags_view(0)
    if len(parts) >= 3 and parts[1] == "t":
        res = await build_tier_detail_view(parts[2])
        if res:
            return res
    elif len(parts) >= 3 and parts[1] == "es":
        res = await build_econ_scope_view(parts[2])
        if res:
            return res
    elif len(parts) >= 3 and parts[1] == "bt":
        bt_ord = _parse_int(parts[2])
        if bt_ord is not None:
            res = await build_bet_tier_view(bt_ord)
            if res:
                return res
    elif len(parts) >= 2 and parts[1] == "econ":
        return await build_econ_view()
    elif len(parts) >= 3 and parts[1] == "u":
        uid = _parse_int(parts[2])
        if uid is not None:
            res = await build_user_hub_view(uid)
            if res:
                return res
    return await build_ae_home()


async def _start_text_prompt(
    query,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    kind: str,
    target: str | int,
    return_cb: str,
    prompt_text: str,
) -> None:
    msg = getattr(query, "message", None)
    context.user_data["ae_input"] = {
        "kind": kind,
        "target": target,
        "return_cb": return_cb,
        "chat_id": msg.chat_id if msg else query.from_user.id,
        "message_id": msg.message_id if msg else None,
    }
    kb = InlineKeyboardMarkup([
        [styled_button("❌ انصراف", callback_data="ae:cancel", style="danger")]
    ])
    await _safe_edit(query, prompt_text, kb)


# ═══════════════════════════════════
# هندلر یکپارچه‌ی callback های ae:*
# ═══════════════════════════════════


async def cb_admin_entitlements(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
    if not _is_admin_update(update):
        await query.answer(t("admin_only"), show_alert=True)
        return

    prev_input = context.user_data.pop("ae_input", None)
    data = query.data or ""
    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else ""

    if action == "home":
        await query.answer()
        text, kb = await build_ae_home()
        await _safe_edit(query, text, kb)
        return

    if action == "cancel":
        await query.answer("❌ لغو شد")
        ret = (prev_input or {}).get("return_cb") or "ae:home"
        text, kb = await _render_return_cb(ret)
        await _safe_edit(query, text, kb)
        return

    # ── کلید همگانی قابلیت‌ها ──
    if action == "gf" and len(parts) >= 3:
        page = _parse_int(parts[2])
        if page is None:
            await query.answer("❌ صفحه نامعتبر", show_alert=True)
            return
        await query.answer()
        text, kb = await build_global_flags_view(page)
        await _safe_edit(query, text, kb)
        return

    if action == "gft" and len(parts) >= 4:
        feat_key, page_s = parts[2], parts[3]
        page = _parse_int(page_s)
        meta = get_feature(feat_key)
        if page is None or not meta or meta.is_core:
            await query.answer("❌ قابلیت یافت نشد", show_alert=True)
            return
        flags = await db.get_global_feature_flags()
        new_state = not bool(flags.get(feat_key, True))
        await db.set_global_feature_flag(feat_key, new_state)
        await query.answer(
            f"{'🟢 فعال شد' if new_state else '🔴 خاموش همگانی شد'}: {meta.title_fa}"
        )
        text, kb = await build_global_flags_view(page)
        await _safe_edit(query, text, kb)
        return

    if action == "pl" and len(parts) >= 3:
        feat_key = parts[2]
        meta = get_feature(feat_key)
        if not meta or meta.is_core or feat_key in _ADMIN_ONLY_FEATURE_KEYS:
            await query.answer("❌ این قابلیت قابل قفل سکه‌ای نیست", show_alert=True)
            return
        flags = await db.list_global_feature_flags_full()
        cur_locked = bool((flags.get(feat_key) or {}).get("is_point_locked", False))
        try:
            updated = await db.set_global_feature_point_lock(
                feat_key, not cur_locked, unlock_point_cost=None
            )
        except ValueError as e:
            await query.answer(f"❌ {safe_user_error_text(e)}", show_alert=True)
            return
        cost_val = int(updated.get("unlock_point_cost") or 0)
        msg_toast = (
            f"🔒 قفل سکه‌ای فعال شد (🪙 {cost_val:,} سکه): {meta.title_fa}"
            if updated.get("is_point_locked")
            else f"🔓 قفل سکه‌ای برداشته شد: {meta.title_fa}"
        )
        await query.answer(msg_toast)
        text, kb = await build_global_flags_view(0)
        await _safe_edit(query, text, kb)
        return

    if action == "pc" and len(parts) >= 3:
        feat_key = parts[2]
        meta = get_feature(feat_key)
        if not meta or meta.is_core or feat_key in _ADMIN_ONLY_FEATURE_KEYS:
            await query.answer("❌ این قابلیت قابل قیمت‌گذاری سکه‌ای نیست", show_alert=True)
            return
        flags = await db.list_global_feature_flags_full()
        cur_cost = int((flags.get(feat_key) or {}).get("unlock_point_cost") or 0)
        await query.answer()
        await _start_text_prompt(
            query,
            context,
            kind="point_lock_cost",
            target=feat_key,
            return_cb="ae:gf:0",
            prompt_text=(
                f"🪙 قیمت سکه‌ای بازکردن قابلیت «<b>{html.escape(meta.title_fa)}</b>» را بفرستید:\n"
                f"مقدار فعلی: <b>🪙 {cur_cost:,} سکه</b> (عدد صحیح بین ۱ تا ۱٬۰۰۰٬۰۰۰)"
            ),
        )
        return

    # ── مدیریت سطوح ──
    if action == "tiers":
        await query.answer()
        text, kb = await build_tiers_list_view()
        await _safe_edit(query, text, kb)
        return

    if action == "t" and len(parts) >= 3:
        slug = parts[2]
        res = await build_tier_detail_view(slug)
        if not res:
            await query.answer("❌ سطح یافت نشد", show_alert=True)
            return
        await query.answer()
        await _safe_edit(query, res[0], res[1])
        return

    if action == "tf" and len(parts) >= 4:
        slug, page_s = parts[2], parts[3]
        page = _parse_int(page_s)
        if page is None:
            await query.answer("❌ صفحه نامعتبر", show_alert=True)
            return
        res = await build_tier_features_view(slug, page)
        if not res:
            await query.answer("❌ سطح یافت نشد", show_alert=True)
            return
        await query.answer()
        await _safe_edit(query, res[0], res[1])
        return

    if action == "tft" and len(parts) >= 5:
        slug, feat_key, page_s = parts[2], parts[3], parts[4]
        page = _parse_int(page_s)
        meta = get_feature(feat_key)
        tier = await db.get_tier(slug)
        if page is None or not meta or meta.is_core or not tier:
            await query.answer("❌ یافت نشد", show_alert=True)
            return
        cur = bool((tier.get("features") or {}).get(feat_key))
        await db.set_tier_feature(slug, feat_key, not cur)
        await query.answer(f"{'🟢 فعال شد' if not cur else '⚪ خاموش شد'}: {meta.title_fa}")
        res = await build_tier_features_view(slug, page)
        if res:
            await _safe_edit(query, res[0], res[1])
        return

    if action == "te" and len(parts) >= 4:
        slug, field = parts[2], parts[3]
        tier = await db.get_tier(slug)
        if not tier:
            await query.answer("❌ سطح یافت نشد", show_alert=True)
            return
        if field == "appr":
            new_appr = not bool(tier.get("requires_admin_approval", True))
            await db.update_tier_config(slug, requires_admin_approval=new_appr)
            await query.answer(
                "🛡 نیازمند تایید ادمین شد" if new_appr else "⚡ ارتقای خودکار فعال شد"
            )
            res = await build_tier_detail_view(slug)
            if res:
                await _safe_edit(query, res[0], res[1])
            return
        if field == "minp" and int(tier["sort_order"]) == 1:
            await query.answer("🔒 حداقل سکه سطح پایه همیشه ۰ است.", show_alert=True)
            return
        field_prompts = {
            "minp": (
                "tier_minp",
                f"🪙 حداقل سکه جدید برای سطح «<b>{html.escape(str(tier['title_fa']))}</b>» را بفرستید:\n"
                f"مقدار فعلی: <b>{int(tier['min_points']):,}</b>",
            ),
            "tok": (
                "tier_tok",
                f"🪙 جایزه توکن جدید برای سطح «<b>{html.escape(str(tier['title_fa']))}</b>» را بفرستید:\n"
                f"مقدار فعلی: <b>{int(tier['token_reward']):,}</b>",
            ),
        }
        cfg = field_prompts.get(field)
        if not cfg:
            await query.answer("❌ فیلد نامعتبر", show_alert=True)
            return
        await query.answer()
        await _start_text_prompt(
            query,
            context,
            kind=cfg[0],
            target=slug,
            return_cb=f"ae:t:{slug}",
            prompt_text=cfg[1],
        )
        return

    # ── قوانین اقتصاد، تنظیمات پویا، کلیدها و بازگردانی دو مرحله‌ای ──
    if action == "econ":
        await query.answer()
        text, kb = await build_econ_view()
        await _safe_edit(query, text, kb)
        return

    if action == "es" and len(parts) == 3:
        res = await build_econ_scope_view(parts[2])
        if not res:
            await query.answer("❌ بخش نامعتبر است.", show_alert=True)
            return
        await query.answer()
        await _safe_edit(query, res[0], res[1])
        return

    if action == "bt" and len(parts) == 3:
        bt_ord = _parse_int(parts[2])
        res = await build_bet_tier_view(bt_ord) if bt_ord is not None else None
        if not res:
            await query.answer("❌ سطح نامعتبر است.", show_alert=True)
            return
        await query.answer()
        await _safe_edit(query, res[0], res[1])
        return

    if action == "etog" and len(parts) == 3:
        key = parts[2]
        spec = ECONOMY_SPECS_BY_KEY.get(key)
        if spec is None or spec.value_type != "bool":
            await query.answer("❌ تنظیم نامعتبر است.", show_alert=True)
            return
        t_res = await economy_settings.toggle_economy_setting(key)
        if not t_res.get("ok"):
            await query.answer(str(t_res.get("error") or "❌ خطا")[:200], show_alert=True)
            return
        toast = f"{'🟢 روشن شد' if t_res.get('enabled') else '🔴 خاموش شد'}: {spec.title_fa}"
        await query.answer(toast[:200])
        view = await build_econ_scope_view(spec.scope)
        if view:
            await _safe_edit(query, view[0], view[1])
        return

    if action == "ec" and len(parts) >= 3:
        rule_key = parts[2]
        spec = ECONOMY_SPECS_BY_KEY.get(rule_key)
        if spec is None:
            await query.answer("❌ قانون یافت نشد", show_alert=True)
            return
        snap, _ = await economy_settings.get_economy_state()
        cur_val = int(snap.get(rule_key, spec.default_value))
        msg = getattr(query, "message", None)
        return_cb = (
            f"ae:bt:{spec.tier_order}"
            if spec.scope == "betting" and spec.tier_order is not None
            else f"ae:es:{spec.scope}"
        )
        context.user_data["ae_input"] = {
            "kind": "econ_rule",
            "key": rule_key,
            "target": rule_key,
            "return_cb": return_cb,
            "chat_id": (
                getattr(msg, "chat_id", None)
                or getattr(getattr(msg, "chat", None), "id", None)
                or query.from_user.id
            ),
            "message_id": getattr(msg, "message_id", None),
        }
        prompt_text, cancel_kb = _build_econ_edit_prompt(spec, cur_val, return_cb=return_cb)
        await query.answer()
        await _safe_edit(query, prompt_text, cancel_kb)
        return

    if data.startswith("ae:rst:"):
        target = data.removeprefix("ae:rst:")
        conf = await build_econ_reset_confirm_view(target)
        if conf is None:
            await query.answer("❌ محدوده بازگردانی نامعتبر است.", show_alert=True)
            return
        await query.answer()
        await _safe_edit(query, conf[0], conf[1])
        return

    if data.startswith("ae:rstc:"):
        target = data.removeprefix("ae:rstc:")
        conf = await build_econ_reset_confirm_view(target)
        if conf is None:
            await query.answer("❌ محدوده بازگردانی نامعتبر است.", show_alert=True)
            return
        scope, back_cb = conf[2], conf[3]
        r_res = await economy_settings.reset_economy_scope(scope)
        if not r_res.get("ok"):
            await query.answer("❌ بازگردانی ناموفق بود.", show_alert=True)
            return
        await query.answer("♻️ تنظیمات به مقدار پیش‌فرض کارخانه بازگردانی شد."[:200])
        if back_cb == "admin":
            from bot.admin import render_admin_panel_view

            adm_txt, adm_kb = await render_admin_panel_view(query.from_user.id)
            await _safe_edit(query, adm_txt, adm_kb)
            return
        if back_cb.startswith("ae:t:"):
            t_res = await build_tier_detail_view(back_cb.split(":", 2)[2])
            if t_res:
                await _safe_edit(query, t_res[0], t_res[1])
                return
        if back_cb.startswith("ae:es:"):
            es_res = await build_econ_scope_view(back_cb.split(":", 2)[2])
            if es_res:
                await _safe_edit(query, es_res[0], es_res[1])
                return
        ec_txt, ec_kb = await _render_return_cb(back_cb)
        await _safe_edit(query, ec_txt, ec_kb)
        return

    # ── لیست درخواست‌های ارتقا و تایید/رد ──
    if action == "upg" and len(parts) >= 3:
        page = _parse_int(parts[2])
        if page is None:
            await query.answer("❌ صفحه نامعتبر", show_alert=True)
            return
        await query.answer()
        text, kb = await build_upgrades_list_view(page)
        await _safe_edit(query, text, kb)
        return

    if action in ("upga", "upgr") and len(parts) >= 4:
        req_id = _parse_int(parts[2])
        mode = parts[3]
        if req_id is None or mode not in ("l", "n"):
            await query.answer("❌ درخواست نامعتبر", show_alert=True)
            return
        list_page = _parse_int(parts[4]) if (mode == "l" and len(parts) >= 5) else 0
        if list_page is None:
            list_page = 0

        pending_reqs = await loyalty.list_pending_upgrade_requests()
        req_row = next((r for r in pending_reqs if int(r.get("id") or 0) == req_id), None)
        if not req_row:
            await query.answer("📌 این درخواست قبلاً بررسی شده است.", show_alert=True)
            if mode == "n":
                await _safe_edit(
                    query,
                    "📌 این درخواست قبلاً بررسی شده است.",
                    InlineKeyboardMarkup([
                        [styled_button("📩 لیست درخواست‌ها", callback_data="ae:upg:0")]
                    ]),
                )
            else:
                text, kb = await build_upgrades_list_view(list_page)
                await _safe_edit(query, text, kb)
            return

        confirm_action = "upgac" if action == "upga" else "upgrc"
        confirm_cb = f"ae:{confirm_action}:{req_id}:{mode}" + (f":{list_page}" if mode == "l" else "")
        cancel_cb = f"ae:upg:{list_page}"
        u_req = await db.get_user_by_id(int(req_row["user_id"]))
        to_tier_row = await db.get_tier(str(req_row["to_tier"]))
        to_title = str(to_tier_row["title_fa"]) if to_tier_row else str(req_row["to_tier"])
        u_disp = html.escape(str((u_req or {}).get("first_name") or f"کاربر #{req_row['user_id']}"))
        act_title = "تایید ارتقای سطح" if action == "upga" else "رد درخواست ارتقا"
        btn_lbl = "✅ تایید و اعطای ارتقا" if action == "upga" else "❌ تایید رد درخواست"
        btn_style = "success" if action == "upga" else "danger"
        await query.answer()
        await _safe_edit(
            query,
            f"⚠️ <b>تایید {act_title}</b>\n\n"
            f"👤 کاربر: <b>{u_disp}</b> (<code>{(u_req or {}).get('telegram_id') or req_row['user_id']}</code>)\n"
            f"🏅 سطح مقصد: <b>{html.escape(to_title)}</b>\n\n"
            "آیا از انجام این عملیات مطمئن هستید؟",
            InlineKeyboardMarkup([
                [
                    styled_button(btn_lbl, callback_data=confirm_cb, style=btn_style),
                    styled_button("❌ انصراف", callback_data=cancel_cb, style="primary"),
                ]
            ]),
        )
        return

    if action in ("upgac", "upgrc") and len(parts) >= 4:
        req_id = _parse_int(parts[2])
        mode = parts[3]
        if req_id is None or mode not in ("l", "n"):
            await query.answer("❌ درخواست نامعتبر", show_alert=True)
            return
        list_page = _parse_int(parts[4]) if (mode == "l" and len(parts) >= 5) else 0
        if list_page is None:
            list_page = 0

        if action == "upgac":
            try:
                res = await loyalty.approve_upgrade_request(req_id)
            except ValueError:
                await query.answer("📌 این درخواست قبلاً بررسی شده است.", show_alert=True)
                if mode == "n":
                    await _safe_edit(
                        query,
                        "📌 این درخواست قبلاً بررسی شده است.",
                        InlineKeyboardMarkup([
                            [styled_button("📩 لیست درخواست‌ها", callback_data="ae:upg:0")]
                        ]),
                    )
                else:
                    text, kb = await build_upgrades_list_view(list_page)
                    await _safe_edit(query, text, kb)
                return

            u = await db.get_user_by_id(res["user_id"])
            tier = await db.get_tier(res["to_tier"])
            to_title = str(tier["title_fa"]) if tier else res["to_tier"]
            dm_ok = False
            if u:
                dm_ok = await _send_congratulation_dm(
                    context.bot,
                    u.get("telegram_id"),
                    to_title,
                    res.get("newly_unlocked") or [],
                    int(res.get("tokens_awarded") or 0),
                )
            if dm_ok:
                await query.answer("✅ ارتقا تایید و پیام تبریک ارسال شد.", show_alert=True)
            else:
                await query.answer(
                    "✅ تایید شد، اما ارسال پیام تبریک به کاربر ناموفق بود",
                    show_alert=True,
                )

            if mode == "n":
                status_line = (
                    f"✅ <b>ارتقا به سطح «{html.escape(to_title)}» تایید شد.</b>"
                    + ("" if dm_ok else "\n⚠️ ارسال پیام تبریک به کاربر ناموفق بود.")
                )
                await _safe_edit(
                    query,
                    status_line,
                    InlineKeyboardMarkup([
                        [styled_button("📩 لیست درخواست‌ها", callback_data="ae:upg:0")]
                    ]),
                )
            else:
                text, kb = await build_upgrades_list_view(list_page)
                await _safe_edit(query, text, kb)
            return

        # رد درخواست
        try:
            await loyalty.reject_upgrade_request(req_id)
        except ValueError:
            await query.answer("📌 این درخواست قبلاً بررسی شده است.", show_alert=True)
            if mode == "n":
                await _safe_edit(
                    query,
                    "📌 این درخواست قبلاً بررسی شده است.",
                    InlineKeyboardMarkup([
                        [styled_button("📩 لیست درخواست‌ها", callback_data="ae:upg:0")]
                    ]),
                )
            else:
                text, kb = await build_upgrades_list_view(list_page)
                await _safe_edit(query, text, kb)
            return

        await query.answer("❌ درخواست ارتقا رد شد.", show_alert=True)
        if mode == "n":
            await _safe_edit(
                query,
                "❌ <b>درخواست ارتقا رد شد.</b>",
                InlineKeyboardMarkup([
                    [styled_button("📩 لیست درخواست‌ها", callback_data="ae:upg:0")]
                ]),
            )
        else:
            text, kb = await build_upgrades_list_view(list_page)
            await _safe_edit(query, text, kb)
        return

    # ── کنترل کاربر (سطح، استثنا، امتیاز، توکن) ──
    if action == "u" and len(parts) >= 3:
        uid = _parse_int(parts[2])
        if uid is None:
            await query.answer("❌ شناسه نامعتبر", show_alert=True)
            return
        res = await build_user_hub_view(uid)
        if not res:
            await query.answer("❌ کاربر یافت نشد", show_alert=True)
            return
        await query.answer()
        await _safe_edit(query, res[0], res[1])
        return

    if action == "uf" and len(parts) >= 4:
        uid = _parse_int(parts[2])
        page = _parse_int(parts[3])
        if uid is None or page is None:
            await query.answer("❌ شناسه نامعتبر", show_alert=True)
            return
        res = await build_user_features_view(uid, page)
        if not res:
            await query.answer("❌ کاربر یافت نشد", show_alert=True)
            return
        await query.answer()
        await _safe_edit(query, res[0], res[1])
        return

    if action == "ufo" and len(parts) >= 5:
        uid = _parse_int(parts[2])
        feat_key = parts[3]
        page = _parse_int(parts[4])
        meta = get_feature(feat_key)
        if uid is None or page is None or not meta or meta.is_core:
            await query.answer("❌ یافت نشد", show_alert=True)
            return
        user = await db.get_user_by_id(uid)
        if not user:
            await query.answer("❌ کاربر یافت نشد", show_alert=True)
            return
        detail = await entitlements.get_feature_resolution_detail(uid, feat_key)
        cur_ov = detail.get("override_mode")
        next_mode = "allow" if cur_ov is None else ("deny" if cur_ov == "allow" else "inherit")
        await db.set_user_feature_override(uid, feat_key, next_mode)
        mode_fa = {"allow": "🟢 مجاز (دستی)", "deny": "🔴 مسدود (دستی)", "inherit": "⚪ پیش‌فرض سطح"}[next_mode]
        await query.answer(f"{meta.title_fa}: {mode_fa}")
        res = await build_user_features_view(uid, page)
        if res:
            await _safe_edit(query, res[0], res[1])
        return

    if action == "ut" and len(parts) >= 3:
        uid = _parse_int(parts[2])
        if uid is None:
            await query.answer("❌ شناسه نامعتبر", show_alert=True)
            return
        res = await build_user_tier_picker_view(uid)
        if not res:
            await query.answer("❌ کاربر یافت نشد", show_alert=True)
            return
        await query.answer()
        await _safe_edit(query, res[0], res[1])
        return

    if action == "uts" and len(parts) >= 4:
        uid = _parse_int(parts[2])
        slug = parts[3]
        if uid is None:
            await query.answer("❌ شناسه نامعتبر", show_alert=True)
            return
        tiers = await db.list_tiers()
        tiers_by_slug = {tier["slug"]: tier for tier in tiers}
        if slug not in tiers_by_slug:
            await query.answer("❌ سطح یافت نشد", show_alert=True)
            return
        user = await db.get_user_by_id(uid)
        if not user:
            await query.answer("❌ کاربر یافت نشد", show_alert=True)
            return

        res = await loyalty.set_user_tier_manual(uid, slug)
        from_order = int((tiers_by_slug.get(res["from_tier"]) or tiers[0])["sort_order"])
        to_order = int(tiers_by_slug[res["to_tier"]]["sort_order"])
        to_title = str(tiers_by_slug[res["to_tier"]]["title_fa"])

        if to_order > from_order:
            dm_ok = await _send_congratulation_dm(
                context.bot,
                user.get("telegram_id"),
                to_title,
                res.get("newly_unlocked") or [],
                int(res.get("tokens_awarded") or 0),
            )
            if dm_ok:
                await query.answer(f"✅ سطح به «{to_title}» ارتقا یافت.", show_alert=True)
            else:
                await query.answer(
                    "✅ تایید شد، اما ارسال پیام تبریک به کاربر ناموفق بود",
                    show_alert=True,
                )
        else:
            await query.answer(f"✅ سطح کاربر روی «{to_title}» تنظیم شد.", show_alert=True)

        picker = await build_user_tier_picker_view(uid)
        if picker:
            await _safe_edit(query, picker[0], picker[1])
        return

    if action in ("up", "utk") and len(parts) >= 3:
        uid = _parse_int(parts[2])
        if uid is None:
            await query.answer("❌ شناسه نامعتبر", show_alert=True)
            return
        user = await db.get_user_by_id(uid)
        if not user:
            await query.answer("❌ کاربر یافت نشد", show_alert=True)
            return
        await query.answer()
        if action == "up":
            await _start_text_prompt(
                query,
                context,
                kind="user_points",
                target=uid,
                return_cb=f"ae:u:{uid}",
                prompt_text=(
                    f"🪙 تغییر دستی سکه کاربر (موجودی فعلی: <b>{int(user.get('loyalty_points') or 0):,}</b>)\n\n"
                    "مقدار تغییر را بفرستید:\n"
                    "• عدد بدون علامت یا <code>+</code> برای افزایش (مثلاً <code>+20</code> یا <code>20</code>)\n"
                    "• عدد با <code>-</code> برای کاهش (مثلاً <code>-10</code>)"
                ),
            )
        else:
            await _start_text_prompt(
                query,
                context,
                kind="user_tokens",
                target=uid,
                return_cb=f"ae:u:{uid}",
                prompt_text=(
                    f"🪙 تغییر دستی توکن کاربر (موجودی فعلی: <b>{int(user.get('ai_tokens') or 0):,}</b>)\n\n"
                    "مقدار تغییر را بفرستید:\n"
                    "• عدد بدون علامت یا <code>+</code> برای افزایش (مثلاً <code>+5</code> یا <code>5</code>)\n"
                    "• عدد با <code>-</code> برای کاهش (مثلاً <code>-3</code>)"
                ),
            )
        return

    await query.answer("❌ دستور نامعتبر", show_alert=True)


# ═══════════════════════════════════
# دریافت ورودی متنی ادمین برای ae:*
# ═══════════════════════════════════


async def handle_ae_text_input(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> bool:
    """پردازش ورودی عددی ادمین هنگام انتظار state `ae_input`."""
    state = context.user_data.get("ae_input")
    if not state:
        return False
    if not _is_admin_update(update):
        context.user_data.pop("ae_input", None)
        return False

    msg = update.message
    if not msg:
        return False

    kind = state.get("kind")
    target = state.get("target")
    return_cb = state.get("return_cb") or "ae:home"
    cancel_kb = InlineKeyboardMarkup([
        [styled_button("❌ انصراف", callback_data="ae:cancel", style="danger")]
    ])

    if kind == "econ_rule":
        key = str(state.get("key") or state.get("target") or "")
        spec = ECONOMY_SPECS_BY_KEY.get(key)
        if spec is not None and spec.scope == "betting" and spec.tier_order is not None:
            default_ret = f"ae:bt:{spec.tier_order}"
        elif spec is not None:
            default_ret = f"ae:es:{spec.scope}"
        else:
            default_ret = "ae:econ"
        resolved_return_cb = state.get("return_cb") or default_ret
        raw_in = str(getattr(msg, "text", "") or "").strip()
        if raw_in.lower() in ("لغو", "/cancel"):
            context.user_data.pop("ae_input", None)
            m_txt, m_kb = await _render_return_cb(resolved_return_cb)
            await msg.reply_text(
                f"❌ ویرایش لغو شد.\n\n{m_txt}",
                parse_mode="HTML",
                reply_markup=m_kb,
            )
            return True

        res = await economy_settings.set_economy_setting(key, raw_in)
        if not res.get("ok"):
            err_msg = str(res.get("error") or "مقدار نامعتبر است.")
            econ_cancel_kb = InlineKeyboardMarkup([
                [styled_button("❌ انصراف", callback_data=resolved_return_cb, style="danger")]
            ])
            await msg.reply_text(
                f"❌ <b>خطا:</b> {html.escape(err_msg)}\n\nلطفاً دوباره ارسال کنید یا «انصراف» را بزنید:",
                parse_mode="HTML",
                reply_markup=econ_cancel_kb,
            )
            return True

        context.user_data.pop("ae_input", None)
        saved_val = int(res["value"])
        title_fa = spec.title_fa if spec is not None else key
        val_disp = (
            _format_setting_value_display(spec, saved_val)
            if spec is not None
            else f"{saved_val:,}"
        )
        m_txt, m_kb = await _render_return_cb(resolved_return_cb)
        await msg.reply_text(
            f"✅ <b>ذخیره شد:</b> {html.escape(title_fa)} ← <b>{html.escape(val_disp)}</b>\n\n{m_txt}",
            parse_mode="HTML",
            reply_markup=m_kb,
        )
        return True

    try:
        if kind == "point_lock_cost":
            val = parse_admin_int_input(
                msg.text, allow_signed=False, max_abs=MAX_RULE_OR_DELTA, reject_zero=True
            )
            await db.set_global_feature_point_lock(
                str(target), True, unlock_point_cost=val
            )
        elif kind == "tier_minp":
            val = parse_admin_int_input(
                msg.text, allow_signed=False, max_abs=MAX_RULE_OR_DELTA
            )
            await db.update_tier_config(str(target), min_points=val)
        elif kind == "tier_tok":
            val = parse_admin_int_input(
                msg.text, allow_signed=False, max_abs=MAX_RULE_OR_DELTA
            )
            await db.update_tier_config(str(target), token_reward=val)
        elif kind == "user_points":
            delta = parse_admin_int_input(
                msg.text, allow_signed=True, max_abs=MAX_RULE_OR_DELTA, reject_zero=True
            )
            uid = int(target)
            res = await loyalty.adjust_user_loyalty_points(uid, delta)
            upg = res.get("upgrade_result")
            if upg and upg.get("status") == "pending":
                await notify_admins_upgrade_request(context.bot, upg["request"])
            elif upg and upg.get("status") == "auto_approved":
                u = await db.get_user_by_id(uid)
                tier = await db.get_tier(upg["to_tier"])
                to_title = str(tier["title_fa"]) if tier else upg["to_tier"]
                if u:
                    await _send_congratulation_dm(
                        context.bot,
                        u.get("telegram_id"),
                        to_title,
                        upg.get("newly_unlocked") or [],
                        int(upg.get("tokens_awarded") or 0),
                    )
        elif kind == "user_tokens":
            delta = parse_admin_int_input(
                msg.text, allow_signed=True, max_abs=MAX_RULE_OR_DELTA, reject_zero=True
            )
            await loyalty.adjust_user_tokens(int(target), delta)
        else:
            context.user_data.pop("ae_input", None)
            return False
    except ValueError as e:
        await msg.reply_text(
            f"❌ <b>خطا:</b> {html.escape(safe_user_error_text(e))}\n\nلطفاً دوباره ارسال کنید یا «انصراف» را بزنید:",
            parse_mode="HTML",
            reply_markup=cancel_kb,
        )
        return True

    context.user_data.pop("ae_input", None)
    text, kb = await _render_return_cb(return_cb)
    panel_chat_id = state.get("chat_id")
    panel_msg_id = state.get("message_id")
    if panel_chat_id and panel_msg_id:
        try:
            await context.bot.edit_message_text(
                chat_id=panel_chat_id,
                message_id=panel_msg_id,
                text=text,
                parse_mode="HTML",
                reply_markup=kb,
            )
            return True
        except BadRequest as e:
            if "not modified" in str(e).lower():
                return True
        except Exception as e:
            logger.debug(f"Edit saved panel failed, falling back to reply: {e}")

    await msg.reply_text(text, parse_mode="HTML", reply_markup=kb)
    return True
