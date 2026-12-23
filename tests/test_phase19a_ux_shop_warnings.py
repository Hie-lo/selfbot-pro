"""
Phase 19A Comprehensive Test Suite:
  1. Unlimited monthly profile referral completions + deduplicated Tehran-day >10/day admin spike alert + zero X/0 leakage
  2. Unified "پروفایل من" (pf:open moved inside profile_kb as 🪪 اطلاعات کاربری) + main-menu 🛒 فروشگاه (up:shop)
  3. Safe photo-to-text transition in bot/profile_editor.py::_safe_edit + /start shop, /start shop_<key>, /start profile deep links
  4. Stateless ^lock:<feature_key> InlineQueryHandler registered BEFORE inline games/popup launcher + Phase 17 HTML & BiDi hygiene
  5. Centralized BasePlugin._require_entitlement + require_entitlement_for_client (5s cooldown, inline click->delete, fallback+DM, 15s auto-delete outside Saved Messages)
  6. AST/source audit proving explicit outgoing dot-commands use _require_entitlement / require_entitlement_for_client while passive listeners/loops/panel stay silent
"""

from __future__ import annotations

import asyncio
import html
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from html.parser import HTMLParser
from types import SimpleNamespace

import pytest
from telegram import Update
from telegram.error import BadRequest
from telegram.ext import ApplicationBuilder, InlineQueryHandler

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ.setdefault("BOT_TOKEN", "123456:TESTTOKEN")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "test_hash")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")

from bot import handlers as handlers_mod  # noqa: E402
from bot import keyboards as kb_mod  # noqa: E402
from bot import profile_editor as pe  # noqa: E402
from bot import user_profile as up_mod  # noqa: E402
from core import entitlements, loyalty, runtime  # noqa: E402
from database import db  # noqa: E402
from plugins.ai_prompt import AIPromptPlugin, _PROMPT_RE  # noqa: E402
from plugins.ai_reply import AiReplyPlugin  # noqa: E402
from plugins.base import (  # noqa: E402
    _AUTO_DELETE_TASKS,
    _LOCK_WARN_COOLDOWN,
    _reset_entitlement_warning_state,
)
from plugins.dice import DicePlugin  # noqa: E402


class _TagBalanceChecker(HTMLParser):
    _ALLOWED = {"b", "strong", "i", "em", "u", "ins", "s", "strike", "del", "span", "tg-spoiler", "a", "code", "pre", "blockquote"}

    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.stack: list[str] = []
        self.bad: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag not in self._ALLOWED:
            self.bad.append(f"disallowed<{tag}>")
        self.stack.append(tag)

    def handle_endtag(self, tag):
        if not self.stack or self.stack[-1] != tag:
            self.bad.append(f"mismatch</{tag}>")
        elif self.stack:
            self.stack.pop()


def _assert_phase17_html_clean(text: str, label: str = "") -> None:
    lower = text.lower()
    for bad in ("<br", "</br", "<p>", "</p>", "<div", "<ul", "<li", "<hr", "&nbsp;", "&mdash;"):
        assert bad not in lower, f"[{label}] invalid HTML artifact {bad!r} in:\n{text}"
    chk = _TagBalanceChecker()
    chk.feed(text)
    assert not chk.bad and not chk.stack, f"[{label}] HTML parse mismatch {chk.bad} stack={chk.stack}"


class _FakeBot:
    def __init__(self, username: str = "selfer_pro_bot"):
        self.username = username
        self.sent: list[dict] = []

    async def send_message(self, chat_id: int, text: str, **kwargs):
        self.sent.append({"chat_id": chat_id, "text": text, **kwargs})
        return SimpleNamespace(message_id=900 + len(self.sent))


class _FakeQuery:
    def __init__(self, data: str, tg_id: int, first_name: str = "User", *, has_text: bool = True):
        self.data = data
        self.from_user = SimpleNamespace(id=tg_id, first_name=first_name, username=f"u{tg_id}")
        self.answers: list[tuple] = []
        self.edits: list[tuple] = []
        self.deleted_msg = False
        self._has_text = has_text
        msg_obj = self

        class _Msg:
            chat = SimpleNamespace(id=tg_id)

            async def delete(self_m):
                msg_obj.deleted_msg = True

            async def reply_text(self_m, text, **kw):
                msg_obj.edits.append((text, kw.get("reply_markup"), kw))

        self.message = _Msg()

    async def answer(self, text: str | None = None, show_alert: bool = False):
        self.answers.append((text, show_alert))

    async def edit_message_text(self, text: str, reply_markup=None, **kwargs):
        if not self._has_text:
            raise BadRequest("There is no text in the message to edit")
        self.edits.append((text, reply_markup, kwargs))


