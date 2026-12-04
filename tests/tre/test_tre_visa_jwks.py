"""Against the local TRE (tre-simulation): REMS's visa keys through the mapping.

Run with BIOCHEF_TRE=1, BIOCHEF_TRE_REMS_URL set to the TRE's REMS, and
SSL_CERT_FILE set to tre-simulation/local-certs/rootCA.pem.
"""

import pytest

import passports
from tests.tre.sim import setting

pytestmark = pytest.mark.tre


def test_rems_keys_load_through_the_mapping(monkeypatch):
    rems = setting("BIOCHEF_TRE_REMS_URL").rstrip("/")
    monkeypatch.setenv("BIOCHEF_PASSPORT_VISA_JWKS", f"{rems}/={rems}/api/jwk")
    url = passports.jwks_url_for(f"{rems}/")
    keys = passports.KeySet(url)._load()
    assert keys, "REMS published no key with a kid"
