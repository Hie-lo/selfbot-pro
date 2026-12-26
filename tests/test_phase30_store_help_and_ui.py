"""
Phase 30 tests:
1. Store item rows (`_build_point_shop_view` & `build_start_shop_view`) pair every item
   with a read-only `❔` pop-up help button in RTL order (`[❔, item_btn]`) and concise labels.
2. `cb_shop_info` returns plain-text, non-HTML, UTF-16-safe (`<= 195`) Persian help pop-ups
   for all registered features + token packs without mutating DB or hardcoding coin prices.
3. Unknown keys use a safe Persian fallback; handler routing resolves `^shop:info:`.
4. Complete UI/help/source rename: `قابلیت‌های ویژه` (zero `ویژگی‌های ویژه`).
"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from telegram import Update

_TMP_DIR = tempfile.mkdtemp(prefix="selfbot_phase30_")
_DB_FILE = os.path.join(_TMP_DIR, "test_phase30.db")
os.environ.setdefault("DATABASE_URL", f"sqlite+aiosqlite:///{_DB_FILE}")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("SESSION_SECRET_KEY", "test_secret_key_for_ci_32_bytes_min")

from bot import help_content, keyboards, user_profile  # noqa: E402
from core import entitlements, loyalty  # noqa: E402
from core.feature_registry import FEATURES  # noqa: E402
from database import db  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


class _FakeQuery:
    def __init__(self, data: str, tg_id: int = 88001):
        self.data = data
        self.from_user = SimpleNamespace(id=tg_id, first_name="تست", username="test_p30")
        self.answers: list[tuple[str, bool]] = []
        self.edits: list[tuple] = []
        self.message = SimpleNamespace(chat=SimpleNamespace(id=tg_id))

    async def answer(self, text: str = "", show_alert: bool = False, **kwargs):
        self.answers.append((text, show_alert))

    async def edit_message_text(self, *args, **kwargs):
        self.edits.append((args, kwargs))


async def _reset_db() -> None:
    await db.close_db()
    if os.path.exists(_DB_FILE):
        os.remove(_DB_FILE)
    await db.init_db()


@pytest.mark.asyncio
async def test_store_rows_have_rtl_help_buttons_and_concise_labels():
    await _reset_db()
    try:
        tg_id = 30001
        await db.create_user(tg_id, first_name="کاربر", username="u30001")
        user = await db.get_user(tg_id)
        uid = int(user["id"])
        # سطح ۶ با سکه زیاد تا همه قابلیت‌های قابل خرید + بسته ۱ و ۳ توکن نمایش داده شوند
        await loyalty.set_user_tier_manual(uid, "vip")
        await loyalty.adjust_user_loyalty_points(uid, 50000)

        text, kb = await user_profile._build_point_shop_view(uid)
        assert "فروشگاه سکه" in text

        item_rows = [
            row
            for row in kb.inline_keyboard
            if any(
                btn.callback_data
                and (btn.callback_data.startswith("up:buy:") or btn.callback_data.startswith("up:buy_tok:"))
                for btn in row
            )
        ]
        assert len(item_rows) >= 3  # حداقل یک قابلیت + tok_1 + tok_3

        seen_info_cbs: list[str] = []
        for row in item_rows:
            assert len(row) == 2
            help_btn, item_btn = row[0], row[1]
            assert help_btn.text == "❔"
            assert help_btn.callback_data and help_btn.callback_data.startswith("shop:info:")
            assert len(item_btn.text) <= 20, f"button too wide: {item_btn.text!r}"
            seen_info_cbs.append(help_btn.callback_data)

        assert "shop:info:tok_1" in seen_info_cbs
        assert "shop:info:tok_3" in seen_info_cbs

        # نمای دیپ‌لینک تایید خرید (/start shop_<key>) نیز دکمه ❔ داشته باشد
        first_fkey = next(
            cb.split(":", 2)[2]
            for cb in seen_info_cbs
            if not cb.endswith("tok_1") and not cb.endswith("tok_3")
        )
        start_text, start_kb = await user_profile.build_start_shop_view(uid, first_fkey)
        assert "تایید خرید" in start_text
        confirm_row = start_kb.inline_keyboard[0]
        assert len(confirm_row) == 2
        assert confirm_row[0].text == "❔"
        assert confirm_row[0].callback_data == f"shop:info:{first_fkey}"
        assert confirm_row[1].callback_data == f"up:buyc:{first_fkey}"
        assert len(confirm_row[1].text) <= 20
    finally:
        await db.close_db()


@pytest.mark.asyncio
async def test_cb_shop_info_covers_all_items_safely_without_mutations():
    await _reset_db()
    try:
        tg_id = 30002
        await db.create_user(tg_id, first_name="کاربر", username="u30002")
        before = dict(await db.get_user(tg_id))

        all_keys = list(FEATURES.keys()) + ["tok_1", "tok_3"]
        for key in all_keys:
            assert key in user_profile.SHOP_ITEM_DESCRIPTIONS, f"Missing shop info for {key}"
            q = _FakeQuery(f"shop:info:{key}", tg_id=tg_id)
            upd = Update(update_id=1, callback_query=q)
            await user_profile.cb_shop_info(upd, None)

            assert len(q.answers) == 1
            assert q.edits == []
            msg, show_alert = q.answers[0]
            assert show_alert is True
            assert len(msg.strip()) >= 20
            assert user_profile._utf16_len(msg) <= 195
            # متن ساده غیر-HTML و عاری از ایموجی‌های ممنوعه Phase 17
            assert not any(ch in msg for ch in ("<", ">", "&"))
            for bad_emoji in ("ℹ️", "🆔", "🆘", "🆓", "🅰️"):
                assert bad_emoji not in msg
            # بدون قیمت سکه‌ای هاردکد
            assert not re.search(r"\d+\s*سکه", msg)

        # کلید نامعتبر -> fallback امن
        q_bad = _FakeQuery("shop:info:unknown_item_999", tg_id=tg_id)
        await user_profile.cb_shop_info(Update(update_id=2, callback_query=q_bad), None)
        assert q_bad.answers == [("توضیحی برای این مورد ثبت نشده است.", True)]
        assert q_bad.edits == []

        # بدون هیچ تغییری در DB
        after = dict(await db.get_user(tg_id))
        assert before["loyalty_points"] == after["loyalty_points"]
        assert before["ai_tokens"] == after["ai_tokens"]
        assert before["tier_slug"] == after["tier_slug"]
    finally:
        await db.close_db()


def test_special_features_rename_complete_and_no_legacy_wording():
    kb = keyboards.main_menu_kb(has_account=True, is_admin=False, allowed_features=set(FEATURES.keys()))
    labels = [btn.text for row in kb.inline_keyboard for btn in row]
    assert "⭐ قابلیت‌های ویژه" in labels
    assert not any("ویژگی‌های ویژه" in t or "ویژگی های ویژه" in t for t in labels)

    # هیچ رشته‌ای با عنوان قدیمی در ماژول‌های کد و ترجمه باقی نمانده باشد
    for rel_dir in ("bot", "core", "plugins", "i18n"):
        for path in (ROOT / rel_dir).rglob("*.py"):
            if "backup" in path.name.lower():
                continue
            src = path.read_text(encoding="utf-8")
            assert "ویژگی‌های ویژه" not in src, f"Found legacy label in {path}"
            assert "ویژگی های ویژه" not in src, f"Found legacy label in {path}"

    # بخش commands در راهنما همچنان زیر سقف ایمن ۳۶۰۰ کاراکتر باقی بماند
    adm_text = help_content.section_text_for_user(
        "commands",
        set(FEATURES.keys()),
        is_admin=True,
    )
    assert len(adm_text) <= 3600
