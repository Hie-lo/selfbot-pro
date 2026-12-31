"""
Phase 3A unit & integration tests:
  • Complete source/AST audit proving all 18 controllable features in core/feature_registry.py are guarded
  • Silent fail-closed behavior & instant live toggling without restart across command/incoming/background plugins
  • Strict .ai subcommand vs .ai <prompt> isolation across all entitlement combinations
  • End-to-end atomic prompt token economy in plugins/ai_prompt.py (pre-checks, text/image/voice costs,
    download/AI/CancelledError refunds, no-refund after AI success, admin zero-token non-minting)
  • ai_reply never consumes ai_tokens
"""

import asyncio
from io import BytesIO
import os
import re
import sys
import tempfile

from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.TemporaryDirectory()
_DB_FILE = os.path.join(_TMP.name, "test_runtime_entitlements.db")

os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_FILE.replace(os.sep, '/')}"

from telethon import events  # noqa: E402
from telethon.tl import types  # noqa: E402

from core import ai_providers, entitlements, loyalty, runtime  # noqa: E402
from core.ai_providers import MediaNotSupportedByAIError  # noqa: E402
from core.feature_registry import list_controllable_features  # noqa: E402
from database import db  # noqa: E402
from plugins.ai_prompt import AIPromptPlugin, _INFLIGHT, _PROMPT_RE  # noqa: E402
from plugins.ai_reply import AiReplyPlugin  # noqa: E402
from plugins.anti_delete import AntiDeletePlugin  # noqa: E402
from plugins.anti_edit import AntiEditPlugin  # noqa: E402
from plugins.banner import BannerPlugin  # noqa: E402
from plugins.base import _reset_entitlement_warning_state  # noqa: E402
from plugins.spam import SpamPlugin  # noqa: E402
from plugins.translate import TranslatePlugin  # noqa: E402
import plugins.spam as spam_mod  # noqa: E402


async def _reset_fresh_db():
    _reset_entitlement_warning_state()
    await db.close_db()
    if os.path.exists(_DB_FILE):
        os.remove(_DB_FILE)
    await db.init_db()


class _FakeClient:
    def __init__(self, my_id: int = 999):
        self.my_id = my_id
        self.handlers: list[tuple] = []
        self.sent: list[tuple] = []
        self.send_files: list[tuple] = []
        self.inline_queries: list = []
        self.downloads = 0
        self.download_payload: bytes | None = b"data"
        self.fail_extra_send = False
        self.banner_msg = None

    def add_event_handler(self, fn, ev):
        self.handlers.append((fn, ev))

    def remove_event_handler(self, fn, ev):
        pass

    async def get_me(self):
        return types.User(id=self.my_id, first_name="Owner", username="owner_u")

    async def get_entity(self, target):
        return types.User(id=int(target) if isinstance(target, int) else 555, first_name="Peer", username="peeru")

    async def get_input_entity(self, ref):
        return f"input:{ref}"

    async def send_message(self, chat_id, text="", **kwargs):
        if self.fail_extra_send:
            raise RuntimeError("send failed after ai")
        self.sent.append((chat_id, text, kwargs))
        return type("M", (), {"id": 100 + len(self.sent)})()

    async def send_file(self, chat_id, file, **kwargs):
        self.send_files.append((chat_id, file, kwargs))
        return type("M", (), {"id": 200 + len(self.send_files)})()

    async def get_messages(self, chat_id, ids=None):
        return self.banner_msg

    async def inline_query(self, peer, query, entity=None):
        self.inline_queries.append((peer, query, entity))
        return [type("R", (), {"click": lambda *_a, **_kw: asyncio.sleep(0)})()]

    async def download_media(self, reply, file=None):
        self.downloads += 1
        if self.download_payload is None:
            return None
        if file:
            with open(file, "wb") as f:
                f.write(self.download_payload)
            return file
        return None


