"""
پلاگین بازی‌های شیشه‌ای داخل چت (`.بازی`, `.جاسوس`, `.جرات`, `.حقیقت`, `.دوز`, `.سنگ`, `.دوئل`, `.مین`).
اجرا همیشه تحت دسترسی `"inline_games"` و با fallback متنی هنگام محدودیت ارسال inline در چت.
"""

from __future__ import annotations

import asyncio
import re

from telethon import events

from core import entitlements, runtime
from database import db
from plugins.base import BasePlugin, require_entitlement_for_client

_CMD_TO_QUERY: dict[str, str] = {
    "بازی": "بازی",
    "جاسوس": "جاسوس",
    "جرات": "جرات",
    "جرأت": "جرات",
    "حقیقت": "جرات",
    "دوز": "دوز",
    "سنگ": "سنگ",
    "دوئل": "سنگ",
    "مین": "مین",
}

_GAME_USAGE_FALLBACK = (
    "🎮 <b>بازی‌های گروهی و شرطی داخل چت</b>\n\n"
    "برای باز کردن بازی در هر چت یا گروه، در کادر پیام تایپ کنید:\n"
    "\u200f<code>@{bot} بازی</code> یا مستقیم نام بازی را بنویسید:\n"
    "• \u200f<code>@{bot} جاسوس</code> — جاسوس کیه؟ (۳-۸ نفر)\n"
    "• \u200f<code>@{bot} جرات</code> — جرأت یا حقیقت گروهی\n"
    "• \u200f<code>@{bot} دوز</code> — چهار در یک ردیف\n"
    "• \u200f<code>@{bot} سنگ</code> — سنگ‌کاغذقیچی Best-of-3\n"
    "• \u200f<code>@{bot} مین</code> — مین‌روب شرطی با 🪙 سکه"
)


async def execute_inline_game_command(
    client,
    user_id: int,
    event,
    *,
    bot_peer_cache: list | None = None,
) -> None:
    """ارسال کارت بازی از طریق inline mode ربات کنترلی با کنترل دسترسی fail-closed."""
    if not getattr(event, "out", False):
        return
    if not await require_entitlement_for_client(
        client,
        user_id,
        event,
        "inline_games",
        bot_peer_cache=bot_peer_cache,
    ):
        return
    ft = await db.get_feature_entry(user_id, "inline_games")
    if ft is not None and not bool(ft.get("is_enabled", True)):
        return

    raw = (getattr(event, "raw_text", None) or "").strip()
    m = re.match(r"^\.([^\s]+)", raw)
    cmd = (m.group(1) if m else "بازی").strip().replace("أ", "ا")
    iq_query = _CMD_TO_QUERY.get(cmd, "بازی")

    bot_username = runtime.bot_username
    if not bot_username:
        await event.edit(
            "⚠️ یوزرنیم ربات کنترلی هنوز مشخص نیست.",
            parse_mode="html",
        )
        return

    err_reason: str | None = None
    try:
        peer = bot_peer_cache[0] if bot_peer_cache and bot_peer_cache[0] is not None else None
        if peer is None:
            peer = await client.get_input_entity(bot_username)
            if bot_peer_cache is not None:
                bot_peer_cache[0] = peer
        results = await asyncio.wait_for(
            client.inline_query(peer, iq_query, entity=event.chat_id),
            timeout=10,
        )
        if not results:
            err_reason = "نتیجه‌ای از ربات دریافت نشد"
        else:
            await results[0].click(
                event.chat_id,
                reply_to=getattr(event, "reply_to_msg_id", None),
            )
            try:
                await event.delete()
            except Exception:
                pass
            return
    except asyncio.TimeoutError:
        err_reason = "پاسخ ربات زمان‌بر شد"
    except Exception as e:
        name = type(e).__name__
        if "Forbidden" in name or "Inline" in name:
            err_reason = "ارسال پیام inline در این چت مجاز نیست"
        elif "FloodWait" in name:
            err_reason = f"محدودیت موقت تلگرام ({getattr(e, 'seconds', '?')} ثانیه)"
        else:
            err_reason = name

    fallback = _GAME_USAGE_FALLBACK.format(bot=bot_username) + f"\n\n<i>⚠️ ({err_reason})</i>"
    try:
        await event.edit(fallback, parse_mode="html")
    except Exception:
        await client.send_message(event.chat_id, fallback, parse_mode="html")


class InlineGamesPlugin(BasePlugin):
    name = "inline_games"
    description = "بازی‌های گروهی و شرطی inline"
    always_on = True

    async def start(self):
        self._bot_peer_cache = [None]

        async def _on_game_cmd(event):
            if not getattr(event, "out", False):
                return
            await execute_inline_game_command(
                self.client,
                self.user_id,
                event,
                bot_peer_cache=self._bot_peer_cache,
            )

        self._add_handler(
            _on_game_cmd,
            events.NewMessage(
                pattern=r"^\.(بازی|جاسوس|جرات|حقیقت|دوز|سنگ|دوئل|مین)(?:\s|$)",
                outgoing=True,
            ),
        )
        self.logger.info("InlineGames loaded")
