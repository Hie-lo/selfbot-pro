"""
تور آشنایی تعاملی ۳ مرحله‌ای کاربران جدید (Phase 5)
"""

from __future__ import annotations

import html
import logging
import re
from typing import Callable

from telegram import InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from bot.keyboards import main_menu_kb
from bot.subscription import is_admin
from bot.texts import t
from bot.ui_theme import styled_button
from bot.user_profile import render_user_profile_for_user
from core import entitlements
from core.economy_settings import effective_int, get_economy_state
from core.feature_registry import FEATURES
from database import db

logger = logging.getLogger("bot.onboarding")

_ADMIN_ONLY_FEATURES: frozenset[str] = frozenset({"emoji_id"})
_REF_ARG_RE = re.compile(r"^ref_([Uu]\d{6}|[1-9]\d{0,9})$")
_MAX_LISTED_FEATURES = 5
_MAIN_MENU_RENDERER: Callable | None = None


def register_main_menu_renderer(fn: Callable) -> None:
    """ثبت رندرر منوی اصلی توسط bot.handlers بدون ایجاد ایمپورت چرخشی."""
    global _MAIN_MENU_RENDERER
    _MAIN_MENU_RENDERER = fn


async def _render_main_menu(tg_user, user: dict) -> tuple[str, InlineKeyboardMarkup]:
    if _MAIN_MENU_RENDERER is not None:
        return await _MAIN_MENU_RENDERER(tg_user, user)
    tg_id = getattr(tg_user, "id", None) or int(user["telegram_id"])
    name = (getattr(tg_user, "first_name", None) or user.get("first_name") or "کاربر")
    session = await db.get_session(int(user["id"]))
    allowed = await entitlements.get_effective_features(int(user["id"]))
    try:
        from bot.handlers import _safe_main_menu_mission_state
        claimable_m, m_enabled = await _safe_main_menu_mission_state(tg_id)
    except Exception:
        claimable_m, m_enabled = 0, True
    return (
        t("welcome", name=name),
        main_menu_kb(
            session is not None,
            is_admin=is_admin(tg_id),
            allowed_features=allowed,
            claimable_missions=claimable_m,
            missions_enabled=m_enabled,
        ),
    )


async def should_auto_onboard(
    user: dict,
    tg_id: int,
    *,
    args=None,
) -> tuple[bool, bool]:
    """
    تشخیص نمایش خودکار تور شروع در /start:
    خروجی: (show_onboarding, mark_seen_silently)
    """
    non_ref_args = [a for a in (args or []) if not _REF_ARG_RE.match(str(a or "").strip())]
    if is_admin(tg_id) or bool(user.get("has_seen_onboarding", False)) or bool(non_ref_args):
        return False, False

    db_user_id = int(user["id"])
    has_sess = await db.has_any_session(db_user_id)
    plan = user.get("plan")
    points = int(user.get("loyalty_points") or 0)
    is_brand_new = (not has_sess) and (plan in (None, "", "free")) and (points == 0)
    if is_brand_new:
        return True, False
    return False, True


def _step_kb(step: int, *, need_gender: bool = False) -> InlineKeyboardMarkup:
    if step == 0:
        rows = []
        if need_gender:
            rows.append([
                styled_button("👨 آقا", callback_data="pf:sg:m"),
                styled_button("👩 خانم", callback_data="pf:sg:f"),
                styled_button("⏭ بعداً", callback_data="pf:sg:skip"),
            ])
        rows.append([
            styled_button("بعدی ➡️", callback_data="ob:step:1", style="primary"),
            styled_button("رد کردن ⏭", callback_data="ob:skip"),
        ])
        return InlineKeyboardMarkup(rows)
    if step == 1:
        return InlineKeyboardMarkup([
            [
                styled_button("⬅️ قبلی", callback_data="ob:step:0"),
                styled_button("بعدی ➡️", callback_data="ob:step:2", style="primary"),
            ],
            [styled_button("رد کردن ⏭", callback_data="ob:skip")],
        ])
    return InlineKeyboardMarkup([
        [styled_button("✅ شروع استفاده", callback_data="ob:done", style="success")],
        [styled_button("👤 مشاهده پروفایل من", callback_data="ob:profile", style="primary")],
        [styled_button("⬅️ قبلی", callback_data="ob:step:1")],
    ])


async def _resolve_user_tier_title(user: dict) -> str:
    slug = str(user.get("tier_slug") or "").strip()
    if slug:
        tier = await db.get_tier(slug)
        if tier and tier.get("title_fa"):
            return str(tier["title_fa"])
    tiers = await db.list_tiers()
    if tiers:
        return str(tiers[0].get("title_fa") or tiers[0].get("slug") or "ساده")
    return "ساده"


