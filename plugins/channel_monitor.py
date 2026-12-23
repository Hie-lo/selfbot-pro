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
            source_id = event.chat_id
            if source_id is None and getattr(event, "message", None):
                peer = event.message.peer_id
                if isinstance(peer, types.PeerChannel):
                    source_id = utils.get_peer_id(peer)
            elif source_id is None and getattr(event, "messages", None):
                peer = event.messages[0].peer_id
                if isinstance(peer, types.PeerChannel):
                    source_id = utils.get_peer_id(peer)
            if source_id is None or (isinstance(source_id, int) and source_id > 0):
                return None
            return source_id

        async def album_listener(event):
            msgs = list(getattr(event, "messages", None) or [])
            if not msgs or getattr(msgs[0], "out", False) or event.is_private:
                return

            source_id = _extract_source_id(event)
            if source_id is None or source_id not in self._routes:
                return
            if not await self._is_entitled("channel_monitor"):
                return

            route = self._routes[source_id]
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
            if event.out or event.is_private:
                return
            if getattr(event.message, "grouped_id", None):
                return  # آلبوم‌ها توسط album_listener یکجا ارسال می‌شوند

            source_id = _extract_source_id(event)
            if source_id is None or source_id not in self._routes:
                return
            if not await self._is_entitled("channel_monitor"):
                return

            route = self._routes[source_id]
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
        """تبدیل آیدی کانال ذخیره‌شده بدون پیشوند به فرمت استاندارد -100..."""
        if chat_id is None:
            return None
        if isinstance(chat_id, int) and chat_id < 0:
            return chat_id
        if isinstance(chat_id, int) and chat_id > 0:
            return int(f"-100{chat_id}")
        return chat_id

    async def reload_routes(self):
        self._routes.clear()
        await self._load_routes()
        
        normalized_routes = {}
        for src_id, data in self._routes.items():
            norm_id = self._normalize_channel_id(src_id)
            if norm_id:
                normalized_routes[norm_id] = data
        
        self._routes = normalized_routes
        self.logger.info(f"Routes reloaded: {len(self._routes)} active")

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
                "`.مانیتور @channel1 @channel2`"
            )
            return

        src_ref = parts[1].strip()
        dst_ref = parts[2].strip()

        # اعتبارسنجی خالی نبودن
        if not src_ref or not dst_ref:
            await event.delete()
            await self.client.send_message(
                event.chat_id,
                "❌ آیدی کانال‌ها نمی‌تونه خالی باشه.\n"
                "از @username یا آیدی عددی استفاده کن."
            )
            return

        self.logger.info(f"Adding monitor: src={src_ref}, dst={dst_ref}")

        try:
            src_entity = await resolve_entity_safe(self.client, src_ref, self.logger)
            dst_entity = await resolve_entity_safe(self.client, dst_ref, self.logger)
            if not src_entity or not dst_entity:
                raise ValueError("Channel not found")

            src_id = utils.get_peer_id(src_entity)
            dst_id = utils.get_peer_id(dst_entity)
            src_title = getattr(src_entity, "title", src_ref)
            dst_title = getattr(dst_entity, "title", dst_ref)

            await db.set_channel_route(
                self.user_id, src_id, src_title, "custom", dst_id, dst_title
            )
            
            norm_src_id = self._normalize_channel_id(src_id)
            self._routes[norm_src_id] = {
                "dest_id": dst_id,
                "dest_title": dst_title,
            }

            await event.delete()
            await self.client.send_message(
                event.chat_id,
                f"✅ مانیتور تنظیم شد:\n"
                f"📥 منبع: {src_title} (`{src_id}`)\n"
                f"📤 مقصد: {dst_title} (`{dst_id}`)"
            )
            self.logger.info(f"Route added: {src_id} -> {dst_id}")

        except ValueError:
            await event.delete()
            await self.client.send_message(
                event.chat_id,
                f"❌ کانال پیدا نشد.\n"
                f"منبع: `{src_ref}`\n"
                f"مقصد: `{dst_ref}`\n\n"
                f"مطمئن شو اکانتت عضو کانال‌ها هست."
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

        src_ref = parts[2].strip()
        if not src_ref:
            await event.delete()
            await self.client.send_message(
                event.chat_id, "❌ آیدی کانال خالی است؛ نمونه: .مانیتور حذف @منبع"
            )
            return

        try:
            src_entity = await resolve_entity_safe(self.client, src_ref, self.logger)
            if not src_entity:
                raise ValueError("Channel not found")
            src_id = utils.get_peer_id(src_entity)
            norm_src_id = self._normalize_channel_id(src_id)
            await db.delete_channel_route(self.user_id, src_id)
            self._routes.pop(norm_src_id, None)
            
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