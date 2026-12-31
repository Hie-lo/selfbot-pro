"""
ارسال مدیا بدون آلوده کردن لیست Recents

تلگرام وقتی اکانت یک **استیکر** یا **گیف (animation)** می‌فرستد، آن را به
لیست «استیکرهای اخیر» و «گیف‌های ذخیره‌شده» اضافه می‌کند. سه حالت:

  document → استیکر/گیف به‌صورت فایل ارسال می‌شود + حذف از Recents (پیش‌فرض)
  cleanup  → به‌صورت استیکر/گیف واقعی ارسال می‌شود + حذف از Recents
  off      → کاری انجام نمی‌شود

⚠️ نکته‌ی مهم (باگ واقعی که رفع شد):
  در Telethon، اگر مدیا «مرجع» باشد (MessageMediaDocument/Document/InputDocument
  که از خود تلگرام می‌آید)، پارامتر force_document **نادیده گرفته می‌شود**
  (utils.get_input_media) و سرور همان استیکر/گیف را می‌فرستد → به Recents
  اضافه می‌شود. پس در هر سه حالت (به‌جز off) بعد از ارسال، حتماً
  SaveRecentSticker/SaveGif با unsave=True صدا زده می‌شود تا لیست تمیز بماند.

نکته: فایلی که از دیسک آپلود می‌شود (webp/tgs/webm) استیکر نمی‌شود؛ آنجا
force_document واقعاً کار می‌کند.
"""

import asyncio
import hashlib
import logging
import os
import time

from telethon import helpers, utils
from telethon.client.uploads import _resize_photo_if_needed
from telethon.errors import FloodWaitError, MediaInvalidError, RPCError
from telethon.tl import types
from telethon.tl.custom.inputsizedfile import InputSizedFile
from telethon.tl.functions.messages import (
    ClearRecentStickersRequest,
    SaveGifRequest,
    SaveRecentStickerRequest,
)
from telethon.tl.functions.upload import (
    SaveBigFilePartRequest,
    SaveFilePartRequest,
)

from config import CLEAN_RECENTS_MODE

logger = logging.getLogger("media")

FAST_TRANSFER_THRESHOLD = 1 * 1024 * 1024  # ۱ مگابایت به بالا ← انتقال موازی با تکه ۵۱۲ کیلوبایتی
FAST_PART_SIZE_KB = 512
FAST_PART_SIZE = FAST_PART_SIZE_KB * 1024  # 524,288 bytes (حداکثر مجاز تلگرام)
FAST_WORKERS = 4                           # حداکثر بافر رم: ۴ × ۵۱۲ کیلوبایت = ۲ مگابایت


# ═══════════════════════════════════
# تشخیص نوع مدیا
# ═══════════════════════════════════


UNSENDABLE_MEDIA_TYPES = (
    types.MessageMediaEmpty,
    types.MessageMediaGame,
    types.MessageMediaInvoice,
    types.MessageMediaUnsupported,
)


def sanitize_media(media):
    """
    پاکسازی مدیا قبل از ارسال:
      - از MessageMediaWebPage در صورت وجود Photo/Document معتبر استخراج می‌کند؛ وگرنه None.
      - مدیاهای غیرقابل‌ارسال (Game/Invoice/Unsupported/Empty) را None برمی‌گرداند.
      - MessageMediaStory را برای تلاش ارسال/فوروارد نگه می‌دارد.
    """
    if media is None:
        return None
    if isinstance(media, types.MessageMediaWebPage):
        wp = getattr(media, "webpage", None)
        doc = getattr(wp, "document", None)
        photo = getattr(wp, "photo", None)
        if isinstance(doc, types.Document):
            return types.MessageMediaDocument(document=doc)
        if isinstance(photo, types.Photo):
            return types.MessageMediaPhoto(photo=photo)
        return None
    if isinstance(media, UNSENDABLE_MEDIA_TYPES):
        return None
    return media


def _document_of(item):
    """Document را از Message / MessageMediaDocument / Document بیرون می‌کشد"""
    if isinstance(item, types.Message):
        item = item.media
    if isinstance(item, types.MessageMediaDocument):
        item = item.document
    return item if isinstance(item, types.Document) else None


