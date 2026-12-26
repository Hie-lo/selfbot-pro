"""
تست‌های جامع فاز ۲۳: پیام ناشناس `.ناشناس` (`whisper`)
  • رجیستری، فروشگاه سطح ۲+ (۳۵۰ سکه) و مهاجرت idempotent `migration_v11_whisper`
  • ترتیب حیاتی حذف فوری دستور پیش از ارسال، تشخیص تاپیک فروم، و استخراج امن مخاطب
  • تحویل دوگانه (ارسال مستقیم ربات با تاپیک فروم و فالبک inline در گروه‌ها، فقط inline در PV، و rollback در شکست)
  • امنیت inline (`sender_tg_id` و عدم افشای متن) و خواندن منحصراً برای گیرنده (حتی ثبت‌نام‌نشده) + سقف ۱۹۰ UTF-16
  • کارت ویژه `sp:card:whisper`، محدودیت طول راهنما (`<= 3600` حتی برای ادمین) و بهداشت HTML/RTL فاز ۱۷
"""

from __future__ import annotations

import asyncio
from html.parser import HTMLParser
import json
import os
import pathlib
import re
import sys
import tempfile
from types import SimpleNamespace
import unicodedata

from sqlalchemy import select
from telegram.error import BadRequest, Forbidden
from telegram.ext import Application, InlineQueryHandler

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
import bot.special as SP  # noqa: E402
import bot.user_profile as UP  # noqa: E402
import bot.whisper_panel as wh_panel  # noqa: E402
from core import economy_config as eco_cfg, entitlements, loyalty, runtime  # noqa: E402
from core.feature_registry import FEATURES, feature_for_command, get_feature  # noqa: E402
from database import db  # noqa: E402
from database.models import GlobalFeatureFlag, LoyaltyTier, SystemSetting  # noqa: E402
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


async def _setup_temp_db(tmp_dir: str) -> str:
    entitlements.invalidate_all()
    prev_dsn = db.DB_DSN
    await db.close_db()
    db_path = os.path.join(tmp_dir, "phase23_whisper.db")
    db.DB_DSN = f"sqlite+aiosqlite:///{db_path}"
    await db.init_db()
    runtime.bot_username = "selfer_pro_bot"
    return prev_dsn


async def _teardown_temp_db(prev_dsn: str) -> None:
    await db.close_db()
    db.DB_DSN = prev_dsn
    entitlements.invalidate_all()
    runtime.bot = None
    runtime.notify_user = None


# ═══════════════════════════════════════════════════
# 1) رجیستری، فروشگاه، مهاجرت و راهنما
# ═══════════════════════════════════════════════════


