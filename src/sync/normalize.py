"""Normalize Shopify and Magento 2 order payloads into the canonical :class:`Order`.

Each platform gets a small Pydantic model describing *only the fields we read*
(``extra="ignore"``), so webhook payloads can grow new fields without breaking
ingest, while missing required fields fail validation loudly.
"""

from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from sync.models import Address, Customer, LineItem, Order, Source


class NormalizationError(ValueError):
    """The payload is syntactically valid JSON but not a usable order."""


class _Lenient(BaseModel):
    model_config = ConfigDict(extra="ignore")


# --------------------------------------------------------------------------- Shopify


class _ShopifyMoney(_Lenient):
    amount: Decimal


class _ShopifyMoneySet(_Lenient):
    shop_money: _ShopifyMoney


class _ShopifyAddress(_Lenient):
    first_name: str | None = None
    last_name: str | None = None
    name: str | None = None
    address1: str
    address2: str | None = None
    city: str
    province_code: str | None = None
    zip: str | None = None
    country_code: str


class _ShopifyCustomer(_Lenient):
    email: str | None = None
    first_name: str | None = None
    last_name: str | None = None


class _ShopifyLineItem(_Lenient):
    sku: str | None = None
    quantity: int
    price: Decimal


class _ShopifyShippingLine(_Lenient):
    price: Decimal


class _ShopifyOrder(_Lenient):
    id: int
    name: str = ""
    email: str | None = None
    created_at: datetime
    currency: str
    customer: _ShopifyCustomer | None = None
    shipping_address: _ShopifyAddress
    line_items: list[_ShopifyLineItem] = Field(min_length=1)
    shipping_lines: list[_ShopifyShippingLine] = Field(default_factory=list)
    total_shipping_price_set: _ShopifyMoneySet | None = None


def normalize_shopify(payload: dict[str, Any], tenant_id: str) -> Order:
    """Map a Shopify ``orders/create`` (or ``orders/paid``) webhook body."""
    raw = _ShopifyOrder.model_validate(payload)
    customer = raw.customer or _ShopifyCustomer()
    address = raw.shipping_address

    email = raw.email or customer.email
    if not email:
        raise NormalizationError("Shopify order has no customer email")

    missing_sku = [str(i) for i, line in enumerate(raw.line_items) if not line.sku]
    if missing_sku:
        raise NormalizationError(f"Shopify line items without SKU at index {', '.join(missing_sku)}")

    if raw.total_shipping_price_set is not None:
        shipping = raw.total_shipping_price_set.shop_money.amount
    else:
        shipping = sum((line.price for line in raw.shipping_lines), Decimal("0"))

    first = customer.first_name or address.first_name or ""
    last = customer.last_name or address.last_name or ""
    ship_name = address.name or f"{address.first_name or ''} {address.last_name or ''}".strip()

    return Order(
        tenant_id=tenant_id,
        source="shopify",
        source_order_id=str(raw.id),
        order_number=raw.name,
        # Shopify sends the shop-local timestamp with its offset; the ERP wants the
        # calendar date the customer saw, so we keep the local date as-is.
        order_date=raw.created_at.date(),
        currency=raw.currency,
        customer=Customer(email=email, first_name=first, last_name=last),
        ship_to=Address(
            name=ship_name,
            line1=address.address1,
            line2=address.address2 or "",
            city=address.city,
            state=address.province_code or "",
            zip=address.zip or "",
            country=address.country_code,
        ),
        items=[LineItem(sku=line.sku or "", quantity=line.quantity, unit_price=line.price) for line in raw.line_items],
        shipping_cost=shipping,
    )


# --------------------------------------------------------------------------- Magento 2


class _MagentoAddress(_Lenient):
    firstname: str
    lastname: str
    street: list[str] = Field(min_length=1)
    city: str
    region_code: str | None = None
    postcode: str | None = None
    country_id: str


class _MagentoShipping(_Lenient):
    address: _MagentoAddress


class _MagentoShippingAssignment(_Lenient):
    shipping: _MagentoShipping


class _MagentoExtensionAttributes(_Lenient):
    shipping_assignments: list[_MagentoShippingAssignment] = Field(min_length=1)


class _MagentoItem(_Lenient):
    item_id: int | None = None
    sku: str
    qty_ordered: Decimal
    price: Decimal
    product_type: str | None = None
    parent_item_id: int | None = None


class _MagentoOrder(_Lenient):
    entity_id: int
    increment_id: str = ""
    created_at: datetime
    order_currency_code: str
    customer_email: str
    customer_firstname: str | None = None
    customer_lastname: str | None = None
    shipping_amount: Decimal = Decimal("0")
    items: list[_MagentoItem] = Field(min_length=1)
    extension_attributes: _MagentoExtensionAttributes


def normalize_magento(payload: dict[str, Any], tenant_id: str) -> Order:
    """Map a Magento 2 order (shape of ``GET /V1/orders/{id}``).

    The webhook extension may post the order bare or wrapped as ``{"order": {...}}``.
    """
    body = payload.get("order", payload)
    raw = _MagentoOrder.model_validate(body)
    address = raw.extension_attributes.shipping_assignments[0].shipping.address

    # Configurable and bundle products appear twice: the parent line carries the
    # price (and, for configurables, the selected simple SKU) and the child line
    # repeats the SKU with price 0 and a parent_item_id. Keep top-level lines only.
    top_level = [item for item in raw.items if item.parent_item_id is None]
    items: list[LineItem] = []
    for item in top_level:
        if item.qty_ordered != item.qty_ordered.to_integral_value():
            raise NormalizationError(f"fractional quantity for SKU {item.sku}")
        items.append(LineItem(sku=item.sku, quantity=int(item.qty_ordered), unit_price=item.price))

    return Order(
        tenant_id=tenant_id,
        source="magento",
        source_order_id=str(raw.entity_id),
        order_number=raw.increment_id,
        # Magento stores created_at in UTC without an offset.
        order_date=raw.created_at.date(),
        currency=raw.order_currency_code,
        customer=Customer(
            email=raw.customer_email,
            first_name=raw.customer_firstname or address.firstname,
            last_name=raw.customer_lastname or address.lastname,
        ),
        ship_to=Address(
            name=f"{address.firstname} {address.lastname}",
            line1=address.street[0],
            line2=", ".join(address.street[1:]),
            city=address.city,
            state=address.region_code or "",
            zip=address.postcode or "",
            country=address.country_id,
        ),
        items=items,
        shipping_cost=raw.shipping_amount,
    )


def parse_json(body: bytes) -> dict[str, Any]:
    """Parse a webhook body keeping money as Decimal (never float)."""
    try:
        data = json.loads(body, parse_float=Decimal)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise NormalizationError(f"body is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise NormalizationError("body must be a JSON object")
    return data


def normalize(source: Source, payload: dict[str, Any], tenant_id: str) -> Order:
    if source == "shopify":
        return normalize_shopify(payload, tenant_id)
    return normalize_magento(payload, tenant_id)
