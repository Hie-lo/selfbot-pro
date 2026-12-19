"""
تقویم شیشه‌ای جلالی برای تنظیم تاریخ و ساعت یادآور `.یادم بیار` (Phase 13):
  • نگهداری پیش‌نویس‌ها در `OrderedDict` با سقف ۳۰۰ و TTL ۱۵ دقیقه
  • حریم خصوصی مطلق: متن یادآور هرگز در پیام‌های inline داخل چت/گروه نمایش داده نمی‌شود
  • تمام `callback_data` زیر ۶۴ بایت (id هشت کاراکتری هگز) و قفل‌شده به `owner_db_id`
"""

from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timedelta, timezone
import html
import logging
import secrets
import time

from telegram import (
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputTextMessageContent,
    Update,
)
from telegram.ext import ContextTypes

from bot.inline_panel_kit import resolve_inline_actor, safe_edit_panel, verify_panel_owner
from bot.ui_theme import styled_button
from core.reminder_parser import (
    JALALI_MONTH_NAMES,
    TEHRAN_TZ,
    format_jalali_date,
    format_jalali_datetime,
    gregorian_to_jalali,
    is_valid_jalali_date,
    jalali_month_days,
    jalali_to_gregorian,
    jalali_weekday,
    tehran_now,
)
from database import db

logger = logging.getLogger("bot.reminder_calendar")

MAX_DRAFTS = 300
DRAFT_TTL_SECONDS = 900
REMINDER_INLINE_PATTERN = r"^rem:([0-9a-f]{8})$"

_DRAFTS: OrderedDict[str, dict] = OrderedDict()

_PRIVACY_PROMPT_HEADER = "📅 <b>زمان یادآورت رو متوجه نشدم؛ تاریخ و ساعت رو انتخاب کن:</b>"
_MINUTE_CHOICES: tuple[int, ...] = (0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55)


def _prune_drafts(now_mono: float | None = None) -> None:
    now = time.monotonic() if now_mono is None else now_mono
    dead = [
        k
        for k, d in _DRAFTS.items()
        if (now - float(d.get("created_at") or 0.0)) > DRAFT_TTL_SECONDS
    ]
    for k in dead:
        _DRAFTS.pop(k, None)


def create_draft(
    *,
    owner_db_id: int,
    owner_tg_id: int,
    task_text: str,
    is_subscriber: bool,
    now_mono: float | None = None,
) -> dict:
    now = time.monotonic() if now_mono is None else now_mono
    _prune_drafts(now)
    while len(_DRAFTS) >= MAX_DRAFTS:
        _DRAFTS.popitem(last=False)

    did = secrets.token_hex(4)
    while did in _DRAFTS:
        did = secrets.token_hex(4)

    draft = {
        "draft_id": did,
        "owner_db_id": int(owner_db_id),
        "owner_tg_id": int(owner_tg_id),
        "task_text": " ".join((task_text or "").strip().split())[:300] or "یادآوری",
        "is_subscriber": bool(is_subscriber),
        "created_at": now,
        "jy": None,
        "jm": None,
        "jd": None,
        "hour": None,
        "minute": None,
    }
    _DRAFTS[did] = draft
    return draft


def get_draft(draft_id: str, *, now_mono: float | None = None) -> dict | None:
    now = time.monotonic() if now_mono is None else now_mono
    _prune_drafts(now)
    return _DRAFTS.get(draft_id)


def clear_drafts() -> None:
    _DRAFTS.clear()


def _horizon_days(draft: dict) -> int:
    return db.REMINDER_SUB_HORIZON_DAYS if draft.get("is_subscriber") else db.REMINDER_FREE_HORIZON_DAYS


def _month_bounds(draft: dict, now_teh: datetime) -> tuple[tuple[int, int], tuple[int, int], tuple[int, int, int], tuple[int, int, int]]:
    min_j = gregorian_to_jalali(now_teh.year, now_teh.month, now_teh.day)
    max_dt = now_teh + timedelta(days=_horizon_days(draft))
    max_j = gregorian_to_jalali(max_dt.year, max_dt.month, max_dt.day)
    return (min_j[0], min_j[1]), (max_j[0], max_j[1]), min_j, max_j


def _add_jalali_month(jy: int, jm: int, delta: int) -> tuple[int, int]:
    total = (jy * 12) + (jm - 1) + delta
    ny = total // 12
    nm = (total % 12) + 1
    return ny, nm


