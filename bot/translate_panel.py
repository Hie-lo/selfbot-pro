"""
پنل ترجمه هوشمند دکمه‌ای — با همان سازوکار inline ربات کنترلی (`.راهنما`).

جریان:
  1) سلف‌بات دستور `.ترجمه` / `.tr` را می‌بیند، متن را در کش کوتاه‌مدت ذخیره
     می‌کند و با `client.inline_query(@bot, "tr <token>")` پنل زبان‌ها را
     در همان چت می‌فرستد.
  2) کلیک کاربر روی دکمه‌ی زبان → `cb_translate_pick` در ربات کنترلی →
     فراخوانی غیرمسدودکننده‌ی سرویس AI موجود (`core.ai_providers.chat`) →
     ویرایش پیام با نقل‌قول (`<blockquote>`) از متن اصلی و متن ترجمه‌شده.
"""

import asyncio
from collections import OrderedDict
import html
import logging
import secrets
import time

from telegram import (
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputTextMessageContent,
    LinkPreviewOptions,
    Update,
)
from telegram.error import BadRequest, NetworkError, TimedOut
from telegram.ext import ContextTypes

from bot.help_panel import _allowed_inline
from bot.ui_theme import styled_button
from core import ai_context, ai_providers, entitlements, runtime
from core.error_messages import humanize_error
from core.translator import (
    TranslationError,
    translate_text,
    truncate_before_html_escape,
)
from database import db


async def _is_translate_allowed(owner_tg_id: int, entry: dict | None = None) -> bool:
    uid = (entry or {}).get("user_db_id") or runtime.selfbot_accounts.get(owner_tg_id)
    if uid is None:
        try:
            u = await db.get_user(owner_tg_id)
            uid = u["id"] if u else None
        except Exception:
            uid = None
    if uid is None:
        return False
    try:
        return await entitlements.is_feature_allowed(int(uid), "translate")
    except Exception:
        return False

logger = logging.getLogger("bot.translate")

_NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
CLOSE_KEY = "x"
CACHE_MAX_SIZE = 200
CACHE_TTL_SECONDS = 3600.0
AI_TRANSLATE_TIMEOUT = 35.0
MAX_SNIPPET_CHARS = 300
MAX_MESSAGE_CHARS = 3900

DEFAULT_LANG_CODES = ("fa", "en")
LANG_CATALOG: dict[str, tuple[str, str]] = {
    "fa": ("فارسی 🇮🇷", "Persian (Farsi)"),
    "en": ("🇬🇧 English", "English"),
    "ar": ("العربية 🇸🇦", "Arabic"),
    "tr": ("🇹🇷 Türkçe", "Turkish"),
    "de": ("🇩🇪 Deutsch", "German"),
    "fr": ("🇫🇷 Français", "French"),
    "es": ("🇪🇸 Español", "Spanish"),
    "ru": ("🇷🇺 Русский", "Russian"),
}

_CACHE: OrderedDict[str, dict] = OrderedDict()
_INFLIGHT: set[str] = set()


def normalize_lang_codes(raw) -> list[str]:
    """فهرست کد زبان‌های معتبر را برمی‌گرداند (پیش‌فرض: فارسی و انگلیسی)."""
    out: list[str] = []
    if isinstance(raw, (list, tuple)):
        for item in raw:
            code = str(item or "").strip().lower()
            if code in LANG_CATALOG and code not in out:
                out.append(code)
    return out or list(DEFAULT_LANG_CODES)


def _prune_cache(now: float | None = None) -> None:
    now = time.monotonic() if now is None else now
    expired = [k for k, v in _CACHE.items() if now - v.get("ts", 0.0) > CACHE_TTL_SECONDS]
    for k in expired:
        _CACHE.pop(k, None)
    while len(_CACHE) > CACHE_MAX_SIZE:
        _CACHE.popitem(last=False)


def cache_translation(
    owner_tg_id: int,
    user_db_id: int | None,
    text: str,
    langs: list[str] | None = None,
    *,
    reply_peer=None,
    reply_msg_id: int | None = None,
) -> str:
    """متن و تنظیمات ترجمه را با توکن کوتاه در کش LRU/TTL نگه می‌دارد."""
    now = time.monotonic()
    _prune_cache(now)
    token = secrets.token_hex(4)
    while token in _CACHE:
        token = secrets.token_hex(4)
    _CACHE[token] = {
        "owner": int(owner_tg_id),
        "user_db_id": user_db_id,
        "text": text,
        "langs": normalize_lang_codes(langs),
        "reply_peer": reply_peer,
        "reply_msg_id": int(reply_msg_id) if reply_msg_id is not None else None,
        "ts": now,
    }
    return token


def get_cached_translation(token: str) -> dict | None:
    now = time.monotonic()
    _prune_cache(now)
    entry = _CACHE.get(token)
    if entry is not None:
        _CACHE.move_to_end(token)
    return entry


def _snippet(text: str, limit: int = MAX_SNIPPET_CHARS) -> str:
    clean = " ".join((text or "").split())
    if len(clean) <= limit:
        return clean
    return clean[: max(1, limit - 1)].rstrip() + "…"


