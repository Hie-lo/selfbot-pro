"""
پلاگین پرامپت مستقیم هوش مصنوعی (.ai / .پرامپت)
دسترسی هر کاربر از پنل ادمین (has_ai_prompt_access) کنترل می‌شود.
"""

import asyncio
import base64
import html
from io import BytesIO
import os
import re
import tempfile

from PIL import Image, ImageOps
from telethon import events
from telethon.tl import types

from core import ai_context, ai_media, ai_providers, entitlements, loyalty
from core.ai_providers import MediaNotSupportedByAIError
from database import db
from plugins.base import BasePlugin

MAX_REPLY_TEXT_CHARS = 3000
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_AUDIO_BYTES = 5 * 1024 * 1024
MAX_VIDEO_BYTES = 10 * 1024 * 1024
MAX_IMAGE_SIDE = 1024
AI_PROMPT_TIMEOUT = 45.0
TG_MSG_LIMIT = 4000

_CONTEXT_RESET_COMMANDS = frozenset({"جدید", "ریست", "پاک", "new", "reset", "clear"})

# قفل هم‌زمانی به ازای هر کاربر (جلوگیری از اسپم توکن و فشار CPU تک‌هسته)
_INFLIGHT: set[int] = set()

_AI_REPLY_SUBCOMMANDS = {
    "روشن", "on", "خاموش", "off", "بس", "ساکت", "وضعیت", "status",
    "شخص", "جایگاه", "رابطه", "خودکار", "auto", "دستی", "manual",
    "مود", "mode", "سطح", "level", "ایموجی", "اموجی", "emoji",
    "نام", "اسم", "name", "چرا", "why", "سکوت", "ساعات", "quiet",
    "سقف", "limit", "limits", "مکث", "فاصله", "idle",
    "منطقه", "تایم‌زون", "timezone", "همه", "همه‌ی", "allprivate",
    "سرچ", "search", "حافظه", "memory", "سبک‌سازی", "سبک", "compact",
    "فراموش", "فراموشی", "forget", "کلید", "provider", "سرویس",
}

_SUPPORTED_MEDIA_COST_TYPES: dict[str, str] = {
    "عکس": "image",
    "ویس": "voice",
}

_SYSTEM_PROMPT = ai_media.CONVERSATIONAL_SYSTEM_PROMPT

_PROMPT_RE = re.compile(r"^\.(?:ai|پرامپت)(?:\s+([\s\S]+))?$", re.IGNORECASE)
HIDDEN_SEGMENT_RE = re.compile(r"\[\[([\s\S]*?)\]\]")
MAX_VISIBLE_PROMPT_CHARS = 500


def parse_hidden_prompt(raw_prompt: str) -> tuple[str, str]:
    """
    جداسازی بخش‌های مخفی [[...]] از پرامپت کاربر:
      • ai_prompt: فقط علامت‌های [[ و ]] حذف می‌شوند.
      • visible_prompt: کل [[...]] حذف و فاصله‌های اضافه یکدست می‌شوند.
    """
    text = raw_prompt or ""
    ai_prompt = HIDDEN_SEGMENT_RE.sub(lambda m: m.group(1), text).strip()
    visible_raw = HIDDEN_SEGMENT_RE.sub("", text)
    visible_prompt = " ".join(visible_raw.split())
    return ai_prompt, visible_prompt


def _classify_reply_media(reply) -> tuple[str | None, int]:
    """تشخیص نوع مدیا و سقف مجاز حجم بر حسب بایت پیش از دانلود."""
    media = getattr(reply, "media", None)
    if media is None or isinstance(
        media,
        (
            types.MessageMediaWebPage,
            types.MessageMediaEmpty,
            types.MessageMediaGame,
            types.MessageMediaInvoice,
            types.MessageMediaUnsupported,
        ),
    ):
        return None, 0

    if isinstance(media, types.MessageMediaPhoto):
        return "عکس", MAX_IMAGE_BYTES

    doc = getattr(media, "document", None)
    if isinstance(doc, types.Document):
        mime = (getattr(doc, "mime_type", "") or "").lower()
        attrs = getattr(doc, "attributes", None) or []
        if any(isinstance(a, types.DocumentAttributeSticker) for a in attrs):
            return "استیکر", MAX_IMAGE_BYTES
        if any(isinstance(a, (types.DocumentAttributeAnimated,)) for a in attrs):
            return "ویدیو", MAX_VIDEO_BYTES
        if any(isinstance(a, types.DocumentAttributeVideo) for a in attrs) or mime.startswith("video/"):
            return "ویدیو", MAX_VIDEO_BYTES
        if any(isinstance(a, types.DocumentAttributeAudio) for a in attrs) or mime.startswith("audio/"):
            return "ویس", MAX_AUDIO_BYTES
        if mime.startswith("image/"):
            return "عکس", MAX_IMAGE_BYTES
        return "فایل", MAX_AUDIO_BYTES

    return None, 0


