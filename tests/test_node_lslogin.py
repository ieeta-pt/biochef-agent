"""node/lslogin.py: the Passport with a member's token, and the node's own token, with stubbed HTTP."""

import base64
import os
import time
import urllib.error

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

import passports
from node import identity, lslogin
from tests.redirect_support import redirecting

ISSUER = "https://login.test/oidc/"
CLIENT = "biochef-node"
SECRET = "client-SECRET"
BASIC = "Basic " + base64.b64encode(f"{CLIENT}:{SECRET}".encode()).decode()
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


def client(key, answer, keys_fetch=None):
    """A Client whose token and revocation endpoints answer with `answer(url, form)`."""
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    keyset = passports.KeySet("https://login.test/oidc/jwk",
                              fetch=keys_fetch or (lambda url: {"keys": [jwk | {"kid": "k1"}]}))
    calls = []

    def post(url, form, authorization=None):
        calls.append((url, form, authorization))
        return answer(url, form)

    made = lslogin.Client(ISSUER, CLIENT, SECRET, post=post,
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
        "grant_type": "refresh_token", "refresh_token": OLD}, BASIC)]
    assert "SECRET" not in repr(grant) and "SECRET" not in repr(c)


def test_without_rotation_the_old_token_is_kept(key):
    c = client(key, lambda url, form: (200, {"access_token": "at", "id_token": id_token(key)}))
    assert c.refresh(OLD).refresh_token == OLD


def test_without_an_id_token_the_sub_comes_from_userinfo(key):
    c = client(key, lambda url, form: (200, {"access_token": "at", "refresh_token": NEW}))
    grant = c.refresh(OLD)
    assert grant.sub == "ana@example.org" and grant.claims is None


def test_a_renewal_hands_back_the_id_tokens_checked_claims(key):
    c = client(key, lambda url, form: (200, {
        "access_token": "at", "refresh_token": NEW, "id_token": id_token(key, nonce="n-keys")}))
    grant = c.refresh(OLD)
    assert grant.claims["sub"] == grant.sub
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
        "token": OLD, "token_type_hint": "refresh_token"}, BASIC)]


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


# --------------------------------------------------------------------------
# After the rotation: the new token is handed back before anything can fail


def _rotated(key, **extra):
    return lambda url, form: (200, {"access_token": "at", "refresh_token": NEW,
                                    "id_token": id_token(key)} | extra)


def _keys_down(error):
    def fetch(url):
        raise error
    return fetch


@pytest.mark.parametrize("error", [OSError("connection reset"),
                                   ValueError("an HTML page where JSON was expected")])
def test_keys_that_cannot_be_fetched_are_an_outage_not_a_bad_token(key, error):
    c = client(key, _rotated(key), keys_fetch=_keys_down(error))
    rotation = c.rotate(OLD)
    assert rotation.refresh_token == NEW
    with pytest.raises(lslogin.Unavailable, match="keys"):
        c.identify(rotation)


def test_keys_with_no_place_to_fetch_them_from_are_an_outage_too(key, monkeypatch):
    def nowhere(issuer, *args, **kwargs):
        raise OSError("discovery is down")

    monkeypatch.setattr(passports, "jwks_url_for", nowhere)
    c = client(key, _rotated(key))
    c._verifier = identity.Verifier(ISSUER, CLIENT)
    with pytest.raises(lslogin.Unavailable, match="keys"):
        c.refresh(OLD)


def test_an_id_token_signed_by_another_key_is_rejected(key):
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    c = client(key, lambda url, form: (200, {
        "access_token": "at", "refresh_token": NEW, "id_token": id_token(other)}))
    with pytest.raises(lslogin.TokenRejected, match="id_token_invalid"):
        c.refresh(OLD)


@pytest.mark.parametrize("body", [
    {"refresh_token": NEW, "id_token": "x"},           # no access token
    {"refresh_token": NEW, "access_token": ""},
])
def test_a_200_always_hands_back_the_rotated_token(key, body):
    c = client(key, lambda url, form: (200, body))
    rotation = c.rotate(OLD)
    assert rotation.refresh_token == NEW and "SECRET" not in repr(rotation)
    with pytest.raises(lslogin.Unavailable, match="no access token"):
        c.identify(rotation)


