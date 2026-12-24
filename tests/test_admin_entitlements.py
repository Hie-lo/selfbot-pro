"""
Phase 2 unit & integration tests (bot/admin_entitlements.py + wiring):
  • Strict admin authorization guard on callbacks & text input
  • Every inline button callback_data <= 64 UTF-8 bytes & valid style
  • Real PTB dispatcher routing + stale ae_input clearing (/start, /cmd, non-ae callbacks, ae:cancel)
  • Global kill-switch, tier config (Persian digits, monotonic min_points, overflow, approval toggle), economy rules
  • Per-user tri-state cycle & badges (global_disabled, allow, deny, inherit ON/OFF), admin notice, exact Back button
  • Manual tier promote (DM) vs demote (no DM), signed points/tokens deltas
  • Pending upgrade approve/reject in list (:l:<page> with page clamp) & push alert (:n with dead-button cleanup & Forbidden resilience)
  • Shared on_subscription_granted hook across approve/grant/activate (>=25d awards, <25d trial skipped)
"""

import asyncio
import os
import sys
import tempfile
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.TemporaryDirectory()
_DB_FILE = os.path.join(_TMP.name, "test_admin_entitlements.db")

os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_FILE.replace(os.sep, '/')}"

from telegram import CallbackQuery, Chat, Message, Update, User as TgUser  # noqa: E402
from telegram.error import Forbidden  # noqa: E402
from telegram.ext import Application  # noqa: E402

from bot import admin as admin_mod  # noqa: E402
from bot import admin_entitlements as ae  # noqa: E402
from bot import handlers as handlers_mod  # noqa: E402
from bot.keyboards import admin_menu_kb, admin_user_kb  # noqa: E402
from core import entitlements, loyalty  # noqa: E402
from database import db  # noqa: E402


class _FakeBot:
    def __init__(self, *, block_tg_ids: set[int] | None = None):
        self.sent: list[dict] = []
        self.edited: list[dict] = []
        self.block_tg_ids = set(block_tg_ids or ())

    async def send_message(self, chat_id, text, **kwargs):
        if int(chat_id) in self.block_tg_ids:
            raise Forbidden("Forbidden: bot was blocked by the user")
        self.sent.append({"chat_id": chat_id, "text": text, **kwargs})
        return SimpleNamespace(message_id=900 + len(self.sent), chat_id=chat_id)

    async def edit_message_text(self, chat_id=None, message_id=None, text="", **kwargs):
        self.edited.append(
            {"chat_id": chat_id, "message_id": message_id, "text": text, **kwargs}
        )
        return True


class _FakeQuery:
    def __init__(self, data: str, tg_user_id: int, message_id: int = 50, chat_id: int = 42):
        self.data = data
        self.from_user = SimpleNamespace(id=tg_user_id, first_name="Admin", username="adm")
        self.message = SimpleNamespace(
            message_id=message_id,
            chat_id=chat_id,
            caption=None,
            text_html="old",
            caption_html="old",
        )
        self.answers: list[tuple] = []
        self.edits: list[dict] = []

    async def answer(self, text=None, show_alert=False):
        self.answers.append((text, show_alert))

    async def edit_message_text(self, text, reply_markup=None, parse_mode=None):
        self.edits.append(
            {"text": text, "reply_markup": reply_markup, "parse_mode": parse_mode}
        )


class _FakeMessage:
    def __init__(self, text: str, tg_user_id: int, chat_id: int = 42):
        self.text = text
        self.chat_id = chat_id
        self.replies: list[dict] = []
        self.from_user = SimpleNamespace(id=tg_user_id, first_name="Admin", username="adm")

    async def reply_text(self, text, **kwargs):
        self.replies.append({"text": text, **kwargs})
        return True


def _ctx(bot=None, user_data=None, args=None):
    return SimpleNamespace(
        bot=bot or _FakeBot(),
        user_data=user_data if user_data is not None else {},
        args=args or [],
    )


def _cb_upd(q: _FakeQuery):
    return SimpleNamespace(
        callback_query=q,
        message=None,
        inline_query=None,
        effective_user=q.from_user,
        effective_chat=SimpleNamespace(id=q.message.chat_id, type="private"),
        effective_message=None,
    )


def _msg_upd(m: _FakeMessage):
    return SimpleNamespace(
        callback_query=None,
        message=m,
        inline_query=None,
        effective_user=m.from_user,
        effective_chat=SimpleNamespace(id=m.chat_id, type="private"),
        effective_message=m,
    )