class _FakeInlineQuery:
    def __init__(self, query_str: str, tg_id: int, first_name: str = "Tester"):
        self.query = query_str
        self.from_user = SimpleNamespace(id=tg_id, first_name=first_name, username=f"u{tg_id}")
        self.answered: list[tuple] = []

    async def answer(self, results, **kwargs):
        self.answered.append((list(results), kwargs))


class _FakeSelfbotClient:
    def __init__(self, my_id: int = 8001, *, inline_ok: bool = True):
        self.my_id = my_id
        self.inline_ok = inline_ok
        self.handlers: list[tuple] = []
        self.inline_queries: list[tuple] = []
        self.clicked: list[tuple] = []
        self.sent: list[tuple] = []
        self.deleted_msgs: list[tuple] = []
        self.events_order: list[str] = []

    def add_event_handler(self, fn, ev):
        self.handlers.append((fn, ev))

    def remove_event_handler(self, fn, ev):
        pass

    async def get_me(self):
        return SimpleNamespace(id=self.my_id, first_name="Owner", username="owner")

    async def get_input_entity(self, target):
        return f"peer:{target}"

    async def inline_query(self, peer, query, entity=None):
        self.inline_queries.append((peer, query, entity))
        self.events_order.append("inline_query")
        if not self.inline_ok:
            raise RuntimeError("BotInlineDisabledError")
        client_ref = self

        class _SentMsg:
            id = 555

            async def delete(self):
                client_ref.deleted_msgs.append((entity, 555))

        class _Res:
            async def click(self, chat_id, **kw):
                client_ref.events_order.append("click")
                client_ref.clicked.append((chat_id, query, kw))
                return _SentMsg()

        return [_Res()]

    async def send_message(self, chat_id, text="", **kwargs):
        self.sent.append((chat_id, text, kwargs))
        return SimpleNamespace(id=700 + len(self.sent), chat_id=chat_id)

    async def delete_messages(self, chat_id, ids):
        for mid in ids:
            self.deleted_msgs.append((chat_id, mid))


class _FakeCmdEvent:
    def __init__(self, raw_text: str, *, pattern=None, chat_id: int = -100123456, out: bool = True, client=None):
        self.out = out
        self.chat_id = chat_id
        self.raw_text = raw_text
        self.is_private = chat_id > 0
        self.is_reply = False
        self.reply_to_msg_id = None
        self.edits: list[tuple] = []
        self.deleted = False
        self._client = client
        self.message = SimpleNamespace(id=77, text=raw_text, raw_text=raw_text)
        if isinstance(pattern, str):
            self.pattern_match = re.match(pattern, raw_text)
        elif pattern is not None:
            self.pattern_match = pattern.match(raw_text)
        else:
            self.pattern_match = None

    async def edit(self, text, **kwargs):
        self.edits.append((text, kwargs))

    async def delete(self):
        if self._client is not None:
            self._client.events_order.append("event_delete")
        self.deleted = True
        if self._client is not None:
            self._client.deleted_msgs.append((self.chat_id, self.message.id))


@pytest.fixture(autouse=True)
def _isolate_db_and_ram():
    orig_dsn = db.DB_DSN
    orig_bot = runtime.bot
    orig_uname = runtime.bot_username
    tmpdir = tempfile.TemporaryDirectory()
    db_file = os.path.join(tmpdir.name, "phase19a.db")
    db.DB_DSN = f"sqlite+aiosqlite:///{db_file.replace(os.sep, '/')}"

    async def _setup():
        await db.close_db()
        await db.init_db()
        entitlements.invalidate_all()
        loyalty._reset_referral_spike_tracker()
        _reset_entitlement_warning_state()

    asyncio.run(_setup())
    yield db_file
    asyncio.run(db.close_db())
    entitlements.invalidate_all()
    loyalty._reset_referral_spike_tracker()
    _reset_entitlement_warning_state()
    runtime.bot = orig_bot
    runtime.bot_username = orig_uname
    db.DB_DSN = orig_dsn
    tmpdir.cleanup()


async def _fill_profile(uid: int, nick: str = "کاربر"):
    await loyalty.change_user_gender(uid, "male")
    await db.update_user_profile(
        uid,
        age=24,
        province="تهران",
        photo_file_id="AgAC_VALID_PHOTO_19A",
        nickname=nick,
    )


