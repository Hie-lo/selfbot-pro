"""
تست‌های جامع فاز ۲۱:
  ۱. اسم فامیل: دسته «غذا» (بدون «میوه») و ۲۶ حرف شامل «ط»
  ۲. پنل ادمین: دکمه مستقیم `ae:econ` کنار `ae:rst:all:adm`
  ۳. پنالتی شرطی: نمایش جداگانه `بازیکن اول` / `بازیکن دوم` با `⚽ | 🧤` فقط در جریان/پایان بازی
  ۴. سکوت کاربر: دکمه `🔊 حذف سکوت` (`mute:del:<chat>:<target>`) روی اعلان پی‌وی + همگام‌سازی فوری DB و RAM
  ۵. بازچینی منوها (`🎯 ماموریت‌ها` در منوی اصلی، `🔌 قطع اکانت` در پروفایل، `📥 فوروارد محتوا` در ویژه، `📂 مسیر ذخیره`) + کارت‌های هوشمند `sp:card:<key>`
  ۶. پاکسازی کامل راهنمای کاربر عادی از `.وضعیت` و عبارات سرور/ادمین + بهداشت HTML/RTL
  ۷. منوی ۲دسته‌ای اینلاین بازی‌ها (`help_quick` + `hub_classic` + `hub_betting`) + فیلترهای `عادی` / `شرطی` + تبدیل درجا `gm:hp:*`
"""

from __future__ import annotations

import os
import tempfile
from types import SimpleNamespace

import pytest

_TMP_DIR = tempfile.mkdtemp(prefix="selfbot_phase21_")
_DB_FILE = os.path.join(_TMP_DIR, "test_phase21.db")
os.environ.setdefault("DATABASE_URL", f"sqlite+aiosqlite:///{_DB_FILE}")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("SESSION_SECRET_KEY", "test_secret_key_for_ci_32_bytes_min")

from bot import handlers as h_mod  # noqa: E402
from bot import help_content as H  # noqa: E402
from bot import inline_games as ig_mod  # noqa: E402
from bot import keyboards as kb_mod  # noqa: E402
from bot import special as sp_mod  # noqa: E402
from bot import user_profile as up_mod  # noqa: E402
from core import economy_settings as eco_set  # noqa: E402
from core import entitlements as ent_mod  # noqa: E402
from core import feature_registry as FR  # noqa: E402
from core import games_engine as ge  # noqa: E402
from core import plugin_manager as pm  # noqa: E402
from core import runtime  # noqa: E402
from database import db  # noqa: E402
from plugins.mute_user import MuteUserPlugin  # noqa: E402
from tests.test_ui_hygiene_phase17 import (  # noqa: E402
    _assert_rtl_safe,
    _assert_valid_telegram_html,
)

FORBIDDEN_BIDI_L = ("ℹ️", "🆔", "🆘", "🆓", "🅰️")


def _assert_hygiene(text: str, kb=None, label: str = "ui") -> None:
    _assert_valid_telegram_html(text, label)
    _assert_rtl_safe(text, label)
    assert len(text) < 4000
    for em in FORBIDDEN_BIDI_L:
        assert em not in text, f"{label}: forbidden BiDi-L emoji {em!r}"
    if kb is not None:
        for row in getattr(kb, "inline_keyboard", []):
            for b in row:
                for em in FORBIDDEN_BIDI_L:
                    assert em not in (b.text or "")
                if getattr(b, "callback_data", None):
                    assert len(b.callback_data.encode("utf-8")) <= 64


async def _reset_db() -> None:
    ge.clear_all_games()
    pm._active_plugins.clear()
    await db.close_db()
    db_url = os.environ.get("DATABASE_URL", "")
    path_part = db_url.replace("sqlite+aiosqlite:///", "") if db_url.startswith("sqlite+aiosqlite:///") else _DB_FILE
    for p in (path_part, f"{path_part}-wal", f"{path_part}-shm"):
        if p and os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass
    await db.init_db()
    runtime.bot_username = "selfer_pro_bot"


