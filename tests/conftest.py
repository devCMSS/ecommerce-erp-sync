"""Shared fixtures: moto-backed AWS resources, a test Runtime, event builders."""

from __future__ import annotations

import base64
import json
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import boto3
import pytest
from moto import mock_aws

from sync import signatures
from sync.config import Settings
from sync.runtime import Runtime

FIXTURES = Path(__file__).parent / "fixtures"

REGION = "us-east-1"
TENANT = "acme"
SOAP_TENANT = "legacy-co"
SECRET_PREFIX = "ecommerce-erp-sync/test"

SHOPIFY_SECRET = "test-shopify-webhook-secret"
MAGENTO_SECRET = "test-magento-webhook-secret"
ERP_CALLBACK_SECRET = "test-erp-callback-secret"

RESTLET_URL = (
    "https://1234567-sb1.restlets.api.netsuite.com/app/site/hosting/restlet.nl"
    "?script=customscript_order_restlet&deploy=customdeploy_order_restlet"
)
SOAP_ENDPOINT = "https://legacy-erp.example.com/soap/orders"
SHOP_DOMAIN = "acme-outdoor.myshopify.com"
MAGENTO_BASE = "https://shop.example.com"

ERP_CONFIG = {
    "target": "restlet",
    "account_id": "1234567_SB1",
    "restlet_url": RESTLET_URL,
    "consumer_key": "ck_example_0123456789abcdef",
    "consumer_secret": "cs_example_fedcba9876543210",
    "token_id": "tk_example_0a1b2c3d4e5f",
    "token_secret": "ts_example_5f4e3d2c1b0a",
}
SOAP_ERP_CONFIG = {
    "target": "soap",
    "soap": {"endpoint": SOAP_ENDPOINT, "username": "integration", "password": "not-a-real-password"},
}
STOREFRONT_CONFIG = {
    "shopify": {"shop_domain": SHOP_DOMAIN, "access_token": "test-admin-token", "api_version": "2025-10"},
    "magento": {"base_url": MAGENTO_BASE, "access_token": "test-integration-token"},
}


def load_fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def load_json(name: str) -> dict[str, Any]:
    return json.loads(load_fixture(name))


@dataclass
class FakeLambdaContext:
    function_name: str = "test-function"
    memory_limit_in_mb: int = 256
    invoked_function_arn: str = "arn:aws:lambda:us-east-1:123456789012:function:test-function"
    aws_request_id: str = "00000000-0000-0000-0000-000000000000"
    remaining_ms: int = 60_000

    def get_remaining_time_in_millis(self) -> int:
        return self.remaining_ms


@dataclass
class AwsResources:
    sqs: Any
    queue_url: str
    dlq_url: str
    idempotency_table: Any
    state_table: Any
    secrets: Any


@pytest.fixture(autouse=True)
def _aws_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fake credentials so nothing can ever reach a real AWS account."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    monkeypatch.setenv("POWERTOOLS_SERVICE_NAME", "ecommerce-erp-sync-test")
    monkeypatch.setenv("POWERTOOLS_LOG_LEVEL", "WARNING")