def _attr_names(item) -> list:
    doc = _document_of(item)
    return list(doc.attributes or []) if doc else []


def is_sticker(item) -> bool:
    return any(
        isinstance(a, types.DocumentAttributeSticker) for a in _attr_names(item)
    )


def is_animation(item) -> bool:
    """گیف (animation یا ویدیوی بی‌صدا)"""
    return any(
        isinstance(a, types.DocumentAttributeAnimated)
        or (isinstance(a, types.DocumentAttributeVideo) and getattr(a, "nosound", False))
        for a in _attr_names(item)
    )


def _has_video_attr(item) -> bool:
    return any(
        isinstance(a, types.DocumentAttributeVideo) for a in _attr_names(item)
    )


def needs_recents_protection(item) -> bool:
    return is_sticker(item) or is_animation(item)


def is_reference(item) -> bool:
    """
    آیا مدیا «مرجع» است (از خود تلگرام)؟ روی این نوع، force_document
    بی‌اثر است و استیکر/گیف واقعی ارسال می‌شود.
    """
    if isinstance(item, types.Message):
        item = item.media
    if isinstance(item, (types.MessageMediaDocument, types.InputDocument,
                         types.Document)):
        return True
    if isinstance(item, types.MessageMediaPhoto):
        return True
    return False


def media_kind(item) -> str:
    if is_sticker(item):
        return "استیکر"
    if is_animation(item):
        return "گیف"
    return ""


# ═══════════════════════════════════
# ارسال امن
# ═══════════════════════════════════


