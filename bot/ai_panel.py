"""
پنل «🧠 هوش مصنوعی» در پیوی ربات کنترلی.

اینجا جای شخصیت‌نویسی است: پرسونا را می‌نویسی/ویرایش می‌کنی، مود و سطح
آزادی بیان را می‌چینی، حافظه‌ی هر مخاطب را می‌بینی و فکت‌ها را تأیید یا
حذف می‌کنی. پیش‌نویس‌های پاسخ هم از همین‌جا (دکمه‌دار) تأیید می‌شوند.
"""

import html
import logging

from telegram import InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from bot.ui_theme import styled_button

from core.error_messages import humanize_error, humanize_toast
from core.version import code_version
from database import db
from plugins import ai_engine as E
from plugins.ai_reply import drop_draft, get_draft

logger = logging.getLogger("bot.ai_panel")


def _esc(text) -> str:
    return html.escape(str(text or ""))


def ai_menu_kb(enabled: bool = True, draft_only: bool = True,
               emoji_level: int = 1, all_private: bool = False,
               quiet: str = "", fallback: bool = False,
               idle: int = 90, is_admin: bool = False) -> InlineKeyboardMarkup:
    send_label = ("📤 حالت ارسال: پیشنهاد به من" if draft_only
                  else "📤 حالت ارسال: خودکار ⚡")
    quiet_label = ("😴 ساعت سکوت: خاموش" if not quiet
                   else f"😴 ساعت سکوت: {quiet}")
    fb_label = ("🚨 پاسخ جانشین: روشن" if fallback
                else "🚨 پاسخ جانشین: خاموش")
    idle_len = "خاموش" if not idle else f"{idle} ثانیه"
    contacts_row = [styled_button("👥 مخاطبین و حافظه", callback_data="ai:contacts")]
    if is_admin:
        contacts_row.append(styled_button("🔑 سرویس‌ها", callback_data="ai:providers"))
    bottom_row = [styled_button("🧪 تست پاسخ", callback_data="ai:test")]
    if is_admin:
        bottom_row.append(styled_button("🔍 عیب‌یابی", callback_data="ai:diag"))
    bottom_row.append(styled_button("🔄 بازخوانی", callback_data="ai:menu", style="primary"))
    return InlineKeyboardMarkup([
        [styled_button("✍️ شخصیت من (پرسونا)", callback_data="ai:persona", style="primary")],
        [styled_button("🎭 مود", callback_data="ai:modes"),
         styled_button("🌡 سطح آزادی بیان", callback_data="ai:tones")],
        [styled_button(f"😊 ایموجی ({emoji_level})", callback_data="ai:emoji"),
         styled_button(send_label, callback_data="ai:draft", style="success" if not draft_only else None)],
        [styled_button(
            f"🌍 همه‌ی پیوی‌ها: {'روشن' if all_private else 'خاموش'}",
            callback_data="ai:allpvt",
            style="success" if all_private else None),
         styled_button(quiet_label, callback_data="ai:quiet", style="success" if quiet else None)],
        [styled_button(fb_label, callback_data="ai:fallback", style="success" if fallback else None),
         styled_button(f"✋ مکث پیش‌فرض: {idle_len}", callback_data="ai:idle_global")],
        contacts_row,
        bottom_row,
        [styled_button("⬅️ بازگشت به منوی ربات", callback_data="back_main")],
    ])


def emoji_kb(current: int, allowed: str = "") -> InlineKeyboardMarkup:
    rows = []
    for lvl, label in E.EMOJI_LEVELS.items():
        short = label.split("—")[0].strip()
        rows.append([styled_button(
            ("✅ " if lvl == current else "") + f"{lvl} — {short}",
            callback_data=f"ai:setemoji:{lvl}",
            style="success" if lvl == current else None,
        )])
    if allowed:
        rows.append([styled_button("🗑 برداشتن محدودیت ایموجی‌ها",
                                   callback_data="ai:setemoji:allow_clear", style="danger")])
    rows.append([styled_button("⬅️ بازگشت", callback_data="ai:menu")])
    return InlineKeyboardMarkup(rows)


def build_emoji_text(cfg: dict) -> str:
    cur = E.norm_emoji_level(cfg.get("emoji_level"), 1)
    allow = (cfg.get("allowed_emojis") or "").strip()
    lines = [
        "😊 <b>ایموجی</b>\n",
        f"سطح فعلی: <b>{cur}</b> — {_esc(E.EMOJI_LEVELS[cur])}\n",
    ]
    if allow:
        lines.append(f"فقط این ایموجی‌ها مجازند: {_esc(allow)}")
    else:
        lines.append("ایموجی‌های مجاز: هر ایموجی (فقط سطح بالا اعمال می‌شود)")
    lines.append(
        "\n<b>سطح‌ها:</b>\n"
        + "\n".join(f"<code>{k}</code> — {_esc(v)}" for k, v in E.EMOJI_LEVELS.items())
        + "\n\n💡 برای اینکه فقط از ایموجی‌های <b>خودت</b> استفاده کنم، لیست را "
          "در چت بفرست:\n<code>.تنظیم ایموجی 😂❤️🙏</code>\n"
          "(هر ایموجی خارج از لیست و همچنین ایموجی‌های اضافه، خودکار حذف می‌شوند)"
    )
    return "\n".join(lines)


def modes_kb(current: str) -> InlineKeyboardMarkup:
    """
    همه‌ی مودهای موتور (E.MODES) — دستی لیست نمی‌کنیم تا مود جدید جا نماند
    (قبلاً «دلگیر» در موتور بود ولی در پنل نبود).
    """
    names = list(E.MODES)
    rows = []
    for i in range(0, len(names), 3):
        rows.append([
            styled_button(
                ("✅ " if m == current else "") + m,
                callback_data=f"ai:mode:{m}",
                style="success" if m == current else None,
            )
            for m in names[i:i + 3]
        ])
    rows.append([styled_button("⬅️ بازگشت", callback_data="ai:menu")])
    return InlineKeyboardMarkup(rows)


