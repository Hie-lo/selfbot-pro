"""
راهنمای دکمه‌ای (دکمه‌های شیشه‌ای)

چرا از طریق ربات؟
  اکانت کاربر (Telethon) نمی‌تواند دکمه‌ی inline بفرستد و CallbackQuery هم
  فقط به ربات‌ها می‌رسد — پیاده‌سازی قبلی `.راهنما` به همین دلیل هیچ‌وقت
  دکمه نشان نمی‌داد. راه درست (مثل همه‌ی سلف‌بات‌های حرفه‌ای):

    `.راهنما` در هر چت
      → اکانت کاربر یک inline query به ربات کنترلی می‌زند (@bot help)
      → نتیجه را در همان چت ارسال می‌کند (پیام «via bot» با دکمه)
      → کلیک دکمه‌ها به همین ربات می‌رسد و پیام inline ویرایش می‌شود

  پیش‌نیاز: inline mode ربات در @BotFather روشن باشد (/setinline).
  اگر نباشد، `.راهنما` به نسخه‌ی متنی برمی‌گردد.

callback_data:  hlp:<section>:<owner_tg_id>
  owner = آیدی عددی کسی که راهنما را باز کرده؛ بقیه اجازه‌ی کلیک ندارند.
  owner = 0 → داخل چت خصوصی ربات (فقط خود کاربر آن را می‌بیند)
"""

from collections.abc import Set as AbstractSet
import logging

from telegram import (
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputTextMessageContent,
    LinkPreviewOptions,
    Update,
)
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from bot import help_content as H
from bot.ui_theme import styled_button
from config import ADMIN_TELEGRAM_ID
from core import entitlements, runtime
from database import db

logger = logging.getLogger("bot.help")

_NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
CLOSE_KEY = "x"


def _cb(key: str, owner: int) -> str:
    return f"hlp:{key}:{owner}"


async def _resolve_help_access_with_uid(
    tg_id: int,
) -> tuple[AbstractSet[str], bool, int | None]:
    """برگرداندن (دسترسی‌های موثر، ادمین بودن، users.id) به شکل fail-closed."""
    is_adm = bool(ADMIN_TELEGRAM_ID and tg_id == ADMIN_TELEGRAM_ID)
    db_uid = runtime.selfbot_accounts.get(tg_id)
    if db_uid is None:
        try:
            u = await db.get_user(tg_id)
            db_uid = u["id"] if u else None
        except Exception:
            db_uid = None
    elif not is_adm:
        try:
            u = await db.get_user_by_db_id(db_uid)
            if u and ADMIN_TELEGRAM_ID and u.get("telegram_id") == ADMIN_TELEGRAM_ID:
                is_adm = True
        except Exception:
            pass
    if db_uid is None:
        return frozenset(), is_adm, None
    try:
        allowed = await entitlements.get_effective_features(db_uid)
    except Exception:
        allowed = frozenset()
    return allowed, is_adm, int(db_uid)


async def _resolve_help_access(tg_id: int) -> tuple[AbstractSet[str], bool]:
    """برگرداندن (دسترسی‌های موثر، ادمین بودن) به شکل fail-closed."""
    allowed, is_adm, _ = await _resolve_help_access_with_uid(tg_id)
    return allowed, is_adm


def help_markup(
    key: str,
    owner: int = 0,
    *,
    allowed_features: AbstractSet[str] = frozenset(),
    is_admin: bool = False,
    db_user_id: int | None = None,
) -> InlineKeyboardMarkup:
    """ساخت کیبورد یک صفحه‌ی راهنما (فیلترشده بر اساس دسترسی کاربر)"""
    rows_keys, parent = H.layout_for_user(
        key, allowed_features, is_admin=is_admin
    )
    rows: list[list] = []

    if key == "clock" and "name_clock" in allowed_features:
        if db_user_id is not None:
            mode = "hi" if owner else "hp"
            rows.append([
                styled_button(
                    "⚙️ تنظیمات و پیش‌نمایش",
                    callback_data=f"nc:m:{mode}:{int(db_user_id)}",
                    style="primary",
                )
            ])
        elif not owner:
            rows.append([
                styled_button(
                    "⚙️ تنظیمات و پیش‌نمایش",
                    callback_data="nc:menu",
                    style="primary",
                )
            ])

    for row in rows_keys:
        rows.append([
            styled_button(H.section_title(k), callback_data=_cb(k, owner))
            for k in row
        ])

    nav = []
    if parent:
        if parent != "main":
            nav.append(styled_button("🔙 بازگشت", callback_data=_cb(parent, owner)))
        nav.append(styled_button("🏠 صفحه اصلی", callback_data=_cb("main", owner)))
    if owner:
        nav.append(styled_button("✖️ بستن", callback_data=_cb(CLOSE_KEY, owner), style="danger"))
    elif key == "main" or parent is None:
        nav.append(styled_button("🔙 منوی ربات", callback_data="back_main"))
    if nav:
        rows.append(nav)
    return InlineKeyboardMarkup(rows)


