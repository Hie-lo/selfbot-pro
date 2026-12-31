"""
پنل ادمین — بررسی درخواست‌های اشتراک، فعال‌سازی اشتراک و مدیریت مشتریان
"""

import html
import logging
import time
from datetime import datetime, timezone

from telegram import InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from config import PLANS, ADMIN_TELEGRAM_ID
from bot.texts import t
from bot.keyboards import (
    admin_menu_kb,
    admin_review_kb,
    admin_users_kb,
    admin_user_kb,
    back_kb,
)
from bot.subscription import is_admin, check_subscription, plan_label
from core.security import calc_plan_expiry
from core import access, channel_missions, economy_settings, entitlements, loyalty, server_snapshot
from bot.ui_theme import styled_button
from database import db

logger = logging.getLogger("bot.admin")

PER_PAGE = 8


def _clear_ae_input(context: ContextTypes.DEFAULT_TYPE | None) -> None:
    if context and getattr(context, "user_data", None):
        context.user_data.pop("ae_input", None)
        context.user_data.pop("bc_draft", None)
        context.user_data.pop("cp_input", None)
        context.user_data.pop("awaiting_promo_channel", None)
        context.user_data.pop("awaiting_promo_reward", None)


def _guard(update: Update) -> bool:
    """فقط ادمین اجازه دارد"""
    user = update.effective_user
    return bool(user and is_admin(user.id))


def _display_name(user: dict) -> str:
    name = (user.get("first_name") or "").strip() or "بدون نام"
    if user.get("username"):
        name += f" (@{user['username']})"
    return html.escape(name)


# ═══════════════════════════════════
# منوی ادمین
# ═══════════════════════════════════