def test_unlimited_referrals_spike_alert_and_no_slash_zero():
    async def run():
        assert loyalty.REFERRAL_PROFILE_MONTHLY_CAP == 0
        await db.create_user(42, "Admin", "adm")
        ref = await db.create_user(9001, "معرف", "ref_main")
        bot = _FakeBot()
        jan = datetime(2026, 4, 10, 12, 0, tzinfo=timezone.utc)

        for idx in range(1, 13):
            inv = await db.create_user(9100 + idx, f"دعوت{idx}", f"inv{idx}")
            assert await db.bind_user_referrer(inv["id"], ref["id"]) is True
            await _fill_profile(inv["id"], f"دوست{idx}")
            res = await loyalty.claim_profile_completion_bonus(inv["id"], now_utc=jan)
            assert res["awarded"] == 150
            assert res["referrer_awarded"] == 50
            assert res["referrer_reason"] == "awarded"
            assert res["referrer_month_used"] == idx
            assert res["referrer_month_cap"] == 0
            if idx <= 10:
                assert res["admin_spike_alert"] is False
            elif idx == 11:
                assert res["admin_spike_alert"] is True
            else:
                assert res["admin_spike_alert"] is False  # deduped same referrer + Tehran day

        assert (await db.get_user_by_id(ref["id"]))["loyalty_points"] == 12 * 50

        # _maybe_claim_bonus_banner sends 1 spike alert to admin on 11th completion and "نامحدود" in DM
        loyalty._reset_referral_spike_tracker()
        for idx in range(20, 32):
            inv = await db.create_user(9200 + idx, f"دعوت{idx}", f"invb{idx}")
            assert await db.bind_user_referrer(inv["id"], ref["id"]) is True
            await _fill_profile(inv["id"], f"کاربر{idx}")
            await pe._maybe_claim_bonus_banner(inv["id"], bot=bot)

        admin_alerts = [m for m in bot.sent if m["chat_id"] == 42]
        assert len(admin_alerts) == 1
        assert "رشد ناگهانی" in admin_alerts[0]["text"]
        ref_dms = [m for m in bot.sent if m["chat_id"] == 9001]
        assert len(ref_dms) == 12
        for m in ref_dms:
            assert "/0" not in m["text"] and "نامحدود" in m["text"]
            _assert_phase17_html_clean(m["text"], "referrer_dm")

        # up:ref shows نامحدود and NEVER X/0 or ۵ نفر
        q_ref = _FakeQuery("up:ref", 9001)
        await up_mod.cb_user_profile_actions(
            SimpleNamespace(callback_query=q_ref, effective_user=q_ref.from_user),
            SimpleNamespace(bot=bot, user_data={}),
        )
        ref_txt = q_ref.edits[-1][0]
        assert "نامحدود" in ref_txt and "/0" not in ref_txt and "۵ نفر" not in ref_txt
        _assert_phase17_html_clean(ref_txt, "up:ref")

    asyncio.run(run())