def _check_markup_limits(markup, label: str, max_bytes_tracker: list[int]):
    for row in markup.inline_keyboard:
        for btn in row:
            cb = btn.callback_data
            assert cb is not None, f"{label}: missing callback_data"
            blen = len(cb.encode("utf-8"))
            assert blen <= 64, f"{label}: callback_data > 64 bytes ({blen}): {cb}"
            max_bytes_tracker[0] = max(max_bytes_tracker[0], blen)
            st = btn.to_dict().get("style")
            assert st in (None, "primary", "success", "danger"), f"{label}: bad style {st}"


async def _reset_fresh_db():
    await db.close_db()
    if os.path.exists(_DB_FILE):
        os.remove(_DB_FILE)
    await db.init_db()


async def test_auth_callbacks_bytes_and_dispatcher():
    await _reset_fresh_db()
    await db.create_user(42, "Admin", "adm")
    usr = await db.create_user(7001, "Regular", "reg")
    uid = usr["id"]

    # Non-admin rejected cleanly on callbacks & text input
    for cb_data in ("ae:home", "ae:gft:dice:0", f"ae:ufo:{uid}:dice:0", "ae:upga:1:n"):
        q_bad = _FakeQuery(cb_data, tg_user_id=7001)
        await ae.cb_admin_entitlements(_cb_upd(q_bad), _ctx())
        assert q_bad.answers and q_bad.answers[0][1] is True and not q_bad.edits

    bad_ctx = _ctx(user_data={"ae_input": {"kind": "econ_rule", "target": "referral_points"}})
    assert await ae.handle_ae_text_input(_msg_upd(_FakeMessage("99", 7001)), bad_ctx) is False
    assert "ae_input" not in bad_ctx.user_data
    assert (await loyalty.get_loyalty_rules())["referral_points"] == 300

    # Callback byte-length audit across ALL builders
    max_b = [0]
    _check_markup_limits(admin_menu_kb(1, "library", pending_upgrades=2), "admin_menu_kb", max_b)
    _check_markup_limits(admin_user_kb(7001, False, {}, user_id=uid), "admin_user_kb", max_b)
    views = [
        await ae.build_ae_home(),
        await ae.build_global_flags_view(0),
        await ae.build_global_flags_view(1),
        await ae.build_global_flags_view(2),
        await ae.build_tiers_list_view(),
        await ae.build_tier_features_view("starter", 0),
        await ae.build_tier_features_view("starter", 2),
        await ae.build_econ_view(),
        await ae.build_user_hub_view(uid),
        await ae.build_user_features_view(uid, 0),
        await ae.build_user_features_view(uid, 2),
        await ae.build_user_tier_picker_view(uid),
    ] + [await ae.build_tier_detail_view(s) for s in ("starter", "active", "loyal", "regular", "pro", "vip")]
    for txt, kb in views:
        assert isinstance(txt, str) and len(txt) > 0
        _check_markup_limits(kb, "ae_builder", max_b)
    assert max_b[0] <= 64

    # Real PTB dispatcher routing + state clearing
    app = Application.builder().token("1:x").build()
    handlers_mod.register_handlers(app)

    def _first_cb(data_str: str) -> str | None:
        u = Update(
            update_id=1,
            callback_query=CallbackQuery(
                id="1",
                from_user=TgUser(42, "A", False),
                chat_instance="c",
                data=data_str,
                message=Message(1, None, Chat(42, Chat.PRIVATE)),
            ),
        )
        for grp in sorted(k for k in app.handlers if k >= 0):
            for h in app.handlers[grp]:
                chk = h.check_update(u)
                if chk is not None and chk is not False:
                    return getattr(h.callback, "__name__", None)
        return None

    for cb in ("ae:home", "ae:gf:0", "ae:t:starter", "ae:upga:1:l:0", "ae:upga:1:n", f"ae:u:{uid}"):
        assert _first_cb(cb) == "cb_admin_entitlements"
    assert _first_cb("admai_5") == "cb_admin_ai_access"
    assert _first_cb("adm_ai_prompt:5") == "cb_admin_ai_prompt_access"
    assert _first_cb("ai:menu") == "route_ai_callbacks"

    # Stale ae_input cleared by ae:cancel, cmd_start, cb_admin, and ban_gate (non-ae callback & /cmd)
    ctx_s = _ctx(user_data={"ae_input": {"kind": "econ_rule", "target": "referral_points", "return_cb": "ae:econ"}})
    q_can = _FakeQuery("ae:cancel", 42)
    await ae.cb_admin_entitlements(_cb_upd(q_can), ctx_s)
    assert "ae_input" not in ctx_s.user_data
    assert "قوانین سکه" in q_can.edits[-1]["text"]

    ctx_b = _ctx(user_data={"ae_input": {"kind": "econ_rule", "target": "referral_points"}})
    await handlers_mod.ban_gate(_cb_upd(_FakeQuery("features", 42)), ctx_b)
    assert "ae_input" not in ctx_b.user_data

    ctx_c = _ctx(user_data={"ae_input": {"kind": "econ_rule", "target": "referral_points"}})
    await handlers_mod.ban_gate(_msg_upd(_FakeMessage("/randomcmd", 42)), ctx_c)
    assert "ae_input" not in ctx_c.user_data

    ctx_st = _ctx(user_data={"ae_input": {"kind": "econ_rule", "target": "referral_points"}})
    await handlers_mod.cmd_start(_msg_upd(_FakeMessage("/start", 42)), ctx_st)
    assert "ae_input" not in ctx_st.user_data

    ctx_adm = _ctx(user_data={"ae_input": {"kind": "econ_rule", "target": "referral_points"}})
    await admin_mod.cb_admin(_cb_upd(_FakeQuery("admin", 42)), ctx_adm)
    assert "ae_input" not in ctx_adm.user_data
    print("  ✓ test_auth_callbacks_bytes_and_dispatcher (max callback bytes:", max_b[0], ")")


