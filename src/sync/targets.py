"""Build ERP and storefront clients from per-tenant configuration (secrets)."""

from __future__ import annotations

from typing import Any, Protocol

import httpx

from sync.models import Order, Source, SyncResult
from sync.netsuite import RestletClient
from sync.oauth1 import TbaCredentials
from sync.retry import PermanentError
from sync.soap_adapter import SoapConfig, SoapOrderClient
from sync.storefront import MagentoClient, ShopifyClient, StorefrontClient


class ErpClient(Protocol):
    def push_order(self, order: Order) -> SyncResult: ...


def _require(config: dict[str, Any], *keys: str) -> None:
    missing = [k for k in keys if not config.get(k)]
    if missing:
        raise PermanentError(f"tenant ERP config missing keys: {', '.join(missing)}", code="CONFIG")


def build_erp_client(config: dict[str, Any], http: httpx.Client) -> ErpClient:
    """Pick the RESTlet (default) or the legacy SOAP adapter for a tenant."""
    target = config.get("target", "restlet")
    if target == "restlet":
        _require(config, "restlet_url", "account_id", "consumer_key", "consumer_secret", "token_id", "token_secret")
        creds = TbaCredentials(
            account_id=config["account_id"],
            consumer_key=config["consumer_key"],
            consumer_secret=config["consumer_secret"],
            token_id=config["token_id"],
            token_secret=config["token_secret"],
        )
        return RestletClient(config["restlet_url"], creds, http)
    if target == "soap":
        soap = config.get("soap") or {}
        _require(soap, "endpoint", "username", "password")
        return SoapOrderClient(SoapConfig(soap["endpoint"], soap["username"], soap["password"]), http)
    raise PermanentError(f"unknown ERP target {target!r}", code="CONFIG")


def build_storefront_client(source: Source, config: dict[str, Any], http: httpx.Client) -> StorefrontClient:
    platform = config.get(source)
    if not isinstance(platform, dict):
        raise PermanentError(f"tenant has no {source} storefront credentials", code="CONFIG")
    if source == "shopify":
        _require(platform, "shop_domain", "access_token")
        return ShopifyClient(
            platform["shop_domain"],
            platform["access_token"],
            http,
            api_version=platform.get("api_version", "2025-10"),
        )
    _require(platform, "base_url", "access_token")
    return MagentoClient(platform["base_url"], platform["access_token"], http)
