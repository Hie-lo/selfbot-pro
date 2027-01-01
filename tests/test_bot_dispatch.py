"""
تست مسیریابی هندلرهای ربات کنترلی — بدون نیاز به دیتابیس.

⚠️ چرا این تست وجود دارد: در python-telegram-bot «در هر گروه فقط یک هندلر
اجرا می‌شود». اگر یک هندلر «همه‌گیر» (TypeHandler(Update,...)) وسط گروه ۰
ثبت شود، بقیه‌ی دکمه‌ها و پیام‌ها هرگز اجرا نمی‌شوند و ربات ظاهراً «خاموش»
به‌نظر می‌رسد. این تست تضمین می‌کند هر آپدیت نمونه، دقیقاً به هندلر
درست برسد و هیچ هندلر دیگری جلوی آن را نگیرد.

اجرا:
    python tests/test_bot_dispatch.py
"""

import asyncio
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

os.environ.setdefault("BOT_TOKEN", "1:x")
os.environ.setdefault("ADMIN_TELEGRAM_ID", "42")
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "x")
os.environ.setdefault("DB_NAME", "x")
os.environ.setdefault("DB_USER", "x")
os.environ.setdefault("DB_PASS", "x")
os.environ.setdefault("ENCRYPTION_KEY", "pX3q1n2ZfJm6c0Yw4tY9sQk0gk8e3m3yF6Qe9m0sV1A=")

from telegram import CallbackQuery, Chat, Message, Update, User   # noqa: E402
from telegram.ext import Application                               # noqa: E402

from bot.handlers import register_handlers                         # noqa: E402

USER = User(id=99, first_name="T", is_bot=False)
CHAT = Chat(id=99, type=Chat.PRIVATE)


def cb_update(data: str) -> Update:
    q = CallbackQuery(id="1", from_user=USER, chat_instance="ci", data=data)
    q._unfreeze()
    q.message = Message(message_id=1, date=None, chat=CHAT)
    q.message._unfreeze()
    u = Update(update_id=1, callback_query=q)
    u._unfreeze()
    return u


def text_update(text: str = "سلام") -> Update:
    m = Message(message_id=2, date=None, chat=CHAT, from_user=USER, text=text)
    m._unfreeze()
    u = Update(update_id=2, message=m)
    u._unfreeze()
    return u


