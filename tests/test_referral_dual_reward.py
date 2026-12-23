"""
Phase 10.5 Tests: Dual-Reward Referral System
  - SQLite migration_v10_5_referral_dual (idempotent, NULL normalization)
  - Case-insensitive public_id links (ref_Uxxxxxx / ref_uxxxxxx) + legacy ref_<id> compatibility
  - Onboarding Step 0 preservation for ref_Uxxxxxx + bind_user_referrer anti-fraud hardening
  - Atomic +100 / +50 dual rewards, concurrency race safety, 5/month referrer UTC cap & next-month reset
  - 100% independence from +300 paid-subscription reward & free trial exclusion
  - Main-menu up:ref button, no-session access, dual stats & privacy-safe non-blocking DM
"""

import asyncio
import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.TemporaryDirectory()
_DB_FILE = os.path.join(_TMP.name, "test_phase10_5_referral.db")

os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_FILE.replace(os.sep, '/')}"

from telegram.error import Forbidden  # noqa: E402

import bot.admin_entitlements as ae  # noqa: E402
import bot.handlers as handlers_mod  # noqa: E402
import bot.keyboards as keyboards_mod  # noqa: E402
import bot.onboarding as ob  # noqa: E402
import bot.profile_editor as pe  # noqa: E402
import bot.user_profile as user_profile  # noqa: E402
from core import loyalty  # noqa: E402
from database import db  # noqa: E402


class _FakeBot:
    def __init__(self, *, fail_tg_ids=None, username="SelfBotProHelperBot"):
        self.username = username
        self.fail_tg_ids = set(fail_tg_ids or ())
        self.sent: list[dict] = []
        self._mid = 500

    async def get_me(self):
        return SimpleNamespace(username=self.username)

    async def send_message(self, chat_id: int, text: str, parse_mode=None, **_kw):
        if int(chat_id) in self.fail_tg_ids:
            raise Forbidden("Forbidden: bot was blocked by the user")
        self._mid += 1
        self.sent.append({"chat_id": int(chat_id), "text": text, "parse_mode": parse_mode})
        return SimpleNamespace(message_id=self._mid)


class _FakeQuery:
    def __init__(self, data: str, tg_id: int, first_name: str = "کاربر"):
        self.data = data
        self.from_user = SimpleNamespace(id=tg_id, first_name=first_name, username=f"usr_{tg_id}")
        self.message = SimpleNamespace(
            chat_id=tg_id,
            message_id=901,
            chat=SimpleNamespace(id=tg_id, type="private"),
        )
        self.answers: list[tuple[str | None, bool]] = []
        self.edits: list[tuple[str, object, str | None]] = []

    async def answer(self, text=None, show_alert=False):
        self.answers.append((text, bool(show_alert)))

    async def edit_message_text(self, text, reply_markup=None, parse_mode=None, **_kw):
        self.edits.append((text, reply_markup, parse_mode))


async def _reset_fresh_db():
    await db.close_db()
    if os.path.exists(_DB_FILE):
        os.remove(_DB_FILE)
    await db.init_db()


async def _fill_required_profile(uid: int, *, nickname: str = "دوست خوب", photo: str = "AgAC_VALID_PHOTO_ID_1"):
    await db.update_user_profile(uid, nickname=nickname, age=24, province="تهران", photo_file_id=photo)
    await loyalty.change_user_gender(uid, "male")


