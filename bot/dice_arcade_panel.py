"""
پنل و هندلرهای بازی‌های شرطی انیمیشنی تلگرام (Phase 22):
  🎰 گردونه شانس · 🎲 تاس شانس · 🏀 بسکتبال · 🎯 دارت · 🎳 بولینگ

اصول معماری و ضدتقلب:
  • تک‌نفره در پی‌وی ربات و گروه‌های دارای ربات؛ ۲ تا ۴ نفره PvP فقط در گروه‌ها.
  • تعیین مبلغ شرط منحصراً با ریپلای امن میزبان روی پرامپت (ضدربودن با سایر اعضا و ضدتزریق).
  • ثبت نتیجه منحصراً روی اولین ایموجی دایس غیرافورواردی و غیررباتی (forward_origin / via_bot مسدود).
  • ضداسپویلر و ضدریس: ثبت نتیجه و تسویه اسکرو داخل قفل انجام می‌شود، سپس تاخیر نمایش
    انیمیشن (`DICE_ANIMATION_DELAY_SECONDS`) خارج قفل صبر شده و کارت نهایی ویرایش می‌گردد.
"""

from __future__ import annotations

import asyncio
import html
import logging
import time
from typing import Any

from telegram import InlineKeyboardMarkup, LinkPreviewOptions, Update
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from bot.ui_theme import styled_button
from core import entitlements, runtime
from core.betting_engine import (
    BetTierPolicy,
    PVP_RAKE_PERCENT,
    bet_policy_from_snapshot,
    get_session_lock,
    user_level_from_tier_slug,
)
from core.dice_arcade import (
    DICE_CODE_MAP,
    DICE_GAME_ORDER,
    DICE_GAMES,
    DiceArcadeSession,
    MAX_TIEBREAK_ROUNDS,
    calc_dice_pve_payout,
    clear_stake_prompts_for_session,
    clear_stake_prompts_for_user,
    detach_dice_panel_index,
    find_unique_pv_rolling_session,
    get_dice_session,
    get_dice_session_by_panel,
    get_stake_prompt,
    link_dice_escrow,
    new_dice_sid,
    parse_strict_stake_input,
    pop_stake_prompt,
    register_dice_session,
    register_stake_prompt,
    unregister_dice_session,
)
from core.economy_config import calc_pvp_rake_and_payout, tehran_day_key
from core.economy_settings import get_economy_snapshot, is_bet_game_enabled_in_snapshot
from core.error_messages import humanize_error
from database import db

logger = logging.getLogger("bot.dice_arcade_panel")

# تاخیر نمایش نتیجه برای اتمام انیمیشن کلاینت تلگرام (در تست‌ها قابل override به 0.0)
DICE_ANIMATION_DELAY_SECONDS: float = 2.5

_NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
_DICE_DISABLED_TOAST = "بازی‌های انیمیشنی موقتاً توسط مدیریت غیرفعال شده‌اند."
_BIDI_STRIP_TRANS = str.maketrans("", "", "\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069<>")


def resolve_bot_username(context: ContextTypes.DEFAULT_TYPE | None = None) -> str:
    bot = getattr(context, "bot", None) if context else None
    uname = getattr(bot, "username", None) if bot is not None else None
    raw = str(uname or getattr(runtime, "bot_username", None) or "selfer_pro_bot")
    return raw.strip().lstrip("@") or "selfer_pro_bot"


def _actor_display_name(user_obj) -> str:
    fn = (getattr(user_obj, "first_name", None) or "").translate(_BIDI_STRIP_TRANS).strip()
    ln = (getattr(user_obj, "last_name", None) or "").translate(_BIDI_STRIP_TRANS).strip()
    full = " ".join(p for p in (fn, ln) if p).strip()
    if full:
        return full[:48]
    un = (getattr(user_obj, "username", None) or "").translate(_BIDI_STRIP_TRANS).strip()
    return f"@{un[:36]}" if un else "بازیکن"


def _safe_name_html(name: str) -> str:
    cleaned = str(name or "بازیکن").translate(_BIDI_STRIP_TRANS).strip() or "بازیکن"
    return html.escape(cleaned[:48])


async def is_dice_arcade_user_allowed(db_uid: int, *, user: dict | None = None) -> bool:
    if user is not None and bool(user.get("is_banned")):
        return False
    ft = await db.get_feature_entry(int(db_uid), "inline_games")
    if ft is not None and not bool(ft.get("is_enabled", True)):
        return False
    if await entitlements.is_feature_allowed(int(db_uid), "inline_games"):
        return True
    return await entitlements.can_access_games_for_free(user)


def _map_escrow_error(err: str, policy: BetTierPolicy, max_pvp: int = 2) -> str:
    code = str(err or "").strip()
    if code == "stake_out_of_range":
        return f"مبلغ شرط باید بین {policy.min_bet:,} تا {policy.max_bet:,} سکه باشد."
    if code == "max_pvp_reached":
        return f"سقف میزهای هم‌زمان شما ({max_pvp} میز) پر شده است."
    if code in ("not_enough_players", "invalid_min_players"):
        return "حداقل ۲ بازیکن برای شروع بازی گروهی لازم است."
    if code in ("lobby_expired", "lobby_not_open", "already_closed", "not_in_lobby"):
        return "⏳ مهلت این میز تمام شده یا بسته شده است."
    if code == "host_must_cancel_lobby":
        return "میزبان برای بستن میز باید از دکمه لغو میز استفاده کند."
    msg = humanize_error(code or "unknown", context="خطای بازی")
    return msg[:195]


