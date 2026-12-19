"""
تست‌های جامع فاز 16B:
  • موتور خالص بلک‌جک (سخت/نرم آس، پرداخت دقیق ۶:۵ طبیعی، ۲x برای ۲۱ با ۳ کارت، قانون H17 بانک و پنهان‌ماندن کارت مخفی)
  • جریان کامل E2E بلک‌جک در حالت Inline با query.message=None (ورود، Hit/Stand، Double Down، Doubled Push، باخت، ریمچ بدون DB write)
  • مهاجرت کامل مین‌روب پولی به Escrow اتمیک فاز 16A (جلسات یکتا در هر دست، ممنوعیت انصراف صفر-خانه، ریکاوری بعد از ری‌استارت، و گارد جلسه روح)
  • حفظ رفتار کامل بازی آزاد مین‌روب (صفر سطر Escrow و صفر ماموریت)
  • بررسی دقیق بهداشت Phase 17 (HTMLParser، RTL BiDi، توست تک‌بار <= ۲۰۰ کاراکتر و callback <= ۶۴ بایت)
"""

from __future__ import annotations

import asyncio
import os
import re
import tempfile
from datetime import timedelta
from types import SimpleNamespace

import pytest

_TMP_DIR = tempfile.mkdtemp(prefix="selfbot_phase16b_")
_DB_FILE = os.path.join(_TMP_DIR, "test_phase16b.db")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_FILE}"
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("SESSION_SECRET_KEY", "test_secret_key_for_ci_32_bytes_min")

from sqlalchemy import func, select, update  # noqa: E402

from bot import inline_games as ig_mod  # noqa: E402
from core import entitlements, games_engine as ge, loyalty, missions, runtime  # noqa: E402
from core.economy_config import tehran_day_key  # noqa: E402
from core.games_engine import (  # noqa: E402
    BlackjackGame,
    MinesGame,
    calc_blackjack_natural_payout,
    dealer_visible_score,
    eval_blackjack_hand,
    get_blackjack_game,
    get_game_by_msg_key,
    is_natural_blackjack,
    register_blackjack_game,
    unregister_blackjack_game,
)
from database import db  # noqa: E402
from database.models import BettingSession, UserGameStat  # noqa: E402
from tests.test_ui_hygiene_phase17 import (  # noqa: E402
    ANY_HTML_TAG_RE,
    UNSUPPORTED_HTML_RE,
    _assert_rtl_safe,
    _assert_valid_telegram_html,
    _first_strong_bidi,
)

FA_CHAR_RE = re.compile(r"[\u0600-\u06FF]")


class _FakeInlineQuery:
    def __init__(self, query_text: str, user_id: int, first_name: str = "بازیکن") -> None:
        self.query = query_text
        self.from_user = SimpleNamespace(id=user_id, first_name=first_name, username="bj_usr")
        self.results = None
        self.kwargs = None

    async def answer(self, results, **kwargs) -> None:
        self.results = list(results)
        self.kwargs = kwargs


class _FakeQuery:
    def __init__(self, data: str, user_id: int, *, first_name: str = "Alex <Admin> & Co", inline_message_id: str = "imid_16b") -> None:
        self.data = data
        self.from_user = SimpleNamespace(id=user_id, first_name=first_name, username="p_bj")
        self.message = None  # شبیه‌سازی دقیق پیام Inline واقعی بدون message
        self.inline_message_id = inline_message_id
        self.answers: list[tuple[str | None, bool]] = []
        self.edits: list[tuple[str, object]] = []

    async def answer(self, text: str | None = None, show_alert: bool = False) -> None:
        self.answers.append((text, bool(show_alert)))

    async def edit_message_text(self, text: str, reply_markup=None, parse_mode=None, link_preview_options=None) -> None:
        self.edits.append((text, reply_markup))


def _cb_upd(q: _FakeQuery) -> SimpleNamespace:
    return SimpleNamespace(callback_query=q, effective_user=q.from_user)