# آپدیت نمونه → نام هندلری که باید *اولین* تطبیق باشد
EXPECTED = {
    "callback:panel": ("^panel$", "cb_panel"),
    "callback:features": ("^features$", "cb_features"),
    "callback:toggle_anti_delete": ("^toggle_", "cb_toggle_feature"),
    "callback:subscription": ("^subscription$", "cb_subscription"),
    "callback:mute:del:-100123:456": (r"^mute:del:", "cb_mute_unmute"),
    "callback:nc:m:p:1": (r"^nc:", "cb_name_clock"),
    "callback:bet:st:bj:99:ab12:25": (r"^bet:", "cb_betting_games"),
    "callback:bet:bj:hit:12": (r"^bet:", "cb_betting_games"),
    "callback:bet:bj:new:99": (r"^bet:", "cb_betting_games"),
    "callback:bet:st:hl:99:ab12:25": (r"^bet:", "cb_betting_games"),
    "callback:bet:hl:hi:12:0": (r"^bet:", "cb_betting_games"),
    "callback:bet:st:br:99:ab12:25": (r"^bet:", "cb_betting_games"),
    "callback:bet:br:l:12:0": (r"^bet:", "cb_betting_games"),
    "callback:bet:st:pn:99:ab12:25": (r"^bet:", "cb_betting_games"),
    "callback:bet:pn:join:12": (r"^bet:", "cb_betting_games"),
    "callback:bet:pn:k:12:0:l": (r"^bet:", "cb_betting_games"),
    "callback:bet:st:rr:99:ab12:25": (r"^bet:", "cb_betting_games"),
    "callback:bet:rr:p:12:0": (r"^bet:", "cb_betting_games"),
    "callback:bet:rr:to:12:0": (r"^bet:", "cb_betting_games"),
    "callback:da:menu": (r"^da:", "cb_dice_arcade"),
    "callback:da:new:sl": (r"^da:", "cb_dice_arcade"),
    "callback:ab:list": (r"^ab:", "cb_auto_backup"),
    "callback:ab:det:5": (r"^ab:", "cb_auto_backup"),
    "callback:wh:read:AbCdEf123456": (r"^wh:read:", "cb_whisper_read"),
    "callback:wh:snoop:AbCdEf123456": (r"^wh:snoop:", "cb_whisper_snoop"),
    "callback:wh:r:abcdef1234": (r"^wh:r:", "cb_whisper_legacy"),
    "callback:card:acc:12": (r"^card:", "cb_card_challenge"),
    "callback:card:res:12:bonus": (r"^card:", "cb_card_challenge"),
    "callback:card:res:12:reconcile": (r"^card:", "cb_card_challenge"),
    "callback:card:res:12:dismiss": (r"^card:", "cb_card_challenge"),
    "callback:card:arch:12:0": (r"^card:", "cb_card_challenge"),
    "callback:shop:info:whisper": (r"^shop:info:([A-Za-z0-9_:-]+)$", "cb_shop_info"),
    "callback:shop:info:tok_1": (r"^shop:info:([A-Za-z0-9_:-]+)$", "cb_shop_info"),
    "callback:mission:ch_join:menu": (r"^mission:ch_(?:join:(?:menu|start)|boost:menu)$", "cb_channel_mission"),
    "callback:mission:ch_join:start": (r"^mission:ch_(?:join:(?:menu|start)|boost:menu)$", "cb_channel_mission"),
    "callback:mission:ch_boost:menu": (r"^mission:ch_(?:join:(?:menu|start)|boost:menu)$", "cb_channel_mission"),
    "callback:admin_promo_channel": (r"^admin_promo_channel$", "cb_admin_promo_channel"),
    "callback:admin_promo_rw_join": (r"^admin_promo_rw_(join|boost)$", "cb_admin_promo_rw"),
    "callback:up:shop": ("^up:", "cb_user_profile_actions"),
    "callback:up:home": ("^up:", "cb_user_profile_actions"),
    "callback:up:missions": ("^up:", "cb_user_profile_actions"),
    "callback:up:mis_checkin": ("^up:", "cb_user_profile_actions"),
    "callback:up:mis_claim:daily_play_2": ("^up:", "cb_user_profile_actions"),
    "callback:ae:es:games": ("^ae:", "cb_admin_entitlements"),
    "callback:ae:etog:referral_enabled": ("^ae:", "cb_admin_entitlements"),
    "callback:ae:rst:all:adm": ("^ae:", "cb_admin_entitlements"),
    "callback:ae:rstc:games": ("^ae:", "cb_admin_entitlements"),
    "callback:ae:bt:1": ("^ae:", "cb_admin_entitlements"),
    "callback:ae:etog:bet_game_mines_enabled": ("^ae:", "cb_admin_entitlements"),
    "callback:ae:rst:btier:1": ("^ae:", "cb_admin_entitlements"),
    "callback:ae:rstc:btier:1": ("^ae:", "cb_admin_entitlements"),
    "callback:help": ("^help$", "cb_help"),
    "callback:tr:fa:tok:99": (r"^tr:", "cb_translate_pick"),
    "callback:admai_5": (r"^admai_\d+$", "cb_admin_ai_access"),
    "callback:adm_ai_prompt:5": (r"^adm_ai_prompt:\d+$", "cb_admin_ai_prompt_access"),
    "callback:adm_adpv:5": (r"^adm_adpv:\d+$", "cb_admin_antidelete_pv_notify"),
    "callback:admin_back": (r"^admin_back$", "cb_admin"),
    "callback:adm_server_snapshot": (r"^adm_server_snapshot(?::confirm)?$", "cb_admin_server_snapshot"),
    "callback:adm_server_snapshot:confirm": (r"^adm_server_snapshot(?::confirm)?$", "cb_admin_server_snapshot"),
    "callback:admin_toggle_trans_engine": ("^admin_toggle_trans_engine$", "cb_admin_toggle_trans_engine"),
    "callback:ai:menu": ("^ai:", "route_ai_callbacks"),
    "callback:ai:tone:2": ("^ai:", "route_ai_callbacks"),
    "callback:ai:allpvt": ("^ai:", "route_ai_callbacks"),
    "callback:ai:quiet": ("^ai:", "route_ai_callbacks"),
    "callback:ai:fallback": ("^ai:", "route_ai_callbacks"),
    "callback:ai:idle": ("^ai:", "route_ai_callbacks"),
    "callback:ai_send:7": (r"^ai_(send|edit|drop):", "route_ai_callbacks"),
    "callback:ai_drop:7": (r"^ai_(send|edit|drop):", "route_ai_callbacks"),
    "callback:u:draft:123": (r"^u:", "route_user_callbacks"),
    "callback:u:msg:123": (r"^u:", "route_user_callbacks"),
    "callback:u:send:123": (r"^u:", "route_user_callbacks"),
    "callback:u:hist:1": (r"^u:", "route_user_callbacks"),
    "callback:u:card:555": (r"^u:", "route_user_callbacks"),
    "callback:sp:menu": (r"^sp:", "route_special_callbacks"),
    "callback:sp:own": (r"^sp:", "route_special_callbacks"),
    "callback:sp:l:ch:1": (r"^sp:", "route_special_callbacks"),
    "callback:sp:p:5": (r"^sp:", "route_special_callbacks"),
    "callback:sp:f:5": (r"^sp:", "route_special_callbacks"),
    "callback:sp:mg:5:saved": (r"^sp:", "route_special_callbacks"),
    "callback:sp:cc:home": (r"^sp:", "route_special_callbacks"),
    "callback:sp:cc:det:5": (r"^sp:", "route_special_callbacks"),
    "callback:sp:cc:rst:5": (r"^sp:", "route_special_callbacks"),
    "callback:sp:cc:rstc:5": (r"^sp:", "route_special_callbacks"),
    "callback:sp:cc:endc:5": (r"^sp:", "route_special_callbacks"),
    "callback:sp:cc:help": (r"^sp:", "route_special_callbacks"),
    "text:سلام": (None, "handle_text_router"),
    "text:.ai روشن": (None, "handle_text_router"),
}

