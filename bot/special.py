"""
⭐ قابلیت‌های ویژه — بخش جدید پنل ربات.

این‌جا «قابلیت‌های خاص» جمع می‌شوند. برای شروع، فقط «🏷 شناسنامه‌ی گروه و
کانال» این‌جاست (همان قابلیت «مالک» که قبلاً فقط با دستور `.مالک` در دسترس
بود). بعداً هر قابلیت خاص دیگری هم به همین منو اضافه می‌شود.

مسیر حرکت کاربر:
    منوی اصلی → «⭐ قابلیت‌های ویژه»      (callback: sp:menu)
      → «🏷 شناسنامه‌ی گروه و کانال»      (callback: sp:own)
        → «📢 کانال‌ها» / «👥 گروه‌ها»     (callback: sp:l:ch:0 / sp:l:gr:0)
          → انتخاب یک چت                  (callback: sp:p:{idx})
            → کارت اطلاعات + مالک + دکمه‌های دامپ و لیسن

قاعده‌های طراحی (رعایت‌شده):
  • لیست چت‌ها از همان منبع «دامپ» (core.forwarder.load_dialogs) می‌آید؛ پس
    کش مشترک است، اسکن تکراری زده نمی‌شود و تجربه‌ی صفحه‌بندی یکسان است.
  • در «کارت» هیچ درخواست اضافه‌ای برای پیدا کردن دوباره‌ی چت زده نمی‌شود
    (entity از قبل در حافظه است → chat_owner_from_entity).
  • مالک فقط وقتی خوانده می‌شود که یک چت انتخاب شده باشد (نه برای کل لیست).
  • دکمه‌ی «دامپ» کاربر را به همان جریان فوروارد موجود وصل می‌کند و دکمه‌ی
    «لیسن» یک مسیر مانیتور واقعی می‌سازد و پلاگین را در لحظه روشن می‌کند.
"""

from __future__ import annotations

import html
import logging

from telegram import InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from bot.ui_theme import styled_button
from core.error_messages import humanize_error, humanize_toast

logger = logging.getLogger("special")

PER_PAGE = 8                      # مثل لیست دامپ
STATE_KEY = "sp"                  # وضعیت کوتاه هر کاربر (صفحه/نوع لیست)
KIND_LABEL = {"ch": "📢 کانال‌ها", "gr": "👥 گروه‌ها"}
KIND_MATCH = {"ch": "channel", "gr": "group"}
KIND_OF = {"channel": "ch", "group": "gr"}


def _esc(v) -> str:
    return html.escape(str(v or ""))


def _short(name: str, limit: int = 34) -> str:
    name = (name or "").strip() or "—"
    return name if len(name) <= limit else name[: limit - 1] + "…"


def _state(context: ContextTypes.DEFAULT_TYPE) -> dict:
    st = context.user_data.get(STATE_KEY)
    if not st:
        st = {"page": 0, "kind": "ch", "idx": None}
        context.user_data[STATE_KEY] = st
    return st


# ═══════════════════════════════════
# کیبوردها
# ═══════════════════════════════════


_SPECIAL_CARD_SPECS: dict[str, tuple[str, str, str, str, str]] = {
    "translate": (
        "🌐 ترجمه هوشمند",
        "save",
        "ترجمه‌ی فوری هر متن یا پیام ریپلای‌شده با دکمه انتخاب زبان.",
        "نمونه: <code>.ترجمه سلام دنیا</code>\n• یا روی پیام ریپلای کن و بفرست: <code>.ترجمه</code>",
        "🌐 ترجمه هوشمند",
    ),
    "ai_prompt": (
        "🤖 پرامپت مستقیم AI",
        "ai",
        "گفت‌وگوی مستقیم با هوش مصنوعی روی متن، ریپلای، عکس یا ویس با حافظه‌ی جداگانه برای هر چت.",
        "نمونه: <code>.پرامپت خلاصه‌ش کن</code>\n• گفت‌وگوی تازه: <code>.پرامپت جدید</code>",
        "🤖 پرامپت مستقیم AI",
    ),
    "mute_user": (
        "🔇 سکوت کاربر",
        "mute",
        "حذف خودکار و بی‌صدای پیام‌های کاربر هدف در چت مشخص همراه دکمه لغو سریع در پی‌وی ربات.",
        "نمونه: <code>.سکوت</code> (ریپلای یا آیدی)\n• لغو سریع: <code>.سکوت حذف</code> · لیست: <code>.سکوت لیست</code>",
        "🔇 سکوت کاربر",
    ),
    "whisper": (
        "🤫 نجوا (.نجوا)",
        "user",
        "ارسال پیام محرمانه در گروه یا پی‌وی که فقط گیرنده‌ی انتخاب‌شده می‌تواند آن را باز کند و بخواند.",
        "نمونه (ریپلای): <code>.نجوا سلام!</code>\n• با یوزرنیم: <code>.نجوا سلام @username</code>\n• اینلاین: تایپ <code>@selfer_pro_bot متن</code>",
        "🤫 نجوا (.نجوا)",
    ),
    "reminder": (
        "⏰ یادآور هوشمند",
        "save",
        "ثبت یادآور با متن فارسی یا تقویم شیشه‌ای جلالی بدون شلوغ شدن چت.",
        "نمونه: <code>.یادم بیار ۳۰ دقیقه دیگه تماس</code>\n• لیست یادآورها: <code>.یادآورها</code>",
        "⏰ یادآور هوشمند",
    ),
    "user_info": (
        "👤 استعلام کاربر (.کاربر)",
        "user",
        "دریافت کارت پروفایل و اطلاعات کاربر به پی‌وی ربات، یا استخراج فرستنده پیام فورواردی در پیام‌های ذخیره‌شده.",
        "نمونه: <code>.کاربر</code> (روی ریپلای یا آیدی/یوزرنیم)\n• لیست سوابق: <code>.کاربر سابقه</code>",
        "👤 استعلام کاربر (.کاربر)",
    ),
    "save_from_link": (
        "📥 ذخیره از لینک",
        "save",
        "دانلود و ذخیره پیام یا آلبوم از لینک تلگرام حتی در کانال‌های با فوروارد بسته (به شرط عضویت).",
        "نمونه: <code>.ذخیره https://t.me/channel/123</code>",
        "📥 ذخیره از لینک",
    ),
    "sticker_convert": (
        "🎨 تبدیل استیکر",
        "save",
        "تبدیل استیکرهای ثابت و متحرک به عکس یا گیف با یک دستور.",
        "نمونه: روی استیکر ریپلای کن و بفرست: <code>.استیکر</code>",
        "🎨 تبدیل استیکر",
    ),
    "inline_games": (
        "🎮 بازی‌های گروهی و شرطی",
        "fun",
        "اجرای بازی‌های گروهی عادی و شرطی سکه داخل هر چت با @selfer_pro_bot یا دستور <code>.بازی</code>.",
        "نمونه: <code>.بازی</code>\n• بازی‌های عادی: <code>.جاسوس</code> · <code>.جرات</code> · <code>.دوز</code> · <code>.سنگ</code> · <code>.اسم فامیل</code>",
        "🎮 بازی‌های گروهی و شرطی",
    ),
    "joiner": (
        "🔗 جوینر خودکار (.جوینر)",
        "save",
        "عضویت خودکار در کانال‌ها و گروه‌های قفل جوین ربات‌ها، کلیک دکمه تایید، لفت زمان‌بندی‌شده و ذخیره‌ی اختیاری محتوا.",
        "نمونه: <code>.جوینر</code> · <code>.جوینر لفت ۱۰</code> · <code>.جوینر لغو</code>",
        "🔗 جوینر خودکار (.جوینر)",
    ),
    "channel_monitor": (
        "📡 مانیتور خودکار (.مانیتور)",
        "monitor",
        "کپی خودکار پیام‌های جدید از کانال، گروه یا ربات منبع به مقصد دلخواه شما با پشتیبانی از انتخابگر مستقیم تلگرام.",
        "نمونه: <code>.مانیتور @source @dest</code> · <code>.لیست مانیتور</code>",
        "📡 مانیتور خودکار (.مانیتور)",
    ),
}