def test_unified_profile_main_menu_shop_photo_fix_and_deeplinks():
    async def run():
        await db.create_user(42, "Admin", "adm")
        usr = await db.create_user(9301, "رضا", "reza")
        uid = usr["id"]

        # Main menu: has user_profile & up:shop; NEVER has pf:open
        for has_acc in (False, True):
            for is_adm in (False, True):
                mk = kb_mod.main_menu_kb(has_acc, is_admin=is_adm, allowed_features={"panel"})
                cbs = [b.callback_data for row in mk.inline_keyboard for b in row]
                labels = [b.text for row in mk.inline_keyboard for b in row]
                assert "user_profile" in cbs and "up:shop" in cbs
                assert "pf:open" not in cbs
                assert not any("پروفایل کاربری" in lb for lb in labels)

        # profile_kb: has pf:open ("🪪 اطلاعات کاربری"), NEVER has up:shop
        pk = up_mod.profile_kb(claimable_missions_count=1, purchasable_count=2)
        pk_btns = {b.callback_data: b.text for row in pk.inline_keyboard for b in row}
        assert "pf:open" in pk_btns and "اطلاعات کاربری" in pk_btns["pf:open"]
        assert "up:shop" not in pk_btns

        # profile editor view has new title and up:home back button
        pe_txt, pe_kb = pe.render_profile_editor_view(usr)
        assert "اطلاعات کاربری و پروفایل چت" in pe_txt
        _assert_phase17_html_clean(pe_txt, "profile_editor")
        pe_cbs = [b.callback_data for row in pe_kb.inline_keyboard for b in row]
        assert "up:home" in pe_cbs and "back_main" in pe_cbs

        # Photo-to-text transition on pf:open safely deletes photo and sends text without raising BadRequest
        bot = _FakeBot()
        q_photo = _FakeQuery("pf:open", 9301, has_text=False)
        await pe.cb_profile_editor(
            SimpleNamespace(callback_query=q_photo, effective_user=q_photo.from_user),
            SimpleNamespace(bot=bot, user_data={}),
        )
        assert q_photo.deleted_msg is True
        assert any(m["chat_id"] == 9301 and "اطلاعات کاربری و پروفایل چت" in m["text"] for m in bot.sent)

        # /start shop, /start shop_<key>, /start profile deep-links
        await db.set_global_feature_point_lock("dice", True, 50)
        await loyalty.adjust_user_loyalty_points(uid, 200)
        replies: list[tuple] = []

        async def _reply_text(text, **kw):
            replies.append((text, kw))

        # 1) /start shop -> shows shop view cleanly, bypasses onboarding
        await handlers_mod.cmd_start(
            SimpleNamespace(
                effective_user=SimpleNamespace(id=9301, first_name="رضا", username="reza"),
                message=SimpleNamespace(reply_text=_reply_text),
            ),
            SimpleNamespace(args=["shop"], user_data={}),
        )
        assert "فروشگاه سکه" in replies[-1][0]
        _assert_phase17_html_clean(replies[-1][0], "/start shop")

        # 2) /start shop_dice -> valid point_locked & affordable -> confirm up:buyc:dice
        await handlers_mod.cmd_start(
            SimpleNamespace(
                effective_user=SimpleNamespace(id=9301, first_name="رضا", username="reza"),
                message=SimpleNamespace(reply_text=_reply_text),
            ),
            SimpleNamespace(args=["shop_dice"], user_data={}),
        )
        assert "تایید خرید قابلیت" in replies[-1][0]
        assert "up:buyc:dice" in str(replies[-1][1]["reply_markup"])
        _assert_phase17_html_clean(replies[-1][0], "/start shop_dice")

        # 3) /start shop_dice with shortfall -> shows shortfall & up:missions button
        await loyalty.adjust_user_loyalty_points(uid, -190)  # balance = 10 < 50
        await handlers_mod.cmd_start(
            SimpleNamespace(
                effective_user=SimpleNamespace(id=9301, first_name="رضا", username="reza"),
                message=SimpleNamespace(reply_text=_reply_text),
            ),
            SimpleNamespace(args=["shop_dice"], user_data={}),
        )
        assert "کمبود سکه" in replies[-1][0] and "up:missions" in str(replies[-1][1]["reply_markup"])

        # 4) Invalid/already-owned/admin feature /start shop_emoji_id -> safe fallback to shop list
        await handlers_mod.cmd_start(
            SimpleNamespace(
                effective_user=SimpleNamespace(id=9301, first_name="رضا", username="reza"),
                message=SimpleNamespace(reply_text=_reply_text),
            ),
            SimpleNamespace(args=["shop_emoji_id"], user_data={}),
        )
        assert "فروشگاه سکه" in replies[-1][0] and "up:buyc:emoji_id" not in str(replies[-1][1]["reply_markup"])

        # 5) /start profile -> renders user profile
        await handlers_mod.cmd_start(
            SimpleNamespace(
                effective_user=SimpleNamespace(id=9301, first_name="رضا", username="reza"),
                message=SimpleNamespace(reply_text=_reply_text),
            ),
            SimpleNamespace(args=["profile"], user_data={}),
        )
        assert "pf:open" in str(replies[-1][1]["reply_markup"])

        # 6) Banned user cannot access /start shop
        await db.update_user(9301, is_banned=True)
        before_cnt = len(replies)
        await handlers_mod.cmd_start(
            SimpleNamespace(
                effective_user=SimpleNamespace(id=9301, first_name="رضا", username="reza"),
                message=SimpleNamespace(reply_text=_reply_text),
            ),
            SimpleNamespace(args=["shop"], user_data={}),
        )
        assert len(replies) == before_cnt

    asyncio.run(run())


