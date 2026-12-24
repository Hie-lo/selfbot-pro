"""
تست‌های جامع فاز ۲۰ (بازی آنلاین اسم فامیل `EsmFamilGame` + ورود مرحله‌ای از پی‌وی ربات):
  • نرمال‌سازی فارسی و اعتبارسنجی ضدهرزنامه (آرش->ا، رئیس/پائیز/سیب زمینی، رد بببب/لاتین/عدد/تک‌حرف/چندخطی، تشخیص تکراری آب سیب/آب‌سیب/اب سیب)
  • ایجاد تنبل لابی اینلاین (gid="0") بدون نشت حافظه و رد افراد غیرمیزبان بدون ساخت سشن/DB
  • لابی میزبان (تایمر ۶۰/۹۰/۱۲۰، راند ۱/۳، انتقال میزبانی هنگام خروج، لغو روی خالی‌شدن، سقف ۶ نفر)
  • ورود مرحله‌ای کلمات در پی‌وی با دیپ‌لینک `/start ef_<gid>` (آزاد برای مهمان، رد چندخطی، گارد دابل‌کلیک ردکردن، ازسرگیری و پاک‌سازی state)
  • تایمر ارفاقی ۱۵ ثانیه‌ای نفر اول (بدون افزایش زمان باقیمانده، هشدار پی‌وی، لغو تایمر در پایان/evict)
  • حالت همیشه-فعال بازبینی و اعتراض (رای حدنصاب، بازگشت امتیاز بدون جمع‌شدن تکراری، چند راند، تسویه یک‌باره ضدتقلب 0-score)
  • بهداشت کامل Phase 17 (HTML/BiDi ایمن، نبود ایموجی ممنوعه، callback <= ۶۴ بایت، کارت ۶×۶ زیر ۴۰۰۰ کاراکتر)
"""

from __future__ import annotations

import asyncio
import os
import tempfile
import time
from types import SimpleNamespace

import pytest

_TMP_DIR = tempfile.mkdtemp(prefix="selfbot_phase20_ef_")
_DB_FILE = os.path.join(_TMP_DIR, "test_phase20_ef.db")
os.environ.setdefault("DATABASE_URL", f"sqlite+aiosqlite:///{_DB_FILE}")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("SESSION_SECRET_KEY", "test_secret_key_for_ci_32_bytes_min")

from sqlalchemy import select  # noqa: E402

from bot import handlers as h_mod  # noqa: E402
from bot import inline_games as ig_mod  # noqa: E402
from core import games_engine as ge  # noqa: E402
from core import runtime  # noqa: E402
from core.games_engine import (  # noqa: E402
    ESM_FAMIL_CATEGORIES,
    EsmFamilGame,
    esm_compare_key,
    validate_esm_word,
)
from database import db  # noqa: E402
from database.models import Base, UserGameStat  # noqa: E402
from tests.test_ui_hygiene_phase17 import (  # noqa: E402
    _assert_rtl_safe,
    _assert_valid_telegram_html,
)

FORBIDDEN_BIDI_L = ("ℹ️", "🆔", "🆘", "🆓", "🅰️")


class _FakeMsg:
    def __init__(self, chat_id: int = 100, message_id: int = 200, text: str = "") -> None:
        self.chat_id = chat_id
        self.message_id = message_id
        self.text = text
        self.replies: list[tuple[str, object]] = []

    async def reply_text(self, text: str, reply_markup=None, parse_mode=None, **kwargs):
        self.replies.append((text, reply_markup))
        return SimpleNamespace(chat_id=self.chat_id, message_id=self.message_id + len(self.replies))


class _FakeBot:
    def __init__(self, username: str = "selfer_pro_bot") -> None:
        self.username = username
        self.sent: list[tuple[int, str, object]] = []
        self.edits: list[tuple[str | None, str, object]] = []

    async def send_message(self, chat_id: int, text: str, reply_markup=None, parse_mode=None, **kwargs):
        self.sent.append((int(chat_id), text, reply_markup))
        return SimpleNamespace(chat_id=chat_id, message_id=900 + len(self.sent))

    async def edit_message_text(
        self,
        *,
        text: str,
        reply_markup=None,
        inline_message_id: str | None = None,
        chat_id: int | None = None,
        message_id: int | None = None,
        parse_mode=None,
        **kwargs,
    ):
        self.edits.append((inline_message_id, text, reply_markup))


