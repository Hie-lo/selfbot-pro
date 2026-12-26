"""
سرویس ترجمه غیرهوش مصنوعی (Phase 29) با ۳ لایه فالبک و کش حافظه‌ای TTL:
  • لایه ۱ (فقط روی ریپلای در سلف‌بات): Telethon `functions.messages.TranslateTextRequest`
  • لایه ۲ (HTTP اصلی): Google `translate_a/single` با `POST` برای جلوگیری از 414 روی متن فارسی
  • لایه ۳ (ضدبن IP): Lingva (چند نمونه عمومی) ← MyMemory با قطعه‌بندی بایتی UTF-8 (<= 450 بایت)
  • بدون مصرف توکن یا سهمیه AI و بدون هیچ وابستگی جدید (صرفاً `httpx` و `telethon` موجود).
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import html
import logging
import re
import time
import unicodedata
import urllib.parse

import httpx

logger = logging.getLogger("core.translator")

MAX_INPUT_CHARS = 4000
OVERALL_DEADLINE_SECONDS = 14.0
CACHE_MAX_ENTRIES = 500
CACHE_TTL_SECONDS = 3600.0

GOOGLE_POST_URL = "https://translate.googleapis.com/translate_a/single"
LINGVA_INSTANCES: tuple[str, ...] = (
    "https://lingva.ml",
    "https://lingva.thedaviddelta.com",
)
MYMEMORY_URL = "https://api.mymemory.translated.net/get"

_PERSIAN_SPECIFIC_RE = re.compile(r"[پچژگ]")
_ARABIC_SCRIPT_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]")
_ARABIC_ONLY_RE = re.compile(r"[كيئةأإى]")
_CYRILLIC_RE = re.compile(r"[\u0400-\u04FF]")
_CJK_RE = re.compile(r"[\u4E00-\u9FFF]")
_HANGUL_RE = re.compile(r"[\uAC00-\uD7AF]")
_KANA_RE = re.compile(r"[\u3040-\u30FF]")

_CANON_ALIAS_RAW: dict[str, str] = {
    # Persian
    "fa": "fa",
    "fas": "fa",
    "per": "fa",
    "farsi": "fa",
    "persian": "fa",
    "فارسی": "fa",
    "فارسي": "fa",
    "پارسی": "fa",
    # English
    "en": "en",
    "eng": "en",
    "english": "en",
    "انگلیسی": "en",
    "انگليسي": "en",
    # Arabic
    "ar": "ar",
    "ara": "ar",
    "arabic": "ar",
    "عربی": "ar",
    "عربي": "ar",
    # Turkish
    "tr": "tr",
    "tur": "tr",
    "turkish": "tr",
    "ترکی": "tr",
    "تركي": "tr",
    "استانبولی": "tr",
    # French
    "fr": "fr",
    "fra": "fr",
    "fre": "fr",
    "french": "fr",
    "فرانسوی": "fr",
    "فرانسه": "fr",
    # German
    "de": "de",
    "deu": "de",
    "ger": "de",
    "german": "de",
    "آلمانی": "de",
    "المانی": "de",
    # Spanish
    "es": "es",
    "spa": "es",
    "spanish": "es",
    "اسپانیایی": "es",
    # Russian
    "ru": "ru",
    "rus": "ru",
    "russian": "ru",
    "روسی": "ru",
    "روسي": "ru",
    # Italian
    "it": "it",
    "ita": "it",
    "italian": "it",
    "ایتالیایی": "it",
    # Chinese
    "zh": "zh-CN",
    "zh-cn": "zh-CN",
    "zh_cn": "zh-CN",
    "zh-hans": "zh-CN",
    "chinese": "zh-CN",
    "چینی": "zh-CN",
    # Japanese
    "ja": "ja",
    "jp": "ja",
    "jpn": "ja",
    "japanese": "ja",
    "ژاپنی": "ja",
    # Korean
    "ko": "ko",
    "kr": "ko",
    "kor": "ko",
    "korean": "ko",
    "کره": "ko",
    "کره‌ای": "ko",
    "کرهای": "ko",
    # Portuguese, Hindi, Urdu, Dutch
    "pt": "pt",
    "portuguese": "pt",
    "پرتغالی": "pt",
    "hi": "hi",
    "hindi": "hi",
    "هندی": "hi",
    "ur": "ur",
    "urdu": "ur",
    "اردو": "ur",
    "nl": "nl",
    "dutch": "nl",
    "هلندی": "nl",
}

_MYMEMORY_ERROR_MARKERS = (
    "MYMEMORY WARNING",
    "INVALID LANGUAGE PAIR",
    "QUERY LENGTH LIMIT",
)


class TranslationError(Exception):
    """خطای امن ترجمه برای نمایش به کاربر بدون افشای جزئیات فنی."""

    def __init__(self, user_message: str = "❌ سرویس ترجمه موقتاً در دسترس نیست. لطفاً چند لحظه بعد دوباره امتحان کنید.") -> None:
        super().__init__(user_message)
        self.user_message = user_message


@dataclass(frozen=True, slots=True)
class TranslationResult:
    text: str
    target_lang: str
    source_lang: str | None = None
    provider: str = "unknown"
    cached: bool = False


@dataclass(frozen=True, slots=True)
class _CacheEntry:
    value: TranslationResult
    expires_at: float


_RESULT_CACHE: OrderedDict[tuple[str, str], _CacheEntry] = OrderedDict()


def clear_translation_cache() -> None:
    """پاک‌سازی کامل کش نتایج ترجمه (برای ایزولیشن تست‌ها)."""
    _RESULT_CACHE.clear()


def translation_cache_size() -> int:
    return len(_RESULT_CACHE)


def _norm_alias_key(raw: str) -> str:
    s = str(raw or "").strip().lower()
    s = s.replace("\u200c", "").replace("ي", "ی").replace("ك", "ک")
    return s


def resolve_language_alias(raw: str) -> str | None:
    """تبدیل نام فارسی/انگلیسی یا کد ISO زبان به کد استاندارد."""
    key = _norm_alias_key(raw)
    if not key:
        return None
    if key in _CANON_ALIAS_RAW:
        return _CANON_ALIAS_RAW[key]
    raw_low = str(raw or "").strip().lower()
    return _CANON_ALIAS_RAW.get(raw_low)


def normalize_lang_for_provider(code: str, provider: str) -> str:
    """نرمال‌سازی کد زبان متناسب با نیاز هر سرویس (مثلاً zh-CN → zh برای تلگرام و Lingva)."""
    c = str(code or "").strip()
    low = c.lower()
    if provider in ("telethon", "lingva"):
        if low in ("zh-cn", "zh_cn", "zh-hans", "zh-sg", "zh-tw", "zh"):
            return "zh"
        return low
    if low in ("zh", "zh-cn", "zh_cn", "zh-hans"):
        return "zh-CN"
    return low


def _is_predominantly_arabic_script(text: str) -> bool:
    ar_fa = len(_ARABIC_SCRIPT_RE.findall(text))
    if ar_fa == 0:
        return False
    total_alpha = sum(1 for ch in text if ch.isalpha())
    return total_alpha > 0 and (ar_fa / total_alpha) >= 0.5


def _has_persian_specific(text: str) -> bool:
    return bool(_PERSIAN_SPECIFIC_RE.search(text))


def _norm_for_flip(text: str) -> str:
    out: list[str] = []
    for ch in str(text or "").lower():
        if ch in ("\u200c", "\u200d", "\u200e", "\u200f", "\ufeff"):
            continue
        cat = unicodedata.category(ch)
        if cat and cat[0] in ("P", "Z", "C", "S"):
            continue
        if ch == "ي":
            ch = "ی"
        elif ch == "ك":
            ch = "ک"
        out.append(ch)
    return "".join(out)


def _infer_mymemory_source_lang(text: str, target_lang: str) -> str:
    """تشخیص زبان مبدأ قطعی برای MyMemory (هرگز auto نمی‌فرستد)."""
    tl = normalize_lang_for_provider(target_lang, "mymemory")
    if _CYRILLIC_RE.search(text):
        return "ru"
    if _KANA_RE.search(text):
        return "ja"
    if _HANGUL_RE.search(text):
        return "ko"
    if _CJK_RE.search(text):
        return "zh-CN"
    if _has_persian_specific(text):
        return "fa"
    if _is_predominantly_arabic_script(text):
        if tl == "fa":
            return "ar"
        if tl == "ar":
            return "fa"
        if _ARABIC_ONLY_RE.search(text):
            return "ar"
        return "fa"
    return "en"


def _fits_chunk(
    s: str,
    *,
    max_chars: int,
    max_utf8_bytes: int | None = None,
    max_url_encoded_len: int | None = None,
) -> bool:
    if len(s) > max_chars:
        return False
    if max_utf8_bytes is not None and len(s.encode("utf-8")) > max_utf8_bytes:
        return False
    if max_url_encoded_len is not None and len(urllib.parse.quote(s, safe="")) > max_url_encoded_len:
        return False
    return True


def _hard_split_pieces(
    s: str,
    *,
    max_chars: int,
    max_utf8_bytes: int | None = None,
    max_url_encoded_len: int | None = None,
) -> list[str]:
    pieces: list[str] = []
    cur: list[str] = []
    for ch in s:
        cand = "".join(cur) + ch
        if cur and not _fits_chunk(
            cand,
            max_chars=max_chars,
            max_utf8_bytes=max_utf8_bytes,
            max_url_encoded_len=max_url_encoded_len,
        ):
            pieces.append("".join(cur))
            cur = [ch]
        else:
            cur.append(ch)
    if cur:
        pieces.append("".join(cur))
    return pieces


def _split_tokens_with_sep(text: str, sep: str) -> list[tuple[str, str]]:
    if not sep:
        return [(text, "")]
    parts = text.split(sep)
    if len(parts) <= 1:
        return [(text, "")]
    return [(p, sep if idx < len(parts) - 1 else "") for idx, p in enumerate(parts)]


def _split_sentences_with_sep(text: str) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    last = 0
    for m in re.finditer(r"(?<=[.!؟?!])\s+", text):
        seg = text[last : m.start()]
        sep = m.group(0)
        tokens.append((seg, sep))
        last = m.end()
    if last < len(text):
        tokens.append((text[last:], ""))
    return tokens or [(text, "")]


def _chunk_text_with_seps(
    text: str,
    *,
    max_chars: int,
    max_utf8_bytes: int | None = None,
    max_url_encoded_len: int | None = None,
) -> list[tuple[str, str]]:
    """
    تقسیم متن بزرگ به قطعات سازگار با محدودیت کاراکتر، بایت UTF-8 و طول URL-encoded،
    به‌صورت سلسله‌مراتبی (`\\n\\n` ← `\\n` ← جمله ← فاصله ← برش سخت) همراه حفظ جداکننده‌ها.
    """
    if _fits_chunk(
        text,
        max_chars=max_chars,
        max_utf8_bytes=max_utf8_bytes,
        max_url_encoded_len=max_url_encoded_len,
    ):
        return [(text, "")]

    def _split_recursive(seg: str, level: int) -> list[tuple[str, str]]:
        if not seg:
            return []
        if _fits_chunk(
            seg,
            max_chars=max_chars,
            max_utf8_bytes=max_utf8_bytes,
            max_url_encoded_len=max_url_encoded_len,
        ):
            return [(seg, "")]

        if level == 0:
            subs = _split_tokens_with_sep(seg, "\n\n")
        elif level == 1:
            subs = _split_tokens_with_sep(seg, "\n")
        elif level == 2:
            subs = _split_sentences_with_sep(seg)
        elif level == 3:
            subs = _split_tokens_with_sep(seg, " ")
        else:
            hard = _hard_split_pieces(
                seg,
                max_chars=max_chars,
                max_utf8_bytes=max_utf8_bytes,
                max_url_encoded_len=max_url_encoded_len,
            )
            return [(p, "") for p in hard]

        if len(subs) == 1 and subs[0][0] == seg:
            return _split_recursive(seg, level + 1)

        out: list[tuple[str, str]] = []
        buf = ""
        pending_sep = ""
        for item, sep in subs:
            if not item and not sep:
                continue
            cand = (buf + pending_sep + item) if buf else item
            if cand and _fits_chunk(
                cand,
                max_chars=max_chars,
                max_utf8_bytes=max_utf8_bytes,
                max_url_encoded_len=max_url_encoded_len,
            ):
                buf = cand
                pending_sep = sep
            else:
                if buf:
                    out.append((buf, pending_sep))
                    buf = ""
                    pending_sep = ""
                if item and _fits_chunk(
                    item,
                    max_chars=max_chars,
                    max_utf8_bytes=max_utf8_bytes,
                    max_url_encoded_len=max_url_encoded_len,
                ):
                    buf = item
                    pending_sep = sep
                elif item:
                    sub_chunks = _split_recursive(item, level + 1)
                    if sub_chunks:
                        out.extend(sub_chunks[:-1])
                        last_txt, last_sep = sub_chunks[-1]
                        out.append((last_txt, last_sep or sep))
                elif sep:
                    if out:
                        pt, ps = out[-1]
                        out[-1] = (pt, ps + sep)
        if buf:
            out.append((buf, pending_sep))
        return out

    return _split_recursive(text, 0)


def _chunk_text(
    text: str,
    *,
    max_chars: int,
    max_utf8_bytes: int | None = None,
    max_url_encoded_len: int | None = None,
) -> list[str]:
    return [
        seg
        for seg, _sep in _chunk_text_with_seps(
            text,
            max_chars=max_chars,
            max_utf8_bytes=max_utf8_bytes,
            max_url_encoded_len=max_url_encoded_len,
        )
        if seg
    ]


def _get_cached_result(
    norm_text: str,
    target_key: str,
    *,
    now_mono: float | None = None,
) -> TranslationResult | None:
    now = time.monotonic() if now_mono is None else now_mono
    digest = hashlib.sha256(norm_text.encode("utf-8")).hexdigest()
    ckey = (digest, target_key)
    entry = _RESULT_CACHE.get(ckey)
    if entry is None:
        return None
    if now >= entry.expires_at:
        _RESULT_CACHE.pop(ckey, None)
        return None
    _RESULT_CACHE.move_to_end(ckey)
    val = entry.value
    return TranslationResult(
        text=val.text,
        target_lang=val.target_lang,
        source_lang=val.source_lang,
        provider=val.provider,
        cached=True,
    )


def _put_cached_result(
    norm_text: str,
    target_key: str,
    result: TranslationResult,
    *,
    now_mono: float | None = None,
) -> None:
    now = time.monotonic() if now_mono is None else now_mono
    expired = [k for k, e in _RESULT_CACHE.items() if now >= e.expires_at]
    for k in expired:
        _RESULT_CACHE.pop(k, None)
    digest = hashlib.sha256(norm_text.encode("utf-8")).hexdigest()
    ckey = (digest, target_key)
    _RESULT_CACHE[ckey] = _CacheEntry(
        value=TranslationResult(
            text=result.text,
            target_lang=result.target_lang,
            source_lang=result.source_lang,
            provider=result.provider,
            cached=False,
        ),
        expires_at=now + CACHE_TTL_SECONDS,
    )
    _RESULT_CACHE.move_to_end(ckey)
    while len(_RESULT_CACHE) > CACHE_MAX_ENTRIES:
        _RESULT_CACHE.popitem(last=False)


# ═══════════════════════════════════════════════════
# لایه ۱: Telethon MTProto (فقط روی ریپلای)
# ═══════════════════════════════════════════════════


async def _try_telethon_layer(
    client,
    input_peer,
    msg_id: int | None,
    target_lang: str,
    deadline: float,
) -> str | None:
    if client is None or input_peer is None or msg_id is None:
        return None
    if isinstance(input_peer, (int, bool)):
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0.3:
        return None
    try:
        from telethon import functions
    except Exception:
        return None
    req_cls = getattr(functions.messages, "TranslateTextRequest", None)
    if req_cls is None:
        return None

    to_lang = normalize_lang_for_provider(target_lang, "telethon")
    try:
        req = req_cls(peer=input_peer, id=[int(msg_id)], to_lang=to_lang)
        res = await asyncio.wait_for(client(req), timeout=min(4.0, remaining))
    except Exception as exc:
        logger.debug(f"Telethon translate layer skipped: {type(exc).__name__}")
        return None

    items = getattr(res, "result", None)
    if not isinstance(items, (list, tuple)) or not items:
        return None
    joined = "".join(str(getattr(it, "text", "") or "") for it in items).strip()
    return joined or None


# ═══════════════════════════════════════════════════
# لایه ۲: Google Free `gtx` (POST)
# ═══════════════════════════════════════════════════


async def _try_google_layer(
    http_client: httpx.AsyncClient,
    text: str,
    target_lang: str,
    deadline: float,
) -> tuple[str | None, str | None]:
    tl = normalize_lang_for_provider(target_lang, "google")
    chunks = _chunk_text_with_seps(text, max_chars=1500)
    out_parts: list[str] = []
    detected_src: str | None = None

    for idx, (chunk, sep) in enumerate(chunks):
        remaining = deadline - time.monotonic()
        if remaining <= 0.3:
            return None, None
        try:
            resp = await http_client.post(
                GOOGLE_POST_URL,
                params={"client": "gtx", "sl": "auto", "tl": tl, "dt": "t"},
                data={"q": chunk},
                timeout=min(5.0, remaining),
            )
        except Exception as exc:
            logger.debug(f"Google translate layer request error: {type(exc).__name__}")
            return None, None

        if resp.status_code != 200:
            logger.debug(f"Google translate HTTP {resp.status_code}")
            return None, None

        try:
            data = resp.json()
        except (ValueError, TypeError):
            logger.debug("Google translate returned non-JSON response")
            return None, None

        if not isinstance(data, list) or not data or not isinstance(data[0], list):
            return None, None

        chunk_translated = "".join(
            seg[0]
            for seg in data[0]
            if isinstance(seg, list) and seg and isinstance(seg[0], str)
        )
        if not chunk_translated.strip():
            return None, None

        if idx == 0 and len(data) > 2 and isinstance(data[2], str) and data[2].strip():
            detected_src = data[2].strip()

        out_parts.append(chunk_translated.strip() + sep)

    joined = "".join(out_parts).strip()
    return (joined or None), detected_src


# ═══════════════════════════════════════════════════
# لایه ۳الف: Lingva
# ═══════════════════════════════════════════════════


async def _try_lingva_layer(
    http_client: httpx.AsyncClient,
    text: str,
    target_lang: str,
    deadline: float,
    instances: tuple[str, ...] = LINGVA_INSTANCES,
) -> tuple[str | None, str | None]:
    tl = normalize_lang_for_provider(target_lang, "lingva")
    chunks = _chunk_text_with_seps(text, max_chars=900, max_url_encoded_len=1600)

    for base_url in instances:
        out_parts: list[str] = []
        detected_src: str | None = None
        ok = True
        for idx, (chunk, sep) in enumerate(chunks):
            remaining = deadline - time.monotonic()
            if remaining <= 0.3:
                return None, None
            encoded_q = urllib.parse.quote(chunk, safe="")
            url = f"{base_url.rstrip('/')}/api/v1/auto/{tl}/{encoded_q}"
            try:
                resp = await http_client.get(url, timeout=min(3.5, remaining))
            except Exception as exc:
                logger.debug(f"Lingva error ({base_url}): {type(exc).__name__}")
                ok = False
                break

            if resp.status_code != 200:
                logger.debug(f"Lingva HTTP {resp.status_code} ({base_url})")
                ok = False
                break

            try:
                data = resp.json()
            except (ValueError, TypeError):
                ok = False
                break

            if not isinstance(data, dict) or not isinstance(data.get("translation"), str):
                ok = False
                break

            tr_chunk = data["translation"].strip()
            if not tr_chunk:
                ok = False
                break

            if idx == 0:
                info = data.get("info")
                if isinstance(info, dict) and isinstance(info.get("detectedSource"), str):
                    detected_src = info["detectedSource"].strip() or None

            out_parts.append(tr_chunk + sep)

        if ok and out_parts:
            joined = "".join(out_parts).strip()
            if joined:
                return joined, detected_src

    return None, None


# ═══════════════════════════════════════════════════
# لایه ۳ب: MyMemory
# ═══════════════════════════════════════════════════


async def _try_mymemory_layer(
    http_client: httpx.AsyncClient,
    text: str,
    target_lang: str,
    deadline: float,
) -> str | None:
    tl = normalize_lang_for_provider(target_lang, "mymemory")
    sl = _infer_mymemory_source_lang(text, tl)
    if sl.lower() == tl.lower():
        return None

    chunks = _chunk_text_with_seps(text, max_chars=450, max_utf8_bytes=450)
    out_parts: list[str] = []

    for chunk, sep in chunks:
        remaining = deadline - time.monotonic()
        if remaining <= 0.3:
            return None
        try:
            resp = await http_client.get(
                MYMEMORY_URL,
                params={"q": chunk, "langpair": f"{sl}|{tl}"},
                timeout=min(4.0, remaining),
            )
        except Exception as exc:
            logger.debug(f"MyMemory error: {type(exc).__name__}")
            return None

        if resp.status_code != 200:
            logger.debug(f"MyMemory HTTP {resp.status_code}")
            return None

        try:
            data = resp.json()
        except (ValueError, TypeError):
            return None

        if not isinstance(data, dict):
            return None
        try:
            status_val = int(data.get("responseStatus", 0))
        except (TypeError, ValueError):
            return None
        if status_val != 200:
            return None

        details = str(data.get("responseDetails") or "").upper()
        if any(m in details for m in _MYMEMORY_ERROR_MARKERS):
            return None

        raw_tr = (data.get("responseData") or {}).get("translatedText")
        if not isinstance(raw_tr, str) or not raw_tr.strip():
            return None
        upper_tr = raw_tr.upper()
        if any(m in upper_tr for m in _MYMEMORY_ERROR_MARKERS):
            return None

        decoded = html.unescape(raw_tr).strip()
        if not decoded:
            return None
        out_parts.append(decoded + sep)

    joined = "".join(out_parts).strip()
    return joined or None


# ═══════════════════════════════════════════════════
# ارکستراسیون کامل ۳ لایه + تصمیم‌گیری سراسری خودکار زبان
# ═══════════════════════════════════════════════════


async def _execute_layers_once(
    http_client: httpx.AsyncClient,
    text: str,
    target_lang: str,
    deadline: float,
    *,
    client=None,
    input_peer=None,
    msg_id: int | None = None,
    allow_telethon: bool = True,
) -> tuple[str | None, str | None, str]:
    """اجرای زنجیره لایه ۱ ← لایه ۲ ← لایه ۳ برای یک زبان مقصد مشخص."""
    if allow_telethon:
        t1 = await _try_telethon_layer(client, input_peer, msg_id, target_lang, deadline)
        if t1:
            return t1, None, "telethon"

    t2, src2 = await _try_google_layer(http_client, text, target_lang, deadline)
    if t2:
        return t2, src2, "google"

    t3a, src3a = await _try_lingva_layer(http_client, text, target_lang, deadline)
    if t3a:
        return t3a, src3a, "lingva"

    t3b = await _try_mymemory_layer(http_client, text, target_lang, deadline)
    if t3b:
        return t3b, None, "mymemory"

    return None, None, "none"


async def translate_text(
    text: str,
    target_lang: str | None = None,
    *,
    client=None,
    input_peer=None,
    msg_id: int | None = None,
    deadline_seconds: float = OVERALL_DEADLINE_SECONDS,
    http_transport: httpx.AsyncBaseTransport | None = None,
) -> TranslationResult:
    """
    ترجمه متن با کش TTL حافظه، تصمیم‌گیری یکپارچه زبان مقصد، و فالبک ۳لایه.
    هرگز مصرف AI ندارد و روی خطای کامل TranslationError امن پرتاب می‌کند.
    """
    clean_text = str(text or "").strip()
    if not clean_text:
        raise TranslationError("❌ متنی برای ترجمه وارد نشده است.")
    if len(clean_text) > MAX_INPUT_CHARS:
        raise TranslationError(f"❌ متن بیش از حد طولانی است (حداکثر {MAX_INPUT_CHARS} کاراکتر مجاز است).")

    explicit_target: str | None = None
    if target_lang is not None and str(target_lang).strip():
        resolved = resolve_language_alias(str(target_lang))
        if resolved is None:
            raise TranslationError("❌ زبان مقصد انتخاب‌شده پشتیبانی نمی‌شود.")
        explicit_target = resolved

    cache_key_lang = explicit_target or "auto"
    cached = _get_cached_result(clean_text, cache_key_lang)
    if cached is not None:
        return cached

    pred_ar_fa = _is_predominantly_arabic_script(clean_text)
    if explicit_target is not None:
        chosen_target = explicit_target
    elif _has_persian_specific(clean_text) and pred_ar_fa:
        chosen_target = "en"
    else:
        chosen_target = "fa"

    deadline = time.monotonic() + max(0.5, float(deadline_seconds))
    client_kwargs: dict = {"follow_redirects": True}
    if http_transport is not None:
        client_kwargs["transport"] = http_transport

    async with httpx.AsyncClient(**client_kwargs) as http_client:
        out_text, detected_src, provider = await _execute_layers_once(
            http_client,
            clean_text,
            chosen_target,
            deadline,
            client=client,
            input_peer=input_peer,
            msg_id=msg_id,
            allow_telethon=True,
        )

        # چرخش خودکار یکپارچه روی کل متن (fa → en) وقتی ورودی خودِ فارسی است و fa فرستاده شده بود
        if (
            out_text
            and explicit_target is None
            and chosen_target == "fa"
            and (
                (detected_src and detected_src.lower().startswith("fa"))
                or (pred_ar_fa and _norm_for_flip(out_text) == _norm_for_flip(clean_text))
            )
        ):
            chosen_target = "en"
            # اگر لایه ۱ روی اولین تلاش ناموفق بود (مثلاً FloodWait)، در تلاش دوم دوباره به تلگرام فشار نمی‌آوریم
            flipped_out, flipped_src, flipped_prov = await _execute_layers_once(
                http_client,
                clean_text,
                "en",
                deadline,
                client=client,
                input_peer=input_peer,
                msg_id=msg_id,
                allow_telethon=(provider == "telethon"),
            )
            if flipped_out:
                out_text = flipped_out
                detected_src = flipped_src or "fa"
                provider = flipped_prov

    if not out_text:
        raise TranslationError()

    result = TranslationResult(
        text=out_text,
        target_lang=chosen_target,
        source_lang=detected_src,
        provider=provider,
        cached=False,
    )
    _put_cached_result(clean_text, cache_key_lang, result)
    if cache_key_lang == "auto":
        _put_cached_result(clean_text, chosen_target, result)
    return result


def truncate_before_html_escape(raw_text: str, max_escaped_len: int) -> str:
    """کوتاه‌سازی ایمن متن خام پیش از `html.escape` به‌طوری‌که خروجی نهایی هرگز وسط entity یا تگ بریده نشود."""
    s = str(raw_text or "")
    esc = html.escape(s)
    if len(esc) <= max_escaped_len:
        return esc
    if max_escaped_len <= 1:
        return "…" if max_escaped_len == 1 else ""
    lo, hi = 0, len(s)
    best = ""
    while lo <= hi:
        mid = (lo + hi) // 2
        cand_raw = s[:mid].rstrip()
        cand_esc = html.escape((cand_raw + "…") if cand_raw else "…")
        if len(cand_esc) <= max_escaped_len:
            best = cand_esc
            lo = mid + 1
        else:
            hi = mid - 1
    return best or "…"
