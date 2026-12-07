"""Lazily-built AWS clients and shared objects, reused across warm invocations.

Clients are created at first use (not at import time) so cold starts only pay for
what a given function touches, and tests can swap the whole runtime.
"""

from __future__ import annotations

import functools
from functools import cached_property
from typing import Any

import boto3
import httpx

from sync.config import Settings
from sync.secret_store import SecretStore
from sync.state import IdempotencyStore, SyncStateRepository


class Runtime:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @cached_property
    def _session(self) -> boto3.session.Session:
        return boto3.session.Session()

    @cached_property
    def sqs(self) -> Any:
        return self._session.client("sqs")

    @cached_property
    def _dynamodb(self) -> Any:
        return self._session.resource("dynamodb")

    @cached_property
    def secrets(self) -> SecretStore:
        return SecretStore(self._session.client("secretsmanager"), self.settings.secret_prefix)

    @cached_property
    def idempotency(self) -> IdempotencyStore:
        return IdempotencyStore(
            self._dynamodb.Table(self.settings.idempotency_table),
            ttl_days=self.settings.idempotency_ttl_days,
        )

    @cached_property
    def state(self) -> SyncStateRepository:
        return SyncStateRepository(self._dynamodb.Table(self.settings.state_table))

    @cached_property
    def http(self) -> httpx.Client:
        return httpx.Client(timeout=self.settings.http_timeout_seconds)


@functools.lru_cache(maxsize=1)
def get_runtime() -> Runtime:
    return Runtime(Settings.from_env())
