"""
هندلرها و کارت‌های تعاملی بازی‌های Inline (Phase 9):
  • منوی پاپ‌آپ `@bot_username` بالای چت (۵ بازی + راهنما)
  • کال‌بک‌های `gm:*` زیر ۶۴ بایت با قفل هم‌زمانی per-`msg_key` و per-`game_id`
  • صفحه‌ی راهنما و اشتراک‌گذاری بازی‌ها در ربات (`gm:hub`)
"""

from __future__ import annotations

import html
import logging
import re
import time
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

from bot.inline_panel_kit import resolve_inline_actor
from bot.ui_theme import styled_button
from core import entitlements, loyalty
from core.games_engine import (
    MINES_BETS,
    MINES_COUNTS,
    Connect4Game,
    MinesGame,
    PlayerInfo,
    RpsGame,
    SpyfallGame,
    TodGame,
    calc_mines_multiplier,
    calc_mines_payout,
    get_creation_lock,
    get_game,
    get_game_by_msg_key,
    is_msg_cancelled,
    mark_msg_cancelled,
    new_game_id,
    register_game,
)
from database import db

logger = logging.getLogger("bot.inline_games")

_NO_PREVIEW = LinkPreviewOptions(is_disabled=True)

INLINE_GAME_FILTER_PATTERN = re.compile(
    r"^(?:بازی|games?|جاسوس|spyfall|جر[اأ]ت|حقیقت|tod|دوز|c4|سنگ|دوئل|rps|مین|mines)(?:\s|$)",
    re.IGNORECASE,
)


def _actor_name(user_obj) -> str:
    fn = (getattr(user_obj, "first_name", None) or "").strip()
    ln = (getattr(user_obj, "last_name", None) or "").strip()
    full = " ".join(p for p in (fn, ln) if p).strip()
    if full:
        return full[:28]
    un = (getattr(user_obj, "username", None) or "").strip()
    return f"@{un[:24]}" if un else "بازیکن"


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


# ═══════════════════════════════════════════════════
# رندر متن و کیبورد کارت‌های ۵ بازی
# ═══════════════════════════════════════════════════


def render_spyfall_lobby_card(
    host_db_id: int,
    players: list[PlayerInfo] | None = None,
    host_name: str = "میزبان",
) -> tuple[str, InlineKeyboardMarkup]:
    plist = players or [PlayerInfo(tg_id=0, name=host_name)]
    names_lines = "\n".join(f"  {i}. {html.escape(p.name)}" for i, p in enumerate(plist, 1))
    text = (
        "🕵️ <b>بازی گروهی «جاسوس کیه؟»</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"👥 بازیکنان ({len(plist)}/8):\n{names_lines}\n\n"
        "• بین بازیکنان یک نفر مخفیانه <b>جاسوس</b> می‌شود و مکان را نمی‌داند.\n"
        "• برنده‌ها <b>🪙 +35 سکه</b> و میزبان <b>🪙 +20 سکه</b> پاداش می‌گیرند."
    )
    kb = InlineKeyboardMarkup([
        [styled_button("🎮 پیوستن به بازی", callback_data=f"gm:sp:j:{host_db_id}", style="primary")],
        [
            styled_button("▶️ شروع بازی (۳+ نفر)", callback_data=f"gm:sp:s:{host_db_id}", style="success"),
            styled_button("❌ لغو", callback_data=f"gm:sp:x:{host_db_id}", style="danger"),
        ],
    ])
    return text, kb


def render_spyfall_card(g: SpyfallGame, reward_notes: list[str] | None = None) -> tuple[str, InlineKeyboardMarkup | None]:
    if g.phase == "lobby":
        return render_spyfall_lobby_card(g.host_db_id, g.players, g.host_name)

    gid = g.game_id
    if g.phase == "playing":
        plist = "، ".join(html.escape(p.name) for p in g.players)
        text = (
            "🕵️ <b>بازی «جاسوس کیه؟» در حال اجراست!</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"👥 بازیکنان ({len(g.players)} نفر): {plist}\n\n"
            "1️⃣ دکمه‌ی <b>«👁 مشاهده نقش من»</b> را بزنید (فقط برای خودتان نمایش داده می‌شود).\n"
            "2️⃣ در چت سوال بپرسید و وقتی آماده بودید رای‌گیری را باز کنید."
        )
        kb = InlineKeyboardMarkup([
            [styled_button("👁 مشاهده نقش من", callback_data=f"gm:sp:r:{gid}", style="primary")],
            [
                styled_button("🗳 شروع رای‌گیری", callback_data=f"gm:sp:vo:{gid}", style="success"),
                styled_button("❌ پایان/لغو", callback_data=f"gm:sp:x:{g.host_db_id}", style="danger"),
            ],
        ])
        return text, kb

    if g.phase == "voting":
        voted_cnt = len(g.votes)
        text = (
            "🗳 <b>مرحله‌ی رای‌گیری «جاسوس کیه؟»</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"📊 رای‌های ثبت‌شده: <b>{voted_cnt} از {len(g.players)}</b>\n"
            "روی اسم فرد مشکوک بزنید:"
        )
        rows: list[list] = []
        row: list = []
        for idx, p in enumerate(g.players):
            row.append(styled_button(f"🎯 {p.name[:18]}", callback_data=f"gm:sp:v:{gid}:{idx}"))
            if len(row) == 2:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        rows.append([styled_button("🔒 بستن رای‌گیری (میزبان)", callback_data=f"gm:sp:vf:{gid}", style="primary")])
        return text, InlineKeyboardMarkup(rows)

    # finished
    spy_name = next((p.name for p in g.players if p.tg_id == g.spy_tg_id), "جاسوس")
    if g.spy_caught:
        outcome = "🎉 <b>شهروندان برنده شدند!</b> جاسوس دستگیر شد."
    else:
        outcome = "🕵️ <b>جاسوس برنده شد!</b> نتوانستید او را شناسایی کنید."
    lines = [
        "🏁 <b>پایان بازی «جاسوس کیه؟»</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        outcome,
        f"🕵️ جاسوس این دست: <b>{html.escape(spy_name)}</b>",
        f"📍 مکان مخفی: <b>{html.escape(g.location)}</b>",
    ]
    if reward_notes:
        lines.extend(["", "🪙 <b>جوایز:</b>"] + reward_notes)
    return "\n".join(lines), None


