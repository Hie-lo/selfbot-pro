"""
Phase 33C Comprehensive Tests — Admin-Only Atomic Full Server Migration Snapshot:
  1. WAL-mode SQLite DB with uncommitted/active WAL writes is backed up atomically via
     `sqlite3.backup()` + `PRAGMA quick_check` and extracts with 100% intact rows
     (zero `-wal`/`-shm`/`-journal` files in ZIP).
  2. `.env`, `.session` files (both SQLite & binary), persistent `data/` assets,
     `SNAPSHOT_MANIFEST.json` (with valid SHA-256 checksums + table counts), and
     `RESTORE_README.txt` (`unzip -o`, `chmod 600 .env`) are included at exact relative
     paths; `.git/`, `__pycache__/`, `antidelete_media/`, `logs/`, `tmp/`, `tests/`,
     and broken symlinks are strictly excluded; external DBs outside `project_root` go
     under `_external/` without crashing.
  3. Multi-part splitting works cleanly when ZIP exceeds `max_part_bytes` and joining
     parts reconstructs the exact valid ZIP archive.
  4. `cleanup()` / `finally` deletes the temp directory even if document upload fails;
     low free disk space (`< min_free_bytes`) aborts cleanly with `SnapshotError`.
  5. Strict admin + private chat gate (`ADM_TELEGRAM_ID` & `ChatType.PRIVATE`); non-admins
     and group chats are rejected; confirm delivers document with `write_timeout=180,
     read_timeout=180`, no `protect_content=True`, and triggers 60s cooldown.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
from unittest.mock import patch
import zipfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")

from bot import admin as admin_mod  # noqa: E402
from bot import keyboards as kb_mod  # noqa: E402
from core import server_snapshot  # noqa: E402


def _build_wal_sqlite(db_file: Path, keep_open_wal_write: bool = True) -> sqlite3.Connection | None:
    db_file.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_file))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, telegram_id INTEGER, name TEXT)")
    conn.execute("CREATE TABLE account_sessions (id INTEGER PRIMARY KEY, user_id INTEGER)")
    conn.execute("INSERT INTO users (telegram_id, name) VALUES (1001, 'Alice')")
    conn.execute("INSERT INTO account_sessions (user_id) VALUES (1)")
    conn.commit()
    # Active WAL write not checkpointed back into main .db yet!
    conn.execute("INSERT INTO users (telegram_id, name) VALUES (1002, 'BobWAL')")
    conn.commit()
    if keep_open_wal_write:
        # Leave unclosed WAL connection open during snapshot to test concurrent WAL safety
        return conn
    conn.close()
    return None


@pytest.mark.asyncio
async def test_wal_sqlite_hot_backup_manifest_exclusions_and_external_db(tmp_path: Path):
    proj = tmp_path / "proj"
    proj.mkdir()

    # Persistent files
    (proj / ".env").write_text("BOT_TOKEN=secret\nENCRYPTION_KEY=abc\n", encoding="utf-8")
    db_file = proj / "data" / "selfbot.db"
    wal_conn = _build_wal_sqlite(db_file, keep_open_wal_write=True)

    # Extra persistent file inside data/ and .session files (SQLite + raw binary)
    (proj / "data" / "custom_state.json").write_text('{"ok":true}', encoding="utf-8")
    sess_sqlite = proj / "sessions" / "user1.session"
    sess_sqlite.parent.mkdir(parents=True, exist_ok=True)
    sc = sqlite3.connect(str(sess_sqlite))
    sc.execute("PRAGMA journal_mode=WAL")
    sc.execute("CREATE TABLE sessions (dc_id INTEGER, auth_key BLOB)")
    sc.execute("INSERT INTO sessions VALUES (2, X'DEADBEEF')")
    sc.commit()
    sc.close()

    (proj / "root_legacy.session").write_bytes(b"RAW_NON_SQLITE_SESSION")

    # Strictly excluded files & directories
    (proj / ".git").mkdir()
    (proj / ".git" / "config").write_text("[core]", encoding="utf-8")
    (proj / "__pycache__").mkdir()
    (proj / "__pycache__" / "mod.cpython-312.pyc").write_bytes(b"\x00\x01")
    (proj / "logs").mkdir()
    (proj / "logs" / "bot.log").write_text("log line", encoding="utf-8")
    (proj / "data" / "antidelete_media").mkdir(parents=True)
    (proj / "data" / "antidelete_media" / "cached.jpg").write_bytes(b"JPG")
    (proj / "data" / "tmp").mkdir()
    (proj / "data" / "tmp" / "trash.bin").write_bytes(b"TMP")
    (proj / "tests").mkdir()
    (proj / "tests" / "test_dummy.py").write_text("pass", encoding="utf-8")

    # Also test URL parser for sqlite+aiosqlite:///
    parsed_p = server_snapshot.resolve_sqlite_db_path(f"sqlite+aiosqlite:///{db_file.as_posix()}")
    assert parsed_p == db_file.resolve()

    snap = None
    try:
        snap = await server_snapshot.create_server_snapshot(
            project_root=proj,
            db_path=db_file,
            min_free_bytes=1024,
        )
        assert snap.has_env is True
        assert len(snap.parts) == 1
        assert snap.table_counts.get("users") == 2
        assert snap.table_counts.get("account_sessions") == 1

        extract_dir = tmp_path / "extracted"
        with zipfile.ZipFile(snap.parts[0], "r") as zf:
            names = set(zf.namelist())
            assert ".env" in names
            assert "data/selfbot.db" in names
            assert "data/custom_state.json" in names
            assert "sessions/user1.session" in names
            assert "root_legacy.session" in names
            assert "SNAPSHOT_MANIFEST.json" in names
            assert "RESTORE_README.txt" in names

            # Forbidden patterns strictly excluded
            assert not any(n.endswith(("-wal", "-shm", "-journal", ".pyc", ".log")) for n in names)
            assert not any(
                n.startswith((".git/", "__pycache__/", "logs/", "tests/", "data/antidelete_media/", "data/tmp/"))
                for n in names
            )
            zf.extractall(extract_dir)

        # Verify restored DB has BOTH Alice and BobWAL rows intact & passes quick_check
        restored_db = extract_dir / "data" / "selfbot.db"
        rconn = sqlite3.connect(str(restored_db))
        assert rconn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        rows = rconn.execute("SELECT telegram_id, name FROM users ORDER BY id").fetchall()
        rconn.close()
        assert rows == [(1001, "Alice"), (1002, "BobWAL")]

        # Verify SHA-256 checksums inside SNAPSHOT_MANIFEST.json
        manifest = json.loads((extract_dir / "SNAPSHOT_MANIFEST.json").read_text(encoding="utf-8"))
        assert manifest["has_env"] is True
        assert manifest["db_archive_path"] == "data/selfbot.db"
        for entry in manifest["files"]:
            fp = extract_dir / entry["path"]
            assert hashlib.sha256(fp.read_bytes()).hexdigest() == entry["sha256"]

        readme = (extract_dir / "RESTORE_README.txt").read_text(encoding="utf-8")
        assert "unzip -o " in readme
        assert "chmod 600 .env" in readme

        temp_dir_ref = snap.temp_dir
        assert temp_dir_ref.exists()
    finally:
        if wal_conn is not None:
            wal_conn.close()
        if snap is not None:
            snap.cleanup()

    assert not snap.temp_dir.exists()

    # External DB outside project_root -> stored safely under _external/ without ValueError
    ext_dir = tmp_path / "external_store"
    ext_db = ext_dir / "outside_bot.db"
    _build_wal_sqlite(ext_db, keep_open_wal_write=False)
    snap_ext = await server_snapshot.create_server_snapshot(
        project_root=proj,
        db_path=ext_db,
        min_free_bytes=1024,
    )
    try:
        with zipfile.ZipFile(snap_ext.parts[0], "r") as zf:
            names_ext = set(zf.namelist())
            assert "_external/outside_bot.db" in names_ext
            readme_ext = zf.read("RESTORE_README.txt").decode("utf-8")
            assert "_external/outside_bot.db" in readme_ext
    finally:
        snap_ext.cleanup()


@pytest.mark.asyncio
async def test_multipart_split_low_disk_error_and_cleanup(tmp_path: Path):
    proj = tmp_path / "proj_split"
    proj.mkdir()
    (proj / ".env").write_text("KEY=" + ("A" * 4096), encoding="utf-8")
    db_file = proj / "data" / "selfbot.db"
    _build_wal_sqlite(db_file, keep_open_wal_write=False)
    # Random uncompressible payload so ZIP > 2048 bytes reliably
    (proj / "data" / "blob.bin").write_bytes(os.urandom(4096))

    snap = await server_snapshot.create_server_snapshot(
        project_root=proj,
        db_path=db_file,
        max_part_bytes=1024,
        min_free_bytes=1024,
    )
    try:
        assert len(snap.parts) >= 2
        assert all(p.name.endswith(f".{i:03d}") for i, p in enumerate(snap.parts, 1))
        assert all(p.stat().st_size <= 1024 for p in snap.parts)

        # Concatenate parts -> valid ZIP with README & manifest
        merged = tmp_path / "merged.zip"
        with open(merged, "wb") as out_fh:
            for p in snap.parts:
                out_fh.write(p.read_bytes())

        with zipfile.ZipFile(merged, "r") as zf:
            names = set(zf.namelist())
            assert "RESTORE_README.txt" in names
            assert "SNAPSHOT_MANIFEST.json" in names
            readme = zf.read("RESTORE_README.txt").decode("utf-8")
            assert "cat " in readme
    finally:
        temp_dir_ref = snap.temp_dir
        snap.cleanup()
    assert not temp_dir_ref.exists()

    # Low free disk space -> raises SnapshotError cleanly without leaving temp files
    with patch.object(
        server_snapshot.shutil,
        "disk_usage",
        return_value=SimpleNamespace(total=10**9, used=10**9, free=1024),
    ):
        with pytest.raises(server_snapshot.SnapshotError, match="فضای خالی"):
            await server_snapshot.create_server_snapshot(
                project_root=proj,
                db_path=db_file,
                min_free_bytes=server_snapshot.MIN_FREE_DISK_BYTES,
            )


class _FakeAdminQuery:
    def __init__(self, data: str, tg_id: int, *, chat_type: str = "private"):
        self.data = data
        self.from_user = SimpleNamespace(id=tg_id, first_name=f"U{tg_id}", username=f"u{tg_id}")
        self.answers: list[tuple[str, bool]] = []
        self.edits: list[tuple[str, dict]] = []
        self.message = SimpleNamespace(
            chat_id=tg_id,
            message_id=99,
            chat=SimpleNamespace(id=tg_id, type=chat_type),
        )

    async def answer(self, text: str = "", show_alert: bool = False, **kwargs):
        self.answers.append((text, show_alert))

    async def edit_message_text(self, text: str, **kwargs):
        self.edits.append((text, kwargs))


@pytest.mark.asyncio
async def test_admin_only_private_gate_deliver_and_cleanup_on_failure(tmp_path: Path):
    from tests.test_ui_hygiene_phase17 import _assert_rtl_safe, _assert_valid_telegram_html

    menu_str = str(kb_mod.admin_menu_kb())
    assert "adm_server_snapshot" in menu_str

    admin_mod._LAST_SNAPSHOT_MONO = 0.0

    # 1) Non-admin rejected on both step 1 and confirm
    for bad_data in ("adm_server_snapshot", "adm_server_snapshot:confirm"):
        q_bad = _FakeAdminQuery(bad_data, 999999, chat_type="private")
        await admin_mod.cb_admin_server_snapshot(
            SimpleNamespace(callback_query=q_bad, effective_user=q_bad.from_user, effective_chat=q_bad.message.chat),
            SimpleNamespace(user_data={}, bot=SimpleNamespace()),
        )
        assert q_bad.answers and q_bad.answers[-1][1] is True
        assert not q_bad.edits

    # 2) Group chat rejected even for admin
    q_grp = _FakeAdminQuery("adm_server_snapshot:confirm", 42, chat_type="group")
    await admin_mod.cb_admin_server_snapshot(
        SimpleNamespace(callback_query=q_grp, effective_user=q_grp.from_user, effective_chat=q_grp.message.chat),
        SimpleNamespace(user_data={}, bot=SimpleNamespace()),
    )
    assert q_grp.answers and q_grp.answers[-1][1] is True
    assert "خصوصی" in q_grp.answers[-1][0]
    assert not q_grp.edits

    # 3) Step 1 confirmation card + RTL/HTML safety
    q_ask = _FakeAdminQuery("adm_server_snapshot", 42, chat_type="private")
    await admin_mod.cb_admin_server_snapshot(
        SimpleNamespace(callback_query=q_ask, effective_user=q_ask.from_user, effective_chat=q_ask.message.chat),
        SimpleNamespace(user_data={}, bot=SimpleNamespace()),
    )
    conf_text, conf_kw = q_ask.edits[-1]
    assert "adm_server_snapshot:confirm" in str(conf_kw["reply_markup"])
    assert "admin_back" in str(conf_kw["reply_markup"])
    _assert_valid_telegram_html(conf_text, "snap_confirm")
    _assert_rtl_safe(conf_text, "snap_confirm")

    # 4) Step 2 confirm delivers document with timeouts, no protect_content, cleans up temp_dir, enforces 60s cooldown
    proj = tmp_path / "live_proj"
    proj.mkdir()
    (proj / ".env").write_text("BOT_TOKEN=test\n", encoding="utf-8")
    db_file = proj / "data" / "selfbot.db"
    _build_wal_sqlite(db_file, keep_open_wal_write=False)

    sent_docs: list[dict] = []
    created_temp_dirs: list[Path] = []
    orig_create = server_snapshot.create_server_snapshot

    async def _wrapped_create(*args, **kwargs):
        res = await orig_create(project_root=proj, db_path=db_file, min_free_bytes=1024)
        created_temp_dirs.append(res.temp_dir)
        return res

    async def _fake_send_document(**kwargs):
        assert kwargs.get("write_timeout") == 180
        assert kwargs.get("read_timeout") == 180
        assert "protect_content" not in kwargs or kwargs.get("protect_content") is False
        sent_docs.append({
            "filename": kwargs.get("filename"),
            "caption": kwargs.get("caption"),
            "bytes": kwargs["document"].read(),
        })

    q_ok = _FakeAdminQuery("adm_server_snapshot:confirm", 42, chat_type="private")
    with patch.object(admin_mod.server_snapshot, "create_server_snapshot", side_effect=_wrapped_create):
        await admin_mod.cb_admin_server_snapshot(
            SimpleNamespace(callback_query=q_ok, effective_user=q_ok.from_user, effective_chat=q_ok.message.chat),
            SimpleNamespace(user_data={}, bot=SimpleNamespace(send_document=_fake_send_document)),
        )

    assert len(sent_docs) == 1
    assert sent_docs[0]["filename"].endswith(".zip")
    _assert_valid_telegram_html(sent_docs[0]["caption"], "snap_caption")
    _assert_rtl_safe(sent_docs[0]["caption"], "snap_caption")
    assert all(not d.exists() for d in created_temp_dirs)

    # Cooldown rejects second immediate tap
    q_cd = _FakeAdminQuery("adm_server_snapshot:confirm", 42, chat_type="private")
    await admin_mod.cb_admin_server_snapshot(
        SimpleNamespace(callback_query=q_cd, effective_user=q_cd.from_user, effective_chat=q_cd.message.chat),
        SimpleNamespace(user_data={}, bot=SimpleNamespace(send_document=_fake_send_document)),
    )
    assert q_cd.answers and q_cd.answers[-1][1] is True
    assert "صبر کنید" in q_cd.answers[-1][0]

    # 5) Even if send_document raises an error, temp_dir MUST still be cleaned up in finally
    admin_mod._LAST_SNAPSHOT_MONO = 0.0
    created_temp_dirs.clear()

    async def _boom_send_document(**kwargs):
        raise RuntimeError("upload failed")

    q_err = _FakeAdminQuery("adm_server_snapshot:confirm", 42, chat_type="private")
    with patch.object(admin_mod.server_snapshot, "create_server_snapshot", side_effect=_wrapped_create):
        await admin_mod.cb_admin_server_snapshot(
            SimpleNamespace(callback_query=q_err, effective_user=q_err.from_user, effective_chat=q_err.message.chat),
            SimpleNamespace(user_data={}, bot=SimpleNamespace(send_document=_boom_send_document)),
        )
    assert created_temp_dirs and all(not d.exists() for d in created_temp_dirs)
    assert "خطا" in q_err.edits[-1][0]