def test_userinfo_down_after_the_rotation_is_an_outage(key):
    c = client(key, lambda url, form: (200, {"access_token": "at", "refresh_token": NEW}))

    def down(url, token):
        raise OSError("userinfo is down")

    c._userinfo_fetch = down
    rotation = c.rotate(OLD)
    with pytest.raises(lslogin.Unavailable, match="UserInfo"):
        c.identify(rotation)


# --------------------------------------------------------------------------
# Where the tokens may go, and what leaves in an error


def test_a_redirect_is_not_followed_with_the_token():
    with redirecting() as (url, reached):
        status, body = lslogin._post(url, {"refresh_token": OLD})
    assert (status, body, reached) == (302, {}, [])


@pytest.mark.parametrize("name", ["token_endpoint", "revocation_endpoint"])
def test_an_endpoint_over_plain_http_is_refused(key, name):
    c = client(key, lambda url, form: (200, {}))
    c._discovery_fetch = lambda url: DISCOVERY | {name: DISCOVERY[name].replace(
        "https://", "http://")}
    with pytest.raises(lslogin.Unavailable, match="no usable"):
        c.refresh(OLD) if name == "token_endpoint" else c.revoke(OLD)
    assert c.calls == []


@pytest.mark.parametrize("body", [
    {"error": "server_error", "error_description": f"failed for {OLD}"},
    {"error": OLD},                                     # not an error code: never quoted
])
def test_an_outage_never_carries_the_body(key, body):
    with pytest.raises(lslogin.Unavailable) as down:
        client(key, lambda url, form: (500, body)).refresh(OLD)
    assert "SECRET" not in str(down.value)


@pytest.mark.parametrize("status", [400, 500, 503])
def test_a_revocation_that_did_not_happen_is_unavailable(key, status):
    c = client(key, lambda url, form: (status, {"error": "unsupported_token_type"}))
    with pytest.raises(lslogin.Unavailable, match=str(status)):
        c.revoke(OLD)


def test_two_renewals_while_the_keys_are_down_are_both_an_outage(key):
    # The first fetch fails; the second renewal comes inside the refetch interval,
    # so the keys are not asked for again. Neither may reject the member's token.
    fetches = []

    def down(url):
        fetches.append(url)
        raise OSError("connection refused")

    c = client(key, _rotated(key), keys_fetch=down)
    for _ in range(2):
        rotation = c.rotate(OLD)
        assert rotation.refresh_token == NEW
        with pytest.raises(lslogin.Unavailable, match="keys"):
            c.identify(rotation)
    assert len(fetches) == 1


def test_a_key_still_missing_after_a_good_fetch_is_a_bad_token(key):
    # Only a failed fetch is an outage: keys that came back without this kid mean
    # the token names a key LS Login does not have.
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = other.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                              serialization.NoEncryption())
    now = int(time.time())
    foreign = jwt.encode({"iss": ISSUER, "aud": CLIENT, "sub": "ana@example.org", "iat": now,
                          "exp": now + 300}, pem, algorithm="RS256", headers={"kid": "k9"})
    c = client(key, lambda url, form: (200, {"access_token": "at", "refresh_token": NEW,
                                             "id_token": foreign}))
    for _ in range(2):
        with pytest.raises(lslogin.TokenRejected, match="id_token_invalid"):
            c.refresh(OLD)


# --------------------------------------------------------------------------
# The node's own token: the exchange (own mode)


def test_an_exchange_asks_for_a_refresh_token_of_the_nodes_own_client(key):
    c = client(key, lambda url, form: (200, {"access_token": "at-2", "refresh_token": NEW,
                                             "id_token": id_token(key)}))
    rotation = c.exchange("member-at-SECRET")
    assert rotation.refresh_token == NEW
    assert c.calls == [(DISCOVERY["token_endpoint"], {
        "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
        "subject_token": "member-at-SECRET",
        "subject_token_type": "urn:ietf:params:oauth:token-type:access_token",
        "requested_token_type": "urn:ietf:params:oauth:token-type:refresh_token",
        "scope": lslogin.OWN_SCOPE}, BASIC)]
    grant = c.identify(rotation)
    assert (grant.sub, grant.refresh_token) == ("ana@example.org", NEW)
    assert "SECRET" not in repr(rotation) and "SECRET" not in repr(grant)


