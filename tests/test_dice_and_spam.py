"""
تست‌های واحد برای پلاگین تاس (حذف تلاش‌های ناموفق) و اسپم (سقف ۱۰۰ و FloodWait).
"""

import asyncio
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

for _k, _v in (
    ("BOT_TOKEN", "1:x"),
    ("ADMIN_TELEGRAM_ID", "42"),
    ("TELEGRAM_API_ID", "1"),
    ("TELEGRAM_API_HASH", "x"),
    ("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A="),
):
    os.environ.setdefault(_k, _v)

from telethon import events                                    # noqa: E402
from telethon.errors import FloodWaitError                     # noqa: E402

import plugins.spam as spam_mod                                # noqa: E402
from plugins.dice import DicePlugin                            # noqa: E402
from plugins.spam import SpamPlugin                            # noqa: E402


class _FakeDiceMsg:
    def __init__(self, value: int, *, fail_delete: bool = False):
        self.media = type("M", (), {"value": value})()
        self.deleted = False
        self._fail_delete = fail_delete

    async def delete(self):
        if self._fail_delete:
            raise RuntimeError("already deleted by admin")
        self.deleted = True


class _FakeDiceClient:
    def __init__(self, rolls: list[int]):
        self._rolls = list(rolls)
        self.sent = []

    def add_event_handler(self, *a, **kw):
        pass

    def remove_event_handler(self, *a, **kw):
        pass

    async def send_message(self, chat_id, **kwargs):
        val = self._rolls.pop(0)
        msg = _FakeDiceMsg(val, fail_delete=(val == 2))
        self.sent.append(msg)
        return msg


class _FakeSpamClient:
    def __init__(self, *, flood_once: bool = False):
        self.handlers = []
        self.sent = []
        self._flood_once = flood_once

    def add_event_handler(self, fn, ev):
        self.handlers.append((fn, ev))

    def remove_event_handler(self, *a, **kw):
        pass

    async def send_message(self, chat_id, text, **kwargs):
        if self._flood_once:
            self._flood_once = False
            err = FloodWaitError(None)
            err.seconds = 0
            raise err
        self.sent.append((chat_id, text, kwargs))
        return True


class _FakeCmdEvent:
    def __init__(self, chat_id: int, raw_text: str, pattern: str):
        self.out = True
        self.chat_id = chat_id
        self.raw_text = raw_text
        self.is_reply = False
        self.reply_to_msg_id = None
        self.deleted = False
        self.pattern_match = re.match(pattern, raw_text)

    async def delete(self):
        self.deleted = True


async def main():
    # 1) تاس: تلاش‌های ناموفق حذف می‌شوند (و خطای حذف کرش نمی‌کند) و عدد هدف باقی می‌ماند
    dclient = _FakeDiceClient([1, 2, 6, 4])
    dice = DicePlugin(dclient, 1)
    dice_ev = _FakeCmdEvent(100, ".تاس 6", r"^\.تاس\s+(.+)$")
    await dice._roll_dice(dice_ev, "🎲", target=6, max_attempts=10, delay=0)
    assert dice_ev.deleted is True
    assert len(dclient.sent) == 3
    assert dclient.sent[0].deleted is True     # val=1 -> deleted
    assert dclient.sent[1].deleted is False    # val=2 -> delete raised & ignored safely
    assert dclient.sent[2].deleted is False    # val=6 -> matched target, kept

    # 2) اسپم: تست ارسال واقعی، حذف دستور، سقف ۱۰۰ و ارقام فارسی + FloodWait
    from core import entitlements
    orig_ent = entitlements.is_feature_allowed
    entitlements.is_feature_allowed = lambda uid, feat: asyncio.sleep(0, result=True)
    orig_interval = spam_mod.SEND_INTERVAL_SECONDS
    spam_mod.SEND_INTERVAL_SECONDS = 0
    try:
        sclient = _FakeSpamClient(flood_once=True)
        sp = SpamPlugin(sclient, 1)
        await sp.start()
        cmd_h = next(fn for fn, ev in sclient.handlers if isinstance(ev, events.NewMessage))

        pat = r"^\.(?:اسپم|spam)\s+(\d+)\s+([\s\S]+)$"
        ev1 = _FakeCmdEvent(200, ".اسپم ۳ سلام\nدنیا", pat)
        await cmd_h(ev1)
        assert ev1.deleted is True
        assert len(sclient.sent) == 2  # 1 iteration consumed by FloodWait continue + 2 successful sends

        # سقف سخت ۱۰۰ حتی اگر ۵۰۰ درخواست شود
        sclient2 = _FakeSpamClient(flood_once=False)
        sp2 = SpamPlugin(sclient2, 1)
        await sp2.start()
        cmd_h2 = next(fn for fn, ev in sclient2.handlers if isinstance(ev, events.NewMessage))
        ev2 = _FakeCmdEvent(200, ".spam 500 ping", pat)
        await cmd_h2(ev2)
        assert len(sclient2.sent) == 100
    finally:
        spam_mod.SEND_INTERVAL_SECONDS = orig_interval

    print("Dice delete-on-miss & SpamPlugin unit tests passed OK")


if __name__ == "__main__":
    asyncio.run(main())
