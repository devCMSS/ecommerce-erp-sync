"""DynamoDB persistence: webhook idempotency records and per-order sync state.

Two tables with different lifecycles:

* **Idempotency table** (``pk`` = ``tenant#source#orderId``, TTL on ``expires_at``):
  short-lived dedupe of webhook deliveries. Storefronts retry webhooks and may
  deliver the same event more than once; a conditional put makes the first
  delivery win and turns the rest into cheap acknowledgements.
* **State table** (``pk`` = ``tenant#externalId``): the long-lived audit trail of
  each order's sync (status, ERP internal id, attempts, last error, fulfillments).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from botocore.exceptions import ClientError

from sync.models import Order, SyncResult

PENDING = "pending"
SYNCED = "synced"
FAILED = "failed"
FULFILLED = "fulfilled"

RECEIVED = "received"
ENQUEUED = "enqueued"


def _is_conditional_failure(exc: ClientError) -> bool:
    return exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException"


class IdempotencyStore:
    """Claim-then-confirm idempotency for webhook ingest.

    ``claim`` writes ``status=received``; after the SQS send succeeds,
    ``mark_enqueued`` flips it. If the Lambda dies between the two steps the record
    stays ``received`` and, once older than ``stale_after_seconds``, the next
    webhook retry is allowed to reclaim it, so a crash can never silently drop an
    order. If the send fails we ``release`` the claim and return 5xx, so the
    storefront retries.
    """

    def __init__(
        self,
        table: Any,
        *,
        ttl_days: int = 30,
        stale_after_seconds: int = 300,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._table = table
        self._ttl_seconds = ttl_days * 86_400
        self._stale_after = stale_after_seconds
        self._clock = clock

    @staticmethod
    def key_for(order: Order) -> str:
        return f"{order.tenant_id}#{order.source}#{order.source_order_id}"

    def claim(self, key: str) -> bool:
        now = int(self._clock())
        try:
            self._table.put_item(
                Item={
                    "pk": key,
                    "status": RECEIVED,
                    "created_at": now,
                    "expires_at": now + self._ttl_seconds,
                },
                ConditionExpression="attribute_not_exists(pk) OR (#s = :received AND created_at < :stale)",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={":received": RECEIVED, ":stale": now - self._stale_after},
            )
        except ClientError as exc:
            if _is_conditional_failure(exc):
                return False
            raise
        return True

    def mark_enqueued(self, key: str, message_id: str) -> None:
        self._table.update_item(
            Key={"pk": key},
            UpdateExpression="SET #s = :enqueued, message_id = :mid",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":enqueued": ENQUEUED, ":mid": message_id},
        )

    def release(self, key: str) -> None:
        try:
            self._table.delete_item(
                Key={"pk": key},
                ConditionExpression="#s = :received",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={":received": RECEIVED},
            )
        except ClientError as exc:
            if not _is_conditional_failure(exc):
                raise

    def get(self, key: str) -> dict[str, Any] | None:
        return self._table.get_item(Key={"pk": key}, ConsistentRead=True).get("Item")


class SyncStateRepository:
    def __init__(self, table: Any, *, clock: Callable[[], float] = time.time) -> None:
        self._table = table
        self._clock = clock

    def _now(self) -> int:
        return int(self._clock())

    def get(self, key: str) -> dict[str, Any] | None:
        return self._table.get_item(Key={"pk": key}, ConsistentRead=True).get("Item")

    def start_attempt(self, order: Order) -> int | None:
        """Record a new attempt. Returns the attempt number, or None if already synced."""
        now = self._now()
        try:
            response = self._table.update_item(
                Key={"pk": order.state_key},
                UpdateExpression=(
                    "SET #s = :pending, tenant_id = :tenant, external_id = :ext, #src = :src, "
                    "source_order_id = :soid, updated_at = :now, created_at = if_not_exists(created_at, :now) "
                    "ADD attempts :one"
                ),
                ConditionExpression="attribute_not_exists(#s) OR NOT (#s IN (:synced, :fulfilled))",
                ExpressionAttributeNames={"#s": "status", "#src": "source"},
                ExpressionAttributeValues={
                    ":pending": PENDING,
                    ":synced": SYNCED,
                    ":fulfilled": FULFILLED,
                    ":tenant": order.tenant_id,
                    ":ext": order.external_id,
                    ":src": order.source,
                    ":soid": order.source_order_id,
                    ":now": now,
                    ":one": 1,
                },
                ReturnValues="UPDATED_NEW",
            )
        except ClientError as exc:
            if _is_conditional_failure(exc):
                return None
            raise
        return int(response["Attributes"]["attempts"])

    def mark_synced(self, key: str, result: SyncResult) -> None:
        self._table.update_item(
            Key={"pk": key},
            UpdateExpression=(
                "SET #s = :synced, netsuite_internal_id = :iid, #tgt = :target, "
                "erp_duplicate = :dup, synced_at = :now, updated_at = :now "
                "REMOVE last_error, last_error_code"
            ),
            ExpressionAttributeNames={"#s": "status", "#tgt": "target"},
            ExpressionAttributeValues={
                ":synced": SYNCED,
                ":iid": result.internal_id,
                ":target": result.target,
                ":dup": result.duplicate,
                ":now": self._now(),
            },
        )

    def _set_error(self, key: str, status: str, code: str, message: str) -> None:
        self._table.update_item(
            Key={"pk": key},
            UpdateExpression="SET #s = :status, last_error = :err, last_error_code = :code, updated_at = :now",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={
                ":status": status,
                ":err": message[:1000],
                ":code": code,
                ":now": self._now(),
            },
        )

    def mark_retrying(self, key: str, code: str, message: str) -> None:
        self._set_error(key, PENDING, code, message)

    def mark_failed(self, key: str, code: str, message: str) -> None:
        self._set_error(key, FAILED, code, message)

    def mark_fulfilled(self, key: str, fulfillment_id: str, storefront_ref: str, tracking: list[str]) -> bool:
        """Record a fulfillment. Returns False if this fulfillment id was already applied."""
        try:
            self._table.update_item(
                Key={"pk": key},
                UpdateExpression=(
                    "SET #s = :fulfilled, last_fulfillment_id = :fid, storefront_fulfillment_id = :ref, "
                    "tracking_numbers = :tracking, fulfilled_at = :now, updated_at = :now "
                    "ADD fulfillment_ids :fidset"
                ),
                ConditionExpression=(
                    "#s IN (:synced, :fulfilled) AND "
                    "(attribute_not_exists(fulfillment_ids) OR NOT contains(fulfillment_ids, :fid))"
                ),
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={
                    ":fulfilled": FULFILLED,
                    ":synced": SYNCED,
                    ":fid": fulfillment_id,
                    ":fidset": {fulfillment_id},
                    ":ref": storefront_ref,
                    ":tracking": tracking,
                    ":now": self._now(),
                },
            )
        except ClientError as exc:
            if _is_conditional_failure(exc):
                return False
            raise
        return True