class _FakeQuery:
    def __init__(
        self,
        data: str,
        user_id: int,
        *,
        first_name: str = "کاربر",
        inline_message_id: str = "imid-ef-1",
        message: _FakeMsg | None = None,
    ) -> None:
        self.data = data
        self.from_user = SimpleNamespace(
            id=user_id,
            first_name=first_name,
            last_name="",
            username=f"u{user_id}",
            is_bot=False,
        )
        self.inline_message_id = inline_message_id if message is None else None
        self.message = message
        self.answers: list[tuple[str, bool]] = []
        self.edits: list[tuple[str, object]] = []

    async def answer(self, text: str = "", show_alert: bool = False):
        self.answers.append((text or "", bool(show_alert)))

    async def edit_message_text(self, text: str, reply_markup=None, parse_mode=None, **kwargs):
        self.edits.append((text, reply_markup))


class _Ctx:
    def __init__(self, bot: _FakeBot | None = None, args: list[str] | None = None) -> None:
        self.bot = bot or _FakeBot()
        self.user_data: dict = {}
        self.args: list[str] = list(args or [])


class _FakeInlineQuery:
    def __init__(self, query: str, user_id: int, first_name: str = "بازیکن") -> None:
        self.query = query
        self.from_user = SimpleNamespace(
            id=user_id,
            first_name=first_name,
            last_name="",
            username=f"u{user_id}",
            is_bot=False,
        )
        self.results = None

    async def answer(self, results, **kwargs):
        self.results = list(results)


async def _reset_db() -> None:
    ge.clear_all_games()
    await db.close_db()
    db_url = os.environ.get("DATABASE_URL", "")
    path_part = db_url.replace("sqlite+aiosqlite:///", "") if db_url.startswith("sqlite+aiosqlite:///") else _DB_FILE
    if path_part and os.path.exists(path_part):
        try:
            os.remove(path_part)
        except OSError:
            pass
    await db.init_db()
    runtime.bot_username = "selfer_pro_bot"


def _assert_ef_hygiene(text: str, markup=None) -> None:
    _assert_valid_telegram_html(text, "ef")
    _assert_rtl_safe(text, "ef")
    assert len(text) < 4000
    for em in FORBIDDEN_BIDI_L:
        assert em not in text, f"Forbidden BiDi-L emoji {em!r} in text"
    if markup is not None:
        for row in getattr(markup, "inline_keyboard", []):
            for btn in row:
                for em in FORBIDDEN_BIDI_L:
                    assert em not in (btn.text or "")
                if getattr(btn, "callback_data", None):
                    assert len(btn.callback_data.encode("utf-8")) <= 64


def test_persian_word_normalization_and_validation() -> None:
    ok, w1, _ = validate_esm_word("آرش", "ا")
    assert ok and w1 == "آرش"
    ok2, _, _ = validate_esm_word("رئیس", "ر")
    assert ok2
    ok3, _, _ = validate_esm_word("پائیز", "پ")
    assert ok3
    ok4, w4, _ = validate_esm_word("  سیب   زمینی ", "س")
    assert ok4 and w4 == "سیب زمینی"

    # Anti-spam & invalid rejections
    assert validate_esm_word("بببب", "ب")[0] is False
    assert validate_esm_word("ali", "ا")[0] is False
    assert validate_esm_word("۱۲۳", "ا")[0] is False
    assert validate_esm_word("123", "ا")[0] is False
    assert validate_esm_word("ا", "ا")[0] is False
    assert validate_esm_word("آرش\nبابک", "ا")[0] is False
    assert validate_esm_word("آرش\rبابک", "ا")[0] is False

    # Duplicate key equivalence: آب سیب / آب‌سیب / اب سیب
    k1 = esm_compare_key("آب سیب")
    k2 = esm_compare_key("آب\u200cسیب")
    k3 = esm_compare_key("اب سیب")
    assert k1 == k2 == k3 == "ابسیب"


