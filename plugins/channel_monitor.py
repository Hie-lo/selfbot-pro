"""
پلاگین مانیتور کانال
کامندها:
  .مانیتور @source @dest
  .مانیتور حذف @source
  .لیست مانیتور
"""

import html

from telethon import events, types, utils
from plugins.base import BasePlugin, resolve_entity_safe
from core.error_messages import humanize_error
from core.media import sanitize_media, send_media_clean
from core.security import OWN_BOT_LOOP_ERROR_FA, is_own_management_bot, validate_telegram_chat_link
from database import db


class ChannelMonitorPlugin(BasePlugin):
    name = "channel_monitor"
    description = "مانیتور کانال"
    always_on = False

    def __init__(self, client, user_id: int):
        super().__init__(client, user_id)
        self._routes: dict[int, dict] = {}

    async def start(self):
        await self._load_routes()

        self.logger.info("ChannelMonitor loaded with %s routes", len(self._routes))

        async def cmd_handler(event):
            if not event.out:
                return
            if not await self._require_entitlement(event, "channel_monitor"):
                return
            text = event.message.text.strip()

            if text == ".لیست مانیتور":
                await self._list_monitor(event)
            elif text.startswith(".مانیتور حذف"):
                await self._remove_monitor(event)
            elif text.startswith(".مانیتور"):
                await self._add_monitor(event)

        self._add_handler(
            cmd_handler,
            events.NewMessage(pattern=r"^\.(مانیتور|لیست مانیتور)", outgoing=True),
        )

        def _extract_source_id(event):
            source_id = getattr(event, "chat_id", None)
            if source_id is None and getattr(event, "message", None):
                peer = getattr(event.message, "peer_id", None)
                if peer is not None:
                    try:
                        source_id = utils.get_peer_id(peer)
                    except Exception:
                        source_id = (
                            getattr(peer, "user_id", None)
                            or getattr(peer, "channel_id", None)
                            or getattr(peer, "chat_id", None)
                        )
            elif source_id is None and getattr(event, "messages", None):
                msgs_ev = getattr(event, "messages", None) or []
                if msgs_ev:
                    peer = getattr(msgs_ev[0], "peer_id", None)
                    if peer is not None:
                        try:
                            source_id = utils.get_peer_id(peer)
                        except Exception:
                            source_id = (
                                getattr(peer, "user_id", None)
                                or getattr(peer, "channel_id", None)
                                or getattr(peer, "chat_id", None)
                            )
            return int(source_id) if source_id is not None else None

        async def album_listener(event):
            msgs = list(getattr(event, "messages", None) or [])
            if not msgs or any(getattr(m, "out", False) for m in msgs):
                return

            is_pvt = bool(getattr(event, "is_private", False))
            source_id = _extract_source_id(event)
            route = self._find_route(source_id, is_private=is_pvt)
            if route is None:
                return
            if not await self._is_entitled("channel_monitor"):
                return

            dest_id = route["dest_id"]
            dest_peer = await resolve_entity_safe(self.client, dest_id, self.logger) or dest_id
            self.logger.info(f"Monitor album hit: {source_id} -> {dest_id} ({len(msgs)} items)")

            media_msgs = [m for m in msgs if getattr(m, "media", None)]
            if not media_msgs:
                texts = "\n\n".join(m.text for m in msgs if getattr(m, "text", None))
                if texts:
                    try:
                        await self.client.send_message(dest_peer, texts)
                    except Exception as e:
                        self.logger.error(f"❌ Forward album text error: {type(e).__name__}: {e}")
                return

            media_list = [m.media for m in media_msgs]
            captions = [getattr(m, "text", None) or "" for m in media_msgs]
            try:
                await send_media_clean(
                    self.client,
                    dest_peer,
                    media_list,
                    caption=captions,
                    source_msg=media_msgs,
                    source_chat=source_id,
                )
                self.logger.info("✅ Forwarded album OK")
            except Exception as e:
                self.logger.error(f"❌ Forward album error: {type(e).__name__}: {e}")

        self._add_handler(album_listener, events.Album)

        async def monitor_listener(event):
            if getattr(event, "out", False):
                return
            if getattr(getattr(event, "message", None), "grouped_id", None):
                return  # آلبوم‌ها توسط album_listener یکجا ارسال می‌شوند

            is_pvt = bool(getattr(event, "is_private", False))
            source_id = _extract_source_id(event)
            route = self._find_route(source_id, is_private=is_pvt)
            if route is None:
                return
            if not await self._is_entitled("channel_monitor"):
                return

            dest_id = route["dest_id"]
            dest_peer = await resolve_entity_safe(self.client, dest_id, self.logger) or dest_id

            self.logger.info(f"Monitor hit: {source_id} -> {dest_id}")

            try:
                clean_media = sanitize_media(event.message.media)
                if clean_media is not None:
                    await send_media_clean(
                        self.client,
                        dest_peer,
                        clean_media,
                        caption=event.message.text or "",
                        source_msg=event.message,
                        source_chat=source_id,
                    )
                elif event.message.text:
                    await self.client.send_message(
                        dest_peer,
                        event.message.text,
                    )
                self.logger.info("✅ Forwarded OK")
            except Exception as e:
                self.logger.error(f"❌ Forward error: {type(e).__name__}: {e}")

        self._add_handler(monitor_listener, events.NewMessage)

    def _normalize_channel_id(self, chat_id):
        """نگهداری آیدی دقیق نشانه‌دار (`-100...` کانال، `-...` گروه، `+...` ربات/کاربر) بدون تخریب آیدی ربات."""
        if chat_id is None:
            return None
        try:
            return int(chat_id)
        except Exception:
            return chat_id

    def _find_route(self, source_id: int | None, *, is_private: bool = False) -> dict | None:
        if source_id is None:
            return None
        sid = int(source_id)
        if is_private:
            return self._routes.get(sid) if sid > 0 else None
        route = self._routes.get(sid)
        if route is not None:
            return route
        s = str(sid)
        if s.startswith("-100") and len(s) > 4:
            legacy_pos = int(s[4:])
            return self._routes.get(legacy_pos)
        if sid < 0:
            return self._routes.get(abs(sid))
        return None

    async def reload_routes(self):
        self._routes.clear()
        await self._load_routes()
        self.logger.info(f"Routes reloaded: {len(self._routes)} active")

    @staticmethod
    def _clean_ref_input(ref: str) -> str:
        s = str(ref or "").strip()
        if "t.me/" in s.lower() or "telegram.me/" in s.lower():
            parsed = validate_telegram_chat_link(s)
            if parsed:
                return parsed
        return s

    @staticmethod
    def _entity_title(entity, fallback: str) -> str:
        title = getattr(entity, "title", None)
        if title:
            return str(title)
        fn = str(getattr(entity, "first_name", None) or "").strip()
        ln = str(getattr(entity, "last_name", None) or "").strip()
        full = " ".join(p for p in (fn, ln) if p).strip()
        if full:
            return full
        uname = getattr(entity, "username", None)
        if uname:
            return f"@{uname}"
        return str(fallback)

    async def _add_monitor(self, event):
        parts = event.message.text.split()

        # اعتبارسنجی تعداد پارامترها
        if len(parts) < 3:
            await event.delete()
            await self.client.send_message(
                event.chat_id,
                "❌ فرمت درست:\n"
                "`.مانیتور @منبع @مقصد`\n\n"
                "مثال:\n"
                "`.مانیتور @channel1 @channel2` یا `.مانیتور @SomeBot me`",
            )
            return

        src_raw = parts[1].strip()
        dst_raw = parts[2].strip()
        src_ref = self._clean_ref_input(src_raw)
        dst_ref = self._clean_ref_input(dst_raw)

        # اعتبارسنجی خالی نبودن
        if not src_ref or not dst_ref:
            await event.delete()
            await self.client.send_message(
                event.chat_id,
                "❌ آیدی مبدأ یا مقصد نمی‌تونه خالی باشه.\n"
                "از @username، لینک یا آیدی عددی استفاده کن.",
            )
            return

        if is_own_management_bot(src_ref) or is_own_management_bot(dst_ref):
            await event.delete()
            await self.client.send_message(event.chat_id, OWN_BOT_LOOP_ERROR_FA)
            return

        self.logger.info(f"Adding monitor: src={src_ref}, dst={dst_ref}")

        try:
            src_entity = await resolve_entity_safe(self.client, src_ref, self.logger)
            if dst_ref.lower() in ("me", "saved", "ذخیره", "سیو"):
                me = await self.client.get_me()
                dst_entity = me
            else:
                dst_entity = await resolve_entity_safe(self.client, dst_ref, self.logger)
            if not src_entity or not dst_entity:
                raise ValueError("Channel not found")

            if is_own_management_bot(src_entity) or is_own_management_bot(dst_entity):
                await event.delete()
                await self.client.send_message(event.chat_id, OWN_BOT_LOOP_ERROR_FA)
                return

            src_id = int(utils.get_peer_id(src_entity))
            dst_id = int(utils.get_peer_id(dst_entity))
            if src_id == dst_id:
                await event.delete()
                await self.client.send_message(event.chat_id, "❌ مبدأ و مقصد نمی‌توانند یکسان باشند.")
                return

            src_title = self._entity_title(src_entity, src_raw)
            dst_title = (
                "Saved Messages"
                if dst_ref.lower() in ("me", "saved", "ذخیره", "سیو")
                else self._entity_title(dst_entity, dst_raw)
            )

            await db.set_channel_route(
                self.user_id, src_id, src_title, "custom", dst_id, dst_title
            )

            self._routes[src_id] = {
                "dest_id": dst_id,
                "dest_title": dst_title,
            }

            await event.delete()
            await self.client.send_message(
                event.chat_id,
                f"✅ مانیتور تنظیم شد:\n"
                f"📥 منبع: {src_title} (`{src_id}`)\n"
                f"📤 مقصد: {dst_title} (`{dst_id}`)",
            )
            self.logger.info(f"Route added: {src_id} -> {dst_id}")

        except ValueError:
            await event.delete()
            await self.client.send_message(
                event.chat_id,
                f"❌ چت یا ربات پیدا نشد.\n"
                f"منبع: `{src_raw}`\n"
                f"مقصد: `{dst_raw}`\n\n"
                "مطمئن شو اکانتت عضو کانال‌هاست یا با ربات چت داشته‌ای.",
            )
            self.logger.warning(f"Channel not found: src={src_ref}, dst={dst_ref}")
        except Exception as e:
            await event.delete()
            await self.client.send_message(
                event.chat_id, f"❌ {humanize_error(e, action='تنظیم مانیتور کانال')}"
            )
            self.logger.error(f"Add monitor error: {e}")

    async def _remove_monitor(self, event):
        parts = event.message.text.split()
        if len(parts) < 3:
            await event.delete()
            await self.client.send_message(
                event.chat_id, "❌ آیدی کانال وارد نشده؛ نمونه: .مانیتور حذف @منبع"
            )
            return

        src_raw = parts[2].strip()
        src_ref = self._clean_ref_input(src_raw)
        if not src_ref:
            await event.delete()
            await self.client.send_message(
                event.chat_id, "❌ آیدی کانال خالی است؛ نمونه: .مانیتور حذف @منبع"
            )
            return

        try:
            src_entity = await resolve_entity_safe(self.client, src_ref, self.logger)
            if src_entity is not None:
                src_id = int(utils.get_peer_id(src_entity))
            elif src_ref.lstrip("-").isdigit():
                src_id = int(src_ref)
            else:
                raise ValueError("Channel not found")
            await db.delete_channel_route(self.user_id, src_id)
            self._routes.pop(src_id, None)

            await event.delete()
            await self.client.send_message(event.chat_id, "✅ حذف شد.")
            self.logger.info(f"Route removed: {src_id}")
        except Exception as e:
            self.logger.warning(f"Remove monitor error: {e}")
            await event.delete()
            await self.client.send_message(
                event.chat_id, f"❌ {humanize_error(e, action='حذف مسیر مانیتور')}"
            )

    async def _list_monitor(self, event):
        if not self._routes:
            await event.delete()
            await self.client.send_message(
                event.chat_id,
                "📭 هنوز هیچ کانالی برای مانیتور ثبت نشده؛ برای شروع بزن: .مانیتور @منبع @مقصد",
            )
            return

        text = "📡 <b>مسیرها:</b>\n\n"
        for i, (src_id, data) in enumerate(self._routes.items(), 1):
            text += f"{i}. <code>{src_id}</code> → {html.escape(str(data['dest_title']))}\n"

        await event.delete()
        await self.client.send_message(event.chat_id, text, parse_mode="html")

    async def _load_routes(self):
        routes = await db.get_channel_routes(self.user_id)
        for r in routes:
            src_id = self._normalize_channel_id(r["source_channel_id"])
            if src_id:
                self._routes[src_id] = {
                    "dest_id": r["destination_id"],
                    "dest_title": r["destination_title"],
                }
        if routes:
            self.logger.info(f"loaded {len(routes)} routes")

    async def stop(self):
        self._routes.clear()
        await super().stop()