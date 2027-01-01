"""
کیبوردهای inline ربات
"""

from typing import AbstractSet

from telegram import (
    InlineKeyboardMarkup,
    KeyboardButton,
    KeyboardButtonRequestChat,
    KeyboardButtonRequestUsers,
    ReplyKeyboardMarkup,
)
from bot.ui_theme import styled_button


def native_picker_kb(
    channel_req_id: int | None = None,
    group_req_id: int | None = None,
    user_req_id: int | None = None,
    *,
    bot_req_id: int | None = None,
    one_time_keyboard: bool = True,
) -> ReplyKeyboardMarkup:
    """کیبورد بومی انتخاب کانال، گروه و کاربر/ربات با دکمه‌ی انصراف."""
    rows: list[list[KeyboardButton]] = []
    chat_row: list[KeyboardButton] = []
    if channel_req_id is not None:
        chat_row.append(
            KeyboardButton(
                "📢 انتخاب کانال",
                request_chat=KeyboardButtonRequestChat(
                    request_id=int(channel_req_id),
                    chat_is_channel=True,
                    request_title=True,
                    request_username=True,
                ),
            )
        )
    if group_req_id is not None:
        chat_row.append(
            KeyboardButton(
                "👥 انتخاب گروه",
                request_chat=KeyboardButtonRequestChat(
                    request_id=int(group_req_id),
                    chat_is_channel=False,
                    request_title=True,
                    request_username=True,
                ),
            )
        )
    if chat_row:
        rows.append(chat_row)
    user_row: list[KeyboardButton] = []
    if bot_req_id is not None:
        user_row.append(
            KeyboardButton(
                "🤖 انتخاب ربات",
                request_users=KeyboardButtonRequestUsers(
                    request_id=int(bot_req_id),
                    user_is_bot=True,
                    max_quantity=1,
                    request_name=True,
                    request_username=True,
                ),
            )
        )
    if user_req_id is not None:
        user_row.append(
            KeyboardButton(
                "👤 انتخاب کاربر",
                request_users=KeyboardButtonRequestUsers(
                    request_id=int(user_req_id),
                    max_quantity=1,
                    request_name=True,
                    request_username=True,
                ),
            )
        )
    if user_row:
        rows.append(user_row)
    rows.append([KeyboardButton("❌ انصراف")])
    return ReplyKeyboardMarkup(
        rows,
        resize_keyboard=True,
        one_time_keyboard=one_time_keyboard,
    )


# ═══════ منوی اصلی ═══════

_SPECIAL_MAIN_MENU_KEYS: frozenset[str] = frozenset({
    "user_info",
    "whisper",
    "joiner",
    "channel_monitor",
    "forward_channel",
    "translate",
    "ai_prompt",
    "mute_user",
    "save_from_link",
    "sticker_convert",
    "inline_games",
    "card_challenge",
    "panel",
})


