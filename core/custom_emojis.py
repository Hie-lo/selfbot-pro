"""
زیرساخت استفاده از ایموجی‌های پرمیوم (Custom Emoji) در Telethon و ربات.

• CustomEmojiHTMLParser: نسخه‌ی توسعه‌یافته‌ی پارسر HTML تلثون با پشتیبانی از
  `<tg-emoji emoji-id="...">fallback</tg-emoji>` و محاسبه‌ی دقیق آفست UTF-16.
• CUSTOM_EMOJIS / em(key): رجیستری مرکزی بدون آیدی‌های جعلی (در صورت None بودن
  آیدی، همان ایموجی جایگزین ساده برمی‌گردد).
• extract_custom_emojis(msg): استخراج دقیق جفت‌های (document_id, fallback) از
  پیام با رعایت surrogate pairهای UTF-16.
"""

import html
from typing import Iterable

from telethon.extensions import html as thtml
from telethon.tl import types
from telethon.utils import add_surrogate, del_surrogate

CUSTOM_EMOJIS: dict[str, tuple[int | None, str]] = {
    "loading": (None, "⏳"),
    "ok": (None, "✅"),
    "err": (None, "❌"),
    "ai": (None, "🤖"),
    "warn": (None, "⚠️"),
    "info": (None, "ℹ️"),
}


def em(key: str) -> str:
    """برگرداندن تگ `<tg-emoji>` در صورت داشتن آیدی واقعی، یا ایموجی جایگزین."""
    doc_id, fallback = CUSTOM_EMOJIS.get(key, (None, ""))
    if doc_id is not None:
        return f'<tg-emoji emoji-id="{int(doc_id)}">{html.escape(fallback)}</tg-emoji>'
    return fallback


class CustomEmojiHTMLParser(thtml.HTMLToTelegramParser):
    """پارسر HTML تلثون با پشتیبانی از تگ `<tg-emoji emoji-id="...">`."""

    def handle_starttag(self, tag, attrs):
        if tag == "tg-emoji":
            self._open_tags.appendleft(tag)
            self._open_tags_meta.appendleft(None)
            attrs_map = dict(attrs)
            raw_id = (attrs_map.get("emoji-id") or "").strip()
            try:
                doc_id = int(raw_id) if raw_id else None
            except (TypeError, ValueError):
                doc_id = None
            if doc_id and tag not in self._building_entities:
                self._building_entities[tag] = types.MessageEntityCustomEmoji(
                    offset=len(self.text),
                    length=0,
                    document_id=doc_id,
                )
            return
        super().handle_starttag(tag, attrs)


def parse_html(html_text: str) -> tuple[str, list]:
    """پارس HTML همراه با تگ‌های استاندارد و `<tg-emoji>` با آفست دقیق UTF-16."""
    if not html_text:
        return html_text, []
    parser = CustomEmojiHTMLParser()
    parser.feed(add_surrogate(html_text))
    text = thtml.strip_text(parser.text, parser.entities)
    parser.entities.reverse()
    parser.entities.sort(key=lambda entity: entity.offset)
    return del_surrogate(text), parser.entities


class _CustomEmojiHtmlMode:
    """شیء سازگار با `parse_mode=` در Telethon."""

    @staticmethod
    def parse(text: str) -> tuple[str, list]:
        return parse_html(text)

    @staticmethod
    def unparse(text: str, entities: Iterable) -> str:
        return thtml.unparse(text, entities)


CUSTOM_HTML = _CustomEmojiHtmlMode()


def extract_custom_emojis(msg) -> list[tuple[int, str]]:
    """استخراج یکتا (با حفظ ترتیب) همه‌ی Custom Emojiها با برش امن UTF-16."""
    if msg is None:
        return []
    raw_text = getattr(msg, "message", None) or getattr(msg, "raw_text", None) or ""
    entities = getattr(msg, "entities", None) or []
    if not raw_text or not entities:
        return []

    surrogate_text = add_surrogate(raw_text)
    seen: set[int] = set()
    extracted: list[tuple[int, str]] = []
    for ent in entities:
        if isinstance(ent, types.MessageEntityCustomEmoji):
            doc_id = getattr(ent, "document_id", None)
            if doc_id is None or doc_id in seen:
                continue
            seen.add(doc_id)
            slice_s = surrogate_text[ent.offset : ent.offset + ent.length]
            fallback = del_surrogate(slice_s) or "✨"
            extracted.append((int(doc_id), fallback))
    return extracted
