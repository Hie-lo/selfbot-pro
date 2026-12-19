"""
Phase 6B Verification Tests:
  1) Admin Point-Lock & Price UI (flat ae:gf, ae:pl, ae:pc, emoji_id exclusion, non-admin guard, dead price_toman removal)
  2) User Profile: Upgrade Request (instant & pending + admin DM fail safety), Point Shop (up:shop/up:buy/up:buyc),
     Referral Hub (up:ref using User.id PK, live referral_points & share URL), missing-user guards, <=64B callbacks
  3) User Panel Cleanup, Zero Admin Command Leaks, Onboarding Copy & UI Theme Symmetry
"""

import asyncio
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.TemporaryDirectory()
_DB_FILE = os.path.join(_TMP.name, "test_phase6b.db")

os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_FILE.replace(os.sep, '/')}"

import bot.admin_entitlements as ae  # noqa: E402
import bot.handlers as handlers_mod  # noqa: E402
import bot.help_content as help_content  # noqa: E402
import bot.help_panel as help_panel  # noqa: E402
import bot.keyboards as keyboards_mod  # noqa: E402
import bot.onboarding as ob  # noqa: E402
import bot.user_profile as user_profile  # noqa: E402
from core import entitlements, loyalty  # noqa: E402
from core.feature_registry import FEATURES  # noqa: E402
from database import db  # noqa: E402
from i18n.fa import TEXTS as FA_TEXTS  # noqa: E402


async def _reset_fresh_db() -> None:
    await db.close_db()
    if os.path.exists(_DB_FILE):
        os.remove(_DB_FILE)
    entitlements.invalidate_all()
    await db.init_db()


class _FakeQuery:
    def __init__(self, data: str, tg_id: int, first_name: str = "کاربر"):
        self.data = data
        self.from_user = SimpleNamespace(id=tg_id, first_name=first_name, username="u_test")
        self.message = SimpleNamespace(chat_id=tg_id, message_id=801)
        self.answers: list[tuple[str | None, bool]] = []
        self.edits: list[tuple[str, object, str | None]] = []

    async def answer(self, text=None, show_alert=False):
        self.answers.append((text, bool(show_alert)))

    async def edit_message_text(self, text, reply_markup=None, parse_mode=None, **_kw):
        self.edits.append((text, reply_markup, parse_mode))


class _FakeMsg:
    def __init__(self, text: str, tg_id: int, first_name: str = "کاربر"):
        self.text = text
        self.chat_id = tg_id
        self.message_id = 901
        self.replies: list[tuple[str, object, str | None]] = []

    async def reply_text(self, text, reply_markup=None, parse_mode=None, **_kw):
        self.replies.append((text, reply_markup, parse_mode))


class _FakeBot:
    def __init__(self, username: str = "SelfBotProHelperBot", fail_tg_ids: set[int] | None = None):
        self.username = username
        self.fail_tg_ids = set(fail_tg_ids or ())
        self.sent: list[dict] = []
        self.edits: list[dict] = []

    async def get_me(self):
        return SimpleNamespace(username=self.username)

    async def send_message(self, chat_id: int, text: str, **kwargs):
        if int(chat_id) in self.fail_tg_ids:
            raise RuntimeError(f"blocked/failed {chat_id}")
        self.sent.append({"chat_id": chat_id, "text": text, **kwargs})
        return SimpleNamespace(message_id=950)

    async def edit_message_text(self, chat_id: int, message_id: int, text: str, **kwargs):
        self.edits.append({"chat_id": chat_id, "message_id": message_id, "text": text, **kwargs})
        return SimpleNamespace(message_id=message_id)


class _Ctx:
    def __init__(self, bot=None, args=None, user_data=None):
        self.bot = bot or _FakeBot()
        self.args = args or []
        self.user_data = user_data if user_data is not None else {}


def _cb_upd(query, tg_id: int | None = None):
    uid = tg_id if tg_id is not None else query.from_user.id
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=uid, first_name=query.from_user.first_name, username="u_test"),
        effective_chat=SimpleNamespace(id=uid, type="private"),
        callback_query=query,
        message=None,
    )


