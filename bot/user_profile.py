"""
داشبورد کاربری و سطح وفاداری («پروفایل من») + درخواست ارتقا، فروشگاه امتیاز و معرفی دوستان (Phase 6B)
"""

from __future__ import annotations

import html
import logging
from datetime import datetime, timezone
from typing import AbstractSet, Callable
from urllib.parse import quote

from telegram import InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from bot.subscription import check_subscription
from bot.ui_theme import styled_button
from core import entitlements, loyalty
from core.economy_config import (
    AI_TOKEN_COIN_PRICE,
    get_tier_economy,
    tehran_day_key,
    tier_order_from_slug,
)
from core.feature_registry import get_feature, is_core_feature
from database import db

logger = logging.getLogger("bot.user_profile")

_ADMIN_ONLY_FEATURES: frozenset[str] = frozenset({"emoji_id"})
_UPGRADE_NOTIFIER: Callable | None = None

_GAME_LABELS_FA: dict[str, str] = {
    "dice": "🎲 تاس",
    "dart": "🎯 دارت",
    "basketball": "🏀 بسکتبال",
    "football": "⚽ فوتبال",
    "bowling": "🎳 بولینگ",
    "slot": "🎰 اسلات",
    "slots": "🎰 اسلات",
    "guess": "🔢 حدس عدد",
    "rps": "✂️ سنگ‌کاغذقیچی",
    "spyfall": "🕵️ جاسوس کیه؟",
    "tod": "🔥 جرأت یا حقیقت",
    "c4": "🔴 چهار در یک ردیف",
    "mines": "💣 مین‌روب شرطی",
    "trivia": "🧠 کوییز",
    "duel": "⚔️ دوئل",
}


def register_upgrade_notifier(fn: Callable | None) -> None:
    """ثبت هوک اختیاری اطلاع‌رسانی ارتقای سطح به ادمین بدون ایمپورت چرخشی."""
    global _UPGRADE_NOTIFIER
    _UPGRADE_NOTIFIER = fn


async def _notify_pending_upgrade(bot, req_info: dict) -> None:
    if bot is None:
        return
    try:
        notifier = _UPGRADE_NOTIFIER
        if notifier is None:
            from bot.admin_entitlements import notify_admins_upgrade_request
            notifier = notify_admins_upgrade_request
        await notifier(bot, req_info)
    except Exception as exc:
        logger.warning(f"Admin upgrade notification skipped: {exc}")


def _progress_bar(percent: int, width: int = 10) -> str:
    p = max(0, min(100, int(percent)))
    filled = round(p * width / 100)
    return ("█" * filled) + ("░" * (width - filled))


def _game_label(game_key: str) -> str:
    label = _GAME_LABELS_FA.get(str(game_key).lower())
    if label:
        return label
    return f"🎮 {html.escape(str(game_key))}"


async def _safe_edit(
    query,
    text: str,
    reply_markup: InlineKeyboardMarkup,
    *,
    disable_web_page_preview: bool = True,
) -> None:
    try:
        await query.edit_message_text(
            text,
            parse_mode="HTML",
            reply_markup=reply_markup,
            disable_web_page_preview=disable_web_page_preview,
        )
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise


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
    pending_reserved = int(summary.get("pending_points_reserved") or 0)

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
        f"🪙 موجودی سکه: <b>{lp:,} سکه</b>  |  ⚡ سکه فعالیت: <b>{act_total:,}</b>",
    ]

    if next_tier:
        nxt_badge = html.escape(str(next_tier.get("badge") or ""))
        nxt_title = html.escape(str(next_tier.get("title_fa") or ""))
        lines.append(
            f"📈 پیشرفت تا {nxt_badge} <b>{nxt_title}</b>: "
            f"<code>[{bar}]</code> <b>{progress_pct}%</b>"
        )
        lines.append(f"🎯 سکه باقی‌مانده: <b>{points_needed:,}</b>")
    else:
        lines.append(f"👑 پیشرفت: <code>[{bar}]</code> <b>100%</b> (بالاترین سطح)")

    if pending_tier_title_fa:
        safe_pending = html.escape(str(pending_tier_title_fa))
        if pending_reserved > 0:
            lines.append(
                f"⏳ در انتظار تایید ادمین برای ارتقا به «<b>{safe_pending}</b>» ({pending_reserved:,} سکه رزرو شده)"
            )
        else:
            lines.append(f"⏳ درخواست ارتقاء به سطح <b>{safe_pending}</b> در انتظار تایید ادمین است.")

    lines.extend([
        "",
        f"📆 سابقه وفاداری: <b>{months}</b> ماه  |  🔥 استریک تمدید: <b>{streak}</b>  |  🤝 دعوت‌ها: <b>{referrals}</b>",
    ])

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


