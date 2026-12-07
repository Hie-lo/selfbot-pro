"""
پلاگین پنل و راهنما از داخل selfbot
کامندها:
  .پنل        — نمایش وضعیت و قابلیت‌ها
  .راهنما     — لیست کامندها
  .روشن نام   — روشن کردن قابلیت
  .خاموش نام  — خاموش کردن قابلیت
  .وضعیت      — وضعیت اکانت و سرور
"""

import os
import re
import psutil
from telethon import events
from plugins.base import BasePlugin
from database import db

_PROCESS = psutil.Process(os.getpid())
_PROCESS.cpu_percent()  # prime interval baseline for non-blocking cpu_percent()

FEATURE_NAMES = {
    "dice": "🎲 تاس",
    "heart_animation": "❤️ قلب متحرک",
    "save_from_link": "🔗 ذخیره از لینک",
    "forward_channel": "📨 فوروارد کانال",
    "sticker_convert": "🖼 تبدیل استیکر",
    "panel": "⚙️ پنل",
    "banner": "📢 بنر",
    "timed_saver": "⏳ تایم‌دار",
    "anti_delete": "🗑 ضد حذف",
    "anti_edit": "✏️ ضد ویرایش",
    "auto_response": "💬 دشمن",
}

_MANUAL_ALIASES = {
    "تاس": "dice",
    "قلب": "heart_animation",
    "ذخیره": "save_from_link",
    "فوروارد": "forward_channel",
    "استیکر": "sticker_convert",
    "پنل": "panel",
    "بنر": "banner",
    "تایم‌دار": "timed_saver",
    "تایمدار": "timed_saver",
    "ضدحذف": "anti_delete",
    "ضد حذف": "anti_delete",
    "ضدویرایش": "anti_edit",
    "ضد ویرایش": "anti_edit",
    "دشمن": "auto_response",
}


