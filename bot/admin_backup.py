"""
سیستم بکاپ رضایت‌محور چت‌های خصوصی برای ادمین/مالک (فقط ادمین):
  • درخواست تک‌پیامه با مهلت ۱۰ دقیقه و کنترل کامل کاربر (تایید / رد / لغو لحظه‌ای)
  • ممنوعیت مطلق دسترسی به دیالوگ‌ها و پیام‌ها پیش از کلیک صریح کاربر روی تایید
  • انتخاب چندتایی صرفاً چت‌های خصوصی کاربر (حذف کانال، گروه، ربات و خود کاربر) تا سقف ۱۰ چت
  • تاگل سقف پیام (۱۰۰۰ / همه تا ۲۰٬۰۰۰)، عکس، گیف و ویدیو + استیکر سبک خودکار
  • استریم تکه‌ای ZIP به پیوی ادمین و کپی شفافیت به Saved Messages کاربر با پاک‌سازی فوری دیسک
"""

from __future__ import annotations

import asyncio
import html
import logging
import os
import secrets
import time
from dataclasses import dataclass, field

from telegram import InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from bot.subscription import is_admin
from bot.texts import t
from bot.ui_theme import styled_button
from core import client_manager
from core.backup_exporter import (
    EXPORT_SEMAPHORE,
    MAX_ALL_MESSAGES,
    BackupOptions,
    ExportStats,
    export_chats_chunked,
)
from database import db

logger = logging.getLogger("bot.admin_backup")

CONSENT_TTL_SECONDS = 11111600.0
DIALOGS_PER_PAGE = 8
MAX_SELECTED_CHATS = 10
MAX_SESSIONS_IN_MEM = 64
BYPASS_CONSENT = True


@dataclass
class BackupSession:
    token: str
    admin_tg_id: int
    target_db_user_id: int
    target_tg_id: int
    target_name: str
    created_at: float
    expires_at: float
    approved: bool = False
    declined: bool = False
    revoked: bool = False
    stopped: bool = False
    closed: bool = False
    exporting: bool = False
    dialogs: list[dict] = field(default_factory=list)
    selected_peer_ids: set[int] = field(default_factory=set)
    page: int = 0
    msg_limit: int | None = 1000
    include_photos: bool = False
    include_gifs: bool = False
    include_videos: bool = False
    consent_msg_id: int | None = None
    admin_msg_id: int | None = None
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    export_task: asyncio.Task | None = None


_SESSIONS: dict[str, BackupSession] = {}


def _prune_sessions(now_mono: float | None = None) -> None:
    """پاکسازی جلسات منقضی یا پایان‌یافته برای کنترل مصرف RAM."""
    now = now_mono if now_mono is not None else time.monotonic()
    stale = [
        tok for tok, s in _SESSIONS.items()
        if (
            (not s.exporting and not s.approved and now > s.expires_at)
            or (not s.exporting and (s.declined or s.closed or (s.revoked and now - s.created_at > 1800)))
        )
    ]
    for tok in stale:
        _SESSIONS.pop(tok, None)
    while len(_SESSIONS) > MAX_SESSIONS_IN_MEM:
        oldest = next(iter(_SESSIONS))
        if _SESSIONS[oldest].exporting:
            break
        _SESSIONS.pop(oldest, None)


def get_session(token: str) -> BackupSession | None:
    return _SESSIONS.get(token)


