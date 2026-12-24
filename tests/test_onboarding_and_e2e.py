"""
Phase 5 Unit, Integration & Cross-Phase E2E Audit Tests:
  Part A — Interactive 3-step User Onboarding Tour (`bot/onboarding.py` + `handlers.py` + `user_profile.py` + `db.py`)
  Part B — Full Cross-Phase E2E Flow (Phases 1A -> 5) & Static Architecture Audit
"""

import ast
import asyncio
import html
import os
import re
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.TemporaryDirectory()
_DB_FILE = os.path.join(_TMP.name, "test_phase5_e2e.db")

os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_FILE.replace(os.sep, '/')}"

from telethon import types  # noqa: E402

import bot.admin_entitlements as ae  # noqa: E402
import bot.handlers as handlers_mod  # noqa: E402
import bot.help_content as help_content  # noqa: E402
import bot.help_panel as help_panel  # noqa: E402
import bot.keyboards as keyboards_mod  # noqa: E402
import bot.onboarding as ob  # noqa: E402
import bot.subscription as sub_mod  # noqa: E402
import bot.user_profile as user_profile  # noqa: E402
from config import PLANS  # noqa: E402
from core import ai_providers, entitlements, loyalty, runtime  # noqa: E402
from core.feature_registry import list_controllable_features  # noqa: E402
from core.security import calc_plan_expiry  # noqa: E402
from database import db  # noqa: E402
from plugins.ai_prompt import AIPromptPlugin  # noqa: E402
from plugins.translate import TranslatePlugin  # noqa: E402


class _FakeQuery:
    def __init__(self, data: str, tg_id: int, first_name: str = "تست"):
        self.data = data
        self.from_user = SimpleNamespace(id=tg_id, first_name=first_name, username="usr")
        self.message = SimpleNamespace(chat_id=tg_id, message_id=701)
        self.answers: list[tuple[str | None, bool]] = []
        self.edits: list[tuple[str, object, str | None]] = []

    async def answer(self, text=None, show_alert=False):
        self.answers.append((text, bool(show_alert)))

    async def edit_message_text(self, text, reply_markup=None, parse_mode=None, **_kw):
        self.edits.append((text, reply_markup, parse_mode))


class _FakeMsg:
    def __init__(self, tg_id: int, text: str = "/start", first_name: str = "علی <Tag>"):
        self.chat_id = tg_id
        self.message_id = 801
        self.text = text
        self.replies: list[tuple[str, object, str | None]] = []

    async def reply_text(self, text, reply_markup=None, parse_mode=None, **_kw):
        self.replies.append((text, reply_markup, parse_mode))


class _FakeBot:
    def __init__(self):
        self.sent: list[dict] = []
        self.edits: list[dict] = []

    async def send_message(self, chat_id: int, text: str, **kwargs):
        self.sent.append({"chat_id": chat_id, "text": text, **kwargs})
        return SimpleNamespace(message_id=901)

    async def edit_message_text(self, chat_id: int, message_id: int, text: str, **kwargs):
        self.edits.append({"chat_id": chat_id, "message_id": message_id, "text": text, **kwargs})
        return SimpleNamespace(message_id=message_id)


class _Ctx:
    def __init__(self, bot=None, args=None, user_data=None):
        self.bot = bot or _FakeBot()
        self.args = args or []
        self.user_data = user_data if user_data is not None else {}


class _FakeSBClient:
    def __init__(self, my_id: int):
        self.my_id = my_id
        self.handlers: list[tuple] = []
        self.inline_queries: list = []
        self.sent: list[tuple] = []

    def add_event_handler(self, fn, ev):
        self.handlers.append((fn, ev))

    def remove_event_handler(self, fn, ev):
        pass

    async def get_me(self):
        return types.User(id=self.my_id, first_name="Self", username="self_u")

    async def get_input_entity(self, ref):
        return f"input:{ref}"

    async def inline_query(self, peer, query, entity=None):
        self.inline_queries.append((peer, query, entity))
        return [type("R", (), {"click": lambda *_a, **_kw: asyncio.sleep(0)})()]

    async def send_message(self, chat_id, text="", **kwargs):
        self.sent.append((chat_id, text, kwargs))
        return SimpleNamespace(id=300 + len(self.sent))