class _FakeQuery:
    def __init__(self, data: str, tg_id: int, *, first_name: str = "کاربر", imid: str = "imid-21") -> None:
        self.data = data
        self.from_user = SimpleNamespace(
            id=tg_id,
            first_name=first_name,
            last_name="",
            username=f"u{tg_id}",
            is_bot=False,
        )
        self.inline_message_id = imid
        self.message = SimpleNamespace(chat_id=tg_id, message_id=77)
        self.answers: list[tuple[str, bool]] = []
        self.edits: list[tuple[str, object]] = []

    async def answer(self, text: str = "", show_alert: bool = False):
        self.answers.append((text or "", bool(show_alert)))

    async def edit_message_text(self, text: str, reply_markup=None, parse_mode=None, **kwargs):
        self.edits.append((text, reply_markup))


class _FakeIQ:
    def __init__(self, query: str, tg_id: int, first_name: str = "کاربر") -> None:
        self.query = query
        self.from_user = SimpleNamespace(
            id=tg_id, first_name=first_name, last_name="", username=f"u{tg_id}", is_bot=False
        )
        self.results = None

    async def answer(self, results, **kwargs):
        self.results = list(results)


def test_esm_famil_food_letter_ta_and_admin_econ_button() -> None:
    assert ge.ESM_FAMIL_CATEGORIES == (
        ("name", "اسم"),
        ("family", "فامیل"),
        ("city", "شهر"),
        ("food", "غذا"),
        ("animal", "حیوان"),
        ("object", "اشیا"),
    )
    assert len(ge.ESM_FAMIL_LETTERS) == 26
    assert "ط" in ge.ESM_FAMIL_LETTERS
    ok_ta, w_ta, _ = ge.validate_esm_word("طوطی", "ط")
    assert ok_ta and w_ta == "طوطی"

    # Zero "میوه" anywhere in games_engine / inline_games / help_content
    for mod_path in ("core/games_engine.py", "bot/inline_games.py", "bot/help_content.py"):
        src = open(mod_path, encoding="utf-8").read()
        assert "میوه" not in src, f"Found stale میوه in {mod_path}"

    adm_kb = kb_mod.admin_menu_kb()
    adm_cbs = [b.callback_data for row in adm_kb.inline_keyboard for b in row]
    assert "ae:econ" in adm_cbs and "ae:rst:all:adm" in adm_cbs


def test_penalty_ui_overhaul_lobby_playing_and_finished() -> None:
    g = ge.PenaltyGame.create_lobby(session_id=10, host_user_id=101, host_name="Ali<1> & Co", stake=25, now_mono=0.0)
    t_lobby, kb_lobby = ig_mod.render_penalty_card(g)
    _assert_hygiene(t_lobby, kb_lobby, "penalty_lobby")
    assert "بازیکن اول" not in t_lobby and "بازیکن دوم" not in t_lobby

    g.join(202, "رضا & <b>Test</b>", now_mono=1.0)
    g.start(now_mono=1.5)
    g.kicks = [
        (0, 101, 202, "l", "r", True),
        (1, 202, 101, "c", "c", False),
        (2, 101, 202, "r", "r", False),
    ]
    g.score = [1, 0]
    g.kick_idx = 3
    t_play, kb_play = ig_mod.render_penalty_card(g)
    _assert_hygiene(t_play, kb_play, "penalty_playing")
    assert "بازیکن اول" in t_play and "بازیکن دوم" in t_play
    assert "⚽ | 🧤" in t_play
    assert "نتیجه:" in t_play and "آخرین ضربه" in t_play

    g.finished = True
    g.winner_id = 101
    g.result = "win"
    t_fin, kb_fin = ig_mod.render_penalty_card(g, winner_balance=500, net_payout=45, rake_burned=5)
    _assert_hygiene(t_fin, kb_fin, "penalty_finished")
    assert "بازیکن اول" in t_fin and "بازیکن دوم" in t_fin and "⚽ | 🧤" in t_fin