async def send_media_clean(
    client,
    dest,
    media,
    caption: str | list | None = None,
    reply_to=None,
    mode: str = None,
    guard: "RecentsGuard" = None,
    orig_kind: str = "",
    source_msg=None,
    source_chat=None,
    parse_mode: str | None = None,
):
    """
    ارسال مدیا (تکی یا آلبوم/اسلاید) با پاکسازی مدیای غیرقابل‌ارسال،
    fallback ثانویه با forward_messages (برای استوری و انواع پیچیده)، fallback متنی و پاکسازی Recents.
    """
    is_album = isinstance(media, (list, tuple))
    if is_album:
        cleaned_list = [sanitize_media(m) for m in media]
        media = [m for m in cleaned_list if m is not None]
        if not media:
            text_fallback = (
                "\n".join(c for c in caption if c).strip()
                if isinstance(caption, (list, tuple))
                else (caption or "")
            )
            if text_fallback:
                msg_kwargs = {"reply_to": reply_to} if reply_to is not None else {}
                if parse_mode:
                    msg_kwargs["parse_mode"] = parse_mode
                return await client.send_message(dest, text_fallback, **msg_kwargs)
            return None
        if len(media) == 1:
            media = media[0]
            is_album = False
            if isinstance(caption, (list, tuple)):
                caption = next((c for c in caption if c), None) or (caption[0] if caption else None)
    else:
        media = sanitize_media(media)
        if media is None:
            if caption:
                msg_kwargs = {"reply_to": reply_to} if reply_to is not None else {}
                if parse_mode:
                    msg_kwargs["parse_mode"] = parse_mode
                return await client.send_message(dest, caption, **msg_kwargs)
            return None

    mode = (mode or CLEAN_RECENTS_MODE or "document").lower()
    sample_items = media if is_album else [media]
    protect = (
        any(needs_recents_protection(m) for m in sample_items)
        or orig_kind in ("استیکر", "گیف")
    )

    kwargs = {}
    if caption:
        kwargs["caption"] = caption
    if reply_to:
        kwargs["reply_to"] = reply_to
    if parse_mode:
        kwargs["parse_mode"] = parse_mode

    if protect and mode == "document":
        # برای فایل‌های دیسکی واقعاً «فایل» می‌شود؛ برای مرجع‌ها بی‌اثر است
        # (به همین دلیل پایین‌تر حتماً از Recents هم پاک می‌کنیم)
        kwargs["force_document"] = True

    try:
        sent = await fast_send_file(client, dest, media, **kwargs)
    except (MediaInvalidError, TypeError, ValueError) as e:
        if isinstance(e, ValueError) and "input entity" in str(e).lower():
            raise
        logger.warning(f"Media send failed ({type(e).__name__}: {e}); trying secondary fallback")

        # ۲) Fallback ثانویه: فوروارد مستقیم (برای Story و مدیاهای پیچیده)
        if source_msg is not None and hasattr(client, "forward_messages"):
            try:
                msgs_arg = source_msg if isinstance(source_msg, (list, tuple)) else [source_msg]
                fwd_kwargs = {"from_peer": source_chat} if source_chat is not None else {}
                return await client.forward_messages(dest, messages=msgs_arg, **fwd_kwargs)
            except FloodWaitError:
                raise
            except ValueError as ve:
                if "input entity" in str(ve).lower():
                    raise
                logger.debug(f"forward_messages fallback failed: {ve}")
            except Exception as fe:
                logger.debug(f"forward_messages fallback skipped: {type(fe).__name__}: {fe}")

        # ۳) Fallback نهایی: ارسال فقط متن/کپشن بدون فایل
        text_fallback = (
            "\n".join(c for c in caption if c).strip()
            if isinstance(caption, (list, tuple))
            else (caption or "")
        )
        if not text_fallback and source_msg is not None:
            first_src = source_msg[0] if isinstance(source_msg, (list, tuple)) else source_msg
            text_fallback = getattr(first_src, "text", None) or ""
        if text_fallback:
            msg_kwargs = {"reply_to": reply_to} if reply_to is not None else {}
            if parse_mode:
                msg_kwargs["parse_mode"] = parse_mode
            return await client.send_message(dest, text_fallback, **msg_kwargs)
        return None

    sent_list = sent if isinstance(sent, (list, tuple)) else ([sent] if sent is not None else [])
    for idx, s_msg in enumerate(sent_list):
        sent_media = getattr(s_msg, "media", None)
        src_item = sample_items[idx] if idx < len(sample_items) else sample_items[0]
        detected_kind = orig_kind or media_kind(src_item) or (
            media_kind(sent_media) if sent_media is not None else ""
        )
        should_clean = protect or (
            sent_media is not None
            and (is_sticker(sent_media) or is_animation(sent_media) or _has_video_attr(sent_media))
        )
        if not should_clean:
            continue
        if guard is not None:
            guard.submit(sent_media, kind=detected_kind, row=None)
            if not detected_kind:
                guard.submit(sent_media or src_item)
            elif sent_media is not None and media_kind(sent_media) != detected_kind:
                guard.submit(src_item, kind=detected_kind)
        else:
            cleaned = False
            if sent_media is not None:
                cleaned = await cleanup_recents(client, sent_media, raise_on_flood=False)
            if not cleaned and needs_recents_protection(src_item):
                await cleanup_recents(client, src_item, raise_on_flood=False)
            if sent_media is not None and (
                detected_kind in ("استیکر", "گیف")
                or is_sticker(sent_media)
                or is_animation(sent_media)
            ):
                _schedule_delayed_unsave(client, sent_media)

    return sent


# ═══════════════════════════════════
# پاکسازی Recents
# ═══════════════════════════════════

_delayed_unsave_tasks: set[asyncio.Task] = set()


def _schedule_delayed_unsave(client, item, delay: float = 1.0) -> None:
    """تلاش مجدد غیرمسدودکننده برای رفع race ثبت شدن استیکر/گیف در Recents تلگرام."""
    if not item or not hasattr(client, "__call__"):
        return

    async def _delayed():
        try:
            await asyncio.sleep(delay)
            await cleanup_recents(client, item, raise_on_flood=False)
        except asyncio.CancelledError:
            return
        except Exception as e:
            logger.debug(f"Delayed recents unsave skipped: {e}")

    try:
        task = asyncio.create_task(_delayed())
        _delayed_unsave_tasks.add(task)
        task.add_done_callback(_delayed_unsave_tasks.discard)
    except RuntimeError:
        pass


