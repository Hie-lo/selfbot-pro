"""
کلاس پایه پلاگین و ابزارهای مشترک سبک برای مصرف حافظه/CPU بهینه.

⚠️ هر دستور/قابلیت جدید یا تغییرکرده → bot/help_content.py را هم به‌روز کنید
(tests/test_help_coverage.py دستورات جاافتاده را پیدا می‌کند).
"""

import logging
import time
from collections import OrderedDict


class LRUMessageCache(OrderedDict):
    """
    کش LRU محدود برای پیام‌های چت‌ها جهت جلوگیری از رشد بی‌نهایت RAM.
    از OrderedDict ارث می‌برد تا دسترسی dict-like کدهای موجود و تست‌ها حفظ شود.
    """

    def __init__(self, max_chats: int = 50, max_msgs_per_chat: int = 500):
        super().__init__()
        self.max_chats = max_chats
        self.max_msgs_per_chat = max_msgs_per_chat

    def put_msg(self, chat_id: int, msg_id: int, entry: dict) -> None:
        if chat_id in self:
            self.move_to_end(chat_id)
        else:
            while len(self) >= self.max_chats:
                self.popitem(last=False)
            self[chat_id] = OrderedDict()

        msgs = self[chat_id]
        if msg_id in msgs:
            msgs.move_to_end(msg_id)
        else:
            while len(msgs) >= self.max_msgs_per_chat:
                msgs.popitem(last=False)
        msgs[msg_id] = entry


def resolve_display_name(entity, fallback: str = "") -> str:
    """استخراج نام نمایشی چت یا کاربر بدون تبدیل به خطا."""
    if entity is None:
        return fallback
    title = getattr(entity, "title", None)
    if title:
        return str(title).strip() or fallback
    first = getattr(entity, "first_name", "") or ""
    last = getattr(entity, "last_name", "") or ""
    full = f"{first} {last}".strip()
    return full or fallback


async def resolve_storage_peer(
    client,
    user_id: int,
    feature_name: str,
    my_id: int | None,
    logger: logging.Logger,
    *,
    cache: dict[str, tuple[int | None, object, float]] | None = None,
    ttl: float = 300.0,
):
    """
    یافتن مقصد ذخیره‌سازی بدون تبدیل اشتباه آیدی مثبت کاربر/ربات به -100...
    ابتدا dest_id مستقیماً resolve می‌شود و فقط در صورت خطا برای کانال‌های قدیمی fallback می‌زند.
    """
    from database import db

    now = time.monotonic()
    if cache is not None and feature_name in cache:
        _, cached_peer, ts = cache[feature_name]
        if (now - ts) < ttl:
            return cached_peer

    target = await db.get_storage_target(user_id, feature_name)
    dest_id = my_id
    if target and target.get("target_id"):
        dest_id = target["target_id"]

    if dest_id == my_id:
        if cache is not None:
            cache[feature_name] = (dest_id, my_id, now)
        return my_id

    peer = dest_id
    try:
        peer = await client.get_entity(dest_id)
    except Exception:
        # تنها در صورت شکست مستقیم روی آیدی‌های مثبت، فرمت کانال قدیمی (-100) را امتحان کن
        if isinstance(dest_id, int) and 0 < dest_id < 10_000_000_000:
            try:
                peer = await client.get_entity(int(f"-100{dest_id}"))
            except Exception as e:
                logger.warning(f"Failed to resolve dest {dest_id}: {e}")
                peer = dest_id
        else:
            peer = dest_id

    if cache is not None:
        cache[feature_name] = (dest_id, peer, now)
    return peer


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
        self._storage_cache: dict[str, tuple[int | None, object, float]] = {}

    def invalidate_storage_cache(self, feature_name: str | None = None) -> None:
        if feature_name is None:
            self._storage_cache.clear()
        else:
            self._storage_cache.pop(feature_name, None)

    async def start(self):
        """ثبت هندلرها — هر پلاگین override می‌کنه"""
        pass

    async def stop(self):
        """حذف هندلرها"""
        for callback, event in self._handlers:
            self.client.remove_event_handler(callback, event)
        self._handlers.clear()
        self._storage_cache.clear()
        self.logger.info("stopped")

    def _add_handler(self, callback, event):
        """ثبت هندلر با نگهداری رفرنس برای حذف بعدی"""
        self.client.add_event_handler(callback, event)
        self._handlers.append((callback, event))
