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
from core import entitlements, loyalty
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
    ("points_per_month", "📅 امتیاز هر ماه اشتراک"),
    ("streak_bonus_points", "🔥 پاداش تمدید به‌موقع"),
    ("streak_grace_days", "⏳ مهلت ارفاق تمدید (روز)"),
    ("referral_points", "🤝 امتیاز معرفی کاربر"),
    ("daily_activity_points_cap", "🛡 سقف روزانه امتیاز فعالیت"),
    ("daily_activity_tokens_cap", "🎟 سقف روزانه توکن فعالیت"),
    ("prompt_cost_text", "💬 هزینه پرامپت متن"),
    ("prompt_cost_image", "🖼 هزینه پرامپت عکس"),
    ("prompt_cost_voice", "🎙 هزینه پرامپت ویس"),
    ("prompt_cost_video", "🎬 هزینه پرامپت ویدیو"),
)
_RULE_LABEL_MAP: dict[str, str] = dict(_RULE_LABELS)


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
        f"🆔 آیدی عددی: <code>{tg_id or uid}</code>\n"
        f"🏅 مسیر ارتقا: <b>{from_title}</b> ⬅️ <b>{to_title}</b>\n"
        f"⚡ کل امتیاز: <b>{pts:,}</b> (فعالیت: <b>{act_pts:,}</b>)"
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
                    f"<b>+{int(ref_res['points_awarded']):,}</b> امتیاز وفاداری دریافت کردید.\n"
                    f"⭐ موجودی فعلی امتیاز شما: <b>{int(ref_res['new_points']):,}</b>"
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
        [styled_button("⚙️ قوانین امتیاز و تعرفه توکن", callback_data="ae:econ", style="primary")],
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
        "🌐 <b>کلید همگانی و قفل امتیازی قابلیت‌ها</b>\n\n"
        "• دکمه‌ی اول: روشن/خاموش همگانی قابلیت (برای همه جز ادمین)\n"
        "• دکمه‌ی 🔓/🔒: قفل امتیازی قابلیت برای خرید در «فروشگاه امتیاز»\n"
        "• دکمه‌ی ⚡: ویرایش قیمت امتیازی (حداقل ۱ امتیاز)\n\n"
        f"📊 خاموش همگانی: <b>{off_count}</b> از <b>{len(features)}</b>  |  "
        f"🔒 قفل امتیازی: <b>{locked_count}</b>"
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
            f"{tier['sort_order']}. <b>{title}</b> — حداقل <b>{tier['min_points']:,}</b> امتیاز · "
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

    text = (
        f"🏅 <b>سطح «{html.escape(str(tier['title_fa']))}»</b> (<code>{html.escape(slug)}</code>)\n\n"
        f"🔢 ترتیب: <b>{tier['sort_order']}</b>\n"
        f"⚡ حداقل امتیاز: <b>{int(tier['min_points']):,}</b>\n"
        f"🪙 جایزه‌ی ارتقا: <b>{int(tier['token_reward']):,} توکن</b>\n"
        f"🛡 تایید ادمین: <b>{appr_txt}</b>\n"
        f"🎛 قابلیت‌های فعال: <b>{enabled_cnt} از {len(controllable)}</b>"
    )
    kb = InlineKeyboardMarkup([
        [styled_button("🎛 قابلیت‌های این سطح", callback_data=f"ae:tf:{slug}:0", style="primary")],
        [
            styled_button("⚡ ویرایش حداقل امتیاز", callback_data=f"ae:te:{slug}:minp"),
            styled_button("🪙 ویرایش جایزه توکن", callback_data=f"ae:te:{slug}:tok"),
        ],
        [
            styled_button(
                f"🛡 تایید ادمین: {'🟢 بله' if appr else '⚪ خودکار'}",
                callback_data=f"ae:te:{slug}:appr",
                style="success" if appr else None,
            ),
        ],
        [styled_button("🔙 بازگشت به سطوح", callback_data="ae:tiers")],
    ])
    return text, kb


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


