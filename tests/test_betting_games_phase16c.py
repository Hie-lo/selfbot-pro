"""
تست‌های جامع فاز 16C:
  • موتور خالص بالا یا پایین (حساب گویا بدون خطای اعشار، اکشن‌های لبه A/K، سقف ۱۲ مرحله/سود، کش‌اوت صفر-مرحله ممنوع)
  • موتور خالص پل شیشه‌ای (ضریب ۹۳٪ × ۲^k بدون خطای اعشار، تساوی/باخت، کش‌اوت خودکار سقف)
  • جریان کامل E2E هر دو بازی روی Escrow اتمیک فاز 16A با query.message=None
  • گارد دابل‌تپ شماره‌ی مرحله، گارد دستکاری اکشن، Break-even (game_won=False)، ریکاوری ری‌استارت، و جلسه روح
  • نمایش نام‌های فارسی بازی‌ها در «پروفایل من» و بهداشت کامل Phase 17 (HTMLParser، RTL BiDi، توست تک‌بار <= ۲۰۰ بایت، callback <= ۶۴ بایت)
"""

from __future__ import annotations

import os
import tempfile
from datetime import timedelta
from types import SimpleNamespace

import pytest

_TMP_DIR = tempfile.mkdtemp(prefix="selfbot_phase16c_")
_DB_FILE = os.path.join(_TMP_DIR, "test_phase16c.db")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_FILE}"
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("SESSION_SECRET_KEY", "test_secret_key_for_ci_32_bytes_min")

from sqlalchemy import func, select, update  # noqa: E402

from bot import inline_games as ig_mod  # noqa: E402
from bot import user_profile as up_mod  # noqa: E402
from core import betting_engine as be, entitlements, games_engine as ge, loyalty, missions, runtime  # noqa: E402
from core.betting_engine import build_stake_picker_card, get_bet_tier_policy  # noqa: E402
from core.economy_config import tehran_day_key  # noqa: E402
from core.games_engine import (  # noqa: E402
    GLASS_BRIDGE_MAX_STEPS,
    HILO_MAX_STEPS,
    GlassBridgeGame,
    HiLoGame,
    calc_glass_bridge_payout,
    get_bridge_game,
    get_hilo_game,
    hilo_winning_ranks_count,
    register_bridge_game,
    register_hilo_game,
    unregister_bridge_game,
    unregister_hilo_game,
    valid_hilo_actions,
)
from database import db  # noqa: E402
from database.models import BettingSession, User, UserGameStat  # noqa: E402
from tests.test_ui_hygiene_phase17 import (  # noqa: E402
    ANY_HTML_TAG_RE,
    UNSUPPORTED_HTML_RE,
    _assert_rtl_safe,
    _assert_valid_telegram_html,
    _first_strong_bidi,
)


class _FakeInlineQuery:
    def __init__(self, query_text: str, user_id: int, first_name: str = "بازیکن") -> None:
        self.query = query_text
        self.from_user = SimpleNamespace(id=user_id, first_name=first_name, username="hl_usr")
        self.results = None
        self.kwargs = None

    async def answer(self, results, **kwargs) -> None:
        self.results = list(results)
        self.kwargs = kwargs


class _FakeQuery:
    def __init__(
        self,
        data: str,
        user_id: int,
        *,
        first_name: str = "Nima <Pro> & Co",
        inline_message_id: str = "imid_16c",
    ) -> None:
        self.data = data
        self.from_user = SimpleNamespace(id=user_id, first_name=first_name, username="p_16c")
        self.message = None
        self.inline_message_id = inline_message_id
        self.answers: list[tuple[str | None, bool]] = []
        self.edits: list[tuple[str, object]] = []

    async def answer(self, text: str | None = None, show_alert: bool = False) -> None:
        self.answers.append((text, bool(show_alert)))

    async def edit_message_text(self, text: str, reply_markup=None, **_kwargs) -> None:
        self.edits.append((text, reply_markup))


class _Ctx:
    def __init__(self) -> None:
        self.bot = SimpleNamespace(username="selfer_pro_bot")
        self.user_data: dict = {}


@pytest.fixture(autouse=True)
async def _isolate_db_and_ram():
    orig_dsn = db.DB_DSN
    orig_bot_uname = runtime.bot_username
    await db.close_db()
    db.DB_DSN = f"sqlite+aiosqlite:///{_DB_FILE}"
    yield
    ge.clear_all_games()
    be._SESSION_LOCKS.clear()
    entitlements.invalidate_all()
    runtime.bot_username = orig_bot_uname
    await db.close_db()
    for p in (_DB_FILE, f"{_DB_FILE}-wal", f"{_DB_FILE}-shm"):
        if os.path.exists(p):
            os.remove(p)
    db.DB_DSN = orig_dsn


