"""E-commerce to ERP order synchronization library.

The ``sync`` package holds everything that is not Lambda-specific: the canonical
order model, platform normalizers, signature verification, OAuth 1.0a signing,
ERP clients (RESTlet and legacy SOAP), storefront clients, retry policy and
DynamoDB-backed state. The thin entry points live in the ``handlers`` package.
"""

__version__ = "0.1.0"
