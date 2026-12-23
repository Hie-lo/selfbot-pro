"""
تست‌های رگرسیون Phase 19C-1:
  - لایه متمرکز پیام‌های خطای انسانی (`core/error_messages.py`) با AST stdlib-only
  - پاک‌سازی کامل نشت‌های خام استثنا، تگ‌های باز/خام HTML، دستورهای توسعه‌دهنده و `None`
  - رفتار دکمه‌ها، پنل‌ها، لاگین، ماموریت‌ها و پلاگین‌ها در برابر خطاهای واقعی
"""

from __future__ import annotations

import ast
import asyncio
import importlib
import os
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

for _k, _v in (
    ("BOT_TOKEN", "1:x"),
    ("ADMIN_TELEGRAM_ID", "42"),
    ("TELEGRAM_API_ID", "1"),
    ("TELEGRAM_API_HASH", "x"),
    ("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A="),
):
    os.environ.setdefault(_k, _v)

from core.error_messages import (
    humanize_error,
    humanize_inline_error,
    humanize_login_error,
    humanize_toast,
)

_BANNED_BIDI_EMOJIS = ("ℹ️", "ℹ", "🆔", "🆘", "🆓", "🅰️", "🅰")


def test_error_messages_module_is_stdlib_only():
    path = ROOT / "core" / "error_messages.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.append(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module.split(".")[0])
    assert set(imported) <= {"__future__", "re"}


def test_humanize_error_formats_floodwait_and_strips_leaks():
    class FloodWaitError(Exception):
        def __init__(self, seconds: int):
            self.seconds = seconds
            super().__init__(f"A wait of {seconds} seconds is required")

    m_sec = humanize_error(FloodWaitError(25))
    m_min = humanize_error(FloodWaitError(180))
    m_hr = humanize_error(FloodWaitError(7200))

    assert "25 ثانیه" in m_sec and "صبر" in m_sec
    assert "3 دقیقه" in m_min and "صبر" in m_min
    assert "2 ساعت" in m_hr and "صبر" in m_hr

    class SqliteOperationalError(Exception):
        pass

    bad = SqliteOperationalError("SELECT * FROM users WHERE <id>=1 & 'x' RPCError BotFather pip install")
    out = humanize_error(bad, action="ذخیره اطلاعات")
    assert not any(ch in out for ch in "<>&")
    for forbidden in ("Sqlite", "SELECT", "RPCError", "BotFather", "pip install"):
        assert forbidden.lower() not in out.lower()

    assert "اینترنت" not in humanize_error("account_not_connected") or "متصل" in humanize_error("account_not_connected")
    assert "موجودی سکه" in humanize_error("insufficient_balance")
    assert "RPCError" not in humanize_error("RPCError: <broken> & oops", action="ارسال پیام")


def test_humanize_inline_and_login_errors():
    class BotInlineDisabledError(Exception):
        pass

    class ChatSendInlineForbiddenError(Exception):
        pass

    class PhoneNumberInvalidError(Exception):
        pass

    class PasswordHashInvalidError(Exception):
        pass

    inline_dis = humanize_inline_error(BotInlineDisabledError("BotFather /setinline"))
    assert "BotFather" not in inline_dis and "Error" not in inline_dis

    inline_forb = humanize_inline_error(ChatSendInlineForbiddenError("forbidden"))
    assert "مجاز نیست" in inline_forb

    login_phone = humanize_login_error(PhoneNumberInvalidError("PHONE_NUMBER_INVALID"))
    assert "+98" in login_phone and "PhoneNumberInvalidError" not in login_phone

    login_2fa = humanize_login_error(PasswordHashInvalidError("PASSWORD_HASH_INVALID"))
    assert "دو مرحله‌ای" in login_2fa and "PasswordHashInvalidError" not in login_2fa


def test_humanize_toast_never_leaks_none_html_or_bidi_emojis():
    for raw in (None, "", "None", "ℹ️ سلام <bad> & error", "RPCError: bad 🆘"):
        t = humanize_toast(raw)
        assert t and "None" not in t
        assert len(t) <= 190
        assert not any(ch in t for ch in "<>&")
        assert not any(em in t for em in _BANNED_BIDI_EMOJIS)

    long_fa = "ا" * 250
    t_long = humanize_toast(long_fa)
    assert len(t_long) <= 190 and t_long.endswith("…")


def test_patched_user_facing_files_have_no_raw_leaks():
    files = [
        "bot/handlers.py",
        "bot/ai_panel.py",
        "bot/translate_panel.py",
        "bot/special.py",
        "bot/user_panel.py",
        "bot/user_profile.py",
        "bot/subscription.py",
        "bot/inline_games.py",
        "i18n/fa.py",
        "plugins/panel.py",
        "plugins/translate.py",
        "plugins/name_clock.py",
        "plugins/inline_games.py",
        "plugins/user_info.py",
        "plugins/auto_response.py",
        "plugins/channel_monitor.py",
        "plugins/forward_channel.py",
        "plugins/save_from_link.py",
        "plugins/sticker_convert.py",
        "plugins/timed_saver.py",
        "plugins/banner.py",
        "plugins/dice.py",
        "plugins/spam.py",
    ]
    for rel in files:
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "BotFather" not in text, f"BotFather leak in {rel}"
        assert "pip install" not in text, f"pip install leak in {rel}"
        assert "<code>{type(e).__name__}" not in text, f"raw class tag in {rel}"
        assert "<i>{str(e)" not in text, f"raw str(e) tag in {rel}"
        if rel == "bot/inline_games.py":
            assert "ℹ️" not in text, "stray BiDi-L ℹ️ emoji in bot/inline_games.py"


