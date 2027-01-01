"""
محتوای راهنما — «منبع واحد» برای هر دو مسیر:

  ۱) دکمه‌ی «📖 راهنما» یا دستور /help در ربات کنترلی (@selfer_pro_bot)
  ۲) دستور `.راهنما` داخل هر چت (پنل شیشه‌ای inline و fallback متنی)

قانون نگهداری: هر قابلیت یا دستور در `plugins/` باید در `COMMANDS` هم ثبت شود.
این ماژول ۱۰۰٪ همگام (sync) و بدون وابستگی به دیتابیس است.
"""

from __future__ import annotations

from collections.abc import Set as AbstractSet
import html
import re

from core.economy_config import (
    AI_TOKEN_COIN_PRICE,
    MAX_DAILY_HOST_BONUSES,
    MAX_PAIRWISE_DAILY_REWARDS,
)
from core.feature_registry import (
    feature_for_command as _registry_feature_for_command,
    is_core_feature as _registry_is_core_feature,
)

HELP_UPDATED = "2026-12-23"


def _default_econ_snap() -> dict[str, int]:
    return {
        "ai_token_coin_price": int(AI_TOKEN_COIN_PRICE),
        "missions_enabled": 1,
        "referral_enabled": 1,
        "referral_profile_monthly_cap": 0,
        "referral_profile_referrer_bonus": 50,
        "referral_profile_invitee_bonus": 50,
        "profile_completion_bonus": 100,
        "referral_points": 300,
        "pvp_rake_percent": 10,
        "max_concurrent_pvp_per_user": 2,
        "max_daily_host_bonuses": int(MAX_DAILY_HOST_BONUSES),
        "max_pairwise_daily_rewards": int(MAX_PAIRWISE_DAILY_REWARDS),
        "bet_game_mines_enabled": 1,
        "bet_game_blackjack_enabled": 1,
        "bet_game_hilo_enabled": 1,
        "bet_game_bridge_enabled": 1,
        "bet_game_penalty_enabled": 1,
        "bet_game_roulette_enabled": 1,
    }


def _effective_econ_snap(econ_snap: dict[str, int] | None) -> dict[str, int]:
    base = _default_econ_snap()
    if econ_snap:
        for k, v in econ_snap.items():
            if v is not None:
                try:
                    base[str(k)] = int(v)
                except (TypeError, ValueError):
                    pass
    return base


def _bot_handle_str(bot_username: str | None) -> str:
    raw = (bot_username or "selfer_pro_bot").strip().lstrip("@") or "selfer_pro_bot"
    return f"@{html.escape(raw)}"


# ═══════════════════════════════════
# صفحه اصلی
# ═══════════════════════════════════

MAIN_TEXT = (
    "📖 <b>راهنمای کامل Xp</b>\n\n"
    "یک بخش را انتخاب کن تا توضیحات و دستورهای همان قابلیت را ببینی.\n\n"
    "⚡ <b>مسیر ۳ مرحله‌ای شروع:</b>\n"
    "۱. اتصال اکانت از پی‌وی @selfer_pro_bot («🔗 اتصال اکانت»)\n"
    "۲. مدیریت وضعیت، سطح و فروشگاه از منوی اصلی ربات («👤 پروفایل من» و «🛒 فروشگاه»)\n"
    "۳. اجرای دستورهای نقطه‌ای با <code>.</code> از اکانت خودت در هر چت (معمولاً پیام دستور پاک می‌شود)\n\n"
    "💡 همه‌جا با <code>.راهنما</code> همین پنل و با <code>.پنل</code> وضعیت قابلیت‌ها را ببین.\n"
    f"🗓 به‌روزرسانی: {HELP_UPDATED}"
)


def _build_static_economy_text() -> str:
    return _render_economy_section(econ_snap=None, bot_username=None, point_locked_features=None)


def _build_static_betting_text() -> str:
    return _render_betting_section(econ_snap=None, bot_username=None)


def _render_economy_section(
    *,
    econ_snap: dict[str, int] | None = None,
    bot_username: str | None = None,
    point_locked_features: list[tuple[str, str, int]] | None = None,
) -> str:
    eco = _effective_econ_snap(econ_snap)
    handle = _bot_handle_str(bot_username)
    tok_price = int(eco["ai_token_coin_price"])

    if int(eco["missions_enabled"]) == 1:
        mission_line = (
            "🎯 <b>ماموریت‌ها:</b> فعال — حضور روزانه، بازی و برد روزانه "
            "(با جایزه سکه + افزایش سقف بازی امروز) و دستاوردهای یک‌باره در بخش «🎯 ماموریت‌ها»."
        )
    else:
        mission_line = "🎯 <b>ماموریت‌ها:</b> موقتاً غیرفعال از سمت مدیریت."

    if int(eco["referral_enabled"]) == 1:
        cap = int(eco["referral_profile_monthly_cap"])
        cap_txt = "نامحدود" if cap <= 0 else f"{cap:,} نفر در ماه"
        ref_line = (
            f"🤝 <b>دعوت دوستان:</b> فعال — با لینک دعوت اختصاصی، پس از تکمیل پروفایل مهمان "
            f"به معرف <b>{eco['referral_profile_referrer_bonus']:,} سکه</b> و به مهمان "
            f"<b>{eco['referral_profile_invitee_bonus']:,} سکه</b> (کنار پاداش پایه "
            f"{eco['profile_completion_bonus']:,} سکه‌ای پروفایل) و در اولین خرید اشتراک "
            f"<b>{eco['referral_points']:,} سکه</b> هدیه می‌رسد (سقف ماهانه: <b>{cap_txt}</b>)."
        )
    else:
        ref_line = "🤝 <b>دعوت دوستان:</b> موقتاً غیرفعال از سمت مدیریت."

    lines = [
        "🪙 <b>اکونومی، سطوح و فروشگاه Xp</b>\n",
        f"در منوی اصلی {handle} همه چیز یکپارچه است:\n"
        "• «👤 پروفایل من» (شامل «🪪 اطلاعات کاربری»، «🎯 ماموریت‌ها» و «🔌 قطع اکانت»)\n"
        "• «🎯 ماموریت‌ها» و «🛒 فروشگاه» در منوی اصلی\n"
        "• «🤝 دعوت دوستان» و «💎 اشتراک»\n",
        "🏅 <b>۶ سطح وفاداری (سطح ۱ تا ۶):</b>\n"
        "• با صعود به سطح‌های بالاتر، سقف درآمد روزانه، ضریب سکه، سقف شرط و دسترسی به قابلیت‌های تازه باز می‌شود.\n"
        "• هر سطح قابلیت‌های جدیدی را در «🛒 فروشگاه» آزاد می‌کند تا با سکه برای همیشه بازشان کنی.\n"
        f"• دسترسی سریع با لینک: <code>https://t.me/{handle.lstrip('@')}?start=shop</code> یا کلیک روی دکمه خرید در کارت قفل قابلیت.\n",
        f"🤖 <b>توکن هوش مصنوعی:</b> هر توکن معادل <b>{tok_price:,} سکه</b> در «🛒 فروشگاه» قابل خرید است.\n",
        mission_line,
        ref_line,
    ]

    if point_locked_features:
        lines.append("\n🔒 <b>قابلیت‌های قابل خرید در سطح فعلی تو:</b>")
        for _fk, title_fa, cost in point_locked_features[:12]:
            lines.append(f"• {html.escape(str(title_fa))} — <b>{int(cost):,} سکه</b>")
        lines.append(f"💡 برای خرید، دکمه‌ی «🛒 فروشگاه» را در {handle} بزن.")

    out = "\n".join(lines)
    if len(out) > 3900:
        out = out[:3890].rstrip() + "…"
    return out


def _render_betting_section(
    *,
    econ_snap: dict[str, int] | None = None,
    bot_username: str | None = None,
) -> str:
    eco = _effective_econ_snap(econ_snap)
    handle = _bot_handle_str(bot_username)

    def _gm(label: str, key: str) -> str:
        return label if int(eco.get(key, 1)) == 1 else f"{label} (موقتاً غیرفعال)"

    rake = int(eco["pvp_rake_percent"])
    rake_txt = "بدون کارمزد (۰٪)" if rake <= 0 else f"<b>{rake:,}٪</b> کارمزد از مجموع میز"
    max_pvp = int(eco["max_concurrent_pvp_per_user"])

    return (
        "🎲 <b>بازی‌های شرطی و قوانین اسکرو</b>\n\n"
        f"با تایپ {handle} داخل کادر هر چت (یا دستورهای <code>.بازی</code> و <code>.مین</code>) بازی‌ها را باز کن:\n\n"
        "<b>بازی‌های شرطی اینلاین:</b>\n"
        f"• {_gm('💣 مین‌روب شرطی', 'bet_game_mines_enabled')} — انتخاب تعداد بمب و برداشت هر مرحله یا بازی آزاد\n"
        f"• {_gm('🃏 بلک‌جک (۲۱)', 'bet_game_blackjack_enabled')} — دابل، ایست و تسویه خودکار با دیلر\n"
        f"• {_gm('📈 بالا یا پایین (Hi-Lo)', 'bet_game_hilo_enabled')} — حدس کارت بعدی و ضریب پلکانی\n"
        f"• {_gm('🪟 پل شیشه‌ای', 'bet_game_bridge_enabled')} — عبور پله‌به‌پله با ریسک ۲ برابری\n"
        f"• {_gm('⚽ پنالتی (PvP دو نفره)', 'bet_game_penalty_enabled')} — تقابل شوت و مهار تک‌حذفی\n"
        f"• {_gm('🔫 رولت روسی (PvP چند نفره)', 'bet_game_roulette_enabled')} — نوبتی ۲ تا ۶ نفر با حذف بازنده\n\n"
        "<b>بازی‌های شرطی انیمیشنی (<code>/dice</code>):</b>\n"
        f"• {_gm('🎰 بازی‌های انیمیشنی (🎰 🎲 🏀 🎯 🎳)', 'bet_game_dice_enabled')} — گردونه شانس (تا <code>12x</code>)، تاس شانس، بسکتبال، دارت و بولینگ؛ تک‌نفره در پی‌وی {handle} و ۱ تا ۴ نفره در گروه‌هایی که ربات عضو است.\n\n"
        "🛡 <b>ایمنی، اسکرو و سقف‌ها:</b>\n"
        "• سکه‌ی شرط هنگام شروع در سیستم اسکرو قفل می‌شود و برد به‌صورت اتمیک واریز می‌گردد.\n"
        "• حداقل/حداکثر شرط، سقف جایزه هر دست و سقف سود خالص روزانه بر اساس سطح (۱ تا ۶) است.\n"
        f"• میزهای PvP: {rake_txt} و حداکثر <b>{max_pvp} میز هم‌زمان</b> برای هر نفر.\n"
        "• بازی یا میز رهاشده پس از تایم‌اوت ضدتقلب خودکار لغو و سکه بازیابی/تسویه می‌شود."
    )


