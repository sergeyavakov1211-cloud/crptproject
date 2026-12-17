from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

# ==================== Wallet Processing Settings ====================
PAUSE_BETWEEN_WALLETS: list[float] = [100, 150]   # Delay between wallets (seconds)
PAUSE_BETWEEN_MODULES: list[float] = [20, 60]     # Delay between modules inside wallet (seconds)
MAX_PARALLEL_ACCOUNTS = int(os.getenv("MAX_PARALLEL_ACCOUNTS", "1"))
SHUFFLE_WALLETS = True

FAUCET_STAGGER_SEC: list[float] = [45, 90]        # Delay between faucet requests across accounts (seconds)

MODULE_RETRIES_ON_ERROR = 1                        # Retry count after module error
MODULE_RETRY_DELAY_SEC = 16.0                      # Delay before module retry
TG_BOT_TOKEN = "8545550866:AAFs6EGUQkcNy6tLKhlbTIwwHENalzAjMAw"
TG_USER_ID = 422402711
TG_NOTIFY_MODE = "summary"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36"
)
PROXY_URL = ""
CURL_IMPERSONATE = "chrome124"
CURL_VERIFY_TLS = True
PROXY_DIRECT_FALLBACK_ON_CONNECT_ERROR = True
WALLETS_FILE = Path("wallets.json")

DEFAULT_REFERRAL_CODE = "undefined"
DEFAULT_CLAIM_RULE_ID = "a549900a-a82a-4507-bc8c-db043b1a4327"
REWARDS_BASE_URL = "https://rewards.testnet.app.canopynetwork.org"
VERIFY_POLL_INTERVAL_SEC = 5.0
VERIFY_MAX_POLLS = 12

ENABLE_LOGIN = True
ENABLE_TWITTER = True
ENABLE_DAILY_CHECKIN = True
ENABLE_WALLET_REGISTER = True
ENABLE_FAUCET = True
ENABLE_LAUNCHPAD = True
ENABLE_CLAIM = True
ENABLE_NFT_CLAIM = True
ENABLE_TX = False
ENABLE_VERIFY = False
CONTINUE_AFTER_MODULE_ERROR = True

TWITTER_HAR_FILE = ""
TWITTER_AUTH_TOKEN = ""
TWITTER_CT0 = ""
TWITTER_PROXY_URL = ""
TWITTER_CONNECT_ACTION_IDS = [
    "60ec7689b9ff6166ab86b3fd9e49e847876ddde181",
    "6068d6f7d334fca5539ba05acdad91dd308e3c0267",
    "6035126c01d0c0e492c6e9790dae70e63477f01c29",
]

DAILY_CHECKIN_RULE_ID = "d6ecdaab-53a5-4b32-a937-57d3586d1730"
DAILY_CHECKIN_REFERRAL_CODE = ""
DAILY_CHECKIN_UNLOCK_RULE_IDS = [
    "a549900a-a82a-4507-bc8c-db043b1a4327",
    "3fe286e9-dfc0-4217-bf04-ee7d21464506",
    "22a847cf-78e4-479d-b7a1-119d30614c48",
    "0b93e7fc-0ca1-4391-ac1d-16b8f498c4a9",
    "a4a3e1a5-3030-43e7-b908-8b4426d11ccb",
]
REQUIRE_TWITTER_CONNECTED = True
REQUIRE_QUESTS_AVAILABLE = True
QUEST_AVAILABILITY_RULE_IDS: list[str] = []
NFT_CLAIM_MIN_POINTS = 1000
NFT_CLAIM_MAX_SLOW_GAS_GWEI = 0.007199
NFT_CLAIM_CONTRACT_ID = "0xf52582cffa394b1462409401176b8a73c4e6fee5"
NFT_CLAIM_TOKEN_ID = 0
NFT_CLAIM_QUANTITY = 1

WALLET_REGISTER_PASSWORD_LENGTH = 8
WALLET_REGISTER_PASSWORD_SYMBOLS = "!Р Р†РІР‚С›РІР‚вЂњ;%?*"
WALLET_REGISTER_NICKNAME_PREFIX = "auto"
# If non-empty, this password is used for new wallet/import and overrides per-wallet secrets.
WALLET_REGISTER_FIXED_PASSWORD = "Gabi2001!"

LAUNCHPAD_BUY_CNPY_AMOUNT = 10_000
LAUNCHPAD_BUY_CNPY_AMOUNT_RANGE: list[int] = [10_000, 20_000]
LAUNCHPAD_MAX_TOKENS_PER_WALLET = 1
LAUNCHPAD_SELL_AFTER_BUY = True
LAUNCHPAD_SELL_PERCENT_RANGE: list[float] = [50.0, 100.0]
LAUNCHPAD_SHUFFLE_TOKENS = True
LAUNCHPAD_CHAIN_IDS: list[int] = []
# Пусто = не искать кошелёк по «левому» нику после сброса секретов; при необходимости задайте в wallet_secrets.
LAUNCHPAD_PREFERRED_WALLET_NICKNAME = ""
LAUNCHPAD_PREFERRED_CANOPY_ADDRESS = ""