class _FakeCmdEvent:
    def __init__(self, raw_text: str, *, pattern: str | re.Pattern | None = None, chat_id: int = 555, reply=None, out: bool = True, is_private: bool = True):
        self.out = out
        self.chat_id = chat_id
        self.raw_text = raw_text
        self.is_private = is_private
        self.is_reply = reply is not None
        self.reply_to_msg_id = 10 if reply is not None else None
        self._reply = reply
        self.message = type("Msg", (), {"id": 77, "text": raw_text, "raw_text": raw_text, "sender_id": 999, "media": None, "date": None})()
        self.edits: list[str] = []
        self.edit_kwargs: list[dict] = []
        self.deleted = False
        if isinstance(pattern, str):
            self.pattern_match = re.match(pattern, raw_text)
        elif pattern is not None:
            self.pattern_match = pattern.match(raw_text)
        else:
            self.pattern_match = None

    async def get_reply_message(self):
        return self._reply

    async def edit(self, text, **kwargs):
        self.edits.append(text)
        self.edit_kwargs.append(kwargs)

    async def delete(self):
        self.deleted = True


def test_all_19_features_guarded_in_plugins():
    from core.plugin_manager import _PLUGIN_IMPORTS
    cls_to_file = {cls_name: mod.replace(".", os.sep) + ".py" for mod, cls_name in _PLUGIN_IMPORTS.values()}
    plugin_key_to_file = {}
    for cls_name, (mod_path, _) in _PLUGIN_IMPORTS.items():
        fpath = os.path.join(ROOT, mod_path.replace(".", os.sep) + ".py")
        src = open(fpath, encoding="utf-8").read()
        m = re.search(r'name\s*=\s*"([^"]+)"', src)
        if m:
            plugin_key_to_file[m.group(1)] = (fpath, src)

    controllable = list_controllable_features()
    assert len(controllable) == 23
    for feat in controllable:
        assert feat.key in plugin_key_to_file, f"No plugin file found for {feat.key}"
        fpath, src = plugin_key_to_file[feat.key]
        has_guard = (
            f'_is_entitled("{feat.key}")' in src
            or f'_require_entitlement(event, "{feat.key}")' in src
            or f'_require_entitlement(event, \'{feat.key}\')' in src
            or (f'"{feat.key}"' in src and "require_entitlement_for_client" in src)
            or (f"'{feat.key}'" in src and "is_feature_allowed" in src)
        )
        assert has_guard, (
            f"Missing entitlement guard for {feat.key} in {fpath}"
        )
    print("  ✓ test_all_19_features_guarded_in_plugins (all 20 controllable keys verified)")