async def _unsave(
    client,
    input_doc,
    sticker: bool,
    gif: bool,
    *,
    raise_on_flood: bool = False,
) -> bool:
    """حذف ایمن استیکر/گیف از لیست‌های Recents با Raw API."""
    done = False

    if input_doc is None or isinstance(input_doc, types.InputDocumentEmpty):
        return False

    if gif:
        try:
            await client(SaveGifRequest(id=input_doc, unsave=True))
            done = True
        except FloodWaitError as e:
            if raise_on_flood:
                raise
            logger.debug(f"SaveGif(unsave) flood-wait skipped ({e.seconds}s)")
        except Exception as e:
            logger.debug(f"SaveGif(unsave) skipped: {e}")

    if sticker:
        try:
            await client(SaveRecentStickerRequest(id=input_doc, unsave=True, attached=False))
            done = True
        except FloodWaitError as e:
            if raise_on_flood:
                raise
            logger.debug(f"SaveRecentSticker(unsave) flood-wait skipped ({e.seconds}s)")
        except Exception as e:
            logger.debug(f"SaveRecentSticker(unsave) skipped: {e}")

    return done


async def unsave_by_reference(
    client,
    doc_id,
    access_hash,
    file_reference,
    kind: str,
    *,
    raise_on_flood: bool = False,
) -> bool:
    """
    پاکسازی Recents با «مرجع ذخیره‌شده» — وقتی attributes مدیا در دست نیست.
    """
    if kind not in ("استیکر", "گیف"):
        return False
    if not doc_id or not access_hash or not file_reference:
        return False
    try:
        ref = bytes(file_reference)
        input_doc = types.InputDocument(
            id=int(doc_id), access_hash=int(access_hash), file_reference=ref,
        )
    except Exception:
        return False

    return await _unsave(
        client,
        input_doc,
        sticker=(kind == "استیکر"),
        gif=(kind == "گیف"),
        raise_on_flood=raise_on_flood,
    )


async def cleanup_recents(
    client,
    *items,
    raise_on_flood: bool = False,
) -> bool:
    """
    حذف استیکر/گیف/ویدیوی متحرک از لیست‌های Recents بلافاصله پس از ارسال (best-effort).
    """
    done = False

    for item in items:
        if not item:
            continue

        kind_sticker = is_sticker(item)
        kind_gif = is_animation(item) or _has_video_attr(item)
        if not (kind_sticker or kind_gif):
            continue

        try:
            input_doc = utils.get_input_document(item)
        except Exception:
            continue

        if await _unsave(
            client,
            input_doc,
            kind_sticker,
            kind_gif,
            raise_on_flood=raise_on_flood,
        ):
            done = True

    return done