def test_whisper_registry_shop_migration_and_help_limits():
    meta = get_feature("whisper")
    assert meta is not None
    assert meta.min_default_tier_order == 2
    assert eco_cfg.DEFAULT_FEATURE_POINT_LOCKS["whisper"] == 350

    # بررسی محدودیت طول راهنما (حتی در حالت ادمین <= 3600)
    all_keys = set(FEATURES.keys())
    cmds_user = H.section_text_for_user("commands", all_keys, is_admin=False)
    cmds_admin = H.section_text_for_user("commands", all_keys, is_admin=True)
    assert len(cmds_user) <= 3600
    assert len(cmds_admin) <= 3600
    assert ".نجوا" in cmds_user
    assert feature_for_command(".نجوا") == "whisper"
    assert H.command_feature_key(".نجوا") == "whisper"
    assert H.command_feature_key(".نجوا ‹متن›") == "whisper"
    _assert_hygiene(H.SECTIONS["user"]["text"], None, "help_user_section")

    async def _run():
        with tempfile.TemporaryDirectory() as tmp:
            prev_dsn = await _setup_temp_db(tmp)
            try:
                # L1 -> source="tier" و غیرقابل خرید در فروشگاه
                u1 = await db.create_user(3101, "StarterU", "u3101")
                det1 = await entitlements.get_feature_resolution_detail(u1["id"], "whisper")
                assert det1["allowed"] is False and det1["source"] == "tier"

                shop1_txt, shop1_kb = await UP.build_start_shop_view(u1["id"])
                shop1_cbs = [b.callback_data for row in shop1_kb.inline_keyboard for b in row if b.callback_data]
                assert not any("whisper" in c for c in shop1_cbs) and "نجوا" not in shop1_txt

                # L2 -> source="point_locked" با قیمت ۳۵۰ و قابل خرید در فروشگاه
                u2 = await db.create_user(3102, "ActiveU", "u3102")
                await db.update_user(3102, tier_slug="active")
                await loyalty.adjust_user_loyalty_points(u2["id"], 500)
                entitlements.invalidate_user(u2["id"])

                det2 = await entitlements.get_feature_resolution_detail(u2["id"], "whisper")
                assert det2["allowed"] is False and det2["source"] == "point_locked"
                assert det2["unlock_point_cost"] == 350

                shop2_txt, shop2_kb = await UP.build_start_shop_view(u2["id"])
                shop2_btns = [b for row in shop2_kb.inline_keyboard for b in row]
                assert any(b.callback_data and "whisper" in b.callback_data and "نجوا" in b.text for b in shop2_btns)

                # شبیه‌سازی دیتابیس قدیمی بدون whisper و تست migration_v11_whisper
                async with db._session() as s:
                    await s.execute(
                        SystemSetting.__table__.delete().where(SystemSetting.key == "migration_v11_whisper")
                    )
                    await s.execute(
                        GlobalFeatureFlag.__table__.delete().where(GlobalFeatureFlag.feature_key == "whisper")
                    )
                    tiers = list((await s.execute(select(LoyaltyTier))).scalars().all())
                    for tr in tiers:
                        fj = json.loads(tr.features_json or "{}")
                        fj.pop("whisper", None)
                        tr.features_json = json.dumps(fj)

                await db.init_db()
                flags = await db.get_global_feature_flag_details()
                assert flags["whisper"]["is_point_locked"] is True and flags["whisper"]["unlock_point_cost"] == 350
                by_order = {int(t["sort_order"]): t["features"] for t in await db.list_tiers()}
                assert by_order[1]["whisper"] is False
                assert all(by_order[o]["whisper"] is True for o in range(2, 7))
            finally:
                await _teardown_temp_db(prev_dsn)

    asyncio.run(_run())


# ═══════════════════════════════════════════════════
# 2) حذف فوری، تاپیک فروم، استخراج گیرنده و تحویل دوگانه
# ═══════════════════════════════════════════════════


class _FakeInlineResult:
    def __init__(self, query_obj):
        self._query_obj = query_obj

    async def click(self, chat_id: int, reply_to=None):
        self._query_obj.clicks.append((chat_id, reply_to))


class _FakeTelethonClient:
    def __init__(self, owner_id: int, owner_name: str, entities: dict | None = None) -> None:
        self.owner_id = owner_id
        self.owner_name = owner_name
        self.entities = dict(entities or {})
        self.call_log: list[str] = []
        self.inline_queries: list[tuple] = []
        self.clicks: list[tuple] = []
        self.me_messages: list[str] = []
        self.fail_inline: Exception | None = None
        self.handlers: list[tuple] = []

    def add_event_handler(self, cb, ev):
        self.handlers.append((cb, ev))

    def remove_event_handler(self, cb, ev):
        pass

    async def get_me(self):
        return SimpleNamespace(id=self.owner_id, first_name=self.owner_name, last_name="", username="owner_u")

    async def get_input_entity(self, target):
        return SimpleNamespace(peer=target)

    async def get_entity(self, target):
        self.call_log.append(f"get_entity:{target}")
        if target in self.entities:
            ent = self.entities[target]
            if isinstance(ent, Exception):
                raise ent
            return ent
        raise ValueError(f"Unknown entity: {target}")

    async def inline_query(self, peer, query: str, entity=None):
        self.call_log.append(f"inline_query:{query}")
        self.inline_queries.append((peer, query, entity))
        if self.fail_inline is not None:
            raise self.fail_inline
        return [_FakeInlineResult(self)]

    async def send_message(self, target, text: str, **kwargs):
        if target == "me":
            self.me_messages.append(text)
        return SimpleNamespace(id=999)