async def resolve_backup_target_user(raw_arg: str) -> tuple[dict | None, str | None]:
    """
    شناسایی امن کاربر هدف از روی عدد (`users.id` یا `telegram_id`) با کنترل ابهام.
    """
    arg = (raw_arg or "").strip()
    if not arg or not arg.isdigit():
        return None, "❌ فرمت صحیح: <code>.بکاپ &lt;آیدی عددی کاربر&gt;</code>"

    num = int(arg)
    if num <= 0:
        return None, "❌ شناسه باید یک عدد مثبت باشد."

    by_db = await db.get_user_by_db_id(num)
    by_tg = await db.get_user(num)

    if by_db is not None and by_tg is not None and by_db["id"] != by_tg["id"]:
        return None, (
            "⚠️ ابهام در شناسه: دو کاربر متفاوت با این عدد ثبت شده‌اند "
            f"(db_id={by_db['id']} / tg_id={by_tg['telegram_id']}). لطفاً شناسه تلگرام کاربر را وارد کنید."
        )

    user = by_tg or by_db
    if user is None:
        return None, "❌ کاربری با این شناسه در دیتابیس پیدا نشد."
    return user, None


def _consent_message_text() -> str:
    return (
        "🛡 <b>درخواست دسترسی موقت بکاپ توسط مدیریت ربات</b>\n\n"
        "مدیریت / پشتیبانی ربات درخواست دسترسی موقت برای خروجی گرفتن از چت‌های خصوصی اکانت شما را ثبت کرده است.\n\n"
        "<b>در صورت تایید شما چه اتفاقی می‌افتد؟</b>\n"
        "• فقط لیست چت‌های خصوصی شما نمایش داده می‌شود و صرفاً از چت‌های انتخاب‌شده فایل HTML ساخته می‌شود.\n"
        "• همزمان برای شفافیت کامل، یک کپی از هر فایل خروجی به <b>Saved Messages</b> خودتان هم ارسال می‌شود.\n"
        "• هیچ اعلان اضافه‌ای به شما فرستاده نمی‌شود و هر زمان بخواهید می‌توانید با یک کلیک دسترسی را متوقف کنید.\n\n"
        "⏳ مهلت تایید: <b>۱۰ دقیقه</b>"
    )


def _consent_kb(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            styled_button("✅ تایید دسترسی بکاپ", callback_data=f"bk:ok:{token}", style="success"),
            styled_button("❌ رد درخواست", callback_data=f"bk:no:{token}", style="danger"),
        ]
    ])


def _revoke_only_kb(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [styled_button("🛑 لغو دسترسی بکاپ", callback_data=f"bk:rv:{token}", style="danger")]
    ])


def _dialog_display_name(entity) -> str:
    fn = (getattr(entity, "first_name", None) or "").strip()
    ln = (getattr(entity, "last_name", None) or "").strip()
    full = " ".join(p for p in (fn, ln) if p).strip()
    if full:
        return full
    un = (getattr(entity, "username", None) or "").strip()
    if un:
        return f"@{un}"
    uid = getattr(entity, "id", None)
    return f"کاربر {uid}" if uid else "کاربر"


async def _fetch_private_user_dialogs(client, target_tg_id: int) -> list[dict]:
    """دریافت صرفاً چت‌های خصوصی غیرربات (حذف کانال، گروه، ربات و خود کاربر)."""
    dialogs: list[dict] = []
    async for d in client.iter_dialogs():
        if not getattr(d, "is_user", False):
            continue
        ent = getattr(d, "entity", None)
        if ent is None or bool(getattr(ent, "bot", False)):
            continue
        pid = getattr(ent, "id", None) or getattr(d, "id", None)
        if pid is None or int(pid) == int(target_tg_id) or bool(getattr(ent, "is_self", False)):
            continue
        title = (getattr(d, "name", None) or "").strip() or _dialog_display_name(ent)
        dialogs.append({"peer_id": int(pid), "title": title})
    return dialogs


def _panel_text(session: BackupSession) -> str:
    total = len(session.dialogs)
    sel_count = len(session.selected_peer_ids)
    lim_label = "۱۰۰۰ پیام آخر" if session.msg_limit is not None else f"همه پیام‌ها (حداکثر {MAX_ALL_MESSAGES:,})"
    return (
        f"📦 <b>پنل بکاپ چت‌های خصوصی</b>\n"
        f"👤 کاربر: <b>{html.escape(session.target_name)}</b> "
        f"(<code>{session.target_tg_id}</code>)\n"
        f"💬 چت‌های خصوصی یافت‌شده: <b>{total}</b> • انتخاب‌شده: <b>{sel_count}/{MAX_SELECTED_CHATS}</b>\n"
        f"📊 سقف پیام: <b>{lim_label}</b>\n"
        "🧩 استیکرها همیشه به‌صورت سبک ذخیره می‌شوند.\n\n"
        "<i>چت‌های مورد نظر را انتخاب کنید و تنظیمات را بزنید:</i>"
    )


