"""
تست‌های جامع فاز 16D (PvP شرطی + جاروبگر خودکار):
  • موتورهای خالص پنالتی (ضربات هم‌زمان، ناک‌اوت زودهنگام، مرگ ناگهانی زوج، تساوی ۱۶ ضربه، ضداسنایپ ۶۰/۱۵ ثانیه)
    و رولت روسی (۶ خشاب تضمین‌شده، رپ ایمن اندیس آخرین بازیکن، بارگذاری مجدد خشاب، تایم‌اوت ۴۵ ثانیه)
  • جریان کامل E2E پنالتی و رولت روی Escrow اتمیک فاز 16A با query.message=None
  • لغو چندنفره، خروج/ورود مجدد، تکمیل خودکار ۶ نفره، گارد جلسه روح، ریکاوری ری‌استارت و تیک جاروبگر ۶۰ ثانیه‌ای
  • بهداشت کامل Phase 17 (HTMLParser، RTL BiDi روی اسامی بلند انگلیسی با <>&، توست تک‌بار <= ۲۰۰ کاراکتر، callback <= ۶۴ بایت)
"""

from __future__ import annotations

import os
import tempfile
from datetime import timedelta
from types import SimpleNamespace

import pytest

_TMP_DIR = tempfile.mkdtemp(prefix="selfbot_phase16d_")
_DB_FILE = os.path.join(_TMP_DIR, "test_phase16d.db")
os.environ.setdefault("DATABASE_URL", f"sqlite+aiosqlite:///{_DB_FILE}")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("SESSION_SECRET_KEY", "test_secret_key_for_ci_32_bytes_min")

from sqlalchemy import func, select, update  # noqa: E402

from bot import inline_games as ig_mod  # noqa: E402
from bot import user_profile as up_mod  # noqa: E402
from core import betting_engine as be  # noqa: E402
from core import entitlements, games_engine as ge, missions, pvp_sweeper, runtime  # noqa: E402
from core.economy_config import tehran_day_key  # noqa: E402
from core.games_engine import (  # noqa: E402
    PENALTY_MAX_TOTAL_KICKS,
    ROULETTE_CHAMBERS,
    PenaltyGame,
    RussianRouletteGame,
    get_penalty_game,
    get_roulette_game,
    register_penalty_game,
    register_roulette_game,
)
from database import db  # noqa: E402
from database.models import (  # noqa: E402
    BettingEntry,
    BettingSession,
    User,
    UserDailyBetStat,
    UserGameStat,
)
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
        self.from_user = SimpleNamespace(id=user_id, first_name=first_name, username="pvp_u")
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
        first_name: str = "Alex <Super> & VeryLongEnglishUsernameForBiDiCheck12345",
        inline_message_id: str = "imid_16d",
    ) -> None:
        self.data = data
        self.from_user = SimpleNamespace(id=user_id, first_name=first_name, username="u16d")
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


def _assert_hygiene(
    text: str,
    reply_markup,
    answers: list[tuple[str | None, bool]] | None = None,
    label: str = "16d",
) -> None:
    assert not UNSUPPORTED_HTML_RE.search(text), f"{label}: unsupported HTML: {text}"
    _assert_valid_telegram_html(text, label)
    _assert_rtl_safe(text, label)
    if reply_markup is not None:
        for row in reply_markup.inline_keyboard:
            for btn in row:
                btxt = btn.text or ""
                assert not ANY_HTML_TAG_RE.search(btxt), f"{label}: HTML in button: {btxt}"
                if any("\u0600" <= ch <= "\u06FF" for ch in btxt):
                    assert _first_strong_bidi(btxt) != "L", f"{label}: LTR button: {btxt!r}"
                if btn.callback_data:
                    assert len(btn.callback_data.encode("utf-8")) <= 64, (
                        f"{label}: callback > 64B: {btn.callback_data!r}"
                    )
    if answers is not None:
        assert len(answers) == 1, f"{label}: expected 1 toast, got {answers}"
        txt = answers[0][0] or ""
        assert len(txt) <= 200, f"{label}: toast > 200 chars: {txt}"
        assert not ANY_HTML_TAG_RE.search(txt), f"{label}: HTML in toast: {txt}"


def _pick_stake_cb(kb, amount: int | None = None) -> str:
    for row in kb.inline_keyboard:
        for btn in row:
            cb = btn.callback_data or ""
            if cb.startswith("bet:st:"):
                if amount is None or cb.endswith(f":{amount}"):
                    return cb
    raise AssertionError(f"No stake callback found for amount={amount}")


async def _mk_player(tg_id: int, name: str, *, coins: int = 500, tier: str = "loyal") -> dict:
    u = await db.create_user(tg_id, name, f"usr_{tg_id}")
    async with db.get_session_factory()() as s:
        await s.execute(
            update(User)
            .where(User.id == u["id"])
            .values(loyalty_points=coins, tier_slug=tier)
        )
        await s.commit()
    return await db.get_user(tg_id)


