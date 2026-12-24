"""
تست‌های تم رنگی دکمه‌های شیشه‌ای (ui_theme) و زیرساخت ایموجی پرمیوم (custom_emojis + .ایموجی).
"""

import asyncio
import os
import sqlite3
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.TemporaryDirectory()
_DB_FILE = os.path.join(_TMP.name, "test_ui_emoji.db")

os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_FILE.replace(os.sep, '/')}"

from telethon.tl import types                                  # noqa: E402
from telethon.utils import add_surrogate                       # noqa: E402

from bot.ai_panel import ai_menu_kb                            # noqa: E402
from bot.help_panel import help_markup                         # noqa: E402
from bot.keyboards import (                                    # noqa: E402
    admin_menu_kb,
    admin_user_kb,
    confirm_kb,
    features_kb,
    main_menu_kb,
)
from bot.special import special_card_kb                        # noqa: E402
from bot.translate_panel import translate_markup               # noqa: E402
from bot.ui_theme import styled_button                         # noqa: E402
from bot.user_panel import card_kb                             # noqa: E402
from core import custom_emojis as ce                           # noqa: E402
from database import db                                        # noqa: E402
from plugins.emoji_id import EmojiIdPlugin, _NO_CUSTOM_EMOJI_MSG  # noqa: E402


class _FakeClient:
    def __init__(self):
        self.handlers = []
        self.sent = []

    def add_event_handler(self, fn, ev):
        self.handlers.append((fn, ev))

    def remove_event_handler(self, *a, **kw):
        pass

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text, kwargs))
        return True


class _FakeMsg:
    def __init__(self, text: str, entities=None):
        self.message = text
        self.raw_text = text
        self.entities = entities or []


class _FakeEvent:
    def __init__(self, raw_text: str, entities=None, reply=None):
        self.out = True
        self.chat_id = 555
        self.raw_text = raw_text
        self.message = _FakeMsg(raw_text, entities)
        self.is_reply = reply is not None
        self._reply = reply
        self.edits = []

    async def get_reply_message(self):
        return self._reply

    async def edit(self, text, **kwargs):
        self.edits.append((text, kwargs))


def test_ui_theme():
    # 1) اعتبارسنجی style و سریال‌سازی to_dict()
    assert styled_button("Test", callback_data="x", style="primary").to_dict()["style"] == "primary"
    assert styled_button("OK", callback_data="y", style="success").to_dict()["style"] == "success"
    assert styled_button("Del", callback_data="z", style="danger").to_dict()["style"] == "danger"
    assert "style" not in styled_button("Nav", callback_data="n", style=None).to_dict()

    try:
        styled_button("Bad", callback_data="b", style="rainbow")
        raise AssertionError("Expected ValueError on invalid style")
    except ValueError:
        pass

    # 2) بررسی رنگ‌بندی معنایی بدون تغییر callback_data
    from core.feature_registry import FEATURES
    all_keys = frozenset(FEATURES)
    from bot.user_profile import profile_kb
    mm = {b.callback_data: b.to_dict().get("style") for row in main_menu_kb(True, True, allowed_features=all_keys).inline_keyboard for b in row}
    assert mm["admin"] == "primary" and mm.get("disconnect") is None and mm["user_profile"] == "primary" and mm.get("features") is None
    pk = {b.callback_data: b.to_dict().get("style") for row in profile_kb(has_account=True).inline_keyboard for b in row}
    assert pk["disconnect"] == "danger"

    am = {b.callback_data: b.to_dict().get("style") for row in admin_menu_kb().inline_keyboard for b in row}
    assert am["admin_toggle_trans_engine"] == "primary" and am.get("back_main") is None

    au = {b.callback_data: b.to_dict().get("style") for row in admin_user_kb(10, False, {}, has_ai_access=True, user_id=5, has_ai_prompt_access=False).inline_keyboard for b in row}
    assert au["admai_5"] == "success" and au.get("adm_ai_prompt:5") is None and au["admban_10"] == "danger"

    fk = {b.callback_data: b.to_dict().get("style") for row in features_kb({"banner": True, "anti_delete": False}, allowed_features=all_keys).inline_keyboard for b in row}
    assert fk["toggle_banner"] == "success" and fk.get("toggle_anti_delete") is None

    ck = {b.callback_data: b.to_dict().get("style") for row in confirm_kb("ok").inline_keyboard for b in row}
    assert ck["confirm_ok"] == "success" and ck["back_main"] == "danger"

    tm = {b.callback_data: b.to_dict().get("style") for row in translate_markup("tok", 99, ["fa", "en"], active_lang="fa").inline_keyboard for b in row}
    assert tm.get("tr:fa:tok:99") is None and tm.get("tr:en:tok:99") is None and tm["tr:x:tok:99"] == "danger"

    hm = {b.callback_data: b.to_dict().get("style") for row in help_markup("main", 99, allowed_features=all_keys, is_admin=True).inline_keyboard for b in row}
    assert hm["hlp:x:99"] == "danger"

    aim = {b.callback_data: b.to_dict().get("style") for row in ai_menu_kb(all_private=True, fallback=False).inline_keyboard for b in row}
    assert aim["ai:allpvt"] == "success" and aim.get("ai:fallback") is None and aim["ai:persona"] == "primary"

    sp = {b.callback_data: b.to_dict().get("style") for row in special_card_kb(0, "ch", 0, 12, None).inline_keyboard for b in row}
    assert sp["sp:f:0"] == "primary" and sp.get("u:card:12") is None

    uk = {b.callback_data: b.to_dict().get("style") for row in card_kb(12).inline_keyboard for b in row}
    assert uk["u:draft:12"] == "primary" and uk["u:close:12"] == "danger"