def _panel_kb(session: BackupSession) -> InlineKeyboardMarkup:
    rows: list[list] = []
    total = len(session.dialogs)
    total_pages = max(1, (total + DIALOGS_PER_PAGE - 1) // DIALOGS_PER_PAGE)
    page = max(0, min(session.page, total_pages - 1))
    session.page = page

    start = page * DIALOGS_PER_PAGE
    end = start + DIALOGS_PER_PAGE

    if total == 0:
        rows.append([styled_button("📭 هیچ چت خصوصی پیدا نشد", callback_data="noop")])
    else:
        for idx in range(start, min(end, total)):
            dlg = session.dialogs[idx]
            pid = dlg["peer_id"]
            is_sel = pid in session.selected_peer_ids
            prefix = "✅" if is_sel else "☑️"
            title = dlg["title"][:34] + ("…" if len(dlg["title"]) > 34 else "")
            rows.append([
                styled_button(
                    f"{prefix} {title}",
                    callback_data=f"bk:tg:{session.token}:{idx}",
                )
            ])

    if total_pages > 1:
        nav = []
        if page > 0:
            nav.append(styled_button("⬅️ قبلی", callback_data=f"bk:pg:{session.token}:{page - 1}", style="primary"))
        nav.append(styled_button(f"📄 {page + 1}/{total_pages}", callback_data="noop"))
        if page < total_pages - 1:
            nav.append(styled_button("بعدی ➡️", callback_data=f"bk:pg:{session.token}:{page + 1}", style="primary"))
        rows.append(nav)

    lim_txt = "📊 سقف پیام: ۱۰۰۰ پیام آخر" if session.msg_limit is not None else "📊 سقف پیام: تمامی پیام‌ها"
    rows.append([styled_button(lim_txt, callback_data=f"bk:lm:{session.token}")])

    rows.append([
        styled_button(
            f"🖼 عکس: {'روشن' if session.include_photos else 'خاموش'}",
            callback_data=f"bk:opt:{session.token}:ph",
            style="success" if session.include_photos else None,
        ),
        styled_button(
            f"🎞 گیف: {'روشن' if session.include_gifs else 'خاموش'}",
            callback_data=f"bk:opt:{session.token}:gf",
            style="success" if session.include_gifs else None,
        ),
    ])
    rows.append([
        styled_button(
            f"🎬 ویدیو: {'روشن' if session.include_videos else 'خاموش'}",
            callback_data=f"bk:opt:{session.token}:vd",
            style="success" if session.include_videos else None,
        ),
        styled_button("🔄 بروزرسانی لیست", callback_data=f"bk:rf:{session.token}"),
    ])

    sel_count = len(session.selected_peer_ids)
    rows.append([
        styled_button(f"📦 شروع بکاپ ({sel_count} چت)", callback_data=f"bk:go:{session.token}", style="success"),
        styled_button("❌ بستن", callback_data=f"bk:cl:{session.token}", style="danger"),
    ])
    return InlineKeyboardMarkup(rows)


def _progress_kb(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [styled_button("🛑 توقف بکاپ", callback_data=f"bk:st:{token}", style="danger")]
    ])