def _render_mute_section() -> str:
    return (
        "🔇 <b>سکوت کاربر (.سکوت)</b>\n\n"
        "پیام‌های دریافتی کاربر هدف در همان چت بلافاصله و بدون سر و صدا حذف می‌شوند.\n\n"
        "<b>دستورها:</b>\n"
        "• <code>.سکوت</code> — با ریپلای روی پیام کاربر، یا به‌تنهایی در پی‌وی همان مخاطب\n"
        "• <code>.سکوت @آیدی</code> یا <code>.سکوت 123456789</code> — سکوت با آیدی/یوزرنیم\n"
        "• <code>.سکوت حذف</code> — با ریپلای یا <code>.سکوت حذف @آیدی</code> برای لغو سکوت\n"
        "• <code>.سکوت لیست</code> — نمایش لیست سکوت‌های چت فعلی (و در پیام‌های ذخیره‌شده: کل چت‌ها)\n\n"
        "📌 <b>قواعد مهم:</b>\n"
        "• تفکیک کامل به ازای هر چت: سکوت در گروه الف روی گروه ب یا پی‌وی اثر ندارد.\n"
        "• دستور پاک می‌شود و نتیجه بی‌صدا به پی‌وی @selfer_pro_bot (یا در پیام‌های ذخیره‌شده در همان‌جا) می‌رود.\n"
        "• در گروه‌ها ابتدا دسترسی ادمین حذف پیام چک می‌شود؛ در صورت نداشتن دسترسی، سکوت ثبت نمی‌شود و اگر بعداً دسترسی برداشته شود، سکوت خودکار لغو شده و اطلاع‌رسانی خصوصی ارسال می‌گردد."
    )


# ═══════════════════════════════════
# بخش‌ها
#   title  → متن دکمه (<= 55 بایت UTF-8)
#   parent → بخش بالادستی (برای دکمه‌ی بازگشت)
#   text   → محتوای HTML
# ═══════════════════════════════════