@pytest.fixture
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record inline retry sleeps instead of actually sleeping."""
    slept: list[float] = []
    monkeypatch.setattr(time, "sleep", slept.append)
    return slept


def _create_table(ddb: Any, name: str) -> Any:
    return ddb.create_table(
        TableName=name,
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )


@pytest.fixture
def aws() -> Iterator[AwsResources]:
    with mock_aws():
        sqs = boto3.client("sqs", region_name=REGION)
        dlq_url = sqs.create_queue(QueueName="orders-dlq")["QueueUrl"]
        dlq_arn = sqs.get_queue_attributes(QueueUrl=dlq_url, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
        queue_url = sqs.create_queue(
            QueueName="orders",
            Attributes={
                "VisibilityTimeout": "0",
                "RedrivePolicy": json.dumps({"deadLetterTargetArn": dlq_arn, "maxReceiveCount": "5"}),
            },
        )["QueueUrl"]

        ddb = boto3.resource("dynamodb", region_name=REGION)
        idempotency = _create_table(ddb, "idempotency")
        state = _create_table(ddb, "sync-state")

        secrets = boto3.client("secretsmanager", region_name=REGION)
        webhook = {"shopify": SHOPIFY_SECRET, "magento": MAGENTO_SECRET, "erp": ERP_CALLBACK_SECRET}
        for tenant, erp in ((TENANT, ERP_CONFIG), (SOAP_TENANT, SOAP_ERP_CONFIG)):
            secrets.create_secret(Name=f"{SECRET_PREFIX}/{tenant}/webhook", SecretString=json.dumps(webhook))
            secrets.create_secret(Name=f"{SECRET_PREFIX}/{tenant}/erp", SecretString=json.dumps(erp))
            secrets.create_secret(
                Name=f"{SECRET_PREFIX}/{tenant}/storefront", SecretString=json.dumps(STOREFRONT_CONFIG)
            )

        yield AwsResources(sqs, queue_url, dlq_url, idempotency, state, secrets)


@pytest.fixture
def settings(aws: AwsResources) -> Settings:
    return Settings(
        secret_prefix=SECRET_PREFIX,
        idempotency_table="idempotency",
        state_table="sync-state",
        order_queue_url=aws.queue_url,
        dlq_url=aws.dlq_url,
        max_receive_count=5,
        idempotency_ttl_days=30,
        http_timeout_seconds=5.0,
        callback_max_skew_seconds=300,
    )


@pytest.fixture
def runtime(settings: Settings, no_sleep: list[float]) -> Iterator[Runtime]:
    rt = Runtime(settings)
    yield rt
    rt.http.close()


# --------------------------------------------------------------------------- builders


def http_event(
    path: str,
    path_params: dict[str, str],
    body: bytes,
    headers: dict[str, str],
    *,
    base64_body: bool = False,
) -> dict[str, Any]:
    """API Gateway HTTP API (payload format 2.0) event."""
    return {
        "version": "2.0",
        "routeKey": f"POST {path}",
        "rawPath": path,
        "headers": {"content-type": "application/json", **{k.lower(): v for k, v in headers.items()}},
        "pathParameters": path_params,
        "requestContext": {"http": {"method": "POST", "path": path}, "requestId": "test-request"},
        "body": base64.b64encode(body).decode() if base64_body else body.decode("utf-8"),
        "isBase64Encoded": base64_body,
    }


def shopify_webhook_event(body: bytes, *, tenant: str = TENANT, secret: str = SHOPIFY_SECRET) -> dict[str, Any]:
    return http_event(
        f"/webhooks/shopify/{tenant}",
        {"platform": "shopify", "tenant": tenant},
        body,
        {
            "X-Shopify-Hmac-Sha256": signatures.shopify_signature(body, secret),
            "X-Shopify-Topic": "orders/create",
            "X-Shopify-Shop-Domain": SHOP_DOMAIN,
        },
    )


def magento_webhook_event(body: bytes, *, tenant: str = TENANT, secret: str = MAGENTO_SECRET) -> dict[str, Any]:
    return http_event(
        f"/webhooks/magento/{tenant}",
        {"platform": "magento", "tenant": tenant},
        body,
        {"X-Magento-Signature": signatures.magento_signature(body, secret)},
    )


def fulfillment_event(
    body: bytes,
    *,
    tenant: str = TENANT,
    secret: str = ERP_CALLBACK_SECRET,
    timestamp: int | None = None,
) -> dict[str, Any]:
    ts = int(time.time()) if timestamp is None else timestamp
    return http_event(
        f"/erp/{tenant}/fulfillments",
        {"tenant": tenant},
        body,
        {"X-ERP-Timestamp": str(ts), "X-ERP-Signature": signatures.erp_signature(body, ts, secret)},
    )


def receive_sqs_event(sqs: Any, queue_url: str, max_messages: int = 10) -> dict[str, Any]:
    """Receive real (moto) messages and wrap them the way Lambda's SQS trigger does."""
    response = sqs.receive_message(
        QueueUrl=queue_url,
        MaxNumberOfMessages=max_messages,
        AttributeNames=["All"],
        MessageAttributeNames=["All"],
    )
    records = []
    for m in response.get("Messages", []):
        records.append(
            {
                "messageId": m["MessageId"],
                "receiptHandle": m["ReceiptHandle"],
                "body": m["Body"],
                "attributes": {"ApproximateReceiveCount": m["Attributes"]["ApproximateReceiveCount"]},
                "messageAttributes": {
                    k: {"stringValue": v["StringValue"], "dataType": v["DataType"]}
                    for k, v in m.get("MessageAttributes", {}).items()
                },
                "eventSource": "aws:sqs",
                "eventSourceARN": "arn:aws:sqs:us-east-1:123456789012:orders",
            }
        )
    return {"Records": records}


def sqs_record(body: str, *, message_id: str = "msg-1", receive_count: int = 1) -> dict[str, Any]:
    """A synthetic SQS record for tests that do not need a real queue round trip."""
    return {
        "messageId": message_id,
        "receiptHandle": f"handle-{message_id}",
        "body": body,
        "attributes": {"ApproximateReceiveCount": str(receive_count)},
        "messageAttributes": {"tenant": {"stringValue": TENANT, "dataType": "String"}},
        "eventSource": "aws:sqs",
    }


def drain(sqs: Any, queue_url: str) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    while True:
        batch = sqs.receive_message(
            QueueUrl=queue_url, MaxNumberOfMessages=10, MessageAttributeNames=["All"], VisibilityTimeout=30
        ).get("Messages", [])
        if not batch:
            return messages
        messages.extend(batch)