class PanelPlugin(BasePlugin):
    name = "panel"
    description = "پنل و راهنما"
    always_on = True

    async def start(self):
        from core.plugin_manager import (
            ALWAYS_ON_PLUGINS,
            TOGGLEABLE_PLUGINS,
            disable_plugin,
            enable_plugin,
        )
        from core.client_manager import active_clients, get_client

        always_on_keys = frozenset(ALWAYS_ON_PLUGINS)
        toggleable_keys = frozenset(TOGGLEABLE_PLUGINS)

        async def panel_cmd(event):
            if not event.out:
                return

            features = await db.get_features(self.user_id)
            enabled = {f["feature_name"] for f in features if f["is_enabled"]}

            text = "⚙️ **پنل مدیریت**\n\n── همیشه فعال ──\n"
            for key in always_on_keys:
                text += f"  ✅ {FEATURE_NAMES.get(key, key)}\n"

            text += "\n── قابل تنظیم ──\n"
            for key, name in FEATURE_NAMES.items():
                if key in always_on_keys:
                    continue
                status = "✅" if key in enabled else "❌"
                text += f"  {status} {name}\n"

            text += (
                "\n── دستورات ──\n"
                "  `.روشن ضد حذف` — روشن کردن\n"
                "  `.خاموش ضد حذف` — خاموش کردن\n"
                "  `.راهنما` — لیست کامل دستورات\n"
                "  `.وضعیت` — وضعیت سرور\n"
            )
            await event.edit(text)

        self._add_handler(
            panel_cmd,
            events.NewMessage(pattern=r"^\.پنل$", outgoing=True),
        )

        async def help_cmd(event):
            if not event.out:
                return

            text = """📖 **راهنمای کامل**

── مدیریت ──
`.پنل` — پنل مدیریت
`.راهنما` — همین راهنما
`.وضعیت` — وضعیت سرور
`.روشن نام` — روشن کردن قابلیت
`.خاموش نام` — خاموش کردن قابلیت

── تاس ──
`.تاس 6` — تاس معمولی
`.تاس 🎲 5` — تاس با ایموجی
`.تاس 🎰 32` — اسلات

── قلب ──
`.قلب` — قلب متحرک (ریپلای هم میشه)

── ذخیره و فوروارد ──
`.ذخیره لینک` — ذخیره پیام از لینک
`.فوروارد لینک به لینک` — فوروارد کامل کانال
`.استیکر` — تبدیل استیکر (ریپلای)

── دشمن ──
`.دشمن` — ریپلای: اضافه کردن
`.دشمن @user` — اضافه با یوزرنیم
`.دشمن حذف` — ریپلای: حذف
`.لیست دشمن` — لیست دشمنان
`.بکنش` — ریپلای: شروع اسپم
`.بس` — توقف اسپم

── بنر ──
`.تنظیم بنر 300` — ریپلای: هر 300ث
`.لیست بنر` — لیست بنرها
`.پاکسازی بنر` — حذف بنرها

── ذخیره‌سازی ──
مسیر ذخیره هر قابلیت از پنل ربات قابل تنظیم است."""
            await event.edit(text)

        self._add_handler(
            help_cmd,
            events.NewMessage(pattern=r"^\.راهنما$", outgoing=True),
        )

        async def enable_cmd(event):
            if not event.out:
                return

            feat_name = event.pattern_match.group(1).strip()
            feat_key = self._resolve_feature(feat_name)

            if not feat_key:
                await event.edit(f"❌ قابلیت «{feat_name}» پیدا نشد.")
                return
            if feat_key in always_on_keys:
                await event.edit(f"✅ «{FEATURE_NAMES[feat_key]}» همیشه فعاله.")
                return
            if feat_key not in toggleable_keys:
                await event.edit(f"❌ قابلیت «{feat_name}» در این نسخه فعال نیست.")
                return

            client = await get_client(self.user_id)
            ok = await enable_plugin(self.user_id, feat_key, client) if client else True
            if not ok:
                await event.edit(f"❌ قابلیت «{feat_name}» در این نسخه فعال نیست.")
                return

            await db.set_feature(self.user_id, feat_key, True)
            await db.audit_log(self.user_id, "feature_toggle", f"{feat_key} -> ON")
            await event.edit(f"✅ «{FEATURE_NAMES.get(feat_key, feat_key)}» روشن شد.")

        self._add_handler(
            enable_cmd,
            events.NewMessage(pattern=r"^\.روشن\s+(.+)$", outgoing=True),
        )

        async def disable_cmd(event):
            if not event.out:
                return

            feat_name = event.pattern_match.group(1).strip()
            feat_key = self._resolve_feature(feat_name)

            if not feat_key:
                await event.edit(f"❌ قابلیت «{feat_name}» پیدا نشد.")
                return
            if feat_key in always_on_keys:
                await event.edit(f"❌ «{FEATURE_NAMES[feat_key]}» قابل خاموش شدن نیست.")
                return
            if feat_key not in toggleable_keys:
                await event.edit(f"❌ قابلیت «{feat_name}» در این نسخه فعال نیست.")
                return

            await db.set_feature(self.user_id, feat_key, False)
            await disable_plugin(self.user_id, feat_key)
            await db.audit_log(self.user_id, "feature_toggle", f"{feat_key} -> OFF")
            await event.edit(f"❌ «{FEATURE_NAMES.get(feat_key, feat_key)}» خاموش شد.")

        self._add_handler(
            disable_cmd,
            events.NewMessage(pattern=r"^\.خاموش\s+(.+)$", outgoing=True),
        )

        async def status_cmd(event):
            if not event.out:
                return

            ram = _PROCESS.memory_info().rss / 1048576
            cpu = _PROCESS.cpu_percent()
            n_clients = len(active_clients)

            features = await db.get_features(self.user_id)
            enabled_count = sum(
                1 for f in features
                if f["is_enabled"] and f["feature_name"] in toggleable_keys
            )

            text = (
                f"📊 **وضعیت**\n\n"
                f"👥 کلاینت‌های فعال: {n_clients}\n"
                f"💾 RAM: {ram:.0f} MB\n"
                f"⚡ CPU: {cpu:.1f}%\n"
                f"🧩 قابلیت‌های روشن: {enabled_count + len(always_on_keys)}\n"
            )
            await event.edit(text)

        self._add_handler(
            status_cmd,
            events.NewMessage(pattern=r"^\.وضعیت$", outgoing=True),
        )

        self.logger.info("loaded")

    def _resolve_feature(self, name: str) -> str | None:
        """تبدیل نام فارسی/انگلیسی به کلید بدون تطبیق‌های اشتباه"""
        norm = name.strip().lower()
        if norm in FEATURE_NAMES:
            return norm
        if norm in _MANUAL_ALIASES:
            return _MANUAL_ALIASES[norm]

        name_clean = re.sub(r"[^\w]", "", norm)
        if not name_clean:
            return None

        for key, fname in FEATURE_NAMES.items():
            clean = re.sub(r"[^\w]", "", fname.lower())
            if name_clean == clean:
                return key
        return None