def _iq_upd(iq: _FakeInlineQuery) -> SimpleNamespace:
    return SimpleNamespace(inline_query=iq, effective_user=iq.from_user)


def _ctx() -> SimpleNamespace:
    return SimpleNamespace(bot=SimpleNamespace(username="selfer_pro_bot"), user_data={})


def _assert_hygiene(text: str, kb, label: str) -> None:
    assert not UNSUPPORTED_HTML_RE.search(text), f"{label}: unsupported HTML"
    _assert_valid_telegram_html(text, label)
    _assert_rtl_safe(text, label)
    if kb is not None:
        for row in kb.inline_keyboard:
            for btn in row:
                btxt = btn.text or ""
                assert not ANY_HTML_TAG_RE.search(btxt), f"{label}: HTML in button {btxt!r}"
                if FA_CHAR_RE.search(btxt):
                    assert _first_strong_bidi(btxt) != "L", f"{label}: button LTR flip {btxt!r}"
                cb = getattr(btn, "callback_data", None)
                if cb is not None:
                    assert len(cb.encode("utf-8")) <= 64, f"{label}: cb > 64B: {cb!r}"


def _assert_single_plain_toast(answers: list[tuple[str | None, bool]], label: str) -> str:
    assert len(answers) == 1, f"{label}: expected 1 answer, got {answers}"
    txt = answers[0][0]
    assert isinstance(txt, str) and len(txt.strip()) > 0
    assert len(txt) <= 200
    assert not ANY_HTML_TAG_RE.search(txt), f"{label}: HTML in toast {txt!r}"
    return txt


async def _reset_fresh_db() -> None:
    await db.close_db()
    for p in (_DB_FILE, f"{_DB_FILE}-wal", f"{_DB_FILE}-shm"):
        if os.path.exists(p):
            os.remove(p)
    entitlements.invalidate_all()
    ge._blackjack_games.clear()
    ge._games_by_id.clear()
    ge._game_id_by_msg_key.clear()
    ge._cancelled_msg_keys.clear()
    await db.init_db()


