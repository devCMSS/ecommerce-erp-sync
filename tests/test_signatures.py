from __future__ import annotations

import pytest

from sync import signatures

BODY = b'{"id":1001,"email":"buyer@example.com"}'
SECRET = "test-shopify-webhook-secret"
# Computed independently with Node.js crypto (tools/compute_test_vectors.js).
SHOPIFY_VECTOR = "9QaaVoSlLy7z1YWB3Tv0MfHekop0uEVqkp9fTfIjEEM="


class TestShopify:
    def test_signature_matches_independent_vector(self) -> None:
        assert signatures.shopify_signature(BODY, SECRET) == SHOPIFY_VECTOR

    def test_valid_signature_is_accepted(self) -> None:
        assert signatures.verify_shopify(BODY, SHOPIFY_VECTOR, SECRET)

    def test_tampered_body_is_rejected(self) -> None:
        tampered = BODY.replace(b"1001", b"1002")
        assert not signatures.verify_shopify(tampered, SHOPIFY_VECTOR, SECRET)

    def test_wrong_secret_is_rejected(self) -> None:
        assert not signatures.verify_shopify(BODY, SHOPIFY_VECTOR, "another-secret")

    @pytest.mark.parametrize("header", [None, "", "not-base64!!", "ñ-non-ascii"])
    def test_missing_or_garbage_header_is_rejected(self, header: str | None) -> None:
        assert not signatures.verify_shopify(BODY, header, SECRET)

    def test_empty_secret_never_verifies(self) -> None:
        assert not signatures.verify_shopify(BODY, signatures.shopify_signature(BODY, ""), "")


class TestMagento:
    SECRET = "test-magento-webhook-secret"

    def test_valid_signature_with_prefix(self) -> None:
        header = signatures.magento_signature(BODY, self.SECRET)
        assert header.startswith("sha256=")
        assert signatures.verify_magento(BODY, header, self.SECRET)

    def test_valid_signature_without_prefix_and_upper_case_hex(self) -> None:
        bare = signatures.magento_signature(BODY, self.SECRET).removeprefix("sha256=").upper()
        assert signatures.verify_magento(BODY, bare, self.SECRET)

    def test_invalid_signature_is_rejected(self) -> None:
        header = signatures.magento_signature(BODY, "wrong-secret")
        assert not signatures.verify_magento(BODY, header, self.SECRET)

    def test_shopify_style_base64_is_not_accepted_for_magento(self) -> None:
        assert not signatures.verify_magento(BODY, signatures.shopify_signature(BODY, self.SECRET), self.SECRET)


class TestErpCallback:
    SECRET = "test-erp-callback-secret"
    NOW = 1_795_000_000

    def test_valid_signature_within_skew(self) -> None:
        sig = signatures.erp_signature(BODY, self.NOW - 30, self.SECRET)
        assert signatures.verify_erp(BODY, str(self.NOW - 30), sig, self.SECRET, now=self.NOW)

    @pytest.mark.parametrize("offset", [-301, 301])
    def test_stale_or_future_timestamp_is_rejected(self, offset: int) -> None:
        ts = self.NOW + offset
        sig = signatures.erp_signature(BODY, ts, self.SECRET)
        assert not signatures.verify_erp(BODY, str(ts), sig, self.SECRET, now=self.NOW)

    def test_signature_is_bound_to_timestamp(self) -> None:
        """Replaying a captured signature with a fresh timestamp must fail."""
        sig = signatures.erp_signature(BODY, self.NOW - 1000, self.SECRET)
        assert not signatures.verify_erp(BODY, str(self.NOW), sig, self.SECRET, now=self.NOW)

    def test_non_numeric_timestamp_is_rejected(self) -> None:
        sig = signatures.erp_signature(BODY, self.NOW, self.SECRET)
        assert not signatures.verify_erp(BODY, "yesterday", sig, self.SECRET, now=self.NOW)
