from datetime import datetime, timezone
from typing import Any

from eth_account import Account
from eth_account.messages import encode_defunct

from utils.http import HttpClient

TESTNET_BASE_URL = "https://testnet.app.canopynetwork.org"


class TestnetAuthError(Exception):
    pass


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _build_siwe_message(address: str, nonce: str) -> str:
    return (
        "testnet.app.canopynetwork.org wants you to sign in with your Ethereum account:\n"
        f"{address}\n\n"
        "Welcome to Canopy! Please sign this message to authenticate your wallet. "
        "This is free and will not send a transaction.\n\n"
        "URI: https://testnet.app.canopynetwork.org\n"
        "Version: 1\n"
        "Chain ID: 1\n"
        f"Nonce: {nonce}\n"
        f"Issued At: {_iso_now()}"
    )


def _extract_auth_token(data: dict[str, Any]) -> str:
    direct_keys = (
        "token",
        "access_token",
        "accessToken",
        "jwt",
        "bearer_token",
        "bearerToken",
    )
    for key in direct_keys:
        value = str(data.get(key, "")).strip()
        if value:
            return value

    auth_obj = data.get("auth") if isinstance(data.get("auth"), dict) else {}
    for key in direct_keys:
        value = str(auth_obj.get(key, "")).strip()
        if value:
            return value

    return ""


async def run_testnet_auth(
    *,
    http: HttpClient,
    private_key: str,
) -> dict[str, Any]:
    account = Account.from_key(private_key)
    address = account.address

    headers = http.build_headers(
        accept="application/json",
        content_type="application/json",
        origin=TESTNET_BASE_URL,
        referer=f"{TESTNET_BASE_URL}/projects",
        with_request_id=True,
    )
    nonce_response = await http.request(
        "POST",
        f"{TESTNET_BASE_URL}/api/v1/auth/siwe/nonce/",
        headers=headers,
        json_payload={"address": address},
    )
    nonce = ((nonce_response.json_data or {}).get("data") or {}).get("nonce")
    if not nonce:
        raise TestnetAuthError("siwe nonce was not returned by /api/v1/auth/siwe/nonce/")

    siwe_message = _build_siwe_message(address, str(nonce))
    signature = Account.sign_message(encode_defunct(text=siwe_message), private_key=private_key).signature.hex()
    if not signature.startswith("0x"):
        signature = f"0x{signature}"

    verify_response = await http.request(
        "POST",
        f"{TESTNET_BASE_URL}/api/v1/auth/siwe/verify/",
        headers=headers,
        json_payload={
            "message": siwe_message,
            "signature": signature,
        },
        expected_statuses=(200, 201),
    )
    data = (verify_response.json_data or {}).get("data") or {}
    token = _extract_auth_token(data)
    user = data.get("user") if isinstance(data.get("user"), dict) else {}
    if not token:
        raise TestnetAuthError("auth token was not returned by /api/v1/auth/siwe/verify/")

    return {
        "token": token,
        "user": user,
        "wallet_address": address.lower(),
    }