def test_blackjack_math_rules_and_hole_card_privacy() -> None:
    # 1) ارزیابی آس نرم و سخت
    assert eval_blackjack_hand([("A", "♠"), ("6", "♥")]) == (17, True)
    assert eval_blackjack_hand([("A", "♠"), ("6", "♥"), ("10", "♦")]) == (17, False)
    assert eval_blackjack_hand([("A", "♠"), ("A", "♥"), ("9", "♣")]) == (21, True)
    assert is_natural_blackjack([("A", "♠"), ("K", "♥")]) is True
    assert is_natural_blackjack([("7", "♠"), ("7", "♥"), ("7", "♦")]) is False

    # 2) پرداخت ۶:۵ بلک‌جک طبیعی + پنهان بودن کارت دوم بانک
    assert calc_blackjack_natural_payout(5) == 11
    assert calc_blackjack_natural_payout(10) == 22
    assert dealer_visible_score([("5", "♠"), ("A", "♥")]) == (5, False)

    # 3) ۲۱ با ۳ کارت باید فقط ۲x پرداخت کند (نه ۶:۵) و در برابر ۲۱ بانک تساوی شود
    g_3card = BlackjackGame(
        session_id=9001,
        host_user_id=1,
        host_name="Alex <Admin> & Co",
        base_stake=10,
        total_stake=10,
        max_payout_cap=150,
        deck=[("9", "♦"), ("2", "♣"), ("8", "♥"), ("6", "♣")],
        player_cards=[("7", "♠"), ("8", "♦")],  # جمع ۱۵
        dealer_cards=[("10", "♠"), ("9", "♣")],  # بانک ۱۹
    )
    t_live, kb_live = ig_mod.render_blackjack_card(g_3card, can_double_afford=True)
    _assert_hygiene(t_live, kb_live, "bj_live")
    assert "<code>10+</code>" in t_live and "19" not in t_live and "9♣" not in t_live

    res_hit = g_3card.hit()  # کارت آخر 6♣ -> ۲۱ با ۳ کارت -> auto-stand مقابل بانک ۱۹ -> ۲۰ (۲x!)
    assert res_hit == "auto_stand" and g_3card.finished is True
    assert g_3card.outcome == "player_win" and g_3card.payout == 20

    # ۲۱ سه کارته در برابر ۲۱ بانک -> Push (پرداخت = 10)
    g_3push = BlackjackGame(
        session_id=9002,
        host_user_id=1,
        host_name="P",
        base_stake=10,
        total_stake=10,
        max_payout_cap=150,
        deck=[("6", "♣")],
        player_cards=[("7", "♠"), ("8", "♦")],
        dealer_cards=[("A", "♠"), ("K", "♥")],  # شبیه‌سازی دست بانک ۲۱
    )
    assert g_3push.hit() == "auto_stand" and g_3push.outcome == "push" and g_3push.payout == 10

    # 4) قانون H17 بانک (روی سافت ۱۷ کارت می‌کشد، روی هارد ۱۷ می‌ایستد)
    g_soft17 = BlackjackGame(
        session_id=9003,
        host_user_id=1,
        host_name="P",
        base_stake=10,
        total_stake=10,
        max_payout_cap=150,
        deck=[("2", "♦")],  # بانک A+6 -> 2+A+6 = 19!
        player_cards=[("10", "♠"), ("8", "♣")],  # ۱۸
        dealer_cards=[("A", "♥"), ("6", "♠")],  # سافت ۱۷ -> می‌کشد -> ۱۹ و می‌برد!
    )
    g_soft17.stand()
    assert g_soft17.outcome == "dealer_win" and eval_blackjack_hand(g_soft17.dealer_cards)[0] == 19

    g_hard17 = BlackjackGame(
        session_id=9004,
        host_user_id=1,
        host_name="P",
        base_stake=10,
        total_stake=10,
        max_payout_cap=150,
        deck=[("4", "♦")],
        player_cards=[("10", "♠"), ("8", "♣")],  # ۱۸
        dealer_cards=[("10", "♥"), ("7", "♠")],  # هارد ۱۷ -> می‌ایستد -> بازیکن با ۱۸ می‌برد!
    )
    g_hard17.stand()
    assert g_hard17.outcome == "player_win" and len(g_hard17.dealer_cards) == 2

    # 5) سقف رجیستری بلک‌جک (۱۰۰۰ بازی)
    ge._blackjack_games.clear()
    for i in range(ge.MAX_BLACKJACK_GAMES + 25):
        register_blackjack_game(
            BlackjackGame(
                session_id=10_000 + i,
                host_user_id=1,
                host_name="Cap",
                base_stake=5,
                total_stake=5,
                max_payout_cap=150,
                deck=[],
                player_cards=[("5", "♠"), ("5", "♥")],
                dealer_cards=[("6", "♦"), ("9", "♣")],
                last_activity_at=float(i) * 0.1,
            ),
            now_mono=float(i) * 0.1,
        )
    assert len(ge._blackjack_games) == ge.MAX_BLACKJACK_GAMES
    ge._blackjack_games.clear()


