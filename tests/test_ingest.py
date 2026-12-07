from __future__ import annotations

import json

import pytest

from conftest import (
    TENANT,
    AwsResources,
    FakeLambdaContext,
    drain,
    http_event,
    load_fixture,
    magento_webhook_event,
    shopify_webhook_event,
)
from handlers import ingest
from sync import signatures
from sync.models import Order
from sync.runtime import Runtime
from sync.state import ENQUEUED

SHOPIFY_BODY = load_fixture("shopify_order.json")
MAGENTO_BODY = load_fixture("magento_order.json")


def body_of(response: dict) -> dict:
    return json.loads(response["body"])


def test_valid_shopify_webhook_is_accepted_and_queued(runtime: Runtime, aws: AwsResources) -> None:
    response = ingest.handle(shopify_webhook_event(SHOPIFY_BODY), runtime)

    assert response["statusCode"] == 202
    assert body_of(response) == {"status": "accepted", "externalId": "SHOP-shopify-5820193847123"}

    messages = drain(aws.sqs, aws.queue_url)
    assert len(messages) == 1
    queued = Order.model_validate_json(messages[0]["Body"])
    assert queued.external_id == "SHOP-shopify-5820193847123"
    assert queued.tenant_id == TENANT
    assert messages[0]["MessageAttributes"]["source"]["StringValue"] == "shopify"

    record = runtime.idempotency.get("acme#shopify#5820193847123")
    assert record["status"] == ENQUEUED
    assert record["message_id"] == messages[0]["MessageId"]


def test_valid_magento_webhook_is_accepted(runtime: Runtime, aws: AwsResources) -> None:
    response = ingest.handle(magento_webhook_event(MAGENTO_BODY), runtime)
    assert response["statusCode"] == 202
    assert body_of(response)["externalId"] == "SHOP-magento-3187"
    assert len(drain(aws.sqs, aws.queue_url)) == 1


def test_duplicate_webhook_is_acknowledged_but_not_requeued(runtime: Runtime, aws: AwsResources) -> None:
    first = ingest.handle(shopify_webhook_event(SHOPIFY_BODY), runtime)
    second = ingest.handle(shopify_webhook_event(SHOPIFY_BODY), runtime)

    assert first["statusCode"] == 202
    assert second["statusCode"] == 200
    assert body_of(second)["status"] == "duplicate"
    assert len(drain(aws.sqs, aws.queue_url)) == 1


@pytest.mark.parametrize("make_event", [shopify_webhook_event, magento_webhook_event])
def test_bad_signature_is_rejected_before_parsing(make_event, runtime: Runtime, aws: AwsResources) -> None:
    response = ingest.handle(make_event(SHOPIFY_BODY, secret="attacker-guess"), runtime)
    assert response["statusCode"] == 401
    assert drain(aws.sqs, aws.queue_url) == []


def test_signature_of_other_platform_secret_is_rejected(runtime: Runtime) -> None:
    """Each platform has its own secret; a Magento-signed body is not valid as Shopify."""
    event = shopify_webhook_event(SHOPIFY_BODY, secret="test-magento-webhook-secret")
    assert ingest.handle(event, runtime)["statusCode"] == 401


def test_unknown_tenant_gets_401_without_revealing_it(runtime: Runtime) -> None:
    response = ingest.handle(shopify_webhook_event(SHOPIFY_BODY, tenant="nobody"), runtime)
    assert response["statusCode"] == 401
    assert "nobody" not in response["body"]


@pytest.mark.parametrize(
    "params",
    [{"platform": "woocommerce", "tenant": TENANT}, {"platform": "shopify", "tenant": "../x"}, {}],
)
def test_unknown_route_parameters_are_404(params: dict, runtime: Runtime) -> None:
    event = http_event("/webhooks/x/y", params, SHOPIFY_BODY, {})
    assert ingest.handle(event, runtime)["statusCode"] == 404


def test_invalid_payload_is_422_without_echoing_customer_data(runtime: Runtime, aws: AwsResources) -> None:
    payload = json.loads(SHOPIFY_BODY)
    del payload["shipping_address"]["address1"]
    body = json.dumps(payload).encode()

    response = ingest.handle(shopify_webhook_event(body), runtime)

    assert response["statusCode"] == 422
    details = body_of(response)["details"]
    assert details == [{"field": "shipping_address.address1", "error": "Field required"}]
    assert "example.com" not in response["body"]
    assert drain(aws.sqs, aws.queue_url) == []


def test_non_order_shopify_topic_is_ignored(runtime: Runtime, aws: AwsResources) -> None:
    event = shopify_webhook_event(SHOPIFY_BODY)
    event["headers"]["x-shopify-topic"] = "products/update"
    response = ingest.handle(event, runtime)
    assert response["statusCode"] == 200
    assert body_of(response)["status"] == "ignored"
    assert drain(aws.sqs, aws.queue_url) == []


def test_base64_encoded_body_is_verified_on_raw_bytes(runtime: Runtime) -> None:
    event = http_event(
        f"/webhooks/shopify/{TENANT}",
        {"platform": "shopify", "tenant": TENANT},
        SHOPIFY_BODY,
        {"X-Shopify-Hmac-Sha256": signatures.shopify_signature(SHOPIFY_BODY, "test-shopify-webhook-secret")},
        base64_body=True,
    )
    assert ingest.handle(event, runtime)["statusCode"] == 202


def test_enqueue_failure_releases_claim_so_retry_succeeds(
    runtime: Runtime, aws: AwsResources, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken_send(**_: object) -> None:
        raise RuntimeError("SQS unavailable")

    monkeypatch.setattr(runtime.sqs, "send_message", broken_send)
    failed = ingest.handle(shopify_webhook_event(SHOPIFY_BODY), runtime)
    assert failed["statusCode"] == 503
    assert runtime.idempotency.get("acme#shopify#5820193847123") is None

    monkeypatch.undo()
    retried = ingest.handle(shopify_webhook_event(SHOPIFY_BODY), runtime)
    assert retried["statusCode"] == 202
    assert len(drain(aws.sqs, aws.queue_url)) == 1


def test_lambda_entry_point(runtime: Runtime, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ingest, "get_runtime", lambda: runtime)
    response = ingest.handler(shopify_webhook_event(SHOPIFY_BODY), FakeLambdaContext())
    assert response["statusCode"] == 202
    assert response["headers"]["Content-Type"] == "application/json"
