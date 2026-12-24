"""
موتور بازی‌های شیشه‌ای داخل چت (Phase 9):
  1. جاسوس کیه؟ (Spyfall: ۳ تا ۸ نفر)
  2. جرأت یا حقیقت گروهی (Truth or Dare: ۲ تا ۱۰ نفر)
  3. چهار در یک ردیف (Connect 4: ۲ نفر، صفحه ۶×۷)
  4. دوئل سنگ‌کاغذقیچی (RPS Best-of-3: ۲ نفر)
  5. مین‌روب شرطی (Mines: ۱ نفر، ۵×۵ علیه بانک با سقف ضریب ۲۵x و سقف جایزه ۱۲٬۵۰۰ سکه)

تضمین‌های معماری:
  • تولید تصادفی امن رمزنگاری‌شده (`secrets.SystemRandom`)
  • نگاشت کوتاه `game_id` (۸ کاراکتر hex) <-> `msg_key` برای ماندن `callback_data` زیر ۶۴ بایت
  • قفل per-`msg_key` هنگام ساخت بازی + قفل per-`game_id` در هر اکشن + گارد یک‌باره‌پرداخت (`settled`)
  • پاک‌سازی خودکار بازی‌های رهاشده (TTL = ۱۰ دقیقه و سقف ۵۰۰ بازی هم‌زمان در RAM)
"""

from __future__ import annotations

import asyncio
import math
import secrets
import time
import weakref
from dataclasses import dataclass, field

from core.economy_config import MINES_PAID_STAKES, MINES_VALID_STAKES, get_tier_economy

IDLE_EXPIRY_SECONDS = 600.0
MAX_ACTIVE_GAMES = 500
CANCELLED_TTL_SECONDS = 600.0

_RNG = secrets.SystemRandom()

# ═══════════════════════════════════════════════════
# داده‌های بازی (مکان‌ها و سوالات فارسی)
# ═══════════════════════════════════════════════════

SPYFALL_LOCATIONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("✈️ فرودگاه", ("خلبان", "مهماندار", "مسافر", "مامور گمرک", "تکنسین پرواز", "کنترلر برج", "باربر", "پلیس فرودگاه")),
    ("🏥 بیمارستان", ("پزشک جراح", "پرستار", "بیمار", "داروساز", "تکنسین آزمایشگاه", "پذیرش", "راننده آمبولانس", "رزیدنت")),
    ("🏦 بانک", ("رئیس شعبه", "تحویلدار", "مشتری", "نگهبان", "مشاور وام", "حسابرس", "متصدی گاوصندوق", "تعمیرکار سیستم")),
    ("🚀 ایستگاه فضایی", ("فرمانده", "مهندس پرواز", "پژوهشگر", "پزشک فضایی", "خلبان شاتل", "ربات‌شناس", "اپراتور ارتباطات", "گردشگر فضایی")),
    ("🚢 کشتی کروز", ("کاپیتان", "آشپز", "مسافر VIP", "موزیسین", "نجات‌غریق", "ملوان", "مهماندار کابین", "عکاس")),
    ("🏫 مدرسه", ("مدیر", "معلم ریاضی", "دانش‌آموز", "ناظم", "سرایدار", "کتابدار", "مشاور", "والدین")),
    ("🍽 رستوران لوکس", ("سرآشپز", "گارسون", "مشتری", "منتقد غذا", "صندوقدار", "ظرف‌شور", "مدیر سالن", "پیک")),
    ("🎬 استودیو سینما", ("کارگردان", "بازیگر نقش اول", "فیلم‌بردار", "گریمور", "صدابردار", "بدلکار", "منشی صحنه", "تهیه‌کننده")),
    ("🚓 کلانتری", ("کارآگاه", "افسر نگهبان", "وکیل", "متهم", "شاهد", "بایگان", "بازجو", "پلیس ترافیک")),
    ("🏖 ساحل دریا", ("نجات‌غریق", "موج‌سوار", "فروشنده بستنی", "آفتاب‌گیر", "عکاس", "غواص", "قایقران", "توریست")),
    ("🚇 مترو", ("راهبر قطار", "مسافر", "فروشنده بلیط", "نگهبان ایستگاه", "نوازنده خیابانی", "تعمیرکار ریل", "بازرس", "پاکبان")),
    ("🏟 ورزشگاه", ("بازیکن", "داور", "مربی", "تماشاگر", "گزارشگر", "عکاس ورزشی", "پزشک تیم", "فروشنده تنقلات")),
    ("🏨 هتل ۵ ستاره", ("مسافر", "رسپشن", "بل‌بوی", "خدمه‌اتاق", "مدیر هتل", "آشپز صبحانه", "دره‌بان", "توریست")),
    ("🏰 موزه تاریخی", ("راهنمای تور", "نگهبان گالری", "مرمت‌کار", "بازدیدکننده", "عکاس", "مدیر موزه", "باستان‌شناس", "دانشجو")),
    ("🚂 قطار شبانه", ("لکوموتیوران", "رئیس قطار", "مسافر کوپه", "مهماندار بوفه", "پلیس راه", "توریست", "تاجر", "تعمیرکار")),
    ("🎪 سیرک", ("آکروبات‌باز", "شعبده‌باز", "دلقک", "رام‌کننده", "تماشاگر", "مسئول بلیط", "نورپرداز", "مدیر برنامه")),
    ("🏔 پیست اسکی", ("مربی اسکی", "اسکی‌باز", "مسئول تله‌کابین", "امدادگر", "فروشنده تجهیزات", "توریست", "عکاس", "کافه‌دار")),
    ("🧪 آزمایشگاه مخفی", ("دانشمند ارشد", "دستیار پژوهش", "نگهبان امنیتی", "تکنسین راکتور", "بازرس", "مهندس ژنتیک", "مسئول داده", "پاکساز")),
    ("🌋 زیردریایی", ("ناخدا", "اپراتور سونار", "مهندس موتور", "آشپز", "افسر سلاح", "تکنسین اتمی", "پزشک", "دیده بان")),
    ("🛍 مرکز خرید", ("فروشنده بوتیک", "خریدار", "نگهبان", "مسئول کافه", "صندوقدار", "پیک", "مدیر مجتمع", "توریست")),
    ("⛰ کمپ کوهستان", ("راهنمای کوه", "کوهنورد", "عکاس طبیعت", "جنگلبان", "پزشک امداد", "چوپان", "گردشگر", "آشپز کمپ")),
    ("📻 ایستگاه رادیو", ("مجری", "صدابردار", "مهمان برنامه", "تدوینگر", "خبرنگار", "مدیر پخش", "منشی", "شنونده برنده")),
)

TRUTH_PROMPTS: tuple[str, ...] = (
    "آخرین باری که یواشکی یک پیام رو سین زدی و جواب ندادی کی بود و چرا؟",
    "عجیب‌ترین بهانه‌ای که تا حالا برای دیر رسیدن یا پیچوندن آوردی چی بوده؟",
    "بزرگ‌ترین سوتی که جلو جمع دادی چی بود؟",
    "اگه الان مجبور باشی آخرین اسکرین‌شات گالریت رو توضیح بدی، چیه؟",
    "کدوم عادتت رو دوست داری بقیه نفهمن؟",
    "تا حالا شده وسط چت اشتباهی برای یه نفر دیگه پیام بفرستی؟ چی نوشته بودی؟",
    "توی این گروه با کی راحت‌تر می‌تونی تا صبح حرف بزنی؟",
    "بدترین هدیه‌ای که گرفتی ولی مجبور شدی لبخند بزنی چی بوده؟",
    "بزرگ‌ترین ترس خنده‌دارت چیه؟",
    "اگه قرار بود یک روز جای یکی از اعضای این گروه باشی، کی رو انتخاب می‌کردی؟",
    "تاحالا شده الکی وانمود کنی خوابیدی تا از چت فرار کنی؟",
    "عجیب‌ترین غذایی که دوست داری ولی بقیه ازش بدشون میاد چیه؟",
    "آخرین سرچ عجیب یا خنده‌دارت توی گوگل چی بوده؟",
    "اگه ۱۰۰ میلیون تومان همین الان بهت بدن که فردا خرجش کنی، اول چی می‌خری؟",
    "چه چیزی تو شخصیتت هست که اولش همه فکر می‌کنن برعکسشه؟",
    "تا حالا شده از ترس سوسک یا حشره فرار کنی؟ تعریف کن!",
    "به‌نظرت خنده‌دارترین عضو این گروه کیه؟",
    "کدوم فیلم یا انیمیشن بوده که روش گریه کرده باشی؟",
    "اگه مجبور بودی یکی از اپ‌های گوشیت رو برای یک سال پاک کنی (غیر از تلگرام)، کدوم رو پاک می‌کردی؟",
    "بدترین خوابی که این اواخر دیدی و هنوز یادته چی بوده؟",
    "چه استعدادی داری که اصلاً به قیافه‌ت نمیاد؟",
    "تا حالا شده توی جمع به یک شوخی بی‌مزه فقط از روی رودربایستی بخندی؟",
    "کدوم اخلاقِ خودت گاهی خودت رو هم کلافه می‌کنه؟",
    "بهترین تعریفی که تا حالا ازت شده چی بوده؟",
    "اگه فردا صبح بفهمی نامرئی شدی، اولین کاری که می‌کنی چیه؟",
    "راستشو بگو، چند تا آلارم صبح‌ها می‌ذاری تا بیدار شی؟",
)

DARE_PROMPTS: tuple[str, ...] = (
    "همین الان یک استیکر یا ایموجی تصادفی از ردیف اولت بفرست و هیچ توضیحی نده!",
    "با حروف انگلیسیِ فارسی‌شده (فینگلیش) بنویس «من بهترین بازیکن این گروهم»!",
    "برای ۲۰ ثانیه فقط با ایموجی توی گروه جواب پیام‌ها رو بده!",
    "یک ویس ۳ ثانیه‌ای بفرست و مثل مجری اخبار بگو: «خبر فوری از خودم!»",
    "اسم کسی که نفر قبلیِ نوبتت بود رو با ۳ تا ایموجی توصیف کن!",
    "یک پیام انگیزشی خیلی جدی و کتابی همین الان برای گروه بنویس!",
    "چشماتو ببند و تایپ کن: «امشب شام مهمون من!» و همونطور غلط‌غلوط بفرست!",
    "یک جوک خیلی بی‌مزه تعریف کن؛ اگه کسی نخندید بازم با افتخار دفاع کن!",
    "آخرین اموجی‌ای که زیاد استفاده کردی رو ۵ بار پشت هم بفرست!",
    "مثل یک ربات بنویس که چرا باید تو این بازی برنده بشی!",
    "تا نوبت بعدی‌ات هر جمله‌ای می‌نویسی آخرش کلمه‌ی «قربان!» اضافه کن!",
    "یک شعر دو بیتی همین الان از خودت بساز راجع به چای یا قهوه!",
    "بگو ۳ تا از بهترین ویژگی‌های نفر بعدیِ بازی چیه!",
    "یک صدای حیوان رو فقط با حروف بنویس و بذار گروه حدس بزنن چیه!",
    "در یک جمله خیلی دراماتیک از باتری گوشیت عذرخواهی کن!",
    "تصور کن توی آسانسور گیر افتادی؛ یه پیام کمک خیلی باکلاس بفرست!",
    "اسمت رو برعکس تایپ کن و بفرست!",
    "از بین اعضای حاضر به یکی لقب خفن و بامزه بده!",
    "فقط با ۳ کلمه کل روزت رو توصیف کن!",
    "یه آرزوی عجیب ولی خوب برای همه اعضای گروه بنویس!",
    "۵ ثانیه ادای گزارشگر فوتبال رو دربیار و بنویس «گلللل!»",
    "یه قانون الکی و خنده‌دار برای ۵ دقیقه آینده چت وضع کن!",
    "یک حقیقت جالب که بلدی رو همین الان برای همه بنویس!",
    "به یکی از پیام‌های قدیمی این چت یه ری‌اکشن عجیب بزن!",
    "با لحن خیلی رسمیِ اداری از گروه خداحافظی الکی کن و بعد بنویس «شوخی کردم»!",
    "بگو اگه قرار بود اسمت یه نوع غذا باشه، چی بودی و چرا؟",
)

MINES_COUNTS: tuple[int, ...] = (3, 5, 8, 12)
MINES_FREE_BET: int = 0
MINES_PAID_BETS: tuple[int, ...] = MINES_PAID_STAKES
MINES_BETS: tuple[int, ...] = MINES_VALID_STAKES


def calc_mines_multiplier(mines_count: int, safe_opened: int) -> float:
    """محاسبه ضریب منصفانه با سود حاشیه بانک (0.94) و سقف 25.0x."""
    if safe_opened <= 0:
        return 1.0
    m = int(mines_count)
    k = int(safe_opened)
    if m < 1 or m >= 25 or k > (25 - m):
        return 1.0
    prob_inv = 1.0
    for i in range(k):
        prob_inv *= (25 - i) / (25 - m - i)
    if not math.isfinite(prob_inv):
        return 25.0
    return min(25.0, round(0.94 * prob_inv, 2))


