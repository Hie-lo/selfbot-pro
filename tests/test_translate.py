"""
تست‌های یکپارچه‌ی ترجمه هوشمند دکمه‌ای (.ترجمه / .tr) — بدون نیاز به دیتابیس یا اینترنت.
"""

import asyncio
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

for _k, _v in (
    ("BOT_TOKEN", "1:x"),
    ("ADMIN_TELEGRAM_ID", "42"),
    ("TELEGRAM_API_ID", "1"),
    ("TELEGRAM_API_HASH", "x"),
    ("DB_NAME", "sbt"),
    ("DB_USER", "sb"),
    ("DB_PASS", "sb"),
    ("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A="),
):
    os.environ.setdefault(_k, _v)

from telegram.error import BadRequest                          # noqa: E402
from telethon import events                                    # noqa: E402

import bot.translate_panel as tp                               # noqa: E402
from core import ai_providers, runtime                         # noqa: E402
from plugins.translate import TranslatePlugin                  # noqa: E402


class _FakeResult:
    def __init__(self, click_log: list):
        self.click_log = click_log

    async def click(self, chat_id, reply_to=None):
        self.click_log.append((chat_id, reply_to))


class _FakeSBClient:
    def __init__(self):
        self.handlers = []
        self.inline_queries = []
        self.clicks = []
        self.sent_messages = []

    def add_event_handler(self, fn, ev):
        self.handlers.append((fn, ev))

    def remove_event_handler(self, fn, ev):
        pass

    def on(self, ev):
        def _dec(fn):
            self.handlers.append((fn, ev))
            return fn
        return _dec

    async def get_me(self):
        return type("Me", (), {"id": 999})()

    async def get_input_entity(self, username):
        return f"peer:{username}"

    async def inline_query(self, bot_peer, query, entity=None):
        self.inline_queries.append((bot_peer, query, entity))
        return [_FakeResult(self.clicks)]

    async def send_message(self, chat_id, text, **kwargs):
        self.sent_messages.append((chat_id, text))
        return True


class _FakeEvent:
    def __init__(self, chat_id: int, text: str, reply_text: str | None = None, reply_to_id: int | None = None):
        self.out = True
        self.chat_id = chat_id
        self.raw_text = text
        self.is_reply = reply_text is not None
        self.reply_to_msg_id = reply_to_id
        self._reply_text = reply_text
        self.deleted = False
        self.edits = []
        import re
        m = re.match(r"^\.(?:ترجمه|tr)(?:\s+([\s\S]+))?$", text)
        self.pattern_match = m

    async def get_reply_message(self):
        if self._reply_text is None:
            return None
        return type("Reply", (), {"raw_text": self._reply_text, "message": self._reply_text})()

    async def delete(self):
        self.deleted = True

    async def edit(self, text):
        self.edits.append(text)


class _FakeCallbackQuery:
    def __init__(self, data: str, user_id: int, *, raise_not_modified: bool = False):
        self.data = data
        self.from_user = type("U", (), {"id": user_id})()
        self.answers = []
        self.edits = []
        self.raise_not_modified = raise_not_modified

    async def answer(self, text=None, show_alert=False):
        self.answers.append((text, show_alert))

    async def edit_message_text(self, text, parse_mode=None, reply_markup=None, link_preview_options=None):
        if self.raise_not_modified:
            raise BadRequest("Message is not modified")
        self.edits.append((text, parse_mode, reply_markup))


class _FakeInlineQuery:
    def __init__(self, user_id: int, query: str):
        self.from_user = type("U", (), {"id": user_id})()
        self.query = query
        self.answered = []

    async def answer(self, results, cache_time=None, is_personal=None):
        self.answered.append((results, cache_time, is_personal))


