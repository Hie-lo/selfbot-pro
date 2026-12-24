"""
پنل تنظیمات و پیش‌نمایش زنده‌ی «ساعت کنار اسم» (Dual-Mode: Bot PV + Inline Chat) — Phase 7.
"""

from __future__ import annotations

import html
import logging
import re

from telegram import (
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputTextMessageContent,
    LinkPreviewOptions,
    Update,
)
from telegram.ext import ContextTypes

from bot.inline_panel_kit import (
    is_inline_mode,
    is_valid_panel_mode,
    resolve_inline_actor,
    safe_edit_panel,
    verify_panel_owner,
)
from bot.ui_theme import styled_button
from core import entitlements
from core.access import eligible
from core.name_clock_fonts import (
    FONT_MAP,
    FONT_STYLES,
    format_clock_time,
    format_live_name_preview,
    normalize_font_id,
)
from database import db

logger = logging.getLogger("bot.name_clock_panel")
_NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


async def render_name_clock_panel(
    db_user_id: int,
    mode: str = "p",
    *,
    first_name: str | None = None,
    now_dt=None,
    owner_tg_id: int | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """رندر واحد متن + دکمه‌های تنظیمات ساعت با پیش‌نمایش زنده‌ی نام واقعی کاربر."""
    uid = int(db_user_id)
    user = await db.get_user_by_db_id(uid)
    entry = await db.get_feature_entry(uid, "name_clock")
    is_enabled = bool(entry and entry.get("is_enabled"))
    cfg = dict((entry or {}).get("config_json") or {})

    active_font = normalize_font_id(cfg.get("font"))
    disp_first = (first_name or (user or {}).get("first_name") or "").strip() or "کاربر"
    orig_last = str(cfg.get("original_last_name") or "")
    preview = format_live_name_preview(disp_first, orig_last, active_font, now_dt=now_dt)

    status_txt = "🟢 فعال" if is_enabled else "🔴 خاموش"
    font_meta = FONT_MAP[active_font]
    text = (
        "🕒 <b>تنظیمات و پیش‌نمایش ساعت کنار اسم</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"📡 وضعیت: <b>{status_txt}</b>  |  🎨 فونت: <b>{html.escape(font_meta.title_fa)}</b>\n"
        f"👤 پیش‌نمایش زنده: <code>{html.escape(preview)}</code>\n\n"
        "<i>ساعت فقط روی نام خانوادگی اعمال می‌شود و هنگام آفلاین شدن خودکار برداشته می‌شود.</i>"
    )

    rows: list[list] = [
        [
            styled_button(
                "🔴 خاموش کردن" if is_enabled else "🟢 روشن کردن",
                callback_data=f"nc:t:{mode}:{uid}",
                style="danger" if is_enabled else "success",
            )
        ]
    ]

    row: list = []
    for f in FONT_STYLES:
        sample = format_clock_time(f.font_id, now_dt=now_dt)
        is_sel = f.font_id == active_font
        row.append(
            styled_button(
                f"✅ {sample}" if is_sel else sample,
                callback_data=f"nc:f:{f.font_id}:{mode}:{uid}",
                style=None if is_sel else "primary",
            )
        )
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)

    if mode == "p":
        rows.append([
            styled_button("🔄 بروزرسانی", callback_data=f"nc:m:p:{uid}"),
            styled_button("🔙 بازگشت", callback_data="features"),
        ])
    elif mode in ("hp", "hi"):
        hlp_owner = int(owner_tg_id) if (mode == "hi" and owner_tg_id) else 0
        rows.append([
            styled_button("🔄 بروزرسانی", callback_data=f"nc:m:{mode}:{uid}"),
            styled_button("🔙 بازگشت به راهنما", callback_data=f"hlp:clock:{hlp_owner}"),
        ])
    else:
        rows.append([
            styled_button("🔄 بروزرسانی", callback_data=f"nc:m:i:{uid}"),
            styled_button("✖️ بستن پنل", callback_data=f"nc:x:i:{uid}"),
        ])

    return text, InlineKeyboardMarkup(rows)


