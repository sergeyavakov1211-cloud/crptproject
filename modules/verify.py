import asyncio
from typing import Any

from modules.claim import fetch_claim_status
from utils.http import HttpClient

TESTNET_BASE_URL = "https://testnet.app.canopynetwork.org"


async def verify_claim_rule(
    *,
    http: HttpClient,
    user_id: str,
    wallet_address: str,
    rule_id: str,
    referer_url: str,
    rewards_base_url: str,
) -> dict[str, Any]:
    status_data = await fetch_claim_status(
        http=http,
        user_id=user_id,
        wallet_address=wallet_address,
        completion_rule_ids=[rule_id],
        include_rank=False,
        referer_url=referer_url,
        rewards_base_url=rewards_base_url,
    )
    items = status_data.get("processing_items", [])
    match = next((item for item in items if item.get("loyaltyRuleId") == rule_id), None)
    return {
        "rule_id": rule_id,
        "status_item": match,
        "all_items": items,
    }


async def verify_transaction_status(
    *,
    http: HttpClient,
    tx_hash: str,
    chain_id: int,
    referer: str,
    poll_interval_sec: float = 5.0,
    max_polls: int = 12,
) -> dict[str, Any]:
    headers = http.build_headers(
        accept="application/json",
        referer=referer,
        with_request_id=True,
    )
    last_data: dict[str, Any] = {}
    for _ in range(max_polls):
        response = await http.request(
            "GET",
            f"{TESTNET_BASE_URL}/api/v1/wallet/transactions/{tx_hash}/status?chain_id={chain_id}",
            headers=headers,
        )
        data = (response.json_data or {}).get("data") or {}
        last_data = data
        status = str(data.get("status", "")).lower()
        if status in {"completed", "confirmed", "failed", "rejected"}:
            return data
        await asyncio.sleep(poll_interval_sec)
    return last_data