def main_menu_kb(
    has_account: bool = False,
    is_admin: bool = False,
    *,
    allowed_features: AbstractSet[str] = frozenset(),
    claimable_missions: int = 0,
    missions_enabled: bool = True,
    free_games_open: bool = False,
    has_sub: bool = True,
) -> InlineKeyboardMarkup:
    buttons = []
    if has_account:
        always_keys = {f[0] for f in ALWAYS_ON_FEATURES}
        toggle_keys = {f[0] for f in TOGGLEABLE_FEATURES}
        storage_keys = {f[0] for f in STORAGE_FEATURES} | {"channel_monitor"}

        row1 = []
        if allowed_features & (always_keys | toggle_keys | {"inline_games"}):
            row1.append(styled_button("🧩 قابلیت‌ها", callback_data="features"))
        if allowed_features & storage_keys:
            row1.append(styled_button("📂 مسیر ذخیره", callback_data="storage"))
        if row1:
            buttons.append(row1)

        if "ai_reply" in allowed_features:
            buttons.append([
                styled_button("🧠 هوش مصنوعی", callback_data="ai:menu", style="primary"),
            ])

        if allowed_features & _SPECIAL_MAIN_MENU_KEYS:
            buttons.append([
                styled_button("⭐ قابلیت‌های ویژه", callback_data="sp:menu", style="primary"),
            ])
        if free_games_open and (not has_sub or "inline_games" not in allowed_features):
            buttons.append([
                styled_button("🎮 بازی‌ها", callback_data="gm:hub", style="primary"),
            ])
    else:
        buttons.append([
            styled_button("🔗 اتصال اکانت", callback_data="connect", style="primary"),
        ])
        if free_games_open:
            buttons.append([
                styled_button("🎮 بازی‌ها", callback_data="gm:hub", style="primary"),
            ])

    buttons.append([
        styled_button("👤 پروفایل من", callback_data="user_profile", style="primary"),
        styled_button("🛒 فروشگاه", callback_data="up:shop", style="primary"),
    ])
    if missions_enabled:
        mis_lbl = (
            f"🎯 ماموریت‌ها ({int(claimable_missions)})"
            if claimable_missions > 0
            else "🎯 ماموریت‌ها"
        )
        buttons.append([
            styled_button(
                mis_lbl,
                callback_data="up:missions",
                style="success" if claimable_missions > 0 else "primary",
            ),
            styled_button("🤝 دعوت دوستان", callback_data="up:ref", style="primary"),
        ])
        buttons.append([
            styled_button("💎 اشتراک", callback_data="subscription"),
            styled_button("📖 راهنما", callback_data="help"),
        ])
    else:
        buttons.append([
            styled_button("🤝 دعوت دوستان", callback_data="up:ref", style="primary"),
            styled_button("💎 اشتراک", callback_data="subscription"),
            styled_button("📖 راهنما", callback_data="help"),
        ])

    if is_admin:
        buttons.append([
            styled_button("🛠 پنل ادمین", callback_data="admin", style="primary"),
        ])
    return InlineKeyboardMarkup(buttons)


# ═══════ کیبورد مجازی ═══════

def numpad_kb(entered_digits: str = "") -> InlineKeyboardMarkup:
    buttons = [
        [
            styled_button("1", callback_data="code_1"),
            styled_button("2", callback_data="code_2"),
            styled_button("3", callback_data="code_3"),
        ],
        [
            styled_button("4", callback_data="code_4"),
            styled_button("5", callback_data="code_5"),
            styled_button("6", callback_data="code_6"),
        ],
        [
            styled_button("7", callback_data="code_7"),
            styled_button("8", callback_data="code_8"),
            styled_button("9", callback_data="code_9"),
        ],
        [
            styled_button("⌫", callback_data="code_back"),
            styled_button("0", callback_data="code_0"),
            styled_button("❌ لغو", callback_data="code_cancel", style="danger"),
        ],
    ]
    if len(entered_digits) >= 5:
        buttons.append([
            styled_button("✅ تایید کد", callback_data="code_submit", style="success"),
        ])
    return InlineKeyboardMarkup(buttons)


def format_code_display(entered: str, total: int = 6) -> str:
    display = ""
    for i in range(total):
        if i < len(entered):
            display += "● "
        else:
            display += "○ "
    return display.strip()


def code_entry_text(entered: str = "", total: int = 6) -> str:
    dots = format_code_display(entered, total)
    count = len(entered)
    return (
        f"🔢 <b>کد تایید ۵ یا ۶ رقمی را وارد کنید:</b>\n\n"
        f"    {dots}\n\n"
        f"    ({count} رقم وارد شده — ۵ یا ۶ رقم)\n\n"
        f"💡 کد را با دکمه‌های زیر وارد کرده و «✅ تایید کد» را بزنید (یا مستقیم به صورت متن ارسال کنید)."
    )


# ═══════ قابلیت‌ها ═══════

# قابلیت‌های همیشه روشن (command-based)
ALWAYS_ON_FEATURES = [
    ("dice", "🎲 تاس تقلبی", ".تاس"),
    ("save_from_link", "🔗 ذخیره از لینک", ".ذخیره"),
    ("sticker_convert", "🖼 تبدیل استیکر", ".استیکر"),
    ("heart_animation", "❤️ قلب متحرک", ".قلب"),
]

# قابلیت‌های قابل روشن/خاموش
TOGGLEABLE_FEATURES = [
    ("banner", "📢 بنر تبلیغاتی", ".بنر"),
    ("timed_saver", "⏳ ذخیره تایم‌دار", None),
    ("anti_delete", "🗑 ضد حذف", ".ضدحذف"),
    ("anti_edit", "✏️ ضد ویرایش", ".ضدویرایش"),
    ("channel_monitor", "📡 مانیتور کانال", ".مانیتور"),
    ("auto_response", "💬 پاسخ خودکار", ".دشمن"),
    ("ai_reply", "🧠 پاسخ هوشمند AI", ".ai"),
    ("name_clock", "🕒 ساعت کنار اسم", ".ساعت"),
]

