"""
پلاگین ساعت کنار اسم (Name Clock) — Phase 7:
  • فقط روی `last_name` اعمال می‌شود (هرگز `first_name` تغییر نمی‌کند)
  • پشتیبان‌گیری یک‌باره‌ی `original_last_name` پیش از اولین نوشتن + بازیابی بعد از کرش
  • بازیابی خودکار هنگام آفلاین/بیکار شدن کاربر (بدون polling مداوم `get_me`)
  • مدار قطع FloodWait + دی‌بونس انتخاب فونت + جابه‌جایی زمان‌بندی برای جلوگیری از burst
  • دستور `.ساعت` برای باز کردن پنل تنظیمات و پیش‌نمایش زنده (با fallback متنی)
"""

from __future__ import annotations

import asyncio
import time

from telethon import events, functions, types
from telethon.errors import FloodWaitError

from core import entitlements, runtime
from core.access import eligible
from core.name_clock_fonts import (
    DEFAULT_FONT_ID,
    FONT_STYLES,
    build_clock_last_name,
    format_clock_time,
    format_live_name_preview,
    normalize_font_id,
    resolve_font_selector,
    tehran_now,
)
from database import db
from plugins.base import BasePlugin, require_entitlement_for_client


def _default_cfg() -> dict:
    return {
        "font": DEFAULT_FONT_ID,
        "original_last_name": "",
        "original_saved": False,
        "clock_on_profile": False,
    }


def _usage_text(cfg: dict, is_enabled: bool, first_name: str = "کاربر") -> str:
    font_id = normalize_font_id(cfg.get("font"))
    state_str = "🟢 روشن" if is_enabled else "🔴 خاموش"
    preview = format_live_name_preview(first_name, cfg.get("original_last_name", ""), font_id)
    fonts_lines = [
        f"  {idx}. <code>{format_clock_time(f.font_id)}</code> — {f.title_fa} (<code>.ساعت فونت {idx}</code>)"
        for idx, f in enumerate(FONT_STYLES, 1)
    ]
    return (
        f"🕒 <b>ساعت کنار اسم</b> — {state_str}\n"
        f"👤 پیش‌نمایش فعلی: <code>{preview}</code>\n\n"
        "<b>دستورات سریع:</b>\n"
        "• <code>.ساعت روشن</code> — روشن کردن\n"
        "• <code>.ساعت خاموش</code> — خاموش و بازگردانی نام اصلی\n"
        "• <code>.ساعت فونت ‹۱-۸›</code> — تغییر فونت\n\n"
        "<b>فونت‌ها:</b>\n" + "\n".join(fonts_lines)
    )


async def send_inline_clock_panel(client, event, cache_peer: list | None = None) -> str | None:
    """ارسال پنل شیشه‌ای ساعت از طریق inline mode ربات؛ در شکست علت خوانا برمی‌گرداند."""
    bot_username = runtime.bot_username
    if not bot_username:
        return "یوزرنیم ربات کنترلی مشخص نیست"
    try:
        peer = cache_peer[0] if cache_peer and cache_peer[0] is not None else None
        if peer is None:
            peer = await client.get_input_entity(bot_username)
            if cache_peer is not None:
                cache_peer[0] = peer
        results = await asyncio.wait_for(
            client.inline_query(peer, "clock", entity=event.chat_id),
            timeout=10,
        )
    except asyncio.TimeoutError:
        return "ربات به موقع پاسخ نداد"
    except Exception as e:
        name = type(e).__name__
        if "BotInlineDisabled" in name:
            return "inline mode ربات خاموش است"
        if "FloodWait" in name:
            return f"محدودیت موقت تلگرام ({getattr(e, 'seconds', '?')} ثانیه)"
        return name
    if not results:
        return "ربات نتیجه‌ای برنگرداند"
    try:
        await results[0].click(event.chat_id, reply_to=getattr(event, "reply_to_msg_id", None))
    except Exception as e:
        name = type(e).__name__
        if "Forbidden" in name or "Inline" in name:
            return "ارسال inline در این چت مجاز نیست"
        return name
    try:
        await event.delete()
    except Exception:
        pass
    return None


