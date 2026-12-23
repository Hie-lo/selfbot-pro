"""
تست‌های Phase 15 — پیام شخصی‌سازی‌شده و وفاداری‌محور `/start` با برند Xp (کاملاً ماک‌شده و سریع).
"""

from __future__ import annotations

import asyncio
import html
import os
import random
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram.error import BadRequest

ROOT = str(Path(__file__).resolve().parent.parent)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ.setdefault("BOT_TOKEN", "0:TEST_TOKEN")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")

from bot import handlers as handlers_mod  # noqa: E402
from bot import start_messages as sm  # noqa: E402
from core.reminder_parser import TEHRAN_TZ  # noqa: E402
from database import db  # noqa: E402


def _utc_for_tehran(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 6, 1, hour, minute, tzinfo=TEHRAN_TZ).astimezone(timezone.utc)


def test_tehran_time_of_day_greetings():
    cases = [
        (4, 59, "شبت بخیر"),
        (5, 0, "صبح بخیر"),
        (11, 59, "صبح بخیر"),
        (12, 0, "ظهرت بخیر"),
        (15, 59, "ظهرت بخیر"),
        (16, 0, "عصرت بخیر"),
        (19, 59, "عصرت بخیر"),
        (20, 0, "شبت بخیر"),
        (2, 0, "شبت بخیر"),
    ]
    for h, m, expected in cases:
        got = sm.get_tehran_time_greeting(_utc_for_tehran(h, m))
        assert got == expected, f"Hour {h:02d}:{m:02d} Tehran -> expected {expected}, got {got}"


def test_all_7_segments_strict_precedence_and_copy():
    now = _utc_for_tehran(10, 0)
    rng = random.Random(7)

    # 1) admin overrides everything (even vip_expiring & veteran tier)
    u_admin = {
        "id": 1,
        "telegram_id": 42,
        "plan": "premium",
        "plan_expires_at": now + timedelta(days=1),
        "tier_slug": "vip",
        "loyalty_points": 5000,
    }
    seg, _ = sm.classify_user_segment(u_admin, now_utc=now)
    assert seg == "admin"

    # 2) vip_expiring overrides veteran_loyal (<= 3 days remaining)
    u_expiring = {
        "id": 2,
        "telegram_id": 1002,
        "plan": "premium",
        "plan_expires_at": now + timedelta(days=3),
        "tier_slug": "vip",
        "loyalty_points": 5000,
    }
    seg, meta = sm.classify_user_segment(u_expiring, now_utc=now)
    assert seg == "vip_expiring"
    assert meta["sub_label"] == "فعال (3 روز)"

    # 3) veteran_loyal overrides vip_active and expired_returning
    u_vet_paid = {
        "id": 3,
        "telegram_id": 1003,
        "plan": "premium",
        "plan_expires_at": now + timedelta(days=20),
        "tier_slug": "pro",
        "loyalty_points": 3400,
    }
    seg, _ = sm.classify_user_segment(u_vet_paid, now_utc=now)
    assert seg == "veteran_loyal"

    u_vet_free = {
        "id": 4,
        "telegram_id": 1004,
        "plan": "free",
        "plan_expires_at": None,
        "tier_slug": "vip",
        "loyalty_points": 4300,
    }
    seg, _ = sm.classify_user_segment(u_vet_free, now_utc=now)
    assert seg == "veteran_loyal"

    # 4) vip_active (> 3 days remaining, non-veteran tier)
    u_vip = {
        "id": 5,
        "telegram_id": 1005,
        "plan": "premium",
        "plan_expires_at": now + timedelta(days=4),
        "tier_slug": "loyal",
        "loyalty_points": 1900,
    }
    seg, meta = sm.classify_user_segment(u_vip, now_utc=now)
    assert seg == "vip_active"
    assert meta["sub_label"] == "فعال (4 روز)"

    # 5) expired_returning overrides rising_loyal
    u_ret = {
        "id": 6,
        "telegram_id": 1006,
        "plan": "premium",
        "plan_expires_at": now - timedelta(days=2),
        "tier_slug": "active",
        "loyalty_points": 1300,
        "loyalty_months": 2,
    }
    seg, meta = sm.classify_user_segment(u_ret, now_utc=now)
    assert seg == "expired_returning"
    assert meta["sub_label"] == "منقضی"

    # 6) rising_loyal (mid-tier without active or expired paid sub)
    u_rising = {
        "id": 7,
        "telegram_id": 1007,
        "plan": "trial",
        "plan_expires_at": now + timedelta(days=5),
        "tier_slug": "regular",
        "loyalty_points": 2600,
    }
    seg, meta = sm.classify_user_segment(u_rising, now_utc=now)
    assert seg == "rising_loyal"
    assert meta["sub_label"] == "تست (5 روز)"

    # 7) registered_starter (base rank, free or expired trial)
    u_starter = {
        "id": 8,
        "telegram_id": 1008,
        "plan": "free",
        "plan_expires_at": None,
        "tier_slug": "starter",
        "loyalty_points": 150,
    }
    seg, meta = sm.classify_user_segment(u_starter, now_utc=now)
    assert seg == "registered_starter"
    assert meta["rank_title"] == "ساده"
    assert "6,850 تا فعال" in meta["rank_hint"]

    # Verify every segment renders valid Xp text within line & char limits
    for sample_u, expected_seg in (
        (u_admin, "admin"),
        (u_expiring, "vip_expiring"),
        (u_vet_paid, "veteran_loyal"),
        (u_vip, "vip_active"),
        (u_ret, "expired_returning"),
        (u_rising, "rising_loyal"),
        (u_starter, "registered_starter"),
    ):
        txt = sm.build_registered_start_text(
            SimpleNamespace(id=sample_u["telegram_id"], first_name="علی"),
            sample_u,
            is_online=True,
            now_utc=now,
            rng=rng,
        )
        assert "⚡ دستیار <b>Xp</b> |" in txt
        assert any(line in txt for line in sm.SEGMENT_COPY_POOLS[expected_seg])
        assert len(txt) < 600
        assert len(txt.splitlines()) <= 7