async def _reset_fresh_db() -> None:
    ge.clear_all_games()
    be._SESSION_LOCKS.clear()
    entitlements.invalidate_all()
    await db.close_db()
    db.DB_DSN = f"sqlite+aiosqlite:///{_DB_FILE}"
    for p in (_DB_FILE, f"{_DB_FILE}-wal", f"{_DB_FILE}-shm"):
        if os.path.exists(p):
            os.remove(p)
    await db.init_db()


def _assert_hygiene(text: str, reply_markup, answers: list[tuple[str | None, bool]] | None = None, label: str = "16c") -> None:
    assert not UNSUPPORTED_HTML_RE.search(text), f"{label}: Unsupported HTML: {text}"
    _assert_valid_telegram_html(text, label)
    _assert_rtl_safe(text, label)
    if reply_markup is not None:
        for row in reply_markup.inline_keyboard:
            for btn in row:
                btxt = btn.text or ""
                assert not ANY_HTML_TAG_RE.search(btxt), f"{label}: HTML in button: {btxt}"
                if any("\u0600" <= ch <= "\u06FF" for ch in btxt):
                    assert _first_strong_bidi(btxt) != "L", f"{label}: button LTR flip: {btxt!r}"
                if btn.callback_data:
                    assert len(btn.callback_data.encode("utf-8")) <= 64, (
                        f"{label}: Callback > 64B: {btn.callback_data}"
                    )
    if answers is not None:
        assert len(answers) == 1, f"{label}: Expected exactly 1 query.answer, got {len(answers)}"
        txt = answers[0][0] or ""
        assert len(txt) <= 200, f"{label}: Toast too long ({len(txt)}): {txt}"
        assert not ANY_HTML_TAG_RE.search(txt), f"{label}: HTML in toast: {txt}"


def _pick_first_stake_cb(kb) -> str:
    for row in kb.inline_keyboard:
        for btn in row:
            if btn.callback_data and btn.callback_data.startswith("bet:st:"):
                return btn.callback_data
    raise AssertionError("No bet:st callback button found")


def _extract_cbs(kb, prefix: str) -> list[str]:
    out = []
    for row in kb.inline_keyboard:
        for btn in row:
            if btn.callback_data and btn.callback_data.startswith(prefix):
                out.append(btn.callback_data)
    return out


# ═══════════════════════════════════════════════════
# 1. Pure Math & Engine Invariants
# ═══════════════════════════════════════════════════