def build_modes_text(cfg: dict) -> str:
    cur = E.norm_mode(cfg.get("mode", "عادی")) or "عادی"
    lines = [f"🎭 <b>مود</b>\n", f"مود فعلی: <b>{_esc(cur)}</b>\n"]
    for name, info in E.MODES.items():
        mark = "✅ " if name == cur else ""
        lines.append(f"{mark}<b>{_esc(name)}</b> — {_esc(info['desc'])}")
    lines.append(
        "\n💡 مود لحن و طول پاسخ‌ها را عوض می‌کند و روی همه‌ی چت‌ها اعمال می‌شود.\n"
        "با دستور هم می‌شود: <code>.تنظیم مود ناراحت</code> / <code>.تنظیم مود خشمگین</code>")
    return "\n".join(lines)


def tones_kb(current: int) -> InlineKeyboardMarkup:
    rows = []
    for lvl, label in E.TONE_LABELS.items():
        short = label.split("—")[0].strip()
        rows.append([styled_button(
            ("✅ " if lvl == current else "") + f"{lvl} — {short}",
            callback_data=f"ai:tone:{lvl}",
            style="success" if lvl == current else None,
        )])
    rows.append([styled_button("⬅️ بازگشت", callback_data="ai:menu")])
    return InlineKeyboardMarkup(rows)


def contacts_kb(contacts: list[dict]) -> InlineKeyboardMarkup:
    rows = []
    for c in contacts[:20]:
        raw = (c.get("name") or "").strip()
        # اگر نام ذخیره‌شده همان id عددی بود، یعنی اسم واقعی نداریم
        name = raw if raw and not raw.lstrip("-").isdigit() else f"بدون نام ({c['target_id']})"
        flags = ("⚡" if c.get("auto_mode") else "👤") + ("🟢" if c.get("enabled", True) else "🔴")
        # مکث اختصاصی این مخاطب (اگر دارد) روی دکمه دیده شود
        try:
            own_idle = int(c.get("idle_seconds", -1))
        except (TypeError, ValueError):
            own_idle = -1
        idle_badge = "" if own_idle < 0 else (" ✋بیمکث" if own_idle == 0 else f" ✋{own_idle}ث")
        rows.append([styled_button(
            f"{flags} {name} ({c['msgs']}پیام/{c['facts']}فکت){idle_badge}",
            callback_data=f"ai:chat:{c['target_id']}",
        )])
    rows.append([styled_button("⬅️ بازگشت", callback_data="ai:menu")])
    return InlineKeyboardMarkup(rows)


async def render_chat_page(q, user_id: int, target: int, cfg: dict) -> None:
    """صفحه‌ی یک مخاطب: جایگاه، ارسال، مکث و حافظه (هم برای نمایش هم بعد از تغییر)"""
    prof = await db.get_ai_profile(user_id, target) or {}
    counts = await db.count_ai_memory(user_id, target)
    rel = E.RELATIONSHIPS.get(prof.get("relationship", "familiar"), {})
    name = prof.get("target_name") or str(target)
    own_idle = prof.get("idle_seconds")
    try:
        own_idle = int(own_idle) if own_idle is not None else -1
    except (TypeError, ValueError):
        own_idle = -1
    default_idle = int(cfg.get("owner_idle_seconds", 90) or 0)
    if own_idle >= 0:
        idle_txt = ("خاموش (اختصاصی)" if own_idle == 0
                    else f"{own_idle} ثانیه (اختصاصی)")
    else:
        idle_txt = ("خاموش (پیش‌فرض کلی)" if default_idle == 0
                    else f"{default_idle} ثانیه (پیش‌فرض کلی)")
    await q.edit_message_text(
        f"👤 <b>{_esc(name)}</b>\n\n"
        f"جایگاه: <b>{_esc(rel.get('label', '—'))}</b>\n"
        f"صمیمیت: {prof.get('intimacy', '—')}/۵\n"
        f"ارسال: {'⚡ خودکار' if prof.get('auto_mode') else '👤 پیشنهاد به من'}\n"
        f"✋ مکث بعد از پیام خودم: {_esc(idle_txt)}\n"
        f"حافظه: {counts['msg']} پیام · {counts['note']} خلاصه · {counts['fact']} فکت",
        reply_markup=chat_kb(
            target,
            idle=("خاموش" if own_idle == 0 else str(own_idle)) if own_idle >= 0 else ""),
        parse_mode="HTML")


def chat_kb(target_id: int, idle: str = "") -> InlineKeyboardMarkup:
    idle_label = f"✋ مکث: {idle}" if idle else "✋ مکث این مخاطب"
    return InlineKeyboardMarkup([
        [styled_button("📌 فکت‌ها", callback_data=f"ai:facts:{target_id}"),
         styled_button("📝 خلاصه‌ها", callback_data=f"ai:notes:{target_id}")],
        [styled_button("🔀 جایگاه", callback_data=f"ai:rel:{target_id}"),
         styled_button("⚡ خودکار/دستی", callback_data=f"ai:auto:{target_id}")],
        [styled_button(idle_label, callback_data=f"ai:idle:{target_id}")],
        [styled_button("🗑 پاک کردن حافظه", callback_data=f"ai:wipe:{target_id}", style="danger")],
        [styled_button("📛 نام این مخاطب", callback_data=f"ai:editname:{target_id}")],
        [styled_button("⬅️ بازگشت", callback_data="ai:contacts")],
    ])


