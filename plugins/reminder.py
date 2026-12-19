"""
پلاگین یادآور هوشمند `.یادم بیار`، `.یادآورها` و `.حذف یادآور` (Phase 13):
  • لایه ۱: پارسر رجکس صفر-توکن فارسی/انگلیسی و تاریخ جلالی
  • لایه ۲: پارسر AI ایزوله‌شده و بدون تاریخچه (فقط برای مشترکین ویژه، در صورت عدم تطابق لایه ۱)
  • لایه ۳: تقویم شیشه‌ای جلالی inline با حفظ حریم خصوصی (fallback خودکار به پی‌وی ربات اصلی پس از ۴ ثانیه)
"""

from __future__ import annotations

import asyncio
import html
import logging

from telethon import events
from telethon.errors import MessageNotModifiedError

from bot import reminder_calendar
from core import runtime
from core.reminder_parser import (
    MAX_REMINDER_INPUT_CHARS,
    format_jalali_datetime,
    parse_reminder_ai,
    parse_reminder_regex,
)
from database import db
from plugins.base import BasePlugin

logger = logging.getLogger("plugin.reminder")

INLINE_CALENDAR_TIMEOUT_SECONDS = 4.0


async def _safe_edit(event, text: str, *, parse_mode: str = "html") -> None:
    try:
        await event.edit(text, parse_mode=parse_mode)
    except MessageNotModifiedError:
        pass
    except Exception:
        try:
            await event.respond(text, parse_mode=parse_mode)
        except Exception:
            pass


def _usage_guide(is_sub: bool) -> str:
    limit = db.REMINDER_SUB_LIMIT if is_sub else db.REMINDER_FREE_LIMIT
    days = db.REMINDER_SUB_HORIZON_DAYS if is_sub else db.REMINDER_FREE_HORIZON_DAYS
    pre_txt = "\n⏳ برای یادآورهای ۴ ساعت به بالا، <b>۳۰ دقیقه قبل</b> هم پیش‌هشدار می‌گیری." if is_sub else ""
    return (
        "⏰ <b>راهنمای یادآور هوشمند</b>\n\n"
        "• <code>.یادم بیار ۳۰ دقیقه دیگه تماس با مریم</code>\n"
        "• <code>.یادم بیار فردا ساعت ۱۰ صبح جلسه</code>\n"
        "• <code>.یادم بیار 1404/05/12 ساعت 18 پرداخت قسط</code>\n"
        "• <code>.یادم بیار خرید نان</code> ← باز شدن تقویم و ساعت\n"
        "• <code>.یادآورها</code> — لیست یادآورهای فعال\n"
        "• <code>.حذف یادآور ‹شناسه›</code> — لغو یک یادآور\n\n"
        f"📌 سهمیه فعال شما: <b>{limit}</b> یادآور تا <b>{days}</b> روز آینده.{pre_txt}"
    )