async def _safe_edit_query(
    query,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    try:
        await query.edit_message_text(
            text=text,
            reply_markup=reply_markup,
            parse_mode="HTML",
            link_preview_options=_NO_PREVIEW,
        )
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            logger.debug(f"dice edit skipped: {exc}")


async def _safe_edit_bot(
    bot,
    chat_id: int,
    message_id: int,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    try:
        await bot.edit_message_text(
            chat_id=int(chat_id),
            message_id=int(message_id),
            text=text,
            reply_markup=reply_markup,
            parse_mode="HTML",
            link_preview_options=_NO_PREVIEW,
        )
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            logger.debug(f"dice bot edit skipped: {exc}")


# ═══════════════════════════════════════════════════
# رندر صفحه‌ها (۱۰۰٪ منطبق با قوانین HTML و RTL فاز ۱۷)
# ═══════════════════════════════════════════════════


def render_dice_menu(
    *,
    show_hub_back: bool = False,
) -> tuple[str, InlineKeyboardMarkup]:
    lines = [
        "🎲 <b>بازی‌های شرطی انیمیشنی تلگرام</b>",
        "┄┄┄┄┄┄┄┄┄┄",
        "<blockquote>• با ایموجی واقعی تلگرام بازی کن و سکه (🪙) ببر.\n"
        "• <b>🎰 گردونه شانس:</b> تک‌نفره (تا <code>12x</code> جایزه)\n"
        "• <b>🎲 تاس، 🏀 بسکتبال، 🎯 دارت، 🎳 بولینگ:</b> تک‌نفره یا گروهی ۲ تا ۴ نفره</blockquote>",
        "",
        "یکی از بازی‌های زیر را انتخاب کن:",
    ]
    rows: list[list] = [
        [
            styled_button("🎰 گردونه شانس (تک‌نفره)", callback_data="da:new:sl", style="primary"),
            styled_button("🎲 تاس شانس", callback_data="da:new:dr", style="primary"),
        ],
        [
            styled_button("🏀 بسکتبال شرطی", callback_data="da:new:bk", style="primary"),
            styled_button("🎯 دارت شرطی", callback_data="da:new:dt", style="primary"),
        ],
        [
            styled_button("🎳 بولینگ شرطی", callback_data="da:new:bw", style="primary"),
        ],
    ]
    footer: list = []
    if show_hub_back:
        footer.append(styled_button("🔙 هاب بازی‌ها", callback_data="gm:hub"))
    footer.append(styled_button("❌ بستن", callback_data="da:close", style="danger"))
    rows.append(footer)
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def render_dice_group_notice(
    host_tg_id: int,
    *,
    bot_username: str = "selfer_pro_bot",
) -> tuple[str, InlineKeyboardMarkup]:
    """کارت راهنمای عضویت ربات در گروه برای پاپ‌آپ اینلاین (`gm:hp:dc:<host>`)."""
    uname = (bot_username or "selfer_pro_bot").strip().lstrip("@") or "selfer_pro_bot"
    safe_uname = html.escape(uname)
    text = (
        "🎲 <b>بازی‌های انیمیشنی با دایس تلگرام</b>\n"
        "┄┄┄┄┄┄┄┄┄┄\n"
        f"برای دریافت ایموجی‌های واقعی 🎰 🎲 🏀 🎯 🎳 در گروه، ربات <b>@{safe_uname}</b> باید عضو همان گروه باشد و دستور <code>/dice</code> فرستاده شود.\n\n"
        "<blockquote>• <b>در گروه (۱ تا ۴ نفره):</b> ربات را به گروه اضافه کن و دستور <code>/dice</code> بزن.\n"
        "• <b>همین حالا (تک‌نفره):</b> بدون نیاز به گروه، مستقیم در پی‌وی ربات بازی کن!</blockquote>"
    )
    kb = InlineKeyboardMarkup([
        [styled_button("➕ افزودن به گروه", url=f"https://t.me/{uname}?startgroup=dice", style="primary")],
        [styled_button("🎰 بازی تک‌نفره در پی‌وی", url=f"https://t.me/{uname}?start=dice_menu", style="success")],
        [styled_button("🔙 بازگشت", callback_data=f"gm:hp:bet:{int(host_tg_id)}")],
    ])
    return text, kb


def render_dice_setup_card(
    sess: DiceArcadeSession,
    policy: BetTierPolicy,
    *,
    pvp_rake_percent: int = PVP_RAKE_PERCENT,
) -> tuple[str, InlineKeyboardMarkup]:
    info = DICE_GAMES[sess.game_type]
    is_pv = sess.chat_type == "private"
    mode_lbl = "👤 ۱ نفره (تک‌نفره)" if sess.mode_players <= 1 else f"👥 {sess.mode_players} نفره (گروهی)"
    rake_pct = max(0, min(50, int(pvp_rake_percent)))

    lines = [
        f"{info['emoji']} <b>تنظیم میز {html.escape(info['title'])}</b>",
        f"\u200f👤 میزبان: <b>{_safe_name_html(sess.host_name)}</b>",
        "┄┄┄┄┄┄┄┄┄┄",
        f"<blockquote>{info['rules_fa']}</blockquote>",
        f"• ایموجی بازی: <code>{info['emoji']}</code>",
        f"• حالت فعلی: <b>{mode_lbl}</b>",
        f"• مبلغ شرط: <b>{sess.stake:,} 🪙 سکه</b> (مجاز: <code>{policy.min_bet:,}</code> تا <code>{policy.max_bet:,}</code>)",
    ]
    if sess.game_type == "dice_roll" and sess.mode_players <= 1:
        side_txt = "⬆️ بالا (۴ تا ۶)" if sess.side == "high" else "⬇️ پایین (۱ تا ۳)"
        lines.append(f"• انتخاب شرط: <b>{side_txt}</b>")
    if sess.mode_players > 1:
        win_share = 100 - rake_pct
        lines.append(f"• سهم برنده از کل میز: <b>{win_share}٪</b>")
    if is_pv and info["allow_pvp"]:
        lines.append("\n💡 حالت گروهی ۲ تا ۴ نفره پس از افزودن ربات به گروه با <code>/dice</code> فعال است.")

    rows: list[list] = []
    if info["allow_pvp"] and not is_pv:
        mode_row = []
        for n, lbl in ((1, "👤 ۱ نفره"), (2, "👥 ۲ نفره"), (3, "👥 ۳ نفره"), (4, "👥 ۴ نفره")):
            prefix = "✅ " if sess.mode_players == n else ""
            mode_row.append(
                styled_button(
                    f"{prefix}{lbl}",
                    callback_data=f"da:md:{sess.sid}:{n}",
                    style="success" if sess.mode_players == n else None,
                )
            )
        rows.append(mode_row)

    if sess.game_type == "dice_roll" and sess.mode_players <= 1:
        rows.append([
            styled_button(
                ("✅ " if sess.side == "high" else "") + "⬆️ بالا (4-6)",
                callback_data=f"da:sd:{sess.sid}:high",
                style="success" if sess.side == "high" else None,
            ),
            styled_button(
                ("✅ " if sess.side == "low" else "") + "⬇️ پایین (1-3)",
                callback_data=f"da:sd:{sess.sid}:low",
                style="success" if sess.side == "low" else None,
            ),
        ])

    rows.append([
        styled_button(
            f"💰 تعیین مبلغ شرط ({sess.stake:,} سکه)",
            callback_data=f"da:ask:{sess.sid}",
            style="primary",
        )
    ])
    rows.append([
        styled_button("▶️ شروع بازی", callback_data=f"da:go:{sess.sid}", style="success"),
        styled_button("❌ بستن", callback_data=f"da:x:{sess.sid}", style="danger"),
    ])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def render_dice_lobby_card(
    sess: DiceArcadeSession,
    *,
    pvp_rake_percent: int = PVP_RAKE_PERCENT,
) -> tuple[str, InlineKeyboardMarkup]:
    info = DICE_GAMES[sess.game_type]
    rake_pct = max(0, min(50, int(pvp_rake_percent)))
    total_pot = sess.stake * len(sess.players)
    _, est_win = calc_pvp_rake_and_payout(total_pot, rake_pct)

    lines = [
        f"{info['emoji']} <b>لابی گروهی {html.escape(info['title'])}</b>",
        "┄┄┄┄┄┄┄┄┄┄",
        f"• شرط ورودی: <b>{sess.stake:,} 🪙 سکه</b>",
        f"• ظرفیت: <b>{len(sess.players)} از {sess.mode_players} نفر</b> · مجموع پات: <b>{total_pot:,} سکه</b>",
        f"• جایزه فعلی برنده ({100 - rake_pct}٪): <b>{est_win:,} سکه</b>",
        "",
        "<b>بازیکنان حاضر:</b>",
    ]
    for idx, p in enumerate(sess.players, 1):
        role_tag = " (میزبان)" if int(p["tg_id"]) == int(sess.host_id) else ""
        lines.append(f"\u200f{idx}. 👤 <b>{_safe_name_html(p['name'])}</b>{role_tag}")

    rows: list[list] = [
        [styled_button(f"✋ عضویت ({sess.stake:,} سکه)", callback_data=f"da:jn:{sess.sid}", style="success")],
    ]
    ctrl_row: list = []
    if len(sess.players) >= 2:
        ctrl_row.append(styled_button("▶️ شروع راند", callback_data=f"da:st:{sess.sid}", style="primary"))
    ctrl_row.append(styled_button("🚪 خروج", callback_data=f"da:lv:{sess.sid}"))
    rows.append(ctrl_row)
    rows.append([styled_button("❌ لغو میز و برگشت سکه", callback_data=f"da:x:{sess.sid}", style="danger")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def render_dice_rolling_card(
    sess: DiceArcadeSession,
    *,
    prev_tie_rolls: dict[int, int] | None = None,
) -> tuple[str, InlineKeyboardMarkup | None]:
    info = DICE_GAMES[sess.game_type]
    is_tb = sess.tiebreak_round > 0
    header = (
        f"{info['emoji']} <b>راند مرگ ناگهانی (تساوی‌شکن {sess.tiebreak_round})!</b>"
        if is_tb
        else f"{info['emoji']} <b>نوبت ارسال ایموجی — {html.escape(info['title'])}</b>"
    )
    lines = [
        header,
        "┄┄┄┄┄┄┄┄┄┄",
        f"• مبلغ شرط: <b>{sess.stake:,} 🪙 سکه</b>"
        + (f" · پات: <b>{sess.stake * len(sess.players):,} سکه</b>" if sess.mode_players > 1 else ""),
    ]
    if sess.game_type == "dice_roll" and sess.mode_players <= 1:
        side_txt = "⬆️ بالا (۴ تا ۶)" if sess.side == "high" else "⬇️ پایین (۱ تا ۳)"
        lines.append(f"• انتخاب شما: <b>{side_txt}</b>")

    if prev_tie_rolls:
        lines.append("\n⚔️ <b>تساوی در راند قبل!</b> فقط نفرات برتر زیر دوباره پرتاب کنند:")
        for uid in sess.active_rollers:
            prev_v = prev_tie_rolls.get(uid)
            v_str = f" (امتیاز قبلی: <code>{prev_v}</code>)" if prev_v is not None else ""
            lines.append(f"\u200f• 🎯 <b>{_safe_name_html(sess.player_name(uid))}</b>{v_str}")

    lines.append("")
    if sess.mode_players <= 1:
        if sess.chat_type == "private":
            lines.append(
                f"👇 روی همین پیام <b>ریپلای</b> بزن یا مستقیم ایموجی <code>{info['emoji']}</code> را بفرست! "
                "(فقط اولین ایموجی تو ثبت می‌شود)"
            )
        else:
            lines.append(
                f"👇 روی همین پیام <b>ریپلای</b> بزن و ایموجی <code>{info['emoji']}</code> را بفرست! "
                "(فقط اولین ایموجی تو ثبت می‌شود)"
            )
    else:
        lines.append(
            f"👇 هر یک از بازیکنان زیر روی همین پیام <b>ریپلای</b> بزند و ایموجی <code>{info['emoji']}</code> را بفرستد "
            "(فقط اولین پرتاب هر نفر ثبت می‌شود):"
        )
        for uid in sess.active_rollers:
            done = uid in sess.rolls
            st_lbl = "✅ ثبت شد" if done else "⏳ منتظر پرتاب…"
            lines.append(f"\u200f• <b>{_safe_name_html(sess.player_name(uid))}</b> — {st_lbl}")

    rows: list[list] = []
    if sess.mode_players <= 1 and not sess.rolls and not sess.settled:
        rows.append([styled_button("❌ انصراف و بازگشت سکه", callback_data=f"da:rf:{sess.sid}", style="danger")])
    return "\n".join(lines), (InlineKeyboardMarkup(rows) if rows else None)


def render_dice_finished_pve_card(
    sess: DiceArcadeSession,
    calc_res: dict[str, Any],
    settled_payout: int,
    new_balance: int,
) -> tuple[str, InlineKeyboardMarkup]:
    info = DICE_GAMES[sess.game_type]
    val = int(calc_res["value"])
    is_win = settled_payout > sess.stake
    is_push = settled_payout == sess.stake and sess.stake > 0

    if is_win:
        badge = "🏆 <b>نتیجه: برد!</b>"
    elif is_push:
        badge = "🤝 <b>نتیجه: مساوی (برگشت سکه)</b>"
    else:
        badge = "💥 <b>نتیجه: باخت</b>"

    lines = [
        f"{info['emoji']} <b>پایان {html.escape(info['title'])}</b>",
        f"\u200f👤 بازیکن: <b>{_safe_name_html(sess.host_name)}</b>",
        "┄┄┄┄┄┄┄┄┄┄",
        badge,
        f"• خروجی ایموجی: <b>{html.escape(str(calc_res['detail_fa']))}</b> (مقدار <code>{val}</code>)",
        f"• شرح: {html.escape(str(calc_res['outcome_fa']))}",
        f"• شرط: <b>{sess.stake:,} 🪙</b> · دریافتی: <b>{settled_payout:,} 🪙</b>",
        f"• موجودی فعلی: <b>{new_balance:,} 🪙 سکه</b>",
    ]
    kb = InlineKeyboardMarkup([
        [
            styled_button("🔁 بازی دوباره", callback_data=f"da:again:{sess.code}", style="primary"),
            styled_button("🎮 منوی بازی‌ها", callback_data="da:menu"),
        ],
    ])
    return "\n".join(lines), kb


def render_dice_finished_pvp_card(
    sess: DiceArcadeSession,
    *,
    final_rolls: dict[int, int],
    full_tie_refund: bool = False,
) -> tuple[str, InlineKeyboardMarkup]:
    info = DICE_GAMES[sess.game_type]
    total_pot = sess.stake * len(sess.players)
    lines = [
        f"{info['emoji']} <b>پایان رقابت {html.escape(info['title'])}</b>",
        "┄┄┄┄┄┄┄┄┄┄",
    ]
    if full_tie_refund:
        lines.append("🤝 <b>تساوی کامل — کل سکه بازیکنان برگردانده شد.</b>")
    elif sess.winner_id is not None:
        lines.append(f"\u200f🏆 برنده: <b>{_safe_name_html(sess.player_name(sess.winner_id))}</b>")
        lines.append(
            f"• مجموع میز: <b>{total_pot:,} 🪙</b> · جایزه خالص برنده: <b>{sess.payout:,} 🪙 سکه</b>"
        )

    lines.append("\n<b>امتیاز راند پایانی:</b>")
    ranked = sorted(
        sess.active_rollers,
        key=lambda u: int(final_rolls.get(u, 0)),
        reverse=True,
    )
    for uid in ranked:
        v = final_rolls.get(uid, 0)
        crown = " 🏆" if (not full_tie_refund and uid == sess.winner_id) else ""
        lines.append(f"\u200f• <b>{_safe_name_html(sess.player_name(uid))}</b>: <code>{v}</code>{crown}")

    kb = InlineKeyboardMarkup([
        [
            styled_button("🔁 بازی دوباره", callback_data=f"da:again:{sess.code}", style="primary"),
            styled_button("🎮 منوی بازی‌ها", callback_data="da:menu"),
        ],
    ])
    return "\n".join(lines), kb


# ═══════════════════════════════════════════════════
# دستورات و کالبک‌ها (`/dice`, `da:*`, `/start dice_menu`)
# ═══════════════════════════════════════════════════


async def open_dice_menu_message(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    show_hub_back: bool = False,
) -> None:
    msg = update.effective_message
    tg_user = update.effective_user
    chat = update.effective_chat
    if msg is None or tg_user is None or chat is None:
        return

    clear_stake_prompts_for_user(chat.id, tg_user.id)
    econ_snap = await get_economy_snapshot()
    if not is_bet_game_enabled_in_snapshot(econ_snap, "dice_slot"):
        await msg.reply_text(f"🔴 {_DICE_DISABLED_TOAST}", parse_mode="HTML")
        return

    uname = resolve_bot_username(context)
    user = await db.get_user(int(tg_user.id))
    if user is None:
        await msg.reply_text(
            "⚠️ برای بازی با سکه ابتدا در پی‌وی ربات عضو شو:\n"
            f"🔗 لینک ورود به ربات: https://t.me/{uname}?start=dice_menu",
            link_preview_options=_NO_PREVIEW,
        )
        return
    if bool(user.get("is_banned")):
        if chat.type == "private":
            await msg.reply_text("⛔ حساب کاربری شما مسدود است.")
        return
    if not await is_dice_arcade_user_allowed(int(user["id"]), user=user):
        await msg.reply_text("⛔ بخش بازی‌ها در حال حاضر برای شما فعال نیست.")
        return

    text, kb = render_dice_menu(show_hub_back=show_hub_back and chat.type == "private")
    await msg.reply_text(
        text,
        parse_mode="HTML",
        reply_markup=kb,
        link_preview_options=_NO_PREVIEW,
    )


async def cmd_dice_panel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await open_dice_menu_message(update, context, show_hub_back=False)


async def cb_dice_arcade(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return
    from_user = query.from_user
    msg = query.message
    if not from_user or not msg:
        await query.answer("❌ پیام نامعتبر است.", show_alert=True)
        return

    actor_tg = int(from_user.id)
    actor_name = _actor_display_name(from_user)
    chat_id = int(msg.chat_id)
    chat_type = str(getattr(msg.chat, "type", "private") or "private")
    parts = query.data.split(":")
    if len(parts) < 2 or parts[0] != "da":
        await query.answer("❌ دستور نامعتبر", show_alert=True)
        return

    sub = parts[1]

    if sub == "close" and len(parts) == 2:
        clear_stake_prompts_for_user(chat_id, actor_tg)
        await query.answer()
        await _safe_edit_query(query, "❌ منوی بازی‌های انیمیشنی بسته شد.", None)
        return

    if sub == "menu" and len(parts) == 2:
        user = await db.get_user(actor_tg)
        if user is None:
            await query.answer("⚠️ ابتدا ربات را با /start راه‌اندازی کنید.", show_alert=True)
            return
        if bool(user.get("is_banned")):
            await query.answer("⛔ حساب کاربری شما مسدود است.", show_alert=True)
            return
        if not await is_dice_arcade_user_allowed(int(user["id"]), user=user):
            await query.answer("⛔ بخش بازی‌ها در حال حاضر برای شما فعال نیست.", show_alert=True)
            return
        econ_snap = await get_economy_snapshot()
        if not is_bet_game_enabled_in_snapshot(econ_snap, "dice_slot"):
            await query.answer(_DICE_DISABLED_TOAST, show_alert=True)
            return
        await query.answer()
        t_menu, kb_menu = render_dice_menu(show_hub_back=(chat_type == "private"))
        await _safe_edit_query(query, t_menu, kb_menu)
        return

    if sub in ("new", "again") and len(parts) == 3:
        code = parts[2]
        game_type = DICE_CODE_MAP.get(code)
        if game_type is None:
            await query.answer("❌ بازی نامعتبر است.", show_alert=True)
            return
        user = await db.get_user(actor_tg)
        if user is None:
            await query.answer("⚠️ ابتدا ربات را با /start راه‌اندازی کنید.", show_alert=True)
            return
        if bool(user.get("is_banned")):
            await query.answer("⛔ حساب کاربری شما مسدود است.", show_alert=True)
            return
        if not await is_dice_arcade_user_allowed(int(user["id"]), user=user):
            await query.answer("⛔ بخش بازی‌ها در حال حاضر برای شما فعال نیست.", show_alert=True)
            return
        econ_snap = await get_economy_snapshot()
        if not is_bet_game_enabled_in_snapshot(econ_snap, game_type):
            await query.answer(_DICE_DISABLED_TOAST, show_alert=True)
            return

        tier_order = user_level_from_tier_slug(user.get("tier_slug"))
        policy = bet_policy_from_snapshot(econ_snap, tier_order)
        live_rake_pct = int(econ_snap.get("pvp_rake_percent", PVP_RAKE_PERCENT))
        info = DICE_GAMES[game_type]

        detach_dice_panel_index(chat_id, int(msg.message_id))
        sess = DiceArcadeSession(
            sid=new_dice_sid(),
            game_type=game_type,
            code=code,
            emoji=str(info["emoji"]),
            chat_id=chat_id,
            chat_type=chat_type,
            panel_message_id=int(msg.message_id),
            host_id=actor_tg,
            host_name=actor_name,
            mode_players=1,
            stake=int(policy.min_bet),
            side="high",
            phase="setup",
        )
        register_dice_session(sess)
        await query.answer(f"{info['emoji']} میز تنظیم شد!")
        t_set, kb_set = render_dice_setup_card(sess, policy, pvp_rake_percent=live_rake_pct)
        await _safe_edit_query(query, t_set, kb_set)
        return

    if len(parts) < 3:
        await query.answer("❌ دستور نامعتبر", show_alert=True)
        return

    sid = parts[2]
    sess = get_dice_session(sid)
    if sess is None:
        await query.answer("⏳ این میز منقضی شده یا بسته شده است؛ با /dice میز جدید بساز.", show_alert=True)
        return

    lock = get_session_lock(sess.lock_key())
    async with lock:
        sess = get_dice_session(sid)
        if sess is None:
            await query.answer("⏳ این میز منقضی شده یا بسته شده است.", show_alert=True)
            return

        # ── تنظیمات حالت ۱ تا ۴ نفره (`da:md:<sid>:<1..4>`) ──
        if sub == "md" and len(parts) == 4:
            if actor_tg != sess.host_id:
                await query.answer("⛔ فقط سازنده میز می‌تواند تعداد نفرات را تغییر دهد.", show_alert=True)
                return
            if sess.phase != "setup":
                await query.answer("این بازی قبلاً شروع شده است.", show_alert=True)
                return
            try:
                cnt = int(parts[3])
            except ValueError:
                await query.answer("❌ مقدار نامعتبر", show_alert=True)
                return
            info = DICE_GAMES[sess.game_type]
            if cnt < 1 or cnt > int(info["max_players"]) or (cnt > 1 and (not info["allow_pvp"] or sess.chat_type == "private")):
                await query.answer("این حالت برای این بازی یا چت در دسترس نیست.", show_alert=True)
                return

            user = await db.get_user(actor_tg)
            econ_snap = await get_economy_snapshot()
            tier_order = user_level_from_tier_slug((user or {}).get("tier_slug"))
            policy = bet_policy_from_snapshot(econ_snap, tier_order)
            live_rake = int(econ_snap.get("pvp_rake_percent", PVP_RAKE_PERCENT))

            sess.mode_players = cnt
            sess.touch()
            await query.answer(f"✅ حالت بازی: {cnt} نفره")
            t_set, kb_set = render_dice_setup_card(sess, policy, pvp_rake_percent=live_rake)
            await _safe_edit_query(query, t_set, kb_set)
            return

        # ── انتخاب بالا/پایین در تاس تک‌نفره (`da:sd:<sid>:<high|low>`) ──
        if sub == "sd" and len(parts) == 4:
            if actor_tg != sess.host_id:
                await query.answer("⛔ فقط سازنده میز می‌تواند انتخاب را تغییر دهد.", show_alert=True)
                return
            if sess.phase != "setup" or sess.game_type != "dice_roll" or sess.mode_players > 1:
                await query.answer("❌ تغییر انتخاب در این حالت ممکن نیست.", show_alert=True)
                return
            choice = parts[3]
            if choice not in ("high", "low"):
                await query.answer("❌ انتخاب نامعتبر", show_alert=True)
                return

            user = await db.get_user(actor_tg)
            econ_snap = await get_economy_snapshot()
            tier_order = user_level_from_tier_slug((user or {}).get("tier_slug"))
            policy = bet_policy_from_snapshot(econ_snap, tier_order)

            sess.side = choice
            sess.touch()
            await query.answer("✅ انتخاب ثبت شد")
            t_set, kb_set = render_dice_setup_card(sess, policy)
            await _safe_edit_query(query, t_set, kb_set)
            return

        # ── درخواست پرامپت ریپلای مبلغ شرط (`da:ask:<sid>`) ──
        if sub == "ask" and len(parts) == 3:
            if actor_tg != sess.host_id:
                await query.answer("⛔ فقط سازنده میز می‌تواند مبلغ شرط را تعیین کند.", show_alert=True)
                return
            if sess.phase != "setup":
                await query.answer("این بازی قبلاً شروع شده است.", show_alert=True)
                return

            user = await db.get_user(actor_tg)
            econ_snap = await get_economy_snapshot()
            tier_order = user_level_from_tier_slug((user or {}).get("tier_slug"))
            policy = bet_policy_from_snapshot(econ_snap, tier_order)

            prompt_txt = (
                "💰 <b>تعیین مبلغ شرط</b>\n"
                f"\u200f👤 میزبان: <b>{_safe_name_html(sess.host_name)}</b>\n"
                f"روی همین پیام <b>ریپلای</b> بزن و فقط عدد مبلغ شرط را بفرست "
                f"(بین <b>{policy.min_bet:,}</b> تا <b>{policy.max_bet:,}</b> سکه):"
            )
            prompt_msg = await context.bot.send_message(
                chat_id=sess.chat_id,
                text=prompt_txt,
                parse_mode="HTML",
                reply_to_message_id=sess.panel_message_id,
                link_preview_options=_NO_PREVIEW,
            )
            register_stake_prompt(sess.chat_id, int(prompt_msg.message_id), sess.sid, sess.host_id)
            sess.touch()
            await query.answer("💬 مبلغ شرط را روی پیام جدید ریپلای کنید.")
            return

        # ── بستن / لغو میز (`da:x:<sid>`) ──
        if sub == "x" and len(parts) == 3:
            if actor_tg != sess.host_id:
                await query.answer("⛔ فقط سازنده میز می‌تواند این میز را ببندد.", show_alert=True)
                return
            if sess.phase == "setup":
                sess.phase = "cancelled"
                sess.settled = True
                unregister_dice_session(sess.sid)
                clear_stake_prompts_for_session(sess.sid)
                await query.answer("میز بسته شد.")
                await _safe_edit_query(query, "❌ میز تنظیم بازی بسته شد.", None)
                return
            if sess.phase == "lobby" and sess.escrow_session_id is not None:
                await db.refund_betting_session(sess.escrow_session_id, status="cancelled")
                sess.phase = "cancelled"
                sess.settled = True
                unregister_dice_session(sess.sid)
                await query.answer("میز لغو شد و سکه تمام اعضا برگشت داده شد.")
                await _safe_edit_query(
                    query,
                    "❌ میز گروهی توسط میزبان لغو شد و سکه همه بازیکنان برگردانده شد.",
                    None,
                )
                return
            await query.answer("⛔ پس از شروع پرتاب امکان لغو میز وجود ندارد.", show_alert=True)
            return

        # ── انصراف تک‌نفره پیش از پرتاب (`da:rf:<sid>`) ──
        if sub == "rf" and len(parts) == 3:
            if actor_tg != sess.host_id:
                await query.answer("⛔ فقط صاحب این بازی می‌تواند انصراف دهد.", show_alert=True)
                return
            if sess.mode_players > 1 or sess.phase != "rolling" or sess.settled or sess.rolls:
                await query.answer("⛔ پس از ثبت اولین پرتاب، امکان انصراف وجود ندارد.", show_alert=True)
                return
            if sess.escrow_session_id is not None:
                ref_res = await db.refund_betting_session(sess.escrow_session_id, status="cancelled")
                if not ref_res.get("ok"):
                    await query.answer("⏳ این بازی قبلاً بسته یا تسویه شده است.", show_alert=True)
                    return
            sess.phase = "cancelled"
            sess.settled = True
            sess.render_seq += 1
            unregister_dice_session(sess.sid)
            await query.answer("✅ سکه شرط به حسابت برگردانده شد.")
            await _safe_edit_query(
                query,
                f"↩️ انصراف ثبت شد — <b>{sess.stake:,} 🪙 سکه</b> به موجودی شما برگشت.",
                InlineKeyboardMarkup([[styled_button("🎮 منوی بازی‌ها", callback_data="da:menu")]]),
            )
            return

        # ── شروع بازی از setup (`da:go:<sid>`) ──
        if sub == "go" and len(parts) == 3:
            if actor_tg != sess.host_id:
                await query.answer("⛔ فقط سازنده میز می‌تواند بازی را شروع کند.", show_alert=True)
                return
            if sess.phase != "setup":
                await query.answer("این بازی قبلاً شروع شده است.", show_alert=True)
                return

            user = await db.get_user(actor_tg)
            if user is None:
                await query.answer("⚠️ ابتدا ربات را با /start راه‌اندازی کنید.", show_alert=True)
                return
            if bool(user.get("is_banned")):
                await query.answer("⛔ حساب کاربری شما مسدود است.", show_alert=True)
                return
            if not await is_dice_arcade_user_allowed(int(user["id"]), user=user):
                await query.answer("⛔ بخش بازی‌ها در حال حاضر برای شما فعال نیست.", show_alert=True)
                return

            econ_snap = await get_economy_snapshot()
            if not is_bet_game_enabled_in_snapshot(econ_snap, sess.game_type):
                await query.answer(_DICE_DISABLED_TOAST, show_alert=True)
                return

            tier_order = user_level_from_tier_slug(user.get("tier_slug"))
            policy = bet_policy_from_snapshot(econ_snap, tier_order)
            live_rake_pct = int(econ_snap.get("pvp_rake_percent", PVP_RAKE_PERCENT))
            max_pvp = max(1, int(econ_snap.get("max_concurrent_pvp_per_user", 2)))
            dk = tehran_day_key()
            skey = f"da:{sess.sid}:{int(time.time() * 1000)}"

            clear_stake_prompts_for_session(sess.sid)

            if sess.mode_players <= 1:
                st_res = await db.start_pve_betting_session(
                    skey,
                    sess.game_type,
                    actor_tg,
                    sess.stake,
                    policy,
                    dk,
                    inline_message_id=f"msg:{sess.chat_id}:{sess.panel_message_id}",
                )
                if not st_res.get("ok"):
                    await query.answer(_map_escrow_error(str(st_res.get("error") or ""), policy), show_alert=True)
                    return
                escrow_id = int(st_res["session"]["id"])
                link_dice_escrow(sess, escrow_id)
                sess.players = [{"tg_id": actor_tg, "name": sess.host_name}]
                sess.active_rollers = [actor_tg]
                sess.rolls.clear()
                sess.phase = "rolling"
                sess.render_seq += 1
                sess.touch()
                await query.answer(f"{sess.emoji} بازی شروع شد! ایموجی را بفرست.")
                t_roll, kb_roll = render_dice_rolling_card(sess)
                await _safe_edit_query(query, t_roll, kb_roll)
                return

            # PvP Lobby
            lob_res = await db.create_pvp_betting_lobby(
                skey,
                sess.game_type,
                actor_tg,
                sess.stake,
                live_rake_pct,
                policy,
                dk,
                max_players=sess.mode_players,
                inline_message_id=f"msg:{sess.chat_id}:{sess.panel_message_id}",
                max_concurrent_pvp=max_pvp,
            )
            if not lob_res.get("ok"):
                await query.answer(
                    _map_escrow_error(str(lob_res.get("error") or ""), policy, max_pvp=max_pvp),
                    show_alert=True,
                )
                return
            escrow_id = int(lob_res["session"]["id"])
            link_dice_escrow(sess, escrow_id)
            sess.players = [{"tg_id": actor_tg, "name": sess.host_name}]
            sess.phase = "lobby"
            sess.render_seq += 1
            sess.touch()
            await query.answer(f"{sess.emoji} لابی {sess.mode_players} نفره باز شد!")
            t_lob, kb_lob = render_dice_lobby_card(sess, pvp_rake_percent=live_rake_pct)
            await _safe_edit_query(query, t_lob, kb_lob)
            return

        # ── عضویت در لابی PvP (`da:jn:<sid>`) ──
        if sub == "jn" and len(parts) == 3:
            if sess.phase != "lobby" or sess.escrow_session_id is None:
                await query.answer("⏳ این لابی دیگر باز نیست.", show_alert=True)
                return
            if any(int(p["tg_id"]) == actor_tg for p in sess.players):
                await query.answer("قبلاً عضو این میز شده‌اید.", show_alert=True)
                return

            joiner = await db.get_user(actor_tg)
            if joiner is None:
                uname = resolve_bot_username(context)
                await query.answer(
                    f"ابتدا در پی‌وی @{uname} دکمه Start را بزنید تا ثبت‌نام شوید.",
                    show_alert=True,
                )
                return
            if bool(joiner.get("is_banned")):
                await query.answer("⛔ حساب کاربری شما مسدود است.", show_alert=True)
                return
            if not await is_dice_arcade_user_allowed(int(joiner["id"])):
                await query.answer("⛔ بخش بازی‌ها در حال حاضر برای شما فعال نیست.", show_alert=True)
                return

            econ_snap = await get_economy_snapshot()
            if not is_bet_game_enabled_in_snapshot(econ_snap, sess.game_type):
                await query.answer(_DICE_DISABLED_TOAST, show_alert=True)
                return

            j_tier = user_level_from_tier_slug(joiner.get("tier_slug"))
            j_policy = bet_policy_from_snapshot(econ_snap, j_tier)
            max_pvp = max(1, int(econ_snap.get("max_concurrent_pvp_per_user", 2)))
            live_rake = int(econ_snap.get("pvp_rake_percent", PVP_RAKE_PERCENT))
            dk = tehran_day_key()

            join_res = await db.join_pvp_betting_lobby(
                sess.escrow_session_id,
                actor_tg,
                j_policy,
                dk,
                max_concurrent_pvp=max_pvp,
            )
            if not join_res.get("ok"):
                err = str(join_res.get("error") or "")
                if err in ("lobby_expired", "lobby_not_open"):
                    unregister_dice_session(sess.sid)
                    await query.answer("⏳ مهلت این میز تمام شده است.", show_alert=True)
                    await _safe_edit_query(query, "⏳ مهلت این میز به پایان رسید.", None)
                    return
                await query.answer(_map_escrow_error(err, j_policy, max_pvp=max_pvp), show_alert=True)
                return

            sess.players.append({"tg_id": actor_tg, "name": actor_name})
            sess.touch()

            if len(sess.players) >= sess.mode_players:
                act_res = await db.activate_pvp_betting_session(sess.escrow_session_id, min_players=2)
                if not act_res.get("ok"):
                    try:
                        await db.refund_betting_session(sess.escrow_session_id, status="refunded")
                    except Exception:
                        pass
                    unregister_dice_session(sess.sid)
                    await query.answer("⏳ مهلت این میز تمام شده است.", show_alert=True)
                    await _safe_edit_query(query, "⏳ مهلت این میز به پایان رسید.", None)
                    return

                sess.phase = "rolling"
                sess.active_rollers = sess.player_ids()
                sess.rolls.clear()
                sess.render_seq += 1
                await query.answer(f"{sess.emoji} ظرفیت تکمیل شد و بازی شروع شد!")
                t_roll, kb_roll = render_dice_rolling_card(sess)
                await _safe_edit_query(query, t_roll, kb_roll)
                return

            await query.answer(f"✅ وارد میز شدی! ({len(sess.players)}/{sess.mode_players})")
            t_lob, kb_lob = render_dice_lobby_card(sess, pvp_rake_percent=live_rake)
            await _safe_edit_query(query, t_lob, kb_lob)
            return

        # ── خروج غیرمیزبان از لابی (`da:lv:<sid>`) ──
        if sub == "lv" and len(parts) == 3:
            if sess.phase != "lobby" or sess.escrow_session_id is None:
                await query.answer("⏳ این لابی دیگر باز نیست.", show_alert=True)
                return
            if actor_tg == sess.host_id:
                await query.answer("میزبان برای بستن میز باید دکمه «❌ لغو میز» را بزند.", show_alert=True)
                return
            lv_res = await db.refund_single_lobby_entry(sess.escrow_session_id, actor_tg)
            if not lv_res.get("ok"):
                await query.answer(_map_escrow_error(str(lv_res.get("error") or ""), BetTierPolicy(1, 5, 50, (), 200, 120)), show_alert=True)
                return
            sess.players = [p for p in sess.players if int(p["tg_id"]) != actor_tg]
            sess.touch()
            econ_snap = await get_economy_snapshot()
            live_rake = int(econ_snap.get("pvp_rake_percent", PVP_RAKE_PERCENT))
            await query.answer("✅ از میز خارج شدی و سکه شرطت برگشت.")
            t_lob, kb_lob = render_dice_lobby_card(sess, pvp_rake_percent=live_rake)
            await _safe_edit_query(query, t_lob, kb_lob)
            return

        # ── شروع زودتر لابی با >= ۲ نفر (`da:st:<sid>`) ──
        if sub == "st" and len(parts) == 3:
            if actor_tg != sess.host_id:
                await query.answer("⛔ فقط میزبان می‌تواند بازی را شروع کند.", show_alert=True)
                return
            if sess.phase != "lobby" or sess.escrow_session_id is None:
                await query.answer("این میز در حالت لابی نیست.", show_alert=True)
                return
            if len(sess.players) < 2:
                await query.answer("حداقل ۲ بازیکن برای شروع لازم است.", show_alert=True)
                return
            act_res = await db.activate_pvp_betting_session(sess.escrow_session_id, min_players=2)
            if not act_res.get("ok"):
                await query.answer("⏳ امکان شروع این میز وجود ندارد.", show_alert=True)
                return
            sess.phase = "rolling"
            sess.active_rollers = sess.player_ids()
            sess.rolls.clear()
            sess.render_seq += 1
            sess.touch()
            await query.answer(f"{sess.emoji} راند شروع شد! ایموجی را بفرستید.")
            t_roll, kb_roll = render_dice_rolling_card(sess)
            await _safe_edit_query(query, t_roll, kb_roll)
            return

    await query.answer("❌ دستور نامعتبر", show_alert=True)


# ═══════════════════════════════════════════════════
# ورودی مبلغ با ریپلای + هندلر دایس ضدتقلب
# ═══════════════════════════════════════════════════


async def try_handle_dice_stake_reply(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> bool:
    """
    بررسی پیام متنی ریپلای‌شده روی پرامپت مبلغ شرط.
    فقط از سازندهٔ همان میز پذیرفته می‌شود؛ سایر اعضا در گروه نادیده گرفته می‌شوند.
    """
    msg = update.effective_message
    from_user = update.effective_user
    reply_msg = getattr(msg, "reply_to_message", None) if msg is not None else None
    if msg is None or from_user is None or reply_msg is None or not getattr(msg, "text", None):
        return False

    chat_id = int(msg.chat_id)
    reply_id = int(reply_msg.message_id)
    prompt = get_stake_prompt(chat_id, reply_id)
    if prompt is None:
        return False

    sid, host_id = prompt
    sender_id = int(from_user.id)
    if sender_id != int(host_id):
        # عضو دیگر در گروه روی پیام پرامپت ریپلای زده: بدون مصرف پرامپت و بدون تغییر شرط نادیده بگیر
        return True

    sess = get_dice_session(sid)
    if sess is None or sess.phase != "setup":
        pop_stake_prompt(chat_id, reply_id)
        return True

    user = await db.get_user(sender_id)
    econ_snap = await get_economy_snapshot()
    tier_order = user_level_from_tier_slug((user or {}).get("tier_slug"))
    policy = bet_policy_from_snapshot(econ_snap, tier_order)
    live_rake = int(econ_snap.get("pvp_rake_percent", PVP_RAKE_PERCENT))

    amount, err_msg = parse_strict_stake_input(msg.text, policy.min_bet, policy.max_bet)
    if amount is None:
        await msg.reply_text(
            html.escape(err_msg or "❌ عدد معتبر وارد کن."),
            parse_mode="HTML",
            reply_to_message_id=msg.message_id,
        )
        return True

    lock = get_session_lock(sess.lock_key())
    async with lock:
        sess = get_dice_session(sid)
        if sess is None or sess.phase != "setup":
            pop_stake_prompt(chat_id, reply_id)
            return True
        sess.stake = amount
        sess.touch()
        pop_stake_prompt(chat_id, reply_id)
        t_set, kb_set = render_dice_setup_card(sess, policy, pvp_rake_percent=live_rake)

    await _safe_edit_bot(context.bot, sess.chat_id, sess.panel_message_id, t_set, kb_set)
    await msg.reply_text(
        f"✅ مبلغ شرط میز روی <b>{amount:,} 🪙 سکه</b> تنظیم شد.",
        parse_mode="HTML",
        reply_to_message_id=msg.message_id,
    )
    return True


async def handle_dice_group_stake_reply(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    await try_handle_dice_stake_reply(update, context)


async def handle_dice_roll(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """
    دریافت ایموجی دایس تلگرام در پی‌وی و گروه:
      • O(1) بدون هیچ کوئری دیتابیس برای دایس‌های عادی.
      • رد اکید دایس فورواردی (forward_origin) و دایس رباتی (via_bot).
      • ثبت منحصراً اولین پرتاب مجاز، تسویه اتمیک داخل قفل، و صبر انیمیشن خارج قفل.
    """
    msg = update.effective_message
    from_user = update.effective_user
    if msg is None or from_user is None or getattr(msg, "dice", None) is None:
        return

    chat_id = int(msg.chat_id)
    chat_type = str(getattr(msg.chat, "type", "private") or "private")
    sender_id = int(from_user.id)
    dice_obj = msg.dice
    emoji = str(getattr(dice_obj, "emoji", "") or "")
    value = int(getattr(dice_obj, "value", 0) or 0)

    # 1) جستجوی O(1) نشست (بدون هیچ دسترسی به DB روی دایس غیربازی)
    sess: DiceArcadeSession | None = None
    if msg.reply_to_message is not None:
        sess = get_dice_session_by_panel(chat_id, int(msg.reply_to_message.message_id))
    elif chat_type == "private":
        sess = find_unique_pv_rolling_session(chat_id, sender_id, emoji)

    if sess is None:
        return

    # 2) گارد ضدتقلب PTB 21.5: فورواردی (forward_origin) یا via_bot ممنوع
    if getattr(msg, "forward_origin", None) is not None or getattr(msg, "via_bot", None) is not None:
        if sess.phase == "rolling" and not sess.settled and sender_id in sess.active_rollers:
            await msg.reply_text(
                "⚠️ ایموجی فورواردی یا ارسالی از طریق ربات معتبر نیست؛ ایموجی را مستقیم خودت بفرست.",
                reply_to_message_id=msg.message_id,
            )
        return

    edit_text: str | None = None
    edit_kb: InlineKeyboardMarkup | None = None
    target_chat_id = int(sess.chat_id)
    target_panel_id = int(sess.panel_message_id)
    my_seq = 0

    lock = get_session_lock(sess.lock_key())
    async with lock:
        sess = get_dice_session(sess.sid)
        if sess is None or sess.phase != "rolling" or sess.settled:
            return
        if emoji != sess.emoji:
            return
        if sender_id not in sess.active_rollers:
            return
        # فقط اولین ایموجی هر بازیکن ثبت می‌شود!
        if sender_id in sess.rolls:
            return

        sess.rolls[sender_id] = value
        sess.touch()
        sess.render_seq += 1
        my_seq = sess.render_seq

        if sess.mode_players <= 1:
            # ── PvE: محاسبه + تسویه اتمیک داخل قفل ──
            calc_res = calc_dice_pve_payout(sess.game_type, sess.stake, value, side=sess.side)
            host_user = await db.get_user(sess.host_id)
            econ_snap = await get_economy_snapshot()
            tier_order = user_level_from_tier_slug((host_user or {}).get("tier_slug"))
            policy = bet_policy_from_snapshot(econ_snap, tier_order)
            max_cap = int(policy.max_payout_per_game)
            dk = tehran_day_key()

            settle_res = await db.settle_pve_session(
                sess.escrow_session_id,
                calc_res["payout"],
                max_cap,
                dk,
            )
            sess.settled = True
            sess.phase = "finished"
            detach_dice_panel_index(target_chat_id, target_panel_id)

            if settle_res.get("ok"):
                settled_payout = int(settle_res.get("payout") or 0)
                new_bal = int(settle_res.get("balance") or 0)
                edit_text, edit_kb = render_dice_finished_pve_card(
                    sess, calc_res, settled_payout, new_bal
                )
            else:
                err_txt = _map_escrow_error(str(settle_res.get("error") or ""), policy)
                edit_text = f"⚠️ {html.escape(err_txt)}"
                edit_kb = InlineKeyboardMarkup([[styled_button("🎮 منوی بازی‌ها", callback_data="da:menu")]])

        else:
            # ── PvP گروهی (۲ تا ۴ نفره) ──
            if len(sess.rolls) < len(sess.active_rollers):
                edit_text, edit_kb = render_dice_rolling_card(sess)
            else:
                max_val = max(int(sess.rolls[u]) for u in sess.active_rollers)
                top_players = [u for u in sess.active_rollers if int(sess.rolls[u]) == max_val]
                final_rolls = dict(sess.rolls)

                if len(top_players) == 1:
                    winner_id = int(top_players[0])
                    dk = tehran_day_key()
                    pvp_res = await db.settle_pvp_session(
                        sess.escrow_session_id,
                        winner_id,
                        dk,
                    )
                    sess.settled = True
                    sess.phase = "finished"
                    sess.winner_id = winner_id
                    sess.payout = int(pvp_res.get("payout") or 0)
                    sess.rake_burned = int(pvp_res.get("rake_burned") or 0)
                    detach_dice_panel_index(target_chat_id, target_panel_id)
                    edit_text, edit_kb = render_dice_finished_pvp_card(
                        sess,
                        final_rolls=final_rolls,
                        full_tie_refund=False,
                    )
                elif sess.tiebreak_round < MAX_TIEBREAK_ROUNDS:
                    sess.tiebreak_round += 1
                    sess.active_rollers = list(top_players)
                    sess.rolls.clear()
                    edit_text, edit_kb = render_dice_rolling_card(
                        sess,
                        prev_tie_rolls=final_rolls,
                    )
                else:
                    if sess.escrow_session_id is not None:
                        await db.refund_betting_session(sess.escrow_session_id, status="refunded")
                    sess.settled = True
                    sess.phase = "finished"
                    detach_dice_panel_index(target_chat_id, target_panel_id)
                    edit_text, edit_kb = render_dice_finished_pvp_card(
                        sess,
                        final_rolls=final_rolls,
                        full_tie_refund=True,
                    )

    if edit_text is None:
        return

    # صبر خارج از قفل تا انیمیشن کلاینت تلگرام کامل شود (بدون اسپویل)
    delay = float(DICE_ANIMATION_DELAY_SECONDS or 0.0)
    if delay > 0:
        await asyncio.sleep(delay)

    # جلوگیری از رونویسی حالت جدیدتر اگر هم‌زمان پرتاب بعدی ثبت شده باشد
    latest = get_dice_session(sess.sid)
    if latest is not None and latest.render_seq != my_seq:
        return

    await _safe_edit_bot(context.bot, target_chat_id, target_panel_id, edit_text, edit_kb)