def test_an_exchange_without_a_refresh_token_leaves_nothing_to_keep(key):
    c = client(key, lambda url, form: (200, {"access_token": "at-2"}))
    with pytest.raises(lslogin.TokenRejected, match="no_refresh_token"):
        c.exchange("member-at")


@pytest.mark.parametrize(("status", "code"), [(400, "invalid_grant"), (401, "invalid_token")])
def test_a_member_token_the_exchange_refuses_is_rejected(key, status, code):
    c = client(key, lambda url, form: (status, {
        "error": code, "error_description": "bad token member-at-SECRET"}))
    with pytest.raises(lslogin.TokenRejected) as refused:
        c.exchange("member-at-SECRET")
    assert str(refused.value) == code and refused.value.__cause__ is None


@pytest.mark.parametrize("answer", [lambda url, form: (503, {}),
                                    lambda url, form: (400, {"error": "invalid_client"})])
def test_an_exchange_that_did_not_happen_is_unavailable(key, answer):
    with pytest.raises(lslogin.Unavailable):
        client(key, answer).exchange("member-at")


def test_the_client_secret_goes_in_basic_auth_form_encoded():
    assert lslogin._basic("node:1", "a b") == "Basic " + base64.b64encode(
        b"node%3A1:a+b").decode()


def test_without_a_client_of_its_own_the_node_only_reads_the_passport(key):
    calls = []
    c = lslogin.Client(ISSUER, post=lambda *a: calls.append(a) or (200, {}),
                       discovery_fetch=lambda url: DISCOVERY,
                       userinfo_fetch=lambda url, token: {"sub": "ana@example.org"})
    assert not c.confidential
    for act in (lambda: c.exchange("at"), lambda: c.rotate(OLD), lambda: c.revoke(OLD)):
        with pytest.raises(ValueError, match="own LS Login client"):
            act()
    assert calls == []
    assert c.member("at") == ("ana@example.org", [])


@pytest.mark.parametrize(("client_id", "secret"), [(CLIENT, None), (None, SECRET)])
def test_a_client_id_and_its_secret_come_together(client_id, secret):
    with pytest.raises(ValueError, match="both"):
        lslogin.Client(ISSUER, client_id, secret)


# --------------------------------------------------------------------------
# The member's token: whose it is and their Passport


def test_userinfo_says_whose_the_token_is_and_gives_the_visas(key):
    assert client(key, None).member("at") == ("ana@example.org", ["visa-1", "visa-2"])


@pytest.mark.parametrize("code", [401, 403])
def test_a_token_userinfo_refuses_is_rejected_not_an_outage(key, code):
    c = client(key, None)

    def refuse(url, token):
        raise urllib.error.HTTPError(url, code, "no", {}, None)

    c._userinfo_fetch = refuse
    with pytest.raises(lslogin.TokenRejected, match="invalid_token"):
        c.member("at-SECRET")
    with pytest.raises(lslogin.TokenRejected):
        c.passport("at-SECRET")


@pytest.mark.parametrize("failure", [urllib.error.HTTPError("u", 500, "x", {}, None),
                                     OSError("reset")])
def test_userinfo_down_is_an_outage(key, failure):
    c = client(key, None)

    def down(url, token):
        raise failure

    c._userinfo_fetch = down
    with pytest.raises(lslogin.Unavailable, match="UserInfo"):
        c.member("at")


def test_userinfo_without_a_sub_is_an_outage(key):
    c = client(key, None)
    c._userinfo_fetch = lambda url, token: {passports.PASSPORT_CLAIM: []}
    with pytest.raises(lslogin.Unavailable, match="no sub"):
        c.member("at")


# --------------------------------------------------------------------------
# Settings: the secret only from a file its owner alone can read


def _secret_file(tmp_path, text=SECRET, mode=0o600):
    path = tmp_path / "secret"
    path.write_text(text)
    os.chmod(path, mode)
    return str(path)