def _encode_image_b64_sync(path: str) -> str:
    """تغییر اندازه تا ۱۰۲۴px و فشرده‌سازی JPEG با کیفیت ۷۵ برای حداقل مصرف توکن و رم."""
    with Image.open(path) as img:
        img = ImageOps.exif_transpose(img)
        if img.mode != "RGB":
            img = img.convert("RGB")
        img.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE), Image.Resampling.LANCZOS)
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=75, optimize=True)
        return base64.b64encode(buf.getvalue()).decode("ascii")


def _read_file_b64_sync(path: str) -> str:
    with open(path, "rb") as f:
        return base64.b64encode(f.read()).decode("ascii")


def _safe_html_cut(text: str, limit: int) -> int:
    if len(text) <= limit:
        return len(text)
    cut = text.rfind("\n", 0, limit)
    if cut < limit // 2:
        cut = text.rfind(" ", 0, limit)
    if cut < limit // 2:
        cut = limit
    # جلوگیری از بریدن وسط entity مثل &amp; / &lt;
    amp = text.rfind("&", max(0, cut - 8), cut)
    if amp != -1 and ";" not in text[amp:cut]:
        cut = amp if amp > 0 else cut
    return cut


def _split_chunks(text: str, limit: int = TG_MSG_LIMIT) -> list[str]:
    clean = (text or "").strip()
    if len(clean) <= limit:
        return [clean]
    chunks: list[str] = []
    while clean:
        if len(clean) <= limit:
            chunks.append(clean)
            break
        cut = _safe_html_cut(clean, limit)
        chunks.append(clean[:cut].rstrip())
        clean = clean[cut:].lstrip()
    return [c for c in chunks if c]


def format_prompt_chunks(visible_prompt: str, answer: str, limit: int = TG_MSG_LIMIT) -> list[str]:
    """فرمت نهایی HTML با نقل‌قول ایمنِ پرامپت قابل‌نمایش فقط در تکه‌ی اول."""
    escaped_answer = html.escape(ai_context.normalize_ai_html_tags(answer))
    if not visible_prompt:
        return _split_chunks(escaped_answer, limit=limit)
    snip = (
        visible_prompt
        if len(visible_prompt) <= MAX_VISIBLE_PROMPT_CHARS
        else visible_prompt[: MAX_VISIBLE_PROMPT_CHARS - 1].rstrip() + "…"
    )
    header = f"<blockquote>{html.escape(snip)}:</blockquote>\n"
    first_budget = max(200, limit - len(header))
    if len(escaped_answer) <= first_budget:
        return [header + escaped_answer]
    cut = _safe_html_cut(escaped_answer, first_budget)
    first_part = escaped_answer[:cut].rstrip()
    rest = escaped_answer[cut:].lstrip()
    out = [header + first_part]
    if rest:
        out.extend(_split_chunks(rest, limit=limit))
    return out