class _FakeSBEvent:
    def __init__(self, raw_text: str, pattern: str | re.Pattern | None = None, chat_id: int = 555):
        self.out = True
        self.chat_id = chat_id
        self.raw_text = raw_text
        self.text = raw_text
        self.is_private = True
        self.is_reply = False
        self.reply_to_msg_id = None
        self.id = 77
        self.pattern_match = re.match(pattern, raw_text) if pattern else None
        self.edits: list[str] = []
        self.replies: list[str] = []
        self.deleted = False

    async def get_reply_message(self):
        return None

    async def edit(self, text, **_kw):
        self.edits.append(text)

    async def reply(self, text, **_kw):
        self.replies.append(text)

    async def delete(self):
        self.deleted = True


def _msg_upd(msg, tg_id: int, first_name: str = "علی <Tag>"):
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=tg_id, first_name=first_name, username="usr_t"),
        effective_chat=SimpleNamespace(id=tg_id, type="private"),
        callback_query=None,
        message=msg,
    )


def _cb_upd(query, tg_id: int | None = None, first_name: str = "علی <Tag>"):
    uid = tg_id if tg_id is not None else query.from_user.id
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=uid, first_name=first_name, username="usr_t"),
        effective_chat=SimpleNamespace(id=uid, type="private"),
        callback_query=query,
        message=None,
    )


def _validate_kb(markup, max_bytes_out: list[int]) -> None:
    for row in markup.inline_keyboard:
        for btn in row:
            cb = btn.callback_data
            if cb is not None:
                b = len(cb.encode("utf-8"))
                max_bytes_out[0] = max(max_bytes_out[0], b)
                assert b <= 64, f"callback_data > 64 bytes: {cb!r}"
            assert btn.to_dict().get("style") in (None, "primary", "success", "danger")