def calc_mines_payout(
    bet_amount: int,
    mines_count: int,
    safe_opened: int,
    max_payout: int | None = None,
) -> int:
    """محاسبه دقیق جایزه منصفانه در مین‌روب بدون خطای اعشاری؛ برای بازی آزاد یا ۰ خانه امن `0` برمی‌گرداند."""
    bet = int(bet_amount)
    k = int(safe_opened)
    m = int(mines_count)
    if bet <= 0 or k <= 0 or m < 1 or m >= 25 or k > (25 - m):
        return 0
    num = 94 * bet
    den = 100
    for i in range(k):
        num *= 25 - i
        den *= 25 - m - i
    fair_payout = min(25 * bet, num // den)
    cap = (
        int(get_tier_economy(6).bet_max_payout)
        if max_payout is None
        else max(1, int(max_payout))
    )
    return min(cap, fair_payout)


# ═══════════════════════════════════════════════════
# مدل‌های وضعیت بازی
# ═══════════════════════════════════════════════════


@dataclass
class PlayerInfo:
    tg_id: int
    name: str
    gender: str | None = None


@dataclass
class BaseGameSession:
    game_id: str
    msg_key: str
    game_type: str
    host_db_id: int
    host_tg_id: int
    host_name: str
    created_at: float
    last_activity_at: float
    host_gender: str | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    settled: bool = False
    finished: bool = False
    cancelled: bool = False

    def touch(self, now_mono: float | None = None) -> None:
        self.last_activity_at = time.monotonic() if now_mono is None else float(now_mono)


@dataclass
class SpyfallGame(BaseGameSession):
    players: list[PlayerInfo] = field(default_factory=list)
    phase: str = "lobby"  # "lobby" | "playing" | "voting" | "finished"
    location: str = ""
    spy_count: int = 1  # 1 | 2
    spy_tg_id: int | None = None
    spy_tg_ids: set[int] = field(default_factory=set)
    roles_by_tg_id: dict[int, str] = field(default_factory=dict)
    votes: dict[int, int] = field(default_factory=dict)
    accused_tg_id: int | None = None
    spy_caught: bool | None = None
    kicked_tg_ids: set[int] = field(default_factory=set)
    cancel_reason_notice: str = ""
    spy_fallback_notice: bool = False

    def player_ids(self) -> set[int]:
        return {p.tg_id for p in self.players}

    def toggle_spy_count(self, actor_tg_id: int) -> tuple[bool, str]:
        if int(actor_tg_id) != self.host_tg_id:
            return False, "⛔ فقط سازنده بازی می‌تواند تنظیمات را تغییر دهد."
        if self.phase != "lobby":
            return False, "این بازی قبلاً شروع شده است."
        self.spy_count = 2 if self.spy_count == 1 else 1
        self.touch()
        if self.spy_count == 2 and len(self.players) < 5:
            return True, "تعداد جاسوس: ۲ نفر (حداقل ۵ بازیکن لازم است)"
        return True, f"تعداد جاسوس: {self.spy_count} نفر"

    def add_player(self, tg_id: int, name: str, *, gender: str | None = None) -> tuple[bool, str]:
        if self.phase != "lobby":
            return False, "این دست قبلاً شروع شده است."
        if int(tg_id) in self.kicked_tg_ids:
            return False, "⛔ شما از این بازی اخراج شده‌اید."
        if tg_id in self.player_ids():
            return False, "شما قبلاً وارد لابی شده‌اید."
        if len(self.players) >= 8:
            return False, "ظرفیت لابی پر است (حداکثر ۸ نفر)."
        self.players.append(PlayerInfo(tg_id=int(tg_id), name=name or "بازیکن", gender=gender))
        self.touch()
        return True, "وارد لابی شدید!"

    def start_game(self) -> tuple[bool, str]:
        if self.phase != "lobby":
            return False, "بازی قبلاً شروع شده است."
        if len(self.players) < 3:
            return False, "حداقل ۳ بازیکن برای شروع «جاسوس کیه؟» لازم است."
        loc, role_pool = _RNG.choice(SPYFALL_LOCATIONS)
        self.location = loc
        fallback_2_to_1 = (self.spy_count == 2 and len(self.players) < 5)
        effective_spies = 2 if (self.spy_count == 2 and len(self.players) >= 5) else 1
        chosen_spies = _RNG.sample(self.players, effective_spies)
        self.spy_tg_ids = {p.tg_id for p in chosen_spies}
        self.spy_tg_id = chosen_spies[0].tg_id
        roles = list(role_pool)
        _RNG.shuffle(roles)
        others = [p for p in self.players if p.tg_id not in self.spy_tg_ids]
        self.roles_by_tg_id = {
            p.tg_id: roles[idx % len(roles)] for idx, p in enumerate(others)
        }
        self.phase = "playing"
        self.votes.clear()
        self.accused_tg_id = None
        self.spy_caught = None
        self.cancel_reason_notice = ""
        self.spy_fallback_notice = fallback_2_to_1
        self.touch()
        if fallback_2_to_1:
            return True, "تعداد نفرات کمتر از ۵ نفر است؛ بازی با ۱ جاسوس شروع شد."
        return True, "بازی شروع شد! هر کس دکمه‌ی «👁 مشاهده نقش من» را بزند."

    def get_secret_role_alert(self, tg_id: int) -> tuple[bool, str]:
        if tg_id not in self.player_ids():
            return False, "شما در این دست حضور ندارید."
        if self.phase == "lobby":
            return False, "بازی هنوز شروع نشده است."
        if self.phase not in ("playing", "voting"):
            return False, "این دست به پایان رسیده است."
        spies = self.spy_tg_ids or ({self.spy_tg_id} if self.spy_tg_id is not None else set())
        if tg_id in spies:
            if len(spies) >= 2:
                txt = "🕵️ شما یکی از ۲ جاسوس هستید!\nمکان را از صحبت بقیه حدس بزنید."
            else:
                txt = "🕵️ شما جاسوس هستید!\nمکان را از صحبت بقیه حدس بزنید."
        else:
            role = self.roles_by_tg_id.get(tg_id, "شهروند")
            txt = f"📍 مکان مشترک: {self.location}\n🎭 نقش اختصاصی شما: {role}\n(همه شهروندان همین مکان را دارند)"
        return True, txt[:190]

    def open_voting(self) -> tuple[bool, str]:
        if self.phase != "playing":
            return False, "فقط در حین بازی می‌توان رای‌گیری را باز کرد."
        self.phase = "voting"
        self.votes.clear()
        self.touch()
        return True, "رای‌گیری آغاز شد! به فرد مشکوک رای بدهید."

    def cast_vote(self, voter_tg_id: int, suspect_idx: int) -> tuple[bool, str, bool]:
        """خروجی: (ok, msg, voting_completed)."""
        if self.phase != "voting":
            return False, "الان زمان رای‌گیری نیست.", False
        if voter_tg_id not in self.player_ids():
            return False, "شما در این دست حضور ندارید.", False
        if suspect_idx < 0 or suspect_idx >= len(self.players):
            return False, "بازیکن نامعتبر است.", False
        target = self.players[suspect_idx]
        if target.tg_id == voter_tg_id:
            return False, "نمی‌توانید به خودتان رای بدهید!", False
        self.votes[int(voter_tg_id)] = int(target.tg_id)
        self.touch()
        if len(self.votes) >= len(self.players):
            ok, msg = self.finalize_voting(by_host=False)
            return ok, msg, True
        return True, f"رای شما برای {target.name} ثبت شد.", False

    def finalize_voting(self, *, by_host: bool = False) -> tuple[bool, str]:
        if self.phase != "voting":
            return False, "رای‌گیری فعال نیست."
        if by_host and len(self.votes) < 3 and len(self.votes) < len(self.players):
            return False, "برای بستن زودهنگام رای‌گیری حداقل ۳ رای لازم است."
        spies = self.spy_tg_ids or ({self.spy_tg_id} if self.spy_tg_id is not None else set())
        counts: dict[int, int] = {}
        for suspect_id in self.votes.values():
            counts[suspect_id] = counts.get(suspect_id, 0) + 1
        if not counts:
            self.spy_caught = False
            self.accused_tg_id = None
        else:
            max_v = max(counts.values())
            top = [uid for uid, c in counts.items() if c == max_v]
            if len(top) == 1:
                self.accused_tg_id = top[0]
                self.spy_caught = (self.accused_tg_id in spies)
            else:
                self.accused_tg_id = None
                self.spy_caught = False
        self.phase = "finished"
        self.finished = True
        self.touch()
        return True, "نتیجه رای‌گیری مشخص شد!"

    def kick_player(self, actor_tg_id: int, target_tg_id: int) -> tuple[bool, str, bool, bool]:
        """خروجی: (ok, msg, ended_no_reward, voting_completed)."""
        if int(actor_tg_id) != self.host_tg_id:
            return False, "⛔ فقط سازنده بازی دسترسی دارد.", False, False
        if self.finished or self.phase == "finished":
            return False, "این بازی به پایان رسیده است.", False, False
        target_id = int(target_tg_id)
        if target_id == self.host_tg_id:
            return False, "میزبان نمی‌تواند خودش را اخراج کند.", False, False

        idx = next((i for i, p in enumerate(self.players) if p.tg_id == target_id), None)
        if idx is None:
            return False, "بازیکن مورد نظر در بازی حضور ندارد.", False, False

        removed = self.players.pop(idx)
        self.kicked_tg_ids.add(target_id)
        self.votes.pop(target_id, None)
        for voter_id in [v for v, sus in self.votes.items() if sus == target_id]:
            self.votes.pop(voter_id, None)

        if self.phase in ("playing", "voting"):
            spies = self.spy_tg_ids or ({self.spy_tg_id} if self.spy_tg_id is not None else set())
            civilians_left = sum(1 for p in self.players if p.tg_id not in spies)
            if target_id in spies or len(self.players) < 3 or civilians_left <= len(spies):
                self.phase = "finished"
                self.finished = True
                self.settled = True
                self.cancelled = True
                self.cancel_reason_notice = "⚠️ بازی به دلیل اخراج جاسوس یا کمبود بازیکن بدون جایزه لغو شد."
                self.touch()
                return True, self.cancel_reason_notice, True, False
            if self.phase == "voting" and len(self.votes) >= len(self.players):
                self.finalize_voting(by_host=False)
                return True, f"👢 {removed.name} اخراج شد و رای‌گیری تکمیل گردید.", False, True

        self.touch()
        return True, f"👢 {removed.name} از بازی اخراج شد.", False, False

    def create_rematch(self, new_gid: str, now_mono: float) -> "SpyfallGame":
        return SpyfallGame(
            game_id=new_gid,
            msg_key=self.msg_key,
            game_type="spyfall",
            host_db_id=self.host_db_id,
            host_tg_id=self.host_tg_id,
            host_name=self.host_name,
            host_gender=self.host_gender,
            created_at=now_mono,
            last_activity_at=now_mono,
            players=[PlayerInfo(tg_id=self.host_tg_id, name=self.host_name, gender=self.host_gender)],
            spy_count=self.spy_count,
        )


@dataclass
class TodGame(BaseGameSession):
    players: list[PlayerInfo] = field(default_factory=list)
    phase: str = "lobby"  # "lobby" | "playing" | "finished"
    prompt_mode: str = "mix"  # "mix" | "truth" | "dare"
    turn_index: int = 0
    turns_completed: int = 0
    current_choice: str | None = None  # "truth" | "dare"
    current_prompt: str = ""
    awaiting_next: bool = False
    rerolled_this_turn: bool = False
    last_truth_prompt: str = ""
    last_dare_prompt: str = ""
    truth_deck: list[str] = field(default_factory=list)
    dare_deck: list[str] = field(default_factory=list)
    kicked_tg_ids: set[int] = field(default_factory=set)
    cancel_reason_notice: str = ""

    def player_ids(self) -> set[int]:
        return {p.tg_id for p in self.players}

    def current_player(self) -> PlayerInfo | None:
        if not self.players:
            return None
        return self.players[self.turn_index % len(self.players)]

    def cycle_prompt_mode(self, actor_tg_id: int) -> tuple[bool, str]:
        if int(actor_tg_id) != self.host_tg_id:
            return False, "⛔ فقط سازنده بازی می‌تواند تنظیمات را تغییر دهد."
        if self.phase != "lobby":
            return False, "این بازی قبلاً شروع شده است."
        order = ("mix", "truth", "dare")
        idx = order.index(self.prompt_mode) if self.prompt_mode in order else 0
        self.prompt_mode = order[(idx + 1) % len(order)]
        labels = {"mix": "ترکیبی", "truth": "فقط حقیقت", "dare": "فقط جرأت"}
        self.touch()
        return True, f"حالت سوال: {labels[self.prompt_mode]}"

    def add_player(self, tg_id: int, name: str, *, gender: str | None = None) -> tuple[bool, str]:
        if self.phase != "lobby":
            return False, "این دست قبلاً شروع شده است."
        if int(tg_id) in self.kicked_tg_ids:
            return False, "⛔ شما از این بازی اخراج شده‌اید."
        if tg_id in self.player_ids():
            return False, "شما قبلاً وارد لابی شده‌اید."
        if len(self.players) >= 10:
            return False, "ظرفیت لابی پر است (حداکثر ۱۰ نفر)."
        self.players.append(PlayerInfo(tg_id=int(tg_id), name=name or "بازیکن", gender=gender))
        self.touch()
        return True, "وارد بازی شدید!"

    def start_game(self) -> tuple[bool, str]:
        if self.phase != "lobby":
            return False, "بازی قبلاً شروع شده است."
        if len(self.players) < 2:
            return False, "حداقل ۲ بازیکن برای شروع لازم است."
        self.truth_deck = list(TRUTH_PROMPTS)
        self.dare_deck = list(DARE_PROMPTS)
        _RNG.shuffle(self.truth_deck)
        _RNG.shuffle(self.dare_deck)
        self.phase = "playing"
        self.turn_index = 0
        self.turns_completed = 0
        self.current_choice = None
        self.current_prompt = ""
        self.awaiting_next = False
        self.rerolled_this_turn = False
        self.cancel_reason_notice = ""
        self.touch()
        return True, "بازی جرأت یا حقیقت شروع شد!"

    def _draw_prompt(self, choice: str) -> str:
        if choice == "truth":
            if not self.truth_deck:
                fresh = [p for p in TRUTH_PROMPTS if p != self.last_truth_prompt] or list(TRUTH_PROMPTS)
                _RNG.shuffle(fresh)
                self.truth_deck = fresh
            prompt = self.truth_deck.pop()
            self.last_truth_prompt = prompt
            return prompt
        if not self.dare_deck:
            fresh = [p for p in DARE_PROMPTS if p != self.last_dare_prompt] or list(DARE_PROMPTS)
            _RNG.shuffle(fresh)
            self.dare_deck = fresh
        prompt = self.dare_deck.pop()
        self.last_dare_prompt = prompt
        return prompt

    def pick_choice(self, tg_id: int, choice: str) -> tuple[bool, str]:
        if self.phase != "playing":
            return False, "بازی فعال نیست."
        if choice not in ("truth", "dare"):
            return False, "انتخاب نامعتبر."
        if self.prompt_mode == "truth" and choice != "truth":
            return False, "در این بازی فقط «حقیقت» فعال است."
        if self.prompt_mode == "dare" and choice != "dare":
            return False, "در این بازی فقط «جرأت» فعال است."
        cur = self.current_player()
        if cur is None or int(tg_id) != cur.tg_id:
            return False, f"الان نوبت {cur.name if cur else 'بازیکن دیگر'} است!"
        if self.awaiting_next:
            return False, "ابتدا «انجام شد / نفر بعد» را بزنید."
        self.current_choice = choice
        self.current_prompt = self._draw_prompt(choice)
        self.awaiting_next = True
        self.rerolled_this_turn = False
        self.touch()
        return True, "سوال/چالش آماده شد!"

    def reroll_prompt(self, actor_tg_id: int) -> tuple[bool, str]:
        if self.phase != "playing":
            return False, "بازی فعال نیست."
        if not self.awaiting_next or not self.current_prompt or self.current_choice not in ("truth", "dare"):
            return False, "هنوز سوالی برای تعویض انتخاب نشده است."
        cur = self.current_player()
        if cur is None or int(actor_tg_id) not in (cur.tg_id, self.host_tg_id):
            return False, "فقط بازیکن نوبت یا میزبان می‌تواند سوال را عوض کند."
        if self.rerolled_this_turn:
            return False, "⚠️ در هر نوبت فقط یک‌بار امکان تعویض سوال وجود دارد."
        self.current_prompt = self._draw_prompt(self.current_choice)
        self.rerolled_this_turn = True
        self.touch()
        return True, "🔄 سوال/چالش تعویض شد!"

    def skip_turn(self, actor_tg_id: int) -> tuple[bool, str]:
        if self.phase != "playing":
            return False, "بازی فعال نیست."
        cur = self.current_player()
        if cur is None or int(actor_tg_id) not in (cur.tg_id, self.host_tg_id):
            return False, "فقط میزبان یا بازیکن نوبت می‌تواند نوبت را رد کند."
        self.turn_index = (self.turn_index + 1) % len(self.players)
        self.current_choice = None
        self.current_prompt = ""
        self.awaiting_next = False
        self.rerolled_this_turn = False
        self.touch()
        return True, "⏭ نوبت رد شد و نوبت به نفر بعدی رسید."

    def next_turn(self, tg_id: int) -> tuple[bool, str]:
        if self.phase != "playing":
            return False, "بازی فعال نیست."
        if not self.awaiting_next or not (self.current_prompt or "").strip():
            return False, "ابتدا بازیکن نوبت باید «حقیقت» یا «جرأت» را انتخاب کند."
        cur = self.current_player()
        if cur is None or (int(tg_id) != cur.tg_id and int(tg_id) != self.host_tg_id):
            return False, "فقط بازیکن نوبت یا میزبان می‌تواند به نفر بعد برود."
        self.turns_completed += 1
        self.turn_index = (self.turn_index + 1) % len(self.players)
        self.current_choice = None
        self.current_prompt = ""
        self.awaiting_next = False
        self.rerolled_this_turn = False
        self.touch()
        return True, "نوبت بعدی!"

    def kick_player(self, actor_tg_id: int, target_tg_id: int) -> tuple[bool, str, bool]:
        """خروجی: (ok, msg, ended_no_reward)."""
        if int(actor_tg_id) != self.host_tg_id:
            return False, "⛔ فقط سازنده بازی دسترسی دارد.", False
        if self.finished or self.phase == "finished":
            return False, "این بازی به پایان رسیده است.", False
        target_id = int(target_tg_id)
        if target_id == self.host_tg_id:
            return False, "میزبان نمی‌تواند خودش را اخراج کند.", False

        idx = next((i for i, p in enumerate(self.players) if p.tg_id == target_id), None)
        if idx is None:
            return False, "بازیکن مورد نظر در بازی حضور ندارد.", False

        was_playing = (self.phase == "playing")
        cur_idx_before = (self.turn_index % len(self.players)) if self.players else 0
        removed = self.players.pop(idx)
        self.kicked_tg_ids.add(target_id)

        if was_playing:
            if len(self.players) < 2:
                self.current_choice = None
                self.current_prompt = ""
                self.awaiting_next = False
                self.rerolled_this_turn = False
                self.phase = "finished"
                self.finished = True
                self.settled = True
                self.cancelled = True
                self.cancel_reason_notice = "⚠️ تعداد بازیکنان کافی نیست — بازی بدون جایزه پایان یافت."
                self.touch()
                return True, self.cancel_reason_notice, True

            if idx == cur_idx_before:
                self.current_choice = None
                self.current_prompt = ""
                self.awaiting_next = False
                self.rerolled_this_turn = False
                self.turn_index = idx % len(self.players)
            elif idx < cur_idx_before:
                self.turn_index = max(0, cur_idx_before - 1) % len(self.players)
            else:
                self.turn_index = cur_idx_before % len(self.players)

        self.touch()
        return True, f"👢 {removed.name} از بازی اخراج شد.", False

    def end_game(self, tg_id: int) -> tuple[bool, str]:
        if self.phase != "playing":
            return False, "بازی در جریان نیست."
        if int(tg_id) != self.host_tg_id:
            return False, "فقط میزبان می‌تواند بازی را به پایان برساند."
        self.phase = "finished"
        self.finished = True
        self.touch()
        return True, "بازی به پایان رسید!"

    def create_rematch(self, new_gid: str, now_mono: float) -> "TodGame":
        return TodGame(
            game_id=new_gid,
            msg_key=self.msg_key,
            game_type="tod",
            host_db_id=self.host_db_id,
            host_tg_id=self.host_tg_id,
            host_name=self.host_name,
            host_gender=self.host_gender,
            created_at=now_mono,
            last_activity_at=now_mono,
            players=[PlayerInfo(tg_id=self.host_tg_id, name=self.host_name, gender=self.host_gender)],
            prompt_mode=self.prompt_mode,
        )


@dataclass
class Connect4Game(BaseGameSession):
    opp_tg_id: int | None = None
    opp_name: str = ""
    opp_gender: str | None = None
    phase: str = "lobby"  # "lobby" | "playing" | "finished"
    first_turn_mode: str = "host"  # "host" | "guest" | "random"
    board: list[list[int]] = field(default_factory=lambda: [[0] * 7 for _ in range(6)])
    turn_slot: int = 1  # 1 = host (🔴), 2 = opp (🟡)
    total_moves: int = 0
    winner_slot: int | None = None
    is_draw: bool = False
    surrendered_by_tg_id: int | None = None

    def cycle_first_turn_mode(self, actor_tg_id: int) -> tuple[bool, str]:
        if int(actor_tg_id) != self.host_tg_id:
            return False, "⛔ فقط سازنده بازی می‌تواند تنظیمات را تغییر دهد."
        if self.phase != "lobby":
            return False, "این دوئل قبلاً شروع شده است."
        order = ("host", "guest", "random")
        idx = order.index(self.first_turn_mode) if self.first_turn_mode in order else 0
        self.first_turn_mode = order[(idx + 1) % len(order)]
        labels = {"host": "شروع: میزبان 🔴", "guest": "شروع: حریف 🟡", "random": "شروع: تصادفی 🎲"}
        self.touch()
        return True, labels[self.first_turn_mode]

    def join_opponent(self, tg_id: int, name: str, *, gender: str | None = None) -> tuple[bool, str]:
        if self.phase != "lobby":
            return False, "این دوئل قبلاً پر شده یا تمام شده است."
        if int(tg_id) == self.host_tg_id:
            return False, "نمی‌توانید حریف خودتان شوید! منتظر بازیکن دوم بمانید."
        self.opp_tg_id = int(tg_id)
        self.opp_name = name or "حریف"
        self.opp_gender = gender
        self.phase = "playing"
        if self.first_turn_mode == "guest":
            self.turn_slot = 2
        elif self.first_turn_mode == "random":
            self.turn_slot = _RNG.choice((1, 2))
        else:
            self.turn_slot = 1
        self.touch()
        starter_dot = "🔴" if self.turn_slot == 1 else "🟡"
        return True, f"بازی شروع شد! نوبت {starter_dot} است."

    def _check_win(self, row: int, col: int, slot: int) -> bool:
        dirs = ((0, 1), (1, 0), (1, 1), (1, -1))
        for dr, dc in dirs:
            count = 1
            for step in (1, -1):
                r, c = row + dr * step, col + dc * step
                while 0 <= r < 6 and 0 <= c < 7 and self.board[r][c] == slot:
                    count += 1
                    r += dr * step
                    c += dc * step
            if count >= 4:
                return True
        return False

    def drop_disc(self, tg_id: int, col: int) -> tuple[bool, str]:
        if self.phase != "playing":
            return False, "بازی در حال اجرا نیست."
        expected_tg = self.host_tg_id if self.turn_slot == 1 else self.opp_tg_id
        if int(tg_id) != expected_tg:
            if int(tg_id) not in (self.host_tg_id, self.opp_tg_id):
                return False, "شما بازیکن این دوئل نیستید."
            return False, "الان نوبت حریف است!"
        if col < 0 or col >= 7:
            return False, "ستون نامعتبر است."

        placed_row = -1
        for r in range(5, -1, -1):
            if self.board[r][col] == 0:
                placed_row = r
                break
        if placed_row < 0:
            return False, "این ستون پر است!"

        slot = self.turn_slot
        self.board[placed_row][col] = slot
        self.total_moves += 1
        self.touch()

        if self._check_win(placed_row, col, slot):
            self.winner_slot = slot
            self.phase = "finished"
            self.finished = True
            return True, "برنده مشخص شد!"

        if self.total_moves >= 42:
            self.is_draw = True
            self.phase = "finished"
            self.finished = True
            return True, "بازی مساوی شد!"

        self.turn_slot = 2 if slot == 1 else 1
        return True, "حرکت ثبت شد!"

    def surrender(self, actor_tg_id: int) -> tuple[bool, str]:
        if self.phase != "playing":
            return False, "دوئل در حال اجرا نیست."
        uid = int(actor_tg_id)
        if uid not in (self.host_tg_id, self.opp_tg_id):
            return False, "شما بازیکن این دوئل نیستید."
        self.surrendered_by_tg_id = uid
        self.winner_slot = 2 if uid == self.host_tg_id else 1
        self.phase = "finished"
        self.finished = True
        self.touch()
        return True, "🏳️ تسلیم ثبت شد و حریف برنده اعلام گردید."

    def create_rematch(self, new_gid: str, now_mono: float) -> "Connect4Game":
        return Connect4Game(
            game_id=new_gid,
            msg_key=self.msg_key,
            game_type="c4",
            host_db_id=self.host_db_id,
            host_tg_id=self.host_tg_id,
            host_name=self.host_name,
            host_gender=self.host_gender,
            created_at=now_mono,
            last_activity_at=now_mono,
            first_turn_mode=self.first_turn_mode,
        )


@dataclass
class RpsGame(BaseGameSession):
    opp_tg_id: int | None = None
    opp_name: str = ""
    opp_gender: str | None = None
    phase: str = "lobby"  # "lobby" | "playing" | "finished"
    target_wins: int = 2  # 2 (Bo3), 3 (Bo5), 4 (Bo7), 1 (Bo1 free-play)
    round_num: int = 1
    rounds_completed: int = 0
    host_score: int = 0
    opp_score: int = 0
    round_picks: dict[int, str] = field(default_factory=dict)  # tg_id -> "r" | "p" | "s"
    last_round_note: str = ""
    winner_tg_id: int | None = None
    surrendered_by_tg_id: int | None = None

    def cycle_target_wins(self, actor_tg_id: int) -> tuple[bool, str]:
        if int(actor_tg_id) != self.host_tg_id:
            return False, "⛔ فقط سازنده بازی می‌تواند تنظیمات را تغییر دهد."
        if self.phase != "lobby":
            return False, "این دوئل قبلاً شروع شده است."
        order = (2, 3, 4, 1)
        idx = order.index(self.target_wins) if self.target_wins in order else 0
        self.target_wins = order[(idx + 1) % len(order)]
        labels = {
            2: "۳ دست (۲ برد)",
            3: "۵ دست (۳ برد)",
            4: "۷ دست (۴ برد)",
            1: "تک‌دست (بازی آزاد)",
        }
        self.touch()
        return True, f"فرمت دوئل: {labels[self.target_wins]}"

    def join_opponent(self, tg_id: int, name: str, *, gender: str | None = None) -> tuple[bool, str]:
        if self.phase != "lobby":
            return False, "این دوئل قبلاً شروع یا تمام شده است."
        if int(tg_id) == self.host_tg_id:
            return False, "نمی‌توانید حریف خودتان شوید!"
        self.opp_tg_id = int(tg_id)
        self.opp_name = name or "حریف"
        self.opp_gender = gender
        self.phase = "playing"
        self.touch()
        return True, "دوئل آغاز شد! هر دو بازیکن حرکتشان را انتخاب کنند."

    def submit_pick(self, tg_id: int, move: str) -> tuple[bool, str]:
        if self.phase != "playing":
            return False, "دوئل فعال نیست."
        if int(tg_id) not in (self.host_tg_id, self.opp_tg_id):
            return False, "شما در این دوئل حضور ندارید."
        if move not in ("r", "p", "s"):
            return False, "انتخاب نامعتبر."
        if int(tg_id) in self.round_picks:
            return False, "انتخاب شما برای این دست قبلاً ثبت شده است؛ منتظر حریف بمانید."

        self.round_picks[int(tg_id)] = move
        self.touch()

        if len(self.round_picks) < 2:
            return True, "🔒 انتخاب شما ثبت شد؛ منتظر حرکت حریف..."

        m_host = self.round_picks[self.host_tg_id]
        m_opp = self.round_picks[int(self.opp_tg_id)]
        icons = {"r": "🪨 سنگ", "p": "📄 کاغذ", "s": "✂️ قیچی"}
        beats = {("r", "s"), ("s", "p"), ("p", "r")}

        if m_host == m_opp:
            self.last_round_note = f"دست {self.round_num}: مساوی ({icons[m_host]} در برابر {icons[m_opp]})"
        elif (m_host, m_opp) in beats:
            self.host_score += 1
            self.last_round_note = f"دست {self.round_num}: برد {self.host_name} ({icons[m_host]} > {icons[m_opp]})"
        else:
            self.opp_score += 1
            self.last_round_note = f"دست {self.round_num}: برد {self.opp_name} ({icons[m_opp]} > {icons[m_host]})"

        self.round_picks.clear()
        self.rounds_completed += 1
        if self.host_score >= self.target_wins:
            self.winner_tg_id = self.host_tg_id
            self.phase = "finished"
            self.finished = True
            return True, self.last_round_note
        if self.opp_score >= self.target_wins:
            self.winner_tg_id = int(self.opp_tg_id)
            self.phase = "finished"
            self.finished = True
            return True, self.last_round_note

        self.round_num += 1
        return True, self.last_round_note

    def surrender(self, actor_tg_id: int) -> tuple[bool, str]:
        if self.phase != "playing":
            return False, "دوئل فعال نیست."
        uid = int(actor_tg_id)
        if uid not in (self.host_tg_id, self.opp_tg_id):
            return False, "شما در این دوئل حضور ندارید."
        self.surrendered_by_tg_id = uid
        self.winner_tg_id = self.opp_tg_id if uid == self.host_tg_id else self.host_tg_id
        self.phase = "finished"
        self.finished = True
        self.touch()
        return True, "🏳️ تسلیم ثبت شد و حریف برنده گردید."

    def create_rematch(self, new_gid: str, now_mono: float) -> "RpsGame":
        return RpsGame(
            game_id=new_gid,
            msg_key=self.msg_key,
            game_type="rps",
            host_db_id=self.host_db_id,
            host_tg_id=self.host_tg_id,
            host_name=self.host_name,
            host_gender=self.host_gender,
            created_at=now_mono,
            last_activity_at=now_mono,
            target_wins=self.target_wins,
        )


@dataclass
class MinesGame(BaseGameSession):
    bet_amount: int = 50
    mines_count: int = 5
    allow_free_play: bool = True
    max_payout_cap: int | None = None
    escrow_session_id: int | None = None
    mine_positions: frozenset[int] = field(default_factory=frozenset)
    opened_tiles: set[int] = field(default_factory=set)
    hit_mine: int | None = None
    cashed_out: bool = False
    payout_amount: int = 0

    @property
    def is_free_play(self) -> bool:
        return self.bet_amount <= 0

    @classmethod
    def create_board(
        cls,
        *,
        game_id: str,
        msg_key: str,
        host_db_id: int,
        host_tg_id: int,
        host_name: str,
        bet_amount: int,
        mines_count: int,
        now_mono: float,
        allow_free_play: bool = True,
        max_payout_cap: int | None = None,
        host_gender: str | None = None,
    ) -> "MinesGame":
        bet = int(bet_amount)
        mines_c = int(mines_count)
        if mines_c not in MINES_COUNTS:
            raise ValueError("تعداد مین نامعتبر است.")
        if bet == MINES_FREE_BET:
            if not allow_free_play:
                raise ValueError("بازی آزاد در این مود فعال نیست.")
        elif bet < 1 or bet > 50000:
            raise ValueError("مبلغ شرط نامعتبر است.")

        mines = frozenset(_RNG.sample(range(25), mines_c))
        return cls(
            game_id=game_id,
            msg_key=msg_key,
            game_type="mines",
            host_db_id=host_db_id,
            host_tg_id=host_tg_id,
            host_name=host_name,
            host_gender=host_gender,
            created_at=now_mono,
            last_activity_at=now_mono,
            bet_amount=bet,
            mines_count=mines_c,
            allow_free_play=allow_free_play,
            max_payout_cap=max_payout_cap,
            mine_positions=mines,
        )

    @property
    def safe_opened(self) -> int:
        return len(self.opened_tiles)

    @property
    def current_multiplier(self) -> float:
        return calc_mines_multiplier(self.mines_count, self.safe_opened)

    @property
    def current_payout(self) -> int:
        return calc_mines_payout(
            self.bet_amount,
            self.mines_count,
            self.safe_opened,
            max_payout=self.max_payout_cap,
        )

    def open_tile(self, tg_id: int, tile_idx: int) -> tuple[bool, str, str]:
        """خروجی: (ok, event_kind ['safe'|'boom'|'auto_win'|'err'], alert_msg)."""
        if int(tg_id) != self.host_tg_id:
            return False, "err", "⛔ این بازی متعلق به کاربر دیگری است."
        if self.finished:
            return False, "err", "این دست به پایان رسیده است."
        if tile_idx < 0 or tile_idx >= 25:
            return False, "err", "خانه نامعتبر است."
        if tile_idx in self.opened_tiles:
            return False, "err", "این خانه قبلاً باز شده است."

        self.touch()
        if tile_idx in self.mine_positions:
            self.hit_mine = tile_idx
            self.finished = True
            self.settled = True
            self.payout_amount = 0
            return True, "boom", "💥 بوم! به مین برخورد کردید!"

        self.opened_tiles.add(tile_idx)
        max_safe = 25 - self.mines_count
        if len(self.opened_tiles) >= max_safe:
            self.cashed_out = True
            self.finished = True
            self.settled = True
            self.payout_amount = self.current_payout
            if self.is_free_play:
                return True, "auto_win", f"🏆 همه‌ی خانه‌های امن باز شد! رکورد ضریب: {self.current_multiplier:.2f}x"
            return True, "auto_win", f"🏆 همه‌ی خانه‌های امن باز شد! برداشت: {self.payout_amount:,} سکه"

        return True, "safe", f"💎 امن! ضریب فعلی: {self.current_multiplier:.2f}x"

    def open_random_tile(self, tg_id: int) -> tuple[bool, str, str]:
        if int(tg_id) != self.host_tg_id:
            return False, "err", "⛔ این بازی متعلق به کاربر دیگری است."
        if self.finished:
            return False, "err", "این دست به پایان رسیده است."
        unopened = [i for i in range(25) if i not in self.opened_tiles]
        if not unopened:
            return False, "err", "خانه‌ای برای باز کردن باقی نمانده است."
        return self.open_tile(tg_id, _RNG.choice(unopened))

    def prepare_cashout(self, tg_id: int) -> tuple[bool, int, str]:
        if int(tg_id) != self.host_tg_id:
            return False, 0, "⛔ این بازی متعلق به کاربر دیگری است."
        if self.finished or self.settled:
            return False, 0, "این دست قبلاً تسویه شده است."
        if self.safe_opened < 1:
            return False, 0, "ابتدا حداقل یک خانه امن باز کنید."
        payout = self.current_payout
        self.cashed_out = True
        self.finished = True
        self.settled = True
        self.payout_amount = payout
        self.touch()
        if self.is_free_play:
            return True, 0, f"🏁 رکورد {self.current_multiplier:.2f}x ثبت شد!"
        return True, payout, f"💰 {payout:,} سکه برداشت شد!"

    def prepare_cancel_refund(self, tg_id: int) -> tuple[bool, int, str]:
        if int(tg_id) != self.host_tg_id:
            return False, 0, "⛔ این بازی متعلق به کاربر دیگری است."
        if self.finished or self.settled:
            return False, 0, "این دست قبلاً بسته یا تسویه شده است."
        if self.safe_opened > 0:
            return False, 0, "بعد از باز کردن خانه فقط امکان برداشت وجود دارد."
        self.cancelled = True
        self.finished = True
        self.settled = True
        self.payout_amount = max(0, self.bet_amount)
        self.touch()
        if self.is_free_play:
            return True, 0, "↩️ بازی آزاد بسته شد."
        return True, self.bet_amount, f"↩️ بازی لغو شد و {self.bet_amount:,} سکه بازگشت."


# ═══════════════════════════════════════════════════
# موتور خالص بلک‌جک (Blackjack PvE علیه بانک)
# ═══════════════════════════════════════════════════

BLACKJACK_RANKS: tuple[str, ...] = ("2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K", "A")
BLACKJACK_SUITS: tuple[str, ...] = ("♠", "♥", "♦", "♣")
MAX_BLACKJACK_GAMES: int = 1000
BLACKJACK_STALE_SECONDS: float = 900.0


def eval_blackjack_hand(cards: list[tuple[str, str]] | tuple[tuple[str, str], ...]) -> tuple[int, bool]:
    """ارزیابی دست بلک‌جک و برگرداندن `(مجموع_بهینه, is_soft)` بدون هیچ وضعیت سراسری."""
    total = 0
    aces = 0
    for rank, _suit in cards:
        if rank == "A":
            total += 11
            aces += 1
        elif rank in ("J", "Q", "K"):
            total += 10
        else:
            total += int(rank)
    while total > 21 and aces > 0:
        total -= 10
        aces -= 1
    return total, (aces > 0)


def is_natural_blackjack(cards: list[tuple[str, str]] | tuple[tuple[str, str], ...]) -> bool:
    """بررسی بلک‌جک طبیعی دقیقاً روی ۲ کارت اولیه."""
    if len(cards) != 2:
        return False
    tot, _soft = eval_blackjack_hand(cards)
    return tot == 21


def dealer_visible_score(dealer_cards: list[tuple[str, str]] | tuple[tuple[str, str], ...]) -> tuple[int, bool]:
    """محاسبه امتیاز فقط از روی کارت اول (رو) بانک — بدون نشت ارزش کارت مخفی."""
    if not dealer_cards:
        return 0, False
    return eval_blackjack_hand([dealer_cards[0]])


def calc_blackjack_natural_payout(base_stake: int, max_payout_cap: int | None = None) -> int:
    """پرداخت دقیق ۶:۵ (۲.۲ برابر) برای بلک‌جک طبیعی ۲ کارته با کلمپ سقف سطح."""
    payout = (max(0, int(base_stake)) * 11) // 5
    if max_payout_cap is not None:
        payout = min(payout, max(0, int(max_payout_cap)))
    return payout


@dataclass
class BlackjackGame:
    session_id: int
    host_user_id: int
    host_name: str
    base_stake: int
    total_stake: int
    max_payout_cap: int
    deck: list[tuple[str, str]]
    player_cards: list[tuple[str, str]]
    dealer_cards: list[tuple[str, str]]
    doubled: bool = False
    hole_revealed: bool = False
    finished: bool = False
    settled: bool = False
    outcome: str = ""
    payout: int = 0
    created_at: float = 0.0
    last_activity_at: float = 0.0
    host_gender: str | None = None

    def __post_init__(self) -> None:
        now = time.monotonic()
        if self.created_at <= 0.0:
            self.created_at = now
        if self.last_activity_at <= 0.0:
            self.last_activity_at = self.created_at

    @classmethod
    def deal_new(
        cls,
        *,
        session_id: int,
        host_user_id: int,
        host_name: str,
        base_stake: int,
        max_payout_cap: int,
        now_mono: float | None = None,
        host_gender: str | None = None,
    ) -> "BlackjackGame":
        stake = int(base_stake)
        cap = max(1, int(max_payout_cap))
        now = time.monotonic() if now_mono is None else float(now_mono)
        deck = [(r, s) for r in BLACKJACK_RANKS for s in BLACKJACK_SUITS]
        _RNG.shuffle(deck)
        player_cards = [deck.pop(), deck.pop()]
        dealer_cards = [deck.pop(), deck.pop()]

        g = cls(
            session_id=int(session_id),
            host_user_id=int(host_user_id),
            host_name=str(host_name or "بازیکن"),
            base_stake=stake,
            total_stake=stake,
            max_payout_cap=cap,
            deck=deck,
            player_cards=player_cards,
            dealer_cards=dealer_cards,
            created_at=now,
            last_activity_at=now,
            host_gender=host_gender,
        )

        p_nat = is_natural_blackjack(player_cards)
        d_nat = is_natural_blackjack(dealer_cards)
        if p_nat and d_nat:
            g.hole_revealed = True
            g.finished = True
            g.outcome = "natural_push"
            g.payout = stake
        elif p_nat:
            g.hole_revealed = True
            g.finished = True
            g.outcome = "natural_bj"
            g.payout = calc_blackjack_natural_payout(stake, cap)
        elif d_nat:
            g.hole_revealed = True
            g.finished = True
            g.outcome = "dealer_bj"
            g.payout = 0
        return g

    @property
    def can_double(self) -> bool:
        return (
            not self.finished
            and not self.settled
            and not self.doubled
            and len(self.player_cards) == 2
        )

    def _resolve_dealer(self) -> None:
        self.hole_revealed = True
        d_tot, d_soft = eval_blackjack_hand(self.dealer_cards)
        while d_tot < 17 or (d_tot == 17 and d_soft):
            self.dealer_cards.append(self.deck.pop())
            d_tot, d_soft = eval_blackjack_hand(self.dealer_cards)

        p_tot, _ = eval_blackjack_hand(self.player_cards)
        if d_tot > 21:
            self.outcome = "dealer_bust"
            self.payout = min(self.max_payout_cap, self.total_stake * 2)
        elif p_tot > d_tot:
            self.outcome = "player_win"
            self.payout = min(self.max_payout_cap, self.total_stake * 2)
        elif p_tot == d_tot:
            self.outcome = "push"
            self.payout = self.total_stake
        else:
            self.outcome = "dealer_win"
            self.payout = 0
        self.finished = True

    def hit(self) -> str:
        if self.finished or self.settled:
            return "finished"
        self.player_cards.append(self.deck.pop())
        self.last_activity_at = time.monotonic()
        p_tot, _ = eval_blackjack_hand(self.player_cards)
        if p_tot > 21:
            self.hole_revealed = True
            self.finished = True
            self.outcome = "player_bust"
            self.payout = 0
            return "bust"
        if p_tot == 21:
            self._resolve_dealer()
            return "auto_stand"
        return "active"

    def stand(self) -> str:
        if self.finished or self.settled:
            return "finished"
        self.last_activity_at = time.monotonic()
        self._resolve_dealer()
        return "resolved"

    def apply_double_down(self) -> str:
        """فقط پس از کسر موفق اتمیک `add_bet_stake` صدا زده شود."""
        if not self.can_double:
            return "invalid"
        self.doubled = True
        self.total_stake = self.base_stake * 2
        self.player_cards.append(self.deck.pop())
        self.last_activity_at = time.monotonic()
        p_tot, _ = eval_blackjack_hand(self.player_cards)
        if p_tot > 21:
            self.hole_revealed = True
            self.finished = True
            self.outcome = "player_bust"
            self.payout = 0
            return "bust"
        self._resolve_dealer()
        return "resolved"


_blackjack_games: dict[int, BlackjackGame] = {}


def evict_expired_blackjack_games(now_mono: float | None = None) -> int:
    now = time.monotonic() if now_mono is None else float(now_mono)
    stale_sids = [
        sid
        for sid, gm in _blackjack_games.items()
        if gm.settled or (now - gm.last_activity_at) >= BLACKJACK_STALE_SECONDS
    ]
    for sid in stale_sids:
        _blackjack_games.pop(sid, None)
    removed = len(stale_sids)
    while len(_blackjack_games) >= MAX_BLACKJACK_GAMES:
        oldest_sid = min(_blackjack_games, key=lambda k: _blackjack_games[k].last_activity_at)
        _blackjack_games.pop(oldest_sid, None)
        removed += 1
    return removed


def register_blackjack_game(game: BlackjackGame, now_mono: float | None = None) -> BlackjackGame:
    evict_expired_blackjack_games(now_mono)
    _blackjack_games[int(game.session_id)] = game
    return game


def get_blackjack_game(session_id: int, now_mono: float | None = None) -> BlackjackGame | None:
    evict_expired_blackjack_games(now_mono)
    return _blackjack_games.get(int(session_id))


def unregister_blackjack_game(session_id: int) -> BlackjackGame | None:
    return _blackjack_games.pop(int(session_id), None)


# ═══════════════════════════════════════════════════
# موتور خالص بالا یا پایین (Hi-Lo PvE با حساب دقیق گویا)
# ═══════════════════════════════════════════════════

HILO_RANK_LABELS: dict[int, str] = {
    1: "A",
    2: "2",
    3: "3",
    4: "4",
    5: "5",
    6: "6",
    7: "7",
    8: "8",
    9: "9",
    10: "10",
    11: "J",
    12: "Q",
    13: "K",
}
HILO_MAX_STEPS: int = 12
MAX_HILO_GAMES: int = 1000
HILO_STALE_SECONDS: float = 900.0


def format_hilo_card(rank: int, suit: str) -> str:
    return f"{HILO_RANK_LABELS.get(int(rank), str(rank))}{suit}"


def valid_hilo_actions(rank: int) -> tuple[str, ...]:
    """اکشن‌های مجاز برای جلوگیری از تقسیم بر صفر در لبه‌ها (A و K)."""
    r = int(rank)
    if r == 1:
        return ("hi", "eq")
    if r == 13:
        return ("lo", "eq")
    return ("hi", "lo")


def hilo_winning_ranks_count(rank: int, action: str) -> int:
    """تعداد رتبه‌های برنده از ۱۳ کارت مستقل."""
    r = int(rank)
    act = str(action)
    if r == 1:
        if act == "hi":
            return 12
        if act == "eq":
            return 1
    elif r == 13:
        if act == "lo":
            return 12
        if act == "eq":
            return 1
    elif 2 <= r <= 12:
        if act == "hi":
            return 13 - r
        if act == "lo":
            return r - 1
    raise ValueError(f"Invalid Hi-Lo action {action!r} for rank {rank}")


@dataclass
class HiLoGame:
    session_id: int
    host_user_id: int
    host_name: str
    base_stake: int
    max_payout_cap: int
    current_card: tuple[int, str]
    history: list[tuple[int, str]] = field(default_factory=list)
    prob_num: int = 1
    prob_den: int = 1
    steps: int = 0
    busted: bool = False
    cashed_out: bool = False
    finished: bool = False
    settled: bool = False
    payout: int = 0
    last_action: str = ""
    last_drawn: tuple[int, str] | None = None
    created_at: float = 0.0
    last_activity_at: float = 0.0
    host_gender: str | None = None

    def __post_init__(self) -> None:
        now = time.monotonic()
        if self.created_at <= 0.0:
            self.created_at = now
        if self.last_activity_at <= 0.0:
            self.last_activity_at = self.created_at
        if not self.history and self.current_card:
            self.history = [self.current_card]

    @property
    def current_rank(self) -> int:
        return int(self.current_card[0])

    @property
    def current_payout(self) -> int:
        if self.steps <= 0 or self.base_stake <= 0:
            return 0
        raw = (int(self.base_stake) * 93 * int(self.prob_den)) // (100 * int(self.prob_num))
        return min(int(self.max_payout_cap), raw)

    def preview_next_payout(self, action: str) -> int:
        w = hilo_winning_ranks_count(self.current_rank, action)
        raw = (int(self.base_stake) * 93 * int(self.prob_den) * 13) // (
            100 * int(self.prob_num) * w
        )
        return min(int(self.max_payout_cap), raw)

    @classmethod
    def create_new(
        cls,
        *,
        session_id: int,
        host_user_id: int,
        host_name: str,
        base_stake: int,
        max_payout_cap: int,
        now_mono: float | None = None,
        host_gender: str | None = None,
    ) -> "HiLoGame":
        now = time.monotonic() if now_mono is None else float(now_mono)
        first = (_RNG.randint(1, 13), _RNG.choice(BLACKJACK_SUITS))
        return cls(
            session_id=int(session_id),
            host_user_id=int(host_user_id),
            host_name=str(host_name or "بازیکن"),
            base_stake=int(base_stake),
            max_payout_cap=max(1, int(max_payout_cap)),
            current_card=first,
            history=[first],
            created_at=now,
            last_activity_at=now,
            host_gender=host_gender,
        )

    def guess(
        self,
        action: str,
        *,
        drawn_card: tuple[int, str] | None = None,
    ) -> tuple[bool, str, bool]:
        """خروجی: `(survived, kind ['survived'|'auto_cashout'|'busted'|'invalid'], ended)`."""
        if self.finished or self.settled:
            return False, "invalid", True
        cur_r = self.current_rank
        if action not in valid_hilo_actions(cur_r):
            return False, "invalid", False

        w = hilo_winning_ranks_count(cur_r, action)
        nxt = (
            drawn_card
            if drawn_card is not None
            else (_RNG.randint(1, 13), _RNG.choice(BLACKJACK_SUITS))
        )
        nxt_r = int(nxt[0])
        nxt_card = (nxt_r, str(nxt[1]))
        self.last_action = action
        self.last_drawn = nxt_card
        self.history.append(nxt_card)
        self.last_activity_at = time.monotonic()

        if action == "hi":
            won = nxt_r > cur_r
        elif action == "lo":
            won = nxt_r < cur_r
        else:
            won = nxt_r == cur_r

        if not won:
            self.busted = True
            self.finished = True
            self.payout = 0
            return False, "busted", True

        self.prob_num *= w
        self.prob_den *= 13
        g_div = math.gcd(self.prob_num, self.prob_den)
        self.prob_num //= g_div
        self.prob_den //= g_div
        self.steps += 1
        self.current_card = nxt_card

        cur_pay = self.current_payout
        if self.steps >= HILO_MAX_STEPS or cur_pay >= self.max_payout_cap:
            self.cashed_out = True
            self.finished = True
            self.payout = cur_pay
            return True, "auto_cashout", True

        return True, "survived", False

    def cashout(self) -> int:
        if self.finished or self.settled or self.steps < 1:
            return 0
        self.payout = self.current_payout
        self.cashed_out = True
        self.finished = True
        self.last_activity_at = time.monotonic()
        return self.payout


