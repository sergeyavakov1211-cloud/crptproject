from __future__ import annotations

import ast
import asyncio
import hashlib
import importlib
import json
import os
import random
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Sequence

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from eth_account import Account
from loguru import logger

from db_manager import DatabaseManager
from models import Wallet, WalletStatus, WalletTask
from pydantic_manager import DBManagerConfig, WalletSeed


HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")


@dataclass(slots=True)
class TaskDefinition:
    task_name: str
    module_name: str
    execution_order: int
    max_retries: int
    enabled_flag: str


@dataclass(slots=True)
class DatabaseGenerationSummary:
    wallets_created: int
    tasks_created: int
    active_tasks: list[str]
    database_url: str


def _module_root(project_root: Path) -> Path:
    return project_root / "modules"


def discover_module_files(project_root: Path) -> dict[str, Path]:
    module_root = _module_root(project_root)
    if not module_root.exists():
        return {}
    modules: dict[str, Path] = {}
    for module_file in sorted(module_root.glob("*.py")):
        if module_file.name == "__init__.py":
            continue
        modules[module_file.stem] = module_file
    return modules


def _module_has_run_entrypoint(module_file: Path) -> bool:
    try:
        node = ast.parse(module_file.read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return False
    for body_node in node.body:
        if isinstance(body_node, (ast.AsyncFunctionDef, ast.FunctionDef)) and body_node.name.startswith("run_"):
            return True
    return False


def _extract_main_module_blueprint(main_file: Path) -> tuple[list[str], list[tuple[str, int, str]]]:
    try:
        tree = ast.parse(main_file.read_text(encoding="utf-8"))
    except (OSError, SyntaxError) as exc:
        logger.warning(f"Could not parse {main_file} for module order: {exc}")
        return [], []

    base_order: list[str] = []
    inserts: list[tuple[str, int, str]] = []

    process_wallet_node = None
    for node in tree.body:
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "process_wallet":
            process_wallet_node = node
            break

    if process_wallet_node is None:
        return [], []

    for stmt in ast.walk(process_wallet_node):
        if isinstance(stmt, ast.Assign):
            target_ids = [target.id for target in stmt.targets if isinstance(target, ast.Name)]
            if "module_order" not in target_ids:
                continue
            if isinstance(stmt.value, ast.List):
                candidate = []
                for elt in stmt.value.elts:
                    if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                        candidate.append(elt.value)
                if candidate:
                    base_order = candidate

        if isinstance(stmt, ast.If):
            flag_attr = ""
            if isinstance(stmt.test, ast.Attribute) and isinstance(stmt.test.value, ast.Name):
                if stmt.test.value.id == "settings":
                    flag_attr = stmt.test.attr
            if not flag_attr:
                continue

            for body_stmt in stmt.body:
                call = body_stmt.value if isinstance(body_stmt, ast.Expr) else None
                if not isinstance(call, ast.Call):
                    continue
                if not isinstance(call.func, ast.Attribute):
                    continue
                if call.func.attr != "insert":
                    continue
                if not isinstance(call.func.value, ast.Name) or call.func.value.id != "module_order":
                    continue
                if len(call.args) < 2:
                    continue
                idx_node, module_node = call.args[0], call.args[1]
                if not isinstance(idx_node, ast.Constant) or not isinstance(idx_node.value, int):
                    continue
                if not isinstance(module_node, ast.Constant) or not isinstance(module_node.value, str):
                    continue
                inserts.append((flag_attr, idx_node.value, module_node.value))

    return base_order, inserts


def _fallback_settings_defaults() -> Any:
    return SimpleNamespace(
        module_retries_on_error=1,
        shuffle_wallets=False,
        proxy_url="",
        wallets_file=Path("wallets.json"),
        enable_login=True,
        enable_twitter=False,
        enable_daily_checkin=False,
        enable_wallet_register=False,
        enable_faucet=True,
        enable_launchpad=False,
        enable_claim=True,
        enable_tx=True,
        enable_verify=True,
        db_url="sqlite+aiosqlite:///canopy_tasks.db",
        db_echo_sql=False,
        db_encryption_secret="change-me",
        db_default_max_retries=1,
        db_shuffle_wallets=False,
        db_shuffle_tasks=False,
        db_wallet_range="",
        db_task_range="",
    )


def load_runtime_settings(project_root: Path) -> Any:
    root = str(project_root.resolve())
    if root not in sys.path:
        sys.path.insert(0, root)

    for module_name in ("config", "main"):
        try:
            module = importlib.import_module(module_name)
        except ModuleNotFoundError:
            continue
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Could not import {module_name}.py for settings: {exc}")
            continue

        if hasattr(module, "load_settings"):
            try:
                return module.load_settings()
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Could not call load_settings() from {module_name}.py: {exc}")
                continue
        if hasattr(module, "settings"):
            return getattr(module, "settings")

        enable_flags = {
            key.lower(): bool(value)
            for key, value in vars(module).items()
            if key.startswith("ENABLE_")
        }
        if enable_flags:
            return SimpleNamespace(
                **enable_flags,
                module_retries_on_error=int(getattr(module, "MODULE_RETRIES_ON_ERROR", 1)),
                shuffle_wallets=bool(getattr(module, "SHUFFLE_WALLETS", False)),
            )

    logger.warning("Falling back to hardcoded defaults because config/main import is unavailable.")
    return _fallback_settings_defaults()


def get_available_project_tasks(project_root: Path, settings: Any) -> list[str]:
    module_files = discover_module_files(project_root)
    if not module_files:
        return []

    enabled_module_names = {
        attr_name.removeprefix("enable_")
        for attr_name in dir(settings)
        if attr_name.startswith("enable_")
    }

    main_file = project_root / "main.py"
    base_order, dynamic_inserts = _extract_main_module_blueprint(main_file)
    order: list[str] = [name for name in base_order if name in module_files]

    for flag_name, insert_position, module_name in dynamic_inserts:
        if module_name not in module_files:
            continue
        if not bool(getattr(settings, flag_name, False)):
            continue
        if module_name in order:
            continue
        insert_at = min(max(insert_position, 0), len(order))
        order.insert(insert_at, module_name)

    candidate_names = []
    for module_name, module_file in module_files.items():
        if module_name in order:
            continue
        if module_name in enabled_module_names:
            candidate_names.append(module_name)
            continue
        if not order and _module_has_run_entrypoint(module_file):
            candidate_names.append(module_name)

    if not order:
        order = sorted(candidate_names)
    else:
        for module_name in sorted(candidate_names):
            if module_name not in order:
                order.append(module_name)

    return order


def get_active_project_tasks(
    project_root: Path,
    settings: Any,
    *,
    default_max_retries: int,
) -> list[TaskDefinition]:
    available_tasks = get_available_project_tasks(project_root, settings)
    active_tasks: list[TaskDefinition] = []

    for module_name in available_tasks:
        enabled_flag = f"enable_{module_name}"
        is_enabled = bool(getattr(settings, enabled_flag, True))
        if not is_enabled:
            continue
        active_tasks.append(
            TaskDefinition(
                task_name=module_name,
                module_name=module_name,
                execution_order=len(active_tasks) + 1,
                max_retries=default_max_retries,
                enabled_flag=enabled_flag,
            )
        )

    return active_tasks


def normalize_private_key(raw_private_key: str) -> str:
    value = raw_private_key.strip()
    if value.startswith("0x") or value.startswith("0X"):
        value = value[2:]
    if not HEX_RE.fullmatch(value):
        raise ValueError("private_key must be a 32-byte hex value (64 hex chars).")
    return f"0x{value.lower()}"


def private_key_to_address(normalized_private_key: str) -> str:
    return str(Account.from_key(normalized_private_key).address).lower()


def _derive_key(secret: str, salt: bytes) -> bytes:
    return hashlib.pbkdf2_hmac(
        "sha256",
        secret.encode("utf-8"),
        salt,
        390_000,
        dklen=32,
    )


def encrypt_private_key(normalized_private_key: str, encryption_secret: str) -> tuple[bytes, bytes]:
    salt = os.urandom(16)
    key = _derive_key(encryption_secret, salt)
    nonce = os.urandom(12)
    aesgcm = AESGCM(key)
    encrypted = aesgcm.encrypt(nonce, normalized_private_key.encode("utf-8"), None)
    return nonce + encrypted, salt


def decrypt_private_key(encrypted_private_key: bytes, salt: bytes, encryption_secret: str) -> str:
    if len(encrypted_private_key) <= 12:
        raise ValueError("Encrypted private key payload is corrupted.")
    nonce = encrypted_private_key[:12]
    ciphertext = encrypted_private_key[12:]
    key = _derive_key(encryption_secret, salt)
    aesgcm = AESGCM(key)
    return aesgcm.decrypt(nonce, ciphertext, None).decode("utf-8")


def load_wallet_payload(wallets_file: Path) -> list[dict[str, Any]]:
    if not wallets_file.exists():
        raise FileNotFoundError(f"Wallet file was not found: {wallets_file}")
    raw = json.loads(wallets_file.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, list):
        raise ValueError("Wallet file must contain a JSON list.")
    wallets = [item for item in raw if isinstance(item, dict)]
    return wallets


def _build_wallet_seeds(
    *,
    private_keys: Sequence[str] | None,
    proxies: Sequence[str] | None,
    wallet_payload: Sequence[dict[str, Any] | WalletSeed] | None,
) -> list[WalletSeed]:
    if wallet_payload:
        seeds: list[WalletSeed] = []
        for index, item in enumerate(wallet_payload):
            seed = item if isinstance(item, WalletSeed) else WalletSeed.model_validate(item)
            if not seed.proxy and proxies and index < len(proxies):
                seed.proxy = str(proxies[index]).strip() or None
            seeds.append(seed)
        return seeds

    if not private_keys:
        return []

    seeds = []
    for index, private_key in enumerate(private_keys):
        proxy = None
        if proxies and index < len(proxies):
            proxy = str(proxies[index]).strip() or None
        seeds.append(WalletSeed(private_key=private_key, proxy=proxy))
    return seeds


async def generate_database(
    *,
    manager_config: DBManagerConfig,
    private_keys: Sequence[str] | None = None,
    proxies: Sequence[str] | None = None,
    wallet_payload: Sequence[dict[str, Any] | WalletSeed] | None = None,
    settings: Any | None = None,
    project_root: Path | None = None,
) -> DatabaseGenerationSummary:
    root = (project_root or Path(__file__).resolve().parent).resolve()
    runtime_settings = settings or load_runtime_settings(root)

    wallet_seeds = _build_wallet_seeds(
        private_keys=private_keys,
        proxies=proxies,
        wallet_payload=wallet_payload,
    )
    if not wallet_seeds:
        raise ValueError("No wallet inputs were provided for database generation.")

    if manager_config.shuffle_wallets:
        random.shuffle(wallet_seeds)
    wallet_seeds = manager_config.wallet_range.apply(wallet_seeds)

    default_max_retries = manager_config.default_max_retries
    active_tasks = get_active_project_tasks(
        root,
        runtime_settings,
        default_max_retries=default_max_retries,
    )
    active_tasks = manager_config.task_range.apply(active_tasks)
    if not active_tasks:
        raise ValueError("No active tasks resolved from project modules/configuration.")

    db = DatabaseManager(manager_config)
    await db.init_models()

    created_wallets = 0
    created_tasks = 0
    default_proxy = str(getattr(runtime_settings, "proxy_url", "") or "").strip() or None

    try:
        for wallet_seed in wallet_seeds:
            normalized_pk = normalize_private_key(wallet_seed.private_key)
            address = private_key_to_address(normalized_pk)
            encrypted_pk, salt = encrypt_private_key(normalized_pk, manager_config.encryption_secret)

            wallet = await db.add_wallet(
                address=address,
                private_key=encrypted_pk,
                salt=salt,
                proxy=wallet_seed.proxy or default_proxy,
                status=WalletStatus.PENDING,
                name=wallet_seed.name,
                evm_address=wallet_seed.evm_address or address,
                canopy_address=wallet_seed.canopy_address,
                referral_code=wallet_seed.referral_code,
                claim_rule_id=wallet_seed.claim_rule_id,
                daily_checkin_rule_id=wallet_seed.daily_checkin_rule_id,
                daily_checkin_referral_code=wallet_seed.daily_checkin_referral_code,
                tx_referer=wallet_seed.tx_referer,
                verify_tx_chain_id=wallet_seed.verify_tx_chain_id,
                twitter_auth_token=wallet_seed.twitter_auth_token,
                twitter_ct0=wallet_seed.twitter_ct0,
                twitter_har_file=wallet_seed.twitter_har_file,
                twitter_proxy=wallet_seed.twitter_proxy,
                raw_transaction=wallet_seed.raw_transaction,
                tx_template=wallet_seed.tx_template,
                extra_data=wallet_seed.extra_payload(),
            )
            created_wallets += 1

            wallet_tasks = list(active_tasks)
            if manager_config.shuffle_tasks:
                random.shuffle(wallet_tasks)

            for order, task in enumerate(wallet_tasks, start=1):
                await db.add_wallet_task(
                    wallet_id=wallet.id,
                    task_name=task.task_name,
                    module_name=task.module_name,
                    execution_order=order,
                    max_retries=task.max_retries,
                )
                created_tasks += 1
    finally:
        await db.dispose()

    return DatabaseGenerationSummary(
        wallets_created=created_wallets,
        tasks_created=created_tasks,
        active_tasks=[task.module_name for task in active_tasks],
        database_url=manager_config.database_url,
    )


async def build_runner_plan(
    db: DatabaseManager,
    *,
    shuffle_wallets: bool | None = None,
    shuffle_tasks: bool | None = None,
) -> list[tuple[Wallet, list[WalletTask]]]:
    plan: list[tuple[Wallet, list[WalletTask]]] = []
    wallets = await db.get_pending_wallets(shuffle=shuffle_wallets)
    for wallet in wallets:
        tasks = await db.get_wallet_pending_tasks(wallet.id, shuffle=shuffle_tasks)
        if not tasks:
            continue
        plan.append((wallet, tasks))
    return plan


def wallet_row_to_runtime_payload(wallet: Wallet, encryption_secret: str) -> dict[str, Any]:
    return {
        "name": wallet.name,
        "private_key": decrypt_private_key(wallet.private_key, wallet.salt, encryption_secret),
        "evm_address": wallet.evm_address or wallet.address,
        "canopy_address": wallet.canopy_address,
        "proxy": wallet.proxy,
        "twitter_auth_token": wallet.twitter_auth_token,
        "twitter_ct0": wallet.twitter_ct0,
        "twitter_har_file": wallet.twitter_har_file,
        "twitter_proxy": wallet.twitter_proxy,
        "referral_code": wallet.referral_code,
        "claim_rule_id": wallet.claim_rule_id,
        "daily_checkin_rule_id": wallet.daily_checkin_rule_id,
        "daily_checkin_referral_code": wallet.daily_checkin_referral_code,
        "tx_referer": wallet.tx_referer,
        "verify_tx_chain_id": wallet.verify_tx_chain_id,
        "raw_transaction": wallet.raw_transaction,
        "tx_template": wallet.tx_template,
        **(wallet.extra_data or {}),
    }


async def _async_main() -> None:
    project_root = Path(__file__).resolve().parent
    settings = load_runtime_settings(project_root)
    db_config = DBManagerConfig.from_project_settings(settings)

    wallets_file = Path(getattr(settings, "wallets_file", "wallets.json"))
    wallet_payload = load_wallet_payload(wallets_file)

    summary = await generate_database(
        manager_config=db_config,
        wallet_payload=wallet_payload,
        settings=settings,
        project_root=project_root,
    )
    logger.info(
        "Database generated: wallets={}, tasks={}, active_tasks={}, db_url={}",
        summary.wallets_created,
        summary.tasks_created,
        ",".join(summary.active_tasks),
        summary.database_url,
    )


if __name__ == "__main__":
    asyncio.run(_async_main())
