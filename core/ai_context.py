"""
حافظه‌ی گفتگوی محدود در رم با فشرده‌سازی قطعی صفر-توکن برای `.پرامپت` / `.ai` (Phase 12 / 12.1):
  • ایزولاسیون کامل به ازای هر (owner_user_id, chat_id) برای جلوگیری از نشت PV ↔ گروه و بین کاربران مشترک در یک گروه
  • LRU با سقف ۳۰۰ گفتگو و پنجره لغزنده ۴۵ دقیقه (۲۷۰۰ ثانیه) — بدون ذخیره دیسک یا DB
  • نرمال‌سازی کد-امن (حفظ بلوک‌های ``` و نیم‌فاصله \u200c) + فشرده‌سازی Head+Tail
  • فشرده‌سازی وزن‌دار بر اساس تازگی نوبت در زمان خواندن و رعایت سقف سراسری به‌صورت جفت اتمیک
"""

from __future__ import annotations

from collections import OrderedDict
import re
import time

MAX_CONTEXT_CHATS = 300
CONTEXT_TTL_SECONDS = 2700
MAX_TURNS_PER_CHAT = 5

# سقف ذخیره‌سازی برای نوبت‌های تازه
MAX_STORED_USER_CHARS = 500
MAX_STORED_ASSISTANT_CHARS = 1200
MAX_STORED_QUOTE_CHARS = 350

# سقف فشرده‌سازی نوبت‌های قدیمی‌تر هنگام خواندن (نوبت ۳ تا ۵ از انتها)
RECENT_FULL_TURNS = 2
OLD_TURN_USER_CHARS = 180
OLD_TURN_ASSISTANT_CHARS = 280
MAX_TOTAL_HISTORY_CHARS = 3800

_QUOTE_PREFIX = '[نقل‌قول]: "'
_QUOTE_BETWEEN = '"\n'

_IMG_STRIP_RE = re.compile(
    r"(?im)(?:\*{1,3}|_{1,3}|`+)?\s*\[\s*IMG\s*:[^\]\r\n]*\](?:\*{1,3}|_{1,3}|`+)?[.،,:;!؟?]*"
)
_AI_BREAK_TAG_RE = re.compile(r"</?(?:br|hr)\s*/?>|</?(?:p|div|li|tr)\b[^>]*>", re.IGNORECASE)
_AI_BLOCK_CLOSE_RE = re.compile(r"</?(?:ul|ol|h[1-6])\b[^>]*>", re.IGNORECASE)
_AI_HTML_ENTITY_MAP = {
    "&nbsp;": " ",
    "&mdash;": "—",
    "&ndash;": "–",
    "&laquo;": "«",
    "&raquo;": "»",
}
_AI_ENTITY_RE = re.compile(r"&(?:nbsp|mdash|ndash|laquo|raquo);", re.IGNORECASE)