def test_hilo_pure_engine_math_and_edges() -> None:
    assert valid_hilo_actions(1) == ("hi", "eq")
    assert valid_hilo_actions(13) == ("lo", "eq")
    assert valid_hilo_actions(7) == ("hi", "lo")
    assert hilo_winning_ranks_count(1, "hi") == 12
    assert hilo_winning_ranks_count(1, "eq") == 1
    assert hilo_winning_ranks_count(7, "hi") == 6
    assert hilo_winning_ranks_count(7, "lo") == 6

    with pytest.raises(ValueError):
        hilo_winning_ranks_count(1, "lo")
    with pytest.raises(ValueError):
        hilo_winning_ranks_count(13, "hi")

    g = HiLoGame(
        session_id=101,
        host_user_id=1,
        host_name="Tester",
        base_stake=100,
        max_payout_cap=10_000,
        current_card=(7, "♠"),
    )
    assert g.cashout() == 0  # ممنوعیت کش‌اوت در مرحله ۰
    assert g.preview_next_payout("hi") == (100 * 93 * 13) // (100 * 6)  # 201
    assert g.guess("eq")[1] == "invalid"  # روی کارت ۷ مجاز نیست

    # حدس درست ۷ -> K
    ok, kind, ended = g.guess("hi", drawn_card=(13, "♥"))
    assert ok and kind == "survived" and not ended
    assert g.steps == 1 and g.current_payout == 201

    # حدس درست مساوی روی K (۱۲.۰۹x)
    exp_eq_pay = min(10_000, (100 * 93 * 13 * 13) // (100 * 6 * 1))
    assert g.preview_next_payout("eq") == exp_eq_pay
    ok2, kind2, ended2 = g.guess("eq", drawn_card=(13, "♦"))
    assert ok2 and kind2 == "survived" and not ended2
    assert g.steps == 2 and g.current_payout == exp_eq_pay

    # کش‌اوت موفق
    paid = g.cashout()
    assert paid == exp_eq_pay and g.finished and g.cashed_out

    # تساوی در hi/lo باعث باخت می‌شود
    g_tie = HiLoGame(
        session_id=102,
        host_user_id=1,
        host_name="Tester",
        base_stake=50,
        max_payout_cap=5000,
        current_card=(5, "♣"),
    )
    ok_t, kind_t, ended_t = g_tie.guess("hi", drawn_card=(5, "♦"))
    assert (not ok_t) and kind_t == "busted" and ended_t and g_tie.busted and g_tie.payout == 0

    # تکمیل خودکار در سقف مراحل ۱۲
    g_max = HiLoGame(
        session_id=103,
        host_user_id=1,
        host_name="Tester",
        base_stake=10,
        max_payout_cap=10_000_000,
        current_card=(1, "♠"),
    )
    for step_idx in range(HILO_MAX_STEPS):
        nxt_r = 2 if (step_idx % 2 == 0) else 1
        act = "hi" if g_max.current_rank == 1 else "lo"
        ok_m, kind_m, ended_m = g_max.guess(act, drawn_card=(nxt_r, "♥"))
        assert ok_m
        if step_idx == HILO_MAX_STEPS - 1:
            assert ended_m and kind_m == "auto_cashout" and g_max.cashed_out
        else:
            assert not ended_m and kind_m == "survived"

    # Break-even روی شرط ۵ سکه + A -> hi (w=12): (5 * 93 * 13)//(100 * 12) == 5
    g_be = HiLoGame(
        session_id=104,
        host_user_id=1,
        host_name="Tester",
        base_stake=5,
        max_payout_cap=500,
        current_card=(1, "♣"),
    )
    ok_be, _, _ = g_be.guess("hi", drawn_card=(2, "♠"))
    assert ok_be and g_be.current_payout == 5


def test_glass_bridge_pure_engine_math_and_edges() -> None:
    assert calc_glass_bridge_payout(100, 0, 100_000) == 0
    assert calc_glass_bridge_payout(100, 1, 100_000) == 186
    assert calc_glass_bridge_payout(100, 2, 100_000) == 372
    assert calc_glass_bridge_payout(100, 8, 100_000) == (100 * 93 * 256) // 100

    g = GlassBridgeGame(
        session_id=201,
        host_user_id=1,
        host_name="Bridge",
        base_stake=100,
        max_payout_cap=500,
        safe_path=("l", "r", "l", "r", "l", "r", "l", "r"),
    )
    assert g.cashout() == 0
    assert g.step("x") == (False, "invalid", False)

    ok1, k1, e1 = g.step("l")
    assert ok1 and k1 == "survived" and not e1 and g.steps == 1 and g.current_payout == 186
    ok2, k2, e2 = g.step("r")
    assert ok2 and k2 == "survived" and not e2 and g.steps == 2 and g.current_payout == 372
    # پله ۳ به سقف ۵۰۰ می‌رسد و auto_cashout می‌شود
    ok3, k3, e3 = g.step("l")
    assert ok3 and k3 == "auto_cashout" and e3 and g.cashed_out and g.payout == 500

    # برخورد به شیشه سست
    g_boom = GlassBridgeGame(
        session_id=202,
        host_user_id=1,
        host_name="Bridge",
        base_stake=50,
        max_payout_cap=5000,
        safe_path=("r",) * GLASS_BRIDGE_MAX_STEPS,
    )
    ok_b, k_b, e_b = g_boom.step("l")
    assert (not ok_b) and k_b == "busted" and e_b and g_boom.busted and g_boom.payout == 0


# ═══════════════════════════════════════════════════
# 2. Full Inline E2E, Escrow, Missions & Profile
# ═══════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_phase16c_inline_query_e2e_hilo_and_bridge() -> None:
    await _reset_fresh_db()
    runtime.bot_username = "selfer_pro_bot"

    # کاربر ثبت‌نام‌نشده -> فقط کارت ثبت‌نام، بدون ساخت سشن در DB
    iq_guest = _FakeInlineQuery("بالا", 88801, first_name="Guest")
    await ig_mod.inline_game_query(SimpleNamespace(inline_query=iq_guest), _Ctx())
    assert iq_guest.results is not None and len(iq_guest.results) == 1
    assert iq_guest.kwargs == {"cache_time": 0, "is_personal": True}

    u = await db.create_user(5501, "Nima <Pro> & Co", "nima_hl")
    async with db._session_factory() as s:
        await s.execute(
            update(User)
            .where(User.id == u["id"])
            .values(loyalty_points=500, tier_slug="loyal", gender="m")
        )
        await s.commit()

    # جستجوی کلمه کلیدی بالا و پل
    iq_hl = _FakeInlineQuery("بالا", 5501, first_name="Nima")
    await ig_mod.inline_game_query(SimpleNamespace(inline_query=iq_hl), _Ctx())
    assert iq_hl.results and any("بالا یا پایین" in r.title for r in iq_hl.results)
    assert iq_hl.kwargs == {"cache_time": 0, "is_personal": True}
    for r in iq_hl.results:
        _assert_hygiene(r.input_message_content.message_text, r.reply_markup)

    iq_br = _FakeInlineQuery("پل", 5501, first_name="Nima")
    await ig_mod.inline_game_query(SimpleNamespace(inline_query=iq_br), _Ctx())
    assert iq_br.results and any("پل شیشه‌ای" in r.title for r in iq_br.results)
    for r in iq_br.results:
        _assert_hygiene(r.input_message_content.message_text, r.reply_markup)

    # صفر ردیف BettingSession هنگام inline_query
    async with db._session_factory() as s:
        cnt0 = (await s.execute(select(func.count(BettingSession.id)))).scalar_one()
    assert cnt0 == 0

    # --- A) بازی کامل Hi-Lo + Double-Tap Step Guard + Tampered Action + Cashout ---
    _, kb_pick_hl = build_stake_picker_card(
        "hilo", "بالا یا پایین", await db.get_user(5501), bot_username="selfer_pro_bot"
    )
    st_cb_hl = _pick_first_stake_cb(kb_pick_hl)
    amt_hl = int(st_cb_hl.split(":")[-1])
    q_start = _FakeQuery(st_cb_hl, 5501)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_start), _Ctx())
    _assert_hygiene(q_start.edits[0][0], q_start.edits[0][1], q_start.answers)
    assert (await db.get_user(5501))["loyalty_points"] == 500 - amt_hl

    # شناسایی sid و تنظیم کارت کنترل‌شده روی Ace (رتبه 1) برای تست دستکاری و برد قطعی
    hl_cbs = _extract_cbs(q_start.edits[0][1], "bet:hl:")
    sid_hl = int(hl_cbs[0].split(":")[3])
    g_hl = get_hilo_game(sid_hl)
    assert g_hl is not None
    g_hl.current_card = (1, "♠")
    g_hl.history = [(1, "♠")]

    # دستکاری اکشن نامعتبر lo روی آس -> رد می‌شود بدون تغییر مرحله
    q_tamper = _FakeQuery(f"bet:hl:lo:{sid_hl}:0", 5501)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_tamper), _Ctx())
    assert "مجاز نیست" in (q_tamper.answers[0][0] or "") and q_tamper.answers[0][1] is True
    assert g_hl.steps == 0

    # کش‌اوت زودهنگام مرحله ۰ -> رد
    q_early_co = _FakeQuery(f"bet:hl:co:{sid_hl}:0", 5501)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_early_co), _Ctx())
    assert q_early_co.answers[0][1] is True and g_hl.steps == 0

    # مرحله ۰ -> حدس درست hi (احتمال برد: اول رندر جدید و سپس ارسال مجدد کلیک قدیمی step=0!)
    orig_rng_randint = ge._RNG.randint
    try:
        ge._RNG.randint = lambda _a, _b: 10  # همیشه 10 > 1 بکشد
        q_hi = _FakeQuery(f"bet:hl:hi:{sid_hl}:0", 5501)
        await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_hi), _Ctx())
    finally:
        ge._RNG.randint = orig_rng_randint
    _assert_hygiene(q_hi.edits[0][0], q_hi.edits[0][1], q_hi.answers)
    assert g_hl.steps == 1

    # دابل‌تپ با همان callback قدیمی step=0 -> بدون خطا و بدون پیشروی دوباره!
    q_dbl_tap = _FakeQuery(f"bet:hl:hi:{sid_hl}:0", 5501)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_dbl_tap), _Ctx())
    assert "قبلاً ثبت شده" in (q_dbl_tap.answers[0][0] or "") and q_dbl_tap.edits == []
    assert g_hl.steps == 1

    # کش‌اوت در مرحله ۱ (step=1)
    expected_pay_hl = g_hl.current_payout
    q_co_hl = _FakeQuery(f"bet:hl:co:{sid_hl}:1", 5501)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_co_hl), _Ctx())
    _assert_hygiene(q_co_hl.edits[0][0], q_co_hl.edits[0][1], q_co_hl.answers)
    assert get_hilo_game(sid_hl) is None
    assert (await db.get_user(5501))["loyalty_points"] == 500 - amt_hl + expected_pay_hl

    # ریمچ توسط غیرسازنده ممنوع؛ توسط سازنده بدون نوشتن در DB
    q_other_new = _FakeQuery("bet:hl:new:5501", 99999)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_other_new), _Ctx())
    assert q_other_new.answers[0][1] is True

    async with db._session_factory() as s:
        before_rematch_cnt = (await s.execute(select(func.count(BettingSession.id)))).scalar_one()
    q_new_hl = _FakeQuery("bet:hl:new:5501", 5501)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_new_hl), _Ctx())
    _assert_hygiene(q_new_hl.edits[0][0], q_new_hl.edits[0][1], q_new_hl.answers)
    async with db._session_factory() as s:
        after_rematch_cnt = (await s.execute(select(func.count(BettingSession.id)))).scalar_one()
    assert after_rematch_cnt == before_rematch_cnt

    # --- B) بازی کامل Glass Bridge (۱ پله امن + باخت در پله دوم + بررسی متن چپ/راست RTL) ---
    _, kb_pick_br = build_stake_picker_card(
        "bridge", "پل شیشه‌ای", await db.get_user(5501), bot_username="selfer_pro_bot"
    )
    st_cb_br = _pick_first_stake_cb(kb_pick_br)
    amt_br = int(st_cb_br.split(":")[-1])
    bal_pre_br = (await db.get_user(5501))["loyalty_points"]

    q_br_st = _FakeQuery(st_cb_br, 5501)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_br_st), _Ctx())
    _assert_hygiene(q_br_st.edits[0][0], q_br_st.edits[0][1], q_br_st.answers)
    br_cbs = _extract_cbs(q_br_st.edits[0][1], "bet:br:")
    sid_br = int(br_cbs[0].split(":")[3])
    g_br = get_bridge_game(sid_br)
    assert g_br is not None
    g_br.safe_path = ("l", "r", "l", "r", "l", "r", "l", "r")

    q_br_1 = _FakeQuery(f"bet:br:l:{sid_br}:0", 5501)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_br_1), _Ctx())
    _assert_hygiene(q_br_1.edits[0][0], q_br_1.edits[0][1], q_br_1.answers)
    assert "پله 1: ✅ چپ" in q_br_1.edits[0][0]
    assert "پله 2: ❓ نوبت تو" in q_br_1.edits[0][0]

    # دابل‌تپ روی step=0 در پل شیشه‌ای
    q_br_dup = _FakeQuery(f"bet:br:r:{sid_br}:0", 5501)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_br_dup), _Ctx())
    assert "قبلاً ثبت شده" in (q_br_dup.answers[0][0] or "") and q_br_dup.edits == []

    # انتخاب اشتباه روی پله ۲ (l وقتی امن r است) -> باخت کامل
    q_br_boom = _FakeQuery(f"bet:br:l:{sid_br}:1", 5501)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_br_boom), _Ctx())
    _assert_hygiene(q_br_boom.edits[0][0], q_br_boom.edits[0][1], q_br_boom.answers)
    assert "پله 2: 💥 چپ (امن: راست)" in q_br_boom.edits[0][0]
    assert get_bridge_game(sid_br) is None
    assert (await db.get_user(5501))["loyalty_points"] == bal_pre_br - amt_br

    # --- C) بررسی آمار و نام‌های فارسی در «پروفایل من» ---
    async with db._session_factory() as s:
        stat_rows = (
            await s.execute(select(UserGameStat).where(UserGameStat.user_id == u["id"]))
        ).scalars().all()
    assert {r.game_key for r in stat_rows} >= {"hilo", "bridge"}
    prof_txt, _ = await up_mod.render_user_profile_for_user(
        SimpleNamespace(id=5501, first_name="Nima"),
        await db.get_user_by_id(u["id"]),
    )
    assert "📈 بالا یا پایین" in prof_txt and "🌉 پل شیشه‌ای" in prof_txt


