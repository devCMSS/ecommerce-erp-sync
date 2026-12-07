"""Runtime configuration read from environment variables.

Only non-secret values (resource names, limits) live in the environment. Secrets
are fetched from AWS Secrets Manager at runtime, see :mod:`sync.secret_store`.
"""

from __future__ import annotations

import os
from dataclasses import dataclass


def _env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None:
        raise RuntimeError(f"missing required environment variable {name}")
    return value


@dataclass(frozen=True)
class Settings:
    secret_prefix: str
    idempotency_table: str
    state_table: str
    order_queue_url: str
    dlq_url: str
    max_receive_count: int
    idempotency_ttl_days: int
    http_timeout_seconds: float
    callback_max_skew_seconds: int

    @classmethod
    def from_env(cls) -> Settings:
        return cls(
            secret_prefix=_env("SECRET_PREFIX", "ecommerce-erp-sync/dev"),
            idempotency_table=_env("IDEMPOTENCY_TABLE", ""),
            state_table=_env("STATE_TABLE", ""),
            order_queue_url=_env("ORDER_QUEUE_URL", ""),
            dlq_url=_env("DLQ_URL", ""),
            max_receive_count=int(_env("MAX_RECEIVE_COUNT", "5")),
            idempotency_ttl_days=int(_env("IDEMPOTENCY_TTL_DAYS", "30")),
            http_timeout_seconds=float(_env("HTTP_TIMEOUT_SECONDS", "10")),
            callback_max_skew_seconds=int(_env("CALLBACK_MAX_SKEW_SECONDS", "300")),
        )