def _collapsed_markup(owner: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        styled_button("📖 باز کردن راهنما", callback_data=_cb("main", owner), style="primary"),
    ]])


async def _edit(query, text: str, markup: InlineKeyboardMarkup) -> None:
    try:
        await query.edit_message_text(
            text, parse_mode="HTML", reply_markup=markup,
            link_preview_options=_NO_PREVIEW,
        )
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            raise


# ═══════════════════════════════════
# دکمه «📖 راهنما» در منوی ربات
# ═══════════════════════════════════


async def cb_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    allowed, is_adm, db_uid = await _resolve_help_access_with_uid(update.effective_user.id)
    await _edit(
        query,
        H.MAIN_TEXT,
        help_markup("main", 0, allowed_features=allowed, is_admin=is_adm, db_user_id=db_uid),
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/help در چت ربات"""
    allowed, is_adm, db_uid = await _resolve_help_access_with_uid(update.effective_user.id)
    await update.message.reply_text(
        H.MAIN_TEXT,
        parse_mode="HTML",
        reply_markup=help_markup("main", 0, allowed_features=allowed, is_admin=is_adm, db_user_id=db_uid),
        link_preview_options=_NO_PREVIEW,
    )


async def cb_help_nav(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """پیمایش بین بخش‌ها — هم در چت ربات و هم روی پیام inline در هر چت"""
    query = update.callback_query
    try:
        _, key, owner_s = query.data.split(":", 2)
        owner = int(owner_s)
    except (ValueError, AttributeError):
        await query.answer()
        return

    if owner and query.from_user.id != owner:
        await query.answer(
            "🔒 این راهنما متعلق به کاربر دیگری است.\n"
            "برای خودت در هر چت بفرست: .راهنما",
            show_alert=True,
        )
        return

    if key == CLOSE_KEY:
        await query.answer()
        await _edit(query, "📖 راهنمای SelfBot Pro (بسته شد)", _collapsed_markup(owner))
        return

    target_tg = owner or query.from_user.id
    allowed, is_adm, db_uid = await _resolve_help_access_with_uid(target_tg)

    if key != "main" and (
        key not in H.SECTIONS or not H.is_section_visible(key, allowed, is_admin=is_adm)
    ):
        await query.answer("⛔ این بخش در دسترس نیست.", show_alert=True)
        await _edit(
            query,
            H.MAIN_TEXT,
            help_markup("main", owner, allowed_features=allowed, is_admin=is_adm, db_user_id=db_uid),
        )
        return

    await query.answer()
    await _edit(
        query,
        H.section_text_for_user(key, allowed, is_admin=is_adm),
        help_markup(key, owner, allowed_features=allowed, is_admin=is_adm, db_user_id=db_uid),
    )


# ═══════════════════════════════════
# Inline mode — پشتوانه‌ی `.راهنما` در همه‌ی چت‌ها
# ═══════════════════════════════════


async def _allowed_inline(tg_id: int) -> bool:
    """
    فقط اکانت‌های سلف‌بات متصل و کاربران ثبت‌شده‌ی ربات.
    (اکانتی که به سلف‌بات وصل شده ممکن است با اکانتی که با ربات چت
    می‌کند فرق داشته باشد؛ برای همین هر دو چک می‌شوند.)
    """
    if tg_id in runtime.selfbot_accounts:
        return True
    try:
        return bool(await db.get_user(tg_id))
    except Exception:
        return False


async def build_inline_help_article(tg_id: int, query_text: str = "") -> InlineQueryResultArticle | None:
    """ساخت آیتم راهنما برای منوی پاپ‌آپ inline (یا None برای کاربر غیرمجاز)."""
    if not await _allowed_inline(tg_id):
        return None
    allowed, is_adm, db_uid = await _resolve_help_access_with_uid(tg_id)
    parts = (query_text or "").split(maxsplit=1)
    key = "main"
    if len(parts) > 1 and (parts[0].lower() == "help"):
        key = H.resolve_section_for_user(parts[1], allowed, is_admin=is_adm) or "main"

    title = "📖 راهنمای SelfBot Pro" if key == "main" else f"📖 {H.section_title(key)}"
    return InlineQueryResultArticle(
        id=f"help-{key}",
        title=title,
        description="راهنمای کامل با دکمه‌های شیشه‌ای",
        input_message_content=InputTextMessageContent(
            H.section_text_for_user(key, allowed, is_admin=is_adm),
            parse_mode="HTML",
            link_preview_options=_NO_PREVIEW,
        ),
        reply_markup=help_markup(key, tg_id, allowed_features=allowed, is_admin=is_adm, db_user_id=db_uid),
    )


async def inline_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    iq = update.inline_query
    if not iq:
        return

    result = await build_inline_help_article(iq.from_user.id, iq.query or "")
    if result is None:
        await iq.answer([], cache_time=60, is_personal=True)
        return
    await iq.answer([result], cache_time=30, is_personal=True)
