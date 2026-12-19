"""
تست انیمیشن زنده گربه و قلب (.گربه).

اجرا:
    PYTHONPATH=. python tests/test_cat_animation.py
"""
import asyncio
import html
import sys
from pathlib import Path
from unittest.mock import patch

from telethon.errors import FloodWaitError, MessageIdInvalidError, MessageNotModifiedError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import plugins.heart as H  # noqa: E402
from core import entitlements  # noqa: E402


class FakeMsg:
    def __init__(self, first: str, parse_mode: str | None = None):
        self.id = 10
        self.chat_id = 222
        self.frames: list[tuple[str, str | None]] = [(first, parse_mode)]
        self.fail_on_edit: Exception | None = None
        self.fail_once_on_frame: int | None = None
        self._edit_calls = 0

    async def edit(self, text: str, **kw):
        self._edit_calls += 1
        if self.fail_once_on_frame is not None and self._edit_calls == self.fail_once_on_frame:
            err = self.fail_once_on_frame
            self.fail_once_on_frame = None
            raise MessageNotModifiedError(request=None)
        if self.fail_on_edit is not None:
            raise self.fail_on_edit
        self.frames.append((text, kw.get("parse_mode")))


class FakeEvent:
    def __init__(self, text: str = ".گربه", chat_id: int = 222, private: bool = False, out: bool = True):
        self.raw_text = text
        self.out = out
        self.is_private = private
        self.is_reply = False
        self.chat_id = chat_id
        self.deleted = False

    async def delete(self):
        self.deleted = True


class FakeClient:
    def __init__(self):
        self.sent: list[FakeMsg] = []
        self.handlers: dict[str, object] = {}

    def add_event_handler(self, cb, ev):
        self.handlers[cb.__name__] = cb

    def remove_event_handler(self, cb, ev):
        pass

    async def send_message(self, chat_id, text, reply_to=None, parse_mode=None):
        m = FakeMsg(text, parse_mode=parse_mode)
        self.sent.append(m)
        return m

    async def __call__(self, request):
        raise RuntimeError("no network in test")


def test_cat_frames_and_html_escape():
    assert len(H.CAT_FRAMES) == 10
    for idx, frame in enumerate(H.CAT_FRAMES, start=1):
        assert not frame.startswith((" ", "\t", "\n")), f"Frame {idx} starts with whitespace: {frame!r}"
        lines = frame.split("\n")
        assert len(lines) == 3, f"Frame {idx} must have 3 lines: {frame!r}"
        assert not lines[0].startswith((" ", "\t")), f"Frame {idx} line 1 starts with space: {lines[0]!r}"
        assert len(lines[0][:5]) == 5 and lines[0][:5] in ("/\\_/\\", "|\\_/|"), (
            f"Frame {idx} ears misaligned: {lines[0]!r}"
        )
        rendered = H.render_cat_frame(frame)
        assert "<pre>" not in rendered and "</pre>" not in rendered
        assert rendered.startswith("<code>") and rendered.endswith("</code>")
        inner = rendered[len("<code>"):-len("</code>")]
        assert "<" not in inner and ">" not in inner, f"Unescaped angle bracket in frame {idx}: {rendered!r}"
        assert html.unescape(inner) == frame

    # تایید صریح Frame 5 (آغوش) و Frame 10 (فریم پایانی)
    f5 = H.render_cat_frame(H.CAT_FRAMES[4])
    assert "/>🩷<\\" in H.CAT_FRAMES[4]
    assert "&lt;" in f5 and "&gt;" in f5
    assert H.CAT_FRAMES[9] == "/\\_/\\   ✨\n(^•^) 🤍💙\n >♥️>  🩷"


