import os
from typing import Dict

# ==============================================================================
# GLOBAL CONFIGURATION & SECURITY CONSTANTS
# ==============================================================================
SELECT_DURATION_SEC = 45
DRAW_INTERVAL_SEC = 2.0
FINISHED_HOLD_SEC = 5.5
WINNER_DISPLAY_SEC = 5.5
MAX_CARTELAS = 500
BINGO_STAKES = [10.0, 20.0, 30.0, 50.0, 100.0]
COMMISSION_RATE = 0.20

WELCOME_BONUS_ETB = 10.0
REFERRAL_BONUS_ETB = 10.0
MIN_DEPOSIT_ETB = 10.0
MIN_WITHDRAW_ETB = 100.0
MAX_DEPOSIT_ETB = 50000.0
MAX_WITHDRAW_ETB = 50000.0

ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "@ethio_keno_play_26").strip()
BOT_USERNAME = os.environ.get("BOT_USERNAME", "ethio_keno_play_26_bot").strip()
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
WEBHOOK_SECRET_TOKEN = os.environ.get("WEBHOOK_SECRET_TOKEN", "").strip()
API_SECRET_KEY = os.environ.get("API_SECRET_KEY", "").strip()

WEBAPP_URL = (
    os.environ.get("WEBAPP_URL", "").strip()
    or os.environ.get("RENDER_EXTERNAL_URL", "").strip()
    or "https://ethio-keno-exlm.onrender.com"
).rstrip("/")

DB_PATH = os.environ.get("SECURITY_DB_PATH", "ethio_bingo_security.db")
TRANSACTIONS_DB_PATH = os.environ.get("TRANSACTIONS_DB_PATH", "transactions.db")

MAX_FRAUD_STRIKES = 4
DEPOSIT_RATE_LIMIT_COUNT = 5
DEPOSIT_RATE_LIMIT_WINDOW_SEC = 300
API_RATE_LIMIT_COUNT = 120
API_RATE_LIMIT_WINDOW_SEC = 60

PAYMENT_ACCOUNTS: Dict[str, dict] = {
    "CBE": {
        "bank": "CBE",
        "account_number": "1000682528641",
        "account_name": "Enyachew Amerga",
    },
    "Telebirr": {
        "bank": "Telebirr",
        "account_number": "0944123180",
        "account_name": "Enyachew Amerga",
    },
}

EXPECTED_CBE_ACCOUNT = os.environ.get("EXPECTED_CBE_ACCOUNT", PAYMENT_ACCOUNTS["CBE"]["account_number"]).strip()
EXPECTED_TELEBIRR_ACCOUNT = os.environ.get("EXPECTED_TELEBIRR_ACCOUNT", PAYMENT_ACCOUNTS["Telebirr"]["account_number"]).strip()
TELEBIRR_NUMBER = EXPECTED_TELEBIRR_ACCOUNT
CBE_ACCOUNT_NUMBER = EXPECTED_CBE_ACCOUNT

STAKE_SELECT_DURATIONS: Dict[float, int] = {
    10.0: 45,
    20.0: 45,
    30.0: 45,
    50.0: 45,
    100.0: 45,
}

# Verify.et & Links.et configuration (set in Render Environment)
VERIFY_ET_API_KEY = os.environ.get("VERIFY_ET_API_KEY", "").strip()
VERIFY_ET_URL = os.environ.get("VERIFY_ET_URL", "https://verify.et/api/verify").strip()
LINKS_ET_API_KEY = os.environ.get("LINKS_ET_API_KEY", "").strip()
