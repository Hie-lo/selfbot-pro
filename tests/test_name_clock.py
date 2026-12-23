"""
Phase 7 Verification Tests (`name_clock` + Dual-Mode Panel Foundation `bot/inline_panel_kit.py`):
  1) Registry, Tier 2+ default entitlement, default-OFF FeatureToggle, & idempotent migration_v7_name_clock
  2) Pure font engine (8 styles), Tehran TZ fallback, UTF-16 clamping (<= 64 code units, no broken surrogates, no first_name touch)
  3) NameClockPlugin safety: silent Tier-1 block, original_last_name backup, crash recovery, dedup, offline/idle auto-restore,
     online/outgoing wakeup, font debounce (5 clicks -> 1 write), FloodWait circuit breaker, live revocation, inline fallback, unload()
  4) Dual-Mode PV + Inline panel, strict owner lock on `query.message is None`, stale revocation isolation, `.راهنما` bridge, <=64B callbacks
"""

import asyncio
import os
import re
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.TemporaryDirectory()
_DB_FILE = os.path.join(_TMP.name, "test_name_clock.db")

os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_FILE.replace(os.sep, '/')}"

from telethon import events, functions, types  # noqa: E402
from telethon.errors import ChatSendInlineForbiddenError, FloodWaitError  # noqa: E402

import bot.help_panel as help_panel  # noqa: E402
import bot.keyboards as keyboards_mod  # noqa: E402
import bot.name_clock_panel as nc_panel  # noqa: E402
from core import entitlements, loyalty, plugin_manager, runtime  # noqa: E402
from core.name_clock_fonts import (  # noqa: E402
    FONT_STYLES,
    build_clock_last_name,
    format_clock_time,
    format_live_name_preview,
    resolve_font_selector,
    utf16_len,
)
from core.security import calc_plan_expiry  # noqa: E402
from database import db  # noqa: E402
import core.name_clock_fonts as nc_fonts_mod  # noqa: E402
from plugins.name_clock import NameClockPlugin  # noqa: E402


async def _reset_fresh_db() -> None:
    await db.close_db()
    if os.path.exists(_DB_FILE):
        os.remove(_DB_FILE)
    entitlements.invalidate_all()
    await db.init_db()


class _FakeTelethonClient:
    def __init__(self, self_id: int = 8801, first_name: str = "علی", last_name: str = "رضایی"):
        self.self_id = self_id
        self.first_name = first_name
        self.last_name = last_name
        self.handlers: list[tuple] = []
        self.profile_calls: list[dict] = []
        self.inline_queries: list = []
        self.sent: list = []
        self.raise_flood: int | None = None
        self.raise_inline_forbidden = False
        self.connected = True

    def is_connected(self) -> bool:
        return self.connected

    def add_event_handler(self, fn, ev):
        self.handlers.append((fn, ev))

    def remove_event_handler(self, fn, ev):
        self.handlers = [(f, e) for f, e in self.handlers if f is not fn]

    async def get_me(self):
        return SimpleNamespace(id=self.self_id, first_name=self.first_name, last_name=self.last_name)

    async def get_input_entity(self, ref):
        return f"input:{ref}"

    async def inline_query(self, peer, query, entity=None):
        self.inline_queries.append((peer, query, entity))
        client_ref = self

        async def _click(chat_id, reply_to=None):
            if client_ref.raise_inline_forbidden:
                raise ChatSendInlineForbiddenError(request=None)
            client_ref.sent.append(("inline_click", chat_id, reply_to))

        return [SimpleNamespace(click=_click)]

    async def __call__(self, req):
        if isinstance(req, functions.account.UpdateProfileRequest):
            if self.raise_flood is not None:
                err = FloodWaitError(request=req, capture=self.raise_flood)
                err.seconds = self.raise_flood
                raise err
            assert req.first_name is None, f"first_name MUST NEVER be modified, got {req.first_name!r}"
            self.profile_calls.append({"first_name": req.first_name, "last_name": req.last_name})
            if req.last_name is not None:
                self.last_name = req.last_name
            return True
        return True


class _FakeCmdEvent:
    def __init__(self, raw_text: str, chat_id: int = 555):
        self.out = True
        self.chat_id = chat_id
        self.raw_text = raw_text
        self.reply_to_msg_id = None
        self.pattern_match = re.match(r"^\.ساعت(?:\s+(.+))?$", raw_text)
        self.edits: list[str] = []
        self.deleted = False

    async def edit(self, text, **_kw):
        self.edits.append(text)

    async def delete(self):
        self.deleted = True


