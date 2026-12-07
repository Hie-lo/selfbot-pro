"""
پلاگین مانیتور کانال
کامندها:
  .مانیتور @source @dest
  .مانیتور حذف @source
  .لیست مانیتور
"""

from telethon import events, utils
from plugins.base import BasePlugin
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
        self.logger.info(f"ChannelMonitor loaded with {len(self._routes)} routes")

        async def cmd_handler(event):
            if not event.out:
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

        async def monitor_listener(event):
            source_id = event.chat_id
            if source_id is None and event.message:
                peer = event.message.peer_id
                if hasattr(peer, "channel_id"):
                    source_id = int(f"-100{peer.channel_id}")

            route = self._routes.get(source_id) if source_id is not None else None
            if not route:
                return

            dest_id = route["dest_id"]
            try:
                if event.message.media:
                    await self.client.send_file(
                        dest_id,
                        event.message.media,
                        caption=event.message.text or "",
                    )
                else:
                    await self.client.send_message(
                        dest_id,
                        event.message.text or "",
                    )
            except Exception as e:
                self.logger.error(f"Forward error: {type(e).__name__}: {e}")

        self._add_handler(monitor_listener, events.NewMessage(incoming=True))

    async def reload_routes(self):
        self._routes.clear()
        await self._load_routes()
        self.logger.info(f"Routes reloaded: {len(self._routes)} active")

    async def _add_monitor(self, event):
        parts = event.message.text.split()
        if len(parts) < 3:
            await event.delete()
            await self.client.send_message(
                event.chat_id,
                "❌ فرمت درست:\n`.مانیتور @منبع @مقصد`",
            )
            return

        src_ref = parts[1].strip()
        dst_ref = parts[2].strip()
        if not src_ref or not dst_ref:
            await event.delete()
            await self.client.send_message(event.chat_id, "❌ آیدی کانال‌ها نمی‌تونه خالی باشه.")
            return

        try:
            src_entity = await self.client.get_entity(src_ref)
            dst_entity = await self.client.get_entity(dst_ref)

            src_id = utils.get_peer_id(src_entity)
            dst_id = utils.get_peer_id(dst_entity)
            src_title = getattr(src_entity, "title", src_ref)
            dst_title = getattr(dst_entity, "title", dst_ref)

            await db.set_channel_route(
                self.user_id, src_id, src_title, "custom", dst_id, dst_title
            )
            self._routes[src_id] = {"dest_id": dst_id, "dest_title": dst_title}

            await event.delete()
            await self.client.send_message(
                event.chat_id,
                f"✅ مانیتور تنظیم شد:\n📥 منبع: {src_title} (`{src_id}`)\n📤 مقصد: {dst_title} (`{dst_id}`)",
            )
        except ValueError:
            await event.delete()
            await self.client.send_message(
                event.chat_id,
                f"❌ کانال پیدا نشد.\nمنبع: `{src_ref}`\nمقصد: `{dst_ref}`",
            )
        except Exception as e:
            await event.delete()
            await self.client.send_message(event.chat_id, f"❌ خطا: {str(e)[:150]}")

    async def _remove_monitor(self, event):
        parts = event.message.text.split()
        if len(parts) < 3 or not parts[2].strip():
            await event.delete()
            await self.client.send_message(event.chat_id, "❌ فرمت: `.مانیتور حذف @منبع`")
            return

        src_ref = parts[2].strip()
        try:
            src_entity = await self.client.get_entity(src_ref)
            src_id = utils.get_peer_id(src_entity)
            await db.delete_channel_route(self.user_id, src_id)
            self._routes.pop(src_id, None)
            await event.delete()
            await self.client.send_message(event.chat_id, "✅ حذف شد.")
        except Exception as e:
            await event.delete()
            await self.client.send_message(event.chat_id, f"❌ خطا: {e}")

    async def _list_monitor(self, event):
        if not self._routes:
            await event.delete()
            await self.client.send_message(event.chat_id, "📭 خالی.")
            return

        text = "📡 **مسیرها:**\n\n"
        for i, (src_id, data) in enumerate(self._routes.items(), 1):
            text += f"{i}. `{src_id}` → {data['dest_title']}\n"

        await event.delete()
        await self.client.send_message(event.chat_id, text)

    async def _load_routes(self):
        routes = await db.get_channel_routes(self.user_id)
        for r in routes:
            src_id = r["source_channel_id"]
            if src_id is not None:
                self._routes[src_id] = {
                    "dest_id": r["destination_id"],
                    "dest_title": r["destination_title"],
                }

    async def stop(self):
        self._routes.clear()
        await super().stop()