class ReminderPlugin(BasePlugin):
    name = "reminder"
    description = "یادآور هوشمند (.یادم بیار، .یادآورها، .حذف یادآور)"
    always_on = True

    def __init__(self, client, user_id: int):
        super().__init__(client, user_id)
        self._bot_peer = None

    async def start(self):
        self._add_handler(
            self._on_create_reminder,
            events.NewMessage(
                outgoing=True,
                pattern=r"^\.یادم بیار(?:\s+([\s\S]+))?$",
            ),
        )
        self._add_handler(
            self._on_list_reminders,
            events.NewMessage(
                outgoing=True,
                pattern=r"^\.یادآورها\s*$",
            ),
        )
        self._add_handler(
            self._on_delete_reminder,
            events.NewMessage(
                outgoing=True,
                pattern=r"^\.حذف یادآور(?:\s+(\d+))?\s*$",
            ),
        )
        self.logger.info("loaded")

    async def _resolve_bot_peer(self):
        if self._bot_peer is not None:
            return self._bot_peer
        uname = getattr(runtime, "bot_username", None)
        if not uname and getattr(runtime, "bot", None) is not None:
            uname = getattr(runtime.bot, "username", None)
        if not uname:
            return None
        ref = uname if str(uname).startswith("@") else f"@{uname}"
        peer = await self.client.get_entity(ref)
        self._bot_peer = peer
        return peer

    async def _send_inline_calendar(self, event, draft_id: str) -> bool:
        peer = await self._resolve_bot_peer()
        if peer is None:
            return False
        results = await self.client.inline_query(peer, f"rem:{draft_id}")
        if not results:
            return False
        await results[0].click(event.chat_id, reply_to=event.reply_to_msg_id)
        try:
            await event.delete()
        except Exception:
            pass
        return True

    async def _open_calendar_with_fallback(self, event, draft: dict, tg_id: int) -> None:
        inline_ok = False
        try:
            inline_ok = bool(
                await asyncio.wait_for(
                    self._send_inline_calendar(event, draft["draft_id"]),
                    timeout=INLINE_CALENDAR_TIMEOUT_SECONDS,
                )
            )
        except Exception as exc:
            self.logger.debug(f"Inline reminder calendar fallback triggered: {type(exc).__name__}")
            self._bot_peer = None

        if inline_ok:
            return

        bot_obj = getattr(runtime, "bot", None)
        if bot_obj is None:
            await _safe_edit(event, "❌ تقویم در حال حاضر در دسترس نیست؛ لطفاً زمان را در متن بنویس.")
            return

        text, kb = reminder_calendar.render_date_step(draft)
        try:
            await bot_obj.send_message(
                chat_id=int(tg_id),
                text=text,
                parse_mode="HTML",
                reply_markup=kb,
            )
            await _safe_edit(event, "📅 پنل انتخاب زمان در پی‌وی ربات برات فرستاده شد.")
        except Exception as exc:
            self.logger.warning(f"PV fallback send failed user={self.user_id}: {exc}")
            await _safe_edit(
                event,
                "❌ ارسال تقویم در پی‌وی ربات ناموفق بود؛ ابتدا /start را در پی‌وی ربات بزن.",
            )

    async def _on_create_reminder(self, event) -> None:
        raw_text = (event.pattern_match.group(1) or "").strip()
        user = await db.get_user_by_db_id(self.user_id)
        if not user or bool(user.get("is_banned")):
            return

        is_sub = db.is_paid_subscriber(user)
        tg_id = int(user["telegram_id"])
        max_days = db.REMINDER_SUB_HORIZON_DAYS if is_sub else db.REMINDER_FREE_HORIZON_DAYS
        max_limit = db.REMINDER_SUB_LIMIT if is_sub else db.REMINDER_FREE_LIMIT

        if not raw_text:
            await _safe_edit(event, _usage_guide(is_sub))
            return

        if len(raw_text) > MAX_REMINDER_INPUT_CHARS:
            await _safe_edit(
                event,
                f"❌ متن یادآور نباید بیشتر از <b>{MAX_REMINDER_INPUT_CHARS}</b> کاراکتر باشد.",
            )
            return

        active_cnt = await db.count_active_reminders(self.user_id)
        if active_cnt >= max_limit:
            await _safe_edit(
                event,
                f"❌ سقف یادآورهای فعال شما (<b>{active_cnt}/{max_limit}</b>) پر شده است.\n"
                "برای مدیریت و حذف: <code>.یادآورها</code> یا <code>.حذف یادآور ‹شناسه›</code>",
            )
            return

        # لایه ۱: رجکس صفر-توکن
        parsed = parse_reminder_regex(raw_text, horizon_days=max_days)
        if parsed.status == "error":
            await _safe_edit(event, f"❌ {html.escape(parsed.error_message)}")
            return

        # لایه ۲: AI ایزوله بدون تاریخچه (فقط مشترکین ویژه)
        if parsed.status == "no_match" and is_sub:
            parsed = await parse_reminder_ai(
                raw_text,
                user_id=self.user_id,
                horizon_days=max_days,
            )

        if parsed.status == "ok" and parsed.trigger_at_utc is not None:
            try:
                created = await db.create_reminder_atomic(
                    self.user_id,
                    tg_id,
                    parsed.task_text,
                    parsed.trigger_at_utc,
                    is_subscriber=is_sub,
                )
            except ValueError as exc:
                err = str(exc)
                if err == "PAST_OR_TOO_SOON":
                    await _safe_edit(event, "❌ زمان یادآور باید حداقل ۱ دقیقه در آینده باشد.")
                elif err.startswith("HORIZON_EXCEEDED:"):
                    lim = err.split(":", 1)[1]
                    await _safe_edit(event, f"❌ حداکثر افق زمانی مجاز شما <b>{lim} روز</b> است.")
                elif err.startswith("QUOTA_EXCEEDED:"):
                    _, cur_c, lim_c = err.split(":")
                    await _safe_edit(
                        event,
                        f"❌ سقف یادآورهای فعال (<b>{cur_c}/{lim_c}</b>) پر شده است.",
                    )
                else:
                    await _safe_edit(event, "❌ خطا در ثبت یادآور.")
                return

            disp_id = created.get("local_id") or created["id"]
            when_str = format_jalali_datetime(created["trigger_at_utc"])
            pre_line = "\n⏳ پیش‌هشدار: <b>۳۰ دقیقه قبل از موعد</b>" if created.get("pre_alert_at_utc") else ""
            await _safe_edit(
                event,
                f"✅ <b>یادآور #{disp_id} ثبت شد</b>\n"
                f"🗓 موعد: <b>{when_str}</b> (تهران){pre_line}\n"
                f"📝 موضوع: {html.escape(str(created['task_text']))}",
            )
            return

        # لایه ۳: تقویم شیشه‌ای جلالی (با حفظ حریم خصوصی متن یادآور)
        draft = reminder_calendar.create_draft(
            owner_db_id=self.user_id,
            owner_tg_id=tg_id,
            task_text=raw_text,
            is_subscriber=is_sub,
        )
        await self._open_calendar_with_fallback(event, draft, tg_id)

    async def _on_list_reminders(self, event) -> None:
        user = await db.get_user_by_db_id(self.user_id)
        if not user or bool(user.get("is_banned")):
            return
        is_sub = db.is_paid_subscriber(user)
        limit = db.REMINDER_SUB_LIMIT if is_sub else db.REMINDER_FREE_LIMIT
        items = await db.list_active_reminders(self.user_id)
        if not items:
            await _safe_edit(
                event,
                f"📭 یادآور فعالی نداری. (سهمیه: <b>0/{limit}</b>)\n"
                "نمونه: <code>.یادم بیار ۳۰ دقیقه دیگه تماس</code>",
            )
            return

        lines = [f"⏰ <b>یادآورهای فعال ({len(items)}/{limit})</b>\n"]
        for r in items:
            disp_id = r.get("local_id") or r["id"]
            when_str = format_jalali_datetime(r["trigger_at_utc"])
            pre_tag = " ⏳" if (r.get("pre_alert_at_utc") and not r.get("pre_alert_sent")) else ""
            task_snip = html.escape(str(r["task_text"])[:80])
            lines.append(f"• <b>#{disp_id}</b> — {when_str}{pre_tag}\n  {task_snip}")
        lines.append("\nبرای لغو: <code>.حذف یادآور ‹شناسه›</code>")
        await _safe_edit(event, "\n".join(lines))

    async def _on_delete_reminder(self, event) -> None:
        raw_id = (event.pattern_match.group(1) or "").strip()
        if not raw_id.isdigit():
            await _safe_edit(event, "❌ شناسه یادآور را وارد کن؛ مثال: <code>.حذف یادآور 1</code>")
            return
        lid = int(raw_id)
        ok = await db.cancel_reminder_by_local_id(lid, self.user_id)
        if ok:
            await _safe_edit(event, f"🗑 یادآور <b>#{lid}</b> لغو و حذف شد.")
        else:
            await _safe_edit(
                event,
                f"⚠️ یادآور فعالی با شناسه <b>#{lid}</b> پیدا نشد.",
            )
