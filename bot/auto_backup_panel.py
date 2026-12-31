"""
Phase 33B: پنل و ویزارد تنظیم بکاپ خودکار زمان‌بندی‌شده ویژه کاربران VIP (`ab:*`).

قوانین طراحی:
  • دسترسی اکیداً محدود به کاربران VIP فعال (و ادمین)؛ سایرین دکمه‌ای نمی‌بینند و تمام callbackها مسدود می‌شوند.
  • فقط پی‌وی و کانال به عنوان مبدأ مجاز است (گروه‌ها توسط دامپر مدیریت می‌شوند).
  • ارسال کیبورد بومی (`ReplyKeyboardMarkup`) همیشه در پیام جدید (هرگز در `edit_message_text`).
  • حذف زمان‌بندی فقط با تایید دومرحله‌ای (مطابق Phase 24).
"""

from __future__ import annotations

import html
import logging

from telegram import InlineKeyboardMarkup, ReplyKeyboardRemove, Update
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from bot.chat_picker import (
    build_auto_backup_dest_picker_keyboard,
    build_auto_backup_source_picker_keyboard,
    dismiss_reply_picker,
)
from bot.ui_theme import styled_button
from core import auto_backup
from core.error_messages import humanize_error, humanize_toast
from database import db

logger = logging.getLogger("bot.auto_backup_panel")

VIP_ONLY_ALERT_TEXT = "⛔ این قابلیت فقط برای کاربران ویژه (VIP) فعال است."


def _esc(val) -> str:
    return html.escape(str(val or ""))


def _short(name: str, limit: int = 26) -> str:
    s = (str(name or "").strip()) or "—"
    return s if len(s) <= limit else s[: limit - 1] + "…"


def clear_auto_backup_fsm(ud: dict | None) -> bool:
    """پاک‌سازی وضعیت‌های موقت ویزارد و انتخابگر بکاپ خودکار."""
    if not isinstance(ud, dict):
        return False
    ud.pop("awaiting_ab_src", None)
    ud.pop("awaiting_ab_dest", None)
    ud.pop("ab_wizard", None)
    ud.pop("ab_edit_dest_id", None)
    return bool(ud.pop("ab_picker_open", None))