def _msg_upd(msg, tg_id: int | None = None):
    uid = tg_id if tg_id is not None else msg.chat_id
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=uid, first_name="کاربر", username="u_test"),
        effective_chat=SimpleNamespace(id=uid, type="private"),
        callback_query=None,
        message=msg,
    )


def _validate_markup(markup, max_bytes_out: list[int]) -> None:
    btn_count = 0
    for row in markup.inline_keyboard:
        for btn in row:
            btn_count += 1
            if btn.callback_data is not None:
                b = len(btn.callback_data.encode("utf-8"))
                max_bytes_out[0] = max(max_bytes_out[0], b)
                assert b <= 64, f"callback_data > 64 bytes: {btn.callback_data!r}"
            assert btn.to_dict().get("style") in (None, "primary", "success", "danger")
    assert btn_count <= 100, f"Exceeded 100 buttons: {btn_count}"


# ═══════════════════════════════════════════════════
# 1. Admin Point-Lock & Price UI
# ═══════════════════════════════════════════════════


async def test_admin_point_lock_and_price_ui():
    await _reset_fresh_db()
    await db.create_user(42, "Admin", "adm")
    await db.create_user(5001, "User", "usr")
    max_ae_bytes = [0]

    # Non-admin rejected on ae:pl:* & ae:pc:*
    for bad_cb in ("ae:pl:dice", "ae:pc:dice"):
        q_na = _FakeQuery(bad_cb, 5001)
        await ae.cb_admin_entitlements(_cb_upd(q_na), _Ctx())
        assert q_na.answers[-1][1] is True
    assert (await db.list_global_feature_flags_full())["dice"]["is_point_locked"] is False

    # Flat ae:gf view: emoji_id has NO ae:pl:/ae:pc:, regular features show 🔓
    gf_txt, gf_kb = await ae.build_global_flags_view(0)
    _validate_markup(gf_kb, max_ae_bytes)
    gf_cbs = {b.callback_data: b for row in gf_kb.inline_keyboard for b in row}
    assert "ae:pl:dice" in gf_cbs and gf_cbs["ae:pl:dice"].text == "🔓"
    assert gf_cbs["ae:pl:dice"].to_dict().get("style") is None
    assert "ae:pc:dice" not in gf_cbs
    assert "ae:pl:emoji_id" not in gf_cbs and "ae:pc:emoji_id" not in gf_cbs

    # Admin blocked from locking emoji_id directly
    q_em = _FakeQuery("ae:pl:emoji_id", 42)
    await ae.cb_admin_entitlements(_cb_upd(q_em), _Ctx())
    assert q_em.answers[-1][1] is True

    # Toggle translate OFF then ON preserves seeded cost 750, shows 🔒 + ⚡ 750
    await db.set_global_feature_point_lock("translate", False)
    q_pl_on = _FakeQuery("ae:pl:translate", 42)
    await ae.cb_admin_entitlements(_cb_upd(q_pl_on), _Ctx())
    kb_on = q_pl_on.edits[-1][1]
    _validate_markup(kb_on, max_ae_bytes)
    cbs_on = {b.callback_data: b for row in kb_on.inline_keyboard for b in row}
    assert cbs_on["ae:pl:translate"].text == "🔒" and cbs_on["ae:pl:translate"].to_dict().get("style") == "danger"
    assert "750" in cbs_on["ae:pc:translate"].text and cbs_on["ae:pc:translate"].to_dict().get("style") == "primary"

    # Edit price via ae:pc:translate + text input (reject 0 / -3 / garbage, accept Persian digits ۶۰)
    bot = _FakeBot()
    ctx = _Ctx(bot=bot)
    q_pc = _FakeQuery("ae:pc:translate", 42)
    await ae.cb_admin_entitlements(_cb_upd(q_pc), ctx)
    assert ctx.user_data["ae_input"]["kind"] == "point_lock_cost"

    for bad_txt in ("0", "-3", "abc"):
        m_bad = _FakeMsg(bad_txt, 42)
        assert await ae.handle_ae_text_input(_msg_upd(m_bad), ctx) is True
        assert "ae_input" in ctx.user_data and "خطا" in m_bad.replies[-1][0]

    m_ok = _FakeMsg("۶۰", 42)
    assert await ae.handle_ae_text_input(_msg_upd(m_ok), ctx) is True
    assert "ae_input" not in ctx.user_data
    assert (await db.list_global_feature_flags_full())["translate"]["unlock_point_cost"] == 60
    assert "⚡ 60" in str(bot.edits[-1]["reply_markup"])

    # Toggle OFF preserves custom price 60
    q_pl_off = _FakeQuery("ae:pl:translate", 42)
    await ae.cb_admin_entitlements(_cb_upd(q_pl_off), _Ctx())
    det_off = (await db.list_global_feature_flags_full())["translate"]
    assert det_off["is_point_locked"] is False and det_off["unlock_point_cost"] == 60

    # Dead price_toman UI removed from ae:t:* & ae:te:*
    td_txt, td_kb = await ae.build_tier_detail_view("active")
    _validate_markup(td_kb, max_ae_bytes)
    assert "قیمت پلن" not in td_txt and "ae:te:active:price" not in str(td_kb)
    assert "تایید ادمین" in str(td_kb)

    assert max_ae_bytes[0] <= 64
    print(f"  ✓ test_admin_point_lock_and_price_ui (max ae bytes: {max_ae_bytes[0]})")