class _FakeQuery:
    def __init__(self, data: str, tg_id: int, *, first_name: str = "کاربر", inline_mode: bool = False):
        self.data = data
        self.from_user = SimpleNamespace(id=tg_id, first_name=first_name, username="u")
        self.message = None if inline_mode else SimpleNamespace(chat_id=tg_id, message_id=701)
        self.answers: list[tuple[str | None, bool]] = []
        self.edits: list[tuple[str, object, str | None]] = []

    async def answer(self, text=None, show_alert=False):
        self.answers.append((text, bool(show_alert)))

    async def edit_message_text(self, text, reply_markup=None, parse_mode=None, **_kw):
        self.edits.append((text, reply_markup, parse_mode))


class _FakeInlineQuery:
    def __init__(self, tg_id: int, query_text: str, first_name: str = "کاربر"):
        self.from_user = SimpleNamespace(id=tg_id, first_name=first_name, username="u")
        self.query = query_text
        self.answered: list[tuple[list, int, bool]] = []

    async def answer(self, results, cache_time=0, is_personal=False):
        self.answered.append((list(results), int(cache_time), bool(is_personal)))


def _cb_upd(q):
    if isinstance(q, _FakeInlineQuery):
        return SimpleNamespace(
            effective_user=q.from_user,
            effective_chat=None,
            inline_query=q,
            callback_query=None,
            message=None,
        )
    return SimpleNamespace(
        effective_user=q.from_user,
        effective_chat=None if q.message is None else SimpleNamespace(id=q.from_user.id, type="private"),
        callback_query=q,
        message=None,
    )


def _ctx():
    return SimpleNamespace(bot=SimpleNamespace(username="HelperBot"), user_data={})


def _validate_kb(markup, max_bytes_out: list[int]) -> None:
    for row in markup.inline_keyboard:
        for btn in row:
            if btn.callback_data is not None:
                b = len(btn.callback_data.encode("utf-8"))
                max_bytes_out[0] = max(max_bytes_out[0], b)
                assert b <= 64, f"callback_data > 64 bytes: {btn.callback_data!r}"
            assert btn.to_dict().get("style") in (None, "primary", "success", "danger")


# ═══════════════════════════════════════════════════
# 1. Registry, Default-OFF & Pre-7 SQLite Migration
# ═══════════════════════════════════════════════════


async def test_registry_and_pre7_migration():
    await _reset_fresh_db()
    tiers = await db.list_tiers()
    assert tiers[0]["slug"] == "starter" and tiers[0]["features"].get("name_clock") is False
    for t in tiers[1:]:
        assert t["features"].get("name_clock") is True
    flags = await db.list_global_feature_flags_full()
    assert flags["name_clock"]["enabled"] is True and flags["name_clock"]["is_point_locked"] is False

    u = await db.create_user(71001, "ClockUser", "cu")
    assert await db.is_feature_enabled(u["id"], "name_clock") is False
    assert await entitlements.is_feature_allowed(u["id"], "name_clock") is False
    await loyalty.set_user_tier_manual(u["id"], "active")
    assert await entitlements.is_feature_allowed(u["id"], "name_clock") is True
    assert await db.is_feature_enabled(u["id"], "name_clock") is False  # Still default OFF!

    # Simulate pre-Phase-7 SQLite database (migration_v6a_applied="1", NO name_clock in tiers/flags)
    await db.close_db()
    if os.path.exists(_DB_FILE):
        os.remove(_DB_FILE)
    con = sqlite3.connect(_DB_FILE)
    con.executescript(
        """
        CREATE TABLE loyalty_tiers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            slug VARCHAR(32) NOT NULL UNIQUE,
            title_fa VARCHAR(64) NOT NULL,
            sort_order INTEGER NOT NULL UNIQUE,
            min_points INTEGER DEFAULT 0,
            price_toman INTEGER DEFAULT 0,
            token_reward INTEGER DEFAULT 0,
            requires_admin_approval BOOLEAN DEFAULT 1,
            features_json TEXT DEFAULT '{}'
        );
        CREATE TABLE global_feature_flags (
            feature_key VARCHAR(32) PRIMARY KEY,
            enabled BOOLEAN DEFAULT 1,
            is_point_locked BOOLEAN DEFAULT 0,
            unlock_point_cost INTEGER DEFAULT 0
        );
        CREATE TABLE system_settings (
            key VARCHAR(64) PRIMARY KEY,
            value TEXT DEFAULT ''
        );
        INSERT INTO loyalty_tiers (slug, title_fa, sort_order, min_points, features_json) VALUES
            ('starter', 'ساده', 1, 0, '{"dice": true, "translate": true}'),
            ('active', 'فعال', 2, 100, '{"dice": true, "save_from_link": true}'),
            ('loyal', 'وفادار', 3, 180, '{"anti_delete": true}');
        INSERT INTO system_settings (key, value) VALUES
            ('migrated_legacy_ai_flags_v1', '1'),
            ('migration_v6a_applied', '1');
        """
    )
    con.commit()
    con.close()

    await db.init_db()
    tiers_m = await db.list_tiers()
    assert tiers_m[0]["features"].get("name_clock") is False
    assert tiers_m[1]["features"].get("name_clock") is True
    assert tiers_m[2]["features"].get("name_clock") is True
    assert (await db.list_global_feature_flags_full())["name_clock"]["enabled"] is True

    # Idempotency check: admin disables name_clock on 'active', 2nd init_db() preserves override
    await db.set_tier_feature("active", "name_clock", False)
    await db.init_db()
    assert (await db.get_tier("active"))["features"].get("name_clock") is False
    print("  ✓ test_registry_and_pre7_migration")


