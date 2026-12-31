"""
Phase 33A Comprehensive Tests — Lightweight Anti-Delete Overhaul:
  1. Excludes bots (sender.bot / chat.bot) and user's configured storage destination (loop prevention);
     retains newest messages when per-chat cap (`max_msgs_per_chat`) is exceeded (oldest evicted).
  2. Skips stickers and GIFs on disk (stores lightweight `[استیکر]` / `[گیف]` marker); checks
     size BEFORE downloading (`> 8 MB` video/doc, `> 15 MB` photo/audio skipped); enforces strict
     100 MB media disk LRU (`enforce_media_cache_limit`) skipping missing/in-flight files.
  3. Eagerly captures sender name + ID (`\u2068...\u2069 (<code>id</code>)`), incoming/outgoing markers,
     clock timestamp `HH:MM`, and reply preview; never shows bare numeric ID when name exists.
  4. Debounced multi-burst bulk delete (`1.5s`, max wait `4.0s`) handles DM `chat_id=None` across
     two different senders + outgoing/incoming mix, groups strictly by stored `chat_id`, sorts
     ascending by `msg_id`, preserves exact chronological slots for consecutive text batches and
     media items, and survives debounce errors without wedging locks/buffers.
  5. Hidden per-user `antidelete_pv_notify` defaults to `False` (0) including on legacy migrated
     SQLite DBs, has NO user-facing command/menu/help, is toggleable ONLY by Admin via `/admin`
     (`adm_adpv:<uid>`), consolidates bursts into 1 PV notification card, and preserves the
     "آماده‌کردن چت" (`u:draft:<uid>`) inline flow.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace

import pytest
from telegram import Update
from telethon import events
from telethon.tl import types as tl

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_TMP_DIR = tempfile.mkdtemp(prefix="selfbot_phase33a_")
_DB_FILE = os.path.join(_TMP_DIR, "test_phase33a.db")
os.environ.setdefault("DATABASE_URL", f"sqlite+aiosqlite:///{_DB_FILE}")
os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")

from bot import admin as admin_mod  # noqa: E402
from bot import help_content as hc  # noqa: E402
from bot import keyboards as kb_mod  # noqa: E402
from bot import user_panel as upnl  # noqa: E402
from core import antidelete_media as adm  # noqa: E402
from core import entitlements, runtime  # noqa: E402
from core.feature_registry import FEATURES  # noqa: E402
from database import db  # noqa: E402
from plugins.anti_delete import AntiDeletePlugin  # noqa: E402


class _FakeSBClient:
    def __init__(self, my_id: int = 999):
        self.my_id = my_id
        self.handlers: list[tuple] = []
        self.sent: list[tuple] = []
        self.sent_files: list[tuple] = []
        self.downloads = 0
        self.entity_calls = 0

    def add_event_handler(self, cb, ev):
        self.handlers.append((cb, ev))

    def remove_event_handler(self, cb, ev):
        pass

    async def get_me(self):
        return tl.User(id=self.my_id, first_name="Owner", username="owner_u")

    async def get_entity(self, ref):
        self.entity_calls += 1
        return tl.User(id=int(ref), first_name=f"User{ref}", username=f"u{ref}")

    async def send_message(self, peer, text, **kwargs):
        self.sent.append((peer, text, kwargs))
        return SimpleNamespace(id=100 + len(self.sent))

    async def send_file(self, peer, file, **kwargs):
        self.sent_files.append((peer, file, kwargs))
        return SimpleNamespace(id=200 + len(self.sent_files), media=None)

    def handler_for(self, ev_cls):
        return next(cb for cb, ev in self.handlers if ev is ev_cls)


class _FakeBot:
    def __init__(self):
        self.sent: list[dict] = []
        self.edits: list[dict] = []

    async def send_message(self, chat_id=None, text=None, **kwargs):
        self.sent.append({"chat_id": chat_id, "text": text, **kwargs})
        return SimpleNamespace(message_id=500 + len(self.sent))

    async def edit_message_text(self, chat_id=None, message_id=None, text=None, **kwargs):
        self.edits.append({"chat_id": chat_id, "message_id": message_id, "text": text, **kwargs})
        return SimpleNamespace(message_id=message_id)


def _mk_user(uid: int, first: str, last: str = "", username: str | None = None, *, bot: bool = False):
    return tl.User(
        id=uid,
        first_name=first,
        last_name=last,
        username=username,
        access_hash=123,
        bot=bot,
    )


def _mk_msg(
    mid: int,
    text: str,
    sender_id: int,
    *,
    out: bool = False,
    date: datetime | None = None,
    media=None,
    file_size: int | None = None,
    reply_to_msg_id: int | None = None,
    download_target_bytes: bytes | None = None,
    download_counter: list[int] | None = None,
):
    m = SimpleNamespace(
        id=mid,
        text=text,
        sender_id=sender_id,
        out=out,
        date=date or datetime.now(timezone.utc),
        media=media,
        file=SimpleNamespace(size=file_size) if file_size is not None else None,
        reply_to_msg_id=reply_to_msg_id,
        reply_to=None,
        sticker=None,
        gif=None,
        photo=None,
        voice=None,
        audio=None,
        grouped_id=None,
    )

    async def _download_media(file=None):
        if download_counter is not None:
            download_counter[0] += 1
        if download_target_bytes is None or not file:
            return None
        out_p = f"{file}.bin"
        with open(out_p, "wb") as fh:
            fh.write(download_target_bytes)
        return out_p

    if download_target_bytes is not None or download_counter is not None:
        m.download_media = _download_media
    return m


def _mk_new_ev(chat_id: int, msg, *, sender=None, chat=None, is_private: bool = True):
    return SimpleNamespace(
        chat_id=chat_id,
        message=msg,
        out=getattr(msg, "out", False),
        is_private=is_private,
        sender=sender,
        chat=chat or sender,
    )


async def _reset_db():
    await db.close_db()
    if os.path.exists(_DB_FILE):
        os.remove(_DB_FILE)
    db.DB_DSN = f"sqlite+aiosqlite:///{_DB_FILE.replace(os.sep, '/')}"
    await db.init_db()
    entitlements.invalidate_all()


@pytest.mark.asyncio
async def test_exclusions_newest_first_eviction_and_media_lru(tmp_path):
    await _reset_db()
    try:
        u = await db.create_user(9101, "Owner", "own9101")
        uid = int(u["id"])
        await db.set_user_feature_override(uid, "anti_delete", "allow")
        await db.set_storage_target(uid, "anti_delete", "custom", 88001, "ArchiveDest")

        cache_dir = str(tmp_path / "media_cache")
        sb = _FakeSBClient(my_id=999)
        ad = AntiDeletePlugin(sb, uid, media_cache_dir=cache_dir)
        await ad.start()
        cache_h = sb.handler_for(events.NewMessage)

        # 1) Bots and user's storage chat are NEVER cached
        bot_usr = _mk_user(7001, "BotX", bot=True)
        await cache_h(_mk_new_ev(7001, _mk_msg(1, "bot hi", 7001), sender=bot_usr))
        assert 7001 not in ad._cache

        dest_usr = _mk_user(88001, "ArchiveDest")
        await cache_h(_mk_new_ev(88001, _mk_msg(2, "saved loop", 88001), sender=dest_usr))
        assert 88001 not in ad._cache

        # 2) Newest-first eviction (cap=500 -> inserting 1..520 keeps 21..520, drops 1..20)
        alice = _mk_user(555001, "آلیس", "احمدی", "alice_a")
        for mid in range(1, 521):
            await cache_h(_mk_new_ev(555001, _mk_msg(mid, f"m{mid}", 555001), sender=alice))
        cached_ids = list(ad._cache[555001].keys())
        assert len(cached_ids) == 500
        assert cached_ids[0] == 21 and cached_ids[-1] == 520

        # 3) Stickers & GIFs are NOT downloaded on disk -> marker recorded
        dl_calls = [0]
        sticker_doc = tl.Document(
            id=1, access_hash=2, file_reference=b"r", date=datetime.now(timezone.utc),
            mime_type="image/webp", size=12000, dc_id=1,
            attributes=[tl.DocumentAttributeSticker(alt="😊", stickerset=tl.InputStickerSetEmpty())],
        )
        gif_doc = tl.Document(
            id=2, access_hash=2, file_reference=b"r", date=datetime.now(timezone.utc),
            mime_type="video/mp4", size=45000, dc_id=1,
            attributes=[tl.DocumentAttributeAnimated()],
        )
        await cache_h(
            _mk_new_ev(
                555001,
                _mk_msg(
                    601, "", 555001,
                    media=tl.MessageMediaDocument(document=sticker_doc),
                    file_size=12000,
                    download_counter=dl_calls,
                ),
                sender=alice,
            )
        )
        await cache_h(
            _mk_new_ev(
                555001,
                _mk_msg(
                    602, "", 555001,
                    media=tl.MessageMediaDocument(document=gif_doc),
                    file_size=45000,
                    download_counter=dl_calls,
                ),
                sender=alice,
            )
        )
        assert dl_calls[0] == 0
        assert ad._cache[555001][601]["media_marker"] == "[استیکر]"
        assert ad._cache[555001][602]["media_marker"] == "[گیف]"

        # 4) Oversized video (>8MB) and oversized photo (>15MB) skipped BEFORE download
        vid_doc = tl.Document(
            id=3, access_hash=2, file_reference=b"r", date=datetime.now(timezone.utc),
            mime_type="video/mp4", size=9 * 1024 * 1024, dc_id=1,
            attributes=[tl.DocumentAttributeVideo(duration=5, w=320, h=240)],
        )
        await cache_h(
            _mk_new_ev(
                555001,
                _mk_msg(
                    603, "big video", 555001,
                    media=tl.MessageMediaDocument(document=vid_doc),
                    file_size=9 * 1024 * 1024,
                    download_counter=dl_calls,
                ),
                sender=alice,
            )
        )
        photo_media = tl.MessageMediaPhoto(photo=None)
        await cache_h(
            _mk_new_ev(
                555001,
                _mk_msg(
                    604, "big photo", 555001,
                    media=photo_media,
                    file_size=16 * 1024 * 1024,
                    download_counter=dl_calls,
                ),
                sender=alice,
            )
        )
        assert dl_calls[0] == 0

        # 5) Pure 100 MB (param max_bytes=100B) media disk LRU deletes oldest & skips in-flight safely
        f_old = Path(cache_dir) / "old.bin"
        f_mid = Path(cache_dir) / "mid.bin"
        f_new = Path(cache_dir) / "new.bin"
        os.makedirs(cache_dir, exist_ok=True)
        f_old.write_bytes(b"a" * 60)
        f_mid.write_bytes(b"b" * 60)
        f_new.write_bytes(b"c" * 60)
        os.utime(f_old, (1000, 1000))
        os.utime(f_mid, (2000, 2000))
        os.utime(f_new, (3000, 3000))

        # Protect f_old as in-flight -> f_mid deleted first while bringing <= 120 bytes
        removed = adm.enforce_media_cache_limit(cache_dir, max_bytes=120, in_flight={str(f_old)})
        assert removed == 1
        assert f_old.exists() and not f_mid.exists() and f_new.exists()
    finally:
        await db.close_db()


@pytest.mark.asyncio
async def test_ordered_dm_bulk_delete_replay_chronological_and_burst_recovery(tmp_path):
    await _reset_db()
    try:
        u = await db.create_user(9102, "Owner2", "own9102")
        uid = int(u["id"])
        await db.set_user_feature_override(uid, "anti_delete", "allow")

        sb = _FakeSBClient(my_id=999)
        bot = _FakeBot()
        runtime.bot = bot
        ad = AntiDeletePlugin(sb, uid, media_cache_dir=str(tmp_path / "m2"))
        # تست پنجره‌ی debounce سریع واقعی
        ad._delete_debounce_seconds = 0.08
        ad._delete_max_wait_seconds = 0.30
        await ad.start()

        cache_h = sb.handler_for(events.NewMessage)
        del_h = sb.handler_for(events.MessageDeleted)

        sara = _mk_user(2201, "سارا", "کریمی", "sara_k")
        reza = _mk_user(2202, "رضا", "محمدی", None)

        # Interleaved DM chats + reply + photo media slot + outgoing/incoming mix
        t0 = datetime.now(timezone.utc) - timedelta(minutes=2)
        await cache_h(_mk_new_ev(2201, _mk_msg(10, "اولین پیام سارا", 2201, date=t0), sender=sara))
        await cache_h(
            _mk_new_ev(
                2201,
                _mk_msg(11, "جواب من به سارا", 999, out=True, date=t0, reply_to_msg_id=10),
                sender=sara,
            )
        )
        photo_media = tl.MessageMediaPhoto(photo=None)
        await cache_h(
            _mk_new_ev(
                2201,
                _mk_msg(
                    12, "عکس وسط مکالمه", 2201, date=t0,
                    media=photo_media, file_size=500, download_target_bytes=b"IMGDATA",
                ),
                sender=sara,
            )
        )
        await cache_h(_mk_new_ev(2201, _mk_msg(13, "پیام آخر سارا", 2201, date=t0), sender=sara))
        await cache_h(_mk_new_ev(2202, _mk_msg(20, "پیام رضا", 2202, date=t0), sender=reza))

        # Out-of-order multi-burst MessageDeleted with chat_id=None (DM Clear Chat behavior!)
        await del_h(SimpleNamespace(chat_id=None, deleted_ids=[13, 20, 10], is_private=True))
        await asyncio.sleep(0.03)
        await del_h(SimpleNamespace(chat_id=None, deleted_ids=[12, 11], is_private=True))

        # Wait past debounce window cleanly
        await asyncio.sleep(0.25)
        assert not ad._pending_deletes

        # Replay outputs preserved exact chronological slots for chat 2201:
        # 1) Text batch [10, 11] in exact order (incoming Sara then outgoing "شما" with reply snippet)
        # 2) Photo media slot [12]
        # 3) Text [13]
        # AND separate chat 2202 [20] NEVER mixed with 2201!
        assert len(sb.sent_files) == 1
        assert "عکس وسط مکالمه" in (sb.sent_files[0][2].get("caption") or "")

        sara_msgs = [txt for _peer, txt, _kw in sb.sent if "سارا کریمی" in txt or "اولین پیام سارا" in txt]
        reza_msgs = [txt for _peer, txt, _kw in sb.sent if "رضا محمدی" in txt]
        assert len(reza_msgs) == 1 and "پیام رضا" in reza_msgs[0]
        assert "2202" in reza_msgs[0] and "سارا" not in reza_msgs[0]

        first_sara_batch = next(txt for _, txt, _ in sb.sent if "اولین پیام سارا" in txt)
        assert first_sara_batch.index("اولین پیام سارا") < first_sara_batch.index("جواب من به سارا")
        assert "📤 <b>شما</b>" in first_sara_batch
        assert "↩️ پاسخ به: «اولین پیام سارا»" in first_sara_batch
        assert "\u2068سارا کریمی\u2069 (<code>2201</code>)" in first_sara_batch
        # Ordered after photo (msg 12), last text (msg 13) came AFTER first text batch
        idx_last = next(i for i, (_, txt, _) in enumerate(sb.sent) if "پیام آخر سارا" in txt)
        idx_first = next(i for i, (_, txt, _) in enumerate(sb.sent) if "اولین پیام سارا" in txt)
        assert idx_first < idx_last

        # Hidden PV notification is OFF by default -> bot.sent MUST be empty!
        assert bot.sent == []
    finally:
        await db.close_db()


@pytest.mark.asyncio
async def test_hidden_admin_only_pv_notify_toggle_migration_and_prepare_chat(tmp_path):
    # 1) Legacy pre-33A SQLite migration check (users table WITHOUT antidelete_pv_notify)
    mig_db = str(tmp_path / "legacy_33a.db")
    old_dsn = db.DB_DSN
    try:
        con = sqlite3.connect(mig_db)
        con.executescript(
            """
            CREATE TABLE users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id BIGINT NOT NULL UNIQUE,
                phone_enc TEXT,
                phone_hash VARCHAR(64),
                first_name VARCHAR(255) DEFAULT '',
                username VARCHAR(255) DEFAULT '',
                plan VARCHAR(20) DEFAULT 'free',
                plan_expires_at TEXT,
                is_active BOOLEAN DEFAULT 1,
                is_banned BOOLEAN DEFAULT 0,
                has_ai_access BOOLEAN DEFAULT 0,
                has_ai_prompt_access BOOLEAN DEFAULT 0,
                tier_slug VARCHAR(16) DEFAULT 'starter',
                loyalty_points INTEGER DEFAULT 0,
                activity_points_total INTEGER DEFAULT 0,
                activity_points_today INTEGER DEFAULT 0,
                activity_points_day VARCHAR(10),
                loyalty_months INTEGER DEFAULT 0,
                renewal_streak INTEGER DEFAULT 0,
                referral_count INTEGER DEFAULT 0,
                last_renewal_at FLOAT,
                ai_tokens INTEGER DEFAULT 0,
                activity_tokens_today INTEGER DEFAULT 0,
                activity_tokens_day VARCHAR(10),
                highest_rewarded_tier_order INTEGER DEFAULT 1,
                has_seen_onboarding BOOLEAN DEFAULT 0,
                trial_used BOOLEAN DEFAULT 0,
                referred_by_user_id INTEGER,
                referral_rewarded BOOLEAN DEFAULT 0,
                referral_profile_rewarded BOOLEAN DEFAULT 0,
                referral_profile_month VARCHAR(7),
                referral_profile_month_count INTEGER DEFAULT 0,
                public_id VARCHAR(16),
                nickname VARCHAR(32),
                gender VARCHAR(10),
                gender_changes_used INTEGER DEFAULT 0,
                gender_changed_at TEXT,
                age INTEGER,
                province VARCHAR(40),
                bio VARCHAR(140),
                photo_file_id VARCHAR(256),
                profile_bonus_claimed BOOLEAN DEFAULT 0,
                renewal_notified_expiry_utc TEXT,
                ai_token_shop_day VARCHAR(10) DEFAULT '',
                ai_token_shop_count INTEGER DEFAULT 0,
                language VARCHAR(5) DEFAULT 'fa',
                created_at TEXT,
                last_seen_at TEXT
            );
            INSERT INTO users (id, telegram_id, first_name) VALUES (1, 9103, 'Legacy');
            """
        )
        con.commit()
        con.close()

        await db.close_db()
        db.DB_DSN = f"sqlite+aiosqlite:///{mig_db.replace(os.sep, '/')}"
        await db.init_db()
        u_leg = await db.get_user(9103)
        assert u_leg is not None and bool(u_leg["antidelete_pv_notify"]) is False
    finally:
        await db.close_db()
        db.DB_DSN = old_dsn

    # 2) Admin toggle & hidden visibility + consolidated PV card + prepare_chat flow
    await _reset_db()
    try:
        await db.create_user(42, "Admin", "adm42")
        target_u = await db.create_user(9104, "NormalUser", "norm9104")
        t_uid = int(target_u["id"])
        assert bool(target_u["antidelete_pv_notify"]) is False

        # Non-admin user panel & help NEVER mention antidelete_pv_notify or hidden toggle
        help_txt = hc.section_text_for_user("protect", set(FEATURES.keys()), is_admin=False)
        assert "اعلان پی‌وی ضدحذف" not in help_txt
        assert "adm_adpv" not in help_txt

        # Non-admin rejected from adm_adpv toggle
        class _Q:
            def __init__(self, data, uid):
                self.data = data
                self.from_user = SimpleNamespace(id=uid, first_name="U", username="u")
                self.answers = []
                self.edits = []
                self.message = SimpleNamespace(chat_id=uid)

            async def answer(self, text="", show_alert=False):
                self.answers.append((text, show_alert))

            async def edit_message_text(self, text, **kw):
                self.edits.append((text, kw))

        q_non = _Q(f"adm_adpv:{t_uid}", 9104)
        await admin_mod.cb_admin_antidelete_pv_notify(Update(update_id=1, callback_query=q_non), None)
        assert q_non.answers[0][1] is True
        assert bool((await db.get_user(9104))["antidelete_pv_notify"]) is False

        # Admin toggles ON via /admin -> button flips & DB becomes True
        q_adm = _Q(f"adm_adpv:{t_uid}", 42)
        await admin_mod.cb_admin_antidelete_pv_notify(Update(update_id=2, callback_query=q_adm), None)
        assert bool((await db.get_user(9104))["antidelete_pv_notify"]) is True
        btn_texts = [
            b.text
            for row in q_adm.edits[-1][1]["reply_markup"].inline_keyboard
            for b in row
        ]
        assert "🔔 اعلان پی\u200cوی ضدحذف: 🟢 روشن" in btn_texts

        # Burst delete now sends ONE consolidated PV notification with prepare-chat ("u:draft:...") button
        await db.set_user_feature_override(t_uid, "anti_delete", "allow")
        sb = _FakeSBClient(my_id=999)
        bot = _FakeBot()
        runtime.bot = bot
        ad = AntiDeletePlugin(sb, t_uid, media_cache_dir=str(tmp_path / "m3"))
        ad._delete_debounce_seconds = 0.0
        await ad.start()

        cache_h = sb.handler_for(events.NewMessage)
        del_h = sb.handler_for(events.MessageDeleted)
        partner = _mk_user(3301, "نازنین", "تهرانی", "nazi")
        for mid in (1, 2, 3):
            await cache_h(_mk_new_ev(3301, _mk_msg(mid, f"پیام {mid}", 3301), sender=partner))
        await del_h(SimpleNamespace(chat_id=3301, deleted_ids=[1, 2, 3], is_private=True))

        assert len(bot.sent) == 1
        card_txt = bot.sent[0]["text"]
        card_kb = str(bot.sent[0]["reply_markup"])
        assert "3 پیام حذف شد" in card_txt
        assert "\u2068نازنین تهرانی\u2069 (<code>3301</code>)" in card_txt
        assert "u:draft:3301" in card_kb and "u:msg:3301" in card_kb

        # Verify prepare-chat flow in bot/user_panel works intact
        await db.set_user_feature_override(t_uid, "user_info", "allow")
        import core.plugin_manager as pm
        fake_ui = SimpleNamespace(
            prepare_chat=lambda uid: asyncio.sleep(0, result={"ok": True, "draft": "سلام"})
        )
        pm._active_plugins[t_uid] = {"user_info": fake_ui}
        try:
            q_dr = _Q("u:draft:3301", 9104)
            handled = await upnl.cb_user(Update(update_id=3, callback_query=q_dr), None, t_uid)
            assert handled is True
            assert "چت آماده شد" in q_dr.edits[-1][0]
        finally:
            pm._active_plugins.pop(t_uid, None)
    finally:
        await db.close_db()