_SPECIAL_CARD_ORDER: tuple[str, ...] = (
    "translate",
    "ai_prompt",
    "mute_user",
    "whisper",
    "joiner",
    "channel_monitor",
    "reminder",
    "user_info",
    "save_from_link",
    "sticker_convert",
    "inline_games",
)


def special_home_kb(
    *,
    user_info_ok: bool = True,
    forward_ok: bool = False,
    vip_backup_ok: bool = False,
    cards: list[tuple[str, str, bool]] | None = None,
) -> InlineKeyboardMarkup:
    """منوی خانه‌ی «قابلیت‌های ویژه» — اکشن‌های مستقیم + کارت‌های هوشمند قابلیت‌های غیرسوئیچی."""
    rows: list[list] = []
    if user_info_ok:
        rows.append([styled_button("🏷 شناسنامه‌ی گروه و کانال", callback_data="sp:own", style="primary")])
    if forward_ok:
        rows.append([styled_button("📥 فوروارد محتوا", callback_data="fwd_start", style="primary")])
    if vip_backup_ok:
        rows.append([styled_button("💾 بکاپ خودکار", callback_data="ab:list", style="primary")])
    rows.append([styled_button("🎟 چالش کارت", callback_data="sp:cc:home", style="primary")])

    card_list = cards if cards is not None else []
    for i in range(0, len(card_list), 2):
        row = []
        for fkey, label, is_locked in card_list[i:i + 2]:
            btn_lbl = f"🔒 {label}" if is_locked else label
            row.append(styled_button(btn_lbl, callback_data=f"sp:card:{fkey}"))
        rows.append(row)

    rows.append([styled_button("🔙 بازگشت", callback_data="back_main")])
    return InlineKeyboardMarkup(rows)


def special_menu_kb() -> InlineKeyboardMarkup:
    """منوی شناسنامه: کانال‌ها / گروه‌ها / بازگشت (خواسته‌ی کاربر)"""
    return InlineKeyboardMarkup([
        [styled_button("📢 کانال‌ها", callback_data="sp:l:ch:0"),
         styled_button("👥 گروه‌ها", callback_data="sp:l:gr:0")],
        [styled_button("🔙 بازگشت", callback_data="sp:menu")],
    ])


def special_list_kb(rows: list[tuple[int, str]], page: int, pages: int,
                    kind: str, has_any: bool) -> InlineKeyboardMarkup:
    """لیست چت‌ها — دقیقاً مثل لیست دامپ (آیکن + نام + صفحه‌بندی)"""
    buttons: list[list] = []
    if not rows:
        buttons.append([styled_button("📭 چیزی پیدا نشد",
                                      callback_data="sp:noop")])
    for idx, icon, name in rows:
        buttons.append([styled_button(
            f"{icon} {_short(name)}", callback_data=f"sp:p:{idx}")])

    nav = []
    if page > 0:
        nav.append(styled_button("⬅️ قبلی", callback_data=f"sp:l:{kind}:{page - 1}"))
    nav.append(styled_button(f"{page + 1}/{pages}", callback_data="sp:noop"))
    if page + 1 < pages:
        nav.append(styled_button("بعدی ➡️", callback_data=f"sp:l:{kind}:{page + 1}"))
    buttons.append(nav)

    other = "gr" if kind == "ch" else "ch"
    if has_any:
        buttons.append([styled_button(
            f"🔁 دیدن {KIND_LABEL[other]}", callback_data=f"sp:l:{other}:0")])
    buttons.append([styled_button("🔙 بازگشت", callback_data="sp:own")])
    return InlineKeyboardMarkup(buttons)