# همه قابلیت‌ها
ALL_FEATURES = {f[0]: f[1] for f in ALWAYS_ON_FEATURES + TOGGLEABLE_FEATURES}


def features_kb(
    enabled_features: dict,
    *,
    allowed_features: AbstractSet[str] = frozenset(),
    db_user_id: int | None = None,
) -> InlineKeyboardMarkup:
    buttons = []

    visible_always = [f for f in ALWAYS_ON_FEATURES if f[0] in allowed_features]
    if visible_always:
        buttons.append([
            styled_button("── همیشه فعال ──", callback_data="noop"),
        ])
        for feat_key, feat_name, cmd in visible_always:
            cmd_text = f" ({cmd})" if cmd else ""
            buttons.append([
                styled_button(
                    f"✅ {feat_name}{cmd_text}",
                    callback_data="noop",
                )
            ])

    visible_toggleable = [f for f in TOGGLEABLE_FEATURES if f[0] in allowed_features]
    if visible_toggleable:
        buttons.append([
            styled_button("── قابل تنظیم ──", callback_data="noop"),
        ])
        for feat_key, feat_name, cmd in visible_toggleable:
            is_on = enabled_features.get(feat_key, False)
            status = "✅" if is_on else "❌"
            cmd_text = f" ({cmd})" if cmd else ""
            cb = (
                (f"nc:m:p:{db_user_id}" if db_user_id is not None else "nc:menu")
                if feat_key == "name_clock"
                else f"toggle_{feat_key}"
            )
            buttons.append([
                styled_button(
                    f"{status} {feat_name}{cmd_text}",
                    callback_data=cb,
                    style="success" if is_on else None,
                )
            ])

    if "inline_games" in allowed_features:
        buttons.append([
            styled_button("🎮 بازی‌ها", callback_data="gm:hub", style="primary"),
        ])

    buttons.append([
        styled_button("🔙 بازگشت", callback_data="back_main"),
    ])
    return InlineKeyboardMarkup(buttons)


# ═══════ ذخیره‌سازی ═══════

STORAGE_FEATURES = [
    ("anti_delete", "🗑 ضد حذف"),
    ("anti_edit", "✏️ ضد ویرایش"),
    ("timed_saver", "⏳ تایم‌دار"),
    ("save_from_link", "🔗 ذخیره از لینک"),
]


def storage_menu_kb(*, allowed_features: AbstractSet[str] = frozenset()) -> InlineKeyboardMarkup:
    buttons = []
    for feat_key, feat_name in STORAGE_FEATURES:
        if feat_key not in allowed_features:
            continue
        buttons.append([
            styled_button(
                f"📂 {feat_name}",
                callback_data=f"storage_{feat_key}",
            )
        ])
    if "channel_monitor" in allowed_features:
        buttons.append([
            styled_button(
                "📡 مانیتور کانال (per-channel)",
                callback_data="storage_monitor_menu",
            )
        ])
    if "inline_games" in allowed_features:
        buttons.append([
            styled_button("🎮 بازی‌ها", callback_data="gm:hub", style="primary"),
        ])

    buttons.append([
        styled_button("🔙 بازگشت", callback_data="back_main"),
    ])
    return InlineKeyboardMarkup(buttons)


def storage_target_kb(feature_name: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [styled_button(
            "💾 Saved Messages",
            callback_data=f"starget_{feature_name}_saved",
        )],
        [styled_button(
            "📢 چنل/گروه (ارسال آیدی)",
            callback_data=f"starget_{feature_name}_custom",
        )],
        [styled_button(
            "👑 کانال‌ها و گروه‌های من (فقط مالکم)",
            callback_data=f"starget_{feature_name}_own",
        )],
        [styled_button("🔙 بازگشت", callback_data="storage")],
    ])