SECTIONS: dict[str, dict] = {
    "start": {
        "title": "🚀 شروع سریع",
        "parent": "main",
        "text": (
            "🚀 <b>شروع سریع Xp</b>\n\n"
            "<b>۱. تست رایگان یا اشتراک:</b>\n"
            "در اولین اتصال موفق اکانت، <b>۷ روز تست رایگان</b> فعال می‌شود. برای تمدید از @selfer_pro_bot → «💎 اشتراک» اقدام کن.\n\n"
            "<b>۲. اتصال اکانت:</b>\n"
            "ربات @selfer_pro_bot → «🔗 اتصال اکانت» → شماره با کد کشور (مثل <code>+98912…</code>) → کد ورود با کیبورد ربات → رمز دومرحله‌ای.\n\n"
            "<b>۳. پروفایل، ماموریت‌ها و فروشگاه:</b>\n"
            "در منوی اصلی ربات از «🎯 ماموریت‌ها»، «👤 پروفایل من» و «🛒 فروشگاه» امتیاز جمع کن و قابلیت‌های تازه باز کن.\n\n"
            "<b>۴. اجرا در چت‌ها:</b>\n"
            "با <code>.راهنما</code> پنل دکمه‌ای و با <code>.پنل</code> وضعیت ابزارها را ببین."
        ),
    },
    "economy": {
        "title": "🪙 اکونومی و فروشگاه",
        "parent": "main",
        "text": "",  # در پایین از _render_economy_section پر می‌شود
    },
    "account": {
        "title": "👤 اتصال و امنیت اکانت",
        "parent": "main",
        "text": (
            "👤 <b>اتصال و امنیت اکانت در Xp</b>\n\n"
            "<b>اتصال:</b> ربات @selfer_pro_bot → «🔗 اتصال اکانت». پیام شماره و رمز دومرحله‌ای بلافاصله پاک می‌شوند.\n"
            "• «👤 پروفایل من ← 🪪 اطلاعات کاربری» وضعیت پروفایل و شناسه یکتا را نشان می‌دهد.\n"
            "• نشست اکانت به‌صورت رمزنگاری‌شده نگهداری می‌شود و از شماره فقط هش نگه داشته می‌شود.\n"
            "• «🔌 قطع اکانت» (داخل «👤 پروفایل من») خروج واقعی از نشست سلف‌بات روی تلگرام است.\n"
            "• اگر از بخش Devices تلگرام سلف‌بات را ببندی، سرویس خودکار متوقف می‌شود و خبرت می‌کند.\n\n"
            "<b>وضعیت‌ها:</b> 🟢 متصل · ⏸ معلق (پایان اشتراک یا قطعی) · 🔴 نشست منقضی."
        ),
    },
    "sub": {
        "title": "💎 اشتراک",
        "parent": "main",
        "text": (
            "💎 <b>اشتراک Xp</b>\n\n"
            "• <b>هدیه شروع:</b> با اولین اتصال اکانت، <b>۷ روز تست رایگان</b> یک‌باره فعال می‌شود.\n"
            "• <b>جهش سطح:</b> با اولین خرید اشتراک پولی، کاربر به‌طور خودکار به <b>سطح ۲ (فعال)</b> ارتقا می‌یابد.\n"
            "• <b>خرید/تمدید:</b> @selfer_pro_bot → «💎 اشتراک» → انتخاب پلن → کارت‌به‌کارت → «📸 ارسال عکس رسید».\n"
            "• اگر اشتراک فعالی داری، روزهای تمدید به انتهای اعتبار قبلی اضافه می‌شوند.\n"
            "• «📋 درخواست‌های من» وضعیت بررسی و تایید را نمایش می‌دهد."
        ),
    },
    "mgmt": {
        "title": "📋 دستورات پایه",
        "parent": "main",
        "text": (
            "📋 <b>دستورات پایه</b>\n\n"
            "<code>.راهنما</code> — پنل راهنمای دکمه‌ای\n"
            "<code>.راهنما ‹بخش›</code> — مستقیم یک بخش (مثل <code>.راهنما اکونومی</code>)\n"
            "<code>.پنل</code> — وضعیت قابلیت‌های روشن/خاموش\n"
            "<code>.روشن ‹نام›</code> — روشن کردن قابلیت\n"
            "<code>.خاموش ‹نام›</code> — خاموش کردن قابلیت"
        ),
    },

    # ── فوروارد ──
    "fw": {
        "title": "📥 فوروارد محتوا",
        "parent": "main",
        "text": (
            "📥 <b>فوروارد محتوا</b>\n\n"
            "انتقال پیام‌های کانال/گروه/چت به مقصد دلخواه با قابلیت توقف، کش موقت و ادامه بعد از قطعی.\n\n"
            "• <b>دستور <code>.فوروارد</code></b> — سریع برای چت‌های دارای لینک یا آیدی\n"
            "• <b>پنل @selfer_pro_bot → «⭐ قابلیت‌های ویژه» ← «📥 فوروارد محتوا»</b> — انتخاب از لیست چت‌ها\n\n"
            "یک زیربخش را انتخاب کن 👇"
        ),
    },
    "fw_cmd": {
        "title": "⌨️ دستور .فوروارد",
        "parent": "fw",
        "text": (
            "⌨️ <b>دستور <code>.فوروارد</code></b>\n\n"
            "<code>.فوروارد ‹مبدأ› به ‹مقصد›</code> — فوروارد واقعی با نام منبع\n"
            "<code>.فوروارد با آیدی ‹مبدأ› به ‹مقصد›</code> — کپی همراه هدر مشخصات\n"
            "<code>.فوروارد بستن</code> — آزاد کردن فوروارد متوقف‌شده\n"
            "<code>.فوروارد حذف</code> — حذف کامل فوروارد نیمه‌کاره و کش\n\n"
            "<b>ورودی‌ها:</b>\n"
            "\u200f<code>@channel</code> · <code>-1001234567890</code> · <code>t.me/name</code> · <code>t.me/+AbC…</code>\n\n"
            "📌 هیچ پیامی در مبدأ خوانده یا ارسال نمی‌شود و گزارش در Saved Messages می‌آید."
        ),
    },
    "fw_panel": {
        "title": "📋 پنل فوروارد در ربات",
        "parent": "fw",
        "text": (
            "📋 <b>پنل «📥 فوروارد محتوا» در @selfer_pro_bot (داخل «⭐ قابلیت‌های ویژه»)</b>\n\n"
            "۱. انتخاب مبدأ (لیست چت‌ها، جست‌وجو یا لینک/آیدی دستی)\n"
            "۲. انتخاب مقصد (چت، Saved Messages یا کانال)\n"
            "۳. تنظیم تعداد، حالت (کپی با مشخصات/فوروارد/کپی بدون نام)، کش موقت، سرعت و فقط مدیا\n"
            "۴. 🚀 شروع با نوار پیشرفت زنده و توقف/ادامه‌ی مطمئن."
        ),
    },
    "fw_speed": {
        "title": "⚡ سرعت و محدودیت تلگرام",
        "parent": "fw",
        "text": (
            "⚡ <b>سرعت و محدودیت تلگرام</b>\n\n"
            "🐢 محتاط · ⚖️ متعادل (پیشنهادی) · 🚀 سریع · 🔥 حداکثری.\n\n"
            "اگر تلگرام FloodWait بدهد، موتور خودکار صبر می‌کند و دوباره ادامه می‌دهد تا کاری نیمه‌کاره نماند."
        ),
    },
    "fw_cache": {
        "title": "🗄 کش موقت و ادامه",
        "parent": "fw",
        "text": (
            "🗄 <b>کش موقت و ادامه</b>\n\n"
            "• در حالت کش، پیام‌ها موقتاً جمع‌آوری و سپس به مقصد ارسال می‌شوند.\n"
            "• حتی با قطع دسترسی یا توقف موقت، با «▶️ ادامه فوروارد» بدون ارسال تکراری ادامه پیدا می‌کند."
        ),
    },
    "fw_fix": {
        "title": "🔓 فوروارد گیر کرد؟",
        "parent": "fw",
        "text": (
            "🔓 <b>رفع گیرکردن فوروارد</b>\n\n"
            "• <code>.فوروارد بستن</code> — باز کردن فوروارد قفل‌شده با امکان ادامه\n"
            "• <code>.فوروارد حذف</code> — پاکسازی کامل کار قبلی\n"
            "• اگر فوروارد بیش از ۲ دقیقه بی‌حرکت بماند، خودکار آزاد می‌شود."
        ),
    },

    # ── محافظت ──
    "protect": {
        "title": "🛡 محافظت و سکوت",
        "parent": "main",
        "text": (
            "🛡 <b>محافظت از پیام‌ها و سکوت</b>\n\n"
            "ابزارهای ذخیره‌سازی پیام‌های حذف/ویرایش/تایم‌دار در پی‌وی و سکوت بی‌سروصدای کاربران در هر چت.\n\n"
            "یک زیربخش را انتخاب کن 👇"
        ),
    },
    "anti_delete": {
        "title": "🗑 ضد حذف",
        "parent": "protect",
        "text": (
            "🗑 <b>ضد حذف</b> (فقط پی‌وی)\n\n"
            "روشن کردن: <code>.روشن ضد حذف</code>\n\n"
            "پیام‌های حذف‌شده در پی‌وی را با مشخصات کامل به مقصد انتخابی («📂 مسیر ذخیره») می‌فرستد و روی کارت‌های پی‌وی ربات دکمه‌های سریع «✉️ پیام بده» و «📂 آماده‌کردن چت» را قرار می‌دهد.\n"
            "خاموش/روشن دکمه‌ها: <code>.کاربر دکمه خاموش</code>"
        ),
    },
    "anti_edit": {
        "title": "✏️ ضد ویرایش",
        "parent": "protect",
        "text": (
            "✏️ <b>ضد ویرایش</b> (فقط پی‌وی)\n\n"
            "روشن کردن: <code>.روشن ضد ویرایش</code>\n\n"
            "نسخه‌ی قبل و بعد هر پیام ویرایش‌شده در پی‌وی را کنار هم به مقصد ذخیره می‌فرستد."
        ),
    },
    "timed": {
        "title": "⏳ ذخیره تایم‌دار",
        "parent": "protect",
        "text": (
            "⏳ <b>ذخیره تایم‌دار</b> (فقط پی‌وی)\n\n"
            "روشن کردن: <code>.روشن تایم‌دار</code>\n\n"
            "عکس و ویدیوهای یک‌بار دیدنی یا تایم‌دار دریافتی در پی‌وی را پیش از ناپدیدشدن دانلود و ذخیره می‌کند."
        ),
    },
    "mute": {
        "title": "🔇 سکوت کاربر",
        "parent": "protect",
        "text": "",  # در پایین از _render_mute_section پر می‌شود
    },

    # ── ذخیره‌سازی و ابزارها ──
    "storage": {
        "title": "📂 مقصد ذخیره‌ها",
        "parent": "main",
        "text": "",  # رندر پویا
    },
    "save": {
        "title": "🔗 ذخیره از لینک / استیکر / جوینر",
        "parent": "main",
        "text": (
            "🔗 <b>ذخیره، جوینر، ترجمه و یادآور</b>\n\n"
            "• <code>.ذخیره ‹لینک›</code> — دانلود و ذخیره پست/آلبوم (حتی کانال با فوروارد بسته)\n"
            "• <code>.استیکر</code> — تبدیل استیکر به عکس/گیف\n"
            "• <code>.ترجمه</code> / <code>.tr</code> — ترجمه فوری با انتخاب زبان\n"
            "• <code>.یادم بیار ‹زمان و متن›</code> — یادآور هوشمند\n\n"
            "🔗 <b>جوینر خودکار (در پی‌وی ربات‌ها):</b>\n"
            "• <code>.جوینر</code> — عضویت خودکار در کانال‌های قفل ربات + زدن دکمه تایید\n"
            "• <code>.جوینر لفت</code> — عضویت + خروج خودکار بعد از ۴ دقیقه\n"
            "• <code>.جوینر لفت ‹۱-۹۹۹›</code> — خروج خودکار پس از دقیقه‌ی دلخواه\n"
            "• <code>.جوینر لغو</code> — لغو تمام خروج‌های زمان‌بندی‌شده\n"
            "💡 تنظیم ذخیره خودکار فایل‌های دریافتی ربات: «⭐ قابلیت‌های ویژه ← 🔗 جوینر خودکار»"
        ),
    },
    "monitor": {
        "title": "📡 مانیتور کانال",
        "parent": "main",
        "text": (
            "📡 <b>مانیتور کانال</b> — کپی خودکار پست‌های جدید\n\n"
            "ابتدا روشن کن: <code>.روشن مانیتور</code>\n\n"
            "<code>.مانیتور @منبع @مقصد</code> — ثبت مسیر جدید\n"
            "<code>.مانیتور حذف @منبع</code> — حذف مسیر\n"
            "<code>.لیست مانیتور</code> — نمایش مسیرهای فعال\n\n"
            "📌 اکانت باید عضو منبع و دارای اجازه‌ی ارسال در مقصد باشد."
        ),
    },
    "banner": {
        "title": "📢 بنر تکرارشونده",
        "parent": "main",
        "text": (
            "📢 <b>بنر تکرارشونده</b>\n\n"
            "ابتدا روشن کن: <code>.روشن بنر</code>\n\n"
            "<code>.تنظیم بنر 300</code> — ریپلای روی پیام برای ارسال هر ۳۰۰ ثانیه (حداقل ۱۰ ثانیه)\n"
            "<code>.لیست بنر</code> — لیست بنرهای این چت\n"
            "<code>.پاکسازی بنر</code> — حذف بنرهای این چت"
        ),
    },
    "clock": {
        "title": "🕒 ساعت کنار اسم",
        "parent": "main",
        "text": (
            "🕒 <b>ساعت کنار اسم</b> — ساعت زنده تهران روی نام خانوادگی\n\n"
            "• <code>.ساعت</code> — پنل پیش‌نمایش زنده و انتخاب فونت (۸ فونت)\n"
            "• <code>.ساعت روشن</code> / <code>.ساعت خاموش</code> — روشن و خاموش سریع\n"
            "• <code>.ساعت فونت ‹۱-۸›</code> — تغییر فونت ساعت\n\n"
            "🛡 نام کوچک هرگز تغییر نمی‌کند و نام خانوادگی اصلی با خاموش کردن یا آفلاین شدن برمی‌گردد."
        ),
    },
    "fun": {
        "title": "🎲 سرگرمی و بازی‌ها",
        "parent": "main",
        "text": (
            "🎲 <b>سرگرمی و بازی‌ها</b>\n\n"
            "🎲 <b>تاس:</b> <code>.تاس 6</code> · <code>.تاس 🎯 6</code> · <code>.تاس 🎰 64</code>\n"
            "❤️ <b>انیمیشن:</b> <code>.قلب</code> (۱ تا ۶) و <code>.گربه</code>\n"
            "✍️ <b>تایپ:</b> <code>.بنویس سلام</code>\n"
            "🔁 <b>اسپم:</b> <code>.اسپم 5 سلام</code> / <code>.spam 5 hi</code> (حداکثر ۱۰۰ بار)\n"
            "🎮 <b>بازی‌ها:</b> <code>.بازی</code> · <code>.جاسوس</code> · <code>.جرات</code> / <code>.حقیقت</code> · <code>.دوز</code> · <code>.سنگ</code> / <code>.دوئل</code> · <code>.اسم فامیل</code> · <code>.مین</code>\n"
            "🎟 <b>چالش کارت:</b> <code>.کارت</code> · <code>.بلیط</code> · <code>.کارت راهنما</code> (و «⭐ قابلیت‌های ویژه ← 🎟 چالش کارت»)\n"
            "👇 برای دیدن همه‌ی بازی‌های شرطی و قوانین اسکرو، بخش «🎲 بازی‌های شرطی و قوانین» را باز کن."
        ),
    },
    "card_challenge": {
        "title": "🎟 چالش کارت (.کارت)",
        "parent": "fun",
        "text": (
            "🎟 <b>چالش کارت کاپلی و رفاقتی (.کارت / .بلیط)</b>\n\n"
            "بازی دوطرفه و کاملاً رایگان برای شما و پارتنر یا رفیق‌تان (حتی بدون سلف‌بات برای طرف مقابل):\n\n"
            "• <code>.کارت دعوت</code> / <code>.کارت دعوت رفاقتی</code> — ارسال دعوت‌نامه با ریپلای یا در پی‌وی\n"
            "• <code>.کارت [یادداشت]</code> — ثبت کارت با ریپلای (باز شدن پنل آشتی ۲۴س / ۱۲س / ۶س؛ بستن پنل: +۱۰ و بلیط / +۵ آشتی / -۱۰ بیخیالی یا انقضای خودکار)\n"
            "• <code>.بلیط [دلیل]</code> — هدیه +۱ بلیط جایزه و +۱۰ امتیاز چالش به طرف مقابل (دوطرفه؛ کسر خودکار در <code>.کارت</code> بعدی)\n"
            "• <code>.کارت لقب ‹نام›</code> / <code>.کارت اسم ‹نام›</code> و <code>.کارت لقب حذف</code> — تنظیم لقب سفارشی\n"
            "• <code>.کارت وضعیت</code> — وضعیت همان چالش · <code>.کارت لیست</code> — ارسال خصوصی به پی‌وی @selfer_pro_bot\n"
            "• <code>.کارت ریست</code> (فقط مالک) · <code>.کارت پایان</code> · <code>.کارت راهنما</code>"
        ),
    },
    "betting": {
        "title": "🎲 بازی‌های شرطی و قوانین",
        "parent": "fun",
        "text": "",  # در پایین از _render_betting_section پر می‌شود
    },
    "ai": {
        "title": "🧠 پاسخ هوشمند (AI)",
        "parent": "main",
        "text": "",  # در پایین از _render_ai_section پر می‌شود
    },
    "user": {
        "title": "👤 کاربر · گروه · مالک",
        "parent": "main",
        "text": (
            "👤 <b>کاربر، پروفایل و مالک چت</b>\n\n"
            "پروفایل کاربران را بی‌سروصدا ببین و پیش‌نویس چت بساز — بدون این‌که پیام یا اعلانی برای طرف برود.\n\n"
            "<b>دستورهای `.کاربر`:</b>\n"
            "• <code>.کاربر</code> (روی ریپلای در گروه یا پی‌وی) — شناسایی خودکار فرستنده\n"
            "• <code>.کاربر</code> (در پیام‌های ذخیره‌شده روی پیام فورواردی) — استخراج فرستنده‌ی اصلی\n"
            "• <code>.کاربر 123456789</code> · <code>.کاربر @username</code> · <code>.کاربر +98912…</code>\n"
            "• <code>.کاربر 123456789 کامل</code> — جست‌وجوی عمیق‌تر در چت‌ها\n"
            "• <code>.کاربر 123456789 پیام سلام</code> · <code>.کاربر 123456789 پیش‌نویس سلام</code>\n"
            "• <code>.کاربر سابقه</code> · <code>.کاربر سابقه ‹اسم›</code> · <code>.کاربر سابقه پاکسازی</code>\n"
            "• <code>.کاربر بازیابی</code> · <code>.کاربر دکمه روشن</code> / <code>.کاربر دکمه خاموش</code>\n\n"
            "🏷 <b>گروه/کانال و مالک:</b>\n"
            "• <code>.مالک</code> — لیست گروه‌ها و کانال‌هایت (و «⭐ قابلیت‌های ویژه» در @selfer_pro_bot)\n"
            "• <code>.مالک ‹اسم|یوزرنیم|آیدی|لینک›</code> — کارت کامل گروه یا کانال و مالک آن\n\n"
            "🛡 <b>حریم خصوصی و تحویل:</b>\n"
            "• دستور در چت اصلی بلافاصله پاک می‌شود و کارت همراه دکمه‌های شیشه‌ای («📂 آماده‌کردن چت»، «✉️ نوشتن پیام»، «🔗 لینک چت») به پی‌وی @selfer_pro_bot فرستاده می‌شود (فالبک: پیام‌های ذخیره‌شده).\n"
            "• استثنا: اگر داخل <b>پیام‌های ذخیره‌شده</b> اجرا شود، کارت مستقیماً در همان‌جا نمایش داده می‌شود.\n"
            "• تا دکمه‌ی «✅ ارسال کن» را نزنی، هیچ پیامی برای طرف مقابل نمی‌رود.\n\n"
            "🤫 <b>نجوا (.نجوا):</b>\n"
            "• روی پیام کاربر ریپلای بزن و بفرست <code>.نجوا متن</code> (یا بزن <code>.نجوا متن @username</code>).\n"
            "• در هر چت هم با تایپ <code>@selfer_pro_bot متن</code> از لیست ۸ مخاطب اخیر مستقیم نجوا بفرست (با دکمه «📩 خواندن پیام»، لیست «👀 فضول‌ها» و انقضای ۱۲ساعته/۳روزه)."
        ),
    },
    "enemy": {
        "title": "💬 پاسخ خودکار (دشمن)",
        "parent": "main",
        "text": (
            "💬 <b>پاسخ خودکار (دشمن)</b>\n\n"
            "ابتدا روشن کن: <code>.روشن دشمن</code>\n\n"
            "<code>.دشمن</code> (ریپلای/آیدی) — افزودن · <code>.دشمن حذف</code> — حذف · <code>.لیست دشمن</code> — نمایش لیست\n"
            "<code>.بکنش</code> (ریپلای) — شروع ارسال · <code>.بس</code> — توقف\n\n"
            "🔔 اعلان‌ها به پی‌وی @selfer_pro_bot می‌روند تا چت شلوغ نشود.\n"
            "⚠️ استفاده‌ی افراطی ممکن است باعث محدودیت اکانت شود."
        ),
    },
    "faq": {
        "title": "❓ سوالات و عیب‌یابی",
        "parent": "main",
        "text": (
            "❓ <b>سوالات رایج و عیب‌یابی</b>\n\n"
            "<b>دستور کار نمی‌کند؟</b>\n"
            "• در @selfer_pro_bot وضعیت اتصال اکانت را ببین (باید 🟢 باشد).\n"
            "• قابلیت‌های کلیددار را با <code>.روشن ‹نام›</code> یا پنل روشن کن.\n\n"
            "<b>قابلیت قفل است؟</b>\n"
            "• از منوی اصلی ربات وارد «🛒 فروشگاه» شو یا روی دکمه خرید کارت قفل بزن.\n\n"
            "<b>هوش مصنوعی جواب نمی‌دهد؟</b>\n"
            "• موجودی توکن AI را در «👤 پروفایل من» چک کن یا از «🛒 فروشگاه» توکن بخر.\n\n"
            "<b>لغو هر عملیات در ربات:</b> /cancel"
        ),
    },
}


