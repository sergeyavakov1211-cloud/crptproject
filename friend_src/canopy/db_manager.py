from __future__ import annotations

import random
from datetime import datetime, timezone
from typing import Any, Sequence

from loguru import logger
from sqlalchemy import and_, exists, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker, create_async_engine

from models import Base, SUCCESS_TASK_STATUSES, TERMINAL_TASK_STATUSES, TaskStatus, Wallet, WalletStatus, WalletTask
from pydantic_manager import DBManagerConfig, SliceRange


class DatabaseManager:
    def __init__(self, config: DBManagerConfig) -> None:
        self.config = config
        self.engine = create_async_engine(config.database_url, echo=config.echo_sql, future=True)
        self.session_factory = async_sessionmaker(
            bind=self.engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )

    async def init_models(self) -> None:
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            if conn.dialect.name == "sqlite":
                await self._apply_sqlite_migrations(conn)
        logger.info("Database schema is initialized.")

    async def dispose(self) -> None:
        await self.engine.dispose()

    @staticmethod
    async def _apply_sqlite_migrations(conn: AsyncConnection) -> None:
        async def has_column(table_name: str, column_name: str) -> bool:
            result = await conn.exec_driver_sql(f"PRAGMA table_info('{table_name}')")
            rows = result.fetchall()
            return any(str(row[1]) == column_name for row in rows)

        migrations: list[tuple[str, str, str]] = [
            ("wallets", "daily_checkin_rule_id", "daily_checkin_rule_id VARCHAR(255)"),
            ("wallets", "daily_checkin_referral_code", "daily_checkin_referral_code VARCHAR(255)"),
        ]
        for table_name, column_name, ddl in migrations:
            if await has_column(table_name, column_name):
                continue
            await conn.exec_driver_sql(f"ALTER TABLE {table_name} ADD COLUMN {ddl}")

    async def add_wallet(
        self,
        *,
        address: str,
        private_key: bytes,
        salt: bytes,
        proxy: str | None,
        status: WalletStatus = WalletStatus.PENDING,
        **wallet_fields: Any,
    ) -> Wallet:
        async with self.session_factory() as session:
            existing = await session.scalar(select(Wallet).where(Wallet.address == address))
            if existing is None:
                wallet = Wallet(
                    address=address,
                    private_key=private_key,
                    salt=salt,
                    proxy=proxy,
                    status=status,
                    **wallet_fields,
                )
                session.add(wallet)
                await session.commit()
                await session.refresh(wallet)
                return wallet

            existing.private_key = private_key
            existing.salt = salt
            existing.proxy = proxy
            existing.status = status
            for field_name, field_value in wallet_fields.items():
                if hasattr(existing, field_name):
                    setattr(existing, field_name, field_value)
            await session.commit()
            await session.refresh(existing)
            return existing

    async def add_wallet_task(
        self,
        *,
        wallet_id: int,
        task_name: str,
        module_name: str,
        execution_order: int,
        max_retries: int,
        status: TaskStatus = TaskStatus.PENDING,
    ) -> WalletTask:
        async with self.session_factory() as session:
            existing = await session.scalar(
                select(WalletTask).where(
                    WalletTask.wallet_id == wallet_id,
                    WalletTask.task_name == task_name,
                )
            )
            if existing is not None:
                return existing

            wallet_task = WalletTask(
                wallet_id=wallet_id,
                task_name=task_name,
                module_name=module_name,
                execution_order=execution_order,
                max_retries=max_retries,
                status=status,
            )
            session.add(wallet_task)
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                duplicate = await session.scalar(
                    select(WalletTask).where(
                        WalletTask.wallet_id == wallet_id,
                        WalletTask.task_name == task_name,
                    )
                )
                if duplicate is None:
                    raise
                return duplicate
            await session.refresh(wallet_task)
            return wallet_task

    async def update_wallet_status(self, wallet_id: int, status: WalletStatus) -> Wallet:
        async with self.session_factory() as session:
            wallet = await session.get(Wallet, wallet_id)
            if wallet is None:
                raise ValueError(f"Wallet with id={wallet_id} was not found.")
            wallet.status = status
            await session.commit()
            await session.refresh(wallet)
            return wallet

    async def update_task_status(
        self,
        wallet_task_id: int,
        status: TaskStatus,
        *,
        last_error: str | None = None,
        increment_retries: bool = False,
    ) -> WalletTask:
        wallet_id: int
        async with self.session_factory() as session:
            wallet_task = await session.get(WalletTask, wallet_task_id)
            if wallet_task is None:
                raise ValueError(f"Wallet task with id={wallet_task_id} was not found.")

            wallet_task.status = status
            now_utc = datetime.now(timezone.utc)
            if status == TaskStatus.RUNNING and wallet_task.started_at is None:
                wallet_task.started_at = now_utc
            if status in TERMINAL_TASK_STATUSES:
                wallet_task.finished_at = now_utc
            if status == TaskStatus.PENDING:
                wallet_task.finished_at = None
            if increment_retries:
                wallet_task.retries_done += 1
            if last_error is not None:
                wallet_task.last_error = last_error
            if status == TaskStatus.COMPLETED:
                wallet_task.last_error = None

            wallet_id = wallet_task.wallet_id
            await session.commit()
            await session.refresh(wallet_task)

        await self.check_and_update_wallet_status(wallet_id)
        return wallet_task

    async def get_pending_wallets(
        self,
        *,
        shuffle: bool | None = None,
        wallet_range: SliceRange | None = None,
    ) -> list[Wallet]:
        pending_tasks_exist = exists(
            select(WalletTask.id).where(
                WalletTask.wallet_id == Wallet.id,
                or_(
                    WalletTask.status == TaskStatus.PENDING,
                    and_(
                        WalletTask.status == TaskStatus.FAILED,
                        WalletTask.retries_done < WalletTask.max_retries,
                    ),
                    WalletTask.status == TaskStatus.RUNNING,
                ),
            )
        )
        async with self.session_factory() as session:
            wallets = list(
                (
                    await session.scalars(
                        select(Wallet)
                        .where(pending_tasks_exist)
                        .order_by(Wallet.id.asc())
                    )
                ).all()
            )
        should_shuffle = self.config.shuffle_wallets if shuffle is None else shuffle
        if should_shuffle:
            random.shuffle(wallets)
        effective_range = wallet_range or self.config.wallet_range
        return effective_range.apply(wallets)

    async def get_wallet_pending_tasks(
        self,
        wallet_id: int,
        *,
        shuffle: bool | None = None,
        task_range: SliceRange | None = None,
    ) -> list[WalletTask]:
        retryable_failed = and_(
            WalletTask.status == TaskStatus.FAILED,
            WalletTask.retries_done < WalletTask.max_retries,
        )
        async with self.session_factory() as session:
            tasks = list(
                (
                    await session.scalars(
                        select(WalletTask)
                        .where(
                            WalletTask.wallet_id == wallet_id,
                            or_(
                                WalletTask.status == TaskStatus.PENDING,
                                retryable_failed,
                            ),
                        )
                        .order_by(WalletTask.execution_order.asc(), WalletTask.id.asc())
                    )
                ).all()
            )
        should_shuffle = self.config.shuffle_tasks if shuffle is None else shuffle
        if should_shuffle:
            random.shuffle(tasks)
        effective_range = task_range or self.config.task_range
        return effective_range.apply(tasks)

    async def get_wallet_completed_tasks(self, wallet_id: int) -> list[WalletTask]:
        async with self.session_factory() as session:
            return list(
                (
                    await session.scalars(
                        select(WalletTask)
                        .where(
                            WalletTask.wallet_id == wallet_id,
                            WalletTask.status.in_(tuple(SUCCESS_TASK_STATUSES)),
                        )
                        .order_by(WalletTask.execution_order.asc(), WalletTask.id.asc())
                    )
                ).all()
            )

    async def get_wallet_failed_tasks(self, wallet_id: int) -> list[WalletTask]:
        async with self.session_factory() as session:
            return list(
                (
                    await session.scalars(
                        select(WalletTask)
                        .where(
                            WalletTask.wallet_id == wallet_id,
                            WalletTask.status == TaskStatus.FAILED,
                        )
                        .order_by(WalletTask.execution_order.asc(), WalletTask.id.asc())
                    )
                ).all()
            )

    async def get_total_wallets_count(self) -> int:
        async with self.session_factory() as session:
            result = await session.scalar(select(func.count(Wallet.id)))
            return int(result or 0)

    async def get_completed_wallets_count(self) -> int:
        async with self.session_factory() as session:
            result = await session.scalar(
                select(func.count(Wallet.id)).where(Wallet.status == WalletStatus.COMPLETED)
            )
            return int(result or 0)

    async def reset_wallet_tasks(
        self,
        wallet_id: int,
        task_names: Sequence[str] | None = None,
        *,
        reset_retries: bool = True,
    ) -> int:
        values: dict[str, Any] = {
            "status": TaskStatus.PENDING,
            "last_error": None,
            "started_at": None,
            "finished_at": None,
            "updated_at": func.now(),
        }
        if reset_retries:
            values["retries_done"] = 0

        async with self.session_factory() as session:
            stmt = update(WalletTask).where(WalletTask.wallet_id == wallet_id)
            if task_names:
                stmt = stmt.where(WalletTask.task_name.in_(list(task_names)))
            result = await session.execute(stmt.values(**values))
            wallet = await session.get(Wallet, wallet_id)
            if wallet is None:
                raise ValueError(f"Wallet with id={wallet_id} was not found.")
            wallet.status = WalletStatus.PENDING
            await session.commit()
            return int(result.rowcount or 0)

    async def check_and_update_wallet_status(self, wallet_id: int) -> WalletStatus:
        async with self.session_factory() as session:
            wallet = await session.get(Wallet, wallet_id)
            if wallet is None:
                raise ValueError(f"Wallet with id={wallet_id} was not found.")

            rows = (
                await session.execute(
                    select(WalletTask.status, WalletTask.retries_done, WalletTask.max_retries).where(
                        WalletTask.wallet_id == wallet_id
                    )
                )
            ).all()

            if not rows:
                wallet.status = WalletStatus.PENDING
                await session.commit()
                return wallet.status

            total = len(rows)
            completed = sum(1 for status, _, _ in rows if status in SUCCESS_TASK_STATUSES)
            running = sum(1 for status, _, _ in rows if status == TaskStatus.RUNNING)
            pending = sum(1 for status, _, _ in rows if status == TaskStatus.PENDING)
            retryable_failed = sum(
                1
                for status, retries_done, max_retries in rows
                if status == TaskStatus.FAILED and retries_done < max_retries
            )
            permanent_failed = sum(
                1
                for status, retries_done, max_retries in rows
                if status == TaskStatus.FAILED and retries_done >= max_retries
            )

            if completed == total:
                wallet.status = WalletStatus.COMPLETED
            elif running > 0:
                wallet.status = WalletStatus.IN_PROGRESS
            elif pending > 0 or retryable_failed > 0:
                wallet.status = WalletStatus.PENDING
            elif permanent_failed > 0:
                wallet.status = WalletStatus.FAILED
            else:
                wallet.status = WalletStatus.PENDING

            await session.commit()
            return wallet.status