@pytest.mark.asyncio
async def test_mute_bot_pv_unmute_button_db_and_live_ram_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    await _reset_db()
    u_owner = await db.create_user(6001, "Owner", "own6001")
    await db.create_user(6002, "Stranger", "str6002")
    uid = int(u_owner["id"])
    await db.update_user(6001, tier_slug="active")
    await db.set_global_feature_point_lock("mute_user", False, 0)
    ent_mod.invalidate_all()

    class _FakeTeleClient:
        def add_event_handler(self, *_a, **_kw):
            pass

        async def get_me(self):
            return SimpleNamespace(id=6001)

        async def get_permissions(self, *_a, **_kw):
            return SimpleNamespace(is_creator=True, delete_messages=True)

        async def get_entity(self, target):
            return SimpleNamespace(id=777001, first_name="تست", username="target_u")

        async def send_message(self, *_a, **_kw):
            raise AssertionError("Telethon send_message must not receive Bot API reply_markup fallback here")

    plugin = MuteUserPlugin(_FakeTeleClient(), user_id=uid)
    plugin._loaded = True
    pm._active_plugins[uid] = {"mute_user": plugin}

    pv_sent: list[tuple[int, str, object]] = []

    async def _fake_notify(tg_id: int, text: str, **kwargs):
        pv_sent.append((tg_id, text, kwargs.get("reply_markup")))
        return True

    monkeypatch.setattr(runtime, "notify_user", _fake_notify)

    deleted_ev = []

    class _MuteEv:
        out = True
        is_private = False
        chat_id = -100999888
        pattern_match = SimpleNamespace(group=lambda _i: "@target_u")
        chat = SimpleNamespace(title="گروه تست")

        async def delete(self):
            deleted_ev.append(True)

    await plugin._on_command(_MuteEv())
    assert pv_sent and pv_sent[-1][0] == 6001
    unmute_kb = pv_sent[-1][2]
    cb_data = unmute_kb.inline_keyboard[0][0].callback_data
    assert cb_data == f"mute:del:-100999888:777001"
    assert (-100999888, 777001) in plugin._muted_pairs

    # Saved Messages fallback NEVER passes reply_markup to Telethon
    saved_edits = []

    class _SavedEv:
        out = True
        is_private = True
        chat_id = 6001

        async def edit(self, text, **kwargs):
            assert "reply_markup" not in kwargs
            saved_edits.append(text)

    await plugin._deliver_notice(_SavedEv(), "test", reply_markup=unmute_kb)
    assert saved_edits == ["test"]

    # Non-owner (6002) cannot delete 6001's mute!
    q_other = _FakeQuery(cb_data, 6002)
    await h_mod.cb_mute_unmute(SimpleNamespace(callback_query=q_other), SimpleNamespace())
    assert (-100999888, 777001) in plugin._muted_pairs

    # Owner (6001) unmutes EVEN IF subscription/entitlement expired
    q_own = _FakeQuery(cb_data, 6001)
    await h_mod.cb_mute_unmute(SimpleNamespace(callback_query=q_own), SimpleNamespace())
    assert (-100999888, 777001) not in plugin._muted_pairs
    assert await db.list_muted_users(uid) == []
    assert "لغو شد" in q_own.edits[-1][0]
    assert q_own.answers[-1][0] == "🔊 سکوت این کاربر حذف شد."

    # Idempotent repeat click
    q_rep = _FakeQuery(cb_data, 6001)
    await h_mod.cb_mute_unmute(SimpleNamespace(callback_query=q_rep), SimpleNamespace())
    assert q_rep.answers[-1][1] is True