async def test_global_tiers_and_economy_flows():
    await _reset_fresh_db()
    await db.create_user(42, "Admin", "adm")
    usr = await db.create_user(7002, "TierUsr", "tu")
    uid = usr["id"]
    bot = _FakeBot()
    ctx = _ctx(bot=bot)

    # 1) Global kill-switch toggle on 'dice'
    assert await entitlements.is_feature_allowed(uid, "dice") is True
    q_gf = _FakeQuery("ae:gft:dice:0", 42)
    await ae.cb_admin_entitlements(_cb_upd(q_gf), ctx)
    assert await entitlements.is_feature_allowed(uid, "dice") is False
    dice_btn = next(
        b for row in q_gf.edits[-1]["reply_markup"].inline_keyboard for b in row if b.callback_data == "ae:gft:dice:0"
    )
    assert dice_btn.to_dict().get("style") == "danger"

    # Re-enable
    await ae.cb_admin_entitlements(_cb_upd(_FakeQuery("ae:gft:dice:0", 42)), ctx)
    assert await entitlements.is_feature_allowed(uid, "dice") is True

    # 2) Starter min_points locked at 0
    q_lock = _FakeQuery("ae:te:starter:minp", 42)
    await ae.cb_admin_entitlements(_cb_upd(q_lock), ctx)
    assert q_lock.answers[-1][1] is True and "ae_input" not in ctx.user_data

    # 3) Dead price_toman UI removed: ae:te:active:price cleanly rejected, no price edit button
    q_dead_price = _FakeQuery("ae:te:active:price", 42, message_id=77, chat_id=42)
    await ae.cb_admin_entitlements(_cb_upd(q_dead_price), ctx)
    assert "ae_input" not in ctx.user_data and q_dead_price.answers[-1][1] is True
    tiers_txt, _ = await ae.build_tiers_list_view()
    assert "تومان" not in tiers_txt
    td_txt, td_kb = await ae.build_tier_detail_view("active")
    assert "قیمت پلن" not in td_txt and "ویرایش قیمت" not in str(td_kb)

    # 4) Monotonic min_points validation for L3..L6 (loyal=2700, regular=3600) & L2 update (active=7000)
    await ae.cb_admin_entitlements(_cb_upd(_FakeQuery("ae:te:loyal:minp", 42, message_id=78, chat_id=42)), ctx)
    m_bad_minp = _FakeMessage("3600", 42)  # >= regular (3600)
    await ae.handle_ae_text_input(_msg_upd(m_bad_minp), ctx)
    assert "ae_input" in ctx.user_data and "خطا" in m_bad_minp.replies[-1]["text"]

    await ae.handle_ae_text_input(_msg_upd(_FakeMessage("2800", 42)), ctx)
    assert (await db.get_tier("loyal"))["min_points"] == 2800

    await ae.cb_admin_entitlements(_cb_upd(_FakeQuery("ae:te:active:minp", 42, message_id=78, chat_id=42)), ctx)
    await ae.handle_ae_text_input(_msg_upd(_FakeMessage("7250", 42)), ctx)
    assert (await db.get_tier("active"))["min_points"] == 7250

    # Toggle approval & tier feature
    await ae.cb_admin_entitlements(_cb_upd(_FakeQuery("ae:te:active:appr", 42)), ctx)
    assert (await db.get_tier("active"))["requires_admin_approval"] is False
    await ae.cb_admin_entitlements(_cb_upd(_FakeQuery("ae:tft:starter:name_clock:0", 42)), ctx)
    assert await entitlements.is_feature_allowed(uid, "name_clock") is True

    # 5) Economy rules editing
    await ae.cb_admin_entitlements(_cb_upd(_FakeQuery("ae:ec:prompt_cost_video", 42, message_id=79, chat_id=42)), ctx)
    m_neg = _FakeMessage("-2", 42)
    await ae.handle_ae_text_input(_msg_upd(m_neg), ctx)
    assert "ae_input" in ctx.user_data
    await ae.handle_ae_text_input(_msg_upd(_FakeMessage("۵", 42)), ctx)
    assert (await loyalty.get_prompt_token_cost("video")) == 5
    print("  ✓ test_global_tiers_and_economy_flows")


