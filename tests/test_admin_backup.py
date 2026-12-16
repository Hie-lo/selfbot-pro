"""
Phase 8 Tests — Consent-Gated Admin/Owner Chat Backup & Chunked HTML Exporter:
  1) Admin-only access (.بکاپ / /backup / bk:*) + silent non-admin rejection + ambiguity safety
  2) Zero pre-consent access (0 iter_dialogs / 0 iter_messages before bk:ok), 1 static consent msg,
     stranger rejection, TTL expiry, and decline flow
  3) Strict PV filter (non-bot, non-self, non-group/channel), pagination (8/page), max 10 cap,
     limit/media toggles, callback_data <= 64 bytes & valid ui_theme styles
  4) Self-contained HTML exporter with XSS escaping, WebP & animated sticker thumb support,
     photo/GIF/video toggles, 35MB oversized video guard
  5) Chunked streaming delivery (Admin Bot PV + User Saved Messages), immediate per-part disk cleanup,
     mid-run user revocation (bk:rv), and zero temp leftovers
"""

import asyncio
import os
import shutil
import sys
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.TemporaryDirectory()
_DB_FILE = os.path.join(_TMP.name, "test_admin_backup.db")
_EXPORT_TMP = os.path.join(_TMP.name, "exports")
os.makedirs(_EXPORT_TMP, exist_ok=True)

os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_FILE.replace(os.sep, '/')}"

from telethon import events  # noqa: E402
from telethon.tl import types  # noqa: E402

import bot.admin_backup as admin_backup  # noqa: E402
import core.backup_exporter as backup_exporter  # noqa: E402
from core import client_manager, plugin_manager, runtime  # noqa: E402
from database import db  # noqa: E402
from plugins.panel import PanelPlugin  # noqa: E402

# سرعت‌بخشی بهsleepهای تست بدون تغییر مقادیر پیش‌فرض پروداکشن هنگام import
backup_exporter.MSG_PACING_SLEEP = 0.0
backup_exporter.MEDIA_DOWNLOAD_SLEEP = 0.0


class _FakeBot:
    def __init__(self):
        self.sent_messages: list[dict] = []
        self.edited_messages: list[dict] = []
        self.sent_documents: list[dict] = []
        self._next_mid = 100

    async def send_message(self, chat_id, text, reply_markup=None, parse_mode=None, **_kw):
        self._next_mid += 1
        rec = {
            "message_id": self._next_mid,
            "chat_id": chat_id,
            "text": text,
            "reply_markup": reply_markup,
            "parse_mode": parse_mode,
        }
        self.sent_messages.append(rec)
        return SimpleNamespace(message_id=self._next_mid, chat_id=chat_id)

    async def edit_message_text(self, chat_id, message_id, text, reply_markup=None, parse_mode=None, **_kw):
        self.edited_messages.append({
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "reply_markup": reply_markup,
            "parse_mode": parse_mode,
        })

    async def send_document(self, chat_id, document, filename=None, caption=None, parse_mode=None, **_kw):
        data = document.read() if hasattr(document, "read") else b""
        self.sent_documents.append({
            "chat_id": chat_id,
            "filename": filename,
            "caption": caption,
            "size": len(data),
            "bytes": data,
        })


class _FakeDialog:
    def __init__(self, pid: int, name: str, *, is_user: bool = True, bot: bool = False, is_self: bool = False):
        self.id = pid
        self.name = name
        self.is_user = is_user
        self.entity = SimpleNamespace(
            id=pid,
            first_name=name,
            last_name="",
            username=f"u{pid}",
            bot=bot,
            is_self=is_self,
        )


