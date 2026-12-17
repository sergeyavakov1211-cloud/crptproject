import asyncio
import json
from typing import Any

from eth_abi import encode as abi_encode
from eth_account import Account
from eth_utils import keccak, to_bytes, to_checksum_address

from utils.http import HttpClient

BASE_RPC_URL = "https://mainnet.base.org"
BASE_CHAIN_ID = 8453
DEFAULT_NFT_CONTRACT = "0xf52582cffa394b1462409401176b8a73c4e6fee5"
DEFAULT_NFT_TOKEN_ID = 0
DEFAULT_NFT_QUANTITY = 1
MINT_STATUS_READY = {"minting", "readyToMint"}


class NftClaimError(Exception):
    pass


def _normalize_hex(value: str) -> str:
    text = str(value or "").strip().lower()
    if text.startswith("0x"):
        return text
    return f"0x{text}"


def _to_int_from_hex(value: Any) -> int:
    text = str(value or "").strip()
    if not text:
        return 0
    if text.startswith("0x"):
        return int(text, 16)
    return int(text)


def _selector(signature: str) -> bytes:
    return keccak(text=signature)[:4]


def _encode_balance_of(address: str, token_id: int) -> str:
    selector = _selector("balanceOf(address,uint256)")
    encoded = abi_encode(
        ["address", "uint256"],
        [to_checksum_address(address), int(token_id)],
    )
    return "0x" + (selector + encoded).hex()


def _encode_mint_with_signature(signature_payload: dict[str, Any], signature_hex: str) -> str:
    req_tuple = (
        to_checksum_address(str(signature_payload["to"])),
        to_checksum_address(str(signature_payload["royaltyRecipient"])),
        int(signature_payload["royaltyBps"]),
        to_checksum_address(str(signature_payload["primarySaleRecipient"])),
        int(signature_payload["tokenId"]),
        str(signature_payload["uri"]),
        int(signature_payload["quantity"]),
        int(signature_payload["pricePerToken"]),
        to_checksum_address(str(signature_payload["currency"])),
        int(signature_payload["validityStartTimestamp"]),
        int(signature_payload["validityEndTimestamp"]),
        to_bytes(hexstr=_normalize_hex(signature_payload["uid"])),
    )
    encoded = abi_encode(
        [
            "(address,address,uint256,address,uint256,string,uint256,uint256,address,uint128,uint128,bytes32)",
            "bytes",
        ],
        [
            req_tuple,
            to_bytes(hexstr=_normalize_hex(signature_hex)),
        ],
    )
    selector = _selector(
        "mintWithSignature((address,address,uint256,address,uint256,string,uint256,uint256,address,uint128,uint128,bytes32),bytes)"
    )
    return "0x" + (selector + encoded).hex()


async def _rpc_call(http: HttpClient, method: str, params: list[Any], request_id: int) -> Any:
    response = await http.request(
        "POST",
        BASE_RPC_URL,
        headers=http.build_headers(
            accept="application/json",
            content_type="application/json",
            origin="https://rewards.testnet.app.canopynetwork.org",
            referer="https://rewards.testnet.app.canopynetwork.org/",
        ),
        json_payload={
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": params,
        },
    )
    payload = response.json_data or {}
    if payload.get("error"):
        raise NftClaimError(f"RPC {method} failed: {payload['error']}")
    return payload.get("result")


async def _fetch_mint_status(http: HttpClient, rewards_base_url: str, status_id: str) -> dict[str, Any]:
    response = await http.request(
        "GET",
        f"{rewards_base_url}/api/minting/status/{status_id}",
        headers=http.build_headers(
            accept="application/json",
            referer=f"{rewards_base_url}/",
        ),
    )
    return response.json_data or {}


