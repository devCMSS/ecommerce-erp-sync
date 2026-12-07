"""Operator CLI.

Usage::

    python -m sync.cli replay-dlq --dry-run
    python -m sync.cli replay-dlq --error-code SKU_NOT_FOUND --max 50

Queue URLs default to the ``DLQ_URL`` and ``ORDER_QUEUE_URL`` environment
variables (the stack outputs) and can be overridden with flags. AWS credentials
and region come from the standard boto3 chain (profile, env vars, SSO).
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from typing import Any

import boto3

from sync.dlq import replay_dlq


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m sync.cli", description="ecommerce-erp-sync operator tools")
    commands = parser.add_subparsers(dest="command", required=True)

    replay = commands.add_parser("replay-dlq", help="move dead-lettered orders back to the main queue")
    replay.add_argument("--dlq-url", default=os.environ.get("DLQ_URL"), help="dead-letter queue URL")
    replay.add_argument("--queue-url", default=os.environ.get("ORDER_QUEUE_URL"), help="main order queue URL")
    replay.add_argument("--max", type=int, default=100, dest="max_messages", help="maximum messages to inspect")
    replay.add_argument("--error-code", help="only replay messages with this error_code (e.g. SKU_NOT_FOUND)")
    replay.add_argument("--dry-run", action="store_true", help="list what would be moved without moving it")
    replay.add_argument("--region", default=None, help="AWS region (defaults to the boto3 configuration)")
    return parser


def main(argv: Sequence[str] | None = None, *, sqs: Any = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "replay-dlq":
        if not args.dlq_url or not args.queue_url:
            print("error: --dlq-url and --queue-url (or DLQ_URL / ORDER_QUEUE_URL) are required", file=sys.stderr)
            return 2
        client = sqs or boto3.client("sqs", region_name=args.region)
        report = replay_dlq(
            client,
            args.dlq_url,
            args.queue_url,
            max_messages=args.max_messages,
            error_code=args.error_code,
            dry_run=args.dry_run,
        )
        for line in report.details:
            print(line)
        if args.dry_run:
            print(f"dry run: inspected {report.seen}, would move {report.would_move}, skipped {report.skipped}")
        else:
            print(f"inspected {report.seen}, moved {report.moved}, skipped {report.skipped}")
        return 0
    return 2  # pragma: no cover - argparse enforces a known command


if __name__ == "__main__":
    raise SystemExit(main())
