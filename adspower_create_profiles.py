"""
Массовое создание профилей AdsPower из data/wallets.txt + data/proxies.txt.

Требования:
  - AdsPower запущен, Local API Success (порт 50325)
  - Платный план с доступом к API
  - ADSPOWER_API_KEY в env (если включена авторизация)

Примеры:
  py -3 adspower_create_profiles.py --list-groups
  py -3 adspower_create_profiles.py --group-id 123456 --count 300
  py -3 adspower_create_profiles.py --group-id 123456 --from-wallets data/wallets.txt
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import sys
from pathlib import Path

from eth_account import Account
from loguru import logger

from config import load_settings
from integrations.adspower import AdsPowerClient, AdsPowerError, ProxyConfig
from integrations.wallet_profiles import normalize_proxy_url, read_data_lines
from main import DataInputError, load_wallet_payload_from_data_dir


DEFAULT_WALLETS_FILE = Path("data/wallets.txt")
DEFAULT_OUTPUT_IDS = Path("data/adspower_profile_ids.txt")
DEFAULT_OUTPUT_MAP = Path("data/adspower_profiles_map.json")
DEFAULT_ADSPOWER_API = os.getenv("ADSPOWER_API_BASE", "http://local.adspower.net:50325")
CREATE_DELAY_SEC = float(os.getenv("ADSPOWER_CREATE_DELAY_SEC", "1.1"))

CHROME_UA_POOL = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
]


def build_fingerprint_config(user_agent: str) -> dict:
    return {
        "automatic_timezone": "1",
        "language": ["en-US", "en"],
        "flash": "block",
        "fonts": ["all"],
        "webrtc": "disabled",
        "ua": user_agent,
        "canvas": "1",
        "webgl_image": "1",
        "audio": "1",
    }


def wallet_name_from_payload(wallet: dict, index: int) -> str:
    name = str(wallet.get("name") or "").strip()
    if name:
        return name[:100]
    evm = str(wallet.get("evm_address") or "").strip()
    if evm:
        return evm[:100]
    try:
        return Account.from_key(str(wallet["private_key"])).address[:100]
    except Exception:  # noqa: BLE001
        return f"canopy-{index:04d}"


async def list_groups(client: AdsPowerClient) -> None:
    groups = await client.list_groups(page=1, page_size=200)
    if not groups:
        logger.warning("No groups found. Create a group in AdsPower UI first.")
        return
    for group in groups:
        group_id = str(group.get("group_id") or group.get("id") or "")
        group_name = str(group.get("group_name") or group.get("name") or "")
        logger.info("group_id={} name={}", group_id, group_name)


async def create_profiles(
    *,
    client: AdsPowerClient,
    group_id: str,
    wallets: list[dict],
    start_index: int,
    count: int,
) -> list[dict]:
    created: list[dict] = []
    end_index = min(start_index + count, len(wallets))
    for index in range(start_index, end_index):
        wallet = wallets[index]
        private_key = str(wallet.get("private_key") or "").strip()
        if not private_key:
            logger.warning("Skip line {}: empty private_key", index + 1)
            continue

        proxy_raw = normalize_proxy_url(str(wallet.get("proxy") or ""))
        if not proxy_raw:
            logger.warning("Skip line {}: proxy is missing", index + 1)
            continue

        profile_name = wallet_name_from_payload(wallet, index + 1)
        user_agent = str(wallet.get("user_agent") or random.choice(CHROME_UA_POOL))

        payload = {
            "name": profile_name,
            "group_id": str(group_id),
            "domain_name": "testnet.app.canopynetwork.org",
            "open_urls": ["https://testnet.app.canopynetwork.org/claim"],
            "remark": f"canopy wallet #{index + 1}",
            "user_proxy_config": ProxyConfig.from_url(proxy_raw).to_adspower_payload(),
            "fingerprint_config": build_fingerprint_config(user_agent),
        }

        try:
            profile_id = await client.create_profile(payload)
            row = {
                "index": index + 1,
                "profile_id": profile_id,
                "name": profile_name,
                "evm_address": wallet_name_from_payload(wallet, index + 1),
                "proxy": proxy_raw,
            }
            created.append(row)
            logger.info("[{}/{}] Created profile {} -> {}", index + 1, len(wallets), profile_name, profile_id)
        except AdsPowerError as exc:
            logger.error("[{}] Failed to create profile {}: {}", index + 1, profile_name, exc)

        await asyncio.sleep(CREATE_DELAY_SEC)
    return created


def save_outputs(created: list[dict], output_ids: Path, output_map: Path) -> None:
    output_ids.parent.mkdir(parents=True, exist_ok=True)
    lines = [row["profile_id"] for row in created]
    output_ids.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    output_map.write_text(json.dumps(created, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("Saved {} profile ids to {}", len(lines), output_ids)
    logger.info("Saved mapping to {}", output_map)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Bulk create AdsPower profiles for Canopy wallets")
    parser.add_argument("--list-groups", action="store_true", help="Show AdsPower groups and exit")
    parser.add_argument("--group-id", default=os.getenv("ADSPOWER_GROUP_ID", ""), help="AdsPower group_id (required)")
    parser.add_argument("--from-wallets", type=Path, default=DEFAULT_WALLETS_FILE, help="wallets.txt path")
    parser.add_argument("--count", type=int, default=0, help="How many profiles to create (0 = all wallets)")
    parser.add_argument("--start-index", type=int, default=0, help="0-based wallet line to start from")
    parser.add_argument("--adspower-api", default=DEFAULT_ADSPOWER_API)
    parser.add_argument("--adspower-api-key", default=os.getenv("ADSPOWER_API_KEY", ""))
    parser.add_argument("--output-ids", type=Path, default=DEFAULT_OUTPUT_IDS)
    parser.add_argument("--output-map", type=Path, default=DEFAULT_OUTPUT_MAP)
    return parser.parse_args()


async def async_main() -> int:
    args = parse_args()
    client = AdsPowerClient(api_base=args.adspower_api, api_key=args.adspower_api_key)

    if args.list_groups:
        await list_groups(client)
        return 0

    if not str(args.group_id).strip():
        logger.error("group_id is required. Run with --list-groups or set ADSPOWER_GROUP_ID")
        return 1

    settings = load_settings()
    wallets_file: Path = args.from_wallets
    if wallets_file.resolve() == DEFAULT_WALLETS_FILE.resolve():
        wallets = load_wallet_payload_from_data_dir(Path("data"), settings)
    else:
        from main import _derive_evm_address, _parse_wallet_line

        lines = read_data_lines(wallets_file)
        if not lines:
            raise DataInputError(f"Wallet file is empty: {wallets_file}")
        wallets = []
        proxy_lines = read_data_lines(Path("data") / "proxies.txt")
        for index, line in enumerate(lines):
            wallet_payload = _parse_wallet_line(line)
            if not wallet_payload.get("evm_address"):
                derived = _derive_evm_address(str(wallet_payload["private_key"]))
                if derived:
                    wallet_payload["evm_address"] = derived
            if index < len(proxy_lines):
                proxy_line = proxy_lines[index].strip()
                if proxy_line and proxy_line not in {"-", "none", "null"}:
                    wallet_payload["proxy"] = proxy_line
            wallets.append(wallet_payload)

    if not wallets:
        logger.error("No wallets loaded from {}", wallets_file)
        return 1

    count = int(args.count) if int(args.count) > 0 else len(wallets)
    logger.info(
        "Creating up to {} profiles in group {} (start_index={}, total_wallets={})",
        count,
        args.group_id,
        args.start_index,
        len(wallets),
    )

    created = await create_profiles(
        client=client,
        group_id=str(args.group_id).strip(),
        wallets=wallets,
        start_index=max(0, int(args.start_index)),
        count=count,
    )
    if not created:
        logger.error("No profiles were created")
        return 2

    save_outputs(created, args.output_ids, args.output_map)
    logger.info("Done: created={}", len(created))
    return 0


def main() -> None:
    raise SystemExit(asyncio.run(async_main()))


if __name__ == "__main__":
    main()