def profile_kb(
    *,
    can_request_upgrade: bool = False,
    next_tier_title_fa: str = "",
    next_tier_cost: int = 0,
    purchasable_count: int = 0,
) -> InlineKeyboardMarkup:
    rows: list[list] = []
    if can_request_upgrade and next_tier_title_fa:
        rows.append([
            styled_button(
                f"⬆️ درخواست ارتقا به «{next_tier_title_fa}» (🪙 {int(next_tier_cost):,} سکه)",
                callback_data="up:upg",
                style="success",
            )
        ])
    shop_lbl = (
        f"🛒 فروشگاه سکه ({int(purchasable_count):,})"
        if purchasable_count > 0
        else "🛒 فروشگاه سکه و توکن"
    )
    rows.append([
        styled_button(
            shop_lbl,
            callback_data="up:shop",
            style="primary",
        )
    ])
    rows.append([styled_button("👤 پروفایل کاربری / ویرایش", callback_data="pf:open", style="primary")])
    rows.append([styled_button("🤝 دعوت دوستان", callback_data="up:ref", style="primary")])
    rows.append([
        styled_button("🔄 بروزرسانی", callback_data="user_profile"),
        styled_button("🎓 راهنمای شروع", callback_data="ob:replay"),
    ])
    rows.append([styled_button("🔙 بازگشت به منوی اصلی", callback_data="back_main")])
    return InlineKeyboardMarkup(rows)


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
        pending_title_fa = str(tier_row["title_fa"]) if (tier_row and tier_row.get("title_fa")) else "سطح بعدی"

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
    next_tier = summary.get("next_tier") or {}
    kb = profile_kb(
        can_request_upgrade=bool(summary.get("can_request_upgrade")),
        next_tier_title_fa=str(next_tier.get("title_fa") or ""),
        next_tier_cost=int(summary.get("next_tier_upgrade_cost") or 0),
        purchasable_count=int(summary.get("purchasable_features_count") or 0),
    )
    return text, kb