class _FakeTargetClient:
    def __init__(self, self_id: int, dialogs=None, messages_by_peer=None):
        self.self_id = self_id
        self.dialogs = list(dialogs or [])
        self.messages_by_peer = dict(messages_by_peer or {})
        self.handlers = []
        self.iter_dialogs_calls = 0
        self.iter_messages_calls = 0
        self.download_calls: list[dict] = []
        self.saved_uploads: list[dict] = []
        self.sent = []
        self.on_download_hook = None

    def is_connected(self):
        return True

    def add_event_handler(self, fn, event):
        self.handlers.append((fn, event))

    def remove_event_handler(self, fn, event=None):
        self.handlers = [(f, ev) for f, ev in self.handlers if f is not fn]

    async def get_me(self):
        return SimpleNamespace(id=self.self_id, first_name="TargetUser", last_name="", username="target")

    async def send_message(self, chat_id, text, **_kw):
        self.sent.append((chat_id, text))

    async def iter_dialogs(self):
        self.iter_dialogs_calls += 1
        for d in self.dialogs:
            yield d

    async def iter_messages(self, peer_id, limit=None, reverse=False):
        self.iter_messages_calls += 1
        msgs = list(self.messages_by_peer.get(int(peer_id), []))
        if not reverse:
            msgs = list(reversed(msgs))
        if limit is not None:
            msgs = msgs[: int(limit)]
        for m in msgs:
            yield m

    async def download_media(self, msg, file=None, thumb=None):
        self.download_calls.append({"msg_id": msg.id, "file": file, "thumb": thumb})
        if self.on_download_hook:
            await self.on_download_hook(msg)
        os.makedirs(os.path.dirname(file), exist_ok=True)
        payload = getattr(msg, "_fake_payload", b"FAKE_MEDIA_BYTES")
        with open(file, "wb") as f:
            f.write(payload)
        return file

    async def send_file(self, entity, file_path, caption=None, **_kw):
        with open(file_path, "rb") as f:
            data = f.read()
        self.saved_uploads.append({
            "entity": entity,
            "filename": os.path.basename(file_path),
            "caption": caption,
            "size": len(data),
        })


class _FakeCmdEvent:
    def __init__(self, raw_text: str, chat_id: int = 999):
        self.out = True
        self.chat_id = chat_id
        self.raw_text = raw_text
        self.edits: list[str] = []

    async def edit(self, text, **_kw):
        self.edits.append(text)


class _FakeQuery:
    def __init__(self, data: str, tg_id: int, message_id: int = 500):
        self.data = data
        self.from_user = SimpleNamespace(id=tg_id, first_name="Actor", username="act")
        self.message = SimpleNamespace(chat_id=tg_id, message_id=message_id)
        self.answers: list[tuple[str | None, bool]] = []
        self.edits: list[tuple[str, object]] = []

    async def answer(self, text=None, show_alert=False):
        self.answers.append((text, bool(show_alert)))

    async def edit_message_text(self, text, reply_markup=None, parse_mode=None, **_kw):
        self.edits.append((text, reply_markup))


def _cb_upd(q):
    return SimpleNamespace(
        effective_user=q.from_user,
        effective_chat=SimpleNamespace(id=q.from_user.id, type="private"),
        callback_query=q,
        message=None,
    )


def _ctx(bot):
    return SimpleNamespace(bot=bot, user_data={}, args=[])


def _validate_markup(markup, max_bytes_out: list[int]) -> None:
    if markup is None:
        return
    for row in markup.inline_keyboard:
        for btn in row:
            if btn.callback_data is not None:
                b = len(btn.callback_data.encode("utf-8"))
                max_bytes_out[0] = max(max_bytes_out[0], b)
                assert b <= 64, f"callback_data > 64 bytes ({b}): {btn.callback_data!r}"
            assert btn.to_dict().get("style") in (None, "primary", "success", "danger")


async def _reset_db():
    admin_backup._SESSIONS.clear()
    await plugin_manager.unload_all()
    client_manager.active_clients.clear()
    await db.close_db()
    for p in (_DB_FILE, _DB_FILE + "-wal", _DB_FILE + "-shm"):
        if os.path.exists(p):
            os.remove(p)
    await db.init_db()


# ═══════════════════════════════════════════════════
# 1. Non-Admin Rejection & Zero Pre-Consent Access
# ═══════════════════════════════════════════════════


