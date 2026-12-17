"""
Массовый claim (Submit Points) для Canopy Network через AdsPower.

Установка:
  1. Python 3.11+
  2. pip install -r requirements.txt
  3. playwright install chromium
  4. Запустить AdsPower и включить Local API (порт 50325)
  5. Заполнить data/wallets.txt (private key на строку)
  6. Указать TWO_CAPTCHA_API_KEY в .env или переменных окружения

Запуск из wallets.txt:
  py -3 adspower_claim.py --from-wallets
  py -3 adspower_claim.py --from-wallets data/wallets.txt --fetch-adspower-profiles --batch-size 8

Запуск из JSON-профилей AdsPower:
  py -3 adspower_claim.py --profiles data/adspower_profiles.json --batch-size 8

Только HTTP (без AdsPower):
  py -3 adspower_claim.py --from-wallets --http-only
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import random
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from loguru import logger

from integrations.adspower import AdsPowerClient, AdsPowerError, ProxyConfig
from integrations.browser_claim import BrowserClaimConfig, BrowserClaimRunner, run_http_claim_only
from integrations.captcha import TwoCaptchaSolver
from integrations.wallet_profiles import (
    build_profile_tasks_from_wallets,
    fetch_adspower_profile_ids,
    load_profile_ids_file,
    wallet_tasks_to_profile_tasks,
)
from config import load_settings
from main import DataInputError, load_wallet_payload_from_data_dir
from utils.randomizer import sleep_range


DEFAULT_WALLETS_FILE = Path("data/wallets.txt")
DEFAULT_PROFILE_IDS_FILE = Path("data/adspower_profile_ids.txt")

DEFAULT_PROFILES_FILE = Path("data/adspower_profiles.json")
DEFAULT_RESULTS_DIR = Path("data/adspower_results")
DEFAULT_ADSPOWER_API = os.getenv("ADSPOWER_API_BASE", "http://local.adspower.net:50325")
DEFAULT_BATCH_SIZE = int(os.getenv("ADSPOWER_BATCH_SIZE", "8"))
DEFAULT_BATCH_PAUSE = (float(os.getenv("ADSPOWER_BATCH_PAUSE_MIN", "30")), float(os.getenv("ADSPOWER_BATCH_PAUSE_MAX", "90")))
DEFAULT_PROFILE_PAUSE = (float(os.getenv("ADSPOWER_PROFILE_PAUSE_MIN", "8")), float(os.getenv("ADSPOWER_PROFILE_PAUSE_MAX", "25")))
_settings_boot = load_settings()
DEFAULT_CLAIM_RULE_ID = (
    os.getenv("CLAIM_RULE_ID", "")
    or _settings_boot.daily_checkin_rule_id
    or _settings_boot.default_claim_rule_id
)
DEFAULT_REFERRAL_CODE = os.getenv("DEFAULT_REFERRAL_CODE", "undefined")


@dataclass(slots=True)
class ProfileTask:
    profile_id: str
    name: str
    private_key: str
    proxy: str = ""
    claim_rule_id: str = ""
    referral_code: str = DEFAULT_REFERRAL_CODE
    enabled: bool = True
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ProfileResult:
    profile_id: str
    name: str
    status: str
    message: str
    user_id: str = ""
    wallet_address: str = ""
    finished_at: str = ""


def setup_logging(log_file: Path) -> None:
    logger.remove()
    logger.add(sys.stderr, colorize=True, format="<green>{time:HH:mm:ss}</green> | <level>{message}</level>")
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logger.add(
        log_file,
        rotation="20 MB",
        retention="14 days",
        format="{time:YYYY-MM-DD HH:mm:ss.SSS} | {level} | {message}",
    )


def load_profiles(path: Path) -> list[ProfileTask]:
    if not path.exists():
        raise FileNotFoundError(f"Profiles file not found: {path}")
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError("Profiles file must contain a JSON array")

    profiles: list[ProfileTask] = []
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            continue
        profile_id = str(item.get("profile_id") or item.get("user_id") or "").strip()
        private_key = str(item.get("private_key") or "").strip()
        if not profile_id:
            logger.warning("Skipping row {}: profile_id is empty", index)
            continue
        if not private_key:
            logger.warning("Skipping profile {}: private_key is empty", profile_id)
            continue
        profiles.append(
            ProfileTask(
                profile_id=profile_id,
                name=str(item.get("name") or f"profile-{index}"),
                private_key=private_key,
                proxy=str(item.get("proxy") or "").strip(),
                claim_rule_id=str(item.get("claim_rule_id") or DEFAULT_CLAIM_RULE_ID).strip(),
                referral_code=str(item.get("referral_code") or DEFAULT_REFERRAL_CODE).strip(),
                enabled=bool(item.get("enabled", True)),
                extra={k: v for k, v in item.items() if k not in {
                    "profile_id", "user_id", "name", "private_key", "proxy",
                    "claim_rule_id", "referral_code", "enabled",
                }},
            )
        )
    return profiles


async def load_profiles_from_wallets(
    *,
    wallets_file: Path,
    profile_ids_file: Path,
    fetch_adspower_profiles: bool,
    adspower_api: str,
    adspower_api_key: str,
    http_only: bool,
) -> list[ProfileTask]:
    settings = load_settings()
    data_dir = wallets_file.parent if wallets_file.parent.name == "data" else Path("data")
    if wallets_file.name == "wallets.txt" and wallets_file.parent.name == "data":
        wallets = load_wallet_payload_from_data_dir(data_dir, settings)
    elif wallets_file.exists():
        from main import _parse_wallet_line, _read_data_lines, _derive_evm_address, _normalize_data_proxy_line

        lines = _read_data_lines(wallets_file)
        if not lines:
            raise DataInputError(f"Wallet file is empty: {wallets_file}")
        proxy_lines = _read_data_lines(data_dir / "proxies.txt")
        wallets = []
        for index, line in enumerate(lines):
            wallet_payload = _parse_wallet_line(line)
            if not wallet_payload.get("evm_address"):
                derived = _derive_evm_address(str(wallet_payload["private_key"]))
                if derived:
                    wallet_payload["evm_address"] = derived
            if index < len(proxy_lines):
                proxy_line = _normalize_data_proxy_line(proxy_lines[index])
                if proxy_line:
                    wallet_payload["proxy"] = proxy_line
            wallets.append(wallet_payload)
    else:
        raise FileNotFoundError(f"Wallets file not found: {wallets_file}")

    profile_ids: list[str] = []
    if profile_ids_file.exists():
        profile_ids = load_profile_ids_file(profile_ids_file)
        logger.info("Loaded {} AdsPower profile ids from {}", len(profile_ids), profile_ids_file)

    if fetch_adspower_profiles:
        client = AdsPowerClient(api_base=adspower_api, api_key=adspower_api_key)
        fetched_ids = await fetch_adspower_profile_ids(client)
        if fetched_ids:
            profile_ids = fetched_ids

    task_dicts = build_profile_tasks_from_wallets(
        wallets,
        profile_ids,
        default_claim_rule_id=DEFAULT_CLAIM_RULE_ID,
        default_referral_code=DEFAULT_REFERRAL_CODE,
        require_profile_id=not http_only,
    )
    profiles = wallet_tasks_to_profile_tasks(task_dicts, ProfileTask)
    logger.info("Prepared {} wallet tasks from {}", len(profiles), wallets_file)
    if len(profiles) < len(wallets):
        logger.warning(
            "Some wallets were skipped: wallets={}, tasks={}. "
            "Check data/adspower_profile_ids.txt or use --fetch-adspower-profiles / --http-only",
            len(wallets),
            len(profiles),
        )
    return profiles


def chunk_profiles(items: list[ProfileTask], batch_size: int) -> list[list[ProfileTask]]:
    size = max(1, min(batch_size, 10))
    return [items[i : i + size] for i in range(0, len(items), size)]


def write_results_csv(path: Path, results: list[ProfileResult]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=["profile_id", "name", "status", "message", "user_id", "wallet_address", "finished_at"],
        )
        writer.writeheader()
        for result in results:
            writer.writerow(
                {
                    "profile_id": result.profile_id,
                    "name": result.name,
                    "status": result.status,
                    "message": result.message,
                    "user_id": result.user_id,
                    "wallet_address": result.wallet_address,
                    "finished_at": result.finished_at,
                }
            )


async def process_http_only_profile(
    *,
    profile: ProfileTask,
    claim_config: BrowserClaimConfig,
) -> ProfileResult:
    finished_at = datetime.now(timezone.utc).isoformat()
    logger.info("[{}] HTTP-only claim", profile.name)
    try:
        result = await run_http_claim_only(
            private_key=profile.private_key,
            proxy_url=profile.proxy,
            config=claim_config,
            profile_name=profile.name,
        )
        status = result.status if result.status in {"Submitted", "Error", "Skipped"} else "Error"
        logger.info("[{}] {} — {}", profile.name, status, result.message)
        return ProfileResult(
            profile_id=profile.profile_id or profile.name,
            name=profile.name,
            status=status,
            message=result.message,
            user_id=result.user_id,
            wallet_address=result.wallet_address,
            finished_at=finished_at,
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("[{}] HTTP-only error: {}", profile.name, exc)
        return ProfileResult(
            profile_id=profile.profile_id or profile.name,
            name=profile.name,
            status="Error",
            message=str(exc),
            finished_at=finished_at,
        )


async def process_single_profile(
    *,
    profile: ProfileTask,
    adspower: AdsPowerClient,
    runner: BrowserClaimRunner,
    update_proxy: bool,
) -> ProfileResult:
    finished_at = datetime.now(timezone.utc).isoformat()
    logger.info("[{}] Starting profile {}", profile.name, profile.profile_id)

    try:
        if update_proxy and profile.proxy:
            await adspower.update_profile_proxy(profile.profile_id, ProxyConfig.from_url(profile.proxy))

        browser = await adspower.start_browser(profile.profile_id)
        ws_endpoint = browser.ws_playwright or browser.ws_puppeteer

        claim_config = BrowserClaimConfig(
            referral_code=profile.referral_code,
            claim_rule_id=profile.claim_rule_id or DEFAULT_CLAIM_RULE_ID,
            rewards_base_url=load_settings().rewards_base_url,
            curl_impersonate=load_settings().curl_impersonate,
            user_agent=load_settings().user_agent,
        )
        runner._config = claim_config  # noqa: SLF001 — orchestrator controls per-profile config.

        result = await runner.run_profile(
            ws_endpoint=ws_endpoint,
            private_key=profile.private_key,
            proxy_url=profile.proxy,
            profile_name=profile.name,
        )
        status = result.status if result.status in {"Submitted", "Error", "Skipped"} else "Error"
        logger.info("[{}] {} — {}", profile.name, status, result.message)
        return ProfileResult(
            profile_id=profile.profile_id,
            name=profile.name,
            status=status,
            message=result.message,
            user_id=result.user_id,
            wallet_address=result.wallet_address,
            finished_at=finished_at,
        )
    except AdsPowerError as exc:
        logger.error("[{}] AdsPower error: {}", profile.name, exc)
        return ProfileResult(
            profile_id=profile.profile_id,
            name=profile.name,
            status="Error",
            message=str(exc),
            finished_at=finished_at,
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("[{}] Unexpected error: {}", profile.name, exc)
        return ProfileResult(
            profile_id=profile.profile_id,
            name=profile.name,
            status="Error",
            message=str(exc),
            finished_at=finished_at,
        )
    finally:
        await adspower.stop_browser(profile.profile_id)


async def run_batches(
    profiles: list[ProfileTask],
    *,
    batch_size: int,
    adspower_api: str,
    adspower_api_key: str,
    captcha_api_key: str,
    shuffle: bool,
    update_proxy: bool,
    max_parallel_in_batch: int,
    http_only: bool = False,
) -> list[ProfileResult]:
    enabled_profiles = [profile for profile in profiles if profile.enabled]
    if shuffle:
        random.shuffle(enabled_profiles)

    captcha_solver = TwoCaptchaSolver(captcha_api_key) if captcha_api_key else None
    adspower = AdsPowerClient(api_base=adspower_api, api_key=adspower_api_key)
    all_results: list[ProfileResult] = []

    if http_only:
        batches = chunk_profiles(enabled_profiles, batch_size)
        logger.info("HTTP-only mode: {} wallets, {} batches", len(enabled_profiles), len(batches))
        for batch_index, batch in enumerate(batches, start=1):
            logger.info("=== Batch {}/{} ({} wallets) ===", batch_index, len(batches), len(batch))
            for profile in batch:
                claim_config = BrowserClaimConfig(
                    referral_code=profile.referral_code,
                    claim_rule_id=profile.claim_rule_id or DEFAULT_CLAIM_RULE_ID,
                    rewards_base_url=load_settings().rewards_base_url,
                    curl_impersonate=load_settings().curl_impersonate,
                    user_agent=load_settings().user_agent,
                )
                result = await process_http_only_profile(profile=profile, claim_config=claim_config)
                all_results.append(result)
                await sleep_range(*DEFAULT_PROFILE_PAUSE)
            if batch_index < len(batches):
                delay = await sleep_range(*DEFAULT_BATCH_PAUSE)
                logger.info("Pause between batches: {:.1f}s", delay)
        return all_results

    async with BrowserClaimRunner(config=BrowserClaimConfig(), captcha_solver=captcha_solver) as runner:
        batches = chunk_profiles(enabled_profiles, batch_size)
        logger.info(
            "Loaded {} profiles, {} batches (size {}..10)",
            len(enabled_profiles),
            len(batches),
            max(1, min(batch_size, 10)),
        )

        for batch_index, batch in enumerate(batches, start=1):
            logger.info("=== Batch {}/{} ({} profiles) ===", batch_index, len(batches), len(batch))
            semaphore = asyncio.Semaphore(max(1, max_parallel_in_batch))

            async def _run_one(item: ProfileTask) -> ProfileResult:
                async with semaphore:
                    result = await process_single_profile(
                        profile=item,
                        adspower=adspower,
                        runner=runner,
                        update_proxy=update_proxy,
                    )
                    await sleep_range(*DEFAULT_PROFILE_PAUSE)
                    return result

            batch_results = await asyncio.gather(*[_run_one(item) for item in batch])
            all_results.extend(batch_results)

            submitted = sum(1 for item in batch_results if item.status == "Submitted")
            errors = sum(1 for item in batch_results if item.status == "Error")
            skipped = sum(1 for item in batch_results if item.status == "Skipped")
            logger.info(
                "Batch {} done: Submitted={}, Error={}, Skipped={}",
                batch_index,
                submitted,
                errors,
                skipped,
            )

            if batch_index < len(batches):
                delay = await sleep_range(*DEFAULT_BATCH_PAUSE)
                logger.info("Pause between batches: {:.1f}s", delay)

    return all_results


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Canopy claim automation via AdsPower")
    parser.add_argument(
        "--from-wallets",
        nargs="?",
        const=str(DEFAULT_WALLETS_FILE),
        default=None,
        metavar="PATH",
        help="Load wallets from data/wallets.txt (or custom path). Default source when flag is set.",
    )
    parser.add_argument(
        "--profiles",
        type=Path,
        default=None,
        help="JSON file with AdsPower profiles (alternative to --from-wallets)",
    )
    parser.add_argument(
        "--profile-ids",
        type=Path,
        default=DEFAULT_PROFILE_IDS_FILE,
        help="AdsPower profile_id per line (index matches wallets.txt)",
    )
    parser.add_argument(
        "--fetch-adspower-profiles",
        action="store_true",
        help="Pull profile ids from AdsPower API (ordered by serial_number)",
    )
    parser.add_argument("--http-only", action="store_true", help="Skip AdsPower browser, claim via curl_cffi only")
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE, help="Profiles per batch (5-10 recommended)")
    parser.add_argument("--parallel", type=int, default=1, help="Parallel profiles inside one batch")
    parser.add_argument("--adspower-api", default=DEFAULT_ADSPOWER_API, help="AdsPower Local API base URL")
    parser.add_argument("--adspower-api-key", default=os.getenv("ADSPOWER_API_KEY", ""), help="AdsPower API key if enabled")
    parser.add_argument("--captcha-api-key", default=os.getenv("TWO_CAPTCHA_API_KEY", os.getenv("2CAPTCHA_API_KEY", "")), help="2Captcha API key")
    parser.add_argument("--no-shuffle", action="store_true", help="Disable profile shuffle")
    parser.add_argument("--no-proxy-update", action="store_true", help="Do not push proxy from JSON into AdsPower profile")
    parser.add_argument("--results-dir", type=Path, default=DEFAULT_RESULTS_DIR, help="Directory for CSV/JSON results")
    return parser.parse_args()


async def async_main() -> int:
    args = parse_args()
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    results_dir: Path = args.results_dir
    setup_logging(results_dir / f"adspower_claim_{timestamp}.log")

    try:
        if args.from_wallets is not None:
            wallets_path = Path(args.from_wallets) if args.from_wallets else DEFAULT_WALLETS_FILE
            profiles = await load_profiles_from_wallets(
                wallets_file=wallets_path,
                profile_ids_file=args.profile_ids,
                fetch_adspower_profiles=bool(args.fetch_adspower_profiles),
                adspower_api=args.adspower_api,
                adspower_api_key=args.adspower_api_key,
                http_only=bool(args.http_only),
            )
        elif args.profiles is not None:
            profiles = load_profiles(args.profiles)
        elif DEFAULT_WALLETS_FILE.exists():
            profiles = await load_profiles_from_wallets(
                wallets_file=DEFAULT_WALLETS_FILE,
                profile_ids_file=args.profile_ids,
                fetch_adspower_profiles=bool(args.fetch_adspower_profiles),
                adspower_api=args.adspower_api,
                adspower_api_key=args.adspower_api_key,
                http_only=bool(args.http_only),
            )
        else:
            profiles = load_profiles(DEFAULT_PROFILES_FILE)
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to load profiles/wallets: {}", exc)
        return 1

    if not profiles:
        logger.error("No valid profiles/wallets to process")
        return 1

    batch_size = max(5, min(int(args.batch_size), 10)) if args.batch_size else 8
    results = await run_batches(
        profiles,
        batch_size=batch_size,
        adspower_api=args.adspower_api,
        adspower_api_key=args.adspower_api_key,
        captcha_api_key=args.captcha_api_key,
        shuffle=not args.no_shuffle,
        update_proxy=not args.no_proxy_update,
        max_parallel_in_batch=max(1, int(args.parallel)),
        http_only=bool(args.http_only),
    )

    submitted = sum(1 for item in results if item.status == "Submitted")
    errors = sum(1 for item in results if item.status == "Error")
    skipped = sum(1 for item in results if item.status == "Skipped")

    summary_path = results_dir / f"summary_{timestamp}.json"
    csv_path = results_dir / f"results_{timestamp}.csv"
    summary_path.write_text(
        json.dumps(
            {
                "total": len(results),
                "submitted": submitted,
                "error": errors,
                "skipped": skipped,
                "results": [asdict(result) for result in results],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    write_results_csv(csv_path, results)

    logger.info(
        "Finished: total={}, Submitted={}, Error={}, Skipped={}",
        len(results),
        submitted,
        errors,
        skipped,
    )
    logger.info("Results saved: {} and {}", csv_path, summary_path)
    return 0 if errors == 0 else 2


def main() -> None:
    raise SystemExit(asyncio.run(async_main()))


if __name__ == "__main__":
    main()
