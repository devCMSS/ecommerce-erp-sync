"""Storefront clients used to push fulfillments back to Shopify and Magento 2.

* Shopify: the fulfillment-orders flow of the Admin REST API (the legacy
  ``POST /orders/{id}/fulfillments.json`` endpoint is deprecated). First list the
  order's fulfillment orders, then create one fulfillment covering the open ones.
* Magento 2: ``POST /rest/V1/order/{orderId}/ship`` with an integration access
  token. Omitting ``items`` ships every remaining item on the order.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol

import httpx

from sync.models import FulfillmentEvent
from sync.retry import (
    Decision,
    PermanentError,
    RetryPolicy,
    TransientError,
    call_with_retries,
    classify_status,
    parse_retry_after,
)

ALREADY_FULFILLED = "already-fulfilled"


class StorefrontClient(Protocol):
    def create_fulfillment(self, order_id: str, event: FulfillmentEvent) -> str:
        """Create the shipment and return the storefront's fulfillment/shipment id."""
        ...


def _check(response: httpx.Response, what: str) -> None:
    decision = classify_status(response.status_code)
    if decision is Decision.SUCCESS:
        return
    message = f"{what} returned HTTP {response.status_code}: {response.text[:200]}"
    if decision is Decision.RETRY:
        raise TransientError(
            message,
            code=f"HTTP_{response.status_code}",
            status_code=response.status_code,
            retry_after=parse_retry_after(response.headers.get("Retry-After")),
        )
    raise PermanentError(message, code=f"HTTP_{response.status_code}", status_code=response.status_code)


def _send(http: httpx.Client, method: str, url: str, **kwargs: Any) -> httpx.Response:
    try:
        return http.request(method, url, **kwargs)
    except httpx.TransportError as exc:
        raise TransientError(f"network error calling storefront: {exc}", code="NETWORK") from exc


class _RetryingClient:
    def __init__(self, http: httpx.Client, policy: RetryPolicy | None, sleep: Callable[[float], None] | None) -> None:
        self.http = http
        self.policy = policy or RetryPolicy(max_attempts=2, max_delay=2.0, max_inline_wait=5.0)
        self._sleep = sleep

    def _retry(self, func: Callable[[], str]) -> str:
        kwargs: dict[str, Any] = {}
        if self._sleep is not None:
            kwargs["sleep"] = self._sleep
        return call_with_retries(func, self.policy, **kwargs)


class ShopifyClient(_RetryingClient):
    def __init__(
        self,
        shop_domain: str,
        access_token: str,
        http: httpx.Client,
        *,
        api_version: str = "2025-10",
        policy: RetryPolicy | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        super().__init__(http, policy, sleep)
        self.base = f"https://{shop_domain}/admin/api/{api_version}"
        self.headers = {"X-Shopify-Access-Token": access_token, "Content-Type": "application/json"}

    def create_fulfillment(self, order_id: str, event: FulfillmentEvent) -> str:
        return self._retry(lambda: self._create_once(order_id, event))

    def _create_once(self, order_id: str, event: FulfillmentEvent) -> str:
        listing_url = f"{self.base}/orders/{order_id}/fulfillment_orders.json"
        listing = _send(self.http, "GET", listing_url, headers=self.headers)
        _check(listing, "Shopify fulfillment_orders")
        open_orders = [
            fo["id"]
            for fo in listing.json().get("fulfillment_orders", [])
            if fo.get("status") in ("open", "in_progress")
        ]
        if not open_orders:
            # Already fulfilled, e.g. a retried callback after a partial failure.
            return ALREADY_FULFILLED

        fulfillment: dict[str, Any] = {
            "line_items_by_fulfillment_order": [{"fulfillment_order_id": fo_id} for fo_id in open_orders],
            "notify_customer": event.notify_customer,
        }
        if event.tracking:
            first = event.tracking[0]
            info = {"number": first.number, "company": first.carrier}
            if first.url:
                info["url"] = first.url
            fulfillment["tracking_info"] = info

        created = _send(
            self.http, "POST", f"{self.base}/fulfillments.json", headers=self.headers, json={"fulfillment": fulfillment}
        )
        _check(created, "Shopify create fulfillment")
        return str(created.json()["fulfillment"]["id"])


class MagentoClient(_RetryingClient):
    def __init__(
        self,
        base_url: str,
        access_token: str,
        http: httpx.Client,
        *,
        policy: RetryPolicy | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        super().__init__(http, policy, sleep)
        self.base = base_url.rstrip("/") + "/rest/V1"
        self.headers = {"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"}

    def create_fulfillment(self, order_id: str, event: FulfillmentEvent) -> str:
        return self._retry(lambda: self._create_once(order_id, event))

    def _create_once(self, order_id: str, event: FulfillmentEvent) -> str:
        body = {
            "notify": event.notify_customer,
            "tracks": [
                {"track_number": t.number, "title": t.carrier or "Carrier", "carrier_code": "custom"}
                for t in event.tracking
            ],
        }
        response = _send(self.http, "POST", f"{self.base}/order/{order_id}/ship", headers=self.headers, json=body)
        _check(response, "Magento ship")
        # Magento returns the new shipment id as a bare JSON scalar.
        return str(response.json())