def render_date_step(
    draft: dict,
    *,
    view_jy: int | None = None,
    view_jm: int | None = None,
    now_utc: datetime | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    did = draft["draft_id"]
    now_teh = tehran_now(now_utc)
    min_ym, max_ym, min_j, max_j = _month_bounds(draft, now_teh)
    vy, vm = view_jy or min_j[0], view_jm or min_j[1]
    if (vy, vm) < min_ym:
        vy, vm = min_ym
    if (vy, vm) > max_ym:
        vy, vm = max_ym

    rows: list[list] = []

    # میانبرهای سریع
    quick_defs = (
        ("امروز", 0),
        ("فردا", 1),
        ("پس‌فردا", 2),
        ("هفته بعد", 7),
    )
    h_days = _horizon_days(draft)
    q_row = []
    for lbl, off in quick_defs:
        if off <= h_days:
            d_teh = (now_teh + timedelta(days=off)).date()
            jy, jm, jd = gregorian_to_jalali(d_teh.year, d_teh.month, d_teh.day)
            q_row.append(styled_button(lbl, callback_data=f"rem:dt:{did}:{jy:04d}{jm:02d}{jd:02d}", style="primary"))
    if q_row:
        rows.append(q_row)

    # ناوبری ماه جلالی
    prev_ym = _add_jalali_month(vy, vm, -1)
    next_ym = _add_jalali_month(vy, vm, 1)
    nav_row = [
        styled_button(
            "◀️" if prev_ym >= min_ym else "·",
            callback_data=f"rem:mv:{did}:{prev_ym[0]:04d}{prev_ym[1]:02d}" if prev_ym >= min_ym else "noop",
        ),
        styled_button(f"{JALALI_MONTH_NAMES[vm - 1]} {vy}", callback_data="noop"),
        styled_button(
            "▶️" if next_ym <= max_ym else "·",
            callback_data=f"rem:mv:{did}:{next_ym[0]:04d}{next_ym[1]:02d}" if next_ym <= max_ym else "noop",
        ),
    ]
    rows.append(nav_row)

    # سرستون روزهای هفته (شنبه تا جمعه)
    rows.append([styled_button(d, callback_data="noop") for d in ("ش", "ی", "د", "س", "چ", "پ", "ج")])

    days_in_m = jalali_month_days(vy, vm)
    first_wd = jalali_weekday(vy, vm, 1)
    cells: list = [styled_button(" ", callback_data="noop") for _ in range(first_wd)]
    for day in range(1, days_in_m + 1):
        cur_t = (vy, vm, day)
        in_range = min_j <= cur_t <= max_j
        if in_range:
            cells.append(styled_button(str(day), callback_data=f"rem:dt:{did}:{vy:04d}{vm:02d}{day:02d}"))
        else:
            cells.append(styled_button("·", callback_data="noop"))
    while len(cells) % 7 != 0:
        cells.append(styled_button(" ", callback_data="noop"))
    for i in range(0, len(cells), 7):
        rows.append(cells[i : i + 7])

    rows.append([styled_button("❌ بستن", callback_data=f"rem:cl:{did}", style="danger")])
    text = f"{_PRIVACY_PROMPT_HEADER}\n\n🗓 <b>مرحله ۱ از ۳: انتخاب تاریخ</b> (ساعت تهران)"
    return text, InlineKeyboardMarkup(rows)


def render_hour_step(
    draft: dict,
    *,
    now_utc: datetime | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    did = draft["draft_id"]
    jy, jm, jd = int(draft["jy"]), int(draft["jm"]), int(draft["jd"])
    now_teh = tehran_now(now_utc)
    today_j = gregorian_to_jalali(now_teh.year, now_teh.month, now_teh.day)
    is_today = (jy, jm, jd) == today_j

    rows: list[list] = []
    cur_row: list = []
    for h in range(24):
        disabled = is_today and h < now_teh.hour
        if is_today and h == now_teh.hour and now_teh.minute >= 55:
            disabled = True
        cur_row.append(
            styled_button(
                "·" if disabled else f"{h:02d}",
                callback_data="noop" if disabled else f"rem:hr:{did}:{h:02d}",
            )
        )
        if len(cur_row) == 6:
            rows.append(cur_row)
            cur_row = []
    if cur_row:
        rows.append(cur_row)

    rows.append([
        styled_button("⬅️ تغییر تاریخ", callback_data=f"rem:d:{did}"),
        styled_button("❌ بستن", callback_data=f"rem:cl:{did}", style="danger"),
    ])
    text = (
        f"{_PRIVACY_PROMPT_HEADER}\n\n"
        f"📆 تاریخ انتخابی: <b>{format_jalali_date(jy, jm, jd)}</b>\n"
        "🕐 <b>مرحله ۲ از ۳: انتخاب ساعت</b>"
    )
    return text, InlineKeyboardMarkup(rows)


def render_minute_step(
    draft: dict,
    *,
    now_utc: datetime | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    did = draft["draft_id"]
    jy, jm, jd, hour = int(draft["jy"]), int(draft["jm"]), int(draft["jd"]), int(draft["hour"])
    now_teh = tehran_now(now_utc)
    gy, gm, gd = jalali_to_gregorian(jy, jm, jd)

    rows: list[list] = []
    cur_row: list = []
    for m in _MINUTE_CHOICES:
        cand_teh = datetime(gy, gm, gd, hour, m, 0, tzinfo=TEHRAN_TZ)
        too_soon = (cand_teh - now_teh).total_seconds() < 60
        cur_row.append(
            styled_button(
                "·" if too_soon else f"{hour:02d}:{m:02d}",
                callback_data="noop" if too_soon else f"rem:mn:{did}:{m:02d}",
                style=None if too_soon else "primary",
            )
        )
        if len(cur_row) == 6:
            rows.append(cur_row)
            cur_row = []
    if cur_row:
        rows.append(cur_row)

    rows.append([
        styled_button("⬅️ تغییر ساعت", callback_data=f"rem:dt:{did}:{jy:04d}{jm:02d}{jd:02d}"),
        styled_button("❌ بستن", callback_data=f"rem:cl:{did}", style="danger"),
    ])
    text = (
        f"{_PRIVACY_PROMPT_HEADER}\n\n"
        f"📆 تاریخ: <b>{format_jalali_date(jy, jm, jd)}</b> • ساعت <b>{hour:02d}:??</b>\n"
        "⏱ <b>انتخاب دقیقه:</b>"
    )
    return text, InlineKeyboardMarkup(rows)


def render_confirm_step(draft: dict) -> tuple[str, InlineKeyboardMarkup]:
    did = draft["draft_id"]
    jy, jm, jd = int(draft["jy"]), int(draft["jm"]), int(draft["jd"])
    hour, minute = int(draft["hour"]), int(draft["minute"])
    pre_note = "\n⏳ (در صورت فاصله ≥ ۴ ساعت، ۳۰ دقیقه قبل نیز پیش‌هشدار دریافت می‌کنید.)" if draft.get("is_subscriber") else ""
    text = (
        "⏰ <b>تایید زمان یادآور (مرحله ۳ از ۳)</b>\n\n"
        f"📆 تاریخ: <b>{format_jalali_date(jy, jm, jd)}</b>\n"
        f"🕐 ساعت: <b>{hour:02d}:{minute:02d}</b> (تهران){pre_note}"
    )
    kb = InlineKeyboardMarkup([
        [styled_button("✅ ثبت یادآور", callback_data=f"rem:cf:{did}", style="success")],
        [
            styled_button("⬅️ تغییر ساعت", callback_data=f"rem:dt:{did}:{jy:04d}{jm:02d}{jd:02d}"),
            styled_button("❌ بستن", callback_data=f"rem:cl:{did}", style="danger"),
        ],
    ])
    return text, kb


async def inline_reminder(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """پاسخ به `@bot rem:<8hex>` با کارت تقویم محرمانه (بدون افشای متن یادآور)."""
    iq = update.inline_query
    if not iq:
        return
    q_txt = (iq.query or "").strip()
    if not q_txt.startswith("rem:"):
        await iq.answer([], cache_time=0, is_personal=True)
        return
    did = q_txt.split(":", 1)[1].strip()
    draft = get_draft(did)
    actor = await resolve_inline_actor(iq.from_user.id)
    if draft is None or actor is None or int(actor["id"]) != int(draft["owner_db_id"]):
        await iq.answer([], cache_time=0, is_personal=True)
        return

    text, kb = render_date_step(draft)
    art = InlineQueryResultArticle(
        id=f"rem-{did}",
        title="⏰ تنظیم زمان یادآور",
        description="انتخاب تاریخ جلالی و ساعت (خصوصی و بدون نمایش متن یادآور)",
        input_message_content=InputTextMessageContent(text, parse_mode="HTML"),
        reply_markup=kb,
    )
    await iq.answer([art], cache_time=0, is_personal=True)


async def cb_reminder_calendar(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """مسیریاب کال‌بک‌های `rem:*` با قفل مالکیت اکانت و چک مجدد سهمیه/افق."""
    query = update.callback_query
    if not query:
        return
    data = query.data or ""
    parts = data.split(":")
    act = parts[1] if len(parts) > 1 else ""

    # ── لغو از پیام تایید پی‌وی (`rem:can:<reminder_id>`) ──
    if act == "can" and len(parts) == 3:
        try:
            rid = int(parts[2])
        except ValueError:
            await query.answer("❌ شناسه نامعتبر", show_alert=True)
            return
        from_user = getattr(query, "from_user", None)
        user = await db.get_user(from_user.id) if from_user else None
        if user is None:
            await query.answer("ابتدا ربات را با /start راه‌اندازی کنید.", show_alert=True)
            return
        if bool(user.get("is_banned")):
            await query.answer("⛔ حساب شما مسدود است.", show_alert=True)
            return
        ok = await db.cancel_reminder(rid, int(user["id"]))
        if ok:
            await query.answer("🗑 یادآور لغو شد.")
            await safe_edit_panel(query, "🗑 <b>این یادآور لغو شد.</b>", reply_markup=None)
        else:
            await query.answer("این یادآور قبلاً ارسال یا لغو شده است.", show_alert=True)
        return

    if len(parts) < 3:
        await query.answer("❌ دستور نامعتبر", show_alert=True)
        return

    did = parts[2]
    draft = get_draft(did)
    if draft is None:
        await query.answer("⏳ زمان استفاده از این تقویم به پایان رسیده است.", show_alert=True)
        await safe_edit_panel(query, "⏳ مهلت این تقویم به پایان رسید؛ دوباره `.یادم بیار` را بفرستید.", reply_markup=None)
        return

    owner_user = await verify_panel_owner(query, int(draft["owner_db_id"]))
    if owner_user is None:
        return
    if bool(owner_user.get("is_banned")):
        await query.answer("⛔ حساب شما مسدود است.", show_alert=True)
        return

    if act == "cl":
        _DRAFTS.pop(did, None)
        await query.answer("بسته شد.")
        await safe_edit_panel(query, "❌ ثبت یادآور لغو شد.", reply_markup=None)
        return

    if act == "d":
        await query.answer()
        txt, kb = render_date_step(draft)
        await safe_edit_panel(query, txt, kb)
        return

    if act == "mv" and len(parts) == 4 and len(parts[3]) == 6:
        try:
            vy, vm = int(parts[3][:4]), int(parts[3][4:6])
        except ValueError:
            await query.answer("❌ ماه نامعتبر", show_alert=True)
            return
        if not (1300 <= vy <= 1500 and 1 <= vm <= 12):
            await query.answer("❌ ماه نامعتبر", show_alert=True)
            return
        await query.answer()
        txt, kb = render_date_step(draft, view_jy=vy, view_jm=vm)
        await safe_edit_panel(query, txt, kb)
        return

    if act == "dt" and len(parts) == 4 and len(parts[3]) == 8:
        try:
            jy, jm, jd = int(parts[3][:4]), int(parts[3][4:6]), int(parts[3][6:8])
        except ValueError:
            await query.answer("❌ تاریخ نامعتبر", show_alert=True)
            return
        if not is_valid_jalali_date(jy, jm, jd):
            await query.answer("❌ تاریخ نامعتبر", show_alert=True)
            return
        now_teh = tehran_now()
        _, _, min_j, max_j = _month_bounds(draft, now_teh)
        if not (min_j <= (jy, jm, jd) <= max_j):
            await query.answer("❌ تاریخ خارج از افق مجاز شما است.", show_alert=True)
            return
        draft["jy"], draft["jm"], draft["jd"] = jy, jm, jd
        draft["hour"] = None
        draft["minute"] = None
        await query.answer()
        txt, kb = render_hour_step(draft)
        await safe_edit_panel(query, txt, kb)
        return

    if act == "hr" and len(parts) == 4:
        if draft.get("jy") is None:
            await query.answer("❌ ابتدا تاریخ را انتخاب کنید.", show_alert=True)
            return
        try:
            hour = int(parts[3])
        except ValueError:
            await query.answer("❌ ساعت نامعتبر", show_alert=True)
            return
        if not (0 <= hour <= 23):
            await query.answer("❌ ساعت نامعتبر", show_alert=True)
            return
        draft["hour"] = hour
        draft["minute"] = None
        await query.answer()
        txt, kb = render_minute_step(draft)
        await safe_edit_panel(query, txt, kb)
        return

    if act == "mn" and len(parts) == 4:
        if draft.get("jy") is None or draft.get("hour") is None:
            await query.answer("❌ ابتدا تاریخ و ساعت را انتخاب کنید.", show_alert=True)
            return
        try:
            minute = int(parts[3])
        except ValueError:
            await query.answer("❌ دقیقه نامعتبر", show_alert=True)
            return
        if not (0 <= minute <= 59):
            await query.answer("❌ دقیقه نامعتبر", show_alert=True)
            return
        draft["minute"] = minute
        await query.answer()
        txt, kb = render_confirm_step(draft)
        await safe_edit_panel(query, txt, kb)
        return

    if act == "cf":
        if draft.get("jy") is None or draft.get("hour") is None or draft.get("minute") is None:
            await query.answer("❌ تاریخ و ساعت را کامل انتخاب کنید.", show_alert=True)
            return
        jy, jm, jd = int(draft["jy"]), int(draft["jm"]), int(draft["jd"])
        hour, minute = int(draft["hour"]), int(draft["minute"])
        gy, gm, gd = jalali_to_gregorian(jy, jm, jd)
        trig_teh = datetime(gy, gm, gd, hour, minute, 0, tzinfo=TEHRAN_TZ)
        trig_utc = trig_teh.astimezone(timezone.utc)
        is_sub = db.is_paid_subscriber(owner_user)

        try:
            created = await db.create_reminder_atomic(
                int(owner_user["id"]),
                int(owner_user["telegram_id"]),
                draft["task_text"],
                trig_utc,
                is_subscriber=is_sub,
            )
        except ValueError as exc:
            err = str(exc)
            if err == "PAST_OR_TOO_SOON":
                await query.answer("❌ زمان انتخابی باید حداقل ۱ دقیقه در آینده باشد.", show_alert=True)
            elif err.startswith("HORIZON_EXCEEDED:"):
                days_lim = err.split(":", 1)[1]
                await query.answer(f"❌ حداکثر افق زمانی مجاز {days_lim} روز است.", show_alert=True)
            elif err.startswith("QUOTA_EXCEEDED:"):
                _, cur_c, max_c = err.split(":")
                await query.answer(
                    f"❌ سقف یادآورهای فعال ({cur_c}/{max_c}) پر است؛ با .یادآورها یکی را حذف کنید.",
                    show_alert=True,
                )
            else:
                await query.answer("❌ خطا در ثبت یادآور.", show_alert=True)
            return

        _DRAFTS.pop(did, None)
        when_str = format_jalali_datetime(created["trigger_at_utc"])
        await query.answer("✅ یادآور ثبت شد!")
        await safe_edit_panel(
            query,
            f"✅ یادآور برای <b>{when_str}</b> ثبت شد.",
            reply_markup=None,
        )

        # ارسال تایید کامل به پی‌وی ربات اصلی با دکمه لغو
        bot_obj = getattr(context, "bot", None)
        if bot_obj is not None:
            disp_id = created.get("local_id") or created["id"]
            escaped_task = html.escape(str(created["task_text"]))
            pre_line = "\n⏳ پیش‌هشدار: ۳۰ دقیقه قبل از موعد" if created.get("pre_alert_at_utc") else ""
            pv_text = (
                f"✅ <b>یادآور #{disp_id} ثبت شد</b>\n"
                f"🗓 موعد: <b>{when_str}</b> (تهران){pre_line}\n"
                f"<blockquote>{escaped_task}</blockquote>"
            )
            pv_kb = InlineKeyboardMarkup([
                [styled_button("🗑 لغو", callback_data=f"rem:can:{created['id']}", style="danger")]
            ])
            try:
                await bot_obj.send_message(
                    chat_id=int(owner_user["telegram_id"]),
                    text=pv_text,
                    parse_mode="HTML",
                    reply_markup=pv_kb,
                )
            except Exception as exc:
                logger.debug(f"Reminder PV confirm failed: {exc}")
        return

    await query.answer("❌ دستور نامعتبر", show_alert=True)
