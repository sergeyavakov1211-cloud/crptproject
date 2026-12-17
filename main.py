import asyncio
import dataclasses
import getpass
import inspect
import json
import random
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from eth_account import Account
from loguru import logger

from config import Settings, load_settings
from modules.claim import fetch_claim_status, fetch_referral_code, fetch_rewards_profile, run_claim
from modules.daily_checkin import run_daily_checkin
from modules.faucet import run_faucet
from modules.launchpad import (
    ENABLE_LEGACY_BUY_ENDPOINT_FALLBACK,
    find_wallet_addresses_by_password,
    fetch_wallet_export,
    fetch_wallet_portfolio,
    run_launchpad,
)
from modules.login import run_login
from modules.nft_claim import run_nft_claim
from modules.testnet_auth import run_testnet_auth
from modules.tx import build_raw_transaction_from_template, fetch_chain_height, send_raw_transaction
from modules.wallet_register import run_wallet_register
from modules.verify import verify_claim_rule, verify_transaction_status
from utils.http import HttpClient
from utils.randomizer import shuffle_wallets, sleep_range
from utils.retry import run_with_retry
from utils.telegram import TelegramNotifier


EXPLORER_SEARCH_BASE_URL = "https://testnet.app.canopynetwork.org/explorer?q="
TWITTER_RESULT_FILE_LOCK = asyncio.Lock()
AUTO_REFERRAL_SEED_ACCOUNTS = 5
TWITTER_PROFILE_SYNC_POLL_INTERVAL_SEC = 1.5
TWITTER_PROFILE_SYNC_BASE_POLLS = 2
TWITTER_PROFILE_SYNC_EXTRA_POLLS_AFTER_FINALIZE = 5
SUPPORTED_CURL_IMPERSONATES = {
    "chrome99",
    "chrome100",
    "chrome101",
    "chrome104",
    "chrome107",
    "chrome110",
    "chrome116",
    "chrome119",
    "chrome120",
    "chrome123",
    "chrome124",
    "chrome131",
    "chrome99_android",
    "chrome131_android",
    "edge99",
    "edge101",
    "firefox133",
    "safari15_3",
    "safari15_5",
    "safari17_0",
    "safari18_0",
    "safari17_2_ios",
    "safari18_0_ios",
}


class TwitterReservePool:
    def __init__(self, accounts: list[dict[str, str]]) -> None:
        self._lock = asyncio.Lock()
        self._accounts: dict[str, dict[str, str]] = {}
        self._order: list[str] = []
        self._in_use: set[str] = set()
        self._failed: set[str] = set()
        self._success: set[str] = set()
        for account in accounts:
            key = self._build_key(account)
            if not key or key in self._accounts:
                continue
            normalized = {
                "twitter_auth_token": str(account.get("twitter_auth_token") or "").strip(),
                "twitter_ct0": str(account.get("twitter_ct0") or "").strip(),
                "twitter_har_file": str(account.get("twitter_har_file") or "").strip(),
                "twitter_proxy": str(account.get("twitter_proxy") or "").strip(),
                "twitter_user_agent": str(account.get("twitter_user_agent") or "").strip(),
                "twitter_curl_impersonate": str(account.get("twitter_curl_impersonate") or "").strip().lower(),
            }
            if not normalized["twitter_auth_token"]:
                continue
            self._accounts[key] = normalized
            self._order.append(key)

    @staticmethod
    def _build_key(account: dict[str, Any]) -> str:
        auth_token = str(account.get("twitter_auth_token") or "").strip()
        ct0 = str(account.get("twitter_ct0") or "").strip()
        return f"{auth_token}|{ct0}"

    def total(self) -> int:
        return len(self._order)

    async def acquire(self, exclude_keys: set[str] | None = None) -> tuple[str, dict[str, str]] | None:
        excluded = exclude_keys or set()
        async with self._lock:
            for key in self._order:
                if key in excluded:
                    continue
                if key in self._in_use or key in self._failed or key in self._success:
                    continue
                account = self._accounts.get(key)
                if not account:
                    continue
                self._in_use.add(key)
                return key, dict(account)
        return None

    async def mark_failed(self, key: str) -> None:
        async with self._lock:
            self._in_use.discard(key)
            self._failed.add(key)

    async def mark_success(self, key: str) -> None:
        async with self._lock:
            self._in_use.discard(key)
            self._success.add(key)


def setup_logging() -> None:
    logger.remove()
    logger.add(
        sys.stderr,
        colorize=True,
        format="<green>{time:YYYY-MM-DD HH:mm:ss.SSS}</green> | <level>{message}</level>",
    )


def _log_level_for_status(status: str) -> str:
    normalized = str(status or "").strip().lower()
    if normalized in {"error", "failed"}:
        return "error"
    if normalized in {"skip", "warning", "warn"}:
        return "warning"
    if normalized in {"success", "done"}:
        return "success"
    return "info"