async def execute_clock_command(
    client,
    user_id: int,
    event,
    *,
    plugin: "NameClockPlugin | None" = None,
    bot_peer_cache: list | None = None,
) -> None:
    """اجرای یکپارچه‌ی `.ساعت` برای حالت روشن و خاموش پلاگین با بررسی دسترسی و کارت قفل."""
    if not await require_entitlement_for_client(
        client,
        user_id,
        event,
        "name_clock",
        bot_peer_cache=bot_peer_cache,
    ):
        return

    arg = ""
    if getattr(event, "pattern_match", None) is not None:
        try:
            arg = (event.pattern_match.group(1) or "").strip()
        except IndexError:
            arg = ""

    entry = await db.get_feature_entry(user_id, "name_clock")
    is_enabled = bool(entry and entry.get("is_enabled"))
    cfg = dict((entry or {}).get("config_json") or {})

    # ۱) بدون آرگومان -> باز کردن پنل inline با fallback متنی
    if not arg:
        err = await send_inline_clock_panel(client, event, bot_peer_cache)
        if err is None:
            return
        await event.edit(
            _usage_text(cfg, is_enabled)
            + f"\n\n<i>⚠️ پنل دکمه‌ای باز نشد ({err})</i>",
            parse_mode="html",
        )
        return

    low = arg.lower().strip()

    # ۲) .ساعت روشن
    if low in ("روشن", "on", "فعال"):
        user = await db.get_user_by_db_id(user_id)
        if not eligible(user)[0]:
            await event.edit(
                "❌ برای روشن کردن ساعت کنار اسم اشتراک فعال لازم است.",
                parse_mode="html",
            )
            return
        from core.plugin_manager import enable_plugin, get_active_plugins
        active_p = plugin or get_active_plugins(user_id).get("name_clock")
        await db.update_feature_config(user_id, "name_clock", {}, is_enabled=True)
        if active_p is None:
            ok = await enable_plugin(user_id, "name_clock", client)
            if not ok:
                await db.update_feature_config(user_id, "name_clock", {}, is_enabled=False)
                await event.edit("❌ فعال‌سازی ساعت کنار اسم ناموفق بود.", parse_mode="html")
                return
            active_p = get_active_plugins(user_id).get("name_clock")
        await db.audit_log(user_id, "feature_toggle", "name_clock -> ON (.ساعت)")
        if active_p is not None:
            await active_p.notify_state_changed(True)
        entry2 = await db.get_feature_entry(user_id, "name_clock")
        cfg2 = dict((entry2 or {}).get("config_json") or {})
        font_id = normalize_font_id(cfg2.get("font"))
        preview = format_live_name_preview(
            (user or {}).get("first_name") or "کاربر",
            cfg2.get("original_last_name", ""),
            font_id,
        )
        await event.edit(
            f"✅ <b>ساعت کنار اسم روشن شد.</b>\n👤 پیش‌نمایش: <code>{preview}</code>",
            parse_mode="html",
        )
        return

    # ۳) .ساعت خاموش
    if low in ("خاموش", "off", "غیرفعال"):
        from core.plugin_manager import disable_plugin, get_active_plugins
        active_p = plugin or get_active_plugins(user_id).get("name_clock")
        await db.update_feature_config(user_id, "name_clock", {}, is_enabled=False)
        await db.audit_log(user_id, "feature_toggle", "name_clock -> OFF (.ساعت)")
        if active_p is not None:
            await active_p.notify_state_changed(False)
        else:
            await NameClockPlugin.recover_stale_clock_if_needed(user_id, client)
        await disable_plugin(user_id, "name_clock")
        await event.edit(
            "❌ <b>ساعت کنار اسم خاموش شد</b> و نام خانوادگی اصلی بازگردانی گردید.",
            parse_mode="html",
        )
        return

    # ۴) .ساعت فونت <...>
    if low.startswith("فونت") or low.startswith("font"):
        selector = arg.split(maxsplit=1)[1].strip() if len(arg.split(maxsplit=1)) > 1 else ""
        fid = resolve_font_selector(selector)
        if fid is None:
            await event.edit(_usage_text(cfg, is_enabled), parse_mode="html")
            return
        await db.update_feature_config(user_id, "name_clock", {"font": fid})
        from core.plugin_manager import get_active_plugins
        active_p = plugin or get_active_plugins(user_id).get("name_clock")
        if active_p is not None and is_enabled:
            await active_p.on_font_changed()
        user = await db.get_user_by_db_id(user_id)
        preview = format_live_name_preview(
            (user or {}).get("first_name") or "کاربر",
            cfg.get("original_last_name", ""),
            fid,
        )
        await event.edit(
            f"✅ فونت ساعت روی <code>{format_clock_time(fid)}</code> تنظیم شد.\n"
            f"👤 پیش‌نمایش: <code>{preview}</code>",
            parse_mode="html",
        )
        return

    await event.edit(_usage_text(cfg, is_enabled), parse_mode="html")