def render_tod_lobby_card(
    host_db_id: int,
    players: list[PlayerInfo] | None = None,
    host_name: str = "میزبان",
) -> tuple[str, InlineKeyboardMarkup]:
    plist = players or [PlayerInfo(tg_id=0, name=host_name)]
    names_lines = "\n".join(f"  {i}. {html.escape(p.name)}" for i, p in enumerate(plist, 1))
    text = (
        "🔥 <b>بازی گروهی «جرأت یا حقیقت»</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"👥 بازیکنان ({len(plist)}/10):\n{names_lines}\n\n"
        "• با انجام حداقل ۳ نوبت، میزبان <b>🪙 +30 سکه</b> و بازیکنان <b>🪙 +20 سکه</b> می‌گیرند."
    )
    kb = InlineKeyboardMarkup([
        [styled_button("🎮 پیوستن به بازی", callback_data=f"gm:td:j:{host_db_id}", style="primary")],
        [
            styled_button("▶️ شروع بازی (۲+ نفر)", callback_data=f"gm:td:s:{host_db_id}", style="success"),
            styled_button("❌ لغو", callback_data=f"gm:td:x:{host_db_id}", style="danger"),
        ],
    ])
    return text, kb


def render_tod_card(g: TodGame, reward_notes: list[str] | None = None) -> tuple[str, InlineKeyboardMarkup | None]:
    if g.phase == "lobby":
        return render_tod_lobby_card(g.host_db_id, g.players, g.host_name)

    gid = g.game_id
    if g.phase == "playing":
        cur = g.current_player()
        cur_name = html.escape(cur.name if cur else "بازیکن")
        if g.awaiting_next:
            kind_hdr = "💬 <b>حقیقت</b>" if g.current_choice == "truth" else "🔥 <b>جرأت</b>"
            text = (
                "🔥 <b>جرأت یا حقیقت گروهی</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"🎯 نوبت: <b>{cur_name}</b> • نوبت‌های تکمیل‌شده: <b>{g.turns_completed}</b>\n\n"
                f"{kind_hdr}:\n<blockquote>{html.escape(g.current_prompt)}</blockquote>"
            )
            kb = InlineKeyboardMarkup([
                [styled_button("✅ انجام شد / نفر بعد", callback_data=f"gm:td:n:{gid}", style="success")],
                [styled_button("🏁 پایان بازی", callback_data=f"gm:td:e:{gid}", style="danger")],
            ])
        else:
            text = (
                "🔥 <b>جرأت یا حقیقت گروهی</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"🎯 نوبت فعلی: <b>{cur_name}</b>\n"
                f"📊 نوبت‌های تکمیل‌شده: <b>{g.turns_completed}</b>\n\n"
                f"<b>{cur_name}</b> یکی را انتخاب کند:"
            )
            kb = InlineKeyboardMarkup([
                [
                    styled_button("💬 حقیقت", callback_data=f"gm:td:t:{gid}", style="primary"),
                    styled_button("🔥 جرأت", callback_data=f"gm:td:d:{gid}", style="danger"),
                ],
                [styled_button("🏁 پایان بازی", callback_data=f"gm:td:e:{gid}")],
            ])
        return text, kb

    lines = [
        "🏁 <b>پایان بازی «جرأت یا حقیقت»</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"📊 نوبت‌های انجام‌شده: <b>{g.turns_completed}</b> • بازیکنان: <b>{len(g.players)}</b>",
    ]
    if g.turns_completed < 3:
        lines.append("ℹ️ برای دریافت جایزه باید حداقل ۳ نوبت کامل انجام شود.")
    if reward_notes:
        lines.extend(["", "🪙 <b>جوایز:</b>"] + reward_notes)
    return "\n".join(lines), None


def render_c4_lobby_card(host_db_id: int, host_name: str = "میزبان") -> tuple[str, InlineKeyboardMarkup]:
    text = (
        "🔴 <b>دوئل «چهار در یک ردیف» (Connect 4)</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"🔴 بازیکن ۱: <b>{html.escape(host_name)}</b>\n"
        "🟡 بازیکن ۲: <i>در انتظار حریف...</i>\n\n"
        "• برنده <b>🪙 +35 سکه</b> و میزبان <b>🪙 +20 سکه</b> جایزه می‌گیرد."
    )
    kb = InlineKeyboardMarkup([
        [styled_button("🟡 پیوستن و شروع دوئل", callback_data=f"gm:c4:j:{host_db_id}", style="success")],
        [styled_button("❌ لغو", callback_data=f"gm:c4:x:{host_db_id}", style="danger")],
    ])
    return text, kb