_hilo_games: dict[int, HiLoGame] = {}


def evict_expired_hilo_games(now_mono: float | None = None) -> int:
    now = time.monotonic() if now_mono is None else float(now_mono)
    stale_sids = [
        sid
        for sid, gm in _hilo_games.items()
        if gm.settled or (now - gm.last_activity_at) >= HILO_STALE_SECONDS
    ]
    for sid in stale_sids:
        _hilo_games.pop(sid, None)
    removed = len(stale_sids)
    while len(_hilo_games) >= MAX_HILO_GAMES:
        oldest_sid = min(_hilo_games, key=lambda k: _hilo_games[k].last_activity_at)
        _hilo_games.pop(oldest_sid, None)
        removed += 1
    return removed


def register_hilo_game(game: HiLoGame, now_mono: float | None = None) -> HiLoGame:
    evict_expired_hilo_games(now_mono)
    _hilo_games[int(game.session_id)] = game
    return game


def get_hilo_game(session_id: int, now_mono: float | None = None) -> HiLoGame | None:
    evict_expired_hilo_games(now_mono)
    return _hilo_games.get(int(session_id))


def unregister_hilo_game(session_id: int) -> HiLoGame | None:
    return _hilo_games.pop(int(session_id), None)


# ═══════════════════════════════════════════════════
# موتور خالص پل شیشه‌ای (Glass Bridge PvE)
# ═══════════════════════════════════════════════════

