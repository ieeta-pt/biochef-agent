"""BIOCHEF_PASSPORT_VISA_JWKS: keys for visa issuers without discovery, such as REMS."""

import time
from datetime import UTC, datetime

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

import passports
from node.requests import VisaCheck

REMS = "https://rems.test/"
REMS_KEYS = "https://rems.test/api/jwk"


def _key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _jwks(key, kid):
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    return {"keys": [jwk | {"kid": kid, "alg": "RS256", "use": "sig"}]}


def _visa(key, kid, jku=None):
    now = int(time.time())
    claims = {"iss": REMS, "sub": "ana@example.org", "iat": now, "exp": now + 300,
              passports.VISA_CLAIM: {"type": "ControlledAccessGrants",
                                     "value": "urn:biochef:demo-reads", "asserted": now,
                                     "source": REMS, "by": "dac"}}
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    headers = {"kid": kid} | ({"jku": jku} if jku else {})
    return jwt.encode(claims, pem, algorithm="RS256", headers=headers)


def test_a_mapped_issuer_never_reaches_discovery(monkeypatch):
    monkeypatch.setenv("BIOCHEF_PASSPORT_VISA_JWKS", f"{REMS}={REMS_KEYS}")

    def no_discovery(url):
        raise AssertionError(f"discovery reached: {url}")

    assert passports.jwks_url_for(REMS, fetch=no_discovery) == REMS_KEYS


def test_an_unmapped_issuer_still_uses_discovery(monkeypatch):
    monkeypatch.setenv("BIOCHEF_PASSPORT_VISA_JWKS", f"{REMS}={REMS_KEYS}")
    fetch = lambda url: {"jwks_uri": "https://b.test/keys"}  # noqa: E731
    assert passports.jwks_url_for("https://b.test", fetch=fetch) == "https://b.test/keys"


@pytest.mark.parametrize("value", ["https://rems.test/", f"{REMS}=http://rems.test/api/jwk",
                                   f"={REMS_KEYS}"])
def test_a_malformed_entry_is_refused_at_start(monkeypatch, value):
    monkeypatch.setenv("BIOCHEF_PASSPORT_VISA_JWKS", value)
    monkeypatch.setenv("BIOCHEF_PASSPORT_REQUIRE_VISA", "ControlledAccessGrants")
    monkeypatch.setenv("BIOCHEF_PASSPORT_VISA_ISSUERS", REMS)
    monkeypatch.setenv("BIOCHEF_PASSPORT_VISA_MAX_AGE", "3600")
    with pytest.raises(ValueError, match="BIOCHEF_PASSPORT_VISA_JWKS"):
        VisaCheck.from_settings()


def test_a_visas_jku_is_ignored(monkeypatch):
    monkeypatch.setenv("BIOCHEF_PASSPORT_VISA_JWKS", f"{REMS}={REMS_KEYS}")
    rems, attacker = _key(), _key()
    fetched = []

    def fetch(url):
        fetched.append(url)
        return _jwks(rems, "rems-1") if url == REMS_KEYS else _jwks(attacker, "rems-1")

    keysets = {}

    def keyset_for(issuer):
        if issuer not in keysets:
            keysets[issuer] = passports.KeySet(passports.jwks_url_for(issuer), fetch=fetch)
        return keysets[issuer]

    check = VisaCheck("ControlledAccessGrants", [REMS], 3600, keyset_for=keyset_for)
    now = datetime.now(UTC)
    good = _visa(rems, "rems-1")
    forged = _visa(attacker, "rems-1", jku="https://attacker.test/jwk")
    assert check.allow([good], "ana@example.org", ["urn:biochef:demo-reads"], now)
    assert not check.allow([forged], "ana@example.org", ["urn:biochef:demo-reads"], now)
    assert set(fetched) == {REMS_KEYS}
