"""
انتخابگر بومی چت/کانال/گروه/کاربر تلگرام (Phase 25B):
  • طراحی ماژولار و قابل استفاده‌ی مجدد در بخش‌های آینده (فوروارد، مانیتور، ذخیره‌سازی)
  • استفاده از دکمه‌های بومی `KeyboardButtonRequestChat` و `KeyboardButtonRequestUsers`
  • بدون نیاز به واردکردن دستی آیدی عددی یا یوزرنیم — اعتبارسنجی دسترسی سلف‌بات به مقصد
"""

from __future__ import annotations

import logging
from telegram import (
    KeyboardButton,
    KeyboardButtonRequestChat,
    KeyboardButtonRequestUsers,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

from core import client_manager

logger = logging.getLogger("bot.chat_picker")

PICK_JOINER_CHANNEL_REQ_ID = 2501
PICK_JOINER_GROUP_REQ_ID = 2502
JOINER_PICKER_REQUEST_IDS: frozenset[int] = frozenset({
    PICK_JOINER_CHANNEL_REQ_ID,
    PICK_JOINER_GROUP_REQ_ID,
})


def build_chat_picker_keyboard(
    *,
    channel_req_id: int | None = None,
    group_req_id: int | None = None,
    user_req_id: int | None = None,
    channel_label: str = "📢 انتخاب کانال",
    group_label: str = "👥 انتخاب گروه",
    user_label: str = "👤 انتخاب کاربر",
    include_cancel: bool = True,
) -> ReplyKeyboardMarkup:
    """ساخت کیبورد انتخابگر بومی تلگرام برای کانال، گروه یا کاربر."""
    row_chats: list[KeyboardButton] = []
    if channel_req_id is not None:
        row_chats.append(
            KeyboardButton(
                channel_label,
                request_chat=KeyboardButtonRequestChat(
                    request_id=int(channel_req_id),
                    chat_is_channel=True,
                    request_title=True,
                    request_username=True,
                ),
            )
        )
    if group_req_id is not None:
        row_chats.append(
            KeyboardButton(
                group_label,
                request_chat=KeyboardButtonRequestChat(
                    request_id=int(group_req_id),
                    chat_is_channel=False,
                    request_title=True,
                    request_username=True,
                ),
            )
        )

    rows: list[list[KeyboardButton]] = []
    if row_chats:
        rows.append(row_chats)
    if user_req_id is not None:
        rows.append([
            KeyboardButton(
                user_label,
                request_users=KeyboardButtonRequestUsers(
                    request_id=int(user_req_id),
                    request_name=True,
                    request_username=True,
                ),
            )
        ])
    if include_cancel:
        rows.append([KeyboardButton("❌ انصراف")])

    return ReplyKeyboardMarkup(
        rows,
        resize_keyboard=True,
        one_time_keyboard=False,
        is_persistent=True,
    )


def build_joiner_dest_picker_keyboard() -> ReplyKeyboardMarkup:
    """کیبورد انتخابگر بومی کانال/گروه برای مقصد ذخیره‌ی جوینر."""
    return build_chat_picker_keyboard(
        channel_req_id=PICK_JOINER_CHANNEL_REQ_ID,
        group_req_id=PICK_JOINER_GROUP_REQ_ID,
    )


async def resolve_shared_chat_destination(
    user_id: int,
    chat_shared,
) -> tuple[bool, int | None, str, str]:
    """
    تبدیل و اعتبارسنجی مقصد انتخاب‌شده از `chat_shared` با کلاینت سلف‌بات کاربر.
    خروجی: `(ok, target_id, target_title, error_message_fa)`
    """
    raw_chat_id = int(getattr(chat_shared, "chat_id", 0) or 0)
    if raw_chat_id == 0:
        return False, None, "", "❌ مقصد دریافتی معتبر نبود."

    shared_title = str(getattr(chat_shared, "title", None) or "").strip()
    shared_username = str(getattr(chat_shared, "username", None) or "").strip().lstrip("@")

    client = client_manager.active_clients.get(int(user_id)) or await client_manager.get_client(int(user_id))
    if not client:
        return False, None, "", "⚠️ اکانت سلف‌باتت متصل نیست؛ اول اکانت را وصل کن."

    from telethon import utils
    from plugins.base import resolve_entity_safe

    entity = None
    try:
        entity = await resolve_entity_safe(client, raw_chat_id, logger)
    except Exception as exc:
        logger.debug(f"Shared chat resolve by id failed ({raw_chat_id}): {type(exc).__name__}")
        entity = None

    if entity is None and shared_username:
        try:
            entity = await resolve_entity_safe(client, f"@{shared_username}", logger)
        except Exception as exc:
            logger.debug(f"Shared chat resolve by username failed (@{shared_username}): {type(exc).__name__}")
            entity = None

    if entity is None:
        return (
            False,
            None,
            "",
            "❌ اکانت سلف‌بات شما در این کانال یا گروه عضو نیست یا به آن دسترسی ندارد.\n"
            "لطفاً مقصدی را انتخاب کنید که سلف‌بات داخل آن عضو و مجاز به ارسال پیام باشد.",
        )

    target_id = utils.get_peer_id(entity)
    target_title = (
        getattr(entity, "title", None)
        or getattr(entity, "first_name", None)
        or shared_title
        or str(target_id)
    )
    return True, int(target_id), str(target_title)[:255], ""


async def dismiss_reply_picker(
    bot,
    chat_id: int | None,
    text: str = "✖️ انتخاب مقصد بسته شد.",
) -> None:
    """بستن امن ReplyKeyboard انتخابگر در صورت باز بودن."""
    if bot is None or not chat_id or not callable(getattr(bot, "send_message", None)):
        return
    try:
        await bot.send_message(
            chat_id=int(chat_id),
            text=text,
            reply_markup=ReplyKeyboardRemove(),
        )
    except Exception as exc:
        logger.debug(f"dismiss_reply_picker skipped: {type(exc).__name__}")