def storage_owned_kb(items: list, page: int, pages: int, feature_name: str) -> InlineKeyboardMarkup:
    """لیست فقط کانال/گروه‌های مالک برای انتخاب مسیر ذخیره‌سازی"""
    from core.forwarder import dialog_icon
    buttons = []
    if not items:
        buttons.append([
            styled_button("📭 کانال/گروهی که مالکش باشی پیدا نشد", callback_data="noop")
        ])
    else:
        for idx, item in items:
            buttons.append([
                styled_button(
                    f"{dialog_icon(item['kind'])} {_short(item['name'])}",
                    callback_data=f"starget_{feature_name}_own_i{idx}",
                )
            ])
    nav = []
    if page > 0:
        nav.append(styled_button("⬅️ قبلی", callback_data=f"starget_{feature_name}_own_p{page-1}"))
    nav.append(styled_button(f"{page+1}/{pages}", callback_data="noop"))
    if page + 1 < pages:
        nav.append(styled_button("بعدی ➡️", callback_data=f"starget_{feature_name}_own_p{page+1}"))
    buttons.append(nav)
    buttons.append([styled_button("🔙 بازگشت", callback_data=f"storage_{feature_name}")])
    return InlineKeyboardMarkup(buttons)


# ═══════ تایید و بازگشت ═══════

def confirm_kb(action: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            styled_button("✅ تایید", callback_data=f"confirm_{action}", style="success"),
            styled_button("❌ انصراف", callback_data="back_main", style="danger"),
        ]
    ])


def back_kb(target: str = "back_main") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [styled_button("🔙 بازگشت", callback_data=target)],
    ])


# ═══════ مانیتور کانال ═══════


def monitor_menu_kb(routes: list, *, back_cb: str = "storage") -> InlineKeyboardMarkup:
    """
    لیست مسیرهای مانیتور با دکمه فعال/غیرفعال
    routes: لیست دیکشنری‌ها از DB
    """
    buttons = []

    if not routes:
        buttons.append([
            styled_button("📭 مسیری تنظیم نشده", callback_data="noop"),
        ])
    else:
        for r in routes:
            src_title = r.get("source_channel_title", str(r["source_channel_id"]))
            dst_title = r.get("destination_title", "نامشخص")
            is_active = r.get("is_active", True)
            status = "✅" if is_active else "❌"
            src_id = r["source_channel_id"]

            buttons.append([
                styled_button(
                    f"{status} {src_title} → {dst_title}",
                    callback_data=f"mon_toggle_{src_id}",
                    style="success" if is_active else None,
                ),
                styled_button(
                    "🗑",
                    callback_data=f"mon_delete_{src_id}",
                    style="danger",
                ),
            ])

    buttons.append([
        styled_button(
            "➕ اضافه کردن مسیر جدید",
            callback_data="mon_add",
            style="primary",
        ),
    ])
    buttons.append([
        styled_button("🔙 بازگشت", callback_data=back_cb or "storage"),
    ])

    return InlineKeyboardMarkup(buttons)


# ═══════ خرید اشتراک ═══════

def plans_kb(
    plans: dict,
    price_suffix: str = "تومان",
) -> InlineKeyboardMarkup:
    """لیست پلن‌های قابل خرید"""
    buttons = []
    for key, plan in plans.items():
        price = f"{int(plan['price']):,}"
        buttons.append([
            styled_button(
                f"💎 {plan['title']} — {price} {price_suffix}",
                callback_data=f"buyplan_{key}",
            )
        ])
    buttons.append([
        styled_button("🧾 درخواست‌های من", callback_data="my_requests"),
    ])
    buttons.append([
        styled_button("🔙 بازگشت", callback_data="back_main"),
    ])
    return InlineKeyboardMarkup(buttons)


def plan_confirm_kb(plan_key: str, has_session: bool = True) -> InlineKeyboardMarkup:
    buttons = []
    if has_session:
        buttons.append([
            styled_button(
                "📸 ارسال عکس رسید", callback_data=f"sendreceipt_{plan_key}", style="primary"
            )
        ])
    buttons.append([
        styled_button("🔙 بازگشت", callback_data="subscription"),
    ])
    return InlineKeyboardMarkup(buttons)


def admin_review_kb(req_id: int) -> InlineKeyboardMarkup:
    """دکمه‌های تایید/رد برای ادمین"""
    return InlineKeyboardMarkup([[
        styled_button("✅ تایید", callback_data=f"adm_ok_{req_id}", style="success"),
        styled_button("❌ رد", callback_data=f"adm_no_{req_id}", style="danger"),
    ]])


