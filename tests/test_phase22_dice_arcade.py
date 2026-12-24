"""
تست‌های جامع فاز ۲۲: بازی‌های شرطی انیمیشنی تلگرام (🎰، 🎲، 🏀، 🎯، 🎳)
  • ریاضیات ضدآربیتراژ و EV < 1.0 و گرد کردن floor روی شرط‌های کوچک
  • پارس اکید مبلغ شرط، قفل ریپلای روی میزبان و پاک‌سازی پرامپت‌های قدیمی
  • گارد ضدتقلب PTB 21.5 (forward_origin / via_bot / اولین پرتاب / قفل انصراف بعد از پرتاب)
  • چرخه کامل تک‌نفره PvE (برد، برگشت ۱x در BAR جفت، انصراف، تخلیه نرم)
  • چرخه کامل گروهی PvP (عضویت، فرد ثبت‌نام‌نشده، تساوی‌شکن، کارمزد زنده، sweeper)
  • اطلاعیه اینلاین عضویت در گروه (gm:hp:dc)، /dice، /start dice_menu و بهداشت HTML/RTL
"""

from __future__ import annotations

import asyncio
from html.parser import HTMLParser
import os
import pathlib
import re
import sys
import tempfile
from types import SimpleNamespace
import unicodedata

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("DB_NAME", "x")
os.environ.setdefault("DB_USER", "x")
os.environ.setdefault("DB_PASS", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")

import bot.dice_arcade_panel as da_panel  # noqa: E402
import bot.handlers as handlers  # noqa: E402
import bot.inline_games as ig_mod  # noqa: E402
from core import dice_arcade as da  # noqa: E402
from core import economy_settings as eco_set  # noqa: E402
from core import entitlements, games_engine as ge, loyalty, runtime  # noqa: E402
from core.betting_engine import BetTierPolicy  # noqa: E402
from database import db  # noqa: E402

# غیرفعال‌سازی تاخیر ۲.۵ ثانیه‌ای انیمیشن در تست‌ها
da_panel.DICE_ANIMATION_DELAY_SECONDS = 0.0

_BANNED_BIDI_EMOJIS = ("ℹ️", "ℹ", "🆔", "🆘", "🆓", "🅰️", "🅰")
_FA_CHAR_RE = re.compile(r"[\u0600-\u06FF]")


class _StrictHTMLValidator(HTMLParser):
    SUPPORTED_TAGS = frozenset({
        "b", "strong", "i", "em", "u", "ins", "s", "strike", "del",
        "code", "pre", "a", "blockquote", "tg-spoiler", "tg-emoji",
    })
    SUPPORTED_ENTITIES = frozenset({"lt", "gt", "amp", "quot"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.stack: list[str] = []
        self.errors: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        tl = tag.lower()
        if tl not in self.SUPPORTED_TAGS:
            self.errors.append(f"Unsupported tag <{tag}>")
        if any(p in ("code", "pre") for p in self.stack) and not (self.stack[-1] == "pre" and tl == "code"):
            self.errors.append(f"Nested <{tag}> inside <{self.stack[-1]}>")
        self.stack.append(tl)

    def handle_endtag(self, tag: str) -> None:
        tl = tag.lower()
        if not self.stack:
            self.errors.append(f"Stray </{tag}>")
            return
        top = self.stack.pop()
        if top != tl:
            self.errors.append(f"Expected </{top}> got </{tag}>")

    def handle_startendtag(self, tag: str, attrs) -> None:
        self.errors.append(f"Self-closing <{tag}/>")

    def handle_entityref(self, name: str) -> None:
        if name.lower() not in self.SUPPORTED_ENTITIES:
            self.errors.append(f"Unsupported entity &{name};")

    def handle_data(self, data: str) -> None:
        if "<" in data:
            self.errors.append(f"Unescaped '<': {data[:40]!r}")
        if any(p in ("code", "pre") for p in self.stack) and "\u200f" in data:
            self.errors.append("RLM inside code/pre")


def _first_strong_bidi(line: str) -> str | None:
    stripped = re.sub(r"</?[a-zA-Z][^>]*>", "", line)
    for ch in stripped:
        b = unicodedata.bidirectional(ch)
        if b in ("L", "R", "AL"):
            return b
    return None


def _assert_hygiene(text: str, kb, label: str) -> None:
    assert len(text) < 4000, f"{label}: text too long ({len(text)})"
    for em in _BANNED_BIDI_EMOJIS:
        assert em not in text, f"{label}: banned emoji {em!r} in text"
    p = _StrictHTMLValidator()
    p.feed(text)
    p.close()
    assert not p.stack, f"{label}: unclosed tags {p.stack}"
    assert not p.errors, f"{label}: HTML errors {p.errors}"
    for idx, ln in enumerate(text.splitlines(), 1):
        if _FA_CHAR_RE.search(ln):
            assert _first_strong_bidi(ln) != "L", f"{label} L{idx} flips LTR: {ln!r}"
    if kb is not None:
        for row in kb.inline_keyboard:
            for btn in row:
                assert "<" not in btn.text and ">" not in btn.text, f"{label}: HTML in button {btn.text!r}"
                for em in _BANNED_BIDI_EMOJIS:
                    assert em not in btn.text, f"{label}: banned emoji in button {btn.text!r}"
                if btn.callback_data is not None:
                    assert len(btn.callback_data.encode("utf-8")) <= 64, (
                        f"{label}: callback_data > 64 bytes: {btn.callback_data!r}"
                    )


class _FakeSentMsg:
    _seq = 5000

    def __init__(self, chat_id: int, text: str, reply_markup=None, message_id: int | None = None):
        _FakeSentMsg._seq += 1
        self.chat_id = chat_id
        self.message_id = message_id or _FakeSentMsg._seq
        self.text = text
        self.reply_markup = reply_markup


class _FakeBot:
    def __init__(self, username: str = "selfer_pro_bot") -> None:
        self.username = username
        self.sent: list[dict] = []
        self.edits: list[dict] = []

    async def send_message(self, chat_id: int, text: str, reply_markup=None, **kwargs):
        m = _FakeSentMsg(chat_id, text, reply_markup)
        self.sent.append({"chat_id": chat_id, "text": text, "reply_markup": reply_markup, "message_id": m.message_id, **kwargs})
        return m

    async def edit_message_text(self, chat_id: int, message_id: int, text: str, reply_markup=None, **kwargs):
        self.edits.append({"chat_id": chat_id, "message_id": message_id, "text": text, "reply_markup": reply_markup, **kwargs})


def _make_ctx(bot: _FakeBot | None = None):
    return SimpleNamespace(bot=bot or _FakeBot(), user_data={}, args=[])


class _FakeMessage:
    _seq = 7000

    def __init__(
        self,
        *,
        chat_id: int,
        chat_type: str = "private",
        from_user_id: int = 1001,
        first_name: str = "Player",
        text: str | None = None,
        dice: SimpleNamespace | None = None,
        reply_to_message: SimpleNamespace | None = None,
        forward_origin=None,
        via_bot=None,
        message_id: int | None = None,
    ) -> None:
        _FakeMessage._seq += 1
        self.chat_id = chat_id
        self.message_id = message_id or _FakeMessage._seq
        self.chat = SimpleNamespace(id=chat_id, type=chat_type)
        self.from_user = SimpleNamespace(id=from_user_id, first_name=first_name, last_name="", username="")
        self.text = text
        self.dice = dice
        self.reply_to_message = reply_to_message
        self.forward_origin = forward_origin
        self.via_bot = via_bot
        self.replies: list[dict] = []

    async def reply_text(self, text: str, reply_markup=None, **kwargs):
        sent = _FakeSentMsg(self.chat_id, text, reply_markup)
        self.replies.append({"text": text, "reply_markup": reply_markup, "message_id": sent.message_id, **kwargs})
        return sent


class _FakeCallbackQuery:
    def __init__(
        self,
        data: str,
        user_id: int,
        first_name: str = "Player",
        *,
        chat_id: int = 1001,
        chat_type: str = "private",
        message_id: int = 8001,
        inline_message_id: str | None = None,
    ) -> None:
        self.data = data
        self.from_user = SimpleNamespace(id=user_id, first_name=first_name, last_name="", username="")
        self.inline_message_id = inline_message_id
        self.message = (
            None
            if inline_message_id is not None
            else SimpleNamespace(
                chat_id=chat_id,
                message_id=message_id,
                chat=SimpleNamespace(id=chat_id, type=chat_type),
            )
        )
        self.answers: list[tuple[str, bool]] = []
        self.edits: list[tuple[str, object]] = []

    async def answer(self, text: str = "", show_alert: bool = False):
        self.answers.append((str(text or ""), bool(show_alert)))

    async def edit_message_text(self, text: str, reply_markup=None, **kwargs):
        self.edits.append((text, reply_markup))


class _FakeInlineQuery:
    def __init__(self, query: str, user_id: int, first_name: str = "Host") -> None:
        self.query = query
        self.from_user = SimpleNamespace(id=user_id, first_name=first_name, last_name="", username="")
        self.results = None

    async def answer(self, results, **kwargs):
        self.results = list(results)


async def _setup_temp_db(tmp_dir: str) -> str:
    da.reset_dice_arcade_registries()
    entitlements.invalidate_all()
    eco_set.invalidate_economy_cache()
    prev_dsn = db.DB_DSN
    await db.close_db()
    db_path = os.path.join(tmp_dir, "phase22_test.db")
    db.DB_DSN = f"sqlite+aiosqlite:///{db_path}"
    await db.init_db()
    runtime.bot_username = "selfer_pro_bot"
    return prev_dsn


async def _teardown_temp_db(prev_dsn: str) -> None:
    await db.close_db()
    db.DB_DSN = prev_dsn
    entitlements.invalidate_all()
    eco_set.invalidate_economy_cache()
    da.reset_dice_arcade_registries()


# ═══════════════════════════════════════════════════
# 1) تست‌های ریاضی و EV ضدآربیتراژ
# ═══════════════════════════════════════════════════


def test_dice_payout_math_and_ev_strictly_below_one():
    # Slot decoding + exact payouts
    assert da.calc_dice_pve_payout("dice_slot", 10, 64)["payout"] == 120  # 777 -> 12x
    assert da.calc_dice_pve_payout("dice_slot", 10, 1)["payout"] == 60    # BAR triple -> 6x
    assert da.calc_dice_pve_payout("dice_slot", 10, 22)["payout"] == 60   # grape triple -> 6x
    assert da.calc_dice_pve_payout("dice_slot", 10, 43)["payout"] == 60   # lemon triple -> 6x
    # Two 7s: (7, 7, BAR) -> 0*1 + 3*4 + 3*16 + 1 = 61
    two_seven = da.calc_dice_pve_payout("dice_slot", 10, 61)
    assert two_seven["payout"] == 20 and two_seven["is_win"] is True
    # Two BARs: (BAR, BAR, grape) -> 0 + 0 + 1*16 + 1 = 17
    two_bar = da.calc_dice_pve_payout("dice_slot", 10, 17)
    assert two_bar["payout"] == 10 and two_bar["is_push"] is True and two_bar["is_win"] is False

    # Slot EV = 57/64 across all 64 uniform outcomes
    slot_total_mult = sum(
        int(da.calc_dice_pve_payout("dice_slot", 1000, v)["payout"])
        for v in range(1, 65)
    )
    assert slot_total_mult == 57 * 1000
    assert (slot_total_mult / (64 * 1000)) == pytest.approx(57 / 64, rel=1e-9)
    assert 57 / 64 < 1.0

    # Floor rounding on small stake = 5 (never rounds up to exceed EV)
    assert da.calc_dice_pve_payout("dice_roll", 5, 6, side="high")["payout"] == 9    # floor(9.25)
    assert da.calc_dice_pve_payout("dice_roll", 1, 6, side="high")["payout"] == 1    # floor(1.85)
    assert da.calc_dice_pve_payout("dice_basket", 5, 5)["payout"] == 11              # floor(11.25)
    assert da.calc_dice_pve_payout("dice_dart", 5, 6)["payout"] == 17                # floor(17.5)
    assert da.calc_dice_pve_payout("dice_bowl", 5, 5)["payout"] == 9                 # floor(9.0)

    # All 5 games EV < 1.0
    roll_hi_ev = sum(da.calc_dice_pve_payout("dice_roll", 1000, v, side="high")["payout"] for v in range(1, 7)) / (6 * 1000)
    roll_lo_ev = sum(da.calc_dice_pve_payout("dice_roll", 1000, v, side="low")["payout"] for v in range(1, 7)) / (6 * 1000)
    basket_ev = sum(da.calc_dice_pve_payout("dice_basket", 1000, v)["payout"] for v in range(1, 6)) / (5 * 1000)
    dart_ev = sum(da.calc_dice_pve_payout("dice_dart", 1000, v)["payout"] for v in range(1, 7)) / (6 * 1000)
    bowl_ev = sum(da.calc_dice_pve_payout("dice_bowl", 1000, v)["payout"] for v in range(1, 7)) / (6 * 1000)
    for ev in (roll_hi_ev, roll_lo_ev, basket_ev, dart_ev, bowl_ev):
        assert 0.85 <= ev < 0.95


# ═══════════════════════════════════════════════════
# 2) پارس اکید مبلغ + امنیت ریپلای و پاک‌سازی پرامپت
# ═══════════════════════════════════════════════════


def test_strict_stake_parser_and_group_prompt_security():
    async def _run():
        with tempfile.TemporaryDirectory() as tmp:
            prev_dsn = await _setup_temp_db(tmp)
            try:
                u_host = await db.create_user(2201, "HostA", "h2201")
                await loyalty.adjust_user_loyalty_points(u_host["id"], 2000)

                assert da.parse_strict_stake_input("50", 5, 500) == (50, None)
                assert da.parse_strict_stake_input("  ۵۰  ", 5, 500) == (50, None)
                assert da.parse_strict_stake_input("۱،۰۰۰", 5, 2000) == (1000, None)
                assert da.parse_strict_stake_input("1,000", 5, 2000) == (1000, None)

                for bad in ("50; DROP TABLE users", "<b>10</b>", "-50", "10.5", "abc", "50\n10", "5 0", "2", "99999"):
                    amt, err = da.parse_strict_stake_input(bad, 5, 2000)
                    assert amt is None and err and "<" not in err

                bot = _FakeBot()
                ctx = _make_ctx(bot)
                q_new = _FakeCallbackQuery("da:new:dr", 2201, "HostA", chat_id=-10055, chat_type="group", message_id=9100)
                await da_panel.cb_dice_arcade(SimpleNamespace(callback_query=q_new), ctx)
                sess = da.get_dice_session_by_panel(-10055, 9100)
                assert sess is not None and sess.stake == 5

                # میزبان درخواست تغییر مبلغ می‌دهد
                q_ask = _FakeCallbackQuery(f"da:ask:{sess.sid}", 2201, "HostA", chat_id=-10055, chat_type="group", message_id=9100)
                await da_panel.cb_dice_arcade(SimpleNamespace(callback_query=q_ask), ctx)
                assert len(bot.sent) == 1
                prompt_id = bot.sent[-1]["message_id"]
                _assert_hygiene(bot.sent[-1]["text"], None, "stake_prompt")

                # کاربر دیگر در گروه روی پرامپت ریپلای می‌زند -> کاملاً نادیده گرفته می‌شود و پرامپت باقی می‌ماند!
                other_msg = _FakeMessage(
                    chat_id=-10055,
                    chat_type="group",
                    from_user_id=9999,
                    first_name="Intruder",
                    text="40",
                    reply_to_message=SimpleNamespace(message_id=prompt_id),
                )
                await da_panel.handle_dice_group_stake_reply(SimpleNamespace(effective_message=other_msg, effective_user=other_msg.from_user), ctx)
                assert sess.stake == 5 and len(other_msg.replies) == 0
                assert da.get_stake_prompt(-10055, prompt_id) is not None

                # ورودی تزریقی از طرف میزبان -> رد می‌شود و پرامپت همچنان فعال می‌ماند
                bad_msg = _FakeMessage(
                    chat_id=-10055,
                    chat_type="group",
                    from_user_id=2201,
                    first_name="HostA",
                    text="50; DROP TABLE",
                    reply_to_message=SimpleNamespace(message_id=prompt_id),
                )
                await da_panel.handle_dice_group_stake_reply(SimpleNamespace(effective_message=bad_msg, effective_user=bad_msg.from_user), ctx)
                assert sess.stake == 5 and len(bad_msg.replies) == 1
                assert da.get_stake_prompt(-10055, prompt_id) is not None

                # عدد فارسی معتبر از طرف میزبان -> مبلغ ثبت و کارت ویرایش می‌شود و پرامپت پاک می‌شود
                good_msg = _FakeMessage(
                    chat_id=-10055,
                    chat_type="group",
                    from_user_id=2201,
                    first_name="HostA",
                    text="۲۵",
                    reply_to_message=SimpleNamespace(message_id=prompt_id),
                )
                await da_panel.handle_dice_group_stake_reply(SimpleNamespace(effective_message=good_msg, effective_user=good_msg.from_user), ctx)
                assert sess.stake == 25
                assert da.get_stake_prompt(-10055, prompt_id) is None
                assert "25" in bot.edits[-1]["text"]

                # درخواست دوباره پرامپت و پاک‌شدن آن با /start و da:x
                await da_panel.cb_dice_arcade(SimpleNamespace(callback_query=q_ask), ctx)
                p2_id = bot.sent[-1]["message_id"]
                assert da.get_stake_prompt(-10055, p2_id) is not None
                q_close = _FakeCallbackQuery(f"da:x:{sess.sid}", 2201, "HostA", chat_id=-10055, chat_type="group", message_id=9100)
                await da_panel.cb_dice_arcade(SimpleNamespace(callback_query=q_close), ctx)
                assert da.get_stake_prompt(-10055, p2_id) is None

                # تست پاکسازی هنگام /start
                da.register_stake_prompt(2201, 7771, "dummy", 2201)
                st_msg = _FakeMessage(chat_id=2201, chat_type="private", from_user_id=2201, first_name="HostA", text="/start")
                await handlers.cmd_start(SimpleNamespace(effective_message=st_msg, effective_user=st_msg.from_user, effective_chat=st_msg.chat, message=st_msg), _make_ctx(bot))
                assert da.get_stake_prompt(2201, 7771) is None
            finally:
                await _teardown_temp_db(prev_dsn)

    asyncio.run(_run())


# ═══════════════════════════════════════════════════
# 3) ضدتقلب دایس + چرخه PvE + برگشت ۱x + تخلیه نرم
# ═══════════════════════════════════════════════════


def test_anticheat_pve_settlement_push_refund_and_drain():
    async def _run():
        with tempfile.TemporaryDirectory() as tmp:
            prev_dsn = await _setup_temp_db(tmp)
            try:
                u = await db.create_user(2210, "Solo<Player>", "s2210")
                await loyalty.adjust_user_loyalty_points(u["id"], 200)
                bot = _FakeBot()
                ctx = _make_ctx(bot)

                # ۱) تاس تک‌نفره در پی‌وی (مبلغ ۲۰، انتخاب بالا، نتیجه ۵ -> ۳۷ سکه، موجودی ۲۱۷)
                q_new = _FakeCallbackQuery("da:new:dr", 2210, "Solo<Player>", chat_id=2210, chat_type="private", message_id=8101)
                await da_panel.cb_dice_arcade(SimpleNamespace(callback_query=q_new), ctx)
                sess = da.get_dice_session_by_panel(2210, 8101)
                sess.stake = 20

                q_go = _FakeCallbackQuery(f"da:go:{sess.sid}", 2210, "Solo<Player>", chat_id=2210, chat_type="private", message_id=8101)
                await da_panel.cb_dice_arcade(SimpleNamespace(callback_query=q_go), ctx)
                assert (await db.get_user(2210))["loyalty_points"] == 180
                _assert_hygiene(q_go.edits[-1][0], q_go.edits[-1][1], "pve_rolling")

                # فورواردی رد شود
                fwd_dice = _FakeMessage(
                    chat_id=2210, chat_type="private", from_user_id=2210, first_name="Solo",
                    dice=SimpleNamespace(emoji="🎲", value=6),
                    forward_origin=SimpleNamespace(type="user"),
                )
                await da_panel.handle_dice_roll(SimpleNamespace(effective_message=fwd_dice, effective_user=fwd_dice.from_user), ctx)
                assert len(fwd_dice.replies) == 1 and not sess.rolls

                # via_bot رد شود
                via_dice = _FakeMessage(
                    chat_id=2210, chat_type="private", from_user_id=2210, first_name="Solo",
                    dice=SimpleNamespace(emoji="🎲", value=6),
                    via_bot=SimpleNamespace(id=999, is_bot=True),
                )
                await da_panel.handle_dice_roll(SimpleNamespace(effective_message=via_dice, effective_user=via_dice.from_user), ctx)
                assert len(via_dice.replies) == 1 and not sess.rolls

                # ایموجی اشتباه رد شود
                wrong_dice = _FakeMessage(
                    chat_id=2210, chat_type="private", from_user_id=2210, first_name="Solo",
                    dice=SimpleNamespace(emoji="🏀", value=5),
                )
                await da_panel.handle_dice_roll(SimpleNamespace(effective_message=wrong_dice, effective_user=wrong_dice.from_user), ctx)
                assert not sess.rolls

                # پرتاب معتبر در پی‌وی بدون ریپلای (تک نشست فعال هم‌ایموجی) -> تسویه ۳۷
                ok_dice = _FakeMessage(
                    chat_id=2210, chat_type="private", from_user_id=2210, first_name="Solo",
                    dice=SimpleNamespace(emoji="🎲", value=5),
                )
                await da_panel.handle_dice_roll(SimpleNamespace(effective_message=ok_dice, effective_user=ok_dice.from_user), ctx)
                assert sess.settled is True and sess.rolls[2210] == 5
                assert (await db.get_user(2210))["loyalty_points"] == 217  # 180 + floor(20*1.85=37)
                _assert_hygiene(bot.edits[-1]["text"], bot.edits[-1]["reply_markup"], "pve_win")

                # تلاش برای انصراف بعد از پرتاب -> رد
                q_rf_late = _FakeCallbackQuery(f"da:rf:{sess.sid}", 2210, "Solo", chat_id=2210, chat_type="private", message_id=8101)
                await da_panel.cb_dice_arcade(SimpleNamespace(callback_query=q_rf_late), ctx)
                assert q_rf_late.answers[-1][1] is True
                assert (await db.get_user(2210))["loyalty_points"] == 217

                # ۲) اسلات 1.0x push (مقدار ۱۷ -> [BAR, BAR, 🍇]) نباید game_won را فعال کند
                q_sl = _FakeCallbackQuery("da:new:sl", 2210, "Solo", chat_id=2210, chat_type="private", message_id=8102)
                await da_panel.cb_dice_arcade(SimpleNamespace(callback_query=q_sl), ctx)
                s_sl = da.get_dice_session_by_panel(2210, 8102)
                s_sl.stake = 10
                await da_panel.cb_dice_arcade(SimpleNamespace(callback_query=_FakeCallbackQuery(f"da:go:{s_sl.sid}", 2210, "Solo", chat_id=2210, chat_type="private", message_id=8102)), ctx)
                assert (await db.get_user(2210))["loyalty_points"] == 207
                await da_panel.handle_dice_roll(
                    SimpleNamespace(
                        effective_message=_FakeMessage(
                            chat_id=2210, chat_type="private", from_user_id=2210, first_name="Solo",
                            dice=SimpleNamespace(emoji="🎰", value=17),
                        ),
                        effective_user=SimpleNamespace(id=2210),
                    ),
                    ctx,
                )
                assert (await db.get_user(2210))["loyalty_points"] == 217
                async with db._session_factory() as s:
                    from sqlalchemy import select
                    st = (await s.execute(select(db.UserGameStat).where(db.UserGameStat.user_id == u["id"], db.UserGameStat.game_key == "dice_slot"))).scalar_one_or_none()
                    assert st is not None and st.plays_count == 1 and st.wins_count == 0
                _assert_hygiene(bot.edits[-1]["text"], bot.edits[-1]["reply_markup"], "pve_push")

                # ۳) انصراف پیش از پرتاب + تخلیه نرم هنگام غیرفعال شدن
                q_bk = _FakeCallbackQuery("da:new:bk", 2210, "Solo", chat_id=2210, chat_type="private", message_id=8103)
                await da_panel.cb_dice_arcade(SimpleNamespace(callback_query=q_bk), ctx)
                s_bk = da.get_dice_session_by_panel(2210, 8103)
                s_bk.stake = 15
                await da_panel.cb_dice_arcade(SimpleNamespace(callback_query=_FakeCallbackQuery(f"da:go:{s_bk.sid}", 2210, "Solo", chat_id=2210, chat_type="private", message_id=8103)), ctx)
                assert (await db.get_user(2210))["loyalty_points"] == 202

                # مدیر کلید بازی انیمیشنی را خاموش می‌کند -> بازی جدید مسدود است اما بازی فعال فعلی با انصراف/پرتاب کامل می‌شود
                await eco_set.set_economy_setting("bet_game_dice_enabled", 0)
                q_blk = _FakeCallbackQuery("da:new:dt", 2210, "Solo", chat_id=2210, chat_type="private", message_id=8199)
                await da_panel.cb_dice_arcade(SimpleNamespace(callback_query=q_blk), ctx)
                assert q_blk.answers[-1][1] is True

                # انصراف بازی فعال -> سکه برمی‌گردد
                await da_panel.cb_dice_arcade(SimpleNamespace(callback_query=_FakeCallbackQuery(f"da:rf:{s_bk.sid}", 2210, "Solo", chat_id=2210, chat_type="private", message_id=8103)), ctx)
                assert (await db.get_user(2210))["loyalty_points"] == 217
            finally:
                await _teardown_temp_db(prev_dsn)

    asyncio.run(_run())


# ═══════════════════════════════════════════════════
# 4) چرخه گروهی PvP + عضو ثبت‌نام‌نشده + تساوی‌شکن + Sweeper
# ═══════════════════════════════════════════════════


def test_pvp_group_lobby_tiebreaker_first_roll_only_and_sweeper(monkeypatch):
    async def _run():
        with tempfile.TemporaryDirectory() as tmp:
            prev_dsn = await _setup_temp_db(tmp)
            try:
                u1 = await db.create_user(2301, "Ali", "u2301")
                u2 = await db.create_user(2302, "Sara<X>", "u2302")
                await loyalty.adjust_user_loyalty_points(u1["id"], 200)
                await loyalty.adjust_user_loyalty_points(u2["id"], 200)
                bot = _FakeBot()
                ctx = _make_ctx(bot)

                # میز ۲ نفره بسکتبال در گروه با شرط ۲۰
                q_new = _FakeCallbackQuery("da:new:bk", 2301, "Ali", chat_id=-10088, chat_type="supergroup", message_id=9500)
                await da_panel.cb_dice_arcade(SimpleNamespace(callback_query=q_new), ctx)
                sess = da.get_dice_session_by_panel(-10088, 9500)
                sess.stake = 20
                _assert_hygiene(q_new.edits[-1][0], q_new.edits[-1][1], "pvp_setup")

                await da_panel.cb_dice_arcade(SimpleNamespace(callback_query=_FakeCallbackQuery(f"da:md:{sess.sid}:2", 2301, "Ali", chat_id=-10088, chat_type="supergroup", message_id=9500)), ctx)
                assert sess.mode_players == 2

                q_go = _FakeCallbackQuery(f"da:go:{sess.sid}", 2301, "Ali", chat_id=-10088, chat_type="supergroup", message_id=9500)
                await da_panel.cb_dice_arcade(SimpleNamespace(callback_query=q_go), ctx)
                assert sess.phase == "lobby" and sess.escrow_session_id is not None
                assert (await db.get_user(2301))["loyalty_points"] == 180
                _assert_hygiene(q_go.edits[-1][0], q_go.edits[-1][1], "pvp_lobby")

                # کاربر ثبت‌نام‌نشده نمی‌تواند عضو شود
                q_unreg = _FakeCallbackQuery(f"da:jn:{sess.sid}", 999888, "NoStart", chat_id=-10088, chat_type="supergroup", message_id=9500)
                await da_panel.cb_dice_arcade(SimpleNamespace(callback_query=q_unreg), ctx)
                assert q_unreg.answers[-1][1] is True and "Start" in q_unreg.answers[-1][0]

                # بازیکن دوم عضو می‌شود -> تکمیل ظرفیت و شروع راند
                q_jn = _FakeCallbackQuery(f"da:jn:{sess.sid}", 2302, "Sara<X>", chat_id=-10088, chat_type="supergroup", message_id=9500)
                await da_panel.cb_dice_arcade(SimpleNamespace(callback_query=q_jn), ctx)
                assert sess.phase == "rolling"
                assert (await db.get_user(2302))["loyalty_points"] == 180
                _assert_hygiene(q_jn.edits[-1][0], q_jn.edits[-1][1], "pvp_rolling")

                # دایس غیرریپلای در گروه باید بدون اثر و بدون دستکاری رها شود
                async def _boom(*a, **kw):
                    raise AssertionError("DB should NOT be called on non-game group dice!")
                monkeypatch.setattr(db, "get_user", _boom)
                stray_dice = _FakeMessage(chat_id=-10088, chat_type="supergroup", from_user_id=2301, dice=SimpleNamespace(emoji="🏀", value=5))
                await da_panel.handle_dice_roll(SimpleNamespace(effective_message=stray_dice, effective_user=stray_dice.from_user), ctx)
                monkeypatch.undo()

                # راند ۱: هر دو مقدار ۴ می‌آورند -> تساوی‌شکن!
                panel_ref = SimpleNamespace(message_id=9500)
                await da_panel.handle_dice_roll(SimpleNamespace(effective_message=_FakeMessage(chat_id=-10088, chat_type="supergroup", from_user_id=2301, dice=SimpleNamespace(emoji="🏀", value=4), reply_to_message=panel_ref), effective_user=SimpleNamespace(id=2301)), ctx)
                # پرتاب دوم بازیکن ۱ قبل از اتمام راند نباید نتیجه اول را بازنویسی کند
                await da_panel.handle_dice_roll(SimpleNamespace(effective_message=_FakeMessage(chat_id=-10088, chat_type="supergroup", from_user_id=2301, dice=SimpleNamespace(emoji="🏀", value=5), reply_to_message=panel_ref), effective_user=SimpleNamespace(id=2301)), ctx)
                assert sess.rolls[2301] == 4

                await da_panel.handle_dice_roll(SimpleNamespace(effective_message=_FakeMessage(chat_id=-10088, chat_type="supergroup", from_user_id=2302, dice=SimpleNamespace(emoji="🏀", value=4), reply_to_message=panel_ref), effective_user=SimpleNamespace(id=2302)), ctx)
                assert sess.tiebreak_round == 1 and sess.phase == "rolling" and not sess.settled and sess.rolls == {}
                _assert_hygiene(bot.edits[-1]["text"], bot.edits[-1]["reply_markup"], "pvp_tiebreaker")

                # راند تساوی‌شکن: بازیکن ۲ مقدار ۵ و بازیکن ۱ مقدار ۲ -> بازیکن ۲ برنده ۳۶ سکه (۴۰ منهای ۱۰٪ کارمزد)
                await da_panel.handle_dice_roll(SimpleNamespace(effective_message=_FakeMessage(chat_id=-10088, chat_type="supergroup", from_user_id=2301, dice=SimpleNamespace(emoji="🏀", value=2), reply_to_message=panel_ref), effective_user=SimpleNamespace(id=2301)), ctx)
                await da_panel.handle_dice_roll(SimpleNamespace(effective_message=_FakeMessage(chat_id=-10088, chat_type="supergroup", from_user_id=2302, dice=SimpleNamespace(emoji="🏀", value=5), reply_to_message=panel_ref), effective_user=SimpleNamespace(id=2302)), ctx)
                assert sess.settled is True and sess.winner_id == 2302 and sess.payout == 36
                assert (await db.get_user(2302))["loyalty_points"] == 216
                _assert_hygiene(bot.edits[-1]["text"], bot.edits[-1]["reply_markup"], "pvp_finished")

                # تست تساوی کامل بعد از ۲ بار تساوی‌شکن -> بازگشت کامل سکه هر دو بازیکن
                q_tie = _FakeCallbackQuery("da:new:bw", 2301, "Ali", chat_id=-10088, chat_type="supergroup", message_id=9502)
                await da_panel.cb_dice_arcade(SimpleNamespace(callback_query=q_tie), ctx)
                s_tie = da.get_dice_session_by_panel(-10088, 9502)
                s_tie.stake = 10
                await da_panel.cb_dice_arcade(SimpleNamespace(callback_query=_FakeCallbackQuery(f"da:md:{s_tie.sid}:3", 2301, "Ali", chat_id=-10088, chat_type="supergroup", message_id=9502)), ctx)
                await da_panel.cb_dice_arcade(SimpleNamespace(callback_query=_FakeCallbackQuery(f"da:go:{s_tie.sid}", 2301, "Ali", chat_id=-10088, chat_type="supergroup", message_id=9502)), ctx)
                await da_panel.cb_dice_arcade(SimpleNamespace(callback_query=_FakeCallbackQuery(f"da:jn:{s_tie.sid}", 2302, "Sara<X>", chat_id=-10088, chat_type="supergroup", message_id=9502)), ctx)
                await da_panel.cb_dice_arcade(SimpleNamespace(callback_query=_FakeCallbackQuery(f"da:st:{s_tie.sid}", 2301, "Ali", chat_id=-10088, chat_type="supergroup", message_id=9502)), ctx)
                assert s_tie.phase == "rolling"
                b1_before = (await db.get_user(2301))["loyalty_points"]
                b2_before = (await db.get_user(2302))["loyalty_points"]
                tie_ref = SimpleNamespace(message_id=9502)
                for _rnd in range(3):
                    await da_panel.handle_dice_roll(SimpleNamespace(effective_message=_FakeMessage(chat_id=-10088, chat_type="supergroup", from_user_id=2301, dice=SimpleNamespace(emoji="🎳", value=3), reply_to_message=tie_ref), effective_user=SimpleNamespace(id=2301)), ctx)
                    await da_panel.handle_dice_roll(SimpleNamespace(effective_message=_FakeMessage(chat_id=-10088, chat_type="supergroup", from_user_id=2302, dice=SimpleNamespace(emoji="🎳", value=3), reply_to_message=tie_ref), effective_user=SimpleNamespace(id=2302)), ctx)
                assert s_tie.settled is True and s_tie.winner_id is None
                assert (await db.get_user(2301))["loyalty_points"] == b1_before + 10
                assert (await db.get_user(2302))["loyalty_points"] == b2_before + 10
                _assert_hygiene(bot.edits[-1]["text"], bot.edits[-1]["reply_markup"], "pvp_full_tie_refund")

                # تست اتصال evict_pvp_sessions برای بازی دایس PvP
                q_new2 = _FakeCallbackQuery("da:new:dt", 2301, "Ali", chat_id=-10088, chat_type="supergroup", message_id=9501)
                await da_panel.cb_dice_arcade(SimpleNamespace(callback_query=q_new2), ctx)
                s2 = da.get_dice_session_by_panel(-10088, 9501)
                s2.stake = 10
                await da_panel.cb_dice_arcade(SimpleNamespace(callback_query=_FakeCallbackQuery(f"da:md:{s2.sid}:2", 2301, "Ali", chat_id=-10088, chat_type="supergroup", message_id=9501)), ctx)
                await da_panel.cb_dice_arcade(SimpleNamespace(callback_query=_FakeCallbackQuery(f"da:go:{s2.sid}", 2301, "Ali", chat_id=-10088, chat_type="supergroup", message_id=9501)), ctx)
                eid2 = s2.escrow_session_id
                assert eid2 is not None and ge.evict_pvp_sessions([eid2]) == 1
                assert da.get_dice_session(s2.sid) is None
            finally:
                await _teardown_temp_db(prev_dsn)

    asyncio.run(_run())


# ═══════════════════════════════════════════════════
# 5) سیم‌کشی منوها، /start dice_menu، /dice و اطلاعیه اینلاین
# ═══════════════════════════════════════════════════


def test_inline_group_notice_hub_and_commands():
    async def _run():
        with tempfile.TemporaryDirectory() as tmp:
            prev_dsn = await _setup_temp_db(tmp)
            try:
                u = await db.create_user(2401, "HubUser", "u2401")
                await loyalty.adjust_user_loyalty_points(u["id"], 100)
                bot = _FakeBot()
                ctx = _make_ctx(bot)

                # هاب شرطی اینلاین باید دکمه بازی‌های انیمیشنی را داشته باشد
                iq = _FakeInlineQuery("", 2401, "HubUser")
                await ig_mod.inline_popup_launcher(SimpleNamespace(inline_query=iq), ctx)
                bet_art = next(r for r in iq.results if r.id == "hub_betting")
                cbs = [b.callback_data for row in bet_art.reply_markup.inline_keyboard for b in row if b.callback_data]
                assert "gm:hp:dc:2401" in cbs

                # کلیک روی gm:hp:dc:2401 -> کارت راهنمای عضویت در گروه با لینک startgroup=dice و start=dice_menu
                q_dc = _FakeCallbackQuery("gm:hp:dc:2401", 2401, "HubUser", inline_message_id="im_2401")
                await ig_mod.cb_inline_games(SimpleNamespace(callback_query=q_dc), ctx)
                dc_txt, dc_kb = q_dc.edits[-1]
                _assert_hygiene(dc_txt, dc_kb, "inline_dice_group_notice")
                urls = [b.url for row in dc_kb.inline_keyboard for b in row if b.url]
                assert any("startgroup=dice" in url for url in urls)
                assert any("start=dice_menu" in url for url in urls)

                # gm:hub -> شامل دکمه da:menu
                q_hub = _FakeCallbackQuery("gm:hub", 2401, "HubUser", chat_id=2401, chat_type="private", message_id=9700)
                await ig_mod.cb_inline_games(SimpleNamespace(callback_query=q_hub), ctx)
                hub_cbs = [b.callback_data for row in q_hub.edits[-1][1].inline_keyboard for b in row if b.callback_data]
                assert "da:menu" in hub_cbs

                # /start dice_menu در پی‌وی -> باز شدن منوی ۵ بازی
                st_msg = _FakeMessage(chat_id=2401, chat_type="private", from_user_id=2401, first_name="HubUser", text="/start dice_menu")
                ctx_dl = SimpleNamespace(bot=bot, user_data={}, args=["dice_menu"])
                await handlers.cmd_start(SimpleNamespace(effective_message=st_msg, effective_user=st_msg.from_user, effective_chat=st_msg.chat, message=st_msg), ctx_dl)
                assert len(st_msg.replies) == 1
                _assert_hygiene(st_msg.replies[0]["text"], st_msg.replies[0]["reply_markup"], "dice_menu")
                menu_cbs = [b.callback_data for row in st_msg.replies[0]["reply_markup"].inline_keyboard for b in row if b.callback_data]
                assert all(f"da:new:{c}" in menu_cbs for c in ("sl", "dr", "bk", "dt", "bw"))

                # /dice در گروه از طرف کاربر ثبت‌نام‌نشده -> اخطار مودبانه ثبت‌نام بدون خطا
                unreg_grp = _FakeMessage(chat_id=-10077, chat_type="group", from_user_id=555777, first_name="Guest", text="/dice")
                await da_panel.cmd_dice_panel(SimpleNamespace(effective_message=unreg_grp, effective_user=unreg_grp.from_user, effective_chat=unreg_grp.chat), ctx)
                assert len(unreg_grp.replies) == 1 and "t.me/selfer_pro_bot?start=dice_menu" in unreg_grp.replies[0]["text"]
                _assert_hygiene(unreg_grp.replies[0]["text"], None, "unreg_group_notice")

                # غیرفعال‌سازی bet_game_dice_enabled -> مخفی از هاب و بلاک در کلیک قدیمی
                await eco_set.set_economy_setting("bet_game_dice_enabled", 0)
                q_dc_off = _FakeCallbackQuery("gm:hp:dc:2401", 2401, "HubUser", inline_message_id="im_2402")
                await ig_mod.cb_inline_games(SimpleNamespace(callback_query=q_dc_off), ctx)
                assert q_dc_off.answers[-1] == (ig_mod._BET_GAME_DISABLED_TOAST, True)

                q_hub_off = _FakeCallbackQuery("gm:hub", 2401, "HubUser", chat_id=2401, chat_type="private", message_id=9701)
                await ig_mod.cb_inline_games(SimpleNamespace(callback_query=q_hub_off), ctx)
                hub_cbs_off = [b.callback_data for row in q_hub_off.edits[-1][1].inline_keyboard for b in row if b.callback_data]
                assert "da:menu" not in hub_cbs_off
            finally:
                await _teardown_temp_db(prev_dsn)

    asyncio.run(_run())
