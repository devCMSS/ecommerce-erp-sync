"""End to end: webhook -> ingest -> SQS -> worker -> RESTlet -> fulfillment -> storefront.

AWS services are moto; the RESTlet and Shopify Admin API are respx mocks that
enforce the agreed contracts.
"""

from __future__ import annotations

import json

import httpx
import respx

from conftest import (
    RESTLET_URL,
    SHOP_DOMAIN,
    AwsResources,
    drain,
    fulfillment_event,
    load_fixture,
    receive_sqs_event,
    shopify_webhook_event,
)
from handlers import fulfillment, ingest, worker
from sync.runtime import Runtime
from sync.state import FULFILLED, SYNCED

RESTLET_KEYS = {"externalId", "orderDate", "currency", "customer", "shipTo", "items", "shippingCost", "source"}


def restlet_contract(request: httpx.Request) -> httpx.Response:
    """A stand-in RESTlet that validates the request shape like the SuiteScript side."""
    if not request.headers.get("authorization", "").startswith('OAuth realm="1234567_SB1"'):
        return httpx.Response(401, json={"status": "error", "code": "INVALID_LOGIN"})
    body = json.loads(request.content)
    if set(body) != RESTLET_KEYS or not body["items"]:
        return httpx.Response(400, json={"status": "error", "code": "VALIDATION", "message": "bad shape"})
    if any(not isinstance(i["quantity"], int) or not isinstance(i["unitPrice"], int | float) for i in body["items"]):
        return httpx.Response(400, json={"status": "error", "code": "VALIDATION", "message": "bad item"})
    return httpx.Response(200, json={"status": "created", "internalId": "48213"})


@respx.mock
def test_order_flows_from_shopify_webhook_to_erp_and_fulfillment_back(runtime: Runtime, aws: AwsResources) -> None:
    restlet = respx.post(RESTLET_URL).mock(side_effect=restlet_contract)
    api = f"https://{SHOP_DOMAIN}/admin/api/2025-10"
    respx.get(f"{api}/orders/5820193847123/fulfillment_orders.json").respond(
        200, json={"fulfillment_orders": [{"id": 1046000001, "status": "open"}]}
    )
    respx.post(f"{api}/fulfillments.json").respond(201, json={"fulfillment": {"id": 255858046}})

    # 1. Storefront delivers the webhook twice (at-least-once delivery).
    webhook = shopify_webhook_event(load_fixture("shopify_order.json"))
    assert ingest.handle(webhook, runtime)["statusCode"] == 202
    assert ingest.handle(webhook, runtime)["statusCode"] == 200

    # 2. Lambda's SQS trigger hands the batch to the worker.
    event = receive_sqs_event(aws.sqs, aws.queue_url)
    assert len(event["Records"]) == 1
    assert worker.handle(event, runtime) == {"batchItemFailures": []}
    assert restlet.call_count == 1
    sent = json.loads(restlet.calls.last.request.content)
    assert sent["externalId"] == "SHOP-shopify-5820193847123"
    assert sent["items"][0] == {"sku": "SOCK-TRL-M-CHR", "quantity": 3, "unitPrice": 12.99}

    state_key = "acme#SHOP-shopify-5820193847123"
    assert runtime.state.get(state_key)["status"] == SYNCED

    # 3. The ERP ships the order and calls back.
    callback = fulfillment.handle(fulfillment_event(load_fixture("fulfillment_event.json")), runtime)
    assert callback["statusCode"] == 200
    state = runtime.state.get(state_key)
    assert state["status"] == FULFILLED
    assert state["storefront_fulfillment_id"] == "255858046"
    assert drain(aws.sqs, aws.dlq_url) == []
