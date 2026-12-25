"""
تست‌های جامع Phase 19C-3 (بازطراحی کامل سیستم راهنما):
  - برند Xp و @selfer_pro_bot و حذف کامل رشته‌های قدیمی/اشتباه
  - حذف کامل .env و AI_PROVIDERS از بخش AI (استاتیک و غیر-ادمین)
  - تزریق همگام تنظیمات زنده economy_settings (و partial dict ایمن بدون KeyError)
  - بخش‌های جدید economy، betting (فرزند fun) و mute (فرزند protect) با دکمه بازگشت صحیح و فیلتر دسترسی
  - کارکرد سالم در حالت DB راه‌اندازی‌نشده + فراخوانی list_purchasable_features فقط برای key == "economy"
  - محدودیت‌های طول تلگرام (<4000، <=3600 برای commands و user، title<=64، callback<=64) و بهداشت Phase 17
"""

from __future__ import annotations

import ast
import asyncio
import os
import re
import sys
import tempfile
import unicodedata
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

for _k, _v in (
    ("BOT_TOKEN", "1:x"),
    ("ADMIN_TELEGRAM_ID", "42"),
    ("TELEGRAM_API_ID", "1"),
    ("TELEGRAM_API_HASH", "x"),
    ("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A="),
):
    os.environ.setdefault(_k, _v)

from bot import help_content as H  # noqa: E402
from bot import help_panel as HP  # noqa: E402
from core import entitlements, runtime  # noqa: E402
from core.feature_registry import FEATURES  # noqa: E402
from database import db  # noqa: E402


class _StrictHTML(HTMLParser):
    _ALLOWED = {"b", "strong", "i", "em", "u", "ins", "s", "strike", "del", "span", "tg-spoiler", "a", "code", "pre", "blockquote"}
    _ENTITIES = {"lt", "gt", "amp", "quot", "apos"}

    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.stack: list[str] = []
        self.errs: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag not in self._ALLOWED:
            self.errs.append(f"disallowed<{tag}>")
        self.stack.append(tag)

    def handle_endtag(self, tag):
        if not self.stack or self.stack[-1] != tag:
            self.errs.append(f"mismatch</{tag}>")
        elif self.stack:
            self.stack.pop()

    def handle_entityref(self, name):
        if name.lower() not in self._ENTITIES:
            self.errs.append(f"entity&{name};")

    def handle_data(self, data):
        if "<" in data:
            self.errs.append(f"raw_lt:{data[:30]!r}")
        if any(t in ("code", "pre") for t in self.stack) and "\u200f" in data:
            self.errs.append(f"rlm_in_code:{data[:30]!r}")


def _assert_phase17_clean(text: str, label: str = "") -> None:
    for em in ("ℹ️", "ℹ", "🆔", "🆘", "🆓", "🅰️", "🅰"):
        assert em not in text, f"[{label}] banned BiDi-L emoji {em}"
    p = _StrictHTML()
    p.feed(text)
    p.close()
    assert not p.stack and not p.errs, f"[{label}] HTML issue: {p.errs} stack={p.stack}"
    for idx, ln in enumerate(text.splitlines(), 1):
        clean = re.sub(r"<[^>]+>", "", ln).strip()
        if not clean:
            continue
        first_strong = None
        for ch in clean:
            bd = unicodedata.bidirectional(ch)
            if bd in ("L", "R", "AL"):
                first_strong = bd
                break
        if re.search(r"[\u0600-\u06FF]", clean):
            assert first_strong != "L", f"[{label}] line {idx} LTR flip: {clean!r}"