def test_xss_empty_long_name_and_legacy_none_rows():
    now = _utc_for_tehran(17, 30)
    rng = random.Random(3)

    # XSS / HTML injection characters escaped cleanly
    xss_name = "<script>alert('x')&\"'>"
    txt_xss = sm.build_registered_start_text(
        SimpleNamespace(id=101, first_name=xss_name),
        {"id": 10, "telegram_id": 101},
        is_online=True,
        now_utc=now,
        rng=rng,
    )
    assert "<script>" not in txt_xss
    assert html.escape(xss_name) in txt_xss
    stripped_tags = re.sub(r"</?b>", "", txt_xss)
    assert "<" not in stripped_tags and ">" not in stripped_tags

    # Whitespace / control / BiDi only name -> fallback "رفیق"
    txt_empty = sm.build_registered_start_text(
        SimpleNamespace(id=102, first_name=" \t\n\u200b\u202e\u2066 "),
        {"id": 11, "telegram_id": 102, "first_name": "\x00\x07  "},
        is_online=False,
        now_utc=now,
        rng=rng,
    )
    assert "عصرت بخیر رفیق" in txt_empty
    assert "🔴 آفلاین" in txt_empty
    assert "سلف‌باتت الان متصل نیست" in txt_empty

    # 100-char name truncated cleanly to <= 24 chars
    long_name = "الفبپتثجچحخدذرزژسشصضطظعغفقکگلمنوهی" * 4
    safe_short = sm.extract_safe_display_name(SimpleNamespace(id=103, first_name=long_name))
    assert len(safe_short) <= 24 and safe_short.endswith("…")

    # Legacy DB row with all None optional fields never crashes
    legacy_row = {
        "id": 12,
        "telegram_id": 104,
        "first_name": None,
        "plan": None,
        "plan_expires_at": None,
        "tier_slug": None,
        "loyalty_points": None,
        "loyalty_months": None,
        "is_banned": None,
    }
    txt_leg = sm.build_registered_start_text(None, legacy_row, is_online=True, now_utc=now, rng=rng)
    assert "⚡ دستیار <b>Xp</b> | عصرت بخیر رفیق" in txt_leg
    assert "🟢 آنلاین" in txt_leg
    assert "سلف‌باتت الان متصل نیست" not in txt_leg
    assert "🏆 مقام: ساده" in txt_leg
    assert len(txt_leg) < 600 and len(txt_leg.splitlines()) <= 7