def admin_menu_kb(
    pending: int = 0,
    trans_engine: str = "library",
    pending_upgrades: int = 0,
    *,
    free_games_no_session: bool = False,
    promo_channel_id: str = "",
) -> InlineKeyboardMarkup:
    pend_text = f"📥 درخواست‌های اشتراک ({pending})" if pending else "📥 درخواست‌های اشتراک"
    upg_text = (
        f"👑 سطوح و دسترسی‌ها ({pending_upgrades})"
        if pending_upgrades
        else "👑 سطوح و دسترسی‌ها"
    )
    engine_label = "AI" if trans_engine == "ai" else "Library"
    fg_label = "🟢 روشن" if free_games_no_session else "🔴 خاموش"
    ch_badge = promo_channel_id if promo_channel_id else "خاموش"
    promo_btn_text = f"📢 کانال ماموریت: {ch_badge}"
    if len(promo_btn_text) > 60:
        promo_btn_text = promo_btn_text[:59] + "…"
    return InlineKeyboardMarkup([
        [styled_button(pend_text, callback_data="admin_requests", style="primary")],
        [styled_button("👥 مدیریت مشتریان", callback_data="admin_users_0", style="primary")],
        [styled_button(upg_text, callback_data="ae:home", style="primary")],
        [styled_button("💰 تنظیمات اکونومی", callback_data="ae:econ", style="primary")],
        [styled_button(promo_btn_text, callback_data="admin_promo_channel", style="primary")],
        [styled_button("📢 ارسال پیام همگانی", callback_data="bc:home", style="primary")],
        [styled_button("🗓 صف ارسال خودکار", callback_data="cp:menu", style="primary")],
        [styled_button(
            f"🔄 موتور ترجمه: {engine_label}",
            callback_data="admin_toggle_trans_engine",
            style="primary",
        )],
        [styled_button(
            f"🎮 بازی رایگان بدون سشن: {fg_label}",
            callback_data="admin_toggle_free_games",
            style="success" if free_games_no_session else "primary",
        )],
        [styled_button("♻️ ریست تنظیمات اکونومی", callback_data="ae:rst:all:adm", style="danger")],
        [styled_button("🗄 بکاپ کامل سرور", callback_data="adm_server_snapshot", style="primary")],
        [styled_button("📊 آمار", callback_data="admin_stats")],
        [styled_button("🔙 بازگشت", callback_data="back_main")],
    ])


def admin_users_kb(users: list, page: int, per_page: int, total: int) -> InlineKeyboardMarkup:
    """لیست مشتریان با دکمه انتخاب هر کاربر"""
    buttons = []
    for u in users:
        banned = u.get("is_banned")
        sub = u.get("_has_sub")
        mark = "🚫" if banned else ("💎" if sub else "⚪")
        name = (u.get("first_name") or "").strip() or "بدون نام"
        username = f" @{u['username']}" if u.get("username") else ""
        buttons.append([
            styled_button(
                f"{mark} {name[:18]}{username}"[:60],
                callback_data=f"admin_user_{u['id']}",
            )
        ])

    nav = []
    if page > 0:
        nav.append(styled_button("⬅️ قبلی", callback_data=f"admin_users_{page - 1}"))
    if (page + 1) * per_page < total:
        nav.append(styled_button("بعدی ➡️", callback_data=f"admin_users_{page + 1}"))
    if nav:
        buttons.append(nav)

    buttons.append([styled_button("🔙 بازگشت", callback_data="admin")])
    return InlineKeyboardMarkup(buttons)