def translate_markup(
    token: str,
    owner: int,
    lang_codes: list[str] | None = None,
    *,
    active_lang: str | None = None,
) -> InlineKeyboardMarkup:
    """ساخت دکمه‌های زبان مقصد + دکمه بستن زیر سقف ۶۴ بایت callback_data."""
    codes = normalize_lang_codes(lang_codes)
    rows: list[list] = []
    row = []
    for code in codes:
        label, _ = LANG_CATALOG[code]
        is_active = code == active_lang
        btn_text = f"✅ {label}" if is_active else label
        row.append(styled_button(
            btn_text,
            callback_data=f"tr:{code}:{token}:{owner}",
            style=None,
        ))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([styled_button("✖️ بستن", callback_data=f"tr:{CLOSE_KEY}:{token}:{owner}", style="danger")])
    return InlineKeyboardMarkup(rows)


def format_translation_output(original_text: str, translated_text: str) -> str:
    """خروجی نهایی با نقل‌قول تلگرامی از متن مبدأ و کوتاه‌سازی ایمن پیش از html.escape."""
    orig_snip = _snippet(original_text)
    escaped_orig = html.escape(orig_snip)
    header = f"<blockquote>{escaped_orig}</blockquote>\n"
    max_body = max(200, MAX_MESSAGE_CHARS - len(header))
    body_raw = ai_context.normalize_ai_html_tags(translated_text)
    escaped_body = truncate_before_html_escape(body_raw, max_body)
    return header + escaped_body


async def _load_user_ai_config(user_db_id: int | None, owner_tg_id: int) -> dict | None:
    uid = user_db_id or runtime.selfbot_accounts.get(owner_tg_id)
    if not uid:
        return None
    try:
        rows = await db.get_features(uid)
        for r in rows:
            if r.get("feature_name") == "ai_reply":
                cfg = r.get("config_json")
                return cfg if isinstance(cfg, dict) else None
    except Exception as e:
        logger.debug(f"Could not read user ai config uid={uid}: {e}")
    return None


async def translate_with_library(
    text: str,
    target_lang_code: str,
    *,
    client=None,
    input_peer=None,
    msg_id: int | None = None,
) -> tuple[str | None, str]:
    """ترجمه رایگان ۳لایه غیرهوش مصنوعی (Telethon ← Google POST ← Lingva/MyMemory)."""
    try:
        res = await translate_text(
            text,
            target_lang=target_lang_code,
            client=client,
            input_peer=input_peer,
            msg_id=msg_id,
        )
    except TranslationError as exc:
        return None, exc.user_message
    except Exception as e:
        logger.warning(f"Translation service error: {type(e).__name__}: {e}")
        return None, "❌ سرویس ترجمه موقتاً در دسترس نیست. لطفاً چند لحظه بعد دوباره امتحان کنید."

    if not res or not str(res.text or "").strip():
        return None, "سرویس ترجمه پاسخی برنگرداند؛ دوباره امتحان کن."
    return str(res.text).strip(), ""


async def translate_with_ai(
    user_db_id: int | None,
    owner_tg_id: int,
    text: str,
    target_lang_name: str,
) -> tuple[str | None, str]:
    """ترجمه با سرویس‌های AI موجود به‌صورت کاملاً غیرمسدودکننده."""
    ai_cfg = await _load_user_ai_config(user_db_id, owner_tg_id)
    providers = ai_providers.load_providers(ai_cfg)
    if not providers:
        return None, "هیچ سرویس AI تنظیم نشده است."

    prompt_messages = [
        {
            "role": "system",
            "content": (
                f"Translate the following text to {target_lang_name}. "
                "Maintain a natural, human-like tone. "
                "Only return the translated text without any extra conversation."
            ),
        },
        {"role": "user", "content": text},
    ]

    try:
        reply, _provider = await asyncio.wait_for(
            ai_providers.chat(
                prompt_messages,
                providers=providers,
                config=ai_cfg,
                max_tokens=1200,
                temperature=0.4,
                attempts=1,
            ),
            timeout=AI_TRANSLATE_TIMEOUT,
        )
    except asyncio.TimeoutError:
        logger.warning(f"Translation AI request timed out after {AI_TRANSLATE_TIMEOUT}s")
        return None, "مهلت پاسخ سرویس AI تمام شد؛ دوباره امتحان کن."
    except Exception as e:
        logger.warning(f"Translation AI error: {type(e).__name__}: {e}")
        return None, f"خطا در سرویس ترجمه؛ {humanize_error(e, action='ارتباط با سرویس AI')}"

    if not reply or not reply.strip():
        return None, "سرویس AI پاسخی نداد؛ چند لحظه بعد دوباره امتحان کن."
    return reply.strip(), ""