async def run_all():
    await db.init_db()
    orig_load = ai_providers.load_providers
    orig_chat = ai_providers.chat
    orig_bot_un = runtime.bot_username
    runtime.bot_username = "helper_bot"

    try:
        # ═════════════════════════════════════════
        # PART A: Onboarding Unit & Integration
        # ═════════════════════════════════════════
        admin_u = await db.create_user(42, "Admin", "adm")
        assert admin_u["has_seen_onboarding"] is False

        # 1) Brand-new user runs /start -> Step 0, NOT main_menu_kb
        m_start1 = _FakeMsg(2001, "/start", first_name="علی <Tag>")
        await handlers_mod.cmd_start(_msg_upd(m_start1, 2001), _Ctx())
        txt0, kb0, pm0 = m_start1.replies[-1]
        assert pm0 == "HTML"
        assert "۱/۳" in txt0 and html.escape("علی <Tag>") in txt0
        assert "ob:step:1" in str(kb0) and "ob:skip" in str(kb0)
        assert "features" not in str(kb0)
        new_u = await db.get_user(2001)
        assert new_u is not None and new_u["has_seen_onboarding"] is False
        uid = new_u["id"]

        # 2) Step 0 -> Step 1 -> Step 2 edit in-place + zero locked leaks
        max_ob_bytes = [0]
        _validate_kb(kb0, max_ob_bytes)

        q_s1 = _FakeQuery("ob:step:1", 2001)
        await ob.cb_onboarding(_cb_upd(q_s1, 2001), _Ctx())
        txt1, kb1, _ = q_s1.edits[-1]
        assert "۲/۳" in txt1 and "پروفایل من" in txt1
        assert "ob:step:0" in str(kb1) and "ob:step:2" in str(kb1) and "ob:skip" in str(kb1)
        _validate_kb(kb1, max_ob_bytes)

        q_s2 = _FakeQuery("ob:step:2", 2001)
        await ob.cb_onboarding(_cb_upd(q_s2, 2001), _Ctx())
        txt2, kb2, _ = q_s2.edits[-1]
        assert "۳/۳" in txt2 and "ساده" in txt2  # starter title_fa
        # Tier 1 allowed non-admin features visible (dice, heart_animation, typing_animation)
        assert "تاس دلخواه" in txt2
        # ZERO Tier 2-6 / AI / admin-only features leaked
        for forbidden_label in ("بنر تبلیغاتی", "ضد حذف", "اسپم متن", "پرامپت مستقیم AI", "استخراج ایموجی پرمیوم"):
            assert forbidden_label not in txt2, f"Leaked locked feature: {forbidden_label}"
        assert "ob:done" in str(kb2) and "ob:profile" in str(kb2) and "ob:step:1" in str(kb2)
        _validate_kb(kb2, max_ob_bytes)

        # Corrupt tier_slug fallback + empty allowed features fallback in Step 2
        await db.update_user(2001, tier_slug="corrupt_slug")
        fake_user_corrupt = dict(await db.get_user_by_id(uid))
        txt2_c, _ = await ob.render_onboarding_step(SimpleNamespace(id=2001, first_name="A"), fake_user_corrupt, 2)
        assert "ساده" in txt2_c  # safe fallback to tiers[0]
        await db.update_user(2001, tier_slug="starter")

        for k in ("dice", "heart_animation", "typing_animation", "translate", "inline_games"):
            await db.set_user_feature_override(uid, k, "deny")
        txt2_empty, _ = await ob.render_onboarding_step(SimpleNamespace(id=2001, first_name="A"), await db.get_user_by_id(uid), 2)
        assert "پروفایل من" in txt2_empty and ".راهنما" in txt2_empty
        for k in ("dice", "heart_animation", "typing_animation", "translate", "inline_games"):
            await db.set_user_feature_override(uid, k, "inherit")

        # 3) ob:done marks seen & transitions to main menu; next /start goes directly to main menu
        q_done = _FakeQuery("ob:done", 2001)
        await ob.cb_onboarding(_cb_upd(q_done, 2001), _Ctx())
        txt_done, kb_done, _ = q_done.edits[-1]
        assert "user_profile" in str(kb_done) and "help" in str(kb_done)
        assert (await db.get_user_by_id(uid))["has_seen_onboarding"] is True

        m_start2 = _FakeMsg(2001, "/start")
        await handlers_mod.cmd_start(_msg_upd(m_start2, 2001), _Ctx())
        assert "۱/۳" not in m_start2.replies[-1][0]
        assert "user_profile" in str(m_start2.replies[-1][1])

        # 4) ob:replay opens Step 0 WITHOUT resetting has_seen_onboarding
        assert "ob:replay" in str(user_profile.profile_kb())
        _validate_kb(user_profile.profile_kb(), max_ob_bytes)
        q_rep = _FakeQuery("ob:replay", 2001)
        await ob.cb_onboarding(_cb_upd(q_rep, 2001), _Ctx())
        assert "۱/۳" in q_rep.edits[-1][0]
        assert (await db.get_user_by_id(uid))["has_seen_onboarding"] is True

        # 5) ob:skip and ob:profile both persist has_seen_onboarding=True
        u_skip = await db.create_user(2002, "Skipper", "sk")
        q_skip = _FakeQuery("ob:skip", 2002)
        await ob.cb_onboarding(_cb_upd(q_skip, 2002), _Ctx())
        assert "user_profile" in str(q_skip.edits[-1][1])
        assert (await db.get_user_by_id(u_skip["id"]))["has_seen_onboarding"] is True

        u_prof = await db.create_user(2003, "Profiler", "pr")
        q_prof = _FakeQuery("ob:profile", 2003)
        await ob.cb_onboarding(_cb_upd(q_prof, 2003), _Ctx())
        assert "پروفایل من" in q_prof.edits[-1][0]
        assert "ob:replay" in str(q_prof.edits[-1][1])
        assert (await db.get_user_by_id(u_prof["id"]))["has_seen_onboarding"] is True

        # 6) Admin, deep-link /start arg, and pre-existing customers skip onboarding
        m_adm = _FakeMsg(42, "/start")
        await handlers_mod.cmd_start(_msg_upd(m_adm, 42, first_name="Adm"), _Ctx())
        assert "۱/۳" not in m_adm.replies[-1][0] and "admin" in str(m_adm.replies[-1][1])

        u_deep = await db.create_user(2004, "Deep", "dp")
        m_deep = _FakeMsg(2004, "/start ref_99")
        await handlers_mod.cmd_start(_msg_upd(m_deep, 2004), _Ctx(args=["ref_99"]))
        assert "۱/۳" in m_deep.replies[-1][0]  # ref_<id> DOES NOT suppress Onboarding Step 0!

        u_deep_other = await db.create_user(2009, "DeepOther", "dpo")
        m_deep_other = _FakeMsg(2009, "/start promo_abc")
        await handlers_mod.cmd_start(_msg_upd(m_deep_other, 2009), _Ctx(args=["promo_abc"]))
        assert "۱/۳" not in m_deep_other.replies[-1][0]
        assert (await db.get_user_by_id(u_deep_other["id"]))["has_seen_onboarding"] is False

        # Existing customer by session
        u_ex_sess = await db.create_user(2005, "ExSess", "es")
        await db.save_session(u_ex_sess["id"], "ph_x", "enc", "1", "h")
        m_es = _FakeMsg(2005, "/start")
        await handlers_mod.cmd_start(_msg_upd(m_es, 2005), _Ctx())
        assert "۱/۳" not in m_es.replies[-1][0]
        assert (await db.get_user_by_id(u_ex_sess["id"]))["has_seen_onboarding"] is True

        # Existing customer by plan
        u_ex_plan = await db.create_user(2006, "ExPlan", "ep")
        await db.update_user(2006, plan="premium", plan_expires_at=calc_plan_expiry(10, None))
        m_ep = _FakeMsg(2006, "/start")
        await handlers_mod.cmd_start(_msg_upd(m_ep, 2006), _Ctx())
        assert "۱/۳" not in m_ep.replies[-1][0]
        assert (await db.get_user_by_id(u_ex_plan["id"]))["has_seen_onboarding"] is True

        # Existing customer by loyalty_points
        u_ex_pts = await db.create_user(2007, "ExPts", "ept")
        await loyalty.adjust_user_loyalty_points(u_ex_pts["id"], 10)
        m_ept = _FakeMsg(2007, "/start")
        await handlers_mod.cmd_start(_msg_upd(m_ept, 2007), _Ctx())
        assert "۱/۳" not in m_ept.replies[-1][0]
        assert (await db.get_user_by_id(u_ex_pts["id"]))["has_seen_onboarding"] is True

        # 7) Missing user & malformed ob:step:* safe handling
        q_miss = _FakeQuery("ob:step:0", 999888)
        await ob.cb_onboarding(_cb_upd(q_miss, 999888), _Ctx())
        assert q_miss.answers[-1] == ("ابتدا ربات را با /start راه‌اندازی کنید.", True)

        for bad_cb in ("ob:step:abc", "ob:step:9", "ob:step:-1"):
            q_bad = _FakeQuery(bad_cb, 2001)
            await ob.cb_onboarding(_cb_upd(q_bad, 2001), _Ctx())
            assert q_bad.answers[-1] == ("❌ مرحله نامعتبر است.", True)

        assert max_ob_bytes[0] <= 64

        # ═════════════════════════════════════════
        # PART B: Full Cross-Phase E2E Audit
        # ═════════════════════════════════════════
        e2e_tg = 3001
        m_e2e_start = _FakeMsg(e2e_tg, "/start", first_name="کاربر جامع")
        await handlers_mod.cmd_start(_msg_upd(m_e2e_start, e2e_tg, first_name="کاربر جامع"), _Ctx())
        assert "۱/۳" in m_e2e_start.replies[-1][0]
        await ob.cb_onboarding(_cb_upd(_FakeQuery("ob:done", e2e_tg), e2e_tg), _Ctx())
        e2e_u = await db.get_user(e2e_tg)
        e2e_id = e2e_u["id"]

        # Load Translate & AIPrompt plugins on fake client
        sb = _FakeSBClient(e2e_tg)
        tr_plugin = TranslatePlugin(sb, e2e_id)
        await tr_plugin.start()
        tr_cmd = next(fn for fn, _ in sb.handlers)
        sb.handlers.clear()
        pr_plugin = AIPromptPlugin(sb, e2e_id)
        await pr_plugin.start()
        pr_cmd = next(fn for fn, _ in sb.handlers)

        _TR_RE = r"^\.(?:ترجمه|tr)(?:\s+([\s\S]+))?$"
        _PR_RE = r"^\.(?:ai|پرامپت)(?:\s+([\s\S]+))?$"

        # At starter (with translate unlocked): translate IS allowed (Tier 1), ai_prompt & save_from_link silently blocked + hidden
        await db.set_global_feature_point_lock("translate", False)
        ev_tr_ok0 = _FakeSBEvent(".ترجمه hello", pattern=_TR_RE, chat_id=e2e_tg)
        await tr_cmd(ev_tr_ok0)
        assert len(sb.inline_queries) == 1
        sb.inline_queries.clear()

        ev_pr_locked = _FakeSBEvent(".پرامپت سلام", pattern=_PR_RE, chat_id=e2e_tg)
        await pr_cmd(ev_pr_locked)
        assert not ev_pr_locked.edits and not ev_pr_locked.replies

        starter_eff = await entitlements.get_effective_features(e2e_id)
        assert "translate" in starter_eff and "save_from_link" not in starter_eff and "ai_prompt" not in starter_eff
        assert ".ترجمه" in help_content.section_text_for_user("commands", starter_eff, is_admin=False)
        assert ".ذخیره" not in help_content.section_text_for_user("commands", starter_eff, is_admin=False)
        assert "ضد حذف" not in help_content.text_index_for_user(starter_eff, is_admin=False)
        assert "storage" not in str(keyboards_mod.main_menu_kb(True, False, allowed_features=starter_eff))

        # Unified PLANS pricing in subscription UI (ignores tier price_toman)
        await db.update_tier_config("starter", price_toman=149000)
        q_sub = _FakeQuery("subscription", e2e_tg)
        await sub_mod.cb_subscription(_cb_upd(q_sub, e2e_tg), _Ctx())
        p1_str = f"{PLANS['1m']['price']:,}"
        assert p1_str in q_sub.edits[-1][0] and p1_str in str(q_sub.edits[-1][1])
        assert "149,000" not in q_sub.edits[-1][0]

        # Month 1 grant (30d -> +150 pts AND instant Tier-2 jump to 'active'!)
        bot_adm = _FakeBot()
        exp1 = calc_plan_expiry(30, None)
        await db.update_user(e2e_tg, plan="premium", plan_expires_at=exp1)
        await ae.on_subscription_granted(bot_adm, e2e_id, 30, None, previous_plan="free")
        u_after_sub1 = await db.get_user_by_id(e2e_id)
        assert u_after_sub1["loyalty_points"] == 150
        assert u_after_sub1["tier_slug"] == "active"
        assert u_after_sub1["ai_tokens"] == 3  # active tier token_reward == 3
        assert len(await loyalty.list_pending_upgrade_requests()) == 0

        # Immediately without restart: Tier-2 features unlocked in .راهنما & Bot panels!
        active_eff_default = await entitlements.get_effective_features(e2e_id)
        assert "name_clock" in active_eff_default
        await db.set_global_feature_point_lock("save_from_link", False)
        active_eff = await entitlements.get_effective_features(e2e_id)
        assert "save_from_link" in active_eff
        assert "ذخیره از لینک / استیکر" in help_content.text_index_for_user(active_eff, is_admin=False)
        assert ".ترجمه" in help_content.section_text_for_user("commands", active_eff, is_admin=False)
        assert "hlp:save:" in str(help_panel.help_markup("main", e2e_tg, allowed_features=active_eff))
        assert "storage" in str(keyboards_mod.main_menu_kb(True, False, allowed_features=active_eff))

        # Earn points toward Tier 3 (loyal=2700), request upgrade & admin approves -> DM sent + 5 tokens granted
        await loyalty.adjust_user_loyalty_points(e2e_id, 2700)
        req_res = await loyalty.request_tier_upgrade(e2e_id)
        req_id = req_res["request"]["id"]
        q_app = _FakeQuery(f"ae:upga:{req_id}:n", 42)
        ctx_app = _Ctx(bot=bot_adm)
        await ae.cb_admin_entitlements(_cb_upd(q_app, 42, first_name="Adm"), ctx_app)
        assert f"ae:upgac:{req_id}:n" in str(q_app.edits[-1][1])
        q_app_c = _FakeQuery(f"ae:upgac:{req_id}:n", 42)
        await ae.cb_admin_entitlements(_cb_upd(q_app_c, 42, first_name="Adm"), ctx_app)
        u_after_upg = await db.get_user_by_id(e2e_id)
        assert u_after_upg["tier_slug"] == "loyal"
        assert u_after_upg["ai_tokens"] == 8  # 3 (active) + 5 (loyal)
        assert any(m["chat_id"] == e2e_tg and "وفادار" in m["text"] for m in bot_adm.sent)

        # Grant override allow on ai_prompt -> deducts 1 token on success, refunds 1 on AI failure
        await db.set_user_feature_override(e2e_id, "ai_prompt", "allow")
        ai_providers.load_providers = lambda _cfg=None: [object()]
        fail_ai = False

        async def _mock_chat(messages, **_kw):
            if fail_ai:
                raise RuntimeError("AI down")
            return "پاسخ تست", "mock"

        ai_providers.chat = _mock_chat

        ev_pr_ok = _FakeSBEvent(".پرامپت یک سوال", pattern=_PR_RE, chat_id=e2e_tg)
        await pr_cmd(ev_pr_ok)
        assert "پاسخ تست" in ev_pr_ok.edits[-1]
        assert (await db.get_user_by_id(e2e_id))["ai_tokens"] == 7  # 8 - 1

        fail_ai = True
        ev_pr_err = _FakeSBEvent(".پرامپت خطا", pattern=_PR_RE, chat_id=e2e_tg)
        await pr_cmd(ev_pr_err)
        assert (await db.get_user_by_id(e2e_id))["ai_tokens"] == 7  # 7 - 1 + 1 refunded

        # Static architecture audit:
        # 1) database/db.py has ZERO imports of core.entitlements or core.loyalty
        db_src = (ROOT / "database" / "db.py").read_text(encoding="utf-8")
        tree = ast.parse(db_src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name not in ("core.entitlements", "core.loyalty")
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not mod.startswith("core.entitlements") and not mod.startswith("core.loyalty")
                if mod == "core":
                    for alias in node.names:
                        assert alias.name not in ("entitlements", "loyalty")

        # 2) All 20 controllable features in core/feature_registry.py are guarded in plugins/
        plugins_blob = "\n".join(
            p.read_text(encoding="utf-8") for p in (ROOT / "plugins").glob("*.py")
        )
        ctrl = list_controllable_features()
        assert len(ctrl) == 22
        for feat in ctrl:
            assert (
                f'_is_entitled("{feat.key}")' in plugins_blob
                or f'is_feature_allowed(self.user_id, "{feat.key}")' in plugins_blob
                or f"self._panel_access()" in plugins_blob
            ), f"Missing runtime plugin guard for {feat.key}"

    finally:
        ai_providers.load_providers = orig_load
        ai_providers.chat = orig_chat
        runtime.bot_username = orig_bot_un
        await db.close_db()

    print("Phase 5 onboarding & full E2E audit tests passed OK")


if __name__ == "__main__":
    asyncio.run(run_all())
