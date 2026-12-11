import os
from zoneinfo import ZoneInfo
from eth_account import Account
from hyperliquid.exchange import Exchange
from hyperliquid.info import Info
from hyperliquid.utils import constants

# --- Required Secrets ---
SECRET_PASSPHRASE = os.environ["WEBHOOK_SECRET"]
MAIN_ADDRESS = os.environ["HL_MAIN_ADDRESS"]
API_PRIVATE_KEY = os.environ["HL_API_PRIVATE_KEY"]

# --- Optional Integrations ---
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
API_EXPIRY_STR = os.environ.get("API_EXPIRY_DATE", "2027-06-06")

XAI_API_KEY = os.environ.get("XAI_API_KEY", "")
XAI_MODEL = os.environ.get("XAI_MODEL", "grok-4.3")
RENDER_API_KEY = os.environ.get("RENDER_API_KEY", "")
RENDER_SERVICE_ID = os.environ.get("RENDER_SERVICE_ID", "")
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
GITHUB_REPO = os.environ.get("GITHUB_REPO", "DayyleWebber/hyperliquid-webhook")

FLEET_URLS = [u.strip() for u in os.environ.get("FLEET_URLS", "").split(",") if u.strip()]
INITIAL_COINS = [c.strip().upper() for c in os.environ.get("ALERT_COINS", "").split(",") if c.strip()]

USE_TESTNET = os.environ.get("USE_TESTNET", "true").lower() == "true"
BASE_URL = constants.TESTNET_API_URL if USE_TESTNET else constants.MAINNET_API_URL

# --- Hyperliquid SDK Clients ---
api_wallet = Account.from_key(API_PRIVATE_KEY)
info = Info(BASE_URL, skip_ws=True)
exchange = Exchange(api_wallet, BASE_URL, account_address=MAIN_ADDRESS)

# --- Shared Runtime State ---
UK_TZ = ZoneInfo("Europe/London")
REPO_FILES = (
    "main.py",
    "config.py",
    "hyperliquid_service.py",
    "telegram_ui.py",
    "grok_supervisor.py",
    "requirements.txt",
)

BOT_PAUSED: bool = False
OVERRIDE_USD_AMOUNT: float | None = None
BLOCKED_COINS: set[str] = set()
LEVERAGE_SETTINGS: dict[str, int] = {}
ACTIVE_ALERT_COINS: dict[str, float] = {}

GROK_CHAT_ACTIVE: bool = False
GROK_CHAT_HISTORY: list[dict] = []
LAST_AUDIT_SUMMARY: str = ""
LAST_PROPOSED_FILE: dict[str, str] | None = None
LAST_UPDATE_ID: int = 0

RECENT_WEBHOOKS: dict[tuple[str, str], float] = {}
DUPLICATE_COOLDOWN_SECONDS: float = 15.0

# Optional secondary address for merging historical fills (old wallet)
HISTORY_ADDRESS = os.environ.get("HISTORY_ADDRESS", "").strip()

# --- Scaling Targets (12-month goal) ---
TARGET_TOTAL_EXPOSURE_USD: float = 1000.0   # Total across all 3 bots
TARGET_BOT_SHARE: float = 1 / 3             # This bot's portion (adjust as needed)