# ═══════════════════════════════════
# فهرست همه‌ی دستورات (cheat sheet <= 3600 chars)
# ═══════════════════════════════════

COMMANDS: list[tuple[str, str]] = [
    ("دستورات پایه", ""),
    (".راهنما", "راهنما · .راهنما ‹بخش›"),
    (".پنل", "وضعیت قابلیت‌ها"),
    (".روشن ‹نام›", "روشن کردن"),
    (".خاموش ‹نام›", "خاموش کردن"),
    ("فوروارد", ""),
    (".فوروارد ‹مبدأ› به ‹مقصد›", "فوروارد واقعی"),
    (".فوروارد با آیدی ‹مبدأ› به ‹مقصد›", "کپی با مشخصات"),
    (".فوروارد بستن", "آزاد کردن"),
    (".فوروارد حذف", "حذف کامل"),
    ("ذخیره، ترجمه و یادآور", ""),
    (".ذخیره ‹لینک پیام›", "ذخیره پیام/آلبوم"),
    (".جوینر ‹لفت›", "عضویت خودکار کانال‌های ربات"),
    (".استیکر", "استیکر ← عکس/گیف"),
    (".ترجمه / .tr ‹متن|ریپلای›", "ترجمه دکمه‌ای"),
    (".یادم بیار ‹زمان و موضوع›", "یادآور (رجکس/تقویم/AI)"),
    (".یادآورها", "لیست یادآورها"),
    (".حذف یادآور ‹شناسه›", "لغو یادآور"),
    ("مانیتور و بنر", ""),
    (".مانیتور @منبع @مقصد", "کپی پست جدید"),
    (".مانیتور حذف @منبع", "حذف مسیر"),
    (".لیست مانیتور", "لیست مسیرها"),
    (".تنظیم بنر ‹ثانیه›", "ارسال تکراری"),
    (".لیست بنر", "لیست بنر"),
    (".پاکسازی بنر", "حذف بنرها"),
    ("ساعت کنار اسم", ""),
    (".ساعت", "پنل پیش‌نمایش و فونت"),
    (".ساعت روشن / .ساعت خاموش", "روشن/خاموش ساعت"),
    (".ساعت فونت ‹۱-۸›", "انتخاب فونت"),
    ("سرگرمی و بازی‌ها", ""),
    (".تاس ‹عدد›", "تاس ۱ تا ۶"),
    (".تاس ‹ایموجی› ‹عدد›", "🎯🎳🏀⚽🎰"),
    (".قلب ‹۱-۶›", "قلب متحرک"),
    (".گربه", "انیمیشن گربه و قلب"),
    (".بنویس ‹متن›", "انیمیشن تایپ"),
    (".اسپم / .spam ‹عدد› ‹متن›", "ارسال چندباره (سقف ۱۰۰)"),
    (".بازی", "منوی ۶ بازی شرطی و گروهی"),
    (".جاسوس", "جاسوس کیه؟ (۳-۸ نفر)"),
    (".جرات / .حقیقت", "جرأت یا حقیقت"),
    (".دوز", "چهار در ردیف"),
    (".سنگ / .دوئل", "سنگ کاغذ قیچی"),
    (".اسم فامیل", "اسم فامیل گروهی"),
    (".مین", "مین‌روب شرطی"),
    (".کارت / .بلیط", "دعوت، وضعیت، بلیط، لقب، لیست، ریست، پایان"),
    ("هوش مصنوعی", ""),
    (".ai / .پرامپت ‹سوال›", "پرامپت، ویکی‌پدیا و .پرامپت جدید"),
    (".ai روشن / .ai خاموش", "پاسخ خودکار"),
    (".ai شخص ‹جایگاه›", "نقش مخاطب"),
    (".ai نام ‹اسم›", "نام مخاطب"),
    (".ai چرا", "علت سکوت"),
    (".ai سکوت ‹۱-۸›", "ساعت سکوت"),
    (".ai همه روشن", "کل پی‌وی‌ها"),
    (".ai خودکار / .ai دستی", "با/بدون تایید"),
    (".ai سرچ ‹متن›", "جست‌وجو حافظه"),
    (".ai حافظه / سبک‌سازی / فراموش کن", "مدیریت حافظه"),
    (".تنظیم مود ‹نام›", "تنظیم مود"),
    (".تنظیم سطح ‹۰-۳›", "سطح صراحت"),
    (".تنظیم ایموجی ‹۰-۳ یا ایموجی‌ها›", "کنترل ایموجی"),
    ("کاربر و سکوت", ""),
    (".کاربر ‹آیدی عددی›", "کارت پروفایل"),
    (".کاربر @یوزرنیم", "با یوزرنیم"),
    (".کاربر ‹شماره›", "با شماره"),
    (".کاربر سابقه", "لیست کاربران"),
    (".کاربر سابقه ‹اسم›", "جست‌وجو سابقه"),
    (".کاربر بازیابی", "بازیابی ضدحذف"),
    (".کاربر ‹آیدی› پیام ‹متن›", "ارسال با تایید"),
    (".کاربر ‹آیدی› پیش‌نویس ‹متن›", "پیش‌نویس بی‌صدا"),
    (".مالک", "لیست گروه/کانال"),
    (".مالک ‹اسم|یوزرنیم|آیدی›", "کارت و مالک"),
    ("⭐ قابلیت‌های ویژه (پنل)", "شناسنامه و دامپ"),
    (".دشمن", "افزودن دشمن"),
    (".دشمن حذف", "حذف دشمن"),
    (".لیست دشمن", "لیست دشمن"),
    (".بکنش", "ارسال پیاپی"),
    (".بس", "توقف ارسال"),
    (".سکوت", "سکوت کاربر"),
    (".سکوت حذف", "لغو سکوت"),
    (".سکوت لیست", "لیست سکوت‌ها"),
    (".نجوا ‹متن›", "پیام مخفی برای مخاطب"),
]

