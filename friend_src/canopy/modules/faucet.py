import asyncio
import re
from typing import Any

from utils.http import HttpClient, HttpRequestError, HttpResponseData
from utils.randomizer import sleep_range

TESTNET_BASE_URL = "https://testnet.app.canopynetwork.org"
FAUCET_RETRYABLE_HTTP_STATUSES = {429, 500, 502, 503, 504, 522, 524}
FAUCET_ENDPOINT_MAX_ATTEMPTS = 4
FAUCET_RETRY_BASE_DELAY_SEC = 2.0
FAUCET_RETRY_MAX_DELAY_SEC = 12.0


class FaucetError(Exception):
    pass


def _extract_http_status_from_error(exc: Exception) -> int | None:
    matched = re.search(r"\bstatus\s+(\d{3})\b", str(exc or ""), flags=re.IGNORECASE)
    if not matched:
        return None
    try:
        return int(matched.group(1))
    except (TypeError, ValueError):
        return None


def _is_retryable_faucet_request_error(exc: Exception) -> bool:
    if isinstance(exc, HttpRequestError):
        status = _extract_http_status_from_error(exc)
        if status in FAUCET_RETRYABLE_HTTP_STATUSES:
            return True
        text = str(exc).lower()
        if "transport error" in text:
            return True
    return False


async def _request_faucet_with_retry(
    *,
    http: HttpClient,
    method: str,
    url: str,
    headers: dict[str, str],
    json_payload: dict[str, Any],
) -> HttpResponseData:
    last_exc: Exception | None = None
    for attempt in range(1, FAUCET_ENDPOINT_MAX_ATTEMPTS + 1):
        try:
            return await http.request(
                method,
                url,
                headers=headers,
                json_payload=json_payload,
            )
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt >= FAUCET_ENDPOINT_MAX_ATTEMPTS or not _is_retryable_faucet_request_error(exc):
                break
            backoff = min(
                FAUCET_RETRY_BASE_DELAY_SEC * (2 ** (attempt - 1)),
                FAUCET_RETRY_MAX_DELAY_SEC,
            )
            await asyncio.sleep(backoff)
    if last_exc is None:
        raise FaucetError("faucet request failed without explicit exception.")
    raise FaucetError(str(last_exc)) from last_exc


async def run_faucet(
    *,
    http: HttpClient,
    canopy_address: str,
    faucet_stagger_min: float,
    faucet_stagger_max: float,
    auth_token: str | None = None,
) -> dict[str, Any]:
    extra_headers: dict[str, str] = {}
    normalized_auth = str(auth_token or "").strip()
    if normalized_auth:
        extra_headers["Authorization"] = f"Bearer {normalized_auth}"

    headers = http.build_headers(
        accept="application/json",
        content_type="application/json",
        origin=TESTNET_BASE_URL,
        referer=f"{TESTNET_BASE_URL}/faucet",
        with_request_id=True,
        extra=extra_headers or None,
    )
    normalized_address = canopy_address.lower()
    if normalized_address.startswith("0x"):
        normalized_address = normalized_address[2:]
    payload = {"address": normalized_address}

    eligibility_response = await _request_faucet_with_retry(
        http=http,
        method="POST",
        url=f"{TESTNET_BASE_URL}/api/v1/faucet/eligible",
        headers=headers,
        json_payload=payload,
    )
    eligibility_json = eligibility_response.json_data or {}
    eligibility_data = eligibility_json.get("data") or {}
    is_eligible = bool(eligibility_data.get("eligible"))
    if not is_eligible:
        next_claim_time = eligibility_data.get("next_claim_time")
        message = "faucet is not eligible yet"
        if next_claim_time:
            message = f"{message}, next_claim_time={next_claim_time}"
        return {
            "ok": False,
            "skipped": True,
            "message": message,
            "eligible": False,
            "next_claim_time": next_claim_time,
        }

    await sleep_range(faucet_stagger_min, faucet_stagger_max)

    claim_response = await _request_faucet_with_retry(
        http=http,
        method="POST",
        url=f"{TESTNET_BASE_URL}/api/v1/faucet/claim",
        headers=headers,
        json_payload=payload,
    )
    claim_json = claim_response.json_data or {}
    claim_data = claim_json.get("data") or {}
    tx_hash = claim_data.get("transaction_hash")
    if not tx_hash:
        raise FaucetError("Faucet claim response does not include transaction_hash.")
    return {
        "eligible": True,
        "transaction_hash": tx_hash,
        "amount_cnpy": claim_data.get("amount_cnpy"),
        "address": claim_data.get("address"),
    }
