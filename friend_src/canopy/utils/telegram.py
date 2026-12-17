import asyncio
import random
import sqlite3
from pathlib import Path
from typing import Any

import aiohttp


def _normalize_proxy_url(proxy_str: str) -> str:
    cleaned = str(proxy_str or "").strip()
    if not cleaned:
        return ""
    if cleaned.startswith(("http://", "https://")):
        return cleaned
    return f"http://{cleaned}"


def _load_proxy_pool(data_dir: Path) -> list[str]:
    proxies_file = data_dir / "proxies.txt"
    if not proxies_file.exists():
        return []
    raw = proxies_file.read_text(encoding="utf-8-sig")
    lines = [line.strip() for line in raw.splitlines()]
    result: list[str] = []
    for line in lines:
        if not line or line.startswith("#"):
            continue
        if line.lower() in {"-", "none", "null"}:
            continue
        normalized = _normalize_proxy_url(line)
        if normalized:
            result.append(normalized)
    return result


class TelegramNotifier:
    def __init__(
        self,
        token: str,
        user_id: int,
        mode: str = "all",
        proxy_url: str = "",
        data_dir: Path | str = Path("data"),
        db_url: str = "",
        total_wallets: int = 0,
    ) -> None:
        self.token = token.strip()
        self.user_id = user_id
        self.mode = mode.strip().lower()
        self.proxy_url = _normalize_proxy_url(proxy_url)
        self.data_dir = Path(data_dir)
        self.db_url = str(db_url or "").strip()
        self.total_wallets = int(total_wallets or 0)
        self._processed_wallets = 0
        self._progress_lock = asyncio.Lock()

    @property
    def summary_only(self) -> bool:
        return self.mode in {"summary", "wallet", "wallet_done", "done_only"}

    @property
    def enabled(self) -> bool:
        return bool(self.token) and self.token.lower() not in {
            "",
            "off",
            "none",
            "insert_token_here",
        }

    def _pick_proxy_from_pool(self) -> str:
        pool = _load_proxy_pool(self.data_dir)
        if not pool:
            return ""
        rng = random.Random(str(self.user_id))
        return _normalize_proxy_url(rng.choice(pool))

    def _build_proxy_attempts(self) -> list[str]:
        attempts: list[str] = []
        if self.proxy_url:
            attempts.append(self.proxy_url)
        else:
            pool_proxy = self._pick_proxy_from_pool()
            if pool_proxy:
                attempts.append(pool_proxy)

        # Fallback to direct connection if proxy is dead.
        attempts.append("")

        deduped: list[str] = []
        for attempt in attempts:
            if attempt in deduped:
                continue
            deduped.append(attempt)
        return deduped

    async def send(self, text: str, *, force: bool = False) -> None:
        if not self.enabled:
            return
        if self.mode == "off" and not force:
            return
        if self.mode == "errors" and not force:
            return
        url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        safe_text = str(text or "")[:3900]
        payload = {
            "chat_id": self.user_id,
            "text": safe_text,
            "disable_web_page_preview": True,
        }
        timeout = aiohttp.ClientTimeout(total=20)
        for proxy in self._build_proxy_attempts():
            try:
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.post(url, json=payload, proxy=proxy or None) as response:
                        await response.text()
                        if 200 <= response.status < 300:
                            return
            except Exception:  # noqa: BLE001
                continue

        # Telegram errors must not break the core workflow.
        return

    def _resolve_sqlite_db_path(self) -> Path | None:
        normalized = str(self.db_url or "").strip()
        prefix = "sqlite+aiosqlite:///"
        if not normalized.startswith(prefix):
            return None
        raw_path = normalized[len(prefix):].strip()
        if not raw_path:
            return None
        db_path = Path(raw_path)
        if not db_path.is_absolute():
            db_path = Path.cwd() / db_path
        return db_path

    @staticmethod
    def _resolve_wallet_row_id(cursor: sqlite3.Cursor, wallet: dict[str, Any]) -> int | None:
        wallet_row_id = wallet.get("__db_wallet_id")
        if wallet_row_id is not None:
            try:
                resolved = int(wallet_row_id)
            except (TypeError, ValueError):
                resolved = None
            if resolved is not None:
                cursor.execute("SELECT id FROM wallets WHERE id = ? LIMIT 1", (resolved,))
                row = cursor.fetchone()
                if row:
                    return int(row[0])

        evm_address = str(wallet.get("evm_address") or "").strip().lower()
        if evm_address:
            cursor.execute(
                """
                SELECT id
                FROM wallets
                WHERE lower(COALESCE(evm_address, address, '')) = ?
                LIMIT 1
                """,
                (evm_address,),
            )
            row = cursor.fetchone()
            if row:
                return int(row[0])

        wallet_name = str(wallet.get("name") or "").strip()
        if wallet_name:
            cursor.execute(
                """
                SELECT id
                FROM wallets
                WHERE name = ?
                LIMIT 1
                """,
                (wallet_name,),
            )
            row = cursor.fetchone()
            if row:
                return int(row[0])

        return None

    def _read_wallet_db_snapshot_sync(self, db_path: Path, wallet: dict[str, Any]) -> dict[str, Any]:
        if not db_path.exists():
            return {}

        connection = sqlite3.connect(str(db_path))
        try:
            cursor = connection.cursor()
            wallet_id = self._resolve_wallet_row_id(cursor, wallet)
            if wallet_id is None:
                return {}

            cursor.execute(
                """
                SELECT task_name, status
                FROM wallet_tasks
                WHERE wallet_id = ?
                ORDER BY execution_order ASC, id ASC
                """,
                (wallet_id,),
            )
            rows = cursor.fetchall()

            completed_tasks: list[str] = []
            uncompleted_tasks: list[str] = []
            for row in rows:
                task_name = str(row[0] or "").strip()
                status = str(row[1] or "").strip().lower()
                if not task_name:
                    continue
                if status in {"completed", "skipped"}:
                    completed_tasks.append(task_name)
                else:
                    uncompleted_tasks.append(task_name)

            cursor.execute("SELECT COUNT(*) FROM wallets")
            total_wallets = int((cursor.fetchone() or [0])[0] or 0)
            cursor.execute("SELECT COUNT(*) FROM wallets WHERE status = 'completed'")
            completed_wallets = int((cursor.fetchone() or [0])[0] or 0)

            return {
                "completed_tasks": completed_tasks,
                "uncompleted_tasks": uncompleted_tasks,
                "completed_wallets_count": completed_wallets,
                "total_wallets_count": total_wallets,
            }
        finally:
            connection.close()

    async def _read_wallet_db_snapshot(self, wallet: dict[str, Any] | None) -> dict[str, Any]:
        if not isinstance(wallet, dict):
            return {}
        db_path = self._resolve_sqlite_db_path()
        if db_path is None:
            return {}
        return await asyncio.to_thread(self._read_wallet_db_snapshot_sync, db_path, wallet)

    async def _next_processed_index(self) -> int:
        async with self._progress_lock:
            self._processed_wallets += 1
            return self._processed_wallets

    @staticmethod
    def _format_task_lines(values: list[str], empty_text: str) -> str:
        if not values:
            return empty_text
        return "\n".join(f"- {value}" for value in values)

    async def wallet_start(self, wallet_label: str) -> None:
        if self.summary_only:
            return
        await self.send(f"[{wallet_label}] [wallet] [start]")

    async def wallet_done(
        self,
        wallet_label: str,
        *,
        wallet: dict[str, Any] | None = None,
        module_order: list[str] | None = None,
        attempted_modules: list[str] | None = None,
        failed_modules: list[str] | None = None,
    ) -> None:
        processed_index = await self._next_processed_index()
        db_snapshot = await self._read_wallet_db_snapshot(wallet)

        completed_tasks = list(db_snapshot.get("completed_tasks") or [])
        uncompleted_tasks = list(db_snapshot.get("uncompleted_tasks") or [])

        if not completed_tasks and not uncompleted_tasks:
            planned = [str(item).strip() for item in (module_order or []) if str(item).strip()]
            if attempted_modules:
                attempted = [str(item).strip() for item in attempted_modules if str(item).strip()]
                failed = {str(item).strip() for item in (failed_modules or []) if str(item).strip()}
                completed_tasks = [item for item in attempted if item not in failed]
                uncompleted_tasks = [item for item in attempted if item in failed]
                for item in planned:
                    if item not in attempted:
                        uncompleted_tasks.append(item)
            elif planned:
                uncompleted_tasks = list(planned)

        completed_wallets_count = int(db_snapshot.get("completed_wallets_count") or 0)
        total_wallets_count = int(db_snapshot.get("total_wallets_count") or 0)
        if total_wallets_count <= 0:
            total_wallets_count = int(self.total_wallets or 0)
        progress_total = total_wallets_count or self.total_wallets or "?"

        evm_address = ""
        canopy_address = ""
        if isinstance(wallet, dict):
            evm_address = str(wallet.get("evm_address") or "").strip()
            canopy_address = str(wallet.get("canopy_address") or "").strip()

        wallet_identity_lines = [wallet_label]
        if evm_address:
            wallet_identity_lines.append(f"EVM: {evm_address}")
        if canopy_address:
            wallet_identity_lines.append(f"Canopy: {canopy_address}")
        wallet_identity = "\n".join(wallet_identity_lines)

        text = (
            f"Wallet completed its work:\n"
            f"{wallet_identity}\n\n"
            f"Task summary:\n"
            f"Completed tasks: {len(completed_tasks)}\n"
            f"Uncompleted tasks: {len(uncompleted_tasks)}\n\n"
            f"Completed tasks list:\n"
            f"{self._format_task_lines(completed_tasks, '(none)')}\n\n"
            f"Uncompleted tasks list:\n"
            f"{self._format_task_lines(uncompleted_tasks, '(none)')}\n\n"
            f"Overall progress:\n"
            f"Completed wallets: {completed_wallets_count}/{progress_total}\n"
            f"Processed wallets: {processed_index}/{progress_total}"
        )
        await self.send(text)

    async def module_success(self, wallet_label: str, module_name: str, details: str = "") -> None:
        if self.summary_only:
            return
        suffix = f" {details}" if details else ""
        await self.send(f"[{wallet_label}] [{module_name}] [success]{suffix}")

    async def module_error(self, wallet_label: str, module_name: str, error_text: str) -> None:
        if self.summary_only:
            return
        await self.send(
            f"[{wallet_label}] [{module_name}] [error] {error_text}",
            force=True,
        )