_LATIN_START_CMD_RE = re.compile(r"^(?:[A-Za-z@/]|(?:\.[A-Za-z]))")


def _format_cmd_line(cmd: str, desc: str) -> str:
    prefix = "\u200f" if _LATIN_START_CMD_RE.match(cmd.lstrip()) else ""
    return f"{prefix}<code>{cmd}</code> — {desc}"


def _commands_text() -> str:
    lines = ["📋 <b>فهرست همه‌ی دستورات</b>\n"]
    for cmd, desc in COMMANDS:
        if not desc:
            lines.append(f"\n<b>— {cmd} —</b>")
        else:
            lines.append(_format_cmd_line(cmd, desc))
    lines.append("\nبرای توضیح کامل هر مورد، بخش مربوطه را در راهنما باز کن.")
    return "\n".join(lines)


# ═══════════════════════════════════
# چیدمان دکمه‌ها و نام‌های مستعار
# ═══════════════════════════════════

MAIN_LAYOUT: list[list[str]] = [
    ["start", "economy"],
    ["account", "sub"],
    ["mgmt", "commands"],
    ["fw"],
    ["protect"],
    ["storage", "save"],
    ["monitor", "banner"],
    ["fun", "clock"],
    ["ai"],
    ["enemy", "user"],
    ["faq"],
]

CHILDREN: dict[str, list[list[str]]] = {
    "fw": [["fw_cmd", "fw_panel"], ["fw_speed", "fw_cache"], ["fw_fix"]],
    "protect": [["anti_delete", "anti_edit"], ["timed", "mute"]],
    "fun": [["betting", "card_challenge"]],
}

ALIASES: dict[str, str] = {
    "شروع": "start", "شروع سریع": "start",
    "اکونومی": "economy", "اقتصاد": "economy", "فروشگاه": "economy",
    "سکه": "economy", "ماموریت": "economy", "ماموریت‌ها": "economy",
    "رفرال": "economy", "دعوت": "economy", "پروفایل": "economy", "سطوح": "economy",
    "economy": "economy", "shop": "economy", "missions": "economy",
    "اکانت": "account", "اتصال": "account", "امنیت": "account",
    "اشتراک": "sub", "خرید": "sub", "تمدید": "sub",
    "مدیریت": "mgmt", "پنل": "mgmt",
    "دستورات": "commands", "همه": "commands", "لیست": "commands",
    "فوروارد": "fw", "فوروارد دستور": "fw_cmd", "دستور فوروارد": "fw_cmd",
    "پنل فوروارد": "fw_panel", "سرعت": "fw_speed", "کش": "fw_cache",
    "گیر": "fw_fix", "گیرکرده": "fw_fix",
    "محافظت": "protect",
    "ضد حذف": "anti_delete", "ضدحذف": "anti_delete",
    "ضد ویرایش": "anti_edit", "ضدویرایش": "anti_edit",
    "تایم‌دار": "timed", "تایمدار": "timed", "تایم دار": "timed",
    "سکوت": "mute", "سایلنت": "mute", "mute": "mute",
    "ذخیره‌سازی": "storage", "ذخیره سازی": "storage", "مقصد": "storage",
    "ذخیره": "save", "لینک": "save", "استیکر": "save", "ترجمه": "save", "یادآور": "save",
    "جوینر": "save", "joiner": "save",
    "مانیتور": "monitor",
    "بنر": "banner",
    "ساعت": "clock", "ساعت کنار اسم": "clock",
    "سرگرمی": "fun", "تاس": "fun", "قلب": "fun", "بازی": "fun", "بازی‌ها": "fun",
    "کارت": "card_challenge", "چالش کارت": "card_challenge", "بلیط": "card_challenge",
    "کاپلی": "card_challenge", "رفاقتی": "card_challenge",
    "شرط‌بندی": "betting", "شرطبندی": "betting", "بلک‌جک": "betting", "بلکجک": "betting",
    "پنالتی": "betting", "رولت": "betting", "پل شیشه‌ای": "betting", "بالا پایین": "betting",
    "betting": "betting", "blackjack": "betting", "hilo": "betting",
    "bridge": "betting", "penalty": "betting", "roulette": "betting",
    "کاربر": "user", "آیدی": "user", "پروفایل کاربر": "user", "کاربر با آیدی": "user",
    "مالک": "user", "گروه": "user", "کانال": "user", "مالک گروه": "user",
    "نجوا": "user", "مخفی": "user", "whisper": "user",
    "دشمن": "enemy", "اسپم": "enemy",
    "هوش مصنوعی": "ai", "ai": "ai", "پاسخ هوشمند": "ai", "پرامپت": "ai", "شخصیت": "ai",
    "سوال": "faq", "سوالات": "faq", "عیب‌یابی": "faq", "مشکل": "faq",
}


def resolve_section(name: str) -> str | None:
    """تبدیل ورودی کاربر (فارسی/کلید) به کلید بخش"""
    name = (name or "").strip().lower().replace("\u200c", "")
    if not name:
        return None
    if name in SECTIONS:
        return name
    normalized = {k.replace("\u200c", ""): v for k, v in ALIASES.items()}
    if name in normalized:
        return normalized[name]
    for alias, key in normalized.items():
        if alias in name or name in alias:
            return key
    return None


def section_text(key: str) -> str:
    if key == "main":
        return MAIN_TEXT
    sec = SECTIONS.get(key)
    return sec["text"] if sec else MAIN_TEXT


def layout_for(key: str) -> tuple[list[list[str]], str | None]:
    """دکمه‌های یک صفحه: (ردیف‌های کلید بخش‌ها، کلید صفحه‌ی بازگشت یا None)"""
    if key == "main":
        return MAIN_LAYOUT, None
    sec = SECTIONS.get(key)
    if not sec:
        return MAIN_LAYOUT, None
    return CHILDREN.get(key, []), sec.get("parent", "main")


def section_title(key: str) -> str:
    if key == "main":
        return "🏠 صفحه اصلی راهنما"
    return SECTIONS.get(key, {}).get("title", key)


