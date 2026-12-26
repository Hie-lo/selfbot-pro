"""
تست‌های جامع Phase 3B:
  1) فیلترینگ fail-closed منوها، پنل سلف‌بات و راهنما (.راهنما)
  2) گاردهای callback منقضی و فرم‌های متنی میان‌راه
  3) داشبورد گیمی‌شده‌ی «پروفایل من» (bot/user_profile.py)
  4) اتصال قیمت ماهانه‌ی سطح وفاداری به خرید اشتراک تا ادمین
  5) رفع دوگانگی دکمه‌های قدیمی AI در پنل ادمین (bot/admin.py)
"""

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
_DB_FILE = os.path.join(_TMP.name, "test_phase3b_ui.db")

for _k, _v in (
    ("BOT_TOKEN", "1:x"),
    ("ADMIN_TELEGRAM_ID", "42"),
    ("TELEGRAM_API_ID", "1"),
    ("TELEGRAM_API_HASH", "x"),
    ("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A="),
):
    os.environ.setdefault(_k, _v)
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_FILE.replace(os.sep, '/')}"

from telegram.error import BadRequest  # noqa: E402

import bot.admin as admin_mod  # noqa: E402
import bot.handlers as handlers_mod  # noqa: E402
import bot.help_content as help_content  # noqa: E402
import bot.help_panel as help_panel  # noqa: E402
import bot.keyboards as keyboards_mod  # noqa: E402
import bot.subscription as sub_mod  # noqa: E402
import bot.translate_panel as tp_mod  # noqa: E402
import bot.user_profile as user_profile  # noqa: E402
from bot import ai_panel, forward, special, user_panel  # noqa: E402
from config import PLANS  # noqa: E402
from core import entitlements, loyalty, runtime  # noqa: E402
from core.security import calc_plan_expiry  # noqa: E402
from database import db  # noqa: E402
from plugins.panel import PanelPlugin  # noqa: E402


class _FakeQuery:
    def __init__(self, data: str, tg_id: int, *, raise_not_modified: bool = False):
        self.data = data
        self.from_user = SimpleNamespace(id=tg_id, first_name="کاربر", username="usr")
        self.message = SimpleNamespace(chat_id=tg_id, message_id=777, reply_text=self._reply_text)
        self.answers: list[tuple[str | None, bool]] = []
        self.edits: list[tuple[str, object, str | None]] = []
        self.replies: list[str] = []
        self.deleted = False
        self._raise_not_modified = raise_not_modified

    async def _reply_text(self, text, **kwargs):
        self.replies.append(text)

    async def answer(self, text=None, show_alert=False):
        self.answers.append((text, bool(show_alert)))

    async def edit_message_text(self, text, reply_markup=None, parse_mode=None, **_kw):
        if self._raise_not_modified:
            raise BadRequest("Message is not modified")
        self.edits.append((text, reply_markup, parse_mode))

    async def delete(self):
        self.deleted = True


class _FakeMessage:
    def __init__(self, text: str = "", *, photo=None):
        self.text = text
        self.photo = photo
        self.document = None
        self.chat_id = 555
        self.message_id = 888
        self.replies: list[tuple[str, object]] = []
        self.deleted = False

    async def reply_text(self, text, reply_markup=None, parse_mode=None, **_kw):
        self.replies.append((text, reply_markup))

    async def delete(self):
        self.deleted = True


class _FakeInlineQuery:
    def __init__(self, tg_id: int, query: str):
        self.from_user = SimpleNamespace(id=tg_id, first_name="U", username="u")
        self.query = query
        self.results = []

    async def answer(self, results, **_kw):
        self.results = list(results)


class _FakeContext:
    def __init__(self, user_data=None):
        self.user_data = user_data if user_data is not None else {}
        self.bot = _FakeBot()


class _FakeBot:
    def __init__(self):
        self.sent_photos: list[dict] = []
        self.sent_messages: list[dict] = []

    async def send_photo(self, **kwargs):
        self.sent_photos.append(kwargs)
        return SimpleNamespace(message_id=991)

    async def send_message(self, **kwargs):
        self.sent_messages.append(kwargs)
        return SimpleNamespace(message_id=992)

    async def edit_message_text(self, **kwargs):
        return SimpleNamespace(message_id=993)