# ═══════════════════════════════════════════════════
# 2. Pure Font Engine, Tehran TZ Fallback & UTF-16
# ═══════════════════════════════════════════════════


def test_fonts_and_utf16_clamping():
    assert len(FONT_STYLES) == 8
    fixed_utc = datetime(2026, 6, 15, 11, 5, tzinfo=timezone.utc)  # Tehran = +03:30 -> 14:35

    samples = [format_clock_time(f.font_id, now_dt=fixed_utc) for f in FONT_STYLES]
    assert len(set(samples)) == 8
    assert samples[0] == "14:35"
    assert samples[1] == "۱۴:۳۵"
    assert samples[-1].startswith("【") and samples[-1].endswith("】")

    # Fallback without ZoneInfo still computes +03:30 identically
    orig_zi = nc_fonts_mod.ZoneInfo
    nc_fonts_mod.ZoneInfo = None
    try:
        assert format_clock_time("persian", now_dt=fixed_utc) == "۱۴:۳۵"
    finally:
        nc_fonts_mod.ZoneInfo = orig_zi

    assert resolve_font_selector("۲") == "persian"
    assert resolve_font_selector("8") == "bracket"
    assert resolve_font_selector("bold") == "bold"
    assert resolve_font_selector("99") is None

    # Empty last_name -> styled_time only
    assert build_clock_last_name("", "𝟏𝟒:𝟑𝟓") == "𝟏𝟒:𝟑𝟓"

    # Non-BMP surrogate-pair stress test (emoji + mathematical bold digits strictly <= 64 UTF-16 code units!)
    long_last = "🔥" * 40 + " خانوادگی"
    clamped = build_clock_last_name(long_last, "【𝟏𝟒:𝟑𝟓】", max_utf16=64)
    assert utf16_len(clamped) <= 64
    clamped.encode("utf-16-le").decode("utf-16-le")  # Zero broken surrogates!
    assert clamped.endswith("【𝟏𝟒:𝟑𝟓】")

    prev = format_live_name_preview("علی", "رضایی", "persian", now_dt=fixed_utc)
    assert prev == "علی رضایی ۱۴:۳۵"
    print("  ✓ test_fonts_and_utf16_clamping")


# ═══════════════════════════════════════════════════
# 3. Core Plugin Safety, Offline/Debounce/FloodWait
# ═══════════════════════════════════════════════════


