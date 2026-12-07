from __future__ import annotations

import pytest
import respx

from conftest import RESTLET_URL, AwsResources, drain, load_fixture, receive_sqs_event
from handlers import worker
from sync.cli import main
from sync.dlq import replay_dlq, send_to_dlq
from sync.normalize import normalize_shopify, parse_json
from sync.runtime import Runtime
from sync.state import SYNCED


def queue_order(aws: AwsResources) -> str:
    order = normalize_shopify(parse_json(load_fixture("shopify_order.json")), "acme")
    aws.sqs.send_message(
        QueueUrl=aws.queue_url,
        MessageBody=order.model_dump_json(),
        MessageAttributes={"tenant": {"DataType": "String", "StringValue": "acme"}},
    )
    return order.state_key


def dead_letter(aws: AwsResources, code: str, body: str = "{}") -> None:
    send_to_dlq(aws.sqs, aws.dlq_url, body, {}, error_code=code, error_message=f"{code} happened")


def test_sqs_redrive_policy_moves_exhausted_message_to_dlq(aws: AwsResources) -> None:
    """The same redrive policy the SAM template sets (maxReceiveCount), exercised in moto."""
    queue_order(aws)
    for _ in range(5):  # receive without deleting = a failed processing attempt
        assert aws.sqs.receive_message(QueueUrl=aws.queue_url, VisibilityTimeout=0).get("Messages")
    assert aws.sqs.receive_message(QueueUrl=aws.queue_url).get("Messages") is None
    assert len(drain(aws.sqs, aws.dlq_url)) == 1


@respx.mock
def test_fix_then_replay_syncs_the_order(runtime: Runtime, aws: AwsResources) -> None:
    """SKU missing in the ERP -> DLQ; operator creates the SKU -> replay -> synced."""
    state_key = queue_order(aws)
    respx.post(RESTLET_URL).respond(404, json={"status": "error", "code": "SKU_NOT_FOUND", "sku": "BTL-750-SAGE"})
    assert worker.handle(receive_sqs_event(aws.sqs, aws.queue_url), runtime) == {"batchItemFailures": []}
    aws.sqs.purge_queue(QueueUrl=aws.queue_url)  # Lambda would delete acked messages

    report = replay_dlq(aws.sqs, aws.dlq_url, aws.queue_url)
    assert report.moved == 1

    respx.post(RESTLET_URL).respond(200, json={"status": "created", "internalId": "48213"})
    event = receive_sqs_event(aws.sqs, aws.queue_url)
    attrs = event["Records"][0]["messageAttributes"]
    assert "error_code" not in attrs
    assert attrs["replay_count"]["stringValue"] == "1"
    assert attrs["tenant"]["stringValue"] == "acme"

    assert worker.handle(event, runtime) == {"batchItemFailures": []}
    state = runtime.state.get(state_key)
    assert (state["status"], state["attempts"]) == (SYNCED, 2)
    assert drain(aws.sqs, aws.dlq_url) == []


def test_dry_run_moves_nothing(aws: AwsResources) -> None:
    dead_letter(aws, "SKU_NOT_FOUND")
    report = replay_dlq(aws.sqs, aws.dlq_url, aws.queue_url, dry_run=True)
    assert (report.seen, report.would_move, report.moved) == (1, 1, 0)
    assert drain(aws.sqs, aws.queue_url) == []
    assert len(drain(aws.sqs, aws.dlq_url)) == 1


def test_error_code_filter(aws: AwsResources) -> None:
    dead_letter(aws, "SKU_NOT_FOUND", '{"n": 1}')
    dead_letter(aws, "VALIDATION", '{"n": 2}')
    report = replay_dlq(aws.sqs, aws.dlq_url, aws.queue_url, error_code="SKU_NOT_FOUND")
    assert (report.moved, report.skipped) == (1, 1)
    assert [m["Body"] for m in drain(aws.sqs, aws.queue_url)] == ['{"n": 1}']
    remaining = drain(aws.sqs, aws.dlq_url)
    assert remaining[0]["MessageAttributes"]["error_code"]["StringValue"] == "VALIDATION"


def test_cli_replay(aws: AwsResources, capsys: pytest.CaptureFixture[str]) -> None:
    dead_letter(aws, "SKU_NOT_FOUND")
    code = main(["replay-dlq", "--dlq-url", aws.dlq_url, "--queue-url", aws.queue_url], sqs=aws.sqs)
    assert code == 0
    assert "moved 1" in capsys.readouterr().out
    assert len(drain(aws.sqs, aws.queue_url)) == 1


def test_cli_requires_queue_urls(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv("DLQ_URL", raising=False)
    monkeypatch.delenv("ORDER_QUEUE_URL", raising=False)
    assert main(["replay-dlq"], sqs=object()) == 2
    assert "required" in capsys.readouterr().err