def test_settings_read_the_secret_from_its_file(tmp_path, monkeypatch):
    monkeypatch.setenv("BIOCHEF_LS_LOGIN_ISSUER", ISSUER)
    monkeypatch.setenv("BIOCHEF_LS_LOGIN_CLIENT_ID", CLIENT)
    monkeypatch.setenv("BIOCHEF_LS_LOGIN_CLIENT_SECRET_FILE", _secret_file(tmp_path))
    made = lslogin.Client.from_settings()
    assert made.confidential and made.client_id == CLIENT and made._secret == SECRET
    assert "SECRET" not in repr(made)


def test_settings_without_a_client_read_the_passport_only(monkeypatch):
    monkeypatch.setenv("BIOCHEF_LS_LOGIN_ISSUER", ISSUER)
    monkeypatch.delenv("BIOCHEF_LS_LOGIN_CLIENT_ID", raising=False)
    monkeypatch.delenv("BIOCHEF_LS_LOGIN_CLIENT_SECRET_FILE", raising=False)
    assert not lslogin.Client.from_settings().confidential


@pytest.mark.parametrize(("text", "mode", "match"), [
    (SECRET, 0o640, "owner only"), (SECRET, 0o604, "owner only"), ("  ", 0o600, "empty")])
def test_a_secret_file_others_can_read_or_an_empty_one_is_refused(tmp_path, monkeypatch,
                                                                  text, mode, match):
    monkeypatch.setenv("BIOCHEF_LS_LOGIN_ISSUER", ISSUER)
    monkeypatch.setenv("BIOCHEF_LS_LOGIN_CLIENT_ID", CLIENT)
    monkeypatch.setenv("BIOCHEF_LS_LOGIN_CLIENT_SECRET_FILE",
                       _secret_file(tmp_path, text, mode))
    with pytest.raises(ValueError, match=match):
        lslogin.Client.from_settings()


def test_a_client_id_without_its_secret_file_is_refused(monkeypatch):
    monkeypatch.setenv("BIOCHEF_LS_LOGIN_ISSUER", ISSUER)
    monkeypatch.setenv("BIOCHEF_LS_LOGIN_CLIENT_ID", CLIENT)
    monkeypatch.delenv("BIOCHEF_LS_LOGIN_CLIENT_SECRET_FILE", raising=False)
    with pytest.raises(ValueError, match="SECRET_FILE is required"):
        lslogin.Client.from_settings()


def test_a_secret_file_without_a_client_id_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("BIOCHEF_LS_LOGIN_ISSUER", ISSUER)
    monkeypatch.delenv("BIOCHEF_LS_LOGIN_CLIENT_ID", raising=False)
    monkeypatch.setenv("BIOCHEF_LS_LOGIN_CLIENT_SECRET_FILE", _secret_file(tmp_path))
    with pytest.raises(ValueError, match="needs BIOCHEF_LS_LOGIN_CLIENT_ID"):
        lslogin.Client.from_settings()


@pytest.mark.parametrize(("status", "code"), [(401, "invalid_client"),
                                              (400, "unauthorized_client")])
def test_a_refused_node_client_is_told_apart_from_a_refused_token(key, status, code):
    c = client(key, lambda url, form: (status, {"error": code}))
    assert c.client_answer is None
    with pytest.raises(lslogin.ClientRejected, match=code) as raised:
        c.refresh(OLD)
    assert isinstance(raised.value, lslogin.Unavailable)    # what waits on it still waits
    assert c.client_answer == code


def test_a_token_refused_or_renewed_means_the_client_was_taken(key):
    answers = iter([(400, {"error": "invalid_grant"}),
                    (200, {"access_token": "at", "id_token": id_token(key)})])
    c = client(key, lambda url, form: next(answers))
    with pytest.raises(lslogin.TokenRejected):
        c.refresh(OLD)
    assert c.client_answer == lslogin.CLIENT_ACCEPTED
    c.client_answer = None
    c.refresh(OLD)
    assert c.client_answer == lslogin.CLIENT_ACCEPTED