GLASS_BRIDGE_MAX_STEPS: int = 8
MAX_BRIDGE_GAMES: int = 1000
BRIDGE_STALE_SECONDS: float = 900.0


def calc_glass_bridge_payout(stake: int, steps: int, max_payout_cap: int) -> int:
    """محاسبه دقیق برد پل شیشه‌ای (۹۳٪ RTP، بدون خطای اعشار، کلمپ سقف سطح)."""
    s_amt = int(stake)
    k = int(steps)
    if s_amt <= 0 or k <= 0:
        return 0
    cap = max(1, int(max_payout_cap))
    raw = (s_amt * 93 * (1 << k)) // 100
    return min(cap, raw)


@dataclass
class GlassBridgeGame:
    session_id: int
    host_user_id: int
    host_name: str
    base_stake: int
    max_payout_cap: int
    safe_path: tuple[str, ...]
    choices: list[str] = field(default_factory=list)
    steps: int = 0
    busted: bool = False
    cashed_out: bool = False
    finished: bool = False
    settled: bool = False
    payout: int = 0
    created_at: float = 0.0
    last_activity_at: float = 0.0
    host_gender: str | None = None

    def __post_init__(self) -> None:
        now = time.monotonic()
        if self.created_at <= 0.0:
            self.created_at = now
        if self.last_activity_at <= 0.0:
            self.last_activity_at = self.created_at

    @property
    def current_payout(self) -> int:
        return calc_glass_bridge_payout(self.base_stake, self.steps, self.max_payout_cap)

    @property
    def next_step_payout(self) -> int:
        nxt = min(GLASS_BRIDGE_MAX_STEPS, self.steps + 1)
        return calc_glass_bridge_payout(self.base_stake, nxt, self.max_payout_cap)

    @classmethod
    def create_new(
        cls,
        *,
        session_id: int,
        host_user_id: int,
        host_name: str,
        base_stake: int,
        max_payout_cap: int,
        now_mono: float | None = None,
        host_gender: str | None = None,
    ) -> "GlassBridgeGame":
        now = time.monotonic() if now_mono is None else float(now_mono)
        path = tuple(_RNG.choice(("l", "r")) for _ in range(GLASS_BRIDGE_MAX_STEPS))
        return cls(
            session_id=int(session_id),
            host_user_id=int(host_user_id),
            host_name=str(host_name or "بازیکن"),
            base_stake=int(base_stake),
            max_payout_cap=max(1, int(max_payout_cap)),
            safe_path=path,
            created_at=now,
            last_activity_at=now,
            host_gender=host_gender,
        )

    def step(self, side: str) -> tuple[bool, str, bool]:
        """خروجی: `(survived, kind ['survived'|'auto_cashout'|'busted'|'invalid'], ended)`."""
        if self.finished or self.settled or self.steps >= GLASS_BRIDGE_MAX_STEPS:
            return False, "invalid", True
        if side not in ("l", "r"):
            return False, "invalid", False

        self.choices.append(side)
        self.last_activity_at = time.monotonic()
        if side != self.safe_path[self.steps]:
            self.busted = True
            self.finished = True
            self.payout = 0
            return False, "busted", True

        self.steps += 1
        cur_pay = self.current_payout
        if self.steps >= GLASS_BRIDGE_MAX_STEPS or cur_pay >= self.max_payout_cap:
            self.cashed_out = True
            self.finished = True
            self.payout = cur_pay
            return True, "auto_cashout", True

        return True, "survived", False

    def cashout(self) -> int:
        if self.finished or self.settled or self.steps < 1:
            return 0
        self.payout = self.current_payout
        self.cashed_out = True
        self.finished = True
        self.last_activity_at = time.monotonic()
        return self.payout