def admin_user_kb(
    telegram_id: int,
    is_banned: bool,
    plans: dict,
    has_ai_access: bool = False,
    user_id: int | None = None,
    has_ai_prompt_access: bool = False,
    has_antidelete_pv_notify: bool = False,
) -> InlineKeyboardMarkup:
    """دکمه‌های مدیریت یک مشتری"""
    buttons = []
    for key, plan in plans.items():
        buttons.append([
            styled_button(
                f"➕ {plan['title']} ({plan['days']} روز)",
                callback_data=f"admsub_{telegram_id}_{key}",
                style="success",
            )
        ])
    ai_text = "🟢 AI Access: ON" if has_ai_access else "🔴 AI Access: OFF"
    ai_target = user_id if user_id is not None else telegram_id
    buttons.append([
        styled_button(
            ai_text,
            callback_data=f"admai_{ai_target}",
            style="success" if has_ai_access else None,
        ),
    ])
    prompt_state = "🟢 فعال" if has_ai_prompt_access else "🔴 غیرفعال"
    buttons.append([
        styled_button(
            f"✨ دسترسی پرامپت AI: {prompt_state}",
            callback_data=f"adm_ai_prompt:{ai_target}",
            style="success" if has_ai_prompt_access else None,
        ),
    ])
    ad_pv_state = "🟢 روشن" if has_antidelete_pv_notify else "🔴 خاموش"
    buttons.append([
        styled_button(
            f"🔔 اعلان پی‌وی ضدحذف: {ad_pv_state}",
            callback_data=f"adm_adpv:{ai_target}",
            style="success" if has_antidelete_pv_notify else None,
        ),
    ])
    buttons.append([
        styled_button(
            "👑 سطح و قابلیت‌های کاربر",
            callback_data=f"ae:u:{ai_target}",
            style="primary",
        ),
    ])
    buttons.append([
        styled_button("➖ لغو اشتراک", callback_data=f"admcancel_{telegram_id}", style="danger"),
    ])
    ban_text = "✅ رفع مسدودی" if is_banned else "🚫 مسدود کردن"
    buttons.append([
        styled_button(
            ban_text,
            callback_data=f"admban_{telegram_id}",
            style="success" if is_banned else "danger",
        ),
    ])
    refresh_target = user_id if user_id is not None else telegram_id
    buttons.append([
        styled_button("🔄 بروزرسانی", callback_data=f"admin_user_{refresh_target}", style="primary"),
        styled_button("🔙 بازگشت", callback_data="admin_users_0"),
    ])
    return InlineKeyboardMarkup(buttons)


# ═══════ فوروارد محتوا ═══════

# نام‌های طولانی برای دکمه کوتاه می‌شوند
def _short(text: str, limit: int = 34) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def fwd_dialogs_kb(
    items: list,
    page: int,
    pages: int,
    target: str,
    chats_only: bool = True,
    has_query: bool = False,
) -> InlineKeyboardMarkup:
    """
    لیست چت‌ها برای انتخاب مبدأ/مقصد
    items: لیست (ایندکس اصلی، آیتم دیکشنری)
    """
    from core.forwarder import dialog_icon

    buttons = []

    # ── جستجو و فیلتر ──
    row = [styled_button("🔎 جستجوی نام", callback_data="fwd_srch", style="primary")]
    if has_query:
        row.append(styled_button("🧹 پاک کردن جستجو", callback_data="fwd_srch_clr", style="danger"))
    buttons.append(row)

    buttons.append([
        styled_button(
            "🔍 فقط کانال و گروه" + (" ✅" if chats_only else ""),
            callback_data="fwd_flt",
            style="success" if chats_only else None,
        )
    ])

    # ── چت‌ها ──
    if not items:
        buttons.append([
            styled_button("📭 چیزی پیدا نشد", callback_data="noop")
        ])
    for idx, item in items:
        buttons.append([
            styled_button(
                f"{dialog_icon(item['kind'])} {_short(item['name'])}",
                callback_data=f"fwd_{target}_i{idx}",
            )
        ])

    # ── صفحه‌بندی ──
    nav = []
    if page > 0:
        nav.append(styled_button("⬅️ قبلی", callback_data=f"fwd_{target}_p{page - 1}"))
    nav.append(styled_button(f"{page + 1}/{pages}", callback_data="noop"))
    if page + 1 < pages:
        nav.append(styled_button("بعدی ➡️", callback_data=f"fwd_{target}_p{page + 1}"))
    buttons.append(nav)

    # ── گزینه‌های مخصوص مقصد ──
    if target == "dst":
        buttons.append([
            styled_button("💾 Saved Messages", callback_data="fwd_dst_saved", style="primary"),
        ])
        buttons.append([
            styled_button(
                "✍️ ورود دستی لینک / یوزرنیم / آیدی",
                callback_data="fwd_dst_manual",
            ),
        ])
        buttons.append([
            styled_button("🔙 بازگشت به انتخاب مبدأ", callback_data="fwd_show_src"),
        ])
    else:
        buttons.append([
            styled_button(
                "✍️ ورود دستی لینک / یوزرنیم / لینک دعوت",
                callback_data="fwd_src_manual",
            ),
        ])
        buttons.append([
            styled_button("🔙 بازگشت", callback_data="back_main"),
        ])

    return InlineKeyboardMarkup(buttons)


