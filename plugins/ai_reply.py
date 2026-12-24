"""
پلاگین پاسخ هوشمند (AI) — به‌جای من جواب می‌دهد، با لحن خودم و حافظه‌ی هر مخاطب.

کامندها:
  .ai روشن / .ai خاموش        — فعال/غیرفعال کردن در همین چت
  .ai وضعیت                   — وضعیت و تنظیمات همین چت
  .ai شخص ‹جایگاه›            — جایگاه این شخص (رفیق نزدیک، همکار، خانواده، ...)
  .ai خودکار / .ai دستی       — ارسال خودکار بدون تایید
  .ai سرچ ‹متن›               — جست‌وجو در حافظه
  .ai حافظه                   — وضعیت حافظه
  .ai سبک‌سازی                — فشرده‌کردن حافظه‌ی قدیمی (خودکار هم اجرا می‌شود)
  .ai فراموش کن               — پاک کردن حافظه‌ی همین چت
  .ai مود ‹نام› / .تنظیم مود ‹نام›
  .ai سطح ‹۰-۳› / .تنظیم سطح ‹۰-۳›
  .ai بس                      — سکوت تا وقتی خودم روشن کنم
  .ai چرا                     — چرا جواب نداده‌ام؟ (دشمن/ساعت سکوت/سقف/...)
  .ai همه روشن|خاموش          — AI در همه‌ی پیوی‌ها (چت جدید خودکار می‌آید)
  .ai سکوت 1-8 | خاموش        — ساعت سکوت به وقت خودت (نه سرور)
  .ai سقف 20 240 1500         — سقف پاسخ: دقیقه/ساعت/روز

⚠️ هر دستور/قابلیت جدید یا تغییرکرده → bot/help_content.py را هم به‌روز کنید
"""

import asyncio
import logging
import random
import re
import time
from datetime import datetime, timezone

from telethon import events, functions
from telethon.errors import FloodWaitError
from telethon.tl import types

from core import ai_providers
from core import runtime
from database import db
from plugins import ai_engine as E
from plugins.base import BasePlugin

logger = logging.getLogger("plugin.ai_reply")

# ── پیش‌فرض‌ها ──
DEFAULT_CONFIG = {
    "persona": "",
    "mode": "عادی",
    "tone_level": 2,
    "emoji_level": 1,        # ۰ هیچ، ۱ خیلی کم، ۲ متوسط، ۳ آزاد
    "allowed_emojis": "",    # لیست ایموجی‌های خودم: «😂❤️🙏»
    "draft_only": True,      # پیش‌فرض: پیشنهاد به من، نه ارسال خودکار
    "all_private": False,    # اگر True: همه‌ی پیوی‌ها (وگرنه فقط چت‌های روشن‌شده)
    # ⚠️ سقف‌ها «برای هر چت» جدا حساب می‌شوند؛ چت پرحرف بقیه را گرسنه نمی‌کند
    "rpm": 20, "rph": 240, "rpd": 1500,
    # سقف کل اکانت (ایمنی ضدبن) — همه‌ی چت‌ها روی هم
    "global_rpm": 60, "global_rph": 1200, "global_rpd": 9000,
    # پیش‌فرض کلی: چند ثانیه بعد از این‌که خودم در چت حرف زدم، AI دوباره
    # وارد شود. برای هر مخاطب می‌شود جداگانه عوضش کرد (`.ai مکث 30` یا پنل).
    # ۰ = بی‌مکث.
    "owner_idle_seconds": 90,
    "quiet_hours": "1-8",    # ساعاتی که جواب نمی‌دهد (به وقت خودت)
    # ⚠️ منطقه‌ی زمانی برای «ساعت سکوت». سرور جای دیگری است؛ اگر این را
    # نگذاری، «۱ تا ۸» به وقت سرور حساب می‌شود و ممکن است وسط روزِ تو
    # ربات ساکت بماند.
    "timezone": "Asia/Tehran",
    "min_delay": 1.2, "max_delay": 4.5,
    "typing_speed": 11.0,
    "raw_limit": 120,        # سقف پیام خام قبل از سبک‌سازی
    "keep_after_compact": 30,
    "fact_limit": 40,
    "stop_word": "#ساکت",
    # اگر AI پشت‌سرهم و بدون این‌که خودت چیزی بنویسی، این‌قدر جواب بدهد،
    # احتمالاً دو سلف‌بات دارند بی‌وقفه جواب هم را می‌دهند (خطر بن).
    # ۰ = خاموش
    "max_streak": 25,
    # تلاش دوباره برای ارسال پاسخ: چند دور با فاصله
    "retry_attempts": 2,
    "retry_delay": 3.0,
    # پاسخ جانشین (وقتی هیچ سرویس جواب نداد) پیش‌فرض «فرستاده نمی‌شود» —
    # فقط به من نشان داده می‌شود تا خودم تصمیم بگیرم.
    "fallback_replies": False,
    # اگر سقف دقیقه‌ای پر شد، حداکثر این‌قدر صبر کن و بعد جواب بده
    "quota_wait_max": 45,
    # وقتی همه‌ی سرویس‌ها جواب ندادند، چند ثانیه بعد یک‌بار دیگر تلاش کن
    "no_reply_retry_delay": 25,
}

# بعد از فعال شدن نگهبان حلقه، این‌قدر صبر می‌کنیم و بعد خودکار ادامه می‌دهیم
STREAK_COOLDOWN = 180   # ثانیه

# اگر پاسخ یک چت بیشتر از این طول بکشد، قفلش آزاد می‌شود (ضد «گیر کردن»)
BUSY_TIMEOUT = 120      # ثانیه

# پیش‌فرض‌های جدید سقف ارسال (برای مهاجرت از مقادیر قدیمی)
DEFAULT_CONFIG_SEND_LIMITS = {"rpm": 20, "rph": 240, "rpd": 1500}

# پاسخ‌های جانشین: هیچ‌وقت بی‌جواب نمی‌ماند حتی وقتی همه‌ی سرویس‌ها خطا دهند
FALLBACK_REPLIES = [
    "الان دستم بند نیس، بعداً حرف می‌زنیم",
    "ببخش الان درگیرم، جواب می‌دم",
    "الان نمیتونم، بعداً",
    "چشم، بعداً کامل جوابت رو می‌دم",
]

# رجیستری پیش‌نویس‌ها — ربات کنترلی از این‌جا دکمه‌های ارسال/ویرایش می‌سازد
DRAFTS: dict[str, dict] = {}
_draft_seq = [0]


def _next_draft_id() -> str:
    _draft_seq[0] += 1
    return str(_draft_seq[0])


def get_draft(draft_id: str) -> dict | None:
    return DRAFTS.get(draft_id)


def drop_draft(draft_id: str) -> None:
    DRAFTS.pop(draft_id, None)


