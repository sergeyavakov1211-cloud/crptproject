from __future__ import annotations

import enum
from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, Enum, ForeignKey, Index, Integer, LargeBinary, String, Text, UniqueConstraint, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


def _enum_values(enum_cls: type[enum.Enum]) -> list[str]:
    return [str(member.value) for member in enum_cls]


class WalletStatus(str, enum.Enum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED = "failed"


class TaskStatus(str, enum.Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"


TERMINAL_TASK_STATUSES = frozenset({TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.SKIPPED})
SUCCESS_TASK_STATUSES = frozenset({TaskStatus.COMPLETED, TaskStatus.SKIPPED})


class Wallet(Base):
    __tablename__ = "wallets"
    __table_args__ = (Index("ix_wallets_status", "status"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    address: Mapped[str] = mapped_column(String(128), unique=True, nullable=False, index=True)
    private_key: Mapped[bytes] = mapped_column(LargeBinary, nullable=False, index=True)
    salt: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    proxy: Mapped[str | None] = mapped_column(String(512), nullable=True)
    status: Mapped[WalletStatus] = mapped_column(
        Enum(WalletStatus, name="wallet_status", values_callable=_enum_values),
        nullable=False,
        default=WalletStatus.PENDING,
    )

    # Existing wallet payload fields reused by current modules.
    name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    evm_address: Mapped[str | None] = mapped_column(String(128), nullable=True)
    canopy_address: Mapped[str | None] = mapped_column(String(256), nullable=True)
    referral_code: Mapped[str | None] = mapped_column(String(255), nullable=True)
    claim_rule_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    daily_checkin_rule_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    daily_checkin_referral_code: Mapped[str | None] = mapped_column(String(255), nullable=True)
    tx_referer: Mapped[str | None] = mapped_column(String(512), nullable=True)
    verify_tx_chain_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    twitter_auth_token: Mapped[str | None] = mapped_column(String(512), nullable=True)
    twitter_ct0: Mapped[str | None] = mapped_column(String(512), nullable=True)
    twitter_har_file: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    twitter_proxy: Mapped[str | None] = mapped_column(String(512), nullable=True)
    raw_transaction: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    tx_template: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    extra_data: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    tasks: Mapped[list["WalletTask"]] = relationship(
        back_populates="wallet",
        cascade="all, delete-orphan",
        lazy="selectin",
    )


class WalletTask(Base):
    __tablename__ = "wallet_tasks"
    __table_args__ = (
        UniqueConstraint("wallet_id", "task_name", name="uq_wallet_tasks_wallet_id_task_name"),
        Index("ix_wallet_tasks_status", "status"),
        Index("ix_wallet_tasks_task_name", "task_name"),
        Index("ix_wallet_tasks_execution_order", "execution_order"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    wallet_id: Mapped[int] = mapped_column(ForeignKey("wallets.id", ondelete="CASCADE"), nullable=False, index=True)
    task_name: Mapped[str] = mapped_column(String(255), nullable=False)
    module_name: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[TaskStatus] = mapped_column(
        Enum(TaskStatus, name="task_status", values_callable=_enum_values),
        nullable=False,
        default=TaskStatus.PENDING,
    )
    retries_done: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_retries: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    execution_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    wallet: Mapped[Wallet] = relationship(back_populates="tasks")
