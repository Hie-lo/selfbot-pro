"""
کلاس پایه پلاگین و ابزارهای مشترک سبک برای مصرف حافظه/CPU بهینه.

⚠️ هر دستور/قابلیت جدید یا تغییرکرده → bot/help_content.py را هم به‌روز کنید
(tests/test_help_coverage.py دستورات جاافتاده را پیدا می‌کند).
"""

import asyncio
import html
import logging
import time
from collections import OrderedDict

from core import entitlements, runtime
from core.economy_config import get_tier_economy
from core.feature_registry import get_feature
from database import db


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

    async def _require_entitlement(
        self,
        event,
        feature_key: str | None = None,
        *,
        auto_delete_seconds: float = 15.0,
    ) -> bool:
        """بررسی دسترسی دستور خروجی صریح + نمایش کارت قفل inline یا fallback متنی."""
        key = feature_key or self.name
        peer_cache = getattr(self, "_lock_peer_cache", None)
        if peer_cache is None:
            peer_cache = [None]
            self._lock_peer_cache = peer_cache
        return await require_entitlement_for_client(
            self.client,
            self.user_id,
            event,
            key,
            logger=self.logger,
            auto_delete_seconds=auto_delete_seconds,
            bot_peer_cache=peer_cache,
        )


_AUTO_DELETE_TASKS: set[asyncio.Task] = set()
_LOCK_WARN_COOLDOWN: dict[tuple[int, int, str], float] = {}
_LOCK_COOLDOWN_SECONDS = 5.0
_MAX_LOCK_COOLDOWN_ENTRIES = 4096
_DEFAULT_LOGGER = logging.getLogger("plugin.entitlement_warn")


def _reset_entitlement_warning_state() -> None:
    """پاک‌سازی کش cooldown هشدار قفل و تسک‌های زمان‌بندی‌شده در تست‌ها."""
    _LOCK_WARN_COOLDOWN.clear()
    for t in list(_AUTO_DELETE_TASKS):
        if not t.done():
            try:
                t.cancel()
            except RuntimeError:
                pass
    _AUTO_DELETE_TASKS.clear()


def schedule_auto_delete(
    client,
    chat_id: int | str,
    target_msg,
    delay: float,
    logger: logging.Logger,
) -> None:
    """حذف خودکار پیام هشدار بیرون از Saved Messages پس از تاخیر مشخص."""
    if target_msg is None or delay <= 0:
        return

    async def _worker() -> None:
        try:
            await asyncio.sleep(delay)
            if hasattr(target_msg, "delete"):
                try:
                    await target_msg.delete()
                    return
                except Exception:
                    pass
            msg_id = getattr(target_msg, "id", None)
            if msg_id is not None and hasattr(client, "delete_messages"):
                await client.delete_messages(chat_id, [msg_id])
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.debug(f"lock warning auto-delete skipped: {exc}")

    try:
        task = asyncio.create_task(_worker())
    except RuntimeError:
        return
    _AUTO_DELETE_TASKS.add(task)
    task.add_done_callback(_AUTO_DELETE_TASKS.discard)


_schedule_auto_delete = schedule_auto_delete


def _build_lock_fallback_html(
    feature_key: str,
    detail: dict[str, object],
    bot_username: str,
) -> tuple[str, str | None, str | None]:
    """تولید متن fallback HTML و لینک اختیاری برای دکمه‌ی PV ربات."""
    meta = get_feature(feature_key)
    raw_title = meta.title_fa if meta else feature_key
    safe_title = html.escape(raw_title)
    source = str(detail.get("source") or "")
    shop_bot = bot_username or "selfer_pro_bot"

    if source == "point_locked":
        cost = int(detail.get("unlock_point_cost") or 0)
        url = f"https://t.me/{shop_bot}?start=shop_{feature_key}"
        msg_html = (
            f"🔒 قابلیت «<b>{safe_title}</b>» قفل است\n"
            f"🪙 هزینه فعال‌سازی دائمی: <b>{cost:,} سکه</b>\n"
            f'🛒 <a href="{url}">رفتن به فروشگاه Xp</a>'
        )
        return msg_html, "🛒 خرید از فروشگاه Xp", url

    if source == "tier":
        req_order = meta.min_default_tier_order if meta else None
        tier_label = (
            get_tier_economy(int(req_order)).title_fa
            if req_order is not None
            else "سطوح بالاتر"
        )
        url = f"https://t.me/{shop_bot}?start=profile"
        msg_html = (
            f"🔒 قابلیت «<b>{safe_title}</b>» نیاز به سطح «<b>{html.escape(tier_label)}</b>» دارد\n"
            f'👤 <a href="{url}">مشاهده پروفایل در Xp</a>'
        )
        return msg_html, "👤 مشاهده در Xp", url

    if source == "global_disabled":
        return f"⛔ قابلیت «<b>{safe_title}</b>» موقتاً توسط مدیریت غیرفعال است.", None, None

    if source == "override_deny":
        return f"⛔ دسترسی شما به «<b>{safe_title}</b>» محدود شده است.", None, None

    url = f"https://t.me/{shop_bot}?start=shop"
    return (
        f"🔒 قابلیت «<b>{safe_title}</b>» قفل است\n"
        f'🛒 <a href="{url}">رفتن به فروشگاه Xp</a>',
        "🛒 فروشگاه Xp",
        url,
    )