def test_custom_emoji_parser():
    # پیش‌فرض None → fallback ساده
    assert ce.em("loading") == "⏳"
    assert ce.em("ok") == "✅"

    # وقتی ID واقعی ست شود → تگ tg-emoji
    ce.CUSTOM_EMOJIS["loading"] = (543210987654321, "⏳")
    try:
        assert ce.em("loading") == '<tg-emoji emoji-id="543210987654321">⏳</tg-emoji>'
    finally:
        ce.CUSTOM_EMOJIS["loading"] = (None, "⏳")

    # پارس هم‌زمان تگ‌های استاندارد + <tg-emoji> + آفست UTF-16 با ایموجی غیرBMP
    sample = (
        '<tg-emoji emoji-id="111">🔥</tg-emoji> '
        '<b>سلام</b> <blockquote>نقل</blockquote> '
        '<tg-emoji emoji-id="222">🤖</tg-emoji> '
        '<tg-emoji emoji-id="not_an_id">⏳</tg-emoji>'
    )
    plain, entities = ce.parse_html(sample)
    assert plain == "🔥 سلام نقل 🤖 ⏳"
    customs = [e for e in entities if isinstance(e, types.MessageEntityCustomEmoji)]
    assert len(customs) == 2
    s = add_surrogate(plain)
    assert customs[0].document_id == 111 and ce.del_surrogate(s[customs[0].offset : customs[0].offset + customs[0].length]) == "🔥"
    assert customs[1].document_id == 222 and ce.del_surrogate(s[customs[1].offset : customs[1].offset + customs[1].length]) == "🤖"
    assert any(isinstance(e, types.MessageEntityBold) for e in entities)
    assert any(isinstance(e, types.MessageEntityBlockquote) for e in entities)


async def test_emoji_id_command():
    await db.init_db()
    try:
        adm = await db.create_user(42, "Admin")
        usr = await db.create_user(909, "User")

        client = _FakeClient()
        pl_usr = EmojiIdPlugin(client, usr["id"])
        await pl_usr.start()
        cmd_usr = client.handlers[-1][0]

        ev_denied = _FakeEvent(".ایموجی 🔥")
        await cmd_usr(ev_denied)
        assert ev_denied.edits == [] and client.sent == []

        pl_adm = EmojiIdPlugin(client, adm["id"])
        await pl_adm.start()
        cmd_adm = client.handlers[-1][0]

        # پیام بدون ایموجی پرمیوم
        ev_none = _FakeEvent(".emojiid hello")
        await cmd_adm(ev_none)
        assert ev_none.edits[-1][0] == _NO_CUSTOM_EMOJI_MSG

        # استخراج با آفست‌های UTF-16 برای ایموجی‌های پشت‌سرهم + تکراری
        raw_inline = ".ایموجی 🔥🤖🔥"
        s_in = add_surrogate(raw_inline)
        off1 = len(add_surrogate(".ایموجی "))
        ents_in = [
            types.MessageEntityCustomEmoji(offset=off1, length=2, document_id=777001),
            types.MessageEntityCustomEmoji(offset=off1 + 2, length=2, document_id=777002),
            types.MessageEntityCustomEmoji(offset=off1 + 4, length=2, document_id=777001),
        ]
        assert ce.del_surrogate(s_in[off1 + 2 : off1 + 4]) == "🤖"
        ev_in = _FakeEvent(raw_inline, entities=ents_in)
        await cmd_adm(ev_in)
        out_txt, kw = ev_in.edits[-1]
        assert kw.get("parse_mode") == "html"
        assert out_txt.count("777001") == 2  # یک‌بار در <code> و یک‌بار در <tg-emoji> (deduplicated)
        assert "777002" in out_txt and "🔥" in out_txt and "🤖" in out_txt
        assert "&lt;tg-emoji emoji-id=&quot;777001&quot;&gt;🔥&lt;/tg-emoji&gt;" in out_txt

        # استخراج از پیام ریپلای‌شده
        rep_txt = "ببین 😍"
        off_r = len(add_surrogate("ببین "))
        rep_msg = _FakeMsg(rep_txt, [types.MessageEntityCustomEmoji(offset=off_r, length=2, document_id=888009)])
        ev_rep = _FakeEvent(".ایموجی", reply=rep_msg)
        await cmd_adm(ev_rep)
        assert "888009" in ev_rep.edits[-1][0] and "😍" in ev_rep.edits[-1][0]
    finally:
        await db.close_db()
        try:
            _TMP.cleanup()
        except OSError:
            pass


async def main():
    test_ui_theme()
    test_custom_emoji_parser()
    await test_emoji_id_command()
    print("UI theme & Custom Emoji infrastructure tests passed OK")


if __name__ == "__main__":
    asyncio.run(main())