def test_cat_command_execution_and_pacing():
    async def run():
        orig_ent = entitlements.is_feature_allowed

        async def _allow(_uid, feat):
            return feat == "heart_animation"

        entitlements.is_feature_allowed = _allow
        sleeps: list[float] = []
        orig_sleep = asyncio.sleep

        async def fast_sleep(delay=0):
            sleeps.append(delay)
            await orig_sleep(0)

        try:
            client = FakeClient()
            plugin = H.HeartPlugin(client, user_id=1)
            await plugin.start()
            cat_cb = client.handlers["cat_cmd"]

            with patch.object(H.asyncio, "sleep", side_effect=fast_sleep):
                await cat_cb(FakeEvent(".گربه", chat_id=-100555, private=False, out=True))

            assert len(client.sent) == 1
            msg = client.sent[0]
            assert len(msg.frames) == 10
            assert all(pm == "html" for _txt, pm in msg.frames)
            assert [txt for txt, _pm in msg.frames] == [H.render_cat_frame(f) for f in H.CAT_FRAMES]
            assert sleeps == [0.6] * 9

            # پیام غیرخروجی اجرا نشود
            client.sent.clear()
            await cat_cb(FakeEvent(".گربه", chat_id=-100555, private=False, out=False))
            assert client.sent == []

            # نبود مجوز قابلیت -> سکوت کامل
            async def _deny(_uid, _feat):
                return False

            entitlements.is_feature_allowed = _deny
            await cat_cb(FakeEvent(".گربه", chat_id=-100555, private=False, out=True))
            assert client.sent == []
        finally:
            entitlements.is_feature_allowed = orig_ent

    asyncio.run(run())


def test_cat_error_handling_and_concurrency_lock():
    async def run():
        orig_ent = entitlements.is_feature_allowed

        async def _allow(_uid, feat):
            return feat == "heart_animation"

        entitlements.is_feature_allowed = _allow
        orig_sleep = asyncio.sleep

        try:
            # 1) FloodWaitError باید فوراً و بدون sleep اضافه متوقف شود
            sleeps_flood: list[float] = []

            async def _sleep_rec(delay=0):
                sleeps_flood.append(delay)
                await orig_sleep(0)

            fw = FloodWaitError(request=None, capture=45)
            msg_fw = FakeMsg(H.render_cat_frame(H.CAT_FRAMES[0]), parse_mode="html")
            msg_fw.fail_on_edit = fw
            with patch.object(H.asyncio, "sleep", side_effect=_sleep_rec):
                await H.play_cat_frames(msg_fw)
            assert sleeps_flood == [0.6]
            assert len(msg_fw.frames) == 1

            # 2) MessageIdInvalidError باید امن و تمیز متوقف شود
            msg_del = FakeMsg(H.render_cat_frame(H.CAT_FRAMES[0]), parse_mode="html")
            msg_del.fail_on_edit = MessageIdInvalidError(request=None)
            with patch.object(H.asyncio, "sleep", side_effect=_sleep_rec):
                await H.play_cat_frames(msg_del)
            assert len(msg_del.frames) == 1

            # 3) MessageNotModifiedError باید رد شود و انیمیشن ادامه یابد
            msg_nm = FakeMsg(H.render_cat_frame(H.CAT_FRAMES[0]), parse_mode="html")
            msg_nm.fail_once_on_frame = 2
            with patch.object(H.asyncio, "sleep", side_effect=_sleep_rec):
                await H.play_cat_frames(msg_nm)
            assert len(msg_nm.frames) == 9  # فریم 1 اولیه + 8 ویرایش موفق (فریم سوم از لیست skip شد)
            assert msg_nm.frames[-1][0] == H.render_cat_frame(H.CAT_FRAMES[-1])

            # 4) جلوگیری از همپوشانی هم‌زمان توسط قفل کاربر
            client = FakeClient()
            plugin = H.HeartPlugin(client, user_id=1)
            await plugin.start()
            cat_cb = client.handlers["cat_cmd"]

            gate = asyncio.Event()
            entered = asyncio.Event()

            async def gated_sleep(_delay=0):
                entered.set()
                await gate.wait()

            with patch.object(H.asyncio, "sleep", side_effect=gated_sleep):
                t1 = asyncio.create_task(cat_cb(FakeEvent(".گربه", chat_id=-1001, private=False, out=True)))
                await entered.wait()
                # فراخوانی دوم حین اجرای انیمیشن باید بدون ارسال پیام دوم رد شود
                await cat_cb(FakeEvent(".گربه", chat_id=-1002, private=False, out=True))
                assert len(client.sent) == 1
                gate.set()
                await t1
        finally:
            entitlements.is_feature_allowed = orig_ent

    asyncio.run(run())


if __name__ == "__main__":
    test_cat_frames_and_html_escape()
    test_cat_command_execution_and_pacing()
    test_cat_error_handling_and_concurrency_lock()
    print("ALL CAT ANIMATION TESTS PASSED")
