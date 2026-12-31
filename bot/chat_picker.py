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
from core.security import OWN_BOT_LOOP_ERROR_FA, is_own_management_bot

logger = logging.getLogger("bot.chat_picker")

PICK_CANCEL_TEXT = "❌ انصراف"
PICK_CANCEL_ALL_TEXTS: frozenset[str] = frozenset({
    PICK_CANCEL_TEXT,
    "❌ انصراف",
    "❌ انصراف از انتخاب",
})

PICK_JOINER_CHANNEL_REQ_ID = 2501
PICK_JOINER_GROUP_REQ_ID = 2502
JOINER_PICKER_REQUEST_IDS: frozenset[int] = frozenset({
    PICK_JOINER_CHANNEL_REQ_ID,
    PICK_JOINER_GROUP_REQ_ID,
})

PICK_STORAGE_CHANNEL_REQ_ID = 3203
PICK_STORAGE_GROUP_REQ_ID = 3204
STORAGE_PICKER_REQUEST_IDS: frozenset[int] = frozenset({
    PICK_STORAGE_CHANNEL_REQ_ID,
    PICK_STORAGE_GROUP_REQ_ID,
})

PICK_MON_SRC_CHANNEL = 2601
PICK_MON_SRC_GROUP = 2602
PICK_MON_SRC_BOT = 2603
PICK_MON_SRC_USER = 3211
PICK_MON_DST_CHANNEL = 2604
PICK_MON_DST_GROUP = 2605
MON_SRC_PICKER_REQUEST_IDS: frozenset[int] = frozenset({
    PICK_MON_SRC_CHANNEL,
    PICK_MON_SRC_GROUP,
    PICK_MON_SRC_BOT,
    PICK_MON_SRC_USER,
})
MON_DST_PICKER_REQUEST_IDS: frozenset[int] = frozenset({
    PICK_MON_DST_CHANNEL,
    PICK_MON_DST_GROUP,
})

PICK_FWD_SRC_CHANNEL = 2611
PICK_FWD_SRC_GROUP = 2612
PICK_FWD_SRC_BOT = 2613
PICK_FWD_DST_CHANNEL = 2614
PICK_FWD_DST_GROUP = 2615
FWD_SRC_PICKER_REQUEST_IDS: frozenset[int] = frozenset({
    PICK_FWD_SRC_CHANNEL,
    PICK_FWD_SRC_GROUP,
    PICK_FWD_SRC_BOT,
})
FWD_DST_PICKER_REQUEST_IDS: frozenset[int] = frozenset({
    PICK_FWD_DST_CHANNEL,
    PICK_FWD_DST_GROUP,
})

PICK_AUTO_BACKUP_SRC_USER = 3301
PICK_AUTO_BACKUP_SRC_CHANNEL = 3302
PICK_AUTO_BACKUP_DST_CHANNEL = 3303
PICK_AUTO_BACKUP_DST_GROUP = 3304
AB_SRC_PICKER_REQUEST_IDS: frozenset[int] = frozenset({
    PICK_AUTO_BACKUP_SRC_USER,
    PICK_AUTO_BACKUP_SRC_CHANNEL,
})
AB_DST_PICKER_REQUEST_IDS: frozenset[int] = frozenset({
    PICK_AUTO_BACKUP_DST_CHANNEL,
    PICK_AUTO_BACKUP_DST_GROUP,
})
AB_DEFAULT_DEST_TEXT = "💾 مسیر ذخیره پیش‌فرض"

ALL_PICKER_REQUEST_IDS: frozenset[int] = (
    JOINER_PICKER_REQUEST_IDS
    | STORAGE_PICKER_REQUEST_IDS
    | MON_SRC_PICKER_REQUEST_IDS
    | MON_DST_PICKER_REQUEST_IDS
    | FWD_SRC_PICKER_REQUEST_IDS
    | FWD_DST_PICKER_REQUEST_IDS
    | AB_SRC_PICKER_REQUEST_IDS
    | AB_DST_PICKER_REQUEST_IDS
)


def build_chat_picker_keyboard(
    *,
    channel_req_id: int | None = None,
    group_req_id: int | None = None,
    user_req_id: int | None = None,
    bot_req_id: int | None = None,
    channel_label: str = "📢 انتخاب کانال",
    group_label: str = "👥 انتخاب گروه",
    user_label: str = "👤 انتخاب کاربر",
    bot_label: str = "🤖 انتخاب ربات",
    include_cancel: bool = True,
) -> ReplyKeyboardMarkup:
    """ساخت کیبورد انتخابگر بومی تلگرام برای کانال، گروه، ربات یا کاربر."""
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
    if bot_req_id is not None:
        rows.append([
            KeyboardButton(
                bot_label,
                request_users=KeyboardButtonRequestUsers(
                    request_id=int(bot_req_id),
                    user_is_bot=True,
                    max_quantity=1,
                    request_name=True,
                    request_username=True,
                ),
            )
        ])
    if user_req_id is not None:
        rows.append([
            KeyboardButton(
                user_label,
                request_users=KeyboardButtonRequestUsers(
                    request_id=int(user_req_id),
                    max_quantity=1,
                    request_name=True,
                    request_username=True,
                ),
            )
        ])
    if include_cancel:
        rows.append([KeyboardButton(PICK_CANCEL_TEXT)])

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


