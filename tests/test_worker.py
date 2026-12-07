from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
import respx

from conftest import (
    RESTLET_URL,
    SOAP_ENDPOINT,
    SOAP_TENANT,
    AwsResources,
    FakeLambdaContext,
    drain,
    load_fixture,
    sqs_record,
)
from handlers import worker
from sync.models import Order
from sync.normalize import normalize_magento, normalize_shopify, parse_json
from sync.runtime import Runtime
from sync.state import FAILED, PENDING, SYNCED


def shopify_order(order_id: int = 5820193847123) -> Order:
    payload = parse_json(load_fixture("shopify_order.json"))
    payload["id"] = order_id
    return normalize_shopify(payload, "acme")


def event_for(*orders: Order, receive_count: int = 1) -> dict[str, Any]:
    return {
        "Records": [
            sqs_record(o.model_dump_json(), message_id=f"msg-{i}", receive_count=receive_count)
            for i, o in enumerate(orders)
        ]
    }


@pytest.fixture
def visibility_calls(runtime: Runtime, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(runtime.sqs, "change_message_visibility", lambda **kw: calls.append(kw))
    return calls


@respx.mock
def test_successful_sync_marks_state_and_acks(runtime: Runtime) -> None:
    order = shopify_order()
    respx.post(RESTLET_URL).respond(200, json={"status": "created", "internalId": "48213"})

    result = worker.handle(event_for(order), runtime)

    assert result == {"batchItemFailures": []}
    state = runtime.state.get(order.state_key)
    assert state["status"] == SYNCED
    assert state["netsuite_internal_id"] == "48213"
    assert state["attempts"] == 1
    assert state["target"] == "restlet"


@respx.mock
def test_redelivery_of_synced_order_does_not_call_erp(runtime: Runtime) -> None:
    order = shopify_order()
    route = respx.post(RESTLET_URL).respond(200, json={"status": "created", "internalId": "48213"})
    worker.handle(event_for(order), runtime)
    worker.handle(event_for(order), runtime)  # SQS at-least-once delivery
    assert route.call_count == 1


@respx.mock
def test_sku_not_found_goes_to_dlq_and_is_acked(runtime: Runtime, aws: AwsResources) -> None:
    order = shopify_order()
    respx.post(RESTLET_URL).respond(404, json={"status": "error", "code": "SKU_NOT_FOUND", "sku": "BTL-750-SAGE"})

    result = worker.handle(event_for(order), runtime)

    assert result == {"batchItemFailures": []}  # acked: retrying cannot fix a missing SKU
    state = runtime.state.get(order.state_key)
    assert (state["status"], state["last_error_code"]) == (FAILED, "SKU_NOT_FOUND")
    dead = drain(aws.sqs, aws.dlq_url)
    assert len(dead) == 1
    assert dead[0]["MessageAttributes"]["error_code"]["StringValue"] == "SKU_NOT_FOUND"
    assert dead[0]["MessageAttributes"]["tenant"]["StringValue"] == "acme"
    assert Order.model_validate_json(dead[0]["Body"]) == order


@respx.mock
def test_transient_failure_is_reported_as_batch_item_failure(
    runtime: Runtime, aws: AwsResources, visibility_calls: list[dict[str, Any]]
) -> None:
    order = shopify_order()
    respx.post(RESTLET_URL).respond(503)

    result = worker.handle(event_for(order, receive_count=2), runtime)

    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-0"}]}
    state = runtime.state.get(order.state_key)
    assert (state["status"], state["last_error_code"]) == (PENDING, "HTTP_503")
    assert visibility_calls[0]["VisibilityTimeout"] == 60  # 30s * 2**(2-1)
    assert drain(aws.sqs, aws.dlq_url) == []


@respx.mock
def test_partial_batch_only_failed_records_are_retried(runtime: Runtime) -> None:
    ok_1, bad, ok_2 = shopify_order(1001), shopify_order(1002), shopify_order(1003)

    def restlet(request: httpx.Request) -> httpx.Response:
        external_id = json.loads(request.content)["externalId"]
        if external_id == bad.external_id:
            return httpx.Response(502)
        return httpx.Response(200, json={"status": "created", "internalId": external_id[-4:]})

    respx.post(RESTLET_URL).mock(side_effect=restlet)

    result = worker.handle(event_for(ok_1, bad, ok_2), runtime)

    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-1"}]}
    assert runtime.state.get(ok_1.state_key)["status"] == SYNCED
    assert runtime.state.get(bad.state_key)["status"] == PENDING
    assert runtime.state.get(ok_2.state_key)["status"] == SYNCED


@respx.mock
def test_retry_after_from_erp_sets_visibility_timeout(runtime: Runtime, visibility_calls: list[dict[str, Any]]) -> None:
    respx.post(RESTLET_URL).respond(429, headers={"Retry-After": "120"})
    result = worker.handle(event_for(shopify_order()), runtime)
    assert len(result["batchItemFailures"]) == 1
    assert visibility_calls == [
        {"QueueUrl": runtime.settings.order_queue_url, "ReceiptHandle": "handle-msg-0", "VisibilityTimeout": 120}
    ]


@respx.mock
def test_last_receive_marks_failed_and_leaves_dlq_move_to_sqs(
    runtime: Runtime, aws: AwsResources, visibility_calls: list[dict[str, Any]]
) -> None:
    order = shopify_order()
    respx.post(RESTLET_URL).respond(500)

    result = worker.handle(event_for(order, receive_count=runtime.settings.max_receive_count), runtime)

    assert len(result["batchItemFailures"]) == 1
    state = runtime.state.get(order.state_key)
    assert state["status"] == FAILED
    assert state["last_error"].startswith("retries exhausted after 5 receives")
    assert visibility_calls == []  # let SQS redrive it promptly
    assert drain(aws.sqs, aws.dlq_url) == []  # the redrive policy moves it, not the worker


def test_malformed_message_goes_to_dlq(runtime: Runtime, aws: AwsResources) -> None:
    result = worker.handle({"Records": [sqs_record('{"not": "an order"}')]}, runtime)
    assert result == {"batchItemFailures": []}
    dead = drain(aws.sqs, aws.dlq_url)
    assert dead[0]["MessageAttributes"]["error_code"]["StringValue"] == "INVALID_MESSAGE"


@respx.mock
def test_soap_tenant_is_routed_to_legacy_adapter(runtime: Runtime) -> None:
    order = normalize_magento(parse_json(load_fixture("magento_order.json")), SOAP_TENANT)
    restlet = respx.post(RESTLET_URL)
    soap = respx.post(SOAP_ENDPOINT).respond(
        200,
        content=b'<e:Envelope xmlns:e="http://schemas.xmlsoap.org/soap/envelope/" '
        b'xmlns:lo="urn:example:legacy-orders:v1"><e:Body><lo:SubmitOrderResponse>'
        b"<lo:Result>Created</lo:Result><lo:OrderId>LEG-77</lo:OrderId>"
        b"</lo:SubmitOrderResponse></e:Body></e:Envelope>",
    )

    assert worker.handle(event_for(order), runtime) == {"batchItemFailures": []}
    assert soap.call_count == 1
    assert restlet.call_count == 0
    state = runtime.state.get(order.state_key)
    assert (state["netsuite_internal_id"], state["target"]) == ("LEG-77", "soap")


def test_records_are_deferred_when_lambda_is_about_to_time_out(runtime: Runtime) -> None:
    result = worker.handle(event_for(shopify_order(1), shopify_order(2)), runtime, remaining_ms=lambda: 5_000)
    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-0"}, {"itemIdentifier": "msg-1"}]}


@respx.mock
def test_lambda_entry_point(runtime: Runtime, monkeypatch: pytest.MonkeyPatch) -> None:
    respx.post(RESTLET_URL).respond(200, json={"status": "created", "internalId": "1"})
    monkeypatch.setattr(worker, "get_runtime", lambda: runtime)
    assert worker.handler(event_for(shopify_order()), FakeLambdaContext()) == {"batchItemFailures": []}