@pytest.mark.asyncio
async def test_phase16c_breakeven_no_win_mission_ghost_and_recovery() -> None:
    await _reset_fresh_db()
    runtime.bot_username = "selfer_pro_bot"

    u = await db.create_user(6601, "BreakEven", "be_usr")
    async with db._session_factory() as s:
        await s.execute(
            update(User)
            .where(User.id == u["id"])
            .values(loyalty_points=500, tier_slug="starter")
        )
        await s.commit()

    # ۱) Break-even: bet=5 -> payout=5 در HiLo (game_won باید False باشد!)
    policy1 = get_bet_tier_policy(1)
    dk = tehran_day_key()
    res = await db.start_pve_betting_session("hl:breakeven1", "hilo", 6601, 5, policy1, dk)
    assert res["ok"]
    sid_be = int(res["session"]["id"])
    g_be = register_hilo_game(
        HiLoGame(
            session_id=sid_be,
            host_user_id=6601,
            host_name="BreakEven",
            base_stake=5,
            max_payout_cap=policy1.max_payout_per_game,
            current_card=(1, "♠"),
        )
    )
    orig_randint = ge._RNG.randint
    try:
        ge._RNG.randint = lambda _a, _b: 2
        q_step = _FakeQuery(f"bet:hl:hi:{sid_be}:0", 6601)
        await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_step), _Ctx())
    finally:
        ge._RNG.randint = orig_randint
    assert g_be.current_payout == 5

    q_co = _FakeQuery(f"bet:hl:co:{sid_be}:1", 6601)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_co), _Ctx())
    _assert_hygiene(q_co.edits[0][0], q_co.edits[0][1], q_co.answers)
    assert (await db.get_user(6601))["loyalty_points"] == 500

    snap = await missions.get_user_missions_snapshot(6601)
    by_key = {m["key"]: m for m in snap["daily"]}
    assert by_key["daily_play_2"]["progress"] == 1
    assert by_key["daily_win_1"]["progress"] == 0  # break-even نباید برد حساب شود!

    # ۲) گارد جلسه روح (وقتی DB دیگر active نیست)
    res_g = await db.start_pve_betting_session("br:ghost1", "bridge", 6601, 5, policy1, dk)
    sid_g = int(res_g["session"]["id"])
    g_ghost = register_bridge_game(
        GlassBridgeGame(
            session_id=sid_g,
            host_user_id=6601,
            host_name="BreakEven",
            base_stake=5,
            max_payout_cap=policy1.max_payout_per_game,
            safe_path=("l",) * GLASS_BRIDGE_MAX_STEPS,
        )
    )
    async with db._session_factory() as s:
        await s.execute(
            update(BettingSession)
            .where(BettingSession.id == sid_g)
            .values(status="forfeited")
        )
        await s.commit()
    q_ghost = _FakeQuery(f"bet:br:l:{sid_g}:0", 6601)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_ghost), _Ctx())
    assert "مهلت" in (q_ghost.answers[0][0] or "") and q_ghost.answers[0][1] is True
    assert get_bridge_game(sid_g) is None and g_ghost.settled

    # ۳) ریکاوری سشن رهاشده هنگام ری‌استارت
    bal_before_rec = (await db.get_user(6601))["loyalty_points"]
    res_rec = await db.start_pve_betting_session("hl:orphan1", "hilo", 6601, 10, policy1, dk)
    assert res_rec["ok"]
    assert (await db.get_user(6601))["loyalty_points"] == bal_before_rec - 10
    stats = await db.recover_interrupted_betting_sessions()
    assert stats["refunded_sessions"] == 1 and stats["refunded_coins"] == 10
    assert (await db.get_user(6601))["loyalty_points"] == bal_before_rec

    # ۴) Callback byte-limit با شناسه‌های ۱۲ رقمی
    g_big = HiLoGame(
        session_id=999_999_999_999,
        host_user_id=999_999_999_999,
        host_name="MaxId",
        base_stake=100,
        max_payout_cap=10_000,
        current_card=(1, "♠"),
        steps=HILO_MAX_STEPS,
    )
    _, kb_hl_big = ig_mod.render_hilo_card(g_big)
    _assert_hygiene("📈 تست", kb_hl_big)
    g_br_big = GlassBridgeGame(
        session_id=999_999_999_999,
        host_user_id=999_999_999_999,
        host_name="MaxId",
        base_stake=100,
        max_payout_cap=10_000,
        safe_path=("l",) * GLASS_BRIDGE_MAX_STEPS,
        steps=1,
    )
    _, kb_br_big = ig_mod.render_bridge_card(g_br_big)
    _assert_hygiene("🌉 تست", kb_br_big)