@pytest.mark.asyncio
async def test_user_panel_and_special_callbacks_sanitize_reason(monkeypatch):
    from bot import special, user_panel

    answers: list[tuple[str, bool]] = []

    class FakeQuery:
        data = "sp:p:0"
        from_user = SimpleNamespace(id=101, first_name="Ali", username="ali")

        async def answer(self, text=None, show_alert=False):
            answers.append((text or "", show_alert))

        async def edit_message_text(self, *a, **kw):
            pass

    fake_plugin = SimpleNamespace(
        chat_owner_from_entity=lambda *a, **kw: asyncio.sleep(
            0, result={"ok": False, "reason": "RPCError: <broken> & oops"}
        ),
        send_message=lambda *a, **kw: asyncio.sleep(
            0, result={"ok": False, "reason": None}
        ),
        chat_owner_card=lambda *a, **kw: asyncio.sleep(
            0, result={"ok": False, "reason": "BadRequest: <b>none</b>"}
        ),
    )

    from bot import handlers as bot_handlers
    from core import entitlements, forwarder

    monkeypatch.setattr(forwarder, "get_dialog", lambda uid, idx: {"entity": object(), "kind": "channel"})
    monkeypatch.setattr(special, "_plugin", lambda uid: asyncio.sleep(0, result=fake_plugin))
    monkeypatch.setattr(special, "_not_ready", lambda q, uid: asyncio.sleep(0, result=False))
    monkeypatch.setattr(entitlements, "get_effective_features", lambda uid: asyncio.sleep(0, result={"user_info"}))
    monkeypatch.setattr(bot_handlers, "get_or_create_user", lambda u: asyncio.sleep(0, result={"id": 1}))

    upd = SimpleNamespace(callback_query=FakeQuery(), effective_user=FakeQuery.from_user)
    ctx = SimpleNamespace(user_data={})
    await special.route_special_callbacks(upd, ctx)
    assert any(a[0] for a in answers)
    for txt, _ in answers:
        assert "RPCError" not in txt and "<" not in txt and "None" not in txt

    monkeypatch.setattr(user_panel, "_plugin", lambda uid: fake_plugin)
    monkeypatch.setattr(entitlements, "is_feature_allowed", lambda uid, f: asyncio.sleep(0, result=True))

    answers.clear()
    q_up = FakeQuery()
    q_up.data = "u:send:99"
    upd_up = SimpleNamespace(callback_query=q_up, effective_user=FakeQuery.from_user)
    await user_panel.cb_user(
        upd_up, SimpleNamespace(user_data={"user_msg_text": "سلام"}), 1
    )
    q_own = FakeQuery()
    q_own.data = "u:owner:99"
    upd_own = SimpleNamespace(callback_query=q_own, effective_user=FakeQuery.from_user)
    await user_panel.cb_user(upd_own, SimpleNamespace(user_data={}), 1)
    assert len(answers) >= 2
    for txt, _ in answers:
        assert "None" not in txt and "BadRequest" not in txt and "<" not in txt


@pytest.mark.asyncio
async def test_dice_and_spam_warn_on_invalid_input():
    from telethon import events
    from plugins.dice import DicePlugin
    from plugins.spam import SpamPlugin

    class FakeClient:
        def __init__(self):
            self.handlers = []
            self.sent = []

        def add_event_handler(self, fn, ev):
            self.handlers.append((fn, ev))

        def remove_event_handler(self, *a, **kw):
            pass

        async def get_me(self):
            return SimpleNamespace(id=999)

        async def send_message(self, chat_id, text, **kw):
            msg = SimpleNamespace(id=len(self.sent) + 1)
            self.sent.append((chat_id, text))
            return msg

    dc = FakeClient()
    dp = DicePlugin(dc, 1)
    dp._require_entitlement = lambda ev, f: asyncio.sleep(0, result=True)
    await dp.start()
    h_normal = next(fn for fn, ev in dc.handlers if isinstance(ev, events.NewMessage))
    ev_bad = SimpleNamespace(
        out=True,
        chat_id=999,
        pattern_match=re.match(r"^\.تاس\s+([^🎲🎯🎳🏀⚽🎰].*)$", ".تاس 99"),
        delete=lambda: asyncio.sleep(0),
    )
    await h_normal(ev_bad)
    assert len(dc.sent) == 1 and "۱ تا ۶" in dc.sent[0][1]

    sc = FakeClient()
    sp = SpamPlugin(sc, 1)
    sp._require_entitlement = lambda ev, f: asyncio.sleep(0, result=True)
    await sp.start()
    h_spam = next(fn for fn, ev in sc.handlers if isinstance(ev, events.NewMessage))
    ev_sp_bad = SimpleNamespace(
        out=True,
        chat_id=999,
        pattern_match=re.match(r"^\.(?:اسپم|spam)\s+(\d+)\s+([\s\S]+)$", ".اسپم 0 سلام"),
        delete=lambda: asyncio.sleep(0),
    )
    await h_spam(ev_sp_bad)
    assert len(sc.sent) == 1 and "بزرگ‌تر از ۰" in sc.sent[0][1]


def test_i18n_fa_values_clean():
    from i18n.fa import TEXTS

    for key in ("subscription_expired", "login_invalid_phone", "login_invalid_code", "error_general", "error_no_account"):
        val = TEXTS[key]
        assert not any(em in val for em in _BANNED_BIDI_EMOJIS)
        assert len(val.strip()) > 10