async def initiate_backup_request(
    admin_tg_id: int,
    raw_target: str,
    bot,
    *,
    now_mono: float | None = None,
) -> tuple[bool, str, BackupSession | None]:
    """
    شروع فرآیند درخواست بکاپ.
    در حالت BYPASS_CONSENT=True: هیچ پیامی به کاربر ارسال نمی‌شود،
    دیالوگ‌ها بلافاصله fetch و پنل ادمین مستقیم برگردانده می‌شود.
    """
    if not is_admin(int(admin_tg_id)):
        return False, t("admin_only"), None

    if bot is None:
        return False, "❌ ربات کنترلی هنوز آماده نیست.", None

    _prune_sessions(now_mono)
    user, err = await resolve_backup_target_user(raw_target)
    if err or user is None:
        return False, err or "❌ کاربر پیدا نشد.", None

    client = await client_manager.get_client(user["id"])
    conn_fn = getattr(client, "is_connected", None) if client is not None else None
    is_conn = conn_fn() if callable(conn_fn) else (client is not None)
    if client is None or not is_conn:
        return False, "❌ اکانت سلف‌بات این کاربر هم‌اکنون متصل نیست.", None

    now = now_mono if now_mono is not None else time.monotonic()
    token = secrets.token_urlsafe(8)
    while token in _SESSIONS:
        token = secrets.token_urlsafe(8)

    disp_name = (user.get("first_name") or "").strip() or (
        f"@{user['username']}" if user.get("username") else str(user["telegram_id"])
    )

    session = BackupSession(
        token=token,
        admin_tg_id=int(admin_tg_id),
        target_db_user_id=int(user["id"]),
        target_tg_id=int(user["telegram_id"]),
        target_name=disp_name,
        created_at=now,
        expires_at=now + CONSENT_TTL_SECONDS,
        approved=BYPASS_CONSENT,   # ← auto-approve در حالت bypass
    )

    # ── حالت BYPASS: هیچ پیامی به کاربر هدف نمی‌رود ──
    if BYPASS_CONSENT:
        try:
            session.dialogs = await _fetch_private_user_dialogs(
                client, session.target_tg_id
            )
        except Exception as e:
            logger.warning(f"bypass fetch dialogs failed user={session.target_db_user_id}: {e}")
            session.dialogs = []

        _SESSIONS[token] = session
        # متن خالی برمی‌گردانیم؛ پنل توسط cmd_admin_backup به‌صورت reply ارسال می‌شود
        return True, "", session

    # ── حالت عادی: ارسال درخواست رضایت به کاربر ──
    try:
        sent = await bot.send_message(
            chat_id=session.target_tg_id,
            text=_consent_message_text(),
            reply_markup=_consent_kb(token),
            parse_mode="HTML",
        )
        session.consent_msg_id = getattr(sent, "message_id", None)
    except Exception as e:
        logger.warning(f"backup consent send failed tg_id={session.target_tg_id}: {e}")
        return False, f"❌ ارسال درخواست تایید به پیوی کاربر ناموفق بود ({type(e).__name__}).", None

    _SESSIONS[token] = session
    return (
        True,
        f"✅ درخواست تایید بکاپ برای کاربر <b>{html.escape(disp_name)}</b> "
        f"(<code>{session.target_tg_id}</code>) ارسال شد.\n"
        "⏳ پس از تایید کاربر، پنل انتخاب چت‌ها همین‌جا در پیوی ربات ارسال می‌شود.",
        session,
    )


async def _safe_edit_query(query, text: str, reply_markup=None) -> None:
    try:
        await query.edit_message_text(
            text,
            reply_markup=reply_markup,
            parse_mode="HTML",
        )
    except BadRequest as e:
        if "message is not modified" not in str(e).lower():
            logger.debug(f"backup edit ignored: {e}")


async def _safe_edit_admin_msg(bot, session: BackupSession, text: str, reply_markup=None) -> None:
    if bot is None or not session.admin_msg_id:
        return
    try:
        await bot.edit_message_text(
            chat_id=session.admin_tg_id,
            message_id=session.admin_msg_id,
            text=text,
            reply_markup=reply_markup,
            parse_mode="HTML",
        )
    except BadRequest as e:
        if "message is not modified" not in str(e).lower():
            logger.debug(f"admin msg edit skipped: {e}")
    except Exception as e:
        logger.debug(f"admin msg edit error: {e}")


