"""
تست‌های جامع فاز 18B-2:
  • دکمه «🎯 ماموریت‌ها (N)» و نمایش سقف موثر بازی (+بوست امروز) در کارت اشتراکی پروفایل (up:home / user_profile)
  • حفظ سقف ۱۰۲۴ کاراکتر کپشن عکس even با اسم طولانی انگلیسی/کاراکتر خاص و ۶ بازی
  • رندر «up:missions» در تمام حالات (تازه، بعد از checkin، بعد از claim، همه‌ی ۹ ماموریت آماده، مسدود/ناموجود)
  • گذار امن عکس -> متن -> بازگشت (photo-based up:home -> up:missions -> up:home) و تحمل BadRequest
  • قرارداد تک-بار query.answer() زیر ۲۰۰ کاراکتر بدون HTML + دابل‌کلیک idempotent
  • تطابق کامل با قوانین Phase 17 (HTMLParser سخت‌گیرانه، BiDi راست‌به‌چپ، بدون HTML در دکمه/توست، callback <= ۶۴ بایت)
"""

from __future__ import annotations

import os
import re
import tempfile
from types import SimpleNamespace

import pytest
from telegram.error import BadRequest

_TMP_DIR = tempfile.mkdtemp(prefix="selfbot_phase18b2_")
_DB_FILE = os.path.join(_TMP_DIR, "test_phase18b2.db")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_FILE}"
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("SESSION_SECRET_KEY", "test_secret_key_for_ci_32_bytes_min")

from bot import onboarding, user_profile  # noqa: E402
from core import economy_config as eco_cfg  # noqa: E402
from core import entitlements, loyalty, missions  # noqa: E402
from database import db  # noqa: E402
from tests.test_ui_hygiene_phase17 import (  # noqa: E402
    ANY_HTML_TAG_RE,
    UNSUPPORTED_HTML_RE,
    _assert_rtl_safe,
    _assert_valid_telegram_html,
    _first_strong_bidi,
)

FA_CHAR_RE = re.compile(r"[\u0600-\u06FF]")


class _FakeBot:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_message(self, chat_id: int, text: str, parse_mode=None, reply_markup=None, disable_web_page_preview=None):
        self.sent.append({
            "chat_id": chat_id,
            "text": text,
            "parse_mode": parse_mode,
            "reply_markup": reply_markup,
        })
        return SimpleNamespace(message_id=900 + len(self.sent), chat_id=chat_id)


class _FakeMessage:
    def __init__(self, chat_id: int = 31001, *, is_photo: bool = False, delete_not_found: bool = False):
        self.chat_id = chat_id
        self.photo = [SimpleNamespace(file_id="AgAC_test")] if is_photo else None
        self.deleted = 0
        self.delete_not_found = delete_not_found
        self.replies: list[tuple[str, object]] = []

    async def delete(self) -> None:
        if self.delete_not_found:
            raise BadRequest("Message to delete not found")
        self.deleted += 1

    async def reply_text(self, text: str, parse_mode=None, reply_markup=None, disable_web_page_preview=None):
        self.replies.append((text, reply_markup))


class _FakeQuery:
    def __init__(
        self,
        data: str,
        user_id: int,
        *,
        first_name: str = "کاربر",
        raise_not_modified: bool = False,
        photo_msg: _FakeMessage | None = None,
    ) -> None:
        self.data = data
        self.from_user = SimpleNamespace(id=user_id, first_name=first_name, username="u_test")
        self.message = photo_msg or _FakeMessage(chat_id=user_id)
        self.raise_not_modified = raise_not_modified
        self.answers: list[tuple[str | None, bool]] = []
        self.edits: list[tuple[str, object]] = []

    async def answer(self, text: str | None = None, show_alert: bool = False) -> None:
        self.answers.append((text, bool(show_alert)))

    async def edit_message_text(
        self,
        text: str,
        parse_mode=None,
        reply_markup=None,
        disable_web_page_preview=None,
    ) -> None:
        if self.message is not None and getattr(self.message, "photo", None):
            raise BadRequest("There is no text in the message to edit")
        if self.raise_not_modified:
            raise BadRequest("Message is not modified")
        self.edits.append((text, reply_markup))


