"""
داشبورد کاربری و سطح وفاداری («پروفایل من»)
"""

import html
import logging
from datetime import datetime, timezone
from typing import AbstractSet

from telegram import InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from bot.subscription import check_subscription
from bot.ui_theme import styled_button
from core import entitlements, loyalty
from database import db

logger = logging.getLogger("bot.user_profile")

_GAME_LABELS_FA: dict[str, str] = {
    "dice": "🎲 تاس",
    "dart": "🎯 دارت",
    "basketball": "🏀 بسکتبال",
    "football": "⚽ فوتبال",
    "bowling": "🎳 بولینگ",
    "slot": "🎰 اسلات",
    "slots": "🎰 اسلات",
    "guess": "🔢 حدس عدد",
    "rps": "✊ سنگ‌کاغذقیچی",
    "trivia": "🧠 کوییز",
    "duel": "⚔️ دوئل",
}


def _progress_bar(percent: int, width: int = 10) -> str:
    p = max(0, min(100, int(percent)))
    filled = round(p * width / 100)
    return ("█" * filled) + ("░" * (width - filled))


def _game_label(game_key: str) -> str:
    label = _GAME_LABELS_FA.get(str(game_key).lower())
    if label:
        return label
    return f"🎮 {html.escape(str(game_key))}"


def format_user_profile_card(
    tg_user,
    user: dict,
    summary: dict,
    allowed_features: AbstractSet[str],
    *,
    has_active_sub: bool,
    pending_tier_title_fa: str | None = None,
    prompt_costs: dict[str, int] | None = None,
) -> str:
    """قالب‌بندی متن HTML داشبورد «پروفایل من» بدون افشای فیچرهای قفل‌شده."""
    first_name = getattr(tg_user, "first_name", None) or user.get("first_name") or "کاربر"
    username = getattr(tg_user, "username", None) or user.get("username")
    safe_name = html.escape(str(first_name))
    user_line = f"<b>{safe_name}</b>"
    if username:
        user_line += f" (@{html.escape(str(username).lstrip('@'))})"

    tier = summary.get("tier") or {}
    tier_badge = html.escape(str(tier.get("badge") or "🔰"))
    tier_title = html.escape(str(tier.get("title_fa") or "تازه‌وارد"))
    tier_index = int(summary.get("tier_index") or 1)
    total_tiers = max(1, int(summary.get("total_tiers") or 1))

    lp = int(summary.get("loyalty_points") or 0)
    act_total = int(summary.get("activity_points_total") or 0)
    months = int(summary.get("loyalty_months") or 0)
    streak = int(summary.get("renewal_streak") or 0)
    referrals = int(summary.get("referral_count") or 0)
    tokens = int(summary.get("ai_tokens") or 0)

    next_tier = summary.get("next_tier")
    progress_pct = int(summary.get("progress_percent") or 0)
    points_needed = int(summary.get("points_needed_for_next") or 0)
    bar = _progress_bar(progress_pct)

    if has_active_sub and user.get("plan_expires_at"):
        expires_at = user["plan_expires_at"]
        try:
            days_left = max(0, (expires_at - datetime.now(timezone.utc)).days)
        except Exception:
            days_left = 0
        if (user.get("plan") or "") == "trial":
            sub_line = f"🎁 تست رایگان ۷ روزه (تا <code>{html.escape(str(expires_at)[:10])}</code> — {days_left} روز مانده)"
        else:
            sub_line = f"🟢 فعال (تا <code>{html.escape(str(expires_at)[:10])}</code> — {days_left} روز مانده)"
    elif has_active_sub:
        sub_line = "🎁 تست رایگان ۷ روزه" if (user.get("plan") or "") == "trial" else "🟢 فعال"
    else:
        sub_line = "🔴 غیرفعال"

    lines = [
        "👤 <b>پروفایل من</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"🪪 کاربر: {user_line}",
        f"📅 وضعیت اشتراک: {sub_line}",
        "",
        f"🏅 سطح فعلی: {tier_badge} <b>{tier_title}</b> ({tier_index} از {total_tiers})",
        f"⭐ امتیاز وفاداری: <b>{lp:,}</b>  |  ⚡ امتیاز فعالیت: <b>{act_total:,}</b>",
    ]

    if next_tier:
        nxt_badge = html.escape(str(next_tier.get("badge") or ""))
        nxt_title = html.escape(str(next_tier.get("title_fa") or ""))
        lines.append(
            f"📈 پیشرفت تا {nxt_badge} <b>{nxt_title}</b>: "
            f"<code>[{bar}]</code> <b>{progress_pct}%</b>"
        )
        lines.append(f"🎯 امتیاز باقی‌مانده: <b>{points_needed:,}</b>")
    else:
        lines.append(f"👑 پیشرفت: <code>[{bar}]</code> <b>100%</b> (بالاترین سطح)")

    if pending_tier_title_fa:
        safe_pending = html.escape(str(pending_tier_title_fa))
        lines.append(f"⏳ درخواست ارتقاء به سطح <b>{safe_pending}</b> در انتظار تایید ادمین است.")

    lines.extend([
        "",
        f"📆 سابقه وفاداری: <b>{months}</b> ماه  |  🔥 استریک تمدید: <b>{streak}</b>  |  🤝 دعوت‌ها: <b>{referrals}</b>",
    ])

    # بخش توکن و پرامپت هوش مصنوعی (بدون افشای دستورهای قفل‌شده)
    if "ai_prompt" in allowed_features:
        costs = prompt_costs or {}
        t_c = int(costs.get("text", 1))
        i_c = int(costs.get("image", 3))
        v_c = int(costs.get("voice", 3))
        vid_c = int(costs.get("video", 5))
        lines.append(
            f"🪙 موجودی توکن هوش مصنوعی: <b>{tokens:,}</b>\n"
            f"   💳 مصرف هر پرامپت — متن: <b>{t_c}</b> | عکس: <b>{i_c}</b> | ویس: <b>{v_c}</b> | ویدیو (آینده): <b>{vid_c}</b>"
        )
    else:
        lines.append(f"🪙 موجودی توکن: <b>{tokens:,}</b>  |  🔒 پرامپت در سطح فعلی فعال نیست")

    # آمار بازی‌ها (حداکثر ۶ مورد برتر)
    total_played = int(summary.get("total_games_played") or 0)
    total_won = int(summary.get("total_games_won") or 0)
    games = list(summary.get("games") or [])[:6]
    lines.extend([
        "",
        f"🎮 آمار بازی‌ها: <b>{total_played:,}</b> بازی  |  🏆 برد: <b>{total_won:,}</b>",
    ])
    if games:
        for g in games:
            lbl = _game_label(g.get("game_key", ""))
            plays = int(g.get("plays_count") or 0)
            wins = int(g.get("wins_count") or 0)
            lines.append(f"   • {lbl}: {plays:,} بازی ({wins:,} برد)")
    else:
        lines.append("   • هنوز بازی ثبت نشده است.")

    return "\n".join(lines)