def _normalize_tx_hash(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text.startswith("0x"):
        text = text[2:]
    if len(text) != 64:
        return ""
    if any(ch not in "0123456789abcdef" for ch in text):
        return ""
    return text


def _build_explorer_tx_search_url(tx_hash: str) -> str:
    normalized = _normalize_tx_hash(tx_hash)
    if not normalized:
        return ""
    return f"{EXPLORER_SEARCH_BASE_URL}{quote(normalized, safe='')}"


def _collect_unique_tx_hashes(tx_hashes: list[Any]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw in tx_hashes:
        normalized = _normalize_tx_hash(raw)
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        result.append(normalized)
    return result


def log_tx_hashes_with_explorer(wallet: str, module: str, tx_hashes: list[Any]) -> None:
    normalized_hashes = _collect_unique_tx_hashes(tx_hashes)
    if not normalized_hashes:
        return
    log_event(wallet, module, "info", f"tx_hashes={','.join(normalized_hashes)}")
    links = [
        f"{tx_hash}:{_build_explorer_tx_search_url(tx_hash)}"
        for tx_hash in normalized_hashes
    ]
    log_event(wallet, module, "info", f"explorer_links={'; '.join(links)}")


def log_event(wallet: str, module: str, status: str, details: str = "") -> None:
    suffix = f" {details}" if details else ""
    message = f"[{wallet}] [{module}] [{status}]{suffix}"
    level = _log_level_for_status(status)
    getattr(logger, level)(message)


setup_logging()


class DataInputError(Exception):
    pass


def load_wallets(file_path: Path) -> list[dict[str, Any]]:
    if not file_path.exists():
        raise FileNotFoundError(f"Wallet file was not found: {file_path}")
    raw = json.loads(file_path.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, list):
        raise ValueError("Wallet file must contain a JSON array.")
    normalized: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        normalized.append(item)
    return normalized


def _read_data_lines(file_path: Path) -> list[str]:
    if not file_path.exists():
        return []
    raw = file_path.read_text(encoding="utf-8-sig")
    lines = [line.strip() for line in raw.splitlines()]
    return [line for line in lines if line and not line.startswith("#")]


def _ensure_data_templates(data_dir: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)

    wallets_file = data_dir / "wallets.txt"
    if not wallets_file.exists():
        wallets_file.write_text(
            "# Р вЂќР С•Р В±Р В°Р Р†РЎРЉРЎвЂљР Вµ Р С—Р С• 1 Р С”Р С•РЎв‚¬Р ВµР В»РЎРЉР С”РЎС“ Р Р† РЎРѓРЎвЂљРЎР‚Р С•Р С”РЎС“\n"
            "# Р В¤Р С•РЎР‚Р СР В°РЎвЂљ: private_key Р С‘Р В»Р С‘ private_key|canopy_address|evm_address|name\n"
            "# Р СџРЎР‚Р С‘Р СР ВµРЎР‚:\n"
            "# 0xYOUR_PRIVATE_KEY|canopy_hex_without_0x|0xYourEvmAddress|wallet-1\n",
            encoding="utf-8",
        )

    proxies_file = data_dir / "proxies.txt"
    if not proxies_file.exists():
        proxies_file.write_text(
            "# Р СџР С• 1 Р С—РЎР‚Р С•Р С”РЎРѓР С‘ Р Р† РЎРѓРЎвЂљРЎР‚Р С•Р С”РЎС“, Р С‘Р Р…Р Т‘Р ВµР С”РЎРѓ РЎРѓР С•Р Р†Р С—Р В°Р Т‘Р В°Р ВµРЎвЂљ РЎРѓ wallets.txt\n"
            "# Р вЂўРЎРѓР В»Р С‘ Р С—РЎР‚Р С•Р С”РЎРѓР С‘ Р Р…Р Вµ Р Р…РЎС“Р В¶Р ВµР Р…: -\n",
            encoding="utf-8",
        )

    twitter_file = data_dir / "twitter.txt"
    if not twitter_file.exists():
        twitter_file.write_text(
            "# Р СџР С• 1 РЎРѓРЎвЂљРЎР‚Р С•Р С”Р Вµ twitter-Р Т‘Р В°Р Р…Р Р…РЎвЂ№РЎвЂ¦ Р Р…Р В° Р С”Р С•РЎв‚¬Р ВµР В»Р ВµР С”\n"
            "# Р В¤Р С•РЎР‚Р СР В°РЎвЂљ: auth_token|ct0|har_file|twitter_proxy|twitter_user_agent|twitter_curl_impersonate (har_file Р С•Р С—РЎвЂ Р С‘Р С•Р Р…Р В°Р В»РЎРЉР Р…Р С•)\n",
            encoding="utf-8",
        )

    twitter_reserve_file = data_dir / "twitter_reserve.txt"
    if not twitter_reserve_file.exists():
        twitter_reserve_file.write_text(
            "# Р В Р ВµР В·Р ВµРЎР‚Р Р†Р Р…РЎвЂ№Р Вµ twitter-Р В°Р С”Р С”Р В°РЎС“Р Р…РЎвЂљРЎвЂ№ (Р С—Р С• 1 РЎРѓРЎвЂљРЎР‚Р С•Р С”Р Вµ)\n"
            "# Р В¤Р С•РЎР‚Р СР В°РЎвЂљ: auth_token|ct0|har_file|twitter_proxy|twitter_user_agent|twitter_curl_impersonate\n",
            encoding="utf-8",
        )

def _parse_key_value_line(line: str) -> dict[str, str]:
    if "=" not in line:
        return {}
    chunks = [chunk.strip() for chunk in re.split(r"[;,]", line) if chunk.strip()]
    data: dict[str, str] = {}
    for chunk in chunks:
        if "=" not in chunk:
            continue
        key, value = chunk.split("=", 1)
        data[key.strip().lower()] = value.strip()
    return data


def _split_delimited_line(line: str) -> list[str]:
    for separator in ("|", ";", ","):
        if separator in line:
            return [part.strip() for part in line.split(separator)]
    return [line.strip()]


WALLET_REGISTER_NICKNAME_WORDS = (
    "wolf",
    "tiger",
    "lynx",
    "falcon",
    "mustang",
    "supra",
    "camaro",
    "tesla",
    "porsche",
    "gtr",
)


def _build_wallet_register_nickname(
    *,
    explicit_nickname: str,
    configured_prefix: str,
    wallet_name: str,
) -> str:
    explicit = str(explicit_nickname or "").strip()
    if explicit:
        return explicit[:32]

    prefix = str(configured_prefix or "").strip()
    if not prefix or prefix.lower() in {"auto", "random"}:
        prefix = random.choice(WALLET_REGISTER_NICKNAME_WORDS)

    tail = re.sub(r"[^A-Za-z0-9]+", "", str(wallet_name or ""))[-8:].lower()
    if not tail:
        tail = "".join(random.choice("0123456789") for _ in range(4))

    return f"{prefix}-{tail}"[:32]


def _safe_wallet_secret_name(raw: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(raw or "")).strip("_") or "wallet"


def _load_wallet_secret_from_data_dir(
    *,
    data_dir: Path,
    wallet_payload: dict[str, Any],
) -> dict[str, Any] | None:
    secret_dir = data_dir / "wallet_secrets"
    if not secret_dir.exists():
        return None

    candidate_names: list[str] = []
    for raw in (
        wallet_payload.get("evm_address"),
        wallet_payload.get("name"),
        wallet_payload.get("canopy_address"),
    ):
        value = str(raw or "").strip()
        if value:
            candidate_names.append(_safe_wallet_secret_name(value))

    seen: set[str] = set()
    for safe_name in candidate_names:
        if safe_name in seen:
            continue
        seen.add(safe_name)
        secret_path = secret_dir / f"{safe_name}.json"
        if not secret_path.exists():
            continue
        try:
            parsed = json.loads(secret_path.read_text(encoding="utf-8-sig"))
        except Exception:  # noqa: BLE001
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _parse_wallet_line(line: str) -> dict[str, Any]:
    if line.startswith("{") and line.endswith("}"):
        parsed = json.loads(line)
        if isinstance(parsed, dict):
            return dict(parsed)
        raise ValueError("JSON wallet line must be an object.")

    key_values = _parse_key_value_line(line)
    if key_values:
        private_key = key_values.get("private_key") or key_values.get("pk")
        if not private_key:
            raise ValueError("wallets.txt key=value line must contain private_key or pk.")
        payload: dict[str, Any] = {"private_key": private_key}
        field_map = {
            "name": "name",
            "evm_address": "evm_address",
            "canopy_address": "canopy_address",
            "user_agent": "user_agent",
            "ua": "user_agent",
            "curl_impersonate": "curl_impersonate",
            "impersonate": "curl_impersonate",
            "twitter_user_agent": "twitter_user_agent",
            "twitter_curl_impersonate": "twitter_curl_impersonate",
            "wallet_password": "wallet_password",
            "launchpad_wallet_password": "launchpad_wallet_password",
            "wallet_nickname": "wallet_nickname",
            "launchpad_wallet_nickname": "launchpad_wallet_nickname",
            "launchpad_canopy_address": "launchpad_canopy_address",
            "preferred_wallet_nickname": "launchpad_wallet_nickname",
            "preferred_canopy_address": "launchpad_canopy_address",
            "preferred_wallet_password": "launchpad_wallet_password",
            "referral_code": "referral_code",
            "claim_rule_id": "claim_rule_id",
            "daily_checkin_rule_id": "daily_checkin_rule_id",
            "daily_checkin_referral_code": "daily_checkin_referral_code",
        }
        for src, dst in field_map.items():
            value = key_values.get(src)
            if value:
                payload[dst] = value
        return payload

    parts = _split_delimited_line(line)
    if not parts or not parts[0]:
        raise ValueError("wallets.txt contains an empty wallet line.")
    payload = {"private_key": parts[0]}
    if len(parts) > 1 and parts[1]:
        payload["canopy_address"] = parts[1]
    if len(parts) > 2 and parts[2]:
        payload["evm_address"] = parts[2]
    if len(parts) > 3 and parts[3]:
        payload["name"] = parts[3]
    if len(parts) > 4 and parts[4]:
        payload["wallet_password"] = parts[4]
    if len(parts) > 5 and parts[5]:
        payload["wallet_nickname"] = parts[5]
    if len(parts) > 6 and parts[6]:
        payload["launchpad_wallet_nickname"] = parts[6]
    if len(parts) > 7 and parts[7]:
        payload["launchpad_canopy_address"] = parts[7]
    if len(parts) > 8 and parts[8]:
        payload["launchpad_wallet_password"] = parts[8]
    return payload


def _derive_evm_address(private_key: str) -> str | None:
    try:
        key = private_key.strip()
        if not key:
            return None
        if key.startswith("0x") or key.startswith("0X"):
            key = key[2:]
        if len(key) != 64:
            return None
        return str(Account.from_key(f"0x{key}").address)
    except Exception:  # noqa: BLE001
        return None


def _parse_twitter_line(line: str) -> dict[str, Any]:
    if line.startswith("{") and line.endswith("}"):
        parsed = json.loads(line)
        if isinstance(parsed, dict):
            return dict(parsed)
        raise ValueError("JSON twitter line must be an object.")

    key_values = _parse_key_value_line(line)
    if key_values:
        payload: dict[str, Any] = {}
        auth_token = (
            key_values.get("twitter_auth_token")
            or key_values.get("auth_token")
            or key_values.get("token")
        )
        if auth_token:
            payload["twitter_auth_token"] = auth_token
        ct0 = key_values.get("twitter_ct0") or key_values.get("ct0")
        if ct0:
            payload["twitter_ct0"] = ct0
        har_file = key_values.get("twitter_har_file") or key_values.get("har_file")
        if har_file:
            payload["twitter_har_file"] = har_file
        proxy = key_values.get("twitter_proxy") or key_values.get("proxy")
        if proxy:
            payload["twitter_proxy"] = proxy
        user_agent = (
            key_values.get("twitter_user_agent")
            or key_values.get("user_agent")
            or key_values.get("ua")
        )
        if user_agent:
            payload["twitter_user_agent"] = user_agent
        twitter_curl_impersonate = (
            key_values.get("twitter_curl_impersonate")
            or key_values.get("curl_impersonate")
            or key_values.get("impersonate")
        )
        if twitter_curl_impersonate:
            payload["twitter_curl_impersonate"] = twitter_curl_impersonate
        return payload

    parts = _split_delimited_line(line)
    payload: dict[str, Any] = {}
    if len(parts) > 0 and parts[0]:
        payload["twitter_auth_token"] = parts[0]
    if len(parts) > 1 and parts[1]:
        payload["twitter_ct0"] = parts[1]
    if len(parts) > 2 and parts[2]:
        payload["twitter_har_file"] = parts[2]
    if len(parts) > 3 and parts[3]:
        payload["twitter_proxy"] = parts[3]
    if len(parts) > 4 and parts[4]:
        payload["twitter_user_agent"] = parts[4]
    if len(parts) > 5 and parts[5]:
        payload["twitter_curl_impersonate"] = parts[5]
    return payload


def _twitter_credential_key(credential: dict[str, Any]) -> str:
    auth_token = str(credential.get("twitter_auth_token") or "").strip()
    ct0 = str(credential.get("twitter_ct0") or "").strip()
    return f"{auth_token}|{ct0}"


def _serialize_twitter_credential_line(credential: dict[str, Any]) -> str:
    return "|".join(
        [
            str(credential.get("twitter_auth_token") or "").strip(),
            str(credential.get("twitter_ct0") or "").strip(),
            str(credential.get("twitter_har_file") or "").strip(),
            str(credential.get("twitter_proxy") or "").strip(),
            str(credential.get("twitter_user_agent") or "").strip(),
            str(credential.get("twitter_curl_impersonate") or "").strip().lower(),
        ]
    )


def _build_twitter_credential(
    *,
    auth_token: str,
    ct0: str,
    har_file: str,
    proxy_url: str,
    user_agent: str,
    curl_impersonate: str,
) -> dict[str, str]:
    return {
        "twitter_auth_token": str(auth_token or "").strip(),
        "twitter_ct0": str(ct0 or "").strip(),
        "twitter_har_file": str(har_file or "").strip(),
        "twitter_proxy": str(proxy_url or "").strip(),
        "twitter_user_agent": str(user_agent or "").strip(),
        "twitter_curl_impersonate": str(curl_impersonate or "").strip().lower(),
    }


def _load_twitter_reserve_accounts(data_dir: Path) -> list[dict[str, str]]:
    reserve_path = data_dir / "twitter_reserve.txt"
    lines = _read_data_lines(reserve_path)
    result: list[dict[str, str]] = []
    for index, line in enumerate(lines):
        try:
            payload = _parse_twitter_line(line)
        except Exception as exc:  # noqa: BLE001
            raise DataInputError(f"РћС€РёР±РєР° РІ twitter_reserve.txt, СЃС‚СЂРѕРєР° {index + 1}: {exc}") from exc
        credential = _build_twitter_credential(
            auth_token=str(payload.get("twitter_auth_token") or ""),
            ct0=str(payload.get("twitter_ct0") or ""),
            har_file=str(payload.get("twitter_har_file") or ""),
            proxy_url=str(payload.get("twitter_proxy") or ""),
            user_agent=str(payload.get("twitter_user_agent") or ""),
            curl_impersonate=str(payload.get("twitter_curl_impersonate") or ""),
        )
        if not credential["twitter_auth_token"]:
            continue
        result.append(credential)
    return result


def _normalize_data_proxy_line(line: str) -> str:
    cleaned = str(line or "").strip()
    if not cleaned or cleaned.lower() in {"-", "none", "null"}:
        return ""
    return cleaned


def _proxy_pool_from_data_dir(data_dir: Path) -> list[str]:
    lines = _read_data_lines(data_dir / "proxies.txt")
    seen: set[str] = set()
    ordered: list[str] = []
    for line in lines:
        normalized = _normalize_data_proxy_line(line)
        if normalized and normalized not in seen:
            seen.add(normalized)
            ordered.append(normalized)
    return ordered


def _collect_wallet_resolved_proxies(wallets: list[dict[str, Any]], settings: Settings) -> set[str]:
    resolved: set[str] = set()
    for wallet in wallets:
        proxy = str(
            wallet.get("twitter_proxy")
            or wallet.get("proxy")
            or settings.proxy_url
            or ""
        ).strip()
        if proxy:
            resolved.add(proxy)
    return resolved


def _assign_missing_twitter_reserve_fields(
    reserve_accounts: list[dict[str, str]],
    wallets: list[dict[str, Any]],
    settings: Settings,
    data_dir: Path,
) -> None:
    """Fill empty twitter_proxy / twitter_user_agent in twitter_reserve.txt from proxies.txt and config."""
    if not reserve_accounts:
        return
    wallet_proxies = _collect_wallet_resolved_proxies(wallets, settings)
    pool = _proxy_pool_from_data_dir(data_dir)
    global_proxy = str(settings.proxy_url or "").strip()

    reserve_used_proxies: set[str] = set()
    filled_proxy = 0
    filled_ua = 0

    for idx, cred in enumerate(reserve_accounts):
        if not str(cred.get("twitter_proxy") or "").strip():
            chosen = ""
            for j in range(len(pool) if pool else 0):
                candidate = pool[(idx + j) % len(pool)]
                if candidate in wallet_proxies or candidate in reserve_used_proxies:
                    continue
                chosen = candidate
                break
            if not chosen and global_proxy:
                if global_proxy not in wallet_proxies and global_proxy not in reserve_used_proxies:
                    chosen = global_proxy
            if chosen:
                cred["twitter_proxy"] = chosen
                reserve_used_proxies.add(chosen)
                filled_proxy += 1

        if not str(cred.get("twitter_user_agent") or "").strip():
            base_ua = str(settings.user_agent or "").strip()
            if base_ua:
                cred["twitter_user_agent"] = _diversify_user_agent_string(base_ua, idx + 1000)
                filled_ua += 1

    if filled_proxy:
        log_event(
            "twitter",
            "reserve",
            "info",
            f"filled twitter_proxy for {filled_proxy} reserve line(s) from data/proxies.txt or PROXY_URL",
        )
    if filled_ua:
        log_event(
            "twitter",
            "reserve",
            "info",
            f"filled twitter_user_agent for {filled_ua} reserve line(s) from config USER_AGENT",
        )


async def _append_twitter_result_line(
    *,
    file_path: Path,
    wallet_name: str,
    credential: dict[str, Any],
    reason: str,
) -> None:
    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    serialized = _serialize_twitter_credential_line(credential)
    suffix = f" # wallet={wallet_name} reason={reason}" if reason else f" # wallet={wallet_name}"
    line = f"{timestamp} {serialized}{suffix}\n"
    file_path.parent.mkdir(parents=True, exist_ok=True)
    async with TWITTER_RESULT_FILE_LOCK:
        with file_path.open("a", encoding="utf-8") as file_obj:
            file_obj.write(line)


def _resolve_sqlite_db_path(db_url: str) -> Path | None:
    normalized = str(db_url or "").strip()
    prefix = "sqlite+aiosqlite:///"
    if normalized.startswith(prefix):
        raw_path = normalized[len(prefix):]
        if not raw_path:
            return None
        return Path(raw_path)
    return None


def _update_wallet_twitter_in_sqlite(
    *,
    db_path: Path,
    wallet: dict[str, Any],
    credential: dict[str, Any],
) -> bool:
    if not db_path.exists():
        return False

    wallet_row_id = wallet.get("__db_wallet_id")
    evm_address = str(wallet.get("evm_address") or "").strip().lower()
    wallet_name = str(wallet.get("name") or "").strip()
    if wallet_row_id is None and not evm_address and not wallet_name:
        return False

    connection = sqlite3.connect(str(db_path))
    try:
        cursor = connection.cursor()

        resolved_wallet_id: int | None = None
        if wallet_row_id is not None:
            try:
                candidate_wallet_id = int(wallet_row_id)
            except (TypeError, ValueError):
                candidate_wallet_id = None
            if candidate_wallet_id is not None:
                cursor.execute(
                    "SELECT id FROM wallets WHERE id = ? LIMIT 1",
                    (candidate_wallet_id,),
                )
                row = cursor.fetchone()
                if row:
                    resolved_wallet_id = int(row[0])

        if resolved_wallet_id is None and evm_address:
            cursor.execute(
                """
                SELECT id
                FROM wallets
                WHERE lower(COALESCE(evm_address, address, '')) = ?
                LIMIT 1
                """,
                (evm_address,),
            )
            row = cursor.fetchone()
            if row:
                resolved_wallet_id = int(row[0])

        if resolved_wallet_id is None and wallet_name:
            cursor.execute(
                """
                SELECT id
                FROM wallets
                WHERE name = ?
                LIMIT 1
                """,
                (wallet_name,),
            )
            row = cursor.fetchone()
            if row:
                resolved_wallet_id = int(row[0])

        if resolved_wallet_id is None:
            return False

        cursor.execute(
            """
            UPDATE wallets
            SET twitter_auth_token = ?, twitter_ct0 = ?, twitter_har_file = ?, twitter_proxy = ?
            WHERE id = ?
            """,
            (
                str(credential.get("twitter_auth_token") or "").strip(),
                str(credential.get("twitter_ct0") or "").strip(),
                str(credential.get("twitter_har_file") or "").strip(),
                str(credential.get("twitter_proxy") or "").strip(),
                resolved_wallet_id,
            ),
        )
        updated_rows = int(cursor.rowcount or 0)

        cursor.execute(
            "SELECT extra_data FROM wallets WHERE id = ? LIMIT 1",
            (resolved_wallet_id,),
        )
        extra_row = cursor.fetchone()
        parsed_extra: dict[str, Any] = {}
        if extra_row:
            extra_raw = extra_row[0]
            if isinstance(extra_raw, (bytes, bytearray)):
                try:
                    extra_raw = extra_raw.decode("utf-8", errors="ignore")
                except Exception:  # noqa: BLE001
                    extra_raw = ""
            if isinstance(extra_raw, str) and extra_raw.strip():
                try:
                    loaded_extra = json.loads(extra_raw)
                    if isinstance(loaded_extra, dict):
                        parsed_extra = dict(loaded_extra)
                except Exception:  # noqa: BLE001
                    parsed_extra = {}
            elif isinstance(extra_raw, dict):
                parsed_extra = dict(extra_raw)

        twitter_user_agent = str(credential.get("twitter_user_agent") or "").strip()
        twitter_curl_impersonate = _normalize_impersonate(credential.get("twitter_curl_impersonate") or "")
        if twitter_user_agent:
            parsed_extra["twitter_user_agent"] = twitter_user_agent
        else:
            parsed_extra.pop("twitter_user_agent", None)
        if twitter_curl_impersonate:
            parsed_extra["twitter_curl_impersonate"] = twitter_curl_impersonate
        else:
            parsed_extra.pop("twitter_curl_impersonate", None)

        cursor.execute(
            "UPDATE wallets SET extra_data = ? WHERE id = ?",
            (json.dumps(parsed_extra, ensure_ascii=False), resolved_wallet_id),
        )

        connection.commit()
    finally:
        connection.close()
    return updated_rows > 0


async def _persist_twitter_credential_to_db(
    *,
    settings: Settings,
    wallet: dict[str, Any],
    credential: dict[str, Any],
) -> bool:
    db_path = _resolve_sqlite_db_path(settings.db_url)
    if db_path is None:
        return False
    if not db_path.is_absolute():
        db_path = Path.cwd() / db_path
    return await asyncio.to_thread(
        _update_wallet_twitter_in_sqlite,
        db_path=db_path,
        wallet=wallet,
        credential=credential,
    )


def _update_wallet_task_status_in_sqlite(
    *,
    db_path: Path,
    wallet: dict[str, Any],
    module_name: str,
    status: str,
    last_error: str = "",
) -> bool:
    if not db_path.exists():
        return False

    normalized_module = str(module_name or "").strip()
    normalized_status = str(status or "").strip().lower()
    if not normalized_module or normalized_status not in {"running", "completed", "failed", "skipped", "pending"}:
        return False

    wallet_row_id = wallet.get("__db_wallet_id")
    wallet_name = str(wallet.get("name") or "").strip()
    wallet_evm_address = str(wallet.get("evm_address") or "").strip().lower()
    if wallet_row_id is None and not wallet_name and not wallet_evm_address:
        return False

    connection = sqlite3.connect(str(db_path))
    try:
        cursor = connection.cursor()

        resolved_wallet_id: int | None = None
        if wallet_row_id is not None:
            try:
                resolved_wallet_id = int(wallet_row_id)
            except (TypeError, ValueError):
                resolved_wallet_id = None

        if resolved_wallet_id is None and wallet_evm_address:
            cursor.execute(
                """
                SELECT id
                FROM wallets
                WHERE lower(COALESCE(evm_address, address, '')) = ?
                LIMIT 1
                """,
                (wallet_evm_address,),
            )
            row = cursor.fetchone()
            if row:
                resolved_wallet_id = int(row[0])

        if resolved_wallet_id is None and wallet_name:
            cursor.execute(
                """
                SELECT id
                FROM wallets
                WHERE name = ?
                LIMIT 1
                """,
                (wallet_name,),
            )
            row = cursor.fetchone()
            if row:
                resolved_wallet_id = int(row[0])

        if resolved_wallet_id is None:
            return False

        if normalized_status == "running":
            cursor.execute(
                """
                UPDATE wallet_tasks
                SET status = ?,
                    started_at = COALESCE(started_at, CURRENT_TIMESTAMP),
                    finished_at = NULL,
                    last_error = NULL
                WHERE wallet_id = ? AND task_name = ?
                """,
                ("running", resolved_wallet_id, normalized_module),
            )
        elif normalized_status in {"completed", "skipped"}:
            cursor.execute(
                """
                UPDATE wallet_tasks
                SET status = ?,
                    finished_at = CURRENT_TIMESTAMP,
                    last_error = NULL
                WHERE wallet_id = ? AND task_name = ?
                """,
                (normalized_status, resolved_wallet_id, normalized_module),
            )
        elif normalized_status == "pending":
            cursor.execute(
                """
                UPDATE wallet_tasks
                SET status = ?,
                    started_at = NULL,
                    finished_at = NULL
                WHERE wallet_id = ? AND task_name = ?
                """,
                ("pending", resolved_wallet_id, normalized_module),
            )
        else:
            cursor.execute(
                """
                UPDATE wallet_tasks
                SET status = ?,
                    finished_at = CURRENT_TIMESTAMP,
                    retries_done = retries_done + 1,
                    last_error = ?
                WHERE wallet_id = ? AND task_name = ?
                """,
                ("failed", str(last_error or "").strip()[:1000], resolved_wallet_id, normalized_module),
            )

        affected = int(cursor.rowcount or 0)
        if affected:
            cursor.execute(
                """
                UPDATE wallets
                SET status = ?
                WHERE id = ?
                """,
                (
                    "in_progress" if normalized_status == "running" else "pending",
                    resolved_wallet_id,
                ),
            )
            connection.commit()
        return affected > 0
    finally:
        connection.close()


async def _persist_wallet_task_status_to_db(
    *,
    settings: Settings,
    wallet: dict[str, Any],
    module_name: str,
    status: str,
    last_error: str = "",
) -> bool:
    db_path = _resolve_sqlite_db_path(settings.db_url)
    if db_path is None:
        return False
    if not db_path.is_absolute():
        db_path = Path.cwd() / db_path
    return await asyncio.to_thread(
        _update_wallet_task_status_in_sqlite,
        db_path=db_path,
        wallet=wallet,
        module_name=module_name,
        status=status,
        last_error=last_error,
    )


def _reset_sqlite_database_file(settings: Settings) -> bool:
    db_path = _resolve_sqlite_db_path(settings.db_url)
    if db_path is None:
        return False
    if not db_path.is_absolute():
        db_path = Path.cwd() / db_path
    if not db_path.exists():
        return False
    db_path.unlink()
    return True


async def _reset_database_progress(settings: Settings) -> int:
    from db_manager import DatabaseManager
    from models import Wallet
    from pydantic_manager import DBManagerConfig
    from sqlalchemy import select

    db = DatabaseManager(DBManagerConfig.from_project_settings(settings))
    await db.init_models()
    reset_wallets = 0
    try:
        async with db.session_factory() as session:
            wallet_ids = list((await session.scalars(select(Wallet.id).order_by(Wallet.id.asc()))).all())
        for wallet_id in wallet_ids:
            await db.reset_wallet_tasks(int(wallet_id), reset_retries=True)
            reset_wallets += 1
    finally:
        await db.dispose()
    return reset_wallets


async def _load_wallets_from_database(
    settings: Settings,
    *,
    resume_unfinished_only: bool,
) -> list[dict[str, Any]]:
    from db_manager import DatabaseManager
    from generate_database import wallet_row_to_runtime_payload
    from models import TaskStatus, Wallet, WalletTask
    from pydantic_manager import DBManagerConfig
    from sqlalchemy import select

    db_config = DBManagerConfig.from_project_settings(settings)
    db = DatabaseManager(db_config)
    await db.init_models()
    try:
        async with db.session_factory() as session:
            wallet_rows = list((await session.scalars(select(Wallet).order_by(Wallet.id.asc()))).all())
            result: list[dict[str, Any]] = []
            for wallet_row in wallet_rows:
                task_rows = list(
                    (
                        await session.scalars(
                            select(WalletTask)
                            .where(WalletTask.wallet_id == wallet_row.id)
                            .order_by(WalletTask.execution_order.asc(), WalletTask.id.asc())
                        )
                    ).all()
                )
                if not task_rows:
                    continue

                module_order_override: list[str] = []
                if resume_unfinished_only:
                    pending_tasks = [
                        task
                        for task in task_rows
                        if (
                            task.status in {TaskStatus.PENDING, TaskStatus.RUNNING, TaskStatus.FAILED}
                        )
                    ]
                    if not pending_tasks:
                        continue
                    first_pending_order = min(int(task.execution_order) for task in pending_tasks)
                    module_order_override = [
                        str(task.module_name)
                        for task in task_rows
                        if int(task.execution_order) >= first_pending_order
                    ]
                    if settings.enable_login and "login" not in module_order_override:
                        module_order_override.insert(0, "login")

                payload = wallet_row_to_runtime_payload(wallet_row, db_config.encryption_secret)
                payload["__db_wallet_id"] = int(wallet_row.id)
                payload["__track_db_tasks"] = True
                if module_order_override:
                    payload["__module_order_override"] = module_order_override
                result.append(payload)
            return result
    finally:
        await db.dispose()


def load_wallet_payload_from_data_dir(data_dir: Path, settings: Settings) -> list[dict[str, Any]]:
    _ensure_data_templates(data_dir)
    wallets_file = data_dir / "wallets.txt"
    wallets_lines = _read_data_lines(wallets_file)
    if not wallets_lines:
        raise DataInputError(
            f"Р В¤Р В°Р в„–Р В» {wallets_file} Р С—РЎС“РЎРѓРЎвЂљ. Р вЂќР С•Р В±Р В°Р Р†РЎРЉРЎвЂљР Вµ private key Р Р† РЎРЊРЎвЂљР С•РЎвЂљ РЎвЂћР В°Р в„–Р В» Р С‘ Р В·Р В°Р С—РЎС“РЎРѓРЎвЂљР С‘РЎвЂљР Вµ РЎРѓР Р…Р С•Р Р†Р В°."
        )

    proxies_lines = _read_data_lines(data_dir / "proxies.txt")
    twitter_lines = _read_data_lines(data_dir / "twitter.txt")

    wallets_payload: list[dict[str, Any]] = []
    for index, wallet_line in enumerate(wallets_lines):
        try:
            wallet_payload = _parse_wallet_line(wallet_line)
        except Exception as exc:  # noqa: BLE001
            raise DataInputError(f"Р С›РЎв‚¬Р С‘Р В±Р С”Р В° Р Р† wallets.txt, РЎРѓРЎвЂљРЎР‚Р С•Р С”Р В° {index + 1}: {exc}") from exc
        if "private_key" not in wallet_payload:
            raise DataInputError(f"wallets.txt line {index + 1} does not contain private_key.")
        if not wallet_payload.get("evm_address"):
            derived_address = _derive_evm_address(str(wallet_payload["private_key"]))
            if derived_address:
                wallet_payload["evm_address"] = derived_address

        if index < len(proxies_lines):
            proxy_line = proxies_lines[index].strip()
            if proxy_line and proxy_line not in {"-", "none", "null"}:
                wallet_payload["proxy"] = proxy_line

        if index < len(twitter_lines):
            try:
                twitter_payload = _parse_twitter_line(twitter_lines[index])
            except Exception as exc:  # noqa: BLE001
                raise DataInputError(f"Р С›РЎв‚¬Р С‘Р В±Р С”Р В° Р Р† twitter.txt, РЎРѓРЎвЂљРЎР‚Р С•Р С”Р В° {index + 1}: {exc}") from exc
            for field_name, field_value in twitter_payload.items():
                if field_value:
                    wallet_payload[field_name] = field_value

        wallet_secret = _load_wallet_secret_from_data_dir(
            data_dir=data_dir,
            wallet_payload=wallet_payload,
        )
        if isinstance(wallet_secret, dict):
            secret_register = wallet_secret.get("wallet_register")
            if not isinstance(secret_register, dict):
                secret_register = {}
            if not wallet_payload.get("canopy_address"):
                canopy_from_secret = str(
                    secret_register.get("canopy_address")
                    or wallet_secret.get("canopy_address")
                    or ""
                ).strip().lower()
                if canopy_from_secret:
                    wallet_payload["canopy_address"] = canopy_from_secret
            if not wallet_payload.get("wallet_password"):
                password_from_secret = str(
                    secret_register.get("wallet_password")
                    or wallet_secret.get("wallet_password")
                    or ""
                ).strip()
                if password_from_secret:
                    wallet_payload["wallet_password"] = password_from_secret
            if not wallet_payload.get("wallet_nickname"):
                nickname_from_secret = str(
                    wallet_secret.get("wallet_nickname")
                    or secret_register.get("wallet_nickname")
                    or ""
                ).strip()
                if nickname_from_secret:
                    wallet_payload["wallet_nickname"] = nickname_from_secret
            if not wallet_payload.get("launchpad_wallet_nickname"):
                preferred_nickname_from_secret = str(
                    wallet_secret.get("launchpad_wallet_nickname")
                    or ""
                ).strip()
                if preferred_nickname_from_secret:
                    wallet_payload["launchpad_wallet_nickname"] = preferred_nickname_from_secret
            if not wallet_payload.get("launchpad_canopy_address"):
                preferred_canopy_from_secret = str(
                    wallet_secret.get("launchpad_canopy_address")
                    or ""
                ).strip().lower()
                if preferred_canopy_from_secret:
                    wallet_payload["launchpad_canopy_address"] = preferred_canopy_from_secret
            if not wallet_payload.get("launchpad_wallet_password"):
                preferred_wallet_password_from_secret = str(
                    wallet_secret.get("launchpad_wallet_password")
                    or ""
                ).strip()
                if preferred_wallet_password_from_secret:
                    wallet_payload["launchpad_wallet_password"] = preferred_wallet_password_from_secret

        wallets_payload.append(wallet_payload)

    return wallets_payload


def wallet_label(wallet: dict[str, Any]) -> str:
    if wallet.get("name"):
        return str(wallet["name"])
    if wallet.get("evm_address"):
        return str(wallet["evm_address"])
    if wallet.get("canopy_address"):
        return str(wallet["canopy_address"])
    return "wallet"


def _resolve_wallet_user_agent(wallet: dict[str, Any], settings: Settings) -> str:
    wallet_user_agent = str(
        wallet.get("user_agent")
        or wallet.get("ua")
        or wallet.get("twitter_user_agent")
        or ""
    ).strip()
    if wallet_user_agent:
        return wallet_user_agent
    return str(getattr(settings, "user_agent", "") or "").strip()


def _diversify_user_agent_string(ua: str, salt: int) -> str:
    """Derive a distinct but realistic UA string (same browser family) for anti-collision checks."""
    if not ua or salt < 0:
        return ua

    def _bump_four_part(browser: str, m: re.Match[str]) -> str:
        a, b, c, d = (int(m.group(i)) for i in range(2, 6))
        new_d = (d + salt * 17 + 1) % 400 + 1
        return ua[: m.start()] + f"{browser}/{a}.{b}.{c}.{new_d}" + ua[m.end() :]

    m = re.search(r"(Chrome)/(\d+)\.(\d+)\.(\d+)\.(\d+)", ua)
    if m:
        return _bump_four_part("Chrome", m)
    m = re.search(r"(CriOS)/(\d+)\.(\d+)\.(\d+)\.(\d+)", ua)
    if m:
        return _bump_four_part("CriOS", m)
    m = re.search(r"(Edg)/(\d+)\.(\d+)\.(\d+)\.(\d+)", ua)
    if m:
        return _bump_four_part("Edg", m)

    m = re.search(r"(Firefox)/(\d+)\.(\d+)", ua)
    if m:
        a, b = int(m.group(2)), int(m.group(3))
        new_b = (b + salt) % 50 + 1
        return ua[: m.start()] + f"Firefox/{a}.{new_b}" + ua[m.end() :]

    m = re.search(r"AppleWebKit/(\d+)\.(\d+)", ua)
    if m:
        major, minor = int(m.group(1)), int(m.group(2))
        new_minor = (minor + salt * 3) % 150 + 1
        return ua[: m.start()] + f"AppleWebKit/{major}.{new_minor}" + ua[m.end() :]

    return f"{ua} /*{salt}*/"


def _ensure_distinct_twitter_user_agents(wallets: list[dict[str, Any]], settings: Settings) -> None:
    """Twitter validation requires unique UA per wallet; shared config.USER_AGENT is auto-split."""
    if not settings.enable_twitter:
        return
    seen_uas: dict[str, str] = {}
    diversified = 0
    for idx, wallet in enumerate(wallets):
        ua = _resolve_wallet_user_agent(wallet, settings)
        if not ua:
            continue
        if ua not in seen_uas:
            seen_uas[ua] = wallet_label(wallet)
            continue
        attempt = idx
        while True:
            candidate = _diversify_user_agent_string(ua, attempt)
            if candidate not in seen_uas and candidate != ua:
                break
            attempt += 1
            if attempt > idx + 5000:
                raise DataInputError(
                    "Could not derive distinct user_agent strings; set twitter_user_agent per wallet in data."
                )
        wallet["twitter_user_agent"] = candidate
        seen_uas[candidate] = wallet_label(wallet)
        diversified += 1
    if diversified:
        log_event(
            "twitter",
            "user_agent",
            "info",
            f"assigned distinct twitter_user_agent for {diversified} wallet(s) that shared the same UA",
        )


def _normalize_impersonate(value: Any) -> str:
    return str(value or "").strip().lower()


def _infer_curl_impersonate_from_user_agent(user_agent: str, fallback: str) -> str:
    ua = str(user_agent or "")
    fallback_normalized = _normalize_impersonate(fallback) or "chrome124"
    if "android" in ua.lower():
        chrome_match = re.search(r"Chrome/(\d+)", ua)
        if chrome_match:
            major = int(chrome_match.group(1))
            return "chrome131_android" if major >= 131 else "chrome99_android"
        return fallback_normalized

    if "Edg/" in ua:
        edge_match = re.search(r"Edg/(\d+)", ua)
        if edge_match:
            major = int(edge_match.group(1))
            return "edge101" if major >= 101 else "edge99"
        return "edge101"

    if "Firefox/" in ua:
        return "firefox133"

    if (
        "Safari/" in ua
        and "Chrome/" not in ua
        and "Chromium/" not in ua
        and "Edg/" not in ua
    ):
        lower_ua = ua.lower()
        if "iphone" in lower_ua or "ipad" in lower_ua or "ios" in lower_ua:
            return "safari18_0_ios"
        return "safari18_0"

    chrome_match = re.search(r"Chrome/(\d+)", ua)
    if chrome_match:
        major = int(chrome_match.group(1))
        available_versions = [99, 100, 101, 104, 107, 110, 116, 119, 120, 123, 124, 131]
        closest = available_versions[0]
        for candidate in available_versions:
            if candidate <= major:
                closest = candidate
        return f"chrome{closest}"
    return fallback_normalized


def _resolve_wallet_impersonate(wallet: dict[str, Any], settings: Settings) -> str:
    configured = _normalize_impersonate(
        wallet.get("curl_impersonate")
        or wallet.get("impersonate")
        or wallet.get("twitter_curl_impersonate")
        or ""
    )
    if configured:
        return configured
    wallet_user_agent = _resolve_wallet_user_agent(wallet, settings)
    inferred = _infer_curl_impersonate_from_user_agent(wallet_user_agent, settings.curl_impersonate)
    if inferred:
        return inferred
    return _normalize_impersonate(settings.curl_impersonate) or "chrome124"


def _validate_impersonate_user_agent_compatibility(user_agent: str, impersonate: str) -> str:
    normalized_ua = str(user_agent or "").strip()
    normalized_impersonate = _normalize_impersonate(impersonate)
    if not normalized_ua or not normalized_impersonate:
        return ""

    lower_ua = normalized_ua.lower()
    has_chrome = "chrome/" in lower_ua or "crios/" in lower_ua
    has_edge = "edg/" in lower_ua
    has_firefox = "firefox/" in lower_ua
    has_safari = (
        "safari/" in lower_ua
        and "chrome/" not in lower_ua
        and "crios/" not in lower_ua
        and "chromium/" not in lower_ua
        and "edg/" not in lower_ua
    )
    is_android = "android" in lower_ua
    is_ios = "iphone" in lower_ua or "ipad" in lower_ua or "ios" in lower_ua

    if normalized_impersonate.startswith("edge"):
        if not has_edge:
            return "edge* impersonate requires Edge user_agent containing Edg/."
        return ""

    if normalized_impersonate.startswith("chrome"):
        if not has_chrome:
            return "chrome* impersonate requires Chrome user_agent containing Chrome/ or CriOS/."
        expects_android = normalized_impersonate.endswith("_android")
        if expects_android and not is_android:
            return "chrome*_android impersonate requires Android user_agent."
        if not expects_android and is_android:
            return "desktop chrome* impersonate is incompatible with Android user_agent; use chrome*_android."
        return ""

    if normalized_impersonate.startswith("firefox"):
        if not has_firefox:
            return "firefox* impersonate requires Firefox user_agent containing Firefox/."
        return ""

    if normalized_impersonate.startswith("safari"):
        if not has_safari:
            return "safari* impersonate requires Safari user_agent (without Chrome/Edg)."
        expects_ios = normalized_impersonate.endswith("_ios")
        if expects_ios and not is_ios:
            return "safari*_ios impersonate requires iOS user_agent."
        if not expects_ios and is_ios:
            return "desktop safari* impersonate is incompatible with iOS user_agent; use safari*_ios."
        return ""

    return ""


def _validate_twitter_credentials_inputs(wallets: list[dict[str, Any]], settings: Settings) -> None:
    if not settings.enable_twitter:
        return

    # Disable global Twitter fallback credentials to avoid identical runtime profiles.
    global_fallback_values = {
        "TWITTER_AUTH_TOKEN": str(getattr(settings, "twitter_auth_token", "") or "").strip(),
        "TWITTER_CT0": str(getattr(settings, "twitter_ct0", "") or "").strip(),
        "TWITTER_HAR_FILE": str(getattr(settings, "twitter_har_file", "") or "").strip(),
        "TWITTER_PROXY_URL": str(getattr(settings, "twitter_proxy_url", "") or "").strip(),
    }
    configured_global_fallbacks = [
        key
        for key, value in global_fallback_values.items()
        if value
    ]
    if configured_global_fallbacks:
        raise DataInputError(
            "Global TWITTER_* fallback values are disabled for twitter module. "
            "Set twitter credentials per wallet (wallets.txt/wallets.json or data/twitter.txt). "
            f"Configured globals: {','.join(configured_global_fallbacks)}"
        )

    seen_auth_tokens: dict[str, str] = {}
    duplicates: list[str] = []
    seen_wallet_proxies: dict[str, str] = {}
    duplicate_proxies: list[str] = []
    seen_user_agents: dict[str, str] = {}
    duplicate_user_agents: list[str] = []
    missing_proxy_labels: list[str] = []
    missing_user_agent_labels: list[str] = []
    invalid_impersonates: list[str] = []
    incompatible_impersonate_pairs: list[str] = []
    for wallet in wallets:
        label = wallet_label(wallet)
        resolved_proxy = str(
            wallet.get("twitter_proxy")
            or wallet.get("proxy")
            or settings.proxy_url
            or ""
        ).strip()
        if not resolved_proxy:
            missing_proxy_labels.append(label)
        else:
            existing_proxy_label = seen_wallet_proxies.get(resolved_proxy)
            if existing_proxy_label is None:
                seen_wallet_proxies[resolved_proxy] = label
            else:
                duplicate_proxies.append(f"{existing_proxy_label}<->{label}")

        resolved_user_agent = _resolve_wallet_user_agent(wallet, settings)
        if not resolved_user_agent:
            missing_user_agent_labels.append(label)
        else:
            existing_ua_label = seen_user_agents.get(resolved_user_agent)
            if existing_ua_label is None:
                seen_user_agents[resolved_user_agent] = label
            else:
                duplicate_user_agents.append(f"{existing_ua_label}<->{label}")

        resolved_impersonate = _resolve_wallet_impersonate(wallet, settings)
        if resolved_impersonate not in SUPPORTED_CURL_IMPERSONATES:
            invalid_impersonates.append(f"{label}:{resolved_impersonate}")
        else:
            compatibility_error = _validate_impersonate_user_agent_compatibility(
                resolved_user_agent,
                resolved_impersonate,
            )
            if compatibility_error:
                incompatible_impersonate_pairs.append(
                    f"{label}:{resolved_impersonate} ({compatibility_error})"
                )

        auth_token = str(wallet.get("twitter_auth_token") or "").strip()
        if not auth_token:
            continue
        existing_label = seen_auth_tokens.get(auth_token)
        if existing_label is None:
            seen_auth_tokens[auth_token] = label
        else:
            duplicates.append(f"{existing_label}<->{label}")

    if duplicates:
        raise DataInputError(
            "Duplicate twitter_auth_token detected across wallets. "
            "Use unique twitter accounts per wallet. "
            f"Duplicates: {','.join(duplicates[:10])}"
        )
    if missing_proxy_labels:
        raise DataInputError(
            "twitter_proxy/proxy is required per twitter wallet. "
            f"Missing proxy wallets: {','.join(missing_proxy_labels[:10])}"
        )
    if duplicate_proxies:
        raise DataInputError(
            "Duplicate proxy detected across twitter wallets. "
            "Use unique proxy per wallet. "
            f"Duplicates: {','.join(duplicate_proxies[:10])}"
        )
    if missing_user_agent_labels:
        raise DataInputError(
            "user_agent is required per twitter wallet. "
            f"Missing user_agent wallets: {','.join(missing_user_agent_labels[:10])}"
        )
    if duplicate_user_agents:
        raise DataInputError(
            "Duplicate user_agent detected across twitter wallets. "
            "Use unique user_agent per wallet. "
            f"Duplicates: {','.join(duplicate_user_agents[:10])}"
        )
    if invalid_impersonates:
        raise DataInputError(
            "Invalid curl_impersonate values detected for twitter wallets. "
            "Use supported curl-cffi browser profiles, for example: chrome124, chrome131, edge101, firefox133. "
            f"Invalid: {','.join(invalid_impersonates[:10])}"
        )
    if incompatible_impersonate_pairs:
        raise DataInputError(
            "Incompatible user_agent/curl_impersonate pairs detected for twitter wallets. "
            f"Invalid pairs: {','.join(incompatible_impersonate_pairs[:10])}"
        )


def _validate_twitter_reserve_inputs(
    reserve_accounts: list[dict[str, Any]],
    wallets: list[dict[str, Any]],
    settings: Settings,
) -> None:
    if not settings.enable_twitter or not reserve_accounts:
        return

    wallet_proxy_owners: dict[str, str] = {}
    wallet_user_agent_owners: dict[str, str] = {}
    wallet_auth_token_owners: dict[str, str] = {}
    for wallet in wallets:
        label = wallet_label(wallet)
        wallet_auth_token = str(wallet.get("twitter_auth_token") or "").strip()
        if wallet_auth_token and wallet_auth_token not in wallet_auth_token_owners:
            wallet_auth_token_owners[wallet_auth_token] = label

        resolved_proxy = str(
            wallet.get("twitter_proxy")
            or wallet.get("proxy")
            or settings.proxy_url
            or ""
        ).strip()
        if resolved_proxy and resolved_proxy not in wallet_proxy_owners:
            wallet_proxy_owners[resolved_proxy] = label

        resolved_user_agent = _resolve_wallet_user_agent(wallet, settings)
        if resolved_user_agent and resolved_user_agent not in wallet_user_agent_owners:
            wallet_user_agent_owners[resolved_user_agent] = label

    seen_auth_tokens: dict[str, str] = {}
    duplicate_auth_tokens: list[str] = []
    seen_reserve_proxies: dict[str, str] = {}
    duplicate_reserve_proxies: list[str] = []
    missing_reserve_proxies: list[str] = []
    seen_reserve_user_agents: dict[str, str] = {}
    duplicate_reserve_user_agents: list[str] = []
    missing_reserve_user_agents: list[str] = []
    reserve_wallet_proxy_collisions: list[str] = []
    reserve_wallet_user_agent_collisions: list[str] = []
    reserve_wallet_auth_token_collisions: list[str] = []
    invalid_reserve_impersonates: list[str] = []
    incompatible_reserve_impersonate_pairs: list[str] = []

    for index, credential in enumerate(reserve_accounts, start=1):
        reserve_label = f"twitter_reserve.txt:{index}"
        auth_token = str(credential.get("twitter_auth_token") or "").strip()
        if auth_token:
            existing_auth_owner = seen_auth_tokens.get(auth_token)
            if existing_auth_owner is None:
                seen_auth_tokens[auth_token] = reserve_label
            else:
                duplicate_auth_tokens.append(f"{existing_auth_owner}<->{reserve_label}")

            wallet_auth_owner = wallet_auth_token_owners.get(auth_token)
            if wallet_auth_owner is not None:
                reserve_wallet_auth_token_collisions.append(f"{reserve_label}<->{wallet_auth_owner}")

        reserve_proxy = str(credential.get("twitter_proxy") or "").strip()
        if not reserve_proxy:
            missing_reserve_proxies.append(reserve_label)
        else:
            existing_proxy_owner = seen_reserve_proxies.get(reserve_proxy)
            if existing_proxy_owner is None:
                seen_reserve_proxies[reserve_proxy] = reserve_label
            else:
                duplicate_reserve_proxies.append(f"{existing_proxy_owner}<->{reserve_label}")

            wallet_proxy_owner = wallet_proxy_owners.get(reserve_proxy)
            if wallet_proxy_owner is not None:
                reserve_wallet_proxy_collisions.append(f"{reserve_label}<->{wallet_proxy_owner}")

        reserve_user_agent = str(credential.get("twitter_user_agent") or "").strip()
        if not reserve_user_agent:
            missing_reserve_user_agents.append(reserve_label)
        else:
            existing_ua_owner = seen_reserve_user_agents.get(reserve_user_agent)
            if existing_ua_owner is None:
                seen_reserve_user_agents[reserve_user_agent] = reserve_label
            else:
                duplicate_reserve_user_agents.append(f"{existing_ua_owner}<->{reserve_label}")

            wallet_ua_owner = wallet_user_agent_owners.get(reserve_user_agent)
            if wallet_ua_owner is not None:
                reserve_wallet_user_agent_collisions.append(f"{reserve_label}<->{wallet_ua_owner}")

        reserve_impersonate = _normalize_impersonate(credential.get("twitter_curl_impersonate") or "")
        if reserve_impersonate and reserve_impersonate not in SUPPORTED_CURL_IMPERSONATES:
            invalid_reserve_impersonates.append(f"{reserve_label}:{reserve_impersonate}")
        elif reserve_impersonate and reserve_user_agent:
            compatibility_error = _validate_impersonate_user_agent_compatibility(
                reserve_user_agent,
                reserve_impersonate,
            )
            if compatibility_error:
                incompatible_reserve_impersonate_pairs.append(
                    f"{reserve_label}:{reserve_impersonate} ({compatibility_error})"
                )

    if duplicate_auth_tokens:
        raise DataInputError(
            "Duplicate twitter_auth_token detected in twitter_reserve.txt. "
            "Use unique reserve twitter accounts. "
            f"Duplicates: {','.join(duplicate_auth_tokens[:10])}"
        )
    if reserve_wallet_auth_token_collisions:
        raise DataInputError(
            "twitter_reserve.txt twitter_auth_token entries overlap with primary wallet twitter accounts. "
            "Use dedicated reserve twitter accounts that are not used in wallets. "
            f"Collisions: {','.join(reserve_wallet_auth_token_collisions[:10])}"
        )
    if missing_reserve_proxies:
        raise DataInputError(
            "twitter_proxy is required for each reserve twitter account in twitter_reserve.txt. "
            f"Missing proxy entries: {','.join(missing_reserve_proxies[:10])}"
        )
    if duplicate_reserve_proxies:
        raise DataInputError(
            "Duplicate twitter_proxy detected in twitter_reserve.txt. "
            "Use unique proxy per reserve twitter account. "
            f"Duplicates: {','.join(duplicate_reserve_proxies[:10])}"
        )
    if missing_reserve_user_agents:
        raise DataInputError(
            "twitter_user_agent is required for each reserve twitter account in twitter_reserve.txt. "
            f"Missing user_agent entries: {','.join(missing_reserve_user_agents[:10])}"
        )
    if duplicate_reserve_user_agents:
        raise DataInputError(
            "Duplicate twitter_user_agent detected in twitter_reserve.txt. "
            "Use unique user_agent per reserve twitter account. "
            f"Duplicates: {','.join(duplicate_reserve_user_agents[:10])}"
        )
    if reserve_wallet_proxy_collisions:
        raise DataInputError(
            "twitter_reserve.txt proxies overlap with primary wallet proxies. "
            "Use separate proxy pools for wallet and reserve twitter accounts. "
            f"Collisions: {','.join(reserve_wallet_proxy_collisions[:10])}"
        )
    if reserve_wallet_user_agent_collisions:
        raise DataInputError(
            "twitter_reserve.txt user_agents overlap with primary wallet user_agents. "
            "Use separate user_agent pools for wallet and reserve twitter accounts. "
            f"Collisions: {','.join(reserve_wallet_user_agent_collisions[:10])}"
        )
    if invalid_reserve_impersonates:
        raise DataInputError(
            "Invalid twitter_curl_impersonate values detected in twitter_reserve.txt. "
            "Use supported curl-cffi browser profiles, for example: chrome124, chrome131, edge101, firefox133. "
            f"Invalid: {','.join(invalid_reserve_impersonates[:10])}"
        )
    if incompatible_reserve_impersonate_pairs:
        raise DataInputError(
            "Incompatible twitter_user_agent/twitter_curl_impersonate pairs detected in twitter_reserve.txt. "
            f"Invalid pairs: {','.join(incompatible_reserve_impersonate_pairs[:10])}"
        )


def _normalize_referral_code(value: Any) -> str:
    normalized = str(value or "").strip()
    if not normalized:
        return ""
    if normalized.lower() in {"undefined", "none", "null", "-"}:
        return ""
    return normalized


async def _bootstrap_random_referral_codes(
    *,
    wallets: list[dict[str, Any]],
    settings: Settings,
) -> None:
    if not settings.enable_login:
        return
    if len(wallets) < 2:
        return

    eligible_seed_indices = [
        index
        for index, wallet in enumerate(wallets)
        if str(wallet.get("private_key") or "").strip()
    ]
    if len(eligible_seed_indices) < 2:
        return

    missing_ref_indices = [
        index
        for index, wallet in enumerate(wallets)
        if not _normalize_referral_code(wallet.get("referral_code"))
    ]
    if not missing_ref_indices:
        return

    referral_rule_id = str(settings.default_claim_rule_id or "").strip()
    if not referral_rule_id:
        log_event("referral", "bootstrap", "warning", "default_claim_rule_id is empty, skip auto referral bootstrap")
        return

    seed_count = min(AUTO_REFERRAL_SEED_ACCOUNTS, len(eligible_seed_indices))
    seed_indices = random.sample(eligible_seed_indices, k=seed_count)
    collected_codes: list[str] = []
    seen_codes: set[str] = set()
    rewards_base_url = settings.rewards_base_url.rstrip("/")

    for seed_index in seed_indices:
        seed_wallet = wallets[seed_index]
        seed_name = wallet_label(seed_wallet)
        private_key = str(seed_wallet.get("private_key") or "").strip()
        if not private_key:
            continue

        referral_code_for_login = _normalize_referral_code(seed_wallet.get("referral_code"))
        if not referral_code_for_login:
            referral_code_for_login = _normalize_referral_code(settings.default_referral_code)
        login_referral_payload = referral_code_for_login or "undefined"
        login_referer = f"{rewards_base_url}/"
        if referral_code_for_login:
            login_referer = f"{rewards_base_url}/?ref={referral_code_for_login}"

        wallet_proxy = str(seed_wallet.get("proxy", "")).strip() or settings.proxy_url or None
        wallet_user_agent = _resolve_wallet_user_agent(seed_wallet, settings)
        wallet_impersonate = _resolve_wallet_impersonate(seed_wallet, settings)
        http = HttpClient(
            user_agent=wallet_user_agent,
            proxy_url=wallet_proxy,
            impersonate=wallet_impersonate,
            verify_tls=settings.curl_verify_tls,
            proxy_direct_fallback_on_connect_error=settings.proxy_direct_fallback_on_connect_error,
        )
        await http.__aenter__()
        try:
            login_result = await run_login(
                http=http,
                private_key=private_key,
                referral_code=login_referral_payload,
                user_agent_referer=login_referer,
                rewards_base_url=rewards_base_url,
            )
            user_id = str(login_result.get("user_id") or "").strip()
            if not user_id:
                log_event(seed_name, "referral_bootstrap", "warning", "user_id is missing after login")
                continue
            seed_referral_code = _normalize_referral_code(
                await fetch_referral_code(
                    http=http,
                    user_id=user_id,
                    rule_id=referral_rule_id,
                    referer_url=login_referer,
                    rewards_base_url=rewards_base_url,
                )
            )
            if not seed_referral_code:
                log_event(seed_name, "referral_bootstrap", "warning", "empty referral code in rewards response")
                continue
            if seed_referral_code in seen_codes:
                continue
            seen_codes.add(seed_referral_code)
            collected_codes.append(seed_referral_code)
            log_event(seed_name, "referral_bootstrap", "success", f"referral_code={seed_referral_code}")
        except Exception as exc:  # noqa: BLE001
            log_event(seed_name, "referral_bootstrap", "warning", str(exc))
        finally:
            await http.__aexit__(None, None, None)

    if not collected_codes:
        log_event("referral", "bootstrap", "warning", "failed to collect referral codes from seed accounts")
        return

    assigned_count = 0
    seed_index_set = set(seed_indices)
    for wallet_index, wallet in enumerate(wallets):
        if wallet_index in seed_index_set:
            continue
        if _normalize_referral_code(wallet.get("referral_code")):
            continue
        assigned_code = random.choice(collected_codes)
        wallet["referral_code"] = assigned_code
        assigned_count += 1

    log_event(
        "referral",
        "bootstrap",
        "info",
        (
            f"seed_wallets={len(seed_indices)} "
            f"collected_codes={len(collected_codes)} "
            f"assigned_wallets={assigned_count}"
        ),
    )


async def execute_module(
    *,
    wallet_name: str,
    module_name: str,
    settings: Settings,
    notifier: TelegramNotifier,
    coro_factory,
):
    def on_error(attempt: int, exc: Exception) -> None:
        log_event(wallet_name, module_name, "error", f"attempt={attempt} error={exc}")

    result = await run_with_retry(
        retries=settings.module_retries_on_error,
        delay_sec=settings.module_retry_delay_sec,
        on_error=on_error,
        func=coro_factory,
    )
    if isinstance(result, dict) and result.get("skipped"):
        log_event(wallet_name, module_name, "skip", str(result.get("message", "skipped")))
        return result
    log_event(wallet_name, module_name, "success")
    await notifier.module_success(wallet_name, module_name)
    return result


async def process_wallet(
    *,
    wallet: dict[str, Any],
    settings: Settings,
    notifier: TelegramNotifier,
    twitter_reserve_pool: TwitterReservePool | None = None,
) -> None:
    name = wallet_label(wallet)
    context: dict[str, Any] = {}
    module_order_override_raw = wallet.get("__module_order_override")
    module_order_override: list[str] = []
    if isinstance(module_order_override_raw, list):
        module_order_override = [
            str(item).strip()
            for item in module_order_override_raw
            if str(item).strip()
        ]
    track_db_tasks = bool(wallet.get("__track_db_tasks"))
    data_dir = settings.data_dir.resolve()
    twitter_success_file = data_dir / "success.txt"
    twitter_failed_file = data_dir / "failed.txt"
    log_event(name, "wallet", "start")
    await notifier.wallet_start(name)

    wallet_proxy = str(wallet.get("proxy", "")).strip() or settings.proxy_url or None
    wallet_user_agent = _resolve_wallet_user_agent(wallet, settings)
    wallet_impersonate = _resolve_wallet_impersonate(wallet, settings)
    http = HttpClient(
        user_agent=wallet_user_agent,
        proxy_url=wallet_proxy,
        impersonate=wallet_impersonate,
        verify_tls=settings.curl_verify_tls,
        proxy_direct_fallback_on_connect_error=settings.proxy_direct_fallback_on_connect_error,
    )
    await http.__aenter__()
    module_order = [
        "login",
        "wallet_register",
        "faucet",
        "launchpad",
        "claim",
        "nft_claim",
        "daily_checkin",
        "tx",
        "verify",
    ]
    if settings.enable_twitter:
        module_order.insert(1, "twitter")
    if module_order_override:
        available_modules = set(module_order)
        module_order = [
            module_name
            for module_name in module_order_override
            if module_name in available_modules
        ]
        if not module_order:
            log_event(name, "wallet", "skip", "module_order_override has no runnable modules")
            await http.__aexit__(None, None, None)
            return
    rewards_gate_modules = {"claim", "daily_checkin"}
    rewards_base_url = settings.rewards_base_url.rstrip("/")

    async def ensure_testnet_auth_token() -> str | None:
        existing_token = str(context.get("testnet_auth_token", "")).strip()
        if existing_token:
            return existing_token
        private_key = str(wallet.get("private_key") or "").strip()
        if not private_key:
            return None
        auth_result = await execute_module(
            wallet_name=name,
            module_name="testnet_auth",
            settings=settings,
            notifier=notifier,
            coro_factory=lambda: run_testnet_auth(
                http=http,
                private_key=private_key,
            ),
        )
        token = str(
            auth_result.get("token")
            or auth_result.get("access_token")
            or ""
        ).strip()
        if token:
            context["testnet_auth_token"] = token
            context["testnet_auth_user"] = auth_result.get("user")
        return token or None

    async def pick_best_existing_canopy_wallet(
        *,
        auth_token: str,
        current_canopy_address: str,
        preferred_canopy_address: str = "",
        preferred_wallet_nickname: str = "",
        wallet_password: str = "",
    ) -> tuple[str, dict[str, int], str]:
        try:
            export_data = await fetch_wallet_export(http, auth_token=auth_token)
        except Exception:  # noqa: BLE001
            return current_canopy_address, {}, ""

        address_map = export_data.get("addressMap") if isinstance(export_data, dict) else None
        if not isinstance(address_map, dict) or not address_map:
            return current_canopy_address, {}, ""

        password_matched_addresses = find_wallet_addresses_by_password(
            address_map=address_map,
            wallet_password=wallet_password,
        )
        if str(wallet_password or "").strip() and not password_matched_addresses:
            return current_canopy_address, {}, "no_wallet_matches_wallet_password"
        # Saved canopy in secrets may be stale (old key); if it does not decrypt with this password, do not keep it.
        if str(wallet_password or "").strip() and password_matched_addresses:
            cur_saved = str(current_canopy_address or "").strip().lower()
            if cur_saved and cur_saved not in password_matched_addresses:
                current_canopy_address = ""
        normalized_preferred_nickname = str(preferred_wallet_nickname or "").strip().lower()
        export_addresses: list[str] = []
        nickname_match_addresses: list[str] = []
        for raw_address, raw_entry in address_map.items():
            canopy = str(raw_address).strip().lower()
            if not canopy:
                continue
            if password_matched_addresses and canopy not in password_matched_addresses:
                continue
            export_addresses.append(canopy)
            if normalized_preferred_nickname and isinstance(raw_entry, dict):
                key_nickname = str(
                    raw_entry.get("keyNickname")
                    or raw_entry.get("key_nickname")
                    or raw_entry.get("nickname")
                    or ""
                ).strip().lower()
                if key_nickname == normalized_preferred_nickname:
                    nickname_match_addresses.append(canopy)

        if not export_addresses:
            return current_canopy_address, {}, ""

        cnpy_by_address: dict[str, int] = {canopy: 0 for canopy in export_addresses}
        for canopy in export_addresses:
            try:
                snapshot = await fetch_wallet_portfolio(
                    http,
                    wallet_address=canopy,
                    auth_token=auth_token,
                )
            except Exception:  # noqa: BLE001
                continue
            accounts = snapshot.get("accounts") or []
            chain1_balance = 0
            for account in accounts:
                if not isinstance(account, dict):
                    continue
                if str(account.get("address", "")).strip().lower() != canopy:
                    continue
                chain_id = str(account.get("chain_id", "")).strip()
                if chain_id != "1":
                    continue
                try:
                    raw_balance = int(str(account.get("raw_token_balance") or "0"))
                except (TypeError, ValueError):
                    raw_balance = 0
                if raw_balance > chain1_balance:
                    chain1_balance = raw_balance
            cnpy_by_address[canopy] = chain1_balance

        normalized_preferred_address = str(preferred_canopy_address or "").strip().lower()
        if normalized_preferred_address and normalized_preferred_address in cnpy_by_address:
            reason = "preferred_canopy_address"
            if password_matched_addresses:
                reason = f"{reason}+password_match"
            return normalized_preferred_address, cnpy_by_address, reason

        if nickname_match_addresses:
            selected_by_nickname = max(
                nickname_match_addresses,
                key=lambda address: cnpy_by_address.get(address, 0),
            )
            reason = f"preferred_wallet_nickname={normalized_preferred_nickname}"
            if password_matched_addresses:
                reason = f"{reason}+password_match"
            return selected_by_nickname, cnpy_by_address, reason

        if not cnpy_by_address:
            return current_canopy_address, {}, ""

        best_address = max(cnpy_by_address, key=lambda address: cnpy_by_address.get(address, 0))
        current_address = str(current_canopy_address or "").strip().lower()
        if not current_address:
            reason = "highest_cnpy_balance"
            if password_matched_addresses:
                reason = f"{reason}+password_match"
            return best_address, cnpy_by_address, reason

        current_balance = cnpy_by_address.get(current_address, 0)
        best_balance = cnpy_by_address.get(best_address, 0)
        if best_balance > current_balance:
            reason = "highest_cnpy_balance"
            if password_matched_addresses:
                reason = f"{reason}+password_match"
            return best_address, cnpy_by_address, reason
        reason = "current_wallet"
        if password_matched_addresses:
            reason = f"{reason}+password_match"
        return current_address, cnpy_by_address, reason

    def _dedupe_non_empty(values: list[str]) -> list[str]:
        seen: set[str] = set()
        result: list[str] = []
        for raw_value in values:
            value = str(raw_value).strip()
            if not value or value in seen:
                continue
            seen.add(value)
            result.append(value)
        return result

    def _points_to_int(value: Any) -> int | None:
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value
        if isinstance(value, float):
            if value != value:
                return None
            return int(value)
        text = str(value or "").strip()
        if not text:
            return None
        normalized = text.replace(",", "").replace("_", "")
        try:
            return int(float(normalized))
        except (TypeError, ValueError):
            return None

    async def log_rewards_points_snapshot(
        *,
        snapshot_name: str,
        module_name: str,
        compare_to_snapshot: str | None = None,
    ) -> None:
        user_id = str(context.get("user_id") or "").strip()
        if not user_id:
            log_event(name, module_name, "skip", "user_id is missing (login result not found)")
            return

        try:
            rewards_profile = await fetch_rewards_profile(
                http=http,
                user_id=user_id,
                referer_url=str(context.get("rewards_referer", f"{rewards_base_url}/")),
                rewards_base_url=rewards_base_url,
            )
        except Exception as points_exc:  # noqa: BLE001
            log_event(name, module_name, "warning", f"failed to fetch points: {points_exc}")
            return

        context[f"rewards_profile_{snapshot_name}"] = rewards_profile
        profile_points = rewards_profile.get("points") if isinstance(rewards_profile, dict) else None
        if profile_points is None:
            twitter_user = str(
                rewards_profile.get("twitter_user")
                if isinstance(rewards_profile, dict)
                else ""
            ).strip()
            twitter_connected = bool(
                (
                    rewards_profile.get("twitter_connected")
                    if isinstance(rewards_profile, dict)
                    else False
                )
                or twitter_user
            )
            account_payload = (
                rewards_profile.get("account")
                if isinstance(rewards_profile, dict)
                else {}
            )
            raw_payload = (
                rewards_profile.get("raw")
                if isinstance(rewards_profile, dict)
                else {}
            )
            account_keys = (
                ",".join(sorted(str(key) for key in account_payload.keys())[:12])
                if isinstance(account_payload, dict)
                else ""
            )
            raw_keys = (
                ",".join(sorted(str(key) for key in raw_payload.keys())[:12])
                if isinstance(raw_payload, dict)
                else ""
            )
            if not twitter_connected:
                log_event(
                    name,
                    module_name,
                    "info",
                    (
                        "points are temporarily unavailable because twitter is not connected/synced yet "
                        f"(account_keys={account_keys or 'none'}; "
                        f"raw_keys={raw_keys or 'none'})"
                    ),
                )
            else:
                log_event(
                    name,
                    module_name,
                    "warning",
                    (
                        "points are missing in rewards profile response "
                        f"(account_keys={account_keys or 'none'}; "
                        f"raw_keys={raw_keys or 'none'})"
                    ),
                )
            return

        current_points_int = _points_to_int(profile_points)
        if current_points_int is not None:
            context[f"points_{snapshot_name}"] = current_points_int
        else:
            context[f"points_{snapshot_name}"] = profile_points

        points_details = f"points={profile_points}"
        if compare_to_snapshot:
            previous_points = context.get(f"points_{compare_to_snapshot}")
            previous_points_int = _points_to_int(previous_points)
            if current_points_int is not None and previous_points_int is not None:
                delta = current_points_int - previous_points_int
                points_details = f"{points_details} delta={delta:+d} (vs {compare_to_snapshot})"
        log_event(name, module_name, "info", points_details)

    async def check_rewards_access_gate() -> tuple[bool, str]:
        user_id = str(context.get("user_id") or "").strip()
        if not user_id:
            return False, "user_id is missing (cannot verify X/quests access)"

        referer_url = str(context.get("rewards_referer", f"{rewards_base_url}/")).strip() or f"{rewards_base_url}/"
        profile_result: dict[str, Any] = {}

        async def _fetch_profile_with_logging(module_name: str) -> dict[str, Any]:
            return await execute_module(
                wallet_name=name,
                module_name=module_name,
                settings=settings,
                notifier=notifier,
                coro_factory=lambda: fetch_rewards_profile(
                    http=http,
                    user_id=user_id,
                    referer_url=referer_url,
                    rewards_base_url=rewards_base_url,
                ),
            )

        try:
            profile_result = await _fetch_profile_with_logging("rewards_profile")
        except Exception as exc:  # noqa: BLE001
            return False, f"failed to fetch rewards profile: {exc}"

        context["rewards_profile"] = profile_result
        profile_wallet_address = str(profile_result.get("wallet_address") or "").strip().lower()
        if profile_wallet_address and not context.get("wallet_address"):
            context["wallet_address"] = profile_wallet_address

        twitter_user = str(profile_result.get("twitter_user") or "").strip()
        twitter_connected = bool(profile_result.get("twitter_connected") or twitter_user)
        if settings.require_twitter_connected and settings.enable_twitter and not twitter_connected:
            twitter_result = context.get("twitter") if isinstance(context.get("twitter"), dict) else {}
            twitter_mode = str(twitter_result.get("mode") or "").strip().lower()
            twitter_ok = bool(twitter_result.get("ok")) and not bool(twitter_result.get("skipped"))
            oauth_finalize_payload = context.get("twitter_oauth_finalize")
            oauth_finalize_ok = True
            if oauth_finalize_payload is not None:
                oauth_finalize_ok = (
                    isinstance(oauth_finalize_payload, dict)
                    and bool(oauth_finalize_payload.get("ok"))
                )

            if twitter_ok and twitter_mode == "oauth2_rewards":
                for retry_idx in range(TWITTER_PROFILE_SYNC_BASE_POLLS):
                    await asyncio.sleep(TWITTER_PROFILE_SYNC_POLL_INTERVAL_SEC + retry_idx)
                    try:
                        refreshed_profile = await fetch_rewards_profile(
                            http=http,
                            user_id=user_id,
                            referer_url=referer_url,
                            rewards_base_url=rewards_base_url,
                        )
                    except Exception:  # noqa: BLE001
                        break
                    context["rewards_profile"] = refreshed_profile
                    profile_result = refreshed_profile
                    profile_wallet_address = str(refreshed_profile.get("wallet_address") or "").strip().lower()
                    if profile_wallet_address and not context.get("wallet_address"):
                        context["wallet_address"] = profile_wallet_address
                    twitter_user = str(refreshed_profile.get("twitter_user") or "").strip()
                    twitter_connected = bool(refreshed_profile.get("twitter_connected") or twitter_user)
                    if twitter_connected:
                        break

            if not twitter_connected and twitter_ok and twitter_mode == "oauth2_rewards" and oauth_finalize_ok:
                for retry_idx in range(TWITTER_PROFILE_SYNC_EXTRA_POLLS_AFTER_FINALIZE):
                    await asyncio.sleep(TWITTER_PROFILE_SYNC_POLL_INTERVAL_SEC + min(2.0, 0.5 * retry_idx))
                    try:
                        refreshed_profile = await fetch_rewards_profile(
                            http=http,
                            user_id=user_id,
                            referer_url=referer_url,
                            rewards_base_url=rewards_base_url,
                        )
                    except Exception:  # noqa: BLE001
                        break
                    context["rewards_profile"] = refreshed_profile
                    profile_result = refreshed_profile
                    profile_wallet_address = str(refreshed_profile.get("wallet_address") or "").strip().lower()
                    if profile_wallet_address and not context.get("wallet_address"):
                        context["wallet_address"] = profile_wallet_address
                    twitter_user = str(refreshed_profile.get("twitter_user") or "").strip()
                    twitter_connected = bool(refreshed_profile.get("twitter_connected") or twitter_user)
                    if twitter_connected:
                        log_event(
                            name,
                            "rewards_profile",
                            "info",
                            "twitter profile synced after oauth2 finalize",
                        )
                        break

            if not twitter_connected:
                if twitter_ok and twitter_mode == "oauth2_rewards" and oauth_finalize_ok:
                    return False, "twitter oauth callback succeeded but rewards profile is not synced yet"
                return False, "X/Twitter is not connected in rewards profile"

        if not settings.require_quests_available:
            return True, ""

        wallet_address = str(
            context.get("wallet_address")
            or wallet.get("evm_address")
            or profile_wallet_address
            or ""
        ).strip().lower()
        if not wallet_address:
            return False, "wallet_address is missing (cannot verify quests availability)"

        def _extract_rule_id_from_processing_item(item: dict[str, Any]) -> str:
            direct_keys = ("loyaltyRuleId", "ruleId", "rule_id", "loyalty_rule_id")
            for key in direct_keys:
                value = str(item.get(key) or "").strip()
                if value:
                    return value

            for container_key in ("loyaltyRule", "rule", "task", "quest", "loyalty_rule"):
                nested = item.get(container_key)
                if not isinstance(nested, dict):
                    continue
                for nested_key in ("id", "loyaltyRuleId", "ruleId", "rule_id", "loyalty_rule_id"):
                    value = str(nested.get(nested_key) or "").strip()
                    if value:
                        return value

            stack: list[Any] = [item]
            visited = 0
            wanted = {"loyaltyruleid", "ruleid", "rule_id", "loyalty_rule_id"}
            while stack and visited < 300:
                visited += 1
                current = stack.pop()
                if isinstance(current, dict):
                    for raw_key, raw_value in current.items():
                        key = str(raw_key).strip().lower()
                        if key in wanted:
                            value = str(raw_value or "").strip()
                            if value:
                                return value
                        if isinstance(raw_value, (dict, list)):
                            stack.append(raw_value)
                elif isinstance(current, list):
                    for nested_item in current:
                        if isinstance(nested_item, (dict, list)):
                            stack.append(nested_item)
            return ""

        probe_rule_ids = _dedupe_non_empty(
            [
                *list(getattr(settings, "quest_availability_rule_ids", [])),
                str(settings.default_claim_rule_id),
                str(settings.daily_checkin_rule_id),
                *list(getattr(settings, "daily_checkin_unlock_rule_ids", [])),
            ]
        )
        if not probe_rule_ids:
            return True, ""

        status_result: dict[str, Any]
        try:
            status_result = await execute_module(
                wallet_name=name,
                module_name="quests_status",
                settings=settings,
                notifier=notifier,
                coro_factory=lambda: fetch_claim_status(
                    http=http,
                    user_id=user_id,
                    wallet_address=wallet_address,
                    completion_rule_ids=probe_rule_ids,
                    include_rank=False,
                    referer_url=referer_url,
                    rewards_base_url=rewards_base_url,
                ),
            )
        except Exception as exc:  # noqa: BLE001
            return False, f"failed to fetch quests status: {exc}"

        processing_items = status_result.get("processing_items", [])
        available_rule_ids = _dedupe_non_empty(
            [
                _extract_rule_id_from_processing_item(item)
                for item in processing_items
                if isinstance(item, dict)
            ]
        )
        fallback_processing: list[Any] = []
        if not available_rule_ids and probe_rule_ids:
            try:
                fallback_status = await fetch_claim_status(
                    http=http,
                    user_id=user_id,
                    wallet_address=wallet_address,
                    completion_rule_ids=[],
                    include_rank=False,
                    referer_url=referer_url,
                    rewards_base_url=rewards_base_url,
                )
            except Exception:  # noqa: BLE001
                fallback_status = {}
            fallback_processing = fallback_status.get("processing_items", [])
            available_rule_ids = _dedupe_non_empty(
                [
                    _extract_rule_id_from_processing_item(item)
                    for item in fallback_processing
                    if isinstance(item, dict)
                ]
            )
        required_rule_ids = _dedupe_non_empty(list(getattr(settings, "quest_availability_rule_ids", [])))
        context["available_quest_rule_ids"] = available_rule_ids
        if not available_rule_ids:
            status_raw = status_result.get("raw") if isinstance(status_result, dict) else {}
            raw_keys = (
                ",".join(sorted(str(key) for key in status_raw.keys())[:12])
                if isinstance(status_raw, dict)
                else ""
            )
            log_event(
                name,
                "quests_status",
                "info",
                (
                    f"processing_items={len(processing_items)} "
                    f"fallback_items={len(fallback_processing)} "
                    f"raw_keys={raw_keys or 'none'}"
                ),
            )
            processing_items_present = bool(
                any(isinstance(item, dict) for item in processing_items)
                or any(isinstance(item, dict) for item in fallback_processing)
            )
            if processing_items_present:
                details = "processing items found but rule ids were not parsed; continue without strict quest-id gate"
                if required_rule_ids:
                    details = (
                        f"{details}; required_rule_check_skipped={','.join(required_rule_ids[:10])}"
                    )
                log_event(name, "quests_status", "warning", details)
                return True, ""
            return False, "no quests available in rewards profile"

        if required_rule_ids:
            matched = [rule_id for rule_id in required_rule_ids if rule_id in available_rule_ids]
            if not matched:
                return False, f"required quest rules are unavailable: {','.join(required_rule_ids)}"

        return True, ""

    attempted_modules: list[str] = []
    failed_modules: list[str] = []

    try:
        for idx, module_name in enumerate(module_order):
            module_failed = False
            module_error_text = ""
            cycle_skipped = False
            if track_db_tasks:
                await _persist_wallet_task_status_to_db(
                    settings=settings,
                    wallet=wallet,
                    module_name=module_name,
                    status="running",
                )
            try:
                if (
                    module_name in rewards_gate_modules
                    and (settings.require_twitter_connected or settings.require_quests_available)
                ):
                    if "rewards_access_gate_ok" not in context:
                        gate_ok, gate_reason = await check_rewards_access_gate()
                        context["rewards_access_gate_ok"] = gate_ok
                        context["rewards_access_gate_reason"] = gate_reason
                        if not gate_ok:
                            log_event(name, "quests", "skip", gate_reason)
                    if not bool(context.get("rewards_access_gate_ok")):
                        cycle_skipped = True
                        continue

                if module_name == "login" and settings.enable_login:
                    private_key = wallet.get("private_key")
                    if not private_key:
                        raise ValueError("private_key is required for login module.")
                    referral_code = str(wallet.get("referral_code", settings.default_referral_code)).strip()
                    referer = f"{rewards_base_url}/"
                    if referral_code and referral_code.lower() != "undefined":
                        referer = f"{rewards_base_url}/?ref={referral_code}"
                    login_result = await execute_module(
                        wallet_name=name,
                        module_name="login",
                        settings=settings,
                        notifier=notifier,
                        coro_factory=lambda: run_login(
                            http=http,
                            private_key=private_key,
                            referral_code=referral_code,
                            user_agent_referer=referer,
                            rewards_base_url=rewards_base_url,
                        ),
                    )
                    context.update(login_result)
                    context["rewards_referer"] = referer
                    if not str(context.get("user_id", "")).strip():
                        log_event(name, "login", "info", "session created but user_id is missing")

                if module_name == "daily_checkin" and settings.enable_daily_checkin:
                    user_id = context.get("user_id")
                    if not user_id:
                        log_event(name, "daily_checkin", "skip", "user_id is missing (login result not found)")
                        cycle_skipped = True
                        continue
                    rewards_wallet_address = str(
                        context.get("wallet_address")
                        or wallet.get("evm_address")
                        or ""
                    ).strip().lower()
                    daily_rule_id = str(
                        wallet.get("daily_checkin_rule_id")
                        or settings.daily_checkin_rule_id
                    ).strip()
                    if not daily_rule_id:
                        log_event(name, "daily_checkin", "skip", "daily_checkin_rule_id is not set")
                        cycle_skipped = True
                        continue
                    daily_referral_code = str(
                        wallet.get("daily_checkin_referral_code")
                        or settings.daily_checkin_referral_code
                        or wallet.get("referral_code")
                        or settings.default_referral_code
                    ).strip()
                    daily_result = await execute_module(
                        wallet_name=name,
                        module_name="daily_checkin",
                        settings=settings,
                        notifier=notifier,
                        coro_factory=lambda: run_daily_checkin(
                            http=http,
                            user_id=str(user_id),
                            rule_id=daily_rule_id,
                            referral_code=daily_referral_code if daily_referral_code.lower() != "undefined" else "",
                        ),
                    )
                    context["daily_checkin"] = daily_result
                    locked_message = str((daily_result or {}).get("message", "")).lower()
                    is_locked = bool(
                        isinstance(daily_result, dict)
                        and daily_result.get("skipped")
                        and "required rules" in locked_message
                        and "unlock this quest" in locked_message
                    )
                    if is_locked and settings.enable_claim:
                        if not rewards_wallet_address:
                            log_event(
                                name,
                                "daily_checkin",
                                "skip",
                                "wallet_address is missing for unlock claims",
                            )
                            cycle_skipped = True
                            continue
                        unlock_rule_ids = [
                            str(rule_id).strip()
                            for rule_id in getattr(settings, "daily_checkin_unlock_rule_ids", [])
                            if str(rule_id).strip()
                        ]
                        unresolved_rules: list[str] = []
                        for unlock_rule_id in unlock_rule_ids:
                            if unlock_rule_id == daily_rule_id:
                                continue
                            try:
                                unlock_result = await execute_module(
                                    wallet_name=name,
                                    module_name="claim_unlock",
                                    settings=settings,
                                    notifier=notifier,
                                    coro_factory=lambda rule_id=unlock_rule_id: run_claim(
                                        http=http,
                                        user_id=str(user_id),
                                        rule_id=rule_id,
                                        referer_url=str(context.get("rewards_referer", f"{rewards_base_url}/")),
                                        rewards_base_url=rewards_base_url,
                                        wallet_address=rewards_wallet_address,
                                        verify_completion=True,
                                    ),
                                )
                                if isinstance(unlock_result, dict) and unlock_result.get("skipped"):
                                    unresolved_rules.append(unlock_rule_id)
                            except Exception as unlock_exc:  # noqa: BLE001
                                unresolved_rules.append(unlock_rule_id)
                                log_event(
                                    name,
                                    "claim_unlock",
                                    "skip",
                                    f"rule_id={unlock_rule_id} error={unlock_exc}",
                                )
                        if unresolved_rules:
                            log_event(
                                name,
                                "daily_checkin",
                                "info",
                                f"unlock rules still not completed: {','.join(unresolved_rules[:10])}",
                            )
                        retry_result = await execute_module(
                            wallet_name=name,
                            module_name="daily_checkin_retry",
                            settings=settings,
                            notifier=notifier,
                            coro_factory=lambda: run_daily_checkin(
                                http=http,
                                user_id=str(user_id),
                                rule_id=daily_rule_id,
                                referral_code=daily_referral_code if daily_referral_code.lower() != "undefined" else "",
                            ),
                        )
                        context["daily_checkin"] = retry_result

                if module_name == "twitter" and settings.enable_twitter:
                    try:
                        from modules.twitter import (
                            fetch_rewards_twitter_oauth2_params,
                            finalize_rewards_twitter_oauth_callback,
                            run_twitter_oauth_bind,
                        )
                    except ModuleNotFoundError as exc:
                        raise RuntimeError(
                            "Twitter module dependencies are not installed. "
                            "Install them with: pip install tweepy-self"
                        ) from exc
                    primary_credential = _build_twitter_credential(
                        auth_token=str(wallet.get("twitter_auth_token") or ""),
                        ct0=str(wallet.get("twitter_ct0") or ""),
                        har_file=str(wallet.get("twitter_har_file") or ""),
                        proxy_url=str(wallet.get("twitter_proxy") or "").strip() or str(wallet_proxy or ""),
                        user_agent=str(wallet.get("twitter_user_agent") or "").strip() or wallet_user_agent,
                        curl_impersonate=str(wallet.get("twitter_curl_impersonate") or "").strip() or wallet_impersonate,
                    )

                    oauth2_params: dict[str, str] | None = None
                    user_id = str(context.get("user_id") or "").strip()
                    rewards_referer = str(context.get("rewards_referer", f"{rewards_base_url}/")).strip() or f"{rewards_base_url}/"
                    if user_id:
                        try:
                            precheck_profile = await fetch_rewards_profile(
                                http=http,
                                user_id=user_id,
                                referer_url=rewards_referer,
                                rewards_base_url=rewards_base_url,
                            )
                            context["rewards_profile"] = precheck_profile
                            profile_wallet_address = str(precheck_profile.get("wallet_address") or "").strip().lower()
                            if profile_wallet_address and not context.get("wallet_address"):
                                context["wallet_address"] = profile_wallet_address
                            precheck_twitter_user = str(precheck_profile.get("twitter_user") or "").strip()
                            precheck_twitter_connected = bool(
                                precheck_profile.get("twitter_connected") or precheck_twitter_user
                            )
                            if precheck_twitter_connected:
                                context["twitter"] = {
                                    "ok": True,
                                    "skipped": True,
                                    "message": "twitter already connected in rewards profile",
                                    "mode": "already_connected",
                                }
                                log_event(
                                    name,
                                    "twitter",
                                    "skip",
                                    "twitter already connected in rewards profile",
                                )
                                await log_rewards_points_snapshot(
                                    snapshot_name="before",
                                    module_name="points_before",
                                )
                                cycle_skipped = True
                                continue
                        except Exception as precheck_exc:  # noqa: BLE001
                            log_event(
                                name,
                                "twitter",
                                "warning",
                                f"failed to pre-check rewards profile before twitter bind: {precheck_exc}",
                            )
                    if user_id:
                        try:
                            oauth_prepare = await execute_module(
                                wallet_name=name,
                                module_name="twitter_oauth_prepare",
                                settings=settings,
                                notifier=notifier,
                                coro_factory=lambda: fetch_rewards_twitter_oauth2_params(
                                    http=http,
                                    user_id=user_id,
                                    referer_url=rewards_referer,
                                    rewards_base_url=rewards_base_url,
                                    action_ids=list(getattr(settings, "twitter_connect_action_ids", [])),
                                ),
                            )
                            oauth2_candidate = oauth_prepare.get("oauth2_params")
                            if isinstance(oauth2_candidate, dict):
                                oauth2_params = {
                                    str(k): str(v)
                                    for k, v in oauth2_candidate.items()
                                    if str(k).strip() and str(v).strip()
                                }
                            context["twitter_oauth_prepare"] = oauth_prepare
                            prepared_action_id = str(oauth_prepare.get("action_id") or "").strip()
                            if prepared_action_id:
                                discovered_from_bundle = bool(oauth_prepare.get("action_discovered_from_bundle"))
                                source_label = "bundle" if discovered_from_bundle else "config"
                                log_event(
                                    name,
                                    "twitter_oauth_prepare",
                                    "info",
                                    f"action_id={prepared_action_id} source={source_label}",
                                )
                        except Exception as exc:  # noqa: BLE001
                            if settings.require_twitter_connected:
                                raise RuntimeError(
                                    f"failed to prepare rewards twitter oauth params: {exc}"
                                ) from exc
                    elif settings.require_twitter_connected:
                        log_event(name, "twitter", "skip", "user_id is missing for twitter rewards bind")
                        cycle_skipped = True
                        continue

                    tried_keys: set[str] = set()
                    twitter_result: dict[str, Any] | None = None
                    selected_credential: dict[str, str] | None = None
                    selected_source = ""
                    twitter_oauth_finalize_result: dict[str, Any] | None = None

                    pending_candidates: list[tuple[dict[str, str], str, str]] = []
                    if primary_credential.get("twitter_auth_token"):
                        pending_candidates.append((primary_credential, "wallet", ""))

                    while True:
                        if not pending_candidates:
                            if twitter_reserve_pool is None:
                                break
                            acquired = await twitter_reserve_pool.acquire(exclude_keys=tried_keys)
                            if acquired is None:
                                break
                            reserve_key, reserve_credential = acquired
                            pending_candidates.append((reserve_credential, "reserve", reserve_key))

                        candidate_credential, candidate_source, reserve_key = pending_candidates.pop(0)
                        candidate_key = _twitter_credential_key(candidate_credential)
                        if candidate_key:
                            tried_keys.add(candidate_key)

                        try:
                            candidate_result = await execute_module(
                                wallet_name=name,
                                module_name="twitter" if candidate_source == "wallet" else "twitter_reserve",
                                settings=settings,
                                notifier=notifier,
                                coro_factory=lambda credential=candidate_credential: run_twitter_oauth_bind(
                                    auth_token=str(credential.get("twitter_auth_token") or ""),
                                    ct0=str(credential.get("twitter_ct0") or ""),
                                    har_file=str(credential.get("twitter_har_file") or ""),
                                    proxy_url=str(credential.get("twitter_proxy") or ""),
                                    user_agent=str(credential.get("twitter_user_agent") or ""),
                                    impersonate=str(credential.get("twitter_curl_impersonate") or ""),
                                    oauth2_params=oauth2_params,
                                    require_oauth2=bool(settings.require_twitter_connected),
                                ),
                            )
                        except Exception as exc:  # noqa: BLE001
                            reason = str(exc).replace("\n", " ").strip()[:500]
                            await _append_twitter_result_line(
                                file_path=twitter_failed_file,
                                wallet_name=name,
                                credential=candidate_credential,
                                reason=reason,
                            )
                            if candidate_source == "reserve" and reserve_key and twitter_reserve_pool is not None:
                                await twitter_reserve_pool.mark_failed(reserve_key)
                            log_event(name, "twitter", "warning", f"source={candidate_source} failed={reason}")
                            continue

                        candidate_skipped = bool(isinstance(candidate_result, dict) and candidate_result.get("skipped"))
                        candidate_ok = bool(isinstance(candidate_result, dict) and candidate_result.get("ok")) and not candidate_skipped
                        if not candidate_ok:
                            reason = str((candidate_result or {}).get("message") or "twitter bind failed").replace("\n", " ").strip()[:500]
                            await _append_twitter_result_line(
                                file_path=twitter_failed_file,
                                wallet_name=name,
                                credential=candidate_credential,
                                reason=reason,
                            )
                            if candidate_source == "reserve" and reserve_key and twitter_reserve_pool is not None:
                                await twitter_reserve_pool.mark_failed(reserve_key)
                            log_event(name, "twitter", "warning", f"source={candidate_source} skipped={reason}")
                            continue

                        candidate_effective_result = dict(candidate_result)
                        candidate_mode = str(candidate_effective_result.get("mode", "")).strip().lower()
                        candidate_fail_reason = ""
                        candidate_finalize_result: dict[str, Any] | None = None

                        if candidate_mode == "oauth2_rewards":
                            oauth_meta = (
                                candidate_effective_result.get("oauth2")
                                if isinstance(candidate_effective_result, dict)
                                else {}
                            )
                            if not isinstance(oauth_meta, dict):
                                oauth_meta = {}
                            oauth_state = str(oauth_meta.get("state") or "").strip()
                            oauth_redirect_uri = str(oauth_meta.get("redirect_uri") or "").strip()
                            oauth_code = str(candidate_effective_result.get("auth_code") or "").strip()
                            if not (oauth_state and oauth_redirect_uri and oauth_code):
                                candidate_fail_reason = (
                                    "twitter oauth callback finalize requires redirect_uri, state and auth_code"
                                )
                            else:
                                try:
                                    finalize_result = await execute_module(
                                        wallet_name=name,
                                        module_name="twitter_oauth_finalize",
                                        settings=settings,
                                        notifier=notifier,
                                        coro_factory=lambda: finalize_rewards_twitter_oauth_callback(
                                            http=http,
                                            redirect_uri=oauth_redirect_uri,
                                            state=oauth_state,
                                            auth_code=oauth_code,
                                        ),
                                    )
                                    if isinstance(finalize_result, dict):
                                        candidate_finalize_result = dict(finalize_result)
                                except Exception as finalize_exc:  # noqa: BLE001
                                    candidate_fail_reason = (
                                        f"twitter oauth callback finalize failed: {finalize_exc}"
                                    )

                            if (
                                not candidate_fail_reason
                                and settings.require_twitter_connected
                            ):
                                synced = False
                                for retry_idx in range(TWITTER_PROFILE_SYNC_EXTRA_POLLS_AFTER_FINALIZE):
                                    await asyncio.sleep(
                                        TWITTER_PROFILE_SYNC_POLL_INTERVAL_SEC + min(2.0, 0.5 * retry_idx)
                                    )
                                    try:
                                        refreshed_profile = await fetch_rewards_profile(
                                            http=http,
                                            user_id=user_id,
                                            referer_url=rewards_referer,
                                            rewards_base_url=rewards_base_url,
                                        )
                                    except Exception:  # noqa: BLE001
                                        continue
                                    context["rewards_profile"] = refreshed_profile
                                    profile_wallet_address = str(
                                        refreshed_profile.get("wallet_address") or ""
                                    ).strip().lower()
                                    if profile_wallet_address and not context.get("wallet_address"):
                                        context["wallet_address"] = profile_wallet_address
                                    refreshed_twitter_user = str(
                                        refreshed_profile.get("twitter_user") or ""
                                    ).strip()
                                    refreshed_twitter_connected = bool(
                                        refreshed_profile.get("twitter_connected") or refreshed_twitter_user
                                    )
                                    if refreshed_twitter_connected:
                                        synced = True
                                        break
                                if not synced:
                                    candidate_fail_reason = (
                                        "twitter oauth callback succeeded but rewards profile is not synced yet"
                                    )

                        if candidate_fail_reason:
                            reason = str(candidate_fail_reason).replace("\n", " ").strip()[:500]
                            await _append_twitter_result_line(
                                file_path=twitter_failed_file,
                                wallet_name=name,
                                credential=candidate_credential,
                                reason=reason,
                            )
                            if candidate_source == "reserve" and reserve_key and twitter_reserve_pool is not None:
                                await twitter_reserve_pool.mark_failed(reserve_key)
                            log_event(name, "twitter", "warning", f"source={candidate_source} failed={reason}")
                            continue

                        twitter_result = candidate_effective_result
                        selected_credential = dict(candidate_credential)
                        selected_source = candidate_source
                        twitter_oauth_finalize_result = candidate_finalize_result
                        await _append_twitter_result_line(
                            file_path=twitter_success_file,
                            wallet_name=name,
                            credential=selected_credential,
                            reason=f"source={selected_source}",
                        )
                        if candidate_source == "reserve" and reserve_key and twitter_reserve_pool is not None:
                            await twitter_reserve_pool.mark_success(reserve_key)
                        break

                    if twitter_result is None or selected_credential is None:
                        log_event(name, "twitter", "skip", "all twitter accounts failed")
                        context["twitter"] = {
                            "ok": False,
                            "skipped": True,
                            "message": "all twitter accounts failed",
                        }
                        await log_rewards_points_snapshot(
                            snapshot_name="before",
                            module_name="points_before",
                        )
                        if settings.require_twitter_connected:
                            log_event(name, "quests", "skip", "twitter is not connected")
                        cycle_skipped = True
                        continue

                    wallet["twitter_auth_token"] = selected_credential["twitter_auth_token"]
                    wallet["twitter_ct0"] = selected_credential["twitter_ct0"]
                    wallet["twitter_har_file"] = selected_credential["twitter_har_file"]
                    wallet["twitter_proxy"] = selected_credential["twitter_proxy"]
                    wallet["twitter_user_agent"] = selected_credential.get("twitter_user_agent", "")
                    wallet["twitter_curl_impersonate"] = selected_credential.get("twitter_curl_impersonate", "")
                    persisted_to_db = await _persist_twitter_credential_to_db(
                        settings=settings,
                        wallet=wallet,
                        credential=selected_credential,
                    )
                    if persisted_to_db:
                        log_event(name, "twitter", "info", "saved working twitter account to database")

                    context["twitter"] = twitter_result
                    context["twitter_account_source"] = selected_source
                    if isinstance(twitter_oauth_finalize_result, dict):
                        context["twitter_oauth_finalize"] = twitter_oauth_finalize_result
                    twitter_mode = str((twitter_result or {}).get("mode", "")).strip()
                    if twitter_mode:
                        log_event(name, "twitter", "info", f"mode={twitter_mode} source={selected_source}")
                    await log_rewards_points_snapshot(
                        snapshot_name="before",
                        module_name="points_before",
                    )

                if module_name == "wallet_register" and settings.enable_wallet_register:
                    if wallet.get("canopy_address"):
                        verify_pw = str(
                            settings.wallet_register_fixed_password
                            or wallet.get("wallet_password")
                            or ""
                        ).strip()
                        testnet_token_verify = await ensure_testnet_auth_token()
                        stale_saved_canopy = False
                        if verify_pw and testnet_token_verify:
                            try:
                                export_data = await fetch_wallet_export(
                                    http, auth_token=testnet_token_verify
                                )
                                address_map = (
                                    export_data.get("addressMap")
                                    if isinstance(export_data, dict)
                                    else None
                                )
                                if isinstance(address_map, dict):
                                    matched = find_wallet_addresses_by_password(
                                        address_map=address_map,
                                        wallet_password=verify_pw,
                                    )
                                    cur = str(wallet.get("canopy_address") or "").strip().lower()
                                    if cur and cur not in matched:
                                        stale_saved_canopy = True
                            except Exception:  # noqa: BLE001
                                pass
                        if stale_saved_canopy:
                            log_event(
                                name,
                                "wallet_register",
                                "warning",
                                "saved canopy_address does not match password in export; clearing for new import",
                            )
                            wallet["canopy_address"] = ""
                            if context.get("canopy_address"):
                                context["canopy_address"] = ""
                        elif wallet.get("canopy_address"):
                            log_event(name, "wallet_register", "skip", "canopy_address already exists")
                            cycle_skipped = True
                            continue
                    register_wallet_password = str(
                        settings.wallet_register_fixed_password
                        or wallet.get("wallet_password")
                        or ""
                    ).strip()
                    register_wallet_nickname = _build_wallet_register_nickname(
                        explicit_nickname=str(wallet.get("wallet_nickname") or ""),
                        configured_prefix=settings.wallet_register_nickname_prefix,
                        wallet_name=name,
                    )
                    testnet_token = await ensure_testnet_auth_token()
                    if not testnet_token:
                        log_event(name, "wallet_register", "skip", "testnet auth token is missing")
                        cycle_skipped = True
                        continue
                    register_result = await execute_module(
                        wallet_name=name,
                        module_name="wallet_register",
                        settings=settings,
                        notifier=notifier,
                        coro_factory=lambda: run_wallet_register(
                            http=http,
                            key_nickname=register_wallet_nickname,
                            auth_token=testnet_token,
                            wallet_password=register_wallet_password or None,
                            password_length=settings.wallet_register_password_length,
                            password_symbols=settings.wallet_register_password_symbols,
                        ),
                    )
                    register_result["wallet_nickname"] = register_wallet_nickname
                    generated_canopy_address = str(register_result.get("canopy_address", "")).strip().lower()
                    generated_wallet_password = str(register_result.get("wallet_password", "")).strip()
                    if generated_canopy_address:
                        wallet["canopy_address"] = generated_canopy_address
                        context["canopy_address"] = generated_canopy_address
                    if generated_wallet_password:
                        wallet["wallet_password"] = generated_wallet_password
                    wallet["wallet_nickname"] = register_wallet_nickname
                    context["wallet_register"] = register_result

                if module_name == "faucet" and settings.enable_faucet:
                    canopy_address = wallet.get("canopy_address")
                    if not canopy_address:
                        log_event(name, "faucet", "skip", "canopy_address is missing")
                        cycle_skipped = True
                        continue
                    normalized_canopy_address = str(canopy_address).strip().lower()
                    testnet_token = await ensure_testnet_auth_token()
                    faucet_result = await execute_module(
                        wallet_name=name,
                        module_name="faucet",
                        settings=settings,
                        notifier=notifier,
                        coro_factory=lambda: run_faucet(
                            http=http,
                            canopy_address=normalized_canopy_address,
                            faucet_stagger_min=settings.faucet_stagger_min,
                            faucet_stagger_max=settings.faucet_stagger_max,
                            auth_token=testnet_token,
                        ),
                    )
                    if isinstance(faucet_result, dict):
                        faucet_result.setdefault("requested_address", normalized_canopy_address)
                    context["faucet"] = faucet_result
                    context["faucet_address"] = normalized_canopy_address

                if module_name == "launchpad" and settings.enable_launchpad:
                    launchpad_runtime_path = str(
                        Path(inspect.getsourcefile(run_launchpad) or "unknown").resolve()
                    )
                    log_event(
                        name,
                        "launchpad",
                        "info",
                        (
                            f"runtime={launchpad_runtime_path} "
                            f"legacy_buy_fallback={ENABLE_LEGACY_BUY_ENDPOINT_FALLBACK}"
                        ),
                    )
                    canopy_address = str(wallet.get("canopy_address", "")).strip().lower()
                    preferred_canopy_address = str(
                        wallet.get("launchpad_canopy_address")
                        or settings.launchpad_preferred_canopy_address
                        or ""
                    ).strip().lower()
                    preferred_wallet_nickname = str(
                        wallet.get("launchpad_wallet_nickname")
                        or settings.launchpad_preferred_wallet_nickname
                        or ""
                    ).strip()
                    candidate_launchpad_passwords = _dedupe_non_empty([
                        str(wallet.get("launchpad_wallet_password") or "").strip(),
                        str(settings.wallet_register_fixed_password or "").strip(),
                        str(wallet.get("wallet_password") or "").strip(),
                    ])
                    resolved_launchpad_password = ""
                    testnet_token = await ensure_testnet_auth_token()
                    if not testnet_token:
                        log_event(name, "launchpad", "skip", "testnet auth token is missing")
                        cycle_skipped = True
                        continue

                    # With password candidates, always reconcile export vs saved canopy (fixes stale canopy_address).
                    should_pick_existing_wallet = bool(
                        preferred_canopy_address
                        or preferred_wallet_nickname
                        or not canopy_address
                        or bool(candidate_launchpad_passwords)
                    )
                    if should_pick_existing_wallet:
                        selected_canopy = canopy_address
                        cnpy_map: dict[str, int] = {}
                        selection_reason = ""
                        attempted_password_candidates = bool(candidate_launchpad_passwords)
                        if attempted_password_candidates:
                            for password_index, password_candidate in enumerate(candidate_launchpad_passwords):
                                selected_canopy, cnpy_map, selection_reason = await pick_best_existing_canopy_wallet(
                                    auth_token=testnet_token,
                                    current_canopy_address=canopy_address,
                                    preferred_canopy_address=preferred_canopy_address,
                                    preferred_wallet_nickname=preferred_wallet_nickname,
                                    wallet_password=password_candidate,
                                )
                                if selection_reason == "no_wallet_matches_wallet_password":
                                    continue
                                resolved_launchpad_password = password_candidate
                                if password_index > 0:
                                    log_event(
                                        name,
                                        "launchpad",
                                        "info",
                                        "switched launchpad password candidate after mismatch",
                                    )
                                break
                        else:
                            selected_canopy, cnpy_map, selection_reason = await pick_best_existing_canopy_wallet(
                                auth_token=testnet_token,
                                current_canopy_address=canopy_address,
                                preferred_canopy_address=preferred_canopy_address,
                                preferred_wallet_nickname=preferred_wallet_nickname,
                                wallet_password="",
                            )

                        if (
                            attempted_password_candidates
                            and not resolved_launchpad_password
                            and (
                                canopy_address
                                or preferred_canopy_address
                                or preferred_wallet_nickname
                            )
                        ):
                            log_event(
                                name,
                                "launchpad",
                                "warning",
                                (
                                    "launchpad_wallet_password does not match any exported canopy wallet; "
                                    "fallback=wallet_register_for_launchpad"
                                ),
                            )
                            selected_canopy = ""
                            cnpy_map = {}
                            selection_reason = "password_mismatch_fallback_wallet_register"
                            canopy_address = ""
                            wallet["canopy_address"] = ""
                            context["canopy_address"] = ""
                            preferred_canopy_address = ""
                            preferred_wallet_nickname = ""
                        if selected_canopy:
                            previous_canopy_address = canopy_address
                            canopy_address = selected_canopy
                            wallet["canopy_address"] = selected_canopy
                            context["canopy_address"] = selected_canopy
                            selected_balance = cnpy_map.get(selected_canopy, 0)
                            details = (
                                f"using existing canopy wallet {selected_canopy} "
                                f"(cnpy_balance={selected_balance}, reason={selection_reason or 'auto'})"
                            )
                            if previous_canopy_address and previous_canopy_address != selected_canopy:
                                details = (
                                    f"switched canopy wallet {previous_canopy_address} -> {selected_canopy} "
                                    f"(cnpy_balance={selected_balance}, reason={selection_reason or 'auto'})"
                                )
                            log_event(name, "launchpad", "info", details)
                        elif preferred_canopy_address or preferred_wallet_nickname:
                            preferred_details = preferred_canopy_address or preferred_wallet_nickname
                            log_event(
                                name,
                                "launchpad",
                                "info",
                                f"preferred launchpad wallet not found in export: {preferred_details}",
                            )
                        if resolved_launchpad_password:
                            current_launchpad_password = str(
                                wallet.get("launchpad_wallet_password") or ""
                            ).strip()
                            if current_launchpad_password != resolved_launchpad_password:
                                wallet["launchpad_wallet_password"] = resolved_launchpad_password
                    if not canopy_address:
                        register_wallet_password = str(
                            settings.wallet_register_fixed_password
                            or wallet.get("wallet_password")
                            or ""
                        ).strip()
                        register_wallet_nickname = _build_wallet_register_nickname(
                            explicit_nickname=str(wallet.get("wallet_nickname") or ""),
                            configured_prefix=settings.wallet_register_nickname_prefix,
                            wallet_name=name,
                        )
                        register_result = await execute_module(
                            wallet_name=name,
                            module_name="wallet_register_for_launchpad",
                            settings=settings,
                            notifier=notifier,
                            coro_factory=lambda: run_wallet_register(
                                http=http,
                                key_nickname=register_wallet_nickname,
                                auth_token=testnet_token,
                                wallet_password=register_wallet_password or None,
                                password_length=settings.wallet_register_password_length,
                                password_symbols=settings.wallet_register_password_symbols,
                            ),
                        )
                        register_result["wallet_nickname"] = register_wallet_nickname
                        generated_canopy_address = str(register_result.get("canopy_address", "")).strip().lower()
                        generated_wallet_password = str(register_result.get("wallet_password", "")).strip()
                        if generated_canopy_address:
                            wallet["canopy_address"] = generated_canopy_address
                            context["canopy_address"] = generated_canopy_address
                            canopy_address = generated_canopy_address
                        if generated_wallet_password:
                            wallet["wallet_password"] = generated_wallet_password
                        wallet["wallet_nickname"] = register_wallet_nickname
                        context["wallet_register"] = register_result
                        if not canopy_address:
                            log_event(
                                name,
                                "launchpad",
                                "skip",
                                "canopy_address is missing",
                            )
                            cycle_skipped = True
                            continue
                        log_event(name, "launchpad", "info", "generated canopy_address via wallet_register")
                    wallet_password = resolved_launchpad_password
                    if not wallet_password:
                        wallet_password = str(
                            settings.wallet_register_fixed_password
                            or wallet.get("wallet_password")
                            or ""
                        ).strip()
                    if not wallet_password:
                        register_result = context.get("wallet_register")
                        if isinstance(register_result, dict):
                            wallet_password = str(register_result.get("wallet_password", "")).strip()
                    if not wallet_password:
                        log_event(name, "launchpad", "skip", "wallet_password is missing")
                        cycle_skipped = True
                        continue
                    normalized_launchpad_canopy = str(canopy_address).strip().lower()
                    faucet_payload = context.get("faucet") if isinstance(context.get("faucet"), dict) else {}
                    faucet_wallet_address = str(
                        context.get("faucet_address")
                        or faucet_payload.get("requested_address")
                        or faucet_payload.get("address")
                        or ""
                    ).strip().lower()
                    needs_launchpad_faucet = (
                        not faucet_payload
                        or not faucet_wallet_address
                        or faucet_wallet_address != normalized_launchpad_canopy
                    )
                    if needs_launchpad_faucet:
                        if faucet_wallet_address and faucet_wallet_address != normalized_launchpad_canopy:
                            log_event(
                                name,
                                "launchpad",
                                "info",
                                (
                                    f"launchpad wallet changed {faucet_wallet_address} -> "
                                    f"{normalized_launchpad_canopy}, rerun faucet"
                                ),
                            )
                        try:
                            faucet_for_launchpad = await execute_module(
                                wallet_name=name,
                                module_name="faucet_for_launchpad",
                                settings=settings,
                                notifier=notifier,
                                coro_factory=lambda: run_faucet(
                                    http=http,
                                    canopy_address=normalized_launchpad_canopy,
                                    faucet_stagger_min=settings.faucet_stagger_min,
                                    faucet_stagger_max=settings.faucet_stagger_max,
                                    auth_token=testnet_token,
                                ),
                            )
                            if isinstance(faucet_for_launchpad, dict):
                                faucet_for_launchpad.setdefault("requested_address", normalized_launchpad_canopy)
                            context["faucet"] = faucet_for_launchpad
                            context["faucet_address"] = normalized_launchpad_canopy
                        except Exception as faucet_exc:  # noqa: BLE001
                            log_event(
                                name,
                                "faucet_for_launchpad",
                                "error",
                                str(faucet_exc),
                            )
                    faucet_payload = context.get("faucet") if isinstance(context.get("faucet"), dict) else {}
                    if faucet_payload and not bool(faucet_payload.get("eligible", True)):
                        try:
                            launchpad_balance_snapshot = await fetch_wallet_portfolio(
                                http,
                                wallet_address=str(canopy_address),
                                auth_token=testnet_token,
                            )
                        except Exception:  # noqa: BLE001
                            launchpad_balance_snapshot = {}
                        chain1_balance = 0
                        for account in launchpad_balance_snapshot.get("accounts") or []:
                            if not isinstance(account, dict):
                                continue
                            if str(account.get("address", "")).strip().lower() != str(canopy_address).strip().lower():
                                continue
                            if str(account.get("chain_id", "")).strip() != "1":
                                continue
                            try:
                                chain1_balance = max(chain1_balance, int(str(account.get("raw_token_balance") or "0")))
                            except (TypeError, ValueError):
                                continue
                        if chain1_balance <= 0:
                            next_claim_time = str(faucet_payload.get("next_claim_time") or "").strip()
                            message = "faucet cooldown and canopy balance is zero"
                            if next_claim_time:
                                message = f"{message}, next_claim_time={next_claim_time}"
                            log_event(name, "launchpad", "skip", message)
                            context["launchpad"] = {
                                "ok": False,
                                "skipped": True,
                                "message": message,
                                "cnpy_balance": chain1_balance,
                            }
                            cycle_skipped = True
                            continue
                    launchpad_result = await execute_module(
                        wallet_name=name,
                        module_name="launchpad",
                        settings=settings,
                        notifier=notifier,
                        coro_factory=lambda: run_launchpad(
                            http=http,
                            wallet_address=canopy_address,
                            auth_token=testnet_token,
                            wallet_password=wallet_password,
                            buy_cnpy_amount=int(settings.launchpad_buy_cnpy_amount),
                            buy_cnpy_amount_range=list(settings.launchpad_buy_cnpy_amount_range),
                            max_tokens_per_wallet=int(settings.launchpad_max_tokens_per_wallet),
                            sell_after_buy=bool(settings.launchpad_sell_after_buy),
                            sell_percent_range=list(settings.launchpad_sell_percent_range),
                            shuffle_tokens=bool(settings.launchpad_shuffle_tokens),
                            chain_ids=list(settings.launchpad_chain_ids),
                        ),
                    )
                    context["launchpad"] = launchpad_result
                    if isinstance(launchpad_result, dict):
                        tx_hashes = launchpad_result.get("transaction_hashes")
                        if isinstance(tx_hashes, list) and tx_hashes:
                            log_tx_hashes_with_explorer(name, "launchpad", tx_hashes)

                if module_name == "claim" and settings.enable_claim:
                    user_id = context.get("user_id")
                    wallet_address = context.get("wallet_address") or wallet.get("evm_address")
                    claim_rule_id = str(
                        wallet.get("claim_rule_id")
                        or settings.default_claim_rule_id
                        or ""
                    ).strip()
                    if not user_id:
                        log_event(name, "claim", "skip", "user_id is missing (login result not found)")
                        cycle_skipped = True
                        continue
                    if not claim_rule_id:
                        log_event(name, "claim", "skip", "claim_rule_id is not set in wallet or config")
                        cycle_skipped = True
                        continue
                    if not wallet_address:
                        log_event(name, "claim", "skip", "wallet_address is missing")
                        cycle_skipped = True
                        continue
                    claim_result = await execute_module(
                        wallet_name=name,
                        module_name="claim",
                        settings=settings,
                        notifier=notifier,
                        coro_factory=lambda: run_claim(
                            http=http,
                            user_id=str(user_id),
                            rule_id=str(claim_rule_id),
                            referer_url=str(context.get("rewards_referer", f"{rewards_base_url}/")),
                            rewards_base_url=rewards_base_url,
                            wallet_address=str(wallet_address).lower(),
                            verify_completion=True,
                        ),
                    )
                    context["claim"] = claim_result
                    claim_skipped = bool(isinstance(claim_result, dict) and claim_result.get("skipped"))
                    if not claim_skipped:
                        context["claim_rule_id"] = str(claim_rule_id)
                        context["wallet_address"] = str(wallet_address).lower()

                if module_name == "nft_claim" and settings.enable_nft_claim:
                    wallet_address = str(
                        context.get("wallet_address")
                        or wallet.get("evm_address")
                        or ""
                    ).strip().lower()
                    private_key = str(wallet.get("private_key") or "").strip()
                    if not wallet_address:
                        log_event(name, "nft_claim", "skip", "wallet_address is missing")
                        cycle_skipped = True
                        continue
                    if not private_key:
                        log_event(name, "nft_claim", "skip", "private_key is missing")
                        cycle_skipped = True
                        continue

                    rewards_profile = context.get("rewards_profile")
                    if not isinstance(rewards_profile, dict):
                        user_id = str(context.get("user_id") or "").strip()
                        if not user_id:
                            log_event(name, "nft_claim", "skip", "user_id is missing (cannot fetch points)")
                            cycle_skipped = True
                            continue
                        try:
                            rewards_profile = await fetch_rewards_profile(
                                http=http,
                                user_id=user_id,
                                referer_url=str(context.get("rewards_referer", f"{rewards_base_url}/")),
                                rewards_base_url=rewards_base_url,
                                wallet_address=wallet_address,
                            )
                        except Exception as profile_exc:  # noqa: BLE001
                            log_event(name, "nft_claim", "warning", f"failed to fetch rewards profile: {profile_exc}")
                            cycle_skipped = True
                            continue
                        context["rewards_profile"] = rewards_profile

                    points_value = rewards_profile.get("points") if isinstance(rewards_profile, dict) else 0
                    try:
                        current_points = int(float(points_value or 0))
                    except (TypeError, ValueError):
                        current_points = 0

                    nft_result = await execute_module(
                        wallet_name=name,
                        module_name="nft_claim",
                        settings=settings,
                        notifier=notifier,
                        coro_factory=lambda: run_nft_claim(
                            http=http,
                            rewards_base_url=rewards_base_url,
                            user_points=current_points,
                            points_threshold=int(settings.nft_claim_min_points),
                            wallet_address=wallet_address,
                            private_key=private_key,
                            max_slow_gas_gwei=float(settings.nft_claim_max_slow_gas_gwei),
                            contract_id=str(settings.nft_claim_contract_id),
                            token_id=int(settings.nft_claim_token_id),
                            quantity=int(settings.nft_claim_quantity),
                        ),
                    )
                    context["nft_claim"] = nft_result
                    if isinstance(nft_result, dict):
                        tx_hash = str(nft_result.get("tx_hash") or "").strip()
                        if tx_hash:
                            log_event(name, "nft_claim", "info", f"base_tx={tx_hash}")

                if module_name == "tx" and settings.enable_tx:
                    if wallet.get("raw_transaction"):
                        raw_tx = wallet["raw_transaction"]
                    elif wallet.get("tx_template"):
                        chain_id_for_height = int(wallet.get("tx_chain_id_for_height", 1))
                        height = await fetch_chain_height(http, chain_id_for_height)
                        raw_tx = build_raw_transaction_from_template(wallet["tx_template"], height)
                    else:
                        raw_tx = None

                    if raw_tx:
                        referer = str(wallet.get("tx_referer", "https://testnet.app.canopynetwork.org/trade"))
                        tx_result = await execute_module(
                            wallet_name=name,
                            module_name="tx",
                            settings=settings,
                            notifier=notifier,
                            coro_factory=lambda: send_raw_transaction(
                                http=http,
                                raw_transaction=raw_tx,
                                referer=referer,
                                auth_token=str(context.get("testnet_auth_token") or "").strip() or None,
                            ),
                        )
                        context["tx"] = tx_result
                        if isinstance(tx_result, dict):
                            tx_hash = tx_result.get("transaction_hash")
                            if tx_hash:
                                log_tx_hashes_with_explorer(name, "tx", [tx_hash])
                    else:
                        log_event(name, "tx", "skip", "raw_transaction/tx_template is not configured")
                        cycle_skipped = True

                if module_name == "verify" and settings.enable_verify:
                    claim_ready = bool(
                        context.get("user_id") and context.get("claim_rule_id") and context.get("wallet_address")
                    )
                    tx_hash_for_verify = ((context.get("tx") or {}).get("transaction_hash"))
                    if not claim_ready and not tx_hash_for_verify:
                        log_event(name, "verify", "skip", "nothing to verify for this wallet")
                        cycle_skipped = True
                        continue

                    async def _run_verify() -> dict[str, Any]:
                        verify_result: dict[str, Any] = {}
                        if context.get("user_id") and context.get("claim_rule_id") and context.get("wallet_address"):
                            claim_status = await verify_claim_rule(
                                http=http,
                                user_id=str(context["user_id"]),
                                wallet_address=str(context["wallet_address"]),
                                rule_id=str(context["claim_rule_id"]),
                                referer_url=str(context.get("rewards_referer", f"{rewards_base_url}/")),
                                rewards_base_url=rewards_base_url,
                            )
                            verify_result["claim"] = claim_status
                        tx_data = context.get("tx") or {}
                        tx_hash = tx_data.get("transaction_hash")
                        if tx_hash:
                            chain_id = int(wallet.get("verify_tx_chain_id", tx_data.get("chainID", 1)))
                            tx_status = await verify_transaction_status(
                                http=http,
                                tx_hash=str(tx_hash),
                                chain_id=chain_id,
                                referer=str(wallet.get("tx_referer", "https://testnet.app.canopynetwork.org/trade")),
                                poll_interval_sec=settings.verify_poll_interval_sec,
                                max_polls=settings.verify_max_polls,
                            )
                            verify_result["tx"] = tx_status
                        return verify_result

                    verify_result = await execute_module(
                        wallet_name=name,
                        module_name="verify",
                        settings=settings,
                        notifier=notifier,
                        coro_factory=_run_verify,
                    )
                    context["verify"] = verify_result

                module_applicable = (
                    (module_name == "login" and settings.enable_login)
                    or (module_name == "twitter" and settings.enable_twitter)
                    or (module_name == "wallet_register" and settings.enable_wallet_register)
                    or (module_name == "faucet" and settings.enable_faucet)
                    or (module_name == "launchpad" and settings.enable_launchpad)
                    or (module_name == "claim" and settings.enable_claim)
                    or (module_name == "nft_claim" and settings.enable_nft_claim)
                    or (module_name == "daily_checkin" and settings.enable_daily_checkin)
                    or (module_name == "tx" and settings.enable_tx)
                    or (module_name == "verify" and settings.enable_verify)
                )
                if not module_applicable:
                    cycle_skipped = True

            except Exception as exc:  # noqa: BLE001
                module_failed = True
                module_error_text = str(exc)
                log_event(name, module_name, "error", str(exc))
                await notifier.module_error(name, module_name, str(exc))
                if not settings.continue_after_module_error:
                    break
            finally:
                if track_db_tasks:
                    await _persist_wallet_task_status_to_db(
                        settings=settings,
                        wallet=wallet,
                        module_name=module_name,
                        status="failed" if module_failed else "completed",
                        last_error=module_error_text,
                    )
                if not cycle_skipped:
                    attempted_modules.append(module_name)
                    if module_failed:
                        failed_modules.append(module_name)

            if idx < len(module_order) - 1:
                await sleep_range(
                    settings.delay_between_modules_min,
                    settings.delay_between_modules_max,
                )
        await log_rewards_points_snapshot(
            snapshot_name="after",
            module_name="points_after",
            compare_to_snapshot="before",
        )
    finally:
        await http.__aexit__(None, None, None)

    if context.get("wallet_register"):
        secret_dir = Path("data") / "wallet_secrets"
        secret_dir.mkdir(parents=True, exist_ok=True)
        secret_paths: list[Path] = []
        secret_paths.append(secret_dir / f"{_safe_wallet_secret_name(name)}.json")
        evm_address = str(wallet.get("evm_address", "")).strip()
        if evm_address:
            secret_paths.append(secret_dir / f"{_safe_wallet_secret_name(evm_address)}.json")
        unique_secret_paths: list[Path] = []
        seen_secret_paths: set[str] = set()
        for secret_path in secret_paths:
            normalized_path = str(secret_path.resolve()).lower()
            if normalized_path in seen_secret_paths:
                continue
            seen_secret_paths.add(normalized_path)
            unique_secret_paths.append(secret_path)

        register_result = context.get("wallet_register")
        register_wallet_password = ""
        register_wallet_nickname = ""
        if isinstance(register_result, dict):
            register_wallet_password = str(register_result.get("wallet_password", "")).strip()
            register_wallet_nickname = str(register_result.get("wallet_nickname", "")).strip()
        secret_payload = {
            "evm_address": wallet.get("evm_address"),
            "canopy_address": wallet.get("canopy_address"),
            "wallet_password": str(wallet.get("wallet_password", "")).strip() or register_wallet_password,
            "launchpad_wallet_password": (
                str(wallet.get("launchpad_wallet_password", "")).strip()
                or str(wallet.get("wallet_password", "")).strip()
                or register_wallet_password
            ),
            "wallet_nickname": str(wallet.get("wallet_nickname", "")).strip() or register_wallet_nickname,
            "wallet_register": register_result,
        }
        for secret_path in unique_secret_paths:
            secret_path.write_text(
                json.dumps(secret_payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        log_event(name, "wallet_register", "info", f"saved secrets to {secret_path}")

    log_event(name, "wallet", "done")
    await notifier.wallet_done(
        name,
        wallet=wallet,
        module_order=module_order,
        attempted_modules=attempted_modules,
        failed_modules=failed_modules,
    )


async def worker(
    *,
    queue: "asyncio.Queue[dict[str, Any] | None]",
    semaphore: asyncio.Semaphore,
    settings: Settings,
    notifier: TelegramNotifier,
    twitter_reserve_pool: TwitterReservePool | None = None,
) -> None:
    while True:
        wallet = await queue.get()
        if wallet is None:
            queue.task_done()
            return
        async with semaphore:
            await process_wallet(
                wallet=wallet,
                settings=settings,
                notifier=notifier,
                twitter_reserve_pool=twitter_reserve_pool,
            )
        queue.task_done()
        if not queue.empty():
            await sleep_range(
                settings.delay_between_wallet_min,
                settings.delay_between_wallet_max,
            )


async def generate_database_from_settings(settings: Settings) -> list[dict[str, Any]]:
    from generate_database import generate_database
    from pydantic_manager import DBManagerConfig

    db_config = DBManagerConfig.from_project_settings(settings)
    data_dir = settings.data_dir.resolve()
    wallet_payload = load_wallet_payload_from_data_dir(data_dir, settings)
    summary = await generate_database(
        manager_config=db_config,
        wallet_payload=wallet_payload,
        settings=settings,
        project_root=Path(__file__).resolve().parent,
    )
    log_event(
        "db",
        "generate",
        "success",
        (
            f"wallets={summary.wallets_created} tasks={summary.tasks_created} "
            f"active_tasks={','.join(summary.active_tasks)} db_url={summary.database_url} "
            f"data_dir={data_dir}"
        ),
    )
    return wallet_payload


def choose_db_mode(settings: Settings) -> int:
    if settings.app_mode in {1, 2, 3}:
        return int(settings.app_mode)

    print("DB mode: [1] new database (reset) | [2] continue current database | [3] resume unfinished")
    while True:
        choice = input("Select DB mode [1/2/3] (default 2): ").strip() or "2"
        if choice in {"1", "2", "3"}:
            return int(choice)
        print("Enter 1, 2 or 3.")


def _normalize_encryption_secret(secret: str) -> str:
    normalized = str(secret or "").strip()
    if len(normalized) < 8:
        raise DataInputError("DB encryption password must contain at least 8 characters.")
    return normalized


def _prompt_db_encryption_secret(
    settings: Settings,
    *,
    for_new_database: bool,
) -> str:
    configured_secret = str(getattr(settings, "db_encryption_secret", "") or "").strip()

    if not sys.stdin.isatty():
        if configured_secret:
            return _normalize_encryption_secret(configured_secret)
        raise DataInputError(
            "DB encryption password is required in non-interactive mode "
            "(set DB_ENCRYPTION_SECRET in config.py)."
        )

    first_prompt = (
        "Enter DB encryption password (input hidden, Enter to use config value): "
    )
    entered_secret = getpass.getpass(first_prompt).strip()
    used_config_secret = False
    if not entered_secret:
        entered_secret = configured_secret
        used_config_secret = True
    entered_secret = _normalize_encryption_secret(entered_secret)

    if for_new_database and not used_config_secret:
        confirmation = getpass.getpass("Repeat DB encryption password: ").strip()
        if entered_secret != confirmation:
            raise DataInputError("DB encryption passwords do not match.")

    return entered_secret


def _settings_with_db_encryption_secret(settings: Settings, encryption_secret: str) -> Settings:
    return dataclasses.replace(settings, db_encryption_secret=_normalize_encryption_secret(encryption_secret))


async def run_wallet_runner(
    settings: Settings,
    wallets: list[dict[str, Any]] | None = None,
    *,
    shuffle_wallets_override: bool | None = None,
) -> None:
    if wallets is None:
        wallets = load_wallets(settings.wallets_file)
    _ensure_distinct_twitter_user_agents(wallets, settings)
    _validate_twitter_credentials_inputs(wallets, settings)
    await _bootstrap_random_referral_codes(
        wallets=wallets,
        settings=settings,
    )
    effective_shuffle = settings.shuffle_wallets if shuffle_wallets_override is None else bool(shuffle_wallets_override)
    wallets = shuffle_wallets(wallets, effective_shuffle)
    notifier = TelegramNotifier(
        token=settings.tg_bot_token,
        user_id=settings.tg_user_id,
        mode=settings.tg_notify_mode,
        proxy_url=settings.proxy_url,
        data_dir=settings.data_dir.resolve(),
        db_url=settings.db_url,
        total_wallets=len(wallets),
    )
    twitter_reserve_pool: TwitterReservePool | None = None
    if settings.enable_twitter:
        reserve_accounts = _load_twitter_reserve_accounts(settings.data_dir.resolve())
        _assign_missing_twitter_reserve_fields(
            reserve_accounts,
            wallets,
            settings,
            settings.data_dir.resolve(),
        )
        _validate_twitter_reserve_inputs(
            reserve_accounts=reserve_accounts,
            wallets=wallets,
            settings=settings,
        )
        twitter_reserve_pool = TwitterReservePool(reserve_accounts)
        if reserve_accounts:
            log_event("twitter", "reserve", "info", f"loaded={len(reserve_accounts)}")

    queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
    for wallet in wallets:
        await queue.put(wallet)
    for _ in range(settings.max_parallel_accounts):
        await queue.put(None)

    semaphore = asyncio.Semaphore(settings.max_parallel_accounts)
    workers = [
        asyncio.create_task(
            worker(
                queue=queue,
                semaphore=semaphore,
                settings=settings,
                notifier=notifier,
                twitter_reserve_pool=twitter_reserve_pool,
            )
        )
        for _ in range(settings.max_parallel_accounts)
    ]
    await queue.join()
    for task in workers:
        await task


async def async_main() -> None:
    settings = load_settings()
    db_mode = choose_db_mode(settings)
    encryption_secret = _prompt_db_encryption_secret(
        settings,
        for_new_database=(db_mode == 1),
    )
    runtime_settings = _settings_with_db_encryption_secret(settings, encryption_secret)

    if db_mode == 1:
        _reset_sqlite_database_file(runtime_settings)
        await generate_database_from_settings(runtime_settings)
        wallets_from_db = await _load_wallets_from_database(
            runtime_settings,
            resume_unfinished_only=False,
        )
        if not wallets_from_db:
            raise DataInputError("Database is empty after generation. Check data/wallets.txt.")
        await run_wallet_runner(
            runtime_settings,
            wallets=wallets_from_db,
        )
        return

    if db_mode == 2:
        reset_count = await _reset_database_progress(runtime_settings)
        log_event("db", "mode2", "info", f"reset_wallets={reset_count}")
        wallets_from_db = await _load_wallets_from_database(
            runtime_settings,
            resume_unfinished_only=False,
        )
        if not wallets_from_db:
            raise DataInputError("Database is empty. Use DB mode 1 to generate it first.")
        await run_wallet_runner(
            runtime_settings,
            wallets=wallets_from_db,
        )
        return

    wallets_from_db = await _load_wallets_from_database(
        runtime_settings,
        resume_unfinished_only=True,
    )
    if not wallets_from_db:
        log_event("db", "mode3", "info", "No unfinished wallets/tasks found.")
        return
    await run_wallet_runner(
        runtime_settings,
        wallets=wallets_from_db,
    )


if __name__ == "__main__":
    try:
        asyncio.run(async_main())
    except DataInputError as exc:
        logger.error(f"[input] [error] {exc}")
        sys.exit(1)