async def test_plugin_safety_debounce_offline_and_flood():
    await _reset_fresh_db()
    runtime.bot_username = "HelperBot"
    usr = await db.create_user(72001, "Ali", "ali")
    uid = usr["id"]
    await db.set_user_plan(72001, "premium", calc_plan_expiry(30, None))

    # 1) Disallowed on starter -> emits lock:name_clock warning (debounced within 5s) and ZERO profile writes!
    sb = _FakeTelethonClient(self_id=72001, first_name="Ali", last_name="Rezaei")
    plug = NameClockPlugin(sb, uid)
    plug.JITTER_ENABLED = False
    plug.FONT_DEBOUNCE_SECONDS = 0.25
    plug.MIN_WRITE_INTERVAL_SECONDS = 0.0  # controlled explicitly in tests
    mono_t = [1000.0]
    plug._wall_dt_fn = lambda: datetime(2026, 6, 15, 11, 5, tzinfo=timezone.utc)
    plug._mono_fn = lambda: mono_t[0]
    await plug.start()
    try:
        cmd_fn = next(fn for fn, ev in sb.handlers if isinstance(ev, events.NewMessage) and ev.pattern)
        for txt in (".ساعت", ".ساعت روشن", ".ساعت فونت 2"):
            ev = _FakeCmdEvent(txt)
            await cmd_fn(ev)
            assert sb.profile_calls == []
        assert len(sb.inline_queries) == 1 and sb.inline_queries[0][1] == "lock:name_clock"
        sb.inline_queries.clear()

        # 2) Promote to Tier 2 ('active'), enable via .ساعت روشن -> backs up 'Rezaei' ONCE & writes clock
        await loyalty.set_user_tier_manual(uid, "active")

        ev_on = _FakeCmdEvent(".ساعت روشن")
        await cmd_fn(ev_on)
        assert "روشن شد" in ev_on.edits[-1]
        assert len(sb.profile_calls) == 1, f"calls={sb.profile_calls}"
        assert sb.last_name == "Rezaei 𝟏𝟒:𝟑𝟓"
        entry = await db.get_feature_entry(uid, "name_clock")
        assert entry["is_enabled"] is True
        assert entry["config_json"]["original_last_name"] == "Rezaei"
        assert entry["config_json"]["original_saved"] is True
        assert entry["config_json"]["clock_on_profile"] is True

        # Dedup within same minute -> 0 new UpdateProfileRequest calls!
        await plug.sync_tick()
        assert len(sb.profile_calls) == 1

        # Crash/restart recovery check: new plugin instance does NOT overwrite original_last_name with "Rezaei 𝟏𝟒:𝟑𝟓"!
        await plug.stop()
        # Even though stop restored Rezaei, simulate dirty DB state as if power loss happened while clock_on_profile=True
        await db.update_feature_config(uid, "name_clock", {"original_last_name": "Rezaei", "original_saved": True, "clock_on_profile": True}, is_enabled=False)
        recovered = await NameClockPlugin.recover_stale_clock_if_needed(uid, sb)
        assert recovered is True and sb.last_name == "Rezaei"

        # Restart enabled cleanly
        sb.profile_calls.clear()
        await db.update_feature_config(uid, "name_clock", {"original_last_name": "Rezaei", "original_saved": True, "clock_on_profile": True}, is_enabled=True)
        plug2 = NameClockPlugin(sb, uid)
        plug2.JITTER_ENABLED = False
        plug2.FONT_DEBOUNCE_SECONDS = 0.25
        plug2.MIN_WRITE_INTERVAL_SECONDS = 0.0
        plug2._wall_dt_fn = lambda: datetime(2026, 6, 15, 11, 6, tzinfo=timezone.utc)
        plug2._mono_fn = lambda: mono_t[0]
        await plug2.start()
        await asyncio.sleep(0.02)
        assert (await db.get_feature_entry(uid, "name_clock"))["config_json"]["original_last_name"] == "Rezaei"
        assert sb.last_name == "Rezaei 𝟏𝟒:𝟑𝟔"

        # 3) Offline transition -> restores original_last_name ONCE, keeps original_saved=True, 0 calls while offline
        raw_fn = next(fn for fn, ev in sb.handlers if isinstance(ev, events.Raw))
        out_fn = next(fn for fn, ev in sb.handlers if isinstance(ev, events.NewMessage) and not ev.pattern)

        mono_t[0] += 400.0  # exceed IDLE_TIMEOUT_SECONDS (300s)
        calls_before_sync = len(sb.profile_calls)
        await raw_fn(types.UpdateUserStatus(user_id=72001, status=types.UserStatusOffline(was_online=datetime.now(timezone.utc))))
        await plug2.sync_tick()
        assert len(sb.profile_calls) == calls_before_sync + 1 and sb.last_name == "Rezaei"
        cfg_off = (await db.get_feature_entry(uid, "name_clock"))["config_json"]
        assert cfg_off["clock_on_profile"] is False and cfg_off["original_saved"] is True

        # Subsequent ticks while offline -> ZERO profile calls
        await plug2.sync_tick()
        assert len(sb.profile_calls) == calls_before_sync + 1

        # Returning online via outgoing message -> wakes ticker and resumes clock cleanly!
        await out_fn(SimpleNamespace(out=True))
        await asyncio.sleep(0.06)
        assert len(sb.profile_calls) == calls_before_sync + 2 and sb.last_name == "Rezaei 𝟏𝟒:𝟑𝟔"

        # 4) Rapid font browsing -> debounced into SINGLE UpdateProfileRequest!
        calls_before_debounce = len(sb.profile_calls)
        for fid in ("normal", "persian", "mono", "double", "circled"):
            await db.update_feature_config(uid, "name_clock", {"font": fid})
            await plug2.on_font_changed()
        await asyncio.sleep(0.35)
        assert len(sb.profile_calls) == calls_before_debounce + 1, (
            f"expected +1, got {len(sb.profile_calls) - calls_before_debounce}: "
            f"{sb.profile_calls[calls_before_debounce:]}"
        )
        assert sb.last_name == "Rezaei ①④:③⑥"

        # 5) .ساعت opens inline panel, and falls back to text on ChatSendInlineForbiddenError
        cmd2 = next(fn for fn, ev in sb.handlers if isinstance(ev, events.NewMessage) and ev.pattern)
        ev_panel = _FakeCmdEvent(".ساعت")
        await cmd2(ev_panel)
        assert len(sb.inline_queries) == 1 and ev_panel.deleted is True

        sb.raise_inline_forbidden = True
        ev_fb = _FakeCmdEvent(".ساعت")
        await cmd2(ev_fb)
        assert "پنل دکمه‌ای باز نشد" in ev_fb.edits[-1] and "۱-۸" in ev_fb.edits[-1]
        sb.raise_inline_forbidden = False

        # 6) FloodWait backoff + circuit breaker (severe FloodWaitError(600) auto-disables in DB!)
        sb.raise_flood = 600
        plug2._wall_dt_fn = lambda: datetime(2026, 6, 15, 11, 7, tzinfo=timezone.utc)
        await plug2.sync_tick()
        assert (await db.is_feature_enabled(uid, "name_clock")) is False
        sb.raise_flood = None
        mono_t[0] += 700.0  # pass cooldown before verifying explicit .ساعت خاموش & revocation restore

        # 7) Explicit .ساعت خاموش & entitlement revocation restore original_last_name & clear original_saved
        await db.update_feature_config(uid, "name_clock", {"original_last_name": "Rezaei", "original_saved": True, "clock_on_profile": True}, is_enabled=True)
        plug2._wall_dt_fn = lambda: datetime(2026, 6, 15, 11, 8, tzinfo=timezone.utc)
        await plug2.sync_tick()
        assert "①④:③⑧" in sb.last_name
        ev_off = _FakeCmdEvent(".ساعت خاموش")
        await cmd2(ev_off)
        assert "خاموش شد" in ev_off.edits[-1] and sb.last_name == "Rezaei"
        cfg_off2 = (await db.get_feature_entry(uid, "name_clock"))["config_json"]
        assert cfg_off2["clock_on_profile"] is False and cfg_off2["original_saved"] is False

        await db.update_feature_config(uid, "name_clock", {"original_last_name": "Rezaei", "original_saved": True, "clock_on_profile": True}, is_enabled=True)
        await db.set_user_feature_override(uid, "name_clock", "deny")
        await plug2.sync_tick()
        assert sb.last_name == "Rezaei"
        cfg_rev = (await db.get_feature_entry(uid, "name_clock"))["config_json"]
        assert cfg_rev["clock_on_profile"] is False and cfg_rev["original_saved"] is False
        await plug2.stop()
    finally:
        await plug.stop()
        await plugin_manager.unload_all()
    print("  ✓ test_plugin_safety_debounce_offline_and_flood")