@pytest.mark.asyncio
async def test_lazy_inline_creation_and_nonhost_rejection_zero_leak() -> None:
    await _reset_db()
    host = await db.create_user(1001, "میزبان", "host1")
    ctx = _Ctx()

    # Inline query does NOT allocate any EsmFamilGame in GAMES
    iq = _FakeInlineQuery("اسم فامیل", 1001, "میزبان")
    await ig_mod.inline_game_query(SimpleNamespace(inline_query=iq), ctx)
    assert iq.results and any(r.id == f"gm-ef-{host['id']}" for r in iq.results)
    assert len(ge._games_by_id) == 0

    # Non-host pressing tm/rd/st/x/lv on gid="0" gets rejected WITHOUT creating DB/memory game
    for act in ("tm", "rd", "st", "x", "lv"):
        q = _FakeQuery(f"gm:ef:{act}:0:{host['id']}", 2002, first_name="غریبه")
        await ig_mod.cb_inline_games(SimpleNamespace(callback_query=q), ctx)
        assert len(ge._games_by_id) == 0, f"Leak on action {act}"
        assert q.answers

    # First valid join on gid="0" creates ONE EsmFamilGame and adds joiner
    qj = _FakeQuery(f"gm:ef:j:0:{host['id']}", 2002, first_name="علی")
    await ig_mod.cb_inline_games(SimpleNamespace(callback_query=qj), ctx)
    assert len(ge._games_by_id) == 1
    g = next(iter(ge._games_by_id.values()))
    assert isinstance(g, EsmFamilGame)
    assert g.player_ids() == [1001, 2002]