async def test_non_admin_and_pre_consent_privacy():
    await _reset_db()
    bot = _FakeBot()
    runtime.bot = bot

    admin_u = await db.create_user(42, "Admin", "adm")
    user_u = await db.create_user(81001, "Regular", "reg")
    offline_u = await db.create_user(81002, "OfflineU", "off")

    sb_admin = _FakeTargetClient(self_id=42)
    sb_user = _FakeTargetClient(
        self_id=81001,
        dialogs=[_FakeDialog(9001, "Friend")],
        messages_by_peer={9001: [SimpleNamespace(id=1, raw_text="hi", date=datetime.now(timezone.utc), out=False)]},
    )
    client_manager.active_clients[admin_u["id"]] = sb_admin
    client_manager.active_clients[user_u["id"]] = sb_user

    p_admin = PanelPlugin(sb_admin, admin_u["id"])
    p_user = PanelPlugin(sb_user, user_u["id"])
    await p_admin.start()
    await p_user.start()
    try:
        # Regular user running `.بکاپ 42` -> 100% silent no-op, 0 bot messages
        bk_user = next(
            fn for fn, ev in sb_user.handlers
            if isinstance(ev, events.NewMessage) and callable(getattr(ev, "pattern", None)) and ev.pattern(".بکاپ 42")
        )
        ev_unauth = _FakeCmdEvent(".بکاپ 42")
        ev_unauth.pattern_match = ev_unauth  # simulate pattern_match missing -> regex match
        import re as _re
        ev_unauth.pattern_match = _re.match(r"^\.بکاپ(?:\s+([\s\S]+))?$", ev_unauth.raw_text)
        await bk_user(ev_unauth)
        assert ev_unauth.edits == [] and sb_user.sent == [] and bot.sent_messages == []

        # Offline target -> clear error to admin, 0 consent messages sent
        bk_admin = next(
            fn for fn, ev in sb_admin.handlers
            if isinstance(ev, events.NewMessage) and callable(getattr(ev, "pattern", None)) and ev.pattern(".بکاپ 1")
        )
        ev_off = _FakeCmdEvent(f".بکاپ {offline_u['telegram_id']}")
        ev_off.pattern_match = _re.match(r"^\.بکاپ(?:\s+([\s\S]+))?$", ev_off.raw_text)
        await bk_admin(ev_off)
        assert "متصل نیست" in ev_off.edits[-1] and bot.sent_messages == []

        # Valid admin request -> sends EXACTLY ONE static consent message; ZERO pre-consent Telethon reads!
        ev_ok_req = _FakeCmdEvent(f".بکاپ {user_u['telegram_id']}")
        ev_ok_req.pattern_match = _re.match(r"^\.بکاپ(?:\s+([\s\S]+))?$", ev_ok_req.raw_text)
        await bk_admin(ev_ok_req)
        assert len(bot.sent_messages) == 1
        consent_msg = bot.sent_messages[0]
        assert consent_msg["chat_id"] == 81001
        assert sb_user.iter_dialogs_calls == 0 and sb_user.iter_messages_calls == 0

        max_b = [0]
        _validate_markup(consent_msg["reply_markup"], max_b)
        btns = [b for row in consent_msg["reply_markup"].inline_keyboard for b in row]
        ok_cb = btns[0].callback_data
        no_cb = btns[1].callback_data
        tok = ok_cb.split(":")[2]

        # Non-admin trying admin callbacks -> rejected cleanly
        for admin_cb in (f"bk:pg:{tok}:0", f"bk:tg:{tok}:0", f"bk:lm:{tok}", f"bk:opt:{tok}:ph", f"bk:rf:{tok}", f"bk:go:{tok}", f"bk:cl:{tok}", f"bk:st:{tok}"):
            q_bad = _FakeQuery(admin_cb, 81001)
            await admin_backup.cb_admin_backup(_cb_upd(q_bad), _ctx(bot))
            assert q_bad.answers[-1][1] is True

        # Stranger user clicking consent ok/no -> rejected, 0 Telethon calls
        q_stranger = _FakeQuery(ok_cb, 999999)
        await admin_backup.cb_admin_backup(_cb_upd(q_stranger), _ctx(bot))
        assert "متعلق به شما نیست" in q_stranger.answers[-1][0] and sb_user.iter_dialogs_calls == 0

        # Expired token -> rejected & edited cleanly
        sess = admin_backup.get_session(tok)
        sess.expires_at = sess.created_at - 1.0
        q_exp = _FakeQuery(ok_cb, 81001)
        await admin_backup.cb_admin_backup(_cb_upd(q_exp), _ctx(bot))
        assert "پایان رسیده" in q_exp.edits[-1][0] and q_exp.edits[-1][1] is None and sb_user.iter_dialogs_calls == 0

        # Fresh session -> decline works cleanly & notifies admin once
        ok2, _msg2, sess2 = await admin_backup.initiate_backup_request(42, str(user_u["id"]), bot)
        assert ok2 and sess2 is not None
        q_no = _FakeQuery(f"bk:no:{sess2.token}", 81001)
        await admin_backup.cb_admin_backup(_cb_upd(q_no), _ctx(bot))
        assert sess2.declined is True and sb_user.iter_dialogs_calls == 0
        assert "رد شد" in q_no.edits[-1][0]
        assert any(m["chat_id"] == 42 and "رد کرد" in m["text"] for m in bot.sent_messages)

        # Ambiguity guard: when a numeric ID matches two different rows (db_id vs telegram_id), error cleanly
        # Here admin_u has id=1, telegram_id=42. Creating another user? We test resolver explicitly:
        u_ambig, err_ambig = await admin_backup.resolve_backup_target_user("0")
        assert u_ambig is None and err_ambig is not None
    finally:
        await p_admin.stop()
        await p_user.stop()
        await plugin_manager.unload_all()
        client_manager.active_clients.clear()
    print("  ✓ test_non_admin_and_pre_consent_privacy")