def text_index() -> str:
    """نسخه‌ی متنی صفحه اصلی (وقتی دکمه‌ی شیشه‌ای در دسترس نیست)"""
    alias_by_key: dict[str, str] = {}
    for alias, key in ALIASES.items():
        alias_by_key.setdefault(key, alias)
    lines = [MAIN_TEXT, "", "<b>بخش‌ها:</b>"]
    for row in MAIN_LAYOUT:
        for key in row:
            lines.append(
                f"{SECTIONS[key]['title']} → <code>.راهنما {alias_by_key.get(key, key)}</code>"
            )
            for sub_row in CHILDREN.get(key, []):
                for sub in sub_row:
                    lines.append(
                        f"   ↳ {SECTIONS[sub]['title']} → "
                        f"<code>.راهنما {alias_by_key.get(sub, sub)}</code>"
                    )
    return "\n".join(lines)


# ═══════════════════════════════════
# فیلترینگ دسترس‌پذیر و رندر زنده (Phase 3B + 19C-3)
# ═══════════════════════════════════

ADMIN_ONLY_FEATURES: frozenset[str] = frozenset({"emoji_id"})

_SECTION_REQUIREMENTS: dict[str, tuple[str, ...] | None] = {
    "start": None,
    "economy": None,
    "account": None,
    "sub": None,
    "mgmt": None,
    "commands": None,
    "faq": None,
    "fw": ("forward_channel",),
    "fw_cmd": ("forward_channel",),
    "fw_panel": ("forward_channel",),
    "fw_speed": ("forward_channel",),
    "fw_cache": ("forward_channel",),
    "fw_fix": ("forward_channel",),
    "protect": ("anti_delete", "anti_edit", "timed_saver", "mute_user"),
    "anti_delete": ("anti_delete",),
    "anti_edit": ("anti_edit",),
    "timed": ("timed_saver",),
    "mute": ("mute_user",),
    "storage": ("anti_delete", "anti_edit", "timed_saver", "save_from_link", "channel_monitor"),
    "save": ("save_from_link", "sticker_convert", "translate", "joiner"),
    "monitor": ("channel_monitor",),
    "banner": ("banner",),
    "clock": ("name_clock",),
    "fun": ("dice", "heart_animation", "typing_animation", "spam", "inline_games"),
    "betting": ("inline_games",),
    "user": ("user_info", "whisper"),
    "enemy": ("auto_response",),
    "ai": ("ai_reply", "ai_prompt"),
}

_EXACT_CMD_FEATURE_MAP: dict[str, str] = {
    ".راهنما": "help",
    ".پنل": "panel",
    ".روشن ‹نام›": "panel",
    ".خاموش ‹نام›": "panel",
    ".فوروارد ‹مبدأ› به ‹مقصد›": "forward_channel",
    ".فوروارد با آیدی ‹مبدأ› به ‹مقصد›": "forward_channel",
    ".فوروارد بستن": "forward_channel",
    ".فوروارد حذف": "forward_channel",
    ".ذخیره ‹لینک پیام›": "save_from_link",
    ".جوینر ‹لفت›": "joiner",
    ".جوینر": "joiner",
    ".استیکر": "sticker_convert",
    ".ترجمه / .tr ‹متن|ریپلای›": "translate",
    ".یادم بیار ‹زمان و موضوع›": "panel",
    ".یادآورها": "panel",
    ".حذف یادآور ‹شناسه›": "panel",
    ".مانیتور @منبع @مقصد": "channel_monitor",
    ".مانیتور حذف @منبع": "channel_monitor",
    ".لیست مانیتور": "channel_monitor",
    ".تنظیم بنر ‹ثانیه›": "banner",
    ".لیست بنر": "banner",
    ".پاکسازی بنر": "banner",
    ".ساعت": "name_clock",
    ".ساعت روشن / .ساعت خاموش": "name_clock",
    ".ساعت فونت ‹۱-۸›": "name_clock",
    ".تاس ‹عدد›": "dice",
    ".تاس ‹ایموجی› ‹عدد›": "dice",
    ".قلب ‹۱-۶›": "heart_animation",
    ".گربه": "heart_animation",
    ".بنویس ‹متن›": "typing_animation",
    ".اسپم / .spam ‹عدد› ‹متن›": "spam",
    ".بازی": "inline_games",
    ".جاسوس": "inline_games",
    ".جرات / .حقیقت": "inline_games",
    ".دوز": "inline_games",
    ".سنگ / .دوئل": "inline_games",
    ".اسم فامیل": "inline_games",
    ".مین": "inline_games",
    ".ai / .پرامپت ‹سوال›": "ai_prompt",
    ".ai روشن / .ai خاموش": "ai_reply",
    ".ai شخص ‹جایگاه›": "ai_reply",
    ".ai نام ‹اسم›": "ai_reply",
    ".ai چرا": "ai_reply",
    ".ai سکوت ‹۱-۸›": "ai_reply",
    ".ai همه روشن": "ai_reply",
    ".ai خودکار / .ai دستی": "ai_reply",
    ".ai سرچ ‹متن›": "ai_reply",
    ".ai حافظه / سبک‌سازی / فراموش کن": "ai_reply",
    ".تنظیم مود ‹نام›": "ai_reply",
    ".تنظیم سطح ‹۰-۳›": "ai_reply",
    ".تنظیم ایموجی ‹۰-۳ یا ایموجی‌ها›": "ai_reply",
    ".کاربر ‹آیدی عددی›": "user_info",
    ".کاربر @یوزرنیم": "user_info",
    ".کاربر ‹شماره›": "user_info",
    ".کاربر سابقه": "user_info",
    ".کاربر سابقه ‹اسم›": "user_info",
    ".کاربر بازیابی": "user_info",
    ".کاربر ‹آیدی› پیام ‹متن›": "user_info",
    ".کاربر ‹آیدی› پیش‌نویس ‹متن›": "user_info",
    ".مالک": "user_info",
    ".مالک ‹اسم|یوزرنیم|آیدی›": "user_info",
    "⭐ قابلیت‌های ویژه (پنل)": "user_info",
    ".دشمن": "auto_response",
    ".دشمن حذف": "auto_response",
    ".لیست دشمن": "auto_response",
    ".بکنش": "auto_response",
    ".بس": "auto_response",
    ".سکوت": "mute_user",
    ".سکوت حذف": "mute_user",
    ".سکوت لیست": "mute_user",
    ".نجوا": "whisper",
    ".نجوا ‹متن›": "whisper",
    ".کارت / .بلیط": "card_challenge",
}

_ADMIN_HELP_COMMANDS: tuple[tuple[str, str, str], ...] = (
    (".وضعیت", "وضعیت سرور (RAM / CPU / کلاینت‌ها)", "panel"),
    (".ایموجی / .emojiid", "استخراج آیدی ایموجی پرمیوم (ادمین)", "emoji_id"),
)


def _is_feat_visible(
    feat_key: str, allowed_features: AbstractSet[str], is_admin: bool
) -> bool:
    if _registry_is_core_feature(feat_key):
        return True
    if feat_key in ADMIN_ONLY_FEATURES and not is_admin:
        return False
    return feat_key in allowed_features


def command_feature_key(cmd_str: str) -> str | None:
    """یافتن کلید قابلیت برای یک سطر از COMMANDS."""
    if cmd_str in _EXACT_CMD_FEATURE_MAP:
        return _EXACT_CMD_FEATURE_MAP[cmd_str]
    return _registry_feature_for_command(cmd_str)


def filter_help_commands(
    commands: list[tuple[str, str]],
    allowed_features: AbstractSet[str] = frozenset(),
    *,
    is_admin: bool = False,
) -> list[tuple[str, str]]:
    """فیلتر لیست دستورات بر اساس دسترسی کاربر و حذف دسته‌های خالی."""
    groups: list[tuple[str, list[tuple[str, str]]]] = []
    cur_header = ""
    cur_items: list[tuple[str, str]] = []

    for cmd, desc in commands:
        if not desc:
            if cur_items:
                groups.append((cur_header, cur_items))
            cur_header = cmd
            cur_items = []
            continue
        fkey = command_feature_key(cmd)
        if fkey and _is_feat_visible(fkey, allowed_features, is_admin):
            cur_items.append((cmd, desc))

    if cur_items:
        groups.append((cur_header, cur_items))

    if is_admin:
        admin_rows = [
            (cmd, desc)
            for cmd, desc, fkey in _ADMIN_HELP_COMMANDS
            if _is_feat_visible(fkey, allowed_features, is_admin=True)
        ]
        if admin_rows:
            groups.append(("ابزار ادمین", admin_rows))

    out: list[tuple[str, str]] = []
    for hdr, items in groups:
        if hdr:
            out.append((hdr, ""))
        out.extend(items)
    return out


def is_section_visible(
    key: str,
    allowed_features: AbstractSet[str] = frozenset(),
    *,
    is_admin: bool = False,
) -> bool:
    """بررسی قابل‌مشاهده بودن یک بخش راهنما برای کاربر (fail-closed)."""
    if key == "main":
        return True
    if key not in SECTIONS:
        return False
    reqs = _SECTION_REQUIREMENTS.get(key)
    if reqs is None:
        return True
    return any(_is_feat_visible(fk, allowed_features, is_admin) for fk in reqs)


def get_visible_help_categories(
    allowed_features: AbstractSet[str] = frozenset(),
    *,
    is_admin: bool = False,
    parent: str = "main",
) -> list[list[str]]:
    """چیدمان دکمه‌های مجاز برای صفحه اصلی یا یک بخش فرزند (بدون سطر خالی)."""
    raw_rows = MAIN_LAYOUT if parent == "main" else CHILDREN.get(parent, [])
    out: list[list[str]] = []
    for row in raw_rows:
        kept = [
            k for k in row if is_section_visible(k, allowed_features, is_admin=is_admin)
        ]
        if kept:
            out.append(kept)
    return out