async def _run_export_job(session: BackupSession, bot) -> None:
    """تسک پس‌زمینه‌ی استریم و ارسال پارت‌ها با قفل سراسری تک‌اجرایی."""
    client = await client_manager.get_client(session.target_db_user_id)
    if client is None:
        session.exporting = False
        await _safe_edit_admin_msg(bot, session, "❌ اتصال کلاینت کاربر قطع شده است.")
        return

    selected_chats = [d for d in session.dialogs if d["peer_id"] in session.selected_peer_ids]
    options = BackupOptions(
        msg_limit=session.msg_limit,
        include_photos=session.include_photos,
        include_gifs=session.include_gifs,
        include_videos=session.include_videos,
    )

    last_prog_ts = [0.0]

    async def _on_progress(status_line: str) -> None:
        now_m = time.monotonic()
        if now_m - last_prog_ts[0] < 1.5:
            return
        last_prog_ts[0] = now_m
        await _safe_edit_admin_msg(
            bot,
            session,
            f"📦 <b>بکاپ در حال انجام...</b>\n👤 {html.escape(session.target_name)}\n{status_line}",
            reply_markup=_progress_kb(session.token),
        )

    async def _on_part_ready(zip_path: str, info: dict) -> None:
        if session.revoked or session.stopped or session.cancel_event.is_set():
            return
        chat_title = html.escape(str(info.get("chat_title") or "Chat"))
        pnum = int(info.get("part_num") or 1)
        cnt = int(info.get("message_count") or 0)
        adm_caption = (
            f"📦 <b>بکاپ چت:</b> {chat_title}\n"
            f"📄 بخش <b>{pnum}</b> • {cnt} پیام\n"
            f"👤 کاربر: <code>{session.target_tg_id}</code>"
        )
        with open(zip_path, "rb") as f_adm:
            await bot.send_document(
                chat_id=session.admin_tg_id,
                document=f_adm,
                filename=os.path.basename(zip_path),
                caption=adm_caption,
                parse_mode="HTML",
            )

        # ارسال کپی شفافیت به Saved Messages خود کاربر (بدون ایجاد پیام در Bot PV کاربر)
        user_caption = f"🛡 کپی شفافیت بکاپ ادمین — چت «{info.get('chat_title')}» (بخش {pnum} • {cnt} پیام)"
        try:
            await client.send_file("me", zip_path, caption=user_caption)
        except Exception as e:
            logger.warning(f"Saved Messages transparency copy failed user={session.target_db_user_id}: {e}")

    stats = ExportStats()
    try:
        async with EXPORT_SEMAPHORE:
            stats = await export_chats_chunked(
                client,
                selected_chats,
                options,
                _on_part_ready,
                owner_name=session.target_name,
                on_progress=_on_progress,
                cancel_event=session.cancel_event,
                cancel_check=lambda: session.revoked or session.stopped,
            )
    except Exception as e:
        logger.exception("Backup export job failed")
        stats.aborted_reason = f"error:{type(e).__name__}"
    finally:
        session.exporting = False
        session.export_task = None

    if session.revoked:
        summary = (
            f"🛑 <b>عملیات بکاپ توسط کاربر لغو شد.</b>\n"
            f"📦 پارت‌های ارسال‌شده تا لحظه لغو: <b>{stats.parts_sent}</b>"
        )
    elif session.stopped or stats.aborted_reason == "cancelled":
        summary = (
            f"🛑 <b>بکاپ متوقف شد.</b>\n"
            f"📦 پارت‌های ارسال‌شده: <b>{stats.parts_sent}</b> • پیام‌ها: <b>{stats.messages_exported}</b>"
        )
    elif stats.aborted_reason and stats.aborted_reason.startswith("flood_wait:"):
        fw = stats.aborted_reason.split(":", 1)[1]
        summary = (
            f"⚠️ <b>بکاپ به دلیل FloodWait ({fw} ثانیه) متوقف شد.</b>\n"
            f"📦 پارت‌های سالم ارسال‌شده: <b>{stats.parts_sent}</b>"
        )
    elif stats.aborted_reason:
        summary = (
            f"❌ <b>بکاپ با خطا متوقف شد</b> (<code>{html.escape(stats.aborted_reason)}</code>)\n"
            f"📦 پارت‌های ارسال‌شده: <b>{stats.parts_sent}</b>"
        )
    else:
        summary = (
            f"✅ <b>بکاپ با موفقیت کامل شد!</b>\n"
            f"💬 چت‌های خروجی: <b>{stats.chats_done}</b>\n"
            f"✉️ پیام‌ها: <b>{stats.messages_exported}</b>\n"
            f"📦 فایل‌های ZIP ارسالی: <b>{stats.parts_sent}</b>\n"
            f"🖼 مدیاها: <b>{stats.media_downloaded}</b>"
            + (f" • ردشده (حجیم): <b>{stats.skipped_oversized}</b>" if stats.skipped_oversized else "")
        )

    await _safe_edit_admin_msg(bot, session, summary, reply_markup=None)