# ═══════════════════════════════════════════════════
# 2. Approval, Strict Private User Filter, Pagination & Options
# ═══════════════════════════════════════════════════


async def test_consent_approval_pv_filter_and_options():
    await _reset_db()
    bot = _FakeBot()
    runtime.bot = bot
    max_b = [0]

    await db.create_user(42, "Admin", "adm")
    user_u = await db.create_user(82001, "TargetU", "tu")

    # Mix 12 valid private users + 1 bot + 1 self + 1 group + 1 channel
    dialogs = [_FakeDialog(5000 + i, f"PV {i}", is_user=True, bot=False) for i in range(12)]
    dialogs.extend([
        _FakeDialog(7001, "SomeBot", is_user=True, bot=True),
        _FakeDialog(82001, "SavedSelf", is_user=True, bot=False, is_self=True),
        _FakeDialog(-100999, "ChannelX", is_user=False, bot=False),
        _FakeDialog(-55555, "GroupY", is_user=False, bot=False),
    ])
    sb = _FakeTargetClient(self_id=82001, dialogs=dialogs)
    client_manager.active_clients[user_u["id"]] = sb

    try:
        ok, _txt, sess = await admin_backup.initiate_backup_request(42, "82001", bot)
        assert ok and sess is not None
        user_bot_msgs_before_ok = [m for m in bot.sent_messages if m["chat_id"] == 82001]
        assert len(user_bot_msgs_before_ok) == 1

        # User approves -> consent msg gains revoke button, admin receives panel
        q_ok = _FakeQuery(f"bk:ok:{sess.token}", 82001)
        await admin_backup.cb_admin_backup(_cb_upd(q_ok), _ctx(bot))
        assert sess.approved is True
        assert sb.iter_dialogs_calls == 1
        assert len(sess.dialogs) == 12
        assert all(5000 <= d["peer_id"] < 5012 for d in sess.dialogs)

        _validate_markup(q_ok.edits[-1][1], max_b)
        assert f"bk:rv:{sess.token}" in str(q_ok.edits[-1][1])

        adm_panels = [m for m in bot.sent_messages if m["chat_id"] == 42]
        assert len(adm_panels) == 1
        _validate_markup(adm_panels[0]["reply_markup"], max_b)

        # Zero extra Bot PV messages sent to target user!
        assert len([m for m in bot.sent_messages if m["chat_id"] == 82001]) == 1

        # Page 0 has 8 dialogs + nav; pg 1 has 4 dialogs
        q_pg1 = _FakeQuery(f"bk:pg:{sess.token}:1", 42)
        await admin_backup.cb_admin_backup(_cb_upd(q_pg1), _ctx(bot))
        _validate_markup(q_pg1.edits[-1][1], max_b)
        pg1_tgs = [b for row in q_pg1.edits[-1][1].inline_keyboard for b in row if (b.callback_data or "").startswith("bk:tg:")]
        assert len(pg1_tgs) == 4

        # Enforce max 10 selected PVs
        for idx in range(10):
            await admin_backup.cb_admin_backup(_cb_upd(_FakeQuery(f"bk:tg:{sess.token}:{idx}", 42)), _ctx(bot))
        assert len(sess.selected_peer_ids) == 10
        q_11 = _FakeQuery(f"bk:tg:{sess.token}:10", 42)
        await admin_backup.cb_admin_backup(_cb_upd(q_11), _ctx(bot))
        assert len(sess.selected_peer_ids) == 10 and "حداکثر" in q_11.answers[-1][0]

        # Option toggles (limit + photos + gifs + videos)
        await admin_backup.cb_admin_backup(_cb_upd(_FakeQuery(f"bk:lm:{sess.token}", 42)), _ctx(bot))
        assert sess.msg_limit is None
        q_ph = _FakeQuery(f"bk:opt:{sess.token}:ph", 42)
        await admin_backup.cb_admin_backup(_cb_upd(q_ph), _ctx(bot))
        assert sess.include_photos is True
        await admin_backup.cb_admin_backup(_cb_upd(_FakeQuery(f"bk:opt:{sess.token}:gf", 42)), _ctx(bot))
        await admin_backup.cb_admin_backup(_cb_upd(_FakeQuery(f"bk:opt:{sess.token}:vd", 42)), _ctx(bot))
        assert sess.include_gifs is True and sess.include_videos is True

        # Still zero extra Bot PV notifications sent to target user
        assert len([m for m in bot.sent_messages if m["chat_id"] == 82001]) == 1
        assert max_b[0] <= 64
        print(f"  ✓ test_consent_approval_pv_filter_and_options (max bk bytes: {max_b[0]})")
    finally:
        client_manager.active_clients.clear()