async def _handle_revoked_panel(query, mode: str, owner_uid: int) -> None:
    await query.answer("⛔ این بخش در دسترس نیست.", show_alert=True)
    if not is_inline_mode(mode, query) and mode == "p":
        from bot.keyboards import ALWAYS_ON_FEATURES, TOGGLEABLE_FEATURES, features_kb, main_menu_kb
        from bot.subscription import is_admin
        from bot.texts import t

        allowed = await entitlements.get_effective_features(owner_uid)
        features = await db.get_features(owner_uid)
        enabled_map = {f["feature_name"]: f["is_enabled"] for f in features}
        vis_keys = {f[0] for f in ALWAYS_ON_FEATURES + TOGGLEABLE_FEATURES}
        if allowed & vis_keys:
            await safe_edit_panel(
                query,
                "🧩 <b>قابلیت‌ها</b>\n\nروی هر قابلیت بزنید:",
                features_kb(enabled_map, allowed_features=allowed, db_user_id=owner_uid),
            )
        else:
            user = await db.get_user_by_db_id(owner_uid)
            session = await db.get_session(owner_uid)
            name = (user or {}).get("first_name") or "کاربر"
            tg_id = query.from_user.id if query.from_user else 0
            try:
                from bot.handlers import _safe_main_menu_mission_state
                claimable_m, m_enabled = await _safe_main_menu_mission_state(tg_id)
            except Exception:
                claimable_m, m_enabled = 0, True
            await safe_edit_panel(
                query,
                t("welcome", name=name),
                main_menu_kb(
                    session is not None,
                    is_admin=is_admin(tg_id),
                    allowed_features=allowed,
                    claimable_missions=claimable_m,
                    missions_enabled=m_enabled,
                ),
                parse_mode=None,
            )
        return

    await safe_edit_panel(
        query,
        "⛔ این قابلیت در حال حاضر در دسترس نیست.",
        reply_markup=None,
    )


