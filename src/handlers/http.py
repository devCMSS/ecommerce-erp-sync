"""Helpers for API Gateway HTTP API (payload format 2.0) events."""

from __future__ import annotations

import base64
import json
from typing import Any

from pydantic import ValidationError


def raw_body(event: dict[str, Any]) -> bytes:
    """Return the exact bytes the sender signed."""
    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        return base64.b64decode(body)
    return body.encode("utf-8")


def headers(event: dict[str, Any]) -> dict[str, str]:
    """Header names are case-insensitive; HTTP APIs lower-case them, REST APIs do not."""
    return {k.lower(): v for k, v in (event.get("headers") or {}).items()}


def path_param(event: dict[str, Any], name: str) -> str | None:
    return (event.get("pathParameters") or {}).get(name)


def respond(status: int, payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(payload),
    }


def validation_details(exc: ValidationError) -> list[dict[str, str]]:
    """Field locations and messages only. Never echo input values: they may hold PII."""
    return [
        {"field": ".".join(str(p) for p in err["loc"]), "error": err["msg"]}
        for err in exc.errors(include_input=False, include_url=False)
    ][:20]