_bridge_games: dict[int, GlassBridgeGame] = {}


def evict_expired_bridge_games(now_mono: float | None = None) -> int:
    now = time.monotonic() if now_mono is None else float(now_mono)
    stale_sids = [
        sid
        for sid, gm in _bridge_games.items()
        if gm.settled or (now - gm.last_activity_at) >= BRIDGE_STALE_SECONDS
    ]
    for sid in stale_sids:
        _bridge_games.pop(sid, None)
    removed = len(stale_sids)
    while len(_bridge_games) >= MAX_BRIDGE_GAMES:
        oldest_sid = min(_bridge_games, key=lambda k: _bridge_games[k].last_activity_at)
        _bridge_games.pop(oldest_sid, None)
        removed += 1
    return removed


def register_bridge_game(game: GlassBridgeGame, now_mono: float | None = None) -> GlassBridgeGame:
    evict_expired_bridge_games(now_mono)
    _bridge_games[int(game.session_id)] = game
    return game


def get_bridge_game(session_id: int, now_mono: float | None = None) -> GlassBridgeGame | None:
    evict_expired_bridge_games(now_mono)
    return _bridge_games.get(int(session_id))


def unregister_bridge_game(session_id: int) -> GlassBridgeGame | None:
    return _bridge_games.pop(int(session_id), None)


