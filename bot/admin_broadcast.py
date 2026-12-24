"""
ارسال پیام همگانی امن و کنترل‌شده توسط ادمین (Phase 4):
  • دسته‌بندی مخاطبان (همه / اشتراک فعال / سلف‌بات متصل / بر اساس سطح وفاداری)
  • دریافت تک‌پیام متنی یا رسانه‌ای با حفظ قالب‌بندی (copy_message) و رد آلبوم
  • پیش‌نمایش دقیق قبل از ارسال + تأیید اجباری
  • ارسال صف‌بندی‌شده در پس‌زمینه با مدیریت FloodWait، توقف فوری و پیشرفت زنده
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import html
import logging
import time

from telegram import InlineKeyboardMarkup, Update
from telegram.error import BadRequest, Forbidden, RetryAfter
from telegram.ext import ApplicationHandlerStop, ContextTypes

from bot.subscription import is_admin
from bot.texts import t
from bot.ui_theme import styled_button
from core.error_messages import safe_user_error_text
from database import db

logger = logging.getLogger("bot.admin_broadcast")

DEFAULT_SEND_DELAY = 0.05
_PROGRESS_EVERY_COUNT = 15
_PROGRESS_EVERY_SECS = 3.0
_MAX_RETRY_AFTER = 60.0

_AUDIENCE_LABELS: dict[str, str] = {
    "all": "👥 همه کاربران",
    "active_sub": "💎 اشتراک‌های فعال",
    "connected": "📱 سلف‌بات‌های متصل",
}


@dataclass
class _BroadcastJob:
    admin_tg_id: int
    admin_chat_id: int
    progress_msg_id: int
    source_chat_id: int
    source_message_id: int
    audience_label: str
    recipient_ids: list[int]
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    started_at: float = field(default_factory=time.monotonic)
    sent: int = 0
    blocked: int = 0
    failed: int = 0
    processed: int = 0
    source_deleted: bool = False
    task: asyncio.Task | None = None
    bot: object | None = None


_broadcast_lock = asyncio.Lock()
_active_job: _BroadcastJob | None = None


def _is_admin_update(update: Update) -> bool:
    user = update.effective_user
    return bool(user and is_admin(user.id))


def _clear_other_inputs(context: ContextTypes.DEFAULT_TYPE | None) -> None:
    if context and getattr(context, "user_data", None) is not None:
        context.user_data.pop("ae_input", None)


async def _interruptible_sleep(cancel_event: asyncio.Event, delay: float) -> bool:
    """Sleep up to `delay` seconds, waking immediately when `cancel_event` is set."""
    if delay <= 0:
        return cancel_event.is_set()
    try:
        await asyncio.wait_for(cancel_event.wait(), timeout=delay)
        return True
    except asyncio.TimeoutError:
        return cancel_event.is_set()


def _progress_bar(done: int, total: int, width: int = 10) -> str:
    if total <= 0:
        return "░" * width
    pct = max(0, min(100, round(done * 100 / total)))
    filled = round(pct * width / 100)
    return ("█" * filled) + ("░" * (width - filled))


def _is_copyable_message(msg) -> bool:
    """Only allow standard content/media messages that Bot API `copy_message` can copy."""
    return bool(
        getattr(msg, "text", None)
        or getattr(msg, "caption", None)
        or getattr(msg, "photo", None)
        or getattr(msg, "video", None)
        or getattr(msg, "document", None)
        or getattr(msg, "voice", None)
        or getattr(msg, "audio", None)
        or getattr(msg, "animation", None)
        or getattr(msg, "sticker", None)
        or getattr(msg, "video_note", None)
        or getattr(msg, "poll", None)
        or getattr(msg, "dice", None)
        or getattr(msg, "location", None)
        or getattr(msg, "venue", None)
        or getattr(msg, "contact", None)
    )


async def _safe_edit_query(query, text: str, reply_markup: InlineKeyboardMarkup) -> None:
    try:
        await query.edit_message_text(
            text,
            parse_mode="HTML",
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            logger.debug(f"bc query edit skipped: {exc}")


async def _safe_edit_bot_msg(
    bot, chat_id: int, message_id: int, text: str, reply_markup: InlineKeyboardMarkup
) -> None:
    try:
        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=message_id,
            text=text,
            parse_mode="HTML",
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            logger.debug(f"bc bot edit skipped: {exc}")
    except Exception as exc:
        logger.debug(f"bc bot edit failed: {type(exc).__name__}: {exc}")


# ═══════════════════════════════════
# Keyboards (all callback_data <= 64 bytes)
# ═══════════════════════════════════


def _home_kb(counts: dict[str, int]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [styled_button(
            f"👥 همه کاربران ({counts.get('all', 0):,})",
            callback_data="bc:aud:all",
            style="primary",
        )],
        [styled_button(
            f"💎 اشتراک‌های فعال ({counts.get('active_sub', 0):,})",
            callback_data="bc:aud:active_sub",
        )],
        [styled_button(
            f"📱 سلف‌بات‌های متصل ({counts.get('connected', 0):,})",
            callback_data="bc:aud:connected",
        )],
        [styled_button(
            "🏅 بر اساس سطح وفاداری",
            callback_data="bc:aud:tiers",
        )],
        [styled_button("🔙 بازگشت به پنل ادمین", callback_data="admin")],
    ])


def _tiers_kb(tier_counts: list[tuple[str, str, int]]) -> InlineKeyboardMarkup:
    rows = [
        [styled_button(
            f"🏅 {title_fa} ({cnt:,})",
            callback_data=f"bc:tier:{slug}",
        )]
        for slug, title_fa, cnt in tier_counts
    ]
    rows.append([styled_button("🔙 بازگشت", callback_data="bc:home")])
    return InlineKeyboardMarkup(rows)


def _compose_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [styled_button("❌ انصراف", callback_data="bc:cancel_draft", style="danger")],
    ])


def _confirm_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            styled_button("✅ تایید و شروع ارسال", callback_data="bc:confirm", style="success"),
            styled_button("❌ انصراف", callback_data="bc:cancel_draft", style="danger"),
        ],
    ])


def _running_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            styled_button("🔄 بروزرسانی وضعیت", callback_data="bc:status", style="primary"),
            styled_button("🛑 توقف ارسال", callback_data="bc:cancel_run", style="danger"),
        ],
        [styled_button("🔙 بازگشت به پنل ادمین", callback_data="admin")],
    ])


def _finished_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [styled_button("📢 ارسال جدید", callback_data="bc:home", style="primary")],
        [styled_button("🔙 بازگشت به پنل ادمین", callback_data="admin")],
    ])


# ═══════════════════════════════════
# Formatting & Audience Counting
# ═══════════════════════════════════


async def _load_segment_counts(admin_tg_id: int) -> dict[str, int]:
    return {
        kind: await db.count_broadcast_recipients(kind, exclude_telegram_id=admin_tg_id)
        for kind in ("all", "active_sub", "connected")
    }


def _format_home_text(counts: dict[str, int]) -> str:
    return (
        "📢 <b>ارسال پیام همگانی</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "جامعه هدف ارسال را انتخاب کنید:\n\n"
        f"• 👥 همه کاربران (به‌جز مسدودها): <b>{counts.get('all', 0):,}</b>\n"
        f"• 💎 اشتراک‌های فعال: <b>{counts.get('active_sub', 0):,}</b>\n"
        f"• 📱 سلف‌بات‌های متصل: <b>{counts.get('connected', 0):,}</b>"
    )


def _format_progress_text(job: _BroadcastJob, *, finished: bool = False) -> str:
    total = len(job.recipient_ids)
    pct = round(job.processed * 100 / total) if total > 0 else 100
    bar = _progress_bar(job.processed, total)
    safe_label = html.escape(job.audience_label)

    if not finished:
        header = "📢 <b>ارسال همگانی در حال انجام...</b>"
    elif job.source_deleted:
        header = "⚠️ <b>ارسال متوقف شد (پیام مبدا حذف شده بود)</b>"
    elif job.cancel_event.is_set():
        header = "🛑 <b>ارسال همگانی متوقف شد</b>"
    else:
        header = "✅ <b>ارسال همگانی تکمیل شد</b>"

    lines = [
        header,
        f"🎯 مخاطبان: <b>{safe_label}</b>",
        f"📊 پیشرفت: <code>[{bar}]</code> <b>{pct}%</b> ({job.processed:,} / {total:,})",
        "",
        f"✅ ارسال موفق: <b>{job.sent:,}</b>",
        f"🚫 مسدود/غیرفعال: <b>{job.blocked:,}</b>",
        f"❌ خطا: <b>{job.failed:,}</b>",
    ]
    if finished:
        remaining = max(0, total - job.processed)
        if job.cancel_event.is_set() or job.source_deleted:
            lines.append(f"⏸ باقی‌مانده: <b>{remaining:,}</b>")
        elapsed = max(0.0, time.monotonic() - job.started_at)
        lines.append(f"⏱ مدت زمان: <b>{elapsed:.1f}</b> ثانیه")
    return "\n".join(lines)


async def _render_home_or_running(query, admin_tg_id: int) -> None:
    if _active_job is not None:
        await _safe_edit_query(
            query, _format_progress_text(_active_job, finished=False), _running_kb()
        )
        return
    counts = await _load_segment_counts(admin_tg_id)
    await _safe_edit_query(query, _format_home_text(counts), _home_kb(counts))


# ═══════════════════════════════════
# Background Worker
# ═══════════════════════════════════


async def _run_broadcast_worker(
    job: _BroadcastJob,
    *,
    send_delay: float | None = None,
) -> None:
    global _active_job
    delay = DEFAULT_SEND_DELAY if send_delay is None else float(send_delay)
    last_ui = time.monotonic()
    total = len(job.recipient_ids)

    try:
        for tid in job.recipient_ids:
            if job.cancel_event.is_set():
                break

            outcome = "failed"
            try:
                await job.bot.copy_message(
                    chat_id=tid,
                    from_chat_id=job.source_chat_id,
                    message_id=job.source_message_id,
                )
                outcome = "sent"
            except RetryAfter as exc:
                backoff = min(float(getattr(exc, "retry_after", 1.0)) + 0.5, _MAX_RETRY_AFTER)
                cancelled = await _interruptible_sleep(job.cancel_event, backoff)
                if cancelled:
                    break
                try:
                    await job.bot.copy_message(
                        chat_id=tid,
                        from_chat_id=job.source_chat_id,
                        message_id=job.source_message_id,
                    )
                    outcome = "sent"
                except Forbidden:
                    outcome = "blocked"
                except BadRequest as exc2:
                    low2 = str(exc2).lower()
                    if "message to copy not found" in low2 or "message not found" in low2:
                        job.source_deleted = True
                        break
                    outcome = "failed"
                except Exception as exc2:
                    logger.warning(f"bc retry failed for {tid}: {type(exc2).__name__}: {exc2}")
                    outcome = "failed"
            except Forbidden:
                outcome = "blocked"
            except BadRequest as exc:
                low = str(exc).lower()
                if "message to copy not found" in low or "message not found" in low:
                    job.source_deleted = True
                    break
                outcome = "failed"
            except Exception as exc:
                logger.warning(f"bc send failed for {tid}: {type(exc).__name__}: {exc}")
                outcome = "failed"

            if outcome == "sent":
                job.sent += 1
            elif outcome == "blocked":
                job.blocked += 1
            else:
                job.failed += 1
            job.processed += 1

            now_m = time.monotonic()
            if (
                not job.cancel_event.is_set()
                and job.processed < total
                and (
                    job.processed % _PROGRESS_EVERY_COUNT == 0
                    or (now_m - last_ui) >= _PROGRESS_EVERY_SECS
                )
            ):
                last_ui = now_m
                await _safe_edit_bot_msg(
                    job.bot,
                    job.admin_chat_id,
                    job.progress_msg_id,
                    _format_progress_text(job, finished=False),
                    _running_kb(),
                )

            if job.processed < total and not job.cancel_event.is_set():
                if await _interruptible_sleep(job.cancel_event, delay):
                    break
    finally:
        if _active_job is job:
            _active_job = None
        await _safe_edit_bot_msg(
            job.bot,
            job.admin_chat_id,
            job.progress_msg_id,
            _format_progress_text(job, finished=True),
            _finished_kb(),
        )


# ═══════════════════════════════════
# Callbacks (`^bc:`)
# ═══════════════════════════════════


async def cb_admin_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global _active_job
    query = update.callback_query
    if not query:
        return
    if not _is_admin_update(update):
        await query.answer(t("admin_only"), show_alert=True)
        return

    _clear_other_inputs(context)
    data = query.data or "bc:home"
    admin_id = update.effective_user.id

    if data in ("bc:home", "bc:cancel_draft"):
        if context and getattr(context, "user_data", None) is not None:
            context.user_data.pop("bc_draft", None)
        await query.answer()
        await _render_home_or_running(query, admin_id)
        return

    if data == "bc:status":
        if _active_job is None:
            await query.answer("📌 در حال حاضر ارسال فعالی وجود ندارد.", show_alert=True)
            await _render_home_or_running(query, admin_id)
            return
        await query.answer()
        await _safe_edit_query(
            query, _format_progress_text(_active_job, finished=False), _running_kb()
        )
        return

    if data == "bc:cancel_run":
        job = _active_job
        if job is None:
            await query.answer("📌 در حال حاضر ارسال فعالی وجود ندارد.", show_alert=True)
            await _render_home_or_running(query, admin_id)
            return
        job.cancel_event.set()
        await query.answer("🛑 در حال توقف ارسال...")
        return

    if data == "bc:aud:tiers":
        if context and getattr(context, "user_data", None) is not None:
            context.user_data.pop("bc_draft", None)
        if _active_job is not None:
            await query.answer("⏳ یک ارسال همگانی در حال انجام است.", show_alert=True)
            await _render_home_or_running(query, admin_id)
            return
        tiers = await db.list_tiers()
        tier_counts: list[tuple[str, str, int]] = []
        for tr in tiers:
            slug = str(tr["slug"])
            cnt = await db.count_broadcast_recipients(
                "tier", tier_slug=slug, exclude_telegram_id=admin_id
            )
            tier_counts.append((slug, str(tr.get("title_fa") or slug), cnt))
        await query.answer()
        await _safe_edit_query(
            query,
            "🏅 <b>انتخاب سطح وفاداری</b>\n\nسطح مورد نظر را برای ارسال پیام انتخاب کنید:",
            _tiers_kb(tier_counts),
        )
        return

    if data.startswith("bc:aud:") or data.startswith("bc:tier:"):
        if context and getattr(context, "user_data", None) is not None:
            context.user_data.pop("bc_draft", None)
        if _active_job is not None:
            await query.answer("⏳ یک ارسال همگانی در حال انجام است.", show_alert=True)
            await _render_home_or_running(query, admin_id)
            return

        if data.startswith("bc:tier:"):
            tier_slug = data[len("bc:tier:"):]
            tier_row = await db.get_tier(tier_slug)
            if tier_row is None:
                await query.answer("❌ سطح مورد نظر پیدا نشد.", show_alert=True)
                return
            audience_kind = "tier"
            audience_label = f"🏅 سطح {tier_row.get('title_fa') or tier_slug}"
        else:
            audience_kind = data[len("bc:aud:"):]
            if audience_kind not in _AUDIENCE_LABELS:
                await query.answer("❌ فیلتر نامعتبر است.", show_alert=True)
                return
            tier_slug = None
            audience_label = _AUDIENCE_LABELS[audience_kind]

        cnt = await db.count_broadcast_recipients(
            audience_kind, tier_slug=tier_slug, exclude_telegram_id=admin_id
        )
        if cnt == 0:
            await query.answer("⚠️ هیچ کاربری با این فیلتر پیدا نشد.", show_alert=True)
            return

        context.user_data["bc_draft"] = {
            "stage": "awaiting_content",
            "audience_kind": audience_kind,
            "tier_slug": tier_slug,
            "audience_label": audience_label,
        }
        await query.answer()
        await _safe_edit_query(
            query,
            f"✍️ <b>ارسال پیام برای:</b> {html.escape(audience_label)} (<b>{cnt:,}</b> نفر)\n\n"
            "لطفاً پیام مورد نظر خود را در این چت ارسال کنید "
            "(متن قالب‌بندی‌شده، عکس، ویدیو، ویس، فایل یا گیف — به صورت تک‌پیام).\n\n"
            "💡 پس از ارسال، پیش‌نمایش دقیق قبل از ارسال نهایی نمایش داده می‌شود.",
            _compose_kb(),
        )
        return

    if data == "bc:confirm":
        async with _broadcast_lock:
            if _active_job is not None:
                if context and getattr(context, "user_data", None) is not None:
                    context.user_data.pop("bc_draft", None)
                await query.answer("⏳ یک ارسال همگانی در حال انجام است.", show_alert=True)
                await _render_home_or_running(query, admin_id)
                return

            draft = (
                (context.user_data or {}).get("bc_draft")
                if context and getattr(context, "user_data", None) is not None
                else None
            )
            if (
                not isinstance(draft, dict)
                or draft.get("stage") != "awaiting_confirm"
                or not draft.get("source_chat_id")
                or not draft.get("source_message_id")
            ):
                if context and getattr(context, "user_data", None) is not None:
                    context.user_data.pop("bc_draft", None)
                await query.answer("⏳ پیش‌نویس منقضی یا نامعتبر است.", show_alert=True)
                await _render_home_or_running(query, admin_id)
                return

            recipient_ids = await db.list_broadcast_recipient_ids(
                draft["audience_kind"],
                tier_slug=draft.get("tier_slug"),
                exclude_telegram_id=admin_id,
            )
            context.user_data.pop("bc_draft", None)

            if not recipient_ids:
                await query.answer("⚠️ هیچ کاربری با این فیلتر پیدا نشد.", show_alert=True)
                await _render_home_or_running(query, admin_id)
                return

            job = _BroadcastJob(
                admin_tg_id=admin_id,
                admin_chat_id=query.message.chat_id,
                progress_msg_id=query.message.message_id,
                source_chat_id=int(draft["source_chat_id"]),
                source_message_id=int(draft["source_message_id"]),
                audience_label=str(draft.get("audience_label") or "مخاطبان"),
                recipient_ids=recipient_ids,
                bot=context.bot,
            )
            _active_job = job
            await query.answer("🚀 ارسال همگانی آغاز شد.")
            await _safe_edit_query(
                query, _format_progress_text(job, finished=False), _running_kb()
            )
            job.task = asyncio.create_task(_run_broadcast_worker(job))
        return

    await query.answer()


# ═══════════════════════════════════
# Message Capture (text + single media)
# ═══════════════════════════════════


async def handle_bc_message_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    دریافت پیام ادمین در مرحله‌ی awaiting_content؛
    برای سایر کاربران و ادمین‌های عادی بدون هیچ تداخلی رد می‌شود.
    """
    msg = update.effective_message
    if not msg or not _is_admin_update(update):
        return

    user_data = getattr(context, "user_data", None) if context else None
    draft = user_data.get("bc_draft") if user_data else None
    if not isinstance(draft, dict):
        return

    stage = draft.get("stage")
    if stage == "processing":
        raise ApplicationHandlerStop
    if stage != "awaiting_content":
        return

    if getattr(msg, "media_group_id", None) is not None:
        await msg.reply_text(
            "⚠️ ارسال آلبوم چندتایی پشتیبانی نمی‌شود؛ لطفاً یک پیام تکی (متن، عکس، ویدیو، ویس یا فایل) ارسال کنید."
        )
        raise ApplicationHandlerStop

    if not _is_copyable_message(msg):
        await msg.reply_text(
            "⚠️ این نوع پیام قابل ارسال همگانی نیست؛ لطفاً متن یا یک رسانه تکی بفرستید."
        )
        raise ApplicationHandlerStop

    # قفل سنکرون قبل از اولین await برای جلوگیری از پیش‌نمایش تکراری
    draft["stage"] = "processing"
    admin_id = update.effective_user.id

    try:
        cnt = await db.count_broadcast_recipients(
            draft["audience_kind"],
            tier_slug=draft.get("tier_slug"),
            exclude_telegram_id=admin_id,
        )
        if cnt == 0:
            user_data.pop("bc_draft", None)
            await msg.reply_text("⚠️ هیچ کاربری با این فیلتر پیدا نشد.")
            raise ApplicationHandlerStop

        try:
            await context.bot.copy_message(
                chat_id=msg.chat_id,
                from_chat_id=msg.chat_id,
                message_id=msg.message_id,
            )
        except BadRequest as exc:
            draft["stage"] = "awaiting_content"
            err_msg = html.escape(safe_user_error_text(exc, fallback="ساخت پیش‌نمایش پیام"))
            await msg.reply_text(
                f"❌ ساخت پیش‌نمایش ناموفق بود: {err_msg}",
                parse_mode="HTML",
            )
            raise ApplicationHandlerStop

        draft["source_chat_id"] = msg.chat_id
        draft["source_message_id"] = msg.message_id
        draft["stage"] = "awaiting_confirm"

        safe_label = html.escape(str(draft.get("audience_label") or "مخاطبان"))
        await context.bot.send_message(
            chat_id=msg.chat_id,
            text=(
                f"👥 <b>مخاطبان هدف:</b> {safe_label} (<b>{cnt:,}</b> نفر)\n\n"
                "⚠️ پیام بالا دقیقاً به همین شکل ارسال خواهد شد."
            ),
            parse_mode="HTML",
            reply_markup=_confirm_kb(),
        )
    except ApplicationHandlerStop:
        raise
    except Exception as exc:
        logger.warning(f"bc preview error: {type(exc).__name__}: {exc}")
        if user_data and user_data.get("bc_draft") is draft:
            draft["stage"] = "awaiting_content"
        await msg.reply_text("❌ خطا در آماده‌سازی پیش‌نمایش؛ دوباره پیام را بفرستید.")
    raise ApplicationHandlerStop
