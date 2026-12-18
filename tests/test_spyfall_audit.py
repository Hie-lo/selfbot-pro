"""
Targeted Audit & Regression Tests for «جاسوس کیه؟» (Spyfall):
  1. 2-spy assignment always selects 2 distinct spies when players >= 5 (200 iterations).
  2. Small-lobby (< 5 players) clamp is surfaced clearly in lobby text, modal start alert, and playing card.
  3. All non-spies receive the identical shared location under concurrent reveals & double-start races,
     and stale Round-1 buttons never leak roles or overwrite Round-2 cards after rematch.
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.TemporaryDirectory()
_DB_FILE = os.path.join(_TMP.name, "test_spyfall_audit.db")

os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_DB_FILE.replace(os.sep, '/')}"

from bot import inline_games as ig_mod  # noqa: E402
from core.games_engine import PlayerInfo, SpyfallGame, clear_all_games, get_game_by_msg_key  # noqa: E402
from database import db  # noqa: E402


async def _reset_env():
    clear_all_games()
    await db.close_db()
    if os.path.exists(_DB_FILE):
        os.remove(_DB_FILE)
    await db.init_db()


def _mk_query(data: str, tg_id: int, *, first_name: str = "Player", imid: str = "imid_sp_audit"):
    answers: list[tuple[str, bool]] = []
    edits: list[tuple[str, object]] = []

    class _Q:
        def __init__(self):
            self.data = data
            self.from_user = SimpleNamespace(
                id=tg_id, first_name=first_name, last_name="", username=f"u{tg_id}", is_bot=False
            )
            self.inline_message_id = imid
            self.message = None

        async def answer(self, text="", show_alert=False, **_kw):
            answers.append((text, bool(show_alert)))

        async def edit_message_text(self, text, reply_markup=None, **_kw):
            edits.append((text, reply_markup))

    return _Q(), answers, edits


def _upd(q):
    return SimpleNamespace(callback_query=q)


def _ctx():
    return SimpleNamespace(user_data={})


def test_two_spies_always_assigns_two_distinct_spies_across_200_runs():
    for n_players in (5, 6, 7, 8):
        for seed_idx in range(50):
            players = [PlayerInfo(tg_id=100 + i, name=f"P{i}") for i in range(n_players)]
            g = SpyfallGame(
                game_id=f"sp{n_players}{seed_idx:03d}",
                msg_key="mk_multi",
                game_type="spyfall",
                host_db_id=1,
                host_tg_id=100,
                host_name="P0",
                created_at=1.0,
                last_activity_at=1.0,
                players=players,
                spy_count=2,
            )
            ok, msg = g.start_game()
            assert ok is True
            assert g.spy_fallback_notice is False
            assert len(g.spy_tg_ids) == 2
            assert g.spy_tg_id in g.spy_tg_ids

            spy_alerts = []
            citizen_locations = set()
            for p in players:
                a_ok, txt = g.get_secret_role_alert(p.tg_id)
                assert a_ok is True and len(txt) <= 190
                if p.tg_id in g.spy_tg_ids:
                    assert "۲ جاسوس" in txt
                    spy_alerts.append(p.tg_id)
                else:
                    assert p.tg_id not in g.roles_by_tg_id or len(g.roles_by_tg_id) == n_players - 2
                    first_line = txt.splitlines()[0]
                    assert first_line == f"📍 مکان مشترک: {g.location}"
                    citizen_locations.add(first_line)

            assert len(spy_alerts) == 2
            assert len(citizen_locations) == 1


def test_small_lobby_two_spy_clamp_is_explicitly_surfaced():
    async def run():
        await _reset_env()
        users = [await db.create_user(600 + i, f"User{i}", f"u60{i}") for i in range(4)]
        hid = users[0]["id"]
        mk = "imid_small_lobby"

        # Toggle to 2 spies while < 5 players -> clear notice in toast & lobby card
        q_opt, ans_opt, ed_opt = _mk_query(f"gm:sp:opt:{hid}", 600, first_name="User0", imid=mk)
        await ig_mod.cb_inline_games(_upd(q_opt), _ctx())
        assert "۵ بازیکن" in ans_opt[-1][0]
        assert "با کمتر از ۵ نفر، بازی با <b>۱ جاسوس</b> شروع می‌شود" in ed_opt[-1][0]

        for i in (1, 2):
            q_j, _, _ = _mk_query(f"gm:sp:j:{hid}", 600 + i, first_name=f"User{i}", imid=mk)
            await ig_mod.cb_inline_games(_upd(q_j), _ctx())

        # Start with 3 players -> modal alert (show_alert=True) + visible fallback notice on playing card
        q_st, ans_st, ed_st = _mk_query(f"gm:sp:s:{hid}", 600, first_name="User0", imid=mk)
        await ig_mod.cb_inline_games(_upd(q_st), _ctx())
        assert ans_st[-1][1] is True
        assert "کمتر از ۵ نفر" in ans_st[-1][0]
        assert "به‌جای ۲ جاسوس با <b>۱ جاسوس</b> شروع شد" in ed_st[-1][0]

        g = get_game_by_msg_key(mk)
        assert isinstance(g, SpyfallGame)
        assert len(g.spy_tg_ids) == 1 and g.spy_count == 2  # preserves preference for rematch

    asyncio.run(run())


def test_word_consistency_double_start_and_stale_button_protection():
    async def run():
        await _reset_env()
        users = [await db.create_user(700 + i, f"Gamer{i}", f"g70{i}") for i in range(5)]
        hid = users[0]["id"]
        mk = "imid_race_word"

        await ig_mod.cb_inline_games(_upd(_mk_query(f"gm:sp:opt:{hid}", 700, imid=mk)[0]), _ctx())
        for i in range(1, 5):
            await ig_mod.cb_inline_games(_upd(_mk_query(f"gm:sp:j:{hid}", 700 + i, imid=mk)[0]), _ctx())

        g1 = get_game_by_msg_key(mk)
        assert isinstance(g1, SpyfallGame)

        # Concurrent double-click on Start Game: only one succeeds, location never changes
        q_s1, ans_s1, _ = _mk_query(f"gm:sp:s:{hid}", 700, imid=mk)
        q_s2, ans_s2, _ = _mk_query(f"gm:sp:s:{hid}", 700, imid=mk)
        await asyncio.gather(
            ig_mod.cb_inline_games(_upd(q_s1), _ctx()),
            ig_mod.cb_inline_games(_upd(q_s2), _ctx()),
        )
        loc_round1 = g1.location
        assert bool(loc_round1)
        alerts = [ans_s1[-1], ans_s2[-1]]
        assert sum(1 for _t, sa in alerts if sa is True) == 1  # second start rejected cleanly
        assert g1.location == loc_round1

        # Concurrent role reveals across all players: every non-spy gets identical location line
        reveal_qs = [_mk_query(f"gm:sp:r:{g1.game_id}", 700 + i, imid=mk) for i in range(5)]
        await asyncio.gather(*(ig_mod.cb_inline_games(_upd(q), _ctx()) for q, _, _ in reveal_qs))
        non_spy_locs = set()
        for idx, (_q, ans, _) in enumerate(reveal_qs):
            txt, sa = ans[-1]
            assert sa is True and len(txt) <= 190
            uid = 700 + idx
            if uid not in g1.spy_tg_ids:
                assert "همه شهروندان همین مکان را دارند" in txt
                non_spy_locs.add(txt.splitlines()[0])
        assert non_spy_locs == {f"📍 مکان مشترک: {loc_round1}"}

        # Finish round 1 (at least 3 votes before host closes voting, then finish)
        await ig_mod.cb_inline_games(_upd(_mk_query(f"gm:sp:vo:{g1.game_id}", 700, imid=mk)[0]), _ctx())
        for voter_tg in (700, 701, 702):
            await ig_mod.cb_inline_games(_upd(_mk_query(f"gm:sp:v:{g1.game_id}:4", voter_tg, imid=mk)[0]), _ctx())
        await ig_mod.cb_inline_games(_upd(_mk_query(f"gm:sp:vf:{g1.game_id}", 700, imid=mk)[0]), _ctx())
        assert g1.phase == "finished"

        q_fin_r, ans_fin_r, _ = _mk_query(f"gm:sp:r:{g1.game_id}", 701, imid=mk)
        await ig_mod.cb_inline_games(_upd(q_fin_r), _ctx())
        assert "پایان رسیده" in ans_fin_r[-1][0] and ans_fin_r[-1][1] is True

        # Rematch -> round 2 starts with NEW game_id; stale round-1 button does NOT wipe round-2 card!
        old_gid = g1.game_id
        await ig_mod.cb_inline_games(_upd(_mk_query(f"gm:sp:rm:{old_gid}", 700, imid=mk)[0]), _ctx())
        for i in range(1, 5):
            await ig_mod.cb_inline_games(_upd(_mk_query(f"gm:sp:j:{hid}", 700 + i, imid=mk)[0]), _ctx())
        await ig_mod.cb_inline_games(_upd(_mk_query(f"gm:sp:s:{hid}", 700, imid=mk)[0]), _ctx())

        g2 = get_game_by_msg_key(mk)
        assert isinstance(g2, SpyfallGame) and g2.game_id != old_gid and g2.phase == "playing"
        assert len(g2.spy_tg_ids) == 2

        q_stale, ans_stale, edits_stale = _mk_query(f"gm:sp:r:{old_gid}", 701, imid=mk)
        await ig_mod.cb_inline_games(_upd(q_stale), _ctx())
        assert ans_stale[-1][1] is True and "پایان رسیده" in ans_stale[-1][0]
        assert edits_stale == []  # MUST NOT overwrite active Round 2 message!
        assert get_game_by_msg_key(mk) is g2

        # Round 2 reveal button returns Round 2's location consistently
        for uid in (700, 701, 702, 703, 704):
            if uid not in g2.spy_tg_ids:
                q_r2, ans_r2, _ = _mk_query(f"gm:sp:r:{g2.game_id}", uid, imid=mk)
                await ig_mod.cb_inline_games(_upd(q_r2), _ctx())
                assert ans_r2[-1][0].splitlines()[0] == f"📍 مکان مشترک: {g2.location}"

    asyncio.run(run())