# App flow settings.
DATA_DIR = Path("data")
APP_MODE: int | None = None  # 1, 2, 3 or None for interactive prompt.

# Database settings.
DB_URL = "sqlite+aiosqlite:///canopy_tasks.db"
DB_ECHO_SQL = False
DB_ENCRYPTION_SECRET = "change_me_please"
DB_DEFAULT_MAX_RETRIES = 1
DB_SHUFFLE_WALLETS = False
DB_SHUFFLE_TASKS = False
DB_WALLET_RANGE = ""
DB_TASK_RANGE = ""


@dataclass(slots=True, frozen=True)
class Settings:
    max_parallel_accounts: int
    module_retries_on_error: int
    module_retry_delay_sec: float
    shuffle_wallets: bool
    delay_between_wallet_min: float
    delay_between_wallet_max: float
    delay_between_modules_min: float
    delay_between_modules_max: float
    faucet_stagger_min: float
    faucet_stagger_max: float
    tg_bot_token: str
    tg_user_id: int
    tg_notify_mode: str
    user_agent: str
    proxy_url: str
    curl_impersonate: str
    curl_verify_tls: bool
    proxy_direct_fallback_on_connect_error: bool
    wallets_file: Path
    default_referral_code: str
    default_claim_rule_id: str
    rewards_base_url: str
    verify_poll_interval_sec: float
    verify_max_polls: int
    enable_login: bool
    enable_twitter: bool
    enable_daily_checkin: bool
    enable_wallet_register: bool
    enable_faucet: bool
    enable_launchpad: bool
    enable_claim: bool
    enable_nft_claim: bool
    enable_tx: bool
    enable_verify: bool
    continue_after_module_error: bool
    twitter_har_file: str
    twitter_auth_token: str
    twitter_ct0: str
    twitter_proxy_url: str
    twitter_connect_action_ids: list[str]

    daily_checkin_rule_id: str
    daily_checkin_referral_code: str
    daily_checkin_unlock_rule_ids: list[str]
    require_twitter_connected: bool
    require_quests_available: bool
    quest_availability_rule_ids: list[str]
    nft_claim_min_points: int
    nft_claim_max_slow_gas_gwei: float
    nft_claim_contract_id: str
    nft_claim_token_id: int
    nft_claim_quantity: int

    wallet_register_password_length: int
    wallet_register_password_symbols: str
    wallet_register_nickname_prefix: str
    wallet_register_fixed_password: str

    launchpad_buy_cnpy_amount: int
    launchpad_buy_cnpy_amount_range: list[int]
    launchpad_max_tokens_per_wallet: int
    launchpad_sell_after_buy: bool
    launchpad_sell_percent_range: list[float]
    launchpad_shuffle_tokens: bool
    launchpad_chain_ids: list[int]
    launchpad_preferred_wallet_nickname: str
    launchpad_preferred_canopy_address: str

    data_dir: Path
    app_mode: int | None
    db_url: str
    db_echo_sql: bool
    db_encryption_secret: str
    db_default_max_retries: int
    db_shuffle_wallets: bool
    db_shuffle_tasks: bool
    db_wallet_range: str
    db_task_range: str