async def cb_name_clock(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """مسیریاب callback های `nc:*` برای هر دو حالت PV و Inline."""
    query = update.callback_query
    if not query:
        return
    if context and getattr(context, "user_data", None) is not None:
        context.user_data.pop("ae_input", None)
        context.user_data.pop("bc_draft", None)

    data = query.data or ""
    if data == "nc:menu":
        tg_user = update.effective_user
        user = await db.get_user(tg_user.id) if tg_user else None
        if user is None:
            await query.answer("ابتدا ربات را با /start راه‌اندازی کنید.", show_alert=True)
            return
        owner_uid = int(user["id"])
        if not await entitlements.is_feature_allowed(owner_uid, "name_clock"):
            await _handle_revoked_panel(query, "p", owner_uid)
            return
        await query.answer()
        text, kb = await render_name_clock_panel(
            owner_uid,
            "p",
            first_name=getattr(tg_user, "first_name", None),
        )
        await safe_edit_panel(query, text, kb)
        return

    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else ""

    if action in ("t", "m", "x") and len(parts) == 4:
        mode = parts[2]
        try:
            owner_uid = int(parts[3])
        except ValueError:
            await query.answer("❌ دستور نامعتبر", show_alert=True)
            return
        font_id = None
    elif action == "f" and len(parts) == 5:
        font_id = parts[2]
        mode = parts[3]
        try:
            owner_uid = int(parts[4])
        except ValueError:
            await query.answer("❌ دستور نامعتبر", show_alert=True)
            return
    else:
        await query.answer("❌ دستور نامعتبر", show_alert=True)
        return

    if not is_valid_panel_mode(mode):
        await query.answer("❌ حالت پنل نامعتبر است", show_alert=True)
        return

    owner_user = await verify_panel_owner(query, owner_uid)
    if owner_user is None:
        return

    if not await entitlements.is_feature_allowed(owner_uid, "name_clock"):
        await _handle_revoked_panel(query, mode, owner_uid)
        return

    tg_owner = query.from_user.id if query.from_user else int(owner_user.get("telegram_id") or 0)
    disp_first = getattr(query.from_user, "first_name", None) or owner_user.get("first_name")

    if action == "x":
        await query.answer()
        await safe_edit_panel(query, "✅ تنظیمات ساعت ذخیره شد.", reply_markup=None)
        return

    if action == "m":
        await query.answer()
        text, kb = await render_name_clock_panel(
            owner_uid,
            mode,
            first_name=disp_first,
            owner_tg_id=tg_owner,
        )
        await safe_edit_panel(query, text, kb)
        return

    if action == "t":
        entry = await db.get_feature_entry(owner_uid, "name_clock")
        cur_enabled = bool(entry and entry.get("is_enabled"))
        new_enabled = not cur_enabled

        from core.client_manager import get_client
        from core.plugin_manager import disable_plugin, enable_plugin, get_active_plugins

        if new_enabled:
            if not eligible(owner_user)[0]:
                await query.answer("❌ اشتراک فعال ندارید", show_alert=True)
                return
            client = await get_client(owner_uid)
            already_active = get_active_plugins(owner_uid).get("name_clock")
            await db.update_feature_config(owner_uid, "name_clock", {}, is_enabled=True)
            if client is not None and already_active is None:
                ok = await enable_plugin(owner_uid, "name_clock", client)
                if not ok:
                    await db.update_feature_config(owner_uid, "name_clock", {}, is_enabled=False)
                    await query.answer("❌ فعال‌سازی ناموفق بود", show_alert=True)
                    return
                already_active = get_active_plugins(owner_uid).get("name_clock")
            await db.audit_log(owner_uid, "feature_toggle", "name_clock -> ON (panel)")
            if already_active is not None:
                await already_active.notify_state_changed(True)
            await query.answer("🟢 ساعت کنار اسم روشن شد")
        else:
            await db.update_feature_config(owner_uid, "name_clock", {}, is_enabled=False)
            await db.audit_log(owner_uid, "feature_toggle", "name_clock -> OFF (panel)")
            plugin = get_active_plugins(owner_uid).get("name_clock")
            if plugin is not None:
                await plugin.notify_state_changed(False)
            elif (client := await get_client(owner_uid)) is not None:
                from plugins.name_clock import NameClockPlugin
                await NameClockPlugin.recover_stale_clock_if_needed(owner_uid, client)
            await disable_plugin(owner_uid, "name_clock")
            await query.answer("🔴 ساعت کنار اسم خاموش شد")

        text, kb = await render_name_clock_panel(
            owner_uid,
            mode,
            first_name=disp_first,
            owner_tg_id=tg_owner,
        )
        await safe_edit_panel(query, text, kb)
        return

    if action == "f":
        if font_id not in FONT_MAP:
            await query.answer("❌ فونت نامعتبر است", show_alert=True)
            return
        entry = await db.get_feature_entry(owner_uid, "name_clock")
        is_enabled = bool(entry and entry.get("is_enabled"))
        await db.update_feature_config(owner_uid, "name_clock", {"font": font_id})
        if is_enabled:
            from core.plugin_manager import get_active_plugins
            plugin = get_active_plugins(owner_uid).get("name_clock")
            if plugin is not None:
                await plugin.on_font_changed()
        await query.answer(f"🎨 فونت «{FONT_MAP[font_id].title_fa}» انتخاب شد")
        text, kb = await render_name_clock_panel(
            owner_uid,
            mode,
            first_name=disp_first,
            owner_tg_id=tg_owner,
        )
        await safe_edit_panel(query, text, kb)
        return


INLINE_CLOCK_PATTERN = re.compile(r"^(?:clock|ساعت)(?:\s|$)", re.IGNORECASE)


async def inline_name_clock(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """پاسخ به InlineQuery برای ارسال پنل شیشه‌ای ساعت کنار اسم (`ساعت` / `clock`)."""
    iq = update.inline_query
    if not iq:
        return

    actor = await resolve_inline_actor(iq.from_user.id)
    if actor is None:
        await iq.answer([], cache_time=0, is_personal=True)
        return

    db_uid = int(actor["id"])
    if not await entitlements.is_feature_allowed(db_uid, "name_clock"):
        await iq.answer([], cache_time=0, is_personal=True)
        return

    disp_first = getattr(iq.from_user, "first_name", None) or actor.get("first_name") or "کاربر"
    text, kb = await render_name_clock_panel(
        db_uid,
        "i",
        first_name=disp_first,
        owner_tg_id=iq.from_user.id,
    )
    result = InlineQueryResultArticle(
        id=f"nc-{db_uid}",
        title="🕒 ساعت کنار اسم (تنظیمات و پیش‌نمایش)",
        description="انتخاب فونت زنده و روشن/خاموش کردن ساعت",
        input_message_content=InputTextMessageContent(
            text,
            parse_mode="HTML",
            link_preview_options=_NO_PREVIEW,
        ),
        reply_markup=kb,
    )
    await iq.answer([result], cache_time=0, is_personal=True)
