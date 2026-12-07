"""Dead-letter queue helpers shared by the worker and the replay CLI.

Messages reach the DLQ in two ways:

* **Permanent failures** (validation error, unknown SKU, missing config): the
  worker sends them to the DLQ immediately with ``error_code``/``error_message``
  attributes and acknowledges the original, so they do not burn retries.
* **Exhausted retries**: SQS moves a message there automatically after
  ``maxReceiveCount`` failed receives (redrive policy). Those carry no error
  attributes; the reason is in the sync-state table.

After an operator fixes the cause (creates the SKU in NetSuite, rotates a token,
...), ``python -m sync.cli replay-dlq`` moves the messages back to the main queue.
SQS also offers a native redrive (``StartMessageMoveTask``); this tool exists for
the extra controls: dry run, filter by error code, and a per-message audit log.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

ERROR_ATTRIBUTES = ("error_code", "error_message", "failed_at")


def lambda_attributes_to_api(attributes: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Convert Lambda-event message attributes (camelCase) to SendMessage format."""
    converted: dict[str, dict[str, str]] = {}
    for name, attr in (attributes or {}).items():
        data_type = attr.get("dataType") or attr.get("DataType") or "String"
        value = attr.get("stringValue") or attr.get("StringValue")
        if value is not None and not data_type.startswith("Binary"):
            converted[name] = {"DataType": data_type, "StringValue": str(value)}
    return converted


def send_to_dlq(
    sqs: Any,
    dlq_url: str,
    body: str,
    attributes: dict[str, dict[str, str]],
    *,
    error_code: str,
    error_message: str,
    now: Callable[[], float] = time.time,
) -> str:
    attrs = {k: v for k, v in attributes.items() if k not in ERROR_ATTRIBUTES}
    attrs["error_code"] = {"DataType": "String", "StringValue": error_code[:256] or "UNKNOWN"}
    attrs["error_message"] = {"DataType": "String", "StringValue": error_message[:1024] or "-"}
    attrs["failed_at"] = {"DataType": "Number", "StringValue": str(int(now()))}
    response = sqs.send_message(QueueUrl=dlq_url, MessageBody=body, MessageAttributes=attrs)
    return str(response["MessageId"])


@dataclass
class ReplayReport:
    moved: int = 0
    would_move: int = 0
    skipped: int = 0
    seen: int = 0
    details: list[str] = field(default_factory=list)


def replay_dlq(
    sqs: Any,
    dlq_url: str,
    queue_url: str,
    *,
    max_messages: int = 100,
    error_code: str | None = None,
    dry_run: bool = False,
    visibility_timeout: int = 60,
) -> ReplayReport:
    """Move messages from the DLQ back to the main queue.

    Each message is sent to the main queue *before* it is deleted from the DLQ,
    so a crash mid-way can duplicate a message but never lose one. Duplicates are
    harmless: the worker skips orders already synced and the RESTlet is
    idempotent on ``externalId``.

    Messages that are skipped (filter mismatch or dry run) stay invisible for the
    rest of the run, so the loop does not receive them twice. They are made visible
    again at the end instead of waiting out their visibility timeout.
    """
    report = ReplayReport()
    seen_ids: set[str] = set()
    held: list[str] = []
    try:
        _replay_loop(
            sqs, dlq_url, queue_url, report, seen_ids, held, max_messages, error_code, dry_run, visibility_timeout
        )
    finally:
        for handle in held:
            sqs.change_message_visibility(QueueUrl=dlq_url, ReceiptHandle=handle, VisibilityTimeout=0)
    return report


def _replay_loop(
    sqs: Any,
    dlq_url: str,
    queue_url: str,
    report: ReplayReport,
    seen_ids: set[str],
    held: list[str],
    max_messages: int,
    error_code: str | None,
    dry_run: bool,
    visibility_timeout: int,
) -> None:
    while report.seen < max_messages:
        batch = sqs.receive_message(
            QueueUrl=dlq_url,
            MaxNumberOfMessages=min(10, max_messages - report.seen),
            MessageAttributeNames=["All"],
            AttributeNames=["All"],
            VisibilityTimeout=visibility_timeout,
            WaitTimeSeconds=1,
        ).get("Messages", [])
        if not batch:
            break
        new = [m for m in batch if m["MessageId"] not in seen_ids]
        if not new:
            break
        for message in new:
            seen_ids.add(message["MessageId"])
            report.seen += 1
            attrs = message.get("MessageAttributes", {})
            code = attrs.get("error_code", {}).get("StringValue", "RETRIES_EXHAUSTED")
            filtered_out = error_code is not None and code != error_code
            if filtered_out or dry_run:
                if filtered_out:
                    report.skipped += 1
                    report.details.append(f"skip {message['MessageId']} ({code})")
                else:
                    report.would_move += 1
                    report.details.append(f"would move {message['MessageId']} ({code})")
                held.append(message["ReceiptHandle"])
                continue
            clean = {k: _api_attr(v) for k, v in attrs.items() if k not in ERROR_ATTRIBUTES}
            replays = int(attrs.get("replay_count", {}).get("StringValue", "0")) + 1
            clean["replay_count"] = {"DataType": "Number", "StringValue": str(replays)}
            sqs.send_message(QueueUrl=queue_url, MessageBody=message["Body"], MessageAttributes=clean)
            sqs.delete_message(QueueUrl=dlq_url, ReceiptHandle=message["ReceiptHandle"])
            report.moved += 1
            report.details.append(f"moved {message['MessageId']} ({code})")


def _api_attr(attr: dict[str, Any]) -> dict[str, str]:
    return {"DataType": attr.get("DataType", "String"), "StringValue": attr.get("StringValue", "")}