def render_c4_card(g: Connect4Game, reward_notes: list[str] | None = None) -> tuple[str, InlineKeyboardMarkup | None]:
    if g.phase == "lobby":
        return render_c4_lobby_card(g.host_db_id, g.host_name)

    cell_map = {0: "⚪", 1: "🔴", 2: "🟡"}
    board_rows = ["".join(cell_map[cell] for cell in row) for row in g.board]
    board_rows.append("1️⃣2️⃣3️⃣4️⃣5️⃣6️⃣7️⃣")
    board_str = "\n".join(board_rows)

    header = (
        f"🔴 <b>{html.escape(g.host_name)}</b>  🆚  🟡 <b>{html.escape(g.opp_name)}</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"{board_str}\n"
    )
    if g.phase == "playing":
        turn_lbl = f"🔴 نوبت <b>{html.escape(g.host_name)}</b>" if g.turn_slot == 1 else f"🟡 نوبت <b>{html.escape(g.opp_name)}</b>"
        col_btns = [
            styled_button(f"{c + 1}⬇️", callback_data=f"gm:c4:m:{g.game_id}:{c}")
            for c in range(7)
        ]
        return f"{header}\n{turn_lbl}", InlineKeyboardMarkup([col_btns])

    if g.winner_slot == 1:
        res_line = f"🏆 <b>برنده: 🔴 {html.escape(g.host_name)}</b>"
    elif g.winner_slot == 2:
        res_line = f"🏆 <b>برنده: 🟡 {html.escape(g.opp_name)}</b>"
    else:
        res_line = "🤝 <b>بازی مساوی شد!</b>"

    lines = [header, res_line]
    if g.winner_slot is not None and g.total_moves < 7:
        lines.append("ℹ️ برد خیلی سریع (< ۷ حرکت) جایزه ندارد.")
    if reward_notes:
        lines.extend(["", "🪙 <b>جوایز:</b>"] + reward_notes)
    return "\n".join(lines), None


def render_rps_lobby_card(host_db_id: int, host_name: str = "میزبان") -> tuple[str, InlineKeyboardMarkup]:
    text = (
        "✂️ <b>دوئل سنگ‌کاغذقیچی (Best of 3)</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"⚔️ میزبان: <b>{html.escape(host_name)}</b>\n"
        "🛡 حریف: <i>در انتظار بازیکن دوم...</i>\n\n"
        "• هر کسی زودتر ۲ دست ببرد برنده است (<b>🪙 +35 سکه</b> + <b>🪙 +20 میزبان</b>)."
    )
    kb = InlineKeyboardMarkup([
        [styled_button("⚔️ پذیرش دوئل", callback_data=f"gm:rp:j:{host_db_id}", style="success")],
        [styled_button("❌ لغو", callback_data=f"gm:rp:x:{host_db_id}", style="danger")],
    ])
    return text, kb


def render_rps_card(g: RpsGame, reward_notes: list[str] | None = None) -> tuple[str, InlineKeyboardMarkup | None]:
    if g.phase == "lobby":
        return render_rps_lobby_card(g.host_db_id, g.host_name)

    score_line = f"🔴 {html.escape(g.host_name)} <b>{g.host_score}</b> — <b>{g.opp_score}</b> {html.escape(g.opp_name)} 🔵"
    if g.phase == "playing":
        h_ok = "🔒" if g.host_tg_id in g.round_picks else "⏳"
        o_ok = "🔒" if g.opp_tg_id in g.round_picks else "⏳"
        note = f"\n<i>{html.escape(g.last_round_note)}</i>\n" if g.last_round_note else "\n"
        text = (
            f"✂️ <b>دوئل سنگ‌کاغذقیچی — دست {g.round_num} از ۳</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"{score_line}{note}\n"
            f"وضعیت انتخاب: {html.escape(g.host_name)} {h_ok} | {html.escape(g.opp_name)} {o_ok}"
        )
        kb = InlineKeyboardMarkup([[
            styled_button("🪨 سنگ", callback_data=f"gm:rp:m:{g.game_id}:r"),
            styled_button("📄 کاغذ", callback_data=f"gm:rp:m:{g.game_id}:p"),
            styled_button("✂️ قیچی", callback_data=f"gm:rp:m:{g.game_id}:s"),
        ]])
        return text, kb

    w_name = g.host_name if g.winner_tg_id == g.host_tg_id else g.opp_name
    lines = [
        "🏁 <b>پایان دوئل سنگ‌کاغذقیچی</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        score_line,
        f"<i>{html.escape(g.last_round_note)}</i>" if g.last_round_note else "",
        f"🏆 <b>برنده‌ی کل: {html.escape(w_name)}</b>",
    ]
    if reward_notes:
        lines.extend(["", "🪙 <b>جوایز:</b>"] + reward_notes)
    return "\n".join(line for line in lines if line), None


