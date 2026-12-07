"""Webhook signature verification.

All three schemes are HMAC-SHA256 over the *raw* request body. Verification must
happen before JSON parsing: re-serializing parsed JSON changes whitespace and key
order and breaks the digest.

* Shopify: ``X-Shopify-Hmac-Sha256: base64(HMAC_SHA256(app_secret, body))``.
* Magento 2: Magento Open Source has no native outbound order webhook; stores use
  an extension or a custom observer. This project expects that extension to send
  ``X-Magento-Signature: sha256=<hex(HMAC_SHA256(secret, body))>`` (the ``sha256=``
  prefix is optional). If your extension signs differently, swap
  :func:`verify_magento` and keep the rest of the pipeline unchanged.
* ERP fulfillment callbacks: ``X-ERP-Timestamp: <unix seconds>`` and
  ``X-ERP-Signature: sha256=<hex(HMAC_SHA256(secret, f"{timestamp}.{body}"))>``.
  Including the timestamp in the signed string lets us reject replays.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import time


def _digest(secret: str, message: bytes) -> bytes:
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).digest()


def shopify_signature(body: bytes, secret: str) -> str:
    return base64.b64encode(_digest(secret, body)).decode("ascii")


def verify_shopify(body: bytes, header_value: str | None, secret: str) -> bool:
    if not header_value or not secret:
        return False
    expected = shopify_signature(body, secret)
    return hmac.compare_digest(expected.encode("ascii"), header_value.strip().encode("ascii", "ignore"))


def magento_signature(body: bytes, secret: str) -> str:
    return "sha256=" + _digest(secret, body).hex()


def _strip_scheme(value: str) -> str:
    value = value.strip()
    return value[len("sha256=") :] if value.lower().startswith("sha256=") else value


def verify_magento(body: bytes, header_value: str | None, secret: str) -> bool:
    if not header_value or not secret:
        return False
    expected = _digest(secret, body).hex()
    provided = _strip_scheme(header_value).lower()
    return hmac.compare_digest(expected.encode("ascii"), provided.encode("ascii", "ignore"))


def erp_signature(body: bytes, timestamp: int | str, secret: str) -> str:
    signed = f"{timestamp}.".encode("ascii") + body
    return "sha256=" + _digest(secret, signed).hex()


def verify_erp(
    body: bytes,
    timestamp_header: str | None,
    signature_header: str | None,
    secret: str,
    *,
    max_skew_seconds: int = 300,
    now: float | None = None,
) -> bool:
    """Verify an ERP callback signature and reject stale or future timestamps."""
    if not timestamp_header or not signature_header or not secret:
        return False
    try:
        timestamp = int(timestamp_header.strip())
    except ValueError:
        return False
    current = time.time() if now is None else now
    if abs(current - timestamp) > max_skew_seconds:
        return False
    expected = _strip_scheme(erp_signature(body, timestamp, secret))
    provided = _strip_scheme(signature_header).lower()
    return hmac.compare_digest(expected.encode("ascii"), provided.encode("ascii", "ignore"))