@pytest.mark.asyncio
async def test_lobby_config_host_transfer_and_pv_step_by_step_guest_flow() -> None:
    await _reset_db()
    host = await db.create_user(1101, "سارا", "sara")
    ctx = _Ctx()

    # Create via host timer click -> host joins as solo; test host transfer & leave
    q_tm = _FakeQuery(f"gm:ef:tm:0:{host['id']}", 1101, first_name="سارا")
    await ig_mod.cb_inline_games(SimpleNamespace(callback_query=q_tm), ctx)
    g = next(iter(ge._games_by_id.values()))
    assert g.timer_seconds == 120  # 90 -> 120
    await ig_mod.cb_inline_games(SimpleNamespace(callback_query=_FakeQuery(f"gm:ef:tm:{g.game_id}", 1101)), ctx)
    assert g.timer_seconds == 60
    await ig_mod.cb_inline_games(SimpleNamespace(callback_query=_FakeQuery(f"gm:ef:rd:{g.game_id}", 1101)), ctx)
    assert g.total_rounds == 3

    # Unregistered guest 5505 joins (NO DB user needed!)
    await ig_mod.cb_inline_games(SimpleNamespace(callback_query=_FakeQuery(f"gm:ef:j:{g.game_id}", 5505, first_name="مهمان")), ctx)
    assert g.player_ids() == [1101, 5505]

    # Host leaves -> host transfers to guest 5505!
    await ig_mod.cb_inline_games(SimpleNamespace(callback_query=_FakeQuery(f"gm:ef:lv:{g.game_id}", 1101)), ctx)
    assert g.host_id == 5505
    assert g.player_ids() == [5505]

    # Solo start blocked
    q_st_solo = _FakeQuery(f"gm:ef:st:{g.game_id}", 5505, first_name="مهمان")
    await ig_mod.cb_inline_games(SimpleNamespace(callback_query=q_st_solo), ctx)
    assert g.status == "lobby"

    # Host re-joins and new host 5505 starts game
    await ig_mod.cb_inline_games(SimpleNamespace(callback_query=_FakeQuery(f"gm:ef:j:{g.game_id}", 1101, first_name="سارا")), ctx)
    await ig_mod.cb_inline_games(SimpleNamespace(callback_query=_FakeQuery(f"gm:ef:st:{g.game_id}", 5505, first_name="مهمان")), ctx)
    assert g.status == "playing"
    letter = g.current_letter

    # Guest 5505 triggers /start ef_<gid> through real cmd_start -> bypasses onboarding & sets ef_input
    ctx_guest = _Ctx(ctx.bot, args=[f"ef_{g.game_id}"])
    pv_msg = _FakeMsg(chat_id=5505, message_id=1, text=f"/start ef_{g.game_id}")
    upd_start = SimpleNamespace(
        effective_user=SimpleNamespace(id=5505, first_name="مهمان", last_name="", username="guest5505", is_bot=False),
        effective_chat=SimpleNamespace(id=5505, type="private"),
        effective_message=pv_msg,
        message=pv_msg,
    )
    await h_mod.cmd_start(upd_start, ctx_guest)
    assert ctx_guest.user_data.get("ef_input") == {"gid": g.game_id, "round": 1}
    pv_prompt_txt = pv_msg.replies[-1][0]
    assert "ستون 1 از 6" in pv_prompt_txt and "⬜⬜⬜⬜⬜⬜" in pv_prompt_txt and "<blockquote>" in pv_prompt_txt
    _assert_ef_hygiene(pv_prompt_txt, pv_msg.replies[-1][1])

    # Multiline rejection stays on category 0
    m_multi = _FakeMsg(chat_id=5505, message_id=2, text="خطاول\nخطدوم")
    handled = await ig_mod.handle_esm_famil_text_input(
        SimpleNamespace(
            effective_user=upd_start.effective_user,
            effective_chat=upd_start.effective_chat,
            effective_message=m_multi,
            message=m_multi,
        ),
        ctx_guest,
    )
    assert handled is True
    assert g.next_unanswered_index(5505) == 0

    # Double-click skip guard: clicking skip twice on cat 0 ONLY skips cat 0!
    sk_cb = f"gm:ef:sk:{g.game_id}:1:0"
    q_sk1 = _FakeQuery(sk_cb, 5505, message=_FakeMsg(chat_id=5505, message_id=10))
    q_sk2 = _FakeQuery(sk_cb, 5505, message=_FakeMsg(chat_id=5505, message_id=10))
    await ig_mod.cb_inline_games(SimpleNamespace(callback_query=q_sk1), ctx_guest)
    await ig_mod.cb_inline_games(SimpleNamespace(callback_query=q_sk2), ctx_guest)
    assert g.next_unanswered_index(5505) == 1
    assert g.submissions[5505][0] == ""
    assert g.submissions[5505][1] is None

    # Re-opening /start ef_<gid> resumes on exact unanswered category 1
    pv_resume = _FakeMsg(chat_id=5505, message_id=11)
    await ig_mod.handle_esm_famil_deeplink(
        SimpleNamespace(
            effective_user=upd_start.effective_user,
            effective_chat=upd_start.effective_chat,
            effective_message=pv_resume,
        ),
        ctx_guest,
        g.game_id,
    )
    assert "2 از 6" in pv_resume.replies[-1][0]

    # Navigating back_main cleans ef_input cleanly
    q_back = _FakeQuery("back_main", 5505, message=_FakeMsg(chat_id=5505, message_id=12))
    await h_mod.cb_back_main(SimpleNamespace(callback_query=q_back, effective_user=upd_start.effective_user), ctx_guest)
    assert "ef_input" not in ctx_guest.user_data

    # Stop background timer cleanly
    g.cancel_timer()


