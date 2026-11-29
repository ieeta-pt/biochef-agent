"""Against the local TRE (tre-simulation): REMS's visa keys through the mapping.

Run with BIOCHEF_TRE=1, and SSL_CERT_FILE set to tre-simulation/local-certs/rootCA.pem.
"""

import os

import pytest

import passports

pytestmark = pytest.mark.tre

REMS = os.getenv("BIOCHEF_TRE_REMS_URL", "https://rems.adele.test")


def test_rems_keys_load_through_the_mapping(monkeypatch):
    monkeypatch.setenv("BIOCHEF_PASSPORT_VISA_JWKS", f"{REMS}/={REMS}/api/jwk")
    url = passports.jwks_url_for(f"{REMS}/")
    keys = passports.KeySet(url)._load()
    assert keys, "REMS published no key with a kid"
