"""
پلاگین پنل و راهنما از داخل selfbot
کامندها:
  .پنل            — نمایش وضعیت و قابلیت‌ها
  .راهنما         — راهنمای دکمه‌ای (از طریق inline mode ربات کنترلی)
  .راهنما ‹بخش›   — مستقیم یک بخش (مثل: .راهنما فوروارد)
  .روشن نام       — روشن کردن قابلیت (فقط با اشتراک فعال)
  .خاموش نام      — خاموش کردن قابلیت
  .وضعیت          — وضعیت اکانت و سرور
"""
import asyncio
import html
import os
import re

import psutil
from telethon import events

from bot import help_content as H
from config import ADMIN_TELEGRAM_ID
from core import entitlements, runtime
from core.error_messages import humanize_error, humanize_inline_error
from database import db
from plugins.base import BasePlugin

try:
    _PROC = psutil.Process(os.getpid())
    _PROC.cpu_percent()
except Exception:
    _PROC = None

# نام‌های فارسی قابلیت‌ها
FEATURE_NAMES = {
    "dice": "🎲 تاس",
    "heart_animation": "❤️ قلب متحرک",
    "save_from_link": "🔗 ذخیره از لینک",
    "sticker_convert": "🖼 تبدیل استیکر",
    "forward_channel": "📥 فوروارد",
    "banner": "📢 بنر",
    "timed_saver": "⏳ تایم‌دار",
    "anti_delete": "🗑 ضد حذف",
    "anti_edit": "✏️ ضد ویرایش",
    "auto_response": "💬 دشمن",
    "typing_animation": "✍️ انیمیشن تایپ",
    "ai_reply": "🧠 پاسخ هوشمند",
    "channel_monitor": "📡 مانیتور",
    "translate": "🌐 ترجمه هوشمند",
    "spam": "🔁 اسپم متن",
    "ai_prompt": "✨ پرامپت مستقیم AI",
    "emoji_id": "✨ استخراج ایموجی پرمیوم",
    "name_clock": "🕒 ساعت کنار اسم",
    "inline_games": "🎮 بازی‌های گروهی و شرطی",
    "reminder": "⏰ یادآور هوشمند",
    "mute_user": "🔇 سکوت کاربر",
    "whisper": "🤫 نجوا",
    "joiner": "🔗 جوینر خودکار",
    "card_challenge": "💌 کارت کاپلی و رفاقتی",
}

# قابلیت‌های همیشه روشن که به کاربر نمایش داده می‌شوند.
# باید با core.plugin_manager.ALWAYS_ON_PLUGINS یکی باشد (پنل خودش نمایش
# داده نمی‌شود) — تست tests/test_help_coverage.py این را چک می‌کند.
ALWAYS_ON = {"dice", "heart_animation", "save_from_link", "sticker_convert",
             "forward_channel", "typing_animation", "user_info", "translate",
             "spam", "ai_prompt", "emoji_id", "inline_games", "reminder", "mute_user", "whisper", "joiner", "card_challenge"}

# نام‌های دستی برای .روشن / .خاموش
_MANUAL_NAMES = {
    "کاربر": "user_info",
    "تاس": "dice",
    "قلب": "heart_animation",
    "ذخیره": "save_from_link",
    "استیکر": "sticker_convert",
    "فوروارد": "forward_channel",
    "بنر": "banner",
    "تایم‌دار": "timed_saver",
    "تایمدار": "timed_saver",
    "تایم دار": "timed_saver",
    "ضدحذف": "anti_delete",
    "ضد حذف": "anti_delete",
    "ضدویرایش": "anti_edit",
    "ضد ویرایش": "anti_edit",
    "دشمن": "auto_response",
    "پاسخ خودکار": "auto_response",
    "هوش مصنوعی": "ai_reply",
    "ai": "ai_reply",
    "پاسخ هوشمند": "ai_reply",
    "مانیتور": "channel_monitor",
    "ترجمه": "translate",
    "اسپم": "spam",
    "پرامپت": "ai_prompt",
    "ایموجی": "emoji_id",
    "ساعت": "name_clock",
    "ساعت کنار اسم": "name_clock",
    "بازی": "inline_games",
    "بازی‌ها": "inline_games",
    "سکوت": "mute_user",
    "نجوا": "whisper",
    "مخفی": "whisper",
    "جوینر": "joiner",
}


