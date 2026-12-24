"""
Phase 17: Strict Admin Visibility Isolation + Telegram HTML, Parse-Mode & Persian RTL Hygiene.
"""

from __future__ import annotations

import ast
import html
from html.parser import HTMLParser
import os
import pathlib
import re
import sys
from types import SimpleNamespace
import unicodedata

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bot import admin as bot_admin  # noqa: E402
from bot import admin_backup, admin_broadcast, admin_content_pool, admin_entitlements  # noqa: E402
from bot import help_content as H  # noqa: E402
from bot import inline_games as ig  # noqa: E402
from bot import start_messages as sm  # noqa: E402
from bot import translate_panel as tp  # noqa: E402
from core import ai_context, betting_engine, games_engine  # noqa: E402
from core import feature_registry as FR  # noqa: E402
from i18n.fa import TEXTS as FA_STRINGS  # noqa: E402
from plugins.ai_prompt import format_prompt_chunks  # noqa: E402
from plugins.panel import PanelPlugin  # noqa: E402


TELEGRAM_SUPPORTED_TAGS = frozenset({
    "b", "strong", "i", "em", "u", "ins", "s", "strike", "del",
    "code", "pre", "a", "blockquote", "tg-spoiler", "tg-emoji",
})
TELEGRAM_SUPPORTED_ENTITIES = frozenset({"lt", "gt", "amp", "quot"})
FA_CHAR_RE = re.compile(r"[\u0600-\u06FF]")
ANY_HTML_TAG_RE = re.compile(r"</?(?:b|strong|i|em|u|ins|s|strike|del|code|pre|a|blockquote|tg-spoiler|tg-emoji|br|p|div|span|ul|ol|li|h[1-6]|hr)\b[^>]*>", re.IGNORECASE)
UNSUPPORTED_HTML_RE = re.compile(r"</?(?:br|p|div|ul|ol|li|h[1-6]|hr)\b[^>]*>|&(?:nbsp|mdash|ndash|laquo|raquo);", re.IGNORECASE)