def build_storage_dest_picker_keyboard() -> ReplyKeyboardMarkup:
    """کیبورد انتخابگر بومی کانال/گروه برای مسیر ذخیره‌سازی."""
    return build_chat_picker_keyboard(
        channel_req_id=PICK_STORAGE_CHANNEL_REQ_ID,
        group_req_id=PICK_STORAGE_GROUP_REQ_ID,
    )


def build_monitor_source_picker_keyboard() -> ReplyKeyboardMarkup:
    """کیبورد انتخابگر بومی مبدأ مانیتور (کانال، گروه، ربات یا کاربر)."""
    return build_chat_picker_keyboard(
        channel_req_id=PICK_MON_SRC_CHANNEL,
        group_req_id=PICK_MON_SRC_GROUP,
        user_req_id=PICK_MON_SRC_USER,
        bot_req_id=PICK_MON_SRC_BOT,
    )


def build_monitor_dest_picker_keyboard() -> ReplyKeyboardMarkup:
    """کیبورد انتخابگر بومی مقصد مانیتور (کانال یا گروه)."""
    return build_chat_picker_keyboard(
        channel_req_id=PICK_MON_DST_CHANNEL,
        group_req_id=PICK_MON_DST_GROUP,
    )


def build_forward_source_picker_keyboard() -> ReplyKeyboardMarkup:
    """کیبورد انتخابگر بومی مبدأ فوروارد (کانال، گروه یا ربات)."""
    return build_chat_picker_keyboard(
        channel_req_id=PICK_FWD_SRC_CHANNEL,
        group_req_id=PICK_FWD_SRC_GROUP,
        bot_req_id=PICK_FWD_SRC_BOT,
    )


def build_forward_dest_picker_keyboard() -> ReplyKeyboardMarkup:
    """کیبورد انتخابگر بومی مقصد فوروارد (کانال یا گروه)."""
    return build_chat_picker_keyboard(
        channel_req_id=PICK_FWD_DST_CHANNEL,
        group_req_id=PICK_FWD_DST_GROUP,
    )


def build_auto_backup_source_picker_keyboard() -> ReplyKeyboardMarkup:
    """کیبورد انتخابگر بومی مبدأ بکاپ خودکار (فقط پی‌وی یا کانال — بدون دکمه گروه)."""
    return build_chat_picker_keyboard(
        channel_req_id=PICK_AUTO_BACKUP_SRC_CHANNEL,
        user_req_id=PICK_AUTO_BACKUP_SRC_USER,
        user_label="👤 انتخاب کاربر (پی‌وی)",
    )


def build_auto_backup_dest_picker_keyboard() -> ReplyKeyboardMarkup:
    """کیبورد انتخابگر بومی مقصد بکاپ خودکار (کانال، گروه یا مسیر ذخیره پیش‌فرض)."""
    rows = [
        [
            KeyboardButton(
                "📢 انتخاب کانال",
                request_chat=KeyboardButtonRequestChat(
                    request_id=PICK_AUTO_BACKUP_DST_CHANNEL,
                    chat_is_channel=True,
                    request_title=True,
                    request_username=True,
                ),
            ),
            KeyboardButton(
                "👥 انتخاب گروه",
                request_chat=KeyboardButtonRequestChat(
                    request_id=PICK_AUTO_BACKUP_DST_GROUP,
                    chat_is_channel=False,
                    request_title=True,
                    request_username=True,
                ),
            ),
        ],
        [KeyboardButton(AB_DEFAULT_DEST_TEXT)],
        [KeyboardButton(PICK_CANCEL_TEXT)],
    ]
    return ReplyKeyboardMarkup(
        rows,
        resize_keyboard=True,
        one_time_keyboard=False,
        is_persistent=True,
    )


