"""OAuth 1.0a / NetSuite TBA signing.

The NetSuite vector below was produced by an independent Node.js implementation
(``tools/compute_test_vectors.js``) from these fixed inputs:

=================  ==========================================================
method             POST
url                https://1234567-sb1.restlets.api.netsuite.com/app/site/
                   hosting/restlet.nl?script=customscript_order_restlet
                   &deploy=customdeploy_order_restlet
account (realm)    1234567_SB1
consumer key       ck_example_0123456789abcdef
consumer secret    cs_example_fedcba9876543210
token id           tk_example_0a1b2c3d4e5f
token secret       ts_example_5f4e3d2c1b0a
timestamp          1767225600  (2026-01-01T00:00:00Z)
nonce              4f9c2a7d1e8b4c6a
=================  ==========================================================

All credentials are made up.
"""

from __future__ import annotations

import pytest

from conftest import RESTLET_URL
from sync import oauth1
from sync.oauth1 import TbaCredentials

CREDS = TbaCredentials(
    account_id="1234567_SB1",
    consumer_key="ck_example_0123456789abcdef",
    consumer_secret="cs_example_fedcba9876543210",
    token_id="tk_example_0a1b2c3d4e5f",
    token_secret="ts_example_5f4e3d2c1b0a",
)
TIMESTAMP = 1767225600
NONCE = "4f9c2a7d1e8b4c6a"

EXPECTED_BASE_STRING = (
    "POST&https%3A%2F%2F1234567-sb1.restlets.api.netsuite.com%2Fapp%2Fsite%2Fhosting%2Frestlet.nl&"
    "deploy%3Dcustomdeploy_order_restlet%26oauth_consumer_key%3Dck_example_0123456789abcdef%26"
    "oauth_nonce%3D4f9c2a7d1e8b4c6a%26oauth_signature_method%3DHMAC-SHA256%26"
    "oauth_timestamp%3D1767225600%26oauth_token%3Dtk_example_0a1b2c3d4e5f%26"
    "oauth_version%3D1.0%26script%3Dcustomscript_order_restlet"
)
EXPECTED_SIGNATURE = "Zdu+b6BcxqZ3JrsnH4FtPsx442jqVK863Mjl3oU9Hks="


def _oauth_params() -> dict[str, str]:
    return {
        "oauth_consumer_key": CREDS.consumer_key,
        "oauth_token": CREDS.token_id,
        "oauth_signature_method": "HMAC-SHA256",
        "oauth_timestamp": str(TIMESTAMP),
        "oauth_nonce": NONCE,
        "oauth_version": "1.0",
    }


def test_netsuite_base_string_matches_vector() -> None:
    assert oauth1.signature_base_string("POST", RESTLET_URL, _oauth_params()) == EXPECTED_BASE_STRING


def test_netsuite_signature_matches_vector() -> None:
    assert oauth1.sign(EXPECTED_BASE_STRING, CREDS.consumer_secret, CREDS.token_secret) == EXPECTED_SIGNATURE


def test_authorization_header_matches_vector() -> None:
    header = oauth1.authorization_header("POST", RESTLET_URL, CREDS, timestamp=TIMESTAMP, nonce=NONCE)
    assert header == (
        'OAuth realm="1234567_SB1", '
        'oauth_consumer_key="ck_example_0123456789abcdef", '
        'oauth_token="tk_example_0a1b2c3d4e5f", '
        'oauth_signature_method="HMAC-SHA256", '
        'oauth_timestamp="1767225600", '
        'oauth_nonce="4f9c2a7d1e8b4c6a", '
        'oauth_version="1.0", '
        'oauth_signature="Zdu%2Bb6BcxqZ3JrsnH4FtPsx442jqVK863Mjl3oU9Hks%3D"'
    )


def test_realm_is_sent_but_not_signed() -> None:
    params = {**_oauth_params(), "realm": "1234567_SB1"}
    assert oauth1.signature_base_string("POST", RESTLET_URL, params) == EXPECTED_BASE_STRING


def test_query_parameters_are_part_of_the_signature() -> None:
    other_deploy = RESTLET_URL.replace("customdeploy_order_restlet", "customdeploy_other")
    base = oauth1.signature_base_string("POST", other_deploy, _oauth_params())
    assert base != EXPECTED_BASE_STRING
    assert "deploy%3Dcustomdeploy_other" in base


def test_fresh_nonce_and_timestamp_by_default() -> None:
    first = oauth1.authorization_header("POST", RESTLET_URL, CREDS)
    second = oauth1.authorization_header("POST", RESTLET_URL, CREDS)
    assert first != second


def test_rfc5849_section_3_4_1_example_base_string() -> None:
    """The worked example from RFC 5849 (HMAC-SHA1, query + form parameters)."""
    params = {
        "oauth_consumer_key": "9djdj82h48djs9d2",
        "oauth_token": "kkk9d7dh3k39sjv7",
        "oauth_signature_method": "HMAC-SHA1",
        "oauth_timestamp": "137131201",
        "oauth_nonce": "7d8f3e4a",
        "realm": "Example",
    }
    base = oauth1.signature_base_string(
        "post",
        "http://example.com/request?b5=%3D%253D&a3=a&c%40=&a2=r%20b",
        params,
        extra_params=[("c2", ""), ("a3", "2 q")],
    )
    assert base == (
        "POST&http%3A%2F%2Fexample.com%2Frequest&a2%3Dr%2520b%26a3%3D2%2520q%26a3%3Da%26"
        "b5%3D%253D%25253D%26c%2540%3D%26c2%3D%26oauth_consumer_key%3D9djdj82h48djs9d2%26"
        "oauth_nonce%3D7d8f3e4a%26oauth_signature_method%3DHMAC-SHA1%26"
        "oauth_timestamp%3D137131201%26oauth_token%3Dkkk9d7dh3k39sjv7"
    )


@pytest.mark.parametrize(
    ("raw", "encoded"),
    [
        ("abcXYZ019-._~", "abcXYZ019-._~"),
        ("a b", "a%20b"),
        ("a+b", "a%2Bb"),
        ("a/b", "a%2Fb"),
        ("*!'()", "%2A%21%27%28%29"),
        ("café", "caf%C3%A9"),
    ],
)
def test_percent_encoding_follows_rfc3986(raw: str, encoded: str) -> None:
    assert oauth1.percent_encode(raw) == encoded


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("HTTPS://Example.COM:443/Path?x=1#frag", "https://example.com/Path"),
        ("http://example.com:80/r", "http://example.com/r"),
        ("https://example.com:8443/r", "https://example.com:8443/r"),
    ],
)
def test_base_string_uri_normalization(url: str, expected: str) -> None:
    assert oauth1.base_string_uri(url) == expected


def test_sandbox_account_id_is_normalized_for_realm() -> None:
    creds = TbaCredentials("1234567-sb1", "ck", "cs", "tk", "ts")
    assert creds.realm == "1234567_SB1"