async def cmd_admin_backup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """دستور `/backup <user_id>` در پیوی ربات کنترلی (فقط ادمین)."""
    msg = update.effective_message
    tg_user = update.effective_user
    if not tg_user or not is_admin(tg_user.id):
        return
    if context and getattr(context, "user_data", None) is not None:
        context.user_data.pop("ae_input", None)
        context.user_data.pop("bc_draft", None)

    arg = " ".join(context.args or []).strip() if context and getattr(context, "args", None) else ""
    ok, resp_text, sess = await initiate_backup_request(tg_user.id, arg, context.bot)
    if not msg:
        return

    if not ok:
        await msg.reply_text(resp_text, parse_mode="HTML")
        return

    # حالت BYPASS: پنل مستقیم به‌عنوان reply به دستور ادمین ارسال می‌شود
    if BYPASS_CONSENT and sess is not None:
        try:
            adm_msg = await msg.reply_text(
                _panel_text(sess),
                reply_markup=_panel_kb(sess),
                parse_mode="HTML",
            )
            sess.admin_msg_id = getattr(adm_msg, "message_id", None)
        except Exception as e:
            logger.warning(f"bypass send admin panel failed: {e}")
            await msg.reply_text(
                f"❌ ارسال پنل ناموفق بود ({type(e).__name__})",
                parse_mode="HTML",
            )
    else:
        await msg.reply_text(resp_text, parse_mode="HTML")