async def render_onboarding_step(
    tg_user,
    user: dict,
    step: int,
) -> tuple[str, InlineKeyboardMarkup]:
    """ساخت متن HTML و کیبورد مرحله‌ی ۰، ۱ یا ۲ تور شروع (بدون افشای قابلیت‌های قفل‌شده)."""
    if step == 0:
        first_name = (
            getattr(tg_user, "first_name", None)
            or user.get("first_name")
            or "دوست عزیز"
        )
        safe_name = html.escape(str(first_name))
        need_gender = user.get("gender") not in ("male", "female")
        _, ov_ob = await get_economy_state()
        pf_bonus = effective_int(ov_ob, "profile_completion_bonus", 100)
        if pf_bonus > 0:
            gender_nudge = (
                f"\n\n✨ برای شخصی‌سازی بازی‌ها و تکمیل سریع پروفایل (🎁 <b>+{pf_bonus:,} سکه هدیه</b>)، جنسیت خود را انتخاب کنید:"
                if need_gender
                else f"\n\n🎁 با تکمیل «پروفایل من ← اطلاعات کاربری» می‌توانید <b>+{pf_bonus:,} 🪙 سکه هدیه</b> دریافت کنید!"
            )
        else:
            gender_nudge = (
                "\n\n✨ برای شخصی‌سازی بازی‌ها، جنسیت خود را انتخاب کنید:"
                if need_gender
                else ""
            )
        text = (
            "👋 <b>۱/۳ — خوش آمدید!</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"سلام <b>{safe_name}</b> عزیز؛ به دستیار هوشمند تلگرام خوش آمدی.\n\n"
            "این ربات ابزارهای مدیریت و امکانات کمکی اکانت تلگرام را در اختیار تو می‌گذارد.\n"
            "🎁 با اولین اتصال از بخش <b>«🔗 اتصال اکانت»</b>، <b>۷ روز تست رایگان</b> به‌صورت خودکار برایت فعال می‌شود!"
            f"{gender_nudge}"
        )
        return text, _step_kb(0, need_gender=need_gender)

    if step == 1:
        text = (
            "🏅 <b>۲/۳ — سطح وفاداری، سکه و قابلیت‌های ویژه</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "با تمدید اشتراک، دعوت از دوستان و بازی‌های گروهی، <b>🪙 سکه</b> می‌گیری و به سطح‌های بالاتر ارتقا پیدا می‌کنی.\n\n"
            "• قابلیت‌های پیشرفته‌تر و مخفی در سطح‌های بالاتر انتظارت را می‌کشند و همراه با <b>توکن ویژه</b> باز می‌شوند.\n"
            "• در بخش <b>«👤 پروفایل من»</b> همیشه می‌توانی سطح فعلی، نوار پیشرفت، فروشگاه سکه و لینک دعوت خودت را ببینی."
        )
        return text, _step_kb(1)

    db_user_id = int(user["id"])
    tg_id = getattr(tg_user, "id", None) or int(user["telegram_id"])
    is_adm = is_admin(tg_id)
    tier_title = html.escape(await _resolve_user_tier_title(user))
    allowed = await entitlements.get_effective_features(db_user_id)

    visible_titles = [
        meta.title_fa
        for meta in FEATURES.values()
        if not meta.is_core
        and meta.key in allowed
        and (is_adm or meta.key not in _ADMIN_ONLY_FEATURES)
    ]

    lines = [
        "🚀 <b>۳/۳ — امکانات آماده استفاده</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"🏅 سطح فعلی شما: <b>{tier_title}</b>",
        "",
    ]
    if visible_titles:
        lines.append("✨ بخشی از قابلیت‌های فعال روی اکانت شما:")
        for title_fa in visible_titles[:_MAX_LISTED_FEATURES]:
            lines.append(f"• {html.escape(title_fa)}")
        extra = len(visible_titles) - _MAX_LISTED_FEATURES
        if extra > 0:
            lines.append(f"• … و <b>{extra}</b> قابلیت دیگر در <code>.راهنما</code>")
    else:
        lines.append(
            "برای مشاهده‌ی ابزارهای فعال و وضعیت سطح خودت، به <b>«👤 پروفایل من»</b> و <code>.راهنما</code> سر بزن."
        )

    lines.extend([
        "",
        "💡 در چت‌های تلگرام همیشه می‌توانی از <code>.پنل</code> و <code>.راهنما</code> برای مدیریت سریع استفاده کنی.",
    ])
    return "\n".join(lines), _step_kb(2)


async def cb_onboarding(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """مسیریاب دکمه‌های تور شروع (ob:*)."""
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

    data = query.data or ""
    db_user_id = int(user["id"])

    if data == "ob:replay":
        text, markup = await render_onboarding_step(tg_user, user, 0)
    elif data.startswith("ob:step:"):
        raw_step = data[len("ob:step:"):]
        try:
            step = int(raw_step)
        except ValueError:
            await query.answer("❌ مرحله نامعتبر است.", show_alert=True)
            return
        if step not in (0, 1, 2):
            await query.answer("❌ مرحله نامعتبر است.", show_alert=True)
            return
        text, markup = await render_onboarding_step(tg_user, user, step)
    elif data in ("ob:done", "ob:skip"):
        await db.set_user_onboarding_seen(db_user_id, True)
        text, markup = await _render_main_menu(tg_user, user)
    elif data == "ob:profile":
        await db.set_user_onboarding_seen(db_user_id, True)
        text, markup = await render_user_profile_for_user(tg_user, user)
    else:
        await query.answer()
        return

    try:
        await query.edit_message_text(
            text,
            parse_mode="HTML",
            reply_markup=markup,
            disable_web_page_preview=True,
        )
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise
    await query.answer()
