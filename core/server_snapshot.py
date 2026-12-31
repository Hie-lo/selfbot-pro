"""
Phase 33C: موتور ساخت بکاپ کامل و اتمیک سرور برای انتقال سریع روی سرور جدید.

ویژگی‌ها:
  • بکاپ داغ و ایمن از SQLite (دیتابیس اصلی و فایل‌های .session) با `sqlite3.backup(pages=200, sleep=0.05)`
    و بررسی یکپارچگی با `PRAGMA quick_check` (بدون قفل‌کردن ربات زنده و بدون فایل‌های -wal/-shm)
  • حفظ دقیق مسیرهای نسبی نسبت به ریشه‌ی پروژه (`.env`، `data/...`، `sessions/...`)
    و ذخیره‌ی ایمن فایل‌های خارج از ریشه در `_external/<filename>` بدون خطای ValueError
  • تولید `SNAPSHOT_MANIFEST.json` (SHA-256، تعداد ردیف جدول‌ها، نسخه پایتون و گیت) و `RESTORE_README.txt`
  • محدودیت ۵۰ مگابایت تلگرام: تقسیم خودکار آرشیو بزرگ‌تر از ۴۵ مگابایت به `.001`, `.002`, ...
  • بررسی فضای آزاد دیسک پیش از شروع (حداقل ۱۵۰ مگابایت) و پاک‌سازی تضمینی فایل‌های موقت با `cleanup()`
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import urllib.parse
import weakref
import zipfile

from core.economy_config import TEHRAN_TZ

logger = logging.getLogger("core.server_snapshot")

MAX_TELEGRAM_PART_BYTES: int = 45 * 1024 * 1024
MIN_FREE_DISK_BYTES: int = 150 * 1024 * 1024
SNAPSHOT_COOLDOWN_SECONDS: int = 60

EXCLUDED_DIR_NAMES: frozenset[str] = frozenset({
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    "antidelete_media",
    "antidelete_cache",
    "tmp",
    "logs",
    "downloads",
    "tests",
    ".pytest_cache",
    "graphify-out",
})
EXCLUDED_SUFFIXES: tuple[str, ...] = (
    ".pyc",
    ".pyo",
    ".log",
    "-wal",
    "-shm",
    "-journal",
)

_LOOP_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)
_IN_FLIGHT_COUNT: int = 0


class SnapshotError(RuntimeError):
    """خطای قابل‌نمایش به ادمین هنگام ساخت یا بررسی بکاپ کامل سرور."""


@dataclass(slots=True)
class SnapshotResult:
    parts: tuple[Path, ...]
    temp_dir: Path
    total_bytes: int
    archive_unsplit_bytes: int
    has_env: bool
    file_count: int
    table_counts: dict[str, int]
    created_at_utc: datetime
    manifest: dict

    def cleanup(self) -> None:
        """حذف کامل دایرکتوری موقت حاوی فایل‌های حساس (.env، DB و ZIP)."""
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def __enter__(self) -> SnapshotResult:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.cleanup()


def _get_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lk = _LOOP_LOCKS.get(loop)
    if lk is None:
        lk = asyncio.Lock()
        _LOOP_LOCKS[loop] = lk
    return lk


def is_snapshot_in_flight() -> bool:
    return _IN_FLIGHT_COUNT > 0


def resolve_sqlite_db_path(
    database_url: str | None = None,
    db_path: str | Path | None = None,
) -> Path:
    """استخراج مسیر فایل SQLite از `DATABASE_URL` یا `DB_PATH` به‌صورت سازگار با ویندوز و لینوکس."""
    raw_url = str(database_url or "").strip()
    if raw_url.startswith("sqlite"):
        parsed = urllib.parse.urlsplit(raw_url)
        p = urllib.parse.unquote(parsed.path or "")
        # در ویندوز URL مثل sqlite+aiosqlite:///D:/... می‌آید که parsed.path با /D:/ شروع می‌شود
        if os.name == "nt" and len(p) >= 3 and p[0] == "/" and p[2] == ":":
            p = p[1:]
        if p and p != ":memory:":
            return Path(p).resolve()
    if db_path is not None and str(db_path).strip():
        return Path(str(db_path)).resolve()
    from config import DB_PATH
    return Path(DB_PATH).resolve()


def _is_excluded_name(name: str) -> bool:
    low = name.lower()
    if low.startswith(".xp_snap_tmp_"):
        return True
    return any(low.endswith(sfx) for sfx in EXCLUDED_SUFFIXES)


def _is_sqlite_file(path: Path) -> bool:
    try:
        with open(path, "rb") as fh:
            return fh.read(16) == b"SQLite format 3\x00"
    except OSError:
        return False


def _sqlite_hot_backup(src_path: Path, dst_path: Path, *, check_integrity: bool = True) -> None:
    """کپی اتمیک SQLite بدون ایجاد قفل طولانی و بدون نیاز به فایل‌های -wal/-shm."""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    try:
        src_conn = sqlite3.connect(str(src_path), timeout=30.0)
        dst_conn = sqlite3.connect(str(dst_path))
        src_conn.backup(dst_conn, pages=200, sleep=0.05)
        if check_integrity:
            row = dst_conn.execute("PRAGMA quick_check").fetchone()
            if not row or str(row[0]).strip().lower() != "ok":
                raise SnapshotError("بررسی سلامت فایل دیتابیس (`PRAGMA quick_check`) با خطا مواجه شد.")
    except SnapshotError:
        raise
    except Exception as exc:
        raise SnapshotError(f"خطا در بکاپ اتمیک SQLite: {type(exc).__name__}") from exc
    finally:
        if dst_conn is not None:
            try:
                dst_conn.close()
            except Exception:
                pass
        if src_conn is not None:
            try:
                src_conn.close()
            except Exception:
                pass


def _collect_sqlite_table_counts(db_copy_path: Path) -> dict[str, int]:
    """شمارش ردیف جدول‌های اصلی روی نسخه‌ی کپی‌شده (بدون دست‌زدن به دیتابیس زنده)."""
    targets = (
        "users",
        "account_sessions",
        "subscription_requests",
        "feature_toggles",
        "storage_targets",
        "channel_monitor_routes",
        "forward_jobs",
        "reminders",
        "auto_backup_schedules",
        "whisper_messages",
        "muted_users",
        "loyalty_tiers",
    )
    counts: dict[str, int] = {}
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(db_copy_path))
        existing = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        for tbl in targets:
            if tbl in existing:
                val = conn.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()
                counts[tbl] = int(val[0]) if val else 0
    except Exception as exc:
        logger.debug(f"collect_sqlite_table_counts skipped: {type(exc).__name__}")
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return counts


def _best_effort_git_commit(project_root: Path) -> str:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(project_root),
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
        return out.decode("utf-8", errors="ignore").strip() or "unknown"
    except Exception:
        return "unknown"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(256 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _resolve_arcname(src_file: Path, project_root: Path, external_seen: set[str]) -> tuple[str, bool]:
    """برگرداندن مسیر استاندارد داخل ZIP (`.as_posix()`) حتی برای فایل‌های خارج از ریشه پروژه."""
    try:
        rel = src_file.resolve().relative_to(project_root.resolve())
        return rel.as_posix(), False
    except ValueError:
        base = src_file.name
        cand = f"_external/{base}"
        idx = 1
        while cand in external_seen:
            cand = f"_external/{src_file.stem}_{idx}{src_file.suffix}"
            idx += 1
        external_seen.add(cand)
        return Path(cand).as_posix(), True


def _pick_temp_base(project_root: Path, min_free_bytes: int) -> Path:
    """انتخاب امن دایرکتوری موقت با بررسی `shutil.disk_usage` (ترجیح فایل‌سیستم پروژه در صورت کمبود /tmp)."""
    sys_tmp = Path(tempfile.gettempdir())
    candidates: list[tuple[int, Path]] = []
    for base in (project_root, sys_tmp):
        try:
            usage = shutil.disk_usage(str(base))
            candidates.append((int(usage.free), base))
        except OSError:
            continue
    if not candidates:
        raise SnapshotError("امکان بررسی فضای خالی دیسک وجود ندارد.")

    # ترجیح ریشه پروژه اگر حداقل فضا را دارد یا /tmp فضای کمتری دارد
    proj_free = next((free for free, b in candidates if b == project_root), 0)
    tmp_free = next((free for free, b in candidates if b == sys_tmp), 0)
    if proj_free >= min_free_bytes and (tmp_free < proj_free or tmp_free < min_free_bytes):
        return project_root
    if tmp_free >= min_free_bytes:
        return sys_tmp
    if proj_free >= min_free_bytes:
        return project_root
    raise SnapshotError(
        "فضای خالی دیسک برای ساخت بکاپ کامل کافی نیست (حداقل ۱۵۰ مگابایت فضای آزاد لازم است)."
    )


def _walk_persistent_files(
    root_dir: Path,
    *,
    skip_paths: set[Path],
) -> list[Path]:
    """پیمایش فایل‌های ماندگار داخل یک پوشه بدون دنبال کردن سیم‌لینک‌های شکسته یا پوشه‌های کش/لاگ."""
    collected: list[Path] = []
    if not root_dir.exists() or not root_dir.is_dir():
        return collected
    for cur_root, dirnames, filenames in os.walk(str(root_dir), topdown=True, followlinks=False):
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in EXCLUDED_DIR_NAMES and not d.lower().startswith(".xp_snap_tmp_")
        )
        cur_p = Path(cur_root)
        for fn in sorted(filenames):
            if _is_excluded_name(fn):
                continue
            fpath = cur_p / fn
            if fpath.is_symlink() and not fpath.exists():
                continue
            try:
                resolved = fpath.resolve()
            except OSError:
                continue
            if resolved in skip_paths or not fpath.is_file():
                continue
            collected.append(fpath)
    return collected


def _build_restore_readme(
    *,
    archive_name: str,
    created_utc: datetime,
    has_env: bool,
    is_split: bool,
    part_count: int,
    external_files: list[dict[str, str]],
) -> str:
    split_note = ""
    unzip_target = archive_name
    if is_split:
        unzip_target = "xp_server_snapshot_merged.zip"
        split_note = (
            f"0) Merge the {part_count} split parts back into one ZIP:\n"
            f"   cat {archive_name}.* > {unzip_target}\n\n"
        )
    ext_note = ""
    if external_files:
        ext_lines = "\n".join(
            f"   cp {item['archive_path']} {item['original_path']}" for item in external_files
        )
        ext_note = (
            "\nExternal files outside project root (restore manually if preserving exact external paths):\n"
            f"{ext_lines}\n"
        )
    env_note = (
        "   chmod 600 .env\n"
        if has_env
        else "   # NOTE: .env was not present at snapshot time; create .env before starting.\n"
    )
    return (
        f"Xp Server Migration Snapshot — {created_utc.strftime('%Y-%m-%d %H:%M:%S UTC')}\n"
        "================================================================\n\n"
        f"{split_note}"
        "1) Clone the repository on the target server:\n"
        "   git clone <YOUR_REPO_URL> selfbot-pro\n"
        "   cd selfbot-pro\n\n"
        "2) Extract snapshot files into the project root:\n"
        f"   unzip -o /path/to/{unzip_target} -d .\n"
        f"{env_note}"
        f"{ext_note}\n"
        "3) Install dependencies and launch the bot:\n"
        "   python3 -m venv .venv\n"
        "   source .venv/bin/activate\n"
        "   pip install -r requirements.txt\n"
        "   python main.py\n"
    )


def _split_file_if_needed(
    zip_path: Path,
    *,
    max_part_bytes: int,
) -> tuple[tuple[Path, ...], int]:
    total_zip_size = zip_path.stat().st_size
    if total_zip_size <= max_part_bytes:
        return (zip_path,), total_zip_size

    parts: list[Path] = []
    idx = 1
    buf_size = 1024 * 1024
    with open(zip_path, "rb") as src_fh:
        while True:
            part_path = zip_path.parent / f"{zip_path.name}.{idx:03d}"
            written = 0
            with open(part_path, "wb") as part_fh:
                while written < max_part_bytes:
                    to_read = min(buf_size, max_part_bytes - written)
                    chunk = src_fh.read(to_read)
                    if not chunk:
                        break
                    part_fh.write(chunk)
                    written += len(chunk)
            if written == 0:
                try:
                    part_path.unlink()
                except OSError:
                    pass
                break
            parts.append(part_path)
            idx += 1
            if written < max_part_bytes:
                break

    try:
        zip_path.unlink()
    except OSError:
        pass
    return tuple(parts), total_zip_size


def _create_server_snapshot_sync(
    *,
    project_root: Path,
    db_path: Path,
    max_part_bytes: int,
    min_free_bytes: int,
) -> SnapshotResult:
    proj = Path(project_root).resolve()
    resolved_db = Path(db_path).resolve()
    now_utc = datetime.now(timezone.utc)
    temp_base = _pick_temp_base(proj, min_free_bytes)
    temp_dir = Path(tempfile.mkdtemp(prefix=".xp_snap_tmp_", dir=str(temp_base)))
    stage_dir = temp_dir / "stage"
    stage_dir.mkdir(parents=True, exist_ok=True)

    try:
        external_seen: set[str] = set()
        external_files: list[dict[str, str]] = []
        staged_entries: list[tuple[Path, str]] = []
        skip_paths: set[Path] = set()
        has_env = False
        table_counts: dict[str, int] = {}

        # 1) .env در ریشه پروژه
        env_path = proj / ".env"
        if env_path.exists() and env_path.is_file() and not (env_path.is_symlink() and not env_path.exists()):
            arc, is_ext = _resolve_arcname(env_path, proj, external_seen)
            dst = stage_dir / arc
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(env_path), str(dst))
            staged_entries.append((dst, arc))
            skip_paths.add(env_path.resolve())
            has_env = True
            if is_ext:
                external_files.append({"archive_path": arc, "original_path": str(env_path)})

        # 2) دیتابیس اصلی SQLite با بکاپ اتمیک + quick_check
        db_arc = ""
        if resolved_db.exists() and resolved_db.is_file():
            db_arc, is_ext = _resolve_arcname(resolved_db, proj, external_seen)
            staged_db = stage_dir / db_arc
            _sqlite_hot_backup(resolved_db, staged_db, check_integrity=True)
            table_counts = _collect_sqlite_table_counts(staged_db)
            staged_entries.append((staged_db, db_arc))
            skip_paths.add(resolved_db)
            if is_ext:
                external_files.append({"archive_path": db_arc, "original_path": str(resolved_db)})

        # 3) سشن‌های روی دیسک (`sessions/` و `.session` های ریشه) و بقیه فایل‌های ماندگار `data/`
        extra_candidates: list[Path] = []
        extra_candidates.extend(_walk_persistent_files(proj / "sessions", skip_paths=skip_paths))
        extra_candidates.extend(_walk_persistent_files(proj / "data", skip_paths=skip_paths))
        for item in sorted(proj.iterdir(), key=lambda p: p.name):
            if (
                item.is_file()
                and item.name.lower().endswith(".session")
                and not (item.is_symlink() and not item.exists())
                and item.resolve() not in skip_paths
            ):
                extra_candidates.append(item)

        seen_resolved: set[Path] = set(skip_paths)
        for src in extra_candidates:
            try:
                res_p = src.resolve()
            except OSError:
                continue
            if res_p in seen_resolved:
                continue
            seen_resolved.add(res_p)
            arc, is_ext = _resolve_arcname(src, proj, external_seen)
            dst = stage_dir / arc
            dst.parent.mkdir(parents=True, exist_ok=True)
            low_name = src.name.lower()
            if (low_name.endswith((".session", ".db", ".sqlite", ".sqlite3")) and _is_sqlite_file(src)):
                _sqlite_hot_backup(src, dst, check_integrity=True)
            else:
                shutil.copy2(str(src), str(dst))
            staged_entries.append((dst, arc))
            if is_ext:
                external_files.append({"archive_path": arc, "original_path": str(src)})

        # 4) مانیفست checksumها و راهنمای بازیابی
        manifest_files: list[dict[str, object]] = []
        for disk_p, arc in staged_entries:
            manifest_files.append({
                "path": Path(arc).as_posix(),
                "size_bytes": int(disk_p.stat().st_size),
                "sha256": _sha256_file(disk_p),
            })

        stamp = now_utc.strftime("%Y%m%d_%H%M%S")
        zip_name = f"xp_server_snapshot_{stamp}.zip"
        zip_path = temp_dir / zip_name

        manifest = {
            "brand": "Xp",
            "bot_username": "@selfer_pro_bot",
            "created_at_utc": now_utc.isoformat(),
            "git_commit": _best_effort_git_commit(proj),
            "python_version": sys.version.split()[0],
            "has_env": has_env,
            "db_original_path": str(resolved_db),
            "db_archive_path": db_arc,
            "external_files": external_files,
            "table_counts": table_counts,
            "files": manifest_files,
        }

        manifest_path = stage_dir / "SNAPSHOT_MANIFEST.json"
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        # اول README اولیه، و پس از ساخت ZIP اگر چندتکه شد دوباره با split_note بازنویسی نمی‌شود؛
        # پس از پیش یا پس از بررسی سایز: فایل خیلی سریع مجدد بسته نمی‌شود اگر همین‌جا چک دقیق انجام دهیم
        readme_path = stage_dir / "RESTORE_README.txt"
        readme_path.write_text(
            _build_restore_readme(
                archive_name=zip_name,
                created_utc=now_utc,
                has_env=has_env,
                is_split=False,
                part_count=1,
                external_files=external_files,
            ),
            encoding="utf-8",
        )

        def _write_zip() -> None:
            with zipfile.ZipFile(
                str(zip_path),
                "w",
                compression=zipfile.ZIP_DEFLATED,
                compresslevel=6,
            ) as zf:
                for disk_p, arc in staged_entries:
                    zf.write(str(disk_p), arcname=Path(arc).as_posix())
                zf.write(str(manifest_path), arcname="SNAPSHOT_MANIFEST.json")
                zf.write(str(readme_path), arcname="RESTORE_README.txt")

        _write_zip()
        if zip_path.stat().st_size > max_part_bytes:
            est_parts = max(2, (zip_path.stat().st_size + max_part_bytes - 1) // max_part_bytes)
            readme_path.write_text(
                _build_restore_readme(
                    archive_name=zip_name,
                    created_utc=now_utc,
                    has_env=has_env,
                    is_split=True,
                    part_count=est_parts,
                    external_files=external_files,
                ),
                encoding="utf-8",
            )
            _write_zip()

        parts, archive_size = _split_file_if_needed(zip_path, max_part_bytes=max_part_bytes)
        if len(parts) > 1:
            logger.info(f"Server snapshot split into {len(parts)} parts (total={archive_size}B)")

        # پاک‌سازی فایل‌های خام از stage_dir؛ فقط فایل نهایی/پارت‌ها برای ارسال بماند
        shutil.rmtree(stage_dir, ignore_errors=True)
        total_out = sum(p.stat().st_size for p in parts)
        return SnapshotResult(
            parts=parts,
            temp_dir=temp_dir,
            total_bytes=total_out,
            archive_unsplit_bytes=archive_size,
            has_env=has_env,
            file_count=len(manifest_files),
            table_counts=table_counts,
            created_at_utc=now_utc,
            manifest=manifest,
        )
    except Exception:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise


async def create_server_snapshot(
    project_root: Path | None = None,
    db_path: Path | None = None,
    *,
    database_url: str | None = None,
    max_part_bytes: int = MAX_TELEGRAM_PART_BYTES,
    min_free_bytes: int = MIN_FREE_DISK_BYTES,
) -> SnapshotResult:
    """ساخت غیرمسدودکننده بکاپ کامل سرور در ترد جداگانه با قفل جلوگیری از هم‌زمانی."""
    global _IN_FLIGHT_COUNT
    if project_root is None:
        from config import BASE_DIR
        project_root = Path(BASE_DIR)
    if db_path is None:
        from config import DB_DSN, DB_PATH
        db_path = resolve_sqlite_db_path(database_url or DB_DSN, DB_PATH)

    lock = _get_lock()
    async with lock:
        _IN_FLIGHT_COUNT += 1
        try:
            return await asyncio.to_thread(
                _create_server_snapshot_sync,
                project_root=Path(project_root),
                db_path=Path(db_path),
                max_part_bytes=int(max_part_bytes),
                min_free_bytes=int(min_free_bytes),
            )
        finally:
            _IN_FLIGHT_COUNT = max(0, _IN_FLIGHT_COUNT - 1)


def format_tehran_stamp(dt: datetime) -> str:
    local = dt.astimezone(TEHRAN_TZ) if dt.tzinfo else dt.replace(tzinfo=timezone.utc).astimezone(TEHRAN_TZ)
    return local.strftime("%Y-%m-%d %H:%M")