class _FakePanelClient:
    def __init__(self):
        self.handlers = []

    def add_event_handler(self, fn, ev):
        self.handlers.append((fn, ev))

    def remove_event_handler(self, fn, ev):
        pass

    def on(self, ev):
        def _dec(fn):
            self.handlers.append((fn, ev))
            return fn
        return _dec

    async def get_me(self):
        return SimpleNamespace(id=1001, username="user_sb")


class _FakeSelfbotEvent:
    def __init__(self, raw_text: str, chat_id: int = 1001):
        self.raw_text = raw_text
        self.text = raw_text
        self.chat_id = chat_id
        self.id = 50
        self.is_private = True
        self.out = True
        self.edits: list[str] = []
        self.replies: list[str] = []
        self.deleted = False
        self.pattern_match = re.match(r"^\.\S+(?:\s+([\s\S]+))?$", raw_text)

    async def edit(self, text, **_kw):
        self.edits.append(text)

    async def reply(self, text, **_kw):
        self.replies.append(text)

    async def delete(self):
        self.deleted = True


def _make_update(tg_id: int, *, query=None, message=None, inline_query=None):
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=tg_id, first_name="تست <A>", username="test_u"),
        effective_chat=SimpleNamespace(id=tg_id, type="private"),
        callback_query=query,
        message=message,
        inline_query=inline_query,
    )