def test_migration_v10_5_legacy_db_and_idempotency():
    async def run():
        await db.close_db()
        if os.path.exists(_DB_FILE):
            os.remove(_DB_FILE)

        # ساخت دیتابیس Phase 10 بدون ستون‌های Phase 10.5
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
                language VARCHAR(5) DEFAULT 'fa',
                created_at TEXT,
                last_seen_at TEXT
            );
            INSERT INTO users (telegram_id, first_name, public_id) VALUES
                (1101, 'علی', 'U111222'),
                (1102, 'سارا', 'U333444');
            """
        )
        conn.commit()
        conn.close()

        await db.init_db()
        await db.init_db()

        u1 = await db.get_user(1101)
        u2 = await db.get_user(1102)
        assert u1 is not None and u2 is not None
        assert u1["referral_profile_rewarded"] is False
        assert u1["referral_profile_month"] is None
        assert u1["referral_profile_month_count"] == 0
        assert u2["referral_profile_rewarded"] is False
        assert u2["referral_profile_month_count"] == 0

        # تست ستون‌های NULL قدیمی قبل از تنظیم marker
        conn2 = sqlite3.connect(_DB_FILE)
        conn2.execute("DELETE FROM system_settings WHERE key = 'migration_v10_5_referral_dual'")
        conn2.execute(
            "UPDATE users SET referral_profile_rewarded = NULL, referral_profile_month_count = NULL WHERE telegram_id = 1101"
        )
        conn2.commit()
        conn2.close()
        await db.close_db()
        await db.init_db()
        u1_fixed = await db.get_user(1101)
        assert u1_fixed["referral_profile_rewarded"] is False
        assert u1_fixed["referral_profile_month_count"] == 0

    asyncio.run(run())


def test_deeplink_resolution_onboarding_step0_and_antifraud():
    async def run():
        await _reset_fresh_db()
        ref = await db.create_user(2100, username="ref_user", first_name="معرف")
        pub_id = ref["public_id"]
        assert pub_id and pub_id.startswith("U")

        assert await db.resolve_referrer_id_from_arg(pub_id) == ref["id"]
        assert await db.resolve_referrer_id_from_arg(pub_id.lower()) == ref["id"]
        assert await db.resolve_referrer_id_from_arg(f"ref_{pub_id.lower()}") == ref["id"]
        assert await db.resolve_referrer_id_from_arg(str(ref["id"])) == ref["id"]
        assert await db.resolve_referrer_id_from_arg("0") is None
        assert await db.resolve_referrer_id_from_arg("U999999") is None
        assert await db.resolve_referrer_id_from_arg("bad_token") is None

        # /start ref_uxxxxxx (lowercase) -> باید به معرف وصل شود و STILL Onboarding Step 0 نمایش دهد
        replies: list[dict] = []

        async def _reply_text(text, reply_markup=None, **_kw):
            replies.append({"text": text, "reply_markup": reply_markup})

        upd = SimpleNamespace(
            effective_user=SimpleNamespace(id=2101, username="inv1", first_name="مهمان اول"),
            effective_chat=SimpleNamespace(id=2101, type="private"),
            message=SimpleNamespace(reply_text=_reply_text),
        )
        await handlers_mod.cmd_start(upd, SimpleNamespace(args=[f"ref_{pub_id.lower()}"], user_data={}))
        inv1 = await db.get_user(2101)
        assert inv1 is not None and inv1["referred_by_user_id"] == ref["id"]
        assert replies and "۱/۳" in replies[-1]["text"]
        show_ob, _ = await ob.should_auto_onboard(inv1, 2101, args=[f"ref_{pub_id}"])
        assert show_ob is True

        # لینک عددی قدیمی ref_<db_id> هنوز کار می‌کند
        upd2 = SimpleNamespace(
            effective_user=SimpleNamespace(id=2102, username="inv2", first_name="مهمان دوم"),
            effective_chat=SimpleNamespace(id=2102, type="private"),
            message=SimpleNamespace(reply_text=_reply_text),
        )
        await handlers_mod.cmd_start(upd2, SimpleNamespace(args=[f"ref_{ref['id']}"], user_data={}))
        inv2 = await db.get_user(2102)
        assert inv2 is not None and inv2["referred_by_user_id"] == ref["id"]

        # ضد تقلب: خودارجاعی، دور دوتایی، معرف مسدود، و کاربر با پروفایل تکمیل‌شده
        assert await db.bind_user_referrer(ref["id"], ref["id"]) is False
        assert await db.bind_user_referrer(ref["id"], inv1["id"]) is False  # 2-node loop!

        banned_ref = await db.create_user(2103, username="bref", first_name="بن")
        await db.update_user(2103, is_banned=True)
        fresh = await db.create_user(2104, username="f1", first_name="تازه")
        assert await db.bind_user_referrer(fresh["id"], banned_ref["id"]) is False

        # اتصال دیرهنگام بعد از تکمیل پروفایل باید رد شود
        await _fill_required_profile(fresh["id"], nickname="تازه", photo="AgAC_VALID_FRESH")
        await loyalty.claim_profile_completion_bonus(fresh["id"])
        assert await db.bind_user_referrer(fresh["id"], ref["id"]) is False

    asyncio.run(run())


def test_dual_profile_bonus_races_banned_and_monthly_cap():
    async def run():
        await _reset_fresh_db()
        ref = await db.create_user(3100, username="refcap", first_name="معرف اصلی")
        jan = datetime(2026, 1, 15, 10, 0, tzinfo=timezone.utc)
        feb = datetime(2026, 2, 1, 10, 0, tzinfo=timezone.utc)

        # دعوت‌شونده بدون معرف -> فقط ۱۰۰ سکه می‌گیرد
        solo = await db.create_user(3101, username="solo", first_name="تکی")
        await _fill_required_profile(solo["id"], nickname="تکی")
        r_solo = await loyalty.claim_profile_completion_bonus(solo["id"], now_utc=jan)
        assert r_solo["awarded"] == 100 and r_solo["invitee_referral_bonus"] == 0 and r_solo["referrer_awarded"] == 0

        # دعوت‌شونده‌های ۱ تا ۵ -> هر کدام +۱۵۰ و معرف +۵۰ تا سقف ۵/۵
        for idx in range(1, 6):
            inv = await db.create_user(3200 + idx, username=f"i{idx}", first_name=f"دوست {idx}")
            assert await db.bind_user_referrer(inv["id"], ref["id"]) is True
            await _fill_required_profile(inv["id"], nickname=f"دوست {idx}")
            if idx == 1:
                # ریس هم‌زمان روی کاربر ۱ -> دقیقاً یک‌بار پرداخت!
                c1, c2 = await asyncio.gather(
                    loyalty.claim_profile_completion_bonus(inv["id"], now_utc=jan),
                    loyalty.claim_profile_completion_bonus(inv["id"], now_utc=jan),
                )
                claimed = [c for c in (c1, c2) if c["awarded"] > 0]
                rejected = [c for c in (c1, c2) if c["awarded"] == 0]
                assert len(claimed) == 1 and len(rejected) == 1
                res_i = claimed[0]
                # حذف و آپلود مجدد عکس -> هیچ پاداش تکراری
                await db.update_user_profile(inv["id"], photo_file_id="AgAC_SWAPPED_PHOTO")
                assert (await loyalty.claim_profile_completion_bonus(inv["id"], now_utc=jan))["awarded"] == 0
            else:
                res_i = await loyalty.claim_profile_completion_bonus(inv["id"], now_utc=jan)

            assert res_i["awarded"] == 150
            assert res_i["profile_bonus"] == 100
            assert res_i["invitee_referral_bonus"] == 50
            assert res_i["referrer_awarded"] == 50
            assert res_i["referrer_month_used"] == idx
            assert (await db.get_user_by_id(inv["id"]))["loyalty_points"] == 150
            assert (await db.get_user_by_id(inv["id"]))["referral_profile_rewarded"] is True

        assert (await db.get_user_by_id(ref["id"]))["loyalty_points"] == 250  # 5 * 50

        # دعوت‌شونده ۶ در همان ماه -> سقف ماهانه برداشته شده (نامحدود): هم دعوت‌شونده +۱۵۰ و هم معرف +۵۰ می‌گیرند
        inv6 = await db.create_user(3206, username="i6", first_name="دوست ۶")
        assert await db.bind_user_referrer(inv6["id"], ref["id"]) is True
        await _fill_required_profile(inv6["id"], nickname="دوست ۶")
        r6 = await loyalty.claim_profile_completion_bonus(inv6["id"], now_utc=jan)
        assert r6["awarded"] == 150 and r6["invitee_referral_bonus"] == 50
        assert r6["referrer_awarded"] == 50 and r6["referrer_reason"] == "awarded"
        assert (await db.get_user_by_id(inv6["id"]))["loyalty_points"] == 150
        assert (await db.get_user_by_id(ref["id"]))["loyalty_points"] == 300

        # ماه جدید (فوریه) -> شمارنده ماهانه ریست می‌شود و دوباره +۵۰ می‌گیرد
        inv7 = await db.create_user(3207, username="i7", first_name="دوست ۷")
        assert await db.bind_user_referrer(inv7["id"], ref["id"]) is True
        await _fill_required_profile(inv7["id"], nickname="دوست ۷")
        r7 = await loyalty.claim_profile_completion_bonus(inv7["id"], now_utc=feb)
        assert r7["awarded"] == 150 and r7["referrer_awarded"] == 50 and r7["referrer_month_used"] == 1
        assert (await db.get_user_by_id(ref["id"]))["loyalty_points"] == 350

        # اگر referral_profile_rewarded از قبل 1 باشد -> فقط 100 و معرف 0
        inv8 = await db.create_user(3208, username="i8", first_name="دوست ۸")
        assert await db.bind_user_referrer(inv8["id"], ref["id"]) is True
        await db.update_user(3208, referral_profile_rewarded=True)
        await _fill_required_profile(inv8["id"], nickname="دوست ۸")
        r8 = await loyalty.claim_profile_completion_bonus(inv8["id"], now_utc=feb)
        assert r8["awarded"] == 100 and r8["invitee_referral_bonus"] == 0 and r8["referrer_awarded"] == 0
        assert (await db.get_user_by_id(ref["id"]))["loyalty_points"] == 350

        # معرف پس از ارجاع بن شده -> دعوت‌شونده سالم ۱۵۰ می‌گیرد، معرف ۰ (بدون خطا)
        inv9 = await db.create_user(3209, username="i9", first_name="دوست ۹")
        assert await db.bind_user_referrer(inv9["id"], ref["id"]) is True
        await db.update_user(3100, is_banned=True)
        await _fill_required_profile(inv9["id"], nickname="دوست ۹")
        r9 = await loyalty.claim_profile_completion_bonus(inv9["id"], now_utc=feb)
        assert r9["awarded"] == 150 and r9["referrer_awarded"] == 0 and r9["referrer_reason"] == "banned_or_missing"
        assert (await db.get_user_by_id(ref["id"]))["loyalty_points"] == 350

    asyncio.run(run())


def test_independence_from_paid_300_reward_and_trial_exclusion():
    async def run():
        await _reset_fresh_db()
        ref = await db.create_user(4100, username="refind", first_name="معرف")
        bot = _FakeBot()

        # ترتیب الف: اول تکمیل پروفایل (+۵۰)، بعد خرید اشتراک (+۳۰۰)
        inv_a = await db.create_user(4101, username="inva", first_name="نفر الف")
        assert await db.bind_user_referrer(inv_a["id"], ref["id"]) is True
        # تست رایگان ۷ روزه نباید جایزه ۳۰۰ بدهد
        tr = await db.activate_free_trial(inv_a["id"], days=7)
        assert tr["activated"] is True
        assert (await db.get_user_by_id(inv_a["id"]))["referral_rewarded"] is False
        assert (await db.get_user_by_id(ref["id"]))["loyalty_points"] == 0

        await _fill_required_profile(inv_a["id"], nickname="نفر الف")
        ra_prof = await loyalty.claim_profile_completion_bonus(inv_a["id"])
        assert ra_prof["awarded"] == 150 and ra_prof["referrer_awarded"] == 50
        assert (await db.get_user_by_id(inv_a["id"]))["referral_rewarded"] is False

        await ae.on_subscription_granted(bot, inv_a["id"], 30, None, previous_plan="trial")
        assert (await db.get_user_by_id(inv_a["id"]))["referral_rewarded"] is True
        assert (await db.get_user_by_id(ref["id"]))["loyalty_points"] == 350  # 50 + 300

        # ترتیب ب: اول خرید اشتراک (+۳۰۰)، بعد تکمیل پروفایل (+۵۰)
        inv_b = await db.create_user(4102, username="invb", first_name="نفر ب")
        assert await db.bind_user_referrer(inv_b["id"], ref["id"]) is True
        await ae.on_subscription_granted(bot, inv_b["id"], 30, None, previous_plan="free")
        assert (await db.get_user_by_id(inv_b["id"]))["referral_rewarded"] is True
        assert (await db.get_user_by_id(inv_b["id"]))["referral_profile_rewarded"] is False
        assert (await db.get_user_by_id(ref["id"]))["loyalty_points"] == 650  # 350 + 300

        await _fill_required_profile(inv_b["id"], nickname="نفر ب")
        rb_prof = await loyalty.claim_profile_completion_bonus(inv_b["id"])
        assert rb_prof["awarded"] == 150 and rb_prof["referrer_awarded"] == 50
        assert (await db.get_user_by_id(ref["id"]))["loyalty_points"] == 700  # 650 + 50
        assert (await db.get_user_by_id(ref["id"]))["referral_count"] == 2

    asyncio.run(run())


def test_main_menu_up_ref_stats_and_privacy_safe_dm():
    async def run():
        await _reset_fresh_db()
        # ۱) منوی اصلی برای هر دو حالت متصل و غیرمتصل شامل up:ref است
        kb_conn = keyboards_mod.main_menu_kb(has_account=True, is_admin=False)
        kb_noconn = keyboards_mod.main_menu_kb(has_account=False, is_admin=False)
        assert "up:ref" in str(kb_conn)
        assert "up:ref" in str(kb_noconn)

        # ۲) کاربر معرف بدون سشن سلف‌بات متصل می‌تواند up:ref را باز کند
        ref = await db.create_user(5100, username="ref_ui", first_name="مهسا")
        assert await db.get_session(ref["id"]) is None

        inv = await db.create_user(5101, username="inv_leak_check", first_name="آرمان")
        assert await db.bind_user_referrer(inv["id"], ref["id"]) is True
        await _fill_required_profile(inv["id"], nickname="آرمان <b>تست</b>")

        # ربات با شبیه‌سازی خطای Forbidden برای DM معرف: نباید ذخیره پروفایل دعوت‌شونده را خراب کند
        bot_fail = _FakeBot(fail_tg_ids={5100})
        ctx_fail = SimpleNamespace(bot=bot_fail, user_data={"profile_input": {"field": "photo", "expires_at": 9999999999.0}})
        q_ok = _FakeQuery("pf:open", 5101)
        await pe.cb_profile_editor(SimpleNamespace(callback_query=q_ok, effective_user=q_ok.from_user), ctx_fail)
        inv_fresh = await db.get_user_by_id(inv["id"])
        assert inv_fresh["profile_bonus_claimed"] is True
        assert inv_fresh["loyalty_points"] == 150
        assert (await db.get_user_by_id(ref["id"]))["loyalty_points"] == 50

        # ربات سالم برای بررسی متن DM بدون لو دادن telegram_id یا @username
        inv2 = await db.create_user(5102, username="secret_uname_99", first_name="سینا")
        assert await db.bind_user_referrer(inv2["id"], ref["id"]) is True
        await _fill_required_profile(inv2["id"], nickname="سینا")
        bot_ok = _FakeBot()
        ctx_ok = SimpleNamespace(bot=bot_ok, user_data={})
        q_inv2 = _FakeQuery("pf:open", 5102)
        await pe.cb_profile_editor(SimpleNamespace(callback_query=q_inv2, effective_user=q_inv2.from_user), ctx_ok)
        assert len(bot_ok.sent) == 1
        dm = bot_ok.sent[0]
        assert dm["chat_id"] == 5100
        assert "+50 سکه" in dm["text"] and "سینا" in dm["text"]
        assert "5102" not in dm["text"] and "secret_uname_99" not in dm["text"]

        # آمار دقیق در up:ref + لینک ref_public_id + سهمیه X/5 + انکودینگ URL
        inv3_pending = await db.create_user(5103, username="pend", first_name="منتظر")
        assert await db.bind_user_referrer(inv3_pending["id"], ref["id"]) is True
        await ae.on_subscription_granted(bot_ok, inv["id"], 30, None, previous_plan="free")

        q_ref = _FakeQuery("up:ref", 5100)
        await user_profile.cb_user_profile_actions(
            SimpleNamespace(callback_query=q_ref, effective_user=q_ref.from_user),
            SimpleNamespace(bot=bot_ok, user_data={}),
        )
        ref_txt, ref_kb, _ = q_ref.edits[-1]
        assert f"https://t.me/SelfBotProHelperBot?start=ref_{ref['public_id']}" in ref_txt
        assert "نامحدود" in ref_txt and "<b>2</b>" in ref_txt and "/0" not in ref_txt
        assert "دعوت‌شده: <b>3</b>" in ref_txt
        assert "پروفایل کامل: <b>2</b>" in ref_txt
        assert "خریدار: <b>1</b>" in ref_txt

        share_btns = [b for row in ref_kb.inline_keyboard for b in row if getattr(b, "url", None)]
        assert len(share_btns) == 1
        assert "t.me/share/url?url=" in share_btns[0].url
        assert f"ref_{ref['public_id']}" in unquote(share_btns[0].url)

    asyncio.run(run())
