"""
Phase 10 Tests: Hardened Inline User Profile, Migration, 100-Coin Bonus,
Gender Lock + 30d/200-Coin Cooldown, Input Anti-Injection & Game Gender Badges.
"""

import asyncio
import html
import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.TemporaryDirectory()
_DB_FILE = os.path.join(_TMP.name, "test_phase10.db")

os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_FILE.replace(os.sep, '/')}"

import bot.handlers as handlers_mod  # noqa: E402
import bot.inline_games as inline_games  # noqa: E402
import bot.onboarding as ob  # noqa: E402
import bot.profile_editor as pe  # noqa: E402
import bot.subscription as sub_mod  # noqa: E402
from bot.inline_panel_kit import sanitize_display_name  # noqa: E402
from core import loyalty  # noqa: E402
from core.games_engine import (  # noqa: E402
    Connect4Game,
    MinesGame,
    PlayerInfo,
    RpsGame,
    SpyfallGame,
    TodGame,
)
from database import db  # noqa: E402


class _FakeBot:
    def __init__(self, photos_map=None):
        self.photos_map = photos_map or {}
        self.sent_messages: list[dict] = []
        self.sent_photos: list[dict] = []
        self.deleted: list[tuple[int, int]] = []
        self._mid = 900

    async def get_user_profile_photos(self, user_id: int, limit: int = 1):
        items = self.photos_map.get(int(user_id), [])
        return SimpleNamespace(total_count=len(items), photos=items[:limit])

    async def send_message(self, chat_id: int, text: str, reply_markup=None, parse_mode=None, **_kw):
        self._mid += 1
        self.sent_messages.append({
            "chat_id": chat_id,
            "message_id": self._mid,
            "text": text,
            "reply_markup": reply_markup,
            "parse_mode": parse_mode,
        })
        return SimpleNamespace(message_id=self._mid)

    async def send_photo(self, chat_id: int, photo: str, caption=None, reply_markup=None, **_kw):
        self._mid += 1
        self.sent_photos.append({
            "chat_id": chat_id,
            "message_id": self._mid,
            "photo": photo,
            "caption": caption,
            "reply_markup": reply_markup,
        })
        return SimpleNamespace(message_id=self._mid)

    async def delete_message(self, chat_id: int, message_id: int):
        self.deleted.append((chat_id, message_id))


class _FakeQuery:
    def __init__(self, data: str, tg_id: int, first_name: str = "کاربر", chat_type: str = "private"):
        self.data = data
        self.from_user = SimpleNamespace(id=tg_id, first_name=first_name, username="usr")
        self.message = SimpleNamespace(
            chat_id=tg_id,
            message_id=501,
            chat=SimpleNamespace(id=tg_id, type=chat_type),
        )
        self.answers: list[tuple[str | None, bool]] = []
        self.edits: list[tuple[str, object, str | None]] = []

    async def answer(self, text=None, show_alert=False):
        self.answers.append((text, bool(show_alert)))

    async def edit_message_text(self, text, reply_markup=None, parse_mode=None, **_kw):
        self.edits.append((text, reply_markup, parse_mode))


def _cb_list(markup) -> list[str]:
    if not markup:
        return []
    out: list[str] = []
    for row in getattr(markup, "inline_keyboard", []):
        for btn in row:
            if getattr(btn, "callback_data", None):
                out.append(btn.callback_data)
    return out


async def _reset_fresh_db():
    await db.close_db()
    if os.path.exists(_DB_FILE):
        os.remove(_DB_FILE)
    await db.init_db()


