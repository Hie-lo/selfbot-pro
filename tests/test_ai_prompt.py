"""
تست‌های جامع دسترسی و عملکرد پلاگین پرامپت مستقیم AI (.ai / .پرامپت):
  • مهاجرت و پیش‌فرض has_ai_prompt_access (ادمین ۱ / کاربر ۰) + دکمه‌ی پنل ادمین
  • بلاک بی‌صدای کاربر غیرمجاز
  • پرامپت متنی، ریپلای با حصار تزریق <replied_message> و پرامپت کوتاه سیستمی
  • پیش‌چک حجم فایل، فشرده‌سازی عکس با PIL تا max 1024px + detail='low'
  • خطای MediaNotSupportedByAIError برای ویدیو/ویس و جداکردن پاسخ >4000 کاراکتر
"""

import asyncio
from io import BytesIO
import os
import sqlite3
import sys
import tempfile

from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.TemporaryDirectory()
_DB_FILE = os.path.join(_TMP.name, "test_ai_prompt.db")

os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_FILE.replace(os.sep, '/')}"

from telethon import events                                    # noqa: E402
from telethon.tl import types                                  # noqa: E402

from bot import admin as admin_mod                             # noqa: E402
from bot.keyboards import admin_user_kb                        # noqa: E402
from core import ai_providers                                  # noqa: E402
from core.ai_providers import MediaNotSupportedByAIError       # noqa: E402
from database import db                                        # noqa: E402
from plugins import ai_prompt as ap_mod                        # noqa: E402
from plugins.ai_prompt import AIPromptPlugin                   # noqa: E402


class _FakeQuery:
    def __init__(self, data: str, user_id: int):
        self.data = data
        self.from_user = type("U", (), {"id": user_id})()
        self.answers = []
        self.edits = []

    async def answer(self, text=None, show_alert=False):
        self.answers.append((text, show_alert))

    async def edit_message_text(self, text, reply_markup=None, parse_mode=None):
        self.edits.append((text, reply_markup, parse_mode))


class _FakeClient:
    def __init__(self):
        self.handlers = []
        self.sent = []
        self.downloads = 0
        self.download_payload: bytes | None = None

    def add_event_handler(self, fn, ev):
        self.handlers.append((fn, ev))

    def remove_event_handler(self, *a, **kw):
        pass

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text))
        return True

    async def download_media(self, reply, file=None):
        self.downloads += 1
        if file and self.download_payload is not None:
            with open(file, "wb") as f:
                f.write(self.download_payload)
            return file
        return None


class _FakeEvent:
    def __init__(self, raw_text: str, reply=None):
        self.out = True
        self.chat_id = 555
        self.raw_text = raw_text
        self.is_reply = reply is not None
        self.reply_to_msg_id = 10 if reply is not None else None
        self._reply = reply
        self.edits = []
        self.edit_kwargs = []
        self.pattern_match = ap_mod._PROMPT_RE.match(raw_text)

    async def get_reply_message(self):
        return self._reply

    async def edit(self, text, **kwargs):
        self.edits.append(text)
        self.edit_kwargs.append(kwargs)