def test_handlers_cmd_start_back_main_and_zero_writes():
    async def run():
        reg_user = {
            "id": 55,
            "telegram_id": 5500,
            "first_name": "سارا",
            "plan": "premium",
            "plan_expires_at": datetime.now(timezone.utc) + timedelta(days=15),
            "tier_slug": "loyal",
            "loyalty_points": 2000,
            "loyalty_months": 2,
            "has_seen_onboarding": True,
            "profile_bonus_claimed": True,
            "nickname": "سارا",
        }
        brand_new_user = {
            "id": 56,
            "telegram_id": 5600,
            "first_name": "نوید",
            "plan": "free",
            "plan_expires_at": None,
            "tier_slug": "starter",
            "loyalty_points": 0,
            "loyalty_months": 0,
            "has_seen_onboarding": False,
            "profile_bonus_claimed": False,
            "nickname": "نوید",
        }
        fake_tiers = [
            {"slug": s, "title_fa": t_fa, "sort_order": so, "min_points": mp, "token_reward": tr}
            for s, t_fa, so, mp, tr in db.DEFAULT_LOYALTY_TIERS
        ]
        online_client = SimpleNamespace(is_connected=lambda: True)

        # 1) Registered user /start -> personalized Xp panel, parse_mode="HTML", ZERO DB writes
        replies: list[tuple[str, dict]] = []

        async def _reply(text, **kw):
            replies.append((text, kw))

        upd_reg = SimpleNamespace(
            effective_user=SimpleNamespace(id=5500, first_name="سارا", username="sara"),
            message=SimpleNamespace(reply_text=_reply),
        )
        ctx_reg = SimpleNamespace(args=[], user_data={})

        with (
            patch.object(handlers_mod.db, "get_user", new=AsyncMock(return_value=reg_user)),
            patch.object(handlers_mod.db, "create_user", new=AsyncMock(side_effect=AssertionError("must not create"))),
            patch.object(handlers_mod.db, "audit_log", new=AsyncMock(side_effect=AssertionError("must not write audit"))),
            patch.object(handlers_mod.db, "set_user_onboarding_seen", new=AsyncMock(side_effect=AssertionError("must not write onboarding"))),
            patch.object(handlers_mod.db, "get_session", new=AsyncMock(return_value={"status": "connected"})),
            patch.object(handlers_mod.db, "list_tiers", new=AsyncMock(return_value=fake_tiers)),
            patch.object(handlers_mod, "get_economy_state", new=AsyncMock(return_value=({}, {}))),
            patch.object(handlers_mod, "ensure_seeded_nickname", new=AsyncMock(return_value=reg_user)),
            patch.object(handlers_mod, "should_auto_onboard", new=AsyncMock(return_value=(False, False))),
            patch.object(handlers_mod.entitlements, "get_effective_features", new=AsyncMock(return_value={"dice"})),
            patch.object(sm.client_manager, "get_client", new=AsyncMock(return_value=online_client)),
        ):
            await handlers_mod.cmd_start(upd_reg, ctx_reg)

        assert len(replies) == 1
        txt, kw = replies[0]
        assert kw.get("parse_mode") == "HTML"
        assert "⚡ دستیار <b>Xp</b> |" in txt and "سارا" in txt
        assert "🟢 آنلاین" in txt and "وفادار" in txt and "2,000 سکه" in txt

        # 2) Unregistered user with non-ref deep link -> legacy welcome untouched
        replies.clear()
        upd_unreg = SimpleNamespace(
            effective_user=SimpleNamespace(id=5600, first_name="نوید <X>", username="navid"),
            message=SimpleNamespace(reply_text=_reply),
        )
        ctx_deep = SimpleNamespace(args=["promo_spring"], user_data={})

        with (
            patch.object(handlers_mod.db, "get_user", new=AsyncMock(return_value=None)),
            patch.object(handlers_mod.db, "create_user", new=AsyncMock(return_value=brand_new_user)),
            patch.object(handlers_mod.db, "audit_log", new=AsyncMock()),
            patch.object(handlers_mod.db, "get_session", new=AsyncMock(return_value=None)),
            patch.object(handlers_mod, "get_economy_state", new=AsyncMock(return_value=({}, {}))),
            patch.object(handlers_mod, "ensure_seeded_nickname", new=AsyncMock(return_value=brand_new_user)),
            patch.object(handlers_mod, "should_auto_onboard", new=AsyncMock(return_value=(False, False))),
            patch.object(handlers_mod.entitlements, "get_effective_features", new=AsyncMock(return_value={"dice"})),
        ):
            await handlers_mod.cmd_start(upd_unreg, ctx_deep)

        assert len(replies) == 1
        assert "به سلف‌بات پرو خوش آمدید" in replies[0][0]
        assert "⚡ دستیار <b>Xp</b> |" not in replies[0][0]
        assert "&lt;X&gt;" in replies[0][0]

        # 3) cb_back_main -> renders personalized Xp HTML & ignores "Message is not modified"
        edits: list[tuple[str, dict]] = []

        async def _edit_ok(text, **kw):
            edits.append((text, kw))

        async def _edit_not_mod(text, **kw):
            raise BadRequest("Message is not modified: specified new message content is the same")

        for edit_fn, expect_count in ((_edit_ok, 1), (_edit_not_mod, 0)):
            edits.clear()
            q = SimpleNamespace(
                answer=AsyncMock(),
                edit_message_text=edit_fn,
            )
            upd_cb = SimpleNamespace(
                effective_user=SimpleNamespace(id=5500, first_name="سارا", username="sara"),
                callback_query=q,
            )
            with (
                patch.object(handlers_mod.db, "get_user", new=AsyncMock(return_value=reg_user)),
                patch.object(handlers_mod.db, "get_session", new=AsyncMock(return_value=None)),
                patch.object(handlers_mod.db, "list_tiers", new=AsyncMock(return_value=fake_tiers)),
                patch.object(handlers_mod.entitlements, "get_effective_features", new=AsyncMock(return_value={"dice"})),
                patch.object(sm.client_manager, "get_client", new=AsyncMock(return_value=None)),
            ):
                await handlers_mod.cb_back_main(upd_cb, SimpleNamespace(user_data={}))
            assert len(edits) == expect_count
            if expect_count:
                assert edits[0][1].get("parse_mode") == "HTML"
                assert "⚡ دستیار <b>Xp</b> |" in edits[0][0] and "🔴 آفلاین" in edits[0][0]

    asyncio.run(run())


if __name__ == "__main__":
    test_tehran_time_of_day_greetings()
    test_all_7_segments_strict_precedence_and_copy()
    test_xss_empty_long_name_and_legacy_none_rows()
    test_handlers_cmd_start_back_main_and_zero_writes()
    print("ALL PHASE 15 START MESSAGE TESTS PASSED")