async def _build_point_shop_view(db_user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    u_fresh = await db.get_user_by_id(db_user_id) or {}
    lp = int(u_fresh.get("loyalty_points") or 0)
    ai_tokens = int(u_fresh.get("ai_tokens") or 0)
    tier_slug = str(u_fresh.get("tier_slug") or "starter")
    tier_row = await db.get_tier(tier_slug)
    tier_order = (
        int(tier_row["sort_order"])
        if isinstance(tier_row, dict) and tier_row.get("sort_order") is not None
        else tier_order_from_slug(tier_slug)
    )
    eco = get_tier_economy(tier_order)
    tok_cap = int(eco.ai_token_daily_buy_cap)
    day_key = tehran_day_key()
    used_today = (
        int(u_fresh.get("ai_token_shop_count") or 0)
        if str(u_fresh.get("ai_token_shop_day") or "") == day_key
        else 0
    )
    tok_remaining = max(0, tok_cap - used_today)
    ai_prompt_ok = await entitlements.is_feature_allowed(db_user_id, "ai_prompt")

    items = await entitlements.list_purchasable_features(db_user_id)
    lines = [
        "🛒 <b>فروشگاه سکه</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"🪙 موجودی قابل خرج شما: <b>{lp:,} سکه</b>",
        "",
    ]
    rows: list[list] = []
    if items:
        lines.append("🔓 <b>قابلیت‌های قابل باز کردن:</b>")
        for item in items:
            fkey = str(item["feature_key"])
            title = str(item["title_fa"])
            cost = int(item.get("unlock_point_cost") or 0)
            affordable = lp >= cost and cost > 0
            rows.append([
                styled_button(
                    f"🔓 {title} — 🪙 {cost:,} سکه",
                    callback_data=f"up:buy:{fkey}",
                    style="primary" if affordable else None,
                )
            ])
    else:
        lines.append("✅ در سطح فعلی همه قابلیت‌های سکه‌ای شما باز هستند.")

    lines.extend([
        "",
        "🤖 <b>تبدیل سکه به توکن هوش مصنوعی</b>",
        f"💳 موجودی توکن فعلی: <b>{ai_tokens:,}</b>  |  💰 قیمت: <b>{AI_TOKEN_COIN_PRICE:,} سکه / توکن</b>",
    ])
    if tok_cap <= 0:
        lines.append("🔒 خرید توکن هوش مصنوعی از سطح ۲ فعال میشه")
    else:
        lines.append(f"📊 سهمیه باقی‌مانده امروز: <b>{tok_remaining}/{tok_cap}</b> توکن")
        if tok_remaining == 0:
            lines.append("⏳ سهمیه خرید امروزت تکمیل شده — ریست در ۰۰:۰۰ تهران")
        else:
            rows.append([
                styled_button(
                    f"🪙 خرید ۱ توکن هوش مصنوعی ({AI_TOKEN_COIN_PRICE:,} سکه)",
                    callback_data="up:buy_tok:1",
                    style="primary" if lp >= AI_TOKEN_COIN_PRICE else None,
                )
            ])
            if tok_remaining >= 3 and lp >= (AI_TOKEN_COIN_PRICE * 3):
                rows.append([
                    styled_button(
                        f"🪙 خرید ۳ توکن هوش مصنوعی ({AI_TOKEN_COIN_PRICE * 3:,} سکه)",
                        callback_data="up:buy_tok:3",
                        style="success",
                    )
                ])
    if not ai_prompt_ok:
        lines.append("💡 مصرف توکن پس از فعال بودن قابلیت پرامپت هوش مصنوعی انجام میشه")

    rows.append([styled_button("🔙 بازگشت به پروفایل", callback_data="user_profile")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def _resolve_bot_username(context: ContextTypes.DEFAULT_TYPE | None) -> str | None:
    bot = getattr(context, "bot", None) if context else None
    if bot is None:
        return None
    uname = getattr(bot, "username", None)
    if not uname:
        try:
            me = await bot.get_me()
            uname = getattr(me, "username", None)
        except Exception as exc:
            logger.debug(f"get_me username failed: {exc}")
            uname = None
    return str(uname).lstrip("@") if uname else None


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
    if bool(user.get("is_banned")):
        await query.answer("⛔ حساب شما مسدود است.", show_alert=True)
        return

    text, markup = await render_user_profile_for_user(tg_user, user)
    await _safe_edit(query, text, markup)
    await query.answer()


async def cb_user_profile_actions(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """مسیریاب دکمه‌های ارتقا، فروشگاه امتیاز و معرفی دوستان (up:*)."""
    query = update.callback_query
    if not query:
        return
    if context and getattr(context, "user_data", None) is not None:
        context.user_data.pop("ae_input", None)
        context.user_data.pop("bc_draft", None)

    tg_user = update.effective_user
    user = await db.get_user(tg_user.id) if tg_user else None
    if user is None:
        await query.answer("ابتدا ربات را با /start راه‌اندازی کنید.", show_alert=True)
        return
    if bool(user.get("is_banned")):
        await query.answer("⛔ حساب شما مسدود است.", show_alert=True)
        return

    db_user_id = int(user["id"])
    data = query.data or ""
    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else ""

    # ── درخواست ارتقا: پیش‌نمایش تایید ──
    if action == "upg":
        summary = await loyalty.get_user_profile_summary(db_user_id)
        next_tier = summary.get("next_tier")
        if not summary.get("can_request_upgrade") or not next_tier:
            await query.answer("در حال حاضر امکان ثبت درخواست ارتقا وجود ندارد.", show_alert=True)
            txt, mk = await render_user_profile_for_user(tg_user, user)
            await _safe_edit(query, txt, mk)
            return

        nxt_title = html.escape(str(next_tier.get("title_fa") or ""))
        cost = int(summary.get("next_tier_upgrade_cost") or 0)
        lp = int(summary.get("loyalty_points") or 0)
        appr_note = (
            "این سطح پس از ثبت، برای بررسی و تایید به ادمین ارسال می‌شود (سکه شما تا زمان بررسی رزرو می‌ماند)."
            if bool(next_tier.get("requires_admin_approval", True))
            else "این سطح بلافاصله و به صورت خودکار فعال خواهد شد."
        )
        text = (
            "⬆️ <b>تایید ارتقای سطح وفاداری</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"آیا مایل به ارتقا به سطح «<b>{nxt_title}</b>» با هزینه <b>🪙 {cost:,} سکه</b> هستید؟\n\n"
            f"🪙 موجودی فعلی شما: <b>{lp:,} سکه</b>\n"
            f"📌 {appr_note}"
        )
        kb = InlineKeyboardMarkup([
            [styled_button("✅ تایید و ثبت درخواست", callback_data="up:upgc", style="success")],
            [styled_button("🔙 انصراف", callback_data="user_profile")],
        ])
        await query.answer()
        await _safe_edit(query, text, kb)
        return

    # ── اجرای ارتقای سطح ──
    if action == "upgc":
        try:
            res = await loyalty.request_tier_upgrade(db_user_id)
        except ValueError as exc:
            await query.answer(str(exc), show_alert=True)
            u_fresh = await db.get_user_by_id(db_user_id) or user
            txt, mk = await render_user_profile_for_user(tg_user, u_fresh)
            await _safe_edit(query, txt, mk)
            return

        if res.get("status") == "auto_approved":
            tier_row = await db.get_tier(str(res.get("to_tier") or ""))
            to_title = html.escape(str((tier_row or {}).get("title_fa") or res.get("to_tier") or ""))
            unlocked_lines = []
            for key in (res.get("newly_unlocked") or []):
                meta = get_feature(key)
                if meta and meta.key not in _ADMIN_ONLY_FEATURES:
                    unlocked_lines.append(f"• {html.escape(meta.title_fa)}")
            lines = [
                f"🎉 <b>تبریک! به سطح «{to_title}» ارتقا یافتید.</b>",
                f"🪙 سکه باقی‌مانده: <b>{int(res.get('remaining_points') or 0):,}</b>",
            ]
            if unlocked_lines:
                lines.append("")
                lines.append("🔓 <b>قابلیت‌های جدید بازشده:</b>")
                lines.extend(unlocked_lines)
            toks = int(res.get("tokens_awarded") or 0)
            if toks > 0:
                lines.append("")
                lines.append(f"🪙 <b>+{toks:,} توکن ویژه</b> به حساب شما اضافه شد!")
            kb = InlineKeyboardMarkup([
                [styled_button("🔙 بازگشت به پروفایل", callback_data="user_profile")],
            ])
            await query.answer("🎉 ارتقای سطح با موفقیت انجام شد!")
            await _safe_edit(query, "\n".join(lines), kb)
            return

        # حالت نیازمند تایید ادمین
        req_dict = dict(res.get("request") or {})
        req_dict.setdefault("telegram_id", user.get("telegram_id"))
        req_dict.setdefault("first_name", user.get("first_name"))
        req_dict.setdefault("username", user.get("username"))
        await _notify_pending_upgrade(getattr(context, "bot", None), req_dict)

        reserved = int(res.get("points_reserved") or 0)
        rem = int(res.get("remaining_points") or 0)
        text = (
            "✅ <b>درخواست ارتقای سطح ثبت شد!</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"🔒 مقدار <b>🪙 {reserved:,} سکه</b> تا زمان بررسی ادمین رزرو شد.\n"
            f"🪙 موجودی قابل استفاده: <b>{rem:,} سکه</b>\n\n"
            "پس از بررسی، نتیجه فوراً به شما اطلاع داده می‌شود."
        )
        kb = InlineKeyboardMarkup([
            [styled_button("🔙 بازگشت به پروفایل", callback_data="user_profile")],
        ])
        await query.answer("✅ درخواست ارتقا ثبت شد")
        await _safe_edit(query, text, kb)
        return

    # ── فروشگاه امتیاز ──
    if action == "shop":
        await query.answer()
        text, kb = await _build_point_shop_view(db_user_id)
        await _safe_edit(query, text, kb)
        return

    if action == "buy" and len(parts) >= 3:
        fkey = parts[2]
        meta = get_feature(fkey)
        items = await entitlements.list_purchasable_features(db_user_id)
        item = next((i for i in items if i["feature_key"] == fkey), None)
        if not meta or is_core_feature(fkey) or fkey in _ADMIN_ONLY_FEATURES or item is None:
            await query.answer("این قابلیت هم‌اکنون در فروشگاه قابل خرید نیست.", show_alert=True)
            text, kb = await _build_point_shop_view(db_user_id)
            await _safe_edit(query, text, kb)
            return

        u_fresh = await db.get_user_by_id(db_user_id) or user
        lp = int(u_fresh.get("loyalty_points") or 0)
        cost = int(item.get("unlock_point_cost") or 0)
        text = (
            "🛒 <b>تایید خرید قابلیت با سکه</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"🔓 قابلیت: <b>{html.escape(meta.title_fa)}</b>\n"
            f"🪙 هزینه: <b>{cost:,} سکه</b>\n"
            f"💳 موجودی شما: <b>{lp:,} سکه</b>\n\n"
            "پس از خرید، این قابلیت برای همیشه در سطح فعلی و بالاتر فعال می‌شود."
        )
        kb = InlineKeyboardMarkup([
            [styled_button("✅ تایید خرید", callback_data=f"up:buyc:{fkey}", style="success")],
            [styled_button("🔙 بازگشت", callback_data="up:shop")],
        ])
        await query.answer()
        await _safe_edit(query, text, kb)
        return

    if action == "buyc" and len(parts) >= 3:
        fkey = parts[2]
        meta = get_feature(fkey)
        if not meta or is_core_feature(fkey) or fkey in _ADMIN_ONLY_FEATURES:
            await query.answer("❌ قابلیت نامعتبر است.", show_alert=True)
            text, kb = await _build_point_shop_view(db_user_id)
            await _safe_edit(query, text, kb)
            return
        try:
            res = await loyalty.purchase_locked_feature(db_user_id, fkey)
        except ValueError as exc:
            await query.answer(str(exc), show_alert=True)
            text, kb = await _build_point_shop_view(db_user_id)
            await _safe_edit(query, text, kb)
            return

        rem = int(res.get("remaining_points") or 0)
        more_items = await entitlements.list_purchasable_features(db_user_id)
        rows: list[list] = []
        if more_items:
            rows.append([styled_button("🛒 ادامه فروشگاه", callback_data="up:shop", style="primary")])
        rows.append([styled_button("🔙 بازگشت به پروفایل", callback_data="user_profile")])

        text = (
            f"✅ قابلیت «<b>{html.escape(meta.title_fa)}</b>» با موفقیت باز شد!\n"
            f"(سکه باقی‌مانده: <b>🪙 {rem:,}</b>)"
        )
        await query.answer(f"✅ {meta.title_fa} فعال شد!")
        await _safe_edit(query, text, InlineKeyboardMarkup(rows))
        return

    if action == "buy_tok" and len(parts) >= 3:
        try:
            qty = int(parts[2])
        except ValueError:
            await query.answer("❌ تعداد نامعتبر است.", show_alert=True)
            return
        res = await loyalty.purchase_ai_tokens_with_coins(tg_user.id, qty)
        if res.get("ok"):
            await query.answer(
                f"✅ {res['qty']} توکن اضافه شد! (موجودی: {res['new_balance']:,} سکه)",
                show_alert=False,
            )
        else:
            err = res.get("error")
            if err == "tier_locked":
                await query.answer("🔒 خرید توکن هوش مصنوعی از سطح ۲ فعال میشه.", show_alert=True)
            elif err == "daily_token_cap_reached":
                await query.answer("⏳ سهمیه خرید امروزت تکمیل شده — ریست در ۰۰:۰۰ تهران.", show_alert=True)
            elif err == "insufficient_balance":
                await query.answer(
                    f"❌ سکه کافی نداری! ({int(res.get('required') or AI_TOKEN_COIN_PRICE):,} سکه لازمه)",
                    show_alert=True,
                )
            else:
                await query.answer("❌ خرید ناموفق بود.", show_alert=True)
        text, kb = await _build_point_shop_view(db_user_id)
        await _safe_edit(query, text, kb)
        return

    # ── دعوت دوستان ──
    if action == "ref":
        u_fresh = await db.get_user_by_id(db_user_id) or user
        month_key = datetime.now(timezone.utc).strftime("%Y-%m")
        stats = await db.get_referral_stats(db_user_id, month_key)
        rules = await loyalty.get_loyalty_rules()
        ref_pts = int(rules.get("referral_points") or 0)
        pub_id = str(u_fresh.get("public_id") or "").strip()
        ref_token = pub_id if pub_id else str(db_user_id)
        bot_username = await _resolve_bot_username(context)

        summary_card = (
            "<blockquote>"
            f"🎁 تکمیل پروفایل دوستت: <b>+{loyalty.REFERRAL_PROFILE_REFERRER_BONUS} سکه</b> برای تو و "
            f"<b>+{loyalty.REFERRAL_PROFILE_INVITEE_BONUS} سکه</b> برای دوستت "
            f"(سهمیه این ماه: <b>{stats['monthly_profile_used']}/{loyalty.REFERRAL_PROFILE_MONTHLY_CAP}</b>)\n"
            f"💎 اولین خرید اشتراک دوستت: <b>+{ref_pts:,} سکه</b> (نامحدود)\n"
            f"👥 دعوت‌شده: <b>{stats['total_invited']:,}</b> | "
            f"✅ پروفایل کامل: <b>{stats['profile_completed_count']:,}</b> | "
            f"💎 خریدار: <b>{stats['paid_converted_count']:,}</b>"
            "</blockquote>"
        )

        if not bot_username:
            text = (
                "🤝 <b>دعوت دوستان و کسب سکه</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"{summary_card}\n\n"
                "⚠️ در حال حاضر یوزرنیم ربات در دسترس نیست؛ لطفاً کمی بعد دوباره تلاش کنید."
            )
            kb = InlineKeyboardMarkup([
                [styled_button("🔙 بازگشت به پروفایل", callback_data="user_profile")],
            ])
            await query.answer()
            await _safe_edit(query, text, kb)
            return

        invite_link = f"https://t.me/{bot_username}?start=ref_{ref_token}"
        share_msg = (
            f"با لینک زیر وارد ربات شو، پروفایلت رو تکمیل کن و "
            f"{loyalty.REFERRAL_PROFILE_INVITEE_BONUS} سکه هدیه دعوت (+۱۰۰ سکه تکمیل پروفایل) و ۷ روز تست رایگان بگیر!"
        )
        share_url = f"https://t.me/share/url?url={quote(invite_link, safe='')}&text={quote(share_msg, safe='')}"
        text = (
            "🤝 <b>دعوت دوستان و کسب سکه</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"🔗 لینک اختصاصی دعوت شما (برای کپی لمس کنید):\n<code>{html.escape(invite_link)}</code>\n\n"
            f"{summary_card}"
        )
        kb = InlineKeyboardMarkup([
            [styled_button("📤 اشتراک‌گذاری لینک دعوت", url=share_url, style="success")],
            [styled_button("🔙 بازگشت به پروفایل", callback_data="user_profile")],
        ])
        await query.answer()
        await _safe_edit(query, text, kb)
        return

    await query.answer("❌ دستور نامعتبر", show_alert=True)
