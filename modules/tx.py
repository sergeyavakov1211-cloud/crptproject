import copy
import time
from typing import Any

from utils.http import HttpClient

TESTNET_BASE_URL = "https://testnet.app.canopynetwork.org"


class TxError(Exception):
    pass


async def fetch_chain_height(http: HttpClient, chain_id: int) -> int:
    headers = http.build_headers(
        accept="application/json",
        referer=f"{TESTNET_BASE_URL}/trade",
        with_request_id=True,
    )
    response = await http.request(
        "GET",
        f"{TESTNET_BASE_URL}/api/v1/chains/{chain_id}/height/",
        headers=headers,
    )
    data = (response.json_data or {}).get("data") or {}
    height = data.get("height")
    if not isinstance(height, int):
        raise TxError(f"Invalid chain height response: {response.text[:200]}")
    return height


def build_raw_transaction_from_template(template: dict[str, Any], created_height: int) -> dict[str, Any]:
    raw_tx = copy.deepcopy(template)
    raw_tx.setdefault("time", int(time.time() * 1_000_000))
    raw_tx.setdefault("createdHeight", created_height)
    if "signature" not in raw_tx:
        raise TxError("raw_transaction template must include pre-signed signature block.")
    return raw_tx


async def send_raw_transaction(
    *,
    http: HttpClient,
    raw_transaction: dict[str, Any],
    referer: str = f"{TESTNET_BASE_URL}/trade",
    auth_token: str | None = None,
) -> dict[str, Any]:
    normalized_auth_token = str(auth_token or "").strip()
    headers = http.build_headers(
        accept="application/json",
        content_type="application/json",
        origin=TESTNET_BASE_URL,
        referer=referer,
        with_request_id=True,
        extra=(
            {"Authorization": f"Bearer {normalized_auth_token}"}
            if normalized_auth_token
            else None
        ),
    )
    response = await http.request(
        "POST",
        f"{TESTNET_BASE_URL}/api/v1/wallet/transactions/send-raw",
        headers=headers,
        json_payload={"raw_transaction": raw_transaction},
    )
    data = (response.json_data or {}).get("data") or {}
    tx_hash = data.get("transaction_hash")
    if not tx_hash:
        raise TxError(f"send-raw did not return transaction_hash: {response.text[:200]}")
    return data