@pytest.mark.asyncio
async def test_first_finisher_15s_grace_pv_alert_never_extends_and_evict_cancels_timer() -> None:
    await _reset_db()
    g = EsmFamilGame(
        game_id="efgrace1",
        msg_key="mk-grace",
        game_type="esm_famil",
        host_db_id=1,
        host_tg_id=101,
        host_name="الف",
        created_at=time.monotonic(),
        last_activity_at=time.monotonic(),
        host_id=101,
        players=[{"id": 101, "name": "الف"}, {"id": 202, "name": "ب"}],
        timer_seconds=90,
    )
    ge.register_game(g)
    g.start_new_round()
    g.pv_chat_ids = {101: 101, 202: 202}
    bot = _FakeBot()
    g.timer_task = asyncio.create_task(ig_mod._ef_timer_loop(bot, g))

    # Player 101 finishes all 6 categories
    for i in range(5):
        g.submit_word(101, i, f"{g.current_letter}لامت")
    g.submit_word(101, 5, f"{g.current_letter}لیوان")
    await ig_mod._after_ef_step(bot, g, 101, None, pv_chat_id=101)

    assert g.stop_triggered_by == 101
    assert g.round_deadline - time.monotonic() <= 15.2
    # Player 202 received 15s PV alert
    assert any(cid == 202 and "۱۵" not in txt and "15" in txt for cid, txt, _ in bot.sent)

    # Never extends deadline when remaining <= 15s
    g2 = EsmFamilGame(
        game_id="efgrace2",
        msg_key="mk-grace2",
        game_type="esm_famil",
        host_db_id=1,
        host_tg_id=101,
        host_name="الف",
        created_at=time.monotonic(),
        last_activity_at=time.monotonic(),
        host_id=101,
        players=[{"id": 101, "name": "الف"}, {"id": 202, "name": "ب"}],
        timer_seconds=10,
    )
    ge.register_game(g2)
    now = time.monotonic()
    g2.start_new_round(now_mono=now)
    orig_deadline = g2.round_deadline
    g2.apply_first_finisher_grace(101, now_mono=now + 2.0)
    assert g2.round_deadline == orig_deadline

    # evict_expired_games cancels active timer_task cleanly
    timer_ref = g.timer_task
    assert timer_ref is not None and not timer_ref.done()
    evicted = ge.evict_expired_games(now_mono=time.monotonic() + ge.IDLE_EXPIRY_SECONDS + 10.0)
    assert evicted >= 1
    await asyncio.sleep(0)
    assert timer_ref.cancelled() or timer_ref.done()


@pytest.mark.asyncio
async def test_review_dispute_idempotent_multiround_and_settlement() -> None:
    await _reset_db()
    u1 = await db.create_user(3001, "نفر۱", "u3001")
    u2 = await db.create_user(3002, "نفر۲", "u3002")
    u3 = await db.create_user(3003, "نفر۳", "u3003")

    g = EsmFamilGame(
        game_id="efrev1",
        msg_key="mk-rev",
        game_type="esm_famil",
        host_db_id=u1["id"],
        host_tg_id=3001,
        host_name="نفر۱",
        created_at=time.monotonic(),
        last_activity_at=time.monotonic(),
        host_id=3001,
        players=[{"id": 3001, "name": "نفر۱"}, {"id": 3002, "name": "نفر۲"}, {"id": 3003, "name": "نفر۳"}],
        total_rounds=2,
    )
    ge.register_game(g)
    g.start_new_round()
    g.current_letter = "ا"
    g.used_letters = ["ا"]
    # Same normalized word for u1 & u2 in cat 0 (5 pts each), unique in cat 1 for u3 (10 pts)
    g.submissions[3001] = ["آب سیب", "", "", "", "", ""]
    g.submissions[3002] = ["آب\u200cسیب", "", "", "", "", ""]
    g.submissions[3003] = ["", "ابراهیم", "", "", "", ""]
    g.end_round_to_results()

    res_txt, res_kb = ig_mod.render_ef_round_results_card(g)
    _assert_ef_hygiene(res_txt, res_kb)
    cb_all = [b.callback_data for row in res_kb.inline_keyboard for b in row if b.callback_data]
    assert f"gm:ef:rev:{g.game_id}" in cb_all
    assert g.round_scores[3001] == 5
    assert g.round_scores[3002] == 5
    assert g.round_scores[3003] == 10

    # Open review mode and dispute u1's cat 0 word (3 players -> threshold = 2)
    ctx = _Ctx()
    await ig_mod.cb_inline_games(SimpleNamespace(callback_query=_FakeQuery(f"gm:ef:rev:{g.game_id}", 3002)), ctx)
    assert g.status == "review"
    await ig_mod.cb_inline_games(SimpleNamespace(callback_query=_FakeQuery(f"gm:ef:rv:{g.game_id}:0:0", 3002)), ctx)
    assert g.round_scores[3001] == 5  # 1/2 votes -> still valid
    await ig_mod.cb_inline_games(SimpleNamespace(callback_query=_FakeQuery(f"gm:ef:rv:{g.game_id}:0:0", 3003)), ctx)
    # 2/2 votes -> u1 rejected (0), u2 now unique (10)!
    assert g.round_scores[3001] == 0
    assert g.round_scores[3002] == 10
    # Unvote restores cleanly without double-counting prior_scores
    await ig_mod.cb_inline_games(SimpleNamespace(callback_query=_FakeQuery(f"gm:ef:rv:{g.game_id}:0:0", 3003)), ctx)
    assert g.round_scores[3001] == 5
    assert g.round_scores[3002] == 5

    # Advance to round 2 -> freezes round 1 into prior_scores
    await ig_mod.cb_inline_games(SimpleNamespace(callback_query=_FakeQuery(f"gm:ef:nx:{g.game_id}", 3001)), ctx)
    assert g.current_round == 2
    assert g.prior_scores == {3001: 5, 3002: 5, 3003: 10}
    assert g.current_letter != "ا"
    g.submissions[3003][0] = f"{g.current_letter}لفبا"
    g.end_round_to_results()
    g.cancel_timer()

    # Finalize match settles loyalty ONCE under g.settled
    await ig_mod.cb_inline_games(SimpleNamespace(callback_query=_FakeQuery(f"gm:ef:fin:{g.game_id}", 3001)), ctx)
    assert g.settled is True
    assert g.status == "finished"
    u3_after = await db.get_user(3003)
    assert int(u3_after["loyalty_points"]) > 0

    async with db.get_session_factory()() as session:
        rows = (
            await session.execute(select(UserGameStat).where(UserGameStat.game_key == "esm_famil"))
        ).scalars().all()
        assert len(rows) >= 2

    # Second fin click must NOT double-pay!
    pts_before = int((await db.get_user(3003))["loyalty_points"])
    await ig_mod.cb_inline_games(SimpleNamespace(callback_query=_FakeQuery(f"gm:ef:fin:{g.game_id}", 3001)), ctx)
    pts_after = int((await db.get_user(3003))["loyalty_points"])
    assert pts_before == pts_after

    # 0-score anti-farm settlement awards 0 coins!
    u4 = await db.create_user(4001, "صفر۱", "u4001")
    u5 = await db.create_user(4002, "صفر۲", "u4002")
    g_zero = EsmFamilGame(
        game_id="efzero",
        msg_key="mk-zero",
        game_type="esm_famil",
        host_db_id=u4["id"],
        host_tg_id=4001,
        host_name="صفر۱",
        created_at=time.monotonic(),
        last_activity_at=time.monotonic(),
        host_id=4001,
        players=[{"id": 4001, "name": "صفر۱"}, {"id": 4002, "name": "صفر۲"}],
    )
    ge.register_game(g_zero)
    g_zero.start_new_round()
    g_zero.end_round_to_results()
    notes_zero = await ig_mod._settle_ef_rewards(g_zero)
    assert notes_zero
    assert int((await db.get_user(4001))["loyalty_points"]) == 0
    assert int((await db.get_user(4002))["loyalty_points"]) == 0