# ═══════════════════════════════════════════════════
# 1. Pure Engine Tests (Penalty & Russian Roulette)
# ═══════════════════════════════════════════════════


def test_penalty_pure_engine_knockout_sudden_death_draw_and_antisnipe() -> None:
    # start(now) باید kick_started_at را روی now بگذارد نه created_at لابی
    g = PenaltyGame.create_lobby(
        session_id=10,
        host_user_id=101,
        host_name="Host",
        stake=25,
        now_mono=100.0,
    )
    assert g.join(102, "Guest", now_mono=150.0)
    g.start(now_mono=200.0)
    assert g.kick_started_at == 200.0 and g.first_lock_at is None

    # شوت‌زن نباید تا قبل از ثبت جفت لو بدهد؛ ضداسنایپ: ثبت در t=258 => مهلت تا 258+15=273
    ok_w, kind_w = g.submit_pick(101, "l", now_mono=258.0)
    assert ok_w and kind_w == "waiting"
    ok_early, rem = g.timeout_remaining(101, now_mono=265.0)
    assert (not ok_early) and rem == 8
    ok_done, rem0 = g.timeout_remaining(101, now_mono=273.0)
    assert ok_done and rem0 == 0

    # ناک‌اوت زودهنگام ۲-۰ پس از ۴ ضربه:
    # P0 گل (1-0), P1 مهار (1-0), P0 گل (2-0), P1 مهار (2-0 -> دیگر نمی‌رسد!)
    g2 = PenaltyGame.create_lobby(session_id=11, host_user_id=1, host_name="A", stake=10, now_mono=0.0)
    g2.join(2, "B", now_mono=1.0)
    g2.start(now_mono=2.0)
    seq_ko = [
        ("l", "r"),  # kick 0: A scores (1-0)
        ("l", "l"),  # kick 1: B saved (1-0)
        ("c", "r"),  # kick 2: A scores (2-0)
        ("r", "r"),  # kick 3: B saved (2-0, only 1 kick left for B -> KO!)
    ]
    for idx, (sp, kp) in enumerate(seq_ko):
        sh, kp_id = g2.current_shooter_id, g2.current_keeper_id
        assert g2.submit_pick(sh, sp, now_mono=10.0 + idx) == (True, "waiting")
        res = g2.submit_pick(kp_id, kp, now_mono=11.0 + idx)
        if idx < 3:
            assert res == (True, "resolved")
        else:
            assert res == (True, "finished")
    assert g2.winner_id == 1 and g2.score == [2, 0]

    # مرگ ناگهانی: ضربه فرد ۷ نباید بازی را تمام کند و P1 فرصت جبران دارد؛ ۱۶ ضربه -> draw_refund
    g3 = PenaltyGame.create_lobby(session_id=12, host_user_id=1, host_name="A", stake=10, now_mono=0.0)
    g3.join(2, "B", now_mono=1.0)
    g3.start(now_mono=2.0)
    for k in range(6):
        sh, kp_id = g3.current_shooter_id, g3.current_keeper_id
        g3.submit_pick(sh, "l", now_mono=10.0 + k)
        _, kind_r = g3.submit_pick(kp_id, "r", now_mono=10.5 + k)  # همه گل (۳-۳)
        assert kind_r == "resolved"

    # ضربه ۷ (زوج نیست): A گل بزند هنوز تمام نمی‌شود تا B ضربه ۸ را بزند!
    g3.submit_pick(1, "l", now_mono=30.0)
    assert g3.submit_pick(2, "r", now_mono=30.5) == (True, "resolved")
    assert not g3.finished
    # B جبران می‌کند (ضربه ۸ -> ۴-۴ مساوی!)
    g3.submit_pick(2, "l", now_mono=31.0)
    assert g3.submit_pick(1, "r", now_mono=31.5) == (True, "resolved")
    # ادامه تا پایان ۱۶ ضربه با تساوی
    for k in range(8, PENALTY_MAX_TOTAL_KICKS):
        sh, kp_id = g3.current_shooter_id, g3.current_keeper_id
        g3.submit_pick(sh, "l", now_mono=40.0 + k)
        res = g3.submit_pick(kp_id, "l", now_mono=40.5 + k)
        if k == PENALTY_MAX_TOTAL_KICKS - 1:
            assert res == (True, "draw_refund")
        else:
            assert res == (True, "resolved")
    assert g3.result == "draw_refund" and g3.winner_id is None


