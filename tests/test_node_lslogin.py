"""node/lslogin.py: renewing, revoking and reading a member's Passport, with stubbed HTTP."""

import time

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

import passports
from node import identity, lslogin

ISSUER = "https://login.test/oidc/"
CLIENT = "biochef-editor"
DISCOVERY = {"token_endpoint": "https://login.test/oidc/token",
             "revocation_endpoint": "https://login.test/oidc/revoke",
             "userinfo_endpoint": "https://login.test/oidc/userinfo"}
OLD, NEW = "rt-old-SECRET", "rt-new-SECRET"


@pytest.fixture(scope="module")
def key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def id_token(key, **claims):
    now = int(time.time())
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    body = {"iss": ISSUER, "aud": CLIENT, "sub": "ana@example.org", "iat": now,
            "exp": now + 300} | claims
    return jwt.encode(body, pem, algorithm="RS256", headers={"kid": "k1"})


def client(key, answer):
    """A Client whose token and revocation endpoints answer with `answer(url, form)`."""
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    keyset = passports.KeySet("https://login.test/oidc/jwk",
                              fetch=lambda url: {"keys": [jwk | {"kid": "k1"}]})
    calls = []

    def post(url, form):
        calls.append((url, form))
        return answer(url, form)

    made = lslogin.Client(ISSUER, CLIENT, post=post,
                          discovery_fetch=lambda url: DISCOVERY,
                          verifier=identity.Verifier(ISSUER, CLIENT, keyset=keyset),
                          userinfo_fetch=lambda url, token: {
                              "sub": "ana@example.org",
                              passports.PASSPORT_CLAIM: ["visa-1", "visa-2"]})
    made.calls = calls
    return made


def test_a_renewal_returns_the_rotated_token_and_whose_it_is(key):
    c = client(key, lambda url, form: (200, {
        "access_token": "at-SECRET", "refresh_token": NEW, "id_token": id_token(key),
        "expires_in": 3600}))
    grant = c.refresh(OLD)
    assert (grant.sub, grant.refresh_token, grant.access_token) == (
        "ana@example.org", NEW, "at-SECRET")
    assert c.calls == [(DISCOVERY["token_endpoint"], {
        "grant_type": "refresh_token", "refresh_token": OLD, "client_id": CLIENT})]
    assert "SECRET" not in repr(grant)


def test_without_rotation_the_old_token_is_kept(key):
    c = client(key, lambda url, form: (200, {"access_token": "at", "id_token": id_token(key)}))
    assert c.refresh(OLD).refresh_token == OLD


def test_without_an_id_token_the_sub_comes_from_userinfo(key):
    c = client(key, lambda url, form: (200, {"access_token": "at", "refresh_token": NEW}))
    grant = c.refresh(OLD)
    assert grant.sub == "ana@example.org" and grant.claims is None


def test_a_renewal_hands_back_the_id_tokens_checked_claims_with_its_nonce(key):
    c = client(key, lambda url, form: (200, {
        "access_token": "at", "refresh_token": NEW, "id_token": id_token(key, nonce="n-keys")}))
    grant = c.refresh(OLD)
    assert grant.claims["nonce"] == "n-keys" and grant.claims["sub"] == grant.sub
    assert "n-keys" not in repr(grant)


@pytest.mark.parametrize(("status", "code"), [(400, "invalid_grant"), (401, "invalid_token")])
def test_a_refused_token_is_rejected_and_the_error_never_carries_it(key, status, code):
    # The mock and LS Login echo the refused token in error_description.
    c = client(key, lambda url, form: (status, {
        "error": code, "error_description": f"Invalid refresh token: {OLD}"}))
    with pytest.raises(lslogin.TokenRejected) as refused:
        c.refresh(OLD)
    assert str(refused.value) == code
    assert "SECRET" not in repr(refused.value) and refused.value.__cause__ is None


@pytest.mark.parametrize("answer", [
    lambda url, form: (503, {}),
    lambda url, form: (400, {"error": "invalid_client"}),
    lambda url, form: (200, {"refresh_token": NEW}),
])
def test_an_outage_or_odd_answer_is_unavailable(key, answer):
    with pytest.raises(lslogin.Unavailable):
        client(key, answer).refresh(OLD)


def test_a_network_failure_is_unavailable(key):
    def down(url, form):
        raise OSError("connection refused")

    with pytest.raises(lslogin.Unavailable):
        client(key, down).refresh(OLD)


@pytest.mark.parametrize("claims", [{"aud": "someone-else"}, {"iss": "https://evil.test/"}])
def test_an_id_token_that_fails_its_checks_rejects_the_token(key, claims):
    c = client(key, lambda url, form: (200, {
        "access_token": "at", "refresh_token": NEW, "id_token": id_token(key, **claims)}))
    with pytest.raises(lslogin.TokenRejected, match="id_token_invalid"):
        c.refresh(OLD)


def test_revoke_names_the_refresh_token(key):
    c = client(key, lambda url, form: (200, {}))
    c.revoke(OLD)
    assert c.calls == [(DISCOVERY["revocation_endpoint"], {
        "token": OLD, "token_type_hint": "refresh_token", "client_id": CLIENT})]


def test_the_passport_is_read_from_userinfo(key):
    assert client(key, None).passport("at") == ["visa-1", "visa-2"]


def test_endpoints_on_another_host_are_refused(key):
    c = client(key, lambda url, form: (200, {}))
    c._discovery_fetch = lambda url: DISCOVERY | {"token_endpoint": "https://evil.test/token"}
    with pytest.raises(lslogin.Unavailable, match="own host"):
        c.refresh(OLD)


def test_plain_http_is_refused():
    with pytest.raises(ValueError, match="https"):
        lslogin.Client("http://login.test/oidc/", CLIENT)
