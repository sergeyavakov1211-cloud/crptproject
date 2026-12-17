"""Сборка ProfileTask из wallets.txt и профилей AdsPower."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from eth_account import Account
from loguru import logger

from integrations.adspower import AdsPowerClient


def read_data_lines(file_path: Path) -> list[str]:
    if not file_path.exists():
        return []
    raw = file_path.read_text(encoding="utf-8-sig")
    return [line.strip() for line in raw.splitlines() if line.strip() and not line.strip().startswith("#")]


def normalize_proxy_url(proxy: str) -> str:
    cleaned = str(proxy or "").strip()
    if not cleaned or cleaned.lower() in {"-", "none", "null"}:
        return ""
    if "://" not in cleaned:
        return f"http://{cleaned}"
    return cleaned


def load_profile_ids_file(path: Path) -> list[str]:
    lines = read_data_lines(path)
    return [line for line in lines if line]


async def fetch_adspower_profile_ids(client: AdsPowerClient) -> list[str]:
    all_items: list[dict[str, Any]] = []
    page = 1
    while True:
        batch = await client.list_profiles(page=page, page_size=100)
        if not batch:
            break
        all_items.extend(batch)
        if len(batch) < 100:
            break
        page += 1

    def _sort_key(item: dict[str, Any]) -> tuple[int, str]:
        serial_raw = str(item.get("serial_number") or item.get("serialNumber") or "").strip()
        try:
            serial = int(serial_raw)
        except ValueError:
            serial = 10**9
        user_id = str(item.get("user_id") or item.get("userId") or "").strip()
        return serial, user_id

    all_items.sort(key=_sort_key)
    profile_ids = [
        str(item.get("user_id") or item.get("userId") or "").strip()
        for item in all_items
        if str(item.get("user_id") or item.get("userId") or "").strip()
    ]
    logger.info("Fetched {} AdsPower profile ids from API", len(profile_ids))
    return profile_ids


def derive_evm_address(private_key: str) -> str:
    account = Account.from_key(private_key)
    return account.address.lower()


def build_profile_tasks_from_wallets(
    wallets: list[dict[str, Any]],
    profile_ids: list[str],
    *,
    default_claim_rule_id: str,
    default_referral_code: str,
    require_profile_id: bool = True,
) -> list[dict[str, Any]]:
    """Возвращает список dict, готовых для ProfileTask."""
    tasks: list[dict[str, Any]] = []
    for index, wallet in enumerate(wallets):
        private_key = str(wallet.get("private_key") or "").strip()
        if not private_key:
            logger.warning("wallets.txt line {}: private_key is empty, skipped", index + 1)
            continue

        profile_id = str(
            wallet.get("profile_id")
            or wallet.get("adspower_profile_id")
            or wallet.get("adspower_id")
            or ""
        ).strip()
        if not profile_id and index < len(profile_ids):
            profile_id = profile_ids[index]

        if require_profile_id and not profile_id:
            logger.warning(
                "wallets.txt line {}: no AdsPower profile_id (index {}), skipped",
                index + 1,
                index + 1,
            )
            continue

        evm_address = str(wallet.get("evm_address") or "").strip().lower()
        if not evm_address:
            try:
                evm_address = derive_evm_address(private_key)
            except Exception:  # noqa: BLE001
                evm_address = ""

        name = str(wallet.get("name") or "").strip()
        if not name:
            name = evm_address or f"wallet-{index + 1}"

        proxy = normalize_proxy_url(str(wallet.get("proxy") or ""))
        claim_rule_id = str(wallet.get("claim_rule_id") or default_claim_rule_id).strip()
        referral_code = str(wallet.get("referral_code") or default_referral_code).strip()

        tasks.append(
            {
                "profile_id": profile_id,
                "name": name,
                "private_key": private_key,
                "proxy": proxy,
                "claim_rule_id": claim_rule_id,
                "referral_code": referral_code,
                "enabled": True,
                "wallet_index": index + 1,
                "evm_address": evm_address,
            }
        )
    return tasks


def wallet_tasks_to_profile_tasks(task_dicts: list[dict[str, Any]], profile_task_cls: type) -> list[Any]:
    return [
        profile_task_cls(
            profile_id=str(item.get("profile_id") or ""),
            name=str(item.get("name") or ""),
            private_key=str(item.get("private_key") or ""),
            proxy=str(item.get("proxy") or ""),
            claim_rule_id=str(item.get("claim_rule_id") or ""),
            referral_code=str(item.get("referral_code") or ""),
            enabled=bool(item.get("enabled", True)),
            extra={
                k: v
                for k, v in item.items()
                if k
                not in {
                    "profile_id",
                    "name",
                    "private_key",
                    "proxy",
                    "claim_rule_id",
                    "referral_code",
                    "enabled",
                }
            },
        )
        for item in task_dicts
    ]
