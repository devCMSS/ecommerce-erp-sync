"""Per-tenant secrets from AWS Secrets Manager, with a small in-memory cache.

Each tenant has three secrets, split so every Lambda can be granted only what it
needs (least privilege):

``<prefix>/<tenant>/webhook``     read by ingest and fulfillment
    ``{"shopify": "...", "magento": "...", "erp": "..."}`` HMAC shared secrets.
``<prefix>/<tenant>/erp``         read by the worker only
    ``{"target": "restlet" | "soap", "account_id", "restlet_url", "consumer_key",
    "consumer_secret", "token_id", "token_secret", "soap": {"endpoint",
    "username", "password"}}``
``<prefix>/<tenant>/storefront``  read by fulfillment only
    ``{"shopify": {"shop_domain", "access_token", "api_version"},
    "magento": {"base_url", "access_token"}}``

Values are cached per warm Lambda container for ``ttl_seconds`` so a burst of
webhooks does not turn into a burst of GetSecretValue calls, while a rotated
secret is still picked up within minutes.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

from botocore.exceptions import ClientError


class SecretNotFound(LookupError):
    pass


class SecretStore:
    def __init__(
        self,
        client: Any,
        prefix: str,
        *,
        ttl_seconds: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = client
        self._prefix = prefix.rstrip("/")
        self._ttl = ttl_seconds
        self._clock = clock
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}

    def name_for(self, tenant_id: str, kind: str) -> str:
        return f"{self._prefix}/{tenant_id}/{kind}"

    def get(self, tenant_id: str, kind: str) -> dict[str, Any]:
        name = self.name_for(tenant_id, kind)
        cached = self._cache.get(name)
        now = self._clock()
        if cached is not None and now - cached[0] < self._ttl:
            return cached[1]
        try:
            response = self._client.get_secret_value(SecretId=name)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ResourceNotFoundException":
                raise SecretNotFound(name) from exc
            raise
        value = json.loads(response["SecretString"])
        if not isinstance(value, dict):
            raise ValueError(f"secret {name} must be a JSON object")
        self._cache[name] = (now, value)
        return value

    def clear(self) -> None:
        self._cache.clear()