def layout_for_user(
    key: str,
    allowed_features: AbstractSet[str] = frozenset(),
    *,
    is_admin: bool = False,
) -> tuple[list[list[str]], str | None]:
    """چیدمان فیلترشده‌ی یک صفحه و کلید والد آن."""
    if key == "main" or not is_section_visible(key, allowed_features, is_admin=is_admin):
        return get_visible_help_categories(allowed_features, is_admin=is_admin, parent="main"), None
    sec = SECTIONS.get(key)
    if not sec:
        return get_visible_help_categories(allowed_features, is_admin=is_admin, parent="main"), None
    rows = get_visible_help_categories(allowed_features, is_admin=is_admin, parent=key)
    return rows, sec.get("parent", "main")


def resolve_section_for_user(
    name: str,
    allowed_features: AbstractSet[str] = frozenset(),
    *,
    is_admin: bool = False,
) -> str | None:
    """جست‌وجوی مستقیم بخش — بخش‌های غیرمجاز دقیقاً مثل بخش ناشناخته رد می‌شوند."""
    key = resolve_section(name)
    if not key:
        return None
    if not is_section_visible(key, allowed_features, is_admin=is_admin):
        return None
    return key


def _render_save_section(allowed_features: AbstractSet[str]) -> str:
    blocks: list[str] = []
    if "save_from_link" in allowed_features:
        blocks.append(
            "🔗 <b>ذخیره از لینک</b>\n"
            "<code>.ذخیره https://t.me/channel/123</code> · <code>.ذخیره https://t.me/c/1234567/89</code>\n"
            "پیام یا کل آلبوم را در همین چت می‌فرستد (حتی کانال‌های با فوروارد بسته — به شرط عضویت در کانال خصوصی)."
        )
    if "sticker_convert" in allowed_features:
        blocks.append(
            "🖼 <b>تبدیل استیکر</b>\n"
            "ریپلای روی استیکر با <code>.استیکر</code> ← تبدیل استیکر معمولی به PNG و ویدیویی به گیف/ویدیو."
        )
    if "translate" in allowed_features:
        blocks.append(
            "🌐 <b>ترجمه هوشمند</b>\n"
            "<code>.ترجمه Hello world</code> یا ریپلای با <code>.ترجمه</code> / <code>.tr</code> برای انتخاب زبان."
        )
    if "joiner" in allowed_features:
        blocks.append(
            "🔗 <b>جوینر خودکار (در پی‌وی ربات‌ها)</b>\n"
            "• <code>.جوینر</code> — عضویت خودکار در کانال‌های قفل ربات + زدن دکمه تایید\n"
            "• <code>.جوینر لفت</code> / <code>.جوینر لفت ‹۱-۹۹۹›</code> — خروج خودکار پس از ۴ دقیقه یا دقیقه‌ی دلخواه\n"
            "• <code>.جوینر لغو</code> — لغو تمام خروج‌های زمان‌بندی‌شده\n"
            "💡 ذخیره خودکار محتوای ربات ← «⭐ قابلیت‌های ویژه ← 🔗 جوینر خودکار»"
        )
    blocks.append(
        "⏰ <b>یادآور هوشمند</b>\n"
        "• <code>.یادم بیار ۳۰ دقیقه دیگه تماس</code> یا <code>.یادم بیار فردا ساعت ۱۰ جلسه</code>\n"
        "• اگر زمان مبهم باشد، تقویم شیشه‌ای جلالی (با فالبک پی‌وی) باز می‌شود؛ برای مشترکین پولی پیش‌هشدار ۳۰ دقیقه‌ای نیز فعال است.\n"
        "• <code>.یادآورها</code> — لیست یادآورها · <code>.حذف یادآور ‹شناسه›</code> — لغو یادآور"
    )
    return "\n\n".join(blocks)


def _render_fun_section(
    allowed_features: AbstractSet[str],
    *,
    bot_username: str | None = None,
) -> str:
    handle = _bot_handle_str(bot_username)
    blocks: list[str] = []
    if "dice" in allowed_features:
        blocks.append(
            "🎲 <b>تاس دلخواه</b>\n"
            "<code>.تاس 6</code> (۱ تا ۶) · <code>.تاس 🎯 6</code> · <code>.تاس 🎳 6</code> · "
            "<code>.تاس 🏀 5</code> · <code>.تاس ⚽ 5</code> · <code>.تاس 🎰 64</code>"
        )
    if "heart_animation" in allowed_features:
        blocks.append(
            "❤️ <b>انیمیشن قلب و گربه</b>\n"
            "<code>.قلب</code> تا <code>.قلب6</code> (اعداد فارسی هم پشتیبانی می‌شوند) · <code>.گربه</code> (انیمیشن ۱۰ فریمی گربه و قلب)."
        )
    if "typing_animation" in allowed_features:
        blocks.append(
            "✍️ <b>انیمیشن تایپ</b>\n"
            "<code>.بنویس سلام، خوبی؟</code> — ارسال متن با افکت تایپ زنده."
        )
    if "spam" in allowed_features:
        blocks.append(
            "🔁 <b>اسپم متن</b>\n"
            "<code>.اسپم 5 سلام</code> یا <code>.spam 5 hello</code> (حداکثر ۱۰۰ پیام با تاخیر ضدبن)."
        )
    if "inline_games" in allowed_features:
        blocks.append(
            "🎮 <b>بازی‌های گروهی و شرطی (🪙 سکه)</b>\n"
            "<code>.بازی</code> · <code>.جاسوس</code> · <code>.جرات</code> / <code>.حقیقت</code> · "
            "<code>.دوز</code> · <code>.سنگ</code> / <code>.دوئل</code> · <code>.اسم فامیل</code> · <code>.مین</code>\n"
            f"با تایپ {handle} در هر چت هم مستقیماً منوی بازی‌ها باز می‌شود. جزئیات ۶ بازی شرطی را در «🎲 بازی‌های شرطی و قوانین» ببین."
        )
    return "\n\n".join(blocks)


def _render_storage_section(
    allowed_features: AbstractSet[str],
    *,
    bot_username: str | None = None,
) -> str:
    handle = _bot_handle_str(bot_username)
    items = [
        label
        for k, label in (
            ("anti_delete", "🗑 ضد حذف"),
            ("anti_edit", "✏️ ضد ویرایش"),
            ("timed_saver", "⏳ تایم‌دار"),
            ("save_from_link", "🔗 ذخیره از لینک"),
        )
        if k in allowed_features
    ]
    lines = [
        "📂 <b>مسیر ذخیره — مقصد هر قابلیت</b>\n",
        f"ربات {handle} ← «📂 مسیر ذخیره» ← انتخاب قابلیت:",
        "• 💾 پیام‌های ذخیره‌شده (پیش‌فرض)",
        "• 📢 کانال یا گروه (<code>@username</code> یا <code>-100…</code>)",
        "• 👑 کانال‌ها و گروه‌های تحت مالکیت خودت\n",
    ]
    if items:
        lines.append("قابلیت‌های دارای مقصد: " + " · ".join(items) + "\n")
    lines.append("💡 پیشنهاد: یک کانال خصوصی اختصاصی بساز تا پیام‌های ذخیره‌شده خلوت بماند.")
    if "channel_monitor" in allowed_features:
        lines.append("همین بخش: مدیریت «📡 مانیتور کانال» را هم دارد.")
    return "\n".join(lines)


def _render_mgmt_section(allowed_features: AbstractSet[str], *, is_admin: bool) -> str:
    toggle_labels = [
        label
        for key, label in (
            ("anti_delete", "ضد حذف"),
            ("anti_edit", "ضد ویرایش"),
            ("timed_saver", "تایم‌دار"),
            ("banner", "بنر"),
            ("auto_response", "دشمن"),
            ("channel_monitor", "مانیتور"),
            ("ai_reply", "هوش مصنوعی"),
            ("name_clock", "ساعت"),
        )
        if _is_feat_visible(key, allowed_features, is_admin)
    ]
    always_labels = [
        label
        for key, label in (
            ("dice", "🎲 تاس"),
            ("heart_animation", "❤️ قلب"),
            ("typing_animation", "✍️ تایپ"),
            ("save_from_link", "🔗 ذخیره از لینک"),
            ("sticker_convert", "🖼 تبدیل استیکر"),
            ("translate", "🌐 ترجمه"),
            ("forward_channel", "📥 فوروارد"),
            ("user_info", "👤 کاربر/مالک"),
            ("mute_user", "🔇 سکوت کاربر"),
            ("spam", "🔁 اسپم"),
            ("inline_games", "🎮 بازی‌ها"),
            ("joiner", "🔗 جوینر"),
        )
        if _is_feat_visible(key, allowed_features, is_admin)
    ]
    lines = (
        [
            "⚙️ <b>مدیریت و دستورات پایه</b>\n",
            "<code>.راهنما</code> — پنل دکمه‌ای راهنما",
            "<code>.راهنما ‹بخش›</code> — مستقیم یک بخش",
            "<code>.پنل</code> — وضعیت قابلیت‌های روشن/خاموش",
            "<code>.وضعیت</code> — وضعیت سرور (RAM / CPU / تعداد کلاینت‌ها)",
        ]
        if is_admin
        else [
            "📋 <b>دستورات پایه</b>\n",
            "<code>.راهنما</code> — پنل دکمه‌ای راهنما",
            "<code>.راهنما ‹بخش›</code> — مستقیم یک بخش",
            "<code>.پنل</code> — وضعیت قابلیت‌های روشن/خاموش",
        ]
    )
    if toggle_labels:
        lines.append("<code>.روشن ‹نام›</code> — روشن کردن قابلیت")
        lines.append("<code>.خاموش ‹نام›</code> — خاموش کردن قابلیت")
        lines.append("\n<b>نام‌های کلیددار:</b>\n" + " · ".join(toggle_labels))
    if always_labels:
        lines.append("\n<b>ابزارهای مستقیم:</b>\n" + " · ".join(always_labels))
    if is_admin and _is_feat_visible("emoji_id", allowed_features, is_admin=True):
        lines.append("\n<b>ابزار ادمین:</b>\n<code>.ایموجی</code> / <code>.emojiid</code> — استخراج document_id ایموجی پرمیوم")
    return "\n".join(lines)