def test_inline_lock_handler_ordering_privacy_and_stateless():
    async def run():
        # Verify handler registration ordering BEFORE inline_game_query and inline_popup_launcher
        app = ApplicationBuilder().token("123456:TESTTOKEN").build()
        handlers_mod.register_handlers(app)
        iq_callbacks = [
            getattr(h.callback, "__name__", "")
            for grp in app.handlers.values()
            for h in grp
            if isinstance(h, InlineQueryHandler)
        ]
        assert "inline_locked_feature" in iq_callbacks
        assert iq_callbacks.index("inline_locked_feature") < iq_callbacks.index("inline_game_query")
        assert iq_callbacks.index("inline_locked_feature") < iq_callbacks.index("inline_popup_launcher")

        usr = await db.create_user(9401, "LockedUser", "lu")
        uid = usr["id"]
        await loyalty.adjust_user_loyalty_points(uid, 777)
        await db.set_global_feature_point_lock("dice", True, 50)
        ctx = SimpleNamespace(bot=SimpleNamespace(username="selfer_pro_bot"))

        # point_locked -> shows cost, NEVER leaks 777 coin balance, links ?start=shop_dice
        iq_pt = _FakeInlineQuery("lock:dice", 9401)
        await up_mod.inline_locked_feature(SimpleNamespace(inline_query=iq_pt), ctx)
        res_pt, kw_pt = iq_pt.answered[-1]
        assert kw_pt == {"cache_time": 0, "is_personal": True}
        art = res_pt[0]
        body = art.input_message_content.message_text
        _assert_phase17_html_clean(body, "inline lock:dice")
        assert "777" not in body and "777" not in art.title
        assert "50" in body
        assert "<" not in art.title and "<" not in art.description
        btn = art.reply_markup.inline_keyboard[0][0]
        assert btn.url == "https://t.me/selfer_pro_bot?start=shop_dice"

        # tier locked -> links ?start=profile
        await db.set_global_feature_point_lock("name_clock", False)
        iq_tier = _FakeInlineQuery("lock:name_clock", 9401)
        await up_mod.inline_locked_feature(SimpleNamespace(inline_query=iq_tier), ctx)
        art_t = iq_tier.answered[-1][0][0]
        _assert_phase17_html_clean(art_t.input_message_content.message_text, "inline lock:tier")
        assert art_t.reply_markup.inline_keyboard[0][0].url == "https://t.me/selfer_pro_bot?start=profile"

        # global_disabled & override_deny -> NO shop button
        await db.set_global_feature_flag("dice", False)
        iq_gd = _FakeInlineQuery("lock:dice", 9401)
        await up_mod.inline_locked_feature(SimpleNamespace(inline_query=iq_gd), ctx)
        art_gd = iq_gd.answered[-1][0][0]
        assert art_gd.reply_markup is None
        _assert_phase17_html_clean(art_gd.input_message_content.message_text, "inline lock:global_disabled")

        await db.set_global_feature_flag("dice", True)
        await db.set_user_feature_override(uid, "dice", "deny")
        iq_od = _FakeInlineQuery("lock:dice", 9401)
        await up_mod.inline_locked_feature(SimpleNamespace(inline_query=iq_od), ctx)
        assert iq_od.answered[-1][0][0].reply_markup is None

        # Unknown / admin-only -> generic safe card, never crashes
        iq_unk = _FakeInlineQuery("lock:emoji_id", 9401)
        await up_mod.inline_locked_feature(SimpleNamespace(inline_query=iq_unk), ctx)
        assert iq_unk.answered[-1][0][0].reply_markup.inline_keyboard[0][0].url == "https://t.me/selfer_pro_bot?start=shop"

    asyncio.run(run())