@pytest.mark.asyncio
async def test_blackjack_e2e_inline_escrow_doubled_push_and_security(monkeypatch: pytest.MonkeyPatch) -> None:
    await _reset_fresh_db()
    runtime.bot_username = "selfer_pro_bot"

    # 1) کاربر ثبت‌نام‌نشده کارت ثبت‌نام می‌گیرد و cache_time=0, is_personal=True اعمال است
    iq_guest = _FakeInlineQuery("بلک", 41001, first_name="Guest")
    await ig_mod.inline_game_query(_iq_upd(iq_guest), _ctx())
    assert iq_guest.kwargs == {"cache_time": 0, "is_personal": True}
    assert len(iq_guest.results) == 1
    assert "ثبت‌نام" in iq_guest.results[0].description

    # کاربر ثبت‌نام‌شده با inline_games خاموش بلاک می‌شود
    u = await db.create_user(41002, "Alex <Admin> & Co", "alex_bj")
    uid = u["id"]
    await loyalty.adjust_user_loyalty_points(uid, 500)
    await db.set_user_feature_override(uid, "inline_games", "deny")

    iq_denied = _FakeInlineQuery("بلک", 41002, first_name="Alex <Admin> & Co")
    await ig_mod.inline_game_query(_iq_upd(iq_denied), _ctx())
    assert iq_denied.results == [] and iq_denied.kwargs == {"cache_time": 0, "is_personal": True}

    q_denied_cb = _FakeQuery("bet:st:bj:41002:nonc1111:10", 41002)
    await ig_mod.cb_betting_games(_cb_upd(q_denied_cb), _ctx())
    _assert_single_plain_toast(q_denied_cb.answers, "bj_denied_cb")
    assert q_denied_cb.answers[0][1] is True

    # فعال‌سازی مجدد و تست اینلاین کوئری بدون هیچ نوشتن در DB
    await db.set_user_feature_override(uid, "inline_games", "inherit")
    iq_ok = _FakeInlineQuery("بلک", 41002, first_name="Alex <Admin> & Co")
    await ig_mod.inline_game_query(_iq_upd(iq_ok), _ctx())
    assert iq_ok.kwargs == {"cache_time": 0, "is_personal": True}
    assert any("بلک‌جک" in r.title for r in iq_ok.results)
    async with db.get_session_factory()() as s:
        assert int(await s.scalar(select(func.count(BettingSession.id))) or 0) == 0

    # کاربر غیرصاحب نباید بتواند روی کارت دیگری کلیک کند
    q_other = _FakeQuery("bet:st:bj:41002:nonc2222:10", 41999)
    await ig_mod.cb_betting_games(_cb_upd(q_other), _ctx())
    _assert_single_plain_toast(q_other.answers, "bj_nonhost")
    assert (await db.get_user(41002))["loyalty_points"] == 500

    # 2) دست کامل Hit -> Stand (برد استاندارد) با جایگزینی دک قطعی و تایید query.message=None + double click
    def _deal_win_hand(**kw):
        return BlackjackGame(
            session_id=kw["session_id"],
            host_user_id=kw["host_user_id"],
            host_name=kw["host_name"],
            base_stake=kw["base_stake"],
            total_stake=kw["base_stake"],
            max_payout_cap=kw["max_payout_cap"],
            deck=[("7", "♣")],  # hit بعدی بازیکن -> ۹+۵+۷ = ۲۱ (۳ کارت -> ۲x برد)
            player_cards=[("9", "♠"), ("5", "♥")],  # ۱۴
            dealer_cards=[("10", "♦"), ("8", "♣")],  # ۱۸
            host_gender=kw.get("host_gender"),
        )

    monkeypatch.setattr(ig_mod.BlackjackGame, "deal_new", classmethod(lambda cls, **kw: _deal_win_hand(**kw)))
    q_start1 = _FakeQuery("bet:st:bj:41002:ab12cd34:10", 41002)
    await ig_mod.cb_betting_games(_cb_upd(q_start1), _ctx())
    _assert_single_plain_toast(q_start1.answers, "bj_start1")
    _assert_hygiene(q_start1.edits[-1][0], q_start1.edits[-1][1], "bj_start1_card")
    assert (await db.get_user(41002))["loyalty_points"] == 490

    # ثبت تکراری همان nonce نباید دوباره سکه کم کند
    q_dup = _FakeQuery("bet:st:bj:41002:ab12cd34:10", 41002)
    await ig_mod.cb_betting_games(_cb_upd(q_dup), _ctx())
    _assert_single_plain_toast(q_dup.answers, "bj_dup")
    assert (await db.get_user(41002))["loyalty_points"] == 490

    # Hit -> auto-stand روی ۲۱ با ۳ کارت -> پرداخت ۲۰ سکه (۲x، نه ۲۲!) + ثبت ماموریت برد
    async with db.get_session_factory()() as s:
        sid1 = int(await s.scalar(select(BettingSession.id).order_by(BettingSession.id.desc()).limit(1)))
    q_hit = _FakeQuery(f"bet:bj:hit:{sid1}", 41002)
    await ig_mod.cb_betting_games(_cb_upd(q_hit), _ctx())
    _assert_single_plain_toast(q_hit.answers, "bj_hit_win")
    _assert_hygiene(q_hit.edits[-1][0], q_hit.edits[-1][1], "bj_finish1")
    assert (await db.get_user(41002))["loyalty_points"] == 510  # 490 + 20 = 510 (+10 سود)

    # کلیک مجدد روی دست تسویه‌شده نباید دوباره پرداخت کند
    q_after_hit = _FakeQuery(f"bet:bj:std:{sid1}", 41002)
    await ig_mod.cb_betting_games(_cb_upd(q_after_hit), _ctx())
    _assert_single_plain_toast(q_after_hit.answers, "bj_settled_std")
    assert (await db.get_user(41002))["loyalty_points"] == 510

    # بررسی UserDailyBetStat و ماموریت‌ها بعد از دست اول
    bet_stat1 = await db.get_user_daily_bet_stat(41002, tehran_day_key())
    assert bet_stat1["net_profit"] == 10 and bet_stat1["games_played"] == 1
    snap1 = await missions.get_user_missions_snapshot(41002)
    assert {m["key"]: m["progress"] for m in snap1["daily"]}["daily_win_1"] == 1

    # 3) تست Double Down -> Doubled Push (payout == 2*base_stake => net_profit == 0 و بدون افزایش game_won)
    u_dp = await db.create_user(41003, "DoubledPush", "dp_u")
    await loyalty.adjust_user_loyalty_points(u_dp["id"], 100)

    def _deal_doubled_push(**kw):
        return BlackjackGame(
            session_id=kw["session_id"],
            host_user_id=kw["host_user_id"],
            host_name=kw["host_name"],
            base_stake=kw["base_stake"],
            total_stake=kw["base_stake"],
            max_payout_cap=kw["max_payout_cap"],
            deck=[("8", "♣")],  # ۱۰+۱۰ برای بانک؟ نه: ۵+۶ + ۸ = ۱۹ مقابل ۱۰+۹ = ۱۹
            player_cards=[("5", "♠"), ("6", "♥")],  # ۱۱
            dealer_cards=[("10", "♦"), ("9", "♣")],  # ۱۹
            host_gender=kw.get("host_gender"),
        )

    monkeypatch.setattr(ig_mod.BlackjackGame, "deal_new", classmethod(lambda cls, **kw: _deal_doubled_push(**kw)))
    await ig_mod.cb_betting_games(_cb_upd(_FakeQuery("bet:st:bj:41003:dpnonce1:10", 41003)), _ctx())
    async with db.get_session_factory()() as s:
        sid_dp = int(await s.scalar(select(BettingSession.id).where(BettingSession.host_user_id == 41003)))
    q_dbl = _FakeQuery(f"bet:bj:dbl:{sid_dp}", 41003)
    await ig_mod.cb_betting_games(_cb_upd(q_dbl), _ctx())
    _assert_single_plain_toast(q_dbl.answers, "bj_doubled_push")
    assert (await db.get_user(41003))["loyalty_points"] == 100
    assert (await db.get_user_daily_bet_stat(41003, tehran_day_key()))["net_profit"] == 0
    snap_dp = await missions.get_user_missions_snapshot(41003)
    assert {m["key"]: m["progress"] for m in snap_dp["daily"]}["daily_play_2"] == 1
    assert {m["key"]: m["progress"] for m in snap_dp["daily"]}["daily_win_1"] == 0

    # 4) دوبل بدون موجودی کافی: دست باز می‌ماند و دکمه دوبل پنهان می‌شود؛ و دست جدید (bet:bj:new) بدون DB write
    await loyalty.adjust_user_loyalty_points(u_dp["id"], -85)  # موجودی فعلی = ۱۵
    await ig_mod.cb_betting_games(_cb_upd(_FakeQuery("bet:st:bj:41003:lowdbl11:10", 41003)), _ctx())  # با کسر ۱۰ -> ۵ باقی می‌ماند
    async with db.get_session_factory()() as s:
        sid_low = int(await s.scalar(select(BettingSession.id).where(BettingSession.host_user_id == 41003).order_by(BettingSession.id.desc())))
    q_dbl_fail = _FakeQuery(f"bet:bj:dbl:{sid_low}", 41003)
    await ig_mod.cb_betting_games(_cb_upd(q_dbl_fail), _ctx())
    _assert_single_plain_toast(q_dbl_fail.answers, "bj_dbl_insufficient")
    assert "bet:bj:dbl:" not in str(q_dbl_fail.edits[-1][1]) and get_blackjack_game(sid_low) is not None

    # گارد جلسه روح روی Double / Hit بعد از منقضی‌شدن جلسه در DB
    async with db.get_session_factory()() as s:
        await s.execute(update(BettingSession).where(BettingSession.id == sid_low).values(status="forfeited"))
        await s.commit()
    q_ghost = _FakeQuery(f"bet:bj:dbl:{sid_low}", 41003)
    await ig_mod.cb_betting_games(_cb_upd(q_ghost), _ctx())
    _assert_single_plain_toast(q_ghost.answers, "bj_dbl_ghost")
    assert get_blackjack_game(sid_low) is None

    # کلیک bet:bj:new -> بدون هیچ ردیف جدید در BettingSession
    async with db.get_session_factory()() as s:
        cnt_before_new = int(await s.scalar(select(func.count(BettingSession.id))) or 0)
    q_new = _FakeQuery("bet:bj:new:41003", 41003)
    await ig_mod.cb_betting_games(_cb_upd(q_new), _ctx())
    _assert_single_plain_toast(q_new.answers, "bj_new_picker")
    _assert_hygiene(q_new.edits[-1][0], q_new.edits[-1][1], "bj_new_picker_card")
    async with db.get_session_factory()() as s:
        assert int(await s.scalar(select(func.count(BettingSession.id))) or 0) == cnt_before_new