# ═══════════════════════════════════════════════════
# 2. User Profile Upgrade, Point Shop & Referral Hub
# ═══════════════════════════════════════════════════


async def test_user_profile_upgrade_shop_and_referral():
    await _reset_fresh_db()
    await db.create_user(42, "Admin", "adm")
    # Note: telegram_id (777001) != db_user_id (will be 2) — verify referral link uses User.id PK!
    usr = await db.create_user(777001, "پروفایل <A>", "puser")
    uid = usr["id"]
    assert uid != 777001
    max_up_bytes = [0]

    # Missing user fails safely on all up:* callbacks
    for up_cb in ("up:upg", "up:upgc", "up:shop", "up:buy:dice", "up:buyc:dice", "up:ref"):
        q_miss = _FakeQuery(up_cb, 999888)
        await user_profile.cb_user_profile_actions(_cb_upd(q_miss), _Ctx())
        assert q_miss.answers[-1] == ("ابتدا ربات را با /start راه‌اندازی کنید.", True)

    # Starter user with 0 pts -> profile_kb hides up:upg, always keeps up:shop (AI token sink) & up:ref
    txt0, kb0 = await user_profile.render_user_profile_for_user(
        SimpleNamespace(id=777001, first_name="پروفایل <A>"), usr
    )
    _validate_markup(kb0, max_up_bytes)
    assert "up:upg" not in str(kb0) and "up:shop" in str(kb0) and "up:ref" in str(kb0)
    assert "تاس" not in txt0  # clean baseline

    # Point-lock ONLY 1 Tier-1 feature ('translate', 40 pts) + 1 Tier-2 feature ('save_from_link', 30 pts)
    await db.set_global_feature_point_lock("typing_animation", False)
    await db.set_global_feature_point_lock("translate", True, 40)
    await db.set_global_feature_point_lock("save_from_link", True, 30)
    # Give user 7150 pts (eligible for 'active' upgrade at 7000 pts AND purchasable 'translate' at 40 pts)
    await loyalty.adjust_user_loyalty_points(uid, 7150)

    u_cur = await db.get_user_by_id(uid)
    _, kb1 = await user_profile.render_user_profile_for_user(
        SimpleNamespace(id=777001, first_name="پروفایل <A>"), u_cur
    )
    _validate_markup(kb1, max_up_bytes)
    kb1_btns = {b.callback_data: b for row in kb1.inline_keyboard for b in row}
    assert "up:upg" in kb1_btns and kb1_btns["up:upg"].to_dict().get("style") == "success"
    assert "up:shop" in kb1_btns and "(1)" in kb1_btns["up:shop"].text  # ONLY translate, NOT save_from_link!

    # Point Shop (up:shop): shows translate ONLY, NEVER higher-tier save_from_link or emoji_id!
    q_shop = _FakeQuery("up:shop", 777001)
    await user_profile.cb_user_profile_actions(_cb_upd(q_shop), _Ctx())
    shop_txt, shop_kb, _ = q_shop.edits[-1]
    _validate_markup(shop_kb, max_up_bytes)
    assert "up:buy:translate" in str(shop_kb)
    assert "up:buy:save_from_link" not in str(shop_kb) and "emoji_id" not in str(shop_kb)
    assert "7,150" in shop_txt

    # Stale/ineligible up:buy:save_from_link rejected safely without crashing
    q_stale_buy = _FakeQuery("up:buy:save_from_link", 777001)
    await user_profile.cb_user_profile_actions(_cb_upd(q_stale_buy), _Ctx())
    assert q_stale_buy.answers[-1][1] is True

    # Confirm & buy 'translate' -> deducts 40 pts (7150 -> 7110), unlocks translate immediately
    q_buy = _FakeQuery("up:buy:translate", 777001)
    await user_profile.cb_user_profile_actions(_cb_upd(q_buy), _Ctx())
    assert "up:buyc:translate" in str(q_buy.edits[-1][1])

    q_buyc = _FakeQuery("up:buyc:translate", 777001)
    await user_profile.cb_user_profile_actions(_cb_upd(q_buyc), _Ctx())
    assert "7,110" in q_buyc.edits[-1][0]
    assert await entitlements.is_feature_allowed(uid, "translate") is True
    assert (await db.get_user_by_id(uid))["loyalty_points"] == 7110

    # Upgrade flow: requires_admin_approval=True -> pending, reserves 7000 pts (7110 -> 110),
    # notifies admin even if admin DM fails!
    bot_fail_admin = _FakeBot(fail_tg_ids={42})
    q_upg = _FakeQuery("up:upg", 777001)
    await user_profile.cb_user_profile_actions(_cb_upd(q_upg), _Ctx(bot=bot_fail_admin))
    assert "7,000" in q_upg.edits[-1][0] and "up:upgc" in str(q_upg.edits[-1][1])

    q_upgc = _FakeQuery("up:upgc", 777001)
    await user_profile.cb_user_profile_actions(_cb_upd(q_upgc), _Ctx(bot=bot_fail_admin))
    assert "رزرو" in q_upgc.edits[-1][0] and "7,000" in q_upgc.edits[-1][0]
    assert (await db.get_user_by_id(uid))["loyalty_points"] == 110

    # Profile card now displays reserved points & hides up:upg
    prof_pend_txt, prof_pend_kb = await user_profile.render_user_profile_for_user(
        SimpleNamespace(id=777001, first_name="پروفایل <A>"), await db.get_user_by_id(uid)
    )
    assert "7,000 سکه رزرو شده" in prof_pend_txt and "up:upg" not in str(prof_pend_kb)

    # Admin DM succeeds on fresh user with requires_admin_approval=True
    usr2 = await db.create_user(777002, "Up2", "up2")
    await loyalty.adjust_user_loyalty_points(usr2["id"], 7100)
    bot_ok = _FakeBot()
    await user_profile.cb_user_profile_actions(_cb_upd(_FakeQuery("up:upgc", 777002)), _Ctx(bot=bot_ok))
    assert any(m["chat_id"] == 42 and "درخواست ارتقای سطح جدید" in m["text"] for m in bot_ok.sent)

    # Instant self-upgrade when requires_admin_approval=False -> celebration with newly unlocked features
    await db.update_tier_config("active", requires_admin_approval=False)
    usr3 = await db.create_user(777003, "AutoUp", "aup")
    await loyalty.adjust_user_loyalty_points(usr3["id"], 7100)
    q_auto = _FakeQuery("up:upgc", 777003)
    await user_profile.cb_user_profile_actions(_cb_upd(q_auto), _Ctx(bot=bot_ok))
    auto_txt = q_auto.edits[-1][0]
    assert "تبریک" in auto_txt and "فعال" in auto_txt and "ساعت کنار اسم" in auto_txt and "+3 توکن" in auto_txt

    # Referral Hub (up:ref): uses canonical User.id (NOT telegram_id), shows live referral_points & share URL
    await loyalty.set_loyalty_rule("referral_points", 25)
    q_ref = _FakeQuery("up:ref", 777001)
    await user_profile.cb_user_profile_actions(_cb_upd(q_ref), _Ctx(bot=bot_ok))
    ref_txt, ref_kb, _ = q_ref.edits[-1]
    _validate_markup(ref_kb, max_up_bytes)
    pub_id = (await db.get_user_by_id(uid))["public_id"]
    assert f"https://t.me/SelfBotProHelperBot?start=ref_{pub_id}" in ref_txt
    assert f"ref_{777001}" not in ref_txt
    assert "25 سکه" in ref_txt
    share_btns = [b for row in ref_kb.inline_keyboard for b in row if b.url]
    assert len(share_btns) == 1 and "t.me/share/url" in share_btns[0].url
    assert share_btns[0].to_dict().get("style") == "success"

    assert max_up_bytes[0] <= 64
    print(f"  ✓ test_user_profile_upgrade_shop_and_referral (max up bytes: {max_up_bytes[0]})")