class RecentsGuard:
    """
    پاکسازی استیکر/گیف از Recents در پس‌زمینه — بدون کند کردن ارسال.

    چرا لازم است؟
      ۱) پاکسازی درون‌خطی اگر FloodWait بخورد بی‌صدا رد می‌شد و استیکر
         در لیست می‌ماند (همان ایرادی که کاربر دید).
      ۲) اگر بلافاصله بعد از ارسال پاک کنیم، ممکن است سرور هنوز استیکر را
         ثبت نکرده باشد و unsave بی‌اثر شود → کمی صبر می‌کنیم.

    هر مورد چند بار تلاش می‌شود؛ FloodWait → صبر و تلاش دوباره.
    """

    FIRST_DELAY = 0.8         # مهلت ثبت سمت سرور
    GROUP = 20                # در هر دور چند مورد پردازش شود
    RETRY_WAITS = (1.5, 4.0)  # فاصله‌ی تلاش‌های دوباره
    MAX_WAIT = 60.0           # سقف صبر روی FloodWait پاکسازی
    FLOOD_BUDGET = 120.0      # مجموع صبر مجاز برای پاکسازی یک مورد
    CLOSE_TIMEOUT = 30.0      # سقف انتظار برای تمام شدن کارگر

    def __init__(self, client):
        self.client = client
        self.queued = 0
        self.cleaned = 0
        self.failed = 0
        self._q: asyncio.Queue = None
        self._task = None
        self._closed = False

    def start(self) -> None:
        if self._q is None:
            self._q = asyncio.Queue()
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._worker())

    def submit(self, media=None, kind: str = "", row: dict = None) -> None:
        """یک مورد برای پاکسازی؛ media یا row (مرجع ذخیره‌شده) کافی است"""
        if not kind:
            kind = media_kind(media)
        if kind not in ("استیکر", "گیف"):
            return
        if media is None and not (row and row.get("doc_id")):
            return

        self.start()
        self.queued += 1
        self._q.put_nowait((media, kind, row))

    # ── کارگر ──
    async def _worker(self) -> None:
        try:
            while True:
                item = await self._q.get()
                if item is None:
                    self._q.task_done()
                    return
                group = [item]
                while len(group) < self.GROUP:
                    try:
                        nxt = self._q.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    if nxt is None:
                        self._q.task_done()
                        self._closed = True
                        break
                    group.append(nxt)

                # مهلت ثبت سمت سرور (یک‌بار برای کل گروه)
                await asyncio.sleep(self.FIRST_DELAY)

                await asyncio.gather(*[self._clean(*it) for it in group],
                                     return_exceptions=True)
                for _ in group:
                    self._q.task_done()
        except asyncio.CancelledError:
            return

    def _pending(self) -> int:
        if self._q is None:
            return 0
        # qsize=0 ولی کارگر ممکن است در خواب FIRST_DELAY باشد؛ unfinished_tasks را هم چک کن
        try:
            return max(self._q.qsize(), self._q.unfinished_tasks)
        except AttributeError:
            return self._q.qsize()

    async def _clean(self, media, kind: str, row: dict) -> None:
        """
        پاکسازی یک مورد.

        سیاست تلاش دوباره:
          • FloodWait → صبر و تلاش دوباره (تا سقف بودجه)
          • نتیجه‌ی نامشخص (unsave بی‌اثر) → یک تلاش دوباره‌ی کوتاه
          • خطای واقعی → همان لحظه ثبت می‌شود (تلاش دوباره بی‌فایده است)
        """
        spent = 0.0
        attempts = 1 + len(self.RETRY_WAITS)

        for attempt in range(attempts):
            if attempt:
                await asyncio.sleep(self.RETRY_WAITS[min(attempt, len(self.RETRY_WAITS)) - 1])
            try:
                ok = False
                if media is not None:
                    ok = await cleanup_recents(self.client, media, raise_on_flood=True)
                if not ok and row:
                    ok = await unsave_by_reference(
                        self.client, row.get("doc_id"), row.get("doc_hash"),
                        row.get("file_ref"), kind, raise_on_flood=True,
                    )
                if ok:
                    self.cleaned += 1
                    return
                if attempt >= 1:
                    break          # نتیجه‌ی نامشخص → بیشتر از یک‌بار تلاش نکن
            except FloodWaitError as e:
                wait = min(float(getattr(e, "seconds", 5) or 5), self.MAX_WAIT)
                spent += wait
                if spent > self.FLOOD_BUDGET:
                    break
                logger.debug(f"recents cleanup flood wait {wait:.0f}s")
                await asyncio.sleep(wait)
            except Exception as e:
                logger.debug(f"recents cleanup error: {type(e).__name__}: {e}")
                self.failed += 1
                logger.warning(
                    f"recents cleanup failed ({type(e).__name__}) — "
                    "استیکر/گیف ممکن است در Recents بماند"
                )
                return

        self.failed += 1
        logger.warning("recents cleanup gave up (مدیا در Recents ماند)")

    # ── پایان کار ──
    async def flush(self, timeout: float = 90.0) -> bool:
        """صبر تا خالی شدن صف پاکسازی (با سقف زمانی)"""
        if self._q is None:
            return True
        deadline = time.monotonic() + timeout
        while self._pending() > 0 or (self.cleaned + self.failed) < self.queued:
            if time.monotonic() > deadline:
                logger.warning(
                    f"recents guard: {self._pending()} مورد در صف، {self.queued - self.cleaned - self.failed} در پردازش (مهلت تمام شد)"
                )
                return False
            await asyncio.sleep(0.2)
        return True

    async def close(self, wait: bool = True) -> None:
        if self._q is None:
            return
        if wait:
            await self.flush()
        self._q.put_nowait(None)
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=self.CLOSE_TIMEOUT if wait else 1.0)
            except Exception:
                self._task.cancel()
                await asyncio.gather(self._task, return_exceptions=True)

    def stats_text(self) -> str:
        if not self.queued:
            return ""
        out = f"🧹 پاکسازی Recents: {self.cleaned}"
        if self.failed:
            out += f" (ناموفق: {self.failed})"
        return out


