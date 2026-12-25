"""
Phase 25 — .جوینر Auto-Joiner Suite:
  1. Registry, Economy lock (L2+, 450 coins), and idempotent migration_v12_joiner
  2. Strict inline button & argument parsing (invites, public channels, reserved/start/boost exclusions, Persian digits, caps)
  3. Zero-mistake already-member guard (fresh GetChannelsRequest overriding stale entity cache), per-link error recovery,
     reply-only target isolation, immediate delete, FloodWait break, and click() TimeoutError resilience
  4. Persistent SQLite auto-leave scheduler (JoinerScheduledLeave CRUD, canonical peer ID, StorageTarget marked & unmarked guard,
     creator guard, DeleteChatUserRequest(InputUserSelf()), FloodWait & unexpected error rollback with ZERO stranded 'leaving' rows)
  5. Auto-save media capture (excludes text/webpage/stickers, clean forward first, noforwards disk/size guards + cleanup)
  6. Special panel sp:card:joiner & sp:jn:* settings (no user_info required, auto_save preserves is_enabled=True,
     awaiting_joiner_dest FSM + cleanup, 2-step cancel leaves, Phase 17 HTML/RTL + <=3600 help headroom)
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import os
import re
import shutil
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.TemporaryDirectory()
_DB_FILE = os.path.join(_TMP.name, "test_phase25_joiner.db")

os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_FILE.replace(os.sep, '/')}"

from sqlalchemy import delete as sa_delete, select  # noqa: E402
from telethon.errors import (  # noqa: E402
    ChannelPrivateError,
    ChatForwardsRestrictedError,
    FloodWaitError,
    InviteHashExpiredError,
    InviteRequestSentError,
    UserAlreadyParticipantError,
    UserNotParticipantError,
)
from telethon.tl import types as tl_types  # noqa: E402
from telethon.tl.functions.channels import GetChannelsRequest, JoinChannelRequest, LeaveChannelRequest  # noqa: E402
from telethon.tl.functions.messages import CheckChatInviteRequest, DeleteChatUserRequest, ImportChatInviteRequest  # noqa: E402

from bot import handlers as handlers_mod  # noqa: E402
from bot import help_content as hc  # noqa: E402
from bot import special as special_mod  # noqa: E402
from core import client_manager, entitlements, economy_config as eco, joiner_scheduler, loyalty, runtime  # noqa: E402
from core.feature_registry import FEATURES, get_feature  # noqa: E402
from database import db  # noqa: E402
from database.models import GlobalFeatureFlag, JoinerScheduledLeave, LoyaltyTier, SystemSetting  # noqa: E402
import plugins.joiner as joiner_mod  # noqa: E402
from plugins.joiner import JoinerPlugin, parse_joiner_args, parse_joiner_buttons  # noqa: E402

_FORBIDDEN_BIDI = ("ℹ️", "ℹ", "🆔", "🆘", "🆓", "🅰️", "🅰")


async def _reset_db() -> None:
    await db.close_db()
    if os.path.exists(_DB_FILE):
        os.remove(_DB_FILE)
    await db.init_db()
    entitlements.invalidate_all()


def _assert_ui_clean(text: str, kb=None, label: str = "") -> None:
    for em in _FORBIDDEN_BIDI:
        assert em not in (text or ""), f"{label}: forbidden BiDi emoji {em!r}"
    for line in (text or "").splitlines():
        stripped = line.strip()
        assert not re.match(r"^(?:https?://|[A-Za-z])", stripped), f"{label}: Latin/URL start line: {stripped!r}"
    if kb:
        for row in kb.inline_keyboard:
            for btn in row:
                for em in _FORBIDDEN_BIDI:
                    assert em not in (btn.text or ""), f"{label}: button emoji {em!r}"
                if btn.callback_data is not None:
                    assert len(btn.callback_data.encode("utf-8")) <= 64


class _FakeQuery:
    def __init__(self, data: str, tg_user_id: int):
        self.data = data
        self.from_user = SimpleNamespace(id=tg_user_id, first_name="U", username="u")
        self.message = SimpleNamespace(message_id=77, chat_id=tg_user_id, text_html="old", reply_text=AsyncMock())
        self.answers: list[tuple] = []
        self.edits: list[dict] = []

    async def answer(self, text=None, show_alert=False):
        self.answers.append((text, show_alert))

    async def edit_message_text(self, text, reply_markup=None, parse_mode=None, **_kw):
        self.edits.append({"text": text, "reply_markup": reply_markup, "parse_mode": parse_mode})


class _FakeBotMsg:
    def __init__(self, text: str, tg_user_id: int):
        self.text = text
        self.chat_id = tg_user_id
        self.replies: list[tuple[str, dict]] = []

    async def reply_text(self, text: str, **kwargs):
        self.replies.append((text, kwargs))
        return SimpleNamespace(message_id=900 + len(self.replies))


def _cb_upd(q: _FakeQuery) -> SimpleNamespace:
    return SimpleNamespace(
        callback_query=q,
        effective_user=q.from_user,
        effective_chat=SimpleNamespace(id=q.message.chat_id, type="private"),
        effective_message=q.message,
        message=None,
    )


def _msg_upd(m: _FakeBotMsg, tg_id: int) -> SimpleNamespace:
    u = SimpleNamespace(id=tg_id, first_name="U", username="u")
    return SimpleNamespace(
        message=m,
        effective_message=m,
        effective_user=u,
        effective_chat=SimpleNamespace(id=m.chat_id, type="private"),
        callback_query=None,
    )


def _ctx(user_data=None):
    return SimpleNamespace(user_data={} if user_data is None else user_data, bot=SimpleNamespace())


def _mk_url_btn(text: str, url: str):
    return SimpleNamespace(text=text, url=url, data=None)


def _mk_cb_btn(text: str, data: bytes = b"verify"):
    return SimpleNamespace(text=text, url=None, data=data)


def _mk_markup(*rows_btns):
    return SimpleNamespace(rows=[SimpleNamespace(buttons=list(r)) for r in rows_btns])


def _mk_channel(cid: int, title: str, access_hash: int = 999, *, left=True, creator=False, admin_rights=None):
    return tl_types.Channel(
        id=cid,
        title=title,
        photo=None,
        date=None,
        left=left,
        creator=creator,
        admin_rights=admin_rights,
        access_hash=access_hash,
    )


def test_registry_shop_and_idempotent_migration():
    async def run():
        await _reset_db()
        meta = get_feature("joiner")
        assert meta is not None
        assert meta.min_default_tier_order == 2
        assert eco.DEFAULT_FEATURE_POINT_LOCKS["joiner"] == 450

        u1 = await db.create_user(8101, "Starter", "s1")
        u2 = await db.create_user(8102, "Active", "a2")
        await loyalty.set_user_tier_manual(u2["id"], "active")

        d1 = await entitlements.get_feature_resolution_detail(u1["id"], "joiner")
        d2 = await entitlements.get_feature_resolution_detail(u2["id"], "joiner")
        assert d1["allowed"] is False and d1["source"] == "tier"
        assert d2["allowed"] is False and d2["source"] == "point_locked"
        assert d2["unlock_point_cost"] == 450

        # Simulate legacy pre-Phase-25 DB without joiner flag/tier entry -> migration_v12_joiner backfills idempotently
        async with db._session() as s:
            await s.execute(sa_delete(SystemSetting).where(SystemSetting.key == "migration_v12_joiner"))
            await s.execute(sa_delete(GlobalFeatureFlag).where(GlobalFeatureFlag.feature_key == "joiner"))
            for tr in (await s.execute(select(LoyaltyTier))).scalars().all():
                import json
                f = json.loads(tr.features_json or "{}")
                f.pop("joiner", None)
                tr.features_json = json.dumps(f)
        await db.init_db()
        await db.init_db()  # second call idempotent
        assert (await entitlements.get_feature_resolution_detail(u2["id"], "joiner"))["source"] == "point_locked"
        assert (await entitlements.get_feature_resolution_detail(u1["id"], "joiner"))["source"] == "tier"

    asyncio.run(run())


def test_button_and_arg_parsing():
    # Args parsing
    assert parse_joiner_args("") == ("join", None, None)
    assert parse_joiner_args("لفت") == ("join", 4, None)
    assert parse_joiner_args("لفت ۱۰") == ("join", 10, None)
    assert parse_joiner_args("لغو") == ("cancel", None, None)
    for bad in ("لفت 0", "لفت -5", "لفت 1000", "لفت 9999", "لفت abc", "لفت 1.5"):
        mode, lm, err = parse_joiner_args(bad)
        assert mode == "error" and lm is None and "1 تا 999" in (err or "")

    # Buttons parsing (12 links -> cap at 10, dedup case-insensitively on public, case-sensitively on invite)
    msg = SimpleNamespace(
        reply_markup=_mk_markup(
            [
                _mk_url_btn("خصوصی ۱", "https://t.me/+AbCdEfGh11"),
                _mk_url_btn("خصوصی ۱ متفاوت", "https://t.me/+abcdefgh11"),  # different case -> distinct
                _mk_url_btn("خصوصی تکراری", "https://t.me/joinchat/AbCdEfGh11"),  # exact dup -> skipped
            ],
            [
                _mk_url_btn("عمومی ۱", "https://t.me/PubChanA"),
                _mk_url_btn("عمومی تکراری", "https://t.me/pubchana"),  # case-insensitive dup -> skipped
                _mk_url_btn("لینک پست", "https://t.me/PubChanA/12"),  # excluded
                _mk_url_btn("اسپانسر", "https://t.me/OtherBot?start=ref99"),  # excluded
                _mk_url_btn("بوست", "https://t.me/boost/PubChanB"),  # excluded
                _mk_url_btn("بوست ۲", "https://t.me/PubChanC?boost"),  # excluded
                _mk_url_btn("استیکر", "https://t.me/addstickers/MyPack"),  # excluded
                _mk_url_btn("سایت", "https://example.com"),  # excluded
                _mk_url_btn("ربات فعلی", "https://t.me/UploaderBot"),  # same bot without ?start excluded
            ],
            [
                _mk_url_btn("tg join", "tg://join?invite=TgInviteHash99"),
                _mk_url_btn("tg resolve", "tg://resolve?domain=PubChanD"),
                _mk_url_btn("c5", "https://t.me/PubChanE"),
                _mk_url_btn("c6", "https://t.me/PubChanF"),
                _mk_url_btn("c7", "https://t.me/PubChanG"),
                _mk_url_btn("c8", "https://t.me/PubChanH"),
                _mk_url_btn("c9", "https://t.me/PubChanI"),  # 11th -> dropped at cap 10
            ],
            [_mk_cb_btn("✅ عضو شدم", b"chk")],
        )
    )
    targets, verify = parse_joiner_buttons(msg, bot_username="uploaderbot")
    assert len(targets) == 10
    assert ("invite", "AbCdEfGh11") in targets
    assert ("invite", "abcdefgh11") in targets
    assert ("public", "PubChanA") in targets
    assert ("invite", "TgInviteHash99") in targets
    assert ("public", "PubChanD") in targets
    assert all(ref.lower() not in ("otherbot", "addstickers", "uploaderbot") for _, ref in targets)
    assert verify == {"kind": "callback", "row": 3, "col": 0, "label": "✅ عضو شدم"}

    # Fallback verify to same-bot ?start= deep-link as last button
    msg_dl = SimpleNamespace(
        reply_markup=_mk_markup(
            [_mk_url_btn("کانال", "https://t.me/ChanOne")],
            [_mk_url_btn("ادامه", "https://t.me/TargetBot?start=file_77")],
        )
    )
    t_dl, v_dl = parse_joiner_buttons(msg_dl, bot_username="@TargetBot")
    assert t_dl == [("public", "ChanOne")]
    assert v_dl == {"kind": "start", "row": 1, "col": 0, "label": "ادامه", "payload": "file_77"}


def test_joiner_plugin_execution_fresh_cache_and_timeouts():
    async def run():
        await _reset_db()
        u = await db.create_user(8201, "JoinUser", "ju")
        await db.set_user_feature_override(u["id"], "joiner", "allow")
        await db.set_feature(u["id"], "joiner", True, {"auto_save": False})

        notices: list[str] = []

        async def _fake_notify(tg_id, text, **_kw):
            notices.append(text)
            return True

        class _FakeClient:
            def __init__(self):
                self.calls = []
                self.deleted_events = 0
                self.messages = []

            async def get_me(self):
                return SimpleNamespace(id=8201)

            def add_event_handler(self, fn, ev):
                self._h = (fn, ev)

            def remove_event_handler(self, fn):
                pass

            async def get_messages(self, chat, limit=10):
                return self.messages

            async def send_message(self, target, text, **_kw):
                self.calls.append(("send", target, text))

            async def __call__(self, req):
                if getattr(self, "_custom_call", None) is not None:
                    return await self._custom_call(req)
                self.calls.append(type(req).__name__)
                if isinstance(req, CheckChatInviteRequest):
                    raise AssertionError("CheckChatInviteRequest must NOT be called (direct ImportChatInviteRequest)")
                if isinstance(req, ImportChatInviteRequest):
                    if req.hash == "AlreadyInvHash":
                        raise UserAlreadyParticipantError(request=req)
                    if req.hash == "ExpiredInvHash":
                        raise InviteHashExpiredError(request=req)
                    return SimpleNamespace(chats=[_mk_channel(502, "NewPriv", access_hash=222, left=False)])
                if isinstance(req, GetChannelsRequest):
                    cid = req.id[0].channel_id
                    if cid == 601:
                        # Cached was left=False, fresh server says left=True -> MUST join!
                        return SimpleNamespace(chats=[_mk_channel(601, "StaleLeftTrue", access_hash=333, left=True)])
                    if cid == 602:
                        # Cached was left=True, fresh server says left=False -> ALREADY MEMBER, DO NOT join!
                        return SimpleNamespace(chats=[_mk_channel(602, "FreshAlready", access_hash=444, left=False)])
                    if cid == 603:
                        return SimpleNamespace(chats=[_mk_channel(603, "ReqJoin", access_hash=555, left=True)])
                if isinstance(req, JoinChannelRequest):
                    cid = int(req.channel.id)
                    if cid == 603:
                        raise InviteRequestSentError(request=req)
                    return SimpleNamespace(chats=[req.channel])
                raise AssertionError(f"Unexpected request: {req!r}")

            async def get_entity(self, ref):
                if ref == "StaleCachedLeftFalse":
                    return _mk_channel(601, "StaleLeftTrue", access_hash=333, left=False)
                if ref == "FreshAlreadyMember":
                    return _mk_channel(602, "FreshAlready", access_hash=444, left=True)
                if ref == "ReqChan":
                    return _mk_channel(603, "ReqJoin", access_hash=555, left=True)
                raise AssertionError(f"Unknown ref {ref}")

        client = _FakeClient()
        plugin = JoinerPlugin(client, u["id"])
        await plugin.start()
        cmd_fn = client._h[0]

        with (
            patch.object(joiner_mod, "JOIN_DELAY_MIN", 0.0),
            patch.object(joiner_mod, "JOIN_DELAY_MAX", 0.0),
            patch.object(joiner_mod, "JOINER_COOLDOWN_SECONDS", 0.0),
            patch.object(joiner_mod, "POST_VERIFY_CHECK_SECONDS", 0.0),
            patch.object(runtime, "notify_user", side_effect=_fake_notify),
        ):
            # 1) Non-bot chat rejected cleanly without setting cooldown
            ev_grp = SimpleNamespace(
                out=True,
                is_private=False,
                is_reply=False,
                id=10,
                chat_id=-100999,
                pattern_match=re.match(joiner_mod._CMD_RE, ".جوینر"),
                get_chat=AsyncMock(return_value=SimpleNamespace(id=-100999, bot=False)),
                get_reply_message=AsyncMock(return_value=None),
                delete=AsyncMock(),
            )
            await cmd_fn(ev_grp)
            ev_grp.delete.assert_awaited_once()
            assert "فقط در پی‌وی ربات" in notices[-1]

            # 2) Explicit reply ignores newer promo msg & handles already-member, stale cache, expired invite, req-sent & click TimeoutError!
            target_reply_msg = SimpleNamespace(
                id=50,
                out=False,
                reply_markup=_mk_markup(
                    [_mk_url_btn("1", "https://t.me/+AlreadyInvHash")],
                    [_mk_url_btn("2", "https://t.me/+ExpiredInvHash")],
                    [_mk_url_btn("3", "https://t.me/+NewInvHash123")],
                    [_mk_url_btn("4", "https://t.me/StaleCachedLeftFalse")],
                    [_mk_url_btn("5", "https://t.me/FreshAlreadyMember")],
                    [_mk_url_btn("6", "https://t.me/ReqChan")],
                    [_mk_cb_btn("✅ عضو شدم", b"chk")],
                ),
                click=AsyncMock(side_effect=asyncio.TimeoutError()),
            )
            promo_msg = SimpleNamespace(
                id=51,
                out=False,
                reply_markup=_mk_markup([_mk_url_btn("promo", "https://t.me/NeverShouldJoin")]),
            )
            client.messages = [promo_msg, target_reply_msg]

            bot_chat = SimpleNamespace(id=777, bot=True, username="MyFileBot", first_name="MyFileBot")
            ev_ok = SimpleNamespace(
                out=True,
                is_private=True,
                is_reply=True,
                id=52,
                chat_id=777,
                pattern_match=re.match(joiner_mod._CMD_RE, ".جوینر لفت ۱۰"),
                get_chat=AsyncMock(return_value=bot_chat),
                get_reply_message=AsyncMock(return_value=target_reply_msg),
                delete=AsyncMock(),
            )
            await cmd_fn(ev_ok)
            ev_ok.delete.assert_awaited_once()
            target_reply_msg.click.assert_awaited_once_with(6, 0)

            assert "عضویت جدید: <b>2</b>" in notices[-1]
            assert "عضو قبلی (دست‌نخورده): <b>2</b>" in notices[-1]
            assert "درخواست عضویت ارسال‌شده: <b>1</b>" in notices[-1]
            assert "ردشده/منقضی: <b>1</b>" in notices[-1]
            assert "دکمه تایید زده شد" in notices[-1]

            # ONLY newly joined chats (502, 601) scheduled for leave!
            async with db._session() as s:
                rows = list((await s.execute(select(JoinerScheduledLeave).where(JoinerScheduledLeave.user_id == u["id"]))).scalars().all())
            assert {int(r.peer_id) for r in rows} == {502, 601}

            # 3) FloodWait midway stops further joins, still schedules already joined ones
            await db.cancel_pending_joiner_leaves(u["id"])
            fl_count = [0]

            async def _fw_call(req):
                if isinstance(req, CheckChatInviteRequest):
                    raise AssertionError("CheckChatInviteRequest must NOT be called")
                if isinstance(req, ImportChatInviteRequest) and req.hash == "OkBeforeFW11":
                    return SimpleNamespace(chats=[_mk_channel(701, "OK1", access_hash=7010, left=False)])
                if isinstance(req, ImportChatInviteRequest) and req.hash == "HitsFloodWait":
                    fl_count[0] += 1
                    raise FloodWaitError(request=req, capture=900)
                raise AssertionError("Must not continue after FloodWait")

            client._custom_call = _fw_call
            msg_fw = SimpleNamespace(
                id=60,
                out=False,
                reply_markup=_mk_markup(
                    [_mk_url_btn("1", "https://t.me/+OkBeforeFW11")],
                    [_mk_url_btn("2", "https://t.me/+HitsFloodWait")],
                    [_mk_url_btn("3", "https://t.me/+MustNotReach3")],
                    [_mk_cb_btn("✅ تایید", b"ok")],
                ),
                click=AsyncMock(),
            )
            ev_fw = SimpleNamespace(
                out=True,
                is_private=True,
                is_reply=True,
                id=61,
                chat_id=777,
                pattern_match=re.match(joiner_mod._CMD_RE, ".جوینر لفت"),
                get_chat=AsyncMock(return_value=bot_chat),
                get_reply_message=AsyncMock(return_value=msg_fw),
                delete=AsyncMock(),
            )
            await cmd_fn(ev_fw)
            msg_fw.click.assert_not_awaited()
            assert "محدودیت موقت تلگرام" in notices[-1] and "15 دقیقه" in notices[-1]
            assert "حدود حدود" not in notices[-1]
            async with db._session() as s:
                pend_fw = list((await s.execute(select(JoinerScheduledLeave).where(JoinerScheduledLeave.user_id == u["id"], JoinerScheduledLeave.status == "pending"))).scalars().all())
            assert [int(r.peer_id) for r in pend_fw] == [701]

            # 4) .جوینر لغو works anywhere & cancels pending leaves
            ev_can = SimpleNamespace(
                out=True,
                is_private=False,
                is_reply=False,
                id=62,
                chat_id=-100111,
                pattern_match=re.match(joiner_mod._CMD_RE, ".جوینر لغو"),
                delete=AsyncMock(),
            )
            await cmd_fn(ev_can)
            assert await db.count_pending_joiner_leaves(u["id"]) == 0
            assert "لغو شد" in notices[-1]

    asyncio.run(run())


def test_auto_leave_scheduler_guards_and_rollbacks():
    async def run():
        await _reset_db()
        u = await db.create_user(8301, "SchUser", "su")
        await db.set_storage_target(u["id"], "anti_delete", "custom", -1009001, "Marked Archive")
        await db.set_storage_target(u["id"], "timed_saver", "custom", 9002, "Unmarked Archive")

        past = datetime.now(timezone.utc) - timedelta(minutes=2)
        await db.create_joiner_scheduled_leaves(
            u["id"],
            8301,
            [
                {"peer_id": 9001, "access_hash": 11, "peer_type": "channel", "title": "Protected1"},
                {"peer_id": 9002, "access_hash": 22, "peer_type": "channel", "title": "Protected2"},
                {"peer_id": 9003, "access_hash": 33, "peer_type": "channel", "title": "OwnerCh"},
                {"peer_id": 9004, "access_hash": 44, "peer_type": "channel", "title": "LeaveCh"},
                {"peer_id": 9005, "access_hash": None, "peer_type": "chat", "title": "BasicGrp"},
            ],
            past,
        )

        executed_reqs: list = []

        class _LeaveClient:
            def is_connected(self):
                return True

            async def __call__(self, req):
                executed_reqs.append(req)
                if isinstance(req, GetChannelsRequest):
                    cid = int(req.id[0].channel_id)
                    return SimpleNamespace(chats=[_mk_channel(cid, f"C{cid}", creator=(cid == 9003))])
                return True

        with (
            patch.object(joiner_scheduler, "LEAVE_DELAY_MIN", 0.0),
            patch.object(joiner_scheduler, "LEAVE_DELAY_MAX", 0.0),
            patch.object(runtime, "notify_user", new=AsyncMock(return_value=True)),
        ):
            await joiner_scheduler.tick_once(active_clients={u["id"]: _LeaveClient()})

        async with db._session() as s:
            rows = {
                int(r.peer_id): r.status
                for r in (await s.execute(select(JoinerScheduledLeave).where(JoinerScheduledLeave.user_id == u["id"]))).scalars().all()
            }
        assert rows == {
            9001: "cancelled",  # -1009001 StorageTarget match
            9002: "cancelled",  # 9002 StorageTarget match
            9003: "cancelled",  # creator=True guard
            9004: "left",       # LeaveChannelRequest executed
            9005: "left",       # DeleteChatUserRequest(InputUserSelf()) executed
        }
        del_reqs = [r for r in executed_reqs if isinstance(r, DeleteChatUserRequest)]
        assert len(del_reqs) == 1 and isinstance(del_reqs[0].user_id, tl_types.InputUserSelf)

        # FloodWait rollback: remaining claimed rows for same user revert to 'pending' with ZERO 'leaving' rows!
        await db.create_joiner_scheduled_leaves(
            u["id"],
            8301,
            [
                {"peer_id": 9101, "access_hash": 1, "peer_type": "channel", "title": "FW1"},
                {"peer_id": 9102, "access_hash": 2, "peer_type": "channel", "title": "FW2"},
            ],
            past,
        )

        class _FWLeaveClient:
            def is_connected(self):
                return True

            async def __call__(self, req):
                if isinstance(req, GetChannelsRequest):
                    return SimpleNamespace(chats=[])
                if isinstance(req, LeaveChannelRequest):
                    raise FloodWaitError(request=req, capture=90)
                return True

        with (
            patch.object(joiner_scheduler, "LEAVE_DELAY_MIN", 0.0),
            patch.object(joiner_scheduler, "LEAVE_DELAY_MAX", 0.0),
            patch.object(runtime, "notify_user", new=AsyncMock(return_value=True)),
        ):
            now_ref = datetime.now(timezone.utc)
            await joiner_scheduler.tick_once(now_utc=now_ref, active_clients={u["id"]: _FWLeaveClient()})

        async with db._session() as s:
            fw_rows = list(
                (await s.execute(select(JoinerScheduledLeave).where(JoinerScheduledLeave.peer_id.in_([9101, 9102])))).scalars().all()
            )
        assert all(r.status == "pending" for r in fw_rows)
        assert all(r.leave_at >= now_ref + timedelta(seconds=95) for r in fw_rows)

        # Purge old terminal rows
        async with db._session() as s:
            old_row = JoinerScheduledLeave(
                user_id=u["id"],
                telegram_id=8301,
                peer_id=9999,
                access_hash=1,
                peer_type="channel",
                chat_title="Old",
                leave_at=past - timedelta(days=10),
                status="left",
                attempts=0,
                created_at=past - timedelta(days=10),
            )
            s.add(old_row)
        purged = await db.purge_old_joiner_leaves(days=7)
        assert purged >= 1

    asyncio.run(run())


def test_auto_save_media_and_noforwards_guards():
    async def run():
        await _reset_db()
        u = await db.create_user(8401, "MediaUser", "mu")
        await db.set_user_feature_override(u["id"], "joiner", "allow")
        await db.update_feature_config(u["id"], "joiner", {"auto_save": True}, is_enabled=True)

        class _DlClient:
            def __init__(self):
                self.handlers = []
                self.sent_files = []
                self.sent_clean = []

            async def get_me(self):
                return SimpleNamespace(id=8401)

            def add_event_handler(self, fn, ev):
                self.handlers.append((fn, ev))

            def remove_event_handler(self, fn):
                self.handlers = [(f, e) for f, e in self.handlers if f is not fn]

            async def send_file(self, dest, file_arg, **kw):
                self.sent_files.append((dest, file_arg))
                return SimpleNamespace(media=None)

        client = _DlClient()
        plugin = JoinerPlugin(client, u["id"])
        await plugin.start()

        # Sticker and webpage filtered; 1 protected media + 1 oversized media (>200MB) tested
        doc_ok = tl_types.Document(
            id=1, access_hash=1, file_reference=b"x", date=None, mime_type="video/mp4", size=1024, dc_id=1, attributes=[]
        )
        doc_huge = tl_types.Document(
            id=2, access_hash=2, file_reference=b"y", date=None, mime_type="video/mp4",
            size=joiner_mod.JOINER_MAX_FILE_BYTES + 1024, dc_id=1, attributes=[]
        )
        doc_sticker = tl_types.Document(
            id=3, access_hash=3, file_reference=b"z", date=None, mime_type="image/webp", size=500, dc_id=1,
            attributes=[tl_types.DocumentAttributeSticker(alt="😀", stickerset=tl_types.InputStickerSetEmpty())],
        )

        m_sticker = SimpleNamespace(id=10, sticker=True, media=tl_types.MessageMediaDocument(document=doc_sticker), text="")
        m_web = SimpleNamespace(id=11, sticker=None, media=tl_types.MessageMediaWebPage(webpage=tl_types.WebPageEmpty(id=1)), text="")
        m_ok = SimpleNamespace(id=12, sticker=None, media=tl_types.MessageMediaDocument(document=doc_ok), text="فایل خوب")
        m_huge = SimpleNamespace(id=13, sticker=None, media=tl_types.MessageMediaDocument(document=doc_huge), text="فایل بزرگ")

        assert not joiner_mod._is_valid_capturable_media(m_sticker)
        assert not joiner_mod._is_valid_capturable_media(m_web)
        assert joiner_mod._is_valid_capturable_media(m_ok)

        bot_chat = SimpleNamespace(id=778, bot=True, username="BotMedia")
        tmp_dl_file = os.path.join(_TMP.name, "dl_sample.mp4")
        with open(tmp_dl_file, "wb") as fh:
            fh.write(b"0" * 64)

        async def _fake_dl(_cli, _m, _dir):
            # copy to temp_dir so we prove cleanup removes temp file!
            p = os.path.join(_dir, "dl_copy.mp4")
            shutil.copyfile(tmp_dl_file, p)
            return p

        async def _fake_send(_cli, dest, fp, **_kw):
            client.sent_files.append((dest, fp))
            return SimpleNamespace(media=None)

        with (
            patch.object(joiner_mod, "send_media_clean", new=AsyncMock(side_effect=ChatForwardsRestrictedError(request=None))),
            patch.object(joiner_mod, "fast_download_media", side_effect=_fake_dl) as dl_mock,
            patch.object(joiner_mod, "fast_send_file", side_effect=_fake_send),
            patch.object(joiner_mod, "cleanup_recents", new=AsyncMock()),
            patch.object(shutil, "disk_usage", return_value=SimpleNamespace(free=joiner_mod.JOINER_MIN_FREE_DISK_BYTES + 100)),
        ):
            saved, skipped = await plugin._save_captured_media(bot_chat, [m_ok, m_huge])

        assert saved == 1 and skipped == 1
        assert dl_mock.call_count == 1  # oversized m_huge never triggered download!
        assert not os.path.exists(client.sent_files[0][1])  # temp file deleted in finally!

    asyncio.run(run())


def test_special_panel_joiner_settings_fsm_and_help():
    async def run():
        await _reset_db()
        u = await db.create_user(8501, "SpecUser", "spu")
        # Grant joiner WITHOUT user_info -> sp:card:joiner and sp:jn:* MUST still work!
        await db.set_user_feature_override(u["id"], "joiner", "allow")
        await db.set_user_feature_override(u["id"], "user_info", "deny")
        await db.set_feature(u["id"], "joiner", True, {"auto_save": False})

        # 1) sp:card:joiner + sp:jn:menu + sp:jn:tog (preserves FeatureToggle.is_enabled=True!)
        q_card = _FakeQuery("sp:card:joiner", 8501)
        await special_mod.route_special_callbacks(_cb_upd(q_card), _ctx())
        assert "sp:jn:menu" in str(q_card.edits[-1]["reply_markup"])
        _assert_ui_clean(q_card.edits[-1]["text"], q_card.edits[-1]["reply_markup"], "sp:card:joiner")

        q_tog = _FakeQuery("sp:jn:tog", 8501)
        await special_mod.route_special_callbacks(_cb_upd(q_tog), _ctx())
        ent_on = await db.get_feature_entry(u["id"], "joiner")
        assert ent_on["is_enabled"] is True and ent_on["config_json"]["auto_save"] is True

        q_tog2 = _FakeQuery("sp:jn:tog", 8501)
        await special_mod.route_special_callbacks(_cb_upd(q_tog2), _ctx())
        ent_off = await db.get_feature_entry(u["id"], "joiner")
        assert ent_off["is_enabled"] is True and ent_off["config_json"]["auto_save"] is False

        # 2) sp:jn:dst_custom sets awaiting_joiner_dest, sp:jn:menu clears it
        ctx = _ctx()
        await special_mod.route_special_callbacks(_cb_upd(_FakeQuery("sp:jn:dst_custom", 8501)), ctx)
        assert ctx.user_data.get("awaiting_joiner_dest") is True

        await special_mod.route_special_callbacks(_cb_upd(_FakeQuery("sp:jn:menu", 8501)), ctx)
        assert "awaiting_joiner_dest" not in ctx.user_data

        # Valid text input via handle_text_router ("ذخیره" -> saved)
        await special_mod.route_special_callbacks(_cb_upd(_FakeQuery("sp:jn:dst_custom", 8501)), ctx)
        m_saved = _FakeBotMsg("ذخیره", 8501)
        await handlers_mod.handle_text_router(_msg_upd(m_saved, 8501), ctx)
        assert "awaiting_joiner_dest" not in ctx.user_data
        tgt = await db.get_storage_target(u["id"], "joiner")
        assert tgt is not None and tgt["target_type"] == "saved"

        # 3) 2-step cancel pending leaves sp:jn:can -> sp:jn:canc
        await db.create_joiner_scheduled_leaves(
            u["id"], 8501, [{"peer_id": 9911, "access_hash": 1, "peer_type": "channel", "title": "T"}],
            datetime.now(timezone.utc) + timedelta(minutes=5),
        )
        q_can = _FakeQuery("sp:jn:can", 8501)
        await special_mod.route_special_callbacks(_cb_upd(q_can), ctx)
        assert "sp:jn:canc" in str(q_can.edits[-1]["reply_markup"])
        assert await db.count_pending_joiner_leaves(u["id"]) == 1
        _assert_ui_clean(q_can.edits[-1]["text"], q_can.edits[-1]["reply_markup"], "sp:jn:can")

        q_canc = _FakeQuery("sp:jn:canc", 8501)
        await special_mod.route_special_callbacks(_cb_upd(q_canc), ctx)
        assert await db.count_pending_joiner_leaves(u["id"]) == 0

        # 4) Help headroom & visibility checks
        all_keys = set(FEATURES.keys())
        cmd_adm = hc.section_text_for_user("commands", all_keys, is_admin=True)
        cmd_usr = hc.section_text_for_user("commands", all_keys, is_admin=False)
        assert len(cmd_adm) <= 3600 and len(cmd_usr) <= 3600
        save_txt = hc.section_text_for_user("save", all_keys, is_admin=False)
        assert ".جوینر" in save_txt
        _assert_ui_clean(save_txt, None, "help_save")

    asyncio.run(run())


def test_phase25b_real_tl_reply_inline_vs_reply_keyboard_and_no_bidi_info():
    """ReplyKeyboardMarkup with .rows must NEVER shadow real ReplyInlineMarkup; zero ℹ️ in joiner/chat_picker."""
    for mod_path in ("plugins/joiner.py", "bot/chat_picker.py", "bot/special.py"):
        src = open(os.path.join(ROOT, mod_path), "r", encoding="utf-8").read()
        for bad in _FORBIDDEN_BIDI:
            assert bad not in src, f"{mod_path} contains forbidden BiDi char {bad!r}"

    real_inline_msg = tl_types.Message(
        id=101,
        peer_id=tl_types.PeerUser(777),
        date=datetime.now(timezone.utc),
        message="ابتدا در کانال عضو شوید",
        reply_markup=tl_types.ReplyInlineMarkup(
            rows=[
                tl_types.KeyboardButtonRow(buttons=[
                    tl_types.KeyboardButtonUrl("عضویت", "https://t.me/+yJ7ooOeD0Yg3NmQ8"),
                ]),
                tl_types.KeyboardButtonRow(buttons=[
                    tl_types.KeyboardButtonCallback("تایید عضویت", b"check"),
                ]),
            ]
        ),
    )
    links, vbtn = parse_joiner_buttons(real_inline_msg)
    assert links == [("invite", "yJ7ooOeD0Yg3NmQ8")]
    assert vbtn == {"kind": "callback", "row": 1, "col": 0, "label": "تایید عضویت"}

    real_reply_kb_msg = tl_types.Message(
        id=102,
        peer_id=tl_types.PeerUser(777),
        date=datetime.now(timezone.utc),
        message="کیبورد پایین",
        reply_markup=tl_types.ReplyKeyboardMarkup(
            rows=[tl_types.KeyboardButtonRow(buttons=[tl_types.KeyboardButton("منو")])]
        ),
    )
    assert parse_joiner_buttons(real_reply_kb_msg) == ([], None)

    async def run():
        client = SimpleNamespace(
            get_messages=AsyncMock(return_value=[real_reply_kb_msg, real_inline_msg])
        )
        plugin = JoinerPlugin.__new__(JoinerPlugin)
        plugin.client = client
        picked = await plugin._find_target_message(777, None)
        assert picked is real_inline_msg

    asyncio.run(run())


def test_phase25b_native_chat_picker_and_special_rename():
    from telegram import (
        KeyboardButtonRequestChat,
        KeyboardButtonRequestUsers,
        ReplyKeyboardMarkup,
        ReplyKeyboardRemove,
    )
    from bot import chat_picker, keyboards as kb_mod

    kb_main = kb_mod.main_menu_kb(has_account=True, is_admin=False, allowed_features=set(FEATURES.keys()))
    kb_texts = [btn.text for row in kb_main.inline_keyboard for btn in row]
    assert any("قابلیت‌های ویژه" in txt for txt in kb_texts)
    assert not any("ویژگی‌های ویژه" in txt for txt in kb_texts)
    cmd_adm = hc.section_text_for_user("commands", set(FEATURES.keys()), is_admin=True)
    assert len(cmd_adm) <= 3600

    # Reusable builder supports channel, group, AND user picker buttons
    full_picker = chat_picker.build_chat_picker_keyboard(
        channel_req_id=10, group_req_id=11, user_req_id=12
    )
    assert isinstance(full_picker, ReplyKeyboardMarkup)
    assert full_picker.one_time_keyboard is False
    assert full_picker.is_persistent is True
    all_btns = [b for row in full_picker.keyboard for b in row]
    assert any(
        isinstance(getattr(b, "request_chat", None), KeyboardButtonRequestChat)
        and b.request_chat.chat_is_channel is True
        and b.request_chat.request_title is True
        and b.request_chat.request_username is True
        for b in all_btns
    )
    assert any(
        isinstance(getattr(b, "request_chat", None), KeyboardButtonRequestChat)
        and b.request_chat.chat_is_channel is False
        and b.request_chat.request_title is True
        and b.request_chat.request_username is True
        for b in all_btns
    )
    assert any(
        isinstance(getattr(b, "request_users", None), KeyboardButtonRequestUsers)
        and b.request_users.request_name is True
        and b.request_users.request_username is True
        for b in all_btns
    )
    assert any(b.text == "❌ انصراف" for b in all_btns)

    async def run():
        await _reset_db()
        u = await db.create_user(8601, "PickerUser", "pku")
        await db.set_user_feature_override(u["id"], "joiner", "allow")

        sent_bot_msgs: list[dict] = []

        async def _fake_send_message(chat_id, text="", reply_markup=None, **_kw):
            sent_bot_msgs.append({"chat_id": chat_id, "text": text, "reply_markup": reply_markup})
            return SimpleNamespace(message_id=700 + len(sent_bot_msgs))

        fake_bot = SimpleNamespace(send_message=_fake_send_message)
        ctx = SimpleNamespace(user_data={}, bot=fake_bot)

        # 1) Opening sp:jn:dst_custom sends native ReplyKeyboard picker
        await special_mod.route_special_callbacks(_cb_upd(_FakeQuery("sp:jn:dst_custom", 8601)), ctx)
        assert ctx.user_data.get("awaiting_joiner_dest") is True
        assert ctx.user_data.get("joiner_picker_open") is True
        assert len(sent_bot_msgs) == 1
        assert isinstance(sent_bot_msgs[0]["reply_markup"], ReplyKeyboardMarkup)

        # 2) Clicking "❌ انصراف" on ReplyKeyboard removes it & re-renders joiner settings
        m_cancel = _FakeBotMsg("❌ انصراف", 8601)
        await handlers_mod.handle_text_router(_msg_upd(m_cancel, 8601), ctx)
        assert "awaiting_joiner_dest" not in ctx.user_data
        assert "joiner_picker_open" not in ctx.user_data
        assert isinstance(m_cancel.replies[0][1]["reply_markup"], ReplyKeyboardRemove)
        assert "sp:jn:dst_custom" in str(m_cancel.replies[1][1]["reply_markup"])

        # 3) CHAT_SHARED when expired -> rejected cleanly without DB write
        m_exp = _FakeBotMsg("", 8601)
        m_exp.chat_shared = SimpleNamespace(
            request_id=chat_picker.PICK_JOINER_CHANNEL_REQ_ID,
            chat_id=-100777888,
            title="ExpiredChan",
            username="expchan",
        )
        await handlers_mod.handle_shared_chat_picker(_msg_upd(m_exp, 8601), ctx)
        assert isinstance(m_exp.replies[-1][1]["reply_markup"], ReplyKeyboardRemove)
        assert await db.get_storage_target(u["id"], "joiner") is None

        # 4) Inaccessible chat keeps awaiting_joiner_dest active
        await special_mod.route_special_callbacks(_cb_upd(_FakeQuery("sp:jn:dst_custom", 8601)), ctx)
        fake_cli = SimpleNamespace(get_entity=AsyncMock(side_effect=ValueError("nope")))
        with patch.dict(client_manager.active_clients, {u["id"]: fake_cli}, clear=False):
            m_bad = _FakeBotMsg("", 8601)
            m_bad.chat_shared = SimpleNamespace(
                request_id=chat_picker.PICK_JOINER_CHANNEL_REQ_ID,
                chat_id=-100111222,
                title="PrivateNoAccess",
                username="",
            )
            await handlers_mod.handle_shared_chat_picker(_msg_upd(m_bad, 8601), ctx)
        assert ctx.user_data.get("awaiting_joiner_dest") is True
        assert "عضو نیست" in m_bad.replies[-1][0]
        assert await db.get_storage_target(u["id"], "joiner") is None

        # 5) Accessible shared channel saves StorageTarget & cleans up ReplyKeyboard + FSM state
        ch_ent = _mk_channel(555666, "My Target Channel", access_hash=123, left=False)
        fake_cli_ok = SimpleNamespace(get_entity=AsyncMock(return_value=ch_ent))
        with patch.dict(client_manager.active_clients, {u["id"]: fake_cli_ok}, clear=False):
            m_ok = _FakeBotMsg("", 8601)
            m_ok.chat_shared = SimpleNamespace(
                request_id=chat_picker.PICK_JOINER_CHANNEL_REQ_ID,
                chat_id=-100555666,
                title="My Target Channel",
                username="mytarget",
            )
            await handlers_mod.handle_shared_chat_picker(_msg_upd(m_ok, 8601), ctx)

        assert "awaiting_joiner_dest" not in ctx.user_data
        assert "joiner_picker_open" not in ctx.user_data
        assert isinstance(m_ok.replies[0][1]["reply_markup"], ReplyKeyboardRemove)
        assert "sp:jn:menu" not in str(m_ok.replies[0][1]["reply_markup"])
        assert "sp:jn:dst_custom" in str(m_ok.replies[1][1]["reply_markup"])
        tgt = await db.get_storage_target(u["id"], "joiner")
        assert tgt is not None
        assert tgt["target_type"] == "custom"
        assert int(tgt["target_id"]) == -1000000555666
        assert tgt["target_title"] == "My Target Channel"

    asyncio.run(run())


def test_phase25c_invite_already_left_true_titles_and_callback_answer():
    """
    Phase 25C:
      1) ChatInviteAlready(chat.left=True) MUST proceed to ImportChatInviteRequest & schedule leave.
      2) ChatInviteAlready(chat.left=False) stays untouched & prints escaped RTL-isolated channel title.
      3) Verify button BotCallbackAnswer.message is HTML-escaped and included in Bot-PV report.
    """
    from telethon.tl.types.messages import BotCallbackAnswer

    async def run():
        await _reset_db()
        u = await db.create_user(8701, "InvLeftUser", "ilu")
        await db.set_user_feature_override(u["id"], "joiner", "allow")
        notices: list[str] = []

        async def _fake_notify(_tg, txt, **_kw):
            notices.append(txt)
            return True

        class _Client:
            def __init__(self):
                self._h = None

            async def get_me(self):
                return SimpleNamespace(id=8701)

            def add_event_handler(self, fn, ev):
                self._h = (fn, ev)

            async def get_messages(self, _chat, limit=15):
                return []

            async def get_entity(self, ref):
                if ref == "RealMemberPub":
                    return _mk_channel(702, "RealMember <A&B>", access_hash=22, left=False)
                raise AssertionError(f"Unknown entity ref: {ref}")

            async def __call__(self, req):
                if isinstance(req, CheckChatInviteRequest):
                    raise AssertionError("CheckChatInviteRequest must not be called")
                if isinstance(req, ImportChatInviteRequest):
                    if req.hash == "JoinDirectHash":
                        return SimpleNamespace(
                            chats=[_mk_channel(701, "JoinedChan", access_hash=11, left=False)]
                        )
                    if req.hash == "AlreadyPrivHash":
                        raise UserAlreadyParticipantError(request=req)
                if isinstance(req, GetChannelsRequest):
                    cid = int(req.id[0].channel_id)
                    if cid == 702:
                        return SimpleNamespace(
                            chats=[_mk_channel(702, "RealMember <A&B>", access_hash=22, left=False)]
                        )
                raise AssertionError(f"Unexpected request: {req!r}")

        cli = _Client()
        plugin = JoinerPlugin(cli, u["id"])
        await plugin.start()
        cmd_fn = cli._h[0]

        target_msg = tl_types.Message(
            id=200,
            peer_id=tl_types.PeerUser(888),
            date=datetime.now(timezone.utc),
            message="عضو شوید",
            reply_markup=tl_types.ReplyInlineMarkup(rows=[
                tl_types.KeyboardButtonRow(buttons=[
                    tl_types.KeyboardButtonUrl("1", "https://t.me/+JoinDirectHash"),
                    tl_types.KeyboardButtonUrl("2", "https://t.me/RealMemberPub"),
                ]),
                tl_types.KeyboardButtonRow(buttons=[
                    tl_types.KeyboardButtonCallback("تایید", b"ok"),
                ]),
            ]),
        )
        ans_obj = BotCallbackAnswer(
            cache_time=0,
            message="ابتدا در <همه> کانال‌ها عضو شوید & تایید بزنید",
        )
        target_wrap = SimpleNamespace(
            id=target_msg.id,
            out=False,
            reply_markup=target_msg.reply_markup,
            click=AsyncMock(return_value=ans_obj),
        )
        bot_chat = SimpleNamespace(id=888, bot=True, username="VerifyBot", first_name="VerifyBot")
        ev = SimpleNamespace(
            out=True,
            is_private=True,
            is_reply=True,
            id=201,
            chat_id=888,
            pattern_match=re.match(joiner_mod._CMD_RE, ".جوینر لفت 5"),
            get_chat=AsyncMock(return_value=bot_chat),
            get_reply_message=AsyncMock(return_value=target_wrap),
            delete=AsyncMock(),
        )

        with (
            patch.object(joiner_mod, "JOIN_DELAY_MIN", 0.0),
            patch.object(joiner_mod, "JOIN_DELAY_MAX", 0.0),
            patch.object(joiner_mod, "JOINER_COOLDOWN_SECONDS", 0.0),
            patch.object(joiner_mod, "POST_VERIFY_CHECK_SECONDS", 0.0),
            patch.object(runtime, "notify_user", side_effect=_fake_notify),
        ):
            await cmd_fn(ev)

        assert len(notices) == 1
        rep = notices[0]
        assert "عضویت جدید: <b>1</b>" in rep
        assert "عضو قبلی (دست‌نخورده): <b>1</b>" in rep
        assert "RealMember &lt;A&amp;B&gt;" in rep
        assert "💬 پاسخ دکمه تایید:" in rep
        assert "ابتدا در &lt;همه&gt; کانال‌ها عضو شوید &amp; تایید بزنید" in rep
        _assert_ui_clean(rep, None, "phase25c_report")

        # Only WasLeftChan (701) was newly joined & scheduled for auto-leave!
        async with db._session() as s:
            rows = list(
                (await s.execute(select(JoinerScheduledLeave).where(JoinerScheduledLeave.user_id == u["id"])))
                .scalars()
                .all()
            )
        assert [int(r.peer_id) for r in rows] == [701]

    asyncio.run(run())


def test_phase25d_flood_retry_status_edit_and_transparent_report():
    """
    Phase 25D:
      1) Short FloodWaitError(3) retries up to 2x on same target & across multiple links + verify click retry 1x.
      2) CheckChatInviteRequest is NEVER called; UserAlreadyParticipantError never scheduled for auto-leave.
      3) Outgoing .جوینر message is edited once to '⏳ در حال انجام...' and deleted inside finally.
      4) Long FloodWaitError(60) aborts cleanly, keeps partial scheduled leaves, and omits misleading auto-save line.
      5) Joined titles (HTML-escaped & RTL-isolated) + skipped_count appear in report.
    """
    from telethon.tl.types.messages import BotCallbackAnswer

    assert joiner_mod.JOIN_DELAY_MIN == 2.5
    assert joiner_mod.JOIN_DELAY_MAX == 4.5
    assert joiner_mod.MAX_AUTO_WAIT_FLOOD_SECONDS == 600
    assert joiner_mod.MAX_TOTAL_FLOOD_WAIT_SECONDS == 900
    assert joiner_mod.MAX_FLOOD_RETRIES_PER_TARGET == 3

    async def run():
        await _reset_db()
        u = await db.create_user(8801, "FloodRetryUser", "fru")
        await db.set_user_feature_override(u["id"], "joiner", "allow")
        await db.set_feature(u["id"], "joiner", True, {"auto_save": True})

        notices: list[str] = []
        sleeps: list[float] = []

        async def _fake_notify(_tg, txt, **_kw):
            notices.append(txt)
            return True

        async def _fake_sleep(sec):
            sleeps.append(float(sec))
            return False

        bot_chat = SimpleNamespace(id=999, bot=True, username="Bot25D", first_name="Bot25D")

        # --- Run 1: Multiple short FloodWaitError(3) on link 1 (2x retries), link 2 (1x retry), already-member, expired, and verify (1x retry) ---
        attempts: dict[str, int] = {}
        verify_attempts = [0]

        class _RetryClient:
            def __init__(self):
                self._h = None

            async def get_me(self):
                return SimpleNamespace(id=8801)

            def add_event_handler(self, fn, ev):
                self._h = (fn, ev)

            def remove_event_handler(self, _fn):
                pass

            async def get_messages(self, _chat, limit=15):
                return []

            async def __call__(self, req):
                if isinstance(req, CheckChatInviteRequest):
                    raise AssertionError("CheckChatInviteRequest must NEVER be called in Phase 25D!")
                if isinstance(req, ImportChatInviteRequest):
                    h = req.hash
                    attempts[h] = attempts.get(h, 0) + 1
                    if h == "FlTwoRetries1":
                        if attempts[h] <= 2:
                            raise FloodWaitError(request=req, capture=3)
                        return SimpleNamespace(
                            chats=[_mk_channel(901, "Joined <One & Alpha>", access_hash=1, left=False)]
                        )
                    if h == "FlOneRetry22":
                        if attempts[h] == 1:
                            raise FloodWaitError(request=req, capture=3)
                        return SimpleNamespace(
                            chats=[
                                _mk_channel(999, "LeftStub", access_hash=9, left=True),
                                _mk_channel(902, "Joined Two", access_hash=2, left=False),
                            ]
                        )
                    if h == "AlreadyInvite3":
                        raise UserAlreadyParticipantError(request=req)
                    if h == "ExpiredInvite4":
                        raise InviteHashExpiredError(request=req)
                raise AssertionError(f"Unexpected call: {req!r}")

        async def _verify_click(*_args, **_kw):
            verify_attempts[0] += 1
            if verify_attempts[0] == 1:
                raise FloodWaitError(request=None, capture=3)
            return BotCallbackAnswer(cache_time=0, message="عضویت تایید شد")

        msg_retry = SimpleNamespace(
            id=300,
            out=False,
            reply_markup=_mk_markup(
                [_mk_url_btn("1", "https://t.me/+FlTwoRetries1")],
                [_mk_url_btn("2", "https://t.me/+FlOneRetry22")],
                [_mk_url_btn("3", "https://t.me/+AlreadyInvite3")],
                [_mk_url_btn("4", "https://t.me/+ExpiredInvite4")],
                [_mk_cb_btn("تایید", b"v")],
            ),
            click=AsyncMock(side_effect=_verify_click),
        )
        ev_retry = SimpleNamespace(
            out=True,
            is_private=True,
            is_reply=True,
            id=301,
            chat_id=999,
            pattern_match=re.match(joiner_mod._CMD_RE, ".جوینر لفت 7"),
            get_chat=AsyncMock(return_value=bot_chat),
            get_reply_message=AsyncMock(return_value=msg_retry),
            edit=AsyncMock(),
            delete=AsyncMock(),
        )

        cli = _RetryClient()
        plugin = JoinerPlugin(cli, u["id"])
        await plugin.start()
        cmd_fn = cli._h[0]

        with (
            patch.object(joiner_mod, "JOIN_DELAY_MIN", 0.0),
            patch.object(joiner_mod, "JOIN_DELAY_MAX", 0.0),
            patch.object(joiner_mod, "JOINER_COOLDOWN_SECONDS", 0.0),
            patch.object(joiner_mod, "CAPTURE_WINDOW_SECONDS", 0.0),
            patch.object(joiner_mod, "POST_VERIFY_CHECK_SECONDS", 0.0),
            patch.object(plugin, "_wait_or_cancel", side_effect=_fake_sleep),
            patch.object(runtime, "notify_user", side_effect=_fake_notify),
        ):
            await cmd_fn(ev_retry)

        ev_retry.edit.assert_any_await("⏳ در حال انجام عملیات جوینر (4 لینک)...")
        ev_retry.delete.assert_awaited_once()
        assert verify_attempts[0] == 2
        assert sleeps.count(4.0) == 4  # 2x + 1x in join loop + 1x in verify click (3+1 = 4s)

        rep1 = notices[-1]
        assert "عضویت جدید: <b>2</b>" in rep1
        assert "Joined &lt;One &amp; Alpha&gt;" in rep1
        assert "Joined Two" in rep1
        assert "عضو قبلی (دست‌نخورده): <b>1</b>" in rep1
        assert "ردشده/منقضی: <b>1</b>" in rep1
        assert "✅ دکمه تایید زده شد" in rep1
        assert "📥 ذخیره‌ی خودکار" in rep1
        _assert_ui_clean(rep1, None, "phase25d_retry_report")

        async with db._session() as s:
            rows = list(
                (await s.execute(select(JoinerScheduledLeave).where(JoinerScheduledLeave.user_id == u["id"])))
                .scalars()
                .all()
            )
        assert {int(r.peer_id) for r in rows} == {901, 902}

        # --- Run 2: Long FloodWaitError(60) aborts without retry, persists partial leave, and hides auto-save line ---
        await db.cancel_pending_joiner_leaves(u["id"])
        sleeps.clear()

        class _LongFWClient:
            def __init__(self):
                self._h = None

            async def get_me(self):
                return SimpleNamespace(id=8801)

            def add_event_handler(self, fn, ev):
                self._h = (fn, ev)

            def remove_event_handler(self, _fn):
                pass

            async def __call__(self, req):
                if isinstance(req, ImportChatInviteRequest):
                    if req.hash == "PartialOkHash1":
                        return SimpleNamespace(chats=[_mk_channel(903, "PartialChan", access_hash=3, left=False)])
                    if req.hash == "LongFloodHash2":
                        raise FloodWaitError(request=req, capture=900)
                raise AssertionError("Must not continue after long FloodWait")

        msg_long = SimpleNamespace(
            id=310,
            out=False,
            reply_markup=_mk_markup(
                [_mk_url_btn("1", "https://t.me/+PartialOkHash1")],
                [_mk_url_btn("2", "https://t.me/+LongFloodHash2")],
                [_mk_cb_btn("تایید", b"v")],
            ),
            click=AsyncMock(),
        )
        ev_long = SimpleNamespace(
            out=True,
            is_private=True,
            is_reply=True,
            id=311,
            chat_id=999,
            pattern_match=re.match(joiner_mod._CMD_RE, ".جوینر لفت 5"),
            get_chat=AsyncMock(return_value=bot_chat),
            get_reply_message=AsyncMock(return_value=msg_long),
            edit=AsyncMock(),
            delete=AsyncMock(),
        )

        cli2 = _LongFWClient()
        plugin2 = JoinerPlugin(cli2, u["id"])
        await plugin2.start()

        with (
            patch.object(joiner_mod, "JOIN_DELAY_MIN", 0.0),
            patch.object(joiner_mod, "JOIN_DELAY_MAX", 0.0),
            patch.object(joiner_mod, "JOINER_COOLDOWN_SECONDS", 0.0),
            patch.object(joiner_mod.asyncio, "sleep", side_effect=_fake_sleep),
            patch.object(runtime, "notify_user", side_effect=_fake_notify),
        ):
            await cli2._h[0](ev_long)

        ev_long.edit.assert_awaited_once_with("⏳ در حال انجام عملیات جوینر (2 لینک)...")
        ev_long.delete.assert_awaited_once()
        msg_long.click.assert_not_awaited()
        assert sleeps == []

        rep2 = notices[-1]
        assert "PartialChan" in rep2
        assert "محدودیت موقت تلگرام" in rep2
        assert "15 دقیقه" in rep2
        assert "حدود حدود" not in rep2
        assert "مدیایی از ربات دریافت نشد" not in rep2
        assert "📥 ذخیره‌ی خودکار" not in rep2
        _assert_ui_clean(rep2, None, "phase25d_long_fw_report")

        async with db._session() as s:
            rows2 = list(
                (await s.execute(select(JoinerScheduledLeave).where(JoinerScheduledLeave.user_id == u["id"], JoinerScheduledLeave.status == "pending")))
                .scalars()
                .all()
            )
        assert [int(r.peer_id) for r in rows2] == [903]

    asyncio.run(run())


def test_phase25e_5min_flood_auto_wait_cancel_and_report_blocklist():
    """
    Phase 25E:
      1) 5-min FloodWait(300) edits status ('محدودیت تلگرام' & '5 دقیقه صبر کن'), waits 301s via _wait_or_cancel,
         resumes ('در حال ادامه عملیات جوینر'), finishes remaining links & verify, schedules leaves AFTER wait, deletes status.
      2) '.جوینر لغو' during active FloodWait wakes & cancels sleeping run without verify/leaves & deletes status.
      3) parse_joiner_buttons NEVER picks non-verify buttons ('گزارش', etc.), either on keyword match or fallback.
    """
    # --- A) Non-verify blocklist ---
    msg_with_report = SimpleNamespace(
        reply_markup=_mk_markup(
            [_mk_url_btn("کانال ۱", "https://t.me/ChanAlpha")],
            [_mk_cb_btn("✅ تایید عضویت", b"ok"), _mk_cb_btn("⚠️ گزارش", b"rep")],
        )
    )
    tgts1, v1 = parse_joiner_buttons(msg_with_report)
    assert tgts1 == [("public", "ChanAlpha")]
    assert v1 == {"kind": "callback", "row": 1, "col": 0, "label": "✅ تایید عضویت"}

    msg_unknown_then_report = SimpleNamespace(
        reply_markup=_mk_markup(
            [_mk_url_btn("کانال ۱", "https://t.me/ChanBeta")],
            [_mk_cb_btn("عضویت کامل شد 🚀", b"go")],
            [_mk_cb_btn("⚠️ گزارش تخلف", b"rep")],
        )
    )
    _, v2 = parse_joiner_buttons(msg_unknown_then_report)
    assert v2 == {"kind": "callback", "row": 1, "col": 0, "label": "عضویت کامل شد 🚀"}

    msg_only_report = SimpleNamespace(
        reply_markup=_mk_markup(
            [_mk_url_btn("کانال ۱", "https://t.me/ChanGamma")],
            [_mk_cb_btn("⚠️ گزارش", b"rep")],
        )
    )
    tgts3, v3 = parse_joiner_buttons(msg_only_report)
    assert tgts3 == [("public", "ChanGamma")]
    assert v3 is None

    async def run():
        await _reset_db()
        u = await db.create_user(8901, "Wait5MinUser", "w5u")
        await db.set_user_feature_override(u["id"], "joiner", "allow")
        notices: list[str] = []

        async def _fake_notify(_tg, txt, **_kw):
            notices.append(txt)
            return True

        bot_chat = SimpleNamespace(id=1010, bot=True, username="Bot25E", first_name="Bot25E")

        # --- B) 5-min FloodWait(300) on link #6 resumes cleanly & schedules leaves AFTER wait ---
        seen_attempts: dict[str, int] = {}
        verify_called = [False]
        wait_calls: list[float] = []

        class _Client5Min:
            def __init__(self):
                self._h = None

            async def get_me(self):
                return SimpleNamespace(id=8901)

            def add_event_handler(self, fn, ev):
                self._h = (fn, ev)

            async def __call__(self, req):
                if isinstance(req, ImportChatInviteRequest):
                    h = req.hash
                    seen_attempts[h] = seen_attempts.get(h, 0) + 1
                    if h == "HashLink666" and seen_attempts[h] == 1:
                        raise FloodWaitError(request=req, capture=300)
                    idx_n = int(h[-1])
                    return SimpleNamespace(
                        chats=[_mk_channel(1000 + idx_n, f"Chan{idx_n}", access_hash=idx_n, left=False)]
                    )
                raise AssertionError(f"Unexpected req: {req!r}")

        links_row = [_mk_url_btn(f"L{i}", f"https://t.me/+HashLink00{i}") if i != 6 else _mk_url_btn("L6", "https://t.me/+HashLink666") for i in range(1, 8)]

        async def _verify_ok(*_a, **_kw):
            verify_called[0] = True
            return None

        msg_5m = SimpleNamespace(
            id=500,
            out=False,
            reply_markup=_mk_markup(links_row, [_mk_cb_btn("تایید", b"ok")]),
            click=AsyncMock(side_effect=_verify_ok),
        )
        ev_5m = SimpleNamespace(
            out=True,
            is_private=True,
            is_reply=True,
            id=501,
            chat_id=1010,
            pattern_match=re.match(joiner_mod._CMD_RE, ".جوینر لفت 4"),
            get_chat=AsyncMock(return_value=bot_chat),
            get_reply_message=AsyncMock(return_value=msg_5m),
            edit=AsyncMock(),
            delete=AsyncMock(),
        )

        cli = _Client5Min()
        plugin = JoinerPlugin(cli, u["id"])
        await plugin.start()

        created_calls: list[list] = []
        orig_create = db.create_joiner_scheduled_leaves

        async def _spy_create(uid, otg, items, leave_at, **kw):
            assert verify_called[0] is True  # auto-leave MUST be scheduled AFTER join + wait + verify!
            created_calls.append(items)
            return await orig_create(uid, otg, items, leave_at, **kw)

        async def _fake_wait(sec: float) -> bool:
            wait_calls.append(float(sec))
            return False

        with (
            patch.object(joiner_mod, "JOIN_DELAY_MIN", 0.0),
            patch.object(joiner_mod, "JOIN_DELAY_MAX", 0.0),
            patch.object(joiner_mod, "JOINER_COOLDOWN_SECONDS", 0.0),
            patch.object(joiner_mod, "POST_VERIFY_CHECK_SECONDS", 0.0),
            patch.object(plugin, "_wait_or_cancel", side_effect=_fake_wait),
            patch.object(db, "create_joiner_scheduled_leaves", side_effect=_spy_create),
            patch.object(runtime, "notify_user", side_effect=_fake_notify),
        ):
            await cli._h[0](ev_5m)

        assert 301.0 in wait_calls
        edits = [c.args[0] for c in ev_5m.edit.await_args_list]
        assert any("محدودیت تلگرام" in txt and "5 دقیقه صبر کن" in txt for txt in edits)
        assert any("در حال ادامه عملیات جوینر" in txt for txt in edits)
        ev_5m.delete.assert_awaited_once()
        assert verify_called[0] is True
        assert len(created_calls) == 1 and len(created_calls[0]) == 7
        assert "عضویت جدید: <b>7</b>" in notices[-1]

        # --- C) .جوینر لغو cancels an actively sleeping run cleanly ---
        await db.cancel_pending_joiner_leaves(u["id"])
        notices.clear()
        sleeping_entered = asyncio.Event()

        class _ClientSleeping:
            def __init__(self):
                self._h = None

            async def get_me(self):
                return SimpleNamespace(id=8901)

            def add_event_handler(self, fn, ev):
                self._h = (fn, ev)

            async def __call__(self, req):
                if isinstance(req, ImportChatInviteRequest):
                    if req.hash == "SleepCancelHash":
                        raise FloodWaitError(request=req, capture=180)
                    return SimpleNamespace(chats=[_mk_channel(1099, "BeforeCancel", access_hash=9, left=False)])
                raise AssertionError(req)

        cli_sl = _ClientSleeping()
        pl_sl = JoinerPlugin(cli_sl, u["id"])
        await pl_sl.start()

        orig_wait_or_cancel = pl_sl._wait_or_cancel

        async def _signaling_wait(sec: float) -> bool:
            sleeping_entered.set()
            return await orig_wait_or_cancel(sec)

        msg_sl = SimpleNamespace(
            id=600,
            out=False,
            reply_markup=_mk_markup(
                [_mk_url_btn("1", "https://t.me/+SleepCancelHash")],
                [_mk_cb_btn("تایید", b"ok")],
            ),
            click=AsyncMock(),
        )
        ev_sl = SimpleNamespace(
            out=True,
            is_private=True,
            is_reply=True,
            id=601,
            chat_id=1010,
            pattern_match=re.match(joiner_mod._CMD_RE, ".جوینر لفت 4"),
            get_chat=AsyncMock(return_value=bot_chat),
            get_reply_message=AsyncMock(return_value=msg_sl),
            edit=AsyncMock(),
            delete=AsyncMock(),
        )
        ev_can_live = SimpleNamespace(
            out=True,
            is_private=False,
            is_reply=False,
            id=602,
            chat_id=-100555,
            pattern_match=re.match(joiner_mod._CMD_RE, ".جوینر لغو"),
            delete=AsyncMock(),
        )

        with (
            patch.object(joiner_mod, "JOIN_DELAY_MIN", 0.0),
            patch.object(joiner_mod, "JOIN_DELAY_MAX", 0.0),
            patch.object(joiner_mod, "JOINER_COOLDOWN_SECONDS", 0.0),
            patch.object(pl_sl, "_wait_or_cancel", side_effect=_signaling_wait),
            patch.object(runtime, "notify_user", side_effect=_fake_notify),
        ):
            t_run = asyncio.create_task(cli_sl._h[0](ev_sl))
            await sleeping_entered.wait()
            await cli_sl._h[0](ev_can_live)
            await t_run

        msg_sl.click.assert_not_awaited()
        ev_sl.delete.assert_awaited_once()
        ev_can_live.delete.assert_awaited_once()
        assert await db.count_pending_joiner_leaves(u["id"]) == 0
        assert any("عملیات در حال انتظار جوینر لغو شد" in n for n in notices)

    asyncio.run(run())


def test_phase25f_stale_leave_cancel_multi_round_antiloop_dedup_and_entities():
    """
    Phase 25F:
      1) Stale pending leaves for same source_bot_id / peer_ids are cancelled on run start.
      2) Multi-round edited message recovery: Round 1 hits FloodWait(300) + incomplete answer + edits message to 2 remaining links;
         Round 2 edits status, joins 2 remaining links, clicks verify, receives & auto-saves video, schedules all unique leaves AFTER Round 2.
      3) Zero-progress anti-loop guard stops cleanly without spinning past MAX_VERIFY_ROUNDS.
      4) Strict newly_joined dedup, left=True / ChannelForbidden exclusion, and '> 5' title overflow ('و 2 مورد دیگر').
      5) Merges URL buttons + MessageEntityTextUrl / MessageEntityUrl join links in text.
    """
    from telethon.tl.types.messages import BotCallbackAnswer

    # --- 5) Merge button + text entity links ---
    txt_ent = "عضو کانال دوم هم شوید: https://t.me/EntityPubTwo"
    ent_msg = SimpleNamespace(
        message=txt_ent,
        entities=[
            tl_types.MessageEntityTextUrl(offset=0, length=4, url="https://t.me/+EntityInvHash1"),
            tl_types.MessageEntityUrl(offset=txt_ent.index("https://"), length=len("https://t.me/EntityPubTwo")),
        ],
        reply_markup=_mk_markup(
            [_mk_url_btn("دکمه اول", "https://t.me/BtnChanOne")],
            [_mk_cb_btn("تایید", b"ok")],
        ),
    )
    merged_links, merged_verify = parse_joiner_buttons(ent_msg)
    assert merged_links == [
        ("public", "BtnChanOne"),
        ("invite", "EntityInvHash1"),
        ("public", "EntityPubTwo"),
    ]
    assert merged_verify == {"kind": "callback", "row": 1, "col": 0, "label": "تایید"}

    async def run():
        await _reset_db()
        u = await db.create_user(8951, "MultiRoundUser", "mru")
        await db.set_user_feature_override(u["id"], "joiner", "allow")
        await db.set_feature(u["id"], "joiner", True, {"auto_save": True})

        bot_chat = SimpleNamespace(id=2020, bot=True, username="MultiBot", first_name="MultiBot")
        notices: list[str] = []

        async def _fake_notify(_tg, txt, **_kw):
            notices.append(txt)
            return True

        # --- 1) Seed stale pending leaves for bot 2020 + unrelated bot 9999 ---
        past_due = datetime.now(timezone.utc) - timedelta(minutes=1)
        await db.create_joiner_scheduled_leaves(
            u["id"],
            8951,
            [{"peer_id": 2001, "access_hash": 1, "peer_type": "channel", "title": "StaleFromBot2020"}],
            past_due,
            source_bot_id=2020,
        )
        await db.create_joiner_scheduled_leaves(
            u["id"],
            8951,
            [{"peer_id": 9998, "access_hash": 9, "peer_type": "channel", "title": "OtherBotChan"}],
            past_due,
            source_bot_id=9999,
        )

        # --- 2) Multi-round run: Round 1 (5 joined + FloodWait 300), Verify edits target_msg down to 2 links; Round 2 joins 2 + saves video ---
        r1_links = [
            _mk_url_btn(f"C{i}", f"https://t.me/+R1Hash00{i}") if i != 5 else _mk_url_btn("C5", "https://t.me/+R1Flood5")
            for i in range(1, 8)
        ]
        r2_markup = _mk_markup(
            [_mk_url_btn("Rem1", "https://t.me/+R2Hash008"), _mk_url_btn("Rem2", "https://t.me/+R2Hash009")],
            [_mk_cb_btn("تایید نهایی", b"v2")],
        )
        edited_target_ref = tl_types.Message(
            id=700,
            peer_id=tl_types.PeerUser(2020),
            date=datetime.now(timezone.utc),
            message="هنوز عضو ۲ کانال زیر نشده‌اید",
            reply_markup=r2_markup,
        )

        flood_seen = [False]
        click_round = [0]
        handlers_attached: list = []

        class _MultiClient:
            def __init__(self):
                self._h = None

            async def get_me(self):
                return SimpleNamespace(id=8951)

            def add_event_handler(self, fn, ev):
                if getattr(ev, "outgoing", False):
                    self._h = (fn, ev)
                else:
                    handlers_attached.append(fn)

            def remove_event_handler(self, fn):
                if fn in handlers_attached:
                    handlers_attached.remove(fn)

            async def get_messages(self, _chat, ids=None):
                if ids == 700 and click_round[0] >= 1:
                    return edited_target_ref
                return None

            async def __call__(self, req):
                if isinstance(req, ImportChatInviteRequest):
                    h = req.hash
                    if h == "R1Flood5" and not flood_seen[0]:
                        flood_seen[0] = True
                        # Prove stale leaves for bot 2020 were ALREADY cancelled BEFORE waiting!
                        assert await db.count_pending_joiner_leaves(u["id"]) == 1  # only bot 9999 remains
                        raise FloodWaitError(request=req, capture=300)
                    if h == "R1Flood5":
                        # Include duplicate + forbidden + left=True chats to test strict filtering & dedup!
                        return SimpleNamespace(chats=[
                            tl_types.ChannelForbidden(id=2005, access_hash=5, title="Forb"),
                            _mk_channel(2005, "LeftStub", access_hash=5, left=True),
                            _mk_channel(2005, "Chan5", access_hash=5, left=False),
                        ])
                    num = int(h[-1])
                    return SimpleNamespace(
                        chats=[_mk_channel(2000 + num, f"Chan{num}", access_hash=num, left=False)]
                    )
                raise AssertionError(f"Unexpected request: {req!r}")

        async def _verify_multi(*_a, **_kw):
            click_round[0] += 1
            if click_round[0] == 1:
                return BotCallbackAnswer(cache_time=0, message="هنوز عضو همهٔ کانال‌های لازم نشده‌اید")
            # Round 2 verify triggers video delivery!
            vid_msg = SimpleNamespace(
                id=705,
                media=tl_types.MessageMediaDocument(
                    document=tl_types.Document(
                        id=77, access_hash=88, file_reference=b"r", date=datetime.now(timezone.utc),
                        mime_type="video/mp4", size=1024, dc_id=1, attributes=[],
                    )
                ),
                sticker=None,
                text="فیلم ارسالی ربات",
            )
            for fn in list(handlers_attached):
                await fn(SimpleNamespace(message=vid_msg))
            return BotCallbackAnswer(cache_time=0, message="✅ فایل ارسال شد")

        msg_multi = SimpleNamespace(
            id=700,
            out=False,
            reply_markup=_mk_markup(r1_links, [_mk_cb_btn("تایید", b"v1")]),
            click=AsyncMock(side_effect=_verify_multi),
        )
        ev_multi = SimpleNamespace(
            out=True,
            is_private=True,
            is_reply=True,
            id=701,
            chat_id=2020,
            pattern_match=re.match(joiner_mod._CMD_RE, ".جوینر لفت 6"),
            get_chat=AsyncMock(return_value=bot_chat),
            get_reply_message=AsyncMock(return_value=msg_multi),
            edit=AsyncMock(),
            delete=AsyncMock(),
        )
        # Attach click handler on edited_target_ref too (since Round 2 switches current_target_msg = edited_target_ref!)
        edited_wrap = SimpleNamespace(
            id=edited_target_ref.id,
            out=False,
            message=edited_target_ref.message,
            reply_markup=edited_target_ref.reply_markup,
            click=msg_multi.click,
        )

        cli_m = _MultiClient()
        cli_m.get_messages = AsyncMock(side_effect=lambda _c, ids=None: edited_wrap if (ids == 700 and click_round[0] >= 1) else None)
        pl_m = JoinerPlugin(cli_m, u["id"])
        await pl_m.start()

        with (
            patch.object(joiner_mod, "JOIN_DELAY_MIN", 0.0),
            patch.object(joiner_mod, "JOIN_DELAY_MAX", 0.0),
            patch.object(joiner_mod, "JOINER_COOLDOWN_SECONDS", 0.0),
            patch.object(joiner_mod, "CAPTURE_WINDOW_SECONDS", 0.05),
            patch.object(joiner_mod, "CAPTURE_IDLE_SECONDS", 0.01),
            patch.object(joiner_mod, "POST_VERIFY_CHECK_SECONDS", 0.05),
            patch.object(pl_m, "_wait_or_cancel", new=AsyncMock(return_value=False)),
            patch.object(pl_m, "_save_captured_media", new=AsyncMock(return_value=(1, 0))) as save_mock,
            patch.object(runtime, "notify_user", side_effect=_fake_notify),
        ):
            await cli_m._h[0](ev_multi)

        assert click_round[0] == 2
        save_mock.assert_awaited_once()
        ev_multi.delete.assert_awaited_once()
        edits_m = [c.args[0] for c in ev_multi.edit.await_args_list]
        assert any("🔄 2 لینک باقی‌مانده پیدا شد؛ ادامه عضویت (مرحله 2)" in txt for txt in edits_m)

        rep_m = notices[-1]
        #Wait: 7 links in Round 1 + 2 links in Round 2 = 9 unique channels -> 5 shown + "و 4 مورد دیگر"!
        assert "عضویت جدید: <b>9</b>" in rep_m
        assert "و 4 مورد دیگر" in rep_m
        assert "🔄 تکمیل عضویت در 2 مرحله انجام شد." in rep_m
        assert "<b>1</b> ذخیره شد" in rep_m
        _assert_ui_clean(rep_m, None, "phase25f_multi_report")

        # Verify all 9 from bot 2020 (+ 1 from unrelated bot 9999) are pending
        async with db._session() as s:
            rows_m = list(
                (await s.execute(select(JoinerScheduledLeave).where(JoinerScheduledLeave.user_id == u["id"], JoinerScheduledLeave.status == "pending")))
                .scalars()
                .all()
            )
        assert {int(r.peer_id) for r in rows_m if r.source_bot_id == 2020} == {2001, 2002, 2003, 2004, 2005, 2006, 2007, 2008, 2009}

        # --- 3) Zero-progress anti-loop guard + dedup of duplicate peer_id + >5 title cap check ---
        notices.clear()
        await db.cancel_pending_joiner_leaves(u["id"])
        spin_clicks = [0]

        class _SpinClient:
            def __init__(self):
                self._h = None

            async def get_me(self):
                return SimpleNamespace(id=8951)

            def add_event_handler(self, fn, ev):
                if getattr(ev, "outgoing", False):
                    self._h = (fn, ev)

            async def get_messages(self, _c, ids=None):
                return spin_msg

            async def __call__(self, req):
                if isinstance(req, ImportChatInviteRequest):
                    raise UserAlreadyParticipantError(request=req)
                raise AssertionError(req)

        spin_msg = SimpleNamespace(
            id=800,
            out=False,
            reply_markup=_mk_markup(
                [_mk_url_btn("S1", "https://t.me/+SpinHash111")],
                [_mk_cb_btn("تایید", b"ok")],
            ),
            click=AsyncMock(side_effect=lambda *_a, **_k: (spin_clicks.__setitem__(0, spin_clicks[0] + 1) or BotCallbackAnswer(cache_time=0, message="هنوز عضو نشده‌اید"))),
        )
        ev_spin = SimpleNamespace(
            out=True,
            is_private=True,
            is_reply=True,
            id=801,
            chat_id=2020,
            pattern_match=re.match(joiner_mod._CMD_RE, ".جوینر"),
            get_chat=AsyncMock(return_value=bot_chat),
            get_reply_message=AsyncMock(return_value=spin_msg),
            edit=AsyncMock(),
            delete=AsyncMock(),
        )
        cli_sp = _SpinClient()
        pl_sp = JoinerPlugin(cli_sp, u["id"])
        await pl_sp.start()
        with (
            patch.object(joiner_mod, "JOIN_DELAY_MIN", 0.0),
            patch.object(joiner_mod, "JOIN_DELAY_MAX", 0.0),
            patch.object(joiner_mod, "JOINER_COOLDOWN_SECONDS", 0.0),
            patch.object(joiner_mod, "POST_VERIFY_CHECK_SECONDS", 0.0),
            patch.object(runtime, "notify_user", side_effect=_fake_notify),
        ):
            await cli_sp._h[0](ev_spin)

        # Breaks cleanly after round 2 (zero progress with identical links!) -> never hits round 3!
        assert spin_clicks[0] == 2

        # Direct _join_targets_safely dedup test
        dup_links = [("invite", "DupA"), ("invite", "DupB")]
        pl_sp.client = AsyncMock(
            return_value=SimpleNamespace(chats=[_mk_channel(3001, "DupCh", access_hash=1, left=False)])
        )
        with (
            patch.object(joiner_mod, "JOIN_DELAY_MIN", 0.0),
            patch.object(joiner_mod, "JOIN_DELAY_MAX", 0.0),
        ):
            dup_res = await pl_sp._join_targets_safely(dup_links)
        assert len(dup_res["newly_joined"]) == 1

    asyncio.run(run())