@pytest.mark.asyncio
async def test_menu_reorg_and_smart_special_cards() -> None:
    await _reset_db()
    u = await db.create_user(6101, "منو", "m6101")
    uid = int(u["id"])

    # main_menu_kb shared buttons for both has_account True & False
    for has_acc in (True, False):
        mk = kb_mod.main_menu_kb(
            has_acc,
            False,
            allowed_features={"panel", "translate", "anti_delete"},
            claimable_missions=2,
            missions_enabled=True,
        )
        cbs = [b.callback_data for row in mk.inline_keyboard for b in row]
        lbls = {b.callback_data: b.text for row in mk.inline_keyboard for b in row}
        assert "up:missions" in cbs and lbls["up:missions"] == "🎯 ماموریت‌ها (2)"
        assert "disconnect" not in cbs and "fwd_start" not in cbs
        if has_acc:
            assert lbls["storage"] == "📂 مسیر ذخیره"
            assert "sp:menu" in cbs  # visible without user_info!

    mk_nomis = kb_mod.main_menu_kb(True, False, allowed_features={"panel"}, missions_enabled=False)
    assert "up:missions" not in [b.callback_data for row in mk_nomis.inline_keyboard for b in row]

    # profile_kb has disconnect ONLY when has_account=True
    assert "disconnect" in [b.callback_data for row in up_mod.profile_kb(has_account=True).inline_keyboard for b in row]
    assert "disconnect" not in [b.callback_data for row in up_mod.profile_kb(has_account=False).inline_keyboard for b in row]

    # cb_special opens sp:menu even WITHOUT user_info, while sp:own remains denied
    await db.set_user_feature_override(uid, "user_info", "deny")
    ctx = SimpleNamespace(user_data={})
    q_menu = _FakeQuery("sp:menu", 6101)
    await sp_mod.route_special_callbacks(SimpleNamespace(callback_query=q_menu, effective_user=q_menu.from_user), ctx)
    menu_cbs = [b.callback_data for row in q_menu.edits[-1][1].inline_keyboard for b in row]
    assert "sp:own" not in menu_cbs and "sp:card:translate" in menu_cbs and "sp:card:reminder" in menu_cbs

    q_own = _FakeQuery("sp:own", 6101)
    await sp_mod.route_special_callbacks(SimpleNamespace(callback_query=q_own, effective_user=q_own.from_user), ctx)
    assert q_own.answers[-1] == ("⛔ این بخش در دسترس نیست.", True)

    # Smart card for point_locked mute_user: shows up:shop, NO dead hlp:mute:0!
    await db.update_user(6101, tier_slug="active")  # L2 so mute_user is tier-unlocked, then point-lock it
    await db.set_global_feature_point_lock("mute_user", True, 450)
    ent_mod.invalidate_all()
    q_card_locked = _FakeQuery("sp:card:mute_user", 6101)
    await sp_mod.route_special_callbacks(
        SimpleNamespace(callback_query=q_card_locked, effective_user=q_card_locked.from_user), ctx
    )
    txt_l, kb_l = q_card_locked.edits[-1]
    _assert_hygiene(txt_l, kb_l, "sp_card_locked")
    cbs_l = [b.callback_data for row in kb_l.inline_keyboard for b in row]
    assert "up:shop" in cbs_l and "hlp:mute:0" not in cbs_l

    # Unlock mute_user -> smart card shows valid hlp:mute:0
    await db.set_global_feature_point_lock("mute_user", False, 0)
    ent_mod.invalidate_all()
    q_card_ok = _FakeQuery("sp:card:mute_user", 6101)
    await sp_mod.route_special_callbacks(
        SimpleNamespace(callback_query=q_card_ok, effective_user=q_card_ok.from_user), ctx
    )
    txt_ok, kb_ok = q_card_ok.edits[-1]
    _assert_hygiene(txt_ok, kb_ok, "sp_card_active")
    cbs_ok = [b.callback_data for row in kb_ok.inline_keyboard for b in row]
    assert "hlp:mute:0" in cbs_ok


def test_help_cleanup_hides_status_and_leaks_and_passes_rtl() -> None:
    public_all = frozenset(k for k in FR.FEATURES if k != "emoji_id")
    for sec in H.SECTIONS:
        txt = H.section_text_for_user(sec, public_all, is_admin=False)
        _assert_hygiene(txt, label=f"help_user_{sec}")
        for forbidden in (".وضعیت", ".ایموجی", "RAM", "CPU", ".env", "SQLite", "Telethon", "سرور", "کلاینت"):
            assert forbidden not in txt, f"Leak {forbidden!r} in user section {sec!r}"
        txt_adm = H.section_text_for_user(sec, frozenset(FR.FEATURES), is_admin=True)
        _assert_hygiene(txt_adm, label=f"help_admin_{sec}")

    assert ".وضعیت" in H.section_text_for_user("mgmt", frozenset(FR.FEATURES), is_admin=True)
    assert len(H.section_text_for_user("commands", public_all, is_admin=False)) < 4000
    assert len(H.section_text_for_user("commands", frozenset(FR.FEATURES), is_admin=True)) < 4000