def _cb_upd(q: _FakeQuery) -> SimpleNamespace:
    return SimpleNamespace(callback_query=q, effective_user=q.from_user)


def _ctx(bot: _FakeBot | None = None) -> SimpleNamespace:
    return SimpleNamespace(bot=bot, user_data={})


def _assert_hygiene(text: str, kb, label: str, *, max_len: int = 4096) -> None:
    assert len(text) <= max_len, f"{label}: text too long ({len(text)} > {max_len})"
    assert not UNSUPPORTED_HTML_RE.search(text), f"{label}: unsupported HTML/entity"
    _assert_valid_telegram_html(text, label)
    _assert_rtl_safe(text, label)
    if kb is not None:
        for row in kb.inline_keyboard:
            for btn in row:
                btxt = btn.text or ""
                assert not ANY_HTML_TAG_RE.search(btxt), f"{label}: HTML tag in button {btxt!r}"
                if FA_CHAR_RE.search(btxt):
                    assert _first_strong_bidi(btxt) != "L", f"{label}: LTR flip in button {btxt!r}"
                cb = getattr(btn, "callback_data", None)
                if cb is not None:
                    assert len(cb.encode("utf-8")) <= 64, f"{label}: callback too long: {cb!r}"


def _assert_single_plain_toast(answers: list[tuple[str | None, bool]], label: str, *, non_empty: bool = True) -> str:
    assert len(answers) == 1, f"{label}: expected 1 query.answer call, got {len(answers)}: {answers}"
    txt = answers[0][0]
    if non_empty:
        assert isinstance(txt, str) and len(txt.strip()) > 0, f"{label}: empty toast {answers}"
        assert len(txt) <= 200, f"{label}: toast > 200 chars ({len(txt)})"
        assert not ANY_HTML_TAG_RE.search(txt), f"{label}: HTML tag inside toast {txt!r}"
    return txt or ""


async def _reset_fresh_db() -> None:
    await db.close_db()
    for p in (_DB_FILE, f"{_DB_FILE}-wal", f"{_DB_FILE}-shm"):
        if os.path.exists(p):
            os.remove(p)
    entitlements.invalidate_all()
    loyalty._PAIRWISE_GAME_REWARDS.clear()
    await db.init_db()