def fwd_join_kb(invite_hash: str) -> InlineKeyboardMarkup:
    """تایید صریح عضویت در گروه خصوصی (عضویت دیده می‌شود)"""
    return InlineKeyboardMarkup([
        [styled_button(
            "🔓 عضویت و ادامه", callback_data=f"fwd_join_{invite_hash}", style="success"
        )],
        [styled_button("❌ انصراف", callback_data="fwd_cancel_join", style="danger")],
    ])


MODE_LABELS = {
    "forward": "↪️ فوروارد با نام منبع",
    "attributed": "🏷 کپی با مشخصات فرستنده",
    "copy": "🔁 کپی بدون نام منبع",
}


def fwd_confirm_kb(
    limit: int,
    mode: str,
    media_only: bool,
    cache: bool = True,
    cache_media: bool = False,
    speed: str = "balanced",
) -> InlineKeyboardMarkup:
    limit_txt = "همه" if limit == 0 else f"{limit:,}"
    mode_txt = MODE_LABELS.get(mode, mode)

    rows = [
        [styled_button("🚀 شروع فوروارد", callback_data="fwd_go", style="primary")],
        [
            styled_button(
                f"🔢 تعداد: {limit_txt}", callback_data="fwd_limit"
            ),
        ],
        [
            styled_button(f"🏷 حالت: {mode_txt}", callback_data="fwd_mode"),
        ],
        [
            styled_button(
                f"🗄 ذخیره روی سرور: {'✅' if cache else '❌'}",
                callback_data="fwd_cache",
                style="success" if cache else None,
            ),
        ],
        [
            styled_button(
                f"⚡ سرعت: {_speed_label(speed)} ({_speed_rate(speed)})",
                callback_data="fwd_speed",
            ),
        ],
        [
            styled_button(
                f"🖼 کش مدیا (فضای دیسک): {'✅' if cache_media else '❌'}",
                callback_data="fwd_cachemedia",
                style="success" if cache_media else None,
            ),
        ],
        [
            styled_button(
                f"📎 فقط مدیا: {'بله' if media_only else 'خیر'}",
                callback_data="fwd_media",
                style="success" if media_only else None,
            )
        ],
        [
            styled_button("🔙 بازگشت به لیست", callback_data="fwd_show_dst"),
        ],
    ]
    return InlineKeyboardMarkup(rows)


def _speed_label(speed: str) -> str:
    from core.pacing import label
    return label(speed)


def _speed_rate(speed: str) -> str:
    from core.pacing import describe
    return describe(speed).replace("≈ ", "").replace(" پیام در دقیقه", "/دقیقه")


def fwd_running_kb(job) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [styled_button("⏹ توقف (قابل ادامه)", callback_data=f"fwd_stop_{job.id}", style="danger")],
    ])


def fwd_done_kb(paused: bool = False) -> InlineKeyboardMarkup:
    rows = []
    if paused:
        rows.append([
            styled_button("▶️ ادامه فوروارد", callback_data="fwd_resume", style="success"),
        ])
        rows.append([
            styled_button("🗑 حذف کامل", callback_data="fwd_delete", style="danger"),
        ])
    rows.append([
        styled_button("📥 فوروارد جدید", callback_data="fwd_start", style="primary"),
        styled_button("🔙 منوی اصلی", callback_data="back_main"),
    ])
    return InlineKeyboardMarkup(rows)


def fwd_delete_confirm_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [styled_button("✅ بله، برای همیشه حذف کن", callback_data="fwd_delete_confirm", style="danger")],
        [styled_button("❌ انصراف", callback_data="fwd_delete_cancel")],
    ])


def fwd_blocked_kb() -> InlineKeyboardMarkup:
    """فوروارد گیرکرده: ادامه یا آزادسازی"""
    return InlineKeyboardMarkup([
        [styled_button("▶️ ادامه‌ی همان فوروارد", callback_data="fwd_resume", style="success")],
        [styled_button("🔓 بستن آن و شروع فوروارد جدید",
                       callback_data="fwd_unlock", style="primary")],
        [styled_button("🗑 حذف کامل", callback_data="fwd_delete", style="danger")],
        [styled_button("🔙 منوی اصلی", callback_data="back_main")],
    ])


def mon_confirm_delete_kb(source_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            styled_button("✅ حذف", callback_data=f"mon_confirm_del_{source_id}", style="danger"),
            styled_button("❌ انصراف", callback_data="storage_monitor_menu"),
        ]
    ])