# ═══════════════════════════════════════════════════
# 4. Dual-Mode Panel, Owner Lock & .راهنما Bridge
# ═══════════════════════════════════════════════════


async def test_dual_mode_panel_owner_lock_and_help_bridge():
    await _reset_fresh_db()
    u_t1 = await db.create_user(73001, "StarterU", "st")
    u_t2 = await db.create_user(73002, "ActiveU", "act")
    stranger = await db.create_user(73003, "Stranger", "str")
    await loyalty.set_user_tier_manual(u_t2["id"], "active")
    await db.set_user_plan(73002, "premium", calc_plan_expiry(30, None))
    max_nc_bytes = [0]

    # 1) Hidden from Tier 1 across features_kb, .راهنما, and inline_name_clock
    eff_t1 = await entitlements.get_effective_features(u_t1["id"])
    assert "name_clock" not in eff_t1
    assert "name_clock" not in str(keyboards_mod.features_kb({}, allowed_features=eff_t1, db_user_id=u_t1["id"]))
    assert "clock" not in str(help_panel.help_markup("main", 73001, allowed_features=eff_t1, db_user_id=u_t1["id"]))

    iq_denied = _FakeInlineQuery(73001, "ساعت")
    await nc_panel.inline_name_clock(_cb_upd(iq_denied), _ctx())
    assert iq_denied.answered[-1] == ([], 0, True)

    # 2) Visible for Tier 2 across features_kb, inline_name_clock, & .راهنما bridge
    eff_t2 = await entitlements.get_effective_features(u_t2["id"])
    fkb_t2 = keyboards_mod.features_kb({}, allowed_features=eff_t2, db_user_id=u_t2["id"])
    assert f"nc:m:p:{u_t2['id']}" in str(fkb_t2)

    iq_ok = _FakeInlineQuery(73002, "clock", first_name="مهدی")
    await nc_panel.inline_name_clock(_cb_upd(iq_ok), _ctx())
    res_list, ct, pers = iq_ok.answered[-1]
    assert len(res_list) == 1 and ct == 0 and pers is True
    _validate_kb(res_list[0].reply_markup, max_nc_bytes)

    # 3) STRICT OWNER LOCK on inline message (`query.message is None`)
    for attack_cb in (
        f"nc:t:i:{u_t2['id']}",
        f"nc:f:persian:i:{u_t2['id']}",
        f"nc:x:i:{u_t2['id']}",
    ):
        q_stranger = _FakeQuery(attack_cb, 73003, inline_mode=True)
        await nc_panel.cb_name_clock(_cb_upd(q_stranger), _ctx())
        assert q_stranger.answers[-1] == ("⛔ این پنل متعلق به شما نیست.", True)
        assert q_stranger.edits == []
    assert await db.is_feature_enabled(u_t2["id"], "name_clock") is False

    # 4) Owner clicks nc:t, nc:f:<font>, nc:m, nc:x on Inline (`query.message is None`) -> clean live preview + neutral selected style
    q_on = _FakeQuery(f"nc:t:i:{u_t2['id']}", 73002, first_name="مهدی", inline_mode=True)
    await nc_panel.cb_name_clock(_cb_upd(q_on), _ctx())
    assert await db.is_feature_enabled(u_t2["id"], "name_clock") is True
    assert "🟢 فعال" in q_on.edits[-1][0]

    q_font = _FakeQuery(f"nc:f:persian:i:{u_t2['id']}", 73002, first_name="مهدی", inline_mode=True)
    await nc_panel.cb_name_clock(_cb_upd(q_font), _ctx())
    f_txt, f_kb, _ = q_font.edits[-1]
    _validate_kb(f_kb, max_nc_bytes)
    assert "فارسی" in f_txt
    f_btns = {b.callback_data: b for row in f_kb.inline_keyboard for b in row}
    assert f_btns[f"nc:f:persian:i:{u_t2['id']}"].text.startswith("✅ ")
    assert f_btns[f"nc:f:persian:i:{u_t2['id']}"].to_dict().get("style") is None
    assert f_btns[f"nc:f:bold:i:{u_t2['id']}"].to_dict().get("style") == "primary"

    q_close = _FakeQuery(f"nc:x:i:{u_t2['id']}", 73002, inline_mode=True)
    await nc_panel.cb_name_clock(_cb_upd(q_close), _ctx())
    assert "ذخیره شد" in q_close.edits[-1][0] and q_close.edits[-1][1] is None

    # 5) .راهنما Bridge -> opens nc:m:hi:<uid> / nc:m:hp:<uid> with Back to hlp:clock:...
    hlp_inline_kb = help_panel.help_markup("clock", 73002, allowed_features=eff_t2, db_user_id=u_t2["id"])
    _validate_kb(hlp_inline_kb, max_nc_bytes)
    assert f"nc:m:hi:{u_t2['id']}" in str(hlp_inline_kb)

    q_bridge = _FakeQuery(f"nc:m:hi:{u_t2['id']}", 73002, first_name="مهدی", inline_mode=True)
    await nc_panel.cb_name_clock(_cb_upd(q_bridge), _ctx())
    assert f"hlp:clock:{73002}" in str(q_bridge.edits[-1][1])

    q_bridge_pv = _FakeQuery(f"nc:m:hp:{u_t2['id']}", 73002, first_name="مهدی", inline_mode=False)
    await nc_panel.cb_name_clock(_cb_upd(q_bridge_pv), _ctx())
    assert "hlp:clock:0" in str(q_bridge_pv.edits[-1][1])

    # 6) Mid-session entitlement revocation: PV shows features_kb; Inline NEVER leaks private menus
    await db.set_user_feature_override(u_t2["id"], "name_clock", "deny")
    q_rev_pv = _FakeQuery(f"nc:m:p:{u_t2['id']}", 73002, inline_mode=False)
    await nc_panel.cb_name_clock(_cb_upd(q_rev_pv), _ctx())
    assert q_rev_pv.answers[-1] == ("⛔ این بخش در دسترس نیست.", True)
    assert f"nc:m:p:{u_t2['id']}" not in str(q_rev_pv.edits[-1][1])

    q_rev_in = _FakeQuery(f"nc:f:bold:i:{u_t2['id']}", 73002, inline_mode=True)
    await nc_panel.cb_name_clock(_cb_upd(q_rev_in), _ctx())
    assert q_rev_in.answers[-1] == ("⛔ این بخش در دسترس نیست.", True)
    assert q_rev_in.edits[-1][1] is None and "features" not in q_rev_in.edits[-1][0]

    assert max_nc_bytes[0] <= 64
    print(f"  ✓ test_dual_mode_panel_owner_lock_and_help_bridge (max nc bytes: {max_nc_bytes[0]})")