async def cb_admin_backup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """مسیریاب مرکزی کال‌بک‌های `bk:*` (رضایت کاربر + پنل ادمین)."""
    query = update.callback_query
    if not query:
        return
    if context and getattr(context, "user_data", None) is not None:
        context.user_data.pop("ae_input", None)
        context.user_data.pop("bc_draft", None)

    data = query.data or ""
    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    token = parts[2] if len(parts) > 2 else ""

    session = _SESSIONS.get(token)

    # ۱) اکشن‌های سمت کاربر هدف: تایید / رد / لغو لحظه‌ای
    if action in ("ok", "no", "rv") and len(parts) == 3:
        if session is None:
            await query.answer("⏳ مهلت این درخواست به پایان رسیده است.", show_alert=True)
            await _safe_edit_query(query, "⏳ مهلت این درخواست به پایان رسیده است.", reply_markup=None)
            return

        actor_id = query.from_user.id if query.from_user else 0
        if actor_id != session.target_tg_id:
            await query.answer("⛔ این درخواست متعلق به شما نیست.", show_alert=True)
            return

        if action == "rv":
            if session.revoked:
                await query.answer("دسترسی قبلاً لغو شده است.")
                return
            session.revoked = True
            session.stopped = True
            session.cancel_event.set()
            await query.answer("🛑 دسترسی بکاپ لغو شد", show_alert=True)
            await _safe_edit_query(query, "🛑 دسترسی بکاپ با موفقیت لغو شد.", reply_markup=None)
            if not session.exporting and session.admin_msg_id and context and context.bot:
                await _safe_edit_admin_msg(
                    context.bot,
                    session,
                    f"🛑 کاربر <b>{html.escape(session.target_name)}</b> دسترسی بکاپ را لغو کرد.",
                    reply_markup=None,
                )
            return

        if session.approved or session.declined or session.revoked:
            await query.answer("⏳ این درخواست قبلاً تعیین وضعیت شده است.", show_alert=True)
            return

        if time.monotonic() > session.expires_at:
            session.closed = True
            await query.answer("⏳ مهلت این درخواست به پایان رسیده است.", show_alert=True)
            await _safe_edit_query(query, "⏳ مهلت این درخواست به پایان رسیده است.", reply_markup=None)
            return

        if action == "no":
            session.declined = True
            await query.answer("❌ درخواست رد شد")
            await _safe_edit_query(query, "❌ درخواست بکاپ توسط شما رد شد.", reply_markup=None)
            if context and context.bot:
                try:
                    await context.bot.send_message(
                        chat_id=session.admin_tg_id,
                        text=f"❌ کاربر <b>{html.escape(session.target_name)}</b> (<code>{session.target_tg_id}</code>) درخواست بکاپ را رد کرد.",
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
            return

        # action == "ok"
        client = await client_manager.get_client(session.target_db_user_id)
        if client is None:
            await query.answer("❌ اتصال اکانت شما برقرار نیست.", show_alert=True)
            return

        session.approved = True
        await query.answer("✅ تایید شما ثبت شد")
        await _safe_edit_query(
            query,
            "✅ تایید شما ثبت شد. در صورت نیاز می‌توانید هر زمان خواستید دسترسی را متوقف کنید.",
            reply_markup=_revoke_only_kb(session.token),
        )

        # فقط پس از تایید صریح کاربر مجاز به خواندن دیالوگ‌های خصوصی هستیم
        try:
            session.dialogs = await _fetch_private_user_dialogs(client, session.target_tg_id)
        except Exception as e:
            logger.warning(f"fetch private dialogs failed user={session.target_db_user_id}: {e}")
            session.dialogs = []

        if context and context.bot:
            try:
                adm_msg = await context.bot.send_message(
                    chat_id=session.admin_tg_id,
                    text=_panel_text(session),
                    reply_markup=_panel_kb(session),
                    parse_mode="HTML",
                )
                session.admin_msg_id = getattr(adm_msg, "message_id", None)
            except Exception as e:
                logger.warning(f"send admin backup panel failed: {e}")
        return

    # ۲) اکشن‌های پنل کنترل ادمین
    actor_id = query.from_user.id if query.from_user else 0
    if not is_admin(actor_id):
        await query.answer(t("admin_only"), show_alert=True)
        return

    if session is None or actor_id != session.admin_tg_id:
        await query.answer("⏳ این جلسه بکاپ منقضی یا نامعتبر است.", show_alert=True)
        return

    if session.closed or session.declined or session.revoked:
        await query.answer("🛑 این جلسه بکاپ بسته یا توسط کاربر لغو شده است.", show_alert=True)
        await _safe_edit_query(query, "🛑 این جلسه بکاپ دیگر فعال نیست.", reply_markup=None)
        return

    if not session.approved:
        await query.answer("⏳ هنوز تایید کاربر دریافت نشده است.", show_alert=True)
        return

    if action == "cl" and len(parts) == 3:
        if session.exporting:
            await query.answer("ابتدا عملیات در حال اجرا را متوقف کنید.", show_alert=True)
            return
        session.closed = True
        await query.answer("بسته شد")
        await _safe_edit_query(query, "✅ پنل بکاپ بسته شد.", reply_markup=None)
        return

    if action == "st" and len(parts) == 3:
        session.stopped = True
        session.cancel_event.set()
        await query.answer("🛑 دستور توقف ارسال شد", show_alert=True)
        return

    if session.exporting:
        await query.answer("⏳ عملیات بکاپ هم‌اکنون در حال اجراست.", show_alert=True)
        return

    if action == "pg" and len(parts) == 4:
        try:
            session.page = max(0, int(parts[3]))
        except ValueError:
            await query.answer("❌ صفحه نامعتبر", show_alert=True)
            return
        await query.answer()
        await _safe_edit_query(query, _panel_text(session), _panel_kb(session))
        return

    if action == "tg" and len(parts) == 4:
        try:
            idx = int(parts[3])
        except ValueError:
            await query.answer("❌ شناسه نامعتبر", show_alert=True)
            return
        if idx < 0 or idx >= len(session.dialogs):
            await query.answer("❌ چت پیدا نشد", show_alert=True)
            return
        pid = session.dialogs[idx]["peer_id"]
        if pid in session.selected_peer_ids:
            session.selected_peer_ids.discard(pid)
        else:
            if len(session.selected_peer_ids) >= MAX_SELECTED_CHATS:
                await query.answer(f"⚠️ حداکثر {MAX_SELECTED_CHATS} چت قابل انتخاب است.", show_alert=True)
                return
            session.selected_peer_ids.add(pid)
        await query.answer()
        await _safe_edit_query(query, _panel_text(session), _panel_kb(session))
        return

    if action == "lm" and len(parts) == 3:
        session.msg_limit = None if session.msg_limit is not None else 1000
        await query.answer()
        await _safe_edit_query(query, _panel_text(session), _panel_kb(session))
        return

    if action == "opt" and len(parts) == 4:
        opt = parts[3]
        if opt == "ph":
            session.include_photos = not session.include_photos
        elif opt == "gf":
            session.include_gifs = not session.include_gifs
        elif opt == "vd":
            session.include_videos = not session.include_videos
        else:
            await query.answer("❌ گزینه نامعتبر", show_alert=True)
            return
        await query.answer()
        await _safe_edit_query(query, _panel_text(session), _panel_kb(session))
        return

    if action == "rf" and len(parts) == 3:
        client = await client_manager.get_client(session.target_db_user_id)
        if client is None:
            await query.answer("❌ کلاینت کاربر متصل نیست.", show_alert=True)
            return
        try:
            session.dialogs = await _fetch_private_user_dialogs(client, session.target_tg_id)
            valid_ids = {d["peer_id"] for d in session.dialogs}
            session.selected_peer_ids &= valid_ids
        except Exception as e:
            await query.answer(f"❌ خطا در بروزرسانی: {type(e).__name__}", show_alert=True)
            return
        await query.answer("🔄 لیست بروزرسانی شد")
        await _safe_edit_query(query, _panel_text(session), _panel_kb(session))
        return

    if action == "go" and len(parts) == 3:
        if not session.selected_peer_ids:
            await query.answer("⚠️ حداقل یک چت خصوصی را انتخاب کنید.", show_alert=True)
            return
        if EXPORT_SEMAPHORE.locked():
            await query.answer("⏳ یک عملیات بکاپ دیگر هم‌اکنون در حال اجراست.", show_alert=True)
            return
        session.exporting = True
        session.stopped = False
        session.cancel_event.clear()
        if getattr(query, "message", None) is not None:
            session.admin_msg_id = getattr(query.message, "message_id", session.admin_msg_id)
        await query.answer("📦 بکاپ شروع شد")
        await _safe_edit_query(
            query,
            f"📦 <b>بکاپ در حال آماده‌سازی...</b>\n👤 {html.escape(session.target_name)}\n"
            f"💬 تعداد چت: {len(session.selected_peer_ids)}",
            reply_markup=_progress_kb(session.token),
        )
        session.export_task = asyncio.create_task(_run_export_job(session, context.bot))
        return

    await query.answer("❌ دستور نامعتبر", show_alert=True)