class AiReplyPlugin(BasePlugin):
    name = "ai_reply"
    description = "پاسخ هوشمند AI"
    always_on = False

    def __init__(self, client, user_id: int):
        super().__init__(client, user_id)
        self._cfg: dict = {}
        self._my_name_cache: str = ""
        self._skip_notice: dict[tuple, float] = {}   # جلوگیری از اسپم اعلان‌ها
        self._pending_retry: dict[int, dict] = {}    # پیام‌هایی که باید دوباره تلاش شوند
        self._tasks: set[asyncio.Task] = set()       # تسک‌های پس‌زمینه (برای لغو در stop)
        self._queued: dict[int, list] = {}           # پیام‌هایی که وسط پاسخ رسیده‌اند
        self._my_id: int | None = None
        self._owner_tg: int | None = None
        self._paused: set[int] = set()        # چت‌هایی که با .ai بس ساکت شده‌اند
        self._last_activity: dict[int, float] = {}   # آخرین پیام خودم در هر چت
        self._usage: list[float] = []         # سقف کل اکانت
        self._usage_day: list[float] = []
        self._usage_chat: dict[int, list[float]] = {}       # سقف هر چت
        self._usage_day_chat: dict[int, list[float]] = {}
        self._busy: set[int] = set()          # چت‌هایی که همین حالا در حال پاسخ‌اند
        self._busy_since: dict[int, float] = {}   # از چه زمانی (ضد گیر کردن)
        self._personas: dict[int, float] = {}  # آخرین ارسال پیشنهاد به هر چت
        self._streak: dict[int, int] = {}      # پاسخ‌های پشت‌سرهم بدون فعالیت من
        self._streak_cool: dict[int, float] = {}   # کِی نگهبان حلقه فعال شد

    def _spawn(self, coro) -> asyncio.Task:
        """اجرای تسک پس‌زمینه با نگه‌داشتن مرجع (تا در stop لغو شود)"""
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _enqueue(self, chat_id: int, event) -> None:
        """پیام‌های رسیده در حین پاسخ‌دهی را نگه می‌دارد (چندتایی، سقف ۵)"""
        Queue = self._queued.setdefault(chat_id, [])
        Queue.append(event)
        if len(Queue) > 5:
            del Queue[:-5]
        self.logger.info(f"queued message in {chat_id} (Queue={len(Queue)})")

    async def _drain_queue(self, chat_id: int) -> None:
        """
        بعد از تمام شدن پاسخ، پیام‌های صف‌شده را پردازش می‌کند:
        متن همه در حافظه ثبت می‌شود و به آخرین پیام یک پاسخ داده می‌شود
        (کاربر: «اگر چند پیام پشت سر هم آمد، جواب را کامل بده، نه نصفه»).
        """
        await asyncio.sleep(0.7)          # کمی صبر تا قفل قبلی آزاد شود
        items = self._queued.pop(chat_id, [])
        if not items or chat_id in self._paused:
            return
        # پیام‌های خیلی قدیمی (بیش از ۵ دقیقه) دیگر ارزش جواب ندارند
        now = time.time()
        fresh = [ev for ev in items
                 if now - (getattr(ev.message, "date", None).timestamp()
                           if getattr(ev.message, "date", None) else now) < 300]
        items = fresh or items[-1:]
        *earlier, last = items
        try:
            for ev in earlier:            # پیام‌های میانی در حافظه می‌مانند
                txt = (ev.raw_text or "").strip()
                if txt:
                    await db.add_ai_message(self.user_id, chat_id, txt,
                                            is_out=False, msg_id=ev.message.id)
            if len(items) > 1:
                self.logger.info(f"draining {len(items)} queued messages in {chat_id}")
            await self._handle_incoming(last)
        except Exception as e:            # noqa: BLE001
            self.logger.error(f"queue drain failed: {type(e).__name__}: {e}")

    def _idle_for(self, chat_id: int, profile: dict | None = None) -> tuple[int, str]:
        """
        مکث مؤثر این چت: (ثانیه، منبع)
        اول تنظیم اختصاصی همان مخاطب، بعد پیش‌فرض کلی.
        idle_seconds = -۱ در پروفایل یعنی «مثل بقیه».
        """
        default = int(self._cfg.get("owner_idle_seconds", 90) or 0)
        if profile:
            own = profile.get("idle_seconds")
            try:
                own = int(own) if own is not None else -1
            except (TypeError, ValueError):
                own = -1
            if own >= 0:
                return own, "اختصاصی این مخاطب"
        return default, "پیش‌فرض کلی"

    def _release_busy(self, chat_id: int) -> None:
        self._busy.discard(chat_id)
        self._busy_since.pop(chat_id, None)

    # ═══════════ راه‌اندازی ═══════════

    async def start(self):
        try:
            me = await self.client.get_me()
            self._my_id = me.id if me else None
        except Exception as e:
            self.logger.warning(f"get_me failed: {e}")

        try:
            owner = await db.get_user_by_db_id(self.user_id)
            self._owner_tg = (owner or {}).get("telegram_id")
        except Exception as e:
            self.logger.warning(f"owner lookup failed: {e}")

        await self._load_config()
        # نام‌های خراب (id خام یا نام خودم که اشتباهی ذخیره شده) را درست کن
        self._spawn(self._repair_contact_names())
        self._load_chat_labels()

        # ── پیام‌های ورودی: پاسخ هوشمند ──
        self._add_handler(self._on_incoming, events.NewMessage)

        # ── پیام‌های خودم: ثبت در حافظه + تشخیص همزمانی ──
        self._add_handler(self._on_outgoing, events.NewMessage(outgoing=True))

        # ── کامندها ──
        self._add_handler(
            self._on_command,
            events.NewMessage(
                pattern=r"^\.ai(?:\s+[\s\S]+)?$",
                outgoing=True,
            ),
        )
        self._add_handler(
            self._on_command,
            events.NewMessage(
                pattern=r"^\.تنظیم\s+(?:مود|سطح|ایموجی)(?:\s+[\s\S]+)?$",
                outgoing=True,
            ),
        )

        # ── سبک‌سازی دوره‌ای حافظه ──
        self._compact_task = self._spawn(self._compact_loop())

        self.logger.info("loaded")

    async def stop(self):
        """خاموش‌کردن پلاگین: هیچ تسک پس‌زمینه‌ای نباید زنده بماند"""
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._paused.clear()
        self._busy.clear()
        self._busy_since.clear()
        self._pending_retry.clear()
        self._queued.clear()
        await super().stop()

    # ═══════════ تنظیمات ═══════════

    async def _my_name(self) -> str:
        """نام واقعی خودم از اکانت تلگرام (نه «من»)"""
        if self._my_name_cache:
            return self._my_name_cache
        try:
            me = await self.client.get_me()
            name = (getattr(me, "first_name", "") or getattr(me, "username", "") or "").strip()
        except Exception as e:
            self.logger.warning(f"get_me failed: {type(e).__name__}")
            name = ""
        self._my_name_cache = name or "من"
        return self._my_name_cache

    @staticmethod
    def _extract_name(obj) -> str:
        if obj is None:
            return ""
        first = (getattr(obj, "first_name", "") or "").strip()
        last = (getattr(obj, "last_name", "") or "").strip()
        full = f"{first} {last}".strip()
        return (full or (getattr(obj, "title", "") or "").strip()
                or (getattr(obj, "username", "") or "").strip())

    async def _peer_name(self, chat_id, event=None) -> str:
        """
        نام **طرف مقابل** (نه فرستنده‌ی پیام).

        ⚠️ باگ قبلی: نام از `event.get_sender()` خوانده می‌شد؛ چون دستور
        «.ai روشن» را خودم می‌فرستم، فرستنده خودم بودم و اسم من روی مخاطب
        می‌نشست.
        """
        is_private = True
        if event is not None:
            is_private = bool(getattr(event, "is_private", True))

        if not is_private and event is not None:
            # در گروه، «مخاطب» همان گروه است → نام گروه
            try:
                name = self._extract_name(await event.get_chat())
                if name:
                    return name
            except Exception:
                pass

        try:
            name = self._extract_name(await self.client.get_entity(chat_id))
            if name:
                return name
        except Exception as e:
            self.logger.debug(f"get_entity({chat_id}) failed: {type(e).__name__}")

        if event is not None and not getattr(event, "out", True):
            try:
                name = self._extract_name(await event.get_sender())
                if name:
                    return name
            except Exception:
                pass
        try:
            name = self._extract_name(await event.get_chat())
            if name:
                return name
        except Exception as e:
            self.logger.debug(f"auto_response check skipped: {e}")
        return ""

    async def _repair_contact_names(self, limit: int = 25) -> None:
        """
        نام‌های خرابِ ذخیره‌شده را سرِ استارت درست می‌کند:
        نام عددی (id خام) یا نامِ خودم که اشتباهی روی مخاطب نشسته بود.
        """
        try:
            await self._load_config()      # تنظیمات تازه (نام دستی ممکن است عوض شده باشد)
            my_name = await self._my_name()
            profiles = await db.list_ai_profiles(self.user_id, limit=200)
        except Exception as e:
            self.logger.warning(f"name repair skipped: {e}")
            return
        fixed = 0
        for p in profiles:
            tid = p.get("target_id")
            name = (p.get("target_name") or "").strip()
            if self._name_override(tid):
                continue
            bad = (not name) or name.lstrip("-").isdigit() or name == my_name
            if not bad:
                continue
            try:
                good = await self._peer_name(tid)
            except Exception:
                good = ""
            if good and good != name:
                await db.upsert_ai_profile(self.user_id, tid, target_name=good)
                fixed += 1
                self.logger.info(f"contact name repaired: {name!r} → {good!r}")
            if fixed >= limit:
                break
        if fixed:
            self.logger.info(f"repaired {fixed} contact names")

    def _name_override(self, chat_id) -> str:
        """نام دستی که خودم گذاشته‌ام (اگر باشد، اسم خودکار جای آن نمی‌نشیند)"""
        overrides = self._cfg.get("name_overrides") or {}
        if isinstance(overrides, str):
            try:
                import json
                overrides = json.loads(overrides)
            except Exception:
                overrides = {}
        return str(overrides.get(str(chat_id)) or "").strip()

    async def _refresh_contact_name(self, event, profile: dict):
        """
        نام طرف را تازه می‌کند. قبلاً فقط یک‌بار موقع ساخت پروفایل خوانده
        می‌شد و اگر آن موقع در دسترس نبود، تا همیشه id عددی یا اسم غلط
        می‌مانْد.
        """
        try:
            ent = await event.get_sender()
        except Exception:
            ent = None
        name = self._extract_name(ent)
        if not name or getattr(event, "out", False):
            # نام طرف مقابل مهم است، نه نام فرستنده (خودم)
            name = await self._peer_name(event.chat_id, event)
        if not name or self._name_override(event.chat_id):
            return profile
        old = (profile or {}).get("target_name") or ""
        my_name = await self._my_name()
        # نام عددی (id) یا نامِ خودم = مقدار خراب → جایگزین شود
        if str(old).lstrip("-").isdigit() or old == my_name:
            old = ""
        if name != old:
            await db.upsert_ai_profile(self.user_id, event.chat_id, target_name=name)
            profile = dict(profile or {})
            profile["target_name"] = name
            self.logger.info(f"contact name set: {old!r} → {name!r}")
        return profile

    async def _load_config(self):
        cfg = dict(DEFAULT_CONFIG)
        try:
            rows = await db.get_features(self.user_id)
            for f in rows:
                if f["feature_name"] == self.name:
                    stored = f.get("config_json") or {}
                    if isinstance(stored, str):
                        import json
                        stored = json.loads(stored)
                    cfg.update({k: v for k, v in stored.items() if v is not None})
        except Exception as e:
            self.logger.warning(f"load config failed: {e}")

        # ── مهاجرت یک‌باره‌ی پیش‌فرض‌های قدیمی ──
        # سقف‌های قبلی (۶/۶۰/۳۰۰) در عمل خیلی زود پر می‌شدند و باعث می‌شد
        # AI بی‌دلیل «ساکت» بماند. اگر کاربر خودش سقف را عوض نکرده باشد
        # (یعنی همان اعداد قدیمی مانده)، یک‌بار به مقادیر جدید ارتقا می‌دهیم
        # و در دیتابیس هم می‌نویسیم تا دفعه‌ی بعد تکرار نشود.
        legacy = {"rpm": 6, "rph": 60, "rpd": 300}
        stored_limits = {k: cfg.get(k) for k in legacy}
        if all(isinstance(v, int) and v == legacy[k] for k, v in stored_limits.items()):
            # فقط وقتی که هیچ‌کدام دست‌کاری نشده باشد (اگر کاربر عمداً حتی
            # یکی را عوض کرده باشد، دست نمی‌زنیم)
            cfg.update(DEFAULT_CONFIG_SEND_LIMITS)
            cfg["_limits_migrated"] = True
            try:
                await self._save_config()
                self.logger.info("send limits migrated to new defaults")
            except Exception as e:
                self.logger.warning(f"limit migration save failed: {e}")

        cfg["_enabled"] = True
        self._cfg = cfg

    async def _save_config(self, **changes) -> None:
        self._cfg.update(changes)
        try:
            # کلیدهای داخلی (با _ شروع می‌شوند: کش نام چت‌ها، ...) در دیتابیس
            # ذخیره نمی‌شوند — داده‌ی موقت جای‌شان config_json نیست.
            clean = {k: v for k, v in self._cfg.items() if not k.startswith("_")}
            await db.set_feature(self.user_id, self.name, True, clean)
        except Exception as e:
            self.logger.error(f"save config failed: {e}")

    def _mode(self, profile: dict | None = None) -> str:
        # مود مخصوص چت اگر تنظیم شده باشد، وگرنه مود کلی
        per_chat = (profile or {}).get("red_lines")  # جای مود چت در ستون notes نگه داشته می‌شود
        return self._cfg.get("mode", "عادی")

    # ═══════════ ورودی ─══════════

    async def _on_incoming(self, event):
        try:
            # تنظیمات را تازه بخوان: ممکن است از پنل پیوی ربات (دکمه‌ی حالت
            # ارسال / ایموجی / پرسونا) عوض شده باشد و نسخه‌ی حافظه قدیمی باشد.
            await self._load_config()
            await self._handle_incoming(event)
        except FloodWaitError as e:
            await asyncio.sleep(e.seconds + 1)
        except Exception as e:
            self.logger.error(f"incoming handler error: {type(e).__name__}: {e}")

    async def _handle_incoming(self, event):
        if event.out or not event.message or not event.raw_text:
            return
        if not event.sender_id or event.sender_id == self._my_id:
            return
        if not await self._is_entitled("ai_reply"):
            return

        chat_id = event.chat_id
        sender_id = event.sender_id
        text = event.raw_text.strip()

        # کلمه‌ی توقف: تا خودم روشن کنم ساکت می‌شود
        if text == self._cfg.get("stop_word", "#سکوت"):
            self._paused.add(chat_id)
            self.logger.info(f"paused by stop word in {chat_id}")
            return

        if chat_id in self._paused:
            return          # خودم با #ساکت خاموشش کردم — اعلان لازم نیست

        # پروفایل این چت (برای گاردها و ادامه‌ی کار لازم است)
        profile = await db.get_ai_profile(self.user_id, chat_id)

        if chat_id in self._busy:
            # اگر قفل چت بیش از حد معمول مانده (گیر کرده)، آزادش کن.
            # قبلاً این حالت فقط با ری‌استارت ربات درست می‌شد و کاربر فکر
            # می‌کرد «AI خراب شده».
            if time.time() - self._busy_since.get(chat_id, 0) > BUSY_TIMEOUT:
                self.logger.warning(f"stale busy lock for {chat_id} — releasing")
                self._release_busy(chat_id)
            else:
                # دارد روی پیام قبلی کار می‌کند → این پیام را دور نریز؛
                # به صف بگذار تا بعد از تمام‌شدن پاسخ، سراغش برویم.
                self._enqueue(chat_id, event)
                return

        if not self._chat_enabled(event, profile):
            return

        # در گروه فقط وقتی مستقیم به من اشاره شده
        if not event.is_private:
            me_mention = bool(getattr(event.message, "mentioned", False))
            reply_to_me = False
            if event.is_reply:
                try:
                    rep = await event.get_reply_message()
                    reply_to_me = bool(rep and rep.out)
                except Exception:
                    reply_to_me = False
            if not (me_mention or reply_to_me):
                return

        # اگر همین حالا خودم در این چت فعال بودم، AI کمی صبر کند.
        # مکث هر مخاطب می‌تواند جداگانه باشد (پنل یا `.ai مکث 30`).
        idle_gate, idle_src = self._idle_for(chat_id, profile)
        if idle_gate > 0 and time.time() - self._last_activity.get(chat_id, 0) < idle_gate:
            left = int(idle_gate - (time.time() - self._last_activity.get(chat_id, 0))) + 1
            self._notify_skip(
                chat_id, f"خودم تازه در این چت پیام دادم ({idle_src}: {idle_gate} ثانیه)",
                f"{left} ثانیه دیگر خودم برمی‌گردم سر گفت‌وگو. "
                "تغییر برای همین شخص: <code>.ai مکث 15</code> · "
                "برای همه: پنل → «✋ مکث»")
            return

        # همزیستی با «دشمن»: اگر آن پلاگین روی این شخص فعال است، AI ساکت می‌ماند
        try:
            from core.plugin_manager import get_active_plugins
            ar = get_active_plugins(self.user_id).get("auto_response")
            if ar is not None and sender_id in getattr(ar, "_enemies", {}):
                self._notify_skip(
                    chat_id, "این شخص در «لیست دشمن» است",
                    "برای اینکه AI جواب بدهد: <code>.دشمن حذف</code> (ریپلای روی پیامش)")
                return
        except Exception as e:
            self.logger.debug(f"auto_response check skipped: {e}")

        # ── نگهبان حلقه: دو سلف‌بات که بی‌وقفه جواب هم را می‌دهند ──
        max_streak = int(self._cfg.get("max_streak", 25) or 0)
        if max_streak and self._streak.get(chat_id, 0) >= max_streak:
            cooled = time.time() - self._streak_cool.get(chat_id, 0)
            if cooled < STREAK_COOLDOWN:
                if not self._streak_cool.get(chat_id):
                    self._streak_cool[chat_id] = time.time()
                self._notify_skip(
                    chat_id, f"{max_streak} پاسخ پشت‌سرهم بدون این‌که خودت چیزی بنویسی",
                    f"احتمالاً دو سلف‌بات (یا دو اکانت خودت) دارند جواب هم را می‌دهند. "
                    f"{int(STREAK_COOLDOWN - cooled)} ثانیه دیگر خودکار ادامه می‌دهم "
                    "(یا خودت یک پیام بنویس).")
                return
            # دوره‌ی خنک‌شدن تمام شد → شمارش از نو (هرگز برای همیشه ساکت نمی‌ماند)
            self._streak[chat_id] = 0
            self.logger.info(f"streak cooldown finished for {chat_id} — resuming")

        if self._in_quiet_hours():
            self._notify_skip(
                chat_id, "ساعت سکوت است",
                f"بازه‌ی سکوت: <code>{self._esc(self._cfg.get('quiet_hours'))}</code> "
                f"به وقت <code>{self._esc(self._cfg.get('timezone') or 'سرور')}</code>\n"
                "تغییر: <code>.ai سکوت خاموش</code>")
            return

        # ⚠️ قفل چت باید *قبل* از انتظار سقف گرفته شود، وگرنه اگر وسط آن
        # چند ثانیه‌ی صبر، پیام دوم برسد، هر دو رد می‌شوند و دو پاسخ می‌رود.
        self._busy.add(chat_id)
        self._busy_since[chat_id] = time.time()

        # سقف دقیقه‌ای (ضدبن) نباید باعث «جواب ندادن» شود؛ فقط کمی صبر می‌کنیم
        waited = await self._wait_for_quota_slot(chat_id)
        if waited >= 0.5:
            self.logger.info(f"quota wait {waited:.0f}s before replying in {chat_id}")
            self._notify_skip(
                chat_id, "سقف دقیقه‌ای پر بود، کمی مکث کردم",
                f"حدود {waited:.0f} ثانیه صبر کردم و بعد جواب دادم. "
                "برای سقف بالاتر: <code>.ai سقف 30 400 3000</code>")

        ok_quota, quota_reason = self._quota_ok(chat_id)
        if not ok_quota:
            self._release_busy(chat_id)
            if self._queued.get(chat_id):
                self._spawn(self._drain_queue(chat_id))
            self._notify_skip(chat_id, quota_reason,
                              "برای افزایش: <code>.ai سقف 30 400 3000</code> "
                              "(یا سقف کل: <code>.ai سقف کل 60 1200 9000</code>)")
            return

        # اولین بار: پروفایل خودکار با حدس جایگاه (در حالت «همه‌ی پیوی‌ها»
        # یا چت‌های روشن‌شده) — این‌طور خودکار در فهرست مخاطبین می‌آید
        if profile is None:
            profile = await self._create_default_profile(event)

        # ثبت پیام طرف در حافظه
        await db.add_ai_message(self.user_id, chat_id, text, is_out=False,
                                msg_id=event.message.id)

        # نوع پاسخ: پیش‌نویس یا ارسال خودکار
        auto = bool(profile.get("auto_mode")) and not self._cfg.get("draft_only", True)
        try:
            profile = await self._refresh_contact_name(event, profile)
            reply = await self._generate(event, profile)
            if not reply:
                return
            if auto:
                reply_to = event.message.id if self._cfg.get("reply_to_incoming", True) else None
                await self._send_to_chat(event.chat_id, reply, reply_to=reply_to)
                # نگهبان حلقه فقط برای پاسخ‌های *ارسالی* معنی دارد؛ پیش‌نویس
                # چیزی به طرف مقابل نمی‌فرستد پس حلقه‌ای هم نمی‌سازد
                self._streak[chat_id] = self._streak.get(chat_id, 0) + 1
            else:
                await self._send_draft(event, profile, reply)
            # مصرف را فقط بعد از یک پاسخ موفق می‌شماریم (نه برای خطاها)
            self._note_usage(chat_id)
        finally:
            self._release_busy(chat_id)
            if self._queued.get(chat_id):
                self._spawn(self._drain_queue(chat_id))
            if self._raw_count_needed(profile):
                self._spawn(self._maybe_compact(chat_id))

    async def _create_default_profile(self, event) -> dict:
        """پروفایل پیش‌فرض: پیوی = آشنا، گروه = غریبه (قابل تغییر با .ai شخص)"""
        rel = "familiar" if event.is_private else "stranger"
        name = await self._peer_name(event.chat_id, event)
        await db.upsert_ai_profile(
            self.user_id, event.chat_id,
            target_name=name or str(event.chat_id), relationship=rel,
        )
        return (await db.get_ai_profile(self.user_id, event.chat_id)) or {}

    async def _on_outgoing(self, event):
        """پیام‌های خودم: به حافظه می‌رود + AI از چت عقب می‌کشد"""
        try:
            text = (event.raw_text or "").strip()
            if not text:
                return
            # دستورها (.) نه «فعالیت من در چت» هستند و نه به حافظه می‌روند
            if text.startswith("."):
                return
            if not await self._is_entitled("ai_reply"):
                return
            chat_id = event.chat_id
            self._last_activity[chat_id] = time.time()
            self._streak[chat_id] = 0        # خودم حرف زدم → شمارش از نو
            self._streak_cool.pop(chat_id, None)
            profile = await db.get_ai_profile(self.user_id, chat_id)
            if profile and profile.get("enabled"):
                await db.add_ai_message(self.user_id, chat_id, text,
                                        is_out=True, msg_id=event.message.id)
        except Exception as e:
            self.logger.warning(f"outgoing handler error: {e}")

    def _chat_enabled(self, event, profile: dict | None) -> bool:
        if profile is not None:
            return bool(profile.get("enabled", True))
        # چت بدون پروفایل: فقط اگر همه‌ی پیوی‌ها روشن باشد
        return bool(event.is_private and self._cfg.get("all_private"))

    def _load_chat_labels(self) -> None:
        """نام مخاطبین را برای اعلان‌ها کش می‌کند (استارت)"""
        async def _run():
            try:
                rows = await db.list_ai_profiles(self.user_id, limit=300)
                labels = {}
                for r in rows:
                    name = (r.get("target_name") or "").strip()
                    if name and not name.lstrip("-").isdigit():
                        labels[str(r["target_id"])] = name
                self._cfg.setdefault("_chat_labels", {}).update(labels)
            except Exception as e:
                self.logger.debug(f"chat labels failed: {e}")
        self._spawn(_run())

    def _notify_skip(self, chat_id, reason: str, detail: str = "") -> None:
        """
        وقتی AI عمداً جواب نمی‌دهد، یک‌بار (هر نیم‌ساعت برای هر چت/دلیل) به
        پیوی ربات خبر می‌دهد. بدون این، کاربر فکر می‌کند «ربات خراب است».
        """
        key = (int(chat_id), reason)
        now = time.time()
        if now - self._skip_notice.get(key, 0) < 1800:
            return
        self._skip_notice[key] = now

        async def _send():
            label = self._cfg.get("_chat_labels", {}).get(str(chat_id))
            if not label:
                try:
                    row = await db.get_ai_profile(self.user_id, chat_id)
                    name = (row or {}).get("target_name") or ""
                    if name and not name.lstrip("-").isdigit():
                        label = name
                        self._cfg.setdefault("_chat_labels", {})[str(chat_id)] = name
                except Exception as e:
                    self.logger.debug(f"skip notice profile lookup failed: {e}")
            text = f"⏸ <b>در چت {self._esc(label or chat_id)} جواب ندادم</b>\nدلیل: {reason}"
            if detail:
                text += f"\n{detail}"
            text += "\n\n🩺 برای دیدن وضعیت: <code>.ai چرا</code> در همان چت"
            await self._notify_owner(text)

        self._spawn(_send())

    async def _no_reply_notice(self, chat_id: int, event, profile: dict) -> None:
        """
        هیچ سرویس AI جواب نداد: نه پاسخ جانشین می‌فرستیم (بدون اجازه‌ی تو
        ممنوع)، نه بی‌خبر می‌مانیم. یک‌بار دیگر با فاصله تلاش می‌کنیم.
        """
        label = self._cfg.get("_chat_labels", {}).get(str(chat_id)) or chat_id
        errs = {k: v for k, v in ai_providers.last_errors().items() if v}
        detail = "\n".join(f"  • {self._esc(k)}: {self._esc(v)}" for k, v in list(errs.items())[:3])

        key = ("noreply", int(chat_id))
        now = time.time()
        first_time = now - self._skip_notice.get(key, 0) >= 900
        self._skip_notice[key] = now

        # یک تلاش دوباره‌ی زمان‌دار (فقط یکی برای هر چت)
        existing = self._pending_retry.get(chat_id)
        if existing and now - existing["created"] < 300:
            return
        self._pending_retry[chat_id] = {
            "event": event, "profile": profile, "created": now,
        }
        if len(self._pending_retry) > 30:       # جلوگیری از رشد بی‌نهایت
            for k in sorted(self._pending_retry, key=lambda k: self._pending_retry[k]["created"])[:10]:
                self._pending_retry.pop(k, None)
        delay = max(5.0, float(self._cfg.get("no_reply_retry_delay", 25) or 25))
        self._spawn(self._retry_later(chat_id, delay))

        if first_time:
            await self._notify_owner(
                f"⚠️ <b>هیچ سرویس AI جواب نداد</b> — در چت {self._esc(label)}\n"
                + (f"آخرین خطاها:\n{detail}\n" if detail else "")
                + f"⏳ {int(delay)} ثانیه دیگر یک‌بار دیگر تلاش می‌کنم. "
                "هیچ پیامی بدون جواب تو به طرف مقابل فرستاده نمی‌شود.\n"
                "برای بررسی: <code>.ai وضعیت</code> / <code>.ai چرا</code>"
            )

    async def _retry_later(self, chat_id: int, delay: float) -> None:
        """تلاش دوباره‌ی زمان‌دار بعد از شکست همه‌ی سرویس‌ها"""
        await asyncio.sleep(delay)
        item = self._pending_retry.pop(chat_id, None)
        if not item:
            return
        event, profile = item["event"], item["profile"]
        if chat_id in self._paused or not self._quota_ok(chat_id)[0]:
            return
        # اگر خودم در این فاصله در چت حرف زدم، دیگر جواب دیرهنگام نرود
        idle_gate, _ = self._idle_for(chat_id, profile)
        if idle_gate and time.time() - self._last_activity.get(chat_id, 0) < idle_gate:
            return
        if chat_id in self._busy:
            return
        self._busy.add(chat_id)
        self._busy_since[chat_id] = time.time()
        try:
            await self._load_config()
            reply = await self._generate(event, profile)
            if not reply:
                await self._notify_owner(
                    f"❌ تلاش دوم هم برای چت "
                    f"{self._esc(self._cfg.get('_chat_labels', {}).get(str(chat_id)) or chat_id)} "
                    "بی‌نتیجه ماند — پاسخ جانشین فرستاده نشد. "
                    "کلید/مدل سرویس‌ها را با <code>.ai وضعیت</code> ببین."
                )
                return
            auto = (bool(profile.get("auto_mode"))
                    and not self._cfg.get("draft_only", True))
            if auto:
                reply_to = (event.message.id
                            if self._cfg.get("reply_to_incoming", True) else None)
                await self._send_to_chat(chat_id, reply, reply_to=reply_to)
                self._streak[chat_id] = self._streak.get(chat_id, 0) + 1
                self._note_usage(chat_id)
                self.logger.info(f"delayed retry delivered a reply in {chat_id}")
            else:
                await self._send_draft(event, profile, reply)
        except Exception as e:      # noqa: BLE001
            self.logger.error(f"delayed retry failed: {type(e).__name__}: {e}")
        finally:
            self._release_busy(chat_id)

    def _local_now(self):
        """ساعت به وقت خودم (نه وقت سرور — سرور معمولاً جای دیگری است)"""
        tz_name = str(self._cfg.get("timezone") or "").strip()
        if tz_name:
            try:
                from zoneinfo import ZoneInfo
                return datetime.now(ZoneInfo(tz_name))
            except Exception as e:
                self.logger.warning(f"bad timezone {tz_name!r}: {e}")
        return datetime.now()

    def _in_quiet_hours(self) -> bool:
        spec = str(self._cfg.get("quiet_hours") or "").strip()
        if not spec or spec in ("-", "off", "خاموش"):
            return False
        try:
            start_s, end_s = spec.split("-")
            start, end = int(start_s), int(end_s)
        except Exception:
            return False
        hour = self._local_now().hour
        if start <= end:
            return start <= hour < end
        return hour >= start or hour < end     # بازه‌ی شب‌رو

    def _quota_ok(self, chat_id: int | None = None) -> tuple[bool, str]:
        """
        آیا سقف مصرف اجازه می‌دهد؟ خروجی: (مجاز، دلیلِ رد)

        دو لایه:
        • سقف هر چت (rpm/rph/rpd) — چت پرحرف فقط خودش را محدود می‌کند
        • سقف کل اکانت (global_*) — ایمنی ضدبن، روی همه‌ی چت‌ها با هم
        """
        now = time.time()
        self._usage = [t for t in self._usage if now - t < 3600]
        self._usage_day = [t for t in self._usage_day if now - t < 86400]

        # ── لایه‌ی ۱: همین چت ──
        if chat_id is not None:
            mine = [t for t in self._usage_chat.get(chat_id, []) if now - t < 3600]
            mine_day = [t for t in self._usage_day_chat.get(chat_id, []) if now - t < 86400]
            self._usage_chat[chat_id] = mine
            self._usage_day_chat[chat_id] = mine_day
            rpm = max(1, int(self._cfg.get("rpm", 20)))
            rph = max(1, int(self._cfg.get("rph", 240)))
            rpd = max(1, int(self._cfg.get("rpd", 1500)))
            last_min = len([t for t in mine if now - t < 60])
            if last_min >= rpm:
                return False, f"سقف این چت در دقیقه پر شد ({last_min}/{rpm})"
            if len(mine) >= rph:
                return False, f"سقف ساعتی این چت پر شد ({len(mine)}/{rph})"
            if len(mine_day) >= rpd:
                return False, f"سقف روزانه‌ی این چت پر شد ({len(mine_day)}/{rpd})"

        # ── لایه‌ی ۲: کل اکانت (ایمنی) ──
        g_rpm = max(1, int(self._cfg.get("global_rpm", 60)))
        g_rph = max(1, int(self._cfg.get("global_rph", 1200)))
        g_rpd = max(1, int(self._cfg.get("global_rpd", 9000)))
        last_min_all = len([t for t in self._usage if now - t < 60])
        if last_min_all >= g_rpm:
            return False, f"سقف کل اکانت در دقیقه پر شد ({last_min_all}/{g_rpm})"
        if len(self._usage) >= g_rph:
            return False, f"سقف ساعتی کل اکانت پر شد ({len(self._usage)}/{g_rph})"
        if len(self._usage_day) >= g_rpd:
            return False, f"سقف روزانه‌ی کل اکانت پر شد ({len(self._usage_day)}/{g_rpd})"
        return True, ""

    def _chat_usage_minute(self, chat_id: int) -> list[float]:
        now = time.time()
        return [t for t in self._usage_chat.get(chat_id, []) if now - t < 60]

    async def _wait_for_quota_slot(self, chat_id: int) -> float:
        """
        اگر سقف دقیقه‌ای همین چت پر شده، تا آزاد شدن اولین جای خالی صبر
        می‌کند (حداکثر `quota_wait_max` ثانیه) تا گفت‌وگو قطع نشود.
        خروجی: چند ثانیه صبر شد (۰ = لازم نشد)
        """
        rpm = max(1, int(self._cfg.get("rpm", 20)))
        g_rpm = max(1, int(self._cfg.get("global_rpm", 60)))
        max_wait = max(0, int(self._cfg.get("quota_wait_max", 45)))
        started = time.time()
        while True:
            now = time.time()
            mine = self._chat_usage_minute(chat_id)
            all_min = [t for t in self._usage if now - t < 60]
            if len(mine) < rpm and len(all_min) < g_rpm:
                return time.time() - started
            waited = time.time() - started
            if waited >= max_wait:
                return waited
            # تا خالی شدن اولین جای سقف صبر کن (کمی بیشتر، که مطمئن باشیم)
            oldest = min(mine) if len(mine) >= rpm else min(all_min)
            sleep_for = min(60 - (time.time() - oldest) + 0.5,
                            max_wait - waited + 0.5)
            if sleep_for <= 0:
                return time.time() - started
            await asyncio.sleep(min(sleep_for, 5.0))

    def _quota_state(self, chat_id: int | None = None) -> str:
        """وضعیت خوانا برای پنل و .ai چرا"""
        now = time.time()
        if chat_id is None:
            used_min = len([t for t in self._usage if now - t < 60])
            used_hour = len([t for t in self._usage if now - t < 3600])
            used_day = len([t for t in self._usage_day if now - t < 86400])
            return (f"کل اکانت → دقیقه {used_min}/{self._cfg.get('global_rpm', 60)} · "
                    f"ساعت {used_hour}/{self._cfg.get('global_rph', 1200)} · "
                    f"روز {used_day}/{self._cfg.get('global_rpd', 9000)}")
        mine = self._chat_usage_minute(chat_id)
        mine_hour = [t for t in self._usage_chat.get(chat_id, []) if now - t < 3600]
        mine_day = [t for t in self._usage_day_chat.get(chat_id, []) if now - t < 86400]
        return (f"این چت → دقیقه {len(mine)}/{self._cfg.get('rpm', 20)} · "
                f"ساعت {len(mine_hour)}/{self._cfg.get('rph', 240)} · "
                f"روز {len(mine_day)}/{self._cfg.get('rpd', 1500)}")

    def _note_usage(self, chat_id: int | None = None) -> None:
        """هر پاسخ موفق: یک واحد برای همین چت و یک واحد برای کل اکانت"""
        now = time.time()
        self._usage.append(now)
        self._usage_day.append(now)
        if chat_id is not None:
            self._usage_chat.setdefault(chat_id, []).append(now)
            self._usage_day_chat.setdefault(chat_id, []).append(now)

    # ═══════════ تولید پاسخ ═══════════

    async def _generate(self, event, profile: dict) -> str | None:
        chat_id = event.chat_id
        settings = E.effective_settings(
            profile, self._cfg.get("mode", "عادی"),
            int(self._cfg.get("tone_level", 2)),
            global_emoji=self._cfg.get("emoji_level"),
            allowed_emojis=self._cfg.get("allowed_emojis"),
        )
        settings["target_name"] = (self._name_override(chat_id)
                                   or profile.get("target_name") or str(chat_id))
        history = await db.get_ai_messages(self.user_id, chat_id, limit=15)
        notes = await db.get_ai_notes(self.user_id, chat_id, limit=10)
        facts = await db.get_ai_facts(self.user_id, chat_id, limit=int(self._cfg.get("fact_limit", 40)))
        pending = await db.get_ai_facts(self.user_id, chat_id, limit=5, statuses=("pending",))

        text = event.raw_text or ""
        no_memory = False
        if E.needs_no_memory_hint(text):
            # «آیا از قبل چیزی از این موضوع می‌دانم؟»
            # فقط دانسته‌های واقعی (خلاصه/فکت) و پیام‌های قدیمی‌تر — نه همین
            # پیامی که الان ثبت شد، وگرنه همیشه فکر می‌کرد می‌داند.
            hits = await db.search_ai_memory(
                self.user_id, chat_id, text, limit=3,
                exclude_id=event.message.id, kinds=("note", "fact"),
            )
            no_memory = not hits

        mode = E.norm_mode(self._cfg.get("mode", "عادی")) or "عادی"
        now_line = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        my_name = await self._my_name()
        messages = E.build_messages(
            my_name=my_name, persona=self._cfg.get("persona", ""), mode=mode,
            settings=settings, notes=notes, facts=facts, pending=pending,
            history=history, now_line=now_line, no_memory=no_memory,
            incoming_text=text,
        )

        temperature = E.MODES.get(mode, {}).get("temperature", 0.8)
        if len((text or "").strip()) <= 20:
            # پیام کوتاه/مبهم → خلاقیت کمتر، جواب مرتبط‌تر
            temperature = max(0.35, min(temperature, 0.5))
        try:
            reply, provider = await ai_providers.chat(
                messages, config=self._cfg, temperature=temperature,
                max_tokens=int(self._cfg.get("max_reply_tokens", 300) or 300),
                attempts=int(self._cfg.get("retry_attempts", 2) or 1),
                delay=float(self._cfg.get("retry_delay", 3.0) or 0.0),
            )
        except Exception as e:      # noqa: BLE001
            # هر خطای پیش‌بینی‌نشده هم به «پاسخ جانشین» می‌رسد، نه سکوت
            self.logger.error(f"provider call crashed: {type(e).__name__}: {e}")
            reply, provider = None, None

        if not reply:
            # ── هیچ سرویس جواب نداد ──
            # کاربر: «هیچ‌وقت جایگزین رو بدون اجازه نفرست، حتی توی حالت خودکار.»
            # پس: خودکار هرگز جایگزین نمی‌فرستد؛ در حالت پیشنهاد (draft) به‌عنوان
            # پیشنهاد نشان داده می‌شود (تصمیم با خودت) و اگر خودت
            # «پاسخ جانشین» را روشن کرده باشی، همان می‌رود.
            if self._cfg.get("fallback_replies"):
                reply = random.choice(FALLBACK_REPLIES)
                self.logger.warning("all providers failed — fallback enabled by user")
                await self._notify_owner(
                    "⚠️ <b>هیچ سرویس AI جواب نداد</b> — چون «پاسخ جانشین» را "
                    "روشن کرده‌ای، یک پاسخ معمولی فرستاده شد.\n"
                    "سرویس‌ها و کلیدها را با <code>.ai وضعیت</code> چک کن."
                )
            else:
                self.logger.warning("all providers failed — no reply sent (fallback disabled)")
                await self._no_reply_notice(chat_id, event, profile)
                return None

        reply = E.clean_reply(reply)
        # فیلتر ایموجی: سطح کاربر + لیست ایموجی‌های خودش (مدل‌ها همیشه
        # حرف‌گوش‌کن نیستند، پس اجبار می‌کنیم)
        reply = E.strip_emoji(reply, settings.get("emoji_level", 1),
                              settings.get("allowed_emojis"))
        if not reply:
            return None
        self.logger.info(f"AI reply ({provider or 'fallback'}) in {chat_id}: {reply[:60]}")
        return reply

    # ═══════════ ارسال ═══════════

    async def _send_to_chat(self, chat_id, reply: str, reply_to: int | None = None) -> None:
        """ارسال انسانی: تایپینگ + تأخیر + تکه‌تکه (پیام اول ریپلای روی پیام طرف)"""
        parts = E.split_messages(reply)
        speed = float(self._cfg.get("typing_speed", 11.0))
        for i, part in enumerate(parts):
            delay = E.typing_seconds(part, speed,
                                     float(self._cfg.get("min_delay", 1.2)),
                                     float(self._cfg.get("max_delay", 4.5)))
            try:
                async with self.client.action(chat_id, "typing"):
                    await asyncio.sleep(delay)
                # فقط قطعه‌ی اول ریپلای می‌شود؛ بقیه پیام‌های ساده‌اند
                await self.client.send_message(
                    chat_id, part, reply_to=reply_to if i == 0 else None)
                # ⚠️ این‌جا _last_activity را ست نکن! آن برای پیام‌های *خودم*
                # است (تا وقتی دارم خودم چت می‌کنم AI وارد نشود). اگر پاسخ AI
                # هم فعالیتم حساب می‌شد، بعد از هر جواب ۹۰ ثانیه در آن چت
                # ساکت می‌ماند — یعنی در گفت‌وگوی دوطرفه عملاً هیچ‌وقت جواب
                # نمی‌داد.
                await db.add_ai_message(self.user_id, chat_id, part, is_out=True)
            except FloodWaitError as e:
                self.logger.warning(f"flood on send, waiting {e.seconds}s")
                await asyncio.sleep(e.seconds + 1)
                return
            except Exception as e:
                self.logger.error(f"send failed: {type(e).__name__}: {e}")
                return
            if i < len(parts) - 1:
                await asyncio.sleep(random.uniform(0.6, 1.6))

    async def _send_draft(self, event, profile: dict, reply: str) -> None:
        """پیش‌فرض: پاسخ به پیوی ربات می‌رود تا من تایید کنم"""
        draft_id = _next_draft_id()
        DRAFTS[draft_id] = {
            "user_id": self.user_id,
            "chat_id": event.chat_id,
            "name": profile.get("target_name") or str(event.chat_id),
            "incoming": (event.raw_text or "")[:300],
            "reply": reply,
            "reply_to": (event.message.id
                         if self._cfg.get("reply_to_incoming", True) else None),
            "created": time.time(),
        }
        if len(DRAFTS) > 50:       # جلوگیری از رشد بی‌نهایت
            for k in sorted(DRAFTS, key=lambda k: DRAFTS[k]["created"])[:10]:
                DRAFTS.pop(k, None)

        text = (
            f"🧠 <b>پیشنهاد پاسخ</b> → {self._esc(profile.get('target_name') or event.chat_id)}\n\n"
            f"🗣 پیام او: {self._esc((event.raw_text or '')[:200])}\n\n"
            f"✅ پاسخ پیشنهادی:\n{self._esc(reply)}"
        )
        await self._notify_owner(text, draft_id=draft_id)

    async def _notify_owner(self, text: str, draft_id: str | None = None) -> bool:
        """اعلان به پیوی ربات کنترلی (فالبک: سیو مسیج) — True اگر تحویل شد"""
        sent = False
        if self._owner_tg:
            kwargs = {}
            if draft_id:
                kwargs = self._draft_keyboard(draft_id)
            sent = await runtime.notify_user(self._owner_tg, text, **kwargs)
        if not sent:
            try:
                await self.client.send_message("me", text, parse_mode="html")
                sent = True
            except Exception as e:
                self.logger.error(f"notify failed: {e}")
        return sent

    def _draft_keyboard(self, draft_id: str) -> dict:
        """کیبورد دکمه‌ای برای پیش‌نویس (با telegram.InlineKeyboardMarkup)"""
        try:
            from telegram import InlineKeyboardMarkup
            from bot.ui_theme import styled_button
            kb = InlineKeyboardMarkup([[
                styled_button("✅ ارسال", callback_data=f"ai_send:{draft_id}", style="success"),
                styled_button("✏️ ویرایش", callback_data=f"ai_edit:{draft_id}"),
                styled_button("🗑 رد", callback_data=f"ai_drop:{draft_id}", style="danger"),
            ]])
            return {"reply_markup": kb}
        except Exception:
            return {}

    @staticmethod
    def _esc(text) -> str:
        import html
        return html.escape(str(text or ""))

    # ═══════════ کامندها ═══════════

    @staticmethod
    def _is_explicit_ai_reply_command(raw_text: str) -> bool:
        """تشخیص دستور صریح مدیریت پاسخ هوشمند (.تنظیم یا زیرفرمان‌های .ai) بدون تداخل با .ai <پرامپت>."""
        text = (raw_text or "").strip()
        if re.match(r"^\.تنظیم\s+(?:مود|سطح|ایموجی)", text):
            return True
        m = re.match(r"^\.ai(?:\s+([\s\S]+))?$", text, re.IGNORECASE)
        if not m:
            return False
        parts = (m.group(1) or "").strip().split(maxsplit=1)
        sub = parts[0].lower() if parts else ""
        return sub in {
            "روشن", "on", "خاموش", "off", "بس", "ساکت", "وضعیت", "status",
            "شخص", "جایگاه", "رابطه", "خودکار", "auto", "دستی", "manual",
            "مود", "mode", "سطح", "level", "ایموجی", "اموجی", "emoji",
            "نام", "اسم", "name", "چرا", "why", "سکوت", "ساعات", "quiet",
            "سقف", "limit", "limits", "مکث", "فاصله", "idle",
            "منطقه", "تایم‌زون", "timezone", "همه", "همه‌ی", "allprivate",
            "سرچ", "search", "حافظه", "memory", "سبک‌سازی", "سبک", "compact",
            "فراموش", "فراموشی", "forget", "کلید", "provider", "سرویس",
        }

    async def _on_command(self, event):
        try:
            if not getattr(event, "out", True):
                return
            if self._is_explicit_ai_reply_command(getattr(event, "raw_text", "") or ""):
                if not await self._require_entitlement(event, "ai_reply"):
                    return
            else:
                if not await self._is_entitled("ai_reply"):
                    return
            await self._load_config()      # هم‌گام‌سازی با تغییرات پنل پیوی ربات
            self._cmd_notice_sent = False
            await self._handle_command(event)
        except Exception as e:
            self.logger.error(f"command error: {type(e).__name__}: {e}")
        finally:
            # پیام دستور در چت خودِ مخاطب می‌ماند (مثل «.ai روشن») و برای او
            # دیده می‌شود؛ اگر جوابش در پیوی ربات تحویل شده باشد، پاکش می‌کنیم
            # تا هم چت شلوغ نشود و هم چیزی لو نرود.
            if getattr(self, "_cmd_notice_sent", False):
                try:
                    await event.delete()
                except Exception:
                    try:
                        await self.client.delete_messages(event.chat_id, [event.message.id])
                    except Exception as e:
                        self.logger.debug(f"command delete failed: {e}")

    async def _handle_command(self, event):
        text = (event.raw_text or "").strip()
        chat_id = event.chat_id
        profile = await db.get_ai_profile(self.user_id, chat_id)
        arg = ""

        m = re.match(r"^\.تنظیم\s+مود(?:\s+([\s\S]+))?$", text)
        if m:
            await self._cmd_set_mode(event, (m.group(1) or "").strip(), profile, chat_id)
            return
        m = re.match(r"^\.تنظیم\s+سطح(?:\s+(\d+))?$", text)
        if m:
            await self._cmd_set_tone(event, (m.group(1) or "").strip(), profile, chat_id)
            return
        m = re.match(r"^\.تنظیم\s+ایموجی(?:\s+([\s\S]+))?$", text)
        if m:
            await self._cmd_set_emoji(event, (m.group(1) or "").strip(), profile, chat_id)
            return
        m = re.match(r"^\.ai(?:\s+([\s\S]+))?$", text)
        if not m:
            return

        parts = (m.group(1) or "").strip().split(maxsplit=1)
        sub = parts[0] if parts else ""
        arg = parts[1].strip() if len(parts) > 1 else ""

        if sub in ("روشن", "on"):
            await self._cmd_enable(event, profile, chat_id)
        elif sub in ("خاموش", "off"):
            await self._cmd_disable(event, chat_id)
        elif sub in ("بس", "ساکت"):
            self._paused.add(chat_id)
            await self._reply_notify(f"🤐 در این چت ساکت شدم. برای فعال‌کردن: <code>.ai روشن</code>")
        elif sub in ("وضعیت", "status") or (not sub and not getattr(event, "is_reply", False)):
            await self._cmd_status(event, chat_id)
        elif sub in ("شخص", "جایگاه", "رابطه"):
            await self._cmd_relationship(event, arg, profile, chat_id)
        elif sub in ("خودکار", "auto"):
            await db.set_ai_auto_mode(self.user_id, chat_id, True)
            note = ""
            if self._cfg.get("draft_only", True):
                # کلید کلی «فقط پیش‌نویس» هم باید باز شود، وگرنه این دستور
                # هیچ اثری ندارد و کاربر فکر می‌کند خودکار کار نمی‌کند.
                await self._save_config(draft_only=False)
                note = "\n(حالت کلی هم شد «خودکار» — از پنل پیوی ربات هم قابل تغییر است)"
            await self._reply_notify(
                "⚡ از این به بعد در این چت <b>خودکار</b> جواب می‌دم (بدون تایید)." + note)
        elif sub in ("دستی", "manual"):
            await db.set_ai_auto_mode(self.user_id, chat_id, False)
            await self._reply_notify("👤 برگشت به حالت <b>پیشنهاد</b>: اول به خودت نشون می‌دم.")
        elif sub in ("مود", "mode"):
            await self._cmd_set_mode(event, arg, profile, chat_id)
        elif sub in ("سطح", "level"):
            await self._cmd_set_tone(event, arg, profile, chat_id)
        elif sub in ("ایموجی", "اموجی", "emoji"):
            await self._cmd_set_emoji(event, arg, profile, chat_id)
        elif sub in ("نام", "اسم", "name"):
            await self._cmd_set_name(event, arg, profile, chat_id)
        elif sub in ("چرا", "why", "وضعیت کامل"):
            await self._cmd_why(event, profile, chat_id)
        elif sub in ("سکوت", "ساعات", "quiet"):
            await self._cmd_set_quiet(event, arg, profile, chat_id)
        elif sub in ("سقف", "limit", "limits"):
            await self._cmd_set_limits(event, arg)
        elif sub in ("مکث", "فاصله", "idle"):
            await self._cmd_set_idle(event, arg, profile, chat_id)
        elif sub in ("منطقه", "تایم‌زون", "timezone"):
            await self._cmd_set_timezone(event, arg)
        elif sub in ("همه", "همه‌ی پیوی", "allprivate"):
            await self._cmd_all_private(event, arg)
        elif sub in ("سرچ", "search"):
            await self._cmd_search(event, arg, chat_id)
        elif sub in ("حافظه", "memory"):
            await self._cmd_memory(event, chat_id)
        elif sub in ("سبک‌سازی", "سبک", "compact"):
            await self._cmd_compact(event, chat_id)
        elif sub in ("فراموش", "فراموشی", "forget"):
            await self._cmd_forget(event, arg, chat_id)
        elif sub in ("کلید", "provider", "سرویس"):
            await self._cmd_providers(event)
        else:
            if await self._is_entitled("ai_prompt"):
                return
            key_hint = "کلید، " if await self._is_owner_admin() else ""
            await self._reply_notify(
                "❓ زیرفرمان‌ها: روشن، خاموش، وضعیت، چرا، شخص، نام، خودکار، دستی، "
                "مود، سطح، ایموجی، سکوت، سقف، مکث، منطقه، همه، سرچ، حافظه، "
                f"سبک‌سازی، فراموش، {key_hint}بس")

    async def enable_chat(self, event, chat_id: int) -> None:
        """
        فعال‌کردن AI در همین چت (API عمومی برای پلاگین پنل).
        پنل نباید متد خصوصی را صدا بزند؛ اگر فردا اسم عوض شود، می‌شکند.
        """
        profile = await db.get_ai_profile(self.user_id, chat_id)
        await self._cmd_enable(event, profile, chat_id)

    async def set_all_private(self, event, arg: str) -> None:
        """روشن/خاموش کردن «همه‌ی پیوی‌ها» (API عمومی برای پنل)"""
        await self._cmd_all_private(event, arg)

    async def _cmd_enable(self, event, profile, chat_id):
        self._paused.discard(chat_id)
        self._streak[chat_id] = 0
        self._streak_cool.pop(chat_id, None)
        self._busy.discard(chat_id)
        self._busy_since.pop(chat_id, None)
        if profile is None:
            profile = await self._create_default_profile(event)
        else:
            await db.upsert_ai_profile(self.user_id, chat_id, enabled=True)
        rel = E.RELATIONSHIPS.get(profile.get("relationship", "familiar"), {})
        enemy_note = ""
        try:
            from core.plugin_manager import get_active_plugins
            ar = get_active_plugins(self.user_id).get("auto_response")
            if ar is not None and chat_id in getattr(ar, "_enemies", {}):
                enemy_note = ("\n\n⚠️ این شخص در «لیست دشمن» است؛ تا وقتی آن‌جاست "
                              "AI جواب نمی‌دهد. برای آزاد کردن: ریپلای روی پیامش + "
                              "<code>.دشمن حذف</code>")
        except Exception as e:
            self.logger.debug(f"auto_response check skipped: {e}")
        await self._reply_notify(
            f"✅ پاسخ هوشمند در این چت روشن شد.\n"
            f"👤 جایگاه فعلی: <b>{rel.get('label', 'آشنا')}</b> "
            f"(عوض کردن: <code>.ai شخص رفیق نزدیک</code>)\n"
            f"🎭 مود: <b>{self._cfg.get('mode', 'عادی')}</b> · "
            f"سطح: <b>{E.TONE_LABELS.get(int(self._cfg.get('tone_level', 2)))}</b>\n"
            f"🧪 فعلاً پاسخ‌ها به پیوی ربات می‌آید تا تایید کنی (خودکار: <code>.ai خودکار</code>)"
            + enemy_note
        )

    async def _cmd_disable(self, event, chat_id):
        await db.upsert_ai_profile(self.user_id, chat_id, enabled=False)
        await self._reply_notify("❌ پاسخ هوشمند در این چت خاموش شد.")

    async def _cmd_status(self, event, chat_id):
        profile = await db.get_ai_profile(self.user_id, chat_id)
        counts = await db.count_ai_memory(self.user_id, chat_id)
        rel = E.RELATIONSHIPS.get((profile or {}).get("relationship", "familiar"), {})
        providers = ai_providers.load_providers(self._cfg)
        idle_now, idle_src = self._idle_for(chat_id, profile)
        srv_text = (
            (', '.join(p.name for p in providers) or 'تنظیم نشده')
            if await self._is_owner_admin()
            else ('فعال ✅' if providers else 'موقتاً در دسترس نیست')
        )
        await self._reply_notify(
            f"🧠 <b>وضعیت پاسخ هوشمند</b>\n"
            f"چت: <code>{chat_id}</code> — {'روشن ✅' if (profile or {}).get('enabled', False) else 'خاموش ❌'}\n"
            f"جایگاه: <b>{rel.get('label', '—')}</b>\n"
            f"مود: <b>{self._cfg.get('mode', 'عادی')}</b> · "
            f"سطح: <b>{E.TONE_LABELS.get(int(self._cfg.get('tone_level', 2)), '—')}</b>\n"
            f"ارسال: <b>{'خودکار' if (profile or {}).get('auto_mode') else 'پیشنهاد به من'}</b>\n"
            f"✋ مکث: <b>{idle_now} ثانیه</b> ({self._esc(idle_src)})\n"
            f"حافظه: {counts['msg']} پیام · {counts['note']} خلاصه · {counts['fact']} فکت\n"
            f"سرویس: {srv_text}"
        )

    async def _cmd_relationship(self, event, arg, profile, chat_id):
        key = E.norm_relationship(arg)
        if not key:
            opts = " · ".join(f"<code>{v['label']}</code>" for v in E.RELATIONSHIPS.values())
            await self._reply_notify(f"جایگاه‌های موجود:\n{opts}\n\nمثال: <code>.ai شخص رفیق نزدیک</code>")
            return
        await db.upsert_ai_profile(self.user_id, chat_id, relationship=key)
        await self._reply_notify(
            f"✅ جایگاه این شخص شد: <b>{E.RELATIONSHIPS[key]['label']}</b>\n"
            f"لحن پیش‌فرض: {E.RELATIONSHIPS[key]['style']}"
        )

    async def _cmd_set_mode(self, event, arg, profile, chat_id):
        mode = E.norm_mode(arg)
        if not mode:
            modes = " · ".join(f"<code>{m}</code>" for m in E.MODES)
            await self._reply_notify(f"🎭 مودها:\n{modes}\n\nمثال: <code>.تنظیم مود playfull</code>")
            return
        await self._save_config(mode=mode)
        await self._reply_notify(f"🎭 مود شد <b>{mode}</b> — {E.MODES[mode]['desc']}")

    async def _cmd_set_tone(self, event, arg, profile, chat_id):
        if not arg.isdigit() or not (0 <= int(arg) <= 3):
            lines = "\n".join(f"<code>{k}</code> — {v}" for k, v in E.TONE_LABELS.items())
            await self._reply_notify(f"🌡 سطح آزادی بیان:\n{lines}\n\nمثال: <code>.تنظیم سطح 2</code>")
            return
        level = int(arg)
        if profile:
            await db.upsert_ai_profile(self.user_id, chat_id, tone_level=level)
            where = "همین چت"
        else:
            await self._save_config(tone_level=level)
            where = "همه‌ی چت‌ها"
        await self._reply_notify(f"🌡 سطح {level} ({where}): {E.TONE_LABELS[level]}")

    async def _cmd_why(self, event, profile, chat_id):
        """
        «چرا جواب نمی‌دهی؟» — همه‌ی شرط‌ها را یکی‌یکی چک می‌کند و می‌گوید
        کدام‌شان جلوی پاسخ را گرفته است.
        """
        from core.version import code_version, feature_summary
        lines = ["🩺 <b>وضعیت پاسخ‌دهی در این چت</b>\n"]
        blocked = []

        # قابلیت روشن است؟
        if not self._cfg.get("_enabled"):
            blocked.append("قابلیت «هوش مصنوعی» خاموش است")
        # پروفایل/چت
        if profile is None:
            lines.append("• این چت در فهرست مخاطبین نیست (روشن کن: <code>.ai روشن</code>)")
            blocked.append("چت فعال نیست")
        else:
            state = "🟢 فعال" if profile.get("enabled", True) else "🔴 خاموش"
            lines.append(f"• وضعیت چت: {state}")
            if not profile.get("enabled", True):
                blocked.append("در این چت خاموش است")
            rel = E.RELATIONSHIPS.get(profile.get("relationship") or "familiar", {})
            lines.append(f"• جایگاه: {self._esc(rel.get('label', '—'))}"
                         f" · نام: {self._esc(profile.get('target_name') or '—')}")
            auto = bool(profile.get("auto_mode")) and not self._cfg.get("draft_only", True)
            mode_txt = "خودکار ⚡" if auto else "پیشنهاد به خودم 📤"
            lines.append(f"• حالت ارسال: {mode_txt}"
                         + ("" if not profile.get("auto_mode") or auto
                            else " (کلید کلی «فقط پیشنویس» روشن است)"))
        # سکوت دستی
        if chat_id in self._paused:
            lines.append("• 🤐 با «#ساکت» ساکت شده — فعال‌سازی: <code>.ai روشن</code>")
            blocked.append("با #ساکت ساکت شده")
        # دشمن (مهم‌ترین علت پنهانِ «جواب نمی‌دهد»)
        try:
            from core.plugin_manager import get_active_plugins
            ar = get_active_plugins(self.user_id).get("auto_response")
            enemies = getattr(ar, "_enemies", {}) if ar is not None else {}
            if chat_id in enemies or (profile or {}).get("target_id") in enemies:
                lines.append("• 💬 این شخص در «لیست دشمن» است → AI جواب نمی‌دهد")
                lines.append("   برای آزاد کردن: ریپلای روی پیامش + <code>.دشمن حذف</code>")
                blocked.append("در لیست دشمن")
        except Exception as e:
            self.logger.debug(f"auto_response check skipped: {e}")
        # ساعت سکوت
        now_local = self._local_now()
        lines.append(f"• 🕐 ساعت من: {now_local.strftime('%H:%M')} "
                     f"({self._esc(self._cfg.get('timezone') or 'وقت سرور')})")
        if self._in_quiet_hours():
            lines.append(f"• 😴 الان در بازه‌ی سکوت هستم "
                         f"(<code>{self._esc(self._cfg.get('quiet_hours'))}</code>)")
            blocked.append("ساعت سکوت")
        # سقف مصرف
        ok_q, why_q = self._quota_ok(chat_id)
        lines.append(f"• 📊 مصرف {self._esc(self._quota_state(chat_id))}")
        lines.append(f"• 📊 مصرف {self._esc(self._quota_state())}")
        if not ok_q:
            lines.append(f"• 🚦 {self._esc(why_q)}")
            blocked.append(why_q)
        # فعالیت خودم (مکث هر مخاطب جدا از پیش‌فرض کلی)
        idle_gate, idle_src = self._idle_for(chat_id, profile)
        idle = time.time() - self._last_activity.get(chat_id, 0)
        if idle_gate and idle < idle_gate:
            left = int(idle_gate - idle) + 1
            lines.append(f"• ✋ خودم {int(idle)} ثانیه پیش در چت پیام دادم "
                         f"→ {left} ثانیه دیگر وارد می‌شوم "
                         f"(مکث = {idle_gate} ثانیه · {self._esc(idle_src)} · "
                         "تغییر: <code>.ai مکث 5</code>)")
            blocked.append("خودم تازه پیام داده‌ام")
        else:
            lines.append(f"• ✋ مکث بعد از پیام خودم: {idle_gate} ثانیه "
                         f"({self._esc(idle_src)})")
        if self._queued.get(chat_id):
            lines.append(f"• 📥 {len(self._queued[chat_id])} پیام در صف — "
                         "بعد از این پاسخ، خودکار جوابشان را می‌دهم")
        adm = await self._is_owner_admin()
        providers = ai_providers.load_providers(self._cfg)
        if adm:
            lines.append(f"• 🔑 سرویس‌ها: {len(providers)}"
                         + ("" if providers else " ❌ تنظیم نشده"))
        elif not providers:
            lines.append("• 🤖 سرویس هوش مصنوعی موقتاً در دسترس نیست")
        if not providers:
            blocked.append("سرویس AI در دسترس نیست")

        lines.append("")
        if blocked:
            lines.append("⛔ <b>جواب نداده‌ام چون:</b> " + " · ".join(dict.fromkeys(blocked)))
        else:
            lines.append("✅ الان هیچ مانعی نیست — پیام بعدی را جواب می‌دهم.")
        if adm:
            lines.append(f"\n📦 نسخه‌ی کد: <code>{self._esc(code_version())}</code> "
                         f"({self._esc(feature_summary())})")
            # برای مقایسه: آخرین خطاهای سرویس
            errs = {k: v for k, v in ai_providers.last_errors().items() if v}
            if errs:
                lines.append("\n⚠️ آخرین خطای سرویس‌ها:")
                for name, err in list(errs.items())[:3]:
                    lines.append(f"  • {self._esc(name)}: {self._esc(err)}")
        await self._reply_notify("\n".join(lines))

    async def _cmd_set_quiet(self, event, arg, profile, chat_id):
        """ساعات سکوت: .ai سکوت 1-8 | .ai سکوت خاموش"""
        raw = (arg or "").strip()
        cur = self._cfg.get("quiet_hours")
        if not raw:
            await self._reply_notify(
                f"😴 بازه‌ی سکوت فعلی: <code>{self._esc(cur)}</code> "
                f"به وقت <code>{self._esc(self._cfg.get('timezone') or 'سرور')}</code>\n\n"
                "• \u200f<code>.ai سکوت 1-8</code> — از ۱ شب تا ۸ صبح ساکت\n"
                "• \u200f<code>.ai سکوت 23-7</code> — بازه‌ی شب‌رو\n"
                "• \u200f<code>.ai سکوت خاموش</code> — همیشه جواب بده\n"
                "💡 ساعت به وقت <b>خودت</b> حساب می‌شود، نه وقت سرور.")
            return
        if raw in ("خاموش", "off", "-", "0"):
            await self._save_config(quiet_hours="")
            await self._reply_notify("😴 ساعت سکوت خاموش شد — هر ساعتی جواب می‌دهم.")
            return
        m = re.match(r"^(\d{1,2})\s*[-–]\s*(\d{1,2})$", raw)
        if not m or not (0 <= int(m.group(1)) <= 23 and 0 <= int(m.group(2)) <= 24):
            await self._reply_notify("❓ قالب درست: <code>.ai سکوت 1-8</code> یا <code>.ai سکوت خاموش</code>")
            return
        await self._save_config(quiet_hours=f"{int(m.group(1))}-{int(m.group(2))}")
        await self._reply_notify(
            f"😴 ساعت سکوت شد <code>{int(m.group(1))}-{int(m.group(2))}</code> "
            f"به وقت <code>{self._esc(self._cfg.get('timezone') or 'سرور')}</code>")

    async def _cmd_set_limits(self, event, arg):
        """
        «.ai سقف 30 400 3000» → سقف همین چت (دقیقه/ساعت/روز)
        «.ai سقف کل 60 1200 9000» → سقف کل اکانت (ایمنی، همه‌ی چت‌ها با هم)
        """
        parts = (arg or "").split()
        scope = "chat"
        if parts and parts[0] in ("کل", "اکانت", "global", "همه"):
            scope = "global"
            parts = parts[1:]

        pfx = "global_" if scope == "global" else ""
        title = "کل اکانت" if scope == "global" else "این چت"
        cur = (int(self._cfg.get(f"{pfx}rpm", 60 if scope == "global" else 20)),
               int(self._cfg.get(f"{pfx}rph", 1200 if scope == "global" else 240)),
               int(self._cfg.get(f"{pfx}rpd", 9000 if scope == "global" else 1500)))

        if not parts:
            await self._reply_notify(
                f"🚦 <b>سقف‌های فعلی</b>\n"
                f"• این چت: دقیقه <b>{self._cfg.get('rpm', 20)}</b> · "
                f"ساعت <b>{self._cfg.get('rph', 240)}</b> · "
                f"روز <b>{self._cfg.get('rpd', 1500)}</b>\n"
                f"• کل اکانت: دقیقه <b>{self._cfg.get('global_rpm', 60)}</b> · "
                f"ساعت <b>{self._cfg.get('global_rph', 1200)}</b> · "
                f"روز <b>{self._cfg.get('global_rpd', 9000)}</b>\n\n"
                f"مصرف: {self._esc(self._quota_state())}\n"
                f"مصرف همین چت: {self._esc(self._quota_state(event.chat_id))}\n\n"
                "💡 سقف هر چت جداگانه است؛ چت پرحرف بقیه را ساکت نمی‌کند.\n"
                "تغییر این چت: <code>.ai سقف 30 400 3000</code>\n"
                "تغییر کل اکانت: <code>.ai سقف کل 60 1200 9000</code>")
            return
        try:
            vals = [int(x) for x in parts[:3]]
        except ValueError:
            await self._reply_notify("❓ مثال: <code>.ai سقف 30 400 3000</code>")
            return
        if len(vals) < 3:
            await self._reply_notify(f"❓ هر سه عدد لازم است برای «{title}»: "
                                     "<code>.ai سقف 30 400 3000</code>")
            return
        rpm = max(1, min(vals[0], 600))
        rph = max(rpm, min(vals[1], 10000))
        rpd = max(rph, min(vals[2], 100000))
        await self._save_config(**{f"{pfx}rpm": rpm, f"{pfx}rph": rph, f"{pfx}rpd": rpd})
        await self._reply_notify(
            f"🚦 سقف <b>{title}</b> شد: دقیقه {rpm} · ساعت {rph} · روز {rpd}"
            + ("\n(سقف کل اکانت فقط برای ایمنی ضدبن است)" if scope == "global" else ""))

    async def _cmd_set_idle(self, event, arg, profile, chat_id):
        """
        «.ai مکث 90»  → مکث مخصوص همین مخاطب
        «.ai مکث پیش‌فرض» → برگشت به پیش‌فرض کلی
        «.ai مکث خاموش» → بی‌مکث برای همین مخاطب
        """
        raw = (arg or "").strip()
        eff, src = self._idle_for(chat_id, profile)
        default = int(self._cfg.get("owner_idle_seconds", 90) or 0)
        if not raw:
            own = (profile or {}).get("idle_seconds")
            await self._reply_notify(
                f"✋ <b>مکث این مخاطب:</b> {eff} ثانیه ({self._esc(src)})\n"
                f"• پیش‌فرض کلی: {default} ثانیه\n"
                + (f"• تنظیم اختصاصی این شخص: {own} ثانیه\n"
                   if own is not None and int(own) >= 0 else "")
                + "\n• \u200f<code>.ai مکث 30</code> — فقط برای همین شخص\n"
                "• \u200f<code>.ai مکث خاموش</code> — بی‌مکث برای همین شخص\n"
                "• \u200f<code>.ai مکث پیش‌فرض</code> — برگشت به پیش‌فرض کلی\n\n"
                "💡 مکث یعنی بعد از این‌که <b>خودت</b> در چت پیام دادی، AI چند "
                "ثانیه بعد وارد شود. پاسخ‌های خود AI مکث نمی‌سازند.")
            return

        if raw in ("پیش‌فرض", "پیش‌فرض کلی", "default", "خودکار"):
            await db.upsert_ai_profile(self.user_id, chat_id, idle_seconds=-1)
            await self._reply_notify(
                f"↩️ مکث این مخاطب شد «مثل بقیه» ({default} ثانیه).")
            return

        if raw in ("خاموش", "off", "0", "-"):
            await db.upsert_ai_profile(self.user_id, chat_id, idle_seconds=0)
            await self._reply_notify(
                "✋ برای همین شخص مکث را برداشتم — بلافاصله جواب می‌دهم.")
            return

        try:
            secs = int(raw)
        except ValueError:
            await self._reply_notify(
                "❓ مثال: <code>.ai مکث 30</code> · <code>.ai مکث خاموش</code> · "
                "<code>.ai مکث پیش‌فرض</code>")
            return
        secs = max(0, min(secs, 3600))
        await db.upsert_ai_profile(self.user_id, chat_id, idle_seconds=secs)
        await self._reply_notify(
            f"✋ برای <b>همین مخاطب</b> مکث {secs} ثانیه شد. "
            "(پیش‌فرض کلی برای بقیه دست‌نخورده است)")

    async def _cmd_set_timezone(self, event, arg):
        """«.ai منطقه Asia/Tehran» — مبنای ساعت سکوت"""
        raw = (arg or "").strip()
        if not raw:
            await self._reply_notify(
                f"🌍 منطقه‌ی زمانی فعلی: <code>{self._esc(self._cfg.get('timezone') or 'سرور')}</code>\n"
                "ساعت سکوت به این وقت حساب می‌شود. مثال:\n"
                "\u200f<code>.ai منطقه Asia/Tehran</code> · <code>.ai منطقه Europe/Berlin</code>")
            return
        try:
            from zoneinfo import ZoneInfo
            ZoneInfo(raw)
        except Exception:
            await self._reply_notify(
                f"❌ منطقه‌ی «{self._esc(raw)}» شناخته نشد. "
                "مثال درست: <code>Asia/Tehran</code>")
            return
        await self._save_config(timezone=raw)
        now = self._local_now().strftime("%H:%M")
        await self._reply_notify(f"🌍 منطقه‌ی زمانی شد <code>{self._esc(raw)}</code> — ساعت الان: {now}")

    async def _cmd_all_private(self, event, arg):
        """
        «همه‌ی پیوی‌ها»: AI در هر پیوی جدید خودکار فعال می‌شود و آن چت
        خودش در فهرست مخاطبین می‌آید.
        """
        raw = (arg or "").strip()
        cur = bool(self._cfg.get("all_private"))
        if not raw:
            await self._reply_notify(
                f"🌍 حالت «همه‌ی پیوی‌ها»: <b>{'روشن' if cur else 'خاموش'}</b>\n\n"
                "اگر روشن باشد، در هر پیوی تازه‌ای خودکار جواب می‌دهم و آن چت "
                "خودش به «مخاطبین و حافظه» اضافه می‌شود.\n"
                "تغییر: <code>.ai همه روشن</code> یا <code>.ai همه خاموش</code>")
            return
        new = raw in ("روشن", "on", "yes", "1", "فعال")
        if raw not in ("روشن", "on", "yes", "1", "فعال", "خاموش", "off", "no", "0", "غیرفعال"):
            await self._reply_notify("❓ قالب: \u200f<code>.ai همه روشن</code> یا <code>.ai همه خاموش</code>")
            return
        await self._save_config(all_private=new)
        await self._reply_notify(
            f"🌍 حالت «همه‌ی پیوی‌ها» {'روشن شد ✅' if new else 'خاموش شد ❌'}"
            + ("\nاز این به بعد هر پیوی جدیدی که پیام بدهد، خودکار جواب می‌گیرد "
               "و در فهرست مخاطبین می‌آید." if new else ""))

    async def _cmd_set_name(self, event, arg, profile, chat_id):
        """
        نام این مخاطب را دستی تعیین می‌کند:
          .ai نام علی        → از این به بعد او را «علی» می‌شناسم
          .ai نام خودکار     → برگشت به نام واقعی تلگرام
        """
        name = (arg or "").strip()
        overrides = dict(self._cfg.get("name_overrides") or {})
        if not name:
            cur = overrides.get(str(chat_id)) or (profile or {}).get("target_name") or "—"
            await self._reply_notify(
                f"📛 نام فعلی این مخاطب: <b>{self._esc(cur)}</b>\n\n"
                f"تغییر: <code>.ai نام علی</code>\n"
                f"برگشت به نام تلگرام: <code>.ai نام خودکار</code>")
            return
        if name in ("خودکار", "auto", "تلگرام", "-"):
            overrides.pop(str(chat_id), None)
            await self._save_config(name_overrides=overrides)
            live = ""
            try:
                # ⚠️ از get_sender استفاده نکن: فرستنده‌ی این پیام خودِ من است
                # (دستور را با اکانت خودم فرستادم)، پس نام *خودم* برمی‌گشت.
                ent = await self.client.get_entity(chat_id)
                first = (getattr(ent, "first_name", "") or "").strip()
                last = (getattr(ent, "last_name", "") or "").strip()
                live = (f"{first} {last}".strip()
                        or (getattr(ent, "title", "") or "").strip()
                        or (getattr(ent, "username", "") or "").strip())
            except Exception as e:
                self.logger.warning(f"get_entity for name failed: {type(e).__name__}")
            if live:
                await db.upsert_ai_profile(self.user_id, chat_id, target_name=live)
            await self._reply_notify(
                f"📛 برگشت به نام تلگرام: <b>{self._esc(live or '—')}</b>"
                + ("" if live else " (اسمی از تلگرام نگرفتم؛ هر پیام جدید خودش دوباره تلاش می‌کند)"))
            return
        if len(name) > 40:
            name = name[:40]
        overrides[str(chat_id)] = name
        await self._save_config(name_overrides=overrides)
        await db.upsert_ai_profile(self.user_id, chat_id, target_name=name)
        await self._reply_notify(f"📛 از این به بعد این مخاطب <b>{self._esc(name)}</b> است.")

    async def _cmd_set_emoji(self, event, arg, profile, chat_id):
        """
        سطح ایموجی را عوض می‌کند؛ اگر arg خودش ایموجی باشد، یعنی «فقط همین‌ها».

          .تنظیم ایموجی ۰ | ۱ | ۲ | ۳   → سطح کلی (همه‌ی چت‌ها)
          .تنظیم ایموجی 😂❤️🙏          → لیست ایموجی‌های مجاز من
          .تنظیم ایموجی هیچ             → لیست را خالی کن (هر ایموجی مجاز می‌شود)
        """
        raw = (arg or "").strip()
        if not raw:
            cur = E.norm_emoji_level(self._cfg.get("emoji_level"), 1)
            allow = self._cfg.get("allowed_emojis") or "—"
            lines = "\n".join(f"<code>{k}</code> — {v}" for k, v in E.EMOJI_LEVELS.items())
            await self._reply_notify(
                f"😊 <b>سطح ایموجی:</b> {cur} — {E.EMOJI_LEVELS[cur]}\n"
                f"😊 <b>ایموجی‌های من:</b> {self._esc(allow)}\n\n{lines}\n\n"
                "مثال: <code>.تنظیم ایموجی 0</code> (بدون ایموجی)\n"
                "برای محدود کردن به ایموجی‌های خودت: <code>.تنظیم ایموجی 😂❤️🙏</code>\n"
                "برای برداشتن محدودیت: <code>.تنظیم ایموجی هیچ</code>")
            return

        emojis = E.parse_emoji_list(raw)
        if emojis:
            if len(emojis) > 20:
                emojis = emojis[:20]
            await self._save_config(allowed_emojis="".join(emojis))
            await self._reply_notify(
                f"😊 از این به بعد فقط از این ایموجی‌ها استفاده می‌کنم: {''.join(emojis)}\n"
                f"هر ایموجی دیگری حذف می‌شود. (سطح فعلی: "
                f"{E.norm_emoji_level(self._cfg.get('emoji_level'), 1)})")
            return

        if raw in ("هیچ", "خالی", "پاک", "بدون", "none", "clear", "off", "-"):
            await self._save_config(allowed_emojis="")
            await self._reply_notify("😊 محدودیت ایموجی برداشته شد (فقط سطح کلی اعمال می‌شود).")
            return

        if raw.isdigit() or raw in ("کم", "متوسط", "زیاد") or E.norm_emoji_level(raw, -1) >= 0:
            level = E.norm_emoji_level(raw, -1)
            if level < 0:
                await self._reply_notify("😊 سطح باید بین ۰ تا ۳ باشد.")
                return
            await self._save_config(emoji_level=level)
            await self._reply_notify(f"😊 سطح ایموجی شد <b>{level}</b> — {E.EMOJI_LEVELS[level]}")
            return

        await self._reply_notify(
            "❓ مثال: <code>.تنظیم ایموجی 0</code> یا <code>.تنظیم ایموجی 😂❤️</code>")

    async def _cmd_search(self, event, arg, chat_id):
        if not arg:
            await self._reply_notify("🔍 مثال: <code>.ai سرچ کوه</code>")
            return
        rows = await db.search_ai_memory(self.user_id, chat_id, arg, limit=10)
        if not rows:
            await self._reply_notify(f"🔍 چیزی درباره‌ی «{self._esc(arg)}» در حافظه نیست.")
            return
        kinds = {"msg": "💬", "note": "📝", "fact": "📌"}
        out = [f"🔍 نتیجه «<b>{self._esc(arg)}</b>» ({len(rows)} مورد):\n"]
        for r in rows:
            who = "من" if r.get("is_out") else "او"
            out.append(f"{kinds.get(r['kind'], '•')} {who}: {self._esc(r['content'][:160])}")
        await self._reply_notify("\n".join(out))

    async def _cmd_memory(self, event, chat_id):
        counts = await db.count_ai_memory(self.user_id, chat_id)
        limit = int(self._cfg.get("raw_limit", 120))
        await self._reply_notify(
            f"🧠 <b>حافظه‌ی این چت</b>\n"
            f"💬 پیام خام: {counts['msg']} (سقف {limit})\n"
            f"📝 خلاصه: {counts['note']}\n"
            f"📌 فکت: {counts['fact']}\n\n"
            f"سبک‌سازی خودکار وقتی پیام خام از سقف بگذرد انجام می‌شود؛ "
            f"دستی: <code>.ai سبک‌سازی</code>\n"
            f"مدیریت فکت‌ها در پیوی ربات → 🧠 هوش مصنوعی"
        )

    async def _cmd_compact(self, event, chat_id):
        await self._reply_notify("🧠 دارم حافظه را سبک می‌کنم…")
        n = await self._maybe_compact(chat_id, force=True)
        await self._reply_notify(f"✅ سبک‌سازی انجام شد ({n} پیام فشرده شد).")

    async def _cmd_forget(self, event, arg, chat_id):
        target = chat_id
        n = await db.delete_ai_memory(self.user_id, target)
        await self._reply_notify(f"🗑 حافظه‌ی این چت پاک شد ({n} رکورد).")

    async def _is_owner_admin(self) -> bool:
        from bot.subscription import is_admin as is_admin_id

        tg = getattr(self, "_owner_tg", None)
        if tg is None:
            owner = await db.get_user_by_id(self.user_id)
            if owner and owner.get("telegram_id"):
                tg = int(owner["telegram_id"])
                self._owner_tg = tg
        return is_admin_id(int(tg or 0))

    async def _cmd_providers(self, event):
        if not await self._is_owner_admin():
            await self._reply_notify("🤖 سرویس هوش مصنوعی به‌صورت خودکار توسط Xp مدیریت می‌شود.")
            return
        providers = ai_providers.load_providers(self._cfg)
        lines = ai_providers.status_lines(providers)
        await self._reply_notify("🔑 <b>سرویس‌های AI</b>\n" + "\n".join(lines) +
                                 "\n\nبرای عوض کردن کلید: <code>AI_PROVIDERS</code> در .env")

    async def _reply_notify(self, text: str) -> bool:
        """خروجی دستورها: در پیوی ربات (چت دستور شلوغ نمی‌شود)"""
        ok = await self._notify_owner(text)
        if ok:
            self._cmd_notice_sent = True
        return ok

    # ═══════════ حافظه: سبک‌سازی ═══════════

    def _raw_count_needed(self, profile: dict) -> bool:
        return True

    async def _compact_loop(self):
        """هر ۱۰ دقیقه چت‌های پرحجم را سبک‌سازی می‌کند"""
        while True:
            try:
                await asyncio.sleep(600)
                if not await self._is_entitled("ai_reply"):
                    continue
                chats = await db.list_ai_chats(self.user_id)
                for c in chats:
                    if c["msgs"] > int(self._cfg.get("raw_limit", 120)):
                        await self._maybe_compact(c["target_id"])
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.logger.warning(f"compact loop error: {e}")

    async def _maybe_compact(self, chat_id: int, force: bool = False) -> int:
        """
        سبک‌سازی: قدیمی‌ترین پیام‌های خام → خلاصه + فکت (با AI) → حذف پیام خام.
        هیچ‌چیز مهمی گم نمی‌شود، فقط فشرده می‌شود.
        """
        keep = int(self._cfg.get("keep_after_compact", 30))
        limit = int(self._cfg.get("raw_limit", 120))
        counts = await db.count_ai_memory(self.user_id, chat_id)
        if not force and counts["msg"] <= limit:
            return 0

        old, cutoff = await db.get_ai_msgs_older_than(self.user_id, chat_id, keep)
        if not old or not cutoff:
            return 0

        profile = await db.get_ai_profile(self.user_id, chat_id) or {}
        name = profile.get("target_name") or str(chat_id)
        lines = [f"{'من' if r['is_out'] else 'او'}: {r['content']}" for r in old]

        summary, facts = "", []
        try:
            raw, _ = await ai_providers.chat(
                E.summarizer_messages(name, lines), config=self._cfg,
                max_tokens=500, temperature=0.3,
            )
            if raw:
                summary, facts = E.parse_summary(raw)
        except Exception as e:
            self.logger.warning(f"summarize failed: {e}")

        if not summary:
            # اگر AI نبود، خلاصه‌ی متنی ساده نگه می‌داریم تا چیزی گم نشود
            summary = "گفت‌وگوی قبلی: " + " | ".join(
                l[:60] for l in lines[-20:]
            )[:800]

        await db.add_ai_note(self.user_id, chat_id, summary,
                             source=f"سبک‌سازی {len(old)} پیام")
        for f in facts:
            status = "pending" if f.startswith("ادعا") else "approved"
            await db.add_ai_fact(self.user_id, chat_id, f, source="خلاصه‌سازی", status=status)

        removed = await db.delete_ai_msgs_upto(self.user_id, chat_id, cutoff)
        self.logger.info(f"compacted {chat_id}: {removed} msgs → 1 note + {len(facts)} facts")

        # محدود کردن تعداد خلاصه‌ها: قدیمی‌ترها در یک خلاصه‌ی «تاریخی» ادغام می‌شوند
        notes = await db.get_ai_notes(self.user_id, chat_id, limit=40)
        if len(notes) > 25:
            merge = notes[12:]
            merged_text = "خلاصه‌ی قدیمی‌تر: " + " ".join(n["content"][:200] for n in merge)[:1500]
            await db.add_ai_note(self.user_id, chat_id, merged_text, source="ادغام خلاصه‌ها")
            for n in merge:
                await db.delete_ai_memory(self.user_id, chat_id, mem_id=n["id"])
        return removed
