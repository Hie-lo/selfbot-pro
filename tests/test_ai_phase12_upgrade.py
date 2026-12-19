"""
Phase 12 Tests: Isolated AI Transport, Bounded Per-(Owner, Chat) LRU Context,
Media-Generation Refusal, Pre-Split Markdown Tag Stripping & Anti-SSRF Wikimedia Preview.
"""

import asyncio
from io import BytesIO
import os
import sys
import tempfile
import time
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.TemporaryDirectory()
_DB_FILE = os.path.join(_TMP.name, "test_phase12_ai.db")

os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_FILE.replace(os.sep, '/')}"

from core import ai_context, ai_media, ai_providers  # noqa: E402
from database import db  # noqa: E402
from plugins import ai_prompt as ap_mod  # noqa: E402
from plugins.ai_prompt import AIPromptPlugin  # noqa: E402


_JPEG_BYTES = b"\xff\xd8\xff\xe0" + (b"\x11" * 32)
_PNG_BYTES = b"\x89PNG\r\n\x1a\n" + (b"\x22" * 32)


def test_transport_isolation_multi_provider_and_history_immutability():
    async def run():
        ai_context.clear_all()
        sent_payloads: list[tuple[str, dict]] = []

        class _Resp:
            status_code = 200
            text = ""

            def __init__(self, body):
                self._b = body

            def json(self):
                return self._b

        class _FakeHX:
            class TimeoutException(Exception):
                pass

            class TransportError(Exception):
                pass

            class AsyncClient:
                def __init__(self, **_kw):
                    pass

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *_a):
                    return False

                async def post(self, url, json=None, headers=None):
                    sent_payloads.append((url, json))
                    if "generateContent" in url:
                        return _Resp({"candidates": [{"content": {"parts": [{"text": "پاسخ جمنای"}]}}]})
                    return _Resp({"choices": [{"message": {"content": "پاسخ اوپن"}}]})

        orig_http = ai_providers._http
        ai_providers._http = lambda: _FakeHX
        try:
            # 1) تماس سطح پایین ایزوله بدون history (شکل قدیمی و system_prompt اختصاصی بدون نشت مکالمه)
            ai_context.append_turn(1, 100, "حرف قبلی", "جواب قبلی")
            p_openai = ai_providers.Provider("oai", "openai", "https://api.example.com/v1", "gpt-4o-mini", ["k"])
            ans1, _ = await ai_providers.chat(
                "یادآوری فردا ساعت ۹",
                providers=[p_openai],
                system_prompt="RETURN JSON ONLY",
                history=None,
            )
            assert ans1 == "پاسخ اوپن"
            body1 = sent_payloads[-1][1]
            assert body1["messages"] == [
                {"role": "system", "content": "RETURN JSON ONLY"},
                {"role": "user", "content": "یادآوری فردا ساعت ۹"},
            ]

            # 2) ارسال تاریخچه به هر دو آداپتور OpenAI و Gemini بین system و user
            hist = ai_context.get_history(1, 100)
            hist.append({"role": "user", "content": "تغییر بیرونی"})
            hist[0]["content"] = "دستکاری‌شده"
            assert ai_context.get_history(1, 100)[0]["content"] == "حرف قبلی"

            clean_hist = ai_context.get_history(1, 100)
            await ai_providers.chat(
                [{"role": "user", "content": "سوال دوم"}],
                providers=[p_openai],
                system_prompt="SYS_12",
                history=clean_hist,
            )
            assert [m["role"] for m in sent_payloads[-1][1]["messages"]] == [
                "system", "user", "assistant", "user"
            ]

            p_gem = ai_providers.Provider("gem", "gemini", "https://generativelanguage.googleapis.com/v1beta", "gemini-2.0-flash", ["kg"])
            ans2, _ = await ai_providers.chat(
                [{"role": "user", "content": "سوال دوم"}],
                providers=[p_gem],
                system_prompt="SYS_GEM",
                history=clean_hist,
            )
            assert ans2 == "پاسخ جمنای"
            gem_body = sent_payloads[-1][1]
            assert gem_body["systemInstruction"]["parts"][0]["text"] == "SYS_GEM"
            assert [c["role"] for c in gem_body["contents"]] == ["user", "model", "user"]
        finally:
            ai_providers._http = orig_http
            ai_context.clear_all()

    asyncio.run(run())