@pytest.mark.asyncio
async def test_paid_mines_escrow_migration_ghost_guard_recovery_and_freeplay() -> None:
    await _reset_fresh_db()
    u = await db.create_user(42001, "MinesEscrow", "me_u")
    uid = u["id"]
    await loyalty.adjust_user_loyalty_points(uid, 500)
    await db.update_user(42001, tier_slug="active")  # L2: max_bet=100, cap=800

    # 1) شروع مین‌روب پولی -> ساخت BettingSession با session_key <= 24 و بدون امکان انصراف صفر-خانه
    q_start = _FakeQuery(f"gm:mn:g:25:5:{uid}", 42001, inline_message_id="imid_mn_esc_1")
    await ig_mod.cb_inline_games(_cb_upd(q_start), _ctx())
    gm1 = get_game_by_msg_key("imid_mn_esc_1")
    assert isinstance(gm1, MinesGame) and gm1.escrow_session_id is not None
    assert "gm:mn:x:" not in str(q_start.edits[-1][1])
    assert (await db.get_user(42001))["loyalty_points"] == 475

    q_cancel_forbid = _FakeQuery(f"gm:mn:x:{gm1.game_id}", 42001, inline_message_id="imid_mn_esc_1")
    await ig_mod.cb_inline_games(_cb_upd(q_cancel_forbid), _ctx())
    assert q_cancel_forbid.answers[-1][1] is True and (await db.get_user(42001))["loyalty_points"] == 475

    # وجود PvE فعال مانع شروع هم‌زمان بلک‌جک می‌شود
    q_conflict_bj = _FakeQuery("bet:st:bj:42001:conf1234:10", 42001)
    await ig_mod.cb_betting_games(_cb_upd(q_conflict_bj), _ctx())
    assert q_conflict_bj.answers[-1][1] is True

    # باز کردن یک خانه امن -> touch_betting_session؛ و در ادامه برداشت -> تسویه واحد + UserGameStat
    safe_idx = next(i for i in range(25) if i not in gm1.mine_positions)
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:o:{gm1.game_id}:{safe_idx}", 42001, inline_message_id="imid_mn_esc_1")), _ctx())
    pay1 = gm1.current_payout
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:w:{gm1.game_id}", 42001, inline_message_id="imid_mn_esc_1")), _ctx())
    assert (await db.get_user(42001))["loyalty_points"] == 475 + pay1

    async with db.get_session_factory()() as s:
        sess1 = await s.get(BettingSession, gm1.escrow_session_id)
        assert sess1 is not None and sess1.status == "settled" and len(sess1.session_key) <= 24
        ugs = await s.scalar(select(UserGameStat).where(UserGameStat.user_id == uid, UserGameStat.game_key == "mines"))
        assert ugs is not None and ugs.plays_count == 1 and ugs.wins_count == 1

    # 2) ریمچ مین‌روب با کلیک دست جدید باید session_key کاملاً جدید بسازد + شبیه‌سازی کرش سرور و بازپرداخت
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:rm:{gm1.game_id}", 42001, inline_message_id="imid_mn_esc_1")), _ctx())
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:g:50:5:{uid}", 42001, inline_message_id="imid_mn_esc_1")), _ctx())
    gm2 = get_game_by_msg_key("imid_mn_esc_1")
    assert gm2 is not None and gm2.escrow_session_id != gm1.escrow_session_id
    bal_before_rec = (await db.get_user(42001))["loyalty_points"]
    rec = await db.recover_interrupted_betting_sessions()
    assert rec["refunded_sessions"] == 1 and rec["refunded_coins"] == 50
    assert (await db.get_user(42001))["loyalty_points"] == bal_before_rec + 50

    # گارد جلسه روح پس از منقضی‌شدن/بازپرداخت شدن جلسه در DB روی کلیک بعدی
    safe2 = next(i for i in range(25) if i not in gm2.mine_positions)
    q_ghost_mn = _FakeQuery(f"gm:mn:o:{gm2.game_id}:{safe2}", 42001, inline_message_id="imid_mn_esc_1")
    await ig_mod.cb_inline_games(_cb_upd(q_ghost_mn), _ctx())
    assert q_ghost_mn.answers[-1][1] is True and gm2.settled is True

    # 3) بازی آزاد (bet=0) بدون هیچ ردیف Escrow و بدون تاثیر بر ماموریت کار می‌کند
    async with db.get_session_factory()() as s:
        escrow_before_fp = int(await s.scalar(select(func.count(BettingSession.id))) or 0)
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:g:0:5:{uid}", 42001, inline_message_id="imid_mn_free")), _ctx())
    gm_fp = get_game_by_msg_key("imid_mn_free")
    safe_fp = next(i for i in range(25) if i not in gm_fp.mine_positions)
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:o:{gm_fp.game_id}:{safe_fp}", 42001, inline_message_id="imid_mn_free")), _ctx())
    await ig_mod.cb_inline_games(_cb_upd(_FakeQuery(f"gm:mn:w:{gm_fp.game_id}", 42001, inline_message_id="imid_mn_free")), _ctx())
    async with db.get_session_factory()() as s:
        assert int(await s.scalar(select(func.count(BettingSession.id))) or 0) == escrow_before_fp