# ═══════════════════════════════════════════════════
# 3. User Panel Cleanup, Admin Leaks & Onboarding
# ═══════════════════════════════════════════════════


async def test_user_panel_cleanup_and_admin_leak_audit():
    await _reset_fresh_db()
    await db.create_user(42, "Admin", "adm")
    usr = await db.create_user(777010, "Plain", "plain")
    uid = usr["id"]

    # Non-admin main_menu_kb hides 'status' AND hides 'admin', while Admin sees 'admin'
    all_keys = frozenset(FEATURES)
    kb_user_str = str(keyboards_mod.main_menu_kb(True, is_admin=False, allowed_features=all_keys))
    assert "'status'" not in kb_user_str and "📊 وضعیت" not in kb_user_str
    assert "'admin'" not in kb_user_str and "🛠 پنل ادمین" not in kb_user_str

    kb_adm_str = str(keyboards_mod.main_menu_kb(True, is_admin=True, allowed_features=all_keys))
    assert "🛠 پنل ادمین" in kb_adm_str and "'status'" not in kb_adm_str

    # Zero admin-command leaks across user texts, onboarding, help sections & commands
    eff_full = await entitlements.get_effective_features(uid)
    ob0, _ = await ob.render_onboarding_step(SimpleNamespace(id=777010, first_name="کاربر"), usr, 0)
    ob1, _ = await ob.render_onboarding_step(SimpleNamespace(id=777010, first_name="کاربر"), usr, 1)
    assert "۷ روز تست رایگان" in ob0
    assert "مخفی" in ob1 or "پیشرفته‌تر" in ob1

    non_admin_blobs = [
        ob0,
        ob1,
        help_content.MAIN_TEXT,
        help_content.text_index_for_user(all_keys, is_admin=False),
        help_content.section_text_for_user("commands", all_keys, is_admin=False),
        help_content.section_text_for_user("ai", all_keys, is_admin=False),
        FA_TEXTS["welcome"],
        FA_TEXTS["no_subscription"],
        FA_TEXTS["panel_title"],
    ]
    for blob in non_admin_blobs:
        low = blob.lower()
        for forbidden in ("/admin", "/activate", "/users", "دسترسی ادمین", "پنل مدیریت", "با ادمین تماس"):
            assert forbidden not in low, f"Admin leak {forbidden!r} found in {blob[:80]!r}"

    # main.py sets BotCommandScopeDefault without admin commands
    main_src = (ROOT / "main.py").read_text(encoding="utf-8")
    assert "BotCommandScopeDefault" in main_src and "BotCommandScopeChat" in main_src
    print("  ✓ test_user_panel_cleanup_and_admin_leak_audit")


async def _main():
    try:
        await test_admin_point_lock_and_price_ui()
        await test_user_profile_upgrade_shop_and_referral()
        await test_user_panel_cleanup_and_admin_leak_audit()
        print("ALL PHASE 6B UI & CLEANUP TESTS PASSED")
    finally:
        await db.close_db()


if __name__ == "__main__":
    asyncio.run(_main())