class _StrictTelegramHTMLValidator(HTMLParser):
    """Strict stack-based Telegram HTML syntax & nesting validator."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.stack: list[str] = []
        self.errors: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        tl = tag.lower()
        if tl not in TELEGRAM_SUPPORTED_TAGS:
            self.errors.append(f"Unsupported start tag <{tag}>")
        if tl == "blockquote":
            for attr_k, attr_v in attrs:
                if attr_k.lower() != "expandable" or attr_v not in (None, ""):
                    self.errors.append(f"Unsupported attribute {attr_k}={attr_v!r} on <blockquote>")
        if any(parent in ("code", "pre") for parent in self.stack):
            # Inside <pre>, only <code> is allowed in Telegram HTML
            if not (self.stack[-1] == "pre" and tl == "code"):
                self.errors.append(f"Illegal nested tag <{tag}> inside <{self.stack[-1]}>")
        self.stack.append(tl)

    def handle_endtag(self, tag: str) -> None:
        tl = tag.lower()
        if not self.stack:
            self.errors.append(f"Stray closing tag </{tag}>")
            return
        top = self.stack.pop()
        if top != tl:
            self.errors.append(f"Mismatched closing tag </{tag}> expected </{top}>")

    def handle_startendtag(self, tag: str, attrs) -> None:
        self.errors.append(f"Unsupported self-closing tag <{tag}/>")

    def handle_entityref(self, name: str) -> None:
        if name.lower() not in TELEGRAM_SUPPORTED_ENTITIES:
            self.errors.append(f"Unsupported HTML entity &{name};")

    def handle_data(self, data: str) -> None:
        if "<" in data:
            self.errors.append(f"Unescaped '<' in text data: {data[:40]!r}")
        if any(parent in ("code", "pre") for parent in self.stack) and "\u200f" in data:
            self.errors.append(f"RLM \\u200f found inside <{self.stack[-1]}>: {data[:40]!r}")


def _assert_valid_telegram_html(text: str, label: str) -> None:
    p = _StrictTelegramHTMLValidator()
    p.feed(text)
    p.close()
    assert not p.stack, f"{label}: unclosed HTML tags remaining: {p.stack}"
    assert not p.errors, f"{label}: HTML errors: {p.errors}"


def _first_strong_bidi(line: str) -> str | None:
    stripped = re.sub(r"</?[a-zA-Z][^>]*>", "", line)
    for ch in stripped:
        b = unicodedata.bidirectional(ch)
        if b in ("L", "R", "AL"):
            return b
    return None


def _assert_rtl_safe(text: str, label: str) -> None:
    for idx, ln in enumerate(text.splitlines(), 1):
        if FA_CHAR_RE.search(ln):
            b = _first_strong_bidi(ln)
            assert b != "L", f"{label} line {idx} flips LTR ({b!r}): {ln!r}"


# ═══════════════════════════════════════════════════════════
# 1) STRICT ADMIN VISIBILITY & DIRECT CALLBACK GUARD
# ═══════════════════════════════════════════════════════════


def test_help_and_selfbot_panel_hide_admin_info_from_regular_users(monkeypatch):
    public_all = frozenset(k for k in FR.FEATURES if k != "emoji_id")

    # Help sections for non-admin
    mgmt_user = H.section_text_for_user("mgmt", public_all, is_admin=False)
    for leak in ("وضعیت سرور", "RAM", "CPU", "تعداد کلاینت", "مدیریت", ".ایموجی", "emojiid", ".وضعیت"):
        assert leak not in mgmt_user
    assert "دستورات پایه" in mgmt_user

    faq_user = H.section_text_for_user("faq", public_all, is_admin=False)
    for leak in ("AI_BASE_URL", ".env", "ai_check.py", "تست دقیق روی سرور"):
        assert leak not in faq_user

    cmds_user = H.section_text_for_user("commands", public_all, is_admin=False)
    assert "وضعیت سرور" not in cmds_user
    assert "ابزار ادمین" not in cmds_user
    assert ".ایموجی" not in cmds_user
    assert ".وضعیت" not in cmds_user

    # Admin still sees full controls & diagnostics
    mgmt_adm = H.section_text_for_user("mgmt", frozenset(FR.FEATURES), is_admin=True)
    assert "وضعیت سرور" in mgmt_adm and "RAM" in mgmt_adm and ".ایموجی" in mgmt_adm and ".وضعیت" in mgmt_adm
    faq_adm = H.section_text_for_user("faq", frozenset(FR.FEATURES), is_admin=True)
    assert "AI_BASE_URL" in faq_adm and "tools/ai_check.py" in faq_adm

    # Selfbot .پنل and .وضعیت isolation
    async def run():
        edits: list[tuple[str, dict]] = []

        class _FakeClient:
            def add_event_handler(self, *_a, **_kw):
                pass

            async def get_me(self):
                return SimpleNamespace(id=999999)

        plugin = PanelPlugin(_FakeClient(), user_id=202)
        await plugin.start()

        # Map handler callbacks by function name
        by_name = {cb.__name__: cb for cb, _ in plugin._handlers}
        panel_cb = by_name["panel_cmd"]
        status_cb = by_name["status_cmd"]

        class _FakeEvent:
            out = True
            chat_id = 555

            async def edit(self, text, **kw):
                edits.append((text, kw))

        monkeypatch.setattr("plugins.panel.db.get_features", lambda _uid: _async_val([]))
        monkeypatch.setattr("core.entitlements.get_effective_features", lambda _uid: _async_val(set(public_all)))

        # Non-admin
        monkeypatch.setattr("plugins.panel.db.get_user_by_db_id", lambda _uid: _async_val({"id": 202, "telegram_id": 999999}))
        await panel_cb(_FakeEvent())
        await status_cb(_FakeEvent())

        panel_txt, panel_kw = edits[0]
        status_txt, status_kw = edits[1]
        assert panel_kw.get("parse_mode") == "html"
        assert status_kw.get("parse_mode") == "html"
        assert "پنل مدیریت" not in panel_txt and "وضعیت سرور" not in panel_txt
        assert "وضعیت حساب" in status_txt
        for secret in ("RAM", "CPU", "کلاینت‌های فعال"):
            assert secret not in status_txt

        # Admin
        edits.clear()
        import plugins.panel as panel_mod
        monkeypatch.setattr("plugins.panel.db.get_user_by_db_id", lambda _uid: _async_val({"id": 202, "telegram_id": int(panel_mod.ADMIN_TELEGRAM_ID or 1)}))
        monkeypatch.setattr("plugins.panel.ADMIN_TELEGRAM_ID", int(panel_mod.ADMIN_TELEGRAM_ID or 1))
        await panel_cb(_FakeEvent())
        await status_cb(_FakeEvent())
        assert "وضعیت سرور" in edits[0][0]
        assert "RAM" in edits[1][0] and "CPU" in edits[1][0] and "کلاینت‌های فعال" in edits[1][0]

    import asyncio
    asyncio.run(run())


async def _async_val(v):
    return v


def test_admin_bot_callbacks_reject_non_admin_silently():
    async def run():
        alerts: list[tuple[str | None, bool]] = []
        edits: list[str] = []

        class _FakeQuery:
            def __init__(self, data: str):
                self.data = data
                self.from_user = SimpleNamespace(id=non_admin_tg, first_name="User", username="u")
                self.message = SimpleNamespace(chat_id=12345)

            async def answer(self, text: str | None = None, show_alert: bool = False):
                alerts.append((text, show_alert))

            async def edit_message_text(self, text: str, **_kw):
                edits.append(text)

        non_admin_tg = 987654321

        for fn, data in (
            (bot_admin.cb_admin, "admin_panel"),
            (bot_admin.cb_admin_stats, "admin_stats"),
            (bot_admin.cb_admin_requests, "admin_requests"),
            (bot_admin.cb_admin_users, "admin_users"),
            (admin_entitlements.cb_admin_entitlements, "ae:m"),
            (admin_broadcast.cb_admin_broadcast, "bc:menu"),
            (admin_content_pool.cb_admin_content_pool, "cp:menu"),
            (admin_backup.cb_admin_backup, "bk:list:0"),
        ):
            alerts.clear()
            edits.clear()
            upd = SimpleNamespace(
                effective_user=SimpleNamespace(id=non_admin_tg, first_name="User", username="u"),
                effective_chat=SimpleNamespace(id=non_admin_tg),
                callback_query=_FakeQuery(data),
            )
            ctx = SimpleNamespace(user_data={}, bot=None)
            await fn(upd, ctx)
            assert not edits, f"Non-admin leaked UI edit on {data}"
            assert alerts and alerts[0][1] is True, f"Non-admin was not rejected with alert on {data}"

    import asyncio
    asyncio.run(run())


# ═══════════════════════════════════════════════════════════
# 2) STRICT TELEGRAM HTML & AI SANITIZER VALIDATION
# ═══════════════════════════════════════════════════════════


def test_rendered_telegram_html_is_valid_balanced_and_rtl_safe():
    all_feats = frozenset(FR.FEATURES)
    public_feats = frozenset(k for k in FR.FEATURES if k != "emoji_id")
    # 1) All help sections (admin + non-admin)
    _assert_valid_telegram_html(H.MAIN_TEXT, "help MAIN_TEXT")
    _assert_rtl_safe(H.MAIN_TEXT, "help MAIN_TEXT")
    for is_adm in (False, True):
        feats = all_feats if is_adm else public_feats
        idx_txt = H.text_index_for_user(feats, is_admin=is_adm)
        _assert_valid_telegram_html(idx_txt, f"help index adm={is_adm}")
        _assert_rtl_safe(idx_txt, f"help index adm={is_adm}")
        for key in H.SECTIONS:
            txt = H.section_text_for_user(key, feats, is_admin=is_adm)
            _assert_valid_telegram_html(txt, f"help[{key}] adm={is_adm}")
            _assert_rtl_safe(txt, f"help[{key}] adm={is_adm}")

    # 2) Start messages (all 7 segments + XSS name)
    for seg in sm.SEGMENT_COPY_POOLS:
        u = {
            "id": 1, "telegram_id": 1001, "plan": "premium",
            "loyalty_points": 500, "tier_slug": "starter",
        }
        txt = sm.build_registered_start_text(SimpleNamespace(id=1001, first_name="<b>Ali&Co</b>"), u, is_online=False)
        _assert_valid_telegram_html(txt, f"start[{seg}]")
        _assert_rtl_safe(txt, f"start[{seg}]")

    # 3) Betting stake picker (with English + XSS game titles)
    card_txt, card_kb = betting_engine.build_stake_picker_card(
        "mines",
        "Mines <Pro>",
        {"id": 1, "telegram_id": 1001, "loyalty_points": 500, "tier_slug": "starter"},
    )
    _assert_valid_telegram_html(card_txt, "betting picker")
    _assert_rtl_safe(card_txt, "betting picker")
    for row in card_kb.inline_keyboard:
        for b in row:
            assert not ANY_HTML_TAG_RE.search(b.text)

    # 4) i18n FA HTML strings
    sample_fmt = {
        "name": "کاربر &lt;1&gt;",
        "status": "متصل",
        "plan": "فعال",
        "feature": "ضد حذف",
        "target": "پیام‌های ذخیره‌شده",
        "req_id": "12",
        "title": "طلایی",
        "price": "50,000",
        "expires": "1405/01/01",
        "days": "30",
        "reason": "تست",
        "status_line": "تایید",
        "date": "1405/01/01",
        "pending": "2",
        "total": "10",
        "premium": "5",
        "banned": "0",
        "sessions": "4",
        "page": "1",
        "username": " @ali",
        "tg_id": "12345",
        "features": "3",
        "error": "خطا",
        "timeout": "60",
        "query": "تست",
        "card_number": "6037-0000",
        "card_owner": "علی",
        "progress": "50%",
        "src": "کانال",
        "dst": "گروه",
        "done": "5",
        "fail": "0",
    }
    for key, tmpl in FA_STRINGS.items():
        if "<" in tmpl or ">" in tmpl:
            # Substitute placeholders that might exist
            keys_needed = re.findall(r"\{([a-zA-Z_]+)\}", tmpl)
            rendered = tmpl.format(**{k: sample_fmt.get(k, "تست") for k in keys_needed})
            _assert_valid_telegram_html(rendered, f"i18n[{key}]")
            _assert_rtl_safe(rendered, f"i18n[{key}]")

    # 5) Inline games cards & buttons
    mines_cfg_txt, mines_cfg_kb = ig.render_mines_config_card(1, "Alice <Pro>", bet=0, mines=5, balance=100)
    _assert_valid_telegram_html(mines_cfg_txt, "mines config")
    _assert_rtl_safe(mines_cfg_txt, "mines config")
    for row in mines_cfg_kb.inline_keyboard:
        for b in row:
            assert not ANY_HTML_TAG_RE.search(b.text)
            if FA_CHAR_RE.search(b.text):
                assert _first_strong_bidi(b.text) != "L", f"Button BiDi L: {b.text!r}"

    mg = games_engine.MinesGame.create_board(
        game_id="mn_test",
        msg_key="inline:1",
        host_db_id=1,
        host_tg_id=10,
        host_name="Alice",
        bet_amount=0,
        mines_count=5,
        now_mono=1.0,
        allow_free_play=True,
    )
    mg_txt, _ = ig.render_mines_board_card(mg)
    _assert_valid_telegram_html(mg_txt, "mines board")
    _assert_rtl_safe(mg_txt, "mines board")

    # 6) Translate buttons RTL check
    for code, (lbl, _en) in tp.LANG_CATALOG.items():
        if FA_CHAR_RE.search(lbl) or code == "ar":
            assert _first_strong_bidi(lbl) != "L", f"Translate button {code} flipped LTR: {lbl!r}"


def test_ai_html_sanitizer_eliminates_unsupported_llm_tags():
    raw_llm = "<p>سلام&nbsp;دنیا</p><br/><br><div>متن — تست&mdash;خوب</div><ul><li>آیتم ۱</li></ul>"
    cleaned = ai_context.normalize_ai_html_tags(raw_llm)
    assert "<br" not in cleaned.lower()
    assert "</br" not in cleaned.lower()
    assert "<p>" not in cleaned.lower()
    assert "&nbsp;" not in cleaned.lower()
    assert "&mdash;" not in cleaned.lower()

    chunks = format_prompt_chunks("سوال <من>", raw_llm)
    for c in chunks:
        _assert_valid_telegram_html(c, "ai_prompt sanitized")

    tr_html = tp.format_translation_output("Hello & <World>", raw_llm)
    _assert_valid_telegram_html(tr_html, "translate sanitized")


# ═══════════════════════════════════════════════════════════
# 3) AST NON-HTML SURFACE & UNSUPPORTED-TAG SCAN
# ═══════════════════════════════════════════════════════════


def _docstring_node_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            st = node.body[0]
            if isinstance(st, ast.Expr) and isinstance(st.value, ast.Constant) and isinstance(st.value.value, str):
                ids.add(id(st.value))
    return ids


def test_ast_no_unsupported_html_and_no_html_in_non_html_surfaces():
    non_html_ctors = frozenset({
        "styled_button", "InlineKeyboardButton", "KeyboardButton", "InlineQueryResultArticle",
    })
    for folder in ("bot", "core", "plugins", "i18n"):
        for path in sorted((ROOT / folder).glob("*.py")):
            if path.name == "backup_exporter.py":
                continue
            src = path.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=str(path))
            doc_ids = _docstring_node_ids(tree)

            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in doc_ids:
                    # Exclude regex literal definitions inside ai_context sanitizer
                    if path.name == "ai_context.py" and node.lineno <= 55:
                        continue
                    assert not UNSUPPORTED_HTML_RE.search(node.value), (
                        f"Unsupported Telegram HTML/entity in {path.name}:{node.lineno}: {node.value[:80]!r}"
                    )

                if isinstance(node, ast.Call):
                    fn_name = None
                    if isinstance(node.func, ast.Name):
                        fn_name = node.func.id
                    elif isinstance(node.func, ast.Attribute):
                        fn_name = node.func.attr

                    # Check query.answer(...) and button/article ctors
                    if fn_name in non_html_ctors:
                        for arg in list(node.args) + [kw.value for kw in node.keywords]:
                            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                                assert not ANY_HTML_TAG_RE.search(arg.value), (
                                    f"HTML tag inside non-HTML {fn_name} in {path.name}:{node.lineno}: {arg.value!r}"
                                )
                    if (
                        isinstance(node.func, ast.Attribute)
                        and node.func.attr == "answer"
                        and isinstance(node.func.value, ast.Name)
                        and node.func.value.id in ("query", "q")
                    ):
                        for arg in list(node.args) + [kw.value for kw in node.keywords if kw.arg == "text"]:
                            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                                assert not ANY_HTML_TAG_RE.search(arg.value), (
                                    f"HTML tag inside query.answer in {path.name}:{node.lineno}: {arg.value!r}"
                                )

                    # Check zero parse_mode="Markdown" across bot/ and plugins/
                    if folder in ("bot", "plugins"):
                        for kw in node.keywords:
                            if kw.arg == "parse_mode" and isinstance(kw.value, ast.Constant):
                                val = str(kw.value.value or "").lower()
                                assert "markdown" not in val, (
                                    f"Forbidden parse_mode={kw.value.value!r} in {path.name}:{node.lineno}"
                                )