async def run_all():
    await db.init_db()

    try:
            entitlements.invalidate_all()

            # ساخت کاربران: ادمین (42) و کاربر عادی استارتر (1001) و کاربر بدون سشن (2002)
            admin_u = await db.create_user(42, "Admin", "adm")
            starter_u = await db.create_user(1001, "Ali <Tag>", "ali_u")
            uid = starter_u["id"]

            # ── 1) fail-closed builders with default empty allowed_features ──
            empty_main = str(keyboards_mod.main_menu_kb(True, False))
            assert "features" not in empty_main
            assert "storage" not in empty_main
            assert "ai:menu" not in empty_main
            assert "fwd_start" not in empty_main
            assert "sp:menu" not in empty_main
            assert "user_profile" in empty_main

            empty_feat = str(keyboards_mod.features_kb({"dice": True}))
            assert "dice" not in empty_feat and "banner" not in empty_feat

            empty_stor = str(keyboards_mod.storage_menu_kb())
            assert "anti_delete" not in empty_stor and "storage_monitor_menu" not in empty_stor

            empty_help = str(help_panel.help_markup("main", 1001))
            assert "hlp:fun:" not in empty_help and "hlp:spam:" not in empty_help

            # ── 2) User at Starter tier: UI filtering & Admin-only emoji_id hiding ──
            starter_allowed = await entitlements.get_effective_features(uid)
            assert "emoji_id" in starter_allowed  # even if tier allows emoji_id, non-admin cannot see it!
            assert "dice" in starter_allowed
            assert "spam" not in starter_allowed
            assert "banner" not in starter_allowed
            assert "ai_reply" not in starter_allowed
            assert "ai_prompt" not in starter_allowed

            # Raw constants in help_content stay untouched
            assert "اسپم" in help_content.SECTIONS["fun"]["text"]
            assert "بنر" in help_content.SECTIONS["banner"]["text"]
            assert ".ایموجی" not in dict(help_content.COMMANDS)

            # Non-admin .راهنما filters out disallowed sections & commands & admin-only emoji_id
            idx_user = help_content.text_index_for_user(starter_allowed, is_admin=False)
            assert "سرگرمی" in idx_user
            assert "بنر" not in idx_user
            assert "اسپم" not in idx_user
            assert ".ایموجی" not in idx_user
            cmd_sec_user = help_content.section_text_for_user("commands", starter_allowed, is_admin=False)
            assert ".ایموجی" not in cmd_sec_user
            assert ".اسپم" not in cmd_sec_user
            fun_sec_user = help_content.section_text_for_user("fun", starter_allowed, is_admin=False)
            assert ".تاس" in fun_sec_user and ".اسپم" not in fun_sec_user

            # Admin DOES see .ایموجی in filtered commands help
            admin_allowed = await entitlements.get_effective_features(admin_u["id"])
            cmd_sec_admin = help_content.section_text_for_user("commands", admin_allowed, is_admin=True)
            assert ".ایموجی" in cmd_sec_admin

            # Disallowed section/command search equals unknown command (None)
            assert help_content.resolve_section_for_user("بنر", starter_allowed, is_admin=False) is None
            assert help_content.resolve_section_for_user("banner", starter_allowed, is_admin=False) is None
            assert help_content.resolve_section_for_user("اسپم", starter_allowed, is_admin=False) is None
            assert help_content.resolve_section_for_user("fun", starter_allowed, is_admin=False) == "fun"

            # Help markup hides empty categories and disallowed sections
            hm_user = str(help_panel.help_markup("main", 1001, allowed_features=starter_allowed, is_admin=False))
            assert "hlp:fun:1001" in hm_user
            assert "hlp:banner:1001" not in hm_user
            assert "hlp:ai:1001" not in hm_user

            # Stale help nav callback -> alert + re-render filtered main
            q_hlp_stale = _FakeQuery("hlp:banner:1001", 1001)
            await help_panel.cb_help_nav(_make_update(1001, query=q_hlp_stale), _FakeContext())
            assert q_hlp_stale.answers[-1] == ("⛔ این بخش در دسترس نیست.", True)
            assert "hlp:banner:1001" not in str(q_hlp_stale.edits[-1][1])

            # Inline help filters by user + blocks unregistered
            iq_user = _FakeInlineQuery(1001, "help بنر")
            await help_panel.inline_help(_make_update(1001, inline_query=iq_user), _FakeContext())
            assert len(iq_user.results) == 1
            assert "بنر" not in iq_user.results[0].input_message_content.message_text

            iq_guest = _FakeInlineQuery(999999, "help")
            await help_panel.inline_help(_make_update(999999, inline_query=iq_guest), _FakeContext())
            assert iq_guest.results == []

            # Unknown user calling cmd_help degrades fail-closed without error
            guest_msg = _FakeMessage("/help")
            await help_panel.cmd_help(_make_update(999999, message=guest_msg), _FakeContext())
            assert len(guest_msg.replies) == 1
            assert "hlp:banner:" not in str(guest_msg.replies[0][1])

            # ── 3) Selfbot PanelPlugin filtering (.پنل / .راهنما / .روشن / .وضعیت / hints) ──
            p_client = _FakePanelClient()
            panel = PanelPlugin(p_client, uid)
            await panel.start()
            p_map = {fn.__name__: fn for fn, _ in p_client.handlers}
            fn_panel = p_map["panel_cmd"]
            fn_help = p_map["help_cmd"]
            fn_toggle = p_map["enable_cmd"]
            fn_status = p_map["status_cmd"]
            fn_off_hint = p_map["off_hint"]
            fn_ai_hint = p_map["ai_off_hint"]

            ev_p = _FakeSelfbotEvent(".پنل")
            await fn_panel(ev_p)
            assert "تاس" in ev_p.edits[-1]
            assert "اسپم" not in ev_p.edits[-1]
            assert "بنر" not in ev_p.edits[-1]
            assert ".ایموجی" not in ev_p.edits[-1]

            # Selfbot .راهنما بنر -> behaves identically to unknown command (not found + filtered main)
            ev_hs = _FakeSelfbotEvent(".راهنما بنر")
            await fn_help(ev_hs)
            assert "پیدا نشد" in ev_hs.edits[-1]
            assert ".تنظیم بنر" not in ev_hs.edits[-1]

            ev_hunk = _FakeSelfbotEvent(".راهنما بخش_ناشناخته")
            await fn_help(ev_hunk)
            assert "پیدا نشد" in ev_hunk.edits[-1]
            # Exact same index tail
            assert ev_hs.edits[-1].split("\n\n", 1)[1] == ev_hunk.edits[-1].split("\n\n", 1)[1]

            # .روشن بنر -> indistinguishable from unknown ("پیدا نشد")
            ev_on = _FakeSelfbotEvent(".روشن بنر")
            await fn_toggle(ev_on)
            assert "پیدا نشد" in ev_on.edits[-1]

            # .وضعیت -> only visible features
            ev_st = _FakeSelfbotEvent(".وضعیت")
            await fn_status(ev_st)
            assert "ضد حذف" not in ev_st.edits[-1]

            # Silent off_hint / ai_off_hint when auto_response / ai_reply disallowed
            ev_oh = _FakeSelfbotEvent("سلام دشمن")
            await fn_off_hint(ev_oh)
            assert not ev_oh.replies and not ev_oh.edits

            ev_ah = _FakeSelfbotEvent("سلام هوش")
            await fn_ai_hint(ev_ah)
            assert not ev_ah.replies and not ev_ah.edits

            # ── 4) Bot API stale callbacks & revoked mid-flow text guards ──
            await db.update_user(1001, plan="premium", plan_expires_at=calc_plan_expiry(30, None))
            await db.set_feature(uid, "banner", False)

            q_tog = _FakeQuery("toggle_banner", 1001)
            await handlers_mod.cb_toggle_feature(_make_update(1001, query=q_tog), _FakeContext())
            assert q_tog.answers[-1] == ("⛔ این بخش در دسترس نیست.", True)
            # DB must remain untouched
            feats_after = {f["feature_name"]: f["is_enabled"] for f in await db.get_features(uid)}
            assert feats_after.get("banner") is False

            q_stor = _FakeQuery("storage_anti_delete", 1001)
            await handlers_mod.cb_storage_feature(_make_update(1001, query=q_stor), _FakeContext())
            assert q_stor.answers[-1] == ("⛔ این بخش در دسترس نیست.", True)

            q_mon = _FakeQuery("mon_add", 1001)
            ctx_mon = _FakeContext()
            await handlers_mod.cb_mon_add(_make_update(1001, query=q_mon), ctx_mon)
            assert q_mon.answers[-1] == ("⛔ این بخش در دسترس نیست.", True)
            assert "awaiting_mon_source" not in ctx_mon.user_data

            # Text input revoked mid-flow
            ctx_st_txt = _FakeContext({"awaiting_storage_target": "anti_delete"})
            m_st = _FakeMessage("@mychan")
            await handlers_mod.handle_storage_target_input(_make_update(1001, message=m_st), ctx_st_txt)
            assert "awaiting_storage_target" not in ctx_st_txt.user_data
            assert "در دسترس نیست" in m_st.replies[-1][0]

            ctx_mon_txt = _FakeContext({"awaiting_mon_source": True, "mon_source_ref": "@src"})
            m_mon = _FakeMessage("@src")
            await handlers_mod.handle_mon_source_input(_make_update(1001, message=m_mon), ctx_mon_txt)
            assert "awaiting_mon_source" not in ctx_mon_txt.user_data
            assert "در دسترس نیست" in m_mon.replies[-1][0]

            # ai_panel / user_panel / special / forward / translate stale guards
            q_ai = _FakeQuery("ai:menu", 1001)
            ctx_ai = _FakeContext({"awaiting_ai_persona": True})
            await ai_panel.cb_ai(_make_update(1001, query=q_ai), ctx_ai, uid)
            assert q_ai.answers[-1] == ("⛔ این بخش در دسترس نیست.", True)
            assert "awaiting_ai_persona" not in ctx_ai.user_data

            m_ai = _FakeMessage("my persona")
            ctx_ai2 = _FakeContext({"awaiting_ai_persona": True})
            assert await ai_panel.handle_ai_text(_make_update(1001, message=m_ai), ctx_ai2, uid) is True
            assert "awaiting_ai_persona" not in ctx_ai2.user_data
            assert "در دسترس نیست" in m_ai.replies[-1][0]

            q_up = _FakeQuery("u:draft:123", 1001)
            await user_panel.cb_user(_make_update(1001, query=q_up), _FakeContext(), uid)
            assert q_up.answers[-1] == ("⛔ این بخش در دسترس نیست.", True)

            q_sp = _FakeQuery("sp:own", 1001)
            await special.route_special_callbacks(_make_update(1001, query=q_sp), _FakeContext())
            assert q_sp.answers[-1] == ("⛔ این بخش در دسترس نیست.", True)

            q_spm = _FakeQuery("sp:menu", 1001)
            await special.route_special_callbacks(_make_update(1001, query=q_spm), _FakeContext())
            assert "sp:own" not in str(q_spm.edits[-1][1]) and "sp:card:translate" in str(q_spm.edits[-1][1])

            q_fwd = _FakeQuery("fwd_start", 1001)
            await forward.cb_fwd_start(_make_update(1001, query=q_fwd), _FakeContext())
            assert q_fwd.answers[-1] == ("⛔ این بخش در دسترس نیست.", True)

            # Check special card hides forward & monitor when disallowed
            sp_card_only = str(special.special_card_kb(0, "ch", 0, 12, None, show_forward=False, show_monitor=False))
            assert "sp:f:" not in sp_card_only and "sp:m:" not in sp_card_only

            # Check translate callback blocked when translate is denied via override
            await db.set_user_feature_override(uid, "translate", "deny")
            tok_tr = tp_mod.cache_translation(1001, uid, "hello")
            q_tr = _FakeQuery(f"tr:fa:{tok_tr}:1001", 1001)
            await tp_mod.cb_translate_pick(_make_update(1001, query=q_tr), _FakeContext())
            assert q_tr.answers[-1] == ("⛔ این بخش در دسترس نیست.", True)

            # ── 5) Game-style «پروفایل من» (bot/user_profile.py) ──
            await loyalty.adjust_user_loyalty_points(uid, 7050)
            await loyalty.adjust_user_tokens(uid, 15)
            await loyalty.record_game_result(uid, "dice", won=True)
            await loyalty.record_game_result(uid, "dart", won=False)
            await loyalty.request_tier_upgrade(uid)
            cur_u = await db.get_user_by_db_id(uid)
            cur_summary = await loyalty.get_user_profile_summary(uid)
            pend_slug = cur_summary["pending_upgrade_to"]
            assert pend_slug == "active"
            pend_tier = await db.get_tier(pend_slug)
            entitlements.invalidate_all()

            q_prof = _FakeQuery("user_profile", 1001)
            ctx_prof = _FakeContext({"ae_input": {"kind": "stale"}})
            await user_profile.cb_user_profile(_make_update(1001, query=q_prof), ctx_prof)
            assert "ae_input" not in ctx_prof.user_data
            assert q_prof.answers[-1] == (None, False)
            prof_html, prof_kb, _ = q_prof.edits[-1]
            assert "پروفایل من" in prof_html
            assert html.escape("تست <A>") in prof_html
            assert "🎲 تاس" in prof_html and "🎯 دارت" in prof_html
            assert ".پرامپت" not in prof_html and ".ai" not in prof_html  # ai_prompt locked!
            # Check pending_upgrade_to shows title_fa, not raw English slug!
            assert pend_tier["title_fa"] in prof_html
            assert pend_slug not in prof_html
            assert "user_profile" in str(prof_kb) and "back_main" in str(prof_kb)

            # Unlock ai_prompt -> prompt costs now appear
            await db.set_user_feature_override(uid, "ai_prompt", "allow")
            q_prof_ai = _FakeQuery("user_profile", 1001)
            await user_profile.cb_user_profile(_make_update(1001, query=q_prof_ai), _FakeContext())
            assert "مصرف هر پرامپت" in q_prof_ai.edits[-1][0]

            # Not-modified BadRequest -> no crash + answer called
            q_same = _FakeQuery("user_profile", 1001, raise_not_modified=True)
            await user_profile.cb_user_profile(_make_update(1001, query=q_same), _FakeContext())
            assert q_same.answers[-1] in ((None, False), ("✅ اطلاعات به‌روز است.", False))

            # Missing user -> friendly alert, never touches loyalty
            q_missing = _FakeQuery("user_profile", 777777)
            await user_profile.cb_user_profile(_make_update(777777, query=q_missing), _FakeContext())
            assert q_missing.answers[-1] == ("ابتدا ربات را با /start راه‌اندازی کنید.", True)

            # ── 6) Unified PLANS pricing end-to-end subscription flow (ignores tier price_toman) ──
            await db.update_tier_config(cur_u["tier_slug"], price_toman=125000)
            q_sub = _FakeQuery("subscription", 1001)
            await sub_mod.cb_subscription(_make_update(1001, query=q_sub), _FakeContext())
            sub_txt, sub_kb_obj, _ = q_sub.edits[-1]
            p1_str = f"{PLANS['1m']['price']:,}"
            assert p1_str in sub_txt and p1_str in str(sub_kb_obj)
            assert "125,000" not in sub_txt
            assert f"{PLANS['3m']['price']:,}" in str(sub_kb_obj)

            q_buy = _FakeQuery("buyplan_1m", 1001)
            await sub_mod.cb_buy_plan(_make_update(1001, query=q_buy), _FakeContext())
            assert p1_str in q_buy.edits[-1][0]

            ctx_rcpt = _FakeContext()
            q_sr = _FakeQuery("sendreceipt_1m", 1001)
            await sub_mod.cb_send_receipt(_make_update(1001, query=q_sr), ctx_rcpt)
            assert p1_str in q_sr.edits[-1][0]
            assert ctx_rcpt.user_data["awaiting_receipt"] == "1m"

            msg_rcpt = _FakeMessage(photo=[SimpleNamespace(file_id="f123", file_size=1024)])
            await sub_mod.handle_receipt_photo(_make_update(1001, message=msg_rcpt), ctx_rcpt)
            assert p1_str in msg_rcpt.replies[-1][0]
            last_req = await db.get_last_request(uid)
            assert last_req["price"] == PLANS["1m"]["price"]
            assert len(ctx_rcpt.bot.sent_photos) == 1
            assert p1_str in ctx_rcpt.bot.sent_photos[0]["caption"]

            # ── 7) Legacy AI button split-brain fix (bot/admin.py) ──
            # Reset user 1001 ai_reply/ai_prompt overrides cleanly
            await db.set_user_feature_override(uid, "ai_reply", "inherit")
            await db.set_user_feature_override(uid, "ai_prompt", "inherit")

            q_adm_u = _FakeQuery(f"admin_user_{uid}", 42)
            await admin_mod.cb_admin_user(_make_update(42, query=q_adm_u), _FakeContext())
            assert "🔴" in str(q_adm_u.edits[-1][1])

            # Toggle ai_reply ON via legacy button -> override=allow + User.has_ai_access=True
            q_ai_on = _FakeQuery(f"admai_{uid}", 42)
            await admin_mod.cb_admin_ai_access(_make_update(42, query=q_ai_on), _FakeContext())
            assert q_ai_on.answers[-1][0] == "🟢 دسترسی AI فعال شد"
            assert await entitlements.is_feature_allowed(uid, "ai_reply") is True
            assert bool((await db.get_user_by_db_id(uid))["has_ai_access"]) is True

            # Toggle ai_reply OFF -> override=deny + User.has_ai_access=False
            q_ai_off = _FakeQuery(f"admai_{uid}", 42)
            await admin_mod.cb_admin_ai_access(_make_update(42, query=q_ai_off), _FakeContext())
            assert q_ai_off.answers[-1][0] == "🔴 دسترسی AI غیرفعال شد"
            assert await entitlements.is_feature_allowed(uid, "ai_reply") is False
            assert bool((await db.get_user_by_db_id(uid))["has_ai_access"]) is False

            # Global kill-switch disabled -> alert + refuses override
            await db.set_global_feature_flag("ai_prompt", False)
            q_glob = _FakeQuery(f"adm_ai_prompt:{uid}", 42)
            await admin_mod.cb_admin_ai_prompt_access(_make_update(42, query=q_glob), _FakeContext())
            assert q_glob.answers[-1] == ("⛔ این قابلیت توسط کلید سراسری خاموش است.", True)

            # Admin target -> alert + refuses override
            q_adm_tgt = _FakeQuery(f"admai_{admin_u['id']}", 42)
            await admin_mod.cb_admin_ai_access(_make_update(42, query=q_adm_tgt), _FakeContext())
            assert q_adm_tgt.answers[-1] == ("👑 ادمین همیشه به این قابلیت دسترسی دارد.", True)

    finally:
        await db.close_db()

    print("Phase 3B UI filtering, profile dashboard & tier pricing tests passed OK")


if __name__ == "__main__":
    asyncio.run(run_all())