def special_card_kb(
    idx: int,
    kind: str,
    page: int,
    owner_id: int | None,
    username: str | None,
    *,
    show_forward: bool = True,
    show_monitor: bool = True,
) -> InlineKeyboardMarkup:
    """دکمه‌های کارت: دامپ، لیسن، پروفایل مالک، بازگشت (به همان صفحه)"""
    buttons: list[list] = []
    act_row = []
    if show_forward:
        act_row.append(styled_button("📥 دامپ این چت", callback_data=f"sp:f:{idx}", style="primary"))
    if show_monitor:
        act_row.append(styled_button("👂 لیسن (مانیتور)", callback_data=f"sp:m:{idx}", style="primary"))
    if act_row:
        buttons.append(act_row)
    row = []
    if owner_id:
        row.append(styled_button("👤 پروفایل مالک",
                                 callback_data=f"u:card:{owner_id}"))
    if username:
        row.append(styled_button("🔗 باز کردن",
                                 url=f"https://t.me/{username}"))
    if row:
        buttons.append(row)
    buttons.append([styled_button(
        "🔙 بازگشت به لیست", callback_data=f"sp:l:{kind}:{page}")])
    return InlineKeyboardMarkup(buttons)


def special_monitor_kb(idx: int, has_target: bool) -> InlineKeyboardMarkup:
    """انتخاب مقصد برای «لیسن»"""
    rows = [[styled_button("💾 پیام‌های ذخیره‌شده",
                           callback_data=f"sp:mg:{idx}:saved", style="primary")]]
    if has_target:
        rows.append([styled_button("📂 مسیر ذخیره",
                                   callback_data=f"sp:mg:{idx}:target")])
    rows.append([styled_button("🔙 بازگشت", callback_data=f"sp:p:{idx}")])
    return InlineKeyboardMarkup(rows)


# ═══════════════════════════════════
# ابزارهای مشترک
# ═══════════════════════════════════


async def _edit(query, text: str, kb=None) -> None:
    try:
        await query.edit_message_text(text, reply_markup=kb,
                                      parse_mode="HTML",
                                      disable_web_page_preview=True)
    except BadRequest as e:
        if "not modified" in str(e).lower():
            try:
                await query.answer("✅ اطلاعات به‌روز است.")
            except Exception:
                pass
            return
        logger.debug(f"sp edit failed: {e}")
        try:
            await query.message.reply_text(text, reply_markup=kb,
                                           parse_mode="HTML")
        except Exception:
            pass
    except Exception as e:                          # noqa: BLE001
        logger.debug(f"sp edit failed: {e}")
        try:
            await query.message.reply_text(text, reply_markup=kb,
                                           parse_mode="HTML")
        except Exception:
            pass


async def _dialogs(user_id: int, force: bool = False) -> list[dict]:
    """لیست چت‌ها از همان منبع دامپ (کش مشترک)"""
    from core import forwarder
    return await forwarder.load_dialogs(user_id, force=force)


def _filter(items: list[dict], kind_code: str) -> list[tuple[int, dict]]:
    """(ایندکس اصلی، آیتم) برای کانال‌ها یا گروه‌ها"""
    want = KIND_MATCH.get(kind_code, "channel")
    return [(i, it) for i, it in enumerate(items) if it.get("kind") == want]


async def _plugin(user_id: int):
    """پلاگین کاربر_info (کارت مالک آن‌جاست)"""
    from core.plugin_manager import get_active_plugins
    try:
        return get_active_plugins(user_id).get("user_info")
    except Exception as e:                          # noqa: BLE001
        logger.debug(f"user_info plugin lookup failed: {e}")
        return None


async def _resolve_special_home_cards(
    user_id: int,
    allowed: set[str] | frozenset[str],
) -> tuple[list[tuple[str, str, bool]], int]:
    """فهرست کارت‌های قابل نمایش در قابلیت‌های ویژه (فعال یا قفل سکه‌ای؛ مخفی روی سطح/مسدود)."""
    from core import entitlements

    cards: list[tuple[str, str, bool]] = []
    for fkey in _SPECIAL_CARD_ORDER:
        btn_label = _SPECIAL_CARD_SPECS[fkey][4]
        if fkey == "reminder":
            cards.append((fkey, btn_label, False))
            continue
        if fkey in allowed:
            cards.append((fkey, btn_label, False))
            continue
        try:
            detail = await entitlements.get_feature_resolution_detail(int(user_id), fkey)
        except Exception:
            detail = {"allowed": False, "source": "error"}
        if detail.get("allowed"):
            cards.append((fkey, btn_label, False))
        elif detail.get("source") == "point_locked":
            cards.append((fkey, btn_label, True))

    visible_total = len(cards) + (1 if "user_info" in allowed else 0) + (1 if "forward_channel" in allowed else 0)
    return cards, visible_total