@pytest.mark.asyncio
async def test_shared_home_badge_effective_cap_and_caption_limit() -> None:
    await _reset_fresh_db()
    long_name = "Alex <Admin> & Co VeryLongUsernameForPhotoCaptionCapCheck"
    u = await db.create_user(31001, long_name, "very_long_username_for_caption_limit_123")
    uid = u["id"]

    # پروفایل شلوغ: ۶ بازی، ai_prompt فعال، توکن، نام طولانی و بوست قبلی صفر
    await db.set_user_feature_override(uid, "ai_prompt", "allow")
    for gkey in ("spyfall", "tod", "c4", "rps", "mines", "dice"):
        await loyalty.record_game_result(uid, gkey, won=True)

    # 1) نمای مشترک up:home و ob:profile باید دکمه «🎯 ماموریت‌ها (1)» داشته باشند و سقف <= ۱۰۲۴ کاراکتر بماند
    tg_u = SimpleNamespace(id=31001, first_name=long_name, username="very_long_username_for_caption_limit_123")
    txt0, kb0 = await user_profile.render_user_profile_for_user(tg_u, await db.get_user_by_id(uid))
    _assert_hygiene(txt0, kb0, "home_fresh", max_len=1024)
    assert [b.text for row in kb0.inline_keyboard for b in row if b.callback_data == "up:missions"] == ["🎯 ماموریت‌ها (1)"]
    assert "150" in txt0  # سقف پایه L1 پیش از حضور روزانه

    txt_ob, kb_ob = await onboarding._render_main_menu(tg_u, await db.get_user_by_id(uid))
    assert "back_main" not in str(kb_ob)  # sanity check onboarding unchanged

    q_home = _FakeQuery("up:home", 31001, first_name=long_name)
    await user_profile.cb_user_profile_actions(_cb_upd(q_home), _ctx())
    _assert_hygiene(q_home.edits[-1][0], q_home.edits[-1][1], "up_home_cb", max_len=1024)
    assert [b.text for row in q_home.edits[-1][1].inline_keyboard for b in row if b.callback_data == "up:missions"] == ["🎯 ماموریت‌ها (1)"]

    # 2) ثبت حضور روزانه -> نشان حذف می‌شود و بوست امروز بلافاصله پیش از انجام هر بازی در پروفایل دیده می‌شود
    q_ci = _FakeQuery("up:mis_checkin", 31001, first_name=long_name)
    await user_profile.cb_user_profile_actions(_cb_upd(q_ci), _ctx())
    toast_ci = _assert_single_plain_toast(q_ci.answers, "checkin_toast")
    assert "حضور روزانه" in toast_ci

    _, exp_boost = eco_cfg.get_daily_mission_reward(1, "daily_checkin")
    exp_eff_cap = eco_cfg.get_tier_economy(1).base_game_daily_cap + exp_boost

    txt1, kb1 = await user_profile.render_user_profile_for_user(tg_u, await db.get_user_by_id(uid))
    _assert_hygiene(txt1, kb1, "home_after_checkin", max_len=1024)
    mis_btns1 = [b.text for row in kb1.inline_keyboard for b in row if b.callback_data == "up:missions"]
    assert mis_btns1 == ["🎯 ماموریت‌ها"]
    assert f"0 از {exp_eff_cap}" in txt1
    assert f"+{exp_boost} بوست امروز" in txt1


