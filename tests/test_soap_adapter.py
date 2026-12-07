from __future__ import annotations

import copy
from pathlib import Path

import httpx
import pytest
import respx
from lxml import etree

from conftest import FIXTURES, SOAP_ENDPOINT, SOAP_ERP_CONFIG, load_fixture
from sync.models import Order
from sync.netsuite import RestletClient
from sync.normalize import normalize_magento, parse_json
from sync.retry import PermanentError, TransientError
from sync.soap_adapter import (
    LEGACY_NS,
    SOAP_ACTION,
    SOAP_ENV_NS,
    WSSE_NS,
    SoapConfig,
    SoapOrderClient,
    build_envelope,
    parse_response,
)
from sync.targets import build_erp_client

WSDL_NS = "http://schemas.xmlsoap.org/wsdl/"
WSDL_SOAP_NS = "http://schemas.xmlsoap.org/wsdl/soap/"
XSD_NS = "http://www.w3.org/2001/XMLSchema"
CONFIG = SoapConfig(SOAP_ENDPOINT, "integration", "not-a-real-password")


@pytest.fixture
def order() -> Order:
    return normalize_magento(parse_json(load_fixture("magento_order.json")), "legacy-co")


@pytest.fixture(scope="module")
def wsdl() -> etree._Element:
    return etree.parse(str(FIXTURES / "legacy_order_service.wsdl")).getroot()


def soap_response(result: str = "Created", order_id: str = "LEG-000918") -> bytes:
    return f"""<?xml version="1.0" encoding="utf-8"?>
<soapenv:Envelope xmlns:soapenv="{SOAP_ENV_NS}" xmlns:lo="{LEGACY_NS}">
  <soapenv:Body>
    <lo:SubmitOrderResponse><lo:Result>{result}</lo:Result><lo:OrderId>{order_id}</lo:OrderId></lo:SubmitOrderResponse>
  </soapenv:Body>
</soapenv:Envelope>""".encode()


def soap_fault(code: str, message: str) -> bytes:
    return f"""<soapenv:Envelope xmlns:soapenv="{SOAP_ENV_NS}">
  <soapenv:Body><soapenv:Fault><faultcode>soapenv:{code}</faultcode><faultstring>{message}</faultstring>
  </soapenv:Fault></soapenv:Body></soapenv:Envelope>""".encode()


def test_envelope_body_validates_against_wsdl_schema(order: Order, wsdl: etree._Element) -> None:
    embedded = wsdl.find(f"{{{WSDL_NS}}}types/{{{XSD_NS}}}schema")
    # Re-root the embedded schema keeping every in-scope namespace: type="tns:Money"
    # is a QName in an attribute value, which a plain deepcopy would orphan.
    schema_el = etree.Element(embedded.tag, attrib=dict(embedded.attrib), nsmap=embedded.nsmap)
    schema_el.extend(copy.deepcopy(child) for child in embedded)
    schema = etree.XMLSchema(etree.ElementTree(schema_el))

    envelope = etree.fromstring(build_envelope(order, CONFIG))
    request = envelope.find(f"{{{SOAP_ENV_NS}}}Body/{{{LEGACY_NS}}}SubmitOrderRequest")
    assert request is not None
    schema.assertValid(etree.ElementTree(copy.deepcopy(request)))

    # The check is not vacuous: a drifted element fails validation.
    drifted = copy.deepcopy(request)
    drifted.find(f"{{{LEGACY_NS}}}Currency").text = "usd"
    assert not schema.validate(etree.ElementTree(drifted))

    lines = request.findall(f"{{{LEGACY_NS}}}Lines/{{{LEGACY_NS}}}Line")
    assert [line.findtext(f"{{{LEGACY_NS}}}Sku") for line in lines] == ["JKT-SHELL-L-BLU", "CAP-WOOL-OS"]
    assert request.findtext(f"{{{LEGACY_NS}}}ExternalId") == "SHOP-magento-3187"
    assert request.findtext(f"{{{LEGACY_NS}}}ShippingCost") == "15.00"


def test_soap_action_matches_wsdl_binding(wsdl: etree._Element) -> None:
    operation = wsdl.find(f"{{{WSDL_NS}}}binding/{{{WSDL_NS}}}operation[@name='SubmitOrder']")
    assert operation is not None
    assert operation.find(f"{{{WSDL_SOAP_NS}}}operation").get("soapAction") == SOAP_ACTION
    assert wsdl.get("targetNamespace") == LEGACY_NS