def test_roulette_pure_engine_chamber_exhaustion_last_player_wrap_and_afk() -> None:
    rr = RussianRouletteGame.create_lobby(
        session_id=50,
        host_user_id=1,
        host_name="P1",
        stake=20,
        max_players=3,
        now_mono=0.0,
    )
    rr.join(2, "P2", now_mono=1.0)
    rr.join(3, "P3", now_mono=2.0)
    rr.start(now_mono=10.0)

    # تنظیم دستی: گلوله در آخرین خانه (index=5) -> ۵ کلیک زنده، ۶ام قطعا شلیک می‌شود و خشاب به 0 نمی‌رسد!
    rr.alive_ids = [1, 2, 3]
    rr.turn_idx = 0
    rr.chambers_left = ROULETTE_CHAMBERS
    rr.bullet_index = 5
    for step in range(5):
        cur = rr.current_turn_user_id
        other = next(p for p in rr.alive_ids if p != cur)
        assert rr.pull_trigger(other, now_mono=12.0 + step) == (False, "not_your_turn")
        ok, kind = rr.pull_trigger(cur, now_mono=12.0 + step)
        assert ok and kind == "click" and rr.chambers_left == 5 - step

    # کلیک ۶ام (turn_idx == 2 یعنی آخرین نفر در alive_ids!) -> حذف + wrap ایمن به 0 بدون IndexError!
    assert rr.chambers_left == 1 and rr.turn_idx == 2
    victim = rr.current_turn_user_id  # 3 (آخرین عضو)
    assert victim == 3
    ok_hit, kind_hit = rr.pull_trigger(victim, now_mono=20.0)
    assert ok_hit and kind_hit == "hit"
    assert rr.alive_ids == [1, 2]
    assert rr.turn_idx == 0  # wrapped safely!
    assert rr.chambers_left == 6

    # حذف AFK پس از ۴۵ ثانیه (نفر فعلی = 1)
    assert rr.timeout_remaining(2, now_mono=50.0) == (False, 15)
    assert rr.eliminate_afk_player(2, now_mono=65.0) == (True, "afk_win")
    assert rr.winner_id == 2 and rr.finished