def test_worst_case_6x6_html_bidi_and_length() -> None:
    players = [
        {"id": 100 + i, "name": f"Player<{i}> & کاربر_{i}" * 2}
        for i in range(6)
    ]
    now = time.monotonic()
    g = EsmFamilGame(
        game_id="ef6x6",
        msg_key="mk-6x6",
        game_type="esm_famil",
        host_db_id=1,
        host_tg_id=100,
        host_name=players[0]["name"],
        created_at=now,
        last_activity_at=now,
        players=players,
        total_rounds=3,
    )
    g.start_new_round()
    g.current_letter = "س"
    for idx, p in enumerate(players):
        g.submissions[p["id"]] = [f"ساختمان شماره {idx}_{c}" for c in range(len(ESM_FAMIL_CATEGORIES))]

    lobby_t, lobby_kb = ig_mod.render_ef_lobby_card("0", host_db_id=1, host_name=players[0]["name"], players=players)
    _assert_ef_hygiene(lobby_t, lobby_kb)

    play_t, play_kb = ig_mod.render_ef_playing_card(g, "selfer_pro_bot")
    _assert_ef_hygiene(play_t, play_kb)

    g.end_round_to_results()
    res_t, res_kb = ig_mod.render_ef_round_results_card(g)
    _assert_ef_hygiene(res_t, res_kb)

    g.status = "review"
    rev_t, rev_kb = ig_mod.render_ef_review_card(g)
    _assert_ef_hygiene(rev_t, rev_kb)

    fin_t, fin_kb = ig_mod.render_ef_finished_card(g, reward_notes=["🏅 جایزه آزمایشی"])
    _assert_ef_hygiene(fin_t, fin_kb)