def test_context_lru_isolation_ttl_caps_and_reply_continuity():
    ai_context.clear_all()

    # ایزولاسیون چندکاربره و PV vs گروه
    ai_context.append_turn(10, 500, "PV user A", "Ans A1", _now=100.0)
    ai_context.append_turn(10, 999, "Group user A", "Ans A2", _now=100.0)
    ai_context.append_turn(20, 999, "Group user B", "Ans B1", _now=100.0)
    assert len(ai_context.get_history(10, 500, _now=110.0)) == 2
    assert ai_context.get_history(10, 999, _now=110.0)[0]["content"] == "Group user A"
    assert ai_context.get_history(20, 999, _now=110.0)[0]["content"] == "Group user B"

    # TTL لغزنده: 2600s تمدید می‌شود، >2700s پاک می‌شود
    assert len(ai_context.get_history(10, 500, _now=2600.0)) == 2
    assert len(ai_context.get_history(10, 500, _now=5200.0)) == 2  # refreshed at 2600 -> 5200-2600=2600<=2700
    assert ai_context.get_history(10, 500, _now=8001.0) == []

    # خالی یا تک‌طرفه ذخیره نمی‌شود
    ai_context.append_turn(10, 501, "   ", "resp", _now=100.0)
    ai_context.append_turn(10, 501, "req", "  \n ", _now=100.0)
    assert ai_context.get_history(10, 501, _now=101.0) == []

    # خطوط تزئینی خالص اگر بعد از نرمال‌سازی خالی شوند هرگز در تاریخچه ثبت نمی‌شوند
    ai_context.append_turn(10, 501, "---\n━━━\n   ", "resp", _now=100.0)
    ai_context.append_turn(10, 501, "req", "  ===\n--- ", _now=100.0)
    assert ai_context.get_history(10, 501, _now=101.0) == []

    # آزمایش فشرده‌سازی نوبت‌های قدیمی بر اساس تازگی (۵ نوبت واقعی ۳۰۰/۸۰۰ -> هر ۵ نوبت در <= 3800)
    for i in range(7):
        u_txt = f"U{i}-" + ("word " * 60)
        a_txt = f"A{i}-" + ("info " * 160)
        ai_context.append_turn(10, 600, u_txt, a_txt, _now=100.0 + i)
    h600 = ai_context.get_history(10, 600, _now=120.0)
    assert len(h600) == 10
    assert [m["role"] for m in h600] == ["user", "assistant"] * 5
    # نوبت‌های قدیمی‌تر (۰..۲ در خروجی = نوبت ۳..۵ از انتها) محدود به 180 / 280 می‌شوند
    assert h600[0]["content"].startswith("U2-") and len(h600[0]["content"]) <= 180
    assert h600[1]["content"].startswith("A2-") and len(h600[1]["content"]) <= 280
    # ۲ نوبت آخر (۴ جفت انتها) جزئیات خود را (> 280 برای دستیار) حفظ می‌کنند
    assert len(h600[-1]["content"]) > 280 and len(h600[-1]["content"]) <= 1200
    assert sum(len(m["content"]) for m in h600) <= 3800

    # آزمایش سقف سراسری با جفت اتمیک: ۵ نوبت پر (500 + 1200 هر کدام) هرگز >3800 یا نیم‌جفت نمی‌شود
    ai_context.clear_all()
    for i in range(5):
        ai_context.append_turn(10, 601, f"U{i}-" + ("u" * 700), f"A{i}-" + ("a" * 1500), _now=100.0 + i)
    h601 = ai_context.get_history(10, 601, _now=120.0)
    assert len(h601) % 2 == 0 and len(h601) >= 4
    assert [m["role"] for m in h601] == ["user", "assistant"] * (len(h601) // 2)
    assert sum(len(m["content"]) for m in h601) <= 3800
    h601[0]["content"] = "MUTATED"
    assert ai_context.get_history(10, 601, _now=121.0)[0]["content"] != "MUTATED"

    # LRU برای بیش از 300 گفتگو
    ai_context.clear_all()
    for cid in range(1, 306):
        ai_context.append_turn(1, cid, f"u{cid}", f"a{cid}", _now=1000.0 + cid)
    assert ai_context.context_size() == 300
    assert ai_context.get_history(1, 1, _now=1400.0) == []
    assert len(ai_context.get_history(1, 305, _now=1400.0)) == 2

    # قالب نقل‌قول (<=350 و پرامپت خالی روی ریپلای) + اولویت پویا برای پرسش کاربر
    q_fmt = ai_context.format_stored_user_turn(
        "",
        quoted_text="[IMG: Evil] " + ("ک" * 500),
        has_reply=True,
    )
    assert q_fmt and "[IMG:" not in q_fmt and len(q_fmt) <= 500
    assert q_fmt.startswith('[نقل‌قول]: "') and len(q_fmt) <= 365

    # (الف) نقل‌قول ۲۰۰۰ کاراکتری + پرسش ۱۲۰ کاراکتری -> کل پرسش بدون برش می‌ماند
    long_q_2k = "ق" * 2000
    short_p_120 = "چ" * 120
    packed_a = ai_context.format_stored_user_turn(short_p_120, quoted_text=long_q_2k, has_reply=True)
    assert short_p_120 in packed_a and len(packed_a) <= 500

    # (ب) نقل‌قول ۲۰ کاراکتری + پرسش ۴۲۰ کاراکتری -> هر دو کامل بدون کوتاه‌کردن اضافی حفظ می‌شوند!
    tiny_q_20 = "متن کوتاه بیست حرفی"
    long_p_420 = ("پرسش " * 84)[:420].strip()
    packed_b = ai_context.format_stored_user_turn(long_p_420, quoted_text=tiny_q_20, has_reply=True)
    assert long_p_420 in packed_b and tiny_q_20 in packed_b and len(packed_b) <= 500

    # پاک‌سازی کد-امن (فنس بسته، فنس باز، خطوط تزئینی، ZWNJ \u200c و snake_case)
    raw_mixed = (
        "سلام   دنیا\u200cی   خوب\n"
        "━━━━━━━━━━━━\n"
        "---   \n"
        "```python\n"
        "def   my_snake_case():\n"
        "    ---\n"
        "    return   1\n"
        "```\n"
        "snake_case   بیرون   هم   می‌ماند\u200c"
    )
    normed = ai_context.normalize_context_text(raw_mixed)
    assert "سلام دنیا\u200cی خوب" in normed
    assert "━━━━━━━━━━━━" not in normed
    assert "my_snake_case" in normed
    assert "    ---\n    return   1" in normed
    assert "snake_case بیرون هم می\u200cماند" in normed

    # فنس باز نباید خطا بدهد
    assert "    kept_spaces   here" in ai_context.normalize_context_text("```\n    kept_spaces   here")

    # Head + Tail compaction حفظ ابتدا و انتهای پاسخ شماره‌دار، رشته بی‌فاصله و سقف‌های کوچک
    numbered = "\n".join(f"item {i}: " + ("توضیح " * 28) for i in range(1, 11))
    comp = ai_context.compact_text(numbered, 450)
    assert len(comp) <= 450
    assert "item 1:" in comp and ("item 10:" in comp or numbered[-30:] in comp)
    assert len(ai_context.compact_text("x" * 1000, 120)) == 120
    assert len(ai_context.compact_text("x" * 100, 12)) == 12
    assert ai_context.compact_text("hello", 0) == ""
    assert ai_context.compact_text("hello", -5) == ""
    ai_context.clear_all()


def test_tag_extraction_intent_guard_and_system_prompt():
    # بررسی قوانین پرامپت سیستمی
    sys_p = ai_media.CONVERSATIONAL_SYSTEM_PROMPT
    assert "text-only" in sys_p and "CANNOT generate" in sys_p
    assert "[IMG:" in sys_p and "[متن پیام ریپلای‌شده]" in sys_p

    # پاک‌سازی مارک‌داون اطراف تگ
    for raw in (
        "تخت جمشید در شیراز است.\n`[img: Persepolis]`.",
        "تخت جمشید در شیراز است.\n**[IMG: Persepolis]**",
        "تخت جمشید در شیراز است.\n[IMG: Persepolis]",
    ):
        txt, q = ai_media.extract_image_query(raw)
        assert txt == "تخت جمشید در شیراز است."
        assert q == "Persepolis"

    # فقط تگ -> بدنه جایگزین غیرخالی
    only_txt, only_q = ai_media.extract_image_query("[IMG: Eiffel Tower]")
    assert only_txt == ai_media.EMPTY_IMAGE_FALLBACK and only_q == "Eiffel Tower"

    # تگ‌های مخرب / SSRF حذف می‌شوند ولی استخراج نمی‌شوند
    for bad in ("[IMG: http://127.0.0.1/admin]", "[IMG: ../../etc/passwd]", "[IMG: a]"):
        t_clean, t_q = ai_media.extract_image_query(f"پاسخ.\n{bad}")
        assert "[IMG" not in t_clean and t_clean == "پاسخ."
        assert t_q is None

    # محافظ قصد تولید رسانه بدون مثبت کاذب تاریخی
    assert ai_media.has_media_generation_intent("یه عکس از گربه بساز") is True
    assert ai_media.has_media_generation_intent("ساخت لوگو و تصویر") is True
    assert ai_media.has_media_generation_intent("please draw a video logo") is True
    assert ai_media.has_media_generation_intent("generate an image of a cat") is True

    assert ai_media.has_media_generation_intent("تخت جمشید را چه کسی ساخت؟") is False
    assert ai_media.has_media_generation_intent("برج ایفل کی ساخته شد؟") is False
    assert ai_media.has_media_generation_intent("پرچم ایران چه شکلی است؟") is False


def test_wikimedia_fetch_ssrf_opensearch_redirects_and_magic_bytes():
    class _FakeResp:
        def __init__(self, status_code: int, *, json_data=None, headers=None, chunks=None):
            self.status_code = status_code
            self._json = json_data
            self.headers = headers or {}
            self._chunks = chunks or []

        def json(self):
            if isinstance(self._json, Exception):
                raise self._json
            return self._json

        async def aiter_bytes(self, chunk_size=32768):
            del chunk_size
            for ch in self._chunks:
                yield ch

    class _FakeStreamCtx:
        def __init__(self, resp):
            self._r = resp

        async def __aenter__(self):
            return self._r

        async def __aexit__(self, *_a):
            return False

    def _run_fetch(title: str, router):
        class _Client:
            def __init__(self, **_kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return False

            async def get(self, url, **kw):
                return await router("GET", url, kw)

            def stream(self, method, url, **kw):
                return _FakeStreamCtx(router("STREAM", url, kw))

        class _HX:
            AsyncClient = _Client

        orig_http = ai_media._http
        ai_media._http = lambda: _HX
        try:
            return asyncio.run(ai_media.fetch_wikipedia_preview(title))
        finally:
            ai_media._http = orig_http

    # 1) فارسی -> اول fa.wikipedia.org، تصویر svg.png تامبنیل با Magic Bytes PNG معتبر
    seen_urls: list[str] = []

    def _router_fa(mode, url, _kw):
        seen_urls.append(url)
        if mode == "GET":
            async def _coro():
                return _FakeResp(
                    200,
                    json_data={
                        "type": "standard",
                        "title": "پرچم <ایران>\n\t!",
                        "thumbnail": {"source": "https://upload.wikimedia.org/wikipedia/commons/thumb/320px-Flag_of_Iran.svg.png"},
                    },
                )
            return _coro()
        return _FakeResp(200, headers={"Content-Type": "image/png", "Content-Length": str(len(_PNG_BYTES))}, chunks=[_PNG_BYTES])

    res1 = _run_fetch("پرچم ایران", _router_fa)
    assert res1 is not None and seen_urls[0].startswith("https://fa.wikipedia.org/")
    assert res1[0] == _PNG_BYTES and res1[1] == "preview.png" and res1[2] == "پرچم <ایران> !"

    # 2) HTTP 404 -> OpenSearch fallback + ریدایرکت نسبی 1-hop در en.wikipedia.org
    def _router_os(mode, url, _kw):
        if mode == "GET":
            async def _coro():
                if url.endswith("/page/summary/Persepolis_Iran"):
                    return _FakeResp(404)
                if "action=opensearch" in url:
                    return _FakeResp(200, json_data=["Persepolis_Iran", ["Persepolis"]])
                if url.endswith("/page/summary/Persepolis"):
                    return _FakeResp(302, headers={"Location": "/api/rest_v1/page/summary/Persepolis_Canonical"})
                if url.endswith("/page/summary/Persepolis_Canonical"):
                    return _FakeResp(
                        200,
                        json_data={
                            "type": "standard",
                            "title": "Persepolis",
                            "thumbnail": {"source": "https://upload.wikimedia.org/p.jpg"},
                        },
                    )
                return _FakeResp(404)
            return _coro()
        return _FakeResp(200, headers={"Content-Type": "image/jpeg; charset=binary"}, chunks=[_JPEG_BYTES])

    res2 = _run_fetch("Persepolis Iran", _router_os)
    assert res2 is not None and res2[0] == _JPEG_BYTES and res2[1] == "preview.jpg"

    # 3) مسدودسازی ریدایرکت به میزبان خارجی / پورت سفارشی / یوزراینفو / ساب‌دامین جعلی / http
    for bad_loc in (
        "https://evil.com/x.jpg",
        "https://upload.wikimedia.org:8443/x.jpg",
        "https://upload.wikimedia.org@evil.com/x.jpg",
        "https://upload.wikimedia.org.evil.com/x.jpg",
        "http://127.0.0.1/secret.jpg",
    ):
        def _router_ssrf(mode, url, _kw, bl=bad_loc):
            if mode == "GET":
                async def _c():
                    return _FakeResp(200, json_data={"type": "standard", "title": "Cat", "thumbnail": {"source": "https://upload.wikimedia.org/a.jpg"}})
                return _c()
            return _FakeResp(302, headers={"Location": bl})

        assert _run_fetch("Cat", _router_ssrf) is None

    # 4) disambiguation رد می‌شود
    def _router_disambig(mode, url, _kw):
        async def _c():
            return _FakeResp(200, json_data={"type": "disambiguation", "title": "Mercury"})
        return _c()

    assert _run_fetch("Mercury", _router_disambig) is None

    # 5) MIME و Magic Bytes نامعتبر رد می‌شوند
    for mime, chunk in (
        ("image/svg+xml", b"<svg></svg>"),
        ("image/webp", b"RIFF0000WEBP"),
        ("text/html", b"<html>nope</html>"),
        ("image/jpeg", b"<html>fake jpeg</html>"),
    ):
        def _router_bad_mime(mode, url, _kw, mm=mime, ck=chunk):
            if mode == "GET":
                async def _c():
                    return _FakeResp(200, json_data={"type": "standard", "title": "Cat", "thumbnail": {"source": "https://upload.wikimedia.org/a.jpg"}})
                return _c()
            return _FakeResp(200, headers={"Content-Type": mm}, chunks=[ck])

        assert _run_fetch("Cat", _router_bad_mime) is None

    # 6) Content-Length > 2MB باید با صفر بایت خوانده‌شده فوراً رد شود
    stream_reads = [0]

    class _AbortResp(_FakeResp):
        async def aiter_bytes(self, chunk_size=32768):
            stream_reads[0] += 1
            yield _JPEG_BYTES

    def _router_cl_big(mode, url, _kw):
        if mode == "GET":
            async def _c():
                return _FakeResp(200, json_data={"type": "standard", "title": "Cat", "thumbnail": {"source": "https://upload.wikimedia.org/big.jpg"}})
            return _c()
        return _AbortResp(200, headers={"Content-Type": "image/jpeg", "Content-Length": str((2 * 1024 * 1024) + 1)})

    assert _run_fetch("Cat", _router_cl_big) is None
    assert stream_reads[0] == 0

    # 7) استریم بدون Content-Length بیش از 2MB قطع می‌شود
    def _router_stream_big(mode, url, _kw):
        if mode == "GET":
            async def _c():
                return _FakeResp(200, json_data={"type": "standard", "title": "Cat", "thumbnail": {"source": "https://upload.wikimedia.org/big2.jpg"}})
            return _c()
        return _FakeResp(200, headers={"Content-Type": "image/jpeg"}, chunks=[b"\xff\xd8\xff" + (b"x" * (1024 * 1024)), b"y" * (1024 * 1024 + 50)])

    assert _run_fetch("Cat", _router_stream_big) is None

    # 8) بودجه باقیمانده <= 1.5s از OpenSearch صرف‌نظر می‌کند و تایم‌اوت کلی از طریق wait_for با خطای کرش برنمی‌گردد
    os_hits = [0]

    def _router_slow_404(mode, url, _kw):
        async def _c():
            if "action=opensearch" in url:
                os_hits[0] += 1
            return _FakeResp(404)
        return _c()

    orig_timeout = ai_media.TOTAL_FETCH_TIMEOUT
    ai_media.TOTAL_FETCH_TIMEOUT = 1.0
    try:
        assert _run_fetch("Missing Title", _router_slow_404) is None
        assert os_hits[0] == 0
    finally:
        ai_media.TOTAL_FETCH_TIMEOUT = orig_timeout

    async def _run_sem_timeout():
        orig_t = ai_media.TOTAL_FETCH_TIMEOUT
        ai_media.TOTAL_FETCH_TIMEOUT = 0.05
        sem = ai_media._get_fetch_semaphore()
        await sem.acquire()
        await sem.acquire()
        try:
            res = await ai_media.fetch_wikipedia_preview("Cat")
            assert res is None
        finally:
            sem.release()
            sem.release()
            ai_media.TOTAL_FETCH_TIMEOUT = orig_t

    asyncio.run(_run_sem_timeout())


def test_plugin_e2e_reset_history_reply_pre_split_and_forbidden_media():
    async def run():
        await db.close_db()
        if os.path.exists(_DB_FILE):
            os.remove(_DB_FILE)
        await db.init_db()
        ai_context.clear_all()

        adm = await db.create_user(42, "Admin")
        u_other = await db.create_user(909, "OtherUser")

        class _Client:
            def __init__(self, *, forbid_media=False):
                self.handlers = []
                self.sent_msgs = []
                self.sent_files = []
                self.forbid_media = forbid_media

            def add_event_handler(self, fn, ev):
                self.handlers.append((fn, ev))

            def remove_event_handler(self, *_a, **_kw):
                pass

            async def send_message(self, chat_id, text, **kw):
                self.sent_msgs.append((chat_id, text, kw))
                return SimpleNamespace(id=777)

            async def send_file(self, chat_id, file_obj, **kw):
                if self.forbid_media:
                    raise RuntimeError("ChatSendMediaForbiddenError")
                data = file_obj.read() if isinstance(file_obj, BytesIO) else b""
                self.sent_files.append((chat_id, data, getattr(file_obj, "name", None), kw))

        class _Ev:
            def __init__(self, raw_text: str, *, chat_id=888, reply=None, eid=123):
                self.id = eid
                self.out = True
                self.chat_id = chat_id
                self.raw_text = raw_text
                self.is_reply = reply is not None
                self.reply_to_msg_id = 55 if reply is not None else None
                self._reply = reply
                self.edits = []
                self.edit_kwargs = []
                self.pattern_match = ap_mod._PROMPT_RE.match(raw_text)

            async def get_reply_message(self):
                return self._reply

            async def edit(self, text, **kw):
                self.edits.append(text)
                self.edit_kwargs.append(kw)

        cl = _Client()
        pl = AIPromptPlugin(cl, adm["id"])
        await pl.start()
        cmd = cl.handlers[-1][0]

        orig_load = ai_providers.load_providers
        orig_chat = ai_providers.chat
        orig_fetch = ai_media.fetch_wikipedia_preview

        ai_providers.load_providers = lambda _c=None: [
            ai_providers.Provider("m", "openai", "https://api.example.com/v1", "gpt-4o-mini", ["k"])
        ]

        chat_log: list[tuple[list, list]] = []

        async def _fake_chat(messages, **kw):
            chat_log.append((messages, kw.get("history") or []))
            return ("A" * 4500) + "\n**[IMG: Persepolis]**", "m"

        ai_providers.chat = _fake_chat
        ai_media.fetch_wikipedia_preview = lambda q: asyncio.sleep(0, result=(_JPEG_BYTES, "preview.jpg", "Persepolis <Site>"))

        try:
            # ۱) پرسش بیش از 4000 کاراکتر با تگ مارک‌داون -> تگ پیش از تقسیم پاک و عکس پس از متن ارسال می‌شود
            ev1 = _Ev(".پرامپت تخت جمشید کجاست؟", eid=201)
            await cmd(ev1)
            assert len(chat_log) == 1 and chat_log[0][1] == []
            assert "[IMG:" not in ev1.edits[-1] and "**" not in ev1.edits[-1]
            assert len(ev1.edits[-1]) <= 4000
            assert cl.sent_msgs and "[IMG:" not in cl.sent_msgs[-1][1]
            assert len(cl.sent_files) == 1
            f_chat, f_bytes, f_name, f_kw = cl.sent_files[0]
            assert f_chat == 888 and f_bytes == _JPEG_BYTES and f_name == "preview.jpg"
            assert f_kw["force_document"] is False and f_kw["parse_mode"] is None
            assert f_kw["reply_to"] == 777 and f_kw["caption"] == "🖼 Persepolis <Site>"

            # ۲) ریپلای طولانی در نوبت دوم: تا ۳۰۰۰ کاراکتر به AI می‌رود ولی تاریخچه فشرده (<=500) ذخیره می‌شود
            rep_long = "ب" * 3400 + " [IMG: BadTag]"
            rep = SimpleNamespace(raw_text=rep_long, message=rep_long, media=None)
            ev2 = _Ev(".پرامپت خلاصه کن", reply=rep, eid=202)
            await cmd(ev2)
            assert len(chat_log[1][1]) == 2  # تاریخچه نوبت ۱ ارسال شد
            sent_u2 = chat_log[1][0][1]["content"]
            assert "[متن پیام ریپلای‌شده]:" in sent_u2 and ("ب" * 3000) in sent_u2 and ("ب" * 3001) not in sent_u2
            h_after2 = ai_context.get_history(adm["id"], 888)
            assert len(h_after2) == 4 and len(h_after2[2]["content"]) <= 500

            # کاربر دوم در همان چت 888 هیچ تاریخچه‌ای از کاربر اول نمی‌بیند!
            assert ai_context.get_history(u_other["id"], 888) == []

            # ۳) ریست بدون کسر سهمیه و بدون تماس با API
            calls_before = len(chat_log)
            ev_rst = _Ev(".پرامپت ریست")
            await cmd(ev_rst)
            assert len(chat_log) == calls_before
            assert "پاک شد" in ev_rst.edits[-1]
            assert ai_context.get_history(adm["id"], 888) == []

            # ۳.۵) شکست API نباید تاریخچه را آلوده کند
            async def _fail_chat(*_a, **_kw):
                raise RuntimeError("api_boom")

            ai_providers.chat = _fail_chat
            ev_fail = _Ev(".پرامپت پیام خطادار")
            await cmd(ev_fail)
            assert ai_context.get_history(adm["id"], 888) == []

            # ۴) درخواست ساخت عکس -> عدم واکشی ویکی‌مدیا حتی اگر مدل تگ بدهد
            async def _fake_chat_gen(messages, **kw):
                chat_log.append((messages, kw.get("history") or []))
                return "من فقط دستیار متنی هستم.\n[IMG: Cat]", "m"

            ai_providers.chat = _fake_chat_gen
            fetches = [0]

            async def _count_fetch(_q):
                fetches[0] += 1
                return (_JPEG_BYTES, "preview.jpg", "Cat")

            ai_media.fetch_wikipedia_preview = _count_fetch
            ev_gen = _Ev(".پرامپت یه عکس از گربه بساز")
            await cmd(ev_gen)
            assert fetches[0] == 0 and "[IMG:" not in ev_gen.edits[-1]

            # ۵) خطای شکست ارسال مدیا در گروه نباید متن اصلی را خراب کند
            cl.forbid_media = True
            ai_media.fetch_wikipedia_preview = lambda q: asyncio.sleep(0, result=(_JPEG_BYTES, "preview.jpg", "Cat"))
            ai_providers.chat = lambda m, **kw: asyncio.sleep(0, result=("گربه یک پستاندار است.\n[IMG: Cat]", "m"))
            ev_forbid = _Ev(".پرامپت گربه چیه؟")
            await cmd(ev_forbid)
            assert "گربه یک پستاندار است." in ev_forbid.edits[-1]
        finally:
            ai_providers.load_providers = orig_load
            ai_providers.chat = orig_chat
            ai_media.fetch_wikipedia_preview = orig_fetch
            ai_context.clear_all()

    asyncio.run(run())


def test_wikimedia_view_intent_ua_headers_dangling_prompt_and_warning_logs(caplog):
    # 1) پرسش دیدن عکس واقعی نباید به عنوان تولید تصویر رد شود
    assert ai_media.has_media_generation_intent("عکسی چیزی هم ازش هست که ببینم ؟") is False
    assert "NEVER write dangling" in ai_media.CONVERSATIONAL_SYSTEM_PROMPT
    assert "SelfbotPro/1.0 (" in ai_media.WIKI_USER_AGENT and "@" in ai_media.WIKI_USER_AGENT

    # 2) هدر User-Agent استاندارد و لاگ warning روی خطاهای ویکی‌مدیا
    seen_headers: list[dict] = []

    class _Resp:
        def __init__(self, status_code: int, *, json_data=None, headers=None, chunks=None):
            self.status_code = status_code
            self._json = json_data
            self.headers = headers or {}
            self._chunks = chunks or []

        def json(self):
            return self._json

        async def aiter_bytes(self, chunk_size=32768):
            del chunk_size
            for ch in self._chunks:
                yield ch

    class _StreamCtx:
        def __init__(self, resp):
            self._r = resp

        async def __aenter__(self):
            return self._r

        async def __aexit__(self, *_a):
            return False

    class _ClientFail403:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def get(self, url, **kw):
            seen_headers.append(dict(kw.get("headers") or {}))
            return _Resp(403)

        def stream(self, method, url, **kw):
            return _StreamCtx(_Resp(403))

    class _HXFail:
        AsyncClient = _ClientFail403

    orig_http = ai_media._http
    ai_media._http = lambda: _HXFail
    try:
        with caplog.at_level("WARNING", logger="core.ai_media"):
            res = asyncio.run(ai_media.fetch_wikipedia_preview("Persepolis"))
        assert res is None
        assert seen_headers and seen_headers[0].get("User-Agent") == ai_media.WIKI_USER_AGENT
        assert any("403" in rec.message for rec in caplog.records)
    finally:
        ai_media._http = orig_http
