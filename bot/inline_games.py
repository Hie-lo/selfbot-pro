"""
هندلرها و کارت‌های تعاملی بازی‌های Inline (Phase 9):
  • منوی پاپ‌آپ `@bot_username` بالای چت (۵ بازی + راهنما)
  • کال‌بک‌های `gm:*` زیر ۶۴ بایت با قفل هم‌زمانی per-`msg_key` و per-`game_id`
  • صفحه‌ی راهنما و اشتراک‌گذاری بازی‌ها در ربات (`gm:hub`)
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
import time
import uuid
from typing import AbstractSet

from telegram import (
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputTextMessageContent,
    LinkPreviewOptions,
    Update,
)
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from bot.inline_panel_kit import (
    resolve_inline_actor,
    sanitize_display_name,
    sanitize_plain_name,
)
from bot.ui_theme import styled_button
from core import entitlements, loyalty, runtime
from core.betting_engine import (
    PVP_RAKE_PERCENT,
    BetTierPolicy,
    bet_policy_from_snapshot,
    build_stake_picker_card,
    get_bet_tier_policy,
    get_session_lock,
    parse_stake_callback,
    release_session_lock,
    user_level_from_tier_slug,
)
from core.economy_config import calc_pvp_rake_and_payout, get_tier_economy, tehran_day_key
from core.economy_settings import get_economy_snapshot, get_setting_int, is_bet_game_enabled_in_snapshot

_BET_GAME_DISABLED_TOAST = "این بازی شرطی موقتاً توسط مدیریت غیرفعال شده است"
from core.games_engine import (
    ESM_FAMIL_CATEGORIES,
    ESM_FAMIL_CATEGORY_ICONS,
    ESM_FAMIL_MIN_PLAYERS,
    GLASS_BRIDGE_MAX_STEPS,
    EsmFamilGame,
    validate_esm_word,
    HILO_MAX_STEPS,
    MINES_BETS,
    MINES_COUNTS,
    BlackjackGame,
    Connect4Game,
    GlassBridgeGame,
    HiLoGame,
    MinesGame,
    PenaltyGame,
    PlayerInfo,
    RpsGame,
    RussianRouletteGame,
    SpyfallGame,
    TodGame,
    calc_mines_multiplier,
    calc_mines_payout,
    dealer_visible_score,
    eval_blackjack_hand,
    format_hilo_card,
    get_blackjack_game,
    get_bridge_game,
    get_creation_lock,
    get_game,
    get_game_by_msg_key,
    get_hilo_game,
    get_penalty_game,
    get_roulette_game,
    is_msg_cancelled,
    mark_msg_cancelled,
    new_game_id,
    register_blackjack_game,
    register_bridge_game,
    register_game,
    register_hilo_game,
    register_penalty_game,
    register_roulette_game,
    unregister_blackjack_game,
    unregister_bridge_game,
    unregister_game,
    unregister_hilo_game,
    unregister_penalty_game,
    unregister_roulette_game,
    valid_hilo_actions,
)
from database import db

logger = logging.getLogger("bot.inline_games")

_NO_PREVIEW = LinkPreviewOptions(is_disabled=True)

INLINE_GAME_FILTER_PATTERN = re.compile(
    r"^(?:بازی|games?|عادی|رایگان|کلاسیک|classic|free|شرطی|شرطبندی|شرط‌بندی|bet(?:ting)?|جاسوس|spyfall|جر[اأ]ت|حقیقت|tod|دوز|c4|سنگ|دوئل|rps|اسم(?:\s*فامیل)?|esmfamil|ef|مین|mines|بلک[\s_]*جک|بلکجک|بلک|blackjack|bj|21|۲۱|بالا|پایین|hilo|hl|پل|شیشه|bridge|glass|پنالتی|فوتبال|شوت|penalty|pn|رولت|روسی|تفنگ|roulette|rr|شرط)(?:\s|$)",
    re.IGNORECASE,
)


def _resolve_bot_username(context: ContextTypes.DEFAULT_TYPE | None = None) -> str:
    bot = getattr(context, "bot", None) if context else None
    uname = getattr(bot, "username", None) if bot is not None else None
    raw = str(uname or getattr(runtime, "bot_username", None) or "selfer_pro_bot")
    return raw.strip().lstrip("@") or "selfer_pro_bot"


def _actor_name(user_obj) -> str:
    fn = (getattr(user_obj, "first_name", None) or "").strip()
    ln = (getattr(user_obj, "last_name", None) or "").strip()
    full = " ".join(p for p in (fn, ln) if p).strip()
    if full:
        return full[:64]
    un = (getattr(user_obj, "username", None) or "").strip()
    return f"@{un[:48]}" if un else "بازیکن"


def _msg_key_for_query(query) -> str:
    imid = getattr(query, "inline_message_id", None)
    if imid:
        return str(imid)
    msg = getattr(query, "message", None)
    if msg is not None:
        return f"{msg.chat_id}:{msg.message_id}"
    uid = getattr(getattr(query, "from_user", None), "id", 0)
    return f"u:{uid}"


async def _safe_edit(query, text: str, reply_markup: InlineKeyboardMarkup | None = None) -> None:
    try:
        await query.edit_message_text(
            text=text,
            reply_markup=reply_markup,
            parse_mode="HTML",
            link_preview_options=_NO_PREVIEW,
        )
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            logger.debug(f"game edit skipped: {exc}")


def _pips(score: int, target: int = 2) -> str:
    t = max(1, int(target))
    filled = max(0, min(t, int(score)))
    return ("🟢" * filled) + ("⚪" * (t - filled))


_RPS_NOTE_WIN_RE = re.compile(r"^(دست \d+:\s*)برد (.+?) \((.+?) > (.+?)\)$")
_RPS_NOTE_DRAW_RE = re.compile(r"^(دست \d+:\s*)مساوی \((.+?) در برابر (.+?)\)$")


def _format_rps_round_note(
    note: str,
    *,
    host_name: str = "",
    host_gender: str | None = None,
    opp_name: str = "",
    opp_gender: str | None = None,
) -> str:
    raw = (note or "").strip()
    if not raw:
        return ""
    mw = _RPS_NOTE_WIN_RE.match(raw)
    if mw:
        prefix, winner_raw, c_win, c_lose = mw.groups()
        w_gender: str | None = None
        if host_name and winner_raw == host_name:
            w_gender = host_gender
        elif opp_name and winner_raw == opp_name:
            w_gender = opp_gender
        return (
            f"{html.escape(prefix)}{html.escape(c_win)} در برابر {html.escape(c_lose)}"
            f" ← برد {sanitize_display_name(winner_raw, gender=w_gender)}"
        )
    md = _RPS_NOTE_DRAW_RE.match(raw)
    if md:
        prefix, c1, c2 = md.groups()
        return f"{html.escape(prefix)}مساوی ({html.escape(c1)} در برابر {html.escape(c2)})"
    return html.escape(raw.replace(" > ", " در برابر ").replace(">", " در برابر ").replace("<", " کمتر از "))


def _render_rewards_block(reward_notes: list[str] | None) -> str:
    if not reward_notes:
        return ""
    body = "\n".join(reward_notes)
    return f"🪙 <b>جوایز ثبت‌شده</b>\n<blockquote>{body}</blockquote>"


def _format_reward_entry(
    raw_name: str,
    res: dict,
    *,
    requested_pts: int,
    reason_tag: str,
    gender: str | None = None,
) -> str | None:
    if requested_pts <= 0:
        return None
    sname = sanitize_display_name(raw_name, gender=gender)
    awarded = int(res.get("awarded") or 0)
    reason = str(res.get("reason") or "")
    if awarded > 0:
        suffix = f"{reason_tag} • سقف روزانه" if awarded < requested_pts else reason_tag
        return f"▫️ {sname}: <code>+{awarded:,}</code> سکه ({html.escape(suffix)})"
    if reason in ("daily_cap_reached", "host_cap", "pairwise_cap"):
        return f"▫️ {sname}: <code>0</code> سکه (سقف روزانه تکمیل)"
    if reason == "unregistered_or_banned":
        return f"▫️ {sname}: <code>0</code> سکه (ثبت‌نام نشده در ربات)"
    return None


_TOD_MODE_LABELS = {
    "mix": "ترکیبی",
    "truth": "فقط حقیقت",
    "dare": "فقط جرأت",
}

_RPS_FORMAT_LABELS = {
    2: "۳ دست (۲ برد)",
    3: "۵ دست (۳ برد)",
    4: "۷ دست (۴ برد)",
    1: "تک‌دست (بازی آزاد • بدون سکه)",
}

_C4_FIRST_TURN_LABELS = {
    "host": "شروع: میزبان 🔴",
    "guest": "شروع: حریف 🟡",
    "random": "شروع: تصادفی 🎲",
}


def render_kick_menu_card(sub: str, g: SpyfallGame | TodGame) -> tuple[str, InlineKeyboardMarkup]:
    title = "🕵️ اخراج از «جاسوس کیه؟»" if sub == "sp" else "🔥 اخراج از «جرأت یا حقیقت»"
    targets = [p for p in g.players if p.tg_id != g.host_tg_id]
    rows: list[list] = []
    row: list = []
    for p in targets:
        bname = sanitize_plain_name(p.name, max_len=14)
        row.append(styled_button(f"👢 {bname}", callback_data=f"gm:{sub}:kk:{g.game_id}:{p.tg_id}", style="danger"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([styled_button("🔙 بازگشت به بازی", callback_data=f"gm:{sub}:kb:{g.game_id}", style="primary")])
    body = "<blockquote>▫️ بازیکن مورد نظر را برای اخراج انتخاب کنید (فقط سازنده بازی).</blockquote>"
    if not targets:
        body = "<blockquote>▫️ بازیکنی برای اخراج وجود ندارد.</blockquote>"
    return f"👢 <b>{title}</b>\n\n{body}", InlineKeyboardMarkup(rows)


def render_spyfall_lobby_card(
    host_db_id: int,
    players: list[PlayerInfo] | None = None,
    host_name: str = "میزبان",
    *,
    host_tg_id: int | None = None,
    host_gender: str | None = None,
    spy_count: int = 1,
    gid: str | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    plist = players or [PlayerInfo(tg_id=0, name=host_name, gender=host_gender)]
    lines_p = []
    for i, p in enumerate(plist, 1):
        is_host = (host_tg_id is not None and p.tg_id == host_tg_id) or (host_tg_id is None and i == 1)
        crown = "👑 " if is_host else ""
        lines_p.append(f"{i}. {crown}{sanitize_display_name(p.name, gender=p.gender)}")
    names_block = "\n".join(lines_p)
    sc = 2 if int(spy_count) == 2 else 1
    if sc == 2 and len(plist) < 5:
        spy_line = "▫️ تنظیمات: <b>۲ جاسوس</b> • ⚠️ با کمتر از ۵ نفر، بازی با <b>۱ جاسوس</b> شروع می‌شود."
    elif sc == 2:
        spy_line = "▫️ تنظیمات: <b>۲ جاسوس (۵+ نفر)</b> • ۲ نفر مکان را نمی‌دانند."
    else:
        spy_line = "▫️ تنظیمات: <b>۱ جاسوس</b> • همه شهروندان یک مکان مشترک دارند."
    text = (
        f"🕵️ <b>جاسوس کیه؟</b> • ⏳ در انتظار بازیکن ({len(plist)}/8 نفر • حداقل ۳ نفر)\n\n"
        f"<blockquote>{names_block}</blockquote>\n\n"
        f"{spy_line}\n"
        "🏆 برد: <code>+35</code> سکه • میزبانی: <code>+20</code> سکه"
    )
    rows = [
        [styled_button("🎮 پیوستن به بازی", callback_data=f"gm:sp:j:{host_db_id}", style="primary")],
        [styled_button(f"🕵️ جاسوس: {sc} نفر", callback_data=f"gm:sp:opt:{host_db_id}")],
    ]
    bottom = [styled_button("▶️ شروع بازی (۳+ نفر)", callback_data=f"gm:sp:s:{host_db_id}", style="success")]
    if gid and len(plist) > 1:
        bottom.append(styled_button("👢 اخراج", callback_data=f"gm:sp:km:{gid}", style="danger"))
    bottom.append(styled_button("❌ لغو", callback_data=f"gm:sp:x:{host_db_id}", style="danger"))
    rows.append(bottom)
    return text, InlineKeyboardMarkup(rows)


def render_spyfall_card(g: SpyfallGame, reward_notes: list[str] | None = None) -> tuple[str, InlineKeyboardMarkup | None]:
    if g.phase == "lobby":
        return render_spyfall_lobby_card(
            g.host_db_id,
            g.players,
            g.host_name,
            host_tg_id=g.host_tg_id,
            host_gender=g.host_gender,
            spy_count=g.spy_count,
            gid=g.game_id,
        )

    gid = g.game_id
    if g.phase == "playing":
        lines_p = []
        for i, p in enumerate(g.players, 1):
            crown = "👑 " if p.tg_id == g.host_tg_id else ""
            lines_p.append(f"{i}. {crown}{sanitize_display_name(p.name, gender=p.gender)}")
        names_block = "\n".join(lines_p)
        sp_cnt = len(g.spy_tg_ids) if g.spy_tg_ids else 1
        fb_line = (
            "\n⚠️ به‌دلیل کمتر از ۵ بازیکن، بازی به‌جای ۲ جاسوس با <b>۱ جاسوس</b> شروع شد."
            if getattr(g, "spy_fallback_notice", False)
            else ""
        )
        text = (
            f"🕵️ <b>جاسوس کیه؟</b> • 🔥 در حال گفتگو ({len(g.players)} نفر • {sp_cnt} جاسوس)\n\n"
            f"<blockquote>{names_block}</blockquote>\n\n"
            "▫️ مکان مشترک برای همه شهروندان یکی است (نقش اختصاصی هر کس فرق دارد).\n"
            f"▫️ نقش خود را مخفیانه ببینید و با پرس‌وجو جاسوس را پیدا کنید.{fb_line}"
        )
        ctrl_row = [styled_button("🗳 شروع رای‌گیری", callback_data=f"gm:sp:vo:{gid}", style="success")]
        if len(g.players) > 1:
            ctrl_row.append(styled_button("👢 اخراج", callback_data=f"gm:sp:km:{gid}", style="danger"))
        ctrl_row.append(styled_button("❌ پایان/لغو", callback_data=f"gm:sp:x:{g.host_db_id}", style="danger"))
        kb = InlineKeyboardMarkup([
            [styled_button("👁 مشاهده نقش من", callback_data=f"gm:sp:r:{gid}", style="primary")],
            ctrl_row,
        ])
        return text, kb

    if g.phase == "voting":
        voted_cnt = len(g.votes)
        text = (
            "🗳 <b>رای‌گیری «جاسوس کیه؟»</b>\n\n"
            f"<blockquote>📊 آرای ثبت‌شده: <code>{voted_cnt}/{len(g.players)}</code> نفر\n"
            "▫️ روی اسم فرد مشکوک در دکمه‌های زیر بزنید.</blockquote>"
        )
        rows: list[list] = []
        row: list = []
        for idx, p in enumerate(g.players):
            btn_name = sanitize_plain_name(p.name, max_len=14)
            row.append(styled_button(f"🎯 {btn_name}", callback_data=f"gm:sp:v:{gid}:{idx}"))
            if len(row) == 2:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        v_ctrl = [styled_button("🔒 بستن رای‌گیری (میزبان)", callback_data=f"gm:sp:vf:{gid}", style="primary")]
        if len(g.players) > 1:
            v_ctrl.append(styled_button("👢 اخراج", callback_data=f"gm:sp:km:{gid}", style="danger"))
        rows.append(v_ctrl)
        return text, InlineKeyboardMarkup(rows)

    spies = g.spy_tg_ids or ({g.spy_tg_id} if g.spy_tg_id is not None else set())
    rematch_kb = InlineKeyboardMarkup([[styled_button("🔁 دست جدید", callback_data=f"gm:sp:rm:{gid}", style="primary")]])
    if g.cancel_reason_notice:
        parts = [
            "🏁 <b>پایان بازی «جاسوس کیه؟»</b>",
            f"<blockquote>{html.escape(g.cancel_reason_notice)}</blockquote>",
        ]
        return "\n\n".join(parts), rematch_kb

    spy_names = [sanitize_display_name(p.name, gender=p.gender) for p in g.players if p.tg_id in spies]
    spy_display = "، ".join(spy_names) if spy_names else sanitize_display_name("جاسوس")
    if g.spy_caught:
        outcome = "🎉 <b>جاسوس لو رفت! شهروندان برنده شدند.</b>"
    else:
        outcome = "😈 <b>جاسوس فرار کرد و برنده شد!</b>"
    spy_lbl = "جاسوس‌ها" if len(spies) >= 2 else "جاسوس"
    parts = [
        "🏁 <b>پایان بازی «جاسوس کیه؟»</b>",
        outcome,
        (
            f"<blockquote>🕵️ {spy_lbl}: <b>{spy_display}</b>\n"
            f"📍 مکان: <b>{html.escape(g.location)}</b></blockquote>"
        ),
    ]
    rew = _render_rewards_block(reward_notes)
    if rew:
        parts.append(rew)
    return "\n\n".join(parts), rematch_kb


def render_tod_lobby_card(
    host_db_id: int,
    players: list[PlayerInfo] | None = None,
    host_name: str = "میزبان",
    *,
    host_tg_id: int | None = None,
    host_gender: str | None = None,
    prompt_mode: str = "mix",
    gid: str | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    plist = players or [PlayerInfo(tg_id=0, name=host_name, gender=host_gender)]
    lines_p = []
    for i, p in enumerate(plist, 1):
        is_host = (host_tg_id is not None and p.tg_id == host_tg_id) or (host_tg_id is None and i == 1)
        crown = "👑 " if is_host else ""
        lines_p.append(f"{i}. {crown}{sanitize_display_name(p.name, gender=p.gender)}")
    names_block = "\n".join(lines_p)
    mode_lbl = _TOD_MODE_LABELS.get(prompt_mode, "ترکیبی")
    text = (
        f"🔥 <b>جرأت یا حقیقت گروهی</b> • ⏳ در انتظار بازیکن ({len(plist)}/10 نفر • حداقل ۲ نفر)\n\n"
        f"<blockquote>{names_block}</blockquote>\n\n"
        f"▫️ حالت سوال: <b>{mode_lbl}</b>\n"
        "🪙 بعد از ۳ دور: میزبان <code>+30</code> سکه و اعضا <code>+20</code> سکه"
    )
    rows = [
        [styled_button("🎮 پیوستن به بازی", callback_data=f"gm:td:j:{host_db_id}", style="primary")],
        [styled_button(f"🎭 حالت: {mode_lbl}", callback_data=f"gm:td:opt:{host_db_id}")],
    ]
    bottom = [styled_button("▶️ شروع بازی (۲+ نفر)", callback_data=f"gm:td:s:{host_db_id}", style="success")]
    if gid and len(plist) > 1:
        bottom.append(styled_button("👢 اخراج", callback_data=f"gm:td:km:{gid}", style="danger"))
    bottom.append(styled_button("❌ لغو", callback_data=f"gm:td:x:{host_db_id}", style="danger"))
    rows.append(bottom)
    return text, InlineKeyboardMarkup(rows)


def render_tod_card(g: TodGame, reward_notes: list[str] | None = None) -> tuple[str, InlineKeyboardMarkup | None]:
    if g.phase == "lobby":
        return render_tod_lobby_card(
            g.host_db_id,
            g.players,
            g.host_name,
            host_tg_id=g.host_tg_id,
            host_gender=g.host_gender,
            prompt_mode=g.prompt_mode,
            gid=g.game_id,
        )

    gid = g.game_id
    if g.phase == "playing":
        cur = g.current_player()
        cur_name = sanitize_display_name(cur.name if cur else "بازیکن", gender=cur.gender if cur else None)
        turn_no = g.turns_completed + 1
        if g.awaiting_next:
            kind_hdr = "💬 <b>حقیقت:</b>" if g.current_choice == "truth" else "🔥 <b>جرأت:</b>"
            text = (
                f"🔥 <b>جرأت یا حقیقت گروهی</b> • دور {turn_no}\n\n"
                f"🎯 نوبت: <b>{cur_name}</b> • تکمیل‌شده: <code>{g.turns_completed}</code> • حداقل ۳ دور برای جایزه 🪙\n\n"
                f"<blockquote>{kind_hdr}\n{html.escape(g.current_prompt)}</blockquote>"
            )
            kb_rows: list[list] = [
                [styled_button("✅ انجام شد / نفر بعد", callback_data=f"gm:td:n:{gid}", style="success")],
            ]
            mid_row: list = []
            if not g.rerolled_this_turn:
                mid_row.append(styled_button("🔄 تعویض سوال", callback_data=f"gm:td:rr:{gid}", style="primary"))
            mid_row.append(styled_button("⏭ نفر بعدی", callback_data=f"gm:td:sk:{gid}"))
            kb_rows.append(mid_row)
            ctrl_row: list = []
            if len(g.players) > 1:
                ctrl_row.append(styled_button("👢 اخراج", callback_data=f"gm:td:km:{gid}", style="danger"))
            ctrl_row.append(styled_button("🏁 پایان بازی", callback_data=f"gm:td:e:{gid}", style="danger"))
            kb_rows.append(ctrl_row)
            return text, InlineKeyboardMarkup(kb_rows)

        mode_lbl = _TOD_MODE_LABELS.get(g.prompt_mode, "ترکیبی")
        text = (
            f"🔥 <b>جرأت یا حقیقت گروهی</b> • دور {turn_no}\n\n"
            f"<blockquote>🎯 نوبت: <b>{cur_name}</b>\n"
            f"📊 دورهای تکمیل‌شده: <code>{g.turns_completed}</code> • حالت: <b>{mode_lbl}</b></blockquote>\n\n"
            f"👇 <b>{cur_name}</b> انتخاب کند:"
        )
        pick_row = []
        if g.prompt_mode in ("mix", "truth"):
            pick_row.append(styled_button("💬 حقیقت", callback_data=f"gm:td:t:{gid}", style="primary"))
        if g.prompt_mode in ("mix", "dare"):
            pick_row.append(styled_button("🔥 جرأت", callback_data=f"gm:td:d:{gid}", style="danger"))
        kb_rows = [pick_row]
        ctrl_row = [styled_button("⏭ نفر بعدی", callback_data=f"gm:td:sk:{gid}")]
        if len(g.players) > 1:
            ctrl_row.append(styled_button("👢 اخراج", callback_data=f"gm:td:km:{gid}", style="danger"))
        ctrl_row.append(styled_button("🏁 پایان بازی", callback_data=f"gm:td:e:{gid}"))
        kb_rows.append(ctrl_row)
        return text, InlineKeyboardMarkup(kb_rows)

    rematch_kb = InlineKeyboardMarkup([[styled_button("🔁 دور جدید", callback_data=f"gm:td:rm:{gid}", style="primary")]])
    parts = [
        "🏁 <b>پایان جرأت یا حقیقت</b>",
        (
            f"<blockquote>📊 دورهای تکمیل‌شده: <code>{g.turns_completed}</code>\n"
            f"👥 بازیکنان: <code>{len(g.players)}</code> نفر</blockquote>"
        ),
    ]
    if g.cancel_reason_notice:
        parts.append(f"<blockquote>{html.escape(g.cancel_reason_notice)}</blockquote>")
    elif g.turns_completed < 3:
        parts.append("📌 برای دریافت جایزه حداقل ۳ دور کامل لازم بود.")
    rew = _render_rewards_block(reward_notes)
    if rew:
        parts.append(rew)
    return "\n\n".join(parts), rematch_kb


def render_c4_lobby_card(
    host_db_id: int,
    host_name: str = "میزبان",
    *,
    first_turn_mode: str = "host",
    host_gender: str | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    p1 = sanitize_display_name(host_name, gender=host_gender)
    turn_lbl = _C4_FIRST_TURN_LABELS.get(first_turn_mode, "شروع: میزبان 🔴")
    text = (
        "🔴 <b>چهار در یک ردیف</b> • ⏳ در انتظار حریف\n\n"
        f"<blockquote>🔴 بازیکن ۱: <b>{p1}</b>\n"
        "🟡 بازیکن ۲: <i>در انتظار بازیکن دوم…</i></blockquote>\n\n"
        f"▫️ نوبت اول: <b>{turn_lbl}</b>\n"
        "🏆 برد: <code>+35</code> سکه • میزبانی: <code>+20</code> سکه"
    )
    kb = InlineKeyboardMarkup([
        [styled_button("🟡 پیوستن و شروع دوئل", callback_data=f"gm:c4:j:{host_db_id}", style="success")],
        [styled_button(f"🎯 {turn_lbl}", callback_data=f"gm:c4:opt:{host_db_id}")],
        [styled_button("❌ لغو", callback_data=f"gm:c4:x:{host_db_id}", style="danger")],
    ])
    return text, kb


def render_c4_card(g: Connect4Game, reward_notes: list[str] | None = None) -> tuple[str, InlineKeyboardMarkup | None]:
    if g.phase == "lobby":
        return render_c4_lobby_card(
            g.host_db_id,
            g.host_name,
            first_turn_mode=g.first_turn_mode,
            host_gender=g.host_gender,
        )

    cell_map = {0: "⚪", 1: "🔴", 2: "🟡"}
    board_rows = ["1️⃣2️⃣3️⃣4️⃣5️⃣6️⃣7️⃣"]
    board_rows.extend("".join(cell_map[cell] for cell in row) for row in g.board)
    board_str = "\n".join(board_rows)

    p1 = sanitize_display_name(g.host_name, gender=g.host_gender)
    p2 = sanitize_display_name(g.opp_name or "حریف", gender=g.opp_gender)

    if g.phase == "playing":
        p1_mark = " ◀️ نوبت" if g.turn_slot == 1 else ""
        p2_mark = " ◀️ نوبت" if g.turn_slot == 2 else ""
        text = (
            "🔴 <b>چهار در یک ردیف</b> • 🔥 در جریان\n\n"
            f"{board_str}\n\n"
            f"<blockquote>🔴 <b>{p1}</b>{p1_mark}\n"
            f"🟡 <b>{p2}</b>{p2_mark}</blockquote>"
        )
        col_btns = [
            styled_button(f"{c + 1}⬇️", callback_data=f"gm:c4:m:{g.game_id}:{c}")
            for c in range(7)
        ]
        sur_row = [styled_button("🏳️ تسلیم", callback_data=f"gm:c4:sr:{g.game_id}", style="danger")]
        return text, InlineKeyboardMarkup([col_btns, sur_row])

    if g.winner_slot == 1:
        res_line = f"🏆 <b>برنده: 🔴 {p1}</b>"
    elif g.winner_slot == 2:
        res_line = f"🏆 <b>برنده: 🟡 {p2}</b>"
    else:
        res_line = "🤝 <b>بازی مساوی شد!</b>"

    parts = [
        "🏁 <b>پایان چهار در یک ردیف</b>",
        board_str,
        (
            f"<blockquote>🔴 <b>{p1}</b>\n"
            f"🟡 <b>{p2}</b></blockquote>"
        ),
        res_line,
    ]
    if g.surrendered_by_tg_id is not None:
        sur_name = p1 if g.surrendered_by_tg_id == g.host_tg_id else p2
        parts.append(f"🏳️ با انصراف <b>{sur_name}</b> به پایان رسید.")
    if g.winner_slot is not None and g.total_moves < 7:
        parts.append("📌 برد زیر ۷ حرکت بدون جایزه است.")
    rew = _render_rewards_block(reward_notes)
    if rew:
        parts.append(rew)
    rematch_kb = InlineKeyboardMarkup([[styled_button("🔁 دست جدید", callback_data=f"gm:c4:rm:{g.game_id}", style="primary")]])
    return "\n\n".join(parts), rematch_kb


def render_rps_lobby_card(
    host_db_id: int,
    host_name: str = "میزبان",
    *,
    target_wins: int = 2,
    host_gender: str | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    p1 = sanitize_display_name(host_name, gender=host_gender)
    tw = target_wins if target_wins in (1, 2, 3, 4) else 2
    fmt_lbl = _RPS_FORMAT_LABELS[tw]
    reward_line = (
        "بازی آزاد 🎮 (تک‌دست • بدون سکه)"
        if tw == 1
        else f"🏆 فرمت <b>{fmt_lbl}</b>: <code>+35</code> سکه • میزبانی: <code>+20</code> سکه"
    )
    text = (
        "✂️ <b>دوئل سنگ‌کاغذقیچی</b> • ⏳ در انتظار حریف\n\n"
        f"<blockquote>🔴 میزبان: <b>{p1}</b>\n"
        "🔵 حریف: <i>در انتظار بازیکن دوم…</i></blockquote>\n\n"
        f"{reward_line}"
    )
    kb = InlineKeyboardMarkup([
        [styled_button("⚔️ پذیرش دوئل", callback_data=f"gm:rp:j:{host_db_id}", style="success")],
        [styled_button(f"⚙️ فرمت: {fmt_lbl}", callback_data=f"gm:rp:opt:{host_db_id}")],
        [styled_button("❌ لغو", callback_data=f"gm:rp:x:{host_db_id}", style="danger")],
    ])
    return text, kb


def render_rps_card(g: RpsGame, reward_notes: list[str] | None = None) -> tuple[str, InlineKeyboardMarkup | None]:
    if g.phase == "lobby":
        return render_rps_lobby_card(
            g.host_db_id,
            g.host_name,
            target_wins=g.target_wins,
            host_gender=g.host_gender,
        )

    p1 = sanitize_display_name(g.host_name, gender=g.host_gender)
    p2 = sanitize_display_name(g.opp_name or "حریف", gender=g.opp_gender)
    tw = g.target_wins if g.target_wins in (1, 2, 3, 4) else 2
    max_rounds = {1: 1, 2: 3, 3: 5, 4: 7}[tw]

    if g.phase == "playing":
        h_status = "🔒 انتخاب شد" if g.host_tg_id in g.round_picks else "⏳ در انتظار"
        o_status = "🔒 انتخاب شد" if g.opp_tg_id in g.round_picks else "⏳ در انتظار"
        board = (
            f"<blockquote>🔴 <b>{p1}</b>  {_pips(g.host_score, tw)} • {h_status}\n"
            f"🔵 <b>{p2}</b>  {_pips(g.opp_score, tw)} • {o_status}</blockquote>"
        )
        mode_tag = "بازی آزاد 🎮 (بدون سکه)" if tw == 1 else f"🔥 دست {g.round_num} از {max_rounds}"
        parts = [f"✂️ <b>دوئل سنگ‌کاغذقیچی</b> • {mode_tag}", board]
        if g.last_round_note:
            note_html = _format_rps_round_note(
                g.last_round_note,
                host_name=g.host_name,
                host_gender=g.host_gender,
                opp_name=g.opp_name,
                opp_gender=g.opp_gender,
            )
            parts.append(f"<i>{note_html}</i>")
        parts.append("👇 حرکت خود را مخفیانه انتخاب کنید:")
        kb = InlineKeyboardMarkup([
            [
                styled_button("🪨 سنگ", callback_data=f"gm:rp:m:{g.game_id}:r"),
                styled_button("📄 کاغذ", callback_data=f"gm:rp:m:{g.game_id}:p"),
                styled_button("✂️ قیچی", callback_data=f"gm:rp:m:{g.game_id}:s"),
            ],
            [styled_button("🏳️ تسلیم", callback_data=f"gm:rp:sr:{g.game_id}", style="danger")],
        ])
        return "\n\n".join(parts), kb

    w_name = p1 if g.winner_tg_id == g.host_tg_id else p2
    board = (
        f"<blockquote>🔴 <b>{p1}</b>  {_pips(g.host_score, tw)} ({g.host_score})\n"
        f"🔵 <b>{p2}</b>  {_pips(g.opp_score, tw)} ({g.opp_score})</blockquote>"
    )
    parts = [
        "🏁 <b>پایان دوئل سنگ‌کاغذقیچی</b>",
        f"🏆 برنده: <b>{w_name}</b>",
        board,
    ]
    if g.last_round_note:
        note_html = _format_rps_round_note(
            g.last_round_note,
            host_name=g.host_name,
            host_gender=g.host_gender,
            opp_name=g.opp_name,
            opp_gender=g.opp_gender,
        )
        parts.append(f"<i>{note_html}</i>")
    if g.surrendered_by_tg_id is not None:
        sur_name = p1 if g.surrendered_by_tg_id == g.host_tg_id else p2
        if tw == 1:
            parts.append(f"🏳️ با انصراف <b>{sur_name}</b> (بازی آزاد • بدون سکه).")
        elif g.rounds_completed < 1:
            parts.append(f"🏳️ با انصراف زودهنگام <b>{sur_name}</b> (بدون جایزه).")
        else:
            parts.append(f"🏳️ با انصراف <b>{sur_name}</b> به پایان رسید.")
    elif tw == 1:
        parts.append("بازی آزاد تک‌دست 🎮 (بدون سکه).")
    rew = _render_rewards_block(reward_notes)
    if rew:
        parts.append(rew)
    rematch_kb = InlineKeyboardMarkup([[styled_button("🔁 دست جدید", callback_data=f"gm:rp:rm:{g.game_id}", style="primary")]])
    return "\n\n".join(parts), rematch_kb


def render_mines_config_card(
    owner_db_id: int,
    owner_name: str,
    bet: int = 0,
    mines: int = 5,
    balance: int | None = None,
    *,
    tier_order: int = 1,
    owner_gender: str | None = None,
    econ_snap: dict[str, int] | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    owner = sanitize_display_name(owner_name, gender=owner_gender)
    policy = bet_policy_from_snapshot(econ_snap, tier_order) if econ_snap is not None else get_bet_tier_policy(tier_order)
    presets: list[int] = list(policy.presets)
    if balance is not None and presets and int(balance) < presets[0]:
        for low in (1, 2, 5, 10, 15):
            if policy.min_bet <= low <= min(int(balance), policy.max_bet) and low not in presets:
                presets.append(low)
        presets.sort()
    if int(bet) != 0 and not (policy.min_bet <= int(bet) <= policy.max_bet):
        bet = 0

    bal_seg = f"  |  🪙 موجودی: <code>{int(balance):,}</code>" if balance is not None else ""
    if int(bet) == 0:
        stat_line = f"حالت: <b>بازی آزاد (بدون سکه)</b> 🎮  |  💣 بمب: <code>{mines}</code>{bal_seg}"
    else:
        stat_line = f"💰 شرط: <code>{bet:,}</code> سکه  |  💣 بمب: <code>{mines}</code>{bal_seg}"

    l1_hint = ""
    if int(policy.level) == 1:
        pol2 = bet_policy_from_snapshot(econ_snap, 2) if econ_snap is not None else get_bet_tier_policy(2)
        l1_hint = (
            f"\n🔒 سقف شرط سطح ۱: <code>{policy.max_bet:,}</code> و سقف برد "
            f"<code>{policy.max_payout_per_game:,}</code> سکه (ارتقا به سطح ۲ ← تا "
            f"<code>{pol2.max_bet:,}</code> / <code>{pol2.max_payout_per_game:,}</code>)"
        )

    text = (
        f"💣 <b>مین‌روب شرطی</b> • <b>{owner}</b>\n\n"
        f"<blockquote>{stat_line}</blockquote>{l1_hint}\n\n"
        "👇 مبلغ شرط و تعداد بمب را انتخاب و بازی را شروع کنید:"
    )

    def _bet_btn(b: int):
        label = "بازی آزاد 🎮" if b == 0 else f"{b} 🪙"
        if b == bet:
            label = f"✅ {label}"
        return styled_button(
            label,
            callback_data=f"gm:mn:c:{b}:{mines}:{owner_db_id}",
            style="primary" if (b == 0 and bet == 0) else None,
        )

    bet_row1 = [_bet_btn(0)] + [_bet_btn(p) for p in presets[:2]]
    bet_row2 = [_bet_btn(p) for p in presets[2:]]
    mine_row = [
        styled_button(
            f"{'✅ ' if m == mines else ''}💣 {m}",
            callback_data=f"gm:mn:c:{bet}:{m}:{owner_db_id}",
        )
        for m in MINES_COUNTS
    ]
    start_lbl = "🎮 شروع بازی آزاد" if int(bet) == 0 else f"🎲 شروع بازی ({bet:,} سکه)"
    act_row = [
        styled_button(start_lbl, callback_data=f"gm:mn:g:{bet}:{mines}:{owner_db_id}", style="success"),
        styled_button("❌ بستن", callback_data=f"gm:mn:k:{owner_db_id}", style="danger"),
    ]
    kb_rows = [bet_row1]
    if bet_row2:
        kb_rows.append(bet_row2)
    kb_rows.extend([mine_row, act_row])
    return text, InlineKeyboardMarkup(kb_rows)


def render_mines_board_card(g: MinesGame, final_balance: int | None = None) -> tuple[str, InlineKeyboardMarkup | None]:
    gid = g.game_id
    owner = sanitize_display_name(g.host_name, gender=g.host_gender)
    if not g.finished:
        mult = g.current_multiplier
        payout = g.current_payout
        if g.is_free_play:
            text = (
                f"💣 <b>مین‌روب</b> • <b>{owner}</b>\n"
                f"<blockquote>بازی آزاد 🎮 (بدون سکه) | 💣 بمب: <code>{g.mines_count}</code>\n"
                f"💎 سالم: <code>{g.safe_opened}</code> | 📈 ضریب: <code>{mult:.2f}x</code></blockquote>"
            )
        else:
            text = (
                f"💣 <b>مین‌روب شرطی</b> • <b>{owner}</b>\n"
                f"<blockquote>💰 شرط: <code>{g.bet_amount:,}</code> | 💣 بمب: <code>{g.mines_count}</code> | 💎 سالم: <code>{g.safe_opened}</code>\n"
                f"📈 ضریب: <code>{mult:.2f}x</code> | 🪙 برداشت: <code>{payout:,}</code> سکه</blockquote>"
            )
        rows: list[list] = []
        for r in range(5):
            row = []
            for c in range(5):
                idx = r * 5 + c
                if idx in g.opened_tiles:
                    row.append(styled_button("💎", callback_data="noop", style="success"))
                else:
                    row.append(styled_button("⬜", callback_data=f"gm:mn:o:{gid}:{idx}"))
            rows.append(row)

        if g.is_free_play:
            left_btn = (
                styled_button("❌ بستن بازی", callback_data=f"gm:mn:x:{gid}", style="danger")
                if g.safe_opened == 0
                else styled_button(f"🏁 ثبت رکورد ({mult:.2f}x)", callback_data=f"gm:mn:w:{gid}", style="success")
            )
            rows.append([left_btn, styled_button("🎲 خانه تصادفی", callback_data=f"gm:mn:rnd:{gid}", style="primary")])
        elif g.safe_opened == 0:
            rows.append([styled_button("🎲 خانه تصادفی", callback_data=f"gm:mn:rnd:{gid}", style="primary")])
        else:
            rows.append([
                styled_button(f"💰 برداشت {payout:,} سکه", callback_data=f"gm:mn:w:{gid}", style="success"),
                styled_button("🎲 خانه تصادفی", callback_data=f"gm:mn:rnd:{gid}", style="primary"),
            ])
        return text, InlineKeyboardMarkup(rows)

    grid_lines = []
    for r in range(5):
        cells = []
        for c in range(5):
            idx = r * 5 + c
            if idx == g.hit_mine:
                cells.append("💥")
            elif idx in g.mine_positions:
                cells.append("💣")
            elif idx in g.opened_tiles:
                cells.append("💎")
            else:
                cells.append("⬜")
        grid_lines.append("".join(cells))
    grid_str = "\n".join(grid_lines)

    if g.is_free_play:
        if g.cancelled:
            status_hdr = "↩️ <b>بازی آزاد بسته شد.</b>"
        elif g.cashed_out:
            status_hdr = f"🏆 <b>رکورد ثبت شد!</b> ضریب: <code>{g.current_multiplier:.2f}x</code> (بدون سکه)"
        else:
            status_hdr = "💥 <b>انفجار در بازی آزاد!</b> (بدون کسر سکه)"
        bal_seg = ""
    else:
        if g.cancelled:
            status_hdr = f"↩️ <b>انصراف از بازی</b> — <code>{g.bet_amount:,}</code> سکه بازگشت."
        elif g.cashed_out:
            profit = g.payout_amount - g.bet_amount
            status_hdr = (
                f"🏆 <b>برداشت موفق!</b> سود: <code>+{profit:,}</code> سکه "
                f"(کل: <code>{g.payout_amount:,}</code>)"
            )
        else:
            status_hdr = f"💥 <b>انفجار!</b> باخت: <code>-{g.bet_amount:,}</code> سکه"
        bal_seg = f"\n💳 موجودی: <code>{int(final_balance):,}</code> سکه" if final_balance is not None else ""

    rematch_kb = InlineKeyboardMarkup([[styled_button("🔁 بازی مجدد", callback_data=f"gm:mn:rm:{gid}", style="primary")]])
    return (
        f"💣 <b>پایان مین‌روب</b> • <b>{owner}</b>\n"
        f"{grid_str}\n"
        f"{status_hdr}{bal_seg}"
    ), rematch_kb


def render_blackjack_card(
    g: BlackjackGame,
    *,
    can_double_afford: bool = False,
    final_balance: int | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """رندر کارت زنده یا پایانی بلک‌جک با رعایت کامل بهداشت HTML و BiDi و مخفی‌ماندن کارت مخفی بانک."""
    owner = sanitize_display_name(g.host_name, gender=g.host_gender)
    p_tot, p_soft = eval_blackjack_hand(g.player_cards)
    p_cards_str = "  ".join(f"{r}{s}" for r, s in g.player_cards)
    soft_tag = " (نرم)" if (p_soft and p_tot < 21) else ""

    if g.hole_revealed:
        d_tot, _ = eval_blackjack_hand(g.dealer_cards)
        d_cards_str = "  ".join(f"{r}{s}" for r, s in g.dealer_cards)
        d_label = str(d_tot)
    else:
        d_vis, _ = dealer_visible_score(g.dealer_cards)
        d_first = f"{g.dealer_cards[0][0]}{g.dealer_cards[0][1]}" if g.dealer_cards else "❓"
        d_cards_str = f"{d_first}  ❓"
        d_label = f"{d_vis}+"

    dbl_tag = " • ⚡ دوبل" if g.doubled else ""
    lines = [
        f"🃏 <b>بلک‌جک شرطی</b> • <b>{owner}</b>",
        f"💰 شرط فعال: <code>{g.total_stake:,}</code> سکه{dbl_tag}",
        "",
        f"🏦 دست بانک (<code>{d_label}</code>): <code>{d_cards_str}</code>",
        f"🃏 دست تو (<code>{p_tot}</code>{soft_tag}): <code>{p_cards_str}</code>",
    ]

    if not g.finished:
        kb_rows: list[list] = [
            [
                styled_button("🃏 کارت جدید", callback_data=f"bet:bj:hit:{g.session_id}", style="primary"),
                styled_button("✋ توقف", callback_data=f"bet:bj:std:{g.session_id}", style="success"),
            ]
        ]
        if g.can_double and can_double_afford:
            kb_rows.append([
                styled_button(
                    f"⚡ دوبل (+{g.base_stake:,} سکه)",
                    callback_data=f"bet:bj:dbl:{g.session_id}",
                    style="danger",
                )
            ])
        return "\n".join(lines), InlineKeyboardMarkup(kb_rows)

    profit = g.payout - g.total_stake
    outcome_banners = {
        "natural_bj": f"🏆 <b>بلک‌جک طلایی! (۶:۵)</b> — سود: <code>+{profit:,}</code> سکه (کل: <code>{g.payout:,}</code>)",
        "natural_push": f"🤝 <b>مساوی بلک‌جک (Push)</b> — مبلغ <code>{g.payout:,}</code> سکه بدون تغییر برگشت.",
        "dealer_bj": f"🏦 <b>بلک‌جک بانک!</b> — باخت: <code>-{g.total_stake:,}</code> سکه",
        "player_bust": f"💥 <b>سوختی! (بیش از ۲۱)</b> — باخت: <code>-{g.total_stake:,}</code> سکه",
        "dealer_bust": f"🎉 <b>بانک سوخت!</b> — سود: <code>+{profit:,}</code> سکه (کل: <code>{g.payout:,}</code>)",
        "player_win": f"🏆 <b>بردی!</b> — سود: <code>+{profit:,}</code> سکه (کل: <code>{g.payout:,}</code>)",
        "push": f"🤝 <b>تساوی (Push)</b> — مبلغ <code>{g.payout:,}</code> سکه بدون تغییر برگشت.",
        "dealer_win": f"🏦 <b>بانک برد!</b> — باخت: <code>-{g.total_stake:,}</code> سکه",
    }
    lines.append("")
    lines.append(outcome_banners.get(g.outcome, f"🏁 پایان دست — دریافتی: <code>{g.payout:,}</code> سکه"))
    if final_balance is not None:
        lines.append(f"💳 موجودی: <code>{int(final_balance):,}</code> سکه")

    kb_fin = InlineKeyboardMarkup([
        [styled_button("🃏 دست جدید", callback_data=f"bet:bj:new:{g.host_user_id}", style="success")]
    ])
    return "\n".join(lines), kb_fin


_PVE_ARTICLE_SPECS: dict[str, dict[str, str]] = {
    "blackjack": {
        "picker_label": "بلک‌جک",
        "title": "🃏 بلک‌جک شرطی (۲۱)",
        "desc": "تک‌نفره علیه بانک • برد تا ۲.۲ برابر 🪙",
        "tags": "بلک بلکجک جک 21 ۲۱ blackjack bj شرط",
        "id_prefix": "gm-bj",
    },
    "hilo": {
        "picker_label": "بالا یا پایین",
        "title": "📈 بالا یا پایین شرطی",
        "desc": "تک‌نفره • حدس کارت بعدی با ضریب پلکانی 🪙",
        "tags": "بالا پایین کارت hilo hl شرط",
        "id_prefix": "gm-hl",
    },
    "bridge": {
        "picker_label": "پل شیشه‌ای",
        "title": "🌉 پل شیشه‌ای شرطی",
        "desc": "تک‌نفره • عبور از ۸ پله شیشه‌ای با برداشت در هر مرحله 🪙",
        "tags": "پل شیشه شیشه‌ای bridge glass شرط",
        "id_prefix": "gm-br",
    },
    "penalty": {
        "picker_label": "پنالتی شرطی",
        "title": "⚽ پنالتی شرطی (۲ نفره)",
        "desc": "۲ نفره حذفی • ۹۰٪ مجموع میز برای برنده 🪙",
        "tags": "پنالتی فوتبال شوت penalty pn شرط",
        "id_prefix": "gm-pn",
    },
    "roulette": {
        "picker_label": "رولت روسی",
        "title": "🔫 رولت روسی شرطی (۲ تا ۶ نفره)",
        "desc": "۲ تا ۶ نفره • آخرین بازمانده ۹۰٪ میز را می‌برد 🪙",
        "tags": "رولت روسی تفنگ roulette rr شرط",
        "id_prefix": "gm-rr",
    },
}


def render_hilo_card(
    g: HiLoGame,
    *,
    final_balance: int | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """رندر کارت زنده یا پایانی بالا یا پایین با رعایت کامل HTML و BiDi فارسی."""
    owner = sanitize_display_name(g.host_name, gender=g.host_gender)
    cur_card = format_hilo_card(*g.current_card)
    hist_slice = g.history[-8:]
    hist_prefix = "... | " if len(g.history) > 8 else ""
    hist_str = hist_prefix + " | ".join(format_hilo_card(r, s) for r, s in hist_slice)

    if not g.finished:
        lines = [
            f"📈 <b>بالا یا پایین شرطی</b> • <b>{owner}</b>",
            f"💰 شرط فعال: <code>{g.base_stake:,}</code> سکه • مرحله: <code>{g.steps}/{HILO_MAX_STEPS}</code>",
            f"🃏 کارت فعلی: <code>{cur_card}</code>",
        ]
        if len(g.history) > 1:
            lines.append(f"📜 کارت‌های قبلی: <code>{hist_str}</code>")
        if g.steps > 0:
            lines.append(f"🏦 برد قابل برداشت: <code>{g.current_payout:,}</code> سکه")
        else:
            lines.append("🎯 کارت بعدی بالاتر است یا پایین‌تر؟")

        acts = valid_hilo_actions(g.current_rank)
        act_buttons = []
        for act in acts:
            nxt_pay = g.preview_next_payout(act)
            if act == "hi":
                act_buttons.append(
                    styled_button(
                        f"⬆️ بالاتر ({nxt_pay:,} 🪙)",
                        callback_data=f"bet:hl:hi:{g.session_id}:{g.steps}",
                        style="primary",
                    )
                )
            elif act == "lo":
                act_buttons.append(
                    styled_button(
                        f"⬇️ پایین‌تر ({nxt_pay:,} 🪙)",
                        callback_data=f"bet:hl:lo:{g.session_id}:{g.steps}",
                        style="danger",
                    )
                )
            else:
                act_buttons.append(
                    styled_button(
                        f"🔁 مساوی ({nxt_pay:,} 🪙)",
                        callback_data=f"bet:hl:eq:{g.session_id}:{g.steps}",
                        style="primary",
                    )
                )
        kb_rows: list[list] = [act_buttons]
        if g.steps >= 1:
            kb_rows.append([
                styled_button(
                    f"💰 برداشت {g.current_payout:,} سکه",
                    callback_data=f"bet:hl:co:{g.session_id}:{g.steps}",
                    style="success",
                )
            ])
        return "\n".join(lines), InlineKeyboardMarkup(kb_rows)

    lines = [
        f"📈 <b>بالا یا پایین شرطی</b> • <b>{owner}</b>",
        f"💰 شرط فعال: <code>{g.base_stake:,}</code> سکه • مرحله: <code>{g.steps}/{HILO_MAX_STEPS}</code>",
        f"📜 کارت‌های دست: <code>{hist_str}</code>",
        "",
    ]
    if g.cashed_out:
        profit = g.payout - g.base_stake
        if profit > 0:
            lines.append(
                f"🏆 <b>برداشت موفق!</b> سود: <code>+{profit:,}</code> سکه (کل: <code>{g.payout:,}</code>)"
            )
        else:
            lines.append(
                f"🤝 <b>بازگشت بدون تغییر!</b> مبلغ <code>{g.payout:,}</code> سکه تسویه شد."
            )
    else:
        drawn_str = format_hilo_card(*g.last_drawn) if g.last_drawn else cur_card
        lines.append(
            f"💥 <b>اشتباه حدس زدی!</b> کارت جدید: <code>{drawn_str}</code> • باخت: <code>-{g.base_stake:,}</code> سکه"
        )
    if final_balance is not None:
        lines.append(f"💳 موجودی: <code>{int(final_balance):,}</code> سکه")

    kb_fin = InlineKeyboardMarkup([
        [styled_button("📈 دست جدید", callback_data=f"bet:hl:new:{g.host_user_id}", style="success")]
    ])
    return "\n".join(lines), kb_fin


def render_bridge_card(
    g: GlassBridgeGame,
    *,
    final_balance: int | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """رندر کارت زنده یا پایانی پل شیشه‌ای با متن صریح چپ/راست و سازگار با RTL."""
    owner = sanitize_display_name(g.host_name, gender=g.host_gender)
    lines = [
        f"🌉 <b>پل شیشه‌ای شرطی</b> • <b>{owner}</b>",
        f"💰 شرط فعال: <code>{g.base_stake:,}</code> سکه • پله: <code>{g.steps}/{GLASS_BRIDGE_MAX_STEPS}</code>",
    ]
    if not g.finished and g.steps > 0:
        lines.append(f"🏦 برد قابل برداشت: <code>{g.current_payout:,}</code> سکه")
    lines.append("")

    for idx in range(GLASS_BRIDGE_MAX_STEPS):
        step_no = idx + 1
        if idx < len(g.choices):
            chosen_fa = "چپ" if g.choices[idx] == "l" else "راست"
            safe_fa = "چپ" if g.safe_path[idx] == "l" else "راست"
            if g.choices[idx] == g.safe_path[idx]:
                lines.append(f"پله {step_no}: ✅ {chosen_fa}")
            else:
                lines.append(f"پله {step_no}: 💥 {chosen_fa} (امن: {safe_fa})")
        elif not g.finished and idx == g.steps:
            lines.append(f"پله {step_no}: ❓ نوبت تو (جایزه: <code>{g.next_step_payout:,}</code> سکه)")
        elif g.finished:
            safe_fa = "چپ" if g.safe_path[idx] == "l" else "راست"
            lines.append(f"پله {step_no}: ⬜ امن: {safe_fa}")
        else:
            lines.append(f"پله {step_no}: ⬜ ⬜")

    if not g.finished:
        kb_rows: list[list] = [
            [
                styled_button("⬅️ شیشه چپ", callback_data=f"bet:br:l:{g.session_id}:{g.steps}", style="primary"),
                styled_button("➡️ شیشه راست", callback_data=f"bet:br:r:{g.session_id}:{g.steps}", style="primary"),
            ]
        ]
        if g.steps >= 1:
            kb_rows.append([
                styled_button(
                    f"💰 برداشت {g.current_payout:,} سکه",
                    callback_data=f"bet:br:co:{g.session_id}:{g.steps}",
                    style="success",
                )
            ])
        return "\n".join(lines), InlineKeyboardMarkup(kb_rows)

    lines.append("")
    if g.cashed_out:
        profit = g.payout - g.base_stake
        if profit > 0:
            lines.append(
                f"🏆 <b>عبور موفق و برداشت!</b> سود: <code>+{profit:,}</code> سکه (کل: <code>{g.payout:,}</code>)"
            )
        else:
            lines.append(
                f"🤝 <b>بازگشت مبلغ!</b> <code>{g.payout:,}</code> سکه به حساب برگشت."
            )
    else:
        lines.append(f"💥 <b>شیشه شکست!</b> باخت: <code>-{g.base_stake:,}</code> سکه")
    if final_balance is not None:
        lines.append(f"💳 موجودی: <code>{int(final_balance):,}</code> سکه")

    kb_fin = InlineKeyboardMarkup([
        [styled_button("🌉 دست جدید", callback_data=f"bet:br:new:{g.host_user_id}", style="success")]
    ])
    return "\n".join(lines), kb_fin


_PENALTY_ZONE_FA: dict[str, str] = {"l": "چپ", "c": "وسط", "r": "راست"}


def _pvp_pot_and_net(
    stake: int,
    players_count: int,
    pvp_rake_percent: int | None = None,
) -> tuple[int, int, int, int]:
    pct = PVP_RAKE_PERCENT if pvp_rake_percent is None else max(0, min(50, int(pvp_rake_percent)))
    pot = max(0, int(stake)) * max(1, int(players_count))
    rake, net = calc_pvp_rake_and_payout(pot, pct)
    return pot, rake, net, pct


def render_penalty_card(
    g: PenaltyGame,
    *,
    winner_balance: int | None = None,
    net_payout: int | None = None,
    rake_burned: int | None = None,
    pvp_rake_percent: int | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """رندر لابی، ضربه فعال (مخفی‌نگه‌داشتن انتخاب) و پایان پنالتی PvP با بهداشت کامل HTML و BiDi."""
    p0_safe = sanitize_display_name(g.players[0][1], max_len=24) if g.players else "بازیکن"
    pot, rake, net_win, rake_pct = _pvp_pot_and_net(g.stake, max(2, len(g.players)), pvp_rake_percent)
    rake_desc = (
        "۰٪ کارمزد — کل میز برای برنده"
        if rake_pct <= 0
        else f"{rake_pct}٪ کارمزد میز — {100 - rake_pct}٪ کل میز برای برنده"
    )
    rake_short = "بدون کارمزد" if rake_pct <= 0 else f"{rake_pct}٪ کارمزد"

    if g.status == "open":
        lines = [
            f"⚽ <b>پنالتی شرطی (۲ نفره)</b> • میز <code>{g.session_id}</code>",
            f"👤 میزبان: <b>{p0_safe}</b>",
            f"💰 شرط نفر: <code>{g.stake:,}</code> سکه | مجموع میز: <code>{pot:,}</code> سکه",
            f"🏆 جایزه برنده: <code>{net_win:,}</code> سکه ({rake_desc})",
            "",
            f"👥 بازیکنان (<code>{len(g.players)}/2</code>):",
            f"▫️ بازیکن ۱: <b>{p0_safe}</b>",
        ]
        if len(g.players) >= 2:
            p1_safe = sanitize_display_name(g.players[1][1], max_len=24)
            lines.append(f"▫️ بازیکن ۲: <b>{p1_safe}</b>")
        else:
            lines.append("▫️ بازیکن ۲: ⏳ منتظر پیوستن حریف...")
        kb = InlineKeyboardMarkup([
            [
                styled_button("✅ ورود به میز", callback_data=f"bet:pn:join:{g.session_id}", style="success"),
                styled_button("❌ لغو میز", callback_data=f"bet:pn:can:{g.session_id}", style="danger"),
            ]
        ])
        return "\n".join(lines), kb

    p1_id = g.players[1][0] if len(g.players) > 1 else 0
    p1_safe = sanitize_display_name(g.players[1][1], max_len=24) if len(g.players) > 1 else "حریف"
    p0_id = g.players[0][0] if g.players else 0
    p1_icons = " | ".join(
        "⚽" if is_goal else "🧤"
        for _k_no, sh_uid, _kp_uid, _sp, _kp, is_goal in g.kicks
        if sh_uid == p0_id
    ) or "—"
    p2_icons = " | ".join(
        "⚽" if is_goal else "🧤"
        for _k_no, sh_uid, _kp_uid, _sp, _kp, is_goal in g.kicks
        if sh_uid == p1_id
    ) or "—"
    last_kick_line = None
    if g.kicks:
        k_no, sh_uid, _kp_uid, s_pk, k_pk, is_goal = g.kicks[-1]
        sh_nm = sanitize_display_name(g.player_name(sh_uid), max_len=24)
        res_fa = "⚽ گل" if is_goal else "🧤 مهار"
        last_kick_line = (
            f"▫️ آخرین ضربه ({k_no + 1} — <b>{sh_nm}</b>): "
            f"شوت {_PENALTY_ZONE_FA[s_pk]} / مهار {_PENALTY_ZONE_FA[k_pk]} ← {res_fa}"
        )

    if not g.finished:
        s_id = g.current_shooter_id
        k_id = g.current_keeper_id
        s_safe = sanitize_display_name(g.player_name(s_id), max_len=24)
        k_safe = sanitize_display_name(g.player_name(k_id), max_len=24)
        s_st = "✅ انتخاب ثبت شد" if s_id in g.picks else "⏳ در انتظار انتخاب"
        k_st = "✅ انتخاب ثبت شد" if k_id in g.picks else "⏳ در انتظار انتخاب"
        kick_hdr = (
            f"🎯 ضربه <code>{g.kick_idx + 1}</code> از <code>6</code>"
            if g.kick_idx < 6
            else f"⚡ مرگ ناگهانی — ضربه <code>{g.kick_idx + 1}</code>"
        )
        lines = [
            "⚽ <b>ضربات پنالتی شرطی</b>",
            f"📊 <b>نتیجه:</b> <code>{g.score[0]}</code> - <code>{g.score[1]}</code>",
            "",
            f"<b>بازیکن اول ({p0_safe}):</b>\n\u200f{p1_icons}",
            "",
            f"<b>بازیکن دوم ({p1_safe}):</b>\n\u200f{p2_icons}",
            "",
            f"💰 مجموع میز: <code>{pot:,}</code> سکه | جایزه برنده: <code>{net_win:,}</code> سکه ({rake_short})",
            kick_hdr,
            f"🎯 شوت‌زن: <b>{s_safe}</b> ({s_st})",
            f"🧤 دروازه‌بان: <b>{k_safe}</b> ({k_st})",
        ]
        if last_kick_line:
            lines.append(last_kick_line)

        rows: list[list] = [
            [
                styled_button("⬅️ چپ", callback_data=f"bet:pn:k:{g.session_id}:{g.kick_idx}:l", style="primary"),
                styled_button("⬆️ وسط", callback_data=f"bet:pn:k:{g.session_id}:{g.kick_idx}:c", style="primary"),
                styled_button("➡️ راست", callback_data=f"bet:pn:k:{g.session_id}:{g.kick_idx}:r", style="primary"),
            ]
        ]
        if len(g.picks) == 1:
            rows.append([
                styled_button(
                    "⏱ اعلام انصراف حریف",
                    callback_data=f"bet:pn:to:{g.session_id}:{g.kick_idx}",
                    style="danger",
                )
            ])
        return "\n".join(lines), InlineKeyboardMarkup(rows)

    lines = [
        "⚽ <b>پایان پنالتی شرطی</b>",
        f"📊 <b>نتیجه:</b> <code>{g.score[0]}</code> - <code>{g.score[1]}</code>",
        "",
        f"<b>بازیکن اول ({p0_safe}):</b>\n\u200f{p1_icons}",
        "",
        f"<b>بازیکن دوم ({p1_safe}):</b>\n\u200f{p2_icons}",
    ]
    if last_kick_line:
        lines.append("")
        lines.append(last_kick_line)
    lines.append("")
    if g.result == "draw_refund":
        lines.append(
            f"🤝 <b>تساوی کامل پس از ۱۶ ضربه!</b>\n💸 مبلغ <code>{g.stake:,}</code> سکه هر دو بازیکن بدون کارمزد بازگشت."
        )
    else:
        win_safe = sanitize_display_name(g.player_name(g.winner_id or g.host_user_id), max_len=24)
        pay_show = net_payout if net_payout is not None else net_win
        rake_show = rake_burned if rake_burned is not None else rake
        hdr = "⏱ <b>برد با انصراف/تاخیر حریف!</b>" if g.result == "timeout_win" else "🏆 <b>پایان مسابقه!</b>"
        lines.append(hdr)
        lines.append(f"🏆 برنده: <b>{win_safe}</b>")
        lines.append(f"💰 جایزه برنده: <code>{pay_show:,}</code> سکه ({rake_short}: <code>{rake_show:,}</code>)")
        if winner_balance is not None:
            lines.append(f"💳 موجودی برنده: <code>{int(winner_balance):,}</code> سکه")

    kb_fin = InlineKeyboardMarkup([
        [styled_button("⚽ میز جدید", callback_data=f"bet:pn:new:{g.host_user_id}", style="success")]
    ])
    return "\n".join(lines), kb_fin


def render_roulette_card(
    g: RussianRouletteGame,
    *,
    winner_balance: int | None = None,
    net_payout: int | None = None,
    rake_burned: int | None = None,
    pvp_rake_percent: int | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """رندر لابی، خشاب فعال و برنده نهایی رولت روسی PvP با بهداشت کامل HTML و BiDi."""
    host_safe = sanitize_display_name(g.player_name(g.host_user_id), max_len=24)
    pot, rake, net_win, rake_pct = _pvp_pot_and_net(g.stake, len(g.players), pvp_rake_percent)
    rake_desc = (
        "کارمزد میز: ۰٪ (کل میز برای آخرین بازمانده)"
        if rake_pct <= 0
        else f"کارمزد میز: {rake_pct}٪ ({100 - rake_pct}٪ کل میز برای آخرین بازمانده)"
    )
    rake_short = "بدون کارمزد" if rake_pct <= 0 else f"{rake_pct}٪ کارمزد"

    if g.status == "open":
        lines = [
            f"🔫 <b>رولت روسی شرطی</b> (<code>{len(g.players)}/{g.max_players}</code> نفر)",
            f"👤 میزبان: <b>{host_safe}</b>",
            f"💰 شرط نفر: <code>{g.stake:,}</code> سکه | مجموع فعلی میز: <code>{pot:,}</code> سکه",
            f"💸 {rake_desc}",
            "",
            "👥 بازیکنان حاضر:",
        ]
        for idx, (_pid, pname) in enumerate(g.players, start=1):
            p_safe = sanitize_display_name(pname, max_len=24)
            lines.append(f"▫️ بازیکن {idx}: <b>{p_safe}</b>")

        rows: list[list] = [[
            styled_button("✅ ورود به میز", callback_data=f"bet:rr:join:{g.session_id}", style="success"),
            styled_button("🚪 خروج از میز", callback_data=f"bet:rr:lv:{g.session_id}", style="primary"),
        ]]
        if len(g.players) >= g.min_players:
            rows.append([
                styled_button("▶️ شروع بازی", callback_data=f"bet:rr:go:{g.session_id}", style="success"),
                styled_button("❌ لغو میز", callback_data=f"bet:rr:can:{g.session_id}", style="danger"),
            ])
        else:
            rows.append([
                styled_button("❌ لغو میز", callback_data=f"bet:rr:can:{g.session_id}", style="danger"),
            ])
        return "\n".join(lines), InlineKeyboardMarkup(rows)

    if not g.finished:
        cur_uid = g.current_turn_user_id or g.host_user_id
        cur_safe = sanitize_display_name(g.player_name(cur_uid), max_len=24)
        lines = [
            "🔫 <b>رولت روسی شرطی</b>",
            f"💰 مجموع میز: <code>{pot:,}</code> سکه | جایزه برنده: <code>{net_win:,}</code> سکه ({rake_short})",
            f"🔫 خشاب: <code>۱</code> گلوله در <code>{g.chambers_left}</code> خانه",
            f"🎯 نوبت شلیک: <b>{cur_safe}</b>",
        ]
        if g.last_event and g.last_actor_id is not None:
            act_safe = sanitize_display_name(g.player_name(g.last_actor_id), max_len=24)
            if g.last_event == "click":
                lines.append(f"😮‍💨 کلیک! بازیکن <b>{act_safe}</b> زنده ماند.")
            elif g.last_event == "hit":
                lines.append(f"💥 بنگ! بازیکن <b>{act_safe}</b> حذف شد و خشاب دوباره چرخید.")
            elif g.last_event == "afk":
                lines.append(f"⏱ تاخیر! بازیکن <b>{act_safe}</b> حذف شد و خشاب دوباره چرخید.")

        lines.append("")
        lines.append(f"✅ بازمانده‌ها (<code>{len(g.alive_ids)}</code>):")
        for pid in g.alive_ids:
            p_safe = sanitize_display_name(g.player_name(pid), max_len=24)
            mark = " 👈 نوبت" if pid == cur_uid else ""
            lines.append(f"▫️ بازیکن: <b>{p_safe}</b>{mark}")
        if g.eliminated_ids:
            elim_names = " | ".join(
                f"<b>{sanitize_display_name(g.player_name(pid), max_len=24)}</b>"
                for pid in g.eliminated_ids
            )
            lines.append(f"💀 حذف‌شده‌ها: {elim_names}")

        kb = InlineKeyboardMarkup([
            [styled_button("🔫 کشیدن ماشه", callback_data=f"bet:rr:p:{g.session_id}:{g.turn_seq}", style="danger")],
            [styled_button("⏱ حذف به‌دلیل تاخیر", callback_data=f"bet:rr:to:{g.session_id}:{g.turn_seq}", style="primary")],
        ])
        return "\n".join(lines), kb

    win_safe = sanitize_display_name(g.player_name(g.winner_id or g.host_user_id), max_len=24)
    pay_show = net_payout if net_payout is not None else net_win
    rake_show = rake_burned if rake_burned is not None else rake
    lines = ["🔫 <b>پایان رولت روسی شرطی</b>"]
    if g.last_actor_id is not None:
        act_safe = sanitize_display_name(g.player_name(g.last_actor_id), max_len=24)
        if g.last_event == "afk_win":
            lines.append(f"⏱ بازیکن <b>{act_safe}</b> به‌دلیل تاخیر حذف شد.")
        else:
            lines.append(f"💥 بازیکن <b>{act_safe}</b> تیر خورد و حذف شد.")
    lines.extend([
        f"🏆 برنده نهایی: <b>{win_safe}</b>",
        f"💰 جایزه برنده: <code>{pay_show:,}</code> سکه ({rake_short}: <code>{rake_show:,}</code>)",
    ])
    if winner_balance is not None:
        lines.append(f"💳 موجودی برنده: <code>{int(winner_balance):,}</code> سکه")

    kb_fin = InlineKeyboardMarkup([
        [styled_button("🔫 میز جدید", callback_data=f"bet:rr:new:{g.host_user_id}", style="success")]
    ])
    return "\n".join(lines), kb_fin


def _render_pvp_closed_notice(code2: str, host_uid: int | None, msg: str) -> tuple[str, InlineKeyboardMarkup | None]:
    if host_uid is None:
        return msg, None
    lbl = "⚽ میز جدید" if code2 == "pn" else "🔫 میز جدید"
    return msg, InlineKeyboardMarkup([[styled_button(lbl, callback_data=f"bet:{code2}:new:{host_uid}", style="success")]])


_CLASSIC_ARTICLE_PREFIXES = ("gm-sp-", "gm-td-", "gm-c4-", "gm-rp-", "gm-mnf-", "gm-ef-")
_BETTING_ARTICLE_PREFIXES = ("gm-mn-", "gm-bj-", "gm-hl-", "gm-br-", "gm-pn-", "gm-rr-")
_BETTING_HUB_ITEMS: tuple[tuple[str, str, str, str], ...] = (
    ("mnb", "mines", "💣 مین‌روب شرطی", "مین‌روب"),
    ("bj", "blackjack", "🃏 بلک‌جک (۲۱)", "بلک‌جک"),
    ("hl", "hilo", "📈 بالا یا پایین", "بالا یا پایین"),
    ("br", "bridge", "🪟 پل شیشه‌ای", "پل شیشه‌ای"),
    ("pn", "penalty", "⚽ پنالتی PvP", "پنالتی"),
    ("rr", "roulette", "🔫 رولت روسی PvP", "رولت روسی"),
)
_HUB_BET_CODE_TO_GT: dict[str, str] = {
    code: gt for code, gt, _btn, _short in _BETTING_HUB_ITEMS
}
_HUB_CLASSIC_CODES: frozenset[str] = frozenset({"spy", "tod", "c4", "rps", "mnf", "ef"})


def _build_initial_game_card(
    code: str,
    db_uid: int,
    first_name: str,
    balance: int | None,
    *,
    tg_id: int = 0,
    tier_order: int = 1,
    host_gender: str | None = None,
    actor: dict | None = None,
    daily_bet_net_profit: int = 0,
    bot_username: str = "selfer_pro_bot",
    pvp_rake_percent: int | None = None,
    econ_snap: dict[str, int] | None = None,
) -> tuple[str, InlineKeyboardMarkup | None]:
    """منبع واحد ساخت کارت اولیه همه ۱۲ بازی (مشترک بین inline articles و تبدیل درجا از هاب)."""
    if code == "spy":
        return render_spyfall_lobby_card(db_uid, host_name=first_name, host_gender=host_gender)
    if code == "tod":
        return render_tod_lobby_card(db_uid, host_name=first_name, host_gender=host_gender)
    if code == "c4":
        return render_c4_lobby_card(db_uid, host_name=first_name, host_gender=host_gender)
    if code == "rps":
        return render_rps_lobby_card(db_uid, host_name=first_name, host_gender=host_gender)
    if code == "ef":
        return render_ef_lobby_card("0", host_db_id=db_uid, host_name=first_name, host_gender=host_gender)
    if code == "mnf":
        return render_mines_config_card(
            db_uid,
            first_name,
            bet=0,
            mines=5,
            balance=balance,
            tier_order=tier_order,
            owner_gender=host_gender,
            econ_snap=econ_snap,
        )
    if code == "mnb":
        policy = (
            bet_policy_from_snapshot(econ_snap, tier_order)
            if econ_snap is not None
            else get_bet_tier_policy(tier_order)
        )
        init_bet = 0
        if policy.presets:
            first_p = int(policy.presets[0])
            if balance is None or int(balance) >= first_p:
                init_bet = first_p
        return render_mines_config_card(
            db_uid,
            first_name,
            bet=init_bet,
            mines=5,
            balance=balance,
            tier_order=tier_order,
            owner_gender=host_gender,
            econ_snap=econ_snap,
        )

    gt = _HUB_BET_CODE_TO_GT[code]
    spec = _PVE_ARTICLE_SPECS[gt]
    pve_actor = actor if actor is not None else {
        "id": db_uid,
        "telegram_id": tg_id,
        "first_name": first_name,
        "loyalty_points": int(balance or 0),
        "tier_slug": {1: "starter", 2: "active", 3: "loyal", 4: "regular", 5: "pro", 6: "vip"}.get(
            int(tier_order), "starter"
        ),
    }
    return build_stake_picker_card(
        gt,
        spec["picker_label"],
        pve_actor,
        daily_net_profit=daily_bet_net_profit,
        bot_username=bot_username,
        pvp_rake_percent=pvp_rake_percent,
        snapshot=econ_snap,
    )


def _pve_stake_article(
    game_type: str,
    actor: dict | None,
    *,
    daily_net_profit: int = 0,
    bot_username: str = "selfer_pro_bot",
    pvp_rake_percent: int | None = None,
    econ_snap: dict[str, int] | None = None,
) -> tuple[str, InlineQueryResultArticle]:
    spec = _PVE_ARTICLE_SPECS[game_type]
    if actor is not None:
        code_map = {gt: code for code, gt in _HUB_BET_CODE_TO_GT.items()}
        t_card, kb_card = _build_initial_game_card(
            code_map[game_type],
            int(actor["id"]),
            str(actor.get("first_name") or "بازیکن"),
            actor.get("loyalty_points"),
            tg_id=int(actor.get("telegram_id") or 0),
            tier_order=user_level_from_tier_slug(actor.get("tier_slug")),
            host_gender=actor.get("gender"),
            actor=actor,
            daily_bet_net_profit=daily_net_profit,
            bot_username=bot_username,
            pvp_rake_percent=pvp_rake_percent,
            econ_snap=econ_snap,
        )
    else:
        t_card, kb_card = build_stake_picker_card(
            game_type,
            spec["picker_label"],
            None,
            daily_net_profit=daily_net_profit,
            bot_username=bot_username,
            pvp_rake_percent=pvp_rake_percent,
            snapshot=econ_snap,
        )
    art_id = f"{spec['id_prefix']}-{actor['id']}" if actor is not None else f"{spec['id_prefix']}-guest"
    desc = spec["desc"] if actor is not None else "برای شروع بازی شرطی در Xp ثبت‌نام کن"
    return (
        spec["tags"],
        InlineQueryResultArticle(
            id=art_id,
            title=spec["title"],
            description=desc,
            input_message_content=InputTextMessageContent(t_card, parse_mode="HTML", link_preview_options=_NO_PREVIEW),
            reply_markup=kb_card,
        ),
    )


def _blackjack_article(
    actor: dict | None,
    *,
    daily_net_profit: int = 0,
    bot_username: str = "selfer_pro_bot",
) -> tuple[str, InlineQueryResultArticle]:
    return _pve_stake_article(
        "blackjack",
        actor,
        daily_net_profit=daily_net_profit,
        bot_username=bot_username,
    )


# ═══════════════════════════════════════════════════
# ساخت نتایج پاپ‌آپ Inline (`@bot_username`)
# ═══════════════════════════════════════════════════


def _game_articles_for_user(
    db_uid: int,
    tg_id: int,
    first_name: str,
    balance: int | None,
    *,
    tier_order: int = 1,
    host_gender: str | None = None,
    actor: dict | None = None,
    daily_bet_net_profit: int = 0,
    bot_username: str = "selfer_pro_bot",
    pvp_rake_percent: int | None = None,
    econ_snap: dict[str, int] | None = None,
) -> list[tuple[str, InlineQueryResultArticle]]:
    items: list[tuple[str, InlineQueryResultArticle]] = []

    t_sp, kb_sp = _build_initial_game_card("spy", db_uid, first_name, balance, host_gender=host_gender)
    items.append((
        "جاسوس spyfall",
        InlineQueryResultArticle(
            id=f"gm-sp-{db_uid}",
            title="🕵️ جاسوس کیه؟",
            description="۳ تا ۸ نفر • تا ۵۵ 🪙 سکه جایزه",
            input_message_content=InputTextMessageContent(t_sp, parse_mode="HTML", link_preview_options=_NO_PREVIEW),
            reply_markup=kb_sp,
        ),
    ))

    t_td, kb_td = _build_initial_game_card("tod", db_uid, first_name, balance, host_gender=host_gender)
    items.append((
        "جرات جرأت حقیقت tod",
        InlineQueryResultArticle(
            id=f"gm-td-{db_uid}",
            title="🔥 جرأت یا حقیقت گروهی",
            description="۲ تا ۱۰ نفر • ۲۰ تا ۳۰ 🪙 سکه",
            input_message_content=InputTextMessageContent(t_td, parse_mode="HTML", link_preview_options=_NO_PREVIEW),
            reply_markup=kb_td,
        ),
    ))

    t_c4, kb_c4 = _build_initial_game_card("c4", db_uid, first_name, balance, host_gender=host_gender)
    items.append((
        "دوز چهار c4",
        InlineQueryResultArticle(
            id=f"gm-c4-{db_uid}",
            title="🔴 چهار در یک ردیف (Connect 4)",
            description="۲ نفره ۶×۷ • تا ۵۵ 🪙 سکه جایزه",
            input_message_content=InputTextMessageContent(t_c4, parse_mode="HTML", link_preview_options=_NO_PREVIEW),
            reply_markup=kb_c4,
        ),
    ))

    t_rp, kb_rp = _build_initial_game_card("rps", db_uid, first_name, balance, host_gender=host_gender)
    items.append((
        "سنگ دوئل کاغذ قیچی rps",
        InlineQueryResultArticle(
            id=f"gm-rp-{db_uid}",
            title="✂️ دوئل سنگ‌کاغذقیچی (۲ از ۳)",
            description="۲ نفره • تا ۵۵ 🪙 سکه جایزه",
            input_message_content=InputTextMessageContent(t_rp, parse_mode="HTML", link_preview_options=_NO_PREVIEW),
            reply_markup=kb_rp,
        ),
    ))

    t_mnf, kb_mnf = _build_initial_game_card(
        "mnf",
        db_uid,
        first_name,
        balance,
        tier_order=tier_order,
        host_gender=host_gender,
        econ_snap=econ_snap,
    )
    items.append((
        "مین مینروب رایگان آزاد mines",
        InlineQueryResultArticle(
            id=f"gm-mnf-{db_uid}",
            title="💣 مین‌روب رایگان (بازی آزاد)",
            description="تک‌نفره بدون شرط سکه • تمرین با ۵×۵",
            input_message_content=InputTextMessageContent(t_mnf, parse_mode="HTML", link_preview_options=_NO_PREVIEW),
            reply_markup=kb_mnf,
        ),
    ))

    t_ef, kb_ef = _build_initial_game_card("ef", db_uid, first_name, balance, host_gender=host_gender)
    items.append((
        "اسم فامیل esmfamil ef",
        InlineQueryResultArticle(
            id=f"gm-ef-{db_uid}",
            title="📝 اسم فامیل (۲ تا ۶ نفر)",
            description="ورود کلمات در پی‌وی ربات • داوری گروهی 🪙",
            input_message_content=InputTextMessageContent(t_ef, parse_mode="HTML", link_preview_options=_NO_PREVIEW),
            reply_markup=kb_ef,
        ),
    ))

    if econ_snap is None or is_bet_game_enabled_in_snapshot(econ_snap, "mines"):
        t_mn, kb_mn = _build_initial_game_card(
            "mnb",
            db_uid,
            first_name,
            balance,
            tier_order=tier_order,
            host_gender=host_gender,
            econ_snap=econ_snap,
        )
        items.append((
            "مین مینروب شرطی mines",
            InlineQueryResultArticle(
                id=f"gm-mn-{db_uid}",
                title="💣 مین‌روب شرطی (۵×۵)",
                description="تک‌نفره • تا ۲۵ برابر شرط 🪙",
                input_message_content=InputTextMessageContent(t_mn, parse_mode="HTML", link_preview_options=_NO_PREVIEW),
                reply_markup=kb_mn,
            ),
        ))

    pve_actor = actor if actor is not None else {
        "id": db_uid,
        "telegram_id": tg_id,
        "first_name": first_name,
        "loyalty_points": int(balance or 0),
        "tier_slug": {1: "starter", 2: "active", 3: "loyal", 4: "regular", 5: "pro", 6: "vip"}.get(int(tier_order), "starter"),
    }
    for gt in ("blackjack", "hilo", "bridge", "penalty", "roulette"):
        if econ_snap is not None and not is_bet_game_enabled_in_snapshot(econ_snap, gt):
            continue
        items.append(
            _pve_stake_article(
                gt,
                pve_actor,
                daily_net_profit=daily_bet_net_profit,
                bot_username=bot_username,
                pvp_rake_percent=pvp_rake_percent,
                econ_snap=econ_snap,
            )
        )

    return items


def _build_betting_disabled_article() -> InlineQueryResultArticle:
    txt = (
        "🔒 <b>بازی‌های شرطی موقتاً غیرفعال هستند</b>\n\n"
        "در حال حاضر همه بازی‌های شرطی توسط مدیریت غیرفعال شده‌اند.\n"
        "می‌توانی با نوشتن <code>عادی</code> از بازی‌های رایگان گروهی لذت ببری!"
    )
    return InlineQueryResultArticle(
        id="gm-bet-disabled",
        title="🔒 بازی‌های شرطی موقتاً غیرفعال هستند",
        description="در حال حاضر هیچ بازی شرطی فعالی وجود ندارد — از بازی‌های عادی استفاده کن.",
        input_message_content=InputTextMessageContent(txt, parse_mode="HTML", link_preview_options=_NO_PREVIEW),
    )


def render_classic_games_hub_card(
    host_tg_id: int,
    *,
    show_betting_switch: bool = True,
) -> tuple[str, InlineKeyboardMarkup]:
    """کارت تعاملی ۲ستونه برای ۶ بازی عادی (رایگان) اینلاین."""
    text = (
        "🎮 <b>منوی بازی‌های عادی (رایگان)</b>\n"
        "┄┄┄┄┄┄┄┄┄┄\n"
        "یکی از بازی‌های گروهی و سرگرمی زیر را انتخاب کن تا همین‌جا باز شود:"
    )
    rows: list[list] = [
        [
            styled_button("🕵️ جاسوس", callback_data=f"gm:hp:spy:{host_tg_id}", style="primary"),
            styled_button("🎭 جرات یا حقیقت", callback_data=f"gm:hp:tod:{host_tg_id}", style="primary"),
        ],
        [
            styled_button("🔴 دوز ۴ تایی", callback_data=f"gm:hp:c4:{host_tg_id}", style="primary"),
            styled_button("✊ سنگ کاغذ قیچی", callback_data=f"gm:hp:rps:{host_tg_id}", style="primary"),
        ],
        [
            styled_button("💣 مین‌روب رایگان", callback_data=f"gm:hp:mnf:{host_tg_id}", style="primary"),
            styled_button("📝 اسم فامیل", callback_data=f"gm:hp:ef:{host_tg_id}", style="primary"),
        ],
    ]
    util_row = []
    if show_betting_switch:
        util_row.append(styled_button("🎰 بازی‌های شرطی", callback_data=f"gm:hp:bet:{host_tg_id}", style="primary"))
    util_row.append(styled_button("❌ بستن", callback_data=f"gm:hp:x:{host_tg_id}", style="danger"))
    rows.append(util_row)
    return text, InlineKeyboardMarkup(rows)


def render_betting_games_hub_card(
    host_tg_id: int,
    *,
    econ_snap: dict[str, int] | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """کارت تعاملی ۲ستونه برای بازی‌های شرطی فعال (با حذف خودکار بازی‌های غیرفعال)."""
    enabled_items = [
        (code, label)
        for code, gt, label, _short in _BETTING_HUB_ITEMS
        if econ_snap is None or is_bet_game_enabled_in_snapshot(econ_snap, gt)
    ]
    dice_on = econ_snap is None or is_bet_game_enabled_in_snapshot(econ_snap, "dice_slot")
    text = (
        "🎰 <b>منوی بازی‌های شرطی (🪙 سکه)</b>\n"
        "┄┄┄┄┄┄┄┄┄┄\n"
        "یکی از بازی‌های شرطی فعال زیر را انتخاب کن تا پنل شرط آن همین‌جا باز شود:"
    )
    rows: list[list] = []
    for i in range(0, len(enabled_items), 2):
        rows.append([
            styled_button(lbl, callback_data=f"gm:hp:{code}:{host_tg_id}", style="primary")
            for code, lbl in enabled_items[i:i + 2]
        ])
    if dice_on:
        rows.append([
            styled_button("🎲 بازی‌های انیمیشنی", callback_data=f"gm:hp:dc:{host_tg_id}", style="primary")
        ])
    rows.append([
        styled_button("🎮 بازی‌های عادی", callback_data=f"gm:hp:cls:{host_tg_id}", style="primary"),
        styled_button("❌ بستن", callback_data=f"gm:hp:x:{host_tg_id}", style="danger"),
    ])
    return text, InlineKeyboardMarkup(rows)


def _match_game_articles(articles: list[tuple[str, InlineQueryResultArticle]], q: str) -> list[InlineQueryResultArticle]:
    q_low = (q or "").strip().lower().replace("أ", "ا")
    q_norm = re.sub(r"^(?:بازی|games?)\s+", "", q_low).strip()
    if q_norm in ("عادی", "رایگان", "کلاسیک", "classic", "free"):
        return [art for _tags, art in articles if art.id.startswith(_CLASSIC_ARTICLE_PREFIXES)]
    if q_norm in ("شرطی", "شرط", "شرطبندی", "شرط‌بندی", "bet", "betting"):
        bet_arts = [art for _tags, art in articles if art.id.startswith(_BETTING_ARTICLE_PREFIXES)]
        return bet_arts or [_build_betting_disabled_article()]
    if not q_low or q_low in ("بازی", "game", "games"):
        return [art for _, art in articles]
    matched = [art for tags, art in articles if any(tok in tags for tok in q_low.split())]
    return matched or [art for _, art in articles]


async def _is_inline_games_enabled(db_uid: int, *, actor: dict | None = None) -> bool:
    if db_uid <= 0:
        return await entitlements.can_access_games_for_free(actor)
    if actor is not None and bool(actor.get("is_banned")):
        return False
    ft = await db.get_feature_entry(db_uid, "inline_games")
    if ft is not None and not bool(ft.get("is_enabled", True)):
        return False
    if await entitlements.is_feature_allowed(db_uid, "inline_games"):
        return True
    if actor is None:
        actor = await db.get_user_by_id(db_uid)
    return await entitlements.can_access_games_for_free(actor)


async def _can_play_games_for_actor(user: dict | None, *, tg_id: int | None = None) -> bool:
    if user is None and tg_id is not None:
        user = await db.get_user(int(tg_id))
    if user is not None:
        if bool(user.get("is_banned")):
            return False
        return await _is_inline_games_enabled(int(user["id"]), actor=user)
    return await entitlements.can_access_games_for_free(None)


async def _is_host_uid_actor(host_uid: int, actor_tg: int) -> bool:
    if int(host_uid) < 0:
        if int(actor_tg) != -int(host_uid):
            return False
        u = await db.get_user(int(actor_tg))
        return not bool(u and u.get("is_banned"))
    host_user = await db.get_user_by_id(int(host_uid))
    return bool(host_user and not host_user.get("is_banned") and int(host_user["telegram_id"]) == int(actor_tg))


async def inline_game_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """پاسخ به `@bot_username <کلمه بازی>` با ۱۲ بازی یا کارت ثبت‌نام برای کاربران جدید."""
    iq = update.inline_query
    if not iq:
        return
    bot_uname = _resolve_bot_username(context)
    actor = await resolve_inline_actor(iq.from_user.id)
    if actor is None:
        raw_u = await db.get_user(int(iq.from_user.id))
        if raw_u is not None and bool(raw_u.get("is_banned")):
            await iq.answer([], cache_time=0, is_personal=True)
            return
        if not await entitlements.can_access_games_for_free(None):
            _, reg_art = _blackjack_article(None, bot_username=bot_uname)
            await iq.answer([reg_art], cache_time=0, is_personal=True)
            return
        db_uid = -abs(int(iq.from_user.id))
        first_name = _actor_name(iq.from_user) or "بازیکن"
        bal = 0
        tier_order = 1
        host_gender = None
        bet_stat: dict = {}
    else:
        db_uid = int(actor["id"])
        if not await _is_inline_games_enabled(db_uid, actor=actor):
            await iq.answer([], cache_time=0, is_personal=True)
            return
        first_name = _actor_name(iq.from_user) or str(actor.get("first_name") or "بازیکن")
        bal = int(actor.get("loyalty_points") or 0)
        tier_order = user_level_from_tier_slug(actor.get("tier_slug"))
        host_gender = actor.get("gender")
        bet_stat = await db.get_user_daily_bet_stat(iq.from_user.id, tehran_day_key())

    econ_snap = await get_economy_snapshot()
    live_rake_pct = int(econ_snap.get("pvp_rake_percent", PVP_RAKE_PERCENT))
    articles = _game_articles_for_user(
        db_uid,
        iq.from_user.id,
        first_name,
        bal,
        tier_order=tier_order,
        host_gender=host_gender,
        actor=actor,
        daily_bet_net_profit=int(bet_stat.get("net_profit") or 0),
        bot_username=bot_uname,
        pvp_rake_percent=live_rake_pct,
        econ_snap=econ_snap,
    )
    results = _match_game_articles(articles, iq.query or "")
    await iq.answer(results, cache_time=0, is_personal=True)


async def inline_popup_launcher(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """پاپ‌آپ ۲دسته‌ای پیش‌فرض هنگام تایپ `@bot_username`: راهنمای سریع + منوی عادی + منوی شرطی."""
    iq = update.inline_query
    if not iq:
        return
    bot_uname = _resolve_bot_username(context)
    actor = await resolve_inline_actor(iq.from_user.id)
    from bot.help_panel import build_inline_help_article

    if actor is None:
        raw_u = await db.get_user(int(iq.from_user.id))
        if raw_u is not None and bool(raw_u.get("is_banned")):
            await iq.answer([], cache_time=0, is_personal=True)
            return
        help_art = await build_inline_help_article(iq.from_user.id, iq.query or "")
        if not await entitlements.can_access_games_for_free(None):
            _, reg_art = _blackjack_article(None, bot_username=bot_uname)
            results: list[InlineQueryResultArticle] = [reg_art]
            if help_art is not None:
                results.append(help_art)
            await iq.answer(results, cache_time=0, is_personal=True)
            return
    else:
        db_uid = int(actor["id"])
        help_art = await build_inline_help_article(iq.from_user.id, iq.query or "")
        if not await _is_inline_games_enabled(db_uid, actor=actor):
            results = [help_art] if help_art is not None else []
            await iq.answer(results, cache_time=0, is_personal=True)
            return

    econ_snap = await get_economy_snapshot()
    enabled_bet_shorts = [
        short_lbl
        for _code, gt, _btn, short_lbl in _BETTING_HUB_ITEMS
        if is_bet_game_enabled_in_snapshot(econ_snap, gt)
    ]
    if is_bet_game_enabled_in_snapshot(econ_snap, "dice_slot"):
        enabled_bet_shorts.append("تاس و اسلات")
    has_bet = bool(enabled_bet_shorts)

    results = []
    if help_art is not None:
        quick_body_html = (
            f"{help_art.input_message_content.message_text}\n\n"
            "🤫 <b>نجوا:</b> برای ارسال نجوا، متن پیام را تایپ کنید "
            "(و در صورت نیاز <code>@آیدی</code> بزنید)."
        )
        results.append(
            InlineQueryResultArticle(
                id="help_quick",
                title="💡 راهنمای سریع | بنویس: «عادی» یا «شرطی»",
                description="با نوشتن «عادی» یا «شرطی» لیست باز می‌شود | 🤫 نجوا: متن را تایپ کنید",
                input_message_content=InputTextMessageContent(
                    quick_body_html,
                    parse_mode="HTML",
                    link_preview_options=_NO_PREVIEW,
                ),
                reply_markup=help_art.reply_markup,
            )
        )

    cls_txt, cls_kb = render_classic_games_hub_card(iq.from_user.id, show_betting_switch=has_bet)
    results.append(
        InlineQueryResultArticle(
            id="hub_classic",
            title="🎮 بازی‌های عادی (رایگان)",
            description="جاسوس، جرات یا حقیقت، دوز ۴ تایی، سنگ کاغذ قیچی، مین‌روب رایگان و اسم فامیل",
            input_message_content=InputTextMessageContent(cls_txt, parse_mode="HTML", link_preview_options=_NO_PREVIEW),
            reply_markup=cls_kb,
        )
    )

    if has_bet:
        bet_txt, bet_kb = render_betting_games_hub_card(iq.from_user.id, econ_snap=econ_snap)
        results.append(
            InlineQueryResultArticle(
                id="hub_betting",
                title="🎰 بازی‌های شرطی (سکه)",
                description=" · ".join(enabled_bet_shorts),
                input_message_content=InputTextMessageContent(bet_txt, parse_mode="HTML", link_preview_options=_NO_PREVIEW),
                reply_markup=bet_kb,
            )
        )

    await iq.answer(results, cache_time=0, is_personal=True)


# ═══════════════════════════════════════════════════
# هاب بازی‌ها در ربات (`gm:hub`)
# ═══════════════════════════════════════════════════


def build_games_hub_view(
    allowed_features: AbstractSet[str],
    econ_snap: dict[str, int] | None = None,
) -> tuple[str, InlineKeyboardMarkup] | None:
    if "inline_games" not in allowed_features:
        return None
    cap1 = int((econ_snap or {}).get("tier_l1_game_daily_cap", 150))
    cap6 = int((econ_snap or {}).get("tier_l6_game_daily_cap", 900))
    rake_pct = max(0, min(50, int((econ_snap or {}).get("pvp_rake_percent", PVP_RAKE_PERCENT))))
    win_share = 100 - rake_pct

    def _bet_on(gt: str) -> bool:
        return econ_snap is None or is_bet_game_enabled_in_snapshot(econ_snap, gt)

    lines = [
        "🎮 <b>بازی‌های گروهی و شرطی داخل چت</b>\n",
        f"<blockquote>🪙 سقف روزانه: <code>{cap1:,}</code> تا <code>{cap6:,}</code> سکه بر اساس سطح</blockquote>\n",
        "▫️ 🕵️ <b>جاسوس کیه؟</b> (۳ تا ۸ نفر) — برد <code>+35</code> • میزبانی <code>+20</code> سکه",
        "▫️ 🔥 <b>جرأت یا حقیقت</b> (۲ تا ۱۰ نفر) — میزبان <code>+30</code> • اعضا <code>+20</code> سکه",
        "▫️ 🔴 <b>چهار در یک ردیف</b> (۲ نفر) — برد <code>+35</code> • میزبانی <code>+20</code> سکه",
        "▫️ ✂️ <b>سنگ‌کاغذقیچی</b> (۲ نفر) — برد <code>+35</code> • میزبانی <code>+20</code> سکه",
    ]
    bet_desc_specs = (
        ("mines", "▫️ 💣 <b>مین‌روب شرطی</b> (تک‌نفره) — شرط با 🪙 سکه تا ضریب <code>25x</code>"),
        ("blackjack", "▫️ 🃏 <b>بلک‌جک شرطی (۲۱)</b> (تک‌نفره) — علیه بانک با دوبل و پرداخت ۶:۵"),
        ("hilo", "▫️ 📈 <b>بالا یا پایین شرطی</b> (تک‌نفره) — حدس کارت بعدی با ضریب پلکانی"),
        ("bridge", "▫️ 🌉 <b>پل شیشه‌ای شرطی</b> (تک‌نفره) — عبور از ۸ پله با برداشت در هر مرحله"),
        ("penalty", f"▫️ ⚽ <b>پنالتی شرطی</b> (۲ نفره) — شوت و مهار هم‌زمان ({win_share}٪ میز برای برنده)"),
        ("roulette", f"▫️ 🔫 <b>رولت روسی شرطی</b> (۲ تا ۶ نفر) — آخرین بازمانده ({win_share}٪ میز برای برنده)"),
        ("dice_slot", "▫️ 🎰 <b>بازی‌های انیمیشنی دایس</b> (۱ تا ۴ نفر) — 🎰 🎲 🏀 🎯 🎳 با دستور <code>/dice</code>"),
    )
    for gt, line_txt in bet_desc_specs:
        if _bet_on(gt):
            lines.append(line_txt)

    cmd_suffix = "، <code>.مین</code>" if _bet_on("mines") else ""
    lines.append(
        f"\n💡 دستورات سلف‌بات: <code>.بازی</code>، <code>.جاسوس</code>، <code>.جرات</code>، <code>.دوز</code>، <code>.سنگ</code>، <code>.اسم فامیل</code>{cmd_suffix}"
    )

    kb_rows: list[list] = [
        [
            styled_button("🕵️ جاسوس کیه؟", switch_inline_query="جاسوس", style="primary"),
            styled_button("🔥 جرأت یا حقیقت", switch_inline_query="جرات", style="primary"),
        ],
        [
            styled_button("🔴 چهار در یک ردیف", switch_inline_query="دوز", style="primary"),
            styled_button("✂️ سنگ‌کاغذقیچی", switch_inline_query="سنگ", style="primary"),
        ],
        [
            styled_button("📝 اسم فامیل (۲-۶ نفر)", switch_inline_query="اسم فامیل", style="primary"),
        ],
    ]
    pve_btns: list = []
    if _bet_on("mines"):
        pve_btns.append(styled_button("💣 مین‌روب (همین چت)", switch_inline_query_current_chat="مین", style="success"))
    if _bet_on("blackjack"):
        pve_btns.append(styled_button("🃏 بلک‌جک (همین چت)", switch_inline_query_current_chat="بلک", style="success"))
    if _bet_on("hilo"):
        pve_btns.append(styled_button("📈 بالا یا پایین (همین چت)", switch_inline_query_current_chat="بالا", style="success"))
    if _bet_on("bridge"):
        pve_btns.append(styled_button("🌉 پل شیشه‌ای (همین چت)", switch_inline_query_current_chat="پل", style="success"))
    for i in range(0, len(pve_btns), 2):
        kb_rows.append(pve_btns[i : i + 2])

    pvp_btns: list = []
    if _bet_on("penalty"):
        pvp_btns.append(styled_button("⚽ پنالتی شرطی (۲ نفره)", switch_inline_query="پنالتی", style="primary"))
    if _bet_on("roulette"):
        pvp_btns.append(styled_button("🔫 رولت روسی (۲ تا ۶ نفر)", switch_inline_query="رولت", style="primary"))
    if pvp_btns:
        kb_rows.append(pvp_btns)
    if _bet_on("dice_slot"):
        kb_rows.append([styled_button("🎲 بازی‌های انیمیشنی (🎰🎲🏀🎯🎳)", callback_data="da:menu", style="success")])

    kb_rows.append([styled_button("🔙 بازگشت", callback_data="features")])
    return "\n".join(lines), InlineKeyboardMarkup(kb_rows)


# ═══════════════════════════════════════════════════
# تسویه جوایز و هندلر `gm:*`
# ═══════════════════════════════════════════════════


async def _settle_spyfall_rewards(g: SpyfallGame) -> list[str]:
    if g.settled:
        return []
    g.settled = True
    notes: list[str] = []
    spies = g.spy_tg_ids or ({g.spy_tg_id} if g.spy_tg_id is not None else set())
    opp_key = "spy:" + ",".join(str(x) for x in sorted(g.player_ids()))
    for p in g.players:
        is_spy = p.tg_id in spies
        won = (not is_spy) if g.spy_caught else is_spy
        is_host = (p.tg_id == g.host_tg_id)
        pts = (loyalty.GAME_REWARD_COMPETITIVE_WIN if won else 0) + (loyalty.GAME_REWARD_HOST_COMPLETION if is_host else 0)
        res = await loyalty.grant_game_reward(
            p.tg_id,
            pts,
            game_type="spyfall",
            won=won,
            is_host=is_host,
            is_win=bool(won),
            host_bonus_portion=loyalty.GAME_REWARD_HOST_COMPLETION if is_host else 0,
            opponent_key=opp_key,
        )
        tag = "برد + میزبانی" if (won and is_host) else ("برد" if won else "میزبانی")
        line = _format_reward_entry(p.name, res, requested_pts=pts, reason_tag=tag, gender=p.gender)
        if line:
            notes.append(line)
    return notes


async def _settle_tod_rewards(g: TodGame) -> list[str]:
    if g.settled:
        return []
    g.settled = True
    if g.turns_completed < 3 or len(g.players) < 2:
        return []
    notes: list[str] = []
    opp_key = "tod:" + ",".join(str(x) for x in sorted(g.player_ids()))
    for p in g.players:
        is_host = (p.tg_id == g.host_tg_id)
        pts = loyalty.GAME_REWARD_TOD_HOST if is_host else loyalty.GAME_REWARD_TOD_PLAYER
        host_extra = max(0, loyalty.GAME_REWARD_TOD_HOST - loyalty.GAME_REWARD_TOD_PLAYER) if is_host else 0
        res = await loyalty.grant_game_reward(
            p.tg_id,
            pts,
            game_type="tod",
            won=None,
            is_host=is_host,
            is_win=False,
            host_bonus_portion=host_extra,
            opponent_key=opp_key,
        )
        tag = "میزبانی" if is_host else "مشارکت"
        line = _format_reward_entry(p.name, res, requested_pts=pts, reason_tag=tag, gender=p.gender)
        if line:
            notes.append(line)
    return notes


async def _settle_c4_rewards(g: Connect4Game) -> list[str]:
    if g.settled:
        return []
    g.settled = True
    notes: list[str] = []
    pairs = [
        (g.host_tg_id, g.host_name, g.host_gender, str(g.opp_tg_id), g.winner_slot == 1),
        (int(g.opp_tg_id), g.opp_name, g.opp_gender, str(g.host_tg_id), g.winner_slot == 2),
    ]
    for tg_id, name, p_gender, opp_key, won in pairs:
        is_host = (tg_id == g.host_tg_id)
        if g.winner_slot is not None:
            pts = ((loyalty.GAME_REWARD_COMPETITIVE_WIN if won else 0) + (loyalty.GAME_REWARD_HOST_COMPLETION if is_host else 0)) if g.total_moves >= 7 else 0
            tag = "برد + میزبانی" if (won and is_host) else ("برد" if won else "میزبانی")
        elif g.is_draw:
            pts = loyalty.GAME_REWARD_C4_DRAW if g.total_moves >= 12 else 0
            tag = "تساوی"
        else:
            pts = 0
            tag = "مشارکت"
        res = await loyalty.grant_game_reward(
            tg_id,
            pts,
            game_type="c4",
            won=bool(won),
            is_host=is_host,
            is_win=bool(g.winner_slot is not None and g.total_moves >= 7 and won),
            host_bonus_portion=loyalty.GAME_REWARD_HOST_COMPLETION if is_host else 0,
            opponent_key=opp_key,
        )
        line = _format_reward_entry(name, res, requested_pts=pts, reason_tag=tag, gender=p_gender)
        if line:
            notes.append(line)
    return notes


async def _settle_rps_rewards(g: RpsGame) -> list[str]:
    if g.settled:
        return []
    g.settled = True
    if g.target_wins == 1:
        return []
    if g.surrendered_by_tg_id is not None and g.rounds_completed < 1:
        return []
    notes: list[str] = []
    pairs = [
        (g.host_tg_id, g.host_name, g.host_gender, str(g.opp_tg_id), g.winner_tg_id == g.host_tg_id),
        (int(g.opp_tg_id), g.opp_name, g.opp_gender, str(g.host_tg_id), g.winner_tg_id == int(g.opp_tg_id)),
    ]
    for tg_id, name, p_gender, opp_key, won in pairs:
        is_host = (tg_id == g.host_tg_id)
        pts = (loyalty.GAME_REWARD_COMPETITIVE_WIN if won else 0) + (loyalty.GAME_REWARD_HOST_COMPLETION if is_host else 0)
        res = await loyalty.grant_game_reward(
            tg_id,
            pts,
            game_type="rps",
            won=bool(won),
            is_host=is_host,
            is_win=bool(won),
            host_bonus_portion=loyalty.GAME_REWARD_HOST_COMPLETION if is_host else 0,
            opponent_key=opp_key,
        )
        tag = "برد + میزبانی" if (won and is_host) else ("برد" if won else "میزبانی")
        line = _format_reward_entry(name, res, requested_pts=pts, reason_tag=tag, gender=p_gender)
        if line:
            notes.append(line)
    return notes


async def _get_or_create_lobby_unlocked(
    game_type: str,
    host_db_id: int,
    msg_key: str,
    *,
    fallback_tg_id: int | None = None,
    fallback_name: str | None = None,
) -> tuple[object | None, str | None]:
    """ایجاد/بازیابی لابی وقتی فراخواننده از قبل `get_creation_lock(msg_key)` را در اختیار دارد."""
    existing = get_game_by_msg_key(msg_key)
    if existing is not None:
        return existing, None

    if is_msg_cancelled(msg_key):
        return None, "⏳ این بازی قبلاً لغو شده است."

    if int(host_db_id) < 0:
        host_tg = -int(host_db_id)
        host_user = await db.get_user(host_tg)
        if host_user is not None and bool(host_user.get("is_banned")):
            return None, "⛔ حساب کاربری میزبان مسدود است."
        if not await _can_play_games_for_actor(host_user, tg_id=host_tg):
            return None, "⛔ این قابلیت برای میزبان فعال نیست."
        host_gender = host_user.get("gender") if host_user else None
        host_name = (
            ((host_user.get("first_name") or "").strip() if host_user else "")
            or (fallback_name if (fallback_tg_id is not None and int(fallback_tg_id) == host_tg and fallback_name) else "")
            or "میزبان"
        )
    else:
        host_user = await db.get_user_by_id(int(host_db_id))
        if host_user is None or bool(host_user.get("is_banned")):
            return None, "⛔ میزبان این بازی در سیستم یافت نشد."
        if not await _is_inline_games_enabled(int(host_db_id), actor=host_user):
            return None, "⛔ این قابلیت برای میزبان فعال نیست."
        host_tg = int(host_user["telegram_id"])
        host_gender = host_user.get("gender")
        host_name = (host_user.get("first_name") or "").strip() or (
            f"@{host_user['username']}" if host_user.get("username") else "میزبان"
        )
    now = time.monotonic()
    gid = new_game_id()

    if game_type == "sp":
        g = SpyfallGame(
            game_id=gid, msg_key=msg_key, game_type="spyfall",
            host_db_id=int(host_db_id), host_tg_id=host_tg, host_name=host_name,
            host_gender=host_gender,
            created_at=now, last_activity_at=now,
            players=[PlayerInfo(tg_id=host_tg, name=host_name, gender=host_gender)],
        )
    elif game_type == "td":
        g = TodGame(
            game_id=gid, msg_key=msg_key, game_type="tod",
            host_db_id=int(host_db_id), host_tg_id=host_tg, host_name=host_name,
            host_gender=host_gender,
            created_at=now, last_activity_at=now,
            players=[PlayerInfo(tg_id=host_tg, name=host_name, gender=host_gender)],
        )
    elif game_type == "c4":
        g = Connect4Game(
            game_id=gid, msg_key=msg_key, game_type="c4",
            host_db_id=int(host_db_id), host_tg_id=host_tg, host_name=host_name,
            host_gender=host_gender,
            created_at=now, last_activity_at=now,
        )
    elif game_type == "rp":
        g = RpsGame(
            game_id=gid, msg_key=msg_key, game_type="rps",
            host_db_id=int(host_db_id), host_tg_id=host_tg, host_name=host_name,
            host_gender=host_gender,
            created_at=now, last_activity_at=now,
        )
    elif game_type == "ef":
        g = EsmFamilGame(
            game_id=gid, msg_key=msg_key, game_type="esm_famil",
            host_db_id=int(host_db_id), host_tg_id=host_tg, host_name=host_name,
            host_gender=host_gender,
            created_at=now, last_activity_at=now,
            host_id=host_tg,
            players=[{"id": host_tg, "name": host_name}],
        )
    else:
        return None, "❌ نوع بازی نامعتبر است."

    register_game(g, now_mono=now)
    return g, None


async def _ensure_lobby_game(
    game_type: str,
    host_db_id: int,
    msg_key: str,
    *,
    fallback_tg_id: int | None = None,
    fallback_name: str | None = None,
) -> tuple[object | None, str | None]:
    """ایجاد ایمن لابی تحت قفل `msg_key` با بازیابی خودکار اطلاعات میزبان از DB."""
    if is_msg_cancelled(msg_key):
        return None, "⏳ این بازی قبلاً لغو شده است."
    async with get_creation_lock(msg_key):
        return await _get_or_create_lobby_unlocked(
            game_type,
            host_db_id,
            msg_key,
            fallback_tg_id=fallback_tg_id,
            fallback_name=fallback_name,
        )


def _render_by_sub(sub: str, g, reward_notes: list[str] | None = None):
    if sub == "sp":
        return render_spyfall_card(g, reward_notes)
    if sub == "td":
        return render_tod_card(g, reward_notes)
    if sub == "c4":
        return render_c4_card(g, reward_notes)
    if sub == "rp":
        return render_rps_card(g, reward_notes)
    if sub == "ef":
        return render_ef_card(g, reward_notes=reward_notes)
    return "", None


async def _handle_multiplayer_rematch(query, sub: str, gid: str, msg_key: str, actor_tg: int) -> None:
    expected_cls = {"sp": SpyfallGame, "td": TodGame, "c4": Connect4Game, "rp": RpsGame}.get(sub)
    if expected_cls is None or not isinstance(get_game(gid), expected_cls):
        await query.answer("⏳ این بازی منقضی شده است؛ یک بازی جدید باز کنید.", show_alert=True)
        return

    async with get_creation_lock(msg_key):
        old = get_game(gid)
        if not isinstance(old, expected_cls):
            await query.answer("⏳ این بازی منقضی شده است؛ یک بازی جدید باز کنید.", show_alert=True)
            return
        async with old.lock:
            if actor_tg != old.host_tg_id:
                await query.answer("⛔ فقط سازنده بازی می‌تواند دست جدید بسازد.", show_alert=True)
                return
            if not old.finished:
                await query.answer("این بازی هنوز به پایان نرسیده است.", show_alert=True)
                return
            new_gid = new_game_id()
            new_g = old.create_rematch(new_gid, time.monotonic())
            unregister_game(old)
            register_game(new_g, now_mono=new_g.created_at)

    t_txt, t_kb = _render_by_sub(sub, new_g)
    await query.answer("🔁 لابی جدید آماده شد!")
    await _safe_edit(query, t_txt, t_kb)


# ──────────────────────────────────────────────────────────────────────────────
# ۶) اسم فامیل آنلاین (`gm:ef:*` + ورود مرحله‌به‌مرحله در پی‌وی ربات)
# ──────────────────────────────────────────────────────────────────────────────


_EF_BIDI_STRIP_RE = re.compile(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069]+")


def _ef_rtl_name(raw_name: str | None, limit: int = 18) -> str:
    """ایزوله‌سازی نام بازیکن برای رندر راست‌به‌چپ امن حتی با حروف لاتین و نمادها."""
    clean = " ".join(_EF_BIDI_STRIP_RE.sub("", str(raw_name or "")).split()).strip()
    if not clean:
        clean = "بازیکن"
    if len(clean) > limit:
        clean = clean[: max(1, limit - 1)].rstrip() + "…"
    return f"\u2068{html.escape(clean)}\u2069"


def _ef_sub_word(g: EsmFamilGame, uid: int, cat_idx: int) -> str:
    subs = g.submissions.get(int(uid))
    if isinstance(subs, dict):
        val = subs.get(cat_idx)
    elif subs is not None and 0 <= cat_idx < len(subs):
        val = subs[cat_idx]
    else:
        val = None
    return str(val or "").strip()


def _ef_has_any_word(g: EsmFamilGame, uid: int) -> bool:
    subs = g.submissions.get(int(uid))
    if not subs:
        return False
    vals = subs.values() if isinstance(subs, dict) else subs
    return any(bool(str(v).strip()) for v in vals if v is not None)


def _ef_score_badge(g: EsmFamilGame, uid: int, cat_idx: int, raw_word: str) -> str:
    if not str(raw_word or "").strip():
        return "—"
    pts = g.round_word_points.get((cat_idx, int(uid)), 0)
    if pts == 10:
        return "🟢 10"
    if pts == 5:
        return "🟡 5"
    if g.is_player_word_rejected(int(uid), cat_idx):
        return "🔴 0 (رد شد)"
    return "🔴 0"


def _ef_sorted_players(g: EsmFamilGame) -> list[dict]:
    indexed = list(enumerate(g.players))
    indexed.sort(
        key=lambda item: (
            -g.total_scores.get(int(item[1]["id"]), 0),
            -g.round_scores.get(int(item[1]["id"]), 0),
            item[0],
        )
    )
    return [p for _, p in indexed]


def _ef_player_cards_blocks(
    g: EsmFamilGame,
    ranked_players: list[dict],
    *,
    word_limit: int = 22,
    show_round_pts: bool = True,
) -> list[str]:
    medals = ("🥇", "🥈", "🥉")
    blocks: list[str] = []
    for idx, p in enumerate(ranked_players):
        uid = int(p["id"])
        nm_iso = _ef_rtl_name(p.get("name"), limit=18)
        medal = medals[idx] if idx < 3 else "▫️"
        r_pts = g.round_scores.get(uid, 0)
        if not _ef_has_any_word(g, uid):
            blocks.append(f"\u200f▫️ <b>{nm_iso}</b> — کلمه‌ای ثبت نکرد")
            continue
        body_lines: list[str] = []
        for cat_idx, (ckey, clabel) in enumerate(ESM_FAMIL_CATEGORIES):
            icon = ESM_FAMIL_CATEGORY_ICONS.get(ckey, "📋")
            raw_clean = _ef_sub_word(g, uid, cat_idx)
            if not raw_clean:
                cell = "—"
            else:
                badge = _ef_score_badge(g, uid, cat_idx, raw_clean)
                clipped = raw_clean[:word_limit] + ("…" if len(raw_clean) > word_limit else "")
                cell = f"{html.escape(clipped)}  •  {badge}"
            body_lines.append(f"\u200f{icon} {html.escape(clabel)}: {cell}")
        if show_round_pts:
            hdr = f"\u200f{medal} <b>{nm_iso}</b> — امتیاز دور: {r_pts}"
        else:
            hdr = f"\u200f{medal} <b>{nm_iso}</b>"
        blocks.append(hdr + "\n<blockquote expandable>" + "\n".join(body_lines) + "</blockquote>")
    return blocks


def _ef_column_cards_blocks(
    g: EsmFamilGame,
    ranked_players: list[dict],
    *,
    word_limit: int = 22,
) -> list[str]:
    blocks: list[str] = []
    for cat_idx, (ckey, clabel) in enumerate(ESM_FAMIL_CATEGORIES):
        icon = ESM_FAMIL_CATEGORY_ICONS.get(ckey, "📋")
        col_lines: list[str] = []
        for p in ranked_players:
            uid = int(p["id"])
            raw_clean = _ef_sub_word(g, uid, cat_idx)
            if not raw_clean:
                continue
            badge = _ef_score_badge(g, uid, cat_idx, raw_clean)
            clipped = raw_clean[:word_limit] + ("…" if len(raw_clean) > word_limit else "")
            col_lines.append(
                f"\u200f{_ef_rtl_name(p.get('name'), limit=16)}: {html.escape(clipped)}  •  {badge}"
            )
        if not col_lines:
            blocks.append(f"\u200f{icon} <b>{html.escape(clabel)}</b> — بدون پاسخ")
        else:
            blocks.append(
                f"\u200f{icon} <b>{html.escape(clabel)}</b>\n<blockquote expandable>"
                + "\n".join(col_lines)
                + "</blockquote>"
            )
    return blocks


def render_ef_lobby_card(
    gid: str,
    *,
    host_db_id: int | None = None,
    host_name: str = "میزبان",
    host_gender: str | None = None,
    players: list[dict] | None = None,
    timer_seconds: int = 90,
    total_rounds: int = 1,
) -> tuple[str, InlineKeyboardMarkup]:
    del host_gender  # تمرکز روی رندر یکدست و RTL نام بازیکنان در اسم‌فامیل
    plist = list(players) if players else [{"id": 0, "name": host_name}]
    cat_summary = " · ".join(lbl for _k, lbl in ESM_FAMIL_CATEGORIES)
    lines = [
        "📝 <b>اسم فامیل</b>  •  لابی بازی",
        "",
        f"<blockquote>⏱ زمان هر راند: <b>{int(timer_seconds)} ثانیه</b>",
        f"🔁 تعداد راند: <b>{int(total_rounds)} راند</b>",
        f"📋 ستون‌ها: {html.escape(cat_summary)}</blockquote>",
        "",
        f"👥 <b>بازیکنان ({len(plist)} از 6):</b>",
    ]
    for idx, p in enumerate(plist, start=1):
        nm_iso = _ef_rtl_name(p.get("name") or host_name, limit=18)
        crown = "  👑" if idx == 1 else ""
        lines.append(f"\u200f{idx}. {nm_iso}{crown}")

    suf = f"0:{int(host_db_id or 0)}" if gid == "0" else str(gid)
    kb = InlineKeyboardMarkup([
        [
            styled_button("✋ ورود به بازی", callback_data=f"gm:ef:j:{suf}", style="primary"),
            styled_button("🚪 خروج", callback_data=f"gm:ef:lv:{suf}"),
        ],
        [
            styled_button(f"⏱ زمان: {int(timer_seconds)}ث", callback_data=f"gm:ef:tm:{suf}"),
            styled_button(f"🔁 دورها: {int(total_rounds)}", callback_data=f"gm:ef:rd:{suf}"),
        ],
        [
            styled_button("▶️ شروع بازی", callback_data=f"gm:ef:st:{suf}", style="success"),
            styled_button("❌ لغو بازی", callback_data=f"gm:ef:x:{suf}", style="danger"),
        ],
    ])
    return "\n".join(lines), kb


def render_ef_playing_card(
    g: EsmFamilGame,
    bot_username: str = "selfer_pro_bot",
) -> tuple[str, InlineKeyboardMarkup]:
    rem = max(0, int(round(g.round_deadline - time.monotonic())))
    uname = (bot_username or "selfer_pro_bot").strip().lstrip("@") or "selfer_pro_bot"
    if g.stop_triggered_by is not None:
        fin_nm = _ef_rtl_name(g.get_player_name(g.stop_triggered_by), limit=18)
        status_line = f"\u200f🚨 {fin_nm} تمام کرد! <b>15 ثانیه فرصت آخر...</b>"
    else:
        status_line = f"⏱ مهلت پاسخ: <b>{rem} ثانیه</b>"

    lines = [
        f"📝 <b>اسم فامیل</b>  •  دور {g.current_round} از {g.total_rounds}",
        "",
        f"<blockquote>🔤 حرف این دور: <b>«{html.escape(g.current_letter)}»</b>",
        f"{status_line}</blockquote>",
        "",
        "👥 <b>وضعیت بازیکنان:</b>",
    ]
    total_cats = len(ESM_FAMIL_CATEGORIES)
    for p in g.players:
        uid = int(p["id"])
        nm_iso = _ef_rtl_name(p.get("name"), limit=18)
        if g.answered_count(uid) >= total_cats:
            lines.append(f"\u200f✅ <b>{nm_iso}</b> — آماده")
        else:
            lines.append(f"\u200f✍️ <b>{nm_iso}</b> — در حال نوشتن...")

    kb = InlineKeyboardMarkup([
        [
            styled_button(
                "✍️ ورود کلمات در پی‌وی ربات",
                url=f"https://t.me/{uname}?start=ef_{g.game_id}",
                style="primary",
            )
        ],
        [
            styled_button("🔄 بروزرسانی وضعیت", callback_data=f"gm:ef:rf:{g.game_id}"),
            styled_button("❌ لغو بازی", callback_data=f"gm:ef:x:{g.game_id}", style="danger"),
        ],
    ])
    return "\n".join(lines), kb


def _build_ef_round_results_text(g: EsmFamilGame, *, word_limit: int = 22) -> str:
    ranked = _ef_sorted_players(g)
    medals = ("🥇", "🥈", "🥉")
    lines = [
        f"📝 <b>نتایج دور {g.current_round} از {g.total_rounds}</b>  •  حرف «<b>{html.escape(g.current_letter)}</b>»",
        "",
        "🏆 <b>جدول امتیازات</b>",
    ]
    for idx, p in enumerate(ranked):
        uid = int(p["id"])
        nm_iso = _ef_rtl_name(p.get("name"), limit=18)
        medal = medals[idx] if idx < 3 else "▫️"
        r_pts = g.round_scores.get(uid, 0)
        t_pts = g.total_scores.get(uid, 0)
        if _ef_has_any_word(g, uid):
            lines.append(f"\u200f{medal} <b>{nm_iso}</b> — {t_pts} امتیاز (این دور: {r_pts})")
        else:
            lines.append(f"\u200f{medal} <b>{nm_iso}</b> — {t_pts} امتیاز (بدون پاسخ)")

    lines.append("")
    if g.results_view_mode == "column":
        lines.append("📋 <b>مقایسه ستونی</b> (برای باز کردن هر ستون لمس کن):")
        lines.extend(_ef_column_cards_blocks(g, ranked, word_limit=word_limit))
    else:
        lines.append("📋 <b>برگه‌های این دور</b> (برای باز کردن هر برگه لمس کن):")
        lines.extend(_ef_player_cards_blocks(g, ranked, word_limit=word_limit, show_round_pts=True))
    return "\n".join(lines)


def render_ef_round_results_card(g: EsmFamilGame) -> tuple[str, InlineKeyboardMarkup]:
    g.recalculate_round_scores()
    text = _build_ef_round_results_text(g, word_limit=22)
    if len(text) > 3900:
        text = _build_ef_round_results_text(g, word_limit=14)
    if len(text) > 3900:
        text = _build_ef_round_results_text(g, word_limit=8)

    toggle_lbl = "🔀 نمای ستونی" if g.results_view_mode == "player" else "🔀 نمای نفری"
    rows: list[list] = [
        [
            styled_button("🔍 بازبینی و اعتراض", callback_data=f"gm:ef:rev:{g.game_id}", style="primary"),
            styled_button(toggle_lbl, callback_data=f"gm:ef:vm:{g.game_id}"),
        ]
    ]
    if g.current_round < g.total_rounds:
        rows.append([
            styled_button(
                f"➡️ راند بعدی ({g.current_round + 1}/{g.total_rounds})",
                callback_data=f"gm:ef:nx:{g.game_id}",
                style="success",
            )
        ])
    else:
        rows.append([
            styled_button("🏁 پایان و ثبت امتیاز", callback_data=f"gm:ef:fin:{g.game_id}", style="success")
        ])
    return text, InlineKeyboardMarkup(rows)


def render_ef_review_card(g: EsmFamilGame) -> tuple[str, InlineKeyboardMarkup]:
    g.recalculate_round_scores()
    cat_idx = max(0, min(len(ESM_FAMIL_CATEGORIES) - 1, int(g.review_active_cat)))
    ckey, cat_name = ESM_FAMIL_CATEGORIES[cat_idx]
    icon = ESM_FAMIL_CATEGORY_ICONS.get(ckey, "📋")
    thr = g.rejection_threshold()

    lines = [
        f"🔍 <b>بازبینی ستون «{icon} {html.escape(cat_name)}»</b>  •  حرف «<b>{html.escape(g.current_letter)}</b>»",
        f"⚖️ حد نصاب رد کلمه: <b>{thr} رای</b>",
        "",
    ]
    box_lines: list[str] = []
    vote_buttons: list = []
    for slot_idx, p in enumerate(g.players):
        uid = int(p["id"])
        raw_word = _ef_sub_word(g, uid, cat_idx)
        if not raw_word:
            continue
        nm_iso = _ef_rtl_name(p.get("name"), limit=16)
        voters = g.dispute_votes.get((cat_idx, slot_idx), set())
        rejected = g.is_player_word_rejected(uid, cat_idx)
        w_esc = html.escape(raw_word)
        if rejected:
            box_lines.append(f"\u200f<s>{w_esc}</s>  ({nm_iso}) — 🚫 رد شد (0 امتیاز)")
        else:
            box_lines.append(f"\u200f<b>{w_esc}</b>  ({nm_iso}) — ⏳ رأی رد: {len(voters)}/{thr}")
        lbl = f"{'✅' if rejected else '🚫'} {sanitize_plain_name(p.get('name') or 'بازیکن', max_len=10)}: {raw_word[:12]} ({len(voters)}/{thr})"
        vote_buttons.append(
            styled_button(lbl[:40], callback_data=f"gm:ef:rv:{g.game_id}:{cat_idx}:{slot_idx}")
        )

    if box_lines:
        lines.append("<blockquote>" + "\n".join(box_lines) + "</blockquote>")
    else:
        lines.append("<blockquote>کلمه‌ی معتبری در این ستون ثبت نشده است.</blockquote>")

    rows: list[list] = []
    tab_row_1 = [
        styled_button(
            f"• {ESM_FAMIL_CATEGORIES[i][1]} •" if i == cat_idx else ESM_FAMIL_CATEGORIES[i][1],
            callback_data=f"gm:ef:rc:{g.game_id}:{i}",
            style="primary" if i == cat_idx else None,
        )
        for i in range(3)
    ]
    tab_row_2 = [
        styled_button(
            f"• {ESM_FAMIL_CATEGORIES[i][1]} •" if i == cat_idx else ESM_FAMIL_CATEGORIES[i][1],
            callback_data=f"gm:ef:rc:{g.game_id}:{i}",
            style="primary" if i == cat_idx else None,
        )
        for i in range(3, 6)
    ]
    rows.extend([tab_row_1, tab_row_2])
    for i in range(0, len(vote_buttons), 2):
        rows.append(vote_buttons[i:i + 2])
    rows.append([styled_button("✅ بازگشت به نتایج دور", callback_data=f"gm:ef:rdn:{g.game_id}", style="success")])
    return "\n".join(lines)[:3950], InlineKeyboardMarkup(rows)


def render_ef_finished_card(
    g: EsmFamilGame,
    reward_notes: list[str] | None = None,
) -> tuple[str, InlineKeyboardMarkup | None]:
    ranked_tuples = g.finalize_match()
    ranked_players = _ef_sorted_players(g)
    medals = ("🥇", "🥈", "🥉")
    hdr_lines = [
        "🏆 <b>پایان بازی اسم فامیل</b>",
        f"🔁 {g.total_rounds} دور تکمیل شد  •  حرف آخر «<b>{html.escape(g.current_letter)}</b>»",
        "",
    ]
    for idx, (_uid, name, score) in enumerate(ranked_tuples):
        badge = medals[idx] if idx < 3 else "▫️"
        hdr_lines.append(f"\u200f{badge} <b>{_ef_rtl_name(name, limit=18)}</b> — {score} امتیاز")
    if reward_notes:
        hdr_lines.append("\n🪙 <b>پاداش وفاداری:</b>")
        for note in reward_notes:
            hdr_lines.append(f"\u200f• {note}")

    base_text = "\n".join(hdr_lines)
    if any(_ef_has_any_word(g, int(p["id"])) for p in ranked_players):
        for wlim in (18, 12, 8):
            card_blocks = _ef_player_cards_blocks(
                g, ranked_players, word_limit=wlim, show_round_pts=True
            )
            full_text = (
                base_text
                + "\n\n📋 <b>برگه‌های دور آخر</b> (برای باز کردن لمس کن):\n"
                + "\n".join(card_blocks)
            )
            if len(full_text) <= 3900:
                return full_text, None
    return base_text[:3900], None


def render_ef_card(
    g: EsmFamilGame,
    *,
    bot_username: str = "selfer_pro_bot",
    reward_notes: list[str] | None = None,
) -> tuple[str, InlineKeyboardMarkup | None]:
    if g.status == "lobby":
        return render_ef_lobby_card(
            g.game_id,
            host_db_id=g.host_db_id,
            host_name=g.host_name,
            host_gender=g.host_gender,
            players=g.players,
            timer_seconds=g.timer_seconds,
            total_rounds=g.total_rounds,
        )
    if g.status == "playing":
        return render_ef_playing_card(g, bot_username=bot_username)
    if g.status == "review":
        return render_ef_review_card(g)
    if g.status == "round_results":
        return render_ef_round_results_card(g)
    if g.status == "finished":
        return render_ef_finished_card(g, reward_notes=reward_notes)
    return "❌ این بازی اسم فامیل لغو شده است.", None


async def _safe_edit_ef_card(
    bot,
    g: EsmFamilGame,
    text: str,
    reply_markup: InlineKeyboardMarkup | None,
) -> None:
    if bot is None:
        return
    try:
        if g.inline_message_id:
            await bot.edit_message_text(
                inline_message_id=g.inline_message_id,
                text=text,
                reply_markup=reply_markup,
                parse_mode="HTML",
                link_preview_options=_NO_PREVIEW,
            )
        elif g.chat_id is not None and g.message_id is not None:
            await bot.edit_message_text(
                chat_id=g.chat_id,
                message_id=g.message_id,
                text=text,
                reply_markup=reply_markup,
                parse_mode="HTML",
                link_preview_options=_NO_PREVIEW,
            )
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            logger.debug(f"ef card edit skipped: {exc}")
    except Exception as exc:
        logger.debug(f"ef card edit error: {exc}")


async def _settle_ef_rewards(g: EsmFamilGame) -> list[str]:
    if g.settled:
        return []
    ranked = g.finalize_match()
    g.settled = True
    max_score = max((score for _, _, score in ranked), default=0)
    if max_score <= 0:
        return ["💤 به دلیل ثبت نشدن امتیاز، سکه‌ای واریز نشد."]

    notes: list[str] = []
    winners = {uid for uid, _, score in ranked if score == max_score}
    all_pids = g.player_ids()
    host_uid = int(g.host_id)
    for uid, name, _score in ranked:
        won = uid in winners
        is_host = uid == host_uid
        pts = (
            (loyalty.GAME_REWARD_COMPETITIVE_WIN if won else 0)
            + (loyalty.GAME_REWARD_HOST_COMPLETION if is_host else 0)
        )
        opp_key = "|".join(str(pid) for pid in sorted(all_pids) if pid != uid) or None
        res = await loyalty.grant_game_reward(
            uid,
            pts,
            game_type="esm_famil",
            won=bool(won),
            is_host=is_host,
            is_win=bool(won),
            host_bonus_portion=loyalty.GAME_REWARD_HOST_COMPLETION if is_host else 0,
            opponent_key=opp_key,
        )
        tag = "برد + میزبانی" if (won and is_host) else ("برد" if won else ("میزبانی" if is_host else "مشارکت"))
        line = _format_reward_entry(name, res, requested_pts=pts, reason_tag=tag)
        if line:
            notes.append(line)
    return notes


async def _ef_timer_loop(bot, g: EsmFamilGame) -> None:
    round_num = int(g.current_round)
    try:
        while True:
            rem = g.round_deadline - time.monotonic()
            if rem <= 0:
                break
            await asyncio.sleep(rem)

        async with g.lock:
            if g.status != "playing" or int(g.current_round) != round_num:
                return
            if time.monotonic() < g.round_deadline - 0.05:
                return
            g.end_round_to_results()
            t_txt, t_kb = render_ef_round_results_card(g)
        await _safe_edit_ef_card(bot, g, t_txt, t_kb)
    except asyncio.CancelledError:
        return
    except Exception as exc:
        logger.debug(f"ef timer loop error: {exc}")


def _build_ef_pv_prompt(g: EsmFamilGame, cat_idx: int) -> tuple[str, InlineKeyboardMarkup]:
    ckey, cat_name = ESM_FAMIL_CATEGORIES[cat_idx]
    icon = ESM_FAMIL_CATEGORY_ICONS.get(ckey, "📋")
    letter_esc = html.escape(g.current_letter)
    progress_bar = "🟩" * cat_idx + "⬜" * (len(ESM_FAMIL_CATEGORIES) - cat_idx)
    text = (
        f"📝 <b>اسم فامیل</b>  •  دور {g.current_round} از {g.total_rounds}\n"
        f"ستون {cat_idx + 1} از 6:  {progress_bar}\n"
        f"<blockquote>{icon} <b>{html.escape(cat_name)}</b>  •  حرف «<b>{letter_esc}</b>»</blockquote>\n"
        "کلمه‌ات را بفرست (یا این ستون را رد کن):"
    )
    kb = InlineKeyboardMarkup([
        [styled_button("⏭ رد کردن این ستون", callback_data=f"gm:ef:sk:{g.game_id}:{g.current_round}:{cat_idx}")]
    ])
    return text, kb


def _build_ef_pv_summary_box(g: EsmFamilGame, tg_uid: int) -> str:
    rows: list[str] = []
    for idx, (ckey, clabel) in enumerate(ESM_FAMIL_CATEGORIES):
        icon = ESM_FAMIL_CATEGORY_ICONS.get(ckey, "📋")
        w = _ef_sub_word(g, tg_uid, idx)
        cell = html.escape(w) if w else "—"
        rows.append(f"\u200f{icon} {html.escape(clabel)}: {cell}")
    return "<blockquote>" + "\n".join(rows) + "</blockquote>"


async def _after_ef_step(
    bot,
    g: EsmFamilGame,
    tg_uid: int,
    next_idx: int | None,
    *,
    pv_chat_id: int,
    context: ContextTypes.DEFAULT_TYPE | None = None,
    bot_username: str = "selfer_pro_bot",
    reply_msg=None,
) -> None:
    if next_idx is not None:
        p_txt, p_kb = _build_ef_pv_prompt(g, next_idx)
        if reply_msg is not None:
            await reply_msg.reply_text(p_txt, reply_markup=p_kb, parse_mode="HTML")
        elif bot is not None:
            await bot.send_message(chat_id=pv_chat_id, text=p_txt, reply_markup=p_kb, parse_mode="HTML")
        return

    if context and getattr(context, "user_data", None) is not None:
        context.user_data.pop("ef_input", None)

    summary_box = _build_ef_pv_summary_box(g, tg_uid)
    if g.is_all_finished():
        g.end_round_to_results()
        r_txt, r_kb = render_ef_round_results_card(g)
        await _safe_edit_ef_card(bot, g, r_txt, r_kb)
        done_txt = (
            "🎉 <b>تمام 6 ستون تکمیل شد!</b> همه بازیکنان تمام کردند و نتیجه در گروه نمایش داده شد.\n\n"
            + summary_box
        )
        if reply_msg is not None:
            await reply_msg.reply_text(done_txt, parse_mode="HTML")
        elif bot is not None:
            await bot.send_message(chat_id=pv_chat_id, text=done_txt, parse_mode="HTML")
        return

    triggered, rem = g.apply_first_finisher_grace(tg_uid)
    if triggered and bot is not None:
        g.cancel_timer()
        try:
            g.timer_task = asyncio.create_task(_ef_timer_loop(bot, g))
        except RuntimeError:
            pass

    p_card, p_kb = render_ef_playing_card(g, bot_username=bot_username)
    await _safe_edit_ef_card(bot, g, p_card, p_kb)

    done_txt = (
        "✅ <b>تمام 6 ستون شما ثبت شد!</b> نتیجه در گروه ثبت گردید و به‌زودی دور تمام می‌شود.\n\n"
        + summary_box
    )
    if reply_msg is not None:
        await reply_msg.reply_text(done_txt, parse_mode="HTML")
    elif bot is not None:
        await bot.send_message(chat_id=pv_chat_id, text=done_txt, parse_mode="HTML")

    if triggered and bot is not None:
        fin_nm = _ef_rtl_name(g.get_player_name(tg_uid), limit=18)
        secs = max(1, int(round(rem)))
        alert_txt = (
            f"\u200f🚨 بازیکن {fin_nm} کلماتش را تمام کرد!\n"
            f"⏱ فقط <b>{secs} ثانیه</b> فرصت باقی‌مانده است."
        )
        for uid, cid in list(g.pv_chat_ids.items()):
            if int(uid) == int(tg_uid):
                continue
            if g.next_unanswered_index(int(uid)) is None:
                continue
            try:
                await bot.send_message(chat_id=int(cid), text=alert_txt, parse_mode="HTML")
            except Exception:
                pass


async def handle_esm_famil_deeplink(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    gid: str,
) -> None:
    """ورود بازیکن به پی‌وی ربات از طریق لینک `/start ef_<gid>` (باز برای همه بازیکنان حتی مهمان)."""
    msg = update.effective_message
    tg_user = update.effective_user
    chat = update.effective_chat
    if msg is None or tg_user is None or chat is None:
        return

    if context and getattr(context, "user_data", None) is not None:
        context.user_data.pop("ae_input", None)
        context.user_data.pop("bc_draft", None)
        context.user_data.pop("profile_input", None)

    g = get_game(str(gid or "").strip())
    if not isinstance(g, EsmFamilGame):
        if context and getattr(context, "user_data", None) is not None:
            context.user_data.pop("ef_input", None)
        await msg.reply_text("⏳ این بازی پیدا نشد یا منقضی شده است.")
        return

    tg_uid = int(tg_user.id)
    actor_name = _actor_name(tg_user)
    async with g.lock:
        if g.status != "playing":
            if context and getattr(context, "user_data", None) is not None:
                context.user_data.pop("ef_input", None)
            await msg.reply_text("⏳ این دور بازی در حال حاضر فعال نیست.")
            return
        if not g.has_player(tg_uid):
            await msg.reply_text("⛔ شما در لیست بازیکنان این بازی حضور ندارید.")
            return
        g.pv_chat_ids[tg_uid] = int(chat.id)
        g.update_player_name(tg_uid, actor_name)
        idx = g.next_unanswered_index(tg_uid)
        if idx is None:
            if context and getattr(context, "user_data", None) is not None:
                context.user_data.pop("ef_input", None)
            await msg.reply_text("✅ شما تمام ۶ دسته این دور را ثبت کرده‌اید! منتظر پایان دور در گروه بمانید.")
            return
        if context and getattr(context, "user_data", None) is not None:
            context.user_data["ef_input"] = {"gid": g.game_id, "round": int(g.current_round)}
        p_txt, p_kb = _build_ef_pv_prompt(g, idx)
        await msg.reply_text(p_txt, reply_markup=p_kb, parse_mode="HTML")


async def handle_esm_famil_text_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> bool:
    """دریافت تک‌کلمه مرحله‌ای در پی‌وی ربات برای اسم فامیل (بدون بررسی اشتراک)."""
    if not context or getattr(context, "user_data", None) is None:
        return False
    state = context.user_data.get("ef_input")
    if not isinstance(state, dict):
        return False
    chat = update.effective_chat
    msg = update.effective_message
    tg_user = update.effective_user
    if chat is None or getattr(chat, "type", None) != "private" or msg is None or tg_user is None:
        return False

    gid = str(state.get("gid") or "")
    expected_round = int(state.get("round") or 0)
    g = get_game(gid)
    if not isinstance(g, EsmFamilGame):
        context.user_data.pop("ef_input", None)
        await msg.reply_text("⏳ مهلت این بازی اسم فامیل به پایان رسیده است.")
        return True

    tg_uid = int(tg_user.id)
    bot_username = _resolve_bot_username(context)
    async with g.lock:
        if g.status != "playing" or int(g.current_round) != expected_round or not g.has_player(tg_uid):
            context.user_data.pop("ef_input", None)
            await msg.reply_text("⏳ مهلت این دور به پایان رسیده است.")
            return True

        g.pv_chat_ids[tg_uid] = int(chat.id)
        idx = g.next_unanswered_index(tg_uid)
        if idx is None:
            context.user_data.pop("ef_input", None)
            await msg.reply_text("✅ شما تمام ۶ دسته این دور را تکمیل کرده‌اید.")
            return True

        raw_text = msg.text or ""
        ok, cleaned, err = validate_esm_word(raw_text, g.current_letter)
        if not ok:
            if err == "multiline":
                err_txt = "⚠️ ارسال چندخطی یا فله‌ای مجاز نیست؛ لطفاً هر دسته را در یک خط جداگانه بفرستید."
            elif err == "wrong_letter":
                err_txt = f"❌ کلمه باید با حرف «<b>{html.escape(g.current_letter)}</b>» شروع شود. دوباره بفرستید یا رد کنید:"
            elif err in ("invalid_chars", "too_short", "spam_repeat"):
                err_txt = "❌ لطفاً یک کلمه فارسی معتبر (حداقل ۲ حرف، بدون عدد و حروف انگلیسی) بفرستید:"
            else:
                err_txt = "❌ کلمه نامعتبر است؛ دوباره بفرستید یا از دکمه رد کردن استفاده کنید:"
            await msg.reply_text(err_txt, parse_mode="HTML")
            return True

        g.submit_word(tg_uid, idx, cleaned)
        next_idx = g.next_unanswered_index(tg_uid)
        await _after_ef_step(
            context.bot,
            g,
            tg_uid,
            next_idx,
            pv_chat_id=int(chat.id),
            context=context,
            bot_username=bot_username,
            reply_msg=msg,
        )
        return True


def _capture_ef_msg_coords(g: EsmFamilGame, query) -> None:
    imid = getattr(query, "inline_message_id", None)
    if imid:
        g.inline_message_id = str(imid)
    elif getattr(query, "message", None) is not None:
        g.chat_id = int(query.message.chat_id)
        g.message_id = int(query.message.message_id)


async def _handle_ef_callback(
    query,
    context: ContextTypes.DEFAULT_TYPE,
    parts: list[str],
    msg_key: str,
    actor_tg: int,
    actor_name: str,
) -> None:
    if len(parts) < 4:
        await query.answer("❌ دستور نامعتبر", show_alert=True)
        return
    act = parts[2]
    gid_token = parts[3]
    bot_username = _resolve_bot_username(context)

    if act == "sk" and len(parts) == 6:
        try:
            rnum = int(parts[4])
            cidx = int(parts[5])
        except ValueError:
            await query.answer("❌ شناسه نامعتبر", show_alert=True)
            return
        g = get_game(gid_token)
        if not isinstance(g, EsmFamilGame):
            if context and getattr(context, "user_data", None) is not None:
                context.user_data.pop("ef_input", None)
            await query.answer("⏳ این بازی منقضی شده است.", show_alert=False)
            return
        async with g.lock:
            ok, _reason = g.skip_category(actor_tg, rnum, cidx)
            if not ok:
                await query.answer("⏳ این مرحله قبلاً ثبت یا رد شده است.", show_alert=False)
                return
            _, cat_name = ESM_FAMIL_CATEGORIES[cidx]
            pv_cid = int(query.message.chat_id) if getattr(query, "message", None) else int(actor_tg)
            g.pv_chat_ids[actor_tg] = pv_cid
            await query.answer(f"⏭ دسته {cat_name} رد شد.")
            await _safe_edit(query, f"⏭ دسته «<b>{html.escape(cat_name)}</b>» رد شد.", None)
            next_idx = g.next_unanswered_index(actor_tg)
            await _after_ef_step(
                context.bot,
                g,
                actor_tg,
                next_idx,
                pv_chat_id=pv_cid,
                context=context,
                bot_username=bot_username,
            )
        return

    # اقدامات لابی (با پشتیبانی ایجاد تنبل روی gid == "0")
    if act in ("j", "lv", "tm", "rd", "st", "x"):
        g: EsmFamilGame | None = None
        is_lazy_token = (gid_token == "0" and len(parts) == 5)
        if is_lazy_token:
            try:
                host_db_id = int(parts[4])
            except ValueError:
                await query.answer("❌ شناسه نامعتبر", show_alert=True)
                return
            if is_msg_cancelled(msg_key):
                await query.answer("⏳ این بازی قبلاً لغو شده است.", show_alert=True)
                return
            async with get_creation_lock(msg_key):
                existing = get_game_by_msg_key(msg_key)
                if isinstance(existing, EsmFamilGame):
                    g = existing
                else:
                    if act == "lv":
                        await query.answer("شما در این بازی حضور ندارید.", show_alert=False)
                        return
                    if act in ("tm", "rd", "st", "x"):
                        if not await _is_host_uid_actor(host_db_id, actor_tg):
                            await query.answer("⛔ فقط سازنده بازی دسترسی دارد.", show_alert=True)
                            return
                        if act == "x":
                            mark_msg_cancelled(msg_key)
                            await query.answer("بازی لغو شد.")
                            await _safe_edit(query, "❌ بازی اسم فامیل توسط سازنده لغو شد.", None)
                            return
                        if act == "st":
                            await query.answer("👥 حداقل ۲ بازیکن برای شروع لازم است.", show_alert=True)
                            return
                    created, err = await _get_or_create_lobby_unlocked(
                        "ef",
                        host_db_id,
                        msg_key,
                        fallback_tg_id=actor_tg,
                        fallback_name=actor_name,
                    )
                    if err or not isinstance(created, EsmFamilGame):
                        await query.answer(err or "⛔ امکان ساخت لابی وجود ندارد.", show_alert=True)
                        return
                    g = created
        else:
            loaded = get_game(gid_token)
            if not isinstance(loaded, EsmFamilGame):
                await query.answer("⏳ این بازی منقضی شده است.", show_alert=True)
                return
            g = loaded

        async with g.lock:
            _capture_ef_msg_coords(g, query)
            if act == "j":
                g.update_player_name(actor_tg, actor_name)
                ok, reason = g.add_player(actor_tg, actor_name)
                if reason == "already_in":
                    await query.answer("شما از قبل در این لابی هستید.")
                    if is_lazy_token:
                        t_txt, t_kb = render_ef_card(g, bot_username=bot_username)
                        await _safe_edit(query, t_txt, t_kb)
                    return
                if not ok:
                    msg = "⛔ ظرفیت لابی تکمیل است (حداکثر ۶ نفر)." if reason == "full" else "⛔ بازی در حال اجراست."
                    await query.answer(msg, show_alert=True)
                    return
                await query.answer("✋ به بازی پیوستید!")
                t_txt, t_kb = render_ef_card(g, bot_username=bot_username)
                await _safe_edit(query, t_txt, t_kb)
                return

            if act == "lv":
                ok, reason = g.remove_player(actor_tg)
                if not ok:
                    await query.answer("شما در این بازی حضور ندارید.", show_alert=False)
                    return
                if reason == "empty":
                    mark_msg_cancelled(msg_key)
                    await query.answer("لابی خالی شد و بازی لغو گردید.")
                    await _safe_edit(query, "❌ تمام بازیکنان لابی را ترک کردند و بازی لغو شد.", None)
                    return
                msg = "🚪 خارج شدید و میزبانی منتقل شد." if reason == "host_transferred" else "🚪 از لابی خارج شدید."
                await query.answer(msg)
                t_txt, t_kb = render_ef_card(g, bot_username=bot_username)
                await _safe_edit(query, t_txt, t_kb)
                return

            if actor_tg != int(g.host_id):
                await query.answer("⛔ فقط سازنده بازی دسترسی دارد.", show_alert=True)
                return

            if act == "tm":
                if g.status != "lobby":
                    await query.answer("تغییر زمان فقط در لابی ممکن است.", show_alert=True)
                    return
                sec = g.cycle_timer()
                await query.answer(f"⏱ زمان هر دور: {sec} ثانیه")
                t_txt, t_kb = render_ef_card(g, bot_username=bot_username)
                await _safe_edit(query, t_txt, t_kb)
                return

            if act == "rd":
                if g.status != "lobby":
                    await query.answer("تغییر تعداد دور فقط در لابی ممکن است.", show_alert=True)
                    return
                rds = g.cycle_rounds()
                await query.answer(f"🔁 تعداد دورها: {rds}")
                t_txt, t_kb = render_ef_card(g, bot_username=bot_username)
                await _safe_edit(query, t_txt, t_kb)
                return

            if act == "st":
                if g.status != "lobby":
                    await query.answer("بازی قبلاً شروع شده است.", show_alert=True)
                    return
                if len(g.players) < ESM_FAMIL_MIN_PLAYERS:
                    await query.answer("👥 حداقل ۲ بازیکن برای شروع لازم است.", show_alert=True)
                    return
                g.start_new_round()
                try:
                    g.timer_task = asyncio.create_task(_ef_timer_loop(context.bot, g))
                except RuntimeError:
                    pass
                await query.answer("🚀 بازی شروع شد!")
                t_txt, t_kb = render_ef_card(g, bot_username=bot_username)
                await _safe_edit(query, t_txt, t_kb)
                return

            if act == "x":
                g.status = "cancelled"
                g.cancel_timer()
                mark_msg_cancelled(msg_key)
                await query.answer("بازی لغو شد.")
                await _safe_edit(query, "❌ بازی اسم فامیل توسط سازنده لغو شد.", None)
                return

    g = get_game(gid_token)
    if not isinstance(g, EsmFamilGame):
        await query.answer("⏳ این بازی منقضی شده است.", show_alert=True)
        return

    async with g.lock:
        _capture_ef_msg_coords(g, query)
        if act == "rf":
            if g.status == "playing" and time.monotonic() >= g.round_deadline:
                g.end_round_to_results()
            g.touch()
            await query.answer("🔄 وضعیت بروزرسانی شد.")
            t_txt, t_kb = render_ef_card(g, bot_username=bot_username)
            await _safe_edit(query, t_txt, t_kb)
            return

        if not g.has_player(actor_tg):
            await query.answer("⛔ شما در این بازی حضور ندارید.", show_alert=True)
            return

        if act == "vm":
            if g.status != "round_results":
                await query.answer("این صفحه دیگر فعال نیست.", show_alert=False)
                return
            g.results_view_mode = "column" if g.results_view_mode == "player" else "player"
            g.touch()
            await query.answer()
            t_txt, t_kb = render_ef_round_results_card(g)
            await _safe_edit(query, t_txt, t_kb)
            return

        if act == "rev":
            if g.status not in ("round_results", "review"):
                await query.answer("بازبینی فقط در صفحه نتایج دور ممکن است.", show_alert=True)
                return
            g.status = "review"
            g.review_opened_by = actor_tg
            g.review_active_cat = 0
            g.touch()
            await query.answer("🔍 حالت بازبینی و اعتراض باز شد.")
            t_txt, t_kb = render_ef_review_card(g)
            await _safe_edit(query, t_txt, t_kb)
            return

        if act == "rc" and len(parts) == 5:
            if g.status != "review":
                await query.answer("حالت بازبینی فعال نیست.", show_alert=True)
                return
            try:
                cidx = int(parts[4])
            except ValueError:
                await query.answer("❌ نامعتبر", show_alert=True)
                return
            g.review_active_cat = max(0, min(len(ESM_FAMIL_CATEGORIES) - 1, cidx))
            g.touch()
            await query.answer()
            t_txt, t_kb = render_ef_review_card(g)
            await _safe_edit(query, t_txt, t_kb)
            return

        if act == "rv" and len(parts) == 6:
            try:
                cidx = int(parts[4])
                sidx = int(parts[5])
            except ValueError:
                await query.answer("❌ نامعتبر", show_alert=True)
                return
            ok, now_voted, _reason = g.toggle_dispute_vote(actor_tg, cidx, sidx)
            if not ok:
                await query.answer("⛔ ثبت رای روی این مورد ممکن نیست.", show_alert=True)
                return
            await query.answer("🚫 رای اعتراض ثبت شد." if now_voted else "👍 رای اعتراض برداشته شد.")
            t_txt, t_kb = render_ef_review_card(g)
            await _safe_edit(query, t_txt, t_kb)
            return

        if act == "rdn":
            if g.status not in ("review", "round_results"):
                await query.answer("این دور هنوز به مرحله نتایج نرسیده است.", show_alert=True)
                return
            g.status = "round_results"
            g.recalculate_round_scores()
            g.touch()
            await query.answer("✅ بازگشت به نتایج دور.")
            t_txt, t_kb = render_ef_round_results_card(g)
            await _safe_edit(query, t_txt, t_kb)
            return

        if act == "nx":
            if actor_tg != int(g.host_id):
                await query.answer("⛔ فقط سازنده بازی می‌تواند دور بعد را شروع کند.", show_alert=True)
                return
            if g.status not in ("round_results", "review") or g.current_round >= g.total_rounds:
                await query.answer("دور بعدی وجود ندارد.", show_alert=True)
                return
            g.advance_to_next_round()
            try:
                g.timer_task = asyncio.create_task(_ef_timer_loop(context.bot, g))
            except RuntimeError:
                pass
            await query.answer(f"➡️ دور {g.current_round} شروع شد!")
            t_txt, t_kb = render_ef_playing_card(g, bot_username=bot_username)
            await _safe_edit(query, t_txt, t_kb)
            return

        if act == "fin":
            if actor_tg != int(g.host_id):
                await query.answer("⛔ فقط سازنده بازی می‌تواند نتیجه نهایی را ثبت کند.", show_alert=True)
                return
            if g.status not in ("round_results", "review") or g.settled:
                await query.answer("نتیجه نهایی قبلاً ثبت شده یا هنوز آماده نیست.", show_alert=True)
                return
            notes = await _settle_ef_rewards(g)
            t_txt, t_kb = render_ef_finished_card(g, reward_notes=notes)
            await query.answer("🏁 نتیجه نهایی ثبت شد!")
            await _safe_edit(query, t_txt, t_kb)
            return

    await query.answer("❌ دستور نامعتبر", show_alert=True)


def _map_pve_start_error(err: str, policy: BetTierPolicy) -> str:
    """تبدیل کد خطای شروع شرط PvE به متن کوتاه ساده فارسی (<= ۲۰۰ کاراکتر، بدون HTML)."""
    mapping = {
        "insufficient_balance": "❌ موجودی سکه کافی نیست.",
        "daily_cap_reached": f"🛑 سقف سود روزانه این سطح ({policy.daily_net_profit_cap:,} سکه) تکمیل شده است.",
        "active_pve_exists": "⏳ یک بازی شرطی فعال دیگر داری؛ اول همان را تمام کن.",
        "duplicate_session": "⏳ این درخواست قبلاً ثبت شده است؛ یک کارت جدید باز کن.",
        "stake_out_of_range": f"🔒 سقف شرط مجاز سطح شما {policy.min_bet:,} تا {policy.max_bet:,} سکه است.",
        "user_banned": "⛔ حساب کاربری شما مسدود است.",
        "user_not_found": "⚠️ ابتدا ربات را با /start راه‌اندازی کنید.",
    }
    return mapping.get(err, "❌ امکان شروع بازی شرطی وجود ندارد.")[:200]


async def _expire_ghost_mines(query, g: MinesGame) -> None:
    g.finished = True
    g.settled = True
    unregister_game(g)
    await query.answer("⏳ مهلت این دست شرطی به پایان رسیده است.", show_alert=True)
    await _safe_edit(query, "⏳ مهلت این دست مین‌روب به پایان رسیده است.", None)


async def _apply_mines_open_result(
    query,
    g: MinesGame,
    actor_tg: int,
    ok: bool,
    kind: str,
    msg: str,
) -> None:
    if not ok:
        await query.answer(msg, show_alert=True)
        return
    final_bal = None
    alert_flag = kind in ("boom", "auto_win")
    if not g.is_free_play:
        cap = int(g.max_payout_cap) if g.max_payout_cap is not None else int(get_tier_economy(6).bet_max_payout)
        dk = tehran_day_key()
        if (
            kind == "safe"
            and g.max_payout_cap is not None
            and g.current_payout >= int(g.max_payout_cap)
        ):
            g.cashed_out = True
            g.finished = True
            g.settled = True
            g.payout_amount = int(g.max_payout_cap)
            if g.escrow_session_id is not None:
                res = await db.settle_pve_session(g.escrow_session_id, g.payout_amount, cap, dk)
            else:
                res = await loyalty.settle_mines_cashout(
                    actor_tg, g.payout_amount, bet=g.bet_amount, is_win=True
                )
            if g.escrow_session_id is not None and not res.get("ok"):
                await _expire_ghost_mines(query, g)
                return
            final_bal = int(res.get("balance") or 0)
            msg = f"🏆 سقف برد این سطح تکمیل شد و جایزه واریز شد! (+{g.payout_amount:,} سکه)"
            alert_flag = True
        elif kind == "auto_win":
            if g.escrow_session_id is not None:
                res = await db.settle_pve_session(g.escrow_session_id, g.payout_amount, cap, dk)
            else:
                res = await loyalty.settle_mines_cashout(
                    actor_tg, g.payout_amount, bet=g.bet_amount, is_win=True
                )
            if g.escrow_session_id is not None and not res.get("ok"):
                await _expire_ghost_mines(query, g)
                return
            final_bal = int(res.get("balance") or 0)
        elif kind == "boom":
            if g.escrow_session_id is not None:
                res = await db.settle_pve_session(g.escrow_session_id, 0, cap, dk)
                if not res.get("ok"):
                    await _expire_ghost_mines(query, g)
                    return
                final_bal = int(res.get("balance") or 0)
            else:
                await loyalty.record_mines_loss(actor_tg, g.bet_amount)
                u_now = await db.get_user(actor_tg)
                final_bal = int((u_now or {}).get("loyalty_points") or 0)
        elif kind == "safe" and g.escrow_session_id is not None:
            still_active = await db.touch_betting_session(g.escrow_session_id)
            if not still_active:
                await _expire_ghost_mines(query, g)
                return
    await query.answer(msg, show_alert=alert_flag)
    t_txt, t_kb = render_mines_board_card(g, final_balance=final_bal)
    await _safe_edit(query, t_txt, t_kb)


async def cb_inline_games(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """مسیریاب مرکزی کال‌بک‌های `gm:*` برای تمام ۵ بازی و هاب ربات."""
    query = update.callback_query
    if not query:
        return
    if context and getattr(context, "user_data", None) is not None:
        context.user_data.pop("ae_input", None)
        context.user_data.pop("bc_draft", None)

    data = query.data or ""
    parts = data.split(":")
    if len(parts) < 2:
        await query.answer("❌ دستور نامعتبر", show_alert=True)
        return

    from_user = query.from_user
    if not from_user or getattr(from_user, "is_bot", False):
        await query.answer("⛔ فقط بازیکنان انسانی مجازند.", show_alert=True)
        return

    actor_tg = int(from_user.id)
    actor_name = _actor_name(from_user)
    sub = parts[1]

    # ── 0) هاب بازی‌ها در پیوی ربات (`gm:hub`) ──
    if sub == "hub":
        user = await db.get_user(actor_tg)
        if user is not None and bool(user.get("is_banned")):
            await query.answer("⛔ حساب کاربری شما مسدود است.", show_alert=True)
            return
        if user:
            uid_h = int(user["id"])
            allowed = await entitlements.get_effective_features(uid_h)
            if await _can_play_games_for_actor(user, tg_id=actor_tg):
                allowed = set(allowed) | {"inline_games"}
            else:
                allowed = set(allowed) - {"inline_games"}
        else:
            allowed = {"inline_games"} if await entitlements.can_access_games_for_free(None) else frozenset()
        econ_snap = await get_economy_snapshot()
        view = build_games_hub_view(allowed, econ_snap=econ_snap)
        if view is None:
            await query.answer("⛔ بخش بازی‌ها در حال حاضر برای شما فعال نیست.", show_alert=True)
            return
        await query.answer()
        await _safe_edit(query, view[0], view[1])
        return

    # ── هاب ۲دسته‌ای اینلاین (`gm:hp:<action>:<host_id>`) ──
    if sub == "hp":
        if len(parts) != 4:
            await query.answer("❌ دستور نامعتبر", show_alert=True)
            return
        act_hp = parts[2]
        try:
            host_tg_id = int(parts[3])
        except ValueError:
            await query.answer("❌ شناسه نامعتبر", show_alert=True)
            return
        if actor_tg != host_tg_id:
            await query.answer("فقط ارسال‌کننده این منو می‌تواند بازی را انتخاب کند.", show_alert=True)
            return
        if act_hp == "x":
            await query.answer()
            await _safe_edit(query, "❌ منوی بازی بسته شد.", None)
            return

        user_hp = await db.get_user(actor_tg)
        if not await _can_play_games_for_actor(user_hp, tg_id=actor_tg):
            await query.answer("⛔ بخش بازی‌ها در حال حاضر برای شما فعال نیست.", show_alert=True)
            return

        econ_snap = await get_economy_snapshot()
        has_bet = (
            any(is_bet_game_enabled_in_snapshot(econ_snap, gt) for _c, gt, _l, _s in _BETTING_HUB_ITEMS)
            or is_bet_game_enabled_in_snapshot(econ_snap, "dice_slot")
        )

        if act_hp == "cls":
            await query.answer()
            t_cls, kb_cls = render_classic_games_hub_card(host_tg_id, show_betting_switch=has_bet)
            await _safe_edit(query, t_cls, kb_cls)
            return

        if act_hp == "bet":
            if not has_bet:
                await query.answer("بازی‌های شرطی موقتاً غیرفعال هستند.", show_alert=True)
                return
            await query.answer()
            t_bet, kb_bet = render_betting_games_hub_card(host_tg_id, econ_snap=econ_snap)
            await _safe_edit(query, t_bet, kb_bet)
            return

        if act_hp == "dc":
            if user_hp is None:
                await query.answer("⚠️ برای بازی شرطی با سکه ابتدا ربات را با /start راه‌اندازی کنید.", show_alert=True)
                return
            if not is_bet_game_enabled_in_snapshot(econ_snap, "dice_slot"):
                await query.answer(_BET_GAME_DISABLED_TOAST, show_alert=True)
                return
            from bot.dice_arcade_panel import render_dice_group_notice

            await query.answer()
            t_dc, kb_dc = render_dice_group_notice(
                host_tg_id,
                bot_username=_resolve_bot_username(context),
            )
            await _safe_edit(query, t_dc, kb_dc)
            return

        if act_hp not in _HUB_CLASSIC_CODES and act_hp not in _HUB_BET_CODE_TO_GT:
            await query.answer("❌ دستور نامعتبر", show_alert=True)
            return

        if act_hp in _HUB_BET_CODE_TO_GT or act_hp == "mnb":
            if user_hp is None:
                await query.answer("⚠️ برای بازی شرطی با سکه ابتدا ربات را با /start راه‌اندازی کنید.", show_alert=True)
                return
        if act_hp in _HUB_BET_CODE_TO_GT:
            gt_sel = _HUB_BET_CODE_TO_GT[act_hp]
            if not is_bet_game_enabled_in_snapshot(econ_snap, gt_sel):
                await query.answer(_BET_GAME_DISABLED_TOAST, show_alert=True)
                return

        bet_stat = (
            await db.get_user_daily_bet_stat(actor_tg, tehran_day_key())
            if (user_hp is not None and act_hp in _HUB_BET_CODE_TO_GT)
            else {}
        )
        live_rake_pct = int(econ_snap.get("pvp_rake_percent", PVP_RAKE_PERCENT))
        eff_uid = int(user_hp["id"]) if user_hp is not None else -abs(actor_tg)
        card_txt, card_kb = _build_initial_game_card(
            act_hp,
            eff_uid,
            actor_name or str((user_hp or {}).get("first_name") or "بازیکن"),
            int((user_hp or {}).get("loyalty_points") or 0),
            tg_id=actor_tg,
            tier_order=user_level_from_tier_slug((user_hp or {}).get("tier_slug")),
            host_gender=(user_hp or {}).get("gender"),
            actor=user_hp,
            daily_bet_net_profit=int(bet_stat.get("net_profit") or 0),
            bot_username=_resolve_bot_username(context),
            pvp_rake_percent=live_rake_pct,
            econ_snap=econ_snap,
        )
        await query.answer()
        await _safe_edit(query, card_txt, card_kb)
        return

    msg_key = _msg_key_for_query(query)
    if len(parts) < 3:
        await query.answer("❌ دستور نامعتبر", show_alert=True)
        return
    act = parts[2]

    # ── تنظیمات پیش‌لابی مشترک (`gm:<sp|td|c4|rp>:opt:<host_uid>`) ──
    if act == "opt" and sub in ("sp", "td", "c4", "rp") and len(parts) == 4:
        try:
            host_uid = int(parts[3])
        except ValueError:
            await query.answer("❌ شناسه نامعتبر", show_alert=True)
            return
        if is_msg_cancelled(msg_key):
            await query.answer("⏳ این بازی قبلاً لغو شده است.", show_alert=True)
            return
        async with get_creation_lock(msg_key):
            g, err = await _get_or_create_lobby_unlocked(
                sub,
                host_uid,
                msg_key,
                fallback_tg_id=actor_tg,
                fallback_name=actor_name,
            )
            if err or g is None:
                await query.answer(err or "⏳ این بازی فعال نیست.", show_alert=True)
                return
            async with g.lock:
                if actor_tg != g.host_tg_id:
                    await query.answer("⛔ فقط سازنده بازی می‌تواند تنظیمات را تغییر دهد.", show_alert=True)
                    return
                if getattr(g, "phase", None) != "lobby":
                    await query.answer("این بازی قبلاً شروع شده است.", show_alert=True)
                    return
                if sub == "sp":
                    ok, msg = g.toggle_spy_count(actor_tg)
                elif sub == "td":
                    ok, msg = g.cycle_prompt_mode(actor_tg)
                elif sub == "c4":
                    ok, msg = g.cycle_first_turn_mode(actor_tg)
                else:
                    ok, msg = g.cycle_target_wins(actor_tg)
                await query.answer(msg, show_alert=not ok)
                if ok:
                    t_txt, t_kb = _render_by_sub(sub, g)
                    await _safe_edit(query, t_txt, t_kb)
        return

    # ── Rematch مشترک (`gm:<sp|td|c4|rp>:rm:<gid>`) ──
    if act == "rm" and sub in ("sp", "td", "c4", "rp") and len(parts) == 4:
        await _handle_multiplayer_rematch(query, sub, parts[3], msg_key, actor_tg)
        return

    # ── ۱) جاسوس کیه؟ (`gm:sp:...`) ──
    if sub == "sp":
        if act in ("j", "s", "x") and len(parts) == 4:
            try:
                host_uid = int(parts[3])
            except ValueError:
                await query.answer("❌ شناسه نامعتبر", show_alert=True)
                return

            if act == "x":
                async with get_creation_lock(msg_key):
                    existing = get_game_by_msg_key(msg_key)
                    if existing is None:
                        if not await _is_host_uid_actor(host_uid, actor_tg):
                            await query.answer("⛔ فقط میزبان می‌تواند بازی را لغو کند.", show_alert=True)
                            return
                        mark_msg_cancelled(msg_key)
                        await query.answer("❌ بازی لغو شد")
                        await _safe_edit(query, "❌ بازی «جاسوس کیه؟» توسط میزبان لغو شد.", None)
                        return
                    async with existing.lock:
                        if actor_tg != existing.host_tg_id:
                            await query.answer("⛔ فقط میزبان می‌تواند بازی را لغو کند.", show_alert=True)
                            return
                        existing.cancelled = True
                        existing.finished = True
                        mark_msg_cancelled(msg_key)
                        await query.answer("❌ بازی لغو شد")
                        await _safe_edit(query, "❌ بازی «جاسوس کیه؟» توسط میزبان لغو شد.", None)
                        return

            g, err = await _ensure_lobby_game(
                "sp", host_uid, msg_key, fallback_tg_id=actor_tg, fallback_name=actor_name
            )
            if err or not isinstance(g, SpyfallGame):
                await query.answer(err or "⏳ این بازی دیگر فعال نیست.", show_alert=True)
                if "لغو" in (err or ""):
                    await _safe_edit(query, err, None)
                return

            if act == "j":
                p_gender = await db.get_user_gender(actor_tg)
                async with g.lock:
                    ok, msg = g.add_player(actor_tg, actor_name, gender=p_gender)
                    await query.answer(msg, show_alert=not ok)
                    if ok:
                        t_txt, t_kb = render_spyfall_card(g)
                        await _safe_edit(query, t_txt, t_kb)
            else:  # act == "s"
                async with g.lock:
                    if actor_tg != g.host_tg_id:
                        await query.answer("⛔ فقط میزبان می‌تواند بازی را شروع کند.", show_alert=True)
                        return
                    ok, msg = g.start_game()
                    await query.answer(
                        msg,
                        show_alert=(not ok or getattr(g, "spy_fallback_notice", False)),
                    )
                    if ok:
                        t_txt, t_kb = render_spyfall_card(g)
                        await _safe_edit(query, t_txt, t_kb)
            return

        if act in ("r", "vo", "vf", "v", "km", "kb", "kk") and len(parts) >= 4:
            gid = parts[3]
            g = get_game(gid)
            if not isinstance(g, SpyfallGame):
                await query.answer("⏳ مهلت این بازی به پایان رسیده است.", show_alert=True)
                if get_game_by_msg_key(msg_key) is None:
                    await _safe_edit(query, "⏳ مهلت این بازی به پایان رسیده است.", None)
                return
            async with g.lock:
                if act == "r":
                    _ok, secret_txt = g.get_secret_role_alert(actor_tg)
                    await query.answer(secret_txt[:190], show_alert=True)
                    return
                if act == "km":
                    if actor_tg != g.host_tg_id:
                        await query.answer("⛔ فقط سازنده بازی دسترسی دارد.", show_alert=True)
                        return
                    if g.finished:
                        await query.answer("این بازی به پایان رسیده است.", show_alert=True)
                        return
                    await query.answer()
                    k_txt, k_kb = render_kick_menu_card("sp", g)
                    await _safe_edit(query, k_txt, k_kb)
                    return
                if act == "kb":
                    if actor_tg != g.host_tg_id:
                        await query.answer("⛔ فقط سازنده بازی دسترسی دارد.", show_alert=True)
                        return
                    await query.answer()
                    t_txt, t_kb = render_spyfall_card(g)
                    await _safe_edit(query, t_txt, t_kb)
                    return
                if act == "kk" and len(parts) == 5:
                    try:
                        target_tg = int(parts[4])
                    except ValueError:
                        await query.answer("❌ شناسه نامعتبر", show_alert=True)
                        return
                    ok, msg, _ended, voting_done = g.kick_player(actor_tg, target_tg)
                    await query.answer(msg, show_alert=True)
                    if ok:
                        notes = await _settle_spyfall_rewards(g) if voting_done else None
                        t_txt, t_kb = render_spyfall_card(g, notes)
                        await _safe_edit(query, t_txt, t_kb)
                    return
                if act == "vo":
                    if actor_tg not in g.player_ids():
                        await query.answer("شما در این دست حضور ندارید.", show_alert=True)
                        return
                    ok, msg = g.open_voting()
                    await query.answer(msg, show_alert=not ok)
                    if ok:
                        t_txt, t_kb = render_spyfall_card(g)
                        await _safe_edit(query, t_txt, t_kb)
                    return
                if act == "vf":
                    if actor_tg != g.host_tg_id:
                        await query.answer("⛔ فقط میزبان می‌تواند رای‌گیری را ببندد.", show_alert=True)
                        return
                    ok, msg = g.finalize_voting(by_host=True)
                    await query.answer(msg, show_alert=not ok)
                    if ok:
                        notes = await _settle_spyfall_rewards(g)
                        t_txt, t_kb = render_spyfall_card(g, notes)
                        await _safe_edit(query, t_txt, t_kb)
                    return
                if act == "v" and len(parts) == 5:
                    try:
                        idx = int(parts[4])
                    except ValueError:
                        await query.answer("❌ نامعتبر", show_alert=True)
                        return
                    ok, msg, done = g.cast_vote(actor_tg, idx)
                    await query.answer(msg, show_alert=not ok)
                    if ok:
                        notes = await _settle_spyfall_rewards(g) if done else None
                        t_txt, t_kb = render_spyfall_card(g, notes)
                        await _safe_edit(query, t_txt, t_kb)
                    return

    # ── ۲) اسم فامیل (`gm:ef:...`) ──
    if sub == "ef":
        await _handle_ef_callback(query, context, parts, msg_key, actor_tg, actor_name)
        return

    # ── ۲) جرأت یا حقیقت (`gm:td:...`) ──
    if sub == "td":
        if act in ("j", "s", "x") and len(parts) == 4:
            try:
                host_uid = int(parts[3])
            except ValueError:
                await query.answer("❌ شناسه نامعتبر", show_alert=True)
                return

            if act == "x":
                async with get_creation_lock(msg_key):
                    existing = get_game_by_msg_key(msg_key)
                    if existing is None:
                        if not await _is_host_uid_actor(host_uid, actor_tg):
                            await query.answer("⛔ فقط میزبان می‌تواند بازی را لغو کند.", show_alert=True)
                            return
                        mark_msg_cancelled(msg_key)
                        await query.answer("❌ بازی لغو شد")
                        await _safe_edit(query, "❌ بازی «جرأت یا حقیقت» لغو شد.", None)
                        return
                    async with existing.lock:
                        if actor_tg != existing.host_tg_id:
                            await query.answer("⛔ فقط میزبان می‌تواند بازی را لغو کند.", show_alert=True)
                            return
                        existing.cancelled = True
                        existing.finished = True
                        mark_msg_cancelled(msg_key)
                        await query.answer("❌ بازی لغو شد")
                        await _safe_edit(query, "❌ بازی «جرأت یا حقیقت» لغو شد.", None)
                        return

            g, err = await _ensure_lobby_game(
                "td", host_uid, msg_key, fallback_tg_id=actor_tg, fallback_name=actor_name
            )
            if err or not isinstance(g, TodGame):
                await query.answer(err or "⏳ این بازی دیگر فعال نیست.", show_alert=True)
                return
            if act == "j":
                p_gender = await db.get_user_gender(actor_tg)
                async with g.lock:
                    ok, msg = g.add_player(actor_tg, actor_name, gender=p_gender)
                    await query.answer(msg, show_alert=not ok)
                    if ok:
                        t_txt, t_kb = render_tod_card(g)
                        await _safe_edit(query, t_txt, t_kb)
            else:
                async with g.lock:
                    if actor_tg != g.host_tg_id:
                        await query.answer("⛔ فقط میزبان می‌تواند بازی را شروع کند.", show_alert=True)
                        return
                    ok, msg = g.start_game()
                    await query.answer(msg, show_alert=not ok)
                    if ok:
                        t_txt, t_kb = render_tod_card(g)
                        await _safe_edit(query, t_txt, t_kb)
            return

        if act in ("t", "d", "n", "e", "sk", "rr", "km", "kb", "kk") and len(parts) >= 4:
            g = get_game(parts[3])
            if not isinstance(g, TodGame):
                await query.answer("⏳ مهلت این بازی به پایان رسیده است.", show_alert=True)
                await _safe_edit(query, "⏳ مهلت این بازی به پایان رسیده است.", None)
                return
            async with g.lock:
                if act == "km" and len(parts) == 4:
                    if actor_tg != g.host_tg_id:
                        await query.answer("⛔ فقط سازنده بازی دسترسی دارد.", show_alert=True)
                        return
                    if g.finished:
                        await query.answer("این بازی به پایان رسیده است.", show_alert=True)
                        return
                    await query.answer()
                    k_txt, k_kb = render_kick_menu_card("td", g)
                    await _safe_edit(query, k_txt, k_kb)
                    return
                if act == "kb" and len(parts) == 4:
                    if actor_tg != g.host_tg_id:
                        await query.answer("⛔ فقط سازنده بازی دسترسی دارد.", show_alert=True)
                        return
                    await query.answer()
                    t_txt, t_kb = render_tod_card(g)
                    await _safe_edit(query, t_txt, t_kb)
                    return
                if act == "kk" and len(parts) == 5:
                    try:
                        target_tg = int(parts[4])
                    except ValueError:
                        await query.answer("❌ شناسه نامعتبر", show_alert=True)
                        return
                    ok, msg, _ended = g.kick_player(actor_tg, target_tg)
                    await query.answer(msg, show_alert=True)
                    if ok:
                        t_txt, t_kb = render_tod_card(g)
                        await _safe_edit(query, t_txt, t_kb)
                    return
                if len(parts) == 4:
                    if act in ("t", "d"):
                        ok, msg = g.pick_choice(actor_tg, "truth" if act == "t" else "dare")
                        await query.answer(msg, show_alert=not ok)
                        if ok:
                            t_txt, t_kb = render_tod_card(g)
                            await _safe_edit(query, t_txt, t_kb)
                    elif act == "rr":
                        ok, msg = g.reroll_prompt(actor_tg)
                        await query.answer(msg, show_alert=not ok)
                        if ok:
                            t_txt, t_kb = render_tod_card(g)
                            await _safe_edit(query, t_txt, t_kb)
                    elif act == "sk":
                        ok, msg = g.skip_turn(actor_tg)
                        await query.answer(msg, show_alert=not ok)
                        if ok:
                            t_txt, t_kb = render_tod_card(g)
                            await _safe_edit(query, t_txt, t_kb)
                    elif act == "n":
                        ok, msg = g.next_turn(actor_tg)
                        await query.answer(msg, show_alert=not ok)
                        if ok:
                            t_txt, t_kb = render_tod_card(g)
                            await _safe_edit(query, t_txt, t_kb)
                    else:  # act == "e"
                        ok, msg = g.end_game(actor_tg)
                        await query.answer(msg, show_alert=not ok)
                        if ok:
                            notes = await _settle_tod_rewards(g)
                            t_txt, t_kb = render_tod_card(g, notes)
                            await _safe_edit(query, t_txt, t_kb)
                    return

    # ── ۳) چهار در یک ردیف (`gm:c4:...`) ──
    if sub == "c4":
        if act in ("j", "x") and len(parts) == 4:
            try:
                host_uid = int(parts[3])
            except ValueError:
                await query.answer("❌ شناسه نامعتبر", show_alert=True)
                return
            if act == "x":
                async with get_creation_lock(msg_key):
                    existing = get_game_by_msg_key(msg_key)
                    if existing is None:
                        if not await _is_host_uid_actor(host_uid, actor_tg):
                            await query.answer("⛔ فقط میزبان می‌تواند دوئل را لغو کند.", show_alert=True)
                            return
                        mark_msg_cancelled(msg_key)
                        await query.answer("❌ لغو شد")
                        await _safe_edit(query, "❌ دوئل «چهار در یک ردیف» لغو شد.", None)
                        return
                    async with existing.lock:
                        if actor_tg != existing.host_tg_id:
                            await query.answer("⛔ فقط میزبان می‌تواند دوئل را لغو کند.", show_alert=True)
                            return
                        existing.cancelled = True
                        existing.finished = True
                        mark_msg_cancelled(msg_key)
                        await query.answer("❌ لغو شد")
                        await _safe_edit(query, "❌ دوئل «چهار در یک ردیف» لغو شد.", None)
                        return

            g, err = await _ensure_lobby_game(
                "c4", host_uid, msg_key, fallback_tg_id=actor_tg, fallback_name=actor_name
            )
            if err or not isinstance(g, Connect4Game):
                await query.answer(err or "⏳ این دوئل دیگر فعال نیست.", show_alert=True)
                return
            opp_gender = await db.get_user_gender(actor_tg)
            async with g.lock:
                ok, msg = g.join_opponent(actor_tg, actor_name, gender=opp_gender)
                await query.answer(msg, show_alert=not ok)
                if ok:
                    t_txt, t_kb = render_c4_card(g)
                    await _safe_edit(query, t_txt, t_kb)
            return

        if act == "sr" and len(parts) == 4:
            g = get_game(parts[3])
            if not isinstance(g, Connect4Game):
                await query.answer("⏳ مهلت این بازی به پایان رسیده است.", show_alert=True)
                await _safe_edit(query, "⏳ مهلت این بازی به پایان رسیده است.", None)
                return
            async with g.lock:
                ok, msg = g.surrender(actor_tg)
                await query.answer(msg, show_alert=True)
                if ok:
                    notes = await _settle_c4_rewards(g)
                    t_txt, t_kb = render_c4_card(g, notes)
                    await _safe_edit(query, t_txt, t_kb)
            return

        if act == "m" and len(parts) == 5:
            g = get_game(parts[3])
            if not isinstance(g, Connect4Game):
                await query.answer("⏳ مهلت این بازی به پایان رسیده است.", show_alert=True)
                await _safe_edit(query, "⏳ مهلت این بازی به پایان رسیده است.", None)
                return
            try:
                col = int(parts[4])
            except ValueError:
                await query.answer("❌ ستون نامعتبر", show_alert=True)
                return
            async with g.lock:
                ok, msg = g.drop_disc(actor_tg, col)
                await query.answer(msg if not ok else None, show_alert=not ok)
                if ok:
                    notes = await _settle_c4_rewards(g) if g.finished else None
                    t_txt, t_kb = render_c4_card(g, notes)
                    await _safe_edit(query, t_txt, t_kb)
            return

    # ── ۴) سنگ‌کاغذقیچی (`gm:rp:...`) ──
    if sub == "rp":
        if act in ("j", "x") and len(parts) == 4:
            try:
                host_uid = int(parts[3])
            except ValueError:
                await query.answer("❌ شناسه نامعتبر", show_alert=True)
                return
            if act == "x":
                async with get_creation_lock(msg_key):
                    existing = get_game_by_msg_key(msg_key)
                    if existing is None:
                        if not await _is_host_uid_actor(host_uid, actor_tg):
                            await query.answer("⛔ فقط میزبان می‌تواند دوئل را لغو کند.", show_alert=True)
                            return
                        mark_msg_cancelled(msg_key)
                        await query.answer("❌ لغو شد")
                        await _safe_edit(query, "❌ دوئل سنگ‌کاغذقیچی لغو شد.", None)
                        return
                    async with existing.lock:
                        if actor_tg != existing.host_tg_id:
                            await query.answer("⛔ فقط میزبان می‌تواند دوئل را لغو کند.", show_alert=True)
                            return
                        existing.cancelled = True
                        existing.finished = True
                        mark_msg_cancelled(msg_key)
                        await query.answer("❌ لغو شد")
                        await _safe_edit(query, "❌ دوئل سنگ‌کاغذقیچی لغو شد.", None)
                        return

            g, err = await _ensure_lobby_game(
                "rp", host_uid, msg_key, fallback_tg_id=actor_tg, fallback_name=actor_name
            )
            if err or not isinstance(g, RpsGame):
                await query.answer(err or "⏳ این دوئل دیگر فعال نیست.", show_alert=True)
                return
            opp_gender = await db.get_user_gender(actor_tg)
            async with g.lock:
                ok, msg = g.join_opponent(actor_tg, actor_name, gender=opp_gender)
                await query.answer(msg, show_alert=not ok)
                if ok:
                    t_txt, t_kb = render_rps_card(g)
                    await _safe_edit(query, t_txt, t_kb)
            return

        if act == "sr" and len(parts) == 4:
            g = get_game(parts[3])
            if not isinstance(g, RpsGame):
                await query.answer("⏳ مهلت این دوئل به پایان رسیده است.", show_alert=True)
                await _safe_edit(query, "⏳ مهلت این دوئل به پایان رسیده است.", None)
                return
            async with g.lock:
                ok, msg = g.surrender(actor_tg)
                await query.answer(msg, show_alert=True)
                if ok:
                    notes = await _settle_rps_rewards(g)
                    t_txt, t_kb = render_rps_card(g, notes)
                    await _safe_edit(query, t_txt, t_kb)
            return

        if act == "m" and len(parts) == 5:
            g = get_game(parts[3])
            if not isinstance(g, RpsGame):
                await query.answer("⏳ مهلت این دوئل به پایان رسیده است.", show_alert=True)
                await _safe_edit(query, "⏳ مهلت این دوئل به پایان رسیده است.", None)
                return
            async with g.lock:
                ok, msg = g.submit_pick(actor_tg, parts[4])
                await query.answer(msg, show_alert=not ok)
                if ok:
                    notes = await _settle_rps_rewards(g) if g.finished else None
                    t_txt, t_kb = render_rps_card(g, notes)
                    await _safe_edit(query, t_txt, t_kb)
            return

    # ── ۵) مین‌روب شرطی + بازی آزاد (`gm:mn:...`) ──
    if sub == "mn":
        if act == "k" and len(parts) == 4:
            try:
                owner_uid = int(parts[3])
            except ValueError:
                await query.answer("❌ نامعتبر", show_alert=True)
                return
            if not await _is_host_uid_actor(owner_uid, actor_tg):
                await query.answer("⛔ این پنل متعلق به بازیکن دیگری است.", show_alert=True)
                return
            async with get_creation_lock(msg_key):
                if get_game_by_msg_key(msg_key) is not None:
                    await query.answer("بازی هم‌اکنون در حال اجراست.", show_alert=True)
                    return
                mark_msg_cancelled(msg_key)
            await query.answer("بسته شد")
            await _safe_edit(query, "❌ بازی مین‌روب بسته شد.", None)
            return

        if act == "rm" and len(parts) == 4:
            gid = parts[3]
            if not isinstance(get_game(gid), MinesGame):
                await query.answer("⏳ این بازی منقضی شده است؛ یک بازی جدید باز کنید.", show_alert=True)
                return
            econ_snap = await get_economy_snapshot()
            async with get_creation_lock(msg_key):
                old = get_game(gid)
                if not isinstance(old, MinesGame):
                    await query.answer("⏳ این بازی منقضی شده است؛ یک بازی جدید باز کنید.", show_alert=True)
                    return
                async with old.lock:
                    if actor_tg != old.host_tg_id:
                        await query.answer("⛔ فقط صاحب این بازی می‌تواند دست جدید بسازد.", show_alert=True)
                        return
                    if not old.finished:
                        await query.answer("این بازی هنوز به پایان نرسیده است.", show_alert=True)
                        return
                    if old.bet_amount > 0 and not is_bet_game_enabled_in_snapshot(econ_snap, "mines"):
                        await query.answer(_BET_GAME_DISABLED_TOAST, show_alert=True)
                        return
                    prev_bet = old.bet_amount
                    prev_mines = old.mines_count
                    owner_uid = old.host_db_id
                    owner_name = old.host_name
                    owner_gender = old.host_gender
                    unregister_game(old)
            clicker = await db.get_user(actor_tg)
            bal = int((clicker or {}).get("loyalty_points") or 0)
            tier_order = user_level_from_tier_slug((clicker or {}).get("tier_slug"))
            if clicker and clicker.get("gender") is not None:
                owner_gender = clicker.get("gender")
            await query.answer("🔁 آماده‌سازی دست جدید!")
            t_txt, t_kb = render_mines_config_card(
                owner_uid,
                owner_name,
                bet=prev_bet,
                mines=prev_mines,
                balance=bal,
                tier_order=tier_order,
                owner_gender=owner_gender,
                econ_snap=econ_snap,
            )
            await _safe_edit(query, t_txt, t_kb)
            return

        if act in ("c", "g") and len(parts) == 6:
            try:
                bet = int(parts[3])
                mines = int(parts[4])
                owner_uid = int(parts[5])
            except ValueError:
                await query.answer("❌ تنظیمات نامعتبر", show_alert=True)
                return

            if bet < 0 or mines not in MINES_COUNTS:
                await query.answer("❌ مبلغ شرط یا تعداد مین نامعتبر است.", show_alert=True)
                return

            clicker = await db.get_user(actor_tg)
            if clicker is not None and bool(clicker.get("is_banned")):
                await query.answer("⛔ حساب کاربری شما مسدود است.", show_alert=True)
                return
            is_owner = (
                (clicker is not None and owner_uid > 0 and int(clicker["id"]) == owner_uid)
                or (owner_uid < 0 and actor_tg == -owner_uid)
            )
            if not is_owner:
                await query.answer("⛔ فقط شروع‌کننده‌ی این بازی می‌تواند تنظیم کند.", show_alert=True)
                return

            econ_snap = await get_economy_snapshot()
            tier_order = user_level_from_tier_slug((clicker or {}).get("tier_slug"))
            policy = bet_policy_from_snapshot(econ_snap, tier_order)
            if bet > 0:
                if clicker is None:
                    await query.answer("⚠️ برای بازی شرطی با سکه ابتدا ربات را با /start راه‌اندازی کنید.", show_alert=True)
                    return
                if not is_bet_game_enabled_in_snapshot(econ_snap, "mines"):
                    await query.answer(_BET_GAME_DISABLED_TOAST, show_alert=True)
                    return
                if not (policy.min_bet <= bet <= policy.max_bet):
                    await query.answer(
                        f"🔒 سقف شرط مجاز در سطح شما {policy.min_bet:,} تا {policy.max_bet:,} سکه است.",
                        show_alert=True,
                    )
                    return

            if act == "c":
                if is_msg_cancelled(msg_key) or get_game_by_msg_key(msg_key) is not None:
                    await query.answer("این بازی قبلاً شروع یا بسته شده است.", show_alert=True)
                    return
                await query.answer()
                bal = int((clicker or {}).get("loyalty_points") or 0)
                t_txt, t_kb = render_mines_config_card(
                    owner_uid,
                    actor_name,
                    bet=bet,
                    mines=mines,
                    balance=bal,
                    tier_order=tier_order,
                    owner_gender=(clicker or {}).get("gender"),
                    econ_snap=econ_snap,
                )
                await _safe_edit(query, t_txt, t_kb)
                return

            if not await _can_play_games_for_actor(clicker, tg_id=actor_tg):
                await query.answer("⛔ این قابلیت برای شما غیرفعال است.", show_alert=True)
                return

            async with get_creation_lock(msg_key):
                if is_msg_cancelled(msg_key):
                    await query.answer("⏳ این بازی قبلاً بسته شده است.", show_alert=True)
                    return
                if get_game_by_msg_key(msg_key) is not None:
                    await query.answer("این دست قبلاً شروع شده است!", show_alert=True)
                    return

                new_bal: int | None = None
                escrow_sid: int | None = None
                if bet > 0:
                    sess_key = f"mn:{uuid.uuid4().hex[:14]}"
                    start_res = await db.start_pve_betting_session(
                        sess_key,
                        "mines",
                        actor_tg,
                        bet,
                        policy,
                        tehran_day_key(),
                        inline_message_id=getattr(query, "inline_message_id", None),
                    )
                    if not start_res.get("ok"):
                        await query.answer(
                            _map_pve_start_error(str(start_res.get("error") or ""), policy),
                            show_alert=True,
                        )
                        return
                    escrow_sid = int(start_res["session"]["id"])
                    new_bal = int(start_res["balance"])

                now = time.monotonic()
                gid = new_game_id()
                try:
                    g = MinesGame.create_board(
                        game_id=gid,
                        msg_key=msg_key,
                        host_db_id=owner_uid,
                        host_tg_id=actor_tg,
                        host_name=actor_name,
                        bet_amount=bet,
                        mines_count=mines,
                        now_mono=now,
                        allow_free_play=True,
                        max_payout_cap=policy.max_payout_per_game if bet > 0 else None,
                        host_gender=(clicker or {}).get("gender"),
                    )
                    g.escrow_session_id = escrow_sid
                    register_game(g, now_mono=now)
                except Exception:
                    if escrow_sid is not None:
                        try:
                            await db.refund_betting_session(escrow_sid, status="refunded")
                        except Exception:
                            pass
                    raise

            if bet == 0:
                await query.answer("بازی آزاد 🎮 شروع شد! (بدون سکه)")
            else:
                await query.answer(f"🎲 بازی شروع شد! (-{bet:,} سکه)")
            t_txt, t_kb = render_mines_board_card(g, final_balance=new_bal)
            await _safe_edit(query, t_txt, t_kb)
            return

        if act in ("o", "rnd", "w", "x") and len(parts) >= 4:
            gid = parts[3]
            g = get_game(gid)
            if not isinstance(g, MinesGame):
                await query.answer("⏳ مهلت این بازی به پایان رسیده است.", show_alert=True)
                await _safe_edit(query, "⏳ مهلت این بازی به پایان رسیده است.", None)
                return

            sess_lock = get_session_lock(f"mines:{gid}")
            finished_after = False
            try:
                async with sess_lock:
                    async with g.lock:
                        if g.settled:
                            await query.answer("این دست قبلاً تسویه شده است.", show_alert=True)
                            finished_after = g.finished
                            return
                        if act == "o" and len(parts) == 5:
                            try:
                                tile_idx = int(parts[4])
                            except ValueError:
                                await query.answer("❌ نامعتبر", show_alert=True)
                                return
                            ok, kind, msg = g.open_tile(actor_tg, tile_idx)
                            await _apply_mines_open_result(query, g, actor_tg, ok, kind, msg)
                            finished_after = g.finished
                            return

                        if act == "rnd" and len(parts) == 4:
                            ok, kind, msg = g.open_random_tile(actor_tg)
                            await _apply_mines_open_result(query, g, actor_tg, ok, kind, msg)
                            finished_after = g.finished
                            return

                        if act == "w" and len(parts) == 4:
                            ok, payout, msg = g.prepare_cashout(actor_tg)
                            if not ok:
                                await query.answer(msg, show_alert=True)
                                return
                            final_bal = None
                            if not g.is_free_play and payout > 0:
                                cap = int(g.max_payout_cap) if g.max_payout_cap is not None else int(get_tier_economy(6).bet_max_payout)
                                if g.escrow_session_id is not None:
                                    res = await db.settle_pve_session(
                                        g.escrow_session_id, payout, cap, tehran_day_key()
                                    )
                                    if not res.get("ok"):
                                        await _expire_ghost_mines(query, g)
                                        finished_after = True
                                        return
                                    final_bal = int(res.get("balance") or 0)
                                else:
                                    res = await loyalty.settle_mines_cashout(
                                        actor_tg, payout, bet=g.bet_amount, is_win=True
                                    )
                                    final_bal = int(res.get("balance") or 0)
                            await query.answer(msg, show_alert=True)
                            t_txt, t_kb = render_mines_board_card(g, final_balance=final_bal)
                            await _safe_edit(query, t_txt, t_kb)
                            finished_after = g.finished
                            return

                        if act == "x" and len(parts) == 4:
                            if not g.is_free_play:
                                await query.answer(
                                    "⛔ در بازی شرطی امکان انصراف وجود ندارد؛ حداقل یک خانه امن باز کنید.",
                                    show_alert=True,
                                )
                                return
                            ok, refund, msg = g.prepare_cancel_refund(actor_tg)
                            if not ok:
                                await query.answer(msg, show_alert=True)
                                return
                            await query.answer(msg, show_alert=True)
                            t_txt, t_kb = render_mines_board_card(g, final_balance=None)
                            await _safe_edit(query, t_txt, t_kb)
                            finished_after = g.finished
                            return
            finally:
                if finished_after or g.finished:
                    release_session_lock(f"mines:{gid}")

    await query.answer("❌ دستور نامعتبر", show_alert=True)


# ═══════════════════════════════════════════════════
# مسیریاب مرکزی شرط‌بندی اتمیک (`bet:*`) — Phase 16B: بلک‌جک
# ═══════════════════════════════════════════════════


def _blackjack_outcome_toast(g: BlackjackGame) -> tuple[str, bool]:
    """متن کوتاه غیر-HTML اعلان نتیجه بلک‌جک (<= ۲۰۰ کاراکتر)."""
    profit = g.payout - g.total_stake
    if g.outcome == "natural_bj":
        return f"🏆 بلک‌جک طلایی! +{profit:,} سکه سود (کل: {g.payout:,})", True
    if g.outcome in ("natural_push", "push"):
        return f"🤝 تساوی (Push) — {g.payout:,} سکه برگشت.", False
    if g.outcome == "dealer_bj":
        return f"🏦 بلک‌جک بانک! -{g.total_stake:,} سکه", True
    if g.outcome == "player_bust":
        return f"💥 سوختی! (بیش از ۲۱) -{g.total_stake:,} سکه", True
    if g.outcome in ("dealer_bust", "player_win"):
        return f"🏆 بردی! +{profit:,} سکه سود (کل: {g.payout:,})", True
    return f"🏦 بانک برد! -{g.total_stake:,} سکه", True


def _hilo_outcome_toast(g: HiLoGame) -> tuple[str, bool]:
    """متن کوتاه غیر-HTML اعلان نتیجه بالا یا پایین (<= ۲۰۰ کاراکتر)."""
    if g.cashed_out:
        profit = g.payout - g.base_stake
        if profit > 0:
            return f"🏆 برداشت موفق! +{profit:,} سکه سود (کل: {g.payout:,})", True
        return f"🤝 مبلغ {g.payout:,} سکه بدون تغییر برگشت.", False
    return f"💥 حدس اشتباه! -{g.base_stake:,} سکه", True


def _bridge_outcome_toast(g: GlassBridgeGame) -> tuple[str, bool]:
    """متن کوتاه غیر-HTML اعلان نتیجه پل شیشه‌ای (<= ۲۰۰ کاراکتر)."""
    if g.cashed_out:
        profit = g.payout - g.base_stake
        if profit > 0:
            return f"🏆 عبور موفق! +{profit:,} سکه سود (کل: {g.payout:,})", True
        return f"🤝 مبلغ {g.payout:,} سکه برگشت.", False
    return f"💥 شیشه شکست! -{g.base_stake:,} سکه", True


def _map_pvp_error(err: str, policy: BetTierPolicy, max_pvp: int = 2) -> str:
    """تبدیل کد خطای لابی PvP به متن کوتاه ساده فارسی (<= ۲۰۰ کاراکتر، بدون HTML)."""
    mapping = {
        "insufficient_balance": "❌ موجودی سکه کافی نیست.",
        "daily_cap_reached": f"🛑 سقف سود روزانه این سطح ({policy.daily_net_profit_cap:,} سکه) تکمیل شده است.",
        "active_lobby_exists": "⏳ یک میز باز دیگر دارید؛ اول همان را تمام یا لغو کنید.",
        "open_lobby_exists": "⏳ یک میز باز دیگر دارید؛ اول همان را تمام یا لغو کنید.",
        "max_pvp_reached": f"⏳ هم‌زمان حداکثر در {max(1, int(max_pvp)):,} بازی شرطی می‌توانید شرکت کنید.",
        "duplicate_session": "⏳ این درخواست قبلاً ثبت شده است؛ یک کارت جدید باز کن.",
        "stake_out_of_range": f"🔒 سقف شرط مجاز سطح شما {policy.min_bet:,} تا {policy.max_bet:,} سکه است.",
        "invalid_stake": f"🔒 سقف شرط مجاز سطح شما {policy.min_bet:,} تا {policy.max_bet:,} سکه است.",
        "invalid_amount": f"🔒 سقف شرط مجاز سطح شما {policy.min_bet:,} تا {policy.max_bet:,} سکه است.",
        "user_banned": "⛔ حساب کاربری شما مسدود است.",
        "banned": "⛔ حساب کاربری شما مسدود است.",
        "lobby_full": "⛔ ظرفیت این میز تکمیل شده است.",
        "already_joined": "⚠️ قبلاً وارد این میز شده‌اید.",
    }
    return mapping.get(err, "❌ امکان انجام این عملیات وجود ندارد.")[:200]


_PVE_CODE_TO_TYPE: dict[str, tuple[str, str, str]] = {
    "bj": ("blackjack", "بلک‌جک", "🃏"),
    "hl": ("hilo", "بالا یا پایین", "📈"),
    "br": ("bridge", "پل شیشه‌ای", "🌉"),
}

_PVP_CODE_TO_TYPE: dict[str, tuple[str, str, str]] = {
    "pn": ("penalty", "پنالتی شرطی", "⚽"),
    "rr": ("roulette", "رولت روسی", "🔫"),
}

_BET_NEW_SPECS: dict[str, tuple[str, str, str]] = {
    **_PVE_CODE_TO_TYPE,
    **_PVP_CODE_TO_TYPE,
}


async def _expire_ghost_pve_card(query, game_obj, game_label: str, unregister_fn, sid: int) -> None:
    game_obj.finished = True
    game_obj.settled = True
    unregister_fn(sid)
    await query.answer("⏳ مهلت این دست به پایان رسیده است.", show_alert=True)
    await _safe_edit(query, f"⏳ مهلت این دست {game_label} به پایان رسیده است.", None)


async def _settle_pve_game_and_render(
    query,
    *,
    sid: int,
    actor_tg: int,
    dk: str,
    game_obj,
    game_label: str,
    unregister_fn,
    toast_fn,
    render_fn,
) -> None:
    u_now = await db.get_user(actor_tg)
    tier_order = user_level_from_tier_slug((u_now or {}).get("tier_slug"))
    econ_snap = await get_economy_snapshot()
    policy = bet_policy_from_snapshot(econ_snap, tier_order)
    payout_cap = int(getattr(game_obj, "max_payout_cap", 0) or policy.max_payout_per_game)
    settle_res = await db.settle_pve_session(
        sid, game_obj.payout, payout_cap, dk
    )
    game_obj.settled = True
    unregister_fn(sid)
    if not settle_res.get("ok"):
        await query.answer("⏳ مهلت این دست به پایان رسیده است.", show_alert=True)
        await _safe_edit(query, f"⏳ مهلت این دست {game_label} به پایان رسیده است.", None)
        return
    toast, alert_f = toast_fn(game_obj)
    await query.answer(toast[:200], show_alert=alert_f)
    t_txt, t_kb = render_fn(game_obj, final_balance=int(settle_res.get("balance") or 0))
    await _safe_edit(query, t_txt, t_kb)


async def cb_betting_games(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """مسیریاب کال‌بک‌های `bet:*` (بلک‌جک، بالا یا پایین و پل شیشه‌ای)."""
    query = update.callback_query
    if not query:
        return
    if context and getattr(context, "user_data", None) is not None:
        context.user_data.pop("ae_input", None)
        context.user_data.pop("bc_draft", None)

    from_user = query.from_user
    if not from_user or getattr(from_user, "is_bot", False):
        await query.answer("⛔ فقط بازیکنان انسانی مجازند.", show_alert=True)
        return

    actor_tg = int(from_user.id)
    actor_name = _actor_name(from_user)
    data = (query.data or "").strip()

    # ── ۱) انتخاب مبلغ شرط از کارت stateless (`bet:st:<code2>:<host_uid>:<nonce>:<amount>`) ──
    if data.startswith("bet:st:"):
        parsed = parse_stake_callback(data)
        if parsed is None:
            await query.answer("❌ دستور شرط نامعتبر است.", show_alert=True)
            return
        if actor_tg != parsed["host_user_id"]:
            await query.answer("⛔ این میز فقط برای سازنده بازی فعاله.", show_alert=True)
            return
        user = await db.get_user(actor_tg)
        if user is None:
            await query.answer("⚠️ ابتدا ربات را با /start راه‌اندازی کنید.", show_alert=True)
            return
        if bool(user.get("is_banned")):
            await query.answer("⛔ حساب کاربری شما مسدود است.", show_alert=True)
            return
        db_uid = int(user["id"])
        if not await _is_inline_games_enabled(db_uid):
            await query.answer("⛔ این قابلیت برای شما غیرفعال است.", show_alert=True)
            return

        game_type = str(parsed["game_type"])
        econ_snap = await get_economy_snapshot()
        if not is_bet_game_enabled_in_snapshot(econ_snap, game_type):
            await query.answer(_BET_GAME_DISABLED_TOAST, show_alert=True)
            return

        if game_type in ("penalty", "roulette"):
            code2 = "pn" if game_type == "penalty" else "rr"
            max_p = 2 if game_type == "penalty" else 6
            nonce = parsed["nonce"]
            amt = parsed["amount"]
            pvp_st_key = f"pvp_st:{actor_tg}:{nonce}"
            pvp_st_lock = get_session_lock(pvp_st_key)
            tier_order = user_level_from_tier_slug(user.get("tier_slug"))
            policy = bet_policy_from_snapshot(econ_snap, tier_order)
            max_pvp = max(1, int(econ_snap.get("max_concurrent_pvp_per_user", 2)))
            dk = tehran_day_key()
            sess_key = f"{code2}:{nonce[:16]}"
            live_rake_pct = int(econ_snap.get("pvp_rake_percent", PVP_RAKE_PERCENT))
            try:
                async with pvp_st_lock:
                    lob_res = await db.create_pvp_betting_lobby(
                        sess_key,
                        game_type,
                        actor_tg,
                        amt,
                        live_rake_pct,
                        policy,
                        dk,
                        max_players=max_p,
                        inline_message_id=getattr(query, "inline_message_id", None),
                        max_concurrent_pvp=max_pvp,
                    )
                    if not lob_res.get("ok"):
                        await query.answer(
                            _map_pvp_error(str(lob_res.get("error") or ""), policy, max_pvp=max_pvp),
                            show_alert=True,
                        )
                        return
                    sid = int(lob_res["session"]["id"])
                    try:
                        if game_type == "penalty":
                            g_pn = PenaltyGame.create_lobby(
                                session_id=sid,
                                host_user_id=actor_tg,
                                host_name=actor_name,
                                stake=amt,
                            )
                            register_penalty_game(g_pn)
                            start_toast = f"⚽ میز پنالتی با شرط {amt:,} سکه باز شد!"
                            t_txt, t_kb = render_penalty_card(g_pn, pvp_rake_percent=live_rake_pct)
                        else:
                            g_rr = RussianRouletteGame.create_lobby(
                                session_id=sid,
                                host_user_id=actor_tg,
                                host_name=actor_name,
                                stake=amt,
                                max_players=6,
                            )
                            register_roulette_game(g_rr)
                            start_toast = f"🔫 میز رولت روسی با شرط {amt:,} سکه باز شد!"
                            t_txt, t_kb = render_roulette_card(g_rr, pvp_rake_percent=live_rake_pct)
                    except Exception:
                        try:
                            await db.refund_betting_session(sid, status="refunded")
                        except Exception:
                            pass
                        raise
                    await query.answer(start_toast[:200])
                    await _safe_edit(query, t_txt, t_kb)
                    return
            finally:
                release_session_lock(pvp_st_key)

        if game_type not in ("blackjack", "hilo", "bridge"):
            await query.answer("🚧 این بازی به زودی فعال می‌شود.", show_alert=True)
            return

        code_map = {"blackjack": "bj", "hilo": "hl", "bridge": "br"}
        code2 = code_map[game_type]
        nonce = parsed["nonce"]
        amt = parsed["amount"]
        st_lock_key = f"{code2}_st:{actor_tg}:{nonce}"
        st_lock = get_session_lock(st_lock_key)
        tier_order = user_level_from_tier_slug(user.get("tier_slug"))
        policy = bet_policy_from_snapshot(econ_snap, tier_order)
        dk = tehran_day_key()
        sess_key = f"{code2}:{nonce[:16]}"

        try:
            async with st_lock:
                start_res = await db.start_pve_betting_session(
                    sess_key,
                    game_type,
                    actor_tg,
                    amt,
                    policy,
                    dk,
                    inline_message_id=getattr(query, "inline_message_id", None),
                )
                if not start_res.get("ok"):
                    await query.answer(
                        _map_pve_start_error(str(start_res.get("error") or ""), policy),
                        show_alert=True,
                    )
                    return

                sid = int(start_res["session"]["id"])
                bal_after = int(start_res["balance"])
                try:
                    if game_type == "blackjack":
                        g_bj = BlackjackGame.deal_new(
                            session_id=sid,
                            host_user_id=actor_tg,
                            host_name=actor_name,
                            base_stake=amt,
                            max_payout_cap=policy.max_payout_per_game,
                            host_gender=user.get("gender"),
                        )
                        if g_bj.finished:
                            settle_res = await db.settle_pve_session(
                                sid, g_bj.payout, policy.max_payout_per_game, dk
                            )
                            g_bj.settled = True
                            if not settle_res.get("ok"):
                                await query.answer("⏳ مهلت این دست به پایان رسیده است.", show_alert=True)
                                await _safe_edit(query, "⏳ مهلت این دست بلک‌جک به پایان رسیده است.", None)
                                return
                            toast, alert_f = _blackjack_outcome_toast(g_bj)
                            await query.answer(toast[:200], show_alert=alert_f)
                            t_txt, t_kb = render_blackjack_card(
                                g_bj, final_balance=int(settle_res.get("balance") or 0)
                            )
                            await _safe_edit(query, t_txt, t_kb)
                            return
                        register_blackjack_game(g_bj)
                        start_toast = f"🃏 بازی بلک‌جک با شرط {amt:,} سکه شروع شد!"
                        t_txt, t_kb = render_blackjack_card(
                            g_bj, can_double_afford=(bal_after >= amt)
                        )
                    elif game_type == "hilo":
                        g_hl = HiLoGame.create_new(
                            session_id=sid,
                            host_user_id=actor_tg,
                            host_name=actor_name,
                            base_stake=amt,
                            max_payout_cap=policy.max_payout_per_game,
                            host_gender=user.get("gender"),
                        )
                        register_hilo_game(g_hl)
                        start_toast = f"📈 بازی بالا یا پایین با شرط {amt:,} سکه شروع شد!"
                        t_txt, t_kb = render_hilo_card(g_hl)
                    else:  # bridge
                        g_br = GlassBridgeGame.create_new(
                            session_id=sid,
                            host_user_id=actor_tg,
                            host_name=actor_name,
                            base_stake=amt,
                            max_payout_cap=policy.max_payout_per_game,
                            host_gender=user.get("gender"),
                        )
                        register_bridge_game(g_br)
                        start_toast = f"🌉 پل شیشه‌ای با شرط {amt:,} سکه شروع شد!"
                        t_txt, t_kb = render_bridge_card(g_br)
                except Exception:
                    try:
                        await db.refund_betting_session(sid, status="refunded")
                    except Exception:
                        pass
                    raise

                await query.answer(start_toast[:200])
                await _safe_edit(query, t_txt, t_kb)
                return
        finally:
            release_session_lock(st_lock_key)

    parts = data.split(":")

    # ── ۲) دکمه مشترک «دست/میز جدید» (`bet:<code2>:new:<host_uid>`) ──
    if len(parts) == 4 and parts[1] in _BET_NEW_SPECS and parts[2] == "new":
        game_type, picker_label, icon = _BET_NEW_SPECS[parts[1]]
        try:
            host_uid = int(parts[3])
        except ValueError:
            await query.answer("❌ دستور نامعتبر", show_alert=True)
            return
        if actor_tg != host_uid:
            await query.answer("⛔ فقط سازنده بازی می‌تواند دست جدید شروع کند.", show_alert=True)
            return
        user = await db.get_user(actor_tg)
        if user is None:
            await query.answer("⚠️ ابتدا ربات را با /start راه‌اندازی کنید.", show_alert=True)
            return
        if bool(user.get("is_banned")):
            await query.answer("⛔ حساب کاربری شما مسدود است.", show_alert=True)
            return
        if not await _is_inline_games_enabled(int(user["id"])):
            await query.answer("⛔ این قابلیت برای شما غیرفعال است.", show_alert=True)
            return

        econ_snap = await get_economy_snapshot()
        if not is_bet_game_enabled_in_snapshot(econ_snap, game_type):
            await query.answer(_BET_GAME_DISABLED_TOAST, show_alert=True)
            return

        bet_stat = await db.get_user_daily_bet_stat(actor_tg, tehran_day_key())
        live_rake_pct = int(econ_snap.get("pvp_rake_percent", PVP_RAKE_PERCENT))
        t_pick, kb_pick = build_stake_picker_card(
            game_type,
            picker_label,
            user,
            daily_net_profit=int(bet_stat.get("net_profit") or 0),
            bot_username=_resolve_bot_username(context),
            pvp_rake_percent=live_rake_pct,
            snapshot=econ_snap,
        )
        await query.answer(f"{icon} مبلغ شرط دست جدید را انتخاب کنید.")
        await _safe_edit(query, t_pick, kb_pick)
        return

    # ── ۳) اکشن‌های بلک‌جک (`bet:bj:<hit|std|dbl>:<sid>`) ──
    if len(parts) == 4 and parts[1] == "bj":
        act = parts[2]
        if act in ("hit", "std", "dbl"):
            try:
                sid = int(parts[3])
            except ValueError:
                await query.answer("❌ دستور نامعتبر", show_alert=True)
                return

            sess_lock = get_session_lock(f"bj:{sid}")
            settled_after = False
            try:
                async with sess_lock:
                    g = get_blackjack_game(sid)
                    if g is None or g.settled:
                        await query.answer("⏳ این دست قبلاً بسته شده یا منقضی شده است.", show_alert=True)
                        settled_after = True
                        return
                    if actor_tg != g.host_user_id:
                        await query.answer("⛔ فقط سازنده این بازی می‌تواند ادامه دهد.", show_alert=True)
                        return

                    dk = tehran_day_key()
                    if act == "dbl":
                        if not g.can_double:
                            await query.answer("⚡ دوبل فقط روی ۲ کارت اولیه مجاز است.", show_alert=True)
                            t_txt, t_kb = render_blackjack_card(g, can_double_afford=False)
                            await _safe_edit(query, t_txt, t_kb)
                            return
                        add_res = await db.add_bet_stake(sid, actor_tg, g.base_stake)
                        if not add_res.get("ok"):
                            err = str(add_res.get("error") or "")
                            if err == "insufficient_balance":
                                await query.answer(
                                    "❌ موجودی برای دوبل کافی نیست؛ کارت بکشید یا توقف کنید.",
                                    show_alert=True,
                                )
                                t_txt, t_kb = render_blackjack_card(g, can_double_afford=False)
                                await _safe_edit(query, t_txt, t_kb)
                                return
                            await _expire_ghost_pve_card(query, g, "بلک‌جک", unregister_blackjack_game, sid)
                            settled_after = True
                            return
                        g.apply_double_down()
                    elif act == "hit":
                        res_hit = g.hit()
                        if res_hit == "active":
                            still_active = await db.touch_betting_session(sid)
                            if not still_active:
                                await _expire_ghost_pve_card(query, g, "بلک‌جک", unregister_blackjack_game, sid)
                                settled_after = True
                                return
                            await query.answer("🃏 کارت جدید کشیده شد!")
                            t_txt, t_kb = render_blackjack_card(g, can_double_afford=False)
                            await _safe_edit(query, t_txt, t_kb)
                            return
                    else:  # act == "std"
                        g.stand()

                    await _settle_pve_game_and_render(
                        query,
                        sid=sid,
                        actor_tg=actor_tg,
                        dk=dk,
                        game_obj=g,
                        game_label="بلک‌جک",
                        unregister_fn=unregister_blackjack_game,
                        toast_fn=_blackjack_outcome_toast,
                        render_fn=render_blackjack_card,
                    )
                    settled_after = True
                    return
            finally:
                if settled_after:
                    release_session_lock(f"bj:{sid}")

    # ── ۴) اکشن‌های بالا یا پایین (`bet:hl:<hi|lo|eq|co>:<sid>:<step>`) ──
    if len(parts) == 5 and parts[1] == "hl":
        act = parts[2]
        if act in ("hi", "lo", "eq", "co"):
            try:
                sid = int(parts[3])
                expected_step = int(parts[4])
            except ValueError:
                await query.answer("❌ دستور نامعتبر", show_alert=True)
                return

            sess_lock = get_session_lock(f"hl:{sid}")
            settled_after = False
            try:
                async with sess_lock:
                    g_hl = get_hilo_game(sid)
                    if g_hl is None or g_hl.settled:
                        await query.answer("⏳ این دست قبلاً بسته شده یا منقضی شده است.", show_alert=True)
                        settled_after = True
                        return
                    if actor_tg != g_hl.host_user_id:
                        await query.answer("⛔ فقط سازنده این بازی می‌تواند ادامه دهد.", show_alert=True)
                        return
                    if expected_step != g_hl.steps:
                        await query.answer("⏳ این مرحله قبلاً ثبت شده است.")
                        return

                    dk = tehran_day_key()
                    if act == "co":
                        if g_hl.steps < 1:
                            await query.answer("ابتدا حداقل یک کارت را درست حدس بزنید.", show_alert=True)
                            return
                        g_hl.cashout()
                    else:
                        if act not in valid_hilo_actions(g_hl.current_rank):
                            await query.answer("❌ این انتخاب برای کارت فعلی مجاز نیست.", show_alert=True)
                            return
                        _survived, _kind, ended = g_hl.guess(act)
                        if not ended:
                            still_active = await db.touch_betting_session(sid)
                            if not still_active:
                                await _expire_ghost_pve_card(query, g_hl, "بالا یا پایین", unregister_hilo_game, sid)
                                settled_after = True
                                return
                            cur_s = format_hilo_card(*g_hl.current_card)
                            await query.answer(
                                f"✅ درست بود! کارت: {cur_s} | برد فعلی: {g_hl.current_payout:,} سکه"[:200]
                            )
                            t_txt, t_kb = render_hilo_card(g_hl)
                            await _safe_edit(query, t_txt, t_kb)
                            return

                    await _settle_pve_game_and_render(
                        query,
                        sid=sid,
                        actor_tg=actor_tg,
                        dk=dk,
                        game_obj=g_hl,
                        game_label="بالا یا پایین",
                        unregister_fn=unregister_hilo_game,
                        toast_fn=_hilo_outcome_toast,
                        render_fn=render_hilo_card,
                    )
                    settled_after = True
                    return
            finally:
                if settled_after:
                    release_session_lock(f"hl:{sid}")

    # ── ۵) اکشن‌های پل شیشه‌ای (`bet:br:<l|r|co>:<sid>:<step>`) ──
    if len(parts) == 5 and parts[1] == "br":
        act = parts[2]
        if act in ("l", "r", "co"):
            try:
                sid = int(parts[3])
                expected_step = int(parts[4])
            except ValueError:
                await query.answer("❌ دستور نامعتبر", show_alert=True)
                return

            sess_lock = get_session_lock(f"br:{sid}")
            settled_after = False
            try:
                async with sess_lock:
                    g_br = get_bridge_game(sid)
                    if g_br is None or g_br.settled:
                        await query.answer("⏳ این دست قبلاً بسته شده یا منقضی شده است.", show_alert=True)
                        settled_after = True
                        return
                    if actor_tg != g_br.host_user_id:
                        await query.answer("⛔ فقط سازنده این بازی می‌تواند ادامه دهد.", show_alert=True)
                        return
                    if expected_step != g_br.steps:
                        await query.answer("⏳ این پله قبلاً ثبت شده است.")
                        return

                    dk = tehran_day_key()
                    if act == "co":
                        if g_br.steps < 1:
                            await query.answer("ابتدا حداقل از یک پله عبور کنید.", show_alert=True)
                            return
                        g_br.cashout()
                    else:
                        _survived, _kind, ended = g_br.step(act)
                        if not ended:
                            still_active = await db.touch_betting_session(sid)
                            if not still_active:
                                await _expire_ghost_pve_card(query, g_br, "پل شیشه‌ای", unregister_bridge_game, sid)
                                settled_after = True
                                return
                            await query.answer(
                                f"✅ پله {g_br.steps} امن بود! برد فعلی: {g_br.current_payout:,} سکه"[:200]
                            )
                            t_txt, t_kb = render_bridge_card(g_br)
                            await _safe_edit(query, t_txt, t_kb)
                            return

                    await _settle_pve_game_and_render(
                        query,
                        sid=sid,
                        actor_tg=actor_tg,
                        dk=dk,
                        game_obj=g_br,
                        game_label="پل شیشه‌ای",
                        unregister_fn=unregister_bridge_game,
                        toast_fn=_bridge_outcome_toast,
                        render_fn=render_bridge_card,
                    )
                    settled_after = True
                    return
            finally:
                if settled_after:
                    release_session_lock(f"br:{sid}")

    # ── ۶) بازی‌های PvP (پنالتی `pn` و رولت روسی `rr`) با قفل مشترک `pvp:{sid}` ──
    if len(parts) >= 4 and parts[1] in ("pn", "rr"):
        code2 = parts[1]
        act = parts[2]
        try:
            sid = int(parts[3])
        except ValueError:
            await query.answer("❌ دستور نامعتبر", show_alert=True)
            return

        get_pvp = get_penalty_game if code2 == "pn" else get_roulette_game
        unreg_pvp = unregister_penalty_game if code2 == "pn" else unregister_roulette_game
        render_pvp = render_penalty_card if code2 == "pn" else render_roulette_card
        live_rake_pct = await get_setting_int("pvp_rake_percent")
        pvp_lock = get_session_lock(f"pvp:{sid}")
        release_after = False

        try:
            async with pvp_lock:
                g_pvp = get_pvp(sid)

                # --- ورود به لابی (`join`) ---
                if act == "join" and len(parts) == 4:
                    if g_pvp is None:
                        await query.answer("⏳ این میز بسته شده یا منقضی شده است.", show_alert=True)
                        release_after = True
                        return
                    if actor_tg in g_pvp.player_ids:
                        await query.answer("⚠️ توی این میز هستی!", show_alert=True)
                        return
                    if g_pvp.status != "open" or len(g_pvp.players) >= g_pvp.max_players:
                        await query.answer("⛔ این میز دیگر عضو جدید نمی‌پذیرد.", show_alert=True)
                        return

                    joiner = await db.get_user(actor_tg)
                    if joiner is None:
                        bot_h = _resolve_bot_username(context)
                        await query.answer(
                            f"⚠️ برای بازی شرطی اول ربات @{bot_h} رو استارت کن."[:200],
                            show_alert=True,
                        )
                        return
                    if bool(joiner.get("is_banned")):
                        await query.answer("⛔ حساب کاربری شما مسدود است.", show_alert=True)
                        return
                    if not await _is_inline_games_enabled(int(joiner["id"])):
                        await query.answer("⛔ این قابلیت برای شما غیرفعال است.", show_alert=True)
                        return

                    econ_snap = await get_economy_snapshot()
                    pvp_game_type = "penalty" if code2 == "pn" else "roulette"
                    if not is_bet_game_enabled_in_snapshot(econ_snap, pvp_game_type):
                        await query.answer(_BET_GAME_DISABLED_TOAST, show_alert=True)
                        return

                    j_tier = user_level_from_tier_slug(joiner.get("tier_slug"))
                    j_policy = bet_policy_from_snapshot(econ_snap, j_tier)
                    max_pvp = max(1, int(econ_snap.get("max_concurrent_pvp_per_user", 2)))
                    dk = tehran_day_key()
                    join_res = await db.join_pvp_betting_lobby(
                        sid, actor_tg, j_policy, dk, max_concurrent_pvp=max_pvp
                    )
                    if not join_res.get("ok"):
                        err = str(join_res.get("error") or "")
                        if err in ("lobby_expired", "lobby_not_open", "not_open", "not_found", "already_settled", "refunded"):
                            host_uid = g_pvp.host_user_id
                            unreg_pvp(sid)
                            release_after = True
                            await query.answer("⏳ مهلت این میز به پایان رسیده است.", show_alert=True)
                            t_exp, kb_exp = _render_pvp_closed_notice(
                                code2, host_uid, "⏳ مهلت این میز به پایان رسیده است."
                            )
                            await _safe_edit(query, t_exp, kb_exp)
                            return
                        await query.answer(_map_pvp_error(err, j_policy, max_pvp=max_pvp), show_alert=True)
                        return

                    # تغییر RAM منحصراً بعد از تایید اتمیک DB
                    g_pvp.join(actor_tg, actor_name)

                    if len(g_pvp.players) >= g_pvp.max_players:
                        act_res = await db.activate_pvp_betting_session(sid, min_players=2)
                        if not act_res.get("ok"):
                            try:
                                await db.refund_betting_session(sid, status="refunded")
                            except Exception:
                                pass
                            host_uid = g_pvp.host_user_id
                            unreg_pvp(sid)
                            release_after = True
                            await query.answer("⏳ مهلت این میز به پایان رسیده است.", show_alert=True)
                            t_exp, kb_exp = _render_pvp_closed_notice(
                                code2, host_uid, "⏳ مهلت این میز به پایان رسیده است."
                            )
                            await _safe_edit(query, t_exp, kb_exp)
                            return
                        try:
                            g_pvp.start()
                        except Exception:
                            try:
                                await db.refund_betting_session(sid, status="refunded")
                            except Exception:
                                pass
                            unreg_pvp(sid)
                            release_after = True
                            raise
                        toast_msg = (
                            "⚽ مسابقه پنالتی شروع شد! نوبت ضربه ۱."
                            if code2 == "pn"
                            else "🔫 ظرفیت تکمیل شد و رولت روسی شروع شد!"
                        )
                        await query.answer(toast_msg)
                        t_txt, t_kb = render_pvp(g_pvp, pvp_rake_percent=live_rake_pct)
                        await _safe_edit(query, t_txt, t_kb)
                        return

                    await query.answer(f"✅ وارد میز شدی! ({len(g_pvp.players)}/{g_pvp.max_players})")
                    t_txt, t_kb = render_pvp(g_pvp, pvp_rake_percent=live_rake_pct)
                    await _safe_edit(query, t_txt, t_kb)
                    return

                # --- خروج از لابی (`lv`, فقط رولت غیرمیزبان) ---
                if code2 == "rr" and act == "lv" and len(parts) == 4:
                    if g_pvp is None or g_pvp.status != "open":
                        await query.answer("⏳ این میز بسته شده یا شروع شده است.", show_alert=True)
                        if g_pvp is None:
                            release_after = True
                        return
                    if actor_tg == g_pvp.host_user_id:
                        await query.answer("⛔ میزبان برای خروج باید میز را لغو کند.", show_alert=True)
                        return
                    if actor_tg not in g_pvp.player_ids:
                        await query.answer("⚠️ توی این میز نیستی.", show_alert=True)
                        return

                    lv_res = await db.refund_single_lobby_entry(sid, actor_tg)
                    if not lv_res.get("ok"):
                        err = str(lv_res.get("error") or "")
                        if err in ("lobby_not_open", "not_open", "not_found"):
                            host_uid = g_pvp.host_user_id
                            unreg_pvp(sid)
                            release_after = True
                            await query.answer("⏳ این میز دیگر باز نیست.", show_alert=True)
                            t_exp, kb_exp = _render_pvp_closed_notice(
                                code2, host_uid, "⏳ مهلت این میز به پایان رسیده است."
                            )
                            await _safe_edit(query, t_exp, kb_exp)
                            return
                        await query.answer("❌ امکان خروج از میز وجود ندارد.", show_alert=True)
                        return

                    g_pvp.leave(actor_tg)
                    await query.answer(f"🚪 از میز خارج شدی و {g_pvp.stake:,} سکه برگشت."[:200])
                    t_txt, t_kb = render_roulette_card(g_pvp, pvp_rake_percent=live_rake_pct)
                    await _safe_edit(query, t_txt, t_kb)
                    return

                # --- شروع دستی توسط میزبان (`go`, فقط رولت با >= 2 بازیکن) ---
                if code2 == "rr" and act == "go" and len(parts) == 4:
                    if g_pvp is None or g_pvp.status != "open":
                        await query.answer("⏳ این میز قبلاً شروع یا بسته شده است.", show_alert=True)
                        if g_pvp is None:
                            release_after = True
                        return
                    if actor_tg != g_pvp.host_user_id:
                        await query.answer("⛔ فقط میزبان می‌تواند بازی را شروع کند.", show_alert=True)
                        return
                    if len(g_pvp.players) < 2:
                        await query.answer("⏳ برای شروع حداقل ۲ بازیکن لازم است.", show_alert=True)
                        return

                    act_res = await db.activate_pvp_betting_session(sid, min_players=2)
                    if not act_res.get("ok"):
                        try:
                            await db.refund_betting_session(sid, status="refunded")
                        except Exception:
                            pass
                        host_uid = g_pvp.host_user_id
                        unreg_pvp(sid)
                        release_after = True
                        await query.answer("⏳ مهلت این میز به پایان رسیده است.", show_alert=True)
                        t_exp, kb_exp = _render_pvp_closed_notice(
                            code2, host_uid, "⏳ مهلت این میز به پایان رسیده است."
                        )
                        await _safe_edit(query, t_exp, kb_exp)
                        return

                    try:
                        g_pvp.start()
                    except Exception:
                        try:
                            await db.refund_betting_session(sid, status="refunded")
                        except Exception:
                            pass
                        unreg_pvp(sid)
                        release_after = True
                        raise

                    await query.answer("🔫 بازی رولت روسی شروع شد!")
                    t_txt, t_kb = render_roulette_card(g_pvp, pvp_rake_percent=live_rake_pct)
                    await _safe_edit(query, t_txt, t_kb)
                    return

                # --- لغو میز توسط میزبان (`can`) ---
                if act == "can" and len(parts) == 4:
                    if g_pvp is None or g_pvp.status != "open":
                        await query.answer("⏳ این میز دیگر در حالت انتظار نیست.", show_alert=True)
                        if g_pvp is None:
                            release_after = True
                        return
                    if actor_tg != g_pvp.host_user_id:
                        await query.answer("⛔ فقط میزبان می‌تواند این میز را لغو کند.", show_alert=True)
                        return

                    ref_res = await db.refund_betting_session(sid, status="cancelled")
                    host_uid = g_pvp.host_user_id
                    unreg_pvp(sid)
                    release_after = True
                    if not ref_res.get("ok"):
                        await query.answer("⏳ این میز قبلاً بسته شده است.", show_alert=True)
                        t_exp, kb_exp = _render_pvp_closed_notice(
                            code2, host_uid, "⏳ این میز قبلاً بسته شده است."
                        )
                        await _safe_edit(query, t_exp, kb_exp)
                        return

                    await query.answer("❌ میز لغو شد و سکه همه‌ی بازیکنان بازگشت.")
                    t_can, kb_can = _render_pvp_closed_notice(
                        code2,
                        host_uid,
                        "❌ <b>میز توسط میزبان لغو شد.</b>\n💸 شرط تمام بازیکنان بازگردانده شد.",
                    )
                    await _safe_edit(query, t_can, kb_can)
                    return

                # --- اکشن‌های ضربه پنالتی (`bet:pn:k:<sid>:<kick_idx>:<l|c|r>`) ---
                if code2 == "pn" and act == "k" and len(parts) == 6:
                    try:
                        expected_kick = int(parts[4])
                        zone = parts[5]
                    except ValueError:
                        await query.answer("❌ دستور نامعتبر", show_alert=True)
                        return
                    if g_pvp is None or g_pvp.settled or g_pvp.status != "active":
                        await query.answer("⏳ این مسابقه قبلاً تمام شده یا منقضی شده است.", show_alert=True)
                        if g_pvp is None or g_pvp.settled:
                            unreg_pvp(sid)
                            release_after = True
                        return
                    if actor_tg not in g_pvp.player_ids:
                        await query.answer("⛔ فقط دو بازیکن این مسابقه می‌توانند انتخاب کنند.", show_alert=True)
                        return
                    if expected_kick != g_pvp.kick_idx:
                        await query.answer("⏳ این ضربه قبلاً ثبت شده است.")
                        return

                    accepted, kind = g_pvp.submit_pick(actor_tg, zone)
                    if not accepted:
                        if kind == "already_locked":
                            await query.answer("✅ انتخابت برای این ضربه ثبت شده؛ منتظر حریف بمان.")
                        else:
                            await query.answer("❌ انتخاب نامعتبر", show_alert=True)
                        return

                    if kind == "waiting":
                        still_active = await db.touch_betting_session(sid)
                        if not still_active:
                            host_uid = g_pvp.host_user_id
                            unreg_pvp(sid)
                            release_after = True
                            await query.answer("⏳ مهلت این مسابقه به پایان رسیده است.", show_alert=True)
                            t_exp, kb_exp = _render_pvp_closed_notice(
                                "pn", host_uid, "⏳ مهلت این مسابقه به پایان رسیده است."
                            )
                            await _safe_edit(query, t_exp, kb_exp)
                            return
                        z_fa = _PENALTY_ZONE_FA[zone]
                        await query.answer(f"✅ انتخاب تو ({z_fa}) ثبت شد — منتظر حریف."[:200])
                        t_txt, t_kb = render_penalty_card(g_pvp, pvp_rake_percent=live_rake_pct)
                        await _safe_edit(query, t_txt, t_kb)
                        return

                    if kind == "resolved":
                        still_active = await db.touch_betting_session(sid)
                        if not still_active:
                            host_uid = g_pvp.host_user_id
                            unreg_pvp(sid)
                            release_after = True
                            await query.answer("⏳ مهلت این مسابقه به پایان رسیده است.", show_alert=True)
                            t_exp, kb_exp = _render_pvp_closed_notice(
                                "pn", host_uid, "⏳ مهلت این مسابقه به پایان رسیده است."
                            )
                            await _safe_edit(query, t_exp, kb_exp)
                            return
                        last_k = g_pvp.kicks[-1]
                        last_msg = "⚽ گل شد!" if last_k[5] else "🧤 دروازه‌بان مهار کرد!"
                        await query.answer(f"{last_msg} — نوبت ضربه {g_pvp.kick_idx + 1}"[:200])
                        t_txt, t_kb = render_penalty_card(g_pvp, pvp_rake_percent=live_rake_pct)
                        await _safe_edit(query, t_txt, t_kb)
                        return

                    if kind == "draw_refund":
                        ref_res = await db.refund_betting_session(sid, status="refunded")
                        g_pvp.settled = True
                        host_uid = g_pvp.host_user_id
                        unreg_pvp(sid)
                        release_after = True
                        if not ref_res.get("ok"):
                            await query.answer("⏳ مهلت این مسابقه به پایان رسیده است.", show_alert=True)
                            t_exp, kb_exp = _render_pvp_closed_notice(
                                "pn", host_uid, "⏳ مهلت این مسابقه به پایان رسیده است."
                            )
                            await _safe_edit(query, t_exp, kb_exp)
                            return
                        await query.answer("🤝 تساوی پس از ۱۶ ضربه! سکه هر دو بازیکن بازگشت.", show_alert=True)
                        t_txt, t_kb = render_penalty_card(g_pvp, pvp_rake_percent=live_rake_pct)
                        await _safe_edit(query, t_txt, t_kb)
                        return

                    # kind == "finished"
                    dk = tehran_day_key()
                    settle_res = await db.settle_pvp_session(sid, int(g_pvp.winner_id), dk)
                    g_pvp.settled = True
                    host_uid = g_pvp.host_user_id
                    unreg_pvp(sid)
                    release_after = True
                    if not settle_res.get("ok"):
                        await query.answer("⏳ مهلت این مسابقه به پایان رسیده است.", show_alert=True)
                        t_exp, kb_exp = _render_pvp_closed_notice(
                            "pn", host_uid, "⏳ مهلت این مسابقه به پایان رسیده است."
                        )
                        await _safe_edit(query, t_exp, kb_exp)
                        return
                    win_nm = sanitize_plain_name(g_pvp.player_name(int(g_pvp.winner_id)), max_len=24)
                    pay_amt = int(settle_res["payout"])
                    await query.answer(f"🏆 {win_nm} برنده شد! جایزه: {pay_amt:,} سکه"[:200], show_alert=True)
                    t_txt, t_kb = render_penalty_card(
                        g_pvp,
                        winner_balance=int(settle_res.get("winner_balance") or 0),
                        net_payout=pay_amt,
                        rake_burned=int(settle_res["rake_burned"]),
                        pvp_rake_percent=live_rake_pct,
                    )
                    await _safe_edit(query, t_txt, t_kb)
                    return

                # --- اعلام تاخیر پنالتی (`bet:pn:to:<sid>:<kick_idx>`) ---
                if code2 == "pn" and act == "to" and len(parts) == 5:
                    try:
                        expected_kick = int(parts[4])
                    except ValueError:
                        await query.answer("❌ دستور نامعتبر", show_alert=True)
                        return
                    if g_pvp is None or g_pvp.settled or g_pvp.status != "active":
                        await query.answer("⏳ این مسابقه قبلاً تمام شده یا منقضی شده است.", show_alert=True)
                        if g_pvp is None or g_pvp.settled:
                            unreg_pvp(sid)
                            release_after = True
                        return
                    if actor_tg not in g_pvp.player_ids:
                        await query.answer("⛔ فقط بازیکنان این مسابقه مجاز به ثبت تاخیر هستند.", show_alert=True)
                        return
                    if expected_kick != g_pvp.kick_idx:
                        await query.answer("⏳ این ضربه قبلاً انجام شده است.")
                        return
                    if actor_tg not in g_pvp.picks:
                        await query.answer("⛔ اول انتخاب خودت رو برای این ضربه ثبت کن.", show_alert=True)
                        return

                    ok_to, rem_sec = g_pvp.forfeit_by_timeout(actor_tg)
                    if not ok_to:
                        await query.answer(f"⏳ تا پایان مهلت حریف {rem_sec} ثانیه مانده است.", show_alert=True)
                        return

                    dk = tehran_day_key()
                    settle_res = await db.settle_pvp_session(sid, int(g_pvp.winner_id), dk)
                    g_pvp.settled = True
                    host_uid = g_pvp.host_user_id
                    unreg_pvp(sid)
                    release_after = True
                    if not settle_res.get("ok"):
                        await query.answer("⏳ مهلت این مسابقه به پایان رسیده است.", show_alert=True)
                        t_exp, kb_exp = _render_pvp_closed_notice(
                            "pn", host_uid, "⏳ مهلت این مسابقه به پایان رسیده است."
                        )
                        await _safe_edit(query, t_exp, kb_exp)
                        return

                    pay_amt = int(settle_res["payout"])
                    await query.answer(
                        f"⏱ برد با انصراف حریف! جایزه: {pay_amt:,} سکه"[:200],
                        show_alert=True,
                    )
                    t_txt, t_kb = render_penalty_card(
                        g_pvp,
                        winner_balance=int(settle_res.get("winner_balance") or 0),
                        net_payout=pay_amt,
                        rake_burned=int(settle_res["rake_burned"]),
                        pvp_rake_percent=live_rake_pct,
                    )
                    await _safe_edit(query, t_txt, t_kb)
                    return

                # --- کشیدن ماشه رولت (`bet:rr:p:<sid>:<turn_seq>`) ---
                if code2 == "rr" and act == "p" and len(parts) == 5:
                    try:
                        expected_turn = int(parts[4])
                    except ValueError:
                        await query.answer("❌ دستور نامعتبر", show_alert=True)
                        return
                    if g_pvp is None or g_pvp.settled or g_pvp.status != "active":
                        await query.answer("⏳ این بازی قبلاً تمام شده یا منقضی شده است.", show_alert=True)
                        if g_pvp is None or g_pvp.settled:
                            unreg_pvp(sid)
                            release_after = True
                        return
                    if actor_tg not in g_pvp.alive_ids:
                        await query.answer("⛔ فقط بازیکنان زنده می‌توانند ماشه بکشند.", show_alert=True)
                        return
                    if expected_turn != g_pvp.turn_seq:
                        await query.answer("⏳ این نوبت قبلاً انجام شده است.")
                        return

                    accepted, r_kind = g_pvp.pull_trigger(actor_tg)
                    if not accepted:
                        await query.answer("⏳ الان نوبت تو نیست!", show_alert=True)
                        return

                    if r_kind in ("click", "hit"):
                        still_active = await db.touch_betting_session(sid)
                        if not still_active:
                            host_uid = g_pvp.host_user_id
                            unreg_pvp(sid)
                            release_after = True
                            await query.answer("⏳ مهلت این بازی به پایان رسیده است.", show_alert=True)
                            t_exp, kb_exp = _render_pvp_closed_notice(
                                "rr", host_uid, "⏳ مهلت این بازی به پایان رسیده است."
                            )
                            await _safe_edit(query, t_exp, kb_exp)
                            return
                        toast = (
                            "💥 بنگ! حذف شدی و خشاب چرخید."
                            if r_kind == "hit"
                            else "😮‍💨 کلیک! شانس آوردی و زنده موندی."
                        )
                        await query.answer(toast, show_alert=(r_kind == "hit"))
                        t_txt, t_kb = render_roulette_card(g_pvp, pvp_rake_percent=live_rake_pct)
                        await _safe_edit(query, t_txt, t_kb)
                        return

                    # r_kind == "hit_win"
                    dk = tehran_day_key()
                    settle_res = await db.settle_pvp_session(sid, int(g_pvp.winner_id), dk)
                    g_pvp.settled = True
                    host_uid = g_pvp.host_user_id
                    unreg_pvp(sid)
                    release_after = True
                    if not settle_res.get("ok"):
                        await query.answer("⏳ مهلت این مسابقه به پایان رسیده است.", show_alert=True)
                        t_exp, kb_exp = _render_pvp_closed_notice(
                            "rr", host_uid, "⏳ مهلت این بازی به پایان رسیده است."
                        )
                        await _safe_edit(query, t_exp, kb_exp)
                        return
                    win_nm = sanitize_plain_name(g_pvp.player_name(int(g_pvp.winner_id)), max_len=24)
                    pay_amt = int(settle_res["payout"])
                    await query.answer(
                        f"💥 بنگ! {win_nm} برنده شد ({pay_amt:,} سکه)"[:200],
                        show_alert=True,
                    )
                    t_txt, t_kb = render_roulette_card(
                        g_pvp,
                        winner_balance=int(settle_res.get("winner_balance") or 0),
                        net_payout=pay_amt,
                        rake_burned=int(settle_res["rake_burned"]),
                        pvp_rake_percent=live_rake_pct,
                    )
                    await _safe_edit(query, t_txt, t_kb)
                    return

                # --- حذف به‌دلیل تاخیر رولت (`bet:rr:to:<sid>:<turn_seq>`) ---
                if code2 == "rr" and act == "to" and len(parts) == 5:
                    try:
                        expected_turn = int(parts[4])
                    except ValueError:
                        await query.answer("❌ دستور نامعتبر", show_alert=True)
                        return
                    if g_pvp is None or g_pvp.settled or g_pvp.status != "active":
                        await query.answer("⏳ این بازی قبلاً تمام شده یا منقضی شده است.", show_alert=True)
                        if g_pvp is None or g_pvp.settled:
                            unreg_pvp(sid)
                            release_after = True
                        return
                    if actor_tg not in g_pvp.alive_ids:
                        await query.answer("⛔ فقط بازیکنان زنده مجاز به ثبت تاخیر هستند.", show_alert=True)
                        return
                    if expected_turn != g_pvp.turn_seq:
                        await query.answer("⏳ این نوبت قبلاً تغییر کرده است.")
                        return
                    if actor_tg == g_pvp.current_turn_user_id:
                        await query.answer("⛔ الان نوبت خودت هست؛ ماشه را بکش.", show_alert=True)
                        return

                    ok_afk, info = g_pvp.eliminate_afk_player(actor_tg)
                    if not ok_afk:
                        await query.answer(f"⏳ تا پایان مهلت نوبت {info} ثانیه مانده است.", show_alert=True)
                        return

                    if info == "afk":
                        still_active = await db.touch_betting_session(sid)
                        if not still_active:
                            host_uid = g_pvp.host_user_id
                            unreg_pvp(sid)
                            release_after = True
                            await query.answer("⏳ مهلت این بازی به پایان رسیده است.", show_alert=True)
                            t_exp, kb_exp = _render_pvp_closed_notice(
                                "rr", host_uid, "⏳ مهلت این بازی به پایان رسیده است."
                            )
                            await _safe_edit(query, t_exp, kb_exp)
                            return
                        await query.answer("⏱ بازیکن غایب حذف شد و بازی ادامه دارد.")
                        t_txt, t_kb = render_roulette_card(g_pvp, pvp_rake_percent=live_rake_pct)
                        await _safe_edit(query, t_txt, t_kb)
                        return

                    # info == "afk_win"
                    dk = tehran_day_key()
                    settle_res = await db.settle_pvp_session(sid, int(g_pvp.winner_id), dk)
                    g_pvp.settled = True
                    host_uid = g_pvp.host_user_id
                    unreg_pvp(sid)
                    release_after = True
                    if not settle_res.get("ok"):
                        await query.answer("⏳ مهلت این بازی به پایان رسیده است.", show_alert=True)
                        t_exp, kb_exp = _render_pvp_closed_notice(
                            "rr", host_uid, "⏳ مهلت این بازی به پایان رسیده است."
                        )
                        await _safe_edit(query, t_exp, kb_exp)
                        return
                    win_nm = sanitize_plain_name(g_pvp.player_name(int(g_pvp.winner_id)), max_len=24)
                    pay_amt = int(settle_res["payout"])
                    await query.answer(
                        f"🏆 بازیکن غایب حذف شد! برنده: {win_nm} ({pay_amt:,} سکه)"[:200],
                        show_alert=True,
                    )
                    t_txt, t_kb = render_roulette_card(
                        g_pvp,
                        winner_balance=int(settle_res.get("winner_balance") or 0),
                        net_payout=pay_amt,
                        rake_burned=int(settle_res["rake_burned"]),
                        pvp_rake_percent=live_rake_pct,
                    )
                    await _safe_edit(query, t_txt, t_kb)
                    return
        finally:
            if release_after:
                release_session_lock(f"pvp:{sid}")

    await query.answer("❌ دستور نامعتبر", show_alert=True)
