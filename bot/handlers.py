"""
هندلرهای ربات تلگرام — نسخه کیبورد مجازی
"""
import html
import asyncio
import logging
import re
from typing import AbstractSet
from bot.keyboards import monitor_menu_kb, mon_confirm_delete_kb
from telegram import Update
from telegram.error import BadRequest, NetworkError, TimedOut, RetryAfter
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    ChosenInlineResultHandler,
    MessageHandler,
    ContextTypes,
    TypeHandler,
    InlineQueryHandler,
    ApplicationHandlerStop,
    filters,
)

from config import (
    ADMIN_TELEGRAM_ID,
    MONTHLY_PRICE_TOMAN,
    LOGIN_TIMEOUT,
    MAX_LOGIN_ATTEMPTS,
)
from bot.texts import t
from core.error_messages import humanize_error, humanize_login_error
from bot.keyboards import (
    features_kb,
    storage_menu_kb,
    storage_target_kb,
    storage_owned_kb,
    confirm_kb,
    back_kb,
    numpad_kb,
    code_entry_text,
    ALL_FEATURES,
)
from database import db
from bot.subscription import (
    check_subscription,
    cb_subscription,
    cb_buy_plan,
    cb_send_receipt,
    cb_my_requests,
    handle_receipt_photo,
    is_admin as is_admin_id,
)
from bot.forward import (
    cb_fwd_start,
    cb_fwd_nav,
    cb_fwd_page,
    cb_fwd_pick,
    cb_fwd_filter,
    cb_fwd_search,
    cb_fwd_clear_search,
    cb_fwd_dst_saved,
    cb_fwd_manual,
    cb_fwd_join,
    cb_fwd_cancel_join,
    cb_fwd_opt,
    cb_fwd_go,
    cb_fwd_stop,
    cb_fwd_resume,
    cb_fwd_unlock,
    cb_fwd_delete,
    cb_fwd_delete_confirm,
    cb_fwd_delete_cancel,
    handle_fwd_search_input,
    handle_fwd_manual_input,
)
from bot.admin import (
    cb_admin,
    cb_admin_stats,
    cb_admin_requests,
    cb_admin_approve,
    cb_admin_reject,
    cb_admin_review_restore,
    cb_admin_users,
    cb_admin_user,
    cb_admin_grant,
    cb_admin_cancel_sub,
    cb_admin_ban,
    cb_admin_ai_access,
    cb_admin_ai_prompt_access,
    cb_admin_antidelete_pv_notify,
    cb_admin_toggle_trans_engine,
    cb_admin_toggle_free_games,
    cb_admin_promo_channel,
    cb_admin_promo_set,
    cb_admin_promo_clear,
    cb_admin_promo_rw,
    cb_admin_server_snapshot,
    handle_promo_admin_input,
    handle_reject_reason,
)
from bot.admin_entitlements import (
    cb_admin_entitlements,
    handle_ae_text_input,
    on_subscription_granted,
)
from bot.admin_broadcast import (
    cb_admin_broadcast,
    handle_bc_message_input,
)
from bot.admin_content_pool import (
    cb_admin_content_pool,
    handle_cp_message_input,
)
from bot.admin_backup import (
    cb_admin_backup,
    cmd_admin_backup,
)
from core.security import (
    validate_phone,
    validate_telegram_code,
    validate_2fa_password,
    check_rate_limit,
    hash_phone,
)
from bot.auto_backup_panel import (
    VIP_ONLY_ALERT_TEXT,
    cb_auto_backup,
    clear_auto_backup_fsm,
    finalize_ab_destination,
    render_interval_picker,
)
from bot.help_panel import cb_help, cmd_help, cb_help_nav, inline_help
from bot.inline_games import (
    INLINE_GAME_FILTER_PATTERN,
    cb_betting_games,
    cb_inline_games,
    handle_esm_famil_deeplink,
    handle_esm_famil_text_input,
    inline_game_query,
    inline_popup_launcher,
)
from bot.dice_arcade_panel import (
    cb_dice_arcade,
    cmd_dice_panel,
    handle_dice_group_stake_reply,
    handle_dice_roll,
    open_dice_menu_message,
    try_handle_dice_stake_reply,
)
from bot.whisper_panel import (
    WHISPER_TARGETED_INLINE_PATTERN,
    cb_whisper_legacy,
    cb_whisper_read,
    cb_whisper_snoop,
    handle_whisper_start_deeplink,
    inline_whisper,
    inline_whisper_quick,
    inline_whisper_targeted,
    on_whisper_chosen_inline_result,
)
from bot.card_challenge_panel import (
    CARD_INLINE_PATTERN,
    cb_card_challenge,
    on_card_chosen_inline_result,
    on_card_inline_query,
)
from core.dice_arcade import clear_stake_prompts_for_user
from bot.name_clock_panel import INLINE_CLOCK_PATTERN, cb_name_clock, inline_name_clock
from bot.reminder_calendar import REMINDER_INLINE_PATTERN, cb_reminder_calendar, inline_reminder
from bot.translate_panel import cb_translate_pick, inline_translate
from bot.user_profile import (
    INLINE_LOCK_PATTERN,
    build_promo_start_prompt_card,
    build_start_shop_view,
    cb_channel_mission,
    cb_shop_info,
    cb_user_profile,
    cb_user_profile_actions,
    inline_locked_feature,
    render_user_profile_for_user,
)
from bot.profile_editor import (
    cb_profile_editor,
    ensure_seeded_nickname,
    handle_profile_input,
)
from bot.onboarding import (
    cb_onboarding,
    register_main_menu_renderer,
    render_onboarding_step,
    should_auto_onboard,
)
from bot.start_messages import render_registered_start_text
from core.economy_settings import effective_int, get_economy_state
from core.loyalty import PROFILE_COMPLETION_BONUS
from core.crypto import encrypt, decrypt
from core import client_manager, access, entitlements

logger = logging.getLogger("bot.handlers")

# ── Conversation States ──
(
    STATE_PHONE,
    STATE_2FA,
    STATE_STORAGE_TARGET,
) = range(3)


# ═══════════════════════════════════
# Helpers
# ═══════════════════════════════════


async def _safe_main_menu_mission_state(tg_id: int) -> tuple[int, bool]:
    """خواندن ایمن بج ماموریت‌ها و وضعیت فعال‌بودن سیستم ماموریت برای منوی اصلی."""
    try:
        from core import missions
        from core.economy_settings import get_setting_bool

        ms_enabled = bool(await get_setting_bool("missions_enabled", True))
        if not ms_enabled:
            return 0, False
        snap = await missions.get_user_missions_snapshot(int(tg_id))
        if snap.get("ok"):
            return int(snap.get("claimable_count") or 0), bool(snap.get("missions_enabled", True))
        return 0, bool(snap.get("missions_enabled", True))
    except Exception:
        return 0, True


def main_kb(
    tg_id: int,
    has_account: bool,
    *,
    allowed_features: AbstractSet[str] = frozenset(),
    claimable_missions: int = 0,
    missions_enabled: bool = True,
    free_games_open: bool = False,
    has_sub: bool = True,
):
    """منوی اصلی fail-closed — برای ساخت async از main_kb_for_user استفاده کنید."""
    from bot.keyboards import main_menu_kb
    return main_menu_kb(
        has_account,
        is_admin=is_admin_id(tg_id),
        allowed_features=allowed_features,
        claimable_missions=claimable_missions,
        missions_enabled=missions_enabled,
        free_games_open=free_games_open,
        has_sub=has_sub,
    )


async def main_kb_for_user(
    tg_id: int,
    has_account: bool,
    db_user_id: int | None = None,
):
    """ساخت منوی اصلی فیلترشده بر اساس سطح و دسترسی‌های مؤثر کاربر."""
    user = await db.get_user_by_db_id(int(db_user_id)) if db_user_id is not None else await db.get_user(tg_id)
    uid = user["id"] if user else db_user_id
    if uid is None:
        allowed: AbstractSet[str] = frozenset()
    else:
        allowed = await entitlements.get_effective_features(int(uid))
    free_games_open = await entitlements.can_access_games_for_free(user)
    has_sub = await check_subscription(user) if (free_games_open and has_account and user) else True
    claimable_missions, missions_enabled = await _safe_main_menu_mission_state(tg_id)
    return main_kb(
        tg_id,
        has_account,
        allowed_features=allowed,
        claimable_missions=claimable_missions,
        missions_enabled=missions_enabled,
        free_games_open=free_games_open,
        has_sub=has_sub,
    )


async def get_or_create_user(update: Update) -> dict:
    tg_user = update.effective_user
    user = await db.get_user(tg_user.id)
    if not user:
        user = await db.create_user(
            telegram_id=tg_user.id,
            first_name=tg_user.first_name or "",
            username=tg_user.username or "",
        )
        await db.audit_log(user["id"], "register", "New user")
    return user


async def safe_send(chat, text: str, retries: int = 3, **kwargs):
    for attempt in range(retries):
        try:
            return await chat.send_message(text, **kwargs)
        except RetryAfter as e:
            await asyncio.sleep(int(getattr(e, "retry_after", 1)) + 1)
        except (TimedOut, NetworkError):
            if attempt < retries - 1:
                await asyncio.sleep(1 + attempt)
            else:
                raise


def extract_storage_feature(callback_data: str, suffix: str) -> str:
    prefix = "starget_"
    if not callback_data.startswith(prefix) or not callback_data.endswith(suffix):
        raise ValueError("Invalid callback data")
    return callback_data[len(prefix):-len(suffix)]


# ═══════════════════════════════════
# /start
# ═══════════════════════════════════


async def render_main_menu_for_user(
    tg_user,
    user: dict,
    *,
    is_registered: bool = True,
):
    """رندر مشترک متن و کیبورد منوی اصلی برای /start، back_main و پایان تور شروع."""
    tg_id = getattr(tg_user, "id", None) or int(user["telegram_id"])
    name = (getattr(tg_user, "first_name", None) or user.get("first_name") or "کاربر")
    session = await db.get_session(int(user["id"]))
    markup = await main_kb_for_user(
        tg_id, access.is_session_usable(session), db_user_id=int(user["id"])
    )
    if is_registered or is_admin_id(tg_id):
        text = await render_registered_start_text(tg_user, user)
    else:
        text = t("welcome", name=html.escape(str(name)))
    return text, markup


register_main_menu_renderer(render_main_menu_for_user)

_REF_START_RE = re.compile(r"^ref_([Uu]\d{6}|[1-9]\d{0,9})$")

_TRANSIENT_FSM_KEYS: tuple[str, ...] = (
    "ae_input",
    "bc_draft",
    "profile_input",
    "ef_input",
    "cp_input",
    "entered_code",
    "phone_code_hash",
    "login_phone",
    "login_phone_hash",
    "mon_source_ref",
    "mon_source_title",
    "mon_source_info",
    "mon_picker_open",
    "mon_back_cb",
    "fwd",
    "fwd_pending_join",
    "fwd_picker_open",
    "receipt_plan_title",
    "user_msg_target",
    "user_msg_text",
    "joiner_picker_open",
    "storage_picker_open",
    "awaiting_ab_src",
    "awaiting_ab_dest",
    "ab_picker_open",
    "ab_wizard",
    "ab_edit_dest_id",
)


def _has_active_picker_or_awaiting(ud: dict | None) -> bool:
    if not isinstance(ud, dict):
        return False
    if any(
        ud.get(k)
        for k in (
            "joiner_picker_open",
            "storage_picker_open",
            "mon_picker_open",
            "fwd_picker_open",
            "ab_picker_open",
            "mon_source_ref",
            "mon_source_title",
            "mon_source_info",
            "fwd",
            "fwd_pending_join",
            "ab_wizard",
        )
    ):
        return True
    return any(isinstance(k, str) and k.startswith("awaiting_") and ud.get(k) for k in ud)


async def _dismiss_joiner_picker_if_open(
    context: ContextTypes.DEFAULT_TYPE | None,
    chat_id: int | None,
) -> bool:
    ud = getattr(context, "user_data", None)
    if not isinstance(ud, dict):
        return False
    was_open = any(
        ud.pop(k, None)
        for k in (
            "joiner_picker_open",
            "storage_picker_open",
            "mon_picker_open",
            "fwd_picker_open",
            "ab_picker_open",
        )
    )
    if was_open:
        from bot.chat_picker import dismiss_reply_picker

        return await dismiss_reply_picker(getattr(context, "bot", None), chat_id)
    return False


def _clear_user_fsm_state(context: ContextTypes.DEFAULT_TYPE | None) -> None:
    """پاکسازی کامل stateهای موقت مکالمه‌ای کاربر/ادمین هنگام تغییر مسیر."""
    ud = getattr(context, "user_data", None)
    if not isinstance(ud, dict):
        return
    for k in _TRANSIENT_FSM_KEYS:
        ud.pop(k, None)
    for k in [key for key in list(ud.keys()) if isinstance(key, str) and key.startswith("awaiting_")]:
        ud.pop(k, None)
    ud.pop("_dismiss_picker_on_cmd", None)


async def _maybe_send_promo_channel_start_prompt(
    update: Update,
    tg_user,
    user: dict,
) -> None:
    """ارسال کارت غیرمسدودکننده عضویت کانال فقط در /start عادی یا رفرال."""
    msg = getattr(update, "message", None)
    if msg is None or tg_user is None:
        return
    if bool(user.get("is_banned")) and not is_admin_id(tg_user.id):
        return
    try:
        card = await build_promo_start_prompt_card(int(tg_user.id))
        if card is None:
            return
        promo_text, promo_kb = card
        await msg.reply_text(
            promo_text,
            parse_mode="HTML",
            reply_markup=promo_kb,
            disable_web_page_preview=True,
        )
    except Exception as exc:
        logger.debug(f"promo start prompt skipped: {exc}")


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ud = getattr(context, "user_data", None)
    chat_id = getattr(getattr(update, "effective_chat", None), "id", None)
    had_active_flow = bool(
        isinstance(ud, dict)
        and (ud.pop("_dismiss_picker_on_cmd", None) or _has_active_picker_or_awaiting(ud))
    )
    _clear_user_fsm_state(context)
    if had_active_flow:
        from telegram import ReplyKeyboardRemove
        from bot.chat_picker import dismiss_reply_picker

        dismissed = await dismiss_reply_picker(
            getattr(context, "bot", None),
            chat_id,
            text="✖️ انتخابگر بسته شد.",
        )
        if not dismissed and getattr(update, "message", None) is not None:
            await update.message.reply_text(
                "✖️ انتخابگر بسته شد.",
                reply_markup=ReplyKeyboardRemove(),
            )
    tg_user = update.effective_user
    clear_stake_prompts_for_user(
        getattr(getattr(update, "effective_chat", None), "id", None),
        tg_user.id,
    )
    existing_user = await db.get_user(tg_user.id)
    was_registered = existing_user is not None
    if existing_user is not None:
        user = existing_user
    else:
        user = await db.create_user(
            telegram_id=tg_user.id,
            first_name=tg_user.first_name or "",
            username=tg_user.username or "",
        )
        await db.audit_log(user["id"], "register", "New user")
    snap_eco, overrides_eco = await get_economy_state()
    ref_enabled = bool(snap_eco.get("referral_enabled", 1))
    pf_bonus = effective_int(overrides_eco, "profile_completion_bonus", PROFILE_COMPLETION_BONUS)

    args = getattr(context, "args", None)
    if args and ref_enabled and not is_admin_id(tg_user.id):
        m = _REF_START_RE.match(str(args[0] or "").strip())
        if m:
            try:
                ref_uid = await db.resolve_referrer_id_from_arg(m.group(1))
                if ref_uid is not None:
                    bound = await db.bind_user_referrer(int(user["id"]), ref_uid)
                    if bound:
                        user = await db.get_user(tg_user.id) or user
            except Exception as exc:
                logger.debug(f"bind_user_referrer skipped: {exc}")
    try:
        user = await ensure_seeded_nickname(tg_user, user)
    except Exception as exc:
        logger.debug(f"nickname seed skipped: {exc}")

    raw_start_arg = str(args[0] or "").strip() if args else ""
    if raw_start_arg == "dice_menu":
        if bool(user.get("is_banned")) and not is_admin_id(tg_user.id):
            return
        await open_dice_menu_message(update, context, show_hub_back=True)
        return
    if raw_start_arg.startswith("ef_") and len(raw_start_arg) > 3:
        if bool(user.get("is_banned")) and not is_admin_id(tg_user.id):
            return
        await handle_esm_famil_deeplink(update, context, raw_start_arg[3:])
        return
    if raw_start_arg.startswith("wh_") and len(raw_start_arg) > 3:
        if bool(user.get("is_banned")) and not is_admin_id(tg_user.id):
            return
        await handle_whisper_start_deeplink(update, context, raw_start_arg[3:])
        return
    if raw_start_arg in ("shop", "profile") or raw_start_arg.startswith("shop_"):
        if bool(user.get("is_banned")) and not is_admin_id(tg_user.id):
            return
        if raw_start_arg == "shop":
            dl_text, dl_kb = await build_start_shop_view(int(user["id"]))
        elif raw_start_arg.startswith("shop_"):
            dl_text, dl_kb = await build_start_shop_view(int(user["id"]), fkey=raw_start_arg[5:])
        else:
            dl_text, dl_kb = await render_user_profile_for_user(tg_user, user)
        await update.message.reply_text(
            dl_text,
            parse_mode="HTML",
            reply_markup=dl_kb,
            disable_web_page_preview=True,
        )
        return

    is_normal_or_ref_start = (not raw_start_arg) or bool(_REF_START_RE.match(raw_start_arg))
    show_ob, mark_seen = await should_auto_onboard(
        user, tg_user.id, args=args
    )
    if show_ob:
        text, markup = await render_onboarding_step(tg_user, user, 0)
        await update.message.reply_text(
            text,
            parse_mode="HTML",
            reply_markup=markup,
            disable_web_page_preview=True,
        )
        if is_normal_or_ref_start:
            await _maybe_send_promo_channel_start_prompt(update, tg_user, user)
        return
    if mark_seen:
        await db.set_user_onboarding_seen(int(user["id"]), True)
        user = await db.get_user(tg_user.id) or user

    text, markup = await render_main_menu_for_user(
        tg_user,
        user,
        is_registered=was_registered,
    )
    if (
        not is_admin_id(tg_user.id)
        and pf_bonus > 0
        and not bool(user.get("profile_bonus_claimed", False))
    ):
        text = f"{text}\n\n🎁 با تکمیل «پروفایل من ← اطلاعات کاربری»، +{pf_bonus:,} 🪙 سکه هدیه بگیرید!"
    await update.message.reply_text(
        text,
        parse_mode="HTML",
        reply_markup=markup,
        disable_web_page_preview=True,
    )
    if is_normal_or_ref_start:
        await _maybe_send_promo_channel_start_prompt(update, tg_user, user)