@pytest.mark.asyncio
async def test_two_category_inline_games_hub_filters_and_in_place_transform() -> None:
    await _reset_db()
    u = await db.create_user(6201, "Gamer", "g6201")
    uid = int(u["id"])
    ctx = SimpleNamespace(bot=SimpleNamespace(username="selfer_pro_bot"))

    # Empty popup -> 3 items: help_quick, hub_classic, hub_betting
    iq_empty = _FakeIQ("", 6201, "Gamer")
    await ig_mod.inline_popup_launcher(SimpleNamespace(inline_query=iq_empty), ctx)
    assert [r.id for r in iq_empty.results] == ["help_quick", "hub_classic", "hub_betting"]
    for r in iq_empty.results:
        assert len(r.id.encode("utf-8")) <= 64
        if r.reply_markup:
            for row in r.reply_markup.inline_keyboard:
                for b in row:
                    if b.callback_data:
                        assert len(b.callback_data.encode("utf-8")) <= 64

    # Keyword filters: "عادی" -> 6 classic; "شرطی" -> 6 betting
    iq_cls = _FakeIQ("عادی", 6201, "Gamer")
    await ig_mod.inline_game_query(SimpleNamespace(inline_query=iq_cls), ctx)
    assert len(iq_cls.results) == 6
    assert {r.id for r in iq_cls.results} == {
        f"gm-sp-{uid}", f"gm-td-{uid}", f"gm-c4-{uid}", f"gm-rp-{uid}", f"gm-mnf-{uid}", f"gm-ef-{uid}"
    }

    # Disable Blackjack only -> omitted from "شرطی"
    await eco_set.set_economy_setting("bet_game_blackjack_enabled", 0)
    iq_bet5 = _FakeIQ("شرطی", 6201, "Gamer")
    await ig_mod.inline_game_query(SimpleNamespace(inline_query=iq_bet5), ctx)
    assert len(iq_bet5.results) == 5 and f"gm-bj-{uid}" not in {r.id for r in iq_bet5.results}

    # In-place transform: gm:hp:ef:{host}, gm:hp:bj:{host} disabled toast, switch hubs & close
    q_nonhost = _FakeQuery("gm:hp:ef:6201", 9999)
    await ig_mod.cb_inline_games(SimpleNamespace(callback_query=q_nonhost), ctx)
    assert q_nonhost.answers[-1][1] is True and not q_nonhost.edits

    q_ef = _FakeQuery("gm:hp:ef:6201", 6201)
    await ig_mod.cb_inline_games(SimpleNamespace(callback_query=q_ef), ctx)
    assert "اسم فامیل" in q_ef.edits[-1][0]

    q_bj_off = _FakeQuery("gm:hp:bj:6201", 6201)
    await ig_mod.cb_inline_games(SimpleNamespace(callback_query=q_bj_off), ctx)
    assert q_bj_off.answers[-1] == (ig_mod._BET_GAME_DISABLED_TOAST, True)

    q_to_bet = _FakeQuery("gm:hp:bet:6201", 6201)
    await ig_mod.cb_inline_games(SimpleNamespace(callback_query=q_to_bet), ctx)
    assert "بازی‌های شرطی" in q_to_bet.edits[-1][0]

    q_to_cls = _FakeQuery("gm:hp:cls:6201", 6201)
    await ig_mod.cb_inline_games(SimpleNamespace(callback_query=q_to_cls), ctx)
    assert "بازی‌های عادی" in q_to_cls.edits[-1][0]

    q_close = _FakeQuery("gm:hp:x:6201", 6201)
    await ig_mod.cb_inline_games(SimpleNamespace(callback_query=q_close), ctx)
    assert "بسته شد" in q_close.edits[-1][0]

    # Disable ALL betting games -> empty popup drops hub_betting (len == 2), "شرطی" returns 1 notice article
    for k in (
        "bet_game_mines_enabled",
        "bet_game_hilo_enabled",
        "bet_game_bridge_enabled",
        "bet_game_penalty_enabled",
        "bet_game_roulette_enabled",
        "bet_game_dice_enabled",
    ):
        await eco_set.set_economy_setting(k, 0)

    iq_no_bet = _FakeIQ("", 6201, "Gamer")
    await ig_mod.inline_popup_launcher(SimpleNamespace(inline_query=iq_no_bet), ctx)
    assert [r.id for r in iq_no_bet.results] == ["help_quick", "hub_classic"]

    iq_bet_off = _FakeIQ("شرطی", 6201, "Gamer")
    await ig_mod.inline_game_query(SimpleNamespace(inline_query=iq_bet_off), ctx)
    assert len(iq_bet_off.results) == 1 and iq_bet_off.results[0].id == "gm-bet-disabled"

    # Denied inline_games -> empty popup keeps only help article (len == 1)
    await db.set_user_feature_override(uid, "inline_games", "deny")
    iq_deny = _FakeIQ("", 6201, "Gamer")
    await ig_mod.inline_popup_launcher(SimpleNamespace(inline_query=iq_deny), ctx)
    assert len(iq_deny.results) == 1
