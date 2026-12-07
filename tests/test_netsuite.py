from __future__ import annotations

import json
from collections.abc import Iterator

import httpx
import pytest
import respx

from conftest import ERP_CONFIG, RESTLET_URL, load_fixture
from sync.models import Order, to_restlet_payload
from sync.netsuite import RestletClient
from sync.normalize import normalize_shopify, parse_json
from sync.oauth1 import TbaCredentials
from sync.retry import PermanentError, RetryPolicy, TransientError

CREDS = TbaCredentials(
    account_id=ERP_CONFIG["account_id"],
    consumer_key=ERP_CONFIG["consumer_key"],
    consumer_secret=ERP_CONFIG["consumer_secret"],
    token_id=ERP_CONFIG["token_id"],
    token_secret=ERP_CONFIG["token_secret"],
)


@pytest.fixture
def order() -> Order:
    return normalize_shopify(parse_json(load_fixture("shopify_order.json")), "acme")


@pytest.fixture
def slept() -> list[float]:
    return []


@pytest.fixture
def client(slept: list[float]) -> Iterator[RestletClient]:
    with httpx.Client() as http:
        yield RestletClient(RESTLET_URL, CREDS, http, policy=RetryPolicy(max_attempts=3), sleep=slept.append)


@respx.mock
def test_created_response_returns_internal_id_and_sends_contract_body(client: RestletClient, order: Order) -> None:
    route = respx.post(RESTLET_URL).respond(200, json={"status": "created", "internalId": "48213"})

    result = client.push_order(order)

    assert result.internal_id == "48213"
    assert result.duplicate is False
    request = route.calls.last.request
    assert json.loads(request.content) == to_restlet_payload(order)
    assert request.headers["content-type"] == "application/json"
    # script/deploy survive on the wire, and the TBA header is well-formed.
    assert request.url.params["script"] == "customscript_order_restlet"
    auth = request.headers["authorization"]
    assert auth.startswith('OAuth realm="1234567_SB1", ')
    assert 'oauth_signature_method="HMAC-SHA256"' in auth


@respx.mock
def test_duplicate_response_is_success(client: RestletClient, order: Order) -> None:
    respx.post(RESTLET_URL).respond(200, json={"status": "duplicate", "internalId": "48213"})
    result = client.push_order(order)
    assert (result.internal_id, result.duplicate) == ("48213", True)


@respx.mock
def test_validation_error_is_permanent(client: RestletClient, order: Order) -> None:
    respx.post(RESTLET_URL).respond(
        400, json={"status": "error", "code": "VALIDATION", "message": "shipTo.zip is required"}
    )
    with pytest.raises(PermanentError) as info:
        client.push_order(order)
    assert info.value.code == "VALIDATION"
    assert "shipTo.zip" in str(info.value)


@respx.mock
def test_sku_not_found_is_permanent_and_not_retried(client: RestletClient, order: Order) -> None:
    route = respx.post(RESTLET_URL).respond(
        404, json={"status": "error", "code": "SKU_NOT_FOUND", "sku": "BTL-750-SAGE"}
    )
    with pytest.raises(PermanentError) as info:
        client.push_order(order)
    assert info.value.code == "SKU_NOT_FOUND"
    assert "BTL-750-SAGE" in str(info.value)
    assert route.call_count == 1


@respx.mock
def test_429_honors_retry_after_then_succeeds(client: RestletClient, order: Order, slept: list[float]) -> None:
    route = respx.post(RESTLET_URL)
    route.side_effect = [
        httpx.Response(429, headers={"Retry-After": "2"}),
        httpx.Response(200, json={"status": "created", "internalId": "777"}),
    ]
    assert client.push_order(order).internal_id == "777"
    assert slept == [2.0]
    # Each attempt is signed with a fresh nonce.
    first, second = (call.request.headers["authorization"] for call in route.calls)
    assert first != second


@respx.mock
def test_persistent_503_raises_transient_after_max_attempts(
    client: RestletClient, order: Order, slept: list[float]
) -> None:
    route = respx.post(RESTLET_URL).respond(503, text="Service Unavailable")
    with pytest.raises(TransientError) as info:
        client.push_order(order)
    assert info.value.status_code == 503
    assert route.call_count == 3
    assert len(slept) == 2
    assert all(0 <= s <= 4.0 for s in slept)


@respx.mock
def test_timeout_is_transient_and_retried(client: RestletClient, order: Order) -> None:
    route = respx.post(RESTLET_URL)
    route.side_effect = [
        httpx.ReadTimeout("read timed out"),
        httpx.Response(200, json={"status": "duplicate", "internalId": "48213"}),
    ]
    result = client.push_order(order)
    # The first call may have landed: the idempotent RESTlet reports a duplicate.
    assert result.duplicate is True


@respx.mock
def test_unexpected_success_body_is_permanent(client: RestletClient, order: Order) -> None:
    respx.post(RESTLET_URL).respond(200, text="<html>login</html>")
    with pytest.raises(PermanentError) as info:
        client.push_order(order)
    assert info.value.code == "UNEXPECTED_RESPONSE"
