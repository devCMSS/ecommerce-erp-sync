"""Retry policy: what to retry, how long to wait, and when to give up.

Two layers of retry exist on purpose:

1. *Inline* (this module): a few quick attempts inside one Lambda invocation for
   blips such as a single 503. Waits are capped so the invocation never burns its
   timeout sleeping.
2. *Queue-level*: if inline attempts are exhausted, or the server asks for a long
   pause via ``Retry-After``, the worker reports the message as a batch item
   failure and extends its visibility timeout. SQS redelivers it later and, after
   ``maxReceiveCount`` receives, moves it to the dead-letter queue.
"""

from __future__ import annotations

import enum
import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime


class SyncError(Exception):
    """Base class for errors raised while pushing an order to a target system."""

    def __init__(self, message: str, *, code: str = "ERROR", status_code: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


class PermanentError(SyncError):
    """Retrying will not help (validation, unknown SKU, bad credentials)."""


class TransientError(SyncError):
    """Retrying later may succeed (throttling, 5xx, network)."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "TRANSIENT",
        status_code: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message, code=code, status_code=status_code)
        self.retry_after = retry_after


class Decision(enum.Enum):
    SUCCESS = "success"
    RETRY = "retry"
    PERMANENT = "permanent"


# 408 Request Timeout and 425 Too Early are 4xx codes that are explicitly retryable.
_RETRYABLE_4XX = frozenset({408, 425, 429})


def classify_status(status_code: int) -> Decision:
    if 200 <= status_code < 300:
        return Decision.SUCCESS
    if status_code in _RETRYABLE_4XX or status_code >= 500:
        return Decision.RETRY
    return Decision.PERMANENT


def parse_retry_after(value: str | None, *, now: datetime | None = None) -> float | None:
    """Parse ``Retry-After`` as delta-seconds or an HTTP-date. Returns seconds >= 0."""
    if value is None or not value.strip():
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    current = now or datetime.now(UTC)
    return max(0.0, (when - current).total_seconds())


def backoff_delay(
    attempt: int,
    *,
    base: float = 0.5,
    cap: float = 20.0,
    rng: Callable[[], float] = random.random,
) -> float:
    """Exponential backoff with *full jitter*: ``uniform(0, min(cap, base * 2**attempt))``.

    ``attempt`` is zero-based. Full jitter spreads retries from many workers so a
    recovering ERP is not hit by a synchronized thundering herd.
    """
    ceiling = min(cap, base * (2**attempt))
    return ceiling * rng()


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 3
    base_delay: float = 0.5
    max_delay: float = 4.0
    # A Retry-After longer than this is not slept inline; it is handed to SQS.
    max_inline_wait: float = 10.0


def call_with_retries[T](
    func: Callable[[], T],
    policy: RetryPolicy,
    *,
    sleep: Callable[[float], None] | None = None,
    rng: Callable[[], float] = random.random,
    on_retry: Callable[[int, TransientError, float], None] | None = None,
) -> T:
    """Call ``func`` retrying :class:`TransientError` up to ``policy.max_attempts`` times.

    :class:`PermanentError` and any other exception propagate immediately.
    """
    do_sleep = sleep or time.sleep
    attempt = 0
    while True:
        try:
            return func()
        except TransientError as exc:
            attempt += 1
            if attempt >= policy.max_attempts:
                raise
            if exc.retry_after is not None:
                if exc.retry_after > policy.max_inline_wait:
                    raise
                delay = exc.retry_after
            else:
                delay = backoff_delay(attempt - 1, base=policy.base_delay, cap=policy.max_delay, rng=rng)
            if on_retry is not None:
                on_retry(attempt, exc, delay)
            do_sleep(delay)


def queue_backoff_seconds(
    receive_count: int,
    retry_after: float | None = None,
    *,
    base: int = 30,
    cap: int = 900,
) -> int:
    """Visibility timeout for the *next* SQS delivery of a failed message.

    Honors ``Retry-After`` when the server sent one; otherwise doubles per
    receive (30s, 60s, 120s ...) capped at 15 minutes. SQS allows up to 12 hours.
    """
    if retry_after is not None:
        return int(min(max(retry_after, 1), 43_200))
    return int(min(cap, base * (2 ** max(0, receive_count - 1))))