class PanelPlugin(BasePlugin):
    name = "panel"
    description = "پنل و راهنما"
    always_on = True

    async def _panel_access(self) -> tuple[set[str], bool]:
        try:
            allowed = await entitlements.get_effective_features(self.user_id)
        except Exception:
            allowed = set()
        is_adm = False
        try:
            u = await db.get_user_by_db_id(self.user_id)
            is_adm = bool(u and ADMIN_TELEGRAM_ID and u.get("telegram_id") == ADMIN_TELEGRAM_ID)
        except Exception:
            pass
        return allowed, is_adm

    @staticmethod
    def _is_visible_feature(feat_key: str, allowed, is_adm: bool) -> bool:
        if feat_key == "emoji_id" and not is_adm:
            return False
        return feat_key in allowed

    async def start(self):
        # ثبت آیدی اکانت برای مجاز بودن inline query راهنما
        self._clock_peer_cache = [None]
        try:
            me = await self.client.get_me()
            self._account_id = me.id
            runtime.selfbot_accounts[me.id] = self.user_id
        except Exception:
            self._account_id = None

        # ── .پنل ──
        async def panel_cmd(event):
            if not event.out:
                return

            allowed, is_adm = await self._panel_access()
            features = await db.get_features(self.user_id)
            enabled = {f["feature_name"] for f in features if f["is_enabled"]}

            always_lines = [
                f"  ✅ {FEATURE_NAMES[key]}\n"
                for key in FEATURE_NAMES
                if key in ALWAYS_ON and self._is_visible_feature(key, allowed, is_adm)
            ]
            toggle_keys = [
                key
                for key in FEATURE_NAMES
                if key not in ALWAYS_ON and self._is_visible_feature(key, allowed, is_adm)
            ]
            toggle_lines = [
                f"  {'✅' if key in enabled else '❌'} {FEATURE_NAMES[key]}\n"
                for key in toggle_keys
            ]

            text = (
                "⚙️ <b>پنل مدیریت</b>\n"
                if is_adm
                else "📋 <b>پنل دستورات</b>\n"
            )
            if always_lines:
                text += "\n── همیشه فعال ──\n" + "".join(always_lines)
            if toggle_lines:
                text += "\n── قابل تنظیم ──\n" + "".join(toggle_lines)

            text += "\n── دستورات ──\n"
            if toggle_keys:
                sample = next(
                    (k for k, v in _MANUAL_NAMES.items() if v == toggle_keys[0]),
                    "ضد حذف",
                )
                sample_safe = html.escape(sample)
                text += f"  <code>.روشن {sample_safe}</code> — روشن کردن\n"
                text += f"  <code>.خاموش {sample_safe}</code> — خاموش کردن\n"
            status_desc = "وضعیت سرور" if is_adm else "وضعیت حساب"
            text += (
                "  <code>.راهنما</code> — راهنمای کامل دکمه‌ای\n"
                f"  <code>.وضعیت</code> — {status_desc}\n"
            )
            await event.edit(text, parse_mode="html")

        self._add_handler(
            panel_cmd,
            events.NewMessage(pattern=r"^\.پنل$", outgoing=True),
        )

        # ── .راهنما [بخش] ──
        async def help_cmd(event):
            if not event.out:
                return
            allowed, is_adm = await self._panel_access()
            arg = (event.pattern_match.group(1) or "").strip()
            bot_uname = (
                getattr(runtime, "bot_username", None)
                or getattr(getattr(runtime, "bot", None), "username", None)
                or "selfer_pro_bot"
            )
            key = "main"
            if arg:
                key = H.resolve_section_for_user(arg, allowed, is_admin=is_adm)
                if not key:
                    await event.edit(
                        f"❓ بخش «{html.escape(arg[:40])}» پیدا نشد.\n\n"
                        + H.text_index_for_user(allowed, is_admin=is_adm, bot_username=bot_uname),
                        parse_mode="html",
                    )
                    return

            reason = await self._send_inline_help(event, key)
            if reason is None:
                return

            # حالت متنی (inline mode ربات خاموش است یا در دسترس نیست)
            econ_snap = None
            point_locked = None
            try:
                from core.economy_settings import get_economy_snapshot
                econ_snap = await get_economy_snapshot()
            except Exception:
                econ_snap = None
            if key == "economy":
                try:
                    raw_items = await entitlements.list_purchasable_features(self.user_id)
                    point_locked = [
                        (
                            str(it.get("feature_key") or ""),
                            str(it.get("title_fa") or ""),
                            int(it.get("unlock_point_cost") or 0),
                        )
                        for it in raw_items
                    ]
                except Exception:
                    point_locked = None

            if key == "main":
                text = H.text_index_for_user(
                    allowed,
                    is_admin=is_adm,
                    econ_snap=econ_snap,
                    bot_username=bot_uname,
                )
            else:
                text = (
                    H.section_text_for_user(
                        key,
                        allowed,
                        is_admin=is_adm,
                        econ_snap=econ_snap,
                        bot_username=bot_uname,
                        point_locked_features=point_locked,
                    )
                    + "\n\n──────────────\n📖 فهرست بخش‌ها: <code>.راهنما</code>"
                )
            text += f"\n\n<i>⚠️ نسخه‌ی دکمه‌ای در دسترس نبود: {html.escape(str(reason))}</i>"
            await event.edit(text, parse_mode="html", link_preview=False)

        self._add_handler(
            help_cmd,
            events.NewMessage(pattern=r"^\.راهنما(?:\s+(.+))?$", outgoing=True),
        )

        # ── .روشن ──
        async def enable_cmd(event):
            if not event.out:
                return

            feat_name = event.pattern_match.group(1).strip()
            feat_key = self._resolve_feature(feat_name)
            allowed, is_adm = await self._panel_access()

            if not feat_key or not self._is_visible_feature(feat_key, allowed, is_adm):
                await event.edit(
                    f"❌ قابلیت «{feat_name}» پیدا نشد.\n"
                    "برای دیدن نام دقیق قابلیت‌ها بزن: .پنل"
                )
                return

            if feat_key in ALWAYS_ON:
                await event.edit(f"✅ «{FEATURE_NAMES[feat_key]}» همیشه فعاله.")
                return

            # اشتراک باید معتبر باشد (قبلاً این مسیر اشتراک را چک نمی‌کرد و
            # قابلیت‌های پولی بدون پرداخت روشن می‌شدند)
            from core.access import eligible
            user = await db.get_user_by_db_id(self.user_id)
            ok, reason = eligible(user)
            if not ok:
                await event.edit(
                    "❌ برای روشن کردن این قابلیت اشتراک فعال لازم است.\n"
                    "از ربات → «💎 اشتراک» تمدید کنید."
                )
                return

            from core.plugin_manager import enable_plugin
            loaded = await enable_plugin(self.user_id, feat_key, self.client)
            if not loaded:
                await event.edit("❌ الان روشن نشد؛ چند لحظه بعد دوباره امتحان کن.")
                return

            await db.set_feature(self.user_id, feat_key, True)
            await db.audit_log(self.user_id, "feature_toggle", f"{feat_key} -> ON (chat)")

            if feat_key == "name_clock":
                from core.plugin_manager import get_active_plugins
                nc_plugin = get_active_plugins(self.user_id).get("name_clock")
                if nc_plugin is not None:
                    await nc_plugin.notify_state_changed(True)

            # «🧠 پاسخ هوشمند» تازه روشن شده ولی خودِ این چت هم باید در
            # فهرست مخاطبین بیاید — وگرنه کاربر فکر می‌کند «.روشن ai فقط
            # قابلیت را روشن می‌کند و اینجا جواب نمی‌دهد».
            if feat_key == "ai_reply":
                from core.plugin_manager import get_active_plugins
                plugin = get_active_plugins(self.user_id).get("ai_reply")
                if plugin is not None:
                    try:
                        await plugin.enable_chat(event, event.chat_id)
                    except Exception as e:                  # noqa: BLE001
                        self.logger.error(f"ai chat enable failed: {type(e).__name__}: {e}")
                        await event.edit(
                            "⚠️ قابلیت روشن شد ولی فعال‌سازی این چت خطا داد؛ "
                            "\u200f<code>.ai روشن</code> را در خود چت بزن.",
                            parse_mode="html",
                        )
                        return
                await event.delete()
                return

            await event.edit(f"✅ «{FEATURE_NAMES.get(feat_key, feat_key)}» روشن شد.")

        self._add_handler(
            enable_cmd,
            events.NewMessage(pattern=r"^\.روشن\s+(.+)$", outgoing=True),
        )

        # ── .خاموش ──
        async def disable_cmd(event):
            if not event.out:
                return

            feat_name = event.pattern_match.group(1).strip()
            feat_key = self._resolve_feature(feat_name)
            allowed, is_adm = await self._panel_access()

            if not feat_key or not self._is_visible_feature(feat_key, allowed, is_adm):
                await event.edit(
                    f"❌ قابلیت «{feat_name}» پیدا نشد.\n"
                    "برای دیدن نام دقیق قابلیت‌ها بزن: .پنل"
                )
                return

            if feat_key in ALWAYS_ON:
                await event.edit(f"❌ «{FEATURE_NAMES[feat_key]}» قابل خاموش شدن نیست.")
                return

            await db.set_feature(self.user_id, feat_key, False)

            if feat_key == "name_clock":
                from core.plugin_manager import get_active_plugins
                nc_plugin = get_active_plugins(self.user_id).get("name_clock")
                if nc_plugin is not None:
                    await nc_plugin.notify_state_changed(False)
                else:
                    from plugins.name_clock import NameClockPlugin
                    await NameClockPlugin.recover_stale_clock_if_needed(self.user_id, self.client)

            from core.plugin_manager import disable_plugin
            await disable_plugin(self.user_id, feat_key)
            await db.audit_log(self.user_id, "feature_toggle", f"{feat_key} -> OFF (chat)")

            await event.edit(f"❌ «{FEATURE_NAMES.get(feat_key, feat_key)}» خاموش شد.")

        self._add_handler(
            disable_cmd,
            events.NewMessage(pattern=r"^\.خاموش\s+(.+)$", outgoing=True),
        )

        # ── راهنمای قابلیت خاموش (دشمن) ──
        # اگر پلاگین دشمن روشن نباشد، دستورهایش بی‌صدا هیچ کاری نمی‌کردند و
        # به‌نظر «خراب» می‌آمدند؛ اینجا علت را می‌گوید.
        async def off_hint(event):
            if not event.out:
                return
            if not await entitlements.is_feature_allowed(self.user_id, "auto_response"):
                return

            from core.plugin_manager import get_active_plugins
            if "auto_response" in get_active_plugins(self.user_id):
                return          # پلاگین روشن است → دستور خودش اجرا می‌شود

            try:
                await event.delete()
            except Exception:
                pass
            await self.client.send_message(
                event.chat_id,
                "⚠️ قابلیت «💬 دشمن» خاموش است.\n"
                "برای فعال‌سازی: <code>.روشن دشمن</code>",
                parse_mode="html",
            )

        self._add_handler(
            off_hint,
            events.NewMessage(
                pattern=r"^\.(دشمن|لیست دشمن|بکنش|بس)",
                outgoing=True,
            ),
        )

        # ── راهنمای قابلیت خاموش (هوش مصنوعی) ──
        # اگر پلاگین AI روشن نباشد، دستورهای `.ai` هیچ کاری نمی‌کردند و
        # حتی پیام کاربر هم پاک می‌شد → به‌نظر «خراب» می‌آمد (خصوصاً روی
        # اکانت دوم که قابلیت‌ها جداگانه‌اند). حالا:
        #   • «.ai روشن» خودش قابلیت را روشن می‌کند و همان چت را فعال می‌کند
        #   • بقیه‌ی زیرفرمان‌ها پیام روشنِ راهنما می‌گیرند
        async def ai_off_hint(event):
            if not event.out:
                return
            if not await entitlements.is_feature_allowed(self.user_id, "ai_reply"):
                return
            from core.plugin_manager import get_active_plugins, enable_plugin
            if "ai_reply" in get_active_plugins(self.user_id):
                return

            text = (event.raw_text or "").strip()
            chat_id = event.chat_id

            # ۱) دستور روشن‌کردن → خودکار قابلیت را بالا می‌آورد
            m = re.match(r"^\.ai\s+(?:روشن|on|همه(?:\s+(?:روشن|on))?)\s*$", text)
            if m:
                ok = await enable_plugin(self.user_id, "ai_reply", self.client)
                plugin = get_active_plugins(self.user_id).get("ai_reply")
                if ok and plugin is not None:
                    await db.set_feature(self.user_id, "ai_reply", True)
                    await db.audit_log(self.user_id, "feature_toggle",
                                       "ai_reply -> ON (auto bootstrap in chat)")
                    try:
                        if "همه" in text:
                            await plugin.set_all_private(event, "روشن")
                        await plugin.enable_chat(event, chat_id)
                    except Exception as e:      # noqa: BLE001
                        self.logger.error(f"ai bootstrap failed: {type(e).__name__}: {e}")
                        await self.client.send_message(
                            chat_id,
                            f"⚠️ قابلیت روشن شد ولی فعال‌سازی خودکار این چت انجام نشد: "
                            f"{humanize_error(e, action='فعال‌سازی چت هوش مصنوعی')}",
                        )
                    return
                await self.client.send_message(
                    chat_id,
                    "❌ «🧠 پاسخ هوشمند» روشن نشد.\n"
                    "علت معمولاً فعال نبودن اشتراک است — از پنل ربات وضعیت را چک کن.",
                    parse_mode="html")
                return

            # ۲) بقیه‌ی زیرفرمان‌ها → راهنمای روشن‌کردن (بدون پاک‌کردن پیام)
            await self.client.send_message(
                chat_id,
                "⚠️ قابلیت «🧠 پاسخ هوشمند» خاموش است، پس دستور اجرا نشد.\n"
                "برای روشن‌کردن: <code>.ai روشن</code> (خودکار روشن می‌شود)\n"
                "یا: <code>.روشن هوش مصنوعی</code>",
                parse_mode="html",
            )

        self._add_handler(
            ai_off_hint,
            events.NewMessage(pattern=r"^\.(ai|تنظیم)", outgoing=True),
        )

        # ── .وضعیت ──
        async def status_cmd(event):
            if not event.out:
                return

            allowed, is_adm = await self._panel_access()
            features = await db.get_features(self.user_id)
            enabled_count = sum(
                1 for f in features
                if f["is_enabled"]
                and f["feature_name"] not in ALWAYS_ON
                and self._is_visible_feature(f["feature_name"], allowed, is_adm)
            )
            always_visible = sum(
                1 for k in ALWAYS_ON if self._is_visible_feature(k, allowed, is_adm)
            )

            if is_adm:
                process = _PROC or psutil.Process(os.getpid())
                ram = process.memory_info().rss / 1024 / 1024
                cpu = process.cpu_percent()
                from core.client_manager import active_clients
                n_clients = len(active_clients)
                text = (
                    "📊 <b>وضعیت سرور</b>\n\n"
                    f"👥 کلاینت‌های فعال: {n_clients}\n"
                    f"💾 RAM: {ram:.0f} MB\n"
                    f"⚡ CPU: {cpu:.1f}%\n"
                    f"🧩 قابلیت‌های روشن: {enabled_count + always_visible}\n"
                )
            else:
                text = (
                    "📊 <b>وضعیت حساب</b>\n\n"
                    f"🧩 قابلیت‌های روشن: {enabled_count + always_visible}\n"
                )
            await event.edit(text, parse_mode="html")

        self._add_handler(
            status_cmd,
            events.NewMessage(pattern=r"^\.وضعیت$", outgoing=True),
        )

        # ── .ساعت (وقتی پلاگین name_clock خاموش است یا تازه نصب شده) ──
        async def clock_launcher_cmd(event):
            if not event.out:
                return
            from core.plugin_manager import get_active_plugins
            if "name_clock" in get_active_plugins(self.user_id):
                return
            from plugins.name_clock import execute_clock_command
            await execute_clock_command(
                self.client,
                self.user_id,
                event,
                plugin=None,
                bot_peer_cache=self._clock_peer_cache,
            )

        self._add_handler(
            clock_launcher_cmd,
            events.NewMessage(pattern=r"^\.ساعت(?:\s+(.+))?$", outgoing=True),
        )

        # ── .بکاپ <user_id> (صرفاً ادمین/مالک؛ کاملاً مخفی از کاربران عادی) ──
        from plugins.admin_backup import _BACKUP_CMD_RE, handle_backup_command

        async def admin_backup_cmd(event):
            await handle_backup_command(self.client, self.user_id, event)

        self._add_handler(
            admin_backup_cmd,
            events.NewMessage(pattern=_BACKUP_CMD_RE, outgoing=True),
        )

        # ── پشتیبانی off-state برای دستورات بازی در صورت عدم لود پلاگین ──
        async def games_off_launcher(event):
            if not event.out:
                return
            from core.plugin_manager import get_active_plugins
            if "inline_games" in get_active_plugins(self.user_id):
                return
            from plugins.inline_games import execute_inline_game_command
            await execute_inline_game_command(
                self.client,
                self.user_id,
                event,
                bot_peer_cache=self._clock_peer_cache,
            )

        self._add_handler(
            games_off_launcher,
            events.NewMessage(
                pattern=r"^\.(بازی|جاسوس|جرات|حقیقت|دوز|سنگ|دوئل|مین|اسم\s+فامیل)(?:\s|$)",
                outgoing=True,
            ),
        )

        self.logger.info("loaded")

    async def _send_inline_help(self, event, key: str) -> str | None:
        """
        ارسال راهنمای دکمه‌ای از طریق inline mode ربات کنترلی.
        (اکانت کاربر خودش نمی‌تواند دکمه‌ی شیشه‌ای بفرستد.)
        خروجی: None یعنی موفق؛ در غیر این صورت علتِ خوانای شکست.
        """
        bot_username = runtime.bot_username
        if not bot_username:
            return "یوزرنیم ربات کنترلی مشخص نیست"

        query = "help" if key == "main" else f"help {key}"
        try:
            # entity یکبار resolve و نگه داشته می‌شود (ResolveUsername محدودیت شدید دارد)
            if getattr(self, "_bot_peer", None) is None:
                self._bot_peer = await self.client.get_input_entity(bot_username)
            results = await asyncio.wait_for(
                self.client.inline_query(self._bot_peer, query, entity=event.chat_id),
                timeout=10,
            )
        except asyncio.TimeoutError as e:
            return humanize_inline_error(e)
        except Exception as e:
            name = type(e).__name__
            self.logger.warning(f"inline help query failed ({name}: {e})")
            return humanize_inline_error(e)
        if not results:
            return "ربات نتیجه‌ای برنگرداند؛ یک‌بار در پی‌وی ربات /start را بزن."

        reply_to = event.reply_to_msg_id
        try:
            await results[0].click(event.chat_id, reply_to=reply_to)
        except Exception as e:
            name = type(e).__name__
            self.logger.warning(f"inline help send failed ({name}: {e})")
            return humanize_inline_error(e)

        try:
            await event.delete()
        except Exception:
            pass
        return None

    async def stop(self):
        if getattr(self, "_account_id", None):
            runtime.selfbot_accounts.pop(self._account_id, None)
        await super().stop()

    def _resolve_feature(self, name: str) -> str | None:
        """تبدیل نام فارسی/انگلیسی به کلید"""
        name = name.strip().lower()

        if name in _MANUAL_NAMES:
            return _MANUAL_NAMES[name]
        if name in FEATURE_NAMES:
            return name

        name_clean = re.sub(r"[^\w]", "", name)
        if not name_clean:
            return None
        for key, fname in FEATURE_NAMES.items():
            clean = re.sub(r"[^\w]", "", fname.lower())
            if name_clean == clean or name_clean in clean:
                return key
        return None