async def test_user_tristate_manual_tier_and_deltas():
    await _reset_fresh_db()
    adm = await db.create_user(42, "Admin", "adm")
    usr = await db.create_user(7003, "Usr3", "u3")
    uid = usr["id"]
    bot = _FakeBot()
    ctx = _ctx(bot=bot)

    # Check exact Back button in User Hub matches admin_user_<uid>
    _, hub_kb = await ae.build_user_hub_view(uid)
    backs = [b.callback_data for row in hub_kb.inline_keyboard for b in row if "بازگشت" in b.text]
    assert backs == [f"admin_user_{uid}"]

    # Admin user notice in ae:uf
    adm_txt, _ = await ae.build_user_features_view(adm["id"], 0)
    assert "ادمین است" in adm_txt

    # Disable heart_animation globally so badge shows global_disabled on page 0
    await db.set_global_feature_flag("heart_animation", False)
    _, uf_kb = await ae.build_user_features_view(uid, 0)
    btns = {b.callback_data: b for row in uf_kb.inline_keyboard for b in row}
    assert "پیش‌فرض (✅)" in btns[f"ae:ufo:{uid}:dice:0"].text
    assert btns[f"ae:ufo:{uid}:dice:0"].to_dict().get("style") is None
    assert "خاموش همگانی" in btns[f"ae:ufo:{uid}:heart_animation:0"].text
    assert "پیش‌فرض (❌)" in btns[f"ae:ufo:{uid}:save_from_link:0"].text

    # Tri-state cycle on save_from_link: inherit -> allow -> deny -> inherit
    for expected_ov, expected_word, expected_style in [
        ("allow", "مجاز (دستی)", "success"),
        ("deny", "مسدود (دستی)", "danger"),
        (None, "پیش‌فرض (❌)", None),
    ]:
        q_c = _FakeQuery(f"ae:ufo:{uid}:save_from_link:0", 42)
        await ae.cb_admin_entitlements(_cb_upd(q_c), ctx)
        det = await entitlements.get_feature_resolution_detail(uid, "save_from_link")
        assert det["override_mode"] == expected_ov
        btn = next(
            b for row in q_c.edits[-1]["reply_markup"].inline_keyboard for b in row if b.callback_data == f"ae:ufo:{uid}:save_from_link:0"
        )
        assert expected_word in btn.text and btn.to_dict().get("style") == expected_style

    # Manual tier promote -> congratulation DM sent; manual demote -> ZERO congratulation DM
    await db.set_global_feature_point_lock("anti_delete", False)
    bot.sent.clear()
    await ae.cb_admin_entitlements(_cb_upd(_FakeQuery(f"ae:uts:{uid}:loyal", 42)), ctx)
    assert len(bot.sent) == 1 and bot.sent[0]["chat_id"] == 7003
    assert "وفادار" in bot.sent[0]["text"] and "ضد حذف" in bot.sent[0]["text"]
    assert "+8 توکن" in bot.sent[0]["text"]

    bot.sent.clear()
    await ae.cb_admin_entitlements(_cb_upd(_FakeQuery(f"ae:uts:{uid}:starter", 42)), ctx)
    assert len(bot.sent) == 0  # ZERO DM on demotion!

    # Signed tokens delta & points delta (+ triggers pending request -> notifies admin)
    await ae.cb_admin_entitlements(_cb_upd(_FakeQuery(f"ae:utk:{uid}", 42, message_id=88, chat_id=42)), ctx)
    m_zero = _FakeMessage("0", 42)
    await ae.handle_ae_text_input(_msg_upd(m_zero), ctx)
    assert "ae_input" in ctx.user_data  # zero rejected!
    await ae.handle_ae_text_input(_msg_upd(_FakeMessage("-3", 42)), ctx)
    assert (await db.get_user_by_id(uid))["ai_tokens"] == 5

    bot.sent.clear()
    await ae.cb_admin_entitlements(_cb_upd(_FakeQuery(f"ae:up:{uid}", 42, message_id=89, chat_id=42)), ctx)
    await ae.handle_ae_text_input(_msg_upd(_FakeMessage("+40", 42)), ctx)
    assert (await db.get_user_by_id(uid))["loyalty_points"] == 40
    # Phase 6A: adjust_user_loyalty_points does NOT auto-create upgrade requests
    assert await loyalty.list_pending_upgrade_requests() == []
    print("  ✓ test_user_tristate_manual_tier_and_deltas")


