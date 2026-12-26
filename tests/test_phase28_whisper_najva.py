"""
تست‌های جامع فاز ۲۸: ارتقا و تغییرنام `.ناشناس` به `.نجوا`
  1. مهاجرت زنده SQLite از اسکیمای قدیمی فاز ۲۳ به فاز ۲۸ بدون هیچ خطای `no such column`
  2. پارس دستور `.نجوا` (ریپلای، @username انتهایی با اولویت قطعی روی ریپلای، چندخطی، عدم تشخیص غلط ایمیل/عدد، ربات/کانال/حذف‌شده/ادمین ناشناس، سقف ۳۵۰۰ و منشن `tg://user?id=`)
  3. لیست ۸ مخاطب اخیر (LRU دقیق، deduplication، بدون یوزرنیم، حذف ۹امی) + مسیریابی اینلاین + کش محدود + عدم اثرگذاری فلگ بازی‌های رایگان فاز ۲۷
  4. تطبیق اکید گیرنده با ID (مقابله با تعویض یوزرنیم)، کلیک نامعتبر، `ban_gate`، هدایت هوشمند `/start wh_<key>` پیش از منو و حفظ وضعیت فضول‌ها
  5. کلیک روی دکمه نوتیف پی‌وی -> ویرایش کارت اصلی گروه (بدون بازنویسی `chat_id`/`message_id`)
  6. خواندن توسط کاربر استارت‌کرده (سقف ۱۸۰ و ۱۹۵ UTF-16 بدون HTML-escape)، پیش‌نمایش فرستنده، لیست فضول‌ها (`<= 200` UTF-16)
  7. انقضای ۱۲ساعته (خوانده‌شده) و ۳روزه (نخوانده) به صورت تنبل و توسط زمان‌بند ساعتی (`BadRequest`, `RetryAfter`, بدون مختصات)
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
import json
import os
import pathlib
import re
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unicodedata

from sqlalchemy import select, update
from telegram import Chat, ChosenInlineResult, InlineQuery, Message, Update, User as TgUser
from telegram.error import BadRequest, Forbidden, RetryAfter
from telegram.ext import Application, ApplicationHandlerStop, ChosenInlineResultHandler, InlineQueryHandler
from telethon.tl import types as tl_types

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("DB_NAME", "x")
os.environ.setdefault("DB_USER", "x")
os.environ.setdefault("DB_PASS", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")

import bot.handlers as handlers  # noqa: E402
import bot.help_content as H  # noqa: E402
import bot.whisper_panel as wh_panel  # noqa: E402
from core import entitlements, runtime, whisper_scheduler  # noqa: E402
from core.feature_registry import FEATURES  # noqa: E402
from database import db  # noqa: E402
from database.models import WhisperMessage  # noqa: E402
from plugins.whisper import WhisperPlugin, _CMD_RE  # noqa: E402

_BANNED_BIDI_EMOJIS = ("ℹ️", "ℹ", "🆔", "🆘", "🆓", "🅰️", "🅰")
_FA_CHAR_RE = re.compile(r"[\u0600-\u06FF]")


class _StrictHTMLValidator(HTMLParser):
    SUPPORTED_TAGS = frozenset({
        "b", "strong", "i", "em", "u", "ins", "s", "strike", "del",
        "code", "pre", "a", "blockquote", "tg-spoiler", "tg-emoji",
    })
    SUPPORTED_ENTITIES = frozenset({"lt", "gt", "amp", "quot"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.stack: list[str] = []
        self.errors: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        tl = tag.lower()
        if tl not in self.SUPPORTED_TAGS:
            self.errors.append(f"Unsupported tag <{tag}>")
        if any(p in ("code", "pre") for p in self.stack) and not (self.stack[-1] == "pre" and tl == "code"):
            self.errors.append(f"Nested <{tag}> inside <{self.stack[-1]}>")
        self.stack.append(tl)

    def handle_endtag(self, tag: str) -> None:
        tl = tag.lower()
        if not self.stack:
            self.errors.append(f"Stray </{tag}>")
            return
        top = self.stack.pop()
        if top != tl:
            self.errors.append(f"Expected </{top}> got </{tag}>")

    def handle_startendtag(self, tag: str, attrs) -> None:
        self.errors.append(f"Self-closing <{tag}/>")

    def handle_entityref(self, name: str) -> None:
        if name.lower() not in self.SUPPORTED_ENTITIES:
            self.errors.append(f"Unsupported entity &{name};")

    def handle_data(self, data: str) -> None:
        if "<" in data:
            self.errors.append(f"Unescaped '<': {data[:40]!r}")
        if any(p in ("code", "pre") for p in self.stack) and "\u200f" in data:
            self.errors.append("RLM inside code/pre")


def _first_strong_bidi(line: str) -> str | None:
    stripped = re.sub(r"</?[a-zA-Z][^>]*>", "", line)
    for ch in stripped:
        b = unicodedata.bidirectional(ch)
        if b in ("L", "R", "AL"):
            return b
    return None


def _assert_hygiene(text: str, kb, label: str) -> None:
    assert len(text) < 4000, f"{label}: text too long ({len(text)})"
    for em in _BANNED_BIDI_EMOJIS:
        assert em not in text, f"{label}: banned emoji {em!r} in text"
    p = _StrictHTMLValidator()
    p.feed(text)
    p.close()
    assert not p.stack, f"{label}: unclosed tags {p.stack}"
    assert not p.errors, f"{label}: HTML errors {p.errors}"
    for idx, ln in enumerate(text.splitlines(), 1):
        if _FA_CHAR_RE.search(ln):
            assert _first_strong_bidi(ln) != "L", f"{label} L{idx} flips LTR: {ln!r}"
    if kb is not None:
        for row in kb.inline_keyboard:
            for btn in row:
                assert "<" not in btn.text and ">" not in btn.text
                for em in _BANNED_BIDI_EMOJIS:
                    assert em not in btn.text
                if btn.callback_data is not None:
                    assert len(btn.callback_data.encode("utf-8")) <= 64


async def _setup_temp_db(tmp_dir: str, name: str = "phase28_whisper.db") -> tuple[str, str]:
    wh_panel.clear_pending_whisper_drafts()
    entitlements.invalidate_all()
    prev_dsn = db.DB_DSN
    await db.close_db()
    db_path = os.path.join(tmp_dir, name)
    db.DB_DSN = f"sqlite+aiosqlite:///{db_path}"
    await db.init_db()
    runtime.bot_username = "selfer_pro_bot"
    return prev_dsn, db_path


async def _teardown_temp_db(prev_dsn: str) -> None:
    wh_panel.clear_pending_whisper_drafts()
    await db.close_db()
    db.DB_DSN = prev_dsn
    entitlements.invalidate_all()
    runtime.bot = None
    runtime.notify_user = None


class _FakeBot:
    def __init__(self, username: str = "selfer_pro_bot") -> None:
        self.username = username
        self.sent: list[dict] = []
        self.edited_texts: list[dict] = []
        self.edited_markups: list[dict] = []
        self.fail_send: Exception | None = None
        self.fail_edit: Exception | None = None
        self._next_mid = 500

    async def send_message(self, chat_id: int, text: str, **kwargs):
        if self.fail_send is not None:
            raise self.fail_send
        self._next_mid += 1
        rec = {"chat_id": chat_id, "message_id": self._next_mid, "text": text, **kwargs}
        self.sent.append(rec)
        return SimpleNamespace(chat_id=chat_id, message_id=self._next_mid)

    async def edit_message_text(self, text: str, **kwargs):
        if self.fail_edit is not None:
            raise self.fail_edit
        rec = {"text": text, **kwargs}
        self.edited_texts.append(rec)
        return SimpleNamespace(text=text)

    async def edit_message_reply_markup(self, **kwargs):
        if self.fail_edit is not None:
            raise self.fail_edit
        self.edited_markups.append(dict(kwargs))
        return SimpleNamespace()


class _FakeQuery:
    def __init__(
        self,
        data: str,
        user_id: int,
        *,
        username: str = "",
        first_name: str = "Reader",
        message=None,
        inline_message_id: str | None = None,
    ) -> None:
        self.data = data
        self.from_user = SimpleNamespace(
            id=user_id,
            first_name=first_name,
            last_name="",
            username=username,
        )
        self.message = message
        self.inline_message_id = inline_message_id
        self.answers: list[dict] = []

    async def answer(self, text: str = "", show_alert: bool = False, url: str | None = None):
        self.answers.append({"text": str(text or ""), "show_alert": bool(show_alert), "url": url})


class _FakeIQ:
    def __init__(self, query: str, user_id: int, *, username: str = "sender", first_name: str = "Sender") -> None:
        self.query = query
        self.from_user = SimpleNamespace(
            id=user_id,
            first_name=first_name,
            last_name="",
            username=username,
        )
        self.results = None
        self.kwargs = None

    async def answer(self, results, **kwargs):
        self.results = list(results)
        self.kwargs = kwargs


# ═══════════════════════════════════════════════════
# 1) تست مهاجرت زنده SQLite از اسکیمای قدیمی فاز ۲۳
# ═══════════════════════════════════════════════════


def test_phase28_live_sqlite_migration_from_phase23():
    async def _run():
        with tempfile.TemporaryDirectory() as tmp:
            prev_dsn, db_path = await _setup_temp_db(tmp, "legacy_p23.db")
            try:
                u_s = await db.create_user(7001, "LegacySender", "legacysender")
                await db.close_db()

                # شبیه‌سازی جدول whisper_messages قدیمی فاز ۲۳ (فقط ۱۰ ستون قدیمی و بدون جدول whisper_recent_recipients)
                con = sqlite3.connect(db_path)
                try:
                    con.executescript(
                        f"""
                        DROP TABLE IF EXISTS whisper_recent_recipients;
                        DROP TABLE IF EXISTS whisper_messages;
                        CREATE TABLE whisper_messages (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            token VARCHAR(16) NOT NULL UNIQUE,
                            sender_user_id INTEGER NOT NULL,
                            sender_tg_id BIGINT NOT NULL,
                            sender_name VARCHAR(64) NOT NULL DEFAULT '',
                            target_tg_id BIGINT NOT NULL,
                            target_label VARCHAR(64) NOT NULL DEFAULT '',
                            body TEXT NOT NULL,
                            read_count INTEGER NOT NULL DEFAULT 0,
                            created_at TEXT NOT NULL
                        );
                        INSERT INTO whisper_messages
                            (token, sender_user_id, sender_tg_id, sender_name, target_tg_id, target_label, body, read_count, created_at)
                        VALUES
                            ('abc123def4', {int(u_s['id'])}, 7001, 'LegacySender', 8001, 'LegacyTarget', 'سلام قدیمی', 0, '2026-12-20T10:00:00+00:00');
                        """
                    )
                    con.commit()
                finally:
                    con.close()

                # اجرای مجدد init_db روی دیتابیس قدیمی تولیدی
                await db.init_db()
                row = await db.get_whisper_by_key("abc123def4")
                assert row is not None
                assert row.public_key == "abc123def4"
                assert row.target_telegram_id == 8001
                assert row.target_name == "LegacyTarget"
                assert row.status == "active"
                assert row.snoopers_json == "[]"
                assert row.read_at is None

                # جدول جدید مخاطبین اخیر ساخته شده و عملیات آن بدون خطای ستون کار می‌کند
                await db.upsert_whisper_recent_recipient(
                    7001, target_telegram_id=8001, target_username="target_u", target_name="Target"
                )
                recs = await db.list_whisper_recent_recipients(7001)
                assert len(recs) == 1 and recs[0]["target_telegram_id"] == 8001

                # درج اینلاین بدون target_telegram_id روی جدول مهاجرت‌یافته (target_tg_id NOT NULL legacy)
                w_un, created = await db.materialize_whisper_message(
                    public_key="NewKey12345",
                    sender_user_id=u_s["id"],
                    sender_tg_id=7001,
                    sender_username="legacysender",
                    sender_name="LegacySender",
                    target_telegram_id=None,
                    target_username="fresh_target",
                    target_name="@fresh_target",
                    body="متن بدون شناسه عددی",
                )
                assert created is True and w_un is not None and w_un.target_telegram_id is None
            finally:
                await _teardown_temp_db(prev_dsn)

    asyncio.run(_run())


# ═══════════════════════════════════════════════════
# 2) پارس `.نجوا`، اولویت @username، ایمیل/عدد، ربات/ادمین ناشناس و تحویل دوگانه
# ═══════════════════════════════════════════════════


class _FakeInlineRes:
    def __init__(self, c):
        self._c = c

    async def click(self, chat_id: int, reply_to=None):
        self._c.clicks.append((chat_id, reply_to))


class _FakeClient:
    def __init__(self, owner_id: int, owner_name: str, entities: dict | None = None) -> None:
        self.owner_id = owner_id
        self.owner_name = owner_name
        self.entities = dict(entities or {})
        self.call_log: list[str] = []
        self.inline_queries: list[tuple] = []
        self.clicks: list[tuple] = []

    def add_event_handler(self, cb, ev):
        pass

    async def get_me(self):
        return SimpleNamespace(id=self.owner_id, first_name=self.owner_name, last_name="", username="owner_u")

    async def get_input_entity(self, target):
        return SimpleNamespace(peer=target)

    async def get_entity(self, target):
        self.call_log.append(f"get_entity:{target}")
        if target in self.entities:
            return self.entities[target]
        raise ValueError(f"Unknown: {target}")

    async def inline_query(self, peer, query: str, entity=None):
        self.inline_queries.append((peer, query, entity))
        return [_FakeInlineRes(self)]

    async def send_message(self, target, text: str, **kwargs):
        return SimpleNamespace(id=1)


def _make_ev(
    client: _FakeClient,
    text: str,
    *,
    chat_id: int = -100555111,
    is_private: bool = False,
    reply_msg=None,
    is_reply: bool | None = None,
    reply_to_msg_id: int | None = None,
):
    m = _CMD_RE.match(text)
    ev = SimpleNamespace(
        out=True,
        raw_text=text,
        chat_id=chat_id,
        is_private=is_private,
        is_reply=(reply_msg is not None) if is_reply is None else is_reply,
        reply_to_msg_id=reply_to_msg_id,
        message=SimpleNamespace(reply_to=None),
        pattern_match=m,
    )

    async def _get_reply():
        return reply_msg

    async def _del():
        client.call_log.append("delete")

    async def _get_chat():
        return client.entities.get(chat_id)

    ev.get_reply_message = _get_reply
    ev.delete = _del
    ev.get_chat = _get_chat
    return ev


def test_najva_command_parsing_priority_and_validation():
    # دستور قدیمی `.ناشناس` نباید دیگر فعال باشد
    assert _CMD_RE.match(".ناشناس سلام") is None
    assert _CMD_RE.match(".نجوا سلام") is not None

    # ایمیل و عدد نباید به‌عنوان یوزرنیم پارس شوند؛ چندخطی و کاراکترهای نامرئی انتهایی درست پارس شوند
    b1, u1 = wh_panel.strip_trailing_whisper_target("ایمیل من test@gmail.com هست")
    assert u1 is None and "test@gmail.com" in b1
    b2, u2 = wh_panel.strip_trailing_whisper_target("سلام @12345")
    assert u2 is None
    b3, u3 = wh_panel.strip_trailing_whisper_target("خط یک\nخط دو  @Ali_99 \u200f\u200c ")
    assert u3 == "Ali_99" and b3 == "خط یک\nخط دو"
    b4, u4 = wh_panel.strip_trailing_whisper_target("@Ali_99")
    assert u4 == "Ali_99" and b4 == ""

    async def _run():
        with tempfile.TemporaryDirectory() as tmp:
            prev_dsn, _ = await _setup_temp_db(tmp)
            try:
                u_owner = await db.create_user(4101, "OwnerN", "owner_u")
                await db.update_user(4101, tier_slug="active")
                await db.set_global_feature_point_lock("whisper", False, 0)
                await db.create_user(4102, "Ali", "ali_target")
                entitlements.invalidate_all()

                u_ali = SimpleNamespace(id=4102, first_name="Ali", last_name="", username="ali_target", bot=False, deleted=False)
                u_replied = SimpleNamespace(id=4103, first_name="Replied", last_name="", username="replied_u", bot=False, deleted=False)
                u_no_un = SimpleNamespace(id=4104, first_name="No<Name>", last_name="", username=None, bot=False, deleted=False)
                u_del = SimpleNamespace(id=4105, first_name="Deleted", username="del_u", bot=False, deleted=True)
                u_bot = SimpleNamespace(id=4106, first_name="MyBot", username="my_bot", bot=True, deleted=False)
                chan = SimpleNamespace(id=-100999, title="Chan", username="somechan", broadcast=True)

                client = _FakeClient(
                    4101,
                    "OwnerN",
                    entities={
                        "@ali_target": u_ali,
                        "@del_u": u_del,
                        "@my_bot": u_bot,
                        "@somechan": chan,
                    },
                )
                plugin = WhisperPlugin(client, u_owner["id"])
                await plugin.start()

                bot = _FakeBot()
                runtime.bot = bot
                pv_notices: list[str] = []

                async def _notify(uid, text):
                    pv_notices.append(text)
                    return True

                runtime.notify_user = _notify

                # ۱) اولویت @username روی ریپلای + متن چندخطی + ذخیره مختصات پیام گروه + نوتیف پی‌وی با لینک گروه
                async def _get_rep():
                    return u_replied

                rep_msg = SimpleNamespace(sender_id=4103, from_id=None, post=False, fwd_from=None, action=None, get_sender=_get_rep)
                ev_prio = _make_ev(
                    client,
                    ".نجوا سطر۱\nسطر۲ @ali_target \u200f",
                    chat_id=-100555111,
                    reply_msg=rep_msg,
                    reply_to_msg_id=88,
                )
                await plugin._on_whisper_command(ev_prio)
                assert len(bot.sent) >= 2  # یکی کارت گروه، یکی نوتیف پی‌وی به گیرنده
                grp_post = next(m for m in bot.sent if m["chat_id"] == -100555111)
                pv_post = next(m for m in bot.sent if m["chat_id"] == 4102)
                assert "reply_parameters" not in grp_post  # پیام ریپلای‌شده تگ نشده
                _assert_hygiene(grp_post["text"], grp_post["reply_markup"], "najva_group_card")
                _assert_hygiene(pv_post["text"], pv_post["reply_markup"], "najva_pv_notif")
                assert "@ali_target" not in grp_post["text"] and "Ali" in grp_post["text"]
                assert "@owner_u" not in pv_post["text"]
                pv_urls = [b.url for r in pv_post["reply_markup"].inline_keyboard for b in r if b.url]
                assert pv_urls and f"t.me/c/555111/{grp_post['message_id']}" in pv_urls[0]

                pk_prio = grp_post["reply_markup"].inline_keyboard[0][0].callback_data.split(":")[2]
                w_prio = await db.get_whisper_by_key(pk_prio)
                assert w_prio is not None
                assert w_prio.target_telegram_id == 4102
                assert w_prio.body == "سطر۱\nسطر۲"
                assert w_prio.chat_id == -100555111 and w_prio.message_id == grp_post["message_id"]

                # کاربر ریپلای‌شده (4103) نباید بتواند بخواند
                q_rep = _FakeQuery(f"wh:read:{pk_prio}", 4103, username="replied_u", first_name="Replied")
                await wh_panel.cb_whisper_read(SimpleNamespace(callback_query=q_rep), SimpleNamespace(bot=bot))
                assert "برای تو نیست" in q_rep.answers[-1]["text"]

                # ۲) ریپلای به کاربر بدون یوزرنیم -> منشن tg://user?id= و هرگز @None نه
                bot.sent.clear()
                async def _get_no_un():
                    return u_no_un

                rep_no_un = SimpleNamespace(sender_id=4104, from_id=None, post=False, fwd_from=None, action=None, get_sender=_get_no_un)
                ev_no_un = _make_ev(client, ".نجوا سلام بی یوزرنیم", reply_msg=rep_no_un, reply_to_msg_id=91)
                await plugin._on_whisper_command(ev_no_un)
                grp_no_un = next(m for m in bot.sent if m["chat_id"] == -100555111)
                assert 'href="tg://user?id=4104"' in grp_no_un["text"]
                assert "No&lt;Name&gt;" in grp_no_un["text"]
                assert "None" not in grp_no_un["text"]
                _assert_hygiene(grp_no_un["text"], grp_no_un["reply_markup"], "najva_no_username_card")

                # ۳) ۳۵۰۰ کاراکتر مجاز؛ ۳۵۰۱ کاراکتر رد
                bot.sent.clear()
                ev_ok_3500 = _make_ev(client, ".نجوا " + ("ب" * 3500) + " @ali_target")
                await plugin._on_whisper_command(ev_ok_3500)
                assert any(m["chat_id"] == -100555111 for m in bot.sent)

                bot.sent.clear()
                pv_notices.clear()
                for bad in (
                    ".نجوا @ali_target",
                    ".نجوا " + ("ب" * 3501) + " @ali_target",
                    ".نجوا 4102 سلام",
                    ".نجوا +989121234567 سلام",
                    ".نجوا test@gmail.com",
                    ".نجوا سلام @del_u",
                    ".نجوا سلام @my_bot",
                    ".نجوا سلام @somechan",
                ):
                    await plugin._on_whisper_command(_make_ev(client, bad))
                assert not bot.sent and len(pv_notices) == 8

                # ۴) رد ریپلای روی ادمین ناشناس (PeerChannel)
                pv_notices.clear()
                anon_admin_rep = SimpleNamespace(
                    sender_id=-100555111,
                    from_id=tl_types.PeerChannel(555111),
                    post=True,
                    fwd_from=None,
                    action=None,
                )
                await plugin._on_whisper_command(_make_ev(client, ".نجوا سلام", reply_msg=anon_admin_rep, reply_to_msg_id=95))
                assert not bot.sent and len(pv_notices) == 1
            finally:
                await _teardown_temp_db(prev_dsn)

    asyncio.run(_run())


# ═══════════════════════════════════════════════════
# 3) ۸ مخاطب اخیر، مسیریابی اینلاین، کش محدود و قفل دسترسی
# ═══════════════════════════════════════════════════


def test_top8_recents_inline_routing_draft_store_and_entitlement_gate():
    app = Application.builder().token("1:x").build()
    handlers.register_handlers(app)
    iq_names = [
        getattr(h.callback, "__name__", "")
        for h in app.handlers[0]
        if isinstance(h, InlineQueryHandler)
    ]
    cir_handlers = [h for h in app.handlers[0] if isinstance(h, ChosenInlineResultHandler)]
    assert cir_handlers and cir_handlers[0].callback.__name__ == "on_whisper_chosen_inline_result"
    assert iq_names.index("inline_whisper") < iq_names.index("inline_whisper_targeted")
    assert iq_names.index("inline_whisper_targeted") < iq_names.index("inline_game_query")
    assert iq_names.index("inline_game_query") < iq_names.index("inline_whisper_quick")
    assert iq_names.index("inline_whisper_quick") < iq_names.index("inline_popup_launcher")

    # بررسی تطبیق واقعی آپدیت‌ها در Dispatcher
    def _iq_upd(q: str) -> Update:
        iq = InlineQuery(id="1", from_user=TgUser(1, "A", False), query=q, offset="")
        iq._unfreeze()
        u = Update(update_id=1, inline_query=iq)
        u._unfreeze()
        return u

    def _first_iq_handler(q: str) -> str | None:
        u = _iq_upd(q)
        for h in app.handlers[0]:
            if isinstance(h, InlineQueryHandler) and h.check_update(u):
                return getattr(h.callback, "__name__", "")
        return None

    assert _first_iq_handler("wh:AbCdEf123456") == "inline_whisper"
    assert _first_iq_handler("بیا دوز @ali_x") == "inline_whisper_targeted"
    assert _first_iq_handler("دوز @ali_x") == "inline_whisper_targeted"
    assert _first_iq_handler("@ali_x") == "inline_whisper_targeted"
    assert _first_iq_handler("بیا دوز @ali") == "inline_whisper_quick"  # < 4 chars is not a valid @username
    assert _first_iq_handler("دوز") == "inline_game_query"
    assert _first_iq_handler("عادی") == "inline_game_query"
    assert _first_iq_handler("شرطی") == "inline_game_query"
    assert _first_iq_handler("سلام علی مخفی") == "inline_whisper_quick"
    assert _first_iq_handler("") == "inline_popup_launcher"

    async def _run():
        with tempfile.TemporaryDirectory() as tmp:
            prev_dsn, _ = await _setup_temp_db(tmp)
            try:
                u_ent = await db.create_user(4201, "Entitled", "ent_u")
                await db.update_user(4201, tier_slug="active")
                await db.set_global_feature_point_lock("whisper", False, 0)
                u_locked = await db.create_user(4202, "LockedL1", "lock_u")
                # حتی اگر کمپین بازی رایگان روشن باشد، نجوا باید قفل بماند!
                await db.set_free_games_without_session(True)
                entitlements.invalidate_all()

                # تست عدم دسترسی برای مهمان (None) و L1
                for uid in (994200, 4202):
                    iq_t = _FakeIQ("سلام @ali_x", uid)
                    await wh_panel.inline_whisper_targeted(SimpleNamespace(inline_query=iq_t), SimpleNamespace(bot=None))
                    assert iq_t.results == []
                    iq_q = _FakeIQ("متن تصادفی", uid)
                    await wh_panel.inline_whisper_quick(SimpleNamespace(inline_query=iq_q), SimpleNamespace(bot=None))
                    assert iq_q.results == []

                # راهنمای لیست خالی مخاطبین اخیر
                iq_empty_rec = _FakeIQ("متن خصوصی", 4201)
                await wh_panel.inline_whisper_quick(SimpleNamespace(inline_query=iq_empty_rec), SimpleNamespace(bot=None))
                assert len(iq_empty_rec.results) == 1 and iq_empty_rec.results[0].id == "wh:hint_recents_empty"

                # راهنمای متن خالی در targeted
                iq_empty_body = _FakeIQ("@ali_x", 4201)
                await wh_panel.inline_whisper_targeted(SimpleNamespace(inline_query=iq_empty_body), SimpleNamespace(bot=None))
                assert len(iq_empty_body.results) == 1 and iq_empty_body.results[0].id == "wh:hint_target"

                # تست ۸ مخاطب اخیر: ۹ تا درج، قدیمی‌ترین حذف، بدون یوزرنیم + deduplication
                for i in range(1, 10):
                    await db.upsert_whisper_recent_recipient(
                        4201,
                        target_telegram_id=5000 + i if i != 9 else None,
                        target_username=None if i == 3 else f"user_{i}",
                        target_name=f"User {i}",
                    )
                recs = await db.list_whisper_recent_recipients(4201)
                assert len(recs) == 8
                assert recs[0]["target_username"] == "user_9"
                assert all(r["target_username"] != "user_1" for r in recs)  # user_1 حذف شده

                # بروزرسانی user_2 -> به صدر برود + deduplication مورد مشابه
                await db.upsert_whisper_recent_recipient(
                    4201, target_telegram_id=None, target_username="USER_2", target_name="User 2"
                )
                recs2 = await db.list_whisper_recent_recipients(4201)
                assert len(recs2) == 8
                assert recs2[0]["target_username"].lower() == "user_2" and recs2[0]["target_telegram_id"] == 5002

                # تایپ اینلاین نباید سطر DB بنویسد و باید حداکثر ۸ نتیجه بدهد
                async with db._session() as s:
                    cnt_before = len((await s.execute(select(WhisperMessage))).scalars().all())
                iq_8 = _FakeIQ("سلام دوستان", 4201)
                await wh_panel.inline_whisper_quick(SimpleNamespace(inline_query=iq_8), SimpleNamespace(bot=None))
                assert len(iq_8.results) == 8
                assert iq_8.kwargs["is_personal"] is True and iq_8.kwargs["cache_time"] <= 5
                async with db._session() as s:
                    cnt_after = len((await s.execute(select(WhisperMessage))).scalars().all())
                assert cnt_before == cnt_after

                # بررسی سقف هر فرستنده در کش RAM + حذف خواهر/برادرها در ChosenInlineResult
                for _ in range(5):
                    await wh_panel.inline_whisper_quick(SimpleNamespace(inline_query=_FakeIQ("تست سقف", 4201)), SimpleNamespace(bot=None))
                assert wh_panel.pending_whisper_draft_stats()["drafts"] <= 20

                iq_pick = _FakeIQ("بیا دوز @user_2", 4201)
                await wh_panel.inline_whisper_targeted(SimpleNamespace(inline_query=iq_pick), SimpleNamespace(bot=None))
                chosen_id = iq_pick.results[0].id
                chosen_pk = chosen_id.split(":")[1]

                # اجرای ChosenInlineResult + کلیک همزمان / پیاپی بدون خطا
                bot = _FakeBot()
                cir_upd = SimpleNamespace(
                    chosen_inline_result=SimpleNamespace(
                        result_id=chosen_id,
                        inline_message_id="INLINE_MSG_100",
                        from_user=SimpleNamespace(id=4201),
                    )
                )
                await wh_panel.on_whisper_chosen_inline_result(cir_upd, SimpleNamespace(bot=bot))
                # فراخوانی تکراری (مسابقه)
                await wh_panel.on_whisper_chosen_inline_result(cir_upd, SimpleNamespace(bot=bot))
                w_db = await db.get_whisper_by_key(chosen_pk)
                assert w_db is not None and w_db.inline_message_id == "INLINE_MSG_100"
            finally:
                await _teardown_temp_db(prev_dsn)

    asyncio.run(_run())


# ═══════════════════════════════════════════════════
# 4 و ۵ و ۶) امنیتی: تعویض یوزرنیم، `ban_gate`، ریدایرکت `/start`، PV نوتیف، ساپورت پاپ‌آپ و فضول‌ها
# ═══════════════════════════════════════════════════


def test_read_security_pv_notif_redirect_snoopers_and_utf16():
    # بررسی UTF-16 helper
    emo = "🔥" * 100  # 200 UTF-16 units
    tr = wh_panel._truncate_utf16(emo, 195)
    assert wh_panel._utf16_len(tr) == 194 <= 195

    async def _run():
        with tempfile.TemporaryDirectory() as tmp:
            prev_dsn, _ = await _setup_temp_db(tmp)
            try:
                u_s = await db.create_user(4301, "Sender", "sender43")
                await db.update_user(4301, tier_slug="active")
                await db.set_global_feature_point_lock("whisper", False, 0)
                entitlements.invalidate_all()
                bot = _FakeBot()

                # تست بن‌گیت روی ChosenInlineResult، wh:read، wh:snoop و /start wh_ برای مهمان و کاربر بن‌شده
                await db.create_user(4399, "Banned", "banned43")
                await db.update_user(4399, is_banned=True)
                handlers.invalidate_ban_cache(4399)
                handlers.invalidate_ban_cache(4388)  # مهمان

                guest_u = TgUser(4388, "Guest", False, username="Fresh_Guest")
                banned_u = TgUser(4399, "Banned", False, username="banned43")

                cir_g = ChosenInlineResult(result_id="wh:abc", from_user=guest_u, query="", inline_message_id="im1")
                cir_g._unfreeze()
                u_cir_g = Update(update_id=10, chosen_inline_result=cir_g)
                u_cir_g._unfreeze()
                await handlers.ban_gate(u_cir_g, SimpleNamespace(user_data={}))  # نباید خطا بدهد
                assert await db.get_user(4388) is None  # نباید رکورد بسازد!

                cir_b = ChosenInlineResult(result_id="wh:abc", from_user=banned_u, query="", inline_message_id="im2")
                cir_b._unfreeze()
                u_cir_b = Update(update_id=11, chosen_inline_result=cir_b)
                u_cir_b._unfreeze()
                try:
                    await handlers.ban_gate(u_cir_b, SimpleNamespace(user_data={}))
                    raise AssertionError("banned chosen_inline_result must be blocked")
                except ApplicationHandlerStop:
                    pass

                # ۵) کلیک از روی نوتیف پی‌وی -> ویرایش کارت اصلی گروه (نه پی‌وی!)
                await db.create_user(4302, "StartedRec", "rec43")
                w_grp = await db.create_whisper_message(
                    sender_user_id=u_s["id"],
                    sender_tg_id=4301,
                    sender_name="Sender",
                    sender_username="sender43",
                    target_tg_id=4302,
                    target_label="StartedRec",
                    target_username="rec43",
                    target_name="StartedRec",
                    body="متن <بسیار مهم> & محرمانه",
                    chat_id=-100777888,
                    message_id=321,
                )
                pk_grp = w_grp.public_key
                await wh_panel.send_whisper_pv_notification(bot, w_grp)
                assert bot.sent and bot.sent[-1]["chat_id"] == 4302

                # قبلش یک فضول کلیک کند تا عدد فضول = ۱ شود
                q_sn = _FakeQuery(f"wh:read:{pk_grp}", 4377, username="snoop_x", first_name="فضول اول")
                await wh_panel.cb_whisper_read(SimpleNamespace(callback_query=q_sn), SimpleNamespace(bot=bot))
                assert bot.edited_markups[-1]["chat_id"] == -100777888
                assert bot.edited_markups[-1]["message_id"] == 321

                # حالا گیرنده دکمه «خواندن پیام» را *درون پی‌وی ربات* می‌زند
                pv_fake_msg = SimpleNamespace(chat_id=4302, message_id=9999)
                q_from_pv = _FakeQuery(
                    f"wh:read:{pk_grp}", 4302, username="rec43", first_name="StartedRec", message=pv_fake_msg
                )
                await wh_panel.cb_whisper_read(SimpleNamespace(callback_query=q_from_pv), SimpleNamespace(bot=bot))
                assert q_from_pv.answers[-1]["text"] == "متن <بسیار مهم> & محرمانه"  # بدون HTML-escape!
                assert q_from_pv.answers[-1]["show_alert"] is True
                # کارت اصلی گروه ویرایش شده و دکمه‌ها حفظ شده‌اند (نه پیام پی‌وی!)
                ed = bot.edited_texts[-1]
                assert ed["chat_id"] == -100777888 and ed["message_id"] == 321
                assert "خوانده شد" in ed["text"]
                assert "StartedRec" in ed["text"] and "rec43" not in ed["text"] and "sender43" not in ed["text"]
                btns = [b for r in ed["reply_markup"].inline_keyboard for b in r]
                assert [b.callback_data for b in btns] == [f"wh:read:{pk_grp}", f"wh:snoop:{pk_grp}"]
                assert "فضول‌ها (1)" in btns[1].text
                w_after = await db.get_whisper_by_key(pk_grp)
                assert w_after.chat_id == -100777888 and w_after.message_id == 321

                # کلیک مجدد نباید read_at را تغییر دهد
                first_rat = w_after.read_at
                await asyncio.sleep(0.02)
                await wh_panel.cb_whisper_read(SimpleNamespace(callback_query=q_from_pv), SimpleNamespace(bot=bot))
                assert (await db.get_whisper_by_key(pk_grp)).read_at == first_rat

                # فضول‌ربایی با تعویض یوزرنیم: یک نفر دیگر یوزرنیم rec43 را بگیرد
                q_hijack = _FakeQuery(f"wh:read:{pk_grp}", 4366, username="rec43", first_name="Hijacker")
                await wh_panel.cb_whisper_read(SimpleNamespace(callback_query=q_hijack), SimpleNamespace(bot=bot))
                assert "برای تو نیست" in q_hijack.answers[-1]["text"]

                # ۴) کاربر استارت‌نکرده روی کارت اینلاین (پیش از رسیدن ChosenInlineResult!) کلیک می‌کند -> materialize + url redirect -> /start wh_<key>
                iq_inl = _FakeIQ("پیام طولانی اینلاین " + ("سلام " * 40) + "@fresh_guest", 4301)
                await wh_panel.inline_whisper_targeted(SimpleNamespace(inline_query=iq_inl), SimpleNamespace(bot=bot))
                # پیش از خواندن، نام نمایشی ناشناس است -> فالبک امن به @fresh_guest
                assert "@fresh_guest" in iq_inl.results[0].input_message_content.message_text
                pk_inl = iq_inl.results[0].id.split(":")[1]

                q_guest = _FakeQuery(
                    f"wh:read:{pk_inl}", 4388, username="Fresh_Guest", first_name="Guest", inline_message_id="INL_GUEST_9"
                )
                await wh_panel.cb_whisper_read(SimpleNamespace(callback_query=q_guest), SimpleNamespace(bot=bot))
                assert q_guest.answers[-1]["url"] == f"https://t.me/selfer_pro_bot?start=wh_{pk_inl}"
                assert q_guest.answers[-1]["show_alert"] is False  # هرگز show_alert با url ترکیب نمی‌شود
                w_mat = await db.get_whisper_by_key(pk_inl)
                assert w_mat is not None and w_mat.inline_message_id == "INL_GUEST_9"

                # هدایت به /start wh_<key>
                bot.edited_texts.clear()
                start_replies: list[dict] = []

                class _ReplyMsg:
                    async def reply_text(self, text: str, **kwargs):
                        start_replies.append({"text": text, **kwargs})

                chat_pv = Chat(id=4388, type="private")
                chat_pv._unfreeze()
                m_start = Message(message_id=12, date=datetime.now(timezone.utc), chat=chat_pv, from_user=guest_u, text=f"/start wh_{pk_inl}")
                m_start._unfreeze()
                upd_start = Update(update_id=12, message=m_start)
                upd_start._unfreeze()
                # پچ برای ثبت پاسخ /start در cmd_start واقعی
                m_start_fake = SimpleNamespace(
                    reply_text=_ReplyMsg().reply_text,
                    chat_id=4388,
                )
                await wh_panel.handle_whisper_start_deeplink(
                    SimpleNamespace(effective_message=m_start_fake, effective_user=guest_u),
                    SimpleNamespace(bot=bot),
                    pk_inl,
                )
                assert await db.get_user(4388) is not None  # رکورد حداقلی ایجاد شد
                assert start_replies and "نجوا برای شما" in start_replies[-1]["text"]
                _assert_hygiene(start_replies[-1]["text"], start_replies[-1]["reply_markup"], "start_deeplink_pv")
                # کارت اینلاین اصلی باید ویرایش شده باشد و نام واقعی بدون @fresh_guest نمایش داده شود
                assert bot.edited_texts[-1]["inline_message_id"] == "INL_GUEST_9"
                assert "خوانده شد" in bot.edited_texts[-1]["text"]
                assert "Guest" in bot.edited_texts[-1]["text"]
                assert "@fresh_guest" not in bot.edited_texts[-1]["text"].lower()
                assert "(@fresh_guest)" not in bot.edited_texts[-1]["text"].lower()
                # target_telegram_id و target_name پر شده باشند (هم در نجوا هم در مخاطبین اخیر)
                w_locked = await db.get_whisper_by_key(pk_inl)
                assert w_locked.target_telegram_id == 4388 and w_locked.target_name == "Guest"
                recs_backfilled = await db.list_whisper_recent_recipients(4301)
                assert recs_backfilled and recs_backfilled[0]["target_name"] == "Guest"

                # حالا اگر کس دیگری یوزرنیم Fresh_Guest را بگیرد، رد می‌شود
                q_swap = _FakeQuery(f"wh:read:{pk_inl}", 4355, username="Fresh_Guest", first_name="Swapper")
                await wh_panel.cb_whisper_read(SimpleNamespace(callback_query=q_swap), SimpleNamespace(bot=bot))
                assert "برای تو نیست" in q_swap.answers[-1]["text"]

                # پاپ‌آپ لیست فضول‌ها <= 200 UTF-16 حتی با اسم‌های ایموجی‌دار
                q_sn_list = _FakeQuery(f"wh:snoop:{pk_grp}", 4301)
                await wh_panel.cb_whisper_snoop(SimpleNamespace(callback_query=q_sn_list), SimpleNamespace(bot=bot))
                sn_pop = q_sn_list.answers[-1]["text"]
                assert wh_panel._utf16_len(sn_pop) <= 195 and "فضول اول" in sn_pop

                # کلید ناموجود و دکمه legacy wh:r:
                q_miss = _FakeQuery("wh:read:NoSuchKey123", 4301)
                await wh_panel.cb_whisper_read(SimpleNamespace(callback_query=q_miss), SimpleNamespace(bot=bot))
                assert "منقضی" in q_miss.answers[-1]["text"]

                q_leg = _FakeQuery("wh:r:abcdef1234", 4301)
                await wh_panel.cb_whisper_legacy(SimpleNamespace(callback_query=q_leg), SimpleNamespace(bot=bot))
                assert q_leg.answers[-1]["text"] == "🔒 این پیام منقضی شده است."
            finally:
                await _teardown_temp_db(prev_dsn)

    asyncio.run(_run())


# ═══════════════════════════════════════════════════
# 7) انقضای خودکار ۱۲ساعته / ۳روزه (تنبل + زمان‌بند ساعتی)
# ═══════════════════════════════════════════════════


def test_whisper_auto_expiry_lazy_and_scheduler():
    async def _run():
        with tempfile.TemporaryDirectory() as tmp:
            prev_dsn, _ = await _setup_temp_db(tmp)
            try:
                u_s = await db.create_user(4401, "S", "s4401")
                now = datetime.now(timezone.utc)

                w_read_exp = await db.create_whisper_message(
                    sender_user_id=u_s["id"], sender_tg_id=4401, sender_name="S",
                    target_tg_id=4402, target_label="T", body="x", chat_id=-10011, message_id=10,
                )
                w_unread_exp = await db.create_whisper_message(
                    sender_user_id=u_s["id"], sender_tg_id=4401, sender_name="S",
                    target_tg_id=4402, target_label="T", body="x", inline_message_id="INL_EXP",
                )
                w_noloc = await db.create_whisper_message(
                    sender_user_id=u_s["id"], sender_tg_id=4401, sender_name="S",
                    target_tg_id=4402, target_label="T", body="x",
                )
                w_retry = await db.create_whisper_message(
                    sender_user_id=u_s["id"], sender_tg_id=4401, sender_name="S",
                    target_tg_id=4402, target_label="T", body="x", chat_id=-10012, message_id=11,
                )
                w_perm_err = await db.create_whisper_message(
                    sender_user_id=u_s["id"], sender_tg_id=4401, sender_name="S",
                    target_tg_id=4402, target_label="T", body="x", chat_id=-10013, message_id=12,
                )
                w_fresh = await db.create_whisper_message(
                    sender_user_id=u_s["id"], sender_tg_id=4401, sender_name="S",
                    target_tg_id=4402, target_label="T", body="x", chat_id=-10014, message_id=13,
                )

                async with db._session() as s:
                    await s.execute(update(WhisperMessage).where(WhisperMessage.public_key == w_read_exp.public_key).values(read_at=now - timedelta(hours=12, minutes=1)))
                    await s.execute(update(WhisperMessage).where(WhisperMessage.public_key == w_unread_exp.public_key).values(created_at=now - timedelta(days=3, minutes=5)))
                    await s.execute(update(WhisperMessage).where(WhisperMessage.public_key == w_noloc.public_key).values(created_at=now - timedelta(days=3, minutes=4)))
                    await s.execute(update(WhisperMessage).where(WhisperMessage.public_key == w_perm_err.public_key).values(created_at=now - timedelta(days=3, minutes=3)))
                    await s.execute(update(WhisperMessage).where(WhisperMessage.public_key == w_retry.public_key).values(created_at=now - timedelta(days=3, minutes=1)))
                    await s.execute(update(WhisperMessage).where(WhisperMessage.public_key == w_fresh.public_key).values(read_at=now - timedelta(hours=11, minutes=50)))

                # انقضای تنبل روی w_unread_exp نه، ابتدا بگذاریم scheduler با شرایط کنترل‌شده تست شود:
                class _BatchBot:
                    async def edit_message_text(self, text: str, **kwargs):
                        cid = kwargs.get("chat_id")
                        if cid == -10013:
                            raise BadRequest("Message to edit not found")
                        if cid == -10012:
                            raise RetryAfter(5)
                        return SimpleNamespace()

                res = await whisper_scheduler.run_expiry_tick(now_utc=now, bot=_BatchBot(), pace_seconds=0.0)
                assert res["expired_no_locator"] == 1
                assert res["expired_permanent_error"] == 1
                assert res["deferred_retry_after"] == 1
                assert (await db.get_whisper_by_key(w_noloc.public_key)).status == "expired"
                assert (await db.get_whisper_by_key(w_perm_err.public_key)).status == "expired"
                assert (await db.get_whisper_by_key(w_retry.public_key)).status == "active"  # در RetryAfter ذخیره باقی می‌ماند
                assert (await db.get_whisper_by_key(w_fresh.public_key)).status == "active"

                # انقضای تنبل هنگام کلیک روی w_retry پس از منقضی‌شدن
                bot_ok = _FakeBot()
                q_lazy = _FakeQuery(f"wh:snoop:{w_retry.public_key}", 4401)
                await wh_panel.cb_whisper_snoop(SimpleNamespace(callback_query=q_lazy), SimpleNamespace(bot=bot_ok))
                assert "منقضی" in q_lazy.answers[-1]["text"]
                assert (await db.get_whisper_by_key(w_retry.public_key)).status == "expired"
                assert bot_ok.edited_texts[-1]["text"] == "🔒 این نجوا منقضی شد."
            finally:
                await _teardown_temp_db(prev_dsn)

    asyncio.run(_run())


# ═══════════════════════════════════════════════════
# 8) اصلاحات UI/UX: راهنمای نجوا در راهنمای سریع + حذف پسوند (@username) از کارت‌ها
# ═══════════════════════════════════════════════════


def test_quick_guide_whisper_hint_and_no_username_on_whisper_cards():
    import bot.inline_games as ig_mod

    # ۱) تست کارت و رسید خواندن بدون پسوند (@Mew_blo)
    card_txt, card_kb = wh_panel.build_whisper_envelope(
        "-Darci",
        "Sari",
        "TestKey12345",
        target_telegram_id=9102,
        target_username="Mew_blo",
        target_name="Sari",
        is_read=True,
        snooper_count=2,
    )
    _assert_hygiene(card_txt, card_kb, "whisper_no_username_card")
    assert "-Darci" in card_txt and "Sari" in card_txt
    assert "Mew_blo" not in card_txt and "(@" not in card_txt
    assert "خوانده شد" in card_txt

    async def _run():
        with tempfile.TemporaryDirectory() as tmp:
            prev_dsn, _ = await _setup_temp_db(tmp)
            try:
                u = await db.create_user(4501, "-Darci", "darci_u")
                iq = _FakeIQ("", 4501, username="darci_u", first_name="-Darci")
                await ig_mod.inline_popup_launcher(
                    SimpleNamespace(inline_query=iq),
                    SimpleNamespace(bot=SimpleNamespace(username="selfer_pro_bot")),
                )
                hq = next((r for r in iq.results if r.id == "help_quick"), None)
                assert hq is not None
                hq_html = hq.input_message_content.message_text
                assert "🤫 <b>نجوا:</b> برای ارسال نجوا، متن پیام را تایپ کنید (و در صورت نیاز <code>@آیدی</code> بزنید)." in hq_html
                assert "🤫 نجوا: متن را تایپ کنید" in (hq.description or "")
                _assert_hygiene(hq_html, hq.reply_markup, "games_quick_guide_with_whisper")

                # ۲) تست انلاین به @Mew_blo ناشناس -> فالبک @Mew_blo -> پرشدن نام «Sari» هنگام خواندن توسط کاربر استارت‌کرده
                u_s = await db.create_user(4502, "SenderDarci", "darci_s")
                await db.update_user(4502, tier_slug="active")
                await db.set_global_feature_point_lock("whisper", False, 0)
                await db.create_user(4503, "Sari", "Mew_blo")
                entitlements.invalidate_all()

                iq_u = _FakeIQ("راز مهم برای ساری @Mew_blo", 4502, first_name="-Darci", username="darci_s")
                await wh_panel.inline_whisper_targeted(SimpleNamespace(inline_query=iq_u), SimpleNamespace(bot=None))
                pk_s = iq_u.results[0].id.split(":")[1]
                # پیش از خواندن، نام نمایشی ناشناس بود پس @Mew_blo نشان داده می‌شود
                assert "@Mew_blo" in iq_u.results[0].input_message_content.message_text

                bot = _FakeBot()
                q_sari = _FakeQuery(
                    f"wh:read:{pk_s}",
                    4503,
                    username="Mew_blo",
                    first_name="Sari",
                    inline_message_id="INL_SARI_1",
                )
                await wh_panel.cb_whisper_read(SimpleNamespace(callback_query=q_sari), SimpleNamespace(bot=bot))
                assert q_sari.answers[-1]["text"] == "راز مهم برای ساری"
                ed_txt = bot.edited_texts[-1]["text"]
                assert "Sari" in ed_txt and "-Darci" in ed_txt
                assert "Mew_blo" not in ed_txt and "(@" not in ed_txt
                assert "✅ توسط" in ed_txt and "خوانده شد" in ed_txt
                _assert_hygiene(ed_txt, bot.edited_texts[-1]["reply_markup"], "sari_edited_read_card")
            finally:
                await _teardown_temp_db(prev_dsn)

    asyncio.run(_run())
