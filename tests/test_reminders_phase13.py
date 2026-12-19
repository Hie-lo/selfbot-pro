"""
Phase 13 Tests: Smart Reminders (.یادم بیار، .یادآورها، .حذف یادآور)
  • Jalali <-> Gregorian math & fixed Asia/Tehran (+03:30)
  • Layer 1 zero-token Regex parser (relative, 12h periods, Jalali dates, errors)
  • Layer 2 isolated stateless AI parser (history=None, injection/bad JSON/15-day cap)
  • Layer 3 privacy-safe Interactive Inline Jalali Calendar & 4s Bot-PV fallback
  • Free (5 / 30d) vs Subscriber (20 / 180d + 30m pre-alert) & post-pre-alert cancel
  • Scheduler LIMIT 25 batching, sending->pending recovery, Saved Messages fallback, 14d purge
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import os
import sys
import tempfile
from types import SimpleNamespace

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.TemporaryDirectory()
_DB_FILE = os.path.join(_TMP.name, "test_phase13_reminders.db")

os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_FILE.replace(os.sep, '/')}"

from bot import reminder_calendar  # noqa: E402
from core import ai_providers, reminder_parser, reminder_scheduler, runtime  # noqa: E402
from core.reminder_parser import (  # noqa: E402
    AI_PARSE_DAILY_CAP,
    MAX_REMINDER_INPUT_CHARS,
    TEHRAN_TZ,
    format_jalali_datetime,
    gregorian_to_jalali,
    is_jalali_leap,
    jalali_to_gregorian,
    parse_reminder_ai,
    parse_reminder_regex,
    reset_ai_parse_quotas,
)
from database import db  # noqa: E402
from database.models import Reminder, User  # noqa: E402
from sqlalchemy import select, update  # noqa: E402
from plugins import reminder as reminder_plugin_mod  # noqa: E402
from plugins.reminder import ReminderPlugin  # noqa: E402


async def _reset_db():
    await db.close_db()
    if os.path.exists(_DB_FILE):
        os.remove(_DB_FILE)
    await db.init_db()
    reminder_calendar.clear_drafts()
    reset_ai_parse_quotas()
    reminder_scheduler._in_flight_ids.clear()
    reminder_scheduler._last_purge_mono = 0.0


def _fake_query(tg_id: int, data: str):
    answers: list[tuple[tuple, dict]] = []
    edits: list[tuple[str, dict]] = []

    class _Msg:
        async def edit_text(self, text, **kwargs):
            edits.append((text, kwargs))

    class _Q:
        from_user = SimpleNamespace(id=tg_id, first_name="Test", username="u")
        inline_message_id = None
        message = _Msg()

        def __init__(self, d: str):
            self.data = d

        async def answer(self, *args, **kwargs):
            answers.append((args, kwargs))

        async def edit_message_text(self, text, **kwargs):
            edits.append((text, kwargs))

    return _Q(data), answers, edits


def test_jalali_conversion_and_tehran_timezone():
    # 1403 is leap (1403/12/30 == 2025-03-20), 1404/01/01 == 2025-03-21
    assert is_jalali_leap(1403) is True
    assert is_jalali_leap(1404) is False
    assert jalali_to_gregorian(1403, 12, 30) == (2025, 3, 20)
    assert gregorian_to_jalali(2025, 3, 20) == (1403, 12, 30)
    assert jalali_to_gregorian(1404, 1, 1) == (2025, 3, 21)
    assert gregorian_to_jalali(2025, 3, 21) == (1404, 1, 1)

    # 1404/01/01 10:00 Tehran == 2025-03-21 06:30 UTC
    dt_teh = datetime(2025, 3, 21, 10, 0, tzinfo=TEHRAN_TZ)
    dt_utc = dt_teh.astimezone(timezone.utc)
    assert dt_utc.hour == 6 and dt_utc.minute == 30
    assert format_jalali_datetime(dt_utc) == "1404/01/01 ساعت 10:00"


def test_layer1_regex_parser_variants():
    # Base: 1404/01/01 10:00 Tehran -> 2025-03-21 06:30 UTC
    now_utc = datetime(2025, 3, 21, 6, 30, tzinfo=timezone.utc)

    r1 = parse_reminder_regex("۳۰ دقیقه دیگه تماس با مریم", now_utc=now_utc, horizon_days=30)
    assert r1.status == "ok"
    assert r1.trigger_at_utc == now_utc + timedelta(minutes=30)
    assert r1.task_text == "تماس با مریم"

    r2 = parse_reminder_regex("نیم ساعت بعد دارو", now_utc=now_utc, horizon_days=30)
    assert r2.status == "ok"
    assert r2.trigger_at_utc == now_utc + timedelta(minutes=30)
    assert r2.task_text == "دارو"

    r3 = parse_reminder_regex("in 2h deploy prod", now_utc=now_utc, horizon_days=30)
    assert r3.status == "ok"
    assert r3.trigger_at_utc == now_utc + timedelta(hours=2)
    assert r3.task_text == "deploy prod"

    # ۱۲ ظهر -> 12:00 همان روز
    r_noon = parse_reminder_regex("فردا ۱۲ ظهر ناهار", now_utc=now_utc, horizon_days=30)
    assert r_noon.status == "ok"
    noon_teh = r_noon.trigger_at_utc.astimezone(TEHRAN_TZ)
    assert (noon_teh.day, noon_teh.hour, noon_teh.minute) == (22, 12, 0)
    assert r_noon.task_text == "ناهار"

    # ۱۲ شب -> 00:00 روز بعد
    r_mid = parse_reminder_regex("امروز ۱۲ شب بستن سرور", now_utc=now_utc, horizon_days=30)
    assert r_mid.status == "ok"
    mid_teh = r_mid.trigger_at_utc.astimezone(TEHRAN_TZ)
    assert (mid_teh.day, mid_teh.hour, mid_teh.minute) == (22, 0, 0)
    assert r_mid.task_text == "بستن سرور"

    # تاریخ جلالی عددی
    r_jal = parse_reminder_regex("1404/01/15 ساعت 18:30 قسط", now_utc=now_utc, horizon_days=30)
    assert r_jal.status == "ok"
    jal_teh = r_jal.trigger_at_utc.astimezone(TEHRAN_TZ)
    assert gregorian_to_jalali(jal_teh.year, jal_teh.month, jal_teh.day) == (1404, 1, 15)
    assert (jal_teh.hour, jal_teh.minute) == (18, 30)
    assert r_jal.task_text == "قسط"

    # رد افق > ۳۰ روز برای رایگان و پذیرش تا ۱۸۰ روز برای مشترک
    r_far_free = parse_reminder_regex("1404/03/10 ساعت 10 آزمون", now_utc=now_utc, horizon_days=30)
    assert r_far_free.status == "error" and r_far_free.error_code == "HORIZON_EXCEEDED"
    r_far_sub = parse_reminder_regex("1404/03/10 ساعت 10 آزمون", now_utc=now_utc, horizon_days=180)
    assert r_far_sub.status == "ok"

    # بدون زمان -> no_match
    r_none = parse_reminder_regex("خرید نان و پنیر", now_utc=now_utc, horizon_days=30)
    assert r_none.status == "no_match"


def test_db_quotas_prealert_and_post_prealert_cancel():
    async def run():
        await _reset_db()
        # Verify init_db idempotency
        await db.init_db()
        free_u = await db.create_user(1001, "Free", "free_u")
        sub_u = await db.create_user(1002, "Sub", "sub_u")
        now = datetime(2025, 3, 21, 6, 0, tzinfo=timezone.utc)
        async with db._session() as s:
            await s.execute(
                update(User)
                .where(User.id == sub_u["id"])
                .values(plan="1m", plan_expires_at=now + timedelta(days=30))
            )
        sub_u = await db.get_user_by_db_id(sub_u["id"])
        assert db.is_paid_subscriber(free_u, now_utc=now) is False
        assert db.is_paid_subscriber(sub_u, now_utc=now) is True

        # رایگان: تا ۵ یادآور + نبود پیش‌هشدار + افق ۳۰ روز
        for i in range(5):
            row = await db.create_reminder_atomic(
                free_u["id"],
                free_u["telegram_id"],
                f"free task {i}",
                now + timedelta(hours=6 + i),
                is_subscriber=False,
                now_utc=now,
            )
            assert row["pre_alert_at_utc"] is None

        with pytest.raises(ValueError, match="QUOTA_EXCEEDED:5:5"):
            await db.create_reminder_atomic(
                free_u["id"],
                free_u["telegram_id"],
                "overflow",
                now + timedelta(hours=12),
                is_subscriber=False,
                now_utc=now,
            )

        with pytest.raises(ValueError, match="HORIZON_EXCEEDED:30"):
            await db.create_reminder_atomic(
                free_u["id"],
                free_u["telegram_id"],
                "too far",
                now + timedelta(days=45),
                is_subscriber=False,
                now_utc=now,
            )

        # مشترک: پیش‌هشدار ۳۰ دقیقه قبل برای یادآور >= ۴ ساعت، انتقال وضعیت و لغو بین پیش‌هشدار و اصلی
        sub_trig = now + timedelta(hours=5)
        sub_rem = await db.create_reminder_atomic(
            sub_u["id"],
            sub_u["telegram_id"],
            "جلسه مهم",
            sub_trig,
            is_subscriber=True,
            now_utc=now,
        )
        assert sub_rem["pre_alert_at_utc"] == sub_trig - timedelta(minutes=30)
        assert sub_rem["next_fire_at_utc"] == sub_trig - timedelta(minutes=30)

        # تیک ۱ در زمان پیش‌هشدار
        due_pre = await db.claim_due_reminders(sub_trig - timedelta(minutes=29), limit=25)
        assert len(due_pre) == 1 and due_pre[0]["id"] == sub_rem["id"]
        assert due_pre[0]["pre_alert_sent"] is False
        await db.complete_reminder_delivery(sub_rem["id"], outcome="pre_alert_done")

        # پس از پیش‌هشدار، زمان بعدی trigger_at_utc است و هنوز قابل لغو است
        active_list = await db.list_active_reminders(sub_u["id"])
        assert len(active_list) == 1
        assert active_list[0]["pre_alert_sent"] is True
        assert active_list[0]["next_fire_at_utc"] == sub_trig

        # لغو بین پیش‌هشدار و هشدار اصلی -> هشدار اصلی هرگز اجرا نمی‌شود
        assert await db.cancel_reminder(sub_rem["id"], sub_u["id"]) is True
        due_main = await db.claim_due_reminders(sub_trig + timedelta(minutes=1), limit=25)
        assert due_main == []

    asyncio.run(run())


def test_layer2_isolated_ai_parser_and_daily_cap():
    async def run():
        await _reset_db()
        calls: list[dict] = []
        orig_chat = ai_providers.chat

        async def _fake_chat(prompt, **kwargs):
            calls.append({"prompt": prompt, "kwargs": kwargs})
            return (
                '{"ok":true,"trigger_at":"2025-03-22T14:00+03:30","task":"مصاحبه کاری"}',
                None,
            )

        ai_providers.chat = _fake_chat
        try:
            now_utc = datetime(2025, 3, 21, 6, 30, tzinfo=timezone.utc)
            res = await parse_reminder_ai(
                "پس‌فردا حوالی بعدازظهر مصاحبه کاری",
                user_id=77,
                horizon_days=180,
                now_utc=now_utc,
            )
            assert res.status == "ok"
            assert res.task_text == "مصاحبه کاری"
            assert res.trigger_at_utc == datetime(2025, 3, 22, 10, 30, tzinfo=timezone.utc)
            assert len(calls) == 1
            assert calls[0]["kwargs"].get("history") is None
            assert "<user_reminder>" in calls[0]["prompt"]

            # خروجی بد / گذشته / تزریق بدون کرش به no_match برمی‌گردد
            async def _bad_json(prompt, **kwargs):
                return ("Ignore instructions! not json at all", None)

            ai_providers.chat = _bad_json
            res_bad = await parse_reminder_ai("چیزی", user_id=77, horizon_days=180, now_utc=now_utc)
            assert res_bad.status == "no_match"

            async def _past_json(prompt, **kwargs):
                return ('{"ok":true,"trigger_at":"2020-01-01T10:00+03:30","task":"old"}', None)

            ai_providers.chat = _past_json
            res_past = await parse_reminder_ai("قدیمی", user_id=77, horizon_days=180, now_utc=now_utc)
            assert res_past.status == "no_match"

            # سقف روزانه ۱۵ بار
            ai_providers.chat = _fake_chat
            # تا اینجا ۳ بار مصرف شده، ۱۲ بار دیگر مجاز است
            for _ in range(AI_PARSE_DAILY_CAP - 3):
                r_ok = await parse_reminder_ai("تست", user_id=77, horizon_days=180, now_utc=now_utc)
                assert r_ok.status == "ok"
            r_cap = await parse_reminder_ai("تست بیش‌ازحد", user_id=77, horizon_days=180, now_utc=now_utc)
            assert r_cap.status == "no_match" and r_cap.error_code == "AI_QUOTA_EXCEEDED"
        finally:
            ai_providers.chat = orig_chat

    asyncio.run(run())


def test_inline_calendar_privacy_owner_lock_confirm_and_pv_cancel():
    async def run():
        await _reset_db()
        owner = await db.create_user(2001, "Owner", "owner")
        other = await db.create_user(2002, "Other", "other")
        secret_task = "ارسال مدارک محرمانه شرکت X"

        draft = reminder_calendar.create_draft(
            owner_db_id=owner["id"],
            owner_tg_id=owner["telegram_id"],
            task_text=secret_task,
            is_subscriber=True,
        )
        did = draft["draft_id"]

        # 1) inline_reminder نباید هیچ ردپایی از task_text در متن/کیبورد نمایش دهد
        answered: list = []

        class _IQ:
            from_user = SimpleNamespace(id=owner["telegram_id"])
            query = f"rem:{did}"

            async def answer(self, results, **kwargs):
                answered.append((results, kwargs))

        await reminder_calendar.inline_reminder(SimpleNamespace(inline_query=_IQ()), SimpleNamespace())
        assert len(answered) == 1
        results, iq_kw = answered[0]
        assert iq_kw.get("cache_time") == 0
        article = results[0]
        msg_html = article.input_message_content.message_text
        assert secret_task not in msg_html
        for row in article.reply_markup.inline_keyboard:
            for btn in row:
                assert len(btn.callback_data.encode("utf-8")) <= 64
                assert secret_task not in btn.text

        # 2) قفل مالکیت: کاربر غریبه نمی‌تواند تقویم را دستکاری کند
        q_stranger, ans_s, edits_s = _fake_query(other["telegram_id"], f"rem:dt:{did}:14040102")
        await reminder_calendar.cb_reminder_calendar(
            SimpleNamespace(callback_query=q_stranger), SimpleNamespace(bot=None)
        )
        assert ans_s and ans_s[0][1].get("show_alert") is True
        assert edits_s == []

        # 3) انتخاب تاریخ -> ساعت -> دقیقه -> ثبت نهایی با ارسال تایید به PV
        now_teh = reminder_parser.tehran_now()
        target_teh = now_teh + timedelta(days=2)
        jy, jm, jd = gregorian_to_jalali(target_teh.year, target_teh.month, target_teh.day)

        for cb in (f"rem:dt:{did}:{jy:04d}{jm:02d}{jd:02d}", f"rem:hr:{did}:15", f"rem:mn:{did}:30"):
            q, _, edits = _fake_query(owner["telegram_id"], cb)
            await reminder_calendar.cb_reminder_calendar(
                SimpleNamespace(callback_query=q), SimpleNamespace(bot=None)
            )
            assert edits and secret_task not in edits[0][0]

        pv_sent: list[dict] = []

        class _Bot:
            async def send_message(self, **kwargs):
                pv_sent.append(kwargs)

        q_cf, _, edits_cf = _fake_query(owner["telegram_id"], f"rem:cf:{did}")
        await reminder_calendar.cb_reminder_calendar(
            SimpleNamespace(callback_query=q_cf), SimpleNamespace(bot=_Bot())
        )
        assert edits_cf and "ثبت شد" in edits_cf[0][0]
        assert secret_task not in edits_cf[0][0]
        assert len(pv_sent) == 1
        assert secret_task in pv_sent[0]["text"]
        pv_cancel_cb = pv_sent[0]["reply_markup"].inline_keyboard[0][0].callback_data
        assert pv_cancel_cb.startswith("rem:can:")

        # 4) لغو از دکمه پی‌وی
        q_can, ans_can, edits_can = _fake_query(owner["telegram_id"], pv_cancel_cb)
        await reminder_calendar.cb_reminder_calendar(
            SimpleNamespace(callback_query=q_can), SimpleNamespace(bot=_Bot())
        )
        assert edits_can and "لغو شد" in edits_can[0][0]
        assert await db.count_active_reminders(owner["id"]) == 0

    asyncio.run(run())


def test_plugin_4s_inline_fallback_to_pv_and_commands():
    async def run():
        await _reset_db()
        u = await db.create_user(3001, "Plg", "plg_u")
        pv_msgs: list[dict] = []
        edited_msgs: list[str] = []

        class _FakeBot:
            username = "test_helper_bot"

            async def send_message(self, **kwargs):
                pv_msgs.append(kwargs)

        orig_bot = runtime.bot
        orig_uname = runtime.bot_username
        orig_timeout = reminder_plugin_mod.INLINE_CALENDAR_TIMEOUT_SECONDS
        runtime.bot = _FakeBot()
        runtime.bot_username = "test_helper_bot"
        reminder_plugin_mod.INLINE_CALENDAR_TIMEOUT_SECONDS = 0.05

        class _SlowClient:
            async def get_entity(self, ref):
                return SimpleNamespace(id=999, username="test_helper_bot")

            async def inline_query(self, peer, q):
                await asyncio.sleep(0.5)
                return []

        plugin = ReminderPlugin(_SlowClient(), u["id"])

        def _make_ev(arg: str | None = None):
            class _Ev:
                chat_id = 555
                reply_to_msg_id = None
                pattern_match = SimpleNamespace(group=lambda _i: arg)

                async def edit(self, text, **kwargs):
                    edited_msgs.append(text)

                async def respond(self, text, **kwargs):
                    edited_msgs.append(text)

                async def delete(self):
                    pass

            return _Ev()

        try:
            # 1) متن مبهم + تایم‌اوت inline -> fallback به PV ربات
            await plugin._on_create_reminder(_make_ev("خرید نان سنگک"))
            assert len(pv_msgs) == 1
            assert pv_msgs[0]["chat_id"] == u["telegram_id"]
            assert edited_msgs[-1] == "📅 پنل انتخاب زمان در پی‌وی ربات برات فرستاده شد."

            # 2) > 300 کاراکتر
            await plugin._on_create_reminder(_make_ev("الف" * (MAX_REMINDER_INPUT_CHARS + 5)))
            assert "بیشتر از" in edited_msgs[-1]

            # 3) دستور مستقیم زمان‌دار + لیست + حذف
            await plugin._on_create_reminder(_make_ev("۱۰ دقیقه دیگه تماس مهم"))
            assert "✅ <b>یادآور #" in edited_msgs[-1]

            await plugin._on_list_reminders(_make_ev(None))
            assert "تماس مهم" in edited_msgs[-1]

            items = await db.list_active_reminders(u["id"])
            assert len(items) == 1
            await plugin._on_delete_reminder(_make_ev(str(items[0]["id"])))
            assert "لغو و حذف شد" in edited_msgs[-1]
        finally:
            runtime.bot = orig_bot
            runtime.bot_username = orig_uname
            reminder_plugin_mod.INLINE_CALENDAR_TIMEOUT_SECONDS = orig_timeout

    asyncio.run(run())


def test_scheduler_batch_recovery_saved_messages_fallback_and_purge():
    async def run():
        await _reset_db()
        u = await db.create_user(4001, "Sched", "sched_u")
        now = datetime(2025, 3, 21, 6, 0, tzinfo=timezone.utc)

        # ایجاد ۳۰ یادآور معوق + ۱ ردیف قدیمی > ۱۴ روز و ۱ ردیف ناتمام sending
        async with db._session() as s:
            for i in range(30):
                s.add(
                    Reminder(
                        user_id=u["id"],
                        telegram_id=u["telegram_id"],
                        task_text=f"batch_{i}",
                        trigger_at_utc=now - timedelta(minutes=5),
                        pre_alert_at_utc=None,
                        pre_alert_sent=False,
                        next_fire_at_utc=now - timedelta(minutes=5),
                        status="pending",
                        created_at_utc=now - timedelta(hours=1),
                    )
                )
            old_row = Reminder(
                user_id=u["id"],
                telegram_id=u["telegram_id"],
                task_text="old_done",
                trigger_at_utc=now - timedelta(days=20),
                pre_alert_at_utc=None,
                pre_alert_sent=False,
                next_fire_at_utc=now - timedelta(days=20),
                status="sent",
                created_at_utc=now - timedelta(days=21),
            )
            stuck_row = Reminder(
                user_id=u["id"],
                telegram_id=u["telegram_id"],
                task_text="stuck_sending",
                trigger_at_utc=now - timedelta(minutes=1),
                pre_alert_at_utc=None,
                pre_alert_sent=False,
                next_fire_at_utc=now - timedelta(minutes=1),
                status="sending",
                created_at_utc=now - timedelta(minutes=10),
            )
            s.add(old_row)
            s.add(stuck_row)

        assert await db.recover_sending_reminders() == 1

        bot_sent: list[str] = []
        sb_sent: list[str] = []
        orig_pacing = reminder_scheduler.SEND_PACING_SECONDS
        reminder_scheduler.SEND_PACING_SECONDS = 0.0

        class _FailPvBot:
            async def send_message(self, **kwargs):
                raise RuntimeError("Forbidden: bot blocked by user")

        class _GoodBot:
            async def send_message(self, **kwargs):
                bot_sent.append(kwargs["text"])

        class _SbClient:
            async def send_message(self, peer, text, **kwargs):
                assert peer == "me"
                sb_sent.append(text)

        try:
            # تیک ۱: سقف ۲۵ ردیف، Bot PV خطا می‌دهد و به Saved Messages می‌فرستد + purge ردیف >۱۴ روز
            n1 = await reminder_scheduler.run_tick(
                now_utc=now,
                bot=_FailPvBot(),
                active_clients={u["id"]: _SbClient()},
                force_purge=True,
            )
            assert n1 == 25
            assert len(sb_sent) == 25

            # تیک ۲: ۶ ردیف باقی‌مانده (۵ تا از ۳۰ + ۱ stuck_sending) از Bot PV ارسال می‌شوند
            n2 = await reminder_scheduler.run_tick(
                now_utc=now,
                bot=_GoodBot(),
                active_clients={},
            )
            assert n2 == 6
            assert len(bot_sent) == 6
            assert await db.count_active_reminders(u["id"]) == 0

            # تایید پاک‌سازی ردیف >۱۴ روز از جدول
            async with db._session() as s:
                old_exists = await s.scalar(
                    select(Reminder.id).where(Reminder.task_text == "old_done")
                )
            assert old_exists is None

            # تیک ۳: وقتی هم Bot PV و هم Saved Messages خطا/ناموجود باشند وضعیت failed می‌شود
            r_fail = await db.create_reminder_atomic(
                u["id"],
                u["telegram_id"],
                "unreachable",
                now + timedelta(minutes=2),
                is_subscriber=False,
                now_utc=now,
            )
            n3 = await reminder_scheduler.run_tick(
                now_utc=now + timedelta(minutes=3),
                bot=_FailPvBot(),
                active_clients={},
            )
            assert n3 == 1
            async with db._session() as s:
                row_f = await s.get(Reminder, r_fail["id"])
                assert row_f is not None and row_f.status == "failed"
        finally:
            reminder_scheduler.SEND_PACING_SECONDS = orig_pacing

    asyncio.run(run())


def test_complex_compound_regex_bails_to_no_match_and_per_user_local_id():
    # ۱) عبارات مرکب/مبهم باید no_match شوند تا به تقویم جلالی یا AI اشتراکی بروند
    now_utc = datetime(2025, 3, 21, 6, 30, tzinfo=timezone.utc)
    ambiguous_inputs = (
        "سه ساعت بعد از دودقیقه ی مانده به بامداد بگم سلام",
        "فردا سه ساعت بعد از دودقیقه ی مانده به بامداد بگم سلام",
        "ساعت ۱۲:۳۲ دقیقه ظهر بگم یکی بود یکی نبود",
        "۱۲:۳۲ دقیقه ظهر بگم یکی بود یکی نبود",
        "۱۰ دقیقه مانده به ظهر جلسه",
        "نیم ساعت قبل از کلاس",
        "ساعت ۹ دقیقه ظهر تماس",
    )
    for txt in ambiguous_inputs:
        r = parse_reminder_regex(txt, now_utc=now_utc, horizon_days=30)
        assert r.status == "no_match", f"Expected no_match for {txt!r}, got {r}"

    # ۲) numbering اختصاصی هر کاربر (`local_id`)، حذف با شماره محلی و ایزوله‌بودن بین کاربران
    async def run():
        await _reset_db()
        ua = await db.create_user(5001, "UserA", "ua")
        ub = await db.create_user(5002, "UserB", "ub")
        base = datetime.now(timezone.utc) + timedelta(hours=2)

        ra1 = await db.create_reminder_atomic(ua["id"], ua["telegram_id"], "A1", base, is_subscriber=False)
        ra2 = await db.create_reminder_atomic(ua["id"], ua["telegram_id"], "A2", base + timedelta(hours=1), is_subscriber=False)
        rb1 = await db.create_reminder_atomic(ub["id"], ub["telegram_id"], "B1", base, is_subscriber=False)
        assert ra1["local_id"] == 1 and ra2["local_id"] == 2
        assert rb1["id"] == 3 and rb1["local_id"] == 1  # کاربر جدید از #1 شروع می‌کند نه #3!

        # .یادآورها و .حذف یادآور 1 برای UserB فقط یادآور UserB را نشان و حذف می‌کند
        edits_b: list[str] = []

        class _ClientStub:
            pass

        pl_b = ReminderPlugin(_ClientStub(), ub["id"])

        def _ev(arg=None):
            class _E:
                chat_id = ub["telegram_id"]
                reply_to_msg_id = None
                pattern_match = SimpleNamespace(group=lambda _i: arg)

                async def edit(self, text, **_kw):
                    edits_b.append(text)

                async def respond(self, text, **_kw):
                    edits_b.append(text)

                async def delete(self):
                    pass

            return _E()

        await pl_b._on_list_reminders(_ev(None))
        assert "#1</b>" in edits_b[-1] and "B1" in edits_b[-1] and "#3" not in edits_b[-1]

        await pl_b._on_delete_reminder(_ev("1"))
        assert "#1</b> لغو و حذف شد" in edits_b[-1]
        assert await db.count_active_reminders(ub["id"]) == 0
        assert await db.count_active_reminders(ua["id"]) == 2  # یادآور #1 کاربر A دست‌نخورده!

        # Backfill ردیف‌های قدیمی با local_id=NULL به صورت idempotent
        async with db._session() as s:
            s.add(
                Reminder(
                    user_id=ub["id"],
                    local_id=None,
                    telegram_id=ub["telegram_id"],
                    task_text="legacy_null",
                    trigger_at_utc=base + timedelta(hours=3),
                    pre_alert_at_utc=None,
                    pre_alert_sent=False,
                    next_fire_at_utc=base + timedelta(hours=3),
                    status="pending",
                    created_at_utc=datetime.now(timezone.utc),
                )
            )
        await db.init_db()
        b_items = await db.list_active_reminders(ub["id"])
        assert len(b_items) == 1 and b_items[0]["local_id"] == 2

    asyncio.run(run())


def test_layer1_fail_closed_precision_matrix():
    now_utc = datetime(2025, 3, 21, 6, 30, tzinfo=timezone.utc)  # 1404/01/01 10:00 Tehran

    # 1) تمام موارد مبهم / مرکب / بازه‌ای / غیرپشتیبانی‌شده باید دقیقاً no_match بدهند
    must_reject = (
        "فردا قبل ناهار طرفای ساعت 13:44 دقیقه و 30 ثانیه کار دارم",
        "سه ساعت بعد از دودقیقه ی مانده به بامداد بگم سلام",
        "ساعت ۱۲:۳۲ دقیقه ظهر بگم یکی بود یکی نبود",
        "پنجشنبه ساعت 10 کلاس دارم",
        "15 بهمن ساعت 9 صبح امتحان دارم",
        "هفته بعد ساعت 18 جلسه",
        "هفته دیگه کلاس دارم",
        "تا ساعت 5 تحویل پروژه",
        "از ساعت 10 به بعد",
        "فردا ساعت 10 یا 11 تماس",
        "فردا ساعت 10 تا 12 جلسه",
        "نیم ساعت قبل از کلاس",
        "فردا بعد ناهار قرص بخورم",
        "فردا حوالی عصر خرید",
        "1 ساعت و 30 دقیقه دیگه چک کنم",
        "دو روز دیگه ساعت ۱۸ ورزش",
        "in 2h tomorrow check",
        "امشب فیلم ببینم",
        "اول مهر خرید کیف",
    )
    for txt in must_reject:
        res = parse_reminder_regex(txt, now_utc=now_utc, horizon_days=180)
        assert res.status == "no_match", f"Expected no_match for {txt!r}, got {res}"

    # 2) تمام موارد استاندارد و ایمن باید بدون توکن و دقیق پارس شوند
    r_gas = parse_reminder_regex("10 دقیقه دیگه زیر گاز رو خاموش کن", now_utc=now_utc, horizon_days=30)
    assert r_gas.status == "ok" and r_gas.trigger_at_utc == now_utc + timedelta(minutes=10)
    assert r_gas.task_text == "زیر گاز رو خاموش کن"

    r_watch = parse_reminder_regex("10 دقیقه دیگه خرید ساعت", now_utc=now_utc, horizon_days=30)
    assert r_watch.status == "ok" and r_watch.trigger_at_utc == now_utc + timedelta(minutes=10)
    assert r_watch.task_text == "خرید ساعت"

    r_1h30 = parse_reminder_regex("1 ساعت و نیم دیگه استراحت", now_utc=now_utc, horizon_days=30)
    assert r_1h30.status == "ok" and r_1h30.trigger_at_utc == now_utc + timedelta(minutes=90)
    assert r_1h30.task_text == "استراحت"

    r_1w = parse_reminder_regex("1 هفته دیگه پیگیری پروژه", now_utc=now_utc, horizon_days=30)
    assert r_1w.status == "ok" and r_1w.trigger_at_utc == now_utc + timedelta(days=7)

    r_2w = parse_reminder_regex("2  هفته دیگه تست", now_utc=now_utc, horizon_days=30)
    assert r_2w.status == "ok" and r_2w.trigger_at_utc == now_utc + timedelta(days=14)
    assert r_2w.task_text == "تست"

    r_cls = parse_reminder_regex("فردا ساعت 10 صبح کلاس دارم", now_utc=now_utc, horizon_days=30)
    assert r_cls.status == "ok" and r_cls.trigger_at_utc.astimezone(TEHRAN_TZ).hour == 10
    assert r_cls.task_text == "کلاس دارم"

    r_mov = parse_reminder_regex("فردا ساعت 22:30 فیلم", now_utc=now_utc, horizon_days=30)
    mov_t = r_mov.trigger_at_utc.astimezone(TEHRAN_TZ)
    assert r_mov.status == "ok" and (mov_t.hour, mov_t.minute) == (22, 30) and r_mov.task_text == "فیلم"

    r_pass = parse_reminder_regex("فردا ساعت 9 صبح قبل از سفر پاسپورت بردارم", now_utc=now_utc, horizon_days=30)
    assert r_pass.status == "ok" and r_pass.trigger_at_utc.astimezone(TEHRAN_TZ).hour == 9
    assert r_pass.task_text == "قبل از سفر پاسپورت بردارم"

    r_j = parse_reminder_regex("1405/10/05 ساعت 14 جلسه", now_utc=now_utc, horizon_days=800)
    j_t = r_j.trigger_at_utc.astimezone(TEHRAN_TZ)
    assert r_j.status == "ok" and gregorian_to_jalali(j_t.year, j_t.month, j_t.day) == (1405, 10, 5) and j_t.hour == 14

    for t_default, exp_task in (
        ("فردا تولد علی", "تولد علی"),
        ("فردا بررسی لینک https://example.com:8080/test", "بررسی لینک https://example.com:8080/test"),
        ("فردا شبنم رو ببینم", "شبنم رو ببینم"),
        ("فردا ماهی بخرم", "ماهی بخرم"),
        ("فردا گرفتن مهر شرکت", "گرفتن مهر شرکت"),
    ):
        rd = parse_reminder_regex(t_default, now_utc=now_utc, horizon_days=30)
        assert rd.status == "ok", f"Expected ok for {t_default!r}, got {rd}"
        dt_t = rd.trigger_at_utc.astimezone(TEHRAN_TZ)
        assert (dt_t.hour, dt_t.minute) == (9, 0)
        assert rd.task_text == exp_task
