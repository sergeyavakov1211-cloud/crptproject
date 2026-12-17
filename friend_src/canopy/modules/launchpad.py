import asyncio
import random
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence
from urllib.parse import quote

from argon2.low_level import Type as Argon2Type
from argon2.low_level import hash_secret_raw
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from modules.tx import fetch_chain_height, send_raw_transaction
from utils.http import HttpClient

TESTNET_BASE_URL = "https://testnet.app.canopynetwork.org"
CNPY_CHAIN_ID = 1
CNPY_NETWORK_ID = 1
DEFAULT_SEND_FEE = 10_000
MIN_BUY_CNPY_AMOUNT = 10_000
BUY_FEE_BUFFER_CNPY = 20_000
BALANCE_WAIT_POLLS = 8
BALANCE_WAIT_SEC = 5.0
TX_HISTORY_LOOKBACK_DAYS = 3
TX_HISTORY_POLL_ATTEMPTS = 4
TX_HISTORY_POLL_INTERVAL_SEC = 1.5
TX_HISTORY_EVENT_SKEW_SEC = 20
CHAIN_TX_POLL_ATTEMPTS = 4
CHAIN_TX_POLL_INTERVAL_SEC = 1.5
LAUNCHPAD_TOKEN_PAGES = 2
LAUNCHPAD_MAX_CANDIDATE_ATTEMPTS = 12
MAX_BUY_EVIDENCE_FAILURES = 3
ENABLE_LEGACY_BUY_ENDPOINT_FALLBACK = False


class LaunchpadError(Exception):
    pass


def _error_text(exc: Exception | str) -> str:
    return str(exc or "")


def _is_invalid_wallet_password_error(exc: Exception | str) -> bool:
    return "invalid wallet password" in _error_text(exc).lower()


def _is_wallet_already_exists_error(exc: Exception | str) -> bool:
    text = _error_text(exc).lower()
    return "wallet with address already exists" in text


def _is_pool_filled_error(exc: Exception | str) -> bool:
    return "amount exceeds available tokens in pool" in _error_text(exc).lower()


def _is_amount_too_small_error(exc: Exception | str) -> bool:
    return "amount too small to cover fees" in _error_text(exc).lower()


def _is_failed_execute_buy_error(exc: Exception | str) -> bool:
    return "failed to execute buy transaction" in _error_text(exc).lower()


def _to_int(value: Any) -> int | None:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _to_float(value: Any) -> float | None:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return None


def _positive_int_text(value: Any) -> str | None:
    parsed = _to_int(value)
    if parsed is None or parsed <= 0:
        return None
    return str(parsed)


def _resolve_buy_cnpy_range(
    *,
    buy_cnpy_amount: int,
    buy_cnpy_amount_range: Sequence[int] | None,
    max_affordable_buy_amount: int,
) -> tuple[int, int]:
    configured_max = max(int(buy_cnpy_amount), MIN_BUY_CNPY_AMOUNT)
    configured_min = MIN_BUY_CNPY_AMOUNT
    parsed_range_values: list[int] = []
    for raw_value in buy_cnpy_amount_range or []:
        parsed = _to_int(raw_value)
        if parsed is None or parsed <= 0:
            continue
        parsed_range_values.append(parsed)
        if len(parsed_range_values) >= 2:
            break
    if parsed_range_values:
        configured_min = min(parsed_range_values)
        configured_max = max(parsed_range_values)
    configured_min = max(configured_min, MIN_BUY_CNPY_AMOUNT)
    configured_max = max(configured_max, configured_min)
    configured_max = min(configured_max, int(max_affordable_buy_amount))
    configured_min = min(configured_min, configured_max)
    return int(configured_min), int(configured_max)


def _resolve_sell_percent_range(sell_percent_range: Sequence[float] | None) -> tuple[float, float]:
    parsed_range_values: list[float] = []
    for raw_value in sell_percent_range or []:
        parsed = _to_float(raw_value)
        if parsed is None:
            continue
        parsed_range_values.append(parsed)
        if len(parsed_range_values) >= 2:
            break
    if not parsed_range_values:
        return 100.0, 100.0
    minimum = min(parsed_range_values)
    maximum = max(parsed_range_values)
    minimum = max(1.0, min(100.0, float(minimum)))
    maximum = max(1.0, min(100.0, float(maximum)))
    if maximum < minimum:
        maximum = minimum
    return minimum, maximum


def _pick_sell_token_amount(
    *,
    token_balance: int,
    sell_percent_min: float,
    sell_percent_max: float,
) -> tuple[int, float]:
    if token_balance <= 0:
        return 0, 0.0
    if sell_percent_max <= sell_percent_min:
        percent = float(sell_percent_min)
    else:
        percent = random.uniform(float(sell_percent_min), float(sell_percent_max))
    token_amount = int(int(token_balance) * (percent / 100.0))
    if token_amount <= 0:
        token_amount = 1
    if token_amount > token_balance:
        token_amount = int(token_balance)
    return int(token_amount), round(percent, 2)


def _format_utc_timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_utc_timestamp(value: Any) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    normalized = raw
    if normalized.endswith("Z"):
        normalized = f"{normalized[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _normalize_tx_hash(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text.startswith("0x"):
        text = text[2:]
    if len(text) != 64:
        return ""
    if any(ch not in "0123456789abcdef" for ch in text):
        return ""
    return text