def normalize_ai_html_tags(text: str) -> str:
    """تبدیل تگ‌ها و entityهای HTML رایج ولی نامعتبر تلگرام در خروجی LLM پیش از html.escape."""
    s = str(text or "")
    if not s:
        return ""
    s = _AI_BREAK_TAG_RE.sub("\n", s)
    s = _AI_BLOCK_CLOSE_RE.sub("\n", s)
    s = _AI_ENTITY_RE.sub(lambda m: _AI_HTML_ENTITY_MAP.get(m.group(0).lower(), " "), s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


_DECORATIVE_DIVIDER_RE = re.compile(r"^(?:[-=_─━*•]\s*){3,}$")
_HORIZ_SPACES_RE = re.compile(r"[ \t]{2,}")

# نگهداری ترتیب LRU: key = (owner_user_id, chat_id) -> (last_active_monotonic, [{"role": ..., "content": ...}, ...])
_STORE: OrderedDict[tuple[int, int], tuple[float, list[dict[str, str]]]] = OrderedDict()


def normalize_context_text(text: str | None) -> str:
    """
    پاک‌سازی کد-امن با صفر تماس AI:
      • حفظ کامل فرورفتگی، فاصله و خط‌های جداکننده داخل بلوک‌های ``` (حتی اگر بسته نشده باشند)
      • حذف خط‌های تزئینی (---/━━━/===...) و یکدست‌سازی فاصله‌های افقی در بیرون از بلوک کد
      • حفظ کامل نیم‌فاصله فارسی (\u200c) و زیرخط داخل شناسه‌ها (snake_case)
    """
    if not text:
        return ""
    raw = text.replace("\r\n", "\n").replace("\r", "\n")

    cleaned_chars: list[str] = []
    for ch in raw:
        if ch == "\x00":
            continue
        code = ord(ch)
        if (code < 32 and ch not in ("\n", "\t")) or code == 127:
            continue
        cleaned_chars.append(ch)

    lines_out: list[str] = []
    in_fence = False
    for line in "".join(cleaned_chars).split("\n"):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            lines_out.append(line.rstrip())
            continue
        if in_fence:
            lines_out.append(line)
            continue
        stripped = line.strip(" \t")
        if not stripped:
            lines_out.append("")
            continue
        if _DECORATIVE_DIVIDER_RE.fullmatch(stripped):
            continue
        lines_out.append(_HORIZ_SPACES_RE.sub(" ", stripped))

    collapsed = re.sub(r"\n{3,}", "\n\n", "\n".join(lines_out))
    return collapsed.strip()


def _snap_head(text: str, budget: int) -> str:
    raw = text[:budget]
    if len(raw) < len(text) and text[budget : budget + 1].isspace():
        return raw.rstrip()
    pos = max(raw.rfind(" "), raw.rfind("\n"), raw.rfind("\t"))
    if pos > 0:
        cand = raw[:pos].rstrip()
        if len(cand) * 2 >= budget:
            return cand
    return raw


def _snap_tail(text: str, budget: int) -> str:
    raw = text[-budget:]
    if len(raw) < len(text) and text[-budget - 1 : -budget].isspace():
        return raw.lstrip()
    positions = [i for i in (raw.find(" "), raw.find("\n"), raw.find("\t")) if i >= 0]
    if positions:
        pos = min(positions)
        cand = raw[pos + 1 :].lstrip()
        if len(cand) * 2 >= budget:
            return cand
    return raw


def compact_text(text: str | None, max_chars: int) -> str:
    """فشرده‌سازی Head+Tail (~۶۵٪ ابتدا / ~۳۵٪ انتها) با تضمین قطعی `len <= max_chars`."""
    if max_chars <= 0:
        return ""
    cleaned = normalize_context_text(text)
    if not cleaned:
        return ""
    if len(cleaned) <= max_chars:
        return cleaned
    if max_chars < 20:
        return cleaned[:max_chars]

    sep = "\n…\n" if ("\n" in cleaned and max_chars >= 60) else " … "
    avail = max_chars - len(sep)
    head_budget = max(1, round(avail * 0.65))
    tail_budget = max(1, avail - head_budget)

    head = _snap_head(cleaned, head_budget)
    tail = _snap_tail(cleaned, tail_budget)
    res = f"{head}{sep}{tail}"
    if len(res) > max_chars:
        res = res[:max_chars]
    return res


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
    """
    بازگرداندن کپی دفاعی تاریخچه با وزن‌دهی تازگی و رعایت سقف سراسری به‌صورت جفت اتمیک:
      • ۲ نوبت آخر: اندازه کامل ذخیره‌شده
      • نوبت‌های قدیمی‌تر: فشرده‌شده به `OLD_TURN_USER_CHARS` / `OLD_TURN_ASSISTANT_CHARS`
      • اگر افزودن جفت قدیمی‌تر باعث عبور از `MAX_TOTAL_HISTORY_CHARS` شود متوقف می‌شود (هرگز نیم‌جفت برنمی‌گردد)
    """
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

    _STORE[key] = (now, msgs)
    _STORE.move_to_end(key)

    even_len = len(msgs) - (len(msgs) % 2)
    selected_pairs: list[tuple[dict[str, str], dict[str, str]]] = []
    total_chars = 0
    pair_age = 0

    for idx in range(even_len - 2, -1, -2):
        u_raw = str(msgs[idx]["content"])
        a_raw = str(msgs[idx + 1]["content"])
        if pair_age < RECENT_FULL_TURNS:
            u_out = compact_text(u_raw, MAX_STORED_USER_CHARS)
            a_out = compact_text(a_raw, MAX_STORED_ASSISTANT_CHARS)
        else:
            u_out = compact_text(u_raw, OLD_TURN_USER_CHARS)
            a_out = compact_text(a_raw, OLD_TURN_ASSISTANT_CHARS)

        if not u_out or not a_out:
            pair_age += 1
            continue

        pair_len = len(u_out) + len(a_out)
        if total_chars + pair_len > MAX_TOTAL_HISTORY_CHARS:
            break

        total_chars += pair_len
        selected_pairs.append(
            ({"role": "user", "content": u_out}, {"role": "assistant", "content": a_out})
        )
        pair_age += 1

    out: list[dict[str, str]] = []
    for u_msg, a_msg in reversed(selected_pairs):
        out.append(u_msg)
        out.append(a_msg)
    return out


def append_turn(
    owner_user_id: int,
    chat_id: int,
    user_text: str,
    assistant_text: str,
    *,
    _now: float | None = None,
) -> None:
    """ثبت اتمیک جفت غیرخالی (user, assistant) پس از نرمال‌سازی، با رعایت سقف نوبت و LRU."""
    u_clean = normalize_context_text(user_text)
    a_clean = normalize_context_text(assistant_text)
    if not u_clean or not a_clean:
        return

    u_cap = compact_text(u_clean, MAX_STORED_USER_CHARS)
    a_cap = compact_text(a_clean, MAX_STORED_ASSISTANT_CHARS)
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
    """
    پک‌کردن پویا با اولویت پرامپت کاربر در ۵۰۰ کاراکتر:
      • اگر هر دو با هم جا شوند هیچ‌کدام کوتاه نمی‌شوند
      • اگر فقط نقل‌قول طولانی باشد بودجه‌ی پرسش کاربر حفظ می‌شود
      • اگر پرسش طولانی و نقل‌قول کوتاه باشد، پرسش بی‌دلیل بریده نمی‌شود
    """
    p = normalize_context_text(user_prompt)
    q = normalize_context_text(_IMG_STRIP_RE.sub("", quoted_text or ""))

    if not q:
        if p:
            return compact_text(p, MAX_STORED_USER_CHARS)
        return "تحلیل پیام ریپلای‌شده" if has_reply else ""

    if not p:
        solo_wrap = len(_QUOTE_PREFIX) + 1
        q_solo = compact_text(q, min(MAX_STORED_QUOTE_CHARS, MAX_STORED_USER_CHARS - solo_wrap))
        if not q_solo:
            return "تحلیل پیام ریپلای‌شده" if has_reply else ""
        return f'{_QUOTE_PREFIX}{q_solo}"'

    wrap_len = len(_QUOTE_PREFIX) + len(_QUOTE_BETWEEN)
    if len(q) <= MAX_STORED_QUOTE_CHARS and (len(q) + len(p) + wrap_len) <= MAX_STORED_USER_CHARS:
        return f"{_QUOTE_PREFIX}{q}{_QUOTE_BETWEEN}{p}"

    quote_need = min(len(q), MAX_STORED_QUOTE_CHARS)
    prompt_budget = max(min(len(p), 300), MAX_STORED_USER_CHARS - wrap_len - quote_need)
    p_comp = compact_text(p, min(prompt_budget, MAX_STORED_USER_CHARS))
    quote_budget = min(MAX_STORED_QUOTE_CHARS, MAX_STORED_USER_CHARS - wrap_len - len(p_comp))

    if quote_budget < 20:
        return p_comp
    q_comp = compact_text(q, quote_budget)
    if not q_comp:
        return p_comp
    return f"{_QUOTE_PREFIX}{q_comp}{_QUOTE_BETWEEN}{p_comp}"