def test_envelope_carries_ws_security_username_token(order: Order) -> None:
    envelope = etree.fromstring(build_envelope(order, CONFIG))
    security = envelope.find(f"{{{SOAP_ENV_NS}}}Header/{{{WSSE_NS}}}Security")
    assert security is not None
    assert security.get(f"{{{SOAP_ENV_NS}}}mustUnderstand") == "1"
    assert security.findtext(f"{{{WSSE_NS}}}UsernameToken/{{{WSSE_NS}}}Username") == "integration"
    password = security.find(f"{{{WSSE_NS}}}UsernameToken/{{{WSSE_NS}}}Password")
    assert password.get("Type").endswith("#PasswordText")


def test_envelope_escapes_markup_in_customer_data(order: Order) -> None:
    hostile = order.model_copy(update={"customer": order.customer.model_copy(update={"last_name": "<b>&Co"})})
    xml = build_envelope(hostile, CONFIG)
    assert b"&lt;b&gt;&amp;Co" in xml
    assert etree.fromstring(xml) is not None


@pytest.mark.parametrize(("result", "duplicate"), [("Created", False), ("Duplicate", True)])
def test_success_response_is_parsed(result: str, duplicate: bool) -> None:
    parsed = parse_response(200, soap_response(result))
    assert parsed.internal_id == "LEG-000918"
    assert parsed.duplicate is duplicate
    assert parsed.target == "soap"


def test_client_fault_is_permanent() -> None:
    with pytest.raises(PermanentError) as info:
        parse_response(500, soap_fault("Client", "Unknown SKU CAP-WOOL-OS"))
    assert info.value.code == "SOAP_CLIENT"


def test_server_fault_is_transient() -> None:
    with pytest.raises(TransientError) as info:
        parse_response(500, soap_fault("Server", "Database is locked"))
    assert info.value.code == "SOAP_SERVER"


def test_http_503_without_fault_is_transient_with_retry_after() -> None:
    with pytest.raises(TransientError) as info:
        parse_response(503, b"<html>maintenance</html>", "30")
    assert info.value.retry_after == 30.0


def test_external_entities_are_not_resolved(tmp_path: Path) -> None:
    """XXE guard: a malicious response must not be able to pull in local files.

    With entity resolution on, the OrderId would become the file content and the
    call would "succeed"; with the hardened parser there is no OrderId at all.
    """
    secret_file = tmp_path / "secret.txt"
    secret_file.write_text("LEAKED-FILE-CONTENT")
    xxe = f"""<?xml version="1.0"?>
<!DOCTYPE r [<!ENTITY xxe SYSTEM "{secret_file.as_uri()}">]>
<soapenv:Envelope xmlns:soapenv="{SOAP_ENV_NS}" xmlns:lo="{LEGACY_NS}">
<soapenv:Body><lo:SubmitOrderResponse><lo:Result>Created</lo:Result><lo:OrderId>&xxe;</lo:OrderId>
</lo:SubmitOrderResponse></soapenv:Body></soapenv:Envelope>""".encode()
    with pytest.raises(PermanentError, match="without OrderId"):
        parse_response(200, xxe)


@respx.mock
def test_client_posts_envelope_with_soap_action(order: Order) -> None:
    route = respx.post(SOAP_ENDPOINT).respond(200, content=soap_response())
    with httpx.Client() as http:
        result = SoapOrderClient(CONFIG, http).push_order(order)
    assert result.internal_id == "LEG-000918"
    request = route.calls.last.request
    assert request.headers["soapaction"] == f'"{SOAP_ACTION}"'
    assert request.headers["content-type"].startswith("text/xml")


def test_tenant_config_selects_target() -> None:
    with httpx.Client() as http:
        assert isinstance(build_erp_client(SOAP_ERP_CONFIG, http), SoapOrderClient)
        restlet_cfg = {
            "target": "restlet",
            "restlet_url": "https://example.com/r",
            "account_id": "1",
            "consumer_key": "a",
            "consumer_secret": "b",
            "token_id": "c",
            "token_secret": "d",
        }
        assert isinstance(build_erp_client(restlet_cfg, http), RestletClient)
        with pytest.raises(PermanentError, match="unknown ERP target"):
            build_erp_client({"target": "ftp"}, http)
        with pytest.raises(PermanentError, match="missing keys"):
            build_erp_client({"target": "soap", "soap": {"endpoint": SOAP_ENDPOINT}}, http)