# ═══════════════════════════════════
# Callbacks: منو
# ═══════════════════════════════════


async def cb_back_main(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if getattr(update, "effective_user", None) is not None:
        clear_stake_prompts_for_user(
            getattr(getattr(query, "message", None), "chat_id", None),
            update.effective_user.id,
        )
    await _dismiss_joiner_picker_if_open(
        context,
        getattr(getattr(query, "message", None), "chat_id", None),
    )
    _clear_user_fsm_state(context)
    await query.answer()
    user = await get_or_create_user(update)
    text, markup = await render_main_menu_for_user(update.effective_user, user)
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


async def cb_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user = await get_or_create_user(update)
    session = await db.get_session(user["id"])
    if not access.is_session_usable(session):
        await query.edit_message_text(t("error_no_account"), reply_markup=back_kb())
        return
    status = access.status_label(session)
    has_sub = await check_subscription(user)
    plan_text = "✅ فعال" if has_sub else "❌ ندارید"
    await query.edit_message_text(
        t("panel_title", status=html.escape(str(status)), plan=plan_text),
        reply_markup=await main_kb_for_user(
            update.effective_user.id, True, db_user_id=user["id"]
        ),
        parse_mode="HTML",
    )


# ═══════════════════════════════════
# قابلیت‌ها
# ═══════════════════════════════════


async def cb_features(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user = await get_or_create_user(update)
    has_sub = await check_subscription(user)
    if not has_sub:
        await query.edit_message_text(
            t("no_subscription", price=f"{MONTHLY_PRICE_TOMAN:,}"),
            reply_markup=back_kb(),
        )
        return
    session = await db.get_session(user["id"])
    if not access.is_session_usable(session):
        await query.edit_message_text(t("error_no_account"), reply_markup=back_kb())
        return
    allowed = await entitlements.get_effective_features(user["id"])
    features = await db.get_features(user["id"])
    enabled_map = {f["feature_name"]: f["is_enabled"] for f in features}
    await query.edit_message_text(
        "🧩 <b>قابلیت‌ها</b>\n\nروی هر قابلیت بزنید:",
        reply_markup=features_kb(enabled_map, allowed_features=allowed, db_user_id=user["id"]),
        parse_mode="HTML",
    )


async def cb_toggle_feature(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    feature_name = query.data.replace("toggle_", "")

    # noop برای دکمه‌های غیرفعال
    if feature_name == "noop" or query.data == "noop":
        await query.answer()
        return

    user = await get_or_create_user(update)
    has_sub = await check_subscription(user)
    if not has_sub:
        await query.answer("❌ اشتراک ندارید", show_alert=True)
        return

    from core.client_manager import get_client
    from core.plugin_manager import (
        TOGGLEABLE_PLUGINS,
        enable_plugin,
        disable_plugin,
    )

    # قابلیتی که پلاگین ندارد، نباید اصلاً قابل روشن کردن باشد
    if feature_name not in TOGGLEABLE_PLUGINS:
        await query.answer("❌ این قابلیت پشتیبانی نمی‌شود", show_alert=True)
        return

    if not await entitlements.is_feature_allowed(user["id"], feature_name):
        await query.answer("⛔ این بخش در دسترس نیست.", show_alert=True)
        allowed = await entitlements.get_effective_features(user["id"])
        features = await db.get_features(user["id"])
        enabled_map = {f["feature_name"]: f["is_enabled"] for f in features}
        session = await db.get_session(user["id"])
        from bot.keyboards import ALWAYS_ON_FEATURES, TOGGLEABLE_FEATURES
        vis_keys = {f[0] for f in ALWAYS_ON_FEATURES + TOGGLEABLE_FEATURES}
        if allowed & vis_keys:
            await query.edit_message_text(
                "🧩 <b>قابلیت‌ها</b>\n\nروی هر قابلیت بزنید:",
                reply_markup=features_kb(enabled_map, allowed_features=allowed, db_user_id=user["id"]),
                parse_mode="HTML",
            )
        else:
            name = update.effective_user.first_name or "کاربر"
            await query.edit_message_text(
                t("welcome", name=name),
                reply_markup=main_kb(
                    update.effective_user.id,
                    session is not None,
                    allowed_features=allowed,
                ),
            )
        return

    client = await get_client(user["id"])
    if not client:
        await query.answer("❌ اکانت متصل نیست", show_alert=True)
        return

    features = await db.get_features(user["id"])
    enabled_map = {f["feature_name"]: f["is_enabled"] for f in features}
    is_on = enabled_map.get(feature_name, False)
    new_state = not is_on

    # اول پلاگین، بعد ذخیره در DB (تا وضعیت نمایش‌داده‌شده واقعی باشد)
    if new_state:
        loaded = await enable_plugin(user["id"], feature_name, client)
        if not loaded:
            await query.answer("❌ فعال‌سازی ناموفق بود", show_alert=True)
            return
    else:
        await disable_plugin(user["id"], feature_name)

    await db.set_feature(user["id"], feature_name, new_state)
    await db.audit_log(
        user["id"], "feature_toggle",
        f"{feature_name} -> {'ON' if new_state else 'OFF'}",
    )

    from bot.keyboards import ALL_FEATURES
    fname = ALL_FEATURES.get(feature_name, feature_name)
    await query.answer(f"{'✅' if new_state else '❌'} {fname}", show_alert=False)

    allowed = await entitlements.get_effective_features(user["id"])
    enabled_map[feature_name] = new_state
    await query.edit_message_text(
        "🧩 <b>قابلیت‌ها</b>\n\nروی هر قابلیت بزنید:",
        reply_markup=features_kb(enabled_map, allowed_features=allowed, db_user_id=user["id"]),
        parse_mode="HTML",
    )


# ═══════════════════════════════════
# ذخیره‌سازی
# ═══════════════════════════════════


async def cb_storage(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    ud = getattr(context, "user_data", None)
    if isinstance(ud, dict):
        ud.pop("mon_back_cb", None)
        ud.pop("awaiting_storage_target", None)
        if ud.pop("storage_picker_open", None):
            from bot.chat_picker import dismiss_reply_picker

            _cid = getattr(getattr(query, "message", None), "chat_id", None) or (
                update.effective_user.id if update.effective_user else None
            )
            await dismiss_reply_picker(getattr(context, "bot", None), _cid)
    user = await get_or_create_user(update)
    session = await db.get_session(user["id"])
    if not access.is_session_usable(session):
        await query.edit_message_text(t("error_no_account"), reply_markup=back_kb())
        return
    allowed = await entitlements.get_effective_features(user["id"])
    await query.edit_message_text(
        "📂 <b>مسیر ذخیره</b>\n\nبرای هر قابلیت مقصد را مشخص کنید:",
        reply_markup=storage_menu_kb(allowed_features=allowed),
        parse_mode="HTML",
    )


async def _deny_storage_stale(query, update, user: dict) -> None:
    await query.answer("⛔ این بخش در دسترس نیست.", show_alert=True)
    allowed = await entitlements.get_effective_features(user["id"])
    await query.edit_message_text(
        "📂 <b>مسیر ذخیره</b>\n\nبرای هر قابلیت مقصد را مشخص کنید:",
        reply_markup=storage_menu_kb(allowed_features=allowed),
        parse_mode="HTML",
    )


async def cb_storage_feature(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    feature_name = query.data.replace("storage_", "", 1)
    from bot.keyboards import STORAGE_FEATURES
    valid_storage = {k for k, _ in STORAGE_FEATURES}
    if feature_name not in valid_storage:
        await query.answer("❌ قابلیت نامعتبر است", show_alert=True)
        return
    user = await get_or_create_user(update)
    if not await entitlements.is_feature_allowed(user["id"], feature_name):
        await _deny_storage_stale(query, update, user)
        return
    await query.answer()
    target = await db.get_storage_target(user["id"], feature_name)
    current = "تنظیم نشده"
    if target:
        current = (
            "💾 پیام‌های ذخیره‌شده (Saved Messages)"
            if target["target_type"] == "saved"
            else f"📢 {target.get('target_title', target['target_id'])}"
        )
    fname = ALL_FEATURES.get(feature_name, feature_name)
    await query.edit_message_text(
        f"📂 <b>{html.escape(str(fname))}</b>\n\nمسیر فعلی: {html.escape(str(current))}\n\nمقصد جدید:",
        reply_markup=storage_target_kb(feature_name),
        parse_mode="HTML",
    )


async def cb_storage_target_saved(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    try:
        feature_name = extract_storage_feature(query.data, "_saved")
    except ValueError:
        await query.answer()
        await query.edit_message_text(t("error_general"), reply_markup=back_kb("storage"))
        return
    user = await get_or_create_user(update)
    if not await entitlements.is_feature_allowed(user["id"], feature_name):
        await _deny_storage_stale(query, update, user)
        return
    await query.answer()
    me_id = update.effective_user.id
    client = await client_manager.get_client(user["id"])
    if client:
        try:
            sb_me = await client.get_me()
            if sb_me and getattr(sb_me, "id", None):
                me_id = sb_me.id
        except Exception:
            pass
    await db.set_storage_target(user["id"], feature_name, "saved", me_id, "Saved Messages")
    from core.plugin_manager import get_active_plugins
    for p in get_active_plugins(user["id"]).values():
        if hasattr(p, "invalidate_storage_cache"):
            p.invalidate_storage_cache(feature_name)
    await db.audit_log(user["id"], "storage_set", f"{feature_name} -> saved")
    await query.edit_message_text(
        t("storage_set", feature=feature_name, target="Saved Messages"),
        reply_markup=back_kb("storage"),
    )


# ============================================================
# کلیک روی دکمه ثبت کانال سفارشی برای ذخیره‌سازی
# ============================================================
async def cb_storage_target_custom(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    try:
        feature_name = extract_storage_feature(query.data, "_custom")
    except ValueError:
        await query.answer()
        await query.edit_message_text(
            t("error_general"),
            reply_markup=back_kb("storage"),
        )
        return
    user = await get_or_create_user(update)
    if not await entitlements.is_feature_allowed(user["id"], feature_name):
        await _deny_storage_stale(query, update, user)
        return
    await query.answer()  # پاسخ فوری به تلگرام برای جلوگیری از لودینگ دکمه

    context.user_data["awaiting_storage_target"] = feature_name
    context.user_data["storage_picker_open"] = True
    safe_feature = html.escape(str(ALL_FEATURES.get(feature_name, feature_name)))

    # استفاده از HTML امن به جای Markdown
    text = (
        f"📢 <b>تنظیم مقصد برای «{safe_feature}»</b>\n\n"
        f"می‌توانی با دکمه‌های پایین مستقیم 📢 کانال یا 👥 گروه را انتخاب کنی،\n"
        f"یا آیدی عددی / یوزرنیم مقصد را بفرستی:\n\n"
        f"مثال:\n"
        f"<code>-1001234567890</code>\n"
        f"<code>@my_channel</code>\n\n"
        f"برای انصراف «❌ انصراف» را بزن یا /cancel بفرست."
    )

    await query.edit_message_text(
        text,
        reply_markup=back_kb("storage"),
        parse_mode="HTML",
    )
    _bot = getattr(context, "bot", None)
    _chat_id = getattr(getattr(query, "message", None), "chat_id", None) or (
        update.effective_user.id if update.effective_user else None
    )
    if _bot is not None and callable(getattr(_bot, "send_message", None)) and _chat_id:
        try:
            from bot.chat_picker import build_storage_dest_picker_keyboard

            await _bot.send_message(
                chat_id=int(_chat_id),
                text="👇 از دکمه‌های زیر انتخاب کن یا روی «❌ انصراف» بزن:",
                reply_markup=build_storage_dest_picker_keyboard(),
            )
        except Exception as exc:
            logger.debug(f"storage picker send failed: {exc}")
    elif getattr(query, "message", None) is not None and callable(getattr(query.message, "reply_text", None)):
        from bot.chat_picker import build_storage_dest_picker_keyboard

        await query.message.reply_text(
            "👇 از دکمه‌های زیر انتخاب کن یا روی «❌ انصراف» بزن:",
            reply_markup=build_storage_dest_picker_keyboard(),
        )


# ============================================================
# انتخاب مسیر از کانال/گروه‌های مالک (فقط creator)
# ============================================================
STORAGE_OWN_PER_PAGE = 8

async def cb_storage_target_owned(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data  # starget_{feature}_own
    feature_name = data[len("starget_"):-len("_own")]
    if feature_name not in [k for k,_ in __import__("bot.keyboards", fromlist=["STORAGE_FEATURES"]).STORAGE_FEATURES]:
        await query.answer()
        await query.edit_message_text(t("error_general"), reply_markup=back_kb("storage"))
        return
    user = await get_or_create_user(update)
    if not await entitlements.is_feature_allowed(user["id"], feature_name):
        await _deny_storage_stale(query, update, user)
        return
    await query.answer()
    from core import forwarder as fw
    try:
        items = await fw.load_dialogs(user["id"])
    except ValueError as e:
        msg = "❌ اکانت متصل نیست." if str(e) == "account_not_connected" else "❌ خواندن لیست چت‌ها ناموفق بود."
        await query.edit_message_text(msg, reply_markup=back_kb("storage"))
        return
    owned = fw.filter_owned_dialogs(items)
    pages = max(1, (len(owned) + STORAGE_OWN_PER_PAGE - 1) // STORAGE_OWN_PER_PAGE)
    chunk = owned[0:STORAGE_OWN_PER_PAGE]
    fname = ALL_FEATURES.get(feature_name, feature_name)
    text = (
        f"👑 <b>کانال‌ها و گروه‌های شما (فقط مالک)</b>\n\n"
        f"برای «{html.escape(str(fname))}» یک مقصد انتخاب کنید:\n"
        f"تعداد مالک: {len(owned)} — صفحه 1 از {pages}\n\n"
        f"فقط چت‌هایی که شما مالک (creator) آن هستید نمایش داده می‌شود؛ با دسترسی تضمین‌شده."

    )
    if not owned:
        text += "\n📭 هیچ کانال/گروهی که مالکش باشید پیدا نشد."
    await query.edit_message_text(text, reply_markup=storage_owned_kb(chunk, 0, pages, feature_name), parse_mode="HTML")


async def cb_storage_owned_page(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    import re
    m = re.match(r"^starget_(.+)_own_p(\d+)$", query.data)
    if not m:
        await query.answer()
        await query.edit_message_text(t("error_general"), reply_markup=back_kb("storage"))
        return
    feature_name, page_str = m.group(1), m.group(2)
    page = int(page_str)
    user = await get_or_create_user(update)
    if not await entitlements.is_feature_allowed(user["id"], feature_name):
        await _deny_storage_stale(query, update, user)
        return
    await query.answer()
    from core import forwarder as fw
    try:
        items = await fw.load_dialogs(user["id"])
    except ValueError as e:
        msg = "❌ اکانت متصل نیست." if str(e) == "account_not_connected" else "❌ خواندن لیست چت‌ها ناموفق بود."
        await query.edit_message_text(msg, reply_markup=back_kb("storage"))
        return
    owned = fw.filter_owned_dialogs(items)
    pages = max(1, (len(owned) + STORAGE_OWN_PER_PAGE - 1) // STORAGE_OWN_PER_PAGE)
    page = max(0, min(page, pages - 1))
    chunk = owned[page * STORAGE_OWN_PER_PAGE:(page + 1) * STORAGE_OWN_PER_PAGE]
    fname = ALL_FEATURES.get(feature_name, feature_name)
    text = (
        f"👑 <b>کانال‌ها و گروه‌های شما (فقط مالک)</b>\n\n"
        f"برای «{html.escape(str(fname))}» یک مقصد انتخاب کنید:\n"
        f"تعداد مالک: {len(owned)} — صفحه {page+1} از {pages}\n\n"
        f"فقط چت‌هایی که شما مالک (creator) آن هستید نمایش داده می‌شود؛ با دسترسی تضمین‌شده."

    )
    await query.edit_message_text(text, reply_markup=storage_owned_kb(chunk, page, pages, feature_name), parse_mode="HTML")


async def cb_storage_owned_pick(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    import re
    m = re.match(r"^starget_(.+)_own_i(\d+)$", query.data or "")
    if not m:
        await query.answer()
        await query.edit_message_text(t("error_general"), reply_markup=back_kb("storage"))
        return
    feature_name, idx_str = m.group(1), m.group(2)
    idx = int(idx_str)
    user = await get_or_create_user(update)
    if not await entitlements.is_feature_allowed(user["id"], feature_name):
        await _deny_storage_stale(query, update, user)
        return
    from core import forwarder as fw
    from telethon import utils
    item = fw.get_dialog(user["id"], idx)
    if not item:
        await query.answer("لیست قدیمی شده؛ دوباره باز کنید", show_alert=True)
        return
    # اطمینان: فقط مالک اجازه دارد
    ent = item.get("entity")
    if not fw.is_owner(ent):
        await query.answer("❌ فقط کانال/گروهی که مالکش هستید قابل انتخاب است", show_alert=True)
        return
    try:
        target_id = utils.get_peer_id(ent)
    except Exception:
        await query.answer()
        await query.edit_message_text("❌ آیدی مقصد نامعتبر است.", reply_markup=back_kb("storage"))
        return
    target_title = item.get("name") or str(target_id)
    safe_title = html.escape(str(target_title))
    safe_feature = html.escape(str(ALL_FEATURES.get(feature_name, feature_name)))
    try:
        await db.set_storage_target(user["id"], feature_name, "custom", target_id, target_title)
        from core.plugin_manager import get_active_plugins
        for p in get_active_plugins(user["id"]).values():
            if hasattr(p, "invalidate_storage_cache"):
                p.invalidate_storage_cache(feature_name)
        await db.audit_log(user["id"], "storage_set", f"{feature_name} -> {target_title} ({target_id}) [owned]")
    except Exception as e:
        logger.error(f"DB storage save failed (owned): {e}")
        await query.answer()
        await query.edit_message_text("❌ خطا در ذخیره اطلاعات در دیتابیس.", reply_markup=back_kb("storage"))
        return
    await query.answer("✅ ذخیره شد")
    await query.edit_message_text(
        f"✅ مسیر ذخیره «<b>{safe_feature}</b>» با موفقیت تنظیم شد:\n\n"
        f"📂 نام مقصد: <b>{safe_title}</b>\n"
        f"🔖 آیدی عددی: <code>{target_id}</code>\n"
        f"👑 مالک: شما",
        reply_markup=back_kb("storage"),
        parse_mode="HTML",
    )


# ============================================================
# دریافت و پردازش آیدی/یوزرنیم کانال ارسالی کاربر
# ============================================================
async def handle_storage_target_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = await get_or_create_user(update)
    feature_name = context.user_data.get("awaiting_storage_target")

    if not feature_name:
        return

    if not await entitlements.is_feature_allowed(user["id"], feature_name):
        context.user_data.pop("awaiting_storage_target", None)
        session = await db.get_session(user["id"])
        await update.message.reply_text(
            "⛔ این بخش در دسترس نیست.",
            reply_markup=await main_kb_for_user(
                update.effective_user.id, session is not None, db_user_id=user["id"]
            ),
        )
        return

    text = update.message.text.strip()
    safe_text = html.escape(text)

    # اعتبارسنجی سختگیرانه
    is_username = text.startswith("@") and len(text) > 1
    is_numeric = text.lstrip("-").isdigit()

    if not (is_username or is_numeric):
        await update.message.reply_text(
            "❌ <b>فرمت نامعتبر است.</b>\n\n"
            "لطفاً یکی از این فرمت‌ها را بفرستید:\n"
            "• یوزرنیم با @ (مثل <code>@channel</code>)\n"
            "• آیدی عددی (مثل <code>-1001234567890</code>)\n\n"
            "برای انصراف /cancel بزنید.",
            parse_mode="HTML",
        )
        return

    from core.client_manager import get_client
    client = await get_client(user["id"])

    if not client:
        await update.message.reply_text(
            "❌ اکانت متصل نیست. ابتدا اکانت خود را وصل کنید.",
            reply_markup=await main_kb_for_user(
                update.effective_user.id, False, db_user_id=user["id"]
            ),
        )
        context.user_data.pop("awaiting_storage_target", None)
        return

    target_id = 0
    target_title = text

    try:
        from telethon import utils
        from plugins.base import resolve_entity_safe
        ref = int(text) if is_numeric else text
        entity = await resolve_entity_safe(client, ref, logger)
        if not entity:
            raise ValueError("Entity not found or incomplete")
        target_id = utils.get_peer_id(entity)

        if hasattr(entity, "title") and entity.title:
            target_title = entity.title
        elif hasattr(entity, "first_name") and entity.first_name:
            target_title = entity.first_name

        logger.info(f"Resolved storage: {text} -> {target_id} ({target_title})")

    except Exception as e:
        logger.warning(f"Resolve failed for {text}: {e}")
        await update.message.reply_text(
            f"❌ کانال یا گروه «<b>{safe_text}</b>» پیدا نشد.\n\n"
            f"📌 <b>دلایل احتمالی:</b>\n"
            f"۱. اکانت سلف‌بات شما هنوز عضو این کانال نشده است.\n"
            f"۲. یوزرنیم یا آیدی وارد شده اشتباه است.\n"
            f"۳. کانال حذف شده یا خصوصی است.\n\n"
            f"لطفاً مجدداً ارسال کنید یا برای انصراف /cancel بزنید.",
            parse_mode="HTML",
        )
        return

    if not target_id:
        await update.message.reply_text("❌ آیدی مقصد نامعتبر است. مجدداً تلاش کنید.")
        return

    safe_title = html.escape(str(target_title))
    safe_feature = html.escape(feature_name)

    try:
        await db.set_storage_target(
            user["id"], feature_name, "custom",
            target_id, target_title,
        )
        from core.plugin_manager import get_active_plugins
        for p in get_active_plugins(user["id"]).values():
            if hasattr(p, "invalidate_storage_cache"):
                p.invalidate_storage_cache(feature_name)
        await db.audit_log(
            user["id"], "storage_set",
            f"{feature_name} -> {target_title} ({target_id})",
        )
    except Exception as e:
        logger.error(f"DB storage save failed: {e}")
        await update.message.reply_text("❌ خطا در ذخیره اطلاعات در دیتابیس.")
        context.user_data.pop("awaiting_storage_target", None)
        context.user_data.pop("storage_picker_open", None)
        return

    context.user_data.pop("awaiting_storage_target", None)
    was_picker = bool(context.user_data.pop("storage_picker_open", None))
    if was_picker:
        from telegram import ReplyKeyboardRemove

        await update.message.reply_text(
            "✅ مقصد ذخیره تنظیم شد.",
            reply_markup=ReplyKeyboardRemove(),
        )

    await update.message.reply_text(
        f"✅ مسیر ذخیره «<b>{safe_feature}</b>» با موفقیت تنظیم شد:\n\n"
        f"📂 نام مقصد: <b>{safe_title}</b>\n"
        f"🔖 آیدی عددی: <code>{target_id}</code>",
        reply_markup=await main_kb_for_user(
            update.effective_user.id, True, db_user_id=user["id"]
        ),
        parse_mode="HTML",
    )


async def handle_joiner_dest_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """دریافت و تنظیم مقصد ذخیره‌ی جوینر از پی‌وی ربات (`awaiting_joiner_dest`)."""
    user = await get_or_create_user(update)
    if not await entitlements.is_feature_allowed(user["id"], "joiner"):
        context.user_data.pop("awaiting_joiner_dest", None)
        session = await db.get_session(user["id"])
        await update.message.reply_text(
            "⛔ این بخش در دسترس نیست.",
            reply_markup=await main_kb_for_user(
                update.effective_user.id, session is not None, db_user_id=user["id"]
            ),
        )
        return

    from bot.ui_theme import styled_button
    from telegram import InlineKeyboardMarkup

    cancel_kb = InlineKeyboardMarkup([
        [styled_button("❌ انصراف", callback_data="sp:jn:menu", style="danger")]
    ])
    back_jn_kb = InlineKeyboardMarkup([
        [styled_button("⚙️ بازگشت به تنظیمات جوینر", callback_data="sp:jn:menu", style="primary")]
    ])

    raw_text = (getattr(update.message, "text", None) or "").strip()
    if raw_text in ("❌ انصراف", "انصراف"):
        context.user_data.pop("awaiting_joiner_dest", None)
        context.user_data.pop("joiner_picker_open", None)
        from telegram import ReplyKeyboardRemove
        from bot.special import _render_joiner_settings

        await update.message.reply_text(
            "✖️ تعیین مقصد لغو شد.",
            reply_markup=ReplyKeyboardRemove(),
        )
        j_txt, j_kb = await _render_joiner_settings(user["id"])
        await update.message.reply_text(
            j_txt,
            parse_mode="HTML",
            reply_markup=j_kb,
            disable_web_page_preview=True,
        )
        return

    low = raw_text.lower()
    if low in ("me", "saved", "ذخیره", "سیو"):
        context.user_data.pop("awaiting_joiner_dest", None)
        was_picker = bool(context.user_data.pop("joiner_picker_open", None))
        await db.set_storage_target(user["id"], "joiner", "saved")
        if was_picker:
            from bot.chat_picker import dismiss_reply_picker

            await dismiss_reply_picker(
                getattr(context, "bot", None),
                getattr(getattr(update, "effective_chat", None), "id", None),
                text="💾 مقصد انتخاب شد.",
            )
        await update.message.reply_text(
            "💾 مقصد ذخیره‌ی جوینر روی «<b>پیام‌های ذخیره‌شده</b>» تنظیم شد.",
            parse_mode="HTML",
            reply_markup=back_jn_kb,
        )
        return

    # پشتیبانی از لینک t.me/<username> علاوه بر @username و آیدی عددی
    ref_text = raw_text
    m_link = re.match(r"^(?:https?://)?(?:t|telegram)\.me/([A-Za-z][A-Za-z0-9_]{3,31})/?$", raw_text, re.IGNORECASE)
    if m_link:
        ref_text = f"@{m_link.group(1)}"

    is_username = ref_text.startswith("@") and len(ref_text) > 1
    is_numeric = ref_text.lstrip("-").isdigit()
    if not (is_username or is_numeric):
        await update.message.reply_text(
            "❌ <b>فرمت نامعتبر است.</b>\n\n"
            "لطفاً آیدی عددی (مثل <code>-1001234567890</code>)، یوزرنیم (<code>@channel</code>) "
            "یا لینک کانال را بفرستید:",
            parse_mode="HTML",
            reply_markup=cancel_kb,
        )
        return

    client = client_manager.active_clients.get(user["id"]) or await client_manager.get_client(user["id"])
    if not client:
        context.user_data.pop("awaiting_joiner_dest", None)
        was_picker = bool(context.user_data.pop("joiner_picker_open", None))
        if was_picker:
            from bot.chat_picker import dismiss_reply_picker

            await dismiss_reply_picker(
                getattr(context, "bot", None),
                getattr(getattr(update, "effective_chat", None), "id", None),
            )
        await update.message.reply_text(
            "⚠️ اکانت سلف‌باتت متصل نیست؛ اول اکانت را وصل کن.",
            reply_markup=back_jn_kb,
        )
        return

    try:
        from telethon import utils
        from plugins.base import resolve_entity_safe

        ref = int(ref_text) if is_numeric else ref_text
        entity = await resolve_entity_safe(client, ref, logger)
        if not entity:
            raise ValueError("Entity not found")
        target_id = utils.get_peer_id(entity)
        target_title = (
            getattr(entity, "title", None)
            or getattr(entity, "first_name", None)
            or str(target_id)
        )
    except Exception as exc:
        logger.debug(f"Joiner dest resolve failed ({raw_text}): {type(exc).__name__}")
        await update.message.reply_text(
            f"❌ کانال یا گروه «<b>{html.escape(raw_text[:80])}</b>» پیدا نشد یا عضو نیستی.\n\n"
            "لطفاً دوباره بفرست یا «انصراف» بزن:",
            parse_mode="HTML",
            reply_markup=cancel_kb,
        )
        return

    if not target_id:
        await update.message.reply_text(
            "❌ آیدی مقصد نامعتبر است. لطفاً دوباره بفرست:",
            reply_markup=cancel_kb,
        )
        return

    await db.set_storage_target(
        user["id"],
        "joiner",
        "custom",
        int(target_id),
        str(target_title)[:255],
    )
    context.user_data.pop("awaiting_joiner_dest", None)
    was_picker = bool(context.user_data.pop("joiner_picker_open", None))
    if was_picker:
        from bot.chat_picker import dismiss_reply_picker

        await dismiss_reply_picker(
            getattr(context, "bot", None),
            getattr(getattr(update, "effective_chat", None), "id", None),
            text="✅ مقصد انتخاب شد.",
        )
    await update.message.reply_text(
        "✅ <b>مقصد ذخیره‌ی جوینر تنظیم شد</b>\n\n"
        f"📂 نام مقصد: <b>{html.escape(str(target_title))}</b>\n"
        f"🔖 آیدی عددی: <code>{int(target_id)}</code>",
        parse_mode="HTML",
        reply_markup=back_jn_kb,
    )


async def handle_shared_chat_picker(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """دریافت نتیجه انتخابگر بومی چت/کانال/گروه/ربات/کاربر تلگرام (CHAT_SHARED / USERS_SHARED)."""
    msg = getattr(update, "effective_message", None) or getattr(update, "message", None)
    if msg is None:
        return
    chat_obj = getattr(update, "effective_chat", None) or getattr(msg, "chat", None)
    if chat_obj is not None and getattr(chat_obj, "type", "private") != "private":
        return

    chat_shared = getattr(msg, "chat_shared", None)
    users_shared = getattr(msg, "users_shared", None)
    if chat_shared is None and users_shared is None:
        return

    from telegram import InlineKeyboardMarkup, ReplyKeyboardRemove
    from telethon.tl import types as tl_types
    from bot.chat_picker import (
        AB_DST_PICKER_REQUEST_IDS,
        AB_SRC_PICKER_REQUEST_IDS,
        ALL_PICKER_REQUEST_IDS,
        FWD_DST_PICKER_REQUEST_IDS,
        FWD_SRC_PICKER_REQUEST_IDS,
        JOINER_PICKER_REQUEST_IDS,
        MON_DST_PICKER_REQUEST_IDS,
        MON_SRC_PICKER_REQUEST_IDS,
        STORAGE_PICKER_REQUEST_IDS,
        build_forward_dest_picker_keyboard,
        build_monitor_dest_picker_keyboard,
        resolve_shared_chat_destination,
        resolve_shared_chat_with_entity,
        resolve_shared_user_destination,
    )
    from bot.special import _render_joiner_settings
    from bot.ui_theme import styled_button
    from core.security import OWN_BOT_LOOP_ERROR_FA, is_own_management_bot

    if chat_shared is not None:
        req_id = getattr(chat_shared, "request_id", None)
        shared_user = None
    else:
        req_id = getattr(users_shared, "request_id", None)
        users_seq = getattr(users_shared, "users", None) or []
        shared_user = users_seq[0] if users_seq else None

    if req_id not in ALL_PICKER_REQUEST_IDS:
        return

    user = await get_or_create_user(update)
    if bool(user.get("is_banned")) and not is_admin_id(update.effective_user.id):
        _clear_user_fsm_state(context)
        return
    ud = getattr(context, "user_data", None)
    chat_id = getattr(getattr(update, "effective_chat", None), "id", None) or getattr(msg, "chat_id", None)

    # ── ۱) مقصد ذخیره‌ی جوینر ──
    if req_id in JOINER_PICKER_REQUEST_IDS:
        if not isinstance(ud, dict) or not ud.get("awaiting_joiner_dest"):
            if isinstance(ud, dict):
                ud.pop("joiner_picker_open", None)
            await msg.reply_text(
                "⏱ این انتخاب منقضی شده است؛ اگر قصد تغییر مقصد جوینر را داری، دوباره از پنل اقدام کن.",
                reply_markup=ReplyKeyboardRemove(),
            )
            return

        if not await entitlements.is_feature_allowed(user["id"], "joiner"):
            ud.pop("awaiting_joiner_dest", None)
            ud.pop("joiner_picker_open", None)
            session = await db.get_session(user["id"])
            await msg.reply_text("⛔ این بخش در دسترس نیست.", reply_markup=ReplyKeyboardRemove())
            await msg.reply_text(
                "منوی اصلی:",
                reply_markup=await main_kb_for_user(
                    update.effective_user.id, session is not None, db_user_id=user["id"]
                ),
            )
            return

        ok, target_id, target_title, err_msg = await resolve_shared_chat_destination(
            user["id"], chat_shared
        )
        if not ok or target_id is None:
            await msg.reply_text(
                f"{err_msg}\n\nمی‌توانی چت دیگری انتخاب کنی یا «❌ انصراف» را بزنی.",
                reply_markup=InlineKeyboardMarkup([
                    [styled_button("❌ انصراف", callback_data="sp:jn:menu", style="danger")]
                ]),
            )
            return

        await db.set_storage_target(
            user["id"],
            "joiner",
            "custom",
            int(target_id),
            str(target_title)[:255],
        )
        ud.pop("awaiting_joiner_dest", None)
        ud.pop("joiner_picker_open", None)

        await msg.reply_text(
            "✅ <b>مقصد ذخیره‌ی جوینر تنظیم شد</b>\n\n"
            f"📂 نام مقصد: <b>{html.escape(str(target_title))}</b>\n"
            f"🔖 آیدی عددی: <code>{int(target_id)}</code>",
            parse_mode="HTML",
            reply_markup=ReplyKeyboardRemove(),
        )
        j_txt, j_kb = await _render_joiner_settings(user["id"])
        await msg.reply_text(
            j_txt,
            parse_mode="HTML",
            reply_markup=j_kb,
            disable_web_page_preview=True,
        )
        return

    # ── ۱.۵) مسیر ذخیره‌سازی (📂 مسیر ذخیره) ──
    if req_id in STORAGE_PICKER_REQUEST_IDS:
        if not isinstance(ud, dict) or not ud.get("awaiting_storage_target"):
            if isinstance(ud, dict):
                ud.pop("storage_picker_open", None)
            await msg.reply_text(
                "⏱ این انتخاب منقضی شده است؛ اگر قصد تغییر مسیر ذخیره را داری، دوباره از بخش «📂 مسیر ذخیره» اقدام کن.",
                reply_markup=ReplyKeyboardRemove(),
            )
            return

        feature_name = str(ud.get("awaiting_storage_target") or "")
        if not await entitlements.is_feature_allowed(user["id"], feature_name):
            ud.pop("awaiting_storage_target", None)
            ud.pop("storage_picker_open", None)
            session = await db.get_session(user["id"])
            await msg.reply_text("⛔ این بخش در دسترس نیست.", reply_markup=ReplyKeyboardRemove())
            await msg.reply_text(
                "منوی اصلی:",
                reply_markup=await main_kb_for_user(
                    update.effective_user.id, session is not None, db_user_id=user["id"]
                ),
            )
            return

        ok, target_id, target_title, err_msg = await resolve_shared_chat_destination(
            user["id"], chat_shared
        )
        if not ok or target_id is None:
            await msg.reply_text(
                f"{err_msg}\n\nمی‌توانی چت دیگری انتخاب کنی یا «❌ انصراف» را بزنی.",
                reply_markup=InlineKeyboardMarkup([
                    [styled_button("❌ انصراف", callback_data="storage", style="danger")]
                ]),
            )
            return

        try:
            await db.set_storage_target(
                user["id"],
                feature_name,
                "custom",
                int(target_id),
                str(target_title)[:255],
            )
            from core.plugin_manager import get_active_plugins
            for p in get_active_plugins(user["id"]).values():
                if hasattr(p, "invalidate_storage_cache"):
                    p.invalidate_storage_cache(feature_name)
            await db.audit_log(
                user["id"],
                "storage_set",
                f"{feature_name} -> {target_title} ({target_id}) [picker]",
            )
        except Exception as exc:
            logger.error(f"DB storage save failed (picker): {exc}")
            await msg.reply_text("❌ خطا در ذخیره اطلاعات در دیتابیس.", reply_markup=ReplyKeyboardRemove())
            ud.pop("awaiting_storage_target", None)
            ud.pop("storage_picker_open", None)
            return

        ud.pop("awaiting_storage_target", None)
        ud.pop("storage_picker_open", None)
        safe_title = html.escape(str(target_title))
        safe_feature = html.escape(str(ALL_FEATURES.get(feature_name, feature_name)))
        await msg.reply_text(
            f"✅ مسیر ذخیره «<b>{safe_feature}</b>» با موفقیت تنظیم شد:\n\n"
            f"📂 نام مقصد: <b>{safe_title}</b>\n"
            f"🔖 آیدی عددی: <code>{int(target_id)}</code>",
            parse_mode="HTML",
            reply_markup=ReplyKeyboardRemove(),
        )
        menu_text, menu_kb = await render_main_menu_for_user(update.effective_user, user)
        await msg.reply_text(
            menu_text,
            parse_mode="HTML",
            reply_markup=menu_kb,
            disable_web_page_preview=True,
        )
        return

    # ── ۲) مبدأ / مقصد مانیتور کانال ──
    if req_id in (MON_SRC_PICKER_REQUEST_IDS | MON_DST_PICKER_REQUEST_IDS):
        want_src = req_id in MON_SRC_PICKER_REQUEST_IDS
        expected_key = "awaiting_mon_source" if want_src else "awaiting_mon_dest"
        if not isinstance(ud, dict) or not ud.get(expected_key):
            if isinstance(ud, dict):
                ud.pop("mon_picker_open", None)
            await msg.reply_text(
                "⏱ این انتخاب منقضی شده است؛ اگر قصد ثبت مسیر مانیتور را داری، دوباره از پنل اقدام کن.",
                reply_markup=ReplyKeyboardRemove(),
            )
            return

        if not await entitlements.is_feature_allowed(user["id"], "channel_monitor"):
            _clear_monitor_fsm(ud)
            session = await db.get_session(user["id"])
            await msg.reply_text("⛔ این بخش در دسترس نیست.", reply_markup=ReplyKeyboardRemove())
            await msg.reply_text(
                "منوی اصلی:",
                reply_markup=await main_kb_for_user(
                    update.effective_user.id, session is not None, db_user_id=user["id"]
                ),
            )
            return

        client = client_manager.active_clients.get(user["id"]) or await client_manager.get_client(user["id"])
        if not client:
            _clear_monitor_fsm(ud)
            session = await db.get_session(user["id"])
            await msg.reply_text(
                "⚠️ اکانت سلف‌باتت متصل نیست؛ اول اکانت را وصل کن.",
                reply_markup=ReplyKeyboardRemove(),
            )
            await msg.reply_text(
                "منوی اصلی:",
                reply_markup=await main_kb_for_user(
                    update.effective_user.id, session is not None, db_user_id=user["id"]
                ),
            )
            return

        if shared_user is not None:
            ok, _ent, target_id, target_title, err_msg = await resolve_shared_user_destination(
                client, shared_user
            )
        else:
            ok, _ent, target_id, target_title, err_msg = await resolve_shared_chat_with_entity(
                client, chat_shared
            )

        if not ok or target_id is None:
            await msg.reply_text(
                f"{err_msg}\n\nمی‌توانی مورد دیگری انتخاب کنی یا «❌ انصراف» را بزنی.",
            )
            return

        if want_src:
            ud["mon_source_ref"] = str(target_id)
            ud["mon_source_title"] = str(target_title)[:255]
            ud["mon_source_info"] = {"id": int(target_id), "title": str(target_title)[:255]}
            ud.pop("awaiting_mon_source", None)
            ud["awaiting_mon_dest"] = True
            ud["mon_picker_open"] = True
            await msg.reply_text(
                f"✅ منبع دریافت شد: <b>{html.escape(str(target_title))}</b> (<code>{int(target_id)}</code>)\n\n"
                "حالا از دکمه‌های پایین <b>مقصد</b> را انتخاب کن، یا آیدی/یوزرنیم/لینک/<code>me</code> بفرست:",
                parse_mode="HTML",
                reply_markup=build_monitor_dest_picker_keyboard(),
            )
            return

        # Monitor destination selected
        src_info = ud.get("mon_source_info") or {}
        src_id = src_info.get("id")
        src_title = src_info.get("title") or str(ud.get("mon_source_ref") or "")
        if not src_id:
            _clear_monitor_fsm(ud)
            await msg.reply_text(
                "❌ منبع مشخص نیست؛ دوباره از منوی مانیتور شروع کن.",
                reply_markup=ReplyKeyboardRemove(),
            )
            return

        if int(src_id) == int(target_id):
            await msg.reply_text("❌ مبدأ و مقصد نمی‌توانند یکسان باشند. مقصد دیگری انتخاب کن یا «❌ انصراف» بزن.")
            return

        await _finalize_monitor_route(
            update, context, user, int(src_id), str(src_title), int(target_id), str(target_title)
        )
        return

    # ── ۳) مبدأ / مقصد فوروارد محتوا ──
    if req_id in (FWD_SRC_PICKER_REQUEST_IDS | FWD_DST_PICKER_REQUEST_IDS):
        want_src = req_id in FWD_SRC_PICKER_REQUEST_IDS
        expected_target = "src" if want_src else "dst"
        if not isinstance(ud, dict) or ud.get("awaiting_fwd_manual") != expected_target:
            if isinstance(ud, dict):
                ud.pop("fwd_picker_open", None)
            await msg.reply_text(
                "⏱ این انتخاب منقضی شده است؛ دوباره از بخش «📥 فوروارد محتوا» اقدام کن.",
                reply_markup=ReplyKeyboardRemove(),
            )
            return

        if not await entitlements.is_feature_allowed(user["id"], "forward_channel"):
            ud.pop("awaiting_fwd_manual", None)
            ud.pop("fwd_picker_open", None)
            await msg.reply_text("⛔ این بخش در دسترس نیست.", reply_markup=ReplyKeyboardRemove())
            return

        client = client_manager.active_clients.get(user["id"]) or await client_manager.get_client(user["id"])
        if not client:
            ud.pop("awaiting_fwd_manual", None)
            ud.pop("fwd_picker_open", None)
            await msg.reply_text(
                "⚠️ اکانت سلف‌باتت متصل نیست؛ اول اکانت را وصل کن.",
                reply_markup=ReplyKeyboardRemove(),
            )
            return

        if shared_user is not None:
            ok, entity, target_id, target_title, err_msg = await resolve_shared_user_destination(
                client, shared_user
            )
        else:
            ok, entity, target_id, target_title, err_msg = await resolve_shared_chat_with_entity(
                client, chat_shared
            )

        if not ok or entity is None:
            await msg.reply_text(
                f"{err_msg}\n\nمی‌توانی چت دیگری انتخاب کنی یا «❌ انصراف» را بزنی.",
            )
            return

        from bot.forward import _same_peer, _state as fwd_state, apply_picked_forward_entity

        if is_own_management_bot(entity):
            await msg.reply_text(OWN_BOT_LOOP_ERROR_FA)
            return

        if not want_src:
            fst = fwd_state(context)
            src_info = fst.get("src") or {}
            if not src_info:
                ud.pop("awaiting_fwd_manual", None)
                ud.pop("fwd_picker_open", None)
                await msg.reply_text("❌ اول چت مبدأ را انتخاب کن.", reply_markup=ReplyKeyboardRemove())
                return
            if _same_peer(src_info.get("entity"), entity):
                await msg.reply_text("❌ مبدأ و مقصد نمی‌توانند یکسان باشند. مقصد دیگری انتخاب کن یا «❌ انصراف» بزن.")
                return

        await apply_picked_forward_entity(
            update,
            context,
            user,
            expected_target,
            entity,
            str(target_title),
            remove_reply_kb=True,
        )
        return

    # ── ۴) مبدأ بکاپ خودکار VIP (فقط پی‌وی یا کانال — بدون گروه) ──
    if req_id in AB_SRC_PICKER_REQUEST_IDS:
        if not isinstance(ud, dict) or not ud.get("awaiting_ab_src"):
            if isinstance(ud, dict):
                ud.pop("ab_picker_open", None)
            await msg.reply_text(
                "⏱ این انتخاب منقضی شده است؛ دوباره از بخش «💾 بکاپ خودکار» اقدام کن.",
                reply_markup=ReplyKeyboardRemove(),
            )
            return

        if not db.is_active_vip(user):
            clear_auto_backup_fsm(ud)
            await msg.reply_text(VIP_ONLY_ALERT_TEXT, reply_markup=ReplyKeyboardRemove())
            menu_text, menu_kb = await render_main_menu_for_user(update.effective_user, user)
            await msg.reply_text(menu_text, parse_mode="HTML", reply_markup=menu_kb, disable_web_page_preview=True)
            return

        client = client_manager.active_clients.get(user["id"]) or await client_manager.get_client(user["id"])
        if not client:
            clear_auto_backup_fsm(ud)
            await msg.reply_text(
                "⚠️ اکانت سلف‌باتت متصل نیست؛ اول اکانت را وصل کن.",
                reply_markup=ReplyKeyboardRemove(),
            )
            menu_text, menu_kb = await render_main_menu_for_user(update.effective_user, user)
            await msg.reply_text(menu_text, parse_mode="HTML", reply_markup=menu_kb, disable_web_page_preview=True)
            return

        if shared_user is not None:
            ok, entity, target_id, target_title, err_msg = await resolve_shared_user_destination(
                client, shared_user
            )
        else:
            ok, entity, target_id, target_title, err_msg = await resolve_shared_chat_with_entity(
                client, chat_shared
            )

        if not ok or entity is None or target_id is None:
            await msg.reply_text(
                f"{err_msg}\n\nمی‌توانی پی‌وی یا کانال دیگری انتخاب کنی یا «❌ انصراف» را بزنی.",
            )
            return

        if isinstance(entity, tl_types.Chat) or bool(getattr(entity, "megagroup", False)):
            await msg.reply_text(
                "❌ بکاپ خودکار فقط برای پی‌وی و کانال‌هاست؛ گروه‌ها پشتیبانی نمی‌شوند.\n"
                "لطفاً یک کاربر یا کانال انتخاب کن یا «❌ انصراف» را بزن."
            )
            return

        existing_sched = await db.get_auto_backup_schedule_by_source(user["id"], int(target_id))
        if existing_sched is not None:
            await msg.reply_text(
                "⚠️ برای این مبدأ قبلاً بکاپ خودکار ثبت شده است.\n"
                "مبدأ دیگری انتخاب کن یا «❌ انصراف» را بزن."
            )
            return

        ud.pop("awaiting_ab_src", None)
        ud.pop("ab_picker_open", None)
        ud["ab_wizard"] = {
            "mode": "create",
            "source_chat_id": int(target_id),
            "source_title": str(target_title)[:255],
            "interval_hours": 24,
            "filters": db.normalize_auto_backup_filters(None),
        }
        await msg.reply_text(
            f"✅ <b>مبدأ بکاپ انتخاب شد:</b> \u2068{html.escape(str(target_title))}\u2069 (<code>{int(target_id)}</code>)",
            parse_mode="HTML",
            reply_markup=ReplyKeyboardRemove(),
        )
        i_txt, i_kb = render_interval_picker(str(target_title))
        await msg.reply_text(
            i_txt,
            parse_mode="HTML",
            reply_markup=i_kb,
            disable_web_page_preview=True,
        )
        return

    # ── ۵) مقصد بکاپ خودکار VIP (کانال یا گروه) ──
    if req_id in AB_DST_PICKER_REQUEST_IDS:
        if not isinstance(ud, dict) or not ud.get("awaiting_ab_dest"):
            if isinstance(ud, dict):
                ud.pop("ab_picker_open", None)
            await msg.reply_text(
                "⏱ این انتخاب منقضی شده است؛ دوباره از بخش «💾 بکاپ خودکار» اقدام کن.",
                reply_markup=ReplyKeyboardRemove(),
            )
            return

        if not db.is_active_vip(user):
            clear_auto_backup_fsm(ud)
            await msg.reply_text(VIP_ONLY_ALERT_TEXT, reply_markup=ReplyKeyboardRemove())
            menu_text, menu_kb = await render_main_menu_for_user(update.effective_user, user)
            await msg.reply_text(menu_text, parse_mode="HTML", reply_markup=menu_kb, disable_web_page_preview=True)
            return

        client = client_manager.active_clients.get(user["id"]) or await client_manager.get_client(user["id"])
        if not client:
            clear_auto_backup_fsm(ud)
            await msg.reply_text(
                "⚠️ اکانت سلف‌باتت متصل نیست؛ اول اکانت را وصل کن.",
                reply_markup=ReplyKeyboardRemove(),
            )
            menu_text, menu_kb = await render_main_menu_for_user(update.effective_user, user)
            await msg.reply_text(menu_text, parse_mode="HTML", reply_markup=menu_kb, disable_web_page_preview=True)
            return

        ok, entity, target_id, target_title, err_msg = await resolve_shared_chat_with_entity(
            client, chat_shared
        )
        if not ok or entity is None or target_id is None:
            await msg.reply_text(
                f"{err_msg}\n\nمی‌توانی چت دیگری انتخاب کنی، «💾 مسیر ذخیره پیش‌فرض» یا «❌ انصراف» را بزنی.",
            )
            return

        await finalize_ab_destination(msg, context, user, int(target_id), str(target_title))
        return


# ═══════════════════════════════════
# لاگین — کیبورد مجازی
# ═══════════════════════════════════


async def cb_connect(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user = await get_or_create_user(update)
    if user.get("is_banned"):
        return

    has_sub = await check_subscription(user)
    if not has_sub and bool(user.get("trial_used", False)):
        await query.edit_message_text(
            t("no_subscription", price=f"{MONTHLY_PRICE_TOMAN:,}"),
            reply_markup=back_kb(),
        )
        return

    session = await db.get_session(user["id"])
    if session and session.get("status") in access.DEAD_STATUSES:
        # session باطل/منقضی‌شده نباید جلوی اتصال دوباره را بگیرد
        await db.delete_session(user["id"])
        session = None
    if session:
        if user["id"] in client_manager.active_clients:
            await query.edit_message_text(
                t("login_already") + f"\n📌 {access.status_label(session)}",
                reply_markup=back_kb(),
            )
            return
        try:
            sync_state = await access.sync_user(user["id"], notify=False)
        except Exception as exc:
            logger.warning(f"cb_connect manual reconnect failed user={user['id']}: {type(exc).__name__}")
            sync_state = "suspended"
        if sync_state == "running":
            await query.edit_message_text(
                "✅ اکانت سلف‌بات شما مجدداً متصل و فعال شد!",
                reply_markup=await main_kb_for_user(
                    update.effective_user.id, True, db_user_id=user["id"]
                ),
            )
            return
        fresh_sess = await db.get_session(user["id"])
        if access.is_session_usable(fresh_sess):
            await query.edit_message_text(
                "📡 اتصال موقتاً برقرار نشد؛ لحظاتی دیگر دوباره تلاش کنید یا با «🔌 قطع اکانت» دوباره وارد شوید.",
                reply_markup=back_kb(),
            )
            return
        if fresh_sess:
            await db.delete_session(user["id"])
        session = None

    if not check_rate_limit(
        user["telegram_id"], "login", MAX_LOGIN_ATTEMPTS, 300
    ):
        await query.edit_message_text(t("login_too_many"), reply_markup=back_kb())
        return

    # ست کردن state
    context.user_data.pop("profile_input", None)
    context.user_data["awaiting_phone"] = True
    await query.edit_message_text(t("login_start"))


async def handle_phone_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """دریافت شماره تلفن"""
    user = await get_or_create_user(update)
    raw_phone = update.message.text.strip()

    try:
        await update.message.delete()
    except Exception as e:
        logger.debug(f"ban_gate notice skipped: {e}")

    phone = validate_phone(raw_phone)
    if not phone:
        await safe_send(update.effective_chat, t("login_invalid_phone"))
        return

    context.user_data["login_phone"] = phone
    context.user_data["login_phone_hash"] = hash_phone(phone)
    # حذف awaiting_phone چون به مرحله کد میریم
    context.user_data.pop("awaiting_phone", None)

    try:
        phone_code_hash = await client_manager.request_login_code(
            user_db_id=user["id"],
            phone=phone,
        )
        context.user_data["phone_code_hash"] = phone_code_hash
    except ValueError as e:
        await safe_send(
            update.effective_chat,
            t("login_failed", error=humanize_login_error(e)),
            reply_markup=await main_kb_for_user(
                update.effective_user.id, False, db_user_id=user["id"]
            ),
        )
        context.user_data.clear()
        return
    except Exception as e:
        logger.error(f"Login code error user {user['id']}: {type(e).__name__}: {e}")
        await client_manager.cleanup_pending(user["id"])
        context.user_data.clear()
        await safe_send(
            update.effective_chat,
            t("login_failed", error=humanize_login_error(e)),
            reply_markup=await main_kb_for_user(
                update.effective_user.id, False, db_user_id=user["id"]
            ),
        )
        return

    await db.audit_log(user["id"], "login_code_sent", "")
    context.user_data["entered_code"] = ""
    context.user_data["awaiting_code"] = True

    try:
        await safe_send(
            update.effective_chat,
            code_entry_text(""),
            reply_markup=numpad_kb(""),
            parse_mode="HTML",
        )
    except Exception as e:
        logger.warning(f"Numpad display failed user {user['id']}: {e}")


async def cb_code_digit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """کاربر یک رقم از کیبورد مجازی زد (تا ۶ رقم، بدون ثبت خودکار روی رقم ۵)"""
    query = update.callback_query

    digit = query.data.replace("code_", "")
    entered = context.user_data.get("entered_code", "")

    if len(entered) >= 6:
        await query.answer("حداکثر ۶ رقم مجاز است؛ «✅ تایید کد» را بزنید")
        return

    entered += digit
    context.user_data["entered_code"] = entered

    await query.answer(f"رقم {digit}")

    # آپدیت نمایش (کدهای ۵ یا ۶ رقمی با دکمه ✅ تایید کد ثبت می‌شوند)
    await query.edit_message_text(
        code_entry_text(entered),
        reply_markup=numpad_kb(entered),
        parse_mode="HTML",
    )


async def cb_code_submit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """ثبت کد ۵ یا ۶ رقمی با دکمه‌ی «✅ تایید کد»"""
    query = update.callback_query
    raw_entered = context.user_data.get("entered_code", "")
    code = validate_telegram_code(raw_entered)
    if not code:
        await query.answer("❌ کد تایید باید ۵ یا ۶ رقمی باشد.", show_alert=True)
        return
    await query.answer()
    await _process_code(update, context, code)


async def cb_code_back(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """دکمه پاک کردن (Backspace)"""
    query = update.callback_query

    entered = context.user_data.get("entered_code", "")

    if entered:
        entered = entered[:-1]
        context.user_data["entered_code"] = entered

    await query.answer()
    await query.edit_message_text(
        code_entry_text(entered),
        reply_markup=numpad_kb(entered),
        parse_mode="HTML",
    )


async def cb_code_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """دکمه لغو از کیبورد مجازی"""
    query = update.callback_query
    await query.answer()

    user = await get_or_create_user(update)
    await client_manager.cleanup_pending(user["id"])
    context.user_data.clear()

    await query.edit_message_text(
        "❌ ورود لغو شد.",
        reply_markup=await main_kb_for_user(
            update.effective_user.id, False, db_user_id=user["id"]
        ),
    )


async def _verify_and_finalize_otp(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user: dict,
    code: str,
    *,
    send_fn,
) -> None:
    """هسته مشترک تایید کد ۵ یا ۶ رقمی برای کیبورد شیشه‌ای و ورودی متنی."""
    try:
        result = await client_manager.complete_login(
            user_db_id=user["id"],
            code=code,
        )
    except ValueError as e:
        context.user_data.clear()
        await send_fn(
            t("login_failed", error=humanize_login_error(e)),
            reply_markup=await main_kb_for_user(
                update.effective_user.id, False, db_user_id=user["id"]
            ),
        )
        return
    except Exception as e:
        logger.error(f"Login verify failed user {user['id']}: {type(e).__name__}: {e}")
        await client_manager.cleanup_pending(user["id"])
        context.user_data.clear()
        await send_fn(
            t("login_failed", error=humanize_login_error(e)),
            reply_markup=await main_kb_for_user(
                update.effective_user.id, False, db_user_id=user["id"]
            ),
        )
        return

    context.user_data.pop("awaiting_code", None)
    if result == "2fa_required":
        await send_fn(
            t("login_2fa", timeout=LOGIN_TIMEOUT),
        )
        # 2FA از طریق متن عادی وارد می‌شود
        context.user_data["awaiting_2fa"] = True
        return

    # لاگین موفق
    try:
        trial_activated = await _finalize_and_save(user, context)
        ok_text = t("login_success")
        if trial_activated:
            ok_text += "\n\n🎁 ۷ روز تست رایگان برای شما فعال شد!"
        u_fresh_login = await db.get_user_by_id(user["id"]) or user
        _, ov_login = await get_economy_state()
        pf_bonus_login = effective_int(ov_login, "profile_completion_bonus", PROFILE_COMPLETION_BONUS)
        if pf_bonus_login > 0 and not bool(u_fresh_login.get("profile_bonus_claimed", False)):
            ok_text += f"\n\n🎁 با تکمیل «پروفایل من ← اطلاعات کاربری»، +{pf_bonus_login:,} 🪙 سکه هدیه بگیرید!"
        await send_fn(
            ok_text,
            reply_markup=await main_kb_for_user(
                update.effective_user.id, True, db_user_id=user["id"]
            ),
        )
    except Exception as e:
        logger.error(f"Finalize failed user {user['id']}: {type(e).__name__}: {e}")
        await send_fn(
            t("login_failed", error="خطا در ذخیره سشن"),
            reply_markup=await main_kb_for_user(
                update.effective_user.id, False, db_user_id=user["id"]
            ),
        )


async def _process_code(update: Update, context: ContextTypes.DEFAULT_TYPE, code: str):
    """پردازش کد ۵ یا ۶ رقمی بعد از زدن دکمه تایید"""
    query = update.callback_query
    user = await get_or_create_user(update)

    await query.edit_message_text(
        "⏳ <b>در حال بررسی کد...</b>",
        parse_mode="HTML",
    )

    async def _edit_fn(text: str, **kwargs):
        await query.edit_message_text(text, **kwargs)

    await _verify_and_finalize_otp(update, context, user, code, send_fn=_edit_fn)


async def handle_code_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """دریافت مستقیم کد ۵ یا ۶ رقمی به صورت متن"""
    user = await get_or_create_user(update)
    raw_code = (getattr(update.message, "text", None) or "").strip()

    try:
        await update.message.delete()
    except Exception as e:
        logger.debug(f"otp delete skipped: {e}")

    code = validate_telegram_code(raw_code)
    if not code:
        await safe_send(update.effective_chat, t("login_invalid_code"))
        return

    async def _send_fn(text: str, **kwargs):
        await safe_send(update.effective_chat, text, **kwargs)

    await _verify_and_finalize_otp(update, context, user, code, send_fn=_send_fn)


async def handle_text_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Router واحد برای همه پیام‌های متنی PV
    بر اساس state در user_data تصمیم می‌گیره
    """
    from telegram import ReplyKeyboardRemove
    from bot.chat_picker import AB_DEFAULT_DEST_TEXT, PICK_CANCEL_ALL_TEXTS

    raw_msg_text = (getattr(getattr(update, "message", None), "text", None) or "").strip()
    if raw_msg_text in PICK_CANCEL_ALL_TEXTS:
        ud = getattr(context, "user_data", None)
        had_joiner_wait = bool(isinstance(ud, dict) and ud.get("awaiting_joiner_dest"))
        had_mon_wait = bool(
            isinstance(ud, dict) and (ud.get("awaiting_mon_source") or ud.get("awaiting_mon_dest"))
        )
        mon_back = _monitor_back_cb(context) if had_mon_wait else "storage"

        user = await get_or_create_user(update)
        try:
            await client_manager.cleanup_pending(user["id"])
        except Exception as exc:
            logger.debug(f"cancel cleanup_pending skipped: {exc}")
        if update.effective_user is not None:
            clear_stake_prompts_for_user(
                getattr(getattr(update, "effective_chat", None), "id", None),
                update.effective_user.id,
            )
        _clear_user_fsm_state(context)

        if getattr(update, "message", None) is not None:
            await update.message.reply_text(
                "✅ عملیات لغو شد.",
                reply_markup=ReplyKeyboardRemove(),
            )
            if had_joiner_wait and await entitlements.is_feature_allowed(user["id"], "joiner"):
                from bot.special import _render_joiner_settings

                j_txt, j_kb = await _render_joiner_settings(user["id"])
                await update.message.reply_text(
                    j_txt,
                    parse_mode="HTML",
                    reply_markup=j_kb,
                    disable_web_page_preview=True,
                )
                return
            if had_mon_wait and await entitlements.is_feature_allowed(user["id"], "channel_monitor"):
                routes = await db.get_all_channel_routes(user["id"])
                await update.message.reply_text(
                    "📡 <b>مانیتور کانال و ربات</b>",
                    reply_markup=monitor_menu_kb(routes, back_cb=mon_back),
                    parse_mode="HTML",
                )
                return
            menu_text, menu_kb = await render_main_menu_for_user(update.effective_user, user)
            await update.message.reply_text(
                menu_text,
                parse_mode="HTML",
                reply_markup=menu_kb,
                disable_web_page_preview=True,
            )
        return

    if raw_msg_text == AB_DEFAULT_DEST_TEXT:
        ud = getattr(context, "user_data", None)
        if isinstance(ud, dict) and ud.get("awaiting_ab_dest"):
            user = await get_or_create_user(update)
            if not db.is_active_vip(user):
                clear_auto_backup_fsm(ud)
                if getattr(update, "message", None) is not None:
                    await update.message.reply_text(VIP_ONLY_ALERT_TEXT, reply_markup=ReplyKeyboardRemove())
                    menu_text, menu_kb = await render_main_menu_for_user(update.effective_user, user)
                    await update.message.reply_text(
                        menu_text, parse_mode="HTML", reply_markup=menu_kb, disable_web_page_preview=True
                    )
                return
            await finalize_ab_destination(
                update.message,
                context,
                user,
                None,
                "مسیر ذخیره پیش‌فرض",
            )
            return
        if getattr(update, "message", None) is not None:
            await update.message.reply_text(
                "⏱ این انتخاب منقضی شده است.",
                reply_markup=ReplyKeyboardRemove(),
            )
        return

    if await try_handle_dice_stake_reply(update, context):
        return

    # اولویت ۰: ادمین در حال وارد کردن محتوای صف خودکار
    if context.user_data.get("cp_input"):
        if await handle_cp_message_input(update, context):
            return

    # اولویت ۰.۲: ادمین در حال نوشتن علت رد درخواست
    if context.user_data.get("awaiting_reject_req"):
        if is_admin_id(update.effective_user.id):
            await handle_reject_reason(update, context)
        else:
            context.user_data.pop("awaiting_reject_req", None)
        return

    # اولویت ۰.۵: ادمین در حال وارد کردن مقدار عددی پنل سطوح و دسترسی‌ها
    if context.user_data.get("ae_input"):
        if await handle_ae_text_input(update, context):
            return

    # اولویت ۰.۶: ادمین در حال تنظیم کانال ماموریت یا پاداش عضویت/بوست
    if context.user_data.get("awaiting_promo_channel") or context.user_data.get("awaiting_promo_reward"):
        if await handle_promo_admin_input(update, context):
            return

    # اولویت ۱: جستجوی چت برای فوروارد
    if context.user_data.get("awaiting_fwd_search"):
        await handle_fwd_search_input(update, context)
        return

    # اولویت ۲: ورود دستی مبدأ/مقصد فوروارد
    if context.user_data.get("awaiting_fwd_manual"):
        await handle_fwd_manual_input(update, context)
        return

    # اولویت ۳: storage target
    if context.user_data.get("awaiting_storage_target"):
        await handle_storage_target_input(update, context)
        return

    # اولویت ۳.۵: مقصد ذخیره‌سازی جوینر خودکار
    if context.user_data.get("awaiting_joiner_dest"):
        await handle_joiner_dest_input(update, context)
        return

    # اولویت ۲: monitor source
    if context.user_data.get("awaiting_mon_source"):
        await handle_mon_source_input(update, context)
        return

    # اولویت ۳: monitor dest
    if context.user_data.get("awaiting_mon_dest"):
        await handle_mon_dest_input(update, context)
        return

    # اولویت ۴: login phone
    if context.user_data.get("awaiting_phone"):
        await handle_phone_input(update, context)
        return

    # اولویت ۴.۵: login OTP code (متنی ۵ یا ۶ رقمی)
    if context.user_data.get("awaiting_code"):
        await handle_code_input(update, context)
        return

    # اولویت ۵: 2FA
    if context.user_data.get("awaiting_2fa"):
        await handle_2fa_input(update, context)
        return

    # اولویت ۵.۵: متن پیام دستی پنل «کاربر»
    if context.user_data.get("awaiting_user_msg"):
        from bot.user_panel import handle_user_text
        user = await get_or_create_user(update)
        if await handle_user_text(update, context, user["id"]):
            return

    # اولویت ۶: پنل هوش مصنوعی (پرسونا / ویرایش پیش‌نویس)
    if (context.user_data.get("awaiting_ai_persona")
            or context.user_data.get("awaiting_ai_draft_edit")
            or context.user_data.get("awaiting_ai_fact_edit")
            or context.user_data.get("awaiting_ai_contact_name")):
        from bot.ai_panel import handle_ai_text
        user = await get_or_create_user(update)
        if await handle_ai_text(update, context, user["id"]):
            return

    # اولویت ۷: ورودی متنی ویرایش پروفایل کاربری (فقط وقتی هیچ state اولویت‌دارتری فعال نیست)
    if context.user_data.get("ef_input") and not context.user_data.get("awaiting_receipt"):
        if await handle_esm_famil_text_input(update, context):
            return

    if context.user_data.get("profile_input") and not context.user_data.get("awaiting_receipt"):
        if await handle_profile_input(update, context):
            return

    # هیچ state ای نیست → نادیده بگیر
    return


async def handle_private_media_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """مسیریاب رسانه خصوصی: ورودی صف محتوای ادمین و رسید پرداخت در اولویت، سپس عکس پروفایل."""
    if context.user_data.get("cp_input"):
        if await handle_cp_message_input(update, context):
            return
    if context.user_data.get("awaiting_receipt"):
        await handle_receipt_photo(update, context)
        return
    if context.user_data.get("profile_input"):
        await handle_profile_input(update, context)


async def handle_2fa_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """پردازش 2FA"""
    user = await get_or_create_user(update)
    raw_password = update.message.text.strip()

    try:
        await update.message.delete()
    except Exception as e:
        logger.debug(f"ban_gate notice skipped: {e}")

    password = validate_2fa_password(raw_password)
    if not password:
        await safe_send(update.effective_chat, "❌ رمز نامعتبر. دوباره وارد کنید:")
        return

    try:
        await client_manager.complete_2fa(
            user_db_id=user["id"],
            password=password,
        )
    except Exception as e:
        logger.error(f"2FA failed user {user['id']}: {type(e).__name__}: {e}")
        await client_manager.cleanup_pending(user["id"])
        context.user_data.clear()
        await safe_send(
            update.effective_chat,
            t("login_failed", error=humanize_login_error(e)),
            reply_markup=await main_kb_for_user(
                update.effective_user.id, False, db_user_id=user["id"]
            ),
        )
        return

    try:
        trial_activated = await _finalize_and_save(user, context)
        ok_text = t("login_success")
        if trial_activated:
            ok_text += "\n\n🎁 ۷ روز تست رایگان برای شما فعال شد!"
        u_fresh_login = await db.get_user_by_id(user["id"]) or user
        _, ov_login = await get_economy_state()
        pf_bonus_login = effective_int(ov_login, "profile_completion_bonus", PROFILE_COMPLETION_BONUS)
        if pf_bonus_login > 0 and not bool(u_fresh_login.get("profile_bonus_claimed", False)):
            ok_text += f"\n\n🎁 با تکمیل «پروفایل من ← اطلاعات کاربری»، +{pf_bonus_login:,} 🪙 سکه هدیه بگیرید!"
        await safe_send(
            update.effective_chat,
            ok_text,
            reply_markup=await main_kb_for_user(
                update.effective_user.id, True, db_user_id=user["id"]
            ),
        )
    except Exception as e:
        logger.error(f"Finalize 2FA failed user {user['id']}: {type(e).__name__}: {e}")
        await safe_send(
            update.effective_chat,
            t("login_failed", error="خطا در ذخیره سشن"),
            reply_markup=await main_kb_for_user(
                update.effective_user.id, False, db_user_id=user["id"]
            ),
        )


async def _finalize_and_save(user: dict, context: ContextTypes.DEFAULT_TYPE) -> bool:
    session_string = await client_manager.prepare_finalize_login(user["id"])

    try:
        await db.save_session(
            user_id=user["id"],
            phone_hash=context.user_data.get("login_phone_hash", ""),
            session_data_enc=encrypt(session_string),
            # api_id/api_hash سراسری‌اند (config)؛ نگه‌داشتن نسخه‌ی تکراری برای
            # هر session فقط سطح نشت را بزرگ می‌کرد
            api_id_enc="",
            api_hash_enc="",
        )
        await db.update_session_status(user["id"], "connected")
        await db.audit_log(user["id"], "login_success", "")
        # تست رایگان باید پیش از ورود کلاینت به active_clients / بررسی watchdog فعال شود
        trial_res = await db.activate_free_trial(user["id"], days=7)
        if trial_res.get("activated"):
            await db.audit_log(user["id"], "free_trial_activated", "7d")
        await client_manager.activate_finalized_client(user["id"])
    except Exception:
        from core.plugin_manager import unload_all_for_user
        try:
            await unload_all_for_user(user["id"])
        except Exception as e:
            logger.debug(f"Rollback unload plugins failed: {e}")
        try:
            await client_manager.disconnect_client(user["id"])
        except Exception as e:
            logger.debug(f"Rollback disconnect failed: {e}")
        try:
            await client_manager.cleanup_pending(user["id"])
        except Exception as e:
            logger.debug(f"Rollback cleanup_pending failed: {e}")
        try:
            await db.delete_session(user["id"])
        except Exception as e:
            logger.debug(f"Rollback delete_session failed: {e}")
        context.user_data.clear()
        raise

    context.user_data.clear()
    return bool(trial_res.get("activated"))


# ═══════════════════════════════════
# قطع اکانت
# ═══════════════════════════════════


async def cb_mute_unmute(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """حذف سریع سکوت از روی اعلان پی‌وی ربات + همگام‌سازی فوری کش RAM پلاگین."""
    del context
    query = update.callback_query
    if not query:
        return
    actor = query.from_user
    if not actor or getattr(actor, "is_bot", False):
        await query.answer("⛔ فقط مالک مجاز است.", show_alert=True)
        return

    user = await db.get_user(int(actor.id))
    if not user:
        await query.answer("⛔ حساب کاربری یافت نشد.", show_alert=True)
        return

    parts = (query.data or "").split(":")
    if len(parts) != 4 or parts[0] != "mute" or parts[1] != "del":
        await query.answer("❌ اطلاعات دکمه نامعتبر است.", show_alert=True)
        return
    try:
        chat_id = int(parts[2])
        target_tg_id = int(parts[3])
    except ValueError:
        await query.answer("❌ اطلاعات دکمه نامعتبر است.", show_alert=True)
        return

    owner_db_id = int(user["id"])
    removed = await db.remove_muted_user(owner_db_id, chat_id, target_tg_id)

    try:
        from core.plugin_manager import get_active_plugins
        plug = get_active_plugins(owner_db_id).get("mute_user")
        if plug is not None:
            pairs = getattr(plug, "_muted_pairs", None)
            if isinstance(pairs, set):
                pairs.discard((chat_id, target_tg_id))
            flood_map = getattr(plug, "_flood_until", None)
            if isinstance(flood_map, dict):
                flood_map.pop((chat_id, target_tg_id), None)
    except Exception as exc:
        logger.debug(f"mute:del RAM sync skipped: {exc}")

    toast = "🔊 سکوت این کاربر حذف شد." if removed else "این کاربر قبلاً از سکوت خارج شده بود."
    await query.answer(toast, show_alert=not removed)
    try:
        await query.edit_message_text(
            "🔊 <b>سکوت لغو شد</b>\nدیگر پیام‌های این کاربر در این چت حذف نمی‌شود.",
            reply_markup=None,
            parse_mode="HTML",
        )
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            logger.debug(f"mute:del edit skipped: {exc}")


async def cb_disconnect(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    await query.edit_message_text(
        "⚠️ آیا مطمئنید؟\nتمام قابلیت‌ها غیرفعال می‌شوند.",
        reply_markup=confirm_kb("disconnect"),
    )


async def cb_confirm_disconnect(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user = await get_or_create_user(update)

    session = await db.get_session(user["id"])
    session_string = None
    if session and session.get("session_data_enc"):
        try:
            session_string = decrypt(session["session_data_enc"])
        except Exception:
            session_string = None

    # توقف فوروارد/پلاگین‌ها، سپس خروج واقعی از تلگرام تا session
    # روی سرور تلگرام هم باطل شود (نه فقط قطع اتصال محلی)
    try:
        await access.stop_forward_jobs(user["id"])
        from core.plugin_manager import unload_all_for_user
        await unload_all_for_user(user["id"])
        await client_manager.logout_session(user["id"], session_string)
    except Exception as e:
        logger.error(f"Disconnect error: {e}")
    await client_manager.disconnect_client(user["id"])

    await db.delete_session(user["id"])
    await db.audit_log(user["id"], "disconnect", "logout")
    await query.edit_message_text(
        "✅ اکانت قطع شد و session سلف‌بات از تلگرام هم خارج شد.",
        reply_markup=await main_kb_for_user(
            update.effective_user.id, False, db_user_id=user["id"]
        ),
    )


# ═══════════════════════════════════
# راهنما
# ═══════════════════════════════════


# پیاده‌سازی در bot/help_panel.py (محتوا: bot/help_content.py)


# ═══════════════════════════════════
# Cancel
# ═══════════════════════════════════


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """لغو هر عملیاتی + بستن حتمی کیبورد انتخابگر + بازگشت به منوی اصلی"""
    from telegram import ReplyKeyboardRemove

    user = await get_or_create_user(update)

    # پاکسازی pending login
    try:
        await client_manager.cleanup_pending(user["id"])
    except Exception as e:
        logger.debug(f"cancel cleanup_pending skipped: {e}")

    # پاکسازی همه stateها
    _clear_user_fsm_state(context)
    if getattr(context, "user_data", None) is not None:
        context.user_data.clear()
    if update.effective_user is not None:
        clear_stake_prompts_for_user(
            getattr(getattr(update, "effective_chat", None), "id", None),
            update.effective_user.id,
        )

    if getattr(update, "message", None) is not None:
        await update.message.reply_text(
            "✅ عملیات لغو شد.",
            reply_markup=ReplyKeyboardRemove(),
        )
        menu_text, menu_kb = await render_main_menu_for_user(update.effective_user, user)
        await update.message.reply_text(
            menu_text,
            parse_mode="HTML",
            reply_markup=menu_kb,
            disable_web_page_preview=True,
        )

# ═══════════════════════════════════
# ادمین
# ═══════════════════════════════════


async def cmd_activate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if getattr(context, "user_data", None):
        context.user_data.pop("ae_input", None)
        context.user_data.pop("bc_draft", None)
    if update.effective_user.id != ADMIN_TELEGRAM_ID:
        return
    args = context.args
    if not args or len(args) < 2:
        await update.message.reply_text("فرمت صحیح: /activate ‹آیدی عددی› ‹تعداد روز›")
        return
    try:
        target_id = int(args[0])
        days = int(args[1])
        if not 1 <= days <= 3650:
            raise ValueError
    except ValueError:
        await update.message.reply_text("❌ مقادیر واردشده معتبر نیست.")
        return
    from core.security import calc_plan_expiry
    user = await db.get_user(target_id)
    if not user:
        await update.message.reply_text("User not found")
        return
    # اگر اشتراک فعلی هنوز فعال است، روزها به آن اضافه می‌شود
    prev_expiry = user.get("plan_expires_at")
    prev_plan = user.get("plan")
    expires = calc_plan_expiry(days, prev_expiry)
    await db.set_user_plan(target_id, "premium", expires)
    await db.audit_log(user["id"], "subscription_activated", f"days={days}")
    try:
        await on_subscription_granted(
            context.bot, user["id"], days, prev_expiry, previous_plan=prev_plan
        )
    except Exception as e:
        logger.warning(f"on_subscription_granted on /activate failed: {e}")
    try:
        state = await access.sync_user(user["id"])
    except Exception as e:
        logger.warning(f"sync_user after /activate failed user={user['id']}: {type(e).__name__}: {e}")
        state = "suspended"
    await update.message.reply_text(
        f"✅ اشتراک فعال شد\nکاربر: {target_id}\nروز: {days}\n"
        f"انقضا: {expires.strftime('%Y-%m-%d')}\nسلف‌بات: {state}"
    )


async def cmd_users(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if getattr(context, "user_data", None):
        context.user_data.pop("ae_input", None)
        context.user_data.pop("bc_draft", None)
    if update.effective_user.id != ADMIN_TELEGRAM_ID:
        return
    users = await db.get_all_users()
    if not users:
        await update.message.reply_text("No users")
        return

    lines = []
    for i, u in enumerate(users[:100], 1):
        has_sub = await check_subscription(u)
        sub = "💎" if has_sub else "⚪"
        name = html.escape((u.get("first_name") or "")[:24])
        uname = html.escape(u.get("username") or "-")
        lines.append(f"{i}. {sub} <code>{u['telegram_id']}</code> {name} @{uname}")

    text = "👥 <b>کاربران</b> ({}):\n\n".format(len(users)) + "\n".join(lines)
    await update.message.reply_text(text, parse_mode="HTML")

# ═══════════════════════════════════
# مانیتور کانال — پنل
# ═══════════════════════════════════

STATE_MON_SOURCE = 10
STATE_MON_DEST = 11


def _monitor_back_cb(context: ContextTypes.DEFAULT_TYPE | None) -> str:
    ud = getattr(context, "user_data", None)
    if isinstance(ud, dict):
        val = str(ud.get("mon_back_cb") or "").strip()
        if val:
            return val
    return "storage"


def _clear_monitor_fsm(ud: dict | None) -> bool:
    """پاکسازی هدفمند وضعیت‌های مانیتور بدون دست‌زدن به بقیه داده‌های کاربر."""
    if not isinstance(ud, dict):
        return False
    for k in (
        "awaiting_mon_source",
        "awaiting_mon_dest",
        "mon_source_ref",
        "mon_source_title",
        "mon_source_info",
    ):
        ud.pop(k, None)
    return bool(ud.pop("mon_picker_open", None))


async def _resolve_monitor_entity_input(client, raw_text: str):
    """تبدیل `@username`، آیدی عددی یا لینک `t.me/...` به entity سلف‌بات."""
    from core.security import validate_telegram_chat_link
    from plugins.base import resolve_entity_safe

    cleaned = raw_text.strip()
    if "t.me/" in cleaned.lower() or "telegram.me/" in cleaned.lower():
        parsed = validate_telegram_chat_link(cleaned)
        if parsed:
            cleaned = parsed
    return await resolve_entity_safe(client, cleaned, logger)


def _entity_display_title(entity, fallback: str) -> str:
    title = getattr(entity, "title", None)
    if title:
        return str(title)
    fn = str(getattr(entity, "first_name", None) or "").strip()
    ln = str(getattr(entity, "last_name", None) or "").strip()
    full = " ".join(p for p in (fn, ln) if p).strip()
    if full:
        return full
    uname = getattr(entity, "username", None)
    if uname:
        return f"@{uname}"
    return str(fallback)


async def _finalize_monitor_route(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user: dict,
    src_id: int,
    src_title: str,
    dst_id: int,
    dst_title: str,
) -> None:
    from telegram import ReplyKeyboardRemove

    await db.set_channel_route(
        user["id"], int(src_id), str(src_title)[:255], "custom", int(dst_id), str(dst_title)[:255]
    )

    from core.plugin_manager import get_active_plugins
    plugins = get_active_plugins(user["id"])
    monitor = plugins.get("channel_monitor")
    if monitor:
        await monitor.reload_routes()

    _clear_monitor_fsm(getattr(context, "user_data", None))

    safe_src_title = html.escape(str(src_title))
    safe_dst_title = html.escape(str(dst_title))

    msg = getattr(update, "effective_message", None) or getattr(update, "message", None)
    if msg is not None:
        await msg.reply_text(
            f"✅ <b>مسیر مانیتور ثبت شد:</b>\n\n"
            f"📥 منبع: <b>{safe_src_title}</b> (<code>{int(src_id)}</code>)\n"
            f"📤 مقصد: <b>{safe_dst_title}</b> (<code>{int(dst_id)}</code>)",
            reply_markup=ReplyKeyboardRemove(),
            parse_mode="HTML",
        )
        routes = await db.get_all_channel_routes(user["id"])
        await msg.reply_text(
            "📡 <b>مانیتور کانال و ربات</b>\n\nبرای مدیریت مسیرها از گزینه‌های زیر استفاده کن:",
            reply_markup=monitor_menu_kb(routes, back_cb=_monitor_back_cb(context)),
            parse_mode="HTML",
        )
    logger.info(f"Monitor route added: {src_id} -> {dst_id}")


async def cb_monitor_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """نمایش لیست مسیرهای مانیتور"""
    query = update.callback_query
    user = await get_or_create_user(update)
    if _clear_monitor_fsm(getattr(context, "user_data", None)):
        from bot.chat_picker import dismiss_reply_picker

        _cid = getattr(getattr(query, "message", None), "chat_id", None) or (
            update.effective_user.id if update.effective_user else None
        )
        await dismiss_reply_picker(getattr(context, "bot", None), _cid)
    if not await entitlements.is_feature_allowed(user["id"], "channel_monitor"):
        await _deny_storage_stale(query, update, user)
        return
    await query.answer()

    routes = await db.get_all_channel_routes(user["id"])

    await query.edit_message_text(
        "📡 <b>مانیتور کانال و ربات</b>\n\n"
        "هر کانال، گروه یا رباتی را به یک مقصد وصل کنید.\n"
        "با دکمه ✅/❌ فعال/غیرفعال کنید.\n"
        "با 🗑 حذف کنید.",
        reply_markup=monitor_menu_kb(routes, back_cb=_monitor_back_cb(context)),
        parse_mode="HTML",
    )


async def cb_mon_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """فعال/غیرفعال کردن یک مسیر"""
    query = update.callback_query
    try:
        src_id = int((query.data or "").replace("mon_toggle_", "", 1))
    except ValueError:
        await query.answer("❌ شناسه مسیر نامعتبر است", show_alert=True)
        return
    user = await get_or_create_user(update)
    if not await entitlements.is_feature_allowed(user["id"], "channel_monitor"):
        await _deny_storage_stale(query, update, user)
        return

    new_state = await db.toggle_channel_route(user["id"], src_id)
    status = "فعال ✅" if new_state else "غیرفعال ❌"
    await query.answer(f"مسیر {status} شد", show_alert=False)

    # ── اطلاع به پلاگین ──
    from core.client_manager import get_client
    client = await get_client(user["id"])
    if client:
        from core.plugin_manager import get_active_plugins
        plugins = get_active_plugins(user["id"])
        monitor = plugins.get("channel_monitor")
        if monitor:
            await monitor.reload_routes()

    # رفرش منو
    routes = await db.get_all_channel_routes(user["id"])
    await query.edit_message_text(
        "📡 <b>مانیتور کانال و ربات</b>\n\n"
        "هر کانال، گروه یا رباتی را به یک مقصد وصل کنید.\n"
        "با دکمه ✅/❌ فعال/غیرفعال کنید.\n"
        "با 🗑 حذف کنید.",
        reply_markup=monitor_menu_kb(routes, back_cb=_monitor_back_cb(context)),
        parse_mode="HTML",
    )


async def cb_mon_delete(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """تایید حذف مسیر"""
    query = update.callback_query
    try:
        src_id = int((query.data or "").replace("mon_delete_", "", 1))
    except ValueError:
        await query.answer("❌ شناسه مسیر نامعتبر است", show_alert=True)
        return
    user = await get_or_create_user(update)
    if not await entitlements.is_feature_allowed(user["id"], "channel_monitor"):
        await _deny_storage_stale(query, update, user)
        return
    await query.answer()
    await query.edit_message_text(
        f"⚠️ آیا مسیر مانیتور <code>{src_id}</code> حذف شود؟",
        reply_markup=mon_confirm_delete_kb(src_id),
        parse_mode="HTML",
    )


async def cb_mon_confirm_del(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """حذف قطعی مسیر"""
    query = update.callback_query
    try:
        src_id = int((query.data or "").replace("mon_confirm_del_", "", 1))
    except ValueError:
        await query.answer("❌ شناسه مسیر نامعتبر است", show_alert=True)
        return
    user = await get_or_create_user(update)
    if not await entitlements.is_feature_allowed(user["id"], "channel_monitor"):
        await _deny_storage_stale(query, update, user)
        return

    await db.delete_channel_route(user["id"], src_id)

    # اطلاع به پلاگین
    from core.client_manager import get_client
    client = await get_client(user["id"])
    if client:
        from core.plugin_manager import get_active_plugins
        plugins = get_active_plugins(user["id"])
        monitor = plugins.get("channel_monitor")
        if monitor:
            await monitor.reload_routes()

    await query.answer("✅ حذف شد", show_alert=True)

    routes = await db.get_all_channel_routes(user["id"])
    await query.edit_message_text(
        "📡 <b>مانیتور کانال و ربات</b>\n\n"
        "هر کانال، گروه یا رباتی را به یک مقصد وصل کنید.",
        reply_markup=monitor_menu_kb(routes, back_cb=_monitor_back_cb(context)),
        parse_mode="HTML",
    )


async def cb_mon_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """شروع اضافه کردن مسیر جدید"""
    query = update.callback_query
    user = await get_or_create_user(update)
    if not await entitlements.is_feature_allowed(user["id"], "channel_monitor"):
        await _deny_storage_stale(query, update, user)
        return
    if not await check_subscription(user):
        await query.answer("❌ اشتراک فعال ندارید", show_alert=True)
        return
    await query.answer()

    _clear_monitor_fsm(getattr(context, "user_data", None))
    context.user_data["awaiting_mon_source"] = True
    context.user_data["mon_picker_open"] = True

    await query.edit_message_text(
        "📡 <b>اضافه کردن مسیر جدید</b>\n\n"
        "از دکمه‌های پایین مستقیم 📢 کانال، 👥 گروه، 🤖 ربات یا 👤 کاربر منبع را انتخاب کن،\n"
        "یا یوزرنیم (<code>@channel</code> / <code>@SomeBot</code>)، لینک <code>t.me/...</code> "
        "یا آیدی عددی (<code>-100...</code>) را بفرست:\n\n"
        "برای لغو «❌ انصراف» را بزن یا /cancel بفرست.",
        reply_markup=back_kb("storage_monitor_menu"),
        parse_mode="HTML",
    )
    _bot = getattr(context, "bot", None)
    _chat_id = getattr(getattr(query, "message", None), "chat_id", None) or (
        update.effective_user.id if update.effective_user else None
    )
    if _bot is not None and callable(getattr(_bot, "send_message", None)) and _chat_id:
        try:
            from bot.chat_picker import build_monitor_source_picker_keyboard

            await _bot.send_message(
                chat_id=int(_chat_id),
                text="👇 مبدأ را از دکمه‌های زیر انتخاب کن یا آیدی/یوزرنیم بفرست:",
                reply_markup=build_monitor_source_picker_keyboard(),
            )
        except Exception as exc:
            logger.debug(f"monitor source picker send failed: {exc}")


async def handle_mon_source_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """دریافت مبدأ مانیتور (کانال، گروه یا ربات)"""
    user = await get_or_create_user(update)
    if not await entitlements.is_feature_allowed(user["id"], "channel_monitor"):
        _clear_monitor_fsm(getattr(context, "user_data", None))
        session = await db.get_session(user["id"])
        await update.message.reply_text(
            "⛔ این بخش در دسترس نیست.",
            reply_markup=await main_kb_for_user(
                update.effective_user.id, session is not None, db_user_id=user["id"]
            ),
        )
        return

    from telegram import ReplyKeyboardRemove
    from bot.chat_picker import PICK_CANCEL_TEXT, build_monitor_dest_picker_keyboard
    from core.security import OWN_BOT_LOOP_ERROR_FA, is_own_management_bot

    text = (getattr(update.message, "text", None) or "").strip()
    if text in (PICK_CANCEL_TEXT, "انصراف"):
        _clear_monitor_fsm(getattr(context, "user_data", None))
        routes = await db.get_all_channel_routes(user["id"])
        await update.message.reply_text(
            "✖️ افزودن مسیر مانیتور لغو شد.",
            reply_markup=ReplyKeyboardRemove(),
        )
        await update.message.reply_text(
            "📡 <b>مانیتور کانال و ربات</b>",
            reply_markup=monitor_menu_kb(routes, back_cb=_monitor_back_cb(context)),
            parse_mode="HTML",
        )
        return

    low_t = text.lower()
    is_valid_shape = (
        (text.startswith("@") and len(text) > 1)
        or text.lstrip("-").isdigit()
        or ("t.me/" in low_t or "telegram.me/" in low_t)
    )
    if not is_valid_shape:
        await update.message.reply_text(
            "❌ <b>فرمت نامعتبر است.</b>\n\n"
            "از دکمه‌های پایین انتخاب کن یا یکی از این فرمت‌ها را بفرست:\n"
            "• یوزرنیم با @ (مثل <code>@channel</code> یا <code>@SomeBot</code>)\n"
            "• آیدی عددی یا لینک <code>t.me/...</code>\n\n"
            "برای لغو «❌ انصراف» را بزن یا /cancel بفرست.",
            parse_mode="HTML",
        )
        return

    if is_own_management_bot(text):
        await update.message.reply_text(OWN_BOT_LOOP_ERROR_FA)
        return

    from core.client_manager import get_client
    client = await get_client(user["id"])
    if not client:
        _clear_monitor_fsm(getattr(context, "user_data", None))
        await update.message.reply_text(
            "❌ اکانت متصل نیست.",
            reply_markup=ReplyKeyboardRemove(),
        )
        return

    try:
        from telethon import utils
        src_entity = await _resolve_monitor_entity_input(client, text)
        if not src_entity:
            raise ValueError("Source not found")
        if is_own_management_bot(src_entity):
            await update.message.reply_text(OWN_BOT_LOOP_ERROR_FA)
            return
        src_id = int(utils.get_peer_id(src_entity))
        src_title = _entity_display_title(src_entity, text)
    except Exception as exc:
        logger.debug(f"Monitor source resolve failed ({text}): {type(exc).__name__}")
        await update.message.reply_text(
            f"❌ چت یا ربات «<b>{html.escape(text[:80])}</b>» پیدا نشد.\n\n"
            "مطمئن شو اکانتت عضو کانال هست یا با ربات چت داشته؛ دوباره بفرست یا از دکمه‌ها انتخاب کن:",
            parse_mode="HTML",
        )
        return

    context.user_data["mon_source_ref"] = str(src_id)
    context.user_data["mon_source_title"] = src_title[:255]
    context.user_data["mon_source_info"] = {"id": int(src_id), "title": src_title[:255]}
    context.user_data.pop("awaiting_mon_source", None)
    context.user_data["awaiting_mon_dest"] = True
    context.user_data["mon_picker_open"] = True

    await update.message.reply_text(
        f"✅ منبع دریافت شد: <b>{html.escape(src_title)}</b> (<code>{src_id}</code>)\n\n"
        "حالا از دکمه‌های پایین <b>مقصد</b> را انتخاب کن، یا آیدی/یوزرنیم/لینک/<code>me</code> بفرست:",
        reply_markup=build_monitor_dest_picker_keyboard(),
        parse_mode="HTML",
    )


async def handle_mon_dest_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """دریافت مقصد و ثبت مسیر"""
    user = await get_or_create_user(update)
    if not await entitlements.is_feature_allowed(user["id"], "channel_monitor"):
        _clear_monitor_fsm(getattr(context, "user_data", None))
        session = await db.get_session(user["id"])
        await update.message.reply_text(
            "⛔ این بخش در دسترس نیست.",
            reply_markup=await main_kb_for_user(
                update.effective_user.id, session is not None, db_user_id=user["id"]
            ),
        )
        return

    from telegram import ReplyKeyboardRemove
    from bot.chat_picker import PICK_CANCEL_TEXT
    from core.security import OWN_BOT_LOOP_ERROR_FA, is_own_management_bot

    dst_ref = (getattr(update.message, "text", None) or "").strip()
    if dst_ref in (PICK_CANCEL_TEXT, "انصراف"):
        _clear_monitor_fsm(getattr(context, "user_data", None))
        routes = await db.get_all_channel_routes(user["id"])
        await update.message.reply_text(
            "✖️ افزودن مسیر مانیتور لغو شد.",
            reply_markup=ReplyKeyboardRemove(),
        )
        await update.message.reply_text(
            "📡 <b>مانیتور کانال و ربات</b>",
            reply_markup=monitor_menu_kb(routes, back_cb=_monitor_back_cb(context)),
            parse_mode="HTML",
        )
        return

    src_info = context.user_data.get("mon_source_info") or {}
    src_ref = context.user_data.get("mon_source_ref", "")
    if not src_info.get("id") and not src_ref:
        _clear_monitor_fsm(getattr(context, "user_data", None))
        await update.message.reply_text(
            "❌ منبع مشخص نیست. از اول شروع کنید.",
            reply_markup=ReplyKeyboardRemove(),
        )
        await update.message.reply_text(
            "منوی اصلی:",
            reply_markup=await main_kb_for_user(
                update.effective_user.id, True, db_user_id=user["id"]
            ),
        )
        return

    low_d = dst_ref.lower()
    is_saved = low_d in ("me", "saved", "ذخیره", "سیو")
    is_valid_shape = (
        is_saved
        or (dst_ref.startswith("@") and len(dst_ref) > 1)
        or dst_ref.lstrip("-").isdigit()
        or ("t.me/" in low_d or "telegram.me/" in low_d)
    )
    if not is_valid_shape:
        await update.message.reply_text(
            "❌ <b>فرمت مقصد نامعتبر است.</b>\n\n"
            "از دکمه‌های پایین انتخاب کن یا یوزرنیم با @، لینک <code>t.me/...</code>، آیدی عددی یا <code>me</code> بفرست:",
            parse_mode="HTML",
        )
        return

    if is_own_management_bot(dst_ref):
        await update.message.reply_text(OWN_BOT_LOOP_ERROR_FA)
        return

    from core.client_manager import get_client
    client = await get_client(user["id"])

    if not client:
        _clear_monitor_fsm(getattr(context, "user_data", None))
        await update.message.reply_text(
            "❌ اکانت متصل نیست.",
            reply_markup=ReplyKeyboardRemove(),
        )
        await update.message.reply_text(
            "منوی اصلی:",
            reply_markup=await main_kb_for_user(
                update.effective_user.id, False, db_user_id=user["id"]
            ),
        )
        return

    try:
        from telethon import utils

        if src_info.get("id"):
            src_id = int(src_info["id"])
            src_title = str(src_info.get("title") or src_id)
        else:
            src_entity = await _resolve_monitor_entity_input(client, str(src_ref))
            if not src_entity:
                raise ValueError("Source not found")
            if is_own_management_bot(src_entity):
                await update.message.reply_text(OWN_BOT_LOOP_ERROR_FA)
                return
            src_id = int(utils.get_peer_id(src_entity))
            src_title = _entity_display_title(src_entity, str(src_ref))

        if is_saved:
            me = await client.get_me()
            dst_id = int(utils.get_peer_id(me))
            dst_title = "Saved Messages"
        else:
            dst_entity = await _resolve_monitor_entity_input(client, dst_ref)
            if not dst_entity:
                raise ValueError("Destination not found")
            if is_own_management_bot(dst_entity):
                await update.message.reply_text(OWN_BOT_LOOP_ERROR_FA)
                return
            dst_id = int(utils.get_peer_id(dst_entity))
            dst_title = _entity_display_title(dst_entity, dst_ref)

        if src_id == dst_id:
            await update.message.reply_text(
                "❌ مبدأ و مقصد نمی‌توانند یکسان باشند. مقصد دیگری بفرست یا «❌ انصراف» بزن."
            )
            return

        await _finalize_monitor_route(update, context, user, src_id, src_title, dst_id, dst_title)
    except Exception as e:
        logger.error(f"Monitor add failed: {e}")
        await update.message.reply_text(
            f"❌ {html.escape(humanize_error(e, action='ثبت مسیر مانیتور'))}\n\n"
            "مطمئن شو اکانتت عضو کانال مقصد است یا دوباره انتخاب کن:",
            parse_mode="HTML",
        )



# ═══════════════════════════════════
# ثبت هندلرها
# ═══════════════════════════════════


async def notify_job_progress(user_db_id: int, job, row: dict = None):
    """
    اطلاع‌رسانی پیشرفت job ادامه‌یافته به کاربر.
    (وقتی سرور ری‌استارت می‌شود، job خودکار ادامه پیدا می‌کند و اینجا
    پیشرفت به کاربر گزارش می‌شود)
    """
    from telegram import Bot
    from config import BOT_TOKEN

    chat_id = job.chat_id or (row or {}).get("chat_id")
    message_id = job.message_id or (row or {}).get("message_id")
    if not chat_id:
        return

    from core import forwarder
    from core import cache_forward

    # job دو مرحله‌ای (کش روی سرور) خلاصه‌ی خودش را دارد
    if isinstance(job, cache_forward.CacheForwardJob):
        stats = None
        if job.db_id and job.phase == "send":
            try:
                stats = await db.cache_stats(job.db_id)
            except Exception as e:
                logger.debug(f"cache stats skipped: {e}")
        text = cache_forward.cache_job_summary(job, stats)
    else:
        text = forwarder.job_summary(job)

    from bot.keyboards import fwd_running_kb, fwd_done_kb
    markup = (
        fwd_running_kb(job) if job.state in ("running", "waiting")
        else fwd_done_kb(paused=job.state != "done")
    )

    bot = Bot(BOT_TOKEN)
    try:
        if message_id:
            await bot.edit_message_text(
                chat_id=chat_id, message_id=message_id,
                text=text, reply_markup=markup, parse_mode="HTML",
            )
        else:
            await bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML")
    except Exception as e:
        logger.debug(f"job progress notify skipped: {e}")
    finally:
        try:
            await bot.session.close()
        except Exception:
            pass


# ═══════════════════════════════════
# دروازه‌ی مسدودی — قبل از همه‌ی هندلرها
# ═══════════════════════════════════

_BAN_CACHE: dict[int, tuple[float, bool]] = {}
_BAN_TTL = 20.0


def invalidate_ban_cache(telegram_id: int) -> None:
    _BAN_CACHE.pop(telegram_id, None)


async def _is_banned(telegram_id: int) -> bool:
    import time as _time
    now = _time.monotonic()
    hit = _BAN_CACHE.get(telegram_id)
    if hit and now - hit[0] < _BAN_TTL:
        return hit[1]
    user = await db.get_user(telegram_id)
    banned = bool(user and user.get("is_banned"))
    if len(_BAN_CACHE) > 5000:
        _BAN_CACHE.clear()
    _BAN_CACHE[telegram_id] = (now, banned)
    return banned


async def ban_gate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    کاربر مسدود هیچ هندلری را اجرا نمی‌کند (قبلاً مسدودی فقط یک فلگ در
    DB بود و کاربر همچنان منوها، خرید و فوروارد را داشت).
    """
    # پاکسازی stateهای موقت روی دستورهای اسلش یا callback های غیرمرتبط
    if context and getattr(context, "user_data", None):
        cb = update.callback_query
        msg = update.message
        is_slash = bool(msg and (msg.text or "").lstrip().startswith("/"))
        if is_slash:
            had_picker_or_awaiting = _has_active_picker_or_awaiting(context.user_data)
            _clear_user_fsm_state(context)
            if had_picker_or_awaiting:
                cmd_word = (msg.text or "").lstrip().split(None, 1)[0].split("@", 1)[0].lower()
                if cmd_word in ("/start", "/cancel"):
                    context.user_data["_dismiss_picker_on_cmd"] = True
                else:
                    from bot.chat_picker import dismiss_reply_picker

                    await dismiss_reply_picker(
                        getattr(context, "bot", None),
                        getattr(getattr(update, "effective_chat", None), "id", None),
                    )
        else:
            if context.user_data.get("ae_input") and (cb and not (cb.data or "").startswith("ae:")):
                context.user_data.pop("ae_input", None)
            if context.user_data.get("bc_draft") and (cb and not (cb.data or "").startswith("bc:")):
                context.user_data.pop("bc_draft", None)
            if context.user_data.get("ef_input") and (cb and not (cb.data or "").startswith("gm:ef:")):
                context.user_data.pop("ef_input", None)
            if context.user_data.get("profile_input") and (cb and not (cb.data or "").startswith("pf:")):
                context.user_data.pop("profile_input", None)
            if context.user_data.get("cp_input") and (cb and not (cb.data or "").startswith("cp:")):
                context.user_data.pop("cp_input", None)
            if cb and not (cb.data or "").startswith("fwd"):
                context.user_data.pop("awaiting_fwd_search", None)
                context.user_data.pop("awaiting_fwd_manual", None)
                context.user_data.pop("fwd_picker_open", None)
            if cb and not ((cb.data or "").startswith("starget_") or (cb.data or "").startswith("storage")):
                context.user_data.pop("awaiting_storage_target", None)
                context.user_data.pop("storage_picker_open", None)
            if cb and not ((cb.data or "").startswith("mon") or (cb.data or "").startswith("storage_monitor") or (cb.data or "").startswith("sp:")):
                context.user_data.pop("awaiting_mon_source", None)
                context.user_data.pop("awaiting_mon_dest", None)
                context.user_data.pop("mon_source_ref", None)
                context.user_data.pop("mon_source_title", None)
                context.user_data.pop("mon_source_info", None)
                context.user_data.pop("mon_picker_open", None)
                context.user_data.pop("mon_back_cb", None)
            if cb and not (cb.data or "").startswith("ab:"):
                clear_auto_backup_fsm(context.user_data)

    tg_user = update.effective_user
    if not tg_user or is_admin_id(tg_user.id):
        return
    try:
        banned = await _is_banned(tg_user.id)
    except Exception as e:
        logger.debug(f"ban gate skipped: {e}")
        return
    if not banned:
        return
    _clear_user_fsm_state(context)

    try:
        if update.callback_query:
            await update.callback_query.answer("⛔ حساب شما مسدود است.", show_alert=True)
        elif update.inline_query:
            await update.inline_query.answer([], cache_time=0, is_personal=True)
        elif update.effective_message and update.effective_chat and \
                update.effective_chat.type == "private" and \
                check_rate_limit(tg_user.id, "ban_notice", 1, 3600):
            await update.effective_message.reply_text("⛔ حساب شما مسدود است.")
    except Exception as e:
        logger.debug(f"ban_gate notice skipped: {e}")
    raise ApplicationHandlerStop



async def route_user_callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    مسیریاب callback های «u:*» (پنل «کاربر با آیدی عددی»).
    مثل AI: با الگو و در گروه ۱ ثبت می‌شود تا هیچ هندلری را نبلعد.
    """
    q = update.callback_query
    if not q or not q.data or not q.data.startswith("u:"):
        return
    try:
        user = await get_or_create_user(update)
        from bot.user_panel import cb_user
        await cb_user(update, context, user["id"])
    except Exception as e:
        logger.error(f"user panel callback failed: {type(e).__name__}: {e}")
        try:
            await q.answer("خطا در پنل کاربر", show_alert=True)
        except Exception:
            pass


async def route_special_callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    مسیریاب callback های «sp:*» (⭐ قابلیت‌های ویژه — شناسنامه/دامپ/لیسن).
    مثل AI و پنل کاربر در گروه ۱ ثبت می‌شود تا هیچ هندلری را نبلعد و اگر
    مربوط نبود، سریع رد شود.
    """
    q = update.callback_query
    if not q or not q.data or not q.data.startswith("sp:"):
        return
    try:
        from bot.special import route_special_callbacks as _route
        await _route(update, context)
    except Exception as e:
        logger.error(f"special panel callback failed: {type(e).__name__}: {e}")
        try:
            await q.answer("خطا در قابلیت‌های ویژه", show_alert=True)
        except Exception:
            pass


async def route_ai_callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    مسیریاب callback های «ai:*» (پنل هوش مصنوعی) و پیش‌نویس‌ها.
    TypeHandler است تا ترتیب هندلرهای دیگر را به‌هم نزند و اگر مربوط
    نبود، سریع رد شود.
    """
    q = update.callback_query
    if not q or not q.data:
        return
    data = q.data
    if not (data.startswith("ai:") or data.startswith("ai_send:")
            or data.startswith("ai_edit:") or data.startswith("ai_drop:")):
        return

    user = await get_or_create_user(update)
    try:
        if data.startswith("ai:"):
            from bot.ai_panel import cb_ai
            await cb_ai(update, context, user["id"])
        else:
            from bot.ai_panel import cb_ai_draft
            await cb_ai_draft(update, context, user["id"])
    except Exception as e:
        logger.error(f"AI panel callback failed: {type(e).__name__}: {e}")
        try:
            await q.answer("خطا در پنل هوش مصنوعی", show_alert=True)
        except Exception:
            pass


def register_handlers(app: Application):
    """
    ثبت هندلرها — ⚠️ همگام (sync) است و باید همین‌طور بماند.

    این تابع در main.py بدون await صدا زده می‌شود؛ اگر async شود و
    کسی await نکند، هیچ هندلری ثبت نمی‌شود و ربات بالا می‌آید ولی کاملاً
    ساکت می‌ماند (بدون هیچ خطایی در لاگ). تست tests/test_bot_dispatch.py
    همین مسیر را چک می‌کند.
    """
    """ثبت همه هندلرها با اولویت درست"""

    # ── 0. مسدودی (group=-2 → قبل از همه) و دریافت پیام همگانی ادمین (group=-1 → قبل از group=0) ──
    app.add_handler(TypeHandler(Update, ban_gate), group=-2)
    app.add_handler(
        MessageHandler(
            filters.ChatType.PRIVATE & ~filters.COMMAND,
            handle_bc_message_input,
        ),
        group=-1,
    )

    # ── 1. Commands ──
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("dice", cmd_dice_panel))
    app.add_handler(CommandHandler("activate", cmd_activate))
    app.add_handler(CommandHandler("users", cmd_users))
    app.add_handler(CommandHandler("backup", cmd_admin_backup))

    # ── 2. Callback queries ──
    # کیبورد لاگین
    app.add_handler(CallbackQueryHandler(cb_code_digit, pattern=r"^code_[0-9]$"))
    app.add_handler(CallbackQueryHandler(cb_code_back, pattern="^code_back$"))
    app.add_handler(CallbackQueryHandler(cb_code_cancel, pattern="^code_cancel$"))
    app.add_handler(CallbackQueryHandler(cb_code_submit, pattern="^code_submit$"))

    # noop
    async def cb_noop(update: Update, context: ContextTypes.DEFAULT_TYPE):
        await update.callback_query.answer()
    app.add_handler(CallbackQueryHandler(cb_noop, pattern="^noop$"))

    # ── ۵.۵ پنل هوش مصنوعی (ai:*) و پیش‌نویس‌های پاسخ (ai_send/ai_edit/ai_drop) ──
    # ⚠️ این‌جا باید الگو (pattern) داشته باشیم: در PTB در هر گروه فقط یک
    # هندلر اجرا می‌شود، پس یک هندلر «همه‌گیر» (TypeHandler(Update)) بقیه‌ی
    # دکمه‌ها و پیام‌ها را می‌بلعد و ربات به هیچ‌چیز جواب نمی‌دهد.
    # گروه ۱ (نه ۰): حتی اگر بعداً کسی هندلر همه‌گیری در گروه ۰ اضافه کند،
    # این دکمه‌ها مستقل می‌مانند — و برعکس، این‌ها هم چیزی را نمی‌بلعند.
    # تست tests/test_bot_dispatch.py همین را چک می‌کند.
    app.add_handler(CallbackQueryHandler(route_ai_callbacks, pattern=r"^ai:"),
                    group=1)
    app.add_handler(CallbackQueryHandler(route_ai_callbacks,
                                         pattern=r"^ai_(send|edit|drop):"),
                    group=1)

    # ── ۵.۶ پنل کاربر با آیدی عددی (u:*) ──
    app.add_handler(CallbackQueryHandler(route_user_callbacks, pattern=r"^u:"),
                    group=1)

    # ⭐ قابلیت‌های ویژه (شناسنامه/دامپ/لیسن) — گروه ۱، مثل AI و پنل کاربر
    app.add_handler(CallbackQueryHandler(route_special_callbacks,
                                        pattern=r"^sp:"),
                    group=1)

    # منوی اصلی
    app.add_handler(CallbackQueryHandler(cb_back_main, pattern="^back_main$"))
    app.add_handler(CallbackQueryHandler(cb_connect, pattern="^connect$"))
    app.add_handler(CallbackQueryHandler(cb_panel, pattern="^panel$"))
    app.add_handler(CallbackQueryHandler(cb_features, pattern="^features$"))
    app.add_handler(CallbackQueryHandler(cb_toggle_feature, pattern=r"^toggle_"))

    # ذخیره‌سازی — ترتیب مهمه!
    app.add_handler(CallbackQueryHandler(cb_storage, pattern="^storage$"))
    app.add_handler(CallbackQueryHandler(cb_monitor_menu, pattern="^storage_monitor_menu$"))
    app.add_handler(CallbackQueryHandler(cb_storage_target_saved, pattern=r"^starget_.+_saved$"))
    app.add_handler(CallbackQueryHandler(cb_storage_target_custom, pattern=r"^starget_.+_custom$"))
    app.add_handler(CallbackQueryHandler(cb_storage_target_owned, pattern=r"^starget_.+_own$"))
    app.add_handler(CallbackQueryHandler(cb_storage_owned_page, pattern=r"^starget_.+_own_p\d+$"))
    app.add_handler(CallbackQueryHandler(cb_storage_owned_pick, pattern=r"^starget_.+_own_i\d+$"))
    app.add_handler(CallbackQueryHandler(cb_storage_feature, pattern=r"^storage_"))

    # مانیتور
    app.add_handler(CallbackQueryHandler(cb_mon_add, pattern="^mon_add$"))
    app.add_handler(CallbackQueryHandler(cb_mon_toggle, pattern=r"^mon_toggle_"))
    app.add_handler(CallbackQueryHandler(cb_mon_delete, pattern=r"^mon_delete_"))
    app.add_handler(CallbackQueryHandler(cb_mon_confirm_del, pattern=r"^mon_confirm_del_"))

    # سایر
    app.add_handler(CallbackQueryHandler(cb_onboarding, pattern=r"^ob:"))
    app.add_handler(CallbackQueryHandler(cb_name_clock, pattern=r"^nc:"))
    app.add_handler(CallbackQueryHandler(cb_inline_games, pattern=r"^gm:"))
    app.add_handler(CallbackQueryHandler(cb_betting_games, pattern=r"^bet:"))
    app.add_handler(CallbackQueryHandler(cb_dice_arcade, pattern=r"^da:"))
    app.add_handler(CallbackQueryHandler(cb_auto_backup, pattern=r"^ab:"))
    app.add_handler(CallbackQueryHandler(cb_whisper_read, pattern=r"^wh:read:"))
    app.add_handler(CallbackQueryHandler(cb_whisper_snoop, pattern=r"^wh:snoop:"))
    app.add_handler(CallbackQueryHandler(cb_whisper_legacy, pattern=r"^wh:r:"))
    app.add_handler(CallbackQueryHandler(cb_card_challenge, pattern=r"^card:"))
    app.add_handler(CallbackQueryHandler(cb_user_profile, pattern=r"^user_profile$"))
    app.add_handler(CallbackQueryHandler(cb_shop_info, pattern=r"^shop:info:([A-Za-z0-9_:-]+)$"))
    app.add_handler(CallbackQueryHandler(cb_channel_mission, pattern=r"^mission:ch_(?:join:(?:menu|start)|boost:menu)$"))
    app.add_handler(CallbackQueryHandler(cb_user_profile_actions, pattern=r"^up:"))
    app.add_handler(CallbackQueryHandler(cb_profile_editor, pattern=r"^pf:"))
    app.add_handler(CallbackQueryHandler(cb_subscription, pattern="^subscription$"))
    app.add_handler(CallbackQueryHandler(cb_mute_unmute, pattern=r"^mute:del:"))
    app.add_handler(CallbackQueryHandler(cb_disconnect, pattern="^disconnect$"))
    app.add_handler(CallbackQueryHandler(cb_confirm_disconnect, pattern="^confirm_disconnect$"))
    app.add_handler(CallbackQueryHandler(cb_help, pattern="^help$"))
    app.add_handler(CallbackQueryHandler(cb_help_nav, pattern=r"^hlp:"))

    # راهنمای inline (پشتوانه‌ی `.راهنما` در همه‌ی چت‌ها)
    app.add_handler(InlineQueryHandler(inline_help, pattern=r"^help"))

    # پنل ساعت کنار اسم inline (پشتوانه‌ی `.ساعت`)
    app.add_handler(InlineQueryHandler(inline_name_clock, pattern=INLINE_CLOCK_PATTERN))

    # تقویم جلالی یادآور `.یادم بیار`
    app.add_handler(CallbackQueryHandler(cb_reminder_calendar, pattern=r"^rem:"))
    app.add_handler(InlineQueryHandler(inline_reminder, pattern=REMINDER_INLINE_PATTERN))

    # ترجمه هوشمند inline (پشتوانه‌ی `.ترجمه` و `.tr`)
    app.add_handler(CallbackQueryHandler(cb_translate_pick, pattern=r"^tr:"))
    app.add_handler(InlineQueryHandler(inline_translate, pattern=r"^tr(?:\s|$)"))

    # هشدار قفل قابلیت از طریق inline (باید پیش از پاپ‌آپ پیش‌فرض باشد)
    app.add_handler(InlineQueryHandler(inline_locked_feature, pattern=INLINE_LOCK_PATTERN))

    # پیام نجوا inline (`.نجوا`, باید پیش از بازی‌های inline و پاپ‌آپ پیش‌فرض باشد)
    app.add_handler(InlineQueryHandler(inline_whisper, pattern=r"^wh:"))
    app.add_handler(InlineQueryHandler(inline_whisper_targeted, pattern=WHISPER_TARGETED_INLINE_PATTERN))

    # چالش کارت کاپلی/رفاقتی (`.کارت`, باید پیش از نجوای سریع `\S` و پاپ‌آپ پیش‌فرض باشد)
    app.add_handler(InlineQueryHandler(on_card_inline_query, pattern=CARD_INLINE_PATTERN))

    # بازی‌های inline + نجوای سریع مخاطبین اخیر + پاپ‌آپ پیش‌فرض `@bot_username` بالای چت
    app.add_handler(InlineQueryHandler(inline_game_query, pattern=INLINE_GAME_FILTER_PATTERN))
    app.add_handler(InlineQueryHandler(inline_whisper_quick, pattern=r"\S"))
    app.add_handler(InlineQueryHandler(inline_popup_launcher))
    app.add_handler(ChosenInlineResultHandler(on_card_chosen_inline_result, pattern=r"^card:"))
    app.add_handler(ChosenInlineResultHandler(on_whisper_chosen_inline_result))

    # ── 3. خرید اشتراک ──
    app.add_handler(CallbackQueryHandler(cb_buy_plan, pattern=r"^buyplan_"))
    app.add_handler(CallbackQueryHandler(cb_send_receipt, pattern=r"^sendreceipt_"))
    app.add_handler(CallbackQueryHandler(cb_my_requests, pattern="^my_requests$"))

    # ── 4. پنل ادمین ──
    app.add_handler(CallbackQueryHandler(cb_admin, pattern="^admin$"))
    app.add_handler(CallbackQueryHandler(cb_admin, pattern=r"^admin_back$"))
    app.add_handler(CallbackQueryHandler(cb_admin_server_snapshot, pattern=r"^adm_server_snapshot(?::confirm)?$"))
    app.add_handler(CallbackQueryHandler(cb_admin_toggle_trans_engine, pattern="^admin_toggle_trans_engine$"))
    app.add_handler(CallbackQueryHandler(cb_admin_toggle_free_games, pattern="^admin_toggle_free_games$"))
    app.add_handler(CallbackQueryHandler(cb_admin_promo_channel, pattern=r"^admin_promo_channel$"))
    app.add_handler(CallbackQueryHandler(cb_admin_promo_set, pattern=r"^admin_promo_set$"))
    app.add_handler(CallbackQueryHandler(cb_admin_promo_clear, pattern=r"^admin_promo_clear$"))
    app.add_handler(CallbackQueryHandler(cb_admin_promo_rw, pattern=r"^admin_promo_rw_(join|boost)$"))
    app.add_handler(CallbackQueryHandler(cb_admin_stats, pattern="^admin_stats$"))
    app.add_handler(CallbackQueryHandler(cb_admin_requests, pattern="^admin_requests$"))
    app.add_handler(CallbackQueryHandler(cb_admin_users, pattern=r"^admin_users_\d+$"))
    app.add_handler(CallbackQueryHandler(cb_admin_user, pattern=r"^admin_user_\d+$"))
    app.add_handler(CallbackQueryHandler(cb_admin_approve, pattern=r"^adm_okc?_\d+$"))
    app.add_handler(CallbackQueryHandler(cb_admin_reject, pattern=r"^adm_no_\d+$"))
    app.add_handler(CallbackQueryHandler(cb_admin_review_restore, pattern=r"^adm_rev_\d+$"))
    app.add_handler(CallbackQueryHandler(cb_admin_grant, pattern=r"^admsubc?_"))
    app.add_handler(CallbackQueryHandler(cb_admin_cancel_sub, pattern=r"^admcancelc?_"))
    app.add_handler(CallbackQueryHandler(cb_admin_ban, pattern=r"^admbanc?_"))
    app.add_handler(CallbackQueryHandler(cb_admin_ai_access, pattern=r"^admai_\d+$"))
    app.add_handler(CallbackQueryHandler(cb_admin_ai_prompt_access, pattern=r"^adm_ai_prompt:\d+$"))
    app.add_handler(CallbackQueryHandler(cb_admin_antidelete_pv_notify, pattern=r"^adm_adpv:\d+$"))
    app.add_handler(CallbackQueryHandler(cb_admin_entitlements, pattern=r"^ae:"))
    app.add_handler(CallbackQueryHandler(cb_admin_broadcast, pattern=r"^bc:"))
    app.add_handler(CallbackQueryHandler(cb_admin_content_pool, pattern=r"^cp:"))
    app.add_handler(CallbackQueryHandler(cb_admin_backup, pattern=r"^bk:"))

    # ── 5. فوروارد محتوا ──
    app.add_handler(CallbackQueryHandler(cb_fwd_start, pattern="^fwd_start$"))
    app.add_handler(CallbackQueryHandler(cb_fwd_nav, pattern=r"^fwd_show_(src|dst)$"))
    app.add_handler(CallbackQueryHandler(cb_fwd_page, pattern=r"^fwd_(src|dst)_p\d+$"))
    app.add_handler(CallbackQueryHandler(cb_fwd_pick, pattern=r"^fwd_(src|dst)_i\d+$"))
    app.add_handler(CallbackQueryHandler(cb_fwd_filter, pattern="^fwd_flt$"))
    app.add_handler(CallbackQueryHandler(cb_fwd_search, pattern="^fwd_srch$"))
    app.add_handler(CallbackQueryHandler(cb_fwd_clear_search, pattern="^fwd_srch_clr$"))
    app.add_handler(CallbackQueryHandler(cb_fwd_dst_saved, pattern="^fwd_dst_saved$"))
    app.add_handler(CallbackQueryHandler(cb_fwd_manual, pattern=r"^fwd_(src|dst)_manual$"))
    app.add_handler(CallbackQueryHandler(cb_fwd_join, pattern=r"^fwd_join_"))
    app.add_handler(CallbackQueryHandler(cb_fwd_cancel_join, pattern="^fwd_cancel_join$"))
    app.add_handler(CallbackQueryHandler(
        cb_fwd_opt, pattern=r"^fwd_(limit|mode|media|cache|cachemedia|speed)$"
    ))
    app.add_handler(CallbackQueryHandler(cb_fwd_go, pattern="^fwd_go$"))
    app.add_handler(CallbackQueryHandler(cb_fwd_stop, pattern=r"^fwd_stop_\d+$"))
    app.add_handler(CallbackQueryHandler(cb_fwd_resume, pattern="^fwd_resume$"))
    app.add_handler(CallbackQueryHandler(cb_fwd_unlock, pattern="^fwd_unlock$"))
    app.add_handler(CallbackQueryHandler(cb_fwd_delete, pattern="^fwd_delete$"))
    app.add_handler(CallbackQueryHandler(cb_fwd_delete_confirm, pattern="^fwd_delete_confirm$"))
    app.add_handler(CallbackQueryHandler(cb_fwd_delete_cancel, pattern="^fwd_delete_cancel$"))

    # ── 6. عکس رسید پرداخت و عکس پروفایل کاربری ──
    app.add_handler(MessageHandler(
        (
            filters.PHOTO
            | filters.Document.ALL
            | filters.VIDEO
            | filters.ANIMATION
            | filters.Sticker.ALL
            | filters.AUDIO
            | filters.VOICE
        )
        & filters.ChatType.PRIVATE,
        handle_receipt_photo,
    ))

    # ── ۶.۵. بازی‌های انیمیشنی دایس (در پی‌وی و گروه‌ها) ──
    app.add_handler(MessageHandler(filters.Dice.ALL, handle_dice_roll))
    app.add_handler(MessageHandler(
        filters.ChatType.GROUPS & filters.TEXT & ~filters.COMMAND & filters.REPLY,
        handle_dice_group_stake_reply,
    ))

    # ── ۶.۶ انتخابگر بومی چت/کانال/گروه/ربات/کاربر (CHAT_SHARED / USERS_SHARED) ──
    app.add_handler(MessageHandler(
        filters.ChatType.PRIVATE & (filters.StatusUpdate.CHAT_SHARED | filters.StatusUpdate.USERS_SHARED),
        handle_shared_chat_picker,
    ))

    # ── 7. Text Router (state-based) ──
    app.add_handler(MessageHandler(
        filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE,
        handle_text_router,
    ))

    logger.info("All handlers registered")