async def _edit(query, text: str, kb: InlineKeyboardMarkup) -> None:
    try:
        await query.edit_message_text(
            text,
            reply_markup=kb,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
    except BadRequest as exc:
        if "not modified" in str(exc).lower():
            return
        logger.debug(f"ab edit failed: {exc}")
        try:
            await query.message.reply_text(
                text,
                reply_markup=kb,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        except Exception:
            pass


def _render_list_view(schedules: list[dict]) -> tuple[str, InlineKeyboardMarkup]:
    active_cnt = sum(1 for s in schedules if s.get("is_active"))
    lines = [
        "💾 <b>بکاپ خودکار VIP</b>",
        f"• زمان‌بندی‌های فعال: <b>{active_cnt}</b> از <b>{db.AUTO_BACKUP_MAX_ACTIVE}</b>",
        "",
    ]
    if not schedules:
        lines.append("📭 هنوز بکاپ خودکاری ثبت نکرده‌اید.")
        lines.append("<i>می‌توانید تا ۳ کانال یا پی‌وی را برای پشتیبان‌گیری خودکار زمان‌بندی کنید.</i>")
    else:
        for idx, s in enumerate(schedules, 1):
            st_ic = "🟢" if s.get("is_active") else "⏸"
            src_esc = _esc(s.get("source_title") or s.get("source_chat_id"))
            int_lbl = auto_backup.format_interval_label(int(s.get("interval_hours") or 24))
            flt_lbl = auto_backup.format_filters_summary(s.get("filters_json"))
            nxt_lbl = (
                "در حال اجرا…"
                if int(s["id"]) in auto_backup.in_flight_schedule_ids
                else (
                    auto_backup.format_tehran_dt(s.get("next_run_at"))
                    if s.get("is_active")
                    else "متوقف"
                )
            )
            lines.append(
                f"{idx}. {st_ic} <b>\u2068{src_esc}\u2069</b>\n"
                f"   ⏰ {int_lbl} · 🎛 {flt_lbl}\n"
                f"   🗓 نوبت بعدی: <code>{nxt_lbl}</code>"
            )

    rows: list[list] = []
    for s in schedules:
        st_ic = "🟢" if s.get("is_active") else "⏸"
        hrs = int(s.get("interval_hours") or 24)
        short_int = "۲۴س" if hrs == 24 else ("۳روز" if hrs == 72 else "۷روز")
        rows.append([
            styled_button(
                f"{st_ic} {_short(s.get('source_title') or s.get('source_chat_id'))} ({short_int})",
                callback_data=f"ab:det:{int(s['id'])}",
            )
        ])

    if active_cnt < db.AUTO_BACKUP_MAX_ACTIVE:
        rows.append([
            styled_button("➕ افزودن بکاپ جدید", callback_data="ab:add", style="primary")
        ])
    rows.append([styled_button("🔙 بازگشت به قابلیت‌های ویژه", callback_data="sp:menu")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def render_interval_picker(
    source_title: str,
    *,
    schedule_id: int | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    safe_src = _esc(source_title)
    if schedule_id is None:
        text = (
            "📅 <b>انتخاب بازه زمانی بکاپ خودکار</b>\n\n"
            f"📌 مبدأ: <b>\u2068{safe_src}\u2069</b>\n\n"
            "هر چند وقت یک‌بار پیام‌های جدید بکاپ گرفته شوند؟"
        )
        rows = [
            [styled_button("📅 روزانه (۲۴ ساعت)", callback_data="ab:int:24", style="primary")],
            [
                styled_button("🗓 هر ۳ روز", callback_data="ab:int:72"),
                styled_button("📆 هفتگی (۷ روز)", callback_data="ab:int:168"),
            ],
            [styled_button("❌ انصراف", callback_data="ab:wiz_cancel", style="danger")],
        ]
    else:
        sid = int(schedule_id)
        text = (
            "📅 <b>تغییر بازه زمانی بکاپ</b>\n\n"
            f"📌 مبدأ: <b>\u2068{safe_src}\u2069</b>\n"
            "بازه جدید را انتخاب کنید:"
        )
        rows = [
            [styled_button("📅 روزانه (۲۴ ساعت)", callback_data=f"ab:eint:{sid}:24", style="primary")],
            [
                styled_button("🗓 هر ۳ روز", callback_data=f"ab:eint:{sid}:72"),
                styled_button("📆 هفتگی (۷ روز)", callback_data=f"ab:eint:{sid}:168"),
            ],
            [styled_button("🔙 بازگشت", callback_data=f"ab:det:{sid}")],
        ]
    return text, InlineKeyboardMarkup(rows)


def _is_text_only(filters: dict[str, bool]) -> bool:
    return bool(filters.get("text")) and not any(
        filters.get(k) for k in ("photos", "videos", "gifs", "stickers")
    )


def render_filters_picker(
    source_title: str,
    filters: dict[str, bool],
    *,
    schedule_id: int | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    f = db.normalize_auto_backup_filters(filters)
    text_only_on = _is_text_only(f)
    safe_src = _esc(source_title)
    summary = auto_backup.format_filters_summary(f)
    prefix = "ab:flt" if schedule_id is None else f"ab:eft:{int(schedule_id)}"

    text = (
        "🎛 <b>انتخاب محتوای بکاپ خودکار</b>\n\n"
        f"📌 مبدأ: <b>\u2068{safe_src}\u2069</b>\n"
        f"📋 ترکیب فعلی: <b>{summary}</b>\n\n"
        "<i>در حالت «فقط چت (متن)» یک فایل سبک HTML و در صورت انتخاب رسانه فایل ZIP (با سقف ۱۵ مگابایت هر فایل و ۴۵ مگابایت کل) ارسال می‌شود.</i>"
    )
    def _chk(flag: bool) -> str:
        return "✅" if flag else "⬜"

    rows = [
        [
            styled_button(f"{_chk(text_only_on)} 📝 فقط چت (متن)", callback_data=f"{prefix}:text_only"),
            styled_button(f"{_chk(f['text'])} 💬 متن", callback_data=f"{prefix}:text"),
        ],
        [
            styled_button(f"{_chk(f['photos'])} 🖼 عکس‌ها", callback_data=f"{prefix}:photos"),
            styled_button(f"{_chk(f['videos'])} 🎬 ویدیوها", callback_data=f"{prefix}:videos"),
        ],
        [
            styled_button(f"{_chk(f['gifs'])} 🎞 گیف‌ها", callback_data=f"{prefix}:gifs"),
            styled_button(f"{_chk(f['stickers'])} 🎭 استیکرها", callback_data=f"{prefix}:stickers"),
        ],
    ]
    if schedule_id is None:
        rows.append([styled_button("✅ تایید و ادامه", callback_data="ab:flt_ok", style="success")])
        rows.append([styled_button("❌ انصراف", callback_data="ab:wiz_cancel", style="danger")])
    else:
        rows.append([styled_button("🔙 بازگشت به تنظیمات بکاپ", callback_data=f"ab:det:{int(schedule_id)}")])
    return text, InlineKeyboardMarkup(rows)


def _toggle_filter_flag(current: dict, flag: str) -> tuple[dict[str, bool], str]:
    f = db.normalize_auto_backup_filters(current)
    if flag == "text_only":
        return (
            {"text": True, "photos": False, "videos": False, "gifs": False, "stickers": False},
            "📝 حالت فقط متن انتخاب شد.",
        )
    if flag not in ("text", "photos", "videos", "gifs", "stickers"):
        return f, ""
    new_val = not bool(f.get(flag, False))
    f[flag] = new_val
    if not any(f.values()):
        f["text"] = True
        return f, "⚠️ حداقل یک نوع محتوا باید فعال باشد؛ متن فعال ماند."
    return f, ""


def render_schedule_detail(
    sched: dict,
    *,
    banner: str | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    sid = int(sched["id"])
    src_esc = _esc(sched.get("source_title") or sched.get("source_chat_id"))
    if sched.get("dest_chat_id") is not None:
        dst_label = _esc(sched.get("dest_title") or sched.get("dest_chat_id"))
    else:
        dst_label = "💾 مسیر ذخیره پیش‌فرض (پیام‌های ذخیره‌شده)"

    is_active = bool(sched.get("is_active", True))
    status_lbl = "🟢 فعال" if is_active else "⏸ متوقف"
    int_lbl = auto_backup.format_interval_label(int(sched.get("interval_hours") or 24))
    flt_lbl = auto_backup.format_filters_summary(sched.get("filters_json"))
    last_id = int(sched.get("last_msg_id") or 0)
    last_run_lbl = auto_backup.format_tehran_dt(sched.get("last_run_at"))
    next_run_lbl = auto_backup.format_tehran_dt(sched.get("next_run_at")) if is_active else "متوقف"
    fail_cnt = int(sched.get("fail_count") or 0)

    lines: list[str] = []
    if banner:
        lines.append(banner)
        lines.append("")
    lines.extend([
        "💾 <b>جزئیات بکاپ خودکار VIP</b>",
        "",
        f"• 📌 <b>مبدأ:</b> \u2068{src_esc}\u2069 (<code>{int(sched['source_chat_id'])}</code>)",
        f"• 📂 <b>مقصد:</b> \u2068{dst_label}\u2069",
        f"• 🚦 <b>وضعیت:</b> {status_lbl}",
        f"• ⏰ <b>بازه زمانی:</b> {int_lbl}",
        f"• 🎛 <b>محتوا:</b> {flt_lbl}",
        f"• 🔖 <b>آخرین آیدی پیام:</b> <code>{last_id}</code>",
        f"• 🕒 <b>آخرین اجرا:</b> <code>{last_run_lbl}</code>",
        f"• 🗓 <b>اجرای بعدی:</b> <code>{next_run_lbl}</code>",
    ])
    if fail_cnt > 0:
        err_esc = _esc(sched.get("last_error") or "خطای موقت")
        lines.append(f"• ⚠️ <b>تعداد خطای متوالی:</b> <code>{fail_cnt}</code> ({err_esc})")

    tog_label = "⏸ توقف موقت" if is_active else "▶️ فعال‌سازی"
    rows = [
        [
            styled_button(tog_label, callback_data=f"ab:tog:{sid}"),
            styled_button("▶️ اجرای الان", callback_data=f"ab:run:{sid}", style="primary"),
        ],
        [
            styled_button("📅 تغییر بازه", callback_data=f"ab:ei:{sid}"),
            styled_button("🎛 تغییر فیلترها", callback_data=f"ab:ef:{sid}"),
        ],
        [styled_button("📂 تغییر مقصد", callback_data=f"ab:edest:{sid}")],
        [styled_button("🗑 حذف بکاپ", callback_data=f"ab:del:{sid}", style="danger")],
        [
            styled_button("🔙 بازگشت به لیست", callback_data="ab:list"),
            styled_button("🏠 منوی اصلی", callback_data="back_main"),
        ],
    ]
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def send_ab_source_picker_prompt(
    bot,
    chat_id: int,
    *,
    fallback_msg=None,
) -> None:
    text = (
        "📌 <b>انتخاب مبدأ بکاپ خودکار</b>\n\n"
        "فقط <b>چت خصوصی (پی‌وی)</b> یا <b>کانال</b> را از دکمه‌های پایین انتخاب کن:"
    )
    kb = build_auto_backup_source_picker_keyboard()
    if bot is not None and callable(getattr(bot, "send_message", None)):
        await bot.send_message(chat_id=int(chat_id), text=text, parse_mode="HTML", reply_markup=kb)
    elif fallback_msg is not None:
        await fallback_msg.reply_text(text, parse_mode="HTML", reply_markup=kb)


async def send_ab_dest_picker_prompt(
    bot,
    chat_id: int,
    *,
    source_title: str,
    fallback_msg=None,
) -> None:
    text = (
        "📂 <b>انتخاب مقصد فایل بکاپ</b>\n\n"
        f"📌 مبدأ: <b>\u2068{_esc(source_title)}\u2069</b>\n\n"
        "مقصد را از دکمه‌های پایین انتخاب کن، یا «<b>💾 مسیر ذخیره پیش‌فرض</b>» را بزن:"
    )
    kb = build_auto_backup_dest_picker_keyboard()
    if bot is not None and callable(getattr(bot, "send_message", None)):
        await bot.send_message(chat_id=int(chat_id), text=text, parse_mode="HTML", reply_markup=kb)
    elif fallback_msg is not None:
        await fallback_msg.reply_text(text, parse_mode="HTML", reply_markup=kb)


async def finalize_ab_destination(
    msg,
    context: ContextTypes.DEFAULT_TYPE,
    user: dict,
    dest_chat_id: int | None,
    dest_title: str,
) -> None:
    """ثبت نهایی مقصد (ساخت زمان‌بندی جدید یا ویرایش مقصد زمان‌بندی موجود)."""
    ud = getattr(context, "user_data", None)
    if not isinstance(ud, dict):
        return
    uid = int(user["id"])
    edit_sid = ud.get("ab_edit_dest_id")

    if edit_sid is not None:
        sid = int(edit_sid)
        try:
            updated = await db.update_auto_backup_schedule(
                sid,
                uid,
                dest_chat_id=dest_chat_id,
                dest_title=str(dest_title or "")[:255],
            )
        except ValueError as exc:
            if str(exc) == "same_source_and_dest":
                await msg.reply_text(
                    "❌ مبدأ و مقصد نمی‌توانند یکسان باشند. مقصد دیگری انتخاب کن یا «❌ انصراف» را بزن."
                )
                return
            raise
        clear_auto_backup_fsm(ud)
        if updated is None:
            await msg.reply_text("❌ این زمان‌بندی پیدا نشد.", reply_markup=ReplyKeyboardRemove())
            return
        await msg.reply_text(
            f"✅ <b>مقصد بکاپ به‌روزرسانی شد:</b> \u2068{_esc(dest_title)}\u2069",
            parse_mode="HTML",
            reply_markup=ReplyKeyboardRemove(),
        )
        txt, kb = render_schedule_detail(updated)
        await msg.reply_text(txt, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
        return

    wiz = ud.get("ab_wizard") or {}
    src_id = wiz.get("source_chat_id")
    src_title = wiz.get("source_title") or str(src_id or "")
    if src_id is None:
        clear_auto_backup_fsm(ud)
        await msg.reply_text(
            "⏱ اطلاعات ویزارد منقضی شده؛ دوباره از بخش «💾 بکاپ خودکار» اقدام کن.",
            reply_markup=ReplyKeyboardRemove(),
        )
        return

    interval_hours = int(wiz.get("interval_hours") or 24)
    filters = wiz.get("filters")
    try:
        created = await db.create_auto_backup_schedule(
            uid,
            source_chat_id=int(src_id),
            source_title=str(src_title)[:255],
            dest_chat_id=dest_chat_id,
            dest_title=str(dest_title or "")[:255],
            interval_hours=interval_hours,
            filters=filters,
        )
    except ValueError as exc:
        reason = str(exc)
        if reason == "same_source_and_dest":
            await msg.reply_text(
                "❌ مبدأ و مقصد نمی‌توانند یکسان باشند. مقصد دیگری انتخاب کن یا «💾 مسیر ذخیره پیش‌فرض» / «❌ انصراف» را بزن."
            )
            return
        clear_auto_backup_fsm(ud)
        msg_map = {
            "duplicate_source": "⚠️ برای این مبدأ قبلاً بکاپ خودکار ثبت شده است.",
            "max_active_schedules": "⚠️ سقف ۳ بکاپ خودکار فعال پر شده است.",
            "invalid_interval": "❌ بازه زمانی انتخاب‌شده معتبر نیست.",
        }
        await msg.reply_text(
            msg_map.get(reason, "❌ ثبت زمان‌بندی انجام نشد."),
            reply_markup=ReplyKeyboardRemove(),
        )
        return

    clear_auto_backup_fsm(ud)
    await msg.reply_text(
        f"✅ <b>بکاپ خودکار ثبت شد:</b> \u2068{_esc(src_title)}\u2069",
        parse_mode="HTML",
        reply_markup=ReplyKeyboardRemove(),
    )
    txt, kb = render_schedule_detail(created, banner="🎉 <b>بکاپ خودکار با موفقیت ساخته شد!</b>")
    await msg.reply_text(txt, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


async def cb_auto_backup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """مسیریاب مرکزی دکمه‌های `ab:*` با گارد VIP اکید."""
    q = update.callback_query
    if not q or not q.data or not q.data.startswith("ab:"):
        return

    from bot.handlers import get_or_create_user

    try:
        user = await get_or_create_user(update)
    except Exception as exc:
        logger.error(f"ab user lookup failed: {exc}")
        await q.answer("❌ خطا در خواندن حساب کاربری", show_alert=True)
        return

    ud = getattr(context, "user_data", None)
    if not db.is_active_vip(user):
        clear_auto_backup_fsm(ud)
        await q.answer(VIP_ONLY_ALERT_TEXT, show_alert=True)
        return

    parts = q.data.split(":")
    action = parts[1] if len(parts) > 1 else "list"
    uid = int(user["id"])
    chat_id = (
        getattr(getattr(q, "message", None), "chat_id", None)
        or (update.effective_user.id if update.effective_user else 0)
    )
    chat_type = getattr(
        getattr(update, "effective_chat", None) or getattr(getattr(q, "message", None), "chat", None),
        "type",
        None,
    )

    # هر بازگشتی به لیست یا جزئیات، کیبورد انتخابگر باز احتمالی را جمع کند
    if action in ("list", "wiz_cancel", "det") and isinstance(ud, dict):
        if clear_auto_backup_fsm(ud):
            await dismiss_reply_picker(getattr(context, "bot", None), chat_id)

    if action in ("list", "wiz_cancel"):
        await q.answer()
        schedules = await db.list_auto_backup_schedules(uid)
        txt, kb = _render_list_view(schedules)
        await _edit(q, txt, kb)
        return

    if action == "add":
        if chat_type is not None and chat_type != "private":
            await q.answer("❌ این عملیات فقط در پی‌وی ربات امکان‌پذیر است.", show_alert=True)
            return
        active_cnt = await db.count_active_auto_backup_schedules(uid)
        if active_cnt >= db.AUTO_BACKUP_MAX_ACTIVE:
            await q.answer(
                f"⚠️ حداکثر {db.AUTO_BACKUP_MAX_ACTIVE} بکاپ خودکار همزمان مجاز است.",
                show_alert=True,
            )
            return
        if isinstance(ud, dict):
            clear_auto_backup_fsm(ud)
            ud["awaiting_ab_src"] = True
            ud["ab_picker_open"] = True
            ud["ab_wizard"] = {"mode": "create"}
        await q.answer()
        await send_ab_source_picker_prompt(
            getattr(context, "bot", None),
            chat_id,
            fallback_msg=getattr(q, "message", None),
        )
        return

    if action == "int":
        wiz = ud.get("ab_wizard") if isinstance(ud, dict) else None
        if not isinstance(wiz, dict) or wiz.get("source_chat_id") is None:
            await q.answer("⏱ این مرحله منقضی شده؛ از لیست دوباره شروع کن.", show_alert=True)
            return
        try:
            hours = int(parts[2])
        except (IndexError, ValueError):
            await q.answer("❌ بازه نامعتبر است.", show_alert=True)
            return
        if hours not in db.AUTO_BACKUP_VALID_INTERVALS:
            await q.answer("❌ بازه نامعتبر است.", show_alert=True)
            return
        wiz["interval_hours"] = hours
        wiz.setdefault("filters", db.normalize_auto_backup_filters(None))
        await q.answer()
        txt, kb = render_filters_picker(str(wiz.get("source_title") or ""), wiz["filters"])
        await _edit(q, txt, kb)
        return

    if action == "flt":
        wiz = ud.get("ab_wizard") if isinstance(ud, dict) else None
        if not isinstance(wiz, dict) or wiz.get("source_chat_id") is None:
            await q.answer("⏱ این مرحله منقضی شده؛ از لیست دوباره شروع کن.", show_alert=True)
            return
        flag = parts[2] if len(parts) > 2 else ""
        new_filters, note = _toggle_filter_flag(wiz.get("filters") or {}, flag)
        wiz["filters"] = new_filters
        await q.answer(note)
        txt, kb = render_filters_picker(str(wiz.get("source_title") or ""), new_filters)
        await _edit(q, txt, kb)
        return

    if action == "flt_ok":
        if chat_type is not None and chat_type != "private":
            await q.answer("❌ این عملیات فقط در پی‌وی ربات امکان‌پذیر است.", show_alert=True)
            return
        wiz = ud.get("ab_wizard") if isinstance(ud, dict) else None
        if not isinstance(wiz, dict) or wiz.get("source_chat_id") is None:
            await q.answer("⏱ این مرحله منقضی شده؛ از لیست دوباره شروع کن.", show_alert=True)
            return
        ud["awaiting_ab_src"] = None
        ud.pop("awaiting_ab_src", None)
        ud["awaiting_ab_dest"] = True
        ud["ab_picker_open"] = True
        ud.pop("ab_edit_dest_id", None)
        await q.answer()
        await send_ab_dest_picker_prompt(
            getattr(context, "bot", None),
            chat_id,
            source_title=str(wiz.get("source_title") or wiz.get("source_chat_id")),
            fallback_msg=getattr(q, "message", None),
        )
        return

    # بقیه اکشن‌ها روی یک schedule مشخص کار می‌کنند
    try:
        sid = int(parts[2])
    except (IndexError, ValueError):
        await q.answer("❌ شناسه بکاپ نامعتبر است.", show_alert=True)
        return

    sched = await db.get_auto_backup_schedule(sid, owner_id=uid)
    if sched is None:
        await q.answer("❌ این زمان‌بندی پیدا نشد.", show_alert=True)
        schedules = await db.list_auto_backup_schedules(uid)
        txt, kb = _render_list_view(schedules)
        await _edit(q, txt, kb)
        return

    if action == "det":
        await q.answer()
        txt, kb = render_schedule_detail(sched)
        await _edit(q, txt, kb)
        return

    if action == "tog":
        want_active = not bool(sched.get("is_active", True))
        try:
            updated = await db.update_auto_backup_schedule(sid, uid, is_active=want_active)
        except ValueError as exc:
            if str(exc) == "max_active_schedules":
                await q.answer(
                    f"⚠️ حداکثر {db.AUTO_BACKUP_MAX_ACTIVE} بکاپ خودکار همزمان مجاز است.",
                    show_alert=True,
                )
                return
            raise
        await q.answer("✅ فعال شد." if want_active else "⏸ موقتاً متوقف شد.")
        txt, kb = render_schedule_detail(updated or sched)
        await _edit(q, txt, kb)
        return

    if action == "run":
        if sid in auto_backup.in_flight_schedule_ids:
            await q.answer("⏳ این بکاپ همین الان در حال اجراست.", show_alert=True)
            return
        cd = auto_backup.manual_run_cooldown_remaining(sched)
        if cd > 0:
            mins = max(1, (cd + 59) // 60)
            await q.answer(
                f"⏳ بین اجراهای دستی ۵ دقیقه فاصله لازم است ({mins} دقیقه صبر کنید).",
                show_alert=True,
            )
            return
        await q.answer("⏳ بکاپ خودکار در حال اجراست…")
        res = await auto_backup.run_schedule(
            sid,
            manual=True,
            bot=getattr(context, "bot", None),
        )
        fresh = await db.get_auto_backup_schedule(sid, owner_id=uid)
        status = res.get("status")
        if status == "vip_expired":
            txt, kb = _render_list_view(await db.list_auto_backup_schedules(uid))
            await _edit(q, VIP_ONLY_ALERT_TEXT, kb)
            return
        if status == "exported":
            banner = f"✅ <b>بکاپ اجرا و ارسال شد:</b> {int(res.get('exported_count') or 0)} پیام ({str(res.get('format') or 'html').upper()})"
        elif status == "no_new_messages":
            banner = "📭 <b>پیام جدیدی مطابق فیلترها پیدا نشد؛</b> نوبت بعدی جلو برده شد."
        elif status == "in_flight":
            banner = "⏳ این بکاپ در حال حاضر در صف اجراست."
        else:
            err_msg = humanize_toast(
                humanize_error(res.get("error"), action="اجرای بکاپ خودکار"),
                fallback="اجرای بکاپ ناموفق بود؛ وضعیت اتصال اکانت را بررسی کنید.",
            )
            banner = f"❌ <b>خطا در اجرا:</b> {_esc(err_msg)}"
        if fresh is not None:
            txt, kb = render_schedule_detail(fresh, banner=banner)
            await _edit(q, txt, kb)
        return

    if action == "ei":
        await q.answer()
        txt, kb = render_interval_picker(
            str(sched.get("source_title") or sched.get("source_chat_id")),
            schedule_id=sid,
        )
        await _edit(q, txt, kb)
        return

    if action == "eint":
        try:
            hours = int(parts[3])
        except (IndexError, ValueError):
            await q.answer("❌ بازه نامعتبر است.", show_alert=True)
            return
        if hours not in db.AUTO_BACKUP_VALID_INTERVALS:
            await q.answer("❌ بازه نامعتبر است.", show_alert=True)
            return
        updated = await db.update_auto_backup_schedule(sid, uid, interval_hours=hours)
        await q.answer("✅ بازه زمانی ذخیره شد.")
        txt, kb = render_schedule_detail(updated or sched)
        await _edit(q, txt, kb)
        return

    if action == "ef":
        await q.answer()
        txt, kb = render_filters_picker(
            str(sched.get("source_title") or sched.get("source_chat_id")),
            sched.get("filters_json") or {},
            schedule_id=sid,
        )
        await _edit(q, txt, kb)
        return

    if action == "eft":
        flag = parts[3] if len(parts) > 3 else ""
        new_filters, note = _toggle_filter_flag(sched.get("filters_json") or {}, flag)
        updated = await db.update_auto_backup_schedule(sid, uid, filters=new_filters)
        await q.answer(note or "✅ فیلتر به‌روزرسانی شد.")
        txt, kb = render_filters_picker(
            str((updated or sched).get("source_title") or sched.get("source_chat_id")),
            new_filters,
            schedule_id=sid,
        )
        await _edit(q, txt, kb)
        return

    if action == "edest":
        if chat_type is not None and chat_type != "private":
            await q.answer("❌ این عملیات فقط در پی‌وی ربات امکان‌پذیر است.", show_alert=True)
            return
        if isinstance(ud, dict):
            clear_auto_backup_fsm(ud)
            ud["awaiting_ab_dest"] = True
            ud["ab_picker_open"] = True
            ud["ab_edit_dest_id"] = sid
        await q.answer()
        await send_ab_dest_picker_prompt(
            getattr(context, "bot", None),
            chat_id,
            source_title=str(sched.get("source_title") or sched.get("source_chat_id")),
            fallback_msg=getattr(q, "message", None),
        )
        return

    if action == "del":
        await q.answer()
        src_esc = _esc(sched.get("source_title") or sched.get("source_chat_id"))
        kb = InlineKeyboardMarkup([
            [
                styled_button("✅ تایید حذف", callback_data=f"ab:delc:{sid}", style="danger"),
                styled_button("❌ انصراف", callback_data=f"ab:det:{sid}"),
            ]
        ])
        await _edit(
            q,
            f"⚠️ <b>تایید حذف بکاپ خودکار</b>\n\n"
            f"📌 مبدأ: <b>\u2068{src_esc}\u2069</b>\n\n"
            "آیا از حذف دائمی این زمان‌بندی مطمئن هستید؟",
            kb,
        )
        return

    if action == "delc":
        await db.delete_auto_backup_schedule(sid, uid)
        await q.answer("🗑 بکاپ خودکار حذف شد.")
        schedules = await db.list_auto_backup_schedules(uid)
        txt, kb = _render_list_view(schedules)
        await _edit(q, txt, kb)
        return

    await q.answer()