class AIPromptPlugin(BasePlugin):
    name = "ai_prompt"
    description = "پرامپت مستقیم هوش مصنوعی"
    always_on = True

    async def _refund_charged(self, charged_cost: int) -> None:
        if charged_cost <= 0:
            return
        try:
            await asyncio.shield(loyalty.refund_prompt_tokens(self.user_id, charged_cost))
        except Exception as ref_err:
            self.logger.error(f"Token refund failed user={self.user_id} cost={charged_cost}: {ref_err}")

    async def _load_ai_cfg(self) -> dict | None:
        try:
            rows = await db.get_features(self.user_id)
            for row in rows:
                if row.get("feature_name") == "ai_reply":
                    cfg = row.get("config_json")
                    return cfg if isinstance(cfg, dict) else None
        except Exception:
            pass
        return None

    async def _safe_edit(self, event, text: str, *, parse_mode: str | None = None) -> None:
        try:
            if parse_mode:
                await event.edit(text, parse_mode=parse_mode)
            else:
                await event.edit(text)
        except Exception:
            try:
                kw = {"reply_to": getattr(event, "reply_to_msg_id", None)}
                if parse_mode:
                    kw["parse_mode"] = parse_mode
                await self.client.send_message(event.chat_id, text, **kw)
            except Exception as e:
                self.logger.debug(f"ai_prompt notify failed: {e}")

    async def _build_user_content(
        self,
        prompt_text: str,
        reply,
        media_kind: str | None,
        size_limit: int,
    ) -> str | list[dict]:
        """ساخت محتوای پیام با رعایت سقف متن، پیش‌چک حجم، و جداسازی تزریق پرامپت."""
        parts: list[str] = []
        if prompt_text:
            parts.append(prompt_text)

        reply_text = ""
        if reply is not None:
            raw = (getattr(reply, "raw_text", None) or getattr(reply, "message", None) or "").strip()
            raw_clean = ai_media.strip_image_tags(raw)
            if raw_clean:
                reply_text = raw_clean[:MAX_REPLY_TEXT_CHARS]
                parts.append(
                    f"[متن پیام ریپلای‌شده]:\n<replied_message>\n{reply_text}\n</replied_message>"
                )

        combined_text = "\n\n".join(parts) if parts else "Analyze or summarize the attached content."

        if not media_kind or reply is None:
            return combined_text

        # فایل‌های ویدیو/استیکر/سایر اسناد از ابتدا رد می‌شوند تا دانلود و مصرف رم رخ ندهد
        if media_kind not in ("عکس", "ویس"):
            raise MediaNotSupportedByAIError(media_kind)

        file_obj = getattr(reply, "file", None)
        reported_size = int(getattr(file_obj, "size", 0) or 0)
        if reported_size > size_limit:
            raise ValueError("SIZE_EXCEEDED")

        ext = getattr(file_obj, "ext", None) or (".jpg" if media_kind == "عکس" else ".ogg")
        if not str(ext).startswith("."):
            ext = f".{ext}"

        fd, tmp_path = tempfile.mkstemp(prefix="aiprompt_", suffix=ext)
        os.close(fd)
        target_path = tmp_path
        try:
            downloaded = await self.client.download_media(reply, file=tmp_path)
            target_path = downloaded if isinstance(downloaded, str) and os.path.exists(downloaded) else tmp_path
            if not os.path.exists(target_path):
                raise RuntimeError("DOWNLOAD_FAILED")
            actual_size = os.path.getsize(target_path)
            if actual_size <= 0:
                raise RuntimeError("DOWNLOAD_FAILED")
            if actual_size > size_limit:
                raise ValueError("SIZE_EXCEEDED")

            if media_kind == "عکس":
                b64 = await asyncio.to_thread(_encode_image_b64_sync, target_path)
                return [
                    {"type": "text", "text": combined_text},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}", "detail": "low"}},
                ]

            b64 = await asyncio.to_thread(_read_file_b64_sync, target_path)
            fmt = ext.lstrip(".").lower() or "ogg"
            return [
                {"type": "text", "text": combined_text},
                {"type": "input_audio", "input_audio": {"data": b64, "format": fmt}},
            ]
        finally:
            for candidate in {tmp_path, target_path}:
                if candidate and os.path.exists(candidate):
                    try:
                        os.remove(candidate)
                    except OSError:
                        pass

    async def start(self):

        async def prompt_cmd(event):
            if not event.out:
                return

            raw = (event.raw_text or "").strip()
            match = _PROMPT_RE.match(raw)
            if not match:
                return

            arg_raw = (match.group(1) or "").strip()
            ai_prompt_text, visible_prompt_text = parse_hidden_prompt(arg_raw)
            is_ai_prefix = raw[:3].lower() == ".ai"
            first_word = ai_prompt_text.split(maxsplit=1)[0].lower() if ai_prompt_text else ""

            # دستورات پیکربندی پاسخ خودکار (.ai روشن / .ai وضعیت ...) باید به ai_reply بروند
            if is_ai_prefix and first_word in _AI_REPLY_SUBCOMMANDS:
                return

            # (a) بررسی دسترسی پرامپت — نمایش کارت قفل در صورت عدم دسترسی
            if not await self._require_entitlement(event, "ai_prompt"):
                return

            if is_ai_prefix and not ai_prompt_text and not getattr(event, "is_reply", False):
                try:
                    if (
                        await entitlements.is_feature_allowed(self.user_id, "ai_reply")
                        and await db.is_feature_enabled(self.user_id, "ai_reply")
                    ):
                        return
                except Exception:
                    pass

            # (a.5) پاک‌سازی دستی حافظه گفتگو با هزینه و سهمیه صفر (فقط بدون ریپلای)
            if not getattr(event, "is_reply", False) and ai_prompt_text.strip().lower() in _CONTEXT_RESET_COMMANDS:
                ai_context.clear_context(self.user_id, int(event.chat_id))
                await self._safe_edit(event, "🧹 حافظه گفتگوی این چت پاک شد.")
                return

            # (b) اعتبارسنجی ورودی، نوع/حجم مدیا، هم‌زمانی و سرویس AI پیش از کسر توکن
            reply = None
            if getattr(event, "is_reply", False):
                try:
                    reply = await event.get_reply_message()
                except Exception:
                    reply = None

            media_kind, size_limit = _classify_reply_media(reply) if reply is not None else (None, 0)
            reply_text = (
                (getattr(reply, "raw_text", None) or getattr(reply, "message", None) or "").strip()
                if reply is not None else ""
            )

            if not ai_prompt_text and not reply_text and not media_kind:
                await self._safe_edit(
                    event,
                    "💡 نمونه استفاده: `.ai سلام، خلاصه کن` یا ریپلای روی پیام با `.پرامپت`",
                )
                return

            if self.user_id in _INFLIGHT:
                await self._safe_edit(event, "⏳ یک درخواست AI دیگر در حال پردازش است؛ لحظه‌ای صبر کن.")
                return

            if media_kind is not None:
                if media_kind not in _SUPPORTED_MEDIA_COST_TYPES:
                    await self._safe_edit(
                        event,
                        f"❌ مدل هوش مصنوعی فعلی از پردازش {media_kind} پشتیبانی نمی‌کند.",
                    )
                    return
                if reply is not None:
                    reported = int(getattr(getattr(reply, "file", None), "size", 0) or 0)
                    if reported > size_limit:
                        await self._safe_edit(event, "❌ حجم فایل بیش از حد مجاز برای پردازش است.")
                        return

            ai_cfg = await self._load_ai_cfg()
            providers = ai_providers.load_providers(ai_cfg)
            if not providers:
                await self._safe_edit(event, "❌ هیچ سرویس هوش مصنوعی تنظیم نشده است.")
                return

            # (c) دسته‌بندی دقیق هزینه‌ی مدیا
            cost_media_type = _SUPPORTED_MEDIA_COST_TYPES.get(media_kind, "text")
            cost = await loyalty.get_prompt_token_cost(cost_media_type)

            # (d) معافیت ادمین و کسر اتمیک توکن پیش از دانلود مدیا
            detail = await entitlements.get_feature_resolution_detail(self.user_id, "ai_prompt")
            is_admin = detail.get("source") == "admin"
            ok, remaining = await loyalty.consume_prompt_tokens(
                self.user_id, cost, is_admin=is_admin
            )
            charged_cost = 0 if (is_admin or cost == 0 or not ok) else cost
            if not ok:
                media_label = media_kind or "متن"
                await self._safe_edit(
                    event,
                    f"❌ توکن کافی برای این درخواست ندارید.\n"
                    f"🪙 هزینه ({media_label}): {cost} توکن | موجودی شما: {remaining} توکن",
                )
                return

            # (e) دانلود مدیا + فراخوانی AI + بازپرداخت امن در صورت خطا یا لغو
            _INFLIGHT.add(self.user_id)
            ai_succeeded = False
            try:
                try:
                    await self._safe_edit(event, "⏳ در حال پردازش...")

                    content = await self._build_user_content(ai_prompt_text, reply, media_kind, size_limit)
                    history = ai_context.get_history(self.user_id, int(event.chat_id))
                    messages = [
                        {"role": "system", "content": _SYSTEM_PROMPT},
                        {"role": "user", "content": content},
                    ]

                    answer, _ = await asyncio.wait_for(
                        ai_providers.chat(
                            messages,
                            providers=providers,
                            config=ai_cfg,
                            max_tokens=1000,
                            attempts=1,
                            system_prompt=_SYSTEM_PROMPT,
                            history=history,
                        ),
                        timeout=AI_PROMPT_TIMEOUT,
                    )

                    if not answer or not answer.strip():
                        await self._refund_charged(charged_cost)
                        charged_cost = 0
                        await self._safe_edit(event, "❌ پاسخی از سرویس هوش مصنوعی دریافت نشد.")
                        return

                    clean_answer, image_query = ai_media.extract_image_query(answer)
                    if not clean_answer:
                        await self._refund_charged(charged_cost)
                        charged_cost = 0
                        await self._safe_edit(event, "❌ پاسخی از سرویس هوش مصنوعی دریافت نشد.")
                        return

                    if image_query and ai_media.has_media_generation_intent(ai_prompt_text):
                        image_query = None
                        if clean_answer == ai_media.EMPTY_IMAGE_FALLBACK:
                            clean_answer = (
                                "❌ من فقط دستیار متنی هستم و امکان ساخت یا طراحی تصویر، ویدیو یا فایل را ندارم."
                            )

                    ai_succeeded = True
                    stored_quote = (
                        (getattr(reply, "raw_text", None) or getattr(reply, "message", None) or "")
                        if reply is not None else None
                    )
                    stored_user = ai_context.format_stored_user_turn(
                        ai_prompt_text,
                        quoted_text=stored_quote,
                        has_reply=(reply is not None),
                    )
                    ai_context.append_turn(self.user_id, int(event.chat_id), stored_user, clean_answer)

                    chunks = format_prompt_chunks(visible_prompt_text, clean_answer)
                    answer_msg_id = getattr(event, "id", None)
                    try:
                        await self._safe_edit(event, chunks[0], parse_mode="html")
                        for extra_chunk in chunks[1:]:
                            sent_extra = await self.client.send_message(
                                event.chat_id, extra_chunk, parse_mode="html"
                            )
                            extra_id = getattr(sent_extra, "id", None)
                            if extra_id is not None:
                                answer_msg_id = extra_id
                    except Exception as send_err:
                        self.logger.warning(f"ai_prompt deliver failed after AI success: {send_err}")

                    if image_query:
                        preview = await ai_media.fetch_wikipedia_preview(image_query)
                        if preview is None:
                            self.logger.warning(f"ai_prompt preview unavailable query={image_query!r}")
                        else:
                            img_bytes, filename, caption_title = preview
                            bio = BytesIO(img_bytes)
                            bio.name = filename
                            try:
                                cap = f"🖼 {caption_title}"[:200]
                                await self.client.send_file(
                                    event.chat_id,
                                    bio,
                                    reply_to=answer_msg_id,
                                    force_document=False,
                                    parse_mode=None,
                                    caption=cap,
                                )
                            except Exception as img_err:
                                self.logger.debug(
                                    f"ai_prompt preview send skipped: {type(img_err).__name__}: {img_err}"
                                )
                            finally:
                                bio.close()

                except asyncio.CancelledError:
                    if not ai_succeeded and charged_cost > 0:
                        await self._refund_charged(charged_cost)
                        charged_cost = 0
                    raise
                except ValueError as ve:
                    if not ai_succeeded and charged_cost > 0:
                        await self._refund_charged(charged_cost)
                        charged_cost = 0
                    if str(ve) == "SIZE_EXCEEDED":
                        await self._safe_edit(event, "❌ حجم فایل بیش از حد مجاز برای پردازش است.")
                    else:
                        await self._safe_edit(event, "❌ خطا در پردازش ورودی.")
                except MediaNotSupportedByAIError as me:
                    if not ai_succeeded and charged_cost > 0:
                        await self._refund_charged(charged_cost)
                        charged_cost = 0
                    await self._safe_edit(
                        event,
                        f"❌ مدل هوش مصنوعی فعلی از پردازش {me.media_type} پشتیبانی نمی‌کند.",
                    )
                except asyncio.TimeoutError:
                    if not ai_succeeded and charged_cost > 0:
                        await self._refund_charged(charged_cost)
                        charged_cost = 0
                    await self._safe_edit(event, "❌ زمان پاسخ‌گویی هوش مصنوعی به پایان رسید.")
                except Exception as e:
                    if not ai_succeeded and charged_cost > 0:
                        await self._refund_charged(charged_cost)
                        charged_cost = 0
                    self.logger.warning(f"ai_prompt error: {type(e).__name__}: {e}")
                    await self._safe_edit(event, "❌ خطا در پردازش درخواست هوش مصنوعی.")
            finally:
                _INFLIGHT.discard(self.user_id)

        self._add_handler(prompt_cmd, events.NewMessage(pattern=_PROMPT_RE, outgoing=True))
        self.logger.info("loaded")
