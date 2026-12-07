"""Webhook ingest: API Gateway -> verify -> normalize -> dedupe -> SQS -> 202.

The function does the minimum needed to accept an order durably and answers in
milliseconds. Shopify, for example, expects a response within a few seconds and
retries otherwise; all slow work (the ERP call) happens in the worker.

Routes: ``POST /webhooks/{platform}/{tenant}`` with platform ``shopify`` or ``magento``.
"""

from __future__ import annotations

from typing import Any

from aws_lambda_powertools import Logger
from pydantic import ValidationError

from handlers.http import headers, path_param, raw_body, respond, validation_details
from sync.models import Source, is_valid_tenant_id
from sync.normalize import NormalizationError, normalize, parse_json
from sync.runtime import Runtime, get_runtime
from sync.secret_store import SecretNotFound
from sync.signatures import verify_magento, verify_shopify
from sync.state import IdempotencyStore

logger = Logger()

SHOPIFY_ORDER_TOPICS = frozenset({"orders/create", "orders/paid"})


@logger.inject_lambda_context(clear_state=True)
def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    return handle(event, get_runtime())


def handle(event: dict[str, Any], rt: Runtime) -> dict[str, Any]:
    platform = path_param(event, "platform")
    tenant = path_param(event, "tenant")
    if platform not in ("shopify", "magento") or tenant is None or not is_valid_tenant_id(tenant):
        return respond(404, {"status": "error", "code": "NOT_FOUND"})
    source: Source = "shopify" if platform == "shopify" else "magento"
    logger.append_keys(tenant=tenant, source=source)

    body = raw_body(event)
    hdrs = headers(event)

    try:
        secrets = rt.secrets.get(tenant, "webhook")
    except SecretNotFound:
        logger.warning("no webhook secret for tenant")
        return respond(401, {"status": "error", "code": "UNAUTHORIZED"})

    if source == "shopify":
        verified = verify_shopify(body, hdrs.get("x-shopify-hmac-sha256"), secrets.get("shopify", ""))
    else:
        verified = verify_magento(body, hdrs.get("x-magento-signature"), secrets.get("magento", ""))
    if not verified:
        logger.warning("webhook signature rejected")
        return respond(401, {"status": "error", "code": "UNAUTHORIZED"})

    topic = hdrs.get("x-shopify-topic")
    if source == "shopify" and topic and topic not in SHOPIFY_ORDER_TOPICS:
        logger.info("ignoring non-order topic", extra={"topic": topic})
        return respond(200, {"status": "ignored", "topic": topic})

    try:
        order = normalize(source, parse_json(body), tenant)
    except ValidationError as exc:
        logger.warning("payload failed validation", extra={"errors": validation_details(exc)})
        return respond(422, {"status": "error", "code": "VALIDATION", "details": validation_details(exc)})
    except NormalizationError as exc:
        logger.warning("payload could not be normalized", extra={"reason": str(exc)})
        return respond(422, {"status": "error", "code": "VALIDATION", "message": str(exc)})

    logger.append_keys(external_id=order.external_id)
    key = IdempotencyStore.key_for(order)
    if not rt.idempotency.claim(key):
        logger.info("duplicate webhook acknowledged")
        return respond(200, {"status": "duplicate", "externalId": order.external_id})

    try:
        sent = rt.sqs.send_message(
            QueueUrl=rt.settings.order_queue_url,
            MessageBody=order.model_dump_json(),
            MessageAttributes={
                "tenant": {"DataType": "String", "StringValue": tenant},
                "source": {"DataType": "String", "StringValue": source},
                "external_id": {"DataType": "String", "StringValue": order.external_id},
            },
        )
    except Exception:
        # Give the claim back so the storefront's retry is not mistaken for a duplicate.
        logger.exception("enqueue failed; releasing idempotency claim")
        rt.idempotency.release(key)
        return respond(503, {"status": "error", "code": "UNAVAILABLE"})

    try:
        rt.idempotency.mark_enqueued(key, sent["MessageId"])
    except Exception:
        # The order is safely queued. Worst case a later retry re-enqueues it after
        # the stale window and the worker/RESTlet dedupe it.
        logger.exception("could not mark idempotency record as enqueued")

    logger.info("order accepted", extra={"message_id": sent["MessageId"]})
    return respond(202, {"status": "accepted", "externalId": order.external_id})
