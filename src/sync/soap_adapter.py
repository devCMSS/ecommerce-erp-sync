"""Legacy SOAP 1.1 order adapter.

Some tenants still feed an older order-entry system that only speaks SOAP. The
worker selects this adapter instead of the RESTlet when the tenant's ERP config
says ``"target": "soap"``.

Why a hand-built envelope with lxml instead of zeep:

* One operation with a stable, small message. zeep's value (generating calls from
  arbitrary WSDLs) does not pay for itself here.
* Cold start and package size: zeep downloads and parses the WSDL at client
  construction and adds several dependencies. lxml alone is one wheel.
* Full control over the WS-Security header and fault mapping, which is where
  legacy endpoints are usually quirky.

The trade-off is drift: if the WSDL changes, nothing regenerates. The test suite
guards against that by validating the envelope we build against the XML Schema
embedded in the WSDL fixture (``tests/fixtures/legacy_order_service.wsdl``) and
checking that the SOAPAction matches the WSDL binding.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import httpx
from lxml import etree

from sync.models import Order, SyncResult
from sync.retry import (
    Decision,
    PermanentError,
    RetryPolicy,
    TransientError,
    call_with_retries,
    classify_status,
    parse_retry_after,
)

SOAP_ENV_NS = "http://schemas.xmlsoap.org/soap/envelope/"
WSSE_NS = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd"
# Token-type URI from the WS-Security UsernameToken profile (plain-text over TLS).
WSSE_PLAINTEXT_TYPE = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordText"
LEGACY_NS = "urn:example:legacy-orders:v1"
SOAP_ACTION = f"{LEGACY_NS}/SubmitOrder"

# Hardened parser for responses: no entity expansion, no network access (XXE).
_SAFE_PARSER = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)


@dataclass(frozen=True)
class SoapConfig:
    endpoint: str
    username: str
    password: str


def _el(parent: Any, tag: str, text: str | None = None, ns: str = LEGACY_NS) -> Any:
    child = etree.SubElement(parent, f"{{{ns}}}{tag}")
    if text is not None:
        child.text = text
    return child


def _amount(value: Decimal) -> str:
    return str(value.quantize(Decimal("0.01")))


def build_envelope(order: Order, config: SoapConfig) -> bytes:
    """Build the ``SubmitOrder`` SOAP 1.1 request with a WS-Security UsernameToken."""
    nsmap = {"soapenv": SOAP_ENV_NS, "lo": LEGACY_NS}
    envelope = etree.Element(f"{{{SOAP_ENV_NS}}}Envelope", nsmap=nsmap)

    header = _el(envelope, "Header", ns=SOAP_ENV_NS)
    security = etree.SubElement(header, f"{{{WSSE_NS}}}Security", nsmap={"wsse": WSSE_NS})
    security.set(f"{{{SOAP_ENV_NS}}}mustUnderstand", "1")
    token = _el(security, "UsernameToken", ns=WSSE_NS)
    _el(token, "Username", config.username, ns=WSSE_NS)
    _el(token, "Password", config.password, ns=WSSE_NS).set("Type", WSSE_PLAINTEXT_TYPE)

    body = _el(envelope, "Body", ns=SOAP_ENV_NS)
    request = _el(body, "SubmitOrderRequest")
    _el(request, "ExternalId", order.external_id)
    _el(request, "OrderDate", order.order_date.isoformat())
    _el(request, "Currency", order.currency)
    _el(request, "Source", order.source)

    customer = _el(request, "Customer")
    _el(customer, "Email", order.customer.email)
    _el(customer, "FirstName", order.customer.first_name)
    _el(customer, "LastName", order.customer.last_name)

    ship = order.ship_to
    ship_to = _el(request, "ShipTo")
    for tag, value in (
        ("Name", ship.name),
        ("Line1", ship.line1),
        ("Line2", ship.line2),
        ("City", ship.city),
        ("State", ship.state),
        ("Zip", ship.zip),
        ("Country", ship.country),
    ):
        _el(ship_to, tag, value)

    lines = _el(request, "Lines")
    for item in order.items:
        line = _el(lines, "Line")
        _el(line, "Sku", item.sku)
        _el(line, "Quantity", str(item.quantity))
        _el(line, "UnitPrice", _amount(item.unit_price))

    _el(request, "ShippingCost", _amount(order.shipping_cost))
    return etree.tostring(envelope, xml_declaration=True, encoding="utf-8")


def parse_response(status_code: int, content: bytes, retry_after: str | None = None) -> SyncResult:
    """Map an HTTP response from the SOAP endpoint to a result or a classified error.

    SOAP 1.1 returns faults with HTTP 500, so the fault code (Client vs Server)
    decides retryability, not the status code.
    """
    root = None
    if content.strip():
        try:
            root = etree.fromstring(content, parser=_SAFE_PARSER)
        except etree.XMLSyntaxError:
            root = None

    if root is not None:
        fault = root.find(f".//{{{SOAP_ENV_NS}}}Fault")
        if fault is not None:
            code = (fault.findtext("faultcode") or "").strip()
            reason = (fault.findtext("faultstring") or "SOAP fault").strip()
            local = code.split(":")[-1]
            if local.startswith("Server"):
                raise TransientError(f"SOAP server fault: {reason}", code="SOAP_SERVER", status_code=status_code)
            raise PermanentError(f"SOAP client fault: {reason}", code="SOAP_CLIENT", status_code=status_code)

    decision = classify_status(status_code)
    if decision is Decision.RETRY:
        raise TransientError(
            f"SOAP endpoint returned HTTP {status_code}",
            code=f"HTTP_{status_code}",
            status_code=status_code,
            retry_after=parse_retry_after(retry_after),
        )
    if decision is Decision.PERMANENT or root is None:
        raise PermanentError(f"SOAP endpoint returned HTTP {status_code}", code=f"HTTP_{status_code}")

    response = root.find(f".//{{{LEGACY_NS}}}SubmitOrderResponse")
    order_id = response.findtext(f"{{{LEGACY_NS}}}OrderId") if response is not None else None
    result = response.findtext(f"{{{LEGACY_NS}}}Result") if response is not None else None
    if not order_id:
        raise PermanentError("SOAP response without OrderId", code="UNEXPECTED_RESPONSE")
    return SyncResult(internal_id=order_id.strip(), duplicate=(result or "").strip() == "Duplicate", target="soap")


class SoapOrderClient:
    def __init__(
        self,
        config: SoapConfig,
        http: httpx.Client,
        *,
        policy: RetryPolicy | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        self.config = config
        self.http = http
        self.policy = policy or RetryPolicy()
        self._sleep = sleep

    def push_order(self, order: Order) -> SyncResult:
        envelope = build_envelope(order, self.config)
        kwargs: dict[str, Any] = {}
        if self._sleep is not None:
            kwargs["sleep"] = self._sleep
        return call_with_retries(lambda: self._post_once(envelope), self.policy, **kwargs)

    def _post_once(self, envelope: bytes) -> SyncResult:
        headers = {"Content-Type": "text/xml; charset=utf-8", "SOAPAction": f'"{SOAP_ACTION}"'}
        try:
            response = self.http.post(self.config.endpoint, content=envelope, headers=headers)
        except httpx.TimeoutException as exc:
            raise TransientError(f"timeout calling SOAP endpoint: {exc}", code="TIMEOUT") from exc
        except httpx.TransportError as exc:
            raise TransientError(f"network error calling SOAP endpoint: {exc}", code="NETWORK") from exc
        return parse_response(response.status_code, response.content, response.headers.get("Retry-After"))