def load_settings() -> Settings:
    return Settings(
        max_parallel_accounts=MAX_PARALLEL_ACCOUNTS,
        module_retries_on_error=MODULE_RETRIES_ON_ERROR,
        module_retry_delay_sec=MODULE_RETRY_DELAY_SEC,
        shuffle_wallets=SHUFFLE_WALLETS,
        delay_between_wallet_min=float(PAUSE_BETWEEN_WALLETS[0]),
        delay_between_wallet_max=float(PAUSE_BETWEEN_WALLETS[1]),
        delay_between_modules_min=float(PAUSE_BETWEEN_MODULES[0]),
        delay_between_modules_max=float(PAUSE_BETWEEN_MODULES[1]),
        faucet_stagger_min=float(FAUCET_STAGGER_SEC[0]),
        faucet_stagger_max=float(FAUCET_STAGGER_SEC[1]),
        tg_bot_token=TG_BOT_TOKEN,
        tg_user_id=TG_USER_ID,
        tg_notify_mode=TG_NOTIFY_MODE,
        user_agent=USER_AGENT,
        proxy_url=PROXY_URL.strip(),
        curl_impersonate=CURL_IMPERSONATE,
        curl_verify_tls=CURL_VERIFY_TLS,
        proxy_direct_fallback_on_connect_error=PROXY_DIRECT_FALLBACK_ON_CONNECT_ERROR,
        wallets_file=WALLETS_FILE,
        default_referral_code=DEFAULT_REFERRAL_CODE,
        default_claim_rule_id=DEFAULT_CLAIM_RULE_ID,
        rewards_base_url=REWARDS_BASE_URL.strip().rstrip("/"),
        verify_poll_interval_sec=VERIFY_POLL_INTERVAL_SEC,
        verify_max_polls=VERIFY_MAX_POLLS,
        enable_login=ENABLE_LOGIN,
        enable_twitter=ENABLE_TWITTER,
        enable_daily_checkin=ENABLE_DAILY_CHECKIN,
        enable_wallet_register=ENABLE_WALLET_REGISTER,
        enable_faucet=ENABLE_FAUCET,
        enable_launchpad=ENABLE_LAUNCHPAD,
        enable_claim=ENABLE_CLAIM,
        enable_nft_claim=ENABLE_NFT_CLAIM,
        enable_tx=ENABLE_TX,
        enable_verify=ENABLE_VERIFY,
        continue_after_module_error=CONTINUE_AFTER_MODULE_ERROR,
        twitter_har_file=TWITTER_HAR_FILE,
        twitter_auth_token=TWITTER_AUTH_TOKEN.strip(),
        twitter_ct0=TWITTER_CT0.strip(),
        twitter_proxy_url=TWITTER_PROXY_URL.strip(),
        twitter_connect_action_ids=[
            str(action_id).strip()
            for action_id in TWITTER_CONNECT_ACTION_IDS
            if str(action_id).strip()
        ],
        daily_checkin_rule_id=DAILY_CHECKIN_RULE_ID.strip(),
        daily_checkin_referral_code=DAILY_CHECKIN_REFERRAL_CODE.strip(),
        daily_checkin_unlock_rule_ids=[
            str(rule_id).strip()
            for rule_id in DAILY_CHECKIN_UNLOCK_RULE_IDS
            if str(rule_id).strip()
        ],
        require_twitter_connected=REQUIRE_TWITTER_CONNECTED,
        require_quests_available=REQUIRE_QUESTS_AVAILABLE,
        quest_availability_rule_ids=[
            str(rule_id).strip()
            for rule_id in QUEST_AVAILABILITY_RULE_IDS
            if str(rule_id).strip()
        ],
        nft_claim_min_points=int(NFT_CLAIM_MIN_POINTS),
        nft_claim_max_slow_gas_gwei=float(NFT_CLAIM_MAX_SLOW_GAS_GWEI),
        nft_claim_contract_id=NFT_CLAIM_CONTRACT_ID.strip().lower(),
        nft_claim_token_id=int(NFT_CLAIM_TOKEN_ID),
        nft_claim_quantity=int(NFT_CLAIM_QUANTITY),
        wallet_register_password_length=WALLET_REGISTER_PASSWORD_LENGTH,
        wallet_register_password_symbols=WALLET_REGISTER_PASSWORD_SYMBOLS,
        wallet_register_nickname_prefix=WALLET_REGISTER_NICKNAME_PREFIX,
        wallet_register_fixed_password=WALLET_REGISTER_FIXED_PASSWORD.strip(),
        launchpad_buy_cnpy_amount=LAUNCHPAD_BUY_CNPY_AMOUNT,
        launchpad_buy_cnpy_amount_range=[
            int(value)
            for value in LAUNCHPAD_BUY_CNPY_AMOUNT_RANGE
        ],
        launchpad_max_tokens_per_wallet=LAUNCHPAD_MAX_TOKENS_PER_WALLET,
        launchpad_sell_after_buy=LAUNCHPAD_SELL_AFTER_BUY,
        launchpad_sell_percent_range=[
            float(value)
            for value in LAUNCHPAD_SELL_PERCENT_RANGE
        ],
        launchpad_shuffle_tokens=LAUNCHPAD_SHUFFLE_TOKENS,
        launchpad_chain_ids=list(LAUNCHPAD_CHAIN_IDS),
        launchpad_preferred_wallet_nickname=LAUNCHPAD_PREFERRED_WALLET_NICKNAME.strip(),
        launchpad_preferred_canopy_address=LAUNCHPAD_PREFERRED_CANOPY_ADDRESS.strip().lower(),
        data_dir=DATA_DIR,
        app_mode=APP_MODE,
        db_url=DB_URL,
        db_echo_sql=DB_ECHO_SQL,
        db_encryption_secret=DB_ENCRYPTION_SECRET,
        db_default_max_retries=DB_DEFAULT_MAX_RETRIES,
        db_shuffle_wallets=DB_SHUFFLE_WALLETS,
        db_shuffle_tasks=DB_SHUFFLE_TASKS,
        db_wallet_range=DB_WALLET_RANGE,
        db_task_range=DB_TASK_RANGE,
    )