async def _edit(query, text: str, markup: InlineKeyboardMarkup | None) -> None:
    try:
        await query.edit_message_text(
            text,
            parse_mode="HTML",
            reply_markup=markup,
            link_preview_options=_NO_PREVIEW,
        )
    except BadRequest as e:
        low = str(e).lower()
        if "not modified" not in low:
            logger.warning(f"translate edit failed: {e}")
    except (TimedOut, NetworkError) as e:
        logger.warning(f"translate edit network error: {type(e).__name__}: {e}")
    except Exception as e:
        logger.warning(f"translate edit unexpected error: {type(e).__name__}: {e}")


async def cb_translate_pick(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """مدیریت کلیک دکمه‌های زبان ترجمه روی پیام inline."""
    query = update.callback_query
    if not query:
        return

    try:
        _, lang_code, token, owner_s = (query.data or "").split(":", 3)
        owner = int(owner_s)
    except (ValueError, AttributeError):
        await query.answer()
        return

    if owner and query.from_user and query.from_user.id != owner:
        await query.answer(
            "🔒 این پنل ترجمه متعلق به کاربر دیگری است.\n"
            "برای خودت بفرست: .ترجمه",
            show_alert=True,
        )
        return

    if lang_code == CLOSE_KEY:
        _CACHE.pop(token, None)
        await query.answer()
        await _edit(query, "🌐 پنل ترجمه بسته شد.", None)
        return

    entry = get_cached_translation(token)
    if not entry:
        await query.answer("⏳ متن این ترجمه منقضی شده — دوباره .ترجمه بفرست.", show_alert=True)
        return

    target_owner = owner or (query.from_user.id if query.from_user else 0)
    if not await _is_translate_allowed(target_owner, entry):
        await query.answer("⛔ این بخش در دسترس نیست.", show_alert=True)
        return

    lang_info = LANG_CATALOG.get(lang_code)
    if not lang_info:
        await query.answer("زبان انتخاب‌شده معتبر نیست.", show_alert=True)
        return

    if token in _INFLIGHT:
        await query.answer("⏳ ترجمه در حال انجام است، چند لحظه صبر کن...")
        return

    label, lang_name = lang_info
    _INFLIGHT.add(token)
    try:
        try:
            await query.answer(f"⏳ در حال ترجمه به {label}...")
        except Exception:
            pass

        engine = await db.get_translation_engine()
        if engine == "library":
            uid = entry.get("user_db_id") or runtime.selfbot_accounts.get(target_owner)
            sb_client = None
            reply_peer = entry.get("reply_peer")
            reply_msg_id = entry.get("reply_msg_id")
            if uid and reply_peer is not None and reply_msg_id is not None:
                try:
                    from core.client_manager import get_client
                    sb_client = await get_client(int(uid))
                except Exception:
                    sb_client = None
            translated, err_msg = await translate_with_library(
                entry["text"],
                lang_code,
                client=sb_client,
                input_peer=reply_peer,
                msg_id=reply_msg_id,
            )
        else:
            translated, err_msg = await translate_with_ai(
                entry.get("user_db_id"),
                owner,
                entry["text"],
                lang_name,
            )
        if not translated:
            snippet = html.escape(_snippet(entry["text"]))
            err_clean = str(err_msg or "").lstrip()
            err_line = html.escape(err_clean) if err_clean.startswith("❌") else f"❌ {html.escape(err_clean)}"
            err_html = f"<blockquote>{snippet}</blockquote>\n{err_line}"
            await _edit(query, err_html, translate_markup(token, owner, entry.get("langs")))
            return

        formatted = format_translation_output(entry["text"], translated)
        await _edit(
            query,
            formatted,
            translate_markup(token, owner, entry.get("langs"), active_lang=lang_code),
        )
    finally:
        _INFLIGHT.discard(token)


async def inline_translate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """پاسخ به inline query سلف‌بات برای ارسال پنل دکمه‌ای ترجمه."""
    iq = update.inline_query
    if not iq:
        return

    if not await _allowed_inline(iq.from_user.id):
        await iq.answer([], cache_time=60, is_personal=True)
        return

    parts = (iq.query or "").split(maxsplit=1)
    token = parts[1].strip() if len(parts) > 1 else ""
    entry = get_cached_translation(token) if token else None
    if not entry or entry.get("owner") != iq.from_user.id:
        await iq.answer([], cache_time=0, is_personal=True)
        return
    if not await _is_translate_allowed(iq.from_user.id, entry):
        await iq.answer([], cache_time=0, is_personal=True)
        return

    owner = iq.from_user.id
    snippet = _snippet(entry["text"])
    content_html = f"🌐 <b>انتخاب زبان ترجمه</b>\n\n<blockquote>{html.escape(snippet)}</blockquote>"
    result = InlineQueryResultArticle(
        id=f"tr-{token}",
        title="🌐 ترجمه هوشمند",
        description="انتخاب زبان مقصد برای ترجمه با AI",
        input_message_content=InputTextMessageContent(
            content_html,
            parse_mode="HTML",
            link_preview_options=_NO_PREVIEW,
        ),
        reply_markup=translate_markup(token, owner, entry.get("langs")),
    )
    await iq.answer([result], cache_time=0, is_personal=True)
