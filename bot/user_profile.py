"""
داشبورد کاربری و سطح وفاداری («پروفایل من») + درخواست ارتقا، فروشگاه امتیاز و معرفی دوستان (Phase 6B)
"""

from __future__ import annotations

import html
import logging
import re
from datetime import datetime, timezone
from typing import AbstractSet, Callable
from urllib.parse import quote

from telegram import (
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputTextMessageContent,
    LinkPreviewOptions,
    Update,
)
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from bot.inline_panel_kit import resolve_inline_actor
from bot.subscription import check_subscription
from bot.ui_theme import styled_button
from core import channel_missions, entitlements, loyalty, missions, runtime
from core.betting_engine import get_session_lock
from core.economy_config import (
    AI_TOKEN_COIN_PRICE,
    MISSION_SPECS_BY_KEY,
    get_tier_economy,
    tehran_day_key,
    tier_order_from_slug,
)
from core.economy_settings import (
    effective_int,
    get_economy_state,
    tier_economy_from_snapshot,
)
from core.error_messages import humanize_toast, safe_user_error_text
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
    "blackjack": "🃏 بلک‌جک",
    "hilo": "📈 بالا یا پایین",
    "bridge": "🌉 پل شیشه‌ای",
    "glass_bridge": "🌉 پل شیشه‌ای",
    "penalty": "⚽ پنالتی شرطی",
    "roulette": "🔫 رولت روسی",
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
    context: ContextTypes.DEFAULT_TYPE | None = None,
    answer_not_modified: str | None = None,
) -> bool:
    try:
        await query.edit_message_text(
            text,
            parse_mode="HTML",
            reply_markup=reply_markup,
            disable_web_page_preview=disable_web_page_preview,
        )
        return True
    except BadRequest as exc:
        low = str(exc).lower()
        if "not modified" in low:
            if answer_not_modified:
                try:
                    await query.answer(answer_not_modified)
                except Exception:
                    pass
            return False
        if "message to edit not found" in low:
            return False
        if "no text in the message" in low or "there is no text" in low or "message can't be edited" in low:
            msg = getattr(query, "message", None)
            chat_id = getattr(msg, "chat_id", None) or getattr(getattr(query, "from_user", None), "id", None)
            if msg is not None and hasattr(msg, "delete"):
                try:
                    await msg.delete()
                except BadRequest:
                    pass
                except Exception:
                    pass
            bot = getattr(context, "bot", None) if context else None
            if bot is not None and hasattr(bot, "send_message") and chat_id is not None:
                await bot.send_message(
                    chat_id=int(chat_id),
                    text=text,
                    parse_mode="HTML",
                    reply_markup=reply_markup,
                    disable_web_page_preview=disable_web_page_preview,
                )
                return True
            if msg is not None and hasattr(msg, "reply_text"):
                await msg.reply_text(
                    text,
                    parse_mode="HTML",
                    reply_markup=reply_markup,
                    disable_web_page_preview=disable_web_page_preview,
                )
                return True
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
    """قالب‌بندی متن HTML داشبورد «پروفایل من» بدون افشای فیچرهای قفل‌شده و ایمن تا ۱۰۲۴ کاراکتر."""
    first_name = getattr(tg_user, "first_name", None) or user.get("first_name") or "کاربر"
    raw_name = str(first_name).strip() or "کاربر"
    if len(raw_name) > 36:
        raw_name = raw_name[:35] + "…"
    username = getattr(tg_user, "username", None) or user.get("username")
    safe_name = html.escape(raw_name)
    user_line = f"<b>{safe_name}</b>"
    if username:
        raw_un = str(username).lstrip("@").strip()
        if len(raw_un) > 28:
            raw_un = raw_un[:27] + "…"
        if raw_un:
            user_line += f" (@{html.escape(raw_un)})"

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
    daily_earned = int(summary.get("daily_game_earned") or 0)
    daily_cap = int(summary.get("daily_game_cap") or 0)
    bonus_cap = int(
        summary.get("daily_game_bonus_cap")
        if summary.get("daily_game_bonus_cap") is not None
        else (summary.get("bonus_cap") or 0)
    )
    games = list(summary.get("games") or [])[:6]
    lines.extend([
        "",
        f"🎮 آمار بازی‌ها: <b>{total_played:,}</b> بازی  |  🏆 برد: <b>{total_won:,}</b>",
    ])
    if daily_cap > 0:
        cap_line = f"🪙 سقف بازی امروز: <b>{daily_earned:,} از {daily_cap:,} سکه</b>"
        if bonus_cap > 0:
            cap_line += f" (+{bonus_cap:,} بوست امروز)"
        lines.append(cap_line)
    if games:
        for g in games:
            lbl = _game_label(g.get("game_key", ""))
            plays = int(g.get("plays_count") or 0)
            wins = int(g.get("wins_count") or 0)
            lines.append(f"   • {lbl}: {plays:,} بازی ({wins:,} برد)")
    else:
        lines.append("   • هنوز بازی ثبت نشده است.")

    while len("\n".join(lines)) > 1024 and len(lines) > 1 and lines[-1].startswith("   • "):
        lines.pop()

    return "\n".join(lines)