async def run_nft_claim(
    *,
    http: HttpClient,
    rewards_base_url: str,
    user_points: int,
    points_threshold: int,
    wallet_address: str,
    private_key: str,
    max_slow_gas_gwei: float,
    contract_id: str = DEFAULT_NFT_CONTRACT,
    token_id: int = DEFAULT_NFT_TOKEN_ID,
    quantity: int = DEFAULT_NFT_QUANTITY,
    poll_attempts: int = 20,
    poll_interval_sec: float = 2.0,
) -> dict[str, Any]:
    if int(user_points) <= int(points_threshold):
        return {
            "ok": False,
            "skipped": True,
            "message": f"points={user_points} <= threshold={points_threshold}",
        }

    normalized_wallet = str(wallet_address or "").strip()
    normalized_key = str(private_key or "").strip()
    if not normalized_wallet or not normalized_key:
        raise NftClaimError("wallet_address/private_key are required for nft claim.")

    normalized_contract_api = _normalize_hex(str(contract_id or "").strip()).lower()
    normalized_contract_chain = to_checksum_address(normalized_contract_api)
    request_id = 1

    gas_price_wei = _to_int_from_hex(await _rpc_call(http, "eth_gasPrice", [], request_id))
    request_id += 1
    threshold_wei = int(float(max_slow_gas_gwei) * 1_000_000_000)
    if gas_price_wei > threshold_wei:
        return {
            "ok": False,
            "skipped": True,
            "message": (
                f"slow gas too high: current={gas_price_wei / 1_000_000_000:.9f} gwei "
                f"> max={float(max_slow_gas_gwei):.9f} gwei"
            ),
            "gas_price_wei": gas_price_wei,
        }

    token_gate = await http.request(
        "GET",
        (
            f"{rewards_base_url}/api/minting/token_gate"
            f"?walletAddress={normalized_wallet}&contractId={normalized_contract_api}"
        ),
        headers=http.build_headers(
            accept="application/json",
            referer=f"{rewards_base_url}/",
        ),
    )
    token_gate_payload = token_gate.json_data or {}
    if token_gate_payload.get("eligible") is False:
        return {
            "ok": False,
            "skipped": True,
            "message": str(token_gate_payload.get("message") or "wallet is not eligible for NFT mint"),
            "token_gate": token_gate_payload,
        }

    balance_call_data = _encode_balance_of(normalized_wallet, int(token_id))
    current_balance_hex = await _rpc_call(
        http,
        "eth_call",
        [{"to": normalized_contract_chain, "data": balance_call_data}, "latest"],
        request_id,
    )
    request_id += 1
    current_balance = _to_int_from_hex(current_balance_hex)
    if current_balance >= int(quantity):
        return {
            "ok": False,
            "skipped": True,
            "message": f"already minted token_id={token_id} balance={current_balance}",
            "current_balance": current_balance,
        }

    mint_start = await http.request(
        "POST",
        f"{rewards_base_url}/api/minting/contracts/mint",
        headers=http.build_headers(
            accept="application/json",
            content_type="application/json",
            origin=rewards_base_url,
            referer=f"{rewards_base_url}/",
        ),
        json_payload={
            "quantity": int(quantity),
            "contractId": normalized_contract_api,
            "walletAddress": normalized_wallet,
        },
        expected_statuses=(200, 202, 400),
    )
    mint_start_payload = mint_start.json_data or {}
    if mint_start.status not in {200, 202}:
        error_message = str(
            mint_start_payload.get("error")
            or mint_start_payload.get("errorMessage")
            or mint_start.text[:300]
        )
        if "no snag minting asset found" in error_message.lower():
            return {
                "ok": False,
                "skipped": True,
                "message": (
                    f"{error_message}; contract_id={normalized_contract_api}"
                ),
            }
        raise NftClaimError(f"mint start failed: {error_message}")

    status_id = str(mint_start_payload.get("mintingContractAssetMintStatusId") or "").strip()
    if not status_id:
        pending_message = " ".join(
            str(mint_start_payload.get(key) or "").strip()
            for key in ("title", "message")
            if mint_start_payload.get(key)
        ).strip()
        if "still processing" in pending_message.lower():
            return {
                "ok": False,
                "skipped": True,
                "message": pending_message,
            }
        raise NftClaimError(f"mint start did not return status id: {mint_start.text[:300]}")

    signature_payload: dict[str, Any] = {}
    signature_hex = ""
    for _ in range(max(int(poll_attempts), 1)):
        status_payload = await _fetch_mint_status(http, rewards_base_url, status_id)
        status_text = str(status_payload.get("status") or "").strip()
        signature_raw = status_payload.get("signature")
        if signature_raw:
            parsed_signature = json.loads(signature_raw) if isinstance(signature_raw, str) else signature_raw
            if isinstance(parsed_signature, dict):
                signature_payload = parsed_signature.get("payload") or {}
                signature_hex = str(parsed_signature.get("signature") or "").strip()
                if signature_payload and signature_hex:
                    break
        if status_text and status_text.lower() not in {s.lower() for s in MINT_STATUS_READY}:
            if status_text.lower() in {"failed", "rejected", "error", "cancelled"}:
                raise NftClaimError(
                    f"mint status failed: status={status_text} "
                    f"error={status_payload.get('errorCode')}:{status_payload.get('errorMessage')}"
                )
        await asyncio.sleep(max(poll_interval_sec, 0.2))

    if not signature_payload or not signature_hex:
        raise NftClaimError("mint signature was not generated in time.")

    mint_data = _encode_mint_with_signature(signature_payload, signature_hex)
    nonce_hex = await _rpc_call(http, "eth_getTransactionCount", [normalized_wallet, "pending"], request_id)
    request_id += 1
    nonce = _to_int_from_hex(nonce_hex)

    gas_limit_hex = await _rpc_call(
        http,
        "eth_estimateGas",
        [
            {
                "from": normalized_wallet,
                "to": normalized_contract_chain,
                "data": mint_data,
                "value": hex(0),
            }
        ],
        request_id,
    )
    request_id += 1
    gas_limit = int(_to_int_from_hex(gas_limit_hex) * 1.25)
    if gas_limit <= 0:
        gas_limit = 220_000

    max_priority_fee = min(1_000_000, max(100_000, gas_price_wei // 10))
    max_fee = max(gas_price_wei + max_priority_fee, gas_price_wei)

    tx = {
        "type": 2,
        "chainId": BASE_CHAIN_ID,
        "nonce": nonce,
        "to": normalized_contract_chain,
        "value": 0,
        "data": mint_data,
        "gas": gas_limit,
        "maxPriorityFeePerGas": max_priority_fee,
        "maxFeePerGas": max_fee,
    }

    signed = Account.sign_transaction(tx, normalized_key)
    raw_hex = "0x" + signed.raw_transaction.hex()
    tx_hash = await _rpc_call(http, "eth_sendRawTransaction", [raw_hex], request_id)
    request_id += 1
    tx_hash = _normalize_hex(str(tx_hash))

    await http.request(
        "POST",
        f"{rewards_base_url}/api/minting/status/{status_id}",
        headers=http.build_headers(
            accept="application/json",
            content_type="application/json",
            origin=rewards_base_url,
            referer=f"{rewards_base_url}/",
        ),
        json_payload={"status": "minted", "txHash": tx_hash},
    )

    return {
        "ok": True,
        "status_id": status_id,
        "tx_hash": tx_hash,
        "gas_price_wei": gas_price_wei,
        "max_fee_per_gas": max_fee,
        "max_priority_fee_per_gas": max_priority_fee,
    }
