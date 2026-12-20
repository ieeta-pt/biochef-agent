"""node/member_token.py: the node's mode, and the settings each mode needs."""

import pytest

from node import member_token

CLIENT = {"client_id": "biochef-node", "secret_file": "/etc/biochef/secret"}


@pytest.mark.parametrize("value", ["none", "request", "own", " own "])
def test_the_mode_is_one_of_three(monkeypatch, value):
    monkeypatch.setenv("BIOCHEF_MEMBER_TOKEN", value)
    assert member_token.mode() == value.strip()


@pytest.mark.parametrize("value", [None, "", "REQUEST", "always", "true"])
def test_the_mode_has_no_default_and_nothing_else_passes(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("BIOCHEF_MEMBER_TOKEN", raising=False)
    else:
        monkeypatch.setenv("BIOCHEF_MEMBER_TOKEN", value)
    with pytest.raises(ValueError, match="BIOCHEF_MEMBER_TOKEN"):
        member_token.mode()


def test_the_scope_by_mode():
    assert member_token.scope("none") is None
    assert member_token.scope("request") == "openid ga4gh_passport_v1"
    assert member_token.scope("own") == "openid offline_access ga4gh_passport_v1"


def test_none_relies_on_rems():
    with pytest.raises(ValueError, match="BIOCHEF_REMS_URL"):
        member_token.check("none", rems_url="", client_id="", secret_file="")
    member_token.check("none", rems_url="https://rems.test", client_id="", secret_file="")


def test_an_sda_binding_cannot_be_read_in_none():
    with pytest.raises(ValueError, match="sda"):
        member_token.check("none", rems_url="https://rems.test", client_id="",
                           secret_file="", binding_types=("localpath", "sda"))


@pytest.mark.parametrize("client", [{"client_id": "", "secret_file": ""},
                                    {"client_id": "biochef-node", "secret_file": ""},
                                    {"client_id": "", "secret_file": "/etc/secret"}])
def test_own_needs_a_client_of_its_own(client):
    with pytest.raises(ValueError, match="BIOCHEF_LS_LOGIN_CLIENT_ID"):
        member_token.check("own", rems_url="", **client)
    member_token.check("own", rems_url="", **CLIENT)


def test_request_needs_neither_rems_nor_a_client():
    member_token.check("request", rems_url="", client_id="", secret_file="",
                       binding_types=("sda",))


@pytest.mark.parametrize("chosen", ["request", "own"])
def test_a_mode_that_reads_passports_needs_the_issuer(chosen):
    with pytest.raises(ValueError, match="BIOCHEF_LS_LOGIN_ISSUER"):
        member_token.check(chosen, rems_url="", issuer="", **CLIENT)
    member_token.check(chosen, rems_url="", issuer="https://login.test/oidc/", **CLIENT)
    member_token.check("none", rems_url="https://rems.test", issuer="", **CLIENT)


def test_from_settings_needs_the_issuer_outside_none(monkeypatch):
    monkeypatch.setenv("BIOCHEF_MEMBER_TOKEN", "request")
    monkeypatch.delenv("BIOCHEF_LS_LOGIN_ISSUER", raising=False)
    with pytest.raises(ValueError, match="BIOCHEF_LS_LOGIN_ISSUER"):
        member_token.from_settings()
    monkeypatch.setenv("BIOCHEF_LS_LOGIN_ISSUER", "https://login.test/oidc/")
    assert member_token.from_settings() == "request"


def test_from_settings_checks_the_mode_against_the_rest(monkeypatch):
    monkeypatch.setenv("BIOCHEF_MEMBER_TOKEN", "none")
    monkeypatch.delenv("BIOCHEF_REMS_URL", raising=False)
    with pytest.raises(ValueError, match="REMS"):
        member_token.from_settings()
    monkeypatch.setenv("BIOCHEF_REMS_URL", "https://rems.test")
    assert member_token.from_settings() == "none"
