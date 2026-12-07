import os
import sys
from dotenv import load_dotenv

load_dotenv()


def _require(name: str) -> str:
    """خواندن متغیر محیطی اجباری"""
    val = os.getenv(name, "").strip()
    if not val:
        print(f"FATAL: {name} is not set in .env", flush=True)
        sys.exit(1)
    return val


# ── Bot ──
BOT_TOKEN: str = _require("BOT_TOKEN")

# ── Admin ──
ADMIN_TELEGRAM_ID: int = int(_require("ADMIN_TELEGRAM_ID"))

# ── Telegram API ──
TELEGRAM_API_ID: int = int(_require("TELEGRAM_API_ID"))
TELEGRAM_API_HASH: str = _require("TELEGRAM_API_HASH")

# ── Paths ──
BASE_DIR: str = os.path.dirname(os.path.abspath(__file__))
DATA_DIR: str = os.path.join(BASE_DIR, "data")
SESSIONS_DIR: str = os.path.join(BASE_DIR, "sessions")
DOWNLOADS_DIR: str = os.path.join(BASE_DIR, "downloads")
LOGS_DIR: str = os.path.join(BASE_DIR, "logs")

for _d in [DATA_DIR, SESSIONS_DIR, DOWNLOADS_DIR, LOGS_DIR]:
    os.makedirs(_d, exist_ok=True)

# ── Database (SQLite dev) ──
DB_PATH: str = os.getenv("DB_PATH", os.path.join(DATA_DIR, "selfbot.db"))
DB_DSN: str = os.getenv("DATABASE_URL") or (
    f"sqlite+aiosqlite:///{DB_PATH.replace(os.sep, '/')}"
)

# ── Encryption ──
ENCRYPTION_KEY: str = _require("ENCRYPTION_KEY")

# ── Security ──
MAX_LOGIN_ATTEMPTS: int = int(os.getenv("MAX_LOGIN_ATTEMPTS", "3"))
LOGIN_TIMEOUT: int = int(os.getenv("LOGIN_TIMEOUT_SECONDS", "120"))
MAX_CLIENTS: int = int(os.getenv("MAX_CLIENTS_PER_SERVER", "20"))

# ── Subscription ──
MONTHLY_PRICE_TOMAN: int = 150_000