import json
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse
from urllib.parse import urlencode

from eth_account import Account
from eth_account.messages import encode_defunct

from utils.http import HttpClient

REWARDS_BASE_URL = "https://rewards.canopynetwork.org"


class LoginError(Exception):
    pass


def _build_siwe_text(message: dict[str, Any]) -> str:
    return (
        f"{message['domain']} wants you to sign in with your Ethereum account:\n"
        f"{message['address']}\n\n"
        f"{message['statement']}\n\n"
        f"URI: {message['uri']}\n"
        f"Version: {message['version']}\n"
        f"Chain ID: {message['chainId']}\n"
        f"Nonce: {message['nonce']}\n"
        f"Issued At: {message['issuedAt']}"
    )


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _first_non_empty(*values: Any) -> str:
    for value in values:
        normalized = str(value or "").strip()
        if normalized:
            return normalized
    return ""


async def run_login(
    *,
    http: HttpClient,
    private_key: str,
    referral_code: str,
    user_agent_referer: str,
    rewards_base_url: str = REWARDS_BASE_URL,
) -> dict[str, Any]:
    normalized_base_url = str(rewards_base_url).strip().rstrip("/")
    if not normalized_base_url:
        normalized_base_url = REWARDS_BASE_URL
    rewards_domain = urlparse(normalized_base_url).netloc or "rewards.canopynetwork.org"

    session_headers = http.build_headers(
        accept="application/json",
        content_type="application/json",
        referer=user_agent_referer,
    )

    # Optional warm-up endpoints observed in HAR.
    await http.request("GET", f"{normalized_base_url}/api/auth/providers", headers=session_headers)
    csrf_response = await http.request("GET", f"{normalized_base_url}/api/auth/csrf", headers=session_headers)

    csrf_json = csrf_response.json_data or {}
    csrf_token = csrf_json.get("csrfToken")
    if not csrf_token:
        raise LoginError("csrfToken was not returned by /api/auth/csrf")

    account = Account.from_key(private_key)
    address = account.address
    message_obj = {
        "domain": rewards_domain,
        "address": address,
        "statement": "The Canopy Network Questing Platform is requesting access",
        "uri": normalized_base_url,
        "version": "1",
        "chainId": 1,
        "nonce": csrf_token,
        "issuedAt": _iso_now(),
    }
    siwe_text = _build_siwe_text(message_obj)
    signed = Account.sign_message(encode_defunct(text=siwe_text), private_key=private_key)
    signature = signed.signature.hex()
    if not signature.startswith("0x"):
        signature = f"0x{signature}"

    callback_payload = {
        "message": json.dumps(message_obj, separators=(",", ":")),
        "accessToken": signature,
        "signature": signature,
        "walletAddress": address,
        "referralCode": referral_code,
        "csrfToken": csrf_token,
        "callbackUrl": "/protected",
    }
    callback_headers = http.build_headers(
        accept="*/*",
        content_type="application/x-www-form-urlencoded",
        origin=normalized_base_url,
        referer=user_agent_referer,
        extra={"x-auth-return-redirect": "1"},
    )
    await http.request(
        "POST",
        f"{normalized_base_url}/api/auth/callback/credentials?",
        headers=callback_headers,
        data_payload=urlencode(callback_payload),
    )

    session_check = await http.request("GET", f"{normalized_base_url}/api/auth/session", headers=session_headers)
    session_json = session_check.json_data or {}
    if not isinstance(session_json, dict):
        raise LoginError("Invalid JSON returned by /api/auth/session after login")

    user_data = session_json.get("user") if isinstance(session_json.get("user"), dict) else {}
    user_id = _first_non_empty(
        user_data.get("id"),
        user_data.get("_id"),
        user_data.get("userId"),
        user_data.get("user_id"),
        user_data.get("profileId"),
        user_data.get("profile_id"),
        session_json.get("userId"),
        session_json.get("user_id"),
        session_json.get("id"),
    )
    wallet_address = _first_non_empty(
        user_data.get("walletAddress"),
        user_data.get("wallet_address"),
        user_data.get("address"),
    )
    is_authenticated = bool(user_data) or bool(str(session_json.get("expires", "")).strip())
    if not is_authenticated:
        raise LoginError("Session was not created after login (/api/auth/session has no user/expires fields)")

    return {
        "user_id": user_id,
        "wallet_address": (wallet_address or address).lower(),
        "csrf_token": csrf_token,
        "session_user": user_data,
    }
