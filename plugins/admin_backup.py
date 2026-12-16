"""
دستور ادمین/مالک سلف‌بات برای درخواست بکاپ رضایت‌محور (`.بکاپ <user_id>`).

این قابلیت هرگز به کاربران عادی نمایش داده نمی‌شود و در صورت اجرای کاربر غیرادمین کاملاً بی‌صدا نادیده گرفته می‌شود.
"""

from __future__ import annotations

import re

from config import ADMIN_TELEGRAM_ID
from core import runtime
from database import db

_BACKUP_CMD_RE = re.compile(r"^\.بکاپ(?:\s+([\s\S]+))?$", re.IGNORECASE)


async def handle_backup_command(client, user_db_id: int, event) -> None:
    """اجرای دستور `.بکاپ <user_id>` صرفاً برای اکانت سلف‌بات ادمین."""
    if not getattr(event, "out", False):
        return

    try:
        owner = await db.get_user_by_db_id(user_db_id)
    except Exception:
        return

    if not owner or not ADMIN_TELEGRAM_ID or owner.get("telegram_id") != ADMIN_TELEGRAM_ID:
        return

    arg = ""
    pm = getattr(event, "pattern_match", None)
    if pm is not None:
        try:
            arg = (pm.group(1) or "").strip()
        except IndexError:
            arg = ""

    from bot.admin_backup import initiate_backup_request

    _ok, resp_text, _sess = await initiate_backup_request(
        int(owner["telegram_id"]),
        arg,
        runtime.bot,
    )
    try:
        await event.edit(resp_text, parse_mode="html")
    except Exception:
        await client.send_message(event.chat_id, resp_text, parse_mode="html")