async def build_econ_view() -> tuple[str, InlineKeyboardMarkup]:
    rules = await loyalty.get_loyalty_rules()
    lines = ["⚙️ <b>قوانین امتیاز وفاداری و تعرفه توکن</b>\n"]
    rows: list[list] = []
    for idx, (key, label) in enumerate(_RULE_LABELS):
        if idx == 6:
            lines.append("\n<b>— هزینه هر پرامپت (.ai / .پرامپت) —</b>")
        val = int(rules.get(key, 0))
        lines.append(f"• {label}: <b>{val:,}</b>")
        rows.append([
            styled_button(f"{label}: {val:,}", callback_data=f"ae:ec:{key}"),
        ])
    rows.append([styled_button("🔙 بازگشت", callback_data="ae:home")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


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
        f"⚡ امتیاز کل: <b>{summary['loyalty_points']:,}</b> (فعالیت: <b>{summary['activity_points_total']:,}</b>)\n"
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
            styled_button("⚡ تغییر امتیاز (+/-)", callback_data=f"ae:up:{uid}"),
            styled_button("🪙 تغییر توکن (+/-)", callback_data=f"ae:utk:{uid}"),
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
            await query.answer("❌ این قابلیت قابل قفل امتیازی نیست", show_alert=True)
            return
        flags = await db.list_global_feature_flags_full()
        cur_locked = bool((flags.get(feat_key) or {}).get("is_point_locked", False))
        try:
            updated = await db.set_global_feature_point_lock(
                feat_key, not cur_locked, unlock_point_cost=None
            )
        except ValueError as e:
            await query.answer(f"❌ {e}", show_alert=True)
            return
        cost_val = int(updated.get("unlock_point_cost") or 0)
        msg_toast = (
            f"🔒 قفل امتیازی فعال شد ({cost_val:,} امتیاز): {meta.title_fa}"
            if updated.get("is_point_locked")
            else f"🔓 قفل امتیازی برداشته شد: {meta.title_fa}"
        )
        await query.answer(msg_toast)
        text, kb = await build_global_flags_view(0)
        await _safe_edit(query, text, kb)
        return

    if action == "pc" and len(parts) >= 3:
        feat_key = parts[2]
        meta = get_feature(feat_key)
        if not meta or meta.is_core or feat_key in _ADMIN_ONLY_FEATURE_KEYS:
            await query.answer("❌ این قابلیت قابل قیمت‌گذاری امتیازی نیست", show_alert=True)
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
                f"⚡ قیمت امتیازی بازکردن قابلیت «<b>{html.escape(meta.title_fa)}</b>» را بفرستید:\n"
                f"مقدار فعلی: <b>{cur_cost:,} امتیاز</b> (عدد صحیح بین ۱ تا ۱٬۰۰۰٬۰۰۰)"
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
            await query.answer("🔒 حداقل امتیاز سطح پایه همیشه ۰ است.", show_alert=True)
            return
        field_prompts = {
            "minp": (
                "tier_minp",
                f"⚡ حداقل امتیاز جدید برای سطح «<b>{html.escape(str(tier['title_fa']))}</b>» را بفرستید:\n"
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

    # ── قوانین اقتصاد و تعرفه توکن ──
    if action == "econ":
        await query.answer()
        text, kb = await build_econ_view()
        await _safe_edit(query, text, kb)
        return

    if action == "ec" and len(parts) >= 3:
        rule_key = parts[2]
        if rule_key not in loyalty.ALLOWED_LOYALTY_RULE_KEYS:
            await query.answer("❌ قانون یافت نشد", show_alert=True)
            return
        rules = await loyalty.get_loyalty_rules()
        cur_val = rules.get(rule_key, 0)
        label = _RULE_LABEL_MAP.get(rule_key, rule_key)
        await query.answer()
        await _start_text_prompt(
            query,
            context,
            kind="econ_rule",
            target=rule_key,
            return_cb="ae:econ",
            prompt_text=(
                f"⚙️ مقدار جدید برای <b>{html.escape(label)}</b> را بفرستید:\n"
                f"مقدار فعلی: <b>{cur_val:,}</b> (عدد صحیح غیرمنفی)"
            ),
        )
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

        if action == "upga":
            try:
                res = await loyalty.approve_upgrade_request(req_id)
            except ValueError:
                await query.answer("ℹ️ این درخواست قبلاً بررسی شده است.", show_alert=True)
                if mode == "n":
                    await _safe_edit(
                        query,
                        "ℹ️ این درخواست قبلاً بررسی شده است.",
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
            await query.answer("ℹ️ این درخواست قبلاً بررسی شده است.", show_alert=True)
            if mode == "n":
                await _safe_edit(
                    query,
                    "ℹ️ این درخواست قبلاً بررسی شده است.",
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
                    f"⚡ تغییر دستی امتیاز کاربر (موجودی فعلی: <b>{int(user.get('loyalty_points') or 0):,}</b>)\n\n"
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
        elif kind == "econ_rule":
            val = parse_admin_int_input(
                msg.text, allow_signed=False, max_abs=MAX_RULE_OR_DELTA
            )
            await loyalty.set_loyalty_rule(str(target), val)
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
            f"❌ <b>خطا:</b> {html.escape(str(e))}\n\nلطفاً دوباره ارسال کنید یا «انصراف» را بزنید:",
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
