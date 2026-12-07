"""Fulfillment callback: ERP -> API Gateway -> storefront shipment -> DynamoDB state.

Route: ``POST /erp/{tenant}/fulfillments``. The ERP signs the request with the
tenant's shared ``erp`` secret (see :func:`sync.signatures.verify_erp`).

Status codes are chosen so the ERP-side sender knows whether to retry:
2xx done (or already done), 401/404/409/422 do not retry, 503 retry later.
"""

from __future__ import annotations

from typing import Any

from aws_lambda_powertools import Logger
from pydantic import ValidationError

from handlers.http import headers, path_param, raw_body, respond, validation_details
from sync.models import FulfillmentEvent, is_valid_tenant_id, parse_external_id
from sync.retry import PermanentError, TransientError
from sync.runtime import Runtime, get_runtime
from sync.secret_store import SecretNotFound
from sync.signatures import verify_erp
from sync.state import FULFILLED, SYNCED
from sync.targets import build_storefront_client

logger = Logger()


@logger.inject_lambda_context(clear_state=True)
def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    return handle(event, get_runtime())


def handle(event: dict[str, Any], rt: Runtime) -> dict[str, Any]:
    tenant = path_param(event, "tenant")
    if tenant is None or not is_valid_tenant_id(tenant):
        return respond(404, {"status": "error", "code": "NOT_FOUND"})
    logger.append_keys(tenant=tenant)

    body = raw_body(event)
    hdrs = headers(event)
    try:
        secret = rt.secrets.get(tenant, "webhook").get("erp", "")
    except SecretNotFound:
        return respond(401, {"status": "error", "code": "UNAUTHORIZED"})
    if not verify_erp(
        body,
        hdrs.get("x-erp-timestamp"),
        hdrs.get("x-erp-signature"),
        secret,
        max_skew_seconds=rt.settings.callback_max_skew_seconds,
    ):
        logger.warning("fulfillment signature rejected")
        return respond(401, {"status": "error", "code": "UNAUTHORIZED"})

    try:
        fulfillment = FulfillmentEvent.model_validate_json(body)
    except ValidationError as exc:
        return respond(422, {"status": "error", "code": "VALIDATION", "details": validation_details(exc)})

    source, order_id = parse_external_id(fulfillment.external_id)
    key = f"{tenant}#{fulfillment.external_id}"
    logger.append_keys(external_id=fulfillment.external_id, fulfillment_id=fulfillment.fulfillment_id)

    state = rt.state.get(key)
    if state is None:
        return respond(404, {"status": "error", "code": "ORDER_UNKNOWN"})
    if state.get("status") not in (SYNCED, FULFILLED):
        return respond(409, {"status": "error", "code": "NOT_SYNCED", "orderStatus": state.get("status")})
    if state.get("netsuite_internal_id") != fulfillment.internal_id:
        return respond(409, {"status": "error", "code": "INTERNAL_ID_MISMATCH"})
    if fulfillment.fulfillment_id in state.get("fulfillment_ids", set()):
        return respond(200, {"status": "duplicate", "storefrontFulfillmentId": state.get("storefront_fulfillment_id")})

    try:
        client = build_storefront_client(source, rt.secrets.get(tenant, "storefront"), rt.http)
        reference = client.create_fulfillment(order_id, fulfillment)
    except SecretNotFound:
        logger.error("no storefront secret for tenant")
        return respond(503, {"status": "error", "code": "CONFIG"})
    except TransientError as exc:
        logger.warning("storefront temporarily unavailable", extra={"code": exc.code})
        return respond(503, {"status": "error", "code": exc.code})
    except PermanentError as exc:
        logger.error("storefront rejected fulfillment", extra={"code": exc.code})
        return respond(422, {"status": "error", "code": "STOREFRONT_REJECTED", "message": str(exc)[:300]})

    applied = rt.state.mark_fulfilled(
        key, fulfillment.fulfillment_id, reference, [t.number for t in fulfillment.tracking]
    )
    logger.info("fulfillment pushed to storefront", extra={"storefront_ref": reference, "applied": applied})
    return respond(200, {"status": "fulfilled" if applied else "duplicate", "storefrontFulfillmentId": reference})
