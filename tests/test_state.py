from __future__ import annotations

import pytest

from conftest import AwsResources, load_fixture
from sync.models import Order, SyncResult
from sync.normalize import normalize_shopify, parse_json
from sync.state import ENQUEUED, FAILED, PENDING, SYNCED, IdempotencyStore, SyncStateRepository


@pytest.fixture
def order() -> Order:
    return normalize_shopify(parse_json(load_fixture("shopify_order.json")), "acme")


class FakeClock:
    def __init__(self, now: float = 1_795_000_000) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class TestIdempotencyStore:
    def test_first_claim_wins_and_second_is_duplicate(self, aws: AwsResources, order: Order) -> None:
        store = IdempotencyStore(aws.idempotency_table)
        key = store.key_for(order)
        assert key == "acme#shopify#5820193847123"
        assert store.claim(key) is True
        assert store.claim(key) is False

    def test_enqueued_record_is_never_reclaimed(self, aws: AwsResources, order: Order) -> None:
        clock = FakeClock()
        store = IdempotencyStore(aws.idempotency_table, clock=clock)
        key = store.key_for(order)
        store.claim(key)
        store.mark_enqueued(key, "msg-1")
        clock.now += 3600
        assert store.claim(key) is False
        assert store.get(key)["status"] == ENQUEUED

    def test_stale_received_record_can_be_reclaimed_after_a_crash(self, aws: AwsResources, order: Order) -> None:
        clock = FakeClock()
        store = IdempotencyStore(aws.idempotency_table, stale_after_seconds=300, clock=clock)
        key = store.key_for(order)
        store.claim(key)  # Lambda "crashes" before enqueueing
        clock.now += 60
        assert store.claim(key) is False  # still within the window: a concurrent delivery
        clock.now += 300
        assert store.claim(key) is True

    def test_release_allows_retry_and_sets_ttl(self, aws: AwsResources, order: Order) -> None:
        clock = FakeClock()
        store = IdempotencyStore(aws.idempotency_table, ttl_days=30, clock=clock)
        key = store.key_for(order)
        store.claim(key)
        assert int(store.get(key)["expires_at"]) == int(clock.now) + 30 * 86_400
        store.release(key)
        assert store.get(key) is None
        assert store.claim(key) is True


class TestSyncState:
    def test_attempts_increment_until_synced(self, aws: AwsResources, order: Order) -> None:
        repo = SyncStateRepository(aws.state_table)
        assert repo.start_attempt(order) == 1
        repo.mark_retrying(order.state_key, "HTTP_503", "unavailable")
        assert repo.get(order.state_key)["status"] == PENDING
        assert repo.start_attempt(order) == 2

        repo.mark_synced(order.state_key, SyncResult(internal_id="48213"))
        item = repo.get(order.state_key)
        assert item["status"] == SYNCED
        assert item["netsuite_internal_id"] == "48213"
        assert "last_error" not in item
        assert repo.start_attempt(order) is None

    def test_failed_orders_can_be_attempted_again(self, aws: AwsResources, order: Order) -> None:
        repo = SyncStateRepository(aws.state_table)
        repo.start_attempt(order)
        repo.mark_failed(order.state_key, "SKU_NOT_FOUND", "SKU not found in NetSuite: X")
        item = repo.get(order.state_key)
        assert (item["status"], item["last_error_code"]) == (FAILED, "SKU_NOT_FOUND")
        assert repo.start_attempt(order) == 2

    def test_fulfillment_is_recorded_once(self, aws: AwsResources, order: Order) -> None:
        repo = SyncStateRepository(aws.state_table)
        repo.start_attempt(order)
        assert repo.mark_fulfilled(order.state_key, "IF-1", "ref", ["T1"]) is False  # not synced yet
        repo.mark_synced(order.state_key, SyncResult(internal_id="48213"))
        assert repo.mark_fulfilled(order.state_key, "IF-1", "ref", ["T1"]) is True
        assert repo.mark_fulfilled(order.state_key, "IF-1", "ref", ["T1"]) is False
        assert repo.mark_fulfilled(order.state_key, "IF-2", "ref2", ["T2"]) is True  # partial shipment
        assert repo.get(order.state_key)["fulfillment_ids"] == {"IF-1", "IF-2"}
