"""NetSuite RESTlet client.

Contract (implemented by the sibling SuiteScript project):

* ``200 {"status": "created",   "internalId": "<id>"}``
* ``200 {"status": "duplicate", "internalId": "<id>"}``  (idempotent on externalId)
* ``400 {"status": "error", "code": "VALIDATION", "message": "..."}``
* ``404 {"status": "error", "code": "SKU_NOT_FOUND", "sku": "..."}``

Anything else is classified by :func:`sync.retry.classify_status`.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx

from sync.models import Order, SyncResult, to_restlet_payload
from sync.oauth1 import TbaCredentials, authorization_header
from sync.retry import (
    Decision,
    PermanentError,
    RetryPolicy,
    TransientError,
    call_with_retries,
    classify_status,
    parse_retry_after,
)


class RestletClient:
    def __init__(
        self,
        restlet_url: str,
        creds: TbaCredentials,
        http: httpx.Client,
        *,
        policy: RetryPolicy | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        self.restlet_url = restlet_url
        self.creds = creds
        self.http = http
        self.policy = policy or RetryPolicy()
        self._sleep = sleep

    def push_order(self, order: Order) -> SyncResult:
        payload = to_restlet_payload(order)
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        kwargs: dict[str, Any] = {}
        if self._sleep is not None:
            kwargs["sleep"] = self._sleep
        return call_with_retries(lambda: self._post_once(body), self.policy, **kwargs)

    def _post_once(self, body: bytes) -> SyncResult:
        # A fresh nonce and timestamp per attempt: NetSuite rejects replayed nonces.
        headers = {
            "Authorization": authorization_header("POST", self.restlet_url, self.creds),
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        try:
            response = self.http.post(self.restlet_url, content=body, headers=headers)
        except httpx.TimeoutException as exc:
            # The RESTlet is idempotent on externalId, so retrying after an
            # ambiguous timeout is safe: a second call answers "duplicate".
            raise TransientError(f"timeout calling RESTlet: {exc}", code="TIMEOUT") from exc
        except httpx.TransportError as exc:
            raise TransientError(f"network error calling RESTlet: {exc}", code="NETWORK") from exc
        return self._interpret(response)

    @staticmethod
    def _interpret(response: httpx.Response) -> SyncResult:
        decision = classify_status(response.status_code)
        data = _json_or_empty(response)

        if decision is Decision.RETRY:
            raise TransientError(
                f"RESTlet returned HTTP {response.status_code}",
                code=f"HTTP_{response.status_code}",
                status_code=response.status_code,
                retry_after=parse_retry_after(response.headers.get("Retry-After")),
            )
        if decision is Decision.PERMANENT:
            code = str(data.get("code") or f"HTTP_{response.status_code}")
            if code == "SKU_NOT_FOUND":
                message = f"SKU not found in NetSuite: {data.get('sku', '?')}"
            else:
                message = str(data.get("message") or f"RESTlet returned HTTP {response.status_code}")
            raise PermanentError(message, code=code, status_code=response.status_code)

        status = data.get("status")
        internal_id = data.get("internalId")
        if status in ("created", "duplicate") and internal_id:
            return SyncResult(internal_id=str(internal_id), duplicate=status == "duplicate", target="restlet")
        raise PermanentError(
            f"unexpected RESTlet response body: {str(data)[:200]}",
            code="UNEXPECTED_RESPONSE",
            status_code=response.status_code,
        )


def _json_or_empty(response: httpx.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}