class NameClockPlugin(BasePlugin):
    name = "name_clock"
    description = "ساعت کنار اسم"
    always_on = False

    IDLE_TIMEOUT_SECONDS = 300.0
    FONT_DEBOUNCE_SECONDS = 8.0
    MIN_WRITE_INTERVAL_SECONDS = 45.0
    MAX_CONSECUTIVE_FLOODWAITS = 3
    SEVERE_FLOODWAIT_SECONDS = 600
    UNLOAD_RESTORE_TIMEOUT = 3.0
    JITTER_ENABLED = True

    def __init__(self, client, user_id: int):
        super().__init__(client, user_id)
        self._op_lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self._debounce_task: asyncio.Task | None = None
        self._wake_event = asyncio.Event()
        self._stopped = False
        self._is_online = True
        self._last_activity_ts = time.monotonic()
        self._last_written_last_name: str | None = None
        self._last_write_ts: float = 0.0
        self._flood_cooldown_until: float = 0.0
        self._consecutive_floods: int = 0
        self._self_id: int | None = None
        self._bot_peer_cache: list = [None]
        self._mono_fn = time.monotonic
        self._wall_dt_fn = None

    def _mono(self) -> float:
        return float(self._mono_fn())

    def _wall_dt(self):
        return self._wall_dt_fn() if callable(self._wall_dt_fn) else None

    def _is_user_active(self, now_mono: float) -> bool:
        return bool(self._is_online or (now_mono - self._last_activity_ts) < self.IDLE_TIMEOUT_SECONDS)

    def _jitter_seconds(self) -> int:
        if not self.JITTER_ENABLED:
            return 0
        return (int(self.user_id) % 12) + 1

    async def _load_state(self) -> tuple[bool, dict]:
        entry = await db.get_feature_entry(self.user_id, "name_clock")
        if not entry:
            return False, _default_cfg()
        cfg = _default_cfg()
        if isinstance(entry.get("config_json"), dict):
            cfg.update(entry["config_json"])
        return bool(entry.get("is_enabled")), cfg

    async def _write_profile_last_name(self, new_last_name: str) -> bool:
        try:
            await self.client(functions.account.UpdateProfileRequest(last_name=new_last_name))
            self._consecutive_floods = 0
            self._last_written_last_name = new_last_name
            self._last_write_ts = self._mono()
            return True
        except FloodWaitError as e:
            secs = max(1, int(getattr(e, "seconds", 60) or 60))
            self._consecutive_floods += 1
            self._flood_cooldown_until = self._mono() + max(secs, 60) + 15.0
            self.logger.warning(
                f"NameClock FloodWait {secs}s (consecutive={self._consecutive_floods})"
            )
            if (
                secs >= self.SEVERE_FLOODWAIT_SECONDS
                or self._consecutive_floods >= self.MAX_CONSECUTIVE_FLOODWAITS
            ):
                self.logger.error(
                    f"NameClock circuit breaker tripped (secs={secs}, floods={self._consecutive_floods}); auto-disabling"
                )
                await db.update_feature_config(self.user_id, "name_clock", {}, is_enabled=False)
                self._wake_event.set()
            return False
        except Exception as e:
            self.logger.warning(f"UpdateProfileRequest failed: {type(e).__name__}: {e}")
            return False

    async def _ensure_original_backup(self, cfg: dict) -> dict:
        if bool(cfg.get("original_saved")):
            return cfg
        me = await self.client.get_me()
        if me is not None and getattr(me, "id", None) is not None:
            self._self_id = int(me.id)
        orig_ln = getattr(me, "last_name", None) or ""
        patch = {"original_last_name": orig_ln, "original_saved": True}
        await db.update_feature_config(self.user_id, "name_clock", patch)
        merged = dict(cfg)
        merged.update(patch)
        return merged

    async def _restore_original_locked(self, cfg: dict, *, clear_backup: bool) -> bool:
        if not bool(cfg.get("original_saved")):
            if clear_backup:
                await db.update_feature_config(
                    self.user_id,
                    "name_clock",
                    {"clock_on_profile": False, "original_saved": False},
                )
            return True

        orig_ln = str(cfg.get("original_last_name") or "")
        ok = True
        if bool(cfg.get("clock_on_profile")) and self._last_written_last_name != orig_ln:
            if self._mono() < self._flood_cooldown_until:
                ok = False
            else:
                ok = await self._write_profile_last_name(orig_ln)

        patch: dict = {}
        if ok:
            patch["clock_on_profile"] = False
            if clear_backup:
                patch["original_saved"] = False
        if patch:
            await db.update_feature_config(self.user_id, "name_clock", patch)
        return ok

    async def sync_tick(self, *, force_font_write: bool = False) -> None:
        """اجرای امن یک گام به‌روزرسانی/بازیابی ساعت تحت قفل عملیات پلاگین."""
        async with self._op_lock:
            self._wake_event.clear()
            entitled = await self._is_entitled("name_clock")
            enabled, cfg = await self._load_state()

            if not entitled or not enabled:
                if bool(cfg.get("clock_on_profile")) or bool(cfg.get("original_saved")):
                    await self._restore_original_locked(cfg, clear_backup=True)
                return

            now_mono = self._mono()
            if now_mono < self._flood_cooldown_until:
                return

            if not self._is_user_active(now_mono):
                if bool(cfg.get("clock_on_profile")):
                    await self._restore_original_locked(cfg, clear_backup=False)
                return

            cfg = await self._ensure_original_backup(cfg)
            styled = format_clock_time(cfg.get("font"), now_dt=self._wall_dt())
            target = build_clock_last_name(cfg.get("original_last_name", ""), styled)

            on_profile = bool(cfg.get("clock_on_profile"))
            if on_profile and self._last_written_last_name == target:
                return

            if (
                not force_font_write
                and on_profile
                and self._last_write_ts > 0
                and (now_mono - self._last_write_ts) < self.MIN_WRITE_INTERVAL_SECONDS
            ):
                return

            ok = await self._write_profile_last_name(target)
            if ok:
                await db.update_feature_config(
                    self.user_id,
                    "name_clock",
                    {"clock_on_profile": True},
                )

    def _cancel_debounce(self) -> None:
        t = self._debounce_task
        if t is not None and not t.done():
            t.cancel()
        self._debounce_task = None

    async def on_font_changed(self) -> None:
        """زمان‌بندی دی‌بونس‌شده‌ی اعمال فونت جدید (بدون بلاک‌کردن UI یا ایجاد FloodWait)."""
        self._cancel_debounce()
        delay = max(0.0, float(self.FONT_DEBOUNCE_SECONDS))

        async def _debounced():
            try:
                if delay > 0:
                    await asyncio.sleep(delay)
                if not self._stopped:
                    await self.sync_tick(force_font_write=True)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                self.logger.warning(f"debounced font write failed: {type(exc).__name__}: {exc}")

        self._debounce_task = asyncio.create_task(_debounced())

    async def notify_state_changed(self, enabled: bool) -> None:
        """اعلام تغییر وضعیت از پنل یا دستور `.ساعت روشن/خاموش`."""
        if enabled:
            self._last_activity_ts = self._mono()
            self._is_online = True
            await self.sync_tick(force_font_write=True)
        else:
            self._cancel_debounce()
            await self.sync_tick()

    def _compute_next_sleep(self) -> float:
        now = tehran_now(self._wall_dt())
        secs_into_min = now.second + (now.microsecond / 1_000_000.0)
        jitter = self._jitter_seconds()
        wait = (60.0 - secs_into_min) + jitter
        if wait < 1.0:
            wait += 60.0
        return wait

    async def _ticker_loop(self) -> None:
        try:
            await self.sync_tick()
            while not self._stopped:
                timeout = self._compute_next_sleep()
                try:
                    await asyncio.wait_for(self._wake_event.wait(), timeout=timeout)
                    self._wake_event.clear()
                except asyncio.TimeoutError:
                    pass
                if self._stopped:
                    break
                await self.sync_tick()
        except asyncio.CancelledError:
            return
        except Exception as exc:
            self.logger.error(f"ticker loop stopped unexpectedly: {type(exc).__name__}: {exc}")

    @staticmethod
    async def recover_stale_clock_if_needed(user_id: int, client) -> bool:
        """بازیابی خودکار اسم اصلی پس از کرش/خاموشی وقتی پلاگین در DB خاموش است."""
        entry = await db.get_feature_entry(user_id, "name_clock")
        if not entry:
            return False
        cfg = entry.get("config_json") if isinstance(entry.get("config_json"), dict) else {}
        if not cfg.get("original_saved"):
            return False
        if not cfg.get("clock_on_profile"):
            if not bool(entry.get("is_enabled")):
                await db.update_feature_config(user_id, "name_clock", {"original_saved": False})
            return False
        orig_ln = str(cfg.get("original_last_name") or "")
        try:
            await asyncio.wait_for(
                client(functions.account.UpdateProfileRequest(last_name=orig_ln)),
                timeout=NameClockPlugin.UNLOAD_RESTORE_TIMEOUT,
            )
            await db.update_feature_config(
                user_id,
                "name_clock",
                {"clock_on_profile": False, "original_saved": False},
            )
            return True
        except Exception:
            return False

    async def start(self):
        try:
            me = await self.client.get_me()
            if me is not None and getattr(me, "id", None) is not None:
                self._self_id = int(me.id)
        except Exception:
            self._self_id = None

        async def _on_outgoing(event):
            if not getattr(event, "out", False):
                return
            now_mono = self._mono()
            was_active = self._is_user_active(now_mono)
            self._last_activity_ts = now_mono
            self._is_online = True
            if not was_active:
                self._wake_event.set()

        async def _on_raw_status(upd):
            if not isinstance(upd, types.UpdateUserStatus):
                return
            if self._self_id is not None and int(getattr(upd, "user_id", 0)) != self._self_id:
                return
            st = getattr(upd, "status", None)
            if isinstance(st, types.UserStatusOnline):
                self._is_online = True
                self._last_activity_ts = self._mono()
                self._wake_event.set()
            elif isinstance(st, types.UserStatusOffline):
                self._is_online = False
                self._wake_event.set()

        async def _on_clock_cmd(event):
            if not getattr(event, "out", False):
                return
            await execute_clock_command(
                self.client,
                self.user_id,
                event,
                plugin=self,
                bot_peer_cache=self._bot_peer_cache,
            )

        self._add_handler(_on_outgoing, events.NewMessage(outgoing=True))
        self._add_handler(_on_raw_status, events.Raw())
        self._add_handler(_on_clock_cmd, events.NewMessage(pattern=r"^\.ساعت(?:\s+(.+))?$", outgoing=True))

        self._last_activity_ts = self._mono()
        self._stopped = False
        self._task = asyncio.create_task(self._ticker_loop())
        self.logger.info("NameClock loaded")

    async def stop(self):
        self._stopped = True
        self._wake_event.set()
        self._cancel_debounce()

        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

        # بازگردانی ایمن با مهلت کوتاه روی قطع یا خروج از ربات
        try:
            async with self._op_lock:
                _en, cfg = await self._load_state()
                if bool(cfg.get("clock_on_profile")) and bool(cfg.get("original_saved")):
                    conn_fn = getattr(self.client, "is_connected", None)
                    connected = conn_fn() if callable(conn_fn) else True
                    if connected:
                        orig_ln = str(cfg.get("original_last_name") or "")
                        await asyncio.wait_for(
                            self._write_profile_last_name(orig_ln),
                            timeout=self.UNLOAD_RESTORE_TIMEOUT,
                        )
                        await db.update_feature_config(
                            self.user_id,
                            "name_clock",
                            {"clock_on_profile": False},
                        )
        except Exception as exc:
            self.logger.debug(f"unload clock restore skipped: {exc}")

        await super().stop()
