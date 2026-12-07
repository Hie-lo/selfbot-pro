"""
کلاس پایه پلاگین و ابزارهای مشترک سبک‌وزن (LRU کش، نام‌گذاری، مقصد ذخیره‌سازی)
"""

import logging
import time
from collections import OrderedDict
from typing import Any

from database import db

_STORAGE_CACHE_TTL = 30.0
_NAME_CACHE_LIMIT = 128


class LRUMessageCache:
    """کش محدودشده با سیاست LRU برای جلوگیری از رشد بی‌رویه RAM"""

    def __init__(self, max_chats: int = 100, max_msgs_per_chat: int = 200) -> None:
        self._max_chats = max_chats
        self._max_msgs_per_chat = max_msgs_per_chat
        self._chats: OrderedDict[int, OrderedDict[int, dict[str, Any]]] = OrderedDict()

    def put(self, chat_id: int, msg_id: int, payload: dict[str, Any]) -> None:
        msgs = self._chats.get(chat_id)
        if msgs is None:
            if len(self._chats) >= self._max_chats:
                self._chats.popitem(last=False)
            msgs = OrderedDict()
            self._chats[chat_id] = msgs
        else:
            self._chats.move_to_end(chat_id)

        if msg_id in msgs:
            msgs.move_to_end(msg_id)
        elif len(msgs) >= self._max_msgs_per_chat:
            msgs.popitem(last=False)
        msgs[msg_id] = payload

    def get(
        self, msg_id: int, chat_id: int | None = None
    ) -> tuple[int | None, dict[str, Any] | None]:
        if chat_id is not None:
            msgs = self._chats.get(chat_id)
            if msgs is not None and msg_id in msgs:
                self._chats.move_to_end(chat_id)
                msgs.move_to_end(msg_id)
                return chat_id, msgs[msg_id]

        for cid in reversed(self._chats):
            msgs = self._chats[cid]
            if msg_id in msgs:
                self._chats.move_to_end(cid)
                msgs.move_to_end(msg_id)
                return cid, msgs[msg_id]
        return None, None

    def pop(
        self, msg_id: int, chat_id: int | None = None
    ) -> tuple[int | None, dict[str, Any] | None]:
        if chat_id is not None:
            msgs = self._chats.get(chat_id)
            if msgs is not None and msg_id in msgs:
                item = msgs.pop(msg_id)
                if not msgs:
                    del self._chats[chat_id]
                return chat_id, item

        for cid in list(reversed(self._chats)):
            msgs = self._chats[cid]
            if msg_id in msgs:
                item = msgs.pop(msg_id)
                if not msgs:
                    del self._chats[cid]
                return cid, item
        return None, None

    def clear(self) -> None:
        self._chats.clear()


def format_entity_name(entity: Any, fallback: str = "نامشخص") -> str:
    if entity is None:
        return fallback
    title = getattr(entity, "title", None)
    if title:
        return str(title).strip() or fallback
    first = getattr(entity, "first_name", None) or ""
    last = getattr(entity, "last_name", None) or ""
    full = f"{first} {last}".strip()
    return full or fallback


class BasePlugin:
    """هر پلاگین از این ارث‌بری می‌کند"""

    name: str = "base"
    description: str = ""
    always_on: bool = False  # اگر True باشه نیاز به toggle نداره

    def __init__(self, client, user_id: int):
        self.client = client
        self.user_id = user_id
        self.logger = logging.getLogger(f"plugin.{self.name}.{user_id}")
        self._handlers = []
        self._name_cache: OrderedDict[int, str] = OrderedDict()
        self._storage_cache: dict[str, tuple[float, Any]] = {}

    async def start(self):
        """ثبت هندلرها — هر پلاگین override می‌کنه"""
        pass

    async def stop(self):
        """حذف هندلرها"""
        for callback, event in self._handlers:
            self.client.remove_event_handler(callback, event)
        self._handlers.clear()
        self._name_cache.clear()
        self._storage_cache.clear()
        self.logger.info("stopped")

    def _add_handler(self, callback, event):
        """ثبت هندلر با نگهداری رفرنس برای حذف بعدی"""
        self.client.add_event_handler(callback, event)
        self._handlers.append((callback, event))

    def invalidate_storage_cache(self, feature_name: str | None = None) -> None:
        if feature_name is None:
            self._storage_cache.clear()
        else:
            self._storage_cache.pop(feature_name, None)

    async def resolve_display_name(
        self, entity_id: int | None, entity: Any = None, fallback: str = "نامشخص"
    ) -> str:
        if entity is not None:
            name = format_entity_name(entity, fallback=str(entity_id) if entity_id else fallback)
            if entity_id is not None:
                self._remember_name(entity_id, name)
            return name

        if entity_id is None:
            return fallback

        cached = self._name_cache.get(entity_id)
        if cached is not None:
            self._name_cache.move_to_end(entity_id)
            return cached

        try:
            resolved = await self.client.get_entity(entity_id)
            name = format_entity_name(resolved, fallback=str(entity_id))
        except Exception as e:
            self.logger.debug(f"Get entity {entity_id} failed: {e}")
            name = str(entity_id)

        self._remember_name(entity_id, name)
        return name

    def _remember_name(self, entity_id: int, name: str) -> None:
        if entity_id in self._name_cache:
            self._name_cache.move_to_end(entity_id)
        elif len(self._name_cache) >= _NAME_CACHE_LIMIT:
            self._name_cache.popitem(last=False)
        self._name_cache[entity_id] = name

    async def resolve_storage_peer(self, feature_name: str, my_id: int) -> Any:
        """یافتن مقصد ذخیره‌سازی با کش کوتاه‌مدت و بدون تبدیل اشتباه آیدی کاربر به کانال"""
        now = time.monotonic()
        cached = self._storage_cache.get(feature_name)
        if cached is not None and now - cached[0] < _STORAGE_CACHE_TTL:
            return cached[1]

        target = await db.get_storage_target(self.user_id, feature_name)
        if not target or target.get("target_type") == "saved" or not target.get("target_id"):
            peer: Any = my_id
        else:
            dest_id = target["target_id"]
            if dest_id == my_id:
                peer = my_id
            else:
                try:
                    peer = await self.client.get_entity(dest_id)
                except Exception as e:
                    # Fallback only if legacy DB stored a raw positive channel ID without -100
                    if isinstance(dest_id, int) and dest_id > 0:
                        try:
                            peer = await self.client.get_entity(int(f"-100{dest_id}"))
                        except Exception:
                            self.logger.debug(f"Failed to resolve dest {dest_id}: {e}")
                            peer = dest_id
                    else:
                        self.logger.debug(f"Failed to resolve dest {dest_id}: {e}")
                        peer = dest_id

        self._storage_cache[feature_name] = (now, peer)
        return peer
