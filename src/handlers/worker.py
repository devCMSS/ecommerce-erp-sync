"""Order sync worker: SQS batch -> ERP (RESTlet or legacy SOAP) -> DynamoDB state.

Uses SQS *partial batch responses*: the function returns
``{"batchItemFailures": [{"itemIdentifier": <messageId>}, ...]}`` so only the
failed messages are retried. Without it, one bad order would make Lambda retry
the whole batch, re-sending orders that already succeeded.

Per message:

* success                -> state ``synced`` (with the NetSuite internal id), ack
* permanent error (4xx)  -> state ``failed``, copy to DLQ with the error, ack
* transient error        -> state ``pending`` + last error, extend visibility
                            (honoring Retry-After), report as batch item failure;
                            after ``maxReceiveCount`` receives SQS moves it to the DLQ
"""

from __future__ import annotations

import enum
from collections.abc import Callable
from typing import Any

from aws_lambda_powertools import Logger
from pydantic import ValidationError

from sync.dlq import lambda_attributes_to_api, send_to_dlq
from sync.models import Order
from sync.retry import PermanentError, TransientError, queue_backoff_seconds
from sync.runtime import Runtime, get_runtime
from sync.secret_store import SecretNotFound
from sync.targets import build_erp_client

logger = Logger()


class Outcome(enum.Enum):
    ACK = "ack"
    RETRY = "retry"


# Stop starting new ERP calls when less than this is left before the Lambda
# timeout; unprocessed records are reported as failures and redelivered.
TIME_SAFETY_MARGIN_MS = 20_000


@logger.inject_lambda_context(clear_state=True)
def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    remaining = getattr(context, "get_remaining_time_in_millis", None)
    return handle(event, get_runtime(), remaining_ms=remaining)


def handle(
    event: dict[str, Any],
    rt: Runtime,
    *,
    remaining_ms: Callable[[], int] | None = None,
) -> dict[str, Any]:
    failures: list[dict[str, str]] = []
    for record in event.get("Records", []):
        if remaining_ms is not None and remaining_ms() < TIME_SAFETY_MARGIN_MS:
            logger.warning("near timeout; deferring record", extra={"message_id": record.get("messageId")})
            failures.append({"itemIdentifier": record["messageId"]})
            continue
        try:
            outcome = process_record(record, rt)
        except Exception:
            logger.exception("unexpected error processing record", extra={"message_id": record.get("messageId")})
            outcome = Outcome.RETRY
        if outcome is Outcome.RETRY:
            failures.append({"itemIdentifier": record["messageId"]})
    logger.info("batch processed", extra={"records": len(event.get("Records", [])), "failures": len(failures)})
    return {"batchItemFailures": failures}


def _dead_letter(record: dict[str, Any], rt: Runtime, code: str, message: str) -> None:
    send_to_dlq(
        rt.sqs,
        rt.settings.dlq_url,
        record["body"],
        lambda_attributes_to_api(record.get("messageAttributes", {})),
        error_code=code,
        error_message=message,
    )


def process_record(record: dict[str, Any], rt: Runtime) -> Outcome:
    message_id = record["messageId"]
    receive_count = int(record.get("attributes", {}).get("ApproximateReceiveCount", "1"))

    try:
        order = Order.model_validate_json(record["body"])
    except ValidationError as exc:
        logger.error("message body is not a valid order", extra={"message_id": message_id})
        _dead_letter(record, rt, "INVALID_MESSAGE", f"{exc.error_count()} validation error(s)")
        return Outcome.ACK

    log = {"message_id": message_id, "external_id": order.external_id, "tenant": order.tenant_id}
    attempt = rt.state.start_attempt(order)
    if attempt is None:
        logger.info("order already synced; duplicate delivery acknowledged", extra=log)
        return Outcome.ACK

    try:
        try:
            erp_config = rt.secrets.get(order.tenant_id, "erp")
        except SecretNotFound as exc:
            raise PermanentError(f"no ERP config secret for tenant {order.tenant_id}", code="CONFIG") from exc
        result = build_erp_client(erp_config, rt.http).push_order(order)
    except PermanentError as exc:
        logger.warning("permanent failure; sending to DLQ", extra={**log, "code": exc.code, "attempt": attempt})
        rt.state.mark_failed(order.state_key, exc.code, str(exc))
        _dead_letter(record, rt, exc.code, str(exc))
        return Outcome.ACK
    except TransientError as exc:
        if receive_count >= rt.settings.max_receive_count:
            logger.error("retries exhausted; SQS will move message to DLQ", extra={**log, "code": exc.code})
            rt.state.mark_failed(order.state_key, exc.code, f"retries exhausted after {receive_count} receives: {exc}")
            return Outcome.RETRY
        delay = queue_backoff_seconds(receive_count, exc.retry_after)
        logger.warning("transient failure; will retry", extra={**log, "code": exc.code, "delay_seconds": delay})
        rt.state.mark_retrying(order.state_key, exc.code, str(exc))
        _extend_visibility(rt, record, delay)
        return Outcome.RETRY

    rt.state.mark_synced(order.state_key, result)
    logger.info(
        "order synced",
        extra={**log, "internal_id": result.internal_id, "duplicate": result.duplicate, "target": result.target},
    )
    return Outcome.ACK


def _extend_visibility(rt: Runtime, record: dict[str, Any], seconds: int) -> None:
    """Best effort: if this fails the message simply comes back after the queue default."""
    try:
        rt.sqs.change_message_visibility(
            QueueUrl=rt.settings.order_queue_url,
            ReceiptHandle=record["receiptHandle"],
            VisibilityTimeout=seconds,
        )
    except Exception:
        logger.warning("could not change message visibility", extra={"message_id": record.get("messageId")})
