from __future__ import annotations

import json
import time

import pytest
import respx

from conftest import MAGENTO_BASE, SHOP_DOMAIN, FakeLambdaContext, fulfillment_event, load_fixture
from handlers import fulfillment
from sync.models import Order, SyncResult
from sync.normalize import normalize_magento, normalize_shopify, parse_json
from sync.runtime import Runtime
from sync.state import FULFILLED, PENDING, SYNCED

SHOPIFY_API = f"https://{SHOP_DOMAIN}/admin/api/2025-10"
EVENT_BODY = load_fixture("fulfillment_event.json")


def synced_order(runtime: Runtime, *, source: str = "shopify", internal_id: str = "48213") -> Order:
    if source == "shopify":
        order = normalize_shopify(parse_json(load_fixture("shopify_order.json")), "acme")
    else:
        order = normalize_magento(parse_json(load_fixture("magento_order.json")), "acme")
    runtime.state.start_attempt(order)
    runtime.state.mark_synced(order.state_key, SyncResult(internal_id=internal_id))
    return order


def mock_shopify(fulfillment_orders: list[dict] | None = None) -> tuple[respx.Route, respx.Route]:
    listing = respx.get(f"{SHOPIFY_API}/orders/5820193847123/fulfillment_orders.json").respond(
        200, json={"fulfillment_orders": fulfillment_orders or [{"id": 1046000001, "status": "open"}]}
    )
    create = respx.post(f"{SHOPIFY_API}/fulfillments.json").respond(201, json={"fulfillment": {"id": 255858046}})
    return listing, create


@respx.mock
def test_shopify_fulfillment_is_created_and_state_updated(runtime: Runtime) -> None:
    order = synced_order(runtime)
    _, create = mock_shopify()

    response = fulfillment.handle(fulfillment_event(EVENT_BODY), runtime)

    assert response["statusCode"] == 200
    assert json.loads(response["body"]) == {"status": "fulfilled", "storefrontFulfillmentId": "255858046"}
    sent = json.loads(create.calls.last.request.content)["fulfillment"]
    assert sent["line_items_by_fulfillment_order"] == [{"fulfillment_order_id": 1046000001}]
    assert sent["tracking_info"]["number"] == "1Z999AA10123456784"
    assert sent["tracking_info"]["company"] == "UPS"
    assert create.calls.last.request.headers["x-shopify-access-token"] == "test-admin-token"

    state = runtime.state.get(order.state_key)
    assert state["status"] == FULFILLED
    assert state["fulfillment_ids"] == {"IF-20931"}
    assert state["tracking_numbers"] == ["1Z999AA10123456784"]


@respx.mock
def test_repeated_callback_is_idempotent(runtime: Runtime) -> None:
    synced_order(runtime)
    _, create = mock_shopify()
    fulfillment.handle(fulfillment_event(EVENT_BODY), runtime)
    again = fulfillment.handle(fulfillment_event(EVENT_BODY), runtime)
    assert again["statusCode"] == 200
    assert json.loads(again["body"])["status"] == "duplicate"
    assert create.call_count == 1


@respx.mock
def test_already_closed_shopify_order_is_treated_as_done(runtime: Runtime) -> None:
    synced_order(runtime)
    _, create = mock_shopify([{"id": 1, "status": "closed"}])
    response = fulfillment.handle(fulfillment_event(EVENT_BODY), runtime)
    assert response["statusCode"] == 200
    assert create.call_count == 0


@respx.mock
def test_magento_shipment_is_created(runtime: Runtime) -> None:
    synced_order(runtime, source="magento", internal_id="99")
    route = respx.post(f"{MAGENTO_BASE}/rest/V1/order/3187/ship").respond(200, json="512")
    body = json.dumps(
        {
            "externalId": "SHOP-magento-3187",
            "internalId": "99",
            "fulfillmentId": "IF-5",
            "shippedAt": "2026-11-24T10:00:00Z",
            "tracking": [{"number": "9400100000000000000000", "carrier": "USPS"}],
        }
    ).encode()

    response = fulfillment.handle(fulfillment_event(body), runtime)

    assert response["statusCode"] == 200
    assert json.loads(response["body"])["storefrontFulfillmentId"] == "512"
    request = route.calls.last.request
    assert request.headers["authorization"] == "Bearer test-integration-token"
    assert json.loads(request.content)["tracks"] == [
        {"track_number": "9400100000000000000000", "title": "USPS", "carrier_code": "custom"}
    ]


def test_bad_or_stale_signature_is_rejected(runtime: Runtime) -> None:
    synced_order(runtime)
    assert fulfillment.handle(fulfillment_event(EVENT_BODY, secret="guess"), runtime)["statusCode"] == 401
    stale = fulfillment_event(EVENT_BODY, timestamp=int(time.time()) - 3600)
    assert fulfillment.handle(stale, runtime)["statusCode"] == 401


def test_unknown_order_is_404(runtime: Runtime) -> None:
    response = fulfillment.handle(fulfillment_event(EVENT_BODY), runtime)
    assert response["statusCode"] == 404
    assert json.loads(response["body"])["code"] == "ORDER_UNKNOWN"


def test_order_not_yet_synced_is_409(runtime: Runtime) -> None:
    order = normalize_shopify(parse_json(load_fixture("shopify_order.json")), "acme")
    runtime.state.start_attempt(order)
    response = fulfillment.handle(fulfillment_event(EVENT_BODY), runtime)
    assert response["statusCode"] == 409
    assert json.loads(response["body"])["orderStatus"] == PENDING


def test_internal_id_mismatch_is_409(runtime: Runtime) -> None:
    synced_order(runtime, internal_id="11111")
    response = fulfillment.handle(fulfillment_event(EVENT_BODY), runtime)
    assert json.loads(response["body"])["code"] == "INTERNAL_ID_MISMATCH"


@respx.mock
def test_storefront_outage_returns_503_and_keeps_state(runtime: Runtime) -> None:
    order = synced_order(runtime)
    respx.get(f"{SHOPIFY_API}/orders/5820193847123/fulfillment_orders.json").respond(503)
    response = fulfillment.handle(fulfillment_event(EVENT_BODY), runtime)
    assert response["statusCode"] == 503
    assert runtime.state.get(order.state_key)["status"] == SYNCED


@respx.mock
def test_storefront_rejection_returns_422(runtime: Runtime) -> None:
    synced_order(runtime)
    respx.get(f"{SHOPIFY_API}/orders/5820193847123/fulfillment_orders.json").respond(403, json={"errors": "scope"})
    response = fulfillment.handle(fulfillment_event(EVENT_BODY), runtime)
    assert response["statusCode"] == 422
    assert json.loads(response["body"])["code"] == "STOREFRONT_REJECTED"


@respx.mock
def test_lambda_entry_point(runtime: Runtime, monkeypatch: pytest.MonkeyPatch) -> None:
    synced_order(runtime)
    mock_shopify()
    monkeypatch.setattr(fulfillment, "get_runtime", lambda: runtime)
    assert fulfillment.handler(fulfillment_event(EVENT_BODY), FakeLambdaContext())["statusCode"] == 200
