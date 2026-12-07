"""Canonical data model shared by every component.

Both Shopify and Magento webhooks are normalized into :class:`Order`. The worker
only ever sees this model, so adding a third storefront means writing one more
normalizer, not touching the ERP side.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

Source = Literal["shopify", "magento"]

TENANT_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
_EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_EXTERNAL_ID_PATTERN = re.compile(r"^SHOP-(shopify|magento)-(.+)$")


def is_valid_tenant_id(value: str | None) -> bool:
    """Tenant ids end up in Secrets Manager names and DynamoDB keys: keep them boring."""
    return bool(value) and TENANT_ID_PATTERN.fullmatch(value or "") is not None


def build_external_id(source: str, source_order_id: str) -> str:
    """Build the ERP-side idempotency key agreed with the RESTlet contract."""
    return f"SHOP-{source}-{source_order_id}"


def parse_external_id(external_id: str) -> tuple[Source, str]:
    """Split ``SHOP-<source>-<orderId>`` back into its parts."""
    match = _EXTERNAL_ID_PATTERN.fullmatch(external_id)
    if match is None:
        raise ValueError(f"not a storefront external id: {external_id!r}")
    source: Source = "shopify" if match.group(1) == "shopify" else "magento"
    return source, match.group(2)


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Customer(_Frozen):
    email: str
    first_name: str = Field(min_length=1)
    last_name: str = Field(min_length=1)

    @field_validator("email")
    @classmethod
    def _check_email(cls, value: str) -> str:
        value = value.strip().lower()
        if not _EMAIL_PATTERN.fullmatch(value):
            raise ValueError("invalid email address")
        return value


class Address(_Frozen):
    name: str = Field(min_length=1)
    line1: str = Field(min_length=1)
    line2: str = ""
    city: str = Field(min_length=1)
    state: str = ""
    zip: str = ""
    country: str = Field(min_length=2, max_length=2, description="ISO 3166-1 alpha-2")

    @field_validator("country")
    @classmethod
    def _upper_country(cls, value: str) -> str:
        return value.upper()


class LineItem(_Frozen):
    sku: str = Field(min_length=1)
    quantity: int = Field(gt=0)
    unit_price: Decimal = Field(ge=0, decimal_places=4)


class Order(_Frozen):
    """A storefront order in platform-neutral form."""

    tenant_id: str
    source: Source
    source_order_id: str = Field(min_length=1, description="Platform internal id")
    order_number: str = Field(default="", description="Human-facing number, e.g. #1001")
    order_date: date
    currency: str = Field(min_length=3, max_length=3)
    customer: Customer
    ship_to: Address
    items: list[LineItem] = Field(min_length=1)
    shipping_cost: Decimal = Field(default=Decimal("0"), ge=0)

    @field_validator("tenant_id")
    @classmethod
    def _check_tenant(cls, value: str) -> str:
        if not is_valid_tenant_id(value):
            raise ValueError("tenant id must match ^[a-z0-9][a-z0-9-]{0,31}$")
        return value

    @field_validator("currency")
    @classmethod
    def _upper_currency(cls, value: str) -> str:
        value = value.upper()
        if not value.isalpha():
            raise ValueError("currency must be an ISO 4217 code")
        return value

    @property
    def external_id(self) -> str:
        return build_external_id(self.source, self.source_order_id)

    @property
    def state_key(self) -> str:
        return f"{self.tenant_id}#{self.external_id}"


def _money(value: Decimal) -> float:
    """JSON numbers for the RESTlet. Two decimals is what the ERP stores."""
    return float(value.quantize(Decimal("0.01")))


def to_restlet_payload(order: Order) -> dict[str, Any]:
    """Map a canonical order to the exact JSON body the NetSuite RESTlet expects.

    The shape is a contract with the sibling SuiteScript project; do not add keys
    without changing both sides.
    """
    ship = order.ship_to
    return {
        "externalId": order.external_id,
        "orderDate": order.order_date.isoformat(),
        "currency": order.currency,
        "customer": {
            "email": order.customer.email,
            "firstName": order.customer.first_name,
            "lastName": order.customer.last_name,
        },
        "shipTo": {
            "name": ship.name,
            "line1": ship.line1,
            "line2": ship.line2,
            "city": ship.city,
            "state": ship.state,
            "zip": ship.zip,
            "country": ship.country,
        },
        "items": [
            {"sku": item.sku, "quantity": item.quantity, "unitPrice": _money(item.unit_price)} for item in order.items
        ],
        "shippingCost": _money(order.shipping_cost),
        "source": order.source,
    }


class SyncResult(_Frozen):
    """Outcome of pushing one order to an ERP target."""

    internal_id: str
    duplicate: bool = False
    target: Literal["restlet", "soap"] = "restlet"


class TrackingInfo(_Frozen):
    number: str = Field(min_length=1)
    carrier: str = ""
    url: str = ""


class FulfillmentEvent(BaseModel):
    """Event the ERP posts back when an order ships (see README for the contract)."""

    model_config = ConfigDict(frozen=True, extra="ignore", populate_by_name=True)

    external_id: str = Field(alias="externalId")
    internal_id: str = Field(alias="internalId")
    fulfillment_id: str = Field(alias="fulfillmentId", min_length=1)
    shipped_at: str = Field(alias="shippedAt")
    tracking: list[TrackingInfo] = Field(default_factory=list)
    notify_customer: bool = Field(default=True, alias="notifyCustomer")

    @field_validator("external_id")
    @classmethod
    def _check_external_id(cls, value: str) -> str:
        parse_external_id(value)
        return value
