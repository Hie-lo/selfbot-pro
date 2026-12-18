"""
حافظه‌ی گفتگوی محدود در رم برای دستور `.پرامپت` / `.ai` (Phase 12):
  • ایزولاسیون کامل به ازای هر (owner_user_id, chat_id) برای جلوگیری از نشت PV ↔ گروه و بین کاربران مشترک در یک گروه
  • LRU با سقف ۳۰۰ گفتگو و پنجره لغزنده ۴۵ دقیقه (۲۷۰۰ ثانیه) — بدون ذخیره دیسک یا DB
  • سقف ۵ نوبت (۱۰ پیام متناوب کاربر/دستیار) با برش نامتقارن (کاربر ۵۰۰ / دستیار ۹۰۰ کاراکتر)
  • کپی دفاعی در زمان خواندن و ثبت اتمیک جفت‌های غیرخالی پس از پاسخ موفق API
"""

from __future__ import annotations

from collections import OrderedDict
import re
import time

MAX_CONTEXT_CHATS = 300
CONTEXT_TTL_SECONDS = 2700
MAX_TURNS_PER_CHAT = 5
MAX_STORED_USER_CHARS = 500
MAX_STORED_ASSISTANT_CHARS = 900
MAX_STORED_QUOTE_CHARS = 250

_IMG_STRIP_RE = re.compile(
    r"(?im)(?:\*{1,3}|_{1,3}|`+)?\s*\[\s*IMG\s*:[^\]\r\n]*\](?:\*{1,3}|_{1,3}|`+)?[.،,:;!؟?]*"
)

# نگهداری ترتیب LRU: key = (owner_user_id, chat_id) -> (last_active_monotonic, [{"role": ..., "content": ...}, ...])
_STORE: OrderedDict[tuple[int, int], tuple[float, list[dict[str, str]]]] = OrderedDict()


def _truncate(text: str, limit: int) -> str:
    clean = (text or "").strip()
    if limit <= 0:
        return ""
    if len(clean) <= limit:
        return clean
    if limit == 1:
        return "…"
    return clean[: limit - 1].rstrip() + "…"


def _prune_expired(now: float) -> None:
    if not _STORE:
        return
    expired = [
        k
        for k, (ts, _msgs) in _STORE.items()
        if (now - ts) > CONTEXT_TTL_SECONDS
    ]
    for k in expired:
        _STORE.pop(k, None)


def get_history(
    owner_user_id: int,
    chat_id: int,
    *,
    _now: float | None = None,
) -> list[dict[str, str]]:
    """بازگرداندن کپی دفاعی از تاریخچه‌ی معتبرِ (owner, chat) با تازه‌سازی TTL لغزنده."""
    now = time.monotonic() if _now is None else float(_now)
    _prune_expired(now)
    key = (int(owner_user_id), int(chat_id))
    entry = _STORE.get(key)
    if entry is None:
        return []
    ts, msgs = entry
    if (now - ts) > CONTEXT_TTL_SECONDS:
        _STORE.pop(key, None)
        return []
    copied = [{"role": str(m["role"]), "content": str(m["content"])} for m in msgs]
    _STORE[key] = (now, msgs)
    _STORE.move_to_end(key)
    return copied


def append_turn(
    owner_user_id: int,
    chat_id: int,
    user_text: str,
    assistant_text: str,
    *,
    _now: float | None = None,
) -> None:
    """ثبت اتمیک جفت غیرخالی (user, assistant) با رعایت سقف تعداد نوبت و LRU."""
    u_raw = (user_text or "").strip()
    a_raw = (assistant_text or "").strip()
    if not u_raw or not a_raw:
        return

    u_cap = _truncate(u_raw, MAX_STORED_USER_CHARS)
    a_cap = _truncate(a_raw, MAX_STORED_ASSISTANT_CHARS)
    if not u_cap or not a_cap:
        return

    now = time.monotonic() if _now is None else float(_now)
    _prune_expired(now)
    key = (int(owner_user_id), int(chat_id))

    existing = _STORE.get(key)
    if existing is not None:
        msgs = list(existing[1])
        _STORE.move_to_end(key)
    else:
        while len(_STORE) >= MAX_CONTEXT_CHATS:
            _STORE.popitem(last=False)
        msgs = []

    msgs.append({"role": "user", "content": u_cap})
    msgs.append({"role": "assistant", "content": a_cap})
    max_msgs = MAX_TURNS_PER_CHAT * 2
    if len(msgs) > max_msgs:
        msgs = msgs[-max_msgs:]
    _STORE[key] = (now, msgs)


def clear_context(owner_user_id: int, chat_id: int) -> bool:
    """پاک‌سازی حافظه‌ی گفتگوی همین (owner, chat)."""
    return _STORE.pop((int(owner_user_id), int(chat_id)), None) is not None


def clear_all() -> None:
    """پاک‌سازی کامل حافظه (برای تست‌ها و ریست سراسری)."""
    _STORE.clear()


def context_size() -> int:
    """تعداد گفتگوهای فعال فعلی در حافظه."""
    return len(_STORE)


def format_stored_user_turn(
    user_prompt: str,
    quoted_text: str | None = None,
    *,
    has_reply: bool = False,
) -> str:
    """ساخت متن ذخیره کاربر شامل نقل‌قول محدود (<= 250 کاراکتر) بدون تگ تصویر و هرگز خالی."""
    parts: list[str] = []
    q_stripped = _IMG_STRIP_RE.sub("", quoted_text or "")
    q_norm = " ".join(q_stripped.split())
    if q_norm:
        prefix = '[نقل‌قول]: "'
        suffix = '"'
        inner_limit = MAX_STORED_QUOTE_CHARS - len(prefix) - len(suffix)
        q_clip = _truncate(q_norm, max(10, inner_limit))
        parts.append(f"{prefix}{q_clip}{suffix}")

    p_norm = " ".join((user_prompt or "").split())
    if p_norm:
        parts.append(p_norm)
    elif has_reply:
        parts.append("تحلیل پیام ریپلای‌شده")

    combined = "\n".join(parts).strip()
    return _truncate(combined, MAX_STORED_USER_CHARS)