def make_guard(client) -> RecentsGuard:
    return RecentsGuard(client)


# ═══════════════════════════════════
# انتقال سریع موازی و استریم‌شده روی دیسک (کم‌مصرف در CPU و RAM)
# ═══════════════════════════════════


def _compute_md5_streaming(file_path: str, chunk_size: int = FAST_PART_SIZE):
    h = hashlib.md5()
    with open(file_path, "rb") as fh:
        while True:
            buf = fh.read(chunk_size)
            if not buf:
                break
            h.update(buf)
    return h


def _read_at(fh, offset: int, size: int) -> bytes:
    fh.seek(offset)
    return fh.read(size)


def _write_at(fh, offset: int, data: bytes) -> None:
    fh.seek(offset)
    fh.write(data)


async def fast_upload_file(
    client,
    file_path: str,
    *,
    part_size_kb: int = FAST_PART_SIZE_KB,
    workers: int = FAST_WORKERS,
):
    """
    آپلود استریم‌شده و موازی فایل از دیسک با تکه‌های ۵۱۲ کیلوبایتی.
    کل فایل هیچ‌وقت وارد RAM نمی‌شود (حداکثر workers × 512 KB).
    """
    if (
        not hasattr(client, "upload_file")
        or not isinstance(file_path, str)
        or not os.path.isfile(file_path)
    ):
        return await client.upload_file(file_path, part_size_kb=part_size_kb)

    file_size = os.path.getsize(file_path)
    if file_size == 0 or file_size < FAST_TRANSFER_THRESHOLD:
        return await client.upload_file(file_path, part_size_kb=part_size_kb)

    part_size = part_size_kb * 1024
    part_count = (file_size + part_size - 1) // part_size
    file_id = helpers.generate_random_long()
    file_name = os.path.basename(file_path) or str(file_id)
    is_big = file_size > 10 * 1024 * 1024

    hash_md5 = None if is_big else await asyncio.to_thread(_compute_md5_streaming, file_path, part_size)

    queue: asyncio.Queue[int] = asyncio.Queue()
    for idx in range(part_count):
        queue.put_nowait(idx)

    read_lock = asyncio.Lock()
    logger.debug(
        f"Fast upload: {file_name} ({file_size} B, {part_count} parts × {part_size_kb} KB, workers={min(workers, part_count)})"
    )

    with open(file_path, "rb") as fh:
        async def _worker() -> None:
            while True:
                try:
                    idx = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                offset = idx * part_size
                async with read_lock:
                    chunk = await asyncio.to_thread(_read_at, fh, offset, part_size)

                req = (
                    SaveBigFilePartRequest(file_id, idx, part_count, chunk)
                    if is_big
                    else SaveFilePartRequest(file_id, idx, chunk)
                )
                while True:
                    try:
                        ok = await client(req)
                        if not ok:
                            raise RuntimeError(f"Failed to upload part {idx}")
                        break
                    except FloodWaitError as e:
                        await asyncio.sleep(int(getattr(e, "seconds", 1) or 1))

        worker_tasks = [
            asyncio.create_task(_worker()) for _ in range(min(workers, part_count))
        ]
        try:
            await asyncio.gather(*worker_tasks)
        except BaseException:
            for t in worker_tasks:
                t.cancel()
            await asyncio.gather(*worker_tasks, return_exceptions=True)
            raise

    if is_big:
        return types.InputFileBig(file_id, part_count, file_name)
    return InputSizedFile(file_id, part_count, file_name, md5=hash_md5, size=file_size)


