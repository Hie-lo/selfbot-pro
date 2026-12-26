"""
تست‌های جامع فاز ۲۹: سرویس ترجمه‌ی غیرهوش مصنوعی با ۳ لایه فالبک و کش TTL (`core/translator.py` + `plugins/translate.py`):
  1. لایه ۱ (Telethon TranslateTextRequest با InputPeer، نگاشت zh-CN → zh، صفر تماس HTTP، عبور فوری از FloodWait بدون sleep)
  2. فالبک به لایه ۲ (Google POST با form body و پیوستن تمام سگمنت‌های `data[0]`)
  3. فالبک به لایه ۳الف (Lingva با سقف URL-encoded و تغییر نمونه در 404) و ۳ب (MyMemory با <= 450 بایت UTF-8، status `"200"`, `html.unescape`, محافظ `sl == tl`, رد MYMEMORY WARNING)
  4. چرخش خودکار یکپارچه روی کل متن (fa ↔ en، تفکیک امن عربی از فارسی، یکپارچگی چندتکه‌ای)
  5. قطعه‌بندی متن بلند چندپاراگرافی، سقف ۴۰۰۰ کاراکتر، کوتاه‌سازی HTML ایمن پیش از escape، و محافظ `.ترجمه en` بدون ریپلای
  6. کش LRU/TTL پیش از لایه ۱ + محدودیت ظرفیت
  7. سقف زمانی دقیق (`deadline`) و پیام خطای امن فارسی در قطع همگانی (صفر افشای URL/traceback)
  8. بی‌نیازی کامل از AI و مصرف نکردن توکن AI + پشتیبانی کپشن رسانه در ریپلای
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import sys
from types import SimpleNamespace
import urllib.parse

import httpx
from telethon import events, functions, types
from telethon.errors import FloodWaitError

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

import bot.help_content as H  # noqa: E402
import bot.translate_panel as tp  # noqa: E402
from core import ai_providers, entitlements, runtime, translator as tr_mod  # noqa: E402
from core.feature_registry import FEATURES  # noqa: E402
from plugins.translate import TranslatePlugin  # noqa: E402


def _make_transport(handler_fn) -> httpx.MockTransport:
    return httpx.MockTransport(handler_fn)


# ═══════════════════════════════════════════════════
# 1) لایه ۱: Telethon TranslateTextRequest
# ═══════════════════════════════════════════════════


def test_layer1_telethon_translate_and_floodwait_fallthrough():
    tr_mod.clear_translation_cache()

    async def _run():
        called_reqs = []
        http_called = []

        class _FakeClient:
            async def __call__(self, req):
                called_reqs.append(req)
                return types.messages.TranslateResult(
                    result=[types.TextWithEntities(text="你好 世界", entities=[])]
                )

        def _fail_http(request: httpx.Request):
            http_called.append(str(request.url))
            return httpx.Response(500)

        peer = types.InputPeerChat(chat_id=123)
        res = await tr_mod.translate_text(
            "سلام دنیا",
            target_lang="چینی",  # → zh-CN → zh for Telethon
            client=_FakeClient(),
            input_peer=peer,
            msg_id=55,
            http_transport=_make_transport(_fail_http),
        )
        assert res.text == "你好 世界"
        assert res.provider == "telethon"
        assert res.target_lang == "zh-CN"
        assert not http_called
        assert len(called_reqs) == 1
        assert isinstance(called_reqs[0], functions.messages.TranslateTextRequest)
        assert called_reqs[0].to_lang == "zh"
        assert called_reqs[0].id == [55]
        assert called_reqs[0].peer == peer

        # تست عبور فوری از FloodWaitError بدون sleep → فالبک به گوگل POST
        tr_mod.clear_translation_cache()

        class _FloodClient:
            async def __call__(self, req):
                raise FloodWaitError(request=req, capture=300)

        post_bodies = []

        def _google_ok(request: httpx.Request):
            if "translate.googleapis.com" in str(request.url):
                assert request.method == "POST"
                post_bodies.append(request.read().decode("utf-8"))
                return httpx.Response(200, json=[[["Hello ", "سلام ", None, None], ["World", "دنیا", None, None]], None, "fa"])
            return httpx.Response(500)

        res2 = await tr_mod.translate_text(
            "متن تست",
            target_lang="en",
            client=_FloodClient(),
            input_peer=peer,
            msg_id=56,
            http_transport=_make_transport(_google_ok),
        )
        assert res2.text == "Hello World"
        assert res2.provider == "google"
        assert len(post_bodies) == 1 and "q=" in post_bodies[0]

    asyncio.run(_run())


# ═══════════════════════════════════════════════════
# 2 & 3) فالبک گوگل POST → Lingva → MyMemory
# ═══════════════════════════════════════════════════


def test_google_429_lingva_404_and_mymemory_byte_chunking_guards():
    tr_mod.clear_translation_cache()

    async def _run():
        # الف) Google 429 → Lingva #1 (404 از %2F) → Lingva #2 (200 OK) با سقف URL-encoded
        seen_urls: list[str] = []

        def _handler_lingva(request: httpx.Request):
            u = str(request.url)
            seen_urls.append(u)
            if "translate.googleapis.com" in u:
                return httpx.Response(429, text="Too Many Requests")
            if "lingva.ml" in u:
                return httpx.Response(404, text="Not found")
            if "lingva.thedaviddelta.com" in u:
                assert "/api/v1/auto/zh/" in u  # zh-CN → zh برای Lingva
                return httpx.Response(200, json={"translation": "ترجمه لینگوا"})
            return httpx.Response(500)

        res_lv = await tr_mod.translate_text(
            "a/b تست",
            target_lang="zh-CN",
            http_transport=_make_transport(_handler_lingva),
        )
        assert res_lv.provider == "lingva" and res_lv.text == "ترجمه لینگوا"
        assert any("lingva.ml" in u for u in seen_urls)
        assert any("lingva.thedaviddelta.com" in u for u in seen_urls)

        # ب) Lingva هم شکست بخورد → MyMemory با <= 450 بایت UTF-8، status رشته "200" و html.unescape
        tr_mod.clear_translation_cache()
        mm_queries: list[str] = []
        mm_langpairs: list[str] = []

        def _handler_mm(request: httpx.Request):
            u = str(request.url)
            if "translate.googleapis.com" in u or "lingva" in u:
                return httpx.Response(503, text="<html>Service Unavailable</html>")
            if "api.mymemory.translated.net" in u:
                q_val = request.url.params.get("q", "")
                lp = request.url.params.get("langpair", "")
                assert len(q_val.encode("utf-8")) <= 450
                mm_queries.append(q_val)
                mm_langpairs.append(lp)
                return httpx.Response(
                    200,
                    json={
                        "responseStatus": "200",
                        "responseData": {"translatedText": "It&#39;s &quot;fine&quot;"},
                    },
                )
            return httpx.Response(500)

        # متن فارسی سنگین (> 600 بایت، حدود ۳۰۰ کاراکتر فارسی ~ ۶۰۰ بایت) باید به >= 2 تکه <= 450 بایت بشکند
        persian_long = " ".join(["گزارش" for _ in range(70)])
        assert len(persian_long) < 450 and len(persian_long.encode("utf-8")) > 450
        res_mm = await tr_mod.translate_text(
            persian_long,
            target_lang="en",
            http_transport=_make_transport(_handler_mm),
        )
        assert res_mm.provider == "mymemory"
        assert len(mm_queries) >= 2
        assert all(lp == "fa|en" for lp in mm_langpairs)
        assert "It's \"fine\"" in res_mm.text and "&#39;" not in res_mm.text

        # ج) محافظ sl == tl در MyMemory (هرگز en|en نفرستد) + رد MYMEMORY WARNING
        tr_mod.clear_translation_cache()
        called_mm_same = []

        def _handler_mm_warn(request: httpx.Request):
            u = str(request.url)
            if "translate.googleapis.com" in u or "lingva" in u:
                return httpx.Response(429)
            if "api.mymemory.translated.net" in u:
                called_mm_same.append(request.url.params.get("langpair"))
                return httpx.Response(
                    200,
                    json={
                        "responseStatus": 200,
                        "responseData": {"translatedText": "MYMEMORY WARNING: YOU USED ALL AVAILABLE FREE TRANSLATIONS"},
                    },
                )
            return httpx.Response(500)

        # en → en روی MyMemory اصلاً درخواست نمی‌فرستد و TranslationError امن می‌دهد
        try:
            await tr_mod.translate_text(
                "Hello world",
                target_lang="en",
                http_transport=_make_transport(_handler_mm_warn),
            )
            raise AssertionError("Expected TranslationError when sl == tl on MyMemory")
        except tr_mod.TranslationError as exc:
            assert "http" not in exc.user_message.lower()
            assert not called_mm_same

        # fa → en اگر MYMEMORY WARNING بدهند باید رد شود
        try:
            await tr_mod.translate_text(
                "سلام چطوری",
                target_lang="en",
                http_transport=_make_transport(_handler_mm_warn),
            )
            raise AssertionError("Expected TranslationError on MYMEMORY WARNING")
        except tr_mod.TranslationError:
            assert called_mm_same == ["fa|en"]

    asyncio.run(_run())


# ═══════════════════════════════════════════════════
# 4 & 5 & 6 & 7) چرخش خودکار زبان، کش TTL، قطعه‌بندی و deadline
# ═══════════════════════════════════════════════════


def test_auto_flip_arabic_safety_chunking_cache_and_deadline():
    tr_mod.clear_translation_cache()

    async def _run():
        call_log: list[tuple[str, str]] = []

        def _handler_auto(request: httpx.Request):
            if "translate.googleapis.com" not in str(request.url):
                return httpx.Response(500)
            tl = request.url.params.get("tl", "")
            form = urllib.parse.parse_qs(request.read().decode("utf-8"))
            q = (form.get("q") or [""])[0]
            call_log.append((tl, q[:20]))
            if tl == "fa":
                if "كيف" in q:
                    return httpx.Response(200, json=[[["چطوری؟", q, None, None]], None, "ar"])
                if "سلام" in q:
                    return httpx.Response(200, json=[[[q, q, None, None]], None, "fa"])
                return httpx.Response(200, json=[[[f"ترجمه({q[:8]})", q, None, None]], None, "en"])
            if tl == "en":
                return httpx.Response(200, json=[[[f"EN({q[:10]})", q, None, None]], None, "fa"])
            return httpx.Response(500)

        t_auto = _make_transport(_handler_auto)

        # ۱) فارسی دارای پچژگ → مستقیم en بدون درخواست اضافه fa
        r_pe = await tr_mod.translate_text("پیشنهاد جالب گربه", http_transport=t_auto)
        assert r_pe.target_lang == "en"
        assert call_log == [("en", "پیشنهاد جالب گربه")]

        # ۲) تکرار همان متن → ضربه مستقیم به کش (قبل از لایه ۱ و بدون HTTP!)
        class _ShouldNotRunClient:
            async def __call__(self, _req):
                raise AssertionError("Cache hit must run BEFORE Layer 1 Telethon!")

        r_cached = await tr_mod.translate_text(
            "پیشنهاد جالب گربه",
            client=_ShouldNotRunClient(),
            input_peer=types.InputPeerChat(chat_id=1),
            msg_id=1,
            http_transport=_make_transport(lambda _r: httpx.Response(500)),
        )
        assert r_cached.cached is True and r_cached.text == r_pe.text

        # ۳) عربی → باید فارسی شود (به انگلیسی نچرخد)
        call_log.clear()
        r_ar = await tr_mod.translate_text("كيف حالك", http_transport=t_auto)
        assert r_ar.target_lang == "fa" and r_ar.text == "چطوری؟"

        # ۴) فارسی بدون پچژگ ("سلام دنیا") → fa برمی‌گرداند/تشخیص می‌دهد → چرخش خودکار یکپارچه کل متن به en
        tr_mod.clear_translation_cache()
        call_log.clear()
        r_no_spec = await tr_mod.translate_text("سلام دنیا", http_transport=t_auto)
        assert r_no_spec.target_lang == "en" and r_no_spec.text.startswith("EN(")
        assert [c[0] for c in call_log] == ["fa", "en"]

        # ۵) متن چندتکه‌ای بلند (> 1500 کاراکتر) ساختار چندپاراگرافی را حفظ می‌کند و کل تکه‌ها یک‌دست به یک زبان می‌روند
        tr_mod.clear_translation_cache()
        call_log.clear()
        p1 = "Hello sentence one. " * 90  # ~1800 chars
        p2 = "Hello sentence two. " * 30  # ~600 chars
        multi_en = f"{p1.strip()}\n\n{p2.strip()}"
        r_multi = await tr_mod.translate_text(multi_en, http_transport=t_auto)
        assert "\n\n" in r_multi.text
        assert all(tl == "fa" for tl, _ in call_log) and len(call_log) >= 2

        # ۶) سقف ۴۰۰۰ کاراکتر + کوتاه‌سازی HTML ایمن پیش از escape
        try:
            await tr_mod.translate_text("a" * 4001, target_lang="fa", http_transport=t_auto)
            raise AssertionError("Expected > 4000 rejection")
        except tr_mod.TranslationError:
            pass

        tricky = "&<>" * 1500  # هر کاراکتر پس از escape بزرگ می‌شود
        formatted = tp.format_translation_output("Src & <Orig>", tricky)
        assert len(formatted) <= tp.MAX_MESSAGE_CHARS <= 4096
        assert formatted.startswith("<blockquote>Src &amp; &lt;Orig&gt;</blockquote>\n")
        # هیچ entity ناقصی مثل &am در انتها وجود نداشته باشد
        assert not formatted.endswith(("&", "&a", "&am", "&l", "&g", "&q", "&qu", "&quo"))

        # ۷) خطای همگانی و deadline → TranslationError امن بدون افشای URL
        tr_mod.clear_translation_cache()

        async def _slow_all(_req: httpx.Request):
            await asyncio.sleep(0.35)
            return httpx.Response(500)

        try:
            await tr_mod.translate_text(
                "Need deadline test",
                target_lang="fa",
                deadline_seconds=0.5,
                http_transport=httpx.MockTransport(_slow_all),
            )
            raise AssertionError("Expected TranslationError on deadline/outage")
        except tr_mod.TranslationError as exc:
            assert "googleapis" not in exc.user_message.lower()
            assert "lingva" not in exc.user_message.lower()
            assert "mymemory" not in exc.user_message.lower()

        # ۸) سقف کش LRU (500 مدخل / قابل تنظیم)
        orig_cap = tr_mod.CACHE_MAX_ENTRIES
        tr_mod.CACHE_MAX_ENTRIES = 3
        tr_mod.clear_translation_cache()
        try:
            for k in range(5):
                tr_mod._put_cached_result(
                    f"item-{k}", "fa", tr_mod.TranslationResult(text=f"out-{k}", target_lang="fa")
                )
            assert tr_mod.translation_cache_size() == 3
            assert tr_mod._get_cached_result("item-0", "fa") is None
            assert tr_mod._get_cached_result("item-4", "fa") is not None
        finally:
            tr_mod.CACHE_MAX_ENTRIES = orig_cap
            tr_mod.clear_translation_cache()

    asyncio.run(_run())


# ═══════════════════════════════════════════════════
# 8) حالت دوگانه (ai در برابر library)، سازگاری کدهای زبان، ریدایرکت لایه ۱ و سوییچر ادمین
# ═══════════════════════════════════════════════════


def test_dual_engine_compatibility_reply_handoff_and_switcher():
    import tempfile
    import bot.admin as admin_mod
    from core import client_manager as cm
    from database import db

    # ۱) تمام دکمه‌های زبان در LANG_CATALOG باید در core/translator.py پذیرفته شوند و بدون auto-flip بمانند
    for code in tp.LANG_CATALOG:
        assert tr_mod.resolve_language_alias(code) == code

    async def _run():
        # بررسی عدم چرخش خودکار وقتی target_lang صریح (مثل fa روی متن فارسی یا en روی انگلیسی) پاس شود
        seen_tl = []

        def _explicit_ok(req: httpx.Request):
            tl = req.url.params.get("tl", "")
            seen_tl.append(tl)
            return httpx.Response(200, json=[[[f"OK:{tl}", "x", None, None]], None, "fa"])

        for code in tp.LANG_CATALOG:
            tr_mod.clear_translation_cache()
            res = await tr_mod.translate_text("پیشنهاد", target_lang=code, http_transport=_make_transport(_explicit_ok))
            assert res.target_lang == code and seen_tl[-1] == tr_mod.normalize_lang_for_provider(code, "google")

        # ۲) تست کامل دکمه پنل در هر دو موتور ai و library + دستکاری‌نشدن دیتابیس سوییچر ادمین
        entitlements.is_feature_allowed = lambda uid, feat: asyncio.sleep(0, result=(feat == "translate"))
        entitlements.get_feature_resolution_detail = lambda uid, feat: asyncio.sleep(
            0,
            result={"allowed": feat == "translate", "source": "tier", "override_mode": None, "unlock_point_cost": 0},
        )
        runtime.bot_username = "selfer_pro_bot"

        prev_dsn = db.DB_DSN
        await db.close_db()
        with tempfile.TemporaryDirectory() as tmp:
            db.DB_DSN = f"sqlite+aiosqlite:///{os.path.join(tmp, 'phase29_dual.db')}"
            await db.init_db()
            orig_load = ai_providers.load_providers
            orig_chat = ai_providers.chat
            orig_tr = tp.translate_text
            try:
                u = await db.create_user(5501, "DualU", "dual55")
                uid = int(u["id"])
                peer = types.InputPeerChannel(channel_id=777, access_hash=999)

                class _FakeSB:
                    def __init__(self):
                        self.handlers = []
                        self.inline_queries = []
                        self.clicks = []
                        self.rpc_calls = []

                    def add_event_handler(self, fn, ev):
                        self.handlers.append((fn, ev))

                    async def get_me(self):
                        return SimpleNamespace(id=5501)

                    async def get_input_entity(self, target):
                        return SimpleNamespace(peer=target)

                    async def inline_query(self, _p, query, entity=None):
                        self.inline_queries.append(query)
                        return [SimpleNamespace(click=lambda cid, reply_to=None: asyncio.sleep(0, result=self.clicks.append((cid, reply_to))))]

                    async def __call__(self, req):
                        self.rpc_calls.append(req)
                        return types.messages.TranslateResult(
                            result=[types.TextWithEntities(text="Caption Telethon OK", entities=[])]
                        )

                    async def send_message(self, chat_id, text, **kwargs):
                        return SimpleNamespace(id=1)

                sb = _FakeSB()
                plugin = TranslatePlugin(sb, uid)
                await plugin.start()
                cmd_fn = next(fn for fn, ev in sb.handlers if isinstance(ev, events.NewMessage))

                # `.ترجمه` روی پیام ریپلای‌شده با کپشن رسانه (raw_text) → ذخیره locator (peer, msg_id) در کش پنل
                ev_rep = SimpleNamespace(
                    out=True,
                    chat_id=-100777,
                    is_reply=True,
                    reply_to_msg_id=88,
                    pattern_match=SimpleNamespace(group=lambda _i: None),
                    get_reply_message=lambda: asyncio.sleep(0, result=SimpleNamespace(id=88, raw_text="متن کپشن", message=None)),
                    get_input_chat=lambda: asyncio.sleep(0, result=peer),
                    delete=lambda: asyncio.sleep(0),
                    edit=lambda *_a, **_kw: asyncio.sleep(0),
                )
                await cmd_fn(ev_rep)
                tok = sb.inline_queries[-1].split(maxsplit=1)[1]
                cached = tp.get_cached_translation(tok)
                assert cached is not None and cached["reply_peer"] == peer and cached["reply_msg_id"] == 88

                # الف) موتور پیش‌فرض: "library" + کلاینت فعال در RAM → لایه ۱ Telethon با صفر تماس AI
                cm.active_clients[uid] = sb
                ai_calls = []

                async def _should_not_ai(*_a, **_kw):
                    ai_calls.append(True)
                    return "AI", "mock"

                ai_providers.load_providers = lambda _cfg=None: [object()]
                ai_providers.chat = _should_not_ai

                class _FakeCB:
                    def __init__(self, data, from_uid):
                        self.data = data
                        self.from_user = SimpleNamespace(id=from_uid)
                        self.answers = []
                        self.edits = []

                    async def answer(self, text=None, show_alert=False):
                        self.answers.append((text, show_alert))

                    async def edit_message_text(self, text, **_kw):
                        self.edits.append(text)

                assert await db.get_translation_engine() == "library"
                q_lib_l1 = _FakeCB(f"tr:en:{tok}:5501", 5501)
                await tp.cb_translate_pick(SimpleNamespace(callback_query=q_lib_l1), None)
                assert not ai_calls
                assert len(sb.rpc_calls) == 1 and sb.rpc_calls[0].id == [88] and sb.rpc_calls[0].to_lang == "en"
                assert "Caption Telethon OK" in q_lib_l1.edits[-1]

                # ب) کلاینت آفلاین باشد (از active_clients حذف شود) → سقوط ایمن به client=None (لایه ۲ HTTP)
                cm.active_clients.pop(uid, None)
                tr_mod.clear_translation_cache()
                called_with_client = []

                async def _tr_offline(txt, target_lang=None, **kw):
                    called_with_client.append(kw.get("client"))
                    return tr_mod.TranslationResult(text="HTTP fallback OK", target_lang=target_lang or "fr", provider="google")

                tp.translate_text = _tr_offline
                q_lib_off = _FakeCB(f"tr:fr:{tok}:5501", 5501)
                await tp.cb_translate_pick(SimpleNamespace(callback_query=q_lib_off), None)
                assert called_with_client == [None] and "HTTP fallback OK" in q_lib_off.edits[-1]

                # پ) خطای TranslationError در library بدون افشای URL
                async def _tr_err(*_a, **_kw):
                    raise tr_mod.TranslationError("❌ سرویس ترجمه موقتاً در دسترس نیست. لطفاً چند لحظه بعد دوباره امتحان کنید.")

                tp.translate_text = _tr_err
                q_lib_err = _FakeCB(f"tr:de:{tok}:5501", 5501)
                await tp.cb_translate_pick(SimpleNamespace(callback_query=q_lib_err), None)
                assert "موقتاً در دسترس نیست" in q_lib_err.edits[-1] and "❌ ❌" not in q_lib_err.edits[-1]
                tp.translate_text = orig_tr

                # ت) سوئیچ پنل ادمین از Library به AI → cb_translate_pick از ai_providers.chat استفاده می‌کند
                q_tog = _FakeCB("admin_toggle_trans_engine", 42)
                await admin_mod.cb_admin_toggle_trans_engine(
                    SimpleNamespace(callback_query=q_tog, effective_user=SimpleNamespace(id=42)), None
                )
                assert await db.get_translation_engine() == "ai"

                async def _fake_ai_chat(msgs, **_kw):
                    ai_calls.append(msgs)
                    return "پاسخ هوشمند AI", "mock"

                ai_providers.chat = _fake_ai_chat
                q_ai = _FakeCB(f"tr:ar:{tok}:5501", 5501)
                await tp.cb_translate_pick(SimpleNamespace(callback_query=q_ai), None)
                assert len(ai_calls) == 1 and "پاسخ هوشمند AI" in q_ai.edits[-1]

                # ث) بررسی سقف طول راهنمای ادمین <= 3600
                cmds_admin = H.section_text_for_user("commands", set(FEATURES), is_admin=True)
                assert len(cmds_admin) <= 3600
            finally:
                cm.active_clients.pop(5501, None)
                ai_providers.load_providers = orig_load
                ai_providers.chat = orig_chat
                tp.translate_text = orig_tr
                tr_mod.clear_translation_cache()
                await db.close_db()
                db.DB_DSN = prev_dsn

    asyncio.run(_run())