def test_help_content_architecture_brand_and_no_ai_leaks():
    # ۱) help_content کاملاً همگام و بدون وابستگی DB / bot.handlers است
    src = (ROOT / "bot" / "help_content.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        assert not isinstance(node, ast.AsyncFunctionDef), "help_content must remain 100% sync"
        if isinstance(node, ast.Import):
            for a in node.names:
                assert not a.name.startswith("database") and not a.name.startswith("bot.handlers")
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("database") and not node.module.startswith("bot.handlers")

    # ۲) هم‌خوانی دقیق چیدمان با SECTIONS
    layout_keys = {k for row in H.MAIN_LAYOUT for k in row}
    for rows in H.CHILDREN.values():
        layout_keys |= {k for row in rows for k in row}
    assert layout_keys == set(H.SECTIONS)
    assert H._SECTION_REQUIREMENTS["save"] == ("save_from_link", "sticker_convert", "translate", "joiner")

    # ۳) برند جدید و نبود رشته‌های قدیمی یا نشت ادمین در AI
    hp_src = (ROOT / "bot" / "help_panel.py").read_text(encoding="utf-8")
    assert "SelfBot Pro" not in hp_src
    for forbidden in ("SelfBot Pro", "@آیدی_ربات", "پروفایل کاربری"):
        assert forbidden not in H.MAIN_TEXT
        for k, sec in H.SECTIONS.items():
            assert forbidden not in sec["text"], f"{forbidden} found in SECTIONS[{k}]"
    assert ".env" not in H.SECTIONS["ai"]["text"]
    assert "AI_PROVIDERS" not in H.SECTIONS["ai"]["text"]

    public_all = frozenset(k for k in FEATURES if k != "emoji_id")
    ai_user = H.section_text_for_user("ai", public_all, is_admin=False)
    assert ".env" not in ai_user and "AI_PROVIDERS" not in ai_user
    assert "playfull" not in ai_user

    # ۴) محدودیت‌های طول و بهداشت Phase 17 روی تمام خروجی‌ها
    assert len(H.SECTIONS["commands"]["text"]) <= 3600
    assert len(H.SECTIONS["user"]["text"]) <= 3600
    for k, sec in H.SECTIONS.items():
        assert len(sec["text"]) < 4000, (k, len(sec["text"]))
        assert len(sec["title"].encode("utf-8")) <= 64, k
        assert len(f"hlp:{k}:{2**63}".encode("utf-8")) <= 64, k

    all_feats = frozenset(FEATURES)
    _assert_phase17_clean(H.MAIN_TEXT, "MAIN_TEXT")
    for is_adm in (False, True):
        feats = all_feats if is_adm else public_all
        idx_txt = H.text_index_for_user(feats, is_admin=is_adm)
        assert len(idx_txt) < 4000
        _assert_phase17_clean(idx_txt, f"index adm={is_adm}")
        for k in H.SECTIONS:
            rendered = H.section_text_for_user(
                k,
                feats,
                is_admin=is_adm,
                point_locked_features=[
                    (f"f{i}", f"قابلیت {i} <X>", 100 * i) for i in range(1, 13)
                ]
                if k == "economy"
                else None,
            )
            assert len(rendered) < 4000, (k, is_adm, len(rendered))
            _assert_phase17_clean(rendered, f"sec[{k}] adm={is_adm}")


def test_live_economy_settings_and_partial_dict_safety():
    # Partial dict باید بدون KeyError کار کند
    txt_partial = H.section_text_for_user(
        "economy",
        frozenset(),
        econ_snap={"ai_token_coin_price": 135},
    )
    assert "135" in txt_partial

    # بازتاب مقادیر زنده در economy / betting / ai
    txt_eco = H.section_text_for_user(
        "economy",
        frozenset(),
        econ_snap={
            "ai_token_coin_price": 135,
            "missions_enabled": 0,
            "referral_enabled": 1,
            "referral_profile_monthly_cap": 7,
        },
        bot_username="CustomXpBot",
        point_locked_features=[("mute_user", "سکوت کاربر <Bad>", 450)],
    )
    assert "@CustomXpBot" in txt_eco
    assert "موقتاً غیرفعال" in txt_eco
    assert "7 نفر در ماه" in txt_eco
    assert "سکوت کاربر &lt;Bad&gt;" in txt_eco
    assert "450 سکه" in txt_eco
    _assert_phase17_clean(txt_eco, "eco_live")

    # آیتم قفل‌شده نباید .سکوت را به commands نشت دهد
    cmds_starter = H.section_text_for_user("commands", frozenset({"dice"}), is_admin=False)
    assert ".سکوت" not in cmds_starter

    # تنظیمات زنده بازی شرطی (rake=0 و غیرفعالی بلک‌جک)
    txt_bet_free = H.section_text_for_user(
        "betting",
        frozenset({"inline_games"}),
        econ_snap={"pvp_rake_percent": 0, "bet_game_blackjack_enabled": 0},
    )
    assert "بدون کارمزد" in txt_bet_free
    assert "بلک‌جک (۲۱) (موقتاً غیرفعال)" in txt_bet_free

    txt_bet_rake = H.section_text_for_user(
        "betting",
        frozenset({"inline_games"}),
        econ_snap={"pvp_rake_percent": 20},
    )
    assert "20٪" in txt_bet_rake

    txt_ai = H.section_text_for_user(
        "ai",
        frozenset({"ai_prompt"}),
        econ_snap={"ai_token_coin_price": 135},
    )
    assert "135" in txt_ai


def test_sections_gating_aliases_parent_navigation_and_uninitialized_db():
    # Alias resolution
    for al in ("اکونومی", "فروشگاه", "economy", "shop", "missions"):
        assert H.resolve_section_for_user(al, frozenset()) == "economy"
    for al in ("شرط‌بندی", "بلک‌جک", "پنالتی", "roulette"):
        assert H.resolve_section_for_user(al, frozenset({"inline_games"})) == "betting"
        assert H.resolve_section_for_user(al, frozenset()) is None
    for al in ("سکوت", "سایلنت", "mute"):
        assert H.resolve_section_for_user(al, frozenset({"mute_user"})) == "mute"
        assert H.resolve_section_for_user(al, frozenset()) is None

    # Empty row guard when inline_games disallowed
    kb_fun_no_games = HP.help_markup("fun", 1001, allowed_features=frozenset({"dice"}))
    for row in kb_fun_no_games.inline_keyboard:
        assert len(row) > 0
        assert all("betting" not in (b.callback_data or "") for b in row)

    # Parent back-buttons (betting -> fun, mute -> protect) in both PV (0) & inline (1001)
    for owner in (0, 1001):
        kb_bet = HP.help_markup("betting", owner, allowed_features=frozenset({"inline_games"}))
        cbs_bet = [b.callback_data for row in kb_bet.inline_keyboard for b in row]
        assert f"hlp:fun:{owner}" in cbs_bet

        kb_mute = HP.help_markup("mute", owner, allowed_features=frozenset({"mute_user"}))
        cbs_mute = [b.callback_data for row in kb_mute.inline_keyboard for b in row]
        assert f"hlp:protect:{owner}" in cbs_mute

    # Uninitialized DB fallback safety on cmd_help / cb_help_nav / inline_help / build_inline_help_article
    async def run_uninit():
        await db.close_db()
        runtime.bot_username = "selfer_pro_bot"
        runtime.selfbot_accounts[9001] = 1

        replies: list[tuple[str, dict]] = []

        async def _reply(text, **kw):
            replies.append((text, kw))

        upd_cmd = SimpleNamespace(
            effective_user=SimpleNamespace(id=9001),
            message=SimpleNamespace(reply_text=_reply),
        )
        await HP.cmd_help(upd_cmd, SimpleNamespace(bot=SimpleNamespace(username="selfer_pro_bot")))
        assert len(replies) == 1 and "Xp" in replies[0][0]

        iq_ans: list = []

        async def _iq_answer(res, **_kw):
            iq_ans.extend(res)

        upd_iq = SimpleNamespace(
            inline_query=SimpleNamespace(
                from_user=SimpleNamespace(id=9001),
                query="help اکونومی",
                answer=_iq_answer,
            )
        )
        await HP.inline_help(upd_iq, SimpleNamespace(bot=SimpleNamespace(username="selfer_pro_bot")))
        assert len(iq_ans) == 1 and "اکونومی" in iq_ans[0].title

        art = await HP.build_inline_help_article(9001, "help")
        assert art is not None and "Xp" in art.title

        # Inline nav with query.message=None (closed & valid nav)
        edits: list[str] = []

        class _Q:
            def __init__(self, data: str):
                self.data = data
                self.from_user = SimpleNamespace(id=9001)
                self.message = None

            async def answer(self, *_a, **_kw):
                pass

            async def edit_message_text(self, text, **_kw):
                edits.append(text)

        await HP.cb_help_nav(
            SimpleNamespace(callback_query=_Q("hlp:economy:9001"), effective_user=SimpleNamespace(id=9001)),
            SimpleNamespace(bot=SimpleNamespace(username="selfer_pro_bot")),
        )
        await HP.cb_help_nav(
            SimpleNamespace(callback_query=_Q("hlp:x:9001"), effective_user=SimpleNamespace(id=9001)),
            SimpleNamespace(bot=SimpleNamespace(username="selfer_pro_bot")),
        )
        assert "اکونومی" in edits[0] and "بسته شد" in edits[1]

    asyncio.run(run_uninit())


def test_help_panel_pulls_live_econ_and_lazy_shop_only_for_economy(monkeypatch):
    old_dsn = db.DB_DSN
    tmpdir = tempfile.TemporaryDirectory(prefix="p19c3_")
    db_file = Path(tmpdir.name) / "test_19c3.db"
    db.DB_DSN = f"sqlite+aiosqlite:///{db_file.as_posix()}"

    async def run():
        await db.close_db()
        await db.init_db()
        u = await db.create_user(9101, "Ali", "ali")
        await db.update_user(9101, tier_slug="active")
        await db.set_system_setting_int("ai_token_coin_price", 135)
        entitlements.invalidate_all()

        shop_calls = 0
        orig_list_shop = entitlements.list_purchasable_features

        async def _spy_shop(uid: int):
            nonlocal shop_calls
            shop_calls += 1
            return await orig_list_shop(uid)

        monkeypatch.setattr(entitlements, "list_purchasable_features", _spy_shop)

        edits: list[str] = []

        class _Q:
            def __init__(self, data: str):
                self.data = data
                self.from_user = SimpleNamespace(id=9101)
                self.message = None

            async def answer(self, *_a, **_kw):
                pass

            async def edit_message_text(self, text, **_kw):
                edits.append(text)

        ctx = SimpleNamespace(bot=SimpleNamespace(username="selfer_pro_bot"))
        # Tab غیر economy نباید list_purchasable_features را صدا بزند
        await HP.cb_help_nav(
            SimpleNamespace(callback_query=_Q("hlp:start:9101"), effective_user=SimpleNamespace(id=9101)),
            ctx,
        )
        assert shop_calls == 0

        # Tab economy هم تنظیم زنده (135) و هم آیتم‌های قابل خرید (سکوت کاربر) را می‌گیرد
        await HP.cb_help_nav(
            SimpleNamespace(callback_query=_Q("hlp:economy:9101"), effective_user=SimpleNamespace(id=9101)),
            ctx,
        )
        assert shop_calls == 1
        assert "135" in edits[-1] and "سکوت کاربر" in edits[-1]

        await db.close_db()

    try:
        asyncio.run(run())
    finally:
        db.DB_DSN = old_dsn
        entitlements.invalidate_all()
        tmpdir.cleanup()