async def test_silent_fail_closed_and_instant_activation():
    await _reset_fresh_db()
    adm = await db.create_user(42, "Admin", "adm")
    usr = await db.create_user(6001, "Starter", "st")
    uid = usr["id"]
    aid = adm["id"]

    # 1) anti_delete: disallowed on starter -> silent; allow -> live immediately without restart!
    sb_ad = _FakeClient()
    ad = AntiDeletePlugin(sb_ad, uid)
    ad._delete_debounce_seconds = 0.0
    await ad.start()
    cache_h = next(fn for fn, ev in sb_ad.handlers if ev is events.NewMessage)
    del_h = next(fn for fn, ev in sb_ad.handlers if ev is events.MessageDeleted)

    ev_in = type("Ev", (), {"is_private": True, "chat_id": 111, "message": type("M", (), {"id": 1, "sender_id": 111, "text": "secret", "media": None, "date": None})()})()
    await cache_h(ev_in)
    assert 111 not in ad._cache
    await del_h(type("Del", (), {"chat_id": 111, "deleted_ids": [1], "is_private": True})())
    assert sb_ad.sent == []

    # Grant override live (NO plugin restart!)
    await db.set_user_feature_override(uid, "anti_delete", "allow")
    await cache_h(ev_in)
    assert 111 in ad._cache and 1 in ad._cache[111]
    await del_h(type("Del", (), {"chat_id": 111, "deleted_ids": [1], "is_private": True})())
    assert len(sb_ad.sent) == 1 and "secret" in sb_ad.sent[0][1]

    # Global kill-switch stops it silently again
    await db.set_global_feature_flag("anti_delete", False)
    sb_ad.sent.clear()
    await cache_h(type("Ev", (), {"is_private": True, "chat_id": 111, "message": type("M", (), {"id": 2, "sender_id": 111, "text": "x", "media": None, "date": None})()})())
    assert 2 not in ad._cache.get(111, {})

    # 2) anti_edit: starter -> silent; promote to loyal -> live immediately!
    sb_ae = _FakeClient()
    ae_plug = AntiEditPlugin(sb_ae, uid)
    await ae_plug.start()
    ae_cache = next(fn for fn, ev in sb_ae.handlers if ev is events.NewMessage)
    ae_edit = next(fn for fn, ev in sb_ae.handlers if ev is events.MessageEdited)

    ev_orig = type("Ev", (), {"is_private": True, "chat_id": 222, "message": type("M", (), {"id": 5, "sender_id": 222, "text": "before"})()})()
    await ae_cache(ev_orig)
    assert 222 not in ae_plug._originals

    await loyalty.set_user_tier_manual(uid, "loyal")
    await ae_cache(ev_orig)
    assert 222 in ae_plug._originals
    ev_ed = type("Ev", (), {"is_private": True, "chat_id": 222, "message": type("M", (), {"id": 5, "sender_id": 222, "text": "after"})()})()
    await ae_edit(ev_ed)
    assert len(sb_ae.sent) == 1 and "before" in sb_ae.sent[0][1]

    # 3) translate: tier 1 (starter) -> allowed when not point-locked; deny override -> inline lock warning (Phase 19A); allow -> works
    await db.set_global_feature_point_lock("translate", False)
    await db.update_user(6001, tier_slug="starter")
    runtime.bot_username = "helper_bot"
    sb_tr = _FakeClient()
    tr = TranslatePlugin(sb_tr, uid)
    await tr.start()
    tr_cmd = next(fn for fn, _ in sb_tr.handlers)
    ev_tr = _FakeCmdEvent(".ترجمه hello", pattern=r"^\.(?:ترجمه|tr)(?:\s+([\s\S]+))?$")
    await db.set_user_feature_override(uid, "translate", "deny")
    await tr_cmd(ev_tr)
    assert len(sb_tr.inline_queries) == 1 and sb_tr.inline_queries[0][1] == "lock:translate" and ev_tr.deleted is True

    sb_tr.inline_queries.clear()
    ev_tr_ok = _FakeCmdEvent(".ترجمه hello", pattern=r"^\.(?:ترجمه|tr)(?:\s+([\s\S]+))?$")
    await db.set_user_feature_override(uid, "translate", "inherit")
    await tr_cmd(ev_tr_ok)
    assert len(sb_tr.inline_queries) == 1 and str(sb_tr.inline_queries[0][1]).startswith("tr ") and ev_tr_ok.deleted is True

    # 4) spam: disallowed on starter -> inline lock warning & NO spam sent; allow -> sends; admin bypasses global kill
    orig_int = spam_mod.SEND_INTERVAL_SECONDS
    spam_mod.SEND_INTERVAL_SECONDS = 0
    try:
        sb_sp = _FakeClient()
        sp = SpamPlugin(sb_sp, uid)
        await sp.start()
        sp_cmd = sb_sp.handlers[0][0]
        ev_sp = _FakeCmdEvent(".اسپم 2 hi", pattern=r"^\.(?:اسپم|spam)\s+(\d+)\s+([\s\S]+)$")
        await sp_cmd(ev_sp)
        assert sb_sp.sent == [] and len(sb_sp.inline_queries) == 1 and sb_sp.inline_queries[0][1] == "lock:spam"

        await db.set_user_feature_override(uid, "spam", "allow")
        ev_sp_ok = _FakeCmdEvent(".اسپم 2 hi", pattern=r"^\.(?:اسپم|spam)\s+(\d+)\s+([\s\S]+)$")
        await sp_cmd(ev_sp_ok)
        assert ev_sp_ok.deleted is True and len(sb_sp.sent) == 2

        await db.set_global_feature_flag("spam", False)
        sb_adm = _FakeClient()
        sp_adm = SpamPlugin(sb_adm, aid)
        await sp_adm.start()
        ev_adm_sp = _FakeCmdEvent(".spam 2 ok", pattern=r"^\.(?:اسپم|spam)\s+(\d+)\s+([\s\S]+)$")
        await sb_adm.handlers[0][0](ev_adm_sp)
        assert len(sb_adm.sent) == 2  # Admin bypasses global kill-switch!
    finally:
        spam_mod.SEND_INTERVAL_SECONDS = orig_int

    # 5) banner: explicit commands show lock warning once per cooldown; _loop skips SILENTLY when killed globally & resumes
    sb_bn = _FakeClient()
    sb_bn.banner_msg = type("BM", (), {"media": None, "text": "promo"})()
    bn = BannerPlugin(sb_bn, uid)
    await bn.start()
    set_b, list_b, clr_b = [h[0] for h in sb_bn.handlers]

    ev_bn_set = _FakeCmdEvent(".تنظیم بنر 10", pattern=r"^\.تنظیم بنر\s+(\d+)$", reply=sb_bn.banner_msg)
    ev_bn_list = _FakeCmdEvent(".لیست بنر", pattern=r"^\.لیست بنر$")
    ev_bn_clr = _FakeCmdEvent(".پاکسازی بنر", pattern=r"^\.پاکسازی بنر$")
    for h_fn, ev in ((set_b, ev_bn_set), (list_b, ev_bn_list), (clr_b, ev_bn_clr)):
        await h_fn(ev)
        assert sb_bn.sent == []
    assert len(sb_bn.inline_queries) == 1 and sb_bn.inline_queries[0][1] == "lock:banner"

    # Test _loop dynamic kill-switch & resume
    await db.set_user_feature_override(uid, "banner", "allow")
    await db.set_global_feature_flag("banner", False)
    sleep_calls = 0
    orig_sleep = asyncio.sleep

    async def _fast_loop_sleep(_sec):
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls == 2:
            await db.set_global_feature_flag("banner", True)
        elif sleep_calls >= 3:
            raise asyncio.CancelledError()
        await orig_sleep(0)

    asyncio.sleep = _fast_loop_sleep
    try:
        try:
            await bn._loop(555, 10, 10)
        except asyncio.CancelledError:
            pass
    finally:
        asyncio.sleep = orig_sleep
    assert len(sb_bn.sent) == 1 and sb_bn.sent[0][1] == "promo"  # Skipped iteration 1 (OFF), sent iteration 2 (ON)!
    print("  ✓ test_silent_fail_closed_and_instant_activation")