async def render_admin_panel_view(
    admin_tg_id: int | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """ساخت متن و کیبورد زنده پنل ادمین (قابل استفاده در cb_admin و بازگشت از ریست کل اکونومی)."""
    del admin_tg_id
    pending = await db.count_pending_requests()
    engine = await db.get_translation_engine()
    free_games_on = await db.is_free_games_without_session_enabled()
    promo_channel_id = await channel_missions.get_promo_channel_id()
    try:
        pending_upgrades = len(await loyalty.list_pending_upgrade_requests())
    except Exception:
        pending_upgrades = 0
    return (
        t("admin_panel", pending=pending),
        admin_menu_kb(
            pending,
            engine,
            pending_upgrades=pending_upgrades,
            free_games_no_session=free_games_on,
            promo_channel_id=promo_channel_id,
        ),
    )


async def _render_admin_menu(query) -> None:
    text, kb = await render_admin_panel_view()
    try:
        await query.edit_message_text(
            text,
            reply_markup=kb,
            parse_mode="HTML",
        )
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise


async def cb_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not _guard(update):
        await query.answer(t("admin_only"), show_alert=True)
        return
    _clear_ae_input(context)
    await query.answer()
    await _render_admin_menu(query)


async def cb_admin_toggle_trans_engine(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not _guard(update):
        await query.answer(t("admin_only"), show_alert=True)
        return
    _clear_ae_input(context)
    new_engine = await db.toggle_translation_engine()
    label = "AI" if new_engine == "ai" else "Library"
    await query.answer(f"🔄 موتور ترجمه: {label}", show_alert=True)
    await _render_admin_menu(query)


async def cb_admin_toggle_free_games(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """روشن/خاموش کردن دسترسی رایگان بازی‌ها برای کاربران بدون سشن یا مهمان."""
    query = update.callback_query
    if not _guard(update):
        await query.answer(t("admin_only"), show_alert=True)
        return
    _clear_ae_input(context)
    new_state = await db.toggle_free_games_without_session()
    label = "🟢 روشن شد" if new_state else "🔴 خاموش شد"
    await query.answer(f"🎮 بازی رایگان بدون سشن: {label}", show_alert=True)
    await _render_admin_menu(query)


async def cb_admin_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not _guard(update):
        await query.answer(t("admin_only"), show_alert=True)
        return
    _clear_ae_input(context)
    await query.answer()

    stats = await db.count_users()
    await query.edit_message_text(
        t("admin_stats", **stats),
        reply_markup=back_kb("admin"),
        parse_mode="HTML",
    )


# ═══════════════════════════════════
# درخواست‌های اشتراک
# ═══════════════════════════════════


async def cb_admin_requests(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not _guard(update):
        await query.answer(t("admin_only"), show_alert=True)
        return
    _clear_ae_input(context)
    await query.answer()

    requests = await db.get_pending_requests()
    if not requests:
        await query.edit_message_text(
            t("admin_no_requests"), reply_markup=back_kb("admin")
        )
        return

    await query.edit_message_text(
        f"📥 <b>{len(requests)}</b> درخواست در انتظار بررسی:",
        reply_markup=back_kb("admin"),
        parse_mode="HTML",
    )

    # هر درخواست با عکس رسید + دکمه تایید/رد جداگانه ارسال می‌شود
    for req in requests:
        caption = t(
            "admin_req_new",
            req_id=req["id"],
            name=html.escape((req.get("first_name") or "کاربر").strip()),
            username=html.escape(
                f" (@{req['username']})" if req.get("username") else ""
            ),
            tg_id=req["telegram_id"],
            title=req["plan_title"],
            days=req["days"],
            price=f"{req['price']:,}",
            date=str(req["created_at"])[:16],
        )
        file_id = req.get("receipt_file_id")
        try:
            if file_id:
                await context.bot.send_photo(
                    chat_id=update.effective_chat.id,
                    photo=file_id,
                    caption=caption,
                    parse_mode="HTML",
                    reply_markup=admin_review_kb(req["id"]),
                )
            else:
                raise ValueError("no file_id")
        except Exception as e:
            logger.warning(f"Send request #{req['id']} photo failed: {e}")
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text=caption,
                parse_mode="HTML",
                reply_markup=admin_review_kb(req["id"]),
            )


async def _grant_subscription(user: dict, days: int) -> datetime:
    """تمدید/فعال‌سازی اشتراک یک کاربر"""
    expires = calc_plan_expiry(days, user.get("plan_expires_at"))
    await db.set_user_plan(user["telegram_id"], "premium", expires)
    return expires


async def cb_admin_review_restore(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """بازگردانی کارت بررسی رسید در صورت انصراف ادمین از تایید."""
    query = update.callback_query
    if not _guard(update):
        await query.answer(t("admin_only"), show_alert=True)
        return
    try:
        req_id = int((query.data or "").replace("adm_rev_", "", 1))
    except ValueError:
        await query.answer("❌ شناسه درخواست نامعتبر است", show_alert=True)
        return
    req = await db.get_subscription_request(req_id)
    if not req or req["status"] != "pending":
        await query.answer(t("admin_reversed"), show_alert=True)
        return
    await query.answer()
    caption = t(
        "admin_req_new",
        req_id=req["id"],
        name=html.escape((req.get("first_name") or "کاربر").strip()),
        username=html.escape(f" (@{req['username']})" if req.get("username") else ""),
        tg_id=req["telegram_id"],
        title=req["plan_title"],
        days=req["days"],
        price=f"{req['price']:,}",
        date=str(req["created_at"])[:16],
    )
    kb = admin_review_kb(req_id)
    try:
        if query.message and getattr(query.message, "caption", None) is not None:
            await query.edit_message_caption(caption=caption, parse_mode="HTML", reply_markup=kb)
        else:
            await query.edit_message_text(caption, parse_mode="HTML", reply_markup=kb)
    except Exception as e:
        logger.debug(f"review restore skipped: {e}")


async def cb_admin_approve(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query

    if not _guard(update):
        await query.answer(t("admin_only"), show_alert=True)
        return

    data = query.data or ""
    is_confirm = data.startswith("adm_okc_")
    raw_id = data.replace("adm_okc_" if is_confirm else "adm_ok_", "", 1)
    try:
        req_id = int(raw_id)
    except ValueError:
        await query.answer("❌ شناسه درخواست نامعتبر است", show_alert=True)
        return

    if not is_confirm:
        req_pre = await db.get_subscription_request(req_id)
        if not req_pre or req_pre["status"] != "pending":
            await query.answer(t("admin_reversed"), show_alert=True)
            return
        from bot.ui_theme import styled_button
        from telegram import InlineKeyboardMarkup
        kb = InlineKeyboardMarkup([
            [
                styled_button("✅ تایید نهایی اشتراک", callback_data=f"adm_okc_{req_id}", style="success"),
                styled_button("❌ انصراف", callback_data=f"adm_rev_{req_id}", style="danger"),
            ]
        ])
        confirm_msg = (
            f"⚠️ <b>تایید پرداخت و فعال‌سازی اشتراک</b>\n\n"
            f"🔖 درخواست: <code>{req_id}</code>\n"
            f"📦 پلن: <b>{html.escape(str(req_pre.get('plan_title') or ''))}</b> ({int(req_pre.get('days') or 0)} روز)\n"
            f"👤 کاربر: <code>{req_pre['telegram_id']}</code>\n\n"
            "آیا از تایید این درخواست مطمئن هستید؟"
        )
        await query.answer()
        if query.message and getattr(query.message, "caption", None) is not None:
            await query.edit_message_caption(caption=confirm_msg, parse_mode="HTML", reply_markup=kb)
        else:
            await query.edit_message_text(confirm_msg, parse_mode="HTML", reply_markup=kb)
        return

    # جلوگیری از تایید دوباره با دو کلیک پشت سر هم
    resolved = await db.resolve_subscription_request(
        req_id, "approved", update.effective_user.id
    )
    if not resolved:
        await query.answer(t("admin_reversed"), show_alert=True)
        return

    req = await db.get_subscription_request(req_id)
    if not req:
        await query.answer("❌ درخواست پیدا نشد", show_alert=True)
        return

    user = await db.get_user(req["telegram_id"])
    if not user:
        await query.answer("❌ کاربر پیدا نشد", show_alert=True)
        return
    prev_expiry = user.get("plan_expires_at")
    prev_plan = user.get("plan")
    expires = await _grant_subscription(user, req["days"])

    try:
        from bot.admin_entitlements import on_subscription_granted
        await on_subscription_granted(
            context.bot, user["id"], req["days"], prev_expiry, previous_plan=prev_plan
        )
    except Exception as e:
        logger.warning(f"on_subscription_granted on approve failed: {e}")

    await db.audit_log(
        user["id"], "subscription_approved",
        f"#{req_id} {req['plan_key']} by {update.effective_user.id}",
    )

    await query.answer(t("admin_req_approved", req_id=req_id), show_alert=True)

    days_left = (expires - datetime.now(timezone.utc)).days
    note = f"\n\n✅ <b>تایید شد</b> — انقضا: {expires.strftime('%Y-%m-%d')}"
    try:
        if query.message and query.message.caption is not None:
            await query.edit_message_caption(
                caption=query.message.caption_html + note, parse_mode="HTML",
            )
        elif query.message:
            await query.edit_message_text(
                query.message.text_html + note, parse_mode="HTML",
            )
    except Exception as e:
        logger.debug(f"approve message edit skipped: {e}")

    # اگر سلف‌بات به‌خاطر انقضا معلق بود، همین حالا برمی‌گردد
    try:
        await access.sync_user(user["id"])
    except Exception as e:
        logger.warning(f"sync_user after approve failed user={user['id']}: {type(e).__name__}: {e}")

    # اطلاع به مشتری
    try:
        await context.bot.send_message(
            chat_id=user["telegram_id"],
            text=t(
                "sub_approved",
                title=req["plan_title"],
                expires=expires.strftime("%Y-%m-%d"),
                days=days_left,
            ),
            parse_mode="HTML",
        )
    except Exception as e:
        logger.warning(f"Notify approved user failed: {e}")


async def cb_admin_reject(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query

    if not _guard(update):
        await query.answer(t("admin_only"), show_alert=True)
        return

    try:
        req_id = int((query.data or "").replace("adm_no_", "", 1))
    except ValueError:
        await query.answer("❌ شناسه درخواست نامعتبر است", show_alert=True)
        return
    req = await db.get_subscription_request(req_id)
    if not req or req["status"] != "pending":
        await query.answer(t("admin_reversed"), show_alert=True)
        return

    context.user_data["awaiting_reject_req"] = req_id
    await query.answer()
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=f"📝 {t('admin_req_ask_reject')}\n\n🔖 درخواست: <code>{req_id}</code>",
        parse_mode="HTML",
    )


async def handle_reject_reason(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """دریافت علت رد درخواست"""
    req_id = context.user_data.pop("awaiting_reject_req", None)
    if not req_id:
        return

    reason = (update.message.text or "").strip()[:300]

    resolved = await db.resolve_subscription_request(
        req_id, "rejected", update.effective_user.id, reason
    )
    if not resolved:
        await update.message.reply_text(t("admin_reversed"))
        return

    req = await db.get_subscription_request(req_id)
    await db.audit_log(
        req["user_id"], "subscription_rejected",
        f"#{req_id} reason={reason[:100]}",
    )

    await update.message.reply_text(
        t("admin_req_rejected", req_id=req_id)
    )

    try:
        await context.bot.send_message(
            chat_id=req["telegram_id"],
            text=t("sub_rejected", reason=f"📝 علت: {html.escape(reason)}"),
            parse_mode="HTML",
        )
    except Exception as e:
        logger.warning(f"Notify rejected user failed: {e}")


# ═══════════════════════════════════
# مدیریت مشتریان
# ═══════════════════════════════════


async def cb_admin_users(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not _guard(update):
        await query.answer(t("admin_only"), show_alert=True)
        return
    _clear_ae_input(context)
    try:
        page = int((query.data or "").replace("admin_users_", "", 1))
    except ValueError:
        await query.answer("❌ صفحه نامعتبر", show_alert=True)
        return
    await query.answer()
    users = await db.get_all_users()
    total = len(users)

    for u in users:
        u["_has_sub"] = await check_subscription(u)

    start = page * PER_PAGE
    chunk = users[start:start + PER_PAGE]

    if not chunk and page > 0:
        page = 0
        chunk = users[:PER_PAGE]

    await query.edit_message_text(
        t(
            "admin_users_title",
            page=page + 1,
            total=total,
        ),
        reply_markup=admin_users_kb(chunk, page, PER_PAGE, total),
        parse_mode="HTML",
    )


async def cb_admin_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not _guard(update):
        await query.answer(t("admin_only"), show_alert=True)
        return
    _clear_ae_input(context)
    try:
        db_user_id = int((query.data or "").replace("admin_user_", "", 1))
    except ValueError:
        await query.answer("❌ شناسه نامعتبر", show_alert=True)
        return
    await render_admin_user(query, db_user_id, answer_query=True)


async def render_admin_user(query, db_user_id: int, *, answer_query: bool = False):
    """نمایش کارت یک مشتری (با مدیریت امن BadRequest: Message is not modified)"""
    user = await db.get_user_by_db_id(db_user_id)
    if not user:
        if answer_query:
            try:
                await query.answer()
            except Exception:
                pass
        await query.edit_message_text(
            "❌ کاربر پیدا نشد", reply_markup=back_kb("admin_users_0")
        )
        return

    has_sub = await check_subscription(user)
    expires = (
        str(user["plan_expires_at"])[:16] if user.get("plan_expires_at") else "—"
    )
    features = await db.get_features(db_user_id)
    enabled = sum(1 for f in features if f["is_enabled"])
    session = await db.get_session(db_user_id)

    status = "🚫 مسدود" if user.get("is_banned") else access.status_label(session)

    base_text = t(
        "admin_user_title",
        name=html.escape((user.get("first_name") or "بدون نام")),
        username=html.escape(
            f" (@{user['username']})" if user.get("username") else ""
        ),
        tg_id=user["telegram_id"],
        plan=plan_label(user.get("plan")),
        expires=expires if has_sub else "—",
        status=status,
        features=enabled,
    )
    try:
        tier_slug = user.get("tier_slug") or "starter"
        tier_obj = await db.get_tier(tier_slug)
        tier_title = html.escape(str((tier_obj or {}).get("title_fa") or tier_slug))
        pts = int(user.get("loyalty_points") or 0)
        toks = int(user.get("ai_tokens") or 0)
        loyalty_line = f"🏅 سطح: <b>{tier_title}</b> · 🪙 سکه: <b>{pts:,}</b> · 🎟 توکن: <b>{toks:,}</b>"
        if "\n\nبرای فعال‌سازی" in base_text:
            base_text = base_text.replace(
                "\n\nبرای فعال‌سازی",
                f"\n{loyalty_line}\n\nبرای فعال‌سازی",
                1,
            )
        else:
            base_text += f"\n{loyalty_line}"
    except Exception as e:
        logger.debug(f"loyalty summary line skipped: {e}")

    ai_reply_on = await entitlements.is_feature_allowed(user["id"], "ai_reply")
    ai_prompt_on = await entitlements.is_feature_allowed(user["id"], "ai_prompt")

    try:
        await query.edit_message_text(
            base_text,
            reply_markup=admin_user_kb(
                user["telegram_id"],
                bool(user.get("is_banned")),
                PLANS,
                has_ai_access=ai_reply_on,
                user_id=user["id"],
                has_ai_prompt_access=ai_prompt_on,
                has_antidelete_pv_notify=bool(user.get("antidelete_pv_notify", False)),
            ),
            parse_mode="HTML",
        )
        if answer_query:
            try:
                await query.answer()
            except Exception:
                pass
    except BadRequest as exc:
        if "not modified" in str(exc).lower():
            try:
                await query.answer("✅ اطلاعات به‌روز است.")
            except Exception:
                pass
            return
        raise


async def cb_admin_grant(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """فعال‌سازی دستی اشتراک توسط ادمین"""
    query = update.callback_query

    if not _guard(update):
        await query.answer(t("admin_only"), show_alert=True)
        return
    _clear_ae_input(context)

    data = query.data or ""
    is_confirm = data.startswith("admsubc_")
    payload = data.replace("admsubc_" if is_confirm else "admsub_", "", 1)
    tg_id_str, _, plan_key = payload.partition("_")
    plan = PLANS.get(plan_key)
    try:
        tg_id_val = int(tg_id_str)
    except ValueError:
        await query.answer("❌ نامعتبر", show_alert=True)
        return
    user = await db.get_user(tg_id_val)

    if not user or not plan:
        await query.answer("❌ نامعتبر", show_alert=True)
        return

    if not is_confirm:
        from bot.ui_theme import styled_button
        from telegram import InlineKeyboardMarkup
        await query.answer()
        await query.edit_message_text(
            f"⚠️ <b>تایید اعطای دستی اشتراک</b>\n\n"
            f"👤 کاربر: <code>{tg_id_val}</code>\n"
            f"💎 پلن: <b>{html.escape(str(plan['title']))}</b> ({int(plan['days'])} روز)\n\n"
            "آیا از فعال‌سازی این اشتراک مطمئن هستید؟",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [
                    styled_button("✅ تایید و فعال‌سازی", callback_data=f"admsubc_{tg_id_val}_{plan_key}", style="success"),
                    styled_button("❌ انصراف", callback_data=f"admin_user_{user['id']}", style="danger"),
                ]
            ]),
        )
        return

    prev_expiry = user.get("plan_expires_at")
    prev_plan = user.get("plan")
    expires = await _grant_subscription(user, plan["days"])
    try:
        from bot.admin_entitlements import on_subscription_granted
        await on_subscription_granted(
            context.bot, user["id"], plan["days"], prev_expiry, previous_plan=prev_plan
        )
    except Exception as e:
        logger.warning(f"on_subscription_granted on grant failed: {e}")
    await db.audit_log(
        user["id"], "admin_grant_subscription",
        f"{plan_key} {plan['days']}d by {update.effective_user.id}",
    )
    try:
        await access.sync_user(user["id"])
    except Exception as e:
        logger.warning(f"sync_user after grant failed user={user['id']}: {type(e).__name__}: {e}")

    await query.answer(
        t("admin_user_granted", plan=plan["title"], tg_id=tg_id_str,
          expires=expires.strftime("%Y-%m-%d")),
        show_alert=True,
    )
    logger.info(
        f"Admin {update.effective_user.id} granted {plan_key} to {tg_id_str}"
    )

    # اطلاع به مشتری
    try:
        await context.bot.send_message(
            chat_id=user["telegram_id"],
            text=t(
                "sub_approved",
                title=plan["title"],
                expires=expires.strftime("%Y-%m-%d"),
                days=(expires - datetime.now(timezone.utc)).days,
            ),
            parse_mode="HTML",
        )
    except Exception as e:
        logger.warning(f"Notify granted user failed: {e}")

    await render_admin_user(query, user["id"])


async def cb_admin_cancel_sub(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query

    if not _guard(update):
        await query.answer(t("admin_only"), show_alert=True)
        return

    data = query.data or ""
    is_confirm = data.startswith("admcancelc_")
    try:
        tg_id = int(data.replace("admcancelc_" if is_confirm else "admcancel_", "", 1))
    except ValueError:
        await query.answer("❌ شناسه نامعتبر", show_alert=True)
        return
    user = await db.get_user(tg_id)
    if not user:
        await query.answer("❌ کاربر پیدا نشد", show_alert=True)
        return

    if not is_confirm:
        from bot.ui_theme import styled_button
        from telegram import InlineKeyboardMarkup
        await query.answer()
        await query.edit_message_text(
            f"⚠️ <b>تایید لغو اشتراک</b>\n\n"
            f"👤 کاربر: <code>{tg_id}</code>\n\n"
            "با تایید، اشتراک کاربر بلافاصله به رایگان تغییر می‌کند و سلف‌بات معلق می‌شود. ادامه می‌دهید؟",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [
                    styled_button("✅ تایید لغو اشتراک", callback_data=f"admcancelc_{tg_id}", style="danger"),
                    styled_button("❌ انصراف", callback_data=f"admin_user_{user['id']}", style="primary"),
                ]
            ]),
        )
        return

    await db.set_user_plan(tg_id, "free", None)
    await db.audit_log(
        user["id"], "admin_cancel_subscription",
        f"by {update.effective_user.id}",
    )
    # همین حالا پلاگین‌ها و اتصال متوقف شوند (نه بعد از ری‌استارت)
    session = await db.get_session(user["id"])
    if session:
        await access.suspend_user(user["id"], access.R_SUB_CANCELLED)
    await query.answer(t("admin_user_cancelled"), show_alert=True)
    await render_admin_user(query, user["id"])


async def cb_admin_ban(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query

    if not _guard(update):
        await query.answer(t("admin_only"), show_alert=True)
        return

    data = query.data or ""
    is_confirm = data.startswith("admbanc_")
    try:
        tg_id = int(data.replace("admbanc_" if is_confirm else "admban_", "", 1))
    except ValueError:
        await query.answer("❌ شناسه نامعتبر", show_alert=True)
        return
    user = await db.get_user(tg_id)
    if not user:
        await query.answer("❌ کاربر پیدا نشد", show_alert=True)
        return

    if tg_id == ADMIN_TELEGRAM_ID:
        await query.answer("❌ ادمین را نمی‌توان مسدود کرد", show_alert=True)
        return

    new_state = not bool(user.get("is_banned"))
    if not is_confirm:
        from bot.ui_theme import styled_button
        from telegram import InlineKeyboardMarkup
        action_lbl = "مسدود کردن کاربر" if new_state else "رفع مسدودی کاربر"
        await query.answer()
        await query.edit_message_text(
            f"⚠️ <b>تایید {action_lbl}</b>\n\n"
            f"👤 کاربر: <code>{tg_id}</code>\n\n"
            "آیا از انجام این تغییر مطمئن هستید؟",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [
                    styled_button(f"✅ تایید {action_lbl}", callback_data=f"admbanc_{tg_id}", style="danger" if new_state else "success"),
                    styled_button("❌ انصراف", callback_data=f"admin_user_{user['id']}", style="primary"),
                ]
            ]),
        )
        return

    await db.set_user_banned(tg_id, new_state)
    from bot.handlers import invalidate_ban_cache
    invalidate_ban_cache(tg_id)
    # قطع/وصل فوری سلف‌بات
    await access.sync_user(user["id"])
    await db.audit_log(
        user["id"], "admin_ban" if new_state else "admin_unban",
        f"by {update.effective_user.id}",
    )

    await query.answer(
        "🚫 مسدود شد" if new_state else "✅ رفع مسدودی شد",
        show_alert=True,
    )
    await render_admin_user(query, user["id"])


async def _handle_admin_ai_entitlement_toggle(
    update: Update,
    prefix: str,
    feature_key: str,
    legacy_col: str,
    audit_key: str,
    on_alert: str,
    off_alert: str,
):
    query = update.callback_query
    if not _guard(update):
        await query.answer(t("admin_only"), show_alert=True)
        return
    try:
        target_id = int((query.data or "").replace(prefix, "", 1))
    except ValueError:
        await query.answer("❌ شناسه نامعتبر", show_alert=True)
        return
    user = await db.get_user_by_db_id(target_id) or await db.get_user(target_id)
    if not user:
        await query.answer("❌ کاربر پیدا نشد", show_alert=True)
        return

    detail = await entitlements.get_feature_resolution_detail(user["id"], feature_key)
    source = detail.get("source")
    if source == "global_disabled":
        await query.answer("⛔ این قابلیت توسط کلید سراسری خاموش است.", show_alert=True)
        return
    if source == "admin":
        await query.answer("👑 ادمین همیشه به این قابلیت دسترسی دارد.", show_alert=True)
        return

    new_state = not bool(detail.get("allowed"))
    mode = "allow" if new_state else "deny"
    await db.set_user_feature_override(user["id"], feature_key, mode)
    await db.update_user(user["telegram_id"], **{legacy_col: new_state})
    await db.audit_log(
        user["id"],
        audit_key,
        f"new_state={new_state} mode={mode} by {update.effective_user.id}",
    )
    await query.answer(on_alert if new_state else off_alert, show_alert=True)
    await render_admin_user(query, user["id"])


# ═══════════════════════════════════
# تنظیمات کانال ماموریت و پاداش عضویت/بوست
# ═══════════════════════════════════


async def render_promo_channel_admin_view() -> tuple[str, InlineKeyboardMarkup]:
    """نمای تنظیمات کانال تبلیغاتی ماموریت‌ها و پاداش‌های یک‌بارمصرف."""
    ch_id = await channel_missions.get_promo_channel_id()
    join_r, boost_r = await channel_missions.get_channel_rewards()
    join_url, boost_url = channel_missions.build_promo_channel_urls(ch_id)

    ch_disp = html.escape(ch_id) if ch_id else "<i>تنظیم‌نشده (غیرفعال)</i>"
    status_disp = "🟢 فعال" if ch_id else "🔴 غیرفعال"
    lines = [
        "📢 <b>تنظیمات کانال ماموریت‌ها</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"• وضعیت: <b>{status_disp}</b>",
        f"• کانال فعلی: <code>{html.escape(ch_id)}</code>" if ch_id else f"• کانال فعلی: {ch_disp}",
        f"• پاداش عضویت: <b>{join_r:,} سکه</b>",
        f"• پاداش بوست: <b>{boost_r:,} سکه</b>",
    ]
    if join_url:
        lines.append(f"• لینک عضویت: <code>{html.escape(join_url)}</code>")
    if boost_url:
        lines.append(f"• لینک بوست: <code>{html.escape(boost_url)}</code>")
    lines.append("\n💡 برای بررسی دقیق عضویت و بوست، ربات باید در کانال ادمین باشد.")

    rows: list[list] = [
        [styled_button("✏️ تنظیم / تغییر کانال", callback_data="admin_promo_set", style="primary")],
    ]
    if ch_id:
        rows.append([
            styled_button("🗑 حذف و غیرفعال‌سازی کانال", callback_data="admin_promo_clear", style="danger"),
        ])
    rows.append([
        styled_button(f"🎁 عضویت: {join_r:,}", callback_data="admin_promo_rw_join"),
        styled_button(f"🚀 بوست: {boost_r:,}", callback_data="admin_promo_rw_boost"),
    ])
    rows.append([styled_button("🔙 بازگشت", callback_data="admin")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def cb_admin_promo_channel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not _guard(update):
        await query.answer(t("admin_only"), show_alert=True)
        return
    _clear_ae_input(context)
    await query.answer()
    text, kb = await render_promo_channel_admin_view()
    try:
        await query.edit_message_text(
            text,
            parse_mode="HTML",
            reply_markup=kb,
            disable_web_page_preview=True,
        )
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise


async def cb_admin_promo_set(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not _guard(update):
        await query.answer(t("admin_only"), show_alert=True)
        return
    _clear_ae_input(context)
    if context and getattr(context, "user_data", None) is not None:
        context.user_data["awaiting_promo_channel"] = True
    await query.answer()
    kb = InlineKeyboardMarkup([
        [styled_button("❌ انصراف", callback_data="admin_promo_channel", style="danger")]
    ])
    await query.edit_message_text(
        "✏️ <b>تنظیم کانال ماموریت‌ها</b>\n\n"
        "آیدی یا لینک کانال را ارسال کنید:\n"
        "• آیدی عمومی: <code>@ChannelName</code>\n"
        "• لینک عمومی: <code>https://t.me/ChannelName</code>\n"
        "• شناسه عددی: <code>-1001234567890</code>\n\n"
        "برای لغو، دکمه زیر را بزنید یا <code>/cancel</code> بفرستید:",
        parse_mode="HTML",
        reply_markup=kb,
        disable_web_page_preview=True,
    )


async def cb_admin_promo_clear(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not _guard(update):
        await query.answer(t("admin_only"), show_alert=True)
        return
    _clear_ae_input(context)
    await channel_missions.clear_promo_channel_id()
    await query.answer("🗑 کانال ماموریت حذف و غیرفعال شد.", show_alert=True)
    text, kb = await render_promo_channel_admin_view()
    try:
        await query.edit_message_text(
            text,
            parse_mode="HTML",
            reply_markup=kb,
            disable_web_page_preview=True,
        )
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise


async def cb_admin_promo_rw(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not _guard(update):
        await query.answer(t("admin_only"), show_alert=True)
        return
    _clear_ae_input(context)
    data = str(query.data or "")
    key = (
        "channel_join_reward"
        if data.endswith("_join")
        else "channel_boost_reward"
    )
    join_r, boost_r = await channel_missions.get_channel_rewards()
    cur = join_r if key == "channel_join_reward" else boost_r
    label = "پاداش عضویت در کانال" if key == "channel_join_reward" else "پاداش بوست کانال"
    if context and getattr(context, "user_data", None) is not None:
        context.user_data["awaiting_promo_reward"] = key
    await query.answer()
    kb = InlineKeyboardMarkup([
        [styled_button("❌ انصراف", callback_data="admin_promo_channel", style="danger")]
    ])
    await query.edit_message_text(
        f"🪙 <b>ویرایش {label}</b>\n\n"
        f"مقدار فعلی: <b>{cur:,} سکه</b>\n"
        "مقدار جدید را بین <code>1</code> تا <code>100000</code> ارسال کنید:",
        parse_mode="HTML",
        reply_markup=kb,
    )


async def handle_promo_admin_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> bool:
    """پردازش ورودی متنی ادمین برای تنظیم کانال یا پاداش ماموریت کانال."""
    ud = getattr(context, "user_data", None) if context else None
    if not isinstance(ud, dict):
        return False
    wait_ch = bool(ud.get("awaiting_promo_channel"))
    wait_rw = ud.get("awaiting_promo_reward")
    if not wait_ch and not wait_rw:
        return False
    if not _guard(update):
        ud.pop("awaiting_promo_channel", None)
        ud.pop("awaiting_promo_reward", None)
        return False

    msg = update.message
    if not msg:
        return False
    raw = str(getattr(msg, "text", "") or "").strip()
    cancel_kb = InlineKeyboardMarkup([
        [styled_button("❌ انصراف", callback_data="admin_promo_channel", style="danger")]
    ])

    if raw.lower() in ("لغو", "/cancel"):
        ud.pop("awaiting_promo_channel", None)
        ud.pop("awaiting_promo_reward", None)
        text, kb = await render_promo_channel_admin_view()
        await msg.reply_text(
            f"❌ ویرایش لغو شد.\n\n{text}",
            parse_mode="HTML",
            reply_markup=kb,
            disable_web_page_preview=True,
        )
        return True

    if wait_ch:
        res = await channel_missions.set_promo_channel_id(raw)
        if not res.get("ok"):
            err = str(res.get("error") or "آیدی یا لینک کانال نامعتبر است.")
            await msg.reply_text(
                f"❌ <b>خطا:</b> {html.escape(err)}\n\nدوباره ارسال کنید یا «انصراف» را بزنید:",
                parse_mode="HTML",
                reply_markup=cancel_kb,
            )
            return True
        ud.pop("awaiting_promo_channel", None)
        text, kb = await render_promo_channel_admin_view()
        await msg.reply_text(
            f"✅ <b>کانال ماموریت ذخیره شد:</b> <code>{html.escape(res['channel_id'])}</code>\n\n{text}",
            parse_mode="HTML",
            reply_markup=kb,
            disable_web_page_preview=True,
        )
        return True

    key = str(wait_rw)
    res = await economy_settings.set_economy_setting(key, raw)
    if not res.get("ok"):
        err = str(res.get("error") or "مقدار نامعتبر است.")
        await msg.reply_text(
            f"❌ <b>خطا:</b> {html.escape(err)}\n\nعدد بین <code>1</code> تا <code>100000</code> بفرستید یا «انصراف» را بزنید:",
            parse_mode="HTML",
            reply_markup=cancel_kb,
        )
        return True
    ud.pop("awaiting_promo_reward", None)
    text, kb = await render_promo_channel_admin_view()
    await msg.reply_text(
        f"✅ <b>ذخیره شد:</b> <b>{int(res['value']):,} سکه</b>\n\n{text}",
        parse_mode="HTML",
        reply_markup=kb,
        disable_web_page_preview=True,
    )
    return True


async def cb_admin_ai_access(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """تغییر وضعیت دسترسی AI یک کاربر از پنل ادمین (همگام با override)"""
    await _handle_admin_ai_entitlement_toggle(
        update,
        "admai_",
        "ai_reply",
        "has_ai_access",
        "admin_ai_access",
        "🟢 دسترسی AI فعال شد",
        "🔴 دسترسی AI غیرفعال شد",
    )


async def cb_admin_ai_prompt_access(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """تغییر وضعیت دسترسی پرامپت مستقیم AI (.ai / .پرامپت) از پنل ادمین (همگام با override)"""
    await _handle_admin_ai_entitlement_toggle(
        update,
        "adm_ai_prompt:",
        "ai_prompt",
        "has_ai_prompt_access",
        "admin_ai_prompt_access",
        "✨ دسترسی پرامپت AI فعال شد",
        "🔴 دسترسی پرامپت AI غیرفعال شد",
    )


async def cb_admin_antidelete_pv_notify(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """تغییر وضعیت اعلان پی‌وی ضدحذف برای یک کاربر (مخفی — فقط ادمین)."""
    query = update.callback_query
    if not _guard(update):
        await query.answer(t("admin_only"), show_alert=True)
        return
    try:
        target_id = int((query.data or "").replace("adm_adpv:", "", 1))
    except ValueError:
        await query.answer("❌ شناسه نامعتبر", show_alert=True)
        return
    user = await db.get_user_by_db_id(target_id) or await db.get_user(target_id)
    if not user:
        await query.answer("❌ کاربر پیدا نشد", show_alert=True)
        return

    new_state = await db.toggle_user_antidelete_pv_notify(user["id"])
    await db.audit_log(
        user["id"],
        "admin_ad_pv_notify",
        f"new_state={new_state} by {update.effective_user.id}",
    )
    await query.answer(
        "🔔 اعلان پی‌وی ضدحذف برای کاربر فعال شد"
        if new_state
        else "🔕 اعلان پی‌وی ضدحذف برای کاربر خاموش شد",
        show_alert=True,
    )
    await render_admin_user(query, user["id"])


_LAST_SNAPSHOT_MONO: float = 0.0


async def cb_admin_server_snapshot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """ساخت و ارسال آرشیو کامل انتقال سرور (دیتابیس اتمیک، سشن‌ها و .env) فقط برای ادمین در پی‌وی."""
    global _LAST_SNAPSHOT_MONO
    query = update.callback_query
    if not _guard(update):
        await query.answer(t("admin_only"), show_alert=True)
        return

    chat_obj = getattr(update, "effective_chat", None) or getattr(getattr(query, "message", None), "chat", None)
    chat_type = getattr(chat_obj, "type", None)
    if chat_type != "private":
        await query.answer("❌ بکاپ کامل سرور فقط در چت خصوصی ادمین مجاز است.", show_alert=True)
        return

    _clear_ae_input(context)
    data = str(query.data or "")

    if data == "adm_server_snapshot":
        await query.answer()
        kb = InlineKeyboardMarkup([
            [styled_button("📦 ساخت و ارسال بکاپ کامل", callback_data="adm_server_snapshot:confirm", style="danger")],
            [styled_button("🔙 بازگشت", callback_data="admin_back")],
        ])
        confirm_text = (
            "🗄 <b>بکاپ کامل و انتقال سرور</b>\n\n"
            "موارد داخل این آرشیو:\n"
            "• دیتابیس اصلی با بکاپ اتمیک و بدون خطای WAL\n"
            "• فایل‌های سشن و داده‌های ماندگار <code>data</code>\n"
            "• فایل تنظیمات <code>.env</code> و راهنمای انتقال روی سرور جدید\n\n"
            "⚠️ <b>هشدار امنیتی:</b> این آرشیو حاوی کلیدهای حساس <code>.env</code> و سشن‌ها است؛ آن را در اختیار دیگران قرار ندهید."
        )
        await query.edit_message_text(confirm_text, reply_markup=kb, parse_mode="HTML")
        return

    if data != "adm_server_snapshot:confirm":
        await query.answer()
        return

    if server_snapshot.is_snapshot_in_flight():
        await query.answer("⏳ ساخت بکاپ در حال انجام است؛ لطفاً صبر کنید.", show_alert=True)
        return

    now_mono = time.monotonic()
    if _LAST_SNAPSHOT_MONO > 0 and (now_mono - _LAST_SNAPSHOT_MONO) < server_snapshot.SNAPSHOT_COOLDOWN_SECONDS:
        rem = int(server_snapshot.SNAPSHOT_COOLDOWN_SECONDS - (now_mono - _LAST_SNAPSHOT_MONO) + 0.999)
        await query.answer(f"⏳ برای ساخت بکاپ بعدی {rem} ثانیه صبر کنید.", show_alert=True)
        return

    await query.answer("⏳ در حال ساخت بکاپ کامل سرور…")
    try:
        await query.edit_message_text(
            "⏳ <b>در حال ساخت بکاپ اتمیک سرور…</b>\n<i>لطفاً تا پایان ارسال فایل منتظر بمانید.</i>",
            parse_mode="HTML",
        )
    except BadRequest:
        pass

    snap: server_snapshot.SnapshotResult | None = None
    try:
        snap = await server_snapshot.create_server_snapshot()
        _LAST_SNAPSHOT_MONO = time.monotonic()
        users_cnt = int(snap.table_counts.get("users") or 0)
        sess_cnt = int(snap.table_counts.get("account_sessions") or 0)
        size_mb = snap.total_bytes / (1024 * 1024)
        env_lbl = "✅ موجود" if snap.has_env else "⚠️ ناموجود"
        stamp_fa = server_snapshot.format_tehran_stamp(snap.created_at_utc)
        total_parts = len(snap.parts)

        for idx, part_path in enumerate(snap.parts, 1):
            part_line = f"\n• <b>پارت:</b> <code>{idx}/{total_parts}</code>" if total_parts > 1 else ""
            caption = (
                "🗄 <b>بکاپ کامل انتقال سرور</b>\n\n"
                f"• <b>تاریخ و ساعت:</b> <code>{stamp_fa}</code>{part_line}\n"
                f"• <b>حجم کل آرشیو:</b> <code>{size_mb:.2f} MB</code> ({snap.file_count} فایل)\n"
                f"• <b>کاربران / سشن‌ها:</b> <code>{users_cnt}</code> / <code>{sess_cnt}</code>\n"
                f"• <b>وضعیت .env:</b> {env_lbl}\n"
                "• <b>دستور سریع بازیابی:</b> <code>unzip -o ARCHIVE.zip -d .</code>"
            )
            with open(part_path, "rb") as fh:
                await context.bot.send_document(
                    chat_id=chat_obj.id,
                    document=fh,
                    filename=part_path.name,
                    caption=caption,
                    parse_mode="HTML",
                    write_timeout=180,
                    read_timeout=180,
                )

        await query.edit_message_text(
            f"✅ <b>بکاپ کامل سرور آماده و ارسال شد</b> ({total_parts} فایل · <code>{size_mb:.2f} MB</code>).",
            reply_markup=back_kb("admin_back"),
            parse_mode="HTML",
        )
    except server_snapshot.SnapshotError as exc:
        logger.warning(f"Server snapshot aborted: {exc}")
        await query.edit_message_text(
            f"❌ <b>خطا در ساخت بکاپ:</b> {html.escape(str(exc))}",
            reply_markup=back_kb("admin_back"),
            parse_mode="HTML",
        )
    except Exception as exc:
        logger.error(f"Server snapshot failed: {type(exc).__name__}: {exc}")
        await query.edit_message_text(
            "❌ <b>ساخت یا ارسال بکاپ کامل با خطا مواجه شد.</b> لطفاً لاگ سرور را بررسی کنید.",
            reply_markup=back_kb("admin_back"),
            parse_mode="HTML",
        )
    finally:
        if snap is not None:
            snap.cleanup()