DATA = {
    "callback:panel": "panel",
    "callback:features": "features",
    "callback:toggle_anti_delete": "toggle_anti_delete",
    "callback:subscription": "subscription",
    "callback:mute:del:-100123:456": "mute:del:-100123:456",
    "callback:nc:m:p:1": "nc:m:p:1",
    "callback:bet:st:bj:99:ab12:25": "bet:st:bj:99:ab12:25",
    "callback:bet:bj:hit:12": "bet:bj:hit:12",
    "callback:bet:bj:new:99": "bet:bj:new:99",
    "callback:bet:st:hl:99:ab12:25": "bet:st:hl:99:ab12:25",
    "callback:bet:hl:hi:12:0": "bet:hl:hi:12:0",
    "callback:bet:st:br:99:ab12:25": "bet:st:br:99:ab12:25",
    "callback:bet:br:l:12:0": "bet:br:l:12:0",
    "callback:bet:st:pn:99:ab12:25": "bet:st:pn:99:ab12:25",
    "callback:bet:pn:join:12": "bet:pn:join:12",
    "callback:bet:pn:k:12:0:l": "bet:pn:k:12:0:l",
    "callback:bet:st:rr:99:ab12:25": "bet:st:rr:99:ab12:25",
    "callback:bet:rr:p:12:0": "bet:rr:p:12:0",
    "callback:bet:rr:to:12:0": "bet:rr:to:12:0",
    "callback:da:menu": "da:menu",
    "callback:da:new:sl": "da:new:sl",
    "callback:ab:list": "ab:list",
    "callback:ab:det:5": "ab:det:5",
    "callback:wh:read:AbCdEf123456": "wh:read:AbCdEf123456",
    "callback:wh:snoop:AbCdEf123456": "wh:snoop:AbCdEf123456",
    "callback:wh:r:abcdef1234": "wh:r:abcdef1234",
    "callback:card:acc:12": "card:acc:12",
    "callback:card:res:12:bonus": "card:res:12:bonus",
    "callback:card:res:12:reconcile": "card:res:12:reconcile",
    "callback:card:res:12:dismiss": "card:res:12:dismiss",
    "callback:card:arch:12:0": "card:arch:12:0",
    "callback:shop:info:whisper": "shop:info:whisper",
    "callback:shop:info:tok_1": "shop:info:tok_1",
    "callback:mission:ch_join:menu": "mission:ch_join:menu",
    "callback:mission:ch_join:start": "mission:ch_join:start",
    "callback:mission:ch_boost:menu": "mission:ch_boost:menu",
    "callback:admin_promo_channel": "admin_promo_channel",
    "callback:admin_promo_rw_join": "admin_promo_rw_join",
    "callback:up:shop": "up:shop",
    "callback:up:home": "up:home",
    "callback:up:missions": "up:missions",
    "callback:up:mis_checkin": "up:mis_checkin",
    "callback:up:mis_claim:daily_play_2": "up:mis_claim:daily_play_2",
    "callback:ae:es:games": "ae:es:games",
    "callback:ae:etog:referral_enabled": "ae:etog:referral_enabled",
    "callback:ae:rst:all:adm": "ae:rst:all:adm",
    "callback:ae:rstc:games": "ae:rstc:games",
    "callback:ae:bt:1": "ae:bt:1",
    "callback:ae:etog:bet_game_mines_enabled": "ae:etog:bet_game_mines_enabled",
    "callback:ae:rst:btier:1": "ae:rst:btier:1",
    "callback:ae:rstc:btier:1": "ae:rstc:btier:1",
    "callback:help": "help",
    "callback:tr:fa:tok:99": "tr:fa:tok:99",
    "callback:admai_5": "admai_5",
    "callback:adm_ai_prompt:5": "adm_ai_prompt:5",
    "callback:adm_adpv:5": "adm_adpv:5",
    "callback:admin_back": "admin_back",
    "callback:adm_server_snapshot": "adm_server_snapshot",
    "callback:adm_server_snapshot:confirm": "adm_server_snapshot:confirm",
    "callback:admin_toggle_trans_engine": "admin_toggle_trans_engine",
    "callback:ai:menu": "ai:menu",
    "callback:ai:tone:2": "ai:tone:2",
    "callback:ai:allpvt": "ai:allpvt",
    "callback:ai:quiet": "ai:quiet",
    "callback:ai:fallback": "ai:fallback",
    "callback:ai:idle": "ai:idle",
    "callback:ai_send:7": "ai_send:7",
    "callback:ai_drop:7": "ai_drop:7",
    "callback:u:draft:123": "u:draft:123",
    "callback:u:msg:123": "u:msg:123",
    "callback:u:send:123": "u:send:123",
    "callback:u:hist:1": "u:hist:1",
    "callback:u:card:555": "u:card:555",
    "callback:sp:menu": "sp:menu",
    "callback:sp:own": "sp:own",
    "callback:sp:l:ch:1": "sp:l:ch:1",
    "callback:sp:p:5": "sp:p:5",
    "callback:sp:f:5": "sp:f:5",
    "callback:sp:mg:5:saved": "sp:mg:5:saved",
    "callback:sp:cc:home": "sp:cc:home",
    "callback:sp:cc:det:5": "sp:cc:det:5",
    "callback:sp:cc:rst:5": "sp:cc:rst:5",
    "callback:sp:cc:rstc:5": "sp:cc:rstc:5",
    "callback:sp:cc:endc:5": "sp:cc:endc:5",
    "callback:sp:cc:help": "sp:cc:help",
    "callback:sp:jn:menu": "sp:jn:menu",
}


