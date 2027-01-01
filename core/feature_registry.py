"""
مرجع واحد تعریف قابلیت‌ها و پلاگین‌ها (Single Source of Truth) برای سیستم دسترسی و سطوح.

قواعد:
  • همه‌ی `key`ها کوتاه و ASCII (حداکثر ۱۶ کاراکتر) هستند تا در `callback_data` زیر ۶۴ بایت جا شوند.
  • قابلیت‌های هسته (`is_core=True`) همیشه فعال‌اند و قابل غیرفعال‌سازی سراسری نیستند.
  • قابلیت‌های AI (`ai_reply`, `ai_prompt`) به صورت پیش‌فرض در همه‌ی ۶ سطح خاموش‌اند
    (`min_default_tier_order=None`) تا مصرف توکن بدون تأیید ادمین رخ ندهد.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class FeatureMeta:
    key: str
    title_fa: str
    category: str
    is_core: bool
    min_default_tier_order: int | None
    plugin_names: tuple[str, ...]
    help_commands: tuple[str, ...]


FEATURES: dict[str, FeatureMeta] = {
    # ── هسته‌ی همیشگی ──
    "panel": FeatureMeta(
        key="panel",
        title_fa="پنل و مدیریت",
        category="core",
        is_core=True,
        min_default_tier_order=1,
        plugin_names=("panel",),
        help_commands=(".پنل", ".روشن", ".خاموش"),
    ),
    "help": FeatureMeta(
        key="help",
        title_fa="راهنما",
        category="core",
        is_core=True,
        min_default_tier_order=1,
        plugin_names=("panel",),
        help_commands=(".راهنما",),
    ),
    "card_challenge": FeatureMeta(
        key="card_challenge",
        title_fa="کارت کاپلی و رفاقتی",
        category="fun",
        is_core=True,
        min_default_tier_order=1,
        plugin_names=("card_challenge",),
        help_commands=(".کارت", ".بلیط"),
    ),

    # ── سطح ۱: ساده (starter) ──
    "dice": FeatureMeta(
        key="dice",
        title_fa="تاس دلخواه",
        category="fun",
        is_core=False,
        min_default_tier_order=1,
        plugin_names=("dice",),
        help_commands=(".تاس",),
    ),
    "heart_animation": FeatureMeta(
        key="heart_animation",
        title_fa="قلب متحرک",
        category="fun",
        is_core=False,
        min_default_tier_order=1,
        plugin_names=("heart_animation",),
        help_commands=(".قلب", ".گربه"),
    ),
    "typing_animation": FeatureMeta(
        key="typing_animation",
        title_fa="انیمیشن تایپ",
        category="fun",
        is_core=False,
        min_default_tier_order=1,
        plugin_names=("typing_animation",),
        help_commands=(".بنویس",),
    ),
    "emoji_id": FeatureMeta(
        key="emoji_id",
        title_fa="استخراج ایموجی پرمیوم",
        category="tools",
        is_core=False,
        min_default_tier_order=1,
        plugin_names=("emoji_id",),
        help_commands=(),
    ),
    "translate": FeatureMeta(
        key="translate",
        title_fa="ترجمه هوشمند",
        category="tools",
        is_core=False,
        min_default_tier_order=1,
        plugin_names=("translate",),
        help_commands=(".ترجمه", ".tr"),
    ),
    "inline_games": FeatureMeta(
        key="inline_games",
        title_fa="بازی‌های گروهی و شرطی",
        category="fun",
        is_core=False,
        min_default_tier_order=1,
        plugin_names=("inline_games",),
        help_commands=(".بازی", ".جاسوس", ".جرات", ".حقیقت", ".دوز", ".سنگ", ".دوئل", ".مین", ".اسم فامیل"),
    ),

    # ── سطح ۲: فعال (active) ──
    "save_from_link": FeatureMeta(
        key="save_from_link",
        title_fa="ذخیره از لینک",
        category="tools",
        is_core=False,
        min_default_tier_order=2,
        plugin_names=("save_from_link",),
        help_commands=(".ذخیره",),
    ),
    "sticker_convert": FeatureMeta(
        key="sticker_convert",
        title_fa="تبدیل استیکر",
        category="tools",
        is_core=False,
        min_default_tier_order=2,
        plugin_names=("sticker_convert",),
        help_commands=(".استیکر",),
    ),
    "name_clock": FeatureMeta(
        key="name_clock",
        title_fa="ساعت کنار اسم",
        category="tools",
        is_core=False,
        min_default_tier_order=2,
        plugin_names=("name_clock",),
        help_commands=(".ساعت", ".ساعت روشن", ".ساعت خاموش", ".ساعت فونت"),
    ),
    "mute_user": FeatureMeta(
        key="mute_user",
        title_fa="سکوت کاربر",
        category="protect",
        is_core=False,
        min_default_tier_order=2,
        plugin_names=("mute_user",),
        help_commands=(".سکوت", ".سکوت حذف", ".سکوت لیست"),
    ),
    "whisper": FeatureMeta(
        key="whisper",
        title_fa="نجوا (پیام مخفی)",
        category="protect",
        is_core=False,
        min_default_tier_order=2,
        plugin_names=("whisper",),
        help_commands=(".نجوا",),
    ),
    "joiner": FeatureMeta(
        key="joiner",
        title_fa="جوینر خودکار",
        category="save",
        is_core=False,
        min_default_tier_order=2,
        plugin_names=("joiner",),
        help_commands=(".جوینر",),
    ),

    # ── سطح ۳: وفادار (loyal) ──
    "anti_delete": FeatureMeta(
        key="anti_delete",
        title_fa="ضد حذف",
        category="protect",
        is_core=False,
        min_default_tier_order=3,
        plugin_names=("anti_delete",),
        help_commands=(),
    ),
    "anti_edit": FeatureMeta(
        key="anti_edit",
        title_fa="ضد ویرایش",
        category="protect",
        is_core=False,
        min_default_tier_order=3,
        plugin_names=("anti_edit",),
        help_commands=(),
    ),
    "timed_saver": FeatureMeta(
        key="timed_saver",
        title_fa="ذخیره تایم‌دار",
        category="protect",
        is_core=False,
        min_default_tier_order=3,
        plugin_names=("timed_saver",),
        help_commands=(),
    ),

    # ── سطح ۴: مشتری ثابت (regular) ──
    "forward_channel": FeatureMeta(
        key="forward_channel",
        title_fa="فوروارد کانال",
        category="forward",
        is_core=False,
        min_default_tier_order=4,
        plugin_names=("forward_channel",),
        help_commands=(".فوروارد", ".فوروارد با آیدی", ".فوروارد حذف", ".فوروارد بستن"),
    ),
    "banner": FeatureMeta(
        key="banner",
        title_fa="بنر تکرارشونده",
        category="automation",
        is_core=False,
        min_default_tier_order=4,
        plugin_names=("banner",),
        help_commands=(".تنظیم بنر", ".لیست بنر", ".پاکسازی بنر"),
    ),
    "user_info": FeatureMeta(
        key="user_info",
        title_fa="اطلاعات کاربر و مالک",
        category="tools",
        is_core=False,
        min_default_tier_order=4,
        plugin_names=("user_info",),
        help_commands=(".کاربر", ".مالک"),
    ),

    # ── سطح ۵: حرفه‌ای (pro) ──
    "channel_monitor": FeatureMeta(
        key="channel_monitor",
        title_fa="مانیتور کانال",
        category="automation",
        is_core=False,
        min_default_tier_order=5,
        plugin_names=("channel_monitor",),
        help_commands=(".مانیتور", ".مانیتور حذف", ".لیست مانیتور"),
    ),
    "auto_response": FeatureMeta(
        key="auto_response",
        title_fa="پاسخ خودکار (دشمن)",
        category="fun",
        is_core=False,
        min_default_tier_order=5,
        plugin_names=("auto_response",),
        help_commands=(".دشمن", ".دشمن حذف", ".لیست دشمن", ".بکنش", ".بس"),
    ),

    # ── سطح ۶: ویژه (vip) ──
    "spam": FeatureMeta(
        key="spam",
        title_fa="اسپم متن",
        category="fun",
        is_core=False,
        min_default_tier_order=6,
        plugin_names=("spam",),
        help_commands=(".اسپم", ".spam"),
    ),

    # ── هوش مصنوعی (پیش‌فرض خاموش در همه‌ی سطوح برای کنترل هزینه) ──
    "ai_reply": FeatureMeta(
        key="ai_reply",
        title_fa="پاسخ هوشمند AI",
        category="ai",
        is_core=False,
        min_default_tier_order=None,
        plugin_names=("ai_reply",),
        help_commands=(
            ".ai روشن",
            ".ai خاموش",
            ".ai شخص",
            ".ai نام",
            ".ai چرا",
            ".ai سکوت",
            ".ai همه روشن",
            ".ai خودکار",
            ".ai دستی",
            ".ai سرچ",
            ".ai حافظه",
            ".تنظیم مود",
            ".تنظیم سطح",
            ".تنظیم ایموجی",
        ),
    ),
    "ai_prompt": FeatureMeta(
        key="ai_prompt",
        title_fa="پرامپت مستقیم AI",
        category="ai",
        is_core=False,
        min_default_tier_order=None,
        plugin_names=("ai_prompt",),
        help_commands=(".پرامپت", ".ai"),
    ),
}

# جدول معکوس مرتب‌شده بر اساس طول دستور (بیشترین تطبیق پیشوندی اول)
_CMD_PAIRS: list[tuple[str, str]] = sorted(
    [
        (cmd.strip().lower(), feat.key)
        for feat in FEATURES.values()
        for cmd in feat.help_commands
        if cmd.strip()
    ],
    key=lambda pair: len(pair[0]),
    reverse=True,
)


def get_feature(key: str) -> FeatureMeta | None:
    """دریافت متادیتای یک قابلیت بر اساس کلید (در صورت ناشناخته‌بودن None)."""
    return FEATURES.get(key)


def list_controllable_features() -> list[FeatureMeta]:
    """فهرست همه‌ی قابلیت‌های غیرهسته‌ای قابل کنترل در پنل ادمین و سطوح."""
    return [f for f in FEATURES.values() if not f.is_core]


def is_core_feature(key: str) -> bool:
    """آیا کلید جزء قابلیت‌های هسته‌ای غیرقابل‌بستن است؟"""
    meta = FEATURES.get(key)
    return bool(meta and meta.is_core)


def feature_for_command(cmd: str) -> str | None:
    """نگاشت یک دستور چت (مثل `.تاس 6` یا `.فوروارد حذف`) به `feature_key` متناظر."""
    norm = " ".join((cmd or "").strip().lower().split())
    if not norm:
        return None
    if not norm.startswith("."):
        norm = f".{norm}"
    for pattern_cmd, feat_key in _CMD_PAIRS:
        if norm == pattern_cmd or norm.startswith(pattern_cmd + " "):
            return feat_key
    return None


def default_features_for_tier_order(sort_order: int) -> dict[str, bool]:
    """نقشه‌ی پیش‌فرض قابلیت‌های غیرهسته‌ای برای یک سطح با ترتیب مشخص."""
    out: dict[str, bool] = {}
    for feat in list_controllable_features():
        req = feat.min_default_tier_order
        out[feat.key] = req is not None and sort_order >= req
    return out