# ═══════════════════════════════════════════════════
# موتورهای خالص PvP: پنالتی (Penalty 1v1) و رولت روسی (۲ تا ۶ نفر)
# ═══════════════════════════════════════════════════

PENALTY_ZONES: tuple[str, ...] = ("l", "c", "r")
PENALTY_MAX_TOTAL_KICKS: int = 16
PENALTY_TURN_TIMEOUT_SECONDS: float = 60.0
PENALTY_LOCK_GRACE_SECONDS: float = 15.0
MAX_PENALTY_GAMES: int = 500
PENALTY_STALE_SECONDS: float = 900.0

ROULETTE_MIN_PLAYERS: int = 2
ROULETTE_MAX_PLAYERS: int = 6
ROULETTE_CHAMBERS: int = 6
ROULETTE_TURN_TIMEOUT_SECONDS: float = 45.0
MAX_ROULETTE_GAMES: int = 500
ROULETTE_STALE_SECONDS: float = 900.0


@dataclass
class PenaltyGame:
    session_id: int
    host_user_id: int
    stake: int
    players: list[tuple[int, str]]
    max_players: int = 2
    status: str = "open"  # open | active | finished
    kick_idx: int = 0
    score: list[int] = field(default_factory=lambda: [0, 0])
    kicks: list[tuple[int, int, int, str, str, bool]] = field(default_factory=list)
    picks: dict[int, str] = field(default_factory=dict)
    kick_started_at: float = 0.0
    first_lock_at: float | None = None
    winner_id: int | None = None
    result: str = ""  # win | timeout_win | draw_refund | cancelled
    finished: bool = False
    settled: bool = False
    created_at: float = 0.0
    last_activity_at: float = 0.0

    def __post_init__(self) -> None:
        now = time.monotonic()
        if self.created_at <= 0.0:
            self.created_at = now
        if self.last_activity_at <= 0.0:
            self.last_activity_at = self.created_at

    @classmethod
    def create_lobby(
        cls,
        *,
        session_id: int,
        host_user_id: int,
        host_name: str,
        stake: int,
        max_players: int = 2,
        now_mono: float | None = None,
    ) -> "PenaltyGame":
        now = time.monotonic() if now_mono is None else float(now_mono)
        return cls(
            session_id=int(session_id),
            host_user_id=int(host_user_id),
            stake=int(stake),
            players=[(int(host_user_id), str(host_name or "بازیکن"))],
            max_players=max(2, min(2, int(max_players))),
            created_at=now,
            last_activity_at=now,
        )

    @property
    def player_ids(self) -> tuple[int, ...]:
        return tuple(pid for pid, _ in self.players)

    def player_name(self, tg_id: int) -> str:
        uid = int(tg_id)
        for pid, name in self.players:
            if pid == uid:
                return name
        return "بازیکن"

    @property
    def current_shooter_index(self) -> int:
        return self.kick_idx % 2

    @property
    def current_keeper_index(self) -> int:
        return 1 - (self.kick_idx % 2)

    @property
    def current_shooter_id(self) -> int:
        return self.players[self.current_shooter_index][0]

    @property
    def current_keeper_id(self) -> int:
        return self.players[self.current_keeper_index][0]

    @property
    def round_number(self) -> int:
        return (self.kick_idx // 2) + 1

    def join(self, tg_id: int, name: str, now_mono: float | None = None) -> bool:
        uid = int(tg_id)
        if self.status != "open" or len(self.players) >= self.max_players:
            return False
        if any(pid == uid for pid, _ in self.players):
            return False
        now = time.monotonic() if now_mono is None else float(now_mono)
        self.players.append((uid, str(name or "بازیکن")))
        self.last_activity_at = now
        return True

    def start(self, now_mono: float | None = None) -> None:
        if len(self.players) != 2:
            raise ValueError("PenaltyGame requires exactly 2 players to start")
        now = time.monotonic() if now_mono is None else float(now_mono)
        self.status = "active"
        self.kick_idx = 0
        self.kick_started_at = now
        self.first_lock_at = None
        self.picks.clear()
        self.last_activity_at = now

    def submit_pick(
        self,
        caller_id: int,
        zone: str,
        now_mono: float | None = None,
    ) -> tuple[bool, str]:
        """خروجی: `(accepted, kind ['waiting'|'resolved'|'finished'|'draw_refund'|'already_locked'|'invalid'])`."""
        uid = int(caller_id)
        if self.status != "active" or self.finished or len(self.players) != 2:
            return False, "invalid"
        if zone not in PENALTY_ZONES:
            return False, "invalid"
        if uid not in (self.current_shooter_id, self.current_keeper_id):
            return False, "invalid"
        if uid in self.picks:
            return False, "already_locked"

        now = time.monotonic() if now_mono is None else float(now_mono)
        self.picks[uid] = zone
        self.last_activity_at = now

        if len(self.picks) == 1:
            self.first_lock_at = now
            return True, "waiting"

        s_idx = self.current_shooter_index
        s_id = self.players[s_idx][0]
        k_id = self.players[self.current_keeper_index][0]
        s_pick = self.picks[s_id]
        k_pick = self.picks[k_id]
        goal = (s_pick != k_pick)
        if goal:
            self.score[s_idx] += 1
        self.kicks.append((self.kick_idx, s_id, k_id, s_pick, k_pick, goal))

        completed = self.kick_idx + 1
        self.kick_idx += 1
        self.picks.clear()
        self.first_lock_at = None
        self.kick_started_at = now

        if completed <= 6:
            p0_taken = (completed + 1) // 2
            p1_taken = completed // 2
            rem_p0 = 3 - p0_taken
            rem_p1 = 3 - p1_taken
            if self.score[0] > self.score[1] + rem_p1:
                self.winner_id = self.players[0][0]
                self.result = "win"
                self.finished = True
                self.status = "finished"
                return True, "finished"
            if self.score[1] > self.score[0] + rem_p0:
                self.winner_id = self.players[1][0]
                self.result = "win"
                self.finished = True
                self.status = "finished"
                return True, "finished"
        elif completed % 2 == 0:
            if self.score[0] > self.score[1]:
                self.winner_id = self.players[0][0]
                self.result = "win"
                self.finished = True
                self.status = "finished"
                return True, "finished"
            if self.score[1] > self.score[0]:
                self.winner_id = self.players[1][0]
                self.result = "win"
                self.finished = True
                self.status = "finished"
                return True, "finished"
            if completed >= PENALTY_MAX_TOTAL_KICKS:
                self.winner_id = None
                self.result = "draw_refund"
                self.finished = True
                self.status = "finished"
                return True, "draw_refund"

        return True, "resolved"

    def timeout_remaining(
        self,
        caller_id: int,
        now_mono: float | None = None,
    ) -> tuple[bool, int]:
        uid = int(caller_id)
        if (
            self.status != "active"
            or self.finished
            or len(self.picks) != 1
            or uid not in self.picks
        ):
            return False, int(PENALTY_TURN_TIMEOUT_SECONDS)
        now = time.monotonic() if now_mono is None else float(now_mono)
        first_lock = self.first_lock_at if self.first_lock_at is not None else self.kick_started_at
        deadline = max(
            self.kick_started_at + PENALTY_TURN_TIMEOUT_SECONDS,
            first_lock + PENALTY_LOCK_GRACE_SECONDS,
        )
        if now >= deadline:
            return True, 0
        return False, max(1, int(math.ceil(deadline - now)))

    def forfeit_by_timeout(
        self,
        caller_id: int,
        now_mono: float | None = None,
    ) -> tuple[bool, int]:
        now = time.monotonic() if now_mono is None else float(now_mono)
        ok, rem = self.timeout_remaining(caller_id, now)
        if not ok:
            return False, rem
        self.winner_id = int(caller_id)
        self.result = "timeout_win"
        self.finished = True
        self.status = "finished"
        self.last_activity_at = now
        return True, 0


@dataclass
class RussianRouletteGame:
    session_id: int
    host_user_id: int
    stake: int
    players: list[tuple[int, str]]
    min_players: int = ROULETTE_MIN_PLAYERS
    max_players: int = ROULETTE_MAX_PLAYERS
    status: str = "open"  # open | active | finished
    alive_ids: list[int] = field(default_factory=list)
    eliminated_ids: list[int] = field(default_factory=list)
    chambers_left: int = ROULETTE_CHAMBERS
    bullet_index: int = 0
    turn_idx: int = 0
    turn_seq: int = 0
    turn_started_at: float = 0.0
    winner_id: int | None = None
    result: str = ""  # win | cancelled
    last_event: str = ""  # click | hit | hit_win | afk | afk_win
    last_actor_id: int | None = None
    finished: bool = False
    settled: bool = False
    created_at: float = 0.0
    last_activity_at: float = 0.0

    def __post_init__(self) -> None:
        now = time.monotonic()
        if self.created_at <= 0.0:
            self.created_at = now
        if self.last_activity_at <= 0.0:
            self.last_activity_at = self.created_at

    @classmethod
    def create_lobby(
        cls,
        *,
        session_id: int,
        host_user_id: int,
        host_name: str,
        stake: int,
        max_players: int = ROULETTE_MAX_PLAYERS,
        now_mono: float | None = None,
    ) -> "RussianRouletteGame":
        now = time.monotonic() if now_mono is None else float(now_mono)
        cap = max(ROULETTE_MIN_PLAYERS, min(ROULETTE_MAX_PLAYERS, int(max_players)))
        return cls(
            session_id=int(session_id),
            host_user_id=int(host_user_id),
            stake=int(stake),
            players=[(int(host_user_id), str(host_name or "بازیکن"))],
            max_players=cap,
            created_at=now,
            last_activity_at=now,
        )

    @property
    def player_ids(self) -> tuple[int, ...]:
        return tuple(pid for pid, _ in self.players)

    def player_name(self, tg_id: int) -> str:
        uid = int(tg_id)
        for pid, name in self.players:
            if pid == uid:
                return name
        return "بازیکن"

    @property
    def current_turn_user_id(self) -> int | None:
        if self.status != "active" or self.finished or not self.alive_ids:
            return None
        return self.alive_ids[self.turn_idx % len(self.alive_ids)]

    def join(self, tg_id: int, name: str, now_mono: float | None = None) -> bool:
        uid = int(tg_id)
        if self.status != "open" or len(self.players) >= self.max_players:
            return False
        if any(pid == uid for pid, _ in self.players):
            return False
        now = time.monotonic() if now_mono is None else float(now_mono)
        self.players.append((uid, str(name or "بازیکن")))
        self.last_activity_at = now
        return True

    def leave(self, tg_id: int, now_mono: float | None = None) -> bool:
        uid = int(tg_id)
        if self.status != "open" or uid == self.host_user_id:
            return False
        before = len(self.players)
        self.players = [(pid, name) for pid, name in self.players if pid != uid]
        if len(self.players) == before:
            return False
        self.last_activity_at = time.monotonic() if now_mono is None else float(now_mono)
        return True

    def start(self, now_mono: float | None = None) -> None:
        if len(self.players) < self.min_players:
            raise ValueError("RussianRouletteGame requires at least 2 players to start")
        order = [pid for pid, _ in self.players]
        _RNG.shuffle(order)
        now = time.monotonic() if now_mono is None else float(now_mono)
        self.status = "active"
        self.alive_ids = order
        self.eliminated_ids = []
        self.chambers_left = ROULETTE_CHAMBERS
        self.bullet_index = _RNG.randrange(ROULETTE_CHAMBERS)
        self.turn_idx = 0
        self.turn_seq = 0
        self.turn_started_at = now
        self.last_activity_at = now

    def _eliminate_at_turn_idx(self, *, event_tag: str, win_tag: str, now: float) -> str:
        victim_id = self.alive_ids.pop(self.turn_idx)
        self.eliminated_ids.append(victim_id)
        self.last_actor_id = victim_id
        self.turn_seq += 1
        self.turn_started_at = now
        self.last_activity_at = now
        if len(self.alive_ids) == 1:
            self.winner_id = self.alive_ids[0]
            self.result = "win"
            self.last_event = win_tag
            self.finished = True
            self.status = "finished"
            return win_tag
        self.chambers_left = ROULETTE_CHAMBERS
        self.bullet_index = _RNG.randrange(ROULETTE_CHAMBERS)
        self.turn_idx = self.turn_idx % len(self.alive_ids)
        self.last_event = event_tag
        return event_tag

    def pull_trigger(
        self,
        caller_id: int,
        now_mono: float | None = None,
    ) -> tuple[bool, str]:
        """خروجی: `(accepted, kind ['click'|'hit'|'hit_win'|'not_your_turn'|'invalid'])`."""
        uid = int(caller_id)
        if self.status != "active" or self.finished or not self.alive_ids:
            return False, "invalid"
        if uid != self.current_turn_user_id:
            return False, "not_your_turn"

        now = time.monotonic() if now_mono is None else float(now_mono)
        if self.bullet_index == 0:
            res = self._eliminate_at_turn_idx(event_tag="hit", win_tag="hit_win", now=now)
            return True, res

        self.last_actor_id = uid
        self.chambers_left = max(1, self.chambers_left - 1)
        self.bullet_index -= 1
        self.turn_idx = (self.turn_idx + 1) % len(self.alive_ids)
        self.turn_seq += 1
        self.turn_started_at = now
        self.last_activity_at = now
        self.last_event = "click"
        return True, "click"

    def timeout_remaining(
        self,
        caller_id: int,
        now_mono: float | None = None,
    ) -> tuple[bool, int]:
        uid = int(caller_id)
        if (
            self.status != "active"
            or self.finished
            or uid not in self.alive_ids
            or uid == self.current_turn_user_id
        ):
            return False, int(ROULETTE_TURN_TIMEOUT_SECONDS)
        now = time.monotonic() if now_mono is None else float(now_mono)
        elapsed = now - self.turn_started_at
        if elapsed >= ROULETTE_TURN_TIMEOUT_SECONDS:
            return True, 0
        return False, max(1, int(math.ceil(ROULETTE_TURN_TIMEOUT_SECONDS - elapsed)))

    def eliminate_afk_player(
        self,
        caller_id: int,
        now_mono: float | None = None,
    ) -> tuple[bool, str | int]:
        now = time.monotonic() if now_mono is None else float(now_mono)
        ok, rem = self.timeout_remaining(caller_id, now)
        if not ok:
            return False, rem
        res = self._eliminate_at_turn_idx(event_tag="afk", win_tag="afk_win", now=now)
        return True, res


_penalty_games: dict[int, PenaltyGame] = {}
_roulette_games: dict[int, RussianRouletteGame] = {}


def _evict_pvp_dict(
    store: dict[int, PenaltyGame] | dict[int, RussianRouletteGame],
    *,
    max_items: int,
    stale_seconds: float,
    now_mono: float | None = None,
) -> int:
    now = time.monotonic() if now_mono is None else float(now_mono)
    stale_sids = [
        sid
        for sid, gm in store.items()
        if gm.settled or (now - gm.last_activity_at) >= stale_seconds
    ]
    for sid in stale_sids:
        store.pop(sid, None)
    removed = len(stale_sids)
    while len(store) >= max_items:
        oldest_sid = min(store, key=lambda k: store[k].last_activity_at)
        store.pop(oldest_sid, None)
        removed += 1
    return removed


def register_penalty_game(game: PenaltyGame, now_mono: float | None = None) -> PenaltyGame:
    _evict_pvp_dict(
        _penalty_games,
        max_items=MAX_PENALTY_GAMES,
        stale_seconds=PENALTY_STALE_SECONDS,
        now_mono=now_mono,
    )
    _penalty_games[int(game.session_id)] = game
    return game


def get_penalty_game(session_id: int, now_mono: float | None = None) -> PenaltyGame | None:
    _evict_pvp_dict(
        _penalty_games,
        max_items=MAX_PENALTY_GAMES,
        stale_seconds=PENALTY_STALE_SECONDS,
        now_mono=now_mono,
    )
    return _penalty_games.get(int(session_id))


def unregister_penalty_game(session_id: int) -> PenaltyGame | None:
    return _penalty_games.pop(int(session_id), None)


def register_roulette_game(game: RussianRouletteGame, now_mono: float | None = None) -> RussianRouletteGame:
    _evict_pvp_dict(
        _roulette_games,
        max_items=MAX_ROULETTE_GAMES,
        stale_seconds=ROULETTE_STALE_SECONDS,
        now_mono=now_mono,
    )
    _roulette_games[int(game.session_id)] = game
    return game


def get_roulette_game(session_id: int, now_mono: float | None = None) -> RussianRouletteGame | None:
    _evict_pvp_dict(
        _roulette_games,
        max_items=MAX_ROULETTE_GAMES,
        stale_seconds=ROULETTE_STALE_SECONDS,
        now_mono=now_mono,
    )
    return _roulette_games.get(int(session_id))


def unregister_roulette_game(session_id: int) -> RussianRouletteGame | None:
    return _roulette_games.pop(int(session_id), None)


def evict_pvp_sessions(session_ids: list[int] | tuple[int, ...] | set[int]) -> int:
    """حذف دسته‌ای جلسات منقضی یا پاک‌سازی‌شده PvP از حافظه ربات."""
    removed = 0
    for raw_sid in session_ids:
        sid = int(raw_sid)
        if _penalty_games.pop(sid, None) is not None:
            removed += 1
        if _roulette_games.pop(sid, None) is not None:
            removed += 1
    if session_ids:
        from core.dice_arcade import evict_dice_pvp_escrow_ids

        removed += evict_dice_pvp_escrow_ids(session_ids)
    return removed


# ═══════════════════════════════════════════════════
# رجیستری محدود و امن بازی‌ها با TTL و قفل ساخت
# ═══════════════════════════════════════════════════

_games_by_id: dict[str, BaseGameSession] = {}
_game_id_by_msg_key: dict[str, str] = {}
_cancelled_msg_keys: dict[str, float] = {}
_creation_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()


def get_creation_lock(msg_key: str) -> asyncio.Lock:
    lock = _creation_locks.get(msg_key)
    if lock is None:
        lock = asyncio.Lock()
        _creation_locks[msg_key] = lock
    return lock


import re as _re

ESM_FAMIL_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("name", "اسم"),
    ("family", "فامیل"),
    ("city", "شهر"),
    ("food", "غذا"),
    ("animal", "حیوان"),
    ("object", "اشیا"),
)
ESM_FAMIL_CATEGORY_ICONS: dict[str, str] = {
    "name": "👤",
    "family": "🏡",
    "city": "🏙",
    "food": "🍲",
    "animal": "🐾",
    "object": "📦",
}
ESM_FAMIL_LETTERS: tuple[str, ...] = (
    "ا", "ب", "پ", "ت", "ج", "چ", "ح", "خ", "د", "ر", "ز", "س", "ش",
    "ص", "ط", "ع", "ف", "ق", "ک", "گ", "ل", "م", "ن", "و", "ه", "ی",
)
ESM_FAMIL_TIMER_OPTIONS: tuple[int, ...] = (60, 90, 120)
ESM_FAMIL_ROUND_OPTIONS: tuple[int, ...] = (1, 3)
ESM_FAMIL_MIN_PLAYERS: int = 2
ESM_FAMIL_MAX_PLAYERS: int = 6
ESM_FAMIL_GRACE_SECONDS: float = 15.0