def _render_ai_section(
    allowed_features: AbstractSet[str],
    *,
    is_admin: bool = False,
    econ_snap: dict[str, int] | None = None,
    bot_username: str | None = None,
) -> str:
    eco = _effective_econ_snap(econ_snap)
    handle = _bot_handle_str(bot_username)
    tok_price = int(eco["ai_token_coin_price"])

    reply_block = (
        "🧠 <b>پاسخ هوشمند خودکار</b>\n\n"
        f"۱) در پی‌وی {handle} → 🧠 هوش مصنوعی → «✍️ شخصیت من» را بنویس.\n"
        "۲) در چت مورد نظر بفرست: \u200f<code>.ai روشن</code>\n\n"
        "<b>دستورها:</b>\n"
        "\u200f<code>.ai روشن</code> / <code>.ai خاموش</code> — فعال/غیرفعال در چت\n"
        "\u200f<code>.ai شخص ‹جایگاه›</code> — رفیق، همسر، همکار، خانواده، مشتری، غریبه\n"
        "\u200f<code>.ai نام ‹اسم›</code> — تنظیم نام مخاطب (<code>.ai نام خودکار</code> = بازگشت به تلگرام)\n"
        "\u200f<code>.ai خودکار</code> / <code>.ai دستی</code> — ارسال مستقیم یا پیشنهاد به تو\n"
        "\u200f<code>.ai همه روشن</code> — فعال‌سازی خودکار در پی‌وی‌های تازه\n"
        "\u200f<code>.ai سکوت 1-8</code> · <code>.ai سکوت خاموش</code> — ساعت سکوت به وقت خودت\n"
        "\u200f<code>.ai مکث 90</code> · <code>.ai چرا</code> — تاخیر پاسخ و علت جواب‌ندادن\n"
        "\u200f<code>.ai حافظه</code> · <code>.ai سرچ ‹متن›</code> · <code>.ai سبک‌سازی</code> · <code>.ai فراموش کن</code>\n"
        "<code>.تنظیم مود ‹نام›</code> — عادی، خوشحال، شوخ، رسمی، کاری، عاشقانه، آرام، دعوایی\n"
        "<code>.تنظیم سطح ‹۰-۳›</code> · <code>.تنظیم ایموجی ‹۰-۳ یا ایموجی‌ها›</code>\n"
        f"💡 برای بررسی وضعیت سرویس از {handle} → 🧠 هوش مصنوعی → «🔍 عیب‌یابی» استفاده کن."
    )

    prompt_block = (
        "✨ <b>پرامپت مستقیم AI</b>\n\n"
        "• <code>.پرامپت ‹سوال›</code> یا \u200f<code>.ai ‹سوال›</code> — پشتیبانی از متن، ریپلای، عکس و ویس با حافظه‌ی جداگانه برای هر چت.\n"
        "• <code>.پرامپت جدید</code> یا <code>.پرامپت ریست</code> — پاکسازی حافظه‌ی همین چت و شروع گفت‌وگوی تازه (بدون کسر توکن).\n"
        "• بخش مخفی <code>[[دستور مخفی]]</code> برای فرستادن راهنمای خصوصی به هوش مصنوعی بدون نمایش در خروجی.\n"
        "• همراه عکس واقعی مرجع از ویکی‌پدیا هنگام نیاز (تولید یا ویرایش تصویر مصنوعی توسط هوش مصنوعی غیرفعال است).\n"
        f"• 🪙 <b>توکن هوش مصنوعی:</b> در «👤 پروفایل من» موجودی را ببین و از «🛒 فروشگاه» در {handle} با <b>{tok_price:,} سکه</b> برای هر توکن تهیه کن."
    )

    has_reply = "ai_reply" in allowed_features
    has_prompt = "ai_prompt" in allowed_features
    if has_reply and has_prompt:
        return reply_block + "\n\n" + prompt_block
    if has_reply:
        return reply_block
    if has_prompt:
        return prompt_block
    return MAIN_TEXT


def _render_faq_section(*, is_admin: bool, bot_username: str | None = None) -> str:
    handle = _bot_handle_str(bot_username)
    if is_admin:
        return (
            "❓ <b>سوالات و رفع مشکل (ادمین)</b>\n\n"
            f"<b>دستورها کار نمی‌کنند:</b> وضعیت 🟢 در {handle} و روشن بودن قابلیت را چک کن.\n"
            "<b>هوش مصنوعی:</b> از پنل 🧠 هوش مصنوعی ← «🔍 عیب‌یابی» کمک بگیر؛ در سرور آدرس در "
            "<code>AI_BASE_URL</code> (فایل <code>.env</code>) تنظیم و با "
            "<code>python tools/ai_check.py</code> تست می‌شود.\n"
            "<b>لغو عملیات در ربات:</b> /cancel"
        )
    return SECTIONS["faq"]["text"].replace("@selfer_pro_bot", handle)


def _populate_static_sections() -> None:
    SECTIONS["economy"]["text"] = _build_static_economy_text()
    SECTIONS["betting"]["text"] = _build_static_betting_text()
    SECTIONS["mute"]["text"] = _render_mute_section()
    SECTIONS["storage"]["text"] = _render_storage_section(
        {"anti_delete", "anti_edit", "timed_saver", "save_from_link", "channel_monitor"}
    )
    SECTIONS["save"]["text"] = _render_save_section(
        {"save_from_link", "sticker_convert", "translate", "joiner"}
    )
    SECTIONS["ai"]["text"] = _render_ai_section({"ai_reply", "ai_prompt"})
    SECTIONS["commands"] = {
        "title": "📋 همه دستورات",
        "parent": "main",
        "text": _commands_text(),
    }


_populate_static_sections()


def section_text_for_user(
    key: str,
    allowed_features: AbstractSet[str] = frozenset(),
    *,
    is_admin: bool = False,
    econ_snap: dict[str, int] | None = None,
    bot_username: str | None = None,
    point_locked_features: list[tuple[str, str, int]] | None = None,
) -> str:
    """متن بخش راهنما با فیلتر کامل قابلیت‌های غیرمجاز و داده‌های زنده (کاملاً همگام)."""
    handle = _bot_handle_str(bot_username)
    if key == "main" or not is_section_visible(key, allowed_features, is_admin=is_admin):
        return MAIN_TEXT.replace("@selfer_pro_bot", handle)
    if key == "commands":
        filtered = filter_help_commands(COMMANDS, allowed_features, is_admin=is_admin)
        lines = ["📋 <b>فهرست همه‌ی دستورات</b>\n"]
        for cmd, desc in filtered:
            if not desc:
                lines.append(f"\n<b>— {cmd} —</b>")
            else:
                lines.append(_format_cmd_line(cmd, desc))
        lines.append("\nبرای توضیح کامل هر مورد، بخش مربوطه را در راهنما باز کن.")
        return "\n".join(lines)
    if key == "economy":
        return _render_economy_section(
            econ_snap=econ_snap,
            bot_username=bot_username,
            point_locked_features=point_locked_features,
        )
    if key == "betting":
        return _render_betting_section(econ_snap=econ_snap, bot_username=bot_username)
    if key == "mute":
        return _render_mute_section().replace("@selfer_pro_bot", handle)
    if key == "save":
        return _render_save_section(allowed_features)
    if key == "fun":
        return _render_fun_section(allowed_features, bot_username=bot_username)
    if key == "storage":
        return _render_storage_section(allowed_features, bot_username=bot_username)
    if key == "mgmt":
        return _render_mgmt_section(allowed_features, is_admin=is_admin)
    if key == "ai":
        return _render_ai_section(
            allowed_features,
            is_admin=is_admin,
            econ_snap=econ_snap,
            bot_username=bot_username,
        )
    if key == "faq":
        return _render_faq_section(is_admin=is_admin, bot_username=bot_username)
    return SECTIONS[key]["text"].replace("@selfer_pro_bot", handle)


def text_index_for_user(
    allowed_features: AbstractSet[str] = frozenset(),
    *,
    is_admin: bool = False,
    econ_snap: dict[str, int] | None = None,
    bot_username: str | None = None,
) -> str:
    """نسخه‌ی متنی فهرست بخش‌های مجاز برای کاربر."""
    del econ_snap  # فهرست اندیس نیاز به درج اعداد زنده ندارد؛ امضا برای سازگاری یکسان نگه داشته شده است
    handle = _bot_handle_str(bot_username)
    alias_by_key: dict[str, str] = {}
    for alias, key in ALIASES.items():
        alias_by_key.setdefault(key, alias)
    lines = [MAIN_TEXT.replace("@selfer_pro_bot", handle), "", "<b>بخش‌ها:</b>"]
    for row in get_visible_help_categories(allowed_features, is_admin=is_admin, parent="main"):
        for key in row:
            lines.append(
                f"{SECTIONS[key]['title']} → <code>.راهنما {alias_by_key.get(key, key)}</code>"
            )
            for sub_row in get_visible_help_categories(allowed_features, is_admin=is_admin, parent=key):
                for sub in sub_row:
                    lines.append(
                        f"   ↳ {SECTIONS[sub]['title']} → "
                        f"<code>.راهنما {alias_by_key.get(sub, sub)}</code>"
                    )
    return "\n".join(lines)