def render_mines_config_card(
    owner_db_id: int,
    owner_name: str,
    bet: int = 50,
    mines: int = 5,
    balance: int | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    bal_line = f"\n🪙 موجودی شما: <b>{int(balance):,} سکه</b>" if balance is not None else ""
    text = (
        "💣 <b>مین‌روب شرطی (۵×۵)</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 بازیکن: <b>{html.escape(owner_name)}</b>{bal_line}\n"
        f"💰 مبلغ شرط: <b>🪙 {bet:,} سکه</b>\n"
        f"💣 تعداد مین: <b>{mines} از ۲۵ خانه</b>\n\n"
        "<i>مبلغ شرط و تعداد مین را انتخاب کنید و «شروع بازی» را بزنید:</i>"
    )
    bet_row = [
        styled_button(
            f"{'✅ ' if b == bet else ''}{b}",
            callback_data=f"gm:mn:c:{b}:{mines}:{owner_db_id}",
        )
        for b in MINES_BETS
    ]
    mine_row = [
        styled_button(
            f"{'✅ ' if m == mines else ''}{m}💣",
            callback_data=f"gm:mn:c:{bet}:{m}:{owner_db_id}",
        )
        for m in MINES_COUNTS
    ]
    act_row = [
        styled_button(f"🎲 شروع بازی ({bet} سکه)", callback_data=f"gm:mn:g:{bet}:{mines}:{owner_db_id}", style="success"),
        styled_button("❌ بستن", callback_data=f"gm:mn:k:{owner_db_id}", style="danger"),
    ]
    return text, InlineKeyboardMarkup([bet_row, mine_row, act_row])


def render_mines_board_card(g: MinesGame, final_balance: int | None = None) -> tuple[str, InlineKeyboardMarkup | None]:
    gid = g.game_id
    if not g.finished:
        mult = g.current_multiplier
        payout = g.current_payout
        next_mult = calc_mines_multiplier(g.mines_count, g.safe_opened + 1)
        next_pay = calc_mines_payout(g.bet_amount, g.mines_count, g.safe_opened + 1)
        bal_part = f" | موجودی: <b>🪙 {final_balance:,}</b>" if final_balance is not None else ""
        text = (
            "💣 <b>مین‌روب شرطی (۵×۵)</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"👤 <b>{html.escape(g.host_name)}</b>{bal_part}\n"
            f"💰 شرط: <b>{g.bet_amount:,} سکه</b> | 💣 مین: <b>{g.mines_count}</b> | 💎 امن بازشده: <b>{g.safe_opened}</b>\n"
            f"📈 ضریب فعلی: <b>{mult:.2f}x</b> (برداشت: <b>{payout:,} سکه</b>)\n"
            f"⏭ ضریب بعدی: <b>{next_mult:.2f}x</b> ({next_pay:,} سکه)"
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
        if g.safe_opened == 0:
            rows.append([styled_button(f"❌ انصراف و بازگشت {g.bet_amount:,} سکه", callback_data=f"gm:mn:x:{gid}", style="danger")])
        else:
            rows.append([styled_button(f"💰 برداشت {payout:,} سکه", callback_data=f"gm:mn:w:{gid}", style="success")])
        return text, InlineKeyboardMarkup(rows)

    # نمایش صفحه نهایی پس از باخت، برداشت یا انصراف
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

    if g.cancelled:
        status_hdr = f"↩️ <b>بازی لغو شد</b> — <b>🪙 {g.bet_amount:,} سکه</b> بازگردانده شد."
    elif g.cashed_out:
        status_hdr = f"🏆 <b>برداشت موفق!</b> <b>🪙 +{g.payout_amount:,} سکه</b> واریز شد."
    else:
        status_hdr = f"💥 <b>انفجار!</b> متأسفانه <b>{g.bet_amount:,} سکه</b> از دست رفت."

    bal_line = f"\n💳 موجودی فعلی: <b>🪙 {int(final_balance):,} سکه</b>" if final_balance is not None else ""
    return (
        "💣 <b>پایان مین‌روب شرطی</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"{grid_str}\n\n"
        f"{status_hdr}{bal_line}"
    ), None


# ═══════════════════════════════════════════════════
# ساخت نتایج پاپ‌آپ Inline (`@bot_username`)
# ═══════════════════════════════════════════════════


def _game_articles_for_user(db_uid: int, tg_id: int, first_name: str, balance: int | None) -> list[tuple[str, InlineQueryResultArticle]]:
    items: list[tuple[str, InlineQueryResultArticle]] = []

    t_sp, kb_sp = render_spyfall_lobby_card(db_uid, host_name=first_name)
    items.append((
        "جاسوس spyfall",
        InlineQueryResultArticle(
            id=f"gm-sp-{db_uid}",
            title="🕵️ جاسوس کیه؟ (۳ تا ۸ نفر)",
            description="پیدا کردن جاسوس بین اعضا — جایزه 🪙 +35 سکه",
            input_message_content=InputTextMessageContent(t_sp, parse_mode="HTML", link_preview_options=_NO_PREVIEW),
            reply_markup=kb_sp,
        ),
    ))

    t_td, kb_td = render_tod_lobby_card(db_uid, host_name=first_name)
    items.append((
        "جرات جرأت حقیقت tod",
        InlineQueryResultArticle(
            id=f"gm-td-{db_uid}",
            title="🔥 جرأت یا حقیقت گروهی (۲ تا ۱۰ نفر)",
            description="چالش و سوالات نوبتی گروهی — پاداش 🪙 +20/+30 سکه",
            input_message_content=InputTextMessageContent(t_td, parse_mode="HTML", link_preview_options=_NO_PREVIEW),
            reply_markup=kb_td,
        ),
    ))

    t_c4, kb_c4 = render_c4_lobby_card(db_uid, host_name=first_name)
    items.append((
        "دوز چهار c4",
        InlineQueryResultArticle(
            id=f"gm-c4-{db_uid}",
            title="🔴 چهار در یک ردیف (Connect 4)",
            description="بازی دو نفره ۶×۷ داخل چت — جایزه 🪙 +35 سکه",
            input_message_content=InputTextMessageContent(t_c4, parse_mode="HTML", link_preview_options=_NO_PREVIEW),
            reply_markup=kb_c4,
        ),
    ))

    t_rp, kb_rp = render_rps_lobby_card(db_uid, host_name=first_name)
    items.append((
        "سنگ دوئل کاغذ قیچی rps",
        InlineQueryResultArticle(
            id=f"gm-rp-{db_uid}",
            title="✂️ دوئل سنگ‌کاغذقیچی (Best of 3)",
            description="دوئل مخفی ۲ از ۳ — جایزه 🪙 +35 سکه",
            input_message_content=InputTextMessageContent(t_rp, parse_mode="HTML", link_preview_options=_NO_PREVIEW),
            reply_markup=kb_rp,
        ),
    ))

    t_mn, kb_mn = render_mines_config_card(db_uid, first_name, bet=50, mines=5, balance=balance)
    items.append((
        "مین مینروب شرطی mines",
        InlineQueryResultArticle(
            id=f"gm-mn-{db_uid}",
            title="💣 مین‌روب شرطی (۵×۵ تک‌نفره)",
            description="شرط با سکه‌ی وفاداری علیه بانک (تا 25x)",
            input_message_content=InputTextMessageContent(t_mn, parse_mode="HTML", link_preview_options=_NO_PREVIEW),
            reply_markup=kb_mn,
        ),
    ))

    return items


def _match_game_articles(articles: list[tuple[str, InlineQueryResultArticle]], q: str) -> list[InlineQueryResultArticle]:
    q_low = (q or "").strip().lower().replace("أ", "ا")
    if not q_low or q_low in ("بازی", "game", "games"):
        return [art for _, art in articles]
    matched = [art for tags, art in articles if any(tok in tags for tok in q_low.split())]
    return matched or [art for _, art in articles]


async def _is_inline_games_enabled(db_uid: int) -> bool:
    if not await entitlements.is_feature_allowed(db_uid, "inline_games"):
        return False
    ft = await db.get_feature_entry(db_uid, "inline_games")
    if ft is not None and not bool(ft.get("is_enabled", True)):
        return False
    return True


async def inline_game_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """پاسخ به `@bot_username <کلمه بازی>` با ۵ بازی (فقط برای کاربران مجاز)."""
    iq = update.inline_query
    if not iq:
        return
    actor = await resolve_inline_actor(iq.from_user.id)
    if actor is None:
        await iq.answer([], cache_time=0, is_personal=True)
        return
    db_uid = int(actor["id"])
    if not await _is_inline_games_enabled(db_uid):
        await iq.answer([], cache_time=0, is_personal=True)
        return

    first_name = _actor_name(iq.from_user) or str(actor.get("first_name") or "بازیکن")
    bal = int(actor.get("loyalty_points") or 0)
    articles = _game_articles_for_user(db_uid, iq.from_user.id, first_name, bal)
    results = _match_game_articles(articles, iq.query or "")
    await iq.answer(results, cache_time=0, is_personal=True)


async def inline_popup_launcher(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """پاپ‌آپ پیش‌فرض هنگام تایپ `@bot_username`: نمایش ۵ بازی (در صورت مجوز) + راهنما."""
    iq = update.inline_query
    if not iq:
        return
    actor = await resolve_inline_actor(iq.from_user.id)
    if actor is None:
        await iq.answer([], cache_time=0, is_personal=True)
        return

    db_uid = int(actor["id"])
    first_name = _actor_name(iq.from_user) or str(actor.get("first_name") or "بازیکن")
    results: list[InlineQueryResultArticle] = []

    if await _is_inline_games_enabled(db_uid):
        bal = int(actor.get("loyalty_points") or 0)
        results.extend(art for _, art in _game_articles_for_user(db_uid, iq.from_user.id, first_name, bal))

    from bot.help_panel import build_inline_help_article
    help_art = await build_inline_help_article(iq.from_user.id, iq.query or "")
    if help_art is not None:
        results.append(help_art)

    await iq.answer(results, cache_time=0, is_personal=True)


# ═══════════════════════════════════════════════════
# هاب بازی‌ها در ربات (`gm:hub`)
# ═══════════════════════════════════════════════════


def build_games_hub_view(allowed_features: AbstractSet[str]) -> tuple[str, InlineKeyboardMarkup] | None:
    if "inline_games" not in allowed_features:
        return None
    text = (
        "🎮 <b>بازی‌های گروهی و شرطی داخل چت</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "در هر چت یا گروه می‌توانید با تایپ نام کاربری ربات (یا زدن دکمه‌های زیر) بازی را مستقیم وسط چت بفرستید:\n\n"
        "• 🕵️ <b>جاسوس کیه؟</b> (۳-۸ نفر): برد <b>🪙 35 سکه</b> + میزبان <b>🪙 20 سکه</b>\n"
        "• 🔥 <b>جرأت یا حقیقت</b> (۲-۱۰ نفر): میزبان <b>🪙 30 سکه</b> / اعضا <b>🪙 20 سکه</b>\n"
        "• 🔴 <b>چهار در یک ردیف</b> (۲ نفر): برد <b>🪙 35 سکه</b> + میزبان <b>🪙 20 سکه</b>\n"
        "• ✂️ <b>سنگ‌کاغذقیچی</b> (۲ نفر): برد <b>🪙 35 سکه</b> + میزبان <b>🪙 20 سکه</b>\n"
        "• 💣 <b>مین‌روب شرطی</b> (تک‌نفره): شرط با <b>🪙 سکه</b> تا ضریب <b>25x</b>!\n\n"
        "💡 دستورات سریع سلف‌بات: <code>.بازی</code>، <code>.جاسوس</code>، <code>.جرات</code>، <code>.دوز</code>، <code>.سنگ</code>، <code>.مین</code>"
    )
    kb = InlineKeyboardMarkup([
        [
            styled_button("🕵️ جاسوس کیه؟", switch_inline_query="جاسوس", style="primary"),
            styled_button("🔥 جرأت یا حقیقت", switch_inline_query="جرات", style="primary"),
        ],
        [
            styled_button("🔴 چهار در یک ردیف", switch_inline_query="دوز", style="primary"),
            styled_button("✂️ سنگ‌کاغذقیچی", switch_inline_query="سنگ", style="primary"),
        ],
        [styled_button("💣 مین‌روب شرطی (همین چت)", switch_inline_query_current_chat="مین", style="success")],
        [styled_button("🔙 بازگشت", callback_data="features")],
    ])
    return text, kb


# ═══════════════════════════════════════════════════
# تسویه جوایز و هندلر `gm:*`
# ═══════════════════════════════════════════════════


async def _settle_spyfall_rewards(g: SpyfallGame) -> list[str]:
    if g.settled:
        return []
    g.settled = True
    notes: list[str] = []
    opp_key = "spy:" + ",".join(str(x) for x in sorted(g.player_ids()))
    for p in g.players:
        won = (p.tg_id != g.spy_tg_id) if g.spy_caught else (p.tg_id == g.spy_tg_id)
        is_host = (p.tg_id == g.host_tg_id)
        pts = (loyalty.GAME_REWARD_COMPETITIVE_WIN if won else 0) + (loyalty.GAME_REWARD_HOST_COMPLETION if is_host else 0)
        res = await loyalty.grant_game_reward(
            p.tg_id,
            pts,
            game_type="spyfall",
            won=won,
            is_host=is_host,
            host_bonus_portion=loyalty.GAME_REWARD_HOST_COMPLETION if is_host else 0,
            opponent_key=opp_key,
        )
        if res.get("awarded", 0) > 0:
            notes.append(f"• {html.escape(p.name)}: <b>🪙 +{res['awarded']} سکه</b>")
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
            host_bonus_portion=host_extra,
            opponent_key=opp_key,
        )
        if res.get("awarded", 0) > 0:
            notes.append(f"• {html.escape(p.name)}: <b>🪙 +{res['awarded']} سکه</b>")
    return notes


async def _settle_c4_rewards(g: Connect4Game) -> list[str]:
    if g.settled:
        return []
    g.settled = True
    notes: list[str] = []
    pairs = [
        (g.host_tg_id, g.host_name, str(g.opp_tg_id), g.winner_slot == 1),
        (int(g.opp_tg_id), g.opp_name, str(g.host_tg_id), g.winner_slot == 2),
    ]
    for tg_id, name, opp_key, won in pairs:
        is_host = (tg_id == g.host_tg_id)
        if g.winner_slot is not None:
            pts = ((loyalty.GAME_REWARD_COMPETITIVE_WIN if won else 0) + (loyalty.GAME_REWARD_HOST_COMPLETION if is_host else 0)) if g.total_moves >= 7 else 0
        elif g.is_draw:
            pts = loyalty.GAME_REWARD_C4_DRAW if g.total_moves >= 12 else 0
        else:
            pts = 0
        res = await loyalty.grant_game_reward(
            tg_id,
            pts,
            game_type="c4",
            won=bool(won),
            is_host=is_host,
            host_bonus_portion=loyalty.GAME_REWARD_HOST_COMPLETION if is_host else 0,
            opponent_key=opp_key,
        )
        if res.get("awarded", 0) > 0:
            notes.append(f"• {html.escape(name)}: <b>🪙 +{res['awarded']} سکه</b>")
    return notes


async def _settle_rps_rewards(g: RpsGame) -> list[str]:
    if g.settled:
        return []
    g.settled = True
    notes: list[str] = []
    pairs = [
        (g.host_tg_id, g.host_name, str(g.opp_tg_id), g.winner_tg_id == g.host_tg_id),
        (int(g.opp_tg_id), g.opp_name, str(g.host_tg_id), g.winner_tg_id == int(g.opp_tg_id)),
    ]
    for tg_id, name, opp_key, won in pairs:
        is_host = (tg_id == g.host_tg_id)
        pts = (loyalty.GAME_REWARD_COMPETITIVE_WIN if won else 0) + (loyalty.GAME_REWARD_HOST_COMPLETION if is_host else 0)
        res = await loyalty.grant_game_reward(
            tg_id,
            pts,
            game_type="rps",
            won=bool(won),
            is_host=is_host,
            host_bonus_portion=loyalty.GAME_REWARD_HOST_COMPLETION if is_host else 0,
            opponent_key=opp_key,
        )
        if res.get("awarded", 0) > 0:
            notes.append(f"• {html.escape(name)}: <b>🪙 +{res['awarded']} سکه</b>")
    return notes


async def _ensure_lobby_game(
    game_type: str,
    host_db_id: int,
    msg_key: str,
) -> tuple[object | None, str | None]:
    """
    ایجاد ایمن لابی تحت قفل `msg_key` با بازیابی خودکار اطلاعات میزبان از DB
    حتی اگر اولین کلیک توسط حریف انجام شود (نه میزبان).
    """
    if is_msg_cancelled(msg_key):
        return None, "⏳ این بازی قبلاً لغو شده است."

    async with get_creation_lock(msg_key):
        existing = get_game_by_msg_key(msg_key)
        if existing is not None:
            return existing, None

        if is_msg_cancelled(msg_key):
            return None, "⏳ این بازی قبلاً لغو شده است."

        host_user = await db.get_user_by_id(int(host_db_id))
        if host_user is None or bool(host_user.get("is_banned")):
            return None, "⛔ میزبان این بازی در سیستم یافت نشد."
        if not await _is_inline_games_enabled(int(host_db_id)):
            return None, "⛔ این قابلیت برای میزبان فعال نیست."

        host_tg = int(host_user["telegram_id"])
        host_name = (host_user.get("first_name") or "").strip() or (
            f"@{host_user['username']}" if host_user.get("username") else "میزبان"
        )
        now = time.monotonic()
        gid = new_game_id()

        if game_type == "sp":
            g = SpyfallGame(
                game_id=gid, msg_key=msg_key, game_type="spyfall",
                host_db_id=int(host_db_id), host_tg_id=host_tg, host_name=host_name,
                created_at=now, last_activity_at=now,
                players=[PlayerInfo(tg_id=host_tg, name=host_name)],
            )
        elif game_type == "td":
            g = TodGame(
                game_id=gid, msg_key=msg_key, game_type="tod",
                host_db_id=int(host_db_id), host_tg_id=host_tg, host_name=host_name,
                created_at=now, last_activity_at=now,
                players=[PlayerInfo(tg_id=host_tg, name=host_name)],
            )
        elif game_type == "c4":
            g = Connect4Game(
                game_id=gid, msg_key=msg_key, game_type="c4",
                host_db_id=int(host_db_id), host_tg_id=host_tg, host_name=host_name,
                created_at=now, last_activity_at=now,
            )
        elif game_type == "rp":
            g = RpsGame(
                game_id=gid, msg_key=msg_key, game_type="rps",
                host_db_id=int(host_db_id), host_tg_id=host_tg, host_name=host_name,
                created_at=now, last_activity_at=now,
            )
        else:
            return None, "❌ نوع بازی نامعتبر است."

        register_game(g, now_mono=now)
        return g, None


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
        if user:
            uid_h = int(user["id"])
            allowed = await entitlements.get_effective_features(uid_h)
            if not await _is_inline_games_enabled(uid_h):
                allowed = allowed - {"inline_games"}
        else:
            allowed = frozenset()
        view = build_games_hub_view(allowed)
        if view is None:
            await query.answer("⛔ بخش بازی‌ها در حال حاضر برای شما فعال نیست.", show_alert=True)
            return
        await query.answer()
        await _safe_edit(query, view[0], view[1])
        return

    msg_key = _msg_key_for_query(query)
    if len(parts) < 3:
        await query.answer("❌ دستور نامعتبر", show_alert=True)
        return
    act = parts[2]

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
                        host_user = await db.get_user_by_id(host_uid)
                        if not host_user or int(host_user["telegram_id"]) != actor_tg:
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

            g, err = await _ensure_lobby_game("sp", host_uid, msg_key)
            if err or not isinstance(g, SpyfallGame):
                await query.answer(err or "⏳ این بازی دیگر فعال نیست.", show_alert=True)
                if "لغو" in (err or ""):
                    await _safe_edit(query, err, None)
                return

            async with g.lock:
                if act == "j":
                    ok, msg = g.add_player(actor_tg, actor_name)
                    await query.answer(msg, show_alert=not ok)
                    if ok:
                        t_txt, t_kb = render_spyfall_card(g)
                        await _safe_edit(query, t_txt, t_kb)
                else:  # act == "s"
                    if actor_tg != g.host_tg_id:
                        await query.answer("⛔ فقط میزبان می‌تواند بازی را شروع کند.", show_alert=True)
                        return
                    ok, msg = g.start_game()
                    await query.answer(msg, show_alert=not ok)
                    if ok:
                        t_txt, t_kb = render_spyfall_card(g)
                        await _safe_edit(query, t_txt, t_kb)
            return

        if act in ("r", "vo", "vf", "v") and len(parts) >= 4:
            gid = parts[3]
            g = get_game(gid)
            if not isinstance(g, SpyfallGame):
                await query.answer("⏳ مهلت این بازی به پایان رسیده است.", show_alert=True)
                await _safe_edit(query, "⏳ مهلت این بازی به پایان رسیده است.", None)
                return
            async with g.lock:
                if act == "r":
                    _ok, secret_txt = g.get_secret_role_alert(actor_tg)
                    await query.answer(secret_txt[:190], show_alert=True)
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
                        host_user = await db.get_user_by_id(host_uid)
                        if not host_user or int(host_user["telegram_id"]) != actor_tg:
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

            g, err = await _ensure_lobby_game("td", host_uid, msg_key)
            if err or not isinstance(g, TodGame):
                await query.answer(err or "⏳ این بازی دیگر فعال نیست.", show_alert=True)
                return
            async with g.lock:
                if act == "j":
                    ok, msg = g.add_player(actor_tg, actor_name)
                    await query.answer(msg, show_alert=not ok)
                    if ok:
                        t_txt, t_kb = render_tod_card(g)
                        await _safe_edit(query, t_txt, t_kb)
                else:
                    if actor_tg != g.host_tg_id:
                        await query.answer("⛔ فقط میزبان می‌تواند بازی را شروع کند.", show_alert=True)
                        return
                    ok, msg = g.start_game()
                    await query.answer(msg, show_alert=not ok)
                    if ok:
                        t_txt, t_kb = render_tod_card(g)
                        await _safe_edit(query, t_txt, t_kb)
            return

        if act in ("t", "d", "n", "e") and len(parts) == 4:
            g = get_game(parts[3])
            if not isinstance(g, TodGame):
                await query.answer("⏳ مهلت این بازی به پایان رسیده است.", show_alert=True)
                await _safe_edit(query, "⏳ مهلت این بازی به پایان رسیده است.", None)
                return
            async with g.lock:
                if act in ("t", "d"):
                    ok, msg = g.pick_choice(actor_tg, "truth" if act == "t" else "dare")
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
                else:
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
                        host_user = await db.get_user_by_id(host_uid)
                        if not host_user or int(host_user["telegram_id"]) != actor_tg:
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

            g, err = await _ensure_lobby_game("c4", host_uid, msg_key)
            if err or not isinstance(g, Connect4Game):
                await query.answer(err or "⏳ این دوئل دیگر فعال نیست.", show_alert=True)
                return
            async with g.lock:
                ok, msg = g.join_opponent(actor_tg, actor_name)
                await query.answer(msg, show_alert=not ok)
                if ok:
                    t_txt, t_kb = render_c4_card(g)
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
                        host_user = await db.get_user_by_id(host_uid)
                        if not host_user or int(host_user["telegram_id"]) != actor_tg:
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

            g, err = await _ensure_lobby_game("rp", host_uid, msg_key)
            if err or not isinstance(g, RpsGame):
                await query.answer(err or "⏳ این دوئل دیگر فعال نیست.", show_alert=True)
                return
            async with g.lock:
                ok, msg = g.join_opponent(actor_tg, actor_name)
                await query.answer(msg, show_alert=not ok)
                if ok:
                    t_txt, t_kb = render_rps_card(g)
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

    # ── ۵) مین‌روب شرطی (`gm:mn:...`) ──
    if sub == "mn":
        if act == "k" and len(parts) == 4:
            try:
                owner_uid = int(parts[3])
            except ValueError:
                await query.answer("❌ نامعتبر", show_alert=True)
                return
            clicker = await db.get_user(actor_tg)
            if clicker is None or int(clicker["id"]) != owner_uid:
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

        if act in ("c", "g") and len(parts) == 6:
            try:
                bet = int(parts[3])
                mines = int(parts[4])
                owner_uid = int(parts[5])
            except ValueError:
                await query.answer("❌ تنظیمات نامعتبر", show_alert=True)
                return

            if bet not in MINES_BETS or mines not in MINES_COUNTS:
                await query.answer("❌ مبلغ شرط یا تعداد مین نامعتبر است.", show_alert=True)
                return

            clicker = await db.get_user(actor_tg)
            if clicker is None or bool(clicker.get("is_banned")) or int(clicker["id"]) != owner_uid:
                await query.answer("⛔ فقط شروع‌کننده‌ی این بازی می‌تواند شرط ببندد.", show_alert=True)
                return

            if act == "c":
                if is_msg_cancelled(msg_key) or get_game_by_msg_key(msg_key) is not None:
                    await query.answer("این بازی قبلاً شروع یا بسته شده است.", show_alert=True)
                    return
                await query.answer()
                bal = int(clicker.get("loyalty_points") or 0)
                t_txt, t_kb = render_mines_config_card(owner_uid, actor_name, bet=bet, mines=mines, balance=bal)
                await _safe_edit(query, t_txt, t_kb)
                return

            # act == "g": شروع با قفل creation_lock برای جلوگیری از دو بار کسر سکه
            if not await _is_inline_games_enabled(owner_uid):
                await query.answer("⛔ این قابلیت برای شما غیرفعال است.", show_alert=True)
                return

            async with get_creation_lock(msg_key):
                if is_msg_cancelled(msg_key):
                    await query.answer("⏳ این بازی قبلاً بسته شده است.", show_alert=True)
                    return
                if get_game_by_msg_key(msg_key) is not None:
                    await query.answer("این دست قبلاً شروع شده است!", show_alert=True)
                    return

                try:
                    bet_res = await loyalty.place_mines_bet(actor_tg, bet)
                except ValueError as exc:
                    await query.answer(str(exc), show_alert=True)
                    return

                new_bal = int(bet_res["balance"])
                now = time.monotonic()
                gid = new_game_id()
                g = MinesGame.create_board(
                    game_id=gid,
                    msg_key=msg_key,
                    host_db_id=owner_uid,
                    host_tg_id=actor_tg,
                    host_name=actor_name,
                    bet_amount=bet,
                    mines_count=mines,
                    now_mono=now,
                )
                register_game(g, now_mono=now)

            await query.answer(f"🎲 بازی شروع شد! (-{bet:,} سکه)")
            t_txt, t_kb = render_mines_board_card(g, final_balance=new_bal)
            await _safe_edit(query, t_txt, t_kb)
            return

        if act in ("o", "w", "x") and len(parts) >= 4:
            g = get_game(parts[3])
            if not isinstance(g, MinesGame):
                await query.answer("⏳ مهلت این بازی به پایان رسیده است.", show_alert=True)
                await _safe_edit(query, "⏳ مهلت این بازی به پایان رسیده است.", None)
                return

            async with g.lock:
                if act == "o" and len(parts) == 5:
                    try:
                        tile_idx = int(parts[4])
                    except ValueError:
                        await query.answer("❌ نامعتبر", show_alert=True)
                        return
                    ok, kind, msg = g.open_tile(actor_tg, tile_idx)
                    if not ok:
                        await query.answer(msg, show_alert=True)
                        return
                    final_bal = None
                    if kind == "auto_win" and not g.settled:
                        g.settled = True
                        res = await loyalty.settle_mines_cashout(actor_tg, g.payout_amount, is_win=True)
                        final_bal = int(res["balance"])
                    elif kind == "boom":
                        u_now = await db.get_user(actor_tg)
                        final_bal = int((u_now or {}).get("loyalty_points") or 0)
                    await query.answer(msg, show_alert=(kind in ("boom", "auto_win")))
                    t_txt, t_kb = render_mines_board_card(g, final_balance=final_bal)
                    await _safe_edit(query, t_txt, t_kb)
                    return

                if act == "w":
                    ok, payout, msg = g.prepare_cashout(actor_tg)
                    if not ok:
                        await query.answer(msg, show_alert=True)
                        return
                    res = await loyalty.settle_mines_cashout(actor_tg, payout, is_win=True)
                    await query.answer(msg, show_alert=True)
                    t_txt, t_kb = render_mines_board_card(g, final_balance=int(res["balance"]))
                    await _safe_edit(query, t_txt, t_kb)
                    return

                if act == "x":
                    ok, refund, msg = g.prepare_cancel_refund(actor_tg)
                    if not ok:
                        await query.answer(msg, show_alert=True)
                        return
                    res = await loyalty.settle_mines_cashout(actor_tg, refund, is_win=False)
                    await query.answer(msg, show_alert=True)
                    t_txt, t_kb = render_mines_board_card(g, final_balance=int(res["balance"]))
                    await _safe_edit(query, t_txt, t_kb)
                    return

    await query.answer("❌ دستور نامعتبر", show_alert=True)