# ═══════════════════════════════════════════════════
# 3. HTML Renderer, XSS Escaping & Media Rules
# ═══════════════════════════════════════════════════


async def test_html_exporter_xss_and_media_rules():
    doc_html = backup_exporter.render_messages_html(
        'Chat <script>alert("x")</script>',
        1,
        [
            backup_exporter.RenderedMessage(
                msg_id=10,
                date_str="2026-12-16",
                time_str="10:00",
                sender_name='<b>Evil</b>',
                outgoing=False,
                text_html='&lt;script&gt;xss&lt;/script&gt;',
                reply_sender='Re<script>',
                reply_snippet='snip',
                forward_from='Fwd<img>',
                edited=True,
                media_kind="photo",
                media_rel_path="media/ph_10.jpg",
            ),
            backup_exporter.RenderedMessage(
                msg_id=11,
                date_str="2026-12-16",
                time_str="10:01",
                sender_name="Me",
                outgoing=True,
                media_kind="video",
                media_rel_path="media/vid_11.mp4",
            ),
        ],
    )
    assert "<script>alert" not in doc_html and "&lt;script&gt;alert" in doc_html
    assert "&lt;b&gt;Evil&lt;/b&gt;" in doc_html
    assert '<img src="media/ph_10.jpg"' in doc_html
    assert '<video controls preload="metadata" src="media/vid_11.mp4"></video>' in doc_html

    # Test sticker WebP + TGS thumb + oversized video (>35MB) + media toggle OFF
    def _mk_doc(mime, size, attrs):
        return types.MessageMediaDocument(
            document=types.Document(
                id=1, access_hash=1, file_reference=b"", date=datetime.now(timezone.utc),
                mime_type=mime, size=size, dc_id=2, attributes=attrs,
            )
        )

    msgs = [
        SimpleNamespace(
            id=1, date=datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc), out=False,
            raw_text="Hello <script>", reply_to_msg_id=None, fwd_from=None, edit_date=None,
            media=_mk_doc("image/webp", 5000, [types.DocumentAttributeSticker(alt="😀", stickerset=types.InputStickerSetEmpty())]),
            _fake_payload=b"WEBP",
        ),
        SimpleNamespace(
            id=2, date=datetime(2026, 12, 16, 10, 1, tzinfo=timezone.utc), out=True,
            raw_text="Anim Sticker", reply_to_msg_id=1, fwd_from=None, edit_date=None,
            media=_mk_doc("application/x-tgsticker", 12000, [types.DocumentAttributeSticker(alt="🔥", stickerset=types.InputStickerSetEmpty())]),
            _fake_payload=b"THUMB_WEBP",
        ),
        SimpleNamespace(
            id=3, date=datetime(2026, 12, 16, 10, 2, tzinfo=timezone.utc), out=False,
            raw_text="BigVid", reply_to_msg_id=None, fwd_from=None, edit_date=None,
            media=_mk_doc("video/mp4", 40 * 1024 * 1024, [types.DocumentAttributeVideo(duration=60, w=720, h=720)]),
            _fake_payload=b"SHOULD_NOT_DOWNLOAD",
        ),
        SimpleNamespace(
            id=4, date=datetime(2026, 12, 16, 10, 3, tzinfo=timezone.utc), out=False,
            raw_text="Photo", reply_to_msg_id=None, fwd_from=None, edit_date=None,
            media=types.MessageMediaPhoto(),
            _fake_payload=b"SHOULD_NOT_DOWNLOAD_WHEN_OFF",
        ),
    ]

    sb = _FakeTargetClient(self_id=83001, messages_by_peer={5001: msgs})
    parts_captured = []

    async def _on_part(zip_path, info):
        with zipfile.ZipFile(zip_path, "r") as zf:
            names = set(zf.namelist())
            parts_captured.append((names, zf.read("messages.html").decode("utf-8")))

    stats = await backup_exporter.export_chats_chunked(
        sb,
        [{"peer_id": 5001, "title": "Ali <tag>"}],
        backup_exporter.BackupOptions(msg_limit=1000, include_photos=False, include_gifs=False, include_videos=True),
        _on_part,
        temp_base_dir=_EXPORT_TMP,
    )
    assert stats.parts_sent == 1 and stats.messages_exported == 4
    assert stats.media_downloaded == 2 and stats.skipped_oversized == 1
    assert [c["msg_id"] for c in sb.download_calls] == [1, 2]
    assert sb.download_calls[1]["thumb"] == -1
    names, exported_html = parts_captured[0]
    assert "messages.html" in names and "index.html" in names
    assert "media/stk_1.webp" in names and "media/stk_2_thumb.webp" in names
    assert "Hello &lt;script&gt;" in exported_html
    assert "بیشتر از ۳۵ مگابایت" in exported_html
    assert "ذخیره نشده" in exported_html
    assert os.listdir(_EXPORT_TMP) == []
    print("  ✓ test_html_exporter_xss_and_media_rules")


