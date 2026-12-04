"""Against the mock LS Login: a member's token at UserInfo, and the node's own token."""

import pytest

from node import lslogin
from tests.tre.sim import issuer, node_client

pytestmark = pytest.mark.tre


def test_a_members_token_says_whose_it_is_and_carries_the_passport(mock_login):
    client = lslogin.Client(issuer())
    access = mock_login.login("ana@example.org")["access_token"]
    sub, visas = client.member(access)
    assert sub == "ana@example.org" and isinstance(visas, list)
    with pytest.raises(lslogin.TokenRejected):
        client.member("not-a-token")


def test_the_node_exchanges_renews_and_revokes_a_token_of_its_own(mock_login):
    client_id, secret_file = node_client()
    client = lslogin.Client(issuer(), client_id, lslogin.read_secret(secret_file))
    access = mock_login.login("ana@example.org")["access_token"]
    own = client.identify(client.exchange(access))
    assert own.sub == "ana@example.org"
    grant = client.refresh(own.refresh_token)
    assert grant.refresh_token != own.refresh_token
    with pytest.raises(lslogin.TokenRejected):
        client.refresh(own.refresh_token)
    client.revoke(grant.refresh_token)
    with pytest.raises(lslogin.TokenRejected):
        client.refresh(grant.refresh_token)
