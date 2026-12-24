"""
موتور خالص بازی‌های انیمیشنی دایس تلگرام (Phase 22):
  • 🎰 گردونه شانس (`dice_slot`, تک‌نفره)
  • 🎲 تاس شانس (`dice_roll`, تک‌نفره بالا/پایین یا ۲ تا ۴ نفره)
  • 🏀 بسکتبال شرطی (`dice_basket`, تک‌نفره یا ۲ تا ۴ نفره)
  • 🎯 دارت شرطی (`dice_dart`, تک‌نفره یا ۲ تا ۴ نفره)
  • 🎳 بولینگ شرطی (`dice_bowl`, تک‌نفره یا ۲ تا ۴ نفره)

اصول معماری:
  • بدون هیچ وابستگی به database/، bot/ یا کتابخانهٔ غیر استاندارد.
  • تمام ضرایب با حساب اعشاری دقیق و گرد کردن رو به پایین (floor) محاسبه می‌شوند
    تا EV تمام بازی‌ها اکیداً کمتر از 1.0 بماند و روی مبالغ کوچک آربیتراژ ایجاد نشود.
  • رجیستری نشست‌ها و پرامپت‌های ورودی مبلغ دارای سقف ظرفیت و TTL هستند (ایمن برای سرور 1-CPU/2GB).
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_FLOOR
import re
import secrets
import time
from typing import Any, Iterable

MAX_DICE_SESSIONS = 300
DICE_SESSION_IDLE_TTL = 600.0
STAKE_PROMPT_TTL = 120.0
MAX_STAKE_PROMPTS = 500
MAX_PVP_PLAYERS = 4
MAX_TIEBREAK_ROUNDS = 2

DICE_GAME_ORDER: tuple[str, ...] = (
    "dice_slot",
    "dice_roll",
    "dice_basket",
    "dice_dart",
    "dice_bowl",
)

DICE_GAMES: dict[str, dict[str, Any]] = {
    "dice_slot": {
        "code": "sl",
        "emoji": "🎰",
        "title": "گردونه شانس",
        "short": "🎰 گردونه",
        "allow_pvp": False,
        "max_players": 1,
        "max_value": 64,
        "rules_fa": (
            "• <b>7️⃣7️⃣7️⃣</b> ← <code>12x</code> · <b>سه‌تایی هم‌شکل</b> ← <code>6x</code>\n"
            "• <b>دوتا 7️⃣</b> ← <code>2x</code> · <b>دوتا BAR</b> ← برگشت کامل سکه (<code>1x</code>)"
        ),
    },
    "dice_roll": {
        "code": "dr",
        "emoji": "🎲",
        "title": "تاس شانس",
        "short": "🎲 تاس",
        "allow_pvp": True,
        "max_players": MAX_PVP_PLAYERS,
        "max_value": 6,
        "rules_fa": (
            "• <b>تک‌نفره:</b> انتخاب بالا (۴ تا ۶) یا پایین (۱ تا ۳) ← برد <code>1.85x</code>\n"
            "• <b>گروهی (۲ تا ۴ نفر):</b> بالاترین عدد تاس برندهٔ کل میز است"
        ),
    },
    "dice_basket": {
        "code": "bk",
        "emoji": "🏀",
        "title": "بسکتبال شرطی",
        "short": "🏀 بسکتبال",
        "allow_pvp": True,
        "max_players": MAX_PVP_PLAYERS,
        "max_value": 5,
        "rules_fa": (
            "• <b>تک‌نفره:</b> گل‌شدن توپ (مقدار ۴ یا ۵) ← برد <code>2.25x</code>\n"
            "• <b>گروهی (۲ تا ۴ نفر):</b> بالاترین پرتاب برندهٔ کل میز است"
        ),
    },
    "dice_dart": {
        "code": "dt",
        "emoji": "🎯",
        "title": "دارت شرطی",
        "short": "🎯 دارت",
        "allow_pvp": True,
        "max_players": MAX_PVP_PLAYERS,
        "max_value": 6,
        "rules_fa": (
            "• <b>تک‌نفره:</b> مرکز هدف (۶) ← <code>3.5x</code> · حلقهٔ داخلی (۵) ← <code>1.8x</code>\n"
            "• <b>گروهی (۲ تا ۴ نفر):</b> نزدیک‌ترین پرتاب به مرکز برنده است"
        ),
    },
    "dice_bowl": {
        "code": "bw",
        "emoji": "🎳",
        "title": "بولینگ شرطی",
        "short": "🎳 بولینگ",
        "allow_pvp": True,
        "max_players": MAX_PVP_PLAYERS,
        "max_value": 6,
        "rules_fa": (
            "• <b>تک‌نفره:</b> استرایک (۶) ← <code>3.5x</code> · ۵ پین (۵) ← <code>1.8x</code>\n"
            "• <b>گروهی (۲ تا ۴ نفر):</b> بیشترین تعداد پین انداخته برنده است"
        ),
    },
}

DICE_CODE_MAP: dict[str, str] = {
    info["code"]: gt for gt, info in DICE_GAMES.items()
}

SLOT_REEL_EMOJIS: tuple[str, ...] = ("BAR", "🍇", "🍋", "7️⃣")

_DIGIT_TRANS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_STRICT_INT_RE = re.compile(r"^\d{1,9}$")


def decode_slot_indices(value: int) -> tuple[int, int, int]:
    """استخراج دقیق ۳ ریل تلگرام برای 🎰 (`value` بین 1 تا 64)."""
    v = int(value)
    if v < 1 or v > 64:
        raise ValueError(f"Invalid Telegram slot dice value: {value}")
    idx = v - 1
    return (idx & 3, (idx >> 2) & 3, (idx >> 4) & 3)


def decode_slot_reels(value: int) -> tuple[str, str, str]:
    """تبدیل مقدار ۱..۶۴ به ۳ نماد خوانای ریل اسلات."""
    r0, r1, r2 = decode_slot_indices(value)
    return (SLOT_REEL_EMOJIS[r0], SLOT_REEL_EMOJIS[r1], SLOT_REEL_EMOJIS[r2])


def _floor_mul(stake: int, mult_str: str) -> int:
    s = max(0, int(stake))
    if s == 0:
        return 0
    val = (Decimal(s) * Decimal(mult_str)).to_integral_value(rounding=ROUND_FLOOR)
    return max(0, int(val))


def calc_dice_pve_payout(
    game_type: str,
    stake: int,
    value: int,
    *,
    side: str = "high",
) -> dict[str, Any]:
    """
    محاسبهٔ قطعی و ضدآربیتراژ جایزهٔ تک‌نفره با گرد کردن رو به پایین (floor).
    """
    if game_type not in DICE_GAMES:
        raise ValueError(f"Unsupported dice game_type: {game_type}")
    s = max(0, int(stake))
    v = int(value)

    if game_type == "dice_slot":
        if v < 1 or v > 64:
            raise ValueError(f"Invalid slot value: {v}")
        r0, r1, r2 = decode_slot_indices(v)
        reels = (r0, r1, r2)
        reel_str = f"[{SLOT_REEL_EMOJIS[r0]} | {SLOT_REEL_EMOJIS[r1]} | {SLOT_REEL_EMOJIS[r2]}]"
        if v == 64:
            mult_str = "12"
            outcome_fa = "جک‌پات ۷۷۷! 🎉"
        elif v in (1, 22, 43):
            mult_str = "6"
            outcome_fa = "سه‌تایی هم‌شکل! 🔥"
        elif reels.count(3) == 2:
            mult_str = "2"
            outcome_fa = "دوتا ۷ — برد ۲ برابری! ✨"
        elif reels.count(0) == 2:
            mult_str = "1"
            outcome_fa = "دوتا BAR — برگشت کامل شرط 🤝"
        else:
            mult_str = "0"
            outcome_fa = "این بار برنده نشدی"
        payout = _floor_mul(s, mult_str)
        return {
            "value": v,
            "multiplier": mult_str,
            "payout": payout,
            "is_win": payout > s,
            "is_push": payout == s and s > 0,
            "outcome_fa": outcome_fa,
            "detail_fa": reel_str,
        }

    if game_type == "dice_roll":
        if v < 1 or v > 6:
            raise ValueError(f"Invalid dice value: {v}")
        chosen = "low" if str(side).lower() == "low" else "high"
        won = (v >= 4) if chosen == "high" else (v <= 3)
        mult_str = "1.85" if won else "0"
        payout = _floor_mul(s, mult_str)
        choice_lbl = "بالا (۴ تا ۶)" if chosen == "high" else "پایین (۱ تا ۳)"
        outcome_fa = f"برد! عدد تاس {v} با انتخاب «{choice_lbl}» هم‌خوانی داشت 🎯" if won else f"عدد تاس {v} شد (انتخاب: {choice_lbl})"
        return {
            "value": v,
            "multiplier": mult_str,
            "payout": payout,
            "is_win": payout > s,
            "is_push": False,
            "outcome_fa": outcome_fa,
            "detail_fa": f"🎲 {v}",
        }

    if game_type == "dice_basket":
        if v < 1 or v > 5:
            raise ValueError(f"Invalid basketball value: {v}")
        won = v in (4, 5)
        mult_str = "2.25" if won else "0"
        payout = _floor_mul(s, mult_str)
        outcome_fa = "توپ مستقیم توی سبد افتاد! 🏀" if won else "توپ وارد سبد نشد"
        return {
            "value": v,
            "multiplier": mult_str,
            "payout": payout,
            "is_win": payout > s,
            "is_push": False,
            "outcome_fa": outcome_fa,
            "detail_fa": f"🏀 {v}",
        }

    if game_type == "dice_dart":
        if v < 1 or v > 6:
            raise ValueError(f"Invalid dart value: {v}")
        if v == 6:
            mult_str = "3.5"
            outcome_fa = "دقیقاً وسط سیبل! (۳.۵x) 🎯"
        elif v == 5:
            mult_str = "1.8"
            outcome_fa = "اصابت به حلقهٔ داخلی! (۱.۸x)"
        else:
            mult_str = "0"
            outcome_fa = f"اصابت به حلقهٔ بیرونی (امتیاز {v})"
        payout = _floor_mul(s, mult_str)
        return {
            "value": v,
            "multiplier": mult_str,
            "payout": payout,
            "is_win": payout > s,
            "is_push": False,
            "outcome_fa": outcome_fa,
            "detail_fa": f"🎯 {v}",
        }

    # dice_bowl
    if v < 1 or v > 6:
        raise ValueError(f"Invalid bowling value: {v}")
    if v == 6:
        mult_str = "3.5"
        outcome_fa = "استرایک کامل! هر ۶ پین افتاد (۳.۵x) 🎳"
    elif v == 5:
        mult_str = "1.8"
        outcome_fa = "۵ پین افتاد! (۱.۸x)"
    else:
        mult_str = "0"
        outcome_fa = f"تعداد پین افتاده: {v}"
    payout = _floor_mul(s, mult_str)
    return {
        "value": v,
        "multiplier": mult_str,
        "payout": payout,
        "is_win": payout > s,
        "is_push": False,
        "outcome_fa": outcome_fa,
        "detail_fa": f"🎳 {v}",
    }


def parse_strict_stake_input(
    raw: str | None,
    min_bet: int,
    max_bet: int,
) -> tuple[int | None, str | None]:
    """
    پارس اکید ورودی عددی مبلغ شرط (با ارقام فارسی/عربی و جداکننده هزارگان).
    هرگونه کاراکتر غیرعددی، منفی، اعشاری، HTML یا خط جدید رد می‌شود.
    """
    if not isinstance(raw, str):
        return None, "❌ لطفاً فقط یک عدد صحیح مثبت ارسال کن (مثلاً: ۵۰)."
    txt = raw.translate(_DIGIT_TRANS).strip()
    if not txt or "\n" in txt or "\r" in txt:
        return None, "❌ لطفاً فقط یک عدد صحیح مثبت بدون خط جدید ارسال کن (مثلاً: ۵۰)."
    cleaned = txt.replace(",", "").replace("،", "").replace("_", "")
    if not _STRICT_INT_RE.fullmatch(cleaned):
        return None, "❌ فقط عدد صحیح مثبت قابل قبول است (مثال: ۵۰ یا 1,000)."
    amount = int(cleaned)
    lo = max(1, int(min_bet))
    hi = max(lo, int(max_bet))
    if amount < lo or amount > hi:
        return None, f"❌ مبلغ شرط باید بین {lo:,} تا {hi:,} سکه باشد."
    return amount, None


def new_dice_sid() -> str:
    return secrets.token_hex(4)


@dataclass
class DiceArcadeSession:
    sid: str
    game_type: str
    code: str
    emoji: str
    chat_id: int
    chat_type: str
    panel_message_id: int
    host_id: int
    host_name: str
    mode_players: int = 1
    stake: int = 5
    side: str = "high"
    phase: str = "setup"  # setup -> lobby -> rolling -> finished | cancelled
    escrow_session_id: int | None = None
    players: list[dict[str, Any]] = field(default_factory=list)
    active_rollers: list[int] = field(default_factory=list)
    rolls: dict[int, int] = field(default_factory=dict)
    tiebreak_round: int = 0
    settled: bool = False
    winner_id: int | None = None
    payout: int = 0
    rake_burned: int = 0
    render_seq: int = 0
    created_mono: float = field(default_factory=time.monotonic)
    updated_mono: float = field(default_factory=time.monotonic)

    def touch(self) -> None:
        self.updated_mono = time.monotonic()

    def lock_key(self) -> str:
        if self.mode_players > 1 and self.escrow_session_id is not None:
            return f"pvp:{self.escrow_session_id}"
        return f"da:{self.sid}"

    def player_name(self, tg_id: int) -> str:
        uid = int(tg_id)
        for p in self.players:
            if int(p["tg_id"]) == uid:
                return str(p.get("name") or f"کاربر {uid}")
        if uid == int(self.host_id):
            return self.host_name
        return f"کاربر {uid}"

    def player_ids(self) -> list[int]:
        return [int(p["tg_id"]) for p in self.players]


_sessions_by_sid: OrderedDict[str, DiceArcadeSession] = OrderedDict()
_session_by_panel: dict[tuple[int, int], str] = {}
_sid_by_escrow: dict[int, str] = {}
_stake_prompts: OrderedDict[tuple[int, int], tuple[str, int, float]] = OrderedDict()


def _purge_expired_prompts(now_mono: float | None = None) -> None:
    now = time.monotonic() if now_mono is None else now_mono
    stale_keys = [k for k, (_sid, _uid, exp) in _stake_prompts.items() if now >= exp]
    for k in stale_keys:
        _stake_prompts.pop(k, None)
    while len(_stake_prompts) > MAX_STAKE_PROMPTS:
        _stake_prompts.popitem(last=False)


def evict_expired_dice_sessions(now_mono: float | None = None) -> int:
    """حذف نشست‌های منقضی‌شده در حالت `setup`/`finished`/`cancelled` و پرامپت‌های قدیمی."""
    now = time.monotonic() if now_mono is None else now_mono
    _purge_expired_prompts(now)
    removed = 0
    for sid, sess in list(_sessions_by_sid.items()):
        ttl = DICE_SESSION_IDLE_TTL if sess.phase in ("setup", "finished", "cancelled") else (DICE_SESSION_IDLE_TTL * 2.0)
        if now - sess.updated_mono >= ttl:
            unregister_dice_session(sid)
            removed += 1
    while len(_sessions_by_sid) > MAX_DICE_SESSIONS:
        old_sid, _ = _sessions_by_sid.popitem(last=False)
        _remove_session_indices(old_sid, None)
        removed += 1
    return removed


def _remove_session_indices(sid: str, sess: DiceArcadeSession | None) -> None:
    for pk, mapped_sid in list(_session_by_panel.items()):
        if mapped_sid == sid:
            _session_by_panel.pop(pk, None)
    if sess is not None and sess.escrow_session_id is not None:
        _sid_by_escrow.pop(int(sess.escrow_session_id), None)
    else:
        for eid, mapped_sid in list(_sid_by_escrow.items()):
            if mapped_sid == sid:
                _sid_by_escrow.pop(eid, None)
    clear_stake_prompts_for_session(sid)


def register_dice_session(sess: DiceArcadeSession) -> None:
    evict_expired_dice_sessions()
    _sessions_by_sid[sess.sid] = sess
    _sessions_by_sid.move_to_end(sess.sid)
    _session_by_panel[(int(sess.chat_id), int(sess.panel_message_id))] = sess.sid
    if sess.escrow_session_id is not None:
        _sid_by_escrow[int(sess.escrow_session_id)] = sess.sid


def get_dice_session(sid: str) -> DiceArcadeSession | None:
    sess = _sessions_by_sid.get(str(sid))
    if sess is not None:
        _sessions_by_sid.move_to_end(sess.sid)
    return sess


def get_dice_session_by_panel(chat_id: int, message_id: int) -> DiceArcadeSession | None:
    sid = _session_by_panel.get((int(chat_id), int(message_id)))
    if not sid:
        return None
    return get_dice_session(sid)


def detach_dice_panel_index(chat_id: int, message_id: int) -> None:
    _session_by_panel.pop((int(chat_id), int(message_id)), None)


def link_dice_escrow(sess: DiceArcadeSession, escrow_session_id: int) -> None:
    sess.escrow_session_id = int(escrow_session_id)
    _sid_by_escrow[int(escrow_session_id)] = sess.sid


def unregister_dice_session(sid: str) -> DiceArcadeSession | None:
    sess = _sessions_by_sid.pop(str(sid), None)
    _remove_session_indices(str(sid), sess)
    return sess


def evict_dice_pvp_escrow_ids(session_ids: Iterable[int]) -> int:
    """حذف نشست‌های PvP منقضی‌شده توسط `core/pvp_sweeper.py`."""
    removed = 0
    for raw_eid in session_ids:
        eid = int(raw_eid)
        sid = _sid_by_escrow.pop(eid, None)
        if sid is not None and unregister_dice_session(sid) is not None:
            removed += 1
    return removed


def find_unique_pv_rolling_session(
    chat_id: int,
    tg_id: int,
    emoji: str,
) -> DiceArcadeSession | None:
    """
    در پی‌وی ربات، اگر کاربر بدون ریپلای ایموجی دایس بفرستد و دقیقاً یک نشست
    در حال انتظار با همان ایموجی در آن چت داشته باشد، همان را برمی‌گرداند.
    """
    cid = int(chat_id)
    uid = int(tg_id)
    em = str(emoji or "")
    matches: list[DiceArcadeSession] = []
    for sess in _sessions_by_sid.values():
        if (
            sess.chat_type == "private"
            and int(sess.chat_id) == cid
            and sess.phase == "rolling"
            and not sess.settled
            and sess.emoji == em
            and uid in sess.active_rollers
            and uid not in sess.rolls
        ):
            matches.append(sess)
            if len(matches) > 1:
                return None
    return matches[0] if len(matches) == 1 else None


def register_stake_prompt(
    chat_id: int,
    prompt_message_id: int,
    sid: str,
    host_id: int,
    ttl_seconds: float = STAKE_PROMPT_TTL,
) -> None:
    clear_stake_prompts_for_session(sid)
    _purge_expired_prompts()
    key = (int(chat_id), int(prompt_message_id))
    _stake_prompts[key] = (str(sid), int(host_id), time.monotonic() + float(ttl_seconds))
    _stake_prompts.move_to_end(key)


def get_stake_prompt(chat_id: int, prompt_message_id: int) -> tuple[str, int] | None:
    key = (int(chat_id), int(prompt_message_id))
    entry = _stake_prompts.get(key)
    if entry is None:
        return None
    sid, host_id, exp = entry
    if time.monotonic() >= exp:
        _stake_prompts.pop(key, None)
        return None
    return sid, host_id


def pop_stake_prompt(chat_id: int, prompt_message_id: int) -> tuple[str, int] | None:
    key = (int(chat_id), int(prompt_message_id))
    entry = _stake_prompts.pop(key, None)
    if entry is None:
        return None
    sid, host_id, exp = entry
    if time.monotonic() >= exp:
        return None
    return sid, host_id


def clear_stake_prompts_for_session(sid: str) -> None:
    target = str(sid)
    for k, (s_id, _uid, _exp) in list(_stake_prompts.items()):
        if s_id == target:
            _stake_prompts.pop(k, None)


def clear_stake_prompts_for_user(chat_id: int | None, user_id: int) -> None:
    uid = int(user_id)
    for k, (_sid, host_id, _exp) in list(_stake_prompts.items()):
        if host_id == uid and (chat_id is None or k[0] == int(chat_id)):
            _stake_prompts.pop(k, None)


def reset_dice_arcade_registries() -> None:
    """پاک‌سازی کامل رجیستری‌های حافظه (مناسب ایزوله‌سازی تست‌ها)."""
    _sessions_by_sid.clear()
    _session_by_panel.clear()
    _sid_by_escrow.clear()
    _stake_prompts.clear()