# ═══════════════════════════════════════════════════
# 2. Penalty E2E, Escrow, Rake, Security, Missions, Sweeper
# ═══════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_penalty_e2e_escrow_rake_security_missions_and_draw_refund() -> None:
    await _reset_fresh_db()
    runtime.bot_username = "selfer_pro_bot"

    # کاربر ثبت‌نام‌نشده در inline_query فقط کارت ثبت‌نام می‌گیرد (0 DB write)
    iq_guest = _FakeInlineQuery("پنالتی", 90001, first_name="Guest")
    await ig_mod.inline_game_query(SimpleNamespace(inline_query=iq_guest), _Ctx())
    assert iq_guest.kwargs == {"cache_time": 0, "is_personal": True}
    assert len(iq_guest.results) == 1

    # ساخت کاربران: میزبان سطح ۱ با سکه کم و سطح ۲ برای میز بزرگتر، چالشگر سطح ۱ و سطح ۲
    h_l1 = await _mk_player(8001, "Host <L1>", coins=100, tier="starter")
    c_l1 = await _mk_player(8002, "Challenger <L1>", coins=100, tier="starter")
    h_l2 = await _mk_player(8003, "BigHost <L2> & LongName1234567890", coins=500, tier="active")
    c_l2 = await _mk_player(8004, "BigOpp", coins=500, tier="active")

    # inline_query برای کاربر ثبت‌نام‌شده هر دو بازی PvP را بدون نوشتن در DB برمی‌گرداند
    iq_pn = _FakeInlineQuery("پنالتی", 8001, first_name="Host")
    await ig_mod.inline_game_query(SimpleNamespace(inline_query=iq_pn), _Ctx())
    assert iq_pn.kwargs == {"cache_time": 0, "is_personal": True}
    assert any("پنالتی" in r.title for r in iq_pn.results)
    for r in iq_pn.results:
        assert not ANY_HTML_TAG_RE.search(r.title) and not ANY_HTML_TAG_RE.search(r.description)
        _assert_hygiene(r.input_message_content.message_text, r.reply_markup)

    # یادداشت کارمزد ۱۰٪ فقط روی PvP است و کارت‌های PvE دست نخورده‌اند
    txt_pvp_pk, kb_pvp_pk = be.build_stake_picker_card("penalty", "پنالتی", h_l1)
    txt_pve_pk, _ = be.build_stake_picker_card("mines", "مین‌روب", h_l1)
    assert "10٪" in txt_pvp_pk and "کارمزد" not in txt_pve_pk

    async with db.get_session_factory()() as s:
        assert (await s.execute(select(func.count(BettingSession.id)))).scalar_one() == 0

    # --- A) لغو میز توسط میزبان و عدم ثبت آمار ---
    cb_l2_100 = _pick_stake_cb(be.build_stake_picker_card("penalty", "پنالتی", h_l2)[1], 100)
    q_open2 = _FakeQuery(cb_l2_100, 8003)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_open2), _Ctx())
    _assert_hygiene(q_open2.edits[0][0], q_open2.edits[0][1], q_open2.answers)
    sid_big = int(q_open2.edits[0][1].inline_keyboard[0][0].callback_data.split(":")[3])
    assert (await db.get_user(8003))["loyalty_points"] == 400

    # گارد سطح: بازیکن سطح ۱ (سقف ۲۵) نمی‌تواند وارد میز ۱۰۰ سکه‌ای سطح ۲ شود
    q_tier_block = _FakeQuery(f"bet:pn:join:{sid_big}", 8002)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_tier_block), _Ctx())
    assert "سقف شرط مجاز" in (q_tier_block.answers[0][0] or "") and q_tier_block.answers[0][1] is True

    # کاربر ثبت‌نام‌نشده هنگام کلیک ورود به میز هشدار @selfer_pro_bot می‌گیرد بدون کرش
    q_unreg = _FakeQuery(f"bet:pn:join:{sid_big}", 999888)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_unreg), _Ctx())
    assert "selfer_pro_bot" in (q_unreg.answers[0][0] or "") and q_unreg.answers[0][1] is True

    # میزبان روی دکمه ورود خودش بزند رد می‌شود
    q_self_join = _FakeQuery(f"bet:pn:join:{sid_big}", 8003)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_self_join), _Ctx())
    assert "توی این میز هستی" in (q_self_join.answers[0][0] or "")

    # لغو میز -> سکه برمی‌گردد و 0 آمار ثبت می‌شود
    q_cancel = _FakeQuery(f"bet:pn:can:{sid_big}", 8003)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_cancel), _Ctx())
    _assert_hygiene(q_cancel.edits[0][0], q_cancel.edits[0][1], q_cancel.answers)
    assert (await db.get_user(8003))["loyalty_points"] == 500
    assert get_penalty_game(sid_big) is None

    # --- B) بازی کامل پنالتی ۵ سکه‌ای L1 (پات ۱۰ -> رایک ۱، برنده ۹) + دابل‌تپ + مخفی‌بودن انتخاب + ماموریت ---
    cb_l1_5 = _pick_stake_cb(be.build_stake_picker_card("penalty", "پنالتی", h_l1)[1], 5)
    q_open1 = _FakeQuery(cb_l1_5, 8001)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_open1), _Ctx())
    sid1 = int(q_open1.edits[0][1].inline_keyboard[0][0].callback_data.split(":")[3])

    q_join1 = _FakeQuery(f"bet:pn:join:{sid1}", 8002, first_name="Challenger <L1>")
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_join1), _Ctx())
    _assert_hygiene(q_join1.edits[0][0], q_join1.edits[0][1], q_join1.answers)
    assert (await db.get_user(8001))["loyalty_points"] == 95
    assert (await db.get_user(8002))["loyalty_points"] == 95
    g1 = get_penalty_game(sid1)
    assert g1 is not None and g1.status == "active"

    # تماشاگر رد می‌شود
    q_spec = _FakeQuery(f"bet:pn:k:{sid1}:0:l", 8004)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_spec), _Ctx())
    assert q_spec.answers[0][1] is True and g1.picks == {}

    # شوت‌زن ۸۰۰۱ انتخاب خود را ثبت می‌کند -> روی کارت عمومی لو نمی‌رود و دکمه تایم‌اوت ظاهر می‌شود
    q_p0 = _FakeQuery(f"bet:pn:k:{sid1}:0:l", 8001)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_p0), _Ctx())
    _assert_hygiene(q_p0.edits[0][0], q_p0.edits[0][1], q_p0.answers)
    assert "✅ انتخاب ثبت شد" in q_p0.edits[0][0]
    assert f"bet:pn:to:{sid1}:0" in [
        b.callback_data for row in q_p0.edits[0][1].inline_keyboard for b in row if b.callback_data
    ]

    # کلیک زودهنگام روی اعلام انصراف حریف -> توست زمان باقی‌مانده بدون ویرایش پیام
    q_early_to = _FakeQuery(f"bet:pn:to:{sid1}:0", 8001)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_early_to), _Ctx())
    assert "ثانیه مانده" in (q_early_to.answers[0][0] or "") and q_early_to.edits == []

    # تکمیل ۴ ضربه تا ناک‌اوت ۲-۰ برای میزبان ۸۰۰۱
    kicks_plan = [
        (0, 8002, "r", False),  # kick 0 finishes (8001 scores)
        (1, 8002, "l", False),
        (1, 8001, "l", False),  # kick 1 finishes (8002 saved)
        (2, 8001, "c", False),
        (2, 8002, "r", False),  # kick 2 finishes (8001 scores 2-0)
        (3, 8002, "r", False),
        (3, 8001, "r", True),   # kick 3 finishes match (2-0 KO!)
    ]
    for k_i, actor, zn, is_last in kicks_plan:
        q_k = _FakeQuery(f"bet:pn:k:{sid1}:{k_i}:{zn}", actor)
        await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_k), _Ctx())
        _assert_hygiene(q_k.edits[0][0], q_k.edits[0][1], q_k.answers)
        if not is_last:
            # دابل‌تپ روی ضربه قبلی هیچ تغییری ایجاد نکند
            pass

    # دابل‌تپ با کال‌بک قدیمی
    q_stale_k = _FakeQuery(f"bet:pn:k:{sid1}:0:l", 8001)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_stale_k), _Ctx())
    assert q_stale_k.edits == []

    # تسویه دقیق: پات ۱۰ -> ۹ واریز، ۱ کارمزد سوزانده‌شده
    assert (await db.get_user(8001))["loyalty_points"] == 104  # 95 + 9
    assert (await db.get_user(8002))["loyalty_points"] == 95
    dk = tehran_day_key()
    st1 = await db.get_user_daily_bet_stat(8001, dk)
    st2 = await db.get_user_daily_bet_stat(8002, dk)
    assert st1["rake_paid"] == 1 and st1["net_profit"] == 4
    assert st2["rake_paid"] == 0 and st2["net_profit"] == -5

    # ماموریت‌ها و برچسب فارسی در «پروفایل من»
    snap1 = await missions.get_user_missions_snapshot(8001)
    snap2 = await missions.get_user_missions_snapshot(8002)
    d1 = {m["key"]: m for m in snap1["daily"]}
    d2 = {m["key"]: m for m in snap2["daily"]}
    assert d1["daily_play_2"]["progress"] == 1 and d1["daily_win_1"]["progress"] == 1
    assert d2["daily_play_2"]["progress"] == 1 and d2["daily_win_1"]["progress"] == 0

    prof_txt, _ = await up_mod.render_user_profile_for_user(
        SimpleNamespace(id=8001, first_name="Host"),
        await db.get_user(8001),
    )
    assert "⚽ پنالتی شرطی" in prof_txt

    # --- C) تایم‌اوت ۶۰ ثانیه‌ای + حالت جلسه جاروب‌شده در DB (نباید برد جعلی بدهد!) ---
    cb_l2_2 = _pick_stake_cb(be.build_stake_picker_card("penalty", "پنالتی", h_l2)[1], 100)
    q_to_open = _FakeQuery(cb_l2_2, 8003)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_to_open), _Ctx())
    sid_to = int(q_to_open.edits[0][1].inline_keyboard[0][0].callback_data.split(":")[3])
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=_FakeQuery(f"bet:pn:join:{sid_to}", 8004)), _Ctx())
    g_to = get_penalty_game(sid_to)
    assert g_to is not None
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=_FakeQuery(f"bet:pn:k:{sid_to}:0:l", 8003)), _Ctx())
    g_to.kick_started_at -= 100.0
    g_to.first_lock_at -= 100.0
    q_forfeit = _FakeQuery(f"bet:pn:to:{sid_to}:0", 8003)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_forfeit), _Ctx())
    _assert_hygiene(q_forfeit.edits[0][0], q_forfeit.edits[0][1], q_forfeit.answers)
    assert "انصراف" in q_forfeit.edits[0][0] and (await db.get_user(8003))["loyalty_points"] == 580  # 400 + 180

    # --- D) تساوی ۱۶ ضربه -> draw_refund بدون رایک، بدون آمار و بدون ماموریت ---
    h_d = await _mk_player(8005, "DrawH", coins=200, tier="active")
    c_d = await _mk_player(8006, "DrawC", coins=200, tier="active")
    cb_d = _pick_stake_cb(be.build_stake_picker_card("penalty", "پنالتی", h_d)[1], 50)
    q_d_open = _FakeQuery(cb_d, 8005)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_d_open), _Ctx())
    sid_d = int(q_d_open.edits[0][1].inline_keyboard[0][0].callback_data.split(":")[3])
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=_FakeQuery(f"bet:pn:join:{sid_d}", 8006)), _Ctx())
    for idx_k in range(PENALTY_MAX_TOTAL_KICKS):
        sh_id = 8005 if (idx_k % 2 == 0) else 8006
        kp_id = 8006 if (idx_k % 2 == 0) else 8005
        await ig_mod.cb_betting_games(SimpleNamespace(callback_query=_FakeQuery(f"bet:pn:k:{sid_d}:{idx_k}:l", sh_id)), _Ctx())
        q_res = _FakeQuery(f"bet:pn:k:{sid_d}:{idx_k}:l", kp_id)
        await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_res), _Ctx())
    _assert_hygiene(q_res.edits[0][0], q_res.edits[0][1], q_res.answers)
    assert "بازگشت" in q_res.edits[0][0]
    assert (await db.get_user(8005))["loyalty_points"] == 200
    assert (await db.get_user(8006))["loyalty_points"] == 200
    st_draw = await db.get_user_daily_bet_stat(8005, dk)
    assert st_draw["games_played"] == 0 and st_draw["total_wagered"] == 0 and st_draw["net_profit"] == 0

    # --- E) جاروبگر PvP + Ghost Lobby ---
    q_ghost_open = _FakeQuery(_pick_stake_cb(be.build_stake_picker_card("penalty", "پنالتی", h_d)[1], 25), 8005)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_ghost_open), _Ctx())
    sid_gh = int(q_ghost_open.edits[0][1].inline_keyboard[0][0].callback_data.split(":")[3])
    async with db.get_session_factory()() as s:
        await s.execute(
            update(BettingSession)
            .where(BettingSession.id == sid_gh)
            .values(updated_at_utc=db.utcnow() - timedelta(minutes=6))
        )
        await s.commit()
    sweep_res = await pvp_sweeper.run_sweep_tick()
    assert sweep_res["lobbies_refunded"] >= 1 and get_penalty_game(sid_gh) is None
    assert (await db.get_user(8005))["loyalty_points"] == 200


