from __future__ import annotations

from datetime import UTC, datetime

import pytest

from sync.retry import (
    Decision,
    PermanentError,
    RetryPolicy,
    TransientError,
    backoff_delay,
    call_with_retries,
    classify_status,
    parse_retry_after,
    queue_backoff_seconds,
)


@pytest.mark.parametrize(
    ("status", "decision"),
    [
        (200, Decision.SUCCESS),
        (201, Decision.SUCCESS),
        (204, Decision.SUCCESS),
        (400, Decision.PERMANENT),  # validation: fix the data, do not hammer
        (401, Decision.PERMANENT),  # bad TBA token / signature
        (403, Decision.PERMANENT),  # role lacks permission
        (404, Decision.PERMANENT),  # SKU_NOT_FOUND
        (409, Decision.PERMANENT),
        (422, Decision.PERMANENT),
        (408, Decision.RETRY),  # request timeout
        (425, Decision.RETRY),  # too early
        (429, Decision.RETRY),  # NetSuite concurrency governance
        (500, Decision.RETRY),
        (502, Decision.RETRY),
        (503, Decision.RETRY),
        (504, Decision.RETRY),
    ],
)
def test_status_classification_table(status: int, decision: Decision) -> None:
    assert classify_status(status) is decision


class TestRetryAfter:
    NOW = datetime(2026, 11, 20, 12, 0, 0, tzinfo=UTC)

    def test_delta_seconds(self) -> None:
        assert parse_retry_after("7") == 7.0

    def test_http_date(self) -> None:
        assert parse_retry_after("Fri, 20 Nov 2026 12:00:30 GMT", now=self.NOW) == 30.0

    def test_http_date_in_the_past_means_now(self) -> None:
        assert parse_retry_after("Fri, 20 Nov 2026 11:59:00 GMT", now=self.NOW) == 0.0

    @pytest.mark.parametrize("value", [None, "", "soon", "-5"])
    def test_unparseable_values_are_ignored(self, value: str | None) -> None:
        assert parse_retry_after(value, now=self.NOW) is None


def test_backoff_uses_full_jitter_and_respects_cap() -> None:
    assert backoff_delay(0, base=0.5, cap=20, rng=lambda: 1.0) == 0.5
    assert backoff_delay(3, base=0.5, cap=20, rng=lambda: 1.0) == 4.0
    assert backoff_delay(10, base=0.5, cap=20, rng=lambda: 1.0) == 20.0
    assert backoff_delay(3, base=0.5, cap=20, rng=lambda: 0.0) == 0.0
    assert backoff_delay(3, base=0.5, cap=20, rng=lambda: 0.25) == 1.0


class TestCallWithRetries:
    def test_recovers_after_transient_failures(self) -> None:
        calls = iter([TransientError("503"), TransientError("502"), "ok"])
        slept: list[float] = []

        def func() -> str:
            item = next(calls)
            if isinstance(item, Exception):
                raise item
            return item

        result = call_with_retries(func, RetryPolicy(max_attempts=3), sleep=slept.append, rng=lambda: 1.0)
        assert result == "ok"
        assert slept == [0.5, 1.0]

    def test_gives_up_after_max_attempts(self) -> None:
        attempts = 0

        def func() -> None:
            nonlocal attempts
            attempts += 1
            raise TransientError("still down")

        with pytest.raises(TransientError):
            call_with_retries(func, RetryPolicy(max_attempts=3), sleep=lambda _: None)
        assert attempts == 3

    def test_permanent_errors_are_not_retried(self) -> None:
        attempts = 0

        def func() -> None:
            nonlocal attempts
            attempts += 1
            raise PermanentError("bad sku", code="SKU_NOT_FOUND")

        with pytest.raises(PermanentError):
            call_with_retries(func, RetryPolicy(max_attempts=5), sleep=lambda _: None)
        assert attempts == 1

    def test_short_retry_after_is_honored_inline(self) -> None:
        calls = iter([TransientError("429", retry_after=3.0), "ok"])
        slept: list[float] = []

        def func() -> str:
            item = next(calls)
            if isinstance(item, Exception):
                raise item
            return item

        assert call_with_retries(func, RetryPolicy(), sleep=slept.append) == "ok"
        assert slept == [3.0]

    def test_long_retry_after_is_escalated_to_the_queue(self) -> None:
        slept: list[float] = []

        def func() -> None:
            raise TransientError("429", retry_after=120.0)

        with pytest.raises(TransientError) as info:
            call_with_retries(func, RetryPolicy(max_inline_wait=10), sleep=slept.append)
        assert slept == []
        assert info.value.retry_after == 120.0


@pytest.mark.parametrize(
    ("receive_count", "retry_after", "expected"),
    [(1, None, 30), (2, None, 60), (4, None, 240), (9, None, 900), (1, 120.0, 120), (3, 0.2, 1)],
)
def test_queue_backoff_seconds(receive_count: int, retry_after: float | None, expected: int) -> None:
    assert queue_backoff_seconds(receive_count, retry_after) == expected