def profile_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [styled_button("🔄 بروزرسانی", callback_data="user_profile", style="primary")],
        [styled_button("🎓 راهنمای شروع", callback_data="ob:replay")],
        [styled_button("🔙 بازگشت به منوی اصلی", callback_data="back_main")],
    ])


async def render_user_profile_for_user(tg_user, user: dict) -> tuple[str, InlineKeyboardMarkup]:
    """بارگذاری اطلاعات از موتور وفاداری و ساخت متن + کیبورد پروفایل."""
    db_user_id = int(user["id"])
    summary = await loyalty.get_user_profile_summary(db_user_id)
    allowed = await entitlements.get_effective_features(db_user_id)
    has_sub = await check_subscription(user)

    pending_slug = summary.get("pending_upgrade_to")
    pending_title_fa: str | None = None
    if pending_slug:
        tier_row = await db.get_tier(str(pending_slug))
        if tier_row and tier_row.get("title_fa"):
            pending_title_fa = str(tier_row["title_fa"])
        else:
            pending_title_fa = "سطح بعدی"

    prompt_costs = (
        await loyalty.get_prompt_token_costs()
        if "ai_prompt" in allowed
        else None
    )

    text = format_user_profile_card(
        tg_user,
        user,
        summary,
        allowed,
        has_active_sub=has_sub,
        pending_tier_title_fa=pending_title_fa,
        prompt_costs=prompt_costs,
    )
    return text, profile_kb()


async def cb_user_profile(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """نمایش / بروزرسانی داشبورد پروفایل کاربر"""
    query = update.callback_query
    if context and getattr(context, "user_data", None) is not None:
        context.user_data.pop("ae_input", None)

    tg_user = update.effective_user
    user = await db.get_user(tg_user.id) if tg_user else None
    if user is None:
        await query.answer("ابتدا ربات را با /start راه‌اندازی کنید.", show_alert=True)
        return

    text, markup = await render_user_profile_for_user(tg_user, user)
    try:
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise
    await query.answer()