async def main():
    from core import entitlements
    entitlements.is_feature_allowed = lambda uid, feat: asyncio.sleep(0, result=(feat == "translate"))
    entitlements.get_feature_resolution_detail = lambda uid, feat: asyncio.sleep(
        0,
        result={"allowed": feat == "translate", "source": "tier", "override_mode": None, "unlock_point_cost": 0},
    )
    runtime.bot_username = "helper_test_bot"
    sb = _FakeSBClient()
    plugin = TranslatePlugin(sb, 1)
    plugin._load_active_languages = lambda: asyncio.sleep(0, result=["fa", "en"])
    await plugin.start()

    handler = next(fn for fn, ev in sb.handlers if isinstance(ev, events.NewMessage))

    # 1) .ترجمه با متن مستقیم → inline query + کلیک + حذف پیام دستور
    ev1 = _FakeEvent(12345, ".ترجمه Hello <world> & friends")
    await handler(ev1)
    assert len(sb.inline_queries) == 1
    assert sb.inline_queries[0][0] == "peer:helper_test_bot"
    assert sb.inline_queries[0][1].startswith("tr ")
    assert sb.clicks == [(12345, None)]
    assert ev1.deleted is True
    token1 = sb.inline_queries[0][1].split(maxsplit=1)[1]
    assert tp.get_cached_translation(token1)["text"] == "Hello <world> & friends"

    # 2) .tr روی پیام ریپلای‌شده
    ev2 = _FakeEvent(12345, ".tr", reply_text="سلام دنیا", reply_to_id=55)
    await handler(ev2)
    assert sb.clicks[-1] == (12345, 55)
    token2 = sb.inline_queries[-1][1].split(maxsplit=1)[1]
    assert tp.get_cached_translation(token2)["text"] == "سلام دنیا"

    # 3) دستور خالی بدون ریپلای → پیام راهنما
    ev_empty = _FakeEvent(12345, ".ترجمه")
    await handler(ev_empty)
    assert len(ev_empty.edits) == 1

    # 4) پاسخ inline_translate در ربات کنترلی (کیبورد پیش‌فرض فارسی و انگلیسی)
    orig_allowed = tp._allowed_inline
    tp._allowed_inline = lambda uid: asyncio.sleep(0, result=(uid == 999))
    try:
        iq_ok = _FakeInlineQuery(999, f"tr {token1}")
        await tp.inline_translate(type("Upd", (), {"inline_query": iq_ok})(), None)
        res_list, cache_t, personal = iq_ok.answered[0]
        assert len(res_list) == 1 and cache_t == 0 and personal is True
        kb_rows = res_list[0].reply_markup.inline_keyboard
        btn_texts = [b.text for row in kb_rows for b in row]
        assert "فارسی 🇮🇷" in btn_texts and "🇬🇧 English" in btn_texts and "✖️ بستن" in btn_texts
        for row in kb_rows:
            for b in row:
                assert len(b.callback_data.encode()) <= 64

        iq_denied = _FakeInlineQuery(777, f"tr {token1}")
        await tp.inline_translate(type("Upd", (), {"inline_query": iq_denied})(), None)
        assert iq_denied.answered[0][0] == []
    finally:
        tp._allowed_inline = orig_allowed

    # 5) کلیک کاربر غیرمجاز رد می‌شود
    q_other = _FakeCallbackQuery(f"tr:fa:{token1}:999", 888)
    await tp.cb_translate_pick(type("Upd", (), {"callback_query": q_other})(), None)
    assert q_other.answers[0][1] is True and not q_other.edits

    # 6) کلیک مجاز روی حالت AI → تماس با AI + خروجی blockquote
    orig_load = ai_providers.load_providers
    orig_chat = ai_providers.chat
    orig_db_feat = tp.db.get_features
    orig_engine = tp.db.get_translation_engine
    captured_prompts = []

    async def _fake_features(_uid):
        return []

    async def _fake_chat(messages, **kwargs):
        captured_prompts.append(messages)
        return "سلام <دنیا> و دوستان", "mock-ai"

    tp.db.get_features = _fake_features
    tp.db.get_translation_engine = lambda: asyncio.sleep(0, result="ai")
    ai_providers.load_providers = lambda _cfg=None: [object()]
    ai_providers.chat = _fake_chat
    try:
        q_ok = _FakeCallbackQuery(f"tr:fa:{token1}:999", 999)
        await tp.cb_translate_pick(type("Upd", (), {"callback_query": q_ok})(), None)
        assert len(captured_prompts) == 1
        assert "Persian (Farsi)" in captured_prompts[0][0]["content"]
        assert "Translate the following text" in captured_prompts[0][0]["content"]
        assert captured_prompts[0][1]["content"] == "Hello <world> & friends"
        assert len(q_ok.edits) == 1
        edited_html, pmode, markup = q_ok.edits[0]
        assert pmode == "HTML"
        assert edited_html == "<blockquote>Hello &lt;world&gt; &amp; friends</blockquote>\nسلام &lt;دنیا&gt; و دوستان"
        assert any("✅ فارسی 🇮🇷" == b.text for row in markup.inline_keyboard for b in row)

        # 7) MessageNotModifiedError (BadRequest) نباید کرش کند
        q_same = _FakeCallbackQuery(f"tr:fa:{token1}:999", 999, raise_not_modified=True)
        await tp.cb_translate_pick(type("Upd", (), {"callback_query": q_same})(), None)

        # 8) AI Timeout نباید کرش کند
        async def _timeout_chat(*_a, **_kw):
            raise asyncio.TimeoutError()

        ai_providers.chat = _timeout_chat
        q_to = _FakeCallbackQuery(f"tr:en:{token2}:999", 999)
        await tp.cb_translate_pick(type("Upd", (), {"callback_query": q_to})(), None)
        assert len(q_to.edits) == 1 and "مهلت" in q_to.edits[0][0]

        # 8.5) حالت Library (deep-translator) با asyncio.to_thread + مدیریت خطای کتابخانه
        import deep_translator as dt_mod
        orig_gt = dt_mod.GoogleTranslator
        tp.db.get_translation_engine = lambda: asyncio.sleep(0, result="library")

        class _FakeGT:
            def __init__(self, source="auto", target="fa"):
                self.source = source
                self.target = target

            def translate(self, txt):
                assert self.source == "auto" and self.target == "fa"
                return "سلام کتابخانه‌ای"

        dt_mod.GoogleTranslator = _FakeGT
        try:
            q_lib = _FakeCallbackQuery(f"tr:fa:{token1}:999", 999)
            await tp.cb_translate_pick(type("Upd", (), {"callback_query": q_lib})(), None)
            assert len(q_lib.edits) == 1
            assert q_lib.edits[0][0] == "<blockquote>Hello &lt;world&gt; &amp; friends</blockquote>\nسلام کتابخانه‌ای"

            class _FailGT:
                def __init__(self, **_kw):
                    pass

                def translate(self, _txt):
                    raise RuntimeError("translator upstream failed")

            dt_mod.GoogleTranslator = _FailGT
            q_lib_err = _FakeCallbackQuery(f"tr:fa:{token1}:999", 999)
            await tp.cb_translate_pick(type("Upd", (), {"callback_query": q_lib_err})(), None)
            assert len(q_lib_err.edits) == 1 and "خطا" in q_lib_err.edits[0][0]
        finally:
            dt_mod.GoogleTranslator = orig_gt
    finally:
        ai_providers.load_providers = orig_load
        ai_providers.chat = orig_chat
        tp.db.get_features = orig_db_feat
        tp.db.get_translation_engine = orig_engine

    # 9) بستن پنل و تست توکن منقضی
    q_close = _FakeCallbackQuery(f"tr:x:{token1}:999", 999)
    await tp.cb_translate_pick(type("Upd", (), {"callback_query": q_close})(), None)
    assert len(q_close.edits) == 1 and q_close.edits[0][2] is None

    q_exp = _FakeCallbackQuery(f"tr:fa:{token1}:999", 999)
    await tp.cb_translate_pick(type("Upd", (), {"callback_query": q_exp})(), None)
    assert q_exp.answers[0][1] is True and not q_exp.edits

    print("Translate inline UI & AI flow unit tests passed OK")


if __name__ == "__main__":
    asyncio.run(main())
