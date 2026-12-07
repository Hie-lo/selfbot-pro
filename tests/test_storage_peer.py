"""
تست واحد برای resolve_entity_safe، resolve_storage_peer و send_with_peer_fallback
(شبیه‌سازی StringSession خالی، min=True، Saved با آیدی متفاوت و PeerIdInvalidError).
"""

import asyncio
import logging
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

os.environ.setdefault("BOT_TOKEN", "1:test")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "1")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")

from database import db as dbmod
from plugins.base import resolve_entity_safe, resolve_storage_peer, send_with_peer_fallback


class _FakeEnt:
    def __init__(self, eid, *, min=False, title=""):
        self.id = eid
        self.min = min
        self.title = title


class _FakePeerIdInvalidError(Exception):
    pass


_FakePeerIdInvalidError.__name__ = "PeerIdInvalidError"


class _FakeClient:
    def __init__(self, entities=None, after_dialogs=None):
        self.entities = dict(entities or {})
        self.after_dialogs = dict(after_dialogs or {})
        self.dialogs_called = 0
        self.get_entity_calls = []

    async def get_entity(self, ref):
        self.get_entity_calls.append(ref)
        if ref in self.entities:
            return self.entities[ref]
        raise ValueError(f"Could not find the input entity for {ref!r}")

    async def get_dialogs(self, limit=200):
        self.dialogs_called += 1
        self.entities.update(self.after_dialogs)
        return []


async def main():
    logger = logging.getLogger("test_storage_peer")
    orig_get_target = dbmod.get_storage_target

    try:
        # 1) target_type="saved" باید حتی با target_id متفاوت به my_id برگردد
        async def _saved_mismatch(uid, feat):
            return {"target_type": "saved", "target_id": 111111}

        dbmod.get_storage_target = _saved_mismatch
        c1 = _FakeClient()
        peer = await resolve_storage_peer(c1, 1, "timed_saver", 999, logger)
        assert peer == 999, f"expected my_id 999, got {peer!r}"

        # 2) آیدی مثبت کاربر بدون تبدیل به -100 resolve می‌شود
        async def _pos_user(uid, feat):
            return {"target_type": "custom", "target_id": 555666}

        dbmod.get_storage_target = _pos_user
        c2 = _FakeClient(entities={555666: _FakeEnt(555666)})
        peer = await resolve_storage_peer(c2, 1, "timed_saver", 999, logger)
        assert getattr(peer, "id", None) == 555666
        assert -100555666 not in c2.get_entity_calls

        # 3) کش خالی StringSession یا min=True → با get_dialogs گرم می‌شود
        async def _chan(uid, feat):
            return {"target_type": "custom", "target_id": -100123456}

        dbmod.get_storage_target = _chan
        c3 = _FakeClient(
            entities={-100123456: _FakeEnt(123456, min=True)},
            after_dialogs={-100123456: _FakeEnt(123456, min=False, title="Archive")},
        )
        peer = await resolve_storage_peer(c3, 1, "timed_saver", 999, logger)
        assert c3.dialogs_called == 1
        assert getattr(peer, "min", True) is False

        # 4) رشته عددی در resolve_entity_safe به int تبدیل می‌شود
        c4 = _FakeClient(entities={-100998877: _FakeEnt(998877)})
        ent4 = await resolve_entity_safe(c4, "-100998877", logger)
        assert getattr(ent4, "id", None) == 998877

        # 5) send_with_peer_fallback روی PeerIdInvalidError کش را پاک کرده و به Saved Messages برمی‌گردد
        attempts = []
        cache = {"timed_saver": (-100777, object(), 1.0)}

        async def _send(p):
            attempts.append(p)
            if p != "me" and p != 999:
                raise _FakePeerIdInvalidError("An invalid Peer was used")
            if p == 999:
                raise _FakePeerIdInvalidError("An invalid Peer was used")
            return "ok"

        res = await send_with_peer_fallback(
            -100777, 999, logger, _send, cache=cache, feature_name="timed_saver"
        )
        assert res == "ok"
        assert attempts == [-100777, 999, "me"], f"unexpected attempts: {attempts}"
        assert "timed_saver" not in cache
        print("All storage peer checks passed OK")
    finally:
        dbmod.get_storage_target = orig_get_target


if __name__ == "__main__":
    asyncio.run(main())