def _make_event(
    client: _FakeTelethonClient,
    text: str,
    *,
    chat_id: int = -100555,
    is_private: bool = False,
    reply_msg=None,
    is_reply: bool | None = None,
    reply_to_msg_id: int | None = None,
    reply_to_hdr=None,
):
    m = _CMD_RE.match(text)
    ev = SimpleNamespace(
        out=True,
        raw_text=text,
        chat_id=chat_id,
        is_private=is_private,
        is_reply=(reply_msg is not None) if is_reply is None else is_reply,
        reply_to_msg_id=reply_to_msg_id,
        message=SimpleNamespace(reply_to=reply_to_hdr),
        pattern_match=m,
    )

    async def _get_reply_message():
        client.call_log.append("get_reply_message")
        return reply_msg

    async def _delete():
        client.call_log.append("event.delete")

    async def _get_chat():
        return client.entities.get(chat_id)

    ev.get_reply_message = _get_reply_message
    ev.delete = _delete
    ev.get_chat = _get_chat
    return ev


def test_whisper_plugin_zero_linger_forum_topics_and_dual_delivery():
    async def _run():
        with tempfile.TemporaryDirectory() as tmp:
            prev_dsn = await _setup_temp_db(tmp)
            try:
                u_owner = await db.create_user(3201, "Darci", "darci")
                await db.update_user(3201, tier_slug="active")
                u_locked = await db.create_user(3202, "LockedU", "l3202")
                entitlements.invalidate_all()

                # ۱) کاربر فاقد دسترسی -> تریگر _require_entitlement
                c_lock = _FakeTelethonClient(3202, "LockedU")
                p_lock = WhisperPlugin(c_lock, u_locked["id"])
                trig = []

                async def _fake_req(event, fk=None, **kw):
                    trig.append(fk)
                    return False

                p_lock._require_entitlement = _fake_req
                ev_l = _make_event(c_lock, ".نجوا سلام", reply_to_msg_id=10, reply_msg=SimpleNamespace(sender_id=999))
                await p_lock._on_whisper_command(ev_l)
                assert trig == ["whisper"] and not c_lock.call_log

                # آزادسازی whisper برای تست ارسال
                await db.set_global_feature_point_lock("whisper", False, 0)
                entitlements.invalidate_user(u_owner["id"])

                target_user = SimpleNamespace(id=4401, first_name="ᵗ𝑴𝒆𝒘ᵗ", last_name="", username="ali_x", bot=False)
                bot_target = SimpleNamespace(id=4402, first_name="SomeBot", username="mybot", bot=True)
                chan_target = SimpleNamespace(id=10998877, title="NewsChan", username="newsch", broadcast=True)
                grp_target = SimpleNamespace(id=20998877, title="PubGroup", username="pubgrp", participants_count=50)

                client = _FakeTelethonClient(
                    3201,
                    "Darci",
                    entities={
                        "@ali_x": target_user,
                        "@mybot": bot_target,
                        "@newsch": chan_target,
                        "@pubgrp": grp_target,
                        4401: target_user,
                    },
                )
                plugin = WhisperPlugin(client, u_owner["id"])
                await plugin.start()

                bot_sent: list[dict] = []
                pv_notices: list[str] = []

                async def _notify_user(tg_id: int, text: str) -> bool:
                    pv_notices.append(text)
                    return True

                async def _bot_send(**kwargs):
                    client.call_log.append("bot.send_message")
                    bot_sent.append(kwargs)
                    return SimpleNamespace(message_id=777)

                runtime.notify_user = _notify_user
                runtime.bot = SimpleNamespace(username="selfer_pro_bot", send_message=_bot_send)

                # ۲) ریپلای در گروه با حضور ربات در تاپیک فروم:
                # دستور باید پیش از bot.send_message حذف شود + message_thread_id حفظ گردد + صفر کوئری inline!
                async def _reply_sender():
                    return target_user

                reply_m = SimpleNamespace(sender_id=4401, fwd_from=None, action=None, get_sender=_reply_sender)
                forum_hdr = SimpleNamespace(forum_topic=True, reply_to_top_id=55)
                ev_grp = _make_event(
                    client,
                    ".نجوا سلام علی مخفی",
                    chat_id=-100555,
                    is_private=False,
                    reply_msg=reply_m,
                    is_reply=True,
                    reply_to_msg_id=88,
                    reply_to_hdr=forum_hdr,
                )
                await plugin._on_whisper_command(ev_grp)
                assert client.call_log.index("event.delete") < client.call_log.index("bot.send_message")
                assert not client.inline_queries
                assert len(bot_sent) == 1
                assert bot_sent[-1]["message_thread_id"] == 55
                assert bot_sent[-1]["reply_parameters"].message_id == 88
                _assert_hygiene(bot_sent[-1]["text"], bot_sent[-1]["reply_markup"], "envelope_bot_direct")
                assert "سلام علی مخفی" not in bot_sent[-1]["text"]

                # ۳) ریشه تاپیک فروم بدون ریپلای واقعی کاربر:
                # نباید get_reply_message() صدا زده شود، @ali_x را می‌گیرد و reply_parameters=None با thread=42 می‌فرستد!
                client.call_log.clear()
                bot_sent.clear()
                topic_root_hdr = SimpleNamespace(forum_topic=True, reply_to_top_id=None)
                ev_topic = _make_event(
                    client,
                    ".نجوا خط اول\nخط دوم @ali_x",
                    chat_id=-100555,
                    is_private=False,
                    reply_msg=SimpleNamespace(sender_id=999999),  # هرگز نباید خوانده شود!
                    is_reply=True,
                    reply_to_msg_id=42,
                    reply_to_hdr=topic_root_hdr,
                )
                await plugin._on_whisper_command(ev_topic)
                assert "get_reply_message" not in client.call_log
                assert bot_sent[-1]["message_thread_id"] == 42
                assert "reply_parameters" not in bot_sent[-1]
                cb = bot_sent[-1]["reply_markup"].inline_keyboard[0][0].callback_data
                tok_multi = cb.split(":")[2]
                wh_multi = await db.get_whisper_by_token(tok_multi)
                assert wh_multi is not None and wh_multi.body == "خط اول\nخط دوم" and wh_multi.target_tg_id == 4401

                # ۴) کلمه فارسی عادی بدون ریپلای نباید get_entity("سلام") بزند!
                client.call_log.clear()
                pv_notices.clear()
                ev_plain = _make_event(client, ".نجوا سلام خوبی", chat_id=-100555, is_private=False)
                await plugin._on_whisper_command(ev_plain)
                assert not any(c.startswith("get_entity") for c in client.call_log)
                assert len(pv_notices) == 1 and "راهنمای" in pv_notices[-1]

                # ۵) رد هدف ربات، کانال، گروه، فوروارد حریم خصوصی، متن > ۳۵۰۰ کاراکتر
                for bad_cmd in (
                    ".نجوا سلام @mybot",
                    ".نجوا سلام @newsch",
                    ".نجوا سلام @pubgrp",
                    ".نجوا " + ("الف" * 3501) + " @ali_x",
                ):
                    pv_notices.clear()
                    bot_sent.clear()
                    ev_bad = _make_event(client, bad_cmd, chat_id=-100555, is_private=False)
                    await plugin._on_whisper_command(ev_bad)
                    assert not bot_sent and len(pv_notices) == 1

                # فوروارد با حریم خصوصی مخفی در پیام‌های ذخیره‌شده
                pv_notices.clear()
                fwd_priv = SimpleNamespace(
                    sender_id=3201,
                    fwd_from=SimpleNamespace(from_id=None, from_name="Hidden"),
                    action=None,
                )
                ev_fwd = _make_event(client, ".نجوا متن", chat_id=3201, is_private=True, reply_msg=fwd_priv, reply_to_msg_id=12)
                await plugin._on_whisper_command(ev_fwd)
                assert len(pv_notices) == 1 and "حریم خصوصی" in pv_notices[-1]

                # ۶) گروه بدون عضویت ربات (bot.send_message -> Forbidden) -> فالبک inline
                async def _bot_forbidden(**kwargs):
                    raise Forbidden("Bot is not a member")

                runtime.bot = SimpleNamespace(username="selfer_pro_bot", send_message=_bot_forbidden)
                client.inline_queries.clear()
                client.clicks.clear()
                ev_fb = _make_event(client, ".نجوا سلام پنهان @ali_x", chat_id=-100777, is_private=False)
                await plugin._on_whisper_command(ev_fb)
                assert len(client.inline_queries) == 1 and client.inline_queries[0][1].startswith("wh:")
                assert client.clicks[-1][0] == -100777

                # ۷) ارسال در PV -> هرگز bot.send_message صدا نمی‌زند و مستقیم inline می‌فرستد
                bot_pv_calls = []

                async def _bot_should_not_run(**kwargs):
                    bot_pv_calls.append(kwargs)

                runtime.bot = SimpleNamespace(username="selfer_pro_bot", send_message=_bot_should_not_run)
                client.inline_queries.clear()
                ev_pv = _make_event(client, ".نجوا سلام خصوصی", chat_id=4401, is_private=True)
                await plugin._on_whisper_command(ev_pv)
                assert not bot_pv_calls
                assert len(client.inline_queries) == 1 and client.clicks[-1][0] == 4401

                # ۸) شکست هر دو مسیر تحویل -> rollback کامل سطر از DB + خطای انسانی در PV
                runtime.bot = SimpleNamespace(username="selfer_pro_bot", send_message=_bot_forbidden)
                client.fail_inline = RuntimeError("You can't use inline bots in this chat")
                pv_notices.clear()
                ev_fail = _make_event(client, ".نجوا متن شکست @ali_x", chat_id=-100888, is_private=False)
                await plugin._on_whisper_command(ev_fail)
                assert len(pv_notices) == 1 and "inline" not in pv_notices[-1].lower()
                # تمام پیام‌های ذخیره‌شده قبلی (tok_multi، tok_fb، tok_pv) هستند ولی «متن شکست» رول‌بک شده است
                async with db._session() as s:
                    rows = (await s.execute(select(db.WhisperMessage))).scalars().all()
                    assert all(r.body != "متن شکست" for r in rows)
            finally:
                await _teardown_temp_db(prev_dsn)

    asyncio.run(_run())