async def _prepare_upload_item(client, file, **kwargs):
    """آماده‌سازی یک فایل محلی یا مدیا با آپلود موازی ۵۱۲ کیلوبایتی بدون تغییر رفتار برای فایل کوچک/مرجع."""
    if not isinstance(file, str) or not os.path.isfile(file) or not hasattr(client, "upload_file"):
        return file

    file_size = os.path.getsize(file)
    is_image = utils.is_image(file)
    force_document = bool(kwargs.get("force_document", False))
    as_image = is_image and not force_document

    if as_image and file_size < FAST_TRANSFER_THRESHOLD and not kwargs.get("_force_album_item"):
        return file

    if as_image:
        resized = await asyncio.to_thread(_resize_photo_if_needed, file, True)
        try:
            if isinstance(resized, str):
                handle = await fast_upload_file(client, resized, part_size_kb=FAST_PART_SIZE_KB)
            else:
                handle = await client.upload_file(resized, part_size_kb=FAST_PART_SIZE_KB)
        finally:
            if not isinstance(resized, str) and hasattr(resized, "close"):
                try:
                    resized.close()
                except Exception:
                    pass
        return types.InputMediaUploadedPhoto(handle, ttl_seconds=kwargs.get("ttl"))

    attributes, mime_type = utils.get_attributes(
        file,
        mime_type=kwargs.get("mime_type"),
        attributes=kwargs.get("attributes"),
        force_document=force_document and not is_image,
        voice_note=bool(kwargs.get("voice_note", False)),
        video_note=bool(kwargs.get("video_note", False)),
        supports_streaming=bool(kwargs.get("supports_streaming", False)),
        thumb=kwargs.get("thumb"),
    )

    handle = await fast_upload_file(client, file, part_size_kb=FAST_PART_SIZE_KB)

    thumb = kwargs.get("thumb")
    thumb_handle = None
    if isinstance(thumb, str) and os.path.isfile(thumb):
        thumb_handle = await fast_upload_file(client, thumb, part_size_kb=FAST_PART_SIZE_KB)
    elif thumb:
        thumb_handle = await client.upload_file(thumb, part_size_kb=FAST_PART_SIZE_KB)

    nosound = kwargs.get("nosound_video")
    if mime_type.split("/")[0] != "video":
        nosound = None

    return types.InputMediaUploadedDocument(
        file=handle,
        mime_type=mime_type,
        attributes=attributes,
        thumb=thumb_handle,
        force_file=force_document and not is_image,
        ttl_seconds=kwargs.get("ttl"),
        nosound_video=nosound,
    )


async def fast_send_file(client, dest, file, **kwargs):
    """
    ارسال فایل تکی یا لیست مدیا (آلبوم/اسلاید) با آپلود استریم‌شده ۵۱۲ کیلوبایتی.
    """
    send_kwargs = {
        k: v for k, v in kwargs.items()
        if k in (
            "caption", "reply_to", "silent", "parse_mode", "buttons",
            "clear_draft", "background", "schedule", "comment_to",
            "formatting_entities", "allow_cache",
            "force_document", "supports_streaming", "ttl",
        )
    }

    if isinstance(file, (list, tuple)):
        if not file:
            return None
        album_prep_kwargs = dict(kwargs, _force_album_item=True)
        prepared = []
        for item in file:
            if item is None:
                continue
            prepared.append(await _prepare_upload_item(client, item, **album_prep_kwargs))
        if not prepared:
            return None
        # تلگرام در هر SendMultiMediaRequest حداکثر ۱۰ آیتم می‌پذیرد
        cap = kwargs.get("caption")
        results = []
        for idx in range(0, len(prepared), 10):
            chunk = prepared[idx : idx + 10]
            chunk_kwargs = dict(send_kwargs)
            if isinstance(cap, (list, tuple)):
                chunk_kwargs["caption"] = list(cap[idx : idx + 10])
            elif idx > 0:
                chunk_kwargs.pop("caption", None)
            arg = chunk[0] if len(chunk) == 1 else chunk
            res = await client.send_file(dest, arg, **chunk_kwargs)
            if isinstance(res, list):
                results.extend(res)
            elif res is not None:
                results.append(res)
        return results

    if (
        not isinstance(file, str)
        or not os.path.isfile(file)
        or not hasattr(client, "upload_file")
    ):
        return await client.send_file(dest, file, **kwargs)

    file_size = os.path.getsize(file)
    is_image = utils.is_image(file)
    force_document = bool(kwargs.get("force_document", False))
    as_image = is_image and not force_document

    # عکس‌های کوچک را به مسیر استاندارد Telethon بسپار تا تغییر سایز تصویر حفظ شود
    if as_image and file_size < FAST_TRANSFER_THRESHOLD:
        return await client.send_file(dest, file, **kwargs)

    media = await _prepare_upload_item(client, file, **kwargs)
    single_send_kwargs = {
        k: v for k, v in send_kwargs.items()
        if k not in ("force_document", "supports_streaming", "ttl")
    }
    return await client.send_file(dest, media, **single_send_kwargs)


