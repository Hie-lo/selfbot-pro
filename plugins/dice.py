"""
پلاگین تاس تقلبی
کامند: .تاس عدد
کامند: .تاس ایموجی عدد
"""

import asyncio
from telethon import events
from telethon.errors import FloodWaitError
from telethon.tl.types import InputMediaDice
from plugins.base import BasePlugin
from core.digits import to_ascii

persian_to_english = to_ascii

DICE_RANGES = {
    "🎲": (1, 6),
    "🎯": (1, 6),
    "🎳": (1, 6),
    "🏀": (1, 5),
    "⚽": (1, 5),
    "🎰": (1, 64),
}


class DicePlugin(BasePlugin):
    name = "dice"
    description = "تاس تقلبی"
    always_on = True

    async def _roll_dice(
        self, event, emoji: str, target: int, max_attempts: int, delay: float
    ) -> None:
        reply_to = None
        if event.is_reply:
            reply_msg = await event.get_reply_message()
            if reply_msg:
                reply_to = reply_msg.id

        try:
            await event.delete()
        except Exception:
            pass

        for _ in range(max_attempts):
            try:
                kwargs = {"file": InputMediaDice(emoji)}
                if reply_to:
                    kwargs["reply_to"] = reply_to
                sent_msg = await self.client.send_message(event.chat_id, **kwargs)
            except FloodWaitError as e:
                if e.seconds > 60:
                    self.logger.warning(f"Dice stopped due to FloodWait {e.seconds}s")
                    return
                await asyncio.sleep(e.seconds + 1)
                continue
            except Exception as e:
                self.logger.error(f"Dice send error: {e}")
                return

            rolled = getattr(getattr(sent_msg, "media", None), "value", None)
            if rolled == target:
                break

            try:
                await sent_msg.delete()
            except FloodWaitError as e:
                await asyncio.sleep(min(e.seconds + 1, 30))
                try:
                    await sent_msg.delete()
                except Exception:
                    pass
            except Exception:
                pass
            await asyncio.sleep(delay)

    async def start(self):

        async def dice_normal(event):
            if not event.out:
                return
            if not await self._require_entitlement(event, "dice"):
                return
            num_str = persian_to_english(event.pattern_match.group(1).strip())
            try:
                target = int(num_str)
            except ValueError:
                await event.delete()
                return
            if not (1 <= target <= 6):
                await event.delete()
                return
            await self._roll_dice(event, "🎲", target, max_attempts=100, delay=0.05)

        self._add_handler(
            dice_normal,
            events.NewMessage(pattern=r"^\.تاس\s+([^🎲🎯🎳🏀⚽🎰].*)$", outgoing=True),
        )

        async def dice_emoji(event):
            if not event.out:
                return
            if not await self._require_entitlement(event, "dice"):
                return
            emoji = event.pattern_match.group(1)
            num_str = persian_to_english(event.pattern_match.group(2).strip())
            try:
                target = int(num_str)
            except ValueError:
                await event.delete()
                return
            mn, mx = DICE_RANGES.get(emoji, (1, 6))
            if not (mn <= target <= mx):
                await event.delete()
                return
            max_att = 200 if emoji == "🎰" else 100
            await self._roll_dice(event, emoji, target, max_attempts=max_att, delay=0.03)

        self._add_handler(
            dice_emoji,
            events.NewMessage(pattern=r"^\.تاس\s+(🎲|🎯|🎳|🏀|⚽|🎰)\s+(.+)$", outgoing=True),
        )

        self.logger.info("loaded")
