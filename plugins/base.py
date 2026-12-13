"""
کلاس پایه پلاگین و ابزارهای مشترک سبک برای مصرف حافظه/CPU بهینه.

⚠️ هر دستور/قابلیت جدید یا تغییرکرده → bot/help_content.py را هم به‌روز کنید
(tests/test_help_coverage.py دستورات جاافتاده را پیدا می‌کند).
"""

import logging
import time
from collections import OrderedDict

from core import entitlements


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


def _is_peer_error(exc: Exception) -> bool:
    """تشخیص خطاهای مربوط به Peer نامعتبر یا غیرقابل‌دسترسی در Telethon/Telegram."""
    name = type(exc).__name__
    if name in (
        "PeerIdInvalidError",
        "ChannelInvalidError",
        "ChannelPrivateError",
        "ChatWriteForbiddenError",
        "UserIsBlockedError",
        "InputUserDeactivatedError",
    ):
        return True
    msg = str(exc).lower()
    return (
        "invalid peer" in msg
        or "input entity" in msg
        or "peer_id_invalid" in msg
    )


async def resolve_entity_safe(client, ref, logger: logging.Logger | None = None):
    """
    تبدیل امن شناسه/یوزرنیم به Entity واقعی.
    - پس از ری‌استارت با StringSession کش دیالوگ‌ها خالی است؛ در صورت خطا یا min=True یک بار get_dialogs می‌زند.
    - آیدی مثبت کاربر/ربات را ابتدا مستقیم بررسی می‌کند و فقط پس از خطا fallback به -100 می‌زند.
    """
    if isinstance(ref, str) and ref.lstrip("-").isdigit():
        ref = int(ref)

    async def _try_get(target):
        try:
            ent = await client.get_entity(target)
            if getattr(ent, "min", False):
                return None
            return ent
        except Exception:
            return None

    ent = await _try_get(ref)
    if ent is not None:
        return ent

    # اگر کش خالی است (StringSession)، دیالوگ‌ها را گرم کن و دوباره تلاش کن
    if hasattr(client, "get_dialogs"):
        try:
            await client.get_dialogs(limit=200)
        except Exception as e:
            if logger:
                logger.debug(f"Warm dialogs failed: {e}")

        ent = await _try_get(ref)
        if ent is not None:
            return ent

    if isinstance(ref, int) and 0 < ref < 10_000_000_000:
        ent = await _try_get(int(f"-100{ref}"))
        if ent is not None:
            return ent

    return None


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
    یافتن مقصد ذخیره‌سازی معتبر با پشتیبانی از حالت saved و fallback امن به Saved Messages.
    """
    from database import db

    now = time.monotonic()
    if cache is not None and feature_name in cache:
        _, cached_peer, ts = cache[feature_name]
        if (now - ts) < ttl:
            return cached_peer

    target = await db.get_storage_target(user_id, feature_name)
    default_peer = my_id if my_id is not None else "me"

    if (
        not target
        or target.get("target_type") == "saved"
        or not target.get("target_id")
        or target.get("target_id") == my_id
    ):
        if cache is not None:
            cache[feature_name] = (my_id, default_peer, now)
        return default_peer

    dest_id = target["target_id"]
    peer = await resolve_entity_safe(client, dest_id, logger)
    if peer is None:
        logger.warning(
            f"Unresolvable storage peer {dest_id} for {feature_name}; falling back to Saved Messages"
        )
        # مقصد خراب را موقت کش نکن تا با اصلاح بعدی سریع عمل کند، ولی همین لحظه امن بفرست
        return default_peer

    if cache is not None:
        cache[feature_name] = (dest_id, peer, now)
    return peer


async def send_with_peer_fallback(
    dest_peer,
    my_id: int | None,
    logger: logging.Logger,
    send_fn,
    *,
    cache: dict | None = None,
    feature_name: str | None = None,
):
    """
    اجرای ارسال روی dest_peer و در صورت خطای Peer نامعتبر/مسدود، fallback خودکار به Saved Messages («me»).
    """
    try:
        return await send_fn(dest_peer)
    except Exception as e:
        if not _is_peer_error(e):
            raise

        if cache is not None and feature_name:
            cache.pop(feature_name, None)

        fallback = my_id if (my_id is not None and dest_peer not in (my_id, "me")) else "me"
        if dest_peer == "me":
            raise

        logger.warning(
            f"Peer error ({type(e).__name__}) on {dest_peer!r}; retrying on {fallback!r}"
        )
        try:
            return await send_fn(fallback)
        except Exception as e2:
            if fallback != "me" and _is_peer_error(e2):
                logger.warning(
                    f"Peer fallback {fallback!r} also failed ({type(e2).__name__}); retrying on 'me'"
                )
                return await send_fn("me")
            raise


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

    async def _is_entitled(self, feature_key: str | None = None) -> bool:
        """بررسی fail-closed دسترسی مالک سلف‌بات به قابلیت (بدون نشت خطا)."""
        key = feature_key or self.name
        try:
            return bool(await entitlements.is_feature_allowed(self.user_id, key))
        except Exception as e:
            self.logger.debug(f"entitlement check failed ({key}): {e}")
            return False