async def _resolve_shared_chat_core(
    client,
    chat_shared,
) -> tuple[bool, object, int | None, str, str]:
    raw_chat_id = int(getattr(chat_shared, "chat_id", 0) or 0)
    if raw_chat_id == 0:
        return False, None, None, "", "❌ مقصد دریافتی معتبر نبود."

    if not client:
        return False, None, None, "", "⚠️ اکانت سلف‌باتت متصل نیست؛ اول اکانت را وصل کن."

    shared_title = str(getattr(chat_shared, "title", None) or "").strip()
    shared_username = str(getattr(chat_shared, "username", None) or "").strip().lstrip("@")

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
            None,
            "",
            "❌ اکانت سلف‌بات شما در این کانال یا گروه عضو نیست یا به آن دسترسی ندارد.\n"
            "لطفاً مقصدی را انتخاب کنید که سلف‌بات داخل آن عضو و مجاز به ارسال پیام باشد.",
        )

    if is_own_management_bot(entity):
        return False, None, None, "", OWN_BOT_LOOP_ERROR_FA

    target_id = int(utils.get_peer_id(entity))
    target_title = (
        getattr(entity, "title", None)
        or getattr(entity, "first_name", None)
        or shared_title
        or str(target_id)
    )
    return True, entity, target_id, str(target_title)[:255], ""


async def resolve_shared_chat_with_entity(
    client,
    chat_shared,
) -> tuple[bool, object, int | None, str, str]:
    """تبدیل `chat_shared` با کلاینت سلف‌بات همراه با خروجی entity واقعی."""
    return await _resolve_shared_chat_core(client, chat_shared)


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
    client = client_manager.active_clients.get(int(user_id)) or await client_manager.get_client(int(user_id))
    ok, _ent, target_id, target_title, err = await _resolve_shared_chat_core(client, chat_shared)
    return ok, target_id, target_title, err


async def resolve_shared_user_destination(
    client,
    shared_user,
) -> tuple[bool, object, int | None, str, str]:
    """تبدیل و اعتبارسنجی ربات/کاربر انتخاب‌شده از `USERS_SHARED` با کلاینت سلف‌بات."""
    if not client:
        return False, None, None, "", "⚠️ اکانت سلف‌باتت متصل نیست؛ اول اکانت را وصل کن."
    if shared_user is None:
        return False, None, None, "", "❌ ربات یا کاربر دریافتی معتبر نبود."

    if is_own_management_bot(shared_user):
        return False, None, None, "", OWN_BOT_LOOP_ERROR_FA

    raw_uid = int(getattr(shared_user, "user_id", None) or getattr(shared_user, "id", 0) or 0)
    uname = str(getattr(shared_user, "username", None) or "").strip().lstrip("@")
    fname = str(getattr(shared_user, "first_name", None) or "").strip()
    lname = str(getattr(shared_user, "last_name", None) or "").strip()
    shared_name = " ".join(p for p in (fname, lname) if p).strip()

    from telethon import utils
    from plugins.base import resolve_entity_safe

    entity = None
    if uname:
        try:
            entity = await resolve_entity_safe(client, f"@{uname}", logger)
        except Exception as exc:
            logger.debug(f"Shared user resolve by username failed (@{uname}): {type(exc).__name__}")
            entity = None

    if entity is None and raw_uid:
        try:
            entity = await resolve_entity_safe(client, raw_uid, logger)
        except Exception as exc:
            logger.debug(f"Shared user resolve by id failed ({raw_uid}): {type(exc).__name__}")
            entity = None

    if entity is None and raw_uid and callable(getattr(client, "get_dialogs", None)):
        try:
            await client.get_dialogs(limit=100)
            entity = await resolve_entity_safe(client, raw_uid, logger)
        except Exception as exc:
            logger.debug(f"Shared user dialog warm fallback failed ({raw_uid}): {type(exc).__name__}")

    if entity is None:
        return (
            False,
            None,
            None,
            "",
            "❌ ربات یا کاربر انتخاب‌شده در سلف‌بات پیدا نشد.\n"
            "مطمئن شو اکانت سلف‌بات یک بار چت آن ربات را باز کرده یا دارای یوزرنیم عمومی است.",
        )

    if is_own_management_bot(entity):
        return False, None, None, "", OWN_BOT_LOOP_ERROR_FA

    target_id = int(utils.get_peer_id(entity))
    ent_fn = str(getattr(entity, "first_name", None) or "").strip()
    ent_ln = str(getattr(entity, "last_name", None) or "").strip()
    ent_name = " ".join(p for p in (ent_fn, ent_ln) if p).strip()
    target_title = (
        getattr(entity, "title", None)
        or ent_name
        or shared_name
        or (f"@{uname}" if uname else str(target_id))
    )
    return True, entity, target_id, str(target_title)[:255], ""


async def dismiss_reply_picker(
    bot,
    chat_id: int | None,
    text: str = "✖️ انتخاب مقصد بسته شد.",
) -> bool:
    """بستن امن ReplyKeyboard انتخابگر با پیام واقعی ReplyKeyboardRemove()."""
    if bot is None or not chat_id or not callable(getattr(bot, "send_message", None)):
        return False
    try:
        await bot.send_message(
            chat_id=int(chat_id),
            text=text,
            reply_markup=ReplyKeyboardRemove(),
        )
        return True
    except Exception as exc:
        logger.debug(f"dismiss_reply_picker skipped: {type(exc).__name__}")
        return False