async def main():
    # 1) جدول قدیمی بدون has_ai_prompt_access + وجود ادمین قبلی
    con = sqlite3.connect(_DB_FILE)
    con.execute(
        "CREATE TABLE users ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "telegram_id BIGINT UNIQUE NOT NULL, "
        "phone_enc TEXT, phone_hash VARCHAR(64), "
        "first_name VARCHAR(255) DEFAULT '', username VARCHAR(255) DEFAULT '', "
        "plan VARCHAR(20) DEFAULT 'free', plan_expires_at TEXT, "
        "is_active BOOLEAN DEFAULT 1, is_banned BOOLEAN DEFAULT 0, "
        "has_ai_access BOOLEAN DEFAULT 0, "
        "language VARCHAR(5) DEFAULT 'fa', created_at TEXT, last_seen_at TEXT)"
    )
    con.execute("INSERT INTO users (telegram_id, first_name) VALUES (42, 'OldAdmin')")
    con.execute("INSERT INTO users (telegram_id, first_name) VALUES (101, 'OldUser')")
    con.commit()
    con.close()

    await db.init_db()

    try:
        adm = await db.get_user(42)
        usr = await db.get_user(101)
        assert adm["has_ai_prompt_access"] is True
        assert usr["has_ai_prompt_access"] is False

        fresh_user = await db.create_user(808, "Fresh")
        assert fresh_user["has_ai_prompt_access"] is False

        # دکمه و هندلر پنل ادمین
        kb_off = str(admin_user_kb(808, False, {}, user_id=fresh_user["id"], has_ai_prompt_access=False))
        assert "✨ دسترسی پرامپت AI: 🔴 غیرفعال" in kb_off

        q_deny = _FakeQuery(f"adm_ai_prompt:{fresh_user['id']}", 808)
        await admin_mod.cb_admin_ai_prompt_access(
            type("Upd", (), {"callback_query": q_deny, "effective_user": q_deny.from_user})(), None
        )
        assert q_deny.answers[0][1] is True and not q_deny.edits

        q_ok = _FakeQuery(f"adm_ai_prompt:{fresh_user['id']}", 42)
        await admin_mod.cb_admin_ai_prompt_access(
            type("Upd", (), {"callback_query": q_ok, "effective_user": q_ok.from_user})(), None
        )
        assert (await db.get_user_by_db_id(fresh_user["id"]))["has_ai_prompt_access"] is True
        assert "✨ دسترسی پرامپت AI: 🟢 فعال" in str(q_ok.edits[0][1])

        # 2) پلاگین روی کاربر غیرمجاز کاملاً ساکت است
        client = _FakeClient()
        plugin_denied = AIPromptPlugin(client, usr["id"])
        await plugin_denied.start()
        cmd_denied = client.handlers[-1][0]

        orig_chat = ai_providers.chat
        orig_load = ai_providers.load_providers
        chat_calls = []

        async def _spy_chat(messages, **kwargs):
            chat_calls.append((messages, kwargs))
            return "پاسخ تستی", "mock"

        ai_providers.load_providers = lambda _cfg=None: [ai_providers.Provider("mock", "openai", "https://api.example.com/v1", "gpt-4o-mini", ["k"])]
        ai_providers.chat = _spy_chat

        try:
            ev_blocked = _FakeEvent(".ai سلام")
            await cmd_denied(ev_blocked)
            assert chat_calls == [] and client.sent == [] and len(ev_blocked.edits) == 1 and "🔒" in ev_blocked.edits[-1]

            # 3) کاربر مجاز: زیرفرمان .ai روشن نباید پردازش شود
            plugin_ok = AIPromptPlugin(client, adm["id"])
            await plugin_ok.start()
            cmd_ok = client.handlers[-1][0]

            ev_sub = _FakeEvent(".ai روشن")
            await cmd_ok(ev_sub)
            assert chat_calls == [] and ev_sub.edits == []

            # 4) متن + ریپلای + دفاع تزریق پرامپت و برش 3000 کاراکتر
            long_reply_txt = "A" * 3500
            rep_txt_msg = type("Rep", (), {"raw_text": long_reply_txt, "message": long_reply_txt, "media": None})()
            ev_txt = _FakeEvent(".پرامپت خلاصه کن", reply=rep_txt_msg)
            await cmd_ok(ev_txt)
            assert len(chat_calls) == 1
            msgs, kw = chat_calls[0]
            assert kw["max_tokens"] == 1000 and kw["attempts"] == 1
            assert len(msgs) == 2
            assert "<replied_message>" in msgs[0]["content"]
            assert "<replied_message>\n" + ("A" * 3000) + "\n</replied_message>" in msgs[1]["content"]
            assert ev_txt.edits[-1] == "<blockquote>خلاصه کن:</blockquote>\nپاسخ تستی"
            assert ev_txt.edit_kwargs[-1].get("parse_mode") == "html"

            # 4.5) پرامپت مخفی [[...]] + کاراکترهای خاص HTML + پرامپت تماماً مخفی + [[ باز
            assert ap_mod.parse_hidden_prompt("معنی کن [[با لحن\nرسمی]]") == ("معنی کن با لحن\nرسمی", "معنی کن")
            assert ap_mod.parse_hidden_prompt("[[only hidden]]") == ("only hidden", "")
            assert ap_mod.parse_hidden_prompt("keep [[unclosed") == ("keep [[unclosed", "keep [[unclosed")

            ev_hid = _FakeEvent(".پرامپت سلام <you> [[secretly\nconcise]] & now")
            await cmd_ok(ev_hid)
            assert "secretly\nconcise" in chat_calls[-1][0][1]["content"]
            assert ev_hid.edits[-1] == "<blockquote>سلام &lt;you&gt; &amp; now:</blockquote>\nپاسخ تستی"

            ev_all_hid = _FakeEvent(".پرامپت [[all hidden here]]", reply=rep_txt_msg)
            await cmd_ok(ev_all_hid)
            assert "all hidden here" in chat_calls[-1][0][1]["content"]
            assert ev_all_hid.edits[-1] == "پاسخ تستی"
            assert "<blockquote>" not in ev_all_hid.edits[-1]

            # 5) پیش‌چک حجم عکس بیش از 5MB بدون دانلود
            big_photo_reply = type(
                "RepBig",
                (),
                {
                    "raw_text": "",
                    "media": types.MessageMediaPhoto(photo=None),
                    "file": type("F", (), {"size": 6 * 1024 * 1024, "ext": ".jpg"})(),
                },
            )()
            ev_big = _FakeEvent(".AI توضیح بده", reply=big_photo_reply)
            await cmd_ok(ev_big)
            assert client.downloads == 0
            assert "حجم فایل" in ev_big.edits[-1]

            # 6) عکس معتبر → دانلود به فایل موقت، ریسایز به <= 1024px و detail='low'
            buf = BytesIO()
            Image.new("RGB", (2000, 1000), color="red").save(buf, format="PNG")
            client.download_payload = buf.getvalue()
            ok_photo_reply = type(
                "RepImg",
                (),
                {
                    "raw_text": "عکس تستی",
                    "media": types.MessageMediaPhoto(photo=None),
                    "file": type("F", (), {"size": 1000, "ext": ".png"})(),
                },
            )()
            ev_img = _FakeEvent(".ai این چیه؟", reply=ok_photo_reply)
            await cmd_ok(ev_img)
            assert client.downloads == 1
            img_parts = chat_calls[-1][0][1]["content"]
            assert isinstance(img_parts, list) and img_parts[1]["image_url"]["detail"] == "low"
            b64_data = img_parts[1]["image_url"]["url"].split(",", 1)[1]
            import base64
            with Image.open(BytesIO(base64.b64decode(b64_data))) as out_img:
                assert max(out_img.size) <= 1024 and out_img.format == "JPEG"

            # 7) ویدیو قبل از دانلود با پیام روشن رد می‌شود
            vid_doc = types.Document(
                id=1, access_hash=1, file_reference=b"", date=None, mime_type="video/mp4",
                size=1024, dc_id=1, attributes=[types.DocumentAttributeVideo(5, 100, 100)],
            )
            vid_reply = type(
                "RepVid",
                (),
                {
                    "raw_text": "",
                    "media": types.MessageMediaDocument(document=vid_doc),
                    "file": type("F", (), {"size": 1024, "ext": ".mp4"})(),
                },
            )()
            dl_before = client.downloads
            ev_vid = _FakeEvent(".ai خلاصه", reply=vid_reply)
            await cmd_ok(ev_vid)
            assert client.downloads == dl_before
            assert "پشتیبانی نمی‌کند" in ev_vid.edits[-1] and "ویدیو" in ev_vid.edits[-1]

            # 8) ویس با خطای MediaNotSupportedByAIError از ai_providers → پیام تمیز
            voice_doc = types.Document(
                id=2, access_hash=1, file_reference=b"", date=None, mime_type="audio/ogg",
                size=100, dc_id=1, attributes=[types.DocumentAttributeAudio(3, voice=True)],
            )
            client.download_payload = b"OggS\x00\x02fake"
            voice_reply = type(
                "RepVoice",
                (),
                {
                    "raw_text": "",
                    "media": types.MessageMediaDocument(document=voice_doc),
                    "file": type("F", (), {"size": 100, "ext": ".ogg"})(),
                },
            )()

            async def _reject_audio(*_a, **_kw):
                raise MediaNotSupportedByAIError("ویس", "audio unsupported")

            ai_providers.chat = _reject_audio
            ev_voice = _FakeEvent(".پرامپت بنویس", reply=voice_reply)
            await cmd_ok(ev_voice)
            assert "ویس" in ev_voice.edits[-1] and "پشتیبانی نمی‌کند" in ev_voice.edits[-1]

            # 9) تقسیم خروجی طولانی >4000 کاراکتر (blockquote فقط روی تکه‌ی اول با رعایت سقف)
            async def _long_ans(*_a, **_kw):
                return "X" * 4500, "mock"

            ai_providers.chat = _long_ans
            ev_long = _FakeEvent(".ai long " + ("Z" * 600))
            await cmd_ok(ev_long)
            assert len(ev_long.edits[-1]) <= 4000
            assert ev_long.edits[-1].startswith("<blockquote>long " + ("Z" * 494) + "…:</blockquote>\n")
            assert len(client.sent) == 1 and "<blockquote>" not in client.sent[0][1]

            # 10) تست تشخیص خطای HTTP 400 مدیا در core.ai_providers._call_provider
            class _Resp400:
                status_code = 400
                text = '{"error":{"message":"This model does not support image_url content"}}'

            class _HxMod:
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
                        pass
                    async def post(self, *_a, **_kw):
                        return _Resp400()

            orig_http = ai_providers._http
            ai_providers._http = lambda: _HxMod
            ai_providers.chat = orig_chat
            try:
                p = ai_providers.Provider("m", "openai", "https://api.example.com/v1", "gpt-3.5", ["sk-test"])
                raised = False
                try:
                    await ai_providers.chat(
                        [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AA==", "detail": "low"}}]}],
                        providers=[p],
                        attempts=1,
                    )
                except MediaNotSupportedByAIError as me:
                    raised = me.media_type == "عکس"
                assert raised is True
            finally:
                ai_providers._http = orig_http
        finally:
            ai_providers.chat = orig_chat
            ai_providers.load_providers = orig_load
    finally:
        await db.close_db()
        try:
            _TMP.cleanup()
        except OSError:
            pass

    print("AIPromptPlugin, multimodal error & access tests passed OK")


if __name__ == "__main__":
    asyncio.run(main())