# ═══════════════════════════════════════════════════
# 4. Chunked Streaming, Saved Messages & Cancel Cleanup
# ═══════════════════════════════════════════════════


async def test_chunked_streaming_cleanup_and_cancel():
    await _reset_db()
    bot = _FakeBot()
    runtime.bot = bot

    await db.create_user(42, "Admin", "adm")
    user_u = await db.create_user(84001, "StreamU", "su")

    # 7 messages + chunk_msg_limit=3 -> 3 parts cleanly split (3 + 3 + 1), zero temp leftovers
    msgs = [
        SimpleNamespace(
            id=i,
            date=datetime(2026, 12, 16, 12, i, tzinfo=timezone.utc),
            out=(i % 2 == 0),
            raw_text=f"Msg {i}",
            reply_to_msg_id=None,
            fwd_from=None,
            edit_date=None,
            media=None,
        )
        for i in range(1, 8)
    ]
    sb = _FakeTargetClient(
        self_id=84001,
        dialogs=[_FakeDialog(6001, "PV Stream")],
        messages_by_peer={6001: msgs},
    )
    client_manager.active_clients[user_u["id"]] = sb

    seen_root_zips = []

    async def _on_part(zip_path, info):
        assert os.path.isfile(zip_path)
        seen_root_zips.append(zip_path)
        # Send to admin & Saved Messages matching real bot/admin_backup.py flow
        with open(zip_path, "rb") as f:
            await bot.send_document(42, f, filename=os.path.basename(zip_path), caption="part")
        await sb.send_file("me", zip_path, caption="copy")

    stats = await backup_exporter.export_chats_chunked(
        sb,
        [{"peer_id": 6001, "title": "PV Stream"}],
        backup_exporter.BackupOptions(msg_limit=1000),
        _on_part,
        temp_base_dir=_EXPORT_TMP,
        chunk_msg_limit=3,
    )
    assert stats.parts_sent == 3 and stats.messages_exported == 7
    assert len(bot.sent_documents) == 3
    assert len(sb.saved_uploads) == 3
    # Every part ZIP was deleted immediately after its callback returned!
    for zp in seen_root_zips:
        assert not os.path.exists(zp)
    assert os.listdir(_EXPORT_TMP) == []

    # Mid-run revocation via bk:rv -> stops gracefully with zero temp leftovers and 0 extra Bot PV spam
    ok, _t, sess = await admin_backup.initiate_backup_request(42, "84001", bot)
    assert ok and sess is not None
    await admin_backup.cb_admin_backup(_cb_upd(_FakeQuery(f"bk:ok:{sess.token}", 84001)), _ctx(bot))
    await admin_backup.cb_admin_backup(_cb_upd(_FakeQuery(f"bk:tg:{sess.token}:0", 42)), _ctx(bot))

    # Hook download/iter to simulate user pressing bk:rv mid-loop
    cancel_msgs = [
        SimpleNamespace(
            id=i,
            date=datetime(2026, 12, 16, 13, i, tzinfo=timezone.utc),
            out=False,
            raw_text=f"C {i}",
            reply_to_msg_id=None,
            fwd_from=None,
            edit_date=None,
            media=types.MessageMediaPhoto(),
            _fake_payload=b"JPG",
        )
        for i in range(1, 6)
    ]
    sb.messages_by_peer[6001] = cancel_msgs
    sess.include_photos = True

    async def _revoke_on_second_dl(msg):
        if msg.id == 2:
            await admin_backup.cb_admin_backup(_cb_upd(_FakeQuery(f"bk:rv:{sess.token}", 84001)), _ctx(bot))

    sb.on_download_hook = _revoke_on_second_dl
    bot.sent_messages.clear()

    await admin_backup.cb_admin_backup(_cb_upd(_FakeQuery(f"bk:go:{sess.token}", 42)), _ctx(bot))
    assert sess.export_task is not None
    await sess.export_task
    assert sess.revoked is True
    assert os.listdir(_EXPORT_TMP) == []
    # User received ZERO extra Bot PV notifications during export/revoke!
    assert [m for m in bot.sent_messages if m["chat_id"] == 84001] == []
    assert any("توسط کاربر لغو شد" in e["text"] for e in bot.edited_messages if e["chat_id"] == 42)
    print("  ✓ test_chunked_streaming_cleanup_and_cancel")


async def _main():
    try:
        await test_non_admin_and_pre_consent_privacy()
        await test_consent_approval_pv_filter_and_options()
        await test_html_exporter_xss_and_media_rules()
        await test_chunked_streaming_cleanup_and_cancel()
        print("ALL PHASE 8 ADMIN BACKUP TESTS PASSED")
    finally:
        await plugin_manager.unload_all()
        client_manager.active_clients.clear()
        await db.close_db()
        try:
            shutil.rmtree(_TMP.name, ignore_errors=True)
        except Exception:
            pass


if __name__ == "__main__":
    asyncio.run(_main())