_ESM_CHAR_MAP = str.maketrans({
    "ي": "ی",
    "ى": "ی",
    "ك": "ک",
    "ة": "ه",
    "أ": "ا",
    "إ": "ا",
    "ٱ": "ا",
    "ؤ": "و",
})
_ESM_KEY_EXTRA_MAP = str.maketrans({
    "آ": "ا",
    "ئ": "ی",
    "ء": "",
})
_ESM_LETTER_HEAD_MAP = {
    "آ": "ا",
    "أ": "ا",
    "إ": "ا",
    "ٱ": "ا",
    "ي": "ی",
    "ى": "ی",
    "ك": "ک",
}
_ESM_DIACRITICS_RE = _re.compile(r"[\u064b-\u065f\u0670\u0640\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_ESM_ALLOWED_WORD_RE = _re.compile(
    r"^[آابپتثجچحخدذرزژسشصضطظعغفقکگلمنوهیءأإؤئ\s\u200c]+$"
)
_ESM_TRIPLE_REPEAT_RE = _re.compile(r"(.)\1\1")


def normalize_esm_word(raw: str) -> str:
    """نرمال‌سازی متن کلمه فارسی برای نمایش و اعتبارسنجی (حفظ آ و فاصله/نیم‌فاصله تمیز)."""
    text = str(raw or "")
    text = _ESM_DIACRITICS_RE.sub("", text)
    text = text.translate(_ESM_CHAR_MAP)
    text = _re.sub(r"[\t ]+", " ", text).strip()
    text = _re.sub(r"\u200c+", "\u200c", text)
    return text


def esm_compare_key(word: str) -> str:
    """کلید مقایسه یکسان‌ساز برای تشخیص کلمات تکراری (مثل آب سیب / آب‌سیب / اب سیب)."""
    cleaned = normalize_esm_word(word)
    cleaned = _re.sub(r"[\s\u200c]+", "", cleaned)
    cleaned = cleaned.translate(_ESM_KEY_EXTRA_MAP)
    return cleaned


def validate_esm_word(raw: str, target_letter: str) -> tuple[bool, str, str]:
    """اعتبارسنجی ضدهرزنامه و تطابق حرف اول کلمه ارسالی در اسم‌فامیل."""
    raw_str = str(raw or "")
    if "\n" in raw_str or "\r" in raw_str:
        return False, "", "multiline"

    cleaned = normalize_esm_word(raw_str)
    if not cleaned:
        return False, "", "empty"

    if not _ESM_ALLOWED_WORD_RE.fullmatch(cleaned):
        return False, "", "invalid_chars"

    compact = _re.sub(r"[\s\u200c]+", "", cleaned)
    if len(compact) < 2:
        return False, "", "too_short"
    if len(cleaned) > 40 or len(compact) > 32:
        return False, "", "too_long"

    compact_key = compact.translate(_ESM_KEY_EXTRA_MAP)
    if len(set(compact_key)) < 2 or _ESM_TRIPLE_REPEAT_RE.search(compact_key):
        return False, "", "spam_repeat"

    first_ch = _ESM_LETTER_HEAD_MAP.get(cleaned[0], cleaned[0])
    target_norm = _ESM_LETTER_HEAD_MAP.get(target_letter, target_letter)
    if first_ch != target_norm:
        return False, "", "wrong_letter"

    return True, cleaned, "ok"