def profile_kb(
    *,
    can_request_upgrade: bool = False,
    next_tier_title_fa: str = "",
    next_tier_cost: int = 0,
    purchasable_count: int = 0,
    claimable_missions_count: int = 0,
    has_account: bool = False,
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
    mis_lbl = (
        f"🎯 ماموریت‌ها ({int(claimable_missions_count):,})"
        if claimable_missions_count > 0
        else "🎯 ماموریت‌ها"
    )
    rows.append([
        styled_button(
            mis_lbl,
            callback_data="up:missions",
            style="success" if claimable_missions_count > 0 else "primary",
        )
    ])
    rows.append([styled_button("🪪 اطلاعات کاربری", callback_data="pf:open", style="primary")])
    rows.append([styled_button("🤝 دعوت دوستان", callback_data="up:ref", style="primary")])
    rows.append([
        styled_button("🔄 بروزرسانی", callback_data="user_profile"),
        styled_button("🎓 راهنمای شروع", callback_data="ob:replay"),
    ])
    if has_account:
        rows.append([styled_button("🔌 قطع اکانت", callback_data="disconnect", style="danger")])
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

    claimable_missions_count = 0
    tg_id_val = getattr(tg_user, "id", None) or user.get("telegram_id")
    if tg_id_val is not None:
        try:
            ms_snap = await missions.get_user_missions_snapshot(int(tg_id_val))
            if ms_snap.get("ok"):
                claimable_missions_count = int(ms_snap.get("claimable_count") or 0)
        except Exception as exc:
            logger.debug(f"missions snapshot badge skipped: {exc}")

    text = format_user_profile_card(
        tg_user,
        user,
        summary,
        allowed,
        has_active_sub=has_sub,
        pending_tier_title_fa=pending_title_fa,
        prompt_costs=prompt_costs,
    )
    from core import access as _access
    has_account = _access.is_session_usable(await db.get_session(db_user_id))
    next_tier = summary.get("next_tier") or {}
    kb = profile_kb(
        can_request_upgrade=bool(summary.get("can_request_upgrade")),
        next_tier_title_fa=str(next_tier.get("title_fa") or ""),
        next_tier_cost=int(summary.get("next_tier_upgrade_cost") or 0),
        purchasable_count=int(summary.get("purchasable_features_count") or 0),
        claimable_missions_count=claimable_missions_count,
        has_account=has_account,
    )
    return text, kb


async def render_missions_view(telegram_id: int) -> tuple[str, InlineKeyboardMarkup]:
    """رندر کارت و دکمه‌های بخش ماموریت‌های روزانه و دستاوردهای یک‌باره (`up:missions`)."""
    snap = await missions.get_user_missions_snapshot(int(telegram_id))
    if not snap.get("ok"):
        err = snap.get("error")
        err_txt = (
            "⛔ حساب کاربری شما در حال حاضر مسدود است."
            if err == "user_banned"
            else "⚠️ ابتدا ربات را با /start راه‌اندازی کنید."
        )
        kb_err = InlineKeyboardMarkup([
            [styled_button("🔙 بازگشت", callback_data="up:home")],
        ])
        return err_txt, kb_err

    if not snap.get("missions_enabled", True):
        text = (
            "🎯 <b>ماموریت‌ها و دستاوردها</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "⛔ بخش ماموریت‌ها موقتاً توسط مدیریت غیرفعال شده است."
        )
        return text, InlineKeyboardMarkup([[styled_button("🔙 بازگشت", callback_data="up:home")]])

    tier_order = int(snap.get("tier_order") or 1)
    safe_tier = html.escape(str(snap.get("tier_title_fa") or f"سطح {tier_order}"))
    points_earned = int(snap.get("points_earned") or 0)
    effective_cap = int(snap.get("effective_daily_cap") or 0)
    bonus_cap = int(snap.get("bonus_cap") or 0)
    boost_seg = f" (+{bonus_cap:,} بوست امروز)" if bonus_cap > 0 else ""

    lines = [
        "🎯 <b>ماموریت‌های امروز و دستاوردها</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"🏅 سطح فعلی: <b>{safe_tier}</b>",
        f"🪙 سقف بازی امروز: <b>{points_earned:,} از {effective_cap:,} سکه</b>{boost_seg}",
        "⏰ ریست روزانه: <b>۰۰:۰۰ تهران</b>",
        "",
        "📅 <b>ماموریت‌های روزانه:</b>",
    ]

    rows: list[list] = []
    for item in snap.get("daily") or []:
        icon = "✅" if item.get("claimed") else ("🎁" if item.get("claimable") else "⏳")
        safe_t = html.escape(str(item.get("title_fa") or ""))
        prog = int(item.get("progress") or 0)
        targ = int(item.get("target") or 1)
        coins_r = int(item.get("coins_reward") or 0)
        boost_r = int(item.get("cap_boost") or 0)
        lines.append(
            f"{icon} {safe_t} ({prog:,} از {targ:,}) ← +{coins_r:,} سکه و +{boost_r:,} سقف"
        )
        if item.get("can_checkin"):
            rows.append([
                styled_button(
                    f"☀️ ثبت حضور روزانه (+{coins_r:,} سکه و +{boost_r:,} سقف)",
                    callback_data="up:mis_checkin",
                    style="success",
                )
            ])
        elif item.get("claimable"):
            mkey = str(item.get("key") or "")
            rows.append([
                styled_button(
                    f"🎁 دریافت: {item.get('title_fa')}",
                    callback_data=f"up:mis_claim:{mkey}",
                    style="success",
                )
            ])

    lines.extend(["", "🏆 <b>دستاوردهای یک‌باره:</b>"])
    for item in snap.get("milestones") or []:
        icon = "✅" if item.get("claimed") else ("🎁" if item.get("claimable") else "⏳")
        safe_t = html.escape(str(item.get("title_fa") or ""))
        prog = int(item.get("progress") or 0)
        targ = int(item.get("target") or 1)
        coins_r = int(item.get("coins_reward") or 0)
        lines.append(f"{icon} {safe_t} ({prog:,} از {targ:,}) ← +{coins_r:,} سکه")
        if item.get("claimable"):
            mkey = str(item.get("key") or "")
            rows.append([
                styled_button(
                    f"🎁 دریافت: {item.get('title_fa')}",
                    callback_data=f"up:mis_claim:{mkey}",
                    style="success",
                )
            ])

    ch_missions = snap.get("channel_missions") or []
    if ch_missions:
        lines.extend(["", "📢 <b>ماموریت‌های کانال رسمی:</b>"])
        for ch_item in ch_missions:
            ch_key = str(ch_item.get("key") or "")
            ch_coins = int(ch_item.get("coins_reward") or 0)
            ch_claimed = bool(ch_item.get("claimed"))
            ch_url = ch_item.get("url")
            if ch_key == channel_missions.CHANNEL_JOIN_KEY:
                label = f"📢 عضویت در کانال (+{ch_coins:,}🪙)"
                state_txt = "✅ دریافت شده" if ch_claimed else "⏳ آماده بررسی"
                lines.append(f"{'✅' if ch_claimed else '📢'} {label} — {state_txt}")
                if not ch_claimed:
                    if ch_url:
                        rows.append([styled_button("📢 ورود به کانال", url=ch_url, style="primary")])
                    rows.append([
                        styled_button(
                            "✅ بررسی و دریافت جایزه",
                            callback_data="mission:ch_join:menu",
                            style="success",
                        )
                    ])
            elif ch_key == channel_missions.CHANNEL_BOOST_KEY:
                label = f"🚀 بوست کانال (+{ch_coins:,}🪙)"
                state_txt = "✅ دریافت شده" if ch_claimed else "⏳ آماده بررسی"
                lines.append(f"{'✅' if ch_claimed else '🚀'} {label} — {state_txt}")
                if not ch_claimed:
                    if ch_url:
                        rows.append([styled_button("⚡ بوست کانال", url=ch_url, style="primary")])
                    rows.append([
                        styled_button(
                            "✅ بررسی و دریافت جایزه",
                            callback_data="mission:ch_boost:menu",
                            style="success",
                        )
                    ])

    rows.append([
        styled_button("🔄 بروزرسانی", callback_data="up:missions"),
        styled_button("🔙 بازگشت", callback_data="up:home"),
    ])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def build_promo_start_prompt_card(
    telegram_id: int,
) -> tuple[str, InlineKeyboardMarkup] | None:
    """کارت غیرمسدودکننده دعوت به عضویت در کانال هنگام /start عادی یا رفرال."""
    state = await channel_missions.get_user_channel_mission_state(int(telegram_id))
    if (
        not state.get("ok")
        or not state.get("missions_enabled")
        or not state.get("channel_id")
        or state.get("join_claimed")
    ):
        return None

    reward = int(state.get("join_reward") or channel_missions.DEFAULT_JOIN_REWARD)
    join_url = state.get("join_url")
    if join_url:
        hint = "ابتدا وارد کانال شوید و سپس دکمه‌ی زیر را بزنید:"
    else:
        hint = "پس از عضویت در کانال رسمی، دکمه‌ی زیر را بزنید:"

    text = (
        "📢 <b>ماموریت ویژه عضویت در کانال!</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"با عضویت در کانال رسمی <b>Xp</b>، <b>+{reward:,} 🪙 سکه</b> هدیه فوری دریافت کنید.\n\n"
        f"{hint}"
    )
    rows: list[list] = []
    if join_url:
        rows.append([styled_button("📢 ورود به کانال", url=join_url, style="primary")])
    rows.append([
        styled_button(
            "✅ عضو شدم، دریافت جایزه",
            callback_data="mission:ch_join:start",
            style="success",
        )
    ])
    return text, InlineKeyboardMarkup(rows)


async def cb_channel_mission(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """هندلر بررسی و دریافت اتمیک جایزه عضویت و بوست کانال (`mission:ch_*`)."""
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

    data = str(query.data or "")
    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    source = parts[2] if len(parts) > 2 else "menu"
    if action == "ch_join" and source in ("menu", "start"):
        mkey = channel_missions.CHANNEL_JOIN_KEY
    elif action == "ch_boost" and source == "menu":
        mkey = channel_missions.CHANNEL_BOOST_KEY
    else:
        await query.answer("❌ دستور نامعتبر است.", show_alert=True)
        return

    bot_obj = getattr(context, "bot", None) if context else None
    async with get_session_lock(f"ch_mis:{tg_user.id}:{mkey}"):
        res = await channel_missions.claim_channel_mission(bot_obj, tg_user.id, mkey)
        if res.get("ok"):
            reward = int(res.get("coins_awarded") or 0)
            if source == "start":
                done_txt = f"✅ عضویت شما تایید شد و +{reward:,} سکه به حسابتان اضافه شد!"
                try:
                    await query.edit_message_text(done_txt, reply_markup=None)
                except BadRequest:
                    pass
            else:
                text, kb = await render_missions_view(tg_user.id)
                await _safe_edit(query, text, kb, context=context)
            await query.answer(
                _truncate_utf16(f"🎉 تبریک! +{reward:,} سکه به حسابتان اضافه شد!", 195),
                show_alert=True,
            )
            return

        err = res.get("error")
        if err == "already_claimed":
            if source == "start":
                try:
                    await query.edit_message_text(
                        "✅ جایزه عضویت در کانال قبلاً دریافت شده است.",
                        reply_markup=None,
                    )
                except BadRequest:
                    pass
            else:
                text, kb = await render_missions_view(tg_user.id)
                await _safe_edit(query, text, kb, context=context)
            await query.answer("جایزه این ماموریت قبلاً دریافت شده است.", show_alert=True)
            return

        if err == "not_verified":
            if mkey == channel_missions.CHANNEL_JOIN_KEY:
                msg = "❌ هنوز عضو کانال نشده‌اید! ابتدا در کانال عضو شوید و دوباره دکمه بررسی را بزنید."
            else:
                msg = "❌ هنوز کانال را بوست نکرده‌اید! ابتدا کانال را بوست کنید و دوباره دکمه بررسی را بزنید."
            await query.answer(_truncate_utf16(msg, 195), show_alert=True)
            return

        if err == "api_error":
            msg = str(
                res.get("message")
                or "⚠️ بررسی عضویت/بوست موقتاً ممکن نیست. لطفاً کمی بعد دوباره تلاش کنید."
            )
            await query.answer(_truncate_utf16(msg, 195), show_alert=True)
            return

        if err in ("missions_disabled", "channel_not_configured"):
            if source == "start":
                try:
                    await query.edit_message_text(
                        "⛔ این ماموریت در حال حاضر غیرفعال است.",
                        reply_markup=None,
                    )
                except BadRequest:
                    pass
            else:
                text, kb = await render_missions_view(tg_user.id)
                await _safe_edit(query, text, kb, context=context)
            await query.answer("⛔ این ماموریت در حال حاضر غیرفعال است.", show_alert=True)
            return

        await query.answer("❌ خطایی رخ داد؛ لطفاً کمی بعد دوباره تلاش کنید.", show_alert=True)


_SHOP_UNKNOWN_FALLBACK = "توضیحی برای این مورد ثبت نشده است."

SHOP_ITEM_DESCRIPTIONS: dict[str, str] = {
    "panel": "مدیریت مرکزی سلف‌بات با دستورهای .پنل، .روشن و .خاموش؛ کنترل وضعیت اتصال و تنظیم سریع پلاگین‌ها از داخل چت.",
    "help": "دسترسی کامل به راهنمای دستورهای ربات با .راهنما در هر چت؛ جستجو و مشاهده توضیح دقیق قابلیت‌ها به صورت پنل تعاملی.",
    "dice": "ارسال تاس با نتیجه دلخواه با دستور .تاس (۱ تا ۶)؛ مناسب سرگرمی و شوخی در چت‌ها بدون نیاز به خروج از گفتگو.",
    "heart_animation": "اجرای انیمیشن‌های زنده و متحرک در چت با .قلب و .گربه؛ ویرایش مرحله‌ای پیام برای ساخت افکت‌های چشم‌نواز.",
    "typing_animation": "نمایش انیمیشن تایپ حرف‌به‌حرف متن با دستور .بنویس؛ تبدیل پیام‌های معمولی به متن‌های پویا و جذاب.",
    "emoji_id": "استخراج آیدی دقیق ایموجی‌های پرمیوم با دستور .ایموجی برای استفاده در تنظیمات و شخصی‌سازی.",
    "translate": "ترجمه فوری متن و پیام‌های ریپلای‌شده با .ترجمه یا .tr؛ پشتیبانی از زبان‌های مختلف با انتخاب موتور ترجمه.",
    "inline_games": "اجرای بازی‌های گروهی و دونفره در چت مثل .بازی، .جاسوس، .دوز، .مین، .اسم فامیل و چالش‌های سکه و سرگرمی.",
    "save_from_link": "ذخیره محتوای کانال‌ها و چت‌های دارای محدودیت فوروارد با دستور .ذخیره؛ دریافت فایل و ارسال مستقیم به مقصد دلخواه.",
    "sticker_convert": "تبدیل سریع عکس و رسانه به استیکر یا تصویر قابل ذخیره با دستور .استیکر؛ کاربردی برای آرشیو و ارسال سریع.",
    "name_clock": "نمایش ساعت زنده در نام یا بیوی اکانت با .ساعت، همراه با تغییر فونت و تنظیم خودکار دقیقه‌ای.",
    "mute_user": "سایلنت کردن کاربر مزاحم در چت با دستور .سکوت (و مدیریت با .سکوت لیست و حذف)؛ پیام‌های فرد بی‌صدا یا پاک می‌شوند.",
    "whisper": "ارسال پیام مخفی (نجوا) در گروه با .نجوا که فقط مخاطب انتخاب‌شده می‌تواند متن آن را باز کند و بخواند.",
    "joiner": "عضویت خودکار در کانال‌ها و لینک‌های اجباری با .جوینر، ذخیره فایل ربات‌ها و خروج زمان‌بندی‌شده خودکار پس از دریافت محتوا.",
    "anti_delete": "ضبط و نگهداری پیام‌های حذف‌شده در چت‌های مجاز؛ اگر کاربری پیامی را پاک کند، نسخه‌ای در مسیر ذخیره شما نگه می‌دارد.",
    "anti_edit": "ثبت تاریخچه پیام‌های ویرایش‌شده؛ پیش و پس از تغییر پیام را ذخیره می‌کند تا متن اصلی از دست نرود.",
    "timed_saver": "ذخیره خودکار عکس‌ها و ویدیوهای تایم‌دار (یک‌بارمصرف) پیش از ناپدید شدن در چت خصوصی و انتقال به مسیر ذخیره.",
    "forward_channel": "فوروارد خودکار پست‌های کانال و ربات مبدأ به مقصد دلخواه با .فوروارد، همراه با فیلتر و مدیریت مسیرها.",
    "banner": "ارسال زمان‌بندی‌شده و تکرارشونده پیام تبلیغاتی یا اطلاع‌رسانی در چت‌ها با .تنظیم بنر و مدیریت آسان لیست بنرها.",
    "user_info": "مشاهده مشخصات، سابقه نام و اطلاعات اکانت کاربران با .کاربر و بررسی جزئیات مالک گروه با .مالک.",
    "channel_monitor": "پایش لحظه‌ای پیام‌ها و پست‌های جدید در کانال‌ها و ربات‌ها با .مانیتور و انتقال فوری محتوای منطبق به مقصد.",
    "auto_response": "پاسخ‌گویی خودکار و مدیریت لیست واکنش به کاربران با دستورهای .دشمن، .لیست دشمن، .بکنش و .بس.",
    "spam": "ارسال رگباری متن مشخص به تعداد دلخواه با دستور .اسپم؛ مناسب ارسال پیام‌های پرتعداد سریع در محدوده مجاز.",
    "ai_reply": "پاسخگویی هوشمند خودکار در چت با .ai روشن، تنظیم لحن و شخصیت با .تنظیم مود و مدیریت حافظه گفتگو.",
    "ai_prompt": "پاسخگویی مستقیم به پرسش‌ها و دستورات متنی با .پرامپت؛ استفاده از هوش مصنوعی روی متن یا پیام ریپلای‌شده با مصرف توکن.",
    "tok_1": "خرید ۱ توکن هوش مصنوعی با سکه برای استفاده در قابلیت‌هایی مثل پرامپت هوشمند؛ موجودی توکن بلافاصله به حسابتان اضافه می‌شود.",
    "tok_3": "بسته ۳ عددی توکن هوش مصنوعی با سکه برای استفاده مداوم از پرامپت و ابزارهای هوشمند بدون نیاز به خرید تک‌تک.",
}


def _utf16_len(text: str) -> int:
    return len(str(text).encode("utf-16-le")) // 2


def _truncate_utf16(text: str, max_units: int = 195) -> str:
    s = str(text or "").strip()
    if _utf16_len(s) <= max_units:
        return s
    out: list[str] = []
    used = 0
    limit = max(1, max_units - 1)
    for ch in s:
        u = _utf16_len(ch)
        if used + u > limit:
            break
        out.append(ch)
        used += u
    return "".join(out).rstrip() + "…"


def get_shop_item_info_text(item_key: str) -> str:
    """متن ساده و غیر-HTML راهنمای آیتم فروشگاه با سقف امن ۱۹۵ واحد UTF-16."""
    clean = str(item_key or "").strip().lower()
    raw = SHOP_ITEM_DESCRIPTIONS.get(clean, _SHOP_UNKNOWN_FALLBACK)
    return _truncate_utf16(raw, 195)


def _compact_shop_btn_label(prefix: str, title: str, max_len: int = 20) -> str:
    full = f"{prefix}{title}"
    if len(full) <= max_len:
        return full
    avail = max(1, max_len - len(prefix) - 1)
    return f"{prefix}{title[:avail].rstrip()}…"


async def cb_shop_info(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """نمایش پاپ‌آپ راهنمای آیتم فروشگاه (فقط خواندنی، بدون تغییر وضعیت یا قیمت هاردکد)."""
    query = update.callback_query
    if not query:
        return
    data = str(getattr(query, "data", "") or "")
    item_key = data.split(":", 2)[2] if data.count(":") >= 2 else ""
    await query.answer(get_shop_item_info_text(item_key), show_alert=True)


async def _build_point_shop_view(db_user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    snap, overrides = await get_economy_state()
    token_price = effective_int(overrides, "ai_token_coin_price", AI_TOKEN_COIN_PRICE)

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
    eco = tier_economy_from_snapshot(snap, tier_order)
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
            lines.append(f"• <b>{html.escape(title)}</b> — 🪙 <b>{cost:,} سکه</b>")
            rows.append([
                styled_button("❔", callback_data=f"shop:info:{fkey}"),
                styled_button(
                    _compact_shop_btn_label("🔓 ", title),
                    callback_data=f"up:buy:{fkey}",
                    style="primary" if affordable else None,
                ),
            ])
    else:
        lines.append("✅ در سطح فعلی همه قابلیت‌های سکه‌ای شما باز هستند.")

    lines.extend([
        "",
        "🤖 <b>تبدیل سکه به توکن هوش مصنوعی</b>",
        f"💳 موجودی توکن فعلی: <b>{ai_tokens:,}</b>  |  💰 قیمت: <b>{token_price:,} سکه / توکن</b>",
    ])
    if tok_cap <= 0:
        lines.append("🔒 خرید توکن هوش مصنوعی در سطح فعلی فعال نیست.")
    else:
        lines.append(f"📊 سهمیه باقی‌مانده امروز: <b>{tok_remaining}/{tok_cap}</b> توکن")
        if tok_remaining == 0:
            lines.append("⏳ سهمیه خرید امروزت تکمیل شده — ریست در ۰۰:۰۰ تهران")
        else:
            rows.append([
                styled_button("❔", callback_data="shop:info:tok_1"),
                styled_button(
                    _compact_shop_btn_label("🪙 ", f"۱ توکن • {token_price:,}"),
                    callback_data="up:buy_tok:1",
                    style="primary" if lp >= token_price else None,
                ),
            ])
            if tok_remaining >= 3 and lp >= (token_price * 3):
                rows.append([
                    styled_button("❔", callback_data="shop:info:tok_3"),
                    styled_button(
                        _compact_shop_btn_label("🪙 ", f"۳ توکن • {token_price * 3:,}"),
                        callback_data="up:buy_tok:3",
                        style="success",
                    ),
                ])
    if not ai_prompt_ok:
        lines.append("💡 مصرف توکن پس از فعال بودن قابلیت پرامپت هوش مصنوعی انجام میشه")

    rows.append([
        styled_button("👤 پروفایل من", callback_data="up:home"),
        styled_button("🏠 منوی اصلی", callback_data="back_main"),
    ])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def build_start_shop_view(
    db_user_id: int,
    fkey: str | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """نمای دیپ‌لینک `/start shop` و `/start shop_<key>` با اعتبارسنجی دقیق `point_locked`."""
    clean_key = str(fkey or "").strip().lower()
    if clean_key:
        meta = get_feature(clean_key)
        if meta and not is_core_feature(clean_key) and clean_key not in _ADMIN_ONLY_FEATURES:
            detail = await entitlements.get_feature_resolution_detail(db_user_id, clean_key)
            if detail.get("source") == "point_locked":
                u_fresh = await db.get_user_by_id(db_user_id) or {}
                lp = int(u_fresh.get("loyalty_points") or 0)
                cost = int(detail.get("unlock_point_cost") or 0)
                if cost > 0 and lp >= cost:
                    text = (
                        "🛒 <b>تایید خرید قابلیت با سکه</b>\n"
                        "━━━━━━━━━━━━━━━━━━━━\n"
                        f"🔓 قابلیت: <b>{html.escape(meta.title_fa)}</b>\n"
                        f"🪙 هزینه: <b>{cost:,} سکه</b>\n"
                        f"💳 موجودی شما: <b>{lp:,} سکه</b>\n\n"
                        "پس از خرید، این قابلیت برای همیشه در سطح فعلی و بالاتر فعال می‌شود."
                    )
                    kb = InlineKeyboardMarkup([
                        [
                            styled_button("❔", callback_data=f"shop:info:{clean_key}"),
                            styled_button("✅ تایید خرید", callback_data=f"up:buyc:{clean_key}", style="success"),
                        ],
                        [
                            styled_button("🛒 فروشگاه Xp", callback_data="up:shop"),
                            styled_button("🏠 منوی اصلی", callback_data="back_main"),
                        ],
                    ])
                    return text, kb
                shortfall = max(0, cost - lp)
                text = (
                    "🛒 <b>باز کردن قابلیت از فروشگاه Xp</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━\n"
                    f"🔒 قابلیت: <b>{html.escape(meta.title_fa)}</b>\n"
                    f"🪙 هزینه: <b>{cost:,} سکه</b>\n"
                    f"💳 موجودی فعلی شما: <b>{lp:,} سکه</b>\n"
                    f"⚠️ کمبود سکه: <b>{shortfall:,} سکه</b>\n\n"
                    "💡 از ماموریت‌ها، بازی‌های گروهی یا دعوت دوستان سکه جمع کنید."
                )
                kb = InlineKeyboardMarkup([
                    [styled_button("🎯 ماموریت‌ها", callback_data="up:missions", style="primary")],
                    [
                        styled_button("🛒 فروشگاه Xp", callback_data="up:shop"),
                        styled_button("🏠 منوی اصلی", callback_data="back_main"),
                    ],
                ])
                return text, kb
    return await _build_point_shop_view(db_user_id)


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

    async with get_session_lock(f"up_ui:{tg_user.id}"):
        text, markup = await render_user_profile_for_user(tg_user, user)
        edited = await _safe_edit(
            query,
            text,
            markup,
            context=context,
            answer_not_modified="✅ اطلاعات به‌روز است.",
        )
        if edited:
            await query.answer()


async def cb_user_profile_actions(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """مسیریاب دکمه‌های ارتقا، ماموریت‌ها، فروشگاه امتیاز و معرفی دوستان (up:*)."""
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

    if action == "home":
        async with get_session_lock(f"up_ui:{tg_user.id}"):
            text, markup = await render_user_profile_for_user(tg_user, user)
            edited = await _safe_edit(
                query,
                text,
                markup,
                context=context,
                answer_not_modified="✅ اطلاعات به‌روز است.",
            )
            if edited:
                await query.answer()
        return

    # ── ماموریت‌ها و دستاوردها ──
    if action == "missions":
        async with get_session_lock(f"up_ui:{tg_user.id}"):
            text, kb = await render_missions_view(tg_user.id)
            edited = await _safe_edit(
                query,
                text,
                kb,
                context=context,
                answer_not_modified="✅ اطلاعات به‌روز است.",
            )
            if edited:
                await query.answer()
        return

    if action == "mis_checkin":
        async with get_session_lock(f"up_ui:{tg_user.id}"):
            res = await missions.checkin_daily_mission(tg_user.id)
            if res.get("ok"):
                toast = (
                    f"☀️ حضور روزانه ثبت شد! +{int(res['coins_awarded']):,} سکه و "
                    f"+{int(res['bonus_cap_awarded']):,} سقف امروز"
                )
                await query.answer(toast[:200], show_alert=False)
            elif res.get("error") == "already_claimed":
                await query.answer("حضور روزانه امروزت قبلاً ثبت شده است.", show_alert=False)
            elif res.get("error") == "missions_disabled":
                await query.answer("⛔ بخش ماموریت‌ها موقتاً توسط مدیریت غیرفعال شده است.", show_alert=True)
            elif res.get("error") == "user_banned":
                await query.answer("⛔ امکان ثبت حضور در وضعیت فعلی حساب وجود ندارد.", show_alert=True)
                return
            else:
                await query.answer(
                    humanize_toast(
                        None,
                        fallback="⛔ ثبت حضور روزانه الان انجام نشد؛ دوباره تلاش کن.",
                    ),
                    show_alert=True,
                )
                return
            text, kb = await render_missions_view(tg_user.id)
            await _safe_edit(query, text, kb, context=context)
        return

    if action == "mis_claim" and len(parts) >= 3:
        mkey = parts[2].strip()
        async with get_session_lock(f"up_ui:{tg_user.id}"):
            if mkey == "daily_checkin":
                res = await missions.checkin_daily_mission(tg_user.id)
            elif mkey not in MISSION_SPECS_BY_KEY:
                await query.answer("❌ ماموریت نامعتبر است.", show_alert=True)
                text, kb = await render_missions_view(tg_user.id)
                await _safe_edit(query, text, kb, context=context)
                return
            else:
                res = await missions.claim_mission_reward(tg_user.id, mkey)

            if res.get("ok"):
                coins_a = int(res.get("coins_awarded") or 0)
                boost_a = int(res.get("bonus_cap_awarded") or 0)
                if boost_a > 0:
                    toast = f"🎁 جایزه دریافت شد! +{coins_a:,} سکه و +{boost_a:,} سقف امروز"
                else:
                    toast = f"🎁 جایزه دریافت شد! +{coins_a:,} سکه به حسابت اضافه شد"
                await query.answer(toast[:200], show_alert=False)
            elif res.get("error") == "already_claimed":
                await query.answer("جایزه این ماموریت قبلاً دریافت شده است.", show_alert=False)
            elif res.get("error") == "not_completed":
                await query.answer("⏳ این ماموریت هنوز تکمیل نشده است.", show_alert=True)
            elif res.get("error") == "missions_disabled":
                await query.answer("⛔ بخش ماموریت‌ها موقتاً توسط مدیریت غیرفعال شده است.", show_alert=True)
            elif res.get("error") == "invalid_mission":
                await query.answer("❌ این ماموریت معتبر نیست؛ صفحه را تازه کن.", show_alert=True)
                return
            elif res.get("error") == "user_banned":
                await query.answer("⛔ امکان دریافت جایزه در وضعیت فعلی حساب وجود ندارد.", show_alert=True)
                return
            else:
                await query.answer(
                    humanize_toast(
                        None,
                        fallback="⛔ دریافت جایزه الان انجام نشد؛ دوباره تلاش کن.",
                    ),
                    show_alert=True,
                )
                return
            text, kb = await render_missions_view(tg_user.id)
            await _safe_edit(query, text, kb, context=context)
        return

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
            await query.answer(safe_user_error_text(exc), show_alert=True)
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
            await query.answer(safe_user_error_text(exc), show_alert=True)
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
        if qty <= 0 or qty > 100:
            await query.answer("❌ تعداد نامعتبر است.", show_alert=True)
            return
        snap_tok, overrides_tok = await get_economy_state()
        tok_price = effective_int(overrides_tok, "ai_token_coin_price", AI_TOKEN_COIN_PRICE)
        total_cost = tok_price * qty
        u_cur = await db.get_user_by_id(db_user_id) or user
        lp_cur = int(u_cur.get("loyalty_points") or 0)
        tier_slug_cur = str(u_cur.get("tier_slug") or "starter")
        tier_row_cur = await db.get_tier(tier_slug_cur)
        tier_order_cur = (
            int(tier_row_cur["sort_order"])
            if isinstance(tier_row_cur, dict) and tier_row_cur.get("sort_order") is not None
            else tier_order_from_slug(tier_slug_cur)
        )
        tok_cap_cur = int(tier_economy_from_snapshot(snap_tok, tier_order_cur).ai_token_daily_buy_cap)
        if tok_cap_cur <= 0:
            await query.answer("🔒 خرید توکن هوش مصنوعی در سطح فعلی فعال نیست.", show_alert=True)
            return
        day_k = tehran_day_key()
        used_k = (
            int(u_cur.get("ai_token_shop_count") or 0)
            if str(u_cur.get("ai_token_shop_day") or "") == day_k
            else 0
        )
        if used_k + qty > tok_cap_cur:
            await query.answer("⏳ سهمیه خرید امروزت کافی نیست — ریست در ۰۰:۰۰ تهران.", show_alert=True)
            return
        if lp_cur < total_cost:
            await query.answer(
                f"❌ سکه کافی نداری! ({total_cost:,} سکه لازمه)",
                show_alert=True,
            )
            return
        text = (
            "🤖 <b>تایید خرید توکن هوش مصنوعی</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"آیا مایل به خرید <b>{qty:,} توکن</b> به قیمت <b>🪙 {total_cost:,} سکه</b> هستید؟\n\n"
            f"🪙 موجودی فعلی: <b>{lp_cur:,} سکه</b>\n"
            f"💳 موجودی پس از خرید: <b>{lp_cur - total_cost:,} سکه</b>"
        )
        kb = InlineKeyboardMarkup([
            [styled_button(f"✅ تایید خرید ({total_cost:,} سکه)", callback_data=f"up:buy_tokc:{qty}", style="success")],
            [styled_button("❌ انصراف", callback_data="up:shop", style="danger")],
        ])
        await query.answer()
        await _safe_edit(query, text, kb)
        return

    if action == "buy_tokc" and len(parts) >= 3:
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
                await query.answer("🔒 خرید توکن هوش مصنوعی در سطح فعلی فعال نیست.", show_alert=True)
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
        snap, overrides = await get_economy_state()
        if not bool(snap.get("referral_enabled", 1)):
            text = (
                "🤝 <b>دعوت دوستان و کسب سکه</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "⛔ سیستم دعوت دوستان موقتاً توسط مدیریت غیرفعال شده است."
            )
            kb = InlineKeyboardMarkup([
                [styled_button("🔙 بازگشت به پروفایل", callback_data="user_profile")],
            ])
            await query.answer()
            await _safe_edit(query, text, kb)
            return

        u_fresh = await db.get_user_by_id(db_user_id) or user
        month_key = datetime.now(timezone.utc).strftime("%Y-%m")
        stats = await db.get_referral_stats(db_user_id, month_key)
        rules = await loyalty.get_loyalty_rules()
        ref_pts = effective_int(overrides, "referral_points", int(rules.get("referral_points") or 0))
        ref_bonus = effective_int(overrides, "referral_profile_referrer_bonus", loyalty.REFERRAL_PROFILE_REFERRER_BONUS)
        inv_bonus = effective_int(overrides, "referral_profile_invitee_bonus", loyalty.REFERRAL_PROFILE_INVITEE_BONUS)
        prof_bonus = effective_int(overrides, "profile_completion_bonus", loyalty.PROFILE_COMPLETION_BONUS)
        cap_m = effective_int(overrides, "referral_profile_monthly_cap", loyalty.REFERRAL_PROFILE_MONTHLY_CAP)
        pub_id = str(u_fresh.get("public_id") or "").strip()
        ref_token = pub_id if pub_id else str(db_user_id)
        bot_username = await _resolve_bot_username(context)

        quota_note = (
            f"(سهمیه این ماه: <b>{stats['monthly_profile_used']}/{cap_m}</b>)"
            if cap_m > 0
            else f"(دعوت‌های موفق این ماه: <b>{stats['monthly_profile_used']:,}</b> • سقف ماهانه: <b>نامحدود</b>)"
        )
        summary_card = (
            "<blockquote>"
            f"🎁 تکمیل پروفایل دوستت: <b>+{ref_bonus:,} سکه</b> برای تو و "
            f"<b>+{inv_bonus:,} سکه</b> برای دوستت "
            f"{quota_note}\n"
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
        if inv_bonus > 0 and prof_bonus > 0:
            bonus_hint = f"{inv_bonus:,} سکه هدیه دعوت (+{prof_bonus:,} سکه تکمیل پروفایل) و "
        elif inv_bonus > 0:
            bonus_hint = f"{inv_bonus:,} سکه هدیه دعوت و "
        elif prof_bonus > 0:
            bonus_hint = f"{prof_bonus:,} سکه تکمیل پروفایل و "
        else:
            bonus_hint = ""
        share_msg = f"با لینک زیر وارد ربات شو، پروفایلت رو تکمیل کن و {bonus_hint}۷ روز تست رایگان بگیر!"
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


INLINE_LOCK_PATTERN = r"^lock:"
_LOCK_QUERY_RE = re.compile(r"^lock:([a-z0-9_]{1,32})$", re.IGNORECASE)


async def inline_locked_feature(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """پاسخ Stateless به inline query قفل قابلیت (`lock:<feature_key>`) بدون نوشتن در DB یا افشای موجودی سکه."""
    iq = update.inline_query
    if not iq:
        return
    raw_q = (iq.query or "").strip()
    m = _LOCK_QUERY_RE.match(raw_q)
    fkey = m.group(1).lower() if m else ""

    bot_uname = (
        await _resolve_bot_username(context)
        or str(getattr(runtime, "bot_username", "") or "").strip().lstrip("@")
        or "selfer_pro_bot"
    )

    meta = get_feature(fkey) if fkey else None
    is_valid_feat = bool(
        meta is not None and not is_core_feature(fkey) and fkey not in _ADMIN_ONLY_FEATURES
    )
    actor = await resolve_inline_actor(iq.from_user.id)

    if not is_valid_feat or actor is None:
        kb = InlineKeyboardMarkup([
            [styled_button("🛒 فروشگاه Xp", url=f"https://t.me/{bot_uname}?start=shop", style="primary")],
        ])
        msg_html = (
            "🔒 <b>دسترسی این قابلیت محدود است</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "💡 برای مشاهده و فعال‌سازی قابلیت‌ها وارد فروشگاه Xp شوید."
        )
        article = InlineQueryResultArticle(
            id=f"lock_{fkey or 'invalid'}_0",
            title="🔒 دسترسی محدود — فروشگاه Xp",
            description="باز کردن فروشگاه Xp برای فعال‌سازی قابلیت‌ها",
            input_message_content=InputTextMessageContent(
                msg_html,
                parse_mode="HTML",
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            ),
            reply_markup=kb,
        )
        await iq.answer([article], cache_time=0, is_personal=True)
        return

    db_uid = int(actor["id"])
    detail = await entitlements.get_feature_resolution_detail(db_uid, fkey)
    source = str(detail.get("source") or "")
    safe_title = html.escape(meta.title_fa)

    if source == "point_locked":
        cost = int(detail.get("unlock_point_cost") or 0)
        title_plain = f"🔒 «{meta.title_fa}» قفل است ({cost:,} سکه)"
        desc_plain = "برای خرید دائمی با سکه وارد فروشگاه Xp شوید."
        msg_html = (
            f"🔒 <b>قابلیت «{safe_title}» قفل است</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"🪙 هزینه فعال‌سازی دائمی: <b>{cost:,} سکه</b>\n"
            "💡 برای باز کردن این قابلیت به فروشگاه Xp مراجعه کنید."
        )
        kb = InlineKeyboardMarkup([
            [styled_button("🛒 خرید از فروشگاه Xp", url=f"https://t.me/{bot_uname}?start=shop_{fkey}", style="primary")],
        ])
    elif source == "tier":
        req_order = meta.min_default_tier_order
        tier_label = (
            get_tier_economy(int(req_order)).title_fa
            if req_order is not None
            else "سطوح بالاتر"
        )
        title_plain = f"🔒 «{meta.title_fa}» نیازمند ارتقای سطح"
        desc_plain = f"در دسترس از سطح «{tier_label}»"
        msg_html = (
            f"🔒 <b>قابلیت «{safe_title}» قفل است</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"🏅 این قابلیت از سطح «<b>{html.escape(tier_label)}</b>» در دسترس است.\n"
            "💡 برای مشاهده وضعیت ارتقا به پروفایل Xp بروید."
        )
        kb = InlineKeyboardMarkup([
            [styled_button("👤 مشاهده در Xp", url=f"https://t.me/{bot_uname}?start=profile", style="primary")],
        ])
    elif source == "global_disabled":
        title_plain = f"⛔ «{meta.title_fa}» موقتاً غیرفعال است"
        desc_plain = "توسط مدیریت موقتاً غیرفعال شده است."
        msg_html = (
            f"⛔ <b>قابلیت «{safe_title}» موقتاً غیرفعال است</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "🛠 این قابلیت در حال حاضر از سمت مدیریت غیرفعال شده است."
        )
        kb = None
    elif source == "override_deny":
        title_plain = f"⛔ دسترسی «{meta.title_fa}» محدود است"
        desc_plain = "دسترسی این قابلیت محدود شده است."
        msg_html = (
            f"⛔ <b>دسترسی به «{safe_title}» محدود شده است</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "💬 در صورت نیاز با پشتیبانی ربات هماهنگ کنید."
        )
        kb = None
    else:
        title_plain = f"✅ قابلیت «{meta.title_fa}» فعال است"
        desc_plain = "این قابلیت هم‌اکنون برای شما باز است."
        msg_html = (
            f"✅ <b>قابلیت «{safe_title}» برای شما فعال است!</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "💡 دستور خود را دوباره ارسال کنید."
        )
        kb = None

    article = InlineQueryResultArticle(
        id=f"lock_{fkey}_{source}",
        title=title_plain,
        description=desc_plain,
        input_message_content=InputTextMessageContent(
            msg_html,
            parse_mode="HTML",
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        ),
        reply_markup=kb,
    )
    await iq.answer([article], cache_time=0, is_personal=True)