@pytest.mark.asyncio
async def test_missions_ui_all_states_worst_case_double_click_and_photo_transition() -> None:
    await _reset_fresh_db()
    u = await db.create_user(32001, "نیما <Test>", "nima_t")
    uid = u["id"]

    # 1) کاربر ناموجود و مسدود بدون کرش با دکمه بازگشت به up:home
    t_miss, kb_miss = await user_profile.render_missions_view(999320)
    _assert_hygiene(t_miss, kb_miss, "missions_missing")
    assert "up:home" in str(kb_miss)

    u_ban = await db.create_user(32002, "BannedM", "bm")
    await db.set_user_banned(32002, True)
    t_ban, kb_ban = await user_profile.render_missions_view(32002)
    _assert_hygiene(t_ban, kb_ban, "missions_banned")
    assert "up:home" in str(kb_ban)
    assert u_ban["id"] > 0

    # 2) گذار امن از پیام عکسی up:home -> up:missions -> up:home (و تحمل خطای تکراری delete/edit)
    bot = _FakeBot()
    photo_msg = _FakeMessage(chat_id=32001, is_photo=True)
    q_from_photo = _FakeQuery("up:missions", 32001, photo_msg=photo_msg)
    await user_profile.cb_user_profile_actions(_cb_upd(q_from_photo), _ctx(bot=bot))
    assert q_from_photo.answers == [(None, False)]
    assert photo_msg.deleted == 1
    assert len(bot.sent) == 1
    _assert_hygiene(bot.sent[0]["text"], bot.sent[0]["reply_markup"], "photo_to_missions")

    # بازگشت از صفحه متنی missions به up:home
    q_back = _FakeQuery("up:home", 32001)
    await user_profile.cb_user_profile_actions(_cb_upd(q_back), _ctx(bot=bot))
    _assert_hygiene(q_back.edits[-1][0], q_back.edits[-1][1], "missions_back_home", max_len=1024)

    # 3) بدترین حالت: کاربر قدیمی که همه ۹ ماموریت او هم‌زمان آماده دریافت هستند (< ۴۰۹۶ کاراکتر + فقط فارسی)
    await missions.record_mission_event(uid, "game_played", amount=10)
    await missions.record_mission_event(uid, "game_won", amount=5)
    await missions.record_mission_event(uid, "shop_purchase", amount=1)
    await missions.record_mission_event(uid, "reminder_created", amount=1)
    await missions.record_mission_event(uid, "referral_completed", amount=1)

    t_all, kb_all = await user_profile.render_missions_view(32001)
    _assert_hygiene(t_all, kb_all, "missions_all_9_claimable", max_len=4096)
    assert "starter" not in t_all
    assert "ساده" in t_all
    all_cbs = {b.callback_data for row in kb_all.inline_keyboard for b in row}
    assert "up:mis_checkin" in all_cbs
    for spec in eco_cfg.DAILY_MISSION_SPECS:
        if spec.key != "daily_checkin":
            assert f"up:mis_claim:{spec.key}" in all_cbs
    for spec in eco_cfg.MILESTONE_MISSION_SPECS:
        assert f"up:mis_claim:{spec.key}" in all_cbs

    # 4) دریافت از طریق up:mis_claim:daily_checkin (تفویض امن) + دابل‌کلیک idempotent + NotModified
    q_dc1 = _FakeQuery("up:mis_claim:daily_checkin", 32001)
    await user_profile.cb_user_profile_actions(_cb_upd(q_dc1), _ctx(bot=bot))
    t_dc1 = _assert_single_plain_toast(q_dc1.answers, "mis_claim_daily_checkin_1")
    assert "+" in t_dc1
    bal_after_ci = (await db.get_user(32001))["loyalty_points"]

    q_dc2 = _FakeQuery("up:mis_claim:daily_checkin", 32001, raise_not_modified=True)
    await user_profile.cb_user_profile_actions(_cb_upd(q_dc2), _ctx(bot=bot))
    t_dc2 = _assert_single_plain_toast(q_dc2.answers, "mis_claim_daily_checkin_2")
    assert "قبلاً" in t_dc2
    assert (await db.get_user(32001))["loyalty_points"] == bal_after_ci

    # 5) دریافت ms_first_game + دابل‌کلیک بدون اعتبار مضاعف
    q_ms1 = _FakeQuery("up:mis_claim:ms_first_game", 32001)
    await user_profile.cb_user_profile_actions(_cb_upd(q_ms1), _ctx(bot=bot))
    _assert_single_plain_toast(q_ms1.answers, "mis_claim_ms_1")
    bal_after_ms = (await db.get_user(32001))["loyalty_points"]
    assert bal_after_ms == bal_after_ci + 40

    q_ms2 = _FakeQuery("up:mis_claim:ms_first_game", 32001, raise_not_modified=True)
    await user_profile.cb_user_profile_actions(_cb_upd(q_ms2), _ctx(bot=bot))
    _assert_single_plain_toast(q_ms2.answers, "mis_claim_ms_2")
    assert (await db.get_user(32001))["loyalty_points"] == bal_after_ms

    # 6) کلید نامعتبر و ماموریت ناقص روی کاربر تازه
    await db.create_user(32003, "FreshM", "fm")
    q_bad = _FakeQuery("up:mis_claim:not_a_mission_key", 32003)
    await user_profile.cb_user_profile_actions(_cb_upd(q_bad), _ctx(bot=bot))
    _assert_single_plain_toast(q_bad.answers, "mis_claim_bad_key")
    assert q_bad.answers[0][1] is True

    q_inc = _FakeQuery("up:mis_claim:daily_win_1", 32003)
    await user_profile.cb_user_profile_actions(_cb_upd(q_inc), _ctx(bot=bot))
    t_inc = _assert_single_plain_toast(q_inc.answers, "mis_claim_incomplete")
    assert "تکمیل نشده" in t_inc and q_inc.answers[0][1] is True