@dataclass
class EsmFamilGame(BaseGameSession):
    timer_seconds: int = 90
    total_rounds: int = 1
    current_round: int = 1
    status: str = "lobby"  # lobby | playing | round_results | review | finished | cancelled
    players: list[dict[str, Any]] = field(default_factory=list)
    inline_message_id: str | None = None
    chat_id: int | None = None
    message_id: int | None = None
    current_letter: str = ""
    used_letters: list[str] = field(default_factory=list)
    round_deadline: float = 0.0
    round_started_at: float = 0.0
    stop_triggered_by: int | None = None
    timer_task: asyncio.Task | None = field(default=None, repr=False, compare=False)
    submissions: dict[int, list[str | None]] = field(default_factory=dict)
    finished_players: list[int] = field(default_factory=list)
    pv_chat_ids: dict[int, int] = field(default_factory=dict)
    review_active_cat: int = 0
    review_opened_by: int | None = None
    dispute_votes: dict[tuple[int, int], set[int]] = field(default_factory=dict)
    prior_scores: dict[int, int] = field(default_factory=dict)
    round_scores: dict[int, int] = field(default_factory=dict)
    round_word_points: dict[tuple[int, int], int] = field(default_factory=dict)
    total_scores: dict[int, int] = field(default_factory=dict)
    settled: bool = False
    max_players: int = ESM_FAMIL_MAX_PLAYERS
    host_id: int = 0
    results_view_mode: str = "player"  # player | column

    @property
    def phase(self) -> str:
        return self.status

    def __post_init__(self) -> None:
        if not self.host_id and self.host_tg_id:
            self.host_id = int(self.host_tg_id)
        elif self.host_id and not self.host_tg_id:
            self.host_tg_id = int(self.host_id)
        if not self.players and self.host_id:
            self.players = [{"id": int(self.host_id), "name": str(self.host_name or "میزبان")}]
        for p in self.players:
            uid = int(p["id"])
            self.prior_scores.setdefault(uid, 0)
            self.total_scores.setdefault(uid, self.prior_scores[uid])

    def cancel_timer(self) -> None:
        """لغو ایمن تسک تایمر دور فعال بدون لغو خودِ تسک در حال اجرا."""
        task = self.timer_task
        self.timer_task = None
        if task is not None and not task.done():
            try:
                current = asyncio.current_task()
            except RuntimeError:
                current = None
            if task is not current:
                try:
                    if not task.get_loop().is_closed():
                        task.cancel()
                except RuntimeError:
                    pass

    def player_ids(self) -> list[int]:
        return [int(p["id"]) for p in self.players]

    def has_player(self, uid: int) -> bool:
        target = int(uid)
        return any(int(p["id"]) == target for p in self.players)

    def get_player_name(self, uid: int) -> str:
        target = int(uid)
        for p in self.players:
            if int(p["id"]) == target:
                return str(p.get("name") or "بازیکن")
        return "بازیکن"

    def update_player_name(self, uid: int, name: str) -> None:
        clean = str(name or "").strip()
        if not clean:
            return
        target = int(uid)
        for p in self.players:
            if int(p["id"]) == target:
                p["name"] = clean
                if target == int(self.host_id):
                    self.host_name = clean
                return

    def add_player(self, uid: int, name: str) -> tuple[bool, str]:
        if self.status != "lobby":
            return False, "not_lobby"
        uid_int = int(uid)
        clean_name = str(name or "بازیکن").strip() or "بازیکن"
        if self.has_player(uid_int):
            self.update_player_name(uid_int, clean_name)
            return False, "already_in"
        if len(self.players) >= self.max_players:
            return False, "full"
        self.players.append({"id": uid_int, "name": clean_name})
        self.prior_scores.setdefault(uid_int, 0)
        self.total_scores.setdefault(uid_int, self.prior_scores[uid_int])
        self.touch()
        return True, "joined"

    def remove_player(self, uid: int) -> tuple[bool, str]:
        if self.status != "lobby":
            return False, "not_lobby"
        uid_int = int(uid)
        idx = next((i for i, p in enumerate(self.players) if int(p["id"]) == uid_int), -1)
        if idx < 0:
            return False, "not_in"
        self.players.pop(idx)
        self.prior_scores.pop(uid_int, None)
        self.round_scores.pop(uid_int, None)
        self.total_scores.pop(uid_int, None)
        self.touch()
        if not self.players:
            self.status = "cancelled"
            self.cancel_timer()
            return True, "empty"
        if uid_int == int(self.host_id):
            self.host_id = int(self.players[0]["id"])
            self.host_tg_id = self.host_id
            self.host_name = str(self.players[0].get("name") or "میزبان")
            return True, "host_transferred"
        return True, "left"

    def cycle_timer(self) -> int:
        try:
            idx = ESM_FAMIL_TIMER_OPTIONS.index(self.timer_seconds)
            self.timer_seconds = ESM_FAMIL_TIMER_OPTIONS[(idx + 1) % len(ESM_FAMIL_TIMER_OPTIONS)]
        except ValueError:
            self.timer_seconds = 90
        self.touch()
        return self.timer_seconds

    def cycle_rounds(self) -> int:
        try:
            idx = ESM_FAMIL_ROUND_OPTIONS.index(self.total_rounds)
            self.total_rounds = ESM_FAMIL_ROUND_OPTIONS[(idx + 1) % len(ESM_FAMIL_ROUND_OPTIONS)]
        except ValueError:
            self.total_rounds = 1
        self.touch()
        return self.total_rounds

    def start_new_round(self, now_mono: float | None = None) -> str:
        self.cancel_timer()
        now = time.monotonic() if now_mono is None else float(now_mono)
        available = [ch for ch in ESM_FAMIL_LETTERS if ch not in self.used_letters]
        if not available:
            available = list(ESM_FAMIL_LETTERS)
        letter = secrets.choice(available)
        self.current_letter = letter
        self.used_letters.append(letter)
        self.status = "playing"
        self.round_started_at = now
        self.round_deadline = now + float(self.timer_seconds)
        self.stop_triggered_by = None
        self.finished_players = []
        self.pv_chat_ids = {}
        self.review_active_cat = 0
        self.review_opened_by = None
        self.results_view_mode = "player"
        self.dispute_votes = {}
        self.round_word_points = {}
        self.submissions = {
            int(p["id"]): [None] * len(ESM_FAMIL_CATEGORIES)
            for p in self.players
        }
        self.round_scores = {int(p["id"]): 0 for p in self.players}
        for p in self.players:
            uid = int(p["id"])
            self.prior_scores.setdefault(uid, 0)
            self.total_scores[uid] = self.prior_scores[uid]
        self.touch(now)
        return letter

    def next_unanswered_index(self, uid: int) -> int | None:
        subs = self.submissions.get(int(uid))
        if subs is None:
            return None
        for idx, val in enumerate(subs):
            if val is None:
                return idx
        return None

    def answered_count(self, uid: int) -> int:
        subs = self.submissions.get(int(uid)) or []
        return sum(1 for val in subs if val is not None)

    def submit_word(self, uid: int, cat_idx: int, cleaned_word: str) -> tuple[bool, str]:
        if self.status != "playing":
            return False, "not_playing"
        uid_int = int(uid)
        subs = self.submissions.get(uid_int)
        if subs is None or not (0 <= cat_idx < len(ESM_FAMIL_CATEGORIES)):
            return False, "not_player"
        if subs[cat_idx] is not None:
            return False, "already_answered"
        subs[cat_idx] = cleaned_word
        self.touch()
        if self.next_unanswered_index(uid_int) is None and uid_int not in self.finished_players:
            self.finished_players.append(uid_int)
        return True, "ok"

    def skip_category(self, uid: int, round_num: int, cat_idx: int) -> tuple[bool, str]:
        if self.status != "playing":
            return False, "not_playing"
        if int(round_num) != int(self.current_round):
            return False, "stale_round"
        uid_int = int(uid)
        subs = self.submissions.get(uid_int)
        if subs is None or not (0 <= cat_idx < len(ESM_FAMIL_CATEGORIES)):
            return False, "not_player"
        if subs[cat_idx] is not None:
            return False, "already_answered"
        if self.next_unanswered_index(uid_int) != cat_idx:
            return False, "stale_step"
        subs[cat_idx] = ""
        self.touch()
        if self.next_unanswered_index(uid_int) is None and uid_int not in self.finished_players:
            self.finished_players.append(uid_int)
        return True, "skipped"

    def is_all_finished(self) -> bool:
        if not self.players:
            return False
        return all(self.next_unanswered_index(int(p["id"])) is None for p in self.players)

    def apply_first_finisher_grace(self, uid: int, now_mono: float | None = None) -> tuple[bool, float]:
        """اعمال تایمر ۱۵ ثانیه‌ای نفر اول؛ هرگز مهلت باقی‌مانده را افزایش نمی‌دهد."""
        now = time.monotonic() if now_mono is None else float(now_mono)
        remaining = max(0.0, self.round_deadline - now)
        if self.stop_triggered_by is not None:
            return False, remaining
        self.stop_triggered_by = int(uid)
        if remaining > ESM_FAMIL_GRACE_SECONDS:
            self.round_deadline = now + ESM_FAMIL_GRACE_SECONDS
            remaining = ESM_FAMIL_GRACE_SECONDS
        self.touch(now)
        return True, remaining

    def rejection_threshold(self) -> int:
        return max(1, ((len(self.players) - 1) // 2) + 1)

    def _is_slot_rejected(self, cat_idx: int, slot_idx: int) -> bool:
        voters = self.dispute_votes.get((cat_idx, slot_idx))
        return bool(voters and len(voters) >= self.rejection_threshold())

    def is_word_rejected(self, first_idx: int, second_idx: int) -> bool:
        """بررسی رد شدن کلمه با هر دو قرارداد `(cat_idx, slot_idx)` و `(player_id, cat_idx)`."""
        if 0 <= second_idx < len(ESM_FAMIL_CATEGORIES) and self.has_player(first_idx):
            return self.is_player_word_rejected(first_idx, second_idx)
        return self._is_slot_rejected(first_idx, second_idx)

    def is_player_word_rejected(self, player_id: int, cat_idx: int) -> bool:
        """بررسی رد شدن کلمه یک بازیکن مشخص در یک ستون بر اساس شناسه بازیکن."""
        target = int(player_id)
        slot_idx = next((i for i, p in enumerate(self.players) if int(p["id"]) == target), -1)
        if slot_idx < 0 or not (0 <= cat_idx < len(ESM_FAMIL_CATEGORIES)):
            return False
        voters = self.dispute_votes.get((cat_idx, slot_idx))
        return bool(voters and len(voters) >= self.rejection_threshold())

    def toggle_dispute_vote(self, voter_uid: int, cat_idx: int, slot_idx: int) -> tuple[bool, bool, str]:
        if self.status not in ("review", "round_results"):
            return False, False, "bad_state"
        voter = int(voter_uid)
        if not self.has_player(voter):
            return False, False, "not_player"
        if not (0 <= cat_idx < len(ESM_FAMIL_CATEGORIES)) or not (0 <= slot_idx < len(self.players)):
            return False, False, "bad_index"
        target_uid = int(self.players[slot_idx]["id"])
        raw_word = (self.submissions.get(target_uid) or [None] * len(ESM_FAMIL_CATEGORIES))[cat_idx]
        if not raw_word:
            return False, False, "empty_word"
        key = (cat_idx, slot_idx)
        voters = self.dispute_votes.setdefault(key, set())
        if voter in voters:
            voters.remove(voter)
            if not voters:
                self.dispute_votes.pop(key, None)
            now_voted = False
        else:
            voters.add(voter)
            now_voted = True
        self.recalculate_round_scores()
        self.touch()
        return True, now_voted, "ok"

    def recalculate_round_scores(self) -> None:
        """محاسبه کاملاً تکرارپذیر (idempotent) امتیاز دور و کل بر اساس کلمات غیرمردود."""
        self.round_word_points = {}
        self.round_scores = {int(p["id"]): 0 for p in self.players}

        for cat_idx in range(len(ESM_FAMIL_CATEGORIES)):
            buckets: dict[str, list[int]] = {}
            for slot_idx, p in enumerate(self.players):
                uid = int(p["id"])
                raw_word = (self.submissions.get(uid) or [None] * len(ESM_FAMIL_CATEGORIES))[cat_idx]
                if not raw_word or self._is_slot_rejected(cat_idx, slot_idx):
                    self.round_word_points[(cat_idx, uid)] = 0
                    continue
                ckey = esm_compare_key(raw_word)
                if not ckey:
                    self.round_word_points[(cat_idx, uid)] = 0
                    continue
                buckets.setdefault(ckey, []).append(uid)

            for uids in buckets.values():
                pts = 10 if len(uids) == 1 else 5
                for uid in uids:
                    self.round_word_points[(cat_idx, uid)] = pts
                    self.round_scores[uid] = self.round_scores.get(uid, 0) + pts

        for p in self.players:
            uid = int(p["id"])
            self.total_scores[uid] = self.prior_scores.get(uid, 0) + self.round_scores.get(uid, 0)

    def end_round_to_results(self) -> None:
        self.cancel_timer()
        self.status = "round_results"
        self.recalculate_round_scores()
        self.touch()

    def advance_to_next_round(self, now_mono: float | None = None) -> str:
        """فریز امتیاز دورهای قبلی و شروع دور بعد."""
        self.recalculate_round_scores()
        for p in self.players:
            uid = int(p["id"])
            self.prior_scores[uid] = self.total_scores.get(uid, 0)
        self.current_round += 1
        return self.start_new_round(now_mono=now_mono)

    def finalize_match(self) -> list[tuple[int, str, int]]:
        """تثبیت رده‌بندی نهایی بازی؛ بدون تغییر چندباره prior_scores."""
        self.cancel_timer()
        self.recalculate_round_scores()
        self.status = "finished"
        self.touch()
        ranked = sorted(
            ((int(p["id"]), str(p.get("name") or "بازیکن"), self.total_scores.get(int(p["id"]), 0))
             for p in self.players),
            key=lambda item: (-item[2], item[0]),
        )
        return ranked


def evict_expired_games(now_mono: float | None = None) -> int:
    """پاک‌سازی بازی‌های منقضی/رهاشده و نگه‌داشتن سقف RAM روی ۵۰۰ بازی."""
    now = time.monotonic() if now_mono is None else float(now_mono)
    removed = 0

    stale_cancel = [mk for mk, exp in _cancelled_msg_keys.items() if now > exp]
    for mk in stale_cancel:
        _cancelled_msg_keys.pop(mk, None)

    expired_ids = [
        gid for gid, g in _games_by_id.items()
        if (now - g.last_activity_at) > IDLE_EXPIRY_SECONDS
    ]
    for gid in expired_ids:
        g = _games_by_id.pop(gid, None)
        if g is not None:
            _game_id_by_msg_key.pop(g.msg_key, None)
            cancel_fn = getattr(g, "cancel_timer", None)
            if callable(cancel_fn):
                cancel_fn()
            removed += 1

    while len(_games_by_id) >= MAX_ACTIVE_GAMES:
        oldest_gid = min(_games_by_id, key=lambda k: _games_by_id[k].last_activity_at)
        g = _games_by_id.pop(oldest_gid, None)
        if g is not None:
            _game_id_by_msg_key.pop(g.msg_key, None)
            cancel_fn = getattr(g, "cancel_timer", None)
            if callable(cancel_fn):
                cancel_fn()
            removed += 1

    return removed


def register_game(game: BaseGameSession, now_mono: float | None = None) -> BaseGameSession:
    evict_expired_games(now_mono)
    _cancelled_msg_keys.pop(game.msg_key, None)
    _games_by_id[game.game_id] = game
    _game_id_by_msg_key[game.msg_key] = game.game_id
    return game


def unregister_game(game: BaseGameSession) -> None:
    """حذف ایمن بازی از رجیستری پیش از rematch (پاک‌سازی msg_key و gid)."""
    _games_by_id.pop(game.game_id, None)
    if _game_id_by_msg_key.get(game.msg_key) == game.game_id:
        _game_id_by_msg_key.pop(game.msg_key, None)
    _cancelled_msg_keys.pop(game.msg_key, None)


def new_game_id() -> str:
    gid = secrets.token_hex(4)
    while gid in _games_by_id:
        gid = secrets.token_hex(4)
    return gid


def get_game(game_id: str, now_mono: float | None = None) -> BaseGameSession | None:
    evict_expired_games(now_mono)
    return _games_by_id.get(game_id)


def get_game_by_msg_key(msg_key: str, now_mono: float | None = None) -> BaseGameSession | None:
    evict_expired_games(now_mono)
    gid = _game_id_by_msg_key.get(msg_key)
    return _games_by_id.get(gid) if gid else None


def mark_msg_cancelled(msg_key: str, now_mono: float | None = None) -> None:
    now = time.monotonic() if now_mono is None else float(now_mono)
    _cancelled_msg_keys[msg_key] = now + CANCELLED_TTL_SECONDS
    gid = _game_id_by_msg_key.pop(msg_key, None)
    if gid:
        g = _games_by_id.pop(gid, None)
        if g is not None:
            cancel_fn = getattr(g, "cancel_timer", None)
            if callable(cancel_fn):
                cancel_fn()


def is_msg_cancelled(msg_key: str, now_mono: float | None = None) -> bool:
    now = time.monotonic() if now_mono is None else float(now_mono)
    exp = _cancelled_msg_keys.get(msg_key)
    if exp is None:
        return False
    if now > exp:
        _cancelled_msg_keys.pop(msg_key, None)
        return False
    return True


def clear_all_games() -> None:
    """پاک‌سازی کامل رجیستری بازی‌ها (مناسب تست‌ها)."""
    for g in list(_games_by_id.values()):
        cancel_fn = getattr(g, "cancel_timer", None)
        if callable(cancel_fn):
            cancel_fn()
    _games_by_id.clear()
    _game_id_by_msg_key.clear()
    _cancelled_msg_keys.clear()
    _blackjack_games.clear()
    _hilo_games.clear()
    _bridge_games.clear()
    _penalty_games.clear()
    _roulette_games.clear()
