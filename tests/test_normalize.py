from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

import pytest
from pydantic import ValidationError

from conftest import load_fixture, load_json
from sync.models import LineItem, Order, parse_external_id, to_restlet_payload
from sync.normalize import NormalizationError, normalize_magento, normalize_shopify, parse_json


def shopify_payload() -> dict:
    return parse_json(load_fixture("shopify_order.json"))


def magento_payload() -> dict:
    return parse_json(load_fixture("magento_order.json"))


class TestShopify:
    def test_fixture_normalizes_to_canonical_order(self) -> None:
        order = normalize_shopify(shopify_payload(), "acme")

        assert order.source == "shopify"
        assert order.source_order_id == "5820193847123"
        assert order.external_id == "SHOP-shopify-5820193847123"
        assert order.order_number == "#1042"
        # 21:47 at UTC-5 is already the next day in UTC; the shop-local date wins.
        assert order.order_date == date(2026, 11, 20)
        assert order.currency == "USD"
        assert order.customer.email == "jane.doe@example.com"  # lower-cased
        assert (order.customer.first_name, order.customer.last_name) == ("Jane", "Doe")
        assert order.ship_to.name == "Jane Doe"
        assert order.ship_to.line2 == "Suite 4"
        assert order.ship_to.state == "OR"
        assert order.ship_to.country == "US"
        assert order.items == [
            LineItem(sku="SOCK-TRL-M-CHR", quantity=3, unit_price=Decimal("12.99")),
            LineItem(sku="BTL-750-SAGE", quantity=1, unit_price=Decimal("66.00")),
        ]
        assert order.shipping_cost == Decimal("8.99")

    def test_shipping_falls_back_to_sum_of_shipping_lines(self) -> None:
        payload = shopify_payload()
        del payload["total_shipping_price_set"]
        payload["shipping_lines"].append({"price": "2.01"})
        assert normalize_shopify(payload, "acme").shipping_cost == Decimal("11.00")

    def test_line_without_sku_is_rejected(self) -> None:
        payload = shopify_payload()
        payload["line_items"][1]["sku"] = ""
        with pytest.raises(NormalizationError, match="without SKU"):
            normalize_shopify(payload, "acme")

    def test_order_without_any_email_is_rejected(self) -> None:
        payload = shopify_payload()
        payload["email"] = None
        payload["customer"]["email"] = None
        with pytest.raises(NormalizationError, match="email"):
            normalize_shopify(payload, "acme")

    def test_missing_shipping_address_fails_validation(self) -> None:
        payload = shopify_payload()
        del payload["shipping_address"]
        with pytest.raises(ValidationError):
            normalize_shopify(payload, "acme")


class TestMagento:
    def test_fixture_normalizes_and_skips_configurable_children(self) -> None:
        order = normalize_magento(magento_payload(), "acme")

        assert order.source == "magento"
        assert order.source_order_id == "3187"
        assert order.order_number == "000003187"
        assert order.external_id == "SHOP-magento-3187"
        assert order.order_date == date(2026, 11, 21)
        assert order.customer.email == "sam.rivera@example.com"
        assert order.ship_to.name == "Sam Rivera"
        assert order.ship_to.line1 == "742 Sample Avenue"
        assert order.ship_to.line2 == "Apt 12B"
        assert order.ship_to.state == "WY"
        # Parent configurable line kept with its price; the zero-priced child dropped.
        assert order.items == [
            LineItem(sku="JKT-SHELL-L-BLU", quantity=1, unit_price=Decimal("149.5")),
            LineItem(sku="CAP-WOOL-OS", quantity=2, unit_price=Decimal("20")),
        ]
        assert order.shipping_cost == Decimal("15")

    def test_unwrapped_payload_is_accepted(self) -> None:
        bare = magento_payload()["order"]
        assert normalize_magento(bare, "acme").source_order_id == "3187"

    def test_fractional_quantity_is_rejected(self) -> None:
        payload = magento_payload()
        payload["order"]["items"][2]["qty_ordered"] = Decimal("1.5")
        with pytest.raises(NormalizationError, match="fractional"):
            normalize_magento(payload, "acme")

    def test_missing_shipping_assignment_fails_validation(self) -> None:
        payload = magento_payload()
        payload["order"]["extension_attributes"]["shipping_assignments"] = []
        with pytest.raises(ValidationError):
            normalize_magento(payload, "acme")


class TestContract:
    def test_restlet_payload_matches_erp_contract_exactly(self) -> None:
        payload = to_restlet_payload(normalize_shopify(shopify_payload(), "acme"))
        assert payload == {
            "externalId": "SHOP-shopify-5820193847123",
            "orderDate": "2026-11-20",
            "currency": "USD",
            "customer": {"email": "jane.doe@example.com", "firstName": "Jane", "lastName": "Doe"},
            "shipTo": {
                "name": "Jane Doe",
                "line1": "100 Example Street",
                "line2": "Suite 4",
                "city": "Springfield",
                "state": "OR",
                "zip": "97477",
                "country": "US",
            },
            "items": [
                {"sku": "SOCK-TRL-M-CHR", "quantity": 3, "unitPrice": 12.99},
                {"sku": "BTL-750-SAGE", "quantity": 1, "unitPrice": 66.0},
            ],
            "shippingCost": 8.99,
            "source": "shopify",
        }
        # Must serialize to plain JSON numbers (no Decimal, no strings).
        assert json.loads(json.dumps(payload)) == payload

    def test_canonical_order_round_trips_through_json(self) -> None:
        order = normalize_magento(magento_payload(), "acme")
        assert Order.model_validate_json(order.model_dump_json()) == order

    def test_external_id_round_trip(self) -> None:
        assert parse_external_id("SHOP-magento-3187") == ("magento", "3187")
        with pytest.raises(ValueError, match="not a storefront external id"):
            parse_external_id("SO-12345")

    @pytest.mark.parametrize("tenant", ["", "ACME", "a/b", "x" * 40, "../etc"])
    def test_unsafe_tenant_ids_are_rejected(self, tenant: str) -> None:
        with pytest.raises(ValidationError):
            normalize_shopify(shopify_payload(), tenant)


@pytest.mark.parametrize("body", [b"not json", b"[1, 2]", b"\xff\xfe"])
def test_parse_json_rejects_non_objects(body: bytes) -> None:
    with pytest.raises(NormalizationError):
        parse_json(body)


def test_parse_json_keeps_money_as_decimal() -> None:
    """Magento sends JSON numbers; parsing them as float would invite 0.1 + 0.2 errors."""
    data = parse_json(load_fixture("magento_order.json"))
    assert isinstance(data["order"]["items"][0]["price"], Decimal)
    assert isinstance(load_json("magento_order.json")["order"]["items"][0]["price"], float)