async def require_entitlement_for_client(
    client,
    user_id: int,
    event,
    feature_key: str,
    *,
    logger: logging.Logger | None = None,
    auto_delete_seconds: float = 15.0,
    bot_peer_cache: list | None = None,
) -> bool:
    """
    گارد دسترسی یکپارچه برای دستورات خروجی صریح سلف‌بات:
      1. در صورت مجاز بودن، فوراً True برمی‌گرداند.
      2. در صورت قفل بودن، با cooldown ۵ ثانیه از spam جلوگیری می‌کند.
      3. ابتدا کارت inline (`lock:<feature_key>`) را می‌فرستد، سپس پیام دستور را حذف می‌کند.
      4. در شکست inline، متن HTML به همراه دکمه‌ی اختیاری در PV ربات ارسال می‌شود.
      5. بیرون از Saved Messages، هشدار را پس از auto_delete_seconds پاک می‌کند.
    """
    log = logger or _DEFAULT_LOGGER
    try:
        if bool(await entitlements.is_feature_allowed(int(user_id), str(feature_key))):
            return True
        detail = await entitlements.get_feature_resolution_detail(int(user_id), str(feature_key))
    except Exception as exc:
        log.debug(f"entitlement detail check failed ({feature_key}): {exc}")
        return False

    if bool(detail.get("allowed")):
        return True

    chat_id = getattr(event, "chat_id", None)
    if chat_id is None:
        return False

    now_mono = time.monotonic()
    if len(_LOCK_WARN_COOLDOWN) >= _MAX_LOCK_COOLDOWN_ENTRIES:
        stale = [k for k, ts in _LOCK_WARN_COOLDOWN.items() if now_mono - ts >= _LOCK_COOLDOWN_SECONDS]
        for k in stale:
            _LOCK_WARN_COOLDOWN.pop(k, None)
        while len(_LOCK_WARN_COOLDOWN) >= _MAX_LOCK_COOLDOWN_ENTRIES:
            _LOCK_WARN_COOLDOWN.pop(next(iter(_LOCK_WARN_COOLDOWN)), None)

    try:
        cd_chat_id = int(chat_id)
    except Exception:
        cd_chat_id = 0
    cd_key = (int(user_id), cd_chat_id, str(feature_key))
    prev_ts = _LOCK_WARN_COOLDOWN.get(cd_key)
    if prev_ts is not None and (now_mono - prev_ts) < _LOCK_COOLDOWN_SECONDS:
        return False
    _LOCK_WARN_COOLDOWN[cd_key] = now_mono

    tg_id: int | None = None
    try:
        u_row = await db.get_user_by_db_id(int(user_id))
        if u_row and u_row.get("telegram_id"):
            tg_id = int(u_row["telegram_id"])
    except Exception:
        tg_id = None
    if tg_id is None and hasattr(client, "get_me"):
        try:
            me = await client.get_me()
            if me is not None and getattr(me, "id", None) is not None:
                tg_id = int(me.id)
        except Exception:
            tg_id = None

    is_saved = (chat_id == "me") or (tg_id is not None and str(chat_id) == str(tg_id))

    rt_bot_uname = str(getattr(runtime, "bot_username", "") or "").strip().lstrip("@")
    if not rt_bot_uname and getattr(runtime, "bot", None) is not None:
        rt_bot_uname = str(getattr(runtime.bot, "username", "") or "").strip().lstrip("@")

    inline_sent_msg = None
    inline_ok = False
    if rt_bot_uname and hasattr(client, "inline_query"):
        try:
            peer = (
                bot_peer_cache[0]
                if bot_peer_cache and bot_peer_cache[0] is not None
                else None
            )
            if peer is None:
                peer = await client.get_input_entity(rt_bot_uname)
                if bot_peer_cache is not None and len(bot_peer_cache) > 0:
                    bot_peer_cache[0] = peer
            results = await asyncio.wait_for(
                client.inline_query(peer, f"lock:{feature_key}", entity=chat_id),
                timeout=8.0,
            )
            if results:
                inline_sent_msg = await results[0].click(
                    chat_id,
                    reply_to=getattr(event, "reply_to_msg_id", None),
                )
                inline_ok = True
                try:
                    await event.delete()
                except Exception:
                    pass
        except Exception as exc:
            log.debug(f"inline lock card skipped ({feature_key}): {type(exc).__name__}: {exc}")

    if inline_ok:
        if not is_saved and inline_sent_msg is not None:
            _schedule_auto_delete(client, chat_id, inline_sent_msg, auto_delete_seconds, log)
        return False

    shop_bot = rt_bot_uname or "selfer_pro_bot"
    fallback_html, btn_label, btn_url = _build_lock_fallback_html(str(feature_key), detail, shop_bot)
    delete_target = None
    if hasattr(event, "edit"):
        try:
            await event.edit(fallback_html, parse_mode="html")
            delete_target = event
        except Exception:
            delete_target = None
    if delete_target is None and hasattr(client, "send_message"):
        try:
            delete_target = await client.send_message(
                chat_id,
                fallback_html,
                parse_mode="html",
            )
        except Exception as exc:
            log.debug(f"fallback lock warning send failed ({feature_key}): {exc}")

    if not is_saved and delete_target is not None:
        _schedule_auto_delete(client, chat_id, delete_target, auto_delete_seconds, log)

    # ارسال دکمه‌ی خرید به PV کاربر (best-effort) در صورت شکست ارسال inline
    bot_obj = getattr(runtime, "bot", None)
    if bot_obj is not None and tg_id is not None and btn_label and btn_url:
        try:
            from telegram import InlineKeyboardButton, InlineKeyboardMarkup

            await bot_obj.send_message(
                chat_id=int(tg_id),
                text=fallback_html,
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(btn_label, url=btn_url)]]),
                disable_web_page_preview=True,
            )
        except Exception as exc:
            log.debug(f"bot PV lock notice skipped ({feature_key}): {exc}")

    return False