def _normalize_canopy_address(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text.startswith("0x"):
        text = text[2:]
    if len(text) != 40:
        return ""
    if any(ch not in "0123456789abcdef" for ch in text):
        return ""
    return text


def _encode_varint(value: int) -> bytes:
    if value < 0:
        raise LaunchpadError(f"protobuf varint must be non-negative, got {value}")
    buffer = bytearray()
    number = int(value)
    while number >= 0x80:
        buffer.append((number & 0x7F) | 0x80)
        number >>= 7
    buffer.append(number)
    return bytes(buffer)


def _pb_field_varint(field_number: int, value: int) -> bytes:
    key = (int(field_number) << 3) | 0
    return _encode_varint(key) + _encode_varint(int(value))


def _pb_field_bytes(field_number: int, value: bytes) -> bytes:
    key = (int(field_number) << 3) | 2
    payload = bytes(value)
    return _encode_varint(key) + _encode_varint(len(payload)) + payload


def _pb_field_string(field_number: int, value: str) -> bytes:
    return _pb_field_bytes(field_number, str(value).encode("utf-8"))


def _build_message_send_protobuf(
    *,
    from_address: str,
    to_address: str,
    amount: int,
) -> bytes:
    normalized_from = _normalize_canopy_address(from_address)
    normalized_to = _normalize_canopy_address(to_address)
    if not normalized_from:
        raise LaunchpadError(f"invalid fromAddress for send message: {from_address}")
    if not normalized_to:
        raise LaunchpadError(f"invalid toAddress for send message: {to_address}")
    amount_int = int(amount)
    if amount_int <= 0:
        raise LaunchpadError(f"invalid amount for send message: {amount}")

    return b"".join(
        (
            _pb_field_bytes(1, bytes.fromhex(normalized_from)),
            _pb_field_bytes(2, bytes.fromhex(normalized_to)),
            _pb_field_varint(3, amount_int),
        )
    )


def _build_any_protobuf(*, type_url: str, value: bytes) -> bytes:
    return b"".join(
        (
            _pb_field_string(1, type_url),
            _pb_field_bytes(2, value),
        )
    )


def _build_send_transaction_signing_bytes(
    *,
    from_address: str,
    to_address: str,
    amount: int,
    created_height: int,
    fee: int,
    memo: str,
    network_id: int = CNPY_NETWORK_ID,
    chain_id: int = CNPY_CHAIN_ID,
    tx_time_usec: int | None = None,
) -> tuple[bytes, int]:
    message_send = _build_message_send_protobuf(
        from_address=from_address,
        to_address=to_address,
        amount=amount,
    )
    wrapped_msg = _build_any_protobuf(
        type_url="type.googleapis.com/types.MessageSend",
        value=message_send,
    )

    resolved_time_usec = int(tx_time_usec) if tx_time_usec is not None else int(time.time() * 1_000_000)
    tx_fields: list[bytes] = [
        _pb_field_string(1, "send"),
        _pb_field_bytes(2, wrapped_msg),
        _pb_field_varint(4, int(created_height)),
        _pb_field_varint(5, resolved_time_usec),
        _pb_field_varint(6, int(fee)),
    ]
    normalized_memo = str(memo or "").strip()
    if normalized_memo:
        tx_fields.append(_pb_field_string(7, normalized_memo))
    tx_fields.extend(
        (
            _pb_field_varint(8, int(network_id)),
            _pb_field_varint(9, int(chain_id)),
        )
    )
    return b"".join(tx_fields), resolved_time_usec


def _derive_wallet_key(*, password: str, salt: bytes) -> bytes:
    # Match Canopy keystore KDF (Go: argon2.Key with Argon2i).
    return hash_secret_raw(
        secret=password.encode("utf-8"),
        salt=salt,
        time_cost=3,
        memory_cost=32 * 1024,
        parallelism=4,
        hash_len=32,
        type=Argon2Type.I,
    )


def _normalize_ed25519_private_seed(private_key_bytes: bytes) -> bytes:
    # Canopy exports 32-byte Ed25519 seeds; keep 64-byte compatibility just in case.
    if len(private_key_bytes) == 32:
        return bytes(private_key_bytes)
    if len(private_key_bytes) == 64:
        return bytes(private_key_bytes[:32])
    raise LaunchpadError(f"invalid decrypted private key length: {len(private_key_bytes)}")


def _decrypt_wallet_private_key(
    *,
    password: str,
    salt_hex: str,
    encrypted_hex: str,
) -> bytes:
    normalized_salt_hex = str(salt_hex or "").strip().lower()
    normalized_encrypted_hex = str(encrypted_hex or "").strip().lower()
    if not normalized_salt_hex or not normalized_encrypted_hex:
        raise LaunchpadError("wallet export key data is missing salt/encrypted values.")

    try:
        salt_bytes = bytes.fromhex(normalized_salt_hex)
        encrypted_bytes = bytes.fromhex(normalized_encrypted_hex)
    except ValueError as exc:
        raise LaunchpadError(f"invalid wallet export hex encoding: {exc}") from exc

    if len(salt_bytes) != 16:
        raise LaunchpadError(f"invalid wallet export salt length: {len(salt_bytes)}")
    if len(encrypted_bytes) <= 16:
        raise LaunchpadError("invalid wallet export encrypted payload length.")

    key = _derive_wallet_key(password=password, salt=salt_bytes)
    nonce = key[:12]
    try:
        private_key_bytes = AESGCM(key).decrypt(nonce, encrypted_bytes, None)
    except Exception as exc:  # noqa: BLE001
        raise LaunchpadError("wallet_password does not match selected canopy wallet key.") from exc
    return _normalize_ed25519_private_seed(private_key_bytes)


def encrypt_wallet_private_key_for_export(
    *,
    private_key_seed: bytes,
    password: str,
    salt: bytes,
) -> bytes:
    """Encrypt Ed25519 private seed; must match _decrypt_wallet_private_key / Canopy keystore."""
    if len(private_key_seed) != 32:
        raise LaunchpadError("canopy private key seed must be 32 bytes.")
    if len(salt) != 16:
        raise LaunchpadError("invalid wallet export salt length.")
    key = _derive_wallet_key(password=password, salt=salt)
    nonce = key[:12]
    return AESGCM(key).encrypt(nonce, private_key_seed, None)


def _derive_public_key_ed25519(private_key_bytes: bytes) -> str:
    seed = _normalize_ed25519_private_seed(private_key_bytes)
    private_key = ed25519.Ed25519PrivateKey.from_private_bytes(seed)
    public_key = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return public_key.hex()


def find_wallet_addresses_by_password(
    *,
    address_map: dict[str, Any],
    wallet_password: str,
) -> set[str]:
    normalized_password = str(wallet_password or "").strip()
    if not normalized_password:
        return set()

    matched_addresses: set[str] = set()
    for raw_address, raw_entry in (address_map or {}).items():
        normalized_address = _normalize_canopy_address(raw_address)
        if not normalized_address:
            continue
        if not isinstance(raw_entry, dict):
            continue
        encrypted_hex = str(raw_entry.get("encrypted") or "").strip()
        salt_hex = str(raw_entry.get("salt") or "").strip()
        if not encrypted_hex or not salt_hex:
            continue
        try:
            decrypted_private_key = _decrypt_wallet_private_key(
                password=normalized_password,
                salt_hex=salt_hex,
                encrypted_hex=encrypted_hex,
            )
            expected_public = _normalize_tx_hash(raw_entry.get("publicKey"))
            if expected_public:
                derived_public = _derive_public_key_ed25519(decrypted_private_key)
                if derived_public != expected_public:
                    continue
        except Exception:  # noqa: BLE001
            continue
        matched_addresses.add(normalized_address)
    return matched_addresses


def _sign_ed25519(private_key_bytes: bytes, payload: bytes) -> str:
    seed = _normalize_ed25519_private_seed(private_key_bytes)
    private_key = ed25519.Ed25519PrivateKey.from_private_bytes(seed)
    return private_key.sign(payload).hex()


def _extract_tx_hashes_from_payload(payload: Any) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()

    def add_hash(raw: Any) -> None:
        normalized = _normalize_tx_hash(raw)
        if not normalized or normalized in seen:
            return
        seen.add(normalized)
        found.append(normalized)

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            for key, nested in value.items():
                key_text = str(key).strip().lower()
                if key_text in {"hash", "tx_hash", "transaction_hash"}:
                    add_hash(nested)
                walk(nested)
            return
        if isinstance(value, list):
            for nested in value:
                walk(nested)

    walk(payload)
    return found


def _extract_raw_transaction_from_payload(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    direct = payload.get("raw_transaction")
    if isinstance(direct, dict):
        return direct
    for value in payload.values():
        if isinstance(value, dict):
            nested_direct = value.get("raw_transaction")
            if isinstance(nested_direct, dict):
                return nested_direct
    return None


def _extract_tx_hashes_from_history_items(items: Sequence[dict[str, Any]]) -> list[str]:
    hashes: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        normalized = _normalize_tx_hash(item.get("hash") or item.get("transaction_hash"))
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        hashes.append(normalized)
    return hashes


def _headers(
    http: HttpClient,
    referer: str,
    auth_token: str | None = None,
    wallet_password: str | None = None,
) -> dict[str, str]:
    extra_headers: dict[str, str] = {}
    normalized_auth = str(auth_token or "").strip()
    if normalized_auth:
        extra_headers["Authorization"] = f"Bearer {normalized_auth}"
    normalized_wallet_password = str(wallet_password or "").strip()
    if normalized_wallet_password:
        extra_headers["X-Wallet-Password"] = normalized_wallet_password
    return http.build_headers(
        accept="application/json",
        content_type="application/json",
        origin=TESTNET_BASE_URL,
        referer=referer,
        with_request_id=True,
        extra=extra_headers or None,
    )


async def fetch_launchpad_tokens(
    http: HttpClient,
    *,
    auth_token: str | None = None,
    limit: int = 100,
    page: int = 1,
) -> list[dict[str, Any]]:
    url = (
        f"{TESTNET_BASE_URL}/api/v1/chains"
        "?include=assets%2Cvirtual_pool%2Conchain"
        "&include_total=false"
        "&order_by=volume_24h"
        "&desc=true"
        f"&limit={int(limit)}"
        f"&page={int(page)}"
    )
    response = await http.request(
        "GET",
        url,
        headers=http.build_headers(
            accept="application/json",
            referer=f"{TESTNET_BASE_URL}/trade",
            with_request_id=True,
            extra=({"Authorization": f"Bearer {auth_token}"} if auth_token else None),
        ),
    )
    data = (response.json_data or {}).get("data") or []
    return [item for item in data if isinstance(item, dict)]


async def fetch_launchpad_tokens_pages(
    http: HttpClient,
    *,
    auth_token: str | None = None,
    limit: int = 100,
    pages: int = LAUNCHPAD_TOKEN_PAGES,
) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    seen_chain_ids: set[int] = set()
    total_pages = max(1, int(pages))
    for page in range(1, total_pages + 1):
        page_tokens = await fetch_launchpad_tokens(
            http,
            auth_token=auth_token,
            limit=limit,
            page=page,
        )
        if not page_tokens:
            break
        added_on_page = 0
        for token in page_tokens:
            chain_id = _to_int(token.get("id"))
            if chain_id is None:
                continue
            if chain_id in seen_chain_ids:
                continue
            seen_chain_ids.add(chain_id)
            collected.append(token)
            added_on_page += 1
        if added_on_page <= 0:
            break
    return collected


def filter_virtual_active_tokens(
    tokens: Sequence[dict[str, Any]],
    *,
    chain_ids: Sequence[int] | None = None,
    require_open_pool: bool = True,
    min_cnpy_capacity: int = MIN_BUY_CNPY_AMOUNT,
) -> list[dict[str, Any]]:
    allowed = {int(chain_id) for chain_id in chain_ids or []}
    result: list[dict[str, Any]] = []
    for token in tokens:
        chain_id = _to_int(token.get("id"))
        if chain_id is None:
            continue
        if allowed and chain_id not in allowed:
            continue
        status = str(token.get("status", "")).lower()
        if status not in {"virtual_active", "active"}:
            continue
        if require_open_pool and not has_open_virtual_pool(token):
            continue
        if require_open_pool and not has_minimum_pool_capacity(token, min_cnpy_capacity=min_cnpy_capacity):
            continue
        result.append(token)
    return result


def has_open_virtual_pool(token: dict[str, Any]) -> bool:
    virtual_pool = token.get("virtual_pool")
    if not isinstance(virtual_pool, dict):
        return False

    if bool(virtual_pool.get("graduated")):
        return False

    graduation = token.get("graduation")
    if isinstance(graduation, dict):
        completion = _to_float(graduation.get("completion_percentage"))
        if completion is not None and completion >= 100:
            return False
        cnpy_remaining = _to_int(graduation.get("cnpy_remaining"))
        if cnpy_remaining is not None and cnpy_remaining <= 0:
            return False

    token_reserve = _to_int(virtual_pool.get("token_reserve"))
    if token_reserve is not None and token_reserve <= 0:
        return False

    return True


def has_minimum_pool_capacity(
    token: dict[str, Any],
    *,
    min_cnpy_capacity: int = MIN_BUY_CNPY_AMOUNT,
) -> bool:
    graduation = token.get("graduation")
    if isinstance(graduation, dict):
        cnpy_remaining = _to_int(graduation.get("cnpy_remaining"))
        if cnpy_remaining is not None and cnpy_remaining > 0:
            return cnpy_remaining >= int(min_cnpy_capacity)
    virtual_pool = token.get("virtual_pool")
    if isinstance(virtual_pool, dict):
        sellable_tokens = _to_int(virtual_pool.get("sellable_tokens"))
        token_reserve = _to_int(virtual_pool.get("token_reserve"))
        if sellable_tokens is not None and sellable_tokens <= 0:
            return False
        if token_reserve is not None and token_reserve <= 0:
            return False
    return True


def _pool_token_reserve(token: dict[str, Any]) -> int:
    virtual_pool = token.get("virtual_pool")
    if not isinstance(virtual_pool, dict):
        return 0
    return _to_int(virtual_pool.get("token_reserve")) or 0


async def fetch_launchpad_quote(
    http: HttpClient,
    *,
    chain_id: int,
    auth_token: str | None = None,
    cnpy_amount: int | None = None,
    token_amount: int | None = None,
) -> dict[str, Any]:
    if cnpy_amount is None and token_amount is None:
        raise LaunchpadError("quote requires cnpy_amount or token_amount.")
    if cnpy_amount is not None and token_amount is not None:
        raise LaunchpadError("quote accepts only one amount input.")
    if cnpy_amount is not None:
        query = f"cnpy_amount={int(cnpy_amount)}"
    else:
        query = f"token_amount={int(token_amount or 0)}"

    response = await http.request(
        "GET",
        f"{TESTNET_BASE_URL}/api/v1/virtual-pools/{int(chain_id)}/quote?{query}",
        headers=http.build_headers(
            accept="application/json",
            referer=f"{TESTNET_BASE_URL}/chains/{int(chain_id)}",
            with_request_id=True,
            extra=({"Authorization": f"Bearer {auth_token}"} if auth_token else None),
        ),
    )
    return (response.json_data or {}).get("data") or {}


async def fetch_chain_details(
    http: HttpClient,
    *,
    chain_id: int,
    auth_token: str | None = None,
) -> dict[str, Any]:
    response = await http.request(
        "GET",
        (
            f"{TESTNET_BASE_URL}/api/v1/chains/{int(chain_id)}/"
            "?include=assets%2Cvirtual_pool%2Conchain%2Cgraduation"
        ),
        headers=http.build_headers(
            accept="application/json",
            referer=f"{TESTNET_BASE_URL}/chains/{int(chain_id)}",
            with_request_id=True,
            extra=({"Authorization": f"Bearer {auth_token}"} if auth_token else None),
        ),
    )
    return (response.json_data or {}).get("data") or {}


async def buy_launchpad_token(
    *,
    http: HttpClient,
    chain_id: int,
    wallet_address: str,
    cnpy_amount: int,
    auth_token: str | None = None,
    wallet_password: str | None = None,
) -> dict[str, Any]:
    if cnpy_amount <= 0:
        raise LaunchpadError("buy cnpy_amount must be positive.")
    response = await http.request(
        "POST",
        f"{TESTNET_BASE_URL}/api/v1/virtual-pools/{int(chain_id)}/buy",
        headers=_headers(
            http,
            f"{TESTNET_BASE_URL}/chains/{int(chain_id)}",
            auth_token,
            wallet_password,
        ),
        json_payload={
            "cnpy_amount": str(int(cnpy_amount)),
            "wallet_address": wallet_address,
        },
        expected_statuses=(200, 201),
    )
    return (response.json_data or {}).get("data") or {}


async def sell_launchpad_token(
    *,
    http: HttpClient,
    chain_id: int,
    wallet_address: str,
    token_amount: int,
    auth_token: str | None = None,
    wallet_password: str | None = None,
) -> dict[str, Any]:
    if token_amount <= 0:
        raise LaunchpadError("sell token_amount must be positive.")
    response = await http.request(
        "POST",
        f"{TESTNET_BASE_URL}/api/v1/virtual-pools/{int(chain_id)}/sell",
        headers=_headers(
            http,
            f"{TESTNET_BASE_URL}/chains/{int(chain_id)}",
            auth_token,
            wallet_password,
        ),
        json_payload={
            "token_amount": str(int(token_amount)),
            "wallet_address": wallet_address,
        },
        expected_statuses=(200, 201),
    )
    return (response.json_data or {}).get("data") or {}


async def fetch_wallet_portfolio(
    http: HttpClient,
    *,
    wallet_address: str,
    auth_token: str | None = None,
) -> dict[str, Any]:
    response = await http.request(
        "POST",
        f"{TESTNET_BASE_URL}/api/v1/wallet/portfolio/snapshot",
        headers=_headers(http, f"{TESTNET_BASE_URL}/trade", auth_token),
        json_payload={
            "addresses": [wallet_address],
            "include_watch_only": False,
        },
    )
    return (response.json_data or {}).get("data") or {}


async def fetch_wallet_export(
    http: HttpClient,
    *,
    auth_token: str | None = None,
) -> dict[str, Any]:
    response = await http.request(
        "GET",
        f"{TESTNET_BASE_URL}/api/v1/wallet/export/",
        headers=http.build_headers(
            accept="application/json",
            referer=f"{TESTNET_BASE_URL}/projects",
            with_request_id=True,
            extra=({"Authorization": f"Bearer {auth_token}"} if auth_token else None),
        ),
    )
    return (response.json_data or {}).get("data") or {}


async def fetch_wallet_transaction_history(
    http: HttpClient,
    *,
    wallet_address: str,
    auth_token: str | None = None,
    start_date: str | None = None,
    page: int = 1,
    limit: int = 25,
    sort: str = "desc",
) -> list[dict[str, Any]]:
    query_parts = [
        f"addresses={quote(str(wallet_address).strip())}",
        f"page={int(page)}",
        f"limit={int(limit)}",
        f"sort={quote(str(sort).strip() or 'desc')}",
    ]
    normalized_start_date = str(start_date or "").strip()
    if normalized_start_date:
        query_parts.insert(1, f"start_date={quote(normalized_start_date)}")
    response = await http.request(
        "GET",
        f"{TESTNET_BASE_URL}/api/v1/wallet/transactions/history?{'&'.join(query_parts)}",
        headers=http.build_headers(
            accept="application/json",
            referer=f"{TESTNET_BASE_URL}/wallet",
            with_request_id=True,
            extra=({"Authorization": f"Bearer {auth_token}"} if auth_token else None),
        ),
    )
    data = (response.json_data or {}).get("data") or {}
    transactions = data.get("transactions") or []
    return [item for item in transactions if isinstance(item, dict)]


async def fetch_wallet_transaction_status(
    http: HttpClient,
    *,
    tx_hash: str,
    chain_id: int,
    auth_token: str | None = None,
) -> dict[str, Any]:
    response = await http.request(
        "GET",
        f"{TESTNET_BASE_URL}/api/v1/wallet/transactions/{quote(str(tx_hash).strip())}/status?chain_id={int(chain_id)}",
        headers=http.build_headers(
            accept="application/json",
            referer=f"{TESTNET_BASE_URL}/wallet",
            with_request_id=True,
            extra=({"Authorization": f"Bearer {auth_token}"} if auth_token else None),
        ),
        expected_statuses=(200, 404),
    )
    if response.status == 404:
        return {}
    return (response.json_data or {}).get("data") or {}


async def fetch_chain_transactions(
    http: HttpClient,
    *,
    chain_id: int,
    auth_token: str | None = None,
    limit: int = 25,
) -> list[dict[str, Any]]:
    response = await http.request(
        "GET",
        f"{TESTNET_BASE_URL}/api/v1/chains/{int(chain_id)}/transactions/?limit={int(limit)}",
        headers=http.build_headers(
            accept="application/json",
            referer=f"{TESTNET_BASE_URL}/chains/{int(chain_id)}",
            with_request_id=True,
            extra=({"Authorization": f"Bearer {auth_token}"} if auth_token else None),
        ),
    )
    data = (response.json_data or {}).get("data") or []
    return [item for item in data if isinstance(item, dict)]


async def wait_for_chain_transaction_record(
    http: HttpClient,
    *,
    chain_id: int,
    wallet_address: str,
    auth_token: str | None = None,
    expected_trade_id: str = "",
    expected_tx_hashes: Sequence[str] | None = None,
    transaction_type: str = "",
    min_timestamp: datetime | None = None,
    polls: int = CHAIN_TX_POLL_ATTEMPTS,
    poll_interval_sec: float = CHAIN_TX_POLL_INTERVAL_SEC,
) -> dict[str, Any] | None:
    normalized_wallet = str(wallet_address).strip().lower()
    normalized_trade_id = str(expected_trade_id or "").strip().lower()
    expected_hash_set = {
        _normalize_tx_hash(tx_hash)
        for tx_hash in (expected_tx_hashes or [])
        if _normalize_tx_hash(tx_hash)
    }
    normalized_tx_type = str(transaction_type or "").strip().lower()
    min_allowed_ts: datetime | None = None
    if isinstance(min_timestamp, datetime):
        normalized_min_timestamp = min_timestamp.astimezone(timezone.utc)
        min_allowed_ts = normalized_min_timestamp - timedelta(seconds=TX_HISTORY_EVENT_SKEW_SEC)

    max_polls = max(1, int(polls))
    for poll_idx in range(max_polls):
        try:
            items = await fetch_chain_transactions(
                http,
                chain_id=chain_id,
                auth_token=auth_token,
                limit=30,
            )
        except Exception:  # noqa: BLE001
            items = []

        for item in items:
            if not isinstance(item, dict):
                continue
            item_wallet = str(item.get("wallet_address") or "").strip().lower()
            if normalized_wallet and item_wallet and item_wallet != normalized_wallet:
                continue
            item_type = str(item.get("transaction_type") or "").strip().lower()
            if normalized_tx_type and item_type and item_type != normalized_tx_type:
                continue

            if min_allowed_ts is not None:
                item_ts = _parse_utc_timestamp(item.get("updated_at") or item.get("created_at"))
                if item_ts is None or item_ts < min_allowed_ts:
                    continue

            item_id = str(item.get("id") or "").strip().lower()
            item_hash = _normalize_tx_hash(item.get("transaction_hash") or item.get("hash"))
            matches_trade = bool(normalized_trade_id and item_id == normalized_trade_id)
            matches_hash = bool(expected_hash_set and item_hash in expected_hash_set)

            if normalized_trade_id and matches_trade:
                return item
            if expected_hash_set and matches_hash:
                return item
            if not normalized_trade_id and not expected_hash_set:
                return item

        if poll_idx < max_polls - 1:
            await asyncio.sleep(float(poll_interval_sec))
    return None


async def wait_for_new_wallet_transaction_hashes(
    http: HttpClient,
    *,
    wallet_address: str,
    known_hashes: set[str],
    auth_token: str | None = None,
    start_date: str | None = None,
    min_timestamp: datetime | None = None,
    polls: int = TX_HISTORY_POLL_ATTEMPTS,
    poll_interval_sec: float = TX_HISTORY_POLL_INTERVAL_SEC,
) -> list[str]:
    normalized_wallet = str(wallet_address).strip().lower()
    max_polls = max(1, int(polls))
    min_allowed_ts: datetime | None = None
    if isinstance(min_timestamp, datetime):
        normalized_min_timestamp = min_timestamp.astimezone(timezone.utc)
        min_allowed_ts = normalized_min_timestamp - timedelta(seconds=TX_HISTORY_EVENT_SKEW_SEC)
    for poll_idx in range(max_polls):
        try:
            items = await fetch_wallet_transaction_history(
                http,
                wallet_address=normalized_wallet,
                auth_token=auth_token,
                start_date=start_date,
                limit=25,
            )
        except Exception:  # noqa: BLE001
            items = []
        new_hashes: list[str] = []
        seen_new_hashes: set[str] = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            tx_hash = _normalize_tx_hash(item.get("hash") or item.get("transaction_hash"))
            if not tx_hash or tx_hash in known_hashes or tx_hash in seen_new_hashes:
                continue
            if min_allowed_ts is not None:
                item_timestamp = _parse_utc_timestamp(item.get("timestamp"))
                if item_timestamp is None or item_timestamp < min_allowed_ts:
                    continue
            seen_new_hashes.add(tx_hash)
            new_hashes.append(tx_hash)
        if new_hashes:
            known_hashes.update(new_hashes)
            return new_hashes
        if poll_idx < max_polls - 1:
            await asyncio.sleep(float(poll_interval_sec))
    return []


async def wait_for_expected_wallet_transaction_hashes(
    http: HttpClient,
    *,
    wallet_address: str,
    expected_hashes: Sequence[str],
    auth_token: str | None = None,
    start_date: str | None = None,
    min_timestamp: datetime | None = None,
    polls: int = TX_HISTORY_POLL_ATTEMPTS,
    poll_interval_sec: float = TX_HISTORY_POLL_INTERVAL_SEC,
) -> list[str]:
    expected_set = {
        _normalize_tx_hash(tx_hash)
        for tx_hash in expected_hashes
        if _normalize_tx_hash(tx_hash)
    }
    if not expected_set:
        return []

    normalized_wallet = str(wallet_address).strip().lower()
    max_polls = max(1, int(polls))
    min_allowed_ts: datetime | None = None
    if isinstance(min_timestamp, datetime):
        normalized_min_timestamp = min_timestamp.astimezone(timezone.utc)
        min_allowed_ts = normalized_min_timestamp - timedelta(seconds=TX_HISTORY_EVENT_SKEW_SEC)

    for poll_idx in range(max_polls):
        try:
            items = await fetch_wallet_transaction_history(
                http,
                wallet_address=normalized_wallet,
                auth_token=auth_token,
                start_date=start_date,
                limit=25,
            )
        except Exception:  # noqa: BLE001
            items = []

        confirmed: set[str] = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            tx_hash = _normalize_tx_hash(item.get("hash") or item.get("transaction_hash"))
            if tx_hash not in expected_set:
                continue
            if min_allowed_ts is not None:
                item_timestamp = _parse_utc_timestamp(item.get("timestamp"))
                if item_timestamp is None or item_timestamp < min_allowed_ts:
                    continue
            confirmed.add(tx_hash)

        if confirmed:
            return list(confirmed)
        if poll_idx < max_polls - 1:
            await asyncio.sleep(float(poll_interval_sec))
    return []


async def import_wallet_from_export(
    http: HttpClient,
    *,
    wallet_address: str,
    auth_token: str | None = None,
) -> bool:
    exported = await fetch_wallet_export(http, auth_token=auth_token)
    address_map = exported.get("addressMap") if isinstance(exported, dict) else None
    if not isinstance(address_map, dict):
        return False

    normalized_wallet = str(wallet_address).strip().lower()
    key_data: dict[str, Any] | None = None
    for key, value in address_map.items():
        if str(key).strip().lower() == normalized_wallet and isinstance(value, dict):
            key_data = value
            break
    if not key_data:
        return False

    try:
        response = await http.request(
            "POST",
            f"{TESTNET_BASE_URL}/api/v1/wallet/import",
            headers=_headers(http, f"{TESTNET_BASE_URL}/projects", auth_token),
            json_payload={"addressMap": {normalized_wallet: key_data}},
            expected_statuses=(200, 201),
        )
    except Exception as exc:  # noqa: BLE001
        if _is_wallet_already_exists_error(exc):
            return True
        raise
    data = (response.json_data or {}).get("data") or {}
    results = data.get("results") or []
    first = results[0] if results else {}
    if isinstance(first, dict) and first.get("success"):
        return True
    failure_text = _error_text(first)
    if _is_wallet_already_exists_error(failure_text):
        return True
    return False


def get_wallet_token_balance(
    portfolio_snapshot: dict[str, Any],
    *,
    chain_id: int,
) -> int:
    accounts = portfolio_snapshot.get("accounts") or []
    for account in accounts:
        if not isinstance(account, dict):
            continue
        account_chain_id = _to_int(account.get("chain_id"))
        if account_chain_id != int(chain_id):
            continue
        raw_token_balance = _to_int(account.get("raw_token_balance"))
        if raw_token_balance and raw_token_balance > 0:
            return raw_token_balance
        balance = _to_int(account.get("balance"))
        if balance and balance > 0:
            return balance
    return 0


def get_wallet_cnpy_balance(portfolio_snapshot: dict[str, Any]) -> int:
    return get_wallet_token_balance(portfolio_snapshot, chain_id=1)


async def run_launchpad(
    *,
    http: HttpClient,
    wallet_address: str,
    auth_token: str | None = None,
    wallet_password: str | None = None,
    buy_cnpy_amount: int,
    buy_cnpy_amount_range: Sequence[int] | None = None,
    max_tokens_per_wallet: int,
    sell_after_buy: bool,
    sell_percent_range: Sequence[float] | None = None,
    shuffle_tokens: bool,
    chain_ids: Sequence[int] | None = None,
) -> dict[str, Any]:
    normalized_wallet = wallet_address.strip().lower()
    if not normalized_wallet:
        raise LaunchpadError("launchpad requires wallet_address.")
    normalized_wallet_password = str(wallet_password or "").strip()
    if not normalized_wallet_password:
        raise LaunchpadError("launchpad requires wallet_password.")
    if max_tokens_per_wallet <= 0:
        raise LaunchpadError("max_tokens_per_wallet must be positive.")

    history_start_date = _format_utc_timestamp(
        datetime.now(timezone.utc) - timedelta(days=TX_HISTORY_LOOKBACK_DAYS)
    )
    known_tx_hashes: set[str] = set()
    history_lookup_enabled = True
    try:
        history_items = await fetch_wallet_transaction_history(
            http,
            wallet_address=normalized_wallet,
            auth_token=auth_token,
            start_date=history_start_date,
            limit=50,
        )
        known_tx_hashes.update(_extract_tx_hashes_from_history_items(history_items))
    except Exception:  # noqa: BLE001
        history_lookup_enabled = False

    direct_buy_private_key: bytes | None = None
    direct_buy_public_key: str = ""
    direct_buy_disabled_reason = ""
    direct_buy_receiver_by_chain: dict[int, str] = {}
    exported_wallet_labels: list[str] = []

    try:
        exported_wallet_data = await fetch_wallet_export(http, auth_token=auth_token)
        address_map = exported_wallet_data.get("addressMap") if isinstance(exported_wallet_data, dict) else None
        if isinstance(address_map, dict):
            for raw_address, raw_entry in address_map.items():
                normalized_export_address = _normalize_canopy_address(raw_address)
                if not normalized_export_address:
                    continue
                nickname = ""
                if isinstance(raw_entry, dict):
                    nickname = str(
                        raw_entry.get("keyNickname")
                        or raw_entry.get("key_nickname")
                        or raw_entry.get("nickname")
                        or ""
                    ).strip()
                if nickname:
                    exported_wallet_labels.append(f"{nickname}:{normalized_export_address}")
                else:
                    exported_wallet_labels.append(normalized_export_address)
        wallet_key_data = (
            address_map.get(normalized_wallet)
            if isinstance(address_map, dict)
            else None
        )
        if isinstance(wallet_key_data, dict):
            encrypted_hex = str(wallet_key_data.get("encrypted") or "").strip()
            salt_hex = str(wallet_key_data.get("salt") or "").strip()
            expected_public = _normalize_tx_hash(wallet_key_data.get("publicKey"))
            if encrypted_hex and salt_hex:
                decrypted_private_key = _decrypt_wallet_private_key(
                    password=normalized_wallet_password,
                    salt_hex=salt_hex,
                    encrypted_hex=encrypted_hex,
                )
                derived_public_key = _derive_public_key_ed25519(decrypted_private_key)
                if expected_public and derived_public_key != expected_public:
                    raise LaunchpadError(
                        "wallet_password does not match selected canopy wallet key."
                    )
                direct_buy_private_key = decrypted_private_key
                direct_buy_public_key = derived_public_key
        else:
            direct_buy_disabled_reason = (
                f"selected canopy wallet {normalized_wallet} was not found in wallet export."
            )
    except Exception as direct_key_exc:  # noqa: BLE001
        direct_buy_disabled_reason = str(direct_key_exc)
    direct_buy_password_mismatch = (
        "wallet_password does not match selected canopy wallet key"
        in direct_buy_disabled_reason.lower()
    )
    if direct_buy_password_mismatch:
        available_wallets_hint = ", ".join(exported_wallet_labels[:8])
        if len(exported_wallet_labels) > 8:
            available_wallets_hint += ", ..."
        if not available_wallets_hint:
            available_wallets_hint = "none"
        raise LaunchpadError(
            "wallet_password does not match selected canopy wallet key. "
            f"selected_canopy_wallet={normalized_wallet}; "
            f"available_export_wallets={available_wallets_hint}. "
            "Set the correct launchpad_wallet_password for this wallet "
            "or choose another launchpad_wallet_nickname."
        )
    if direct_buy_private_key is None and not ENABLE_LEGACY_BUY_ENDPOINT_FALLBACK:
        raise LaunchpadError(
            "direct_send_raw buy is unavailable and legacy virtual-pools fallback is disabled. "
            f"reason={direct_buy_disabled_reason or 'wallet signing key is unavailable.'}"
        )

    async def execute_direct_buy_send_raw(
        *,
        token: dict[str, Any],
        chain_id: int,
        cnpy_amount: int,
        buy_quote: dict[str, Any] | None,
    ) -> dict[str, Any]:
        if not direct_buy_private_key:
            reason = direct_buy_disabled_reason or "wallet signing key is unavailable."
            raise LaunchpadError(f"direct send_raw buy is unavailable: {reason}")

        receiver_address = direct_buy_receiver_by_chain.get(int(chain_id), "")
        if not receiver_address:
            receiver_address = _normalize_canopy_address(token.get("address"))
        if not receiver_address:
            chain_details = await fetch_chain_details(
                http,
                chain_id=chain_id,
                auth_token=auth_token,
            )
            receiver_address = _normalize_canopy_address(chain_details.get("address"))
        if not receiver_address:
            raise LaunchpadError(f"chain {chain_id} has no valid receiver address for buy.")
        direct_buy_receiver_by_chain[int(chain_id)] = receiver_address

        quote_fees = (buy_quote or {}).get("fees") if isinstance(buy_quote, dict) else {}
        network_fee = _to_int((quote_fees or {}).get("network_fee")) or DEFAULT_SEND_FEE
        if network_fee <= 0:
            network_fee = DEFAULT_SEND_FEE

        token_symbol = str(token.get("token_symbol") or "").strip()
        if token_symbol:
            memo_text = f"Buy {token_symbol} tokens"
        else:
            memo_text = f"Buy chain {int(chain_id)} tokens"

        created_height = await fetch_chain_height(http, CNPY_CHAIN_ID)
        signing_bytes, tx_time_usec = _build_send_transaction_signing_bytes(
            from_address=normalized_wallet,
            to_address=receiver_address,
            amount=int(cnpy_amount),
            created_height=int(created_height),
            fee=int(network_fee),
            memo=memo_text,
            network_id=CNPY_NETWORK_ID,
            chain_id=CNPY_CHAIN_ID,
        )
        signature = _sign_ed25519(direct_buy_private_key, signing_bytes)

        raw_transaction = {
            "type": "send",
            "msg": {
                "fromAddress": normalized_wallet,
                "toAddress": receiver_address,
                "amount": int(cnpy_amount),
            },
            "time": int(tx_time_usec),
            "createdHeight": int(created_height),
            "fee": int(network_fee),
            "memo": memo_text,
            "networkID": int(CNPY_NETWORK_ID),
            "chainID": int(CNPY_CHAIN_ID),
            "signature": {
                "publicKey": direct_buy_public_key,
                "signature": signature,
            },
        }

        send_raw_result = await send_raw_transaction(
            http=http,
            raw_transaction=raw_transaction,
            referer=f"{TESTNET_BASE_URL}/chains/{int(chain_id)}",
            auth_token=auth_token,
        )
        quote_output = (buy_quote or {}).get("output") if isinstance(buy_quote, dict) else {}
        estimated_tokens = _positive_int_text((quote_output or {}).get("amount")) or ""
        return {
            "transaction_hash": str(send_raw_result.get("transaction_hash") or "").strip(),
            "operation": "buy",
            "status": str(send_raw_result.get("status") or "pending"),
            "cnpy_amount": str(int(cnpy_amount)),
            "token_amount": estimated_tokens,
            "estimated_tokens": estimated_tokens,
            "mode": "direct_send_raw",
            "send_raw": send_raw_result,
            "raw_transaction": raw_transaction,
        }

    async def ensure_tx_evidence(
        tx_payload: Any,
        *,
        min_timestamp: datetime,
        chain_id: int,
    ) -> tuple[list[str], str, str]:
        tx_hashes = _extract_tx_hashes_from_payload(tx_payload)
        tx_mode = ""
        if isinstance(tx_payload, dict):
            tx_mode = str(tx_payload.get("mode") or "").strip().lower()
        is_direct_send_raw = tx_mode == "direct_send_raw"
        if tx_hashes:
            if history_lookup_enabled:
                confirmed_from_history = await wait_for_expected_wallet_transaction_hashes(
                    http,
                    wallet_address=normalized_wallet,
                    expected_hashes=tx_hashes,
                    auth_token=auth_token,
                    start_date=history_start_date,
                    min_timestamp=min_timestamp,
                )
                if confirmed_from_history:
                    known_tx_hashes.update(confirmed_from_history)
                    return confirmed_from_history, "payload+history", ""

                status_notes: list[str] = []
                confirmed_by_status: list[str] = []
                for tx_hash in tx_hashes:
                    chain_ids_to_check: list[int] = [1]
                    if int(chain_id) not in chain_ids_to_check:
                        chain_ids_to_check.append(int(chain_id))
                    for check_chain_id in chain_ids_to_check:
                        try:
                            tx_status_data = await fetch_wallet_transaction_status(
                                http,
                                tx_hash=tx_hash,
                                chain_id=check_chain_id,
                                auth_token=auth_token,
                            )
                        except Exception as status_exc:  # noqa: BLE001
                            status_notes.append(f"{tx_hash}@{check_chain_id}=status_error:{status_exc}")
                            continue
                        if not tx_status_data:
                            status_notes.append(f"{tx_hash}@{check_chain_id}=not_found")
                            continue
                        status_text = str(tx_status_data.get("status") or "").strip().lower()
                        status_notes.append(f"{tx_hash}@{check_chain_id}={status_text or 'unknown'}")
                        if status_text in {"completed", "confirmed"}:
                            confirmed_by_status.append(tx_hash)
                            break
                        if is_direct_send_raw and status_text in {"pending", "accepted", "submitted"}:
                            confirmed_by_status.append(tx_hash)
                            break
                if confirmed_by_status:
                    unique_confirmed = list(dict.fromkeys(confirmed_by_status))
                    known_tx_hashes.update(unique_confirmed)
                    return unique_confirmed, "payload+status", ""

                try:
                    chain_tx_record = await wait_for_chain_transaction_record(
                        http,
                        chain_id=int(chain_id),
                        wallet_address=normalized_wallet,
                        auth_token=auth_token,
                        expected_tx_hashes=tx_hashes,
                        transaction_type=("send" if is_direct_send_raw else "buy"),
                        min_timestamp=min_timestamp,
                    )
                except Exception as chain_tx_exc:  # noqa: BLE001
                    chain_tx_record = None
                    status_notes.append(f"chain_tx_lookup_error:{chain_tx_exc}")
                if isinstance(chain_tx_record, dict):
                    chain_tx_hash = _normalize_tx_hash(
                        chain_tx_record.get("transaction_hash")
                        or chain_tx_record.get("hash")
                    )
                    if chain_tx_hash:
                        known_tx_hashes.add(chain_tx_hash)
                        return [chain_tx_hash], "payload+chain_transactions", ""
                    for tx_hash in tx_hashes:
                        known_tx_hashes.add(tx_hash)
                    return tx_hashes, "payload+chain_transactions", ""

                # For send-raw flow we trust backend submission hash even if indexers lag.
                if is_direct_send_raw:
                    known_tx_hashes.update(tx_hashes)
                    evidence_note = (
                        "send_raw_hash_accepted_without_index_confirmation; "
                        f"status_checks={'; '.join(status_notes) if status_notes else 'none'}"
                    )
                    return tx_hashes, "payload(send_raw_acknowledged)", evidence_note

                raw_transaction = _extract_raw_transaction_from_payload(tx_payload)
                if isinstance(raw_transaction, dict):
                    try:
                        send_raw_result = await send_raw_transaction(
                            http=http,
                            raw_transaction=raw_transaction,
                            referer=f"{TESTNET_BASE_URL}/trade",
                            auth_token=auth_token,
                        )
                        fallback_hash = _normalize_tx_hash(send_raw_result.get("transaction_hash"))
                        if fallback_hash:
                            confirmed_from_fallback = await wait_for_expected_wallet_transaction_hashes(
                                http,
                                wallet_address=normalized_wallet,
                                expected_hashes=[fallback_hash],
                                auth_token=auth_token,
                                start_date=history_start_date,
                                min_timestamp=min_timestamp,
                            )
                            if confirmed_from_fallback:
                                known_tx_hashes.update(confirmed_from_fallback)
                                return confirmed_from_fallback, "send_raw_fallback", ""
                            return [], "", (
                                f"payload_hashes_not_confirmed={','.join(tx_hashes)}; "
                                f"send_raw_hash_not_confirmed={fallback_hash}; "
                                f"status_checks={'; '.join(status_notes) if status_notes else 'none'}"
                            )
                    except Exception as fallback_exc:  # noqa: BLE001
                        return [], "", (
                            f"payload_hashes_not_confirmed={','.join(tx_hashes)}; "
                            f"send_raw_fallback_error={fallback_exc}; "
                            f"status_checks={'; '.join(status_notes) if status_notes else 'none'}"
                        )
                return [], "", (
                    f"payload_hashes_not_confirmed={','.join(tx_hashes)}; "
                    f"status_checks={'; '.join(status_notes) if status_notes else 'none'}"
                )
            return [], "", f"history_lookup_unavailable payload_hashes={','.join(tx_hashes)}"
        if not history_lookup_enabled:
            return [], "", "history_lookup_unavailable"
        history_hashes = await wait_for_new_wallet_transaction_hashes(
            http,
            wallet_address=normalized_wallet,
            known_hashes=known_tx_hashes,
            auth_token=auth_token,
            start_date=history_start_date,
            min_timestamp=min_timestamp,
        )
        if history_hashes:
            return history_hashes, "history", ""
        return [], "", "no_new_hashes_in_history"

    portfolio_snapshot = await fetch_wallet_portfolio(
        http,
        wallet_address=normalized_wallet,
        auth_token=auth_token,
    )
    existing_token_balances: dict[int, int] = {}
    existing_token_symbols: dict[int, str] = {}
    for account in portfolio_snapshot.get("accounts") or []:
        if not isinstance(account, dict):
            continue
        account_chain_id = _to_int(account.get("chain_id"))
        if account_chain_id is None or account_chain_id == 1:
            continue
        account_address = str(account.get("address") or "").strip().lower()
        if account_address and account_address != normalized_wallet:
            continue
        raw_balance = _to_int(account.get("raw_token_balance")) or _to_int(account.get("balance")) or 0
        if raw_balance <= 0:
            continue
        token_symbol = str(account.get("token_symbol") or account.get("symbol") or "").strip()
        if token_symbol:
            existing_token_symbols[account_chain_id] = token_symbol
        current = existing_token_balances.get(account_chain_id, 0)
        if raw_balance > current:
            existing_token_balances[account_chain_id] = raw_balance

    cnpy_balance = get_wallet_cnpy_balance(portfolio_snapshot)
    for _ in range(BALANCE_WAIT_POLLS):
        if cnpy_balance >= MIN_BUY_CNPY_AMOUNT + BUY_FEE_BUFFER_CNPY:
            break
        await asyncio.sleep(BALANCE_WAIT_SEC)
        portfolio_snapshot = await fetch_wallet_portfolio(
            http,
            wallet_address=normalized_wallet,
            auth_token=auth_token,
        )
        cnpy_balance = get_wallet_cnpy_balance(portfolio_snapshot)
    max_affordable_buy_amount = cnpy_balance - BUY_FEE_BUFFER_CNPY
    if max_affordable_buy_amount < MIN_BUY_CNPY_AMOUNT:
        return {
            "ok": False,
            "skipped": True,
            "message": (
                f"insufficient CNPY balance for launchpad buy: balance={cnpy_balance}, "
                f"required>={MIN_BUY_CNPY_AMOUNT + BUY_FEE_BUFFER_CNPY}. run faucet first."
            ),
            "cnpy_balance": cnpy_balance,
        }
    buy_amount_min, buy_amount_max = _resolve_buy_cnpy_range(
        buy_cnpy_amount=int(buy_cnpy_amount),
        buy_cnpy_amount_range=buy_cnpy_amount_range,
        max_affordable_buy_amount=max_affordable_buy_amount,
    )
    sell_percent_min, sell_percent_max = _resolve_sell_percent_range(sell_percent_range)

    tokens = await fetch_launchpad_tokens_pages(
        http,
        auth_token=auth_token,
        limit=100,
        pages=LAUNCHPAD_TOKEN_PAGES,
    )
    token_meta_by_chain: dict[int, dict[str, Any]] = {}
    for token in tokens:
        if not isinstance(token, dict):
            continue
        chain_id_raw = _to_int(token.get("id"))
        if chain_id_raw is None:
            continue
        if chain_id_raw not in token_meta_by_chain:
            token_meta_by_chain[chain_id_raw] = token
    candidates = filter_virtual_active_tokens(
        tokens,
        chain_ids=chain_ids,
        require_open_pool=True,
        min_cnpy_capacity=MIN_BUY_CNPY_AMOUNT,
    )
    if not candidates:
        raise LaunchpadError("no launchpad tokens found.")

    if shuffle_tokens:
        random.shuffle(candidates)
    else:
        candidates.sort(key=_pool_token_reserve, reverse=True)

    attempts: list[dict[str, Any]] = []
    successful_trades = 0
    limit = int(max_tokens_per_wallet)
    max_candidate_attempts = min(len(candidates), max(limit * LAUNCHPAD_MAX_CANDIDATE_ATTEMPTS, LAUNCHPAD_MAX_CANDIDATE_ATTEMPTS))
    failed_execute_buy_count = 0
    buy_evidence_failures = 0
    for token in candidates[:max_candidate_attempts]:
        if successful_trades >= limit:
            break

        chain_id = _to_int(token.get("id"))
        if chain_id is None:
            continue

        token_result: dict[str, Any] = {
            "chain_id": chain_id,
            "chain_name": token.get("chain_name"),
            "token_symbol": token.get("token_symbol"),
            "status": token.get("status"),
        }
        if not direct_buy_private_key and direct_buy_disabled_reason:
            token_result["buy_direct_skip"] = direct_buy_disabled_reason
        attempts.append(token_result)

        buy_trade: dict[str, Any] | None = None
        token_amount_to_sell: int = 0
        try:
            if buy_amount_max <= buy_amount_min:
                effective_buy_amount = int(buy_amount_min)
            else:
                effective_buy_amount = random.randint(int(buy_amount_min), int(buy_amount_max))
            token_result["buy_cnpy_amount_initial"] = int(effective_buy_amount)
            while True:
                try:
                    token_result["buy_quote"] = await fetch_launchpad_quote(
                        http,
                        chain_id=chain_id,
                        auth_token=auth_token,
                        cnpy_amount=effective_buy_amount,
                    )
                    token_result["buy_cnpy_amount"] = effective_buy_amount
                    break
                except Exception as quote_exc:  # noqa: BLE001
                    if not _is_pool_filled_error(quote_exc):
                        raise
                    if effective_buy_amount <= MIN_BUY_CNPY_AMOUNT:
                        raise
                    next_amount = max(MIN_BUY_CNPY_AMOUNT, effective_buy_amount // 2)
                    if next_amount == effective_buy_amount:
                        raise
                    effective_buy_amount = next_amount

            direct_buy_completed = False
            if direct_buy_private_key is not None:
                try:
                    buy_started_at = datetime.now(timezone.utc)
                    buy_trade = await execute_direct_buy_send_raw(
                        token=token,
                        chain_id=chain_id,
                        cnpy_amount=int(token_result["buy_cnpy_amount"]),
                        buy_quote=token_result.get("buy_quote")
                        if isinstance(token_result.get("buy_quote"), dict)
                        else None,
                    )
                    buy_tx_hashes, buy_tx_source, buy_tx_evidence_note = await ensure_tx_evidence(
                        buy_trade,
                        min_timestamp=buy_started_at,
                        chain_id=chain_id,
                    )
                    if not buy_tx_hashes:
                        raise LaunchpadError(
                            "buy returned no transaction evidence (hash/history). "
                            f"{buy_tx_evidence_note}".strip()
                        )
                    token_result["buy"] = buy_trade
                    token_result["buy_tx_hashes"] = buy_tx_hashes
                    token_result["buy_tx_source"] = buy_tx_source
                    token_result["buy_mode"] = "direct_send_raw"
                    successful_trades += 1
                    buy_evidence_failures = 0
                    direct_buy_completed = True
                except Exception as direct_buy_exc:  # noqa: BLE001
                    token_result["buy_direct_error"] = str(direct_buy_exc)
                    buy_trade = None

            if not direct_buy_completed:
                if direct_buy_private_key is not None and not ENABLE_LEGACY_BUY_ENDPOINT_FALLBACK:
                    direct_error = str(
                        token_result.get("buy_direct_error")
                        or "direct send_raw buy failed without details."
                    ).strip()
                    raise LaunchpadError(
                        f"direct_send_raw buy failed: {direct_error}"
                    )
                if direct_buy_private_key is None and not ENABLE_LEGACY_BUY_ENDPOINT_FALLBACK:
                    raise LaunchpadError(
                        "direct_send_raw buy is unavailable and legacy virtual-pools fallback is disabled. "
                        f"reason={direct_buy_disabled_reason or 'wallet signing key is unavailable.'}"
                    )
                buy_started_at = datetime.now(timezone.utc)
                buy_trade = await buy_launchpad_token(
                    http=http,
                    chain_id=chain_id,
                    wallet_address=normalized_wallet,
                    cnpy_amount=int(token_result["buy_cnpy_amount"]),
                    auth_token=auth_token,
                    wallet_password=normalized_wallet_password,
                )
                buy_tx_hashes, buy_tx_source, buy_tx_evidence_note = await ensure_tx_evidence(
                    buy_trade,
                    min_timestamp=buy_started_at,
                    chain_id=chain_id,
                )
                if not buy_tx_hashes:
                    raise LaunchpadError(
                        "buy returned no transaction evidence (hash/history). "
                        f"{buy_tx_evidence_note}".strip()
                    )
                token_result["buy"] = buy_trade
                token_result["buy_tx_hashes"] = buy_tx_hashes
                token_result["buy_tx_source"] = buy_tx_source
                token_result["buy_mode"] = "virtual_pools_api"
                successful_trades += 1
                buy_evidence_failures = 0
        except Exception as exc:  # noqa: BLE001
            error_message = str(exc)
            if _is_invalid_wallet_password_error(error_message):
                try:
                    was_reimported = await import_wallet_from_export(
                        http,
                        wallet_address=normalized_wallet,
                        auth_token=auth_token,
                    )
                    token_result["wallet_reimported"] = bool(was_reimported)
                    if was_reimported:
                        buy_started_at = datetime.now(timezone.utc)
                        buy_trade = await buy_launchpad_token(
                            http=http,
                            chain_id=chain_id,
                            wallet_address=normalized_wallet,
                            cnpy_amount=int(token_result["buy_cnpy_amount"]),
                            auth_token=auth_token,
                            wallet_password=normalized_wallet_password,
                        )
                        buy_tx_hashes, buy_tx_source, buy_tx_evidence_note = await ensure_tx_evidence(
                            buy_trade,
                            min_timestamp=buy_started_at,
                            chain_id=chain_id,
                        )
                        if not buy_tx_hashes:
                            raise LaunchpadError(
                                "buy returned no transaction evidence (hash/history). "
                                f"{buy_tx_evidence_note}".strip()
                            )
                        token_result["buy"] = buy_trade
                        token_result["buy_tx_hashes"] = buy_tx_hashes
                        token_result["buy_tx_source"] = buy_tx_source
                        successful_trades += 1
                        buy_evidence_failures = 0
                        error_message = ""
                except Exception as retry_exc:  # noqa: BLE001
                    error_message = str(retry_exc)

            reduced_amount_attempts: list[int] = []
            retry_amount = (
                _to_int(token_result.get("buy_cnpy_amount"))
                or _to_int(token_result.get("buy_cnpy_amount_initial"))
                or int(buy_amount_max)
            )
            while (
                error_message
                and _is_failed_execute_buy_error(error_message)
                and retry_amount > MIN_BUY_CNPY_AMOUNT
            ):
                next_amount = max(MIN_BUY_CNPY_AMOUNT, retry_amount // 2)
                if next_amount == retry_amount:
                    break
                retry_amount = next_amount
                reduced_amount_attempts.append(retry_amount)
                try:
                    token_result["buy_quote"] = await fetch_launchpad_quote(
                        http,
                        chain_id=chain_id,
                        auth_token=auth_token,
                        cnpy_amount=retry_amount,
                    )
                    token_result["buy_cnpy_amount"] = retry_amount
                    buy_started_at = datetime.now(timezone.utc)
                    buy_trade = await buy_launchpad_token(
                        http=http,
                        chain_id=chain_id,
                        wallet_address=normalized_wallet,
                        cnpy_amount=retry_amount,
                        auth_token=auth_token,
                        wallet_password=normalized_wallet_password,
                    )
                    buy_tx_hashes, buy_tx_source, buy_tx_evidence_note = await ensure_tx_evidence(
                        buy_trade,
                        min_timestamp=buy_started_at,
                        chain_id=chain_id,
                    )
                    if not buy_tx_hashes:
                        raise LaunchpadError(
                            "buy returned no transaction evidence (hash/history). "
                            f"{buy_tx_evidence_note}".strip()
                        )
                    token_result["buy"] = buy_trade
                    token_result["buy_tx_hashes"] = buy_tx_hashes
                    token_result["buy_tx_source"] = buy_tx_source
                    successful_trades += 1
                    buy_evidence_failures = 0
                    error_message = ""
                    break
                except Exception as retry_buy_exc:  # noqa: BLE001
                    error_message = str(retry_buy_exc)
                    if _is_invalid_wallet_password_error(error_message):
                        try:
                            was_reimported = await import_wallet_from_export(
                                http,
                                wallet_address=normalized_wallet,
                                auth_token=auth_token,
                            )
                            token_result["wallet_reimported"] = bool(was_reimported)
                            if was_reimported:
                                buy_started_at = datetime.now(timezone.utc)
                                buy_trade = await buy_launchpad_token(
                                    http=http,
                                    chain_id=chain_id,
                                    wallet_address=normalized_wallet,
                                    cnpy_amount=retry_amount,
                                    auth_token=auth_token,
                                    wallet_password=normalized_wallet_password,
                                )
                                buy_tx_hashes, buy_tx_source, buy_tx_evidence_note = await ensure_tx_evidence(
                                    buy_trade,
                                    min_timestamp=buy_started_at,
                                    chain_id=chain_id,
                                )
                                if not buy_tx_hashes:
                                    raise LaunchpadError(
                                        "buy returned no transaction evidence (hash/history). "
                                        f"{buy_tx_evidence_note}".strip()
                                    )
                                token_result["buy"] = buy_trade
                                token_result["buy_tx_hashes"] = buy_tx_hashes
                                token_result["buy_tx_source"] = buy_tx_source
                                successful_trades += 1
                                buy_evidence_failures = 0
                                error_message = ""
                                break
                        except Exception as reimport_exc:  # noqa: BLE001
                            error_message = str(reimport_exc)
            if reduced_amount_attempts:
                token_result["buy_reduced_amount_attempts"] = reduced_amount_attempts
            if error_message and _is_amount_too_small_error(error_message):
                token_result["skip_reason"] = "amount_too_small_to_cover_fees"
            if error_message and "direct_send_raw buy failed:" in error_message.lower():
                token_result["skip_reason"] = "direct_send_raw_failed"

            if not error_message:
                pass
            else:
                token_result["buy_error"] = error_message
                if _is_pool_filled_error(error_message):
                    token_result["skip_reason"] = "pool_is_filled"
                if "no transaction evidence" in error_message.lower():
                    if direct_buy_disabled_reason:
                        token_result["buy_direct_skip"] = direct_buy_disabled_reason
                    if "wallet_password does not match selected canopy wallet key" in direct_buy_disabled_reason.lower():
                        token_result["buy_error"] = (
                            f"{error_message}; direct_send_raw_unavailable={direct_buy_disabled_reason}"
                        )
                        token_result["skip_reason"] = "wallet_password_mismatch_for_selected_canopy_wallet"
                        break
                    buy_evidence_failures += 1
                    if buy_evidence_failures >= MAX_BUY_EVIDENCE_FAILURES:
                        token_result["skip_reason"] = "too_many_unconfirmed_buy_attempts"
                        break
                if _is_failed_execute_buy_error(error_message):
                    failed_execute_buy_count += 1
                    if failed_execute_buy_count >= 4:
                        raise LaunchpadError(
                            "multiple buy attempts failed to execute on backend. "
                            "check faucet balance and retry later."
                        )
                continue
            failed_execute_buy_count = 0

        if buy_trade:
            token_amount_to_sell = _to_int(buy_trade.get("token_amount")) or _to_int(buy_trade.get("estimated_tokens")) or 0

        if sell_after_buy:
            if token_amount_to_sell <= 0:
                snapshot = await fetch_wallet_portfolio(http, wallet_address=normalized_wallet, auth_token=auth_token)
                token_amount_to_sell = get_wallet_token_balance(snapshot, chain_id=chain_id)
                token_result["portfolio_balance_before_sell"] = token_amount_to_sell

            sell_token_amount, sell_percent = _pick_sell_token_amount(
                token_balance=int(token_amount_to_sell),
                sell_percent_min=sell_percent_min,
                sell_percent_max=sell_percent_max,
            )
            token_result["sell_token_balance"] = int(token_amount_to_sell)
            token_result["sell_percent"] = sell_percent
            token_result["sell_token_amount"] = int(sell_token_amount)
            normalized_sell_amount = _positive_int_text(sell_token_amount)
            if normalized_sell_amount:
                try:
                    token_result["sell_quote"] = await fetch_launchpad_quote(
                        http,
                        chain_id=chain_id,
                        auth_token=auth_token,
                        token_amount=int(normalized_sell_amount),
                    )
                    sell_started_at = datetime.now(timezone.utc)
                    sell_trade = await sell_launchpad_token(
                        http=http,
                        chain_id=chain_id,
                        wallet_address=normalized_wallet,
                        token_amount=int(normalized_sell_amount),
                        auth_token=auth_token,
                        wallet_password=normalized_wallet_password,
                    )
                    token_result["sell"] = sell_trade
                    sell_tx_hashes, sell_tx_source, sell_tx_evidence_note = await ensure_tx_evidence(
                        sell_trade,
                        min_timestamp=sell_started_at,
                        chain_id=chain_id,
                    )
                    if sell_tx_hashes:
                        token_result["sell_tx_hashes"] = sell_tx_hashes
                        token_result["sell_tx_source"] = sell_tx_source
                    else:
                        trade_id = str(sell_trade.get("trade_id") or "").strip()
                        chain_tx_record: dict[str, Any] | None = None
                        if trade_id:
                            chain_tx_record = await wait_for_chain_transaction_record(
                                http,
                                chain_id=chain_id,
                                wallet_address=normalized_wallet,
                                auth_token=auth_token,
                                expected_trade_id=trade_id,
                                transaction_type="sell",
                                min_timestamp=sell_started_at,
                            )
                        if isinstance(chain_tx_record, dict):
                            token_result["sell_trade_id"] = trade_id
                            chain_tx_hash = _normalize_tx_hash(
                                chain_tx_record.get("transaction_hash")
                                or chain_tx_record.get("hash")
                            )
                            if chain_tx_hash:
                                token_result["sell_tx_hashes"] = [chain_tx_hash]
                            token_result["sell_tx_source"] = "chain_transactions_trade"
                        else:
                            token_result["sell_warning"] = (
                                "sell returned no transaction evidence (hash/history)"
                                + (f": {sell_tx_evidence_note}" if sell_tx_evidence_note else "")
                            )
                except Exception as exc:  # noqa: BLE001
                    token_result["sell_error"] = str(exc)
            else:
                token_result["sell_skip"] = "token_amount is zero"

    if successful_trades <= 0 and sell_after_buy and existing_token_balances:
        allowed_chain_ids = {int(chain_id) for chain_id in chain_ids or []}
        fallback_sell_items: list[tuple[int, int]] = []
        for chain_id, balance in existing_token_balances.items():
            if allowed_chain_ids and int(chain_id) not in allowed_chain_ids:
                continue
            if int(balance) <= 0:
                continue
            fallback_sell_items.append((int(chain_id), int(balance)))
        if shuffle_tokens:
            random.shuffle(fallback_sell_items)
        else:
            fallback_sell_items.sort(key=lambda item: item[1], reverse=True)

        for chain_id, fallback_balance in fallback_sell_items:
            if successful_trades >= limit:
                break
            token_meta = token_meta_by_chain.get(chain_id, {})
            token_symbol = str(
                token_meta.get("token_symbol")
                or existing_token_symbols.get(chain_id)
                or ""
            ).strip()

            token_result: dict[str, Any] = {
                "chain_id": chain_id,
                "chain_name": token_meta.get("chain_name"),
                "token_symbol": token_symbol,
                "status": token_meta.get("status"),
                "mode": "sell_only",
                "sell_token_balance": fallback_balance,
            }
            attempts.append(token_result)

            sell_token_amount, sell_percent = _pick_sell_token_amount(
                token_balance=int(fallback_balance),
                sell_percent_min=sell_percent_min,
                sell_percent_max=sell_percent_max,
            )
            token_result["sell_percent"] = sell_percent
            token_result["sell_token_amount"] = int(sell_token_amount)
            normalized_sell_amount = _positive_int_text(sell_token_amount)
            if not normalized_sell_amount:
                token_result["sell_skip"] = "token_amount is zero"
                continue

            try:
                token_result["sell_quote"] = await fetch_launchpad_quote(
                    http,
                    chain_id=chain_id,
                    auth_token=auth_token,
                    token_amount=int(normalized_sell_amount),
                )
                sell_started_at = datetime.now(timezone.utc)
                sell_trade = await sell_launchpad_token(
                    http=http,
                    chain_id=chain_id,
                    wallet_address=normalized_wallet,
                    token_amount=int(normalized_sell_amount),
                    auth_token=auth_token,
                    wallet_password=normalized_wallet_password,
                )
                token_result["sell"] = sell_trade

                sell_tx_hashes, sell_tx_source, sell_tx_evidence_note = await ensure_tx_evidence(
                    sell_trade,
                    min_timestamp=sell_started_at,
                    chain_id=chain_id,
                )
                chain_tx_record: dict[str, Any] | None = None
                trade_id = str(sell_trade.get("trade_id") or "").strip()
                if not sell_tx_hashes and trade_id:
                    chain_tx_record = await wait_for_chain_transaction_record(
                        http,
                        chain_id=chain_id,
                        wallet_address=normalized_wallet,
                        auth_token=auth_token,
                        expected_trade_id=trade_id,
                        transaction_type="sell",
                        min_timestamp=sell_started_at,
                    )
                    if isinstance(chain_tx_record, dict):
                        chain_tx_hash = _normalize_tx_hash(
                            chain_tx_record.get("transaction_hash")
                            or chain_tx_record.get("hash")
                        )
                        if chain_tx_hash:
                            sell_tx_hashes = [chain_tx_hash]
                        sell_tx_source = "chain_transactions_trade"

                if sell_tx_hashes:
                    token_result["sell_tx_hashes"] = sell_tx_hashes
                    token_result["sell_tx_source"] = sell_tx_source or "unknown"
                    if trade_id:
                        token_result["sell_trade_id"] = trade_id
                    successful_trades += 1
                    continue

                token_result["sell_error"] = (
                    "sell returned no transaction evidence (hash/history)"
                    + (f": {sell_tx_evidence_note}" if sell_tx_evidence_note else "")
                )
            except Exception as exc:  # noqa: BLE001
                token_result["sell_error"] = str(exc)

    if successful_trades <= 0:
        last_error = next(
            (
                str(item.get("buy_error") or item.get("sell_error") or item.get("sell_warning"))
                for item in reversed(attempts)
                if item.get("buy_error") or item.get("sell_error") or item.get("sell_warning")
            ),
            "no successful launchpad trades",
        )
        raise LaunchpadError(last_error)

    transaction_hashes: list[str] = []
    seen_hashes: set[str] = set()
    for item in attempts:
        if not isinstance(item, dict):
            continue
        for field_name in ("buy_tx_hashes", "sell_tx_hashes"):
            hashes = item.get(field_name)
            if not isinstance(hashes, list):
                continue
            for tx_hash in hashes:
                normalized = _normalize_tx_hash(tx_hash)
                if not normalized or normalized in seen_hashes:
                    continue
                seen_hashes.add(normalized)
                transaction_hashes.append(normalized)

    return {
        "ok": True,
        "selected_tokens": successful_trades,
        "attempted_tokens": len(attempts),
        "buy_cnpy_amount_range": [int(buy_amount_min), int(buy_amount_max)],
        "sell_percent_range": [float(sell_percent_min), float(sell_percent_max)],
        "transaction_hashes": transaction_hashes,
        "results": attempts,
    }