@pytest.mark.asyncio
async def test_phase21b_expandable_cards_column_toggle_and_fancy_latin_rtl() -> None:
    await _reset_db()
    fancy_players = [
        {"id": 7101, "name": "Darci"},
        {"id": 7102, "name": "Arshia Rad"},
        {"id": 7103, "name": "ᵗ𝑴𝒆𝒘ᵗ"},
        {"id": 7104, "name": "n.m🐣🌻"},
        {"id": 7105, "name": "بی‌نام بدون پاسخ"},
    ]
    g = EsmFamilGame(
        game_id="ef21b",
        msg_key="mk-21b",
        game_type="esm_famil",
        host_db_id=1,
        host_tg_id=7101,
        host_name="Darci",
        created_at=time.monotonic(),
        last_activity_at=time.monotonic(),
        host_id=7101,
        players=fancy_players,
        total_rounds=2,
    )
    ge.register_game(g)
    g.start_new_round()
    g.current_letter = "س"

    # PV prompt RTL check + completion summary blockquote
    p_txt, p_kb = ig_mod._build_ef_pv_prompt(g, 3)  # غذا (3 greens, 3 whites)
    _assert_ef_hygiene(p_txt, p_kb)
    assert "ستون 4 از 6" in p_txt and "🟩🟩🟩⬜⬜⬜" in p_txt and "🍲" in p_txt

    # Word submissions:
    # 7101 (Darci): unique in cat 0 (سارا -> 10)
    # 7102 (Arshia Rad): submitted word in cat 0 (سمیه), rejected by majority in review -> ALL words rejected!
    # 7103 (ᵗ𝑴𝒆𝒘ᵗ) & 7104 (n.m🐣🌻): duplicate in cat 3 food (سالاد -> 5)
    # 7105: submitted NOTHING!
    g.submissions[7101] = ["سارا", None, None, None, None, None]
    g.submissions[7102] = ["سمیه", None, None, None, None, None]
    g.submissions[7103] = [None, None, None, "سالاد", None, None]
    g.submissions[7104] = [None, None, None, "سالاد", None, None]
    g.submissions[7105] = ["", "", "", "", "", ""]

    # Reject 7102's sole submitted word in cat 0 (5 players -> threshold = 3)
    for voter in (7101, 7103, 7104):
        g.dispute_votes.setdefault((0, 1), set()).add(voter)
    g.end_round_to_results()

    # Check PV summary box includes category icons
    bot = _FakeBot()
    await ig_mod._after_ef_step(bot, g, 7101, None, pv_chat_id=7101)
    assert any("<blockquote>" in txt and "👤 اسم:" in txt for _c, txt, _kb in bot.sent)

    # 1) Default "player" view checks
    res_p, kb_p = ig_mod.render_ef_round_results_card(g)
    _assert_ef_hygiene(res_p, kb_p)
    assert "<blockquote expandable>" in res_p
    assert "🟢 10" in res_p and "🟡 5" in res_p and "🔴 0 (رد شد)" in res_p
    # Player 7102 with 0 round score STILL gets expandable blockquote (not "کلمه‌ای ثبت نکرد")!
    assert "\u200f▫️ <b>\u2068Arshia Rad\u2069</b> — امتیاز دور: 0\n<blockquote expandable>" in res_p
    # Player 7105 with 0 submitted words gets collapsed single line without blockquote
    assert "\u200f▫️ <b>\u2068بی‌نام بدون پاسخ\u2069</b> — کلمه‌ای ثبت نکرد" in res_p
    # ZERO middot-joined player lines & every fancy name line has \u200f + \u2068...\u2069
    assert " · " not in res_p
    for nm in ("Darci", "Arshia Rad", "ᵗ𝑴𝒆𝒘ᵗ", "n.m🐣🌻"):
        assert f"\u2068{nm}\u2069" in res_p
        for ln in res_p.splitlines():
            if nm in ln:
                assert ln.startswith("\u200f")

    # 2) Non-player cannot toggle view mode
    ctx = _Ctx()
    q_bad_vm = _FakeQuery(f"gm:ef:vm:{g.game_id}", 99999)
    await ig_mod.cb_inline_games(SimpleNamespace(callback_query=q_bad_vm), ctx)
    assert q_bad_vm.answers[-1][1] is True and not q_bad_vm.edits

    # 3) Player toggles gm:ef:vm -> "column" view
    q_vm1 = _FakeQuery(f"gm:ef:vm:{g.game_id}", 7103)
    await ig_mod.cb_inline_games(SimpleNamespace(callback_query=q_vm1), ctx)
    assert g.results_view_mode == "column"
    res_c, kb_c = q_vm1.edits[-1]
    _assert_ef_hygiene(res_c, kb_c)
    assert "مقایسه ستونی" in res_c
    # Empty category 1 (فامیل) has NO empty blockquote!
    assert "\u200f🏡 <b>فامیل</b> — بدون پاسخ" in res_c
    assert "<blockquote></blockquote>" not in res_c
    assert "<blockquote expandable></blockquote>" not in res_c
    # Button label flipped to نمای نفری
    vm_btn = [b.text for row in kb_c.inline_keyboard for b in row if b.callback_data == f"gm:ef:vm:{g.game_id}"]
    assert vm_btn == ["🔀 نمای نفری"]

    # Review -> Back (rdn) preserves results_view_mode == "column"
    await ig_mod.cb_inline_games(SimpleNamespace(callback_query=_FakeQuery(f"gm:ef:rev:{g.game_id}", 7103)), ctx)
    assert g.status == "review"
    # Clicking vm while in review phase rejects cleanly!
    q_vm_rev = _FakeQuery(f"gm:ef:vm:{g.game_id}", 7103)
    await ig_mod.cb_inline_games(SimpleNamespace(callback_query=q_vm_rev), ctx)
    assert not q_vm_rev.edits
    await ig_mod.cb_inline_games(SimpleNamespace(callback_query=_FakeQuery(f"gm:ef:rdn:{g.game_id}", 7103)), ctx)
    assert g.results_view_mode == "column"

    # Advancing to round 2 resets results_view_mode to "player"
    await ig_mod.cb_inline_games(SimpleNamespace(callback_query=_FakeQuery(f"gm:ef:nx:{g.game_id}", 7101)), ctx)
    assert g.results_view_mode == "player"
    g.cancel_timer()

    # Finished card preserves collapsed <blockquote expandable> cards below podium
    g.submissions[7101] = [f"{g.current_letter}پیده", None, None, None, None, None]
    g.end_round_to_results()
    fin_t, fin_kb = ig_mod.render_ef_finished_card(g, reward_notes=["🎉 <b>پاداش</b>"])
    _assert_ef_hygiene(fin_t, fin_kb)
    assert "<blockquote expandable>" in fin_t and "پایان بازی اسم فامیل" in fin_t

    # Worst-case 6x6 max-length words stress test across player, column, review, finished
    p6 = [{"id": 800 + i, "name": f"Darci_{i} ᵗ𝑴𝒆𝒘ᵗ & <Tag>" * 2} for i in range(6)]
    g6 = EsmFamilGame(
        game_id="ef6w",
        msg_key="mk-6w",
        game_type="esm_famil",
        host_db_id=1,
        host_tg_id=800,
        host_name=p6[0]["name"],
        created_at=time.monotonic(),
        last_activity_at=time.monotonic(),
        players=p6,
        total_rounds=1,
    )
    g6.start_new_round()
    g6.current_letter = "ط"
    for i, p in enumerate(p6):
        g6.submissions[p["id"]] = [f"طاها کلمه طولانی آزمایشی شماره {i}_{c}"[:30] for c in range(6)]
    g6.end_round_to_results()

    for mode in ("player", "column"):
        g6.results_view_mode = mode
        rt, rk = ig_mod.render_ef_round_results_card(g6)
        assert len(rt) < 4000
        _assert_ef_hygiene(rt, rk)
    ft, fk = ig_mod.render_ef_finished_card(g6)
    assert len(ft) < 4000
    _assert_ef_hygiene(ft, fk)