def first_handler_name(app, update) -> str | None:
    """اولین هندلری که در گروه اصلی این آپدیت را قبول می‌کند"""
    for group in sorted(app.handlers):
        if group < 0:
            continue
        for handler in app.handlers[group]:
            try:
                check = handler.check_update(update)
            except Exception:
                continue
            if check is not None and check is not False:
                cb = getattr(handler, "callback", None)
                return getattr(cb, "__name__", type(handler).__name__)
    return None


def catch_all_in_main_group(app) -> list[str]:
    """
    هندلرهای «همه‌گیر» در گروه اصلی — این‌ها بقیه را می‌بلعند و ممنوع‌اند
    (به‌جز آخرین هندلر گروه).
    """
    bad = []
    for group in sorted(app.handlers):
        if group < 0:
            continue
        handlers = app.handlers[group]
        for h in handlers[:-1]:          # آخرین هندلر گروه مشکلی ندارد
            w = [h.check_update(u) is not False and h.check_update(u) is not None
                 for u in (cb_update("هرچیزی"), text_update("هرچیزی"))]
            if all(w):
                cb = getattr(h, "callback", None)
                bad.append(getattr(cb, "__name__", type(h).__name__))
    return bad


async def main():
    app = Application.builder().token("1:x").build()

    # ⚠️ مهم: دقیقاً مثل main.py صدا زده می‌شود (بدون await).
    # اگر register_handlers روزی async شود و main.py آن را await نکند،
    # ربات بالا می‌آید ولی صفر هندلر دارد و کاملاً ساکت می‌ماند.
    import inspect
    _res = register_handlers(app)
    if inspect.isawaitable(_res):
        await _res

    results = []

    # ۰) هندلرها واقعاً ثبت شده‌اند؟ (مسیر صدا زدن main.py)
    total = sum(len(g) for g in app.handlers.values())
    import inspect as _ins
    results.append(("register_handlers همگام است (خطر «صفر هندلر»)",
                    not _ins.iscoroutinefunction(register_handlers),
                    "async است و main.py await نمی‌کند → ربات ساکت!"))
    results.append(("با صدا زدن مثل main.py هندلر ثبت می‌شود", total > 0, f"total={total}"))

    # ۱) هیچ هندلر همه‌گیری نباید وسط گروه اصلی باشد
    bad = catch_all_in_main_group(app)
    results.append(("هیچ هندلر همه‌گیری وسط گروه اصلی نیست", not bad, str(bad)))

    # ۲) هر آپدیت نمونه باید به هندلر درست برسد
    for key, (pattern, expected) in EXPECTED.items():
        update = text_update(key.split(":", 1)[1]) if key.startswith("text:") else cb_update(DATA[key])
        got = first_handler_name(app, update)
        results.append((f"{key} → {expected}", got == expected, f"got={got}"))

    # ۳) هندلر ai نباید آپدیت‌های غیر-AI را بردارد
    for data in ("panel", "features", "help", "hlp:main:1", "noop"):
        got = first_handler_name(app, cb_update(data))
        results.append((f"آپدیت «{data}» به هندلر AI نمی‌رود",
                        got != "route_ai_callbacks", f"got={got}"))

    # ۳.۴) هندلر پنل کاربر (u:*) نباید بقیه را بردارد
    for data in ("panel", "features", "ai:menu", "noop", "u", "x:u:1"):
        got = first_handler_name(app, cb_update(data))
        results.append((f"آپدیت «{data}» به route_special_callbacks نمی‌رود",
                        got != "route_special_callbacks", f"got={got}"))

    for data in ("panel", "features", "ai:menu", "noop", "u", "x:sp:1"):
        got = first_handler_name(app, cb_update(data))
        results.append((f"آپدیت «{data}» به route_user_callbacks نمی‌رود",
                        got != "route_user_callbacks", f"got={got}"))

    user_groups = [g for g, hs in app.handlers.items()
                   if any(getattr(getattr(h, "callback", None), "__name__", "") == "route_user_callbacks"
                          for h in hs)]
    results.append(("دکمه‌های پنل کاربر در گروه جدا هستند (ضد بلعیده‌شدن)",
                    user_groups == [1], f"groups={user_groups}"))

    sp_groups = [g for g, hs in app.handlers.items()
                 if any(getattr(getattr(h, "callback", None), "__name__", "")
                        == "route_special_callbacks" for h in hs)]
    results.append(("دکمه‌های قابلیت‌های ویژه در گروه جدا هستند (ضد بلعیده‌شدن)",
                    sp_groups == [1], f"groups={sp_groups}"))

    # ۳.۵) هندلرهای AI باید در گروه جدا باشند (نه گروه ۰)
    ai_groups = [g for g, hs in app.handlers.items()
                 if any(getattr(getattr(h, "callback", None), "__name__", "") == "route_ai_callbacks"
                        for h in hs)]
    results.append(("دکمه‌های AI در گروه جدا هستند (ضد بلعیده‌شدن)",
                    ai_groups == [1], f"groups={ai_groups}"))

    # ۳.۶) دکمه‌های بی‌خاصیت («پنل مدیریت» و «وضعیت») حذف شده و بقیه‌ی دکمه‌ها هستند
    from bot.keyboards import main_menu_kb
    from core.feature_registry import FEATURES
    kb = str(main_menu_kb(has_account=True, is_admin=False, allowed_features=set(FEATURES)))
    results.append(("دکمه‌ی «پنل مدیریت» حذف شده", "پنل مدیریت" not in kb, kb[:100]))
    results.append(("دکمه‌ی بی‌مصرف «وضعیت» از منوی کاربر حذف شده", "'status'" not in kb and "📊 وضعیت" not in kb, kb[:160]))
    from bot.user_profile import profile_kb
    pk = str(profile_kb(has_account=True))
    results.append(("دکمه‌های مفید منو سرجایشان هستند",
                    all(k in kb for k in ("features", "storage", "ai:menu",
                                          "user_profile", "up:missions", "up:shop", "subscription", "help"))
                    and "disconnect" in pk, kb[:160]))
    results.append(("دکمه‌ی «قابلیت‌های ویژه» در منو هست",
                    "sp:menu" in kb, kb[:200]))
    picker_registered = any(
        getattr(getattr(h, "callback", None), "__name__", "") == "handle_shared_chat_picker"
        for h in app.handlers.get(0, [])
    )
    results.append(("هندلر انتخابگر بومی چت (CHAT_SHARED) ثبت شده", picker_registered, ""))

    # ۴) تعداد هندلرهای گروه اصلی تغییری نکرده باشد (ضد حذف ناخواسته)
    n_main = sum(len(app.handlers[g]) for g in app.handlers if g >= 0)
    results.append(("تعداد هندلرهای گروه ≥ ۶۰", n_main >= 60, str(n_main)))

    ok = sum(1 for _, o, _ in results if o)
    for name, passed, extra in results:
        print(("✅ " if passed else "❌ ") + name + (f"   ({extra})" if not passed and extra else ""))
    print(f"\n{ok}/{len(results)} تست موفق")
    if ok != len(results):
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