async def _render_joiner_settings(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    """رندر کارت تنظیمات جوینر خودکار (ذخیره خودکار، مقصد ذخیره، لفت‌های در انتظار)."""
    from database import db

    entry = await db.get_feature_entry(int(user_id), "joiner")
    cfg = (entry or {}).get("config_json") if isinstance((entry or {}).get("config_json"), dict) else {}
    auto_save = bool(cfg.get("auto_save", False))

    tgt = await db.get_storage_target(int(user_id), "joiner")
    if not tgt or tgt.get("target_type") == "saved":
        dest_label = "💾 پیام‌های ذخیره‌شده"
    else:
        raw_title = str(tgt.get("target_title") or "").strip()
        raw_id = tgt.get("target_id")
        dest_label = f"📢 {raw_title}" if raw_title else f"📢 {raw_id}"

    pending = await db.count_pending_joiner_leaves(int(user_id))
    auto_lbl = "✅ روشن" if auto_save else "❌ خاموش"

    text = (
        "⚙️ <b>تنظیمات جوینر خودکار</b>\n\n"
        f"• 📤 <b>ذخیره خودکار محتوا:</b> {auto_lbl}\n"
        f"• 📂 <b>مقصد ذخیره:</b> {_esc(dest_label)}\n"
        f"• ⏳ <b>لفت‌های در انتظار:</b> <code>{pending}</code>\n\n"
        "<i>با روشن کردن ذخیره خودکار، فایل/ویدیوی دریافت‌شده از ربات پس از تایید، خودکار (حتی در ربات‌های با فوروارد بسته) به مقصد ذخیره ارسال می‌شود.</i>"
    )
    rows: list[list] = [
        [styled_button(
            f"📤 ذخیره خودکار: {auto_lbl}",
            callback_data="sp:jn:tog",
            style="success" if auto_save else None,
        )],
        [
            styled_button("💾 پیام‌های ذخیره‌شده", callback_data="sp:jn:dst_saved"),
            styled_button("📌 تعیین مقصد دلخواه", callback_data="sp:jn:dst_custom"),
        ],
    ]
    if pending > 0:
        rows.append([
            styled_button(f"🛑 لغو لفت‌های خودکار ({pending})", callback_data="sp:jn:can", style="danger")
        ])
    rows.append([styled_button("🔙 بازگشت به جوینر", callback_data="sp:card:joiner")])
    return text, InlineKeyboardMarkup(rows)


async def _handle_special_card(
    query,
    user_id: int,
    card_key: str,
    allowed: set[str] | frozenset[str],
    *,
    is_admin: bool = False,
) -> None:
    """رندر کارت هوشمند یک قابلیت غیرسوئیچی همراه وضعیت زنده و دکمه‌های بدون بن‌بست."""
    spec = _SPECIAL_CARD_SPECS.get(card_key)
    if spec is None:
        await query.answer("❌ قابلیت نامعتبر است.", show_alert=True)
        return

    title, help_sec, desc, example_txt, _btn = spec
    if card_key == "reminder":
        is_active = True
        is_point_locked = False
        cost = 0
    else:
        from core import entitlements
        detail = await entitlements.get_feature_resolution_detail(int(user_id), card_key)
        is_active = bool(detail.get("allowed"))
        is_point_locked = (not is_active) and (detail.get("source") == "point_locked")
        cost = int(detail.get("unlock_cost_points") or 0)
        if not is_active and not is_point_locked:
            await query.answer("⛔ این قابلیت در سطح فعلی تو در دسترس نیست.", show_alert=True)
            return

    status_line = (
        "✅ <b>وضعیت:</b> فعال روی حساب تو"
        if is_active
        else f"🔒 <b>وضعیت:</b> قفل در فروشگاه (🪙 <code>{cost:,}</code> سکه)"
    )
    extra_lines = ""
    if card_key == "joiner" and is_active:
        from database import db
        j_entry = await db.get_feature_entry(int(user_id), "joiner")
        j_cfg = (j_entry or {}).get("config_json") if isinstance((j_entry or {}).get("config_json"), dict) else {}
        j_auto = "✅ روشن" if bool(j_cfg.get("auto_save", False)) else "❌ خاموش"
        j_tgt = await db.get_storage_target(int(user_id), "joiner")
        if not j_tgt or j_tgt.get("target_type") == "saved":
            j_dest = "پیام‌های ذخیره‌شده"
        else:
            j_dest = str(j_tgt.get("target_title") or j_tgt.get("target_id") or "سفارشی")
        j_pend = await db.count_pending_joiner_leaves(int(user_id))
        extra_lines = (
            f"\n\n• ذخیره خودکار: <b>{j_auto}</b>"
            f"\n• مقصد: <b>{_esc(j_dest)}</b>"
            f"\n• لفت‌های در انتظار: <code>{j_pend}</code>"
        )
    elif card_key == "channel_monitor" and is_active:
        from database import db
        all_routes = await db.get_all_channel_routes(int(user_id))
        active_cnt = sum(1 for r in all_routes if r.get("is_active", True))
        extra_lines = (
            f"\n\n• مسیرهای ثبت‌شده: <code>{len(all_routes)}</code> "
            f"(فعال: <code>{active_cnt}</code>)"
        )
    card_text = (
        f"<b>{_esc(title)}</b>\n"
        f"{status_line}\n\n"
        f"{_esc(desc)}\n\n"
        f"📌 {example_txt}{extra_lines}"
    )

    rows: list[list] = []
    if is_point_locked:
        rows.append([
            styled_button(f"🛒 خرید از فروشگاه (🪙 {cost:,} سکه)", callback_data="up:shop", style="success")
        ])
    else:
        if card_key == "inline_games":
            rows.append([styled_button("🎮 باز کردن هاب بازی‌ها", callback_data="gm:hub", style="primary")])
        elif card_key == "joiner":
            rows.append([styled_button("⚙️ تنظیمات جوینر", callback_data="sp:jn:menu", style="primary")])
        elif card_key == "channel_monitor":
            rows.append([styled_button("➕ افزودن مسیر (انتخابگر تلگرام)", callback_data="sp:mn:add", style="primary")])
            rows.append([styled_button("⚙️ مدیریت مسیرهای مانیتور", callback_data="sp:mn:menu")])
        from bot import help_content as H
        if H.is_section_visible(help_sec, allowed, is_admin=is_admin):
            rows.append([styled_button("📖 راهنمای کامل", callback_data=f"hlp:{help_sec}:0")])
    rows.append([styled_button("🔙 بازگشت به قابلیت‌های ویژه", callback_data="sp:menu")])

    await query.answer()
    await _edit(query, card_text, kb=InlineKeyboardMarkup(rows))


async def _not_ready(
    query,
    user_id: int,
) -> bool:
    """اکانت وصل نیست؟ پیام روشن + خروج"""
    try:
        await _dialogs(user_id)
        return False
    except ValueError as e:
        msg = ("❌ اکانت متصل نیست. اول از منوی اصلی «🔗 اتصال اکانت» را بزن."
               if str(e) == "account_not_connected"
               else "❌ خواندن لیست چت‌ها ناموفق بود. چند لحظه بعد دوباره امتحان کن.")
        try:
            from core import entitlements
            from database import db
            allowed = await entitlements.get_effective_features(user_id)
            cards, _ = await _resolve_special_home_cards(user_id, allowed)
            u_row = await db.get_user_by_db_id(user_id)
            kb = special_home_kb(
                user_info_ok=("user_info" in allowed),
                forward_ok=("forward_channel" in allowed),
                vip_backup_ok=db.is_active_vip(u_row),
                cards=cards,
            )
        except Exception:
            kb = special_home_kb()
        await _edit(query, msg, kb=kb)
        return True


# ═══════════════════════════════════
# مسیریاب
# ═══════════════════════════════════


async def route_special_callbacks(update: Update,
                                  context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    مسیریاب callback های «sp:*» (⭐ قابلیت‌های ویژه).
    مثل u:/ai: در گروه ۱ ثبت می‌شود و اگر مربوط نبود، سریع رد می‌شود.
    """
    q = update.callback_query
    if not q or not q.data or not q.data.startswith("sp:"):
        return

    from bot.handlers import get_or_create_user

    parts = q.data.split(":")
    action = parts[1] if len(parts) > 1 else "menu"

    try:
        user = await get_or_create_user(update)
    except Exception as e:                          # noqa: BLE001
        logger.error(f"special: user lookup failed: {e}")
        await q.answer("خطا", show_alert=True)
        return

    if action == "noop":
        await q.answer()
        return

    from bot.subscription import is_admin
    from core import entitlements
    from database import db

    allowed = await entitlements.get_effective_features(user["id"])
    tg_id = update.effective_user.id if update.effective_user else 0
    is_adm = is_admin(tg_id)

    sub_jn = parts[2] if (action == "jn" and len(parts) > 2) else ""
    ud = getattr(context, "user_data", None) if context else None
    if isinstance(ud, dict):
        from bot.chat_picker import dismiss_reply_picker

        _chat_id = (
            getattr(getattr(q, "message", None), "chat_id", None)
            or tg_id
        )
        should_dismiss_picker = False
        if not (action == "jn" and sub_jn == "dst_custom"):
            ud.pop("awaiting_joiner_dest", None)
            if ud.pop("joiner_picker_open", None):
                should_dismiss_picker = True
        for _mk in (
            "awaiting_mon_source",
            "awaiting_mon_dest",
            "mon_source_ref",
            "mon_source_title",
            "mon_source_info",
        ):
            ud.pop(_mk, None)
        if ud.pop("mon_picker_open", None):
            should_dismiss_picker = True
        if not (action == "mn" or (action == "card" and len(parts) > 2 and parts[2] == "channel_monitor")):
            ud.pop("mon_back_cb", None)
        from bot.auto_backup_panel import clear_auto_backup_fsm
        if clear_auto_backup_fsm(ud):
            should_dismiss_picker = True
        if should_dismiss_picker:
            await dismiss_reply_picker(getattr(context, "bot", None), _chat_id)

    async def _reject_closed() -> None:
        await q.answer("⛔ این بخش در دسترس نیست.", show_alert=True)
        try:
            from bot.handlers import main_kb_for_user
            from bot.texts import t
            name = (update.effective_user.first_name if update.effective_user else None) or "کاربر"
            session = await db.get_session(user["id"])
            await q.edit_message_text(
                t("welcome", name=name),
                reply_markup=await main_kb_for_user(
                    tg_id, session is not None, db_user_id=user["id"]
                ),
            )
        except Exception:
            pass

    # ── خانه‌ی قابلیت‌های ویژه (`sp:menu` / `sp:home` حتی بدون `user_info` باز است اگر قابلیت ویژه دیگری مجاز باشد) ──
    if action in ("menu", "home"):
        vip_ok = db.is_active_vip(user)
        cards, visible_count = await _resolve_special_home_cards(user["id"], allowed)
        has_acct = False
        if visible_count == 0 and not vip_ok:
            try:
                has_acct = (await db.get_session(user["id"])) is not None
            except Exception:
                has_acct = False
        if not has_acct and visible_count == 0 and not vip_ok:
            await _reject_closed()
            return
        await q.answer()
        await _edit(
            q,
            SPECIAL_HOME_TEXT,
            kb=special_home_kb(
                user_info_ok=("user_info" in allowed),
                forward_ok=("forward_channel" in allowed),
                vip_backup_ok=vip_ok,
                cards=cards,
            ),
        )
        return

    # ── کارت هوشمند قابلیت (`sp:card:<key>`) ──
    if action == "card":
        card_key = parts[2] if len(parts) > 2 else ""
        await _handle_special_card(q, user["id"], card_key, allowed, is_admin=is_adm)
        return

    # ── چالش کارت رایگان و عمومی (`sp:cc:*`) برای همه کاربران (بدون قفل VIP/فروشگاه) ──
    if action == "cc":
        from bot.card_challenge_panel import handle_special_card_challenge_cb
        await handle_special_card_challenge_cb(q, tg_id, parts)
        return

    # ── تنظیمات جوینر خودکار (`sp:jn:*`) ──
    if action == "jn":
        if "joiner" not in allowed:
            await q.answer("⛔ این بخش در دسترس نیست.", show_alert=True)
            return
        sub = parts[2] if len(parts) > 2 else "menu"
        if sub == "menu":
            await q.answer()
            j_txt, j_kb = await _render_joiner_settings(user["id"])
            await _edit(q, j_txt, kb=j_kb)
            return
        if sub == "tog":
            cur_entry = await db.get_feature_entry(user["id"], "joiner")
            cur_cfg = (cur_entry or {}).get("config_json") if isinstance((cur_entry or {}).get("config_json"), dict) else {}
            new_auto = not bool(cur_cfg.get("auto_save", False))
            await db.update_feature_config(
                user["id"],
                "joiner",
                {"auto_save": new_auto},
                is_enabled=True,
            )
            await q.answer(
                "📤 ذخیره‌ی خودکار محتوا روشن شد."
                if new_auto
                else "📤 ذخیره‌ی خودکار محتوا خاموش شد."
            )
            j_txt, j_kb = await _render_joiner_settings(user["id"])
            await _edit(q, j_txt, kb=j_kb)
            return
        if sub == "dst_saved":
            await db.set_storage_target(user["id"], "joiner", "saved")
            await q.answer("💾 مقصد روی پیام‌های ذخیره‌شده تنظیم شد.")
            j_txt, j_kb = await _render_joiner_settings(user["id"])
            await _edit(q, j_txt, kb=j_kb)
            return
        if sub == "dst_custom":
            if context and getattr(context, "user_data", None) is not None:
                context.user_data["awaiting_joiner_dest"] = True
                context.user_data["joiner_picker_open"] = True
            await q.answer()
            await _edit(
                q,
                "📌 <b>تعیین مقصد ذخیره‌ی جوینر</b>\n\n"
                "می‌توانی با دکمه‌های پایین مستقیم از لیست کانال‌ها یا گروه‌هایت انتخاب کنی، "
                "یا آیدی عددی (مثل <code>-1001234567890</code>)، یوزرنیم (<code>@channel</code>) "
                "یا لینک مقصد را بفرستی.\n"
                "برای بازگشت به پیام‌های ذخیره‌شده، کلمه <code>ذخیره</code> یا <code>me</code> بفرست:",
                kb=InlineKeyboardMarkup([
                    [styled_button("❌ انصراف", callback_data="sp:jn:menu", style="danger")]
                ]),
            )
            _bot = getattr(context, "bot", None)
            _chat_id = getattr(getattr(q, "message", None), "chat_id", None) or tg_id
            if _bot is not None and callable(getattr(_bot, "send_message", None)) and _chat_id:
                try:
                    from bot.chat_picker import build_joiner_dest_picker_keyboard

                    await _bot.send_message(
                        chat_id=int(_chat_id),
                        text="👇 برای انتخاب سریع از دکمه‌های زیر استفاده کن یا انصراف بزن:",
                        reply_markup=build_joiner_dest_picker_keyboard(),
                    )
                except Exception as exc:
                    logger.debug(f"joiner reply picker send failed: {exc}")
            return
        if sub == "can":
            pend = await db.count_pending_joiner_leaves(user["id"])
            if pend <= 0:
                await q.answer("🛑 خروج زمان‌بندی‌شده‌ای در انتظار نیست.", show_alert=True)
                j_txt, j_kb = await _render_joiner_settings(user["id"])
                await _edit(q, j_txt, kb=j_kb)
                return
            await q.answer()
            await _edit(
                q,
                "⚠️ <b>تایید لغو لفت‌های خودکار</b>\n\n"
                f"هم‌اکنون <b>{pend}</b> خروج زمان‌بندی‌شده در صف است.\n"
                "آیا مطمئن هستید که می‌خواهید همگی لغو شوند؟",
                kb=InlineKeyboardMarkup([
                    [
                        styled_button("✅ تایید لغو", callback_data="sp:jn:canc", style="danger"),
                        styled_button("❌ انصراف", callback_data="sp:jn:menu", style="primary"),
                    ]
                ]),
            )
            return
        if sub == "canc":
            cancelled = await db.cancel_pending_joiner_leaves(user["id"])
            await q.answer(f"🛑 {cancelled} خروج زمان‌بندی‌شده لغو شد.")
            j_txt, j_kb = await _render_joiner_settings(user["id"])
            await _edit(q, j_txt, kb=j_kb)
            return
        await q.answer("❌ دستور نامعتبر", show_alert=True)
        return

    # ── مدیریت و افزودن مسیر مانیتور از پنل ویژه (`sp:mn:*`) ──
    if action == "mn":
        if "channel_monitor" not in allowed:
            await q.answer("⛔ این بخش در دسترس نیست.", show_alert=True)
            return
        sub = parts[2] if len(parts) > 2 else "menu"
        if isinstance(ud, dict):
            ud["mon_back_cb"] = "sp:card:channel_monitor"
        from bot.handlers import cb_mon_add, cb_monitor_menu

        if sub == "menu":
            await cb_monitor_menu(update, context)
            return
        if sub == "add":
            await cb_mon_add(update, context)
            return
        await q.answer("❌ دستور نامعتبر", show_alert=True)
        return

    if "user_info" not in allowed:
        await _reject_closed()
        return

    # ── منوی شناسنامه (کانال‌ها / گروه‌ها) ──
    if action == "own":
        await q.answer()
        await _edit(q, OWN_MENU_TEXT, kb=special_menu_kb())
        return

    # از این‌جا به بعد همه به لیست چت‌ها نیاز دارند
    if await _not_ready(q, user["id"]):
        return

    # ── لیست کانال‌ها / گروه‌ها ──
    if action == "l":
        st = _state(context)
        kind = parts[2] if len(parts) > 2 and parts[2] in KIND_LABEL else st["kind"]
        page_req = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        await q.answer()

        items = await _dialogs(user["id"])
        filtered = _filter(items, kind)
        pages = max(1, (len(filtered) + PER_PAGE - 1) // PER_PAGE)
        page = max(0, min(page_req, pages - 1))

        st.update({"kind": kind, "page": page})
        chunk = filtered[page * PER_PAGE:(page + 1) * PER_PAGE]

        from core.forwarder import dialog_icon
        has_other = bool(_filter(items, "gr" if kind == "ch" else "ch"))
        rows = [(idx, dialog_icon(it.get("kind")), it.get("name") or "")
                for idx, it in chunk]

        if not filtered:
            text = (f"{KIND_LABEL[kind]}\n\n"
                    "📭 در این دسته چیزی پیدا نشد.\n"
                    "<i>فقط کانال‌ها و گروه‌هایی که اکانتت عضو آن‌هاست این‌جا "
                    "می‌آیند.</i>")
        else:
            text = (f"{KIND_LABEL[kind]} — صفحه {page + 1} از {pages}\n"
                    f"<i>مجموع {len(filtered)} مورد · برای دیدن اطلاعات و مالک، "
                    "روی هرکدام بزن</i>")
        await _edit(q, text, kb=special_list_kb(rows, page, pages, kind, has_other))
        return

    # ── کارت یک چت ──
    if action == "p":
        idx = int(parts[2]) if len(parts) > 2 and parts[2].lstrip("-").isdigit() else None
        plugin = await _plugin(user["id"])
        if plugin is None:
            await q.answer("قابلیت «کاربر» بالا نیامده — ربات را ری‌استارت کن",
                           show_alert=True)
            return
        from core import forwarder
        item = forwarder.get_dialog(user["id"], idx) if idx is not None else None
        if not item:
            await q.answer("لیست قدیمی شده؛ دوباره بازش کن", show_alert=True)
            return
        await q.answer("دارم اطلاعات را می‌خوانم…")

        st = _state(context)
        res = await plugin.chat_owner_from_entity(item.get("entity"), "لیست پنل")
        if not res.get("ok"):
            await q.answer(
                humanize_toast(
                    humanize_error(res.get("reason"), action="دریافت اطلاعات چت"),
                    fallback="اطلاعات این چت پیدا نشد؛ دوباره تلاش کن.",
                ),
                show_alert=True,
            )
            return

        st["idx"] = idx
        # نوع و صفحه را از وضعیت بگیر تا «بازگشت» به همان لیستِ قبلی برگردد
        kind = KIND_OF.get(item.get("kind"), st.get("kind") or "ch")
        page = st.get("page") or 0
        kb = special_card_kb(
            idx,
            kind,
            page,
            res.get("owner_id"),
            getattr(item.get("entity"), "username", None),
            show_forward=("forward_channel" in allowed),
            show_monitor=("channel_monitor" in allowed),
        )
        await _edit(q, res["text"], kb=kb)
        return

    # ── دامپ: وصل شدن به جریان فوروارد موجود ──
    if action == "f":
        if "forward_channel" not in allowed:
            await q.answer("⛔ این بخش در دسترس نیست.", show_alert=True)
            return
        idx = int(parts[2]) if len(parts) > 2 and parts[2].lstrip("-").isdigit() else None
        from core import forwarder
        item = forwarder.get_dialog(user["id"], idx) if idx is not None else None
        if not item:
            await q.answer("لیست قدیمی شده؛ دوباره بازش کن", show_alert=True)
            return

        from bot.forward import _render_dialogs, _state as fwd_state
        fst = fwd_state(context)
        fst.update({
            "src": {"name": item.get("name"), "entity": item.get("entity")},
            "dst": None, "dst_page": 0, "query": "",
            "chat_id": q.message.chat_id, "msg_id": q.message.message_id,
        })
        await q.answer("حالا مقصد را انتخاب کن")
        await _render_dialogs(context, user, "dst")
        return

    # ── لیسن: انتخاب مقصد ──
    if action == "m":
        if "channel_monitor" not in allowed:
            await q.answer("⛔ این بخش در دسترس نیست.", show_alert=True)
            return
        idx = int(parts[2]) if len(parts) > 2 and parts[2].lstrip("-").isdigit() else None
        from core import forwarder
        item = forwarder.get_dialog(user["id"], idx) if idx is not None else None
        if not item:
            await q.answer("لیست قدیمی شده؛ دوباره بازش کن", show_alert=True)
            return
        await q.answer()
        has_target = await _storage_target(user["id"]) is not None
        await _edit(
            q,
            "👂 <b>لیسن (مانیتور) این چت</b>\n\n"
            f"📡 منبع: <b>{_esc(item.get('name'))}</b>\n\n"
            "پیام‌های جدید این چت را کجا بفرستم؟\n"
            "<i>بعد از ساخت، هر پیام تازه‌ای که در این چت بیاید، همان لحظه به "
            "مقصد انتخابی می‌رود.</i>",
            kb=special_monitor_kb(idx, has_target))
        return

    # ── لیسن: ساخت مسیر ──
    if action == "mg":
        if "channel_monitor" not in allowed:
            await q.answer("⛔ این بخش در دسترس نیست.", show_alert=True)
            return
        idx = int(parts[2]) if len(parts) > 2 and parts[2].lstrip("-").isdigit() else None
        mode = parts[3] if len(parts) > 3 else "saved"
        from core import forwarder
        item = forwarder.get_dialog(user["id"], idx) if idx is not None else None
        if not item:
            await q.answer("لیست قدیمی شده؛ دوباره بازش کن", show_alert=True)
            return

        ent = item.get("entity")
        src_id = item.get("peer_id") or getattr(ent, "id", None)
        src_title = item.get("name") or str(src_id)

        dst = await _storage_target(user["id"]) if mode == "target" else None
        if dst is None:
            dst = await _self_peer(user["id"])
        if dst is None:
            await q.answer("مقصد پیدا نشد", show_alert=True)
            return
        dst_id, dst_title = dst

        await q.answer("دارم لیسن را روشن می‌کنم…")
        ok, why = await _enable_listen(user["id"], src_id, src_title, dst_id, dst_title)
        if not ok:
            await q.answer(f"❌ {why}", show_alert=True)
            return

        await _edit(
            q,
            "✅ <b>لیسن روشن شد</b>\n\n"
            f"📡 منبع: <b>{_esc(src_title)}</b>\n"
            f"📤 مقصد: <b>{_esc(dst_title)}</b>\n\n"
            "از این به بعد هر پیام تازه‌ی این چت، همان لحظه به مقصد می‌رود.\n"
            "<i>مدیریت مسیرها: در هر چت </i><code>.لیست مانیتور</code>"
            "<i> یا </i><code>.مانیتور حذف</code>",
            kb=InlineKeyboardMarkup([
                [styled_button("👂 لیسن چت دیگر", callback_data="sp:own")],
                [styled_button("🔙 بازگشت", callback_data="sp:menu")],
            ]))
        return

    await q.answer()


# ═══════════════════════════════════
# کمک‌کارهای لیسن (مانیتور)
# ═══════════════════════════════════


async def _self_peer(user_id: int):
    """(آیدی، عنوان) برای «پیام‌های ذخیره‌شده»"""
    try:
        from core.client_manager import get_client
        from telethon import utils
        client = await get_client(user_id)
        if not client:
            return None
        me = await client.get_me()
        return utils.get_peer_id(me), "Saved Messages"
    except Exception as e:                          # noqa: BLE001
        logger.debug(f"self peer failed: {e}")
        return None


async def _storage_target(user_id: int):
    """مقصد ذخیره‌سازیِ تنظیم‌شده (اگر کاربر تعیین کرده باشد)"""
    try:
        from database import db
        tgt = await db.get_storage_target(user_id, "channel_monitor")
        if tgt and tgt.get("target_id"):
            return tgt["target_id"], (tgt.get("target_title")
                                      or str(tgt["target_id"]))
    except Exception as e:                          # noqa: BLE001
        logger.debug(f"storage target failed: {e}")
    return None


async def _enable_listen(user_id: int, src_id, src_title: str, dst_id,
                         dst_title: str) -> tuple[bool, str]:
    """
    ساخت مسیر مانیتور + روشن کردن پلاگین در همان لحظه
    (همان کاری که مسیر متنی «.مانیتور» می‌کند، بدون نیاز به تایپ)
    """
    try:
        from database import db
        from core.client_manager import get_client
        from core.plugin_manager import enable_plugin, get_active_plugins
        from core.security import OWN_BOT_LOOP_ERROR_FA, is_own_management_bot

        if is_own_management_bot(src_id) or is_own_management_bot(dst_id):
            return False, OWN_BOT_LOOP_ERROR_FA
        if int(src_id) == int(dst_id):
            return False, "مبدأ و مقصد نمی‌توانند یکسان باشند"

        client = await get_client(user_id)
        if not client:
            return False, "اکانت متصل نیست"

        await db.set_channel_route(user_id, int(src_id), src_title, "custom",
                                   int(dst_id), dst_title)

        # اگر قابلیت مانیتور خاموش است، در همین لحظه روشنش کن
        plugins = get_active_plugins(user_id)
        monitor = plugins.get("channel_monitor")
        if monitor is None:
            try:
                await enable_plugin(user_id, "channel_monitor", client)
                await db.set_feature(user_id, "channel_monitor", True)
            except Exception as e:                  # noqa: BLE001
                logger.warning(f"enable monitor failed: {e}")
        plugins = get_active_plugins(user_id)
        monitor = plugins.get("channel_monitor")
        if monitor is not None:
            await monitor.reload_routes()
        return True, ""
    except Exception as e:                          # noqa: BLE001
        logger.error(f"enable listen failed: {e}")
        return False, humanize_error(e, action="فعال‌سازی مانیتور کانال")


# ═══════════════════════════════════
# متن‌ها
# ═══════════════════════════════════

SPECIAL_HOME_TEXT = (
    "⭐ <b>قابلیت‌های ویژه</b>\n\n"
    "کاربردی‌های خاص این‌جا جمع می‌شوند.\n\n"
    "🏷 <b>شناسنامه‌ی گروه و کانال</b> — با یک کلیک ببین چه گروه‌ها و "
    "کانال‌هایی داری، اطلاعات هرکدام و <b>مالکش</b> را ببین، و همان‌جا "
    "«دامپ» یا «لیسن» را برایش روشن کن.\n\n"
    "🛡 همه‌ی این کارها از اکانت خودت انجام می‌شود و همه‌چیز در پنل همین "
    "ربات می‌ماند."
)

OWN_MENU_TEXT = (
    "🏷 <b>شناسنامه‌ی گروه و کانال</b>\n\n"
    "هر کدام را که بخواهی باز کن:\n"
    "📢 <b>کانال‌ها</b> — همه‌ی کانال‌هایی که عضوی\n"
    "👥 <b>گروه‌ها</b> — همه‌ی گروه‌هایی که عضوی\n\n"
    "<i>با انتخاب هر مورد: اطلاعات کامل (عنوان، آیدی، یوزرنیم، تعداد اعضا، "
    "تاریخ ساخت، توضیحات) + مالک + دکمه‌های دامپ و لیسن.</i>"
)