# ═══════════════════════════════════════════════════
# 3) امنیت خواندن، اینلاین، کاراکتر UTF-16، کارت ویژه و ترتیب هندلر
# ═══════════════════════════════════════════════════


class _FakeIQ:
    def __init__(self, query: str, user_id: int) -> None:
        self.query = query
        self.from_user = SimpleNamespace(id=user_id, first_name="U", last_name="", username="")
        self.results = None
        self.kwargs = None

    async def answer(self, results, **kwargs):
        self.results = list(results)
        self.kwargs = kwargs


class _FakeQuery:
    def __init__(self, data: str, user_id: int) -> None:
        self.data = data
        self.from_user = SimpleNamespace(id=user_id, first_name="Reader", last_name="", username="")
        self.message = None
        self.answers: list[tuple[str, bool]] = []
        self.edits: list[tuple[str, object]] = []
        self.raise_bad_popup: bool = False

    async def answer(self, text: str = "", show_alert: bool = False, url: str | None = None):
        if self.raise_bad_popup and len(text) > 10 and "به پی‌وی" not in text:
            self.raise_bad_popup = False
            raise BadRequest("Text is too long")
        self.answers.append((str(url or text or ""), bool(show_alert)))

    async def edit_message_text(self, text: str, reply_markup=None, **kwargs):
        self.edits.append((text, reply_markup))


