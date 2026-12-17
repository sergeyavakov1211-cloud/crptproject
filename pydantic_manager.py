from __future__ import annotations

import os
from typing import Any, Sequence, TypeVar

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

T = TypeVar("T")


def _as_bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


class SliceRange(BaseModel):
    start: int | None = Field(default=None, ge=0)
    end: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _validate_bounds(self) -> "SliceRange":
        if self.start is not None and self.end is not None and self.end < self.start:
            raise ValueError("SliceRange.end must be greater than or equal to SliceRange.start.")
        return self

    @classmethod
    def from_slice_text(cls, raw_value: str | None) -> "SliceRange":
        if raw_value is None or not raw_value.strip():
            return cls()
        value = raw_value.strip()
        if ":" not in value:
            start = int(value)
            return cls(start=start)
        left, right = value.split(":", 1)
        start = int(left) if left.strip() else None
        end = int(right) if right.strip() else None
        return cls(start=start, end=end)

    def apply(self, items: Sequence[T]) -> list[T]:
        start = self.start
        end = self.end
        return list(items)[start:end]


class DBManagerConfig(BaseModel):
    database_url: str = "sqlite+aiosqlite:///canopy_tasks.db"
    echo_sql: bool = False
    encryption_secret: str = Field(default="change-me", min_length=8)
    default_max_retries: int = Field(default=1, ge=0)
    shuffle_wallets: bool = False
    shuffle_tasks: bool = False
    wallet_range: SliceRange = Field(default_factory=SliceRange)
    task_range: SliceRange = Field(default_factory=SliceRange)

    @classmethod
    def from_env(cls) -> "DBManagerConfig":
        try:
            return cls(
                database_url=os.getenv("DB_URL", "sqlite+aiosqlite:///canopy_tasks.db"),
                echo_sql=_as_bool(os.getenv("DB_ECHO_SQL"), False),
                encryption_secret=os.getenv("DB_ENCRYPTION_SECRET", "change-me"),
                default_max_retries=int(os.getenv("DB_DEFAULT_MAX_RETRIES", "1")),
                shuffle_wallets=_as_bool(os.getenv("DB_SHUFFLE_WALLETS"), False),
                shuffle_tasks=_as_bool(os.getenv("DB_SHUFFLE_TASKS"), False),
                wallet_range=SliceRange.from_slice_text(os.getenv("DB_WALLET_RANGE")),
                task_range=SliceRange.from_slice_text(os.getenv("DB_TASK_RANGE")),
            )
        except ValidationError as exc:
            raise ValueError(f"Invalid DB manager config from env: {exc}") from exc

    @classmethod
    def from_project_settings(cls, settings: Any) -> "DBManagerConfig":
        wallet_range_raw = getattr(settings, "db_wallet_range", "")
        task_range_raw = getattr(settings, "db_task_range", "")
        return cls(
            database_url=str(getattr(settings, "db_url", "sqlite+aiosqlite:///canopy_tasks.db")),
            echo_sql=bool(getattr(settings, "db_echo_sql", False)),
            encryption_secret=str(getattr(settings, "db_encryption_secret", "change-me")),
            default_max_retries=int(
                getattr(
                    settings,
                    "db_default_max_retries",
                    getattr(settings, "module_retries_on_error", 1),
                )
            ),
            shuffle_wallets=bool(
                getattr(settings, "db_shuffle_wallets", getattr(settings, "shuffle_wallets", False))
            ),
            shuffle_tasks=bool(getattr(settings, "db_shuffle_tasks", False)),
            wallet_range=SliceRange.from_slice_text(str(wallet_range_raw) if wallet_range_raw is not None else ""),
            task_range=SliceRange.from_slice_text(str(task_range_raw) if task_range_raw is not None else ""),
        )


class WalletSeed(BaseModel):
    model_config = ConfigDict(extra="allow")

    private_key: str
    proxy: str | None = None
    name: str | None = None
    evm_address: str | None = None
    canopy_address: str | None = None
    referral_code: str | None = None
    claim_rule_id: str | None = None
    daily_checkin_rule_id: str | None = None
    daily_checkin_referral_code: str | None = None
    tx_referer: str | None = None
    verify_tx_chain_id: int | None = None
    twitter_auth_token: str | None = None
    twitter_ct0: str | None = None
    twitter_har_file: str | None = None
    twitter_proxy: str | None = None
    raw_transaction: dict[str, Any] | None = None
    tx_template: dict[str, Any] | None = None

    def extra_payload(self) -> dict[str, Any]:
        return dict(self.model_extra or {})