def test_pre10_migration_backfills_public_id_and_is_idempotent():
    async def run():
        await db.close_db()
        if os.path.exists(_DB_FILE):
            os.remove(_DB_FILE)

        # ساخت دیتابیس قدیمی بدون ستون‌های Phase 10
        conn = sqlite3.connect(_DB_FILE)
        conn.executescript(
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
                last_renewal_at REAL,
                ai_tokens INTEGER DEFAULT 0,
                activity_tokens_today INTEGER DEFAULT 0,
                activity_tokens_day VARCHAR(10),
                highest_rewarded_tier_order INTEGER DEFAULT 1,
                has_seen_onboarding BOOLEAN DEFAULT 0,
                trial_used BOOLEAN DEFAULT 0,
                referred_by_user_id INTEGER,
                referral_rewarded BOOLEAN DEFAULT 0,
                language VARCHAR(5) DEFAULT 'fa',
                created_at TEXT,
                last_seen_at TEXT
            );
            INSERT INTO users (telegram_id, username, first_name) VALUES
                (1001, 'u1', 'علی'),
                (1002, 'u2', 'سارا');
            """
        )
        conn.commit()
        conn.close()

        await db.init_db()
        await db.init_db()  # دومین اجرا باید بدون خطا و تکراری باشد

        u1 = await db.get_user(1001)
        u2 = await db.get_user(1002)
        assert u1 is not None and u2 is not None
        assert u1["public_id"] and u1["public_id"].startswith("U") and len(u1["public_id"]) == 7
        assert u2["public_id"] and u2["public_id"].startswith("U") and len(u2["public_id"]) == 7
        assert u1["public_id"] != u2["public_id"]
        assert u1["gender_changes_used"] == 0
        assert u1["profile_bonus_claimed"] is False

        # کاربر جدید بعد از مایگریشن هم باید public_id بگیرد
        u3 = await db.create_user(1003, username="u3", first_name="رضا")
        assert u3["public_id"] and u3["public_id"].startswith("U")
        by_pub = await db.get_user_by_public_id(u3["public_id"])
        assert by_pub is not None and by_pub["id"] == u3["id"]

    asyncio.run(run())


def test_security_input_validation_and_mass_assignment():
    async def run():
        await _reset_fresh_db()
        u = await db.create_user(2001, username="sec", first_name="https://t.me/spam")

        # Auto-seed نباید لینک را در nickname ذخیره کند
        seeded = await pe.ensure_seeded_nickname(SimpleNamespace(first_name="https://t.me/spam"), u)
        assert seeded["nickname"] is None

        u_ok = await db.create_user(2002, username="sec2", first_name="  نگین \u202e ")
        seeded2 = await pe.ensure_seeded_nickname(SimpleNamespace(first_name="  نگین \u202e "), u_ok)
        assert seeded2["nickname"] == "نگین"

        # انوایلد نیک‌نیم‌ها
        bad_nicks = [
            "",
            "   ",
            "\u200b\u200c\u202e",
            "t.me/mychannel",
            "https://evil.com",
            "من @myid هستم",
            "تماس 09123456789",
            "شماره ۰۹۱۲۳۴۵۶۷۸۹",
            "a",
            "خ" * 40,
        ]
        for bn in bad_nicks:
            val, err = pe.validate_nickname(bn)
            assert val is None and err, f"Expected reject for {bn!r}"

        # سرکوب خط جدید در نیک‌نیم (تبدیل ایمن به تک‌خط)
        nl_nick, nl_err = pe.validate_nickname("خط اول\nخط دوم")
        assert nl_err is None and nl_nick == "خط اول خط دوم" and "\n" not in nl_nick

        # جلوگیری از XSS و Format-String در رندر کارت پروفایل
        html_nick, err = pe.validate_nickname("<b>تست</b> {0.__class__}")
        assert err is None and html_nick == "<b>تست</b> {0.__class__}"
        await db.update_user_profile(u["id"], nickname=html_nick)
        u_fresh = await db.get_user_by_id(u["id"])
        txt, _ = pe.render_profile_editor_view(u_fresh)
        assert "&lt;b&gt;تست&lt;/b&gt;" in txt
        assert "{0.__class__}" in txt  # literal string, never evaluated

        # SQL injection باید به صورت متن خام ذخیره شود و به دیتابیس آسیب نزند
        sqli = "'; DROP TABLE users; --"
        v_sqli, err2 = pe.validate_bio(sqli)
        assert err2 is None and v_sqli == sqli
        await db.update_user_profile(u["id"], bio=v_sqli)
        u_after_sqli = await db.get_user_by_id(u["id"])
        assert u_after_sqli["bio"] == sqli

        # Mass assignment guard روی update_user_profile
        try:
            await db.update_user_profile(u["id"], loyalty_points=99999)
            raise AssertionError("Expected ValueError for disallowed field")
        except ValueError:
            pass

        # Entity guard
        fake_msg_entity = SimpleNamespace(
            entities=[SimpleNamespace(type="text_link")],
            caption_entities=[],
        )
        assert pe.has_forbidden_entities(fake_msg_entity) is True

        # Photo file_id sanitizer
        assert pe.validate_telegram_photo_file_id("AgACAgQAAxkBAAIB") == "AgACAgQAAxkBAAIB"
        assert pe.validate_telegram_photo_file_id("../../etc/passwd") is None
        assert pe.validate_telegram_photo_file_id("https://evil.com/x.jpg") is None
        assert pe.validate_telegram_photo_file_id("has space") is None

    asyncio.run(run())


def test_profile_completion_bonus_atomic_once_and_no_farming():
    async def run():
        await _reset_fresh_db()
        u = await db.create_user(3001, username="bonus", first_name="مهدی")
        bot = _FakeBot(photos_map={3001: [[SimpleNamespace(file_id="AgAC_TG_SMALL"), SimpleNamespace(file_id="AgAC_TG_LARGE")]]})
        ctx = SimpleNamespace(bot=bot, user_data={})

        # گام ۱: جنسیت (رایگان)
        q = _FakeQuery("pf:g:m", 3001)
        await pe.cb_profile_editor(SimpleNamespace(callback_query=q, effective_user=q.from_user), ctx)
        assert "🎁 <b>پاداش" not in (q.edits[-1][0] if q.edits else "")

        # بررسی محدودیت <=64 بایت برای تمام دکمه‌های age و province
        for b in range(4):
            _, kb_age = pe._age_grid_view(b)
            for cb in _cb_list(kb_age):
                assert len(cb.encode("utf-8")) <= 64
        for p in range(3):
            _, kb_prov = pe._province_page_view(p)
            for cb in _cb_list(kb_prov):
                assert len(cb.encode("utf-8")) <= 64

        # گام ۲: سن 24
        q_age = _FakeQuery("pf:as:24", 3001)
        await pe.cb_profile_editor(SimpleNamespace(callback_query=q_age, effective_user=q_age.from_user), ctx)

        # گام ۳: استان (شماره 7 = تهران)
        q_prov = _FakeQuery("pf:pv:7", 3001)
        await pe.cb_profile_editor(SimpleNamespace(callback_query=q_prov, effective_user=q_prov.from_user), ctx)

        # گام ۴: ایمپورت عکس تلگرام بدون ذخیره‌سازی دیسک -> هنوز بدون نام مستعار کامل نیست، یا با نام کامل می‌شود!
        await db.update_user_profile(u["id"], nickname="مهدی")
        q_phtg = _FakeQuery("pf:phtg", 3001)
        await pe.cb_profile_editor(SimpleNamespace(callback_query=q_phtg, effective_user=q_phtg.from_user), ctx)
        u_done = await db.get_user(3001)
        assert u_done["photo_file_id"] == "AgAC_TG_LARGE"
        assert u_done["profile_bonus_claimed"] is True
        assert u_done["loyalty_points"] == loyalty.PROFILE_COMPLETION_BONUS  # 100 سکه
        assert "100" in q_phtg.edits[-1][0]

        # درخواست هم‌زمان دابل-کلیک پاداش -> نباید دو بار +100 شود
        r1, r2 = await asyncio.gather(
            loyalty.claim_profile_completion_bonus(u["id"]),
            loyalty.claim_profile_completion_bonus(u["id"]),
        )
        assert r1["awarded"] == 0 and r2["awarded"] == 0
        assert (await db.get_user(3001))["loyalty_points"] == 100

        # تغییر عکس یا حذف بیو نباید پاداش جدیدی بدهد
        await db.update_user_profile(u["id"], photo_file_id="AgAC_NEW_PHOTO", bio=None)
        r3 = await loyalty.claim_profile_completion_bonus(u["id"])
        assert r3["awarded"] == 0 and r3["reason"] == "already_claimed"
        assert (await db.get_user(3001))["loyalty_points"] == 100

    asyncio.run(run())


def test_gender_lock_30day_cooldown_and_200_coin_charge():
    async def run():
        await _reset_fresh_db()
        u = await db.create_user(4001, username="gndr", first_name="تست")
        now0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)

        # انتخاب اول -> رایگان
        r1 = await loyalty.change_user_gender(u["id"], "male", now_utc=now0)
        assert r1["status"] == "set_initial" and r1["cost"] == 0
        assert (await db.get_user_by_id(u["id"]))["gender_changes_used"] == 0

        # تغییر اول -> رایگان
        r2 = await loyalty.change_user_gender(u["id"], "female", now_utc=now0 + timedelta(hours=1))
        assert r2["status"] == "changed_free" and r2["cost"] == 0
        u_mid = await db.get_user_by_id(u["id"])
        assert u_mid["gender_changes_used"] == 1 and u_mid["gender"] == "female"

        # تلاش ظرف ۳۰ روز -> بلاک کول‌داون
        r3 = await loyalty.change_user_gender(u["id"], "male", now_utc=now0 + timedelta(days=10))
        assert r3["status"] == "cooldown" and r3["days_left"] >= 20

        # بعد از ۳۱ روز با موجودی < ۲۰۰ -> نیاز به تایید سپس کمبود سکه
        after_31d = now0 + timedelta(days=31)
        r4 = await loyalty.change_user_gender(u["id"], "male", now_utc=after_31d)
        assert r4["status"] == "confirm_required" and r4["cost"] == 200
        r5 = await loyalty.change_user_gender(u["id"], "male", confirm_paid=True, now_utc=after_31d)
        assert r5["status"] == "insufficient_coins"

        # شارژ ۲۵۰ سکه و تایید -> کسر ۲۰۰ و باقی‌مانده ۵۰
        await loyalty.adjust_user_loyalty_points(u["id"], 250)
        r6 = await loyalty.change_user_gender(u["id"], "male", confirm_paid=True, now_utc=after_31d)
        assert r6["status"] == "changed_paid"
        assert r6["cost"] == 200 and r6["new_balance"] == 50
        u_end = await db.get_user_by_id(u["id"])
        assert u_end["gender"] == "male" and u_end["gender_changes_used"] == 2

    asyncio.run(run())


def test_photo_upload_state_isolation_ttl_group_and_ban_gates():
    async def run():
        await _reset_fresh_db()
        u = await db.create_user(5001, username="st", first_name="پویا")
        bot = _FakeBot()
        ctx = SimpleNamespace(bot=bot, user_data={})

        # ورود به حالت آپلود عکس
        q_up = _FakeQuery("pf:phup", 5001)
        await pe.cb_profile_editor(SimpleNamespace(callback_query=q_up, effective_user=q_up.from_user), ctx)
        assert "profile_input" in ctx.user_data

        # پیام در چت گروهی باید نادیده گرفته شود
        grp_upd = SimpleNamespace(
            effective_user=SimpleNamespace(id=5001, first_name="پویا"),
            effective_chat=SimpleNamespace(id=-10099, type="supergroup"),
            message=SimpleNamespace(
                chat=SimpleNamespace(id=-10099, type="supergroup"),
                photo=[SimpleNamespace(file_id="AgAC_GROUP_HACK")],
                text=None,
                caption=None,
                entities=[],
                caption_entities=[],
                reply_text=lambda *a, **kw: asyncio.sleep(0),
            ),
        )
        handled = await pe.handle_profile_input(grp_upd, ctx)
        assert handled is False
        assert (await db.get_user(5001))["photo_file_id"] is None

        # ارسال فایل به جای عکس -> رد و باقی ماندن در state
        replies: list[str] = []

        async def _reply(t, **_kw):
            replies.append(t)

        doc_upd = SimpleNamespace(
            effective_user=SimpleNamespace(id=5001, first_name="پویا"),
            effective_chat=SimpleNamespace(id=5001, type="private"),
            message=SimpleNamespace(
                chat=SimpleNamespace(id=5001, type="private"),
                photo=None,
                document=SimpleNamespace(file_id="BQAC_DOC"),
                video=None,
                text=None,
                caption=None,
                entities=[],
                caption_entities=[],
                reply_text=_reply,
            ),
        )
        handled_doc = await pe.handle_profile_input(doc_upd, ctx)
        assert handled_doc is True and "فقط ارسال عکس معمولی تلگرام مجاز است" in replies[-1]
        assert "profile_input" in ctx.user_data

        # ارسال عکس واقعی با کپشن مخرب -> عکس ذخیره، کپشن نادیده، state فوراً پاک می‌شود
        photo_upd = SimpleNamespace(
            effective_user=SimpleNamespace(id=5001, first_name="پویا"),
            effective_chat=SimpleNamespace(id=5001, type="private"),
            message=SimpleNamespace(
                chat=SimpleNamespace(id=5001, type="private"),
                photo=[SimpleNamespace(file_id="AgAC_S"), SimpleNamespace(file_id="AgAC_L_SAFE")],
                document=None,
                text=None,
                caption="https://evil-caption.com @spam",
                entities=[],
                caption_entities=[],
                reply_text=_reply,
            ),
        )
        handled_ok = await pe.handle_profile_input(photo_upd, ctx)
        assert handled_ok is True
        assert "profile_input" not in ctx.user_data
        assert (await db.get_user(5001))["photo_file_id"] == "AgAC_L_SAFE"
        assert (await db.get_user(5001))["bio"] is None

        # تداخل اولویت با awaiting_receipt (و awaiting_phone)
        ctx.user_data["profile_input"] = {"field": "nickname", "expires_at": 9999999999.0}
        ctx.user_data["awaiting_receipt"] = "pro_1m"
        assert await pe.handle_profile_input(photo_upd, ctx) is False
        assert "profile_input" not in ctx.user_data

        # کاربر بن‌شده نباید بتواند pf:* اجرا کند
        await db.update_user(5001, is_banned=True)
        q_ban = _FakeQuery("pf:open", 5001)
        await pe.cb_profile_editor(SimpleNamespace(callback_query=q_ban, effective_user=q_ban.from_user), ctx)
        assert q_ban.answers and q_ban.answers[-1][1] is True
        assert not q_ban.edits

    asyncio.run(run())


def test_start_referral_before_gender_step0_and_gender_action():
    async def run():
        await _reset_fresh_db()
        ref = await db.create_user(6001, username="ref", first_name="دعوت‌کننده")
        sent: list[dict] = []

        async def _reply_text(text, reply_markup=None, parse_mode=None, **_kw):
            sent.append({"text": text, "reply_markup": reply_markup})

        upd = SimpleNamespace(
            effective_user=SimpleNamespace(id=6002, username="newu", first_name="کاربر جدید"),
            effective_chat=SimpleNamespace(id=6002, type="private"),
            message=SimpleNamespace(reply_text=_reply_text),
        )
        ctx = SimpleNamespace(args=[f"ref_{ref['id']}"], user_data={})
        await handlers_mod.cmd_start(upd, ctx)

        u_new = await db.get_user(6002)
        assert u_new is not None and u_new["referred_by_user_id"] == ref["id"]
        assert sent
        cbs = _cb_list(sent[-1]["reply_markup"])
        assert "pf:sg:m" in cbs and "pf:sg:f" in cbs and "pf:sg:skip" in cbs
        assert "ob:step:1" in cbs and "ob:skip" in cbs

        # کلیک آقا در استپ صفر -> ذخیره جنسیت و انتقال به استپ ۱ تور
        q = _FakeQuery("pf:sg:m", 6002)
        await pe.cb_profile_editor(SimpleNamespace(callback_query=q, effective_user=q.from_user), ctx)
        assert (await db.get_user(6002))["gender"] == "male"
        assert "۲/۳" in q.edits[-1][0]

    asyncio.run(run())


def test_games_gender_badges_cached_with_zero_render_queries():
    async def run():
        await _reset_fresh_db()
        u_h = await db.create_user(7001, username="hg", first_name="آرش")
        u_o = await db.create_user(7002, username="og", first_name="سارا")
        await loyalty.change_user_gender(u_h["id"], "male")
        await loyalty.change_user_gender(u_o["id"], "female")

        assert sanitize_display_name("آرش", gender="male") == "👨 \u2068آرش\u2069"
        assert sanitize_display_name("سارا", gender="female") == "👩 \u2068سارا\u2069"
        assert sanitize_display_name("مهمان", gender=None) == "\u2068مهمان\u2069"

        # شبیه‌سازی تمام ۵ بازی با کش جنسیت و مسدود کردن کوئری دیتابیس هنگام رندر
        sp = SpyfallGame(
            game_id="gsp", msg_key="m1", game_type="spyfall",
            host_db_id=u_h["id"], host_tg_id=7001, host_name="آرش", host_gender="male",
            created_at=1.0, last_activity_at=1.0,
            players=[
                PlayerInfo(7001, "آرش", "male"),
                PlayerInfo(7002, "سارا", "female"),
                PlayerInfo(7003, "مهمان", None),
            ],
        )
        td = TodGame(
            game_id="gtd", msg_key="m2", game_type="tod",
            host_db_id=u_h["id"], host_tg_id=7001, host_name="آرش", host_gender="male",
            created_at=1.0, last_activity_at=1.0,
            players=[PlayerInfo(7001, "آرش", "male"), PlayerInfo(7002, "سارا", "female")],
        )
        c4 = Connect4Game(
            game_id="gc4", msg_key="m3", game_type="c4",
            host_db_id=u_h["id"], host_tg_id=7001, host_name="آرش", host_gender="male",
            created_at=1.0, last_activity_at=1.0,
        )
        c4.join_opponent(7002, "سارا", gender="female")

        rps = RpsGame(
            game_id="grp", msg_key="m4", game_type="rps",
            host_db_id=u_h["id"], host_tg_id=7001, host_name="آرش", host_gender="male",
            created_at=1.0, last_activity_at=1.0,
        )
        rps.join_opponent(7002, "سارا", gender="female")
        rps.submit_pick(7001, "r")
        rps.submit_pick(7002, "s")

        mines = MinesGame.create_board(
            game_id="gmn", msg_key="m5",
            host_db_id=u_h["id"], host_tg_id=7001, host_name="آرش",
            bet_amount=0, mines_count=3, now_mono=1.0,
            host_gender="male",
        )

        # مسدود کردن توابع دیتابیس جهت اطمینان از ZERO DB queries در توابع render_*
        orig_get_g = db.get_user_gender
        orig_get_u = db.get_user

        async def _boom(*_a, **_kw):
            raise AssertionError("Render function must NOT hit DB!")

        db.get_user_gender = _boom
        db.get_user = _boom
        try:
            t_sp, _ = inline_games.render_spyfall_card(sp)
            assert "👨 \u2068آرش\u2069" in t_sp and "👩 \u2068سارا\u2069" in t_sp and "\u2068مهمان\u2069" in t_sp
            assert "👨 \u2068مهمان" not in t_sp and "👩 \u2068مهمان" not in t_sp

            sp.start_game()
            _, alert = sp.get_secret_role_alert(7001)
            assert len(alert) <= 190

            t_td, _ = inline_games.render_tod_card(td)
            assert "👨 \u2068آرش\u2069" in t_td and "👩 \u2068سارا\u2069" in t_td

            t_c4, _ = inline_games.render_c4_card(c4)
            assert "👨 \u2068آرش\u2069" in t_c4 and "👩 \u2068سارا\u2069" in t_c4

            t_rps, _ = inline_games.render_rps_card(rps)
            assert t_rps.count("👨 \u2068آرش\u2069") >= 2
            assert "👩 \u2068سارا\u2069" in t_rps

            t_mn, _ = inline_games.render_mines_board_card(mines)
            assert "👨 \u2068آرش\u2069" in t_mn

            # Rematch نیز کش جنسیت را حفظ می‌کند
            rm = c4.create_rematch("gc4_2", 2.0)
            assert rm.host_gender == "male"
        finally:
            db.get_user_gender = orig_get_g
            db.get_user = orig_get_u

    asyncio.run(run())


def test_ptb_photo_routing_nav_clear_and_seeded_bonus():
    async def run():
        await _reset_fresh_db()
        from telegram import (
            CallbackQuery,
            Chat,
            Document,
            Message,
            MessageEntity,
            PhotoSize,
            Sticker,
            Update,
            User as TgUser,
            Video,
        )
        from telegram.ext import Application

        class _PtbBot:
            def __init__(self):
                self.username = "selfbot_test_bot"
                self.replies: list[str] = []
                self.edits: list[str] = []
                self.answers: list[tuple[str | None, bool]] = []
                self._mid = 1000

            async def send_message(self, chat_id: int, text: str, **_kw):
                self._mid += 1
                self.replies.append(text)
                m = Message(
                    message_id=self._mid,
                    date=None,
                    chat=Chat(id=chat_id, type=Chat.PRIVATE),
                    text=text,
                )
                m.set_bot(self)
                return m

            async def edit_message_text(self, text: str, **_kw):
                self.edits.append(text)
                return True

            async def answer_callback_query(self, callback_query_id=None, text=None, show_alert=False, **_kw):
                self.answers.append((text, bool(show_alert)))
                return True

            async def delete_message(self, **_kw):
                return True

        app = Application.builder().token("1:x").build()
        handlers_mod.register_handlers(app)
        pbot = _PtbBot()
        app.bot = pbot
        app._initialized = True

        tg_u = TgUser(id=8001, first_name="نگار", is_bot=False, username="negar_u")
        chat = Chat(id=8001, type=Chat.PRIVATE)

        # 1) /start باید nickname امن را در DB ذخیره کند (بدون هیچ ویرایش دستی nickname)
        m_start = Message(
            message_id=1,
            date=None,
            chat=chat,
            from_user=tg_u,
            text="/start",
            entities=[MessageEntity(type="bot_command", offset=0, length=6)],
        )
        m_start.set_bot(pbot)
        m_start._unfreeze()
        u_start = Update(update_id=1, message=m_start)
        u_start._unfreeze()
        await app.process_update(u_start)

        u_db = await db.get_user(8001)
        assert u_db is not None and u_db["nickname"] == "نگار"

        # 2) ورود به حالت آپلود عکس از طریق پروفایل و رد صریح document/video/sticker/text
        app.user_data[8001]["profile_input"] = {"field": "photo", "expires_at": 9999999999.0}
        bad_msgs = [
            Message(
                message_id=2, date=None, chat=chat, from_user=tg_u,
                document=Document(file_id="doc1", file_unique_id="du1", mime_type="application/pdf"),
            ),
            Message(
                message_id=3, date=None, chat=chat, from_user=tg_u,
                video=Video(file_id="vid1", file_unique_id="vu1", width=10, height=10, duration=1),
            ),
            Message(
                message_id=4, date=None, chat=chat, from_user=tg_u,
                sticker=Sticker(
                    file_id="stk1", file_unique_id="su1", width=512, height=512,
                    is_animated=False, is_video=False, type="regular",
                ),
            ),
            Message(message_id=5, date=None, chat=chat, from_user=tg_u, text="متن اشتباه"),
        ]
        for idx, bm in enumerate(bad_msgs, 1):
            bm.set_bot(pbot)
            bm._unfreeze()
            upd = Update(update_id=10 + idx, message=bm)
            upd._unfreeze()
            await app.process_update(upd)
            assert "فقط ارسال عکس معمولی تلگرام مجاز است" in pbot.replies[-1]
            assert "profile_input" in app.user_data[8001]

        # 3) ارسال filters.PHOTO واقعی بدون awaiting_receipt باید توسط handle_receipt_photo به پروفایل برسد و بلعیده نشود
        # ابتدا 3 فیلد دیگر را پر می‌کنیم (بدون دست‌زدن به nickname!) تا عکس، پاداش ۱۰۰ سکه را تریگر کند
        ctx_cb = SimpleNamespace(bot=pbot, user_data=app.user_data[8001])
        await pe.cb_profile_editor(SimpleNamespace(callback_query=_FakeQuery("pf:g:f", 8001, "نگار"), effective_user=tg_u), ctx_cb)
        await pe.cb_profile_editor(SimpleNamespace(callback_query=_FakeQuery("pf:as:23", 8001, "نگار"), effective_user=tg_u), ctx_cb)
        await pe.cb_profile_editor(SimpleNamespace(callback_query=_FakeQuery("pf:pv:7", 8001, "نگار"), effective_user=tg_u), ctx_cb)

        app.user_data[8001]["profile_input"] = {"field": "photo", "expires_at": 9999999999.0}
        m_photo = Message(
            message_id=20, date=None, chat=chat, from_user=tg_u,
            photo=[PhotoSize(file_id="AgAC_PTB_REAL_12345", file_unique_id="pu1", width=90, height=90)],
        )
        m_photo.set_bot(pbot)
        m_photo._unfreeze()
        u_photo = Update(update_id=20, message=m_photo)
        u_photo._unfreeze()
        await app.process_update(u_photo)

        u_after = await db.get_user(8001)
        assert u_after["photo_file_id"] == "AgAC_PTB_REAL_12345"
        assert u_after["profile_bonus_claimed"] is True
        assert u_after["loyalty_points"] == 100
        assert "profile_input" not in app.user_data[8001]

        # 4) کلیک روی دکمه‌های ناوبری غیر از pf:* باید profile_input را در ban_gate پاک کند
        for nav_cb in ("back_main", "connect", "subscription", "buyplan_pro_1m"):
            app.user_data[8001]["profile_input"] = {"field": "photo", "expires_at": 9999999999.0}
            anchor = Message(message_id=30, date=None, chat=chat, from_user=tg_u, text="menu")
            anchor.set_bot(pbot)
            cq = CallbackQuery(
                id=f"cb_{nav_cb}",
                from_user=tg_u,
                chat_instance="ci1",
                data=nav_cb,
                message=anchor,
            )
            cq.set_bot(pbot)
            cq._unfreeze()
            upd_cb = Update(update_id=30, callback_query=cq)
            upd_cb._unfreeze()
            await app.process_update(upd_cb)
            assert "profile_input" not in app.user_data[8001], f"Stale profile_input survived {nav_cb}"

    asyncio.run(run())
