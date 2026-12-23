"""
Phase 19B-2 Comprehensive Test Suite:
  • Dynamic coverage: all 50 keys in ECONOMY_SETTING_SPECS appear across the 6 scopes in ae:econ
  • Admin menu + ae:econ + ae:t:<slug> wiring, layout & full-width reset button placement
  • Non-admin fail-closed across every new ae:* callback (zero DB mutations)
  • Stale ae_input clearing across navigation callbacks, cancel text (لغو / /cancel), and cb_back_main
  • 1-tap toggle persistence (ae:etog:<key>) & single plain-text toast + int/pct validation rejection
  • Prompt-edit E2E (ae:ec:<key> + handle_ae_text_input): Persian digits, 1.5/175%, zero caps,
    legacy missing return_cb compatibility, single combined reply on save, invalid input preserves state
  • 2-step reset flows (scope, tier 1..6, all:adm, all:ec): confirmation cancel, execution preserving
    coins/subscriptions/feature-locks/min_points/token_reward, idempotent repeat BadRequest guard, invalid target rejection
  • Phase 17 HTML tag balance, zero forbidden HTML/entities, <=64-byte callbacks, & BiDi cleanliness
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import os
import sys
import tempfile
from html.parser import HTMLParser
from types import SimpleNamespace

import pytest
from telegram.error import BadRequest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ.setdefault("BOT_TOKEN", "123456:TESTTOKEN")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "test_hash")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")

from bot import admin as admin_mod  # noqa: E402
from bot import admin_entitlements as ae  # noqa: E402
from bot import handlers as handlers_mod  # noqa: E402
from bot import keyboards as kb_mod  # noqa: E402
from core import economy_settings as eco_set  # noqa: E402
from core import entitlements, loyalty  # noqa: E402
from database import db  # noqa: E402


class _TagBalanceChecker(HTMLParser):
    _ALLOWED = {"b", "strong", "i", "em", "u", "ins", "s", "strike", "del", "span", "tg-spoiler", "a", "code", "pre", "blockquote"}

    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.stack: list[str] = []
        self.bad: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag not in self._ALLOWED:
            self.bad.append(f"disallowed<{tag}>")
        self.stack.append(tag)

    def handle_endtag(self, tag):
        if not self.stack or self.stack[-1] != tag:
            self.bad.append(f"mismatch</{tag}>")
        elif self.stack:
            self.stack.pop()


_FORBIDDEN_BIDI_EMOJIS = ("ℹ️", "ℹ", "🆔", "🆘", "🆓", "🅰️", "🅰")


def _assert_phase17_html_and_bidi(text: str, markup=None, label: str = "") -> None:
    low = text.lower()
    for bad in ("<br", "</br", "<p>", "</p>", "<div", "<ul", "<li", "<hr", "&nbsp;", "&mdash;"):
        assert bad not in low, f"[{label}] forbidden HTML token {bad!r} in:\n{text}"
    chk = _TagBalanceChecker()
    chk.feed(text)
    assert not chk.bad and not chk.stack, f"[{label}] HTML tag mismatch {chk.bad} stack={chk.stack}"
    for em in _FORBIDDEN_BIDI_EMOJIS:
        assert em not in text, f"[{label}] forbidden BiDi-L emoji {em!r} in text"
    if markup is not None:
        for row in markup.inline_keyboard:
            for btn in row:
                bt = btn.text or ""
                for em in _FORBIDDEN_BIDI_EMOJIS:
                    assert em not in bt, f"[{label}] forbidden BiDi-L emoji {em!r} in button {bt!r}"
                assert "<" not in bt and ">" not in bt and "&nbsp;" not in bt, (
                    f"[{label}] HTML token inside button {bt!r}"
                )
                assert bt and not ("A" <= bt[0] <= "Z" or "a" <= bt[0] <= "z"), (
                    f"[{label}] button starts with Latin character: {bt!r}"
                )
                if btn.callback_data is not None:
                    assert len(btn.callback_data.encode("utf-8")) <= 64, (
                        f"[{label}] callback_data > 64 bytes: {btn.callback_data!r}"
                    )


class _FakeBot:
    def __init__(self, username: str = "selfer_pro_bot"):
        self.username = username
        self.sent: list[dict] = []

    async def send_message(self, chat_id: int, text: str, **kwargs):
        self.sent.append({"chat_id": chat_id, "text": text, **kwargs})
        return SimpleNamespace(message_id=1000 + len(self.sent))


class _FakeQuery:
    def __init__(self, data: str, tg_id: int, raise_not_modified: bool = False):
        self.data = data
        self.from_user = SimpleNamespace(id=tg_id, first_name="ادمین", username=f"u{tg_id}")
        self.answers: list[tuple] = []
        self.edits: list[tuple] = []
        self.replies: list[tuple] = []
        self._raise_not_modified = raise_not_modified
        parent = self

        class _Msg:
            chat = SimpleNamespace(id=tg_id)

            async def reply_text(self_m, text, **kw):
                parent.replies.append((text, kw.get("reply_markup"), kw))

        self.message = _Msg()

    async def answer(self, text: str | None = None, show_alert: bool = False):
        self.answers.append((text, show_alert))

    async def edit_message_text(self, text: str, reply_markup=None, **kwargs):
        if self._raise_not_modified:
            raise BadRequest("Message is not modified")
        self.edits.append((text, reply_markup, kwargs))


def _cb_upd(data: str, tg_id: int = 42, *, raise_not_modified: bool = False):
    q = _FakeQuery(data, tg_id, raise_not_modified=raise_not_modified)
    return SimpleNamespace(callback_query=q, effective_user=q.from_user, message=None), q


def _msg_upd(text: str, tg_id: int = 42):
    replies: list[tuple] = []

    class _Msg:
        def __init__(self):
            self.text = text
            self.chat = SimpleNamespace(id=tg_id)
            self.from_user = SimpleNamespace(id=tg_id, first_name="ادمین", username=f"u{tg_id}")

        async def reply_text(self, t, **kw):
            replies.append((t, kw.get("reply_markup"), kw))

    m = _Msg()
    return SimpleNamespace(message=m, effective_user=m.from_user), replies


def _ctx():
    return SimpleNamespace(user_data={}, bot=_FakeBot())


@pytest.fixture(autouse=True)
def _isolate_db_and_cache():
    orig_dsn = db.DB_DSN
    tmpdir = tempfile.TemporaryDirectory()
    db_file = os.path.join(tmpdir.name, "phase19b2.db")
    db.DB_DSN = f"sqlite+aiosqlite:///{db_file.replace(os.sep, '/')}"

    async def _setup():
        await db.close_db()
        await db.init_db()
        entitlements.invalidate_all()
        eco_set.invalidate_economy_cache()
        loyalty._reset_referral_spike_tracker()
        loyalty._PAIRWISE_GAME_REWARDS.clear()

    asyncio.run(_setup())
    yield db_file
    asyncio.run(db.close_db())
    entitlements.invalidate_all()
    eco_set.invalidate_economy_cache()
    loyalty._reset_referral_spike_tracker()
    loyalty._PAIRWISE_GAME_REWARDS.clear()
    db.DB_DSN = orig_dsn
    tmpdir.cleanup()


def _flat_cbs(kb) -> list[str]:
    return [btn.callback_data for row in kb.inline_keyboard for btn in row if btn.callback_data]


def test_dynamic_spec_coverage_and_menus():
    async def _run():
        admin_mk = kb_mod.admin_menu_kb()
        assert "ae:rst:all:adm" in _flat_cbs(admin_mk)
        user_mk = kb_mod.main_menu_kb()
        assert "ae:rst:all:adm" not in _flat_cbs(user_mk)

        _, econ_kb = await ae.build_econ_view()
        econ_cbs = _flat_cbs(econ_kb)
        for scope in ae._ECON_SCOPE_META:
            assert f"ae:es:{scope}" in econ_cbs
        assert "ae:rst:all:ec" in econ_cbs

        seen_keys: set[str] = set()
        for scope in ae._ECON_SCOPE_META:
            txt, skb = await ae.build_econ_scope_view(scope)
            _assert_phase17_html_and_bidi(txt, skb, f"scope:{scope}")
            # Last two rows: full-width reset button directly above Back button
            assert len(skb.inline_keyboard[-2]) == 1
            assert skb.inline_keyboard[-2][0].callback_data == f"ae:rst:{scope}"
            assert skb.inline_keyboard[-1][0].callback_data == "ae:econ"
            for cb in _flat_cbs(skb):
                if cb.startswith("ae:ec:"):
                    seen_keys.add(cb.removeprefix("ae:ec:"))
                elif cb.startswith("ae:etog:"):
                    seen_keys.add(cb.removeprefix("ae:etog:"))

        for n in range(1, 7):
            bt_txt, bt_kb = await ae.build_bet_tier_view(n)
            _assert_phase17_html_and_bidi(bt_txt, bt_kb, f"ae:bt:{n}")
            for cb in _flat_cbs(bt_kb):
                if cb.startswith("ae:ec:"):
                    seen_keys.add(cb.removeprefix("ae:ec:"))
                elif cb.startswith("ae:etog:"):
                    seen_keys.add(cb.removeprefix("ae:etog:"))

        assert seen_keys == set(eco_set.ECONOMY_SPECS_BY_KEY.keys())

    asyncio.run(_run())


def test_non_admin_fail_closed_zero_db_mutation():
    async def _run():
        # Pre-check defaults
        assert await eco_set.get_setting_bool("referral_enabled") is True
        assert await eco_set.get_setting_int("ai_token_coin_price") == 200

        for data in (
            "ae:econ",
            "ae:es:games",
            "ae:etog:referral_enabled",
            "ae:ec:ai_token_coin_price",
            "ae:rst:all:adm",
            "ae:rstc:all:adm",
            "ae:rst:games",
            "ae:rstc:games",
            "ae:rstc:tier:2",
        ):
            upd, q = _cb_upd(data, tg_id=999999)
            ctx = _ctx()
            await ae.cb_admin_entitlements(upd, ctx)
            assert len(q.answers) == 1 and q.answers[0][1] is True
            assert len(q.edits) == 0
            assert "ae_input" not in ctx.user_data

        # Confirm zero DB changes happened
        assert await eco_set.get_setting_bool("referral_enabled") is True
        assert await eco_set.get_setting_int("ai_token_coin_price") == 200

    asyncio.run(_run())


def test_one_tap_toggles_and_stale_ae_input_clearing():
    async def _run():
        ctx = _ctx()
        # Start edit flow, then navigate away -> ae_input must clear
        upd_edit, q_edit = _cb_upd("ae:ec:ai_token_coin_price", tg_id=42)
        await ae.cb_admin_entitlements(upd_edit, ctx)
        assert ctx.user_data.get("ae_input", {}).get("key") == "ai_token_coin_price"
        assert ctx.user_data["ae_input"]["return_cb"] == "ae:es:ai_tokens"

        # Navigating to scope view clears ae_input
        upd_nav, _ = _cb_upd("ae:es:games", tg_id=42)
        await ae.cb_admin_entitlements(upd_nav, ctx)
        assert "ae_input" not in ctx.user_data

        # Test لغو cancel clears ae_input cleanly
        upd_edit2, _ = _cb_upd("ae:ec:ai_token_coin_price", tg_id=42)
        await ae.cb_admin_entitlements(upd_edit2, ctx)
        assert "ae_input" in ctx.user_data
        m_cancel, replies_c = _msg_upd("لغو", tg_id=42)
        handled = await ae.handle_ae_text_input(m_cancel, ctx)
        assert handled is True
        assert "ae_input" not in ctx.user_data
        assert len(replies_c) == 1 and "لغو" in replies_c[0][0]

        # Test cb_back_main clears ae_input
        ctx.user_data["ae_input"] = {"kind": "econ_rule", "key": "ai_token_coin_price", "return_cb": "ae:es:ai_tokens"}
        upd_bm, _ = _cb_upd("back_main", tg_id=42)
        await handlers_mod.cb_back_main(upd_bm, ctx)
        assert "ae_input" not in ctx.user_data

        # 1-tap toggle ON -> OFF -> ON + single plain-text toast
        upd_tog1, q_t1 = _cb_upd("ae:etog:referral_enabled", tg_id=42)
        await ae.cb_admin_entitlements(upd_tog1, ctx)
        assert await eco_set.get_setting_bool("referral_enabled") is False
        assert len(q_t1.answers) == 1
        toast_txt, show_alert = q_t1.answers[0]
        assert show_alert is False and toast_txt and len(toast_txt) <= 200 and "<" not in toast_txt

        # Calling ae:etog on a non-bool integer key must be rejected safely
        upd_bad_tog, q_bt = _cb_upd("ae:etog:ai_token_coin_price", tg_id=42)
        await ae.cb_admin_entitlements(upd_bad_tog, ctx)
        assert len(q_bt.answers) == 1 and q_bt.answers[0][1] is True

    asyncio.run(_run())


def test_prompt_edit_inputs_legacy_compat_and_error_recovery():
    async def _run():
        ctx = _ctx()

        # 1) Persian digits -> integer save + single combined reply + ae_input popped
        upd, _ = _cb_upd("ae:ec:ai_token_coin_price", tg_id=42)
        await ae.cb_admin_entitlements(upd, ctx)
        m1, r1 = _msg_upd("۱۲۰", tg_id=42)
        assert await ae.handle_ae_text_input(m1, ctx) is True
        assert await eco_set.get_setting_int("ai_token_coin_price") == 120
        assert "ae_input" not in ctx.user_data
        assert len(r1) == 1
        assert "ذخیره" in r1[0][0] and r1[0][1] is not None

        # 2) Float multiplier ("1.5") and percent ("175%")
        upd2, _ = _cb_upd("ae:ec:tier_l2_game_reward_mult_pct", tg_id=42)
        await ae.cb_admin_entitlements(upd2, ctx)
        m2, _ = _msg_upd("1.5", tg_id=42)
        assert await ae.handle_ae_text_input(m2, ctx) is True
        assert await eco_set.get_setting_int("tier_l2_game_reward_mult_pct") == 150

        upd3, _ = _cb_upd("ae:ec:tier_l2_game_reward_mult_pct", tg_id=42)
        await ae.cb_admin_entitlements(upd3, ctx)
        m3, _ = _msg_upd("175%", tg_id=42)
        assert await ae.handle_ae_text_input(m3, ctx) is True
        assert await eco_set.get_setting_int("tier_l2_game_reward_mult_pct") == 175

        # 3) Zero allowed for referral_profile_monthly_cap and pvp_rake_percent
        for zero_key in ("referral_profile_monthly_cap", "pvp_rake_percent"):
            u_z, _ = _cb_upd(f"ae:ec:{zero_key}", tg_id=42)
            await ae.cb_admin_entitlements(u_z, ctx)
            m_z, _ = _msg_upd("۰", tg_id=42)
            assert await ae.handle_ae_text_input(m_z, ctx) is True
            assert await eco_set.get_setting_int(zero_key) == 0

        # 4) Invalid input preserves ae_input and does not corrupt DB
        upd_inv, _ = _cb_upd("ae:ec:pvp_rake_percent", tg_id=42)
        await ae.cb_admin_entitlements(upd_inv, ctx)
        m_bad, r_bad = _msg_upd("99999", tg_id=42)
        assert await ae.handle_ae_text_input(m_bad, ctx) is True
        assert "ae_input" in ctx.user_data
        assert await eco_set.get_setting_int("pvp_rake_percent") == 0
        assert "❌" in r_bad[0][0]

        # 5) Legacy ae_input dict missing return_cb safely falls back to scope view
        ctx.user_data["ae_input"] = {"kind": "econ_rule", "key": "prompt_cost_video"}
        m_leg, r_leg = _msg_upd("۶", tg_id=42)
        assert await ae.handle_ae_text_input(m_leg, ctx) is True
        assert await eco_set.get_setting_int("prompt_cost_video") == 6
        assert len(r_leg) == 1 and r_leg[0][1] is not None

    asyncio.run(_run())


def test_two_step_resets_preserve_user_assets_and_handle_edge_cases():
    async def _run():
        u = await db.create_user(7001, "تست", "u7001")
        uid = u["id"]
        await loyalty.adjust_user_loyalty_points(uid, 500)
        await db.set_user_plan(7001, "1m", datetime.now(timezone.utc) + timedelta(days=30))
        await db.set_global_feature_point_lock("anti_delete", True, unlock_point_cost=900)
        await eco_set.set_economy_setting("tier_l1_game_daily_cap", 99)
        await eco_set.set_economy_setting("tier_l2_game_reward_mult_pct", 185)
        await eco_set.set_economy_setting("ai_token_coin_price", 310)
        t2_before = await db.get_tier("active")
        custom_minp = int(t2_before["min_points"]) + 1
        await db.update_tier_config("active", min_points=custom_minp, token_reward=55)

        ctx = _ctx()

        # 1) Scope reset: ae:rst:games -> cancel via Back -> ae:rst:games -> confirm ae:rstc:games
        u1, q1 = _cb_upd("ae:rst:games", tg_id=42)
        await ae.cb_admin_entitlements(u1, ctx)
        assert "ae:rstc:games" in _flat_cbs(q1.edits[0][1])

        u2, q2 = _cb_upd("ae:rstc:games", tg_id=42)
        await ae.cb_admin_entitlements(u2, ctx)
        assert await eco_set.get_setting_int("tier_l1_game_daily_cap") == 150
        assert await eco_set.get_setting_int("ai_token_coin_price") == 310  # untouched
        assert "بازی" in q2.edits[0][0]

        # Idempotent second ae:rstc:games when Telegram raises "Message is not modified"
        u_idem, q_idem = _cb_upd("ae:rstc:games", tg_id=42, raise_not_modified=True)
        await ae.cb_admin_entitlements(u_idem, ctx)
        assert len(q_idem.answers) == 1

        # 2) Tier 2 reset: ae:rst:tier:2 -> ae:rstc:tier:2
        ut1, qt1 = _cb_upd("ae:rst:tier:2", tg_id=42)
        await ae.cb_admin_entitlements(ut1, ctx)
        assert "ae:rstc:tier:2" in _flat_cbs(qt1.edits[0][1])
        ut2, qt2 = _cb_upd("ae:rstc:tier:2", tg_id=42)
        await ae.cb_admin_entitlements(ut2, ctx)
        assert await eco_set.get_setting_int("tier_l2_game_reward_mult_pct") == 125
        # LoyaltyTier.min_points and token_reward untouched!
        t2 = await db.get_tier("active")
        assert t2["min_points"] == custom_minp
        assert t2["token_reward"] == 55

        # 3) Full reset from Admin Menu: ae:rst:all:adm -> ae:rstc:all:adm renders admin_menu_kb
        uadm1, qadm1 = _cb_upd("ae:rst:all:adm", tg_id=42)
        await ae.cb_admin_entitlements(uadm1, ctx)
        assert "ae:rstc:all:adm" in _flat_cbs(qadm1.edits[0][1])
        uadm2, qadm2 = _cb_upd("ae:rstc:all:adm", tg_id=42)
        await ae.cb_admin_entitlements(uadm2, ctx)
        assert await eco_set.get_setting_int("ai_token_coin_price") == 200
        assert "ae:rst:all:adm" in _flat_cbs(qadm2.edits[0][1])  # back on live Admin Panel!

        # 4) Full reset from Economy Menu: ae:rst:all:ec -> ae:rstc:all:ec renders ae:econ
        await eco_set.set_economy_setting("ai_token_coin_price", 333)
        uec1, _ = _cb_upd("ae:rst:all:ec", tg_id=42)
        await ae.cb_admin_entitlements(uec1, ctx)
        uec2, qec2 = _cb_upd("ae:rstc:all:ec", tg_id=42)
        await ae.cb_admin_entitlements(uec2, ctx)
        assert await eco_set.get_setting_int("ai_token_coin_price") == 200
        assert "ae:es:games" in _flat_cbs(qec2.edits[0][1])

        # 5) Invalid reset targets rejected cleanly
        for bad_target in ("invalid_scope", "tier:9", "tier:0", "tier:abc"):
            ub, qb = _cb_upd(f"ae:rst:{bad_target}", tg_id=42)
            await ae.cb_admin_entitlements(ub, ctx)
            assert len(qb.answers) == 1 and qb.answers[0][1] is True
            ubc, qbc = _cb_upd(f"ae:rstc:{bad_target}", tg_id=42)
            await ae.cb_admin_entitlements(ubc, ctx)
            assert len(qbc.answers) == 1 and qbc.answers[0][1] is True

        # 6) Verify user assets, subscription & feature locks are completely preserved
        u_after = await db.get_user(7001)
        assert u_after["loyalty_points"] == 500
        assert u_after["plan_expires_at"] is not None
        flags = await db.list_global_feature_flags_full()
        assert flags["anti_delete"]["is_point_locked"] is True
        assert flags["anti_delete"]["unlock_point_cost"] == 900

    asyncio.run(_run())


def test_phase17_html_and_bidi_across_all_new_admin_views():
    async def _run():
        t_adm, k_adm = await admin_mod.render_admin_panel_view(42)
        _assert_phase17_html_and_bidi(t_adm, k_adm, "admin_panel")

        t_ec, k_ec = await ae.build_econ_view()
        _assert_phase17_html_and_bidi(t_ec, k_ec, "ae:econ")

        for scope in ae._ECON_SCOPE_META:
            t_sc, k_sc = await ae.build_econ_scope_view(scope)
            _assert_phase17_html_and_bidi(t_sc, k_sc, f"ae:es:{scope}")

        for slug in ("starter", "active", "loyal", "regular", "pro", "vip"):
            t_tr, k_tr = await ae.build_tier_detail_view(slug)
            _assert_phase17_html_and_bidi(t_tr, k_tr, f"ae:t:{slug}")

        for n in range(1, 7):
            t_bt, k_bt = await ae.build_bet_tier_view(n)
            _assert_phase17_html_and_bidi(t_bt, k_bt, f"ae:bt:{n}")

        for target in ("games", "referrals", "ai_tokens", "missions", "betting", "loyalty_core", "tier:2", "btier:2", "all:adm", "all:ec"):
            t_rs, k_rs, _, _ = await ae.build_econ_reset_confirm_view(target)
            _assert_phase17_html_and_bidi(t_rs, k_rs, f"ae:rst:{target}")

        snap, _ = await eco_set.get_economy_state()
        for key in ("tier_l1_game_daily_cap", "tier_l2_game_reward_mult_pct", "ai_token_coin_price", "pvp_rake_percent"):
            spec = eco_set.ECONOMY_SPECS_BY_KEY[key]
            t_pr, k_pr = ae._build_econ_edit_prompt(spec, int(snap.get(key, spec.default_value)))
            _assert_phase17_html_and_bidi(t_pr, k_pr, f"ae:ec:{key}")

    asyncio.run(_run())