def test_selfbot_require_entitlement_inline_fallback_cooldown_autodelete_and_ai_split():
    async def run():
        await db.create_user(42, "Admin", "adm")
        usr = await db.create_user(9501, "SelfUser", "su")
        uid = usr["id"]
        await db.set_global_feature_point_lock("dice", True, 50)
        runtime.bot_username = "selfer_pro_bot"
        runtime.bot = _FakeBot()

        # 1) Inline success in group chat -> click happens BEFORE delete(), schedules 15s auto-delete
        sb = _FakeSelfbotClient(my_id=9501, inline_ok=True)
        dice_p = DicePlugin(sb, uid)
        await dice_p.start()
        dice_handler = sb.handlers[0][0]
        ev = _FakeCmdEvent(".تاس 6", pattern=r"^\.تاس\s+([^🎲🎯🎳🏀⚽🎰].*)$", chat_id=-100999, client=sb)
        await dice_handler(ev)
        assert sb.events_order == ["inline_query", "click", "event_delete"]
        assert sb.inline_queries[0][1] == "lock:dice"
        assert len(_AUTO_DELETE_TASKS) == 1

        # 2) Cooldown (5s) prevents duplicate warning spam on rapid retry
        ev2 = _FakeCmdEvent(".تاس 6", pattern=r"^\.تاس\s+([^🎲🎯🎳🏀⚽🎰].*)$", chat_id=-100999, client=sb)
        await dice_handler(ev2)
        assert len(sb.inline_queries) == 1  # debounced!

        # 3) Saved Messages (chat_id == tg_id) does NOT schedule auto-delete
        _LOCK_WARN_COOLDOWN.clear()
        ev_saved = _FakeCmdEvent(".تاس 6", pattern=r"^\.تاس\s+([^🎲🎯🎳🏀⚽🎰].*)$", chat_id=9501, client=sb)
        await dice_handler(ev_saved)
        assert len(sb.inline_queries) == 2
        assert len(_AUTO_DELETE_TASKS) == 1  # unchanged!

        # 4) Fallback when inline fails: edits message cleanly with HTML + best-effort Bot PV DM
        _reset_entitlement_warning_state()
        sb_fb = _FakeSelfbotClient(my_id=9501, inline_ok=False)
        dice_fb = DicePlugin(sb_fb, uid)
        await dice_fb.start()
        ev_fb = _FakeCmdEvent(".تاس 6", pattern=r"^\.تاس\s+([^🎲🎯🎳🏀⚽🎰].*)$", chat_id=-100888, client=sb_fb)
        await sb_fb.handlers[0][0](ev_fb)
        assert len(ev_fb.edits) == 1
        fb_html = ev_fb.edits[0][0]
        _assert_phase17_html_clean(fb_html, "fallback_html")
        assert "?start=shop_dice" in fb_html
        assert len(runtime.bot.sent) == 1
        assert runtime.bot.sent[0]["chat_id"] == 9501

        # 5) .ai <prompt> with ai_prompt unlocked and ai_reply locked -> ai_reply MUST NOT emit lock warning
        _reset_entitlement_warning_state()
        await db.set_user_feature_override(uid, "ai_prompt", "allow")
        await db.set_user_feature_override(uid, "ai_reply", "deny")
        sb_ai = _FakeSelfbotClient(my_id=9501, inline_ok=True)
        ar = AiReplyPlugin(sb_ai, uid)
        await ar.start()
        ev_prompt = _FakeCmdEvent(".ai سلام چطوری؟", pattern=_PROMPT_RE, chat_id=-100777, client=sb_ai)
        await ar._on_command(ev_prompt)
        assert sb_ai.inline_queries == [] and ev_prompt.edits == []

        # While .ai روشن with ai_reply locked DOES emit lock:ai_reply
        ev_sub = _FakeCmdEvent(".ai روشن", pattern=_PROMPT_RE, chat_id=-100777, client=sb_ai)
        await ar._on_command(ev_sub)
        assert len(sb_ai.inline_queries) == 1 and sb_ai.inline_queries[0][1] == "lock:ai_reply"

    asyncio.run(run())


def test_passive_vs_command_entitlement_audit():
    """Verify every passive listener / background loop / panel stays on silent _is_entitled."""
    silent_only_files = (
        "plugins/anti_delete.py",
        "plugins/anti_edit.py",
        "plugins/timed_saver.py",
        "plugins/panel.py",
    )
    for rel in silent_only_files:
        src = open(os.path.join(ROOT, rel), encoding="utf-8").read()
        assert "_require_entitlement" not in src and "require_entitlement_for_client" not in src, (
            f"{rel} must keep passive/panel handlers strictly silent!"
        )
    explicit_cmd_files = (
        "plugins/dice.py",
        "plugins/heart.py",
        "plugins/typing.py",
        "plugins/emoji_id.py",
        "plugins/translate.py",
        "plugins/inline_games.py",
        "plugins/save_from_link.py",
        "plugins/sticker_convert.py",
        "plugins/name_clock.py",
        "plugins/forward_channel.py",
        "plugins/banner.py",
        "plugins/user_info.py",
        "plugins/channel_monitor.py",
        "plugins/auto_response.py",
        "plugins/spam.py",
        "plugins/ai_prompt.py",
        "plugins/ai_reply.py",
    )
    for rel in explicit_cmd_files:
        src = open(os.path.join(ROOT, rel), encoding="utf-8").read()
        assert "_require_entitlement" in src or "require_entitlement_for_client" in src, (
            f"Missing _require_entitlement in {rel}"
        )