async def test_ai_cross_isolation_and_zero_tokens_for_reply():
    await _reset_fresh_db()
    usr = await db.create_user(6002, "AiUser", "aiu")
    uid = usr["id"]
    await loyalty.adjust_user_tokens(uid, 5)

    orig_chat = ai_providers.chat
    orig_load = ai_providers.load_providers
    chat_calls = []

    async def _spy_chat(messages, **kwargs):
        chat_calls.append((messages, kwargs))
        return "پاسخ", "mock"

    ai_providers.load_providers = lambda _cfg=None: [ai_providers.Provider("m", "openai", "https://api.example.com/v1", "gpt", ["k"])]
    ai_providers.chat = _spy_chat

    try:
        sb = _FakeClient()
        ar = AiReplyPlugin(sb, uid)
        ap = AIPromptPlugin(sb, uid)
        await db.set_feature(uid, "ai_reply", True, {"draft_only": True, "quiet_hours": ""})
        await ar.start()
        await ap.start()

        ar_in = ar._handle_incoming
        ar_cmd = ar._on_command
        ap_cmd = ap._handlers[-1][0]

        # Case A: ai_reply=ON, ai_prompt=OFF -> .ai روشن works; .ai سلام silent on ap & 0 tokens
        await db.set_user_feature_override(uid, "ai_reply", "allow")
        await db.set_user_feature_override(uid, "ai_prompt", "deny")

        ev_on = _FakeCmdEvent(".ai روشن", pattern=r"^\.ai(?:\s+[\s\S]+)?$")
        await ar_cmd(ev_on)
        await ap_cmd(ev_on)
        assert await db.get_ai_profile(uid, 555) is not None  # ai_reply processed it!

        # Incoming message to ai_reply with 0 tokens NEVER deducts tokens
        await loyalty.adjust_user_tokens(uid, -5)
        assert (await db.get_user_by_id(uid))["ai_tokens"] == 0
        runtime.bot = None
        await ar_in(type("InEv", (), {"out": False, "is_private": True, "chat_id": 555, "sender_id": 555, "raw_text": "چطوری؟", "message": type("M", (), {"id": 3, "date": None})()})())
        assert len(chat_calls) == 1  # ai_reply answered via LLM cleanly
        assert (await db.get_user_by_id(uid))["ai_tokens"] == 0

        # .ai سلام while ai_prompt=OFF -> lock warning on ap (fallback edit since bot_username=None), 0 AI calls
        await loyalty.adjust_user_tokens(uid, 5)
        chat_calls.clear()
        runtime.bot_username = None
        ev_p = _FakeCmdEvent(".ai سلام", pattern=_PROMPT_RE)
        await ap_cmd(ev_p)
        assert chat_calls == [] and len(ev_p.edits) == 1 and "محدود" in ev_p.edits[-1]
        assert (await db.get_user_by_id(uid))["ai_tokens"] == 5

        # Case B: ai_reply=OFF, ai_prompt=ON -> .ai روشن shows lock warning once per cooldown, NEVER .ai وضعیت x4; .ai سلام works!
        await db.set_user_feature_override(uid, "ai_reply", "deny")
        await db.set_user_feature_override(uid, "ai_prompt", "allow")
        await db.upsert_ai_profile(uid, 888, enabled=False)

        sub_edits = []
        for sub_txt in (".ai روشن", ".ai خاموش", ".ai وضعیت", ".ai سرچ تست"):
            ev_sub = _FakeCmdEvent(sub_txt, pattern=_PROMPT_RE, chat_id=888)
            await ar_cmd(ev_sub)
            await ap_cmd(ev_sub)
            sub_edits.extend(ev_sub.edits)
            assert chat_calls == []
        assert len(sub_edits) == 1 and "محدود" in sub_edits[0]
        assert (await db.get_user_by_id(uid))["ai_tokens"] == 5

        # .ai سلام works now and costs 1 token
        ev_go = _FakeCmdEvent(".ai سلام", pattern=_PROMPT_RE, chat_id=888)
        await ap_cmd(ev_go)
        assert len(chat_calls) == 1 and "پاسخ" in ev_go.edits[-1]
        assert (await db.get_user_by_id(uid))["ai_tokens"] == 4
    finally:
        ai_providers.chat = orig_chat
        ai_providers.load_providers = orig_load
    print("  ✓ test_ai_cross_isolation_and_zero_tokens_for_reply")