# ═══════════════════════════════════════════════════
# 5. Live Load/Unload, Off-State Commands & Shutdown Semantics
# ═══════════════════════════════════════════════════


async def test_live_load_unload_panel_commands_and_shutdown_semantics():
    await _reset_fresh_db()
    from core import client_manager
    from plugins.panel import PanelPlugin

    u_t1 = await db.create_user(74001, "TierOne", "t1")
    u_t2 = await db.create_user(74002, "TierTwo", "t2")
    await loyalty.set_user_tier_manual(u_t2["id"], "active")
    await db.set_user_plan(74002, "premium", calc_plan_expiry(30, None))

    sb1 = _FakeTelethonClient(self_id=74001, first_name="Ali", last_name="One")
    sb2 = _FakeTelethonClient(self_id=74002, first_name="Reza", last_name="Karimi")
    client_manager.active_clients[u_t1["id"]] = sb1
    client_manager.active_clients[u_t2["id"]] = sb2

    p1 = PanelPlugin(sb1, u_t1["id"])
    p2 = PanelPlugin(sb2, u_t2["id"])
    try:
        await p1.start()
        await p2.start()

        # 1a) Connected Tier-2 user, name_clock OFF -> nc:t ON loads & starts live; nc:t OFF restores & unloads
        assert "name_clock" not in plugin_manager.get_active_plugins(u_t2["id"])
        q_on = _FakeQuery(f"nc:t:p:{u_t2['id']}", 74002, first_name="Reza", inline_mode=False)
        await nc_panel.cb_name_clock(_cb_upd(q_on), _ctx())
        live_plug = plugin_manager.get_active_plugins(u_t2["id"]).get("name_clock")
        assert live_plug is not None
        assert sb2.last_name != "Karimi" and sb2.last_name.startswith("Karimi ")
        cfg_on = (await db.get_feature_entry(u_t2["id"], "name_clock"))["config_json"]
        assert cfg_on["original_saved"] is True and cfg_on["original_last_name"] == "Karimi"
        assert cfg_on["clock_on_profile"] is True

        q_off = _FakeQuery(f"nc:t:i:{u_t2['id']}", 74002, first_name="Reza", inline_mode=True)
        await nc_panel.cb_name_clock(_cb_upd(q_off), _ctx())
        assert "name_clock" not in plugin_manager.get_active_plugins(u_t2["id"])
        assert sb2.last_name == "Karimi"
        ent_off = await db.get_feature_entry(u_t2["id"], "name_clock")
        assert ent_off["is_enabled"] is False
        assert ent_off["config_json"]["original_saved"] is False
        assert ent_off["config_json"]["clock_on_profile"] is False

        # 1b) Off-state .ساعت commands routed via PanelPlugin: Tier-1 silent no-op; Tier-2 full flow
        clk1 = next(
            fn for fn, ev in sb1.handlers
            if isinstance(ev, events.NewMessage) and callable(getattr(ev, "pattern", None))
            and ev.pattern(".ساعت")
        )
        for cmd in (".ساعت", ".ساعت روشن", ".ساعت خاموش", ".ساعت فونت 2"):
            ev1 = _FakeCmdEvent(cmd)
            await clk1(ev1)
            assert ev1.edits == [] and ev1.deleted is False
            assert await db.get_feature_entry(u_t1["id"], "name_clock") is None

        clk2 = next(
            fn for fn, ev in sb2.handlers
            if isinstance(ev, events.NewMessage) and callable(getattr(ev, "pattern", None))
            and ev.pattern(".ساعت")
        )
        ev_font = _FakeCmdEvent(".ساعت فونت 2")
        await clk2(ev_font)
        assert "فونت" in ev_font.edits[-1]
        assert (await db.get_feature_entry(u_t2["id"], "name_clock"))["config_json"]["font"] == "persian"
        assert "name_clock" not in plugin_manager.get_active_plugins(u_t2["id"])

        ev_on2 = _FakeCmdEvent(".ساعت روشن")
        await clk2(ev_on2)
        assert "روشن شد" in ev_on2.edits[-1]
        assert "name_clock" in plugin_manager.get_active_plugins(u_t2["id"])
        assert sb2.last_name.startswith("Karimi ")

        ev_off2 = _FakeCmdEvent(".ساعت خاموش")
        for fn, ev in list(sb2.handlers):
            if isinstance(ev, events.NewMessage) and callable(getattr(ev, "pattern", None)) and ev.pattern(ev_off2.raw_text):
                await fn(ev_off2)
        assert "خاموش شد" in ev_off2.edits[-1]
        assert "name_clock" not in plugin_manager.get_active_plugins(u_t2["id"])
        assert sb2.last_name == "Karimi"
        ent_cmd_off = await db.get_feature_entry(u_t2["id"], "name_clock")
        assert ent_cmd_off["is_enabled"] is False and ent_cmd_off["config_json"]["original_saved"] is False

        # Offline-restored + plugin unloaded -> explicit disable still clears original_saved=False
        await db.update_feature_config(
            u_t2["id"],
            "name_clock",
            {"original_last_name": "Karimi", "original_saved": True, "clock_on_profile": False},
            is_enabled=False,
        )
        await clk2(_FakeCmdEvent(".ساعت خاموش"))
        assert (await db.get_feature_entry(u_t2["id"], "name_clock"))["config_json"]["original_saved"] is False

        # 2) Server shutdown (`unload_all_for_user`) while enabled keeps `original_saved=True` for recovery
        await nc_panel.cb_name_clock(_cb_upd(_FakeQuery(f"nc:t:p:{u_t2['id']}", 74002)), _ctx())
        assert "name_clock" in plugin_manager.get_active_plugins(u_t2["id"])
        assert sb2.last_name.startswith("Karimi ")

        await plugin_manager.unload_all_for_user(u_t2["id"])
        assert sb2.last_name == "Karimi"
        ent_shut = await db.get_feature_entry(u_t2["id"], "name_clock")
        assert ent_shut["is_enabled"] is True
        assert ent_shut["config_json"]["original_saved"] is True
        assert ent_shut["config_json"]["clock_on_profile"] is False
    finally:
        await p1.stop()
        await p2.stop()
        await plugin_manager.unload_all()
        client_manager.active_clients.pop(u_t1["id"], None)
        client_manager.active_clients.pop(u_t2["id"], None)
    print("  ✓ test_live_load_unload_panel_commands_and_shutdown_semantics")


async def _main():
    try:
        await test_registry_and_pre7_migration()
        test_fonts_and_utf16_clamping()
        await test_plugin_safety_debounce_offline_and_flood()
        await test_dual_mode_panel_owner_lock_and_help_bridge()
        await test_live_load_unload_panel_commands_and_shutdown_semantics()
        print("ALL PHASE 7 NAME CLOCK TESTS PASSED")
    finally:
        await db.close_db()
        try:
            _TMP.cleanup()
        except Exception:
            pass


if __name__ == "__main__":
    asyncio.run(_main())