def relationship_kb(target_id: int) -> InlineKeyboardMarkup:
    rows, row = [], []
    for key, rel in E.RELATIONSHIPS.items():
        row.append(styled_button(rel["label"], callback_data=f"ai:setrel:{target_id}:{key}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([styled_button("⬅️ بازگشت", callback_data=f"ai:chat:{target_id}")])
    return InlineKeyboardMarkup(rows)


# ═══════════ نمایش ═══════════

async def _ai_config(user_id: int) -> dict:
    """تنظیمات فعلی AI از دیتابیس (پرسونا/مود/سطح)"""
    from plugins.ai_reply import DEFAULT_CONFIG
    cfg = dict(DEFAULT_CONFIG)
    rows = await db.get_features(user_id)
    for f in rows:
        if f["feature_name"] == "ai_reply":
            stored = f.get("config_json") or {}
            if isinstance(stored, str):
                import json
                try:
                    stored = json.loads(stored)
                except Exception:
                    stored = {}
            cfg.update({k: v for k, v in stored.items() if v is not None})
    return cfg


async def _save_ai_config(user_id: int, changes: dict) -> dict:
    """
    تنظیمات AI را در دیتابیس ذخیره می‌کند (پرسونا/مود/سطح/ایموجی/حالت ارسال).
    لیست ایموجی‌های مجاز به‌صورت رشته ذخیره می‌شود تا با JSON سازگار بماند.
    """
    cfg = await _ai_config(user_id)
    cfg.update(changes)
    await db.set_feature(user_id, "ai_reply", True, cfg)
    return cfg


async def show_ai_menu(update: Update, context: ContextTypes.DEFAULT_TYPE,
                       user_id: int, edit: bool = True):
    cfg = await _ai_config(user_id)
    persona = (cfg.get("persona") or "").strip()
    persona_show = (persona[:200] + "…") if len(persona) > 200 else (persona or "— خالی —")
    mode = cfg.get("mode", "عادی")
    tone = int(cfg.get("tone_level", 2))
    emoji_lvl = E.norm_emoji_level(cfg.get("emoji_level"), 1)
    allow = (cfg.get("allowed_emojis") or "").strip()
    chats = await db.list_ai_chats(user_id)
    draft_only = bool(cfg.get("draft_only", True))
    draft = "پیشنهاد به من (اول تأیید می‌کنی)" if draft_only else "خودکار ⚡ (خودم می‌فرستم)"

    from bot.subscription import is_admin as is_admin_id
    _eff_u = getattr(update, "effective_user", None) or getattr(getattr(update, "callback_query", None), "from_user", None)
    adm = is_admin_id(getattr(_eff_u, "id", 0))
    ver_line = f"\n\n📦 نسخه‌ی کد: <code>{_esc(code_version())}</code>" if adm else ""
    text = (
        "🧠 <b>پاسخ هوشمند (AI)</b>\n\n"
        "اینجا لحن و شخصیت من را می‌نویسی تا وقتی جواب می‌دهم، شبیه خودم باشم.\n\n"
        f"✍️ <b>شخصیت:</b> {_esc(persona_show)}\n"
        f"🎭 <b>مود:</b> {_esc(mode)}\n"
        f"🌡 <b>سطح آزادی بیان:</b> {tone} — {_esc(E.TONE_LABELS.get(tone, ''))}\n"
        f"😊 <b>ایموجی:</b> {emoji_lvl} — {_esc(E.EMOJI_LEVELS[emoji_lvl])}"
        + (f" · فقط: {_esc(allow)}" if allow else "") + "\n"
        f"📤 <b>حالت ارسال:</b> {_esc(draft)}\n"
        f"🌍 <b>همه‌ی پیوی‌ها:</b> {'روشن' if cfg.get('all_private') else 'خاموش'}\n"
        f"✋ <b>مکث پیش‌فرض (همه):</b> {_esc(('خاموش' if not int(cfg.get('owner_idle_seconds', 90) or 0) else str(int(cfg.get('owner_idle_seconds', 90) or 0)) + ' ثانیه'))} "
        f"(هر مخاطب می‌تواند جدا داشته باشد — از «👥 مخاطبین»)\n"
        f"🚦 <b>سقف این چت:</b> {_esc(str(cfg.get('rpm', 20)) + '/' + str(cfg.get('rph', 240)) + '/' + str(cfg.get('rpd', 1500)))}\n"
        f"🚨 <b>پاسخ جانشین:</b> {'روشن (بدون سرویس هم می‌فرستد)' if cfg.get('fallback_replies') else 'خاموش (اگر سرویس خطا داد چیزی نمی‌فرستد)'}\n"
        f"😴 <b>ساعت سکوت:</b> {_esc(cfg.get('quiet_hours') or 'خاموش')} "
        f"(به وقت {_esc(cfg.get('timezone') or 'سرور')})\n"
        f"👥 <b>مخاطبین:</b> {len(chats)}\n\n"
        "💡 برای فعال کردن در یک چت، از خود سلف‌بات <code>.ai روشن</code> را بفرست"
        " یا «🌍 همه‌ی پیوی‌ها» را روشن کن.\n"
        f"💡 سؤال «چرا جواب نمی‌دهد؟» → <code>.ai چرا</code>{ver_line}"
    )
    kb = ai_menu_kb(draft_only=draft_only, emoji_level=emoji_lvl,
                    all_private=bool(cfg.get("all_private")),
                    quiet=str(cfg.get("quiet_hours") or ""),
                    fallback=bool(cfg.get("fallback_replies")),
                    idle=int(cfg.get("owner_idle_seconds", 90) or 0),
                    is_admin=adm)
    if edit and update.callback_query:
        await update.callback_query.edit_message_text(text, reply_markup=kb, parse_mode="HTML")
    else:
        await update.effective_chat.send_message(text, reply_markup=kb, parse_mode="HTML")


def build_diag_text(cfg: dict | None = None) -> str:
    """
    متن «🔍 عیب‌یابی» — نشان می‌دهد هر سرویس چه آدرس/مدل/کلیدی دارد و
    آخرین خطایش چه بوده. بدون این، کاربر فقط «جوابی نیامد» را می‌دید.
    """
    from core import ai_providers
    providers = ai_providers.load_providers(cfg)
    lines = ["🔍 <b>عیب‌یابی سرویس‌های AI</b>\n"]
    if not providers:
        lines.append("هیچ سرویسی تنظیم نشده. در <code>.env</code> مقدارهای "
                     "<code>AI_BASE_URL</code> / <code>AI_API_KEY</code> / "
                     "<code>AI_MODEL</code> را پر کن.")
        return "\n".join(lines)

    src = {"config": "تنظیمات دیتابیس", "env-json": "متغیر AI_PROVIDERS در .env",
           "env": "متغیرهای .env"}.get(ai_providers.PROVIDER_SOURCE, "—")
    lines.append(f"منبع تنظیمات: {_esc(src)}\n")
    for p in providers:
        ok_url = ai_providers.looks_like_url(p.base_url)
        lines.append(f"• <b>{_esc(p.name)}</b> ({_esc(p.kind)})")
        lines.append(f"   آدرس: <code>{_esc(p.base_url or '—')}</code> "
                     f"{'✅' if ok_url else '❌ نامعتبر!'}")
        lines.append(f"   مدل: <code>{_esc(p.model or '—')}</code>")
        if p.keys:
            lines.append(f"   کلید: <code>{_esc(ai_providers.mask_key(p.keys[0]))}</code>")
        else:
            lines.append("   کلید: ➖ ندارد (برای سرویس محلی طبیعی است)")
        seen = set()
        candidates = [p.last_error] + list(reversed(ai_providers.error_history(p.name)))
        for err in candidates:
            if err and err not in seen:
                seen.add(err)
                lines.append(f"   ⚠️ {_esc(err)}")
                if len(seen) >= 2:      # فقط دو خطای آخر برای خوانا ماندن
                    break
        if not seen and p.blocked:
            lines.append("   🔴 در کول‌داون (چند دقیقه صبر کن)")
    lines.append("\n💡 آدرس باید فقط <code>https://…</code> باشد؛ اگر از چت "
                 "کپی شده و براکت/پرانتز دارد، دوباره بنویس.")
    lines.append("💡 تست دقیق روی سرور: <code>python tools/ai_check.py</code>")
    return "\n".join(lines)


async def cb_ai(update: Update, context: ContextTypes.DEFAULT_TYPE,
                user_id: int) -> bool:
    """
    مدیریت همه‌ی دکمه‌های ai:*
    خروجی: True اگر مدیریت شد (تا هندلرهای دیگر ادامه ندهند)
    """
    q = update.callback_query
    data = q.data or ""
    if not data.startswith("ai:"):
        return False

    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else "menu"
    arg = parts[2] if len(parts) > 2 else ""

    from core import entitlements
    if not await entitlements.is_feature_allowed(user_id, "ai_reply"):
        if context and getattr(context, "user_data", None) is not None:
            for k in (
                "awaiting_ai_persona",
                "awaiting_ai_draft_edit",
                "awaiting_ai_fact_edit",
                "awaiting_ai_contact_name",
            ):
                context.user_data.pop(k, None)
        await q.answer("⛔ این بخش در دسترس نیست.", show_alert=True)
        try:
            from bot.handlers import main_kb_for_user
            from bot.texts import t
            tg_id = update.effective_user.id if update.effective_user else 0
            name = (update.effective_user.first_name if update.effective_user else None) or "کاربر"
            session = await db.get_session(user_id)
            await q.edit_message_text(
                t("welcome", name=name),
                reply_markup=await main_kb_for_user(
                    tg_id, session is not None, db_user_id=user_id
                ),
            )
        except Exception:
            pass
        return True

    cfg = await _ai_config(user_id)

    from plugins.ai_reply import DEFAULT_CONFIG
    import json

    async def save(**changes):
        cfg.update(changes)
        await db.set_feature(user_id, "ai_reply", True, cfg)

    # ── منو ──
    if action == "menu":
        await show_ai_menu(update, context, user_id)
        await q.answer()
        return True

    # ── شخصیت ──
    if action == "persona":
        context.user_data["awaiting_ai_persona"] = True
        await q.edit_message_text(
            "✍️ <b>شخصیت من</b>\n\n"
            "همه‌چیز درباره‌ی خودت را بنویس: چطور حرف می‌زنی، چه کلمه‌هایی استفاده می‌کنی، "
            "شوخ هستی یا کم‌حرف، اهل ایموجی هستی یا نه، تیکه‌های همیشگی‌ات، "
            "شغلت، سن، شهر — هرچه بیشتر، جواب‌ها شبیه‌تر.\n\n"
            "مثال:\n<i>من ۲۸ ساله، کم‌حرف، جواب‌هام کوتاهه، فحش رکیک می‌دم، "
            "اهل ایموجی نیستم، شکسته می‌نویسم و «بابا» زیاد می‌گم.</i>\n\n"
            "📝 متن را همین‌جا بفرست یا /cancel بزن.",
            parse_mode="HTML",
        )
        await q.answer()
        return True

    # ── مودها ──
    if action == "modes":
        await q.edit_message_text(
            build_modes_text(cfg),
            reply_markup=modes_kb(E.norm_mode(cfg.get("mode", "عادی")) or "عادی"),
            parse_mode="HTML")
        await q.answer()
        return True
    if action == "mode":
        if not E.norm_mode(arg):
            await q.answer("مود ناشناس", show_alert=True)
            return True
        await save(mode=arg)
        await q.answer(f"مود شد {arg}")
        await q.edit_message_text(
            f"🎭 <b>مود:</b> {_esc(arg)} — {_esc(E.MODES.get(arg, {}).get('desc', ''))}",
            reply_markup=modes_kb(arg), parse_mode="HTML")
        return True

    # ── سطح آزادی بیان ──
    if action == "tones":
        tone = int(cfg.get("tone_level", 2))
        await q.edit_message_text(
            "🌡 <b>سطح آزادی بیان</b>\n\nهرچه بالاتر، راحت‌تر و رکیک‌تر:\n"
            "• ۰ مسالمت‌آمیز • ۱ شوخی خودی • ۲ رکیک • ۳ بی‌سقف\n\n"
            f"<i>سطح فعلی: {tone}</i>",
            reply_markup=tones_kb(tone), parse_mode="HTML")
        await q.answer()
        return True
    if action == "tone":
        try:
            lvl = int(arg)
        except ValueError:
            lvl = 2
        await save(tone_level=lvl)
        await q.answer(f"سطح {lvl}")
        await q.edit_message_text(
            f"🌡 <b>سطح {lvl}</b> — {_esc(E.TONE_LABELS.get(lvl, ''))}",
            reply_markup=tones_kb(lvl), parse_mode="HTML")
        return True

    # ── مخاطبین ──
    if action == "contacts":
        chats = await db.list_ai_chats(user_id)
        if not chats:
            from bot.subscription import is_admin as is_admin_id
            adm = is_admin_id(getattr(getattr(q, "from_user", None), "id", 0))
            await q.edit_message_text(
                "👥 هنوز هیچ مخاطبی حافظه ندارد.\n\n"
                "از خود سلف‌بات در چت طرف <code>.ai روشن</code> بفرست.",
                reply_markup=ai_menu_kb(is_admin=adm), parse_mode="HTML")
        else:
            await q.edit_message_text("👥 <b>مخاطبین</b> — یکی را انتخاب کن:",
                                      reply_markup=contacts_kb(chats), parse_mode="HTML")
        await q.answer()
        return True

    if action == "chat":
        await render_chat_page(q, user_id, int(arg), cfg)
        await q.answer()
        return True

    # مکث اختصاصی همین مخاطب: پیش‌فرض کلی → ۹۰ → ۳۰ → ۱۵ → ۰ → برگشت
    if action == "idle":
        target = int(arg)
        prof = await db.get_ai_profile(user_id, target) or {}
        own = prof.get("idle_seconds")
        try:
            own = int(own) if own is not None else -1
        except (TypeError, ValueError):
            own = -1
        default_idle = int(cfg.get("owner_idle_seconds", 90) or 0)
        cur = own if own >= 0 else default_idle
        cycle = [90, 60, 30, 15, 5, 0]
        nxt = cycle[(cycle.index(cur) + 1) % len(cycle)] if cur in cycle else 90
        await db.upsert_ai_profile(user_id, target, idle_seconds=nxt)
        await q.answer(
            ("برای این مخاطب مکث برداشته شد — بلافاصله جواب می‌دهم ✅" if not nxt
             else f"برای این مخاطب: {nxt} ثانیه بعد از پیام خودم وارد می‌شوم ✅")
            + "\n(بقیه‌ی مخاطبین دست‌نخورده‌اند)")
        await render_chat_page(q, user_id, target, cfg)
        return True

    if action == "rel":
        await q.edit_message_text("🔀 جایگاه این شخص در زندگی من:",
                                  reply_markup=relationship_kb(int(arg)), parse_mode="HTML")
        await q.answer()
        return True

    if action == "setrel":
        target, key = int(parts[2]), parts[3]
        await db.upsert_ai_profile(user_id, target, relationship=key)
        await q.answer(f"جایگاه: {E.RELATIONSHIPS[key]['label']}")
        rel = E.RELATIONSHIPS[key]
        await q.edit_message_text(
            f"✅ جایگاه شد <b>{_esc(rel['label'])}</b>\n\n"
            f"لحن: {_esc(rel['style'])}\n"
            f"سطح پیش‌فرض: {rel['tone']} · طول: {_esc(rel['length'])} · ایموجی: {_esc(rel['emoji'])}",
            reply_markup=chat_kb(target), parse_mode="HTML")
        return True

    if action == "auto":
        target = int(arg)
        prof = await db.get_ai_profile(user_id, target) or {}
        new_state = not prof.get("auto_mode", False)
        await db.set_ai_auto_mode(user_id, target, new_state)
        await q.answer("خودکار شد ⚡" if new_state else "برگشت به پیشنهاد 👤")
        await q.edit_message_text(
            ("⚡ <b>خودکار</b> — از این به بعد بدون تایید تو جواب می‌دم.\n"
             "⚠️ ریسکش بیشتره؛ فقط برای آدم‌های مطمئن." if new_state else
             "👤 <b>پیشنهاد به من</b> — هر پاسخ اول به پیوی ربات میاد."),
            reply_markup=chat_kb(target), parse_mode="HTML")
        return True

    # ── فکت‌ها ──
    if action in ("facts", "notes"):
        target = int(arg)
        if action == "facts":
            rows = await db.get_ai_facts(user_id, target, limit=30,
                                         statuses=("approved", "pending"))
            title = "📌 <b>فکت‌ها</b>"
            empty = "هیچ فکتی ذخیره نشده."
        else:
            rows = await db.get_ai_notes(user_id, target, limit=15)
            title = "📝 <b>خلاصه‌ها</b>"
            empty = "هیچ خلاصه‌ای نیست."

        if not rows:
            await q.edit_message_text(f"{title}\n\n{empty}",
                                      reply_markup=chat_kb(target), parse_mode="HTML")
            await q.answer()
            return True

        buttons = []
        lines = [f"{title}\n"]
        for r in rows[:12]:
            mark = "⏳" if r.get("status") == "pending" else ("📌" if r.get("pinned") else "•")
            lines.append(f"{mark} {_esc(r['content'][:160])}")
            row = [styled_button(
                "✏️ " + r["content"][:22],
                callback_data=f"ai:editfact:{r['id']}:{target}",
            )]
            if r.get("status") == "pending":
                row.append(styled_button("✅ تأیید", callback_data=f"ai:approve:{r['id']}", style="success"))
            row.append(styled_button("🗑", callback_data=f"ai:delfact:{r['id']}:{target}", style="danger"))
            buttons.append(row)
        buttons.append([styled_button("⬅️ بازگشت", callback_data=f"ai:chat:{target}")])
        await q.edit_message_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(buttons),
                                  parse_mode="HTML")
        await q.answer()
        return True

    if action == "editfact":
        mem_id, target = int(parts[2]), int(parts[3])
        context.user_data["awaiting_ai_fact_edit"] = {"mem_id": mem_id, "target": target}
        rows = await db.get_ai_facts(user_id, target, limit=50,
                                     statuses=("approved", "pending"))
        current = next((r["content"] for r in rows if r["id"] == mem_id), "")
        await q.edit_message_text(
            "✏️ <b>ویرایش فکت</b>\n\n"
            f"متن فعلی:\n<i>{_esc(current)}</i>\n\n"
            "متن جدید را بفرست (یا /cancel برای انصراف):",
            parse_mode="HTML")
        await q.answer()
        return True

    if action == "approve":
        ok = await db.update_ai_memory(int(arg), user_id, status="approved")
        await q.answer("تأیید شد ✅" if ok else "نشد")
        return True

    if action == "delfact":
        mem_id, target = int(parts[2]), int(parts[3])
        await db.delete_ai_memory(user_id, target, mem_id=mem_id)
        await q.answer("حذف شد 🗑")
        return True

    if action == "wipe":
        target = int(arg)
        await q.answer()
        await q.edit_message_text(
            "⚠️ <b>تایید پاکسازی حافظه مخاطب</b>\n\n"
            "تمام پیام‌ها، خلاصه‌ها و فکت‌های این مخاطب به‌صورت دائمی پاک می‌شوند (پروفایل و جایگاه باقی می‌ماند).\n\n"
            "آیا مطمئنی؟",
            reply_markup=InlineKeyboardMarkup([
                [
                    styled_button("✅ تایید و پاکسازی", callback_data=f"ai:wipec:{target}", style="danger"),
                    styled_button("❌ انصراف", callback_data=f"ai:chat:{target}", style="primary"),
                ]
            ]),
            parse_mode="HTML",
        )
        return True

    if action == "wipec":
        target = int(arg)
        n = await db.delete_ai_memory(user_id, target)
        await q.answer(f"{n} رکورد پاک شد")
        await q.edit_message_text(
            f"🗑 حافظه‌ی این مخاطب ({n} رکورد) پاک شد. پروفایل و جایگاهش ماند.",
            reply_markup=chat_kb(target), parse_mode="HTML")
        return True

    # ── سرویس‌ها و تست ──
    if action == "providers":
        from bot.subscription import is_admin as is_admin_id
        if not is_admin_id(getattr(getattr(q, "from_user", None), "id", 0)):
            await q.answer("⛔ این بخش فقط برای ادمین است.", show_alert=True)
            return True
        from core import ai_providers
        providers = ai_providers.load_providers(cfg)
        lines = ai_providers.status_lines(providers)
        await q.edit_message_text(
            "🔑 <b>سرویس‌های AI</b>\n\n" + "\n".join(lines) +
            "\n\nمحل تنظیم: <code>AI_PROVIDERS</code> در فایل .env\n"
            "نمونه:\n<code>AI_PROVIDERS=[{\"name\":\"openrouter\",\"kind\":\"openai\","
            "\"base_url\":\"https://openrouter.ai/api/v1\","
            "\"model\":\"meta-llama/llama-3.1-8b-instruct:free\",\"keys\":[\"sk-...\"]}]</code>",
            reply_markup=ai_menu_kb(is_admin=True), parse_mode="HTML")
        await q.answer()
        return True

    if action == "allpvt":
        new = not bool(cfg.get("all_private"))
        await _save_ai_config(user_id, {"all_private": new})
        await q.answer(
            ("روشن شد — در هر پیوی جدید خودکار جواب می‌دهم و آن چت به مخاطبین اضافه می‌شود ✅"
             if new else "خاموش شد — فقط چت‌هایی که خودت روشن کنی ❌"),
            show_alert=True)
        await show_ai_menu(update, context, user_id, edit=True)
        return True

    if action == "fallback":
        new = not bool(cfg.get("fallback_replies"))
        await _save_ai_config(user_id, {"fallback_replies": new})
        await q.answer(
            ("روشن شد — اگر هیچ سرویسی جواب نداد، یک پاسخ معمولی فرستاده می‌شود ⚠️"
             if new else
             "خاموش شد — اگر سرویس‌ها خطا دادند چیزی فرستاده نمی‌شود و خبرت می‌کنم ✅"),
            show_alert=True)
        await show_ai_menu(update, context, user_id, edit=True)
        return True

    if action == "idle_global":
        cycle = [90, 60, 30, 15, 5, 0]
        cur = int(cfg.get("owner_idle_seconds", 15) or 0)
        nxt = cycle[(cycle.index(cur) + 1) % len(cycle)] if cur in cycle else 15
        await _save_ai_config(user_id, {"owner_idle_seconds": nxt})
        await q.answer(
            ("مکث خاموش شد — بلافاصله جواب می‌دهم ✅" if not nxt
             else f"از این به بعد {nxt} ثانیه بعد از پیام خودم دوباره وارد می‌شوم ✅"))
        await show_ai_menu(update, context, user_id, edit=True)
        return True

    if action == "quiet":
        cycle = {"": "1-8", "1-8": "23-7", "23-7": "2-7", "2-7": ""}
        cur = str(cfg.get("quiet_hours") or "")
        nxt = cycle.get(cur, "1-8")
        await _save_ai_config(user_id, {"quiet_hours": nxt})
        await q.answer("ساعت سکوت: " + (nxt or "خاموش") + " ✅")
        await show_ai_menu(update, context, user_id, edit=True)
        return True

    if action == "emoji":
        await q.edit_message_text(build_emoji_text(cfg),
                                  reply_markup=emoji_kb(
                                      E.norm_emoji_level(cfg.get("emoji_level"), 1),
                                      cfg.get("allowed_emojis") or ""),
                                  parse_mode="HTML")
        await q.answer()
        return True

    if action == "setemoji":
        value = parts[2] if len(parts) > 2 else ""
        if value == "allow_clear":
            await _save_ai_config(user_id, {"allowed_emojis": ""})
            await q.answer("محدودیت ایموجی‌ها برداشته شد ✅")
        else:
            lvl = E.norm_emoji_level(value, -1)
            if lvl < 0:
                await q.answer("مقدار نامعتبر", show_alert=True)
                return True
            await _save_ai_config(user_id, {"emoji_level": lvl})
            await q.answer(f"سطح ایموجی شد {lvl} ✅")
        cfg = await _ai_config(user_id)
        await q.edit_message_text(build_emoji_text(cfg),
                                  reply_markup=emoji_kb(
                                      E.norm_emoji_level(cfg.get("emoji_level"), 1),
                                      cfg.get("allowed_emojis") or ""),
                                  parse_mode="HTML")
        return True

    if action == "editname":
        target = int(parts[2])
        context.user_data["awaiting_ai_contact_name"] = target
        profile = await db.get_ai_profile(user_id, target) or {}
        overrides = cfg.get("name_overrides") or {}
        cur = overrides.get(str(target)) or profile.get("target_name") or "—"
        await q.edit_message_text(
            f"📛 <b>نام این مخاطب</b>\n\n"
            f"نام فعلی: <b>{_esc(cur)}</b>\n\n"
            "نام درست را بفرست.\n"
            "(برای برگشت به نام واقعی تلگرام، کلمه «خودکار» را بفرست)",
            parse_mode="HTML")
        await q.answer()
        return True

    if action == "draft":
        new_state = not bool(cfg.get("draft_only", True))
        await _save_ai_config(user_id, {"draft_only": new_state})
        if new_state:
            await q.answer("حالا اول پیش‌نویس را به تو نشان می‌دهم ✅")
        else:
            # وقتی «خودکار» می‌شود، چت‌های موجود هم خودکار می‌شوند تا واقعاً
            # جواب دادن خودکار شروع شود (وگرنه تا وقتی .ai خودکار را نزنی
            # فقط پیش‌نویس می‌ماند و کاربر فکر می‌کند کار نمی‌کند).
            n = await db.set_ai_auto_mode_all(user_id, True)
            await q.answer(f"حالا خودم خودکار جواب می‌دم ⚡ ({n} چت فعال شد)",
                           show_alert=True)
        await show_ai_menu(update, context, user_id, edit=True)
        return True

    if action == "diag":
        from bot.subscription import is_admin as is_admin_id
        if not is_admin_id(getattr(getattr(q, "from_user", None), "id", 0)):
            await q.answer("⛔ این بخش فقط برای ادمین است.", show_alert=True)
            return True
        await q.edit_message_text(build_diag_text(cfg)[:3900],
                                  reply_markup=ai_menu_kb(is_admin=True), parse_mode="HTML")
        await q.answer()
        return True

    if action == "test":
        from bot.subscription import is_admin as is_admin_id
        adm = is_admin_id(getattr(getattr(q, "from_user", None), "id", 0))
        from core import ai_providers
        providers = ai_providers.load_providers(cfg)
        if not providers:
            await q.answer(
                "اول سرویس AI را در .env تنظیم کن"
                if adm
                else "سرویس هوش مصنوعی موقتاً در دسترس نیست؛ لطفاً بعداً امتحان کن.",
                show_alert=True,
            )
            return True
        await q.edit_message_text("🧪 دارم تست می‌کنم…", parse_mode="HTML")
        msgs = [
            {"role": "system", "content":
                "تو یک آدم واقعی در چت تلگرامی. کوتاه، محاوره‌ای و بدون هیچ اشاره‌ای به "
                "ربات/AI بودن جواب بده.\nشخصیت من: " +
                (cfg.get("persona") or "طبیعی و معمولی") +
                f"\nمود: {cfg.get('mode', 'عادی')} | سطح آزادی: {cfg.get('tone_level', 2)}"},
            {"role": "user", "content": "سلام، خوبی؟ چیکار می‌کنی؟"},
        ]
        reply, provider = await ai_providers.chat(msgs, config=cfg, max_tokens=120)
        if reply:
            src_info = f" (از {_esc(provider)})" if adm else ""
            await q.edit_message_text(
                f"🧪 <b>تست سرویس</b>{src_info}\n\n"
                f"👤 او: سلام، خوبی؟ چیکار می‌کنی؟\n"
                f"🤖 من: {_esc(reply[:400])}",
                reply_markup=ai_menu_kb(is_admin=adm), parse_mode="HTML")
        else:
            if adm:
                errs = ai_providers.last_errors()
                lines = ["❌ <b>هیچ سرویسی جواب نداد.</b>\n"]
                if errs:
                    lines.append("<b>خطای دقیق سرویس‌ها:</b>")
                    for name, err in list(errs.items())[:6]:
                        lines.append(f"• <b>{_esc(name)}</b>: {_esc(err)}")
                else:
                    lines.append("سرویسی پاسخ نداد ولی خطایی هم ثبت نشد "
                                 "— با «🔍 عیب‌یابی» جزئیات را ببین.")
                lines.append("\n🔍 برای جزئیات بیشتر: دکمه‌ی «🔍 عیب‌یابی»")
                err_txt = "\n".join(lines)
            else:
                err_txt = "❌ سرویس هوش مصنوعی موقتاً پاسخ نداد؛ لطفاً چند لحظه بعد دوباره امتحان کن."
            await q.edit_message_text(
                err_txt, reply_markup=ai_menu_kb(is_admin=adm), parse_mode="HTML")
        await q.answer()
        return True

    await q.answer()
    return True


# ═══════════ پیش‌نویس‌ها ═══════════

async def cb_ai_draft(update: Update, context: ContextTypes.DEFAULT_TYPE,
                      user_id: int) -> bool:
    """دکمه‌های پیش‌نویس: ارسال / ویرایش / رد"""
    q = update.callback_query
    data = q.data or ""
    if not data.startswith("ai_send:") and not data.startswith("ai_drop:") and not data.startswith("ai_edit:"):
        return False

    action, draft_id = data.split(":", 1)

    from core import entitlements
    if not await entitlements.is_feature_allowed(user_id, "ai_reply"):
        if context and getattr(context, "user_data", None) is not None:
            context.user_data.pop("awaiting_ai_draft_edit", None)
        await q.answer("⛔ این بخش در دسترس نیست.", show_alert=True)
        return True

    draft = get_draft(draft_id)
    if not draft:
        await q.answer("این پیش‌نویس منقضی شده", show_alert=True)
        return True

    from core.client_manager import get_client

    if action == "ai_drop":
        drop_draft(draft_id)
        await q.edit_message_text("🗑 پیش‌نویس رد شد.")
        await q.answer()
        return True

    if action == "ai_edit":
        context.user_data["awaiting_ai_draft_edit"] = draft_id
        await q.edit_message_text(
            "✏️ <b>ویرایش پاسخ</b>\n\nمتن جدید را بفرست (همان‌جا در چت طرف ارسال می‌شود):",
            parse_mode="HTML")
        await q.answer()
        return True

    # ارسال
    client = await get_client(user_id)
    if not client:
        await q.answer("اکانت وصل نیست", show_alert=True)
        return True
    try:
        parts = E.split_messages(draft["reply"])
        r_to = draft.get("reply_to")
        for i, part in enumerate(parts):
            await client.send_message(draft["chat_id"], part,
                                      reply_to=r_to if i == 0 else None)
            await db.add_ai_message(user_id, draft["chat_id"], part, is_out=True)
        drop_draft(draft_id)
        await q.edit_message_text(
            f"✅ ارسال شد به {_esc(draft['name'])}"
            + (" (ریپلای روی پیامش)" if r_to else "") + f":\n\n{_esc(draft['reply'])}")
    except Exception as e:
        logger.error(f"draft send failed: {e}")
        await q.answer(
            humanize_toast(humanize_error(e, action="ارسال پاسخ هوش مصنوعی")),
            show_alert=True,
        )
    return True


async def handle_ai_text(update: Update, context: ContextTypes.DEFAULT_TYPE,
                         user_id: int) -> bool:
    """
    ورودی‌های متنی مربوط به AI در پیوی ربات (پرسونا / ویرایش پیش‌نویس)
    خروجی: True اگر مصرف شد.
    """
    has_ai_state = any(
        context.user_data.get(k)
        for k in (
            "awaiting_ai_persona",
            "awaiting_ai_draft_edit",
            "awaiting_ai_fact_edit",
            "awaiting_ai_contact_name",
        )
    )
    if not has_ai_state:
        return False

    from core import entitlements
    if not await entitlements.is_feature_allowed(user_id, "ai_reply"):
        for k in (
            "awaiting_ai_persona",
            "awaiting_ai_draft_edit",
            "awaiting_ai_fact_edit",
            "awaiting_ai_contact_name",
        ):
            context.user_data.pop(k, None)
        if update.message:
            await update.message.reply_text("⛔ این بخش در دسترس نیست.")
        return True

    text = (update.message.text or "").strip()

    if context.user_data.get("awaiting_ai_persona"):
        context.user_data.pop("awaiting_ai_persona", None)
        cfg = await _ai_config(user_id)
        cfg["persona"] = text[:4000]
        await db.set_feature(user_id, "ai_reply", True, cfg)
        await update.message.reply_text(
            "✅ شخصیت ذخیره شد.\n\n"
            f"<i>{_esc(text[:300])}</i>\n\n"
            "از این به بعد پاسخ‌ها با همین لحن ساخته می‌شوند.",
            parse_mode="HTML")
        await show_ai_menu(update, context, user_id, edit=False)
        return True

    name_target = context.user_data.get("awaiting_ai_contact_name")
    if name_target:
        context.user_data.pop("awaiting_ai_contact_name", None)
        new_name = text.strip()[:40]
        cfg2 = await _ai_config(user_id)
        overrides = dict(cfg2.get("name_overrides") or {})
        if new_name in ("خودکار", "auto", "تلگرام", "-"):
            overrides.pop(str(name_target), None)
            overrides.pop(name_target, None)
            await _save_ai_config(user_id, {"name_overrides": overrides})
            await update.message.reply_text("✅ برگشت به نام واقعی تلگرام.")
        else:
            overrides[str(name_target)] = new_name
            overrides.pop(name_target, None)
            await _save_ai_config(user_id, {"name_overrides": overrides})
            await db.upsert_ai_profile(user_id, name_target, target_name=new_name)
            await update.message.reply_text(f"✅ نام این مخاطب شد «{new_name}».")
        await show_ai_menu(update, context, user_id, edit=False)
        return True

    fact_state = context.user_data.get("awaiting_ai_fact_edit")
    if fact_state:
        context.user_data.pop("awaiting_ai_fact_edit", None)
        ok = await db.update_ai_memory(fact_state["mem_id"], user_id, content=text[:1000])
        await update.message.reply_text(
            "✅ فکت ویرایش شد." if ok else "❌ فکت پیدا نشد.")
        await show_ai_menu(update, context, user_id, edit=False)
        return True

    draft_id = context.user_data.get("awaiting_ai_draft_edit")
    if draft_id:
        context.user_data.pop("awaiting_ai_draft_edit", None)
        draft = get_draft(draft_id)
        if not draft:
            await update.message.reply_text("این پیش‌نویس منقضی شده.")
            return True
        from core.client_manager import get_client
        client = await get_client(user_id)
        if not client:
            await update.message.reply_text("❌ اکانت وصل نیست.")
            return True
        try:
            await client.send_message(draft["chat_id"], text)
            await db.add_ai_message(user_id, draft["chat_id"], text, is_out=True)
            drop_draft(draft_id)
            await update.message.reply_text(f"✅ ارسال شد به {_esc(draft['name'])}.")
        except Exception as e:
            logger.warning(f"ai draft edit send failed: {e}")
            await update.message.reply_text(f"❌ {humanize_error(e, action='ارسال پیام')}")
        return True

    return False
