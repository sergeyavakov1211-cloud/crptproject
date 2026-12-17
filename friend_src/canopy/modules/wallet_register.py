import hashlib
import os
import random
import string
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from modules.launchpad import encrypt_wallet_private_key_for_export
from utils.http import HttpClient

TESTNET_BASE_URL = "https://testnet.app.canopynetwork.org"


class WalletRegisterError(Exception):
    pass


def generate_wallet_password(
    *,
    length: int = 8,
    symbols: str = "!в„–;%?*",
) -> str:
    if length < 3:
        raise WalletRegisterError("Password length must be at least 3.")
    if not symbols:
        raise WalletRegisterError("Password symbols set must not be empty.")

    uppercase = random.choice(string.ascii_uppercase)
    lowercase = random.choice(string.ascii_lowercase)
    special = random.choice(symbols)
    pool = string.ascii_letters + string.digits + symbols
    rest = [random.choice(pool) for _ in range(length - 3)]
    chars = [uppercase, lowercase, special, *rest]
    random.shuffle(chars)
    return "".join(chars)


def _derive_canopy_address(public_key_raw: bytes) -> str:
    return hashlib.sha256(public_key_raw).hexdigest()[:40]


def build_wallet_import_payload(
    *,
    password: str,
    key_nickname: str,
) -> tuple[dict[str, Any], dict[str, str]]:
    private_seed = os.urandom(32)
    private_key = ed25519.Ed25519PrivateKey.from_private_bytes(private_seed)
    public_raw = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    salt = os.urandom(16)
    encrypted = encrypt_wallet_private_key_for_export(
        private_key_seed=private_seed,
        password=password,
        salt=salt,
    )
    key_address = _derive_canopy_address(public_raw)
    key_data = {
        "publicKey": public_raw.hex(),
        "salt": salt.hex(),
        "encrypted": encrypted.hex(),
        "keyAddress": key_address,
        "keyNickname": key_nickname,
    }
    payload = {"addressMap": {key_address: key_data}}
    meta = {
        "canopy_address": key_address,
        "public_key": key_data["publicKey"],
        "salt": key_data["salt"],
        "encrypted": key_data["encrypted"],
        "password": password,
    }
    return payload, meta


async def run_wallet_register(
    *,
    http: HttpClient,
    key_nickname: str,
    auth_token: str | None = None,
    wallet_password: str | None = None,
    password_length: int = 8,
    password_symbols: str = "!в„–;%?*",
) -> dict[str, Any]:
    normalized_password = str(wallet_password or "").strip()
    if normalized_password:
        password = normalized_password
    else:
        password = generate_wallet_password(length=password_length, symbols=password_symbols)
    payload, meta = build_wallet_import_payload(
        password=password,
        key_nickname=key_nickname,
    )

    extra_headers: dict[str, str] = {}
    normalized_auth = str(auth_token or "").strip()
    if normalized_auth:
        extra_headers["Authorization"] = f"Bearer {normalized_auth}"

    headers = http.build_headers(
        accept="application/json",
        content_type="application/json",
        origin=TESTNET_BASE_URL,
        referer=f"{TESTNET_BASE_URL}/projects",
        with_request_id=True,
        extra=extra_headers or None,
    )
    response = await http.request(
        "POST",
        f"{TESTNET_BASE_URL}/api/v1/wallet/import",
        headers=headers,
        json_payload=payload,
        expected_statuses=(200, 201),
    )
    data = (response.json_data or {}).get("data") or {}
    results = data.get("results") or []
    first = results[0] if results else {}
    if not first or not bool(first.get("success")):
        raise WalletRegisterError(f"wallet import failed: {first or data}")

    return {
        "ok": True,
        "canopy_address": meta["canopy_address"],
        "wallet_password": meta["password"],
        "wallet_import": first,
        "wallet_crypto": {
            "public_key": meta["public_key"],
            "salt": meta["salt"],
            "encrypted": meta["encrypted"],
        },
    }
