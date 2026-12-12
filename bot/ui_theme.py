"""
تم یکپارچه‌ی دکمه‌های شیشه‌ای Bot API با پشتیبانی ایمن از `style` (Bot API 9.4).
"""

import inspect
from telegram import InlineKeyboardButton

VALID_STYLES = (None, "primary", "success", "danger")
_HAS_NATIVE_STYLE = "style" in inspect.signature(InlineKeyboardButton.__init__).parameters


def styled_button(
    text: str,
    *,
    style: str | None = None,
    **kwargs,
) -> InlineKeyboardButton:
    """ساخت دکمه‌ی Inline با اعتبارسنجی style و سازگاری با PTB نسخه‌های قدیمی و جدید."""
    if style not in VALID_STYLES:
        raise ValueError(f"Invalid button style {style!r}; expected one of {VALID_STYLES}")

    if _HAS_NATIVE_STYLE:
        if style is not None:
            kwargs["style"] = style
        return InlineKeyboardButton(text, **kwargs)

    if style is not None:
        extra = dict(kwargs.pop("api_kwargs", None) or {})
        extra["style"] = style
        kwargs["api_kwargs"] = extra
    return InlineKeyboardButton(text, **kwargs)