async def test_upgrades_list_push_and_subscription_hook():
    await _reset_fresh_db()
    await db.create_user(42, "Admin", "adm")

    # Create 6 users reaching loyal threshold (2700 pts from active) -> 2 pages in ae:upg (per_page=5)
    users = []
    for i in range(6):
        u = await db.create_user(8000 + i, f"U{i}", f"u{i}")
        await loyalty.set_user_tier_manual(u["id"], "active")
        await loyalty.adjust_user_loyalty_points(u["id"], 2800)
        await loyalty.request_tier_upgrade(u["id"])
        users.append(u)

    # Deny anti_edit & global-disable timed_saver on users[5] (the sole item on page 1!)
    u5 = users[5]
    await db.set_user_feature_override(u5["id"], "anti_edit", "deny")
    await db.set_global_feature_flag("timed_saver", False)

    pending = await loyalty.list_pending_upgrade_requests()
    assert len(pending) == 6
    req5_id = pending[5]["id"]

    # Approve page 1's ONLY item -> 1st click shows confirm, 2nd click approves & refreshes clamped to page 0!
    bot_blocked = _FakeBot(block_tg_ids={u5["telegram_id"]})
    q_l_pre = _FakeQuery(f"ae:upga:{req5_id}:l:1", 42)
    await ae.cb_admin_entitlements(_cb_upd(q_l_pre), _ctx(bot=bot_blocked))
    assert (await db.get_user_by_id(u5["id"]))["tier_slug"] == "active"
    assert f"ae:upgac:{req5_id}:l:1" in str(q_l_pre.edits[-1]["reply_markup"])
    q_l = _FakeQuery(f"ae:upgac:{req5_id}:l:1", 42)
    await ae.cb_admin_entitlements(_cb_upd(q_l), _ctx(bot=bot_blocked))
    assert (await db.get_user_by_id(u5["id"]))["tier_slug"] == "loyal"
    assert "ناموفق" in q_l.answers[-1][0]
    assert "صفحه 1/1" in q_l.edits[-1]["text"]

    # Approve users[0] via standalone push alert (:n), with deny override check + double-click dead button
    await db.set_global_feature_point_lock("anti_delete", False)
    u0 = users[0]
    await db.set_user_feature_override(u0["id"], "anti_edit", "deny")
    req0_id = pending[0]["id"]
    bot_ok = _FakeBot()
    q_n = _FakeQuery(f"ae:upgac:{req0_id}:n", 42)
    await ae.cb_admin_entitlements(_cb_upd(q_n), _ctx(bot=bot_ok))
    assert (await db.get_user_by_id(u0["id"]))["tier_slug"] == "loyal"
    dm0 = next(m["text"] for m in bot_ok.sent if m["chat_id"] == u0["telegram_id"])
    assert "ضد حذف" in dm0
    assert "ضد ویرایش" not in dm0 and "ذخیره تایم‌دار" not in dm0

    # Double-click same :n alert -> removes dead approve/reject buttons cleanly
    q_n2 = _FakeQuery(f"ae:upgac:{req0_id}:n", 42)
    await ae.cb_admin_entitlements(_cb_upd(q_n2), _ctx(bot=bot_ok))
    assert "قبلاً بررسی شده است" in q_n2.edits[-1]["text"]
    assert all("upga" not in b.callback_data for r in q_n2.edits[-1]["reply_markup"].inline_keyboard for b in r)

    # Reject via :n (2-step confirm)
    req1_id = pending[1]["id"]
    q_rej_pre = _FakeQuery(f"ae:upgr:{req1_id}:n", 42)
    await ae.cb_admin_entitlements(_cb_upd(q_rej_pre), _ctx(bot=bot_ok))
    assert f"ae:upgrc:{req1_id}:n" in str(q_rej_pre.edits[-1]["reply_markup"])
    q_rej = _FakeQuery(f"ae:upgrc:{req1_id}:n", 42)
    await ae.cb_admin_entitlements(_cb_upd(q_rej), _ctx(bot=bot_ok))
    assert "رد شد" in q_rej.edits[-1]["text"]

    # Subscription approval, manual grant (admsub_) & /activate hook: >=25d awards, <25d skipped!
    sub_u = await db.create_user(8999, "SubTest", "subt")
    req_sub = await db.create_subscription_request(
        sub_u["id"], "3m", "۳ ماهه", 400000, 90, 8999, 1001, "fid"
    )
    q_app_pre = _FakeQuery(f"adm_ok_{req_sub['id']}", 42)
    bot_sub = _FakeBot()
    await admin_mod.cb_admin_approve(_cb_upd(q_app_pre), _ctx(bot=bot_sub))
    assert f"adm_okc_{req_sub['id']}" in str(q_app_pre.edits[-1]["reply_markup"])
    q_app = _FakeQuery(f"adm_okc_{req_sub['id']}", 42)
    await admin_mod.cb_admin_approve(_cb_upd(q_app), _ctx(bot=bot_sub))
    # 3m (90d -> 3 months) = 450 pts + instant zero-cost Tier-2 jump to 'active'!
    assert (await db.get_user_by_id(sub_u["id"]))["loyalty_points"] == 450
    assert (await db.get_user_by_id(sub_u["id"]))["tier_slug"] == "active"
    assert any(m["chat_id"] == 8999 and "تبریک" in m["text"] for m in bot_sub.sent)

    # Manual grant (admsub_8999_1m -> admsubc_8999_1m) captures prev_expiry BEFORE _grant_subscription -> streak bonus!
    q_grant_pre = _FakeQuery("admsub_8999_1m", 42)
    await admin_mod.cb_admin_grant(_cb_upd(q_grant_pre), _ctx(bot=bot_sub))
    assert "admsubc_8999_1m" in str(q_grant_pre.edits[-1]["reply_markup"])
    q_grant = _FakeQuery("admsubc_8999_1m", 42)
    await admin_mod.cb_admin_grant(_cb_upd(q_grant), _ctx(bot=bot_sub))
    # Within grace window -> streak=2 (+75 bonus) + 150 = 225 -> total 675
    assert (await db.get_user_by_id(sub_u["id"]))["loyalty_points"] == 675

    # /activate with 7 days (< 25) -> trial guard SKIPS loyalty accrual!
    trial_u = await db.create_user(8998, "TrialTest", "trial")
    await handlers_mod.cmd_activate(
        _msg_upd(_FakeMessage("/activate 8998 7", 42)),
        _ctx(bot=bot_sub, args=["8998", "7"]),
    )
    assert (await db.get_user_by_id(trial_u["id"]))["loyalty_points"] == 0

    # Fresh user /activate with 30 days (>= 25) awards 150 points (no prior expiry -> no streak bonus)
    act30_u = await db.create_user(8997, "Act30Test", "act30")
    await handlers_mod.cmd_activate(
        _msg_upd(_FakeMessage("/activate 8997 30", 42)),
        _ctx(bot=bot_sub, args=["8997", "30"]),
    )
    assert (await db.get_user_by_id(act30_u["id"]))["loyalty_points"] == 150
    print("  ✓ test_upgrades_list_push_and_subscription_hook")


async def _main():
    await test_auth_callbacks_bytes_and_dispatcher()
    await test_global_tiers_and_economy_flows()
    await test_user_tristate_manual_tier_and_deltas()
    await test_upgrades_list_push_and_subscription_hook()
    await db.close_db()
    print("ALL PHASE 2 ADMIN ENTITLEMENT TESTS PASSED")


if __name__ == "__main__":
    asyncio.run(_main())
