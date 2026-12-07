"""OAuth 1.0a request signing (RFC 5849) as used by NetSuite Token-Based Authentication.

NetSuite TBA specifics handled here:

* Signature method ``HMAC-SHA256`` (HMAC-SHA1 is deprecated for TBA; SHA1 support
  below exists only to check the RFC 5849 reference example).
* ``realm`` is the account id (for example ``1234567`` or ``1234567_SB1``). It is
  sent in the ``Authorization`` header but is *not* part of the signature base
  string (RFC 5849, section 3.4.1.3.1).
* RESTlet URLs carry ``script`` and ``deploy`` query parameters; those must be
  included in the signed parameter set, which is the classic cause of
  ``INVALID_LOGIN_ATTEMPT`` errors in hand-rolled clients.
* A JSON body is not form-encoded, so it is never part of the base string.

Implemented by hand (about 80 lines) rather than pulling an OAuth library so the
signing is easy to audit and unit-test against a fixed vector.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
from collections.abc import Iterable
from dataclasses import dataclass
from urllib.parse import parse_qsl, quote, urlsplit, urlunsplit

SIGNATURE_METHOD = "HMAC-SHA256"


@dataclass(frozen=True)
class TbaCredentials:
    account_id: str
    consumer_key: str
    consumer_secret: str
    token_id: str
    token_secret: str

    @property
    def realm(self) -> str:
        # NetSuite expects the account id in upper case with an underscore for
        # sandboxes (1234567_SB1); URLs use the lower-case dashed form.
        return self.account_id.upper().replace("-", "_")


def percent_encode(value: str) -> str:
    """RFC 3986 percent-encoding: only ``A-Z a-z 0-9 - . _ ~`` stay unescaped."""
    return quote(value, safe="~")


def base_string_uri(url: str) -> str:
    """Scheme and host lower-cased, default port dropped, query and fragment removed."""
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    port = parts.port
    if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        host = f"{host}:{port}"
    return urlunsplit((scheme, host, parts.path or "/", "", ""))


def normalize_parameters(params: Iterable[tuple[str, str]]) -> str:
    """Encode each name and value, sort by name then value, join with ``&``."""
    encoded = sorted((percent_encode(k), percent_encode(v)) for k, v in params)
    return "&".join(f"{k}={v}" for k, v in encoded)


def signature_base_string(
    method: str,
    url: str,
    oauth_params: dict[str, str],
    extra_params: Iterable[tuple[str, str]] = (),
) -> str:
    query = urlsplit(url).query
    params: list[tuple[str, str]] = parse_qsl(query, keep_blank_values=True)
    params.extend(extra_params)
    params.extend((k, v) for k, v in oauth_params.items() if k not in ("realm", "oauth_signature"))
    return "&".join(
        (
            method.upper(),
            percent_encode(base_string_uri(url)),
            percent_encode(normalize_parameters(params)),
        )
    )


def sign(base_string: str, consumer_secret: str, token_secret: str, method: str = SIGNATURE_METHOD) -> str:
    key = f"{percent_encode(consumer_secret)}&{percent_encode(token_secret)}".encode()
    digestmod = {"HMAC-SHA256": hashlib.sha256, "HMAC-SHA1": hashlib.sha1}[method]
    return base64.b64encode(hmac.new(key, base_string.encode("utf-8"), digestmod).digest()).decode("ascii")


def authorization_header(
    method: str,
    url: str,
    creds: TbaCredentials,
    *,
    timestamp: int | None = None,
    nonce: str | None = None,
) -> str:
    """Return the full ``Authorization`` header value for one request.

    ``timestamp`` and ``nonce`` are injectable for deterministic tests. NetSuite
    rejects a nonce reused within a short window, so production calls must let
    them default.
    """
    oauth_params = {
        "oauth_consumer_key": creds.consumer_key,
        "oauth_token": creds.token_id,
        "oauth_signature_method": SIGNATURE_METHOD,
        "oauth_timestamp": str(int(time.time()) if timestamp is None else timestamp),
        "oauth_nonce": nonce or secrets.token_hex(16),
        "oauth_version": "1.0",
    }
    base = signature_base_string(method, url, oauth_params)
    oauth_params["oauth_signature"] = sign(base, creds.consumer_secret, creds.token_secret)
    fields = [f'realm="{percent_encode(creds.realm)}"']
    fields += [f'{k}="{percent_encode(v)}"' for k, v in oauth_params.items()]
    return "OAuth " + ", ".join(fields)