def test_inline_security_target_only_read_utf16_and_special_card():
    # بررسی ترتیب InlineQueryHandler در handlers.py (inline_whisper حتماً قبل از inline_popup_launcher)
    app = Application.builder().token("1:x").build()
    handlers.register_handlers(app)
    iq_names = [
        getattr(h.callback, "__name__", "")
        for h in app.handlers[0]
        if isinstance(h, InlineQueryHandler)
    ]
    assert "inline_whisper" in iq_names and "inline_popup_launcher" in iq_names
    assert iq_names.index("inline_whisper") < iq_names.index("inline_popup_launcher")

    async def _run():
        with tempfile.TemporaryDirectory() as tmp:
            prev_dsn = await _setup_temp_db(tmp)
            try:
                u_sender = await db.create_user(3301, "Darci", "darci")
                await db.update_user(3301, tier_slug="active")
                # گیرنده ۹۹۹۹۹۹ اصلاً در جدول users ثبت‌نام نکرده است!
                w_short = await db.create_whisper_message(
                    sender_user_id=u_sender["id"],
                    sender_tg_id=3301,
                    sender_name="Darci",
                    target_tg_id=999999,
                    target_label="ᵗ𝑴𝒆𝒘ᵗ",
                    body="راز کوتاه <script>!",
                )
                w_emoji = await db.create_whisper_message(
                    sender_user_id=u_sender["id"],
                    sender_tg_id=3301,
                    sender_name="Darci",
                    target_tg_id=999999,
                    target_label="ᵗ𝑴𝒆𝒘ᵗ",
                    body=("🔥" * 100) + "\n<script>alert(1)</script> سلام",  # len_utf16 > 200
                )
                w_popup_fail = await db.create_whisper_message(
                    sender_user_id=u_sender["id"],
                    sender_tg_id=3301,
                    sender_name="Darci",
                    target_tg_id=999999,
                    target_label="ᵗ𝑴𝒆𝒘ᵗ",
                    body="متن عادی اما ردشده در پاپ‌آپ",
                )

                # ۱) inline_whisper فقط به فرستنده پاسخ می‌دهد و هرگز body را در پاکت نمی‌گذارد
                iq_stranger = _FakeIQ(f"wh:{w_short.token}", 888888)
                await wh_panel.inline_whisper(SimpleNamespace(inline_query=iq_stranger), SimpleNamespace(bot=None))
                assert iq_stranger.results == [] and iq_stranger.kwargs == {"cache_time": 0, "is_personal": True}

                iq_ok = _FakeIQ(f"wh:{w_short.token}", 3301)
                await wh_panel.inline_whisper(SimpleNamespace(inline_query=iq_ok), SimpleNamespace(bot=None))
                assert len(iq_ok.results) == 1 and iq_ok.kwargs == {"cache_time": 0, "is_personal": True}
                env_html = iq_ok.results[0].input_message_content.message_text
                assert "راز کوتاه" not in env_html
                _assert_hygiene(env_html, iq_ok.results[0].reply_markup, "inline_envelope_ltr_fancy")

                # ۲) غریبه هنگام خواندن رد و فضول ثبت می‌شود؛ خود فرستنده پیش‌نمایش را می‌بیند
                q_no = _FakeQuery(f"wh:read:{w_short.token}", 888888)
                await wh_panel.cb_whisper_read(SimpleNamespace(callback_query=q_no), SimpleNamespace(bot=None))
                assert q_no.answers[-1] == ("🚫 این نجوا برای تو نیست! اسمت تو لیست فضول‌ها ثبت شد 👀", True)

                q_sender = _FakeQuery(f"wh:read:{w_short.token}", 3301)
                await wh_panel.cb_whisper_read(SimpleNamespace(callback_query=q_sender), SimpleNamespace(bot=None))
                assert q_sender.answers[-1] == ("راز کوتاه <script>!", True)

                # ۳) گیرنده‌ی ثبت‌نام‌نشده به /start wh_<key> هدایت می‌شود؛ گیرنده استارت‌شده پیام کوتاه را مستقیم می‌خواند
                q_unstarted = _FakeQuery(f"wh:read:{w_short.token}", 999999)
                await wh_panel.cb_whisper_read(SimpleNamespace(callback_query=q_unstarted), SimpleNamespace(bot=None))
                assert "start=wh_" in q_unstarted.answers[-1][0] and q_unstarted.answers[-1][1] is False

                await db.create_user(999999, "Target", "t999")
                q_ok = _FakeQuery(f"wh:read:{w_short.token}", 999999)
                await wh_panel.cb_whisper_read(SimpleNamespace(callback_query=q_ok), SimpleNamespace(bot=None))
                assert q_ok.answers[-1] == ("راز کوتاه <script>!", True)
                assert (await db.get_whisper_by_token(w_short.token)).read_count == 1

                # ۴) پیام ایموجی‌دار (len > 195 در UTF-16) به پی‌وی ربات می‌رود + بهداشت HTML/RTL کارت پی‌وی
                pv_delivered: list[dict] = []

                class _PvBot:
                    username = "selfer_pro_bot"

                    async def send_message(self, chat_id: int, text: str, **kwargs):
                        pv_delivered.append({"chat_id": chat_id, "text": text, **kwargs})

                q_em = _FakeQuery(f"wh:read:{w_emoji.token}", 999999)
                await wh_panel.cb_whisper_read(SimpleNamespace(callback_query=q_em), SimpleNamespace(bot=_PvBot()))
                assert len(pv_delivered) == 1 and pv_delivered[0]["chat_id"] == 999999
                assert "&lt;script&gt;" in pv_delivered[0]["text"]
                _assert_hygiene(pv_delivered[0]["text"], None, "pv_whisper_delivery")
                assert "متن کامل در پی‌وی ارسال شد" in q_em.answers[-1][0]

                # ۵) fallback به PV وقتی query.answer BadRequest بدهد
                q_br = _FakeQuery(f"wh:read:{w_popup_fail.token}", 999999)
                q_br.raise_bad_popup = True
                await wh_panel.cb_whisper_read(SimpleNamespace(callback_query=q_br), SimpleNamespace(bot=_PvBot()))
                assert len(pv_delivered) == 2 and "متن کامل در پی‌وی ارسال شد" in q_br.answers[-1][0]

                # ۶) اگر PV مسدود باشد (Forbidden) به لینک استارت ربات هدایت شود
                class _PvForbidden:
                    username = "selfer_pro_bot"

                    async def send_message(self, chat_id: int, text: str, **kwargs):
                        raise Forbidden("bot was blocked by user")

                q_forb = _FakeQuery(f"wh:read:{w_emoji.token}", 999999)
                await wh_panel.cb_whisper_read(SimpleNamespace(callback_query=q_forb), SimpleNamespace(bot=_PvForbidden()))
                assert "start=wh_" in q_forb.answers[-1][0] and q_forb.answers[-1][1] is False

                # ۷) کارت ویژه sp:card:whisper در دو حالت قفل و فعال
                q_sp1 = _FakeQuery("sp:card:whisper", 3301)
                await SP.route_special_callbacks(SimpleNamespace(callback_query=q_sp1, effective_user=q_sp1.from_user), SimpleNamespace())
                _assert_hygiene(q_sp1.edits[-1][0], q_sp1.edits[-1][1], "sp_card_whisper_locked")
                assert "up:shop" in [b.callback_data for row in q_sp1.edits[-1][1].inline_keyboard for b in row if b.callback_data]

                await db.set_global_feature_point_lock("whisper", False, 0)
                entitlements.invalidate_user(u_sender["id"])
                q_sp2 = _FakeQuery("sp:card:whisper", 3301)
                await SP.route_special_callbacks(SimpleNamespace(callback_query=q_sp2, effective_user=q_sp2.from_user), SimpleNamespace())
                _assert_hygiene(q_sp2.edits[-1][0], q_sp2.edits[-1][1], "sp_card_whisper_active")
                assert "hlp:user:0" in [b.callback_data for row in q_sp2.edits[-1][1].inline_keyboard for b in row if b.callback_data]
            finally:
                await _teardown_temp_db(prev_dsn)

    asyncio.run(_run())