async def test_ai_prompt_token_economy_and_refunds():
    await _reset_fresh_db()
    adm = await db.create_user(42, "Admin", "adm")
    usr = await db.create_user(6003, "TokUser", "toku")
    uid = usr["id"]
    aid = adm["id"]

    sb = _FakeClient()
    ap = AIPromptPlugin(sb, uid)
    await ap.start()
    cmd = sb.handlers[-1][0]

    sb_adm = _FakeClient(my_id=444)
    ap_adm = AIPromptPlugin(sb_adm, aid)
    await ap_adm.start()
    cmd_adm = sb_adm.handlers[-1][0]

    orig_chat = ai_providers.chat
    orig_load = ai_providers.load_providers
    providers_list = [ai_providers.Provider("m", "openai", "https://api.example.com/v1", "gpt", ["k"])]
    ai_providers.load_providers = lambda _cfg=None: providers_list

    mode = "ok"

    async def _behaving_chat(_msgs, **_kw):
        if mode == "ok":
            return "نتیجه", "m"
        if mode == "long":
            return "A" * 4500, "m"
        if mode == "empty":
            return "   ", "m"
        if mode == "media_err":
            raise MediaNotSupportedByAIError("ویس", "no audio")
        if mode == "boom":
            raise RuntimeError("upstream 500")
        if mode == "cancel":
            raise asyncio.CancelledError()
        return "ok", "m"

    ai_providers.chat = _behaving_chat

    try:
        # 1) Unauthorized user with 10 tokens -> lock warning, 0 deducted
        runtime.bot_username = None
        await loyalty.adjust_user_tokens(uid, 10)
        ev_no = _FakeCmdEvent(".ai سلام", pattern=_PROMPT_RE)
        await cmd(ev_no)
        assert len(ev_no.edits) == 1 and "🔒" in ev_no.edits[-1] and (await db.get_user_by_id(uid))["ai_tokens"] == 10

        # Authorize user, reset tokens to 0
        await db.set_user_feature_override(uid, "ai_prompt", "allow")
        await loyalty.adjust_user_tokens(uid, -10)

        # 2) Pre-checks BEFORE deduction (empty, inflight, video/sticker, oversize, no provider -> 0 tokens spent)
        await loyalty.adjust_user_tokens(uid, 5)
        ev_empty = _FakeCmdEvent(".پرامپت", pattern=_PROMPT_RE)
        await cmd(ev_empty)
        assert "نمونه" in ev_empty.edits[-1] and (await db.get_user_by_id(uid))["ai_tokens"] == 5

        _INFLIGHT.add(uid)
        ev_inf = _FakeCmdEvent(".پرامپت تست", pattern=_PROMPT_RE)
        await cmd(ev_inf)
        _INFLIGHT.discard(uid)
        assert "در حال پردازش" in ev_inf.edits[-1] and (await db.get_user_by_id(uid))["ai_tokens"] == 5

        vid_doc = types.Document(id=1, access_hash=1, file_reference=b"", date=None, mime_type="video/mp4", size=500, dc_id=1, attributes=[types.DocumentAttributeVideo(5, 100, 100)])
        rep_vid = type("R", (), {"raw_text": "", "media": types.MessageMediaDocument(document=vid_doc), "file": type("F", (), {"size": 500, "ext": ".mp4"})()})()
        ev_vid = _FakeCmdEvent(".ai ببین", pattern=_PROMPT_RE, reply=rep_vid)
        await cmd(ev_vid)
        assert "پشتیبانی نمی‌کند" in ev_vid.edits[-1] and sb.downloads == 0 and (await db.get_user_by_id(uid))["ai_tokens"] == 5

        rep_big = type("R", (), {"raw_text": "", "media": types.MessageMediaPhoto(photo=None), "file": type("F", (), {"size": 6 * 1024 * 1024, "ext": ".jpg"})()})()
        ev_big = _FakeCmdEvent(".ai ببین", pattern=_PROMPT_RE, reply=rep_big)
        await cmd(ev_big)
        assert "حجم فایل" in ev_big.edits[-1] and sb.downloads == 0 and (await db.get_user_by_id(uid))["ai_tokens"] == 5

        providers_list.clear()
        ev_nop = _FakeCmdEvent(".ai سلام", pattern=_PROMPT_RE)
        await cmd(ev_nop)
        assert "هیچ سرویس" in ev_nop.edits[-1] and (await db.get_user_by_id(uid))["ai_tokens"] == 5
        providers_list.append(ai_providers.Provider("m", "openai", "https://api.example.com/v1", "gpt", ["k"]))

        # 3) Insufficient tokens (balance=1 vs image cost=2) -> clear Persian error, 0 download
        await loyalty.adjust_user_tokens(uid, -4)  # balance == 1
        img_buf = BytesIO()
        Image.new("RGB", (32, 32), color="blue").save(img_buf, format="PNG")
        sb.download_payload = img_buf.getvalue()
        rep_img = type("R", (), {"raw_text": "", "media": types.MessageMediaPhoto(photo=None), "file": type("F", (), {"size": 200, "ext": ".png"})()})()
        ev_insuf = _FakeCmdEvent(".ai چیه", pattern=_PROMPT_RE, reply=rep_img)
        await cmd(ev_insuf)
        assert "توکن کافی" in ev_insuf.edits[-1] and "2" in ev_insuf.edits[-1] and "1" in ev_insuf.edits[-1]
        assert sb.downloads == 0 and (await db.get_user_by_id(uid))["ai_tokens"] == 1

        # 4) Exact costs: text(1), image(2), voice(2), custom text cost(4)
        await cmd(_FakeCmdEvent(".ai تستی", pattern=_PROMPT_RE))
        assert (await db.get_user_by_id(uid))["ai_tokens"] == 0

        await loyalty.adjust_user_tokens(uid, 10)
        await cmd(_FakeCmdEvent(".ai عکس", pattern=_PROMPT_RE, reply=rep_img))
        assert (await db.get_user_by_id(uid))["ai_tokens"] == 8  # 10 - 2

        voice_doc = types.Document(id=2, access_hash=1, file_reference=b"", date=None, mime_type="audio/ogg", size=100, dc_id=1, attributes=[types.DocumentAttributeAudio(2, voice=True)])
        rep_voice = type("R", (), {"raw_text": "", "media": types.MessageMediaDocument(document=voice_doc), "file": type("F", (), {"size": 100, "ext": ".ogg"})()})()
        sb.download_payload = b"OggS\x00"
        await cmd(_FakeCmdEvent(".ai صدا", pattern=_PROMPT_RE, reply=rep_voice))
        assert (await db.get_user_by_id(uid))["ai_tokens"] == 6  # 8 - 2

        await loyalty.set_loyalty_rule("prompt_cost_text", 4)
        await cmd(_FakeCmdEvent(".ai سفارشی", pattern=_PROMPT_RE))
        assert (await db.get_user_by_id(uid))["ai_tokens"] == 2  # 6 - 4

        # 5) Automatic refunds on download failure, AI error, empty AI, MediaNotSupportedByAIError, CancelledError
        await loyalty.set_loyalty_rule("prompt_cost_text", 1)
        await loyalty.adjust_user_tokens(uid, 8)  # balance == 10

        sb.download_payload = None
        await cmd(_FakeCmdEvent(".ai دانلود خراب", pattern=_PROMPT_RE, reply=rep_img))
        assert (await db.get_user_by_id(uid))["ai_tokens"] == 10  # 2 deducted then 2 refunded!

        mode = "boom"
        await cmd(_FakeCmdEvent(".ai خطا", pattern=_PROMPT_RE))
        assert (await db.get_user_by_id(uid))["ai_tokens"] == 10

        mode = "empty"
        await cmd(_FakeCmdEvent(".ai خالی", pattern=_PROMPT_RE))
        assert (await db.get_user_by_id(uid))["ai_tokens"] == 10

        mode = "media_err"
        sb.download_payload = b"OggS\x00"
        await cmd(_FakeCmdEvent(".ai ویس رد", pattern=_PROMPT_RE, reply=rep_voice))
        assert (await db.get_user_by_id(uid))["ai_tokens"] == 10

        mode = "cancel"
        try:
            await cmd(_FakeCmdEvent(".ai کنسل", pattern=_PROMPT_RE))
            raise AssertionError("CancelledError should propagate")
        except asyncio.CancelledError:
            pass
        assert (await db.get_user_by_id(uid))["ai_tokens"] == 10

        # 6) Valid AI answer + send failure -> NO refund (AI call succeeded!)
        mode = "long"
        sb.fail_extra_send = True
        await cmd(_FakeCmdEvent(".ai طولانی", pattern=_PROMPT_RE))
        assert (await db.get_user_by_id(uid))["ai_tokens"] == 9  # Stayed deducted!
        sb.fail_extra_send = False

        # 7) Admin with 0 tokens succeeds AND gets ZERO refund on AI failure
        assert (await db.get_user_by_id(aid))["ai_tokens"] == 0
        mode = "ok"
        ev_a = _FakeCmdEvent(".ai تست ادمین", pattern=_PROMPT_RE)
        await cmd_adm(ev_a)
        assert "نتیجه" in ev_a.edits[-1] and (await db.get_user_by_id(aid))["ai_tokens"] == 0

        mode = "boom"
        await cmd_adm(_FakeCmdEvent(".ai خطای ادمین", pattern=_PROMPT_RE))
        assert (await db.get_user_by_id(aid))["ai_tokens"] == 0  # NEVER minted tokens!
    finally:
        ai_providers.chat = orig_chat
        ai_providers.load_providers = orig_load
    print("  ✓ test_ai_prompt_token_economy_and_refunds")


async def _main():
    try:
        test_all_19_features_guarded_in_plugins()
        await test_silent_fail_closed_and_instant_activation()
        await test_ai_cross_isolation_and_zero_tokens_for_reply()
        await test_ai_prompt_token_economy_and_refunds()
        print("ALL PHASE 3A RUNTIME ENTITLEMENT TESTS PASSED")
    finally:
        await db.close_db()


if __name__ == "__main__":
    asyncio.run(_main())