# ═══════════════════════════════════════════════════
# 3. Russian Roulette E2E, Cancel, Leave/Rejoin, AFK & Sweeper
# ═══════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_roulette_e2e_multiplayer_cancel_leave_rejoin_afk_and_6player_autostart() -> None:
    await _reset_fresh_db()
    runtime.bot_username = "selfer_pro_bot"

    p1 = await _mk_player(9101, "R1 Host", coins=500, tier="active")
    p2 = await _mk_player(9102, "R2 Guest", coins=500, tier="active")
    p3 = await _mk_player(9103, "R3 Third <Tag>", coins=500, tier="active")
    p4 = await _mk_player(9104, "R4", coins=500, tier="active")
    p5 = await _mk_player(9105, "R5", coins=500, tier="active")
    p6 = await _mk_player(9106, "R6 Last <End> & LongEnglishNameCheck001", coins=500, tier="active")

    # --- A) لغو چندنفره: ۳ بازیکن وارد لابی می‌شوند، میزبان لغو می‌کند -> هر ۳ بازپرداخت کامل + ۰ آمار ---
    cb_c = _pick_stake_cb(be.build_stake_picker_card("roulette", "رولت روسی", p1)[1], 50)
    q_c1 = _FakeQuery(cb_c, 9101)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_c1), _Ctx())
    sid_mc = int(q_c1.edits[0][1].inline_keyboard[0][0].callback_data.split(":")[3])
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=_FakeQuery(f"bet:rr:join:{sid_mc}", 9102)), _Ctx())
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=_FakeQuery(f"bet:rr:join:{sid_mc}", 9103)), _Ctx())
    assert (await db.get_user(9101))["loyalty_points"] == 450
    assert (await db.get_user(9102))["loyalty_points"] == 450
    assert (await db.get_user(9103))["loyalty_points"] == 450

    q_mc_can = _FakeQuery(f"bet:rr:can:{sid_mc}", 9101)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_mc_can), _Ctx())
    _assert_hygiene(q_mc_can.edits[0][0], q_mc_can.edits[0][1], q_mc_can.answers)
    for uid in (9101, 9102, 9103):
        assert (await db.get_user(uid))["loyalty_points"] == 500
    assert get_roulette_game(sid_mc) is None
    st_can = await db.get_user_daily_bet_stat(9101, tehran_day_key())
    assert st_can["games_played"] == 0 and st_can["total_wagered"] == 0 and st_can["net_profit"] == 0

    # --- B) لابی ۳ نفره + خروج P3 + ورود مجدد + شروع میزبان + ماشه + AFK + برنده ۹۰٪ پات ---
    cb_3p = _pick_stake_cb(be.build_stake_picker_card("roulette", "رولت روسی", await db.get_user(9101))[1], 50)
    q_o3 = _FakeQuery(cb_3p, 9101)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_o3), _Ctx())
    sid3 = int(q_o3.edits[0][1].inline_keyboard[0][0].callback_data.split(":")[3])

    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=_FakeQuery(f"bet:rr:join:{sid3}", 9102)), _Ctx())
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=_FakeQuery(f"bet:rr:join:{sid3}", 9103)), _Ctx())

    # خروج P3 و ورود مجدد
    q_lv = _FakeQuery(f"bet:rr:lv:{sid3}", 9103)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_lv), _Ctx())
    _assert_hygiene(q_lv.edits[0][0], q_lv.edits[0][1], q_lv.answers)
    assert (await db.get_user(9103))["loyalty_points"] == 500

    q_rej = _FakeQuery(f"bet:rr:join:{sid3}", 9103, first_name="R3 Third <Tag>")
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_rej), _Ctx())
    _assert_hygiene(q_rej.edits[0][0], q_rej.edits[0][1], q_rej.answers)
    assert (await db.get_user(9103))["loyalty_points"] == 450

    # غیرمیزبان نمی‌تواند شروع کند
    q_nogo = _FakeQuery(f"bet:rr:go:{sid3}", 9102)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_nogo), _Ctx())
    assert q_nogo.answers[0][1] is True

    # شروع توسط میزبان
    q_go = _FakeQuery(f"bet:rr:go:{sid3}", 9101)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_go), _Ctx())
    _assert_hygiene(q_go.edits[0][0], q_go.edits[0][1], q_go.answers)
    assert "۱</code> گلوله در <code>6</code> خانه" in q_go.edits[0][0]
    g3 = get_roulette_game(sid3)
    assert g3 is not None and g3.status == "active"

    # کنترل دقیق گلوله: نوبت فعلی ۱ کلیک زنده -> نفر بعد شلیک مرگبار -> نفر آخر با AFK حذف شود
    g3.alive_ids = [9101, 9102, 9103]
    g3.turn_idx = 0
    g3.bullet_index = 1
    g3.chambers_left = 6

    # غیرنوبت + تماشاگر رد می‌شوند
    q_noturn = _FakeQuery(f"bet:rr:p:{sid3}:0", 9102)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_noturn), _Ctx())
    assert q_noturn.answers[0][1] is True
    q_spect = _FakeQuery(f"bet:rr:p:{sid3}:0", 9106)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_spect), _Ctx())
    assert q_spect.answers[0][1] is True

    # کلیک اول زنده (۹۱۰۱)
    q_click = _FakeQuery(f"bet:rr:p:{sid3}:0", 9101)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_click), _Ctx())
    _assert_hygiene(q_click.edits[0][0], q_click.edits[0][1], q_click.answers)
    assert "۱</code> گلوله در <code>5</code> خانه" in q_click.edits[0][0]

    # دابل‌تپ با turn_seq قدیمی 0
    q_dup_rr = _FakeQuery(f"bet:rr:p:{sid3}:0", 9102)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_dup_rr), _Ctx())
    assert q_dup_rr.edits == []

    # کلیک دوم (bullet_index=0 -> حذف ۹۱۰۲)
    q_bang = _FakeQuery(f"bet:rr:p:{sid3}:1", 9102)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_bang), _Ctx())
    _assert_hygiene(q_bang.edits[0][0], q_bang.edits[0][1], q_bang.answers)
    assert 9102 not in g3.alive_ids and g3.current_turn_user_id == 9103

    # تایم‌اوت زودهنگام رد + تایم‌اوت >45s حذف بازیکن ۹۱۰۳ و برد ۹۱۰۱ (پات ۱۵۰ -> کارمزد ۱۵، جایزه ۱۳۵)
    q_early_afk = _FakeQuery(f"bet:rr:to:{sid3}:2", 9101)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_early_afk), _Ctx())
    assert "ثانیه مانده" in (q_early_afk.answers[0][0] or "") and q_early_afk.edits == []

    g3.turn_started_at -= 50.0
    q_afk_win = _FakeQuery(f"bet:rr:to:{sid3}:2", 9101)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_afk_win), _Ctx())
    _assert_hygiene(q_afk_win.edits[0][0], q_afk_win.edits[0][1], q_afk_win.answers)
    assert get_roulette_game(sid3) is None
    assert (await db.get_user(9101))["loyalty_points"] == 450 + 135

    dk = tehran_day_key()
    st_w = await db.get_user_daily_bet_stat(9101, dk)
    assert st_w["rake_paid"] == 15 and st_w["net_profit"] == 85
    async with db.get_session_factory()() as s:
        ugs = (
            await s.execute(
                select(UserGameStat).where(
                    UserGameStat.user_id == p1["id"],
                    UserGameStat.game_key == "roulette",
                )
            )
        ).scalar_one()
    assert ugs.plays_count == 1 and ugs.wins_count == 1

    # --- C) لابی ۶ نفره + تکمیل خودکار روی نفر ششم + بهداشت اسامی طولانی انگلیسی ---
    cb_6 = _pick_stake_cb(be.build_stake_picker_card("roulette", "رولت روسی", await db.get_user(9101))[1], 25)
    q_6open = _FakeQuery(cb_6, 9101)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_6open), _Ctx())
    sid6 = int(q_6open.edits[0][1].inline_keyboard[0][0].callback_data.split(":")[3])
    for uid in (9102, 9103, 9104, 9105):
        await ig_mod.cb_betting_games(
            SimpleNamespace(callback_query=_FakeQuery(f"bet:rr:join:{sid6}", uid, first_name=f"Player{uid} <X>&Y LongEnglishNameCheck")),
            _Ctx(),
        )
    q_6th = _FakeQuery(f"bet:rr:join:{sid6}", 9106, first_name="R6 Last <End> & LongEnglishNameCheck001")
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_6th), _Ctx())
    _assert_hygiene(q_6th.edits[0][0], q_6th.edits[0][1], q_6th.answers)
    g6 = get_roulette_game(sid6)
    assert g6 is not None and g6.status == "active" and len(g6.alive_ids) == 6

    # تست محدودیت callback <= 64B با شناسه‌های ۱۲ رقمی
    g_big_pn = PenaltyGame.create_lobby(
        session_id=999_999_999_999,
        host_user_id=999_999_999_999,
        host_name="VeryLongEnglishName<>&123456789012345",
        stake=500,
    )
    g_big_pn.join(888_888_888_888, "SecondLongEnglishName<>&1234567890123")
    t_big, kb_big = ig_mod.render_penalty_card(g_big_pn)
    _assert_hygiene(t_big, kb_big, label="pn_big_id")
    g_big_pn.start()
    g_big_pn.kick_idx = 15
    g_big_pn.submit_pick(g_big_pn.current_shooter_id, "l")
    t_big_act, kb_big_act = ig_mod.render_penalty_card(g_big_pn)
    _assert_hygiene(t_big_act, kb_big_act, label="pn_big_act")

    # ریکاوری سشن رهاشده + تست جاروبگر روی PvP فعال >= ۱۵ دقیقه + گارد تایم‌اوت روی سشن جاروب‌شده
    rec = await db.recover_interrupted_betting_sessions()
    assert rec["refunded_sessions"] >= 1

    # --- D) گارد MAX_CONCURRENT_PVP_PER_USER=2 + تایم‌اوت بعد از جاروب شدن نباید برد جعلی بدهد ---
    pol2 = be.get_bet_tier_policy(2)
    s_act1 = await db.create_pvp_betting_lobby("rr:cap1", "roulette", 9102, 20, 10, pol2, dk, max_players=4)
    await db.join_pvp_betting_lobby(s_act1["session"]["id"], 9104, pol2, dk)
    await db.activate_pvp_betting_session(s_act1["session"]["id"], min_players=2)
    g_sw_act = register_roulette_game(
        RussianRouletteGame.create_lobby(
            session_id=s_act1["session"]["id"],
            host_user_id=9102,
            host_name="R2",
            stake=20,
            max_players=4,
        )
    )
    g_sw_act.join(9104, "R4")
    g_sw_act.start()

    s_act2 = await db.create_pvp_betting_lobby("rr:cap2", "roulette", 9103, 20, 10, pol2, dk, max_players=4)
    await db.join_pvp_betting_lobby(s_act2["session"]["id"], 9104, pol2, dk)
    s_act3 = await db.create_pvp_betting_lobby("rr:cap3", "penalty", 9105, 20, 10, pol2, dk, max_players=2)
    assert (await db.join_pvp_betting_lobby(s_act3["session"]["id"], 9104, pol2, dk))["error"] == "max_pvp_reached"

    # منقضی‌کردن s_act1 (active >= 15m) -> جاروبگر آن را بازپرداخت + از RAM حذف می‌کند
    bal_9104_pre = (await db.get_user(9104))["loyalty_points"]
    async with db.get_session_factory()() as s:
        await s.execute(
            update(BettingSession)
            .where(BettingSession.id == s_act1["session"]["id"])
            .values(updated_at_utc=db.utcnow() - timedelta(minutes=16))
        )
        await s.commit()
    be.get_session_lock(f"pvp:{s_act1['session']['id']}")
    sw_act = await pvp_sweeper.run_sweep_tick()
    assert sw_act["active_refunded"] >= 1
    assert get_roulette_game(s_act1["session"]["id"]) is None
    assert f"pvp:{s_act1['session']['id']}" not in be._SESSION_LOCKS
    assert (await db.get_user(9104))["loyalty_points"] == bal_9104_pre + 20

    # اگر بازی در RAM هنوز وجود داشته باشد اما در DB منقضی/جاروب شده باشد، کلیک تایم‌اوت هرگز برد جعلی نمی‌دهد
    sid_fake = s_act2["session"]["id"]
    g_fake_to = register_penalty_game(
        PenaltyGame.create_lobby(session_id=sid_fake, host_user_id=9103, host_name="R3", stake=20)
    )
    g_fake_to.join(9105, "R5")
    g_fake_to.start()
    g_fake_to.submit_pick(9103, "l")
    g_fake_to.kick_started_at -= 120.0
    g_fake_to.first_lock_at -= 120.0
    await db.refund_betting_session(sid_fake, status="refunded")
    q_fake_to = _FakeQuery(f"bet:pn:to:{sid_fake}:0", 9103)
    await ig_mod.cb_betting_games(SimpleNamespace(callback_query=q_fake_to), _Ctx())
    assert "مهلت" in (q_fake_to.answers[0][0] or "") and "برنده" not in q_fake_to.edits[0][0]
    assert get_penalty_game(sid_fake) is None