async def fast_download_media(
    client,
    message,
    dest: str,
    *,
    workers: int = FAST_WORKERS,
    part_size: int = FAST_PART_SIZE,
) -> str | None:
    """
    دانلود استریم‌شده و موازی فایل‌های >= ۱ مگابایت مستقیم روی دیسک با تکه‌های ۵۱۲ کیلوبایتی.
    فایل‌های کوچک، عکس‌ها و کلاینت‌های تستی به مسیر استاندارد برمی‌گردند.
    """
    doc = _document_of(message)
    doc_size = int(getattr(doc, "size", 0) or 0)
    if (
        doc is None
        or doc_size < FAST_TRANSFER_THRESHOLD
        or not hasattr(client, "iter_download")
    ):
        if hasattr(message, "download_media"):
            return await message.download_media(file=dest)
        return await client.download_media(message, file=dest)

    kind, possible_names = client._get_kind_and_names(doc.attributes or [])
    safe_names = [os.path.basename(n) for n in possible_names if n]
    out_path = client._get_proper_filename(
        dest,
        kind,
        utils.get_extension(doc),
        date=getattr(message, "date", None),
        possible_names=safe_names,
    )
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)

    part_count = (doc_size + part_size - 1) // part_size
    queue: asyncio.Queue[int] = asyncio.Queue()
    for idx in range(part_count):
        queue.put_nowait(idx)

    write_lock = asyncio.Lock()
    bytes_written = 0
    dc_id = getattr(doc, "dc_id", None)
    logger.debug(
        f"Fast download: {os.path.basename(out_path)} ({doc_size} B, {part_count} parts, workers={min(workers, part_count)})"
    )

    completed = False
    try:
        with open(out_path, "wb") as fh:
            async def _worker() -> None:
                nonlocal bytes_written
                while True:
                    try:
                        idx = queue.get_nowait()
                    except asyncio.QueueEmpty:
                        return
                    offset = idx * part_size
                    while True:
                        try:
                            chunk_data = None
                            async for chunk in client.iter_download(
                                doc,
                                offset=offset,
                                limit=1,
                                chunk_size=part_size,
                                request_size=part_size,
                                file_size=doc_size,
                                dc_id=dc_id,
                            ):
                                chunk_data = chunk
                                break
                            if not chunk_data:
                                raise RuntimeError(f"Empty chunk at offset {offset}")
                            async with write_lock:
                                await asyncio.to_thread(_write_at, fh, offset, chunk_data)
                                bytes_written += len(chunk_data)
                            break
                        except FloodWaitError as e:
                            await asyncio.sleep(int(getattr(e, "seconds", 1) or 1))

            worker_tasks = [
                asyncio.create_task(_worker()) for _ in range(min(workers, part_count))
            ]
            try:
                await asyncio.gather(*worker_tasks)
            except BaseException:
                for t in worker_tasks:
                    t.cancel()
                await asyncio.gather(*worker_tasks, return_exceptions=True)
                raise
        completed = bytes_written == doc_size
        if not completed:
            raise RuntimeError(f"Incomplete download ({bytes_written}/{doc_size})")
        return out_path
    except asyncio.CancelledError:
        if not completed and os.path.exists(out_path):
            try:
                os.remove(out_path)
            except OSError:
                pass
        raise
    except Exception as e:
        if not completed and os.path.exists(out_path):
            try:
                os.remove(out_path)
            except OSError:
                pass
        logger.warning(f"Fast download fallback ({type(e).__name__}: {e})")
        if hasattr(message, "download_media"):
            return await message.download_media(file=dest)
        return await client.download_media(message, file=dest)


async def clear_recent_stickers(client) -> bool:
    """پاک کردن کل لیست استیکرهای اخیر"""
    try:
        await client(ClearRecentStickersRequest())
        return True
    except RPCError as e:
        logger.warning(f"ClearRecentStickers failed: {e}")
        return False
